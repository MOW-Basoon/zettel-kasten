"""Synthetic plain-text evidence only. No archive state or external services."""

from __future__ import annotations

import unittest

from wom_kit.source_summary_review import compare_summary


class SourceSummaryReviewTests(unittest.TestCase):
    def test_complete_extraction_is_distinct_from_unsupported_paraphrase(self) -> None:
        source = "예산은 검토 중이다. The next meeting is on Dec. 24, 2026. 예산은 미확정이다."
        self.assertEqual(
            compare_summary(source, "예산은 검토 중이다.\n예산은 미확정이다."),
            {"state": "extractive_match", "findings": []},
        )
        for summary in (
            "미확정이다.",
            "예산은 아직 확정되지 않았다.",
            "예산은 검토 중이다",
            "예산은 미확정이다. 예산은 검토 중이다.",
            "예산은 검토 중이다. 예산은 검토 중이다.",
            "24, 2026.",
        ):
            with self.subTest(summary=summary):
                self.assertEqual(compare_summary(source, summary)["state"], "requires_context")
        self.assertEqual(
            compare_summary("The cost is $32. See Dr. Smith.", "See Dr. Smith.")["state"],
            "extractive_match",
        )
        for source, summary in (
            ("The budget is not\napproved.", "approved."),
            ("See Dr. Smith.", "Smith."),
            ("The CEO is J. Brown.", "Brown."),
            ("계획일은 2026. 12. 24. 다음 달 재검토.", "24."),
        ):
            with self.subTest(summary=summary):
                self.assertNotEqual(compare_summary(source, summary)["state"], "extractive_match")

    def test_changed_status_and_number_are_local_and_content_free(self) -> None:
        original = "검토 자료다. 비공개예산 100만 원을 검토 중이다."
        self.assertEqual(
            compare_summary(original, "검토 자료다. 비공개예산이 200만 원으로 확정됐다."),
            {
                "state": "needs_review",
                "findings": [
                    {"code": "number_changed", "sentence": 2},
                    {"code": "status_changed", "sentence": 2},
                ],
            },
        )

    def test_material_changes_in_matching_claims(self) -> None:
        for code, source, summary in (
            ("status_changed", "예산 100만원 검토 중", "예산 100만원 확정"),
            ("status_changed", "예산 100만원 검토 중이다.", "## 예산\n\n예산 100만원 확정됐다."),
            ("status_changed", "The budget is under review.", "The budget was approved."),
            ("number_changed", "The bid was $1,000.50.", "The bid was $1,000.51."),
            ("number_changed", "예산은 100만 원이다.", "예산은 100억 원이다."),
            ("number_changed", "The count is 4. The fee is 10.", "The fee is 4."),
            ("date_changed", "출시일은 2026년 12월 24일이다.", "출시일은 2026-12-25이다."),
            ("date_changed", "Due Dec. 24, 2026.", "Due January 12, 2027."),
            ("negation_changed", "결과를 공개하지 않았다.", "결과를 공개했다."),
            ("negation_changed", "예산이 확정되지 않았다.", "예산이 확정됐다."),
            ("negation_changed", "The permit isn't approved.", "The permit is approved."),
            ("negation_changed", "They signed.", "They have not signed."),
            ("person_changed", "담당자는 김가람이다.", "담당자는 박하늘이다."),
            ("person_changed", "점검은 김가람이 담당한다.", "점검은 박별이 담당한다."),
            ("person_changed", "The owner is Alice.", "The owner is Jordan."),
            ("person_changed", "Alice will lead the meeting.", "Dana will lead the meeting."),
        ):
            with self.subTest(code=code, source=source):
                self.assertEqual(
                    compare_summary(source, summary),
                    {"state": "needs_review", "findings": [{"code": code, "sentence": 1}]},
                )

    def test_ambiguous_and_equivalent_detail_formats_need_context(self) -> None:
        for source, summary in (
            ("A budget of $100.", "The total is $200."),
            ("예산 100만 원 검토 중.", "예산 1,000,000원 예정."),
            ("The price is $12.50.", "The price is $12.5."),
            ("Due December 24, 2026.", "Due 2026-12-24."),
            ("The bid is pending.", "The bid was not approved."),
            ("예산은 확정되지 않았다.", "예산을 검토 중이다."),
            ("Pay 1. Pay 2.", "Pay 3."),
            ("Pay 1 or 2.", "Pay 3."),
            ("The status is pending or approved.", "The status is approved."),
            ("Kim met Sue.", "Sue met Kim."),
        ):
            with self.subTest(source=source):
                self.assertEqual(
                    compare_summary(source, summary),
                    {"state": "requires_context", "findings": []},
                )

    def test_missing_binary_like_or_excessive_input_never_matches(self) -> None:
        for source, summary in (
            ("", ""), (" ", "x."), ("x.", "\n"), ("a\0b.", "a\0b."),
            ("x." * 300_000, "x."), ("x.", "x." * 40_000),
            ("x." * 4097 + " 1.", "x." * 4097 + " 2."),
            ("Data. " * 8193, "Data."), ("Data. " * 300, "Data. " * 257),
        ):
            self.assertEqual(
                compare_summary(source, summary),
                {"state": "requires_context", "findings": []},
            )
