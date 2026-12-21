import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import basicSsl from "@vitejs/plugin-basic-ssl";

import { browserApiPrefixes } from "./src/api/routes";

const apiTarget = process.env.RESEARCH_API_TARGET ?? "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [react(), basicSsl()],
  server: {
    strictPort: true,
    proxy: Object.fromEntries(
      browserApiPrefixes.map((path) => [
        path,
        { target: apiTarget, changeOrigin: false },
      ]),
    ),
  },
});
