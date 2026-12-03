"""Feedback 192: real optional pin layout and physical links in a current project."""
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import test_migration_current_git_scope as scope_fixture
from wom_kit import archive_services as services


class LinkedGitScopeTests(scope_fixture.CurrentGitProjectFixture):
    version = "0.4.72"
    mirror_pin = False

    def setUp(self):
        super().setUp()
        self.external = self.project.parent / "external-targets"
        self.external.mkdir()
        self.mirror = self.roots[0]
        self.optional = self.mirror / "installed-version.txt"
        self.legacy = self.project / "installed-version.txt"

    @staticmethod
    def directory_link(link, target):
        link.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)

    def add_links(self, count, group):
        pairs = {}
        for number in range(1, count + 1):
            name = f"entry-{number:02}"
            target = self.external / group / name
            target.mkdir(parents=True)
            (target / "payload.txt").write_bytes(f"{group}/{name}".encode())
            link = self.project / group / name
            self.directory_link(link, target)
            pairs[link] = target
        return pairs

    def approved_verification(self, *, matches=True):
        return self.fixture.remote_review(
            declared_matches=matches, only=self.oid, review_options=self.options())

    def assert_pin_gap(self, path):
        result = self.preview()
        self.assert_held_gap(result, path.relative_to(self.project).as_posix())
        self.assertEqual(result["git_scope_review"]["project_pin"], "unverified", result)

    def test_release_without_mirror_marker_matches_the_official_updater_pin_layout(self):
        self.assertEqual(self.fixture.git(self.mirror, "ls-tree", "--name-only",
                                         "--full-tree", "v" + self.version, "--", self.optional.name), "")
        specs = services.wom_kit_project_update_pin_locations(self.project, self.mirror)
        present = [(role, path.relative_to(self.project).as_posix()) for role, path in specs if path.is_file()]
        self.assertEqual(present, [("project_pin", ".zettel-kasten/installed-version.txt")])
        keys = tuple(role for role, _ in specs)
        self.assertEqual(keys, ("project_pin", "source_mirror_pin", "legacy_project_pin"))
        report = self.preview()["git_scope_review"]
        self.assertEqual((report["project_pin"], report["decision"]), ("verified", "eligible"), report)
        self.assertFalse(os.path.lexists(self.optional))
        self.assertFalse(os.path.lexists(self.legacy))

    def test_present_optional_and_legacy_pins_must_match_and_be_readable(self):
        pin = ("v" + self.version + "\n").encode()
        self.optional.write_bytes(pin)
        self.legacy.write_bytes(pin)
        self.assertEqual(self.preview()["git_scope_review"]["project_pin"], "verified")
        for path in (self.optional, self.legacy):
            with self.subTest(path=path.name, folder=path.parent.name):
                path.write_bytes(b"v0.4.71\n")
                self.assert_pin_gap(path)
                self.assertEqual(path.read_bytes(), b"v0.4.71\n")
                path.write_bytes(pin)
        read = services._wom_kit_read_bounded_real_bytes

        def unreadable(root, path, **kwargs):
            if path == self.optional.resolve():
                return None
            return read(root, path, **kwargs)

        with patch.object(services, "_wom_kit_read_bounded_real_bytes", side_effect=unreadable):
            self.assert_pin_gap(self.optional)

    def test_missing_required_project_pin_and_malformed_optional_pin_are_distinct(self):
        primary = self.project / ".zettel-kasten/installed-version.txt"
        self.optional.write_bytes(b"unrecognized-version\n")
        self.assert_pin_gap(self.optional)
        self.assertEqual(self.optional.read_bytes(), b"unrecognized-version\n")
        self.optional.unlink()
        primary.unlink()
        self.assert_pin_gap(primary)
        self.assertFalse(os.path.lexists(primary))

    def test_linked_optional_pin_is_preserved_and_cannot_authorize_the_copy(self):
        target = self.external / "pin"
        target.write_bytes(("v" + self.version + "\n").encode())
        try:
            self.optional.symlink_to(target)
        except OSError as error:
            if os.name != "nt" or error.winerror != 1314:
                raise
            # Windows without file-symlink privileges still supports a real
            # reparse point at this pin location. POSIX exercises a file symlink.
            self.directory_link(self.optional, self.external)
        self.assert_pin_gap(self.optional)
        self.assertTrue(os.path.lexists(self.optional))
        self.assertEqual(target.read_bytes(), ("v" + self.version + "\n").encode())

    def assert_letter_report(self, report, pairs):
        self.assertEqual((report["project_pin"], report["decision"]), ("verified", "eligible"), report)
        self.assertEqual(report["gaps"], [])
        self.assertEqual(len(report["repositories"]), 3)
        self.assertEqual([wt["path_relation"] for repo in report["repositories"] for wt in repo["worktrees"]],
                         ["disjoint"] * 3)
        labels = {link.relative_to(self.project).as_posix(): target for link, target in pairs.items()}
        self.assertEqual([row["path"] for row in report["aliases"]], sorted(labels))
        for row in report["aliases"]:
            target = labels[row["path"]]
            self.assertEqual((row["kind"], row["relation"], row["status"]),
                             ("directory", "disjoint", "checked"), row)
            self.assertEqual((self.project / row["target"]).resolve(), target.resolve())
            self.assertTrue((self.project / row["path"]).samefile(target))

    def test_22_dependency_and_5_temp_links_outside_project_are_audited_without_writes(self):
        pairs = {**self.add_links(22, "node_modules"), **self.add_links(5, "work-tmp")}
        before = self.snapshot(self.external)
        flags, store = self.fixture.verification_transport(declared_matches=True)
        payloads = {target.resolve() / "payload.txt" for target in pairs.values()}
        opened = []
        original_open = Path.open

        def record_payload_opens(path, *args, **kwargs):
            if path.name == "payload.txt" and path.resolve() in payloads:
                opened.append(path)
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", record_payload_opens):
            result = self.preview(extra=flags)
        self.assertEqual(opened, [])
        self.assert_letter_report(result["git_scope_review"], pairs)
        self.assertTrue(result["plan_sha256"])
        self.assertFalse(result.get("selection_sha256"))
        self.assertEqual(store.reads, [])
        self.assertEqual(list(self.fixture.owner_control_root.iterdir()), [])
        self.assertEqual(self.snapshot(self.external), before)
        self.assertFalse(os.path.lexists(self.optional))
        self.assertEqual(self.copy.read_bytes(), b"declared original")

    @unittest.skipUnless(os.name == "nt", "uses Windows handle-bound file removal")
    def test_27_links_survive_exact_approval_and_only_verified_external_copy_is_removed(self):
        pairs = {**self.add_links(22, "node_modules"), **self.add_links(5, "work-tmp")}
        before = self.snapshot(self.external)
        other = self.copy.with_name("another-physical-copy.txt")
        other.write_bytes(self.copy.read_bytes())
        services.index_archive(self.fixture.root)
        checked, connection, store = self.approved_verification()
        self.assert_letter_report(checked["git_scope_review"], pairs)
        folder = checked["migration_folder"]
        self.assertEqual((folder["remote_verified_count"], folder["verified_count"], folder["held_count"]),
                         (1, 1, 0))
        self.assertEqual(folder["verified_bytes"], len(b"declared original"))
        self.assertEqual(checked["managed_folder"]["separate_copy_count"], 0)
        self.assertTrue(checked["selection_sha256"])
        self.assertEqual(set(store.reads), {("originals/declared", False)})
        self.assertEqual(self.copy.read_bytes(), other.read_bytes())
        result = self.fixture.apply_review(checked, connection)
        self.assertEqual(result.get("deleted_count"), 1, result)
        self.assertEqual(result["local_bytes_freed"], len(b"declared original"))
        self.assertFalse(self.copy.exists())
        self.assertEqual(other.read_bytes(), b"declared original")
        self.assertEqual(self.snapshot(self.external), before)
        for link, target in pairs.items():
            self.assertTrue(link.samefile(target))
        self.assertEqual(list(self.marker.iterdir()), [])
        self.assertFalse(os.path.lexists(self.optional))

    def test_directory_link_to_source_that_contains_selected_file_is_held(self):
        link = self.project / "work-tmp/current-originals"
        self.directory_link(link, self.copy.parent)
        checked, _, _ = self.approved_verification()
        self.assert_held_gap(checked, link.relative_to(self.project).as_posix())
        row, = (item for item in checked["git_scope_review"]["aliases"] if item["path"].endswith(link.name))
        self.assertEqual((row["relation"], row["status"]), ("contains_copy", "held"))
        self.assertEqual(checked["migration_folder"]["remote_verified_count"], 1)
        self.assertEqual(checked["migration_folder"]["verified_count"], 0)
        self.assertTrue((link / self.copy.name).samefile(self.copy))

    def test_broken_directory_link_reports_the_unresolved_item_and_keeps_copy(self):
        link, target = next(iter(self.add_links(1, "work-tmp").items()))
        moved = target.rename(target.with_name("detached"))
        checked, _, _ = self.approved_verification()
        self.assert_held_gap(checked, link.relative_to(self.project).as_posix())
        row, = checked["git_scope_review"]["aliases"]
        self.assertEqual((row["relation"], row["status"]), ("unresolved", "held"))
        self.assertTrue(row["reason"])
        self.assertEqual(checked["migration_folder"]["remote_verified_count"], 1)
        self.assertEqual(checked["migration_folder"]["verified_count"], 0)
        self.assertTrue(os.path.lexists(link))
        self.assertTrue((moved / "payload.txt").is_file())

    def test_inaccessible_directory_under_external_link_is_held(self):
        link, target = next(iter(self.add_links(1, "node_modules").items()))
        denied = target / "inaccessible"
        denied.mkdir()
        scandir = os.scandir
        attempted = []

        def deny_one(path, *args, **kwargs):
            if isinstance(path, (str, Path)) and Path(path) == denied.resolve():
                attempted.append(path)
                raise PermissionError("synthetic access denied")
            return scandir(path, *args, **kwargs)

        with patch.object(os, "scandir", deny_one):
            result = self.preview()
        self.assertTrue(attempted)
        self.assert_held_gap(result, link.relative_to(self.project).as_posix())
        self.assertTrue(link.samefile(target))

    def test_nested_file_alias_in_external_target_keeps_the_same_physical_file(self):
        link, target = next(iter(self.add_links(1, "node_modules").items()))
        alias = target / "nested-source.bin"
        try:
            alias.symlink_to(self.copy)
        except OSError as error:
            if os.name != "nt" or error.winerror != 1314:
                raise
            os.link(self.copy, alias)
        self.assertTrue((link / alias.name).samefile(self.copy))
        result = self.preview()
        self.assertEqual(result["git_scope_review"]["decision"], "held", result)
        self.assertFalse(result.get("selection_sha256"))
        self.assertEqual(alias.read_bytes(), b"declared original")
        self.assertEqual(self.copy.read_bytes(), b"declared original")

    def test_direct_file_symlink_distinguishes_disjoint_file_from_same_physical_copy(self):
        alias = self.project / "direct-copy-link.bin"
        external_file = self.external / "other-file.bin"
        external_file.write_bytes(self.copy.read_bytes())
        try:
            alias.symlink_to(external_file)
        except OSError as error:
            if os.name == "nt" and error.winerror == 1314:
                self.skipTest("file symlinks require an enabled Windows Developer Mode or symlink privilege")
            raise
        distinct = self.preview()["git_scope_review"]
        self.assertEqual(distinct["decision"], "eligible", distinct)
        row, = distinct["aliases"]
        self.assertEqual((row["kind"], row["relation"], row["status"]), ("file", "disjoint", "checked"))
        self.assertFalse(alias.samefile(self.copy))
        alias.unlink()
        alias.symlink_to(self.copy)
        result = self.preview()
        self.assert_held_gap(result, alias.name)
        row, = result["git_scope_review"]["aliases"]
        self.assertEqual((row["path"], row["kind"], row["relation"], row["status"]),
                         (alias.name, "file", "same_file", "held"))
        self.assertTrue(alias.samefile(self.copy))
        self.assertEqual(alias.read_bytes(), b"declared original")
        self.assertEqual(external_file.read_bytes(), b"declared original")

    def test_git_ownership_reached_through_external_link_cannot_clear_tracked_file(self):
        _, target = next(iter(self.add_links(1, "node_modules").items()))
        repo = target / "discovered-history"
        repo.mkdir()
        self.fixture.git(repo, "init", "-q")
        self.fixture.git(repo, "config", "core.worktree", str(self.project.resolve()))
        command = ("--git-dir", str((repo / ".git").resolve()), "--work-tree", str(self.project.resolve()))
        relative = self.copy.relative_to(self.project).as_posix()
        self.fixture.git(self.project, *command, "add", "--", relative)
        self.assertEqual(self.fixture.git(self.project, *command, "ls-files", "--", relative), relative)
        checked, _, _ = self.approved_verification()
        self.assertEqual(checked["git_scope_review"]["decision"], "held")
        self.assertTrue(checked["git_scope_review"]["gaps"])
        self.assertEqual(checked["migration_folder"]["remote_verified_count"], 1)
        self.assertEqual(checked["migration_folder"]["verified_count"], 0)
        self.assertFalse(checked.get("selection_sha256"))
        self.assertEqual(self.copy.read_bytes(), b"declared original")

    def test_remote_mismatch_still_blocks_after_pin_and_link_evidence_are_verified(self):
        self.add_links(1, "work-tmp")
        checked, _, _ = self.approved_verification(matches=False)
        self.assertEqual(checked["git_scope_review"]["decision"], "eligible")
        folder = checked["migration_folder"]
        self.assertEqual(folder["remote_outcomes"], {"checksum_mismatch": 1})
        self.assertEqual(folder["verified_count"], 0)
        self.assertFalse(checked.get("selection_sha256"))
        self.assertEqual(self.copy.read_bytes(), b"declared original")

    @unittest.skipUnless(os.name == "nt", "uses Windows current-user approval storage")
    def test_even_a_safe_link_retarget_invalidates_the_previous_cleanup_approval(self):
        link, first = next(iter(self.add_links(1, "work-tmp").items()))
        second = self.external / "other-disjoint-target"
        second.mkdir()
        services.index_archive(self.fixture.root)
        checked, connection, _ = self.approved_verification()
        self.assertEqual(checked["migration_folder"]["verified_count"], 1, checked)
        self.assertTrue(link.samefile(first))
        link.rmdir()
        self.directory_link(link, second)
        self.assertEqual(self.preview()["git_scope_review"]["decision"], "eligible")
        result = self.fixture.apply_review(checked, connection)
        self.assertEqual(result.get("deleted_count", 0), 0, result)
        self.assertEqual(self.copy.read_bytes(), b"declared original")
        self.assertTrue(link.samefile(second))
        self.assertTrue((first / "payload.txt").is_file())

    @unittest.skipUnless(os.name == "nt", "uses Windows handle-bound file removal")
    def test_link_target_change_during_pending_native_delete_preserves_the_approved_copy(self):
        from wom_kit import legacy_cleanup_bound_delete as bound

        link, target = next(iter(self.add_links(1, "work-tmp").items()))
        services.index_archive(self.fixture.root)
        checked, connection, _ = self.approved_verification()
        self.assertEqual(checked["migration_folder"]["verified_count"], 1, checked)
        digest = bound._windows_digest_handle
        changed = []

        def redirect_link(handle, approved, *, expected_link_count):
            value = digest(handle, approved, expected_link_count=expected_link_count)
            if expected_link_count == 0 and not changed:
                self.assertTrue(link.samefile(target))
                link.rmdir()
                self.directory_link(link, self.copy.parent)
                changed.append(True)
            return value

        with patch.object(bound, "_windows_digest_handle", redirect_link):
            result = self.fixture.apply_review(checked, connection)
        self.assertEqual(changed, [True])
        self.assertEqual(result.get("deleted_count", 0), 0, result)
        self.assertEqual(self.copy.read_bytes(), b"declared original")
        self.assertTrue((link / self.copy.name).samefile(self.copy))
        self.assertTrue((target / "payload.txt").is_file())
