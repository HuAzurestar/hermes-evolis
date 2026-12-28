"""Private worker for scripts/train_v10_snapshot.py. Never pass a live Profile."""

# ruff: noqa: S101, PLC0415  -- standalone test, browser dependencies optional for --check-only
import hashlib
import json
import re
import shutil
import sys
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from evolis.contracts.train_fleet import CreateFleetTrain
from evolis.contracts.train_picker import Query
from evolis.core.config.environment import process_environment
from evolis.surfaces.train_board import TrainBoard
from evolis.surfaces.train_control import TrainControl

__all__ = ["main"]

WORK = Path.cwd()
REF = Path(__file__).resolve().parents[5] / "docs/design/merge-train/v10/Evolis-Train-v10.html"
SHA = "bf606557cb431c24c690d64b313eb284af4e9c28815ddd8a9f7becf34b8fbe6e"
SIZES = [(960, 700), (1320, 800), (1920, 1080)]
NAME = "V10 隔离草稿"


def clone(folder):
    root = Path(folder) / "profile"
    store = root / "evolis"
    store.mkdir(parents=True)
    shutil.copyfile(WORK / "snapshot.sqlite3", store / "storage.sqlite3")
    shutil.copytree(WORK / "runs", store / "runs")
    return root


def verify_draft(root, before):
    rows = TrainBoard.fleet(root)["trains"]
    assert len(rows) == len(before) + 1
    assert all(t in rows for t in before)
    (draft,) = [t for t in rows if t not in before]
    assert draft["name"] == NAME
    assert draft["paused"]
    assert not draft["nodes"]
    assert not draft["target"]


def check_snapshot(report):
    with TemporaryDirectory() as folder:
        root = clone(folder)
        first = TrainBoard.pick(root, Query(kind="run", limit=5))
        assert first.next_cursor
        second = TrainBoard.pick(root, Query(kind="run", limit=5, cursor=first.next_cursor))
        assert second.items
        assert not {i.key for i in first.items}.intersection(i.key for i in second.items)
        rows = TrainBoard.fleet(root)["trains"]
        active = TrainBoard.overview(root)["trains"]
        train = next(t for t in active if any(n["run_id"] and n["title"] for n in t["nodes"]))
        original = next(t for t in rows if t["train_id"] == train["train_id"])
        report.update(
            runs=len(list((WORK / "runs").glob("*/run.json"))),
            active=len(train["nodes"]),
            total=len(original["nodes"]),
            revision=train["revision"],
        )
        change = CreateFleetTrain(action="create", expected_revision=0, name=NAME, idempotency_key=str(uuid4()))
        control = TrainControl(root, "develop")
        receipt = control.control_fleet(change, actor="dashboard-operator")
        assert control.control_fleet(change, actor="dashboard-operator") == receipt
        verify_draft(root, rows)
        report["isolated_create_replay"] = True
        return train


def main():
    if not __debug__ or not all(
        Path(process_environment()[k]).resolve().is_relative_to(WORK) for k in ("HOME", "HERMES_HOME", "TMPDIR")
    ):
        raise RuntimeError("Use scripts/train_v10_snapshot.py")
    output, bundle, digest = sys.argv[1:4]
    out = Path(output)
    assert hashlib.sha256(REF.read_bytes()).hexdigest() == SHA
    assert hashlib.sha256((WORK / "snapshot.sqlite3").read_bytes()).hexdigest() == digest
    report = dict(reference_sha256=SHA, database_sha256=digest, browser_complete=False)
    try:
        train = check_snapshot(report)
        if "--check-only" not in sys.argv:
            run_browser(out, Path(bundle), train, report)
    finally:
        (out / "trace.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")


def capture(tabs, output, record, scene, frame):
    page, ref = tabs
    out, size = output
    ref.evaluate("n => {paused = true; jump(n)}", frame)
    boxes = {}
    for tab, key, selector in ((ref, "reference", "#app main .panel"), (page, "actual", ".v10")):
        tab.mouse.move(0, 0)
        tab.evaluate("document.fonts.ready")
        dest = out / f"{size}-{scene}-{key}.png"
        tab.screenshot(path=dest, animations="disabled", caret="hide")
        box = tab.locator(selector).first.bounding_box()
        assert box
        boxes[key] = box
    delta = {k: round(v - boxes["reference"][k], 1) for k, v in boxes["actual"].items()}
    record["screens"].append(dict(scene=scene, frame=frame, boxes=boxes, delta_px=delta))
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.locator(".v10-head button:visible").evaluate_all(
        "els => els.every(e => e.getBoundingClientRect().right <= innerWidth + 1 "
        "&& e.getBoundingClientRect().left >= -1)"
    )


