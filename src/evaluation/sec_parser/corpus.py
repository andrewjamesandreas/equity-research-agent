"""Load pinned filing identities, independent labels and verified SEC originals."""

import asyncio
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
from typing import Literal
from urllib.parse import quote

from pydantic import BaseModel, Field, TypeAdapter, model_validator

from app.external_apis.adapters.sec_edgar.http_client import SecEdgarHttpClient
from evaluation.common.output import write_evaluation_bytes

DATA = Path(__file__).parent


class Filing(BaseModel):
    """A full primary SEC document and its independently known expectations."""

    cik: str = Field(pattern=r"^\d{10}$")
    accession: str = Field(pattern=r"^\d{10}-\d{2}-\d{6}$")
    document: str = Field(pattern=r"^[\w.-]+\.(?:htm|html)$")
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    issuer: str
    form: Literal["10-K", "10-Q", "8-K"]
    split: Literal["existing", "incident", "control", "heldout", "final"]
    asset_band: Literal["small", "mid", "large"] | None = None
    declared_items: list[str] = []
    sections: dict[str, list[str]] = {}
    index_paths: list[str] = []
    sampled_passages: dict[str, list[str]] = {}

    @model_validator(mode="after")
    def check_labels(self) -> "Filing":
        if self.sampled_passages and (
            self.sections or not self.sampled_passages.keys() <= set(self.index_paths)
        ):
            raise ValueError(
                f"{self.accession}: sampled passages require an independent index"
            )
        for path, passages in self.probes.items():
            if not path or not passages or not all(p.strip() for p in passages):
                raise ValueError(f"{self.accession}: empty passage label for {path}")
        if (
            self.index_paths
            and self.sections
            and self.index_paths != list(self.sections)
        ):
            raise ValueError(
                f"{self.accession}: reviewed outline disagrees with contents"
            )
        return self

    @property
    def url(self) -> str:
        """Canonical SEC Archives primary-document URL."""
        return (
            f"https://www.sec.gov/Archives/edgar/data/{int(self.cik)}/"
            f"{self.accession.replace('-', '')}/{quote(self.document)}"
        )

    @property
    def label_source(self) -> str:
        """Strongest available independent evidence for this filing."""
        if self.sections:
            return "body-reviewed"
        if self.index_paths:
            return "contents"
        if self.declared_items:
            return "submission-items"
        return "structure-only"

    @property
    def probes(self) -> dict[str, list[str]]:
        """Source-copied passages keyed by the Item they belong under."""
        return self.sections or self.sampled_passages

    @property
    def ordered_outline(self) -> bool:
        """Whether the expected outline's order is part of the label."""
        return self.label_source in {"contents", "body-reviewed"}

    @property
    def expected(self) -> list[str] | None:
        """Ordered outline or SEC-reported membership, depending on label source."""
        if self.sections:
            return list(self.sections)
        if self.index_paths:
            return self.index_paths
        if self.declared_items:
            return [f"item_{item.lower()}" for item in self.declared_items]
        return None


def load_corpus() -> tuple[list[Filing], str]:
    """Combine overlapping source inventories once and fingerprint all scoring inputs."""
    digest = sha256()
    records = {}
    for name in ["existing", "heldout", "known", "heldout_labels", "index_labels"]:
        data = (DATA / f"{name}.json").read_bytes()
        digest.update(name.encode() + b"\0" + data)
        obj = json.loads(data)
        if name in {"heldout_labels", "index_labels"}:
            for accession, labels in obj.items():
                record = records[accession]
                if record["split"] != "heldout":
                    raise ValueError(f"Unexpected held-out label: {accession}")
                if name == "index_labels":
                    record["index_paths"] = labels
                else:
                    record["sections"] = labels["sections"]
            continue
        for row in obj:
            accession = row["accession"]
            if accession in records:
                prior = records[accession]
                if name != "known" or any(
                    prior[key] != row[key]
                    for key in ("cik", "document", "form", "sha256")
                ):
                    raise ValueError(f"Conflicting corpus entry: {accession}")
                prior.update(row)
            else:
                records[accession] = row
    cases = TypeAdapter(list[Filing]).validate_python(list(records.values()))
    return sorted(cases, key=lambda case: case.accession), digest.hexdigest()


