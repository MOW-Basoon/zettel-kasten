"""Decision, read-only scope report, and exact cleanup for operator feedback 191."""
import hashlib
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import test_migration_offload as migration
from wom_kit import archive_services as services, project_runtime


class CurrentGitProjectFixture(unittest.TestCase):
    version = "0.4.71"
    mirror_pin = True

    def setUp(self):
        self.fixture = migration.MigrationOffloadTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        _, self.marker, self.copy, self.oid = self.fixture.owner_review_fixture(with_outer_repository=False)
        self.project = self.marker.parent
        mirror, _ = self.fixture.pinned_project(self.project, version=self.version, mirror_pin=self.mirror_pin)
        self.roots = [mirror]
        for root in (self.project / "notes", self.project / "tools/importer"):
            root.mkdir(parents=True)
            self.fixture.git(root, "init", "-q")
            (root / "README").write_bytes(b"independent project\n")
            self.fixture.git(root, "add", "--", "README")
            self.fixture.git(root, "commit", "-qm", "independent project")
            self.roots.append(root)
        # This runs from the developer source tree. The fixture has real Git
        # histories, pins and launcher bytes. Release acceptance uses the installed launcher.
        guard = patch.object(project_runtime, "project_write_guard", return_value={"blocked": False})
        guard.start()
        self.addCleanup(guard.stop)

    def options(self, roots=()):
        flags = ["--review-git-copy", str(self.copy)]
        for root in roots:
            flags.extend(["--related-git-worktree", str(root)])
        return flags

    def preview(self, *, roots=(), extra=()):
        code, result = self.fixture.run_command("--dry-run", *self.options(roots), *extra, only=self.oid)
        self.assertEqual(code, 0, result)
        return result

    @staticmethod
    def snapshot(root):
        snapshot = {}
        for path in root.rglob("*"):
            info = path.lstat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
            snapshot[path.relative_to(root).as_posix()] = (info.st_ino, info.st_mtime_ns, digest)
        return snapshot

    def assert_held_gap(self, result, path_fragment):
        report = result["git_scope_review"]
        self.assertEqual(report["decision"], "held", result)
        self.assertTrue(any(path_fragment in gap["path"] and gap["reason"] for gap in report["gaps"]),
                        report)
        self.assertFalse(result.get("selection_sha256"))
        self.assertEqual(self.copy.read_bytes(), b"declared original")
        self.assertEqual(list(self.marker.iterdir()), [])


