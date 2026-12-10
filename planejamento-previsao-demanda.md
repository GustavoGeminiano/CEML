# Planejamento Consensual: Previsão de Demanda e Reposição (Fase 6)

> **Status:** Plano único consolidado pelo Conselho (Astra, Sol, Neon e Carbon) e alinhado com os prazos e regras reais da loja.

## 1. Objetivo e Decisões de Negócio Confirmadas

Adicionar ao aplicativo local (`inventory.db` + interface FastAPI/HTMX + `.exe` Windows) um módulo simples de **planejamento de reposição** em **`☰ Menu → Planejar Reposição`**, respondendo com clareza:
1. **O que enviar de Casa para o Full hoje** (priorizando abastecer o Full);
2. **O que comprar com o fornecedor para repor o estoque** (olhando a loja inteira para nunca comprar dobrado nem faltar peças para o Full).

### Parâmetros Reais da Operação (configuráveis na tela)
- **Prazo total até ficar comprável no Full ($L_{\text{Full}}$):** **10 a 14 dias** (5 a 7 dias entre pedir coleta e o Mercado Livre buscar em Casa + 5 a 7 dias após a coleta para entrar como apta à venda no Full). Padrão inicial sugerido: **12 dias** (ou 14 dias para margem mais segura).
- **Prazo do fornecedor até chegar em Casa ($L_{\text{forn}}$):** **5 dias**.
- **Horizonte de cobertura:** escolhido pela vendedora a partir de hoje (**1, 2, 3 ou 4 semanas**; padrão **2 semanas = 14 dias**) e nível de proteção (**Normal** ou **Mais seguro**).
- **Prioridade quando faltar peça em Casa:** **Mandar para o Full** (reserva mínima obrigatória em Casa = `0` por padrão, ajustável se necessário).
- **Compras a caminho:** cadastro simples de pedidos já feitos ao fornecedor (com data prevista de chegada) para abater da lista de compra e dar entrada em Casa quando chegarem.
- **Demanda líquida:** exclui pedidos cancelados antes do envio e **desconta devoluções que voltaram boas para venda** (`VENDA_OK`), mantendo peças devolvidas com avaria como consumo real.
- **Histórico disponível:** 1 a 2 anos de planilhas `Vendas BR` do Mercado Livre (importadas com `historico_pre_corte = 1` sem alterar o saldo físico atual).

---

## 2. Consenso Técnico e Correções sobre o Rascunho Inicial

1. **Fonte real de demanda (não usar `movimentacoes`):**
   - No banco atual (`inventory.db`), `movimentacoes` registra só o físico de Casa.
   - A fonte canônica dos dois canais (`CASA` e `FULL`) é **`pedidos` + `itens_pedido` + `itens_pedido_componentes`**, que já expande os **2 kits** (2 calças; 1 calça + 1 faixa) em calças físicas e já aceita vendas antigas pré-abertura (`historico_pre_corte = 1`) pela data da venda (`pedidos.data_venda` em `America/Sao_Paulo`).
2. **Sem Power BI e sem bibliotecas pesadas no `.exe`:**
   - Nada de `pandas`, `scipy` ou `scikit-learn` no executável Windows (evita inchar `ControleEstoqueML.exe` em +150–250 MB e evita falhas de DLL).
   - Todo o motor estatístico roda em **Python 3.12 puro** (`sqlite3`, `math`, `statistics`, `random`) em menos de 100 ms sob demanda, direto na interface do app.
3. **Três estados de disponibilidade diária (ruptura censurada honesta):**
   - `DISPONIVEL`: dia com saldo positivo confirmado;
   - `RUPTURA_CONFIRMADA`: dia com saldo zero confirmado (pós-`abertura_em` em Casa ou lote Full);
   - `DESCONHECIDO`: histórico antigo pré-`abertura_em` ou dias sem posição Full recente.
   - A taxa de venda é calculada exclusivamente sobre os dias disponíveis (nunca dividindo por zeros em dias de ruptura ou sem dado).
   - Nova tabela **`historico_saldos_diarios`** gravada automaticamente a cada abertura, importação ou sincronização da API ML para registrar rupturas futuras com 100% de precisão.
