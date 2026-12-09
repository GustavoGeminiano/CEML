# Guia Rápido do Piloto no Windows — Controle de Estoque ML & Full

## 1. Como baixar e instalar o programa (`.exe`)

1. Entre na sua conta do GitHub e abra a execução mais recente com sinal verde na lista de builds do Windows. [Builds do Windows](https://github.com/GustavoGeminiano/mom-ml-inventory/actions/workflows/windows-build.yml)
2. Role até **Artifacts** e clique em **`ControleEstoqueML-windows`** para baixar o arquivo `.zip`.
3. No seu computador, clique com o botão direito no arquivo `.zip` baixado e escolha **Extrair tudo...**.
4. Mova o arquivo **ControleEstoqueML.exe** para uma pasta fixa em **Documentos**, como **Controle de Estoque**, e dê dois cliques nele. O aplicativo abre no navegador.

---

## 2. Como criar o atalho na Área de Trabalho

1. Abra a pasta em **Documentos** onde você guardou o programa.
2. Clique com o botão direito em **`ControleEstoqueML.exe`**.
   - No **Windows 11**, clique em **Mostrar mais opções** primeiro.
3. Passe o mouse em **Enviar para** e clique em **Área de trabalho (criar atalho)**.
4. Se quiser, renomeie o atalho na Área de Trabalho para **Controle de Estoque**.

### Atalho separado para Testes / Piloto (opcional, mas recomendado no início)

Escolha o atalho conforme o que você vai fazer.
- **Base Real** (uso oficial da loja): salva os dados em `%LOCALAPPDATA%\ControleEstoqueML` e mostra o selo verde **`BASE REAL`** no topo.
- **Modo Piloto / Teste** (para treinar com planilhas de teste): salva em uma pasta separada (`%LOCALAPPDATA%\ControleEstoqueML-Piloto`) e mostra uma faixa amarela de aviso **`PILOTO / TESTE`** no topo.

Para criar um atalho só de testes:
1. Crie um segundo atalho de `ControleEstoqueML.exe` na Área de Trabalho e renomeie para **Controle de Estoque (Piloto Teste)**.
2. Clique com o botão direito nesse atalho → **Propriedades**.
3. No campo **Destino**, dê um espaço no final e acrescente `--piloto` (exemplo: `"...ControleEstoqueML.exe" --piloto`).
4. Clique em **OK**.

> **Dica:** se você clicar no atalho duas vezes enquanto o programa já estiver aberto, ele apenas abre a tela no navegador novamente, sem duplicar o aplicativo.

---

## 3. Como configurar a cópia na nuvem (OneDrive ou Google Drive)

Os backups locais são criados automaticamente dentro do computador, mas configurar uma segunda pasta na nuvem protege contra perda do computador.

1. Abra o **Controle de Estoque** e clique em **Backup** no menu superior.
2. No quadro **Configurar pasta da cópia secundária**, cole o endereço de uma pasta dentro do seu **OneDrive** ou **Google Drive**. Para copiar o endereço, abra a pasta pelo Explorador, clique na barra de endereço e pressione **Ctrl+C**.
   - Exemplo OneDrive: `C:\Users\SeuUsuario\OneDrive\BackupsControleEstoque`
   - Exemplo Google Drive: `G:\Meu Drive\BackupsControleEstoque`
3. Clique em **Salvar pasta secundária**. O sistema testa na hora se consegue gravar na pasta e mostra o selo **Acessível**.
4. Clique no botão azul **Criar backup agora** (no canto superior direito) para salvar uma cópia local e outra na pasta sincronizada.
5. Para confirmar que o backup funciona de verdade, clique em **Testar restauração** ao lado da cópia mais recente.
   - O teste compara a cópia com o estoque atual peça por peça. Crie uma cópia nova antes de conferir, pois movimentações feitas depois de uma cópia antiga aparecem como diferenças.
6. Abra o OneDrive ou o Google Drive e confira se a cópia terminou de sincronizar.

---

## 4. Como fazer a primeira contagem inicial (`abertura_em`)

Antes de importar a primeira planilha de vendas na **Base Real**, conte as peças que estão fisicamente em casa.

1. No menu superior, clique em **Cadastros** para conferir se todas as peças (calças) e kits já estão cadastrados com seus anúncios e Códigos ML. Se faltar alguma peça, cadastre ali.
2. Clique em **Conferir estoque** no menu superior (ou no botão **Conferir estoque** da tela inicial).
3. No quadro azul **Configurar abertura inicial (data de corte)**:
   - Confira a **Data/hora da contagem de abertura** (use a hora exata em que você contou a prateleira).
   - Confira se aparece **BASE REAL** no topo. Use o atalho **Controle de Estoque (Piloto Teste)** para treinar com dados de exemplo.
   - Preencha **Físico contado** (total de peças boas + avariadas na prateleira) e **Avariadas** (quantas delas têm defeito e não podem ser vendidas).
4. Informe zero para peças sem estoque e clique em **Salvar abertura inicial**. Volte à tela **Backup**, crie uma cópia e teste a restauração do arquivo mais recente na pasta de nuvem. Confira se o resultado mostra **Idêntico**.

Use a hora da contagem como referência.
- Pedidos já despachados **antes** da hora da contagem entram só para consulta (não descontam duas vezes o que você já descontou ao contar a prateleira).
- Pedidos abertos que ainda não haviam sido enviados na hora da contagem ficam em **Reservado** e dão baixa quando forem despachados.

---

## 5. Os 3 botões principais do dia a dia

Na tela inicial (**Estoque atual**), use os três botões no topo.

### Botão 1: **Importar planilhas**
- **Antes de embalar os pedidos do dia:** baixe o relatório **Vendas BR (`.xlsx`)** no Mercado Livre, clique em **Importar planilhas**, envie o arquivo, confira a prévia e clique em **Confirmar importação**.
  - As vendas de casa aguardando envio aparecem na coluna **Reservado** (você pode clicar no número amarelo de **Reservado** para ver exatamente quais pedidos separar).
  - Quando importar uma planilha seguinte e o pedido já estiver despachado, o sistema dá baixa definitiva no **Físico em Casa** automaticamente, sem duplicar.
  - Se aparecer algum anúncio novo ainda não ligado a uma peça, o aviso de **Pendências** mostra um botão para vincular em poucos cliques (sem precisar reenviar a planilha).
- **Para atualizar o Full:** baixe o **Relatório geral de estoque do Full (`.xlsx`)** no Mercado Livre e envie na mesma tela **Importar planilhas** (o sistema reconhece automaticamente).

### Botão 2: **Registrar envio ao Full**
- Quando montar uma caixa para mandar peças de casa ao Mercado Livre Full:
  1. Clique em **Registrar envio ao Full**.
  2. Selecione as peças e quantidades enviadas e clique em **Confirmar envio ao Full**.
  3. O sistema tira essas peças de **Físico em Casa** e coloca em **Em Trânsito (Full)**.
- Quando o Full receber a caixa (total ou parcialmente), abra a remessa em **Remessas Full** e confirme o que chegou (ou registre eventual retorno/perda com motivo).

### Botão 3: **Conferir estoque**
- Sempre que fizer uma conferência física na prateleira:
  1. Clique em **Conferir estoque**.
  2. Escolha a peça, digite **quantas peças você contou na prateleira** (não precisa fazer conta de somar ou diminuir!) e escreva o motivo.
  3. O sistema calcula a diferença sozinho e guarda no histórico da peça.

### Outros recursos úteis
- **Devoluções em Trânsito ("Já chegou"):** quando um cliente devolve uma calça comprada da loja (casa), a quantidade a caminho aparece na coluna **Devoluções em Trânsito** na tela de estoque.
  1. Clique no número azul da coluna **Devoluções em Trânsito** (ou entre no detalhe da peça).
  2. No pedido devolvido, clique no botão **Já chegou**, confira a quantidade que chegou e escolha uma das duas opções:
     - **Chegou certo:** tira de trânsito e **soma no Disponível em Casa** (peça pronta para vender de novo).
     - **Chegou com avaria:** tira de trânsito, marca na coluna **Avariado** e **não soma no Disponível em Casa** (para não vender peça com defeito).
  3. Se o cliente devolveu mais de 1 peça e chegou só uma parte, informe a quantidade recebida que o restante continua em trânsito até chegar.
- **Clicar no nome da peça** abre o card **"Explicação desde a última contagem"** (ex.: *10 no início − 2 vendas − 2 envios ao Full = 6 em casa*).
- **Exportar estoque (`.xlsx`)** no canto superior direito gera uma planilha com o estoque em casa, pedidos reservados, devoluções em trânsito e remessas em aberto.
- **Lançamentos** permite registrar entrada de compra de fornecedor, retirada de peça do Full para casa e devolução física (**Chegou certo** ou **Chegou com avaria**).
- **Estorno** corrige algum lançamento feito por engano mantendo todo o histórico registrado.
