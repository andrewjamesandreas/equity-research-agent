# Retrieve SEC Submission Metadata 

Read when designing the caller for the submissions endpoint to retrieve the filing metadata

Retrieve:

```text
https://data.sec.gov/submissions/CIK##########.json
```

Use the zero-padded 10-digit CIK.

The submissions response is the authoritative filing-discovery source.

Read [Discover Historical Submissions Metadata](./historical-submissions-metadata.md)
when the requested filing range is older than the main response's recent
filings or when the request has an `as_of` timestamp.

Capture filing metadata including, where available:

```text
accessionNumber
filingDate
reportDate
acceptanceDateTime
form
primaryDocument
primaryDocDescription
items
isXBRL
isInlineXBRL
```
