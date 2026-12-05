[CmdletBinding()]
param(
    [switch]$CheckOnly,
    [switch]$Worker,
    [switch]$InstallOllama,
    [switch]$InstallVision,
    [switch]$InstallLlamaCpp,
    [switch]$InstallLlamaVision,
    [switch]$InstallOmniVoice,
    [switch]$NoShortcut,
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'Programs\Victorique'),
    [string]$LogPath
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$webViewId = '{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
$packages = 'import fastapi, uvicorn, httpx, webview, PIL, sounddevice, av, win32crypt, numpy'
$pythonProbe = 'import struct, sys; assert struct.calcsize(chr(80))==8 and sys.version_info[:2] >= (3,12); print(sys.executable)'

function Write-Step([string]$Text) {
    if ($LogPath) { Add-Content -LiteralPath $LogPath -Value $Text -Encoding UTF8 }
    else { Write-Output $Text }
}

function Test-WebView {
    foreach ($key in @(
        "HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\$webViewId",
        "HKLM:\SOFTWARE\Microsoft\EdgeUpdate\Clients\$webViewId",
        "HKCU:\SOFTWARE\Microsoft\EdgeUpdate\Clients\$webViewId"
    )) {
        $entry = Get-ItemProperty -LiteralPath $key -Name pv -ErrorAction SilentlyContinue
        if ($entry -and $entry.pv -and $entry.pv -ne '0.0.0.0') { return $true }
    }
    return $false
}

function Find-Ollama {
    $command = Get-Command ollama.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($command) { return $command.Source }
    $candidate = Join-Path $env:LOCALAPPDATA 'Programs\Ollama\ollama.exe'
    if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
}

function Test-Python([string]$Executable, [string[]]$Prefix = @()) {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $result = & $Executable @Prefix -c $pythonProbe 2>$null
        if ($LASTEXITCODE -eq 0 -and $result -and (Test-Path -LiteralPath $result -PathType Leaf)) { return $result }
    } finally { $ErrorActionPreference = $previous }
}

function Install-VisionModel([string]$Ollama) {
    $previousHost = $env:OLLAMA_HOST
    $env:OLLAMA_HOST = '127.0.0.1:11434'
    $url = 'http://127.0.0.1:11434'
    try {
        try { [void](Invoke-RestMethod "$url/api/version" -TimeoutSec 2) }
        catch {
            Write-Step 'Iniciando o Ollama local…'
            Start-Process -FilePath $Ollama -ArgumentList 'serve' -WindowStyle Hidden
        }
        $ready = $false
        for ($i = 0; $i -lt 15; $i++) {
            try {
                $version = Invoke-RestMethod "$url/api/version" -TimeoutSec 2
                if ($version.version) { $ready = $true; break }
            } catch { Start-Sleep -Milliseconds 400 }
        }
        if (-not $ready) { throw 'O Ollama local não respondeu. Abra o Ollama e tente novamente.' }
        $body = @{model='qwen3.5:4b'} | ConvertTo-Json -Compress
        $model = $null
        try { $model = Invoke-RestMethod "$url/api/show" -Method Post -ContentType 'application/json' -Body $body -TimeoutSec 5 }
        catch {
            if (-not $_.Exception.Response -or [int]$_.Exception.Response.StatusCode -ne 404) { throw }
        }
        if (-not $model) {
            Write-Step 'Baixando o modelo visual Qwen 3.5 4B. O download ocupa vários GB e pode demorar…'
            Invoke-SetupCommand $Ollama @('pull','qwen3.5:4b')
            $model = Invoke-RestMethod "$url/api/show" -Method Post -ContentType 'application/json' -Body $body -TimeoutSec 8
        }
        if ($model.capabilities -notcontains 'vision') {
            throw 'O Ollama não confirmou suporte a imagens para qwen3.5:4b. Atualize o Ollama e verifique novamente.'
        }
        Write-Step 'Modelo visual disponível. Selecione Local · Ollama e qwen3.5:4b na Victorique.'
    } finally { $env:OLLAMA_HOST = $previousHost }
}

