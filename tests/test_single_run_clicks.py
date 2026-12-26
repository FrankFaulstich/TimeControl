"""
The frequent clicks cost one run of the script, not two (issue #648).

A button that acts on `if st.button(...)` does its work in one run, ends it
with st.rerun() or navigate_to(), and only the next run draws the result.
The buttons on the today list's rows (▶ ✓ ✎), the three beside the current
work, the toolbar's, and every Back and Cancel button now have on_click
callbacks instead: the work is done before the one run that draws it.

A run is counted by the tracker's reload_data(), which the script calls once
at its top on every run after the first.

Since a click handled by a callback is still pressed in the run that
follows, for every widget with the same id, each of these buttons has a key
of its own. Without one, the id is made of the label and the options, and a
button that looks the same on the screen the click leads to, acting on
`if st.button(...)`, would act on the click as well - a Back button passed
straight through the next screen's Back button. The tests that click every
Back and Cancel button check that each lands where it says.
"""

import ast
import json
import os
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
from tt.filelock import LockTimeout

# What a busy data file is reported as (issue #654): in words, not the lock file's path.
BUSY = ("The data file is busy: it is being saved elsewhere at the moment, "
        "for example by the MCP server. What you just did was not saved. "
        "Please try again in a moment.")

# The callbacks that only change the screen, and what each takes as the menu.
NAVIGATING = {'nav_cb': 0, 'nav_fresh_cb': 0, '_leave_email_cb': 0, '_cancel_task_form_cb': 1}
CALLBACKS = set(NAVIGATING) | {'_start_work_cb', '_mark_done_cb', '_stop_work_cb', '_daily_report_cb',
                               '_today_priority_cb', '_delete_closed_tasks_cb',
                               '_forget_refused_cb'}

# Where the Back and Cancel buttons that return to where the user came from
# are sent, in the tests that click them: a route no fixed target names.
RETURN_TO = 'task_planning'


class NoOutbox:
    """The sync queue, switched off whatever config.json says."""

    def append(self, op, **fields):
        pass


def _tree():
    with open(VIEW, encoding='utf-8') as handle:
        return ast.parse(handle.read(), VIEW)


def _keyword(call, name):
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
    return None


def _buttons_with_callbacks(tree):
    """Every st.button() call given one of the callbacks, with its on_click name."""
    found = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == 'button'):
            on_click = _keyword(node, 'on_click')
            if isinstance(on_click, ast.Name) and on_click.id in CALLBACKS:
                found.append((node, on_click.id))
    return found


def _label(call):
    """'Back' for st.button(_("Back"), ...), else None."""
    first = call.args[0] if call.args else None
    if (isinstance(first, ast.Call) and isinstance(first.func, ast.Name) and first.func.id == '_'
            and isinstance(first.args[0], ast.Constant)):
        return first.args[0].value
    return None


def _back_and_cancel_targets():
    """
    Each Back and Cancel button's key, and the menu it sends the user to in
    the tests below: the one it names, or RETURN_TO where it returns to
    where the user came from.
    """
    targets = {}
    for call, callback in _buttons_with_callbacks(_tree()):
        if _label(call) not in ('Back', 'Cancel'):
            continue
        key = _keyword(call, 'key').value
        menu = _keyword(call, 'args').elts[NAVIGATING[callback]]
        if isinstance(menu, ast.Constant):
            targets[key] = menu.value
        else:
            assert 'return_to' in ast.unparse(menu), (key, ast.unparse(menu))
            targets[key] = RETURN_TO
    return targets


