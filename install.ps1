[CmdletBinding()]
param(
    [string]$PythonExe,
    [string]$PopplerExe,
    [string]$Wheelhouse,
    [switch]$Warmup,
    [switch]$InstallSkill,
    [string]$SkillsRoot = (Join-Path $HOME '.agents/skills')
)
$ErrorActionPreference = 'Stop'
$lite = Join-Path $PSScriptRoot 'PaperBridge-Lite'
function Invoke-Checked([string]$Exe, [string[]]$Arguments) {
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Command failed with exit code $LASTEXITCODE" }
}
if (-not $PythonExe) {
    $PythonExe = (& py -3.12 -I -c 'import sys; print(sys.executable)')
    if ($LASTEXITCODE -ne 0 -or -not $PythonExe) { throw 'Install CPython 3.12 x64 or pass -PythonExe.' }
}
$PythonExe = (Resolve-Path -LiteralPath $PythonExe).Path
Invoke-Checked $PythonExe @('-I','-c',"import sys, struct, platform; sys.exit(0 if sys.platform == 'win32' and sys.version_info[:2] == (3, 12) and struct.calcsize('P') == 8 and platform.machine().upper() in ('AMD64', 'X86_64') else 2)")
$venv = Join-Path $lite '.venv'
$python = Join-Path $venv 'Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    Invoke-Checked $PythonExe @('-I','-m','venv',$venv)
}
Invoke-Checked $python @('-I','-c',"import pathlib,sys; assert sys.prefix != sys.base_prefix and 'include-system-site-packages = false' in (pathlib.Path(sys.prefix) / 'pyvenv.cfg').read_text(encoding='utf-8').lower()")
$lock = Join-Path $lite 'requirements-win-x64.lock'
$packages = @('-I','-m','pip','--isolated','install','--no-cache-dir','--require-hashes','--only-binary=:all:','-r',$lock)
if ($Wheelhouse) {
    $packages += @('--no-index','--find-links',(Resolve-Path -LiteralPath $Wheelhouse).Path)
} else {
    $packages += @('--index-url','https://pypi.org/simple')
}
Invoke-Checked $python $packages
Invoke-Checked $python @('-I','-m','pip','--isolated','check')
if ($PopplerExe) {
    $config = Join-Path $lite 'local-tools.json'
    $tools = @{}
    if (Test-Path -LiteralPath $config) {
        $previous = Get-Content -LiteralPath $config -Raw | ConvertFrom-Json
        foreach ($property in $previous.PSObject.Properties) { $tools[$property.Name] = $property.Value }
    }
    $tool = Get-Item -LiteralPath $PopplerExe
    if ($tool.PSIsContainer -or $tool.Extension -ne '.exe') { throw 'Provide a native Poppler .exe path.' }
    $tools['pdftoppm_explicit'] = $tool.FullName
    $tools | ConvertTo-Json | Set-Content -LiteralPath $config -Encoding utf8
}
$setup = @('-X','utf8','-B',(Join-Path $lite 'setup_local.py'))
if ($Warmup) { $setup += '--warmup' }
Invoke-Checked $python $setup
if ($InstallSkill) {
    $destination = Join-Path $SkillsRoot 'paperbridge-lite-beta'
    if (Test-Path -LiteralPath $destination) { throw 'The Beta skill already exists. Choose an unused Skill root.' }
    $template = Join-Path $PSScriptRoot 'skills/paperbridge-lite'
    foreach ($name in @('SKILL.md','agents/openai.yaml','scripts/entry.py')) {
        $target = Join-Path $destination $name
        [void][IO.Directory]::CreateDirectory((Split-Path $target))
        Copy-Item -LiteralPath (Join-Path $template $name) -Destination $target
    }
    @{lite = $lite} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $destination 'local.json') -Encoding utf8
}