def load_final_holdout() -> tuple[list[Filing], str]:
    """Load the frozen measurement cohort and reject overlap with development."""
    data = (DATA / "final_holdout.json").read_bytes()
    cases = TypeAdapter(list[Filing]).validate_json(data)
    development, _ = load_corpus()
    issuers = {case.cik for case in cases}
    if issuers.intersection(case.cik for case in development):
        raise ValueError("Final holdout overlaps the development issuer set")
    if len(issuers) != 30 or len({case.accession for case in cases}) != 90:
        raise ValueError("Expected 30 final holdout issuers and 90 accessions")
    bands: Counter[str] = Counter()
    for cik in issuers:
        filings = [case for case in cases if case.cik == cik]
        if Counter(case.form for case in filings) != {"8-K": 1, "10-K": 1, "10-Q": 1}:
            raise ValueError(f"{cik}: expected one primary document per form")
        size = filings[0].asset_band
        if size is None or any(
            case.split != "final" or case.asset_band != size for case in filings
        ):
            raise ValueError(f"{cik}: inconsistent holdout membership or asset band")
        bands[size] += 1
    if bands != {"small": 10, "mid": 10, "large": 10}:
        raise ValueError("Expected ten final holdout issuers per asset band")
    return cases, sha256(data).hexdigest()


@dataclass(frozen=True)
class Cohort:
    """Filings measured together, and their local paths relative to the repository root."""

    name: str
    work: Path

    @property
    def final(self) -> bool:
        """Whether only aggregate results may leave the measurement."""
        return self.name == "test"

    @property
    def cache(self) -> Path:
        """Directory of the cohort's checksum-pinned SEC originals."""
        return self.work / "raw"

    @property
    def report_path(self) -> Path:
        """Default output of a standalone replay of the cohort."""
        return self.work / "report.json"

    def load(self) -> tuple[list[Filing], str]:
        """Return the cohort's filings and the digest of their inventory and labels."""
        return load_final_holdout() if self.final else load_corpus()


# Development filings, and the independent final holdout, by cohort name.
COHORTS: dict[str, Cohort] = {
    cohort.name: cohort
    for cohort in (
        Cohort("training", Path(".scratch/sec-parser-eval")),
        Cohort("test", Path(".scratch/sec-parser-final")),
    )
}


def read_verified(case: Filing, cache: Path) -> bytes:
    """Return a filing's cached original, raising if it is missing or its checksum differs."""
    path = cache / f"{case.accession}.htm"
    if not path.is_file():
        raise FileNotFoundError(f"{case.accession}: missing {path}. Run with --fetch.")
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != case.sha256:
        raise ValueError(f"{case.accession}: cached filing checksum mismatch")
    return raw


def verified_archive_bytes(
    raw: bytes, case: Filing, delivery_tags: list[bytes]
) -> bytes:
    """Restore a rotating SEC delivery tag only if the entire original digest matches."""
    if sha256(raw).hexdigest() == case.sha256:
        return raw
    # The Archives gateway may change its trailing script between deliveries.
    # Keep all issuer bytes and surrounding whitespace, including the SGML wrapper.
    end = raw.lower().rfind(b"</body>")
    if end >= 0:
        tail_start = max(0, end - 2048)
        match = re.search(
            rb'<script\b[^<>]*\bsrc="/[^"<>]+"></script>(?=\s*$)',
            raw[tail_start:end],
            re.IGNORECASE,
        )
        start = tail_start + match.start() if match else end
        stop = tail_start + match.end() if match else end
        for tag in [b"", *delivery_tags]:
            candidate = raw[:start] + tag + raw[stop:]
            if sha256(candidate).hexdigest() == case.sha256:
                return candidate
    raise ValueError(f"{case.accession}: SEC download checksum mismatch")


async def fetch_missing(cases: list[Filing], cache: Path) -> None:
    """Fetch missing primary documents serially. Publish only checksum-matched bytes."""
    cache.mkdir(parents=True, exist_ok=True)
    delivery_tags = [
        tag.encode("ascii")
        for tag in json.loads((DATA / "delivery_tags.json").read_text())
    ]
    async with SecEdgarHttpClient() as client:
        for case in cases:
            path = cache / f"{case.accession}.htm"
            if path.is_file():
                continue
            response = await client.get(case.url)
            response.raise_for_status()
            original = verified_archive_bytes(response.content, case, delivery_tags)
            # Concurrent clean-checkout runs must never see a partial file.
            write_evaluation_bytes(path, original)
            await asyncio.sleep(0.2)
