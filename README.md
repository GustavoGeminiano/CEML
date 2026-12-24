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

Abra `dist\ControleEstoqueML.exe`. O aplicativo abre no navegador sem uma janela de terminal. O GitHub Actions também publica o executável após rodar os testes no Windows, com suporte opcional a assinatura Authenticode para releases. [Guia do piloto no Windows](./GUIA_PILOTO_WINDOWS.md) · [Assinatura Authenticode e diagnóstico de bloqueio no Windows](./docs/ASSINATURA_E_DIAGNOSTICO_WINDOWS.md)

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

### Report inbox (Importação)

The **Importação** page keeps one current file per report: sales, general Full stock, consolidated movements, warehouse returns, shipping planning, storage costs, and CPG reimbursements. Each slot supports upload, download, replacement, and removal. Files persist locally in `<database-stem>-planilhas/` next to the database, with separate inboxes for different databases. The originals may contain buyer information; they are not part of SQLite backups and must not be committed to Git.

Saving or removing a file does not change confirmed inventory records. Sales and general Full stock can be sent from their slots to the existing preview/confirmation workflow. Other reports are stored for consultation only; their automatic processing remains pending. The ODS registration flow remains in **Cadastros**. Files must be valid XLSX documents up to 20 MiB.

Na prévia de **Vendas BR** ou **Relatório geral de estoque Full**, o CEML propõe o cadastro de calças e leggings com SKU, cor e tamanho coerentes. Vínculos já confirmados, exclusões e composições de kits são preservados. Identidades incompletas ou conflitantes ficam para conferência ao importar. Os demais relatórios ficam disponíveis para consulta.

Antes da abertura, confirme **Cadastrar peças** na prévia de Vendas BR. Use **Conferir estoque** para gravar a contagem física inicial e, em seguida, confirme a importação das vendas. O Full atualiza as quantidades do centro de distribuição. Na contagem em casa, **N/A** identifica uma peça ainda sem contagem física, enquanto **0** registra uma conferência sem unidades.

### Importação em lote pelo EchoFlow

Depois de baixar os relatórios no Mercado Livre, o agente do EchoFlow pode executar o importador pelo terminal. Use os caminhos dos arquivos baixados e indique o banco da operação no argumento `--db`. O banco deve ter sido inicializado pelo aplicativo e, para Vendas BR, deve ter a abertura de estoque configurada. O lote encerra sem iniciar o servidor web.

No **Windows**, use PowerShell. `Start-Process -Wait -PassThru` aguarda o executável gráfico e permite capturar seu código de saída. Substitua os caminhos do exemplo pelos da instalação e dos downloads.

```powershell
$exe = 'C:\Controle Estoque\ControleEstoqueML.exe'
$db = Join-Path $env:LOCALAPPDATA 'ControleEstoqueML\inventory.db'
$vendas = Join-Path $HOME 'Downloads\Vendas BR.xlsx'
$full = Join-Path $HOME 'Downloads\Estoque Geral Full.xlsx'
$argumentos = '--db "{0}" --importar-lote "{1}" "{2}"' -f $db, $vendas, $full
$processo = Start-Process -FilePath $exe -ArgumentList $argumentos -Wait -PassThru
$processo.ExitCode
```

No **Linux**, use o comando instalado no ambiente Python do projeto.

```bash
db="${XDG_DATA_HOME:-$HOME/.local/share}/ControleEstoqueML/inventory.db"
controle-estoque-web --db "$db" --importar-lote \
  "$HOME/Downloads/Vendas BR.xlsx" "$HOME/Downloads/Estoque Geral Full.xlsx"
codigo=$?
printf 'Código de saída: %s\n' "$codigo"
```

O lote aceita um ou mais arquivos Vendas BR e Estoque Geral Full. Acrescente `--triagem-full "caminho/Triagem Full.xlsx"` para conciliar a triagem do armazém após importar os relatórios, na mesma transação. Use `--abrangencia-full parcial` para snapshots parciais. Se precisar informar a data de referência de um único relatório Full, use, por exemplo, `--referencia-full "2026-12-09T14:30:00-03:00"`.

| Código | Resultado |
| --- | --- |
| `0` | Lote concluído sem pendências nos relatórios ou na triagem. |
| `1` | Falha de validação, importação ou registro da execução. Consulte o log. |
| `2` | Lote gravado com pendências para revisão. |

O backup anterior ao lote fica em `backups/` ao lado do banco. Consulte `logs/<nome-do-arquivo-do-banco>.importacao-lote.jsonl` no mesmo diretório do banco. Por exemplo, o log de `inventory.db` é `logs/inventory.db.importacao-lote.jsonl`. Cada execução registra um identificador e os resultados por relatório, incluindo hash, quantidade de registros aplicados e pendências. A repetição de arquivos idênticos reaproveita o registro confirmado por hash, sem duplicar vendas ou snapshots.

Os eventos `iniciada` e `preparada` sem um evento final indicam uma execução interrompida. Se a gravação do log final falhar após a confirmação do SQLite, o código será `1` e os dados já poderão estar gravados. Verifique o estado do banco e o identificador da execução antes de prosseguir.

