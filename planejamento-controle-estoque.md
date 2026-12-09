# Planejamento do controle de estoque de calças

## 1. Objetivo e escopo

Construir um aplicativo local para acompanhar as calças físicas que a loja mantém em casa, envia ao Mercado Livre Full e vende pelos dois canais de expedição. A tela deve responder quantas peças estão disponíveis, onde estão as demais e quais movimentações explicam a diferença entre duas contagens.

A primeira versão cobre as calças que a vendedora acompanha na aba `ESTOQUE` de `controle-NOVEMB26 .ods`. A aba contém outros tipos de produto, então a migração terá uma seleção explícita das linhas de calças ativas. O aplicativo será usado em um computador Windows. O desenvolvimento e os testes do núcleo também deverão rodar no Linux.

O app começa com importação manual, registros feitos pela vendedora e backup local. A integração com o Mercado Livre será de leitura. Custos de armazenagem, precificação, atualização de anúncios, acesso por celular e Power BI ficam para uma eventual expansão.

## 2. Fontes de dados

| Arquivo | Uso no projeto |
| --- | --- |
| `controle-NOVEMB26 .ods`, aba `ESTOQUE` | Catálogo de partida e quantidades de exemplo. O estoque real de abertura virá de uma contagem atualizada. |
| Relatório `Vendas BR` | Pedidos, itens, quantidades, indicação logística, status e campos de devolução. A exportação pode cobrir datas sobrepostas. |
| Relatório geral de estoque do Full | Posição oficial por Código ML na data do relatório, incluindo unidades aptas, indisponíveis e a caminho conforme os campos publicados. |
| `tabela 3.xlsx`, Consolidado de movimentações | Conferência mensal por Código ML a partir dos saldos e totais de vendas, devoluções, avarias, ajustes e outros movimentos. |
| `tabela 4.xlsx`, `Triages` | Evidência de devolução no Full por pedido e resultado da revisão. Na amostra, a coluna `SKU` representa o Código ML, e há linhas idênticas que exigem conferência. |
| `tabela 5.xlsx`, Planejamento de envios | Referência para uma tela futura de reposição, com quantidade sugerida e unidades a caminho. |
| `tabela 1.xlsx` e `tabela 6.xlsx` | Referências para possíveis análises futuras de custos e reembolsos. |

O consolidado mensal mostra movimentos agrupados por produto. Para automatizar recebimentos por remessa, a fonte precisa identificar a remessa, o produto e a quantidade efetivamente recebida. Enquanto essa fonte estiver indisponível, o app oferece confirmação manual.

## 3. Identificação das peças

- Criar um produto interno para cada variação física que compartilha o mesmo estoque. Usar modelo, cor e tamanho como atributos. Se duas peças físicas diferentes tiverem o mesmo rótulo de cor e tamanho, cadastrar produtos separados.
- Vincular os identificadores externos ao produto interno. Um produto pode ter vários anúncios, variações, SKUs da loja e Códigos ML do Full. Preservar os códigos originais para rastrear divergências.
- Na aba de estoque, ler os blocos de produtos, reconhecer cabeçalhos e subtotais e sinalizar rótulos repetidos e quantidades em branco. Confirmar se repetições representam lotes do mesmo produto ou peças diferentes.
- Usar primeiro um vínculo confirmado para o anúncio e sua variação ou para o Código ML. Usar o SKU da loja quando o cadastro o identificar de forma inequívoca. Cor, tamanho e título geram sugestões para revisão. Um código desconhecido ou contraditório gera pendência.
- Permitir marcar anúncios e itens fora do escopo. Diferenciar essa decisão de um anúncio com vínculo em aberto. Depois de revisar um vínculo, permitir reaplicar o item pendente com registro da origem e sem duplicar a importação.

O primeiro teste vincula os anúncios de `PRETO M` que usam a mesma peça ao mesmo cadastro. Uma venda em qualquer desses anúncios consome o mesmo estoque em casa quando a origem for a loja. Os Códigos ML do Full continuam identificáveis individualmente para conferência e aparecem agrupados por produto na consulta.

