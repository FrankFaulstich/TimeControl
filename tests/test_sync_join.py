"""
Joining a sync account with a document that was not kept in step (issue #720).

Several machines and one server, all in this process. Every machine has a
configuration directory and a data.json of its own, and goes through the same
sequence as a redraw of the interface: bring_up_to_date(), then a cycle of the
worker, which is not started here but called.
"""
import contextlib
import copy
import json
import os
import random
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from tests.streamlit_support import importing_streamlit, streamlit_installed
from tt import sync_client, sync_crypto, sync_engine, sync_secret
from tt.filelock import LockTimeout
from tt.sync_apply import TASK_FIELDS, seed_operations
from tt.sync_outbox import Outbox
from tt.TimeTracker import TimeTracker

# None where streamlit is not installed, and only there (issue #669).
AppTest = None
if streamlit_installed():
    with importing_streamlit():
        from streamlit.testing.v1 import AppTest

VIEW = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'sl', 'SL_Menu.py'))
FAST = {'n': 2 ** 4, 'r': 8, 'p': 1}
SALT = 'ab' * 16


class Account:
    """The server's side of one account, for any number of devices."""

    def __init__(self, page=500):
        self.log, self.counters, self.page = [], {}, page
        self.snapshot = None
        self.pushed = 0
        self.fail_after = None      # answers this many pulls, then none

    def head(self):
        return {'ok': True, 'head': len(self.log)}

    def _read(self, since, without=None):
        covers = self.snapshot['seq'] if self.snapshot else 0
        reply = {'ok': True, 'head': len(self.log), 'ops': [], 'more': False,
                 'snapshot_seq': covers, 'needs_snapshot': since < covers}
        if since >= covers:
            found = [op for op in self.log if op['s'] > since and op['dev'] != without]
            reply.update(ops=copy.deepcopy(found[:self.page]), more=len(found) > self.page)
        return reply

    def push(self, device, since, ops):
        assigned, dups = [], []
        for op in ops:
            if op['lc'] <= self.counters.get(device, 0):
                dups.append(op['lc'])
                continue
            self.counters[device] = op['lc']
            self.log.append(dict(copy.deepcopy(op), s=len(self.log) + 1, dev=device))
            assigned.append([op['lc'], len(self.log)])
            self.pushed += 1
        return dict(self._read(since, without=device), assigned=assigned, dups=dups)

    def pull(self, since, limit=500):
        if self.fail_after is not None:
            if not self.fail_after:
                return {'ok': False, 'error': 'unreachable'}
            self.fail_after -= 1
        return self._read(since)

    def get_snapshot(self):
        if not self.snapshot:
            return {'ok': False, 'error': 'no_snapshot'}
        return dict(copy.deepcopy(self.snapshot), ok=True, head=len(self.log))

    def put_snapshot(self, seq, document):
        if seq != len(self.log):
            return {'ok': False, 'error': 'not_at_head'}
        if self.snapshot and seq <= self.snapshot['seq']:
            return {'ok': False, 'error': 'not_newer'}
        self.snapshot = {'seq': seq, 'document': copy.deepcopy(document)}
        return {'ok': True, 'snapshot_seq': seq}


class Device:

    def __init__(self, name, account, passphrase=None, data=None, user='tester'):
        self.name, self.account, self.user = name, account, user
        self.folder = tempfile.mkdtemp(prefix='tc-join-%s-' % name)
        self.path = os.path.join(self.folder, 'data.json')
        self.config_dir = os.path.join(self.folder, 'config')
        self.server = 'https://example.invalid/tc'
        self.signed_in = True
        os.makedirs(self.config_dir)
        if data is not None:
            self.put_file(data)
        self.settings = {'enabled': True, 'base_url': 'https://example.invalid/tc'}
        with self:
            if passphrase:
                self.settings['e2ee'] = {'enabled': True, 'salt': SALT, 'kdf': dict(FAST)}
                key = sync_crypto.derive_key(passphrase, bytes.fromhex(SALT), **FAST)
                sync_secret._remember(key, bytes.fromhex(SALT), FAST, user)
            self.tracker = TimeTracker(self.path, op_outbox=Outbox())

    def __enter__(self):
        account, identity = self.account, (self.name * 16)[:16]
        self._held = contextlib.ExitStack()
        for name, value in (
                ('config_dir', lambda: self.config_dir),
                ('head', account.head),
                ('push', lambda since, ops: self.asked(account.push, identity, since, ops)),
                ('pull', lambda *args: self.asked(account.pull, *args)),
                ('get_snapshot', account.get_snapshot),
                ('put_snapshot', account.put_snapshot),
                ('device_identity', lambda: {'device_uid': identity}),
                ('load_credentials', lambda: {
                    'token': 't', 'username': self.user,
                    'base_url': self.server} if self.signed_in else None)):
            self._held.enter_context(mock.patch.object(sync_client, name, value))
        # The switch is noted per folder the program runs in.
        self._held.enter_context(mock.patch.object(
            sync_engine, '_installation', lambda: self.folder))
        self._held.enter_context(mock.patch.object(sync_engine, '_loop', lambda stop: None))
        self._held.enter_context(mock.patch.object(
            sync_engine, '_reread_settings', lambda: {'sync': self.settings}))
        self._held.enter_context(mock.patch.object(
            sync_engine, '_config_seen', {'sync': self.settings}))
        return self

    def __exit__(self, *exc):
        self._held.close()

    def asked(self, call, *args):
        return call(*args) if self.signed_in else {'ok': False, 'error': 'not_signed_in'}

    def redraw(self):
        with self:
            self.tracker.op_outbox = Outbox() if self.settings['enabled'] else None
            self.tracker.reload_data()
            return sync_engine.bring_up_to_date(self.tracker, {'sync': self.settings})

    def cycle(self):
        with self:
            sync_engine.write_state({'next_attempt': 0})
            return sync_engine.run_cycle(Outbox())

    def sync(self, rounds=4):
        for _ in range(rounds):
            self.redraw()
            outcome = self.cycle()
        self.redraw()
        return outcome

    def switch(self, on):
        self.settings['enabled'] = on
        self.redraw()

    def do(self, method, *args, **kwargs):
        with self:
            return getattr(self.tracker, method)(*args, **kwargs)

    def file(self):
        with open(self.path, encoding='utf-8') as f:
            return json.load(f)

    def put_file(self, data):
        with open(self.path + '.new', 'w', encoding='utf-8') as f:
            json.dump(data, f)
        os.replace(self.path + '.new', self.path)

    def state(self):
        with self:
            return sync_engine.read_state()

    def queued(self):
        with self:
            return Outbox().pending()

    def tasks(self):
        """{name: the task, with its project's name}, from the file."""
        return {t['task_name']: dict(t, project=p['main_project_name'])
                for p in self.file()['projects'] for t in p['tasks']}

    def content(self):
        """What has to be the same on every machine."""
        return {p['uid']: (p['main_project_name'], p['status'], {
            t['uid']: ({k: t.get(k) for k in TASK_FIELDS},
                       {e['uid']: (e['start_time'], e.get('end_time'))
                        for e in t['time_entries']})
            for t in p['tasks']}) for p in self.file()['projects']}


class JoinTestCase(unittest.TestCase):

    PASSPHRASE = None

    def setUp(self):
        self.addCleanup(sync_engine._wake.clear)
        self.addCleanup(sync_engine.stop)
        self.account = Account()
        self.a = self.device('a')
        self.a.do('add_main_project', 'Work')
        self.a.do('add_task', 'Work', 'Report', note='first', priority=1)
        self.a.do('add_task', 'Work', 'Letter', note='first')
        self.a.sync()

    def device(self, name, data=None, **kwargs):
        device = Device(name, kwargs.pop('account', self.account),
                        kwargs.pop('passphrase', self.PASSPHRASE), data, **kwargs)
        self.addCleanup(shutil.rmtree, device.folder, ignore_errors=True)
        return device

    def without_sync(self, name, data):
        """A TimeControl that has never been signed in anywhere."""
        device = self.device(name, data)
        device.settings['enabled'] = False
        device.redraw()
        return device

    def settle(self, *devices):
        for _ in range(3):
            for device in devices:
                device.sync(2)
        for device in devices:
            self.assertIsNone(device.state()['last_error'], device.name)
            self.assertEqual(device.queued(), [], device.name)
            self.assertEqual(device.content(), devices[0].content(), device.name)

    def moves_on(self):
        """What happens to the two tasks after the copy was made."""
        self.a.do('update_task', 'Work', 'Report', note='second', priority=7)
        self.a.do('close_task', 'Work', 'Letter')
        self.a.sync()

    def expect_the_newer_values(self, *devices):
        for device in devices:
            self.assertEqual(device.tasks()['Report']['note'], 'second', device.name)
            self.assertEqual(device.tasks()['Report']['priority'], 7, device.name)
            self.assertEqual(device.tasks()['Letter']['status'], 'closed', device.name)


