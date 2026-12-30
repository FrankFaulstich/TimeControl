"""
A passphrase typed on a device, and the devices that must not notice when it
was the wrong one (issue #721).

Every passphrase gives a valid key. Sealed with the wrong one, a single change
stopped every other device of the account. So what was typed is tried on what
the server holds, and until then nothing leaves the device.
"""
import contextlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from tests.streamlit_support import importing_streamlit, streamlit_installed

# None where streamlit is not installed, and only there (issue #669).
# Before test_sync_join, which imports it as well.
AppTest = None
if streamlit_installed():
    with importing_streamlit():
        from streamlit.testing.v1 import AppTest

from tests.test_sync_join import FAST, SALT, VIEW, Account, Device
from tt import sync_client, sync_crypto, sync_engine, sync_secret
from tt.filelock import LockTimeout
from tt.sync_messages import sync_error_message
from tt.TimeTracker import TimeTracker

RIGHT, WRONG = 'a shared passphrase', 'a shared pasphrase'
OFFLINE = {'ok': False, 'error': 'unreachable'}


def key_of(passphrase, salt=SALT):
    return sync_crypto.derive_key(passphrase, bytes.fromhex(salt), **FAST)


class PassphraseTestCase(unittest.TestCase):

    def setUp(self):
        self.addCleanup(sync_engine._wake.clear)
        self.addCleanup(sync_engine.stop)
        self.account = Account()
        self.a = self.device('a', RIGHT)
        self.a.do('add_main_project', 'Work')
        self.a.do('add_task', 'Work', 'Report')
        self.a.sync()

    def device(self, name, passphrase=None, **kwargs):
        """One with config.json copied to it, and the key only if one is given."""
        device = Device(name, kwargs.pop('account', self.account), passphrase, **kwargs)
        device.settings['e2ee'] = dict({'enabled': True, 'salt': SALT}, **FAST)
        self.addCleanup(shutil.rmtree, device.folder, ignore_errors=True)
        return device

    def type(self, device, passphrase, online=True):
        """Into the form of the settings page."""
        with device, connection(online):
            return sync_engine.enter_passphrase({'sync': device.settings}, passphrase)

    def hold(self, device, *passphrases):
        """What a version before issue #721 stored: anything, unasked."""
        with device:
            for passphrase in passphrases:
                sync_secret._remember(key_of(passphrase), bytes.fromhex(SALT), FAST, 'tester')

    def state_of(self, device):
        with device:
            return sync_secret.status({'sync': device.settings})[0]

    def keys_of(self, device):
        with device:
            return sync_secret.keyring({'sync': device.settings})

    def sealed_with(self):
        """Which passphrases' keys the log has been sealed with."""
        names = {sync_crypto.key_id(key_of(p)): p for p in (RIGHT, WRONG, 'new', 'other')}
        return [names.get(sync_crypto.sealed_key_id(op)) for op in self.account.log]

    def seal(self, passphrase, device='z', salt=SALT):
        """Something another device sends, sealed with that passphrase."""
        self.account.push(device * 16, 0, [sync_crypto.seal(
            {'op': 'project.create', 'lc': 1, 'uid': device * 16, 'f': {'name': device}},
            key_of(passphrase, salt), 'tester')])

    def in_step(self, *devices):
        for _ in range(3):
            for device in devices:
                device.sync(2)
        for device in devices:
            self.assertIsNone(device.state()['last_error'], device.name)
            self.assertEqual(device.queued(), [], device.name)
            self.assertEqual(device.content(), devices[0].content(), device.name)

    def refused(self, outcome):
        self.assertEqual((outcome['ok'], outcome['error'], outcome['waiting']),
                         (False, 'e2ee_wrong_passphrase', False))


def connection(online):
    if online:
        return contextlib.nullcontext()
    return mock.patch.multiple(sync_client, pull=lambda *a: dict(OFFLINE),
                               push=lambda *a: dict(OFFLINE), head=lambda: dict(OFFLINE),
                               get_snapshot=lambda: dict(OFFLINE))


