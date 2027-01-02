# SPDX-License-Identifier: GPL-3.0-or-later
"""Run with python3 -m unittest -v test_authorization."""

from dataclasses import replace
import hashlib
import os
from pathlib import Path
import tempfile
from threading import Barrier, Thread
import unittest

from goreecloud_git.authorization import (
    MAX_APPROVAL_SECONDS, MAX_RESULT_AGE, Approvals, Outcome, Refused, Results,
)
from goreecloud_git.publication import Approval, Candidate, Check, Classification, Decision, Kind, Policy

MANIFEST = b'{"format":"example"}\n'


class AuthorizationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.now = 1_000_000
        self.approvals = self.open(Approvals)
        self.results = self.open(Results)
        self.policy = Policy("example", 1, Classification.PUBLIC_MIRROR)
        self.item = Candidate("example", "external", Kind.BRANCH, "main", hashlib.sha256(MANIFEST).hexdigest())
        self.approvals.set_policy(self.policy, "owner")
        self.scan()

    def open(self, store):
        opened = store(self.folder / store.__name__, lambda: self.now)
        self.addCleanup(opened.close)
        return opened

    def scan(self, item=None, policy=None):
        for check in Check:
            self.results.record(Approval(policy or self.policy, item or self.item), check, True, "scanner")

    def approve(self, item=None, seconds=3600):
        return self.approvals.approve(item or self.item, "owner", seconds)

    def reserve(self, approval, item=None, manifest=MANIFEST):
        return self.approvals.reserve(approval, item or self.item, manifest, self.results)

    def refused(self, approval, decision=None, **changes):
        with self.assertRaises(Refused) as caught:
            self.reserve(approval, **changes)
        self.assertIs(caught.exception.decision, decision)
        self.assertEqual(self.approvals.unsettled(), [])

    def test_works_once(self):
        approval = self.approve()
        dispatch = self.reserve(approval)
        self.assertEqual(self.approvals.unsettled(), [(dispatch, "external", "main", "reserved")])
        self.approvals.finish(dispatch, Outcome.VERIFIED, "dispatcher")
        self.refused(approval, Decision.NOT_APPROVED)

    def test_revoked_before_and_after(self):
        approval = self.approve()
        self.assertTrue(self.approvals.revoke(approval, "owner"))
        self.assertTrue(self.approvals.revoke(approval, "owner"))
        self.refused(approval, Decision.NOT_APPROVED)
        late = self.approve()
        self.reserve(late)
        self.assertFalse(self.approvals.revoke(late, "owner"))
        with self.assertRaises(LookupError):
            self.approvals.revoke("unknown", "owner")

    def test_expires(self):
        approval = self.approve(seconds=60)
        self.now += 60
        self.refused(approval, Decision.NOT_APPROVED)
        self.reserve(self.approve(seconds=60))

    def test_clock_that_goes_back(self):
        approval = self.approve(seconds=60)
        self.now += 120
        self.approve()
        self.now -= 90
        self.refused(approval)

    def test_bound_to_one_export(self):
        approval = self.approve()
        for change in (
            {"destination": "other"}, {"target": "other"}, {"kind": Kind.TAG}, {"manifest_sha256": "b" * 64},
        ):
            with self.subTest(change=change):
                item = replace(self.item, **change)
                self.scan(item)
                self.refused(approval, Decision.NOT_APPROVED, item=item)
        for manifest in (b"", MANIFEST + b" ", MANIFEST.decode(), None):
            self.refused(approval, Decision.NOT_APPROVED, manifest=manifest)
        self.refused("unknown", Decision.NOT_APPROVED)
        self.refused(None, Decision.NOT_APPROVED)
        self.reserve(approval)

    def test_policy_change_ends_approvals(self):
        approval = self.approve()
        changed = replace(self.policy, revision=2)
        self.approvals.set_policy(changed, "owner")
        self.scan(policy=changed)
        self.refused(approval, Decision.NOT_APPROVED)
        other = self.approve()
        self.approvals.set_policy(Policy("example", 3), "owner")
        self.refused(other, Decision.PRIVATE)

    def test_private_and_unknown_are_never_approved(self):
        self.approvals.set_policy(Policy("example", 2), "owner")
        for item, decision in [
            (self.item, Decision.PRIVATE),
            (replace(self.item, repository="unknown"), Decision.PRIVATE),
            (None, Decision.INVALID),
        ]:
            with self.subTest(item=item), self.assertRaises(Refused) as caught:
                self.approvals.approve(item, "owner", 60)
            self.assertIs(caught.exception.decision, decision)

    def test_kind_outside_the_policy(self):
        with self.assertRaises(Refused) as caught:
            self.approve(replace(self.item, kind=Kind.SNAPSHOT))
        self.assertIs(caught.exception.decision, Decision.OUT_OF_SCOPE)

    def test_policy_needs_the_next_revision(self):
        for revision in (1, 3):
            with self.subTest(revision=revision), self.assertRaises(Refused):
                self.approvals.set_policy(replace(self.policy, revision=revision), "owner")
        for policy in (None, replace(self.policy, revision=True), replace(self.policy, classification="PRIVATE")):
            with self.subTest(policy=policy), self.assertRaises(ValueError):
                self.approvals.set_policy(policy, "owner")
        self.assertEqual(self.approvals.policy("example"), self.policy)

    def test_every_check_must_be_fresh_and_passed(self):
        exact = Approval(self.policy, self.item)
        approval = self.approve()
        for check in Check:
            with self.subTest(check=check):
                self.results.record(exact, check, False, "scanner")
                self.refused(approval, Decision.UNVERIFIED)
                self.results.record(exact, check, True, "scanner")
        self.now += MAX_RESULT_AGE
        approval = self.approve()
        self.now += 1
        self.refused(approval, Decision.UNVERIFIED)
        self.scan()
        self.reserve(approval)

    def test_refusal_does_not_use_up_the_approval(self):
        exact = Approval(self.policy, self.item)
        approval = self.approve()
        self.results.record(exact, Check.SECRETS, False, "scanner")
        self.refused(approval, Decision.UNVERIFIED)
        self.results.record(exact, Check.SECRETS, True, "scanner")
        self.reserve(approval)

    def test_unsettled_dispatch_blocks_the_target(self):
        first = self.reserve(self.approve())
        approval = self.approve()
        for outcome in (None, Outcome.UNCERTAIN):
            if outcome:
                self.approvals.finish(first, outcome, "dispatcher")
            with self.assertRaises(Refused):
                self.reserve(approval)
        self.approvals.finish(first, Outcome.NOT_SENT, "owner")
        self.assertEqual(self.approvals.unsettled(), [])
        with self.assertRaises(LookupError):
            self.approvals.finish(first, Outcome.VERIFIED, "owner")
        self.reserve(approval)

    def test_survives_a_restart(self):
        approval = self.approve()
        dispatch = self.reserve(approval)
        self.approvals.close()
        self.approvals = self.open(Approvals)
        self.assertEqual(self.approvals.unsettled()[0][0], dispatch)
        self.assertFalse(self.approvals.revoke(approval, "owner"))

    def test_only_one_of_many_wins(self):
        approval, count = self.approve(), 8
        barrier, won, lost = Barrier(count), [], []

        def race():
            approvals = Approvals(self.folder / "Approvals", lambda: self.now)
            results = Results(self.folder / "Results", lambda: self.now)
            barrier.wait()
            try:
                won.append(approvals.reserve(approval, self.item, MANIFEST, results))
            except Refused as error:
                lost.append(error)
            finally:
                approvals.close()
                results.close()

        threads = [Thread(target=race) for _ in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual((len(won), len(lost)), (1, count - 1))

    def test_revocation_against_reservation(self):
        """Whoever saves first wins, and both sides agree on who that was."""
        for _ in range(20):
            approval, barrier, told = self.approve(), Barrier(2), {}

            def revoke():
                store = Approvals(self.folder / "Approvals", lambda: self.now)
                barrier.wait()
                told["stopped"] = store.revoke(approval, "owner")
                store.close()

            thread = Thread(target=revoke)
            thread.start()
            barrier.wait()
            try:
                dispatch = self.reserve(approval)
            except Refused:
                dispatch = None
            thread.join()
            self.assertEqual(told["stopped"], dispatch is None)
            if dispatch:
                self.approvals.finish(dispatch, Outcome.NOT_SENT, "dispatcher")

    def test_invalid_callers(self):
        for person in ("", "Owner", "a b", None, "x\n"):
            with self.subTest(person=person):
                with self.assertRaises(ValueError):
                    self.approvals.approve(self.item, person, 60)
                with self.assertRaises(ValueError):
                    self.approvals.revoke("any", person)
        for seconds in (0, -1, MAX_APPROVAL_SECONDS + 1, 1.5, True):
            with self.subTest(seconds=seconds), self.assertRaises(ValueError):
                self.approve(seconds=seconds)
        exact = Approval(self.policy, self.item)
        for check, passed in (("SECRETS", True), (Check.SECRETS, 1), (Check.SECRETS, None)):
            with self.subTest(check=check, passed=passed), self.assertRaises(ValueError):
                self.results.record(exact, check, passed, "scanner")
        with self.assertRaises(ValueError):
            self.approvals.finish("any", "verified", "dispatcher")

    @unittest.skipUnless(os.name == "posix", "File modes need POSIX")
    def test_files_are_private(self):
        path = self.folder / "Approvals"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        path.chmod(0o640)
        with self.assertRaises(PermissionError):
            Approvals(path)
        link = self.folder / "link"
        link.symlink_to(self.folder / "Results")
        with self.assertRaises(OSError):
            Approvals(link)


if __name__ == "__main__":
    unittest.main()
