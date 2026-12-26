"""
A task is found in whichever project of its project's name it is in.

Two projects can have one name: the interface lets a second be added, and
synchronisation brings a project of the other machine as one of its own - the
hidden project for e-mails as well, which each machine makes for itself. The
lists show the tasks of both, but the tracker looked for a task only in the
first project of the name. On the rows of the second, start, done, the star
and the priority did nothing and said nothing, and the edit form that opened
said that there was no such task.

Two projects named Kunde here, each with a task named Angebot, and one task
that only the second has. A third project, to move tasks to.
"""

import copy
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

from tt.sync_apply import apply_ops
from tt.TimeTracker import TimeTracker


class Outbox:
    """The sync queue, as a list of what would be sent."""

    def __init__(self):
        self.sent = []

    def append(self, op, **fields):
        self.sent.append(dict(fields, op=op))


class _Scratch:
    """A folder of its own with data.json in it, and the two projects of one name."""

    # Not today: the interface marks what is due today for today. Nor
    # tomorrow, which would be today if midnight passed during a test.
    DUE = 3

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix='tc-same-name-')
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.scratch)
        environment = mock.patch.dict(
            os.environ, {'TC_CONFIG_DIR': os.path.join(self.scratch, 'config')})
        environment.start()
        self.addCleanup(environment.stop)
        os.makedirs(os.path.join(self.scratch, 'config'))
        # None in sys.modules makes `import update` fail, which the interface
        # takes to mean "no update module" - no request to GitHub.
        modules = mock.patch.dict(sys.modules, {'update': None})
        modules.start()
        self.addCleanup(modules.stop)
        # A report ends up in the clipboard, and that is the machine's, not
        # the test's.
        clipboard = mock.patch.object(TimeTracker, '_copy_to_clipboard')
        clipboard.start()
        self.addCleanup(clipboard.stop)
        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump({'language': 'en', 'data_file': 'data.json', 'mcp_server_enabled': False,
                       'email': {'enabled': False}}, handle)

        # i18n settles on a language when it is first imported, from the
        # config.json of whatever directory that happens in - the developer's
        # own, German one, say. The interface imports it afresh here, from the
        # one above; the tracker has its _ already.
        sys.modules.pop('i18n', None)
        english = mock.patch('tt.TimeTracker._', lambda text: text)
        english.start()
        self.addCleanup(english.stop)

        self.outbox = Outbox()
        self.due = date.today() + timedelta(days=self.DUE)
        self.tracker = TimeTracker('data.json', op_outbox=self.outbox)
        self._two_of_one_name('Kunde', ('Angebot',), ('Angebot', 'Rechnung'))
        self.tracker.add_main_project('Ablage')
        self.first, self.second = self._projects('Kunde')
        self.one = self.first['tasks'][0]['id']
        self.two, self.only_there = (t['id'] for t in self.second['tasks'])
        self.outbox.sent.clear()

    def _two_of_one_name(self, name, first, second):
        """add_task() puts every task into the first of a name, so the second is named last."""
        for project, tasks in ((name, first), (name + ' 2', second)):
            self.tracker.add_main_project(project)
            for task in tasks:
                self.tracker.add_task(project, task, due_date=self.due.isoformat())
        self.tracker._get_project(name + ' 2')['main_project_name'] = name
        self.tracker._save_data()

    def _projects(self, name):
        """The projects of that name as they are stored now, the one made first in front."""
        with open('data.json', encoding='utf-8') as handle:
            projects = [p for p in json.load(handle)['projects'] if p['main_project_name'] == name]
        known = [getattr(self, which, {}).get('uid') for which in ('first', 'second')]
        return sorted(projects, key=lambda p: known.index(p['uid'])) if known[0] and name == 'Kunde' else projects

    def _task(self, task_id):
        """The task as it is stored now, or None."""
        with open('data.json', encoding='utf-8') as handle:
            found = [t for p in json.load(handle)['projects'] for t in p['tasks'] if t['id'] == task_id]
        self.assertLessEqual(len(found), 1)
        return found[0] if found else None

    def _first_in_front(self):
        """
        Puts the first project back in front. Starting a task moves its
        project there, and what is looked for in the front one only would
        then be found in the second as well.
        """
        with self.tracker.exclusive():
            self.tracker.data['projects'].sort(key=lambda p: p['uid'] != self.first['uid'])
            self.tracker._save_data()

    def _first_is_untouched(self):
        self.assertEqual(self._projects('Kunde')[0], self.first)


