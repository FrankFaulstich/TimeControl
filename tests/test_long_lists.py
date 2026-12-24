"""
Long lists draw a limited number of rows, with "Show more" (issue #646).

Task Planning and the list of inactive tasks drew a row of widgets for every
task they held - in Planning's "All", thousands. Now they draw as many as
config.json's list_rows says (50 unless it says otherwise), say below how
many of how many are shown, and "Show more" adds as many again. In Planning
the rows of all groups count together, in the order the groups come; a
closed group's do not count, since none are built, and the groups after the
last row drawn are left out. The count starts afresh with every visit to the
screen and with every other list in it.

The list of closed tasks draws nothing to click: it is now one block of
Markdown, from one call, with every name in it shown as it is.

Clicks on a group's header are sent the way the browser sends them, as in
tests/test_collapsed_groups.py.
"""

import json
import os
import shutil
import sys
import tempfile
import time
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

PLANNING_ROW = 'start_task_planning_'
WEEKLY_ROW = 'start_task_planning_weekly_'
INACTIVE_ROW = 'close_inactive_'


class NoOutbox:
    """The sync queue, switched off whatever config.json says."""

    def append(self, op, **fields):
        pass


def _tracker():
    return TimeTracker('data.json', op_outbox=NoOutbox())


def _menu_module():
    """
    SL_Menu's own functions, for the ones that need no page: the module
    draws the application when it is imported, so they are taken from its
    source instead.
    """
    import ast
    from tt import note_media
    with open(VIEW, encoding='utf-8') as handle:
        tree = ast.parse(handle.read(), VIEW)
    wanted = {'LIST_ROWS', 'LIST_ROWS_MAX', 'list_rows_setting',
              '_as_paragraph', 'closed_tasks_markdown'}
    body = [node for node in tree.body
            if (isinstance(node, ast.FunctionDef) and node.name in wanted)
            or (isinstance(node, ast.Assign)
                and any(getattr(t, 'id', None) in wanted for t in node.targets))]
    namespace = {'note_media': note_media}
    exec(compile(ast.Module(body=body, type_ignores=[]), VIEW, 'exec'), namespace)
    return namespace


class TestTheSettingAsRead(unittest.TestCase):

    def setUp(self):
        self.menu = _menu_module()

    def _rows(self, **config):
        return self.menu['list_rows_setting'](config)

    def test_without_it_fifty(self):
        self.assertEqual(self._rows(), 50)

    def test_a_number_as_given(self):
        for rows in (1, 7, 100000):
            with self.subTest(rows=rows):
                self.assertEqual(self._rows(list_rows=rows), rows)

    def test_what_the_number_field_could_not_show_is_fifty(self):
        for rows in (0, -1, 100001, 2.5, '7', True, None, [3]):
            with self.subTest(rows=rows):
                self.assertEqual(self._rows(list_rows=rows), 50)


