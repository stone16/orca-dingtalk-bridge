#!/usr/bin/env python3
"""Isolated end-to-end verification harness for stone16/orca-dingtalk-bridge.

Drives the real `bridge.py start` and `bridge.py handle` CLI entry points against
ownership-verified synthetic `orca` and `dws` binaries in a disposable run
directory. Never inherits system `PATH` for `orca`/`dws`, never falls back to
real clients, and never connects to live Orca desktop, live DingTalk/`dws`, or
`~/.orca-dingtalk-bridge`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
BRIDGE_PY = REPO_ROOT / "bridge.py"
TEST_BRIDGE_PY = REPO_ROOT / "test_bridge.py"
DEFAULT_BASE_DIR = Path(tempfile.gettempdir()) / "orca-dingtalk-bridge-verify"

HARNESS_ID = "orca-dingtalk-bridge-verify"
HARNESS_SCHEMA_VERSION = 1

SYNTHETIC_OWNER = "synthetic-owner-001"
SYNTHETIC_APP_ID = "app-verify-001"
SYNTHETIC_TERMINAL = "term_verify_001"
SYNTHETIC_BOT = "SyntheticBot"

FAKE_ORCA_TEMPLATE = """#!{python_exe}
# VERIFY_OWNER_TOKEN={owner_token}
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
run_scratch = Path(os.environ["VERIFY_SCRATCH_DIR"])
scenario_path = run_scratch / "orca_scenario.json"
calls_path = run_scratch / "orca_calls.jsonl"
counter_path = run_scratch / "orca_send_count.txt"

scenario = json.loads(scenario_path.read_text(encoding="utf-8")) if scenario_path.exists() else {{}}
body = sys.stdin.read() if "--body-file" in args else None

with calls_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"args": args, "body": body}}) + "\\n")

if "--environment" not in args or args[args.index("--environment") + 1] != "local" or "--json" not in args:
    print(json.dumps({{"ok": False, "error": {{"code": "invalid_flags", "message": "missing --environment local --json"}}}}))
    sys.exit(1)

if args[:2] == ["terminal", "show"]:
    term = args[args.index("--terminal") + 1]
    terminal_obj = {{"handle": term}}
    if scenario.get("agent_identity"):
        terminal_obj["agentIdentity"] = scenario["agent_identity"]
    print(json.dumps({{"ok": True, "result": {{"terminal": terminal_obj}}}}))
    sys.exit(0)

if args[:2] == ["orchestration", "send"]:
    if scenario.get("send_error"):
        err = scenario["send_error"]
        print(json.dumps({{"ok": False, "error": err}}))
        sys.exit(1)
    count = int(counter_path.read_text(encoding="utf-8")) if counter_path.exists() else 0
    count += 1
    counter_path.write_text(str(count), encoding="utf-8")
    msg_id = scenario.get("next_message_id") or f"req-verify-{{count}}"
    print(json.dumps({{"ok": True, "result": {{"messageId": msg_id}}}}))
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
    ordered = sorted(messages, key=lambda row: -row["sequence"])[:limit]
    print(json.dumps({{"ok": True, "result": {{"messages": ordered}}}}))
    sys.exit(0)

print(json.dumps({{"ok": False, "error": {{"code": "unexpected_command", "message": " ".join(args)}}}}))
sys.exit(1)
"""

FAKE_DWS_TEMPLATE = """#!{python_exe}
# VERIFY_OWNER_TOKEN={owner_token}
import json
import os
import sys
from pathlib import Path

run_scratch = Path(os.environ["VERIFY_SCRATCH_DIR"])
record_path = run_scratch / "dws_exec.json"
record = {{
    "argv": sys.argv[1:],
    "env": {{
        "DWS_ALLOWED_USERS": os.environ.get("DWS_ALLOWED_USERS"),
        "DWS_ALLOWED_GROUPS": os.environ.get("DWS_ALLOWED_GROUPS"),
        "ORCA_BRIDGE_SCOPE": os.environ.get("ORCA_BRIDGE_SCOPE"),
    }},
}}
record_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
"""

LOCK_HOLDER_TEMPLATE = """#!{python_exe}
# VERIFY_OWNER_TOKEN={owner_token}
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
        return Path(os.path.abspath(os.path.expanduser(explicit)))
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return (DEFAULT_BASE_DIR / f"run-{stamp}-{os.getpid()}").resolve()


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_manifest(run_dir: Path) -> dict[str, object] | None:
    manifest_path = run_dir / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or data.get("harness") != HARNESS_ID:
        return None
    return data


def scratch_owned_by_run(run_dir: Path, manifest: dict[str, object] | None) -> bool:
    if not manifest:
        return False
    token = manifest.get("scratch_token")
    if not isinstance(token, str) or not token:
        return False
    owner_file = run_dir / "scratch" / ".verify-owner"
    if not owner_file.is_file():
        return False
    try:
        return owner_file.read_text(encoding="utf-8").strip() == token
    except OSError:
        return False


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def pid_command_line(pid: int, *, home_dir: Path, tmp_dir: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "command="],
            env={"PATH": "/bin", "HOME": str(home_dir), "TMPDIR": str(tmp_dir)},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    line = proc.stdout.strip()
    return line or None


