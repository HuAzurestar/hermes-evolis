import { useMutation, useQueryClient } from "@tanstack/react-query";
import { applyAssetUpgrade, previewAssetUpgrade } from "../api/client.js";
import { buttonClass } from "./readViews.js";

interface Props {
  profile: string;
  name: string;
  csrf: string;
}

export function AssetUpgrade({ profile, name, csrf }: Props) {
  const client = useQueryClient();
  const preview = useMutation({
    retry: false,
    mutationFn: () => previewAssetUpgrade(profile, name),
  });
  const apply = useMutation({
    retry: false,
    mutationFn: (revision: string) =>
      applyAssetUpgrade(profile, name, revision, csrf),
    onSettled: () => {
      preview.reset();
      return client.invalidateQueries({ queryKey: [profile, "assets"] });
    },
  });
  const plan = preview.data;
  return (
    <div className="space-y-1">
      <button
        className={buttonClass}
        type="button"
        disabled={preview.isPending || apply.isPending}
        onClick={() => {
          apply.reset();
          preview.mutate();
        }}
      >
        Preview install or upgrade
      </button>
      {preview.isError && (
        <p role="alert">
          No preview available. Check that this is a managed Profile and the
          local assets are not in conflict.
        </p>
      )}
      {plan &&
        (plan.changes.length ? (
          <>
            <ul aria-label="Planned asset changes">
              {plan.changes.map((change) => (
                <li key={`${change.kind}:${change.name}`}>
                  {change.kind} {change.name}:{" "}
                  {change.installed ?? "Not installed"} → {change.bundled}
                  {change.content_changed
                    ? " (file changes)"
                    : " (metadata only)"}
                </li>
              ))}
            </ul>
            <button
              className={buttonClass}
              type="button"
              disabled={apply.isPending || preview.isPending}
              onClick={() => {
                apply.mutate(plan.revision);
              }}
            >
              Apply previewed changes
            </button>
          </>
        ) : (
          <p>No changes needed.</p>
        ))}
      {apply.isError && <p role="alert">{apply.error.message}</p>}
      {apply.isSuccess && <p role="status">Workflow assets updated.</p>}
    </div>
  );
}
