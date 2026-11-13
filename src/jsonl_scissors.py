#!/usr/bin/env python3
"""Preview-first, recoverable tail surgery for Claude Code JSONL transcripts."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from detector import clean_prefix, find_manual_trim_contamination


class SurgeryError(RuntimeError):
    pass


@dataclass(frozen=True)
class PreparedEdit:
    path: Path
    mode: str
    line: int
    before: bytes
    after: bytes
    before_sha256: str
    file_signature: tuple[int, int, int]
    file_mode: int
    reason: str
    marker: str
    kept_preview: str
    cut_preview: str
    trimmed_chars: int
    removed_rows: int
    old_total_rows: int
    new_total_rows: int


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _signature(path: Path) -> tuple[int, int, int]:
    info = path.stat()
    return info.st_ino, info.st_size, info.st_mtime_ns


def _load(path: Path) -> tuple[bytes, list[bytes], list[dict], tuple[int, int, int], int]:
    try:
        before_signature = _signature(path)
        data = path.read_bytes()
        after_signature = _signature(path)
    except FileNotFoundError as exc:
        raise SurgeryError(f"file does not exist: {path}") from exc
    except OSError as exc:
        raise SurgeryError(f"cannot read {path}: {exc}") from exc
    if before_signature != after_signature:
        raise SurgeryError("the transcript changed while it was being read; stop Claude and retry")
    if not data:
        raise SurgeryError("the transcript is empty")
    if not data.endswith(b"\n"):
        raise SurgeryError(
            "the final JSONL row is incomplete or still being written; stop Claude and retry"
        )
    raw_rows = data.splitlines(keepends=True)
    parsed: list[dict] = []
    for index, raw in enumerate(raw_rows, start=1):
        try:
            value = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise SurgeryError(f"physical line {index} is not complete JSON") from exc
        if not isinstance(value, dict):
            raise SurgeryError(f"physical line {index} is not a JSON object")
        parsed.append(value)
    return (
        data,
        raw_rows,
        parsed,
        after_signature,
        stat.S_IMODE(path.stat().st_mode),
    )


def _visible_text_exists(blocks: list[object]) -> bool:
    return any(
        isinstance(block, dict)
        and block.get("type") == "text"
        and str(block.get("text") or "").strip()
        for block in blocks
    )


def _is_nonprimary_copy(row: dict) -> bool:
    return any(row.get(flag) for flag in ("isReplay", "isReplayed", "isSidechain"))


def _is_primary_user_row(row: dict) -> bool:
    """Identify user records even when their content is incomplete."""
    message = row.get("message")
    return (
        row.get("type") == "user"
        and not _is_nonprimary_copy(row)
        and isinstance(message, dict)
        and message.get("role") == "user"
    )


def _is_real_user_row(row: dict) -> bool:
    """Only complete top-level transcript user messages can begin a rewind."""
    if not _is_primary_user_row(row):
        return False
    content = row["message"].get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if not isinstance(content, list) or not content or not all(
        isinstance(block, dict)
        and isinstance(block.get("type"), str)
        and bool(block["type"].strip())
        for block in content
    ):
        return False
    return any(
        block["type"] != "text" or bool(str(block.get("text") or "").strip())
        for block in content
    )


def _user_group_starts(rows: list[dict]) -> dict[int, int]:
    """Map real user row indexes to group starts, ignoring non-message records."""
    starts: dict[int, int] = {}
    start = None
    for index, row in enumerate(rows):
        if _is_nonprimary_copy(row):
            continue
        if _is_primary_user_row(row):
            if start is None:
                start = index
            starts[index] = start
        elif row.get("type") == "assistant":
            message = row.get("message")
            if isinstance(message, dict) and message.get("role") == "assistant":
                start = None
    return starts


def _trim_assistant_row(row: dict, line: int) -> tuple[dict, dict]:
    message = row.get("message") if isinstance(row.get("message"), dict) else {}
    if (
        row.get("type") != "assistant"
        or message.get("role") != "assistant"
        or _is_nonprimary_copy(row)
    ):
        raise SurgeryError(
            f"physical line {line} is not a primary assistant message; "
            "choose the polluted top-level assistant row, not a replay or sidechain copy"
        )

    content = message.get("content")
    reason = ""
    marker = ""
    kept_preview = ""
    cut_preview = ""
    trimmed_chars = 0

    if isinstance(content, str):
        match = find_manual_trim_contamination(content)
        if match is None:
            raise SurgeryError(
                f"physical line {line} has no manual cut marker (user/hook/timestamp/anchor)"
            )
        prefix = clean_prefix(content, match)
        if not prefix:
            raise SurgeryError(
                "the marker has no visible assistant text before it; use --mode truncate "
                "at the start of the preceding real user group, not this assistant row"
            )
        new_content: object = prefix
        reason = match.reason
        marker = match.marker
        kept_preview = prefix[-240:]
        cut_preview = content[match.start : match.start + 240]
        trimmed_chars = len(content) - len(prefix)
    elif isinstance(content, list):
        found_index = -1
        found_match = None
        for index, block in enumerate(content):
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            candidate = str(block.get("text") or "")
            match = find_manual_trim_contamination(candidate)
            if match is not None:
                found_index = index
                found_match = match
                break
        if found_index < 0 or found_match is None:
            raise SurgeryError(
                f"physical line {line} has no manual cut marker (user/hook/timestamp/anchor)"
            )
        if any(
            isinstance(block, dict) and block.get("type") == "tool_use"
            for block in content[: found_index + 1]
        ):
            raise SurgeryError(
                "a tool_use shares the selected row before the marker; use --mode truncate "
                "from the preceding real user group start instead"
            )
        if any(
            isinstance(block, dict)
            and block.get("type") in ("thinking", "redacted_thinking")
            for block in content[found_index + 1 :]
        ):
            raise SurgeryError(
                "thinking/redacted_thinking follows the cut in the selected row; "
                "use --mode truncate at the preceding real user group start instead"
            )

        target = dict(content[found_index])
        original_text = str(target.get("text") or "")
        prefix = clean_prefix(original_text, found_match)
        kept: list[object] = list(content[:found_index])
        if prefix:
            target["text"] = prefix
            kept.append(target)
        if not _visible_text_exists(kept):
            raise SurgeryError(
                "the marker has no visible assistant text before it; use --mode truncate "
                "at the start of the preceding real user group, not this assistant row"
            )
        new_content = kept
        reason = found_match.reason
        marker = found_match.marker
        kept_preview = "\n".join(
            str(block.get("text") or "")
            for block in kept
            if isinstance(block, dict) and block.get("type") == "text"
        )[-240:]
        cut_preview = original_text[
            found_match.start : found_match.start + 240
        ]
        trimmed_chars = (
            sum(
                len(str(block.get("text") or ""))
                for block in content[found_index:]
                if isinstance(block, dict) and block.get("type") == "text"
            )
            - len(prefix)
        )
    else:
        raise SurgeryError(f"physical line {line} has no assistant text to trim")

    new_message = dict(message)
    new_message["content"] = new_content
    new_row = dict(row)
    new_row["message"] = new_message
    return new_row, {
        "reason": reason,
        "marker": marker,
        "kept_preview": kept_preview,
        "cut_preview": cut_preview,
        "trimmed_chars": max(0, trimmed_chars),
    }


def prepare_edit(path: Path, *, line: int, mode: str = "trim-tail") -> PreparedEdit:
    source = Path(path).expanduser().resolve()
    before, raw_rows, parsed, signature, file_mode = _load(source)
    if line < 1 or line > len(raw_rows):
        raise SurgeryError(f"--line must be between 1 and {len(raw_rows)}")
    if line == 1:
        raise SurgeryError("physical line 1 is the session root and cannot be removed")
    selected = line - 1

    if mode == "trim-tail":
        new_row, details = _trim_assistant_row(parsed[selected], line)
        serialized = (
            json.dumps(new_row, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            + b"\n"
        )
        after = b"".join(raw_rows[:selected]) + serialized
        removed_rows = len(raw_rows) - selected - 1
        new_total_rows = selected + 1
    elif mode == "truncate":
        if not _is_real_user_row(parsed[selected]):
            raise SurgeryError(
                f"physical line {line} is not a nonempty real user message; "
                "truncate requires the start of a real user group "
                "(ordinary prompt, heartbeat, or tool result), not an assistant/meta/replay row"
            )
        group_start = _user_group_starts(parsed)[selected]
        if group_start != selected:
            if not _is_real_user_row(parsed[group_start]):
                raise SurgeryError(
                    "group includes incomplete user record at physical line "
                    f"{group_start + 1}; choose an earlier complete user group"
                )
            raise SurgeryError(
                f"physical line {line} is inside a consecutive user group; "
                f"choose its start at physical line {group_start + 1}"
            )
        after = b"".join(raw_rows[:selected])
        removed_rows = len(raw_rows) - selected
        new_total_rows = selected
        details = {
            "reason": "explicit_truncate",
            "marker": "",
            "kept_preview": "",
            "cut_preview": "",
            "trimmed_chars": 0,
        }
    else:
        raise SurgeryError("--mode must be trim-tail or truncate")

    if not after:
        raise SurgeryError("the result would be an empty transcript")
    return PreparedEdit(
        path=source,
        mode=mode,
        line=line,
        before=before,
        after=after,
        before_sha256=_sha256(before),
        file_signature=signature,
        file_mode=file_mode,
        reason=str(details["reason"]),
        marker=str(details["marker"]),
        kept_preview=str(details["kept_preview"]),
        cut_preview=str(details["cut_preview"]),
        trimmed_chars=int(details["trimmed_chars"]),
        removed_rows=removed_rows,
        old_total_rows=len(raw_rows),
        new_total_rows=new_total_rows,
    )


def _backup(prepared: PreparedEdit, backup_dir: Path | None = None) -> Path:
    directory = (
        Path(backup_dir).expanduser().resolve()
        if backup_dir is not None
        else prepared.path.parent / ".claude-output-guard-backups"
    )
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        directory.chmod(0o700)
    except OSError:
        pass
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    candidate = directory / (
        f"{prepared.path.name}.{stamp}.{prepared.before_sha256[:12]}.bak"
    )
    suffix = 1
    while candidate.exists():
        candidate = directory / (
            f"{prepared.path.name}.{stamp}.{prepared.before_sha256[:12]}.{suffix}.bak"
        )
        suffix += 1
    with candidate.open("xb") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(prepared.before)
        handle.flush()
        os.fsync(handle.fileno())
    if _sha256(candidate.read_bytes()) != prepared.before_sha256:
        raise SurgeryError("backup verification failed; the transcript was not changed")
    return candidate


def _atomic_replace(path: Path, data: bytes, file_mode: int) -> None:
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.output-guard-",
        dir=str(path.parent),
    )
    try:
        os.fchmod(fd, file_mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
    finally:
        try:
            os.unlink(temp_name)
        except OSError:
            pass


def apply_edit(
    prepared: PreparedEdit,
    *,
    expected_sha256: str,
    backup_dir: Path | None = None,
) -> Path:
    expected = expected_sha256.strip().lower()
    if expected != prepared.before_sha256:
        raise SurgeryError(
            "--expect-sha256 does not match the current transcript; preview again"
        )
    try:
        current_signature = _signature(prepared.path)
    except OSError as exc:
        raise SurgeryError(f"cannot re-check transcript: {exc}") from exc
    if current_signature != prepared.file_signature:
        raise SurgeryError("the transcript changed after preview; no files were modified")
    backup_path = _backup(prepared, backup_dir)
    if _signature(prepared.path) != prepared.file_signature:
        raise SurgeryError(
            f"the transcript changed while backing up; original backup is at {backup_path}"
        )
    try:
        _atomic_replace(prepared.path, prepared.after, prepared.file_mode)
    except OSError as exc:
        raise SurgeryError(
            f"atomic rewrite failed; the verified backup is at {backup_path}: {exc}"
        ) from exc
    if _sha256(prepared.path.read_bytes()) != _sha256(prepared.after):
        try:
            _atomic_replace(prepared.path, prepared.before, prepared.file_mode)
        except OSError as rollback_exc:
            raise SurgeryError(
                "post-write verification failed and automatic rollback also failed; "
                f"restore {backup_path}: {rollback_exc}"
            ) from rollback_exc
        raise SurgeryError(
            f"post-write verification failed; the original was restored from memory "
            f"and the backup remains at {backup_path}"
        )
    return backup_path


def _one_line(text: str) -> str:
    return text.replace("\r", "\\r").replace("\n", "\\n")


def _print_preview(prepared: PreparedEdit) -> None:
    print("PREVIEW ONLY — no files changed")
    print(f"file:             {prepared.path}")
    print(f"mode:             {prepared.mode}")
    print(f"physical line:    {prepared.line}")
    print(f"reason:           {prepared.reason}")
    if prepared.marker:
        print(f"marker:           {_one_line(prepared.marker)!r}")
    print(f"rows:             {prepared.old_total_rows} -> {prepared.new_total_rows}")
    print(f"tail rows removed:{prepared.removed_rows:>5}")
    if prepared.mode == "trim-tail":
        print(f"characters cut:   {prepared.trimmed_chars}")
        print(f"kept tail:        {_one_line(prepared.kept_preview)!r}")
        print(f"cut begins:       {_one_line(prepared.cut_preview)!r}")
    print(f"sha256:           {prepared.before_sha256}")
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        str(prepared.path),
        "--line",
        str(prepared.line),
        "--mode",
        prepared.mode,
        "--apply",
        "--expect-sha256",
        prepared.before_sha256,
    ]
    print("\nAfter stopping Claude Code, apply exactly this reviewed state:")
    print(f"  {shlex.join(command)}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Preview and recoverably trim a polluted Claude Code JSONL tail. "
            "Preview is the default."
        )
    )
    parser.add_argument("jsonl", type=Path, help="path to the Claude Code .jsonl file")
    parser.add_argument("--line", type=int, required=True, help="1-based physical line")
    parser.add_argument(
        "--mode",
        choices=("trim-tail", "truncate"),
        default="trim-tail",
        help=(
            "trim-tail (default): keep clean assistant text and earlier thinking, "
            "remove everything after the cut; truncate: remove a complete tail "
            "starting at the first real user row of a consecutive user group"
        ),
    )
    parser.add_argument("--apply", action="store_true", help="perform the reviewed edit")
    parser.add_argument(
        "--expect-sha256",
        default="",
        help="required with --apply; copied from preview output",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        help="optional backup directory (default: next to the transcript)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        prepared = prepare_edit(args.jsonl, line=args.line, mode=args.mode)
        if not args.apply:
            _print_preview(prepared)
            return 0
        if not args.expect_sha256:
            raise SurgeryError("--apply requires --expect-sha256 from a fresh preview")
        backup_path = apply_edit(
            prepared,
            expected_sha256=args.expect_sha256,
            backup_dir=args.backup_dir,
        )
    except SurgeryError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print("APPLIED")
    print(f"file:   {prepared.path}")
    print(f"backup: {backup_path}")
    print(f"rows:   {prepared.old_total_rows} -> {prepared.new_total_rows}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
