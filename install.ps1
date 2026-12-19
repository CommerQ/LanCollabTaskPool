[CmdletBinding()]
param(
    [ValidateSet("install","update","check","uninstall")]
    [string]$Action = "install",
    [ValidateSet("all","shared","workbuddy","codebuddy")]
    [string[]]$Target = @(),
    [string[]]$SkillsDir = @()
)
$ErrorActionPreference = "Stop"
$python = (Get-Command python.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
$options = @($Target)
foreach ($folder in $SkillsDir) {
    $options += @('--skills-dir', $folder)
}
& $python -B -X utf8 (Join-Path $PSScriptRoot 'scripts\install_skill.py') $Action @options
exit $LASTEXITCODE
