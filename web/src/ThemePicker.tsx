import { useLayoutEffect, useState } from "react";
import { dashboardBase } from "./route.js";

type Theme = "system" | "light" | "dark";

function themeKey() {
  return `evolis-dashboard-theme:${dashboardBase()}`;
}

function initialTheme(): Theme {
  try {
    const stored = window.sessionStorage.getItem(themeKey());
    if (stored === "light" || stored === "dark") return stored;
  } catch {
    // The picker still works when browser storage is unavailable.
  }
  return "system";
}

export function ThemePicker() {
  const [theme, setTheme] = useState(initialTheme);
  useLayoutEffect(() => {
    document.documentElement.dataset.theme = theme;
    return () => {
      delete document.documentElement.dataset.theme;
    };
  }, [theme]);

  return (
    <label className="flex items-center gap-2 text-sm text-slate-600">
      Theme
      <select
        value={theme}
        onChange={(event) => {
          const value = event.currentTarget.value;
          if (value !== "system" && value !== "dark" && value !== "light")
            return;
          setTheme(value);
          try {
            window.sessionStorage.setItem(themeKey(), value);
          } catch {
            // The current page can use the selection without persisting it.
          }
        }}
      >
        <option value="system">System</option>
        <option value="light">Light</option>
        <option value="dark">Dark</option>
      </select>
    </label>
  );
}
