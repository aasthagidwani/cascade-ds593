# Usage:  .\eval\run.ps1 <main|A|B|C|final> <up|down|exec ...>
#   .\eval\run.ps1 C up
#   .\eval\run.ps1 C exec python -m harness.demo
# Run .\eval\prepare.ps1 once first (with -Final <ref> for mode "final").
# No param() block: PowerShell would read "python -m" as an abbreviation of a -Mode parameter.
$Mode, $Action, $Rest = $args
if ($Mode -notin "main", "A", "B", "C", "final" -or $Action -notin "up", "down", "exec") {
    throw "usage: run.ps1 <main|A|B|C|final> <up|down|exec ...>"
}
# Every mode sets every variable: they stay set in the calling PowerShell session.
$w = "/rt/run_worker.py"  # retry loop with the limit below
$settings = @{
    main  = @{ APP = "main";    CASCADE_GUARDS = "0"; MAX_ATTEMPTS = "5";       WORKER = $w }  # pinned team code
    A     = @{ APP = "cascade"; CASCADE_GUARDS = "0"; MAX_ATTEMPTS = "1";       WORKER = $w }  # one-shot requests
    B     = @{ APP = "cascade"; CASCADE_GUARDS = "0"; MAX_ATTEMPTS = "1000000"; WORKER = $w }  # persistent retries
    C     = @{ APP = "cascade"; CASCADE_GUARDS = "1"; MAX_ATTEMPTS = "1000000"; WORKER = $w }  # retries + guards
    final = @{ APP = "final";   CASCADE_GUARDS = "1"; MAX_ATTEMPTS = "5";       WORKER = "/app/worker.py" }
}[$Mode]  # "final" uses the application's own worker and retry limit; MAX_ATTEMPTS is ignored there
if ($Mode -eq "final" -and $Action -eq "up" -and -not (Test-Path (Join-Path $PSScriptRoot ".build\final"))) {
    throw "run .\eval\prepare.ps1 -Final <ref> first"
}
foreach ($key in $settings.Keys) { Set-Item "env:$key" $settings[$key] }
$env:EVAL_MODE = $Mode
$compose = @("compose", "-p", "cascade-eval-$($Mode.ToLower())", "-f", (Join-Path $PSScriptRoot "compose.yaml"))

switch ($Action) {
    "up"   { docker @compose up -d --build --wait; if ($LASTEXITCODE -eq 0) { docker @compose build runner } }
    "down" { docker @compose --profile run down -v --remove-orphans }
    "exec" { docker @compose run --rm runner @Rest }
}
exit $LASTEXITCODE