4. **Fórmulas sem dupla contagem (Casa, Full e Trânsito):**
   - **Trânsito Full reconciliado:** nunca somar `remessas` em aberto do app em cima de `entrada_pendente + em_transferencia` do relatório oficial do Full (`E_transito_full = max(remessas_pendentes, full_entrada_pendente) + full_em_transferencia`, com alerta quando houver divergência).
   - **Nota sobre o prazo do Full ($L_{\text{Full}} \approx 12\text{ dias}$) vs. "2 semanas a partir de hoje" ($14\text{ dias}$):**
     - Como uma remessa criada hoje demora ~10–14 dias para ficar comprável no Full, os primeiros ~12 dias dependem do que **já está apto no Full + o que já está a caminho**. Se o saldo do Full acabar antes de a nova remessa chegar, a tela mostra o alerta **"Risco de faltar no Full antes da chegada"**.
     - Para evitar que o prazo de chegada empate com o horizonte de 14 dias e faça sugerir envio zero, o alvo de envio ao Full considera `max(H, L_Full + ciclo_reposicao_full)` (ex.: cobrir até a próxima janela de envio pós-chegada, configurável na tela), descontando o estoque projetado na chegada (*lost-sales*, sem acumular vendas perdidas enquanto estiver zerado).
   - **Envio ao Full hoje:** travado pelo estoque livre em Casa:
     $$\text{Enviar\_Hoje} = \min\left(N_{\text{rep, Full}},\; \max(0,\; E_{\text{disp, Casa}} - E_{\text{reserva\_min, Casa}})\right)$$
   - **Compra para Casa (visão de rede / Echelon):** avalia o estoque total da loja (`Casa disponível + Compras a caminho + Trânsito Full reconciliado + Full aptas`) contra a demanda total (`Casa + Full`) no horizonte `max(H, L_forn + ciclo_compra)`, evitando comprar dobrado quando peças vão de Casa para o Full.
5. **Previsão ancorada na peça física + validação *Walk-Forward*:**
   - Prever primeiro a **demanda líquida total** da peça física (`CASA + FULL`) e repartir entre os canais pelo *share* nos dias em que ambos os canais tinham estoque (evitando confundir falta no Full com aumento permanente em Casa).
   - **Camada 1 (V1):** Média ponderada por recência em dias disponíveis com *shrinkage* hierárquico por `(modelo, cor)` × curva de tamanho (`P/M/G/GG`), ajuste por dia da semana e faixa do mês, usando **quantil discreto via *block bootstrap* (blocos de 7 dias)** em Python puro para os modos **Normal** ($P_{80}$) e **Mais seguro** ($P_{90}$/$P_{95}$) — aposentando a fórmula gaussiana $Z\sigma\sqrt{H+L}$.
   - **Camada 2 (com histórico de 1–2 anos importado):** Modelo *challenger* (regressão de contagem/Poisson regularizada em Python puro com sazonalidade mensal/anual e calendário), avaliado em **validação temporal *Walk-Forward*** no horizonte agregado (7, 14, 21 dias) por *WMAPE*, Viés (*Bias*) e cobertura real do quantil. Só substitui a Camada 1 se vencer no *backtest*. **Clima/temperatura** fica de fora na V1.

---

## 3. Fases de Implementação (Fase 6)

