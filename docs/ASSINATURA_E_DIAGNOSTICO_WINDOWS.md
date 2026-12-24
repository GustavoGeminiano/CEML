# Assinatura Authenticode e Diagnóstico de Bloqueio no Windows — CEML

Este documento explica como funciona a assinatura digital **Authenticode** opcional no workflow de build Windows ([`.github/workflows/windows-build.yml`](../.github/workflows/windows-build.yml)), como diagnosticar bloqueios do Windows com segurança e como solicitar análise à Microsoft em caso de bloqueio ou suspeita de falso positivo.

> **Aviso de segurança:** este projeto **não** recomenda desativar o Microsoft Defender, o SmartScreen ou políticas de segurança do Windows, **não** recomenda criar exclusões amplas de antivírus, **não** orienta restaurar arquivos em quarentena nem contornar bloqueios e **não** aplica técnicas de evasão ou alterações para tentar evitar detecção. A abordagem legítima é assinar os binários de release com certificado Authenticode confiável, conferir integridade por `SHA-256`, manter qualquer arquivo bloqueado em quarentena e solicitar análise pelos canais oficiais da Microsoft (inclusive relatando incerteza quando houver).

---

## 1. Por que o Windows pode bloquear o executável

Mesmo quando o código é legítimo e construído diretamente pelo GitHub Actions, um arquivo `.exe` gerado com PyInstaller pode ser sinalizado no Windows por:

- **Ausência de assinatura Authenticode (`NotSigned`):** sem certificado confiável emitido por uma autoridade certificadora (CA), o Windows exibe o editor como desconhecido.
- **Baixa reputação inicial no SmartScreen:** binários novos ou com poucos downloads costumam acionar avisos do Microsoft Defender SmartScreen até acumularem reputação ou serem assinados com certificado adequado.
- **Detecção heurística / falso positivo:** antivírus podem sinalizar incorretamente executáveis recém-gerados em arquivo único (como PyInstaller) com base em heurística.

O projeto já mantém `upx=False` e metadados de versão (`VSVersionInfo`) no `ControleEstoqueML.spec` para transparência e integridade do binário.

> **Integridade vs. segurança e assinatura vs. aprovação:**
> - **Integridade (`SHA-256`) não equivale a segurança:** um `SHA-256` coincidente apenas confirma que o arquivo corresponde ao artefato publicado na release oficial (sem alteração no transporte). Isso **não** prova sozinho que o binário está livre de ameaças, defeitos ou detecções legítimas.
> - **Assinatura Authenticode não garante aprovação:** uma assinatura válida identifica o editor e protege contra adulteração pós-assinatura, mas **não** garante aprovação automática pelo SmartScreen, Microsoft Defender, Smart App Control ou antivírus de terceiros (especialmente em releases novas ou com baixa reputação).

---

## 2. Assinatura Authenticode opcional no CI (`windows-build.yml`)

O workflow [`.github/workflows/windows-build.yml`](../.github/workflows/windows-build.yml) suporta assinatura Authenticode opcional usando o `signtool.exe` do Windows SDK já presente no runner `windows-latest` (sem actions de terceiros).

### Quando a assinatura é executada

- **Executa em:**
  - `push` de tags de release (`v*`), por exemplo `v1.2.1`.
  - `workflow_dispatch` executado na branch `main` (útil para validar a configuração do certificado antes de publicar uma tag).
- **Não executa em:**
  - `pull_request` (evita expor secrets a builds não confiáveis).
  - `push` comum na branch `main`.
- **Compatibilidade com builds sem certificado:** enquanto os secrets de assinatura não estiverem configurados e `WINDOWS_SIGN_REQUIRED` não for `true`, o workflow conclui normalmente e registra no resumo da execução que o executável foi gerado **sem assinatura**.

### Secrets e variáveis no GitHub

Configure em **Settings → Secrets and variables → Actions** (de preferência protegendo o acesso por meio de um **Environment** com revisores, se disponível):

