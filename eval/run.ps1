# Usage:  .\eval\run.ps1 <main|A|B|C> <up|down|exec ...>
#   .\eval\run.ps1 C up
#   .\eval\run.ps1 C exec python -m harness.demo
# Run .\eval\prepare.ps1 once first.
# No param() block: PowerShell would read "python -m" as an abbreviation of a -Mode parameter.
$Mode, $Action, $Rest = $args
if ($Mode -notin "main", "A", "B", "C" -or $Action -notin "up", "down", "exec") {
    throw "usage: run.ps1 <main|A|B|C> <up|down|exec ...>"
}
$settings = @{
    main = @{ APP = "main";    CASCADE_GUARDS = "0"; MAX_ATTEMPTS = "5" }        # team code as is
    A    = @{ APP = "cascade"; CASCADE_GUARDS = "0"; MAX_ATTEMPTS = "1" }        # one-shot requests
    B    = @{ APP = "cascade"; CASCADE_GUARDS = "0"; MAX_ATTEMPTS = "1000000" }  # persistent retries
    C    = @{ APP = "cascade"; CASCADE_GUARDS = "1"; MAX_ATTEMPTS = "1000000" }  # retries + guards
}[$Mode]
foreach ($key in $settings.Keys) { Set-Item "env:$key" $settings[$key] }
$env:EVAL_MODE = $Mode
$compose = @("compose", "-p", "cascade-eval-$($Mode.ToLower())", "-f", (Join-Path $PSScriptRoot "compose.yaml"))

switch ($Action) {
    "up"   { docker @compose up -d --build --wait; if ($LASTEXITCODE -eq 0) { docker @compose build runner } }
    "down" { docker @compose --profile run down -v --remove-orphans }
    "exec" { docker @compose run --rm runner @Rest }
}
exit $LASTEXITCODE