## 4. Regras de estoque

### Estoque em casa

- **Contagem inicial e ajuste.** A abertura cria saldo com data e hora de referência. Uma contagem posterior gera um ajuste pela diferença, com motivo. Ela mantém o histórico de vendas e transferências.
- **Entrada de mercadoria.** A chegada de compra soma ao físico em casa na data da entrada.
- **Pedido da loja.** Um pedido elegível reserva as peças. O disponível para vender é o físico menos as reservas ativas. A confirmação de despacho reduz o físico e encerra a reserva na mesma operação. Mapear os estados efetivamente encontrados nas exportações. Status insuficiente ou contraditório gera pendência.
- **Cancelamento e devolução.** Antes do despacho, o cancelamento libera a reserva. Após o despacho, a peça volta ao disponível quando for recebida e considerada vendável. Uma devolução avariada fica indisponível e identificada no histórico.
- **Origem da expedição.** Uma venda Full entra no histórico de vendas do Full. Uma venda da loja segue o fluxo de reserva e despacho local. No relatório de vendas, a origem pode estar na linha principal de um pacote enquanto os itens estão nas linhas seguintes. Identificar a estrutura do pacote, usar as quantidades dos itens e pedir conferência se os campos não permitirem determinar a origem.

### Remessas ao Full

1. Registrar a remessa com data, referência do Mercado Livre quando disponível, produto, Código ML quando conhecido e quantidade.
2. Na saída física, reduzir o estoque em casa e abrir a quantidade em trânsito. Antes de efetivar a saída, conferir se há quantidade disponível além das reservas para pedidos.
3. Registrar recebimentos por item da remessa, inclusive parciais. O recebimento reduz o trânsito acompanhado no app. A posição oficial disponível no Full será atualizada pelo relatório e poderá ser conferida após a próxima importação.
4. Se uma remessa de 10 tiver 9 recebidas, manter 1 pendente. Encerrar a divergência com o desfecho confirmado, como complemento de recebimento, retorno à loja ou perda. Registrar a data, a quantidade e o motivo. Uma diferença entre relatórios, sozinha, não autoriza atribuir um recebimento a uma remessa.

### Posição oficial do Full

- Usar a última posição válida do relatório geral para exibir o saldo oficial do Full, com horário de referência. Importar uma posição mais antiga como histórico sem substituir a mais recente. Preservar as categorias do relatório, distinguindo saldo apto, indisponibilidade e quantidades a caminho.
- Registrar vendas e devoluções com vínculo às fontes para consulta e conciliação. Esses registros explicam a posição oficial e não são reaplicados sobre um saldo que já os inclui. Exibir divergências do consolidado como pendências. Os totais de fechamento são evidência para conciliação, não comprovantes de cada operação.
- Mostrar o trânsito registrado por remessa e as quantidades a caminho informadas pelo Mercado Livre com a fonte e data de cada número. Evitar somá-los entre si ou tratar uma remessa confirmada como imediatamente vendável.
- Exibir confirmação de devolução no Full conforme o resultado da triagem. Usar o relatório oficial para determinar o saldo disponível. Um reembolso financeiro, por si só, não confirma a entrada de uma peça no estoque.

## 5. Arquitetura e modelo de dados

A proposta é usar Python, SQLite e uma interface web local servida no próprio computador e aberta no navegador. A interface pode ser simples, com FastAPI e templates HTML. A leitura pode usar `openpyxl` para XLSX e `odfpy` para ODS. O núcleo das regras fica independente da interface e do formato de importação, para que a API e o EchoFlow possam ser adicionados depois. O servidor local deve ouvir apenas em `127.0.0.1` na primeira versão.

