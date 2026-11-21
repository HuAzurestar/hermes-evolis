"""Passive Hermes observers for the local Evolis debug dashboard."""

from functools import partial
from http.client import HTTPConnection
import json
import os
from queue import Full, Queue
import re
from threading import Thread


HOOKS = ("pre_llm_call", "post_llm_call", "pre_tool_call", "post_tool_call")
IDS = ("session_id", "turn_id", "tool_call_id")
UNKNOWN = "unknown"


def _host_text(value):
    # Bound retained text; never stringify arbitrary host objects.
    return value if type(value) is str and 0 < len(value) <= 512 and value.strip() else UNKNOWN


class _Relay:
    def __init__(self, port):
        self.port = port
        self.events = Queue(maxsize=100)
        Thread(target=self._run, name="evolis-hook-relay", daemon=True).start()

    def observe(self, hook, **facts):
        event = {"hook": hook, **{key: _host_text(facts.get(key)) for key in IDS}}
        if hook in ("pre_tool_call", "post_tool_call"):
            event["tool_name"] = _host_text(facts.get("tool_name"))
        if hook == "post_tool_call":
            event["status"] = _host_text(facts.get("status"))
            duration = facts.get("duration_ms")
            if type(duration) is int and 0 <= duration <= 2**63 - 1:
                event["duration_ms"] = duration
        try:
            self.events.put_nowait(event)
        except Full:
            pass  # Best effort: never wait for the dashboard or retry stale events.
        # Returning None is required: the pre hooks can steer or veto calls.

    def _run(self):
        while True:
            event = self.events.get()
            try:
                self._send(event)
            except Exception:
                # Transport is not a tool outcome; do not log private data.
                pass

    def _send(self, event):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=0.5)
        try:
            conn.request("POST", "/events", json.dumps(event, ensure_ascii=True),
                         {"Content-Type": "application/json"})
            conn.getresponse().close()
        finally:
            conn.close()


def _disabled(**facts):
    return None


def register(ctx):
    port = os.environ.get("EVOLIS_DASHBOARD_PORT", "")
    relay = None
    if re.fullmatch(r"[0-9]{1,5}", port) and 1 <= int(port) <= 65535:
        try:
            relay = _Relay(int(port))
        except RuntimeError:
            pass  # Thread unavailable: leave the hooks passive.
    for hook in HOOKS:
        ctx.register_hook(hook, partial(relay.observe, hook) if relay else _disabled)
