# Public Apple research

The landing page presents the completed Apple ResearchJob from 24 November 2026
(`adf00ef6-bd42-4dea-83de-ee1f64248c03`). The three JSON files are fixed reader
snapshots bundled by Vite. The public route accepts no job identifier.

[publication.ts](publication.ts) loads the memo and the 104 saved assessments
on arrival. The assessments supply the question count and the coverage panel
beside the memo. Memo evidence includes 145 SEC
passages and 28 financial references. Opening a question citation that the memo
did not use loads its filing context from the remaining passages. SEC citations
highlight saved Unicode ranges and link to the original filing and assessment.

The shared financial panel renders the same observations, input periods, peer
coverage, calculation basis, and source mappings as the signed-in viewer. The
snapshot stores the common source manifest and TTM snapshots once per memo.
It includes the source metadata consumed by the viewer. Private account
records, model messages, raw provider responses, and request parameters are
outside this publication.

Use `/#memo` for the memo and `/#questions` for assessments. The section links
and expanded question rows also have shareable URLs. The [frontend design
guide](../../../../docs/frontend-design.md#public-apple-memo) records the
agreed experience.
