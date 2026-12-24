"""File-specific alias decisions and in-flight batch safety in an actual current project."""
import json
import os
import unittest
from unittest.mock import patch

import test_migration_current_git_scope as fixtures
from wom_kit import archive_services, legacy_cleanup_bound_delete, migration_git_discovery


class BatchPhysicalScopeTests(fixtures.CurrentGitProjectFixture):
    def test_one_directory_alias_retains_only_the_exposed_copy_and_walks_once(self):
        exposed = self.fixture.source / "shared"
        exposed.mkdir()
        copy = exposed / self.copy.name
        self.copy.rename(copy)
        link = self.project / "alias-to-shared-subfolder"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(exposed), str(link))
        else:
            link.symlink_to(exposed, target_is_directory=True)
        try:
            with patch.object(migration_git_discovery, "_project_markers",
                              wraps=migration_git_discovery._project_markers) as walks:
                code, result = self.fixture.run_command("--dry-run")
            self.assertEqual(code, 0, result)
            self.assertEqual(walks.call_count, 1)
            self.assertEqual(result["git_batch_review"]["eligible_count"], 1, result)
            self.assertEqual(result["migration_folder"]["held_reasons"], {"migration_git_review_alias_contains_copy": 1})
            self.assertEqual(copy.read_bytes(), b"declared original")
        finally:
            if os.name == "nt":
                link.rmdir()
            else:
                link.unlink()

    @unittest.skipUnless(os.name == "nt", "Windows native pending disposition")
    def test_group_stops_when_git_metadata_changes_after_disposition(self):
        archive_services.index_archive(self.fixture.root)
        checked, connection, _ = self.fixture.remote_review(declared_matches=True)
        self.assertEqual(checked["migration_folder"]["verified_count"], 2, checked)
        digest = legacy_cleanup_bound_delete._windows_digest_handle
        marker_entry = self.marker / "changed-during-native-delete"

        def changed(handle, approved, *, expected_link_count):
            result = digest(handle, approved, expected_link_count=expected_link_count)
            if expected_link_count == 0 and not marker_entry.exists():
                marker_entry.write_bytes(b"hold both copies")
            return result

        with patch.object(legacy_cleanup_bound_delete, "_windows_digest_handle", side_effect=changed):
            observed = self.fixture.apply_review(checked, connection)
        self.assertTrue(marker_entry.exists())
        self.assertEqual(observed["deleted_count"], 0, observed)
        self.assertEqual(observed["held_reasons"], {"migration_git_review_evidence_changed": 2})
        from wom_kit import migration_location_preparation as preparation, migration_review_control as control
        parent = checked["selection_sha256"]
        failures = observed["failed_items"]
        self.assertEqual({row["git_check_phase"] for row in failures}, {"before_deletion"})
        self.assertEqual({row["git_change_kind"] for row in failures}, {"git_metadata"})
        self.assertTrue(all("--migration-item-ref" in row["next_safe_action"] for row in failures))
        self.assertNotIn(marker_entry.name, json.dumps(observed))
        report = observed["location_report_sha256"]
        targets = control.read(self.fixture.root, parent, "batch-selection")["inventory"]["matches"]
        general = preparation.read_report(self.fixture.root, parent, report, targets)
        self.assertNotIn(marker_entry.name, json.dumps(general))
        detail = preparation.read_report(self.fixture.root, parent, report, targets, failures[0]["item_ref"])
        # Windows TEMP can use the 8.3 spelling of the user directory.
        reported = detail["selected_git_event_path"]
        self.assertEqual(reported, str(marker_entry.resolve(strict=True)))
        self.assertTrue(os.path.samefile(reported, marker_entry))
        self.assertEqual(detail["deleted_count"], 0)
        self.assertEqual(self.copy.read_bytes(), b"declared original")
        self.assertEqual((self.fixture.source/"owned.txt").read_bytes(), b"owned original")
