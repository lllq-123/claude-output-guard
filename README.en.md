# claude-output-guard

An experimental Claude Code output-contamination circuit breaker plus a
preview-first, recoverable JSONL tail trimmer.

[中文说明](README.md)

> [!WARNING]
> This is an unofficial community tool and is not affiliated with Anthropic.
> It sends `SIGINT` to a Claude Code process and can rewrite a local transcript
> only after explicit confirmation. Test it on synthetic data first.

## The failure mode

In rare incidents, an assistant response can continue as if it were injected
user or hook context:

```text
This part is a legitimate answer.

user[2026-01-02 09:22 UTC]
forged user continuation
system UserPromptSubmit hook additional context:
<TURN_ANCHOR>

call
<invoke name="Bash">
<parameter name="command">echo unexpected</parameter>
</invoke>
```

The project has two intentionally different detectors:

- **Automatic guard:** conservative, structural, and line-anchored. It runs on
  `MessageDisplay` batches and a JSONL watcher. In addition to forged
  role/hook headers, it recognizes a complete legacy tool-call signature:
  an optional `call/count/court/course` route token, then a line-anchored
  `<invoke|call name="...">` followed within 160 whitespace characters by
  `<parameter name="...">`. Ordinary prose and Markdown code examples are
  masked before matching; an incomplete `<invoke>` waits for a later display
  batch instead of interrupting immediately.
- **Manual scissors:** permissive after the operator selects a known-polluted
  assistant row. The first case-insensitive ASCII substring `user` is the cut
  point, including `usery`, `userv`, and malformed delimiters.

Never use the permissive detector for automatic interruption.

### Automatic detection scope

- `user[...]` / `human[...]` headers whose brackets contain a date or a
  current-time marker, including optional clock prefixes such as
  `user ⏰[2026-01-02 09:22 UTC]`;
- standalone date headers with timezone or weekday context, optionally
  prefixed by `⏰`;
- `[heartbeat 2026-01-02 09:22]` / `[心跳 2026-01-02 09:22]` headers containing
  an ISO date, optionally prefixed by `⏰`;
- line-leading `system<tag>`, with no space between role and tag, such as
  `system<system-reminder>` / `system<background-task-status>`; tags contain
  3–61 ASCII letters, digits, or hyphens, start with a letter, and have no
  attributes;
- `UserPromptSubmit hook additional context:` and `<TURN_ANCHOR>...`;
- the complete legacy tool-call signature described above;
- synthetic malformed-tool retry rows with `role=user` and `isMeta=true`
  in the JSONL watcher.

The role-tag rule excludes `system <tag>`, `user<tag>`, and arbitrary role
prose. A clock emoji alone is insufficient; ordinary calendar text such as
`⏰[Meeting 2026-01-02 09:22 UTC]` is allowed. Use inline or fenced Markdown
code when discussing these signatures: an identical standalone, unquoted
header cannot reliably be distinguished from leakage.

## Requirements

- macOS or Linux;
- Python 3.10+ with no third-party runtime dependencies;
- Claude Code with hooks; a current version with `MessageDisplay` is
  recommended.

Anthropic documents `MessageDisplay` as display-only: replacement text changes
the terminal rendering, not the stored transcript or model context. This tool
also sends a best-effort `SIGINT`, but you still need to inspect the JSONL.
See the official
[Claude Code Hooks Reference](https://code.claude.com/docs/en/hooks#messagedisplay).

## Install

Download or clone this repository, then run:

```bash
python3 -m unittest discover -s tests -v
python3 install.py --dry-run
python3 install.py
```

The installer:

- copies runtime files to
  `~/.claude/hooks/claude-output-guard/`;
- appends its own groups to the existing `MessageDisplay` and
  `UserPromptSubmit` hook arrays;
- preserves unrelated settings and hooks;
- backs up `settings.json` before changing it;
- creates `~/.local/bin/claude-jsonl-scissors`.

`CLAUDE_CONFIG_DIR` is respected. Restart Claude Code after installation.

### Upgrade an existing installation

After updating the repository, rerun the tests, `python3 install.py --dry-run`,
and `python3 install.py`, then fully exit and reopen Claude Code. The installer
refreshes all three runtime files while preserving existing settings and
avoiding duplicate hook groups. Updating the checkout alone does not refresh
the installed detector. Uninstalling first is unnecessary.

## Live guard behavior

- `MessageDisplay` receives assistant text only.
- `UserPromptSubmit` is not scanned or modified; it only starts a read-only
  watcher at the transcript's current EOF.
- Incidents are written locally to
  `~/.claude/output-guard-state/incidents.jsonl`.
- The log stores the reason, session ID, transcript path, and signal result,
  but not the full assistant response.

## Repair a transcript

1. Stop the Claude Code process that owns the transcript.
2. Identify the polluted assistant **physical line** (line numbers are
   1-based).
3. Preview without changing the file:

```bash
claude-jsonl-scissors /path/to/session.jsonl --line 186
```

If it is not on `PATH`, use `~/.local/bin/claude-jsonl-scissors` or invoke the
installed `jsonl_scissors.py` directly.

4. Review the marker, kept prefix, row counts, and SHA-256.
5. Copy the exact apply command printed by the preview.

An apply command requires the full-file hash:

```bash
python3 ~/.claude/hooks/claude-output-guard/jsonl_scissors.py \
  /path/to/session.jsonl \
  --line 186 \
  --mode trim-tail \
  --apply \
  --expect-sha256 <64-hex-digest-from-preview>
```

If the transcript changes after preview, the operation is refused. Before
atomic replacement, the original bytes are stored in:

```text
.claude-output-guard-backups/
```

If the selected row has no visible clean prefix, preview
`--mode truncate`; that mode removes the selected row and everything after it.
Rows containing a `tool_use` before the marker are refused rather than guessed.

Never upload a real transcript to an issue or online JSON viewer. It commonly
contains private conversations and tool inputs.

## Uninstall

```bash
python3 uninstall.py --dry-run
python3 uninstall.py
```

Only commands targeting this installation are removed. Other hooks remain.
Installed files are moved to a recoverable backup; state and transcript backups
are preserved.

## Test

```bash
python3 -m unittest discover -s tests -v
python3 -m py_compile src/*.py install.py uninstall.py
```

## Limitations

- This targets a narrow forged-role/injected-context failure mode; it is not a
  general prompt-injection firewall.
- `SIGINT` is best effort and may not find Claude through every IDE, wrapper,
  container, or process supervisor.
- Display replacement never repairs the stored transcript.
- The trimmer handles one selected assistant row plus its downstream tail; it
  does not perform arbitrary graph surgery.
- Windows is not supported yet.

See [SECURITY.md](SECURITY.md). Licensed under [MIT](LICENSE).
