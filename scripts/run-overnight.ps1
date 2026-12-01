<#
Runs Claude Code unattended, one ticket at a time, for ReviewLoop Milestone 1.

  powershell -ExecutionPolicy Bypass -File scripts\run-overnight.ps1
  ... -Mode bypass      no permission checks at all (see docs/05-overnight-run.md)
  ... -From 2 -To 5     run only some tickets
Logs go to logs\ (summary.txt, one file per attempt, permission-denials.txt).
#>
param(
  [ValidateSet("allowlist","bypass")][string]$Mode = "allowlist",
  [int]$From = 1,
  [int]$To = 12,
  [int]$MaxAttempts = 3,
  [int]$TimeoutMinutes = 90
)

$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$logs = Join-Path $root "logs"
New-Item -ItemType Directory -Force $logs | Out-Null
$summary = Join-Path $logs "summary.txt"

function Log($msg) {
  $line = "{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
  Write-Host $line
  Add-Content -Path $summary -Value $line
}

# ---------- preflight: fail fast if anything is missing ----------
$missing = @()
foreach ($c in "git","go","docker","gh","claude") {
  if (-not (Get-Command $c -ErrorAction SilentlyContinue)) { $missing += $c }
}
$py = $null
foreach ($c in "python","py") {
  if (Get-Command $c -ErrorAction SilentlyContinue) {
    & $c --version *> $null
    if ($LASTEXITCODE -eq 0) { $py = $c; break }
  }
}
if (-not $py) { $missing += "python (3.12)" }
if ($missing.Count -gt 0) { Log ("PREFLIGHT FAILED. Missing tools: " + ($missing -join ", ")); exit 1 }

$gv = (go version) -join " "
if ($gv -match "go(\d+)\.(\d+)") {
  if ([int]$Matches[1] -lt 1 -or ([int]$Matches[1] -eq 1 -and [int]$Matches[2] -lt 23)) {
    Log "PREFLIGHT FAILED. Go 1.23 or newer is required, found: $gv"; exit 1
  }
}
docker info *> $null
if ($LASTEXITCODE -ne 0) { Log "PREFLIGHT FAILED. Docker is not running. Start Docker Desktop and rerun."; exit 1 }
gh auth status *> $null
if ($LASTEXITCODE -ne 0) { Log "PREFLIGHT FAILED. gh is not signed in. Run: gh auth login"; exit 1 }
git ls-remote origin *> $null
if ($LASTEXITCODE -ne 0) { Log "PREFLIGHT FAILED. Cannot reach the GitHub remote (network or git credentials)."; exit 1 }
Log "Preflight OK. Go: $gv. Python: $py. Mode: $Mode."

# ---------- tickets ----------
$tickets = @(
  @{n=1;  key="M1-01"; slug="scaffold";        title="Repo scaffold and Docker Compose skeleton"},
  @{n=2;  key="M1-02"; slug="gateway-skeleton"; title="Gateway: health, readiness and webhook endpoint skeleton"},
  @{n=3;  key="M1-03"; slug="hmac";             title="Gateway: HMAC signature verification"},
  @{n=4;  key="M1-04"; slug="filtering";        title="Gateway: event filtering and job mapping"},
  @{n=5;  key="M1-05"; slug="enqueue";          title="Gateway: idempotent enqueue to Redis Streams"},
  @{n=6;  key="M1-06"; slug="worker-loop";      title="Worker: consumer loop, ack, reclaim and dead-letter"},
  @{n=7;  key="M1-07"; slug="diff-fetcher";     title="Worker: diff fetcher with size cap"},
  @{n=8;  key="M1-08"; slug="reviewer";         title="Worker: reviewer interface, stub and Claude implementation"},
  @{n=9;  key="M1-09"; slug="comment-poster";   title="Worker: comment poster with dry-run default"},
  @{n=10; key="M1-10"; slug="smoke-test";       title="End-to-end smoke test and fixtures"},
  @{n=11; key="M1-11"; slug="ci";               title="CI: build and test on every push"},
  @{n=12; key="M1-12"; slug="readme-demo";      title="README run guide and demo"}
)

