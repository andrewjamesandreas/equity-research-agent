import { useState } from "react";
import type { FormEvent } from "react";
import { Link, Navigate, useLocation, useNavigate } from "react-router-dom";
import { ApiError, errorMessage } from "../api/client";
import { Arrow, Feedback, LoadingPanel } from "../components/Primitives";
import { AccountShell } from "./AccountShell";
import { useSession } from "../features/auth/SessionProvider";
import { workspaceDestination } from "../features/auth/workspaceDestination";

export function SignIn() {
  const { user, phase, notice, signIn, refresh, message } = useSession();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const location = useLocation();
  const navigate = useNavigate();
  const target = workspaceDestination(location.state);

  if (phase === "restoring") return <LoadingPanel />;
  if (user)
    return (
      <Navigate
        to={user.must_change_password ? "/change-password" : target}
        replace
        state={{ from: target }}
      />
    );

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const identity = await signIn(username.trim(), password);
      setPassword("");
      navigate(identity.must_change_password ? "/change-password" : target, {
        replace: true,
        state: { from: target },
      });
    } catch (failure) {
      setError(
        failure instanceof ApiError && failure.status === 401
          ? "The username or password is incorrect. Please try again."
          : errorMessage(failure),
      );
    } finally {
      setBusy(false);
    }
  };

  return (
    <AccountShell
      statement={
        <>
          Research memos you can audit, <br />
          line by line.
        </>
      }
      lede="Every claim links to the filing passage behind it. Quotes are checked against the stored text, and the maths runs in code."
      figures
      title="Sign in"
      description="Use the credentials provided by the operator who invited you."
    >
      {notice && <Feedback kind={notice.kind}>{notice.message}</Feedback>}
      {phase === "unavailable" && (
        <Feedback kind="error">
          {message}{" "}
          <button className="inline-button" onClick={() => void refresh()}>
            Retry session check
          </button>
        </Feedback>
      )}
      {error && <Feedback kind="error">{error}</Feedback>}
      <form onSubmit={(event) => void submit(event)}>
        <label htmlFor="username">Username</label>
        <input
          id="username"
          name="username"
          autoComplete="username"
          required
          maxLength={30}
          value={username}
          onChange={(event) => setUsername(event.target.value)}
          disabled={busy}
        />
        <label htmlFor="password">Password</label>
        <input
          id="password"
          name="password"
          type="password"
          autoComplete="current-password"
          required
          value={password}
          onChange={(event) => setPassword(event.target.value)}
          disabled={busy}
        />
        <button
          className="button button--primary form-submit"
          disabled={busy}
          type="submit"
        >
          {busy ? "Signing in…" : "Sign in"}
          <Arrow />
        </button>
      </form>
      <p className="access-note">
        Need access or a password reset? Contact the operator who invited you.
        Or <Link to="/">read the public Apple example</Link>.
      </p>
    </AccountShell>
  );
}
