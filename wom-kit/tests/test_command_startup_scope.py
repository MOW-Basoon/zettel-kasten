"""Reporting can reuse the full parser only in its own CLI command."""
from contextlib import redirect_stdout
import io
import json
import unittest
from unittest.mock import patch

from wom_kit import archive_cli as cli


class ParserScopeTests(unittest.TestCase):
    def test_capabilities_uses_one_complete_parser_and_resets_every_time(self):
        expected = cli.capabilities_result()
        with patch.object(cli, "build_parser", wraps=cli.build_parser) as build:
            for count in (1, 2):
                with redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(cli.main(["capabilities", "--machine"]), 0)
                result = json.loads(out.getvalue())
                self.assertEqual(build.call_count, count)
                self.assertEqual(result["data"]["commands"], expected["data"]["commands"])
                self.assertEqual(result["data"]["approval_status_inventory"],
                                 expected["data"]["approval_status_inventory"])
                self.assertEqual(result["data"]["capability_availability"],
                                 expected["data"]["capability_availability"])
                self.assertIsNone(cli._invocation_parser.get())

    def test_reporting_failure_leaves_no_parser_and_does_not_affect_later_commands(self):
        with patch.object(cli, "print_json", side_effect=RuntimeError("synthetic output failure")):
            with self.assertRaisesRegex(RuntimeError, "synthetic output failure"):
                cli.main(["capabilities", "--machine"])
        self.assertIsNone(cli._invocation_parser.get())
        standalone = cli._report_parser()
        self.assertIsNot(cli._report_parser(), standalone)
