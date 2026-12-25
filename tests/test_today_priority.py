"""
The priority field of a Today row puts back nothing (issue #651).

A keyed st.number_input ignores value= once it exists. The field used to be
drawn with value= the stored priority and compared with it on every run, so a
priority changed elsewhere - by the MCP, REST or SOAP server, or another
machine through sync - left the field with the old one, and the next run
saved that back and sent it on as a change. The rescue for values typed into
a group as it closed (issue #644) did the same for every row of that group.

Now the field is seeded with follow_stored_value() and stores by its on_change
callback - only what the user changed, only the priority, the task by its id.

The clicks are sent as the browser sends them: the widget's new value under
its element id, with the next run - see _send(). What another process does
is done with a tracker of its own, as the servers do. Writes are counted at
TimeTracker._emit, which every change to a task goes through; an outbox hung
on the session's tracker would be replaced on the next run (SL_Menu.py sets
op_outbox on every run).
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import date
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

from tt.TimeTracker import TimeTracker
from tt.filelock import LockTimeout

# What a busy data file is reported as (issue #654): in words, not the lock file's path.
BUSY = ("The data file is busy: it is being saved elsewhere at the moment, "
        "for example by the MCP server. What you just did was not saved. "
        "Please try again in a moment.")


class NoOutbox:
    """The sync queue, switched off whatever config.json says."""

    def append(self, op, **fields):
        pass


def _elsewhere():
    """Another process: the MCP server, say. Its own tracker, its own save."""
    return TimeTracker('data.json', op_outbox=NoOutbox())


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class _Today(unittest.TestCase):

    TASKS = (('Work', ('Typing', 'Reading')), ('Home', ('Cooking',)))
    CONFIG = {}

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix='tc-today-priority-')
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.scratch)
        environment = mock.patch.dict(
            os.environ, {'TC_CONFIG_DIR': os.path.join(self.scratch, 'config')})
        environment.start()
        self.addCleanup(environment.stop)
        os.makedirs(os.path.join(self.scratch, 'config'))
        config = {'language': 'en', 'data_file': 'data.json',
                  'mcp_server_enabled': False, 'update': {'github_repo': ''},
                  'collapse_groups': {'enabled': False}}
        config.update(self.CONFIG)
        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump(config, handle)
        tracker = _elsewhere()
        for project, tasks in self.TASKS:
            tracker.add_main_project(project)
            for task in tasks:
                tracker.add_task(project, task, due_date=date.today().isoformat(), today=True)
        self.app = AppTest.from_file(VIEW, default_timeout=30)
        self.app.session_state['menu'] = 'today_view'
        self._run()

    # --- driving the page ------------------------------------------------

    def _run(self):
        self.app.run()
        self._no_exception()

    def _no_exception(self):
        self.assertFalse(self.app.exception, [e.value for e in self.app.exception])

    def _field(self, project, task):
        key = 'today_priority_%d_%s_%s_' % (len(project), project, task)
        found = [n for n in self.app.number_input if n.key and n.key.startswith(key)]
        self.assertEqual(len(found), 1, key)
        return found[0]

    def _group(self, project):
        found = [e for e in self.app.expander if e.label.startswith(project + ' (')]
        self.assertEqual(len(found), 1, [e.label for e in self.app.expander])
        return found[0]

    def _send(self, *changes):
        """
        One run, with what the browser sends for it: everything on the page
        as it is, and each (element id, field, value) in `changes`.
        """
        states = self.app._tree.get_widget_states()
        for element_id, field, value in changes:
            state = states.widgets.add()
            state.id = element_id
            setattr(state, field, value)
        self.app._run(states)
        self._no_exception()

    def _closing(self, project):
        return (self._group(project).proto.id, 'bool_value', False)

    def _opening(self, project):
        return (self._group(project).proto.id, 'bool_value', True)

    def _typed(self, project, task, value):
        return (self._field(project, task).id, 'double_value', value)

    def _pressed(self, key_prefix):
        found = [b for b in self.app.button if b.key and b.key.startswith(key_prefix)]
        self.assertTrue(found, key_prefix)
        return (found[0].id, 'trigger_value', True)

    # --- what was written ------------------------------------------------

    def _writes(self):
        """Every change the session's tracker records, as (op, fields)."""
        recorded = []
        real = TimeTracker._emit

        def emit(tracker, op, **fields):
            recorded.append((op, fields.get('f', fields)))
            return real(tracker, op, **fields)
        patcher = mock.patch.object(TimeTracker, '_emit', emit)
        patcher.start()
        self.addCleanup(patcher.stop)
        return recorded

    @staticmethod
    def _task(project, task):
        found = [t for t in _elsewhere().list_tasks(main_project_name=project, status_filter='all')
                 if t['task_name'] == task]
        return found[0]

    def _priority(self, project, task):
        return self._task(project, task).get('priority', 0)


