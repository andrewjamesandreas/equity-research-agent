"""Measure parsing and Document Chunking for the local Google 2025 10-K fixture.

Run from the repository root with `just chunk-time-benchmark`.
"""

import json
import platform
import signal
import time
from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import Never

import click
import tiktoken

from app.services.documents.sec_edgar import chunker, filing_parsers
from evaluation.common.output import write_evaluation_bytes
from app.services.documents.regulatory_filings import policies


REPOSITORY_ROOT = Path(__file__).parents[3]
FIXTURE_DIRECTORY = REPOSITORY_ROOT / "tests/fixtures/sec_edgar/0001652044-26-000018"
FIXTURE_NAME = "goog-20251231.htm"
DEFAULT_OUTPUT = (
    REPOSITORY_ROOT / ".scratch/chunk-time-benchmarking/google_2025_10k.json"
)
# The recorded trials ran under production's retired `sec_document` v1 policy,
# which split at 800 tokens with 100 tokens of overlap. This private policy keeps
# those settings under its own label, which changes only the recorded policy
# and the chunk IDs.
BENCHMARK_POLICY = policies.ChunkingPolicy(
    policy_id="chunk-time-benchmark",
    version="v1",
    strategy=policies.ChunkingStrategy.DOCUMENT,
    tokenizer="cl100k_base",
    max_tokens=800,
    overlap_tokens=100,
)


class ChunkingTimeoutError(TimeoutError):
    """Chunking exceeded the configured evaluation limit."""


def _raise_chunking_timeout(_: int, __: object) -> Never:
    raise ChunkingTimeoutError


def _chunk_digest(chunks: list[policies.RegulatoryFilingCreateRequest]) -> str:
    """Return a stable digest over the emitted chunks' deterministic identities."""

    chunk_ids = "\n".join(chunk.chunk_payload.chunk_id for chunk in chunks)
    return sha256(chunk_ids.encode()).hexdigest()


def benchmark(*, chunk_timeout_seconds: int) -> dict[str, object]:
    """Run one parse and chunk timing against the representative Google fixture."""

    policy = BENCHMARK_POLICY
    manifest = json.loads((FIXTURE_DIRECTORY / "manifest.json").read_text())
    fixture = (
        REPOSITORY_ROOT
        / ".scratch/sec-filing-originals"
        / FIXTURE_DIRECTORY.name
        / FIXTURE_NAME
    )
    if not fixture.is_file():
        raise FileNotFoundError(
            f"Save {manifest['source_url']} to {fixture} to run the benchmark."
        )
    raw_html = fixture.read_bytes()
    if sha256(raw_html).hexdigest() != manifest["raw_sha256"]:
        raise ValueError(
            f"SEC filing checksum differs from the manifest for {fixture}."
        )

    # Time the two halves of production's parse_and_chunk separately.
    parser = filing_parsers.filing_parser_for_policy(policy.policy_id, policy.version)
    parse_started = time.perf_counter()
    document = parser.parse(raw_html.decode("utf-8"), form_type="10-K")
    parse_seconds = time.perf_counter() - parse_started

    chunk_started = time.perf_counter()
    chunks: list[policies.RegulatoryFilingCreateRequest] = []
    completed_section_paths: list[str] = []
    current_section_path: str | None = None
    old_handler = signal.signal(signal.SIGALRM, _raise_chunking_timeout)
    signal.setitimer(signal.ITIMER_REAL, chunk_timeout_seconds)
    try:
        context = chunker.ChunkingContext(
            document_id=1,
            document_sha256="a" * 64,
            filing_report_date=date(2025, 12, 31),
        )
        # One section at a time, so a timeout records how far chunking got.
        for section in document.sections:
            current_section_path = section.path
            chunks.extend(
                chunker.chunk_parsed_document(
                    filing_parsers.ParsedDocument(
                        form_type=document.form_type, sections=(section,)
                    ),
                    context=context,
                    policy=policy,
                )
            )
            completed_section_paths.append(section.path)
    except ChunkingTimeoutError:
        chunking: dict[str, object] = {
            "status": "timed_out",
            "timeout_seconds": chunk_timeout_seconds,
            "elapsed_seconds": time.perf_counter() - chunk_started,
            "completed_section_paths": completed_section_paths,
            "current_section_path": current_section_path,
            "completed_chunk_count": len(chunks),
        }
    else:
        chunking = {
            "status": "completed",
            "elapsed_seconds": time.perf_counter() - chunk_started,
            "chunk_count": len(chunks),
            "chunk_id_digest_sha256": _chunk_digest(chunks),
        }
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)

    return {
        "fixture": {
            "accession_number": manifest["accession_number"],
            "document_name": FIXTURE_NAME,
            "raw_sha256": manifest["raw_sha256"],
            "raw_bytes": len(raw_html),
        },
        "policy": policy.model_dump(),
        "environment": {
            "python": platform.python_version(),
            "implementation": platform.python_implementation(),
            "tiktoken": tiktoken.__version__,
        },
        "parse_seconds": parse_seconds,
        "section_count": len(document.sections),
        "chunking": chunking,
    }


@click.command()
@click.option(
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    default=DEFAULT_OUTPUT,
    show_default=True,
    help="Where to write the JSON result.",
)
@click.option(
    "--chunk-timeout-seconds",
    type=click.IntRange(min=1),
    default=600,
    show_default=True,
    help="Stop chunking and record progress after this many seconds.",
)
def cli(output: Path, chunk_timeout_seconds: int) -> None:
    """Time parsing and chunking of the Google 2025 10-K and write one JSON result."""

    report = json.dumps(
        benchmark(chunk_timeout_seconds=chunk_timeout_seconds), indent=2, sort_keys=True
    )
    write_evaluation_bytes(output, f"{report}\n".encode())
    click.echo(report)


if __name__ == "__main__":
    cli()
