#!/usr/bin/env python3
"""Isolated end-to-end verification harness for stone16/orca-dingtalk-bridge.

Drives the real `bridge.py start` and `bridge.py handle` CLI entry points against
synthetic mock `orca` and `dws` binaries in a disposable run directory. Never
connects to the user's live Orca runtime, live DingTalk/dws account, or
`~/.orca-dingtalk-bridge`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import errno
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
BRIDGE_PY = REPO_ROOT / "bridge.py"
TEST_BRIDGE_PY = REPO_ROOT / "test_bridge.py"
DEFAULT_BASE_DIR = Path(tempfile.gettempdir()) / "orca-dingtalk-bridge-verify"

SYNTHETIC_OWNER = "synthetic-owner-001"
SYNTHETIC_APP_ID = "app-verify-001"
SYNTHETIC_TERMINAL = "term_verify_001"
SYNTHETIC_BOT = "SyntheticBot"

FAKE_ORCA_SCRIPT = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
run_scratch = Path(os.environ["VERIFY_SCRATCH_DIR"])
scenario_path = run_scratch / "orca_scenario.json"
calls_path = run_scratch / "orca_calls.jsonl"
counter_path = run_scratch / "orca_send_count.txt"

scenario = json.loads(scenario_path.read_text(encoding="utf-8")) if scenario_path.exists() else {}
body = sys.stdin.read() if "--body-file" in args else None

with calls_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"args": args, "body": body}) + "\\n")

if args[:2] == ["terminal", "show"]:
    term = args[args.index("--terminal") + 1]
    terminal_obj = {"handle": term}
    if scenario.get("agent_identity"):
        terminal_obj["agentIdentity"] = scenario["agent_identity"]
    print(json.dumps({"ok": True, "result": {"terminal": terminal_obj}}))
    sys.exit(0)

if args[:2] == ["orchestration", "send"]:
    if scenario.get("send_error"):
        err = scenario["send_error"]
        print(json.dumps({"ok": False, "error": err}))
        sys.exit(1)
    count = int(counter_path.read_text(encoding="utf-8")) if counter_path.exists() else 0
    count += 1
    counter_path.write_text(str(count), encoding="utf-8")
    msg_id = scenario.get("next_message_id") or f"req-verify-{count}"
    print(json.dumps({"ok": True, "result": {"messageId": msg_id}}))
    sys.exit(0)

if args[:2] == ["orchestration", "inbox"]:
    sent_count = int(counter_path.read_text(encoding="utf-8")) if counter_path.exists() else 0
    if sent_count > 0 and "inbox_after_send" in scenario:
        messages = scenario["inbox_after_send"]
    elif "inbox_before_send" in scenario:
        messages = scenario["inbox_before_send"]
    else:
        messages = scenario.get("inbox_messages", [])
    limit = int(args[args.index("--limit") + 1]) if "--limit" in args else 20
    # Return messages sorted descending by sequence, matching Orca inbox order.
    ordered = sorted(messages, key=lambda row: -row["sequence"])[:limit]
    print(json.dumps({"ok": True, "result": {"messages": ordered}}))
    sys.exit(0)

print(json.dumps({"ok": False, "error": {"code": "unexpected_command", "message": " ".join(args)}}))
sys.exit(1)
"""

FAKE_DWS_SCRIPT = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

run_scratch = Path(os.environ["VERIFY_SCRATCH_DIR"])
record_path = run_scratch / "dws_exec.json"
record = {
    "argv": sys.argv[1:],
    "env": {
        "DWS_ALLOWED_USERS": os.environ.get("DWS_ALLOWED_USERS"),
        "DWS_ALLOWED_GROUPS": os.environ.get("DWS_ALLOWED_GROUPS"),
        "ORCA_BRIDGE_SCOPE": os.environ.get("ORCA_BRIDGE_SCOPE"),
    },
}
record_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
"""

LOCK_HOLDER_SCRIPT = """#!/usr/bin/env python3
import fcntl
import os
import signal
import sys
import time
from pathlib import Path

lock_path = Path(sys.argv[1])
ready_path = Path(sys.argv[2])
lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
ready_path.write_text(str(os.getpid()), encoding="utf-8")

running = True

def handle_term(_signum, _frame):
    global running
    running = False

signal.signal(signal.SIGTERM, handle_term)
while running:
    time.sleep(0.05)
