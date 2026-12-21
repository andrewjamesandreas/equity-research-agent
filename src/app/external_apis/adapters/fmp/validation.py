"""Shared FMP Provider Payload validation."""

from collections.abc import Sequence
from datetime import datetime, timezone
from uuid import UUID

from app.external_apis.adapters.errors import provider_payload_error
from app.external_apis.adapters.fmp.catalog import FMPDataset
from app.domain.financial_payloads import (
    DurableProviderPayload,
    ProviderIdentity,
    ProviderPayloadDomain,
)
from app.domain.standardized_facts import ProviderPayloadInterpretationError


def utc_date(value: object) -> datetime | None:
    """Return a YYYY-MM-DD string as UTC midnight, or None when it is not one."""

    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def request_limit(value: object) -> int | None:
    """Return an FMP request limit, or None when it is missing or wrongly typed.

    Raises:
        ValueError: The limit is a string that is not an integer.
    """

    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    return int(value)


def validate_fmp_payload_set_identity(
    payloads: Sequence[DurableProviderPayload],
    *,
    domain: ProviderPayloadDomain,
    expected_datasets: Sequence[FMPDataset],
    scope_field: str,
) -> tuple[dict[FMPDataset, DurableProviderPayload], str]:
    """Validate and index one complete same-job FMP payload set."""

    domain_name = str(domain)
    domain_title = domain_name.capitalize()
    payloads_by_dataset: dict[FMPDataset, DurableProviderPayload] = {}
    research_job_id = None
    requested_scope = None
    for payload in payloads:
        if payload.provider != ProviderIdentity.FMP:
            raise _payload_error(
                payload,
                domain,
                f"Expected FMP {domain_name} Provider Payload",
            )
        if payload.domain != domain:
            raise _payload_error(
                payload,
                domain,
                f"Expected {domain_name} Provider Payload domain",
            )
        try:
            dataset = FMPDataset(payload.dataset)
        except ValueError as error:
            raise _payload_error(
                payload,
                domain,
                f"Unsupported FMP {domain_name} dataset",
            ) from error
        if dataset not in expected_datasets:
            raise _payload_error(
                payload,
                domain,
                f"Unsupported FMP {domain_name} dataset",
            )
        if dataset in payloads_by_dataset:
            raise _payload_error(
                payload,
                domain,
                f"Duplicate FMP {domain_name} dataset",
            )
        if not isinstance(payload.id, int):
            raise _payload_error(
                payload,
                domain,
                "Missing Provider Payload identifier",
            )
        if not isinstance(payload.research_job_id, UUID):
            raise _payload_error(
                payload,
                domain,
                f"Missing {domain_name} ResearchJob identifier",
            )
        if research_job_id is None:
            research_job_id = payload.research_job_id
        elif payload.research_job_id != research_job_id:
            raise _payload_error(
                payload,
                domain,
                f"{domain_title} payloads belong to different ResearchJobs",
            )

        scope_value = getattr(payload, scope_field)
        if not isinstance(scope_value, str) or not scope_value.strip():
            raise _payload_error(
                payload,
                domain,
                f"Missing requested {domain_name} {scope_field}",
            )
        normalized_scope = scope_value.strip().upper()
        if requested_scope is None:
            requested_scope = normalized_scope
        elif normalized_scope != requested_scope:
            raise _payload_error(
                payload,
                domain,
                (f"{domain_title} payloads have different requested {scope_field}s"),
            )

        payloads_by_dataset[dataset] = payload

    missing_datasets = [
        dataset for dataset in expected_datasets if dataset not in payloads_by_dataset
    ]
    if missing_datasets:
        missing_dataset = missing_datasets[0]
        raise _payload_error(
            None,
            domain,
            f"Missing FMP {domain_name} dataset",
            dataset=missing_dataset,
        )
    if requested_scope is None:
        raise _payload_error(
            None,
            domain,
            f"Missing requested {domain_name} {scope_field}",
        )
    return payloads_by_dataset, requested_scope


def _payload_error(
    payload: DurableProviderPayload | None,
    domain: ProviderPayloadDomain,
    reason: str,
    *,
    dataset: FMPDataset | None = None,
) -> ProviderPayloadInterpretationError:
    """Build an FMP interpretation error with Provider Payload lineage."""

    return provider_payload_error(
        payload=payload,
        provider=ProviderIdentity.FMP,
        domain=domain,
        dataset=str(dataset) if dataset is not None else None,
        reason=reason,
    )
