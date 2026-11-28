"""Descriptor-relative writes for install and engine lifecycle operations.

An lstat of the final path cannot protect a write through a switched parent.
Never fall back to string-based writes on platforms without the required API.
"""
from __future__ import annotations

import os
import stat
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from project_storage import is_link, protected_engine_path


class BoundaryError(OSError):
    def __init__(self, path, reason: str):
        self.path, self.reason = os.fspath(path), reason
        super().__init__(f"{os.fspath(path)!a}: {reason}")


def lexical_root(root) -> Path:
    path = Path(root).expanduser()
    if os.name == "nt" and path.drive and not path.is_absolute():
        raise BoundaryError(path, "путь относительно текущего каталога диска неоднозначен")
    path = path if path.is_absolute() else Path.cwd() / path
    # A prefix such as macOS /var or a symlinked home is not the project itself:
    # resolve it once so a real project under it is reachable. The last component
    # stays lexical, so a symlinked project root is still refused.
    try:
        parent = path.parent.resolve()
    except OSError:
        return path
    return parent / path.name


def parts_of(rel: str) -> list[str]:
    parts = rel.split("/")
    if any(not p or p in (".", "..") or any(c in p for c in "\\:\x00") for p in parts):
        raise BoundaryError(rel, "небезопасный относительный путь")
    if os.name == "nt":
        _windows_parts(parts, rel)
    return parts


def _windows_parts(parts, path) -> None:
    from project_tree_windows import component_bytes

    for part in parts:
        try:
            component_bytes(part)
        except OSError as e:
            raise BoundaryError(path, str(e)) from None


def delivery_path(rel: str) -> None:
    if parts_of(rel)[0].casefold() == ".git" or protected_engine_path(rel):
        raise BoundaryError(rel, "не входит в состав поставки и удаления движка")


def identity(info) -> tuple:
    if not info.st_ino:
        raise OSError("не удалось установить идентичность файла")
    return info.st_dev, info.st_ino


def _directory_flags() -> int:
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW") or os.listdir not in os.supports_fd or not all(
            f in os.supports_dir_fd for f in (os.open, os.stat, os.mkdir, os.unlink, os.rename, os.link)):
        raise OSError("нет привязанной файловой операции на этой платформе")
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _git_env() -> dict:
    hidden = {"GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_NAMESPACE",
              "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG_PARAMETERS",
              "GIT_CONFIG_COUNT", "GIT_CONFIG", "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM"}
    return {**{k: v for k, v in os.environ.items() if k.upper() not in hidden},
            "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1", "LC_ALL": "C"}


