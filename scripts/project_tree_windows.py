"""Windows project-tree primitives: local NTFS and handle-relative operations.

No Win32 path-based mutation. NtCreateFile resolves a single component from an
already checked directory, with reparsing disabled. Keep checked directories
open without FILE_SHARE_DELETE until the caller releases the project tree.
"""
from __future__ import annotations

import ctypes as C
import os
import re
import stat
from collections import namedtuple
from ctypes import wintypes as W

# NT interfaces use fixed-width integers and pointer-sized handles on both ABIs.
_U32, _I32, _PTR = C.c_uint32, C.c_int32, C.c_void_p
_SHARE_READ, _SHARE_READ_WRITE, _SHARE_DELETE = 1, 3, 4
_DELETE, _LIST_DIRECTORY, _TRAVERSE, _READ_ATTR, _SYNC = 0x10000, 1, 0x20, 0x80, 0x100000
_READ, _WRITE = 0x80000000, 0x40000000
_FILE_OPEN, _FILE_CREATE, _FILE_OPEN_IF = 1, 2, 3
_OPEN_EXISTING, _WIN_OPEN_DIRECTORY = 3, 0x02200000  # BACKUP_SEMANTICS | OPEN_REPARSE_POINT
_DIR, _NON_DIR = 0x1, 0x40
_SYNC_NONALERT, _OPEN_REPARSE_POINT = 0x20, 0x200000
_CASE_INSENSITIVE, _DONT_REPARSE = 0x40, 0x1000
_REPARSE_POINT, _DIRECTORY_ATTRIBUTE = 0x400, 0x10
_FILE_NAMES_INFORMATION, _FILE_RENAME_INFORMATION, _FILE_DISPOSITION_INFORMATION = 12, 10, 13
_NO_MORE_FILES, _NO_SUCH_FILE = 0x80000006, 0xC000000F
_VOLUME_PREFIX = "\\\\?\\Volume{"
_VOLUME_GUID = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")
Info = namedtuple("Info", "st_dev st_ino st_mode st_nlink st_size st_mtime_ns st_ctime_ns")


class _UnicodeName(C.Structure):
    _fields_ = [("length", C.c_ushort), ("capacity", C.c_ushort), ("buffer", _PTR)]


class _ObjectAttributes(C.Structure):
    _fields_ = [("length", _U32), ("root", _PTR), ("name", C.POINTER(_UnicodeName)),
                ("attributes", _U32), ("security", _PTR), ("qos", _PTR)]


class _IoStatus(C.Structure):
    _fields_ = [("status_or_pointer", _PTR), ("information", C.c_size_t)]


class _FileInfo(C.Structure):
    _fields_ = [(field, _U32) for field in (
        "attributes", "created_low", "created_high", "accessed_low", "accessed_high",
        "written_low", "written_high", "volume", "size_high", "size_low", "links", "id_high", "id_low")]


class _Rename(C.Structure):
    _fields_ = [("replace", _U32), ("root", _PTR), ("length", _U32), ("name", C.c_uint16 * 1)]


def _api(library, name, result, *args):
    function = getattr(library, name)
    function.restype, function.argtypes = result, args
    return function


