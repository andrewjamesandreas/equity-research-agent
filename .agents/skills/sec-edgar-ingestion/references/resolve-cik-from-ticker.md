# Resolve CIK from Ticker

The first phase of the data pipeline should resolve the CIK identifier from the user provided ticker.

Read this file when designing the software to resolve a stock's CIK from the provider ticker. 

Load the locally persisted SEC ticker-to-CIK mapping using `.skills/sec_edgar/company_tickers.json`.

Treat the file as versioned reference data. Store the SEC source URL, retrieval
timestamp, and content checksum alongside each refresh. Refresh it on a defined
schedule and before treating an unknown ticker as invalid. If a ticker maps to
multiple registrants or no eligible registrant, return an explicit resolution
failure; never guess a CIK.

Return at minimum:

```json
{
  "ticker": "AAPL",
  "cik": "0000320193",
  "company_name": "Apple Inc."
}
```