def pid_matches_owner(pid: int, owner_token: str, *, home_dir: Path, tmp_dir: Path) -> bool:
    cmdline = pid_command_line(pid, home_dir=home_dir, tmp_dir=tmp_dir)
    if not cmdline:
        return False
    return "lock-holder" in cmdline and owner_token in cmdline


def stop_owned_pid(pid: int, owner_token: str, *, home_dir: Path, tmp_dir: Path, timeout: float = 3.0) -> tuple[bool, str]:
    if not pid_alive(pid):
        return True, "already_exited"
    if not pid_matches_owner(pid, owner_token, home_dir=home_dir, tmp_dir=tmp_dir):
        return True, "skipped_unowned_pid"
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True, "already_exited"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_alive(pid) or not pid_matches_owner(pid, owner_token, home_dir=home_dir, tmp_dir=tmp_dir):
            return True, "terminated"
        time.sleep(0.05)
    if pid_matches_owner(pid, owner_token, home_dir=home_dir, tmp_dir=tmp_dir):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            return True, "terminated"
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if not pid_alive(pid) or not pid_matches_owner(pid, owner_token, home_dir=home_dir, tmp_dir=tmp_dir):
                return True, "killed"
            time.sleep(0.05)
    return (not pid_alive(pid) or not pid_matches_owner(pid, owner_token, home_dir=home_dir, tmp_dir=tmp_dir)), "failed_to_stop"


def cmd_init(run_dir: Path) -> int:
    if run_dir.is_symlink():
        print(
            f"INIT REFUSED: {run_dir} is a symlink. Use a fresh --run-dir.",
            file=sys.stderr,
        )
        return 1

    manifest_path = run_dir / "manifest.json"
    if manifest_path.exists() or manifest_path.is_symlink():
        print(
            f"INIT REFUSED: {manifest_path} already exists. Use a fresh --run-dir for each run.",
            file=sys.stderr,
        )
        return 1

    if run_dir.exists():
        if not run_dir.is_dir():
            print(
                f"INIT REFUSED: {run_dir} exists and is not a directory. Use a fresh --run-dir.",
                file=sys.stderr,
            )
            return 1
        if any(run_dir.iterdir()):
            print(
                f"INIT REFUSED: {run_dir} is not empty. Use a fresh --run-dir for each run.",
                file=sys.stderr,
            )
            return 1
    else:
        run_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.mkdir(run_dir, 0o700)
        except FileExistsError:
            print(
                f"INIT REFUSED: {run_dir} was created concurrently. Use a fresh --run-dir.",
                file=sys.stderr,
            )
            return 1

    owner_token = uuid.uuid4().hex
    scratch = run_dir / "scratch"
    evidence_dir = run_dir / "evidence"
    manifest = {
        "harness": HARNESS_ID,
        "schema_version": HARNESS_SCHEMA_VERSION,
        "created_at": now_iso(),
        "repo_root": str(REPO_ROOT),
        "bridge_py": str(BRIDGE_PY),
        "run_dir": str(run_dir),
        "scratch_dir": str(scratch),
        "evidence_dir": str(evidence_dir),
        "scratch_token": owner_token,
    }

    # Atomically claim manifest.json with O_CREAT | O_EXCL | O_NOFOLLOW so concurrent
    # or repeated init calls on the same run_dir never overwrite an existing manifest.
    open_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(manifest_path, open_flags, 0o600)
    except (FileExistsError, OSError) as exc:
        print(
            f"INIT REFUSED: cannot exclusively create {manifest_path} ({exc}). "
            "Use a fresh --run-dir for each run.",
            file=sys.stderr,
        )
        return 1

    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())

    bindir = scratch / "bin"
    state_dir = scratch / "state"
    pids_dir = scratch / "pids"
    home_dir = scratch / "home"
    unittest_home_dir = scratch / "unittest-home"
    tmp_dir = scratch / "tmp"

    os.mkdir(scratch, 0o700)
    os.mkdir(evidence_dir, 0o700)
    for d in (bindir, state_dir, pids_dir, home_dir, unittest_home_dir, tmp_dir):
        os.mkdir(d, 0o700)

    (scratch / ".verify-owner").write_text(owner_token + "\n", encoding="utf-8")

    python_exe = str(Path(sys.executable).resolve())
    python_shim = bindir / "python3"
    python_shim.symlink_to(python_exe)

    for name, template in (
        ("orca", FAKE_ORCA_TEMPLATE),
        ("dws", FAKE_DWS_TEMPLATE),
        ("lock-holder", LOCK_HOLDER_TEMPLATE),
    ):
        target = bindir / name
        target.write_text(
            template.format(python_exe=python_exe, owner_token=owner_token),
            encoding="utf-8",
        )
        target.chmod(0o700)

    print(f"RUN_DIR={run_dir}")
    return 0