class _Screen:
    """A scratch folder with config.json and data.json, and the app on one screen."""

    MENU = None

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix='tc-long-lists-')
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.scratch)
        environment = mock.patch.dict(
            os.environ, {'TC_CONFIG_DIR': os.path.join(self.scratch, 'config')})
        environment.start()
        self.addCleanup(environment.stop)
        os.makedirs(os.path.join(self.scratch, 'config'))
        self.app = None

    def _configure(self, **settings):
        # The groups open, as these tests count the rows of open groups: left
        # out, the setting collapses the groups of a list of more than 20
        # tasks (issue #649).
        config = {'language': 'en', 'data_file': 'data.json',
                  'mcp_server_enabled': False, 'update': {'github_repo': ''},
                  'collapse_groups': {'enabled': False}}
        config.update(settings)
        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump(config, handle)

    def _open(self, **session):
        self.app = AppTest.from_file(VIEW, default_timeout=60)
        self.app.session_state['menu'] = self.MENU
        for name, value in session.items():
            self.app.session_state[name] = value
        self._run()

    def _run(self):
        self.app.run()
        self._no_exception()

    def _no_exception(self):
        self.assertFalse(self.app.exception, [e.value for e in self.app.exception])

    def _rows(self, prefix, project=''):
        return [b for b in self.app.button if b.key and b.key.startswith(prefix + project)]

    def _counts(self):
        """What the line below the list says, or None if there is none."""
        found = [c.value for c in self.app.caption if c.value.endswith(' tasks shown')]
        self.assertLessEqual(len(found), 1, found)
        return found[0] if found else None

    def _more(self):
        found = [b for b in self.app.button if b.label == 'Show more']
        self.assertLessEqual(len(found), 1)
        return found[0] if found else None

    def _show_more(self):
        self._more().click().run()
        self._no_exception()

    def _away_and_back(self):
        self.app.session_state['menu'] = 'list_main_projects'
        self._run()
        self.app.session_state['menu'] = self.MENU
        self._run()


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestPlanning(_Screen, unittest.TestCase):
    """
    Four projects of 3, 4, 2 and 5 tasks due in ten days, listed by 'All'.
    """

    MENU = 'task_planning'
    PROJECTS = (('Alpha', 3), ('Beta', 4), ('Gamma', 2), ('Delta', 5))
    TOTAL = 14

    def setUp(self):
        super().setUp()
        tracker = _tracker()
        later = (date.today() + timedelta(days=10)).isoformat()
        for project, count in self.PROJECTS:
            tracker.add_main_project(project)
            for number in range(count):
                tracker.add_task(project, '%s %d' % (project, number + 1), due_date=later)

    def _all(self, rows, **settings):
        self._configure(list_rows=rows, **settings)
        self._open(task_planning_filter_index=5)

    def _filter(self, label):
        self.app.selectbox(key='task_planning_filter_select').set_value(label).run()
        self._no_exception()

    def _groups(self):
        """The project groups drawn, not the toolbar's menus."""
        return [e.label for e in self.app.expander if e.label.endswith(')')]

    def _click(self, project, open_):
        states = self.app._tree.get_widget_states()
        state = states.widgets.add()
        state.id = [e for e in self.app.expander if e.label.startswith(project + ' (')][0].proto.id
        state.bool_value = open_
        self.app._run(states)
        self._no_exception()

    def test_the_rows_of_all_groups_count_together(self):
        self._all(5)
        self.assertEqual(len(self._rows(PLANNING_ROW, 'Alpha_')), 3)
        self.assertEqual(len(self._rows(PLANNING_ROW, 'Beta_')), 2)
        self.assertEqual(len(self._rows(PLANNING_ROW)), 5)

    def test_the_groups_after_the_last_row_are_left_out(self):
        self._all(5)
        self.assertEqual(self._groups(), ['Alpha (3)', 'Beta (4)'])

    def test_and_a_group_cut_short_still_says_how_many_it_holds(self):
        self._all(4)
        self.assertEqual(self._groups(), ['Alpha (3)', 'Beta (4)'])
        self.assertEqual(len(self._rows(PLANNING_ROW, 'Beta_')), 1)

    def test_it_says_how_many_of_how_many_are_shown(self):
        self._all(5)
        self.assertEqual(self._counts(), '5 of 14 tasks shown')

    def test_show_more_adds_as_many_again(self):
        self._all(5)
        self._show_more()
        self.assertEqual(len(self._rows(PLANNING_ROW)), 10)
        self.assertEqual(self._counts(), '10 of 14 tasks shown')
        self.assertEqual(self._groups(), ['Alpha (3)', 'Beta (4)', 'Gamma (2)', 'Delta (5)'])

    def test_and_at_the_end_neither_the_line_nor_the_button(self):
        self._all(5)
        self._show_more()
        self._show_more()
        self.assertEqual(len(self._rows(PLANNING_ROW)), self.TOTAL)
        self.assertIsNone(self._counts())
        self.assertIsNone(self._more())

    def test_a_list_that_fits_has_neither(self):
        for rows in (self.TOTAL, 50):
            with self.subTest(rows=rows):
                self._all(rows)
                self.assertEqual(len(self._rows(PLANNING_ROW)), self.TOTAL)
                self.assertIsNone(self._counts())
                self.assertIsNone(self._more())

    def test_without_the_setting_fifty(self):
        tracker = _tracker()
        tracker.add_main_project('Big')
        for number in range(60):
            tracker.add_task('Big', 'Big %d' % number)
        self._configure()
        self._open(task_planning_filter_index=5)
        self.assertEqual(len(self._rows(PLANNING_ROW)), 50)
        self.assertEqual(self._counts(), '50 of 74 tasks shown')

    def test_a_closed_group_does_not_count(self):
        """Alpha closed by hand: the five rows go to Beta and Gamma, and Alpha's three are shown."""
        self._all(5)
        self._click('Alpha', False)
        self.assertEqual(self._rows(PLANNING_ROW, 'Alpha_'), [])
        self.assertEqual(len(self._rows(PLANNING_ROW, 'Beta_')), 4)
        self.assertEqual(len(self._rows(PLANNING_ROW, 'Gamma_')), 1)
        self.assertEqual(self._counts(), '8 of 14 tasks shown')

    def test_with_every_group_closed_all_of_them_are_there(self):
        self._all(5, collapse_groups={'enabled': True, 'above': 0})
        self.assertEqual(self._rows(PLANNING_ROW), [])
        self.assertEqual(self._groups(), ['Alpha (3)', 'Beta (4)', 'Gamma (2)', 'Delta (5)'])
        self.assertIsNone(self._counts())

    def test_a_group_reached_by_show_more_has_its_default(self):
        """Delta was left out while its state was settled; reached, it is open like the rest."""
        self._all(9)
        self.assertEqual(self._groups(), ['Alpha (3)', 'Beta (4)', 'Gamma (2)'])
        self._show_more()
        self.assertTrue([e for e in self.app.expander if e.label == 'Delta (5)'][0].proto.expanded)
        self.assertEqual(len(self._rows(PLANNING_ROW, 'Delta_')), 5)

    def test_a_group_reached_after_a_stop_has_the_state_it_was_given(self):
        """
        Omega, open in 'Today', is left out of 'All' with its default there:
        closed, since that list is long and the running task is Zeta's,
        whose open group takes all three rows. The toolbar's Stop ends a run
        before the groups are reached, and Streamlit drops their keys; Show
        more then reaches Omega, which has to come up closed - not open, as
        the mirror had it from 'Today'.
        """
        tracker = _tracker()
        today = date.today().isoformat()
        later = (date.today() + timedelta(days=10)).isoformat()
        tracker.add_main_project('Zeta')
        tracker.add_task('Zeta', 'Now', due_date=today)
        for task in ('Running', 'Later 1', 'Later 2'):
            tracker.add_task('Zeta', task, due_date=later)
        tracker.add_main_project('Omega')
        tracker.add_task('Omega', 'Also now', due_date=today)
        tracker.start_work('Zeta', 'Running')
        self._configure(list_rows=3, collapse_groups={'enabled': True, 'above': 3})
        self._open(task_planning_filter_index=0)
        self.assertTrue([e for e in self.app.expander if e.label == 'Omega (1)'][0].proto.expanded)
        self._filter('All')
        self.assertNotIn('Omega (1)', self._groups())
        self.app.button(key='toolbar_stop_btn').click().run()
        self._no_exception()
        self._run()
        while 'Omega (1)' not in self._groups():
            self._show_more()
        self.assertFalse([e for e in self.app.expander if e.label == 'Omega (1)'][0].proto.expanded)
        self.assertEqual(self._rows(PLANNING_ROW, 'Omega_'), [])

    def test_a_row_reached_by_show_more_works(self):
        self._all(5)
        self._show_more()
        self._rows(PLANNING_ROW, 'Gamma_')[0].click().run()
        self._no_exception()
        self.assertEqual(self.app.session_state.tracker.get_current_work()['task_name'], 'Gamma 1')
        # Still ten rows, though Gamma's group now comes first: the rerun
        # the row's st.rerun() started counted the same ten. One run more,
        # for a page without what the interrupted run had left in it.
        self._run()
        self.assertEqual(len(self._rows(PLANNING_ROW)), 10)
        self.assertEqual(self._groups(), ['Gamma (2)', 'Alpha (3)', 'Beta (4)', 'Delta (5)'])

    def test_another_filter_starts_afresh(self):
        self._all(5)
        self._show_more()
        self._filter('Unplanned tasks')
        self._filter('All')
        self.assertEqual(len(self._rows(PLANNING_ROW)), 5)

    def test_so_does_another_visit(self):
        self._all(5)
        self._show_more()
        self._away_and_back()
        self.assertEqual(len(self._rows(PLANNING_ROW)), 5)

    def test_the_weekly_overview_counts_its_days_together(self):
        tracker = _tracker()
        tracker.add_main_project('Week')
        for day in range(3):
            due = (date.today() + timedelta(days=day)).isoformat()
            for number in range(2):
                tracker.add_task('Week', 'Day %d task %d' % (day, number), due_date=due)
        self._configure(list_rows=3)
        self._open(task_planning_filter_index=2)
        self.assertEqual(len(self._rows(WEEKLY_ROW)), 3)
        self.assertEqual(len(self.app.subheader), 2)
        self.assertEqual(self._counts(), '3 of 6 tasks shown')
        self._show_more()
        self.assertEqual(len(self._rows(WEEKLY_ROW)), 6)
        self.assertIsNone(self._counts())


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestInactiveTasks(_Screen, unittest.TestCase):
    """Seven tasks never worked on, due 100 days ago."""

    MENU = 'list_inactive_tasks'

    def setUp(self):
        super().setUp()
        tracker = _tracker()
        tracker.add_main_project('Old')
        long_ago = (date.today() - timedelta(days=100)).isoformat()
        for number in range(7):
            tracker.add_task('Old', 'Old %d' % number, due_date=long_ago)
        self._configure(list_rows=3)
        self._open()

    def test_only_so_many_rows(self):
        self.assertEqual(len(self._rows(INACTIVE_ROW)), 3)
        self.assertEqual(self._counts(), '3 of 7 tasks shown')

    def test_show_more(self):
        self._show_more()
        self.assertEqual(len(self._rows(INACTIVE_ROW)), 6)
        self._show_more()
        self.assertEqual(len(self._rows(INACTIVE_ROW)), 7)
        self.assertIsNone(self._more())

    def test_closing_a_row_reached_by_show_more_closes_that_task(self):
        self._show_more()
        self.app.button(key='close_inactive_4').click().run()
        self._no_exception()
        statuses = {t['task_name']: t['status'] for t in _tracker().list_tasks('Old')}
        self.assertEqual(statuses.pop('Old 4'), 'closed')
        self.assertEqual(set(statuses.values()), {'open'})

    def test_another_number_of_weeks_starts_afresh(self):
        self._show_more()
        self.app.number_input[0].set_value(5).run()
        self._no_exception()
        self.assertEqual(len(self._rows(INACTIVE_ROW)), 3)


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestClosedTasks(_Screen, unittest.TestCase):

    MENU = 'list_closed_tasks'

    def setUp(self):
        super().setUp()
        self._configure()

    def _close(self, project, *tasks, open_too=()):
        tracker = _tracker()
        tracker.add_main_project(project)
        for task in tasks + tuple(open_too):
            tracker.add_task(project, task)
        for task in tasks:
            tracker.close_task(project, task)

    def _list(self):
        found = [m.value for m in self.app.markdown if '**' in m.value]
        self.assertEqual(len(found), 1, [m.value for m in self.app.markdown])
        return found[0]

    def test_one_block_for_all_projects(self):
        self._close('Work', 'Typing', 'Reading', open_too=('Writing',))
        self._close('Home', 'Cooking')
        self._close('Garden', open_too=('Mowing',))
        self._open()
        self.assertEqual(self._list(), '**Work**\n\nTyping\n\nReading\n\n**Home**\n\nCooking')

    def test_with_the_tasks_of_a_closed_project(self):
        self._close('Done', 'Everything')
        _tracker().close_main_project('Done')
        self._open()
        self.assertEqual(self._list(), '**Done**\n\nEverything')

    def test_nothing_closed(self):
        self._close('Work', open_too=('Typing',))
        self._open()
        self.assertEqual([i.value for i in self.app.info], ['No closed tasks found.'])

    def test_one_call_for_all_projects(self):
        for number in range(5):
            self._close('P%d' % number, 'T%d' % number)
        calls = []
        original = TimeTracker.list_tasks

        def counted(tracker, *args, **kwargs):
            calls.append(kwargs)
            return original(tracker, *args, **kwargs)

        with mock.patch.object(TimeTracker, 'list_tasks', counted):
            self._open()
        self.assertEqual(calls, [{'status_filter': 'closed'}])


