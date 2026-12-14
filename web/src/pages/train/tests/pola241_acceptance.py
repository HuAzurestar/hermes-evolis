"""POLA-241: black-box #229 UI over a disposable real Fleet. No external actions.

Run from a clean lab with installed wheel + Playwright, isolated HOME, HERMES_HOME
and TMPDIR. Arguments: Train-Workbench.html, new output directory. All identifiers,
pack inputs and smoke outcomes below are fixtures, not real releases or approvals.
"""
import hashlib
import json
import os
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from evolis.storage.train_dispatch import DispatchIndex
from evolis.storage.train_queue import QueueChanged
from evolis.surfaces.dashboard.dashboard import DashboardServer
from evolis.surfaces.dashboard.dashboard_react import BUNDLE_ROOT
from evolis.surfaces.dashboard_api.transport import run_dashboard
from evolis.surfaces.train_control import TrainControl
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import RunNode

TAG = '0.3.46.20261213125726.40e'
SHA = 'd0c8611b84ec00f80bb28e92ceac04a5be71c354'
REF = 'd7e2f45c821b091027bb4afdcea6f660cc0fbe78dc64482280f226326f5abcce'
IDS = {k: (k.lower() if k != 'G' else '70').ljust(32, '0') for k in 'ABCDEFG'}
NAMES = {v: k for k, v in IDS.items()}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def dump(path, data):
    with path.open('x') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write('\n')


def shot(page, out, name):
    page.screenshot(path=out / (name + '.png'), full_page=True, animations='disabled', scale='css')


def reference(browser, html, out):
    assert digest(html) == REF
    ctx = browser.new_context(viewport={'width': 1600, 'height': 1000}, offline=True)
    p = ctx.new_page()
    p.goto(html.as_uri())
    def text(sel):
        return p.locator(sel).inner_text()
    def step():
        p.locator('#advance').click()
    assert p.locator('#board g[data-id=pack]').count() == 1
    assert all(k in text('#board') for k in ['工单依赖', '热测', '合并与集成热测', '发车'])
    assert 'PK-M' in text('#detail')
    traces = {}
    for i, (route, final, busy) in enumerate([('M', 2, 'M'), ('AC', 4, 'A'), ('CA', 2, 'C')]):
        p.get_by_text('重置本列车示例', exact=True).click()
        p.locator('input[name=plan]').nth(i).check()
        traces[route] = []
        for n in range(final + 1):
            if n:
                step()
            traces[route].append([text('#rail'), text('#scope'), text('#deps')])
            assert ('已解锁' in text('#deps')) == (n == final)
            if n == 1:
                assert busy + ' 占用' in text('#scope')
                assert p.locator('input[name=plan]:disabled').count() == 3
                if not i:
                    shot(p, out, 'ref-M-busy')
                    p.locator('#train').select_option('1')
                    assert 'TRN-008' in text('#identity') and '空闲' in text('#scope')
                    p.locator('#project').select_option(index=1)
                    assert 'TRN-007' not in text('#train') and 'TRN-012' in text('#identity')
                    p.locator('#train').select_option('3')
                    assert 'TRN-016' in text('#identity') and '空闲' in text('#scope')
                    traces['other_project'] = [text('#identity'), text('#scope'), text('#train')]
                    shot(p, out, 'ref-atlas')
                    p.locator('#project').select_option(index=0)
                    assert 'TRN-007' in text('#identity') and 'M 占用' in text('#scope')
        assert 'HT-D' in text('#detail')
        shot(p, out, 'ref-' + route + '-unlocked')
        if route == 'M':
            for _ in range(3):
                step()
            assert p.locator('#advance').is_disabled() and 'DEV-D' in text('#detail')
            traces['end'] = [text('#rail'), text('#detail')]
    ctx.close()
    dump(out / 'reference.json', traces)
    print('Reference: scoped selectors + M/AC/CA and D simulation passed')


def profile(data, name, order, solo='', limit=4, deps=None, pending=''):
    root = data / 'profiles' / name
    root.mkdir(parents=True)
    (root / 'config.yaml').write_text('{}\n')
    c = TrainControl(root, 'develop')
    f = c.fleet
    deps = {'D': 'BC'} if deps is None else deps
    if limit != 4:
        f.configure(0, limit)
    for key in order:
        uid = IDS[key]
        stamp = '20261213000000-' + uid[:3]
        car = Car('release-' + stamp, uid.ljust(40, '0'), fixed_tag='0.3.46.' + stamp.replace('-', '.'))
        f.add(f.read().revision, RunNode(uid, car, status='pending' if key in pending else 'completed', no_pack=key in solo))
    for child, parents in deps.items():
        f.add(f.read().revision, RunNode(IDS[child], None, after=tuple(IDS[k] for k in parents), placeholder=True))
    return c


