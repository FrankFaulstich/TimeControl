import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
import unittest.mock

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path.append(REPO)

from tt.sync_outbox import Outbox, OutboxFull
from tt.filelock import locked, LockTimeout


class TestOutbox(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.box = Outbox(path=os.path.join(self.tmp, 'q.jsonl'),
                          lock_path=os.path.join(self.tmp, 'q.lock'),
                          highwater_path=os.path.join(self.tmp, 'q.hw'))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_empty_queue_reads_as_empty(self):
        self.assertEqual(self.box.pending(), [])
        self.assertEqual(self.box.count(), 0)

    def test_appending_numbers_operations_from_one_upwards(self):
        self.assertEqual(self.box.append('task.set', uid='a' * 16, f={'p': 1}), 1)
        self.assertEqual(self.box.append('task.set', uid='a' * 16, f={'p': 2}), 2)
        self.assertEqual([e['lc'] for e in self.box.pending()], [1, 2])

    def test_numbering_continues_after_a_restart(self):
        """
        The counter cannot live in one process's memory: the number must never
        repeat for this device, and the next change may well be made by a
        different process - or after the machine was switched off.
        """
        self.box.append('task.set', uid='a' * 16)
        self.box.append('task.set', uid='a' * 16)
        reopened = Outbox(path=self.box.path, lock_path=self.box.lock_path,
                          highwater_path=self.box.highwater_path)
        self.assertEqual(reopened.append('task.set', uid='a' * 16), 3)

    def test_numbering_continues_after_the_middle_is_acknowledged(self):
        """Dropping entry 2 must not let 3 be handed out twice."""
        for _ in range(3):
            self.box.append('task.set', uid='a' * 16)
        self.box.drop([2])
        self.assertEqual([e['lc'] for e in self.box.pending()], [1, 3])
        self.assertEqual(self.box.append('task.set', uid='a' * 16), 4)

    def test_numbering_continues_after_the_queue_has_been_emptied(self):
        """
        The case that ends synchronisation altogether if the counter is read
        from the queue alone. A successful sync drains it; if the next number
        then started again at one, the server - which refuses anything at or
        below what it has already seen from this device - would discard every
        change from that point on, silently and for ever.
        """
        for _ in range(3):
            self.box.append('task.set', uid='a' * 16)
        self.box.drop([1, 2, 3])
        self.assertEqual(self.box.pending(), [])

        self.assertEqual(self.box.append('task.set', uid='a' * 16), 4)

    def test_the_counter_survives_a_restart_with_an_empty_queue(self):
        self.box.append('task.set', uid='a' * 16)
        self.box.drop([1])
        reopened = Outbox(path=self.box.path, lock_path=self.box.lock_path,
                          highwater_path=self.box.highwater_path)
        self.assertEqual(reopened.append('task.set', uid='a' * 16), 2)

    def test_emptying_the_queue_does_not_reset_the_counter(self):
        """
        A successful sync drains the queue. The server still remembers the
        numbers this device has used, so starting over would make everything
        sent afterwards look like a repeat - and be dropped, silently, for
        ever after. That is what the separate high-water file is for.
        """
        self.box.append('task.set', uid='a' * 16)
        self.box.append('task.set', uid='a' * 16)
        self.box.drop([1, 2])
        self.assertEqual(self.box.pending(), [])
        self.assertEqual(self.box.append('task.set', uid='a' * 16), 3)

    def test_operations_are_read_back_in_numbered_order(self):
        """
        The server stamps a batch in the order it receives it, then refuses
        anything at or below the highest number it has seen. Sending 3 after
        5 would therefore lose 3.
        """
        self.box.append('task.set', uid='a' * 16, f={'p': 1})
        self.box.append('task.set', uid='a' * 16, f={'p': 2})
        with open(self.box.path, 'r', encoding='utf-8') as f:
            lines = f.readlines()
        with open(self.box.path, 'w', encoding='utf-8') as f:
            f.writelines(reversed(lines))       # as a concurrent append could
        self.assertEqual([e['lc'] for e in self.box.pending()], [1, 2])

    def test_none_valued_fields_are_left_out(self):
        """Sending an absent value as null would overwrite a real one."""
        self.box.append('task.set', uid='a' * 16, project=None, f={'p': 1})
        entry = self.box.pending()[0]
        self.assertNotIn('project', entry)
        self.assertEqual(entry['f'], {'p': 1})

    def test_dropping_removes_only_what_was_acknowledged(self):
        for _ in range(4):
            self.box.append('task.set', uid='a' * 16)
        self.box.drop([1, 3])
        self.assertEqual([e['lc'] for e in self.box.pending()], [2, 4])

    def test_there_is_no_way_to_discard_the_queue_wholesale(self):
        """
        Issue #561. Dropping takes the numbers the server has confirmed, and
        that is the only reason a queued operation is ever safe to forget:
        until then this file is the only record of the change, and it is
        also what reconcile() replays to keep local edits on top of what
        arrives from elsewhere. A method that emptied it without asking the
        server would lose both, quietly.
        """
        self.assertFalse(hasattr(self.box, 'clear'),
                         "something can empty the queue without an "
                         "acknowledgement again")

    def test_a_damaged_line_costs_one_change_not_the_whole_queue(self):
        """
        Several processes append here and a machine can be switched off
        mid-write. One unreadable line must not make everything else
        unsendable.
        """
        self.box.append('task.set', uid='a' * 16, f={'p': 1})
        with open(self.box.path, 'a', encoding='utf-8') as f:
            f.write('{"op": "task.set", "lc": 2, "f": {"p"\n')      # cut short
        self.box.append('task.set', uid='a' * 16, f={'p': 3})

        surviving = self.box.pending()
        self.assertEqual([e['f']['p'] for e in surviving], [1, 3])

    def test_a_line_that_is_not_an_operation_is_skipped(self):
        """
        Parses as JSON but is not one of ours - a stray line, or a file that
        was something else. Without the number it cannot be sent or
        acknowledged, so it must not reach the batch.
        """
        self.box.append('task.set', uid='a' * 16, f={'p': 1})
        with open(self.box.path, 'a', encoding='utf-8') as f:
            f.write('[1, 2, 3]\n')
            f.write('{"op": "task.set"}\n')        # no number
            f.write('"a string"\n')

        surviving = self.box.pending()
        self.assertEqual([e['lc'] for e in surviving], [1])

    def test_a_batch_that_exactly_fills_the_queue_is_accepted(self):
        """The boundary: at the limit is allowed, past it is not."""
        import tt.sync_outbox as mod
        original = mod.MAX_PENDING
        mod.MAX_PENDING = 3
        try:
            self.assertEqual(len(self.box.extend([{'op': 'task.set'}] * 3)), 3)
        finally:
            mod.MAX_PENDING = original

    def test_the_queue_refuses_to_grow_without_limit(self):
        """
        A queue that grew for ever would turn a long outage into a full disk,
        and a batch that can never fit into one request.
        """
        import tt.sync_outbox as mod
        original = mod.MAX_PENDING
        mod.MAX_PENDING = 3
        try:
            for _ in range(3):
                self.box.append('task.set', uid='a' * 16)
            with self.assertRaises(OutboxFull):
                self.box.append('task.set', uid='a' * 16)
        finally:
            mod.MAX_PENDING = original


    def test_a_bulk_batch_refuses_to_overflow_the_queue_by_default(self):
        import tt.sync_outbox as mod
        original = mod.MAX_PENDING
        mod.MAX_PENDING = 3
        try:
            with self.assertRaises(OutboxFull):
                self.box.extend([{'op': 'task.set', 'uid': 'a' * 16}] * 4)
            self.assertEqual(self.box.pending(), [],
                             "a refused batch left part of itself behind")
        finally:
            mod.MAX_PENDING = original

    def test_but_an_existing_document_may_exceed_it(self):
        """
        The limit is there to stop a queue growing without bound while syncing
        is broken. Describing a document the server has never seen is a single
        finite batch that then drains - and refusing it would mean that
        machine is never offered at all, silently.
        """
        import tt.sync_outbox as mod
        original = mod.MAX_PENDING
        mod.MAX_PENDING = 3
        try:
            numbers = self.box.extend([{'op': 'task.set', 'uid': 'a' * 16}] * 5,
                                      allow_overflow=True)
            self.assertEqual(numbers, [1, 2, 3, 4, 5])
        finally:
            mod.MAX_PENDING = original

    def test_a_batch_can_take_the_place_of_what_was_queued(self):
        """What a machine offers when it joins an account (issue #720)."""
        for n in range(3):
            self.box.append('task.set', uid='u%d' % n, f={'note': 'old'})
        numbers = self.box.extend([{'op': 'task.create', 'uid': 'new'}],
                                  allow_overflow=True, replacing=[1, 3])
        self.assertEqual(numbers, [4])
        self.assertEqual([(op['lc'], op['uid']) for op in self.box.pending()],
                         [(2, 'u1'), (4, 'new')])
        self.assertEqual(self.box.offered_lcs(), [4])

    def test_and_when_that_fails_the_queue_is_as_it_was(self):
        self.box.append('task.set', uid='u', f={'note': 'old'})
        with unittest.mock.patch('tt.sync_outbox.os.replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.box.extend([{'op': 'task.create', 'uid': 'new'}], replacing=[1])
        self.assertEqual([op['uid'] for op in self.box.pending()], ['u'])

    def test_an_empty_batch_can_still_clear_what_it_replaces(self):
        self.box.append('task.set', uid='u', f={'note': 'old'})
        self.assertEqual(self.box.extend([], replacing=[1]), [])
        self.assertEqual(self.box.pending(), [])

    def test_an_empty_batch_does_nothing_at_all(self):
        self.assertEqual(self.box.extend([]), [])
        self.assertEqual(self.box.pending(), [])

    def test_bulk_and_single_appends_share_one_counter(self):
        self.box.append('task.set', uid='a' * 16)
        self.assertEqual(self.box.extend([{'op': 'task.set', 'uid': 'a' * 16}] * 2), [2, 3])
        self.assertEqual(self.box.append('task.set', uid='a' * 16), 4)


class TestALongQueueIsNotReadInFull(unittest.TestCase):
    """
    Issue #647. After a long time offline, or once a whole document has been
    offered to an empty server, the queue holds hundreds of thousands of
    operations. Parsing every one of them on every access cost more than a
    second each time - for each redraw showing the sync status, each change,
    each batch sent. Counting works on the raw lines, appending reads the
    end of the file, dropping parses only as far as what it drops, and the
    worker reads only the front.

    The front is enough because every writer keeps file order equal to lc
    order. That is checked here too, and so is what happens when a file is
    not in order anyway.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.box = Outbox(path=os.path.join(self.tmp, 'q.jsonl'),
                          lock_path=os.path.join(self.tmp, 'q.lock'),
                          highwater_path=os.path.join(self.tmp, 'q.hw'))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fill(self, n):
        return self.box.extend(
            [{'op': 'task.set', 'uid': 'a' * 16, 'f': {'priority': i % 4}}
             for i in range(n)], allow_overflow=True)

    def parsing(self):
        """Counts the lines of the queue that get parsed."""
        return unittest.mock.patch('tt.sync_outbox.json.loads',
                                   side_effect=json.loads)

    def numbers_in_file_order(self):
        with open(self.box.path, 'r', encoding='utf-8') as f:
            return [json.loads(line)['lc'] for line in f if line.strip()]

    # -- not parsing ---------------------------------------------------------

    def test_counting_parses_nothing(self):
        self.fill(1000)
        with self.parsing() as parsed:
            self.assertEqual(self.box.count(), 1000)
        parsed.assert_not_called()

    def test_appending_reads_the_end_of_the_queue_not_all_of_it(self):
        self.fill(1000)
        with self.parsing() as parsed:
            self.assertEqual(self.box.append('task.set', uid='b' * 16), 1001)
        self.assertLessEqual(parsed.call_count, 2)

    def test_a_bulk_append_reads_the_end_of_the_queue_not_all_of_it(self):
        self.fill(1000)
        with self.parsing() as parsed:
            self.assertEqual(self.fill(3), [1001, 1002, 1003])
        self.assertLessEqual(parsed.call_count, 2)

    def test_dropping_parses_only_as_far_as_what_it_drops(self):
        self.fill(1000)
        with self.parsing() as parsed:
            self.assertEqual(self.box.drop(range(1, 501)), 500)
        self.assertEqual(parsed.call_count, 500)
        self.assertEqual([e['lc'] for e in self.box.pending()],
                         list(range(501, 1001)))

    def test_dropping_a_few_from_the_front_parses_a_few(self):
        self.fill(1000)
        with self.parsing() as parsed:
            self.box.drop(range(1, 11))
        self.assertEqual(parsed.call_count, 10)
        self.assertEqual(self.box.count(), 990)

    def test_the_worker_reads_only_the_front(self):
        self.fill(1000)
        with self.parsing() as parsed:
            front = self.box.head(500)
        self.assertEqual([e['lc'] for e in front], list(range(1, 501)))
        self.assertEqual(parsed.call_count, 500)

    def test_asking_whether_anything_waits_reads_one_line(self):
        self.fill(1000)
        with self.parsing() as parsed:
            self.assertTrue(self.box.has_pending())
        self.assertEqual(parsed.call_count, 1)

    # -- the front of the queue ----------------------------------------------

    def test_the_front_of_a_short_queue_is_all_of_it(self):
        self.fill(3)
        self.assertEqual([e['lc'] for e in self.box.head(500)], [1, 2, 3])

    def test_nothing_is_asked_for_nothing_is_read(self):
        self.fill(3)
        self.assertEqual(self.box.head(0), [])

    def test_an_empty_queue_has_no_front(self):
        self.assertEqual(self.box.head(500), [])
        self.assertFalse(self.box.has_pending())

    def test_a_queue_of_damaged_lines_has_nothing_waiting(self):
        """
        count() goes by lines and would say one; what decides whether a
        snapshot may be offered must not be fooled by a line nobody can send.
        """
        with open(self.box.path, 'w', encoding='utf-8') as f:
            f.write('{"op": "task.set", "lc": 1, "f": {"p"\n')
        self.assertFalse(self.box.has_pending())
        self.assertEqual(self.box.head(500), [])

    def test_damaged_lines_at_the_front_are_skipped(self):
        with open(self.box.path, 'w', encoding='utf-8') as f:
            f.write('not json\n')
        self.fill(3)
        self.assertEqual([e['lc'] for e in self.box.head(2)], [1, 2])

    def test_a_front_out_of_order_is_sorted_rather_than_sent_so(self):
        """
        Every writer here keeps file order equal to lc order. Should a file
        not be - edited by hand, or written by something else - the batch is
        still sent in order, because the server would drop a lower number
        sent after a higher one as a repeat.
        """
        self.fill(4)
        with open(self.box.path, 'r', encoding='utf-8') as f:
            lines = f.readlines()
        with open(self.box.path, 'w', encoding='utf-8') as f:
            f.writelines(reversed(lines))
        self.assertEqual([e['lc'] for e in self.box.head(2)], [1, 2])

    # -- file order is lc order ----------------------------------------------

    def test_every_writer_keeps_file_order_equal_to_lc_order(self):
        self.fill(5)
        self.box.append('task.set', uid='b' * 16)
        self.box.drop([2, 4])
        self.fill(3)
        self.box.drop([1])
        self.box.append('task.set', uid='c' * 16)

        in_file = self.numbers_in_file_order()
        self.assertEqual(in_file, sorted(in_file))
        self.assertEqual(in_file, [3, 5, 6, 7, 8, 9, 10])
        self.assertEqual([e['lc'] for e in self.box.pending()], in_file)

    def test_what_stays_is_copied_exactly_as_it_was_written(self):
        """Nothing is parsed and written out again, so nothing can change on the way."""
        self.box.append('task.set', uid='a' * 16, f={'task_name': 'Grüße, "zitiert"\\'})
        self.box.append('task.set', uid='b' * 16, f={'note': 'Zeile\nzwei'})
        self.box.append('task.set', uid='c' * 16, f={'task_name': '✓ fertig'})
        with open(self.box.path, 'rb') as f:
            before = f.read().splitlines(keepends=True)

        self.box.drop([2])
        with open(self.box.path, 'rb') as f:
            after = f.read().splitlines(keepends=True)
        self.assertEqual(after, [before[0], before[2]])

    def test_a_line_that_is_not_an_operation_still_goes_when_dropping(self):
        """
        Among the lines read before every acknowledged one has been found.
        After that the rest of the file is copied in one piece, and a line
        there goes on a later drop that reads that far.
        """
        self.fill(2)
        with open(self.box.path, 'a', encoding='utf-8') as f:
            f.write('[1, 2, 3]\n')
        self.fill(2)
        self.box.drop([3])
        self.assertEqual(self.numbers_in_file_order(), [1, 2, 4])

    def test_a_line_written_another_way_is_still_understood(self):
        """
        Nothing here depends on how a line is laid out: one with its keys in
        another order counts, sorts and drops like any other.
        """
        self.fill(2)
        with open(self.box.path, 'a', encoding='utf-8') as f:
            f.write('{"lc": 3, "uid": "aaaaaaaaaaaaaaaa", "op": "task.set"}\n')
        self.assertEqual([e['lc'] for e in self.box.head(5)], [1, 2, 3])
        self.box.drop([3])
        self.assertEqual([e['lc'] for e in self.box.pending()], [1, 2])

    def test_a_line_without_fields_can_be_dropped(self):
        self.box.append('task.set')
        self.assertEqual(self.box.drop([1]), 1)
        self.assertEqual(self.box.pending(), [])

    def test_drop_says_how_many_it_actually_took_out(self):
        """The worker goes on without a pause only after real progress."""
        self.fill(3)
        self.assertEqual(self.box.drop([2, 7, 8]), 1)
        self.assertEqual(self.box.drop([7, 8]), 0)
        self.assertEqual([e['lc'] for e in self.box.pending()], [1, 3])

    def test_a_queue_out_of_order_still_loses_what_was_acknowledged(self):
        """
        Reading stops once every acknowledged operation has been found, not
        once the numbers go past them - so a file out of order, which head()
        sorts and sends from, is dropped from correctly too. Stopping at the
        first higher number would copy the acknowledged lines straight back,
        and the worker would send the same batch again and again.
        """
        self.fill(1200)
        with open(self.box.path, 'r', encoding='utf-8') as f:
            lines = f.readlines()
        with open(self.box.path, 'w', encoding='utf-8') as f:
            f.writelines(reversed(lines))
        sent = [e['lc'] for e in self.box.head(500)]
        self.assertEqual(sent, list(range(1, 501)))
        self.assertEqual(self.box.drop(sent), 500)
        self.assertEqual([e['lc'] for e in self.box.head(500)], list(range(501, 1001)))
        self.assertEqual(self.box.count(), 700)

    def test_a_line_cut_short_goes_once_a_drop_reaches_it(self):
        """
        A write cut short just before its last brace still looks much like
        an operation. It can never be sent, so it is never acknowledged - and
        it has to go anyway, or the queue would report one waiting change for
        ever.
        """
        self.box.append('task.set', uid='a' * 16, f={'p': 1})
        with open(self.box.highwater_path, 'w', encoding='utf-8') as f:
            f.write('2')
        with open(self.box.path, 'a', encoding='utf-8') as f:
            f.write('{"op": "task.set", "lc": 2, "f": {"p": 1}')     # no final brace
        self.box.append('task.set', uid='a' * 16, f={'p': 3})
        self.assertEqual([e['lc'] for e in self.box.head(5)], [1, 3])

        self.box.drop([1, 3])
        self.assertEqual(self.box.count(), 0)
        self.assertFalse(self.box.has_pending())

    def test_a_damaged_last_line_with_nothing_else_left_goes_too(self):
        """
        The likeliest shape after a crash: the newest write cut short. Every
        drop stops reading before it, so drop_damaged() is what takes it out
        - and only because there is no operation left beside it.
        """
        self.fill(3)
        with open(self.box.path, 'a', encoding='utf-8') as f:
            f.write('{"op": "task.set", "lc": 4, "f": {"p"')
        self.box.drop([1, 2, 3])
        self.assertEqual(self.box.count(), 1)
        self.assertEqual(self.box.drop_damaged(), 1)
        self.assertEqual(self.box.count(), 0)

    def test_nothing_is_removed_while_an_operation_is_left(self):
        self.fill(1)
        with open(self.box.path, 'a', encoding='utf-8') as f:
            f.write('kaputt\n')
        self.assertEqual(self.box.drop_damaged(), 0)
        self.assertEqual([e['lc'] for e in self.box.pending()], [1])
        self.assertEqual(self.box.count(), 2)

    def test_a_write_cut_inside_a_character_does_not_stop_everything(self):
        """
        Cut in the middle of a multi-byte character, the line is not even
        UTF-8. It used to make every read of the queue raise - and with it
        every cycle, silently, for good.
        """
        self.fill(1)
        with open(self.box.highwater_path, 'w', encoding='utf-8') as f:
            f.write('2')                        # raised before the write, as append() does
        with open(self.box.path, 'ab') as f:
            f.write('{"op": "task.set", "lc": 2, "f": {"task_name": "M'.encode('utf-8')
                    + b'\xc3')
        self.fill(1)
        self.assertEqual([e['lc'] for e in self.box.head(5)], [1, 3])
        self.assertEqual([e['lc'] for e in self.box.pending()], [1, 3])
        self.box.drop([1, 3])
        self.assertEqual(self.box.count(), 0)

    def test_a_number_too_large_for_anything_is_not_an_operation(self):
        self.fill(1)
        with open(self.box.path, 'a', encoding='utf-8') as f:
            f.write('{"op": "task.set", "lc": 1e400}\n')
        self.assertEqual([e['lc'] for e in self.box.pending()], [1])
        self.assertEqual([e['lc'] for e in self.box.head(5)], [1])

    def test_two_lines_joined_by_an_older_version_go_too(self):
        """
        Before the newline guard, the next write could land on the end of a
        cut-short line. The joined line ends in a brace and begins like an
        operation, and it is still not one.
        """
        self.fill(1)
        with open(self.box.path, 'a', encoding='utf-8') as f:
            f.write('{"op": "task.set", "lc": 2, "f": {"note": "ha'
                    '{"op": "task.set", "lc": 3, "uid": "aaaaaaaaaaaaaaaa"}\n')
        with open(self.box.highwater_path, 'w', encoding='utf-8') as f:
            f.write('3')
        self.fill(1)
        self.box.drop([1, 4])
        self.assertEqual(self.box.count(), 0)

    def test_the_count_follows_every_change(self):
        """It is remembered between calls, so this is what forgets it."""
        self.fill(3)
        self.assertEqual(self.box.count(), 3)
        self.box.append('task.set', uid='b' * 16)
        self.assertEqual(self.box.count(), 4)
        self.box.drop([1, 2])
        self.assertEqual(self.box.count(), 2)
        self.box.drop([3, 4])
        self.assertEqual(self.box.count(), 0)

    # -- the numbering -------------------------------------------------------

    def test_numbering_comes_from_the_mark_not_from_reading_the_queue(self):
        self.fill(3)
        with unittest.mock.patch.object(Outbox, 'pending', side_effect=AssertionError), \
                unittest.mock.patch.object(Outbox, '_highest_anywhere',
                                           side_effect=AssertionError):
            self.assertEqual(self.box.append('task.set', uid='b' * 16), 4)
            self.assertEqual(self.fill(2), [5, 6])

    def test_a_mark_behind_the_queue_is_overtaken_by_its_last_line(self):
        """
        The mark is raised before each line is written, so it is never behind
        - unless the file was put back from somewhere. A number handed out
        twice would be dropped by the server as a repeat, so the last line is
        checked anyway.
        """
        self.fill(5)
        with open(self.box.highwater_path, 'w', encoding='utf-8') as f:
            f.write('2')
        self.assertEqual(self.box.append('task.set', uid='b' * 16), 6)

    def test_without_a_mark_the_whole_queue_is_read(self):
        self.fill(5)
        with open(self.box.path, 'a', encoding='utf-8') as f:
            f.write('{"op": "task.set"}\n')        # the last line has no number
        os.remove(self.box.highwater_path)
        self.assertEqual(self.box.append('task.set', uid='b' * 16), 6)

    def test_an_unreadable_mark_is_the_same_as_none(self):
        self.fill(5)
        with open(self.box.highwater_path, 'w', encoding='utf-8') as f:
            f.write('kaputt')
        self.assertEqual(self.box.append('task.set', uid='b' * 16), 6)

    def test_a_last_line_longer_than_the_end_that_is_read(self):
        """
        The end of the file is read in one piece, and one note can be longer.
        The mark is left behind the queue here, so that only reading further
        back can find the number the next operation has to beat.
        """
        self.box.append('task.set', uid='a' * 16)
        self.box.append('task.set', uid='a' * 16, f={'note': 'x' * 200000})
        with open(self.box.highwater_path, 'w', encoding='utf-8') as f:
            f.write('1')
        self.assertEqual(self.box.append('task.set', uid='b' * 16), 3)

    def test_a_line_cut_short_does_not_take_the_next_one_with_it(self):
        """
        A machine switched off in the middle of a write leaves a line without
        its end. The next one used to be written straight after it, joining
        the two into one line that would not parse - and losing both.
        """
        self.box.append('task.set', uid='a' * 16, f={'p': 1})
        with open(self.box.path, 'a', encoding='utf-8') as f:
            f.write('{"op": "task.set", "lc": 2, "f": {"p"')    # no newline
        self.box.append('task.set', uid='a' * 16, f={'p': 3})
        self.fill(1)

        self.assertEqual([e.get('f', {}).get('p') for e in self.box.pending()],
                         [1, 3, None])
        self.assertEqual(len(self.box.pending()), 3)


class TestTheQueueMakesItsOwnDirectory(unittest.TestCase):
    """
    On a machine that has never synced there is no configuration directory
    yet, and the first change recorded has to create it rather than fail.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, 'never', 'been', 'here')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _box(self):
        return Outbox(path=os.path.join(self.root, 'q.jsonl'),
                      lock_path=os.path.join(self.root, 'q.lock'),
                      highwater_path=os.path.join(self.root, 'q.hw'))

    def test_a_single_append_creates_it(self):
        self.assertEqual(self._box().append('task.set', uid='a' * 16), 1)
        self.assertTrue(os.path.isdir(self.root))

    def test_a_bulk_append_creates_it(self):
        self.assertEqual(self._box().extend([{'op': 'task.set'}]), [1])
        self.assertTrue(os.path.isdir(self.root))


class TestWhetherTheQueueIsUsedAtAll(unittest.TestCase):
    """
    Every installation without synchronisation configured - which is all of
    them until somebody switches it on - must get no queue whatsoever.
    """

    def test_no_queue_unless_it_is_switched_on(self):
        from tt.sync_outbox import default_outbox_if_enabled
        for config in ({}, None, 'nonsense', {'sync': None}, {'sync': 'yes'},
                       {'sync': {}}, {'sync': {'enabled': False}}):
            self.assertIsNone(default_outbox_if_enabled(config), repr(config))

    def test_a_queue_once_it_is(self):
        from tt.sync_outbox import default_outbox_if_enabled, Outbox
        self.assertIsInstance(default_outbox_if_enabled({'sync': {'enabled': True}}), Outbox)


class TestFileLock(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.lock = os.path.join(self.tmp, 'x.lock')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_the_lock_can_be_taken_and_released(self):
        with locked(self.lock):
            pass
        with locked(self.lock):
            pass

    def test_two_threads_of_one_process_exclude_each_other(self):
        """
        Not the same guarantee as between processes, and the one the sync
        worker actually depends on: it runs in a thread beside the one drawing
        the interface, and both reach for the queue and the inbox. On POSIX
        flock attaches to the open file description, and locked() opens a
        fresh handle each time, so this holds - but it holds by accident of
        that detail rather than by design, which is why it is pinned here.
        """
        import threading
        holding = threading.Event()
        release = threading.Event()
        refused = []

        def hold():
            with locked(self.lock):
                holding.set()
                release.wait(5)

        keeper = threading.Thread(target=hold, daemon=True)
        keeper.start()
        self.assertTrue(holding.wait(5), "the first thread never took the lock")
        try:
            with locked(self.lock, timeout=0.3):
                refused.append(False)
        except LockTimeout:
            refused.append(True)
        finally:
            release.set()
            keeper.join(5)

        self.assertEqual(refused, [True],
                         "a second thread walked straight into a held lock")

    def test_the_lock_is_free_again_once_the_holder_lets_go(self):
        with locked(self.lock):
            pass
        with locked(self.lock, timeout=0.3):
            pass

    def test_a_lock_in_a_directory_that_does_not_exist_yet(self):
        """The configuration directory on a machine that has never synced."""
        nested = os.path.join(self.tmp, 'not', 'yet', 'there.lock')
        with locked(nested):
            pass
        self.assertTrue(os.path.exists(nested))

    def test_waiting_gives_up_instead_of_hanging_for_ever(self):
        """
        Blocking indefinitely on a lock some crashed process appears to hold
        would freeze the interface this runs behind. Failing lets the caller
        try again on the next cycle.
        """
        helper = textwrap.dedent("""
            import sys, time
            sys.path.insert(0, %r)
            from tt.filelock import locked
            with locked(%r):
                print("held", flush=True)
                time.sleep(5)
        """) % (REPO, self.lock)
        child = subprocess.Popen([sys.executable, '-c', helper], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), "held")
            with self.assertRaises(LockTimeout):
                with locked(self.lock, timeout=0.5):
                    pass
        finally:
            child.kill()
            child.wait()
            child.stdout.close()


class TestConcurrentAppends(unittest.TestCase):
    """
    The reason the lock exists. The GUI and the MCP, REST and SOAP servers can
    all be recording changes at the same moment. Two of them handing the same
    number to two different operations would make the server treat the second
    as a repeat and discard it - a change lost without any error anywhere.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, 'q.jsonl')
        self.lock = os.path.join(self.tmp, 'q.lock')
        self.hw = os.path.join(self.tmp, 'q.hw')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_four_processes_never_reuse_a_number(self):
        per_process = 25
        workers = 4
        helper = textwrap.dedent("""
            import sys
            sys.path.insert(0, %r)
            from tt.sync_outbox import Outbox
            box = Outbox(path=%r, lock_path=%r, highwater_path=%r)
            for i in range(%d):
                box.append('task.set', uid='a'*16, f={'i': i})
        """) % (REPO, self.path, self.lock, self.hw, per_process)

        children = [subprocess.Popen([sys.executable, '-c', helper]) for _ in range(workers)]
        for child in children:
            self.assertEqual(child.wait(timeout=60), 0)

        entries = Outbox(path=self.path, lock_path=self.lock,
                         highwater_path=self.hw).pending()
        numbers = [e['lc'] for e in entries]

        self.assertEqual(len(numbers), workers * per_process,
                         "an append was lost entirely")
        self.assertEqual(len(set(numbers)), len(numbers),
                         "the same number was handed out twice - a change would be dropped")
        self.assertEqual(sorted(numbers), list(range(1, workers * per_process + 1)),
                         "the numbering has gaps or does not start at one")


if __name__ == '__main__':
    unittest.main()
