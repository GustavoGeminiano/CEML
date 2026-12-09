# Planejamento Consensual do Controle de Estoque (Mercado Livre + Full)

> **Status:** Plano único consolidado pelo Conselho (Astra, Sol, Neon e Carbon) e alinhado com os requisitos operacionais.

## 1. Objetivo e escopo

Construir um aplicativo local em **executável Windows (`.exe`)** — com desenvolvimento e testes do núcleo também rodando no **Linux** — para acompanhar as calças de academia que a loja mantém em casa, envia ao Mercado Livre Fulfillment (Full) e vende pelos dois canais de expedição.

A tela principal deve responder de forma imediata:
- Quantas peças estão **físicas**, **reservadas** (vendidas e aguardando envio), **indisponíveis** (avariadas) e **disponíveis** em casa;
- Quantas estão **em trânsito** para o Full e qual a **última posição oficial no Full**;
- **O que explica a diferença entre duas contagens** (ex.: *"10 no início − 2 vendas em casa − 2 enviadas ao Full = 6 em casa"*).

### Escopo da V1 (Piloto Enxuto)
- **Catálogo inicial:** Calças ativas da aba `ESTOQUE` de `controle-NOVEMB26 .ods`, incluindo suporte aos **2 kits vendidos na loja**:
  1. Kit com **2 calças** (baixa de 2 unidades físicas por venda);
  2. Kit com **1 calça + 1 faixa fitness** (baixa de 1 calça por venda; a faixa pode ficar fora do escopo de controle ou ser tratada como item acessório sem travar o estoque de calças).
- **Canais de venda:** Apenas Mercado Livre (Casa e Full). Não há vendas fora do Mercado Livre na V1, mantendo a interface enxuta sem tela de venda avulsa.
- **Rotina diária ("Jeito 1" — uso ativo de reservas):** A vendedora importa o relatório `Vendas BR` **antes de embalar os pacotes** para saber o que está reservado/separado; a baixa física definitiva ocorre quando uma importação seguinte confirma o despacho (ou via confirmação manual na tela, quando necessário).
- **Automação e expansão futura:** A V1 opera com importação manual de **2 planilhas principais** (`Vendas BR` e `Estoque Geral do Full`). Conciliação mensal (`tabela 3.xlsx`), triagens (`tabela 4.xlsx`), planejamento de envios (`tabela 5.xlsx`), API oficial do Mercado Livre e EchoFlow ficam para a fase pós-piloto.

---

## 2. Fontes de dados

| Arquivo | Fase | Uso no projeto |
| --- | --- | --- |
| `controle-NOVEMB26 .ods` (aba `ESTOQUE`) | V1 (Bootstrap único) | Catálogo de partida via script único de migração (`python-calamine`). O saldo real de abertura virá de uma contagem física atualizada. |
| Relatório `Vendas BR` (`.xlsx`) | V1 (Diário) | Pedidos, itens, pacotes, quantidades, canal logístico, status e devoluções. Suporta datas sobrepostas sem duplicar baixas. |
| Relatório geral de estoque do Full (`.xlsx`) | V1 (Diário/Periódico) | Posição oficial datada por `Código ML` (aptas, indisponíveis e a caminho). |
| `tabela 3.xlsx` (Consolidado de movimentações) | Pós-piloto (Fase 5) | Conferência mensal por `Código ML` (vendas, devoluções, avarias e ajustes). |
| `tabela 4.xlsx` (`Triages`) | Pós-piloto (Fase 5) | Evidência de devolução no Full por pedido e resultado da revisão. |
| `tabela 5.xlsx` (Planejamento de envios) | Pós-piloto (Fase 5) | Referência para painel futuro de sugestão de reposição. |
| `tabela 1.xlsx` e `tabela 6.xlsx` | Futuro | Referências para análises futuras de custos e reembolsos. |

---

## 3. Identificação das peças, múltiplos anúncios e kits

- **Produto interno físico:** Cada variação física única (modelo, cor e tamanho) tem um cadastro interno compartilhado. Se duas peças físicas diferentes tiverem o mesmo rótulo de cor e tamanho, são cadastradas como produtos separados.
- **Vínculos externos (`vinculos_externos`):** Um produto físico pode estar ligado a vários anúncios, variações e `Códigos ML`. O vínculo guarda:
  - `tipo_identificador`: suportando `(anuncio_id, variacao_normalizada)` e `sku_loja` (para os `.xlsx` atuais), `codigo_ml` (para o Full) e `variation_id` (preparado para a API oficial futura);
  - `fator_quantidade` (padrão `1`; `2` para o kit de 2 calças, ou composição de kit);
  - `fora_de_escopo` (para ignorar itens que não são calças, como a faixa fitness ou outros produtos da loja).
