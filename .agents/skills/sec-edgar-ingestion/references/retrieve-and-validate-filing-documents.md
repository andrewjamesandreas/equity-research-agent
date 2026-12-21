# Retrieve and validate filing documents

Read when downloading a primary filing document or an eligible exhibit.

## Construct the archive URL

Use filing metadata; do not invent filenames. The primary document comes from the SEC `primaryDocument` field. Construct the archive location from the integer CIK, accession number without dashes, and document name:

```text
https://www.sec.gov/Archives/edgar/data/
{cik_integer}/
{accession_without_dashes}/
{document_name}
```

For example:

```text
/Archives/edgar/data/320193/000032019325000079/aapl-20250628.htm
```

When the caller's filing-selection policy includes exhibits, read [Inspect Filing Document Index](./inspect-filing-document-index.md) before selecting them. Retrieve selected exhibits as separate documents and record their parent accession and exhibit metadata.

## Validate before persistence

Before declaring a download successful, verify:

```text
successful HTTP status
non-empty body
Content-Type when reliable
expected HTML or text structure
absence of SEC error or rate-limit content
```

Calculate SHA-256 from the exact response bytes and record:

```text
content_length
sha256
download_timestamp
source_url
```

The checksum identifies the raw bytes from which every downstream representation
was derived. Surface validation failures with explicit diagnostics through the
owning acquisition/processing path; invalid bytes must not become a successful
SEC Filing Document. See [reconciliation owners](./reconcile-filing-manifest.md#durable-owners)
for the existing lifecycle records.
