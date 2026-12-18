"""History from real Profile writers. No live provider or active Profile required."""

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from time import time
from unittest.mock import patch
from uuid import uuid4

import test_dashboard_discovery as dashboard
import test_gateway_delivery as delivery

from evolis.adapters.hermes.wake_state import WakeState
from evolis.core.await_engine import AwaitEngine, AwaitSpec, AwaitStore, Observation
from evolis.core.run_events import record_delivery
from evolis.core.run_store import RunStore
from evolis.core.trajectory.trajectory import TrajectoryStore
from evolis.gateway.history import get_operation, list_operations
from evolis.gateway.ledger import Ledger, Operation, Owner

PATH = "/api/v1/profiles/evolis/gateway/operations"
PRIVATE_MARKER = "private-provider-content"


def equal(actual, expected, context=""):
    if actual != expected:
        raise AssertionError(f"{context}: expected {expected!r}, got {actual!r}")


def check(condition):
    if not condition:
        raise AssertionError("gateway evidence invariant failed")


def register(root, run, profile="evolis"):
    ledger = Ledger(root)
    owner = Owner(profile, delivery.ISSUE, run, "A", "claim", "binding", 1)
    key = uuid4().hex
    ledger.register(Operation(owner, key, uuid4().hex, PRIVATE_MARKER))
    ledger.advance(key, "READY")
    ledger.advance(key, "OUTCOME_UNKNOWN")
    return ledger, key


class HandoffHistoryTests(delivery.GatewayCase):
    def test_terminal_ci_and_delivery_after_q(self):
        self.case.observe_ready()
        check("Q" not in self.case.read()["task_states"].values())
        root = self.case.root
        page = list_operations(root, "main", 24, "github")
        equal([item.status for item in page.items], ["检查通过"])
        key = page.items[0].operation_id
        before = get_operation(root, "main", 24, "github", key)
        if before is None:
            self.fail("missing operation detail")
        check("AwaitEngine" in {step.source for step in before.steps})
        check("delivery_accepted" in {step.receipt for step in before.steps})
        check("delivery_consumed" not in {step.receipt for step in before.steps})
        self.consume()
        after = get_operation(root, "main", 24, "github", key)
        if after is None:
            self.fail("missing operation detail")
        equal([s.receipt for s in after.steps].count("delivery_consumed"), 1)
        equal(after.operation.step_count, len(after.steps))
        check("原 Run 消费" in [x.status for x in list_operations(root, "main", 24, "gateway").items])
        for private in (self.did, self.case.caller.session_key, self.key, self.owner.claim_id):
            check(private not in after.model_dump_json())


class JournalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def page(self, hours=24, endpoint=None):
        return list_operations(self.root, "evolis", hours, endpoint)

    def test_absent_and_damaged_stores_are_not_created_or_repaired(self):
        equal(self.page().items, [])
        equal(list(self.root.iterdir()), [])
        (self.root / "evolis").mkdir()
        path = self.root / "evolis/wake.sqlite3"
        path.write_text(PRIVATE_MARKER)
        check(self.page().partial)
        equal(path.read_text(), PRIVATE_MARKER)
        path.unlink()
        sibling = self.root / "foreign"
        register(sibling, uuid4().hex)
        (self.root / "evolis/storage.sqlite3").symlink_to(sibling / "evolis/storage.sqlite3")
        check(self.page().partial)
        equal(self.page().items, [])

    def test_owner_scope_window_unknown_outcome_and_no_sqlite_writes(self):
        with patch("evolis.gateway.ledger.time", return_value=time() - 7200):
            ledger, key = register(self.root, uuid4().hex)
        register(self.root, uuid4().hex, "other")
        snapshot = {p: p.read_bytes() for p in (self.root / "evolis").iterdir()}
        check(not self.page(1).items)
        (op,) = self.page().items
        equal((op.status, op.issue, op.step_count), ("结果未知", "TEST-1", 3))
        equal(get_operation(self.root, "evolis", 1, None, op.operation_id), None)
        detail = get_operation(self.root, "evolis", 24, "gateway", op.operation_id)
        if detail is None:
            self.fail("missing operation detail")
        equal([s.receipt for s in detail.steps], ["WAITING", "READY", "SUBMIT_INTENT"])
        check(PRIVATE_MARKER not in detail.model_dump_json())
        equal(snapshot, {p: p.read_bytes() for p in (self.root / "evolis").iterdir()})
        ledger.advance(key, "ADMITTED")
        equal(self.page(1).items[0].operation_id, op.operation_id)

    def test_observer_without_run_does_not_fabricate_time_or_leak_logs(self):
        class Observer:
            def observe(self, target, *, budget):
                check(budget > 0 and "key" in target)
                return Observation("mid_failed", "ci_failed", PRIVATE_MARKER, logs_ref=PRIVATE_MARKER)

        engine = AwaitEngine(AwaitStore.for_profile(self.root), {"github_ci": Observer()})
        engine.trigger(AwaitSpec("test", "github_ci", {"key": PRIVATE_MARKER}, 30))
        (item,) = self.page(endpoint="github").items
        equal((item.status, item.reason, item.run_id), ("失败", "ci_failed", None))
        detail = get_operation(self.root, "evolis", 24, None, item.operation_id)
        if detail is None:
            self.fail("missing operation detail")
        equal(detail.steps[-1].timestamp, None)
        check(PRIVATE_MARKER not in detail.model_dump_json())

    def test_approval_pairing_uses_tool_identity_not_turn_or_time(self):
        store = TrajectoryStore(self.root)
        for tool, kind in [("a", "requested"), ("b", "requested"), ("a", "resolved"), (None, "resolved")]:
            store.append(
                track="agent",
                kind="approval." + kind,
                agent_runtime="hermes",
                trajectory_id=PRIVATE_MARKER,
                session_id=PRIVATE_MARKER,
                turn_id="same",
                payload={"tool_call_id": tool, "args": PRIVATE_MARKER},
                outcome="denied" if kind == "resolved" else None,
            )
        with patch.object(TrajectoryStore, "events", side_effect=AssertionError):
            page = self.page()
        equal(sorted(item.step_count for item in page.items), [1, 1, 2])
        check(PRIVATE_MARKER not in page.model_dump_json())
        store.index.unlink()
        check(self.page().partial)
        check(not store.index.exists())


