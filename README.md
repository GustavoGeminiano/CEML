# CEML

A small personal local inventory tool (**CEML** — *Controle de Estoque Mercado Livre*) I'm building for my mom's Mercado Livre store.

She sells fitness pants using both her own stock at home and Mercado Livre Fulfillment (Full). Keeping track of everything in spreadsheets got messy fast—for example, if her home stock drops from 10 to 6 overnight, it's hard to tell whether 4 were sold locally or if 2 were sold and 2 were sent to Full. On top of that, the same physical pair of pants can be listed under multiple different Mercado Livre ads.

## What this is supposed to do

- Keep a single source of truth in a local SQLite database instead of overwriting spreadsheet cells.
- Map multiple Mercado Livre listings/variations (and kits) to the same physical piece of clothing.
- Track home stock movements separately from Full shipments (in-transit vs. received), customer returns in transit (with one-click arrival confirmation as sellable or damaged, including partial receipts), and Full's official stock snapshots.
- Import Mercado Livre exported spreadsheets (`Vendas BR` and Full stock reports) without duplicating orders, or sync orders and official Full stock automatically through the Mercado Livre API (OAuth2 + PKCE).
- Give her a clean, responsive, senior-friendly local web UI (`☰` drawer menu, bulk morning home count, packaged as a Windows executable) with automatic local/cloud-folder backups.

## Local setup

Using `uv`:

```bash
uv sync --extra dev
.venv/bin/pytest
```

## Quick CLI example (synthetic)

Initialize a local SQLite database (kept out of git under `./data/`), inspect an ODS `ESTOQUE` tab, and generate an unverified manifest template:

```bash
.venv/bin/ml-inventory init-db --db ./data/inventory.db --backup-dir ./data/backups
.venv/bin/ml-inventory inspect-ods --ods ./data/controle.ods --sheet ESTOQUE
.venv/bin/ml-inventory generate-manifest --ods ./data/controle.ods --output ./data/manifest.json
```

Set each row's `decision` to `ACTIVE`, `OUT_OF_SCOPE`, or `IGNORE`. For an active row, set `identity_verified` to `true`, give it a stable `product.codigo_interno` such as `PANTS-BLACK-M`, and add its confirmed identifiers to `external_mappings`. Multiple listings for the same pair go in the same row's list. A synthetic listing entry looks like this.

```json
{
  "tipo_identificador": "anuncio_variacao",
  "anuncio_id": "MLB9000000001",
  "variacao": "Preto | M",
  "confirmado": true
}
```

Each entry in `kits` has its own `codigo_interno`, `nome`, `identity_verified`, `external_mappings`, and `components`. A tracked component uses `componente_codigo_interno`, `quantidade`, and `controla_estoque: true`. For the pants-and-band kit, add a second component with `nome_acessorio`, `quantidade: 1`, and `controla_estoque: false`.

Apply the reviewed catalog once per database. Record the opening balance from a fresh physical count through `InventoryService.record_opening`.

```bash
.venv/bin/ml-inventory bootstrap --db ./data/inventory.db --ods ./data/controle.ods --manifest ./data/manifest.json
```

Backups and restores use SQLite's native online backup:

```bash
.venv/bin/ml-inventory backup --db ./data/inventory.db --backup-dir ./data/backups
.venv/bin/ml-inventory restore --backup ./data/backups/inventory_backup_20261209_090000_000000.db --db ./data/restored.db
```

## Running the local web UI (Linux)

Start the single-instance local server on `http://127.0.0.1:8765` (serves FastAPI + Jinja2 + vendored local HTMX with zero external runtime dependencies):

```bash
.venv/bin/controle-estoque-web
# or via CLI:
.venv/bin/ml-inventory serve
```

Default data and backup folder resolution:
1. `CONTROLE_ESTOQUE_DATA_DIR` (or `ML_INVENTORY_DATA_DIR`) environment variable, if set
2. Linux: `$XDG_DATA_HOME/ControleEstoqueML` (default `~/.local/share/ControleEstoqueML`)
3. Windows: `%LOCALAPPDATA%\ControleEstoqueML`

You can also override the database file explicitly with `--db` / `CONTROLE_ESTOQUE_DB_PATH` or pass `--no-browser` when running headless.

## Configurar a base pelo Mercado Livre

1. Abra **Menu → Cadastros API**, conecte a conta do vendedor e clique em **Buscar catálogo**. A consulta lista os anúncios ativos e pausados, incluindo suas variações.
2. Adicione um grupo por peça física e selecione esse grupo em cada anúncio ou variação que vende uma unidade da mesma peça. Escolha uma peça cadastrada ou informe nome e código interno para criar uma nova. Para kits, use **Cadastros** para registrar a composição e selecione o kit no grupo. Deixe combinações incertas em **Revisão**. Marque **Fora de escopo** para excluir um anúncio ou variação da análise.
3. Ao abrir a base, informe a quantidade física em casa de cada grupo de peça e a data e hora da contagem. Salvar grava os cadastros, vínculos e abertura de uma vez. Em uma base já aberta, use **Conferir estoque** para lançar quantidades de novas peças ou ajustar saldos existentes.
4. Use **Sincronizar Full e vendas** para atualizar a posição Full e importar as movimentações da API. Em **Pendências**, use **Reaplicar pendências de vínculo** para processar registros históricos depois de cadastrar um vínculo. A importação ODS continua em **Cadastros**, abaixo da entrada **Cadastros API**.