| Etapa | Entrega | Critério de aceite |
| --- | --- | --- |
| **6A. Fundação de Dados, Compras a Caminho e Motor V1** *(Implementada)* | Migração `SCHEMA_V5` (`config_reposicao`, `compras_fornecedor`, `historico_saldos_diarios`), importação segura de histórico antigo pré-corte, extrator de demanda líquida (descontando devoluções `VENDA_OK`), motor Hierárquico + *Block Bootstrap* e cálculo Full + Compra Echelon. | Série diária reconcilia kits, pré-corte, cancelados e devoluções boas; `Enviar_Hoje` nunca ultrapassa o disponível em Casa; compras a caminho abatem a sugestão de compra; zero dependências científicas externas (`pandas`/`sklearn`). |
| **6B. Tela `"Planejar Reposição"` no App** *(Implementada)* | Nova tela em `☰ Menu → Planejar Reposição` (`/reposicao` e parcial HTMX `/reposicao/painel`), seletores `1 \| 2 \| 3 \| 4 semanas` e `Normal \| Mais seguro` com fallback GET, alertas condicionais, duas listas responsivas (**Enviar ao Full** com atalho pré-preenchido para `/remessas#nova-remessa` e **Comprar para Casa** com exportação `/reposicao/exportar.xlsx`), painel **Compras a caminho** (`/reposicao/compras`, `/chegou`, `/cancelar`) e ajustes em `<details>` (`/reposicao/config`). | Interface limpa em português simples sem jargões; atualizar uma contagem matinal, uma remessa, uma compra a caminho ou parâmetros recalcula as sugestões instantaneamente. |
| **6C. Validação *Walk-Forward* e Modelo Sazonal (1–2 anos)** | Backtest temporal rolante em Python puro sobre as planilhas históricas de 1–2 anos da loja, comparando Baseline V1 vs. Modelo Regularizado com sazonalidade mensal/anual e calendário. | Relatório reproduzível de *WMAPE*, Viés e cobertura dos quantis por canal e grupo de giro; modelo *challenger* só entra em produção se superar o baseline; build `.exe` Windows continua verde no CI. |

### Executar o diagnóstico da Fase 6C

O comando lê a base local em modo somente leitura e imprime um relatório JSON. Escolha um intervalo com cobertura de vendas conferida. A disponibilidade vem dos mesmos registros usados pelo planejamento de reposição.

```sh
ml-inventory validar-previsao --db estoque.db --inicio 2024-01-01 --fim 2025-12-31 --janelas 8
```

- Cada janela treina até uma data de corte e avalia os 7, 14 e 21 dias seguintes. As métricas dos dois modelos usam os mesmos produtos e janelas em cada canal e faixa de giro.
- O relatório indica as datas de corte, as janelas avaliadas e os descartes por amostra insuficiente, lacunas ou disponibilidade não confirmada. WMAPE e viés são proporções sobre o total observado. Viés positivo indica previsão acima do observado. A cobertura P80/P90 é a proporção de janelas em que as unidades observadas ficaram abaixo ou no quantil previsto.
- As vendas antigas entram na série sem alterar estoque. Disponibilidade desconhecida antes da abertura ou em dias sem dados do Full continua desconhecida. Um arquivo antigo de vendas, sozinho, pode deixar pouco histórico com disponibilidade suficiente para comparar os modelos.
- `availability_coverage` informa os dias por produto e canal em cada estado de disponibilidade e as unidades registradas nos dias censurados. Se faltarem janelas com disponibilidade confirmada, o relatório retorna uma lista de métricas vazia e os motivos dos descartes.
- Com apenas um ciclo anual, o modelo de Poisson do diagnóstico usa o dia da semana. Os efeitos mensais e anuais só entram nas janelas que atendem à regra de cobertura em `annual_seasonality`. O campo `calendar` identifica o conjunto de janelas usado em cada comparação.
- Se a prévia informar que o Mercado Livre deixou de exibir dados, gere outra exportação e confira a cobertura antes de interpretar as métricas. Nas alterações de pedido, as linhas da troca vão para conferência manual quando a planilha não permite reconciliar envio e devolução. A receita registrada apenas na linha de agrupamento fica sem rateio entre os itens.
- O diagnóstico usa a demanda líquida reconstruída na base atual. Devoluções e correções registradas depois de uma data de corte podem revisar vendas antigas. O relatório mede a comparação retrospectiva e deve ser lido com essa limitação quando não houver registros históricos das versões conhecidas na época.
- A tela de reposição segue usando o motor 6A. A troca de modelo depende de avaliação com o histórico da loja, cobertura suficiente por canal e revisão dos resultados.
