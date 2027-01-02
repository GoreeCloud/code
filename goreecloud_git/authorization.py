# SPDX-License-Identifier: GPL-3.0-or-later
"""Approvals that expire, can be revoked and work once (Python 3.11+).

Two private SQLite files, so that different accounts can own them: one with
scan results, one with policies, approvals and dispatches. Nothing here
signs anyone in, scans or publishes. The caller has already authenticated
the person behind each ID, and runs as the account that owns the file.

Approvals.reserve() decides. A revocation saved before it stops the export.
One saved after it comes too late, and revoke() says so: what is public
cannot be taken back.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from enum import Enum
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time

from goreecloud_git.publication import (
    Approval, Candidate, Check, Classification, Decision, Evidence, Policy, evaluate,
)

MAX_APPROVAL_SECONDS = 7 * 24 * 3600
MAX_RESULT_AGE = 24 * 3600

_PERSON = re.compile(r"[a-z0-9][a-z0-9_-]{0,127}")
_CLOCK = "CREATE TABLE IF NOT EXISTS clock (id INTEGER PRIMARY KEY CHECK (id = 1), latest INTEGER NOT NULL);"


class Refused(Exception):
    """Nothing may be sent."""

    def __init__(self, reason: str, decision: Decision | None = None):
        super().__init__(reason)
        self.decision = decision


class Outcome(Enum):
    """What the dispatcher found at the destination afterwards."""

    VERIFIED = "verified"
    NOT_SENT = "not_sent"
    UNCERTAIN = "uncertain"


def _fingerprint(approval: Approval) -> str:
    policy, item = approval.policy, approval.candidate
    exact = [
        policy.repository, policy.revision, policy.classification.name,
        item.repository, item.destination, item.kind.name, item.target, item.manifest_sha256,
    ]
    return hashlib.sha256(json.dumps(exact).encode()).hexdigest()


def _person(value: object) -> str:
    if type(value) is not str or not _PERSON.fullmatch(value):
        raise ValueError("Needs the ID of an authenticated person or service")
    return value


class _Store:
    _schema = ""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self._clock = clock
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        handle = os.open(path, flags, 0o600)
        try:
            found = os.fstat(handle)
        finally:
            os.close(handle)
        if not stat.S_ISREG(found.st_mode) or (os.name == "posix" and found.st_mode & 0o077):
            raise PermissionError("The file must be private to one account")
        self._database = sqlite3.connect(path, timeout=10, isolation_level=None)
        self._database.execute("PRAGMA synchronous = EXTRA")
        self._database.execute("PRAGMA foreign_keys = ON")
        with self._change():
            for statement in (_CLOCK + self._schema).split(";"):
                self._database.execute(statement)

    def close(self) -> None:
        self._database.close()

    @contextmanager
    def _change(self) -> Iterator[int]:
        """One writer at a time. Saves everything or nothing."""
        self._database.execute("BEGIN IMMEDIATE")
        try:
            yield int(self._clock())
        except BaseException:
            self._database.execute("ROLLBACK")
            raise
        self._database.execute("COMMIT")

    def _tick(self, now: int) -> None:
        """A clock that went back could revive an expired approval."""
        row = self._database.execute("SELECT latest FROM clock").fetchone()
        if row and now < row[0]:
            raise Refused("The clock went back")
        self._database.execute(
            "INSERT INTO clock VALUES (1, ?) ON CONFLICT (id) DO UPDATE SET latest = excluded.latest", (now,)
        )


class Results(_Store):
    """Scan results. Only scanners write here."""

    _schema = """
    CREATE TABLE IF NOT EXISTS result (
        id INTEGER PRIMARY KEY AUTOINCREMENT, export TEXT NOT NULL, name TEXT NOT NULL,
        passed INTEGER NOT NULL, scanner TEXT NOT NULL, at INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS result_export ON result (export, name, id)
    """

    def record(self, approval: Approval, check: Check, passed: bool, scanner: str) -> None:
        if type(check) is not Check or type(passed) is not bool:
            raise ValueError("Needs a known check and a plain yes or no")
        _person(scanner)
        with self._change() as now:
            self._tick(now)
            self._database.execute(
                "INSERT INTO result (export, name, passed, scanner, at) VALUES (?, ?, ?, ?, ?)",
                (_fingerprint(approval), check.name, passed, scanner, now),
            )

    def evidence(self, approval: Approval) -> Evidence:
        """Only the newest result of each check counts, and only while fresh."""
        now = int(self._clock())
        rows = self._database.execute(
            "SELECT name, passed, at FROM result WHERE id IN "
            "(SELECT MAX(id) FROM result WHERE export = ? GROUP BY name)",
            (_fingerprint(approval),),
        )
        passed = (Check[name] for name, good, at in rows if good == 1 and 0 <= now - at <= MAX_RESULT_AGE)
        return Evidence(approval, frozenset(passed))


class Approvals(_Store):
    _schema = """
    CREATE TABLE IF NOT EXISTS policy (
        repository TEXT PRIMARY KEY, revision INTEGER NOT NULL, classification TEXT NOT NULL,
        changed_by TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS approval (
        id TEXT PRIMARY KEY, export TEXT NOT NULL, approved_by TEXT NOT NULL,
        created INTEGER NOT NULL, expires INTEGER NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('active', 'revoked', 'used')), revoked_by TEXT);
    CREATE TABLE IF NOT EXISTS dispatch (
        id TEXT PRIMARY KEY, approval TEXT NOT NULL UNIQUE REFERENCES approval (id),
        destination TEXT NOT NULL, target TEXT NOT NULL, manifest_sha256 TEXT NOT NULL,
        started INTEGER NOT NULL, finished INTEGER, finished_by TEXT,
        state TEXT NOT NULL CHECK (state IN ('reserved', 'verified', 'not_sent', 'uncertain')));
    CREATE UNIQUE INDEX IF NOT EXISTS dispatch_open ON dispatch (destination, target)
        WHERE state IN ('reserved', 'uncertain')
    """

    def set_policy(self, policy: Policy, changed_by: str) -> None:
        """Every change needs the next revision, which ends all approvals of the old one."""
        if (
            type(policy) is not Policy
            or type(policy.revision) is not int
            or type(policy.classification) is not Classification
        ):
            raise ValueError("Not a policy")
        _person(policy.repository)
        _person(changed_by)
        with self._change():
            old = self._database.execute(
                "SELECT revision FROM policy WHERE repository = ?", (policy.repository,)
            ).fetchone()
            if policy.revision != (old[0] if old else 0) + 1:
                raise Refused("The policy changed in the meantime")
            self._database.execute(
                "INSERT INTO policy VALUES (?, ?, ?, ?) ON CONFLICT (repository) DO UPDATE SET "
                "revision = excluded.revision, classification = excluded.classification, "
                "changed_by = excluded.changed_by",
                (policy.repository, policy.revision, policy.classification.name, changed_by),
            )

    def policy(self, repository: str) -> Policy | None:
        row = self._database.execute(
            "SELECT revision, classification FROM policy WHERE repository = ?", (repository,)
        ).fetchone()
        return Policy(repository, row[0], Classification[row[1]]) if row else None

    def _current(self, item: Candidate) -> Approval:
        if type(item) is not Candidate:
            raise Refused("Not an export", Decision.INVALID)
        policy = self.policy(item.repository)
        if policy is None:
            raise Refused("The repository has no policy and stays private", Decision.PRIVATE)
        approval = Approval(policy, item)
        decision = evaluate(policy, item, approval)
        if decision is not Decision.UNVERIFIED:
            raise Refused("The policy does not allow this export", decision)
        return approval

    def approve(self, item: Candidate, approved_by: str, seconds: int) -> str:
        """Approve this exact export once, for a limited time. Returns the approval's ID."""
        _person(approved_by)
        if type(seconds) is not int or not 0 < seconds <= MAX_APPROVAL_SECONDS:
            raise ValueError("An approval lasts from one second to seven days")
        name = secrets.token_hex(16)
        with self._change() as now:
            self._tick(now)
            self._database.execute(
                "INSERT INTO approval VALUES (?, ?, ?, ?, ?, 'active', NULL)",
                (name, _fingerprint(self._current(item)), approved_by, now, now + seconds),
            )
        return name

    def revoke(self, approval: str, revoked_by: str) -> bool:
        """True if nothing can be sent any more, False if it came too late."""
        _person(revoked_by)
        with self._change():
            self._database.execute(
                "UPDATE approval SET state = 'revoked', revoked_by = ? WHERE id = ? AND state = 'active'",
                (revoked_by, approval),
            )
            row = self._database.execute("SELECT state FROM approval WHERE id = ?", (approval,)).fetchone()
        if row is None:
            raise LookupError("There is no such approval")
        return row[0] == "revoked"

    def reserve(self, approval: str, item: Candidate, manifest: bytes, results: Results) -> str:
        """Use up the approval and return the ID of the one dispatch it allows.

        Call manifest.confirm() right before this, and send nothing unless
        this returns. Then always call finish().
        """
        with self._change() as now:
            self._tick(now)
            current = self._current(item)
            row = self._database.execute(
                "SELECT export, created, expires, state FROM approval WHERE id = ?", (approval,)
            ).fetchone()
            if (
                row is None
                or row[0] != _fingerprint(current)
                or row[3] != "active"
                or not row[1] <= now < row[2]
            ):
                raise Refused("There is no valid approval for this export", Decision.NOT_APPROVED)
            if type(manifest) is not bytes or hashlib.sha256(manifest).hexdigest() != item.manifest_sha256:
                raise Refused("The manifest is not the approved one", Decision.NOT_APPROVED)
            decision = evaluate(current.policy, item, current, results.evidence(current))
            if decision is not Decision.ELIGIBLE:
                raise Refused("A check is missing, failed or too old", decision)
            name = secrets.token_hex(16)
            self._database.execute("UPDATE approval SET state = 'used' WHERE id = ?", (approval,))
            try:
                self._database.execute(
                    "INSERT INTO dispatch VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, 'reserved')",
                    (name, approval, item.destination, item.target, item.manifest_sha256, now),
                )
            except sqlite3.IntegrityError:
                raise Refused("An earlier export to this target is not settled") from None
        return name

    def finish(self, dispatch: str, outcome: Outcome, finished_by: str) -> None:
        """Save what is really at the destination. Never sends again.

        Uncertain blocks the target until somebody looked and calls this again
        with verified or not sent. So does a dispatcher that stopped halfway.
        """
        _person(finished_by)
        if type(outcome) is not Outcome:
            raise ValueError("Not an outcome")
        with self._change() as now:
            changed = self._database.execute(
                "UPDATE dispatch SET state = ?, finished = ?, finished_by = ? "
                "WHERE id = ? AND state IN ('reserved', 'uncertain')",
                (outcome.value, now, finished_by, dispatch),
            ).rowcount
            if not changed:
                raise LookupError("There is no such open dispatch")

    def unsettled(self) -> list[tuple[str, str, str, str]]:
        """ID, destination, target and state of every dispatch somebody must check."""
        return self._database.execute(
            "SELECT id, destination, target, state FROM dispatch "
            "WHERE state IN ('reserved', 'uncertain') ORDER BY started, id"
        ).fetchall()
