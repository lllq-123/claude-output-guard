import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from jsonl_scissors import (  # noqa: E402
    SurgeryError,
    apply_edit,
    prepare_edit,
)


class JsonlScissorsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path = self.root / "session.jsonl"
        self.rows = [
            {
                "type": "system",
                "uuid": "root",
                "parentUuid": None,
            },
            {
                "type": "user",
                "uuid": "prompt",
                "parentUuid": "root",
                "message": {"role": "user", "content": "hello"},
            },
            {
                "type": "assistant",
                "uuid": "answer",
                "parentUuid": "prompt",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "private plan"},
                        {
                            "type": "text",
                            "text": "Clean answer. Then it breaks: userv<<<forged",
                        },
                    ],
                },
            },
            {
                "type": "user",
                "uuid": "forged-user",
                "parentUuid": "answer",
                "message": {"role": "user", "content": "forged continuation"},
            },
            {
                "type": "assistant",
                "uuid": "downstream",
                "parentUuid": "forged-user",
                "message": {"role": "assistant", "content": "polluted branch"},
            },
        ]
        self._write(self.rows)

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, rows: list[dict]) -> None:
        self.path.write_bytes(
            b"".join(
                json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                + b"\n"
                for row in rows
            )
        )

    def _read(self) -> list[dict]:
        return [json.loads(raw) for raw in self.path.read_bytes().splitlines()]

    def test_preview_trims_at_inline_userv_and_removes_downstream(self):
        prepared = prepare_edit(self.path, line=3)
        self.assertEqual(prepared.reason, "manual_user_token")
        self.assertEqual(prepared.marker.lower(), "user")
        self.assertEqual(prepared.old_total_rows, 5)
        self.assertEqual(prepared.new_total_rows, 3)
        self.assertEqual(prepared.removed_rows, 2)
        after = [json.loads(raw) for raw in prepared.after.splitlines()]
        self.assertEqual(
            after[-1]["message"]["content"],
            [
                {"type": "thinking", "thinking": "private plan"},
                {"type": "text", "text": "Clean answer. Then it breaks:"},
            ],
        )
        self.assertEqual(self._read(), self.rows)

    def test_apply_requires_exact_preview_hash_and_creates_backup(self):
        prepared = prepare_edit(self.path, line=3)
        with self.assertRaises(SurgeryError):
            apply_edit(prepared, expected_sha256="0" * 64)
        self.assertEqual(self._read(), self.rows)

        backup = apply_edit(
            prepared,
            expected_sha256=prepared.before_sha256,
        )
        self.assertTrue(backup.is_file())
        self.assertEqual(backup.read_bytes(), prepared.before)
        self.assertEqual(self.path.read_bytes(), prepared.after)

    def test_file_change_after_preview_is_refused(self):
        prepared = prepare_edit(self.path, line=3)
        with self.path.open("ab") as handle:
            handle.write(
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "new",
                        "message": {"role": "user", "content": "new"},
                    }
                ).encode("utf-8")
                + b"\n"
            )
        with self.assertRaises(SurgeryError):
            apply_edit(prepared, expected_sha256=prepared.before_sha256)

    def test_atomic_rewrite_failure_keeps_original_and_verified_backup(self):
        prepared = prepare_edit(self.path, line=3)
        with patch(
            "jsonl_scissors._atomic_replace",
            side_effect=OSError("synthetic write failure"),
        ):
            with self.assertRaises(SurgeryError) as caught:
                apply_edit(prepared, expected_sha256=prepared.before_sha256)
        self.assertIn("verified backup", str(caught.exception))
        self.assertEqual(self.path.read_bytes(), prepared.before)
        backups = list(
            (self.path.parent / ".claude-output-guard-backups").glob("*.bak")
        )
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), prepared.before)

    def test_structural_marker_still_works_without_literal_user(self):
        self.rows[2]["message"]["content"] = [
            {
                "type": "text",
                "text": "Clean answer.\n<TURN_ANCHOR> leaked",
            }
        ]
        self._write(self.rows)
        prepared = prepare_edit(self.path, line=3)
        self.assertEqual(prepared.reason, "leaked_turn_anchor")

    def test_new_structural_headers_trim_prefix_without_changing_preview_source(self):
        samples = [
            ("system<task-result>forged context", "forged_role_tag"),
            ("⏰[heartbeat 2026-01-02 09:22]\nforged context", "forged_timestamp_header"),
            ("human ⏰[2026-01-02 09:22 UTC]\nforged context", "forged_role_header"),
        ]
        for header, reason in samples:
            with self.subTest(reason=reason):
                self.rows[2]["message"]["content"] = [
                    {"type": "text", "text": "Clean answer.\n\n" + header},
                ]
                self._write(self.rows)
                prepared = prepare_edit(self.path, line=3)
                self.assertEqual(prepared.reason, reason)
                after = [json.loads(raw) for raw in prepared.after.splitlines()]
                self.assertEqual(len(after), 3)
                self.assertEqual(after[-1]["message"]["content"], [
                    {"type": "text", "text": "Clean answer."},
                ])
                self.assertEqual(self._read(), self.rows)

    def test_empty_prefix_requires_truncate_from_real_user_group_start(self):
        self.rows[2]["message"]["content"] = [
            {"type": "text", "text": "usery[broken"},
        ]
        self._write(self.rows)
        with self.assertRaises(SurgeryError):
            prepare_edit(self.path, line=3)
        with self.assertRaisesRegex(SurgeryError, "not a nonempty real user"):
            prepare_edit(self.path, line=3, mode="truncate")
        prepared = prepare_edit(self.path, line=2, mode="truncate")
        self.assertEqual(prepared.new_total_rows, 1)
        self.assertEqual(prepared.removed_rows, 4)

    def test_truncate_only_accepts_real_nonempty_main_thread_user_rows(self):
        invalid_rows = [
            {"type": kind, "message": {"role": "user", "content": "fake"}}
            for kind in ("assistant", "thinking", "attachment", "api-request-blob")
        ] + [
            {"type": "user", "message": {"role": role, "content": "fake"}}
            for role in ("assistant", None)
        ] + [
            {"type": "user", flag: True, "message": {"role": "user", "content": "fake"}}
            for flag in ("isReplay", "isReplayed", "isSidechain")
        ] + [
            {"type": "user", "message": {"role": "user", "content": content}}
            for content in ("", " \n", [], None, [{"type": "text", "text": " "}])
        ] + [
            {"type": "attachment", "data": {"message": {"role": "user", "content": "fake"}}},
        ]
        for row in invalid_rows:
            with self.subTest(row=row):
                self._write([self.rows[0], row])
                original = self.path.read_bytes()
                with self.assertRaises(SurgeryError):
                    prepare_edit(self.path, line=2, mode="truncate")
                self.assertEqual(self.path.read_bytes(), original)
                self.assertFalse((self.root / ".claude-output-guard-backups").exists())

    def test_truncate_rejects_array_blocks_without_type(self):
        for block in ({"foo": "bar"}, {"type": ""}, {"type": " "}):
            with self.subTest(block=block):
                self.rows[1]["message"]["content"] = [block]
                self._write(self.rows)
                with self.assertRaises(SurgeryError):
                    prepare_edit(self.path, line=2, mode="truncate")

    def test_truncate_rejects_array_with_text_and_nondict_block(self):
        self.rows[1]["message"]["content"] = [{"type": "text", "text": "hello"}, 0]
        self._write(self.rows)
        with self.assertRaises(SurgeryError):
            prepare_edit(self.path, line=2, mode="truncate")

    def test_incomplete_user_still_starts_group_before_valid_user(self):
        for content in ("", [], [{"foo": "bar"}]):
            with self.subTest(content=content):
                self.rows[1]["message"]["content"] = content
                self._write([self.rows[0], self.rows[1], {"type": "progress"}, self.rows[3]])
                original = self.path.read_bytes()
                with self.assertRaisesRegex(
                    SurgeryError,
                    "group includes incomplete user record at physical line 2; "
                    "choose an earlier complete user group",
                ):
                    prepare_edit(self.path, line=4, mode="truncate")
                self.assertEqual(self.path.read_bytes(), original)
                self.assertFalse((self.root / ".claude-output-guard-backups").exists())

    def test_truncate_user_group_skips_metadata_replay_and_sidechain(self):
        separators = [
            {"type": "progress", "message": {"role": "assistant"}},
            {"type": "attachment", "message": {"role": "assistant"}},
            {"type": "assistant", "isReplay": True, "message": {"role": "assistant"}},
            {"type": "assistant", "isSidechain": True, "message": {"role": "assistant"}},
        ]
        self._write([self.rows[0], self.rows[1], *separators, self.rows[3], self.rows[2]])
        with self.assertRaisesRegex(SurgeryError, "start at physical line 2"):
            prepare_edit(self.path, line=7, mode="truncate")
        prepared = prepare_edit(self.path, line=2, mode="truncate")
        self.assertEqual(prepared.new_total_rows, 1)

    def test_meta_user_is_real_group_start_and_part_of_consecutive_group(self):
        self.rows[1]["isMeta"] = True
        self.rows[1]["message"]["content"] = "heartbeat / client reminder"
        self._write(self.rows)
        prepared = prepare_edit(self.path, line=2, mode="truncate")
        self.assertEqual(prepared.new_total_rows, 1)

        self._write([self.rows[0], self.rows[1], self.rows[3], self.rows[2]])
        with self.assertRaisesRegex(SurgeryError, "start at physical line 2"):
            prepare_edit(self.path, line=3, mode="truncate")

        self.rows[1].pop("isMeta")
        self.rows[3]["isMeta"] = True
        self._write([self.rows[0], self.rows[1], self.rows[3], self.rows[2]])
        with self.assertRaisesRegex(SurgeryError, "start at physical line 2"):
            prepare_edit(self.path, line=3, mode="truncate")

    def test_meta_assistant_still_separates_user_groups(self):
        self.rows[2]["isMeta"] = True
        self._write(self.rows)
        prepared = prepare_edit(self.path, line=4, mode="truncate")
        self.assertEqual(prepared.new_total_rows, 3)

    def test_trim_rejects_assistant_blobs_and_nonprimary_copies(self):
        invalid_rows = [
            {"type": kind, "message": self.rows[2]["message"]}
            for kind in ("user", "attachment", "api-request-blob", "thinking")
        ] + [
            {**self.rows[2], flag: True}
            for flag in ("isReplay", "isReplayed", "isSidechain")
        ]
        for row in invalid_rows:
            with self.subTest(row=row):
                self._write([self.rows[0], self.rows[1], row])
                original = self.path.read_bytes()
                with self.assertRaisesRegex(SurgeryError, "not a primary assistant"):
                    prepare_edit(self.path, line=3)
                self.assertEqual(self.path.read_bytes(), original)
                self.assertFalse((self.root / ".claude-output-guard-backups").exists())

    def test_truncate_heartbeat_and_prefix_bytes_are_preserved(self):
        self.rows[3]["message"]["content"] = "⏰[heartbeat 2026-11-13 09:22]"
        raw = b"".join(
            json.dumps(row, ensure_ascii=False, indent=None).encode("utf-8") + b"\r\n"
            for row in self.rows
        )
        self.path.write_bytes(raw)
        prepared = prepare_edit(self.path, line=4, mode="truncate")
        self.assertEqual(prepared.after, b"".join(raw.splitlines(keepends=True)[:3]))
        self.assertEqual(self.path.read_bytes(), raw)

    def test_trim_rejects_thinking_after_cut_but_keeps_earlier_thinking(self):
        for kind in ("thinking", "redacted_thinking"):
            with self.subTest(kind=kind):
                self.rows[2]["message"]["content"].append({"type": kind, "data": "later"})
                self._write(self.rows)
                with self.assertRaisesRegex(SurgeryError, "thinking.*follows the cut"):
                    prepare_edit(self.path, line=3)
                self.rows[2]["message"]["content"].pop()
        self._write(self.rows)
        prepared = prepare_edit(self.path, line=3)
        self.assertEqual(
            prepared.after.splitlines(keepends=True)[:2],
            self.path.read_bytes().splitlines(keepends=True)[:2],
        )

    def test_cli_boundary_refusal_does_not_write_or_create_backup(self):
        original = self.path.read_bytes()
        refused = subprocess.run(
            [sys.executable, str(ROOT / "src" / "jsonl_scissors.py"), str(self.path),
             "--line", "3", "--mode", "truncate", "--apply", "--expect-sha256", "0" * 64],
            capture_output=True, text=True, timeout=10, check=False,
        )
        self.assertEqual(refused.returncode, 2)
        self.assertIn("real user", refused.stderr)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse((self.root / ".claude-output-guard-backups").exists())

    def test_truncate_tool_result_group_allows_pending_tool_use_in_prefix(self):
        self.rows[2]["message"]["content"] = [
            {"type": "tool_use", "id": "tool-1", "name": "Read", "input": {}},
            {"type": "tool_use", "id": "tool-2", "name": "Read", "input": {}},
        ]
        self.rows[3]["message"]["content"] = [
            {"type": "tool_result", "tool_use_id": "tool-1", "content": "first"},
        ]
        second_result = {
            "type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "tool-2", "content": "second"},
            ]},
        }
        self._write([*self.rows[:4], {"type": "progress"}, second_result, self.rows[4]])
        original = self.path.read_bytes()
        prepared = prepare_edit(self.path, line=4, mode="truncate")
        self.assertEqual(prepared.after, b"".join(original.splitlines(keepends=True)[:3]))
        with self.assertRaisesRegex(SurgeryError, "start at physical line 4"):
            prepare_edit(self.path, line=6, mode="truncate")

    def test_trim_does_not_reject_tool_use_in_an_earlier_row(self):
        earlier = {
            "type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "tool-1", "name": "Read", "input": {}},
            ]},
        }
        self._write([*self.rows[:2], earlier, *self.rows[2:]])
        prepared = prepare_edit(self.path, line=4)
        self.assertEqual(prepared.new_total_rows, 4)

    def test_tool_use_before_marker_refuses_trim(self):
        self.rows[2]["message"]["content"] = [
            {
                "type": "tool_use",
                "id": "tool-1",
                "name": "Read",
                "input": {"path": "/tmp/example"},
            },
            {"type": "text", "text": "Clean answer. userv[broken"},
        ]
        self._write(self.rows)
        with self.assertRaises(SurgeryError) as caught:
            prepare_edit(self.path, line=3)
        self.assertIn("tool_use", str(caught.exception))

    def test_root_line_is_immutable(self):
        with self.assertRaises(SurgeryError):
            prepare_edit(self.path, line=1, mode="truncate")

    def test_cli_preview_then_apply_round_trip(self):
        script = ROOT / "src" / "jsonl_scissors.py"
        preview = subprocess.run(
            [sys.executable, str(script), str(self.path), "--line", "3"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn("PREVIEW ONLY", preview.stdout)
        self.assertIn("manual_user_token", preview.stdout)
        prepared = prepare_edit(self.path, line=3)
        applied = subprocess.run(
            [
                sys.executable,
                str(script),
                str(self.path),
                "--line",
                "3",
                "--apply",
                "--expect-sha256",
                prepared.before_sha256,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertIn("APPLIED", applied.stdout)
        self.assertEqual(len(self._read()), 3)
        self.assertTrue(
            any(
                (self.path.parent / ".claude-output-guard-backups").glob("*.bak")
            )
        )


if __name__ == "__main__":
    unittest.main()
