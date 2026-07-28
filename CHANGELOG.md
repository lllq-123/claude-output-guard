# Changelog

## Unreleased

### Added

- Detect complete, line-anchored legacy XML-like tool-call leakage
  (`<invoke|call name="...">` followed by `<parameter name="...">`) in both
  display batches and the JSONL watcher, while masking Markdown code examples
  and waiting for the complete signature.

### Changed

- Updated GitHub Actions to their Node 24-based releases and limited push CI to
  `main` so release tags do not duplicate the same matrix run.

## 0.1.0 - 2026-07-28

### Added

- Conservative `MessageDisplay` contamination detection with rolling-batch
  state and best-effort `SIGINT`.
- `UserPromptSubmit` transcript watcher fallback without scanning the real
  prompt.
- Detection of synthetic malformed-tool retry rows.
- Separate permissive manual detector that trims at any case-insensitive
  `user` substring, including `usery` and `userv`.
- Preview-first JSONL tail surgery gated by full-file SHA-256.
- Private verified backups and same-directory atomic replacement.
- Idempotent installer and precise recoverable uninstaller.
- Standard-library regression suite for detectors, hooks, surgery, and settings
  preservation.
