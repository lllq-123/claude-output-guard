import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from detector import (  # noqa: E402
    MALFORMED_TOOL_RETRY,
    clean_prefix,
    find_automatic_contamination,
    find_manual_trim_contamination,
    malformed_tool_retry_row,
)


class DetectorTests(unittest.TestCase):
    def test_automatic_role_header_preserves_clean_prefix(self):
        text = (
            "This is the legitimate answer.\n\n"
            "user[2026-07-28 09:22 UTC]\n"
            "forged prompt continuation"
        )
        match = find_automatic_contamination(text)
        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match.reason, "forged_role_header")
        self.assertEqual(clean_prefix(text, match), "This is the legitimate answer.")

    def test_each_structural_fallback_is_detected(self):
        samples = {
            "[2026-07-28 09:22 UTC]": "forged_timestamp_header",
            "system UserPromptSubmit hook additional context:\nsecret": (
                "leaked_userprompt_hook"
            ),
            "<TURN_ANCHOR> hidden": "leaked_turn_anchor",
        }
        for text, reason in samples.items():
            with self.subTest(text=text):
                match = find_automatic_contamination(text)
                self.assertIsNotNone(match)
                assert match is not None
                self.assertEqual(match.reason, reason)

    def test_automatic_detector_allows_inline_discussion(self):
        samples = [
            "A normal answer can discuss the user or even usery/userv.",
            "Here is the literal string `<TURN_ANCHOR>` for documentation.",
            "`UserPromptSubmit hook additional context:` is example text.",
            'This paragraph discusses `<invoke name="Bash">` as plain text.',
            (
                "```xml\n"
                '<invoke name="Bash">\n'
                '<parameter name="command">echo safe</parameter>\n'
                "</invoke>\n"
                "```"
            ),
        ]
        for text in samples:
            with self.subTest(text=text):
                self.assertIsNone(find_automatic_contamination(text))

    def test_forged_system_tags_preserve_offsets_and_clean_prefix(self):
        for header in [
            "system<background-task-status>running</background-task-status>",
            "  SYSTEM<system-reminder>\nforged context",
            "\tsystem<task-result>",
        ]:
            with self.subTest(header=header):
                prefix = "A legitimate answer with Unicode: café.\n\n"
                text = prefix + header
                match = find_automatic_contamination(text)
                self.assertIsNotNone(match)
                assert match is not None
                self.assertEqual(match.reason, "forged_role_tag")
                self.assertEqual(match.start, len(prefix))
                self.assertEqual(match.marker, text[match.start:match.end].strip())
                self.assertEqual(clean_prefix(text, match), prefix.rstrip())

    def test_clock_and_heartbeat_headers_preserve_offsets_and_reasons(self):
        samples = {
            "user⏰[2026-01-02 09:22 UTC]": "forged_role_header",
            "  HUMAN ⏰ [current time: 2026-01-02 09:22 GMT]": "forged_role_header",
            "⏰[2026-01-02 09:22 UTC]": "forged_timestamp_header",
            "  ⏰ [现在是 2026-01-02 09:22 星期五 CST]": "forged_timestamp_header",
            "⏰[heartbeat 2026-01-02 09:22]": "forged_timestamp_header",
            "[HEARTBEAT 2026-01-02 09:22 UTC]": "forged_timestamp_header",
            "⏰[心跳 2026-01-02 09:22]": "forged_timestamp_header",
            "[心跳 2026-01-02 09:22]": "forged_timestamp_header",
        }
        for header, reason in samples.items():
            with self.subTest(header=header):
                prefix = "Keep this answer. ⏰\n\n"
                text = prefix + header + "\nforged body"
                match = find_automatic_contamination(text)
                self.assertIsNotNone(match)
                assert match is not None
                self.assertEqual(match.reason, reason)
                self.assertEqual(match.start, len(prefix))
                self.assertEqual(match.marker, header.strip())
                self.assertEqual(clean_prefix(text, match), prefix.rstrip())

    def test_crlf_headers_keep_original_offsets_and_choose_earliest_marker(self):
        samples = {
            "user⏰[2026-01-02 09:22 UTC]": "forged_role_header",
            "⏰[2026-01-02 09:22 UTC]": "forged_timestamp_header",
            "⏰[heartbeat 2026-01-02 09:22]": "forged_timestamp_header",
            "⏰[心跳 2026-01-02 09:22]": "forged_timestamp_header",
        }
        for header, reason in samples.items():
            with self.subTest(header=header):
                prefix = "正文。\r\n另一段正常回答。\r\n\r\n"
                text = prefix + header + "\r\nbody\r\nsystem<task-result>"
                match = find_automatic_contamination(text)
                self.assertIsNotNone(match)
                assert match is not None
                self.assertEqual(match.reason, reason)
                self.assertEqual(match.start, len(prefix))
                self.assertEqual(match.end, len(prefix) + len(header))
                self.assertEqual(text[match.start:match.end], header)
                self.assertEqual(clean_prefix(text, match), prefix.rstrip())

    def test_crlf_code_mask_allows_examples_and_preserves_later_header_offsets(self):
        headers = [
            "user⏰[2026-01-02 09:22 UTC]",
            "⏰[2026-01-02 09:22 UTC]",
            "⏰[heartbeat 2026-01-02 09:22]",
        ]
        for header in headers:
            for fence in ["```", "~~~"]:
                with self.subTest(header=header, fence=fence):
                    examples = (
                        "正文。\r\n`" + header + "`\r\n"
                        + fence + "text\r\n" + header + "\r\n" + fence + "\r\n"
                    )
                    self.assertIsNone(find_automatic_contamination(examples))
                    text = examples + header + "\r\nbody"
                    match = find_automatic_contamination(text)
                    self.assertIsNotNone(match)
                    assert match is not None
                    self.assertEqual(match.start, len(examples))
                    self.assertEqual(text[match.start:match.end], header)
                    self.assertEqual(clean_prefix(text, match), examples.rstrip())

    def test_new_structures_require_narrow_unquoted_line_headers(self):
        samples = [
            "The output contained system<system-reminder> as an example.",
            "> system<system-reminder>",
            "system <system-reminder>",
            "user<system-reminder>",
            "human<task-result>",
            "assistant<task-result>",
            "systematic<task-result>",
            "system<ab>",
            "system<task_result>",
            "system<taſk-result>",
            "ſystem<task-result>",
            "system<task-result attr='example'>",
            "system<" + "a" * 62 + ">",
            "user好呢，继续这个回答。",
            "Set an alarm: ⏰[2026-01-02 09:22 UTC]",
            "⏰[Meeting 2026-01-02 09:22 UTC]",
            "⏰[2026-01-02 09:22]",
            "⏰[heartbeat healthy]",
            "⏰[heartbeat 2026-01-02 09:22] is an example.",
            "user⏰[2026-01-02 09:22 UTC",
            "system<task-result",
        ]
        headers = [
            "system<system-reminder>",
            "user⏰[2026-01-02 09:22 UTC]",
            "⏰[2026-01-02 09:22 UTC]",
            "⏰[heartbeat 2026-01-02 09:22]",
        ]
        for header in headers:
            samples.extend([
                "`" + header + "`",
                "```text\n" + header + "\n```",
                "~~~text\n" + header + "\n~~~",
            ])
        for text in samples:
            with self.subTest(text=text):
                self.assertIsNone(find_automatic_contamination(text))

    def test_new_structures_choose_earliest_marker_and_keep_manual_fallback(self):
        headers = [
            "system<task-result>",
            "⏰[heartbeat 2026-01-02 09:22]",
        ]
        for header in headers:
            with self.subTest(header=header):
                text = "Keep this answer.\n" + header + "\nuser[2026-01-02 09:22 UTC]"
                automatic = find_automatic_contamination(text)
                self.assertIsNotNone(automatic)
                self.assertEqual(find_manual_trim_contamination(text), automatic)
                assert automatic is not None
                self.assertEqual(clean_prefix(text, automatic), "Keep this answer.")
                earlier_user = "Discuss user here.\n" + text
                manual = find_manual_trim_contamination(earlier_user)
                assert manual is not None
                self.assertEqual(manual.reason, "manual_user_token")

    def test_legacy_tool_markup_cuts_route_token_and_invoke(self):
        samples = [
            (
                "Keep this answer.\n\ncall\n"
                '<invoke name="Bash">\n'
                '<parameter name="command">echo bad</parameter>\n'
                "</invoke>",
                "Keep this answer.",
            ),
            (
                "Keep this answer.\n\n"
                '<invoke name="Read">\n'
                '<parameter name="file_path">/tmp/example</parameter>\n'
                "</invoke>",
                "Keep this answer.",
            ),
            (
                "Keep this answer.\n\ncourse\n"
                "<call name='Bash'>\n"
                "<parameter name='command'>pwd</parameter>\n"
                "</call>",
                "Keep this answer.",
            ),
        ]
        for text, prefix in samples:
            with self.subTest(text=text):
                match = find_automatic_contamination(text)
                self.assertIsNotNone(match)
                assert match is not None
                self.assertEqual(match.reason, "legacy_tool_markup")
                self.assertEqual(clean_prefix(text, match), prefix)

    def test_legacy_tool_markup_waits_for_parameter_signature(self):
        self.assertIsNone(
            find_automatic_contamination(
                'Keep this answer.\n\ncall\n<invoke name="Bash">\n'
            )
        )

    def test_manual_detector_accepts_user_anywhere_and_case_insensitively(self):
        samples = [
            ("clean prefix usery[broken", "clean prefix"),
            ("clean prefix/userv<broken", "clean prefix/"),
            ("clean prefix\nUSERoops", "clean prefix"),
        ]
        for text, prefix in samples:
            with self.subTest(text=text):
                match = find_manual_trim_contamination(text)
                self.assertIsNotNone(match)
                assert match is not None
                self.assertEqual(match.reason, "manual_user_token")
                self.assertEqual(clean_prefix(text, match), prefix)

    def test_manual_detector_keeps_structural_markers_as_fallback(self):
        samples = [
            ("clean prefix\n<TURN_ANCHOR> broken", "leaked_turn_anchor"),
            (
                "clean prefix\n\ncount\n"
                '<invoke name="Bash">\n'
                '<parameter name="command">pwd</parameter>\n'
                "</invoke>",
                "legacy_tool_markup",
            ),
        ]
        for text, reason in samples:
            with self.subTest(text=text):
                match = find_manual_trim_contamination(text)
                self.assertIsNotNone(match)
                assert match is not None
                self.assertEqual(match.reason, reason)
                self.assertEqual(clean_prefix(text, match), "clean prefix")

    def test_malformed_retry_requires_meta_user_row(self):
        row = {
            "type": "user",
            "isMeta": True,
            "message": {"role": "user", "content": MALFORMED_TOOL_RETRY},
        }
        self.assertTrue(malformed_tool_retry_row(row))
        self.assertFalse(malformed_tool_retry_row({**row, "isMeta": False}))
        self.assertFalse(
            malformed_tool_retry_row(
                {
                    **row,
                    "message": {"role": "assistant", "content": MALFORMED_TOOL_RETRY},
                }
            )
        )


if __name__ == "__main__":
    unittest.main()
