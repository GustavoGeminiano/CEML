<#
.SYNOPSIS
    Consulta somente leitura do histórico local do Microsoft Defender para o ControleEstoqueML.exe.

.DESCRIPTION
    Inspeciona o histórico local de detecções do Microsoft Defender Antivirus
    (Get-MpThreatDetection) e relaciona cada ThreatID ao nome da ameaça via
    Get-MpThreat, filtrando correspondências exatas para o executável
    ControleEstoqueML.exe (inclusive registros de arquivos já em quarentena).

    O script:
    - É estritamente somente leitura: não executa nem baixa o binário, não
      altera configurações ou exclusões do Defender e não cria/modifica arquivos.
    - Não exibe caminhos pessoais, nomes de usuário, valores brutos de Resources
      ou valores brutos de ProcessName.
    - Não lista detecções de outros arquivos não relacionados ao CEML.
    - Diferencia explicitamente três resultados: consulta indisponível,
      sem correspondências e detecção encontrada.

.EXAMPLE
    .\scripts\diagnostico-defender.ps1

    Executa o diagnóstico local em uma sessão Windows PowerShell 5.1.

.EXAMPLE
    powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\diagnostico-defender.ps1

    Executa o script diretamente em arquivo sem alterar a política de execução
    do sistema.

.EXAMPLE
    Get-Help .\scripts\diagnostico-defender.ps1 -Full

    Exibe esta ajuda completa de uso.

.OUTPUTS
    Texto legível com o status da consulta e, se houver detecções para
    ControleEstoqueML.exe, data, nome da ameaça, ThreatID, ação/status
    disponíveis e tipo de origem da correspondência (sem caminhos pessoais).

    Códigos de saída:
      0 - SEM_CORRESPONDENCIAS: consulta realizada, nenhuma detecção exata encontrada.
      1 - DETECCAO_ENCONTRADA: uma ou mais detecções exatas encontradas.
      2 - CONSULTA_INDISPONIVEL: cmdlet/módulo ausente, serviço indisponível ou erro na consulta.

.NOTES
    Compatível com Windows PowerShell 5.1.
    Se o histórico retornar erro de permissão ou parecer incompleto em ambientes
    gerenciados, abra o Windows PowerShell como Administrador e execute novamente.
    Não desative o Microsoft Defender ou o SmartScreen.
