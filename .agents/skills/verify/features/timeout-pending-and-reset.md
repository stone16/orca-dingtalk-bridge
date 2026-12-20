# Timeout, pending, and reset

When an Orca bot reply does not arrive within `ORCA_BRIDGE_TIMEOUT`, the bridge records `pending` on disk so the next message collects the late reply without resending. Users can clear `pending` with `重置`, stale chats are cleared automatically on definite Orca rejection, and overlapping messages are rejected by an exclusive lock.

## Sub-features

- `pending-timeout` persists `pending.id` and returns a <=300-char `Bridge error:` notice when the wait budget expires.
- `pending-recovery` collects the late reply on the next message with the `**Earlier Orca reply**` banner, skips `orchestration send`, and clears `pending` while keeping `chat`.
- `pending-reset` clears `pending` on exact text `重置` (ignoring outer whitespace) without calling `orca` and preserves `chat`.
- `stale-chat-clear` clears both `pending` and `chat` on disk when Orca returns `bot_chat_not_found`.
- `concurrent-lock` rejects overlapping invocations immediately with exit `1` and zero `orca` calls while `.lock` is held.

## How to get to it (user POV)

- Wait past `ORCA_BRIDGE_TIMEOUT` on a slow DingTalk DM, then send a follow-up message (e.g. `ping`) to collect the late reply.
- Send `重置` in DingTalk after checking Orca to clear a stuck `pending` record.
- Send two DingTalk DMs while the first turn is still waiting.

## Driving it with verify.py

Preconditions:

- `$RUN_DIR` is initialized and `verify.py doctor --run-dir "$RUN_DIR"` reports `HEALTHY`.

- **Timeout and late-reply recovery.** Run `python3 -I .agents/skills/verify/scripts/verify.py run --run-dir "$RUN_DIR" --only pending-timeout-and-recovery`. Turn 1 exits `1` with `Bridge error: Orca has not answered yet.` (<=300 chars) and persists `pending.id == "req-slow-1"` (verified by re-reading state). Turn 2 exits `0`, prints `**Earlier Orca reply** (this message was not forwarded)` followed by `**Late synthetic answer**`, makes zero `orchestration send` calls, and removes `pending` while preserving `{"chat": "chat_verify_1"}`.
- **Reset and stale-chat recovery.** Run `python3 -I .agents/skills/verify/scripts/verify.py run --run-dir "$RUN_DIR" --only pending-reset-and-stale-chat`. Sending `"  重置  "` exits `0`, prints `Pending request cleared. This message was not forwarded.`, makes zero `orca` calls, and leaves `{"chat": "chat_verify_1"}` on disk. A subsequent `bot_chat_not_found` error exits `1` with `Bridge error: The saved Orca chat is unavailable. The next message will start a new chat.` and clears the state file to `{}`.
- **Concurrent lock rejection.** Run `python3 -I .agents/skills/verify/scripts/verify.py run --run-dir "$RUN_DIR" --only negative-concurrent-lock`. A run-owned `lock-holder` PID acquires `.lock`; `bridge.py handle` exits `1` with `Bridge error: The bridge is busy with another message. This message was not forwarded.` and zero `orca` calls; the helper PID is terminated and verified gone (`ProcessLookupError`).

## Gotchas

- `dws` v1.0.68 relays at most 300 stderr characters to DingTalk, so timeout error messages must stay `<= 300` characters.
- Do not use `/reset` to clear `pending`: `dws` intercepts `/reset` before it reaches `bridge.py`.
- Always reap child helper processes (`wait()`) before checking `os.kill(pid, 0)`, because an unreaped zombie still reports alive on POSIX.
