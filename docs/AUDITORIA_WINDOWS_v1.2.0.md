# Auditoria Defensiva — CEML `v1.2.0` (Pós-Alerta `Wacatac.B!ml`)

> **Data da auditoria:** 2026-12-24  
> **Escopo:** Auditoria estática, de dependências, de procedência de build e de superfície defensiva da tag **`v1.2.0`** do repositório público [`GustavoGeminiano/CEML`](https://github.com/GustavoGeminiano/CEML) após relato de detecção `Trojan:Win32/Wacatac.B!ml`.  
> **Postura e restrições observadas:** nenhum binário foi executado; nenhum teste ofensivo foi realizado; nenhum arquivo de distribuição ou release foi alterado ou publicado; nenhuma técnica para contornar antivírus ou evitar detecção foi buscada ou recomendada; nenhum código-fonte privado ou dado de usuário foi enviado a serviços externos.

---

## 1. Resumo Executivo

Esta auditoria verificou as dependências travadas (`uv.lock` e `htmx.min.js`), os metadados e logs do pipeline de build Windows da tag `v1.2.0`, o escopo de rede, o tratamento de dados sensíveis e os controles de segurança do código-fonte contido na tag.

**Principais constatações factuais:**

1. **Dependências e avisos públicos:** todos os **38 pacotes externos do PyPI** presentes em `uv.lock` tiveram seus **448 artefatos** (wheels e sdists) conferidos contra a API JSON oficial do PyPI sem divergência de hash SHA-256, sem arquivos ausentes e sem versões *yanked*. A consulta pública ao **OSV.dev** e ao campo `vulnerabilities` da API JSON do PyPI retornou **0 avisos públicos conhecidos** para os 38 pacotes Python e para o `htmx.org@2.0.4` (npm). O arquivo local `htmx.min.js` coincide byte a byte com o artefato oficial publicado em `unpkg.com`.
2. **Delta da versão `v1.2.0`:** em relação à `v1.1.2`, a tag `v1.2.0` não adicionou nem atualizou nenhuma dependência externa e não alterou `ControleEstoqueML.spec`, `.github/workflows/windows-build.yml`, `launcher.py`, `updater.py` ou a integração com o Mercado Livre; as mudanças foram apenas em templates HTML, CSS, `finance-tabs.js`, versão do projeto e teste de fumaça da UI.
3. **Integridade da cadeia de build:** o executável oficial `ControleEstoqueML.exe` (`19.534.077` bytes, SHA-256 `8da1f53178b425f523f1d5c8a65939ecb41ad40b00391a6165c52b838374b23f`) foi publicado pelo `github-actions[bot]` a partir do run [`51208057296`](https://github.com/GustavoGeminiano/CEML/actions/runs/51208057296), cujo digest do artefato ZIP (`46800cbbbb6d0994cd6e7a7bc30ef882e6841a0ed1a9793160d7cbcd04164d85`) coincide entre upload no Windows e download no Linux. Contudo, há **lacunas relevantes de cadeia de suprimentos** (ausência de assinatura Authenticode e de assinatura na tag Git, actions referenciadas por tags mutáveis, ausência de proteção de branch/rulesets, ausência de attestations/SLSA e de SBOM, uso de `--clobber` no upload de release e cálculo do SHA-256 apenas no job Linux após transferência).
4. **Escopo de rede e comportamento no código:** o servidor local vincula-se exclusivamente a `127.0.0.1` com `TrustedHostMiddleware`. As únicas comunicações externas no código são opcionais ou disparadas pelo usuário: API oficial do Mercado Livre (`auth.mercadolivre.com.br` e `api.mercadolibre.com`) e GitHub Releases (`api.github.com`, `github.com`, `*.githubusercontent.com`). Não foram encontradas telemetria, URLs de CDNs externas, persistência em Registro/tarefas agendadas ou código ofuscado em `src/`.
5. **Achados defensivos no código:** foram identificados pontos reais de endurecimento (sem relação com evasão de antivírus), incluindo armazenamento de credenciais/tokens OAuth em JSON texto claro sem ACL/DPAPI específica no Windows, validação opcional de `state` no callback OAuth quando o parâmetro é omitido, ausência de limite de tamanho no upload em duas rotas (`/importar/previa` e `/backup/restaurar-arquivo`), ausência de cabeçalhos HTTP de endurecimento e ausência de raiz de confiança criptográfica independente no atualizador.

> **Conclusão de segurança:** os resultados acima **não provam** que a detecção `Wacatac.B!ml` seja falso positivo nem atestam segurança absoluta do binário Windows. A identidade do arquivo sinalizado na máquina afetada (hash SHA-256, origem, versão) e a análise do próprio `.exe` compilado pela Microsoft continuam pendentes.

---

## 2. Alvo Auditado e Separação de Estado (Tag `v1.2.0` vs. Working Tree Local)

| Item | Valor verificado |
| --- | --- |
| Repositório público | `https://github.com/GustavoGeminiano/CEML` (`visibility: PUBLIC`, `isArchived: false`) |
| Tag auditada | `v1.2.0` (tag anotada, objeto `b9edfcc680ac526f5d89f4239d9587640a08380c`) |
| Commit da tag | `674b47a48cc2646e83f3f0e199732654416fcf02` (`2026-12-22 21:26:00 -0300`) |
| Assinatura criptográfica da tag | **Ausente** (`git tag -v v1.2.0` → `error: no signature found`) |
| Diff `uv.lock`, `pyproject.toml`, `ControleEstoqueML.spec`, `src/` (working tree vs. `v1.2.0`) | **Idêntico (sem alterações locais)** |
| Diff `v1.1.2..v1.2.0` | 18 arquivos (`+3116 / -1755`): `pyproject.toml` (somente `version`), `uv.lock` (somente `version` de `mom-ml-inventory`), `src/ml_inventory/__init__.py`, `finance-tabs.js` (novo), `styles.css`, 12 templates HTML e `tests/test_ceml_ui_smoke.py` |

### Diferenças presentes **apenas** no working tree local (NÃO pertencem à tag `v1.2.0`)

Para evitar atribuição incorreta, os itens abaixo existem localmente no momento da auditoria, mas **não** faziam parte do commit `674b47a48cc2646e83f3f0e199732654416fcf02` nem do build `v1.2.0`:

- **Modificados (não commitados):** `.github/workflows/windows-build.yml` (`+182` linhas de suporte opcional a assinatura Authenticode), `GUIA_PILOTO_WINDOWS.md` (`+8`) e `README.md` (`+1/-1`).
- **Não rastreados:** `docs/ASSINATURA_E_DIAGNOSTICO_WINDOWS.md`, `docs/RELATO_DEFENDER_v1.2.0.md`, `scripts/diagnostico-defender.ps1`, `output/`.
- **Binário local em `dist/`:** `dist/ControleEstoqueML` (`21.642.808` bytes, `2026-12-15 18:25`) é um executável **ELF 64-bit x86-64 GNU/Linux** antigo (*BuildID `e150a976096419cc5c8f6263525324b69993c408`*, *stripped*) — **não** é o `ControleEstoqueML.exe` Windows da `v1.2.0`. Ele não foi executado.

---

## 3. Dependências Travadas, Procedência e Avisos Públicos

### 3.1 Inventário do `uv.lock` (`v1.2.0`)

- **Formato:** `version = 1`, `revision = 3`, `requires-python = ">=3.11"`.
- **Total de pacotes:** **39** (`1` pacote local editável `mom-ml-inventory==1.2.0` + **`38` pacotes externos**).
- **Fontes únicas declaradas:** `{"editable": "."}` e `{"registry": "https://pypi.org/simple"}`. Nenhum pacote vem de Git, URL direta, diretório local alternativo ou índice privado.
- **Hosts de distribuição:** 100% dos wheels e sdists externos apontam para `https://files.pythonhosted.org/`.
- **Hashes no lockfile:** **0 entradas sem hash** (`sdist` e todos os `wheels` possuem digest `sha256:...`).

#### Runtime (fechamento direto + transitivo — 21 pacotes)

Diretos (7): `fastapi`, `jinja2`, `openpyxl`, `python-calamine`, `python-multipart`, `tzdata`, `uvicorn`.

| Pacote | Versão | Tipo |
| --- | --- | --- |
| `annotated-doc` | `0.0.7` | Transitivo (runtime) |
| `annotated-types` | `0.8.0` | Transitivo (runtime) |
| `anyio` | `4.16.0` | Transitivo (runtime) |
| `click` | `8.5.1` | Transitivo (runtime) |
| `et-xmlfile` | `2.0.0` | Transitivo (runtime) |
| `fastapi` | `0.166.0` | Direto (runtime) |
| `h11` | `0.16.0` | Transitivo (runtime) |
| `idna` | `3.21` | Transitivo (runtime) |
| `jinja2` | `3.1.6` | Direto (runtime) |
| `markupsafe` | `3.0.4` | Transitivo (runtime) |
| `openpyxl` | `3.1.5` | Direto (runtime) |
| `opentelemetry-api` | `1.46.1` | Transitivo (runtime) |
| `pydantic` | `2.14.4` | Transitivo (runtime) |
| `pydantic-core` | `2.50.5` | Transitivo (runtime) |
| `python-calamine` | `0.10.0` | Direto (runtime) |
| `python-multipart` | `0.0.34` | Direto (runtime) |
| `starlette` | `1.10.0` | Transitivo (runtime) |
| `typing-extensions` | `4.16.0` | Transitivo (runtime) |
| `typing-inspection` | `0.4.5` | Transitivo (runtime) |
| `tzdata` | `2026.6` | Direto (runtime) |
| `uvicorn` | `0.56.0` | Direto (runtime) |

#### Build-only (extra `build` — 8 pacotes)

Direto (1): `pyinstaller`.

`altgraph==0.17.5`, `macholib==1.16.4`, `packaging==26.4` (também usado por `dev`), `pefile==2024.8.26`, `pyinstaller==6.22.3`, `pyinstaller-hooks-contrib==2026.11`, `pywin32-ctypes==0.2.3`, `setuptools==84.2.1`.

#### Dev-only (extra `dev` — 10 pacotes)

Diretos (2): `httpx2`, `pytest`.

`colorama==0.4.6`, `httpcore2==2.18.1`, `httpx2==2.18.1`, `httpx2-jsfetch==1.0`, `iniconfig==2.3.1`, `packaging==26.4` (compartilhado com `build`), `pluggy==1.7.0`, `pygments==2.21.0`, `pytest==9.2.0`, `truststore==0.10.5`.

### 3.2 Verificação de procedência no PyPI

Consulta direta somente leitura à API JSON pública `https://pypi.org/pypi/<pacote>/<versao>/json` (enviando apenas nomes e versões públicos):

- **Pacotes verificados:** `38 / 38`
- **Artefatos (wheels + sdists) comparados por SHA-256:** `448 / 448`
- **Divergências de hash:** `0`
- **Artefatos ausentes no PyPI:** `0`
- **Releases marcadas como *yanked*:** `0`
- **Janela temporal de publicação dos pacotes travados:**
  - Mais antigos: `colorama==0.4.6` (`2022-10-25`), `openpyxl==3.1.5` (`2024-06-28`), `pywin32-ctypes==0.2.3` (`2024-08-14`), `pefile==2024.8.26` (`2024-08-26`), `et-xmlfile==2.0.0` (`2024-10-25`).
  - Mais recentes: `fastapi==0.166.0` (`2026-12-09`), `pyinstaller-hooks-contrib==2026.11` (`2026-12-07`), `uvicorn==0.56.0` (`2026-12-07`), `httpx2==2.18.1` (`2026-12-07`), `httpcore2==2.18.1` (`2026-12-07`).

> **Observação de procedência:** os pacotes de runtime/build usados pelo `v1.2.0` correspondem exatamente às publicações atuais no PyPI. Contudo, coincidência de hash com o PyPI **não** descarta comprometimento *upstream* ainda não reportado ou detecção heurística em um pacote/bootloader legítimo.

### 3.3 Consulta a avisos públicos conhecidos (`pip-audit` / OSV / PyPI)

- **Disponibilidade de `pip-audit`:** a ferramenta `pip-audit` **não** está instalada no ambiente local (e nenhum pacote foi instalado para alterar o ambiente).
- **Alternativa equivalente sem envio de código privado:**
  1. **OSV.dev API pública (`POST https://api.osv.dev/v1/querybatch`)** — enviada apenas com os pares `{ecosystem: "PyPI", name, version}` dos **38 pacotes externos** (excluindo `mom-ml-inventory`): **`0` avisos correspondentes**.
  2. **PyPI JSON API (`vulnerabilities`)** — verificados todos os **38 pacotes externos**: **`0` registros de vulnerabilidade**.
  3. **Biblioteca JavaScript embutida (`htmx.min.js`)** — identificada como `htmx` versão `2.0.4` (licença Zero-Clause BSD em `HTMX-LICENSE.txt`). Consulta `POST https://api.osv.dev/v1/query` para `{ecosystem: "npm", name: "htmx.org", version: "2.0.4"}`: **`0` avisos correspondentes** (`{}`).

### 3.4 Integridade do asset de frontend embutido

- `src/ml_inventory/adapters/web/static/htmx.min.js` (`50.917` bytes) — SHA-256 local: `e209dda5c8235479f3166defc7750e1dbcd5a5c1808b7792fc2e6733768fb447`.
- Download de comparação de `https://unpkg.com/htmx.org@2.0.4/dist/htmx.min.js` (`50.917` bytes) — SHA-256: `e209dda5c8235479f3166defc7750e1dbcd5a5c1808b7792fc2e6733768fb447` (**correspondência exata**).
- `src/ml_inventory/adapters/web/static/finance-tabs.js` (único JS novo em `v1.2.0`, `185` linhas) foi revisado integralmente: JavaScript simples sem dependências externas, sem `eval`/`innerHTML`/`fetch`, manipulando apenas atributos ARIA, `location.hash` e `sessionStorage` (`cefml:fin-tab`).

---

## 4. Integridade da Cadeia de Build e Publicação (`v1.2.0`)

### 4.1 Evidências da execução oficial no GitHub Actions

- **Workflow na tag `v1.2.0`:** `.github/workflows/windows-build.yml` (versão do commit `674b47a`, **sem** o bloco de assinatura adicionado depois apenas no working tree).
- **Run:** [`51208057296`](https://github.com/GustavoGeminiano/CEML/actions/runs/51208057296) (`event: push`, `headBranch: v1.2.0`, `headSha: 674b47a48cc2646e83f3f0e199732654416fcf02`, `conclusion: success`).
- **Job `build-windows` (ID `158167454025`):**
  - Runner: `windows-2025-vs2026`, versão de imagem `20261213.340.1`, runner `2.338.2`.
  - Python: `CPython 3.12.10` (`C:\hostedtoolcache\windows\Python\3.12.10\x64\python3.exe`).
  - `uv`: `0.14.0` (baixado de `astral-sh/uv` releases; **não** fixado no workflow).
  - Instalação: `uv sync --frozen --extra dev --extra build` (`37` pacotes preparados/instalados conforme lockfile).
  - Testes: `pytest -v` → **`177 passed, 2 skipped`**.
  - Empacotamento: `pyinstaller --noconfirm ControleEstoqueML.spec` (`PyInstaller: 6.22.3`, `contrib hooks: 2026.11`, bootloader `PyInstaller\bootloader\Windows-64bit-intel\runw.exe`).
  - Configuração de `ControleEstoqueML.spec`: `console=False`, `upx=False`, `strip=False`, `debug=False`, `codesign_identity=None`, `entitlements_file=None`, `noarchive=False`, `optimize=0`, com `VSVersionInfo` embutido (idioma `041604B0`).
  - Smoke test do binário gerado: executado com sucesso no runner em `127.0.0.1:18765` com `--no-browser`.
  - Upload do artifact `ControleEstoqueML-windows` (`19.209.007` bytes, ID `17611530856`): SHA-256 `46800cbbbb6d0994cd6e7a7bc30ef882e6841a0ed1a9793160d7cbcd04164d85`.
- **Job `publish-release` (ID `158169475209`):**
  - Runner: `ubuntu-26.04`, versão de imagem `20261214.36.1`.
  - Download do artifact validado pelo digest esperado (`46800cbbbb6d0994cd6e7a7bc30ef882e6841a0ed1a9793160d7cbcd04164d85`).
  - Geração de `ControleEstoqueML.exe.sha256` via `sha256sum`.
  - Publicação da release `CEFML v1.2.0` (ID `493794734`, `published_at: 2026-12-23T00:29:44Z`, autor `github-actions[bot]`).

| Artefato | Tamanho | SHA-256 | Observação |
| --- | --- | --- | --- |
| `ControleEstoqueML.exe` (Release) | `19.534.077` bytes | `8da1f53178b425f523f1d5c8a65939ecb41ad40b00391a6165c52b838374b23f` | Digest oficial da API do GitHub |
| `ControleEstoqueML.exe.sha256` (Release) | `88` bytes | `8ecba5d420310d0d8891a380aad26e8e71ea596a4facfe6366e96aed5fd85760` | Conteúdo baixado: `8da1f531...4b23f  ControleEstoqueML.exe` |
| `ControleEstoqueML-windows` (CI artifact ZIP) | `19.209.007` bytes | `46800cbbbb6d0994cd6e7a7bc30ef882e6841a0ed1a9793160d7cbcd04164d85` | Igual no upload (Windows) e no download (Linux) |

### 4.2 Actions usadas na tag `v1.2.0` (pinning por tag mutável)

No arquivo `.github/workflows/windows-build.yml` da tag `v1.2.0`, todas as actions estão referenciadas por tags principais mutáveis em vez de SHA completo:

| Action no YAML | SHA efetivamente resolvido no run `51208057296` |
| --- | --- |
| `actions/checkout@v4` | `11d5960a326750d5838078e36cf38b85af677262` |
| `actions/setup-python@v5` | `a26af69be951a213d495a4c3e4e4022e16d87065` |
| `astral-sh/setup-uv@v5` | `d4b2f3b6ecc6e67c4457f6d3e41ec42d3d0fcb86` |
| `actions/upload-artifact@v4` | `ea165f8d65b6e75b540449e92b4886f43607fa02` |
| `actions/download-artifact@v4` | `d3f86a106a0bac45b974a628896c90dbdf5c8093` |

*(Os logs também registram aviso de depreciação do Node.js 20 nessas versões de actions, forçadas a rodar em Node.js 24.)*

### 4.3 Pontos de atenção na integridade da cadeia de build e governança do repositório

| Severidade | Achado | Evidência |
| --- | --- | --- |
| Alta | **Executável sem assinatura Authenticode** | `ControleEstoqueML.spec:117` (`codesign_identity=None`); workflow da tag `v1.2.0` não possui etapa de assinatura. |
| Média | **Sem proteção de branch/rulesets em `main` e sem assinatura na tag `v1.2.0`** | API retornou `404 Branch not protected` em `/branches/main/protection` e `[]` em `/rulesets`; `git tag -v v1.2.0` → `error: no signature found`. |
| Média | **Actions fixadas por tag mutável e `uv` sem versão fixa** | `@v4`/`@v5` em `windows-build.yml` (linhas 24, 27, 32, 146, 162) e `setup-uv@v5` sem `version:`. |
| Média | **Ausência de Artifact Attestations (SLSA/Sigstore) e SBOM** | `GET /repos/GustavoGeminiano/CEML/attestations` retornou `404`; release publica apenas `.exe` e `.exe.sha256`. |
| Baixa | **Possibilidade de sobrescrever release existente (`--clobber`)** | `windows-build.yml:179-183` executa `gh release upload ... --clobber` se a tag já tiver release publicada. |
| Baixa | **Hash do `.exe` não é registrado ainda no job Windows** | O checksum `sha256sum` só é gerado no `publish-release` (Linux) após download do ZIP; embora o digest do ZIP coincida, registrar o hash do `.exe` antes do upload fecha a verificação ponta a ponta. |
| Baixa | **Cache do `uv` habilitado no CI** | `enable-cache: true` em `setup-uv@v5`. O `uv sync --frozen` valida hashes do `uv.lock`, reduzindo risco de alteração de pacotes, mas cache em CI público é superfície adicional de atenção. |
| Baixa | **Dependabot security updates desabilitado** | `security_and_analysis` mostra `secret_scanning: enabled` e `secret_scanning_push_protection: enabled`, porém `dependabot_security_updates: disabled` (e `validity_checks`/`non_provider_patterns` desabilitados). |
| Informativo | **Dependências de `dev` instaladas no mesmo ambiente de build** | `uv sync --frozen --extra dev --extra build` instala `pytest`/`httpx2` no `.venv` usado pelo PyInstaller (o spec empacota apenas o grafo importado por `launcher.py`, `hiddenimports` e `collect_submodules("ml_inventory")`). |

---

## 5. Revisão de Escopo de Rede

Varredura estática em todos os arquivos `.py`, `.html`, `.js` e `.css` de `src/` (excluindo `htmx.min.js`, validado separadamente):

| Origem / Destino | Gatilho | Evidência |
| --- | --- | --- |
| `http://127.0.0.1:<porta>` (`8765` real, `8766` piloto) | Ao iniciar | `launcher.py:31-33,189-190` recusa qualquer host diferente de `127.0.0.1`. `app.py:431` aplica `TrustedHostMiddleware(allowed_hosts=["127.0.0.1", "localhost"])`. |
| `https://auth.mercadolivre.com.br/authorization` | Opt-in (usuário inicia OAuth) | `adapters/mercadolivre/client.py:22,44-62`. |
| `https://api.mercadolibre.com` | Opt-in (OAuth/sync manual ou automático após conexão) | `adapters/mercadolivre/client.py:23,141-471`; `app.py:344-380` só sincroniza em segundo plano se `ml_state.connected and ml_state.auto_sync_enabled`. |
| `https://api.github.com/repos/GustavoGeminiano/CEML/releases/latest` | Somente ação explícita do usuário (`POST /atualizacoes/*`) | `application/updater.py:26,34,214`. Sem verificação automática no startup. |
| `https://github.com` e `https://*.githubusercontent.com` | Somente ao baixar/aplicar atualização | `application/updater.py:27-33,119-143`, com `_RestrictedRedirectHandler` exigindo HTTPS, porta padrão/443 e host na allowlist em cada redirecionamento. |
| Link informativo em HTML: `https://developers.mercadolivre.com.br/devcenter` | Clique manual do usuário | `templates/integracao_ml.html:64` (`rel="noopener noreferrer"`). |

**Ausências confirmadas:**

- Nenhuma biblioteca de telemetria, analytics, crash reporting ou atualização silenciosa encontrada em `src/`.
- Nenhum `@import`, fonte remota, CDN, script ou folha de estilo externa referenciada em `templates/`, `styles.css` ou arquivos `.js` próprios.
- `launcher.py:130` usa `urllib.request.ProxyHandler({})` ao consultar o próprio `http://127.0.0.1:<port>/health`.
- **Observação menor:** `adapters/mercadolivre/client.py:118` usa `urllib.request.urlopen(req, timeout=self.timeout)` sem handler customizado para restringir redirecionamentos (diferente de `updater.py`), embora as URLs iniciais sejam sempre construídas a partir das constantes `ML_API_BASE` e `ML_AUTH_URL`.

---

## 6. Revisão de Dados Sensíveis, Permissões e Superfície de Execução

### 6.1 Armazenamento local e segregação de segredos

- **Diretório padrão:** `%LOCALAPPDATA%\ControleEstoqueML` (ou `ControleEstoqueML-Piloto` no modo piloto; `$XDG_DATA_HOME` / `~/.local/share` em POSIX), conforme `adapters/web/paths.py:31-65`.
- **Banco de dados e backups:** `inventory.db` em SQLite (WAL, `foreign_keys = ON`, `integrity_check` em backup/restauração). Backups em `<data_dir>/backups` e pasta secundária opcional configurada pelo usuário (OneDrive/Google Drive/Dropbox/Nextcloud).
- **Segredos OAuth:** armazenados **fora** do SQLite em `<data_dir>/ml_integration.json` (`app.py:318`, `adapters/mercadolivre/credentials.py:1-5`), evitando que backups do banco em nuvem carreguem tokens.
- **Planilhas enviadas:** armazenadas em `<data_dir>/<stem>-planilhas/*.json` em Base64 (`adapters/web/report_files.py`). Em POSIX aplica `chmod 0o700` no diretório.
- **Logs:** `<data_dir>/logs/controle_estoque.log` (`RotatingFileHandler`, 1 MB × 3) e `logs/updater.log`. A varredura em `src/` não encontrou linhas de `logger.*` ou `print(...)` registrando tokens, secrets ou cabeçalhos de autorização (`0` ocorrências).

### 6.2 APIs de sistema operacional e comportamento do atualizador

- **Sem persistência:** nenhum uso de `winreg`/Registro do Windows, tarefas agendadas, serviços ou pasta de inicialização foi encontrado em `src/`.
- **Sem avaliação dinâmica ou desserialização insegura:** nenhuma ocorrência de `pickle`, `marshal`, `shelve`, `eval()`, `exec()` Python ou `__import__()` foi encontrada em `src/`.
- **Trava de instância única:** `launcher.py:69-104` usa `msvcrt.locking` no Windows (`fcntl.flock` em POSIX) sobre `app.lock`.
- **Exibição de erro fatal:** `launcher.py:391-399` usa `ctypes.windll.user32.MessageBoxW` exclusivamente para exibir erro fatal quando `console=False`.
- **Atualizador interno (acionado apenas por `POST /atualizacoes/aplicar` no `.exe` Windows):** `application/updater.py:449-624` baixa `ControleEstoqueML.exe.new` e `ControleEstoqueML.exe.sha256` via HTTPS, verifica tamanho (`>= 10.000.000` bytes e igual ao informado pela API), cabeçalho `MZ` e SHA-256; grava um script `.cmd` em `tempfile.gettempdir()` (`ceml_update_<pid>.cmd`), inicia `cmd.exe /d /c <script>` com `CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW`, aguarda o encerramento do processo (e do processo pai do PyInstaller, se houver) usando `tasklist`/`ping -n 2 127.0.0.1`, renomeia o `.exe` atual para `.old`, move/copia `.new` para o lugar, reinicia o executável com `--no-browser` e remove o próprio `.cmd`. Esse mecanismo está documentado aqui apenas como **fato objetivo de comportamento** (nenhuma mudança para evitar antivírus é sugerida).

### 6.3 Achados defensivos e de endurecimento no código (`v1.2.0`)

| Severidade | Achado | Localização / Evidência |
| --- | --- | --- |
| Média | **Credenciais e tokens OAuth em JSON texto claro sem ACL/DPAPI no Windows** | `adapters/mercadolivre/credentials.py:78-104`: `ml_integration.json` armazena `client_secret`, `access_token`, `refresh_token` e `pkce_verifier` em texto claro. `os.chmod(..., 0o600)` só é executado quando `os.name == "posix"`; no Windows depende apenas das ACLs herdadas de `%LOCALAPPDATA%`. |
| Média | **Raiz de confiança única no atualizador (sem assinatura criptográfica independente)** | `application/updater.py:320-401`: verifica SHA-256 contra `ControleEstoqueML.exe.sha256` baixado da **mesma** release do GitHub. Protege contra corrupção/truncamento/MITM, mas não contra comprometimento da conta/repositório GitHub ou da própria release. |
| Baixa–Média | **Validação de `state` no callback OAuth é pulada se o parâmetro for omitido** | `adapters/web/app.py:3689` passa `state_param=state or None`; `adapters/mercadolivre/client.py:190` checa `if state_param is not None and cfg.oauth_state and state_param != cfg.oauth_state:`. O mesmo padrão aparece em `extract_code_from_input` (`client.py:79`). Em cenário de servidor local isso permite concluir um callback sem validar `state` quando ausente. |
| Baixa | **Duas rotas de upload leem o arquivo inteiro em memória sem limite explícito** | `app.py:1407` (`/importar/previa`) e `app.py:3575` (`/backup/restaurar-arquivo`) usam `arquivo.file.read()` sem teto, diferentemente de `/importar/rapido`, `/importar/arquivos/*` e `/cadastros/automatico` (limitados a `20 MiB + 1`). |
| Baixa | **Ausência de cabeçalhos HTTP de segurança padrão** | `app.py:433-446`: há proteção CSRF (`sec-fetch-site == "cross-site"` e comparação de `Origin`) em `POST` e `docs_url`/`redoc_url`/`openapi_url` desativados, mas não são definidos `Content-Security-Policy`, `X-Frame-Options`, `X-Content-Type-Options` ou `Referrer-Policy`. |
| Baixa | **Validação de `redirect_uri` apenas por prefixo** | `app.py:3635` verifica apenas `ruri.startswith("https://")`, sem validar parsing completo de host/esquema/porta. |
| Baixa | **Exibição de `client_id` sem máscara em `get_public_status()`** | `credentials.py:148`: `client_secret`, `access_token` e `refresh_token` não são expostos, mas `client_id` completo é retornado ao lado de `client_id_masked` para preencher o formulário. |
| Informativo | **Sem autenticação na interface local loopback (por design)** | Qualquer processo no mesmo host capaz de acessar `http://127.0.0.1:8765` pode invocar rotas como `/backup/baixar`, `/atualizacoes/*`, `/integracoes/mercadolivre/*` e `/encerrar`. |
| Informativo | **SQL dinâmico verificado como seguro** | As 2 ocorrências detectadas (`migrations.py:336` e `bootstrap.py:235`) usam `int(step.version)` e tuplas constantes de nomes de tabela/coluna com `produto_id` parametrizado (`?`). |
| Informativo | **Escrita de HTML/JS e uso de `innerHTML`** | Nenhum filtro `|safe` ou `Markup(...)` encontrado em templates Jinja2. Ocorrências de `innerHTML` em JS próprio apenas limpam conteúdo (`= ""`). `report_files.py:60-63` limita tamanho descompactado de `.xlsx` a 150 MiB (mitigação contra zip bomb). |
| Informativo | **Nome previsível de script temporário do atualizador** | `application/updater.py:602` cria `%TEMP%\ceml_update_<pid>.cmd` com nome previsível no diretório temporário do usuário (mitigado no Windows quando `%TEMP%` é por usuário). |

---

## 7. Cobertura e Limites da Auditoria

### O que foi coberto

- Verificação integral de integridade do `uv.lock` da tag `v1.2.0` (`38` pacotes PyPI / `448` artefatos) contra a API JSON oficial do PyPI.
- Consulta pública de avisos conhecidos via **OSV.dev** (38 pacotes PyPI + `htmx.org@2.0.4` npm) e via campo `vulnerabilities` da API JSON do PyPI, sem envio de código privado.
- Conferência de integridade byte a byte de `htmx.min.js` v2.0.4 contra `unpkg.com`.
- Verificação dos metadados e logs completos de `build-windows` e `publish-release` do run `51208057296`, além da configuração de proteção/segurança do repositório no GitHub.
- Revisão estática do código-fonte de `src/`, `pyproject.toml`, `ControleEstoqueML.spec` e `.github/workflows/windows-build.yml` na tag `v1.2.0` (incluindo o diff completo `v1.1.2..v1.2.0`).

### O que **não** foi coberto (limites)

- **Binário Windows não analisado nem executado:** o `ControleEstoqueML.exe` oficial da `v1.2.0` não foi baixado, extraído, desmontado nem executado; portanto, não foi realizada inspeção interna do bundle PyInstaller nem do bootloader `runw.exe`/DLLs efetivamente embutidas pelo runner Windows.
- **Incidente local não correlacionado:** não há confirmação do hash SHA-256, tamanho, versão ou origem do arquivo sinalizado na máquina afetada, nem coleta dos registros do Microsoft Defender (`ThreatID`, `AMEngineVersion`, `AntivirusSignatureVersion`, eventos `1116`–`1119`, `ActionSuccess`).
- **`pip-audit` não executado localmente:** o pacote não estava instalado no ambiente; a cobertura de avisos conhecidos foi feita diretamente via APIs públicas equivalentes (OSV.dev e PyPI JSON API), refletindo o estado dessas bases em **2026-12-24**. Vulnerabilidades não publicadas, zero-days ou comprometimentos sem advisory não são detectáveis por esse método.
- **Reprodutibilidade não testada:** não houve rebuild Windows limpo em máquina isolada para comparar binários bit a bit.
- **Dependências do sistema no runner:** o conteúdo exato do `python312.dll`, bibliotecas do Windows SDK e cache do GitHub Actions no runner `windows-2025-vs2026` no momento do build não foi auditado em nível binário.
- **Análise dinâmica de rede/processo não realizada:** as conclusões de escopo de rede e ausência de persistência baseiam-se em análise estática de `src/` e na conferência das dependências travadas, não em captura de tráfego ou monitoramento de sistema em tempo de execução.

---

## 8. Recomendações Defensivas Priorizadas

*(Todas as recomendações abaixo visam exclusivamente integridade, procedência, redução de superfície de risco e proteção de dados do usuário — nenhuma visa evitar detecção por antivírus.)*

1. **Confirmar a evidência do incidente antes de concluir a causa:** coletar na máquina afetada apenas em modo somente leitura (sem restaurar quarentena) os campos do Microsoft Defender (`ThreatName`, `ThreatID`, versões de engine/definições, eventos `1116`–`1119`, se houve execução) e, se aplicável, revisar/encaminhar o relatório oficial da cópia do desenvolvedor via portal da Microsoft (ver [RELATO_DEFENDER_v1.2.0.md](./RELATO_DEFENDER_v1.2.0.md) e [ASSINATURA_E_DIAGNOSTICO_WINDOWS.md](./ASSINATURA_E_DIAGNOSTICO_WINDOWS.md)).
2. **Endurecer a cadeia de build e distribuição (próximas tags):**
   - Adotar **assinatura Authenticode** com certificado confiável (ou serviço de assinatura em nuvem/HSM) e publicar metadados verificáveis; revisar e consolidar o rascunho local de `.github/workflows/windows-build.yml` em PR dedicada.
   - Fixar todas as GitHub Actions por **commit SHA completo** e fixar a versão do `uv` no workflow.
   - Ativar **proteção de branch / rulesets** em `main` e proteção para tags `v*`, e passar a **assinar tags de release** (GPG/SSH).
   - Remover `--clobber` para tags publicadas (tornando releases imutáveis), registrar o SHA-256 do `.exe` ainda no job `build-windows` antes do upload e considerar **Artifact Attestations** (`actions/attest-build-provenance`) + geração de **SBOM**.
   - Ativar **Dependabot security updates** e integrar `pip-audit` (contra `uv.lock` exportado, apenas nomes/versões públicos) ao CI.
3. **Endurecer proteção de segredos e controles de aplicação:**
   - No Windows, proteger `ml_integration.json` com **DPAPI / Windows Credential Manager** (ou, no mínimo, ACL restrita ao SID do usuário atual).
   - Tornar **obrigatória** a presença e igualdade do parâmetro `state` em `integracao_ml_callback` e `extract_code_from_input` sempre que `cfg.oauth_state` estiver definido, e validar `redirect_uri` com `urllib.parse.urlparse`.
   - Aplicar o limite `MAX_FILE_BYTES + 1` (20 MiB) em `/importar/previa` e `/backup/restaurar-arquivo`.
   - Adicionar cabeçalhos defensivos padrão nas respostas HTTP (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer` e `Content-Security-Policy` compatível com ativos locais).
   - Avaliar uso de nome aleatório via `tempfile.mkstemp` para o script auxiliar em `%TEMP%` no atualizador e, no futuro, verificação de assinatura independente no download de atualizações (além do SHA-256 publicado no mesmo release).

---

## 9. Referências de Evidências Utilizadas

- Tag Git local e árvore de commits: `v1.2.0` (`674b47a48cc2646e83f3f0e199732654416fcf02`), `git diff v1.1.2..v1.2.0`, `git tag -v v1.2.0`.
- Arquivos auditados da tag `v1.2.0`: `pyproject.toml`, `uv.lock`, `ControleEstoqueML.spec`, `.github/workflows/windows-build.yml` (via `git show v1.2.0:...`), `src/ml_inventory/launcher.py`, `src/ml_inventory/application/updater.py`, `src/ml_inventory/application/backups.py`, `src/ml_inventory/application/bootstrap.py`, `src/ml_inventory/adapters/web/app.py`, `src/ml_inventory/adapters/web/paths.py`, `src/ml_inventory/adapters/web/report_files.py`, `src/ml_inventory/adapters/web/static/finance-tabs.js`, `src/ml_inventory/adapters/web/static/htmx.min.js`, `src/ml_inventory/adapters/sqlite/connection.py`, `src/ml_inventory/adapters/mercadolivre/credentials.py`, `src/ml_inventory/adapters/mercadolivre/client.py`, `src/ml_inventory/adapters/mercadolivre/sync.py`.
- APIs públicas consultadas (somente leitura, sem envio de código privado):
  - GitHub API (`gh`): release `v1.2.0`, run `51208057296`, jobs `158167454025` e `158169475209`, artefato `17611530856`, configurações de segurança/proteção/attestations do repositório.
  - Release asset texto: `https://github.com/GustavoGeminiano/CEML/releases/download/v1.2.0/ControleEstoqueML.exe.sha256` (apenas o manifesto de 88 bytes; o `.exe` não foi baixado nem executado).
  - PyPI JSON API: `https://pypi.org/pypi/<pacote>/<versao>/json` (38 pacotes, 448 artefatos e campo `vulnerabilities`).
  - OSV.dev API: `https://api.osv.dev/v1/querybatch` (38 pacotes PyPI) e `https://api.osv.dev/v1/query` (`npm:htmx.org@2.0.4`).
  - Verificação de hash `htmx.min.js`: `https://unpkg.com/htmx.org@2.0.4/dist/htmx.min.js`.
