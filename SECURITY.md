# Security Policy

## What this tool can touch

The live guard can:

- read Claude Code hook payloads from stdin;
- tail the transcript path supplied by Claude Code;
- send `SIGINT` to a verified Claude Code ancestor process;
- write local state under the configured Claude directory.

The scissors can:

- read and validate a selected JSONL transcript;
- create a private full-byte backup;
- atomically replace that transcript after explicit `--apply` plus a matching
  SHA-256.

It does not make network requests or collect telemetry.

## Before reporting a bug

Do not post any of the following in a public issue:

- a real transcript or incident log;
- session IDs;
- usernames, home-directory paths, hostnames, or private domains;
- prompts, model responses, tool inputs, or tool outputs;
- API keys, OAuth tokens, cookies, SSH keys, or environment dumps.

Build a synthetic fixture that reproduces the parser or detector behavior. Use
invented names, paths, timestamps, domains, IDs, and content.

## Reporting a vulnerability

Use GitHub private vulnerability reporting when it is enabled for the
repository. If it is unavailable, open a minimal issue requesting a private
contact channel and do not include exploit details or sensitive data.

## Trust boundary

This project is a local safety aid, not a sandbox:

- installing a hook means trusting its source code;
- `SIGINT` delivery is best effort;
- JSONL repair cannot prove semantic correctness of the surviving conversation;
- a successful write does not guarantee every Claude Code version can resume
  that transcript;
- backups can contain the same private data as the original transcript and
  should be protected accordingly.

Review the source and run the tests before installation.
