import { useQuery } from "@tanstack/react-query";
import type { components } from "../api.js";
import { IntegrationSettings } from "./IntegrationSettings.js";
import { getIntegrations, getSystem } from "../api/client.js";
import { dashboardMeta, profileScope } from "../route.js";
import { linkClass, Timestamp } from "./readViews.js";
import { ReleaseCheck } from "./ReleaseCheck.js";
import { AssetInventory } from "./AssetInventory.js";
import { DaemonRestart } from "./DaemonRestart.js";

type SystemPanel = components["schemas"]["SystemPanel"];
const configMessages: Record<
  components["schemas"]["ConfigIssue"]["code"],
  string
> = {
  invalid_config: "Invalid configuration",
  unsupported_config: "Unsupported configuration",
  port_unavailable: "Port unavailable",
};

function StatusList({ entries, empty }: { entries: string[]; empty: string }) {
  return entries.length === 0 ? (
    <p>{empty}</p>
  ) : (
    <ul className="list-disc pl-6">
      {Array.from(new Set(entries), (entry) => (
        <li key={entry}>{entry}</li>
      ))}
    </ul>
  );
}

function OperatorStatus({
  status,
  scope,
}: {
  status: SystemPanel;
  scope: string;
}) {
  const csrf = dashboardMeta("csrf");
  const canRestart = status.restart_supported && csrf;
  const {
    daemon,
    restart_required: restartRequired,
    subprocesses,
    ports,
    config_errors: configErrors,
  } = status;
  return (
    <>
      <section className="space-y-2" aria-label="Daemon status">
        <h2 className="text-lg font-semibold">Daemon</h2>
        {daemon === null ? (
          <p>Daemon status is unavailable.</p>
        ) : (
          <p>
            State: {daemon.state} · Version: {daemon.version ?? "Unknown"}
          </p>
        )}
        <p>
          Restart required:{" "}
          {restartRequired === null
            ? "Unknown"
            : restartRequired
              ? "Yes"
              : "No"}
        </p>
        {restartRequired === true && (
          <p role="status">The daemon needs a restart.</p>
        )}
        <p>
          {!canRestart && "Restart is not available from this screen. "}Check{" "}
          <a className={linkClass} href={`${scope}/requests`}>
            legacy service diagnostics
          </a>{" "}
          for more context.
        </p>
        {canRestart && (
          <DaemonRestart
            key={status.profile}
            profile={status.profile}
            csrf={csrf}
          />
        )}
      </section>
      <section className="space-y-2" aria-label="Hook diagnostics">
        <h2 className="text-lg font-semibold">Hook diagnostics</h2>
        <p>
          Buffered receipts (all Profiles):{" "}
          {status.hook_events_buffered ?? "Unavailable"}
        </p>
        <p>A receipt does not indicate tool or Task success.</p>
        {status.hook_last_received_at != null && (
          <p>
            Latest receipt: <Timestamp value={status.hook_last_received_at} />
            {status.hook_last_body_bytes != null &&
              ` · ${status.hook_last_body_bytes} body bytes`}
          </p>
        )}
      </section>
      <section className="space-y-2" aria-label="Subprocesses">
        <h2 className="text-lg font-semibold">Subprocesses</h2>
        <StatusList
          empty="No subprocess status reported."
          entries={subprocesses.map(
            ({ component, state, version }) =>
              `${component}: ${state} · Version: ${version ?? "Unknown"}`,
          )}
        />
      </section>
      <section className="space-y-2" aria-label="Ports">
        <h2 className="text-lg font-semibold">Ports</h2>
        <StatusList
          empty="No ports reported."
          entries={ports.map(
            ({ component, port }) => `${component}: ${String(port)}`,
          )}
        />
      </section>
      <section className="space-y-2" aria-label="Configuration checks">
        <h2 className="text-lg font-semibold">Configuration checks</h2>
        <StatusList
          empty="No configuration errors reported."
          entries={configErrors.map(
            ({ component, code }) => `${component}: ${configMessages[code]}`,
          )}
        />
      </section>
    </>
  );
}

function IntegrationStatus({
  profile,
  scope,
}: {
  profile: string;
  scope: string;
}) {
  const csrf = dashboardMeta("csrf");
  const saved = useQuery({
    queryKey: [profile, "integrations"],
    queryFn: () => getIntegrations(profile),
  });
  return (
    <section className="space-y-2" aria-label="Integrations">
      <h2 className="text-lg font-semibold">Integrations</h2>
      {saved.isPending && (
        <p role="status">Loading saved integration settings…</p>
      )}
      {saved.isError && (
        <p role="alert">Saved integration settings are unavailable.</p>
      )}
      {saved.data && (
        <p>
          Multica: {saved.data.enabled ? "Enabled" : "Disabled"} · Connections:{" "}
          {saved.data.connection_count} · Default:{" "}
          {saved.data.default_connection ?? "None"}
        </p>
      )}
      {csrf && <IntegrationSettings profile={profile} csrf={csrf} />}
      <a className={linkClass} href={`${scope}/integrations`}>
        Open legacy connection diagnostics and discovery
      </a>
    </section>
  );
}

export default function System({
  profile,
  root,
}: {
  profile: string;
  root: string;
}) {
  const scope = profileScope(root);
  const legacy = `${scope}/legacy`;
  const system = useQuery({
    queryKey: [profile, "system"],
    queryFn: () => getSystem(profile),
  });
  return (
    <div className="space-y-4">
      <h1 className="text-2xl font-semibold">System</h1>
      <a className={linkClass} href={`${legacy}/system`}>
        Open legacy version and updates
      </a>
      {system.isPending ? (
        <p role="status">Loading system status…</p>
      ) : system.isError ? (
        <p role="alert">
          System status is unavailable. Use the legacy Dashboard for version and
          updates.
        </p>
      ) : (
        <>
          <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-2">
            <dt className="font-semibold">Profile</dt>
            <dd>{system.data.profile}</dd>
            <dt className="font-semibold">Version</dt>
            <dd>{system.data.version}</dd>
            <dt className="font-semibold">Access</dt>
            <dd>
              {system.data.access_mode === "local_operator"
                ? "Local operator"
                : "Read-only preview"}
            </dd>
            <dt className="font-semibold">Health</dt>
            <dd>{system.data.health}</dd>
          </dl>
          {system.data.access_mode === "local_operator" ? (
            <>
              <ReleaseCheck profile={profile} />
              <IntegrationStatus profile={profile} scope={scope} />
              <AssetInventory profile={profile} scope={scope} />
              <OperatorStatus status={system.data} scope={scope} />
            </>
          ) : (
            <p>
              Daemon, subprocess, port, configuration, and restart details are
              not available in read-only preview.
            </p>
          )}
        </>
      )}
    </div>
  );
}
