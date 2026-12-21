# Regulatory filing representation policies

This package owns the chunking, embedding, and citation contracts used by SEC
processing and retrieval. Current defaults are resolved through the
[SEC retrieval configuration loader](../../research_jobs/sec_evidence/retrieval_configuration.py)
from champion or private YAML. Processing services require explicit resolved
chunking and embedding policies; queued workers use their persisted snapshots.

`chunking_policies.yaml` is the local representation
catalog. Its `embedding_policies` list preserves `sentence_transformers/v1`
through `v3`, and its optional `policies` list holds private chunking policies.
The application reserves each `sec_document` parser release, currently `v27`,
and adds it to the catalog.

These definitions must not be edited to change their meaning. Configuration
loading, processing setup, and retrieval share the identity/content check in
[policies.py](policies.py): every field under a reserved ID/version must match
its definition. Changed private settings must use another version. A private
chunking policy, or a `sec_document` version that is not numbered, uses the
current parser.

## Retired parser releases

The worker runs only the current parser. Numbered `sec_document` policies
before v27, including `v1` to `v23` from the old catalog, are retired. A
ResearchJob or SEC Filing Processing Job that requires a retired parser fails
when a worker picks it up, with a reason that asks the user to submit a new
job. Saved chunks, assessments, memos, and citations from those policies stay
readable. Filing table layout reparses the saved HTML under the chunk's policy,
so the memo reader shows no table for a pre-v27 chunk.

Before deploying the release that retired v26, drain the
`taskiq:sec_document:v26` Redis stream: its workers no longer listen to it.
The publication guard in Postgres still admits v26 parsers. That is harmless,
so no migration removes it.

## Add a parser release

Each supported numbered `sec_document` release is one `SecParserRelease`
record in the `SEC_PARSER_RELEASES` tuple in [policies.py](policies.py). A
record holds the policy, the parser identity, whether empty output fails, and
whether the release is fenced. A fenced release gets its own worker stream and
a Postgres check of the publishing parser.

The reserved catalogue policies, required parsers, nonempty publication rule,
worker streams, and parser evaluation lookup are derived from that tuple.
Parser code in `documents/sec_edgar` depends on this package, never the reverse.

The worker implements one parser. To add a release such as v28 with new parser
rules:

1. Change `SecFilingHtmlParser` in
   [filing_parsers.py](../sec_edgar/filing_parsers.py) and set its
   `parser_version` to the new identity.
2. Replace the v27 record in `SEC_PARSER_RELEASES` with a record for v28 that
   uses that `parser_id`. Jobs pinned to v27 then fail as retired. A release
   that keeps the parser and changes only chunking settings adds a record
   instead.
3. For a fenced release, add an Alembic migration that replaces
   `guard_sec_parser_publication()` with the new parser pair, as
   [the v27 migration](../../../../../alembic/versions/7a18e405cf92_allow_v27_sec_parser_publication.py)
   does. Its downgrade restores the previous guard. Leave earlier migrations
   unchanged.
4. Drain the retired release's worker stream before deploying.
5. Optional. Before merging, run `just sec-parser-checkpoint "<change>"` to
   compare the release with the commit it started from on `origin/main`. The
   [parser evaluation](../../../../evaluation/sec_parser/README.md#compare-with-live)
   takes its policy choices from `SEC_PARSER_RELEASES` and needs no change.

[Parser release tests](../../../../../tests/services/test_sec_parser_releases.py)
fail until every release requires the implemented parser and the guard installed
by the migrations admits each fenced release.

## Deployment

Git tracks the catalog, so each checkout includes it. Production images
exclude it; the [deployment bundle](../../../../../deploy/README.md#supply-configuration-and-policies)
mounts it read-only at runtime.
