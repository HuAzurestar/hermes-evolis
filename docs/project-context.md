# Project context (POLA-100)

A Profile can define project membership and defaults in `evolis/projects.json`.
Dashboard → **项目** edits individual entries as JSON. The top-level `global`
object is operator-managed. The project file contains identifiers and policies,
not passwords, tokens, provider account configuration, or permission to execute.

```json
{
  "global": {"trackers": "multica"},
  "projects": {
    "example": {
      "repositories": {"app": "example/app", "docs": "example/docs"},
      "defaults": {"repositories": "app", "hosts": "qa"},
      "multica": [{
        "connection": "local",
        "workspace_id": "11111111-1111-4111-8111-111111111111",
        "project_id": "22222222-2222-4222-8222-222222222222"
      }],
      "hosts": {
        "qa": {
          "platform": "linux",
          "capabilities": ["uv", "chromium"],
          "preview": {
            "exposure_mode": "tailscale",
            "public_origin": "https://qa.example.test:8443",
            "allowed_tailscale_users": ["tester@example.test"],
            "ports": [8443],
            "path_prefix": "/qa"
          }
        }
      },
      "workflow_configs": {"generic-pr-development": {"collaboration": "qa-reviewers"}}
    }
  }
}
```

- Each mapped repository must already be registered in `evolis/repositories.json`.
  A trusted named Multica connection, workspace and project must all match. A
  project restricts selection to its own registered repositories; with no
  configured default, multiple distinct repositories require a choice. An
  unmapped issue can use the automatic routing described below. Explicit
  selections can use a registered slug or a mapped project alias, for example
  `POLA-100 仓库：app`.
- For bundled GitHub delivery API calls, `repository_auth` can map a lowercase
  `owner/repo` to an environment variable named `EVOLIS_GITHUB_TOKEN_*`. The
  variable name is frozen, never its value. Each scoped API subprocess receives
  only that credential; a missing reference is an error, not an ambient-account
  fallback. Git transport retains the checkout's separately managed credentials.
- Project defaults overlay global defaults. Workflow-ID overrides overlay those
  values for the snapshot; explicit authorized intake routing remains authoritative
  for the repository. New Runs freeze those references and the selected Host
  policy. Existing Runs do not reread this file. Host preview policy is data only:
  saving it does not start a listener or change an existing network service.
- A project with one mapped Multica workspace can refresh its workspace, Agent,
  and Runtime summaries, or explicitly import their IDs into `multica_inventory`.
  Both actions are scoped to the saved route and current workspace access. Import
  persists no provider payload, status, credentials, or additional authority.
- A GitHub repository row can opt in to `git_author_name` and a verified account's
  `git_author_email` in `ID+LOGIN@users.noreply.github.com` format. Evolis validates
  the format, not account ownership. New isolated worktrees receive that identity;
  no global Git config or prior commit is rewritten. If Git worktree config cannot
  safely be enabled, provisioning requires operator migration instead.

- An originless checkout with its own `.git` directory may be registered as
  `local:<id>` with `repo_dir` and `workspace_root` (no publish flags). Add it
  to project membership like other repositories. Install the opt-in
  `local-git-workspace` workflow asset and launch it with that exact local
  repository ID. It creates a detached worktree and never enters GitHub or
  Multica delivery. Worktrees share Git metadata and are not sandboxes.
- GitLab, Gitee, Jira and YouTrack are integration boundaries, not enabled
  adapters. The inline `workflow_configs` contract and Host policy snapshot do
  not load independent Workflow Config files or start preview services.

## Automatic repository selection (POLA-213)

For new Runs launched from a named Multica connection, Evolis tries:

1. An explicit user selection, within any exact project membership restriction.
2. A unique registered `github_repo` resource attached to the issue's Multica
   project (or an ancestor's project if the issue has none), then an exact
   operator-configured Multica project mapping.
3. Project `match` rules, then the Profile-level `default_project`, an existing
   Multica connection default, or the sole registered GitHub repository.
4. A unique mention of a registered repository slug in the issue description.

For example, add `"match": {"title_prefix": "Evolis |", "label": ["evolis"]}`
to a project entry, or set `"default_project": "example"` at the registry root.
The `match` keys are `multica_project_id`, `issue_prefix`, `title_prefix`, and
`label`. Each accepts a string or a list; a match on any criterion qualifies.
The same schema is accepted in `evolis/projects.yaml`. Use exactly one of
the two files. Edit YAML directly; Dashboard project editing is JSON-only.
Registry edits are read on the next launch, not applied to existing Runs.

Evolis asks for a choice when a route remains ambiguous. Body text cannot add
a repository, change its Git origin, select a branch, or apply project credentials.
The Run start result records the repository and `repository_resolution.source`.
A choice in the fallback dialog applies only to that Run; add a reviewed rule
to the Profile's project registry to make subsequent launches automatic.
