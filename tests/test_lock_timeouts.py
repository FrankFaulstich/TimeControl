"""
A lock that times out is said for what it is (issue #654).

In the sync cycle: run_cycle() caught every LockTimeout of the whole cycle and
logged it as another process syncing. The cycle lock is not the only one it
takes - the inbox, the queue and the state have locks of their own, and the
inbox is held for seconds while the interface applies a large re-offer. The
cycle that ran into it stopped half way under a log line that said something
else had happened. Now the cycle lock is told apart from the ones inside.

In the interface: a change the data file could not take in time - the MCP
server saving a large file, say - ended on Streamlit's error page. Now it is
said in words, above whatever the view had drawn by then.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
VIEW = os.path.join(REPO, 'sl', 'SL_Menu.py')
sys.path.append(REPO)

from tests.streamlit_support import importing_streamlit, streamlit_installed

# None where streamlit is not installed, and only there (issue #669).
AppTest = None
if streamlit_installed():
    with importing_streamlit():
        from streamlit.testing.v1 import AppTest

from tests.test_sync_engine import FakeServer
from tt import filelock, sync_client, sync_engine, sync_log
from tt.filelock import LockTimeout, locked
from tt.sync_outbox import Outbox
from tt.TimeTracker import TimeTracker

BUSY = ("The data file is busy: it is being saved elsewhere at the moment, "
        "for example by the MCP server. What you just did was not saved. "
        "Please try again in a moment.")

P1 = 'p' * 16


class NoOutbox:
    """The sync queue, switched off whatever config.json says."""

    def append(self, op, **fields):
        pass


class TestTheLockSaysWhichFile(unittest.TestCase):

    def test_a_timeout_carries_the_lock_file(self):
        tmp = tempfile.mkdtemp(prefix='tc-lock-')
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        path = os.path.join(tmp, 'held.lock')
        with locked(path):
            with self.assertRaises(LockTimeout) as caught:
                with locked(path, timeout=0.05):
                    pass
        self.assertEqual(caught.exception.path, path)

    def test_one_raised_with_a_message_alone_still_works(self):
        self.assertIsNone(LockTimeout('busy').path)
        self.assertEqual(str(LockTimeout('busy')), 'busy')


class TestTheSyncCycle(unittest.TestCase):

    def setUp(self):
        sync_engine._wake.clear()
        self.tmp = tempfile.mkdtemp(prefix='tc-lock-cycle-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.server = FakeServer()
        for name, value in (('config_dir', lambda: self.tmp),
                            ('head', self.server.head_reply),
                            ('push', self.server.push),
                            ('pull', self.server.pull),
                            ('load_credentials', lambda: {'token': 't',
                                                          'base_url': 'https://x/index.php'}),
                            ('get_snapshot', self.server.get_snapshot),
                            ('put_snapshot', self.server.put_snapshot)):
            patcher = mock.patch.object(sync_client, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(sync_engine.stop)
        was = sync_log.is_enabled()
        sync_log.configure({'sync': {'enabled': True, 'log_enabled': True}})
        self.addCleanup(sync_log.configure, {'sync': {'log_enabled': was}})
        # The locks inside give up after a fifth of a second here, not five.
        real = sync_engine.locked
        quick = mock.patch.object(sync_engine, 'locked',
                                  lambda path, timeout=5.0: real(path, timeout=min(timeout, 0.2)))
        quick.start()
        self.addCleanup(quick.stop)
        self.outbox = Outbox()

    def logged(self, event):
        return [line for line in sync_log.tail(1000) if (' %s ' % event) in line + ' ']

    def test_a_held_inner_lock_has_a_log_entry_of_its_own(self):
        self.server.add_foreign('project.create', uid=P1, f={'name': 'Elsewhere'})
        with locked(sync_engine._inbox_lock_path()):
            outcome = sync_engine.run_cycle(self.outbox)
        self.assertEqual(outcome['error'], 'local_busy')
        self.assertEqual(outcome['lock'], os.path.basename(sync_engine._inbox_lock_path()))
        self.assertFalse(self.logged('cycle.skipped'))
        [entry] = self.logged('cycle.lock_timeout')
        self.assertIn('lock=' + os.path.basename(sync_engine._inbox_lock_path()), entry)

    def test_is_no_failure_to_back_off_from_and_the_next_cycle_completes_it(self):
        self.server.add_foreign('project.create', uid=P1, f={'name': 'Elsewhere'})
        with locked(sync_engine._inbox_lock_path()):
            sync_engine.run_cycle(self.outbox)
        state = sync_engine.read_state()
        self.assertFalse(state.get('last_error'))
        self.assertFalse(state.get('next_attempt'))

        self.assertTrue(sync_engine.run_cycle(self.outbox)['ok'])
        filed = [op for record in sync_engine.read_inbox() for op in record['ops']]
        self.assertEqual([op['uid'] for op in filed], [P1])

    def test_the_worker_repeats_it_after_a_short_pause_not_the_interval(self):
        waits = []

        class Stopping:
            """Ends the loop at the first pause, and notes how long it was."""
            stopped = False

            def is_set(self):
                return self.stopped

            def wait(self, seconds):
                waits.append(seconds)
                self.stopped = True

        sync_engine._wake.set()
        with mock.patch.object(sync_engine, 'run_cycle',
                               return_value={'ok': False, 'error': 'local_busy', 'lock': 'x'}):
            sync_engine._loop(Stopping())
        self.assertEqual(waits, [sync_engine.LOCAL_BUSY_RETRY_SECONDS])
        self.assertLess(sync_engine.LOCAL_BUSY_RETRY_SECONDS, sync_engine._interval_seconds())
        self.assertTrue(sync_engine._wake.is_set(), "the next round would wait for the interval")

    def test_the_cycle_lock_itself_is_still_another_process_syncing(self):
        with locked(sync_engine._cycle_lock_path()):
            outcome = sync_engine.run_cycle(self.outbox)
        self.assertEqual(outcome, {'ok': True, 'skipped': 'busy'})
        self.assertEqual(len(self.logged('cycle.skipped')), 1)
        self.assertFalse(self.logged('cycle.lock_timeout'))


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestTheInterface(unittest.TestCase):

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix='tc-lock-gui-')
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.scratch)
        environment = mock.patch.dict(
            os.environ, {'TC_CONFIG_DIR': os.path.join(self.scratch, 'config')})
        environment.start()
        self.addCleanup(environment.stop)
        os.makedirs(os.path.join(self.scratch, 'config'))
        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump({'language': 'en', 'data_file': 'data.json', 'mcp_server_enabled': False,
                       'update': {'github_repo': ''}}, handle)
        TimeTracker('data.json', op_outbox=NoOutbox()).add_main_project('Work')
        self.app = AppTest.from_file(VIEW, default_timeout=30)

    def _run(self):
        self.app.run()
        self.assertFalse(self.app.exception, [e.value for e in self.app.exception])

    def test_a_change_the_file_cannot_take_is_said_in_words(self):
        self.app.session_state['menu'] = 'add_main_project'
        self._run()
        self.app.text_input[0].input('Website')
        with mock.patch.object(TimeTracker, 'add_main_project',
                               side_effect=LockTimeout('could not lock data.json.lock within 5.0s')):
            self.app.button[0].click()
            self._run()
        self.assertEqual([e.value for e in self.app.error], [BUSY])
        self.assertEqual(self.app.session_state.menu, 'add_main_project')
        names = [p['main_project_name'] for p in
                 TimeTracker('data.json', op_outbox=NoOutbox()).list_main_projects()]
        self.assertEqual(names, ['Work'])

    def test_and_the_next_try_goes_through(self):
        self.app.session_state['menu'] = 'add_main_project'
        self._run()
        self.app.text_input[0].input('Website')
        with mock.patch.object(TimeTracker, 'add_main_project', side_effect=LockTimeout('busy')):
            self.app.button[0].click()
            self._run()
        self.app.button[0].click()
        self._run()
        names = [p['main_project_name'] for p in
                 TimeTracker('data.json', op_outbox=NoOutbox()).list_main_projects()]
        self.assertIn('Website', names)

    def test_a_busy_file_at_the_start_does_not_fail_it(self):
        """The 'today' flags are set once the file can take them."""
        with mock.patch.object(TimeTracker, 'set_today_flag_for_due_tasks',
                               side_effect=LockTimeout('busy')):
            self._run()
        self.assertNotIn('today_flags_set_on', self.app.session_state)
        with mock.patch.object(TimeTracker, 'set_today_flag_for_due_tasks') as flags:
            self._run()
            self._run()
        self.assertEqual(flags.call_count, 1)
        self.assertIn('today_flags_set_on', self.app.session_state)


if __name__ == '__main__':
    unittest.main()