class TestAChangeFromElsewhere(_Today):

    def test_is_shown_and_not_written_back(self):
        _elsewhere().update_task('Work', 'Typing', priority=5)
        writes = self._writes()
        self._run()
        self._run()
        self.assertEqual(self._field('Work', 'Typing').value, 5)
        self.assertEqual(self._priority('Work', 'Typing'), 5)
        self.assertEqual(writes, [])

    def test_two_rows_of_one_group_neither_is_written_back(self):
        """Streamlit 1.55 used to put back the first of them, 1.67 both."""
        tracker = _elsewhere()
        tracker.update_task('Work', 'Typing', priority=5)
        tracker.update_task('Work', 'Reading', priority=7)
        writes = self._writes()
        for _ in range(3):
            self._run()
        self.assertEqual((self._priority('Work', 'Typing'), self._priority('Work', 'Reading')), (5, 7))
        self.assertEqual((self._field('Work', 'Typing').value, self._field('Work', 'Reading').value), (5, 7))
        self.assertEqual(writes, [])

    def test_nor_by_the_click_that_closes_its_group(self):
        """What the rescue for closed groups used to put back, for every row of the group."""
        _elsewhere().update_task('Work', 'Typing', priority=5)
        writes = self._writes()
        self._send(self._closing('Work'))
        self.assertEqual(self._priority('Work', 'Typing'), 5)
        self._send(self._opening('Work'))
        self.assertEqual(self._field('Work', 'Typing').value, 5)
        self.assertEqual(writes, [])

    def test_a_click_on_its_row_writes_no_priority_back(self):
        """The click takes effect, and the field beside it leaves the new priority alone."""
        _elsewhere().update_task('Work', 'Typing', priority=5)
        writes = self._writes()
        self._send(self._pressed('start_today_task_Work_Typing_'))
        self.assertEqual(self.app.session_state.tracker.get_current_work()['task_name'], 'Typing')
        self.assertEqual(self._priority('Work', 'Typing'), 5)
        self.assertEqual([f for op, f in writes if op == 'task.set' and 'priority' in f], [])

    def test_nor_one_on_a_row_further_down(self):
        _elsewhere().update_task('Work', 'Typing', priority=5)
        writes = self._writes()
        self._send(self._pressed('done_today_task_Home_Cooking_'))
        self.assertEqual(self._task('Home', 'Cooking')['status'], 'done')
        self.assertEqual(self._priority('Work', 'Typing'), 5)
        self.assertEqual([f for op, f in writes if op == 'task.set'], [{'status': 'done'}])

    def test_a_step_starts_from_the_new_value(self):
        _elsewhere().update_task('Work', 'Typing', priority=5)
        self._run()
        self._field('Work', 'Typing').increment().run()
        self._no_exception()
        self.assertEqual(self._priority('Work', 'Typing'), 6)

    def test_a_value_outside_the_range_is_shown_within_it_and_left_alone(self):
        """From a writer that does not check: shown as the edit form shows it."""
        with open('data.json', encoding='utf-8') as handle:
            document = json.load(handle)
        for project in document['projects']:
            for task in project['tasks']:
                if task['task_name'] == 'Typing':
                    task['priority'] = 12
                if task['task_name'] == 'Reading':
                    task['priority'] = None
        with open('data.json', 'w', encoding='utf-8') as handle:
            json.dump(document, handle, indent=2)
        writes = self._writes()
        self._run()
        self._run()
        self.assertEqual(self._field('Work', 'Typing').value, 9)
        self.assertEqual(self._field('Work', 'Reading').value, 0)
        self.assertEqual(writes, [])