def isolated_env(run_dir: Path, extra: dict[str, str | None] | None = None) -> dict[str, str]:
    scratch = run_dir / "scratch"
    bindir = scratch / "bin"
    state_dir = scratch / "state"
    home_dir = scratch / "home"
    tmp_dir = scratch / "tmp"
    home_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Strictly isolate PATH to scratch/bin and HOME/TMPDIR to empty temp dirs inside scratch
    # so real system `orca`, `dws`, or host `~/.orca-dingtalk-bridge` can never be resolved.
    env: dict[str, str] = {
        "PATH": str(bindir),
        "HOME": str(home_dir),
        "TMPDIR": str(tmp_dir),
        "VERIFY_SCRATCH_DIR": str(scratch),
        "DINGTALK_OWNER_USER_ID": SYNTHETIC_OWNER,
        "DWS_ALLOWED_USERS": SYNTHETIC_OWNER,
        "ORCA_TERMINAL_HANDLE": SYNTHETIC_TERMINAL,
        "ORCA_BRIDGE_BOT": SYNTHETIC_BOT,
        "ORCA_BRIDGE_TIMEOUT": "5",
        "ORCA_BRIDGE_STATE_DIR": str(state_dir),
    }
    if extra:
        for k, v in extra.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
    return env


def isolated_unittest_env(run_dir: Path) -> dict[str, str]:
    scratch = run_dir / "scratch"
    bindir = scratch / "bin"
    home_dir = scratch / "unittest-home"
    tmp_dir = scratch / "tmp"
    if home_dir.exists():
        shutil.rmtree(home_dir)
    home_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return {
        "PATH": str(bindir),
        "HOME": str(home_dir),
        "TMPDIR": str(tmp_dir),
        "VERIFY_SCRATCH_DIR": str(scratch),
    }


def verify_mock_binary(path: Path, expected_token: str | None) -> tuple[bool, str]:
    if not expected_token:
        return False, "missing owner token"
    if not path.is_file() or not os.access(path, os.X_OK):
        return False, f"missing or non-executable: {path}"
    try:
        head = path.read_text(encoding="utf-8")[:512]
    except OSError as exc:
        return False, f"unreadable: {exc}"
    marker = f"# VERIFY_OWNER_TOKEN={expected_token}"
    if marker not in head:
        return False, f"owner token mismatch in {path}"
    return True, f"owned={path}"


def evaluate_doctor(run_dir: Path, *, write_evidence: bool = True) -> tuple[bool, dict[str, object]]:
    scratch = run_dir / "scratch"
    bindir = scratch / "bin"
    state_dir = scratch / "state"
    evidence_dir = run_dir / "evidence"

    manifest = load_manifest(run_dir)
    owner_token = manifest.get("scratch_token") if isinstance(manifest, dict) else None
    if not isinstance(owner_token, str):
        owner_token = None

    checks: list[dict[str, object]] = []

    def record(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})

    record(
        "python_version",
        sys.version_info >= (3, 10),
        f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
    )
    record("bridge_exists", BRIDGE_PY.is_file(), str(BRIDGE_PY))
    record("test_bridge_exists", TEST_BRIDGE_PY.is_file(), str(TEST_BRIDGE_PY))
    record("bridge_path_no_whitespace", not any(ch.isspace() for ch in str(BRIDGE_PY)), str(BRIDGE_PY))
    record(
        "run_initialized_and_owned",
        scratch_owned_by_run(run_dir, manifest),
        f"manifest={manifest is not None}, scratch_owner_match={scratch_owned_by_run(run_dir, manifest)}",
    )

    isolated_path = str(bindir)
    resolved_orca = shutil.which("orca", path=isolated_path) if bindir.is_dir() else None
    resolved_dws = shutil.which("dws", path=isolated_path) if bindir.is_dir() else None
    resolved_python = shutil.which("python3", path=isolated_path) if bindir.is_dir() else None
    expected_orca = str(bindir / "orca")
    expected_dws = str(bindir / "dws")
    expected_python = str(bindir / "python3")

    orca_owned, orca_detail = verify_mock_binary(bindir / "orca", owner_token)
    dws_owned, dws_detail = verify_mock_binary(bindir / "dws", owner_token)

    record(
        "isolated_orca_on_path",
        resolved_orca == expected_orca and orca_owned,
        f"resolved={resolved_orca}; {orca_detail}",
    )
    record(
        "isolated_dws_on_path",
        resolved_dws == expected_dws and dws_owned,
        f"resolved={resolved_dws}; {dws_detail}",
    )
    record(
        "isolated_python3_on_path",
        resolved_python == expected_python,
        f"resolved={resolved_python}",
    )
    record("strict_isolated_path_only", os.pathsep not in isolated_path, f"PATH={isolated_path}")

    real_home = Path.home().resolve()
    home_dir = scratch / "home"
    unittest_home_dir = scratch / "unittest-home"
    record(
        "isolated_home_dirs",
        home_dir.is_dir()
        and unittest_home_dir.is_dir()
        and home_dir.resolve() != real_home
        and unittest_home_dir.resolve() != real_home,
        f"home={home_dir}, unittest_home={unittest_home_dir}",
    )

    real_default_state = Path("~/.orca-dingtalk-bridge").expanduser().resolve()
    state_isolated = state_dir.is_dir() and state_dir.resolve() != real_default_state
    record("isolated_state_dir", state_isolated, f"state_dir={state_dir}")

    all_ok = all(bool(item["ok"]) for item in checks)
    payload: dict[str, object] = {
        "checked_at": now_iso(),
        "run_dir": str(run_dir),
        "healthy": all_ok,
        "checks": checks,
    }
    if write_evidence and (evidence_dir.is_dir() or manifest is not None):
        evidence_dir.mkdir(parents=True, exist_ok=True)
        write_json(evidence_dir / "doctor.json", payload)
    return all_ok, payload


