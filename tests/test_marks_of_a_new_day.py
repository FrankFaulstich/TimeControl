"""
The tasks due today, in a session that is still open the next day (issue #722).

They used to be marked for today once per session. After midnight the sweep of
Today's Tasks took the marks off yesterday's, and nothing marked the new day's:
the list stayed empty until the app was started again.
"""

import datetime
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

from tt import sync_engine
from tt.filelock import LockTimeout
from tt.TimeTracker import TimeTracker

REAL_DATE = datetime.date
FIRST_DAY = REAL_DATE(2026, 3, 30)


def _day(offset):
    return FIRST_DAY + datetime.timedelta(days=offset)


class _EveryDate(type):
    """What Streamlit asks of a value given to a date field stays true of a real date."""

    def __instancecheck__(cls, value):
        return isinstance(value, REAL_DATE)


class Clock(REAL_DATE, metaclass=_EveryDate):
    """
    datetime.date, with a today() that is set by hand - and the real one again
    after a test, for the modules first imported during it, which keep this.
    """

    now = None

    @classmethod
    def today(cls):
        return cls.now or REAL_DATE.today()


class NoOutbox:
    def append(self, op, **fields):
        pass


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class _OpenSession(unittest.TestCase):

    SYNC = None

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix='tc-new-day-')
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.scratch)
        config = {'language': 'en', 'data_file': 'data.json', 'mcp_server_enabled': False,
                  'update': {'github_repo': ''}}
        if self.SYNC:
            config['sync'] = self.SYNC
        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump(config, handle)
        # The interface imports the name at every run, the tracker has it.
        for patcher in (
                mock.patch.dict(os.environ,
                                {'TC_CONFIG_DIR': os.path.join(self.scratch, 'config')}),
                mock.patch.object(datetime, 'date', Clock),
                mock.patch.object(sys.modules['tt.TimeTracker'], 'date', Clock),
                mock.patch.object(Clock, 'now', FIRST_DAY)):
            patcher.start()
            self.addCleanup(patcher.stop)

        tracker = self.tracker()
        tracker.add_main_project('Work')
        for name, start, due in (('Monday', None, 0), ('Tuesday', None, 1),
                                 ('Friday', None, 4), ('Several days', 1, 3),
                                 ('Sometime', None, None)):
            tracker.add_task('Work', name,
                             start_date=None if start is None else _day(start).isoformat(),
                             due_date=None if due is None else _day(due).isoformat())
        self.app = AppTest.from_file(VIEW, default_timeout=30)
        self.app.session_state['menu'] = 'today_view'

    @staticmethod
    def tracker():
        """Another one on the same file, as the MCP server has."""
        return TimeTracker('data.json', op_outbox=NoOutbox())

    def run_on(self, offset):
        Clock.now = _day(offset)
        self.app.run()
        self.assertFalse(self.app.exception, [e.value for e in self.app.exception])

    def marked(self):
        return {t['task_name'] for t in self.tracker().list_tasks(status_filter='open')
                if t['today']}

    def shown(self):
        """The tasks with a row in Today's Tasks."""
        names = {t['task_name'] for t in self.tracker().list_tasks(status_filter='all')}
        text = ' '.join(e.value for e in [*self.app.markdown, *self.app.text]) \
            + ' '.join(b.label for b in self.app.button)
        return {name for name in names if name in text}


class TestTheNextDay(_OpenSession):

    def test_marks_what_is_due_then(self):
        self.run_on(0)
        self.assertEqual(self.marked(), {'Monday'})
        self.run_on(1)
        self.assertEqual(self.marked(), {'Tuesday', 'Several days'})
        self.assertEqual(self.shown(), self.marked())

    def test_and_so_does_every_one_after_it(self):
        for offset, due in ((0, {'Monday'}), (1, {'Tuesday', 'Several days'}),
                            (2, {'Several days'}), (4, {'Friday'}), (5, set())):
            with self.subTest(day=offset):
                self.run_on(offset)
                self.assertEqual(self.marked(), due)

    def test_whatever_is_on_the_screen(self):
        self.run_on(0)
        self.app.session_state['menu'] = 'list_main_projects'
        self.run_on(1)
        self.assertLessEqual({'Tuesday', 'Several days'}, self.marked())

    def test_marks_it_once(self):
        """A mark taken off by hand stays off for the rest of the day."""
        self.run_on(0)
        self.run_on(1)
        self.tracker().update_task('Work', 'Tuesday', today=False)
        for _ in range(3):
            self.run_on(1)
        self.assertEqual(self.marked(), {'Several days'})

    def test_marks_it_again_the_day_after(self):
        """One in the middle of its time belongs in the list of every day."""
        self.run_on(1)
        self.tracker().update_task('Work', 'Several days', today=False)
        self.run_on(1)
        self.assertEqual(self.marked(), {'Tuesday'})
        self.run_on(2)
        self.assertEqual(self.marked(), {'Several days'})


