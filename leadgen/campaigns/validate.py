"""Startup configuration validation (CLAUDE.md §20/§21). Must run and pass
before any lead is processed — leadgen/pipeline.py (orchestration not yet
implemented) calls this first and hard-stops the run on failure. Checks the
config leadgen/campaigns/loader.py already parsed; never touches lead data.
"""

from __future__ import annotations

import os
from collections import Counter
from dataclasses import dataclass
from datetime import date

from leadgen.campaigns.schema import Campaign, CostPolicyConfig, PipelineConfig


class ConfigValidationError(Exception):
    """Raised when startup configuration validation fails. Carries every
    error found, not just the first, so a human can fix them all at once
    instead of discovering them one run at a time (CLAUDE.md §20: "STOP
    BEFORE PROCESSING LEADS", "do not discover configuration errors halfway
    through a large run")."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


@dataclass(frozen=True)
class ValidationResult:
    errors: list[str]

    @property
    def is_valid(self) -> bool:
        return not self.errors


# 2026-10-06 "email lead relevance fix" (confirmed real wrong-business-type
# exports, read-only audit 2026-10-02 run): leadgen/scoring/icp.py's
# _matches_exclusion() already works generically via getattr(lead,
# field_name), so company_name/company_domain exclusions already execute
# correctly with zero scoring-code change - what was missing is a startup
# check that an exclusion's field/operator are actually one of the ones the
# engine understands, so a typo'd field name or operator fails LOUD at
# startup (CLAUDE.md §20) instead of silently never matching anything.
_ALLOWED_EXCLUSION_FIELDS = frozenset({"job_title", "company_name", "company_domain"})
_ALLOWED_EXCLUSION_OPERATORS = frozenset({"equals", "in", "contains_any"})

# 2026-10-09 temporary local-only verification mode. "bounceverify_first"
# was removed 2026-10-17 (see schema.py PipelineConfig.verification_mode) -
# a leftover value now fails startup validation loudly, never silently.
_ALLOWED_VERIFICATION_MODES = frozenset({"provider_chain", "local_only"})


def _expected_mailbox_counts(pipeline_config: PipelineConfig) -> Counter:
    """Expands expected_mailbox_distribution into {mailboxes_per_domain:
    domain_count}, e.g. 5 domains x 4 mailboxes -> {4: 5, ...}."""
    counts: Counter = Counter()
    for entry in pipeline_config.expected_mailbox_distribution:
        counts[entry.mailboxes_per_domain] += entry.domains
    return counts


def validate_campaign_config(
    campaigns: list[Campaign],
    pipeline_config: PipelineConfig,
) -> ValidationResult:
    errors: list[str] = []

    if len(campaigns) != pipeline_config.expected_campaign_count:
        errors.append(
            f"expected {pipeline_config.expected_campaign_count} campaigns, "
            f"found {len(campaigns)}"
        )

    seen_ids: dict[str, int] = {}
    for c in campaigns:
        seen_ids[c.campaign_id] = seen_ids.get(c.campaign_id, 0) + 1
    for campaign_id, count in seen_ids.items():
        if count > 1:
            errors.append(f"campaign_id '{campaign_id}' is not unique ({count} entries)")

    active_campaigns = [c for c in campaigns if c.active]

    for c in active_campaigns:
        if not c.domain:
            errors.append(f"active campaign '{c.campaign_id}' has no domain")

    actual_counts: Counter = Counter(len(c.mailboxes) for c in campaigns)
    expected_counts = _expected_mailbox_counts(pipeline_config)
    if actual_counts != expected_counts:
        errors.append(
            "mailbox distribution does not match config/pipeline.yaml's "
            f"expected_mailbox_distribution: expected {dict(expected_counts)} "
            f"(mailboxes_per_domain -> domain count), found {dict(actual_counts)}"
        )

    total_mailboxes = sum(len(c.mailboxes) for c in campaigns)
    if total_mailboxes != pipeline_config.expected_total_mailboxes:
        errors.append(
            f"expected {pipeline_config.expected_total_mailboxes} total "
            f"mailboxes, found {total_mailboxes}"
        )

    for c in active_campaigns:
        if not c.google_sheet_id:
            errors.append(f"active campaign '{c.campaign_id}' has no google_sheet_id")

    if not pipeline_config.allow_shared_sheet_ids:
        sheet_owners: dict[str, list[str]] = {}
        for c in active_campaigns:
            if not c.google_sheet_id:
                continue
            sheet_owners.setdefault(c.google_sheet_id, []).append(c.campaign_id)
        for sheet_id, owners in sheet_owners.items():
            if len(owners) > 1:
                errors.append(
                    f"google_sheet_id '{sheet_id}' is shared by campaigns "
                    f"{owners} but allow_shared_sheet_ids is false"
                )

    for c in campaigns:
        if not isinstance(c.config_version, int) or isinstance(c.config_version, bool) or c.config_version < 1:
            errors.append(
                f"campaign '{c.campaign_id}' has an invalid config_version: {c.config_version!r}"
            )

        for exclusion in c.exclusions:
            field_name = exclusion.get("field")
            if field_name not in _ALLOWED_EXCLUSION_FIELDS:
                errors.append(
                    f"campaign '{c.campaign_id}' has an exclusion with an unsupported field "
                    f"{field_name!r} - allowed fields are {sorted(_ALLOWED_EXCLUSION_FIELDS)}"
                )
            if not any(op in exclusion for op in _ALLOWED_EXCLUSION_OPERATORS):
                errors.append(
                    f"campaign '{c.campaign_id}' has an exclusion with no supported operator "
                    f"(expected one of {sorted(_ALLOWED_EXCLUSION_OPERATORS)}): {exclusion!r}"
                )

        # KEYWORD leads-finder config (2026-09-11): if a campaign declares
        # leadsfinder_keywords it must supply a stamp_industry, and that
        # industry must be one the campaign's own ICP already accepts -
        # this source stamps every RawLead with it as evidence, so it can
        # never introduce a campaign-industry mismatch.
        kw = c.leadsfinder_keywords
        if kw is not None:
            if not (kw.company_keyword_includes or kw.company_name_includes):
                errors.append(
                    f"campaign '{c.campaign_id}' has a leadsfinder_keywords block with no "
                    "company_keyword_includes and no company_name_includes"
                )
            if not kw.stamp_industry:
                errors.append(
                    f"campaign '{c.campaign_id}' leadsfinder_keywords is missing stamp_industry"
                )
            elif kw.stamp_industry not in (c.icp_rules.industry_in or []):
                errors.append(
                    f"campaign '{c.campaign_id}' leadsfinder_keywords.stamp_industry "
                    f"'{kw.stamp_industry}' is not in that campaign's icp_rules.industry_in "
                    f"{c.icp_rules.industry_in}"
                )

    weights = pipeline_config.title_tier_weights
    for name, value in (("primary", weights.primary), ("secondary", weights.secondary), ("executive", weights.executive)):
        if not (0 < value <= 1):
            errors.append(f"title_tier_weights.{name} must be in (0, 1], got {value!r}")
    if not (weights.primary >= weights.secondary and weights.primary >= weights.executive):
        errors.append(
            "title_tier_weights must preserve the confirmed hierarchy: primary must be "
            f">= secondary and >= executive (got primary={weights.primary}, "
            f"secondary={weights.secondary}, executive={weights.executive})"
        )

    if pipeline_config.verification_mode not in _ALLOWED_VERIFICATION_MODES:
        errors.append(
            f"pipeline_config.verification_mode must be one of {sorted(_ALLOWED_VERIFICATION_MODES)}, "
            f"got {pipeline_config.verification_mode!r}"
        )

    return ValidationResult(errors=errors)


def validate_cost_policy(cost_policy: CostPolicyConfig) -> ValidationResult:
    """CLAUDE.md §12B, extended 2026-09-20 for the "free_budget" cost_tier
    (automatic consumption of a real, tracked, finite free allowance — e.g.
    Apify — never paid/overage usage; see leadgen/common/cost_policy.py's
    module comment). A provider configured with cost_tier == "free_budget"
    AND paid_usage_authorized == true is a contradiction this project
    refuses to accept even as configuration — leadgen/common/cost_policy.py
    's evaluate_provider() already refuses this combination at call time;
    this is a second, LOUDER, startup-time backstop (CLAUDE.md §20: "STOP
    BEFORE PROCESSING LEADS", never discover a policy contradiction only
    once a run is already underway)."""
    errors = [
        f"provider '{name}' has cost_tier='free_budget' but paid_usage_authorized=true — "
        "a free-budget-only tier must never also carry standing paid authorization"
        for name, provider in cost_policy.providers.items()
        if provider.cost_tier == "free_budget" and provider.paid_usage_authorized
    ]
    return ValidationResult(errors=errors)


def validate_apify_paid_budgets(cost_policy: CostPolicyConfig) -> ValidationResult:
    """2026-10-17 "cost-conscious $19/month paid Apify account" requirement
    — a louder, startup-time backstop (CLAUDE.md §20) for internally
    inconsistent budget policy, so a misconfiguration is caught before any
    real paid call is ever attempted, not discovered mid-run. Never checks
    whether a specific dollar figure (e.g. "$19") is itself correct — that
    is a human/business decision this file never second-guesses; it only
    catches configurations that cannot possibly behave sanely regardless
    of the real numbers chosen."""
    errors = []
    for key, budget in cost_policy.apify_paid_budgets.items():
        prefix = f"apify_paid_budgets['{key}']"
        if budget.monthly_budget_usd <= 0:
            errors.append(f"{prefix}.monthly_budget_usd must be > 0, got {budget.monthly_budget_usd}")
        if budget.period_length_days <= 0:
            errors.append(f"{prefix}.period_length_days must be > 0, got {budget.period_length_days}")
        if budget.reserve_usd < 0:
            errors.append(f"{prefix}.reserve_usd must be >= 0, got {budget.reserve_usd}")
        if budget.reserve_usd >= budget.monthly_budget_usd:
            errors.append(
                f"{prefix}.reserve_usd ({budget.reserve_usd}) must be less than "
                f"monthly_budget_usd ({budget.monthly_budget_usd}) - a reserve that consumes the "
                "whole budget would block every call permanently"
            )
        if budget.daily_spend_limit_usd <= 0:
            errors.append(f"{prefix}.daily_spend_limit_usd must be > 0, got {budget.daily_spend_limit_usd}")
        if budget.daily_spend_limit_usd > budget.monthly_budget_usd:
            errors.append(
                f"{prefix}.daily_spend_limit_usd ({budget.daily_spend_limit_usd}) must not exceed "
                f"monthly_budget_usd ({budget.monthly_budget_usd})"
            )
        if budget.max_spend_per_actor_run_usd <= 0:
            errors.append(f"{prefix}.max_spend_per_actor_run_usd must be > 0, got {budget.max_spend_per_actor_run_usd}")
        if budget.max_spend_per_workflow_run_usd <= 0:
            errors.append(f"{prefix}.max_spend_per_workflow_run_usd must be > 0, got {budget.max_spend_per_workflow_run_usd}")
        if budget.max_spend_per_actor_run_usd > budget.max_spend_per_workflow_run_usd:
            errors.append(
                f"{prefix}.max_spend_per_actor_run_usd ({budget.max_spend_per_actor_run_usd}) must not exceed "
                f"max_spend_per_workflow_run_usd ({budget.max_spend_per_workflow_run_usd})"
            )
        if budget.max_actor_runs_per_workflow <= 0:
            errors.append(f"{prefix}.max_actor_runs_per_workflow must be > 0, got {budget.max_actor_runs_per_workflow}")
        try:
            date.fromisoformat(budget.period_start_date)
        except (ValueError, TypeError):
            errors.append(f"{prefix}.period_start_date must be an ISO date (YYYY-MM-DD), got {budget.period_start_date!r}")
        if not budget.account_label:
            errors.append(f"{prefix}.account_label must be a non-empty, non-secret label")
        if key == "token_3" and budget.account_label != "apify_3":
            # Must match leadgen/sourcing/apify_client.py THIRD_QUOTA_ACCOUNT -
            # the key real observed usage is stored under; a mismatch would
            # silently hide real spend from the budget reconciliation.
            errors.append(
                f"{prefix}.account_label must be 'apify_3' (apify_client.THIRD_QUOTA_ACCOUNT), "
                f"got {budget.account_label!r}"
            )
    return ValidationResult(errors=errors)


def validate_credentials_env(required_env_vars: list[str]) -> ValidationResult:
    """Confirms required credential env vars are set (CLAUDE.md §20). Does
    not open, parse, or validate the referenced file/key contents — that is
    the responsibility of the provider adapter that actually uses them, not
    startup config validation."""
    errors = [
        f"required environment variable '{name}' is not set"
        for name in required_env_vars
        if not os.environ.get(name)
    ]
    return ValidationResult(errors=errors)


def run_startup_validation(
    campaigns: list[Campaign],
    pipeline_config: PipelineConfig,
    required_env_vars: list[str] | None = None,
    cost_policy: CostPolicyConfig | None = None,
) -> None:
    """Raises ConfigValidationError with every error found if configuration
    is invalid. Callers must not catch this and continue — CLAUDE.md §20
    requires stopping before any lead is processed.

    `cost_policy` (2026-09-20, optional, backward-compatible — every
    existing caller that omits it is unaffected) additionally runs
    validate_cost_policy()'s free_budget/paid_usage_authorized contradiction
    check."""
    result = validate_campaign_config(campaigns, pipeline_config)
    errors = list(result.errors)
    if required_env_vars:
        errors.extend(validate_credentials_env(required_env_vars).errors)
    if cost_policy is not None:
        errors.extend(validate_cost_policy(cost_policy).errors)
        errors.extend(validate_apify_paid_budgets(cost_policy).errors)
    if errors:
        raise ConfigValidationError(errors)
