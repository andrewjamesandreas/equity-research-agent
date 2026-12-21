// Browser requests and the development proxy share these top-level API paths.
export const browserApiPrefixes = [
  "/auth",
  "/trial",
  "/research-jobs",
  "/research-allowance",
  "/research-job-submissions",
  "/analyze",
] as const;

type Prefix = (typeof browserApiPrefixes)[number];
export type BrowserApiPath =
  Prefix | `${Prefix}/${string}` | `${Prefix}?${string}`;
