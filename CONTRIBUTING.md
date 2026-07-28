# Contributing

Small, auditable changes are preferred. The automatic detector has a deliberately
low false-positive budget; broadening it requires a concrete structural
signature and regression tests showing that ordinary technical discussion still
passes.

The permissive `user` substring rule belongs only to the explicitly armed
manual scissors.

## Before opening a pull request

```bash
python3 -m py_compile src/*.py install.py uninstall.py
python3 -m unittest discover -s tests -v
```

Add tests for:

- the new true-positive fixture;
- nearby ordinary prose that must remain a negative;
- split `MessageDisplay` batches when relevant;
- stale-file and backup behavior for any transcript rewrite change.

## Privacy

Never commit or attach real:

- Claude Code transcripts or incident logs;
- session IDs, usernames, home paths, hostnames, or private domains;
- prompts, responses, thinking, or tool payloads;
- credentials, cookies, tokens, keys, or environment dumps.

Use the smallest possible synthetic fixture with invented values.
