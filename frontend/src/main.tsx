import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import "@fontsource/schibsted-grotesk/latin-400.css";
import "@fontsource/schibsted-grotesk/latin-500.css";
import "@fontsource/schibsted-grotesk/latin-600.css";
import { App } from "./App";
import { SessionProvider } from "./features/auth/SessionProvider";
import "./styles.css";
import "./components/research-desk.css";

document
  .querySelector('meta[name="theme-color"]')
  ?.setAttribute(
    "content",
    getComputedStyle(document.documentElement).backgroundColor,
  );
const root = document.getElementById("root");
if (!root) throw new Error("Application root is missing");
createRoot(root).render(
  <StrictMode>
    <BrowserRouter>
      <SessionProvider>
        <App />
      </SessionProvider>
    </BrowserRouter>
  </StrictMode>,
);
