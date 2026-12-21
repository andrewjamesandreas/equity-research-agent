# SEC HTTP client

Read when implementing any request to `data.sec.gov` or `www.sec.gov`.

All EDGAR requests must use one shared client. Pipeline stages and agents must not issue independent, uncontrolled SEC requests.

The client must provide:

```text
identified User-Agent
central rate limiting
connection pooling
timeouts
bounded retries with exponential backoff and jitter
structured request logging
response validation hooks
```

Identify the application in the `User-Agent` according to current SEC fair-access guidance. Respect the SEC's published maximum request rate and run below it by default; a sustained 2–5 requests/second is an appropriate initial operating target unless a central scheduler provides a stronger guarantee.

Retry only transient failures, including:

```text
429
5xx
network timeout
connection reset
```

Treat these as deterministic failures unless fresh metadata proves otherwise:

```text
404
invalid CIK
invalid accession number
invalid document name
```

Log the request URL, accession identity where known, status, retry count, and correlation identifier. Do not log raw document bodies.
