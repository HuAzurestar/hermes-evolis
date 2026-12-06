"""Local wake tests: disposable SQLite profiles and a fake Hermes launcher."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from threading import Event, Thread
import unittest
from unittest.mock import patch

import evolis.external_wake_cli as wake
from evolis.core.config import legacy_env
from evolis.external_await import ExternalAwait
from evolis.session_binding import SessionBinding


SID = '20261129_121314_a012bc'
OTHER = '20261129_121315_b012cd'
LOCAL_ID = 'local-' + 'ab' * 32
MESSAGE = '[Evolis continuation:' + 'a' * 32 + ']'


@unittest.skipUnless(wake.fcntl is not None and hasattr(os, 'O_NOFOLLOW'), 'requires POSIX file locks')
class ExternalWakeCliTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.home = self.root / 'profiles' / 'tester'
        self.home.mkdir(parents=True)
        self.make_db(self.home, SID)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.launcher = self.bin / 'hermes'
        # The fake CLI checks the exact argv independently of the test spy and
        # writes stdin back to the expected profile, never contacting a model.
        self.launcher.write_text(
            '#!/bin/sh\n'
            '[ "$#" = 8 ] && [ "$1" = --profile ] && [ "$3" = chat ] &&\n'
            '[ "$4" = --resume ] && [ "$6" = --oneshot ] &&\n'
            '[ "$7" = --query-file ] && [ "$8" = - ] || exit 15\n'
            'printf "%s\\n%s\\n" "$2" "$5" > "$HERMES_HOME/seen-args"\n'
            '/bin/cat > "$HERMES_HOME/seen-stdin"\n', encoding='utf-8')
        self.launcher.chmod(0o700)
        environment = patch.dict(os.environ, {wake.OPT_IN: '1', 'PATH': str(self.bin)}, clear=True)
        self.env = environment.start()
        self.addCleanup(environment.stop)

    @staticmethod
    def make_db(home, session_id, source='cli', end_reason=None, *, chat_id=None, parent=None):
        with closing(sqlite3.connect(home / 'state.db')) as conn, conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY, source TEXT, end_reason TEXT, title TEXT, chat_id TEXT, parent_session_id TEXT
            )''')
            conn.execute('INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)',
                         (session_id, source, end_reason, SID, chat_id, parent))

    def resume(self, session_id: str | None = SID, message=MESSAGE, home=None):
        return wake.resume_local_session(self.home if home is None else home, session_id, message)

    def test_off_unless_explicit_and_does_not_touch_state(self):
        for value in (None, '', 'true', '0', 'yes', ' 1'):
            with self.subTest(value=value):
                if value is None:
                    self.env.pop(wake.OPT_IN, None)
                else:
                    self.env[wake.OPT_IN] = value
                self.assertEqual(self.resume(), {'status': 'disabled', 'reason': 'disabled'})
        self.assertFalse((self.home / wake._STATE_DIR).exists())
        self.assertFalse((self.home / 'seen-args').exists())

    def test_exact_named_profile_and_stdin_with_real_fake_cli(self):
        self.env['LANG'] = 'en_US.UTF-8'
        self.assertEqual(wake._launcher(self.home)[1]['LANG'], 'en_US.UTF-8')
        self.env['HERMES_HOME'] = str(self.root / 'another-profile')
        self.env['HERMES_TUI_GATEWAY_URL'] = 'ws://remote.invalid/'
        (self.root / 'active_profile').write_text('another-profile', encoding='utf-8')
        self.assertEqual(self.resume(), {'status': 'scheduled', 'reason': 'cli_zero_exit'})
        self.assertEqual((self.home / 'seen-args').read_text(), f'tester\n{SID}\n')
        self.assertEqual((self.home / 'seen-stdin').read_bytes(), MESSAGE.encode('ascii'))

    def test_pinned_profile_policy_honors_legacy_override_and_never_reads_dotenv(self):
        self.env.pop(wake.OPT_IN)
        (self.home / '.env').write_text(f'{wake.OPT_IN}=1\n', encoding='utf-8')
        binding = SessionBinding(self.home)
        worker = ExternalAwait(binding, None, lambda: True)
        self.assertEqual(worker.resume(self.home, SID, MESSAGE)['status'], 'disabled')
        (self.home / 'evolis.yaml').write_text('allow_local_cli_wake: true\n', encoding='utf-8')
        self.env[wake.OPT_IN] = '0'
        binding.config.reload()
        with patch.object(legacy_env, '_wake_warned', Event()), self.assertLogs(legacy_env.__name__) as log:
            for _ in range(2):
                self.assertEqual(worker.resume(self.home, SID, MESSAGE)['status'], 'disabled')
        self.assertEqual(len(log.records), 1)
        self.assertNotIn(MESSAGE, log.output[0])
        self.assertFalse((self.home / 'seen-stdin').exists())
        self.env.pop(wake.OPT_IN)
        binding.config.reload()
        self.assertEqual(worker.resume(self.home, SID, MESSAGE)['status'], 'scheduled')
        self.assertEqual((self.home / 'seen-stdin').read_bytes(), MESSAGE.encode('ascii'))

    def test_default_profile_is_explicit(self):
        self.make_db(self.root, SID)
        self.assertEqual(self.resume(home=self.root)['status'], 'scheduled')
        self.assertEqual((self.root / 'seen-args').read_text(), f'default\n{SID}\n')

    def test_canonical_local_ids_resume_exactly_for_tui_and_local_sources(self):
        for source, session_id in (('tui', LOCAL_ID), ('local', 'local-' + 'cd' * 32)):
            with self.subTest(source=source):
                self.make_db(self.home, session_id, source, chat_id=session_id)
                self.assertEqual(self.resume(session_id)['status'], 'scheduled')
                self.assertEqual((self.home / 'seen-args').read_text(), f'tester\n{session_id}\n')

    def test_refuses_canonical_owner_remapping_and_history_redirect(self):
        child = 'local-' + 'cd' * 32
        self.make_db(self.home, LOCAL_ID, 'tui', chat_id=LOCAL_ID)
        self.make_db(self.home, child, 'local', chat_id=LOCAL_ID, parent=LOCAL_ID)
        with patch.object(wake.subprocess, 'run') as run:
            self.assertEqual(self.resume(child)['status'], 'not_local')
            self.assertEqual(self.resume(LOCAL_ID)['status'], 'not_local')
            run.assert_not_called()

    def test_no_shell_and_inherited_routing_or_secrets_are_removed(self):
        self.env.update(HERMES_TUI_GATEWAY_URL='ws://remote.invalid', HERMES_YOLO='1',
                        PYTHONPATH='/untrusted', OPENAI_API_KEY='not-a-real-key')
        with patch.object(wake.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertEqual(self.resume()['status'], 'scheduled')
        argv, = run.call_args.args
        kwargs = run.call_args.kwargs
        self.assertEqual(argv, [str(self.launcher), '--profile', 'tester', 'chat', '--resume', SID,
                                '--oneshot', '--query-file', '-'])
        self.assertEqual(kwargs['input'], MESSAGE.encode('ascii'))
        self.assertFalse(kwargs['shell'])
        self.assertEqual(kwargs['env'], {'HERMES_HOME': str(self.home), 'PATH': str(self.bin)})
        self.assertEqual(kwargs['cwd'], self.home)
        self.assertEqual(kwargs['stdout'], subprocess.DEVNULL)
        self.assertEqual(kwargs['stderr'], subprocess.DEVNULL)
        self.assertEqual(kwargs['timeout'], wake.CLI_TIMEOUT_SECONDS)

    def test_unsafe_identifier_and_arbitrary_prompt_refused_before_lookup(self):
        with patch.object(wake, '_profile') as profile:
            for session in ('latest', 'unknown', '--profile=other', '../x', SID[:-1], SID + '\n',
                            LOCAL_ID[:22], LOCAL_ID[:-1], LOCAL_ID + 'a', None):
                with self.subTest(session=session):
                    self.assertEqual(self.resume(session)['reason'], 'invalid_session_id')
            for text in (MESSAGE + '\n--yolo', '$(touch sentinel)', '/new', 'plain text'):
                self.assertEqual(self.resume(message=text)['reason'], 'invalid_wake_token')
            profile.assert_not_called()

    def test_profile_requires_exact_local_row_not_title_or_remote_source(self):
        with closing(sqlite3.connect(self.home / 'state.db')) as conn, conn:
            conn.execute('DELETE FROM sessions')
        self.make_db(self.home, OTHER)  # Title is SID, but this row belongs to OTHER.
        self.make_db(self.root, SID)  # Exact SID exists only in a different profile.
        with patch.object(wake.subprocess, 'run') as run:
            self.assertEqual(self.resume()['reason'], 'session_not_local')
            for source, reason in [('telegram', None), ('cli', 'compression'), ('tool', None)]:
                with self.subTest(source=source, end_reason=reason):
                    with closing(sqlite3.connect(self.home / 'state.db')) as conn, conn:
                        conn.execute('DELETE FROM sessions WHERE id = ?', (SID,))
                    self.make_db(self.home, SID, source, reason)
                    self.assertEqual(self.resume()['reason'], 'session_not_local')
            run.assert_not_called()

    def test_refuses_profile_alias_overlay_and_tombstone(self):
        alias = self.home.with_name('alias')
        alias.symlink_to(self.home, target_is_directory=True)
        self.assertEqual(self.resume(home=alias)['reason'], 'invalid_profile')
        lock = self.home / 'gateway.lock'
        lock.symlink_to(self.root / 'gateway.lock')
        self.assertEqual(self.resume()['reason'], 'invalid_profile')
        lock.unlink()
        marker = self.home.parent / '.deleted' / self.home.name
        marker.parent.mkdir()
        marker.touch()
        self.assertEqual(self.resume()['reason'], 'invalid_profile')

    def test_does_not_follow_database_or_lock_symlinks(self):
        self.make_db(self.root, SID)
        db = self.home / 'state.db'
        db.unlink()
        db.symlink_to(self.root / 'state.db')
        self.assertEqual(self.resume()['reason'], 'session_not_local')
        db.unlink()
        self.make_db(self.home, SID)
        lock = self.home / wake._STATE_DIR / SID
        lock.unlink()
        lock.symlink_to(db)
        with patch.object(wake.subprocess, 'run') as run:
            self.assertEqual(self.resume()['status'], 'refused')
            run.assert_not_called()

    def test_missing_database_is_not_created(self):
        db = self.home / 'state.db'
        db.unlink()
        self.assertEqual(self.resume()['status'], 'refused')
        self.assertFalse(db.exists())

    def test_untrusted_launcher_refused(self):
        self.launcher.chmod(0o777)
        self.assertEqual(self.resume()['reason'], 'cli_unavailable')
        self.launcher.chmod(0o700)
        self.env['PATH'] = f'.{os.pathsep}relative{os.pathsep}'
        self.assertEqual(self.resume()['reason'], 'cli_unavailable')

    def test_lock_contention_and_persisted_cooldown_with_independent_calls(self):
        entered, release = Event(), Event()
        outcomes = []

        def block(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError('test never released the fake child')
            return subprocess.CompletedProcess(args[0], 0)

        with patch.object(wake.subprocess, 'run', side_effect=block) as run:
            worker = Thread(target=lambda: outcomes.append(self.resume()))
            worker.start()
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.resume()['reason'], 'busy')
            finally:
                release.set()
                worker.join(5)
            self.assertFalse(worker.is_alive())
            self.assertEqual(outcomes, [{'status': 'scheduled', 'reason': 'cli_zero_exit'}])
            self.assertEqual(self.resume()['reason'], 'cooldown')
            self.assertEqual(run.call_count, 1)
        # Expiry is read from the lock file, not in-process state.
        lock = self.home / wake._STATE_DIR / SID
        lock.write_bytes(wake._TIMESTAMP.pack(1))
        self.assertEqual(self.resume()['status'], 'scheduled')

    def test_timeout_is_ambiguous_redacted_and_still_rate_limited(self):
        with patch.object(wake.subprocess, 'run', side_effect=subprocess.TimeoutExpired(
                ['not-for-diagnostics'], 60, stderr=b'not-for-diagnostics')) as run:
            self.assertEqual(self.resume(), {'status': 'uncertain', 'reason': 'cli_timeout'})
            self.assertEqual(self.resume()['reason'], 'cooldown')
            run.assert_called_once()

    def test_real_fake_cli_is_bounded(self):
        self.launcher.write_text('#!/bin/sh\nexec /bin/sleep 10\n', encoding='utf-8')
        with patch.object(wake, 'CLI_TIMEOUT_SECONDS', 0.2):
            self.assertEqual(self.resume(), {'status': 'uncertain', 'reason': 'cli_timeout'})
        self.assertEqual(self.resume()['reason'], 'cooldown')

    def test_nonzero_exit_does_not_claim_no_delivery(self):
        with patch.object(wake.subprocess, 'run', return_value=subprocess.CompletedProcess([], 7)):
            self.assertEqual(self.resume(), {'status': 'uncertain', 'reason': 'cli_nonzero_exit'})
