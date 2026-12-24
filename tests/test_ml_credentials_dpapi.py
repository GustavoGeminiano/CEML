"""Tests for Windows DPAPI credential protection and MercadoLivreConfigStore migration."""

from __future__ import annotations

import base64
import ctypes
import json
import os
import stat
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ml_inventory.adapters.mercadolivre import dpapi
from ml_inventory.adapters.mercadolivre.credentials import (
    ENVELOPE_SCHEMA_VERSION,
    PROTECTION_WINDOWS_DPAPI_USER,
    MercadoLivreConfigStore,
    MercadoLivreState,
)

SENTINEL_SECRET = "CLIENT-SECRET-SENTINEL-9f8e7d6c"
SENTINEL_ACCESS = "ACCESS-TOKEN-SENTINEL-a1b2c3d4"
SENTINEL_REFRESH = "REFRESH-TOKEN-SENTINEL-e5f6g7h8"
SENTINEL_PKCE = "PKCE-VERIFIER-SENTINEL-11223344"
SENTINEL_OAUTH_STATE = "OAUTH-STATE-SENTINEL-55667788"
SENTINEL_CLIENT_ID = "APP-ID-9988776655"


def _sample_state() -> MercadoLivreState:
    return MercadoLivreState(
        client_id=SENTINEL_CLIENT_ID,
        client_secret=SENTINEL_SECRET,
        redirect_uri="https://loja.example.com/integracoes/mercadolivre/callback",
        access_token=SENTINEL_ACCESS,
        refresh_token=SENTINEL_REFRESH,
        token_expires_at="2026-12-31T23:59:59-03:00",
        seller_id="123456789",
        seller_nickname="Loja São Paulo",
        pkce_verifier=SENTINEL_PKCE,
        oauth_state=SENTINEL_OAUTH_STATE,
        auto_sync_enabled=True,
        sync_interval_minutes=15,
        sync_lookback_days=7,
        last_sync_at="2026-12-24T12:00:00-03:00",
        last_sync_status="ok",
        last_sync_summary="Sincronização concluída.",
        last_sync_error=None,
    )


def _assert_no_secrets_in_text(text: str) -> None:
    for secret in (
        SENTINEL_SECRET,
        SENTINEL_ACCESS,
        SENTINEL_REFRESH,
        SENTINEL_PKCE,
        SENTINEL_OAUTH_STATE,
        SENTINEL_CLIENT_ID,
    ):
        assert secret not in text


def _xor_cipher(data: bytes, key: int = 0x5A) -> bytes:
    return bytes(b ^ key for b in data)


def _fake_protect(plaintext: bytes, *, description: str = dpapi.DEFAULT_DESCRIPTION, entropy: bytes | None = dpapi.DEFAULT_ENTROPY) -> bytes:
    tag = entropy or b""
    return b"FAKE-DPAPI:" + len(tag).to_bytes(2, "big") + tag + _xor_cipher(plaintext)


def _fake_unprotect(ciphertext: bytes, *, entropy: bytes | None = dpapi.DEFAULT_ENTROPY) -> bytes:
    if not ciphertext.startswith(b"FAKE-DPAPI:"):
        raise dpapi.CredentialProtectionError(
            "Falha ao descriptografar credenciais com Windows DPAPI (código 13)."
        )
    rest = ciphertext[len(b"FAKE-DPAPI:") :]
    if len(rest) < 2:
        raise dpapi.CredentialProtectionError(
            "Falha ao descriptografar credenciais com Windows DPAPI (código 13)."
        )
    tag_len = int.from_bytes(rest[:2], "big")
    tag = rest[2 : 2 + tag_len]
    if tag != (entropy or b""):
        raise dpapi.CredentialProtectionError(
            "Falha ao descriptografar credenciais com Windows DPAPI (código 13)."
        )
    return _xor_cipher(rest[2 + tag_len :])