os.close(fd)
"""


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def make_run_dir(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return (DEFAULT_BASE_DIR / f"run-{stamp}-{os.getpid()}").resolve()


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def stop_pid(pid: int, timeout: float = 3.0) -> bool:
    if not pid_alive(pid):
        return True
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.05)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.05)
    return not pid_alive(pid)


def cmd_init(run_dir: Path) -> int:
    scratch = run_dir / "scratch"
    bindir = scratch / "bin"
    state_dir = scratch / "state"
    pids_dir = scratch / "pids"
    evidence_dir = run_dir / "evidence"

    for d in (bindir, state_dir, pids_dir, evidence_dir):
        d.mkdir(parents=True, exist_ok=True)
    state_dir.chmod(0o700)

    for name, content in (
        ("orca", FAKE_ORCA_SCRIPT),
        ("dws", FAKE_DWS_SCRIPT),
        ("lock-holder", LOCK_HOLDER_SCRIPT),
    ):
        target = bindir / name
        target.write_text(content, encoding="utf-8")
        target.chmod(0o700)

    manifest = {
        "created_at": now_iso(),
        "repo_root": str(REPO_ROOT),
        "bridge_py": str(BRIDGE_PY),
        "run_dir": str(run_dir),
        "scratch_dir": str(scratch),
        "evidence_dir": str(evidence_dir),
    }
    write_json(run_dir / "manifest.json", manifest)
    print(f"RUN_DIR={run_dir}")
    return 0


def isolated_env(run_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    scratch = run_dir / "scratch"
    bindir = scratch / "bin"
    state_dir = scratch / "state"
    env = {
        "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
        "HOME": str(scratch / "home"),
        "VERIFY_SCRATCH_DIR": str(scratch),
        "DINGTALK_OWNER_USER_ID": SYNTHETIC_OWNER,
        "DWS_ALLOWED_USERS": SYNTHETIC_OWNER,
        "ORCA_TERMINAL_HANDLE": SYNTHETIC_TERMINAL,
        "ORCA_BRIDGE_BOT": SYNTHETIC_BOT,
        "ORCA_BRIDGE_TIMEOUT": "5",
        "ORCA_BRIDGE_STATE_DIR": str(state_dir),
    }
    (scratch / "home").mkdir(parents=True, exist_ok=True)
    if extra:
        for k, v in extra.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
    return env


def cmd_doctor(run_dir: Path) -> int:
    scratch = run_dir / "scratch"
    bindir = scratch / "bin"
    state_dir = scratch / "state"
    evidence_dir = run_dir / "evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)

    checks: list[dict[str, object]] = []

    def record(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})

    record("python_version", sys.version_info >= (3, 10), f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")
    record("bridge_exists", BRIDGE_PY.is_file(), str(BRIDGE_PY))
    record("test_bridge_exists", TEST_BRIDGE_PY.is_file(), str(TEST_BRIDGE_PY))
    record("bridge_path_no_whitespace", not any(ch.isspace() for ch in str(BRIDGE_PY)), str(BRIDGE_PY))

    env = isolated_env(run_dir)
    resolved_orca = shutil.which("orca", path=env["PATH"])
    resolved_dws = shutil.which("dws", path=env["PATH"])
    expected_orca = str(bindir / "orca")
    expected_dws = str(bindir / "dws")
    record("isolated_orca_on_path", resolved_orca == expected_orca, f"resolved={resolved_orca}")
    record("isolated_dws_on_path", resolved_dws == expected_dws, f"resolved={resolved_dws}")

    real_default_state = Path("~/.orca-dingtalk-bridge").expanduser().resolve()
    state_isolated = state_dir.is_dir() and state_dir.resolve() != real_default_state
    record("isolated_state_dir", state_isolated, f"state_dir={state_dir}")

    all_ok = all(item["ok"] for item in checks)
    payload = {
        "checked_at": now_iso(),
        "run_dir": str(run_dir),
        "healthy": all_ok,
        "checks": checks,
    }
    write_json(evidence_dir / "doctor.json", payload)

    status = "HEALTHY" if all_ok else "UNHEALTHY"
    print(f"DOCTOR: {status} ({sum(1 for c in checks if c['ok'])}/{len(checks)} checks passed)")
    for c in checks:
        mark = "OK" if c["ok"] else "FAIL"
        print(f"  [{mark}] {c['name']}: {c['detail']}")
    return 0 if all_ok else 1


def reset_mock_logs(scratch: Path, scenario: dict[str, object]) -> None:
    for fname in ("orca_calls.jsonl", "orca_send_count.txt", "dws_exec.json"):
        (scratch / fname).unlink(missing_ok=True)
    write_json(scratch / "orca_scenario.json", scenario)


def read_orca_calls(scratch: Path) -> list[dict[str, object]]:
    path = scratch / "orca_calls.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def make_mail(request_id: str, sequence: int, chat: str, body: str) -> dict[str, object]:
    return {
        "thread_id": request_id,
        "sequence": sequence,
        "type": "status",
        "from_handle": f"orca_session_id:{chat}",
        "payload": json.dumps({"requestId": request_id, "botAnswer": {}}),
        "body": body,
    }


def check_unittest(run_dir: Path) -> dict[str, object]:
    cmd = [sys.executable, "-I", "-B", "-m", "unittest", "discover", "-s", ".", "-v"]
    proc = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, timeout=60)
    passed = proc.returncode == 0 and "OK" in proc.stderr
    return {
        "id": "unittest",
        "passed": passed,
        "command": " ".join(cmd),
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def check_launcher_happy(run_dir: Path) -> dict[str, object]:
    scratch = run_dir / "scratch"
    reset_mock_logs(scratch, {})
    env = isolated_env(run_dir)
    cmd = [sys.executable, "-I", str(BRIDGE_PY), "start", SYNTHETIC_APP_ID]
    proc = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    dws_record_path = scratch / "dws_exec.json"
    dws_record = json.loads(dws_record_path.read_text(encoding="utf-8")) if dws_record_path.exists() else None
    orca_calls = read_orca_calls(scratch)

    errors: list[str] = []
    if proc.returncode != 0:
        errors.append(f"expected rc=0, got {proc.returncode}")
    if proc.stderr != "":
        errors.append(f"expected empty stderr, got {proc.stderr!r}")
    if not dws_record:
        errors.append("mock dws was not executed")
    else:
        argv = dws_record["argv"]
        dws_env = dws_record["env"]
        expected_agent_cmd = f"python3 -I {BRIDGE_PY.resolve()} handle"
        if argv[:6] != ["dev", "connect", "--channel", "custom", "--unified-app-id", SYNTHETIC_APP_ID]:
            errors.append(f"unexpected dws argv prefix: {argv[:6]}")
        if "--reply-card=false" not in argv:
            errors.append("missing --reply-card=false")
        if "--agent-timeout" not in argv or argv[argv.index("--agent-timeout") + 1] != "20":
            errors.append(f"expected --agent-timeout 20, got {argv}")
        if "--agent-cmd" not in argv or argv[argv.index("--agent-cmd") + 1] != expected_agent_cmd:
            errors.append(f"expected --agent-cmd {expected_agent_cmd!r}, got {argv}")
        if dws_env.get("DWS_ALLOWED_USERS") != SYNTHETIC_OWNER:
            errors.append(f"unexpected DWS_ALLOWED_USERS: {dws_env.get('DWS_ALLOWED_USERS')}")
        if dws_env.get("DWS_ALLOWED_GROUPS") != "none":
            errors.append(f"unexpected DWS_ALLOWED_GROUPS: {dws_env.get('DWS_ALLOWED_GROUPS')}")
        scope = dws_env.get("ORCA_BRIDGE_SCOPE") or ""
        if not re.fullmatch(r"[0-9a-f]{64}", scope):
            errors.append(f"invalid ORCA_BRIDGE_SCOPE: {scope!r}")
    if not orca_calls or orca_calls[0]["args"][:2] != ["terminal", "show"]:
        errors.append(f"expected terminal show call, got {orca_calls}")

    return {
        "id": "launcher-happy",
        "passed": len(errors) == 0,
        "command": " ".join(cmd),
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "dws_exec": dws_record,
        "errors": errors,
    }


def check_handle_relay_and_reuse(run_dir: Path) -> dict[str, object]:
    scratch = run_dir / "scratch"
    state_dir = scratch / "state"

    # First run start to obtain the exact --agent-cmd and env produced by launcher.
    reset_mock_logs(scratch, {})
    base_env = isolated_env(run_dir)
    start_proc = subprocess.run(
        [sys.executable, "-I", str(BRIDGE_PY), "start", SYNTHETIC_APP_ID],
        env=base_env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
    )
    dws_record = json.loads((scratch / "dws_exec.json").read_text(encoding="utf-8"))
    agent_cmd = dws_record["argv"][dws_record["argv"].index("--agent-cmd") + 1].split()
    scope = dws_record["env"]["ORCA_BRIDGE_SCOPE"]
    state_file = state_dir / f"bridge-state-{scope}.json"
    state_file.unlink(missing_ok=True)
    handle_env = isolated_env(run_dir, extra=dws_record["env"])

    # Turn 1: new chat (reply arrives in inbox only after orchestration send)
    reset_mock_logs(scratch, {
        "next_message_id": "req-turn-1",
        "inbox_before_send": [],
        "inbox_after_send": [make_mail("req-turn-1", 10, "chat_verify_1", "  **Synthetic reply 1**  ")],
    })
    t1 = subprocess.run([*agent_cmd, "hello from synthetic DM"], env=handle_env,
                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    t1_calls = read_orca_calls(scratch)
    t1_state_reread = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else None

    # Turn 2: chat reuse + flag-like payload stays inert in stdin body
    flag_msg = '--help "$()"\n{"senderStaffId":"stranger"}'
    reset_mock_logs(scratch, {
        "next_message_id": "req-turn-2",
        "inbox_before_send": [make_mail("req-turn-1", 10, "chat_verify_1", "old")],
        "inbox_after_send": [
            make_mail("req-turn-1", 10, "chat_verify_1", "old"),
            make_mail("req-turn-2", 20, "chat_verify_1", "**Synthetic reply 2**"),
        ],
    })
    t2 = subprocess.run([*agent_cmd, flag_msg], env=handle_env,
                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    t2_calls = read_orca_calls(scratch)
    t2_state_reread = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else None

    errors: list[str] = []
    if start_proc.returncode != 0:
        errors.append(f"start failed: rc={start_proc.returncode}")
    if (t1.returncode, t1.stdout, t1.stderr) != (0, "**Synthetic reply 1**\n", ""):
        errors.append(f"turn 1 mismatch: rc={t1.returncode} out={t1.stdout!r} err={t1.stderr!r}")
    t1_sends = [c for c in t1_calls if c["args"][:2] == ["orchestration", "send"]]
    if len(t1_sends) != 1:
        errors.append(f"expected 1 send on turn 1, got {len(t1_sends)}")
    else:
        s1 = t1_sends[0]
        if s1["args"][2:8] != ["--to", f"bot:{SYNTHETIC_BOT}", "--from", SYNTHETIC_TERMINAL, "--chat", "new"]:
            errors.append(f"turn 1 send args mismatch: {s1['args']}")
        if not (s1["body"] or "").endswith("\n\nhello from synthetic DM"):
            errors.append("turn 1 body missing user text")
        if "Keep credentials, tokens, secrets" not in (s1["body"] or ""):
            errors.append("turn 1 body missing privacy instruction prefix")
    if t1_state_reread != {"chat": "chat_verify_1"}:
        errors.append(f"turn 1 state reread mismatch: {t1_state_reread}")

    if (t2.returncode, t2.stdout, t2.stderr) != (0, "**Synthetic reply 2**\n", ""):
        errors.append(f"turn 2 mismatch: rc={t2.returncode} out={t2.stdout!r} err={t2.stderr!r}")
    t2_sends = [c for c in t2_calls if c["args"][:2] == ["orchestration", "send"]]
    if len(t2_sends) != 1:
        errors.append(f"expected 1 send on turn 2, got {len(t2_sends)}")
    else:
        s2 = t2_sends[0]
        if "--chat" not in s2["args"] or s2["args"][s2["args"].index("--chat") + 1] != "chat_verify_1":
            errors.append(f"turn 2 did not reuse chat_verify_1: {s2['args']}")
        if "--help" in s2["args"]:
            errors.append("flag-like message leaked into orca argv")
        if not (s2["body"] or "").endswith("\n\n" + flag_msg):
            errors.append("turn 2 body did not preserve flag-like message verbatim")
    if t2_state_reread != {"chat": "chat_verify_1"}:
        errors.append(f"turn 2 state reread mismatch: {t2_state_reread}")

    return {
        "id": "handle-relay-and-reuse",
        "passed": len(errors) == 0,
        "turn1": {"rc": t1.returncode, "stdout": t1.stdout, "stderr": t1.stderr, "state_reread": t1_state_reread},
        "turn2": {"rc": t2.returncode, "stdout": t2.stdout, "stderr": t2.stderr, "state_reread": t2_state_reread},
        "errors": errors,
    }


def check_pending_timeout_and_recovery(run_dir: Path) -> dict[str, object]:
    scratch = run_dir / "scratch"
    state_dir = scratch / "state"
    scope = "b" * 64
    state_file = state_dir / f"bridge-state-{scope}.json"
    write_json(state_file, {"chat": "chat_verify_1"})

    env = isolated_env(run_dir, extra={
        "DWS_ALLOWED_GROUPS": "none",
        "ORCA_BRIDGE_SCOPE": scope,
        "ORCA_BRIDGE_TIMEOUT": "1",
    })

    # Turn 1: send succeeds, reply does not arrive before 1s timeout.
    reset_mock_logs(scratch, {
        "next_message_id": "req-slow-1",
        "inbox_messages": [make_mail("req-old", 5, "chat_verify_1", "old")],
    })
    t1 = subprocess.run([sys.executable, "-I", str(BRIDGE_PY), "handle", "slow question"],
                        env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    state_after_timeout = json.loads(state_file.read_text(encoding="utf-8"))

    # Turn 2: reply now present in inbox; next message collects without resending.
    reset_mock_logs(scratch, {
        "inbox_messages": [
            make_mail("req-old", 5, "chat_verify_1", "old"),
            make_mail("req-slow-1", 15, "chat_verify_1", "**Late synthetic answer**"),
        ],
    })
    t2 = subprocess.run([sys.executable, "-I", str(BRIDGE_PY), "handle", "ping"],
                        env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    t2_calls = read_orca_calls(scratch)
    state_after_recovery = json.loads(state_file.read_text(encoding="utf-8"))

    errors: list[str] = []
    if t1.returncode != 1 or t1.stdout != "":
        errors.append(f"timeout turn expected rc=1 empty stdout, got rc={t1.returncode} out={t1.stdout!r}")
    if "Bridge error: Orca has not answered yet." not in t1.stderr:
        errors.append(f"unexpected timeout stderr: {t1.stderr!r}")
    if len(t1.stderr.strip()) > 300:
        errors.append(f"timeout stderr exceeds 300 chars: {len(t1.stderr.strip())}")
    pending = state_after_timeout.get("pending") or {}
    if pending.get("id") != "req-slow-1" or state_after_timeout.get("chat") != "chat_verify_1":
        errors.append(f"state after timeout mismatch: {state_after_timeout}")

    expected_recovery = "**Earlier Orca reply** (this message was not forwarded)\n\n**Late synthetic answer**\n"
    if (t2.returncode, t2.stdout, t2.stderr) != (0, expected_recovery, ""):
        errors.append(f"recovery mismatch: rc={t2.returncode} out={t2.stdout!r} err={t2.stderr!r}")
    if any(c["args"][:2] == ["orchestration", "send"] for c in t2_calls):
        errors.append("recovery turn unexpectedly called orchestration send")
    if state_after_recovery != {"chat": "chat_verify_1"}:
        errors.append(f"state after recovery mismatch: {state_after_recovery}")

    return {
        "id": "pending-timeout-and-recovery",
        "passed": len(errors) == 0,
        "timeout_turn": {"rc": t1.returncode, "stderr": t1.stderr.strip(), "state_reread": state_after_timeout},
        "recovery_turn": {"rc": t2.returncode, "stdout": t2.stdout, "state_reread": state_after_recovery},
        "errors": errors,
    }


def check_pending_reset_and_stale_chat(run_dir: Path) -> dict[str, object]:
    scratch = run_dir / "scratch"
    state_dir = scratch / "state"
    scope = "c" * 64
    state_file = state_dir / f"bridge-state-{scope}.json"
    write_json(state_file, {
        "chat": "chat_verify_1",
        "pending": {"id": "req-stuck-1", "terminal": SYNTHETIC_TERMINAL, "after": 5, "created_at": time.time()},
    })
    env = isolated_env(run_dir, extra={
        "DWS_ALLOWED_GROUPS": "none",
        "ORCA_BRIDGE_SCOPE": scope,
        "ORCA_BRIDGE_TIMEOUT": "2",
    })

    # Part A: 重置 clears pending without calling orca, keeping chat.
    reset_mock_logs(scratch, {})
    r_reset = subprocess.run([sys.executable, "-I", str(BRIDGE_PY), "handle", "  重置  "],
                             env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    reset_calls = read_orca_calls(scratch)
    state_after_reset = json.loads(state_file.read_text(encoding="utf-8"))

    # Part B: Definite stale chat rejection clears both pending and chat on disk.
    reset_mock_logs(scratch, {
        "inbox_messages": [],
        "send_error": {"code": "bot_chat_not_found", "message": "chat deleted"},
    })
    r_stale = subprocess.run([sys.executable, "-I", str(BRIDGE_PY), "handle", "after deleted chat"],
                             env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    state_after_stale = json.loads(state_file.read_text(encoding="utf-8"))

    errors: list[str] = []
    if (r_reset.returncode, r_reset.stdout, r_reset.stderr) != (
        0, "Pending request cleared. This message was not forwarded.\n", ""
    ):
        errors.append(f"reset mismatch: rc={r_reset.returncode} out={r_reset.stdout!r} err={r_reset.stderr!r}")
    if reset_calls:
        errors.append(f"reset unexpectedly invoked orca: {reset_calls}")
    if state_after_reset != {"chat": "chat_verify_1"}:
        errors.append(f"state after reset mismatch: {state_after_reset}")

    if r_stale.returncode != 1 or r_stale.stdout != "":
        errors.append(f"stale chat expected rc=1 empty stdout, got rc={r_stale.returncode} out={r_stale.stdout!r}")
    if "Bridge error: The saved Orca chat is unavailable. The next message will start a new chat." not in r_stale.stderr:
        errors.append(f"unexpected stale chat stderr: {r_stale.stderr!r}")
    if state_after_stale != {}:
        errors.append(f"state after stale chat not cleared: {state_after_stale}")

    return {
        "id": "pending-reset-and-stale-chat",
        "passed": len(errors) == 0,
        "reset": {"rc": r_reset.returncode, "stdout": r_reset.stdout, "state_reread": state_after_reset},
        "stale_chat": {"rc": r_stale.returncode, "stderr": r_stale.stderr.strip(), "state_reread": state_after_stale},
        "errors": errors,
    }


def check_negative_allowlist_and_dm_only(run_dir: Path) -> dict[str, object]:
    scratch = run_dir / "scratch"
    cases = [
        (
            "multi-user-allowlist",
            {"DWS_ALLOWED_USERS": f"{SYNTHETIC_OWNER},stranger"},
            "Bridge error: Set DWS_ALLOWED_USERS to exactly the staff ID in DINGTALK_OWNER_USER_ID.",
        ),
        (
            "group-chat-enabled",
            {"DWS_ALLOWED_GROUPS": "cid_group_1"},
            "Bridge error: This bridge supports direct chats only.",
        ),
        (
            "legacy-group-env",
            {"ORCA_BRIDGE_GROUPS": "cid_group_1"},
            "Bridge error: This bridge supports direct chats only.",
        ),
    ]
    results = []
    errors: list[str] = []
    for label, overrides, expected_err in cases:
        reset_mock_logs(scratch, {})
        env = isolated_env(run_dir, extra=overrides)
        proc = subprocess.run([sys.executable, "-I", str(BRIDGE_PY), "start", SYNTHETIC_APP_ID],
                              env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        dws_invoked = (scratch / "dws_exec.json").exists()
        orca_calls = read_orca_calls(scratch)
        case_ok = (
            proc.returncode == 1
            and proc.stdout == ""
            and expected_err in proc.stderr
            and not dws_invoked
            and not orca_calls
        )
        if not case_ok:
            errors.append(f"{label} failed: rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r} dws={dws_invoked}")
        results.append({"case": label, "rc": proc.returncode, "stderr": proc.stderr.strip(), "dws_invoked": dws_invoked})

    return {
        "id": "negative-allowlist-and-dm-only",
        "passed": len(errors) == 0,
        "cases": results,
        "errors": errors,
    }


def check_negative_agent_pane_and_direct_handle(run_dir: Path) -> dict[str, object]:
    scratch = run_dir / "scratch"
    errors: list[str] = []
    details: dict[str, object] = {}

    # 1. Agent pane rejected on start
    reset_mock_logs(scratch, {"agent_identity": "codex"})
    p_agent = subprocess.run([sys.executable, "-I", str(BRIDGE_PY), "start", SYNTHETIC_APP_ID],
                             env=isolated_env(run_dir), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    dws_invoked = (scratch / "dws_exec.json").exists()
    if (p_agent.returncode != 1 or p_agent.stdout != ""
            or "Bridge error: Start the bridge in a live, plain-shell Orca terminal." not in p_agent.stderr
            or dws_invoked):
        errors.append(f"agent-pane check failed: rc={p_agent.returncode} err={p_agent.stderr!r} dws={dws_invoked}")
    details["agent_pane"] = {"rc": p_agent.returncode, "stderr": p_agent.stderr.strip(), "dws_invoked": dws_invoked}

    # 2. Direct handle without launcher scope
    reset_mock_logs(scratch, {})
    p_scope = subprocess.run([sys.executable, "-I", str(BRIDGE_PY), "handle", "hi"],
                             env=isolated_env(run_dir, extra={"DWS_ALLOWED_GROUPS": "none", "ORCA_BRIDGE_SCOPE": ""}),
                             stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    if (p_scope.returncode != 1 or p_scope.stdout != ""
            or "Bridge error: Start dws through the bridge launcher so its allowlists are enforced." not in p_scope.stderr
            or read_orca_calls(scratch)):
        errors.append(f"direct-handle check failed: rc={p_scope.returncode} err={p_scope.stderr!r}")
    details["direct_handle"] = {"rc": p_scope.returncode, "stderr": p_scope.stderr.strip()}

    # 3. Invalid timeout without traceback
    reset_mock_logs(scratch, {})
    p_timeout = subprocess.run([sys.executable, "-I", str(BRIDGE_PY), "handle", "hi"],
                               env=isolated_env(run_dir, extra={
                                   "DWS_ALLOWED_GROUPS": "none",
                                   "ORCA_BRIDGE_SCOPE": "d" * 64,
                                   "ORCA_BRIDGE_TIMEOUT": "2m",
                               }),
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    if (p_timeout.returncode != 1 or p_timeout.stdout != ""
            or "Bridge error: Set ORCA_BRIDGE_TIMEOUT to a positive number of seconds." not in p_timeout.stderr
            or "Traceback" in p_timeout.stderr
            or read_orca_calls(scratch)):
        errors.append(f"invalid-timeout check failed: rc={p_timeout.returncode} err={p_timeout.stderr!r}")
    details["invalid_timeout"] = {"rc": p_timeout.returncode, "stderr": p_timeout.stderr.strip()}

    return {
        "id": "negative-agent-pane-and-direct-handle",
        "passed": len(errors) == 0,
        "details": details,
        "errors": errors,
    }


def check_negative_concurrent_lock(run_dir: Path) -> dict[str, object]:
    scratch = run_dir / "scratch"
    state_dir = scratch / "state"
    pids_dir = scratch / "pids"
    scope = "e" * 64
    lock_file = state_dir / f"bridge-state-{scope}.lock"
    ready_file = scratch / "lock_holder_ready.txt"
    pid_file = pids_dir / "lock-holder.pid"
    ready_file.unlink(missing_ok=True)
    reset_mock_logs(scratch, {})

    holder = subprocess.Popen(
        [str(scratch / "bin" / "lock-holder"), str(lock_file), str(ready_file)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    pid_file.write_text(str(holder.pid), encoding="utf-8")

    errors: list[str] = []
    proc_result = None
    released = False
    try:
        deadline = time.monotonic() + 5.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        if not ready_file.exists():
            errors.append("lock-holder helper did not become ready")
        else:
            env = isolated_env(run_dir, extra={
                "DWS_ALLOWED_GROUPS": "none",
                "ORCA_BRIDGE_SCOPE": scope,
            })
            proc_result = subprocess.run(
                [sys.executable, "-I", str(BRIDGE_PY), "handle", "concurrent msg"],
                env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
            )
            if proc_result.returncode != 1 or proc_result.stdout != "":
                errors.append(f"expected rc=1 empty stdout, got rc={proc_result.returncode} out={proc_result.stdout!r}")
            if "Bridge error: The bridge is busy with another message. This message was not forwarded." not in proc_result.stderr:
                errors.append(f"unexpected busy stderr: {proc_result.stderr!r}")
            if read_orca_calls(scratch):
                errors.append("concurrent request unexpectedly called orca")
    finally:
        holder.terminate()
        try:
            holder.wait(timeout=3)
        except subprocess.TimeoutExpired:
            holder.kill()
            try:
                holder.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        released = not pid_alive(holder.pid)
        if released:
            pid_file.unlink(missing_ok=True)
        else:
            errors.append(f"lock-holder pid {holder.pid} did not terminate cleanly")

    return {
        "id": "negative-concurrent-lock",
        "passed": len(errors) == 0,
        "returncode": proc_result.returncode if proc_result else None,
        "stderr": proc_result.stderr.strip() if proc_result else "",
        "holder_pid": holder.pid,
        "holder_released": released,
        "errors": errors,
    }


ALL_CHECKS = [
    ("unittest", check_unittest),
    ("launcher-happy", check_launcher_happy),
    ("handle-relay-and-reuse", check_handle_relay_and_reuse),
    ("pending-timeout-and-recovery", check_pending_timeout_and_recovery),
    ("pending-reset-and-stale-chat", check_pending_reset_and_stale_chat),
    ("negative-allowlist-and-dm-only", check_negative_allowlist_and_dm_only),
    ("negative-agent-pane-and-direct-handle", check_negative_agent_pane_and_direct_handle),
    ("negative-concurrent-lock", check_negative_concurrent_lock),
]


def cmd_run(run_dir: Path, only: list[str] | None, skip_unittest: bool) -> int:
    evidence_dir = run_dir / "evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)

    selected = []
    skipped = []
    only_set = set(only) if only is not None else None
    for name, fn in ALL_CHECKS:
        if skip_unittest and name == "unittest":
            skipped.append({"id": name, "reason": "--skip-unittest"})
            continue
        if only_set is not None and name not in only_set:
            skipped.append({"id": name, "reason": "filtered out by --only"})
            continue
        selected.append((name, fn))

    if not selected:
        report = {
            "finished_at": now_iso(),
            "run_dir": str(run_dir),
            "verdict": "UNVERIFIED",
            "reason": "0 checks executed (all checks skipped or filter matched nothing).",
            "executed": 0,
            "passed": 0,
            "failed": 0,
            "skipped": skipped,
            "results": [],
        }
        write_json(evidence_dir / "report.json", report)
        print("VERDICT: UNVERIFIED (0 checks executed; exit 2)")
        return 2

    results = []
    for name, fn in selected:
        res = fn(run_dir)
        results.append(res)
        mark = "PASS" if res["passed"] else "FAIL"
        print(f"  [{mark}] {name}")
        if not res["passed"]:
            for err in res.get("errors", []):
                print(f"         - {err}")

    passed_count = sum(1 for r in results if r["passed"])
    failed_count = len(results) - passed_count
    verdict = "VERIFIED" if failed_count == 0 else "NOT_VERIFIED"

    report = {
        "finished_at": now_iso(),
        "run_dir": str(run_dir),
        "verdict": verdict,
        "executed": len(results),
        "passed": passed_count,
        "failed": failed_count,
        "skipped": skipped,
        "results": results,
    }
    write_json(evidence_dir / "report.json", report)

    summary_lines = [
        f"verdict: {verdict}",
        f"executed: {len(results)} passed: {passed_count} failed: {failed_count} skipped: {len(skipped)}",
        f"evidence: {evidence_dir / 'report.json'}",
    ]
    (evidence_dir / "summary.txt").write_text("\n".join(summary_lines) + "\n", encoding="utf-8")
    print(f"VERDICT: {verdict} ({passed_count}/{len(results)} passed, {len(skipped)} skipped)")
    print(f"EVIDENCE: {evidence_dir / 'report.json'}")
    return 0 if failed_count == 0 else 1


def cmd_cleanup(run_dir: Path) -> int:
    scratch = run_dir / "scratch"
    pids_dir = scratch / "pids"
    evidence_dir = run_dir / "evidence"
    stopped: list[dict[str, object]] = []
    still_alive: list[int] = []

    if pids_dir.is_dir():
        for pid_file in sorted(pids_dir.glob("*.pid")):
            raw = pid_file.read_text(encoding="utf-8").strip()
            if not raw.isdigit():
                continue
            pid = int(raw)
            ok = stop_pid(pid)
            stopped.append({"pid_file": pid_file.name, "pid": pid, "released": ok})
            if not ok:
                still_alive.append(pid)

    if scratch.exists():
        shutil.rmtree(scratch)

    evidence_files = sorted(str(p.relative_to(run_dir)) for p in evidence_dir.rglob("*") if p.is_file()) if evidence_dir.is_dir() else []
    print(f"CLEANUP: scratch_removed={not scratch.exists()} stopped_pids={len(stopped)} evidence_files={len(evidence_files)}")
    for item in evidence_files:
        print(f"  PRESERVED: {run_dir / item}")
    if still_alive:
        print(f"CLEANUP ERROR: failed to release PIDs {still_alive}", file=sys.stderr)
        return 1
    if not evidence_files:
        print("CLEANUP WARNING: no evidence files present after cleanup", file=sys.stderr)
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Isolated verification harness for orca-dingtalk-bridge.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Create isolated run workspace with mock orca/dws binaries.")
    p_init.add_argument("--run-dir", default=None)

    p_doc = sub.add_parser("doctor", help="Read-only preflight check of isolated environment.")
    p_doc.add_argument("--run-dir", required=True)

    p_run = sub.add_parser("run", help="Run verification checks and write evidence.")
    p_run.add_argument("--run-dir", required=True)
    p_run.add_argument("--only", default=None, help="Comma-separated check IDs to run.")
    p_run.add_argument("--skip-unittest", action="store_true")

    p_clean = sub.add_parser("cleanup", help="Stop run-owned PIDs and remove scratch while preserving evidence.")
    p_clean.add_argument("--run-dir", required=True)

    p_all = sub.add_parser("all", help="Run init -> doctor -> run -> cleanup (always cleaning scratch).")
    p_all.add_argument("--run-dir", default=None)
    p_all.add_argument("--only", default=None, help="Comma-separated check IDs to run.")
    p_all.add_argument("--skip-unittest", action="store_true")

    args = parser.parse_args(argv)

    if args.command == "init":
        return cmd_init(make_run_dir(args.run_dir))
    if args.command == "doctor":
        return cmd_doctor(make_run_dir(args.run_dir))
    if args.command == "run":
        only = [x.strip() for x in args.only.split(",") if x.strip()] if args.only is not None else None
        return cmd_run(make_run_dir(args.run_dir), only, args.skip_unittest)
    if args.command == "cleanup":
        return cmd_cleanup(make_run_dir(args.run_dir))
    if args.command == "all":
        run_dir = make_run_dir(args.run_dir)
        rc = cmd_init(run_dir)
        if rc != 0:
            return rc
        try:
            doc_rc = cmd_doctor(run_dir)
            if doc_rc != 0:
                return doc_rc
            only = [x.strip() for x in args.only.split(",") if x.strip()] if args.only is not None else None
            rc = cmd_run(run_dir, only, args.skip_unittest)
        finally:
            clean_rc = cmd_cleanup(run_dir)
        return rc if rc != 0 else clean_rc
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
