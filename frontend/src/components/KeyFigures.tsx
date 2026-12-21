import type { ReactNode } from "react";
import styles from "./key-figures.module.css";

export interface KeyFigure {
  label: ReactNode;
  value: ReactNode;
  /** Movement shown in cobalt, such as "+15%". */
  change?: ReactNode;
  /** Context after the change, such as "year on year". */
  detail?: ReactNode;
}

/**
 * Strip of headline figures split by hairlines: four across on wide screens,
 * two across on narrow ones. Pass figures read from saved data only.
 */
export function KeyFigures({
  figures,
  label,
}: {
  figures: KeyFigure[];
  /** Accessible name for the strip, such as "Key figures". */
  label: string;
}) {
  return (
    <dl className={styles.strip} aria-label={label}>
      {figures.map((figure, index) => (
        <div className={styles.cell} key={index}>
          <dt className={styles.label}>{figure.label}</dt>
          <dd className={styles.value}>{figure.value}</dd>
          {(figure.change || figure.detail) && (
            <dd className={styles.change}>
              {figure.change && <span>{figure.change}</span>} {figure.detail}
            </dd>
          )}
        </div>
      ))}
    </dl>
  );
}
