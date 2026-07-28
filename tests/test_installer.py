import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import install as installer  # noqa: E402
import uninstall as uninstaller  # noqa: E402


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.config = self.home / ".claude"
        self.settings = self.config / "settings.json"
        self.env = patch.dict(
            os.environ,
            {"CLAUDE_CONFIG_DIR": str(self.config)},
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _write_settings(self, value: dict) -> None:
        self.config.mkdir(parents=True, exist_ok=True)
        self.settings.write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def test_install_preserves_existing_hooks_and_is_idempotent(self):
        existing = {
            "hooks": {
                "UserPromptSubmit": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": "python3 /tmp/unrelated.py",
                                "timeout": 5,
                            }
                        ]
                    }
                ]
            },
            "permissions": {"allow": ["Read"]},
        }
        self._write_settings(existing)
        first = installer.install(home=self.home)
        installed = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual(installed["permissions"], existing["permissions"])
        self.assertEqual(len(installed["hooks"]["MessageDisplay"]), 1)
        self.assertEqual(len(installed["hooks"]["UserPromptSubmit"]), 2)
        self.assertEqual(set(first["added_events"]), set(installer.HOOK_EVENTS))
        self.assertTrue(Path(first["install_root"]).is_dir())
        self.assertTrue(Path(first["wrapper"]).is_file())
        self.assertTrue(Path(first["backup"]).is_file())

        second = installer.install(home=self.home)
        rerun = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual(rerun, installed)
        self.assertEqual(second["added_events"], [])
        self.assertFalse(second["changed_settings"])

    def test_uninstall_removes_only_owned_entries_and_keeps_recovery_copy(self):
        self._write_settings(
            {
                "hooks": {
                    "UserPromptSubmit": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "python3 /tmp/unrelated.py",
                                }
                            ]
                        }
                    ]
                }
            }
        )
        installed = installer.install(home=self.home)
        result = uninstaller.uninstall(home=self.home)
        remaining = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertNotIn("MessageDisplay", remaining["hooks"])
        self.assertEqual(
            remaining["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"],
            "python3 /tmp/unrelated.py",
        )
        self.assertEqual(set(result["removed_events"]), set(installer.HOOK_EVENTS))
        self.assertTrue(Path(result["installed_files_moved_to"]).is_dir())
        self.assertTrue(Path(result["settings_backup"]).is_file())
        self.assertFalse(Path(installed["wrapper"]).exists())

    def test_uninstall_preserves_unrelated_command_in_same_group(self):
        paths = installer._paths(self.home)
        owned_command = (
            f"{sys.executable} {paths['guard']}"
        )
        self._write_settings(
            {
                "hooks": {
                    "MessageDisplay": [
                        {
                            "matcher": "",
                            "hooks": [
                                {"type": "command", "command": owned_command},
                                {
                                    "type": "command",
                                    "command": "python3 /tmp/unrelated-display.py",
                                },
                            ],
                        }
                    ]
                }
            }
        )
        result = uninstaller.uninstall(home=self.home)
        remaining = json.loads(self.settings.read_text(encoding="utf-8"))
        group = remaining["hooks"]["MessageDisplay"][0]
        self.assertEqual(group["matcher"], "")
        self.assertEqual(
            group["hooks"],
            [{"type": "command", "command": "python3 /tmp/unrelated-display.py"}],
        )
        self.assertEqual(result["removed_events"], ["MessageDisplay"])

    def test_dry_run_writes_nothing(self):
        preview = installer.install(home=self.home, dry_run=True)
        self.assertTrue(preview["dry_run"])
        self.assertFalse(self.settings.exists())
        self.assertFalse(Path(preview["install_root"]).exists())
        self.assertFalse(Path(preview["wrapper"]).exists())

    def test_malformed_settings_are_refused(self):
        self.config.mkdir(parents=True, exist_ok=True)
        self.settings.write_text("{not json}\n", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            installer.install(home=self.home)

    def test_cli_install_and_uninstall_round_trip_in_temp_home(self):
        env = os.environ.copy()
        env["CLAUDE_OUTPUT_GUARD_TEST_HOME"] = str(self.home)
        env["CLAUDE_CONFIG_DIR"] = str(self.config)
        installed = subprocess.run(
            [sys.executable, str(ROOT / "install.py"), "--yes"],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=False,
        )
        self.assertEqual(installed.returncode, 0, installed.stderr)
        paths = installer._paths(self.home)
        self.assertTrue(paths["guard"].is_file())
        self.assertTrue(paths["wrapper"].is_file())
        guard_env = env.copy()
        guard_env["CLAUDE_OUTPUT_GUARD_DRY_RUN"] = "1"
        guard_env["CLAUDE_OUTPUT_GUARD_STATE_DIR"] = str(self.home / "guard-state")
        clean_hook = subprocess.run(
            [sys.executable, str(paths["guard"])],
            input=json.dumps(
                {
                    "hook_event_name": "MessageDisplay",
                    "session_id": "installed-smoke",
                    "turn_id": "turn",
                    "message_id": "message",
                    "final": True,
                    "delta": "normal assistant answer",
                }
            ),
            capture_output=True,
            text=True,
            env=guard_env,
            timeout=10,
            check=False,
        )
        self.assertEqual(clean_hook.returncode, 0, clean_hook.stderr)
        self.assertEqual(clean_hook.stdout, "")
        scissors_help = subprocess.run(
            [str(paths["wrapper"]), "--help"],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=False,
        )
        self.assertEqual(scissors_help.returncode, 0, scissors_help.stderr)
        self.assertIn("Preview and recoverably trim", scissors_help.stdout)
        removed = subprocess.run(
            [sys.executable, str(ROOT / "uninstall.py"), "--yes"],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=False,
        )
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse(paths["install_root"].exists())
        self.assertFalse(paths["wrapper"].exists())


if __name__ == "__main__":
    unittest.main()
