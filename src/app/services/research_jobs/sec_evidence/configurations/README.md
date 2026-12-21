# Application retrieval configurations

This directory holds application-owned retrieval configuration YAML assets.
[champion-v6.yaml](champion-v6.yaml) is the application default. It selects
`sec_document/v27`, the only SEC parser release the worker runs. Saved jobs
continue to use the configuration captured at submission.

Its policy definitions are inline and its tracked Question Set is
[sec-core/v3](../question_sets/sec-core-v3.yaml), so loading needs no evaluation
manifest or database access. Loading still requires the local
[representation policy catalog](../../../documents/regulatory_filings/README.md) to validate
reserved identities. See the [loader guide](../README.md) for private
files, snapshots, and execution digests.