- **Preservação e reaplicação:** Os campos brutos originais (anúncio, variação, SKU, Código ML — sem dados pessoais de compradores) ficam salvos nos itens importados e nas pendências, permitindo vincular um anúncio novo em 1 clique e **reaplicar pendências sem reenviar o arquivo**.
- **Deduplicação no Full:** A posição oficial do Full é sempre agregada por `codigo_ml` único (nunca por anúncio), evitando somar em dobro quando dois anúncios compartilham o mesmo `Código ML`.

---

## 4. Regras de estoque

### Estoque em casa (Físico, Reservado, Indisponível e Disponível)
- **Separação estrita de cálculo:**
  - A tabela `movimentacoes` registra **apenas alterações do físico em casa** (`ABERTURA`, `ENTRADA_COMPRA`, `VENDA_LOJA_DESPACHO`, `REMESSA_FULL_SAIDA`, `REMESSA_FULL_RETORNO`, `DEVOLUCAO_CASA_OK`, `DEVOLUCAO_AVARIADA`, `RETIRADA_FULL_CASA`, `AJUSTE_CONTAGEM`, `ESTORNO`).
  - A quantidade **reservada** é derivada diretamente dos `itens_pedido` ativos da loja (`canal = CASA` e `estado_estoque = RESERVADO`), eliminando reservas fantasmas e permitindo listar exatamente quais pedidos estão reservando cada calça.
  - Fórmula oficial: **`disponível em casa = físico em casa − indisponível em casa − reservado`**.
- **Regra formal de Data de Corte na Abertura (`abertura_em`):**
  - Ao iniciar a base real, salva-se o timestamp exato da contagem física (`abertura_em`).
  - Pedidos importados **anteriores ao corte já despachados** entram apenas no histórico (`sem efeito no saldo`), pois a contagem física já os descontou.
  - Pedidos **anteriores ao corte ainda não despachados** na hora da contagem abrem como `RESERVADO` e baixam o físico uma única vez quando saírem.
- **Máquina de estados monotônica e saltos diretos:**
  - Estados canônicos do item: `RESERVADO -> DESPACHADO -> ENTREGUE -> DEVOLUCAO_ABERTA -> DEVOLVIDO_FINAL` (além de `CANCELADO`).
  - Como a importação é manual em lote, o motor aceita **salto direto** (`NOVO -> DESPACHADO` em uma única operação transacional).
  - Se um pedido aparecer pela 1ª vez já como `Cancelado` ou `Devolvido`, o importador verifica evidência de envio prévio: pré-envio tem efeito zero; pós-envio aguarda confirmação física da vendedora; casos ambíguos vão para `pendencias`.
  - **Confirmação manual vinculada:** Se um relatório for inconclusivo quanto ao despacho, a vendedora pode confirmar o despacho manualmente na pendência; importações futuras reconhecem essa confirmação pela identidade do item sem duplicar a baixa.
- **Cancelamento, devolução e avaria:**
  - Cancelamento antes do despacho libera a reserva.
  - Após o despacho, a peça só volta ao físico disponível após confirmação física de recebimento em boas condições. Devolução avariada aumenta o `indisponível em casa` sem liberar para venda.
- **Contagem física e estorno:**
  - Na tela de ajuste, a vendedora informa **quantas peças contou na prateleira** (não o delta `+`/`-`); o app calcula a diferença e exige motivo.
  - Lançamentos errados são corrigidos por **Estorno** (lançamento compensatório vinculado), mantendo trilha de auditoria.
  - Se uma saída ocorrer antes do lançamento de uma entrada de compra, o sistema **alerta com destaque** (sem travar o trabalho), registrando divergência para conferência.

### Remessas ao Full
1. Na saída física de casa para o Full, reduz-se o estoque em casa e abre-se a quantidade **em trânsito** vinculada à remessa (em transação única).
2. Recebimentos são registrados por item da remessa (inclusive parciais, limitados ao saldo restante em trânsito).
3. Se uma remessa de 10 tiver 9 recebidas, 1 unidade permanece pendente até confirmação de recebimento complementar, retorno à loja ou perda registrada com motivo.
4. **Regra de segurança:** Uma diferença entre relatórios do Full, sozinha, não dá baixa automática em remessa; porém, se um relatório do Full acusar `a_caminho == 0` para um `Código ML` com remessa aberta no app, a tela sugere um atalho para a vendedora confirmar o recebimento.