def cmd_doctor(run_dir: Path) -> int:
    all_ok, payload = evaluate_doctor(run_dir, write_evidence=True)
    checks = payload["checks"]
    assert isinstance(checks, list)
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


def parse_unittest_counts(stderr: str) -> tuple[int | None, int]:
    ran_match = re.search(r"^Ran (\d+) tests? in ", stderr, re.MULTILINE)
    ran_count = int(ran_match.group(1)) if ran_match else None
    skipped_match = re.search(r"skipped=(\d+)", stderr)
    skipped_count = int(skipped_match.group(1)) if skipped_match else 0
    return ran_count, skipped_count


def check_unittest(run_dir: Path) -> dict[str, object]:
    scratch = run_dir / "scratch"
    reset_mock_logs(scratch, {})
    env = isolated_unittest_env(run_dir)
    cmd = [sys.executable, "-I", "-B", "-m", "unittest", "discover", "-s", ".", "-v"]
    proc = subprocess.run(cmd, cwd=REPO_ROOT, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    ran_count, skipped_count = parse_unittest_counts(proc.stderr)
    effective_executed = (ran_count - skipped_count) if ran_count is not None else 0

    errors: list[str] = []
    if ran_count == 0 or (proc.returncode == 0 and effective_executed <= 0):
        status = "unverified"
        errors.append(
            f"unittest executed 0 non-skipped tests (ran={ran_count}, skipped={skipped_count}, rc={proc.returncode})"
        )
    elif proc.returncode == 0 and re.search(r"^OK\b", proc.stderr, re.MULTILINE) and effective_executed > 0:
        status = "passed"
    else:
        status = "failed"
        errors.append(f"unittest failed (rc={proc.returncode}, ran={ran_count}, skipped={skipped_count})")

    return {
        "id": "unittest",
        "status": status,
        "passed": status == "passed",
        "command": " ".join(cmd),
        "env_isolation": {"PATH": env["PATH"], "HOME": env["HOME"], "TMPDIR": env["TMPDIR"]},
        "returncode": proc.returncode,
        "ran_tests": ran_count,
        "skipped_tests": skipped_count,
        "effective_executed": effective_executed,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "errors": errors,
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

    expected_show_args = ["terminal", "show", "--terminal", SYNTHETIC_TERMINAL, "--environment", "local", "--json"]
    if len(orca_calls) != 1 or orca_calls[0]["args"] != expected_show_args:
        errors.append(f"expected exact terminal show call {expected_show_args}, got {orca_calls}")

    return {
        "id": "launcher-happy",
        "status": "passed" if not errors else "failed",
        "passed": len(errors) == 0,
        "command": " ".join(cmd),
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "dws_exec": dws_record,
        "orca_calls": orca_calls,
        "errors": errors,
    }


def check_handle_relay_and_reuse(run_dir: Path) -> dict[str, object]:
    scratch = run_dir / "scratch"
    state_dir = scratch / "state"

    reset_mock_logs(scratch, {})
    base_env = isolated_env(run_dir)
    start_proc = subprocess.run(
        [sys.executable, "-I", str(BRIDGE_PY), "start", SYNTHETIC_APP_ID],
        env=base_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    dws_record_path = scratch / "dws_exec.json"
    if start_proc.returncode != 0 or not dws_record_path.exists():
        return {
            "id": "handle-relay-and-reuse",
            "status": "failed",
            "passed": False,
            "start_rc": start_proc.returncode,
            "start_stderr": start_proc.stderr,
            "errors": [f"launcher failed before relay test (rc={start_proc.returncode}, stderr={start_proc.stderr!r})"],
        }

    dws_record = json.loads(dws_record_path.read_text(encoding="utf-8"))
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
    t1 = subprocess.run(
        [*agent_cmd, "hello from synthetic DM"],
        env=handle_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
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
    t2 = subprocess.run(
        [*agent_cmd, flag_msg],
        env=handle_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    t2_calls = read_orca_calls(scratch)
    t2_state_reread = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else None

    errors: list[str] = []
    if (t1.returncode, t1.stdout, t1.stderr) != (0, "**Synthetic reply 1**\n", ""):
        errors.append(f"turn 1 mismatch: rc={t1.returncode} out={t1.stdout!r} err={t1.stderr!r}")
    t1_sends = [c for c in t1_calls if c["args"][:2] == ["orchestration", "send"]]
    expected_t1_args = [
        "orchestration", "send",
        "--to", f"bot:{SYNTHETIC_BOT}",
        "--from", SYNTHETIC_TERMINAL,
        "--chat", "new",
        "--type", "question",
        "--subject", "DingTalk bridge",
        "--body-file", "-",
        "--environment", "local",
        "--json",
    ]
    if len(t1_sends) != 1:
        errors.append(f"expected 1 send on turn 1, got {len(t1_sends)}")
    else:
        s1 = t1_sends[0]
        if s1["args"] != expected_t1_args:
            errors.append(f"turn 1 send args mismatch: {s1['args']} != {expected_t1_args}")
        if not (s1["body"] or "").endswith("\n\nhello from synthetic DM"):
            errors.append("turn 1 body missing user text")
        if "Keep credentials, tokens, secrets" not in (s1["body"] or ""):
            errors.append("turn 1 body missing privacy instruction prefix")
    if t1_state_reread != {"chat": "chat_verify_1"}:
        errors.append(f"turn 1 state reread mismatch: {t1_state_reread}")

    if (t2.returncode, t2.stdout, t2.stderr) != (0, "**Synthetic reply 2**\n", ""):
        errors.append(f"turn 2 mismatch: rc={t2.returncode} out={t2.stdout!r} err={t2.stderr!r}")
    t2_sends = [c for c in t2_calls if c["args"][:2] == ["orchestration", "send"]]
    expected_t2_args = [
        "orchestration", "send",
        "--to", f"bot:{SYNTHETIC_BOT}",
        "--from", SYNTHETIC_TERMINAL,
        "--chat", "chat_verify_1",
        "--type", "question",
        "--subject", "DingTalk bridge",
        "--body-file", "-",
        "--environment", "local",
        "--json",
    ]
    if len(t2_sends) != 1:
        errors.append(f"expected 1 send on turn 2, got {len(t2_sends)}")
    else:
        s2 = t2_sends[0]
        if s2["args"] != expected_t2_args:
            errors.append(f"turn 2 send args mismatch: {s2['args']} != {expected_t2_args}")
        if "--help" in s2["args"]:
            errors.append("flag-like message leaked into orca argv")
        if not (s2["body"] or "").endswith("\n\n" + flag_msg):
            errors.append("turn 2 body did not preserve flag-like message verbatim")
    if t2_state_reread != {"chat": "chat_verify_1"}:
        errors.append(f"turn 2 state reread mismatch: {t2_state_reread}")

    return {
        "id": "handle-relay-and-reuse",
        "status": "passed" if not errors else "failed",
        "passed": len(errors) == 0,
        "turn1": {
            "rc": t1.returncode,
            "stdout": t1.stdout,
            "stderr": t1.stderr,
            "state_reread": t1_state_reread,
            "orca_calls": t1_calls,
        },
        "turn2": {
            "rc": t2.returncode,
            "stdout": t2.stdout,
            "stderr": t2.stderr,
            "state_reread": t2_state_reread,
            "orca_calls": t2_calls,
        },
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
        "ORCA_BRIDGE_TIMEOUT": "2",
    })

    # Turn 1: send succeeds, reply does not arrive before 2s timeout.
    reset_mock_logs(scratch, {
        "next_message_id": "req-slow-1",
        "inbox_messages": [make_mail("req-old", 5, "chat_verify_1", "old")],
    })
    t1 = subprocess.run(
        [sys.executable, "-I", str(BRIDGE_PY), "handle", "slow question"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    t1_calls = read_orca_calls(scratch)
    state_after_timeout = json.loads(state_file.read_text(encoding="utf-8"))

    # Turn 2: reply now present in inbox; next message collects without resending.
    reset_mock_logs(scratch, {
        "inbox_messages": [
            make_mail("req-old", 5, "chat_verify_1", "old"),
            make_mail("req-slow-1", 15, "chat_verify_1", "**Late synthetic answer**"),
        ],
    })
    t2 = subprocess.run(
        [sys.executable, "-I", str(BRIDGE_PY), "handle", "ping"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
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
        "status": "passed" if not errors else "failed",
        "passed": len(errors) == 0,
        "timeout_turn": {
            "rc": t1.returncode,
            "stderr": t1.stderr.strip(),
            "state_reread": state_after_timeout,
            "orca_calls": t1_calls,
        },
        "recovery_turn": {
            "rc": t2.returncode,
            "stdout": t2.stdout,
            "state_reread": state_after_recovery,
            "orca_calls": t2_calls,
        },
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
    r_reset = subprocess.run(
        [sys.executable, "-I", str(BRIDGE_PY), "handle", "  重置  "],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    reset_calls = read_orca_calls(scratch)
    state_after_reset = json.loads(state_file.read_text(encoding="utf-8"))

    # Part B: Definite stale chat rejection clears both pending and chat on disk.
    reset_mock_logs(scratch, {
        "inbox_messages": [],
        "send_error": {"code": "bot_chat_not_found", "message": "chat deleted"},
    })
    r_stale = subprocess.run(
        [sys.executable, "-I", str(BRIDGE_PY), "handle", "after deleted chat"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    stale_calls = read_orca_calls(scratch)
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
        "status": "passed" if not errors else "failed",
        "passed": len(errors) == 0,
        "reset": {"rc": r_reset.returncode, "stdout": r_reset.stdout, "state_reread": state_after_reset, "orca_calls": reset_calls},
        "stale_chat": {"rc": r_stale.returncode, "stderr": r_stale.stderr.strip(), "state_reread": state_after_stale, "orca_calls": stale_calls},
        "errors": errors,
    }


def check_negative_allowlist_and_dm_only(run_dir: Path) -> dict[str, object]:
    scratch = run_dir / "scratch"
    cases: list[tuple[str, dict[str, str | None], str]] = [
        (
            "empty-owner",
            {"DINGTALK_OWNER_USER_ID": "", "DWS_ALLOWED_USERS": ""},
            "Bridge error: Set DWS_ALLOWED_USERS to exactly the staff ID in DINGTALK_OWNER_USER_ID.",
        ),
        (
            "mismatched-allowed-users",
            {"DWS_ALLOWED_USERS": "other-user-999"},
            "Bridge error: Set DWS_ALLOWED_USERS to exactly the staff ID in DINGTALK_OWNER_USER_ID.",
        ),
        (
            "multi-user-allowlist",
            {"DWS_ALLOWED_USERS": f"{SYNTHETIC_OWNER},stranger"},
            "Bridge error: Set DWS_ALLOWED_USERS to exactly the staff ID in DINGTALK_OWNER_USER_ID.",
        ),
        (
            "legacy-allowed-users",
            {"DINGTALK_ALLOWED_USERS": SYNTHETIC_OWNER},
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
        proc = subprocess.run(
            [sys.executable, "-I", str(BRIDGE_PY), "start", SYNTHETIC_APP_ID],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )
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
            errors.append(
                f"{label} failed: rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r} "
                f"dws={dws_invoked} orca_calls={len(orca_calls)}"
            )
        results.append({
            "case": label,
            "rc": proc.returncode,
            "stderr": proc.stderr.strip(),
            "dws_invoked": dws_invoked,
            "orca_call_count": len(orca_calls),
        })

    return {
        "id": "negative-allowlist-and-dm-only",
        "status": "passed" if not errors else "failed",
        "passed": len(errors) == 0,
        "cases": results,
        "errors": errors,
    }


def check_negative_agent_pane_and_direct_handle(run_dir: Path) -> dict[str, object]:
    scratch = run_dir / "scratch"
    errors: list[str] = []
    details: dict[str, object] = {}

    # 1. Agent pane rejected on start (only terminal show permitted; no send and no dws)
    reset_mock_logs(scratch, {"agent_identity": "codex"})
    p_agent = subprocess.run(
        [sys.executable, "-I", str(BRIDGE_PY), "start", SYNTHETIC_APP_ID],
        env=isolated_env(run_dir),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    dws_invoked = (scratch / "dws_exec.json").exists()
    agent_orca_calls = read_orca_calls(scratch)
    expected_show_args = ["terminal", "show", "--terminal", SYNTHETIC_TERMINAL, "--environment", "local", "--json"]
    if (
        p_agent.returncode != 1
        or p_agent.stdout != ""
        or "Bridge error: Start the bridge in a live, plain-shell Orca terminal." not in p_agent.stderr
        or dws_invoked
        or len(agent_orca_calls) != 1
        or agent_orca_calls[0]["args"] != expected_show_args
    ):
        errors.append(
            f"agent-pane check failed: rc={p_agent.returncode} err={p_agent.stderr!r} "
            f"dws={dws_invoked} orca_calls={agent_orca_calls}"
        )
    details["agent_pane"] = {
        "rc": p_agent.returncode,
        "stderr": p_agent.stderr.strip(),
        "dws_invoked": dws_invoked,
        "orca_calls": agent_orca_calls,
    }

    # 2. Direct handle without launcher scope
    reset_mock_logs(scratch, {})
    p_scope = subprocess.run(
        [sys.executable, "-I", str(BRIDGE_PY), "handle", "hi"],
        env=isolated_env(run_dir, extra={"DWS_ALLOWED_GROUPS": "none", "ORCA_BRIDGE_SCOPE": ""}),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    scope_orca_calls = read_orca_calls(scratch)
    if (
        p_scope.returncode != 1
        or p_scope.stdout != ""
        or "Bridge error: Start dws through the bridge launcher so its allowlists are enforced." not in p_scope.stderr
        or scope_orca_calls
    ):
        errors.append(f"direct-handle check failed: rc={p_scope.returncode} err={p_scope.stderr!r} calls={scope_orca_calls}")
    details["direct_handle"] = {"rc": p_scope.returncode, "stderr": p_scope.stderr.strip(), "orca_calls": scope_orca_calls}

    # 3. Invalid timeout without traceback
    reset_mock_logs(scratch, {})
    p_timeout = subprocess.run(
        [sys.executable, "-I", str(BRIDGE_PY), "handle", "hi"],
        env=isolated_env(run_dir, extra={
            "DWS_ALLOWED_GROUPS": "none",
            "ORCA_BRIDGE_SCOPE": "d" * 64,
            "ORCA_BRIDGE_TIMEOUT": "2m",
        }),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    timeout_orca_calls = read_orca_calls(scratch)
    if (
        p_timeout.returncode != 1
        or p_timeout.stdout != ""
        or "Bridge error: Set ORCA_BRIDGE_TIMEOUT to a positive number of seconds." not in p_timeout.stderr
        or "Traceback" in p_timeout.stderr
        or timeout_orca_calls
    ):
        errors.append(f"invalid-timeout check failed: rc={p_timeout.returncode} err={p_timeout.stderr!r} calls={timeout_orca_calls}")
    details["invalid_timeout"] = {"rc": p_timeout.returncode, "stderr": p_timeout.stderr.strip(), "orca_calls": timeout_orca_calls}

    return {
        "id": "negative-agent-pane-and-direct-handle",
        "status": "passed" if not errors else "failed",
        "passed": len(errors) == 0,
        "details": details,
        "errors": errors,
    }


def check_negative_concurrent_lock(run_dir: Path) -> dict[str, object]:
    scratch = run_dir / "scratch"
    state_dir = scratch / "state"
    pids_dir = scratch / "pids"
    manifest = load_manifest(run_dir) or {}
    owner_token = str(manifest.get("scratch_token", ""))
    scope = "e" * 64
    lock_file = state_dir / f"bridge-state-{scope}.lock"
    ready_file = scratch / "lock_holder_ready.txt"
    pid_file = pids_dir / "lock-holder.pid"
    ready_file.unlink(missing_ok=True)
    reset_mock_logs(scratch, {})

    holder_env = {
        "PATH": str(scratch / "bin"),
        "HOME": str(scratch / "home"),
        "TMPDIR": str(scratch / "tmp"),
    }
    holder = subprocess.Popen(
        [str(scratch / "bin" / "lock-holder"), str(lock_file), str(ready_file), f"--verify-token={owner_token}"],
        env=holder_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    write_json(pid_file, {
        "pid": holder.pid,
        "owner_token": owner_token,
        "started_at": now_iso(),
    })

    errors: list[str] = []
    proc_result = None
    orca_calls: list[dict[str, object]] = []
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
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=15,
            )
            orca_calls = read_orca_calls(scratch)
            if proc_result.returncode != 1 or proc_result.stdout != "":
                errors.append(f"expected rc=1 empty stdout, got rc={proc_result.returncode} out={proc_result.stdout!r}")
            if "Bridge error: The bridge is busy with another message. This message was not forwarded." not in proc_result.stderr:
                errors.append(f"unexpected busy stderr: {proc_result.stderr!r}")
            if orca_calls:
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
        "status": "passed" if not errors else "failed",
        "passed": len(errors) == 0,
        "returncode": proc_result.returncode if proc_result else None,
        "stderr": proc_result.stderr.strip() if proc_result else "",
        "orca_calls": orca_calls,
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
VALID_CHECK_IDS = {name for name, _ in ALL_CHECKS}


def write_summary(evidence_dir: Path, verdict: str, executed: int, passed: int, failed: int, unverified: int, skipped: int) -> None:
    summary_lines = [
        f"verdict: {verdict}",
        f"executed: {executed} passed: {passed} failed: {failed} unverified: {unverified} skipped: {skipped}",
        f"evidence: {evidence_dir / 'report.json'}",
    ]
    (evidence_dir / "summary.txt").write_text("\n".join(summary_lines) + "\n", encoding="utf-8")


def cmd_run(run_dir: Path, only: list[str] | None, skip_unittest: bool) -> int:
    # Enforce isolation preflight before executing any check; refuse uninitialized or cleaned-up run dirs.
    healthy, doctor_payload = evaluate_doctor(run_dir, write_evidence=False)
    if not healthy:
        failed_checks = [c["name"] for c in doctor_payload["checks"] if not c["ok"]]  # type: ignore[index]
        print(
            f"RUN REFUSED: run_dir is uninitialized or unhealthy ({', '.join(failed_checks)}). "
            "Run `verify.py init` and `verify.py doctor` first.",
            file=sys.stderr,
        )
        return 1

    evidence_dir = run_dir / "evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    write_json(evidence_dir / "doctor.json", doctor_payload)

    selected = []
    skipped = []
    unknown_ids: list[str] = []
    if only is not None:
        only_set = set(only)
        unknown_ids = sorted(x for x in only_set if x not in VALID_CHECK_IDS)
    else:
        only_set = None

    for name, fn in ALL_CHECKS:
        if skip_unittest and name == "unittest":
            skipped.append({"id": name, "reason": "--skip-unittest"})
            continue
        if only_set is not None and name not in only_set:
            skipped.append({"id": name, "reason": "filtered out by --only"})
            continue
        selected.append((name, fn))

    if not selected:
        reason = "0 checks executed (all checks skipped or filter matched nothing)."
        if unknown_ids:
            reason += f" Unknown check IDs: {', '.join(unknown_ids)}."
        report = {
            "finished_at": now_iso(),
            "run_dir": str(run_dir),
            "verdict": "UNVERIFIED",
            "reason": reason,
            "executed": 0,
            "passed": 0,
            "failed": 0,
            "unverified": 0,
            "skipped": skipped,
            "unknown_ids": unknown_ids,
            "results": [],
        }
        write_json(evidence_dir / "report.json", report)
        write_summary(evidence_dir, "UNVERIFIED", 0, 0, 0, 0, len(skipped))
        print("VERDICT: UNVERIFIED (0 checks executed; exit 2)")
        return 2

    if unknown_ids:
        reason = f"Unknown check ID(s) in --only: {', '.join(unknown_ids)}"
        report = {
            "finished_at": now_iso(),
            "run_dir": str(run_dir),
            "verdict": "NOT_VERIFIED",
            "reason": reason,
            "executed": 0,
            "passed": 0,
            "failed": len(unknown_ids),
            "unverified": 0,
            "skipped": skipped,
            "unknown_ids": unknown_ids,
            "results": [],
        }
        write_json(evidence_dir / "report.json", report)
        write_summary(evidence_dir, "NOT_VERIFIED", 0, 0, len(unknown_ids), 0, len(skipped))
        print(f"VERDICT: NOT_VERIFIED ({reason})", file=sys.stderr)
        return 1

    results = []
    for name, fn in selected:
        try:
            res = fn(run_dir)
        except Exception as exc:
            res = {
                "id": name,
                "status": "failed",
                "passed": False,
                "errors": [f"Unhandled {type(exc).__name__}: {exc}"],
            }
        results.append(res)
        status = res.get("status") or ("passed" if res.get("passed") else "failed")
        mark = {"passed": "PASS", "unverified": "UNVERIFIED"}.get(str(status), "FAIL")
        print(f"  [{mark}] {name}")
        if status != "passed":
            for err in res.get("errors", []):
                print(f"         - {err}")

    passed_count = sum(1 for r in results if r.get("status") == "passed")
    failed_count = sum(1 for r in results if r.get("status") == "failed")
    unverified_count = sum(1 for r in results if r.get("status") == "unverified")

    if failed_count > 0:
        verdict = "NOT_VERIFIED"
        exit_code = 1
    elif unverified_count > 0 or passed_count == 0:
        verdict = "UNVERIFIED"
        exit_code = 2
    else:
        verdict = "VERIFIED"
        exit_code = 0

    report = {
        "finished_at": now_iso(),
        "run_dir": str(run_dir),
        "verdict": verdict,
        "executed": len(results),
        "passed": passed_count,
        "failed": failed_count,
        "unverified": unverified_count,
        "skipped": skipped,
        "results": results,
    }
    write_json(evidence_dir / "report.json", report)
    write_summary(evidence_dir, verdict, len(results), passed_count, failed_count, unverified_count, len(skipped))
    print(
        f"VERDICT: {verdict} "
        f"({passed_count}/{len(results)} passed, {failed_count} failed, "
        f"{unverified_count} unverified, {len(skipped)} skipped)"
    )
    print(f"EVIDENCE: {evidence_dir / 'report.json'}")
    return exit_code


def cmd_cleanup(run_dir: Path) -> int:
    manifest = load_manifest(run_dir)
    scratch = run_dir / "scratch"
    evidence_dir = run_dir / "evidence"

    if not manifest:
        print(
            f"CLEANUP REFUSED: {run_dir} has no valid {HARNESS_ID} manifest.json; nothing deleted.",
            file=sys.stderr,
        )
        return 1

    owner_token = str(manifest.get("scratch_token", ""))
    if scratch.exists() and not scratch_owned_by_run(run_dir, manifest):
        print(
            f"CLEANUP REFUSED: {scratch} ownership token does not match manifest.json; nothing deleted.",
            file=sys.stderr,
        )
        return 1

    pids_dir = scratch / "pids"
    stopped: list[dict[str, object]] = []
    still_alive: list[int] = []

    if pids_dir.is_dir():
        for pid_file in sorted(pids_dir.glob("*.pid")):
            raw = pid_file.read_text(encoding="utf-8").strip()
            pid: int | None = None
            file_token = owner_token
            if raw.startswith("{"):
                try:
                    info = json.loads(raw)
                    if isinstance(info, dict) and isinstance(info.get("pid"), int):
                        pid = info["pid"]
                        file_token = str(info.get("owner_token") or owner_token)
                except json.JSONDecodeError:
                    pid = None
            elif raw.isdigit():
                pid = int(raw)
            if pid is None:
                continue
            ok, action = stop_owned_pid(
                pid,
                file_token,
                home_dir=scratch / "home",
                tmp_dir=scratch / "tmp",
            )
            stopped.append({"pid_file": pid_file.name, "pid": pid, "action": action, "released": ok})
            if not ok:
                still_alive.append(pid)

    if scratch.exists():
        shutil.rmtree(scratch)

    evidence_files = (
        sorted(str(p.relative_to(run_dir)) for p in evidence_dir.rglob("*") if p.is_file())
        if evidence_dir.is_dir()
        else []
    )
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
