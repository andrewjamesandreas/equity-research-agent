import re

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.services.documents.sec_edgar.filing_parsers import SecFilingHtmlParser
from app.services.documents.regulatory_filings.policies import SEC_PARSER_RELEASES

FENCED_RELEASES = [release for release in SEC_PARSER_RELEASES if release.fenced]


@pytest.fixture
async def installed_parser_guard(get_engine: AsyncEngine) -> str:
    """The publication guard body that the newest guard migration installed."""
    async with get_engine.connect() as connection:
        return await connection.scalar(
            text("SELECT prosrc FROM pg_proc WHERE proname = :name"),
            {"name": "guard_sec_parser_publication"},
        )


def test_releases_are_sec_document_policies_in_ascending_version_order():
    numbers = [
        int(release.version.removeprefix("v")) for release in SEC_PARSER_RELEASES
    ]

    assert numbers == sorted(set(numbers))
    assert {release.policy.policy_id for release in SEC_PARSER_RELEASES} == {
        "sec_document"
    }


def test_fenced_releases_follow_every_unfenced_release_and_require_nonempty_output():
    fenced = [release.fenced for release in SEC_PARSER_RELEASES]

    assert fenced == sorted(fenced)
    assert all(release.requires_nonempty for release in FENCED_RELEASES)


def test_every_release_requires_the_parser_the_worker_implements():
    assert {release.parser_id for release in SEC_PARSER_RELEASES} == {
        SecFilingHtmlParser.parser_version
    }


def test_current_publication_guard_admits_every_fenced_release_parser(
    installed_parser_guard: str,
):
    pairs = re.findall(r"\('(v[0-9]+)', '([^']+)'\)", installed_parser_guard)

    assert {(release.version, release.parser_id) for release in FENCED_RELEASES} <= set(
        pairs
    )


def test_current_publication_guard_exempts_no_fenced_release_version(
    installed_parser_guard: str,
):
    (exemption,) = re.findall(
        r"chunker_policy_version ~ '([^']+)'", installed_parser_guard
    )

    assert not [
        release.version
        for release in FENCED_RELEASES
        if re.search(exemption, release.version)
    ]