class _FakeWinFunc:
    def __init__(self, impl: Any) -> None:
        self._impl = impl
        self.argtypes: Any = None
        self.restype: Any = None
        self.calls: list[tuple[Any, ...]] = []

    def __call__(self, *args: Any) -> Any:
        self.calls.append(args)
        return self._impl(*args)


class _FakeDpapiDlls:
    """In-memory mock of crypt32.dll and kernel32.dll using real ctypes buffers."""

    def __init__(
        self,
        *,
        protect_ok: bool = True,
        unprotect_ok: bool = True,
        return_empty_blob: bool = False,
        last_error: int = 5,
    ) -> None:
        self.protect_ok = protect_ok
        self.unprotect_ok = unprotect_ok
        self.return_empty_blob = return_empty_blob
        self.last_error = last_error
        self.loaded: list[tuple[str, bool]] = []
        self.allocated_buffers: list[Any] = []
        self.freed_pointers: list[int] = []
        self.last_in_buf_ref: Any = None

        self.crypt32 = type(
            "FakeCrypt32",
            (),
            {
                "CryptProtectData": _FakeWinFunc(self._crypt_protect),
                "CryptUnprotectData": _FakeWinFunc(self._crypt_unprotect),
            },
        )()
        self.kernel32 = type(
            "FakeKernel32",
            (),
            {
                "LocalFree": _FakeWinFunc(self._local_free),
            },
        )()

    def win_dll(self, name: str, *, use_last_error: bool = False) -> Any:
        self.loaded.append((name, use_last_error))
        if name == "crypt32":
            return self.crypt32
        if name == "kernel32":
            return self.kernel32
        raise OSError(f"Unknown DLL: {name}")

    def _read_blob(self, blob_ref: Any) -> bytes:
        blob = blob_ref._obj
        if not blob.pbData or blob.cbData == 0:
            return b""
        return ctypes.string_at(blob.pbData, blob.cbData)

    def _write_out_blob(self, blob_ref: Any, payload: bytes) -> None:
        blob = blob_ref._obj
        if self.return_empty_blob:
            blob.cbData = 0
            blob.pbData = ctypes.POINTER(ctypes.c_ubyte)()
            return
        buf = ctypes.create_string_buffer(payload, len(payload))
        self.allocated_buffers.append(buf)
        blob.cbData = len(payload)
        blob.pbData = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))

    def _crypt_protect(
        self,
        p_data_in: Any,
        sz_descr: Any,
        p_entropy: Any,
        pv_reserved: Any,
        p_prompt: Any,
        dw_flags: int,
        p_data_out: Any,
    ) -> int:
        assert dw_flags == dpapi.CRYPTPROTECT_UI_FORBIDDEN
        assert pv_reserved is None
        assert p_prompt is None
        if not self.protect_ok:
            return 0
        raw = self._read_blob(p_data_in)
        ent = self._read_blob(p_entropy) if p_entropy is not None else b""
        self.last_in_buf_ref = p_data_in._obj.pbData
        protected = _fake_protect(raw, description=sz_descr or "", entropy=ent)
        self._write_out_blob(p_data_out, protected)
        return 1

    def _crypt_unprotect(
        self,
        p_data_in: Any,
        ppsz_descr: Any,
        p_entropy: Any,
        pv_reserved: Any,
        p_prompt: Any,
        dw_flags: int,
        p_data_out: Any,
    ) -> int:
        assert dw_flags == dpapi.CRYPTPROTECT_UI_FORBIDDEN
        assert ppsz_descr is None
        assert pv_reserved is None
        assert p_prompt is None
        if not self.unprotect_ok:
            return 0
        raw = self._read_blob(p_data_in)
        ent = self._read_blob(p_entropy) if p_entropy is not None else b""
        try:
            plaintext = _fake_unprotect(raw, entropy=ent)
        except dpapi.CredentialProtectionError:
            return 0
        self._write_out_blob(p_data_out, plaintext)
        return 1

    def _local_free(self, ptr: Any) -> Any:
        val = ptr.value if hasattr(ptr, "value") else ptr
        if val:
            self.freed_pointers.append(int(val))
        return None