class CurrentGitScopeTests(CurrentGitProjectFixture):
    def test_reports_three_current_repositories_without_asking_about_history_or_writing(self):
        flags, store = self.fixture.verification_transport(declared_matches=True)
        project_before = self.snapshot(self.project)
        expected = {root.relative_to(self.project).as_posix() for root in self.roots}
        for roots, affirmations in (((), ()), (self.roots, ("--affirm-external-writers-quiescent",))):
            with self.subTest(supplied=len(roots)):
                result = self.preview(roots=roots, extra=[*flags, *affirmations])
                self.assertTrue(result["plan_sha256"])
                self.assertFalse(result.get("selection_sha256"))
                report = result["git_scope_review"]
                self.assertEqual(report["scope"], "current_project_physical_copy")
                self.assertEqual(report["decision"], "eligible", report)
                self.assertEqual(report["gaps"], [])
                self.assertIn("offline_disks_and_historical_git_settings", report["limits"])
                self.assertIn("unregistered_external_repositories", report["limits"])
                self.assertEqual({row["path"] for row in report["repositories"]}, expected)
                worktrees = [wt for row in report["repositories"] for wt in row["worktrees"]]
                self.assertCountEqual([wt["path"] for wt in worktrees], expected)
                for wt in worktrees:
                    self.assertEqual(wt["path_relation"], "disjoint")
                    self.assertEqual((wt["index"], wt["head"]), ("disjoint", "disjoint"))
                self.assertNotIn(str(self.project), json.dumps(report))
                self.assertEqual(store.reads, [])
                self.assertEqual(self.snapshot(self.project), project_before)
                self.assertEqual(list(self.fixture.owner_control_root.iterdir()), [])

    def test_missing_declared_root_never_hides_the_repositories_that_were_checked(self):
        missing = self.project / "unavailable-repository"
        result = self.preview(roots=[*self.roots, missing])
        self.assert_held_gap(result, missing.name)
        self.assertTrue(result["git_scope_review"]["repositories"])
        checked, _, store = self.fixture.remote_review(
            declared_matches=True, only=self.oid, review_options=self.options([*self.roots, missing]))
        self.assert_held_gap(checked, missing.name)
        folder = checked["migration_folder"]
        self.assertEqual((folder["remote_verified_count"], folder["verified_count"], folder["held_count"]),
                         (1, 0, 1))
        self.assertEqual(store.reads, [("originals/declared", False)])
        self.assertEqual(list(self.fixture.owner_control_root.iterdir()), [])

    def test_operator_text_identifies_observed_worktrees_and_missing_path(self):
        absent = self.project / "missing-history"
        code, text = self.fixture.run_command("--dry-run", *self.options([absent]), only=self.oid,
                                              output_format="text")
        self.assertEqual(code, 0, text)
        for root in self.roots:
            self.assertIn(root.relative_to(self.project).as_posix(), text)
        self.assertIn(absent.name, text)
        self.assertIn("index", text.lower())
        self.assertIn("head", text.lower())

    @unittest.skipUnless(os.name == "nt", "Windows short path aliases")
    def test_short_and_long_names_for_one_supplied_worktree_count_once(self):
        import ctypes
        from ctypes import wintypes

        mirror = self.roots[0].resolve()
        get_short_path = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
        get_short_path.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
        get_short_path.restype = wintypes.DWORD
        length = get_short_path(str(mirror), None, 0)
        if not length:
            self.skipTest("Windows short path names are unavailable")
        buffer = ctypes.create_unicode_buffer(length)
        self.assertTrue(0 < get_short_path(str(mirror), buffer, length) < length)
        short = Path(buffer.value)
        if short == mirror:
            self.skipTest("The fixture volume did not assign an 8.3 alias")
        self.assertTrue(short.samefile(mirror))
        report = self.preview(roots=[short, mirror])["git_scope_review"]
        self.assertEqual(report["decision"], "eligible", report)
        self.assertEqual(len(report["repositories"]), 3, report)

    def test_unreadable_discovery_directory_is_reported_with_its_location(self):
        denied = self.project / "unreadable"
        denied.mkdir()
        real_scandir = os.scandir
        inspected = []

        def deny_one(path, *args, **kwargs):
            if isinstance(path, (str, Path)) and Path(path) == denied.resolve():
                inspected.append(True)
                raise PermissionError("synthetic directory inaccessible")
            return real_scandir(path, *args, **kwargs)

        with patch.object(os, "scandir", deny_one):
            result = self.preview(roots=self.roots)
        self.assertTrue(inspected)
        self.assert_held_gap(result, denied.name)

    def test_incomplete_unnominated_nested_gitfile_is_reported_and_kept(self):
        incomplete = self.project / "unknown-copy/.git"
        incomplete.parent.mkdir()
        incomplete.write_bytes(b"gitdir: ../missing-private-gitdir\n")
        result = self.preview()
        self.assert_held_gap(result, incomplete.parent.name)
        self.assertEqual(incomplete.read_bytes(), b"gitdir: ../missing-private-gitdir\n")

    def test_two_enclosing_empty_markers_do_not_identify_one_unambiguous_project(self):
        outer_marker = self.project.parent / ".git"
        outer_marker.mkdir()
        result = self.preview()
        report = result["git_scope_review"]
        self.assertEqual(report["decision"], "held", report)
        self.assertTrue(any(gap["path"] and gap["reason"] for gap in report["gaps"]), report)
        self.assertFalse(result.get("selection_sha256"))
        self.assertEqual(self.copy.read_bytes(), b"declared original")
        self.assertEqual(list(outer_marker.iterdir()), [])
        self.assertEqual(list(self.marker.iterdir()), [])

    def test_missing_native_git_registration_blocks_even_if_caller_lists_only_good_roots(self):
        missing = self.project / "missing-maintenance-worktree"
        config = self.fixture.git_home / ".gitconfig"
        config.write_bytes(('[maintenance]\n\trepo = "' + missing.resolve().as_posix() + '"\n').encode("utf-8"))
        result = self.preview(roots=self.roots)
        self.assert_held_gap(result, missing.name)

    def test_registered_external_scalar_worktree_is_checked_without_revealing_private_absolute_path(self):
        registered = self.project.parent / "scalar-root"
        registered.mkdir()
        self.fixture.git(registered, "init", "-q")
        (registered / "registered.txt").write_bytes(b"registered checkout")
        self.fixture.git(registered, "add", "--", "registered.txt")
        self.fixture.git(registered, "commit", "-qm", "registered worktree")
        (self.fixture.git_home / ".gitconfig").write_bytes(
            ('[scalar]\n\trepo = "' + registered.resolve().as_posix() + '"\n').encode("utf-8"))
        report = self.preview()["git_scope_review"]
        self.assertEqual(report["decision"], "eligible", report)
        self.assertEqual(len(report["repositories"]), 4, report)
        for repository in report["repositories"]:
            self.assertFalse(Path(repository["path"]).is_absolute())
            self.assertTrue(all(not Path(wt["path"]).is_absolute() for wt in repository["worktrees"]))

    def test_reports_live_and_then_missing_registered_linked_worktree_by_its_own_path(self):
        main = self.roots[1]
        linked = self.project.parent / "registered-linked-checkout"
        self.fixture.git(main, "worktree", "add", "-q", "--detach", str(linked.resolve()))
        report = self.preview()["git_scope_review"]
        self.assertEqual(report["decision"], "eligible", report)
        self.assertEqual(len(report["repositories"]), 3)
        repository, = (repo for repo in report["repositories"] if repo["path"] == "notes")
        linked_row, = (wt for wt in repository["worktrees"] if linked.name in wt["path"])
        self.assertEqual((linked_row["path_relation"], linked_row["index"], linked_row["head"]),
                         ("disjoint", "disjoint", "disjoint"))
        linked.rename(linked.with_name("detached-from-registration"))
        result = self.preview()
        self.assert_held_gap(result, linked.name)

    def test_automatic_discovery_cannot_skip_a_repo_with_redirected_worktree_tracking_the_copy(self):
        discovered = self.roots[-1]
        self.fixture.git(discovered, "config", "core.worktree", str(self.project.resolve()))
        command = ("--git-dir", str((discovered / ".git").resolve()), "--work-tree", str(self.project.resolve()))
        relative = self.copy.relative_to(self.project).as_posix()
        self.fixture.git(self.project, *command, "add", "--", relative)
        self.assertEqual(self.fixture.git(self.project, *command, "ls-files", "--", relative), relative)
        result = self.preview()
        self.assertEqual(result["git_scope_review"]["decision"], "held", result)
        self.assertFalse(result.get("selection_sha256"))
        self.assertEqual(self.copy.read_bytes(), b"declared original")

    def test_present_index_and_head_are_reported_separately_for_the_exact_physical_copy(self):
        outer = self.project.parent
        relative = self.copy.relative_to(outer).as_posix()
        git = self.fixture.git
        git(outer, "init", "-q")
        git(outer, "commit", "-qm", "root", "--allow-empty")
        git(outer, "add", "--", relative)
        for expected_index, expected_head in (("tracked", "not_tracked"), ("not_tracked", "tracked")):
            with self.subTest(index=expected_index):
                report = self.preview()["git_scope_review"]
                self.assertEqual(report["decision"], "held", report)
                covering = [wt for repo in report["repositories"] for wt in repo["worktrees"]
                            if wt["path_relation"] == "covers_copy"]
                self.assertEqual([(wt["index"], wt["head"]) for wt in covering],
                                 [(expected_index, expected_head)])
                self.assertEqual(self.copy.read_bytes(), b"declared original")
            if expected_index == "tracked":
                git(outer, "commit", "-qm", "track historical copy")
                git(outer, "rm", "--cached", "--", relative)

    def test_same_name_in_disjoint_project_does_not_make_the_migration_copy_tracked(self):
        other = self.roots[-1] / self.copy.name
        other.write_bytes(b"an unrelated tracked document")
        self.fixture.git(self.roots[-1], "add", "--", other.name)
        self.fixture.git(self.roots[-1], "commit", "-qm", "independent same-name file")
        report = self.preview()["git_scope_review"]
        self.assertEqual(report["decision"], "eligible", report)
        self.assertEqual(other.read_bytes(), b"an unrelated tracked document")

    def test_newly_discovered_repository_invalidates_remote_plan_before_network_access(self):
        flags, store = self.fixture.verification_transport(declared_matches=True)
        plan = self.preview(extra=flags)
        new_root = self.project / "new-worktree"
        new_root.mkdir()
        self.fixture.git(new_root, "init", "-q")
        self.fixture.git(new_root, "commit", "-qm", "new history", "--allow-empty")
        code, result = self.fixture.run_command(
            "--approve", "--reviewed-by", "person:test", "--expected-manifest-sha256", plan["plan_sha256"],
            *flags, *self.options(), only=self.oid)
        self.assertNotEqual(code, 0, result)
        self.assertFalse(result.get("selection_sha256"))
        self.assertEqual(store.reads, [])
        self.assertEqual(self.copy.read_bytes(), b"declared original")

    def test_current_git_eligibility_cannot_override_a_same_size_remote_mismatch(self):
        checked, _, _ = self.fixture.remote_review(only=self.oid, review_options=self.options())
        folder = checked["migration_folder"]
        self.assertEqual(folder["remote_outcomes"], {"checksum_mismatch": 1})
        self.assertEqual(folder["verified_count"], 0)
        self.assertEqual(folder["verified_bytes"], 0)
        self.assertFalse(checked.get("selection_sha256"))
        self.assertEqual(self.copy.read_bytes(), b"declared original")

    @unittest.skipUnless(os.name == "nt", "uses Windows exact cleanup and current-user controls")
    def test_current_evidence_promotes_one_verified_path_and_distinct_approval_preserves_duplicate(self):
        duplicate = self.copy.with_name("byte-identical.txt")
        duplicate.write_bytes(self.copy.read_bytes())
        services.index_archive(self.fixture.root)
        checked, connection, store = self.fixture.remote_review(
            declared_matches=True, only=self.oid, review_options=self.options(self.roots))
        folder = checked["migration_folder"]
        self.assertEqual((folder["remote_verified_count"], folder["verified_count"], folder["held_count"]),
                         (1, 1, 0))
        self.assertEqual(folder["verified_bytes"], len(b"declared original"))
        self.assertEqual(checked["git_scope_review"]["decision"], "eligible")
        self.assertTrue(checked["selection_sha256"])
        self.assertEqual(set(store.reads), {("originals/declared", False)})
        self.assertEqual(self.copy.read_bytes(), duplicate.read_bytes())
        result = self.fixture.apply_review(checked, connection)
        self.assertEqual(result.get("deleted_count"), 1, result)
        self.assertEqual(result["local_bytes_freed"], len(b"declared original"))
        self.assertFalse(self.copy.exists())
        self.assertEqual(duplicate.read_bytes(), b"declared original")
        self.assertEqual(list(self.marker.iterdir()), [])

    @unittest.skipUnless(os.name == "nt", "uses Windows exact cleanup and current-user controls")
    def test_stale_current_evidence_selection_stops_after_new_covering_repository_stages_copy(self):
        services.index_archive(self.fixture.root)
        checked, connection, _ = self.fixture.remote_review(
            declared_matches=True, only=self.oid, review_options=self.options())
        self.assertEqual(checked["migration_folder"]["verified_count"], 1)
        outer = self.project.parent
        self.fixture.git(outer, "init", "-q")
        self.fixture.git(outer, "add", "--", self.copy.relative_to(outer).as_posix())
        result = self.fixture.apply_review(checked, connection)
        self.assertEqual(result.get("deleted_count", 0), 0, result)
        self.assertEqual(self.copy.read_bytes(), b"declared original")
        self.assertEqual(list(self.marker.iterdir()), [])