### Posição oficial do Full
- Cada importação do `Estoque Geral do Full` é salva como um **lote datado com abrangência** (`completo` vs. `parcial`).
- A tela exibe a última posição válida por `codigo_ml` com data/hora de referência. Ausência de um código no relatório só é tratada como zero quando o lote for completo.
- Vendas e devoluções do Full ficam no histórico apenas para consulta e conciliação — **nunca** são subtraídas de um saldo oficial que já as reflete.
- A interface **nunca soma** `Trânsito (App)` com `Saldo Full` em um único número enganoso; exibe lado a lado `Disponível em Casa`, `Em Trânsito (Remessas)` e `Disponível no Full (Data/Hora)`.

---

## 5. Arquitetura e modelo de dados

- **Stack:** Python + FastAPI + Jinja2 + **HTMX servido localmente** (um único `.js` estático, sem Node/npm/build) + SQLite, ouvindo apenas em `127.0.0.1` (porta fixa `8765`).
- **Leitura de planilhas:** `python-calamine` (lê `.ods` e `.xlsx` com wheels nativas para Windows/Linux e evita bugs de células repetidas do `odfpy`) + `openpyxl` (para exportação de relatórios).
- **Configuração obrigatória do SQLite:**
  - `PRAGMA journal_mode = WAL;`
  - `PRAGMA foreign_keys = ON;`
  - `PRAGMA busy_timeout = 5000;`
  - Migrações de schema versionadas via `PRAGMA user_version`, executadas automaticamente **após** backup prévio.
- **Empacotamento Windows (`.exe`):**
  - Gerado com PyInstaller (`--noconsole` / sem janela preta de terminal), com verificação de **instância única** (se a vendedora clicar no atalho duas vezes, apenas abre/foca a aba no navegador) e dados persistidos em pasta gravável da usuária (`%LOCALAPPDATA%` ou pasta configurada).
- **Principais tabelas:** `produtos`, `vinculos_externos`, `kits_componentes`, `pedidos`, `itens_pedido`, `remessas`, `itens_remessa`, `recebimentos`, `movimentacoes`, `posicoes_full` (lotes + saldos por `codigo_ml`), `importacoes`, `pendencias` e `configuracoes` (incluindo `abertura_em` e pasta de backup).

---

## 6. Fluxo de importação

1. **Upload único com auto-detecção:** A vendedora seleciona o `.xlsx` e o sistema detecta automaticamente se é `Vendas BR` ou `Estoque Geral do Full`, validando cabeçalhos antes de gravar.
2. **Normalização e privacidade:**
   - Datas em português e timestamps normalizados para `America/Sao_Paulo` (ISO-8601).
   - Em pacotes/carrinhos no `Vendas BR`, a linha-mãe fornece a logística (Casa vs. Full) para as linhas-filhas e não gera item duplicado.
   - Campos de comprador (CPF, nome, endereço) são **descartados** antes de gravar no banco.
3. **Pré-visualização objetiva:** Mostra período detectado, contagens (novos, atualizados, já importados, fora do escopo e pendentes) e botão **"Confirmar importação"**.
4. **Idempotência e proteção temporal:** Hash do arquivo detecta reenvio idêntico. Em períodos sobrepostos, a identidade do item + ordem monotônica de estados + data efetiva do evento impedem baixas duplicadas ou regressão de status por arquivos antigos.

---

## 7. Interface de uso diário (limpa, responsiva e focada na rotina da manhã)

Interface responsiva com menu recolhível **`☰ Menu`** (separado em *Dia a dia* e *Conta e opções*) e apenas duas ações principais na tela inicial (`Conferir estoque` e `Registrar envio ao Full`), além do atalho de sincronização com a conta do Mercado Livre:
- **Estoque:** Busca instantânea (HTMX) por modelo, cor ou tamanho, em 6 colunas limpas (e cartões empilhados em telas pequenas): `Peça`, `Em Casa (Disponível)` (com sub-resumo de `Físico`, `Reservado` clicável e `Avariado`), `No Full`, `Indo pro Full`, **`Devoluções em Trânsito`** (clicável para confirmar **"Já chegou"** como **"Chegou certo"** ou **"Chegou com avaria"**) e `Detalhes` ("Explicação desde a última contagem").
- **Conferência rápida da manhã (`/contagem`):** Formulário em lote para digitar apenas o que mudou no estoque físico de casa em uma única passada.
- **Conta do Mercado Livre (`/integracoes/mercadolivre`):** Conexão OAuth2 + PKCE uma única vez com busca automática em segundo plano (vendas + estoque oficial do Full) e botão **Sincronizar agora**, mantendo credenciais isoladas em `ml_integration.json` fora do SQLite e dos backups.
- **Importar planilhas / Pendências / Remessas / Lançamentos / Estorno / Backup:** Acessíveis pelo menu `☰`, mantendo suporte completo a upload manual de `.xlsx` quando necessário.