class TestFirstSignIn(JoinTestCase):

    def test_an_empty_account_gets_the_whole_document(self):
        """As it always has: the same operations, in the same order."""
        account = Account()
        b = self.device('b', data=self.a.file(), account=account)
        # Not in step with this account, whatever the file was before.
        b.redraw()
        b.cycle()
        b.redraw()
        self.assertEqual([{k: v for k, v in op.items() if k not in ('lc', 'at')}
                          for op in b.queued()],
                         [{k: v for k, v in op.items() if v is not None}
                          for op in seed_operations(b.file(), only_new=True)])
        self.assertEqual(b.state()['replaced'], [])
        self.assertFalse(os.path.exists(os.path.join(b.folder, 'before-sync')))

    def test_an_older_copy_does_not_replace_newer_values(self):
        older = self.a.file()
        self.moves_on()
        b = self.device('b', data=older)
        self.settle(b, self.a)
        self.expect_the_newer_values(self.a, b)

    def test_nor_does_one_that_says_nothing_about_synchronisation(self):
        older = self.a.file()
        older.pop('_sync_seq')
        self.moves_on()
        b = self.device('b', data=older)
        self.settle(b, self.a)
        self.expect_the_newer_values(self.a, b)

    def test_nothing_known_is_sent_back(self):
        older = self.a.file()
        self.moves_on()
        before = len(self.account.log)
        b = self.device('b', data=older)
        b.sync()
        self.assertEqual(len(self.account.log), before)

    def test_what_only_the_new_device_has_reaches_the_others(self):
        copied = self.without_sync('b', self.a.file())
        copied.do('add_task', 'Work', 'Only here', note='mine')
        copied.do('start_work', 'Work', 'Report')
        copied.do('stop_work')
        copied.do('add_main_project', 'Private')
        copied.do('add_task', 'Private', 'Garden')
        self.moves_on()
        copied.settings['enabled'] = True
        self.settle(copied, self.a)
        tasks = self.a.tasks()
        self.assertEqual(tasks['Only here']['note'], 'mine')
        self.assertEqual(tasks['Garden']['project'], 'Private')
        self.assertEqual(len(tasks['Report']['time_entries']), 1)
        self.expect_the_newer_values(self.a, copied)

    def test_a_deletion_made_before_reaches_the_others(self):
        copied = self.without_sync('b', self.a.file())
        copied.do('delete_task', 'Work', 'Letter')
        copied.settings['enabled'] = True
        self.settle(copied, self.a)
        self.assertNotIn('Letter', self.a.tasks())

    def test_what_was_deleted_elsewhere_does_not_come_back(self):
        older = self.a.file()
        self.a.do('delete_task', 'Work', 'Letter')
        self.a.sync()
        b = self.device('b', data=older)
        self.settle(b, self.a)
        self.assertNotIn('Letter', self.a.tasks())

    def test_a_task_made_into_a_project_keeps_its_hours(self):
        """
        The copy has the task deleted and its hours in a new one. The server
        still has them in the old one, and deletes them with it.
        """
        self.a.do('start_work', 'Work', 'Report')
        self.a.do('stop_work')
        self.a.sync()
        older = self.a.file()
        older.pop('_sync_seq')      # so that nothing is noted
        copied = self.without_sync('b', older)
        copied.do('promote_task_to_project', 'Work', 'Report')
        copied.settings['enabled'] = True
        self.settle(copied, self.a)
        self.assertNotIn('Report', self.a.tasks())
        self.assertEqual([len(t['time_entries']) for p in self.a.file()['projects']
                          if p['main_project_name'] == 'Report' for t in p['tasks']], [1])

    def test_a_task_moved_out_of_a_project_deleted_here_stays(self):
        older = self.a.file()
        older.pop('_sync_seq')
        copied = self.without_sync('b', older)
        copied.do('add_main_project', 'New')
        copied.do('move_task', 'Work', 'Report', 'New')
        copied.do('delete_main_project', 'Work')
        copied.settings['enabled'] = True
        self.settle(copied, self.a)
        self.assertEqual(self.a.tasks()['Report']['project'], 'New')
        self.assertNotIn('Letter', self.a.tasks())

    def test_a_change_queued_before_the_first_sign_in_is_sent(self):
        b = self.device('b', data=self.a.file())
        with b:
            b.tracker.op_outbox = Outbox()
            b.tracker.update_task('Work', 'Report', note='queued')
        self.settle(b, self.a)
        self.assertEqual(self.a.tasks()['Report']['note'], 'queued')

    def test_a_change_queued_before_survives_an_interruption(self):
        """
        What was queued is replaced by what is offered. Tried again, that is
        not to be taken for what an older version offered.
        """
        b = self.device('b', data=self.a.file())
        b.do('update_task', 'Work', 'Report', note='queued')
        b.do('add_main_project', 'New')
        b.do('move_task', 'Work', 'Letter', 'New')
        b.redraw()
        b.cycle()
        real = sync_engine.write_state

        def fails_at_the_end(changes, required=False):
            if callable(changes):
                raise OSError('full')
            return real(changes, required)
        with mock.patch.object(sync_engine, 'write_state', fails_at_the_end):
            self.assertEqual(b.redraw()['save_error'], 'full')
        self.settle(b, self.a)
        self.assertEqual(self.a.tasks()['Report']['note'], 'queued')
        self.assertEqual(self.a.tasks()['Letter']['project'], 'New')

    def test_time_on_a_task_nobody_knows_yet_is_not_reported_as_lost(self):
        copied = self.without_sync('b', self.a.file())
        copied.do('add_task', 'Work', 'Only here')
        with copied:
            copied.tracker.op_outbox = Outbox()
            copied.tracker.start_work('Work', 'Only here')
            copied.tracker.stop_work()
        copied.settings['enabled'] = True
        copied.sync()
        self.a.cycle()
        self.assertEqual(self.a.redraw()['applied']['discarded_time'], 0)
        self.settle(copied, self.a)
        self.assertEqual(len(self.a.tasks()['Only here']['time_entries']), 1)

    def test_a_queued_conversion_does_not_lose_the_hours(self):
        """
        The queue moves the hours to a task the server does not know, and then
        deletes the one they were in. Sent before the new task, nobody but
        this device would have them.
        """
        self.a.do('start_work', 'Work', 'Report')
        self.a.do('stop_work')
        self.a.sync()
        b = self.device('b', data=self.a.file())
        with b:
            b.tracker.op_outbox = Outbox()
            b.tracker.promote_task_to_project('Work', 'Report')
        self.settle(b, self.a)
        self.assertEqual([len(t['time_entries']) for p in self.a.file()['projects']
                          if p['main_project_name'] == 'Report' for t in p['tasks']], [1])

    def test_a_finished_entry_is_never_seen_running(self):
        """
        What is offered goes up in batches. A machine that fetches between two
        of them would take an entry whose end is still to come for a session
        in progress, and end the one somebody is working in.
        """
        account = Account()
        b = self.device('b', account=account)
        b.do('add_main_project', 'P')
        b.do('add_task', 'P', 'T')
        for _ in range(3):
            b.do('start_work', 'P', 'T')
            b.do('stop_work')
        c = self.device('c', data=b.file(), account=account)
        c.redraw()
        c.cycle()
        c.redraw()
        added = [op for op in c.queued() if op['op'] == 'entry.add']
        self.assertEqual(len(added), 3)
        for op in added:
            self.assertIn('end', op)

    def test_two_devices_filling_an_empty_account_keep_the_newer_values(self):
        """The second reads the log while the first is still sending."""
        older = self.a.file()
        self.moves_on()
        account = Account()
        n, o = (self.device('n', data=self.a.file(), account=account),
                self.device('o', data=older, account=account))
        n.redraw()
        n.cycle()
        n.redraw()
        with mock.patch.object(sync_client, 'MAX_OPS_PER_CALL', 2):
            n.cycle()           # the project and the first task
            o.redraw()
            o.cycle()
            o.redraw()
            for _ in range(5):
                n.cycle()
        self.settle(n, o)
        self.expect_the_newer_values(n, o)

    def copies_of_a_running_session(self):
        """Two, both of which have read an empty account; ended on the second."""
        self.a.do('start_work', 'Work', 'Report')
        account = Account()
        n, o = (self.device(name, data=self.a.file(), account=account) for name in 'no')
        for device in (n, o):
            device.switch(False)
        o.do('stop_work')
        return n, o

    def both_join_at_once(self, *devices):
        for device in devices:
            device.switch(True)
            device.cycle()
        for device in devices:
            device.redraw()

    def test_two_devices_filling_an_empty_account_keep_the_end_of_a_session(self):
        n, o = self.copies_of_a_running_session()
        ended = o.tasks()['Report']['time_entries'][0]['end_time']
        self.both_join_at_once(n, o)
        n.cycle()
        self.settle(o, n)
        self.assertEqual(n.tasks()['Report']['time_entries'][0].get('end_time'), ended)

    def test_also_when_the_other_has_made_something_else_of_the_task(self):
        n, o = self.copies_of_a_running_session()
        ended = o.tasks()['Report']['time_entries'][0]['end_time']
        n.do('promote_task_to_project', 'Work', 'Report')
        self.both_join_at_once(n, o)
        o.cycle()
        self.settle(n, o)
        self.assertEqual([e.get('end_time') for e in o.tasks()['General']['time_entries']],
                         [ended])

    def test_a_third_device_filling_it_does_not_bring_back_its_old_values(self):
        account = Account()
        n, o, p = (self.device(name, data=self.a.file(), account=account) for name in 'nop')
        for device in (n, o, p):
            device.redraw()
            device.cycle()
            device.redraw()
        n.cycle()
        n.redraw()
        with mock.patch.object(sync_client, 'MAX_OPS_PER_CALL', 1):
            o.cycle()           # has read what n sent, and most still to send
            o.redraw()
            n.do('update_task', 'Work', 'Letter', note='newest')
            n.cycle()
            for _ in range(3):
                p.cycle()
                p.redraw()
            o.cycle()
            o.redraw()
        self.settle(n, o, p)
        self.assertEqual(o.tasks()['Letter']['note'], 'newest')
        self.assertEqual(o.state()['settled'], [])

    def test_time_booked_elsewhere_on_a_task_that_is_gone_here_is_reported(self):
        """How much of it this file has ever held, nobody knows."""
        copied = self.without_sync('b', self.a.file())
        copied.do('delete_task', 'Work', 'Report')
        self.a.do('start_work', 'Work', 'Report')
        self.a.do('stop_work')
        self.a.sync()
        copied.settings['enabled'] = True
        copied.redraw()
        copied.cycle()
        self.assertEqual(copied.redraw()['applied']['discarded_time'], 1)

    def test_a_session_ended_here_is_ended_everywhere(self):
        self.a.do('start_work', 'Work', 'Report')
        self.a.sync()
        copied = self.without_sync('b', self.a.file())
        copied.do('stop_work')
        copied.settings['enabled'] = True
        self.settle(copied, self.a)
        self.assertIn('end_time', self.a.tasks()['Report']['time_entries'][0])

    def test_an_old_running_session_does_not_end_the_one_in_progress(self):
        copied = self.without_sync('b', self.a.file())
        copied.do('start_work', 'Work', 'Letter')
        self.a.do('start_work', 'Work', 'Report')
        self.a.sync()
        started = self.a.tasks()['Report']['time_entries'][0]['start_time']
        copied.settings['enabled'] = True
        self.settle(copied, self.a)
        self.assertNotIn('end_time', self.a.tasks()['Report']['time_entries'][0])
        self.assertEqual(self.a.tasks()['Letter']['time_entries'][0]['end_time'], started)


