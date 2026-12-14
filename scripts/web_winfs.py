"""Windows filesystem and private DACL helpers for web storage."""
from __future__ import annotations

import ctypes as C
import errno
import os
import struct
import sys
import time
from contextlib import contextmanager
from functools import lru_cache

# ctypes.wintypes uses the host's C long. Fixed NT widths also let us test
# the buffers and API calls on a non-Windows host.
U32, I32, HANDLE = C.c_uint32, C.c_int32, C.c_void_p
DELETE, READ_CONTROL, SYNCHRONIZE = 0x10000, 0x20000, 0x100000
READ_ATTRIBUTES, DIRECTORY_LIST, TRAVERSE = 0x80, 1, 0x20
FILE_ADD_FILE, FILE_ADD_SUBDIRECTORY, FILE_DELETE_CHILD = 0x2, 0x4, 0x40
FILE_GENERIC_READ, FILE_GENERIC_WRITE = 0x120089, 0x120116
SHARE_READ_WRITE, SHARE_ALL = 3, 7
FILE_OPEN, FILE_CREATE = 1, 2
FILE_DIRECTORY, FILE_NON_DIRECTORY = 1, 0x40
FILE_RENAME_INFO_EX, FILE_DISPOSITION_INFO, FILE_LINK_INFORMATION = 22, 4, 11
FILE_ID_INFO, FILE_ATTRIBUTE_TAG_INFO = 18, 9
BACKUP_SEMANTICS, OPEN_REPARSE_POINT = 0x02000000, 0x00200000


class WinFSError(OSError):
    """Native failure which must not be treated as a soft publication error."""


class _Unicode(C.Structure):
    _fields_ = [('length', C.c_uint16), ('maximum', C.c_uint16), ('buffer', HANDLE)]


class _ObjectAttributes(C.Structure):
    _fields_ = [('length', U32), ('root', HANDLE), ('name', C.POINTER(_Unicode)),
                ('attributes', U32), ('security', HANDLE), ('qos', HANDLE)]


class _IOStatus(C.Structure):
    _fields_ = [('status', HANDLE), ('information', C.c_size_t)]


class _NameInfo(C.Structure):
    _fields_ = [('flags', U32), ('root', HANDLE), ('length', U32), ('name', C.c_uint16 * 1)]


def _name(name):
    if (not name or name in ('.', '..') or name.endswith((' ', '.'))
            or any(ch in name for ch in '\\/:\0')):
        raise WinFSError(errno.EINVAL, f'not a relative Windows component: {name!r}')
    return name.encode('utf-16-le', errors='surrogatepass')


def _bind(dll, name, result, *args):
    func = getattr(dll, name)
    func.argtypes, func.restype = args, result
    return func


def local_volume(path):
    path = os.fspath(path)
    root, fs = C.create_unicode_buffer(32768), C.create_unicode_buffer(32)
    k = C.windll.kernel32
    if (not k.GetVolumePathNameW(C.c_wchar_p(path), root, len(root))
            or k.GetDriveTypeW(root) not in (2, 3)
            or not k.GetVolumeInformationW(root, None, 0, None, None, None, fs, len(fs))
            or fs.value not in ('NTFS', 'ReFS')):
        raise WinFSError(errno.ENOTSUP, 'не подтверждён локальный том NTFS/ReFS')
    return os.path.normcase(root.value)


@lru_cache(maxsize=1)
def user_sid():
    k, adv = C.windll.kernel32, C.windll.advapi32
    token, needed = HANDLE(), U32()
    if not adv.OpenProcessToken(HANDLE(-1), 8, C.byref(token)):  # TOKEN_QUERY
        raise C.WinError()
    try:
        adv.GetTokenInformation(token, 1, None, 0, C.byref(needed))  # TokenUser
        if not needed.value:
            raise C.WinError()
        info = C.create_string_buffer(needed.value)
        if not adv.GetTokenInformation(token, 1, info, needed, C.byref(needed)):
            raise C.WinError()
        sid, text = C.cast(info, C.POINTER(HANDLE))[0], C.c_wchar_p()
        if not adv.ConvertSidToStringSidW(HANDLE(sid), C.byref(text)):
            raise C.WinError()
        try:
            return text.value
        finally:
            k.LocalFree(C.cast(text, HANDLE))
    finally:
        k.CloseHandle(token)


