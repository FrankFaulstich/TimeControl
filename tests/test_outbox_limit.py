"""
The queue limit counts the changes made here, and a change it refuses is not
lost in silence (issue #653).

MAX_PENDING stops the queue growing without bound while syncing is broken.
offer_document() may take the queue past it - a document offered to a server
is one finite batch that then drains: 13,800 operations for a real document,
631,000 for a large one. While it drained, the limit counted it as well, so
every change the user made in that time was refused. TimeTracker._emit()
swallows the refusal, so the change took effect here and never reached the
other machines, and nobody was told.

Now what is left of an offered batch is not counted. And a change refused all
the same - the user's own changes really are at the limit - is recorded beside
the queue and logged, and the interface says so until the user has seen it.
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

from tests.test_sync_engine import FakeServer
from tt import sync_client, sync_engine, sync_log, sync_outbox
from tt.sync_outbox import Outbox, OutboxFull
from tt.TimeTracker import TimeTracker

LIMIT = 5


class NoOutbox:
    """The sync queue, switched off whatever config.json says."""

    def append(self, op, **fields):
        pass


def _seed(n):
    return [{'op': 'task.set', 'uid': 'a' * 16, 'f': {'priority': i % 4}} for i in range(n)]


class _Queue(unittest.TestCase):
    """A queue in a folder of its own, its limit at LIMIT."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='tc-outbox-limit-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.box = Outbox(path=os.path.join(self.tmp, 'q.jsonl'),
                          lock_path=os.path.join(self.tmp, 'q.lock'),
                          highwater_path=os.path.join(self.tmp, 'q.hw'))
        limit = mock.patch.object(sync_outbox, 'MAX_PENDING', LIMIT)
        limit.start()
        self.addCleanup(limit.stop)

    def change(self):
        return self.box.append('task.set', uid='b' * 16, f={'today': True})

    def drop_front(self, n):
        self.box.drop([e['lc'] for e in self.box.head(n)])


class TestAnOfferedDocumentDoesNotCount(_Queue):

    def test_a_change_is_still_queued_while_a_document_over_the_limit_drains(self):
        self.box.extend(_seed(3 * LIMIT), allow_overflow=True)
        self.assertEqual(self.change(), 3 * LIMIT + 1)
        self.assertEqual(self.box.count(), 3 * LIMIT + 1)
        self.assertEqual(self.box.user_count(), 1)

    def test_and_comes_to_the_front_once_the_document_has_gone(self):
        self.box.extend(_seed(3 * LIMIT), allow_overflow=True)
        lc = self.change()
        while self.box.count() > 1:
            self.drop_front(min(4, self.box.count() - 1))
            self.assertEqual(self.box.user_count(), 1)
        self.assertEqual([e['lc'] for e in self.box.head(10)], [lc])

    def test_the_changes_made_here_still_reach_the_limit(self):
        self.box.extend(_seed(3 * LIMIT), allow_overflow=True)
        for _ in range(LIMIT):
            self.change()
        with self.assertRaises(OutboxFull):
            self.change()

    def test_a_change_queued_before_the_document_counts(self):
        self.change()
        self.change()
        self.box.extend(_seed(3 * LIMIT), allow_overflow=True)
        self.assertEqual(self.box.user_count(), 2)

    def test_what_has_gone_of_the_document_is_not_counted_either(self):
        self.box.extend(_seed(LIMIT + 3), allow_overflow=True)
        self.drop_front(4)
        self.assertEqual(self.box.user_count(), 0)
        self.change()
        self.assertEqual(self.box.user_count(), 1)

    def test_a_document_offered_again_and_again_keeps_the_note_short(self):
        for _ in range(4):
            self.box.extend(_seed(LIMIT + 1), allow_overflow=True)
            self.drop_front(LIMIT + 1)
        self.box.extend(_seed(LIMIT + 1), allow_overflow=True)
        with open(self.box.seeds_path, encoding='utf-8') as handle:
            self.assertEqual(len(handle.read().splitlines()), 1)

    def test_two_documents_waiting_at_once_are_both_left_out(self):
        self.box.extend(_seed(LIMIT + 1), allow_overflow=True)
        self.change()
        self.box.extend(_seed(LIMIT + 1), allow_overflow=True)
        self.assertEqual(self.box.user_count(), 1)

    def test_a_batch_within_the_limit_counts_as_changes_made_here(self):
        self.box.extend(_seed(2))
        self.assertEqual(self.box.user_count(), 2)

    def test_a_document_offered_by_an_older_version_stops_counting(self):
        """
        Queued before anything was noted. Past the limit, a queue can only
        hold an offered document, and the first change after the update
        notes all of it as one.
        """
        self.box.extend(_seed(LIMIT + 1), allow_overflow=True)
        os.remove(self.box.seeds_path)
        self.assertEqual(self.box.user_count(), LIMIT + 1)
        self.assertEqual(self.change(), LIMIT + 2)
        self.assertEqual(self.box.user_count(), 1)
        for _ in range(LIMIT - 1):
            self.change()
        with self.assertRaises(OutboxFull):
            self.change()

    def test_a_queue_at_the_limit_with_no_note_is_full_as_it_always_was(self):
        """The changes of the user's own reach the limit and no further - no document in it."""
        for _ in range(LIMIT):
            self.change()
        self.assertFalse(os.path.exists(self.box.seeds_path))
        with self.assertRaises(OutboxFull):
            self.change()

    def test_a_damaged_note_is_as_good_as_none(self):
        self.box.extend(_seed(LIMIT + 1), allow_overflow=True)
        with open(self.box.seeds_path, 'w', encoding='utf-8') as handle:
            handle.write('{not json')
        self.assertEqual(self.box.user_count(), LIMIT + 1)