class TestNothingIsSentBeforeTheLogIsRead(JoinTestCase):

    def test_the_first_cycle_only_reads(self):
        b = self.device('b', data=self.a.file())
        b.do('add_task', 'Work', 'New')
        before = len(self.account.log)
        self.assertTrue(b.cycle()['ok'])       # quicker than the first redraw
        self.assertTrue(b.cycle()['ok'])
        self.assertEqual(len(self.account.log), before)
        self.settle(b, self.a)
        self.assertIn('New', self.a.tasks())

    def test_a_long_log_is_fetched_in_pieces_and_nothing_applied_before_the_last(self):
        for number in range(12):
            self.a.do('add_task', 'Work', 'T%d' % number)
        self.a.sync()
        self.account.page = 3
        b = self.device('b')
        with mock.patch.object(sync_engine, 'MAX_PAGES_PER_CYCLE', 2):
            b.redraw()
            outcome = b.cycle()
            self.assertTrue(outcome['more'] and outcome['progressed'])
            with b:
                self.assertFalse(sync_engine.inbox_waiting())
            self.assertIsNone(b.redraw()['applied'])
            self.assertEqual(b.file()['projects'], [])
            self.settle(b, self.a)

    def test_a_connection_lost_on_the_way_goes_on_where_it_stopped(self):
        self.account.page = 1
        b = self.device('b')
        b.redraw()
        self.account.fail_after = 2
        self.assertEqual(b.cycle()['error'], 'unreachable')
        got = b.state()['join']['got']
        self.assertGreater(got, 0)
        self.account.fail_after = None
        with mock.patch.object(self.account, 'pull', wraps=self.account.pull) as pull:
            b.cycle()
        self.assertEqual(pull.call_args_list[0].args[0], got)
        self.settle(b, self.a)

    def test_a_page_cut_off_while_it_was_written_is_fetched_again(self):
        """
        Half a line stays behind after a full disk. Missing unnoticed, what was
        on that page would count as unknown to the server, and go there with
        the old values.
        """
        older = self.a.file()
        self.moves_on()
        self.account.page = 2
        b = self.device('b', data=older)
        b.redraw()
        real = sync_engine._append_inbox

        def torn(record):
            if record.get('since') != 2:
                return real(record)
            with open(sync_engine.inbox_path(), 'a', encoding='utf-8') as f:
                f.write(json.dumps(record)[:40])
            raise OSError('disk full')
        with mock.patch.object(sync_engine, '_append_inbox', torn):
            self.assertEqual(b.cycle()['error'], 'local_io')
        self.settle(b, self.a)
        self.expect_the_newer_values(b, self.a)

    def test_a_page_that_is_missing_all_the_same_is_noticed(self):
        older = self.a.file()
        self.moves_on()
        self.account.page = 2
        b = self.device('b', data=older)
        b.redraw()
        b.cycle()
        with b:
            path = sync_engine.inbox_path()
        with open(path, encoding='utf-8') as f:
            lines = f.readlines()
        with open(path, 'w', encoding='utf-8') as f:
            f.writelines(lines[:1] + lines[2:])
        self.assertIsNone(b.redraw()['applied'])
        self.settle(b, self.a)
        self.expect_the_newer_values(b, self.a)

    def test_the_log_is_not_applied_a_second_time(self):
        """
        The program ended after joining was recorded, before what had been
        fetched was removed. Hours moved out of a task that was deleted
        afterwards would go with it.
        """
        self.a.do('start_work', 'Work', 'Report')
        self.a.do('stop_work')
        self.a.sync()
        self.a.do('promote_task_to_project', 'Work', 'Report')
        self.a.sync()
        b = self.device('b')
        b.redraw()
        b.cycle()
        with mock.patch.object(sync_engine, '_remove_inbox'):
            b.redraw()
        with b:
            self.assertTrue(sync_engine.read_inbox())
            self.assertFalse(sync_engine.inbox_waiting())
        self.settle(b, self.a)
        self.assertEqual(sum(len(t['time_entries']) for t in b.tasks().values()), 1)

    def test_signing_in_elsewhere_on_the_way_starts_over(self):
        self.account.page = 2
        b = self.device('b')
        with mock.patch.object(sync_engine, 'MAX_PAGES_PER_CYCLE', 1):
            b.redraw()
            b.cycle()
        b.account, b.user = Account(), 'somebody-else'
        b.sync()
        self.assertEqual(b.file()['projects'], [])
        self.assertEqual(b.account.log, [])

    def test_no_snapshot_is_offered_meanwhile(self):
        b = self.device('b', data=self.a.file())
        with b:
            sync_engine.write_state({'base_seq': 5, 'server_head': 5000})
            b.tracker.data['_sync_seq'] = 5
            self.assertEqual(sync_engine.offer_snapshot(b.tracker), 0)


