"""
The outgoing queue of operations waiting to reach the server.

Every change made locally is recorded here as an intention - "set the
priority of task X to 3" - and stays until the server has acknowledged it.
That is what lets the app be used offline and catch up later, and it is why
the queue has to survive a restart.

WHERE IT LIVES
--------------
Beside the credential, in the per-user configuration directory, not beside
data.json. Two reasons. It is per-machine state - "what has THIS machine not
sent yet" means nothing on another one - and the data file's location is a
setting the user can point at a shared or cloud-synced folder, where a queue
would be picked up by a second machine and replayed as if it were its own.

THE SEQUENCE NUMBER
-------------------
Each operation carries an `lc` that must rise strictly and never repeat for
this device: the server treats anything at or below what it has already seen
from a device as a repeat and drops it. That is exactly the behaviour that
makes a lost response harmless - and exactly what turns a duplicate number
into silent data loss. Since the GUI and the MCP/REST/SOAP servers can all be
appending at once, the number is handed out under a lock rather than from a
counter held in one process's memory.

The counter cannot be derived from the queue alone. A successful sync empties
it, and the next number would then start again at one - which the server has
already seen and would discard, silently, for ever after. So the high-water
mark is kept in a file of its own, beside the queue and written under the
same lock, and survives the queue being emptied.

WHY MOST ACCESSES DO NOT PARSE IT
---------------------------------
Usually the queue holds a handful of lines. After a long time offline, or
once a whole document has been offered to an empty server, it can hold
hundreds of thousands, and parsing every one of them on every access cost
more than a second each time: for each redraw that shows the sync status,
for each change the user made, and for each batch sent (issue #647). So
counting works on the raw lines, appending reads only the end of the file,
dropping parses only as far as the operations it drops and copies the rest
as it is, and the worker reads only the front of the queue.

The front is enough because file order is lc order, and every writer here
keeps it so: numbers are handed out under the lock, always above everything
already written, and appended at the end; drop() keeps the order of what
remains. The front of the file is therefore the front of the queue, and the
last line carries the highest number. Nothing that could lose or repeat an
operation rests on that alone, though - head() sorts the whole queue when
what it read does not rise, append() takes the stored mark as well, and
drop() does not depend on the order at all.

THE LIMIT, AND WHAT IT COUNTS
-----------------------------
MAX_PENDING stops a queue growing without bound while syncing is broken.
It counts the changes made here, not a document offered to a server
(issue #653). Offering one is a single finite batch, allowed past the limit
because it then drains - 13,800 operations for a real document, 631,000 for
a large one - and while it drained, the limit counted it too: every change
the user made in that time was refused, swallowed by TimeTracker._emit(),
and never reached the other machines, with nothing anywhere to say so.

So the numbers such a batch was given are noted beside the queue, and what
of them is still waiting is left out of the count the limit is checked
against. That needs no parsing: the batch's numbers are consecutive and
the queue is in lc order, so what is left of it is bounded by its last
number and the lowest number still queued. The bound is exact while the
queue drains from the front, which is how the worker drains it; should it
ever be too high, the limit is only that much more generous.

A change refused all the same - twenty thousand of the user's own, a sync
broken for a very long time - is recorded beside the queue as well, and
logged. The interface reads that record and says so until the user has
seen it (see refused()).
"""

import json
import os
import shutil

from datetime import datetime

from tt.filelock import locked, LockTimeout
from tt import sync_client, sync_log


def outbox_path():
    return os.path.join(sync_client.config_dir(), 'sync_outbox.jsonl')


def _lock_path():
    return os.path.join(sync_client.config_dir(), 'sync_outbox.lock')


def _highwater_path():
    return os.path.join(sync_client.config_dir(), 'sync_outbox.hw')


def _beside(path, suffix):
    """A file of the queue's own beside it: q.jsonl -> q<suffix>."""
    return os.path.splitext(path)[0] + suffix


class OutboxFull(RuntimeError):
    """Raised when the queue has grown past the point of being useful."""


# A queue this long means syncing has been failing for a very long time.
# Growing without limit would turn a broken connection into a filled disk,
# and a push that can never fit in one request into a permanent blockage.
MAX_PENDING = 20000

