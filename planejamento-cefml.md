# Planejamento Consolidado — CEFML (Controle de Estoque e Finanças Mercado Livre)

> **Status:** Plano final aprovado pelo usuário após revisão do Conselho (Astra 6.3, Sol, Neon e Carbon).

## 1. Objetivo e Visão Geral

Expandir o aplicativo local **CEML** para **CEFML — Controle de Estoque e Finanças Mercado Livre**, mantendo o fluxo enxuto de estoque para calças e estruturando dois novos pilares completos: **Financeiro da Loja (PJ)** e **Finanças Pessoais (PF)**, além do **Painel Resumo (`/resumo`)** e do botão **`?`** com mini tutorial em todas as abas.

## 2. Decisões Fechadas

1. **Identidade e compatibilidade:**
   - Marca visual atualizada para **CEFML** em títulos, cabeçalho, menu lateral, telas de atualização/encerramento e metadados do executável.
   - Mantidos intactos o diretório de dados (`ControleEstoqueML/inventory.db`), pasta de backups (`backups/` / `Backups-CEML`), executável `ControleEstoqueML.exe` e repositório de atualizações (`GustavoGeminiano/CEML`).
2. **Escopo Estoque × Financeiro:**
   - **Estoque** continua controlando exclusivamente as **calças** (`controla_estoque = 1`, `fora_de_escopo = 0`).
   - **Financeiro da Loja (PJ)** cobre a **loja inteira** (calças, kits, biquínis, regatas e demais anúncios presentes na planilha `Vendas BR`), sem gerar movimentação física de estoque para itens fora do escopo de calças.
3. **Custo Casa × Full (2 camadas com vigência):**
   - **Fornecedor + R$ 2,00** (frete fornecedor→casa + embalagem) = **Custo Casa**;
   - **Custo Casa + R$ 1,00** (frete casa→Full) = **Custo Full**.
   - Botão dedicado no Financeiro permite alterar os valores adicionais com **data de vigência**, preservando meses anteriores intactos.
   - Devoluções vendáveis de vendas Full que retornam para **Casa** estornam apenas o **Custo Casa** (não devolvem o adicional Full); devoluções que permanecem aptas no **Full** estornam o **Custo Full**.
4. **Fornecedor (`LOOK`) e Publicidade (`Publicidade (ML Ads)`):**
   - Pagamentos ao fornecedor `LOOK` são registrados como **Compra de estoque** (entram no **Fluxo de Caixa**, nunca duplicam no **Lucro/DRE**).
   - `PUBLICI` e `Ads Direto` das planilhas anteriores são unificados em **`Publicidade (ML Ads)`**, com cálculo direto de **Sobra Pós-Ads**, `% de Ads sobre o faturamento` e acompanhamento mensal.
5. **Entrada de dados 100% por planilhas (sem dependência de API):**
   - `Vendas BR` lê débitos de tarifas, estornos/bonificações positivas de frete (viram créditos), pacotes multi-itens (via linha-mãe sem duplicar com filhas) e reembolsos, cobrindo a loja inteira.
6. **Checklist mensal de contas fixas e variáveis:**
   - Despesas fixas (Aluguel, Contabilidade, INSS, etc.) são materializadas automaticamente todo mês.
   - Contas variáveis esperadas (`DAS`, `Luz`, `Publicidade (ML Ads)`, `Fatura PJ`, etc.) aparecem no checklist mensal aguardando apenas a digitação do valor real do mês e data de pagamento.
7. **Saldos de contas, cofrinhos e Patrimônio:**
   - Quadro mensal para anotar os saldos das contas e cofrinhos, somados ao valor automático do estoque de calças (`Casa × Custo Casa + (Full + Trânsito) × Custo Full`) e ao campo opcional para outros produtos em estoque, com variação em relação ao mês anterior.
8. **Finanças Pessoais (`/pessoal`) isoladas:**
   - Tabela própria no SQLite (`pf_entries`), fisicamente separada dos lançamentos e fechamentos da loja, para lançamentos rápidos por categoria (*Pet Shop*, *Shopee*, *Mercado*, etc.), sem controle de transferências PJ↔PF.
9. **Ponto de partida:**
   - A partir de agora (`finance_start_month`), sem migração retroativa de meses antigos da planilha ODS.
10. **Mini tutorial em todas as abas (`?`):**
    - Botão circular **`?`** fixo no topo de todas as telas abrindo guia curto offline (*O que faz*, *Como usar*, *Exemplo prático*).

## 3. Fases de Implementação

- **Fase 1:** Migração `v10`, rebranding CEFML, versão `1.1.0` e botão global `?`.
- **Fase 2:** Motor financeiro PJ (`xlsx_reports.py`, `imports.py`, `services.py`, `finance.py`, `finance_balance.py`).
- **Fase 3:** Interface completa de `/financeiro` (cascata DRE + Pós-Ads, checklist, custos Casa/Full com botão de vigência, custos externos, lançamentos e patrimônio).
- **Fase 4:** Módulo e interface `/pessoal` + Painel Resumo `/resumo` (`/`).
- **Fase 5:** Suíte completa de testes automatizados (`pytest`) e validação com servidor local.