class TestWhatTheUserSets(_Today):

    def test_is_stored(self):
        self._field('Work', 'Typing').set_value(4).run()
        self._no_exception()
        self.assertEqual(self._priority('Work', 'Typing'), 4)
        self.assertEqual(self._field('Work', 'Typing').value, 4)

    def test_only_the_priority_and_by_the_task_s_id(self):
        """
        What the row was drawn with may be out of date: recurrence changed
        elsewhere stays as it was set there.
        """
        _elsewhere().update_task('Work', 'Typing', recurring=True, frequency='weekly')
        writes = self._writes()
        self._send(self._typed('Work', 'Typing', 3))
        task = self._task('Work', 'Typing')
        self.assertEqual((task['priority'], task['recurring'], task['frequency']), (3, True, 'weekly'))
        self.assertEqual([f for op, f in writes if op == 'task.set'], [{'priority': 3}])

    def test_typed_as_its_group_closes(self):
        """The field is not built in that run; its callback runs all the same."""
        self._send(self._typed('Work', 'Typing', 7), self._closing('Work'))
        self.assertEqual(self._priority('Work', 'Typing'), 7)
        self._send(self._opening('Work'))
        self.assertEqual(self._field('Work', 'Typing').value, 7)

    def test_and_typed_into_a_row_that_has_moved_since(self):
        """Its place - and so its key - changed in that run; the callback still knows its task."""
        # Both in one run, through AppTest's own setters: how a selectbox
        # sends its choice differs between Streamlit versions.
        self._field('Work', 'Typing').set_value(7)
        self.app.selectbox(key='today_task_order').set_value('alphabetical')
        self._run()
        fields = [n.key for n in self.app.number_input if n.key and '_Work_' in n.key]
        self.assertEqual([k.rsplit('_', 2)[1] for k in fields], ['Reading', 'Typing'])
        self.assertEqual(self._priority('Work', 'Typing'), 7)
        self.assertEqual(self._priority('Work', 'Reading'), 0)

    def test_wins_over_a_change_from_elsewhere_in_the_same_moment(self):
        """The same side wins in an open group and in one that closes."""
        for closing in (False, True):
            with self.subTest(closing=closing):
                if closing:
                    self._send(self._opening('Work'))
                typed = self._typed('Work', 'Typing', 2 if closing else 1)
                _elsewhere().update_task('Work', 'Typing', priority=8)
                self._send(typed, *((self._closing('Work'),) if closing else ()))
                self.assertEqual(self._priority('Work', 'Typing'), 2 if closing else 1)

    def test_that_cannot_be_saved_is_reported_and_not_shown_as_saved(self):
        tracker = self.app.session_state.tracker
        with mock.patch.object(type(tracker), 'update_task', side_effect=LockTimeout('the file is busy')):
            self._send(self._typed('Work', 'Typing', 6))
        self.assertIn(BUSY,
                      [e.value for e in self.app.error])
        self._run()
        self.assertEqual(self._priority('Work', 'Typing'), 0)
        self.assertEqual(self._field('Work', 'Typing').value, 0)

    def test_for_a_task_renamed_since_it_is_stored(self):
        """Found by its id, which a rename keeps."""
        _elsewhere().update_task('Work', 'Typing', new_task_name='Typing fast')
        self._send(self._typed('Work', 'Typing', 6))
        self.assertEqual(self._priority('Work', 'Typing fast'), 6)

    def test_for_a_task_moved_to_another_project_since_nothing_is_stored(self):
        """Not found where the row had it; the field shows what is stored again."""
        _elsewhere().move_task('Work', 'Typing', 'Home')
        writes = self._writes()
        self._send(self._typed('Work', 'Typing', 6))
        self.assertEqual(self._priority('Home', 'Typing'), 0)
        self.assertEqual(writes, [])
        self.assertEqual(self._field('Home', 'Typing').value, 0)

    def test_two_tasks_of_one_name_that_swap_places_each_show_their_own(self):
        """
        Sorted by priority, raising the second puts it first: the field key
        of the first place is then the other task's, and must not keep the
        value typed into it.
        """
        tracker = _elsewhere()
        tracker.add_task('Home', 'Cooking', due_date=date.today().isoformat(), today=True)
        self.app.selectbox(key='today_task_order').set_value('priority')
        self._run()
        fields = [n for n in self.app.number_input if n.key and '_Home_Cooking_' in n.key]
        self.assertEqual([f.value for f in fields], [0, 0])
        fields[1].set_value(3).run()
        self._no_exception()
        self._run()
        fields = [n for n in self.app.number_input if n.key and '_Home_Cooking_' in n.key]
        self.assertEqual([f.value for f in fields], [3, 0])
        stored = [t.get('priority', 0) for t in _elsewhere().list_tasks(main_project_name='Home')]
        self.assertEqual(sorted(stored), [0, 3])


class TestWithTheGroupsCollapsedByDefault(_Today):
    """
    With collapse_groups on, unticking "Show only open tasks" can make the
    list long enough to close a group by default - in the same run, which
    the rescue then went through and wrote back from.
    """

    TASKS = (('Work', ('Typing', 'Reading', 'Writing')), ('Home', ('Cooking',)))
    CONFIG = {'collapse_groups': {'enabled': True, 'above': 3}}

    def setUp(self):
        super().setUp()
        _elsewhere().update_task('Home', 'Cooking', status='done')
        self.app.checkbox(key='today_show_only_open').check().run()
        self._no_exception()
        # Three open tasks: not over the limit, so the groups start open.
        self.app.session_state['menu'] = 'list_main_projects'
        self._run()
        self.app.session_state['menu'] = 'today_view'
        self._run()
        self.assertTrue(self._group('Work').proto.expanded)

    def test_unticking_writes_nothing_back(self):
        _elsewhere().update_task('Work', 'Typing', priority=5)
        writes = self._writes()
        self.app.checkbox(key='today_show_only_open').uncheck().run()
        self._no_exception()
        # The case this is about: the group closed by default in that run.
        self.assertFalse(self._group('Work').proto.expanded)
        self._run()
        self.assertEqual(self._priority('Work', 'Typing'), 5)
        self.assertEqual(writes, [])


if __name__ == '__main__':
    unittest.main()
