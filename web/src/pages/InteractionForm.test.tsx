// @vitest-environment jsdom

import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { InteractionForm } from "./InteractionForm.js";

const runId = "a".repeat(32);
let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => {
    root.unmount();
  });
  container.remove();
  vi.unstubAllGlobals();
});

function renderForm({ required = true, multi = false } = {}) {
  const post = vi.fn(() => Promise.resolve(Response.json({ revision: 8 })));
  vi.stubGlobal("fetch", post);
  const onReceipt = vi.fn();
  act(() => {
    root.render(
      <InteractionForm
        profile="stage"
        runId={runId}
        revision={7}
        csrf="test-csrf"
        onReceipt={onReceipt}
        interaction={{
          claim_id: "claim-1",
          interaction_id: "offer-1",
          kind: "input",
          reason: "Record a choice",
          task_name: "Review",
          questions: [
            {
              kind: multi ? "multi_select" : "single_select",
              question: "Which option?",
              choices: ["Preset"],
              allow_other: true,
              required,
            },
          ],
        }}
      />,
    );
  });
  return { post, onReceipt };
}

function control<T extends HTMLElement>(
  selector: string,
  type: abstract new () => T,
): T {
  const element = container.querySelector(selector);
  if (!(element instanceof type))
    throw new Error(`Missing control: ${selector}`);
  return element;
}

function input(selector: string) {
  return control(selector, HTMLInputElement);
}

function click(element: HTMLElement) {
  act(() => {
    element.click();
  });
}

async function submit() {
  await act(() => {
    control('button[type="submit"]', HTMLButtonElement).click();
    return Promise.resolve();
  });
}

function expectAnswer(
  post: ReturnType<typeof renderForm>["post"],
  values: string[],
) {
  expect(post).toHaveBeenCalledExactlyOnceWith(
    `/api/v1/profiles/stage/runs/${runId}/interactions/offer-1/answer`,
    expect.objectContaining({
      method: "POST",
      body: JSON.stringify({
        expected_revision: 7,
        claim_id: "claim-1",
        kind: "input",
        answers: { "0": values },
      }),
    }),
  );
}

describe("InteractionForm Other answers", () => {
  const presetRadio = 'input[value="Preset"]';
  const otherRadio = 'input[type="radio"]:not([value="Preset"])';
  const writeInField = 'input[type="text"]';

  it("switches from a preset to Other and submits only the write-in", async () => {
    const { post, onReceipt } = renderForm();
    const preset = input(presetRadio);
    expect(container.querySelector(writeInField)).toBeNull();
    click(preset);
    expect(preset.checked).toBe(true);
    click(input(otherRadio));
    expect(preset.checked).toBe(false);
    const writeIn = input(writeInField);
    writeIn.value = "A custom choice";
    await submit();

    expectAnswer(post, ["A custom choice"]);
    expect(onReceipt).toHaveBeenCalledExactlyOnceWith(8);
  });

  it.each(["", "   "])(
    "rejects a selected Other with %j even when the question is optional",
    async (blank) => {
      const { post } = renderForm({ required: false });
      click(input(otherRadio));
      const writeIn = input(writeInField);
      writeIn.value = blank;
      await submit();
      expect(post).not.toHaveBeenCalled();
      expect(control('[role="alert"]', HTMLElement).textContent).toBe(
        "Check the answer for question 1.",
      );

      writeIn.value = "Corrected";
      await submit();
      expectAnswer(post, ["Corrected"]);
    },
  );

  it("switches back to a preset without submitting the old write-in", async () => {
    const { post } = renderForm();
    const other = input(otherRadio);
    click(other);
    input(writeInField).value = "An abandoned write-in";
    click(input(presetRadio));
    expect(other.checked).toBe(false);
    expect(container.querySelector(writeInField)).toBeNull();
    await submit();

    expectAnswer(post, ["Preset"]);
  });

  it("still allows a multi-select preset and a write-in together", async () => {
    const { post } = renderForm({ multi: true });
    click(input(presetRadio));
    expect(container.querySelector(writeInField)).toBeNull();
    act(() => {
      control(".disclosure-toggle", HTMLButtonElement).click();
    });
    input(writeInField).value = "Also this";
    await submit();

    expectAnswer(post, ["Preset", "Also this"]);
  });
});