class GatewayHTTPTests(dashboard.DashboardHTTPCase):
    def setUp(self):
        super().setUp()
        self.profile = self.root / "profiles" / "evolis"
        self.store = RunStore(self.profile)

    def commit(self, **row):
        revision = self.store.read(self.run_id)["revision"]
        return self.store.commit(self.run_id, expected_revision=revision, decision=row, task_states={})

    def test_filtered_list_detail_profile_and_query_boundary(self):
        register(self.profile, self.run_id)
        self.commit(
            kind="stalled_alert",
            task_name="A",
            approval_call=PRIVATE_MARKER,
            stalled_alert=dict(
                reason="hermes_host_approval_blocked",
                outcome="timeout",
                timestamp=datetime.now(timezone.utc).isoformat(),
            ),
        )
        status, _, body = self.get(PATH + "?window_hours=1&endpoint=hermes")
        equal(status, 200)
        (item,) = json.loads(body)["items"]
        equal(item["reason"], "timeout")
        path = PATH + "/" + item["operation_id"]
        status, _, body = self.get(path)
        equal(status, 200)
        equal(json.loads(body)["operation"], item)
        check(PRIVATE_MARKER.encode() not in body)
        equal(self.get(path + "?endpoint=github")[0], 404)
        equal(self.get(path.replace("/evolis/", "/default/"))[0], 404)
        for query in [
            "window_hours=0",
            "window_hours=721",
            "endpoint=x",
            "endpoint=github&endpoint=hermes",
            "window_hours=1&window_hours=2",
            "extra=1",
        ]:
            equal(self.get(PATH + "?" + query)[0], 400, query)
        equal(self.get(PATH, {"Origin": "https://other.example.test"})[0], 403)

    def test_dispatch_and_execution_are_not_a_verdict_or_an_inferred_pair(self):
        self.commit(
            kind="task_tool_finished",
            task_name="A",
            tool_name="evolis_development_collaborate",
            call_id=uuid4().hex,
            status="ok",
            result=dict(trigger_comment_id=str(uuid4()), state="review_run_unconfirmed", report=PRIVATE_MARKER),
        )
        TrajectoryStore(self.profile).append(
            track="evolis",
            kind="child.span",
            trajectory_id=uuid4().hex,
            provider="multica",
            run_id=self.run_id,
            outcome="ok",
            payload=PRIVATE_MARKER,
        )
        page = list_operations(self.profile, "evolis", 24, "multica")
        equal({item.status for item in page.items}, {"执行完成", "评审执行未确认"})
        check(PRIVATE_MARKER not in page.model_dump_json())

    def test_wrong_claim_and_duplicate_start_cannot_attach_a_terminal_result(self):
        start = dict(
            task_name="A",
            claim_id="claim",
            binding_id="binding",
            session_id=PRIVATE_MARKER,
            operation_id=uuid4().hex,
            provider="multica-review",
            target={},
            started_at=time(),
        )
        self.commit(**start, kind="external_operation_started", status="waiting")
        self.commit(
            **dict(start, claim_id="another"),
            kind="external_operation_finished",
            status="finished",
            result={"review_status": "completed"},
            delivery_id=uuid4().hex,
        )
        page = list_operations(self.profile, "evolis", 24, "multica")
        check(page.partial)
        equal([item.status for item in page.items], ["已登记等待"])
        self.commit(**start, kind="external_operation_started", status="waiting")
        check(not list_operations(self.profile, "evolis", 24, "multica").items)

    def test_dashboard_reply_is_not_approval_or_consumption(self):
        fields = dict(task_name="A", delivery_id=uuid4().hex, attempt_id=uuid4().hex)
        owner = dict(action="clarify_wake", task_name="A", claim_id="claim", binding_id="binding")
        self.commit(
            kind="continuation_offer",
            task_name="A",
            delivery_id=fields["delivery_id"],
            origin_turn_id="origin",
            candidate=owner,
        )
        self.commit(kind="clarify_wake_reserved", at=time(), **fields)
        self.commit(
            kind="clarify_wake_attempt",
            at=time(),
            status="scheduled",
            channel="cli_resume",
            **dict(fields, attempt_id=uuid4().hex),
        )
        run = self.commit(
            kind="clarify_wake_attempt",
            at=time(),
            status="refused",
            reason="session_not_local",
            channel="native",
            **fields,
        )
        record_delivery(self.store, run, dict(fields, candidate=owner), "delivery_consumed", "origin")
        (item,) = list_operations(self.profile, "evolis", 24, "hermes").items
        equal((item.step_count, item.status, item.reason), (3, "唤醒未获确认", "session_not_local"))

    def test_review_finish_and_exact_wake_receipts(self):
        start = dict(
            task_name="A",
            claim_id="claim",
            binding_id="binding",
            session_id=PRIVATE_MARKER,
            operation_id=uuid4().hex,
            provider="multica-review",
            origin_turn_id="origin",
            target={"body": PRIVATE_MARKER},
            started_at=time(),
        )
        self.commit(**start, kind="external_operation_started", status="waiting")
        run = self.commit(
            **start,
            kind="external_operation_finished",
            delivery_id=(key := uuid4().hex),
            result={"review_status": "completed", "summary": PRIVATE_MARKER},
            status="finished",
        )
        WakeState(self.profile).record(
            self.run_id,
            key,
            "native",
            dict(
                **start,
                delivery_id=key,
                transport_scope="native",
                at=time(),
                kind="external_wake_attempt",
                status="scheduled",
                reason=PRIVATE_MARKER,
                channel="native",
            ),
        )
        record_delivery(
            self.store,
            run,
            {"candidate": dict(start, binding_id="wrong"), "delivery_id": key},
            "delivery_consumed",
            "turn",
        )
        record_delivery(self.store, run, {"candidate": start, "delivery_id": key}, "delivery_accepted", "turn")
        (item,) = json.loads(self.get(PATH + "?endpoint=multica")[2])["items"]
        body = self.get(PATH + "/" + item["operation_id"])[2]
        check(PRIVATE_MARKER.encode() not in body)
        check(b"delivery_accepted" in body)
        check(b"delivery_consumed" not in body)
        check(b"wake_attempts" in body)
        equal(item["status"], "执行完成")
        equal(self.store.read(self.run_id)["revision"], run["revision"])
