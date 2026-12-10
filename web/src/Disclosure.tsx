import { useId, useState, type ReactNode } from "react";

// Keep unopened children unmounted: expanding a panel is the read boundary.
export function Disclosure({
  title,
  children,
  className,
  onOpenChange,
}: {
  title: ReactNode;
  children: ReactNode | ((open: boolean) => ReactNode);
  className?: string;
  onOpenChange?: (open: boolean) => void;
}) {
  const id = useId();
  const [open, setOpen] = useState(false);
  return (
    <div className={className}>
      <button
        className="disclosure-toggle"
        type="button"
        aria-expanded={open}
        aria-controls={id}
        onClick={() => {
          setOpen(!open);
          onOpenChange?.(!open);
        }}
      >
        {title}
      </button>
      <div id={id} hidden={!open}>
        {open && (typeof children === "function" ? children(open) : children)}
      </div>
    </div>
  );
}
