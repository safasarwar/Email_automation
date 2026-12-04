# EmailAwesome email-verification FALLBACK provider adapter (2026-09-10) —
# a step in the verification chain (CLAUDE.md §12A):
#   Hunter inline -> Hunter standalone -> Abstract -> EmailAwesome -> local
# Behind the existing VerificationProvider protocol (leadgen/verification/
# email_verify.py) — CLAUDE.md §8: provider-specific code isolated behind
# its own adapter, same shape as abstract_api_verify.py /
# hunter_email_verifier.py / mailveri_verify.py.
#
# CREDENTIAL: EMAILAWESOME_API_KEY (from .env; the real .env also carries
# the lower-case spelling `emailawesome_api_key` — os.environ is
# case-insensitive on Windows, and scripts check both defensively). Never
# hardcoded, never logged.
#
# ================= REQUEST/RESPONSE CONTRACT: CONFIRMED ================
# Confirmed against REAL calls on 2026-09-10 (the first probes from the
# agent sandbox hit an API-Gateway IP deny on the wrong path `/v1/validate`;
# the correct path below works from here and from the client's machine).
# See scripts/run_real_emailawesome_verify_test_20260910.py.
#
# It is an ASYNC, two-step API:
#
#   1. SUBMIT:
#        POST https://api.emailawesome.com/api/validations/email_validation
#        x-api-key: <EMAILAWESOME_API_KEY>
#        Content-Type: application/json
#        body: {"email": "<addr>"}          # `results_callback` is OPTIONAL
#                                             # and omitted (no webhook server)
#        -> HTTP 201, body:
#        {"id": "<uuid>", "status": "PENDING_BILLING",
#         "email_address": "<addr>", "email_address_status": "PENDING",
#         "creation_date": "...", "last_modification_date": "..."}
#
#   2. POLL until done:
#        GET https://api.emailawesome.com/api/validations/email_validation/<id>
#        x-api-key: <EMAILAWESOME_API_KEY>
#        -> HTTP 200, body:
#        {"id": "<uuid>", "status": "COMPLETE",
#         "email_address": "<addr>", "email_address_status": "VALID", ...}
#
#   `status` (JOB state) observed: PENDING_BILLING -> COMPLETE (typically
#   in 5–25s). "PENDING_BILLING" is NOT an error — it resolves to COMPLETE
#   on its own on the free tier (real observation; the 1,000-verification
#   free allowance is active without a card). Any non-terminal job status
#   (PENDING_BILLING / PENDING / PROCESSING / IN_PROGRESS) -> keep polling.
#
#   `email_address_status` (the VERDICT) observed values:
#     VALID    -> our `verified`
#     INVALID  -> our `invalid`   (also returned when EmailAwesome cannot
#                 confirm a mailbox — e.g. gmail.com / microsoft.com block
#                 SMTP callout — so it is conservative / fail-closed, which
#                 §12A wants; real Gmail-hosted prospects may read INVALID
#                 here but the chain tries Hunter + Abstract first)
#     UNKNOWN  -> our `unknown`   (e.g. disposable-domain / uncertain)
#   Defensive entries for RISKY / CATCH_ALL / DISPOSABLE / ROLE are included
#   below (not yet observed) and map to non-`verified` states — ONLY VALID
#   ever becomes `verified`.
#
# QUOTA: free tier is 1,000 verifications (no card). No documented zero-cost
# pre-call "remaining credits" check, so no proactive quota_policy pool is
# declared (same as Abstract). Real exhaustion is handled by the status
# classification below (402/429 -> quota_exhausted, never -> verified) and,
# if EmailAwesome signals exhaustion via a job status, by _job_status_*
# below.
#
# ENABLED 2026-09-10 (config/cost_policy.yaml emailawesome_email_
# verification: enabled/approved true, cost_tier free) — a deliberate human
# decision by the client, who supplied the key and the working curl and
# asked for it in the chain after Hunter + Abstract. Constructing this
# module makes no network call; only .verify() does.

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Protocol

from leadgen.common.provider_status import ProviderStatus
from leadgen.verification.email_verify import VerificationCallResult

# Explicit, tested mapping (CLAUDE.md §12A) — ONLY an unambiguous positive
# verdict maps to our approved-for-export `verified` state. Raw values are
# upper-cased before lookup.
EMAILAWESOME_VERIFICATION_STATUS_MAPPING = {
    "VALID": "verified",
    "INVALID": "invalid",
    "UNKNOWN": "unknown",
    # defensive — not observed from EmailAwesome yet, mapped conservatively:
    "RISKY": "risky",
    "ACCEPT_ALL": "risky",
    "CATCH_ALL": "risky",
    "CATCH-ALL": "risky",
    "DISPOSABLE": "disposable",
    "ROLE": "role_based",
    "ROLE_BASED": "role_based",
    "ROLE_ACCOUNT": "role_based",
}

