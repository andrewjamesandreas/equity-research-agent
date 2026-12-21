# Filing selection policy

Read when designing the input contract that defines the pipeline's filing and
document scope.

## Purpose

The pipeline executes a caller-supplied policy. It must not judge whether a
filing, event, or exhibit is material, investment-relevant, or worth retaining.
Record the resolved policy before retrieval so a retry has the same scope.

## Input contract

Define a versioned policy with form types, time bounds, amendment handling, and
document-selection rules. For example:

```json
{
  "forms": ["10-K", "10-Q", "8-K"],
  "include_amendments": true,
  "as_of": null,
  "document_rules": [
    {"form": "8-K", "document_type": "EX-99.1", "required": false}
  ]
}
```

## Pipeline rules

- Treat every `/A` form as a separate accession; never overwrite its original.
- Apply document rules to archive-index metadata, not document content.
- Mark documents required or optional exactly as specified by the policy.
- Complete the processing job only when every selected document finishes chunking
  and embedding. A selected exhibit is not exempt because it was optional during
  discovery; see [completion owners](./reconcile-filing-manifest.md#durable-owners).
- Retain optional-document discovery failures in acquisition diagnostics.
- Create a new policy version instead of expanding scope mid-run.
