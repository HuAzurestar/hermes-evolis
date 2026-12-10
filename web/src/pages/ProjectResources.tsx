import { Disclosure } from "../Disclosure.js";
import { useMutation } from "@tanstack/react-query";
import { getProjectEditor, projectResources } from "../api/client.js";
import { buttonClass } from "./readViews.js";

interface Props {
  profile: string;
  project: string;
  csrf: string;
}

export function ProjectResources({ profile, project, csrf }: Props) {
  const discover = useMutation({
    retry: false,
    mutationFn: async () => {
      const { revision } = await getProjectEditor(profile, project);
      return {
        revision,
        result: await projectResources(
          profile,
          { project, revision, action: "discover" },
          csrf,
        ),
      };
    },
  });
  const save = useMutation({
    retry: false,
    mutationFn: (revision: string) =>
      projectResources(profile, { project, revision, action: "import" }, csrf),
    onSettled: () => {
      discover.reset();
    },
  });
  const pending = discover.isPending || save.isPending;
  const plan = discover.data;
  const result = save.data ?? plan?.result;
  return (
    <section className="space-y-2" aria-label="Multica resources">
      <button
        className={buttonClass}
        type="button"
        disabled={pending}
        onClick={() => {
          save.reset();
          discover.mutate();
        }}
      >
        Discover Multica resources
      </button>
      {result && (
        <>
          <p className="wrap-anywhere">Workspace: {result.workspace_id}</p>
          <Disclosure
            title={
              <>
                {" "}
                Resource IDs: {result.agent_ids.length} agents,{" "}
                {result.runtime_ids.length} runtimes{" "}
              </>
            }
          >
            <p>Agents: {result.agent_ids.join(", ") || "None"}</p>
            <p>Runtimes: {result.runtime_ids.join(", ") || "None"}</p>
          </Disclosure>
        </>
      )}
      {plan && (
        <>
          <p>
            Import queries the saved workspace again and stores IDs only. It
            grants no permissions.
          </p>
          <button
            className={buttonClass}
            type="button"
            disabled={pending}
            onClick={() => {
              save.mutate(plan.revision);
            }}
          >
            Refresh and import resource IDs
          </button>
        </>
      )}
      {save.isSuccess && <p role="status">Multica resource IDs imported.</p>}
      {(discover.error ?? save.error) && (
        <p role="alert">{(discover.error ?? save.error)?.message}</p>
      )}
    </section>
  );
}