A quantidade em casa vem da contagem física. O Full usa o `inventory_id` ou, quando esse código falta, o identificador do produto Full retornado pela API. Se a sincronização trouxer outro código, revise-o em **Pendências**. Quando faltarem anúncios na consulta, salve os identificadores de anúncio/variação disponíveis e repita **Buscar catálogo**. Use **Atualizar identificadores dos vínculos existentes** para completar SKUs e códigos Full após uma consulta completa. SKUs compartilhados entre destinos diferentes e conflitos com vínculos anteriores ficam para revisão.

O fluxo foi testado com transporte HTTP simulado. A validação com uma loja real depende de uma conta conectada e das permissões da aplicação no Mercado Livre.

## Gerar o executável no Windows

No Windows, instale o Python 3.11 ou mais recente e o `uv`. Abra o PowerShell na pasta do projeto e execute:

```powershell
uv sync --extra build
.venv\Scripts\pyinstaller.exe --noconfirm ControleEstoqueML.spec
```

Abra `dist\ControleEstoqueML.exe`. O aplicativo abre no navegador sem uma janela de terminal. O GitHub Actions também publica o executável após rodar os testes no Windows. [Guia do piloto no Windows](./GUIA_PILOTO_WINDOWS.md)

Os dados ficam em `%LOCALAPPDATA%\ControleEstoqueML`. Se clicar no executável novamente, ele abre o aplicativo no navegador usando a instância que já está rodando. Na tela **Backup**, você pode configurar uma segunda pasta, por exemplo no OneDrive ou no Google Drive, e criar ou restaurar cópias.

## Current status

- **Phase 1 implemented:** SQLite schema & migrations (`WAL`, `foreign_keys`, `user_version`), native backup/restore, pure stock rules & services (cutoffs, reservations, kits, returns, physical counts, reversals, Full shipments/lots), and ODS catalog bootstrap CLI.
- **Phase 2 implemented:** Auto-detecting `Vendas BR` / `Estoque Geral Full` `.xlsx` readers (`python-calamine`), PII stripping, read-only preview, transactional import engine, and pending resolution/reapplication queue.
- **Phase 3 implemented:** Transactional Full shipment UI & manual `a_caminho == 0` receipt suggestions, FastAPI + Jinja2 + vendored HTMX daily UI (stock search, reserving orders drawer, piece explanation/history, `.xlsx` export, purchases, Full withdrawals, returns, physical counts, guided reversals), rotated automatic + secondary-copy SQLite backups & safe restore, single-instance launcher, and PyInstaller `.spec` (`ControleEstoqueML.spec`).
- **Phase 4 implemented:** Windows CI and standalone executable, separate pilot and real databases, and isolated backup restore validation. [Pilot guide](./GUIA_PILOTO_WINDOWS.md)
- **Phase 5A implemented:** Customer returns in transit tracking (`Devoluções em Trânsito`) and `"Já chegou"` confirmation (`Chegou certo` vs `Chegou com avaria`, partial/mixed receipts, per-receipt reversal, and schema v4 migration).
- **Phase 5B implemented:** Clean responsive UI (`☰` slide-over menu, 6-column mobile-friendly stock table, bulk morning home count), plus official Mercado Livre API OAuth2 + PKCE integration and automatic background sync (keeping secrets isolated in `ml_integration.json` outside SQLite backups).
- **Phase 6A implemented:** `SCHEMA_V5` (`config_reposicao`, `compras_fornecedor`, `historico_saldos_diarios`), pre-cutoff historical import support, net daily demand extraction, daily availability reconstruction, pure-Python hierarchical + block-bootstrap forecasting, and Full + Echelon replenishment planning (`ReplenishmentService`).
- **Phase 6B implemented:** `Planejar Reposição` web screen (`/reposicao` + HTMX `/reposicao/painel` with standard GET fallback), `1–4 semanas` and `Normal | Mais seguro` selectors, conditional operational alerts, responsive `Enviar ao Full` & `Comprar para Casa` lists, `/remessas#nova-remessa` prefill shortcut, two-sheet `.xlsx` export (`/reposicao/exportar.xlsx`), `Compras a caminho` management, and collapsible parameter configuration (`/reposicao/config`).
- **Phase 6C implemented:** Walk-forward forecast validation (`forecast_validation.py`), sales charts (`/graficos` + offline SVG trends & product ranking), and Mercado Livre API catalog grouping (`/cadastros/api`).
- **Visual Identity (CEML):** Clean Mercado Livre yellow (`#FFE600`) header bar & yellow-to-gray hero gradient with crisp floating white cards, accessible senior-friendly contrast, consistent `☰` slide-over drawer navigation, and zero external CDN dependencies.
