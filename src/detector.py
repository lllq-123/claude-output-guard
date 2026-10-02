#!/usr/bin/env python3
"""Detection primitives shared by the live guard and manual JSONL scissors.

The two public entry points intentionally have different false-positive
budgets:

* ``find_automatic_contamination`` is conservative and line-anchored.  It
  recognizes forged role/hook headers and a complete legacy XML-like tool-call
  signature while ignoring Markdown code examples.
* ``find_manual_trim_contamination`` is permissive.  Once a human explicitly
  arms the scissors on a known-bad assistant row, the first case-insensitive
  ASCII ``user`` substring is a cut point, including ``usery`` and ``userv``.

Never wire the manual detector into an automatic interruption path.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


MALFORMED_TOOL_RETRY = (
    "Your tool call was malformed and could not be parsed. Please retry."
)


@dataclass(frozen=True)
class ContaminationMatch:
    reason: str
    start: int
    end: int
    marker: str


_AUTOMATIC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "forged_role_header",
        re.compile(
            r"(?im)^[ \t]*(?:user|human)[ \t]*(?:⏰[ \t]*)?\[[^\]\r\n]{0,360}"
            r"(?:\d{4}-\d{2}-\d{2}|现在是|current[ \t]+time|timestamp)"
            r"[^\]\r\n]{0,360}\][ \t]*(?=\r?$)"
        ),
    ),
    (
        "forged_timestamp_header",
        re.compile(
            r"(?im)^[ \t]*(?:⏰[ \t]*)?\[(?:现在是[ \t]+)?\d{4}-\d{2}-\d{2}"
            r"[^\]\r\n]{0,360}(?:UTC|GMT|CST|local[ \t]+time|"
            r"周[一二三四五六日天]|星期[一二三四五六日天])"
            r"[^\]\r\n]{0,120}\][ \t]*(?=\r?$)"
        ),
    ),
    (
        "forged_timestamp_header",
        re.compile(
            r"(?im)^[ \t]*(?:⏰[ \t]*)?\[(?:heartbeat|心跳)[ \t]+"
            r"\d{4}-\d{2}-\d{2}[^\]\r\n]{0,120}\][ \t]*(?=\r?$)"
        ),
    ),
    (
        "leaked_userprompt_hook",
        re.compile(
            r"(?im)^[ \t]*(?:system[ \t]+)?UserPromptSubmit[ \t]+hook"
            r"[ \t]+additional[ \t]+context[ \t]*:"
        ),
    ),
    (
        "leaked_turn_anchor",
        re.compile(r"(?im)^[ \t]*<TURN_ANCHOR>[^\r\n]*$"),
    ),
    (
        # Require the role to touch the tag. Broader role/prose signatures
        # belong to the explicitly armed manual detector, not the live guard.
        "forged_role_tag",
        re.compile(r"(?aim)^[ \t]*system<[a-z][a-z0-9-]{2,60}>"),
    ),
)

# Claude Code can occasionally render an obsolete XML-like tool protocol as
# assistant prose:
#
#   call
#   <invoke name="Bash">
#   <parameter name="command">...
#
# The standalone route token has also appeared as ``count``, ``court``, or
# ``course``.  Requiring both a line-anchored invoke/call tag and the first
# parameter tag avoids interrupting ordinary prose that merely says
# ``<invoke>``.
_LEGACY_TOOL_MARKUP_RE = re.compile(
    r"""(?im)
    ^[ \t]*
    (?:(?:call|count|court|course)[ \t]*\r?\n[ \t]*)?
    <(?:invoke|call)[ \t]+
    name[ \t]*=[ \t]*(?:"[^"\r\n]{1,160}"|'[^'\r\n]{1,160}')
    [ \t]*>
    [ \t\r\n]{0,160}
    <parameter[ \t]+
    name[ \t]*=[ \t]*(?:"[^"\r\n]{1,160}"|'[^'\r\n]{1,160}')
    [ \t]*>
    """,
    re.VERBOSE,
)

_MANUAL_USER_RE = re.compile(r"user", re.IGNORECASE)


def _mask_markdown_code(text: str) -> str:
    """Blank fenced and inline Markdown code while preserving offsets."""
    chars = list(text)
    offset = 0
    fence_char = ""
    fence_len = 0

    def blank(start: int, end: int) -> None:
        for index in range(start, end):
            if chars[index] not in "\r\n":
                chars[index] = " "

    for line in text.splitlines(keepends=True):
        stripped = line.lstrip(" \t")
        fence = re.match(r"(`{3,}|~{3,})", stripped)
        if fence_char:
            blank(offset, offset + len(line))
            if (
                fence
                and fence.group(1)[0] == fence_char
                and len(fence.group(1)) >= fence_len
            ):
                fence_char = ""
                fence_len = 0
        elif fence:
            fence_char = fence.group(1)[0]
            fence_len = len(fence.group(1))
            blank(offset, offset + len(line))
        else:
            for inline in re.finditer(r"`+[^`\r\n]*`+", line):
                blank(offset + inline.start(), offset + inline.end())
        offset += len(line)
    return "".join(chars)


def find_automatic_contamination(text: str) -> ContaminationMatch | None:
    """Return the earliest conservative structural leak in assistant text."""
    if not isinstance(text, str) or not text:
        return None
    searchable = _mask_markdown_code(text)
    found: list[ContaminationMatch] = []
    for reason, pattern in _AUTOMATIC_PATTERNS:
        match = pattern.search(searchable)
        if match is None:
            continue
        found.append(
            ContaminationMatch(
                reason=reason,
                start=match.start(),
                end=match.end(),
                marker=match.group(0).strip()[:240],
            )
        )
    tool_match = _LEGACY_TOOL_MARKUP_RE.search(searchable)
    if tool_match is not None:
        found.append(
            ContaminationMatch(
                reason="legacy_tool_markup",
                start=tool_match.start(),
                end=tool_match.end(),
                marker=text[tool_match.start() : tool_match.end()].strip()[:240],
            )
        )
    return min(found, key=lambda item: (item.start, item.end)) if found else None


def find_manual_trim_contamination(text: str) -> ContaminationMatch | None:
    """Return the first cut marker accepted by explicitly armed scissors."""
    if not isinstance(text, str) or not text:
        return None
    structural = find_automatic_contamination(text)
    raw_user = _MANUAL_USER_RE.search(text)
    if raw_user is None:
        return structural
    if structural is not None and structural.start <= raw_user.start():
        return structural
    return ContaminationMatch(
        reason="manual_user_token",
        start=raw_user.start(),
        end=raw_user.end(),
        marker=raw_user.group(0),
    )


def clean_prefix(text: str, match: ContaminationMatch) -> str:
    """Return text before a marker, dropping trailing blank space."""
    return text[: match.start].rstrip()


def _row_message(row: dict) -> tuple[str, object]:
    message = row.get("message") if isinstance(row.get("message"), dict) else {}
    return str(message.get("role") or ""), message.get("content")


def row_text(row: dict) -> str:
    """Flatten text blocks for detection without exposing thinking or tools."""
    role, content = _row_message(row)
    if role not in {"assistant", "user"}:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        str(block.get("text") or "")
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    )


def malformed_tool_retry_row(row: dict) -> bool:
    """Recognize Claude Code's synthetic malformed-tool retry user row."""
    role, content = _row_message(row)
    if role != "user":
        return False
    if isinstance(content, str):
        text = content.strip()
    elif isinstance(content, list):
        text = "\n".join(
            str(block.get("text") or "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ).strip()
    else:
        return False
    normalized = re.sub(r"\s+", " ", text).strip().lower()
    wanted = MALFORMED_TOOL_RETRY.lower()
    return bool(row.get("isMeta")) and (
        normalized == wanted
        or (
            "your tool call was malform" in normalized
            and "could not be parsed" in normalized
            and "please retry" in normalized
        )
    )
