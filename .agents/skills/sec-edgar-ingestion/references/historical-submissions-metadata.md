# Discover historical submissions metadata

Read when a ResearchJob has an `as_of` timestamp, requests historical filings,
or cannot find the required filing range in the main submissions response.

The main `CIK##########.json` submissions response contains recent filings. Its
`files` collection identifies additional submission-history JSON files and the
date ranges they cover.

1. Fetch the main submissions response.
2. Use its recent filings for the requested range where sufficient.
3. For every `files` entry whose date range can contain the required period,
   fetch the referenced history file through the shared SEC HTTP client.
4. Merge filing rows by `CIK + accession_number`, preserving the metadata's
   source file and avoiding duplicates.
5. Apply the `as_of` availability filter using acceptance timestamp, otherwise
   filing date, before selecting filings or exposing them to agents.

Do not assume the main response is a complete company history. Do not download
history files outside the caller-supplied filing scope.
