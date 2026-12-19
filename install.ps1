[CmdletBinding()]
param(
    [ValidateSet("detect","install","update","check","uninstall")]
    [string]$Action = "install",
    [string[]]$Target = @(),
    [string[]]$SkillsDir = @(),
    [switch]$DryRun,
    [switch]$SplitShared
)
$ErrorActionPreference = "Stop"
$python = (Get-Command python.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
$options = @()
foreach ($item in $Target) {
    foreach ($name in ($item -split ',')) {
        $name = $name.Trim()
        if ($name -notin @('all','shared','codex','cursor','opencode','codebuddy','workbuddy')) {
            throw "Invalid target: $name"
        }
        $options += $name
    }
}
if ($DryRun) { $options += '--dry-run' }
if ($SplitShared) { $options += '--split-shared' }
foreach ($folder in $SkillsDir) {
    $options += @('--skills-dir', $folder)
}
& $python -B -X utf8 (Join-Path $PSScriptRoot 'scripts\install_skill.py') $Action @options
exit $LASTEXITCODE