class TestAnOlderFileOnASynchronisedDevice(JoinTestCase):

    def test_the_devices_own_newer_changes_come_back(self):
        older = self.a.file()
        self.moves_on()
        self.a.put_file(older)
        b = self.device('b')
        self.settle(self.a, b)
        self.expect_the_newer_values(self.a, b)

    def test_what_only_the_file_has_is_sent(self):
        elsewhere = self.without_sync('x', self.a.file())
        elsewhere.do('add_task', 'Work', 'On the train')
        self.moves_on()
        for stamped in (True, False):
            with self.subTest(stamped=stamped):
                data = elsewhere.file()
                if not stamped:
                    data.pop('_sync_seq')
                    data.pop('_while_off')
                self.a.put_file(data)
                b = self.device('b' if stamped else 'c')
                self.settle(self.a, b)
                self.assertIn('On the train', b.tasks())
                self.expect_the_newer_values(self.a, b)

    def test_changes_noted_in_an_older_file_do_not_count(self):
        """They were sent when synchronisation was switched on again."""
        self.a.switch(False)
        self.a.do('update_task', 'Work', 'Report', note='while off')
        older = self.a.file()
        self.a.switch(True)
        self.a.sync()
        self.moves_on()
        self.a.put_file(older)
        self.settle(self.a, self.device('b'))
        self.expect_the_newer_values(self.a)

    def test_a_file_put_in_place_right_after_joining_is_noticed_too(self):
        """At a moment when nothing has been applied yet."""
        account = Account()
        b = self.device('b', account=account)
        b.redraw()
        b.cycle()
        b.redraw()
        self.assertEqual(b.state()['base_seq'], 0)
        data = self.a.file()
        data.pop('_sync_seq')
        b.put_file(data)
        b.sync()
        c = self.device('c', account=account)
        self.settle(b, c)
        self.assertEqual(sorted(c.tasks()), ['Letter', 'Report'])

    def test_what_is_still_queued_is_newer_than_the_file(self):
        """The file has the task, the queue what was done to it afterwards."""
        self.account.fail_after = 0
        self.a.do('add_task', 'Work', 'New', note='one')
        self.a.do('start_work', 'Work', 'New')
        older = self.a.file()
        self.a.do('stop_work')
        self.a.do('update_task', 'Work', 'New', note='two')
        self.a.put_file(older)
        self.account.fail_after = None
        self.a.switch(False)
        self.a.switch(True)
        b = self.device('b')
        self.settle(self.a, b)
        self.assertEqual(b.tasks()['New']['note'], 'two')
        self.assertIn('end_time', b.tasks()['New']['time_entries'][0])

    def queued_on_a_task_the_file_does_not_have(self, file):
        self.a.do('add_task', 'Work', 'Later')
        self.a.do('start_work', 'Work', 'Later')
        b = self.device('b')
        self.settle(self.a, b)
        self.a.do('stop_work')
        self.a.do('start_work', 'Work', 'Later')
        self.a.do('stop_work')
        self.a.do('update_task', 'Work', 'Later', note='typed before')
        self.a.do('add_task', 'Work', 'Later still')
        self.a.put_file(file)
        self.settle(self.a, b)
        for device in (self.a, b):
            later = device.tasks()['Later']
            self.assertEqual(later['note'], 'typed before')
            self.assertEqual([bool(e.get('end_time')) for e in later['time_entries']],
                             [True, True])
            self.assertIn('Later still', device.tasks())

    def test_work_queued_on_a_task_the_file_does_not_have_is_sent(self):
        self.queued_on_a_task_the_file_does_not_have(self.a.file())

    def test_also_when_the_file_is_empty(self):
        self.queued_on_a_task_the_file_does_not_have({'projects': [], 'next_id': 1})

    def test_and_reported_if_the_task_is_gone_everywhere(self):
        older = self.a.file()
        self.a.do('add_task', 'Work', 'Later')
        b = self.device('b')
        self.settle(self.a, b)
        self.a.do('start_work', 'Work', 'Later')
        self.a.do('stop_work')
        b.do('delete_task', 'Work', 'Later')
        b.sync()
        self.a.put_file(older)
        self.a.redraw()
        self.a.cycle()
        self.assertEqual(self.a.redraw()['applied']['discarded_time'], 1)

    def test_a_file_from_before_the_account_was_created_anew(self):
        """Its position is further on than the new log has got."""
        for number in range(9):
            self.a.do('update_task', 'Work', 'Report', priority=number)
        self.a.do('add_task', 'Work', 'Only in the file')
        self.a.sync()
        older = self.a.file()
        self.a.do('delete_task', 'Work', 'Only in the file')
        new = Account()
        b = self.device('b', account=new, data=dict(self.a.file(), _deleted=[]))
        b.sync()
        self.a.account = new
        self.settle(self.a, b)
        self.assertGreater(older['_sync_seq'], self.a.state()['base_seq'])
        b.do('update_task', 'Work', 'Report', note='newest')
        self.settle(b, self.a)
        self.a.put_file(older)
        self.settle(self.a, b)
        self.assertEqual(self.a.tasks()['Report']['note'], 'newest')

    def test_a_deleted_file_is_filled_again(self):
        os.remove(self.a.path)
        with self.a:
            self.a.tracker = TimeTracker(self.a.path, op_outbox=Outbox())
        self.a.sync()
        self.assertEqual(sorted(self.a.tasks()), ['Letter', 'Report'])

    def test_a_process_that_read_the_file_a_moment_too_early_does_not_join(self):
        with self.a:
            stale = TimeTracker(self.a.path, op_outbox=Outbox())
        b = self.device('b')
        b.sync()
        b.do('update_task', 'Work', 'Report', note='from b')
        b.sync()
        self.a.sync()
        with self.a:
            self.assertFalse(sync_engine.align_cursor(stale))
            self.assertIsNone(sync_engine.read_state()['join'])

    def test_a_replayed_operation_is_still_noticed(self):
        """Only with encryption: without it the device stamp proves nothing."""
        if not self.PASSPHRASE:
            return
        older = self.a.file()
        self.moves_on()
        self.account.log.append(dict(self.account.log[0], s=len(self.account.log) + 1))
        self.account.snapshot = None
        self.a.put_file(older)
        self.a.redraw()
        self.assertEqual(self.a.cycle()['error'], 'e2ee_out_of_order')


