import { useState } from "react";
import type { FormEvent } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { errorMessage } from "../api/client";
import { Arrow, Feedback } from "../components/Primitives";
import { useSession } from "../features/auth/SessionProvider";
import { workspaceDestination } from "../features/auth/workspaceDestination";
import { AccountShell } from "./AccountShell";

export function ChangePassword() {
  const { user, changePassword, signOut } = useSession();
  const [oldPassword, setOldPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [leaving, setLeaving] = useState(false);
  const navigate = useNavigate();
  const location = useLocation();
  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (newPassword !== confirmation) {
      setError("The new passwords do not match.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await changePassword(oldPassword, newPassword, confirmation);
      setOldPassword("");
      setNewPassword("");
      setConfirmation("");
      navigate(workspaceDestination(location.state), { replace: true });
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusy(false);
    }
  };
  const leave = async () => {
    setLeaving(true);
    try {
      await signOut();
    } catch {
      /* The session provider shows the failure on the sign-in screen. */
    } finally {
      navigate("/sign-in", { replace: true });
    }
  };
  return (
    <AccountShell
      statement="One step before your desk."
      lede="Replace the temporary password from your invitation. You will go straight to your workspace afterwards."
      title="Change your password"
    >
      {error && <Feedback kind="error">{error}</Feedback>}
      <form onSubmit={(event) => void submit(event)}>
        <label htmlFor="old-password">Current password</label>
        <input
          id="old-password"
          name="current-password"
          type="password"
          autoComplete="current-password"
          required
          value={oldPassword}
          onChange={(event) => setOldPassword(event.target.value)}
          disabled={busy}
        />
        <label htmlFor="new-password">New password</label>
        <input
          id="new-password"
          name="new-password"
          type="password"
          autoComplete="new-password"
          required
          minLength={8}
          maxLength={128}
          aria-describedby="password-help"
          value={newPassword}
          onChange={(event) => setNewPassword(event.target.value)}
          disabled={busy}
        />
        <p id="password-help" className="field-help">
          At least eight characters.
        </p>
        <label htmlFor="confirm-password">Confirm new password</label>
        <input
          id="confirm-password"
          name="confirm-password"
          type="password"
          autoComplete="new-password"
          required
          minLength={8}
          maxLength={128}
          value={confirmation}
          onChange={(event) => setConfirmation(event.target.value)}
          disabled={busy}
        />
        <button
          className="button button--primary form-submit"
          type="submit"
          disabled={busy}
        >
          {busy ? "Updating password…" : "Save password and continue"}
          <Arrow />
        </button>
      </form>
      <p className="access-note">
        Signed in as {user?.username}. Not you?{" "}
        <button
          type="button"
          className="inline-button"
          onClick={() => void leave()}
          disabled={leaving}
        >
          Sign out
        </button>
      </p>
    </AccountShell>
  );
}
