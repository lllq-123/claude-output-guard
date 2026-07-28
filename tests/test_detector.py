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