@lru_cache(maxsize=1)
def _private_dacl_api():
    kernel = C.WinDLL("kernel32", use_last_error=True)
    security = C.WinDLL("advapi32", use_last_error=True)
    return (
        _bind(kernel, "CreateFileW", HANDLE, C.c_wchar_p, U32, U32, HANDLE, U32, U32, HANDLE),
        _bind(kernel, "GetFileInformationByHandleEx", I32, HANDLE, I32, HANDLE, U32),
        _bind(kernel, "CloseHandle", I32, HANDLE),
        _bind(kernel, "LocalFree", HANDLE, HANDLE),
        _bind(security, "ConvertStringSecurityDescriptorToSecurityDescriptorW",
              I32, C.c_wchar_p, U32, HANDLE, HANDLE),
        _bind(security, "GetSecurityDescriptorDacl", I32, HANDLE, HANDLE, HANDLE, HANDLE),
        _bind(security, "SetSecurityInfo", U32, HANDLE, I32, U32, HANDLE, HANDLE, HANDLE, HANDLE),
    )


def set_private_dacl(path, *, directory):
    """Replace the DACL on this file/directory with one allow ACE for the process SID."""
    open_file, file_info, close, free, from_sddl, get_dacl, set_security = _private_dacl_api()
    sid = user_sid()
    descriptor = HANDLE()
    if not from_sddl(f"D:P(A;;FA;;;{sid})", 1, C.byref(descriptor), None):
        raise C.WinError(C.get_last_error())
    try:
        acl, present, defaulted = HANDLE(), I32(), I32()
        if not get_dacl(descriptor, C.byref(present), C.byref(acl), C.byref(defaulted)):
            raise C.WinError(C.get_last_error())
        if not present.value or not acl.value:
            raise WinFSError(errno.EACCES, "missing private DACL")
        path = os.path.abspath(path)
        if not path.startswith("\\\\"):
            path = "\\\\?\\" + path
        elif not path.startswith("\\\\?\\"):
            path = "\\\\?\\UNC\\" + path[2:]
        handle = open_file(path, 0x40000, SHARE_ALL, None, 3,  # WRITE_DAC, OPEN_EXISTING
                           BACKUP_SEMANTICS | OPEN_REPARSE_POINT, None)
        if handle in (None, HANDLE(-1).value):
            raise C.WinError(C.get_last_error())
        try:
            attrs = (U32 * 2)()
            if not file_info(handle, FILE_ATTRIBUTE_TAG_INFO, C.byref(attrs), C.sizeof(attrs)):
                raise C.WinError(C.get_last_error())
            if attrs[0] & 0x400 or bool(attrs[0] & 0x10) != directory:
                raise WinFSError(errno.EINVAL, "unexpected object kind or reparse point")
            # SE_FILE_OBJECT, PROTECTED_DACL_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
            error = set_security(handle, 1, 0x80000004, None, None, acl, None)
            if error:
                raise C.WinError(error)
        finally:
            close(handle)
    finally:
        free(descriptor)


