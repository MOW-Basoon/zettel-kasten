"""Migrated external copies and WOM-managed files are distinct physical targets."""
import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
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

    def run_command(self, *mode):
        output = io.StringIO()
        with redirect_stdout(output):
            code = archive_cli.main(["object-storage-offload", str(self.root), "--all-sessions",
                "--store-ref", self.old_ref, "--registered-store-ref", self.store_ref,
                "--migration-root", str(self.source), "--migration-ledger", str(self.ledger),
                "--migration-key-map", str(self.mapping), *mode, "--format", "json"])
        return code, json.loads(output.getvalue())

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

    def test_local_note_link_is_protected_and_durable_objet_ref_is_not(self):
        notes = self.root / "zettels"
        notes.mkdir()
        digest = hashlib.sha256(b"owned original").hexdigest()
        (notes / "sample.md").write_text(
            f"[legacy file](../migration/declared%2Etxt)\nobjet:sha256:{digest}\n", encoding="utf-8")
        code, result = self.run_command("--dry-run")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["migration_folder"]["held_reasons"], {"local_path_dependency": 1})
        self.assertEqual(result["migration_folder"]["awaiting_remote_check_count"], 1)

    def verified_selection(self):
        class Storage:
            reads = []

            def preservation_binding(self):
                return {"service": "s3", "endpoint_host": "test.r2.cloudflarestorage.com",
                        "bucket": "zettel-kasten-object-storage-adoption-objets", "region": "auto"}

            def head_object(self, *, key, presence_only):
                self.reads.append((key, presence_only))
                body = b"owned original" if key == "originals/owned" else b"X" * len(b"declared original")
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
        code, plan = self.run_command("--dry-run", *flags)
        self.assertEqual(code, 0, plan)
        self.assertEqual(store.reads, [])
        code, checked = self.run_command("--approve", "--reviewed-by", "person:test",
            "--expected-manifest-sha256", plan["plan_sha256"], *flags)
        self.assertEqual(code, 0, checked)
        self.assertEqual(checked["migration_folder"]["verified_count"], 1)
        self.assertEqual(checked["migration_folder"]["held_reasons"], {"remote_checksum_mismatch": 1})
        self.assertEqual(sorted(store.reads), [("originals/declared", False), ("originals/owned", False)])
        self.assertEqual(len(list(self.source.iterdir())), 2)
        return checked["selection_sha256"], flags[1:]

    def test_approved_verification_reads_bytes_and_keeps_all_files(self):
        self.verified_selection()

    def apply_args(self, selection, connection):
        return ["object-storage-offload", str(self.root), "--store-ref", self.store_ref, "--apply-migration",
                selection, "--expected-manifest-sha256", selection, "--approve", "--reviewed-by", "person:test",
                *connection, "--format", "json"]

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
        from wom_kit import object_storage_open as opening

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
            with patch.object(opening.webbrowser, "open", return_value=True) as browser:
                code, result = ui.run_cli("object-storage-open", str(self.root), "--object-id", linked["primary_source"],
                    "--store-ref", self.store_ref, *connect, "--approve", "--reviewed-by", revisions.REVIEWER)
                self.assertEqual(code, 0, result)
                self.assertTrue(result["remote_bytes_verified"])
                browser.assert_called_once()
            restore_args = ["object-storage-restore", str(self.root), "--only", linked["evidence"],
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