class TestSwitchedOffAndOnAgain(JoinTestCase):

    def setUp(self):
        super().setUp()
        self.b = self.device('b')
        self.settle(self.a, self.b)

    def test_only_what_was_changed_is_sent(self):
        self.a.switch(False)
        self.a.do('update_task', 'Work', 'Letter', note='while off')
        self.b.do('update_task', 'Work', 'Report', note='elsewhere')
        self.b.do('update_task', 'Work', 'Letter', priority=9)
        self.b.sync()
        self.a.switch(True)
        self.settle(self.a, self.b)
        self.assertEqual(self.b.tasks()['Report']['note'], 'elsewhere')
        self.assertEqual(self.b.tasks()['Letter']['note'], 'while off')
        self.assertEqual(self.b.tasks()['Letter']['priority'], 9)
        self.assertEqual(self.a.state()['replaced'], [])
        self.assertNotIn('_while_off', self.a.file())

    def test_a_field_changed_on_both_goes_to_the_later_one(self):
        self.a.switch(False)
        self.a.do('update_task', 'Work', 'Report', note='while off')
        self.b.do('update_task', 'Work', 'Report', note='elsewhere')
        self.b.sync()
        self.a.switch(True)
        self.settle(self.a, self.b)
        self.assertEqual(self.b.tasks()['Report']['note'], 'while off')

    def test_every_kind_of_change_arrives(self):
        a, b = self.a, self.b
        a.do('add_task', 'Work', 'Third')
        a.do('start_work', 'Work', 'Report')
        self.settle(a, b)
        a.switch(False)
        a.do('stop_work')
        a.do('start_work', 'Work', 'Letter')
        a.do('stop_work')
        a.do('rename_main_project', 'Work', 'Office')
        a.do('add_main_project', 'New')
        a.do('move_task', 'Office', 'Letter', 'New')
        a.do('delete_task', 'Office', 'Third')
        a.do('promote_task_to_project', 'Office', 'Report')
        a.switch(True)
        self.settle(a, b)
        tasks = b.tasks()
        self.assertEqual(tasks['Letter']['project'], 'New')
        self.assertEqual(len(tasks['Letter']['time_entries']), 1)
        self.assertNotIn('Third', tasks)
        names = {p['main_project_name']: p for p in b.file()['projects']}
        self.assertEqual(sorted(names), ['New', 'Office', 'Report'])
        entries = names['Report']['tasks'][0]['time_entries']
        self.assertEqual(len(entries), 1)
        self.assertIn('end_time', entries[0])

    def test_also_when_a_snapshot_has_replaced_the_log_meanwhile(self):
        self.a.switch(False)
        self.a.do('update_task', 'Work', 'Letter', note='while off')
        self.b.do('update_task', 'Work', 'Report', note='elsewhere')
        self.b.sync()
        with mock.patch.object(sync_engine, 'SNAPSHOT_EVERY', 1):
            self.b.sync()
        self.assertEqual(self.account.snapshot['seq'], len(self.account.log))
        self.a.switch(True)
        self.settle(self.a, self.b)
        self.assertEqual(self.b.tasks()['Report']['note'], 'elsewhere')
        self.assertEqual(self.b.tasks()['Letter']['note'], 'while off')

    def hours(self, device, name):
        return [e for t, task in device.tasks().items() if task['project'] == name or t == name
                for e in task['time_entries']]

    def worked_on_report(self):
        self.a.do('start_work', 'Work', 'Report')
        self.a.do('stop_work')
        self.settle(self.a, self.b)

    def test_a_deletion_before_the_log_is_read_takes_nothing_along(self):
        """
        The task was moved while off, its old project deleted when on again
        but not in step yet. Sent in that order the task goes with it.
        """
        self.worked_on_report()
        self.a.do('add_main_project', 'Other')
        self.settle(self.a, self.b)
        self.a.switch(False)
        self.a.do('move_task', 'Work', 'Report', 'Other')
        self.a.switch(True)
        self.a.do('delete_main_project', 'Work')
        self.settle(self.a, self.b)
        self.assertEqual(list(self.b.tasks()), ['Report'])
        self.assertEqual(len(self.hours(self.b, 'Report')), 1)

    def test_moved_back_while_the_first_move_is_still_queued(self):
        self.worked_on_report()
        self.a.do('add_main_project', 'Other')
        self.settle(self.a, self.b)
        self.a.do('move_task', 'Work', 'Report', 'Other')
        self.a.switch(False)
        self.a.do('move_task', 'Other', 'Report', 'Work')
        self.a.do('delete_main_project', 'Other')
        self.a.switch(True)
        self.settle(self.a, self.b)
        self.assertEqual(self.b.tasks()['Report']['project'], 'Work')
        self.assertEqual(len(self.hours(self.b, 'Report')), 1)

    def test_made_into_a_task_and_back_into_a_project(self):
        """The first of it queued, the second while off."""
        self.a.do('add_main_project', 'Old')
        self.a.do('add_task', 'Old', 'General')
        self.a.do('start_work', 'Old', 'General')
        self.a.do('stop_work')
        self.settle(self.a, self.b)
        self.a.do('demote_main_project', 'Old', 'Work')
        self.a.switch(False)
        self.a.do('promote_task_to_project', 'Work', 'Old')
        self.a.switch(True)
        self.settle(self.a, self.b)
        self.assertEqual(len(self.hours(self.b, 'Old')), 1)

    def test_the_end_of_a_session_is_a_change_like_any_other(self):
        """It had been ended elsewhere, but here work went on."""
        self.a.do('start_work', 'Work', 'Report')
        self.settle(self.a, self.b)
        self.a.switch(False)
        self.b.do('start_work', 'Work', 'Letter')
        self.b.do('stop_work')
        self.b.sync()
        self.a.do('stop_work')
        (ours,) = self.a.tasks()['Report']['time_entries']
        self.a.switch(True)
        self.settle(self.a, self.b)
        (entry,) = self.b.tasks()['Report']['time_entries']
        self.assertEqual(entry['end_time'], ours['end_time'])

    def discarded(self, device):
        found = 0
        for _ in range(4):
            found += (device.redraw()['applied'] or {}).get('discarded_time', 0)
            device.cycle()
        return found

    def test_time_booked_elsewhere_on_a_task_that_is_gone_here_is_reported(self):
        self.a.switch(False)
        self.a.do('promote_task_to_project', 'Work', 'Report')
        self.b.do('start_work', 'Work', 'Report')
        self.b.do('stop_work')
        self.b.sync()
        self.a.switch(True)
        self.assertEqual(self.discarded(self.a), 1)

    def test_and_time_moved_to_where_nothing_is_any_more(self):
        self.a.do('add_main_project', 'Old')
        self.a.do('add_task', 'Old', 'General')
        self.a.do('start_work', 'Old', 'General')
        self.a.do('stop_work')
        self.settle(self.a, self.b)
        self.a.switch(False)
        self.a.do('demote_main_project', 'Old', 'Work')
        self.b.do('delete_main_project', 'Work')
        self.b.sync()
        self.a.switch(True)
        self.assertEqual(self.discarded(self.a), 1)

    def test_also_when_a_snapshot_hides_when_it_was_booked(self):
        self.a.switch(False)
        self.a.do('delete_task', 'Work', 'Report')
        self.b.do('start_work', 'Work', 'Report')
        self.b.do('stop_work')
        self.b.sync()
        with mock.patch.object(sync_engine, 'SNAPSHOT_EVERY', 1):
            self.b.sync()
        self.assertEqual(self.account.snapshot['seq'], len(self.account.log))
        self.a.switch(True)
        self.assertEqual(self.discarded(self.a), 1)

    def test_and_when_joining_is_interrupted_after_the_first_save(self):
        self.a.switch(False)
        self.a.do('start_work', 'Work', 'Report')
        self.a.do('stop_work')
        self.b.do('delete_task', 'Work', 'Report')
        self.b.sync()
        self.a.switch(True)
        self.a.cycle()
        with mock.patch.object(Outbox, 'extend', side_effect=LockTimeout('busy')):
            self.assertEqual(self.a.redraw(),
                             {'applied': None, 'save_error': None, 'busy': True})
        self.assertEqual(self.a.redraw()['applied']['discarded_time'], 1)

    def test_the_end_of_a_session_goes_before_what_is_new(self):
        """
        It may take several exchanges, and another device may look in between.
        Not knowing that the first session has ended, it would end it itself,
        when the second began, and tell everybody.
        """
        self.a.do('start_work', 'Work', 'Report')
        self.settle(self.a, self.b)
        self.a.switch(False)
        self.a.do('stop_work')
        self.a.do('start_work', 'Work', 'Letter')
        self.a.switch(True)
        self.a.cycle()
        self.a.redraw()
        self.assertEqual([op['op'] for op in self.a.queued()
                          if op['op'].startswith('entry.')][:2], ['entry.close', 'entry.add'])

    def test_a_session_ended_elsewhere_and_its_task_deleted_does_not_run_again(
            self, snapshot=False):
        self.a.do('start_work', 'Work', 'Report')
        self.settle(self.a, self.b)
        self.a.switch(False)
        self.a.do('promote_task_to_project', 'Work', 'Report')
        self.b.do('stop_work')
        ended = self.b.tasks()['Report']['time_entries'][0]['end_time']
        self.b.sync()
        if snapshot:
            with mock.patch.object(sync_engine, 'SNAPSHOT_EVERY', 1):
                self.b.sync()
            self.assertTrue(self.account.snapshot)
        self.b.do('delete_task', 'Work', 'Report')
        self.b.sync()
        self.a.switch(True)
        self.settle(self.a, self.b)
        self.assertEqual([e.get('end_time') for e in self.hours(self.b, 'Report')], [ended])

    def test_nor_when_only_a_snapshot_says_that_it_ended(self):
        self.test_a_session_ended_elsewhere_and_its_task_deleted_does_not_run_again(True)

    def test_a_change_the_queue_did_not_take_is_sent_now(self):
        """Full, or locked too long. It is in the document only."""
        with mock.patch.object(Outbox, 'append', side_effect=LockTimeout('busy')):
            self.a.do('update_task', 'Work', 'Report', note='not queued', priority=5)
            self.a.do('update_task', 'Work', 'Letter', note='not queued')
        self.a.sync()
        self.b.do('update_task', 'Work', 'Report', note='newer')
        self.b.sync()
        self.a.sync()
        self.assertEqual(self.b.tasks()['Letter']['note'], 'first')
        self.b.do('update_task', 'Work', 'Report', note='newer still')
        self.b.sync()
        self.a.switch(False)
        self.a.switch(True)
        self.settle(self.a, self.b)
        self.assertEqual(self.b.tasks()['Letter']['note'], 'not queued')
        self.assertEqual(self.b.tasks()['Report']['priority'], 5)
        self.assertEqual(self.b.tasks()['Report']['note'], 'newer still')
        self.assertNotIn('_not_sent', self.a.file())

    def not_queued(self):
        with mock.patch.object(Outbox, 'append', side_effect=LockTimeout('busy')):
            self.a.do('update_task', 'Work', 'Report', note='not queued')

    def test_but_not_over_a_newer_one(self):
        self.not_queued()
        self.a.switch(False)
        self.b.do('update_task', 'Work', 'Report', note='newer')
        self.b.sync()
        self.a.switch(True)
        self.settle(self.a, self.b)
        self.assertEqual(self.b.tasks()['Report']['note'], 'newer')
        self.assertEqual([n['count'] for n in self.a.state()['replaced']], [1])

    def test_nor_what_a_snapshot_has_put_in_its_place(self):
        self.not_queued()
        self.b.do('update_task', 'Work', 'Report', note='newer')
        self.b.sync()
        with mock.patch.object(sync_engine, 'SNAPSHOT_EVERY', 1):
            self.b.sync()
        self.a.sync()
        self.assertEqual(self.a.tasks()['Report']['note'], 'newer')
        self.a.switch(False)
        self.b.do('update_task', 'Work', 'Report', note='newest')
        self.b.sync()
        self.a.switch(True)
        self.settle(self.a, self.b)
        self.assertEqual(self.b.tasks()['Report']['note'], 'newest')

    def test_and_forgotten_once_it_is_made_again(self):
        with mock.patch.object(Outbox, 'append', side_effect=LockTimeout('busy')):
            self.a.do('update_task', 'Work', 'Report', note='not queued')
        self.assertIn('_not_sent', self.a.file())
        self.a.do('update_task', 'Work', 'Report', note='queued')
        self.assertNotIn('_not_sent', self.a.file())

    def test_the_address_spelled_differently_is_the_same_account(self):
        self.a.switch(False)
        self.a.do('update_task', 'Work', 'Report', note='while off')
        self.a.server = self.a.settings['base_url'] = 'https://Example.invalid/tc/'
        self.a.switch(True)
        self.settle(self.a, self.b)
        self.assertEqual(self.b.tasks()['Report']['note'], 'while off')

    def test_but_not_what_went_with_a_task_deleted_here(self):
        self.worked_on_report()
        self.a.switch(False)
        self.a.do('delete_task', 'Work', 'Report')
        self.a.switch(True)
        self.assertEqual(self.discarded(self.a), 0)

    def test_signed_out_and_in_again_meanwhile(self):
        """The worker already tried in between, and had nobody to ask for."""
        self.a.switch(False)
        self.a.signed_in = False
        self.a.do('update_task', 'Work', 'Report', note='while off')
        self.a.switch(True)
        self.assertEqual(self.a.cycle()['error'],
                         'not_signed_in')
        self.a.signed_in = True
        self.settle(self.a, self.b)
        self.assertEqual(self.b.tasks()['Report']['note'], 'while off')
        self.assertEqual(self.a.state()['replaced'], [])

    def test_changed_again_before_the_first_sign_in(self):
        """Queued, switched off, changed once more: the queue has the old value."""
        c = self.device('c', account=Account())
        c.do('add_main_project', 'P')
        c.do('add_task', 'P', 'T', note='queued')
        c.switch(False)
        c.do('update_task', 'P', 'T', note='later')
        c.switch(True)
        c.sync()
        self.assertEqual(c.tasks()['T']['note'], 'later')

    def test_where_only_a_server_runs_and_nobody_sees_the_switch(self):
        """
        The servers do not reach the engine at all while it is off, so neither
        the switch nor the moment is on record (issue #719).
        """
        self.a.settings['enabled'] = False
        with self.a:
            TimeTracker(self.a.path).update_task('Work', 'Letter', note='while off')
        self.b.do('update_task', 'Work', 'Report', note='elsewhere')
        self.b.sync()
        self.a.settings['enabled'] = True
        self.settle(self.a, self.b)
        self.assertEqual(self.b.tasks()['Letter']['note'], 'while off')
        self.assertEqual(self.b.tasks()['Report']['note'], 'elsewhere')

    def test_time_on_a_task_deleted_elsewhere_is_reported(self):
        self.a.switch(False)
        self.a.do('start_work', 'Work', 'Letter')
        self.a.do('stop_work')
        self.b.do('delete_task', 'Work', 'Letter')
        self.b.sync()
        self.a.switch(True)
        self.a.cycle()
        self.assertEqual(self.a.redraw()['applied']['discarded_time'], 1)
        self.settle(self.a, self.b)
        self.assertNotIn('Letter', self.a.tasks())

    def test_a_document_never_synchronised_notes_nothing(self):
        copied = self.without_sync('x', {'projects': []})
        copied.do('add_main_project', 'P')
        self.assertNotIn('_while_off', copied.file())