def guard(route, site, record):
    req = route.request
    url = urlsplit(req.url)
    query = parse_qs(url.query)
    allowed = req.url.startswith(site + "/") and req.method == "GET"
    if url.path.endswith("/train/pick"):
        if allowed and query.get("kind", [""])[0] in ("git_tag", "github_issue", "github_pr"):
            # Keep speculative tab reads isolated, including from public GitHub.
            route.fulfill(json={"items": [], "next_cursor": None, "search_scope": "repository",
                                "association_only": query["kind"] != ["github_issue"], "revalidate": True})
            return
        allowed &= query.get("kind") == ["run"]
    if url.path.endswith("/train/catalog"):
        allowed &= not url.query
    if req.method == "POST" and record.get("allow_create"):
        allowed = (
            req.url == site + "/api/v1/profiles/default/train/fleet"
            and req.post_data_json.get("action") == "create"
            and req.post_data_json.get("name") == NAME
        )
        if allowed:
            record["allow_create"] = False
    if not allowed:
        record["blocked"].append([req.method, url.path])
        route.abort()
    else:
        route.continue_()


def exercise(page, site, train, record, snap):
    from playwright.sync_api import expect

    def button(name):
        return page.get_by_role("button", name=name, exact=True)

    assert page.goto(site + "/p/default/train?train=" + train["train_id"]).status == HTTPStatus.OK
    page.evaluate("window.originalShell = true")
    cards = page.locator('[data-lane="0"]')
    expect(cards).to_have_count(len(train["nodes"]))
    expect(page.locator(".v10-tabs button")).to_have_count(2)
    expect(page.locator(".train-desk,.tw-modes,.tw-scope")).to_have_count(0)
    expect(page.locator(".v10-labels b")).to_have_count(4)
    assert page.locator(".v10-flow").evaluate("e => e.scrollWidth <= e.clientWidth + 1")
    node = next(n for n in train["nodes"] if n["run_id"] and n["title"])
    title = node["title"][:16]
    card = cards.filter(has_text=title).first
    expect(card).to_be_visible()
    snap("lanes", 0)
    archive = page.get_by_role("button", name=re.compile("^历史归档"))
    if record["archived"]:
        archive.click()
        expect(page.locator(".v10 footer li")).to_have_count(record["archived"])
        archive.click()
    expect(page.locator(".v10 footer")).to_contain_text("调度记录")
    card.click()
    expect(page.locator(".v10-info")).to_contain_text(title)
    snap("detail", 37)
    button("依赖 DAG").click()
    nodes = page.locator(".v10-node")
    expect(nodes.filter(has_text=title).first).to_be_visible()
    snap("dag", 21)
    button("聚焦关系").click()
    expect(nodes.filter(has_text=title).first).to_be_visible()
    button("显示全部").click()
    button("收起 ×").click()
    button("四泳道").click()
    page.locator(".v10-title").click()
    snap("selector", 1)
    button("＋ 新建列车").click()
    picker(page, snap)
    expect(card).to_be_visible()
    assert not record["blocked"]
    page.locator(".v10-title").click()
    button("＋ 新建列车").click()
    page.get_by_label("列车名称").fill(NAME)
    record["allow_create"] = True
    button("保存并停发").click()
    expect(page.locator(".v10-title")).to_contain_text(NAME)
    expect(page.locator(".v10-empty")).to_be_visible()
    assert not record["allow_create"]
    page.locator(".v10-title").click()
    page.locator(".v10-menu").get_by_text(train["name"], exact=True).first.click()
    expect(card).to_be_visible()
    card.click()
    page.locator('.v10-info a[href*="/runs?selected="]').click()
    expect(page.locator(".run-pane")).to_have_attribute("data-run", node["run_id"])
    assert page.evaluate("window.originalShell")


