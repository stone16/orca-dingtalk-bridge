---
name: verify
description: "Verify stone16/orca-dingtalk-bridge end to end through its real CLI entry points (bridge.py start and bridge.py handle) using isolated synthetic orca/dws mocks, disposable state, and persistent evidence. Use when verifying bridge changes, config/allowlist safeguards, chat reuse, or pending/reset recovery without touching live Orca or DingTalk."
---

# Verify `orca-dingtalk-bridge`

Run isolated, repeatable, real-subprocess verification of `bridge.py start` and `bridge.py handle` against synthetic `orca` and `dws` binaries. This skill proves CLI behavior, DM-only allowlist enforcement, prompt/body conversion, persisted state transitions (write-then-reread), and fail-closed negative paths without connecting to live Orca desktop or DingTalk.

## Scope and safety boundaries

- **Surface:** Local CLI/subprocess bridge (`python3 -I bridge.py start <app-id>` and `python3 -I bridge.py handle <message>`).
- **Isolated mocks only:** Prepend `<run-dir>/scratch/bin` (containing synthetic `orca` and `dws` shims) to `PATH` and point `ORCA_BRIDGE_STATE_DIR` at `<run-dir>/scratch/state`.
- **Forbidden:** Never connect to the user's live Orca runtime or live DingTalk/`dws` service, never send real messages or write real tickets, never read or modify `~/.orca-dingtalk-bridge`, and never use real credentials, staff IDs, private data, paid APIs, deployments, or git push changes.
- **No port borrowing:** This bridge does not bind a TCP port in isolated verification. If any helper or future mode needs a port or background process, never borrow an existing service or occupied port; fail fast or allocate an isolated resource owned by the run.

## Launch and isolation

Initialize a disposable run workspace under `/tmp/orca-dingtalk-bridge-verify/<run-id>/`:

```sh
RUN_DIR="/tmp/orca-dingtalk-bridge-verify/run-$(date -u +%Y%m%dT%H%M%SZ)-$$"
python3 -I .agents/skills/verify/scripts/verify.py init --run-dir "$RUN_DIR"
```

This creates:
- `$RUN_DIR/scratch/bin/` — synthetic `orca`, `dws`, and `lock-holder` executables.
- `$RUN_DIR/scratch/state/` — disposable `ORCA_BRIDGE_STATE_DIR` (mode `0700`).
- `$RUN_DIR/scratch/pids/` — PID files for any helper process spawned during the run.
- `$RUN_DIR/evidence/` — persistent proof artifacts (`doctor.json`, `report.json`, `summary.txt`) that survive cleanup.

Two runs with distinct `--run-dir` values never share state, lock files, or mock call logs.

## Doctor

Run the read-only preflight before driving any check:

```sh
python3 -I .agents/skills/verify/scripts/verify.py doctor --run-dir "$RUN_DIR"
```

`doctor` verifies:
1. Python is `>= 3.10`.
2. `bridge.py` and `test_bridge.py` exist at repo root.
3. The absolute path to `bridge.py` contains no whitespace (`bridge.py start` refuses whitespace paths).
4. `orca` and `dws` resolve to `$RUN_DIR/scratch/bin/orca` and `$RUN_DIR/scratch/bin/dws`, shadowing any real binaries on `PATH`.
5. `ORCA_BRIDGE_STATE_DIR` resolves inside `$RUN_DIR/scratch/state` and is distinct from `~/.orca-dingtalk-bridge`.

If `doctor` exits non-zero (`UNHEALTHY`), stop and fix the environment; do not drive an unhealthy or non-isolated setup.

## Drive

Run the full verification suite (unit tests + 7 real-subprocess positive/negative checks):

```sh
python3 -I .agents/skills/verify/scripts/verify.py run --run-dir "$RUN_DIR"
```

Or run targeted check IDs with `--only`:

```sh
python3 -I .agents/skills/verify/scripts/verify.py run --run-dir "$RUN_DIR" \
  --only launcher-happy,handle-relay-and-reuse,negative-allowlist-and-dm-only
```

Or run the full lifecycle (`init` -> `doctor` -> `run` -> `cleanup`, always cleaning `scratch/` even on failure):