class TestTwoInstallationsInOneDirectory(JoinTestCase):
    """
    Each has a data.json, but how far the machine has got is noted once
    (issue #657). Whichever draws first gets what was fetched.
    """

    def setUp(self):
        super().setUp()
        self.other = self.device('a', data=self.a.file())
        self.other.config_dir = self.a.config_dir
        self.other.redraw()
        self.c = self.device('c')
        for _ in range(2):
            for device in (self.a, self.other, self.c):
                device.sync(2)

    def rounds(self):
        for _ in range(4):
            for device in (self.a, self.other, self.c):
                device.redraw()
                device.cycle()
        self.other.redraw()

    def test_a_deletion_while_off_is_not_forgotten(self):
        self.other.settings['enabled'] = False
        self.other.do('delete_task', 'Work', 'Letter')
        with self.other:
            self.other.tracker.op_outbox = None
            self.other.tracker.delete_task('Work', 'Report')
        self.other.switch(True)
        self.rounds()
        for device in (self.a, self.other, self.c):
            self.assertEqual(sorted(device.tasks()), [], device.name)

    def test_nor_a_change_although_the_other_has_moved_on(self):
        self.other.switch(False)
        self.other.do('update_task', 'Work', 'Report', note='while off')
        self.c.do('update_task', 'Work', 'Letter', note='elsewhere')
        self.c.sync()
        self.a.sync()
        self.other.switch(True)
        self.rounds()
        for device in (self.a, self.other, self.c):
            self.assertEqual(device.tasks()['Report']['note'], 'while off', device.name)
            self.assertEqual(device.tasks()['Letter']['note'], 'elsewhere', device.name)
        self.assertEqual(self.a.state()['replaced'], [])

    def rarely_drawn(self):
        """The first is refreshed all the time, the other asked now and then."""
        for _ in range(3):
            self.other.redraw()
            self.other.cycle()
            for _ in range(3):
                self.a.redraw()
                self.a.cycle()
        self.other.redraw()

    def test_what_was_fetched_for_one_waits_for_it(self):
        self.other.switch(False)
        self.other.do('update_task', 'Work', 'Report', note='while off')
        self.other.switch(True)
        self.rarely_drawn()
        self.c.sync()
        self.assertEqual(self.c.tasks()['Report']['note'], 'while off')

    def test_but_not_for_ever(self):
        self.other.switch(False)
        self.other.switch(True)
        self.other.do('update_task', 'Work', 'Report', note='while off')
        self.other.redraw()
        self.other.cycle()
        self.c.do('update_task', 'Work', 'Letter', note='elsewhere')
        self.c.sync()
        self.a.sync()
        self.assertNotEqual(self.a.tasks()['Letter']['note'], 'elsewhere')
        with mock.patch.object(sync_engine, 'KEPT_FOR', 0):
            self.a.sync()
        self.assertEqual(self.a.tasks()['Letter']['note'], 'elsewhere')

    def test_work_of_one_on_a_task_the_other_has_not_got_yet(self):
        self.c.do('add_task', 'Work', 'New')
        self.c.sync()
        self.a.sync()
        self.assertNotIn('New', self.other.tasks())
        self.a.do('start_work', 'Work', 'New')
        self.a.do('stop_work')
        for _ in range(5):
            for device in (self.other, self.a, self.c):
                device.redraw()
                device.cycle()
        for device in (self.a, self.other, self.c):
            self.assertEqual(len(device.tasks()['New']['time_entries']), 1, device.name)

    def test_an_older_session_of_one_does_not_end_the_later_one_of_the_other(self):
        """Neither is known to the server, and one document has only the first."""
        data = self.other.file()
        data['projects'][0]['tasks'][0]['time_entries'].append(
            {'uid': 'o' * 16, 'start_time': '2026-01-01T09:00:00'})
        self.other.put_file(data)
        self.a.do('start_work', 'Work', 'Letter')
        started = self.a.tasks()['Letter']['time_entries'][0]['start_time']
        with self.a:
            sync_engine.write_state({'seeded': False})
        self.other.redraw()
        self.other.cycle()
        self.other.redraw()
        self.assertEqual({op['start'][:10]: op.get('end') for op in self.other.queued()
                          if op['op'] == 'entry.add'},
                         {'2026-01-01': started, started[:10]: None})

    def test_being_behind_is_nothing_to_tell_the_user(self):
        for n in range(3):
            self.c.do('update_task', 'Work', 'Letter', note='n%d' % n)
            self.rounds()
        self.assertEqual(self.a.state()['replaced'], [])
        self.assertEqual(self.other.tasks()['Letter']['note'], 'n2')


