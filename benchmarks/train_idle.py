"""Isolated worker probe; install psutil in the benchmark environment only."""

import argparse
import asyncio
import gc
import json
import math
import platform
import sys
import time
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import psutil

from evolis.storage.database import Database
from evolis.storage.train_queue import QueueStorage
from evolis.surfaces.daemon import train_worker
from evolis.workflows.merge_train.fleet import Fleet, FleetState
from evolis.workflows.merge_train.queue import RunNode


def percentile(values, fraction):
    return sorted(values)[math.ceil(len(values) * fraction) - 1] if values else None


def seed(fleet, size):
    state = FleetState(tuple(RunNode(str(i), None, placeholder=True) for i in range(size)))
    fleet.storage.write(0, json.dumps({'nodes': [vars(node) for node in state.nodes]}), 'fixture')


async def idle_window(process, seconds):
    rss = [process.memory_info().rss]
    start = time.monotonic()
    cpu = time.process_time()
    while (remaining := start + seconds - time.monotonic()) > 0:
        await asyncio.sleep(min(60, remaining))
        rss.append(process.memory_info().rss)
    elapsed = time.monotonic() - start
    used = time.process_time() - cpu
    return elapsed, used, rss


async def measure(root, seconds, events, size):
    db = Database.for_profile(root)
    fleet = Fleet(QueueStorage(db, 'develop'))
    seed(fleet, size)
    loop = asyncio.get_running_loop()
    process = psutil.Process()
    completed = asyncio.Queue()
    calls = []
    reads = []
    children = []
    decide = getattr(train_worker, '_decide', None)
    job = train_worker._job
    read = Fleet.read

    def observe(event, _args):
        if event == 'subprocess.Popen':
            children.append(time.monotonic())

    def projection(self):
        reads.append(time.monotonic())
        return read(self)

    def measured(*args, **kwargs):
        start = time.thread_time_ns()
        result = (decide or job)(*args, **kwargs)
        end = time.perf_counter_ns()
        calls.append((time.thread_time_ns() - start) / 1e6)
        loop.call_soon_threadsafe(completed.put_nowait, end)
        return result

    sys.addaudithook(observe)
    with patch.object(Fleet, 'read', projection), patch.object(train_worker, '_decide' if decide else '_job', measured):
        gc.collect()
        before = process.memory_info().rss
        task = asyncio.create_task(train_worker.prepack_loop(root))
        try:
            await asyncio.wait_for(completed.get(), 10)
            await asyncio.sleep(0.1)
            startup = calls.pop()
            if calls or children:
                raise RuntimeError('Unexpected worker activity before idle window')
            reads.clear()
            stamp = db.path.stat().st_mtime_ns
            elapsed, used, rss = await idle_window(process, seconds)
            idle = dict(seconds=elapsed, single_core_pct=100 * used / elapsed, cpu_ms=used * 1000,
                        rss_delta_MB=(max(rss) - before) / 1e6, startup_ms=startup, projections=len(reads),
                        db_mtime_unchanged=stamp == db.path.stat().st_mtime_ns, subprocesses=len(children),
                        reconciliation_thread_ms=calls.copy() if decide else None)
            if task.done():
                await task
            while not completed.empty():
                completed.get_nowait()
            if events and not decide:
                raise ValueError('Event measurement needs the event worker')
            return await event_trial(fleet, events, completed, size, idle)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


async def event_trial(fleet, events, completed, size, idle):
    latency = []
    writes = []
    for index in range(events):
        # Start before a real local control mutation, not inside a callback.
        begin = time.perf_counter_ns()
        fleet.set_pause(index + 1, paused=not index % 2, reason='probe')
        writes.append((time.perf_counter_ns() - begin) / 1e6)
        end = await asyncio.wait_for(completed.get(), 2)
        if end < begin:
            raise RuntimeError('Unexpected reconciliation during event trial')
        latency.append((end - begin) / 1e6)
    return dict(python=platform.python_version(), nodes=size, idle=idle, events=len(latency),
                p95_ms=percentile(latency, .95), p99_ms=percentile(latency, .99),
                write_p50_ms=percentile(writes, .50), write_p95_ms=percentile(writes, .95))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--seconds', type=float, default=1800)
    parser.add_argument('--events', type=int, default=0)
    parser.add_argument('--nodes', type=int, default=1250)
    args = parser.parse_args()
    with TemporaryDirectory() as directory:
        report = asyncio.run(measure(Path(directory), args.seconds, args.events, args.nodes))
        sys.stdout.write(json.dumps(report) + '\n')