class WinFS:
    """The injectable DLL boundary. Production binds every required API before lock."""

    def __init__(self, kernel=None, native=None, security=None, *, last_error=None, adopt=None,
                 from_fd=None, sid=None):
        if kernel is None:
            import msvcrt

            if sys.getwindowsversion().build < 17763:
                raise WinFSError(errno.ENOTSUP, 'Windows FileRenameInfoEx POSIX semantics unavailable')
            kernel = C.WinDLL('kernel32', use_last_error=True)
            native = C.WinDLL('ntdll', use_last_error=True)
            security = C.WinDLL('advapi32', use_last_error=True)
            last_error, adopt, from_fd = C.get_last_error, msvcrt.open_osfhandle, msvcrt.get_osfhandle
        self._last_error, self._adopt, self._sid = last_error, adopt, sid
        self._from_fd = from_fd
        self._bind_kernel(kernel)
        self._bind_native(native)
        self._bind_security(security)

    def _bind_kernel(self, k):
        self._open_dir = _bind(k, 'CreateFileW', HANDLE, C.c_wchar_p, U32, U32, HANDLE, U32, U32, HANDLE)
        self._query = _bind(k, 'GetFileInformationByHandleEx', I32, HANDLE, I32, HANDLE, U32)
        self._legacy = _bind(k, 'GetFileInformationByHandle', I32, HANDLE, HANDLE)
        self._set = _bind(k, 'SetFileInformationByHandle', I32, HANDLE, I32, HANDLE, U32)
        self._close = _bind(k, 'CloseHandle', I32, HANDLE)
        self._free = _bind(k, 'LocalFree', HANDLE, HANDLE)
        self._volume = _bind(k, 'GetVolumeInformationByHandleW', I32, HANDLE, HANDLE, U32,
                             HANDLE, HANDLE, HANDLE, HANDLE, U32)

    def _bind_native(self, n):
        self._create = _bind(n, 'NtCreateFile', I32, HANDLE, U32, HANDLE, HANDLE, HANDLE,
                             U32, U32, U32, U32, HANDLE, U32)
        self._nt_set = _bind(n, 'NtSetInformationFile', I32, HANDLE, HANDLE, HANDLE, U32, I32)
        self._list = _bind(n, 'NtQueryDirectoryFile', I32, HANDLE, HANDLE, HANDLE, HANDLE,
                           HANDLE, HANDLE, U32, I32, C.c_ubyte, HANDLE, C.c_ubyte)
        self._device = _bind(n, 'NtQueryVolumeInformationFile', I32, HANDLE, HANDLE, HANDLE, U32, I32)
        self._dos_error = _bind(n, 'RtlNtStatusToDosError', U32, I32)

    def _bind_security(self, a):
        self._get_security = _bind(a, 'GetSecurityInfo', U32, HANDLE, I32, U32,
                                   HANDLE, HANDLE, HANDLE, HANDLE, HANDLE)
        self._to_sddl = _bind(a, 'ConvertSecurityDescriptorToStringSecurityDescriptorW', I32,
                              HANDLE, U32, U32, HANDLE, HANDLE)
        self._from_sddl = _bind(a, 'ConvertStringSecurityDescriptorToSecurityDescriptorW', I32,
                                C.c_wchar_p, U32, HANDLE, HANDLE)

    def _error(self, operation, code):
        message = f'{operation}: WinError {code}'
        if operation == 'NtCreateFile' and code in (2, 3):
            return FileNotFoundError(errno.ENOENT, message)
        if operation == 'NtCreateFile' and code in (80, 183):
            return FileExistsError(errno.EEXIST, message)
        err = {17: errno.EXDEV, 39: errno.ENOSPC, 112: errno.ENOSPC, 145: errno.ENOTEMPTY}.get(code, errno.EIO)
        return WinFSError(err, message)

    def _ok(self, operation, succeeded):
        if not succeeded:
            raise self._error(operation, self._last_error())

    def _status(self, operation, status):
        if status:
            raise self._error(operation, self._dos_error(status))

    def close(self, handle):
        self._ok('CloseHandle', self._close(handle))

    @contextmanager
    def owned(self, handle):
        try:
            yield handle
        except BaseException:
            try:
                self.close(handle)
            except OSError:
                pass  # Do not mask SIGINT or the original failure.
            raise
        else:
            self.close(handle)

    @contextmanager
    def directory(self, path, *, mutate=False, private=False):
        # Правка записи в каталоге (создать/переименовать/удалить ребёнка) не требует
        # DELETE на самом каталоге. DELETE на текущем каталоге Windows отвергает
        # sharing violation: его handle держит процесс и не отдаёт удаление.
        access = READ_ATTRIBUTES | SYNCHRONIZE | DIRECTORY_LIST | TRAVERSE
        if mutate:
            access |= FILE_ADD_FILE | FILE_ADD_SUBDIRECTORY | FILE_DELETE_CHILD
            # Для остальных каталогов сохраняем прежний доступ: он нужен
            # некоторым проверкам прав и не конфликтует с handle текущего каталога.
            if (os.path.normcase(os.path.realpath(path))
                    != os.path.normcase(os.path.realpath(os.getcwd()))):
                access |= DELETE
        if private:
            access |= READ_CONTROL
        # Absolute names are used only to obtain a handle, never to mutate.
        if os.name == 'nt' and not path.startswith('\\\\'):
            path = '\\\\?\\' + path
        handle = None
        for attempt in range(4):
            handle = self._open_dir(path, access, SHARE_READ_WRITE, None, 3,
                                    BACKUP_SEMANTICS | OPEN_REPARSE_POINT, None)
            if handle not in (None, HANDLE(-1).value):
                break
            code = self._last_error()
            if code != 32 or attempt == 3:  # ERROR_SHARING_VIOLATION
                raise self._error(f'CreateFileW {path}', code or 0)
            # Windows Defender/Indexer открывают свежий каталог на мгновение;
            # повторяем только конфликт совместного доступа, не отказ прав.
            time.sleep(0.05 * (2 ** attempt))
        self._ok('CreateFileW', handle not in (None, HANDLE(-1).value))
        with self.owned(handle):
            self._assert_kind(handle, directory=True)
            yield handle

    def _assert_kind(self, handle, *, directory):
        attrs = (U32 * 2)()
        self._ok('FileAttributeTagInfo', self._query(handle, FILE_ATTRIBUTE_TAG_INFO, C.byref(attrs), C.sizeof(attrs)))
        if attrs[0] & 0x400 or bool(attrs[0] & 0x10) != directory:
            raise WinFSError(errno.EINVAL, 'unexpected object kind or reparse point')

    def identity(self, handle, *, directory=True):
        self._assert_kind(handle, directory=directory)
        data = C.create_string_buffer(24)
        self._ok('FileIdInfo', self._query(handle, FILE_ID_INFO, data, len(data)))
        volume, raw = struct.unpack('<Q16s', data.raw)
        if not any(raw):
            raise WinFSError(errno.EIO, 'empty FileIdInfo file ID')
        return volume, int.from_bytes(raw, 'little')

    def stat_identity_matches(self, handle, actual, expected):
        if actual == expected:
            return True
        # CPython 3.11 and some stat fallbacks expose BY_HANDLE's 64-bit index.
        data = (U32 * 13)()
        self._ok('GetFileInformationByHandle', self._legacy(handle, C.byref(data)))
        legacy = data[7], (data[11] << 32) | data[12]
        if not expected[1] or not legacy[1]:
            return False
        return legacy == expected

    def change_time(self, handle):
        basic = C.create_string_buffer(40)
        self._ok('FileBasicInfo', self._query(handle, 0, basic, len(basic)))
        return struct.unpack_from('<q', basic, 24)[0]

    def fd_change_time(self, fd):
        return self.change_time(self._from_fd(fd))

    def fd_identity(self, fd):
        return self.identity(self._from_fd(fd), directory=False)

    def fd_matches(self, fd, expected):
        return self.stat_identity_matches(self._from_fd(fd), self.fd_identity(fd), expected)

    def require_local(self, handle):
        io, device = _IOStatus(), (U32 * 2)()
        self._status('FileFsDeviceInformation', self._device(handle, C.byref(io), C.byref(device),
                                                             C.sizeof(device), 4))
        if device[1] & 0x10:  # FILE_REMOTE_DEVICE
            raise WinFSError(errno.EXDEV, 'directory handle is on a remote volume')

    def require_volume(self, handle):
        flags = U32()
        self._ok('GetVolumeInformationByHandleW', self._volume(handle, None, 0, None, None,
                                                              C.byref(flags), None, 0))
        required = 0x00400408  # hard links, POSIX unlink/rename, persistent ACLs
        if flags.value & required != required or flags.value & 0x80000:  # FILE_READ_ONLY_VOLUME
            raise WinFSError(errno.ENOTSUP, 'volume lacks hardlinks, POSIX rename or persistent ACLs')
        with self._descriptor(True):
            pass  # Validate the security descriptor API before any filesystem mutation.

    @contextmanager
    def _descriptor(self, private):
        if not private:
            yield None
            return
        descriptor = HANDLE()
        try:
            sid = self._sid()
        except (AttributeError, OSError) as exc:
            raise WinFSError(errno.EACCES, f'Windows user SID: {exc}') from exc
        sddl = f'O:{sid}D:P(A;OICI;FA;;;{sid})'
        self._ok('ConvertStringSecurityDescriptorToSecurityDescriptorW',
                 self._from_sddl(sddl, 1, C.byref(descriptor), None))
        try:
            yield descriptor
        finally:
            self._free(descriptor)

    def private_sddl(self, handle):
        descriptor, text = HANDLE(), C.c_wchar_p()
        code = self._get_security(handle, 1, 5, None, None, None, None, C.byref(descriptor))
        if code:
            raise self._error('GetSecurityInfo', code)
        try:
            self._ok('ConvertSecurityDescriptorToStringSecurityDescriptorW',
                     self._to_sddl(descriptor, 1, 5, C.byref(text), None))
            try:
                return text.value
            finally:
                self._free(C.cast(text, HANDLE))
        finally:
            self._free(descriptor)

    def open_at(self, parent, name, access, *, create=False, directory=False, private=False, share=SHARE_ALL):
        raw = _name(name)
        chars = C.create_string_buffer(raw + b'\0\0')
        nt_name = _Unicode(len(raw), len(raw) + 2, C.addressof(chars))
        io, handle = _IOStatus(), HANDLE()
        if directory:
            share &= SHARE_READ_WRITE
        try:
            with self._descriptor(private) as descriptor:
                obj = _ObjectAttributes(C.sizeof(_ObjectAttributes), parent, C.pointer(nt_name),
                                        0x40, descriptor, None)  # OBJ_CASE_INSENSITIVE
                # Only a leaf: open a reparse point itself and inspect it on the returned handle.
                options = (FILE_DIRECTORY if directory else FILE_NON_DIRECTORY) | 0x20 | OPEN_REPARSE_POINT
                status = self._create(C.byref(handle), access | SYNCHRONIZE | READ_ATTRIBUTES,
                                      C.byref(obj), C.byref(io), None, 0 if directory else 0x80,
                                      share, FILE_CREATE if create else FILE_OPEN, options, None, 0)
                self._status('NtCreateFile', status)
            return handle.value
        except BaseException:
            # A signal can arrive after the kernel fills the HANDLE, before Python has the status.
            if handle.value is not None:
                with self.owned(handle.value):
                    if create and access & DELETE:
                        try:
                            self.dispose(handle.value)
                        except OSError:
                            pass  # Preserve the original interruption, but always close.
                    raise
            raise

    def adopt(self, handle, flags):
        return self._adopt(handle, (flags & (os.O_WRONLY | os.O_RDWR)) | getattr(os, 'O_BINARY', 0))

    def _name_info(self, parent, name, flags):
        raw = _name(name)
        offset = _NameInfo.name.offset
        data = C.create_string_buffer(C.sizeof(_NameInfo) + len(raw))
        info = _NameInfo.from_buffer(data)
        info.root, info.flags, info.length = parent, flags, len(raw)
        C.memmove(C.addressof(data) + offset, raw, len(raw))
        return data

    def rename(self, handle, parent, name):
        # SetFileInformationByHandle(FileRenameInfoEx) с RootDirectory на Windows
        # Server 2025 отвергает относительное имя (ERROR_INVALID_PARAMETER), хотя
        # тот же буфер через NtSetInformationFile работает. Держим относительный
        # handle-relative rename, а не подменяем его полным путём.
        data = self._name_info(parent, name, 3)  # REPLACE_IF_EXISTS | POSIX_SEMANTICS
        ios = _IOStatus()
        self._status('FileRenameInfoEx', self._nt_set(handle, C.byref(ios), data, len(data), 65))

    def link(self, handle, parent, name):
        data = self._name_info(parent, name, 0)
        io = _IOStatus()
        self._status('FileLinkInformation', self._nt_set(handle, C.byref(io), data, len(data), FILE_LINK_INFORMATION))

    def dispose(self, handle):
        delete = C.c_ubyte(1)  # FILE_DISPOSITION_INFO.DeleteFile is BOOLEAN, not BOOL.
        self._ok('FileDispositionInfo', self._set(handle, FILE_DISPOSITION_INFO, C.byref(delete), C.sizeof(delete)))

    def files(self, handle):
        data, io = C.create_string_buffer(65536), _IOStatus()
        restart = 1
        while True:
            status = self._list(handle, None, None, None, C.byref(io), data, len(data), 12, 0, None, restart)
            if status & 0xffffffff == 0x80000006:  # STATUS_NO_MORE_FILES
                return
            self._status('NtQueryDirectoryFile', status)
            restart, offset = 0, 0
            used = io.information
            while True:
                if not offset + 12 <= used <= len(data):
                    raise WinFSError(errno.EIO, 'invalid directory record')
                following, _, length = struct.unpack_from('<III', data, offset)
                end = offset + 12 + length
                if length % 2 or end > used or following and not end <= offset + following < used:
                    raise WinFSError(errno.EIO, 'invalid directory name')
                name = data[offset + 12:end].decode('utf-16-le', errors='surrogatepass')
                if name not in ('.', '..'):
                    yield name
                if not following:
                    break
                offset += following
