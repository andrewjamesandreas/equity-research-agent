# Browser session state

[SessionProvider.tsx](SessionProvider.tsx) restores identity through
`GET /auth/session` and exposes sign-in, password replacement, and sign-out
through `useSession`. The server owns session lifetime and revocation.

Focus, visibility changes, and a one-minute interval recheck an active identity.
A cross-tab broadcast or browser back-forward cache restoration clears private
state before checking the server. Generation checks reject older responses
after an identity transition. HTTP `401` clears identity and asks for sign-in.
Service errors hide private screens and offer a retry.

Sign-out removes private state immediately. If server revocation fails, the
sign-in screen asks the user to authenticate and retry before leaving a shared
device. No credential is stored in local or session storage.

[Workspace destinations](workspaceDestination.ts) preserve a local workspace path,
query, and fragment through sign-in and required password replacement. An invalid
destination returns the user to the workspace.
