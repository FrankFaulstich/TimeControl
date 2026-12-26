"""
No two task rows of Today or Planning share a button key (issue #677).

The keys were the project's name, the task's name and the row's position,
joined with underscores. Project Kunde_A with task Angebot and project Kunde
with task A_Angebot came to the same one, and so did two tasks of one name on
two days of the Weekly overview, where the position is counted anew for every
day. Streamlit takes two buttons with one key in one run for an error: the
page ended at the second, in every run from then on.

Now the task's id is part of the key, and a key that is there already all the
same - in a file that holds an id twice - gets something added to it.

The buttons are looked up by their whole key here. By the project's name in
front, as other tests do it, 'start_today_task_Kunde_' would find the rows of
Kunde_A as well.
"""

import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from datetime import date, timedelta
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

TODAY_BUTTONS = ('start_today_task_', 'edit_today_task_', 'done_today_task_')
PLANNING_BUTTONS = ('start_task_planning_', 'edit_task_planning_',
                    'today_task_planning_', 'done_task_planning_')
WEEKLY_BUTTONS = tuple(prefix + 'weekly_' for prefix in PLANNING_BUTTONS)

# Two rows whose names add up to the same text, each the first of its group.
SAME_SUM = (('Kunde_A', 'Angebot'), ('Kunde', 'A_Angebot'))


class NoOutbox:
    """The sync queue, switched off whatever config.json says."""

    def append(self, op, **fields):
        pass


def _tracker():
    return TimeTracker('data.json', op_outbox=NoOutbox())


def _day(offset):
    return (date.today() + timedelta(days=offset)).isoformat()


class _App:
    """A scratch folder with config.json and data.json, and the app run in it."""

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix='tc-row-keys-')
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.scratch)
        environment = mock.patch.dict(
            os.environ, {'TC_CONFIG_DIR': os.path.join(self.scratch, 'config')})
        environment.start()
        self.addCleanup(environment.stop)
        os.makedirs(os.path.join(self.scratch, 'config'))
        self._configure()
        self.app = None

    def _configure(self, **settings):
        config = {'language': 'en', 'data_file': 'data.json', 'mcp_server_enabled': False,
                  'update': {'github_repo': ''}}
        config.update(settings)
        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump(config, handle)

    @staticmethod
    def _add(*rows, **fields):
        """Adds the (project, task) pairs, in that order, and returns what _ids() does."""
        tracker = _tracker()
        for project, task in rows:
            if project not in [p['main_project_name'] for p in tracker.data['projects']]:
                tracker.add_main_project(project)
            tracker.add_task(project, task, **fields)
        return _App._ids()

    @staticmethod
    def _ids():
        """The ids of all tasks in the file, the one added first in front."""
        return sorted(t['id'] for t in _tracker().list_tasks())

    @staticmethod
    def _edit_file(change):
        """The data file changed directly, as by hand: the tracker has no say in it."""
        with open('data.json', encoding='utf-8') as handle:
            data = json.load(handle)
        change(data)
        with open('data.json', 'w', encoding='utf-8') as handle:
            json.dump(data, handle)

    def _open(self, menu, planning_filter=None):
        self.app = AppTest.from_file(VIEW, default_timeout=60)
        self.app.session_state['menu'] = menu
        self._run()
        if planning_filter is not None:
            self.app.selectbox(key='task_planning_filter_select').set_value(planning_filter)
            self._run()

    def _run(self):
        self.app.run()
        self._no_exception()

    def _no_exception(self):
        self.assertFalse(self.app.exception, [e.value for e in self.app.exception])

    def _keys(self, prefix):
        return [b.key for b in self.app.button if b.key and b.key.startswith(prefix)]

    def _rows_are(self, prefixes, *ends):
        """The list has these rows and no others, each with all of its buttons."""
        for prefix in prefixes:
            self.assertEqual(sorted(self._keys(prefix)), sorted(prefix + end for end in ends))

    def _press(self, key):
        self.app.button(key=key).click().run()
        self._no_exception()

    def _header(self, project, open_):
        """
        The header of a project's group clicked: its new state, and the run
        that follows. AppTest has nothing of its own for an expander.
        """
        found = [e for e in self.app.expander if e.label.startswith(project + ' (')]
        self.assertEqual(len(found), 1, [e.label for e in self.app.expander])
        states = self.app._tree.get_widget_states()
        state = states.widgets.add()
        state.id = found[0].proto.id
        state.bool_value = open_
        self.app._run(states)
        self._no_exception()

    def _has_exit(self):
        """The page was drawn to its end: Exit is the last thing on Today."""
        self.assertIn('Exit', [b.label for b in self.app.button])

    @staticmethod
    def _running():
        work = _tracker().get_current_work()
        return work and (work['main_project_name'], work['task_name'], work['id'])

    @staticmethod
    def _statuses():
        return {t['id']: t['status'] for t in _tracker().list_tasks()}

    def _in_the_edit_form(self):
        """The task the edit form was opened with."""
        self.assertEqual(self.app.session_state['menu'], 'edit_task_form')
        context = self.app.session_state['context']
        return context['selected_main'], context['selected_task'], context['selected_task_id']

    def _each_planning_button(self, open_list, prefixes, end, task, other_id):
        """
        Each of the four buttons of one row pressed in turn: it acts on the
        row's task, given as project, name and id, and leaves the other alone.
        Start comes last: it moves its task to the front of the list, where a
        button that always took the first task would do the right thing too.
        """
        start, edit, star, done = (prefix + end for prefix in prefixes)
        open_list()
        self._press(edit)
        self.assertEqual(self._in_the_edit_form(), task)
        open_list()
        self._press(star)
        self.assertEqual({t['id']: t['today'] for t in _tracker().list_tasks()},
                         {other_id: False, task[2]: True})
        open_list()
        self._press(done)
        self.assertEqual(self._statuses(), {other_id: 'open', task[2]: 'done'})
        _tracker().update_task(task[0], task[1], task_id=task[2], status='open')
        open_list()
        self._press(start)
        self.assertEqual(self._running(), task)


