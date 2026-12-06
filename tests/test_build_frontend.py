"""Isolated command and staging contracts; no package manager is executed."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

from scripts import build_frontend as frontend


class FrontendBuildTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "source"
        self.ui = self.root / "admin/ui"
        self.ui.mkdir(parents=True)
        self.destination = Path(self.temporary.name) / "staging"
        self.npm = "npm.cmd" if os.name == "nt" else "npm"

    def make_dist(self, value="built"):
        dist = self.ui / "dist"
        (dist / "assets").mkdir(parents=True, exist_ok=True)
        for name in ("index.html", "login.html", "join.html"):
            (dist / name).write_text(value, encoding="utf-8")
        (dist / "assets/entry.js").write_bytes(b"export {};\n")
        return dist

    def test_missing_dependencies_install_before_build(self):
        def run(command, **kwargs):
            if command == [self.npm, "run", "build"]:
                self.make_dist()

        with patch.object(frontend.shutil, "which", return_value=self.npm) as which, \
                patch.object(frontend.subprocess, "run", side_effect=run) as execute:
            self.assertEqual(frontend.build_frontend(self.root), self.ui / "dist")
        which.assert_called_once_with(self.npm)
        self.assertEqual(execute.call_args_list, [
            call([self.npm, "ci"], cwd=self.ui, check=True),
            call([self.npm, "run", "build"], cwd=self.ui, check=True),
        ])

    def test_existing_dependencies_still_rebuild_old_output(self):
        (self.ui / "node_modules").mkdir()
        dist = self.make_dist("old")
        with patch.object(frontend.shutil, "which", return_value=self.npm), \
                patch.object(frontend.subprocess, "run",
                             side_effect=lambda *args, **kwargs: self.make_dist("new")) as execute:
            self.assertEqual(frontend.build_frontend(self.root), dist)
        execute.assert_called_once_with([self.npm, "run", "build"], cwd=self.ui, check=True)
        self.assertEqual((dist / "index.html").read_text(encoding="utf-8"), "new")

    def test_missing_npm_does_not_run_commands(self):
        with patch.object(frontend.shutil, "which", return_value=None), \
                patch.object(frontend.subprocess, "run") as execute:
            with self.assertRaisesRegex(RuntimeError, "requires npm"):
                frontend.build_frontend(self.root)
        execute.assert_not_called()

    def test_install_failure_stops_before_build_even_with_old_output(self):
        self.make_dist("old")
        failure = subprocess.CalledProcessError(1, [self.npm, "ci"])
        with patch.object(frontend.shutil, "which", return_value=self.npm), \
                patch.object(frontend.subprocess, "run", side_effect=failure) as execute:
            with self.assertRaises(subprocess.CalledProcessError):
                frontend.build_frontend(self.root)
        execute.assert_called_once_with([self.npm, "ci"], cwd=self.ui, check=True)

    def test_build_failure_does_not_accept_old_output(self):
        (self.ui / "node_modules").mkdir()
        self.make_dist("old")
        failure = subprocess.CalledProcessError(1, [self.npm, "run", "build"])
        with patch.object(frontend.shutil, "which", return_value=self.npm), \
                patch.object(frontend.subprocess, "run", side_effect=failure):
            with self.assertRaises(subprocess.CalledProcessError):
                frontend.build_frontend(self.root)

    def test_success_without_complete_output_is_rejected(self):
        (self.ui / "node_modules").mkdir()
        with patch.object(frontend.shutil, "which", return_value=self.npm), \
                patch.object(frontend.subprocess, "run"):
            with self.assertRaisesRegex(RuntimeError, "Incomplete frontend output"):
                frontend.build_frontend(self.root)

    def test_every_entry_and_assets_directory_is_required(self):
        for name in ("index.html", "login.html", "join.html", "assets"):
            with self.subTest(name=name):
                dist = self.make_dist()
                missing = dist / name
                if missing.is_dir():
                    (missing / "entry.js").unlink()
                    missing.rmdir()
                else:
                    missing.unlink()
                with self.assertRaisesRegex(RuntimeError, "Incomplete frontend output"):
                    frontend.stage_frontend(self.destination, self.root)
                self.assertFalse(self.destination.exists())

    def test_stage_copies_only_the_complete_dist_tree(self):
        dist = self.make_dist()
        (dist / "logos").mkdir()
        (dist / "logos/icon.svg").write_bytes(b"<svg/>")
        (self.ui / "src").mkdir()
        (self.ui / "src/entry.ts").write_text("export {}", encoding="utf-8")
        (self.ui / "package.json").write_text("{}", encoding="utf-8")
        (self.root / "admin/static").mkdir()
        (self.root / "admin/static/legacy.js").write_text("", encoding="utf-8")
        target = frontend.stage_frontend(self.destination, self.root)
        expected = {p.relative_to(dist).as_posix(): p.read_bytes()
                    for p in dist.rglob("*") if p.is_file()}
        actual = {p.relative_to(target).as_posix(): p.read_bytes()
                  for p in target.rglob("*") if p.is_file()}
        self.assertEqual(actual, expected)
        self.assertEqual(target, self.destination / "admin/ui/dist")
        self.assertEqual({p.name for p in target.parent.iterdir()}, {"dist"})
        self.assertFalse((self.destination / "admin/static").exists())

    def test_stage_refuses_to_merge_with_existing_output(self):
        self.make_dist()
        target = self.destination / "admin/ui/dist"
        target.mkdir(parents=True)
        (target / "old.js").write_bytes(b"old")
        with self.assertRaises(FileExistsError):
            frontend.stage_frontend(self.destination, self.root)
        self.assertEqual({p.name for p in target.iterdir()}, {"old.js"})

    def test_stage_propagates_copy_failure(self):
        self.make_dist()
        with patch.object(frontend.shutil, "copytree", side_effect=OSError("copy failed")):
            with self.assertRaisesRegex(OSError, "copy failed"):
                frontend.stage_frontend(self.destination, self.root)