def component_bytes(name: str) -> bytes:
    stem = name.partition(".")[0].rstrip(" ").upper()
    if (not name or name.endswith((".", " ")) or any(c in '<>:"/\\|?*' or ord(c) < 32 for c in name)
            or re.fullmatch(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]", stem)):
        raise OSError(f"{name!a}: неоднозначное имя Windows")
    try:
        data = name.encode("utf-16-le")
    except UnicodeEncodeError:
        raise OSError(f"{name!a}: недопустимое имя UTF-16") from None
    if len(data) > 510:
        raise OSError(f"{name!a}: слишком длинный компонент пути NTFS")
    return data


def _rename_buffer(parent: int, name: str, replace: bool):
    data = component_bytes(name)
    offset = _Rename.name.offset
    buf = C.create_string_buffer(max(C.sizeof(_Rename), offset + len(data) + 2))
    header = _Rename.from_buffer(buf)
    header.replace, header.root, header.length = int(replace), parent, len(data)
    C.memmove(C.addressof(buf) + offset, data, len(data))
    return buf


def _is_volume_root(path: str) -> bool:
    path = path.removesuffix("\\")
    return (path.startswith(_VOLUME_PREFIX) and path.endswith("}")
            and _VOLUME_GUID.fullmatch(path[len(_VOLUME_PREFIX):-1]) is not None)


class WindowsFiles:
    def __init__(self):
        import msvcrt

        self.crt = msvcrt
        self._dirs: dict[tuple[int | None, str], tuple[Info, int]] = {}
        self._anchors: dict[str, str] = {}
        k32, nt = C.WinDLL("kernel32", use_last_error=True), C.WinDLL("ntdll")
        self.close_handle = _api(k32, "CloseHandle", W.BOOL, _PTR)
        self._open_anchor = _api(k32, "CreateFileW", _PTR, W.LPCWSTR, _U32, _U32, _PTR, _U32, _U32, _PTR)
        self._drive_type = _api(k32, "GetDriveTypeW", _U32, W.LPCWSTR)
        self._volume_info = _api(k32, "GetVolumeInformationByHandleW", W.BOOL, _PTR, W.LPWSTR, _U32, _PTR,
                                 _PTR, _PTR, W.LPWSTR, _U32)
        self._final_name = _api(k32, "GetFinalPathNameByHandleW", _U32, _PTR, W.LPWSTR, _U32, _U32)
        self._compare_name = _api(k32, "CompareStringOrdinal", C.c_int, W.LPCWSTR, C.c_int, W.LPCWSTR,
                                  C.c_int, W.BOOL)
        self._file_type = _api(k32, "GetFileType", _U32, _PTR)
        self._file_info = _api(k32, "GetFileInformationByHandle", W.BOOL, _PTR, C.POINTER(_FileInfo))
        self._nt_error = _api(nt, "RtlNtStatusToDosError", _U32, _I32)
        self._create = _api(nt, "NtCreateFile", _I32, C.POINTER(_PTR), _U32, C.POINTER(_ObjectAttributes),
                            C.POINTER(_IoStatus), _PTR, _U32, _U32, _U32, _U32, _PTR, _U32)
        self._set = _api(nt, "NtSetInformationFile", _I32, _PTR, C.POINTER(_IoStatus), _PTR, _U32, _U32)
        self._query_dir = _api(nt, "NtQueryDirectoryFile", _I32, _PTR, _PTR, _PTR, _PTR, C.POINTER(_IoStatus),
                               _PTR, _U32, _U32, C.c_ubyte, _PTR, C.c_ubyte)

    def close(self) -> None:
        for _, handle in reversed(self._dirs.values()):
            self.close_handle(handle)
        self._dirs.clear()
        self._anchors.clear()

    def _check(self, status: int) -> None:
        if status < 0:
            raise C.WinError(self._nt_error(status))
        if status:
            raise OSError(f"неожиданный результат синхронной операции NTFS: 0x{status:08X}")

    def info(self, handle: int) -> Info:
        data = _FileInfo()
        if not self._file_info(handle, C.byref(data)):
            raise C.WinError(C.get_last_error())
        if data.attributes & _REPARSE_POINT or self._file_type(handle) != 1:  # FILE_TYPE_DISK
            raise OSError("reparse point, junction или не дисковый файл")
        mode = stat.S_IFDIR if data.attributes & _DIRECTORY_ATTRIBUTE else stat.S_IFREG
        # Raw NT times in nanoseconds. Only compare like with like, never use
        # them as POSIX wall-clock times. Win32 reports creation in place of ctime.
        return Info(data.volume, (data.id_high << 32) | data.id_low, mode, data.links,
                    (data.size_high << 32) | data.size_low,
                    100 * ((data.written_high << 32) | data.written_low),
                    100 * ((data.created_high << 32) | data.created_low))

    def _path(self, handle: int, flags: int) -> str:
        # The largest NT path in UTF-16, including the volume prefix and NUL.
        buf = C.create_unicode_buffer(32768)
        size = self._final_name(handle, buf, len(buf), flags)
        if not size or size >= len(buf):
            raise OSError("не удалось подтвердить физическое имя открытого пути Windows")
        return buf.value

    def _pin(self, key: tuple[int | None, str], handle: int) -> int:
        info = self.info(handle)
        if not info.st_ino or not stat.S_ISDIR(info.st_mode):
            raise OSError("не удалось установить идентичность каталога Windows")
        expected, old = self._dirs.setdefault(key, (info, handle))
        if (expected.st_dev, expected.st_ino) != (info.st_dev, info.st_ino):
            raise OSError("проверенный каталог Windows заменён")
        if old != handle:
            self.close_handle(handle)
        return old

    def anchor(self, name: str) -> int:
        # No UNC, raw device/extended namespace, mounted subfolder, or SUBST directory.
        name = name.upper()
        if not re.fullmatch(r"[A-Z]:\\", name) or self._drive_type(name) != 3:  # DRIVE_FIXED
            raise OSError("нужен локальный фиксированный диск Windows с NTFS")
        handle = self._open_anchor("\\\\?\\" + name, _LIST_DIRECTORY | _TRAVERSE | _READ_ATTR | _SYNC,
                                   _SHARE_READ_WRITE, None, _OPEN_EXISTING, _WIN_OPEN_DIRECTORY, None)
        if handle == _PTR(-1).value or handle is None:
            raise C.WinError(C.get_last_error())
        try:
            fs = C.create_unicode_buffer(32)
            physical = self._path(handle, 1)  # VOLUME_NAME_GUID
            if (not self._volume_info(handle, None, 0, None, None, None, fs, len(fs)) or fs.value != "NTFS"
                    or not _is_volume_root(physical)):
                raise OSError("не удалось подтвердить корень локального тома NTFS")
            if self._anchors.setdefault(name, physical) != physical:
                raise OSError("буква локального тома NTFS перепривязана")
            return self._pin((None, name), handle)
        except BaseException:
            self.close_handle(handle)
            raise

    def _open(self, parent: int, name: str, access: int, kind: int, disposition: int, share: int) -> int:
        data = component_bytes(name)
        buf = C.create_string_buffer(data + b"\0")
        text = _UnicodeName(len(data), len(buf), C.addressof(buf))
        attrs = _ObjectAttributes(C.sizeof(_ObjectAttributes), parent, C.pointer(text),
                                  _CASE_INSENSITIVE | _DONT_REPARSE, None, None)
        result, ios = _PTR(), _IoStatus()
        self._check(self._create(C.byref(result), access | _READ_ATTR | _SYNC, C.byref(attrs), C.byref(ios),
                                 None, 0, share, disposition, kind | _SYNC_NONALERT | _OPEN_REPARSE_POINT, None, 0))
        handle = result.value
        try:
            # Reject reparse points even when they were opened as objects, and
            # reject 8.3 aliases: they must not bypass a forbidden manifest path.
            self.info(handle)
            real = self._path(handle, 4).rpartition("\\")[2]  # VOLUME_NAME_NONE, normalized long name
            if self._compare_name(name, -1, real, -1, True) != 2:  # CSTR_EQUAL
                raise OSError(f"{name!a}: псевдоним имени NTFS")
            return handle
        except BaseException:
            self.close_handle(handle)
            raise

    def directory(self, parent: int, name: str, *, create: bool = False) -> int:
        handle = self._open(parent, name, _LIST_DIRECTORY | _TRAVERSE, _DIR,
                            _FILE_CREATE if create else _FILE_OPEN, _SHARE_READ_WRITE)
        try:
            return self._pin((parent, name), handle)
        except BaseException:
            self.close_handle(handle)
            raise

    def file_info(self, parent: int, name: str) -> Info:
        handle = self._open(parent, name, 0, _NON_DIR, _FILE_OPEN, _SHARE_READ_WRITE | _SHARE_DELETE)
        try:
            return self.info(handle)
        finally:
            self.close_handle(handle)

    def open_file(self, parent: int, name: str, flags: int, *, deletable: bool = False) -> int:
        writing = bool(flags & (os.O_RDWR | os.O_WRONLY))
        access = (_WRITE if writing else 0) | (_READ if not flags & os.O_WRONLY else 0)
        disposition = _FILE_CREATE if flags & os.O_EXCL else _FILE_OPEN_IF if flags & os.O_CREAT else _FILE_OPEN
        share = 0 if deletable else _SHARE_READ_WRITE | (0 if writing else _SHARE_DELETE)
        return self._open_fd(parent, name, flags, access | (_DELETE if deletable else 0), disposition, share)

    def open_git_pointer(self, parent: int) -> int:
        return self._open_fd(parent, ".git", os.O_RDONLY, _READ, _FILE_OPEN, _SHARE_READ)

    def _open_fd(self, parent: int, name: str, flags: int, access: int, disposition: int, share: int) -> int:
        handle = self._open(parent, name, access, _NON_DIR, disposition, share)
        try:
            mode = flags & (os.O_RDONLY | os.O_RDWR | os.O_WRONLY)
            return self.crt.open_osfhandle(handle, mode | os.O_BINARY | getattr(os, "O_NOINHERIT", 0))
        except BaseException:
            self.close_handle(handle)
            raise

    def fd_info(self, fd: int) -> Info:
        return self.info(self.crt.get_osfhandle(fd))

    def _change(self, handle: int, buf, kind: int) -> None:
        ios = _IoStatus()
        self._check(self._set(handle, C.byref(ios), C.byref(buf), C.sizeof(buf), kind))

    def publish(self, fd: int, parent: int, name: str, *, replace: bool) -> None:
        self._change(self.crt.get_osfhandle(fd), _rename_buffer(parent, name, replace), _FILE_RENAME_INFORMATION)

    def discard(self, fd: int) -> None:
        self._change(self.crt.get_osfhandle(fd), C.c_ubyte(1), _FILE_DISPOSITION_INFORMATION)

    def unlink(self, parent: int, name: str, expected: Info) -> None:
        handle = self._open(parent, name, _DELETE, _NON_DIR, _FILE_OPEN, _SHARE_READ_WRITE)
        try:
            info = self.info(handle)
            if (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino):
                raise OSError(f"{name!a}: файл заменён до удаления")
            self._change(handle, C.c_ubyte(1), _FILE_DISPOSITION_INFORMATION)
        finally:
            self.close_handle(handle)

    def listing(self, handle: int) -> list[str]:
        names: list[str] = []
        buf = C.create_string_buffer(16384)
        ios = _IoStatus()
        restart = True
        while True:
            status = self._query_dir(handle, None, None, None, C.byref(ios), buf, len(buf),
                                     _FILE_NAMES_INFORMATION, False, None, restart)
            code = status & 0xFFFFFFFF
            if code == _NO_MORE_FILES or restart and code == _NO_SUCH_FILE:
                return names
            self._check(status)
            names.extend(_directory_names(buf.raw[:ios.information]))
            restart = False


def _directory_names(data: bytes) -> list[str]:
    names = []
    while data:
        if len(data) < 12:
            break
        offset = int.from_bytes(data[:4], "little")
        size = int.from_bytes(data[8:12], "little")
        end = 12 + size
        if not size or size % 2 or end > len(data) or offset and not end <= offset < len(data):
            break
        name = data[12:end].decode("utf-16-le", "surrogatepass")
        if name not in (".", ".."):
            names.append(name)
        if not offset:
            return names
        data = data[offset:]
    raise OSError("не удалось прочитать список имён каталога NTFS")
