"""
Adding a task and editing one, run rather than read (issue #637).

The two forms had grown apart: different labels for the same fields, the
dates side by side in one and below each other in the other, a button to
clear a date in only one, the flags in rows of different widths, and a check
for an empty name in only one. They now draw the same fields with
render_task_fields(), and these tests hold them to it - and to what each does
with what is typed into it.

They also cover what the edit form got wrong on its own: its two dates were
kept in keys of their own that nothing cleared when the form was left by any
other way than Cancel, so the next task opened showed the last one's dates,
and saving wrote them into it.

Driven with Streamlit's AppTest, against a data file of their own in a
directory of their own. TC_CONFIG_DIR points into that directory too - the
synchronisation state belongs to the installed application - and the update
check, which would ask GitHub, is kept from importing.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
VIEW = os.path.join(REPO_ROOT, 'sl', 'SL_Menu.py')
sys.path.append(REPO_ROOT)

from tests.streamlit_support import importing_streamlit, streamlit_installed

# None where streamlit is not installed, and only there (issue #669).
AppTest = None
if streamlit_installed():
    with importing_streamlit():
        from streamlit.testing.v1 import AppTest

from tt.TimeTracker import TimeTracker

TODAY = date.today()
LATER = TODAY + timedelta(days=30)
EARLIER = TODAY + timedelta(days=10)


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TaskFormTestCase(unittest.TestCase):

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix='tc-task-forms-')
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.scratch)
        for patcher in (mock.patch.dict(os.environ, {'TC_CONFIG_DIR': os.path.join(self.scratch, 'sync')}),
                        mock.patch.dict(sys.modules, {'update': None})):
            patcher.start()
            self.addCleanup(patcher.stop)

        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump({'language': 'en', 'data_file': 'data.json',
                       'mcp_server_enabled': False}, handle)
        # i18n settles on a language when it is first imported, from the
        # config.json of whatever directory that happens in - the developer's
        # own, German one, say. Imported afresh here instead, from the one
        # above; sys.modules is put back as it was afterwards.
        sys.modules.pop('i18n', None)
        tracker = TimeTracker('data.json', op_outbox=None)
        tracker.add_main_project('Work')
        tracker.add_task('Work', 'Alpha', due_date=LATER.isoformat(), start_date=EARLIER.isoformat(),
                         today=True, note='Alpha note', recurring=True, frequency='weekly',
                         userdefined_days=3, priority=7)
        tracker.add_task('Work', 'Beta', due_date='2031-02-02', note='Beta note')
        self.ids = {task['task_name']: task['id'] for task in tracker.list_tasks('Work')}
        self.app = AppTest.from_file(VIEW, default_timeout=20)

    # --- driving the app ---------------------------------------------------

    def _run(self):
        self.app.run()
        self.assertFalse(self.app.exception, [e.value for e in self.app.exception])

    def open_add(self, project='Work'):
        self.app.session_state['context'] = {'selected_main': project, 'return_to': 'task_mgmt'}
        self.app.session_state['menu'] = 'add_task_form'
        self._run()

    def open_edit(self, name):
        self.app.session_state['context'] = {'selected_main': 'Work', 'selected_task': name,
                                             'selected_task_id': self.ids[name],
                                             'return_to': 'task_mgmt'}
        self.app.session_state['menu'] = 'edit_task_form'
        self._run()

    def leave_by_the_toolbar(self):
        self.app.session_state['menu'] = 'today_view'
        self._run()

    def click(self, label=None, key=None):
        if key:
            self.app.button(key=key).click()
        else:
            [button] = [b for b in self.app.button if b.label == label]
            button.click()
        self._run()

    def field(self, kind, name, widget):
        return getattr(self.app, widget)(key='%s_task_%s' % (kind, name))

    def stored(self, name=None):
        with open('data.json', encoding='utf-8') as handle:
            tasks = {t['task_name']: t for p in json.load(handle)['projects'] for t in p['tasks']}
        return tasks if name is None else tasks.get(name)

    def change_elsewhere(self, name, **fields):
        """A change made while the form is open - the MCP server, the other machine, another tab."""
        TimeTracker('data.json', op_outbox=None).update_task('Work', name, task_id=self.ids[name], **fields)

    def patch_stored(self, name, **fields):
        """Writes values into the data file as they are, whatever they are."""
        with open('data.json', encoding='utf-8') as handle:
            data = json.load(handle)
        for task in data['projects'][0]['tasks']:
            if task['task_name'] == name:
                task.update(fields)
        with open('data.json', 'w', encoding='utf-8') as handle:
            json.dump(data, handle)

    def errors(self):
        return [element.value for element in self.app.error]

    def labels(self):
        """The task fields the form shows, with their labels, grouped by kind of widget."""
        shown = []
        for widget in ('text_input', 'date_input', 'checkbox', 'number_input', 'selectbox', 'text_area'):
            for element in getattr(self.app, widget):
                key = element.key or ''
                if '_task_' in key and not key.endswith('__for'):
                    shown.append((key.split('_task_', 1)[1], element.label))
        return shown


class TestTheTwoFormsAreTheSame(TaskFormTestCase):

    def test_the_same_fields_with_the_same_labels(self):
        """
        What differs is what has to: only an existing task can be done, and
        only an existing task is given a choice of project - a new one goes
        to the project picked before the form opens (issue #674).
        """
        self.open_add()
        adding = self.labels()
        self.leave_by_the_toolbar()
        self.open_edit('Alpha')
        editing = self.labels()
        own = ('done', 'project')
        self.assertEqual([field for field in editing if field[0] not in own], adding)
        self.assertEqual([field for field in editing if field[0] in own],
                         [('done', 'Done'), ('project', 'Project')])
        self.assertEqual([label for _field, label in adding],
                         ['Task Name', 'Start Date', 'Due Date', 'Today', 'Recurring',
                          'Priority', 'Days', 'Frequency', 'Notes (Markdown)'])

    def test_both_have_a_clear_button_for_each_date(self):
        for opening, kind in ((self.open_add, 'new'), (lambda: self.open_edit('Alpha'), 'edit')):
            with self.subTest(kind=kind):
                opening()
                for which in ('start_date', 'due_date'):
                    self.app.button(key='%s_clear_%s_btn' % (kind, which))
                self.leave_by_the_toolbar()


class TestAddingATask(TaskFormTestCase):

    def test_every_field_is_saved(self):
        self.open_add()
        self.field('new', 'name', 'text_input').input('Gamma')
        self.field('new', 'start_date', 'date_input').set_value(EARLIER)
        self.field('new', 'due_date', 'date_input').set_value(LATER)
        self.field('new', 'today', 'checkbox').check()
        self.field('new', 'recurring', 'checkbox').check()
        self._run()
        self.field('new', 'frequency', 'selectbox').set_value('userdefined')
        self._run()
        self.field('new', 'userdefined_days', 'number_input').set_value(4)
        self.field('new', 'priority', 'number_input').set_value(5)
        self.field('new', 'note', 'text_area').input('Gamma note')
        self.click('Add Task')
        task = self.stored('Gamma')
        self.assertEqual((task['start_date'], task['due_date'], task['today'], task['recurring'],
                          task['frequency'], task['userdefined_days'], task['priority'], task['note']),
                         (EARLIER.isoformat(), LATER.isoformat(), True, True,
                          'userdefined', 4, 5, 'Gamma note'))

    def test_it_starts_due_today_and_otherwise_empty(self):
        # Read around the run, not at import: a test run may cross midnight.
        before = date.today()
        self.open_add()
        self.assertIn(self.field('new', 'due_date', 'date_input').value, {before, date.today()})
        shown = {name: self.field('new', name, widget).value for name, widget in (
            ('name', 'text_input'), ('start_date', 'date_input'), ('today', 'checkbox'),
            ('recurring', 'checkbox'), ('priority', 'number_input'),
            ('userdefined_days', 'number_input'), ('frequency', 'selectbox'), ('note', 'text_area'))}
        self.assertEqual(shown, {'name': '', 'start_date': None, 'today': False, 'recurring': False,
                                 'priority': 0, 'userdefined_days': 1, 'frequency': 'daily',
                                 'note': ''})

    def test_a_cleared_due_date_is_saved_as_none(self):
        self.open_add()
        self.field('new', 'name', 'text_input').input('Gamma')
        self.click(key='new_clear_due_date_btn')
        self.assertIsNone(self.field('new', 'due_date', 'date_input').value)
        self.click('Add Task')
        self.assertIsNone(self.stored('Gamma')['due_date'])

    def test_a_name_is_required(self):
        for name in ('', '   '):
            with self.subTest(name=repr(name)):
                self.open_add()
                self.field('new', 'name', 'text_input').input(name)
                self.click('Add Task')
                self.assertIn('Please enter a name.', self.errors())
                self.assertEqual(sorted(self.stored()), ['Alpha', 'Beta'])
                self.click('Cancel')

    def test_dates_out_of_order_are_refused(self):
        self.open_add()
        self.field('new', 'name', 'text_input').input('Gamma')
        self.field('new', 'start_date', 'date_input').set_value(LATER)
        self.field('new', 'due_date', 'date_input').set_value(EARLIER)
        self.click('Add Task')
        self.assertIn('The start date cannot be after the due date.', self.errors())
        self.assertIsNone(self.stored('Gamma'))

    def test_a_recurring_task_needs_a_due_date(self):
        self.open_add()
        self.field('new', 'name', 'text_input').input('Gamma')
        self.field('new', 'recurring', 'checkbox').check()
        self.click(key='new_clear_due_date_btn')
        self.click('Add Task')
        self.assertIn('A due date is required for recurring tasks.', self.errors())
        self.assertIsNone(self.stored('Gamma'))

    def test_a_form_left_unsaved_starts_empty_next_time(self):
        self.open_add()
        self.field('new', 'name', 'text_input').input('Half typed')
        self._run()
        self.leave_by_the_toolbar()
        self.open_add()
        self.assertEqual(self.field('new', 'name', 'text_input').value, '')

    def test_and_so_does_one_after_a_task_was_added(self):
        self.open_add()
        self.field('new', 'name', 'text_input').input('Gamma')
        self.field('new', 'note', 'text_area').input('Gamma note')
        self.click('Add Task')
        self.open_add()
        self.assertEqual(self.field('new', 'name', 'text_input').value, '')
        self.assertEqual(self.field('new', 'note', 'text_area').value, '')


class TestEditingATask(TaskFormTestCase):

    def test_it_shows_the_task_as_it_is_stored(self):
        self.open_edit('Alpha')
        shown = {name: self.field('edit', name, widget).value for name, widget in (
            ('name', 'text_input'), ('start_date', 'date_input'), ('due_date', 'date_input'),
            ('today', 'checkbox'), ('done', 'checkbox'), ('recurring', 'checkbox'),
            ('frequency', 'selectbox'), ('userdefined_days', 'number_input'),
            ('priority', 'number_input'), ('note', 'text_area'))}
        self.assertEqual(shown, {'name': 'Alpha', 'start_date': EARLIER, 'due_date': LATER,
                                 'today': True, 'done': False, 'recurring': True,
                                 'frequency': 'weekly', 'userdefined_days': 3, 'priority': 7,
                                 'note': 'Alpha note'})

    def test_changes_are_saved(self):
        self.open_edit('Beta')
        self.field('edit', 'name', 'text_input').input('Beta renamed')
        self.field('edit', 'done', 'checkbox').check()
        self.field('edit', 'priority', 'number_input').set_value(2)
        self.field('edit', 'note', 'text_area').input('Changed')
        self.click('Save Changes')
        task = self.stored('Beta renamed')
        self.assertEqual((task['status'], task['priority'], task['note']), ('done', 2, 'Changed'))

    def test_both_dates_can_be_cleared(self):
        self.open_edit('Alpha')
        self.field('edit', 'recurring', 'checkbox').uncheck()
        self.click(key='edit_clear_start_date_btn')
        self.click(key='edit_clear_due_date_btn')
        self.click('Save Changes')
        task = self.stored('Alpha')
        self.assertEqual((task['start_date'], task['due_date']), (None, None))

    def test_an_emptied_name_is_refused_rather_than_ignored(self):
        """update_task() keeps the old name when given none - silently, before."""
        self.open_edit('Beta')
        self.field('edit', 'name', 'text_input').input('')
        self.field('edit', 'note', 'text_area').input('Not saved')
        self.click('Save Changes')
        self.assertIn('Please enter a name.', self.errors())
        self.assertEqual(self.stored('Beta')['note'], 'Beta note')

    def test_the_next_task_does_not_show_the_last_one_s_dates(self):
        """Left by the toolbar rather than by Cancel - the bug."""
        self.open_edit('Alpha')
        self.leave_by_the_toolbar()
        self.open_edit('Beta')
        self.assertEqual(self.field('edit', 'due_date', 'date_input').value, date(2031, 2, 2))
        self.assertIsNone(self.field('edit', 'start_date', 'date_input').value)
        self.click('Save Changes')
        self.assertEqual(self.stored('Beta')['due_date'], '2031-02-02')
        self.assertIsNone(self.stored('Beta')['start_date'])

    def test_nor_after_a_cancel(self):
        self.open_edit('Alpha')
        self.click('Cancel')
        self.open_edit('Beta')
        self.assertEqual(self.field('edit', 'name', 'text_input').value, 'Beta')
        self.assertEqual(self.field('edit', 'priority', 'number_input').value, 0)

    def test_unsaved_changes_are_not_carried_back_into_the_same_task(self):
        self.open_edit('Beta')
        self.field('edit', 'priority', 'number_input').set_value(9)
        self._run()
        self.leave_by_the_toolbar()
        self.open_edit('Beta')
        self.assertEqual(self.field('edit', 'priority', 'number_input').value, 0)

    def test_values_the_form_cannot_show_do_not_break_it(self):
        with open('data.json', encoding='utf-8') as handle:
            data = json.load(handle)
        for task in data['projects'][0]['tasks']:
            if task['task_name'] == 'Beta':
                task.update(priority=None, userdefined_days='often', frequency='hourly',
                            note=None, due_date='not a date')
        with open('data.json', 'w', encoding='utf-8') as handle:
            json.dump(data, handle)
        self.open_edit('Beta')
        self.assertEqual(self.field('edit', 'priority', 'number_input').value, 0)
        self.assertEqual(self.field('edit', 'frequency', 'selectbox').value, 'daily')


class TestTheFieldsThemselves(TaskFormTestCase):

    def test_each_clear_button_is_styled_as_an_icon(self):
        """Without its selectors a clear button is drawn as a full-width button."""
        with open(VIEW, encoding='utf-8') as handle:
            source = handle.read()
        for kind in ('new', 'edit'):
            for which in ('start_date', 'due_date'):
                key = '%s_clear_%s_btn' % (kind, which)
                with self.subTest(key=key):
                    self.assertIn('[class*="st-key-%s"] button' % key, source)

    def test_the_frequencies_offered(self):
        self.open_add()
        self.assertEqual(self.field('new', 'frequency', 'selectbox').options,
                         ['daily', 'on all business days', 'weekly', 'monthly', 'userdefined'])

    def speak(self, language):
        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump({'language': language, 'data_file': 'data.json', 'mcp_server_enabled': False}, handle)
        sys.modules.pop('i18n', None)

    def test_and_in_the_interface_s_language(self):
        self.speak('de')
        self.open_add()
        self.assertEqual(self.field('new', 'frequency', 'selectbox').options,
                         ['täglich', 'an allen Geschäftstagen', 'wöchentlich', 'monatlich',
                          'benutzerdefiniert'])

    def test_and_in_french(self):
        """Where the last of them and both labels were the texts of other messages (issue #678)."""
        self.speak('fr')
        for kind, open_form in (('new', self.open_add), ('edit', lambda: self.open_edit('Alpha'))):
            with self.subTest(form=kind):
                open_form()
                self.assertEqual(self.field(kind, 'frequency', 'selectbox').options,
                                 ['quotidien', 'tous les jours ouvrables', 'hebdomadaire', 'mensuel',
                                  'personnalisé'])
                self.assertEqual(self.field(kind, 'userdefined_days', 'number_input').label, 'Jours')
                self.assertEqual(self.field(kind, 'note', 'text_area').label, 'Notes (Markdown)')

    def test_what_is_disabled_when(self):
        self.open_add()
        frequency = lambda: self.field('new', 'frequency', 'selectbox')
        days = lambda: self.field('new', 'userdefined_days', 'number_input')
        self.assertEqual((frequency().disabled, days().disabled), (True, True))
        self.field('new', 'recurring', 'checkbox').check()
        self._run()
        self.assertEqual((frequency().disabled, days().disabled), (False, True))
        frequency().set_value('userdefined')
        self._run()
        self.assertEqual((frequency().disabled, days().disabled), (False, False))
        self.field('new', 'recurring', 'checkbox').uncheck()
        self._run()
        self.assertEqual((frequency().disabled, days().disabled), (True, True))

    def test_the_bounds(self):
        self.open_add()
        priority = self.field('new', 'priority', 'number_input')
        days = self.field('new', 'userdefined_days', 'number_input')
        self.assertEqual((priority.min, priority.max, days.min), (0, 9, 1))

    def test_the_rows(self):
        """Both dates and their buttons in one row; Done in a column of its own."""
        self.open_edit('Alpha')
        weights = [round(column.weight * 12, 3) for column in self.app.columns]
        self.assertIn([5, 1, 5, 1], [weights[i:i + 4] for i in range(len(weights))])
        holding_done = [[getattr(child, 'key', None) for child in column.children.values()]
                        for column in self.app.columns
                        if 'edit_task_done' in [getattr(child, 'key', None)
                                                for child in column.children.values()]]
        self.assertEqual(len(holding_done), 1)
        self.assertNotIn('edit_task_priority', holding_done[0])

    def test_the_markdown_editor_is_given_each_form_s_field(self):
        for opening, key in ((self.open_add, 'new_task_note'),
                             (lambda: self.open_edit('Alpha'), 'edit_task_note')):
            with self.subTest(key=key):
                opening()
                frames = [element.proto.srcdoc for element in self.app.get('iframe')]
                self.assertTrue(any(key in frame for frame in frames))
                self.leave_by_the_toolbar()


class TestTheChecks(TaskFormTestCase):

    def test_a_start_on_the_due_date_is_fine(self):
        self.open_add()
        self.field('new', 'name', 'text_input').input('Gamma')
        self.field('new', 'start_date', 'date_input').set_value(LATER)
        self.field('new', 'due_date', 'date_input').set_value(LATER)
        self.click('Add Task')
        self.assertEqual(self.stored('Gamma')['start_date'], LATER.isoformat())

    def test_a_start_without_a_due_date_is_fine(self):
        """It becomes the due date as well - see TimeTracker._anchor_start_date()."""
        self.open_add()
        self.field('new', 'name', 'text_input').input('Gamma')
        self.field('new', 'start_date', 'date_input').set_value(EARLIER)
        self.click(key='new_clear_due_date_btn')
        self.click('Add Task')
        self.assertEqual(self.stored('Gamma')['start_date'], EARLIER.isoformat())

    def test_a_recurring_task_is_judged_by_its_due_date(self):
        self.open_add()
        self.field('new', 'name', 'text_input').input('Gamma')
        self.field('new', 'recurring', 'checkbox').check()
        self.field('new', 'start_date', 'date_input').set_value(EARLIER)
        self.click(key='new_clear_due_date_btn')
        self.click('Add Task')
        self.assertIn('A due date is required for recurring tasks.', self.errors())
        self.click(key='new_clear_start_date_btn')
        self.field('new', 'due_date', 'date_input').set_value(LATER)
        self.click('Add Task')
        self.assertTrue(self.stored('Gamma')['recurring'])

    def test_the_dates_are_marked_red(self):
        self.open_add()
        self.field('new', 'start_date', 'date_input').set_value(LATER)
        self.field('new', 'due_date', 'date_input').set_value(EARLIER)
        self._run()
        self.assertTrue(any('stDateInput' in element.value and 'border' in element.value
                            for element in self.app.markdown))

    def test_editing_is_held_to_the_same_checks(self):
        self.open_edit('Beta')
        self.field('edit', 'start_date', 'date_input').set_value(date(2032, 1, 1))
        self.field('edit', 'note', 'text_area').input('Not saved')
        self.click('Save Changes')
        self.assertIn('The start date cannot be after the due date.', self.errors())
        self.assertEqual(self.stored('Beta')['note'], 'Beta note')
        self.click(key='edit_clear_start_date_btn')
        self.field('edit', 'name', 'text_input').input('   ')
        self.click('Save Changes')
        self.assertIn('Please enter a name.', self.errors())
        self.assertIn('Beta', self.stored())

    def test_a_project_that_went_while_the_form_was_open(self):
        """The add form said nothing at all; the edit form already reported its failures."""
        self.open_add()
        self.field('new', 'name', 'text_input').input('Gamma')
        TimeTracker('data.json', op_outbox=None).rename_main_project('Work', 'Renamed')
        self.click('Add Task')
        self.assertIn("Main project 'Work' not found.", self.errors())


class TestWhereEachFormLeadsBack(TaskFormTestCase):

    FIELDS = ('project', 'name', 'start_date', 'due_date', 'today', 'done', 'recurring', 'frequency',
              'userdefined_days', 'priority', 'note')

    def _form_keys_left(self, kind):
        """The form's fields, what they last saw stored, and what it was opened for."""
        names = (['%s_task_%s' % (kind, field) for field in self.FIELDS]
                 + ['%s_task_%s__seen' % (kind, field) for field in self.FIELDS]
                 + ['%s_task__for' % kind])
        return [name for name in names if name in self.app.session_state]

    def _open(self, menu, name=None):
        context = {'selected_main': 'Work', 'return_to': 'today_view'}
        if name:
            context.update(selected_task=name, selected_task_id=self.ids[name])
        self.app.session_state['context'] = context
        self.app.session_state['menu'] = menu
        self._run()

    def test_saving_or_cancelling_goes_back_and_forgets_the_form(self):
        for menu, kind, name, button in (('add_task_form', 'new', None, 'Add Task'),
                                         ('add_task_form', 'new', None, 'Cancel'),
                                         ('edit_task_form', 'edit', 'Beta', 'Save Changes'),
                                         ('edit_task_form', 'edit', 'Beta', 'Cancel')):
            with self.subTest(form=kind, button=button):
                # A session of its own each time: AppTest keeps the nodes of
                # widgets whose keys were deleted, and trips over them.
                self.app = AppTest.from_file(VIEW, default_timeout=20)
                self._open(menu, name)
                if kind == 'new':
                    self.field('new', 'name', 'text_input').input('Gamma %s' % button)
                self.click(button)
                self.assertEqual(self.app.session_state['menu'], 'today_view')
                self.assertEqual(self.app.session_state['context'], {})
                self.assertEqual(self._form_keys_left(kind), [])


class TestEditingWhatIsStored(TaskFormTestCase):

    def test_every_field_is_saved_when_editing(self):
        self.open_edit('Beta')
        self.field('edit', 'start_date', 'date_input').set_value(EARLIER)
        self.field('edit', 'due_date', 'date_input').set_value(LATER)
        self.field('edit', 'today', 'checkbox').check()
        self.field('edit', 'recurring', 'checkbox').check()
        self._run()
        self.field('edit', 'frequency', 'selectbox').set_value('userdefined')
        self._run()
        self.field('edit', 'userdefined_days', 'number_input').set_value(4)
        self.click('Save Changes')
        task = self.stored('Beta')
        self.assertEqual((task['start_date'], task['due_date'], task['today'], task['recurring'],
                          task['frequency'], task['userdefined_days']),
                         (EARLIER.isoformat(), LATER.isoformat(), True, True, 'userdefined', 4))

    def test_what_was_not_touched_is_saved_as_it_was(self):
        before = self.stored('Alpha')
        self.open_edit('Alpha')
        self.field('edit', 'today', 'checkbox').uncheck()
        self.field('edit', 'recurring', 'checkbox').uncheck()
        self.click('Save Changes')
        after = self.stored('Alpha')
        for field in ('start_date', 'due_date', 'frequency', 'userdefined_days', 'priority', 'note'):
            with self.subTest(field=field):
                self.assertEqual(after[field], before[field])
        self.assertEqual((after['today'], after['recurring']), (False, False))

    def test_a_done_task_stays_done(self):
        self.patch_stored('Beta', status='done')
        self.open_edit('Beta')
        self.assertTrue(self.field('edit', 'done', 'checkbox').value)
        self.field('edit', 'priority', 'number_input').set_value(3)
        self.click('Save Changes')
        self.assertEqual((self.stored('Beta')['status'], self.stored('Beta')['priority']), ('done', 3))

    def test_every_frequency_survives_a_save(self):
        self.patch_stored('Alpha', frequency='on all business days')
        self.open_edit('Alpha')
        self.assertEqual(self.field('edit', 'frequency', 'selectbox').value, 'on all business days')
        self.click('Save Changes')
        self.assertEqual(self.stored('Alpha')['frequency'], 'on all business days')

    def test_numbers_are_shown_within_what_the_fields_take(self):
        self.patch_stored('Beta', priority=12, userdefined_days=400, recurring=True,
                          frequency='userdefined', due_date=20310202)
        self.open_edit('Beta')
        self.assertEqual(self.field('edit', 'priority', 'number_input').value, 9)
        self.assertEqual(self.field('edit', 'userdefined_days', 'number_input').value, 400)
        self.assertIsNone(self.field('edit', 'due_date', 'date_input').value)

    def test_the_task_opened_is_the_one_edited_when_two_share_a_name(self):
        tracker = TimeTracker('data.json', op_outbox=None)
        tracker.add_task('Work', 'Beta', note='second Beta')
        second = [t['id'] for t in tracker.list_tasks('Work')
                  if t['task_name'] == 'Beta' and t['id'] != self.ids['Beta']][0]
        self.app.session_state['context'] = {'selected_main': 'Work', 'selected_task': 'Beta',
                                             'selected_task_id': second, 'return_to': 'task_mgmt'}
        self.app.session_state['menu'] = 'edit_task_form'
        self._run()
        self.assertEqual(self.field('edit', 'note', 'text_area').value, 'second Beta')
        self.field('edit', 'priority', 'number_input').set_value(6)
        self.click('Save Changes')
        with open('data.json', encoding='utf-8') as handle:
            tasks = [t for p in json.load(handle)['projects'] for t in p['tasks'] if t['task_name'] == 'Beta']
        self.assertEqual({t['id']: t['priority'] for t in tasks}, {self.ids['Beta']: 0, second: 6})

    def test_switching_straight_to_another_task_starts_from_that_one(self):
        """
        Without another view drawn in between - which today every way to the
        form passes through, and which makes Streamlit forget the fields
        anyway. An unsaved priority from Alpha must not reach Gamma, whose
        stored priority is the same as Alpha's was.
        """
        tracker = TimeTracker('data.json', op_outbox=None)
        tracker.add_task('Work', 'Gamma', priority=7)
        self.ids['Gamma'] = [t['id'] for t in tracker.list_tasks('Work') if t['task_name'] == 'Gamma'][0]
        self.open_edit('Alpha')
        self.field('edit', 'priority', 'number_input').set_value(2)
        self._run()
        self.open_edit('Gamma')
        self.assertEqual(self.field('edit', 'priority', 'number_input').value, 7)
        self.assertEqual(self.field('edit', 'name', 'text_input').value, 'Gamma')

    def test_reopening_the_same_task_shows_it_as_stored(self):
        """Not just values that happen to be every field's default."""
        self.open_edit('Alpha')
        self.field('edit', 'priority', 'number_input').set_value(1)
        self._run()
        self.leave_by_the_toolbar()
        self.open_edit('Alpha')
        shown = {name: self.field('edit', name, widget).value for name, widget in (
            ('name', 'text_input'), ('start_date', 'date_input'), ('due_date', 'date_input'),
            ('recurring', 'checkbox'), ('frequency', 'selectbox'), ('priority', 'number_input'),
            ('note', 'text_area'))}
        self.assertEqual(shown, {'name': 'Alpha', 'start_date': EARLIER, 'due_date': LATER,
                                 'recurring': True, 'frequency': 'weekly', 'priority': 7,
                                 'note': 'Alpha note'})


class TestAChangeMadeElsewhereWhileTheFormIsOpen(TaskFormTestCase):
    """
    The MCP server, the other machine, another tab: the task changes while the
    form shows it. A field nobody touched follows the change, so saving does
    not put the old value back - and send it on to the other machines as an
    edit. One that was changed keeps what was typed.
    """

    def test_the_flags_changed_elsewhere_are_kept(self):
        self.open_edit('Beta')
        self.change_elsewhere('Beta', status='done', priority=6, today=True)
        self.field('edit', 'note', 'text_area').input('Edited here')
        self.click('Save Changes')
        task = self.stored('Beta')
        self.assertEqual((task['status'], task['priority'], task['today'], task['note']),
                         ('done', 6, True, 'Edited here'))

    def test_and_so_are_the_dates(self):
        self.open_edit('Beta')
        self.change_elsewhere('Beta', due_date='2032-03-03')
        self.field('edit', 'priority', 'number_input').set_value(4)
        self.click('Save Changes')
        self.assertEqual((self.stored('Beta')['due_date'], self.stored('Beta')['priority']),
                         ('2032-03-03', 4))

    def test_a_recurring_task_finished_elsewhere_is_not_reopened(self):
        """Reopened, it would stand beside the next one the other side created."""
        self.open_edit('Alpha')
        self.change_elsewhere('Alpha', status='done')
        self.field('edit', 'note', 'text_area').input('Edited here')
        self.click('Save Changes')
        with open('data.json', encoding='utf-8') as handle:
            alphas = [t for p in json.load(handle)['projects'] for t in p['tasks']
                      if t['task_name'] == 'Alpha']
        self.assertEqual(sorted(t['status'] for t in alphas), ['done', 'open'])

    def test_a_field_changed_here_keeps_what_was_typed(self):
        self.open_edit('Beta')
        self.field('edit', 'priority', 'number_input').set_value(3)
        self._run()
        self.change_elsewhere('Beta', today=True)
        self.click('Save Changes')
        self.assertEqual((self.stored('Beta')['priority'], self.stored('Beta')['today']), (3, True))


class TestTheDatesAndTheNoteChangedElsewhere(TaskFormTestCase):
    """
    Issue #656: the due date, the start date and the note, changed elsewhere
    while the form is open, survive a save that did not touch them - with
    sync on, putting them back would go to the other machines as an edit -
    and a change the user made to one of them is still what is saved.

    The first six make their change before the click, which the fields
    already followed (#637); they hold the list in the issue. The ones with
    _change_as_the_save_begins() make it between drawing the form and the
    save's lock, the gap the fix closes.
    """

    def test_the_due_date(self):
        self.open_edit('Alpha')
        self.change_elsewhere('Alpha', due_date='2032-03-03')
        self.click('Save Changes')
        self.assertEqual(self.stored('Alpha')['due_date'], '2032-03-03')

    def test_the_start_date(self):
        self.open_edit('Alpha')
        self.change_elsewhere('Alpha', start_date=(TODAY + timedelta(days=20)).isoformat())
        self.click('Save Changes')
        self.assertEqual(self.stored('Alpha')['start_date'], (TODAY + timedelta(days=20)).isoformat())

    def test_the_note(self):
        self.open_edit('Alpha')
        self.change_elsewhere('Alpha', note='Written by the MCP server')
        self.click('Save Changes')
        self.assertEqual(self.stored('Alpha')['note'], 'Written by the MCP server')

    def test_dates_removed_elsewhere_stay_removed(self):
        self.open_edit('Alpha')
        self.change_elsewhere('Alpha', recurring=False, clear_due_date=True, clear_start_date=True)
        self.click('Save Changes')
        self.assertEqual((self.stored('Alpha')['due_date'], self.stored('Alpha')['start_date']),
                         (None, None))

    def test_a_change_made_here_still_wins(self):
        self.open_edit('Beta')
        self.field('edit', 'due_date', 'date_input').set_value(date(2033, 4, 4))
        self.field('edit', 'start_date', 'date_input').set_value(date(2033, 1, 1))
        self.field('edit', 'note', 'text_area').input('Typed here')
        self.click('Save Changes')
        task = self.stored('Beta')
        self.assertEqual((task['due_date'], task['start_date'], task['note']),
                         ('2033-04-04', '2033-01-01', 'Typed here'))

    def test_and_beside_a_change_made_elsewhere_to_another_field(self):
        self.open_edit('Beta')
        self.field('edit', 'note', 'text_area').input('Typed here')
        self._run()
        self.change_elsewhere('Beta', due_date='2032-03-03', start_date='2032-01-01')
        self.click('Save Changes')
        task = self.stored('Beta')
        self.assertEqual((task['due_date'], task['start_date'], task['note']),
                         ('2032-03-03', '2032-01-01', 'Typed here'))

    def _change_as_the_save_begins(self, name, **fields):
        """
        Makes the change elsewhere after the run has read the document and
        drawn the form, as the save takes the lock - the moment the fields
        cannot follow it any more.
        """
        tracker = self.app.session_state['tracker']
        original = tracker.exclusive

        def exclusive(*args, **kwargs):
            if not made:
                made.append(True)
                self.change_elsewhere(name, **fields)
            return original(*args, **kwargs)
        made = []
        return mock.patch.object(tracker, 'exclusive', exclusive)

    def test_a_change_that_arrives_while_the_save_begins(self):
        self.open_edit('Beta')
        with self._change_as_the_save_begins('Beta', due_date='2032-03-03',
                                             start_date='2032-01-01', note='Arrived just now'):
            self.click('Save Changes')
        task = self.stored('Beta')
        self.assertEqual((task['due_date'], task['start_date'], task['note']),
                         ('2032-03-03', '2032-01-01', 'Arrived just now'))

    def test_and_beside_what_was_typed(self):
        self.open_edit('Beta')
        self.field('edit', 'note', 'text_area').input('Typed here')
        self._run()
        with self._change_as_the_save_begins('Beta', due_date='2032-03-03', priority=5):
            self.click('Save Changes')
        task = self.stored('Beta')
        self.assertEqual((task['due_date'], task['priority'], task['note']),
                         ('2032-03-03', 5, 'Typed here'))

    def test_a_task_closed_elsewhere_is_not_reopened(self):
        """The Done box cannot show 'closed'; left alone, it does not decide."""
        self.open_edit('Beta')
        with self._change_as_the_save_begins('Beta', status='closed'):
            self.click('Save Changes')
        self.assertEqual(self.stored('Beta')['status'], 'closed')

    def test_nor_one_that_was_closed_when_the_form_opened(self):
        self.change_elsewhere('Beta', status='closed')
        self.open_edit('Beta')
        self.field('edit', 'note', 'text_area').input('Typed here')
        self.click('Save Changes')
        self.assertEqual((self.stored('Beta')['status'], self.stored('Beta')['note']),
                         ('closed', 'Typed here'))

    def test_but_ticking_done_still_finishes_it(self):
        self.change_elsewhere('Beta', status='closed')
        self.open_edit('Beta')
        self.field('edit', 'done', 'checkbox').check()
        self.click('Save Changes')
        self.assertEqual(self.stored('Beta')['status'], 'done')

    def test_a_pair_of_dates_that_no_longer_fits_is_refused_not_saved(self):
        """The start moved here, the due date earlier elsewhere: a window that never opens."""
        self.open_edit('Beta')
        self.field('edit', 'start_date', 'date_input').set_value(date(2031, 1, 20))
        self._run()
        with self._change_as_the_save_begins('Beta', due_date='2031-01-10'):
            self.click('Save Changes')
        self.assertIn('The start date cannot be after the due date.', self.errors())
        self.assertEqual((self.stored('Beta')['due_date'], self.stored('Beta')['start_date']),
                         ('2031-01-10', None))


class TestMovingATaskWhileEditingIt(TaskFormTestCase):
    """The edit form's choice of project (issue #674)."""

    def setUp(self):
        super().setUp()
        tracker = TimeTracker('data.json', op_outbox=None)
        tracker.add_main_project('Home')
        tracker.add_main_project('Archive')
        tracker.close_main_project('Archive')
        tracker.add_task('Archive', 'Old', due_date='2031-03-03')
        self.ids['Old'] = [t for t in tracker.list_tasks('Archive') if t['task_name'] == 'Old'][0]['id']

    def project(self):
        return self.field('edit', 'project', 'selectbox')

    def shown(self):
        """
        The messages the view the form went back to shows at the top - in the
        page the click hands back, on 1.55 and 1.67 alike, since that run goes
        on through the st.rerun() of the save.
        """
        return [element.value for element in self.app.success]

    def named(self, name):
        """Every stored task of that name, with the project it is in."""
        with open('data.json', encoding='utf-8') as handle:
            return [(p['main_project_name'], t) for p in json.load(handle)['projects']
                    for t in p['tasks'] if t['task_name'] == name]

    def where(self, name):
        """The projects that hold a task of that name, with its id."""
        with open('data.json', encoding='utf-8') as handle:
            return sorted((p['main_project_name'], t['id']) for p in json.load(handle)['projects']
                          for t in p['tasks'] if t['task_name'] == name)

    def open_edit_in(self, project, name):
        self.app.session_state['context'] = {'selected_main': project, 'selected_task': name,
                                             'selected_task_id': self.ids[name],
                                             'return_to': 'task_mgmt'}
        self.app.session_state['menu'] = 'edit_task_form'
        self._run()

    def test_the_choice_starts_at_the_task_s_project_and_offers_the_open_ones(self):
        self.open_edit('Beta')
        self.assertEqual(self.project().value, 'Work')
        self.assertEqual(list(self.project().options), ['Work', 'Home'])

    def test_a_closed_project_is_offered_only_to_its_own_task(self):
        """So the choice can start where the task is; it is not a place to move others to."""
        self.open_edit_in('Archive', 'Old')
        self.assertEqual(self.project().value, 'Archive')
        self.assertEqual(list(self.project().options), ['Archive', 'Work', 'Home'])

    def test_choosing_another_project_moves_the_task_and_saves_the_rest(self):
        self.open_edit('Beta')
        self.project().set_value('Home')
        self.field('edit', 'priority', 'number_input').set_value(5)
        self.click('Save Changes')
        self.assertEqual(self.where('Beta'), [('Home', self.ids['Beta'])])
        self.assertEqual(self.stored('Beta')['priority'], 5)
        self.assertIn("Task 'Beta' moved from 'Work' to 'Home'.", self.shown())
        self.assertEqual(self.app.session_state['menu'], 'task_mgmt')

    def test_and_takes_its_time_with_it(self):
        """A move, not a copy: the same task, its time entries and its running session along."""
        tracker = TimeTracker('data.json', op_outbox=None)
        tracker.start_work('Work', 'Beta', task_id=self.ids['Beta'])
        uid = self.stored('Beta')['uid']
        self.open_edit('Beta')
        self.project().set_value('Home')
        self.click('Save Changes')
        self.assertEqual(self.stored('Beta')['uid'], uid)
        self.assertEqual(len(self.stored('Beta')['time_entries']), 1)
        current = TimeTracker('data.json', op_outbox=None).get_current_work()
        self.assertEqual((current['main_project_name'], current['task_name']), ('Home', 'Beta'))

    def test_a_renamed_task_is_moved_under_its_new_name(self):
        self.open_edit('Beta')
        self.project().set_value('Home')
        self.field('edit', 'name', 'text_input').input('Gamma')
        self.click('Save Changes')
        self.assertEqual(self.where('Gamma'), [('Home', self.ids['Beta'])])
        self.assertEqual(self.where('Beta'), [])
        self.assertIn("Task 'Gamma' moved from 'Work' to 'Home'.", self.shown())

    def test_what_is_sent_to_the_other_machines(self):
        """The move first, then the fields, each once."""
        sent = []
        with mock.patch.object(TimeTracker, '_emit', lambda tracker, op, **fields: sent.append((op, fields))):
            self.open_edit('Beta')
            sent.clear()
            self.project().set_value('Home')
            self.field('edit', 'priority', 'number_input').set_value(5)
            self.click('Save Changes')
        self.assertEqual([op for op, _fields in sent], ['task.move', 'task.set'])
        self.assertEqual(sent[1][1]['f'], {'priority': 5})

    def test_the_move_and_the_save_hold_the_document_together(self):
        """
        Taken around both, the lock keeps every other writer out between the
        move and the fields saved in the new project.
        """
        held = []

        def noting(method):
            def wrapper(tracker, *args, **kwargs):
                held.append((method.__name__, getattr(tracker._nesting, 'depth', 0)))
                return method(tracker, *args, **kwargs)
            return wrapper

        with mock.patch.object(TimeTracker, '_move_task_unsaved', noting(TimeTracker._move_task_unsaved)), \
                mock.patch.object(TimeTracker, 'update_task', noting(TimeTracker.update_task)):
            self.open_edit('Beta')
            self.project().set_value('Home')
            self.click('Save Changes')
        self.assertEqual(held, [('_move_task_unsaved', 1), ('update_task', 1)])

    def test_and_are_written_in_one_save(self):
        saves = []
        original = TimeTracker._save_data

        def counting(tracker, *args, **kwargs):
            saves.append(1)
            return original(tracker, *args, **kwargs)

        self.open_edit('Beta')
        self.project().set_value('Home')
        with mock.patch.object(TimeTracker, '_save_data', counting):
            self.click('Save Changes')
        self.assertEqual(len(saves), 1)
        self.assertEqual(self.where('Beta'), [('Home', self.ids['Beta'])])

    def test_so_a_save_that_fails_leaves_the_task_where_it_was(self):
        """
        In data.json, not moved without its fields: the form is still there,
        with what was chosen and typed, and saving again does both.
        """
        self.open_edit('Beta')
        self.project().set_value('Home')
        self.field('edit', 'priority', 'number_input').set_value(5)
        with mock.patch.object(TimeTracker, '_save_data', side_effect=OSError(28, 'No space left on device')):
            [button] = [b for b in self.app.button if b.label == 'Save Changes']
            button.click().run()
        self.assertTrue(self.app.exception)
        self.assertEqual(self.where('Beta'), [('Work', self.ids['Beta'])])
        self._run()
        self.assertEqual(self.app.session_state['menu'], 'edit_task_form')
        self.assertEqual((self.project().value, self.field('edit', 'priority', 'number_input').value), ('Home', 5))
        self.click('Save Changes')
        self.assertEqual(self.where('Beta'), [('Home', self.ids['Beta'])])
        self.assertEqual(self.stored('Beta')['priority'], 5)

    def test_the_task_opened_is_the_one_moved_when_two_share_a_name(self):
        """A recurring task finished leaves a done and an open one of its name behind."""
        tracker = TimeTracker('data.json', op_outbox=None)
        tracker.update_task('Work', 'Alpha', status='done', task_id=self.ids['Alpha'])
        done = self.ids['Alpha']
        [self.ids['Alpha']] = [t['id'] for t in tracker.list_tasks('Work')
                               if t['task_name'] == 'Alpha' and t['id'] != done]
        self.open_edit('Alpha')
        self.project().set_value('Home')
        self.click('Save Changes')
        self.assertEqual(self.where('Alpha'), [('Home', self.ids['Alpha']), ('Work', done)])

    def test_opened_from_the_current_work_the_running_task_is_the_one_moved(self):
        """
        Home has a task of the same name. Opened from the box above Today's
        list, the form moves the task it shows and saves into that one alone.
        """
        tracker = TimeTracker('data.json', op_outbox=None)
        tracker.add_task('Home', 'Beta', due_date='2032-01-01', note='Home note')
        tracker.start_work('Work', 'Beta', task_id=self.ids['Beta'])
        self.app.session_state['menu'] = 'today_view'
        self._run()
        self.click(key='main_edit_button')
        self.assertEqual(self.app.session_state['menu'], 'edit_task_form')
        self.project().set_value('Home')
        self.field('edit', 'priority', 'number_input').set_value(5)
        self.click('Save Changes')
        betas = {t['id']: (project, t['priority'], t['note']) for project, t in self.named('Beta')}
        self.assertEqual(betas[self.ids['Beta']], ('Home', 5, 'Beta note'))
        self.assertEqual([v for k, v in betas.items() if k != self.ids['Beta']], [('Home', 0, 'Home note')])

    def test_opened_by_name_alone_it_is_still_the_task_shown_that_is_saved(self):
        """
        Every way into the form passes the task's id now; one that did not
        - as the current-work box used to - must not save into a namesake.
        """
        TimeTracker('data.json', op_outbox=None).add_task('Home', 'Beta', due_date='2032-01-01', note='Home note')
        self.app.session_state['context'] = {'selected_main': 'Work', 'selected_task': 'Beta',
                                             'return_to': 'task_mgmt'}
        self.app.session_state['menu'] = 'edit_task_form'
        self._run()
        self.project().set_value('Home')
        self.field('edit', 'priority', 'number_input').set_value(5)
        self.click('Save Changes')
        betas = {t['id']: (project, t['priority'], t['note']) for project, t in self.named('Beta')}
        self.assertEqual(betas.pop(self.ids['Beta']), ('Home', 5, 'Beta note'))
        self.assertEqual(list(betas.values()), [('Home', 0, 'Home note')])

    def test_and_the_lists_mark_it_as_running_and_not_its_namesake(self):
        """Both of one name in one project: only the moved one is running, the other can be started."""
        tracker = TimeTracker('data.json', op_outbox=None)
        soon = (TODAY + timedelta(days=2)).isoformat()
        tracker.update_task('Work', 'Beta', due_date=soon, today=True, task_id=self.ids['Beta'])
        tracker.add_task('Home', 'Beta', due_date=soon, today=True)
        tracker.start_work('Work', 'Beta', task_id=self.ids['Beta'])
        self.open_edit('Beta')
        self.project().set_value('Home')
        self.click('Save Changes')

        def starts(prefix):
            return sorted(button.disabled for button in self.app.button
                          if button.key and button.key.startswith(prefix + 'Home_Beta_'))

        self.app.session_state['menu'] = 'today_view'
        self._run()
        self.assertEqual(starts('start_today_task_'), [False, True])
        self.app.session_state['menu'] = 'task_planning'
        self._run()
        for choice in ('All', 'Weekly overview'):
            with self.subTest(filter=choice):
                self.app.selectbox(key='task_planning_filter_select').set_value(choice).run()
                prefix = 'start_task_planning_weekly_' if choice == 'Weekly overview' else 'start_task_planning_'
                self.assertEqual(starts(prefix), [False, True])

    def test_the_unsaved_move_is_refused_outside_the_lock(self):
        """Left in memory unsaved, it would go out with whatever saved next."""
        tracker = TimeTracker('data.json', op_outbox=None)
        with self.assertRaises(RuntimeError):
            tracker._move_task_unsaved('Work', 'Beta', 'Home', task_id=self.ids['Beta'])
        self.assertEqual(self.where('Beta'), [('Work', self.ids['Beta'])])
        with tracker.exclusive():
            self.assertTrue(tracker._move_task_unsaved('Work', 'Beta', 'Home', task_id=self.ids['Beta'])[0])

    def test_and_after_the_move_the_box_acts_on_it_and_not_on_its_namesake(self):
        tracker = TimeTracker('data.json', op_outbox=None)
        tracker.add_task('Home', 'Beta', due_date='2032-01-01')
        tracker.start_work('Work', 'Beta', task_id=self.ids['Beta'])
        self.open_edit('Beta')
        self.project().set_value('Home')
        self.click('Save Changes')
        self.app.session_state['menu'] = 'today_view'
        self._run()
        self.click(key='main_done_button')
        statuses = {t['id']: t['status'] for _project, t in self.named('Beta')}
        self.assertEqual(statuses.pop(self.ids['Beta']), 'done')
        self.assertEqual(list(statuses.values()), ['open'])

    def test_left_where_it_is_nothing_is_moved(self):
        sent = []
        with mock.patch.object(TimeTracker, '_emit', lambda tracker, op, **fields: sent.append((op, fields))):
            self.open_edit('Beta')
            sent.clear()
            self.field('edit', 'priority', 'number_input').set_value(5)
            self.click('Save Changes')
        self.assertEqual([op for op, _fields in sent], ['task.set'])
        self.assertEqual(self.where('Beta'), [('Work', self.ids['Beta'])])
        self.assertIn('Task updated successfully.', self.shown())

    def test_a_recurring_task_finished_as_it_moves_comes_round_in_the_new_project(self):
        self.open_edit('Alpha')
        self.project().set_value('Home')
        self.field('edit', 'done', 'checkbox').check()
        self.click('Save Changes')
        with open('data.json', encoding='utf-8') as handle:
            alphas = sorted((p['main_project_name'], t['status']) for p in json.load(handle)['projects']
                            for t in p['tasks'] if t['task_name'] == 'Alpha')
        self.assertEqual(alphas, [('Home', 'done'), ('Home', 'open')])

    def test_a_project_that_went_while_the_form_was_open_is_said_and_nothing_is_saved(self):
        self.open_edit('Beta')
        self.project().set_value('Home')
        self.field('edit', 'priority', 'number_input').set_value(5)
        self._run()
        TimeTracker('data.json', op_outbox=None).rename_main_project('Home', 'House')
        self.click('Save Changes')
        self.assertIn("Destination main project 'Home' not found.", self.errors())
        self.assertEqual(self.where('Beta'), [('Work', self.ids['Beta'])])
        self.assertEqual(self.stored('Beta')['priority'], 0)
        self.assertEqual(self.app.session_state['menu'], 'edit_task_form')

    def test_a_project_closed_while_the_form_was_open_is_said_and_nothing_is_saved(self):
        """Only open projects take tasks from here; one closed since it was chosen is refused."""
        self.open_edit('Beta')
        self.project().set_value('Home')
        self.field('edit', 'priority', 'number_input').set_value(5)
        self._run()
        TimeTracker('data.json', op_outbox=None).close_main_project('Home')
        self.click('Save Changes')
        self.assertIn("Project 'Home' has been closed.", self.errors())
        self.assertEqual(self.where('Beta'), [('Work', self.ids['Beta'])])
        self.assertEqual(self.stored('Beta')['priority'], 0)
        self.assertEqual(self.app.session_state['menu'], 'edit_task_form')

    def test_the_choice_is_not_carried_over_to_the_next_task(self):
        self.open_edit('Beta')
        self.project().set_value('Home')
        self._run()
        self.click('Cancel')
        self.open_edit('Alpha')
        self.assertEqual(self.project().value, 'Work')
        self.click('Save Changes')
        self.assertEqual(self.where('Alpha'), [('Work', self.ids['Alpha'])])

    def test_nor_when_the_form_switches_straight_to_another_task(self):
        """
        With no other view in between, the last task's choice is still in the
        session: it is not the next one's.
        """
        self.open_edit('Beta')
        self.project().set_value('Home')
        self._run()
        self.open_edit('Alpha')
        self.assertEqual(self.project().value, 'Work')
        self.click('Save Changes')
        self.assertEqual(self.where('Alpha'), [('Work', self.ids['Alpha'])])

    def test_nor_is_a_closed_project_offered_to_the_next_task(self):
        """The one the last task was in, offered to it alone."""
        self.open_edit_in('Archive', 'Old')
        self.open_edit('Beta')
        self.assertEqual(list(self.project().options), ['Work', 'Home'])
        self.assertEqual(self.project().value, 'Work')

    def test_each_name_is_offered_once(self):
        """Two projects of one name cannot be told apart by it, and the move goes by name."""
        with open('data.json', encoding='utf-8') as handle:
            data = json.load(handle)
        twin = dict(data['projects'][1], uid='twin-of-home', tasks=[])
        data['projects'].append(twin)
        with open('data.json', 'w', encoding='utf-8') as handle:
            json.dump(data, handle)
        self.open_edit('Beta')
        self.assertEqual(list(self.project().options), ['Work', 'Home'])

    def test_nor_one_behind_a_closed_project_of_its_name(self):
        """The move would find the closed one first; the open one cannot be reached by name."""
        with open('data.json', encoding='utf-8') as handle:
            data = json.load(handle)
        closed = dict(data['projects'][1], uid='closed-home', status='closed', tasks=[])
        data['projects'].insert(1, closed)
        with open('data.json', 'w', encoding='utf-8') as handle:
            json.dump(data, handle)
        self.open_edit('Beta')
        self.assertEqual(list(self.project().options), ['Work'])


if __name__ == '__main__':
    unittest.main()
