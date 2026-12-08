import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import {
  editProject,
  getProjectEditor,
  type ProjectEdit,
} from "../api/client.js";
import { buttonClass } from "./readViews.js";

interface Props {
  profile: string;
  csrf: string;
  project?: string;
}

export function ProjectEditor({ profile, csrf, project }: Props) {
  const client = useQueryClient();
  const [name, setName] = useState(project ?? "");
  const [entry, setEntry] = useState("");
  const [confirm, setConfirm] = useState(false);
  const load = useMutation({
    mutationFn: () => getProjectEditor(profile, project),
    onSuccess: (loaded) => {
      setConfirm(false);
      setEntry(
        loaded.entry ?? '{\n  "repositories": {"main": "owner/repository"}\n}',
      );
    },
  });
  const save = useMutation({
    retry: false,
    mutationFn: (body: ProjectEdit) => editProject(profile, body, csrf),
    onSettled: () => {
      load.reset();
      return client.invalidateQueries({ queryKey: [profile, "projects"] });
    },
  });
  const revision = load.data?.revision;
  return (
    <div className="space-y-2">
      <button
        className={buttonClass}
        type="button"
        disabled={load.isPending || save.isPending}
        onClick={() => {
          save.reset();
          load.mutate();
        }}
      >
        {project === undefined ? "Prepare new project" : `Edit ${project}`}
      </button>
      {load.isError && (
        <p role="alert">
          Could not open the JSON project registry. Check the local
          configuration.
        </p>
      )}
      {revision && (
        <form
          className="grid gap-2"
          onSubmit={(event) => {
            event.preventDefault();
            if (!save.isPending)
              save.mutate({
                action: project === undefined ? "create" : "update",
                project: name,
                entry,
                revision,
                confirm: null,
              });
          }}
        >
          {project === undefined && (
            <label>
              Project ID{" "}
              <input
                required
                pattern="[a-z0-9][a-z0-9_\-]{0,63}"
                value={name}
                onChange={(event) => {
                  setName(event.currentTarget.value);
                }}
              />
            </label>
          )}
          <label className="grid gap-1">
            Project JSON
            <textarea
              required
              rows={8}
              maxLength={32768}
              spellCheck={false}
              value={entry}
              onChange={(event) => {
                setEntry(event.currentTarget.value);
              }}
            />
          </label>
          <p>
            Use repository names and resource references, not credentials.
            Changes apply to future Runs.
          </p>
          <div className="flex flex-wrap items-center gap-2">
            <button
              className={buttonClass}
              disabled={save.isPending || load.isPending}
              type="submit"
            >
              Save project
            </button>
            {project !== undefined && (
              <>
                <label>
                  <input
                    type="checkbox"
                    checked={confirm}
                    onChange={(event) => {
                      setConfirm(event.currentTarget.checked);
                    }}
                  />{" "}
                  Confirm deletion
                </label>
                <button
                  className={buttonClass}
                  type="button"
                  disabled={!confirm || save.isPending || load.isPending}
                  onClick={() => {
                    save.mutate({
                      action: "delete",
                      project,
                      confirm: "delete",
                      revision,
                      entry: null,
                    });
                  }}
                >
                  Delete project
                </button>
              </>
            )}
          </div>
        </form>
      )}
      {save.isSuccess && <p role="status">Project registry saved.</p>}
      {save.isError && <p role="alert">{save.error.message}</p>}
    </div>
  );
}
