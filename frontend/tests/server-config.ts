function port(value: string | undefined, fallback: number): number {
  const parsed = value === undefined ? fallback : Number(value);
  if (!Number.isInteger(parsed) || parsed < 1024 || parsed > 65535) {
    throw new Error(
      "Browser test ports must be integers between 1024 and 65535",
    );
  }
  return parsed;
}

export const frontendPort = port(process.env.FRONTEND_TEST_PORT, 4173);
export const apiPort = port(process.env.FRONTEND_API_TEST_PORT, 8102);
if (frontendPort === apiPort)
  throw new Error("Frontend and API test ports must differ");
export const baseURL = `https://127.0.0.1:${frontendPort}`;
export const apiURL = `http://127.0.0.1:${apiPort}`;
