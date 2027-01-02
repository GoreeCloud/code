# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline publication preflight for GoreeCloud Git (Python 3.11+).

The trusted caller supplies current policy, active approvals and scanner
results from independent stores. Never deserialize those from a repository
or a publication request. Eligibility is advisory and performs no transfer.
Recheck current authorization and manifest bytes immediately before dispatch.
"""

from dataclasses import dataclass
from enum import Enum, auto
import re


class Classification(Enum):
    PRIVATE = auto()
    RESTRICTED = auto()
    PUBLIC_RELEASE = auto()
    PUBLIC_MIRROR = auto()


class Kind(Enum):
    COMPONENT = auto()
    SNAPSHOT = auto()
    ARTIFACT = auto()
    RELEASE = auto()
    BRANCH = auto()
    TAG = auto()


class Check(Enum):
    SOURCE = auto()
    HISTORY = auto()
    SECRETS = auto()
    METADATA = auto()
    LICENSES = auto()
    DEPENDENCIES = auto()
    ARTIFACTS = auto()
    TESTS = auto()
    SECURITY = auto()


class Decision(Enum):
    def __bool__(self) -> bool:
        raise TypeError("Compare explicitly with Decision.ELIGIBLE")

    INVALID = auto()
    PRIVATE = auto()
    OUT_OF_SCOPE = auto()
    NOT_APPROVED = auto()
    UNVERIFIED = auto()
    ELIGIBLE = auto()


@dataclass(frozen=True, slots=True)
class Policy:
    repository: str
    revision: int
    classification: Classification = Classification.PRIVATE


@dataclass(frozen=True, slots=True)
class Candidate:
    """Opaque registry IDs, never raw URLs, paths or Git ref expressions.

    The manifest must pin source revision, exported history, file bytes,
    metadata, artifact digests and resolved destination including any ref.
    """

    repository: str
    destination: str
    kind: Kind
    target: str
    manifest_sha256: str


@dataclass(frozen=True, slots=True)
class Approval:
    policy: Policy
    candidate: Candidate


@dataclass(frozen=True, slots=True)
class Evidence:
    approval: Approval
    passed: frozenset[Check]


_SCOPE = {
    Classification.RESTRICTED: (Kind.COMPONENT,),
    Classification.PUBLIC_RELEASE: (Kind.RELEASE, Kind.SNAPSHOT, Kind.ARTIFACT),
    Classification.PUBLIC_MIRROR: (Kind.BRANCH, Kind.TAG, Kind.RELEASE),
}
_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,127}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _valid(policy: Policy, item: Candidate) -> bool:
    return (
        type(policy) is Policy
        and type(policy.classification) is Classification
        and type(policy.revision) is int
        and policy.revision > 0
        and type(item) is Candidate
        and type(item.kind) is Kind
        and all(
            type(value) is str and _ID.fullmatch(value)
            for value in (policy.repository, item.repository, item.destination, item.target)
        )
        and policy.repository == item.repository
        and type(item.manifest_sha256) is str
        and _DIGEST.fullmatch(item.manifest_sha256) is not None
    )


def _matches(grant: Approval | None, policy: Policy, item: Candidate) -> bool:
    return (
        type(grant) is Approval
        and _valid(grant.policy, grant.candidate)
        and grant.policy == policy
        and grant.candidate == item
    )


def evaluate(
    policy: Policy,
    item: Candidate,
    approval: Approval | None = None,
    evidence: Evidence | None = None,
) -> Decision:
    """Only an explicit Decision.ELIGIBLE passes this stage.

    A missing, failed, stale or indeterminate check must be absent from
    passed. Scanners must also verify absence of inapplicable content.
    """
    if not _valid(policy, item):
        return Decision.INVALID
    if policy.classification is Classification.PRIVATE:
        return Decision.PRIVATE
    if item.kind not in _SCOPE.get(policy.classification, ()):
        return Decision.OUT_OF_SCOPE
    if not _matches(approval, policy, item):
        return Decision.NOT_APPROVED
    if (
        type(evidence) is not Evidence
        or not _matches(evidence.approval, policy, item)
        or type(evidence.passed) is not frozenset
        or evidence.passed != frozenset(Check)
    ):
        return Decision.UNVERIFIED
    return Decision.ELIGIBLE