class TestTheClosedListAsMarkdown(unittest.TestCase):
    """
    Each name a paragraph that shows it as it is. What the page makes of the
    Markdown was checked with micromark, which Streamlit's renderer uses,
    and in the page itself: nothing in a name becomes a heading, list,
    quote, code, rule, table, emphasis, HTML, formula or colour, and an
    address in it is a link.

    What Streamlit does to the text after Markdown has read it is left as
    it was before: its logo for ":streamlit:", an icon for
    ":material/home:", arrows and dashes for " -> " and " -- ".
    """

    def setUp(self):
        self.menu = _menu_module()

    def _markdown(self, *names, project='P'):
        return self.menu['closed_tasks_markdown'](
            [{'main_project_name': project, 'task_name': name} for name in names])

    def _names(self, *names):
        return self._markdown(*names).split('\n\n')[1:]

    def test_markers_are_escaped(self):
        self.assertEqual(
            self._names('# Heading', '- item', '1. one', '**bold**', '`code`', '> quote',
                        '+ x', '1) x', '<b>x</b>', '[x](y)', '$x$', '~~s~~', '| a |'),
            ['\\# Heading', '\\- item', '1\\. one', '\\*\\*bold\\*\\*', '&#96;code&#96;',
             '\\> quote', '\\+ x', '1\\) x', '\\<b\\>x\\</b\\>', '\\[x\\]\\(y\\)', '\\$x\\$',
             '\\~\\~s\\~\\~', '\\| a \\|'])

    def test_white_space_as_the_page_shows_it(self):
        """No line break that starts something new, no indentation that makes code."""
        self.assertEqual(self._names('a\n===', 'a\n\nb', '    indented', '\t\tcode', 'x  y  '),
                         ['a ===', 'a b', 'indented', 'code', 'x y'])

    def test_a_colon_is_escaped_so_an_address_stays_a_link(self):
        self.assertEqual(self._names('see http://x.y/a_b'), ['see http\\://x\\.y/a\\_b'])

    def test_the_project_name_too(self):
        self.assertEqual(self._markdown('t', project='  # P*  ').split('\n\n')[0], '**\\# P\\***')

    def test_each_project_once_with_its_tasks(self):
        tasks = [{'main_project_name': p, 'task_name': t}
                 for p, t in (('A', '1'), ('A', '2'), ('B', '3'))]
        self.assertEqual(self.menu['closed_tasks_markdown'](tasks), '**A**\n\n1\n\n2\n\n**B**\n\n3')


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestTheSettingsForm(_Screen, unittest.TestCase):

    MENU = 'settings'

    def _number(self):
        return self.app.number_input(key='settings_list_rows')

    def _save(self):
        found = [b for b in self.app.button if b.proto.form_id == 'long_lists_form']
        self.assertEqual(len(found), 1, [b.proto.form_id for b in self.app.button])
        return found[0]

    @staticmethod
    def _stored():
        with open('config.json', encoding='utf-8') as handle:
            return json.load(handle).get('list_rows')

    def test_fifty_by_default(self):
        self._configure()
        self._open()
        self.assertEqual(self._number().value, 50)
        self.assertIsNone(self._stored())

    def test_it_shows_what_config_json_says(self):
        self._configure(list_rows=7)
        self._open()
        self.assertEqual(self._number().value, 7)

    def test_saving_stores_it(self):
        self._configure()
        self._open()
        self._number().set_value(3)
        self._save().click()
        self._run()
        self.assertEqual(self._stored(), 3)
        self.assertTrue(any('List settings saved.' in s.value for s in self.app.success))

    def test_and_the_lists_follow_it_without_a_restart(self):
        tracker = _tracker()
        tracker.add_main_project('Work')
        for number in range(5):
            tracker.add_task('Work', 'T%d' % number)
        self._configure()
        self._open()
        self._number().set_value(2)
        self._save().click()
        self._run()
        self.app.session_state['menu'] = 'task_planning'
        self.app.session_state['task_planning_filter_index'] = 5
        self._run()
        self.assertEqual(len(self._rows(PLANNING_ROW)), 2)


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestPlanningAllAtTheLargeSize(_Screen, unittest.TestCase):
    """
    The issue's measure: Planning's "All" with 300 projects of 25 tasks. It
    took 6.9 s of script time, and is to take under half a second - on the
    machine it was measured on, 0.17 s, of which some 0.12 s is what any
    run of the screen costs, a list of one task as much as one of 7500.

    So the test asks what the long list costs on top of that, not for a
    number of seconds: a shared machine that runs tests slowly does so for
    both lists. A fixed limit would say more about the machine than about
    this code (see tests/test_mail_body.py). The fastest of three runs of
    each, so that a slow moment does not count either. Time entries are
    left out: the list does not read them, and the file is read before the
    runs timed.
    """

    MENU = 'task_planning'
    # On top of the run of a list of one task. The rows themselves took 0.05
    # s here; drawn whole, the list took 6.7 s more than the short one.
    MORE = 0.5

    @staticmethod
    def _write(projects_count, tasks_count):
        today = date.today()
        next_id = 1
        projects = []
        for p in range(projects_count):
            tasks = []
            for t in range(tasks_count):
                due = (today + timedelta(days=(p * 25 + t) % 80 - 20)).isoformat() if t % 2 else None
                tasks.append({'uid': '%016x' % next_id, 'id': next_id,
                              'task_name': 'Task %d.%d' % (p + 1, t + 1), 'time_entries': [],
                              'status': 'open', 'start_date': None, 'due_date': due,
                              'today': False, 'note': '', 'recurring': False,
                              'frequency': 'weekly', 'userdefined_days': 1,
                              'priority': t % 4, 'last_started': None})
                next_id += 1
            projects.append({'uid': 'p%015x' % p, 'main_project_name': 'Project %03d' % (p + 1),
                             'tasks': tasks, 'status': 'open', 'last_started': None})
        with open('data.json', 'w', encoding='utf-8') as handle:
            json.dump({'projects': projects, 'next_id': next_id, '_deleted': [],
                       'schema_version': 2}, handle)

    def _fastest(self):
        self._open(task_planning_filter_index=5)
        times = []
        for _ in range(3):
            started = time.perf_counter()
            self._run()
            times.append(time.perf_counter() - started)
        return min(times)

    def test_the_long_list_costs_little_more_than_a_short_one(self):
        self._configure()
        self._write(1, 1)
        short = self._fastest()
        self._write(300, 25)
        long_ = self._fastest()
        self.assertEqual(self._counts(), '50 of 7500 tasks shown')
        self.assertEqual(len(self._rows(PLANNING_ROW)), 50)
        self.assertLess(long_ - short, self.MORE, (short, long_))


