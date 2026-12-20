---
name: verify
description: "Verify stone16/orca-dingtalk-bridge end to end through its real CLI entry points (bridge.py start and bridge.py handle) using isolated synthetic orca/dws mocks, disposable state, and persistent evidence. Use when verifying bridge changes, config/allowlist safeguards, chat reuse, or pending/reset recovery without touching live Orca or DingTalk."
---

# Verify `orca-dingtalk-bridge`

Run isolated, repeatable, real-subprocess verification of `bridge.py start` and `bridge.py handle` against synthetic `orca` and `dws` binaries. This skill proves CLI behavior, DM-only allowlist enforcement, prompt/body conversion, persisted state transitions (write-then-reread), and fail-closed negative paths without connecting to live Orca desktop or DingTalk.

## Scope and safety boundaries

- **Surface:** Local CLI/subprocess bridge (`python3 -I bridge.py start <app-id>` and `python3 -I bridge.py handle <message>`).
- **Isolated mocks only:** `verify.py` runs both the `unittest` subprocess and all `bridge.py` / `lock-holder` subprocesses with a strictly empty temporary `HOME` (`<run-dir>/scratch/home` and `<run-dir>/scratch/unittest-home`), `TMPDIR` inside `<run-dir>/scratch/tmp`, and minimal `PATH` set strictly to `<run-dir>/scratch/bin` (containing ownership-verified synthetic `orca`, `dws`, `lock-holder`, and `python3` shims — zero real host `PATH`, `HOME`, or client fallback). `ORCA_BRIDGE_STATE_DIR` points strictly to `<run-dir>/scratch/state`.
- **Forbidden:** Never connect to the user's live Orca runtime or live DingTalk/`dws` service, never send real messages or write real tickets, never read or modify `~/.orca-dingtalk-bridge`, and never use real credentials, staff IDs, private data, paid APIs, deployments, or git push changes.
- **No port borrowing:** This bridge does not bind a TCP port in isolated verification. If any helper or future mode needs a port or background process, never borrow an existing service or occupied port; fail fast or allocate an isolated resource owned by the run.

## Launch and isolation

Initialize a **fresh** disposable run workspace for each run (defaults to `$(python3 -c 'import tempfile; print(tempfile.gettempdir())')/orca-dingtalk-bridge-verify/<run-id>/`, or pass a new `--run-dir` explicitly; `init` atomically creates `manifest.json` with `O_CREAT | O_EXCL | O_NOFOLLOW` and refuses any existing manifest, symlink, or non-empty directory):

```sh
RUN_DIR="/tmp/orca-dingtalk-bridge-verify/run-$(date -u +%Y%m%dT%H%M%SZ)-$$"
python3 -I .agents/skills/verify/scripts/verify.py init --run-dir "$RUN_DIR"
```

This creates:
- `$RUN_DIR/manifest.json` and `$RUN_DIR/scratch/.verify-owner` — per-run ownership token so `doctor`, `run`, and `cleanup` refuse uninitialized or foreign directories.
- `$RUN_DIR/scratch/bin/` — ownership-tagged synthetic `orca`, `dws`, `lock-holder`, and `python3` executables.
- `$RUN_DIR/scratch/state/` — disposable `ORCA_BRIDGE_STATE_DIR` (mode `0700`).
- `$RUN_DIR/scratch/pids/` — JSON PID records (`pid` + `owner_token`) for any helper process spawned during the run.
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
4. `manifest.json` and `scratch/.verify-owner` exist and share a matching ownership token.
5. `orca`, `dws`, and `python3` resolve inside `$RUN_DIR/scratch/bin`, mock `orca`/`dws` carry this run's ownership token, and the isolated `PATH` contains only `$RUN_DIR/scratch/bin` (no fallback to system `orca`/`dws`).
6. `HOME` (`$RUN_DIR/scratch/home`, `$RUN_DIR/scratch/unittest-home`) and `ORCA_BRIDGE_STATE_DIR` (`$RUN_DIR/scratch/state`) resolve inside `$RUN_DIR/scratch/` and are distinct from the host `HOME` and `~/.orca-dingtalk-bridge`.

`verify.py run` also enforces `doctor` internally before running any check and refuses to run against uninitialized or cleaned-up directories.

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
- `pending-timeout-and-recovery` — triggers timeout (`ORCA_BRIDGE_TIMEOUT=2`), re-reads `pending` on disk, then collects late reply without resending and re-reads cleared `pending`.
- `pending-reset-and-stale-chat` — verifies `重置` clears `pending` without calling `orca`, and `bot_chat_not_found` clears both `pending` and `chat` on disk.
- `negative-allowlist-and-dm-only` — confirms empty owner, mismatched `DWS_ALLOWED_USERS`, multi-user allowlist, legacy `DINGTALK_ALLOWED_USERS`, `DWS_ALLOWED_GROUPS`, and `ORCA_BRIDGE_GROUPS` fail closed with exit `1`, fixed `Bridge error:`, and zero `dws`/`orca` calls.
- `negative-agent-pane-and-direct-handle` — confirms agent-pane rejection, direct `handle` without launcher scope, and invalid timeout (`2m`, no traceback) fail closed with exit `1`.
- `negative-concurrent-lock` — holds `.lock` via a run-owned `lock-holder` PID, confirms busy rejection (exit `1`, no `orca` call), terminates only that PID, and verifies actual process release.

See [features/README.md](features/README.md) for the user-POV feature map and per-feature recipes.

## Verdict and contract rules

- **Zero checks / all skipped = exit 2 (`UNVERIFIED`):** If 0 checks execute, all checks are skipped, or `unittest` executes 0 non-skipped tests (`Ran 0` or `skipped == ran`), `verify.py` writes `UNVERIFIED` to both `report.json` and `summary.txt` and exits with code `2`. Unknown `--only` IDs mixed with valid IDs fail with exit `1` (`NOT_VERIFIED`). Never report `UNVERIFIED` or skipped runs as passing.
- **No assertion weakening:** Never delete, skip, or relax assertions to turn a failing check green. Fix the bug or report `NOT_VERIFIED` with exact evidence.
- **Write-then-reread:** Every state-mutating check re-reads `bridge-state-<scope>.json` from disk after the CLI exits and, where applicable, proves the persisted state drives the next invocation.
- **Negative-case proof:** Every negative check must confirm the exact non-zero exit code (`1`), fixed `Bridge error:` text on stderr, empty stdout, and absence of unintended `orca`/`dws` calls.
- **Exception capture:** Unhandled exceptions inside a check are caught and recorded in `report.json` and `summary.txt` before `cleanup` runs so stale evidence from a prior run can never mask a failure.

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
- Verify `$RUN_DIR/manifest.json` and `$RUN_DIR/scratch/.verify-owner` belong to `orca-dingtalk-bridge-verify` before deleting anything; refuse foreign directories with exit `1`.
- Stop **only** PIDs recorded under `$RUN_DIR/scratch/pids/` whose live command line matches `lock-holder` and this run's `owner_token` (never `pkill`, never kill by process name, never signal a reused/unrelated PID), and verify each owned PID is actually gone (`ProcessLookupError`).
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
