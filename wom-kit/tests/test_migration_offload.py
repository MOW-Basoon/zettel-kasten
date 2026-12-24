"""Migrated external copies and WOM-managed files are distinct physical targets."""
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from wom_kit import archive_cli, archive_services as services

import test_object_storage_adoption as adoption_tests
import test_v0421_lifecycle_batches_exact_approval as approval_tests
from wom_kit import exact_human_approval_windows as windows, exact_human_approval_workflow as broker


class MigrationOffloadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        parent = Path(temp.name)
        self.git_home = parent / "git-config-home"
        self.git_home.mkdir()
        for name, value in (("HOME", str(self.git_home)), ("XDG_CONFIG_HOME", str(self.git_home))):
            previous = os.environ.get(name)
            if previous is None:
                self.addCleanup(os.environ.pop, name, None)
            else:
                self.addCleanup(os.environ.__setitem__, name, previous)
            os.environ[name] = value
        self.root = adoption_tests.ObjectStorageFormalAdoptionPlanTests()._root(parent)
        (self.root / ".gitignore").write_text("/profiles/local/\n", encoding="utf-8")
        self.source = parent / "migration"
        self.source.mkdir()
        self.ledger = parent / "inventory.jsonl"
        self.mapping = parent / "key-map.jsonl"
        self.old_ref = "storage:account:historical"
        self.store_ref = "storage:account:test"
        rows, entries, mapping = [], [], []
        for name in ("declared", "owned"):
            payload = (name + " original").encode()
            digest = hashlib.sha256(payload).hexdigest()
            key = "originals/" + name
            path = self.source / (name + ".txt")
            path.write_bytes(payload)
            entries.append({"sha256": digest, "bytes": len(payload)})
            mapping.append({"sha256": digest, "remote_key": key})
            row = services.prehashed_objet_manifest_record(
                {"sha256": digest, "size_bytes": len(payload)}, archive_id=services.read_archive_id(self.root),
                store_kind="generic_content_addressed_store", store_ref=self.old_ref, reviewed_by="person:test",
                registered_at="2026-01-01T00:00:00Z", ledger_sha256=None,
                sha256_field="sha256", size_field="bytes", mime_field="mime")
            row["locations"].append(services.object_storage_upload_evidence_location(
                digest=digest, provider_kind="cloudflare-r2", store_ref=self.old_ref, remote_key=key,
                receipt_path="receipts/providers/object-storage-upload-evidence/synthetic.json",
                registered_at="2026-01-01T00:00:00Z"))
            if name == "owned":
                row["locations"].append(services.object_storage_wom_uploaded_location(
                    digest=digest, provider_kind="cloudflare-r2", store_ref=self.old_ref, remote_key=key,
                    execution_receipt_ref="receipts/providers/object-storage-executions/synthetic.json",
                    uploaded_at="2026-01-01T00:00:00Z", remote_size=len(payload)))
                managed = self.root / "objects/sha256" / digest[:2] / digest
                managed.parent.mkdir(parents=True)
                managed.write_bytes(payload)
            rows.append(row)
        self._write(self.ledger, entries)
        self._write(self.mapping, mapping)
        self._write(self.root / "objects/manifests/files.jsonl", rows)

    @staticmethod
    def _write(path, rows):
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    def run_command(self, *mode, only=None, output_format="json"):
        output = io.StringIO()
        selection = ["--all-sessions"] if only is None else ["--only", only]
        with redirect_stdout(output):
            code = archive_cli.main(["object-storage-offload", str(self.root), *selection,
                "--store-ref", self.old_ref, "--registered-store-ref", self.store_ref,
                "--migration-root", str(self.source), "--migration-ledger", str(self.ledger),
                "--migration-key-map", str(self.mapping), *mode, "--format", output_format])
        result = output.getvalue()
        return code, json.loads(result) if output_format == "json" else result

    def test_local_match_reports_external_and_managed_bytes_separately(self):
        code, result = self.run_command("--dry-run")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["migration_folder"]["awaiting_remote_check_count"], 2)
        self.assertEqual(result["managed_folder"], {"separate_copy_count": 1,
            "separate_copy_bytes": len(b"owned original"), "selected_bytes": 0})
        self.assertFalse(result["remote_bytes_verified"])
        self.assertFalse(result["deletion_performed"])
        self.assertNotIn(str(self.source), json.dumps(result))

    def test_separate_managed_copy_is_reported_if_external_copy_is_missing(self):
        (self.source / "owned.txt").unlink()
        code, preview = self.run_command("--dry-run")
        self.assertEqual(code, 0, preview)
        self.assertEqual(preview["migration_folder"]["missing_local_object_count"], 1)
        self.assertEqual(preview["managed_folder"]["separate_copy_count"], 1)
        self.assertEqual(preview["managed_folder"]["selected_bytes"], 0)

    def test_conflicting_historical_key_is_held(self):
        rows = [json.loads(line) for line in self.mapping.read_text().splitlines()]
        rows[0]["remote_key"] = "different/object"
        self._write(self.mapping, rows)
        code, result = self.run_command("--dry-run")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["migration_folder"]["held_reasons"], {"historical_key_conflict": 1})
        self.assertEqual((self.source / "declared.txt").read_bytes(), b"declared original")

    def test_ambiguous_map_holds_only_affected_rows(self):
        rows = [json.loads(line) for line in self.mapping.read_text().splitlines()]
        self._write(self.mapping, [*rows, {**rows[0], "remote_key": "other/key"}])
        code, preview = self.run_command("--dry-run")
        self.assertEqual(code, 0, preview)
        self.assertEqual(preview["migration_folder"]["held_reasons"], {"historical_key_conflict": 1})
        self.assertEqual(preview["migration_folder"]["awaiting_remote_check_count"], 1)

    def test_custom_ledger_fields_and_unmatched_files(self):
        rows = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self._write(self.ledger, [{"digest": row["sha256"], "length": row["bytes"]} for row in rows])
        (self.source / "keep").write_bytes(b"not in inventory")
        code, preview = self.run_command("--dry-run", "--migration-sha256-field", "digest",
                                         "--migration-size-field", "length")
        self.assertEqual(code, 0, preview)
        self.assertEqual(preview["migration_folder"]["awaiting_remote_check_count"], 2)
        self.assertEqual(preview["unmatched_folder_entries"], 1)

    def test_explicit_import_folder_inside_archive_and_managed_tree(self):
        within = self.root / "historical-import"
        self.source.rename(within)
        self.source = within
        code, preview = self.run_command("--dry-run")
        self.assertEqual(code, 0, preview)
        self.assertEqual(preview["migration_folder"]["awaiting_remote_check_count"], 2)
        protected = self.root / "objects" / "nested"
        self.source.rename(protected)
        self.source = protected
        code, preview = self.run_command("--dry-run")
        self.assertEqual(code, 0, preview)
        self.assertEqual(preview["migration_folder"]["held_reasons"], {"protected_project_directory": 2})
        self.assertEqual(preview["migration_folder"]["awaiting_remote_check_count"], 0)

    def test_local_note_link_is_protected_and_durable_objet_ref_is_not(self):
        notes = self.root / "zettels"
        notes.mkdir()
        digest = hashlib.sha256(b"owned original").hexdigest()
        (notes / "sample.md").write_text(
            f"[legacy file](../migration/declared%2Etxt)\nobjet:sha256:{digest}\n", encoding="utf-8")
        code, result = self.run_command("--dry-run")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["migration_folder"]["held_reasons"], {"local_path_dependency": 1})
        self.assertEqual(result["migration_folder"]["awaiting_remote_check_count"], 2)
        self.assertEqual(result["remote_read_budget"]["local_hold_count"], 1)

    def verification_transport(self, *, declared_matches=False):
        class Storage:
            reads = []

            def preservation_binding(self):
                return {"service": "s3", "endpoint_host": "test.r2.cloudflarestorage.com",
                        "bucket": "zettel-kasten-object-storage-adoption-objets", "region": "auto"}

            def head_object(self, *, key, presence_only):
                self.reads.append((key, presence_only))
                body = {"originals/owned": b"owned original",
                        "originals/declared": b"declared original"}[key]
                if key == "originals/declared" and not declared_matches:
                    body = b"X" * len(body)
                return {"presence_state": "present", "present": True, "verification_state": "complete",
                        "size": len(body), "checksum_sha256": hashlib.sha256(body).hexdigest()}

        store = Storage()
        flags = ["--verify-migration", "--endpoint-host", store.preservation_binding()["endpoint_host"],
                 "--bucket", store.preservation_binding()["bucket"], "--access-key-id-ref", "env:WOM_TEST_ACCESS",
                 "--secret-access-key-ref", "env:WOM_TEST_SECRET"]
        for dependency in (patch.object(archive_cli, "_object_storage_live_transport_factory", return_value=lambda: store),
                           patch.object(windows, "_CtypesTaskDialogNative", return_value=approval_tests._PagedNative()),
                           patch.object(broker, "_production_key_provider", return_value=approval_tests._KeyProvider())):
            dependency.start()
            self.addCleanup(dependency.stop)
        return flags, store

    def remote_review(self, *, declared_matches=False, only=None, review_options=()):
        flags, store = self.verification_transport(declared_matches=declared_matches)
        code, plan = self.run_command("--dry-run", *flags, *review_options, only=only)
        self.assertEqual(code, 0, plan)
        self.assertEqual(store.reads, [])
        code, checked = self.run_command("--approve", "--reviewed-by", "person:test",
            "--expected-manifest-sha256", plan["plan_sha256"], *flags, *review_options, only=only)
        self.assertEqual(code, 0, checked)
        return checked, flags[1:], store

    def verified_selection(self):
        checked, connection, store = self.remote_review()
        self.assertEqual(checked["migration_folder"]["verified_count"], 1)
        self.assertEqual(checked["migration_folder"]["held_reasons"], {"remote_checksum_mismatch": 1})
        self.assertEqual(sorted(store.reads), [("originals/declared", False), ("originals/owned", False)])
        self.assertEqual(len(list(self.source.iterdir())), 2)
        return checked["selection_sha256"], connection

    def test_approved_verification_reads_bytes_and_keeps_all_files(self):
        self.verified_selection()

    def apply_args(self, selection, connection):
        return ["object-storage-offload", str(self.root), "--store-ref", self.store_ref, "--apply-migration",
                selection, "--expected-manifest-sha256", selection, "--approve", "--reviewed-by", "person:test",
                *connection, "--format", "json"]

    @staticmethod
    def git(folder, *args):
        result = subprocess.run(["git", "-C", str(folder.resolve()), "-c", "user.name=Test",
                                 "-c", "user.email=test@example.invalid", *args],
                                capture_output=True, text=True,
                                env=services.wom_kit_project_update_git_environment())
        if result.returncode:
            raise AssertionError(f"git {args[0]} failed: {result.stderr.strip()}")
        return result.stdout.strip()

    def apply_review(self, checked, connection):
        output = io.StringIO()
        with redirect_stdout(output):
            archive_cli.main(self.apply_args(checked["selection_sha256"], connection))
        return json.loads(output.getvalue())

    def owner_review_fixture(self, *, with_outer_repository=True):
        from wom_kit import migration_review_control

        controls = tempfile.TemporaryDirectory()
        self.addCleanup(controls.cleanup)
        self.owner_control_root = Path(controls.name).resolve()
        control_root = patch.object(migration_review_control, "_local_state_root",
                                    return_value=self.owner_control_root)
        control_root.start()
        self.addCleanup(control_root.stop)
        owner = self.source.parent
        project = owner / "project"
        project.mkdir()
        self.source = self.source.rename(project / "migration")
        self.root = self.root.rename(project / "archive")
        marker = project / ".git"
        marker.mkdir()
        if with_outer_repository:
            self.git(owner, "init", "-q")
            (owner / "README").write_text("owner checkout\n", encoding="utf-8")
            self.git(owner, "add", "--", "README")
            self.git(owner, "commit", "-qm", "establish owner worktree")
        copy = self.source / "declared.txt"
        oid = "sha256:" + hashlib.sha256(copy.read_bytes()).hexdigest()
        return owner, marker, copy, oid

    @staticmethod
    def owner_review_options(copy, *worktrees):
        flags = ["--review-git-copy", str(copy), "--affirm-git-scope-complete",
                 "--affirm-external-writers-quiescent"]
        for worktree in worktrees:
            flags.extend(["--related-git-worktree", str(worktree)])
        return flags

    def pinned_project(self, project, *, version="0.4.70", mirror_pin=True):
        from wom_kit import project_runtime

        mirror = project / ".zettel-kasten/source"
        mirror.mkdir(parents=True)
        self.git(mirror, "init", "-q")
        self.git(mirror, "config", "core.autocrlf", "false")
        self.git(mirror, "remote", "add", "origin", "https://github.com/mow-coding/zettel-kasten.git")
        pin = f"v{version}\n"
        if mirror_pin:
            (mirror / "installed-version.txt").write_text(pin, encoding="utf-8")
        (mirror.parent / "installed-version.txt").write_text(pin, encoding="utf-8")
        lock_name = f"project-runtime-supply-lock-v{version}.json"
        (mirror / "wom-kit").mkdir()
        lock = Path(__file__).resolve().parents[1] / lock_name
        shutil.copyfile(lock, mirror / "wom-kit" / lock_name)
        self.git(mirror, "add", "--", ".")
        self.git(mirror, "commit", "-qm", "pinned source")
        self.git(mirror, "tag", "v" + version)
        launcher = project / project_runtime.PROJECT_RUNTIME_LAUNCHER_RELATIVE
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_bytes(project_runtime.launcher_bytes(version))
        # The installed integration test checks a genuine runtime; unit tests
        # replace just its inspection to exercise Git evidence deterministically.
        inspection = patch.object(project_runtime, "inspect_runtime", return_value={
            "receipt_candidate_valid": True, "receipt_sha256": "sha256:" + "1" * 64})
        mocked = inspection.start()
        self.addCleanup(inspection.stop)
        return mirror, mocked

    @unittest.skipUnless(os.name == "nt", "uses Windows handle-bound file removal")
    def test_registered_disjoint_project_and_empty_marker_can_review_one_exact_copy(self):
        from wom_kit import project_runtime

        _, marker, copy, oid = self.owner_review_fixture(with_outer_repository=False)
        _, inspected = self.pinned_project(marker.parent)
        services.index_archive(self.root)
        # unittest executes from source; the release acceptance runs the real
        # pinned launcher. Project evidence still verifies the actual files.
        with patch.object(project_runtime, "project_write_guard", return_value={"blocked": False}):
            checked, connection, _ = self.remote_review(
                declared_matches=True, only=oid, review_options=self.owner_review_options(copy))
            self.assertTrue(inspected.called)
            self.assertEqual(checked["migration_folder"]["remote_outcomes"], {"verified_match": 1})
            self.assertEqual(checked["migration_folder"]["verified_count"], 1)
            self.assertEqual(copy.read_bytes(), b"declared original")
            result = self.apply_review(checked, connection)
            self.assertEqual(result.get("deleted_count"), 1, result)
        self.assertFalse(copy.exists())
        self.assertEqual(list(marker.iterdir()), [])

    def test_inconsistent_project_pin_cannot_authorize_disjoint_review(self):
        _, marker, copy, oid = self.owner_review_fixture(with_outer_repository=False)
        mirror, _ = self.pinned_project(marker.parent)
        (mirror.parent / "installed-version.txt").write_text("v0.4.68\n", encoding="utf-8")
        self.assert_owner_review_held(copy, oid, self.owner_review_options(copy))

    @unittest.skipUnless(os.name == "nt", "uses Windows handle-bound file removal")
    def test_empty_marker_review_deletes_only_exact_verified_copy_after_separate_approval(self):
        owner, marker, copy, oid = self.owner_review_fixture()
        services.index_archive(self.root)
        # A second copy can have identical bytes and the same historical object ID.
        duplicate = self.source / "duplicate.txt"
        duplicate.write_bytes(copy.read_bytes())
        marker_identity = marker.stat().st_ino
        checked, connection, store = self.remote_review(
            declared_matches=True, only=oid, review_options=self.owner_review_options(copy, owner))
        self.assertTrue(store.reads)
        self.assertEqual(set(store.reads), {("originals/declared", False)})
        self.assertEqual(checked["migration_folder"]["verified_count"], 1)
        self.assertEqual(checked["migration_folder"]["verified_bytes"], len(b"declared original"))
        self.assertFalse((self.root / "profiles/local/migration-offload").exists())
        self.assertTrue(any(f.is_file() for f in self.owner_control_root.rglob("*")))
        self.assertEqual(copy.read_bytes(), b"declared original")
        self.assertEqual(duplicate.read_bytes(), b"declared original")
        output = io.StringIO()
        with redirect_stdout(output):
            code = archive_cli.main([
                "object-storage-offload", str(self.root), "--store-ref", self.store_ref,
                "--apply-migration", checked["selection_sha256"], *connection, "--dry-run", "--format", "json",
            ])
        plan = json.loads(output.getvalue())
        self.assertEqual(code, 0, plan)
        self.assertEqual(plan["planned_object_count"], 1)
        self.assertEqual(plan["planned_local_bytes_freed"], len(b"declared original"))
        self.assertTrue(copy.is_file())
        result = self.apply_review(checked, connection)
        self.assertEqual(result.get("deleted_count"), 1, result)
        self.assertFalse(copy.exists())
        self.assertEqual(duplicate.read_bytes(), b"declared original")
        repeated = self.apply_review(checked, connection)
        self.assertEqual(repeated.get("deleted_count"), 0, repeated)
        self.assertEqual(repeated["already_absent_after_intent"], 1)
        copy.write_bytes(b"new file at the same name")
        replacement = self.apply_review(checked, connection)
        self.assertEqual(replacement.get("deleted_count"), 0, replacement)
        self.assertEqual(copy.read_bytes(), b"new file at the same name")
        self.assertEqual((self.source / "owned.txt").read_bytes(), b"owned original")
        self.assertEqual(marker.stat().st_ino, marker_identity)
        self.assertEqual(list(marker.iterdir()), [])

    def test_empty_marker_owner_review_keeps_same_size_remote_mismatch(self):
        owner, marker, copy, oid = self.owner_review_fixture()
        checked, _, _ = self.remote_review(
            only=oid, review_options=self.owner_review_options(copy, owner))
        self.assertEqual(checked["migration_folder"]["remote_outcomes"], {"checksum_mismatch": 1})
        self.assertEqual(checked["migration_folder"]["verified_count"], 0)
        self.assertEqual(checked["migration_folder"]["verified_bytes"], 0)
        self.assertEqual(copy.read_bytes(), b"declared original")
        self.assertEqual(list(marker.iterdir()), [])

    def assert_owner_review_held(self, copy, oid, options):
        code, result = self.run_command("--dry-run", *options, only=oid)
        if code:
            self.assertEqual(result["state"], "blocked", result)
            self.assertTrue(result["reason_codes"])
        else:
            self.assertGreater(result["migration_folder"]["held_count"], 0, result)
        self.assertEqual(copy.read_bytes(), b"declared original")

    def test_owner_review_refuses_nonempty_git_marker(self):
        owner, marker, copy, oid = self.owner_review_fixture()
        options = self.owner_review_options(copy, owner)
        (marker / "unknown.txt").write_text("operator data", encoding="utf-8")
        self.assert_owner_review_held(copy, oid, options)
        self.assertEqual((marker / "unknown.txt").read_text(), "operator data")

    def test_owner_review_cannot_prove_marker_is_empty_if_os_lookup_fails(self):
        owner, marker, copy, oid = self.owner_review_fixture()
        observed = []
        real_scandir = os.scandir
        marker = marker.resolve()

        def deny_marker(name, *args, **kwargs):
            if isinstance(name, (str, Path)) and Path(name) == marker:
                observed.append(marker)
                raise PermissionError("fixture blocks this marker")
            return real_scandir(name, *args, **kwargs)

        with patch.object(os, "scandir", deny_marker):
            self.assert_owner_review_held(copy, oid, self.owner_review_options(copy, owner))
        self.assertTrue(observed)

    def test_owner_review_preserves_tracked_file_in_enclosing_layer(self):
        owner, _, copy, oid = self.owner_review_fixture()
        relative = str(copy.relative_to(owner))
        self.git(owner, "add", "--", relative)
        self.git(owner, "commit", "-qm", "tracked copy")
        # Removing it only from the index leaves the copy protected by HEAD.
        self.git(owner, "rm", "--cached", "--", relative)
        self.assert_owner_review_held(copy, oid, self.owner_review_options(copy, owner))

    def test_direct_owner_review_with_alternate_index_environment_remains_held(self):
        owner, _, copy, oid = self.owner_review_fixture()
        alternate = owner / "alternate.index"
        with self.use_alternate_index(alternate):
            self.assert_owner_review_held(copy, oid, self.owner_review_options(copy, owner))
        self.assertFalse(alternate.exists())

    @staticmethod
    @contextmanager
    def use_alternate_index(alternate):
        # Replacing all of os.environ also drops unrelated empty values from
        # the Windows environment inherited by later native Git processes.
        saved = os.environ.get("GIT_INDEX_FILE")
        os.environ["GIT_INDEX_FILE"] = str(alternate)
        try:
            yield
        finally:
            if saved is None:
                os.environ.pop("GIT_INDEX_FILE")
            else:
                os.environ["GIT_INDEX_FILE"] = saved

    def test_owner_review_checks_index_of_registered_linked_worktree(self):
        owner, marker, _, oid = self.owner_review_fixture()
        linked = owner / "linked"
        self.git(owner, "worktree", "add", "-q", "--detach", str(linked))
        project = marker.parent.rename(linked / "project")
        self.root, self.source = project / "archive", project / "migration"
        copy = self.source / "declared.txt"
        self.git(linked, "add", "--", str(copy.relative_to(linked)))
        self.assert_owner_review_held(copy, oid, self.owner_review_options(copy, owner))

    def test_owner_review_keeps_copy_inside_directory_tracked_as_gitlink(self):
        owner, _, copy, oid = self.owner_review_fixture()
        entry = self.source.relative_to(owner).as_posix()
        commit = self.git(owner, "rev-parse", "HEAD")
        self.git(owner, "update-index", "--add", "--cacheinfo", "160000", commit, entry)
        self.assertIn("160000", self.git(owner, "ls-files", "--stage", "--", entry))
        self.assert_owner_review_held(copy, oid, self.owner_review_options(copy, owner))

    def test_disjoint_unregistered_worktree_cannot_authorize_owner_review(self):
        owner, _, copy, oid = self.owner_review_fixture(with_outer_repository=False)
        unrelated = owner / "unrelated"
        unrelated.mkdir()
        self.git(unrelated, "init", "-q")
        self.git(unrelated, "commit", "--allow-empty", "-qm", "unrelated history")
        self.assert_owner_review_held(copy, oid, self.owner_review_options(copy, unrelated))

    def test_missing_declared_related_worktree_blocks_otherwise_valid_owner_review(self):
        owner, _, copy, oid = self.owner_review_fixture()
        options = self.owner_review_options(copy, owner, owner / "unavailable-related-worktree")
        self.assert_owner_review_held(copy, oid, options)

    def test_owner_review_holds_repository_using_an_alternate_object_database(self):
        from wom_kit import migration_project_evidence

        owner, marker, copy, oid = self.owner_review_fixture()
        donor = owner / "object-donor"
        donor.mkdir()
        self.git(donor, "init", "-q")
        blob = self.git(donor, "hash-object", "-w", "--", str(copy.resolve()))
        alternates = owner / ".git/objects/info/alternates"
        alternates.write_bytes(os.fsencode((donor / ".git/objects").resolve().as_posix()) + b"\n")
        self.assertEqual(self.git(owner, "cat-file", "-t", blob), "blob")
        with self.assertRaisesRegex(ValueError, "^migration_git_review_evidence_unavailable$"):
            migration_project_evidence.project_evidence(
                marker.parent.resolve(), self.root.resolve(), copy.resolve(), (owner.resolve(),))
        self.assert_owner_review_held(copy, oid, self.owner_review_options(copy, owner))
        self.assertEqual(self.git(owner, "cat-file", "-t", blob), "blob")
        self.assertEqual(list(marker.iterdir()), [])

    def test_declared_external_git_metadata_with_project_worktree_cannot_clear_a_tracked_copy(self):
        owner, marker, copy, oid = self.owner_review_fixture(with_outer_repository=False)
        self.pinned_project(marker.parent)
        external = owner / "another-repository"
        external.mkdir()
        self.git(external, "init", "-q")
        metadata = external / ".git"
        self.git(external, "config", "core.worktree", str(marker.parent.resolve()))
        command = ("--git-dir", str(metadata.resolve()), "--work-tree", str(marker.parent.resolve()))
        relative = copy.relative_to(marker.parent).as_posix()
        self.git(marker.parent, *command, "add", "--", relative)
        self.assertEqual(self.git(marker.parent, *command, "ls-files", "--", relative), relative)
        self.assert_owner_review_held(copy, oid, self.owner_review_options(copy, external))

    def test_declared_worktree_protects_separate_common_and_linked_administration(self):
        from wom_kit import migration_project_evidence

        owner, marker, copy, oid = self.owner_review_fixture()
        body = copy.read_bytes()
        copy.unlink()
        worktree = owner / "related"
        worktree.mkdir()
        admin = self.source / "repository-state"
        self.git(worktree, "init", "-q", "--separate-git-dir", str(admin.resolve()))
        self.git(worktree, "commit", "-qm", "main checkout", "--allow-empty")
        linked = owner / "linked"
        self.git(worktree, "worktree", "add", "-q", "--detach", str(linked.resolve()))
        self.git(linked, "commit", "-qm", "linked checkout", "--allow-empty")
        private = Path(self.git(linked, "rev-parse", "--absolute-git-dir")).resolve()
        self.assertNotEqual(private, admin.resolve())
        self.assertEqual(Path(self.git(linked, "rev-parse", "--path-format=absolute",
                                       "--git-common-dir")).resolve(), admin.resolve())
        for path, related in ((admin / "info/exclude", worktree),
                              (private / "COMMIT_EDITMSG", linked)):
            with self.subTest(administration_file=path.name):
                self.assertTrue(path.is_file())
                previous = path.read_bytes()
                path.write_bytes(body)
                try:
                    with self.assertRaisesRegex(ValueError, "^migration_git_review_administration$"):
                        migration_project_evidence.project_evidence(
                            marker.parent.resolve(), self.root.resolve(), path.resolve(), (related.resolve(),))
                    checked, _, store = self.remote_review(
                        declared_matches=True, only=oid, review_options=self.owner_review_options(path, related))
                    self.assertEqual(checked["migration_folder"]["remote_verified_count"], 1, checked)
                    self.assertEqual(checked["migration_folder"]["verified_count"], 0, checked)
                    self.assertEqual(checked["migration_folder"]["held_count"], 1)
                    self.assertIsNone(checked["selection_sha256"])
                    self.assertEqual(store.reads, [("originals/declared", False)])
                    self.assertEqual(path.read_bytes(), body)
                    self.assertEqual(self.git(related, "rev-parse", "--is-inside-work-tree"), "true")
                    self.assertEqual(list(marker.iterdir()), [])
                finally:
                    path.write_bytes(previous)

    def test_owner_review_honors_existing_local_only_note_dependency(self):
        owner, _, copy, oid = self.owner_review_fixture()
        notes = self.root / "zettels"
        notes.mkdir()
        (notes / "note.md").write_text("[original](../migration/declared.txt)\n", encoding="utf-8")
        self.assert_owner_review_held(copy, oid, self.owner_review_options(copy, owner))

    def test_owner_review_cannot_expand_to_all_sessions_or_target_an_outside_copy(self):
        owner, _, copy, oid = self.owner_review_fixture()
        outside = owner / "outside-copy.txt"
        outside.write_bytes(copy.read_bytes())
        for selected, candidate in ((None, copy), (oid, outside)):
            with self.subTest(selected=selected, candidate=candidate.name):
                code, result = self.run_command(
                    "--dry-run", *self.owner_review_options(candidate, owner), only=selected)
                self.assertNotEqual(code, 0, result)
                self.assertEqual(result["state"], "blocked")
        self.assertEqual(copy.read_bytes(), b"declared original")
        self.assertEqual(outside.read_bytes(), b"declared original")

    def test_read_only_owner_review_accepts_each_legacy_confirmation_independently(self):
        owner, _, copy, oid = self.owner_review_fixture()
        options = self.owner_review_options(copy, owner)
        for flag in ("--affirm-git-scope-complete", "--affirm-external-writers-quiescent"):
            with self.subTest(omitted=flag):
                code, result = self.run_command(
                    "--dry-run", *[option for option in options if option != flag], only=oid)
                self.assertEqual(code, 0, result)
                self.assertEqual(result["git_scope_review"]["decision"], "eligible")
                self.assertFalse(result.get("selection_sha256"))
                self.assertEqual(copy.read_bytes(), b"declared original")

    def test_marker_change_invalidates_preview_digest_before_remote_read(self):
        owner, marker, copy, oid = self.owner_review_fixture()
        flags, store = self.verification_transport(declared_matches=True)
        options = self.owner_review_options(copy, owner)
        code, plan = self.run_command("--dry-run", *flags, *options, only=oid)
        self.assertEqual(code, 0, plan)
        marker.rename(marker.with_name("old-marker"))
        marker.mkdir()
        code, result = self.run_command("--approve", "--reviewed-by", "person:test",
            "--expected-manifest-sha256", plan["plan_sha256"], *flags, *options, only=oid)
        self.assertNotEqual(code, 0, result)
        self.assertFalse(result.get("selection_sha256"))
        self.assertEqual(store.reads, [])
        self.assertEqual(copy.read_bytes(), b"declared original")

    @unittest.skipUnless(os.name == "nt", "uses Windows handle-bound file removal")
    def test_approved_empty_marker_review_stops_if_owner_stages_file_later(self):
        owner, _, copy, oid = self.owner_review_fixture()
        services.index_archive(self.root)
        checked, connection, _ = self.remote_review(
            declared_matches=True, only=oid, review_options=self.owner_review_options(copy, owner))
        self.assertEqual(checked["migration_folder"]["verified_count"], 1)
        self.git(owner, "add", "--", str(copy.relative_to(owner)))
        result = self.apply_review(checked, connection)
        self.assertEqual(result.get("deleted_count", 0), 0)
        self.assertEqual(copy.read_bytes(), b"declared original")

    @unittest.skipUnless(os.name == "nt", "uses Windows handle-bound file removal")
    def test_approved_empty_marker_review_stops_if_marker_identity_changes(self):
        owner, marker, copy, oid = self.owner_review_fixture()
        services.index_archive(self.root)
        checked, connection, _ = self.remote_review(
            declared_matches=True, only=oid, review_options=self.owner_review_options(copy, owner))
        self.assertEqual(checked["migration_folder"]["verified_count"], 1)
        marker.rename(marker.with_name("previous-marker"))
        marker.mkdir()
        result = self.apply_review(checked, connection)
        self.assertEqual(result.get("deleted_count", 0), 0)
        self.assertEqual(copy.read_bytes(), b"declared original")

    @unittest.skipUnless(os.name == "nt", "uses Windows user-bound encrypted controls")
    def test_damaged_external_single_copy_selection_cannot_be_applied(self):
        owner, _, copy, oid = self.owner_review_fixture()
        checked, connection, _ = self.remote_review(
            declared_matches=True, only=oid, review_options=self.owner_review_options(copy, owner))
        control, = self.owner_control_root.rglob("selection.bin")
        raw = control.read_bytes()
        self.assertNotIn(b"declared.txt", raw)
        control.write_bytes(raw[:-1])
        result = self.apply_review(checked, connection)
        self.assertEqual(result["state"], "blocked", result)
        self.assertFalse(result.get("deleted_count", 0))
        self.assertEqual(copy.read_bytes(), b"declared original")

    @unittest.skipUnless(os.name == "nt", "uses Windows user-bound encrypted controls")
    def test_external_single_copy_selection_stays_bound_to_original_archive(self):
        from wom_kit import migration_review_control

        owner, marker, copy, oid = self.owner_review_fixture()
        checked, connection, _ = self.remote_review(
            declared_matches=True, only=oid, review_options=self.owner_review_options(copy, owner))
        control, = self.owner_control_root.rglob("selection.bin")
        other = marker.parent / "copied-archive"
        shutil.copytree(self.root, other)
        self.root = other
        # Even a copied archive with the same logical ID and the original bytes
        # in its control directory must not be able to reuse this approval.
        _, copied_control = migration_review_control._location(other, checked["selection_sha256"], "selection")
        copied_control.parent.mkdir(parents=True)
        shutil.copyfile(control, copied_control)
        result = self.apply_review(checked, connection)
        self.assertEqual(result["state"], "blocked", result)
        self.assertFalse(result.get("deleted_count", 0))
        self.assertEqual(copy.read_bytes(), b"declared original")

    @unittest.skipUnless(os.name == "nt", "uses Windows handle-bound file removal")
    def test_empty_marker_change_during_pending_delete_preserves_original_bytes(self):
        from wom_kit import legacy_cleanup_bound_delete as bound

        owner, marker, copy, oid = self.owner_review_fixture()
        services.index_archive(self.root)
        checked, connection, _ = self.remote_review(
            declared_matches=True, only=oid, review_options=self.owner_review_options(copy, owner))
        self.assertEqual(checked["migration_folder"]["verified_count"], 1)
        digest = bound._windows_digest_handle
        addition = marker / "new-entry"

        def observe_held_file(handle, approved, *, expected_link_count):
            result = digest(handle, approved, expected_link_count=expected_link_count)
            if expected_link_count == 0 and not addition.exists():
                addition.write_bytes(b"created after approval")
            return result

        with patch.object(bound, "_windows_digest_handle", observe_held_file):
            result = self.apply_review(checked, connection)
        self.assertEqual(addition.read_bytes(), b"created after approval")
        self.assertEqual(result.get("deleted_count", 0), 0)
        self.assertEqual(copy.read_bytes(), b"declared original")

    def test_incomplete_parent_git_marker_allows_remote_read_and_excludes_local_copy(self):
        # Source and archive are siblings in the same project, as in letter 189.
        parent = self.source.parent
        (parent / ".git").mkdir()
        oid = "sha256:" + hashlib.sha256(b"declared original").hexdigest()
        code, local = self.run_command("--dry-run", only=oid)
        self.assertEqual(code, 0, local)
        self.assertEqual(local["migration_folder"]["awaiting_remote_check_count"], 1)
        hold = {"migration_git_inventory_unavailable": 1}
        self.assertEqual(local["migration_folder"]["held_reasons"], hold)
        self.assertEqual(local["git_protection"]["state"], "unavailable")
        self.assertEqual(local["git_protection"]["reason_code"], "migration_git_inventory_unavailable")
        self.assertIn("--verify-migration", " ".join(local["next_safe_actions"]))
        self.assertIn("ls-files", " ".join(local["next_safe_actions"]))

        checked, connection, store = self.remote_review(declared_matches=True, only=oid)
        self.assertEqual(store.reads, [("originals/declared", False)])
        folder = checked["migration_folder"]
        self.assertEqual(folder["remote_verified_count"], 1)
        self.assertEqual(folder["remote_verified_bytes"], len(b"declared original"))
        self.assertEqual(folder["verified_count"], 0)
        self.assertEqual(folder["verified_bytes"], 0)
        self.assertEqual(folder["held_reasons"], hold)
        self.assertIsNone(checked["selection_sha256"])
        self.assertFalse((self.root / "profiles/local/migration-offload").exists())
        self.assertFalse((self.root / "profiles/local/remote-byte-proofs").exists())
        self.assertEqual((self.source / "declared.txt").read_bytes(), b"declared original")
        self.assertEqual(list((parent / ".git").iterdir()), [])

    def test_broken_nearest_marker_under_valid_repo_cannot_authorize_cleanup(self):
        self.git(self.source.parent, "init", "-q")
        nested_project = self.source.parent / "import-project"
        (nested_project / ".git").mkdir(parents=True)
        nested_source = nested_project / "migration"
        self.source.rename(nested_source)
        self.source = nested_source
        checked, connection, store = self.remote_review()
        self.assertEqual(sorted(store.reads), [("originals/declared", False), ("originals/owned", False)])
        folder = checked["migration_folder"]
        self.assertEqual(folder["remote_outcomes"], {"verified_match": 1, "checksum_mismatch": 1})
        self.assertEqual(folder["held_reasons"], {"migration_git_inventory_unavailable": 2})
        self.assertEqual(folder["verified_count"], 0)
        self.assertEqual(self.apply_review(checked, connection)["planned_object_count"], 0)
        self.assertEqual((self.source / "owned.txt").read_bytes(), b"owned original")
        self.assertEqual((self.source / "declared.txt").read_bytes(), b"declared original")

    def test_missing_index_in_committed_repository_is_uncertain(self):
        self.git(self.source, "init", "-q")
        self.git(self.source, "add", "--", "declared.txt")
        self.git(self.source, "commit", "-q", "-m", "fixture")
        (self.source / ".git/index").unlink()
        code, local = self.run_command("--dry-run")
        self.assertEqual(code, 0, local)
        self.assertEqual(local["migration_folder"]["awaiting_remote_check_count"], 2)
        self.assertEqual(local["migration_folder"]["held_reasons"], {"migration_git_inventory_unavailable": 2})
        self.assertFalse((self.source / ".git/index").exists())

    def test_removing_a_path_only_from_git_index_keeps_committed_copy_protected(self):
        self.git(self.source, "init", "-q")
        self.git(self.source, "add", "--", "declared.txt")
        self.git(self.source, "commit", "-q", "-m", "fixture")
        self.git(self.source, "rm", "--cached", "--", "declared.txt")
        checked, _, _ = self.remote_review(declared_matches=True)
        folder = checked["migration_folder"]
        self.assertEqual(folder["held_reasons"], {"protected_project_directory": 1})
        self.assertEqual(folder["remote_verified_count"], 2)
        self.assertEqual(folder["verified_bytes"], len(b"owned original"))

    def check_tracked_sibling(self):
        self.git(self.source, "add", "--", "declared.txt")
        checked, connection, store = self.remote_review(declared_matches=True)
        self.assertEqual(sorted(store.reads), [("originals/declared", False), ("originals/owned", False)])
        folder = checked["migration_folder"]
        self.assertEqual(folder["remote_verified_count"], 2)
        self.assertEqual(folder["verified_count"], 1)
        self.assertEqual(folder["verified_bytes"], len(b"owned original"))
        self.assertEqual(folder["held_reasons"], {"protected_project_directory": 1})
        if os.name == "nt":
            services.index_archive(self.root)
            self.assertEqual(self.apply_review(checked, connection)["deleted_count"], 1)
            self.assertFalse((self.source / "owned.txt").exists())
        self.assertEqual((self.source / "declared.txt").read_bytes(), b"declared original")

    def test_normal_git_protects_tracked_sibling(self):
        self.git(self.source.parent, "init", "-q")
        self.check_tracked_sibling()

    def test_bulk_review_protects_bare_git_files_from_inside_or_above_admin_directory(self):
        export = self.source
        repo = export / "repository-state"
        self.git(export, "init", "-q", "--bare", str(repo.resolve()))
        copy = export / "declared.txt"
        body = copy.read_bytes()
        copy.unlink()
        original = repo / "info/exclude"
        self.assertTrue(original.is_file())
        original.write_bytes(body)
        oid = "sha256:" + hashlib.sha256(body).hexdigest()
        for source in (export, repo / "info"):
            with self.subTest(source=source.name):
                self.source = source
                reviewed, _, store = self.remote_review(declared_matches=True, only=oid)
                folder = reviewed["migration_folder"]
                self.assertEqual(folder["remote_verified_count"], 1, reviewed)
                self.assertEqual(folder["held_reasons"], {"protected_project_directory": 1}, reviewed)
                self.assertEqual(folder["verified_count"], 0)
                self.assertEqual(store.reads, [("originals/declared", False)])
                self.assertEqual(original.read_bytes(), body)
                self.assertEqual(self.git(repo, "rev-parse", "--is-bare-repository"), "true")

    def test_bulk_review_holds_files_in_gitlink_even_when_scan_starts_below_it(self):
        owner = self.source.parent
        self.git(owner, "init", "-q")
        self.git(owner, "commit", "-qm", "parent history", "--allow-empty")
        commit = self.git(owner, "rev-parse", "HEAD")
        self.git(owner, "update-index", "--add", "--cacheinfo", "160000", commit, self.source.name)
        below = self.source / "data"
        below.mkdir()
        physical = (self.source / "declared.txt").rename(below / "declared.txt")
        oid = "sha256:" + hashlib.sha256(physical.read_bytes()).hexdigest()
        for source in (self.source, below):
            with self.subTest(source=source.name):
                self.source = source
                checked, _, _ = self.remote_review(declared_matches=True, only=oid)
                folder = checked["migration_folder"]
                self.assertEqual(folder["remote_verified_count"], 1)
                self.assertEqual(folder["verified_count"], 0)
                self.assertEqual(folder["held_reasons"], {"protected_project_directory": 1})
                self.assertEqual(physical.read_bytes(), b"declared original")

    def test_outer_index_protection_survives_nested_repository(self):
        self.git(self.source.parent, "init", "-q")
        self.git(self.source, "add", "--", "declared.txt")
        self.git(self.source, "init", "-q")
        code, preview = self.run_command("--dry-run")
        self.assertEqual(code, 0, preview)
        self.assertEqual(preview["migration_folder"]["held_reasons"], {"protected_project_directory": 1})
        self.assertEqual(preview["migration_folder"]["awaiting_remote_check_count"], 2)

    def alternate_index_tracking_owned_copy(self):
        path = self.source.parent / "alternate.index"
        self.git(self.source, "add", "--", "owned.txt")
        self.assertEqual(self.git(self.source, "ls-files", "--", "owned.txt"), "owned.txt")
        shutil.copyfile(self.source / ".git/index", path)
        self.git(self.source, "rm", "--cached", "--", "owned.txt")
        self.assertEqual(self.git(self.source, "ls-files", "--", "owned.txt"), "")
        return path

    def test_bulk_review_with_ambient_alternate_git_index_preserves_every_copy(self):
        self.git(self.source, "init", "-q")
        alternate_index = self.alternate_index_tracking_owned_copy()
        before = alternate_index.read_bytes()
        with self.use_alternate_index(alternate_index):
            checked, _, _ = self.remote_review(declared_matches=True)
        folder = checked["migration_folder"]
        self.assertEqual(folder["held_reasons"], {"migration_git_inventory_unavailable": 2})
        self.assertEqual(folder["remote_verified_count"], 2)
        self.assertEqual(folder["verified_count"], 0)
        self.assertEqual((self.source / "declared.txt").read_bytes(), b"declared original")
        self.assertEqual((self.source / "owned.txt").read_bytes(), b"owned original")
        self.assertEqual(alternate_index.read_bytes(), before)

    @unittest.skipUnless(os.name == "nt", "uses Windows handle-bound file removal")
    def test_bulk_approval_stops_if_git_index_environment_changes_after_selection(self):
        services.index_archive(self.root)
        self.git(self.source, "init", "-q")
        alternate_index = self.alternate_index_tracking_owned_copy()
        before = alternate_index.read_bytes()
        checked, connection, _ = self.remote_review()
        self.assertEqual(checked["migration_folder"]["verified_count"], 1)
        with self.use_alternate_index(alternate_index):
            result = self.apply_review(checked, connection)
        self.assertEqual(result.get("deleted_count", 0), 0, result)
        self.assertEqual((self.source / "owned.txt").read_bytes(), b"owned original")
        self.assertEqual(alternate_index.read_bytes(), before)

    def test_linked_worktree_protects_tracked_sibling(self):
        repo = self.source.parent / "main"
        repo.mkdir()
        self.git(repo, "init", "-q")
        self.git(repo, "commit", "-q", "--allow-empty", "-m", "fixture")
        worktree = self.source.parent / "linked"
        self.git(repo, "worktree", "add", "-q", "--detach", str(worktree))
        self.assertTrue((worktree / ".git").is_file())
        self.source.rename(worktree / "migration")
        self.source = worktree / "migration"
        self.check_tracked_sibling()

    @unittest.skipUnless(os.name == "nt", "uses Windows handle-bound file removal")
    def test_corrupt_git_index_after_remote_review_protects_old_selection(self):
        services.index_archive(self.root)
        self.git(self.source, "init", "-q")
        checked, connection, _ = self.remote_review()
        self.assertEqual(checked["migration_folder"]["verified_count"], 1)
        (self.source / ".git/index").write_bytes(b"unreadable index")
        result = self.apply_review(checked, connection)
        self.assertEqual(result["deleted_count"], 0)
        self.assertEqual(result["held_reasons"], {"migration_git_inventory_unavailable": 1})
        self.assertEqual((self.source / "owned.txt").read_bytes(), b"owned original")

    def test_private_selection_is_blocked_when_archive_git_boundary_becomes_uncertain(self):
        checked, connection, _ = self.remote_review(declared_matches=True)
        self.assertEqual(checked["migration_folder"]["verified_count"], 2)
        (self.source.parent / ".git").mkdir()
        result = self.apply_review(checked, connection)
        self.assertEqual(result["state"], "blocked")
        self.assertFalse(result.get("deleted_count", 0))
        for name in ("declared", "owned"):
            self.assertEqual((self.source / (name + ".txt")).read_bytes(), (name + " original").encode())

    @unittest.skipUnless(os.name == "nt", "uses Windows handle-bound file removal")
    def test_git_add_during_last_remote_read_keeps_newly_tracked_copy(self):
        from wom_kit.remote_preservation_proof import PreservationVerifier

        services.index_archive(self.root)
        self.git(self.source, "init", "-q")
        checked, connection, _ = self.remote_review()
        self.assertEqual(checked["migration_folder"]["verified_count"], 1)
        verify = PreservationVerifier.verify
        staged = []

        def finish_remote_read(verifier, **kwargs):
            observation = verify(verifier, **kwargs)
            if verifier.execution_sha256 == checked["selection_sha256"]:
                self.git(self.source, "add", "--", "owned.txt")
                staged.append(kwargs["key"])
            return observation

        with patch.object(PreservationVerifier, "verify", finish_remote_read):
            result = self.apply_review(checked, connection)
        self.assertEqual(staged, ["originals/owned"])
        self.assertEqual(result["deleted_count"], 0)
        self.assertEqual(result["held_reasons"], {"protected_project_directory": 1})
        self.assertEqual((self.source / "owned.txt").read_bytes(), b"owned original")

    @unittest.skipUnless(os.name == "nt", "uses Windows handle-bound file removal")
    def test_git_tracking_during_pending_native_delete_restores_original_copy(self):
        from wom_kit import legacy_cleanup_bound_delete as bound

        services.index_archive(self.root)
        self.git(self.source, "init", "-q")
        blob = self.git(self.source, "hash-object", "-w", "--", "owned.txt")
        checked, connection, _ = self.remote_review()
        digest = bound._windows_digest_handle
        staged = []

        def observe_held_file(handle, approved, *, expected_link_count):
            result = digest(handle, approved, expected_link_count=expected_link_count)
            if expected_link_count == 0 and not staged:
                # The original bytes were stored before this handle denied new opens.
                self.git(self.source, "update-index", "--add", "--cacheinfo", "100644", blob, "owned.txt")
                staged.append(blob)
            return result

        with patch.object(bound, "_windows_digest_handle", observe_held_file):
            result = self.apply_review(checked, connection)
        self.assertEqual(staged, [blob])
        self.assertEqual(result["deleted_count"], 0)
        self.assertEqual(result["held_reasons"], {"protected_project_directory": 1})
        self.assertEqual((self.source / "owned.txt").read_bytes(), b"owned original")

    @unittest.skipUnless(os.name == "nt", "uses Windows handle-bound file removal")
    def test_replacement_between_review_and_cleanup_is_retained(self):
        services.index_archive(self.root)
        selection, connection = self.verified_selection()
        path = self.source / "owned.txt"
        path.write_bytes(b"altered sample")
        output = io.StringIO()
        with redirect_stdout(output):
            archive_cli.main(self.apply_args(selection, connection))
        self.assertEqual(json.loads(output.getvalue())["deleted_count"], 0)
        self.assertEqual(path.read_bytes(), b"altered sample")

    @unittest.skipUnless(os.name == "nt", "uses Windows handle-bound file removal")
    def test_interruption_after_removal_reconciles_intent(self):
        from wom_kit import object_storage_cleanup as cleanup
        services.index_archive(self.root)
        selection, connection = self.verified_selection()
        args = self.apply_args(selection, connection)
        save = cleanup._save_signed

        def interrupt(root, relative, document, *extra, **kwargs):
            if relative.endswith("-done.json"):
                raise OSError("simulated interruption")
            return save(root, relative, document, *extra, **kwargs)

        with patch.object(cleanup, "_save_signed", side_effect=interrupt), redirect_stdout(io.StringIO()):
            archive_cli.main(args)
        self.assertFalse((self.source / "owned.txt").exists())
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(archive_cli.main(args), 0, output.getvalue())
        result = json.loads(output.getvalue())
        self.assertEqual(result["deleted_count"], 0)
        self.assertEqual(result["already_absent_after_intent"], 1)
        self.assertEqual((self.source / "declared.txt").read_bytes(), b"declared original")

    @unittest.skipUnless(os.name == "nt", "uses Windows handle-bound file removal")
    def test_approved_selection_removes_only_external_copy_and_replay_keeps_replacement(self):
        services.index_archive(self.root)
        selection, connection = self.verified_selection()
        args = self.apply_args(selection, connection)
        output = io.StringIO()
        with redirect_stdout(output):
            code = archive_cli.main(args)
        self.assertEqual(code, 0, output.getvalue())
        self.assertEqual(json.loads(output.getvalue())["deleted_count"], 1)
        self.assertFalse((self.source / "owned.txt").exists())
        self.assertEqual((self.source / "declared.txt").read_bytes(), b"declared original")
        digest = hashlib.sha256(b"owned original").hexdigest()
        self.assertEqual((self.root / "objects/sha256" / digest[:2] / digest).read_bytes(), b"owned original")
        (self.source / "owned.txt").write_bytes(b"replacement")
        with redirect_stdout(io.StringIO()):
            archive_cli.main(args)
        self.assertEqual((self.source / "owned.txt").read_bytes(), b"replacement")

    @unittest.skipUnless(os.name == "nt", "uses Windows handle-bound file removal")
    def test_same_zet_keeps_assets_edit_edge_open_and_single_restore(self):
        import test_s2_verification_revisions_links as revisions
        import test_v0428_object_storage_restore as restore
        from wom_kit import migration_review_control, object_storage_open as opening

        example = Path(__file__).resolve().parents[1] / "examples/fake-life-archive"
        shutil.copytree(example / "zettels", self.root / "zettels")
        for note in (self.root / "zettels").glob("*.md"):
            note.write_text(note.read_text(encoding="utf-8").replace("archive:personal:fake-life",
                            services.read_archive_id(self.root)), encoding="utf-8")
        objs = {f"originals/{name}": (name + " original").encode() for name in ("owned", "declared")}
        ids = ["sha256:" + hashlib.sha256(body).hexdigest() for body in objs.values()]
        # This scenario starts with the two external copies only.
        (self.root / "objects/sha256" / ids[0][7:9] / ids[0][7:]).unlink()

        class Storage(restore._MemoryTransport):
            _access_key_id = "SYNTHETICACCESS"
            _secret_access_key = "synthetic-test-only"

            def preservation_binding(self):
                return {"service": "s3", "endpoint_host": "test.r2.cloudflarestorage.com",
                        "bucket": "zettel-kasten-object-storage-adoption-objets", "region": "auto"}

            def head_object(self, *, key, presence_only):
                self.head_calls += 1
                body = self.objects[key]
                return {"presence_state": "present", "present": True, "verification_state": "complete",
                        "size": len(body), "checksum_sha256": hashlib.sha256(body).hexdigest()}

        store = Storage(objs)
        ui = revisions.S2VerificationRevisionsLinksTests()
        ui.root, ui.tmp, ui.outputs = self.root, self.root.parent, []
        connect = ["--endpoint-host", store.preservation_binding()["endpoint_host"],
                   "--bucket", store.preservation_binding()["bucket"], "--access-key-id-ref", "env:WOM_TEST_ACCESS",
                   "--secret-access-key-ref", "env:WOM_TEST_SECRET"]
        with (patch.object(archive_cli, "_object_storage_live_transport_factory", return_value=lambda: store),
              patch.object(windows, "_CtypesTaskDialogNative", return_value=approval_tests._PagedNative()),
              patch.object(broker, "_production_key_provider", return_value=approval_tests._KeyProvider())):
            for oid, role in zip(ids, ("primary_source", "evidence")):
                self.assertTrue(services.index_archive(self.root)["ok"])
                code, result = ui.link(oid, role)
                self.assertEqual(code, 0, result)
            self.assertTrue(services.index_archive(self.root)["ok"])
            flags = ["--verify-migration", *connect]
            code, plan = self.run_command("--dry-run", *flags)
            self.assertEqual(code, 0, plan)
            code, reviewed = self.run_command("--approve", "--reviewed-by", "person:test",
                                               "--expected-manifest-sha256", plan["plan_sha256"], *flags)
            self.assertEqual(code, 0, reviewed)
            code, result = ui.run_cli(*self.apply_args(reviewed["selection_sha256"], connect)[:-2])
            self.assertEqual(code, 0, result)
            self.assertEqual(result["deleted_count"], 2)
            self.assertEqual(list(self.source.iterdir()), [])
            proposal, revision = ui.revision_proposal(revisions.LUNCH, "after-offload")
            ui.revision_write(revisions.LUNCH, proposal, revision,
                              revision_at=(datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat())
            self.assertTrue(services.index_archive(self.root)["ok"])
            edges = ui.edge_plan([revisions.LUNCH], [revisions.FAMILY])
            code, result = ui.run_cli("zettel-edge-batch", str(self.root), "--plan", str(edges),
                                      "--approve", "--reviewed-by", revisions.REVIEWER)
            self.assertEqual(code, 0, result)
            metadata, _ = ui.zet_text(revisions.LUNCH)
            self.assertEqual(metadata["title"], revisions.REVISED_TITLE)
            self.assertEqual({asset["object_id"] for asset in metadata["assets"]}, set(ids))
            self.assertEqual(len(metadata["edges"]), 1)
            linked = {asset["role"]: asset["object_id"] for asset in metadata["assets"]}
            marker = self.root.parent / ".git"
            marker.mkdir()
            opened_oid = linked["evidence"]
            controls = tempfile.TemporaryDirectory()
            self.addCleanup(controls.cleanup)
            private_state = Path(controls.name).resolve()
            with (patch.object(migration_review_control, "_local_state_root", return_value=private_state),
                  patch.object(opening.webbrowser, "open", return_value=True) as browser):
                code, result = ui.run_cli("object-storage-open", str(self.root), "--object-id", opened_oid,
                    "--store-ref", self.store_ref, *connect, "--approve", "--reviewed-by", revisions.REVIEWER)
                browser.assert_called_once()
                self.assertEqual(code, 0, result)
                self.assertTrue(result["remote_bytes_verified"])
                self.assertEqual(result["state"], "browser_opened")
                self.assertTrue(result["receipt_recorded"])
                self.assertFalse(result["signed_url_returned"])
            self.assertFalse((self.root / "profiles/local/remote-open").exists())
            receipts = [path for path in private_state.rglob("*") if path.is_file()]
            self.assertCountEqual([path.name for path in receipts], ["open-intent.bin", "open-result.bin"])
            for receipt in receipts:
                raw = receipt.read_bytes()
                self.assertNotIn(b"X-Amz-", raw)
                self.assertNotIn(opened_oid.encode("ascii"), raw)
            restore_args = ["object-storage-restore", str(self.root), "--only", opened_oid,
                            "--store-ref", self.store_ref, *connect]
            managed = self.root / "objects/sha256"
            before_restore = {path: path.read_bytes() for path in managed.rglob("*") if path.is_file()}
            code, plan = ui.run_cli(*restore_args, "--dry-run")
            self.assertEqual(code, 0, plan)
            code, restored = ui.run_cli(*restore_args, "--approve", "--reviewed-by", revisions.REVIEWER,
                                        "--expected-manifest-sha256", plan["plan_sha256"])
            self.assertEqual(code, 0, restored)
            after_restore = {path: path.read_bytes() for path in managed.rglob("*") if path.is_file()}
            wanted = managed / ids[1][7:9] / ids[1][7:]
            self.assertEqual(after_restore, {**before_restore, wanted: objs["originals/declared"]})
            self.assertEqual((store.get_calls, store.put_calls, store.delete_calls), (1, 0, 0))
            self.assertEqual(list(marker.iterdir()), [])
