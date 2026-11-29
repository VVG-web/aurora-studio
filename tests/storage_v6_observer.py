"""Test-only sitecustomize, copied into temporary PYTHONPATH by storage_v6_fixtures.

The CLI and kit files stay unmodified. Observe filesystem operations, not migration helpers.
Fault injection is opt-in and scoped to one path inside the disposable fixture.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

_WATCH = json.loads(os.environ.get("AURORA_AC_WATCH", "{}"))
_ROOT = Path(_WATCH["root"]) if _WATCH else None
_STAMP = ".aurora/state/aurora_version.txt"
_STATE = ".aurora/state"
_LOCK = ".aurora/state/update.lock"
_ATTEMPT = ".aurora/state/storage-migration.json"
_ENGINE_MARK = ".aurora/engine_version.txt"
_OLD_STAMP = "AuroraKnowledgeDB/meta/aurora_version.txt"
_OLD_LOG = "AuroraKnowledgeDB/meta/run_log.md"
_NEW_LOG = ".aurora/state/run_log.md"
_IGNORE_SEEN = False
_STATE_PUBLICATIONS = set()
_NOTICES = []
_FD_PATHS: dict[int, Path] = {}
_WRITE = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


def _emit(*data):
    with open(os.environ["AURORA_AC_LOG"], "a", encoding="utf-8") as stream:
        stream.write(json.dumps(data) + "\n")


def _lose_binding():
    # Renaming `.git` fails on Windows while Git or a scanner holds the directory
    # open. Losing HEAD is the same boundary from the updater's point of view and
    # leaves the index in place, so the fixture stays a real worktree.
    (_ROOT / ".git" / "HEAD").unlink(missing_ok=True)
    _emit("binding-lost")


def _path_at(path, fd, parent: Path, *, descendants=False):
    if not isinstance(path, (str, bytes)):
        return None
    here = Path(os.fsdecode(path))
    if here.is_absolute() or fd in (None, -1):
        return here.absolute()
    st = os.fstat(fd)
    for base in (parent, *parent.parents):
        if not base.is_relative_to(_ROOT):
            break
        if base.is_dir() and os.path.samestat(base.stat(), st):
            return base / here
    if descendants:
        # Resolve relative publish operations below state without depending on the receipt's name.
        for base, _, _ in os.walk(parent):
            folder = Path(base)
            if os.path.samestat(folder.stat(), st):
                return folder / here
    return None


def _check_ignore():
    global _IGNORE_SEEN
    _IGNORE_SEEN = True
    results = []
    for rel in (_STAMP, ".aurora/state/run_log.md", ".aurora/cache/embeddings.bin"):
        results.append(_ignore_code(rel))
    _emit("ignore-before-write", results)


def _ignore_code(rel):
    return subprocess.run(["git", "-C", str(_ROOT), "check-ignore", "--no-index", "-q", "--", rel],
                          capture_output=True, stdin=subprocess.DEVNULL, timeout=10, check=False).returncode


def _observe_publish(args):
    src, dst, src_fd, dst_fd = args
    dest = _path_at(dst, dst_fd, _ROOT / _STATE, descendants=_WATCH.get("v9", False))
    if dest == _ROOT / _STAMP:
        pending = _path_at(src, src_fd, dest.parent)
        _before_stamp(_text(pending))
    elif _WATCH.get("v9") and dest and dest.is_relative_to(_ROOT / _STATE):
        pending = _path_at(src, src_fd, dest.parent)
        if pending and pending.is_file():
            _record_state(dest, pending.read_bytes())


def _record_state(path, data):
    rel = path.relative_to(_ROOT).as_posix()
    _STATE_PUBLICATIONS.add(rel)
    _emit("state-publish", rel, hashlib.sha256(data).hexdigest())


def _state_at_stamp():
    for rel in sorted(_STATE_PUBLICATIONS):
        path = _ROOT / rel
        if path.is_file() and not path.is_symlink():
            _emit("state-at-stamp", rel, hashlib.sha256(path.read_bytes()).hexdigest(), _ignore_code(rel))


def _before_stamp(version):
    stamp = _ROOT / _STAMP
    unmatched = [old for old, new in _WATCH.get("copies", {}).items() if not _same_bytes(_ROOT / old, _ROOT / new)]
    engine_rel = _WATCH.get("engine_probe", ".aurora/scripts/aurora_update.py")
    kit = Path(_WATCH["kit"])
    original, installed = kit / engine_rel.removeprefix(".aurora/"), _ROOT / engine_rel
    staged = original.is_file() and installed.is_file() and _lf(original) == _lf(installed)
    if _WATCH.get("v9") and not stamp.exists():
        _state_at_stamp()
    if _WATCH.get("notice"):
        _emit("before-stamp-output", "".join(_NOTICES))
    if rels := _WATCH.get("legacy_ignores"):
        _emit("legacy-ignores", {rel: _ignore_code(rel) for rel in rels})
    _emit("publish", version, staged, unmatched, stamp.exists(), _text(_ROOT / _OLD_STAMP))
    if not stamp.exists():
        if _WATCH.get("publish_writer"):
            _late_writer(_ROOT / _OLD_LOG, (_ROOT / _OLD_LOG).read_bytes(), _WATCH["publish_writer"])
        if _WATCH.get("future_report"):
            _write_future_report()
    if _WATCH.get("interrupt") == "publish":
        raise OSError(errno.EIO, "injected publication interruption", str(stamp))


def _lf(path):
    return path.read_bytes().replace(b"\r\n", b"\n")


def _text(path):
    return path.read_text(encoding="utf-8").strip() if path and path.is_file() else None


def _same_bytes(left, right):
    return left.is_file() and right.is_file() and left.read_bytes() == right.read_bytes()


def _same_path(left, right) -> bool:
    return os.path.normcase(os.path.realpath(os.fspath(left))) == \
        os.path.normcase(os.path.realpath(os.fspath(right)))


def _file_for_fd(fd, paths):
    known = _FD_PATHS.get(fd)
    if known is not None:
        return next((path for path in paths if _same_path(path, known)), None)
    value = os.fstat(fd)
    return next((path for path in paths if path.is_file() and os.path.samestat(path.stat(), value)), None)


def _observe_remove(args):
    for old in (*_WATCH.get("copies", {}), _OLD_STAMP):
        path = _ROOT / old
        if _path_at(args[0], args[1], path.parent) == path:
            _emit("remove", old, _text(_ROOT / _STAMP))
            return


def _observe_first_local_write(event, args):
    if event == "open" and args[2] & _WRITE:
        dest, fd = args[0], None
    elif event == "os.mkdir":
        dest, fd = args[0], args[2]
    elif event == "os.rename":
        dest, fd = args[1], args[3]
    else:
        return
    path = _path_at(dest, fd, _ROOT)
    if path is not None and path.is_relative_to(_ROOT / ".aurora"):
        _check_ignore()


def _audit(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto", "socket.bind"):
        raise RuntimeError("network disabled in RFC 0003 acceptance fixture")
    if not _WATCH:
        return
    if event == "cpython.run_file":
        _emit("main", args[0])
    if event in ("os.rename", "os.link") and "copies" in _WATCH:
        _observe_publish(args)
    if event == "os.remove" and "copies" in _WATCH:
        _observe_remove(args)
    if _WATCH.get("ignore") and not _IGNORE_SEEN:
        _observe_first_local_write(event, args)


def _mock_lock_metadata():
    def fault(value):
        _emit("lock-fstat", _WATCH["lock_metadata"], value.st_nlink)
        if _WATCH["lock_metadata"] == "error":
            raise OSError(errno.EIO, "injected unavailable lock metadata")
        return "st_nlink", 0

    _watch_fd_metadata(_LOCK, fault)


def _mock_independence_metadata():
    def fault(value):
        _emit("file-identity", _OLD_LOG, bool(value.st_ino))
        return "st_ino", 0

    _watch_fd_metadata(_OLD_LOG, fault)


def _watch_fd_metadata(rel, fault):
    # Leave os.stat unchanged: ProjectTree checks its identity in os.supports_dir_fd.
    real_fstat = os.fstat
    fixture = (_ROOT / rel).stat()

    def fstat(fd):
        value = real_fstat(fd)
        if not os.path.samestat(fixture, value):
            return value
        field, replacement = fault(value)
        fields = list(value)
        fields[{"st_ino": 1, "st_nlink": 3}[field]] = replacement
        return os.stat_result(fields, {name: getattr(value, name) for name in ("st_atime_ns", "st_mtime_ns", "st_ctime_ns")})

    if os.name == "nt":
        _mock_native_metadata(rel, fault)
    os.fstat = fstat


def _mock_native_metadata(rel, fault):
    sys.path.insert(0, str(Path(_WATCH["kit"]) / "scripts"))
    try:
        from project_tree_windows import WindowsFiles
    finally:
        sys.path.pop(0)
    fd_info = WindowsFiles.fd_info

    def native_info(fs, fd):
        value = fd_info(fs, fd)
        path = Path(fs._path(fs.crt.get_osfhandle(fd), 0).removeprefix("\\\\?\\"))
        if path != _ROOT / rel:
            return value
        field, replacement = fault(value)
        return value._replace(**{field: replacement})

    WindowsFiles.fd_info = native_info


def _observe_stream(stream, path, after_read):
    """Observe a binary fdopen stream only after its complete input has been read."""
    read = stream.read
    chunks = bytearray()

    def traced_read(size=-1):
        data = read(size)
        if data:
            chunks.extend(data)
        if size is None or size < 0 or (size > 0 and data == b""):
            after_read(path, bytes(chunks))
        return data

    stream.read = traced_read


def _watch_fdopen(paths, after_read):
    fdopen = os.fdopen

    def open_stream(fd, *args, **kwargs):
        stream = fdopen(fd, *args, **kwargs)
        if stream.mode == "rb" and (path := _file_for_fd(fd, paths)) is not None:
            _observe_stream(stream, path, after_read)
        return stream

    os.fdopen = open_stream


def _in_comparison_window(kit, expected_engine):
    # The isolated probe has no kit. A public update also compares both copies
    # during admission, before the candidate engine is marked as applied.
    if (_ROOT / _STAMP).exists():
        return False
    return not kit or (expected_engine is not None and _text(_ROOT / _ENGINE_MARK) == expected_engine)


def _trace_fd_reads(read_fd, paths, after_read):
    pending = {}

    def fd_read(fd, n):
        data = read_fd(fd, n)
        if n <= 0 or (path := _file_for_fd(fd, paths)) is None:
            return data
        # os.read returns one chunk, not a whole input. A zero-byte EOF
        # completes the current stream; it must not replace its last chunk.
        pos = os.lseek(fd, 0, os.SEEK_CUR) - len(data)
        key = (fd, path)
        if pos == 0:
            pending[key] = bytearray()
        chunks = pending.get(key)
        if chunks is None or len(chunks) != pos:
            pending.pop(key, None)
        elif data:
            chunks.extend(data)
        else:
            pending.pop(key)
            after_read(path, bytes(chunks))
        return data

    return fd_read


def _after_comparison_input():
    """Run the fault on two matching, complete inputs in the late comparison window."""
    paths = source, dest = _ROOT / _OLD_LOG, _ROOT / _NEW_LOG
    read_bytes, read_fd = Path.read_bytes, os.read
    kit = _WATCH.get("kit")
    if kit:
        # NTFS descriptors need not expose a usable os.fstat inode. Map every
        # ProjectTree open to its path, so the two equal inputs stay distinct.
        sys.path.insert(0, str(Path(kit) / "scripts"))
        try:
            from project_tree import ProjectTree

            open_file = ProjectTree.open_file

            def watched_open(self, rel, flags):
                fd = open_file(self, rel, flags)
                _FD_PATHS[fd] = Path(self.root) / rel
                return fd

            ProjectTree.open_file = watched_open
            if os.name == "nt":
                from project_tree_windows import WindowsFiles

                native_open = WindowsFiles.open_file

                def watched_native(self, parent, name, flags, **kwargs):
                    fd = native_open(self, parent, name, flags, **kwargs)
                    try:
                        full = self._path(self.crt.get_osfhandle(fd), 0)
                        _FD_PATHS[fd] = Path(full.removeprefix("\\\\?\\"))
                    except OSError:
                        pass
                    return fd

                WindowsFiles.open_file = watched_native
        finally:
            sys.path.pop(0)
        close = os.close

        def close_fd(fd):
            _FD_PATHS.pop(fd, None)
            return close(fd)

        os.close = close_fd
    expected_engine = _text(Path(kit) / "VERSION") if kit else None
    observed = {}
    fired = False

    def match():
        return (source in observed and dest in observed and observed[source] == observed[dest]
                and all(path.is_file() and read_bytes(path) == observed[path] for path in paths))

    def after_read(path, data):
        nonlocal fired
        if fired or path not in paths or not _in_comparison_window(kit, expected_engine):
            return
        observed[path] = data
        if not match():
            return
        fired = True
        _lose_binding()

    def path_read(path):
        data = read_bytes(path)
        after_read(path.absolute(), data)
        return data

    if kit:
        sys.path.insert(0, str(Path(kit) / "scripts"))
        try:
            from storage_migration import pair_digests, verified_baseline

            def watched_baseline(tree, entries, budget, git):
                nonlocal fired
                _emit("baseline-seen", len(entries))
                if (not fired and _in_comparison_window(kit, expected_engine)
                        and any(_same_path(tree.root / entry.source, source)
                                and _same_path(tree.root / entry.destination, dest)
                                for entry in entries)):
                    fired = True
                    _lose_binding()
                return verified_baseline(tree, entries, budget, git)

            def watched_pair(tree, entry, budget, **kwargs):
                nonlocal fired
                result = pair_digests(tree, entry, budget, **kwargs)
                if (not fired and _same_path(tree.root / entry.source, source)
                        and _same_path(tree.root / entry.destination, dest)
                        and result[0] == result[1]
                        and _in_comparison_window(kit, expected_engine)):
                    fired = True
                    _lose_binding()
                return result

            import storage_migration
            storage_migration.pair_digests = watched_pair
            storage_migration.verified_baseline = watched_baseline
        finally:
            sys.path.pop(0)

    Path.read_bytes, os.read = path_read, _trace_fd_reads(read_fd, paths, after_read)
    _watch_fdopen(paths, after_read)


def _fixture_env():
    # The peer process inherits the sandbox but not the updater's observations/faults.
    return {k: v for k, v in os.environ.items() if k not in {"AURORA_AC_WATCH", "AURORA_AC_LOG"}}


def _legacy_process(kit, code, *args):
    return subprocess.run([sys.executable, "-c", code, kit, str(_ROOT), *args], env=_fixture_env(), cwd=_ROOT,
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=20, check=False)


def _late_writer(source, old_bytes, kit):
    code = '''
import sys
sys.path.insert(0, sys.argv[1] + "/cockpit")
import aurora_cockpit as panel
panel.write_runlog(sys.argv[2], "kit:list", 0, "late-legacy-writer", secs=6)
'''
    cp = _legacy_process(kit, code)
    changed = source.is_file() and source.read_bytes() != old_bytes
    _emit("late-writer", cp.returncode, changed)


def _write_future_report():
    kit, date = _WATCH["future_report"]
    target = _ROOT / "Artifacts/reports" / f"{date}_report_aurora-install.md"
    assert not target.exists(), "the archived report must be created after inventory"
    code = '''
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1] + "/scripts")
import install_aurora as old
old.TODAY = sys.argv[3]
old.Installer(Path(sys.argv[2]), "Late report", "Acceptance", None, None, False, False).write_report()
'''
    cp = _legacy_process(kit, code, date)
    _emit("late-report", cp.returncode, target.is_file(), (_ROOT / _STAMP).exists(),
          _ignore_code(target.relative_to(_ROOT).as_posix()))


def _inspect_running_ui():
    record = json.loads((_ROOT / _ATTEMPT).read_bytes())
    if record.get("phase") != "running" or record.get("pid") != os.getpid():
        return
    present = (_ROOT / _STAMP).exists()
    # Same neutral cwd as the ordinary UI fixture. The Python open audit does not
    # carry dir_fd, so relative ProjectTree names are classified by their real fds.
    cp = subprocess.run(_WATCH["running_ui"], env=_fixture_env(), cwd=_ROOT.parent, capture_output=True,
                        stdin=subprocess.DEVNULL, timeout=45, encoding="utf-8", check=False)
    _emit("running-ui", present, cp.returncode, cp.stdout, cp.stderr)


def _watch_tree_writes(tree_type, native=None):
    write = tree_type.write
    version = None

    def tree_write(tree, rel, data, **kwargs):
        nonlocal version
        is_stamp = tree.root == _ROOT and rel == _STAMP
        if is_stamp and isinstance(data, bytes):
            version = data.decode("utf-8").strip()
        result = write(tree, rel, data, **kwargs)
        if native and tree.root == _ROOT and rel.startswith(_STATE + "/") and not is_stamp:
            _record_state(tree.root / rel, (tree.root / rel).read_bytes())
        if _WATCH.get("running_ui") and tree.root == _ROOT and rel == _ATTEMPT:
            _inspect_running_ui()
        if is_stamp and _WATCH.get("interrupt") == "after-publish":
            _emit("after-publish", _text(_ROOT / _STAMP))
            raise OSError(errno.EIO, "injected interruption after publication", str(_ROOT / _STAMP))
        return result

    tree_type.write = tree_write
    if native:
        _watch_native_paths(native, lambda: version)


def _watch_native_paths(native, stamp_version):
    publish, unlink = native.publish, native.unlink

    def path_at(fs, parent, name):
        return Path(fs._path(parent, 0).removeprefix("\\\\?\\")) / name

    def publish_path(fs, fd, parent, name, **kwargs):
        if path_at(fs, parent, name) == _ROOT / _STAMP:
            _before_stamp(stamp_version())
        return publish(fs, fd, parent, name, **kwargs)

    def unlink_path(fs, parent, name, expected):
        path = path_at(fs, parent, name)
        if path.is_relative_to(_ROOT):
            _observe_remove((str(path), None))
        return unlink(fs, parent, name, expected)

    native.publish, native.unlink = publish_path, unlink_path


def _install_cut_points():
    sys.path.insert(0, str(Path(_WATCH["kit"]) / "scripts"))
    try:
        from project_tree import ProjectTree

        native = None
        if os.name == "nt":
            from project_tree_windows import WindowsFiles

            native = WindowsFiles
        _watch_tree_writes(ProjectTree, native)
    finally:
        sys.path.pop(0)


def _limit_migration_bytes(limit):
    sys.path.insert(0, str(Path(_WATCH["kit"]) / "scripts"))
    try:
        import storage_migration_status
    finally:
        sys.path.pop(0)
    assert 0 < limit < storage_migration_status.MIGRATION_BYTES
    storage_migration_status.MIGRATION_BYTES = limit
    _emit("migration-byte-limit", limit)


def _observe_output(stream):
    write = stream.write

    def traced(text):
        _NOTICES.append(text)
        return write(text)

    stream.write = traced


def _expire_at_payload_read():
    source = _ROOT / _OLD_LOG
    first_read = False
    normal_read, normal_bytes = os.read, Path.read_bytes

    def expire(path, data):
        nonlocal first_read
        if path == source and data and not first_read:
            first_read = True
            _emit("comparison-clock-expired", _OLD_LOG)

    def read(fd, n):
        result = normal_read(fd, n)
        if not first_read and result:
            expire(_file_for_fd(fd, (source,)), result)
        return result

    def read_bytes(path):
        result = normal_bytes(path)
        expire(path.absolute(), result)
        return result

    def clock(original, ns):
        return lambda: original() + (86400 * (10**9 if ns else 1) if first_read else 0)

    os.read, Path.read_bytes = read, read_bytes
    _watch_fdopen((source,), expire)
    for name in ("monotonic", "perf_counter", "time", "monotonic_ns", "perf_counter_ns", "time_ns"):
        setattr(time, name, clock(getattr(time, name), name.endswith("_ns")))


def _watch_project_tree():
    """Catch the first `.aurora` write even when WindowsFiles uses native calls.

    The audit hook sees Python `open`/`mkdir`/`rename`; NTFS writes go through
    `ProjectTree.write`, which is the one Python choke point on every platform.
    """
    import importlib.abc
    from importlib.machinery import PathFinder

    class Finder(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if fullname != "project_tree":
                return None
            try:
                sys.meta_path.remove(self)
            except ValueError:
                pass
            spec = PathFinder.find_spec(fullname, path)
            if spec is None or spec.loader is None:
                return None
            execute = spec.loader.exec_module

            def watched_execute(module):
                execute(module)
                tree = getattr(module, "ProjectTree", None)
                if tree is None or getattr(tree, "_aurora_first_write_watch", False):
                    return
                write = tree.write

                def watched_write(self, rel, *args, **kwargs):
                    if not _IGNORE_SEEN and str(rel).startswith(".aurora"):
                        _check_ignore()
                    return write(self, rel, *args, **kwargs)

                tree.write = watched_write
                tree._aurora_first_write_watch = True

            spec.loader.exec_module = watched_execute
            return spec

    sys.meta_path.insert(0, Finder())


if _WATCH.get("lock_metadata"):
    _mock_lock_metadata()
if _WATCH.get("file_identity"):
    _mock_independence_metadata()
if _WATCH.get("lose_binding"):
    _after_comparison_input()
if _WATCH.get("v9") and (os.name == "nt" or _WATCH.get("interrupt") == "after-publish" or _WATCH.get("running_ui")):
    _install_cut_points()
if _WATCH.get("migration_byte_limit"):
    _limit_migration_bytes(_WATCH["migration_byte_limit"])
if _WATCH.get("notice"):
    _observe_output(sys.stdout)
    _observe_output(sys.stderr)
if _WATCH.get("expire_comparison"):
    _expire_at_payload_read()
if _WATCH.get("ignore"):
    _watch_project_tree()
sys.addaudithook(_audit)
