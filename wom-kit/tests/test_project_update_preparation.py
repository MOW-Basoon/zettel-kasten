"""Interrupted preparation from an older release, before a sealed plan exists."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_cli as fixtures
from wom_kit import archive_services as svc, project_runtime as runtime
from wom_kit import project_update_preparation as prep, project_update_transaction as tx


class PreparationRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.cli = fixtures.ArchiveCliTests()
        self.addCleanup(self.cli.doCleanups)
        self.cli.setUp()
        self.root = Path(temporary.name) / "project"
        self.meta = self.root / ".zettel-kasten"
        self.lock = self.root / tx.PROJECT_UPDATE_LOCK_LOGICAL
        self.archive_id = "archive:personal:project-update-fixture"

    def reserve(self, identity=None, tag="v0.4.82", raw=b"immutable supply"):
        self.root.mkdir(exist_ok=True)
        self.reserved = tx.ReservedProjectUpdateTransaction.reserve(
            self.root, project_identity_sha256=identity or tx.sha256_bytes(b"test"),
            requested_target_tag=tag, created_at="2026-01-01T00:00:00Z",
        )
        self.reserved.acquire_lock()
        self.candidate = self.reserved.runtime_candidate_path
        self.artifact = self.candidate / "runtime-artifacts" / "project-runtime-supply-lock.json"
        self.artifact.parent.mkdir(parents=True)
        self.artifact.write_bytes(raw)
        self.saved = prep._preserved(self.root, self.reserved)

    def resume(self, *flags):
        code, stdout, _ = self.cli.run_cli_split([
            "project-version-update", str(self.root), "--resume",
            "--affirm-external-writers-quiescent", "--format", "json", *flags,
        ])
        return code, json.loads(stdout)

    def test_public_resume_then_fresh_preview(self):
        fixture = self.cli.create_project_version_update_fixture(self.root.parent, project_runtime_policy=True, include_current_supply=True)
        mirror = fixture["mirror"]
        self.cli.git_fixture_command(mirror, "-c", "protocol.file.allow=always", "fetch", "--tags", "origin")
        launcher = self.root / runtime.PROJECT_RUNTIME_LAUNCHER_RELATIVE
        launcher.parent.mkdir(parents=True)
        launcher.write_bytes(runtime.launcher_bytes(fixture["old_version"]))
        runner = self.cli.trusted_project_update_git_runner()
        config = svc.wom_kit_project_update_git_config_trust_digest(mirror, runner=runner)
        identity = prep.project_identity(self.archive_id, "inspection_root", config, fixture["old_commit"])
        raw = (fixture["upstream"] / "wom-kit" / f"project-runtime-supply-lock-{fixture['target_tag']}.json")
        self.reserve(identity, fixture["target_tag"], raw.read_bytes())
        options = ["project-version-update", str(self.root), "--target", fixture["target_tag"],
                   "--dry-run", "--format", "json"]
        code, stdout, _ = self.cli.run_cli_split(options)
        before = json.loads(stdout)
        self.assertEqual(code, 1)
        self.assertEqual(before.get("cause_code"), "preparation_before_intent", str(before)[:1200])
        self.assertIs(before["observed_version_update_lock_present"], True)
        self.assertIs(before["residue_inventory"]["version_update_lock_present"], True)
        self.assertEqual(before["existing_transaction"]["journal_state"], "preparation_before_intent")
        pin = self.meta / "installed-version.txt"
        original = pin.read_bytes()
        pin.write_text(fixture["target_tag"], encoding="utf8")
        with patch.object(prep, "WINDOWS_RECOVERY_SUPPORTED", False):
            code, blocked = self.resume()
        self.assertEqual(code, 1)
        self.assertEqual(blocked.get("cause_code"), "windows_recovery_required")
        self.assertTrue(self.lock.exists())
        self.assertTrue(self.artifact.exists())
        if os.name != "nt":
            return
        code, held = self.resume()
        self.assertEqual(code, 1)
        self.assertEqual(held.get("cause_code"), "installed_version_unverified", str(held)[:1200])
        self.assertTrue(self.lock.exists())
        self.assertTrue(self.artifact.exists())
        pin.write_bytes(original)
        with patch.object(runtime, "inspect_runtime", return_value={"receipt_candidate_valid": True}):
            code, result = self.resume()
        self.assertEqual(code, 0, str(result)[:1400])
        self.assertEqual(result["status"], "preapproval_scaffold_cancelled")
        self.assertFalse(result["update_completed"])
        self.assertTrue(result["fresh_approval_required"])
        self.assertTrue(result["preapproval_recovery"]["preparation_preserved"])
        self.assertTrue(result["preapproval_recovery"]["lock_binding_verified_during_recovery"])
        self.assertFalse(result["preapproval_recovery"]["domain_writer_entered"])
        self.assertFalse(self.lock.exists())
        self.assertEqual(original, pin.read_bytes())
        self.assertEqual(launcher.read_bytes(), runtime.launcher_bytes(fixture["old_version"]))
        self.assertEqual((self.saved / prep._LOCK).read_bytes(), raw.read_bytes())
        wheel = self.cli.project_runtime_candidate_artifact_fixture(self.root.parent, fixture)["bootstrap"]
        with patch.object(runtime, "bootstrap_wheel_for_target", return_value=(wheel, {"verified": True})):
            code, stdout, _ = self.cli.run_cli_split(options)
        self.assertEqual(code, 0, json.loads(stdout).get("blockers", stdout[:200]))

    def test_crash_after_preservation_rechecks_saved_copy(self):
        self.reserve()
        move = tx._atomic_move_entry_no_replace

        def interrupted(source, destination):
            move(source, destination)
            raise OSError("private detail")

        with patch.object(prep, "_verify_project", return_value=b"immutable supply"):
            with patch.object(tx, "_atomic_move_entry_no_replace", side_effect=interrupted):
                with self.assertRaises(OSError):
                    prep.cancel(self.root, self.root, self.archive_id, self.reserved)
            self.assertTrue(self.lock.exists())
            self.assertEqual(prep.inspect_layout(self.root), "preserved_supply")
            self.assertEqual(tx.inspect_prelock_orphans(self.root)[0].classification,
                             "reserved_locked_runtime_preparation")
            saved = self.saved / prep._LOCK
            saved.write_bytes(b"changed")
            with self.assertRaisesRegex(prep.PreparationUnverified, "supply_mismatch"):
                prep.cancel(self.root, self.root, self.archive_id, self.reserved)
            self.assertTrue(self.lock.exists())
            saved.write_bytes(b"immutable supply")
            result = prep.cancel(self.root, self.root, self.archive_id, self.reserved)
            self.assertEqual(result["state"], "aborted_before_intent_seal")
            self.assertFalse(self.lock.exists())

    def test_unknown_files_collision_and_extra_links_are_preserved(self):
        self.reserve()
        lock = self.lock.read_bytes()
        self.assertEqual(prep.inspect_layout(self.root), "supply_only")
        for path in (self.candidate / "unknown", self.reserved.transaction_root / "intent.json", self.saved):
            path.write_bytes(b"private data")
            self.assertIsNone(prep.inspect_layout(self.root))
            held = svc._project_update_fresh_update_cleanup_preflight_read_only(self.root)
            self.assertTrue(held["observed_version_update_lock_present"])
            self.assertTrue(held["residue_inventory"]["version_update_lock_present"])
            self.assertIn(held["hold_reason"], {
                "preparation_unexpected_entries_or_destination_conflict",
                "transaction_intent_or_history_unverified",
            })
            self.assertEqual(path.read_bytes(), b"private data")
            self.assertEqual(self.lock.read_bytes(), lock)
            path.unlink()
        os.link(self.artifact, self.root / "alias")
        self.assertIsNone(prep.inspect_layout(self.root))
        self.assertEqual(self.lock.read_bytes(), lock)
        self.assertEqual(self.artifact.read_bytes(), b"immutable supply")

    def test_marker_changed_during_verification_stays_locked(self):
        self.reserve()

        def mutate(*args):
            (self.reserved.transaction_root / "marker.json").write_bytes(b"changed")
            return b"immutable supply"

        with patch.object(prep, "_verify_project", side_effect=mutate):
            with self.assertRaisesRegex(prep.PreparationUnverified, "marker_changed"):
                prep.cancel(self.root, self.root, self.archive_id, self.reserved)
        self.assertTrue(self.lock.exists())
        self.assertTrue(self.artifact.exists())
        self.assertFalse(self.saved.exists())

    def test_stream_or_supply_mismatch_never_moves_anything(self):
        from wom_kit import cleanup_stream_guard
        self.reserve()
        with patch.object(prep, "_verify_project", return_value=b"other"):
            with self.assertRaisesRegex(prep.PreparationUnverified, "supply_mismatch"):
                prep.cancel(self.root, self.root, self.archive_id, self.reserved)
        with patch.object(prep, "_verify_project", return_value=b"immutable supply"), \
             patch.object(cleanup_stream_guard, "stream_hold_reason", return_value="extra_stream"):
            with self.assertRaisesRegex(prep.PreparationUnverified, "streams_unverified"):
                prep.cancel(self.root, self.root, self.archive_id, self.reserved)
        self.assertTrue(self.lock.exists())
        self.assertTrue(self.artifact.exists())
        self.assertFalse(self.saved.exists())