class TestOnANewDevice(PassphraseTestCase):

    def setUp(self):
        super().setUp()
        self.b = self.device('b')

    def test_a_wrong_one_is_reported_at_once_and_not_kept(self):
        self.refused(self.type(self.b, WRONG))
        self.assertEqual(self.state_of(self.b), sync_secret.LOCKED)
        with self.b:
            self.assertIsNone(sync_secret.stored())

    def test_and_the_others_never_notice(self):
        self.type(self.b, WRONG)
        self.b.do('add_main_project', 'Mine')
        self.b.sync()
        self.assertEqual(set(self.sealed_with()), {RIGHT})
        self.a.do('add_task', 'Work', 'Letter')
        self.in_step(self.a)

        self.assertTrue(self.type(self.b, RIGHT)['compared'])
        self.in_step(self.b, self.a)
        self.assertEqual(set(self.sealed_with()), {RIGHT})
        self.assertEqual(len(self.a.file()['projects']), 2)

    def test_the_right_one_is_taken(self):
        outcome = self.type(self.b, RIGHT)
        self.assertEqual((outcome['ok'], outcome['compared'], outcome['waiting']),
                         (True, True, False))
        self.in_step(self.b, self.a)

    def test_the_one_of_another_account_is_as_wrong_as_any(self):
        """
        The screen asks for "the passphrase again", and with the same settings
        the same one gives the very key that is stored here.
        """
        other = Account()
        d = self.device('d', 'other', account=other)
        d.do('add_main_project', 'Theirs')
        d.sync()
        for online in (True, False):
            with self.subTest(online=online):
                self.a.account, self.a.user = other, 'second'
                other.log[:] = [dict(sync_crypto.seal(
                    {'op': 'project.create', 'lc': 1, 'uid': 'd' * 16, 'f': {}},
                    key_of('other'), 'second'), s=1, dev='d' * 16)]
                self.assertEqual(self.state_of(self.a), sync_secret.STALE)
                outcome = self.type(self.a, RIGHT, online)
                if online:
                    self.refused(outcome)
                    self.assertFalse(outcome['known'])
                else:
                    self.assertEqual(self.a.cycle()['error'], 'e2ee_wrong_passphrase')
                self.assertEqual(self.state_of(self.a), sync_secret.STALE)

    def test_an_empty_one_is_not(self):
        self.assertEqual(self.type(self.b, '')['error'], 'no_passphrase')
        self.assertEqual(self.state_of(self.b), sync_secret.LOCKED)

    def test_with_a_document_of_its_own(self):
        """It used to offer that on its first sync, without any change."""
        self.b.do('add_main_project', 'Mine')
        self.refused(self.type(self.b, WRONG))
        self.b.sync()
        self.in_step(self.a)
        self.assertEqual(set(self.sealed_with()), {RIGHT})

    def test_an_account_with_nothing_sealed_takes_any(self):
        for account in (Account(), self.plain_account()):
            with self.subTest(log=len(account.log)):
                c = self.device('c', account=account)
                outcome = self.type(c, RIGHT)
                self.assertEqual((outcome['ok'], outcome['compared']), (True, False))
                self.assertEqual(self.state_of(c), sync_secret.READY)

    def plain_account(self):
        account = Account()
        p = Device('p', account)
        self.addCleanup(shutil.rmtree, p.folder, ignore_errors=True)
        p.do('add_main_project', 'Readable')
        p.sync()
        self.assertTrue(account.log)
        return account

    def test_plain_work_before_the_sealed_one_does_not_hide_it(self):
        self.account = self.plain_account()
        self.account.page = 1                   # and it is not on the first page
        self.seal(RIGHT, 'y')
        self.seal(RIGHT)
        self.assertGreater(len(self.account.log), 2)
        self.assertIsNone(self.account.snapshot)
        self.refused(self.type(self.device('r'), WRONG))
        self.assertTrue(self.type(self.device('s'), RIGHT)['compared'])

    def test_the_oldest_decides_and_not_the_newest(self):
        """The newest may come from the device that mistyped it."""
        self.seal(WRONG)
        self.assertEqual(self.sealed_with()[-1], WRONG)
        self.assertIsNone(self.account.snapshot)
        self.refused(self.type(self.b, WRONG))
        self.assertTrue(self.type(self.b, RIGHT)['ok'])
        self.assertEqual(self.keys_of(self.b), [key_of(RIGHT)])

    def test_the_worker_goes_on_at_once(self):
        """
        It was waiting out a failure that only a passphrase could cure. The
        engine ends that wait and not the screen: a click while the server is
        being asked ends the run of the script.
        """
        for online in (False, True):
            with self.subTest(online=online):
                with self.b:
                    sync_engine._record_failure('e2ee_locked')
                    sync_engine._wake.clear()
                self.type(self.b, RIGHT, online)
                self.assertFalse(self.waits(self.b))
                self.assertIsNone(self.b.state()['last_error'])
                self.assertTrue(sync_engine._wake.is_set())

    def test_nor_does_it_wait_when_the_app_was_closed_meanwhile(self):
        for told in ('e2ee_locked', 'e2ee_stale', 'e2ee_wrong_passphrase',
                     'e2ee_unknown_key'):
            with self.subTest(told=told):
                with self.b:
                    sync_secret.forget_key()
                    sync_engine._record_failure(told)
                self.assertTrue(self.waits(self.b))
                with self.b:
                    sync_secret.unlock({'sync': self.b.settings}, RIGHT)
                self.assertFalse(self.waits(self.b))

    def test_a_refused_one_ends_no_wait(self):
        with self.b:
            sync_engine._record_failure('e2ee_locked')
        self.refused(self.type(self.b, WRONG))
        self.assertTrue(self.waits(self.b))

    def waits(self, device):
        with device:
            return sync_engine._blocked(sync_engine.read_state())

    def test_data_that_is_damaged_does_not_blame_the_passphrase(self):
        self.account.log[0]['f']['c'] = 'AAAA' + self.account.log[0]['f']['c'][4:]
        self.assertTrue(self.type(self.b, RIGHT)['ok'])
        self.b.sync()
        self.assertEqual(self.b.state()['last_error'], 'e2ee_cannot_open')


