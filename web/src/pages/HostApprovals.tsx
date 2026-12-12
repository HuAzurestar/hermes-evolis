import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import type { components } from "../api.js";
import { hostApproval } from "../api/hostApprovals.js";
import { buttonClass } from "./readViews.js";

type Offer = components["schemas"]["HostApprovalOffer"];
type Choice = Offer["choices"][number];

type Props = { profile: string; runId: string; revision: number; csrf: string };

export function HostApprovals(props: Props) {
  const client = useQueryClient();
  const [selection, setSelection] = useState<{
    offer: Offer;
    choice: Choice;
  }>();
  const inspect = useMutation({
    retry: false,
    mutationFn: () =>
      hostApproval(props, "inspect", { expected_revision: props.revision }),
  });
  const respond = useMutation({
    retry: false,
    mutationFn: ({ offer, choice }: NonNullable<typeof selection>) =>
      hostApproval(props, "respond", {
        expected_revision: props.revision,
        request_id: offer.request_id,
        instance_id: offer.instance_id,
        authority_epoch: offer.authority_epoch,
        choice,
      }),
    onSettled: () => {
      setSelection(undefined);
      inspect.reset();
      void client.invalidateQueries({
        queryKey: [props.profile, "run", props.runId],
      });
      void client.invalidateQueries({ queryKey: [props.profile, "runs"] });
    },
  });
  const busy = inspect.isPending || respond.isPending;
  return (
    <section aria-label="Host approvals" className="space-y-2">
      <p>
        Host approval is separate from a Run approval or Input Request. Match
        the prompt in the bound host before responding.
      </p>
      <button
        type="button"
        className={buttonClass}
        disabled={busy}
        onClick={() => {
          setSelection(undefined);
          respond.reset();
          inspect.mutate();
        }}
      >
        Inspect host approvals
      </button>
      {inspect.data?.status === "unavailable" && (
        <p role="status">Host approvals cannot be verified for this session.</p>
      )}
      {inspect.data?.status === "ready" &&
        inspect.data.approvals.length === 0 && (
          <p role="status">No supported host approvals are pending.</p>
        )}
      {inspect.data?.approvals.map((offer) => (
        <div key={offer.request_id} className="space-y-1">
          <p className="wrap-anywhere">
            Host prompt <code>{offer.request_id}</code>
          </p>
          {offer.choices.map((choice) => (
            <button
              key={choice}
              type="button"
              className={buttonClass}
              disabled={busy}
              onClick={() => {
                setSelection({ offer, choice });
              }}
            >
              {choice === "once" ? "Allow once" : "Deny"}
            </button>
          ))}
        </div>
      ))}
      {selection && (
        <div className="space-y-1">
          <p className="wrap-anywhere">
            Confirm only if you matched host prompt{" "}
            <code>{selection.offer.request_id}</code> in the original session.
          </p>
          <button
            type="button"
            className={buttonClass}
            disabled={busy}
            onClick={() => {
              respond.mutate(selection);
            }}
          >
            {selection.choice === "once"
              ? "Confirm allow once"
              : "Confirm deny"}
          </button>{" "}
          <button
            type="button"
            className={buttonClass}
            disabled={busy}
            onClick={() => {
              setSelection(undefined);
            }}
          >
            Back
          </button>
        </div>
      )}
      {(inspect.isError || respond.isError) && (
        <p role="alert">{(respond.error ?? inspect.error)?.message}</p>
      )}
      {respond.data && (
        <p role="status">
          {respond.data.status === "resolved"
            ? "Host confirmed the prompt was resolved."
            : "No confirmed resolution. Inspect the host before retrying."}
        </p>
      )}
    </section>
  );
}
