import type { ReactNode } from "react";

export function WorkbenchShell({
  rail,
  children,
  context,
  railLabel = "Selection",
  contextLabel = "Context",
}: {
  rail: ReactNode;
  children: ReactNode;
  context: ReactNode;
  railLabel?: string;
  contextLabel?: string;
}) {
  return (
    <div className="workbench">
      <aside className="workbench-rail" aria-label={railLabel}>
        {rail}
      </aside>
      <div className="workbench-main">{children}</div>
      <aside className="workbench-context" aria-label={contextLabel}>
        {context}
      </aside>
    </div>
  );
}
