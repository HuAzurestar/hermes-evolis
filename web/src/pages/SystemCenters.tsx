import { useMutation, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import type { components } from "../api.js";
import {
  getInventory,
  getProviders,
  multicaDiagnostic,
} from "../api/client.js";
import { Disclosure } from "../Disclosure.js";

type Schema = components["schemas"];
const hosts = [
  ["hermes", "Hermes"],
  ["claude_code", "Claude Code"],
  ["pi", "Pi"],
  ["codex", "Codex"],
  ["antigravity", "Antigravity"],
] as const;
export function ProviderStatus({
  profile,
  section,
}: {
  profile: string;
  section: "hosts" | "storage";
}) {
  const query = useQuery({
    queryKey: [profile, "integrations", "providers"],
    queryFn: () => getProviders(profile),
  });
  if (query.isPending) return <p role="status">Loading provider inventory…</p>;
  if (query.isError) return <p role="alert">Provider inventory unavailable.</p>;
  const data = query.data;
  return section === "hosts" ? (
    <ul>
      {hosts.map(([id, name]) => (
        <li key={id}>
          {name} · {data[id].adapter} · CLI{" "}
          {data[id].local_cli.replaceAll("_", " ")}
        </li>
      ))}
    </ul>
  ) : (
    <ul>
      <li>
        GitHub registry: {data.github_registry.replaceAll("_", " ")} (
        {data.github_repository_count ?? "unknown"} repositories)
      </li>
      <li>
        GitHub CLI: {data.github_cli_detected ? "Detected" : "Not detected"}
      </li>
      <li>S3 storage: {data.s3} (no live status)</li>
    </ul>
  );
}

function ExtensionList({ title, items }: { title: string; items: string[] }) {
  return (
    <section>
      <h3 className="font-semibold">{title}</h3>
      {items.length ? (
        <ul className="list-disc pl-5">
          {[...new Set(items)].map((item) => (
            <li key={item}>{item}</li>
          ))}
        </ul>
      ) : (
        <p>None reported.</p>
      )}
    </section>
  );
}
export function ExtensionCenter({ profile }: { profile: string }) {
  const query = useQuery({
    queryKey: [profile, "extensions"],
    queryFn: () => getInventory(profile),
  });
  if (query.isPending) return <p role="status">Loading extension inventory…</p>;
  if (query.isError)
    return <p role="alert">Extension inventory unavailable.</p>;
  const data = query.data;
  return (
    <div className="space-y-3">
      <p>Profile-local metadata, not a live activation check.</p>
      <p>
        Prompt: {data.prompt.identity.replaceAll("_", " ")} · system prompt{" "}
        {data.prompt.system_prompt_configured ? "configured" : "not configured"}{" "}
        · personality{" "}
        {data.prompt.personality_selected ? "selected" : "not selected"}
      </p>
      <ExtensionList
        title="Skills"
        items={data.skills.map(({ name, source }) => `${name} · ${source}`)}
      />
      {data.uninspected_skill_sources && (
        <p>Some skill sources were not inspected.</p>
      )}
      <ExtensionList
        title="Built-in Task tools"
        items={data.builtin_task_tools}
      />
      <ExtensionList
        title="Custom tools"
        items={data.custom_tools.map(
          ({ name, plugin }) => `${name} · ${plugin}`,
        )}
      />
      <ExtensionList
        title="MCP servers"
        items={data.mcp_servers.map(
          ({ name, transport, enabled }) =>
            `${name} · ${transport} · ${enabled ? "enabled in configuration" : "disabled in configuration"}`,
        )}
      />
      <ExtensionList
        title="Hooks"
        items={data.hooks.map(
          ({ name, source, event_count }) =>
            `${name} · ${source} · ${String(event_count)} events configured`,
        )}
      />
    </div>
  );
}

function Diagnostics({
  profile,
  csrf,
  initialConnection,
}: {
  profile: string;
  csrf: string;
  initialConnection: string;
}) {
  const [connection, setConnection] = useState(initialConnection);
  const [workspace, setWorkspace] = useState("");
  const verify = useMutation({
    mutationFn: (name: string) =>
      multicaDiagnostic(profile, "test", { connection: name }, csrf),
  });
  const workspaces = useMutation({
    mutationFn: (name: string) =>
      multicaDiagnostic(profile, "workspaces", { connection: name }, csrf),
  });
  const agents = useMutation({
    mutationFn: (body: Schema["MulticaWorkspaceRequest"]) =>
      multicaDiagnostic(profile, "agents", body, csrf),
  });
  const busy = verify.isPending || workspaces.isPending || agents.isPending;
  const valid = /^[A-Za-z0-9_-](?:[A-Za-z0-9_.-]{0,126}[A-Za-z0-9_-])?$/.test(
    connection,
  );
  return (
    <div className="space-y-2">
      <p>
        These actions query Multica using a saved connection. They do not update
        settings or grant access.
      </p>
      <label className="grid gap-1">
        Saved connection name
        <input
          value={connection}
          disabled={busy}
          onChange={(event) => {
            setConnection(event.target.value);
            setWorkspace("");
            verify.reset();
            workspaces.reset();
            agents.reset();
          }}
        />
      </label>
      <div className="flex flex-wrap gap-2">
        <button
          disabled={!valid || busy}
          type="button"
          onClick={() => {
            verify.mutate(connection);
          }}
        >
          Test Multica connection
        </button>
        <button
          disabled={!valid || busy}
          type="button"
          onClick={() => {
            setWorkspace("");
            agents.reset();
            workspaces.mutate(connection);
          }}
        >
          Discover workspaces
        </button>
      </div>
      {busy && <p role="status">Contacting Multica…</p>}
      {verify.data && (
        <p role="status">
          Connection verified · {verify.data.workspace_count} visible
          workspaces.
        </p>
      )}
      {workspaces.data?.workspaces.length === 0 && (
        <p>No visible workspaces.</p>
      )}
      {workspaces.data && workspaces.data.workspaces.length > 0 && (
        <>
          <label className="grid gap-1">
            Workspace
            <select
              value={workspace}
              disabled={busy}
              onChange={(event) => {
                setWorkspace(event.target.value);
                agents.reset();
              }}
            >
              <option value="">Choose a workspace</option>
              {workspaces.data.workspaces.map(({ id, name }) => (
                <option key={id} value={id}>
                  {name}
                </option>
              ))}
            </select>
          </label>
          <button
            disabled={!workspace || busy}
            type="button"
            onClick={() => {
              agents.mutate({ connection, workspace_id: workspace });
            }}
          >
            Discover agents
          </button>
        </>
      )}
      {agents.data && (
        <ExtensionList
          title="Discovered agents"
          items={agents.data.agents.map(
            ({ id, name, platform, status }) =>
              `${name} · ${platform ?? "Unknown platform"} · ${status ?? "Unknown status"} · ${id}`,
          )}
        />
      )}
      {(verify.isError || workspaces.isError || agents.isError) && (
        <p role="alert">Multica did not confirm the requested diagnostic.</p>
      )}
    </div>
  );
}
export function MulticaDiagnostics(props: {
  profile: string;
  csrf: string;
  initialConnection: string;
}) {
  return (
    <Disclosure title="Multica diagnostics & discovery">
      <Diagnostics {...props} />
    </Disclosure>
  );
}