class TestATaskOfTheSecondProject(_Scratch, unittest.TestCase):
    """By its id, as the interface asks for it."""

    def test_can_be_started(self):
        self.assertTrue(self.tracker.start_work('Kunde', task_id=self.two))
        self.assertEqual(self.tracker.get_current_work()['id'], self.two)
        self._first_is_untouched()

    def test_and_moves_its_own_project_to_the_front(self):
        self.tracker.start_work('Kunde', task_id=self.two)
        with open('data.json', encoding='utf-8') as handle:
            front = json.load(handle)['projects'][0]
        self.assertEqual(front['uid'], self.second['uid'])
        self.assertEqual(front['last_started'], self._task(self.two)['last_started'])
        self.assertIn(self.second['uid'], [op['uid'] for op in self.outbox.sent if op['op'] == 'project.set'])
        self.assertNotIn(self.first['uid'], [op['uid'] for op in self.outbox.sent])

    def test_can_be_changed(self):
        self.assertTrue(self.tracker.update_task('Kunde', 'Angebot', priority=7, task_id=self.two))
        self.assertEqual(self._task(self.two)['priority'], 7)
        self._first_is_untouched()

    def test_and_comes_round_again_in_its_own_project(self):
        """Done, a recurring task starts its next instance - beside itself, not in the first project."""
        self.tracker.update_task('Kunde', 'Angebot', recurring=True, frequency='weekly', task_id=self.two)
        self.assertTrue(self.tracker.update_task('Kunde', 'Angebot', status='done', task_id=self.two))
        second = self._projects('Kunde')[1]
        self.assertEqual([(t['task_name'], t['status'], t['due_date']) for t in second['tasks']],
                         [('Angebot', 'done', self.due.isoformat()), ('Rechnung', 'open', self.due.isoformat()),
                          ('Angebot', 'open', (self.due + timedelta(days=7)).isoformat())])
        created = [op for op in self.outbox.sent if op['op'] == 'task.create']
        self.assertEqual([op['project'] for op in created], [self.second['uid']])
        self._first_is_untouched()

    def test_can_be_marked_for_today(self):
        self.assertTrue(self.tracker.mark_task_for_today('Kunde', 'Angebot', task_id=self.two))
        self.assertTrue(self._task(self.two)['today'])
        self._first_is_untouched()

    def test_can_be_closed_and_reopened(self):
        self.assertTrue(self.tracker.close_task('Kunde', 'Angebot', task_id=self.two))
        self.assertEqual(self._task(self.two)['status'], 'closed')
        self.assertTrue(self.tracker.reopen_task('Kunde', 'Angebot', task_id=self.two))
        self.assertEqual(self._task(self.two)['status'], 'open')
        self._first_is_untouched()

    def test_can_be_renamed(self):
        self.assertTrue(self.tracker.rename_task('Kunde', 'Angebot', 'Auftrag', task_id=self.two))
        self.assertEqual(self._task(self.two)['task_name'], 'Auftrag')
        self._first_is_untouched()

    def test_can_be_deleted(self):
        self.assertTrue(self.tracker.delete_task('Kunde', 'Angebot', task_id=self.two))
        self.assertIsNone(self._task(self.two))
        self.assertEqual([op['uid'] for op in self.outbox.sent], [self.second['tasks'][0]['uid']])
        self._first_is_untouched()

    def test_can_be_moved(self):
        moved, message = self.tracker.move_task('Kunde', 'Angebot', 'Ablage', task_id=self.two)
        self.assertTrue(moved, message)
        self.assertEqual([t['id'] for t in self._projects('Ablage')[0]['tasks']], [self.two])
        self.assertEqual([t['id'] for t in self._projects('Kunde')[1]['tasks']], [self.only_there])
        self._first_is_untouched()

    def test_can_be_made_a_project(self):
        self.tracker.start_work('Kunde', task_id=self.only_there)
        self._first_in_front()
        entry = self._task(self.only_there)['time_entries'][0]['uid']
        promoted, message = self.tracker.promote_task_to_project('Kunde', 'Rechnung', task_id=self.only_there)
        self.assertTrue(promoted, message)
        self.assertIsNone(self._task(self.only_there))
        self.assertEqual([e['uid'] for e in self._projects('Rechnung')[0]['tasks'][0]['time_entries']], [entry])
        self._first_is_untouched()


