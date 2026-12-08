# Export the team's application into eval/.build/ (never edits services/).
#   .build/main     pristine snapshot of $Ref      -> mode "main"
#   .build/cascade  $Ref + overlay patch           -> modes A, B, C
#   .build/final    pristine snapshot of $Final    -> mode "final" (only with -Final <ref>)
# The default $Ref is the version the committed results were measured on.
param([string]$Ref = "056393f", [string]$Final = "")
$ErrorActionPreference = "Stop"
$eval = $PSScriptRoot
$repo = Split-Path $eval -Parent
$build = Join-Path $eval ".build"

function Export-Services([string]$From, [string]$Variant) {
    $target = Join-Path $build $Variant
    New-Item -ItemType Directory -Force $target | Out-Null
    $tar = Join-Path $build "app.tar"
    git -C $repo -c core.autocrlf=false archive --format=tar -o $tar $From services
    if ($LASTEXITCODE -ne 0) { throw "git archive $From failed" }
    # Windows' own tar: GNU tar (Git Bash PATH) reads "C:\..." as a remote host.
    & (Join-Path $env:SystemRoot "System32\tar.exe") -xf $tar -C $target
    if ($LASTEXITCODE -ne 0) { throw "tar failed" }
    Remove-Item $tar
}

if (Test-Path $build) { Remove-Item -Recurse -Force $build }
Export-Services $Ref "main"
Export-Services $Ref "cascade"

$patch = Join-Path $eval "overlay\cascade.patch"
if (-not (Test-Path $patch)) { throw "overlay/cascade.patch missing: modes A/B/C would equal main" }
# A throwaway repo keeps "git apply" from resolving paths against the real one.
$target = Join-Path $build "cascade"
git -C $target init -q
git -C $target -c core.autocrlf=false apply --whitespace=nowarn $patch
if ($LASTEXITCODE -ne 0) { throw "overlay patch did not apply" }
Remove-Item -Recurse -Force (Join-Path $target ".git")
Set-Content -Encoding ascii (Join-Path $build "REF") $Ref
Write-Output "prepared $Ref"

if ($Final) {
    $sha = git -C $repo rev-parse --verify "$Final^{commit}"
    if ($LASTEXITCODE -ne 0) { throw "unknown ref $Final" }
    Export-Services $sha "final"
    Set-Content -Encoding ascii (Join-Path $build "FINAL_REF") $sha
    $guarded = @(git -C $repo show "${sha}:compose.yaml" | Select-String 'CASCADE_GUARDS:\s*"1"').Count
    if ($guarded -ne 3) {
        Write-Warning "compose.yaml at $Final sets CASCADE_GUARDS=1 for $guarded of 3 services; mode 'final' turns guards on regardless"
    }
    Write-Output "prepared final $sha"
}
