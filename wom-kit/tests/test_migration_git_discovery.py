import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from wom_kit import migration_git_discovery as discovery


class MigrationGitDiscoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.project = self.base / "project"
        self.archive = self.project / "archive"
        self.archive.mkdir(parents=True)
        self.file = self.project / "migration" / "Original file.bin"
        self.file.parent.mkdir()
        self.file.write_bytes(b"selected")
        (self.project / ".git").mkdir()
        home = self.base / "home"
        home.mkdir()
        for name in ("HOME", "XDG_CONFIG_HOME"):
            previous = os.environ.get(name)
            if previous is None:
                self.addCleanup(os.environ.pop, name, None)
            else:
                self.addCleanup(os.environ.__setitem__, name, previous)
            os.environ[name] = str(home)
        environment = discovery.services.wom_kit_project_update_git_environment()
        environment["GIT_CONFIG_NOSYSTEM"] = "1"
        system_config = patch.object(discovery.services, "wom_kit_project_update_git_environment",
                                     return_value=environment)
        system_config.start()
        self.addCleanup(system_config.stop)

    def git(self, *args):
        subprocess.run(["git", *map(str, args)], cwd=self.base, check=True,
                       env=discovery.services.wom_kit_project_update_git_environment())

    def inspect(self, *related):
        return discovery.discover(self.project, self.archive, self.file, related)

    def test_nested_projects_and_registered_external_enlistment(self):
        source = self.project / ".zettel-kasten" / "source"
        outer = self.project / "one"
        inner = outer / "two"
        registered = self.base / "another worktree"
        enlistment = self.base / "enlistment"
        checkout = enlistment / "src"
        for root in (source, outer, inner, registered, checkout):
            self.git("init", "-q", root)
        self.git("config", "--global", "--add", "maintenance.repo", registered)
        self.git("config", "--global", "--add", "scalar.repo", enlistment)
        roots, admins, gaps = self.inspect()
        self.assertEqual(roots, {source, outer, inner, registered, checkout})
        self.assertEqual(admins, set())
        self.assertEqual(gaps, [])

    def test_separate_admin_does_not_hide_behind_non_git_name(self):
        root = self.project / "ordinary worktree"
        admin = self.project / "hidden history"
        self.git("init", "-q", "--separate-git-dir", admin, root)
        roots, admins, gaps = self.inspect()
        self.assertEqual(roots, {root})
        self.assertEqual(admins, {admin})
        self.assertEqual(gaps, [])

    def test_incomplete_walk_has_an_actionable_gap_and_keeps_candidate(self):
        with patch.object(discovery, "_MAX_ENTRIES", 1):
            _, _, gaps = self.inspect()
        self.assertIn((self.project, "project_entry_limit"), gaps)
        self.assertEqual(self.file.read_bytes(), b"selected")

    def test_missing_registration_never_turns_into_an_empty_success(self):
        missing = self.base / "missing worktree"
        self.git("config", "--global", "--add", "maintenance.repo", missing)
        _, _, gaps = self.inspect()
        self.assertIn((missing, "git_registered_path_unavailable"), gaps)

    def test_disjoint_linked_worktree_is_included_in_discovery(self):
        external = self.base / "external"
        self.git("init", "-q", external)
        link = self.project / "shortcut"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(external), str(link))
        else:
            link.symlink_to(external, target_is_directory=True)
        roots, _, gaps = self.inspect()
        self.assertIn(external, roots)
        self.assertEqual(gaps, [])
