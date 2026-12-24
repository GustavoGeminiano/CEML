# Guia Rápido do Piloto no Windows — CEML (Controle de Estoque Mercado Livre)

## 1. Como baixar e instalar o programa (`.exe`)

1. Entre na sua conta do GitHub e abra a execução mais recente com sinal verde na lista de builds do Windows. [Builds do Windows](https://github.com/GustavoGeminiano/CEML/actions/workflows/windows-build.yml)
2. Role até **Artifacts** e clique em **`ControleEstoqueML-windows`** para baixar o arquivo `.zip`.
3. No seu computador, clique com o botão direito no arquivo `.zip` baixado e escolha **Extrair tudo...**.
4. Mova o arquivo **ControleEstoqueML.exe** para uma pasta fixa em **Documentos**, como **CEML**, e dê dois cliques nele. O aplicativo abre no navegador.

---

## 2. Como criar o atalho na Área de Trabalho

1. Abra a pasta em **Documentos** onde você guardou o programa.
2. Clique com o botão direito em **`ControleEstoqueML.exe`**.
   - No **Windows 11**, clique em **Mostrar mais opções** primeiro.
3. Passe o mouse em **Enviar para** e clique em **Área de trabalho (criar atalho)**.
4. Se quiser, renomeie o atalho na Área de Trabalho para **CEML**.

### Atalho separado para Testes / Piloto (opcional, mas recomendado no início)

Escolha o atalho conforme o que você vai fazer.
- **Base Real** (uso oficial da loja): salva os dados em `%LOCALAPPDATA%\ControleEstoqueML` e mostra o selo verde **`BASE REAL`** no topo.
- **Modo Piloto / Teste** (para treinar com planilhas de teste): salva em uma pasta separada (`%LOCALAPPDATA%\ControleEstoqueML-Piloto`) e mostra uma faixa escura **`PILOTO / TESTE`** no topo e um aviso amarelo logo abaixo.

Para criar um atalho só de testes:
1. Crie um segundo atalho de `ControleEstoqueML.exe` na Área de Trabalho e renomeie para **CEML (Piloto Teste)**.
2. Clique com o botão direito nesse atalho → **Propriedades**.
3. No campo **Destino**, dê um espaço no final e acrescente `--piloto` (exemplo: `"...ControleEstoqueML.exe" --piloto`).
4. Clique em **OK**.

> **Dica:** se você clicar no atalho duas vezes enquanto o programa já estiver aberto, ele apenas abre a tela no navegador novamente, sem duplicar o aplicativo.

---

## 3. Como configurar a cópia na nuvem (OneDrive ou Google Drive)

Os backups locais são criados automaticamente dentro do computador, mas configurar uma segunda pasta na nuvem protege contra perda do computador.

1. Abra o **CEML** e clique no menu `☰` no canto superior esquerdo e depois em **Backup**.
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
   - Confira se aparece **BASE REAL** no topo. Use o atalho **CEML (Piloto Teste)** para treinar com dados de exemplo.
   - Preencha **Físico contado** (total de peças boas + avariadas na prateleira) e **Avariadas** (quantas delas têm defeito e não podem ser vendidas).
4. Informe zero para peças sem estoque e clique em **Salvar abertura inicial**. Volte à tela **Backup**, crie uma cópia e teste a restauração do arquivo mais recente na pasta de nuvem. Confira se o resultado mostra **Idêntico**.

Use a hora da contagem como referência.
- Pedidos já despachados **antes** da hora da contagem entram só para consulta (não descontam duas vezes o que você já descontou ao contar a prateleira).
- Pedidos abertos que ainda não haviam sido enviados na hora da contagem ficam em **Reservado** e dão baixa quando forem despachados.

---

## 5. Como usar no dia a dia (menu `☰` e botões principais)

No topo da tela, o botão **`☰ Menu`** abre todas as opções de forma organizada (no celular ou computador). Na tela inicial (**Estoque atual**), ficam visíveis apenas os dois botões principais:

### 1. Conectar a conta do Mercado Livre (só 1 vez)
- Abra **`☰ Menu → Conta Mercado Livre`**.
- No **Passo 1**, informe os dados do aplicativo criado no DevCenter do Mercado Livre (`App ID`, `Client Secret` e `URL de redirecionamento HTTPS`) e salve.
- No **Passo 2**, gere o link de autorização, confirme o acesso com a conta da loja e cole o link ou código (`TG-...`) de retorno.
- Depois de conectada, o sistema busca automaticamente as vendas e o estoque do Full em segundo plano (ou quando você clicar em **Sincronizar ML** no topo).
- Se preferir importar alguma planilha manualmente em algum dia, a opção continua disponível em **`☰ Menu → Importar planilhas`**.

### 2. **Conferir estoque** (conferência rápida da manhã)
- Todo dia de manhã, clique em **Conferir estoque** na tela inicial:
  1. No quadro **Conferência rápida da manhã**, digite o total contado apenas nas calças que mudaram em casa (o que não mudou pode deixar em branco).
  2. Clique em **Salvar contagem da manhã** — o sistema calcula a diferença sozinho e guarda no histórico.

### 3. **Registrar envio ao Full**
- Quando montar uma caixa para mandar peças de casa ao Mercado Livre Full:
  1. Clique em **Registrar envio ao Full**.
  2. Selecione as peças e quantidades enviadas e clique em **Confirmar envio ao Full**.
  3. O sistema tira essas peças de **Em Casa** e coloca em **Indo pro Full**.
- Quando o Full receber a caixa (total ou parcialmente), abra **`☰ Menu → Remessas Full`** e confirme o que chegou (ou registre eventual retorno/perda com motivo).

### 4. **Planejar Reposição** (`☰ Menu → Planejar Reposição`)
- Mostra duas listas práticas em português simples para decidir o dia sem fazer conta na mão:
  1. **Enviar ao Full:** o que mandar hoje de Casa para o Full, respeitando o saldo livre em Casa, destacando o alerta **Risco de faltar antes da chegada** e oferecendo o botão **Criar remessa no Full** (que já abre **Remessas Full** preenchida para você só conferir e confirmar o envio).
  2. **Comprar para Casa:** o que pedir ao fornecedor olhando o estoque da loja inteira (Casa + compras a caminho + Full + trânsito Full) para não comprar dobrado, com opção de **Exportar listas (.xlsx)** em duas abas.
- Você pode alternar a **Cobertura desejada** (`1` a `4 semanas`) e o **Nível de proteção** (`Normal` ou `Mais seguro`) e acompanhar os alertas automáticos (abertura ausente, pendências de vínculo, posição Full ausente ou com mais de 48 horas e divergência de trânsito).
- No quadro **Compras a caminho (Fornecedor → Casa)**, cadastre pedidos já feitos ao fornecedor; quando a mercadoria chegar em Casa, clique em **Já chegou** para dar entrada automática no estoque (ou **Cancelar** se o pedido não vier).
- Em **Parâmetros e prazos da reposição** (seção recolhida no rodapé da tela), você pode ajustar prazos de entrega do Full e do fornecedor, reserva mínima em Casa e padrões iniciais.

### Outros recursos úteis
- **Devoluções em Trânsito ("Já chegou"):** quando um cliente devolve uma calça comprada da loja (casa), a quantidade a caminho aparece na coluna **Devoluções em Trânsito** na tela de estoque.
  1. Clique no número amarelo da coluna **Devoluções em Trânsito** (ou entre no detalhe da peça).
  2. No pedido devolvido, clique no botão **Já chegou**, confira a quantidade que chegou e escolha uma das duas opções:
     - **Chegou certo:** tira de trânsito e **soma no Disponível em Casa** (peça pronta para vender de novo).
     - **Chegou com avaria:** tira de trânsito, marca na coluna **Avariado** e **não soma no Disponível em Casa** (para não vender peça com defeito).
  3. Se o cliente devolveu mais de 1 peça e chegou só uma parte, informe a quantidade recebida que o restante continua em trânsito até chegar.
- **Clicar no nome da peça** abre o card **"Explicação desde a última contagem"** (ex.: *10 no início − 2 vendas − 2 envios ao Full = 6 em casa*).
- **Exportar listas (.xlsx)** na barra inicial gera uma planilha com o estoque em casa, pedidos reservados, devoluções em trânsito e remessas em aberto.
- **Lançamentos** (no menu `☰`) permite registrar entrada de compra de fornecedor, retirada de peça do Full para casa e devolução física (**Chegou certo** ou **Chegou com avaria**).
- **Estorno** (no menu `☰`) corrige algum lançamento feito por engano mantendo todo o histórico registrado.

---

## 6. Se o Windows bloquear o `ControleEstoqueML.exe`

Executáveis novos sem assinatura Authenticode podem acionar avisos do SmartScreen ou falsos positivos do antivírus. **Não desative** o Microsoft Defender nem o SmartScreen e **não execute** arquivos cujo hash `SHA-256` divirja da release oficial.

Consulte o guia completo para verificar o hash e a assinatura, coletar diagnóstico e submeter um eventual falso positivo à Microsoft (além de como configurar a assinatura Authenticode opcional nas releases): [Assinatura Authenticode e diagnóstico de bloqueio no Windows](./docs/ASSINATURA_E_DIAGNOSTICO_WINDOWS.md).