class TestTypedWhileTheServerIsOutOfReach(PassphraseTestCase):

    def setUp(self):
        super().setUp()
        self.b = self.device('b')
        self.b.do('add_main_project', 'Mine')
        self.sent = len(self.account.log)

    def test_it_is_kept_and_nothing_can_be_sealed_with_it(self):
        for passphrase in (WRONG, RIGHT):
            outcome = self.type(self.b, passphrase, online=False)
            self.assertEqual((outcome['ok'], outcome['error'], outcome['waiting']),
                             (False, 'unreachable', True))
            self.assertEqual(self.state_of(self.b), sync_secret.UNCHECKED)
            with self.b, connection(False):
                self.assertEqual(sync_engine.run_cycle()['error'], 'unreachable')
            self.assertEqual(self.state_of(self.b), sync_secret.UNCHECKED)

    def test_so_it_is_when_the_server_answers_with_anything_else(self):
        for code in ('timeout', 'busy', 'bad_response', 'invalid_token'):
            with self.subTest(code=code), mock.patch.object(
                    self.account, 'pull', lambda *a, code=code: {'ok': False, 'error': code}):
                outcome = self.type(self.a, WRONG)
                self.assertEqual((outcome['ok'], outcome['error'], outcome['waiting']),
                                 (False, code, True))

    def test_or_stops_answering_half_way(self):
        """The first page alone would have refused it. A later one may not."""
        self.account.page, self.account.fail_after = 1, 1
        outcome = self.type(self.a, WRONG)
        self.assertEqual((outcome['error'], outcome['waiting']), ('unreachable', True))

    def test_or_cannot_hand_out_the_snapshot(self):
        self.account.put_snapshot(self.sent, sync_crypto.seal_document(
            self.a.file(), key_of(RIGHT), 'tester', self.sent))
        with mock.patch.object(self.account, 'get_snapshot', lambda: dict(OFFLINE)):
            outcome = self.type(self.b, WRONG)
        self.assertEqual((outcome['error'], outcome['waiting']),
                         ('snapshot_unavailable', True))

    def test_or_the_key_file_cannot_be_written(self):
        for problem, code in ((LockTimeout('sync_key.lock', 5), 'local_busy'),
                              (PermissionError('read-only'), 'local_io')):
            with self.subTest(code=code), mock.patch.object(
                    sync_secret, 'settle', side_effect=problem):
                outcome = self.type(self.b, RIGHT)
                self.assertEqual((outcome['ok'], outcome['error'], outcome['waiting']),
                                 (False, code, True))

    def test_the_right_one_is_used_as_soon_as_it_could_be_tried(self):
        self.type(self.b, RIGHT, online=False)
        self.in_step(self.b, self.a)
        self.assertEqual(set(self.sealed_with()), {RIGHT})
        self.assertEqual(len(self.a.file()['projects']), 2)

    def test_a_wrong_one_never_reaches_the_server(self):
        self.type(self.b, WRONG, online=False)
        self.assertEqual(self.b.cycle()['error'], 'e2ee_wrong_passphrase')
        self.assertEqual(self.state_of(self.b), sync_secret.LOCKED)
        self.b.sync()
        self.assertEqual(len(self.account.log), self.sent)
        self.in_step(self.a)

    def test_and_the_reason_stays_on_record(self):
        """The next cycle finds no key. That alone would say less."""
        self.type(self.b, WRONG, online=False)
        self.b.sync()
        self.assertEqual(self.b.state()['last_error'], 'e2ee_wrong_passphrase')
        self.type(self.b, RIGHT)
        self.in_step(self.b, self.a)

    def test_neither_a_snapshot_nor_a_change_of_passphrase_goes_out(self):
        self.type(self.a, WRONG, online=False)
        with self.a:
            changed = sync_engine.change_passphrase(self.a.tracker,
                                                    {'sync': self.a.settings}, 'new')
            self.assertEqual(changed, {'ok': False, 'error': 'e2ee_unchecked'})
            sync_engine._write_staged_snapshot(self.a.tracker.data)
            sync_engine.write_state({'snapshot_staged': len(self.account.log)})
            sync_engine._offer_staged_snapshot(len(self.account.log),
                                               self.a.tracker.op_outbox)
        self.assertIsNone(self.account.snapshot)

    def test_a_device_that_had_a_key_goes_on_with_it(self):
        """A wrong one typed there must not cost it the right one."""
        self.type(self.a, WRONG, online=False)
        self.a.do('add_task', 'Work', 'Letter')
        self.assertEqual(self.a.cycle()['error'], 'e2ee_wrong_passphrase')
        self.assertEqual(len(self.account.log), self.sent)
        self.assertEqual(self.keys_of(self.a), [key_of(RIGHT)])
        self.in_step(self.a)
        self.assertEqual(set(self.sealed_with()), {RIGHT})

    def test_another_one_typed_while_it_is_tried_is_tried_as_well(self):
        self.type(self.b, WRONG, online=False)
        real, typed = self.account.pull, []

        def pull(*args):
            if not typed:
                typed.append(sync_secret.unlock({'sync': self.b.settings}, RIGHT))
            return real(*args)
        self.account.pull = pull
        self.b.cycle()
        self.assertEqual(self.state_of(self.b), sync_secret.UNCHECKED)
        self.assertIsNone(self.b.state()['last_error'])
        self.in_step(self.b, self.a)
        self.assertEqual(set(self.sealed_with()), {RIGHT})

    def test_a_late_verdict_on_the_first_one_stops_nothing(self):
        """The screen has had the right one accepted by the time it is there."""
        self.type(self.b, WRONG, online=False)
        real, typed = self.account.pull, []

        def pull(*args):
            answer = real(*args)
            if not typed:
                typed.append(True)
                typed.append(sync_engine.enter_passphrase({'sync': self.b.settings}, RIGHT))
            return answer
        self.account.pull = pull
        self.b.cycle()
        self.assertTrue(typed[1]['ok'])
        self.assertEqual(self.keys_of(self.b), [key_of(RIGHT)])
        self.assertIsNone(self.b.state()['last_error'])
        self.assertEqual(self.b.state()['next_attempt'], 0)

    def test_signing_in_elsewhere_while_it_is_tried_decides_nothing(self):
        self.type(self.b, RIGHT, online=False)
        real = self.account.pull

        def pull(*args):
            self.b.user = 'somebody'
            return real(*args)
        self.account.pull = pull
        outcome = self.b.cycle()
        self.assertTrue(outcome['ok'])
        self.assertEqual(self.state_of(self.b), sync_secret.LOCKED)
        self.b.user = 'tester'
        self.assertEqual(self.state_of(self.b), sync_secret.UNCHECKED)