---

## 8. Ordem de implementação e critérios de aceite

| Fase | Entrega | Critério de aceite |
| --- | --- | --- |
| **1. Fundação, Catálogo e Bootstrap** | Schema SQLite (WAL, FKs, `abertura_em`, kits), núcleo de cálculo e script único de migração do `.ods`. | Anúncios confirmados de `PRETO M` e kits convergem para o mesmo produto físico; subtotais e fora de escopo do `.ods` tratados sem erros. |
| **2. Motor de Vendas e Posição Full** | Auto-detecção e leitura de `Vendas BR` (pacotes, saltos, corte, reservas) e `Estoque Geral Full` (por `codigo_ml`), fila de pendências. | Vendas locais reservam e baixam no despacho; vendas Full não reduzem casa; reimportações sobrepostas ou antigas não duplicam nem regridem status. |
| **3. Remessas, UI Diária e Executável Windows** | Remessas/recebimentos parciais, devoluções/avarias, contagem pelo valor contado, estorno, HTMX, backup rotacionado e `.exe` Windows. | Cenário 10→6 (2 vendidas, 2 enviadas ao Full) e 10→9 no Full validados; `.exe` abre no Windows sem terminal, reabre mesma instância no 2º clique e exporta `.xlsx`. |
| **4. Piloto Real no Windows** | Contagem física real de abertura (`abertura_em`), configuração da pasta OneDrive/Google Drive para backup e operação assistida. | Restauração de backup validada em base separada com saldos idênticos; vendedora executa importação, conferência de reservas e remessa sozinha. |
| **5A. Devoluções em Trânsito ("Já chegou")** | Coluna `Devoluções em Trânsito`, painel HTMX/detalhe com botão **"Já chegou"** (`Chegou certo` vs `Chegou com avaria`), recebimento parcial/misto e estorno por recebimento (Schema v4). | Devoluções em aberto aparecem em trânsito; **Chegou certo** reduz o trânsito e soma no **Disponível em Casa**; **Chegou com avaria** reduz o trânsito, marca em **Avariado** e não soma no **Disponível**. |
| **5B. UI Limpa/Responsiva e API Oficial do ML** | Menu lateral `☰`, tabela responsiva em 6 colunas, conferência rápida da manhã em lote e conector oficial Mercado Livre (OAuth2 + PKCE, busca automática de pedidos/Full e credenciais isoladas em `ml_integration.json`). | Tela enxuta sem poluição visual; contagem matinal atualiza só peças alteradas; API oficial alimenta o mesmo fluxo validado da Fase 2/3, exibindo horário da última sincronização ou falha. |
| **6. Previsão de Demanda e Reposição ($N$ semanas)** | Planejamento detalhado em [`planejamento-previsao-demanda.md`](./planejamento-previsao-demanda.md): séries diárias líquidas, snapshot de ruptura, compras a caminho, envio ao Full e compra Echelon em Python puro + validação *Walk-Forward*. | Sugestões claras de "Enviar ao Full hoje" e "Comprar para Casa" na tela `Planejar Reposição`, sem dupla contagem de trânsito e com zero dependências pesadas no `.exe`. |

### Suíte de testes automatizados obrigatórios (`pytest` em Linux e Windows antes do Piloto)
1. **Explicação 10 → 6:** Abertura com 10, reserva de 2 em anúncios diferentes do mesmo `PRETO M`, despacho das 2 e envio de 2 ao Full = 6 em casa, 2 vendidas, 2 em trânsito; confirmação de recebimento zera trânsito.
2. **Kits:** Venda de kit de 2 calças reduz 2 unidades; venda de kit 1 calça + 1 faixa reduz 1 calça sem erro.
3. **Corte de abertura (`abertura_em`):** Importação mista com pedido despachado antes do corte (só histórico) e pedido aberto no corte (reserva + baixa única no despacho).
4. **Salto direto e confirmação manual:** Pedido chegando pela 1ª vez já despachado; despacho confirmado manualmente e depois reconfirmado por `.xlsx` sem duplicar baixa.
5. **Pacote (carrinho):** Pedido com 2 itens onde só a linha-mãe traz a logística Full/Casa.
6. **Cancelamento e devolução avariada:** Cancelamento pré-despacho libera reserva; devolução avariada aumenta `físico` e `indisponível` mantendo `disponível` inalterado.
7. **Proteção temporal, lotes Full e atomicidade:** Relatório antigo não reverte status; relatório Full parcial não zera códigos ausentes; falha no meio da importação faz rollback completo; backup restaurado preserva todos os saldos.
