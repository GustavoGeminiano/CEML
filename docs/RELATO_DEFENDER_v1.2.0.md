# Microsoft Defender Analysis Report Draft — CEML `v1.2.0`

> **Status:** Draft prepared for **human review only** (not submitted to Microsoft).
> **Submission portal:** <https://www.microsoft.com/wdsi/filesubmission>
> **Important:** Do **not** automatically answer *"No"* to *"Do you believe this file contains malware or unwanted software?"* while local file identity, execution status, and detection cause remain unconfirmed. Do not restore quarantined files or submit private user data (`inventory.db`, backups, spreadsheets, or `ml_integration.json`).

---

## Report Text (English — Ready for Review)

**Subject:** Request for analysis — Reported `Trojan:Win32/Wacatac.B!ml` detection involving CEML (`ControleEstoqueML.exe`, reference `v1.2.0`)

### 1. Summary of the Report
A detection labeled **`Trojan:Win32/Wacatac.B!ml`** was reported in connection with **CEML** (*Controle de Estoque e Finanças Mercado Livre*) during a Microsoft Edge / download / execution workflow.

- It is **not confirmed** whether the flagged file was executed.
- It is **not confirmed** which exact version or file hash was present on the affected machine.
- This submission uses the current official release (**`v1.2.0`**) strictly as a reference artifact for technical review. It does **not** claim that the detection is definitely a false positive before Microsoft's analysis.

### 2. Official Reference Release Metadata (Verified via GitHub API)
- **Public repository:** `https://github.com/GustavoGeminiano/CEML`
- **Release:** `CEFML v1.2.0` (ID `493794734`, `draft: false`, `prerelease: false`, published `2026-12-23T00:29:44Z`, author `github-actions[bot]`)
- **Release URL:** `https://github.com/GustavoGeminiano/CEML/releases/tag/v1.2.0`
- **Tag:** `v1.2.0` (annotated tag object `b9edfcc680ac526f5d89f4239d9587640a08380c`)
- **Commit:** `674b47a` (`674b47a48cc2646e83f3f0e199732654416fcf02`)
- **CI Build Run:** `https://github.com/GustavoGeminiano/CEML/actions/runs/51208057296` (`build-windows` on `windows-latest`, `publish-release` on `ubuntu-latest`, conclusion: `success`)

| Artifact | Size | SHA-256 (GitHub API digest) | Notes |
| --- | --- | --- | --- |
| `ControleEstoqueML.exe` | `19,534,077` bytes (~18.63 MiB) | `8da1f53178b425f523f1d5c8a65939ecb41ad40b00391a6165c52b838374b23f` | Published release executable |
| `ControleEstoqueML.exe.sha256` | `88` bytes | `8ecba5d420310d0d8891a380aad26e8e71ea596a4facfe6366e96aed5fd85760` | Manifest contents match `ControleEstoqueML.exe` SHA-256 above |
| `ControleEstoqueML-windows` (CI artifact ZIP) | `19,209,007` bytes (~18.32 MiB) | `46800cbbbb6d0994cd6e7a7bc30ef882e6841a0ed1a9793160d7cbcd04164d85` | Actions artifact archive (not the raw `.exe`) |

- **Download URLs:**
  - `https://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe`
  - `https://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe.sha256`
- **Packaging note:** `v1.2.0` was built with Python 3.12, `uv`, and PyInstaller (`console=False`, `upx=False`, `strip=False`, embedded Windows `VSVersionInfo`, `codesign_identity=None`). The `v1.2.0` build workflow contains **no Authenticode code-signing step**.

