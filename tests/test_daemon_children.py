# ruff: noqa: PT009, PT027 -- use the repository's unittest runner
import asyncio
import os
import signal
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from evolis.surfaces.daemon.children import ChildSupervisor

if os.name == "posix":
    import fcntl

_TIMEOUT = 5.0


@unittest.skipUnless(os.name == "posix", "requires POSIX process groups")
class ChildSupervisorTests(unittest.IsolatedAsyncioTestCase):
    def supervisor(self, grace_seconds=0.1):
        supervisor = ChildSupervisor(grace_seconds=grace_seconds)
        self.addAsyncCleanup(supervisor.close)
        return supervisor

    def scratch(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name)

    async def spawn_python(self, supervisor, script, *args, **options):
        return await supervisor.spawn(
            [sys.executable, "-I", "-B", "-c", textwrap.dedent(script), *args], **options
        )

    async def wait_for_file(self, path):
        async def check():
            while not path.exists():
                await asyncio.sleep(0.01)

        await asyncio.wait_for(check(), _TIMEOUT)

    def assert_reaped(self, child):
        with self.assertRaises(ChildProcessError):
            os.waitpid(child.pid, os.WNOHANG)

    async def test_launch_uses_literal_argv_new_group_and_devnull(self):
        supervisor = self.supervisor()
        directory = self.scratch()
        child = await self.spawn_python(
            supervisor,
            """
            import os, pathlib, sys
            assert os.getpgrp() == os.getpid()
            assert sys.stdin.read() == ''
            assert all(os.fstat(fd).st_rdev == os.stat(os.devnull).st_rdev for fd in (0, 1, 2))
            pathlib.Path(sys.argv[2]).write_text(sys.argv[1] + os.environ['MARKER'])
            """,
            "$(not-a-command); *",
            str(directory / "result"),
            env={"MARKER": " literal"},
        )
        self.assertEqual(await asyncio.wait_for(child.wait(), _TIMEOUT), 0)
        self.assertEqual((directory / "result").read_text(), "$(not-a-command); * literal")
        self.assertEqual(child.returncode, 0)
        self.assert_reaped(child)
        with patch("evolis.surfaces.daemon.children.os.killpg") as killpg:
            await supervisor.close()
            killpg.assert_not_called()

    async def test_close_terminates_all_groups_and_reaps_children(self):
        supervisor = self.supervisor()
        children = [await self.spawn_python(supervisor, "import time; time.sleep(30)") for _ in range(2)]
        await asyncio.wait_for(supervisor.close(), _TIMEOUT)
        for child in children:
            self.assertEqual(await child.wait(), -signal.SIGTERM)
            self.assert_reaped(child)
        await supervisor.close()
        with self.assertRaisesRegex(RuntimeError, "closed"):
            await supervisor.spawn([sys.executable])

    async def test_grace_allows_term_handler_to_exit(self):
        supervisor = self.supervisor(grace_seconds=0.3)
        directory = self.scratch()
        child = await self.spawn_python(
            supervisor,
            """
            import pathlib, signal, sys, time
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(23))
            pathlib.Path(sys.argv[1]).touch()
            time.sleep(30)
            """,
            str(directory / "ready"),
        )
        await self.wait_for_file(directory / "ready")
        await asyncio.wait_for(supervisor.close(), _TIMEOUT)
        self.assertEqual(child.returncode, 23)
        self.assert_reaped(child)

    async def test_escalates_and_reaps_term_ignoring_direct_child(self):
        supervisor = self.supervisor()
        ready = self.scratch() / "ready"
        child = await self.spawn_python(
            supervisor,
            """
            import pathlib, signal, sys, time
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            pathlib.Path(sys.argv[1]).touch()
            time.sleep(30)
            """,
            str(ready),
        )
        await self.wait_for_file(ready)
        await asyncio.wait_for(supervisor.close(), _TIMEOUT)
        self.assertEqual(child.returncode, -signal.SIGKILL)
        self.assert_reaped(child)

    async def test_kills_term_ignoring_descendant_even_after_leader_exits(self):
        supervisor = self.supervisor()
        directory = self.scratch()
        descendant = """
            import fcntl, pathlib, signal, sys, time
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            directory = pathlib.Path(sys.argv[1])
            with (directory / 'held').open('wb') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                (directory / 'ready').touch()
                time.sleep(30)
        """
        child = await self.spawn_python(
            supervisor,
            """
            import subprocess, sys, time
            subprocess.Popen([sys.executable, '-I', '-B', '-c', *sys.argv[1:]])
            time.sleep(30)
            """,
            textwrap.dedent(descendant),
            str(directory),
        )
        await self.wait_for_file(directory / "ready")
        await asyncio.wait_for(supervisor.close(), _TIMEOUT)
        self.assertEqual(child.returncode, -signal.SIGTERM)
        self.assert_reaped(child)

        # The kernel releases the lock on exit even if the orphan remains a
        # zombie until its new parent reaps it. Do not signal it by a stale PID.
        async def lock_released():
            with (directory / "held").open("rb+") as lock:
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        await asyncio.sleep(0.01)
                    else:
                        return

        await asyncio.wait_for(lock_released(), _TIMEOUT)

    async def test_cancelled_wait_and_close_do_not_cancel_cleanup(self):
        supervisor = self.supervisor()
        child = await self.spawn_python(supervisor, "import time; time.sleep(30)")
        waiter = asyncio.create_task(child.wait())
        await asyncio.sleep(0)
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter

        first_close = asyncio.create_task(supervisor.close())
        await asyncio.sleep(0)
        first_close.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first_close
        with self.assertRaisesRegex(RuntimeError, "closed"):
            await supervisor.spawn([sys.executable])
        await asyncio.wait_for(asyncio.gather(supervisor.close(), supervisor.close()), _TIMEOUT)
        self.assertEqual(await child.wait(), -signal.SIGTERM)
        self.assert_reaped(child)

    async def test_failed_spawn_leaves_supervisor_usable(self):
        supervisor = self.supervisor(grace_seconds=0)
        with self.assertRaises(FileNotFoundError):
            await supervisor.spawn([str(self.scratch() / "missing-executable")])
        child = await self.spawn_python(supervisor, "raise SystemExit(9)")
        self.assertEqual(await asyncio.wait_for(child.wait(), _TIMEOUT), 9)
        self.assert_reaped(child)

    async def test_invalid_grace_is_rejected(self):
        for grace in (-1.0, float("nan"), float("inf")):
            with self.subTest(grace=grace), self.assertRaises(ValueError):
                ChildSupervisor(grace_seconds=grace)

    async def test_requires_absolute_executable_argv(self):
        supervisor = self.supervisor()
        for argv in ([], ["python"], sys.executable):
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                await supervisor.spawn(argv)
