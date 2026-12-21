# Frontend pages

Pages compose feature components and navigation. [Landing.tsx](Landing.tsx)
opens the [public Apple publication](apple/README.md). [SignIn.tsx](SignIn.tsx) accepts invited
credentials and preserves a protected workspace destination.
[ChangePassword.tsx](ChangePassword.tsx) replaces a temporary password before
workspace access. Both use [AccountShell.tsx](AccountShell.tsx): a dark
statement panel beside the form, which stacks under a short statement below
760 px. On sign-in the panel's figures are counted from the saved Apple
questions and filings, and stay hidden if they fail to load.
[NotFound.tsx](NotFound.tsx) answers unknown routes with links to the
workspace and the Apple example. [Workspace.tsx](Workspace.tsx) opens with a hero holding the
new-memo card, then summary counts and owned history. Phones show only the
hero's heading, the new-memo card and the history.
[CustomResearch.tsx](CustomResearch.tsx) holds the custom question editor beside
its run panel. [ResearchJob.tsx](ResearchJob.tsx) follows saved
status and displays a saved memo, or offers a fresh attempt after failure.

[App.tsx](../App.tsx) owns route protection. Pages offer operator-assisted
access and password reset guidance, without public registration or email recovery.