| Estrutura | Conteúdo e regras |
| --- | --- |
| `produtos` e `vinculos_externos` | Variações físicas e seus identificadores de origem. Vínculos confirmados têm restrição de unicidade no contexto da fonte. |
| `pedidos` e `itens_pedido` | Identificação, origem, status e quantidade por item. Guardar a relação com pacote quando houver. |
| `remessas`, `itens_remessa` e `recebimentos` | Quantidades enviadas, confirmações parciais, diferenças e decisões de encerramento. |
| `movimentacoes` | Entradas, reservas, despachos, transferências, devoluções e ajustes. Guardar produto, quantidade, data do evento, referência de origem e vínculo ao registro corrigido quando aplicável. |
| `posicoes_full` e `consolidados_full` | Posições oficiais datadas e totais por período. Manter os Códigos ML para rastrear a origem antes de agregar pelo produto interno. |
| `importacoes` e `pendencias` | Tipo, data e resultado da importação, referências às linhas relevantes e motivos para revisão. |

Calcular o estoque em casa a partir do histórico e das reservas vigentes. Calcular o trânsito acompanhado a partir das remessas. Consultar o estoque oficial do Full pela posição válida mais recente. Manter quantidades inteiras, chaves estrangeiras e transações que gravem conjuntamente as alterações de uma operação. Corrigir lançamentos por movimentos vinculados e auditáveis. Exibir saldo insuficiente ou divergência importada para conferência, sem zerar valores automaticamente.

## 6. Fluxo de importação

1. **Reconhecer o arquivo.** Validar abas e cabeçalhos característicos. Tratar cabeçalhos agrupados, espaços em branco, datas em português, células vazias e identificadores tratados como texto. Se o formato mudou, explicar qual campo falta antes de gravar.
2. **Pré-visualizar.** Mostrar o período, os totais de itens novos, já registrados, fora do escopo e pendentes. Informar a aba e a linha de origem dos erros. Exibir somente os campos necessários ao estoque e deixar CPF, endereço e demais dados de compradores fora da base.
3. **Identificar cada registro.** Usar o conteúdo do arquivo para reconhecer reenvio idêntico. Para períodos sobrepostos, usar a identidade de cada pedido e item, complementada por anúncio ou variação quando a fonte permitir distingui-los. Se dois itens legítimos não puderem ser distinguidos, preservar ambos para revisão. Aplicar a mesma lógica aos casos ambíguos da triagem de devoluções.
4. **Aplicar em transação.** Gravar as linhas válidas e a lista de pendências juntas. Para um pedido já conhecido, registrar uma nova transição legítima de status sem repetir reservas ou saídas. Usar a data de geração do relatório e as datas dos eventos para impedir que uma exportação antiga reverta um status mais recente. Reimportar após corrigir um vínculo deve afetar somente os itens ainda não processados.
5. **Conciliar.** Comparar a posição do Full com as movimentações conhecidas e o consolidado quando houver períodos comparáveis. Mostrar divergências com produto, período e fontes. A aprovação de um ajuste deve ter motivo e rastreabilidade.

## 7. Interface de uso diário

| Tela | O que a vendedora faz |
| --- | --- |
| Estoque | Busca por produto, cor ou tamanho. Consulta físico, reservado, disponível em casa, trânsito e posição oficial do Full com data da última atualização. |
| Lançamentos | Registra chegada de mercadoria, ajuste de contagem e retorno de devolução. |
| Remessas | Registra envio, confirma recebimento parcial ou total e confere diferenças abertas. |
| Importação e pendências | Seleciona arquivos, revisa vínculos sugeridos e corrige situações que o app não conseguiu classificar. |
| Histórico e backup | Consulta as movimentações de uma peça e identifica a última cópia de segurança disponível. |

## 8. Ordem de implementação e critérios de aceite

