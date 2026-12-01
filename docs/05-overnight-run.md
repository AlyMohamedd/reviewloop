# 05 Overnight run

How to let Claude Code build Milestone 1 unattended.

## Install once (Windows)

| Tool | Why | Install |
|---|---|---|
| Git for Windows | version control, Git Bash for Claude Code | already installed |
| GitHub CLI (gh), signed in | pull requests and merges | already installed; check with gh auth status |
| Claude Code, signed in | the agent | see https://code.claude.com/docs/en/setup |
| Go 1.23 or newer | gateway | winget install GoLang.Go |
| Python 3.12 | worker | winget install Python.Python.3.12 |
| Docker Desktop (WSL2 backend), running | Compose and Redis integration tests | winget install Docker.DockerDesktop, then start it once and accept the prompts |

No accounts, API keys or cloud services are needed for Milestone 1. Leave ANTHROPIC_API_KEY and GITHUB_TOKEN empty: the stub reviewer and dry-run mode are the defaults, and tests use mocks. Terraform, kubectl and a cloud account are needed only from Milestone 3.

## Before you go to bed

1. Plug the laptop in. Turn off sleep: powercfg /change standby-timeout-ac 0
2. Pause Windows updates so it does not restart overnight.
3. Docker Desktop is running (the whale icon is steady).
4. Close anything else heavy. Keep the internet connected.
5. Do a short trial first: run the script with -From 1 -To 1 and check logs\permission-denials.txt is empty.

## Run

From the repo folder in PowerShell:

    powershell -ExecutionPolicy Bypass -File scripts\run-overnight.ps1

The script checks all tools first and stops with a clear message if one is missing. It then runs one ticket at a time, retries a failed ticket up to 3 times, waits 30 minutes if it hits a usage limit, and stops if a ticket cannot be completed (later tickets depend on it).

Permission modes: the default uses the allowlist in .claude\settings.local.json and denies everything else, so it can never hang on a prompt. If the trial shows denials you do not want, rerun with -Mode bypass, which skips all permission checks. Use bypass only on a machine and account where you are comfortable with that.

## In the morning

- logs\summary.txt: what ran and what failed.
- docs\PROGRESS.md: what each ticket did and any decisions.
- GitHub: one merged pull request per ticket. Review the diffs.
