import { useEffect, useState } from "react";
import type { ReactNode } from "react";
import { Brand } from "../components/SiteHeader";
import { applePublication } from "./apple/publication";
import styles from "./account-shell.module.css";

/**
 * Split account screen: a dark statement panel beside the form. Below 760 px
 * the form stacks under a short statement.
 */
export function AccountShell({
  statement,
  lede,
  figures = false,
  title,
  description,
  children,
}: {
  /** Large statement in the dark panel. */
  statement: ReactNode;
  /** Supporting line under the statement; hidden on narrow screens. */
  lede: ReactNode;
  /** Show figures read from the saved Apple example. */
  figures?: boolean;
  title: string;
  description?: string;
  children: ReactNode;
}) {
  return (
    <div className={styles.page}>
      <aside className={styles.statement} aria-label="About Research Desk">
        <Brand />
        <div className={styles.pitch}>
          <p className={styles.headline}>{statement}</p>
          <p className={styles.lede}>{lede}</p>
          {figures && <PublicExampleFigures />}
        </div>
        <p className={styles.sources}>
          Sources: SEC EDGAR filings and Financial Modeling Prep
        </p>
      </aside>
      <main id="main-content" tabIndex={-1} className={styles.main}>
        <section className={styles.form} aria-labelledby="account-title">
          <h1 id="account-title">{title}</h1>
          {description && <p className={styles.description}>{description}</p>}
          {children}
        </section>
      </main>
    </div>
  );
}

interface Figure {
  value: number;
  label: string;
}

/** Counts from the saved Apple example; hidden until loaded or if loading fails. */
function PublicExampleFigures() {
  const [figures, setFigures] = useState<Figure[]>();
  useEffect(() => {
    let current = true;
    const { filings, questions, sourceLabel } = applePublication;
    questions()
      .then((saved) => {
        if (!current || saved.length === 0) return;
        const forms = [...new Set(filings.map((filing) => filing.form))];
        setFigures([
          { value: saved.length, label: "research questions per memo" },
          {
            value: saved.filter((q) => q.status === "answered").length,
            label: `answered in full for ${sourceLabel}`,
          },
          {
            value: filings.length,
            label: `filings cited, ${forms.join(" and ")}`,
          },
        ]);
      })
      .catch(() => undefined);
    return () => {
      current = false;
    };
  }, []);
  if (!figures) return null;
  return (
    <dl className={styles.figures} aria-label="Public Apple example">
      {figures.map((figure) => (
        <div key={figure.label}>
          <dt>{figure.label}</dt>
          <dd>{figure.value}</dd>
        </div>
      ))}
    </dl>
  );
}
