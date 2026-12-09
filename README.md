# mom-ml-inventory

A small local inventory tool I'm building for my mom's Mercado Livre store.

She sells fitness pants using both her own stock at home and Mercado Livre Fulfillment (Full). Keeping track of everything in spreadsheets got messy fast—for example, if her home stock drops from 10 to 6 overnight, it's hard to tell whether 4 were sold locally or if 2 were sold and 2 were sent to Full. On top of that, the same physical pair of pants can be listed under multiple different Mercado Livre ads.

## What this is supposed to do

- Keep a single source of truth in a local SQLite database instead of overwriting spreadsheet cells.
- Map multiple Mercado Livre listings/variations (and kits) to the same physical piece of clothing.
- Track home stock movements separately from Full shipments (in-transit vs. received) and Full's official stock snapshots.
- Import Mercado Livre exported spreadsheets (`Vendas BR` and Full stock reports) without duplicating orders.
- Give her a simple local web UI on Windows (packaged as an executable) with automatic local backups.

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

## Current status

- **Phase 1 implemented:** SQLite schema & migrations (`WAL`, `foreign_keys`, `user_version`), native backup/restore, pure stock rules & services (cutoffs, reservations, kits, returns, physical counts, reversals, Full shipments/lots), and ODS catalog bootstrap CLI.
- **Next phases:** Automated `Vendas BR` / Full `.xlsx` importers, pending resolution UI, local web interface, and Windows `.exe` build — see [planejamento-controle-estoque.md](./planejamento-controle-estoque.md) (written in Portuguese).