class TestARefusedChangeIsNotSilent(_Queue):

    def setUp(self):
        super().setUp()
        config_dir = mock.patch.object(sync_client, 'config_dir', lambda: self.tmp)
        config_dir.start()
        self.addCleanup(config_dir.stop)
        was = sync_log.is_enabled()
        sync_log.configure({'sync': {'enabled': True, 'log_enabled': True}})
        self.addCleanup(sync_log.configure, {'sync': {'log_enabled': was}})
        for _ in range(LIMIT):
            self.change()

    def logged(self, event):
        return [line for line in sync_log.tail(1000) if (' %s ' % event) in line + ' ']

    def refuse(self, times=1):
        for _ in range(times):
            with self.assertRaises(OutboxFull):
                self.change()

    def test_it_is_recorded_and_logged(self):
        self.refuse(3)
        record = self.box.refused()
        self.assertEqual(record['count'], 3)
        self.assertTrue(record['since'] and record['last'])
        self.assertEqual(len(self.logged('outbox.full')), 1)

    def test_nothing_is_recorded_while_there_is_room(self):
        self.assertIsNone(self.box.refused())
        self.assertFalse(self.logged('outbox.full'))

    def test_once_there_is_room_again_the_record_stays_until_seen(self):
        self.refuse(2)
        self.drop_front(1)
        self.change()
        self.assertEqual(len(self.logged('outbox.room')), 1)
        self.assertEqual(self.box.refused()['count'], 2)
        self.assertTrue(self.box.forget_refused())
        self.assertIsNone(self.box.refused())
        self.assertFalse(self.box.forget_refused())

    def test_an_ok_for_fewer_than_are_recorded_keeps_the_record(self):
        """More were refused between drawing the notice and the click: those are shown in turn."""
        self.refuse(2)
        self.assertFalse(self.box.forget_refused(1))
        self.assertEqual(self.box.refused()['count'], 2)
        self.assertTrue(self.box.forget_refused(2))
        self.assertIsNone(self.box.refused())

    def test_a_second_run_of_refusals_is_logged_again_and_counted_on(self):
        self.refuse()
        self.drop_front(1)
        self.change()
        self.refuse()
        self.assertEqual(len(self.logged('outbox.full')), 2)
        self.assertEqual(self.box.refused()['count'], 2)

    def test_a_change_made_through_the_tracker_leaves_the_record(self):
        """_emit() still swallows the refusal; the record is what is left of it."""
        tracker = TimeTracker(os.path.join(self.tmp, 'data.json'), op_outbox=self.box)
        tracker.add_main_project('Work')
        self.assertEqual([p['main_project_name'] for p in tracker.data['projects']], ['Work'])
        self.assertEqual(self.box.refused()['count'], 1)

    def test_the_status_says_so(self):
        default = mock.patch.object(sync_outbox, 'outbox_path', lambda: self.box.path)
        default.start()
        self.addCleanup(default.stop)
        self.assertTrue(sync_engine.status_summary()['queue_full'])
        self.assertIsNone(sync_engine.status_summary()['refused'])
        self.refuse()
        summary = sync_engine.status_summary()
        self.assertTrue(summary['queue_full'])
        self.assertEqual(summary['refused']['count'], 1)
        self.drop_front(1)
        summary = sync_engine.status_summary()
        self.assertFalse(summary['queue_full'])
        self.assertEqual(summary['refused']['count'], 1)


