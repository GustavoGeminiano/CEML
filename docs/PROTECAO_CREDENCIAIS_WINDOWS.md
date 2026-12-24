# Proteção de Credenciais no Windows (DPAPI)

Este documento descreve a proteção de credenciais e tokens OAuth2 do Mercado Livre persistidos em `ml_integration.json` no Windows, implementada para mitigar o achado de segurança registrado em [`docs/AUDITORIA_WINDOWS_v1.2.0.md`](AUDITORIA_WINDOWS_v1.2.0.md) (credenciais em JSON texto claro no Windows).

## Visão Geral

- **API nativa, sem dependências externas:** `src/ml_inventory/adapters/mercadolivre/dpapi.py` usa exclusivamente a biblioteca padrão do Python (`ctypes`) para chamar `CryptProtectData`, `CryptUnprotectData` (`crypt32.dll`) e `LocalFree` (`kernel32.dll`).
- **Escopo por usuário:** utiliza o modo padrão da DPAPI (sem `CRYPTPROTECT_LOCAL_MACHINE`) com `CRYPTPROTECT_UI_FORBIDDEN` (`0x1`), evitando janelas/prompts inesperados em execução em segundo plano.
- **Separação de domínio (entropia opcional):** envia `pOptionalEntropy` constante específica da aplicação (`ml-inventory:mercadolivre-credentials:v1`) tanto na criptografia quanto na descriptografia, impedindo que blobs DPAPI gerados para outros contextos do mesmo usuário sejam aceitos diretamente.
- **Interface preservada:** `MercadoLivreState` e `MercadoLivreConfigStore` (`load`, `save`, `update`, `disconnect`, `get_public_status`) mantêm exatamente as mesmas assinaturas e contratos.
- **POSIX preservado:** em sistemas POSIX (`os.name == "posix"`), o formato JSON legado continua sendo gravado de forma atômica com permissão `0600` (aplicada tanto no arquivo temporário antes da gravação quanto no destino após `os.replace`).

## Formato do Envelope no Windows

Quando `os.name == "nt"`, `MercadoLivreConfigStore.save()` serializa todo o `MercadoLivreState` em JSON UTF-8, cifra o conteúdo com Windows DPAPI e grava um envelope JSON versionado:

```json
{
  "schema_version": 2,
  "protection": "windows-dpapi-user",
  "ciphertext": "<blob DPAPI em Base64>"
}
```

Proteger o payload inteiro evita que `client_secret`, `access_token`, `refresh_token`, `pkce_verifier`, `oauth_state`, `client_id`, `seller_id`, `redirect_uri` ou mensagens de `last_sync_error` fiquem expostos em texto claro no disco.

A validação na leitura exige:

1. Conjunto exato de chaves (`schema_version`, `protection`, `ciphertext`) — impede mistura com campos secretos em claro no mesmo arquivo.
2. `schema_version` inteiro igual a `2` (valores booleanos como `true` são rejeitados).
3. `protection` igual a `"windows-dpapi-user"`.
4. `ciphertext` em Base64 ASCII estrito (`validate=True`).
5. Descriptografia bem-sucedida pela DPAPI com a entropia esperada, seguida de decodificação UTF-8 e JSON válido do tipo objeto (`dict`).

## Migração de Arquivos Legados

A migração foi projetada para ser segura e transparente para instalações existentes:

1. **Leitura compatível:** `load()` reconhece arquivos JSON legados (que não possuem `schema_version`, `protection` nem `ciphertext`) e retorna o `MercadoLivreState` correspondente sem reescrever o arquivo imediatamente.
2. **Migração atômica na próxima gravação:** na próxima chamada a `save()`, `update()` ou `disconnect()` no Windows (por exemplo, ao salvar configuração, renovar token OAuth, registrar status de sincronização ou desconectar), o novo estado é cifrado com DPAPI, gravado em arquivo temporário no mesmo diretório com `flush()` + `os.fsync()` e substituído atomicamente via `os.replace()`.
3. **Sem fallback para texto claro no Windows:** se a DPAPI não estiver disponível ou falhar durante `save()`, uma `CredentialProtectionError` (subclasse de `OSError`) é lançada **antes** de criar qualquer arquivo temporário; nenhum segredo é gravado em texto claro.
4. **Sem sobrescrita em erro:**
   - Se a descriptografia, o JSON, a codificação UTF-8 ou a validação do envelope falharem durante `load()`, `update()` e `disconnect()` propagam o erro e **não** chamam `save()`, preservando o arquivo original intacto.
   - Se ocorrer falha de escrita, `fsync()` ou `os.replace()` em `save()`, o arquivo temporário é removido no `finally` e o destino anterior permanece inalterado.
   - Em sistemas POSIX, se um envelope DPAPI do Windows for encontrado, `load()` falha de forma fechada (`CredentialProtectionError`) em vez de retornar estado vazio e arriscar sobrescrever o arquivo.