class TestTwoMachinesWithOneFile(JoinTestCase):
    """A data.json on a shared drive; how far each has got it notes for itself."""

    def test_what_the_other_has_applied_is_no_reason_to_join(self):
        b = self.device('b', data=self.a.file())
        b.path = self.a.path
        with b:
            b.tracker = TimeTracker(b.path, op_outbox=Outbox())
        for _ in range(4):
            for device in (self.a, b):
                device.redraw()
                device.cycle()
        with mock.patch.object(sync_engine, '_start_join') as joined:
            for number in range(4):
                self.a.do('update_task', 'Work', 'Report', note='n%d' % number)
                self.a.sync(1)
                self.a.do('update_task', 'Work', 'Letter', note='n%d' % number)
                b.sync(1)
        self.assertEqual(joined.call_count, 0)
        c = self.device('c')
        self.settle(self.a, b, c)
        self.assertEqual(c.tasks()['Letter']['note'], 'n3')


class TestAfterAVersionThatSentEverything(JoinTestCase):
    """What it left behind on the disk when this one is installed."""

    def as_it_left_it(self, **changes):
        """The state file without what that version did not know."""
        with self.a:
            path = sync_engine.state_path()
        with open(path, encoding='utf-8') as f:
            state = json.load(f)
        for key in ('joined', 'marks', 'device_lc_at', 'server', 'join', 'replaced'):
            state.pop(key, None)
        state.update(changes)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(state, f)

    def test_an_offered_document_still_queued_is_not_sent(self):
        b = self.device('b')
        self.settle(self.a, b)
        older = self.a.file()
        b.do('update_task', 'Work', 'Report', note='newest')
        b.sync()
        self.as_it_left_it()
        with self.a:
            Outbox().extend(seed_operations(older), allow_overflow=True)
        self.a.do('update_task', 'Work', 'Letter', note='a change of mine')
        self.settle(self.a, b)
        self.assertEqual(b.tasks()['Report']['note'], 'newest')
        self.assertEqual(b.tasks()['Letter']['note'], 'a change of mine')

    def test_nor_lost_when_the_state_cannot_be_written(self):
        """Nothing else would tell that this device has yet to join."""
        with self.a:
            self.a.tracker.op_outbox = None
            self.a.tracker.add_task('Work', 'Only here')
            self.a.tracker.data.pop('_while_off')
            self.a.tracker._save_data()
        self.as_it_left_it()
        with self.a:
            Outbox().extend(seed_operations(self.a.file()), allow_overflow=True)
        with mock.patch.object(sync_engine, 'write_state', side_effect=OSError('full')):
            with self.a:
                self.assertRaises(OSError, sync_engine._start_join, 'older_offer')
        b = self.device('b')
        self.settle(self.a, b)
        self.assertIn('Only here', b.tasks())

    def test_notes_it_left_in_the_document_are_not_sent_again(self):
        """It knows nothing of them, and has sent all there was."""
        b = self.device('b')
        self.settle(self.a, b)
        self.a.switch(False)
        self.a.do('update_task', 'Work', 'Report', note='while off')
        notes = self.a.file()['_while_off']
        self.a.switch(True)
        self.settle(self.a, b)
        self.a.put_file(dict(self.a.file(), _while_off=notes))
        self.as_it_left_it()
        b.do('update_task', 'Work', 'Report', note='newest')
        b.sync()
        self.settle(self.a, b)
        self.assertEqual(self.a.tasks()['Report']['note'], 'newest')

    def test_a_mistyped_address_was_never_the_server(self):
        self.as_it_left_it(configured_url='https://exmaple.invalid/tc',
                           last_error='address_changed')
        self.a.redraw()
        self.a.cycle()
        self.assertIsNone(self.a.state()['join'])
        self.assertEqual(self.a.state()['server'], self.a.server)

    def test_the_server_has_moved_when_this_one_is_installed(self):
        """That version did not note whose log it read, only the setting."""
        b = self.device('b')
        self.settle(self.a, b)
        for number in range(9):
            b.do('update_task', 'Work', 'Report', priority=number)
        self.settle(b, self.a)
        self.as_it_left_it()
        new = Account()
        for number in range(20):
            b.do('add_task', 'Work', 'Task %d' % number)
        for device in (b, self.a):
            device.server, device.account = 'https://elsewhere.invalid/tc', new
            device.settings['base_url'] = device.server
        b.sync()
        self.settle(self.a, b)
        self.assertIn('Task 0', self.a.tasks())


class TestAfterAVersionThatSentEverythingSealed(TestAfterAVersionThatSentEverything):
    PASSPHRASE = 'made up for this test'

    def test_a_device_stopped_by_its_own_counters_goes_on(self):
        """It had put its cursor back to an older file's mark, but not these."""
        older = self.a.file()
        b = self.device('b')
        self.settle(self.a, b)
        b.do('update_task', 'Work', 'Report', note='from b')
        self.settle(self.a, b)
        self.as_it_left_it(base_seq=older['_sync_seq'], last_error='e2ee_out_of_order')
        self.a.put_file(older)
        self.settle(self.a, b)
        self.assertEqual(self.a.tasks()['Report']['note'], 'from b')


class TestTheUserIsTold(JoinTestCase):

    def older_with_an_edit(self):
        data = self.a.file()
        data.pop('_sync_seq')
        data['projects'][0]['tasks'][0]['note'] = 'an edit, or not'
        return data

    def test_a_copy_is_kept_and_the_number_noted(self):
        data = self.older_with_an_edit()
        b = self.device('b', data=data)
        b.sync()
        (notice,) = b.state()['replaced']
        self.assertEqual(notice['count'], 1)
        with open(notice['copy'], encoding='utf-8') as f:
            kept = json.load(f)
        self.assertEqual(kept['projects'][0]['tasks'][0]['note'], 'an edit, or not')
        self.assertEqual(os.path.dirname(notice['copy']),
                         os.path.join(b.folder, 'before-sync'))
        with b:
            sync_engine.forget_replaced(['another copy'])
            self.assertEqual(len(sync_engine.status_summary()['replaced']), 1)
            sync_engine.forget_replaced([notice['copy']])
            self.assertEqual(sync_engine.status_summary()['replaced'], [])
        self.assertTrue(os.path.exists(notice['copy']))

    def test_no_copy_when_nothing_gives_way(self):
        b = self.device('b', data=self.a.file())
        b.sync()
        self.assertEqual(b.state()['replaced'], [])
        self.assertEqual(os.path.exists(os.path.join(b.folder, 'before-sync')), False)

    def test_without_the_copy_nothing_is_changed(self):
        b = self.device('b', data=self.older_with_an_edit())
        b.redraw()
        b.cycle()
        before = b.file()
        with mock.patch.object(sync_engine.shutil, 'copy2', side_effect=OSError('full')):
            self.assertEqual(b.redraw()['save_error'], 'full')
        self.assertEqual(b.file(), before)
        self.assertEqual(b.queued(), [])
        self.assertIsNone(b.redraw()['save_error'])
        self.assertEqual(len(b.state()['replaced']), 1)

    def test_a_document_that_cannot_be_saved_is_not_queued_again_and_again(self):
        data = self.older_with_an_edit()
        data['projects'][0]['tasks'].append(
            dict(data['projects'][0]['tasks'][0], uid='n' * 16, id=99, task_name='New'))
        b = self.device('b', data=data)
        b.redraw()
        b.cycle()
        with mock.patch.object(TimeTracker, '_save_data', side_effect=OSError('read-only')):
            for _ in range(3):
                self.assertEqual(b.redraw()['save_error'], 'read-only')
        self.assertEqual(b.queued(), [])
        self.settle(b, self.a)
        self.assertIn('New', self.a.tasks())
        self.assertEqual([n['count'] for n in b.state()['replaced']], [1])
        self.assertEqual(len(os.listdir(os.path.join(b.folder, 'before-sync'))), 1)

    def test_interrupted_after_the_first_save_it_is_done_again(self):
        self.a.switch(False)
        self.a.do('update_task', 'Work', 'Report', note='while off')
        self.a.do('add_task', 'Work', 'New')
        self.a.switch(True)
        self.a.cycle()
        with mock.patch.object(Outbox, 'extend', side_effect=OSError('off')):
            self.assertEqual(self.a.redraw()['save_error'], 'off')
        self.assertEqual(self.a.queued(), [])
        b = self.device('b')
        self.settle(self.a, b)
        self.assertEqual(b.tasks()['Report']['note'], 'while off')
        self.assertIn('New', b.tasks())