def _share_an_id(data):
    """Every task of the file with the id of the first."""
    tasks = [t for p in data['projects'] for t in p['tasks']]
    for task in tasks:
        task['id'] = tasks[0]['id']


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestToday(_App, unittest.TestCase):

    def test_names_that_add_up_to_the_same(self):
        first, second = self._add(*SAME_SUM, due_date=_day(0), today=True)
        self._open('today_view')
        self._rows_are(TODAY_BUTTONS, 'Kunde_A_Angebot_%d_0' % first, 'Kunde_A_Angebot_%d_0' % second)
        self._has_exit()

    def test_and_each_start_button_starts_its_own_task(self):
        ids = self._add(*SAME_SUM, due_date=_day(0), today=True)
        for (project, task), task_id in zip(SAME_SUM, ids):
            with self.subTest(project=project):
                self._open('today_view')
                self._press('start_today_task_Kunde_A_Angebot_%d_0' % task_id)
                self.assertEqual(self._running(), (project, task, task_id))

    def test_and_each_done_button_finishes_its_own(self):
        first, second = self._add(*SAME_SUM, due_date=_day(0), today=True)
        self._open('today_view')
        self._press('done_today_task_Kunde_A_Angebot_%d_0' % second)
        self.assertEqual(self._statuses(), {first: 'open', second: 'done'})

    def test_and_each_edit_button_opens_its_own(self):
        ids = self._add(*SAME_SUM, due_date=_day(0), today=True)
        self._open('today_view')
        self._press('edit_today_task_Kunde_A_Angebot_%d_0' % ids[1])
        self.assertEqual(self._in_the_edit_form(), ('Kunde', 'A_Angebot', ids[1]))

    def test_groups_that_start_closed_and_are_opened_one_after_the_other(self):
        """Closed, they have no rows: the crash only waited until both were open."""
        self._configure(collapse_groups={'enabled': True, 'above': 0})
        first, second = self._add(*SAME_SUM, due_date=_day(0), today=True)
        self._open('today_view')
        self._rows_are(TODAY_BUTTONS)
        self._header('Kunde_A', True)
        self._rows_are(TODAY_BUTTONS, 'Kunde_A_Angebot_%d_0' % first)
        self._header('Kunde', True)
        self._rows_are(TODAY_BUTTONS, 'Kunde_A_Angebot_%d_0' % first, 'Kunde_A_Angebot_%d_0' % second)
        self._has_exit()

    def test_two_tasks_of_one_name_that_share_an_id(self):
        """Nothing repairs that when the file is read, and it has always worked here."""
        first, _second = self._add(('Kunde', 'Angebot'), ('Kunde', 'Angebot'), due_date=_day(0), today=True)
        self._edit_file(_share_an_id)
        self._open('today_view')
        self._rows_are(TODAY_BUTTONS, 'Kunde_Angebot_%d_0' % first, 'Kunde_Angebot_%d_1' % first)
        self._has_exit()

    def test_a_shared_id_and_names_that_add_up_to_the_same(self):
        """All that the keys are made of is the same then, and still each button has one of its own."""
        shared, _second = self._add(*SAME_SUM, due_date=_day(0), today=True)
        self._edit_file(_share_an_id)
        for position, (project, task) in enumerate(SAME_SUM):
            with self.subTest(project=project):
                self._open('today_view')
                for prefix in TODAY_BUTTONS:
                    self.assertEqual(len(self._keys(prefix)), 2)
                self._has_exit()
                self._press(self._keys('edit_today_task_')[position])
                self.assertEqual(self._in_the_edit_form(), (project, task, shared))


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestPlanningInGroups(_App, unittest.TestCase):

    # Each filter, and how many days from now a task it lists can be due. The
    # dates are worked out in the tests: a run may cross midnight.
    FILTERS = (('Today', 0), ('Tomorrow', 1), ('Overdue tasks', -1), ('Unplanned tasks', None), ('All', 3))

    def _open_with_all_due(self, name, offset):
        """That filter, with every task due so that it lists them."""
        due_date = None if offset is None else _day(offset)

        def due(data):
            for project in data['projects']:
                for task in project['tasks']:
                    task['due_date'] = due_date
        self._edit_file(due)
        self._open('task_planning', name)

    def test_names_that_add_up_to_the_same(self):
        first, second = self._add(*SAME_SUM)
        for name, offset in self.FILTERS:
            with self.subTest(filter=name):
                self._open_with_all_due(name, offset)
                self._rows_are(PLANNING_BUTTONS,
                               'Kunde_A_Angebot_%d_0' % first, 'Kunde_A_Angebot_%d_0' % second)

    def test_and_each_button_acts_on_its_own_task(self):
        # Not due today: the interface marks those for today as it starts,
        # and the star of a marked task cannot be pressed.
        first, second = self._add(*SAME_SUM, due_date=_day(1))
        self._each_planning_button(lambda: self._open('task_planning', 'Tomorrow'), PLANNING_BUTTONS,
                                   'Kunde_A_Angebot_%d_0' % second, ('Kunde', 'A_Angebot', second), first)

    def test_groups_that_start_closed_and_are_opened_one_after_the_other(self):
        self._configure(collapse_groups={'enabled': True, 'above': 0})
        first, second = self._add(*SAME_SUM, due_date=_day(0))
        self._open('task_planning')
        self._rows_are(PLANNING_BUTTONS)
        self._header('Kunde_A', True)
        self._header('Kunde', True)
        self._rows_are(PLANNING_BUTTONS,
                       'Kunde_A_Angebot_%d_0' % first, 'Kunde_A_Angebot_%d_0' % second)

    def _two_rows_with_a_shared_id(self, *rows):
        self._add(*rows)
        self._edit_file(_share_an_id)
        for name, offset in self.FILTERS:
            with self.subTest(filter=name):
                self._open_with_all_due(name, offset)
                for prefix in PLANNING_BUTTONS:
                    self.assertEqual(len(self._keys(prefix)), 2)

    def test_two_tasks_of_one_name_that_share_an_id(self):
        """Nothing repairs that when the file is read, and it has always worked here."""
        self._two_rows_with_a_shared_id(('Kunde', 'Angebot'), ('Kunde', 'Angebot'))

    def test_a_shared_id_and_names_that_add_up_to_the_same(self):
        self._two_rows_with_a_shared_id(*SAME_SUM)


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestTheWeeklyOverview(_App, unittest.TestCase):
    """The rows' position is counted for each day, so the first of any two days met."""

    def _open_week(self):
        self._open('task_planning', 'Weekly overview')

    def test_names_that_add_up_to_the_same_on_two_days(self):
        self._add(SAME_SUM[0], due_date=_day(0))
        first, second = self._add(SAME_SUM[1], due_date=_day(1))
        self._open_week()
        self._rows_are(WEEKLY_BUTTONS, 'Kunde_A_Angebot_%d_0' % first, 'Kunde_A_Angebot_%d_0' % second)

    def test_two_tasks_of_one_name_on_two_days(self):
        self._add(('Kunde', 'Angebot'), due_date=_day(0))
        first, second = self._add(('Kunde', 'Angebot'), due_date=_day(1))
        self._open_week()
        self._rows_are(WEEKLY_BUTTONS, 'Kunde_Angebot_%d_0' % first, 'Kunde_Angebot_%d_0' % second)

    def test_and_each_button_acts_on_the_one_that_was_clicked(self):
        # Neither due today, for the star's sake, as in the grouped list.
        self._add(('Kunde', 'Angebot'), due_date=_day(1))
        first, second = self._add(('Kunde', 'Angebot'), due_date=_day(2))
        self._each_planning_button(self._open_week, WEEKLY_BUTTONS,
                                   'Kunde_Angebot_%d_0' % second, ('Kunde', 'Angebot', second), first)

    def test_two_projects_of_one_name(self):
        """add_task() puts every task into the first of them, so the file is edited."""
        self._add(('Kunde', 'Angebot'), due_date=_day(0))
        first, second = self._add(('Other', 'Angebot'), due_date=_day(1))

        def rename(data):
            for project in data['projects']:
                project['main_project_name'] = 'Kunde'
        self._edit_file(rename)
        self._open_week()
        self._rows_are(WEEKLY_BUTTONS, 'Kunde_Angebot_%d_0' % first, 'Kunde_Angebot_%d_0' % second)

    def test_three_tasks_of_one_name_on_three_days_that_share_an_id(self):
        """Three, as the third must not get what the second was given either."""
        for offset in range(3):
            self._add(('Kunde', 'Angebot'), due_date=_day(offset))
        self._edit_file(_share_an_id)
        self._open_week()
        for prefix in WEEKLY_BUTTONS:
            self.assertEqual(len(self._keys(prefix)), 3)


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestTheStylesheet(_App, unittest.TestCase):

    def test_finds_every_button_of_every_row(self):
        """By what its key begins with: the size, the symbol's place and the tooltip."""
        self._add(*SAME_SUM, due_date=_day(0), today=True)
        for menu, planning_filter, prefixes in (('today_view', None, TODAY_BUTTONS),
                                                ('task_planning', 'All', PLANNING_BUTTONS),
                                                ('task_planning', 'Weekly overview', WEEKLY_BUTTONS)):
            with self.subTest(menu=menu, filter=planning_filter):
                self._open(menu, planning_filter)
                styles = '\n'.join(m.value for m in self.app.markdown if '<style>' in m.value)
                tooltips = re.findall(r'\[class\*="st-key-([^"]+)"\]:hover::after \{', styles)
                sizes = re.findall(r'\[class\*="st-key-([^"]+)"\] button', styles)
                keys = [key for prefix in prefixes for key in self._keys(prefix)]
                self.assertEqual(len(keys), 2 * len(prefixes))
                for key in keys:
                    self.assertTrue(key.startswith(tuple(tooltips)), key)
                    self.assertTrue(key.startswith(tuple(sizes)), key)


if __name__ == '__main__':
    unittest.main()
