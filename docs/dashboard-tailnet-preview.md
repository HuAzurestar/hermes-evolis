# Isolated Dashboard preview over Tailscale

`evolis dashboard` still defaults to a local-only Dashboard. To share a **disposable fixture-only** Dashboard over a tailnet, provide one fixture Profile explicitly. Never pass production runs, credentials, or integration configuration. Preview serves Run, Task and workflow/Task Card pages read-only; services, mutations and Hook endpoints are unavailable remotely.

```sh
evolis dashboard --profile-root /path/to/disposable-fixture --port 0 \
  --public-origin https://qa-node.my-tailnet.ts.net:8443 \
  --base-path /preview/qa --allow-tailscale-user operator@example.com \
  --tailscale-direct
```

Choose an unused, dedicated HTTPS port, enable Tailscale HTTPS certificates, and allow access in your tailnet policy. Direct mode binds the node's Tailscale IPv4 address only and looks up the actual connection peer with `tailscale whois`; no proxy identity header is accepted. For hosts where the Tailscale daemon can connect to a private Unix socket, use `--tailscale-serve` instead. It creates a **foreground** Serve mapping and checks the daemon-authenticated Tailscale login header on that socket. Tailscale Standalone/App Store builds on macOS may accept the mapping but return HTTP 502 because the daemon cannot open Unix sockets; use direct mode there. The CLI does not fall back to trusting identity headers over loopback TCP. Do not use Funnel.

`--preview-config <file>` accepts `public_origin`, `base_path`, `allow_tailscale_users` (array), and exactly one `tailscale_direct: true` or `tailscale_serve: true`. The CLI prints one JSON receipt with `local_url`, `public_url`, process `pid`, and `cleanup`. It records startup, not external reachability. Verify the exact public URL from a separate tailnet client with the permitted login before handing it over, then stop only this preview with Ctrl-C in its terminal (or SIGTERM while the recorded PID still belongs to this preview). Normal cleanup closes the preview and its own temporary mapping; it does not reset Serve or edit other mappings.

When the operator Profile contains `evolis/preview.json`, or `require_remote_preview` is explicitly enabled, the Evolis targeted-test Checkout requires `environment.public_url` (the bare, full HTTP(S) URL) and `environment.production_profile: false`. Record the URL on its own line in `remote_preview.handoff_summary`, and include a passing external reachability result with the exact `url`, integer `http_status`, `checked_from`, and `evidence`. `remote_preview.cleanup` records `status` (`scheduled` or `completed`) and `evidence` (the scoped cleanup method or receipt). The verifier does not contact the URL itself.