class TestATaskOfTheFirstProject(_Scratch, unittest.TestCase):
    """Nothing changes for what was found before."""

    def _second_is_untouched(self):
        self.assertEqual(self._projects('Kunde')[1], self.second)

    def test_by_its_id(self):
        self.assertTrue(self.tracker.start_work('Kunde', task_id=self.one))
        self.assertEqual(self.tracker.get_current_work()['id'], self.one)
        self.assertTrue(self.tracker.update_task('Kunde', 'Angebot', status='done', task_id=self.one))
        self.assertEqual(self._task(self.one)['status'], 'done')
        self._second_is_untouched()

    def test_by_a_name_that_both_have(self):
        """The first is taken, as ever - done or not, although the other is open."""
        self.tracker.update_task('Kunde', 'Angebot', status='done', task_id=self.one)
        self.assertTrue(self.tracker.update_task('Kunde', 'Angebot', priority=3))
        self.assertEqual(self._task(self.one)['priority'], 3)
        self._second_is_untouched()

    def test_and_deleting_by_that_name_leaves_the_other_project_alone(self):
        self.assertTrue(self.tracker.delete_task('Kunde', 'Angebot'))
        self.assertIsNone(self._task(self.one))
        self._second_is_untouched()


class TestByNameAlone(_Scratch, unittest.TestCase):
    """As the MCP server asks for a task, and the other two when no id is given."""

    def test_a_task_that_only_the_second_project_has(self):
        self.assertTrue(self.tracker.start_work('Kunde', 'Rechnung'))
        self.assertEqual(self.tracker.get_current_work()['id'], self.only_there)
        self.tracker.stop_work()
        self._first_in_front()
        # The task's name is in the message that it was not found as well.
        self.assertIn('# Detailed Report for Task: Rechnung',
                      self.tracker.generate_task_report('Kunde', 'Rechnung'))
        self.assertTrue(self.tracker.update_task('Kunde', 'Rechnung', priority=7))
        self.assertEqual(self._task(self.only_there)['priority'], 7)
        self.assertTrue(self.tracker.close_task('Kunde', 'Rechnung'))
        self.assertTrue(self.tracker.reopen_task('Kunde', 'Rechnung'))
        self.assertTrue(self.tracker.rename_task('Kunde', 'Rechnung', 'Mahnung'))
        moved, message = self.tracker.move_task('Kunde', 'Mahnung', 'Ablage')
        self.assertTrue(moved, message)
        self.assertEqual([t['id'] for t in self._projects('Ablage')[0]['tasks']], [self.only_there])
        self._first_is_untouched()

    def test_and_making_it_a_project(self):
        promoted, message = self.tracker.promote_task_to_project('Kunde', 'Rechnung')
        self.assertTrue(promoted, message)
        self.assertIsNone(self._task(self.only_there))
        self.assertEqual(len(self._projects('Rechnung')), 1)
        self._first_is_untouched()

    def test_and_deleting_it(self):
        self.assertTrue(self.tracker.delete_task('Kunde', 'Rechnung'))
        self.assertIsNone(self._task(self.only_there))
        self._first_is_untouched()