SUBMIT_URL = "https://api.emailawesome.com/api/validations/email_validation"

# Job-state ("status") values that mean "not finished, keep polling".
_JOB_STATUS_PENDING = {"PENDING", "PENDING_BILLING", "PROCESSING", "IN_PROGRESS", "QUEUED", "CREATED"}
_JOB_STATUS_DONE = {"COMPLETE", "COMPLETED", "DONE", "FINISHED"}
# Job-state values that mean a billing/quota problem — surface as
# quota_exhausted so the chain moves on and the lead is never exported.
_JOB_STATUS_BILLING_BLOCKED = {"BILLING_REQUIRED", "PAYMENT_REQUIRED", "INSUFFICIENT_CREDITS", "QUOTA_EXCEEDED"}


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    json_body: dict | list | None


class HttpTransport(Protocol):
    def request(
        self, method: str, url: str, *, json_body: dict | None = None, headers: dict | None = None
    ) -> HttpResponse: ...


class RequestsHttpTransport:
    """The one real implementation — makes an actual HTTP call via
    `requests`. Used only by real integration/wiring code, never imported by
    tests (same convention as every other real *HttpTransport in this
    project)."""

    def __init__(self, timeout_seconds: float = 30.0):
        self.timeout_seconds = timeout_seconds

    def request(
        self, method: str, url: str, *, json_body: dict | None = None, headers: dict | None = None
    ) -> HttpResponse:
        import requests

        resp = requests.request(method, url, json=json_body, headers=headers, timeout=self.timeout_seconds)
        try:
            body = resp.json()
        except ValueError:
            body = None
        return HttpResponse(status_code=resp.status_code, json_body=body)


def _is_connection_failure(exc: Exception) -> bool:
    """A connection-level failure (requests' ConnectionError, incl.
    ConnectTimeout) - matched by class name so this module never imports
    `requests` (tests use fake transports). ReadTimeout is NOT one."""
    names = {cls.__name__ for cls in type(exc).__mro__}
    return "ConnectionError" in names and "ReadTimeout" not in names


def _classify_http(status_code: int) -> ProviderStatus:
    """Conservative and explicit — an unexpected response fails closed
    rather than being guessed as a positive result (CLAUDE.md §12A).
    The SUBMIT call returns 201; the POLL call returns 200."""
    if status_code in (200, 201, 202):
        return ProviderStatus.AVAILABLE
    if status_code in (401, 403):
        return ProviderStatus.UNAUTHORIZED
    if status_code in (402, 429):
        return ProviderStatus.QUOTA_EXHAUSTED
    if status_code in (400, 404, 409, 422):
        return ProviderStatus.INVALID_REQUEST
    if status_code == 408 or 500 <= status_code < 600:
        return ProviderStatus.UNAVAILABLE
    return ProviderStatus.UNAVAILABLE


