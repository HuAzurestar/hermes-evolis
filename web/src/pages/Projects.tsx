import { useState } from "react";
import { WorkflowProjectsFrame } from "./WorkflowGraph.js";
import { AssetInventory } from "./AssetInventory.js";
import { useQuery } from "@tanstack/react-query";
import { listProjects } from "../api/client.js";
import { dashboardMeta, profileScope } from "../route.js";
import { ProjectEditor } from "./ProjectEditor.js";
import { ProjectResources } from "./ProjectResources.js";
import { linkClass, ReadError } from "./readViews.js";

interface Props {
  profile: string;
  root: string;
}

export default function Projects({ profile, root }: Props) {
  const [mode, setMode] = useState<"projects" | "workflows">("projects");
  const csrf = dashboardMeta("csrf");
  const projects = useQuery({
    queryKey: [profile, "projects"],
    queryFn: () => listProjects(profile),
    enabled: mode === "projects",
  });
  return (
    <section className="space-y-4">
      <h1 className="text-2xl font-semibold">Workflows &amp; Projects</h1>
      <WorkflowProjectsFrame tab={mode} setTab={setMode}>
        {mode === "workflows" ? (
          <AssetInventory profile={profile} scope={profileScope(root)} />
        ) : (
          <div className="space-y-4">
            <a className={linkClass} href={`${profileScope(root)}/projects`}>
              Open legacy project management
            </a>
            {projects.isPending && <p role="status">Loading projects…</p>}
            {projects.isError && (
              <ReadError
                message="Could not load projects."
                retry={() => {
                  void projects.refetch();
                }}
              />
            )}
            {projects.data?.items.length === 0 && (
              <p>No projects registered.</p>
            )}
            {csrf && projects.data && (
              <ProjectEditor key={profile} profile={profile} csrf={csrf} />
            )}
            {projects.data?.items.map((item) => (
              <article
                key={item.project_id}
                className="space-y-2 rounded border border-slate-200 p-3"
              >
                <h2 className="font-semibold">{item.project_id}</h2>
                {projects.data.default_project === item.project_id && (
                  <p>Default project</p>
                )}
                <dl className="space-y-1 break-all">
                  {Object.entries(item.repositories).map(
                    ([alias, repository]) => (
                      <div key={alias}>
                        <dt>{alias}</dt>
                        <dd>{repository}</dd>
                      </div>
                    ),
                  )}
                </dl>
                <p>
                  Workflow configurations:{" "}
                  {item.workflow_configs.join(", ") || "None"}
                </p>
                <p>Multica routes: {item.tracker_routes}</p>
                {csrf && item.tracker_workspaces > 1 && (
                  <p>
                    Resource discovery requires exactly one configured Multica
                    workspace.
                  </p>
                )}
                {csrf && item.tracker_workspaces === 1 && (
                  <ProjectResources
                    key={`${profile}:${item.project_id}:resources`}
                    profile={profile}
                    project={item.project_id}
                    csrf={csrf}
                  />
                )}
                {csrf && (
                  <ProjectEditor
                    key={`${profile}:${item.project_id}`}
                    profile={profile}
                    csrf={csrf}
                    project={item.project_id}
                  />
                )}
              </article>
            ))}
          </div>
        )}
      </WorkflowProjectsFrame>
    </section>
  );
}