def letters(ids):
    return ''.join(NAMES[x] for x in ids)


def batches(c):
    return [letters(group) for group in c.read('plan')['batches']]


def reserve(c, group):
    # Feed test-only inputs to the installed storage layer, never a real dispatch endpoint.
    assert batches(c)[0] == group
    plan = c.read('plan')
    index = DispatchIndex(c.fleet.storage.database)
    pack = 'test-' + group
    spec = dict(target='develop', pack_id=pack, sources=plan['assembly']['batches'][0]['cars'], version='0.3.47')
    index.record_pack(pack, spec)
    saved = index.pack(pack)
    assert saved is not None
    index.dispatch('develop', plan['revision'], saved)
    active = index.bind('develop', pack, hashlib.sha256(pack.encode()).hexdigest()[:32])
    assert index.current('develop') == active
    return active


def finish(c, active, status='passed'):
    result = c.fleet.finish_dispatch(active, {'status': status, 'fixed_tag': active['version']})
    assert result == DispatchIndex(c.fleet.storage.database).outcome(active['pack_id'])
    assert result['phase'] == ('completed' if status == 'passed' else 'post_smoke_failed')
    return result


def matrix(browser, data, out, extended):
    rejected = {}
    if extended:
        first = 'four'
        four = profile(data, first, 'ABCD', 'AD', 2, deps={}, pending='D')
    else:
        first = 'joined'
        joined = profile(data, 'joined', 'BAC', 'B')
        solo = profile(data, 'solo', 'BCA', 'BC')
        late = profile(data, 'late', 'BAC', 'B', 1)
        reverse = profile(data, 'reverse', 'CBA', 'BC')
        failure = profile(data, 'failure', 'BAC', 'B')
        control = profile(data, 'other', 'E', deps={})
        assert batches(joined) == ['B', 'AC'] and batches(late) == ['B', 'A', 'C']
        assert batches(solo) == ['B', 'C', 'A'] and batches(reverse) == ['C', 'B', 'A']
        before = joined.read('graph')
        for label, op in [('cycle', lambda: joined.fleet.add_dependency(before['revision'], IDS['B'], IDS['D'])),
                          ('release', lambda: joined.fleet.add(before['revision'], RunNode(IDS['E'], None, workflow_id='evolis-development', placeholder=True))),
                          ('pack', lambda: joined.fleet.add(before['revision'], RunNode(IDS['E'], None, workflow_id='evolis-train-pack', placeholder=True)))]:
            try:
                op()
            except ValueError as e:
                rejected[label] = str(e)
            else:
                raise AssertionError(label)
            assert joined.read('graph') == before
        assert 'cycle' in rejected['cycle'] and all('promote' in rejected[k] for k in ('release', 'pack'))
        dump(out / 'negative.json', rejected)
    server = DashboardServer(0, data_root=data, initial_profile=first)
    worker = Thread(target=run_dashboard, args=(server,), daemon=True)
    ctx = browser.new_context(viewport={'width': 1680, 'height': 1100}, color_scheme='dark', service_workers='block')
    errors, requests, states, events = [], [], [], []
    def permit(route):
        r = route.request
        if r.url.startswith(server.url + '/') and r.method == 'GET':
            route.continue_()
        else:
            errors.append([r.method, urlsplit(r.url).path]); route.abort()
    ctx.route('**/*', permit)
    p = ctx.new_page()
    responses = []
    def observe(r):
        u = urlsplit(r.url)
        if '/train/' in u.path:
            requests.append([r.request.method, u.path, u.query, r.status])
            responses.append(r)
    def inspect(c, label, wait, ready='', selected='D', capture=False):
        nonlocal p
        if p.url != 'about:blank':
            p.close()
            p = ctx.new_page()
        p.on('pageerror', lambda e: errors.append(str(e)))
        p.on('response', observe)
        name = c.root.name
        responses.clear()
        url = f'{server.url}/p/{name}/train'
        assert p.goto(url).status == 200
        expect(p.get_by_text('Departure preview', exact=True)).to_be_visible()
        expect(p.locator('.train-node')).to_have_count(len(c.read('graph')['dag']['nodes']))
        assert not p.locator('details').count() and not errors, errors
        assert len(responses) >= 4, requests[-6:]
        views = {}
        for r in list(responses):
            u = urlsplit(r.url)
            assert r.status == 200 and u.query == 'target=develop' and u.path.startswith(f'/api/v1/profiles/{name}/train/')
            key = u.path.split('/')[-1]
            payload = r.json()
            assert payload == c.read(key), (key, payload, c.read(key))
            assert key not in views or payload == views[key]
            views[key] = payload
        assert set(views) == {'graph','plan','queue','config'}
        dag = views['graph']['dag']
        assert set(letters(dag['startable'])) == set(ready)
        graph = {NAMES[n['run_id']]: n for n in dag['nodes']}
        p.locator(f'.train-node[aria-label^="{IDS[selected]}"]').click()
        desk = p.locator('.train-desk')
        assert 'Preview only.' in desk.inner_text()
        assert desk.locator('fieldset:disabled').count() >= 1
        assert not desk.locator('input[type=radio]').count()
        if selected in 'DFG':
            n = graph[selected]
            assert letters(n['after']) == ('BC' if selected == 'D' else 'AB')
            assert letters(n['unlanded_predecessors']) == wait
            assert n['source_run_id'] is None and n['lifecycle'] == 'not_created'
            fields = p.locator('.train-fields dd')
            for idx, keys in enumerate([letters(n['after']), wait]):
                assert fields.nth(idx).locator('code').evaluate_all('els=>els.map(e=>e.title)') == [IDS[k] for k in keys]
        eligible = p.locator('p').filter(has_text='Startable ·')
        assert set(eligible.locator('code').evaluate_all('els=>els.map(e=>e.title)')) == {IDS[k] for k in ready}
        assert p.locator('.train-batch').count() == len(batches(c))
        for i, group in enumerate(batches(c)):
            box = p.locator('.train-batch').nth(i)
            assert all(IDS[k][:8] in box.inner_text() for k in group)
        state = dict(label=label, profile=name, revision=views['graph']['revision'], wait=wait, startable=ready,
                     batches=batches(c), landed=[k for k,v in graph.items() if v['lifecycle']=='landed'],
                     headings=desk.locator('h1,h2,h3').all_inner_texts(), controls=desk.locator('select').evaluate_all('els=>els.map(e=>e.outerHTML.split(">",1)[0])'))
        states.append(state)
        dump(out / (label+'.json'), {'observed':state,'responses':views,'text':desk.inner_text()})
        if capture:
            shot(p, out, label)

        print(label, state['landed'], state['batches'], 'wait', wait, 'startable', ready, flush=True)
        return views
    def land(c, group, status='passed'):
        active = reserve(c, group)
        events.append([c.root.name, finish(c, active, status)])
    worker.start()
    try:
        if not extended:
            inspect(joined, '01-plan', 'BC', capture=True)
            assert p.locator('.train-membership').count() == 1
            assert p.locator('.train-canvas path[marker-end]').count() == 2
            for layer, counts in [('Dependencies',(2,0,4)), ('Batches',(0,1,4)), ('Focus',(2,0,3)), ('All',(2,1,4))]:
                p.get_by_role('button', name=layer, exact=True).click()
                assert tuple(p.locator(q).count() for q in ['.train-canvas path[marker-end]', '.train-membership', '.train-node']) == counts
            inspect(control, '02-other-profile', '', selected='E')
            assert IDS['B'][:8] not in p.locator('.train-desk').inner_text()
            main = ctx.request.get(server.url + '/api/v1/profiles/joined/train/graph?target=main')
            assert main.status == 200 and main.json()['dag']['nodes'] == []
            dump(out / 'main-target.json', main.json())
            land(joined, 'B')
            a = inspect(joined, '03-B-landed', 'C', capture=True)
            reservation = reserve(joined, 'AC')
            index = DispatchIndex(joined.fleet.storage.database)
            try:
                index.dispatch('develop', reservation['queue_revision'], {'pack_id':'test-different'})
            except QueueChanged as exc:
                assert 'reserved' in str(exc)
                rejected['slot'] = str(exc)
            else:
                raise AssertionError('second slot')
            b = inspect(joined, '04-AC-reserved', 'C', capture=True)
            assert a == b and index.current('develop') == reservation
            events.append(['joined',finish(joined, reservation)])
            inspect(joined, '05-AC-landed', '', 'D', capture=True)
            land(solo, 'B'); inspect(solo, '06-C-solo', 'C')
            land(solo, 'C'); inspect(solo, '07-C-before-A', '', 'D', capture=True)
            assert batches(solo) == ['A']
            land(late, 'B'); land(late, 'A'); inspect(late, '08-A-before-C', 'C')
            land(late, 'C'); inspect(late, '09-C-last', '', 'D')
            land(reverse, 'C'); inspect(reverse, '10-C-no-B', 'B', capture=True)
            land(reverse, 'B'); inspect(reverse, '11-B-last', '', 'D')
            land(failure, 'B'); land(failure, 'AC', 'failed')
            assert inspect(failure, '12-failed-smoke', 'C', capture=True)['config']['paused']
        else:
            active = reserve(four, 'A')
            assert batches(four) == ['A', 'BC']
            inspect(four, 'four-occupied', '', selected='A', capture=True)
            try:
                four.fleet.complete(active['queue_revision'], IDS['D'])
            except QueueChanged as exc:
                assert 'reserved dispatch' in str(exc)
                rejected['fourth_completion_during_first'] = str(exc)
            else:
                raise AssertionError('Expected reservation to fence admission on this pin')
            events.append(['four', finish(four, active)])
            # This is the pre-existing queue after A. Do not resubmit D completion.
            assert batches(four) == ['BC']
            inspect(four, 'four-after-first', '', selected='B', capture=True)
            for idx, split in enumerate([False, True]):
                c = profile(data, 'seven'+str(idx), 'ABECD', 'AE' if split else 'A', 2, {'F':'AB','G':'AB'})
                assert batches(c) == (['A','B','E','CD'] if split else ['A','BE','CD'])
                land(c, 'A')
                inspect(c, f'seven-{idx}-before', 'B', selected='F', capture=True)
                p.get_by_role('button', name='Group same prerequisites').click()
                assert p.locator('.train-table tbody tr').count() == 6 and p.locator('.train-node').count() == 7
                land(c, 'B' if split else 'BE')
                inspect(c, f'seven-{idx}-after', '', 'FG', selected='G')
        assert not errors, errors
    finally:
        ctx.close()
        server.update_check.shutdown()
        worker.join(10)
        server.server_close()
        dump(out / 'trace.json', dict(port=server.server_port, stopped=not worker.is_alive(), reads=requests,
             errors=errors, states=states, fixture_outcomes=events, rejected=rejected))
        assert not worker.is_alive()