def test_dpapi_win32_bindings_mocked_roundtrip_and_cleanup() -> None:
    fake = _FakeDpapiDlls()
    plaintext = SENTINEL_SECRET.encode("utf-8")

    with (
        patch.object(dpapi.os, "name", "nt"),
        patch.object(dpapi.ctypes, "WinDLL", fake.win_dll, create=True),
        patch.object(dpapi.ctypes, "get_last_error", lambda: fake.last_error, create=True),
    ):
        ciphertext = dpapi.protect_bytes(plaintext)
        assert ciphertext != plaintext
        assert SENTINEL_SECRET.encode("utf-8") not in ciphertext
        assert ("crypt32", True) in fake.loaded
        assert ("kernel32", True) in fake.loaded
        assert len(fake.freed_pointers) == 1
        assert fake.crypt32.CryptProtectData.argtypes is not None
        assert fake.crypt32.CryptProtectData.restype is not None
        assert fake.kernel32.LocalFree.argtypes is not None

        recovered = dpapi.unprotect_bytes(ciphertext)
        assert recovered == plaintext
        assert len(fake.freed_pointers) == 2
        # Unprotect buffer was zeroed before LocalFree.
        decrypted_c_buf = fake.allocated_buffers[1]
        assert bytes(decrypted_c_buf.raw) == b"\x00" * len(plaintext)

        # Wrong entropy fails closed without leaking plaintext.
        with pytest.raises(dpapi.CredentialProtectionError) as exc_info:
            dpapi.unprotect_bytes(ciphertext, entropy=b"wrong-entropy")
        assert str(fake.last_error) in str(exc_info.value)
        _assert_no_secrets_in_text(str(exc_info.value))


def test_dpapi_error_paths_fail_closed_without_leaking_secrets() -> None:
    # Calling on non-Windows fails closed.
    with patch.object(dpapi.os, "name", "posix"):
        assert dpapi.is_dpapi_available() is False
        with pytest.raises(dpapi.CredentialProtectionError) as exc_p:
            dpapi.protect_bytes(SENTINEL_SECRET.encode("utf-8"))
        _assert_no_secrets_in_text(str(exc_p.value))
        assert exc_p.value.__cause__ is None

        with pytest.raises(dpapi.CredentialProtectionError) as exc_u:
            dpapi.unprotect_bytes(b"some-blob")
        _assert_no_secrets_in_text(str(exc_u.value))

    # CryptProtectData returns FALSE.
    fake_fail = _FakeDpapiDlls(protect_ok=False, unprotect_ok=False, last_error=2148073483)
    with (
        patch.object(dpapi.os, "name", "nt"),
        patch.object(dpapi.ctypes, "WinDLL", fake_fail.win_dll, create=True),
        patch.object(dpapi.ctypes, "get_last_error", lambda: fake_fail.last_error, create=True),
    ):
        with pytest.raises(dpapi.CredentialProtectionError) as exc_pf:
            dpapi.protect_bytes(SENTINEL_SECRET.encode("utf-8"))
        assert "2148073483" in str(exc_pf.value)
        _assert_no_secrets_in_text(str(exc_pf.value))

        with pytest.raises(dpapi.CredentialProtectionError) as exc_uf:
            dpapi.unprotect_bytes(b"cipher-blob")
        assert "2148073483" in str(exc_uf.value)
        _assert_no_secrets_in_text(str(exc_uf.value))

    # Empty output blob returned despite TRUE.
    fake_empty = _FakeDpapiDlls(return_empty_blob=True)
    with (
        patch.object(dpapi.os, "name", "nt"),
        patch.object(dpapi.ctypes, "WinDLL", fake_empty.win_dll, create=True),
        patch.object(dpapi.ctypes, "get_last_error", lambda: 0, create=True),
    ):
        with pytest.raises(dpapi.CredentialProtectionError):
            dpapi.protect_bytes(SENTINEL_SECRET.encode("utf-8"))
        with pytest.raises(dpapi.CredentialProtectionError):
            dpapi.unprotect_bytes(b"cipher-blob")

    # WinDLL fails to load.
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError(f"cannot load dll {SENTINEL_SECRET}")

    with (
        patch.object(dpapi.os, "name", "nt"),
        patch.object(dpapi.ctypes, "WinDLL", _boom, create=True),
    ):
        with pytest.raises(dpapi.CredentialProtectionError) as exc_dll:
            dpapi.protect_bytes(SENTINEL_SECRET.encode("utf-8"))
        _assert_no_secrets_in_text(str(exc_dll.value))
        assert exc_dll.value.__cause__ is None