class TestAChangedPassphrase(PassphraseTestCase):

    def setUp(self):
        super().setUp()
        self.b = self.device('b', RIGHT)
        self.in_step(self.b, self.a)

    def change(self, device, passphrase='new'):
        device.sync()
        with device:
            device.tracker.reload_data()
            done = sync_engine.change_passphrase(device.tracker,
                                                 {'sync': device.settings}, passphrase)
        self.assertTrue(done['ok'], done)

    def test_the_new_one_is_taken_and_a_wrong_one_is_not(self):
        self.change(self.a)
        self.a.do('add_task', 'Work', 'Letter')
        self.a.sync()
        self.b.sync()
        self.assertEqual(self.b.state()['last_error'], 'e2ee_unknown_key')

        self.refused(self.type(self.b, 'nev'))
        self.assertEqual(self.keys_of(self.b), [key_of(RIGHT)])
        self.assertTrue(self.type(self.b, 'new')['compared'])
        self.assertEqual(self.keys_of(self.b), [key_of('new'), key_of(RIGHT)])
        self.in_step(self.b, self.a)

    def test_the_old_one_is_refused_on_a_new_device(self):
        self.change(self.a)
        c = self.device('c')
        self.refused(self.type(c, RIGHT))
        self.assertTrue(self.type(c, 'new')['compared'])
        self.in_step(c, self.a)

    def test_a_wrong_one_is_refused_every_time(self):
        """What was passed over to find that out is not noted as readable."""
        self.change(self.a)
        for _ in range(3):
            self.refused(self.type(self.a, WRONG))
        self.assertFalse(self.a.state()['plain_to'])

    def test_also_with_readable_work_behind_it(self):
        self.account.push('z' * 16, 0, [{'op': 'project.create', 'lc': 1,
                                         'uid': 'z' * 16, 'f': {'name': 'z'}}])
        self.account.page = 1
        for _ in range(3):
            self.refused(self.type(self.a, WRONG))

    def test_a_device_that_missed_it_does_not_put_the_old_one_back(self):
        """
        At head already, so nobody hands it the new snapshot. Its own, sealed
        with the old passphrase, would have the new one refused everywhere.
        """
        self.change(self.a)
        self.b.do('add_task', 'Work', 'Letter')
        with mock.patch.object(sync_engine, 'SNAPSHOT_EVERY', 1):
            self.b.sync(1)
            self.assertGreater(self.b.state()['snapshot_staged'], 0)
            self.assertEqual(self.b.cycle()['error'], 'e2ee_unknown_key')
        self.assertEqual(self.b.state()['snapshot_staged'], 0)
        self.assertEqual(sync_crypto.sealed_document_key_id(self.account.snapshot['document']),
                         sync_crypto.key_id(key_of('new')))

        outcome = self.type(self.b, 'new')
        self.assertTrue(outcome['ok'] and outcome['seals'])
        self.assertEqual(self.keys_of(self.b), [key_of('new'), key_of(RIGHT)])
        self.assertTrue(self.type(self.device('c'), 'new')['compared'])
        with mock.patch.object(sync_engine, 'SNAPSHOT_EVERY', 1), \
                mock.patch.object(sync_engine, 'SNAPSHOT_RETRY_SECONDS', 0):
            self.in_step(self.b, self.a)
        self.assertEqual(self.account.snapshot['seq'], len(self.account.log))

    def test_it_waits_with_its_own_when_it_cannot_look(self):
        self.b.do('add_task', 'Work', 'Letter')
        with mock.patch.object(sync_engine, 'SNAPSHOT_EVERY', 1):
            with mock.patch.object(self.account, 'get_snapshot', lambda: dict(OFFLINE)):
                self.b.sync(3)
            self.assertIsNone(self.account.snapshot)
            self.assertIsNone(self.b.state()['last_error'])
            self.b.sync()
        self.assertIsNotNone(self.account.snapshot)

    def test_one_the_server_has_lost_is_replaced(self):
        """Or no device could join any more, and nothing would say so."""
        self.change(self.a)
        self.a.do('add_task', 'Work', 'Letter')
        with mock.patch.object(sync_engine, 'SNAPSHOT_EVERY', 1), \
                mock.patch.object(sync_engine, 'SNAPSHOT_RETRY_SECONDS', 0), \
                mock.patch.object(self.account, 'get_snapshot',
                                  lambda: {'ok': False, 'error': 'snapshot_unreadable'}):
            self.a.sync()
        self.assertEqual(self.account.snapshot['seq'], len(self.account.log))
        self.assertTrue(self.type(self.device('c'), 'new')['compared'])

    def test_it_cannot_be_changed_back(self):
        """
        A device that knows both never stops, so it is never asked, and its
        next snapshot would put the other one in force again.
        """
        self.change(self.a)
        self.type(self.b, 'new')
        self.a.do('add_task', 'Work', 'Letter')
        self.in_step(self.a, self.b)
        with self.a:
            back = sync_engine.change_passphrase(self.a.tracker,
                                                 {'sync': self.a.settings}, RIGHT)
        self.assertEqual(back, {'ok': False, 'error': 'passphrase_used_before'})
        self.assertEqual(self.keys_of(self.a), [key_of('new'), key_of(RIGHT)])

    def test_twice_in_a_row_says_what_to_do(self):
        """The server takes no second summary of the same state."""
        self.change(self.a)
        with self.a:
            again = sync_engine.change_passphrase(self.a.tracker,
                                                  {'sync': self.a.settings}, 'other')
        self.assertEqual(again, {'ok': False, 'error': 'not_newer'})
        self.assertNotIn('not_newer', sync_error_message('not_newer'))
        self.assertEqual(self.keys_of(self.a)[0], key_of('new'))
        self.a.do('add_task', 'Work', 'Letter')
        self.change(self.a, 'other')

    def test_also_when_a_device_without_it_has_sent_something_since(self):
        """The newest is no measure: b still seals with the one before."""
        self.change(self.a)
        self.b.do('add_task', 'Work', 'Letter')
        self.b.sync()
        self.assertEqual(self.sealed_with()[-1], RIGHT)
        c = self.device('c')
        self.refused(self.type(c, RIGHT))
        self.assertTrue(self.type(c, 'new')['compared'])