# How much of the end of the file to read for its last operation. One line
# is a few hundred bytes; a note can make one longer, and _tail() reads the
# whole file in the rare case that this does not reach back to a line.
_TAIL_BYTES = 64 * 1024

# Line counts already taken, by file and by what the file looked like then.
# status_summary() asks on every redraw that shows the sync status, and the
# queue rarely changes between two of them.
_counted = {}


def _entry_of(line):
    """The operation on a stripped line, or None if it is not one."""
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    if not isinstance(entry, dict) or 'lc' not in entry:
        return None
    try:
        int(entry['lc'])
    except (TypeError, ValueError, OverflowError):
        return None
    return entry


class Outbox:
    """
    Append-only queue of operations awaiting acknowledgement.

    Every access but pending() costs next to nothing however long the queue
    is (see the module docstring). pending() still parses the lot, because
    its one regular caller - applying what arrived, which replays everything
    not yet sent - needs every operation anyway.
    """

    def __init__(self, path=None, lock_path=None, highwater_path=None,
                 seeds_path=None, refused_path=None):
        self.path = path or outbox_path()
        self.lock_path = lock_path or _lock_path()
        self.highwater_path = highwater_path or _highwater_path()
        # Beside the queue, whichever queue it is: the app's own, or one a
        # caller pointed elsewhere.
        self.seeds_path = seeds_path or _beside(self.path, '.seeds')
        self.refused_path = refused_path or _beside(self.path, '.refused')

    # -- reading ---------------------------------------------------------

    def pending(self):
        """
        Returns the queued operations in the order they were made.

        Sorted by 'lc' rather than trusted to be in file order. The server
        stamps a batch in the order it receives it and then refuses anything
        at or below the highest number it has seen from this device - so
        sending 5 before 3 would make 3 look like a repeat and lose it.

        A line that will not parse is skipped rather than raising. The queue
        is appended to by several processes and a machine can be switched off
        mid-write; one damaged line should cost that one change, not the
        ability to sync at all.
        """
        out = []
        try:
            with open(self.path, 'r', encoding='utf-8', errors='replace') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    entry = _entry_of(line)
                    if entry is not None:
                        out.append(entry)
        except OSError:
            return []
        out.sort(key=lambda e: int(e.get('lc', 0)))
        return out

    def head(self, limit):
        """
        The first `limit` queued operations, in the order they were made.

        What the worker sends from. It never sends more than one batch per
        exchange, so reading the rest of a long queue - and parsing it, and
        sealing it - was work thrown away on every cycle.

        Read from the front of the file, which holds the lowest numbers (see
        the module docstring). Checked anyway: should what was read not rise,
        the file is not in the order this relies on, and the whole queue is
        sorted instead - slower, but never a batch sent out of order.
        """
        limit = int(limit)
        if limit <= 0:
            return []
        out = []
        try:
            with open(self.path, 'r', encoding='utf-8', errors='replace') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    entry = _entry_of(line)
                    if entry is None:
                        continue
                    out.append(entry)
                    if len(out) >= limit:
                        break
        except OSError:
            return []
        numbers = [int(e['lc']) for e in out]
        if any(a >= b for a, b in zip(numbers, numbers[1:])):
            return self.pending()[:limit]
        return out

    def has_pending(self):
        """Whether anything at all is waiting - the cheap form of bool(pending())."""
        return bool(self.head(1))

    def count(self):
        """
        How many operations are waiting, from the number of lines.

        A damaged line - a write cut short when a machine was switched off -
        counts here although pending() skips it, until the next drop() that
        reaches it takes it out, or drop_damaged() finds nothing else left. Until then the number shown is one too high,
        the queue limit is reached one operation early, and the worker may
        look once more for a batch that is not there. Nothing is sent on it.
        """
        try:
            stat = os.stat(self.path)
        except OSError:
            return 0
        looks = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        known = _counted.get(self.path)
        if known is not None and known[0] == looks:
            return known[1]
        lines, last = 0, b'\n'
        try:
            with open(self.path, 'rb') as f:
                for chunk in iter(lambda: f.read(1 << 20), b''):
                    lines += chunk.count(b'\n')
                    last = chunk[-1:]
        except OSError:
            return 0
        if last != b'\n':
            lines += 1                  # the last line has no newline yet
        _counted[self.path] = (looks, lines)
        return lines

    # -- what the limit counts (issue #653) --------------------------------

    def _seed_ranges(self):
        """
        The (first, last) numbers of each offered batch noted, or [].

        One "first last" per line. Plain text rather than JSON: this is read
        on every append, and an append reads no more than the end of the
        queue and its first line (see TestALongQueueIsNotReadInFull).
        """
        ranges = []
        try:
            with open(self.seeds_path, 'r', encoding='utf-8') as f:
                for line in f:
                    parts = line.split()
                    if len(parts) != 2:
                        continue
                    try:
                        first, last = int(parts[0]), int(parts[1])
                    except ValueError:
                        continue
                    if first <= last:
                        ranges.append((first, last))
        except OSError:
            return []
        return ranges

    def _seeds_waiting(self, front=None):
        """
        How many operations of the offered batches are still queued, at most.

        From the lowest number still queued: every number below it has
        gone, and a batch's numbers are consecutive, so what is left of it
        is at most the stretch from there to its last number.
        """
        ranges = self._seed_ranges()
        if not ranges:
            return 0
        if front is None:
            first = self.head(1)
            if not first:
                return 0
            front = int(first[0]['lc'])
        return sum(last - max(first, front) + 1
                   for first, last in ranges if last >= front)

    def user_count(self):
        """
        How many of the changes made here are waiting - what the limit counts.

        count() less what is left of an offered document. Never below zero,
        whatever the two files say.
        """
        waiting = self.count()
        if not waiting:
            return 0
        return max(0, waiting - self._seeds_waiting())

    def is_full(self):
        """Whether the next change made here would be refused."""
        return self.user_count() >= MAX_PENDING

    def _note_seeds(self, first, last):
        """
        Notes an offered batch's numbers. Call only under the lock.

        Batches already drained are dropped from the note, so it stays a
        line or two however often a document is offered.
        """
        head = self.head(1)
        front = int(head[0]['lc']) if head else first
        ranges = [(a, b) for a, b in self._seed_ranges() if b >= front]
        ranges.append((int(first), int(last)))
        tmp = self.seeds_path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(''.join('%d %d\n' % r for r in ranges))
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.seeds_path)

    def _note_older_seeds(self):
        """
        Notes a document offered by an older version. Call only under the lock.

        Before issue #653 nothing was noted, so a document still draining
        when this version is installed would go on counting in full, and
        every change refused until it had gone - hours, for a large one. Such
        a queue gives itself away: nothing but an offered document could take
        it past the limit, since changes were refused at it and a batch that
        would have gone past it was refused whole. So a queue past the limit
        with no note at all has everything in it noted as offered, once -
        the few changes of the user's own among it included, which errs on
        the generous side by at most one full queue. Afterwards the note
        exists, and this costs one stat.
        """
        if os.path.exists(self.seeds_path):
            return
        if self.count() <= MAX_PENDING:
            return
        head = self.head(1)
        last, _ends_line = self._tail()
        if head and last:
            self._note_seeds(int(head[0]['lc']), last)

    # -- changes refused (issue #653) ---------------------------------------

    def refused(self):
        """
        The record of changes the full queue refused, or None.

        :return: {'count': how many, 'since': when the first was refused,
                 'last': when the latest was} - ISO times, local - or None
                 when nothing was refused or the user has seen it.
        """
        try:
            with open(self.refused_path, 'r', encoding='utf-8') as f:
                record = json.load(f)
        except (OSError, ValueError):
            return None
        if not isinstance(record, dict):
            return None
        try:
            count = int(record.get('count', 0))
        except (TypeError, ValueError):
            return None
        if count <= 0:
            return None
        return {'count': count, 'since': record.get('since'), 'last': record.get('last')}

    def forget_refused(self, seen=None):
        """
        Discards the record, once the user has seen it.

        :param seen: How many refused changes the user was shown. A record
            that has grown since - more refused between drawing the notice
            and the click - is kept, so those are shown in turn rather than
            discarded unseen. None discards whatever is there.
        :return: True if a record was discarded.
        """
        with locked(self.lock_path):
            if seen is not None:
                record = self.refused()
                if record is None or record['count'] != int(seen):
                    return False
            try:
                os.remove(self.refused_path)
                return True
            except OSError:
                return False

    def _note_refused(self, waiting):
        """
        Counts one refused change. Call only under the lock.

        The first refusal since the queue last took a change is logged; the
        rest of a run only raise the count, or the log would fill with
        twenty thousand lines saying the same.
        """
        now = datetime.now().isoformat(timespec='seconds')
        record = None
        try:
            with open(self.refused_path, 'r', encoding='utf-8') as f:
                record = json.load(f)
        except (OSError, ValueError):
            pass
        if not isinstance(record, dict):
            record = {}
        try:
            count = int(record.get('count', 0))
        except (TypeError, ValueError):
            count = 0
        if not record.get('open'):
            sync_log.log('outbox.full', waiting=waiting, refused_before=count)
        record = {'count': count + 1, 'since': record.get('since') or now,
                  'last': now, 'open': True}
        tmp = self.refused_path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(record, f)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.refused_path)

    def _note_taken(self):
        """
        Marks the end of a run of refusals, when the queue takes a change
        again. Call only under the lock. One stat when there is no record.
        """
        if not os.path.exists(self.refused_path):
            return
        try:
            with open(self.refused_path, 'r', encoding='utf-8') as f:
                record = json.load(f)
        except (OSError, ValueError):
            return
        if not isinstance(record, dict) or not record.get('open'):
            return
        record['open'] = False
        sync_log.log('outbox.room', refused=record.get('count'))
        tmp = self.refused_path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(record, f)
        os.replace(tmp, self.refused_path)

    # -- the counter -----------------------------------------------------

    def _read_highwater(self):
        """The stored mark, or None when there is no readable one."""
        try:
            with open(self.highwater_path, 'r', encoding='utf-8') as f:
                return int((f.read() or '0').strip() or 0)
        except (OSError, ValueError):
            return None

    def _tail(self):
        """
        The highest number in the queue, and whether the file ends a line.

        Read from the end of the file, where the highest number is. Should
        that stretch hold no whole operation, the whole file is read - rare.

        :return: (highest lc or 0, True if the file is empty or ends in '\\n')
        """
        try:
            with open(self.path, 'rb') as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                if size == 0:
                    return 0, True
                start = max(0, size - _TAIL_BYTES)
                f.seek(start)
                tail = f.read()
        except OSError:
            return 0, True
        ends_line = tail.endswith(b'\n')
        lines = tail.decode('utf-8', errors='replace').split('\n')
        if start > 0:
            lines = lines[1:]               # the first one is cut off
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            entry = _entry_of(line)
            if entry is not None:
                return int(entry['lc']), ends_line
        if start > 0:
            return self._highest_anywhere(), ends_line
        return 0, ends_line

    def _highest_anywhere(self):
        """The highest number in the queue, reading all of it - the slow way, kept for rare cases."""
        return max((int(e['lc']) for e in self.pending()), default=0)

    def _next_lc(self):
        """
        The number the next operation gets. Call only under the lock.

        From the stored mark, which is raised before every line is written
        and so is never below a number in the queue - checked against the
        last line all the same, which costs one read of the end of the file.
        Without a readable mark the whole queue is read, as it always was:
        a number handed out twice would be dropped by the server as a repeat.

        :return: (next lc, whether a newline must go first)
        """
        mark = self._read_highwater()
        last, ends_line = self._tail()
        if mark is None:
            last = max(last, self._highest_anywhere())
            mark = 0
        return max(mark, last) + 1, not ends_line

    def _write_highwater(self, value):
        tmp = self.highwater_path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(str(int(value)))
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.highwater_path)

    # -- writing ---------------------------------------------------------

    def append(self, op, **fields):
        """
        Adds one operation to the queue and returns the number it was given.

        A change refused because the queue is full is recorded first (see
        refused()), so that whoever swallows the exception - TimeTracker's
        _emit() does - does not swallow the only trace of it.

        :param op: One of the operation names the server accepts.
        :raises OutboxFull: when the changes made here that are waiting have
                    reached the limit. An offered document does not count.
        :raises LockTimeout: when another process holds the queue too long.
        """
        # The directory of the queue itself, not the configuration directory:
        # the two are the same in the app, but a caller that passed its own
        # path meant that path.
        os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
        with locked(self.lock_path):
            self._note_older_seeds()
            waiting = self.user_count()
            if waiting >= MAX_PENDING:
                try:
                    self._note_refused(waiting)
                except OSError:
                    pass
                raise OutboxFull(
                    "%d operations are waiting to be sent" % waiting)

            # Read from disk, not from memory, because the next append may
            # well come from a different process - and taken from the
            # high-water mark as well as the queue, because a successful sync
            # empties the queue and the number must not start over.
            next_lc, newline_first = self._next_lc()

            entry = {'op': op, 'lc': next_lc}
            entry.update({k: v for k, v in fields.items() if v is not None})

            # The mark is raised before the line is written. Should the write
            # fail, a number is skipped - which costs nothing, since the
            # server only requires them to rise. The reverse order could hand
            # the same number out twice.
            self._write_highwater(next_lc)
            with open(self.path, 'a', encoding='utf-8') as f:
                # A write cut short by a machine switched off leaves a line
                # without its end. Written straight after it, this one would
                # join it, and the two would be lost together.
                f.write(('\n' if newline_first else '')
                        + json.dumps(entry, ensure_ascii=False) + '\n')
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
            try:
                self._note_taken()
            except OSError:
                pass
        return next_lc

    def offered_lcs(self):
        """The numbers of the operations still queued from offered batches."""
        ranges = self._seed_ranges()
        if not ranges:
            return []
        return [int(op['lc']) for op in self.pending()
                if any(first <= int(op['lc']) <= last for first, last in ranges)]

    def extend(self, operations, allow_overflow=False, replacing=()):
        """
        Adds many operations at once, numbered consecutively.

        The same work as calling append() in a loop, but the lock is taken
        once and the queue is read once, instead of once per operation. That
        matters for the one caller that has thousands of them - offering an
        existing document to an empty server - where the loop would be
        quadratic and would freeze the interface for minutes.

        :param operations: Dicts with an 'op' key and the operation's fields.
        :param allow_overflow: Accept the batch even if it takes the queue
                    past the limit. The limit exists to stop a queue growing
                    without bound while syncing is broken; describing an
                    existing document for a server that has never seen it is
                    the opposite - a single finite batch that then drains. A
                    long history could exceed the limit, and refusing it would
                    mean that machine's document is never offered at all,
                    silently, with nothing anywhere to say why. Such a batch
                    is noted as one, and what is left of it is not counted
                    against the limit afterwards either (issue #653): the
                    changes made while it drains are what the limit is for.
        :param replacing: Numbers of queued operations to take out in the same
                    step, for a machine that joins an account: what it offers
                    stands for what was queued before, and sent as well, that
                    would undo part of it (issue #720). Whoever reads the
                    queue, and however this ends, finds either all of it done
                    or nothing.
        :return: The numbers handed out.
        :raises OutboxFull: when the queue would grow past the limit.
        """
        operations = list(operations)
        replacing = {int(lc) for lc in replacing}
        if not operations:
            self.drop(replacing)
            return []
        os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
        with locked(self.lock_path):
            if not allow_overflow and self.user_count() + len(operations) > MAX_PENDING:
                raise OutboxFull(
                    "%d operations would exceed the queue limit" % len(operations))

            next_lc, newline_first = self._next_lc()

            lines = []
            numbers = []
            for offset, op in enumerate(operations):
                fields = dict(op)
                name = fields.pop('op')
                entry = {'op': name, 'lc': next_lc + offset}
                entry.update({k: v for k, v in fields.items() if v is not None})
                lines.append(json.dumps(entry, ensure_ascii=False))
                numbers.append(entry['lc'])

            self._write_highwater(numbers[-1])
            if allow_overflow:
                # Noted before the lines are written, under the same lock.
                # Should the write fail, the note names numbers nobody has;
                # until the queue has drained past them, the limit is that
                # much more generous - the side to err on. The other order
                # could leave a batch that counts against it.
                self._note_seeds(numbers[0], numbers[-1])
            path, mode = self.path, 'a'
            if replacing:
                lines = [json.dumps(entry, ensure_ascii=False) for entry in self.pending()
                         if int(entry['lc']) not in replacing] + lines
                path, mode, newline_first = self.path + '.tmp', 'w', False
            with open(path, mode, encoding='utf-8') as f:
                f.write(('\n' if newline_first else '') + '\n'.join(lines) + '\n')
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            if replacing:
                os.replace(path, self.path)
        return numbers

    def drop(self, acknowledged_lcs):
        """
        Removes operations the server has confirmed.

        Rewrites the file rather than truncating it, because acknowledgement
        does not have to arrive in order: a batch can be partly accepted and
        partly reported as already known.

        The lines that stay are copied as they are, in the order they were
        in, so the file stays in lc order (see the module docstring) and
        nothing is written out again differently. Lines are read and parsed
        only until every acknowledged operation has been found; the rest of
        the file is then copied in one piece. The worker drops the batch it
        has just sent, which sits at the front, so on a long queue that is a
        few hundred lines parsed rather than all of them - and since it is
        the finding that ends the reading, not the numbers going past, it
        does not matter whether the file really is in order.

        A line that is not an operation at all goes, as it always has, once
        a drop reads that far.

        :return: How many operations were actually taken out.
        """
        done = set(int(x) for x in acknowledged_lcs)
        if not done:
            return 0
        missing = set(done)
        with locked(self.lock_path):
            tmp = self.path + '.tmp'
            try:
                source = open(self.path, 'rb')
            except OSError:
                return 0                    # nothing queued, nothing to drop
            with source, open(tmp, 'wb') as f:
                for raw in source:
                    if not missing:
                        f.write(raw)
                        shutil.copyfileobj(source, f, 1 << 20)
                        break
                    entry = _entry_of(raw.decode('utf-8', errors='replace').strip())
                    if entry is None:
                        continue
                    lc = int(entry['lc'])
                    if lc in done:
                        missing.discard(lc)
                        continue
                    f.write(raw if raw.endswith(b'\n') else raw + b'\n')
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        return len(done) - len(missing)

    def drop_damaged(self):
        """
        Removes what is left when not one line of it is an operation.

        A write cut short at the very end of the queue is never sent, so it
        is never acknowledged, and a drop() only reads as far as what it
        drops - the line would otherwise stay, and the status would report
        one change waiting for ever. The worker calls this when it finds
        nothing to send. Only lines nobody can send go: if one operation is
        still there, nothing is touched.

        :return: How many lines were removed.
        """
        if not os.path.exists(self.path):
            return 0
        with locked(self.lock_path):
            if self.has_pending():
                return 0
            lines = self.count()
            if not lines:
                return 0
            tmp = self.path + '.tmp'
            with open(tmp, 'w', encoding='utf-8'):
                pass
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        return lines

    # And deliberately no clear(). Issue #561: one used to sit here,
    # described as being "for re-seeding a machine", and nothing outside the
    # tests ever called it - the re-offer this app actually built works the
    # other way round, by queueing the whole document on top of whatever is
    # already waiting.
    #
    # Its absence is not a gap. Every place it looked like it belonged is a
    # place where it would quietly delete work nobody could get back: until
    # the server acknowledges an operation this file is the only record of
    # it, and the queue is also what reconcile() replays to keep local edits
    # on top of what arrives from elsewhere. drop() is the operation this
    # class offers instead, and it takes the numbers the server has
    # confirmed - which is the only thing that ever makes a queued operation
    # safe to forget.


def default_outbox_if_enabled(config):
    """
    Returns an Outbox when synchronisation is switched on, otherwise None.

    Keeping the decision here means TimeTracker does not have to know how the
    setting is spelled, and that an absent 'sync' key - every installation
    that predates this feature - simply means off.
    """
    if not isinstance(config, dict):
        return None
    sync_cfg = config.get('sync')
    if not isinstance(sync_cfg, dict) or not sync_cfg.get('enabled'):
        return None
    return Outbox()