def test_store_windows_mock_encrypts_at_rest_and_skips_posix_chmod(tmp_path: Path) -> None:
    cfg_path = tmp_path / "ml_integration.json"
    store = MercadoLivreConfigStore(cfg_path)
    state = _sample_state()

    with (
        patch.object(dpapi, "is_dpapi_available", return_value=True),
        patch("ml_inventory.adapters.mercadolivre.credentials.os.chmod") as mock_chmod,
        patch.object(dpapi, "protect_bytes", side_effect=_fake_protect),
        patch.object(dpapi, "unprotect_bytes", side_effect=_fake_unprotect),
    ):
        store.save(state)
        mock_chmod.assert_not_called()

        raw_on_disk = cfg_path.read_text(encoding="utf-8")
        _assert_no_secrets_in_text(raw_on_disk)
        envelope = json.loads(raw_on_disk)
        assert set(envelope.keys()) == {"schema_version", "protection", "ciphertext"}
        assert envelope["schema_version"] == ENVELOPE_SCHEMA_VERSION
        assert envelope["protection"] == PROTECTION_WINDOWS_DPAPI_USER
        assert isinstance(envelope["ciphertext"], str) and len(envelope["ciphertext"]) > 0

        loaded = store.load()
        assert loaded == state
        assert loaded.connected is True

        pub = store.get_public_status()
        assert pub["configured"] is True
        assert pub["connected"] is True
        assert pub["has_client_secret"] is True
        assert pub["client_id"] == SENTINEL_CLIENT_ID
        for hidden in (SENTINEL_SECRET, SENTINEL_ACCESS, SENTINEL_REFRESH, SENTINEL_PKCE, SENTINEL_OAUTH_STATE):
            assert hidden not in json.dumps(pub)

        # Disconnect keeps encrypted envelope on disk and clears tokens.
        disconnected = store.disconnect(clear_app_credentials=False)
        assert disconnected.configured is True
        assert disconnected.connected is False
        assert disconnected.access_token is None
        _assert_no_secrets_in_text(cfg_path.read_text(encoding="utf-8"))
        # No leftover temporary files.
        assert list(tmp_path.glob(".tmp_ml_cfg_*")) == []