class TestAMistypedOneFromBefore(PassphraseTestCase):
    """Accounts an earlier version has already brought to a stop."""

    def setUp(self):
        super().setUp()
        self.b = self.device('b', RIGHT)
        self.in_step(self.b, self.a)
        with self.b:
            sync_secret.forget_key()
        self.hold(self.b, WRONG)
        self.b.do('add_task', 'Work', 'Letter')
        self.b.sync()
        self.a.do('add_task', 'Work', 'Minutes')
        self.a.sync()
        self.b.sync()
        for device in (self.a, self.b):
            self.assertEqual(device.state()['last_error'], 'e2ee_unknown_key', device.name)

    change = TestAChangedPassphrase.change

    def test_the_way_out_in_the_readme(self):
        self.assertTrue(self.type(self.b, RIGHT)['compared'])
        self.assertEqual(self.keys_of(self.b)[0], key_of(RIGHT))
        self.change(self.b)
        c = self.device('c')
        for device in (self.a, c):
            self.refused(self.type(device, WRONG + '!'))
            self.assertTrue(self.type(device, 'new')['compared'], device.name)
        self.in_step(self.b, self.a, c)
        self.assertEqual({t for t in self.a.tasks()}, {'Report', 'Letter', 'Minutes'})

    def test_the_mistyped_one_can_be_read_with_but_never_seals(self):
        """When that device is gone, typing the same mistake is the way."""
        self.assertTrue(self.type(self.a, WRONG)['ok'])
        self.assertEqual(self.keys_of(self.a), [key_of(RIGHT), key_of(WRONG)])
        self.a.do('add_task', 'Work', 'Agenda')
        self.in_step(self.a)
        self.assertEqual(self.sealed_with()[-1], RIGHT)
        self.change(self.a)
        c = self.device('c')
        self.type(c, 'new')
        self.in_step(c, self.a)

    def test_the_one_it_has_already_does_not_help(self):
        """It is the only one they know, and the screen asks for one."""
        outcome = self.type(self.a, RIGHT)
        self.assertTrue(outcome['ok'] and outcome['known'])
        self.assertEqual(self.a.state()['last_error'], 'e2ee_unknown_key')
        self.assertEqual(self.keys_of(self.a), [key_of(RIGHT)])
        self.assertFalse(self.type(self.a, WRONG)['known'])

    def test_unless_that_has_been_repaired_meanwhile(self):
        """Then it does, and the device must not wait any longer."""
        self.account.put_snapshot(len(self.account.log), sync_crypto.seal_document(
            self.a.file(), key_of(RIGHT), 'tester', len(self.account.log)))
        with self.a:
            sync_engine._record_failure('e2ee_unknown_key')
        outcome = self.type(self.a, RIGHT)
        self.assertTrue(outcome['ok'])
        self.assertFalse(outcome['known'])
        self.assertEqual(self.a.state()['next_attempt'], 0)
        self.in_step(self.a)

    def test_a_new_device_is_not_let_in_with_it(self):
        """The oldest decides, not whatever happens to open."""
        self.refused(self.type(self.device('c'), WRONG))

    def test_something_nobody_has_a_key_for_is_no_reason_to_take_another(self):
        self.refused(self.type(self.a, 'other'))
        self.assertEqual(self.keys_of(self.a), [key_of(RIGHT)])


