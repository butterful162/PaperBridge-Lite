$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$env:DOTNET_CLI_HOME = Join-Path $PSScriptRoot '.dotnet'
$env:DOTNET_CLI_TELEMETRY_OPTOUT = '1'
$env:DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE = '1'
$env:DOTNET_NOLOGO = '1'
dotnet build PaperBridge.G0.csproj -c Release -m:1 --disable-build-servers -p:UseSharedCompilation=false -p:RestoreConfigFile="$PSScriptRoot\NuGet.Config"
if ($LASTEXITCODE) { throw 'Build failed' }
$project = [xml](Get-Content -LiteralPath PaperBridge.G0.csproj -Raw)
$version = $project.Project.PropertyGroup.Version
foreach ($extension in 'dll','exe') {
    $binary = Get-Item -LiteralPath "bin/Release/net10.0-windows/PaperBridge-Lite.$extension"
    if ($binary.VersionInfo.ProductVersion -cne $version) { throw "Version mismatch in $binary" }
}
Write-Output "PaperBridge-Lite · $version"