#>
[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$TargetFileName = 'ControleEstoqueML.exe'

# Mapeamento baseado na enumeração MPTHREAT_ACTION / ThreatAction do Microsoft Defender.
# O ID numérico bruto é sempre exibido junto ao rótulo para evitar ambiguidades.
$CleaningActionMap = @{
    '0'  = 'Desconhecida (Unknown)'
    '1'  = 'Limpar (Clean)'
    '2'  = 'Quarentena (Quarantine)'
    '3'  = 'Remover (Remove)'
    '6'  = 'Permitir (Allow)'
    '8'  = 'Definida pelo usuário (UserDefined)'
    '9'  = 'Nenhuma ação (NoAction)'
    '10' = 'Bloquear (Block)'
}

$ThreatStatusMap = @{
    '0'   = 'Desconhecido (Unknown)'
    '1'   = 'Detectado (Detected)'
    '2'   = 'Limpo (Cleaned)'
    '3'   = 'Em quarentena (Quarantined)'
    '4'   = 'Removido (Removed)'
    '5'   = 'Permitido (Allowed)'
    '6'   = 'Bloqueado (Blocked)'
    '102' = 'Falha na quarentena (QuarantineFailed)'
    '103' = 'Falha na remoção (RemoveFailed)'
    '104' = 'Falha ao permitir (AllowFailed)'
    '105' = 'Abandonado (Abandoned)'
}

function Get-ObjectPropertyValue {
    param(
        [AllowNull()]
        [object]$InputObject,

        [Parameter(Mandatory = $true)]
        [string]$Name
    )

    if ($null -eq $InputObject) {
        return $null
    }

    $property = $InputObject.PSObject.Properties[$Name]
    if ($null -eq $property) {
        return $null
    }

    return $property.Value
}

function Remove-PersonalPaths {
    param(
        [AllowNull()]
        [AllowEmptyString()]
        [string]$Text
    )

    if ([string]::IsNullOrWhiteSpace($Text)) {
        return 'Erro sem detalhes disponíveis.'
    }

    $sanitized = $Text
    # Remove caminhos absolutos Windows (ex.: C:\Users\...) e UNC (ex.: \\servidor\...)
    $sanitized = [regex]::Replace($sanitized, '[A-Za-z]:\\[^\s"''<>|]+', '<caminho omitido>')
    $sanitized = [regex]::Replace($sanitized, '\\\\[^\s"''<>|]+', '<caminho omitido>')
    # Remove caminhos POSIX caso o script seja executado fora do Windows
    $sanitized = [regex]::Replace($sanitized, '(?<=^|[\s"''(=])/(?:[^\s"''<>|]+)', '<caminho omitido>')
    return $sanitized.Trim()
}

function Format-SafeError {
    param(
        [Parameter(Mandatory = $true)]
        [System.Management.Automation.ErrorRecord]$ErrorRecord
    )

    $exceptionType = 'Erro'
    $message = 'Falha desconhecida ao consultar o Microsoft Defender.'

    if ($null -ne $ErrorRecord.Exception) {
        $exceptionType = $ErrorRecord.Exception.GetType().Name
        $message = Remove-PersonalPaths -Text $ErrorRecord.Exception.Message
    }

    return ('{0}: {1}' -f $exceptionType, $message)
}

function Format-DetectionDate {
    param(
        [AllowNull()]
        [object]$PrimaryDate,

        [AllowNull()]
        [object]$FallbackDate
    )

    $chosen = $null
    foreach ($candidate in @($PrimaryDate, $FallbackDate)) {
        if ($null -eq $candidate) {
            continue
        }

        if ($candidate -is [datetime]) {
            if ($candidate -ne [datetime]::MinValue) {
                $chosen = $candidate
                break
            }
            continue
        }

        $text = [string]$candidate
        if (-not [string]::IsNullOrWhiteSpace($text)) {
            $parsed = [datetime]::MinValue
            if ([datetime]::TryParse($text, [System.Globalization.CultureInfo]::InvariantCulture, [System.Globalization.DateTimeStyles]::None, [ref]$parsed)) {
                if ($parsed -ne [datetime]::MinValue) {
                    $chosen = $parsed
                    break
                }
            }
        }
    }

    if ($null -eq $chosen) {
        return [PSCustomObject]@{
            Display  = 'Indisponível'
            SortDate = [datetime]::MinValue
        }
    }

    $formatted = $chosen.ToString('yyyy-MM-dd HH:mm:ss', [System.Globalization.CultureInfo]::InvariantCulture)
    return [PSCustomObject]@{
        Display  = $formatted
        SortDate = $chosen
    }
}

function Format-ActionSummary {
    param(
        [AllowNull()]
        [object]$Detection
    )

    $parts = New-Object System.Collections.Generic.List[string]

    $cleaningActionId = Get-ObjectPropertyValue -InputObject $Detection -Name 'CleaningActionID'
    if ($null -ne $cleaningActionId -and -not [string]::IsNullOrWhiteSpace([string]$cleaningActionId)) {
        $actionKey = ([string]$cleaningActionId).Trim()
        if ($CleaningActionMap.ContainsKey($actionKey)) {
            $parts.Add(('{0} (CleaningActionID: {1})' -f $CleaningActionMap[$actionKey], $actionKey))
        }
        else {
            $parts.Add(('CleaningActionID: {0} (não mapeado)' -f $actionKey))
        }
    }

    $actionSuccess = Get-ObjectPropertyValue -InputObject $Detection -Name 'ActionSuccess'
    if ($null -ne $actionSuccess) {
        if ($actionSuccess -is [bool]) {
            if ($actionSuccess) {
                $parts.Add('Resultado: Sucesso')
            }
            else {
                $parts.Add('Resultado: Falha')
            }
        }
        else {
            $parts.Add(('Resultado: {0}' -f [string]$actionSuccess))
        }
    }

    $threatStatusId = Get-ObjectPropertyValue -InputObject $Detection -Name 'ThreatStatusID'
    if ($null -ne $threatStatusId -and -not [string]::IsNullOrWhiteSpace([string]$threatStatusId)) {
        $statusKey = ([string]$threatStatusId).Trim()
        if ($ThreatStatusMap.ContainsKey($statusKey)) {
            $parts.Add(('Status: {0} (ThreatStatusID: {1})' -f $ThreatStatusMap[$statusKey], $statusKey))
        }
        else {
            $parts.Add(('Status: ThreatStatusID {0} (não mapeado)' -f $statusKey))
        }
    }

    if ($parts.Count -eq 0) {
        return 'Indisponível'
    }

    return ($parts -join ' | ')
}

function Test-ExactExecutableMatch {
    param(
        [AllowNull()]
        [AllowEmptyString()]
        [string]$Candidate,

        [Parameter(Mandatory = $true)]
        [string]$TargetName
    )

    if ([string]::IsNullOrWhiteSpace($Candidate)) {
        return $false
    }

    # Divide apenas quando ';' inicia um novo recurso tipado do Defender (ex.: containerfile:_...;file:_...)
    # para preservar eventuais ';' legítimos em nomes de pastas NTFS.
    $resourceEntries = [regex]::Split($Candidate, ';(?=[A-Za-z]{2,}:_?)')
    foreach ($entry in $resourceEntries) {
        $trimmedEntry = $entry.Trim().Trim('"', "'")
        if ([string]::IsNullOrWhiteSpace($trimmedEntry)) {
            continue
        }

        # Ignora entradas de registro para não confundir chaves nomeadas com o arquivo executável.
        if ($trimmedEntry -match '^(?:regkey|regkeyvalue):_?') {
            continue
        }

        # Remove prefixos de tipo do Defender (ex.: file:_, containerfile:_, webfile:_).
        # Exige 2+ letras antes de ':' para preservar letras de unidade como C:\.
        $withoutPrefix = [regex]::Replace($trimmedEntry, '^[A-Za-z]{2,}:_?', '')

        # Em registros webfile:_<caminho>|<url>|..., inspeciona apenas o caminho local antes de '|'.
        $pipeIndex = $withoutPrefix.IndexOf('|')
        if ($pipeIndex -ge 0) {
            $withoutPrefix = $withoutPrefix.Substring(0, $pipeIndex)
        }

        # Divide caminhos aninhados do Defender (ex.: pacote.zip->ControleEstoqueML.exe ou exe->(PYZ)).
        $segments = $withoutPrefix -split '->'
        foreach ($segment in $segments) {
            $cleaned = $segment.Trim().Trim('"', "'")
            if ([string]::IsNullOrWhiteSpace($cleaned)) {
                continue
            }

            # Evita confundir uma pasta chamada ControleEstoqueML.exe\ com o arquivo executável.
            if ($cleaned.EndsWith('\') -or $cleaned.EndsWith('/')) {
                continue
            }

            $lastSlash = $cleaned.LastIndexOfAny([char[]]@('\', '/'))
            if ($lastSlash -ge 0) {
                $leaf = $cleaned.Substring($lastSlash + 1)
            }
            else {
                $leaf = $cleaned
            }

            if ($leaf -ieq $TargetName) {
                return $true
            }
        }
    }

    return $false
}

function Get-MatchSources {
    param(
        [AllowNull()]
        [object]$Detection,

        [Parameter(Mandatory = $true)]
        [string]$TargetName
    )

    $sources = New-Object System.Collections.Generic.List[string]

    $resources = Get-ObjectPropertyValue -InputObject $Detection -Name 'Resources'
    if ($null -ne $resources) {
        foreach ($resource in @($resources)) {
            if ($null -ne $resource -and (Test-ExactExecutableMatch -Candidate ([string]$resource) -TargetName $TargetName)) {
                $sources.Add('Resources')
                break
            }
        }
    }

    $processName = Get-ObjectPropertyValue -InputObject $Detection -Name 'ProcessName'
    if ($null -ne $processName -and (Test-ExactExecutableMatch -Candidate ([string]$processName) -TargetName $TargetName)) {
        $sources.Add('ProcessName')
    }

    return @($sources)
}

function Get-DefenderThreatDetections {
    $cmd = Get-Command -Name 'Get-MpThreatDetection' -ErrorAction SilentlyContinue
    if ($null -eq $cmd) {
        return [PSCustomObject]@{
            Available    = $false
            ErrorMessage = 'Cmdlet Get-MpThreatDetection não disponível neste ambiente (requer Windows com Microsoft Defender).'
            Detections   = @()
        }
    }

    try {
        $raw = Get-MpThreatDetection -ErrorAction Stop
        $items = @($raw | Where-Object { $null -ne $_ })
        return [PSCustomObject]@{
            Available    = $true
            ErrorMessage = $null
            Detections   = $items
        }
    }
    catch {
        return [PSCustomObject]@{
            Available    = $false
            ErrorMessage = (Format-SafeError -ErrorRecord $_)
            Detections   = @()
        }
    }
}

function Get-DefenderThreatCatalog {
    $cmd = Get-Command -Name 'Get-MpThreat' -ErrorAction SilentlyContinue
    if ($null -eq $cmd) {
        return [PSCustomObject]@{
            Available    = $false
            ErrorMessage = 'Cmdlet Get-MpThreat não disponível neste ambiente.'
            ThreatsById  = @{}
            Threats      = @()
        }
    }

    try {
        $raw = Get-MpThreat -ErrorAction Stop
        $items = @($raw | Where-Object { $null -ne $_ })
        $byId = @{}

        foreach ($threat in $items) {
            $idValue = Get-ObjectPropertyValue -InputObject $threat -Name 'ThreatID'
            if ($null -eq $idValue -or [string]::IsNullOrWhiteSpace([string]$idValue)) {
                continue
            }

            $idKey = ([string]$idValue).Trim()
            $nameValue = Get-ObjectPropertyValue -InputObject $threat -Name 'ThreatName'
            $nameText = if ($null -ne $nameValue) { [string]$nameValue } else { '' }

            if (-not $byId.ContainsKey($idKey)) {
                $byId[$idKey] = $nameText
            }
            elseif ([string]::IsNullOrWhiteSpace($byId[$idKey]) -and -not [string]::IsNullOrWhiteSpace($nameText)) {
                $byId[$idKey] = $nameText
            }
        }

        return [PSCustomObject]@{
            Available    = $true
            ErrorMessage = $null
            ThreatsById  = $byId
            Threats      = $items
        }
    }
    catch {
        return [PSCustomObject]@{
            Available    = $false
            ErrorMessage = (Format-SafeError -ErrorRecord $_)
            ThreatsById  = @{}
            Threats      = @()
        }
    }
}

Write-Output 'Diagnóstico somente leitura do Microsoft Defender - CEML'
Write-Output ('Arquivo alvo: {0} (correspondência exata; caminhos pessoais omitidos)' -f $TargetFileName)
Write-Output ''

$detectionResult = Get-DefenderThreatDetections
if (-not $detectionResult.Available) {
    Write-Output 'Status: CONSULTA_INDISPONIVEL'
    Write-Output ('Motivo: {0}' -f $detectionResult.ErrorMessage)
    Write-Output 'Observação: este script requer Windows PowerShell 5.1 no Windows com o provedor do Microsoft Defender acessível.'
    Write-Output 'Se você estiver no Windows em um ambiente restrito, tente executar como Administrador (sem desativar proteções).'
    exit 2
}

$catalogResult = Get-DefenderThreatCatalog

$matchedRecords = New-Object System.Collections.Generic.List[object]
$matchedThreatIds = @{}

foreach ($detection in $detectionResult.Detections) {
    $sources = @(Get-MatchSources -Detection $detection -TargetName $TargetFileName)
    if ($sources.Count -eq 0) {
        continue
    }

    $threatIdValue = Get-ObjectPropertyValue -InputObject $detection -Name 'ThreatID'
    $threatIdKey = if ($null -ne $threatIdValue -and -not [string]::IsNullOrWhiteSpace([string]$threatIdValue)) {
        ([string]$threatIdValue).Trim()
    }
    else {
        ''
    }

    if (-not [string]::IsNullOrWhiteSpace($threatIdKey)) {
        $matchedThreatIds[$threatIdKey] = $true
    }

    $threatName = 'Indisponível (não encontrado em Get-MpThreat)'
    if (-not $catalogResult.Available) {
        $threatName = 'Indisponível (Get-MpThreat indisponível)'
    }
    elseif (-not [string]::IsNullOrWhiteSpace($threatIdKey) -and $catalogResult.ThreatsById.ContainsKey($threatIdKey)) {
        $mappedName = $catalogResult.ThreatsById[$threatIdKey]
        if (-not [string]::IsNullOrWhiteSpace($mappedName)) {
            $threatName = $mappedName
        }
        else {
            $threatName = 'Indisponível (ThreatName vazio)'
        }
    }

    $dateInfo = Format-DetectionDate `
        -PrimaryDate (Get-ObjectPropertyValue -InputObject $detection -Name 'InitialDetectionTime') `
        -FallbackDate (Get-ObjectPropertyValue -InputObject $detection -Name 'LastThreatStatusChangeTime')

    $matchedRecords.Add([PSCustomObject]@{
        Date     = $dateInfo.Display
        SortDate = $dateInfo.SortDate
        Name     = $threatName
        ThreatID = if (-not [string]::IsNullOrWhiteSpace($threatIdKey)) { $threatIdKey } else { 'Indisponível' }
        Action   = (Format-ActionSummary -Detection $detection)
        Source   = ('Get-MpThreatDetection ({0})' -f ($sources -join ', '))
    })
}

# Verificação complementar: caso um ThreatID apareça apenas em Get-MpThreat.Resources
# (sem registro correspondente em Get-MpThreatDetection).
if ($catalogResult.Available) {
    foreach ($threat in $catalogResult.Threats) {
        $threatIdValue = Get-ObjectPropertyValue -InputObject $threat -Name 'ThreatID'
        $threatIdKey = if ($null -ne $threatIdValue -and -not [string]::IsNullOrWhiteSpace([string]$threatIdValue)) {
            ([string]$threatIdValue).Trim()
        }
        else {
            ''
        }

        if (-not [string]::IsNullOrWhiteSpace($threatIdKey) -and $matchedThreatIds.ContainsKey($threatIdKey)) {
            continue
        }

        $resources = Get-ObjectPropertyValue -InputObject $threat -Name 'Resources'
        $hasMatch = $false
        if ($null -ne $resources) {
            foreach ($resource in @($resources)) {
                if ($null -ne $resource -and (Test-ExactExecutableMatch -Candidate ([string]$resource) -TargetName $TargetFileName)) {
                    $hasMatch = $true
                    break
                }
            }
        }

        if (-not $hasMatch) {
            continue
        }

        $nameValue = Get-ObjectPropertyValue -InputObject $threat -Name 'ThreatName'
        $threatName = if ($null -ne $nameValue -and -not [string]::IsNullOrWhiteSpace([string]$nameValue)) {
            [string]$nameValue
        }
        else {
            'Indisponível (ThreatName vazio)'
        }

        $matchedRecords.Add([PSCustomObject]@{
            Date     = 'Indisponível'
            SortDate = [datetime]::MinValue
            Name     = $threatName
            ThreatID = if (-not [string]::IsNullOrWhiteSpace($threatIdKey)) { $threatIdKey } else { 'Indisponível' }
            Action   = 'Indisponível'
            Source   = 'Get-MpThreat (Resources)'
        })
    }
}

$totalDetections = @($detectionResult.Detections).Count
$totalCatalog = @($catalogResult.Threats).Count

if ($matchedRecords.Count -gt 0) {
    Write-Output 'Status: DETECCAO_ENCONTRADA'
    Write-Output ('Registros inspecionados em Get-MpThreatDetection: {0}' -f $totalDetections)
    if ($catalogResult.Available) {
        Write-Output ('Registros inspecionados em Get-MpThreat: {0}' -f $totalCatalog)
    }
    else {
        Write-Output ('Aviso: Get-MpThreat indisponível ({0}). Os nomes das ameaças podem não estar disponíveis.' -f $catalogResult.ErrorMessage)
    }
    Write-Output ('Correspondências encontradas para {0}: {1}' -f $TargetFileName, $matchedRecords.Count)
    Write-Output ''

    $sortedMatches = @($matchedRecords | Sort-Object -Property @{ Expression = 'SortDate'; Descending = $true }, @{ Expression = 'ThreatID'; Descending = $false })
    $index = 0
    foreach ($record in $sortedMatches) {
        $index++
        Write-Output ('[{0}]' -f $index)
        Write-Output ('  Data        : {0}' -f $record.Date)
        Write-Output ('  Nome        : {0}' -f $record.Name)
        Write-Output ('  ThreatID    : {0}' -f $record.ThreatID)
        Write-Output ('  Ação        : {0}' -f $record.Action)
        Write-Output ('  Origem      : {0}' -f $record.Source)
        Write-Output ''
    }

    Write-Output 'Orientação: não desative o Microsoft Defender. Confira o SHA-256 oficial da release antes de reportar um possível falso positivo à Microsoft.'
    exit 1
}

Write-Output 'Status: SEM_CORRESPONDENCIAS'
Write-Output ('Registros inspecionados em Get-MpThreatDetection: {0}' -f $totalDetections)
if ($catalogResult.Available) {
    Write-Output ('Registros inspecionados em Get-MpThreat: {0}' -f $totalCatalog)
}
else {
    Write-Output ('Aviso: Get-MpThreat indisponível ({0}). Não foi possível complementar a consulta com o catálogo de ameaças.' -f $catalogResult.ErrorMessage)
}
Write-Output ('Nenhuma detecção exata para {0} foi encontrada no histórico local consultado.' -f $TargetFileName)
Write-Output 'Observação: ausência de correspondência também pode ocorrer se o bloqueio veio do SmartScreen, política de aplicativos, antivírus de terceiros, histórico limpo/expirado ou falta de permissão.'
exit 0