class TestAMistypedOneInTheSnapshot(PassphraseTestCase):
    """
    The same for an account that was in use before it was encrypted. The
    device that mistyped it has sent a snapshot as well, as every one does.
    """

    change = TestAChangedPassphrase.change

    def setUp(self):
        self.addCleanup(sync_engine._wake.clear)
        self.addCleanup(sync_engine.stop)
        self.account = Account()
        self.a, self.b = self.device('a', RIGHT), self.device('b', WRONG)
        for device in (self.a, self.b):
            device.settings['e2ee']['enabled'] = False
        self.a.do('add_main_project', 'Work')
        self.a.do('add_task', 'Work', 'Report')
        self.in_step(self.a, self.b)
        self.assertEqual(set(self.sealed_with()), {None})
        for device in (self.a, self.b):
            device.settings['e2ee']['enabled'] = True
        self.b.do('add_task', 'Work', 'Letter')
        self.b.sync(3)
        self.assertEqual(self.account.snapshot['seq'], len(self.account.log))
        self.a.sync()
        self.assertEqual(self.a.state()['last_error'], 'e2ee_unknown_key')

    def way_out(self, on, *others):
        with on:
            on.tracker.reload_data()
            refused = sync_engine.change_passphrase(on.tracker, {'sync': on.settings}, 'new')
        self.assertEqual(refused['error'], 'not_newer')
        on.do('add_task', 'Work', 'Agenda')
        self.change(on)
        for device in others:
            self.assertTrue(self.type(device, 'new')['compared'], device.name)
        self.in_step(on, *others)
        self.assertEqual(set(on.tasks()), {'Report', 'Letter', 'Agenda'})

    def test_the_way_out_in_the_readme(self):
        self.way_out(self.b, self.a, self.device('c'))

    def test_the_way_out_without_that_device(self):
        self.assertTrue(self.type(self.a, WRONG)['ok'])
        self.a.sync()
        self.way_out(self.a, self.device('c'))

    def test_what_another_one_sent_meanwhile_takes_the_earlier_one(self):
        """The last sentence of step 3."""
        self.b.do('add_task', 'Work', 'Agenda')
        self.change(self.b)
        self.a.do('add_task', 'Work', 'Minutes')
        self.a.sync()
        c = self.device('c')
        for device in (self.a, c):
            self.assertTrue(self.type(device, 'new')['ok'], device.name)
        for device in (self.a, self.b, c):
            device.sync()
        for device in (self.b, c):
            self.assertEqual(device.state()['last_error'], 'e2ee_unknown_key', device.name)
            self.assertTrue(self.type(device, RIGHT)['ok'], device.name)
            self.assertEqual(self.keys_of(device)[0], key_of('new'), device.name)
        self.in_step(self.a, self.b, c)
        self.assertEqual(set(c.tasks()), {'Report', 'Letter', 'Agenda', 'Minutes'})

    def test_the_right_one_is_not_called_wrong(self):
        """On the device that uses it. It is the snapshot that is wrong."""
        outcome = self.type(self.a, RIGHT)
        self.assertTrue(outcome['known'])
        self.assertEqual(self.a.state()['last_error'], 'e2ee_unknown_key')

        self.type(self.a, RIGHT, online=False)
        self.assertEqual(self.a.cycle()['error'], 'e2ee_unknown_key')
        self.assertEqual(self.keys_of(self.a), [key_of(RIGHT)])
        self.refused(self.type(self.a, 'other'))

    def test_the_right_one_typed_there_says_that_it_does_not_seal(self):
        self.seal(RIGHT)
        self.b.sync()
        self.assertEqual(self.b.state()['last_error'], 'e2ee_unknown_key')
        outcome = self.type(self.b, RIGHT)
        self.assertEqual((outcome['ok'], outcome['seals'], outcome['known']),
                         (True, False, False))
        self.assertEqual(self.keys_of(self.b), [key_of(WRONG), key_of(RIGHT)])


