import styles from "./site-footer.module.css";

/** Footer naming where saved research figures come from. */
export function SiteFooter() {
  return (
    <footer className={styles.footer}>
      <div className={`desk-width ${styles.inner}`}>
        <span>Research Desk</span>
        <span>Sources: SEC EDGAR filings and Financial Modeling Prep</span>
      </div>
    </footer>
  );
}
