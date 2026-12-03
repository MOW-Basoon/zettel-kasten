"""Mixed physical migration copies below an updated project's empty top-level marker."""
import json
import os
import unittest
from unittest.mock import patch

import test_migration_current_git_scope as fixtures
import test_migration_linked_git_scope as links
from wom_kit import archive_services, migration_git_discovery, migration_review_control
from wom_kit.remote_preservation_proof import PreservationVerifier


class MigrationBulkReviewTests(fixtures.CurrentGitProjectFixture):
    version = "0.4.73"
    mirror_pin = False

    def setUp(self):
        super().setUp()
        f = self.fixture
        f.git(f.root, "init", "-q")
        f.git(f.root, "add", "--", "archive.yml", ".gitignore")
        f.git(f.root, "commit", "-qm", "Test archive HEAD")
        self.extra = f.source / "second-copy.bin"
        self.extra.write_bytes(self.copy.read_bytes())
        target = self.project.parent / "package-cache"
        target.mkdir()
        (target / "package.json").write_text("{}", encoding="utf-8")
        links.LinkedGitScopeTests.directory_link(self.project / "packages", target)

    def test_full_preview_reuses_discovery_and_counts_physical_copies(self):
        f = self.fixture
        flags, store = f.verification_transport()
        with patch.object(migration_git_discovery, "discover", wraps=migration_git_discovery.discover) as scan:
            code, preview = f.run_command("--dry-run", *flags, "--related-git-worktree", str(f.root))
        self.assertEqual(code, 0, preview)
        review = preview["git_batch_review"]
        self.assertEqual((review["candidate_count"], review["eligible_count"], review["held_count"]), (3, 3, 0))
        self.assertEqual(scan.call_count, 1)
        self.assertFalse(store.reads)
        self.assertFalse(preview.get("selection_sha256"))
        self.assertEqual(preview["managed_folder"]["selected_bytes"], 0)
        self.assertEqual(self.extra.read_bytes(), self.copy.read_bytes())

    def test_worktree_covering_import_directory_keeps_only_tracked_path(self):
        f = self.fixture
        f.source = f.source.rename(f.root / "imported")
        f.git(f.root, "add", "--", "imported/owned.txt")
        f.git(f.root, "commit", "-qm", "Track only the historical source")
        flags, _ = f.verification_transport()
        code, preview = f.run_command("--dry-run", *flags)
        self.assertEqual(code, 0, preview)
        review = preview["git_batch_review"]
        self.assertEqual((review["eligible_count"], review["held_count"]), (2, 1), review)
        self.assertEqual(preview["migration_folder"]["held_reasons"], {"migration_git_review_tracked": 1})

    @unittest.skipUnless(os.name == "nt", "uses Windows authenticated storage")
    def test_large_batch_selection_round_trips_through_authenticated_storage(self):
        from wom_kit.activity_cleanup import digest
        from test_v0421_lifecycle_batches_exact_approval import _KeyProvider

        document = {"inventory": {"batch_git_evidence": {"project": str(self.project)}},
                    "paths": [f"migration/physical-copy-{index:06d}.bin" for index in range(40000)]}
        selection = digest(document)
        state = self.project.parent / "protected-state"
        state.mkdir()
        key = _KeyProvider()
        with patch.object(migration_review_control, "_local_state_root", return_value=state):
            migration_review_control.save(self.fixture.root, selection, "batch-selection", document, key_provider=key)
            saved = migration_review_control.read(self.fixture.root, selection, "batch-selection", key_provider=key)
        self.assertEqual(saved, document)

    @unittest.skipUnless(os.name == "nt", "uses Windows authenticated storage")
    def test_link_count_changed_during_remote_read_excludes_only_that_physical_copy(self):
        f = self.fixture
        archive_services.index_archive(f.root)
        verify = PreservationVerifier.verify
        other_name = self.project.parent / "outside-review-copy"

        def add_link(verifier, **kwargs):
            result = verify(verifier, **kwargs)
            if not other_name.exists():
                os.link(self.extra, other_name)
            return result

        with patch.object(PreservationVerifier, "verify", add_link):
            checked, _, _ = f.remote_review(declared_matches=True)
        folder = checked["migration_folder"]
        self.assertEqual((folder["verified_count"], folder["held_count"]), (2, 1))
        self.assertEqual(folder["held_reasons"], {"migration_copy_has_multiple_file_links": 1})
        self.assertEqual(checked["git_batch_review"]["eligible_count"], 2)
        self.assertTrue(other_name.samefile(self.extra))

    @unittest.skipUnless(os.name == "nt", "uses Windows authenticated storage and handle-bound cleanup")
    def test_selected_subset_adopts_only_verified_objects_and_retries_each_physical_copy(self):
        f = self.fixture
        # The two equal physical copies match R2. The third object's supplied
        # mapping is ambiguous and must not enter adoption or local cleanup.
        rows = [json.loads(line) for line in f.mapping.read_text().splitlines()]
        f._write(f.mapping, [*rows, {**rows[1], "remote_key": "other/owned"}])
        archive_services.index_archive(f.root)
        checked, connection, store = f.remote_review(declared_matches=True)
        folder = checked["migration_folder"]
        self.assertEqual((folder["verified_count"], folder["held_count"]), (2, 1))
        self.assertEqual(folder["held_reasons"], {"historical_key_conflict": 1})
        self.assertEqual(store.reads, [("originals/declared", False)])
        digest = checked["selection_sha256"]
        self.assertTrue(migration_review_control.read(f.root, digest, "batch-selection"))
        done = f.apply_review(checked, connection)
        self.assertEqual((done.get("deleted_count"), done.get("local_bytes_freed")),
                         (2, 2 * len(b"declared original")), done)
        self.assertFalse(self.copy.exists())
        self.assertFalse(self.extra.exists())
        self.assertEqual((f.source / "owned.txt").read_bytes(), b"owned original")
        self.copy.write_bytes(b"replacement")
        retry = f.apply_review(checked, connection)
        self.assertEqual(retry.get("deleted_count"), 0, retry)
        self.assertEqual(self.copy.read_bytes(), b"replacement")
        self.assertEqual(retry.get("already_absent_after_intent"), 1, retry)

    @unittest.skipUnless(os.name == "nt", "uses Windows authenticated storage")
    def test_replaced_files_do_not_authorize_registering_new_locations(self):
        f = self.fixture
        archive_services.index_archive(f.root)
        checked, connection, _ = f.remote_review(declared_matches=True)
        manifest = f.root / "objects/manifests/files.jsonl"
        original = manifest.read_bytes()
        self.copy.rename(self.project.parent / "original-name")
        self.copy.write_bytes(b"declared original")
        # A synchronizer may preserve a file's old mtime after editing its contents.
        before = self.extra.stat()
        self.extra.write_bytes(b"X" * before.st_size)
        os.utime(self.extra, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(self.extra.stat().st_ino, before.st_ino)
        outcome = f.apply_review(checked, connection)
        self.assertEqual(outcome["reason_codes"], ["migration_local_copy_changed"], outcome)
        self.assertEqual(original, manifest.read_bytes())
        self.assertTrue((f.source / "owned.txt").is_file())


    @unittest.skipUnless(os.name == "nt", "uses Windows authenticated storage and handle-bound cleanup")
    def test_no_etag_remote_disappearing_between_two_deletions_keeps_last_copy(self):
        f = self.fixture
        rows = [json.loads(line) for line in f.mapping.read_text().splitlines()]
        f._write(f.mapping, [*rows, {**rows[1], "remote_key": "other/owned"}])
        archive_services.index_archive(f.root)
        checked, connection, store = f.remote_review(declared_matches=True)
        self.assertEqual(checked["migration_folder"]["verified_count"], 2)
        store.preservation_execution_proofs = {}  # A live operation can share this dictionary across verifiers.
        observed_copies = []
        original = store.head_object

        def changed_remote(*, key, presence_only):
            self.assertEqual(key, "originals/declared")
            remaining = sum(path.is_file() for path in (self.copy, self.extra))
            observed_copies.append(remaining)
            if remaining == 1:
                return {"presence_state": "absent", "present": False}
            return original(key=key, presence_only=presence_only)

        with patch.object(store, "head_object", changed_remote):
            result = f.apply_review(checked, connection)
        self.assertIn(1, observed_copies, result)
        self.assertEqual((result["deleted_count"], result["local_bytes_freed"]), (1, len(b"declared original")))
        self.assertEqual(result["held_reasons"], {"remote_absent": 1})
        self.assertEqual([path.read_bytes() for path in (self.copy, self.extra) if path.is_file()],
                         [b"declared original"])


if __name__ == "__main__":
    unittest.main()
