#!/usr/bin/env python3
"""Install the guard without overwriting unrelated Claude Code hooks."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import stat
import sys
import tempfile
from datetime import datetime
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent
SOURCE_DIR = REPO_ROOT / "src"
SOURCE_FILES = ("detector.py", "guard.py", "jsonl_scissors.py")
HOOK_EVENTS = ("MessageDisplay", "UserPromptSubmit")


def _home() -> Path:
    override = os.environ.get("CLAUDE_OUTPUT_GUARD_TEST_HOME")
    return Path(override).resolve() if override else Path.home()


def _config_dir(home: Path) -> Path:
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured).expanduser().resolve() if configured else home / ".claude"


def _paths(home: Path) -> dict[str, Path]:
    config_dir = _config_dir(home)
    install_root = config_dir / "hooks" / "claude-output-guard"
    return {
        "config_dir": config_dir,
        "settings": config_dir / "settings.json",
        "install_root": install_root,
        "guard": install_root / "guard.py",
        "wrapper": home / ".local" / "bin" / "claude-jsonl-scissors",
        "backup_root": config_dir / "output-guard-backups",
    }


def _load_settings(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"cannot parse existing settings: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"existing settings must contain a JSON object: {path}")
    return value


def _atomic_text(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except OSError:
            pass


def _hook_group(command: str) -> dict:
    return {
        "hooks": [
            {
                "type": "command",
                "command": command,
                "timeout": 2,
            }
        ]
    }


def _group_has_command(group: object, command: str) -> bool:
    if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
        return False
    return any(
        isinstance(hook, dict)
        and hook.get("type") == "command"
        and str(hook.get("command") or "") == command
        for hook in group["hooks"]
    )


def _add_hooks(settings: dict, command: str) -> tuple[dict, list[str]]:
    updated = json.loads(json.dumps(settings))
    hooks = updated.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise RuntimeError("settings.hooks exists but is not a JSON object")
    added: list[str] = []
    for event in HOOK_EVENTS:
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise RuntimeError(f"settings.hooks.{event} exists but is not an array")
        if any(_group_has_command(group, command) for group in groups):
            continue
        groups.append(_hook_group(command))
        added.append(event)
    return updated, added


def _backup_settings(
    settings_path: Path,
    backup_root: Path,
    *,
    label: str = "before-install",
) -> Path | None:
    if not settings_path.is_file():
        return None
    backup_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        backup_root.chmod(0o700)
    except OSError:
        pass
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    destination = backup_root / f"settings.{label}.{stamp}.json"
    counter = 1
    while destination.exists():
        destination = backup_root / f"settings.{label}.{stamp}.{counter}.json"
        counter += 1
    shutil.copy2(settings_path, destination)
    destination.chmod(0o600)
    return destination


def _wrapper_text(installed_scissors: Path) -> str:
    return (
        "#!/bin/sh\n"
        f"exec {shlex.quote(sys.executable)} "
        f"{shlex.quote(str(installed_scissors))} \"$@\"\n"
    )


def install(*, home: Path, dry_run: bool = False) -> dict:
    paths = _paths(home)
    for name in SOURCE_FILES:
        if not (SOURCE_DIR / name).is_file():
            raise RuntimeError(f"release source is incomplete: src/{name}")

    command = (
        f"{shlex.quote(sys.executable)} "
        f"{shlex.quote(str(paths['guard']))}"
    )
    current = _load_settings(paths["settings"])
    updated, added_events = _add_hooks(current, command)
    changed_settings = updated != current
    if dry_run:
        return {
            "dry_run": True,
            "install_root": str(paths["install_root"]),
            "settings": str(paths["settings"]),
            "wrapper": str(paths["wrapper"]),
            "added_events": added_events,
            "changed_settings": changed_settings,
        }

    paths["install_root"].mkdir(parents=True, exist_ok=True)
    for name in SOURCE_FILES:
        destination = paths["install_root"] / name
        shutil.copy2(SOURCE_DIR / name, destination)
        destination.chmod(0o755 if name in {"guard.py", "jsonl_scissors.py"} else 0o644)

    paths["wrapper"].parent.mkdir(parents=True, exist_ok=True)
    _atomic_text(
        paths["wrapper"],
        _wrapper_text(paths["install_root"] / "jsonl_scissors.py"),
        0o755,
    )

    backup = None
    if changed_settings:
        backup = _backup_settings(
            paths["settings"],
            paths["backup_root"],
            label="before-install",
        )
        _atomic_text(
            paths["settings"],
            json.dumps(updated, ensure_ascii=False, indent=2) + "\n",
            0o600,
        )
    return {
        "dry_run": False,
        "install_root": str(paths["install_root"]),
        "settings": str(paths["settings"]),
        "wrapper": str(paths["wrapper"]),
        "backup": str(backup) if backup else "",
        "added_events": added_events,
        "changed_settings": changed_settings,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Install claude-output-guard")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--yes", action="store_true", help="skip the interactive confirmation")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    home = _home()
    preview = install(home=home, dry_run=True)
    print(json.dumps(preview, ensure_ascii=False, indent=2))
    if args.dry_run:
        return 0
    if not args.yes:
        if not sys.stdin.isatty():
            print("refused: use --yes in non-interactive mode", file=sys.stderr)
            return 2
        answer = input("Install these files and merge the two hook entries? [y/N] ")
        if answer.strip().lower() not in {"y", "yes"}:
            print("cancelled")
            return 0
    try:
        result = install(home=home)
    except RuntimeError as exc:
        print(f"install failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print("Installed. Restart Claude Code before testing the live guard.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
