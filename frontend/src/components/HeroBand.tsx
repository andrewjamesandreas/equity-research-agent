import { useId } from "react";
import type { ReactNode } from "react";
import styles from "./hero-band.module.css";

/**
 * White band that opens a page. The kicker carries a square marker; the
 * meta line sits on a hairline below the lede. `aside` fills the right-hand
 * column, such as a chart or a submission card, and stacks below on narrow
 * screens unless `narrowHides` leaves it out.
 */
export function HeroBand({
  kicker,
  title,
  lede,
  meta,
  actions,
  aside,
  asideAlign = "center",
  narrowHides,
}: {
  kicker: ReactNode;
  /** The page's level-one heading. */
  title: ReactNode;
  lede?: ReactNode;
  meta?: ReactNode;
  /** Buttons or links below the meta line. */
  actions?: ReactNode;
  aside?: ReactNode;
  /** Aligns the aside with the middle (default) or the foot of the intro. */
  asideAlign?: "center" | "end";
  /** Parts left out below 760 px, where the page continues in one column. */
  narrowHides?: ("lede" | "meta" | "aside")[];
}) {
  const titleId = useId();
  return (
    <section className={styles.band} aria-labelledby={titleId}>
      <div
        className={`desk-width ${styles.inner}`}
        data-aside={aside ? "" : undefined}
        data-narrow-hides={narrowHides?.join(" ")}
      >
        <div className={styles.intro}>
          <p className={styles.kicker}>
            <i aria-hidden="true" />
            {kicker}
          </p>
          <h1 id={titleId} className={styles.title}>
            {title}
          </h1>
          {lede && <p className={styles.lede}>{lede}</p>}
          {meta && <p className={styles.meta}>{meta}</p>}
          {actions && <div className={styles.actions}>{actions}</div>}
        </div>
        {aside && (
          <div className={styles.aside} data-align={asideAlign}>
            {aside}
          </div>
        )}
      </div>
    </section>
  );
}
