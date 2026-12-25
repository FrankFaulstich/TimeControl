"""
"Delete All Closed Tasks" deletes the tasks it listed, and only those (issue #652).

The screen used to call delete_task(project, name) once per closed task. Without
an id, that deletes every task of the name in the project, so an open task that
shared a closed one's name went with it. And every call saved the whole
document: at a few thousand closed tasks the screen stood still for over an
hour.

Now the button hands the tasks the screen listed - project and id of each - to
TimeTracker.delete_tasks(), which deletes exactly those, still closed, in one
pass with one save. The
hidden project, which the screen does not list, is left alone, and so is a task
closed elsewhere after the screen was drawn.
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

from tt.TimeTracker import TimeTracker
from tt.filelock import LockTimeout


class NoOutbox:
    """The sync queue, switched off whatever config.json says."""

    def append(self, op, **fields):
        pass


def _elsewhere():
    """Another process: the MCP server, say. Its own tracker, its own save."""
    return TimeTracker('data.json', op_outbox=NoOutbox())


def _id(tracker, project, task, status):
    """The id of the one task of that name and status in the project."""
    found = [t['id'] for t in tracker.list_tasks(main_project_name=project, status_filter='all')
             if t['task_name'] == task and t['status'] == status]
    assert len(found) == 1, found
    return found[0]


def _named(tracker, project, task, status):
    """(project, id) of the one task of that name and status, as delete_tasks() takes it."""
    return (project, _id(tracker, project, task, status))


def _left(tracker):
    """What is left, as (project, task, status), the hidden project included."""
    tracker.reload_data()
    return sorted((p['main_project_name'], t['task_name'], t.get('status'))
                  for p in tracker.data['projects'] for t in p.get('tasks', []))


class _Scratch(unittest.TestCase):
    """
    A data file in a folder of its own:

    - Work: "Report" twice, one closed and one open; "Typing", open.
    - Home: "Old", closed.
    - hide: "Mail", closed - the hidden project the screen does not list.
    """

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix='tc-delete-closed-')
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.scratch)
        environment = mock.patch.dict(
            os.environ, {'TC_CONFIG_DIR': os.path.join(self.scratch, 'config')})
        environment.start()
        self.addCleanup(environment.stop)
        os.makedirs(os.path.join(self.scratch, 'config'))
        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump({'language': 'en', 'data_file': 'data.json',
                       'mcp_server_enabled': False, 'update': {'github_repo': ''}}, handle)
        tracker = _elsewhere()
        tracker.add_main_project('Work')
        tracker.add_task('Work', 'Report')
        tracker.close_task('Work', 'Report')
        tracker.add_task('Work', 'Report')
        tracker.add_task('Work', 'Typing')
        tracker.add_main_project('Home')
        tracker.add_task('Home', 'Old')
        tracker.close_task('Home', 'Old')
        tracker.add_main_project(TimeTracker.HIDDEN_PROJECT)
        tracker.add_task(TimeTracker.HIDDEN_PROJECT, 'Mail')
        tracker.close_task(TimeTracker.HIDDEN_PROJECT, 'Mail')
        self.assertEqual(_left(tracker), [
            ('Home', 'Old', 'closed'),
            ('Work', 'Report', 'closed'), ('Work', 'Report', 'open'), ('Work', 'Typing', 'open'),
            ('hide', 'Mail', 'closed')])

    def _saves(self):
        """Every _save_data() from now on, by any tracker in this process."""
        calls = []
        real = TimeTracker._save_data

        def save(tracker):
            calls.append(tracker)
            return real(tracker)
        patcher = mock.patch.object(TimeTracker, '_save_data', save)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def _deletions(self):
        """Every deletion handed to synchronisation from now on, as its uid."""
        uids = []
        real = TimeTracker._emit

        def emit(tracker, op, **fields):
            if op == 'task.delete':
                uids.append(fields['uid'])
            return real(tracker, op, **fields)
        patcher = mock.patch.object(TimeTracker, '_emit', emit)
        patcher.start()
        self.addCleanup(patcher.stop)
        return uids


class TestDeleteTasks(_Scratch):
    """TimeTracker.delete_tasks() on its own."""

    def test_an_open_task_of_the_same_name_survives(self):
        tracker = _elsewhere()
        count = tracker.delete_tasks([_named(tracker, 'Work', 'Report', 'closed')])
        self.assertEqual(count, 1)
        self.assertIn(('Work', 'Report', 'open'), _left(tracker))
        self.assertNotIn(('Work', 'Report', 'closed'), _left(tracker))

    def test_one_save_for_all_and_the_count_of_those_deleted(self):
        tracker = _elsewhere()
        ids = [_named(tracker, 'Work', 'Report', 'closed'), _named(tracker, 'Home', 'Old', 'closed')]
        saves = self._saves()
        self.assertEqual(tracker.delete_tasks(ids), 2)
        self.assertEqual(len(saves), 1)
        self.assertEqual(_left(tracker), [
            ('Work', 'Report', 'open'), ('Work', 'Typing', 'open'), ('hide', 'Mail', 'closed')])

    def test_each_deletion_is_told_to_synchronisation(self):
        tracker = _elsewhere()
        wanted = [(p['main_project_name'], t) for p in tracker.data['projects'] for t in p['tasks']
                  if t.get('status') == 'closed' and p['main_project_name'] != 'hide']
        deletions = self._deletions()
        tracker.delete_tasks([(project, t['id']) for project, t in wanted])
        wanted = [t for _project, t in wanted]
        self.assertEqual(sorted(deletions), sorted(t['uid'] for t in wanted))
        tombstones = {d['uid'] for d in tracker.data['_deleted'] if d['kind'] == 'task'}
        self.assertTrue({t['uid'] for t in wanted} <= tombstones)

    def test_only_the_ids_given(self):
        """The hidden project's closed task is not among them, so it stays."""
        tracker = _elsewhere()
        tracker.delete_tasks([_named(tracker, 'Home', 'Old', 'closed')])
        self.assertIn(('hide', 'Mail', 'closed'), _left(tracker))
        self.assertIn(('Work', 'Report', 'closed'), _left(tracker))

    def test_ids_as_text_find_the_same_tasks(self):
        tracker = _elsewhere()
        self.assertEqual(tracker.delete_tasks([('Home', str(_id(tracker, 'Home', 'Old', 'closed')))]), 1)

    def test_a_task_reopened_since_stays_when_only_closed_ones_are_asked_for(self):
        tracker = _elsewhere()
        old = _id(tracker, 'Home', 'Old', 'closed')
        _elsewhere().reopen_task('Home', 'Old', task_id=old)
        self.assertEqual(tracker.delete_tasks([('Home', old)], only_closed=True), 0)
        self.assertIn(('Home', 'Old', 'open'), _left(tracker))

    def test_nothing_to_delete_saves_nothing(self):
        tracker = _elsewhere()
        saves = self._saves()
        self.assertEqual(tracker.delete_tasks([]), 0)
        self.assertEqual(tracker.delete_tasks([('Work', 999999)]), 0)
        self.assertEqual(tracker.delete_tasks([('Work', None)]), 0)
        self.assertEqual(saves, [])

    def test_an_id_already_gone_is_not_counted(self):
        tracker = _elsewhere()
        old = _id(tracker, 'Home', 'Old', 'closed')
        _elsewhere().delete_task('Home', 'Old', task_id=old)
        report = _named(tracker, 'Work', 'Report', 'closed')
        self.assertEqual(tracker.delete_tasks([('Home', old), report]), 1)

    def test_a_twin_id_in_another_project_is_not_taken_along(self):
        """
        Nothing keeps ids unique across projects: an older file can hold one
        twice. The hidden project's closed task carries the id of the one
        confirmed in Home, and stays.
        """
        tracker = _elsewhere()
        old = _id(tracker, 'Home', 'Old', 'closed')
        for project in tracker.data['projects']:
            if project['main_project_name'] == 'hide':
                project['tasks'][0]['id'] = old
        tracker._save_data()
        tracker = _elsewhere()
        self.assertEqual(tracker.delete_tasks([('Home', old)]), 1)
        self.assertIn(('hide', 'Mail', 'closed'), _left(tracker))
        self.assertNotIn(('Home', 'Old', 'closed'), _left(tracker))

    def test_a_task_moved_since_stays(self):
        tracker = _elsewhere()
        old = _named(tracker, 'Home', 'Old', 'closed')
        _elsewhere().move_task('Home', 'Old', 'Work', task_id=old[1])
        self.assertEqual(tracker.delete_tasks([old]), 0)
        self.assertIn(('Work', 'Old', 'closed'), _left(tracker))


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestTheScreen(_Scratch):
    """The screen as the browser drives it."""

    def setUp(self):
        super().setUp()
        self.app = AppTest.from_file(VIEW, default_timeout=30)
        self.app.session_state['menu'] = 'delete_all_closed_tasks'
        self._run()

    def _run(self):
        self.app.run()
        self.assertFalse(self.app.exception, [e.value for e in self.app.exception])

    def _delete_all(self):
        found = [b for b in self.app.button if b.key == 'delete_all_closed_tasks_confirm']
        self.assertEqual(len(found), 1, [b.key for b in self.app.button])
        found[0].click()
        self._run()

    def test_it_lists_the_closed_tasks_but_not_the_hidden_project(self):
        self.assertIn('2 closed tasks', self.app.warning[0].value)
        listed = [m.value for m in self.app.markdown]
        self.assertIn('**Work** / Report', listed)
        self.assertIn('**Home** / Old', listed)
        self.assertFalse([m for m in listed if 'Mail' in m], listed)

    def test_it_deletes_what_it_listed_and_nothing_else(self):
        saves = self._saves()
        self._delete_all()
        self.assertEqual(_left(_elsewhere()), [
            ('Work', 'Report', 'open'), ('Work', 'Typing', 'open'), ('hide', 'Mail', 'closed')])
        self.assertEqual(len(saves), 1)
        self.assertEqual([s.value for s in self.app.success], ['Successfully deleted 2 tasks.'])
        self.assertEqual(self.app.session_state.menu, 'task_mgmt')

    def test_a_task_closed_after_the_screen_was_drawn_stays(self):
        _elsewhere().close_task('Work', 'Typing')
        self._delete_all()
        self.assertIn(('Work', 'Typing', 'closed'), _left(_elsewhere()))
        self.assertEqual([s.value for s in self.app.success], ['Successfully deleted 2 tasks.'])

    def test_a_task_reopened_after_the_screen_was_drawn_stays_and_is_not_counted(self):
        tracker = _elsewhere()
        tracker.reopen_task('Home', 'Old', task_id=_id(tracker, 'Home', 'Old', 'closed'))
        self._delete_all()
        self.assertIn(('Home', 'Old', 'open'), _left(_elsewhere()))
        self.assertEqual([s.value for s in self.app.success], ['Successfully deleted 1 tasks.'])

    def test_a_file_that_cannot_be_written_deletes_nothing_and_says_so(self):
        with mock.patch.object(TimeTracker, 'delete_tasks', side_effect=LockTimeout('busy')):
            self._delete_all()
        self.assertEqual(len(_left(_elsewhere())), 5)
        self.assertEqual(len(self.app.error), 1)
        self.assertIn('could not be saved', self.app.error[0].value)
        self.assertEqual(self.app.session_state.menu, 'delete_all_closed_tasks')

    def test_the_click_costs_one_run(self):
        runs = []
        real = TimeTracker.reload_data

        def reload_data(tracker, *args, **kwargs):
            runs.append(tracker)
            return real(tracker, *args, **kwargs)
        with mock.patch.object(TimeTracker, 'reload_data', reload_data):
            self._delete_all()
        self.assertEqual(len(runs), 1)


if __name__ == '__main__':
    unittest.main()
