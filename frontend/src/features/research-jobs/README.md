# Owned research and submission

[ResearchHistory.tsx](ResearchHistory.tsx) displays the server's owned,
newest-first ResearchJobs, with loading, empty, failure, and ready states. Each
row shows the ticker, status with its saved message, last update, and a link to
open a completed memo, retry a failure, or resume interrupted work. The job page
owns those actions. Below 760 px each row stacks into a block without scrolling.
[WorkspaceSummary.tsx](WorkspaceSummary.tsx) counts completed, in-progress, and
attention-needing jobs from the loaded history, and shows the remaining allowance.
Phones leave the counts out, as the history lists the same jobs.

[ResearchProvider.tsx](ResearchProvider.tsx) owns account-scoped history,
allowance, and submission state through `useResearch`. It refreshes on focus
and polls every four seconds while a visible job can make progress. A queued
or delayed memo keeps polling. A lost writer can receive a redelivery, so its
job also keeps polling. Pre-selection failures await the owner's action.
[job-status.ts](job-status.ts) gives history, polling, and job detail the same
interpretation of status and memo recovery. An unfamiliar status leaves a
read-only history entry and still allows reading a saved memo.
The provider mounts on protected workspace routes, where it can recover pending
submissions. Visitors can read the public Apple example with an existing
session without starting workspace recovery. The provider is keyed by the
verified account identity and fences responses on unmount. Expiry and account switches create a fresh provider lifetime.
Overlapping refreshes share one request pair, so slow reads still complete.
Polling never submits work. Account transitions hide old state immediately,
and stale responses cannot populate another account's views.

## Custom questions and filing counts

[CustomResearchForm.tsx](CustomResearchForm.tsx) loads authenticated defaults and
limits, supports add/edit/remove/reset, and exposes only ticker, research
questions, and positive counts for 10-K, 10-Q, and 8-K. Stable default references
are preserved in the draft; the server creates query and configuration identities.
A stale baseline blocks submission until the user explicitly reloads and reviews
defaults. A stale replay locks an open editor that still uses the replayed
request's baseline.

The [custom research page](../../pages/CustomResearch.tsx) at `/workspace/custom`
places the numbered question list beside a run panel. The panel holds the
ticker, a stepper for each filing count, and **Generate custom memo**. Questions
whose text differs from their default are marked **Edited**, and added ones
**New**. A summary below the panel counts edited, added, and removed questions.
The `ticker` parameter fills in the ticker. Below 960 px the run panel follows
the list.

## Submission recovery

[DefaultMemoForm.tsx](DefaultMemoForm.tsx) is the workspace's new-memo card. It
submits only the ticker, letting the server select trusted defaults. Its
**Customise questions** link opens the custom research page. `ResearchInput` also accepts immutable configuration
YAML and exact custom-research JSON. All forms use the same provider submission method.

Before sending, the provider saves the UUID and exact input in local storage
under the verified account ID. This record contains no authentication credential.
Tabs for the same account use an account-scoped browser lock when saving or
removing a record. Acceptance and known rejection clear only the matching
submission UUID, so a delayed response leaves a newer request recoverable.
Unconfirmed acceptance blocks another submission. Refresh and same-owner sign-in
first reconcile through `GET /research-job-submissions/{id}`. An explicit retry
resends the original input and UUID only after reconciliation returns `404`.
If another tab already resolved the request, either recovery action clears the
old controls and refreshes history and allowance.

Expiry, logout, and account changes clear displayed private state. Unresolved
records remain hidden until the server verifies their owner again, so a lost
response followed by expiry cannot cause another charge. Another account never
loads or replays that record. A definitive rejection clears only its own pending
identity. [Submission failure handling](submissionFailure.ts) uses explicit API
reasons to show quota guidance, prompt a session refresh for password replacement,
or ask for current custom defaults. An older server response falls back to a
generic rejection. A failed lookup keeps the original identity. Unavailable
browser storage blocks the request before it is sent.
Acceptance refreshes allowance and history.
[PendingRecovery.tsx](PendingRecovery.tsx) shows the unconfirmed request's
recovery actions and the accepted research link in both the new-memo card and
the custom run panel.
The accepted client state also retains whether the submitted input was custom.
This origin survives optional cache failures and delayed history, preventing an
immediately failed custom acknowledgement from offering a default retry.
Only the latest accepted custom input is retained per verified account, with its
job identity, for a deliberate fresh retry. Optional retry entries may be evicted
under storage pressure; unresolved identities are never evicted. Retained input
contains the original question text, counts, and baseline version, so a default change produces the same explicit
stale-version rejection. If that local input is unavailable, a custom job offers
an editor link for review instead of silently generating default research.
Saved job snapshots remain authoritative independently of local storage.

[ResearchJob.tsx](../../pages/ResearchJob.tsx) shows saved status and opens the
memo. After successful job and memo completion, [JobResults.tsx](JobResults.tsx)
opens **Memo** by default. Both memo pages use the
[memo landing](../memo-viewer/README.md#memo-landing) layout. A saved job's hero
shows its ticker, company, completion date and lead saved chart, and its tabs
sit below the hero. [SavedMemoSummary.tsx](SavedMemoSummary.tsx) fills the
right-hand column with the counts of cited SEC passages, financial figures and
charts, and the gaps to watch among the saved assessments. Counts with nothing
saved are left out. A completed job loads its saved assessments in order
once, for both tabs. [QuestionList.tsx](QuestionList.tsx) shows the
[question tracker](../../components/README.md#question-tracker) beside the
selected answer, with its cited passage count and first passage. Below them,
readers can search the questions, filter by category, and expand a row to
inspect the answer and its cited passages. The public example opens this tab
with its own hero and names the tabs in the site header, repeating them below
the key figures on phones. Authenticated job links retain
the selected tab, section, or assessment after reload. Both tabs work for
completed jobs opened from history. The explicit **Try again** action creates a fresh identity and allowance
charge after failure. Navigation, polling, and memo reads do not call submission.