### 3. Expected Behavior According to `v1.2.0` Source Code
- **Local web application (`src/ml_inventory/launcher.py`):** Starts a FastAPI + Uvicorn server bound exclusively to `127.0.0.1` (default port `8765`, pilot port `8766`; other hosts are rejected), enforces single-instance execution via a lock file (`app.lock` using `msvcrt.locking` on Windows), and opens the default web browser (unless `--no-browser` is passed). Also supports an optional CLI batch import flag (`--importar-lote`).
- **Local storage (`src/ml_inventory/adapters/web/paths.py`):** Stores data under `%LOCALAPPDATA%\ControleEstoqueML` (or `ControleEstoqueML-Piloto` in pilot mode, or an explicit `--data-dir` / env override): SQLite database (`inventory.db`), backups, rotating logs (`logs/controle_estoque.log`), and an optional `ml_integration.json` file for user-provided OAuth2 credentials. No Windows Registry persistence, startup entries, or scheduled tasks exist in `src/`.
- **Optional Mercado Livre integration (`src/ml_inventory/adapters/mercadolivre/`):** Connects over HTTPS only to `https://auth.mercadolivre.com.br/authorization` and `https://api.mercadolibre.com` if explicitly configured and authorized by the user (with optional periodic sync when connected and `auto_sync_enabled` is enabled).
- **User-triggered updater (`src/ml_inventory/application/updater.py`, `/atualizacoes/*`):** Does **not** check for or download updates on startup.
  - `POST /atualizacoes/verificar`: HTTPS `GET` to `https://api.github.com/repos/GustavoGeminiano/CEML/releases/latest` (enforces HTTPS and restricted GitHub host allowlist on redirects).
  - `POST /atualizacoes/baixar`: Downloads `ControleEstoqueML.exe` and `ControleEstoqueML.exe.sha256` from allowed GitHub HTTPS hosts, verifies file size, `MZ` header, and SHA-256 digest, and serves the file via browser download.
  - `POST /atualizacoes/aplicar` (frozen Windows `.exe` in a writable folder only): Creates a local DB backup, downloads and verifies the new executable (`ControleEstoqueML.exe.new`), and spawns a detached hidden `cmd.exe /d /c` helper script (`%TEMP%\ceml_update_<pid>.cmd`, using `CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW`). The script waits for the running process (and PyInstaller parent PID if present) to exit, renames the current executable to `.old`, moves/copies `.new` into place, relaunches the application with `--no-browser` and reset `_PYI_*` environment variables, and deletes itself. On next startup, `cleanup_old_executable()` removes leftover `.old`/`.new` files.

### 4. Key Uncertainties
1. The exact SHA-256 hash, file size, filename, and release version of the file detected on the affected computer have **not** been confirmed.
2. Whether the detection occurred strictly during Edge download/SmartScreen inspection or during an execution attempt — and whether the binary ever executed — is **not** confirmed.
3. Microsoft Defender diagnostic fields from the affected device (exact `ThreatID`, `AMEngineVersion`, `AntivirusSignatureVersion`, Defender Operational event IDs `1116`–`1119`, `ActionSuccess`, and local `Get-AuthenticodeSignature` status) have **not** been collected yet.
4. Matching SHA-256 values on GitHub Releases only confirm integrity relative to the published CI artifact, not safety on their own.

### 5. Request
Please analyze the official `ControleEstoqueML.exe` (`v1.2.0`, SHA-256 `8da1f53178b425f523f1d5c8a65939ecb41ad40b00391a6165c52b838374b23f`) built from public source commit `674b47a48cc2646e83f3f0e199732654416fcf02` and advise whether the `Trojan:Win32/Wacatac.B!ml` detection reflects:
- a machine-learning false positive associated with an unsigned single-file PyInstaller executable and/or the detached `cmd.exe` self-update helper described above, or
- an actual malicious, compromised, or unwanted behavior requiring remediation.

---

## Pre-Submission Human Review Checklist
- [ ] Confirm whether local Defender telemetry (`ThreatID`, engine/signature versions, event IDs `1116`–`1119`) can be added **without** exposing private paths, usernames, hostnames, or user data.
- [ ] Verify the file you submit (if attaching a binary) comes directly from the official developer/CI artifact and matches `8da1f53178b425f523f1d5c8a65939ecb41ad40b00391a6165c52b838374b23f` (do **not** restore a quarantined file on an affected machine).
- [ ] Select the form answer honestly based on available evidence (note any remaining uncertainty clearly in the comments).
- [ ] Record the resulting **Submission ID** for follow-up.