class TestATaskThatIsInNeither(_Scratch, unittest.TestCase):

    def test_is_not_found_and_nothing_is_stored(self):
        """Nor is a task of another project, or one that the id does not go with."""
        self.tracker.add_task('Ablage', 'Alt')
        elsewhere = self._projects('Ablage')[0]['tasks'][0]['id']
        before = copy.deepcopy(self.tracker.data)
        for task_id in (elsewhere, 9999):
            with self.subTest(task_id=task_id):
                self.assertFalse(self.tracker.start_work('Kunde', 'Angebot', task_id=task_id))
                self.assertFalse(self.tracker.update_task('Kunde', 'Angebot', status='done', task_id=task_id))
                self.assertFalse(self.tracker.mark_task_for_today('Kunde', 'Angebot', task_id=task_id))
                self.assertFalse(self.tracker.close_task('Kunde', 'Angebot', task_id=task_id))
                self.assertFalse(self.tracker.reopen_task('Kunde', 'Angebot', task_id=task_id))
                self.assertFalse(self.tracker.rename_task('Kunde', 'Angebot', 'Neu', task_id=task_id))
                self.assertFalse(self.tracker.delete_task('Kunde', 'Angebot', task_id=task_id))
                self.assertFalse(self.tracker.move_task('Kunde', 'Angebot', 'Ablage', task_id=task_id)[0])
                self.assertFalse(self.tracker.promote_task_to_project('Kunde', 'Neu', task_id=task_id)[0])
        self.assertEqual(self.tracker.data, before)

    def test_and_the_message_says_what_is_missing_the_task_or_the_project(self):
        for name, said in (('Kunde', "'Angebot' not found in 'Kunde'"), ('Niemand', "'Niemand' not found")):
            for moved in (self.tracker.move_task(name, 'Angebot', 'Ablage', task_id=9999),
                          self.tracker.promote_task_to_project(name, 'Angebot', task_id=9999)):
                with self.subTest(project=name):
                    self.assertEqual(moved[0], False)
                    self.assertIn(said, moved[1])


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestTheInterface(_Scratch, unittest.TestCase):

    def _open(self, menu, planning_filter=None, **session):
        self.app = AppTest.from_file(VIEW, default_timeout=60)
        self.app.session_state['menu'] = menu
        for name, value in session.items():
            self.app.session_state[name] = value
        self._run()
        if planning_filter:
            self.app.selectbox(key='task_planning_filter_select').set_value(planning_filter)
            self._run()

    def _run(self):
        self.app.run()
        self.assertFalse(self.app.exception, [e.value for e in self.app.exception])

    def _press(self, prefix):
        """The button of the second project's Angebot, by the id in its key."""
        found = [b for b in self.app.button
                 if b.key and b.key.startswith('%s_Kunde_Angebot_%d_' % (prefix, self.two))]
        self.assertEqual(len(found), 1, [b.key for b in self.app.button if b.key])
        found[0].click()
        self._run()

    def _edited(self):
        self.assertEqual(self.app.session_state['menu'], 'edit_task_form')
        self.assertFalse(self.app.error, [e.value for e in self.app.error])
        self.app.text_input(key='edit_task_name').set_value('Auftrag')
        [save] = [b for b in self.app.button if b.label == 'Save Changes']
        save.click()
        self._run()
        self.assertEqual(self._task(self.two)['task_name'], 'Auftrag')
        self.assertEqual([t['id'] for t in self._projects('Kunde')[1]['tasks']], [self.two, self.only_there])

    def _running(self):
        return (TimeTracker('data.json', op_outbox=Outbox()).get_current_work() or {}).get('id')

    def test_the_rows_of_task_planning(self):
        """In the group both projects share, and in the Weekly overview."""
        for name, middle in (('All', ''), ('Weekly overview', '_weekly')):
            with self.subTest(filter=name):
                self._open('task_planning', name)
                self._press('today_task_planning' + middle)
                self.assertTrue(self._task(self.two)['today'])
                self._open('task_planning', name)
                self._press('start_task_planning' + middle)
                self.assertEqual(self._running(), self.two)
                self._first_in_front()
                self._open('task_planning', name)
                self._press('done_task_planning' + middle)
                self.assertEqual(self._task(self.two)['status'], 'done')
                self._first_is_untouched()
                self.tracker.stop_work()
                self.tracker.update_task('Kunde', 'Angebot', status='open', today=False, task_id=self.two)

    def test_and_their_edit_button(self):
        for name, middle in (('All', ''), ('Weekly overview', '_weekly')):
            with self.subTest(filter=name):
                self._open('task_planning', name)
                self._press('edit_task_planning' + middle)
                self._edited()
                self._first_is_untouched()
                self.tracker.rename_task('Kunde', 'Auftrag', 'Angebot', task_id=self.two)

    def _marked(self):
        self.tracker.mark_task_for_today('Kunde', 'Angebot', task_id=self.one)
        self.tracker.mark_task_for_today('Kunde', 'Angebot', task_id=self.two)
        self.first = self._projects('Kunde')[0]

    def test_the_rows_of_today(self):
        self._marked()
        self._open('today_view')
        self._press('start_today_task')
        self.assertEqual(self._running(), self.two)
        self._first_in_front()
        self._open('today_view')
        self._press('done_today_task')
        self.assertEqual(self._task(self.two)['status'], 'done')
        self._first_is_untouched()

    def test_and_their_edit_button_and_priority(self):
        self._marked()
        self._open('today_view')
        # One group, in which the second project's task comes second.
        self.app.number_input(key='today_priority_5_Kunde_Angebot_1').set_value(4)
        self._run()
        self.assertEqual(self._task(self.two)['priority'], 4)
        self._press('edit_today_task')
        self._edited()
        self._first_is_untouched()

    def test_the_current_work(self):
        """The two buttons beside it: they go by the id of the task that is running."""
        self.tracker.start_work('Kunde', task_id=self.two)
        self._first_in_front()
        self._open('today_view')
        self.app.button(key='main_done_button').click()
        self._run()
        self.assertEqual(self._task(self.two)['status'], 'done')
        self._open('today_view')
        self.app.button(key='main_edit_button').click()
        self._run()
        self._edited()
        self._first_is_untouched()

    def test_the_report_of_a_task(self):
        """Of the one that was picked, not of the first that has its name."""
        for task_id, started in ((self.one, '2026-01-05'), (self.two, '2026-02-06')):
            with self.tracker.exclusive():
                self.tracker._get_task('Kunde', task_id=task_id)['time_entries'].append(
                    {'uid': str(task_id) * 16, 'start_time': started + 'T08:00:00',
                     'end_time': started + 'T09:00:00'})
                self.tracker._save_data()
        # Finished, so that the two are told apart in the list to pick from.
        self.tracker.update_task('Kunde', 'Angebot', status='done', task_id=self.two)
        for picked, its_own, the_other in ((0, '2026-01-05', '2026-02-06'), (1, '2026-02-06', '2026-01-05')):
            with self.subTest(picked=picked):
                self._open('report_detailed_task_select_task', context={'selected_main': 'Kunde'})
                [tasks] = [s for s in self.app.selectbox if s.label == 'Select Task']
                tasks.set_value(picked)
                [generate] = [b for b in self.app.button if b.label == 'Generate Report']
                generate.click()
                self._run()
                report = self.app.session_state['context']['report']
                self.assertIn(its_own, report)
                self.assertNotIn(the_other, report)

    def test_an_edited_task_moved_to_another_project(self):
        self._open('task_planning', 'All')
        self._press('edit_task_planning')
        self.app.selectbox(key='edit_task_project').set_value('Ablage')
        [save] = [b for b in self.app.button if b.label == 'Save Changes']
        save.click()
        self._run()
        self.assertEqual([t['id'] for t in self._projects('Ablage')[0]['tasks']], [self.two])
        self._first_is_untouched()


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestMailsOfTheOtherMachine(_Scratch, unittest.TestCase):
    """
    Each machine makes the hidden project at its first mail. Once both are
    synchronised, each has two of them - and could neither assign nor delete
    the mails the other had fetched.
    """

    def setUp(self):
        super().setUp()
        self.tracker.add_main_project('hide')
        today = date.today().isoformat()
        self.tracker.add_task('hide', 'Own mail', due_date=today)
        # What the other machine sends for a mail it fetched.
        apply_ops(self.tracker.data, [
            {'s': 1, 'op': 'project.create', 'uid': 'a' * 16, 'f': {'name': 'hide', 'status': 'open'}},
            {'s': 2, 'op': 'task.create', 'uid': 'b' * 16, 'project': 'a' * 16,
             'f': {'task_name': 'Mail from there', 'status': 'open', 'due_date': today}}])
        self.tracker._save_data()
        self.own, self.theirs = (p['tasks'][0]['id'] for p in self._projects('hide'))

        self.app = AppTest.from_file(VIEW, default_timeout=60)
        self.app.session_state['menu'] = 'email_assignment'
        self.app.session_state['email_fetched'] = True
        self._run()

    def _run(self):
        self.app.run()
        self.assertFalse(self.app.exception, [e.value for e in self.app.exception])
        self.assertFalse(self.app.error, [e.value for e in self.app.error])

    def _still_there(self):
        return [t['id'] for p in self._projects('hide') for t in p['tasks']]

    def test_can_be_assigned(self):
        self.app.selectbox(key='move_email_%d' % self.theirs).set_value('Ablage')
        self._run()
        self.assertEqual([t['id'] for t in self._projects('Ablage')[0]['tasks']], [self.theirs])
        self.assertEqual(self._still_there(), [self.own])

    def test_can_be_deleted(self):
        self.app.button(key='del_email_%d' % self.theirs).click()
        self._run()
        self.app.button(key='confirm_del_yes_%d' % self.theirs).click()
        self._run()
        self.assertEqual(self._still_there(), [self.own])

    def test_can_be_edited(self):
        self.app.text_input(key='email_task_name_%d' % self.theirs).set_value('Call back')
        self._run()
        self.assertEqual(self._task(self.theirs)['task_name'], 'Call back')
        self.assertEqual(self._task(self.own)['task_name'], 'Own mail')


if __name__ == '__main__':
    unittest.main()
