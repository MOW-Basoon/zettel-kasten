"""Operation-specific permissions through public CLI/MCP entry points, synthetic data only."""

import json
import os
from datetime import timedelta
import unittest
from unittest.mock import patch

from wom_kit import mcp_server
from wom_kit import work_session_permission as permission
from wom_kit import work_session_permission_summary as scope
from . import test_v0424_session_permission_modes as fixture


class SessionScopeTests(unittest.TestCase):
    _base = fixture.SessionPermissionModeTests
    setUp = _base.setUp
    call = _base.call
    session_call = _base.session_call
    establish = _base.establish
    routing = _base.routing
    set_mode = _base.set_mode
    env = _base.env
    presenter_env = _base.presenter_env
    inspect = _base.inspect
    manifested_source = _base.manifested_source
    draft_flags = _base.draft_flags
    draft_call = _base.draft_call
    approve_flags = _base.approve_flags
    index = _base.index

    def check(self, *flags, ok=True):
        with patch("wom_kit.work_session_caller_status.runtime_status", return_value={}):
            result = self.call("work-session", "--action", "inspect", "--caller-status", *flags, ok=ok)
        return result["caller_status"]["permission_summary"] if ok else result

    def test_preview_applied_and_caller_scopes_do_not_conflate_a_subset_with_all(self):
        task = self.establish("subset")
        excluded = {"mint_zet", "project_version_update", "operator_feedback_body_write"}
        names = ["objet_capture", "create_draft"]
        names += sorted({op.value for op in permission.GRANTABLE_OPERATIONS} - excluded - set(names))[:11]
        request = {"permission_mode": "limited", "operations": [*names, names[0]],
                   "reviewer_claim": fixture.REVIEWER}
        dialogs = self.native.calls
        preview = self.session_call("--action", "set-permission-mode", "--dry-run", "--request-stdin",
                                    *task["refs"], "--work-session-ref", task["session"],
                                    "--expect-permission-mode", "limited", request=request)
        self.assertFalse(preview["session_state_read"])
        self.assertEqual(preview["permission_summary"]["stage"], "preview")
        self.assertEqual(self.inspect(task)["permission_mode"], "manual")
        self.assertEqual(dialogs, self.native.calls)
        applied = self.set_mode(task, "limited", request["operations"])["result"]
        self.assertIsNone(applied["expires_at"])
        self.assertEqual(applied["permission_summary"]["stage"], "applied")
        self.assertEqual(dialogs + 1, self.native.calls)
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        with patch.dict(os.environ, self.env(task)):
            caller = self.check("--check-operation", "objet_capture", "--check-operation", "create_draft")
            self.assertEqual(caller["stage"], "caller")
            for name in names[:2]:
                self.assertTrue(caller["operation_checks"][name]["covered"])
            for result in (preview["permission_summary"], applied["permission_summary"], caller):
                self.assertIn("일부 허용 13개 · 발행과 업데이트는 별도 확인", result["message_ko"])
                self.assertEqual(result["permitted_operation_count"], 13)
                self.assertFalse(result["execution_permission_is_content_review"])
                self.assertNotIn(task["session"], json.dumps(result))
                for name in excluded:
                    self.assertEqual(result["operation_checks"][name], {
                        "covered": False, "reason_code": "work_session_operation_not_granted"})
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
        self.assertEqual(dialogs + 1, self.native.calls)

    def test_guard_rejects_mismatch_before_prompt_and_never_upgrades_a_subset(self):
        task = self.establish("intent")
        self.set_mode(task, "limited", ["create_draft"])
        dialogs = self.native.calls
        request = {"permission_mode": "limited", "operations": ["objet_capture"],
                   "reviewer_claim": fixture.REVIEWER}
        flags = ("--action", "set-permission-mode", "--request-stdin", *task["refs"],
                 "--work-session-ref", task["session"], "--expect-permission-mode", "allow_all")
        for action in ("--dry-run", "--approve"):
            result = self.call("work-session", action, *flags, request=request, ok=False)
            self.assertEqual(result["reason_code"], "work_session_permission_mode_mismatch")
            self.assertNotIn(fixture.REVIEWER, json.dumps(result))
        args = dict(archive_root=str(self.root), action="set-permission-mode", approve=True,
                    client_app_ref=task["app"], task_route_ref=task["route"], work_session_ref=task["session"],
                    request=request, expect_permission_mode="allow_all")
        refused = mcp_server.tool_archive_work_session_manage(args)
        self.assertTrue(refused["isError"])
        self.assertEqual(refused["structuredContent"]["reason_code"], "work_session_permission_mode_mismatch")
        self.assertEqual(self.inspect(task)["permitted_operations"], ["create_draft"])
        self.assertEqual(self.native.calls, dialogs)
        args["request"] = dict(request, permission_mode="allow_all", operations=[])
        applied = mcp_server.tool_archive_work_session_manage(args)
        self.assertIn("이 대화에서 모두 허용", applied["content"][0]["text"])
        self.assertEqual(self.native.calls, dialogs + 1)
        with patch.dict(os.environ, self.env(task)):
            caller = self.check("--check-operation", "mint_zet_batch")
            self.assertTrue(all(row["covered"] for row in caller["operation_checks"].values()))
            self.assertEqual(caller["permitted_operation_count"], len(permission.GRANTABLE_OPERATIONS))
            self.assertEqual(caller["dialog_only_actions"], ["set-permission-mode"])
            self.assertFalse(caller["observation_is_future_write_authority"])
        self.assertEqual(self.native.calls, dialogs + 1)

    def test_wrong_route_expiry_missing_and_revocation_do_not_claim_full_access(self):
        task = self.establish("expiry")
        self.call("work-session", "--action", "set-permission-mode", "--approve", "--request-stdin",
                  *task["refs"], "--work-session-ref", task["session"], "--expect-permission-mode", "allow_all",
                  request={"permission_mode": "allow_all", "operations": [], "grant_hours": 1,
                           "reviewer_claim": fixture.REVIEWER})
        with patch.dict(os.environ, self.env(task)):
            expired_time = permission._clock() + timedelta(hours=2)
            with patch.object(permission, "_clock", return_value=expired_time):
                expired = self.check()
            self.assertEqual(expired["reason_code"], "work_session_grant_expired")
            other = self.check("--ref", self.establish("other")["session"])
            self.assertEqual(other["reason_code"], "work_session_caller_session_mismatch")
            with patch.dict(os.environ, WOM_TASK_ROUTE_REF="task_route_" + "0" * 32):
                wrong = self.check()
            self.set_mode(task, "manual")
            manual = self.check()
            self.assertEqual(manual["mode"], "manual")
        with patch.dict(os.environ, dict.fromkeys(permission.CONTEXT_ENV, "")):
            missing = scope.preview_scope(self.root, scope.Operation.mint_zet)
        for diagnostic in (expired, other, wrong, manual, missing):
            self.assertNotIn("모두 허용", diagnostic["message_ko"])
            self.assertFalse(any(row["covered"] for row in diagnostic["operation_checks"].values()))

    def test_query_flags_are_bounded_and_cannot_reach_writes(self):
        dialogs = self.native.calls
        bad = "SYNTHETIC_PRIVATE_UNKNOWN"
        for flags in [("--check-operation", bad), ("--check-operation", "create_draft") * 128]:
            result = self.check(*flags, ok=False)
            self.assertEqual(result["reason_code"], "work_session_query_invalid")
            self.assertNotIn(bad, json.dumps(result))
        for flags in [("--action", "inspect", "--expect-permission-mode", "allow_all"),
                      ("--action", "list", "--check-operation", "mint_zet"),
                      ("--action", "set-permission-mode", "--approve", "--check-operation", "mint_zet")]:
            self.call("work-session", *flags, ok=False)
        self.assertEqual(self.native.calls, dialogs)

    def test_partial_grant_refusal_matches_real_writer_and_warning_rules(self):
        task = self.establish("outside")
        self.set_mode(task, "limited", ["mint_zet"])
        flags = self.draft_flags(self.manifested_source(b"out of scope document"), "Outside grant")
        self.index()
        preview = self.draft_call(*flags, "--dry-run")
        dialogs = self.native.calls
        with patch.dict(os.environ, self.env(task)):
            dry = scope.preview_scope(self.root, scope.Operation.mint_zet,
                                      warnings=["legacy_identifier_in_new_record"])
            self.assertEqual(dry["operation_checks"]["mint_zet"]["reason_code"],
                             "work_session_grant_warning_review_required")
            check = self.check("--check-operation", "create_draft")["operation_checks"]["create_draft"]
            result = self.draft_call(*flags, *self.approve_flags(preview))
        self.assertFalse(check["covered"])
        self.assertEqual(self.native.calls, dialogs + 1)
        self.assertEqual(result["session_permission_refused"]["reason_code"], check["reason_code"])
        self.assertTrue(result["exact_human_approval"]["live_dialog_shown"])


class UpdateScopeTests(unittest.TestCase):
    def test_no_archive_access_for_cleanup_or_unbound_caller(self):
        with patch("wom_kit.archive_services.wom_kit_project_version_update_approval_archive_root") as select:
            with patch.object(permission, "_current_context", return_value={"work_session_ref": "synthetic"}):
                for result in ({"status": "terminal_cleanup_required"},
                               {"mode": "dry_run", "client_archive_accessed": False},
                               {"mode": "dry_run", "archive_identity_metadata_read": False}):
                    self.assertIsNone(scope.project_update_preview_scope("unused", result))
            with patch.dict(os.environ, dict.fromkeys(permission.CONTEXT_ENV, "")):
                result = scope.project_update_preview_scope("unused", {"mode": "dry_run"})
                self.assertEqual(result["reason_code"], "work_session_caller_context_missing")
            select.assert_not_called()
