import { Disclosure } from "../Disclosure.js";
import { useEffect, useState, type SubmitEvent } from "react";
import type { components } from "../api.js";
import { answerInteraction } from "../api/client.js";
import { buttonClass } from "./readViews.js";

type Interaction =
  components["schemas"]["Approval"] | components["schemas"]["InputRequest"];
type Question = components["schemas"]["InputQuestion"];
type Answer =
  | components["schemas"]["ApprovalAnswer"]
  | components["schemas"]["InputAnswer"];

// Preset choices are nonempty, so this cannot collide with a real answer.
const otherChoice = "";

function QuestionFields({
  question,
  index,
}: {
  question: Question;
  index: number;
}) {
  const name = `answer-${index}`;
  const multi = question.kind === "multi_select";
  const singleWithOther =
    question.kind === "single_select" && question.allow_other;
  const [otherSelected, setOtherSelected] = useState(false);
  return (
    <fieldset className="space-y-2">
      <legend>{question.question}</legend>
      {question.kind === "text_input" ? (
        <textarea
          aria-label={question.question}
          name={name}
          required={question.required}
          maxLength={4096}
        />
      ) : (
        <>
          {question.choices.map((choice) => (
            <label className="block" key={choice}>
              <input
                type={multi ? "checkbox" : "radio"}
                name={name}
                value={choice}
                required={!multi && !question.allow_other && question.required}
                onChange={
                  singleWithOther
                    ? () => {
                        setOtherSelected(false);
                      }
                    : undefined
                }
              />{" "}
              {choice}
            </label>
          ))}
          {singleWithOther && (
            <label className="block">
              <input
                type="radio"
                name={name}
                value={otherChoice}
                onChange={() => {
                  setOtherSelected(true);
                }}
              />{" "}
              Other (write in)
            </label>
          )}
          {singleWithOther && otherSelected && (
            <label className="block">
              Specify Other{" "}
              <input name={`other-${index}`} type="text" maxLength={4096} />
            </label>
          )}
          {multi && question.allow_other && (
            <Disclosure title="Other (optional write-in)">
              <label className="block">
                Other{" "}
                <input name={`other-${index}`} type="text" maxLength={4096} />
              </label>
            </Disclosure>
          )}
        </>
      )}
    </fieldset>
  );
}

function inputValues(questions: Question[], fields: FormData) {
  return Object.fromEntries(
    questions
      .map((question, index) => {
        const selected = fields
          .getAll(`answer-${index}`)
          .map(String)
          .filter(Boolean);
        const other = fields.get(`other-${index}`);
        const writeInSelected =
          question.kind === "single_select" &&
          question.allow_other &&
          fields.get(`answer-${index}`) === otherChoice;
        const values =
          (writeInSelected ||
            (question.kind === "multi_select" && question.allow_other)) &&
          typeof other === "string" &&
          other
            ? [...selected, other]
            : selected;
        if (
          (writeInSelected && !values[0]?.trim()) ||
          (question.required && !values.length) ||
          (question.kind !== "multi_select" && values.length > 1)
        ) {
          throw new Error(
            `Check the answer for question ${String(index + 1)}.`,
          );
        }
        return [String(index), values] as const;
      })
      .filter(([, values]) => values.length > 0),
  );
}

export function InteractionForm({
  profile,
  runId,
  revision,
  interaction,
  csrf,
  onReceipt,
}: {
  profile: string;
  runId: string;
  revision: number;
  interaction: Interaction;
  csrf: string;
  onReceipt: (revision: number) => void;
}) {
  const [status, setStatus] = useState<"ready" | "sending" | "review">("ready");
  const [message, setMessage] = useState("");
  const [checkedAt, setCheckedAt] = useState(() => Date.now());
  const deadline =
    interaction.kind === "approval" && interaction.expires_at !== null
      ? Date.parse(interaction.expires_at)
      : Infinity;
  const expired = deadline <= checkedAt;

  useEffect(() => {
    if (!Number.isFinite(deadline)) return;
    let timer: number;
    function checkDeadline() {
      const now = Date.now();
      const remaining = deadline - now;
      if (remaining <= 0) setCheckedAt(now);
      else
        timer = window.setTimeout(
          checkDeadline,
          Math.min(remaining, 2147483647),
        );
    }
    checkDeadline();
    return () => {
      window.clearTimeout(timer);
    };
  }, [deadline]);

  async function submit(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault();
    if (status !== "ready") return;
    // Background tabs can delay timers; recheck before sending any answer.
    const now = Date.now();
    if (deadline <= now) {
      setCheckedAt(now);
      return;
    }
    const submitter = event.nativeEvent.submitter;
    const base = {
      expected_revision: revision,
      claim_id: interaction.claim_id,
    };
    let answer: Answer;
    if (interaction.kind === "approval") {
      const decision = submitter?.getAttribute("value");
      if (decision !== "approve" && decision !== "decline") return;
      answer = { ...base, kind: "approval", decision };
    } else {
      try {
        answer = {
          ...base,
          kind: "input",
          answers: inputValues(
            interaction.questions,
            new FormData(event.currentTarget),
          ),
        };
      } catch (error) {
        setMessage(
          error instanceof Error ? error.message : "Check your answers.",
        );
        return;
      }
    }
    setStatus("sending");
    setMessage("");
    try {
      const receipt = await answerInteraction(
        profile,
        runId,
        interaction.interaction_id,
        answer,
        csrf,
      );
      onReceipt(receipt.revision);
    } catch (error) {
      setMessage(
        error instanceof Error
          ? error.message
          : "Check the current Run before trying again.",
      );
    } finally {
      setStatus("review");
    }
  }

  if (expired && status === "ready") {
    return (
      <p role="status">
        Approval offer expired. Refresh the Run to check for a new request or an
        available recovery action.
      </p>
    );
  }

  return (
    <form
      className="space-y-3"
      autoComplete="off"
      onSubmit={(event) => {
        void submit(event);
      }}
    >
      <fieldset className="space-y-3" disabled={status !== "ready"}>
        {interaction.kind === "approval" ? (
          <div className="flex gap-3">
            <button className={buttonClass} type="submit" value="decline">
              Decline
            </button>
            <button
              className={`${buttonClass} dashboard-primary`}
              type="submit"
              value="approve"
            >
              Approve
            </button>
          </div>
        ) : (
          <>
            {interaction.questions.map((question, index) => (
              <QuestionFields
                key={`${String(index)}:${question.question}`}
                question={question}
                index={index}
              />
            ))}
            <button
              className={`${buttonClass} dashboard-primary`}
              type="submit"
            >
              Submit answer
            </button>
          </>
        )}
      </fieldset>
      {status === "sending" && <p role="status">Submitting…</p>}
      {message && <p role="alert">{message}</p>}
      {status === "review" && message && (
        <button
          className={buttonClass}
          type="button"
          onClick={() => {
            window.location.reload();
          }}
        >
          Reload current Run
        </button>
      )}
    </form>
  );
}