def picker(page, snap):
    from playwright.sync_api import expect

    dialog = page.get_by_role("dialog")

    def button(name):
        return dialog.get_by_role("button", name=name, exact=True)

    name = dialog.get_by_label("列车名称")
    expect(name).to_have_value("")
    expect(dialog.get_by_label("目标分支")).to_have_value("")
    for label in ("Multica Issue", "GitHub Issue", "GitHub PR", "Git Tag", "Run"):
        expect(dialog.get_by_role("button", name=label, exact=True)).to_be_visible()
    entries = dialog.locator(".v10-entry")
    expect(entries).to_have_count(5)
    snap("assembly", 7)
    first = entries.first.get_attribute("title")
    assert first
    button("下一页").click()
    expect(entries.first).not_to_have_attribute("title", first)
    expect(dialog.locator(".v10-pages")).to_contain_text("第 2 页")
    button("上一页").click()
    expect(entries.first).to_have_attribute("title", first)
    key = first.rsplit(" · ", 1)[-1]
    dialog.get_by_label("搜索来源").fill(key)
    expect(entries).to_have_count(1)
    expect(entries.first).to_have_attribute("title", first)
    button("取消").click()
    expect(dialog).to_have_count(0)


def viewport(browser, dimensions, out, train, record):
    w, h = dimensions
    size = f"{w}x{h}"
    import test_dashboard_api_runtime as runtime

    case = runtime.CombinedDashboardTests()
    root = clone(case.enter_tempdir())
    viewport_size = dict(width=w, height=h)
    ref = browser.new_page(viewport=viewport_size)
    page = browser.new_page(viewport=viewport_size, color_scheme="dark", service_workers="block")
    page.set_default_timeout(30000)
    try:
        site = case.browser_site(root, True)
        assert urlsplit(site).hostname == "127.0.0.1"
        page.context.add_cookies([dict(name="operator", value="fixture", url=site + "/")])
        page.context.route("**/*", lambda route: guard(route, site, record))
        page.on("pageerror", lambda error: record["errors"].append(str(error)))
        page.on(
            "response",
            lambda res: (
                record["http"].append([res.request.method, urlsplit(res.url).path, res.status])
                if "/train/" in res.url
                else None
            ),
        )
        ref.context.route("**/*", lambda r: r.continue_() if r.request.url == REF.as_uri() else r.abort())
        ref.goto(REF.as_uri())
        before = TrainBoard.fleet(root)["trains"]
        exercise(
            page, site, train, record, lambda scene, frame: capture((page, ref), (out, size), record, scene, frame)
        )
        verify_draft(root, before)
        assert not record["errors"]
        assert not record["blocked"]
        assert all(status == HTTPStatus.OK for _, _, status in record["http"])
    except Exception:
        page.screenshot(path=out / f"{size}-error.png")
        raise
    finally:
        page.context.close()
        ref.context.close()
        case.doCleanups()


def run_browser(out, bundle, train, report):
    import test_dashboard_api_runtime as runtime
    from playwright.sync_api import expect, sync_playwright

    from evolis.surfaces.dashboard import dashboard_react

    expect.set_options(timeout=30000)
    failures = []
    html = ['<meta charset="utf-8"><title>Train V10</title><h1>V10 样片（左）与快照（右）</h1>']
    with (
        sync_playwright() as pw,
        patch.object(dashboard_react, "BUNDLE_ROOT", bundle),
        patch.object(runtime.updates, "check_releases", return_value={}),
    ):
        browser = pw.chromium.launch(executable_path=process_environment().get("TRAIN_CHROMIUM"))
        report["chromium"] = browser.version
        for w, h in SIZES:
            size = f"{w}x{h}"
            record = report[size] = dict(archived=report["total"] - report["active"], screens=[], http=[], errors=[], blocked=[])
            try:
                viewport(browser, (w, h), out, train, record)
            except Exception as exc:
                record["errors"].append(str(exc))
                failures.append(size)
            for item in record["screens"]:
                prefix = size + "-" + item["scene"]
                html.append(f"<h2>{prefix}</h2>")
                for key in ("reference", "actual"):
                    html.append(f'<img width="49%" src="{prefix}-{key}.png" alt="{key}">')
        browser.close()
    (out / "index.html").write_text("\n".join(html))
    assert not failures, failures
    report["browser_complete"] = True


if __name__ == "__main__":
    main()
