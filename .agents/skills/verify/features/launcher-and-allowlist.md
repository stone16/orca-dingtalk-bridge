# Launcher and allowlist

The bridge launcher (`bridge.py start <unifiedAppId>`) validates single-owner DM-only configuration and a live plain-shell Orca terminal before replacing itself with `dws dev connect` using fixed allowlist flags and a scoped state key.

## Sub-features

- `launcher-happy` validates config + plain-shell terminal and hands fixed flags and `ORCA_BRIDGE_SCOPE` to `dws`.
- `launcher-single-owner` rejects empty, mismatched, or comma-separated `DWS_ALLOWED_USERS` and legacy `DINGTALK_ALLOWED_USERS`.
- `launcher-dm-only` rejects non-`none` `DWS_ALLOWED_GROUPS` and legacy `ORCA_BRIDGE_GROUPS`.
- `launcher-plain-shell` rejects Orca terminals that report an `agentIdentity` (coding-agent panes).

## How to get to it (user POV)

- Run `python3 bridge.py start '<unifiedAppId>'` inside a plain-shell Orca terminal tab with `DINGTALK_OWNER_USER_ID`, `DWS_ALLOWED_USERS`, and `ORCA_BRIDGE_BOT` exported.

## Driving it with verify.py

Preconditions:

- `$RUN_DIR` is initialized and `verify.py doctor --run-dir "$RUN_DIR"` reports `HEALTHY`.

- **Happy-path launch.** Run `python3 -I .agents/skills/verify/scripts/verify.py run --run-dir "$RUN_DIR" --only launcher-happy`. Exit code is `0`; mock `dws` receives `dev connect --channel custom --unified-app-id app-verify-001 --agent-timeout 20 --reply-card=false --agent-cmd "python3 -I <repo>/bridge.py handle"` with `DWS_ALLOWED_USERS=synthetic-owner-001`, `DWS_ALLOWED_GROUPS=none`, and a 64-hex `ORCA_BRIDGE_SCOPE`.
- **Fail-closed allowlist and group rejection.** Run `python3 -I .agents/skills/verify/scripts/verify.py run --run-dir "$RUN_DIR" --only negative-allowlist-and-dm-only`. Exit code of the suite is `0`; each negative case returns `bridge.py` exit `1`, empty stdout, the exact fixed `Bridge error:` line on stderr, and zero `dws` or `orca` invocations.
- **Agent-pane rejection.** Run `python3 -I .agents/skills/verify/scripts/verify.py run --run-dir "$RUN_DIR" --only negative-agent-pane-and-direct-handle`. When mock `orca terminal show` returns `agentIdentity: "codex"`, `bridge.py start` exits `1` with `Bridge error: Start the bridge in a live, plain-shell Orca terminal.` and does not invoke `dws`.

## Gotchas

- `bridge.py start` refuses checkout paths containing any whitespace because `dws` splits `--agent-cmd` on whitespace.
- Always test negative startup cases by confirming mock `dws_exec.json` does not exist; checking stderr alone does not prove `os.execvp` was blocked.
- Real `dws` `senderStaffId` filtering against DingTalk callbacks is outside this isolated harness and requires live verification by Stometa.
