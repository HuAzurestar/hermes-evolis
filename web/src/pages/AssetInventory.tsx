import { Fragment } from "react";
import { WorkflowGraph } from "./WorkflowGraph.js";
import { Disclosure } from "../Disclosure.js";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { getAssetDefinition, listAssets } from "../api/client.js";
import { dashboardMeta } from "../route.js";
import { WorkflowOverride } from "./WorkflowOverride.js";
import { AssetUpgrade } from "./AssetUpgrade.js";
import { linkClass, ReadError } from "./readViews.js";

interface Props {
  profile: string;
  scope: string;
}

function AssetDefinition({
  profile,
  kind,
  name,
}: {
  profile: string;
  kind: "workflow" | "task";
  name: string;
}) {
  const [open, setOpen] = useState(false);
  const definition = useQuery({
    queryKey: [profile, "assets", kind, name],
    queryFn: () => getAssetDefinition(profile, kind, name),
    enabled: open,
  });
  return (
    <Disclosure onOpenChange={setOpen} title={<> Definition </>}>
      {open && definition.isPending && <p role="status">Loading definition…</p>}
      {open && definition.isError && (
        <ReadError
          message="Could not load the local definition."
          retry={() => {
            void definition.refetch();
          }}
        />
      )}
      {open &&
        definition.data &&
        (definition.data.title ?? (
          <WorkflowGraph nodes={definition.data.nodes} />
        ))}
    </Disclosure>
  );
}

export function AssetInventory({ profile, scope }: Props) {
  const csrf = dashboardMeta("csrf");
  const assets = useQuery({
    queryKey: [profile, "assets"],
    queryFn: () => listAssets(profile),
  });
  return (
    <section className="space-y-2" aria-label="Profile assets">
      <h2 className="text-lg font-semibold">Profile assets</h2>
      <a className={linkClass} href={`${scope}/platform-preview/workflows`}>
        Open legacy workflow and task management
      </a>
      {assets.isPending && <p role="status">Loading Profile assets…</p>}
      {assets.isError && (
        <ReadError
          message="Could not load Profile assets."
          retry={() => {
            void assets.refetch();
          }}
        />
      )}
      {assets.data && (
        <div className="overflow-x-auto">
          <table
            className="w-full table-fixed text-left text-sm"
            aria-label="Asset versions"
          >
            <thead>
              <tr>
                {["Kind", "Name", "Installed", "Bundled", "Status"].map(
                  (column) => (
                    <th key={column} scope="col" className="px-2 py-1">
                      {column}
                    </th>
                  ),
                )}
              </tr>
            </thead>
            <tbody>
              {assets.data.items.map((item) => (
                <Fragment key={`${item.kind}:${item.name}`}>
                  <tr
                    className="border-t border-slate-200"
                    key={`${item.kind}:${item.name}`}
                  >
                    <td className="px-2 py-1">{item.kind}</td>
                    <th scope="row" className="px-2 py-1 font-medium">
                      {item.name}
                    </th>
                    <td className="px-2 py-1">{item.installed ?? "—"}</td>
                    <td className="px-2 py-1">{item.bundled ?? "—"}</td>
                    <td className="px-2 py-1">
                      {item.state === "missing"
                        ? "Installed manifest entry; files not found"
                        : item.state}
                      {csrf &&
                        item.kind === "workflow" &&
                        (item.name === "evolis-development" ||
                          item.name === "math-paper") && (
                          <WorkflowOverride
                            profile={profile}
                            name={item.name}
                            csrf={csrf}
                          />
                        )}
                      {csrf &&
                        item.kind === "workflow" &&
                        item.bundled &&
                        [
                          "available",
                          "missing",
                          "installed",
                          "update available",
                        ].includes(item.state) && (
                          <AssetUpgrade
                            profile={profile}
                            name={item.name}
                            csrf={csrf}
                          />
                        )}
                    </td>
                  </tr>
                  {item.kind !== "plugin" &&
                    item.state !== "available" &&
                    item.state !== "missing" && (
                      <tr>
                        <td className="px-2 pb-2" colSpan={5}>
                          <AssetDefinition
                            profile={profile}
                            kind={item.kind}
                            name={item.name}
                          />
                        </td>
                      </tr>
                    )}
                </Fragment>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