function Test-Done($key) {
  git fetch origin main -q 2>$null
  $hit = git log origin/main --oneline --grep="^$key"
  return [bool]$hit
}

$results = @()
foreach ($t in $tickets) {
  if ($t.n -lt $From -or $t.n -gt $To) { continue }
  $key = $t.key
  if (Test-Done $key) { Log "$key already on main, skipping."; $results += "$key done (already)"; continue }

  $ok = $false
  for ($attempt = 1; $attempt -le $MaxAttempts; $attempt++) {
    Log "$key attempt $attempt of $MaxAttempts starting."
    git checkout main -q 2>$null
    git pull origin main -q 2>$null

    $extra = ""
    if ($attempt -gt 1) {
      $extra = "A previous attempt did not finish. Inspect git status, git branch, open pull requests (gh pr list) and docs/PROGRESS.md, then continue from where it stopped instead of starting over."
    }
    $branch = "{0}-{1}" -f $key.ToLower(), $t.slug
    $prompt = @"
You are working unattended in the ReviewLoop repo. Nobody can answer questions, so decide and keep going.

Read CLAUDE.md first. Then implement ticket $key ($($t.title)) exactly as written in docs/03-tickets.md, following docs/02-spec.md and the matching section of docs/04-plan-m1.md.

Steps: start from an up-to-date main, create branch $branch, write the tests first, make them pass, run the ticket's done-when check, commit with a message that starts with "${key}:", push the branch, open a pull request with gh, and squash-merge it once the checks pass. Confirm the squash commit is on origin/main. Add a short entry to docs/PROGRESS.md in the same pull request.

Only work on this ticket. If it is already complete on main, verify it and stop. $extra
"@
    $promptFile = Join-Path $logs "$key-prompt.txt"
    Set-Content -Path $promptFile -Value $prompt -Encoding UTF8

    $cliArgs = @("-p", "--output-format", "json")
    if ($Mode -eq "bypass") { $cliArgs += "--dangerously-skip-permissions" } else { $cliArgs += @("--permission-mode", "dontAsk") }

    $job = Start-Job -ScriptBlock {
      param($dir, $pf, $a)
      Set-Location $dir
      Get-Content -Raw $pf | & claude @a 2>&1 | Out-String
    } -ArgumentList $root, $promptFile, $cliArgs

    if (Wait-Job $job -Timeout ($TimeoutMinutes * 60)) { $out = (Receive-Job $job) -join "`n" }
    else { Stop-Job $job; $out = "TIMEOUT after $TimeoutMinutes minutes" }
    Remove-Job $job -Force

    $logFile = Join-Path $logs ("{0}-attempt{1}.json" -f $key, $attempt)
    Set-Content -Path $logFile -Value $out -Encoding UTF8

    try {
      $j = $out | ConvertFrom-Json
      if ($j.permission_denials -and $j.permission_denials.Count -gt 0) {
        Add-Content (Join-Path $logs "permission-denials.txt") ("$key attempt ${attempt}: " + ($j.permission_denials | ConvertTo-Json -Compress -Depth 5))
        Log "$key had $($j.permission_denials.Count) permission denial(s). See logs\permission-denials.txt."
      }
    } catch { }

    if (Test-Done $key) { Log "$key merged to main."; $ok = $true; break }

    if ($out -match "(?i)usage limit|rate limit|limit reached|overloaded|try again later|HTTP 429|status 429") {
      Log "$key hit a usage or rate limit. Waiting 30 minutes before retrying."
      Start-Sleep -Seconds 1800
    } else {
      Log "$key not on main after attempt $attempt."
    }
  }

  if ($ok) { $results += "$key done" }
  else { $results += "$key FAILED"; Log "$key failed after $MaxAttempts attempts. Stopping, because later tickets depend on it."; break }
}

Log ("Finished. Results: " + ($results -join "; "))
