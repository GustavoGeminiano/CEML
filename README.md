# mom-ml-inventory

A small local inventory tool I'm building for my mom's Mercado Livre store.

She sells fitness pants using both her own stock at home and Mercado Livre Fulfillment (Full). Keeping track of everything in spreadsheets got messy fast—for example, if her home stock drops from 10 to 6 overnight, it's hard to tell whether 4 were sold locally or if 2 were sold and 2 were sent to Full. On top of that, the same physical pair of pants can be listed under multiple different Mercado Livre ads.

## What this is supposed to do

- Keep a single source of truth in a local SQLite database instead of overwriting spreadsheet cells.
- Map multiple Mercado Livre listings/variations (and kits) to the same physical piece of clothing.
- Track home stock movements separately from Full shipments (in-transit vs. received) and Full's official stock snapshots.
- Import Mercado Livre exported spreadsheets (`Vendas BR` and Full stock reports) without duplicating orders.
- Give her a simple local web UI on Windows (packaged as an executable) with automatic local backups.

## Current status

Planning phase — see [planejamento-controle-estoque.md](./planejamento-controle-estoque.md) (written in Portuguese).
