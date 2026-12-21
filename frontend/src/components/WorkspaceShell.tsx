import type { ReactNode } from "react";
import { useNavigate } from "react-router-dom";
import { useState } from "react";
import type { ResearchAllowance } from "../api/research";
import { useSession } from "../features/auth/SessionProvider";
import { DeskShell } from "./ResearchDesk";
import { SignedInHeader } from "./SiteHeader";

export function WorkspaceShell({
  children,
  allowance,
}: {
  children: ReactNode;
  /** Remaining allowance for the header; omitted before workspace access. */
  allowance?: ResearchAllowance | null;
}) {
  const { user, signOut } = useSession();
  const [leaving, setLeaving] = useState(false);
  const navigate = useNavigate();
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
    <DeskShell
      header={
        <SignedInHeader
          username={user?.username}
          allowance={allowance}
          onSignOut={() => void leave()}
          signingOut={leaving}
        />
      }
    >
      {children}
    </DeskShell>
  );
}