class TestWhenItCannotBeDone(_OpenSession):
    """
    The run goes on without the marks, and the next one tries again.

    On a view that does not sweep the overdue marks away, so that the marking
    is the only thing in the run that writes.
    """

    def setUp(self):
        super().setUp()
        self.app.session_state['menu'] = 'list_main_projects'
        self.run_on(0)

    def assert_made_up_for(self):
        self.assertEqual(self.marked(), {'Monday'})
        self.run_on(1)
        self.assertEqual(self.marked(), {'Monday', 'Tuesday', 'Several days'})

    def test_a_busy_file(self):
        with mock.patch.object(TimeTracker, 'set_today_flag_for_due_tasks',
                               side_effect=LockTimeout('busy')):
            self.run_on(1)
        self.assert_made_up_for()

    def test_a_file_that_cannot_be_written(self):
        with mock.patch.object(TimeTracker, '_save_data',
                               side_effect=PermissionError('read-only')) as saving:
            self.run_on(1)
        self.assertTrue(saving.called)
        self.assert_made_up_for()

    def test_a_file_that_cannot_be_read(self):
        """Half copied by a backup, say: the views go on with what they have."""
        with open('data.json', encoding='utf-8') as handle:
            whole = handle.read()
        with open('data.json', 'w', encoding='utf-8') as handle:
            handle.write(whole[:len(whole) // 2])
        self.run_on(1)
        with open('data.json', 'w', encoding='utf-8') as handle:
            handle.write(whole)
        self.assert_made_up_for()

    def test_midnight_in_the_middle_of_it(self):
        """What was marked was yesterday's, whatever the clock says afterwards."""
        real = TimeTracker.set_today_flag_for_due_tasks

        def until_midnight(tracker):
            done = real(tracker)
            Clock.now = _day(1)
            return done
        self.app = AppTest.from_file(VIEW, default_timeout=30)
        self.app.session_state['menu'] = 'list_main_projects'
        with mock.patch.object(TimeTracker, 'set_today_flag_for_due_tasks', until_midnight):
            self.run_on(0)
        self.run_on(1)
        self.assertEqual(self.marked(), {'Monday', 'Tuesday', 'Several days'})


class TestWhatArrivedOvernight(_OpenSession):
    """Changes from another device wait for the first run of the morning."""

    SYNC = {'enabled': True, 'base_url': 'https://example.invalid/tc'}

    def setUp(self):
        super().setUp()
        self.engine = {}
        for name in ('ensure_started', 'nudge', 'align_cursor', 'offer_document',
                     'offer_snapshot'):
            patcher = mock.patch.object(sync_engine, name, mock.MagicMock(return_value=None))
            self.engine[name] = patcher.start()
            self.addCleanup(patcher.stop)
        sync_engine.write_state({'seeded': True, 'base_seq': 1})
        self.run_on(0)
        with open('data.json', encoding='utf-8') as handle:
            self.project = json.load(handle)['projects'][0]

    def arrives(self, op, **fields):
        sync_engine._append_inbox({'base_seq': 2, 'ops': [dict(fields, op=op, s=2)]})

    def uid(self, name):
        return next(t['uid'] for t in self.project['tasks'] if t['task_name'] == name)

    def test_a_task_due_today(self):
        self.arrives('task.create', uid='e' * 16, project=self.project['uid'],
                     f={'task_name': 'New', 'due_date': _day(1).isoformat()})
        self.run_on(1)
        self.assertEqual(self.marked(), {'Tuesday', 'Several days', 'New'})

    def test_a_task_that_has_been_put_off(self):
        self.arrives('task.set', uid=self.uid('Tuesday'), f={'due_date': _day(9).isoformat()})
        self.run_on(1)
        self.assertEqual(self.marked(), {'Several days'})

    def test_that_could_not_be_saved_at_once(self):
        """The marks wait for it, rather than go by the dates from before."""
        self.arrives('task.set', uid=self.uid('Tuesday'), f={'due_date': _day(9).isoformat()})
        real = TimeTracker._save_data
        failures = [PermissionError('in use')]

        def saving(tracker):
            if failures:
                raise failures.pop()
            real(tracker)
        with mock.patch.object(TimeTracker, '_save_data', saving):
            self.run_on(1)
        self.assertEqual(failures, [])
        self.assertEqual(self.marked(), set())
        self.run_on(1)
        self.assertEqual(self.marked(), {'Several days'})

    def test_that_a_busy_file_kept_out(self):
        """Not even if it is free again by the time the marks are made."""
        self.arrives('task.set', uid=self.uid('Tuesday'), f={'due_date': _day(9).isoformat()})
        real = TimeTracker.exclusive
        failures = [LockTimeout('busy')]

        def exclusive(tracker, *args, **kwargs):
            if failures:
                raise failures.pop()
            return real(tracker, *args, **kwargs)
        with mock.patch.object(TimeTracker, 'exclusive', exclusive):
            self.run_on(1)
        self.assertEqual(failures, [])
        self.assertEqual(self.marked(), set())
        self.run_on(1)
        self.assertEqual(self.marked(), {'Several days'})

    def test_no_snapshot_is_staged_that_the_marks_would_outdate(self):
        """Out of date, it is thrown away, and the next one is hours off."""
        staging = self.engine['offer_snapshot']
        for offset in (1, 2):
            with self.subTest(day=offset):
                staging.reset_mock()
                self.run_on(offset)
                staging.assert_not_called()
                self.run_on(offset)
                staging.assert_called_once()


if __name__ == '__main__':
    unittest.main()
