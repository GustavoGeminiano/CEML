"""Native Windows DPAPI (per-user) helper using only the Python standard library.

Uses ``CryptProtectData`` / ``CryptUnprotectData`` from ``crypt32.dll`` and
``LocalFree`` from ``kernel32.dll`` via ``ctypes`` with ``CRYPTPROTECT_UI_FORBIDDEN``
and without ``CRYPTPROTECT_LOCAL_MACHINE``, scoping encryption to the current
Windows user profile.

No external packages are required. On non-Windows platforms this module can be
imported safely; calling ``protect_bytes`` or ``unprotect_bytes`` fails closed by
raising ``CredentialProtectionError``.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from typing import Any

CRYPTPROTECT_UI_FORBIDDEN = 0x1
DEFAULT_DESCRIPTION = "ControleEstoqueML Mercado Livre credentials"
DEFAULT_ENTROPY = b"ml-inventory:mercadolivre-credentials:v1"
_MAX_DWORD = 0xFFFFFFFF


class CredentialProtectionError(OSError):
    """Raised when protecting or unprotecting credential data fails.

    Subclasses ``OSError`` so existing storage error handlers catch it cleanly.
    Messages must never include secrets, tokens, or raw credential contents.
    """


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def is_dpapi_available() -> bool:
    """Return True when running on Windows where native DPAPI is expected."""
    return os.name == "nt"


def _load_win32_apis() -> tuple[Any, Any]:
    """Load and configure ``crypt32`` and ``kernel32`` bindings for DPAPI."""
    if os.name != "nt":
        raise CredentialProtectionError(
            "A proteção Windows DPAPI está disponível apenas no Windows."
        )
    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        raise CredentialProtectionError(
            "API nativa Windows (ctypes.WinDLL) indisponível neste ambiente."
        )
    try:
        crypt32 = win_dll("crypt32", use_last_error=True)
        kernel32 = win_dll("kernel32", use_last_error=True)

        blob_ptr = ctypes.POINTER(_DataBlob)
        crypt32.CryptProtectData.argtypes = [
            blob_ptr,
            wintypes.LPCWSTR,
            blob_ptr,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            blob_ptr,
        ]
        crypt32.CryptProtectData.restype = wintypes.BOOL

        crypt32.CryptUnprotectData.argtypes = [
            blob_ptr,
            ctypes.POINTER(ctypes.c_void_p),
            blob_ptr,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            blob_ptr,
        ]
        crypt32.CryptUnprotectData.restype = wintypes.BOOL

        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
    except (AttributeError, OSError, TypeError, ValueError):
        raise CredentialProtectionError(
            "Não foi possível carregar a API nativa Windows DPAPI (crypt32/kernel32)."
        ) from None
    return crypt32, kernel32


def _make_input_blob(data: bytes) -> tuple[_DataBlob, Any]:
    """Build a ``_DataBlob`` and keep its backing C buffer alive."""
    length = len(data)
    if length > _MAX_DWORD:
        raise CredentialProtectionError(
            "Tamanho dos dados excede o limite suportado pelo Windows DPAPI."
        )
    if length == 0:
        return _DataBlob(0, None), None
    buf = ctypes.create_string_buffer(data, length)
    ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    return _DataBlob(length, ptr), buf


def _zero_buffer(buf: Any, length: int) -> None:
    """Best-effort overwrite of a mutable ctypes buffer with zeroes."""
    if buf is not None and length > 0:
        try:
            ctypes.memset(buf, 0, length)
        except (OSError, TypeError, ValueError):
            pass


def _get_last_error_code() -> int:
    getter = getattr(ctypes, "get_last_error", None)
    if getter is None:
        return 0
    try:
        return int(getter())
    except (OSError, TypeError, ValueError):
        return 0


def protect_bytes(
    plaintext: bytes,
    *,
    description: str = DEFAULT_DESCRIPTION,
    entropy: bytes | None = DEFAULT_ENTROPY,
) -> bytes:
    """Encrypt ``plaintext`` for the current Windows user using DPAPI."""
    if not isinstance(plaintext, (bytes, bytearray)):
        raise CredentialProtectionError(
            "Entrada inválida ao proteger credenciais com Windows DPAPI."
        )
    raw = bytes(plaintext)
    if entropy is not None and not isinstance(entropy, (bytes, bytearray)):
        raise CredentialProtectionError(
            "Entropia inválida ao proteger credenciais com Windows DPAPI."
        )
    entropy_raw = bytes(entropy) if entropy is not None else None

    crypt32, kernel32 = _load_win32_apis()
    in_buf = None
    entropy_buf = None
    out_blob = _DataBlob()
    try:
        in_blob, in_buf = _make_input_blob(raw)
        if entropy_raw is not None:
            entropy_blob, entropy_buf = _make_input_blob(entropy_raw)
            entropy_arg: Any = ctypes.byref(entropy_blob)
        else:
            entropy_arg = None

        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            description,
            entropy_arg,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            code = _get_last_error_code()
            raise CredentialProtectionError(
                f"Falha ao proteger credenciais com Windows DPAPI (código {code})."
            )
        if not out_blob.pbData or out_blob.cbData == 0:
            raise CredentialProtectionError(
                "Windows DPAPI retornou resultado vazio ao proteger credenciais."
            )
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    except CredentialProtectionError:
        raise
    except Exception:
        raise CredentialProtectionError(
            "Erro inesperado ao proteger credenciais com Windows DPAPI."
        ) from None
    finally:
        _zero_buffer(in_buf, len(raw))
        if entropy_raw is not None:
            _zero_buffer(entropy_buf, len(entropy_raw))
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def unprotect_bytes(
    ciphertext: bytes,
    *,
    entropy: bytes | None = DEFAULT_ENTROPY,
) -> bytes:
    """Decrypt ``ciphertext`` protected for the current Windows user with DPAPI."""
    if not isinstance(ciphertext, (bytes, bytearray)):
        raise CredentialProtectionError(
            "Entrada inválida ao descriptografar credenciais com Windows DPAPI."
        )
    raw = bytes(ciphertext)
    if not raw:
        raise CredentialProtectionError(
            "Dados protegidos vazios ou corrompidos."
        )
    if entropy is not None and not isinstance(entropy, (bytes, bytearray)):
        raise CredentialProtectionError(
            "Entropia inválida ao descriptografar credenciais com Windows DPAPI."
        )
    entropy_raw = bytes(entropy) if entropy is not None else None

    crypt32, kernel32 = _load_win32_apis()
    in_buf = None
    entropy_buf = None
    out_blob = _DataBlob()
    try:
        in_blob, in_buf = _make_input_blob(raw)
        if entropy_raw is not None:
            entropy_blob, entropy_buf = _make_input_blob(entropy_raw)
            entropy_arg: Any = ctypes.byref(entropy_blob)
        else:
            entropy_arg = None

        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            entropy_arg,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            code = _get_last_error_code()
            raise CredentialProtectionError(
                f"Falha ao descriptografar credenciais com Windows DPAPI (código {code})."
            )
        if not out_blob.pbData or out_blob.cbData == 0:
            raise CredentialProtectionError(
                "Windows DPAPI retornou resultado vazio ao descriptografar credenciais."
            )
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    except CredentialProtectionError:
        raise
    except Exception:
        raise CredentialProtectionError(
            "Erro inesperado ao descriptografar credenciais com Windows DPAPI."
        ) from None
    finally:
        _zero_buffer(in_buf, len(raw))
        if entropy_raw is not None:
            _zero_buffer(entropy_buf, len(entropy_raw))
        if out_blob.pbData:
            _zero_buffer(out_blob.pbData, int(out_blob.cbData))
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))