| Nome | Tipo | Obrigatório | Descrição |
| --- | --- | --- | --- |
| `WINDOWS_CERT_PFX_BASE64` | Secret | Não (par com a senha) | Certificado de assinatura de código `.pfx`/`.p12` codificado em Base64. |
| `WINDOWS_CERT_PASSWORD` | Secret | Não (par com o PFX) | Senha de proteção do arquivo `.pfx`/`.p12`. |
| `WINDOWS_TIMESTAMP_URL` | Variable | Não | URL do servidor RFC 3161 de carimbo de tempo. Padrão: `http://timestamp.digicert.com`. |
| `WINDOWS_SIGN_REQUIRED` | Variable | Não | Se definida como `true`, faz o build de release (ou `workflow_dispatch` em `main`) falhar caso os secrets não estejam configurados (*fail-closed*). Padrão: `false`. |

Regras de segurança do workflow:

- **Configuração parcial falha imediatamente:** se apenas um dos dois secrets (`WINDOWS_CERT_PFX_BASE64` ou `WINDOWS_CERT_PASSWORD`) estiver definido, o job falha para impedir releases silenciosamente não assinadas por erro de configuração.
- **Sem interpolação de secrets em script:** os secrets são passados via `env:` e usados como argumentos de array para o `signtool.exe`.
- **Arquivo temporário isolado e removido:** o `.pfx` decodificado é gravado apenas em `$RUNNER_TEMP` com nome aleatório e removido em bloco `finally` imediatamente após assinatura e validação (antes do smoke test e do upload do artefato).
- **Nunca versione** arquivos `.pfx`, `.p12`, senhas ou saídas em Base64 no repositório.

### Como gerar o Base64 do `.pfx` localmente

**PowerShell (Windows):**

```powershell
[Convert]::ToBase64String([IO.File]::ReadAllBytes("C:\caminho\seguro\certificado.pfx")) | Set-Clipboard
```

**Linux / macOS:**

```bash
base64 -w 0 /caminho/seguro/certificado.pfx
```

> **Sobre certificados OV vs EV / HSM / nuvem:**
> - O fluxo com `.pfx` em secret se aplica a certificados cuja CA permite exportação em arquivo PFX/P12.
> - Certificados **EV** (e diversas políticas atuais de CAs) exigem armazenamento da chave privada em hardware/HSM ou serviço de assinatura em nuvem (por exemplo, **Azure Artifact Signing / Trusted Signing** ou HSM do provedor). Não tente exportar chaves de HSM; ao adotar um serviço em nuvem/HSM, utilize a integração oficial do provedor.

### Sobre o servidor de carimbo de tempo (RFC 3161)

O valor padrão de `WINDOWS_TIMESTAMP_URL` é `http://timestamp.digicert.com` (em minúsculas, com `http://`). O `signtool.exe` exige `http://` para endpoints RFC 3161 padrão; a segurança do carimbo de tempo vem da assinatura criptográfica embutida no token RFC 3161 validado pelo Windows, e não da camada TLS. Se você usar outra CA, defina a URL RFC 3161 correspondente em `WINDOWS_TIMESTAMP_URL`.

### Validações automáticas aplicadas

Quando os secrets estão configurados, o workflow:

1. Assina `dist\ControleEstoqueML.exe` com digest e timestamp SHA-256 (`/fd SHA256 /tr <url> /td SHA256`).
2. Valida com `signtool.exe verify /pa /tw /v` (exigindo exit code `0`, cadeia de confiança Authenticode padrão e presença de carimbo de tempo).
3. Confirma via `Get-AuthenticodeSignature` que `Status` é `Valid`, que `SignerCertificate` está presente e que `TimeStamperCertificate` está presente.
4. Executa o **smoke test** sobre o executável já assinado.
5. Calcula e registra o hash `SHA-256` final (exibido no resumo da execução).
6. No job `publish-release`, valida que o `ControleEstoqueML.exe` baixado do artefato tem o mesmo `SHA-256` gerado no Windows antes de criar `ControleEstoqueML.exe.sha256` e publicar a release.

Os nomes de assets (`ControleEstoqueML.exe` e `ControleEstoqueML.exe.sha256`) permanecem inalterados para preservar o atualizador embutido do CEML.

---

## 3. Como conferir integridade e assinatura localmente (Windows)

Se o arquivo baixado ainda estiver acessível (sem bloqueio/quarentena), confirme a origem oficial (`https://github.com/GustavoGeminiano/CEML/releases`) e rode no PowerShell, na pasta onde está o arquivo:

