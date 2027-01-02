# SPDX-License-Identifier: GPL-3.0-or-later
"""Run with python3 -m unittest -v test_manifest. Every repository here is invented."""

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from goreecloud_git import manifest
from goreecloud_git.manifest import Drift, ManifestError, Selection, build, candidate, confirm
from goreecloud_git.publication import Kind

OBJECT_FORMAT = os.environ.get("TEST_OBJECT_FORMAT", "sha1")


class ManifestTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.repo = self.folder / "repo"
        self.git("init", "-q", "-b", "main", f"--object-format={OBJECT_FORMAT}", str(self.repo), at=self.folder)
        self.first = self.commit({"README.md": "one\n", "lib/a.py": "a = 1\n", "app/b.py": "b = 1\n"})
        self.second = self.commit({"README.md": "two\n"})

    def git(self, *words, at=None, data=None):
        environment = {
            "PATH": os.environ["PATH"], "HOME": str(self.folder), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Ada", "GIT_AUTHOR_EMAIL": "ada@example.org",
            "GIT_COMMITTER_NAME": "Ben", "GIT_COMMITTER_EMAIL": "ben@example.org",
            "GIT_AUTHOR_DATE": "1700000000 +0000", "GIT_COMMITTER_DATE": "1700000000 +0000",
        }
        done = subprocess.run(
            ["git", *words], cwd=at or self.repo, env=environment, input=data, capture_output=True, check=True
        )
        return done.stdout.decode().strip()

    def commit(self, files, message="Change"):
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def commit_tree(self, listing):
        """A tree that Git's own commands would not create from a folder."""
        tree = self.git("mktree", "-z", "--missing", data=listing)
        oid = self.git("commit-tree", tree, "-m", "Made by hand")
        self.git("update-ref", "refs/heads/main", oid)
        return oid

    def branch(self, oid=None, **changes):
        item = Selection(
            "example", "external", Kind.BRANCH, "main",
            "refs/heads/main", oid or self.second, "refs/heads/main",
        )
        return replace(item, **changes)

    def read(self, item, folder=None):
        return json.loads(build(self.repo, item, folder))

    def refused(self, item, error=ManifestError, folder=None):
        with self.assertRaises(error):
            build(self.repo, item, folder)

    def test_same_export_gives_same_bytes(self):
        first = build(self.repo, self.branch())
        self.git("repack", "-a", "-d", "-q")
        self.git("config", "core.quotePath", "false")
        self.assertEqual(first, build(self.repo, self.branch()))
        copy = self.folder / "copy.git"
        self.git("clone", "-q", "--bare", "--no-local", str(self.repo), str(copy))
        self.assertEqual(first, build(copy, self.branch()))
        confirm(self.repo, self.branch(), first)

    def test_lists_every_object_with_its_content(self):
        found = self.read(self.branch())
        listed = set(self.git("rev-list", "--objects", "--no-object-names", "main").split())
        self.assertEqual({entry[0] for entry in found["objects"]}, listed)
        blob = self.git("rev-parse", f"{self.first}:README.md")
        entry = next(entry for entry in found["objects"] if entry[0] == blob)
        self.assertEqual(entry[1:], ["blob", 4, hashlib.sha256(b"one\n").hexdigest()])
        self.assertEqual([name for name, _, _ in found["files"]], ["README.md", "app/b.py", "lib/a.py"])
        self.assertEqual(found["people"], ["Ada <ada@example.org>", "Ben <ben@example.org>"])

    def test_every_choice_changes_the_digest(self):
        base = self.branch()
        self.git("branch", "next")
        digests = {candidate(base, build(self.repo, base)).manifest_sha256}
        changes = [
            {"repository": "other"}, {"destination": "other"}, {"target": "other"},
            {"destination_ref": "refs/heads/next"}, {"source_ref": "refs/heads/next"},
            {"destination_oid": self.first},
        ]
        for change in changes:
            item = replace(base, **change)
            digests.add(candidate(item, build(self.repo, item)).manifest_sha256)
        self.assertEqual(len(digests), len(changes) + 1)

    def test_update_leaves_out_what_is_already_there(self):
        found = self.read(self.branch(destination_oid=self.first))
        kinds = sorted(entry[1] for entry in found["objects"])
        self.assertEqual(kinds, ["blob", "commit", "tree"])
        self.assertEqual(found["destination_oid"], self.first)

    def test_moved_source_is_drift(self):
        item = self.branch()
        approved = build(self.repo, item)
        newest = self.commit({"README.md": "three\n"})
        self.refused(item, Drift)
        with self.assertRaises(Drift):
            confirm(self.repo, self.branch(newest), approved)

    def test_source_that_moves_during_the_read_is_drift(self):
        real, answers = manifest._Repository.resolve, [None, self.first]
        with mock.patch.object(
            manifest._Repository, "resolve", lambda git, ref: answers.pop(0) or real(git, ref)
        ):
            self.refused(self.branch(), Drift)

    def test_never_overwrites_history(self):
        self.git("checkout", "-q", "--orphan", "other")
        other = self.commit({"README.md": "elsewhere\n"})
        self.refused(self.branch(destination_oid=other), Drift)
        self.refused(self.branch(destination_oid="0" * len(self.first)), Drift)
        self.refused(self.branch(destination_oid=self.second))
        self.git("branch", "old", self.first)
        rewind = self.branch(self.first, source_ref="refs/heads/old", destination_oid=self.second)
        self.refused(rewind, Drift)

    def test_tag_and_release(self):
        self.git("tag", "-a", "v1", "-m", "First", self.first)
        oid = self.git("rev-parse", "v1")
        tag = Selection("example", "external", Kind.TAG, "v1", "refs/tags/v1", oid, "refs/tags/v1")
        found = self.read(tag)
        self.assertEqual(found["source_commit"], self.first)
        self.assertIn([oid, "tag"], [entry[:2] for entry in found["objects"]])
        self.assertNotIn(self.second, [entry[0] for entry in found["objects"]])
        self.git("tag", "v2", self.second)
        moved = replace(tag, source_ref="refs/tags/v2", source_oid=self.second)
        self.read(moved)
        self.refused(replace(moved, destination_oid=self.first))
        self.refused(replace(tag, title="No"))

        (self.folder / "app.zip").write_bytes(b"zip")
        release = replace(tag, kind=Kind.RELEASE, title="One", notes="First\nrelease", artifacts=("app.zip",))
        found = self.read(release, self.folder)
        digest = hashlib.sha256(b"zip").hexdigest()
        self.assertEqual(found["artifacts"], [{"name": "app.zip", "sha256": digest, "size": 3}])
        approved = build(self.repo, release, self.folder)
        for change in ({"title": "Two"}, {"notes": "Other"}):
            self.assertNotEqual(approved, build(self.repo, replace(release, **change), self.folder))
        (self.folder / "app.zip").write_bytes(b"zap")
        with self.assertRaises(Drift):
            confirm(self.repo, release, approved, self.folder)
        self.refused(replace(release, title=""), folder=self.folder)

    def test_snapshot_has_no_history(self):
        item = self.branch(kind=Kind.SNAPSHOT, destination_ref=None)
        found = self.read(item)
        self.assertEqual({entry[1] for entry in found["objects"]}, {"blob"})
        self.assertEqual(len(found["objects"]), 3)
        self.assertEqual(found["people"], [])
        old = self.git("rev-parse", f"{self.first}:README.md")
        self.assertNotIn(old, [entry[0] for entry in found["objects"]])

    def test_component_has_only_its_paths(self):
        self.commit({"library/c.py": "c = 1\n"})
        item = self.branch(
            self.git("rev-parse", "main"), kind=Kind.COMPONENT, destination_ref=None, paths=("lib",)
        )
        self.assertEqual([name for name, _, _ in self.read(item)["files"]], ["lib/a.py"])
        self.assertEqual(len(self.read(item)["objects"]), 1)
        for paths in ((), ("missing",), ("lib", "missing"), ("../lib",), ("/lib",), ("lib/",), ("lib", "LIB"), ["lib"]):
            with self.subTest(paths=paths):
                self.refused(replace(item, paths=paths))

    def test_artifact_export_has_no_source(self):
        (self.folder / "tool").write_bytes(b"x")
        item = self.branch(kind=Kind.ARTIFACT, destination_ref=None, artifacts=("tool",))
        found = self.read(item, self.folder)
        self.assertEqual((found["files"], found["objects"], found["people"]), ([], [], []))
        self.refused(item)
        self.refused(replace(item, artifacts=()), folder=self.folder)

    def test_unsafe_artifacts(self):
        (self.folder / "real").write_bytes(b"x")
        (self.folder / "link").symlink_to(self.folder / "real")
        (self.folder / "dir").mkdir()
        os.mkfifo(self.folder / "pipe")
        for name in ("link", "dir", "pipe", "gone", "../real", "/etc/hostname", ".hidden", "a\n", ""):
            with self.subTest(name=name):
                item = self.branch(kind=Kind.ARTIFACT, destination_ref=None, artifacts=(name,))
                self.refused(item, folder=self.folder)

    def test_old_history_is_checked_too(self):
        """Removing a problem from the newest revision does not remove it from the history."""
        pointer = "version https://git-lfs.github.com/spec/v1\noid sha256:" + "a" * 64 + "\nsize 1\n"
        self.commit({"big.bin": pointer})
        (self.repo / "big.bin").unlink()
        clean = self.commit({"README.md": "clean\n"})
        self.refused(self.branch(clean))
        self.read(self.branch(clean, kind=Kind.SNAPSHOT, destination_ref=None))

    def test_unsafe_trees(self):
        blob = self.git("rev-parse", "main:README.md")
        for mode, kind, oid, name in [
            ("160000", "commit", self.first, b"module"),
            ("100644", "blob", blob, b"back\\slash"),
            ("100644", "blob", blob, b"new\nline"),
            ("100644", "blob", blob, "turn\u202earound".encode()),
            ("100644", "blob", blob, "zero\u200bwidth".encode()),
            ("100644", "blob", blob, b"not-utf8-\xff"),
            ("100644", "blob", blob, b".GIT"),
        ]:
            with self.subTest(name=name):
                bad = self.commit_tree(f"{mode} {kind} {oid}\t".encode() + name + b"\0")
                self.refused(self.branch(bad))
                self.refused(self.branch(bad, kind=Kind.SNAPSHOT, destination_ref=None))
                fixed = self.git("commit-tree", "-p", bad, "-m", "Fixed", f"{self.second}^{{tree}}")
                self.git("update-ref", "refs/heads/main", fixed)
                self.refused(self.branch(fixed))

    def test_unusual_mode_in_history(self):
        """A snapshot sends no folder listing, so the odd mode is not in it."""
        blob = self.git("rev-parse", "main:README.md")
        bad = self.commit_tree(f"100664 blob {blob}\todd\0".encode())
        self.refused(self.branch(bad))
        found = self.read(self.branch(bad, kind=Kind.SNAPSHOT, destination_ref=None))
        self.assertEqual(found["files"], [["odd", "100644", blob]])

    def test_names_that_differ_only_in_case(self):
        blob = self.git("rev-parse", "main:README.md")
        listing = b"".join(f"100644 blob {blob}\t{name}\0".encode() for name in ("A", "a"))
        self.refused(self.branch(self.commit_tree(listing)))

    def test_symbolic_links(self):
        for target, allowed in [
            ("README.md", True), ("lib/a.py", True), ("/etc/passwd", False),
            ("../outside", False), ("lib/../../outside", False), ("C:\\data", False), ("..\\up", False),
        ]:
            with self.subTest(target=target):
                link = self.repo / "link"
                link.unlink(missing_ok=True)
                link.symlink_to(target)
                oid = self.commit({"n": target})
                item = self.branch(oid, kind=Kind.SNAPSHOT, destination_ref=None)
                if allowed:
                    self.read(item)
                    self.read(self.branch(oid))
                else:
                    self.refused(item)
                    self.refused(self.branch(oid))

    def test_missing_and_changed_objects(self):
        blob = self.git("rev-parse", "main:lib/a.py")
        path = self.repo / ".git" / "objects" / blob[:2] / blob[2:]
        kept = path.read_bytes()
        path.unlink()
        self.refused(self.branch())
        self.refused(self.branch(kind=Kind.SNAPSHOT, destination_ref=None))
        other = self.git("rev-parse", "main:app/b.py")
        path.write_bytes((path.parent.parent / other[:2] / other[2:]).read_bytes())
        self.refused(self.branch())
        self.refused(self.branch(kind=Kind.SNAPSHOT, destination_ref=None))
        path.unlink()
        path.write_bytes(kept)
        self.read(self.branch())

    def test_incomplete_copies(self):
        self.git("config", "uploadpack.allowFilter", "true")
        for option in ("--depth=1", "--filter=blob:none"):
            with self.subTest(option=option):
                copy = self.folder / option
                self.git("clone", "-q", "--bare", option, f"file://{self.repo}", str(copy))
                with self.assertRaises(ManifestError):
                    build(copy, self.branch())

    def test_replaced_objects_are_ignored(self):
        before = build(self.repo, self.branch())
        self.git("replace", self.second, self.first)
        self.assertEqual(before, build(self.repo, self.branch()))

    def test_does_not_climb_to_another_repository(self):
        inside = self.repo / "lib"
        with self.assertRaises(ManifestError):
            build(inside, self.branch())

    def test_environment_cannot_redirect_git(self):
        other = self.folder / "other.git"
        self.git("init", "-q", "--bare", str(other))
        before = build(self.repo, self.branch())
        hostile = {
            "GIT_DIR": str(other), "GIT_OBJECT_DIRECTORY": str(other / "objects"),
            "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.repositoryformatversion", "GIT_CONFIG_VALUE_0": "9",
        }
        with mock.patch.dict(os.environ, hostile):
            self.assertEqual(before, build(self.repo, self.branch()))

    def test_limits(self):
        for name in ("MAX_OBJECTS", "MAX_OBJECT_BYTES", "MAX_TOTAL_BYTES", "MAX_METADATA_BYTES"):
            with self.subTest(name=name), mock.patch.object(manifest, name, 1):
                self.refused(self.branch())

    def test_invalid_selections(self):
        for change in [
            {"source_ref": "main"}, {"source_ref": "HEAD"}, {"source_ref": "refs/heads/../main"},
            {"source_ref": "refs/heads/-x"}, {"source_ref": "refs/heads/a.lock"},
            {"source_ref": "refs/heads/main\n"}, {"source_ref": "refs/tags/main"}, {"source_ref": None},
            {"source_oid": "main"}, {"source_oid": "a" * 39}, {"source_oid": "--all"},
            {"destination_ref": None}, {"destination_ref": "refs/tags/v1"}, {"destination_ref": "+refs/heads/main"},
            {"destination_oid": "main"}, {"kind": "BRANCH"}, {"artifacts": ("a",)}, {"paths": ("lib",)},
            {"kind": Kind.SNAPSHOT}, {"title": "x"}, {"notes": "x"}, {"title": None},
        ]:
            with self.subTest(change=change):
                self.refused(self.branch(**change))
        for text in ("turn\u202earound", "bell\a", "line\nbreak"):
            self.git("tag", "-f", "v1")
            item = Selection(
                "example", "external", Kind.RELEASE, "v1", "refs/tags/v1", self.second, "refs/tags/v1", title=text
            )
            self.refused(item)
        with self.assertRaises(ManifestError):
            build(self.repo, None)
        with self.assertRaises(ManifestError):
            build(self.folder / "nowhere", self.branch())

    def test_writes_nothing(self):
        def state():
            return {
                str(path): (path.stat().st_mtime_ns, path.stat().st_size)
                for path in self.repo.rglob("*") if path.is_file()
            }
        before = state()
        build(self.repo, self.branch())
        self.assertEqual(before, state())


if __name__ == "__main__":
    unittest.main()
