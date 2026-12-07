# Evolis React Dashboard

The installed Dashboard opens the selected Profile's Runs page at `/`. Its four primary pages are Runs (with Run trace), Insights, Approvals, and System. They read the same-origin FastAPI `/api/v1` endpoints. `/legacy` and `/p/<profile>/legacy` open the existing Python UI; Run detail has its own rollback at `/p/<profile>/legacy/runs/<run_id>`. `/p/<profile>/next/...` still works for existing links. Source trees without a built bundle fall back to the Python UI.

The React Dashboard is read-only on direct loopback. Both v1 mutations (answer and daemon restart) require a trusted operator proxy, the exact configured operator origin, and the Dashboard-issued Profile CSRF token. On a mounted operator proxy (for example `/evolis`), authenticate the operator, consume rather than forward browser cookies and authorization headers, strip the mount prefix and any client-supplied `X-Evolis-Operator-Proxy` header, inject the private operator token, and preserve `Origin` and `Sec-Fetch-*`. Forward the entire mount, including assets, `/api/v1` and its event stream. The Dashboard uses the configured prefix for links and requests; it doesn't trust forwarded path or origin headers. Secret entry and approval recovery remain on the authenticated legacy UI. The separate tailnet preview remains read-only and does not serve this frontend.

## Build and check

Use Node 24, the workspace-pinned pnpm, and a disposable Python environment with Evolis installed:

```sh
pnpm install --frozen-lockfile
pnpm check:dashboard
pnpm typecheck
pnpm --filter @evolis/dashboard lint
pnpm --filter @evolis/dashboard format:check
pnpm --filter @evolis/dashboard test
pnpm --filter @evolis/dashboard build
python -m pip wheel --no-deps . --wheel-dir dist
```

Vite writes `src/evolis/surfaces/dashboard/static/react/`. Include that regenerated directory when changing the frontend. Release CI rebuilds it and rejects drift so wheels built directly from Git tags need neither Node nor pnpm.

For local UI development, point `EVOLIS_DASHBOARD_DEV_ORIGIN` at a disposable Dashboard, run `pnpm --filter @evolis/dashboard dev`, and open `/p/<profile>/next/runs` on the Vite host. The dev server is loopback-only and does not issue approval CSRF tokens.

To verify the installed wheel and actual FastAPI endpoints through direct loopback and a disposable authenticated `/evolis` proxy:

```sh
python -m pip install dist/hermes_evolis-*.whl 'playwright==1.65.3'
python -m playwright install chromium
EVOLIS_TEST_BROWSER=1 NO_PROXY=localhost,127.0.0.1 python -m unittest discover -s tests -p test_dashboard_react.py -v
EVOLIS_TEST_BROWSER=1 NO_PROXY=localhost,127.0.0.1 python -m unittest discover -s tests -p test_dashboard_api_runtime.py -v
```
