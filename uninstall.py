#!/usr/bin/env python3
"""Remove only this project's hook entries and preserve recoverable backups."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import sys
from datetime import datetime
from pathlib import Path

import install as installer


def _hook_targets_guard(hook: object, guard_path: Path) -> bool:
    if not isinstance(hook, dict) or hook.get("type") != "command":
        return False
    expected = str(guard_path)
    try:
        parts = shlex.split(str(hook.get("command") or ""))
    except ValueError:
        return False
    return bool(parts and parts[-1] == expected)


def _remove_command(settings: dict, guard_path: Path) -> tuple[dict, list[str]]:
    updated = json.loads(json.dumps(settings))
    hooks = updated.get("hooks")
    if not isinstance(hooks, dict):
        return updated, []
    removed: list[str] = []
    for event in installer.HOOK_EVENTS:
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        kept_groups: list[object] = []
        event_changed = False
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                kept_groups.append(group)
                continue
            kept_hooks = [
                hook
                for hook in group["hooks"]
                if not _hook_targets_guard(hook, guard_path)
            ]
            if len(kept_hooks) == len(group["hooks"]):
                kept_groups.append(group)
                continue
            event_changed = True
            if kept_hooks:
                kept_group = dict(group)
                kept_group["hooks"] = kept_hooks
                kept_groups.append(kept_group)
        if not event_changed:
            continue
        removed.append(event)
        if kept_groups:
            hooks[event] = kept_groups
        else:
            hooks.pop(event, None)
    if not hooks:
        updated.pop("hooks", None)
    return updated, removed


def uninstall(*, home: Path, dry_run: bool = False) -> dict:
    paths = installer._paths(home)
    current = installer._load_settings(paths["settings"])
    updated, removed_events = _remove_command(current, paths["guard"])
    changed_settings = updated != current
    if dry_run:
        return {
            "dry_run": True,
            "removed_events": removed_events,
            "changed_settings": changed_settings,
            "install_root_exists": paths["install_root"].is_dir(),
            "wrapper_exists": paths["wrapper"].is_file(),
        }

    backup = None
    if changed_settings:
        backup = installer._backup_settings(
            paths["settings"],
            paths["backup_root"],
            label="before-uninstall",
        )
        installer._atomic_text(
            paths["settings"],
            json.dumps(updated, ensure_ascii=False, indent=2) + "\n",
            0o600,
        )

    moved_install = ""
    if paths["install_root"].is_dir():
        paths["backup_root"].mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
        destination = paths["backup_root"] / f"uninstalled-files.{stamp}"
        counter = 1
        while destination.exists():
            destination = paths["backup_root"] / f"uninstalled-files.{stamp}.{counter}"
            counter += 1
        shutil.move(str(paths["install_root"]), str(destination))
        moved_install = str(destination)

    scissors_path = str(paths["install_root"] / "jsonl_scissors.py")
    wrapper_removed = False
    if paths["wrapper"].is_file():
        try:
            wrapper_contents = paths["wrapper"].read_text(encoding="utf-8")
        except OSError:
            wrapper_contents = ""
        if (
            wrapper_contents.startswith("#!/bin/sh\nexec ")
            and shlex.quote(scissors_path) in wrapper_contents
            and wrapper_contents.endswith(' "$@"\n')
        ):
            paths["wrapper"].unlink()
            wrapper_removed = True

    return {
        "dry_run": False,
        "removed_events": removed_events,
        "changed_settings": changed_settings,
        "settings_backup": str(backup) if backup else "",
        "installed_files_moved_to": moved_install,
        "wrapper_removed": wrapper_removed,
        "state_preserved": str(paths["config_dir"] / "output-guard-state"),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Uninstall claude-output-guard")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--yes", action="store_true", help="skip the interactive confirmation")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    home = installer._home()
    preview = uninstall(home=home, dry_run=True)
    print(json.dumps(preview, ensure_ascii=False, indent=2))
    if args.dry_run:
        return 0
    if not args.yes:
        if not sys.stdin.isatty():
            print("refused: use --yes in non-interactive mode", file=sys.stderr)
            return 2
        answer = input("Remove only claude-output-guard's hook entries? [y/N] ")
        if answer.strip().lower() not in {"y", "yes"}:
            print("cancelled")
            return 0
    try:
        result = uninstall(home=home)
    except (OSError, RuntimeError) as exc:
        print(f"uninstall failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