**Rotina das 6h.** Na implantação, exporte até um ano de Vendas BR. Nos dias seguintes, baixe novamente um intervalo que inclua pedidos recentes e pedidos antigos ainda sujeitos a alteração. O aplicativo só descobre atualizações presentes nos arquivos fornecidos. No EchoFlow, configure o acionamento diário para 06:00 no fuso local, aguarde o download terminar, execute o comando acima e registre seu código de saída. A interface **Salvar todos** arquiva as planilhas selecionadas. O processamento ocorre pela confirmação de importação ou pelo comando de lote.

**Leitura da manhã.** A tela Estoque mostra o disponível contado em Casa, as unidades aptas no snapshot Full, as devoluções a caminho de Casa e o último evento do lote. Confira o destino das devoluções Full em aberto. Para retorno a Casa, use **Já chegou** ao receber as peças e informe quantas chegaram boas ou avariadas. Para retorno ao Full, a posição disponível continua vindo do snapshot. A conciliação automática da triagem exige um item Full unitário compatível por pedido e SKU/código ML, com resultado explícito de disponibilidade para venda. Linhas repetidas, destinos mistos ou vínculos incertos exigem conferência da planilha e da venda. O consolidado agregado, custos, planejamento e reembolsos ficam para consulta. Relatórios com aviso de exportação incompleta também geram saída 2, inclusive na repetição.

**Reposição.** Selecione uma, duas ou quatro semanas na tela Reposição. A opção anterior de três semanas também está disponível. O histórico anterior à abertura preserva as vendas para consulta sem reduzir o saldo contado. A avaliação de sazonalidade depende da cobertura de dias com disponibilidade conhecida. Valores de receita ausentes no relatório permanecem desconhecidos.

### Responsive interface

Secondary forms, report uploads, history, and maintenance options use native expandable sections. Click the arrow or focus the heading and press Enter/Space. Each report keeps its current filename visible while collapsed; selecting a replacement also updates that summary. Closing a section preserves the selected file for **Salvar todos os relatórios**. Disclosure state is remembered for the current browser session. Direct links and invalid form fields open their containing sections automatically.

Daily stock totals, counting controls, and action-required alerts remain available. The interface adapts from narrow phone screens to desktop, with larger touch targets and keyboard navigation in the menu.

### Financeiro

Em **Financeiro**, escolha a competência e confira o resultado gerencial e as pendências. Os totais parciais somam apenas valores conhecidos. A margem usa a receita após os reembolsos registrados. A comparação usa o mês anterior.

- **Custo das peças** usa o cadastro físico. Selecione uma ou mais peças e a data de vigência. Um campo vazio registra custo desconhecido e zero registra custo conhecido de R$ 0,00. Kits usam a composição registrada na venda. O custo de uma devolução revendável usa a vigência da venda e retorna ao resultado na competência da confirmação física. Uma peça avariada mantém o custo já reconhecido.
- **Gastos e lançamentos** aceita despesas, compras de estoque, taxas, reembolsos, recebimentos e preenchimento de receita ausente por referência de item. A referência identifica o comprovante. Reutilizar o tipo e a referência corrige o registro. Uma despesa mensal gera uma ocorrência por competência, com a data ajustada ao último dia nos meses curtos. Cada ocorrência pode ser paga ou corrigida pela própria referência.
- **Cobranças pela API do Mercado Livre.** Com a conta conectada, o app busca as cobranças e estornos pelo relatório de faturamento (no máximo a cada 3 horas, ou ao clicar em **Sincronizar agora**). Cada cobrança é gravada uma vez pelo identificador. As vendas sem Vendas BR são calculadas com os pedidos e as cobranças da própria venda. Publicidade, Full, assinatura e cobranças feitas depois da venda viram lançamentos automáticos com referência `mlapi:<tipo>:<mês>`. A Vendas BR, quando importada, prevalece sobre a API para as mesmas vendas. A taxa de parcelamento coberta pelo comprador e os juros de empréstimo ficam fora. Meses fechados não mudam. Se a publicidade também for digitada à mão no mês, ela será contada duas vezes.
- **Tarifas do Vendas BR** são atualizadas ao importar as vendas e entram no mês da data da venda. Ao abrir o app, a planilha guardada em **Importação** recupera os dados financeiros de meses abertos se o mesmo arquivo já foi confirmado. Caso ela esteja ausente ou ainda não tenha sido confirmada, importe a Vendas BR em **Importação**, mesmo que o arquivo já tenha sido usado.
- O **repasse líquido estimado** usa o Total (BRL) por operação, incluindo pacotes. Diferenças sem classificação aparecem no Financeiro. Para conciliar com o Mercado Livre, use a mesma data de corte e confira o extrato para cobranças à parte, como Ads e armazenamento. O resultado da loja depende também dos custos e despesas registrados.
- **Caixa** usa exclusivamente datas efetivas informadas. Registre repasses líquidos como recebimentos e deixe sem data de pagamento as taxas já retidas nesses repasses. Uma compra de 100 unidades entra no caixa pelo valor efetivamente pago. Se vender 20, somente o custo dessas 20 entra no resultado.
- **Cancelamentos e devoluções** exigem conciliação com o extrato. Registre o valor efetivo e a competência do reembolso, usando a referência do item quando indicada. A devolução física pode ocorrer em outra data. O encaminhamento ao Full por si só não confirma a condição da peça.
- **Fechamento e histórico** guarda versões do balanço, lançamentos e pendências, inclusive de meses parciais. Uma alteração que modifique o balanço ou os lançamentos sinaliza revisão. Reabra com uma justificativa e feche novamente para registrar a nova versão.