| Fase | Entrega | Critério de aceite |
| --- | --- | --- |
| 1. Catálogo e SQLite | Leitor do ODS, seleção das calças e cadastro de vínculos. | Anúncios confirmados de `PRETO M` convergem para o mesmo produto. Subtotais, linhas ambíguas e produtos fora do escopo são tratados explicitamente. |
| 2. Importação e vendas | Leitor de vendas, histórico, reservas, despachos e posição oficial do Full. | Uma venda local afeta casa. Uma venda Full aparece no histórico do canal correto. Importar arquivos iguais ou sobrepostos não repete baixas. |
| 3. Remessas e conciliação | Envio, recebimento parcial, devoluções e conferência com os relatórios do Full. | Enviar 10 e receber 9 deixa 1 pendência. Relatório posterior não duplica a entrada, e uma devolução só volta ao disponível conforme confirmação da origem responsável. |
| 4. Piloto no Windows | Instalação ou iniciador local, interface diária e rotina de backup. | A vendedora consegue operar com uma amostra de calças, consultar o histórico e restaurar uma cópia de teste. A base real começa com contagem e posições atualizadas. |
| 5. Automação | Coleta pela API ou pelo EchoFlow e registro de falhas de atualização. | Uma nova coleta produz o mesmo resultado da importação manual equivalente. Falhas deixam visíveis o último horário válido e a possibilidade de reimportar. |

### Cenários para validar antes do piloto

- Começar com 10 peças em casa. Reservar 2 vendidas por anúncios diferentes da mesma peça, deixando 8 disponíveis. Após o despacho e o envio físico de 2 ao Full, conferir 6 em casa, 2 vendidas e 2 em trânsito. Ao confirmar a remessa, conferir trânsito zerado e validar a disponibilidade no próximo relatório do Full.
- Importar um pacote com dois produtos expedidos pelo Full, com a origem somente na linha principal. Conferir as duas quantidades e a ausência de baixa em casa.
- Cancelar antes do despacho e depois do despacho em pedidos distintos. Verificar que o primeiro libera reserva e que o segundo aguarda a confirmação de retorno.
- Reimportar o mesmo período com um status mais recente, depois importar uma exportação antiga. Conferir que a transição válida é aplicada uma vez e que a versão antiga não a reverte.
- Importar um SKU desconhecido, uma devolução com linhas idênticas e um relatório fora do formato esperado. Confirmar que os casos ficam rastreáveis e aguardam resolução antes de afetar quantidades.
- Simular falha durante uma gravação e verificar que a transação não deixa uma venda ou remessa aplicada pela metade. Restaurar um backup em uma base de teste e comparar histórico e saldos.

## 9. Entrada em produção e automação

**Abertura do estoque real.** Confirmar o catálogo com a vendedora, contar o estoque em casa, baixar a posição do Full e identificar o que já estava em trânsito. Registrar o horário de cada fonte e reconciliar o intervalo se as coletas ocorrerem em horários diferentes. Conferir pedidos já reservados ou despachados na data de corte. Fazer backup antes de registrar a abertura e guardar a base do piloto separada da base real.

**Backup e operação.** Criar cópia do SQLite antes de importações em lote e migrações, usando o mecanismo de backup do SQLite para copiar uma base em uso de forma consistente. Definir a pasta de destino com a vendedora. Registrar o horário da última cópia e validar uma restauração antes do uso real.

**API oficial.** Solicitar acesso no DevCenter pela conta vendedora e testar a autorização OAuth com permissões de leitura. Validar com dados reais a cobertura de pedidos, itens, estoque e operações do Full. Proteger credenciais fora do código e da base de desenvolvimento. Sincronizar com intervalos sobrepostos, regras de atualização da fase 2 e registro da última execução bem-sucedida. A conciliação automática por remessa depende de a fonte fornecer a referência do envio e as quantidades recebidas. [Integração própria](https://developers.mercadolivre.com.br/desenvolvimento-in-house) · [Operações do Full](https://developers.mercadolivre.com.br/devcenter/envios-fulfillment)

**EchoFlow como alternativa de coleta.** Se a API estiver indisponível ou cobrir apenas parte do fluxo, usar o EchoFlow para baixar os relatórios já disponíveis no painel. O app importa arquivos completos de uma pasta local pelo mesmo fluxo da importação manual. Falha no download ou sessão expirada aparece como atualização pendente. [EchoFlow](https://github.com/giuliagranado/EchoFlow)

**Primeira entrega de desenvolvimento.** Criar o banco de teste, carregar as variações de calça identificadas na planilha e validar `PRETO M` do cadastro à venda e ao envio para o Full. Isso pode começar com os arquivos atuais. A contagem atualizada será usada na abertura da base real.
