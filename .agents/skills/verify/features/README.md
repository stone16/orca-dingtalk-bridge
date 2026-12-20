# `orca-dingtalk-bridge` verification map

This directory is the maintained source for verifying the user-facing CLI behavior of `orca-dingtalk-bridge`. Read this index before running checks, then follow the matching feature file.

## Baseline preconditions

- Initialize a disposable run directory with `python3 -I .agents/skills/verify/scripts/verify.py init --run-dir "$RUN_DIR"`.
- Run `python3 -I .agents/skills/verify/scripts/verify.py doctor --run-dir "$RUN_DIR"` and require `DOCTOR: HEALTHY (11/11 checks passed)`.
- Confirm `orca`, `dws`, and `python3` resolve strictly inside `$RUN_DIR/scratch/bin` with matching ownership tokens and `ORCA_BRIDGE_STATE_DIR` resolves inside `$RUN_DIR/scratch/state`.
- Never run verification against live Orca desktop, live DingTalk/`dws`, or `~/.orca-dingtalk-bridge`.

## Driving conventions

- Drive the real `bridge.py start` and `bridge.py handle` subprocess entry points via `scripts/verify.py`.
- Keep all check assertions intact; never weaken or skip checks to force a green verdict.
- Re-read `bridge-state-<scope>.json` from disk after every state-mutating turn.
- Run `cleanup` after every run (including failed runs) and confirm `$RUN_DIR/evidence/report.json` survives.

## Proof and skip reporting

- A run with 0 executed checks or all checks skipped exits with code `2` and records `UNVERIFIED`.
- Positive checks record command, exit code `0`, stdout, empty stderr, mock call trace, and post-write state re-read.
- Negative checks record exit code `1`, fixed `Bridge error:` stderr text, empty stdout, and zero unintended `orca`/`dws` calls.
- Live DingTalk Stream and live Orca desktop runtime behavior are out of scope for offline verification and must be reported as manual/unverified.

## Feature entry contract

Each feature file starts with an H1 title and one paragraph describing user-visible behavior, followed by four H2 sections in order: `Sub-features`, `How to get to it (user POV)`, `Driving it with verify.py`, and `Gotchas`.

## Features

- [Launcher and allowlist](launcher-and-allowlist.md) covers `bridge.py start`, single-owner DM-only enforcement, plain-shell terminal checks, and `dws` exec flags.
- [Handle relay and chat reuse](handle-relay-and-chat-reuse.md) covers `bridge.py handle` message forwarding, untrusted/privacy prompt wrapping, flag-like message safety, and persisted chat reuse.
- [Timeout, pending, and reset](timeout-pending-and-reset.md) covers wait-budget timeouts, late reply collection without resend, `重置` clearing, stale-chat recovery, and concurrent lock rejection.
