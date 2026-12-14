// @vitest-environment jsdom
import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import { it, expect, vi } from "vitest";
import { Simulation } from "./Simulation.js";

it("keeps project, train, focused tile and simulated receipts separate without traffic", () => {
  const container = document.createElement("div");
  const root = createRoot(container);
  const traffic = vi.fn();
  vi.stubGlobal("fetch", traffic);
  const exit = vi.fn();
  const select = (label: string) =>
    container.querySelector<HTMLSelectElement>(`select[aria-label="${label}"]`);
  const choose = (label: string, index: number) => {
    const field = select(label);
    if (!field) throw new Error(label);
    flushSync(() => {
      field.selectedIndex = index;
      field.dispatchEvent(new Event("change", { bubbles: true }));
    });
  };
  try {
    flushSync(() => {
      root.render(<Simulation exit={exit} />);
    });
    choose("模拟场景", 1);
    expect(container.textContent).toContain("M 占用");
    flushSync(() => {
      container
        .querySelector<HTMLButtonElement>('[data-lane="3"]:last-child')
        ?.click();
    });
    const choice = container.querySelector(".tw-inspector")?.textContent;
    expect(choice).toContain("共享");
    choose("列车", 1);
    expect(select("模拟场景")?.value).toBe("0");
    choose("项目", 1);
    expect(select("列车")?.textContent).not.toContain("TRN-007");
    expect(container.textContent).toContain("TRN-012");
    choose("列车", 1);
    expect(container.textContent).toContain("TRN-016");
    choose("项目", 0);
    expect(select("模拟场景")?.value).toBe("1");
    expect(container.querySelector(".tw-inspector")?.textContent).toBe(choice);
    for (const step of [2, 3, 4]) {
      choose("模拟场景", step);
      expect(container.querySelectorAll('[data-lane="2"]')).toHaveLength(
        step === 3 ? 0 : 1,
      );
      expect(
        Array.from(container.querySelectorAll('[data-lane="1"]'))
          .at(-1)
          ?.textContent.includes("验证中"),
      ).toBe(step !== 4);
    }
    expect(traffic).not.toHaveBeenCalled();
    expect(exit).not.toHaveBeenCalled();
  } finally {
    root.unmount();
    vi.unstubAllGlobals();
  }
});
