# SPDX-License-Identifier: GPL-3.0-or-later
"""Run with python3 -m unittest -v test_publication."""

from dataclasses import replace
import unittest

from goreecloud_git.publication import (
    Approval, Candidate, Check, Classification, Decision, Evidence, Kind, Policy, evaluate,
)


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.policy = Policy("example", 1, Classification.PUBLIC_MIRROR)
        self.item = Candidate("example", "external", Kind.BRANCH, "main", "a" * 64)
        self.grant = Approval(self.policy, self.item)
        self.proof = Evidence(self.grant, frozenset(Check))

    def with_full_evidence(self, policy, item):
        grant = Approval(policy, item)
        return evaluate(policy, item, grant, Evidence(grant, frozenset(Check)))

    def test_private_default_even_with_approval(self):
        self.assertIs(self.with_full_evidence(Policy("example", 1), self.item), Decision.PRIVATE)

    def test_full_classification_matrix(self):
        expected = {
            Classification.PRIVATE: set(),
            Classification.RESTRICTED: {Kind.COMPONENT},
            Classification.PUBLIC_RELEASE: {Kind.RELEASE, Kind.SNAPSHOT, Kind.ARTIFACT},
            Classification.PUBLIC_MIRROR: {Kind.BRANCH, Kind.TAG, Kind.RELEASE},
        }
        for level in Classification:
            for kind in Kind:
                with self.subTest(level=level, kind=kind):
                    policy = replace(self.policy, classification=level)
                    item = replace(self.item, kind=kind)
                    result = self.with_full_evidence(policy, item)
                    if level is Classification.PRIVATE:
                        self.assertIs(result, Decision.PRIVATE)
                    elif kind in expected[level]:
                        self.assertIs(result, Decision.ELIGIBLE)
                        self.assertIs(evaluate(policy, item), Decision.NOT_APPROVED)
                    else:
                        self.assertIs(result, Decision.OUT_OF_SCOPE)

    def test_revocation_overrides_prior_checks(self):
        self.assertIs(evaluate(self.policy, self.item, None, self.proof), Decision.NOT_APPROVED)
        private = Policy("example", 2)
        self.assertIs(evaluate(private, self.item, self.grant, self.proof), Decision.PRIVATE)

    def test_approval_and_checks_cannot_be_replayed(self):
        changes = [
            (replace(self.policy, revision=2), self.item),
            (replace(self.policy, repository="other"), replace(self.item, repository="other")),
            (self.policy, replace(self.item, destination="other")),
            (self.policy, replace(self.item, kind=Kind.TAG)),
            (self.policy, replace(self.item, target="next")),
            (self.policy, replace(self.item, manifest_sha256="b" * 64)),
        ]
        for policy, item in changes:
            with self.subTest(policy=policy, item=item):
                self.assertIs(evaluate(policy, item, self.grant, self.proof), Decision.NOT_APPROVED)
                fresh = Approval(policy, item)
                self.assertIs(evaluate(policy, item, fresh, self.proof), Decision.UNVERIFIED)

    def test_every_check_is_required(self):
        self.assertIs(evaluate(self.policy, self.item, self.grant), Decision.UNVERIFIED)
        for check in Check:
            with self.subTest(check=check):
                proof = replace(self.proof, passed=self.proof.passed - {check})
                self.assertIs(evaluate(self.policy, self.item, self.grant, proof), Decision.UNVERIFIED)

    def test_invalid_inputs_fail_closed(self):
        for field, value in [
            ("repository", "other"), ("destination", ""), ("destination", "*"),
            ("target", "../main"), ("target", "main\n"), ("target", "a" * 129),
            ("kind", "BRANCH"), ("manifest_sha256", "0" * 63),
            ("manifest_sha256", "g" * 64), ("manifest_sha256", None),
        ]:
            with self.subTest(field=field, value=value):
                item = replace(self.item, **{field: value})
                self.assertIs(self.with_full_evidence(self.policy, item), Decision.INVALID)
        for policy in (None, Policy("example", True), Policy("example", 0),
                       Policy("example", 1, "PUBLIC_MIRROR")):
            self.assertIs(evaluate(policy, self.item), Decision.INVALID)

    def test_malformed_grants_and_results(self):
        invalid = Approval(replace(self.policy, revision=True), self.item)
        self.assertIs(evaluate(self.policy, self.item, invalid, self.proof), Decision.NOT_APPROVED)
        for checks in (set(Check), frozenset({"ok"}), frozenset(Check) | {"other"}):
            proof = replace(self.proof, passed=checks)
            self.assertIs(evaluate(self.policy, self.item, self.grant, proof), Decision.UNVERIFIED)

    def test_no_implicit_boolean_authorization(self):
        for decision in Decision:
            with self.assertRaises(TypeError):
                bool(decision)


if __name__ == "__main__":
    unittest.main()
