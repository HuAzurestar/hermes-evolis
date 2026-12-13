import type { components } from "../api.js";
import { linkClass, safeIssueLink } from "./readViews.js";

type Run = components["schemas"]["RunSummary"];

export function runIdentity(run: Run) {
  const issue = run.issue;
  const issueHref = safeIssueLink(issue?.url);
  const summaryPrefix = issue ? `${issue.identifier}: ` : undefined;
  const title =
    summaryPrefix && run.summary?.startsWith(summaryPrefix)
      ? run.summary.slice(summaryPrefix.length)
      : run.summary;
  const repo = run.repository;
  const pr = run.pr_number;
  const prHref =
    repo &&
    pr &&
    Number.isSafeInteger(pr) &&
    pr > 0 &&
    /^[A-Za-z0-9][A-Za-z0-9_.-]*\/[A-Za-z0-9][A-Za-z0-9_.-]*$/.test(repo) &&
    run.pr_url === `https://github.com/${repo}/pull/${String(pr)}`
      ? run.pr_url
      : null;
  return {
    issue,
    issueHref,
    title: title || issue?.identifier || "Untitled run",
    repo,
    pr,
    prHref,
  };
}

export function RunHeading({
  run,
  href,
  current,
  onOpen,
  labelId = false,
}: {
  run: Run;
  href?: string;
  current?: boolean;
  labelId?: boolean;
  onOpen?: React.MouseEventHandler<HTMLAnchorElement>;
}) {
  const { issue, issueHref, title, repo, pr, prHref } = runIdentity(run);
  return (
    <div className="space-y-1 wrap-anywhere">
      {href ? (
        <a
          className={`${linkClass} font-semibold`}
          href={href}
          onClick={onOpen}
          aria-current={current ? "page" : undefined}
        >
          {title || issue?.identifier || "Untitled run"}
        </a>
      ) : (
        <h1 className="text-2xl font-semibold">
          {title || issue?.identifier || "Run trace"}
        </h1>
      )}
      <div className="flex flex-wrap items-center gap-x-2 text-xs text-slate-600">
        {issue &&
          (issueHref ? (
            <a
              className={linkClass}
              href={issueHref}
              target="_blank"
              rel="noopener noreferrer"
            >
              {issue.identifier}
            </a>
          ) : (
            <span>{issue.identifier}</span>
          ))}
        <span>{run.workflow_id}</span>
        {(run.project_label || run.project_id) && (
          <span title={run.project_id ?? undefined}>
            Project {run.project_label ?? run.project_id?.slice(0, 8)}
          </span>
        )}
        {run.host_kind && <span>Hermes</span>}
        {!run.host_kind && run.session_id && <span>Host unverified</span>}
        {run.current_task && <span>{run.current_task}</span>}
        {repo && <span>{repo}</span>}
        {prHref && (
          <a
            className={linkClass}
            href={prHref}
            target="_blank"
            rel="noopener noreferrer"
          >
            PR #{pr}
          </a>
        )}
        <code title={run.run_id}>
          {labelId && "ID "}
          {run.run_id.slice(0, 8)}
        </code>
      </div>
    </div>
  );
}