class TestTheButtonsAsWritten(unittest.TestCase):
    """What the source has to hold for every click to cost one run."""

    def setUp(self):
        self.tree = _tree()

    def test_no_back_or_cancel_button_acts_on_its_return_value(self):
        left = []
        for node in ast.walk(self.tree):
            if (isinstance(node, ast.If) and isinstance(node.test, ast.Call)
                    and isinstance(node.test.func, ast.Attribute) and node.test.func.attr == 'button'
                    and _label(node.test) in ('Back', 'Cancel')):
                left.append(node.lineno)
        self.assertEqual(left, [])

    def test_every_back_and_cancel_button_has_a_callback(self):
        with_callback = {id(call) for call, _ in _buttons_with_callbacks(self.tree)}
        without = [node.lineno for node in ast.walk(self.tree)
                   if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                   and node.func.attr == 'button' and _label(node) in ('Back', 'Cancel')
                   and id(node) not in with_callback]
        self.assertEqual(without, [])

    def test_there_are_as_many_as_there_were(self):
        """Guards the two tests above: 68 when the issue was solved."""
        self.assertEqual(len(_back_and_cancel_targets()), 68)

    def test_every_button_with_a_callback_has_a_key_of_its_own(self):
        """
        Without one, a button that looks the same on the screen the click
        leads to has the same id, and is pressed in that run too. One that
        acts on its return value then acts on the click as well.
        """
        literal = []
        for call, _ in _buttons_with_callbacks(self.tree):
            if any(k.arg is None for k in call.keywords):
                continue  # go() in the toolbar: the key comes with **options
            key = _keyword(call, 'key')
            self.assertIsNotNone(key, 'line %d has no key' % call.lineno)
            if isinstance(key, ast.Constant):
                literal.append(key.value)
        duplicates = sorted({k for k in literal if literal.count(k) > 1})
        self.assertEqual(duplicates, [])

    def test_the_toolbar_buttons_all_have_keys(self):
        """They are drawn through go(), which passes the key on."""
        render = next(n for n in self.tree.body
                      if isinstance(n, ast.FunctionDef) and n.name == 'render_toolbar')
        calls = [n for n in ast.walk(render) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Name) and n.func.id == 'go']
        self.assertGreater(len(calls), 30)
        self.assertEqual([c.lineno for c in calls if _keyword(c, 'key') is None], [])
        buttons = [n for n in ast.walk(render) if isinstance(n, ast.Call)
                   and isinstance(n.func, ast.Attribute) and n.func.attr == 'button']
        self.assertTrue(all(_keyword(b, 'on_click') is not None for b in buttons),
                        'a toolbar button acts on its return value again')

    def test_no_callback_reruns(self):
        """st.rerun() does nothing in a callback, and navigate_to() calls it."""
        for node in self.tree.body:
            if isinstance(node, ast.FunctionDef) and node.name in CALLBACKS | {'_report_unsaved'}:
                called = {ast.unparse(n.func) for n in ast.walk(node) if isinstance(n, ast.Call)}
                with self.subTest(callback=node.name):
                    self.assertNotIn('st.rerun', called)
                    self.assertNotIn('navigate_to', called)

    def test_no_rerun_is_left_behind_a_navigate_to(self):
        """navigate_to() ends the run itself; an st.rerun() after it is never reached."""
        unreachable = []
        for node in ast.walk(self.tree):
            for name in ('body', 'orelse', 'finalbody'):
                statements = getattr(node, name, None)
                if not isinstance(statements, list):
                    continue
                for first, second in zip(statements, statements[1:]):
                    if (isinstance(first, ast.Expr) and isinstance(second, ast.Expr)
                            and ast.unparse(first.value).startswith('navigate_to(')
                            and ast.unparse(second.value) == 'st.rerun()'):
                        unreachable.append(second.lineno)
        self.assertEqual(unreachable, [])