class TestTheChangeIsSent(unittest.TestCase):
    """Behind a document over the limit, through the worker's cycle, to the server."""

    def setUp(self):
        sync_engine._wake.clear()
        self.tmp = tempfile.mkdtemp(prefix='tc-outbox-sent-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.server = FakeServer()
        for name, value in (('config_dir', lambda: self.tmp),
                            ('head', self.server.head_reply),
                            ('push', self.server.push),
                            ('pull', self.server.pull),
                            ('load_credentials', lambda: {'token': 't',
                                                          'base_url': 'https://x/index.php'}),
                            ('get_snapshot', self.server.get_snapshot),
                            ('put_snapshot', self.server.put_snapshot)):
            patcher = mock.patch.object(sync_client, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(sync_engine.stop)
        limit = mock.patch.object(sync_outbox, 'MAX_PENDING', LIMIT)
        limit.start()
        self.addCleanup(limit.stop)
        self.outbox = Outbox()
        tracker = TimeTracker(os.path.join(self.tmp, 'data.json'), op_outbox=NoOutbox())
        for i in range(LIMIT):
            tracker.add_main_project('Project %d' % i)
            tracker.add_task('Project %d' % i, 'Task')
        self.tracker = TimeTracker(os.path.join(self.tmp, 'data.json'), op_outbox=self.outbox)

    def test_a_change_made_while_the_document_drains_reaches_the_server(self):
        sync_engine.offer_document(self.tracker)
        sync_engine.run_cycle(self.outbox)
        offered = sync_engine.apply_pending(self.tracker)['offered']
        self.assertGreater(offered, LIMIT)
        self.tracker.add_main_project('Made while it drained')
        self.assertIsNone(self.outbox.refused())

        for _ in range(10):
            if not self.outbox.has_pending():
                break
            sync_engine.run_cycle(self.outbox)
        self.assertFalse(self.outbox.has_pending())
        names = [e.get('f', {}).get('name') for e in self.server.log if e['op'] == 'project.create']
        self.assertIn('Made while it drained', names)


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestTheNotice(unittest.TestCase):
    """At the top of every screen, until the user has seen it."""

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix='tc-outbox-notice-')
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.scratch)
        environment = mock.patch.dict(
            os.environ, {'TC_CONFIG_DIR': os.path.join(self.scratch, 'config')})
        environment.start()
        self.addCleanup(environment.stop)
        os.makedirs(os.path.join(self.scratch, 'config'))
        for name in ('ensure_started', 'nudge'):
            patcher = mock.patch.object(sync_engine, name, mock.MagicMock(return_value=True))
            patcher.start()
            self.addCleanup(patcher.stop)
        limit = mock.patch.object(sync_outbox, 'MAX_PENDING', LIMIT)
        limit.start()
        self.addCleanup(limit.stop)
        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump({'language': 'en', 'data_file': 'data.json', 'mcp_server_enabled': False,
                       'update': {'github_repo': ''},
                       'sync': {'enabled': True, 'base_url': 'https://example.invalid/tc'}},
                      handle)
        TimeTracker('data.json', op_outbox=NoOutbox()).add_main_project('Work')
        self.box = Outbox()
        self.app = AppTest.from_file(VIEW, default_timeout=30)
        self.app.session_state['menu'] = 'list_main_projects'

    def _run(self):
        self.app.run()
        self.assertFalse(self.app.exception, [e.value for e in self.app.exception])

    def _warnings(self):
        return [w.value for w in self.app.warning]

    def _fill(self, refused=0):
        for _ in range(LIMIT):
            self.box.append('task.set', uid='b' * 16, f={'today': True})
        for _ in range(refused):
            with self.assertRaises(OutboxFull):
                self.box.append('task.set', uid='b' * 16, f={'today': True})

    def test_nothing_while_all_is_well(self):
        self._run()
        self.assertFalse([w for w in self._warnings() if 'queue' in w])

    def test_while_the_queue_is_full(self):
        self._fill(refused=2)
        self._run()
        shown = [w for w in self._warnings() if 'not being synchronised' in w]
        self.assertEqual(len(shown), 1, self._warnings())
        self.assertIn('2 changes made since', shown[0])
        self.assertFalse([b for b in self.app.button if b.key == 'sync_refused_seen'])

    def test_afterwards_until_the_user_has_seen_it(self):
        self._fill(refused=3)
        self.box.drop([e['lc'] for e in self.box.head(1)])
        self._run()
        shown = [w for w in self._warnings() if 'were not synchronised' in w]
        self.assertEqual(len(shown), 1, self._warnings())
        self.assertIn('3 changes made between', shown[0])
        self._run()
        self.assertTrue([w for w in self._warnings() if 'were not synchronised' in w])

        [ok] = [b for b in self.app.button if b.key == 'sync_refused_seen']
        ok.click()
        self._run()
        self.assertFalse([w for w in self._warnings() if 'synchronised' in w])
        self.assertIsNone(self.box.refused())


if __name__ == '__main__':
    unittest.main()