class TestItsWordsAreTranslated(unittest.TestCase):
    """
    The new words, in every language the application ships besides English,
    which uses them as they are. Checked against the compiled catalogs,
    which are what the application reads.
    """

    WORDS = (
        "{shown} of {total} tasks shown",
        "Show more",
        "Long Lists",
        "Tasks shown at first, and added with each “Show more”",
        "Applies to Task Planning and to the list of inactive tasks. In Task "
        "Planning the number counts the rows of all groups together; a "
        "collapsed group does not count.",
        "List settings saved.",
    )

    def test_they_are_the_words_the_app_uses(self):
        import ast
        with open(VIEW, encoding='utf-8') as handle:
            tree = ast.parse(handle.read(), VIEW)
        marked = {node.args[0].value for node in ast.walk(tree)
                  if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                  and node.func.id == '_' and node.args
                  and isinstance(node.args[0], ast.Constant)}
        for word in self.WORDS:
            with self.subTest(word=word):
                self.assertIn(word, marked)

    def test_every_language_has_them(self):
        import gettext
        for language in ('de', 'fr', 'es', 'cs'):
            catalog = gettext.translation('timetracker', localedir=os.path.join(REPO, 'locale'),
                                          languages=[language])
            for word in self.WORDS:
                with self.subTest(language=language, word=word):
                    self.assertNotEqual(catalog.gettext(word), word)

    def test_the_count_keeps_its_places(self):
        import gettext
        for language in ('de', 'fr', 'es', 'cs'):
            catalog = gettext.translation('timetracker', localedir=os.path.join(REPO, 'locale'),
                                          languages=[language])
            with self.subTest(language=language):
                text = catalog.gettext(self.WORDS[0]).format(shown=50, total=7641)
                self.assertIn('50', text)
                self.assertIn('7641', text)


if __name__ == '__main__':
    unittest.main()