function Install-LlamaCpp([string]$Folder) {
    $target = Join-Path $Folder 'data\llama.cpp'
    $binary = Join-Path $target 'llama-server.exe'
    if (Test-Path -LiteralPath $binary -PathType Leaf) {
        Write-Step 'llama.cpp já disponível. A instalação existente será usada.'
        return
    }
    $release = 'b13016'
    $asset = "llama-$release-bin-win-cpu-x64.zip"
    $sha256 = '7e207a3cc9308f053f217bbf8b4f073625cff47bc48a54e6cf1132afb2a892aa'
    $tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\')
    $stage = Join-Path $tempRoot ('victorique-llama-' + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $stage | Out-Null
    try {
        $zip = Join-Path $stage $asset
        $extracted = Join-Path $stage 'payload'
        Write-Step "Baixando llama.cpp $release para Windows x64 (CPU)…"
        Invoke-WebRequest -UseBasicParsing -TimeoutSec 240 -Uri "https://github.com/ggml-org/llama.cpp/releases/download/$release/$asset" -OutFile $zip
        if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ine $sha256) {
            throw 'O arquivo do llama.cpp não corresponde ao SHA-256 esperado.'
        }
        Expand-Archive -LiteralPath $zip -DestinationPath $extracted
        $found = @(Get-ChildItem -LiteralPath $extracted -Filter 'llama-server.exe' -Recurse -File)
        if ($found.Count -ne 1) { throw 'O pacote oficial não contém o executável esperado.' }
        try {
            Invoke-SetupCommand $found[0].FullName @('--version')
        } catch {
            throw 'O llama-server não iniciou. Confira os requisitos de CPU e o Microsoft Visual C++ Redistributable x64.'
        }
        New-Item -ItemType Directory -Path $target -Force | Out-Null
        foreach ($file in Get-ChildItem -LiteralPath $found[0].DirectoryName -File) {
            if ($file.Name -ne 'llama-server.exe') { Copy-Item -LiteralPath $file.FullName -Destination $target -Force }
        }
        # Publish the entry point after its DLLs are present.
        Copy-Item -LiteralPath $found[0].FullName -Destination $binary -Force
        Write-Step 'llama.cpp pronto. Para usar, selecione o servidor e configure um modelo GGUF.'
    } finally {
        $resolved = (Resolve-Path -LiteralPath $stage -ErrorAction SilentlyContinue).Path
        if ($resolved -and [IO.Path]::GetDirectoryName($resolved) -ieq $tempRoot -and
                [IO.Path]::GetFileName($resolved) -match '^victorique-llama-[0-9a-f]{32}$') {
            Remove-Item -LiteralPath $resolved -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

function Find-Python {
    $launcher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($launcher) {
        foreach ($version in @('-3.13-64', '-3.12-64')) {
            $found = Test-Python $launcher.Source @($version)
            if ($found) { return $found }
        }
    }
    foreach ($version in @('Python313', 'Python312')) {
        $path = Join-Path $env:LOCALAPPDATA "Programs\Python\$version\python.exe"
        if (Test-Path -LiteralPath $path -PathType Leaf) {
            $found = Test-Python $path
            if ($found) { return $found }
        }
    }
}

function Find-Venv([string]$Folder) {
    $path = Join-Path $Folder '.venv\Scripts\python.exe'
    if ((Test-Path -LiteralPath $path -PathType Leaf) -and (Test-Python $path)) { return $path }
}

function Invoke-SetupCommand([string]$Executable, [string[]]$Arguments) {
    $result = Start-Process -FilePath $Executable -ArgumentList $Arguments -WindowStyle Hidden -Wait -PassThru
    if ($result.ExitCode -ne 0) { throw "Falha em $(Split-Path -Leaf $Executable) (código $($result.ExitCode))." }
}

function Install-Package([string]$Id) {
    $winget = Get-Command winget.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $winget) { throw "O WinGet não está disponível. Instale $Id manualmente pelo README e volte ao assistente." }
    Write-Step "Instalando $Id pelo WinGet…"
    Invoke-SetupCommand $winget.Source @('install','--id',$Id,'--exact','--source','winget',
        '--accept-source-agreements','--accept-package-agreements','--disable-interactivity')
}

function Write-Checks([string]$Folder) {
    $venv = Find-Venv $Folder
    if (-not $venv) { $python = Find-Python }
    Write-Step "Pasta de instalação: $Folder"
    Write-Step $(if ($python -or $venv) { 'Python de 64 bits: encontrado.' } else { 'Python 3.12 ou 3.13 de 64 bits: pendente.' })
    Write-Step $(if (Get-Command winget.exe -ErrorAction SilentlyContinue) { 'WinGet: disponível.' } else { 'WinGet: ausente. Use o README para instalar componentes manualmente.' })
    Write-Step $(if (Test-WebView) { 'WebView2: encontrado.' } else { 'WebView2: pendente para a janela desktop.' })
    Write-Step $(if (Find-Ollama) { 'Ollama (opcional): encontrado.' } else { 'Ollama (opcional): ausente.' })
    if ($venv) {
        $previous = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            & $venv -c $packages 2>$null
            Write-Step $(if ($LASTEXITCODE -eq 0) { 'Bibliotecas principais: importadas com sucesso.' } else { 'Bibliotecas principais: instalação ou reparo necessário.' })
            $requirements = Join-Path $root 'requirements.txt'
            $declared = & $venv -m pip install --dry-run --no-index --disable-pip-version-check -r $requirements 2>&1
            if ($LASTEXITCODE -ne 0) {
                Write-Step 'Há dependências declaradas pendentes. Use Instalar / reparar.'
                foreach ($line in $declared) {
                    if ([string]$line -match 'ERROR:') { Write-Step ([string]$line) }
                }
            } else { Write-Step 'Dependências declaradas: encontradas.' }
            $issues = & $venv -m pip check 2>$null
            if ($LASTEXITCODE -ne 0) {
                foreach ($issue in $issues) { Write-Step $issue }
            }
        } finally { $ErrorActionPreference = $previous }
    } else { Write-Step 'Ambiente virtual da Victorique: pendente.' }
    $llama = (Test-Path -LiteralPath (Join-Path $Folder 'data\llama.cpp\llama-server.exe')) -or
        (Test-Path -LiteralPath (Join-Path $env:USERPROFILE 'llama.cpp\llama-server.exe'))
    Write-Step $(if ($llama) { 'llama.cpp (opcional): encontrado.' } else { 'llama.cpp (opcional): ausente.' })
    Write-Step 'Configure modelos, voz e reconhecimento dentro da Victorique.'
}

function Install-Victorique([string]$Folder) {
    if ($Folder -notmatch '^[A-Za-z]:[\\/]' -or $Folder.Contains('"')) { throw 'Escolha uma pasta local com caminho absoluto.' }
    $Folder = [IO.Path]::GetFullPath($Folder)
    if ($Folder -eq [IO.Path]::GetPathRoot($Folder)) { throw 'Escolha uma subpasta para a Victorique.' }
    $isSource = $Folder.TrimEnd('\') -ieq $root.TrimEnd('\')
    if (-not $isSource -and $Folder.StartsWith($root.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Escolha um destino fora da pasta deste pacote para evitar copiar a instalação para dentro dela mesma.'
    }
    if ((Test-Path -LiteralPath $Folder) -and -not $isSource -and
            -not (Test-Path -LiteralPath (Join-Path $Folder '.victorique-install') -PathType Leaf) -and
            (Get-ChildItem -LiteralPath $Folder -Force | Select-Object -First 1)) {
        throw 'A pasta já tem arquivos. Escolha uma pasta vazia ou a instalação criada por este assistente.'
    }

    $venv = Find-Venv $Folder
    if (-not $venv) {
        $python = Find-Python
        if (-not $python) {
            Install-Package 'Python.Python.3.13'
            $python = Find-Python
            if (-not $python) { throw 'O Python ainda não foi localizado. Feche e abra o instalador para atualizar o PATH.' }
        }
    }
    if (-not (Test-WebView)) {
        Install-Package 'Microsoft.EdgeWebView2Runtime'
        if (-not (Test-WebView)) { throw 'O registro do WebView2 ainda não foi encontrado. Execute a verificação novamente.' }
    }
    if (($InstallOllama -or $InstallVision) -and -not (Find-Ollama)) { Install-Package 'Ollama.Ollama' }

    if (-not (Test-Path -LiteralPath $Folder)) { New-Item -ItemType Directory -Path $Folder | Out-Null }
    if (-not $isSource) {
        Write-Step 'Copiando o aplicativo…'
        New-Item -ItemType File -Path (Join-Path $Folder '.victorique-install') -Force | Out-Null
        foreach ($name in @('run.py','run.bat','README.md','requirements.txt','Instalar.bat')) {
            Copy-Item -LiteralPath (Join-Path $root $name) -Destination $Folder -Force
        }
        foreach ($name in @('app','scripts','docs')) {
            foreach ($file in Get-ChildItem -LiteralPath (Join-Path $root $name) -File -Recurse) {
                $relative = $file.FullName.Substring($root.Length + 1)
                if ($relative -match '(^|\\)(__pycache__|\.git|data)(\\|$)' -or
                    $file.Extension -in @('.pyc','.exe','.dll','.gguf','.db','.log','.wav') -or
                    $file.Name.StartsWith('.')) { continue }
                $destination = Join-Path $Folder $relative
                New-Item -ItemType Directory -Path (Split-Path -Parent $destination) -Force | Out-Null
                Copy-Item -LiteralPath $file.FullName -Destination $destination -Force
            }
        }
    }
    if (-not $venv) {
        Write-Step 'Criando o ambiente Python da Victorique…'
        Invoke-SetupCommand $python @('-m','venv',('"' + (Join-Path $Folder '.venv') + '"'))
        $venv = Find-Venv $Folder
        if (-not $venv) { throw 'O ambiente virtual não passou na verificação.' }
    }
    Write-Step 'Instalando as bibliotecas. Esta etapa pode demorar…'
    $requirements = Join-Path $Folder 'requirements.txt'
    $pipLog = if ($LogPath) { "$LogPath.pip" } else { Join-Path $env:TEMP 'victorique-pip.log' }
    try {
        Invoke-SetupCommand $venv @('-m','pip','install','--disable-pip-version-check','--log',
            ('"' + $pipLog + '"'),'-r',('"' + $requirements + '"'))
    } catch { throw "$($_.Exception.Message) Detalhes da instalação das bibliotecas em $pipLog" }
    & $venv -c $packages
    if ($LASTEXITCODE -ne 0) { throw 'Uma biblioteca principal não pôde ser importada.' }
    & $venv -m pip check
    if ($LASTEXITCODE -ne 0) { throw 'O pip detectou dependências incompatíveis.' }

    $programs = [Environment]::GetFolderPath('Programs')
    if ($programs -and -not $NoShortcut) {
        $shell = New-Object -ComObject WScript.Shell
        $shortcut = $shell.CreateShortcut((Join-Path $programs 'Victorique.lnk'))
        $shortcut.TargetPath = Join-Path $Folder '.venv\Scripts\pythonw.exe'
        $shortcut.Arguments = '"' + (Join-Path $Folder 'scripts\victorique_launcher.py') + '"'
        $shortcut.WorkingDirectory = $Folder
        $shortcut.IconLocation = (Join-Path $Folder 'app\ui\img\victorique.ico') + ',0'
        $shortcut.Save()
    }
    if ($InstallLlamaCpp -or $InstallLlamaVision) { Install-LlamaCpp $Folder }
    if ($InstallLlamaVision) {
        Write-Step 'Preparando a visão no llama.cpp. Se o GGUF ainda não estiver instalado, o download total passa de 6 GB…'
        $visionSetup = Join-Path $Folder 'scripts\setup_llama_vision.py'
        Invoke-SetupCommand $venv @(('"' + $visionSetup + '"'))
        Write-Step 'Visão do Qwen 3.5 9B disponível no llama.cpp. Configurações manuais no .env mantêm prioridade.'
    }
    if ($InstallOmniVoice) {
        Write-Step 'Preparando o OmniVoice. O instalador baixa o motor portátil e os pesos que faltarem…'
        $voiceSetup = Join-Path $Folder 'scripts\setup_omnivoice.py'
        Invoke-SetupCommand $venv @(('"' + $voiceSetup + '"'))
        Write-Step 'Componentes do OmniVoice prontos. Selecione ou crie um perfil na área de voz.'
    }
    if ($InstallVision) {
        $ollamaExe = Find-Ollama
        if (-not $ollamaExe) { throw 'O Ollama não foi localizado. Reabra o instalador para atualizar o PATH.' }
        Install-VisionModel $ollamaExe
    }
    Write-Step 'Instalação concluída. Abra a Victorique pelo menu Iniciar ou pelo botão abaixo.'
}

if ($CheckOnly -or $Worker) {
    try {
        if ($CheckOnly) { Write-Checks $InstallDir }
        else { Install-Victorique $InstallDir }
        exit 0
    } catch {
        Write-Step "Erro: $($_.Exception.Message)"
        exit 1
    }
}

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[Windows.Forms.Application]::EnableVisualStyles()
$form = New-Object Windows.Forms.Form
$form.Text = 'Instalar Victorique'
$form.StartPosition = 'CenterScreen'
$form.ClientSize = New-Object Drawing.Size(640, 536)
$form.FormBorderStyle = 'FixedDialog'
$form.MaximizeBox = $false
$intro = New-Object Windows.Forms.Label
$intro.SetBounds(18, 17, 602, 42)
$intro.Text = "Instale ou repare a Victorique neste computador." + [Environment]::NewLine +
    "O assistente verifica Python e WebView2 antes de instalar as bibliotecas."
$location = New-Object Windows.Forms.TextBox
$location.SetBounds(18, 66, 514, 26)
$location.Text = $InstallDir
$browse = New-Object Windows.Forms.Button
$browse.SetBounds(540, 63, 82, 27)
$browse.Text = 'Procurar…'
$ollama = New-Object Windows.Forms.CheckBox
$ollama.SetBounds(18, 103, 590, 24)
$ollama.Text = 'Instalar Ollama para usar um motor local (opcional)'
$vision = New-Object Windows.Forms.CheckBox
$vision.SetBounds(18, 129, 590, 24)
$vision.Text = 'Baixar modelo visual Qwen 3.5 4B (opcional, vários GB; requer Ollama)'
$llamaCpp = New-Object Windows.Forms.CheckBox
$llamaCpp.SetBounds(18, 155, 590, 24)
$llamaCpp.Text = 'Instalar llama.cpp para CPU (opcional, modelo GGUF separado)'
$llamaVision = New-Object Windows.Forms.CheckBox
$llamaVision.SetBounds(18, 181, 590, 24)
$llamaVision.Text = 'Instalar visão no llama.cpp (Qwen 3.5 9B e projetor, até 6,5 GB)'
$omni = New-Object Windows.Forms.CheckBox
$omni.SetBounds(18, 207, 590, 24)
$omni.Text = 'Instalar OmniVoice e seus pesos (opcional)'
$logBox = New-Object Windows.Forms.TextBox
$logBox.SetBounds(18, 242, 604, 231)
$logBox.Multiline = $true
$logBox.ReadOnly = $true
$logBox.ScrollBars = 'Vertical'
$check = New-Object Windows.Forms.Button
$check.Text = 'Verificar'
$check.SetBounds(18, 492, 110, 30)
$install = New-Object Windows.Forms.Button
$install.Text = 'Instalar / reparar'
$install.SetBounds(139, 492, 145, 30)
$launch = New-Object Windows.Forms.Button
$launch.Text = 'Abrir Victorique'
$launch.SetBounds(468, 492, 154, 30)
$launch.Enabled = $false
$form.Controls.AddRange(@($intro, $location, $browse, $ollama, $vision, $llamaCpp, $llamaVision, $omni, $logBox, $check, $install, $launch))

$browse.Add_Click({
    $dialog = New-Object Windows.Forms.FolderBrowserDialog
    $dialog.Description = 'Escolha uma pasta vazia para a Victorique.'
    try {
        if ($dialog.ShowDialog($form) -eq 'OK') { $location.Text = $dialog.SelectedPath }
    } finally { $dialog.Dispose() }
})
$timer = New-Object Windows.Forms.Timer
$timer.Interval = 350
$script:task = $null
$script:taskLog = $null
$script:mode = ''
$setupScript = $PSCommandPath
$timer.Add_Tick({
    if (Test-Path -LiteralPath $script:taskLog) {
        $content = Get-Content -LiteralPath $script:taskLog -Raw -Encoding UTF8
        if ($logBox.Text -ne $content) {
            $logBox.Text = $content
            $logBox.SelectionStart = $logBox.TextLength
            $logBox.ScrollToCaret()
        }
    }
    if (-not $script:task.HasExited) { return }
    $timer.Stop()
    $install.Enabled = $check.Enabled = $browse.Enabled = $location.Enabled = $ollama.Enabled = $vision.Enabled = $llamaCpp.Enabled = $llamaVision.Enabled = $omni.Enabled = $true
    $launch.Enabled = ($script:mode -eq 'Worker' -and $script:task.ExitCode -eq 0)
    if (-not $launch.Enabled -and $script:mode -eq 'CheckOnly') {
        $launch.Enabled = (Test-Path -LiteralPath (Join-Path $location.Text '.venv\Scripts\pythonw.exe'))
    }
    if ($script:task.ExitCode -ne 0 -and -not (Test-Path -LiteralPath $script:taskLog)) {
        $logBox.Text = "Falha ao iniciar o assistente. Código $($script:task.ExitCode)."
    }
    $script:task.Dispose()
    $script:task = $null
})
$begin = {
    param([string]$Mode)
    if ($location.Text -notmatch '^[A-Za-z]:[\\/]' -or $location.Text.Contains('"')) {
        $logBox.Text = 'Escolha um caminho local absoluto.'
        return
    }
    $script:mode = $Mode
    $script:taskLog = Join-Path ([IO.Path]::GetTempPath()) ("victorique-setup-" + [Guid]::NewGuid().ToString('N') + '.log')
    $logBox.Text = 'Verificando o computador…'
    $flags = @('-NoLogo','-NoProfile','-ExecutionPolicy','Bypass','-File',('"' + $setupScript + '"'),
        "-$Mode",'-InstallDir',('"' + $location.Text.TrimEnd('\') + '"'),'-LogPath',('"' + $script:taskLog + '"'))
    if ($ollama.Checked) { $flags += '-InstallOllama' }
    if ($vision.Checked) { $flags += '-InstallVision' }
    if ($llamaCpp.Checked) { $flags += '-InstallLlamaCpp' }
    if ($llamaVision.Checked) { $flags += '-InstallLlamaVision' }
    if ($omni.Checked) { $flags += '-InstallOmniVoice' }
    if ($NoShortcut) { $flags += '-NoShortcut' }
    try {
        $script:task = Start-Process -FilePath (Join-Path $PSHOME 'powershell.exe') -ArgumentList $flags -WindowStyle Hidden -PassThru
        $install.Enabled = $check.Enabled = $browse.Enabled = $location.Enabled = $ollama.Enabled = $vision.Enabled = $llamaCpp.Enabled = $llamaVision.Enabled = $omni.Enabled = $launch.Enabled = $false
        $timer.Start()
    } catch { $logBox.Text = $_.Exception.Message }
}
$check.Add_Click({ & $begin 'CheckOnly' })
$install.Add_Click({ & $begin 'Worker' })
$launch.Add_Click({
    $launcher = Join-Path $location.Text 'scripts\victorique_launcher.py'
    $pythonw = Join-Path $location.Text '.venv\Scripts\pythonw.exe'
    if ((Test-Path -LiteralPath $launcher) -and (Test-Path -LiteralPath $pythonw)) {
        Start-Process -FilePath $pythonw -ArgumentList ('"' + $launcher + '"') -WorkingDirectory $location.Text -WindowStyle Hidden
    }
})
$form.Add_FormClosing({
    param($sender, $event)
    if ($script:task -and -not $script:task.HasExited) { $event.Cancel = $true }
})
$form.Add_Shown({ & $begin 'CheckOnly' })
[void]$form.ShowDialog()
$timer.Dispose()
$form.Dispose()
