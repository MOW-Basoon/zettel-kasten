"""Formal intake, historical keys and managed bytes in one synthetic archive."""
import hashlib
import io
import json
import os
import shutil
import unittest
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from wom_kit import archive_cli, archive_services as services
import test_migration_offload as migration
import test_v03317_staged_cleanup_evidence as capture


class CapturedCopyTests(unittest.TestCase):
    def setUp(self):
        fixture = migration.MigrationOffloadTests()
        self.addCleanup(fixture.doCleanups)
        # Leave room outside the project for an enclosing worktree. These
        # source tests do not stand in for the installed launcher.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.owner = Path(temp.name).resolve()
        with patch.object(tempfile, "tempdir", str(self.owner)):
            fixture.setUp()
        self.fixture = fixture
        self.root = root = fixture.root
        base = root.parent
        for path in fixture.source.iterdir():
            path.unlink()
        staged = capture.StagedCleanupEvidenceV03317Tests()

        fake_archive = staged._fake_archive

        def setup(_):
            fake = fake_archive(base / "template")
            shutil.copytree(fake, root, dirs_exist_ok=True, ignore=shutil.ignore_patterns(
                "archive.yml", "provider-bindings.yml", "objects", ".gitignore"))
            (root / "objects/manifests/files.jsonl").write_text("", encoding="utf-8")
            config = (fake / "archive.yml").read_text(encoding="utf-8")
            (root / "archive.yml").write_text(config.replace("archive:personal:fake-life",
                services.read_archive_id(root)), encoding="utf-8")
            return root

        with patch.object(staged, "_fake_archive", side_effect=setup):
            staged._apply_fixture(base, derived_bytes=None, include_plain_item=True, batch_id="paired")
        self.file = root / "objects/manifests/files.jsonl"
        self.rows = [json.loads(line) for line in self.file.read_text(encoding="utf-8").splitlines()]
        self.bodies = {}
        self.external, self.staged, self.managed = [], [], []
        mapping, ledger = [], []
        for i, row in enumerate(self.rows):
            digest = row["sha256"]
            key = f"confidential/old-{i}"
            path = root / row["provenance"]["source_staged_path"]
            body = path.read_bytes()
            self.staged.append(path)
            self.managed.append(root / row["logical_key"])
            self.bodies[key] = body
            self.external.append(fixture.source / f"copy{i}.bin")
            self.external[-1].write_bytes(body)
            if not i:
                path.unlink()
            ledger.append({"sha256": digest, "bytes": len(body)})
            mapping.append({"sha256": digest, "remote_key": key})
            row["locations"].append(services.object_storage_upload_evidence_location(
                digest=digest, provider_kind="cloudflare-r2", store_ref=fixture.old_ref, remote_key=key,
                receipt_path="receipts/providers/object-storage-upload-evidence/synthetic.json",
                registered_at="2026-01-01T00:00:00Z"))
        fixture._write(fixture.mapping, mapping)
        fixture._write(fixture.ledger, ledger)
        fixture._write(self.file, self.rows)
        flags, store = fixture.verification_transport()
        self.flags, self.connection, self.store = flags, flags[1:], store
        self.calls = []

        def read(*, key, presence_only=False):
            self.calls.append((key, presence_only))
            body = self.bodies[key]
            return {"present": True, "presence_state": "present", "size": len(body),
                    "verification_state": "complete", "checksum_sha256": hashlib.sha256(body).hexdigest()}

        store.head_object = read
        provider = patch.object(archive_cli, "_object_storage_preservation_transport_factory",
                                return_value=lambda: store)
        provider.start()
        self.addCleanup(provider.stop)
        self.report = base / "review.json"
        self.attachment = root / "zettels" / "zet_20110228_fake_school_record.md"
        template = self.attachment.read_text(encoding="utf-8")
        self.note = template.replace("archive:personal:fake-life", services.read_archive_id(root)).replace(
            "sha256:acc6e73fb84988ecb538dfc0ceb883b88694e469a05172a5aeb0cce8902ce136",
            self.rows[0]["object_id"])
        self.attachment.write_text(self.note, encoding="utf-8")
        indexed = services.index_archive(root)
        self.assertTrue(indexed["ok"], indexed)

    def cli(self, command, *args, expect=0):
        out = io.StringIO()
        with redirect_stdout(out):
            code = archive_cli.main([command, str(self.root), "--format", "json", "--store-ref",
                                     self.fixture.store_ref, *self.connection, *args])
        result = json.loads(out.getvalue())
        self.assertEqual(code, expect, result)
        self.assertNotIn("confidential/", out.getvalue())
        self.assertNotIn(self.external[0].name, out.getvalue())
        return result

    def register(self):
        args = ["object-storage-adopt-existing", "--formal-adoption", "--key-map", str(self.fixture.mapping)]
        plan = self.cli(*args, "--dry-run")
        self.cli(*args, "--approve", "--expected-manifest-sha256", plan["plan_sha256"],
                 "--reviewed-by", "person:test")

    def verify(self):
        code, plan = self.fixture.run_command("--dry-run", *self.flags)
        self.assertEqual(code, 0, plan)
        code, checked = self.fixture.run_command("--approve", *self.flags, "--reviewed-by", "person:test",
            "--expected-manifest-sha256", plan["plan_sha256"])
        self.assertEqual(code, 0, checked)
        self.assertEqual(checked["migration_folder"]["remote_verified_count"], 2, checked)
        self.assertEqual(checked["migration_folder"]["verified_count"], 0)
        self.verified = checked
        self.assertEqual(checked["paired_selection_sha256"], checked["selection_sha256"])
        self.args = ["object-storage-offload", "--apply-migration", checked["selection_sha256"], "--include-managed"]
        return self.cli(*self.args, "--dry-run", "--private-plan-output", str(self.report))

    def apply(self, plan, **kwargs):
        return self.cli(*self.args, "--approve", "--reviewed-by", "person:test",
                        "--expected-manifest-sha256", plan["plan_sha256"], **kwargs)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound delete")
    def test_pair(self):
        self.register()
        plan = self.verify()
        self.assertEqual(plan["planned_copy_count"], 2, plan)
        self.assertEqual(plan["held_reasons"], {"staged_copy_requires_separate_review": 1})
        self.assertTrue(self.report.is_file())
        self.assertFalse(self.staged[0].exists())
        self.assertTrue(self.external[0].exists() and self.managed[0].exists())
        result = self.apply(plan)
        self.assertEqual(result["local_bytes_freed"], 2 * len(self.bodies["confidential/old-0"]))
        self.assertFalse(self.external[0].exists() or self.managed[0].exists())
        self.assertTrue(self.external[1].exists() and self.managed[1].exists() and self.staged[1].exists())
        self.assertEqual(self.attachment.read_text(encoding="utf-8"), self.note)

    def headless(self, *, covering_repository=True):
        from wom_kit import migration_review_control
        self.register()
        self.marker = self.root.parent / ".git"
        self.marker.mkdir()
        self.fixture.git(self.root, "init", "-q")
        self.fixture.git(self.root, "add", "--", ".gitignore", "archive.yml")
        self.fixture.git(self.root, "commit", "-qm", "Archive")
        if covering_repository:
            self.fixture.git(self.owner, "init", "-q")
            self.fixture.git(self.owner, "commit", "--allow-empty", "-qm", "Outer worktree")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.controls = Path(temp.name).resolve()
        store = patch.object(migration_review_control, "_local_state_root", return_value=self.controls)
        store.start()
        self.addCleanup(store.stop)

    @unittest.skipUnless(os.name == "nt", "Windows encrypted pair controls")
    def test_empty_marker_allows_a_verified_pair_but_never_standalone_cleanup(self):
        self.headless()
        plan = self.verify()
        self.assertTrue(self.verified["paired_only"])
        self.assertEqual(plan["planned_copy_count"], 2, plan)
        self.assertEqual(plan["retained_copies"]["staged"]["count"], 1)
        self.assertEqual(plan["retained_copies"]["managed"]["bytes"], self.managed[1].stat().st_size)
        self.assertEqual(plan["retained_copies"]["migration"]["count"], 1)
        self.assertFalse((self.root / "profiles/local/migration-offload").exists())
        encrypted, = self.controls.rglob("paired-selection.bin")
        self.assertNotIn(b"confidential/", encrypted.read_bytes())
        self.cli(*self.args[:-1], "--dry-run", expect=1)
        self.assertTrue(self.external[0].exists())
        self.assertEqual(self.apply(plan)["local_bytes_freed"], plan["planned_local_bytes_freed"])
        self.assertFalse(self.external[0].exists() or self.managed[0].exists())
        self.assertTrue(self.external[1].exists() and self.staged[1].exists() and self.managed[1].exists())
        self.assertEqual(len(list(self.controls.rglob("paired-done.bin"))), 1)
        self.assertEqual(list(self.marker.iterdir()), [])

    @unittest.skipUnless(os.name == "nt", "Windows encrypted pair controls")
    def test_unresolved_git_cannot_be_cleared_by_removing_a_marker_after_review(self):
        self.headless(covering_repository=False)
        plan = self.verify()
        self.assertEqual(plan["planned_copy_count"], 0)
        self.assertEqual(plan["held_reasons"]["migration_git_inventory_unavailable"], 2)
        self.marker.rmdir()
        self.assertEqual(self.cli(*self.args, "--dry-run")["planned_copy_count"], 0)
        self.assertTrue(all(path.exists() for path in self.external + self.managed))

    @unittest.skipUnless(os.name == "nt", "Windows encrypted pair controls")
    def test_pair_selection_binds_current_key_map_and_envelope(self):
        self.headless()
        self.verify()
        before = self.fixture.mapping.read_bytes()
        self.fixture.mapping.write_bytes(before + b" ")
        self.cli(*self.args, "--dry-run", expect=1)
        self.fixture.mapping.write_bytes(before)
        encrypted, = self.controls.rglob("paired-selection.bin")
        encrypted.write_bytes(encrypted.read_bytes()[:-1])
        self.cli(*self.args, "--dry-run", expect=1)
        self.assertTrue(all(path.exists() for path in self.external + self.managed))

    def test_missing_managed_copy_requires_restore_first(self):
        self.register()
        self.managed[0].unlink()
        plan = self.verify()
        self.assertEqual(plan["planned_copy_count"], 0)
        self.assertEqual(plan["held_reasons"]["managed_copy_restore_required"], 1, plan)
        self.assertIn("object-storage-restore", " ".join(plan["next_safe_actions"]))
        self.assertTrue(self.external[0].exists())

    def test_location_size_or_declaration_is_not_restoration_authority(self):
        plan = self.verify()
        self.assertEqual(plan["planned_copy_count"], 0)
        self.assertEqual(plan["held_reasons"], {"registered_location_required": 2})
        self.assertTrue(all(p.exists() for p in self.managed + self.external))

    def test_draft_and_linked_files_are_verified_but_held(self):
        self.register()
        draft = self.root / "inbox" / "pending.md"
        draft.parent.mkdir(exist_ok=True)
        draft.write_text(self.note + "\nobjet:" + self.rows[0]["object_id"], encoding="utf-8")
        plan = self.verify()
        self.assertEqual(plan["planned_copy_count"], 0)
        self.assertEqual(plan["held_reasons"].get("protected_by_draft"), 1, plan)
        self.assertTrue(all(p.exists() for p in self.managed + self.external))

    def test_direct_managed_path_dependency(self):
        self.register()
        path = self.rows[0]["logical_key"].replace("/", "%2F")
        self.attachment.write_text(self.note + f"\n[local](../{path})\n", encoding="utf-8")
        plan = self.verify()
        self.assertEqual(plan["planned_copy_count"], 0)
        self.assertEqual(plan["held_reasons"]["local_path_dependency"], 1)
        direct = self.cli("object-storage-offload", "--dry-run", "--only", self.rows[0]["object_id"], expect=1)
        self.assertEqual(direct["planned_object_count"], 0)
        self.assertEqual(direct["local_path_dependency_count"], 1)

    @unittest.skipUnless(os.name == "nt", "Windows stream retention")
    def test_windows_zone_information_is_preserved(self):
        self.register()
        paths = [self.external[0], self.staged[1]]
        for path in paths:
            Path(str(path) + ":Zone.Identifier").write_bytes(b"synthetic")
        plan = self.verify()
        self.assertEqual(plan["planned_copy_count"], 0)
        self.assertEqual(plan["held_reasons"], {"windows_zone_identifier_requires_preservation": 2})
        for path in paths:
            self.assertEqual(Path(str(path) + ":Zone.Identifier").read_bytes(), b"synthetic")
        self.assertTrue(all(p.exists() for p in self.managed + self.external))

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound delete")
    def test_remote_drift_does_not_discard_either_copy(self):
        self.register()
        plan = self.verify()
        key = "confidential/old-0"
        self.bodies[key] = b"!" * len(self.bodies[key])
        self.calls.clear()
        result = self.apply(plan)
        self.assertEqual(self.calls, [(key, False)])
        self.assertEqual(result["local_bytes_freed"], 0)
        self.assertTrue(all(p.exists() for p in self.managed + self.external))

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound delete")
    def test_new_path_reference_during_remote_read_stops_both_deletions(self):
        self.register()
        plan = self.verify()
        original = self.store.head_object

        def read(**kwargs):
            link = self.rows[0]["logical_key"]
            self.attachment.write_text(self.note + f"\n[local](../{link})\n", encoding="utf-8")
            return original(**kwargs)

        with patch.object(self.store, "head_object", read):
            self.apply(plan, expect=1)
        self.assertTrue(all(p.exists() for p in self.managed + self.external))

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound delete")
    def test_one_approval_for_two_pairs_and_no_replay(self):
        self.register()
        self.staged[1].unlink()
        plan = self.verify()
        self.assertEqual(plan["planned_copy_count"], 4)
        self.assertEqual(plan["fresh_full_read_count"], 2)
        self.assertTrue(plan["private_plan_written"])
        self.calls.clear()
        with patch.object(migration.windows, "_CtypesTaskDialogNative",
                          return_value=migration.approval_tests._PagedNative()) as dialog:
            result = self.apply(plan)
        self.assertEqual(dialog.call_count, 1)
        self.assertEqual(result["migration_copy_count"], 2)
        self.assertEqual(result["local_bytes_freed"], 2 * sum(map(len, self.bodies.values())))
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(all(not path.exists() for path in self.managed + self.external))
        self.calls.clear()
        self.apply(plan, expect=1)
        self.assertEqual(self.calls, [])