class EmailAwesomeVerificationProvider:
    """VerificationProvider (leadgen/verification/email_verify.py) backed by
    EmailAwesome's async validation API — SUBMIT then POLL. Each real step
    is a plain HTTP call via `transport`; `sleep` is injectable so tests do
    not actually wait.

    See module docstring for the confirmed contract. Independently gated by
    cost_policy under its own real provider_name
    ("emailawesome_email_verification") wherever it is wired in."""

    NAME = "emailawesome_email_verification"

    def __init__(
        self,
        api_key: str,
        transport: HttpTransport,
        *,
        max_poll_attempts: int = 12,
        poll_interval_seconds: float = 3.0,
        sleep: Callable[[float], None] = time.sleep,
        connect_attempts: int = 3,
        connect_backoff_seconds: float = 2.0,
    ):
        self.api_key = api_key
        self.transport = transport
        self.max_poll_attempts = max_poll_attempts
        self.poll_interval_seconds = poll_interval_seconds
        self._sleep = sleep
        self.connect_attempts = max(1, connect_attempts)
        self.connect_backoff_seconds = connect_backoff_seconds

    def _request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """2026-10-23 real recurring failure: EmailAwesome intermittently
        refuses/drops CONNECTIONS (requests ConnectionError) - 12+ leads per
        run were left "unknown" with no retry at all (CLAUDE.md §8 requires
        bounded backoff). Retries ONLY a connection-level failure, a bounded
        number of times with exponential backoff (2s, 4s by default). A read
        TIMEOUT is never retried here: the request may already have reached
        EmailAwesome, and re-submitting could spend a second credit. Any
        other exception, or the last attempt's, propagates unchanged."""
        for attempt in range(1, self.connect_attempts + 1):
            try:
                return self.transport.request(method, url, **kwargs)
            except Exception as exc:  # noqa: BLE001 - re-raised below unless a bounded connection retry
                if attempt >= self.connect_attempts or not _is_connection_failure(exc):
                    raise
                self._sleep(self.connect_backoff_seconds * (2 ** (attempt - 1)))
        raise AssertionError("unreachable")

    @property
    def _headers(self) -> dict[str, str]:
        return {"x-api-key": self.api_key, "Accept": "application/json"}

    def verify(self, email: str) -> VerificationCallResult:
        submit = self._request(
            "POST", SUBMIT_URL, headers={**self._headers, "Content-Type": "application/json"},
            json_body={"email": email},
        )
        http_status = _classify_http(submit.status_code)
        if http_status != ProviderStatus.AVAILABLE:
            return VerificationCallResult(provider_status=http_status.value, reason=f"submit_http_{submit.status_code}")

        body = submit.json_body if isinstance(submit.json_body, dict) else {}
        validation_id = body.get("id")
        # The submit response might already carry a terminal verdict.
        terminal = self._read_terminal(body)
        if terminal is not None:
            return terminal
        if not validation_id:
            return VerificationCallResult(
                provider_status=ProviderStatus.AVAILABLE.value, raw_status=None,
                reason="submit_ok_but_no_id_and_no_verdict",
            )

        poll_url = f"{SUBMIT_URL}/{validation_id}"
        last_job_status: str | None = str(body.get("status") or "").upper() or None
        for _ in range(self.max_poll_attempts):
            self._sleep(self.poll_interval_seconds)
            poll = self._request("GET", poll_url, headers=self._headers)
            poll_http = _classify_http(poll.status_code)
            if poll_http == ProviderStatus.UNAVAILABLE:
                continue  # transient (e.g. a 503) — keep polling within budget
            if poll_http != ProviderStatus.AVAILABLE:
                return VerificationCallResult(provider_status=poll_http.value, reason=f"poll_http_{poll.status_code}")
            pbody = poll.json_body if isinstance(poll.json_body, dict) else {}
            last_job_status = str(pbody.get("status") or "").upper() or last_job_status
            terminal = self._read_terminal(pbody)
            if terminal is not None:
                return terminal

        return VerificationCallResult(
            provider_status=ProviderStatus.UNAVAILABLE.value,
            reason=f"poll_timeout_after_{self.max_poll_attempts}_attempts_last_job_status={last_job_status}",
        )

    def _read_terminal(self, body: dict) -> VerificationCallResult | None:
        """Return a VerificationCallResult only if `body` represents a
        FINISHED job with a verdict (or a billing/quota block). Return None
        while the job is still pending — the caller keeps polling.

        2026-09-14 BOUNCE-INVESTIGATION HARDENING: this USED to also accept
        a verdict the moment `email_address_status` turned non-PENDING, even
        if the JOB `status` itself was still e.g. PROCESSING/IN_PROGRESS —
        i.e. it would trust an early/interim verdict before EmailAwesome's
        own pipeline (syntax -> MX -> SMTP handshake -> risk/catch-all
        scoring - an async, multi-stage job is EmailAwesome's own documented
        design specifically because these checks are staged) had actually
        finished. Live testing (2026-09-14, ~10 real calls across garbage
        and real lead domains) never reproduced a case where the verdict
        appeared before job `status` reached COMPLETE, so this was never
        proven to be the actual cause of the reported bounces - but it is a
        real, unforced gap against CLAUDE.md §12A's "when uncertain, do not
        export", and closing it costs nothing (every real COMPLETE response
        observed so far already carries its verdict at the same time, so no
        genuine case stops verifying because of this). Now a verdict is
        NEVER read unless the job status is explicitly one of
        _JOB_STATUS_DONE - never merely inferred from the verdict field
        alone."""
        job_status = str(body.get("status") or "").upper()

        if job_status in _JOB_STATUS_BILLING_BLOCKED:
            return VerificationCallResult(
                provider_status=ProviderStatus.QUOTA_EXHAUSTED.value,
                reason=f"emailawesome_job_status={job_status}",
            )

        if job_status in _JOB_STATUS_DONE:
            verdict = body.get("email_address_status")
            verdict_up = str(verdict).strip().upper() if isinstance(verdict, str) else ""
            if not verdict_up or verdict_up == "PENDING":
                # Job says done but no usable verdict — NOT verified.
                return VerificationCallResult(
                    provider_status=ProviderStatus.AVAILABLE.value, raw_status=None,
                    reason=f"emailawesome_job_status={job_status}_no_verdict",
                )
            return VerificationCallResult(
                provider_status=ProviderStatus.AVAILABLE.value,
                raw_status=verdict_up,
                reason=f"emailawesome_status={verdict_up}",
            )

        if job_status and job_status not in _JOB_STATUS_PENDING:
            # An unrecognised terminal-looking job status (e.g. FAILED) —
            # fail closed, never treat as verified.
            return VerificationCallResult(
                provider_status=ProviderStatus.UNAVAILABLE.value,
                reason=f"emailawesome_job_status={job_status}",
            )
        return None  # still pending (job_status in _JOB_STATUS_PENDING, or unset) — keep polling