class _App:
    """A scratch folder with config.json and data.json, and the app run in it."""

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix='tc-single-run-')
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
        self.tracker = TimeTracker('data.json', op_outbox=NoOutbox())
        self.app = None

    def _open(self, menu='today_view', **session):
        self.app = AppTest.from_file(VIEW, default_timeout=60)
        self.app.session_state['menu'] = menu
        for name, value in session.items():
            self.app.session_state[name] = value
        self.app.run()
        self._no_exception()
        # A report is copied to the clipboard as it is made - here only ever
        # by a click, after this first run - and the clipboard is the
        # machine's, not the test's.
        self.app.session_state['tracker']._copy_to_clipboard = lambda text: None
        self._count_runs()

    def _count_runs(self):
        """From here on, self.runs is the number of runs since it was last set to 0."""
        tracker = self.app.session_state['tracker']
        reload_data = tracker.reload_data
        self.runs = 0

        def counted(*args, **kwargs):
            self.runs += 1
            return reload_data(*args, **kwargs)
        tracker.reload_data = counted

    def _click(self, key):
        """Clicks the button, and checks that it cost one run."""
        self.runs = 0
        self.app.button(key=key).click().run()
        self._no_exception()
        self.assertEqual(self.runs, 1, '%s cost %d runs' % (key, self.runs))

    def _no_exception(self):
        self.assertFalse(self.app.exception, [e.value for e in self.app.exception])

    def _tasks(self, project):
        return TimeTracker('data.json', op_outbox=NoOutbox()).list_tasks(
            main_project_name=project, status_filter='all')


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestTheTodayList(_App, unittest.TestCase):

    def setUp(self):
        super().setUp()
        self.tracker.add_main_project('Alpha')
        for name in ('One', 'Two'):
            self.tracker.add_task('Alpha', name)
            self.tracker.update_task('Alpha', name, today=True)
        self.ids = {t['task_name']: t['id'] for t in self._tasks('Alpha')}

    def test_start(self):
        self._open()
        self._click('start_today_task_Alpha_One_%d_0' % self.ids['One'])
        self.assertEqual(self.app.session_state['menu'], 'today_view')
        work = TimeTracker('data.json', op_outbox=NoOutbox()).get_current_work()
        self.assertEqual((work['task_name'], work['id']), ('One', self.ids['One']))
        # Drawn in the same run: the row's ▶ is disabled now.
        self.assertTrue(self.app.button(key='start_today_task_Alpha_One_%d_0' % self.ids['One']).disabled)

    def test_done(self):
        self._open()
        self._click('done_today_task_Alpha_Two_%d_1' % self.ids['Two'])
        statuses = {t['task_name']: t['status'] for t in self._tasks('Alpha')}
        self.assertEqual(statuses, {'One': 'open', 'Two': 'done'})
        self.assertTrue(self.app.button(key='done_today_task_Alpha_Two_%d_1' % self.ids['Two']).disabled)

    def test_edit(self):
        self._open()
        self._click('edit_today_task_Alpha_Two_%d_1' % self.ids['Two'])
        self.assertEqual(self.app.session_state['menu'], 'edit_task_form')
        context = self.app.session_state['context']
        self.assertEqual((context['selected_main'], context['selected_task'],
                          context['selected_task_id'], context['return_to']),
                         ('Alpha', 'Two', self.ids['Two'], 'today_view'))
        self.assertIn('Two', [t.value for t in self.app.text_input])

    def test_the_buttons_beside_the_current_work(self):
        self.tracker.start_work('Alpha', task_id=self.ids['One'])
        self._open()
        self._click('main_info_button')
        self.assertEqual(self.app.session_state['menu'], 'show_current_work')
        self.assertEqual(self.app.session_state['context']['return_to'], 'today_view')

        self._open()
        self._click('main_edit_button')
        self.assertEqual(self.app.session_state['menu'], 'edit_task_form')
        self.assertEqual(self.app.session_state['context']['selected_task_id'], self.ids['One'])

        self._open()
        self._click('main_done_button')
        self.assertEqual({t['task_name']: t['status'] for t in self._tasks('Alpha')},
                         {'One': 'done', 'Two': 'open'})

    def test_done_takes_the_recurrence_from_the_file(self):
        """
        The buttons used to pass on the recurrence the row was drawn with, and
        a frequency changed since by another process went back to the old one.
        """
        today = date.today()
        self.tracker.update_task('Alpha', 'One', recurring=True, frequency='weekly',
                                 due_date=today.isoformat(), task_id=self.ids['One'])
        self._open()
        TimeTracker('data.json', op_outbox=NoOutbox()).update_task(
            'Alpha', 'One', frequency='daily', task_id=self.ids['One'])
        self._click('done_today_task_Alpha_One_%d_0' % self.ids['One'])
        tasks = [t for t in self._tasks('Alpha') if t['task_name'] == 'One']
        self.assertEqual(sorted(t['status'] for t in tasks), ['done', 'open'])
        following = next(t for t in tasks if t['status'] == 'open')
        self.assertEqual(following['frequency'], 'daily')
        self.assertEqual(following['due_date'], (today + timedelta(days=1)).isoformat())

    def test_a_change_that_cannot_be_saved_is_reported_not_raised(self):
        """An exception in a callback would take the place of the whole page."""
        self._open()
        tracker = self.app.session_state['tracker']
        with mock.patch.object(tracker, 'start_work', side_effect=LockTimeout('the file is busy')), \
                mock.patch.object(tracker, 'update_task', side_effect=OSError('the disk is full')):
            self._click('start_today_task_Alpha_One_%d_0' % self.ids['One'])
            self.assertIn(BUSY,
                          [e.value for e in self.app.error])
            self._click('done_today_task_Alpha_Two_%d_1' % self.ids['Two'])
            self.assertIn('The change could not be saved: the disk is full',
                          [e.value for e in self.app.error])
        self.assertEqual({t['status'] for t in self._tasks('Alpha')}, {'open'})

    def test_the_count_sees_a_click_that_still_reruns(self):
        """
        Guards the count the tests above rest on: a row of Planning still
        acts and then calls st.rerun(), and that is two runs.
        """
        self.tracker.update_task('Alpha', 'One', due_date=date.today().isoformat())
        self._open('task_planning')
        button = [b for b in self.app.button if b.key and b.key.startswith('start_task_planning_')][0]
        self.runs = 0
        button.click().run()
        self._no_exception()
        self.assertEqual(self.runs, 2)

    def test_the_priority_field_costs_one_run_too(self):
        """Since issue #651 it stores by its on_change callback, and ends no run."""
        self._open()
        field = [n for n in self.app.number_input if n.key.startswith('today_priority_')][0]
        self.runs = 0
        field.set_value(3).run()
        self._no_exception()
        self.assertEqual(self.runs, 1)
        self.assertEqual([t.get('priority', 0) for t in self._tasks('Alpha')
                          if t['task_name'] == 'One'], [3])


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestTheToolbar(_App, unittest.TestCase):

    TARGETS = {
        'pop_new_proj': 'add_main_project', 'pop_new_task': 'add_task',
        'pop_mgmt_add_proj': 'add_main_project', 'pop_mgmt_list_proj': 'list_main_projects',
        'pop_mgmt_rename_proj': 'rename_main_project', 'pop_mgmt_close_proj': 'close_main_project',
        'pop_mgmt_reopen_proj': 'reopen_main_project', 'pop_mgmt_del_proj': 'delete_main_project',
        'pop_mgmt_list_inact_proj': 'list_inactive_main', 'pop_mgmt_demote_proj': 'demote_main_project',
        'pop_mgmt_list_comp_proj': 'list_completed_main',
        'pop_t_mgmt_add': 'add_task', 'pop_t_mgmt_list': 'list_tasks', 'pop_t_mgmt_rename': 'rename_task',
        'pop_t_mgmt_close': 'close_task', 'pop_t_mgmt_reopen': 'reopen_task', 'pop_t_mgmt_del': 'delete_task',
        'pop_t_mgmt_move': 'move_task', 'pop_t_mgmt_list_inact': 'list_inactive_tasks',
        'pop_t_mgmt_list_closed': 'list_closed_tasks', 'pop_task_mgmt_edit_task': 'edit_task',
        'pop_t_mgmt_del_all': 'delete_all_closed_tasks', 'pop_t_mgmt_promote': 'promote_task_to_project',
        'toolbar_email_btn': 'email_assignment', 'toolbar_start_btn': 'start_work',
        'pop_report_spec': 'report_specific_day', 'pop_report_range': 'report_date_range',
        'pop_report_det_task': 'report_detailed_task', 'pop_report_det_proj': 'report_detailed_main',
        'pop_report_det_daily': 'report_detailed_daily', 'toolbar_settings_btn': 'settings',
    }

    def setUp(self):
        super().setUp()
        self.tracker.add_main_project('Alpha')
        self.tracker.add_task('Alpha', 'One')

    def test_every_button_that_opens_a_screen(self):
        self.assertEqual(len(self.TARGETS), 31)
        for key, menu in self.TARGETS.items():
            with self.subTest(key=key):
                # Not the home tab, so that the return can be told from the default.
                self._open('calendar', email_fetched=True)
                self._click(key)
                self.assertEqual(self.app.session_state['menu'], menu)
                self.assertEqual(self.app.session_state['context']['return_to'], 'calendar')

    def test_stop(self):
        self.tracker.start_work('Alpha', task_name='One')
        self._open()
        self._click('toolbar_stop_btn')
        self.assertIsNone(TimeTracker('data.json', op_outbox=NoOutbox()).get_current_work())
        self.assertIn('Work session stopped successfully.', [s.value for s in self.app.success])
        self.assertTrue(self.app.button(key='toolbar_stop_btn').disabled)

    def test_stop_reports_what_it_could_not_save(self):
        self.tracker.start_work('Alpha', task_name='One')
        self._open()
        with mock.patch.object(self.app.session_state['tracker'], 'stop_work',
                               side_effect=LockTimeout('the file is busy')):
            self._click('toolbar_stop_btn')
        self.assertIn(BUSY,
                      [e.value for e in self.app.error])

    def test_the_daily_report(self):
        self._open('task_planning')
        self._click('pop_report_today')
        self.assertEqual(self.app.session_state['menu'], 'view_report')
        context = self.app.session_state['context']
        self.assertEqual(context['return_to'], 'task_planning')
        self.assertTrue(context['report'])


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestEveryBackAndCancelButton(_App, unittest.TestCase):
    """
    Each screen is opened with four sets of data - none, a project with no
    tasks, a project with one task, and one of each kind - and the Back and
    Cancel buttons drawn are clicked. Between them they draw every one of
    those buttons.
    """

    # Not left with Back or Cancel: the working screen's tabs.
    WORK = ('today_view', 'task_planning', 'calendar')

    def _menus(self):
        tree = _tree()
        for node in tree.body:
            if (isinstance(node, ast.Assign)
                    and any(getattr(t, 'id', None) == 'menu_map' for t in node.targets)):
                return [k.value for k in node.value.keys if k.value not in self.WORK]
        raise AssertionError('menu_map is not a plain dict any more')

    KINDS = ('none', 'empty project', 'one task', 'full')

    def _fill(self, kind):
        if kind == 'none':
            return {}
        self.tracker.add_main_project('Alpha')
        if kind == 'empty project':
            return {'selected_main': 'Alpha'}
        if kind == 'one task':
            # No other project to move it to.
            self.tracker.add_task('Alpha', 'One')
            return {'selected_main': 'Alpha', 'selected_task': 'One',
                    'selected_task_id': self._tasks('Alpha')[0]['id']}
        self.tracker.add_main_project('Beta')
        self.tracker.add_main_project('Gamma')
        for name in ('One', 'Two', 'Old'):
            self.tracker.add_task('Alpha', name)
        self.tracker.add_task('Beta', 'Three')
        self.tracker.close_task('Alpha', 'Old')
        self.tracker.close_main_project('Gamma')
        self.tracker.start_work('Alpha', task_name='One')
        self.tracker.stop_work()
        one = next(t for t in self._tasks('Alpha') if t['task_name'] == 'One')
        return {'selected_main': 'Alpha', 'selected_task': 'One', 'selected_task_id': one['id']}

    def _context(self, selection):
        context = {'return_to': RETURN_TO, 'report': 'The report.'}
        context.update(selection)
        return context

    def test_each_lands_where_it_says_in_one_run(self):
        """
        Each button once, with the first set of data that draws it: a screen
        is opened again only for a button it draws that has not been
        clicked yet.
        """
        targets = _back_and_cancel_targets()
        clicked = set()
        for kind in self.KINDS:
            if os.path.exists('data.json'):
                os.remove('data.json')
            self.tracker = TimeTracker('data.json', op_outbox=NoOutbox())
            selection = self._fill(kind)
            for menu in self._menus():
                self._open(menu, context=self._context(selection), email_fetched=True)
                drawn = [b.key for b in self.app.button if b.key in targets and b.key not in clicked]
                for number, key in enumerate(drawn):
                    with self.subTest(data=kind, menu=menu, button=key):
                        if number:
                            self._open(menu, context=self._context(selection), email_fetched=True)
                        self._click(key)
                        self.assertEqual(self.app.session_state['menu'], targets[key])
                        clicked.add(key)
        self.assertEqual(sorted(set(targets) - clicked), [], 'never drawn, so never clicked')

    def test_cancel_on_a_task_form_forgets_what_it_held(self):
        self.tracker.add_main_project('Alpha')
        self.tracker.add_task('Alpha', 'One')
        one = self._tasks('Alpha')[0]
        self._open('edit_task_form', context=self._context(
            {'selected_main': 'Alpha', 'selected_task': 'One', 'selected_task_id': one['id']}))
        self.assertIn('edit_task__for', self.app.session_state)
        self._click('edit_task_form_cancel')
        self.assertEqual(self.app.session_state['menu'], RETURN_TO)
        self.assertEqual(self.app.session_state['context'], {})
        self.assertNotIn('edit_task__for', self.app.session_state)

    def test_back_from_the_mails_fetches_them_again_next_time(self):
        self._open('email_assignment', context=self._context({}), email_fetched=True,
                   email_task_total=3)
        self._click('email_assignment_back')
        self.assertNotIn('email_fetched', self.app.session_state)
        self.assertNotIn('email_task_total', self.app.session_state)


if __name__ == '__main__':
    unittest.main()
