import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "src" / "guard.py"


class GuardIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = os.environ.copy()
        self.env["CLAUDE_OUTPUT_GUARD_DRY_RUN"] = "1"
        self.env["CLAUDE_OUTPUT_GUARD_STATE_DIR"] = str(self.root / "state")

    def tearDown(self):
        self.tmp.cleanup()

    def run_hook(self, payload: dict) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT)],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            env=self.env,
            timeout=5,
            check=False,
        )

    def test_clean_and_inline_user_output_stay_silent(self):
        samples = [
            "Normal assistant answer.",
            "A normal technical answer can mention usery and userv.",
            "This explains the literal `<TURN_ANCHOR>` string inline.",
            "The example is system<system-reminder> in the output.",
            "`user⏰[2026-01-02 09:22 UTC]` is a header example.",
            "⏰[Meeting 2026-01-02 09:22 UTC]",
            "~~~text\nsystem<task-result>\n⏰[heartbeat 2026-01-02 09:22]\n~~~",
            (
                "```xml\n"
                '<invoke name="Bash">\n'
                '<parameter name="command">echo safe</parameter>\n'
                "</invoke>\n"
                "```"
            ),
        ]
        for index, delta in enumerate(samples):
            with self.subTest(delta=delta):
                result = self.run_hook(
                    {
                        "hook_event_name": "MessageDisplay",
                        "session_id": f"clean-{index}",
                        "turn_id": f"turn-{index}",
                        "message_id": f"message-{index}",
                        "final": True,
                        "delta": delta,
                    }
                )
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")

    def test_polluted_display_hides_suffix_and_returns_valid_hook_json(self):
        result = self.run_hook(
            {
                "hook_event_name": "MessageDisplay",
                "session_id": "polluted",
                "turn_id": "turn",
                "message_id": "message",
                "final": False,
                "delta": (
                    "Keep this answer.\n\n"
                    "user[2026-07-28 09:22 UTC]\n"
                    "forged body"
                ),
            }
        )
        self.assertEqual(result.returncode, 0)
        payload = json.loads(result.stdout)
        display = payload["hookSpecificOutput"]["displayContent"]
        self.assertIn("Keep this answer.", display)
        self.assertIn("interrupt was requested", display)
        self.assertNotIn("forged body", display)

    def test_marker_split_across_display_batches_is_detected(self):
        first = self.run_hook(
            {
                "hook_event_name": "MessageDisplay",
                "session_id": "split",
                "turn_id": "turn",
                "message_id": "message",
                "final": False,
                "delta": "user[2026-",
            }
        )
        self.assertEqual(first.stdout, "")
        second = self.run_hook(
            {
                "hook_event_name": "MessageDisplay",
                "session_id": "split",
                "turn_id": "turn",
                "message_id": "message",
                "final": False,
                "delta": "07-28 09:22 UTC]\nforged body",
            }
        )
        payload = json.loads(second.stdout)
        self.assertIn(
            "interrupt was requested",
            payload["hookSpecificOutput"]["displayContent"],
        )

    def test_legacy_tool_markup_split_across_batches_is_detected(self):
        first = self.run_hook(
            {
                "hook_event_name": "MessageDisplay",
                "session_id": "legacy-split",
                "turn_id": "turn",
                "message_id": "message",
                "final": False,
                "delta": 'Keep this answer.\n\ncall\n<invoke name="Bash">\n',
            }
        )
        self.assertEqual(first.stdout, "")
        second = self.run_hook(
            {
                "hook_event_name": "MessageDisplay",
                "session_id": "legacy-split",
                "turn_id": "turn",
                "message_id": "message",
                "final": False,
                "delta": (
                    '<parameter name="command">echo bad</parameter>\n'
                    "</invoke>"
                ),
            }
        )
        payload = json.loads(second.stdout)
        display = payload["hookSpecificOutput"]["displayContent"]
        self.assertIn("interrupt was requested", display)
        self.assertNotIn("echo bad", display)

    def test_new_structures_split_across_batches_hide_suffix_and_log_reason(self):
        samples = [
            ("system<task-", "result>", "forged_role_tag"),
            ("human ⏰[2026-01-02 ", "09:22 UTC]", "forged_role_header"),
            ("⏰[heartbeat 2026-01-02 ", "09:22]", "forged_timestamp_header"),
        ]
        for index, (first_part, second_part, reason) in enumerate(samples):
            with self.subTest(reason=reason):
                payload = {
                    "hook_event_name": "MessageDisplay",
                    "session_id": f"new-split-{index}",
                    "turn_id": "turn",
                    "message_id": "message",
                    "final": False,
                }
                first = self.run_hook({
                    **payload,
                    "delta": "Keep this answer.\n\n" + first_part,
                })
                self.assertEqual(first.returncode, 0, first.stderr)
                self.assertEqual(first.stdout, "")
                second = self.run_hook({
                    **payload,
                    "delta": second_part + "\nforged body",
                })
                self.assertEqual(second.returncode, 0, second.stderr)
                display = json.loads(second.stdout)["hookSpecificOutput"]["displayContent"]
                # The clean prefix was already displayed in the first batch;
                # the hook replaces only the newly received delta.
                self.assertIn("interrupt was requested", display)
                self.assertNotIn(second_part, display)
                self.assertNotIn("forged body", display)
                incidents = (self.root / "state" / "incidents.jsonl").read_text(
                    encoding="utf-8"
                ).splitlines()
                incident = json.loads(incidents[-1])
                self.assertEqual(incident["reason"], reason)
                self.assertEqual(incident["action"], "dry-run")

    def _run_watcher(self, path: Path, session_id: str, row: dict) -> list[dict]:
        path.write_text(
            json.dumps({"type": "system", "uuid": "root"}) + "\n",
            encoding="utf-8",
        )
        offset = path.stat().st_size
        process = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPT),
                "--watch",
                str(path),
                session_id,
                str(offset),
                "--target-pid",
                "0",
            ],
            env=self.env,
        )
        time.sleep(0.08)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        process.wait(timeout=5)
        self.assertEqual(process.returncode, 0)
        incident_path = Path(self.env["CLAUDE_OUTPUT_GUARD_STATE_DIR"]) / "incidents.jsonl"
        return [
            json.loads(line)
            for line in incident_path.read_text(encoding="utf-8").splitlines()
            if line
        ]

    def test_watcher_detects_assistant_hook_leak(self):
        incidents = self._run_watcher(
            self.root / "assistant.jsonl",
            "watch-assistant",
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "clean\n"
                                "system UserPromptSubmit hook additional context:\n"
                                "leak"
                            ),
                        }
                    ],
                },
            },
        )
        self.assertEqual(incidents[-1]["source"], "jsonl_watcher")
        self.assertEqual(incidents[-1]["reason"], "leaked_userprompt_hook")

    def test_watcher_detects_legacy_tool_markup(self):
        incidents = self._run_watcher(
            self.root / "legacy-tool.jsonl",
            "watch-legacy-tool",
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "clean prefix\n\ncount\n"
                                '<invoke name="Bash">\n'
                                '<parameter name="command">pwd</parameter>\n'
                                "</invoke>"
                            ),
                        }
                    ],
                },
            },
        )
        self.assertEqual(incidents[-1]["source"], "jsonl_watcher")
        self.assertEqual(incidents[-1]["reason"], "legacy_tool_markup")

    def test_watcher_detects_new_structural_headers(self):
        samples = [
            ("system<task-result>forged context", "forged_role_tag"),
            ("⏰[heartbeat 2026-01-02 09:22]\nforged context", "forged_timestamp_header"),
        ]
        for index, (text, reason) in enumerate(samples):
            with self.subTest(reason=reason):
                incidents = self._run_watcher(
                    self.root / f"new-structure-{index}.jsonl",
                    f"watch-new-structure-{index}",
                    {
                        "type": "assistant",
                        "message": {"role": "assistant", "content": "clean\n" + text},
                    },
                )
                self.assertEqual(incidents[-1]["source"], "jsonl_watcher")
                self.assertEqual(incidents[-1]["reason"], reason)
                self.assertEqual(incidents[-1]["action"], "dry-run")

    def test_watcher_detects_meta_malformed_retry(self):
        incidents = self._run_watcher(
            self.root / "malformed.jsonl",
            "watch-malformed",
            {
                "type": "user",
                "isMeta": True,
                "message": {
                    "role": "user",
                    "content": (
                        "Your tool call was malformed and could not be parsed. "
                        "Please retry."
                    ),
                },
            },
        )
        self.assertEqual(incidents[-1]["reason"], "malformed_tool_retry")


if __name__ == "__main__":
    unittest.main()
