import { useEffect, useId, useState } from "react";
import { Link, NavLink, useLocation } from "react-router-dom";
import type { ResearchAllowance } from "../api/research";
import styles from "./site-header.module.css";

/** Research Desk mark and name, linking home; it takes the surrounding `--ink`. */
export function Brand() {
  return (
    <Link className={styles.brand} to="/" aria-label="Research Desk home">
      <i className={styles.mark} aria-hidden="true">
        <i />
        <i />
        <i />
      </i>
      Research Desk
    </Link>
  );
}

export interface HeaderAction {
  label: string;
  to: string;
}

/** Header for public pages: brand, the Apple memo's tabs, and one action. */
export function PublicHeader({
  action = { label: "Sign in", to: "/sign-in" },
}: {
  /** The button-styled link on the right; defaults to **Sign in**. */
  action?: HeaderAction;
}) {
  const { pathname, hash } = useLocation();
  const questions = hash === "#questions" || hash.startsWith("#questions/");
  const current = (tab: boolean) =>
    pathname === "/" && tab ? ("page" as const) : undefined;
  return (
    <header className={styles.header}>
      <div className={`desk-width ${styles.inner}`}>
        <Brand />
        <nav className={styles.links} aria-label="Public memo">
          <Link to="/#memo" aria-current={current(!questions)}>
            Memo
          </Link>
          <Link to="/#questions" aria-current={current(questions)}>
            Questions
          </Link>
        </nav>
        <Link className={styles.action} to={action.to}>
          {action.label}
        </Link>
      </div>
    </header>
  );
}

/**
 * Header for signed-in pages. Below 760 px the navigation and account
 * controls collapse behind a **Menu** button.
 */
export function SignedInHeader({
  username,
  allowance,
  onSignOut,
  signingOut = false,
}: {
  username?: string;
  /** Saved allowance; omitted while it loads or outside the workspace. */
  allowance?: ResearchAllowance | null;
  onSignOut: () => void;
  signingOut?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const menuId = useId();
  const { pathname, hash } = useLocation();
  useEffect(() => setOpen(false), [pathname, hash]);
  return (
    <header
      className={styles.header}
      onKeyDown={(event) => {
        if (event.key === "Escape") setOpen(false);
      }}
    >
      <div className={`desk-width ${styles.inner}`}>
        <Brand />
        <button
          type="button"
          className={`${styles.action} ${styles.menuButton}`}
          aria-expanded={open}
          aria-controls={menuId}
          onClick={() => setOpen((value) => !value)}
        >
          Menu
        </button>
        <div id={menuId} className={styles.menu} data-open={open || undefined}>
          <nav className={styles.links} aria-label="Workspace navigation">
            <NavLink to="/workspace" end>
              Workspace
            </NavLink>
            <NavLink to="/workspace/custom">Custom research</NavLink>
          </nav>
          <div className={styles.account}>
            {allowance && (
              <span className={styles.allowance}>
                {allowance.remaining} of {allowance.run_limit} memos left
              </span>
            )}
            {username && (
              <span className={styles.user}>
                <span className={styles.avatar} aria-hidden="true">
                  {username.slice(0, 1).toUpperCase()}
                </span>
                {username}
              </span>
            )}
            <button
              type="button"
              className={styles.signOut}
              onClick={onSignOut}
              disabled={signingOut}
            >
              Sign out
            </button>
          </div>
        </div>
      </div>
    </header>
  );
}