## Higiene de Erros e Memória

- Todas as falhas de proteção, descriptografia ou formato inválido levantam `CredentialProtectionError` com mensagens curtas em português e, quando aplicável, apenas o código numérico retornado por `GetLastError()`.
- Nenhuma mensagem de erro inclui `client_secret`, tokens OAuth, `pkce_verifier`, `oauth_state`, ciphertext ou trechos do JSON original; encadeamentos que poderiam expor dados (como `JSONDecodeError.doc` ou `UnicodeDecodeError`) são suprimidos com `from None`.
- Em `dpapi.py`, os buffers `ctypes` mutáveis usados para entrada e para o plaintext descriptografado são zerados (`ctypes.memset`) antes da liberação via `LocalFree`.

## Testes

O arquivo `tests/test_ml_credentials_dpapi.py` cobre:

- **No Linux (com mocks):** carregamento das DLLs `crypt32`/`kernel32` com `use_last_error=True`, assinatura `argtypes`/`restype`, uso de `CRYPTPROTECT_UI_FORBIDDEN`, round-trip, zeragem do buffer descriptografado, chamada a `LocalFree`, códigos de erro Win32, retorno vazio, falha ao carregar DLL, envelope sem segredos em disco, leitura de legado sem reescrita e migração atômica na próxima gravação, não sobrescrita em falha de criptografia/escrita/`os.replace`/descriptografia, rejeição de envelopes corrompidos/mistos sem vazamento em erros, preservação de `0600` no POSIX e falha fechada ao ler envelope DPAPI fora do Windows.
- **No Windows (condicional):** `test_windows_real_dpapi_roundtrip_and_store_migration` (`@pytest.mark.skipif(os.name != "nt", ...)`) valida a DPAPI real do sistema operacional, rejeição de entropia incorreta e de blob corrompido, migração atômica de arquivo legado e preservação do arquivo em caso de falha.

## Limites Conhecidos

- **Mesmo contexto de usuário:** a DPAPI por usuário protege contra acesso offline por outros usuários da máquina e contra vazamento acidental do arquivo (ex.: cópia para outro computador/perfil). Processos ou malware executando sob a **mesma sessão de usuário Windows** ainda conseguem chamar `CryptUnprotectData` para o próprio usuário.
- **Portabilidade do arquivo:** um `ml_integration.json` protegido com DPAPI só pode ser descriptografado no mesmo perfil de usuário Windows (ou com o mesmo material de chave mestra DPAPI/backup de perfil). Copiar o arquivo para outro PC, outro usuário ou Linux exigirá reconfigurar as credenciais.
- **Perda de chave DPAPI / redefinição forçada de senha:** em redefinições administrativas de senha do Windows sem recuperação de chave mestra, o conteúdo protegido pode tornar-se irrecuperável. Por segurança, o sistema não sobrescreve o arquivo automaticamente; o usuário precisa remover/substituir o arquivo e reconectar a conta.
- **Entropia embutida:** a entropia opcional é uma constante pública no código (serve para separação de domínio/contexto, não como segredo adicional).
- **Memória Python:** `str` e `bytes` em Python são imutáveis; a zeragem explícita ocorre nos buffers nativos `ctypes`, mas não garante remoção imediata de todas as cópias gerenciadas pelo coletor de lixo enquanto o processo está ativo.
- **Escopo desta etapa:** esta mudança protege exclusivamente o armazenamento persistido em `ml_integration.json` e não altera `app.py`, `client.py`, fluxos de OAuth em memória, validação de `state`, workflows de CI ou empacotamento/distribuição.
- **Validação em Windows real:** enquanto executada em Linux, a validação real contra `crypt32.dll` depende da execução de `tests/test_ml_credentials_dpapi.py` em um ambiente Windows real (ex.: CI ou máquina piloto).
- **Comportamento de rotas web em arquivo corrompido:** `CredentialProtectionError` herda de `OSError`, sendo capturada pelos blocos que já tratam `OSError` em `app.py` (como salvamento de configuração e loop de sincronização automática). Rotas que não capturam `OSError` especificamente não foram alteradas nesta etapa por estarem fora do escopo permitido.
