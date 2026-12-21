import { lazy, Suspense } from "react";
import { Navigate, Outlet, Route, Routes, useLocation } from "react-router-dom";
import { DeskShell } from "./components/ResearchDesk";
import { LoadingPanel } from "./components/Primitives";
import { useSession } from "./features/auth/SessionProvider";
import { workspaceDestination } from "./features/auth/workspaceDestination";
import { ChangePassword } from "./pages/ChangePassword";
import { Landing } from "./pages/Landing";
import { NotFound } from "./pages/NotFound";
import { SignIn } from "./pages/SignIn";
import { ResearchProvider } from "./features/research-jobs/ResearchProvider";
const ResearchJob = lazy(() =>
  import("./pages/ResearchJob").then(({ ResearchJob }) => ({
    default: ResearchJob,
  })),
);
const CustomResearch = lazy(() =>
  import("./pages/CustomResearch").then(({ CustomResearch }) => ({
    default: CustomResearch,
  })),
);
const Workspace = lazy(() =>
  import("./pages/Workspace").then(({ Workspace }) => ({ default: Workspace })),
);

function RequireSession({
  passwordChange = false,
}: {
  passwordChange?: boolean;
}) {
  const { user, phase, message, refresh } = useSession();
  const location = useLocation();
  if (phase === "restoring") return <LoadingPanel />;
  if (phase === "unavailable")
    return (
      <DeskShell>
        <main id="main-content" tabIndex={-1} className="service-unavailable">
          <h1>Let’s reconnect.</h1>
          <p role="alert">{message}</p>
          <button
            className="button button--primary"
            onClick={() => void refresh()}
          >
            Try again
          </button>
        </main>
      </DeskShell>
    );
  if (!user)
    return (
      <Navigate
        to="/sign-in"
        replace
        state={{ from: location.pathname + location.search + location.hash }}
      />
    );
  if (user.must_change_password && !passwordChange)
    return (
      <Navigate
        to="/change-password"
        replace
        state={{ from: location.pathname + location.search + location.hash }}
      />
    );
  if (!user.must_change_password && passwordChange)
    return <Navigate to={workspaceDestination(location.state)} replace />;
  if (passwordChange) return <Outlet key={user.id} />;
  // Restoring job history or a pending submission belongs to the signed-in workspace.
  return (
    <ResearchProvider key={user.id}>
      <Suspense fallback={<LoadingPanel />}>
        <Outlet />
      </Suspense>
    </ResearchProvider>
  );
}

export function App() {
  return (
    <>
      <a
        className="skip-link"
        href="#main-content"
        onClick={(event) => {
          if (document.getElementById("main-content")) {
            event.preventDefault();
            document.getElementById("main-content")?.focus();
          }
        }}
      >
        Skip to content
      </a>
      <div>
        <Routes>
          <Route path="/" element={<Landing />} />
          <Route path="/sign-in" element={<SignIn />} />
          <Route element={<RequireSession passwordChange />}>
            <Route path="/change-password" element={<ChangePassword />} />
          </Route>
          <Route element={<RequireSession />}>
            <Route path="/workspace" element={<Workspace />} />
            <Route path="/workspace/custom" element={<CustomResearch />} />
            <Route path="/workspace/jobs/:jobId" element={<ResearchJob />} />
          </Route>
          <Route path="*" element={<NotFound />} />
        </Routes>
      </div>
    </>
  );
}