```sh
python3 -I .agents/skills/verify/scripts/verify.py all --run-dir "$RUN_DIR"
```

Check IDs:
- `unittest` — runs `python3 -I -B -m unittest discover -s . -v`.
- `launcher-happy` — `bridge.py start` validates config + plain-shell terminal and execs mock `dws` with expected flags and `ORCA_BRIDGE_SCOPE`.
- `handle-relay-and-reuse` — runs the exact `--agent-cmd` emitted by `start` across two turns, verifying prompt prefix, inert flag-like message handling, and write-then-reread chat reuse.
- `pending-timeout-and-recovery` — triggers timeout (`ORCA_BRIDGE_TIMEOUT=1`), re-reads `pending` on disk, then collects late reply without resending and re-reads cleared `pending`.
- `pending-reset-and-stale-chat` — verifies `重置` clears `pending` without calling `orca`, and `bot_chat_not_found` clears both `pending` and `chat` on disk.
- `negative-allowlist-and-dm-only` — confirms multi-user allowlist, `DWS_ALLOWED_GROUPS`, and `ORCA_BRIDGE_GROUPS` fail closed with exit `1`, fixed `Bridge error:`, and zero `dws`/`orca` calls.
- `negative-agent-pane-and-direct-handle` — confirms agent-pane rejection, direct `handle` without launcher scope, and invalid timeout (`2m`, no traceback) fail closed with exit `1`.
- `negative-concurrent-lock` — holds `.lock` via a run-owned `lock-holder` PID, confirms busy rejection (exit `1`, no `orca` call), terminates only that PID, and verifies actual process release.

See [features/README.md](features/README.md) for the user-POV feature map and per-feature recipes.

## Verdict and contract rules

- **Zero checks / all skipped = exit 2 (`UNVERIFIED`):** If 0 checks execute or all checks are skipped, `verify.py` exits with code `2` and records `verdict: "UNVERIFIED"`. Never report `UNVERIFIED` or skipped runs as passing.
- **No assertion weakening:** Never delete, skip, or relax assertions to turn a failing check green. Fix the bug or report `NOT_VERIFIED` with exact evidence.
- **Write-then-reread:** Every state-mutating check re-reads `bridge-state-<scope>.json` from disk after the CLI exits and, where applicable, proves the persisted state drives the next invocation.
- **Negative-case proof:** Every negative check must confirm the exact non-zero exit code (`1`), fixed `Bridge error:` text on stderr, empty stdout, and absence of unintended `orca`/`dws` calls.

## Evidence

Proof artifacts are written to `$RUN_DIR/evidence/`:
- `doctor.json` — preflight checks and resolved mock paths.
- `report.json` — per-check exit codes, stdout/stderr, mock call observations, state-file re-reads, and verdict (`VERIFIED`, `NOT_VERIFIED`, or `UNVERIFIED`).
- `summary.txt` — compact verdict summary and report path.

Inspect `$RUN_DIR/evidence/report.json` after cleanup to confirm proof survived teardown.

## Cleanup

```sh
python3 -I .agents/skills/verify/scripts/verify.py cleanup --run-dir "$RUN_DIR"
```

Cleanup rules:
- Stop **only** PIDs recorded under `$RUN_DIR/scratch/pids/` (never `pkill` or kill by process name) and verify each PID is actually gone (`ProcessLookupError`).
- Delete `$RUN_DIR/scratch/` (`bin/`, `state/`, `pids/`).
- Preserve `$RUN_DIR/evidence/` and print the surviving proof file paths.

## Manual / live boundary

This skill intentionally does **not** verify:
- Live DingTalk Stream transport, org app visibility, or real `dws dev connect` `senderStaffId` filtering.
- Live Orca desktop runtime (`orca orchestration send` / `inbox` against a real bot in a plain-shell Orca terminal tab).

When reporting results, state explicitly that live DingTalk and live Orca runtime checks remain manual/unverified unless Stometa runs them directly in a plain-shell Orca terminal per [README.md](../../../README.md).

## Helpers

- [scripts/verify.py](scripts/verify.py) — executable Python 3 stdlib harness (`init`, `doctor`, `run`, `cleanup`, `all`).
- [features/README.md](features/README.md) — maintained feature verification map.
