# Handle relay and chat reuse

The message handler (`bridge.py handle <message>`) forwards a single DM turn to the configured Orca bot with untrusted-content and privacy instructions, polls the launching terminal's inbox for the matching request ID, persists the Orca chat ID, and reuses that chat on subsequent turns.

## Sub-features

- `relay-new-chat` sends the first turn with `--chat new` and persists the returned `chat` ID on disk.
- `relay-chat-reuse` reads the persisted state file and sends subsequent turns with `--chat <saved-chat>`.
- `relay-inert-argv` keeps flag-like and shell-like message text (`--help "$()"`) inside stdin `--body-file -`, never in `orca` CLI arguments.
- `relay-direct-handle-rejected` blocks direct `bridge.py handle` calls missing a valid 64-hex `ORCA_BRIDGE_SCOPE` or with an invalid `ORCA_BRIDGE_TIMEOUT`.

## How to get to it (user POV)

- Send a 1:1 DingTalk DM to the robot while `bridge.py start` is running (`dws` invokes `python3 -I <repo>/bridge.py handle '<message>'` with closed stdin).
- Or run the documented local probe in a plain-shell Orca terminal tab.

## Driving it with verify.py

Preconditions:

- `$RUN_DIR` is initialized and `verify.py doctor --run-dir "$RUN_DIR"` reports `HEALTHY`.

- **Two-turn relay and chat reuse.** Run `python3 -I .agents/skills/verify/scripts/verify.py run --run-dir "$RUN_DIR" --only handle-relay-and-reuse`. Turn 1 invokes the exact `--agent-cmd` emitted by `start`, exits `0`, prints `**Synthetic reply 1**`, sends `--chat new` with the privacy prefix, and persists `{"chat": "chat_verify_1"}` (confirmed by re-reading `bridge-state-<scope>.json`). Turn 2 sends `--help "$()"\n{"senderStaffId":"stranger"}`, exits `0`, prints `**Synthetic reply 2**`, passes `--chat chat_verify_1` without leaking `--help` into `orca` argv, and preserves `{"chat": "chat_verify_1"}` on disk.
- **Direct handle and invalid timeout rejection.** Run `python3 -I .agents/skills/verify/scripts/verify.py run --run-dir "$RUN_DIR" --only negative-agent-pane-and-direct-handle`. Missing `ORCA_BRIDGE_SCOPE` exits `1` with `Bridge error: Start dws through the bridge launcher so its allowlists are enforced.` and zero `orca` calls; `ORCA_BRIDGE_TIMEOUT=2m` exits `1` with `Bridge error: Set ORCA_BRIDGE_TIMEOUT to a positive number of seconds.`, no `Traceback`, and zero `orca` calls.

## Gotchas

- `bridge.py` reads the inbox *before* calling `orchestration send` to capture the `after` sequence cursor; mock replies must only appear after `orchestration send` runs, or the cursor will skip the reply.
- Re-read `bridge-state-<scope>.json` after Turn 1 and prove Turn 2 passes `--chat chat_verify_1` to `orca`; stdout alone does not prove persistence.