class TestSetUpAnew(PassphraseTestCase):
    """
    Possible until issue #717: settings without a salt made a second one, for
    an account that held data sealed under the first.
    """

    NEW_SALT = 'cd' * 16

    def setUp(self):
        super().setUp()
        self.b = self.device('b', RIGHT)
        self.in_step(self.b, self.a)
        for device in (self.a, self.b):
            device.settings['e2ee'] = dict({'enabled': True, 'salt': self.NEW_SALT}, **FAST)
        with self.a:
            sync_secret._remember(key_of(RIGHT, self.NEW_SALT),
                                  bytes.fromhex(self.NEW_SALT), FAST, 'tester')

    def test_what_was_sealed_before_does_not_count(self):
        self.assertEqual(self.state_of(self.b), sync_secret.STALE)
        self.a.do('add_task', 'Work', 'Letter')
        self.a.sync()
        self.refused(self.type(self.b, WRONG))
        self.assertEqual(self.state_of(self.b), sync_secret.STALE)
        self.assertTrue(self.type(self.b, RIGHT)['compared'])
        self.in_step(self.b, self.a)

    def mistyped_by_an_earlier_version(self, *earlier):
        """Its key file does not say which salt the earlier keys are from."""
        with self.b:
            record = sync_secret.stored()
            record['previous'] = [{'key': key.hex(), 'key_id': sync_crypto.key_id(key)}
                                  for key in earlier]
            wrong = key_of(WRONG, self.b.settings['e2ee']['salt'])
            record.update(key=wrong.hex(), key_id=sync_crypto.key_id(wrong),
                          salt=self.b.settings['e2ee']['salt'])
            sync_client._write_private(sync_secret._key_path(), record)

    def test_a_key_file_that_does_not_say_which_salt(self):
        self.a.do('add_task', 'Work', 'Letter')
        self.a.sync()
        self.mistyped_by_an_earlier_version(key_of(RIGHT))
        self.refused(self.type(self.b, 'other'))
        outcome = self.type(self.b, RIGHT)
        self.assertTrue(outcome['ok'] and outcome['seals'])
        self.assertEqual(self.keys_of(self.b)[0], key_of(RIGHT, self.NEW_SALT))
        self.b.do('add_task', 'Work', 'Agenda')
        self.in_step(self.b, self.a)

    def test_and_is_no_excuse_for_taking_any(self):
        """All of one salt here, and nothing on the server but what it opens."""
        self.b.settings['e2ee']['salt'] = SALT
        self.mistyped_by_an_earlier_version(key_of(RIGHT))
        self.refused(self.type(self.b, 'other'))
        self.assertEqual(self.keys_of(self.b), [key_of(WRONG), key_of(RIGHT)])
        self.assertTrue(self.type(self.b, RIGHT)['seals'])
        self.assertEqual(self.keys_of(self.b), [key_of(RIGHT), key_of(WRONG)])

    def test_a_snapshot_from_then_is_replaced(self):
        """Also when the key it takes is gone. Nobody could join otherwise."""
        head = len(self.account.log)
        self.account.put_snapshot(head, sync_crypto.seal_document(
            self.a.file(), key_of(RIGHT), 'tester', head))
        with self.a:
            sync_engine.write_state({'snapshot_seq': head})
            sync_secret.forget_key()
            sync_secret._remember(key_of(RIGHT, self.NEW_SALT),
                                  bytes.fromhex(self.NEW_SALT), FAST, 'tester')
        self.a.do('add_task', 'Work', 'Letter')
        with mock.patch.object(sync_engine, 'SNAPSHOT_EVERY', 1):
            self.in_step(self.a)
        self.assertGreater(self.account.snapshot['seq'], head)
        c = self.device('c')
        c.settings['e2ee']['salt'] = self.NEW_SALT
        self.assertTrue(self.type(c, RIGHT)['compared'])
        self.in_step(c, self.a)

    def test_nor_does_a_snapshot_from_then(self):
        head = len(self.account.log)
        self.account.put_snapshot(head, sync_crypto.seal_document(
            self.a.file(), key_of(RIGHT), 'tester', head))
        self.a.do('add_task', 'Work', 'Letter')
        self.a.sync()
        self.refused(self.type(self.b, WRONG))
        self.assertTrue(self.type(self.b, RIGHT)['compared'])

    def test_with_nothing_sealed_since_there_is_nothing_to_try_it_on(self):
        outcome = self.type(self.b, RIGHT)
        self.assertEqual((outcome['ok'], outcome['compared']), (True, False))


