export function workspaceDestination(state: unknown): string {
  if (
    typeof state !== "object" ||
    state === null ||
    !("from" in state) ||
    typeof state.from !== "string" ||
    !state.from.startsWith("/")
  )
    return "/workspace";

  try {
    const url = new URL(state.from, window.location.origin);
    if (
      url.origin === window.location.origin &&
      (url.pathname === "/workspace" || url.pathname.startsWith("/workspace/"))
    ) {
      return url.pathname + url.search + url.hash;
    }
  } catch {
    // Invalid destinations fall back to the workspace.
  }
  return "/workspace";
}
