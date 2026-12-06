# Profile Workflow configuration

Go to **Assets → Workflows → workflow details** in the local Dashboard. The installed Workflow and Task templates are managed read-only assets. Use the separate Workflow configuration form to save overrides in `evolis/workflow-configs/<workflow_id>.json` under the current Profile. Do not put tokens or passwords in this file.

For example, choose human landing with automatic Ready disabled:

```json
{
  "schema": "evolis.workflow-config/v1",
  "landing_mode": "manual",
  "auto_ready_on_approve": false
}
```

The form shows effective settings and the override path. Start with a minimal override: omitted fields inherit the existing Project and Profile settings. Keep old integrations, repository registration and math-paper settings in place while migrating one field at a time. The Run freezes its resolved settings at creation. Saving changes does not alter in-flight approvals, retarget a bound repository, or change the authorized Multica connection for an issue.

To change landing policy for one repository without changing the default for other repositories on the same Workflow, use `repository_landing` in that Workflow's override:

```json
{
  "schema": "evolis.workflow-config/v1",
  "repository_landing": {
    "owner/docs": {"merge_method": "squash"}
  }
}
```

Keys are GitHub `owner/repo` slugs matched case-insensitively against the already selected repository. Only `merge_method`, `landing_mode`, and `auto_ready_on_approve` may be overridden. Each field inherits the Workflow setting or its default unless specified for that repository. This does not register or select repositories or grant `allow_merge`.

Bundled development Prepare verifies the frozen method against GitHub's repository settings with a read-only request. It does not substitute another method if the configured method is disabled, and cannot pass if the settings cannot be verified. This check does not establish permission to merge or verify branch rules. If policy—not GitHub settings—needs to change, update the override and start a new Run.

For the bundled development workflows, all landing modes start from exact-candidate acceptance. `direct` still requires a live repository merge grant. `manual` never merges; it may move an approved Draft to Ready if enabled and the GitHub actor can do so. `multica` requests work from the configured Maintainer in the bound Multica workspace, with no local GitHub write. A request is not a merge receipt: use readback of the original PR and target ref to verify landing. Evolis heat-test targets retain the squash requirement.

For `math-paper`, add `"enable_paper_landing": true` to opt new Runs into the separate, protected landing Task after PDF Review. Install or upgrade the `math-paper` bundled asset first. The same three landing modes apply, but only `merge` is allowed so the accepted Lean history survives. Existing Runs and the default review-only workflow are unchanged. See [the math-paper workflow](math-paper-workflow.md) for the approval and readback procedure.

Use **Updates** for a Profile-wide sync, or the Workflow detail for a single-workflow installation or upgrade. Preview and confirm the update; conflicts are refused rather than overwritten. Workflow overrides, Run history and Evidence are not installation payloads. Restart or start a new Hermes session to load the upgraded plugin and assets.