def test_store_windows_legacy_plaintext_read_and_atomic_migration(tmp_path: Path) -> None:
    cfg_path = tmp_path / "ml_integration.json"
    legacy_payload = {
        "client_id": SENTINEL_CLIENT_ID,
        "client_secret": SENTINEL_SECRET,
        "redirect_uri": "https://loja.example.com/callback",
        "access_token": SENTINEL_ACCESS,
        "refresh_token": SENTINEL_REFRESH,
        "seller_id": "123456789",
        "seller_nickname": "Loja Legado",
        "pkce_verifier": SENTINEL_PKCE,
        "oauth_state": SENTINEL_OAUTH_STATE,
        "unknown_old_field": "ignored",
    }
    legacy_text = json.dumps(legacy_payload, ensure_ascii=False, indent=2) + "\n"
    cfg_path.write_text(legacy_text, encoding="utf-8")

    store = MercadoLivreConfigStore(cfg_path)
    with (
        patch.object(dpapi, "is_dpapi_available", return_value=True),
        patch.object(dpapi, "protect_bytes", side_effect=_fake_protect),
        patch.object(dpapi, "unprotect_bytes", side_effect=_fake_unprotect),
    ):
        # load() reads legacy without rewriting the file.
        loaded = store.load()
        assert loaded.client_secret == SENTINEL_SECRET
        assert loaded.access_token == SENTINEL_ACCESS
        assert loaded.seller_nickname == "Loja Legado"
        assert cfg_path.read_text(encoding="utf-8") == legacy_text

        # Next write (update) migrates atomically to DPAPI envelope.
        updated = store.update(sync_interval_minutes=20)
        assert updated.sync_interval_minutes == 20
        assert updated.client_secret == SENTINEL_SECRET

        migrated_text = cfg_path.read_text(encoding="utf-8")
        _assert_no_secrets_in_text(migrated_text)
        envelope = json.loads(migrated_text)
        assert envelope["schema_version"] == ENVELOPE_SCHEMA_VERSION
        assert envelope["protection"] == PROTECTION_WINDOWS_DPAPI_USER
        assert store.load() == updated
        assert list(tmp_path.glob(".tmp_ml_cfg_*")) == []


def test_store_windows_never_overwrites_or_writes_plaintext_on_error(tmp_path: Path) -> None:
    cfg_path = tmp_path / "ml_integration.json"
    store = MercadoLivreConfigStore(cfg_path)
    original_legacy = json.dumps(
        {
            "client_id": SENTINEL_CLIENT_ID,
            "client_secret": SENTINEL_SECRET,
            "redirect_uri": "https://loja.example.com/callback",
        }
    )
    cfg_path.write_text(original_legacy, encoding="utf-8")

    def _fail_protect(_data: bytes, **_kwargs: Any) -> bytes:
        raise dpapi.CredentialProtectionError("Falha ao proteger credenciais com Windows DPAPI (código 5).")

    # 1. Encryption failure during save() leaves original file intact and creates no temp file.
    with (
        patch.object(dpapi, "is_dpapi_available", return_value=True),
        patch.object(dpapi, "protect_bytes", side_effect=_fail_protect),
    ):
        with pytest.raises(dpapi.CredentialProtectionError) as exc_info:
            store.save(_sample_state())
        _assert_no_secrets_in_text(str(exc_info.value))
        assert cfg_path.read_text(encoding="utf-8") == original_legacy
        assert list(tmp_path.glob(".tmp_ml_cfg_*")) == []

    # 2. Encryption failure on brand-new path writes NO plaintext file.
    new_cfg_path = tmp_path / "never_written.json"
    new_store = MercadoLivreConfigStore(new_cfg_path)
    with (
        patch.object(dpapi, "is_dpapi_available", return_value=True),
        patch.object(dpapi, "protect_bytes", side_effect=_fail_protect),
    ):
        with pytest.raises(dpapi.CredentialProtectionError):
            new_store.save(_sample_state())
        assert not new_cfg_path.exists()
        assert list(tmp_path.glob(".tmp_ml_cfg_*")) == []

    # 3. os.replace failure preserves original file and removes temp file.
    with (
        patch.object(dpapi, "is_dpapi_available", return_value=True),
        patch.object(dpapi, "protect_bytes", side_effect=_fake_protect),
        patch("ml_inventory.adapters.mercadolivre.credentials.os.replace", side_effect=OSError("disk locked")),
    ):
        with pytest.raises(OSError, match="disk locked"):
            store.save(_sample_state())
        assert cfg_path.read_text(encoding="utf-8") == original_legacy
        assert list(tmp_path.glob(".tmp_ml_cfg_*")) == []

    # 4. Decrypt failure prevents update() / disconnect() from overwriting existing protected file.
    with (
        patch.object(dpapi, "is_dpapi_available", return_value=True),
        patch.object(dpapi, "protect_bytes", side_effect=_fake_protect),
    ):
        store.save(_sample_state())
    protected_snapshot = cfg_path.read_text(encoding="utf-8")

    def _fail_unprotect(_data: bytes, **_kwargs: Any) -> bytes:
        raise dpapi.CredentialProtectionError(
            "Falha ao descriptografar credenciais com Windows DPAPI (código 13)."
        )

    with (
        patch.object(dpapi, "is_dpapi_available", return_value=True),
        patch.object(dpapi, "unprotect_bytes", side_effect=_fail_unprotect),
        patch.object(dpapi, "protect_bytes", side_effect=_fake_protect) as mock_protect,
    ):
        with pytest.raises(dpapi.CredentialProtectionError):
            store.update(sync_interval_minutes=99)
        with pytest.raises(dpapi.CredentialProtectionError):
            store.disconnect(clear_app_credentials=True)
        mock_protect.assert_not_called()
        assert cfg_path.read_text(encoding="utf-8") == protected_snapshot


