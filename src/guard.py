#!/usr/bin/env python3
"""Best-effort Claude Code output contamination guard for macOS and Linux.

``MessageDisplay`` scans assistant-only display batches.  On a structural leak
it replaces the visible suffix and sends SIGINT to the nearest Claude Code
ancestor.  ``UserPromptSubmit`` only starts a detached transcript tail watcher;
it never scans or modifies the real user prompt.

MessageDisplay is display-only by Claude Code design, so already-generated text
can remain in the JSONL transcript.  Use ``jsonl_scissors.py`` to repair that
transcript after stopping Claude Code.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from detector import (
    find_automatic_contamination,
    malformed_tool_retry_row,
    row_text,
)


ROLLING_TEXT_CHARS = 4_096
WATCH_TTL_SECONDS = 7_200
POLL_SECONDS = 0.05
DEDUPE_SECONDS = 8.0
WARNING = (
    "⛔ Possible role/hook or malformed tool-markup leak detected. "
    "An interrupt was requested; inspect the JSONL transcript before resuming."
)


def _dry_run() -> bool:
    return os.environ.get("CLAUDE_OUTPUT_GUARD_DRY_RUN") == "1"


def _disabled() -> bool:
    return os.environ.get("CLAUDE_OUTPUT_GUARD_DISABLED") == "1"


def _config_dir() -> Path:
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured).expanduser() if configured else Path.home() / ".claude"


def _state_dir() -> Path:
    configured = os.environ.get("CLAUDE_OUTPUT_GUARD_STATE_DIR")
    path = (
        Path(configured).expanduser()
        if configured
        else _config_dir() / "output-guard-state"
    )
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        path.chmod(0o700)
    except OSError:
        pass
    return path


def _safe_json_load(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except OSError:
            pass


def _state_key(*parts: str) -> str:
    joined = "\0".join(parts)
    return hashlib.sha256(joined.encode("utf-8", errors="replace")).hexdigest()[:32]


def _pid_cmdline(pid: int) -> str:
    if pid <= 1:
        return ""
    proc_path = Path("/proc") / str(pid) / "cmdline"
    try:
        raw = proc_path.read_bytes()
    except OSError:
        raw = b""
    if raw:
        return raw.replace(b"\0", b" ").decode("utf-8", errors="replace").strip()
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            check=False,
            capture_output=True,
            text=True,
            timeout=1,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip()


def _parent_pid(pid: int) -> int:
    try:
        raw = (Path("/proc") / str(pid) / "stat").read_text(encoding="utf-8")
        close = raw.rfind(")")
        return int(raw[close + 2 :].split()[1])
    except (OSError, ValueError, IndexError):
        pass
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "ppid="],
            check=False,
            capture_output=True,
            text=True,
            timeout=1,
        )
        return int(result.stdout.strip() or "0")
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def _is_claude_process(cmdline: str) -> bool:
    if not cmdline:
        return False
    first = cmdline.split(" ", 1)[0]
    return (
        Path(first).name == "claude"
        or "/.local/share/claude/versions/" in cmdline
        or "/@anthropic-ai/claude-code/" in cmdline
        or "/claude-code/cli.js" in cmdline
    )


def _find_claude_ancestor(start_pid: int | None = None) -> int:
    pid = start_pid or os.getppid()
    seen: set[int] = set()
    for _ in range(32):
        if pid <= 1 or pid in seen:
            break
        seen.add(pid)
        if _is_claude_process(_pid_cmdline(pid)):
            return pid
        pid = _parent_pid(pid)
    return 0


def _interrupt(target_pid: int = 0) -> str:
    if _dry_run():
        return "dry-run"
    pid = target_pid or _find_claude_ancestor()
    if pid <= 1 or not _is_claude_process(_pid_cmdline(pid)):
        return "target-missing"
    try:
        os.kill(pid, signal.SIGINT)
        return f"sigint:{pid}"
    except (ProcessLookupError, PermissionError, OSError):
        return "signal-failed"


def _claim_incident(session_id: str, reason: str, marker: str) -> bool:
    directory = _state_dir()
    lock_path = directory / "dedupe.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with os.fdopen(lock_fd, "r+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            path = directory / "dedupe.json"
            data = _safe_json_load(path)
            now = time.time()
            recent = {
                key: float(value)
                for key, value in data.items()
                if isinstance(value, (int, float))
                and now - float(value) < DEDUPE_SECONDS
            }
            key = _state_key(session_id, reason, marker[:240])
            if key in recent:
                return False
            recent[key] = now
            _atomic_json(path, recent)
            return True
    except OSError:
        return True


def _forget_claim(session_id: str, reason: str, marker: str) -> None:
    directory = _state_dir()
    lock_path = directory / "dedupe.lock"
    try:
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(lock_fd, "r+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            path = directory / "dedupe.json"
            data = _safe_json_load(path)
            data.pop(_state_key(session_id, reason, marker[:240]), None)
            _atomic_json(path, data)
    except OSError:
        pass


def _append_incident(
    *,
    source: str,
    session_id: str,
    reason: str,
    action: str,
    transcript_path: str = "",
) -> None:
    entry = {
        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": source,
        "session_id": session_id,
        "reason": reason,
        "action": action,
        "transcript_path": transcript_path,
    }
    path = _state_dir() / "incidents.jsonl"
    payload = (
        json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    try:
        fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
    except OSError:
        pass


def _handle_detection(
    *,
    source: str,
    session_id: str,
    reason: str,
    marker: str,
    transcript_path: str = "",
    target_pid: int = 0,
) -> None:
    if not _claim_incident(session_id, reason, marker):
        return
    action = _interrupt(target_pid)
    _append_incident(
        source=source,
        session_id=session_id,
        reason=reason,
        action=action,
        transcript_path=transcript_path,
    )
    if action in {"target-missing", "signal-failed"}:
        _forget_claim(session_id, reason, marker)


def _message_state_path(payload: dict) -> Path:
    key = _state_key(
        str(payload.get("session_id") or ""),
        str(payload.get("turn_id") or ""),
        str(payload.get("message_id") or ""),
    )
    return _state_dir() / f"display-{key}.json"


def _handle_message_display(payload: dict) -> None:
    delta = str(payload.get("delta") or "")
    final = bool(payload.get("final"))
    state_path = _message_state_path(payload)
    state = _safe_json_load(state_path)
    previous = str(state.get("tail") or "")
    combined = previous + delta
    match = find_automatic_contamination(combined)

    if match is None:
        if final:
            try:
                state_path.unlink()
            except OSError:
                pass
        else:
            _atomic_json(state_path, {"tail": combined[-ROLLING_TEXT_CHARS:]})
        return

    session_id = str(payload.get("session_id") or "")
    _handle_detection(
        source="MessageDisplay",
        session_id=session_id,
        reason=match.reason,
        marker=match.marker,
        transcript_path=str(payload.get("transcript_path") or ""),
    )
    try:
        state_path.unlink()
    except OSError:
        pass

    marker_in_delta = max(0, match.start - len(previous))
    clean_delta = delta[:marker_in_delta].rstrip() if match.start >= len(previous) else ""
    display = f"{clean_delta}\n\n{WARNING}".lstrip("\n")
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "MessageDisplay",
                    "displayContent": display,
                }
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
    )


def _watch_registry_path(session_id: str, transcript_path: str) -> Path:
    return _state_dir() / f"watch-{_state_key(session_id, transcript_path)}.json"


def _watcher_cmdline_matches(pid: int) -> bool:
    command = _pid_cmdline(pid)
    return "guard.py" in command and "--watch" in command


def _stop_old_watcher(pid: int) -> None:
    if pid <= 1 or not _watcher_cmdline_matches(pid):
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _ensure_watcher(payload: dict) -> None:
    if _dry_run():
        return
    session_id = str(payload.get("session_id") or "").strip()
    transcript_path = str(payload.get("transcript_path") or "").strip()
    if not session_id or not transcript_path:
        return
    path = Path(transcript_path)
    try:
        offset = path.stat().st_size
    except OSError:
        offset = 0
    target_pid = _find_claude_ancestor()
    registry_path = _watch_registry_path(session_id, transcript_path)
    registry = _safe_json_load(registry_path)
    old_pid = int(registry.get("watcher_pid") or 0)
    old_target = int(registry.get("target_pid") or 0)
    if (
        old_pid > 1
        and _watcher_cmdline_matches(old_pid)
        and old_target == target_pid
    ):
        return
    _stop_old_watcher(old_pid)

    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--watch",
        transcript_path,
        session_id,
        str(offset),
        "--target-pid",
        str(target_pid),
        "--registry",
        str(registry_path),
    ]
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=os.environ.copy(),
        )
    except OSError:
        return
    _atomic_json(
        registry_path,
        {
            "watcher_pid": process.pid,
            "target_pid": target_pid,
            "transcript_path": transcript_path,
            "started_at": time.time(),
        },
    )


def _watch_row(
    raw: bytes,
    *,
    transcript_path: str,
    session_id: str,
    target_pid: int,
) -> bool:
    try:
        row = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return False
    if not isinstance(row, dict):
        return False
    if malformed_tool_retry_row(row):
        _handle_detection(
            source="jsonl_watcher",
            session_id=session_id,
            reason="malformed_tool_retry",
            marker=MALFORMED_MARKER,
            transcript_path=transcript_path,
            target_pid=target_pid,
        )
        return True
    message = row.get("message") if isinstance(row.get("message"), dict) else {}
    if str(message.get("role") or "") != "assistant":
        return False
    match = find_automatic_contamination(row_text(row))
    if match is None:
        return False
    _handle_detection(
        source="jsonl_watcher",
        session_id=session_id,
        reason=match.reason,
        marker=match.marker,
        transcript_path=transcript_path,
        target_pid=target_pid,
    )
    return True


MALFORMED_MARKER = "Your tool call was malformed and could not be parsed."


def _cleanup_registry(registry_path: str) -> None:
    if not registry_path:
        return
    path = Path(registry_path)
    registry = _safe_json_load(path)
    if int(registry.get("watcher_pid") or 0) != os.getpid():
        return
    try:
        path.unlink()
    except OSError:
        pass


def _run_watcher(args: argparse.Namespace) -> int:
    path = Path(args.watch)
    offset = max(0, int(args.offset))
    target_pid = max(0, int(args.target_pid))
    deadline = time.monotonic() + WATCH_TTL_SECONDS
    pending = b""
    inode = 0
    try:
        initial = path.stat()
        inode = initial.st_ino
        offset = min(offset, initial.st_size)
    except OSError:
        pass

    try:
        while time.monotonic() < deadline:
            if target_pid and not _is_claude_process(_pid_cmdline(target_pid)):
                return 0
            try:
                stat_now = path.stat()
            except OSError:
                time.sleep(POLL_SECONDS)
                continue
            if inode and stat_now.st_ino != inode:
                inode = stat_now.st_ino
                offset = stat_now.st_size
                pending = b""
                time.sleep(POLL_SECONDS)
                continue
            inode = stat_now.st_ino
            if stat_now.st_size < offset:
                offset = stat_now.st_size
                pending = b""
            if stat_now.st_size == offset:
                time.sleep(POLL_SECONDS)
                continue
            try:
                with path.open("rb") as handle:
                    handle.seek(offset)
                    chunk = handle.read()
                    offset = handle.tell()
            except OSError:
                time.sleep(POLL_SECONDS)
                continue
            pending += chunk
            lines = pending.split(b"\n")
            pending = lines.pop()
            for raw in lines:
                if raw and _watch_row(
                    raw,
                    transcript_path=str(path),
                    session_id=args.session_id,
                    target_pid=target_pid,
                ):
                    return 0
    finally:
        _cleanup_registry(args.registry)
    return 0


def _read_hook_payload() -> dict:
    try:
        value = json.load(sys.stdin)
    except (json.JSONDecodeError, OSError):
        return {}
    return value if isinstance(value, dict) else {}


def main() -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--watch")
    parser.add_argument("session_id", nargs="?")
    parser.add_argument("offset", nargs="?", default="0")
    parser.add_argument("--target-pid", default="0")
    parser.add_argument("--registry", default="")
    args, _unknown = parser.parse_known_args()
    if args.watch:
        return _run_watcher(args)
    if _disabled():
        return 0
    payload = _read_hook_payload()
    event = str(payload.get("hook_event_name") or "")
    if event == "MessageDisplay":
        _handle_message_display(payload)
    elif event == "UserPromptSubmit":
        _ensure_watcher(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
