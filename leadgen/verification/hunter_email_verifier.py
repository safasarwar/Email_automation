# Candidate fallback VerificationProvider (leadgen/verification/
# email_verify.py) backed by Hunter's OWN standalone Email Verifier
# endpoint (GET /email-verifier) — 2026-09-06 investigation into whether
# this can replace/complement Abstract API as the fallback for leads whose
# Hunter Domain Search/Email Finder inline result wasn't `valid`.
#
# WHY: this is the SAME already-approved Hunter account/vendor relationship
# already used for Discover/Domain Search/Email Finder (config/
# cost_policy.yaml) — zero new integration surface, zero new vendor trust
# decision, if it turns out to be genuinely usable under the $0 policy.
#
# NOT ENABLED for real use. config/cost_policy.yaml has NO entry for this
# provider as of this task — a deliberate, separate human decision, per
# this task's explicit "do not enable... yet" instruction, regardless of
# what the one real confirmation call in this task found. Constructing this
# class makes no network call by itself; only .verify() does.
#
# Reuses leadgen/sourcing/providers.py's HUNTER_VERIFICATION_STATUS_MAPPING
# and _map_hunter_verification() shape — Hunter's standalone endpoint uses
# the SAME `status` vocabulary as the inline verification bundled into
# Domain Search/Email Finder (valid/accept_all/unknown/invalid, plus two
# more this endpoint can also return: webmail/disposable — see
# leadgen/sourcing/providers.py's own HUNTER_VERIFICATION_STATUS_MAPPING
# comment for why an unmapped raw status already fails safely closed to
# UNKNOWN rather than needing every value enumerated up front).

from __future__ import annotations

from leadgen.common.provider_status import ProviderStatus
from leadgen.sourcing.hunter_client import HunterClient
from leadgen.verification.email_verify import VerificationCallResult


class HunterEmailVerifierProvider:
    """VerificationProvider backed by Hunter's standalone GET /email-verifier.
    See module docstring — NOT wired into any real pipeline run by default."""

    NAME = "hunter_email_verifier"

    def __init__(self, client: HunterClient):
        self.client = client

    def verify(self, email: str) -> VerificationCallResult:
        result = self.client.email_verifier(email)
        if result.status != ProviderStatus.AVAILABLE:
            return VerificationCallResult(
                provider_status=result.status.value,
                reason=result.error_detail or result.error_id,
            )

        data = result.data if isinstance(result.data, dict) else {}
        raw_status = data.get("status")
        if not raw_status:
            # A 200 with no status field is NOT a positive result (CLAUDE.md
            # §12A: never infer verified from HTTP 200 alone).
            return VerificationCallResult(
                provider_status=ProviderStatus.AVAILABLE.value,
                raw_status=None,
                reason="no_status_field_returned",
            )
        return VerificationCallResult(
            provider_status=ProviderStatus.AVAILABLE.value,
            raw_status=raw_status,
            reason=f"hunter_status={raw_status}",
        )