@pytest.mark.parametrize(
    "bad_content",
    [
        b"\xff\xfe\x00" + SENTINEL_SECRET.encode("utf-8"),
        ('{"client_secret": "' + SENTINEL_SECRET + '", broken').encode("utf-8"),
        json.dumps([SENTINEL_SECRET]).encode("utf-8"),
        json.dumps({"schema_version": 99, "protection": PROTECTION_WINDOWS_DPAPI_USER, "ciphertext": "AA=="}).encode("utf-8"),
        json.dumps({"schema_version": True, "protection": PROTECTION_WINDOWS_DPAPI_USER, "ciphertext": "AA=="}).encode("utf-8"),
        json.dumps({"schema_version": ENVELOPE_SCHEMA_VERSION, "protection": "unknown", "ciphertext": "AA=="}).encode("utf-8"),
        json.dumps({"schema_version": ENVELOPE_SCHEMA_VERSION, "protection": PROTECTION_WINDOWS_DPAPI_USER, "ciphertext": "not!base64"}).encode("utf-8"),
        json.dumps(
            {
                "schema_version": ENVELOPE_SCHEMA_VERSION,
                "protection": PROTECTION_WINDOWS_DPAPI_USER,
                "ciphertext": base64.b64encode(b"FAKE-DPAPI:\x00\x00x").decode("ascii"),
                "client_secret": SENTINEL_SECRET,
            }
        ).encode("utf-8"),
    ],
)
def test_store_corrupt_or_invalid_files_fail_closed_without_leaks_or_overwrite(
    tmp_path: Path, bad_content: bytes
) -> None:
    cfg_path = tmp_path / "ml_integration.json"
    cfg_path.write_bytes(bad_content)
    store = MercadoLivreConfigStore(cfg_path)

    with pytest.raises(dpapi.CredentialProtectionError) as exc_info:
        store.load()
    _assert_no_secrets_in_text(str(exc_info.value))
    _assert_no_secrets_in_text(repr(exc_info.value))
    assert exc_info.value.__cause__ is None

    with pytest.raises(dpapi.CredentialProtectionError):
        store.update(sync_interval_minutes=45)
    assert cfg_path.read_bytes() == bad_content


