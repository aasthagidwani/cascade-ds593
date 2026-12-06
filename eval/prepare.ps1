# Export the team's application at a pinned commit into eval/.build/ (never edits services/).
#   .build/main     pristine snapshot            -> mode "main"
#   .build/cascade  snapshot + overlay patch     -> modes A, B, C
param([string]$Ref = "056393f")
$ErrorActionPreference = "Stop"
$eval = $PSScriptRoot
$repo = Split-Path $eval -Parent
$build = Join-Path $eval ".build"

if (Test-Path $build) { Remove-Item -Recurse -Force $build }
New-Item -ItemType Directory -Force (Join-Path $build "main"), (Join-Path $build "cascade") | Out-Null

$tar = Join-Path $build "app.tar"
git -C $repo -c core.autocrlf=false archive --format=tar -o $tar $Ref services
if ($LASTEXITCODE -ne 0) { throw "git archive failed" }
foreach ($variant in "main", "cascade") {
    # Windows' own tar: GNU tar (Git Bash PATH) reads "C:\..." as a remote host.
    & (Join-Path $env:SystemRoot "System32\tar.exe") -xf $tar -C (Join-Path $build $variant)
    if ($LASTEXITCODE -ne 0) { throw "tar failed" }
}
Remove-Item $tar

$patch = Join-Path $eval "overlay\cascade.patch"
if (Test-Path $patch) {
    # A throwaway repo keeps "git apply" from resolving paths against the real one.
    $target = Join-Path $build "cascade"
    git -C $target init -q
    git -C $target -c core.autocrlf=false apply --whitespace=nowarn $patch
    if ($LASTEXITCODE -ne 0) { throw "overlay patch did not apply" }
    Remove-Item -Recurse -Force (Join-Path $target ".git")
} else {
    Write-Warning "overlay/cascade.patch missing: modes A/B/C would equal main"
}
Set-Content -Encoding ascii (Join-Path $build "REF") $Ref
Write-Output "prepared $Ref"