```powershell
# 1. Calcular o SHA-256 local e comparar com ControleEstoqueML.exe.sha256 da release
Get-FileHash -Algorithm SHA256 .\ControleEstoqueML.exe

# 2. Verificar o status da assinatura Authenticode
Get-AuthenticodeSignature -FilePath .\ControleEstoqueML.exe |
  Format-List Status, StatusMessage, SignerCertificate, TimeStamperCertificate
```

> **Importante:**
> - Se o arquivo já estiver **bloqueado ou em quarentena**, **não o restaure** apenas para executar os comandos acima; siga diretamente para a coleta somente leitura na Seção 4.
> - Se o hash `SHA-256` local **divergir** do `ControleEstoqueML.exe.sha256` oficial da mesma release, **não execute o arquivo** e descarte-o; obtenha uma nova cópia apenas pela página oficial de releases.
> - Se o `SHA-256` **coincidir**, lembre-se de que isso comprova **integridade** em relação ao artefato publicado, e **não** garante **segurança** absoluta. Da mesma forma, um status `Valid` em `Get-AuthenticodeSignature` confirma a assinatura do editor, mas **não** garante aprovação automática pelos mecanismos de proteção do Windows.

---

## 4. Diagnóstico quando o Windows bloquear o CEML

Ao detectar qualquer bloqueio ou alerta, **mantenha o arquivo em quarentena**: **não restaure** o item, **não tente executá-lo** e **não contorne o bloqueio** enquanto a origem e a natureza da detecção não forem esclarecidas.

Execute a coleta abaixo apenas em modo de **somente leitura** no PowerShell para reunir evidências do bloqueio (sem desativar nenhuma proteção nem alterar políticas do Windows).

### Opção de consulta local automatizada ([`scripts/diagnostico-defender.ps1`](../scripts/diagnostico-defender.ps1))

Como alternativa opcional de consulta local somente leitura, o projeto disponibiliza o script [`scripts/diagnostico-defender.ps1`](../scripts/diagnostico-defender.ps1). Ele inspeciona o histórico local de detecções do Microsoft Defender para o `ControleEstoqueML.exe` (inclusive registros de itens já em quarentena), **sem** alterar políticas de segurança, exclusões, configurações do SmartScreen ou o estado da quarentena.

Se preferir consultar diretamente, utilize os comandos manuais abaixo.

### Identificar qual mecanismo bloqueou

- **Microsoft Defender SmartScreen:** tela azul com mensagem como *"O Windows protegeu o computador"* / *"Aplicativo não reconhecido"* / *"Editor desconhecido"*.
- **Microsoft Defender Antivirus:** notificação de ameaça ou quarentena com um nome de detecção (ex.: `Trojan:...`, `PUA:...`, etc.).
- **Smart App Control / AppLocker / WDAC:** bloqueio por política de controle de aplicativos (comum no Windows 11 com Smart App Control ativado ou em computadores gerenciados por empresa).
- **Antivírus de terceiros:** alerta gerado por outro software de segurança instalado na máquina.

### Comandos PowerShell de diagnóstico (somente leitura)

```powershell
# Histórico recente de detecções e ameaças do Microsoft Defender
Get-MpThreatDetection | Select-Object InitialDetectionTime, ThreatID, Resources, ActionSuccess, ProcessName
Get-MpThreat | Select-Object ThreatID, ThreatName, SeverityID, CategoryID

# Versões atuais do Microsoft Defender e das definições
Get-MpComputerStatus |
  Select-Object AMProductVersion, AMEngineVersion, AntivirusSignatureVersion, AntivirusSignatureLastUpdated, AntispywareSignatureVersion

# Eventos recentes do Defender (procure IDs 1116, 1117, 1118, 1119)
Get-WinEvent -LogName 'Microsoft-Windows-Windows Defender/Operational' -MaxEvents 20 |
  Select-Object TimeCreated, Id, LevelDisplayName, Message
```

### Dados úteis para registrar no diagnóstico

Ao investigar ou abrir uma issue no repositório, anote:

1. Versão/tag do CEML (ex.: `v1.2.0`) e origem do download (GitHub Releases ou Artifact).
2. Hash `SHA-256` local e o hash esperado em `ControleEstoqueML.exe.sha256` (apenas se o arquivo estiver acessível sem restaurar da quarentena).
3. Resultado de `Get-AuthenticodeSignature` (`Status` e `StatusMessage`, ex.: `NotSigned` ou `Valid`), quando disponível sem restaurar da quarentena.
4. Mensagem exata do bloqueio e, se houver, o `ThreatName` reportado pelo Defender.
5. Versão do Windows (`winver`) e versões de engine/definições (`AMEngineVersion`, `AntivirusSignatureVersion`).

