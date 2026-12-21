import { useId } from "react";
import type { ReactNode } from "react";
import styles from "./panel.module.css";

/** White panel with a hairline border and an optional small heading. */
export function Panel({
  label,
  as: Element = "section",
  className,
  children,
}: {
  /** Small heading at the top, such as "Question coverage". */
  label?: string;
  as?: "section" | "aside" | "div";
  className?: string;
  children: ReactNode;
}) {
  const labelId = useId();
  return (
    <Element
      className={className ? `${styles.panel} ${className}` : styles.panel}
      aria-labelledby={label ? labelId : undefined}
    >
      {label && (
        <h2 id={labelId} className={styles.label}>
          {label}
        </h2>
      )}
      {children}
    </Element>
  );
}
