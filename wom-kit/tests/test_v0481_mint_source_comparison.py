"""Publication through the CLI on synthetic approved drafts, with a simulated dialog."""

from __future__ import annotations

import json
import unittest

from wom_kit import archive_services, mcp_server
import test_v0430_letter163 as mint_gate


PENDING = "정원 예산 100만 원을 검토 중이다."
DETAIL = "지역 주민들은 정원에 심을 꽃과 나무의 종류를 논의하고 있다."


class MintSourceComparisonTests(unittest.TestCase):
    def setUp(self):
        self.gate = mint_gate.Letter163MintGateTests("setUp")
        self.gate.setUp()
        self.addCleanup(self.gate.doCleanups)
        self.root = self.gate.root

    def draft(self, sentence=PENDING, abstract=None):
        fixture = self.gate.fixture
        source = f"{PENDING} {DETAIL} 모임은 다음 주에도 열린다."
        obj = fixture.manifested_source(source.encode())
        kwargs = fixture.ai_kwargs(
            obj, body=f"{sentence} {DETAIL}", mode="faithful_summary",
            title="정원 예산 검토 기록",
        )
        kwargs["abstract"] = abstract or sentence
        path = self.root / fixture.create_approved(kwargs)["path"]
        archive_services.index_archive(self.root)
        self.args = self.gate.mint_args(path)
        self.args.remove("--allow-warnings")
        return path

    def preview(self):
        code, report = self.gate.run_cli(*self.args, "--dry-run")
        self.assertEqual(code, 0, report.get("blockers"))
        return report

    def approve(self, preview):
        return self.gate.run_cli(
            *self.args, "--approve",
            "--expected-content-review-sha256", preview["content_review_sha256"],
            "--expected-source-fidelity-plan-sha256",
            preview["current_source_fidelity_plan_sha256"],
        )

    def test_unchanged_draft_needs_no_waiver_and_mint_records_comparison(self):
        self.draft()
        preview = self.preview()
        self.assertEqual(preview["warnings"], [])
        self.assertEqual(preview["content_review"]["review_reasons"], {})
        check = preview["quality_check"]["source_comparison"]
        self.assertEqual(check["action"], "retain_draft_review")
        self.assertTrue(check["approved_candidate_unchanged"])
        self.assertTrue(check["current_source_matches_receipt"])
        self.assertFalse(check["semantic_fidelity_machine_verified"])
        self.assertEqual(check["source_to_body"]["state"], "extractive_match")
        self.assertEqual(check["body_to_abstract"]["state"], "extractive_match")
        mcp = mcp_server.tool_mint_zettel_check(
            {"archive_root": str(self.root), "path": self.args[3]}
        )["structuredContent"]
        self.assertEqual(mcp["quality_check"]["source_comparison"], check)
        self.assertEqual(mcp["content_review_sha256"], preview["content_review_sha256"])
        code, result = self.approve(preview)
        self.assertEqual(code, 0, result.get("reason_codes"))
        self.assertEqual(self.gate.native.calls, 1)
        self.assertEqual(result["receipt"]["source_comparison"], check)
        self.assertNotIn("정원", json.dumps(check, ensure_ascii=False))

    def test_changed_status_and_abstract_amount_require_specific_review(self):
        self.draft("정원 예산 100만 원이 확정됐다.", "정원 예산 200만 원이 확정됐다.")
        preview = self.preview()
        review = preview["content_review"]
        self.assertTrue(review["warnings_require_review"])
        self.assertEqual(review["source_review_action"], "review_differences")
        self.assertNotIn("abstract", review["review_reasons"])
        reason = review["review_reasons"]["warnings"]
        self.assertIn("본문에서 1번째 문장의 검토·확정 여부", reason)
        self.assertIn("한 줄 요약에서 1번째 문장의 수치", reason)
        self.assertNotIn("정원", reason)
        for pair, code in (
            ("source_to_body", "status_changed"), ("body_to_abstract", "number_changed")
        ):
            self.assertIn(f"{pair}_difference_requires_review", preview["warnings"])
            self.assertEqual(
                preview["quality_check"]["source_comparison"][pair]["findings"],
                [{"code": code, "sentence": 1}],
            )
        rc, result = self.approve(preview)
        self.assertEqual(rc, 1)
        self.assertIn("mint_warning_override_required", result["reason_codes"])
        self.assertEqual(self.gate.native.calls, 0)

    def test_reworded_draft_keeps_existing_review_until_abstract_only_edit(self):
        path = self.draft("정원의 예산은 아직 논의되고 있다.")
        old = self.preview()
        check = old["quality_check"]["source_comparison"]
        self.assertEqual(check["action"], "retain_draft_review")
        self.assertIn("source_to_body", check["context_review_pairs"])
        self.assertEqual(old["warnings"], [])
        raw = path.read_bytes()
        before = "정원의 예산은 아직 논의되고 있다.".encode()
        self.assertEqual(raw.count(before), 2)
        path.write_bytes(raw.replace(before, "주민들이 정원에 관한 논의를 이어 간다.".encode(), 1))
        archive_services.index_archive(self.root)
        now = self.preview()
        self.assertNotEqual(old["content_review_sha256"], now["content_review_sha256"])
        check = now["quality_check"]["source_comparison"]
        self.assertFalse(check["approved_candidate_unchanged"])
        self.assertEqual(check["action"], "review_changed_candidate")
        self.assertIn("abstract", now["content_review"]["review_reasons"])
        code, result = self.approve(old)
        self.assertEqual(code, 1)
        self.assertIn("mint_content_review_sha256_mismatch", result["reason_codes"])
        self.assertEqual(self.gate.native.calls, 0)