class TestLookingThroughTheServer(PassphraseTestCase):

    def test_what_was_passed_over_is_not_noted_as_plain(self):
        """A machine without encryption goes by that mark."""
        self.type(self.a, WRONG)
        with self.a:
            mark = sync_engine.read_state()['plain_to'] or {}
            self.assertEqual(int(mark.get('log') or 0), 0)
            self.assertEqual(sync_engine._look_for_sealed(), 'e2ee_sealed_but_off')

    def test_the_diagnostic_log_says_nothing_about_the_passphrase(self):
        with mock.patch.object(sync_engine.sync_log, 'log') as log:
            self.type(self.device('b'), WRONG)
        written = json.dumps([str(call) for call in log.mock_calls])
        self.assertIn('e2ee.compared', written)
        for secret in (WRONG, key_of(WRONG).hex(), 'tester'):
            self.assertNotIn(secret, written)


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestTheSettingsPage(unittest.TestCase):

    def setUp(self):
        scratch = tempfile.mkdtemp(prefix='tc-passphrase-')
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(scratch)
        self.config = {
            'language': 'en', 'data_file': 'data.json', 'mcp_server_enabled': False,
            'update': {'github_repo': ''},
            'sync': {'enabled': True, 'base_url': 'https://example.invalid/tc',
                     'e2ee': dict({'enabled': True, 'salt': SALT}, **FAST)}}
        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump(self.config, handle)
        self.account = Account()
        self.account.push('x' * 16, 0, [sync_crypto.seal(
            {'op': 'project.create', 'lc': 1, 'uid': 'p' * 16, 'f': {}},
            key_of(RIGHT), 'tester')])
        for patcher in (
                mock.patch.dict(os.environ, {'TC_CONFIG_DIR': os.path.join(scratch, 'config')}),
                mock.patch.object(sync_engine, 'ensure_started', return_value=True),
                mock.patch.object(sync_client, 'pull', self.account.pull),
                mock.patch.object(sync_client, 'load_credentials', lambda: {
                    'token': 't', 'username': 'tester',
                    'base_url': 'https://example.invalid/tc'})):
            patcher.start()
            self.addCleanup(patcher.stop)
        TimeTracker('data.json').add_main_project('Work')
        self.open_page()

    def open_page(self):
        self.app = AppTest.from_file(VIEW, default_timeout=30)
        self.app.session_state['menu'] = 'settings'
        self.run_app(self.app)

    def run_app(self, step):
        step.run()
        self.assertFalse(self.app.exception, [e.value for e in self.app.exception])

    def type(self, passphrase, field='e2ee_unlock_pass'):
        self.app.text_input(key=field).input(passphrase)
        (button,) = [b for b in self.app.button
                     if b.label in ('Unlock this device', 'Add this passphrase')]
        self.run_app(button.click())

    def shown(self, kind):
        return ' '.join(element.value for element in self.app.get(kind))

    def status(self):
        return sync_secret.status(self.config)[0]

    def test_a_wrong_passphrase_is_reported_and_the_right_one_taken(self):
        self.type(WRONG)
        self.assertIn('does not open the encrypted data', self.shown('error'))
        self.assertEqual(self.status(), sync_secret.LOCKED)
        self.type(RIGHT)
        self.assertIn('It opens the encrypted data', self.shown('success'))
        self.assertEqual(self.status(), sync_secret.READY)

    def test_without_the_server_it_says_that_nothing_is_sent(self):
        with connection(False):
            self.type(WRONG)
        self.assertIn('could not be reached', self.shown('info'))
        self.assertIn('Nothing is sent until', self.shown('warning'))
        self.assertIn(sync_crypto.fingerprint(key_of(WRONG)), self.shown('caption'))
        self.assertEqual(self.status(), sync_secret.UNCHECKED)

        self.assertEqual(sync_engine._try_waiting_key(self.config)['error'],
                         'e2ee_wrong_passphrase')
        sync_engine._record_failure('e2ee_wrong_passphrase')
        self.run_app(self.app)
        self.assertIn('does not open the encrypted data', self.shown('warning'))
        self.type(RIGHT)
        self.assertEqual(self.status(), sync_secret.READY)

    def test_with_nothing_to_try_it_on_the_fingerprint_is_left(self):
        self.account.log.clear()
        self.type(RIGHT)
        self.assertEqual(self.status(), sync_secret.READY)
        self.assertIn('Check that the fingerprint matches', self.shown('success'))
        self.assertNotIn('It opens', self.shown('success'))

    def test_the_field_is_there_again_after_one_typed_offline_was_refused(self):
        sync_secret._remember(key_of(RIGHT), bytes.fromhex(SALT), FAST, 'tester')
        sync_secret.unlock(self.config, WRONG)
        self.assertEqual(sync_engine._try_waiting_key(self.config)['error'],
                         'e2ee_wrong_passphrase')
        sync_engine._record_failure('e2ee_wrong_passphrase')
        self.run_app(self.app)
        self.assertIn('does not open the encrypted data', self.shown('warning'))
        self.type(RIGHT, 'e2ee_add_pass')
        self.assertIn('Key added', self.shown('success'))
        self.assertIsNone(sync_engine.failure_on_record()[0])

    def test_one_that_changes_nothing_is_not_called_added(self):
        """The right one, on a device that another one's mistake has stopped."""
        self.account.push('y' * 16, 0, [sync_crypto.seal(
            {'op': 'project.create', 'lc': 1, 'uid': 'y' * 16, 'f': {}},
            key_of(WRONG), 'tester')])
        sync_secret._remember(key_of(RIGHT), bytes.fromhex(SALT), FAST, 'tester')
        sync_engine._record_failure('e2ee_unknown_key')
        self.run_app(self.app)
        self.type(RIGHT, 'e2ee_add_pass')
        self.assertIn('already has that passphrase', self.shown('info'))
        self.assertIn('sealed with a key this device does not have', self.shown('warning'))
        self.assertNotIn('Key added', self.shown('success'))

    def test_one_that_is_only_for_reading_says_so(self):
        sync_secret._remember(key_of(WRONG), bytes.fromhex(SALT), FAST, 'tester')
        self.account.log.insert(0, dict(sync_crypto.seal(
            {'op': 'project.create', 'lc': 1, 'uid': 'q' * 16, 'f': {}},
            key_of(WRONG), 'tester'), s=1, dev='q' * 16))
        self.account.log[1]['s'] = 2
        sync_engine._record_failure('e2ee_unknown_key')
        self.run_app(self.app)
        with connection(False):
            self.type(RIGHT, 'e2ee_add_pass')
        self.assertEqual(self.status(), sync_secret.UNCHECKED)
        self.open_page()
        self.type(RIGHT)                        # now in the other form
        self.assertIn('only for reading', self.shown('info'))
        self.assertNotIn('It opens', self.shown('success'))
        self.assertEqual(sync_secret.keyring(self.config), [key_of(WRONG), key_of(RIGHT)])

    def test_a_changed_one_is_asked_for_beside_the_key_in_use(self):
        sync_secret._remember(key_of('other'), bytes.fromhex(SALT), FAST, 'tester')
        sync_engine._record_failure('e2ee_unknown_key')
        self.run_app(self.app)
        self.type(WRONG, 'e2ee_add_pass')
        self.assertIn('does not open the encrypted data', self.shown('error'))
        self.assertEqual(sync_secret.keyring(self.config), [key_of('other')])
        self.type(RIGHT, 'e2ee_add_pass')
        self.assertIn('Key added', self.shown('success'))
        self.assertEqual(sync_secret.keyring(self.config), [key_of(RIGHT), key_of('other')])


if __name__ == '__main__':
    unittest.main()