def main():
    html, out = (Path(v).resolve() for v in sys.argv[1:3])
    assert sys.argv[3:] in ([], ['--extended-only'])
    extended = bool(sys.argv[3:])
    assert __debug__ and sys.flags.isolated and sys.prefix != sys.base_prefix
    assert version('hermes-evolis') == '0.3.46.post20261213125726+g40e'
    assert BUNDLE_ROOT.is_relative_to(Path(sys.prefix))
    assert all(Path(os.environ[k]).resolve().is_relative_to(Path.cwd()) for k in ('HOME','HERMES_HOME','TMPDIR'))
    assert not any(k.startswith('EVOLIS_') for k in os.environ)
    assert out.is_relative_to(Path.cwd()) and html.is_relative_to(Path.cwd())
    out.mkdir()
    with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as root, sync_playwright() as pw:
        b = pw.chromium.launch(channel='chrome', args=['--disable-background-networking'])
        try:
            dump(out/'identity.json', dict(tag=TAG, commit=SHA, package=version('hermes-evolis'), chrome=b.version,
                 python=sys.version, playwright=version('playwright'), reference=digest(html), script=digest(Path(__file__)),
                 assets={str(f.relative_to(BUNDLE_ROOT)):digest(f) for f in BUNDLE_ROOT.rglob('*') if f.is_file()},
                 fixture_ids=IDS, note='Synthetic queue, manifest and smoke inputs. Real packaged Dashboard, GETs, planner and local storage. No CI, upstream Run or external delivery.'))
            if not extended:
                reference(b, html, out)
            matrix(b, Path(root), out, extended)
        finally:
            b.close()
    print('PASS', 'extended' if extended else 'core', 'regressions only; not full POLA-241 acceptance')


if __name__ == '__main__':
    main()