---

## 5. Como solicitar análise à Microsoft em caso de bloqueio ou suspeita de falso positivo

Quando houver bloqueio ou detecção no Microsoft Defender — inclusive se você **não tiver certeza** se trata de falso positivo ou de uma ameaça real — solicite análise pelos canais oficiais da Microsoft mantendo a quarentena local preservada:

- **Usuário final:** mantenha o arquivo em quarentena, **não** o restaure, **não** contorne o bloqueio e **não** tente enviá-lo à força. Registre os dados de diagnóstico da Seção 4 (por exemplo, abrindo uma issue no repositório) para acompanhamento e verificação.
- **Desenvolvedor (submissão da cópia oficial):** para análise técnica na Microsoft, utilize a **cópia oficial disponível ao desenvolvedor** na origem controlada de build/release (por exemplo, artefato oficial gerado pelo GitHub Actions / Release publicada), sem restaurar itens em quarentena nem contornar proteções de navegador ou antivírus.

Passos no portal oficial:

1. Acesse o portal oficial da Microsoft:
   <https://www.microsoft.com/wdsi/filesubmission>
2. Faça login com sua conta Microsoft (isso permite acompanhar o status da análise).
   - Em ambientes corporativos gerenciados, administradores também podem enviar pelo portal unificado do Microsoft Defender (`https://security.microsoft.com`).
3. Escolha o tipo de cliente correspondente (**Home customer**, **Enterprise customer** ou **Software developer**, conforme o seu perfil).
4. Envie **somente** a cópia oficial do arquivo `ControleEstoqueML.exe` disponível ao desenvolvedor (ou apenas o relatório/contexto disponível, caso o envio do arquivo não seja possível sem contornar proteções locais).
   - **Privacidade:** nunca envie o banco `inventory.db`, backups, planilhas de vendas/Full ou o arquivo `ml_integration.json`.
   - **Se houver bloqueio no envio:** mantenha o arquivo em quarentena; **não** restaure o item, **não** contorne o bloqueio e **não** compacte o arquivo bloqueado com senha para tentar enviá-lo.
5. Quando o formulário perguntar *"Do you believe this file contains malware or unwanted software?"*, **não selecione `No` automaticamente**.
   - Responda de acordo com a evidência real que você possui.
   - Se houver **incerteza** sobre a segurança do arquivo ou sobre a causa da detecção, **relate essa incerteza claramente à Microsoft** na descrição/comentários do envio, em vez de presumir que se trata de falso positivo.
6. Preencha o contexto:
   - Nome exato da detecção (`ThreatName`), se disponível.
   - Hash `SHA-256` oficial da release (lembrando que integridade não garante segurança sozinha).
   - Versão do Microsoft Defender / definições.
   - Breve explicação de que se trata de um aplicativo desktop local empacotado com PyInstaller a partir do repositório público `https://github.com/GustavoGeminiano/CEML` via GitHub Actions, deixando explícito caso exista incerteza quanto à detecção.
7. Guarde o **Submission ID** exibido após o envio para acompanhar o veredito e eventuais atualizações de definições.

---

## 6. O que **não** fazer

- Não desative o Microsoft Defender, o SmartScreen ou outras proteções do Windows.
- Não adicione exclusões amplas (como pastas inteiras do usuário ou `Downloads`).
- Não restaure arquivos em quarentena, não execute arquivos bloqueados e não contorne bloqueios do navegador, SmartScreen, Microsoft Defender ou antivírus de terceiros.
- Não compacte com senha arquivos bloqueados ou em quarentena para forçar upload ou contornar proteções locais.
- Não execute arquivos cujo `SHA-256` divirja da release oficial.
- Não considere `SHA-256` coincidente como garantia absoluta de segurança, nem assinatura Authenticode válida como garantia de aprovação automática pelos mecanismos de proteção.
- Não selecione automaticamente `No` nem declare que o arquivo é seguro ao reportar à Microsoft se houver incerteza sobre a causa da detecção.
- Não modifique o binário com empacotadores/ofuscadores ou truques para tentar escapar de detecção.
