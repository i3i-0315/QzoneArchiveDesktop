"""Account-scoped credential files shared by the desktop and console clients."""
import ast
import base64
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import tempfile


def _account(value):
    match = re.fullmatch(r'o?0*([1-9][0-9]*)', str(value))
    if not match:
        raise ValueError('账号格式无效，请重新扫码。')
    return match[1]


def _validate(cookies, account):
    if (not isinstance(cookies, dict) or
            not all(isinstance(k, str) and isinstance(v, str) for k, v in cookies.items()) or
            _account(cookies.get('uin')) != account):
        raise ValueError('登录信息与账号不匹配，请重新扫码。')
    return cookies


def _dpapi(data, protect):
    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.c_void_p)]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.c_void_p))
    result = Blob()
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    call = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    blob_ptr = ctypes.POINTER(Blob)
    call.argtypes = (blob_ptr, ctypes.c_void_p, blob_ptr, ctypes.c_void_p,
                     ctypes.c_void_p, wintypes.DWORD, blob_ptr)
    call.restype = wintypes.BOOL
    if not call(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise OSError('Windows 无法保护或读取登录信息，请使用保存它的 Windows 账户。')
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        free = ctypes.WinDLL('kernel32').LocalFree
        free.argtypes = (ctypes.c_void_p,)
        free.restype = ctypes.c_void_p
        free(result.data)


@contextmanager
def _locked(directory, account):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ('.' + account + '.lock')).open('a+b') as handle:
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
        # Closing the handle releases the byte-range lock on both platforms.
        yield


def _write(path, cookies):
    if os.name == 'nt':
        raw = json.dumps(cookies, ensure_ascii=False).encode('utf-8')
        payload = {'version': 1, 'storage': 'windows-dpapi',
                   'data': base64.b64encode(_dpapi(raw, True)).decode('ascii')}
    else:
        payload = {'version': 1, 'storage': 'owner-only', 'data': cookies}
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode='w',
                                         encoding='utf-8') as handle:
            temp = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        temp.replace(path)
    finally:
        if temp:
            temp.unlink(missing_ok=True)


def _paths(directory):
    if directory.is_dir():
        for path in directory.iterdir():
            if re.fullmatch(r'o?0*[1-9][0-9]*', path.name) and path.is_file():
                yield path


def _read(path, account):
    if path.stat().st_size > 1024 * 1024:
        raise ValueError('账号文件过大，请重新扫码。')
    raw = path.read_text(encoding='utf-8-sig')
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        try:
            obj = ast.literal_eval(raw)
        except (SyntaxError, ValueError, RecursionError):
            raise ValueError('账号文件格式无效，请重新扫码。') from None
    if isinstance(obj, dict) and 'storage' in obj:
        if obj.get('version') != 1:
            raise ValueError('账号文件版本不受支持。')
        if obj['storage'] == 'windows-dpapi' and os.name == 'nt':
            data = _dpapi(base64.b64decode(obj['data'], validate=True), False)
            return _validate(json.loads(data), account)
        if obj['storage'] != 'owner-only':
            raise ValueError('此账号文件需要原来的 Windows 账户。')
        cookies = _validate(obj['data'], account)
        if os.name != 'nt':
            path.chmod(0o600)
            return cookies
    else:
        cookies = _validate(obj, account)
    _write(path, cookies)
    return cookies


def saved_accounts(folder):
    directory = Path(folder)
    accounts = set()
    for path in _paths(directory):
        account = _account(path.name)
        accounts.add(account)
        # Migrate every legacy alias, including old files shadowed by newer logins.
        try:
            with _locked(directory, account):
                _read(path, account)
        except (OSError, ValueError, KeyError, TypeError):
            pass  # The account remains selectable so the UI can explain a read failure.
    return sorted(accounts)


def load_cookie(folder, value):
    directory = Path(folder)
    account = _account(value)
    with _locked(directory, account):
        paths = sorted((p for p in _paths(directory) if _account(p.name) == account),
                       key=lambda p: (p.name != account, p.name))
        if not paths:
            raise FileNotFoundError('未找到账号的登录信息。')
        return _read(paths[0], account)


def save_cookie(folder, cookies):
    directory = Path(folder)
    account = _account(cookies.get('uin'))
    _validate(cookies, account)
    with _locked(directory, account):
        _write(directory / account, cookies)
