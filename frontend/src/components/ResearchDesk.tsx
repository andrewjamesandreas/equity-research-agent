import type { ReactNode } from "react";
import { PublicHeader } from "./SiteHeader";
import { SiteFooter } from "./SiteFooter";

/** Page frame: a header (public by default), the page, and the footer. */
export function DeskShell({
  children,
  header = <PublicHeader />,
}: {
  children: ReactNode;
  header?: ReactNode;
}) {
  return (
    <div className="research-desk">
      {header}
      {children}
      <SiteFooter />
    </div>
  );
}
