# CLAUDE.md §12A normalized verification status enum:
# verified, valid, risky, unknown, invalid, disposable, role_based, blocked,
# verification_failed, not_verified.
#
# Provider-specific statuses map into this set explicitly (and must be
# tested) — never inferred implicitly. Only statuses explicitly approved in
# campaign/pipeline config may pass the export gate; "verified" is the only
# one approved by default. A provider outage, rate limit, or uncertain
# result must map to verification_failed/unknown, never to verified.

from __future__ import annotations

from enum import Enum


class VerificationStatus(str, Enum):
    VERIFIED = "verified"
    VALID = "valid"
    RISKY = "risky"
    UNKNOWN = "unknown"
    INVALID = "invalid"
    DISPOSABLE = "disposable"
    ROLE_BASED = "role_based"
    BLOCKED = "blocked"
    VERIFICATION_FAILED = "verification_failed"
    NOT_VERIFIED = "not_verified"


# Only `verified` passes the export gate by default (CLAUDE.md §12A "FINAL
# EXPORT RULE"). Expanding this — e.g. to also approve a provider's `valid`
# — is a deliberate, explicit, tested config change to this one constant,
# never an inference made at call time.
APPROVED_FOR_EXPORT = frozenset({VerificationStatus.VERIFIED})


def map_provider_status(raw_status: str, status_mapping: dict[str, str]) -> VerificationStatus:
    """Maps a provider's own status string to our normalized enum via an
    explicit, human-authored mapping table (CLAUDE.md: "the mapping must be
    explicit and tested"). An unmapped raw status fails closed to UNKNOWN —
    it is never assumed to mean verified."""
    mapped = status_mapping.get(raw_status)
    if mapped is None:
        return VerificationStatus.UNKNOWN
    try:
        return VerificationStatus(mapped)
    except ValueError:
        return VerificationStatus.UNKNOWN


def is_approved_for_export(status: VerificationStatus | str) -> bool:
    if isinstance(status, str):
        try:
            status = VerificationStatus(status)
        except ValueError:
            return False
    return status in APPROVED_FOR_EXPORT