class TestAReCreatedAccount(JoinTestCase):
    """The log a machine knew is gone, and another begins (issue #732)."""

    def test_a_device_that_was_behind_gets_what_the_new_log_begins_with(self):
        b = self.device('b')
        self.settle(self.a, b)
        for number in range(10):
            b.do('update_task', 'Work', 'Report', priority=number)
        self.settle(b, self.a)
        self.a.do('add_main_project', 'Added while b was away')
        self.a.sync()

        new = Account()
        self.a.account = b.account = new
        self.a.sync()
        with mock.patch.object(sync_engine, 'SNAPSHOT_EVERY', 1):
            b.sync()
            c = self.device('c', account=new)
            c.sync()
        self.settle(self.a, b, c)
        self.assertIn('Added while b was away',
                      [p['main_project_name'] for p in c.file()['projects']])

    def test_the_same_name_on_another_server_is_another_account(self):
        b = self.device('b')
        self.settle(self.a, b)
        b.do('update_task', 'Work', 'Report', note='newest')
        new = Account()
        for device in (b, self.a):
            device.server, device.account = 'https://elsewhere.invalid/tc', new
            device.settings['base_url'] = device.server
        b.sync()
        b.do('add_task', 'Work', 'Another')
        self.settle(b, self.a)
        self.assertEqual(self.a.tasks()['Report']['note'], 'newest')


class Sealed:
    PASSPHRASE = 'a shared passphrase'

    def test_nothing_readable_is_on_the_server(self):
        self.moves_on()
        self.assertTrue(self.account.log)
        self.assertTrue(all(sync_crypto.is_sealed(op) for op in self.account.log))


class TestFirstSignInSealed(Sealed, TestFirstSignIn):
    pass


class TestNothingIsSentBeforeTheLogIsReadSealed(Sealed, TestNothingIsSentBeforeTheLogIsRead):
    pass


class TestAnOlderFileOnASynchronisedDeviceSealed(Sealed, TestAnOlderFileOnASynchronisedDevice):
    pass


class TestSwitchedOffAndOnAgainSealed(Sealed, TestSwitchedOffAndOnAgain):
    pass


class TestAReCreatedAccountSealed(Sealed, TestAReCreatedAccount):

    def test_the_settings_page_does_not_promise_too_much(self):
        """The new log begins in plain text, whatever the old one was."""
        b = self.device('b')
        # Further than the new log will reach, or b could not tell them apart.
        for number in range(10):
            self.a.do('update_task', 'Work', 'Report', priority=number)
        self.settle(self.a, b)
        new = Account()
        plain = self.device('p', account=new, passphrase=None, data=self.a.file())
        plain.sync()
        self.assertFalse(any(sync_crypto.is_sealed(op) for op in new.log))
        b.account = new
        with mock.patch.object(sync_engine, 'offer_snapshot'):
            b.sync()
        with b:
            self.assertTrue(sync_engine.history_is_still_readable())
        b.sync()
        with b:
            self.assertFalse(sync_engine.history_is_still_readable())
        self.assertTrue(sync_crypto.is_sealed_document(new.snapshot['document']))


class TestAMachineWithoutTheSaltJoiningASealedAccount(JoinTestCase):

    PASSPHRASE = 'a shared passphrase'

    def test_it_stops_and_sends_nothing(self):
        b = self.device('b', data=self.a.file(), passphrase=None)
        b.do('add_task', 'Work', 'Secret')
        before = len(self.account.log)
        b.redraw()
        self.assertEqual(b.cycle()['error'], 'e2ee_sealed_but_off')
        self.assertEqual(len(self.account.log), before)


class TestAfterJoiningADeviceHoldsWhatTheServerHolds(JoinTestCase):
    """
    Random work on three machines, with older files put back and the switch
    turned. Whatever came before, a machine that has joined and sent what it
    had to send holds the same as one that knows nothing but the server.
    """

    def work(self, rng, device):
        projects = [p['main_project_name'] for p in device.file()['projects']]
        tasks = [(p['main_project_name'], t['id'], t['task_name'])
                 for p in device.file()['projects'] for t in p['tasks']]
        kind = rng.randrange(9)
        if kind == 0 or not projects:
            device.do('add_main_project', 'P%d' % rng.randrange(10 ** 6))
        elif kind == 1 or not tasks:
            device.do('add_task', rng.choice(projects), 'T%d' % rng.randrange(10 ** 6))
        elif kind == 2:
            device.do('stop_work')
        else:
            project, number, name = rng.choice(tasks)
            if kind == 3:
                device.do('start_work', project, name, task_id=number)
            elif kind == 4:
                device.do('move_task', project, name, rng.choice(projects), task_id=number)
            elif kind == 5:
                device.do('delete_task', project, name, task_id=number)
            elif kind == 6 and not device.settings['enabled']:
                device.do('promote_task_to_project', project, name, task_id=number)
            else:
                device.do('update_task', project, name, task_id=number,
                          note='n%d' % rng.randrange(10 ** 6), priority=rng.randrange(9))

    def check(self, device):
        device.sync(5)
        self.assertIsNone(device.state()['join'], device.name)
        self.assertEqual(device.queued(), [], device.name)
        reader = self.device('r')
        reader.sync(2)
        self.assertEqual(device.content(), reader.content(), device.name)

    def test_in_many_random_orders(self):
        for seed in range(10):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                self.account = Account(page=rng.choice((4, 50, 500)))
                devices = [self.device(name) for name in 'abc']
                files = {device: [] for device in devices}
                with mock.patch.object(sync_engine, 'SNAPSHOT_EVERY', rng.choice((8, 2000))), \
                        mock.patch.object(sync_engine, 'SNAPSHOT_RETRY_SECONDS', 0):
                    for device in devices:
                        self.check(device)
                    for _ in range(45):
                        device = rng.choice(devices)
                        step = rng.randrange(12)
                        if step < 6:
                            self.work(rng, device)
                        elif step < 9:
                            device.sync(rng.randrange(1, 3))
                        elif step == 9:
                            files[device].append(device.file())
                        elif step == 10 and files[device]:
                            device.put_file(rng.choice(files[device]))
                            device.redraw()
                            if device.state()['join'] and device.settings['enabled']:
                                self.check(device)
                        elif step == 11:
                            device.switch(not device.settings['enabled'])
                            if device.settings['enabled']:
                                self.check(device)


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestTheNotice(unittest.TestCase):

    def test_it_stays_until_it_has_been_seen(self):
        scratch = tempfile.mkdtemp(prefix='tc-join-notice-')
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(scratch)
        environment = mock.patch.dict(
            os.environ, {'TC_CONFIG_DIR': os.path.join(scratch, 'config')})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ('ensure_started', 'nudge'):
            patcher = mock.patch.object(sync_engine, name, mock.MagicMock(return_value=True))
            patcher.start()
            self.addCleanup(patcher.stop)
        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump({'language': 'en', 'data_file': 'data.json', 'mcp_server_enabled': False,
                       'update': {'github_repo': ''},
                       'sync': {'enabled': True, 'base_url': 'https://example.invalid/tc'}},
                      handle)
        TimeTracker('data.json').add_main_project('Work')
        sync_engine.write_state({'seeded': True, 'replaced': [
            {'count': 3, 'copy': '/somewhere/before-sync/data-1.json'}]})
        app = AppTest.from_file(VIEW, default_timeout=30)
        app.session_state['menu'] = 'list_main_projects'
        for _ in range(2):
            app.run()
            self.assertFalse(app.exception, [e.value for e in app.exception])
            (shown,) = [w.value for w in app.warning if 'before-sync' in w.value]
            self.assertIn('3 entries', shown)
        app.button(key='sync_replaced_seen').click().run()
        self.assertFalse([w.value for w in app.warning if 'before-sync' in w.value])


if __name__ == '__main__':
    unittest.main()