class ProjectTree:
    def __init__(self, root, *, read_only: bool = False, deadline: float | None = None):
        self.root = lexical_root(root)
        self._read_only = read_only
        self._deadline = deadline
        if self.root == Path(self.root.anchor) or ".." in self.root.parts:
            raise BoundaryError(self.root, "нужен точный корень проекта без '..'")
        self._win = None
        if os.name == "nt":
            from project_tree_windows import WindowsFiles
            _windows_parts(self.root.parts[1:], self.root)
            try:
                self._win = WindowsFiles()
            except AttributeError:
                raise BoundaryError(self.root, "Windows не предоставляет нужные операции NTFS") from None
        else:
            self.flags = _directory_flags()
        self._seen: dict[tuple, tuple] = {}
        self._fd: int | None = None
        self._git: tuple | None = None
        self._git_pointer: int | None = None
        self._verify_lock = None

    def __enter__(self):
        # Bind the nearest existing ancestor even when installing into a new directory.
        try:
            fd, depth = self._walk(self.root)
            try:
                if depth == len(self.root.parts):
                    self._fd = self._duplicate_dir(fd)
                if not self._read_only:
                    self._git = self._git_binding(Path(*self.root.parts[:depth]))
            finally:
                self._close_dir(fd)
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_exc):
        if self._git_pointer is not None:
            os.close(self._git_pointer)
            self._git_pointer = None
        if self._fd is not None:
            self._close_dir(self._fd)
            self._fd = None
        if self._win is not None:
            self._win.close()

    def _duplicate_dir(self, fd: int) -> int:
        return fd if self._win is not None else os.dup(fd)

    def _close_dir(self, fd: int) -> None:
        if self._win is None:
            os.close(fd)  # the Windows backend keeps its checked directories pinned until exit

    def _dir_id(self, fd: int) -> tuple:
        return identity(self._win.info(fd) if self._win is not None else os.fstat(fd))

    def bind_lock(self, lock) -> None:
        self._verify_lock = lock.verify_held
        self._before_mutation()

    def release_cached_dirs(self) -> None:
        """Drop pins on checked subdirectories before moving or removing them.

        The Windows backend keeps every checked directory handle open until the
        tree closes. A rename or rmdir of a pinned directory then fails, so a
        relayout that already planned the move silently leaves the old folder
        behind. Root and volume anchors stay pinned: the tree is still usable.
        """
        if self._win is None:
            return
        for key, (_info, handle) in list(self._win._dirs.items()):
            # The project root is cached as (anchor, root name), not as a
            # volume anchor, and self._fd points at exactly that handle.
            # Closing it would leave every later tree operation with a
            # stale descriptor (WinError 6, "handle is invalid").
            if key[0] is None or handle == self._fd:
                continue
            self._win.close_handle(handle)
            del self._win._dirs[key]

    def _before_mutation(self) -> None:
        if self._read_only:
            raise BoundaryError(self.root, "дерево открыто только для чтения метаданных")
        if self._verify_lock is not None:
            try:
                self._verify_lock()
            except OSError as e:
                raise BoundaryError(self.root, f"привязка к замку обновления потеряна: {e}") from None
        if self._git is not None:
            git_dir, index, meta_id, dir_id = self._git
            if self._git_identities(git_dir, index) != (meta_id, dir_id):
                raise BoundaryError(self.root, "привязка к Git-worktree изменилась")
        elif self._find_git_metadata(self.root):
            raise BoundaryError(self.root, "привязка к Git-worktree появилась после проверки")

    def _remember(self, fd: int, key: tuple, path, *, parent: int | None = None) -> None:
        have = self._dir_id(fd)
        if parent is not None and have[0] != self._dir_id(parent)[0]:
            raise BoundaryError(path, "затронутый путь ведёт в другую файловую систему")
        if self._seen.setdefault(key, have) != have:
            raise BoundaryError(path, "проверенный каталог заменён")

    def _open_dir(self, parent: int, name: str, path, *, create: bool = False) -> int:
        try:
            if self._win is not None:
                return self._win.directory(parent, name, create=create)
            if create:
                os.mkdir(name, dir_fd=parent)
            return os.open(name, self.flags, dir_fd=parent)
        except (FileNotFoundError, FileExistsError):
            raise
        except OSError:
            raise BoundaryError(path, "каталог недоступен, является ссылкой или не является каталогом") from None

    def _walk(self, path: Path, *, create: bool = False) -> tuple[int, int]:
        parts = path.parts
        fd = self._win.anchor(path.anchor) if self._win is not None else os.open(path.anchor, self.flags)
        try:
            self._remember(fd, parts[:1], parts[0])
            for i, part in enumerate(parts[1:], 1):
                key = parts[:i + 1]
                path = Path(*key)
                try:
                    child = self._open_dir(fd, part, path)
                except FileNotFoundError:
                    if key in self._seen:
                        raise BoundaryError(path, "проверенный каталог исчез") from None
                    if not create:
                        return fd, i
                    self._before_mutation()
                    child = self._open_dir(fd, part, path, create=True)
                self._close_dir(fd)
                fd = child
                self._remember(fd, key, path)
            return fd, len(parts)
        except BaseException:
            self._close_dir(fd)
            raise

    def ensure_root(self) -> None:
        if self._fd is None:
            self._fd, _ = self._walk(self.root, create=True)
        self.check_root()

    def check_root(self) -> None:
        fd, depth = self._walk(self.root)
        try:
            if self._fd is not None and (depth != len(self.root.parts) or
                                        self._dir_id(fd) != self._dir_id(self._fd)):
                raise BoundaryError(self.root, "привязка к корню проекта потеряна")
        finally:
            self._close_dir(fd)

    @contextmanager
    def directory(self, parts: list[str], *, create: bool = False):
        self.check_root()
        if self._fd is None:
            raise FileNotFoundError(self.root)
        fd = self._duplicate_dir(self._fd)
        try:
            for i, part in enumerate(parts):
                key = (*self.root.parts, *parts[:i + 1])
                path = self.root.joinpath(*parts[:i + 1])
                try:
                    child = self._open_dir(fd, part, path)
                except FileNotFoundError:
                    if key in self._seen:
                        raise BoundaryError(path, "проверенный каталог исчез") from None
                    if not create:
                        raise
                    with self.directory(parts[:i]) as current:
                        if self._dir_id(current) != self._dir_id(fd):
                            raise BoundaryError(path, "родительский каталог заменён")
                    self._before_mutation()
                    child = self._open_dir(fd, part, path, create=True)
                try:
                    self._remember(child, key, path, parent=fd)
                except BaseException:
                    self._close_dir(child)
                    raise
                self._close_dir(fd)
                fd = child
            yield fd
        finally:
            self._close_dir(fd)

    def _file(self, parent: int, name: str, rel: str):
        try:
            if self._win is not None:
                return self._win.file_info(parent, name)
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return None
        except OSError as e:
            raise BoundaryError(rel, f"небезопасный или недоступный файл: {e.strerror or str(e)}") from None
        if is_link(info) or not stat.S_ISREG(info.st_mode):
            raise BoundaryError(rel, "ссылка, junction или не обычный файл")
        return info

    def check_file(self, rel: str):
        parts = parts_of(rel)
        try:
            with self.directory(parts[:-1]) as parent:
                return self._file(parent, parts[-1], rel)
        except FileNotFoundError:
            return None

    def check_dir(self, rel: str) -> bool:
        try:
            with self.directory(parts_of(rel)):
                return True
        except FileNotFoundError:
            return False

    def listing(self, rel: str) -> list[str]:
        try:
            with self.directory(parts_of(rel)) as fd:
                return sorted(self._win.listing(fd) if self._win is not None else os.listdir(fd))
        except FileNotFoundError:
            return []

    def mkdir(self, rel: str) -> None:
        with self.directory(parts_of(rel), create=True):
            pass

    def verify_fd(self, rel: str, fd: int, *, single_link: bool = False):
        try:
            info = self._win.fd_info(fd) if self._win is not None else os.fstat(fd)
            opened = identity(info)
        except OSError as e:
            raise BoundaryError(rel, f"не удалось подтвердить идентичность открытого файла: {e}") from None
        if single_link and info.st_nlink != 1:
            raise BoundaryError(rel, "замку нужна доказанная единственная жёсткая ссылка")
        now = self.check_file(rel)
        if now is not None and not now.st_ino:
            raise BoundaryError(rel, "не удалось установить текущую идентичность файла")
        if not stat.S_ISREG(getattr(info, "st_mode", 0)) or now is None or opened != identity(now):
            raise BoundaryError(rel, "проверенный файл заменён")
        return info

    def open_file(self, rel: str, flags: int) -> int:
        if flags & os.O_TRUNC:
            raise BoundaryError(rel, "нельзя усекать файл при открытии")
        parts = parts_of(rel)
        with self.directory(parts[:-1], create=bool(flags & os.O_CREAT)) as parent:
            self._file(parent, parts[-1], rel)
            if flags & (os.O_CREAT | os.O_WRONLY | os.O_RDWR):
                self._before_mutation()
            fd = (self._win.open_file(parent, parts[-1], flags) if self._win is not None else
                  os.open(parts[-1], flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent))
        try:
            self.verify_fd(rel, fd)
            return fd
        except BaseException:
            os.close(fd)
            raise

    def read(self, rel: str, *, limit: int | None = None) -> bytes:
        with os.fdopen(self.open_file(rel, os.O_RDONLY), "rb") as source:
            if limit is None:
                return source.read()
            data = source.read(limit + 1)
            self.verify_fd(rel, source.fileno())
            if len(data) > limit:
                raise BoundaryError(rel, "превышен лимит размера метаданных")
            return data

    def _check_parent(self, parts: list[str], parent: int, rel: str):
        with self.directory(parts[:-1]) as current:
            if self._dir_id(current) != self._dir_id(parent):
                raise BoundaryError(rel, "родительский каталог заменён")
        return self._file(parent, parts[-1], rel)

    def write(self, rel: str, data, *, exclusive: bool = False, mode: int | None = None, before_publish=None) -> None:
        """Atomic replacement or atomic no-replace, with the temp file in the same directory."""
        parts = parts_of(rel)
        name = parts[-1]
        temp = f".{uuid4().hex}.aurora-tmp"
        with self.directory(parts[:-1], create=True) as parent:
            old = self._file(parent, name, rel)
            if exclusive and old is not None:
                raise FileExistsError(rel)
            self._before_mutation()
            if self._win is not None:
                try:
                    self._write_windows(parent, parts, rel, temp, old, data, exclusive, before_publish)
                except (BoundaryError, FileExistsError, FileNotFoundError):
                    raise
                except OSError as e:
                    raise BoundaryError(rel, e.strerror or str(e)) from None
                return
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
            tmp_info = os.fstat(fd)
            try:
                with os.fdopen(fd, "wb") as out:
                    if callable(data):
                        data(out)
                    else:
                        out.write(data)
                    os.fchmod(out.fileno(), mode if mode is not None else stat.S_IMODE(old.st_mode) if old else 0o644)
                    out.flush()
                    os.fsync(out.fileno())
                self._before_mutation()
                current = self._check_parent(parts, parent, rel)
                self._check_temp(parent, temp, tmp_info, rel)
                if before_publish is not None:
                    before_publish()
                if exclusive:
                    os.link(temp, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                else:
                    if (identity(old) if old else None) != (identity(current) if current else None):
                        raise BoundaryError(rel, "файл назначения заменён при подготовке записи")
                    os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
                    temp = ""
                os.fsync(parent)
            finally:
                if temp:
                    # If the directory was detached, do not even clean up in it.
                    self._before_mutation()
                    self._check_parent(parts, parent, rel)
                    self._check_temp(parent, temp, tmp_info, rel)
                    os.unlink(temp, dir_fd=parent)

    def _write_windows(self, parent, parts, rel, temp, old, data, exclusive, before_publish):
        win = self._win
        fd = win.open_file(parent, temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, deletable=True)
        published = False
        try:
            with os.fdopen(fd, "wb", closefd=False) as out:
                if callable(data):
                    data(out)
                else:
                    out.write(data)
                out.flush()
                os.fsync(fd)
            self._before_mutation()
            current = self._check_parent(parts, parent, rel)
            if not exclusive and (identity(old) if old else None) != (identity(current) if current else None):
                raise BoundaryError(rel, "файл назначения заменён при подготовке записи")
            if before_publish is not None:
                before_publish()
            # Rename only the name inside the pinned directory. The temporary
            # descriptor is the source and no destination leaf is opened for writing.
            win.publish(fd, parent, parts[-1], replace=not exclusive and old is not None)
            published = True
        finally:
            try:
                if not published:
                    self._before_mutation()
                    self._check_parent(parts, parent, rel)
                    win.discard(fd)
            finally:
                os.close(fd)

    @staticmethod
    def _check_temp(parent: int, name: str, expected, rel: str) -> None:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if identity(info) != identity(expected):
            raise BoundaryError(rel, "временный файл заменён")

    def unlink(self, rel: str) -> None:
        parts = parts_of(rel)
        try:
            with self.directory(parts[:-1]) as parent:
                self._before_mutation()
                old = self._check_parent(parts, parent, rel)
                if old is not None and self._win is not None:
                    self._win.unlink(parent, parts[-1], old)
                elif old is not None:
                    os.unlink(parts[-1], dir_fd=parent)
        except FileNotFoundError:
            pass

    def _run_git(self, root: Path, *args: str, data: bytes | None = None) -> subprocess.CompletedProcess:
        left = min(20, self._deadline - time.monotonic()) if self._deadline is not None else 20
        if left <= 0:
            raise BoundaryError(root, "истёк лимит времени проверки Git")
        try:
            return subprocess.run(["git", "-C", str(root), *args], input=data, env=_git_env(),
                                  capture_output=True, timeout=left, check=False)
        except subprocess.TimeoutExpired:
            raise BoundaryError(root, "истёк лимит времени проверки Git") from None
        except (OSError, subprocess.SubprocessError):
            raise BoundaryError(root, "проверка Git недоступна") from None

    @staticmethod
    def _find_git_metadata(probe: Path) -> bool:
        for folder in (probe, *probe.parents):
            try:
                (folder / ".git").lstat()
                return True
            except FileNotFoundError:
                continue
        return False

    def _git_binding(self, probe: Path) -> tuple | None:
        if probe == self.root and self._fd is not None:
            self._git_metadata()
        cp = self._run_git(probe, "rev-parse", "--show-toplevel", "--absolute-git-dir", "--git-path", "index")
        if cp.returncode != 0:
            if b"not a git repository" not in cp.stderr or self._find_git_metadata(probe):
                raise BoundaryError(self.root, "не удалось доказать привязку к Git-worktree")
            return None                       # standalone, not nested in an existing Git worktree
        lines = cp.stdout.splitlines()
        if len(lines) != 3 or Path(os.fsdecode(lines[0])) != self.root:
            raise BoundaryError(self.root, "выбранный каталог не корень этого Git-worktree")
        git_dir = Path(os.fsdecode(lines[1]))
        index = self.root / os.fsdecode(lines[2])
        return git_dir, index, *self._git_identities(git_dir, index)

    def _git_metadata(self):
        meta = self.root / ".git"
        try:
            info = meta.lstat()
        except FileNotFoundError:
            return None
        if is_link(info) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise BoundaryError(meta, "небезопасные метаданные Git-worktree")
        return info

    def _read_git_pointer(self) -> bytes:
        if self._win is None:
            with os.fdopen(self.open_file(".git", os.O_RDONLY), "rb") as source:
                return source.read(32769)
        if self._git_pointer is None:
            with self.directory([]) as parent:
                self._git_pointer = self._win.open_git_pointer(parent)
        self.verify_fd(".git", self._git_pointer)
        os.lseek(self._git_pointer, 0, os.SEEK_SET)
        return os.read(self._git_pointer, 32769)

    def _git_identities(self, git_dir: Path, index: Path) -> tuple:
        meta = self.root / ".git"
        if not git_dir.is_absolute() or ".." in git_dir.parts or index != git_dir / "index":
            raise BoundaryError(meta, "небезопасное расположение индекса Git-worktree")
        info = self._git_metadata()
        if info is None:
            raise BoundaryError(meta, "привязка к Git-worktree потеряна")
        if stat.S_ISREG(info.st_mode):
            # A linked-worktree pointer is text. Compare its actual value as
            # well as inode, so in-place rewrites cannot redirect Git reads.
            pointer = self._read_git_pointer()
            if len(pointer) > 32768 or not pointer.startswith(b"gitdir: "):
                raise BoundaryError(meta, "небезопасный указатель Git-worktree")
            points_to = self.root / os.fsdecode(pointer[8:].rstrip(b"\r\n"))
            if Path(os.path.abspath(points_to)) != git_dir:
                raise BoundaryError(meta, "указатель Git-worktree изменился")
        else:
            pointer = b""
            if git_dir != meta:
                raise BoundaryError(meta, "каталог Git не принадлежит этому worktree")
        fd, depth = self._walk(git_dir)
        try:
            if depth != len(git_dir.parts):
                raise BoundaryError(meta, "каталог Git-worktree недоступен")
            if pointer:
                self._require_worktree_backlink(fd, meta)
            self._file(fd, "index", ".git/index")
            return (identity(info), pointer), self._dir_id(fd)
        finally:
            self._close_dir(fd)

    def _require_worktree_backlink(self, parent: int, meta: Path) -> None:
        """A linked worktree names this .git back in <gitdir>/gitdir.

        Git refuses a worktree whose back link names another tree. Without the
        reverse check a copied .git file could redirect HEAD and index reads
        into a different working tree while the forward pointer looks valid.
        """
        rel = ".git/worktrees/gitdir"
        if self._file(parent, "gitdir", rel) is None:
            return  # --separate-git-dir keeps no back link; Git itself allows it
        text = os.fsdecode(self._read_pointer(parent, "gitdir", rel, 32769)).rstrip("\r\n")
        if not text or "\n" in text or "\r" in text or "\x00" in text or len(text) > 4096:
            raise BoundaryError(meta, "недействительная обратная привязка Git-worktree")
        if not os.path.isabs(text):
            raise BoundaryError(meta, "недействительная обратная привязка Git-worktree")
        back = Path(text)
        same = os.path.abspath(back) == os.path.abspath(meta)
        if not same:
            same = os.path.realpath(back) == os.path.realpath(meta)
        if not same:
            raise BoundaryError(meta, "обратная привязка Git-worktree указывает на другое дерево")

    def _read_pointer(self, parent: int, name: str, rel: str, limit: int) -> bytes:
        info = self._file(parent, name, rel)
        if info is None:
            return b""
        if self._win is None:
            fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent)
        else:
            fd = self._win.open_file(parent, name, os.O_RDONLY)
        try:
            opened = self._win.fd_info(fd) if self._win is not None else os.fstat(fd)
            if identity(opened) != identity(info):
                raise BoundaryError(rel, "файл привязки заменён при чтении")
            data = os.read(fd, limit + 1)
            if len(data) > limit:
                raise BoundaryError(rel, "превышен лимит размера привязки")
            return data
        finally:
            os.close(fd)

    @property
    def has_git(self) -> bool:
        return self._git is not None

    def check_git_config(self) -> bool:
        # Linked worktrees share config with other projects. Never write their common metadata.
        meta = self.root / ".git"
        if not self.has_git or not meta.is_dir():
            return False
        self.check_dir(".git")
        if self._git[0] != meta:
            return False
        self.check_file(".git/config")
        return True

    def verify_git(self) -> None:
        self.check_root()
        if self._git_binding(self.root) != self._git:
            raise BoundaryError(self.root, "привязка к Git-worktree изменилась")

    def git(self, *args: str, data: bytes | None = None) -> subprocess.CompletedProcess:
        self.verify_git()
        if not self.has_git:
            raise BoundaryError(self.root, "для проверки назначения нужен Git-worktree")
        result = self._run_git(self.root, *args, data=data)
        self.verify_git()
        return result
