"""Content-free progress of the project update writer and its recovery tail."""

from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from wom_kit import archive_services as services, operation_control


class ProjectUpdateProgressTests(unittest.TestCase):
    """Drive the production writer with in-memory components and checkpoints."""

    def setUp(self):
        self.events = []
        self.roles = services.project_update_transaction.COMPONENT_ROLES
        components = tuple(
            SimpleNamespace(role=role, component_ref=f"private-{role}") for role in self.roles
        )
        self.checkpoints = []
        tx = self.tx = Mock()
        tx.intent.components = components
        tx.inspect.return_value = SimpleNamespace(
            journal=SimpleNamespace(state="exact", verified_prefix=self.checkpoints),
            terminal=True,
        )
        tx.append.side_effect = self.append
        tx.finalize_succeeded_claim.side_effect = lambda **kw: self.append("claim_succeeded")
        tx.exact_cleanup.return_value = True
        tx.classify_live_components.return_value.overall = "complete_exact"
        self.state = SimpleNamespace(
            transaction=tx, progress_callback=lambda *event: self.events.append(event),
            project_root=Path("synthetic"), inspection_root=None, expected_approval_root=None,
            expected_archive_id=None, approved_plan_sha256=None, approved_target_binding_sha256=None,
            reviewer=None, prepared_preview={}, runtime_cleanup_capsule=None,
            runtime_cleanup_terminal_evidence=None, existing_cleanup_authority_sha256=None,
            static_receipt_bytes=b"fixture", expected_lock_bytes=b"fixture", terminal_domain_result={},
        )
        self.claim = Mock()
        self.claim.succeeded_evidence_digests.return_value = {
            "claim_receipt_sha256": "fixture", "claim_mac_sha256": "fixture",
        }
        boundary = patch.multiple(
            services,
            _project_update_terminal_execution_lease_is_held=Mock(return_value=True),
            _wom_kit_project_version_update_approval_authority_matches=Mock(return_value=True),
            _project_update_assert_approved_snapshot_unchanged=Mock(),
            _project_update_claim_authority=Mock(return_value=("reference", "mac")),
            _require_exact_human_operation_approval=Mock(),
            project_version_update_approval_binding=Mock(),
            _project_update_live_component_sha256=Mock(),
            _project_update_perform_component=Mock(),
            _project_update_retire_runtime_cleanup_after_durable_ack=Mock(),
            _project_update_build_domain_result=Mock(return_value={"ok": True}),
            _project_update_privacy_safe_domain_result=Mock(return_value={}),
            _project_update_publish_preunlock_terminal_handoff=Mock(return_value=({}, "pending")),
            _project_update_publish_ready_terminal_handoff=Mock(return_value="ready"),
            _project_update_finalize_legacy_recovery_success=Mock(),
        )
        boundary.start()
        self.addCleanup(boundary.stop)

    def append(self, phase, stage="verified", component_ref=None, **kwargs):
        self.checkpoints.append(SimpleNamespace(
            phase=phase, stage=stage, component_ref=component_ref, checkpoint_sha256="checkpoint",
        ))

    def finalize(self):
        with patch.object(services.os.path, "lexists", side_effect=[True, False]):
            services._project_update_succeeded_claim_finalizer(self.state, self.claim)

    def test_approved_update_names_each_component_and_finalization_in_order(self):
        result = services._project_update_durable_writer(self.state, self.claim)
        self.assertEqual(result, {"ok": True})
        self.finalize()
        stages = [
            "checkout-release", "install-runtime", "write-launcher", "write-pins",
            "write-receipt", "activate-version", "verify-update", "finalize-update",
            "release-update-lock", "verify-update-completion", "cleanup-update",
        ]
        start = self.events.index(("durable-write", "start", None, None)) + 1
        self.assertEqual(self.events[start:], [
            (name, event, None, None) for name in stages for event in ("start", "done")
        ])
        journal = SimpleNamespace(command="project-version-update")
        for name in stages:
            self.assertEqual(operation_control.OperationRunJournal._safe_stage(journal, name), name)

    def test_resume_skips_verified_components_and_does_not_claim_a_failed_write(self):
        self.append("approval_bound")
        for component in self.tx.intent.components[:2]:
            self.append(component.role, component_ref=component.component_ref)
        services._project_update_perform_component.side_effect = OSError("private path")
        with self.assertRaises(OSError):
            services._project_update_durable_writer(self.state, self.claim)
        self.assertEqual(self.events[-1], ("write-launcher", "start", None, None))
        self.assertTrue({"checkout-release", "install-runtime"}.isdisjoint(e[0] for e in self.events))
        self.assertNotIn("private", str(self.events))
        self.tx.release_lock_exact.assert_not_called()

    def test_deferred_cleanup_keeps_the_stage_open(self):
        self.append("domain_committed")
        self.tx.exact_cleanup.return_value = False
        self.finalize()
        self.assertEqual(self.events[-1], ("cleanup-update", "start", None, None))
        self.assertFalse(self.state.transaction_cleanup_completed)

    def test_progress_failure_does_not_interrupt_write_or_finalization(self):
        self.state.progress_callback = Mock(side_effect=OSError("output unavailable"))
        self.assertEqual(services._project_update_durable_writer(self.state, self.claim), {"ok": True})
        self.finalize()
        self.assertTrue(self.state.transaction_cleanup_completed)
        self.tx.release_lock_exact.assert_called_once()