def test_store_posix_preserves_0600_and_refuses_dpapi_envelope_without_overwrite(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX permission test")

    cfg_path = tmp_path / "ml_integration.json"
    store = MercadoLivreConfigStore(cfg_path)
    state = _sample_state()

    store.save(state)
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
    assert store.load() == state
    # POSIX format remains plaintext JSON compatible with existing installs.
    parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "protection" not in parsed
    assert parsed["client_secret"] == SENTINEL_SECRET

    # A DPAPI-protected file copied onto POSIX fails closed and is never overwritten.
    dpapi_envelope = json.dumps(
        {
            "schema_version": ENVELOPE_SCHEMA_VERSION,
            "protection": PROTECTION_WINDOWS_DPAPI_USER,
            "ciphertext": base64.b64encode(b"windows-blob").decode("ascii"),
        }
    )
    cfg_path.write_text(dpapi_envelope, encoding="utf-8")
    with pytest.raises(dpapi.CredentialProtectionError):
        store.load()
    with pytest.raises(dpapi.CredentialProtectionError):
        store.update(sync_interval_minutes=10)
    assert cfg_path.read_text(encoding="utf-8") == dpapi_envelope


def test_store_windows_write_failure_cleans_up_temp_file(tmp_path: Path) -> None:
    cfg_path = tmp_path / "ml_integration.json"
    store = MercadoLivreConfigStore(cfg_path)
    original = '{"client_id": "KEEP-ME"}\n'
    cfg_path.write_text(original, encoding="utf-8")

    with (
        patch.object(dpapi, "is_dpapi_available", return_value=True),
        patch.object(dpapi, "protect_bytes", side_effect=_fake_protect),
        patch("ml_inventory.adapters.mercadolivre.credentials.os.fsync", side_effect=OSError("io error")),
    ):
        with pytest.raises(OSError, match="io error"):
            store.save(_sample_state())
    assert cfg_path.read_text(encoding="utf-8") == original
    assert list(tmp_path.glob(".tmp_ml_cfg_*")) == []


@pytest.mark.skipif(os.name != "nt", reason="Teste real de Windows DPAPI executa apenas no Windows.")
def test_windows_real_dpapi_roundtrip_and_store_migration(tmp_path: Path) -> None:
    plaintext = SENTINEL_SECRET.encode("utf-8")
    ciphertext = dpapi.protect_bytes(plaintext)
    assert ciphertext != plaintext
    assert plaintext not in ciphertext
    assert dpapi.unprotect_bytes(ciphertext) == plaintext

    with pytest.raises(dpapi.CredentialProtectionError):
        dpapi.unprotect_bytes(ciphertext, entropy=b"entropy-incorreta")
    with pytest.raises(dpapi.CredentialProtectionError):
        dpapi.unprotect_bytes(ciphertext[:-1] + bytes([ciphertext[-1] ^ 0xFF]))

    cfg_path = tmp_path / "ml_integration.json"
    legacy = json.dumps(
        {
            "client_id": SENTINEL_CLIENT_ID,
            "client_secret": SENTINEL_SECRET,
            "redirect_uri": "https://loja.example.com/callback",
            "access_token": SENTINEL_ACCESS,
            "refresh_token": SENTINEL_REFRESH,
            "seller_id": "123456789",
            "pkce_verifier": SENTINEL_PKCE,
            "oauth_state": SENTINEL_OAUTH_STATE,
        }
    )
    cfg_path.write_text(legacy, encoding="utf-8")

    store = MercadoLivreConfigStore(cfg_path)
    loaded_legacy = store.load()
    assert loaded_legacy.client_secret == SENTINEL_SECRET
    # Reading legacy must not rewrite immediately.
    assert cfg_path.read_text(encoding="utf-8") == legacy

    # Next write migrates atomically to real DPAPI envelope.
    updated = store.update(sync_interval_minutes=25)
    raw = cfg_path.read_text(encoding="utf-8")
    _assert_no_secrets_in_text(raw)
    envelope = json.loads(raw)
    assert envelope["schema_version"] == ENVELOPE_SCHEMA_VERSION
    assert envelope["protection"] == PROTECTION_WINDOWS_DPAPI_USER
    assert store.load() == updated

    # Corrupting ciphertext fails closed without overwriting.
    corrupt = dict(envelope)
    corrupt["ciphertext"] = base64.b64encode(b"corrupted-dpapi-blob").decode("ascii")
    corrupt_text = json.dumps(corrupt)
    cfg_path.write_text(corrupt_text, encoding="utf-8")
    with pytest.raises(dpapi.CredentialProtectionError):
        store.update(sync_interval_minutes=5)
    assert cfg_path.read_text(encoding="utf-8") == corrupt_text
