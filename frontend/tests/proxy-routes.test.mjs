import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { loadConfigFromFile } from "vite";

test("development and deployment proxy the same browser API prefixes and subpaths", async () => {
  const vite = await loadConfigFromFile(
    { command: "serve", mode: "development" },
    fileURLToPath(new URL("../vite.config.ts", import.meta.url)),
  );
  const prefixes = Object.keys(vite.config.server.proxy);
  assert.ok(prefixes.length);
  const caddy = await readFile(
    new URL("../../deploy/Caddyfile", import.meta.url),
    "utf8",
  );
  const matcher = caddy.match(/^\s*@browser path (.+)$/m);
  assert.ok(matcher, "Expected the browser API matcher in Caddy");
  assert.match(
    caddy,
    /handle\s+@browser\s*\{\s*reverse_proxy\s+api:8000\s*\}/,
    "Expected Caddy to forward the browser matcher to the API",
  );
  const paths = matcher[1].trim().split(/\s+/).sort();
  assert.deepEqual(
    paths,
    prefixes.flatMap((prefix) => [prefix, prefix + "/*"]).sort(),
  );
});
