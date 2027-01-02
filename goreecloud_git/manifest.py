# SPDX-License-Identifier: GPL-3.0-or-later
"""Deterministic export manifest for GoreeCloud Git (Python 3.11+, Git 2.45+).

Lists everything that one publication would send, so that an approval and the
scan results can be bound to exactly that. Reads a local repository. Never
writes to it, never uses the network and never publishes.

The manifest names files, people and the source revision. Keep it private.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import unicodedata

from goreecloud_git.publication import Candidate, Kind

FORMAT = "goreecloud-git-export/1"
MAX_OBJECTS = 200_000
MAX_OBJECT_BYTES = 100 * 1024 * 1024
MAX_TOTAL_BYTES = 4 * 1024 * 1024 * 1024
MAX_METADATA_BYTES = 16 * 1024 * 1024
MAX_TEXT = 100_000

_SMALL = 4096
_REF = re.compile(r"refs/(?:heads|tags)/[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*")
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_ARTIFACT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,199}")
_PERSON = re.compile(rb"(?:author|committer|tagger) (.*>)")
_LFS = b"version https://git-lfs.github.com/spec/"
_FILE_MODES = {"100644", "100755", "120000"}


class ManifestError(Exception):
    """The export cannot be described completely, so it must not happen."""


class Drift(ManifestError):
    """The source or the destination is no longer what was selected."""


@dataclass(frozen=True, slots=True)
class Selection:
    """What one publication may contain. Comes from a trusted caller.

    repository, destination and target are the registry IDs of a Candidate.
    destination_oid is what the destination ref holds now, None if it must not
    exist yet. That history is already there and is left out of the export.
    """

    repository: str
    destination: str
    kind: Kind
    target: str
    source_ref: str
    source_oid: str
    destination_ref: str | None = None
    destination_oid: str | None = None
    paths: tuple[str, ...] = ()
    artifacts: tuple[str, ...] = ()
    title: str = ""
    notes: str = ""


_REF_PREFIX = {
    Kind.BRANCH: "refs/heads/",
    Kind.TAG: "refs/tags/",
    Kind.RELEASE: "refs/tags/",
}


def _check_ref(name: object) -> None:
    if (
        type(name) is not str
        or len(name) > 250
        or not _REF.fullmatch(name)
        or ".." in name
        or any(part.endswith((".", ".lock")) for part in name.split("/"))
    ):
        raise ManifestError("A ref needs a full, plain name below refs/heads/ or refs/tags/")


def _check_text(value: object, name: str, extra: str = "") -> None:
    if type(value) is not str or len(value) > MAX_TEXT:
        raise ManifestError(f"The {name} is not usable text")
    if any(_hidden(char) and char not in extra for char in value):
        raise ManifestError(f"The {name} contains hidden characters")


def _check(item: Selection) -> None:
    if type(item) is not Selection or type(item.kind) is not Kind:
        raise ManifestError("Not a selection")
    _check_ref(item.source_ref)
    if type(item.source_oid) is not str or not _OID.fullmatch(item.source_oid):
        raise ManifestError("The source needs a full object ID")

    prefix = _REF_PREFIX.get(item.kind)
    if prefix:
        _check_ref(item.destination_ref)
        if not item.source_ref.startswith(prefix) or not item.destination_ref.startswith(prefix):
            raise ManifestError(f"This kind of export goes from {prefix} to {prefix}")
    elif item.destination_ref is not None:
        raise ManifestError("This kind of export has no destination ref")
    if item.destination_oid is not None:
        if item.kind is not Kind.BRANCH:
            raise ManifestError("Only a branch can be updated. A published tag never moves")
        if type(item.destination_oid) is not str or not _OID.fullmatch(item.destination_oid):
            raise ManifestError("The destination needs a full object ID")

    for name, values in (("paths", item.paths), ("artifacts", item.artifacts)):
        if type(values) is not tuple or not all(type(value) is str for value in values):
            raise ManifestError(f"The {name} must be a tuple of text")
        if len({value.casefold() for value in values}) != len(values):
            raise ManifestError(f"The {name} contain the same name twice")
    if bool(item.paths) != (item.kind is Kind.COMPONENT):
        raise ManifestError("A component needs paths, and nothing else has them")
    for path in item.paths:
        for part in path.split("/"):
            _name(part.encode("utf-8", "surrogatepass"))
    if item.artifacts and item.kind not in (Kind.RELEASE, Kind.ARTIFACT):
        raise ManifestError("This kind of export has no artifacts")
    if item.kind is Kind.ARTIFACT and not item.artifacts:
        raise ManifestError("An artifact export needs at least one artifact")
    if not all(_ARTIFACT.fullmatch(name) for name in item.artifacts):
        raise ManifestError("An artifact needs a plain file name")
    _check_text(item.title, "title")
    _check_text(item.notes, "notes", "\n\t")
    if item.kind is Kind.RELEASE and not item.title:
        raise ManifestError("A release needs a title")
    if item.kind is not Kind.RELEASE and (item.title or item.notes):
        raise ManifestError("Only a release has a title and notes")


def _hidden(char: str) -> bool:
    return unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"}


def _name(raw: bytes) -> str:
    try:
        name = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ManifestError("A file name is not UTF-8") from None
    if (
        name in ("", ".", "..")
        or name.casefold() in (".git", "git~1")
        or "/" in name
        or "\\" in name
        or any(map(_hidden, name))
    ):
        raise ManifestError("A file name is unsafe or contains hidden characters")
    return name


def _check_mode(mode: str) -> None:
    if mode == "160000":
        raise ManifestError("Submodules cannot be exported: their content is not in this repository")
    if mode not in _FILE_MODES:
        raise ManifestError("A file has an unusual mode")


def _check_link(target: bytes) -> None:
    parts = target.decode("utf-8", "replace").replace("\\", "/").split("/")
    if not parts[0] or parts[0].endswith(":") or ".." in parts:
        raise ManifestError("A symbolic link points outside its own folder")


class _Repository:
    def __init__(self, path: Path):
        path = Path(path).absolute()
        inside = path / ".git"
        # An explicit folder stops Git from climbing up to another repository.
        self._command = ["git", f"--git-dir={inside if inside.exists() else path}"]
        self._environment = {
            "PATH": os.environ.get("PATH", os.defpath),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_GRAFT_FILE": os.devnull,
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_ALLOW_PROTOCOL": "none",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
        }
        answer = self.text("rev-parse", "--is-shallow-repository", "--show-object-format").split()
        if len(answer) != 2 or answer[1] not in ("sha1", "sha256"):
            raise ManifestError("Git did not describe this repository")
        if answer[0] != "false":
            raise ManifestError("The repository has only a part of its history")
        self.object_format = answer[1]
        self.oid_bytes = 20 if self.object_format == "sha1" else 32

    def _popen(self, *words: str, **options) -> subprocess.Popen:
        return subprocess.Popen(
            [*self._command, *words],
            env=self._environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            **options,
        )

    def run(self, *words: str) -> tuple[int, bytes]:
        try:
            with self._popen(*words, stdin=subprocess.DEVNULL) as process:
                output = process.stdout.read(MAX_METADATA_BYTES + 1)
                if len(output) > MAX_METADATA_BYTES:
                    process.kill()
                    raise ManifestError("Git returned more than the limit")
        except OSError:
            raise ManifestError("Git could not be started") from None
        return process.returncode, output

    def text(self, *words: str) -> str:
        code, output = self.run(*words)
        if code:
            raise ManifestError("Git could not read the repository completely")
        return output.decode("ascii", "replace")

    def resolve(self, ref: str) -> str | None:
        code, output = self.run("show-ref", "--verify", "--hash", ref)
        return None if code else output.decode("ascii", "replace").strip()

    def commit_of(self, oid: str) -> str:
        return self.text("rev-parse", "--verify", "--quiet", "--end-of-options", f"{oid}^{{commit}}").strip()

    def reachable(self, oid: str, known: str | None) -> list[str]:
        words = ["rev-list", "--objects", "--no-object-names", "--end-of-options", oid]
        found = self.text(*words, *([f"^{known}"] if known else [])).split()
        if len(found) > MAX_OBJECTS:
            raise ManifestError("The export has more objects than the limit")
        return found

    def files(self, commit: str, paths: tuple[str, ...]) -> list[list[str]]:
        code, output = self.run("ls-tree", "-r", "-z", "--full-tree", "--end-of-options", commit)
        if code:
            raise ManifestError("Git could not list the files")
        found, used = [], set()
        for entry in output.split(b"\0")[:-1]:
            head, _, raw = entry.partition(b"\t")
            mode, _, oid = head.decode("ascii").split(" ")
            inside = [p for p in paths if raw == p.encode() or raw.startswith(p.encode() + b"/")]
            if paths and not inside:
                continue
            used.update(inside)
            path = "/".join(_name(part) for part in raw.split(b"/"))
            _check_mode(mode)
            found.append([path, mode, oid])
        if set(paths) - used:
            raise ManifestError("A selected path does not exist")
        if not found:
            raise ManifestError("There are no files to export")
        if len({unicodedata.normalize("NFC", path).casefold() for path, _, _ in found}) != len(found):
            raise ManifestError("Two files differ only in upper and lower case")
        return sorted(found)

    @contextmanager
    def reader(self) -> Iterator["_Reader"]:
        process = self._popen("cat-file", "--batch", stdin=subprocess.PIPE)
        try:
            yield _Reader(process, self.object_format)
        finally:
            process.kill()
            process.stdin.close()
            process.stdout.close()
            process.wait()


class _Reader:
    def __init__(self, process: subprocess.Popen, object_format: str):
        self._process = process
        self._format = object_format

    def read(self, oid: str) -> tuple[str, int, str, bytes]:
        """Type, size, SHA-256 and the content if it is small or no blob."""
        try:
            self._process.stdin.write(oid.encode("ascii") + b"\n")
            self._process.stdin.flush()
        except OSError:
            raise ManifestError("Git stopped early") from None
        head = self._process.stdout.readline(200).decode("ascii", "replace").split()
        if len(head) != 3 or head[0] != oid or not head[2].isdigit():
            raise ManifestError("An object is missing or damaged")
        kind, size = head[1], int(head[2])
        if size > (MAX_OBJECT_BYTES if kind == "blob" else MAX_METADATA_BYTES):
            raise ManifestError("An object is larger than the limit")

        keep = kind != "blob" or size <= _SMALL
        content, left = [], size
        digest = hashlib.sha256()
        name = hashlib.new(self._format, f"{kind} {size}\0".encode(), usedforsecurity=False)
        while left:
            part = self._process.stdout.read(min(left, 1 << 20))
            if not part:
                raise ManifestError("Git stopped early")
            left -= len(part)
            digest.update(part)
            name.update(part)
            if keep:
                content.append(part)
        if self._process.stdout.read(1) != b"\n" or name.hexdigest() != oid:
            raise ManifestError("An object does not match its own ID")
        return kind, size, digest.hexdigest(), b"".join(content)


def _tree_links(content: bytes, oid_bytes: int) -> set[str]:
    """Check every entry of a tree and return the IDs of its symbolic links."""
    links, at = set(), 0
    while at < len(content):
        space = content.find(b" ", at)
        end = content.find(b"\0", space)
        if space < 0 or end < 0 or end + 1 + oid_bytes > len(content):
            raise ManifestError("A folder listing is damaged")
        mode = content[at:space].decode("ascii", "replace")
        _name(content[space + 1 : end])
        at = end + 1 + oid_bytes
        if mode != "40000":
            _check_mode(mode)
        if mode == "120000":
            links.add(content[end + 1 : at].hex())
    return links


def _people(content: bytes) -> set[str]:
    header = content.partition(b"\n\n")[0]
    found = (_PERSON.match(line) for line in header.split(b"\n"))
    return {match[1].decode("utf-8", "backslashreplace") for match in found if match}


def _artifacts(names: tuple[str, ...], folder: Path | None) -> list[dict]:
    if names and folder is None:
        raise ManifestError("The artifacts need a folder")
    found = []
    for name in sorted(names):
        # O_NONBLOCK keeps a named pipe from stopping the check.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        flags |= getattr(os, "O_BINARY", 0)
        try:
            handle = os.open(Path(folder) / name, flags)
        except OSError:
            raise ManifestError("An artifact is missing, unreadable or a link") from None
        try:
            before = os.fstat(handle)
            if not stat.S_ISREG(before.st_mode):
                raise ManifestError("An artifact is not a regular file")
            if before.st_size > MAX_TOTAL_BYTES:
                raise ManifestError("An artifact is larger than the limit")
            with os.fdopen(handle, "rb", closefd=False) as file:
                digest = hashlib.file_digest(file, "sha256").hexdigest()
            after = os.fstat(handle)
        except OSError:
            raise ManifestError("An artifact could not be read") from None
        finally:
            os.close(handle)
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise Drift("An artifact changed while it was read")
        found.append({"name": name, "sha256": digest, "size": before.st_size})
    return found


def build(repository: Path, item: Selection, artifact_folder: Path | None = None) -> bytes:
    """Return the manifest, always the same bytes for the same export."""
    _check(item)
    git = _Repository(repository)
    if git.resolve(item.source_ref) != item.source_oid:
        raise Drift("The source ref no longer holds the selected revision")
    commit = git.commit_of(item.source_oid)
    if item.source_ref.startswith("refs/heads/") and commit != item.source_oid:
        raise ManifestError("A branch must hold a commit")

    known = item.destination_oid
    if known is not None:
        if known == commit:
            raise ManifestError("The destination already has this revision")
        code, _ = git.run("merge-base", "--is-ancestor", known, commit)
        if code:
            raise Drift("The destination has history that the source lacks. It is never overwritten")

    files = [] if item.kind is Kind.ARTIFACT else git.files(commit, item.paths)
    with_history = item.kind in _REF_PREFIX
    wanted = git.reachable(item.source_oid, known) if with_history else [oid for _, _, oid in files]
    links = {oid for _, mode, oid in files if mode == "120000"}

    objects, people, total = [], set(), 0
    with git.reader() as reader:
        for oid in sorted(set(wanted)):
            kind, size, digest, content = reader.read(oid)
            total += size
            if total > MAX_TOTAL_BYTES:
                raise ManifestError("The export is larger than the limit")
            if kind == "tree":
                links |= _tree_links(content, git.oid_bytes)
            elif kind in ("commit", "tag"):
                people |= _people(content)
            elif kind == "blob" and content.startswith(_LFS):
                raise ManifestError("A file is stored outside Git with LFS and cannot be exported yet")
            objects.append([oid, kind, size, digest])
        for oid in sorted(links):
            _check_link(reader.read(oid)[3])

    manifest = {
        "artifacts": _artifacts(item.artifacts, artifact_folder),
        "destination": item.destination,
        "destination_ref": item.destination_ref,
        "destination_oid": item.destination_oid,
        "files": files,
        "format": FORMAT,
        "kind": item.kind.name,
        "notes": item.notes,
        "object_format": git.object_format,
        "objects": objects,
        "people": sorted(people),
        "repository": item.repository,
        "source_commit": commit,
        "source_oid": item.source_oid,
        "source_ref": item.source_ref,
        "target": item.target,
        "title": item.title,
    }
    if git.resolve(item.source_ref) != item.source_oid:
        raise Drift("The source ref moved while it was read")
    return json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"


def candidate(item: Selection, manifest: bytes) -> Candidate:
    """The exact export that an approval and the scan results are bound to."""
    digest = hashlib.sha256(manifest).hexdigest()
    return Candidate(item.repository, item.destination, item.kind, item.target, digest)


def confirm(
    repository: Path, item: Selection, manifest: bytes, artifact_folder: Path | None = None
) -> None:
    """Raise Drift unless the export is still exactly the approved manifest."""
    if build(repository, item, artifact_folder) != manifest:
        raise Drift("The export is no longer what was approved")
