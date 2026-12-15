"""Host-specific paths, CLI bridge and private state primitives (stdlib only)."""
import contextlib
import ctypes
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess

_system_run = subprocess.run

WINDOWS = os.name == 'nt'
WSL = not WINDOWS and 'microsoft' in platform.release().lower()
WINDOWS_HOST = WINDOWS or WSL
WINDOWS_HOME = Path.home() if WINDOWS else Path(os.environ.get('AI_BRAIN_WINDOWS_HOME', '/mnt/c/Users/example'))
VAULT = WINDOWS_HOME / 'Documents/Obsidian/AI-Brain' if WINDOWS_HOST else Path.home() / 'Documents/AI-Brain/AI-Brain'
BACKUPS = WINDOWS_HOME / 'Documents/AI-Brain/backups/llm-wiki' if WINDOWS_HOST else Path.home() / 'Documents/AI-Brain/backups/llm-wiki'
STATE_ROOT = Path.home() / '.local/state'
ENGINE = Path.home() / 'bin/jev-workflow.py'


def valid_note_parts(parts):
    reserved = {'con', 'prn', 'aux', 'nul', *(f'com{i}' for i in range(1, 10)), *(f'lpt{i}' for i in range(1, 10))}
    return all(not any(c in p for c in ':<>"|?*') and not p.endswith((' ', '.'))
               and p.split('.')[0].casefold() not in reserved for p in parts)


def is_link(path):
    path = Path(path)
    if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
        return True
    try:
        return bool(getattr(path.lstat(), 'st_file_attributes', 0) & 0x400)
    except FileNotFoundError:
        return False


def reject_links(path):
    path = Path(path).absolute()
    if any(is_link(p) for p in (path, *path.parents)):
        raise ValueError('symlink/junction en ruta rechazado')


def secure_open(path, flags, mode=0o600):
    reject_links(path)
    if not WINDOWS:
        return os.open(path, flags | os.O_NOFOLLOW, mode)
    # Open the reparse point itself, never follow it. Inspection precedes IO.
    import msvcrt
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                   ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    access = 0xC0000000 if flags & os.O_RDWR else 0x40000000 if flags & os.O_WRONLY else 0x80000000
    disposition = 1 if flags & os.O_EXCL else 4 if flags & os.O_CREAT else 3
    handle = kernel.CreateFileW(str(Path(path).absolute()), access, 7, None, disposition, 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    class TagInfo(ctypes.Structure):
        _fields_ = [('attributes', wintypes.DWORD), ('tag', wintypes.DWORD)]
    info = TagInfo()
    kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    if not kernel.GetFileInformationByHandleEx(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
        kernel.CloseHandle(handle)
        raise ctypes.WinError(ctypes.get_last_error())
    if info.attributes & 0x400:
        kernel.CloseHandle(handle)
        raise ValueError('reparse point rechazado')
    try:
        return msvcrt.open_osfhandle(handle, flags | os.O_BINARY)
    except Exception:
        kernel.CloseHandle(handle)
        raise


def chmod_fd(fd, mode):
    if not WINDOWS:
        os.fchmod(fd, mode)


def sync_directory(path):
    if WINDOWS:
        return  # Windows directory handles do not support fsync via os.open.
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


_secured = set()
def private_dir(path):
    path = Path(path)
    reject_links(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.is_dir():
        raise ValueError('tipo de directorio privado incorrecto')
    if not WINDOWS:
        if path.stat().st_uid != os.getuid():
            raise ValueError('propietario de estado incorrecto')
        path.chmod(0o700)
    elif str(path) not in _secured:
        # Use the current Windows user SID; avoid localized account names.
        import csv
        result = _system_run(['whoami', '/user', '/fo', 'csv', '/nh'], capture_output=True, text=True, check=True)
        sid = next(csv.reader(result.stdout.splitlines()))[-1]
        p = _system_run(['icacls', str(path), '/inheritance:r', '/grant:r',
                            '*'+sid+':(OI)(CI)F', '*S-1-5-18:(OI)(CI)F', '*S-1-5-32-544:(OI)(CI)F'],
                           capture_output=True)
        if p.returncode:
            raise ValueError('no se pudieron proteger permisos Windows')
        _secured.add(str(path))


def private_stat(info):
    if WINDOWS:
        # Private Windows state inherits its restricted directory ACL.
        return not bool(getattr(info, 'st_file_attributes', 0) & 0x400)
    return info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600


@contextlib.contextmanager
def locked(path):
    fd = secure_open(path, os.O_CREAT | os.O_RDWR)
    chmod_fd(fd, 0o600)
    with os.fdopen(fd, 'r+b') as stream:
        if WINDOWS:
            import msvcrt
            if os.fstat(stream.fileno()).st_size == 0:
                stream.write(b'\0'); stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)


def cli_executable():
    if WINDOWS_HOST:
        return str(WINDOWS_HOME / 'AppData/Local/Programs/Obsidian/Obsidian.com')
    return shutil.which('obsidian')


def app_running():
    # Never call the Obsidian launcher when closed: it would start the GUI.
    if WINDOWS_HOST:
        tasklist = 'C:/Windows/System32/tasklist.exe' if WINDOWS else '/mnt/c/Windows/System32/tasklist.exe'
        try:
            p = subprocess.run([tasklist, '/FI', 'IMAGENAME eq Obsidian.exe', '/FO', 'CSV', '/NH'],
                               capture_output=True, timeout=5)
            return p.returncode == 0 and b'obsidian.exe' in p.stdout.lower()
        except (OSError, subprocess.TimeoutExpired):
            return False
    return True  # Native Linux preflight remains in pending.CLI.status.


def vault_cli_path(path):
    value = str(path).replace('\\', '/')
    if WSL and value.startswith('/mnt/c/'):
        value = 'C:/' + value[len('/mnt/c/'):]
    return value.rstrip('/')


def same_vault(actual, expected):
    a, b = str(actual).replace('\\', '/').rstrip('/'), vault_cli_path(expected)
    return a.casefold() == b.casefold() if WINDOWS_HOST else a == b


def vault_guard(path, error='wrong_vault'):
    import json
    expected = vault_cli_path(path)
    # Normalize the Windows path returned by the Windows GUI, including in WSL.
    expr = 'String(app.vault.adapter.basePath).replace(/\\\\/g,"/").replace(/\\/+$/,"")'
    if WINDOWS_HOST:
        expr += '.toLowerCase()'
        expected = expected.lower()
    return f'if({expr}!=={json.dumps(expected)})throw Error({json.dumps(error)});'
