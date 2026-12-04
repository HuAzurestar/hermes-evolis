# Evolis React Dashboard (opt-in)

Requirements to develop or package UI assets: Node 24, the workspace-pinned pnpm, and a Python environment with Evolis installed.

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

The Vite build writes `src/evolis/surfaces/dashboard/static/react/`. Build before creating the wheel to include the UI. The installed Python Dashboard serves these assets without Node. Installs from unbuilt source deliberately retain legacy HTML. Use `/p/<profile>/next/runs` on the local operator Dashboard to opt in and `/p/<profile>/legacy` to return. Default routes and remote preview stay on Python.

For local development, set `EVOLIS_DASHBOARD_DEV_ORIGIN` to a local disposable Dashboard origin with the v1 API (or a contract fixture server), run `pnpm --filter @evolis/dashboard dev`, and open `/p/<profile>/next/runs` on the Vite host. Only run the dev server on loopback; do not expose it as an operator or preview surface. API reads and SSE use same-origin paths. The server must implement the [v1 contract](../docs/contracts/dashboard-v1.md); type generation does not create wire routes. Until B1a is available, the installed preview can render the shell and unavailable state but cannot load live v1 data. Approval writes, recovery and daemon restart must remain on verified legacy operator routes until same-origin operator authorization and CSRF are integrated and tested. Do not ship mock responses to the operator Dashboard.

For an installed-wheel browser check using contract fixtures (not live B1a):

```sh
python -m pip install dist/hermes_evolis-*.whl playwright
python -m playwright install chromium
EVOLIS_TEST_BROWSER=1 NO_PROXY=localhost,127.0.0.1 python -m unittest discover -s tests -p test_dashboard_react.py -v
```
