"""Per-user encryption for stored prompts (Windows DPAPI via ctypes).

Job records may contain sensitive prompt text. They are sealed with
CryptProtectData, which only the same Windows user on the same machine can
unseal. On non-Windows development hosts the data is stored base64-encoded
and flagged, so tests still exercise the code path.
"""
import base64
import ctypes
import os
from ctypes import wintypes


class _Blob(ctypes.Structure):
    _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_char))]


def _blob(data: bytes):
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


_ENTROPY = b'AIManagerPublic.jobs.v1'


def protect(text: str) -> str:
    data = text.encode('utf-8')
    if os.name != 'nt':
        return 'b64:' + base64.b64encode(data).decode()
    crypt, kernel = ctypes.windll.crypt32, ctypes.windll.kernel32
    inp, _k1 = _blob(data)
    ent, _k2 = _blob(_ENTROPY)
    out = _Blob()
    if not crypt.CryptProtectData(ctypes.byref(inp), None, ctypes.byref(ent), None, None, 0x1, ctypes.byref(out)):
        raise OSError('DPAPI protection failed')
    try:
        return 'dpapi:' + base64.b64encode(ctypes.string_at(out.pbData, out.cbData)).decode()
    finally:
        kernel.LocalFree(out.pbData)


def unprotect(value: str) -> str:
    if value.startswith('b64:'):
        return base64.b64decode(value[4:]).decode('utf-8')
    if not value.startswith('dpapi:'):
        raise ValueError('Unknown protected format')
    crypt, kernel = ctypes.windll.crypt32, ctypes.windll.kernel32
    inp, _k1 = _blob(base64.b64decode(value[6:]))
    ent, _k2 = _blob(_ENTROPY)
    out = _Blob()
    if not crypt.CryptUnprotectData(ctypes.byref(inp), None, ctypes.byref(ent), None, None, 0x1, ctypes.byref(out)):
        raise OSError('DPAPI unprotection failed')
    try:
        return ctypes.string_at(out.pbData, out.cbData).decode('utf-8')
    finally:
        kernel.LocalFree(out.pbData)
