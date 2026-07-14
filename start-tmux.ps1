[CmdletBinding()]
param(
    [string]$Session = "wf1000xm6-live",
    [string]$Distribution = ""
)

$ErrorActionPreference = "Stop"
$distributionArgs = if ($Distribution) { @("-d", $Distribution) } else { @() }
$portableRoot = $PSScriptRoot.Replace("\", "/")
$translatedRoot = & wsl.exe @distributionArgs -- wslpath -u $portableRoot
if ($LASTEXITCODE -ne 0 -or -not $translatedRoot) {
    throw "Could not translate the workspace path for WSL."
}
$wslRoot = ([string]$translatedRoot).Trim()

& wsl.exe @distributionArgs -- bash "$wslRoot/scripts/wsl/start-tmux.sh" $Session
exit $LASTEXITCODE
