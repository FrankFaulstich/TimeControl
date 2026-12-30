"""
Keeping the machines in step, without anyone waiting for it.

WHAT RUNS WHERE, AND WHY IT IS SPLIT
------------------------------------
The work divides into a slow half and a fast half, and they must not happen
in the same place.

*The slow half is the network.* It runs in one background thread per process
and touches nothing but the outgoing queue and its own state files. It never
opens data.json and never calls into Streamlit. What it fetches is written to
an inbox on disk and left there.

*The fast half is applying what arrived.* It runs on the thread that draws
the interface, at the top of a redraw, on the document that thread already
holds. That is the whole reason for the split: the interface keeps its
document in memory between redraws, so a background thread writing the file
would be overwritten by the next thing the user did - a lost update that
reports nothing. Applying on the drawing thread, into the document it is
already holding, makes that impossible rather than unlikely.

The inbox is durable, so a machine switched off between the two halves loses
nothing: the operations are on disk and are applied on the next start.

WHY NOT SIMPLY CALL IT WHEN THE VIEW CHANGES
--------------------------------------------
That is how the update check used to work, until its pauses added up as well
and it moved into a thread of its own too (issue #641). Here they would never
have been tolerable: a sync runs every few minutes, and a server that has
gone away would stall every navigation for the length of the timeout. Hence
a thread, and hence nothing in the interface ever waiting on it.

ONE CYCLE AT A TIME, ACROSS PROCESSES
-------------------------------------
The GUI, the MCP server and the REST server are separate processes sharing
one queue. Two of them pushing at once would interleave their batches, so a
cycle holds a lock; whoever cannot take it skips that round rather than
waiting.
"""

import contextlib
import copy
import json
import os
import shutil
import threading
import time
import uuid
from datetime import datetime

from tt import sync_client
from tt.filelock import locked, LockTimeout
from tt import sync_log
from tt import sync_crypto, sync_secret
from tt.sync_apply import (Report, adopt_snapshot, join_server, reconcile,
                           seed_operations, server_document)
from tt.sync_outbox import Outbox

# How long between cycles when everything is working. The user asked for
# "several minutes": long enough that this is invisible, short enough that
# moving between machines over a coffee break does not need a nudge.
DEFAULT_INTERVAL_MINUTES = 5

# After a failure, back off rather than hammering a server that is down or
# a connection that is not there. Doubles each time up to the ceiling.
BACKOFF_START_SECONDS = 60
BACKOFF_MAX_SECONDS = 30 * 60

# How often the worker wakes to see whether anything is due. Short enough to
# react to a nudge promptly, long enough to cost nothing.
TICK_SECONDS = 2.0

# How long the worker waits before repeating a cycle that stopped at one of
# this machine's own locks (issue #654) - the inbox, typically, while the
# interface applies a large re-offer for a few seconds. Long enough not to
# queue up behind it again at once, far shorter than the interval it would
# otherwise wait for.
LOCAL_BUSY_RETRY_SECONDS = 10.0

# Failures that will not fix themselves by trying again. Retrying an address
# that is not a sync server, or a token the server has revoked, for ever is
# just noise - the user has to do something.
TERMINAL_ERRORS = frozenset((
    'not_signed_in', 'invalid_token', 'https_required',
    'not_installed', 'bad_response', 'tls_failed',
    # The address in the settings is not the one the token belongs to. Only
    # signing in again resolves that, so asking again sooner changes nothing.
    'address_changed',
    # The account is full on the server. Space comes back only when a device
    # that is caught up sends a snapshot, or the operator raises the limit -
    # neither of which a retry a minute from now brings any closer. The
    # operations stay queued throughout; nothing was stored, so nothing is
    # acknowledged and nothing is dropped.
    'quota_exceeded',
    # Encryption is switched on for this account but this machine cannot take
    # part. Every one of these waits on a person - typing the passphrase,
    # correcting a setting - so retrying sooner would only fill the log.
    'e2ee_locked', 'e2ee_stale', 'e2ee_no_salt',
    # The passphrase typed while the server was out of reach does not open
    # what it holds.
    'e2ee_wrong_passphrase',
    # Something sealed arrived that this machine cannot read. Carrying on
    # would mean applying nothing and moving the cursor past it anyway, which
    # is how a machine silently stops receiving and nobody finds out.
    'e2ee_sealed_but_off', 'e2ee_cannot_open',
    # Sealed with a key this machine does not hold at all - which almost
    # always means the passphrase was changed somewhere else. Its own code
    # because the answer differs: not "something is broken" but "type the new
    # passphrase here too".
    'e2ee_unknown_key',
    # The server's account of what happened does not match what the sealing
    # device said about itself, or an operation has come round a second time.
    # Neither happens by accident, and neither clears itself.
    'e2ee_wrong_device', 'e2ee_out_of_order',
))


# The configuration, as ensure_started() last saw it. A cycle runs on a worker
# thread that is never handed the settings, and the encryption needs them - the
# same arrangement _interval_minutes below already uses, for the same reason.
#
# The configuration rather than the key: status() is asked afresh every cycle,
# so a passphrase typed in the settings takes effect on the next round without
# anything having to be restarted, and a key that stops being valid stops being
# used just as promptly.
_config_seen = None

# What to report when the key store cannot supply a key. The cycle spells
# these out one by one so the message-coverage test can find them in the
# source; this is for the paths that return a code rather than record one.
_E2EE_NOT_READY = {
    sync_secret.LOCKED: 'e2ee_locked',
    sync_secret.UNCHECKED: 'e2ee_unchecked',
    sync_secret.STALE: 'e2ee_stale',
    sync_secret.NO_SALT: 'e2ee_no_salt',
    sync_secret.NOT_SIGNED_IN: 'not_signed_in',
    sync_secret.OFF: 'e2ee_off',
}


def _sealing():
    """
    What this cycle may do about encryption, and with what.

    :return: (state, key, account). The key is None unless the state is READY;
             see tt/sync_secret.py for what the other states mean.
    :rtype: tuple
    """
    state, key = sync_secret.status(_config_seen)
    return state, key, sync_secret.account_context()


def _open_with_any(attempt, named):
    """
    Tries every key this machine holds, and says which kind of failure it was.

    The identifier an envelope carries is a hint and nothing more - it travels
    outside the ciphertext and nothing authenticates it - so it is not used to
    pick a key, only to explain a failure once every key has been tried. That
    distinction matters to the person reading the message: "somebody changed
    the passphrase" and "this arrived damaged" want entirely different moves,
    and one of the moves available to them cannot be undone.

    :param attempt: Called with one key; raises OpenError when it will not do.
    :param named: The identifier the envelope carries, if any.
    :raises _SealedButUnreadable: carrying the code that fits what happened.
    """
    for key in sync_secret.keyring(_config_seen):
        try:
            return attempt(key)
        except sync_crypto.OpenError:
            continue
    if not sync_secret.holds_key_named(_config_seen, named):
        raise _SealedButUnreadable('e2ee_unknown_key')
    raise _SealedButUnreadable('e2ee_cannot_open')


def _note_where_sealing_began(state):
    """
    Records the point in the log below which everything is still readable.

    Switching encryption on does not reach back. Everything this account sent
    before it stays in the log exactly as it was, and a snapshot is the only
    thing that takes those segments out of the reading path - so until one
    covers them, "encrypted" is true of what is being written and false of
    what is already there.

    Written once, on the first cycle that can seal. Zero for an account that
    was encrypted before it ever synchronised, which is the honest answer for
    that case: there is no readable history to be rid of.
    """
    if state.get('sealed_from') is not None:
        return int(state['sealed_from'])
    began = int(state.get('base_seq', 0))
    write_state({'sealed_from': began})
    sync_log.log('e2ee.began', below=began)
    return began


def history_is_still_readable(state=None):
    """
    Whether the server still holds this account's earlier work in the clear.

    The settings screen asks this so that it can say what is actually true.
    "The server stores only ciphertext" is a promise about the future the
    moment encryption is switched on, and only a promise about the past once
    a sealed snapshot has taken the old segments out of the log.

    :rtype: bool
    """
    if not sync_secret.is_enabled(_config_seen):
        return False
    state = read_state() if state is None else state
    began = state.get('sealed_from')
    if not began:
        # None: no cycle has been able to seal yet, so nothing has been
        # promised. Zero: encrypted before this account ever synchronised,
        # and there is no readable past to be rid of.
        return False
    return int(state.get('snapshot_seq') or 0) < int(began)


def _seal_batch(wire, key, account):
    """
    Wraps a batch for a server that is not allowed to read it.

    Applied to the wire projection rather than the queued operation, so the
    envelope carries no trace of the queue's own bookkeeping - and applied
    before the batch is measured, because what has to fit inside the server's
    body limit is the sealed form, which is about a third larger.

    Each operation is also told which device sealed it, inside the ciphertext.
    The server stamps that outside as well, but its stamp is its own word: it
    is not covered by any signature, so a server minded to could relabel one
    machine's work as another's. Nothing about the content would give that
    away, and the duplicate counters are kept per device - so a relabelled
    stream reads as gaps and repeats in two devices at once. Sealed in, the
    two can be held against each other on arrival.
    """
    try:
        mine = sync_client.device_identity()['device_uid']
    except Exception:
        # Without an identity there is nothing to claim. Sealing without it is
        # what every operation did before this existed, and the check on the
        # other side only applies when a claim is actually there.
        mine = None
    return [sync_crypto.seal(dict(op, dev=mine) if mine else op, key, account)
            for op in wire]


def _open_incoming(ops, key, account):
    """
    Turns what the server handed back into operations this machine can apply.

    Plain operations pass through untouched. That is not laxity: while an
    account is being switched over, a machine that has not met anything
    sealed yet still sends plain text, and refusing it would lose that work
    rather than protect it. The direction that matters is the other one, and
    it is refused - see below, and _sealed_on_the_server() for the sending
    side of it.

    The server stamps `s` and `dev` onto every entry as it stores it
    (tc_log_append() in php-server/tc/lib/oplog.php), outside anything that was sealed.
    They are carried across onto the opened operation because the order and
    the recognition of this machine's own work both depend on them.

    :raises _SealedButUnreadable: something sealed arrived that this machine
            cannot read. Raised rather than skipped: an operation quietly
            dropped here would take the cursor past it, and the machine would
            go on syncing while never receiving anything again.
    """
    out = []
    for op in ops:
        if not sync_crypto.is_sealed(op):
            out.append(op)
            continue
        if key is None:
            raise _SealedButUnreadable('e2ee_sealed_but_off')
        opened = _open_with_any(
            lambda k: sync_crypto.open_sealed(op, k, account),
            sync_crypto.sealed_key_id(op))

        # The sealer named its own device; the server stamped one too. They
        # have to agree. Only operations sealed before this existed carry no
        # claim, and those are simply taken as they always were.
        claimed, stamped = opened.get('dev'), op.get('dev')
        if claimed is not None and stamped is not None and claimed != stamped:
            raise _SealedButUnreadable('e2ee_wrong_device')

        for carried in ('s', 'dev'):
            if carried in op:
                opened[carried] = op[carried]
        out.append(opened)
    return out


def _check_device_sequence(ops, seen):
    """
    Holds each device's counter to the one rule it can be held to.

    WHAT IS ENFORCED, AND WHY ONLY THIS
    -----------------------------------
    A device's `lc` rises strictly and never repeats - that is the whole basis
    of the server's duplicate suppression - and a device pushes in that order,
    so within one device the server's numbering runs the same way. A counter
    that comes back level or lower is therefore an operation being played a
    second time, or two being swapped round. Neither can happen by accident,
    so both stop the cycle.

    A GAP IS NOT AN ALARM. It looks like the strongest signal there is -
    something was withheld - and it is the one thing here that cannot be told
    apart from ordinary life. The queue raises its counter before it writes
    the line, so a write that fails burns a number for good; the comment in
    tt/sync_outbox.py says so in as many words. Treating that as tampering
    would stop synchronising over a full disk, and a false accusation that
    halts the sync is worse than the thing it claims to prevent. Gaps are
    written to the diagnostic log and left at that.

    WHAT NONE OF THIS REACHES
    -------------------------
    The order BETWEEN devices. Which of two machines' edits wins is decided by
    the sequence number, and the server hands those out - there is no ordering
    the clients can compute for themselves to hold it to. Nor does it catch a
    server that simply never delivers another device's work at all: absence of
    something you were never told about leaves no trace to find.

    :param seen: {device: highest lc applied}. Not modified.
    :return: The map as it stands after these operations.
    :raises _SealedButUnreadable: on a repeat or a swap.
    """
    updated = dict(seen)
    for op in ops:
        device, lc = op.get('dev'), op.get('lc')
        if not isinstance(device, str) or not isinstance(lc, int):
            continue
        highest = updated.get(device)
        if highest is not None:
            if lc <= highest:
                sync_log.log('device.out_of_order', dev=device[:8],
                             lc=lc, highest=highest)
                raise _SealedButUnreadable('e2ee_out_of_order')
            if lc > highest + 1:
                sync_log.log('device.gap', dev=device[:8],
                             lc=lc, after=highest)
        updated[device] = lc
    return updated


class _SealedButUnreadable(Exception):
    """Carries the failure code for a cycle that must stop where it is."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def state_path():
    return os.path.join(sync_client.config_dir(), 'sync_state.json')


def inbox_path():
    return os.path.join(sync_client.config_dir(), 'sync_inbox.jsonl')


def _cycle_lock_path():
    return os.path.join(sync_client.config_dir(), 'sync_cycle.lock')


def _state_lock_path():
    return os.path.join(sync_client.config_dir(), 'sync_state.lock')


def _seed_lock_path():
    return os.path.join(sync_client.config_dir(), 'sync_seed.lock')


def switches_path():
    return os.path.join(sync_client.config_dir(), 'sync_switches.json')


def _switches_lock_path():
    return os.path.join(sync_client.config_dir(), 'sync_switches.lock')


def staged_snapshot_path():
    """
    Where the drawing thread leaves a document for the worker to offer.

    The two halves keep their usual division of labour: reading the document
    belongs to the thread that owns it, and talking to the server belongs to
    the worker. A snapshot needs both, so it goes through a file - the same
    arrangement the inbox already uses in the other direction.
    """
    return os.path.join(sync_client.config_dir(), 'sync_snapshot.json')


# ---------------------------------------------------------------------------
# State: what this machine knows about its own position in the log.
# ---------------------------------------------------------------------------

_DEFAULT_STATE = {
    'base_seq': 0,        # the last sequence number applied to data.json
    'seeded': False,      # whether this machine has joined the log
    # Set while it is joining: how far the log has been fetched. None
    # otherwise. See _start_join().
    'join': None,
    # Objects two machines created at the same time, for which the other's
    # values were taken here, as long as this machine's are still queued. See
    # _created_by_another_first().
    'settled': [],
    # A document that is further on than anything fetched: {'at': its position,
    # 'head': how far the log had got when next asked}. See align_cursor().
    'ahead': None,
    # What joining replaced here, until the user has seen it: a list of
    # {'count': entries, 'copy': where data.json from before is}.
    'replaced': [],
    'last_ok': None,      # epoch seconds of the last successful cycle
    'last_error': None,   # the code from the last failure, or None
    'failures': 0,        # consecutive failures, for the backoff
    'next_attempt': 0,    # epoch seconds before which not to try again
    'server_head': 0,     # how far the log had got when last asked
    'account': None,      # whose log base_seq is measured against
    'server': None,       # and at which address
    # {data file: the position last written into it}. Two installations can
    # share this directory and keep a document each: base_seq moves on with
    # whichever applies something, and only this tells the other's document,
    # which is merely behind, from an older copy put in its place.
    'marks': {},
    # Whether this machine has joined by the rules of issue #720. Before them
    # it queued its whole document, old values and all - see _start_join().
    'joined': False,
    # Synchronisation was switched off since the last offer - as versions
    # before issue #657 noted it, for every installation on this machine at
    # once. Still read, no longer set: see _note_switch().
    'was_off': False,
    'snapshot_seq': 0,      # the point the server's snapshot covers, 0 for none
    'snapshot_staged': 0,   # a document waiting to be offered, by sequence number
    'snapshot_tried': 0,    # epoch seconds of the last offer, successful or not
    # The point in the log below which this account's work is still readable:
    # where it had got to when encryption was first switched on. None until
    # a cycle has been able to seal; 0 for an account that was encrypted
    # before it ever synchronised, which has no readable past to be rid of.
    'sealed_from': None,
    # How far a machine without encryption has looked through the server's
    # log and found nothing sealed, and whose log that was. See
    # _plain_so_far().
    'plain_to': None,
    # Which key the server's snapshot is sealed with, as the envelope named
    # it. None for a snapshot in plain text, and for no snapshot at all.
    # Only ever a hint - the identifier is not authenticated - so nothing is
    # refused on the strength of it; it decides when a fresh snapshot is
    # worth making, and a wrong answer costs one upload.
    'snapshot_key': None,
    # The highest counter applied from each device, {device: lc}. What makes a
    # replayed or reordered operation recognisable - see
    # _check_device_sequence() for what that does and does not cover.
    'device_lc': {},
    # The position in the log those counters were taken at. None when unknown,
    # after a version that did not note it.
    'device_lc_at': None,
    # The address the settings ask for, recorded by ensure_started. Kept here
    # rather than read from config.json because this half of the module never
    # opens that file - and because every process that runs a cycle has to
    # reach the same verdict, not just the one holding the configuration.
    'configured_url': None,
}


def read_state():
    """Returns the stored state, filled out with defaults."""
    state = dict(_DEFAULT_STATE)
    try:
        with open(state_path(), 'r', encoding='utf-8') as f:
            stored = json.load(f)
        if isinstance(stored, dict):
            state.update({k: v for k, v in stored.items() if k in _DEFAULT_STATE})
    except (OSError, ValueError):
        pass
    return state


def write_state(changes, required=False):
    """
    Merges changes into the stored state.

    Read-modify-write under a lock, because the worker and the drawing thread
    both update it and they change different fields: the worker owns the
    outcome of a cycle, the drawing thread owns how far the document has been
    brought. A blind overwrite would lose one or the other.

    :param changes: A dict, or a function that is given the stored state and
                    returns one - for a value that depends on the one stored.
    :param required: Raise instead of shrugging when the write fails. Most of
                     what is kept here is a convenience - when the last cycle
                     ran, what went wrong - and losing it costs nothing. The
                     cursor is not: consuming the fetched operations while
                     failing to record how far they reached would leave the
                     cursor behind what the document already holds, and the
                     same operations would be fetched and replayed over newer
                     work. The caller passes this so that failure aborts the
                     whole step and the operations stay where they are.
    """
    os.makedirs(sync_client.config_dir(), exist_ok=True)
    try:
        with locked(_state_lock_path()):
            state = read_state()
            state.update(changes(state) if callable(changes) else changes)
            tmp = state_path() + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(state, f, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, state_path())
            return state
    except (OSError, LockTimeout):
        if required:
            raise
        # State is a convenience, not the truth. The queue and the log are
        # the truth, and both survive this going wrong.
        return read_state()


# ---------------------------------------------------------------------------
# The switch: which installation had synchronisation on, and which had it off.
#
# Everything else in this directory belongs to the machine, but the switch
# does not. It is in config.json, and every installation has its own: a second
# checkout, a test run, an older copy kept beside the new one. The interface
# of each comes through ensure_started() on every redraw, and all of them find
# the same directory here. So what is remembered about the switch is
# remembered per installation (issue #657).
# ---------------------------------------------------------------------------

def _installation():
    """
    What tells this installation from the others: the folder its config.json
    is read from, which every entry point takes from the working directory.
    Moved to another folder, it counts as one not seen before.
    """
    return os.path.normcase(os.path.realpath(os.curdir))


def _read_switches():
    """
    Returns {installation: whether it was on when last seen}, or None when
    the file is there and makes no sense.

    :raises OSError: if the file is there and cannot be read just now. Not
                     the same as nothing being on record: taken for that, one
                     failed read would lose a gap, and the write after it
                     what is known of every other installation.
    """
    try:
        with open(switches_path(), 'r', encoding='utf-8') as f:
            stored = json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError:
        return None
    if (not isinstance(stored, dict)
            or not all(isinstance(on, bool) for on in stored.values())):
        return None
    return stored


def _write_switches(switches):
    tmp = switches_path() + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(switches, f, indent=2)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, switches_path())


def _note_switch(on):
    """
    Remembers how this installation's switch stands, and has the machine join
    again when it has gone from off to on.

    While the feature is off nothing is queued - that is what off means - so
    the changes made in between exist nowhere but this machine. Switching it
    back on has to make the machine compare itself with the server again, or
    those changes are silently absent from the other one for ever.

    Only this installation's own switch counts. This used to be one mark in
    the state file, set by any interface drawn with synchronisation off:
    opening a second checkout was enough to make the installation that does
    synchronise offer everything it had, thousands of operations that every
    other machine then had to replay (issue #657).

    Kept on disk, because off and on can be on either side of a restart. In a
    file of its own rather than in the state file, because an older version
    drops every key it does not know from that one whenever it writes it.

    An older version also still sets the old mark. An installation seen here
    before knows how its own switch stood, so the mark is somebody else's and
    is ignored. One not seen before may have set it itself, before it was
    updated, and offers. So does one that finds the record damaged: once too
    often is a nuisance, not at all is a loss nobody notices.

    Never raises. What could not be written is tried again on the next redraw.
    """
    try:
        here = _installation()
        if (_read_switches() or {}).get(here) is on:
            return                                # the ordinary redraw
        with locked(_switches_lock_path()):
            switches = _read_switches()
            damaged = switches is None
            switches = switches or {}
            before = switches.get(here)
            if before is on:
                return
            state = read_state()
            offer = on and (before is False or damaged or bool(state['was_off']))
            if offer:
                # First, so that a machine switched off between the two
                # writes offers once too often rather than not at all.
                write_state({'was_off': False, 'seeded': False}, required=True)
            switches[here] = on
            try:
                _write_switches(switches)
            except OSError:
                if offer:
                    # Taken back. Otherwise the switch would go on looking
                    # as if it had just been turned, and the whole document
                    # would be offered on every redraw.
                    write_state({'was_off': state['was_off'],
                                 'seeded': state['seeded']})
                raise
        sync_log.log('switched', on=on, offer=offer)
    except (OSError, LockTimeout):
        pass


def _was_switched_on():
    """Whether this installation's switch was on when last seen."""
    try:
        return (_read_switches() or {}).get(_installation()) is True
    except OSError:
        return False


def failure_on_record():
    """
    The failure the last cycle recorded and how many there have been in a
    row: (code, count), or (None, 0). Never raises.

    What the interface's notice that synchronisation is paused is drawn
    from, and so what its automatic refresh compares (issue #643). Not the
    whole state: every cycle writes that, a quiet one included, and the
    interface asks for a cycle on every change of view - a redraw for each
    would be one more full run after every click, with nothing new to show.
    """
    state = read_state()
    try:
        failures = int(state.get('failures') or 0)
    except (TypeError, ValueError):
        failures = 0
    return state.get('last_error'), failures


# ---------------------------------------------------------------------------
# The inbox: fetched operations waiting to be applied to the document.
#
# The worker appends to it and the drawing thread consumes it, so both ends
# go through the same lock. Reading and then removing what was read has to be
# one indivisible step: a record the worker adds in between would be deleted
# without ever being applied, while the cursor moved past it. Nothing would
# report that, and the two machines would simply stop agreeing.
# ---------------------------------------------------------------------------

def _inbox_lock_path():
    return os.path.join(sync_client.config_dir(), 'sync_inbox.lock')


def _read_inbox_unlocked():
    out = []
    try:
        # Each line decoded by itself: one that a full disk or a crash cut
        # off half way through a character is skipped like any other line
        # that cannot be read, rather than ending the read with an error
        # that every tick of the automatic refresh would show (issue #643).
        with open(inbox_path(), 'rb') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line.decode('utf-8'))
                except ValueError:
                    continue
                if isinstance(record, dict) and 'ops' in record:
                    out.append(record)
    except OSError:
        return []
    return out


def read_inbox():
    """Returns the pending records, oldest first. Never raises."""
    return _read_inbox_unlocked()


def inbox_waiting():
    """
    Whether there is anything for apply_pending() to apply. Never raises.

    For the interface's automatic refresh, which asks every five seconds
    whether a full redraw has anything to do (issue #643). Waiting, not new
    since the last look: a redraw that could not save what it applied leaves
    the inbox as it was, and the next tick has to try again. And what
    apply_pending() would find, not merely a file that is not empty - a line
    that cannot be read is skipped there, and would otherwise ask for a
    redraw every five seconds for ever.

    While this machine is joining, what has been fetched so far is of no use
    until the last of it is there.
    """
    join = read_state().get('join')
    if join:
        return _join_is_ready(join)
    return any(not record.get('join') for record in _read_inbox_unlocked())


def _append_inbox(record):
    os.makedirs(sync_client.config_dir(), exist_ok=True)
    with locked(_inbox_lock_path()):
        # On a line of its own even after one that was cut off half way, by a
        # full disk or a crash: added to it, this record could not be read
        # either.
        with open(inbox_path(), 'ab+') as f:
            torn = False
            if f.seek(0, os.SEEK_END):
                f.seek(-1, os.SEEK_END)
                torn = f.read(1) != b'\n'
            f.write((('\n' if torn else '') + json.dumps(record, ensure_ascii=False)
                     + '\n').encode('utf-8'))
        try:
            os.chmod(inbox_path(), 0o600)
        except OSError:
            pass


def clear_inbox():
    """Discards everything waiting. Used when a machine is re-seeded."""
    with locked(_inbox_lock_path()):
        _remove_inbox()


def _remove_inbox():
    try:
        os.remove(inbox_path())
    except OSError:
        pass


@contextlib.contextmanager
def taken_inbox():
    """
    Hands over the pending records and removes exactly those.

    The lock is held for the whole block, so a record the worker files while
    the document is being brought up to date survives to the next round
    rather than being swept away with the ones that were applied. The body is
    local work only - never a network call - so the wait is imperceptible.

    If the body raises, nothing is removed and the records are applied again
    next time. Applying twice is harmless; losing them is not.
    """
    with locked(_inbox_lock_path()):
        records = _read_inbox_unlocked()
        yield records
        if not records:
            return
        remaining = _read_inbox_unlocked()[len(records):]
        if remaining:
            tmp = inbox_path() + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                for record in remaining:
                    f.write(json.dumps(record, ensure_ascii=False) + '\n')
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, inbox_path())
        else:
            _remove_inbox()


# ---------------------------------------------------------------------------
# The slow half: one network cycle.
# ---------------------------------------------------------------------------

def run_cycle(outbox=None):
    """
    Sends what is queued, fetches what is not, and files it for applying.

    Deliberately never touches data.json. Everything it learns goes into the
    inbox; the drawing thread puts it into the document.

    :return: A dict with 'ok', and on failure an 'error' code.
    """
    outbox = outbox or Outbox()

    with contextlib.ExitStack() as held:
        # The cycle lock on its own (issue #654). Every other lock the cycle
        # takes - the inbox, the queue, the state - raises the same
        # LockTimeout, and caught all together they were all reported as
        # another process syncing: applying a large re-offer holds the inbox
        # for seconds, and the cycle that ran into it stopped half way under
        # a log line that said something else had happened.
        try:
            held.enter_context(locked(_cycle_lock_path(), timeout=0.1))
        except LockTimeout:
            # Another process is mid-cycle. Its work is our work.
            sync_log.log('cycle.skipped', why='another process is syncing')
            return {'ok': True, 'skipped': 'busy'}
        except OSError as exc:
            sync_log.log('cycle.local_io', detail=type(exc).__name__)
            return {'ok': False, 'error': 'local_io', 'detail': str(exc)}

        try:
            return _run_cycle_locked(outbox)
        except LockTimeout as exc:
            # One of the locks inside, held by this machine's own work -
            # usually the inbox, while the interface applies what arrived.
            # Nothing is lost by stopping here: what was not filed is
            # fetched again, what was not acknowledged is sent again. Not a
            # failure either - no backoff, nothing shown - only a cycle to
            # repeat, which the worker does after LOCAL_BUSY_RETRY_SECONDS.
            lock = os.path.basename(getattr(exc, 'path', None) or '') or '?'
            sync_log.log('cycle.lock_timeout', lock=lock)
            return {'ok': False, 'error': 'local_busy', 'lock': lock}
        except OSError as exc:
            sync_log.log('cycle.local_io', detail=type(exc).__name__)
            return {'ok': False, 'error': 'local_io', 'detail': str(exc)}


def _since(state):
    """
    Where to ask from.

    Not simply the applied position: operations already fetched but not yet
    applied are sitting in the inbox, and asking for them again would fetch
    the same batch every cycle until the interface next redraws.
    """
    highest = int(state.get('base_seq', 0))
    for record in read_inbox():
        highest = max(highest, int(record.get('base_seq', 0)))
    return highest


# A stop on the catch-up loop. Only reachable if the server keeps reporting
# more than it sends; without it a bad answer would spin here for ever.
MAX_PAGES_PER_CYCLE = 40


def _current_account():
    creds = sync_client.load_credentials() or {}
    return creds.get('username')


def _log_is_not_the_one_we_know(state, head):
    """
    Whether the cursor still refers to the log the server is answering from.

    Two ways it stops doing so, and both are quiet:

    The log is shorter than the position we hold. A log only grows, so a head
    below our cursor means this is a different log - the account was
    re-created, the store was wiped, or the server was rebuilt. Left alone,
    every cycle asks for operations after a point the log will never reach,
    the server rightly answers with nothing, and the machine reports success
    for ever while sending and receiving nothing at all.

    The credential belongs to somebody else. Signing in to a second account
    leaves a cursor measured against the first one's log. This machine then
    joins the second account like any other: it fetches everything that
    account holds, and offers it everything it does not know (_start_join()).
    That is right for an account that was deleted and re-created. For somebody
    else's it puts two people's data together, without asking. End-to-end
    encryption only delays it: the key belongs to the first account, so the
    cycle stops with e2ee_stale, but the app answers that by asking for the
    passphrase again, and takes any unless the account already holds sealed
    data. One installation is one account's.

    Both are rare, and both are indistinguishable from working correctly from
    the outside, which is exactly why they are worth detecting rather than
    leaving to be noticed months later.
    """
    return head < int(state.get('base_seq', 0)) or _signed_in_to_another(state)


def _signed_in_to_another(state):
    """
    Whether the account signed in to is not the one the cursor belongs to: a
    different name, or the same name at a different address.
    """
    server, account = _signed_in_as()
    if not account or state.get('account') is None:
        return False
    if account != state['account']:
        return True
    known = state.get('server')
    return bool(known and server) and not sync_client.same_server(known, server)


def _nothing_to_do(state, since, outbox, looked_as=None):
    """
    The cheap poll, for a cycle with nothing of its own to send.

    Nearly every cycle is this one: two or three machines belonging to one
    person, waking every few minutes, almost always with nothing queued and
    nothing new to collect. Asking `?a=head` first is what the server has
    always expected of a client - it says so in the comment above its own
    head case - and what makes the difference is not the bytes. `?a=head`
    reads one small file. `?a=push` takes the log's exclusive lock and runs
    its reconciliation pass before it discovers the batch is empty, and when
    another machine holds that lock it does not wait, it answers 'busy' -
    which arrives here as a failure and a backoff measured in minutes, for a
    cycle that had nothing to do in the first place.

    NOTHING THE PUSH REPLY CARRIES CAN MATTER HERE
    ----------------------------------------------
    Only in the case this returns an outcome for, where the log has not
    moved. 'assigned' and 'dups' are built from the operations sent, and none
    were. 'ops' and 'more' come from reading the log above `since`, which
    yields nothing when `since` is already the head. And 'needs_snapshot'
    cannot be set for a caller at head: the server takes a snapshot only from
    a machine claiming a cursor equal to head, so the point one covers is
    never above it.

    The poll costs one extra request on the cycles where the log HAS moved.
    That is the trade, and it is the right way round - those are the rare
    ones, and the ones where something is happening anyway.

    :return: The outcome of the cycle when it is over - whether that is
             nothing to do, or a poll that failed - or None to carry on with
             the full exchange.
    """
    polled = sync_client.head()
    if not polled.get('ok'):
        # Exactly what a failed push does, and for the same reasons: the
        # codes are the same ones, and a cycle that could not ask is a cycle
        # that failed.
        sync_log.log('poll.failed', error=polled.get('error') or 'unreachable')
        return _record_failure(polled.get('error') or 'unreachable')

    head = int(polled.get('head', 0))
    if head != since or _log_is_not_the_one_we_know(state, head):
        # Either there is something to collect, or the cursor no longer
        # refers to the log being answered from. The second is why the guard
        # is asked here as well as in the push path: only half of it could
        # fire - a head equal to `since` cannot be below base_seq - but the
        # other half, a credential that now belongs to a different account,
        # can, and skipping past it would leave this machine reporting
        # success for ever while exchanging nothing.
        sync_log.log('poll', head=head, since=since)
        return None

    write_state({
        'last_ok': int(time.time()),
        'last_error': None,
        'failures': 0,
        'next_attempt': 0,
        'server_head': head,
        'account': _current_account(),
        'server': _signed_in_as()[0],
        'ahead': state.get('ahead') and dict(state['ahead'], head=head),
    })
    # Still offered. A document the drawing thread staged is only ever sent
    # by a cycle that reached head, and a machine with nothing to do is
    # precisely a machine that is at head - so leaving this out would mean a
    # quiet installation never published a snapshot at all.
    refused = _offer_staged_snapshot(head, outbox, looked_as)
    if refused:
        return refused
    sync_log.log('cycle.idle', head=head)
    return {'ok': True, 'sent': 0, 'received': 0, 'more': False}


def _reread_settings():
    """
    What config.json says now, or None when it cannot be read.

    Every entry point keeps its config.json in the working directory. The
    worker of an MCP, REST or SOAP server that nobody has called since does
    not know that encryption was switched on in the interface.
    """
    try:
        with open('config.json', 'r', encoding='utf-8') as f:
            config = json.load(f)
        return config if isinstance(config, dict) else None
    except (OSError, ValueError):
        return None


def _never_encrypted_here():
    """
    Whether encryption is off and the settings do not say it was ever on.

    An account that was never encrypted looks like that, and so does an
    encrypted one whose config.json was not copied here (issue #717). A
    machine that switched encryption off on purpose still has the salt.
    """
    return (sync_secret.status(_config_seen)[0] == sync_secret.OFF
            and not sync_secret.is_set_up(_config_seen))


def _signed_in_as():
    """Server and user name, or (None, None). Signing in elsewhere changes it."""
    creds = sync_client.load_credentials() or {}
    return creds.get('base_url'), creds.get('username')


def _plain_so_far(state, who):
    """
    How far this machine has looked and found nothing sealed.

    A mark of its own rather than the cursor, which proves less than it seems
    to: a version from before encryption moved it past sealed work without a
    word, a sealed snapshot can stand exactly at it, and after signing in
    elsewhere it belongs to another log. So the mark names its server and
    account, and counts for nothing anywhere else.

    :param who: Whose log is asked about, from _signed_in_as().
    :return: (position in the log, position of the snapshot looked at)
    """
    mark = state.get('plain_to')
    if (isinstance(mark, dict)
            and (mark.get('base_url'), mark.get('username')) == who):
        return int(mark.get('log') or 0), int(mark.get('snapshot') or 0)
    return 0, 0


def _plain_mark(who, log, snapshot):
    return {'base_url': who[0], 'username': who[1],
            'log': log, 'snapshot': snapshot}


# What _look_for_sealed() answers when it ran out of pages before the end.
_NOT_THROUGH = 'not_through'


def _look_for_sealed(pages=None, passes_over=None):
    """
    Whether the server holds anything sealed, in its log or as its snapshot.

    Goes on from where the last look ended, so ordinarily this is one small
    request. Files nothing and does not move the cursor: what it fetches is
    fetched again by the cycle that applies it, which matters once, when a
    machine joins. How far it got is kept even when it fails half way, or a
    long log would never be looked through over a bad connection.

    :param pages: Stop after so many. None to go to the end.
    :param passes_over: Asked about each sealed thing found, with its position;
                        true to go on behind it. None stops at the first.
    :return: None when there is nothing, 'e2ee_sealed_but_off' when there is,
             _NOT_THROUGH, or the code of the failure that kept it from
             finding out. Not knowing is not an all-clear: nothing may be
             sent on anything but None.
    """
    who = _signed_in_as()
    began = plain = at, seen = _plain_so_far(read_state(), who)
    started_over = passed_over = False

    def stops_at(sealed, position):
        nonlocal passed_over
        if passes_over is None or not passes_over(sealed, position):
            return True
        passed_over = True
        return False

    def look():
        nonlocal at, seen, started_over, plain
        fetched = 0
        while pages is None or fetched < pages:
            if not passed_over:
                plain = at, seen
            page = sync_client.pull(at)
            fetched += 1
            if not page.get('ok'):
                return page.get('error') or 'unreachable'

            head = int(page.get('head', 0))
            if head < at:
                # A log only grows, so this is another one.
                if started_over:
                    return 'bad_response'
                at, seen, started_over = 0, 0, True
                continue

            covers = int(page.get('snapshot_seq') or 0)
            if covers and covers != seen:
                # Also when it lies below: an account that has just been
                # encrypted gets a sealed snapshot at the very point every
                # machine has already read up to.
                snapshot = sync_client.get_snapshot()
                if not snapshot.get('ok'):
                    return 'snapshot_unavailable'
                if (sync_crypto.is_sealed_document(snapshot.get('document'))
                        and stops_at(snapshot['document'], int(snapshot.get('seq') or 0))):
                    return 'e2ee_sealed_but_off'
                if int(snapshot.get('seq') or 0) < covers:
                    return 'bad_response'
                seen = int(snapshot['seq'])
                at = max(at, seen)
                continue

            ops = page.get('ops') or []
            if any(sync_crypto.is_sealed(op) and stops_at(op, int(op.get('s', 0)))
                   for op in ops):
                return 'e2ee_sealed_but_off'
            if not page.get('more') and not page.get('needs_snapshot'):
                at = head
                if not passed_over:
                    plain = at, seen
                return None
            reached = max([int(op.get('s', 0)) for op in ops] or [at])
            if reached <= at:
                return 'bad_response'       # an answer that leads nowhere
            at = reached
            if not passed_over:
                plain = at, seen
        return _NOT_THROUGH

    found = look()
    if _signed_in_as() != who:
        # Somebody signed in elsewhere meanwhile. The answers may come from
        # two logs, so they say nothing about either.
        return _look_for_sealed(pages, passes_over)
    if plain != began:
        write_state({'plain_to': _plain_mark(who, *plain)})
    return found


def _look_before_sending(queued):
    """
    Makes sure nothing on the server is sealed before anything readable goes
    there, because it cannot be taken back (issue #717).

    What another machine seals between this look and the push that follows is
    not seen. The next look finds it, and nothing goes out after.

    :return: The outcome to end the cycle with, or None to go on.
    """
    found = _look_for_sealed(MAX_PAGES_PER_CYCLE)
    if found is None:
        return None
    sync_log.log('e2ee.not_sent', why=found, queued=queued)
    if found == _NOT_THROUGH:
        return {'ok': True, 'sent': 0, 'received': 0, 'progressed': True, 'more': True}
    return _record_failure(found)


def set_up_encryption(config, passphrase):
    """
    Switches encryption on for the first time, if this account has none yet.

    The settings screen comes here rather than to sync_secret.enable(), which
    makes a new salt whenever the settings carry none. For an account that is
    already encrypted that is a second salt: a different key even for the
    same passphrase, and every other machine stops at the first thing sealed
    with it (issue #717). So the server is asked first - and when it cannot
    be asked, nothing is set up.

    :return: (config, state) as enable() returns them, with the code of the
             failure in place of the state when nothing was set up.
    :rtype: tuple
    """
    if not sync_secret.is_set_up(config) and sync_client.load_credentials():
        blocked = _look_for_sealed()
        if blocked is not None:
            sync_log.log('e2ee.not_set_up', error=blocked)
            if blocked == 'e2ee_sealed_but_off':
                # On record, so that the screen drawn next explains it
                # instead of offering the same form again.
                _record_failure(blocked)
            return config, blocked
    return sync_secret.enable(config, passphrase)


def _opens(sealed, position, key, account):
    """
    Whether a key opens a sealed operation or document.

    Also when the envelope names the key and it does not: then what is there
    is damaged, or of a later version, and the passphrase is not to blame.
    """
    if sync_crypto.is_sealed(sealed):
        named = sync_crypto.sealed_key_id(sealed)
    else:
        named = sync_crypto.sealed_document_key_id(sealed)
    if named == sync_crypto.key_id(key):
        return True
    try:
        if sync_crypto.is_sealed(sealed):
            sync_crypto.open_sealed(sealed, key, account)
        else:
            sync_crypto.open_document(sealed, key, account, position)
    except sync_crypto.OpenError:
        return False
    return True


def _try_waiting_key(config):
    """
    Tries the key that was typed on what the server holds, and puts it into
    use or drops it (issue #721).

    What decides is the snapshot, or without a sealed one the oldest sealed
    operation: whoever joins has to be able to read that. Not the newest,
    which may come from a device with a mistyped or an outdated key.

    Two things only a machine that already holds keys can tell. What one from
    an earlier salt opens was sealed before encryption was set up anew, and
    says nothing about the passphrase in force now. And a key that does not
    open what decides, but something later that nothing here opens, is the one
    another device mistyped: worth having to read that, never to seal with.

    With nothing sealed on the server there is nothing to try it on, and it
    is accepted.

    :return: {'ok': True, 'compared': whether there was anything to try it on,
             'seals': False when it was only kept for reading} or
             {'ok': False, 'error': code}. After 'e2ee_wrong_passphrase' the
             key is gone, and 'settled' is False when it was before: another
             was typed meanwhile, or tried by somebody else. 'known' is True
             when it is one this device seals or has sealed with, so that what
             it does not open is another device's doing. With any other code
             it is still waiting. None when somebody signed in elsewhere
             meanwhile, or the key is not to be found any more.
    :rtype: dict
    """
    who, account = _signed_in_as(), sync_secret.account_context()
    key = sync_secret.waiting(config)
    if key is None:
        return {'ok': False, 'error': None}
    in_use = sync_secret.held(config)
    # Those from this salt only count while the one in use is among them.
    # Otherwise there is none to go on sealing with.
    ours = [k for k, from_this_salt in in_use if from_this_salt and in_use[0][1]]
    earlier = [k for k, from_this_salt in in_use if from_this_salt is False]
    # From before issue #721, so the file does not say which salt.
    unsure = [k for k, from_this_salt in in_use if from_this_salt is None]
    # Whether what decides has been met, and what the key is good for so far.
    decided, opens, seals = False, True, True
    in_doubt = False

    def passes_over(sealed, position):
        nonlocal decided, opens, seals, in_doubt
        if _opens(sealed, position, key, account):
            opens, seals = True, not decided
            return False
        if any(_opens(sealed, position, k, account) for k in earlier):
            return True
        if any(_opens(sealed, position, k, account) for k in ours):
            decided, opens = True, False
            return True
        if any(_opens(sealed, position, k, account) for k in unsure):
            in_doubt = True
            return True
        opens = False
        return False

    found = _look_for_sealed(passes_over=passes_over)
    if _signed_in_as() != who:
        return {'ok': False, 'error': None}
    if found not in (None, 'e2ee_sealed_but_off'):
        sync_log.log('e2ee.not_compared', error=found)
        return {'ok': False, 'error': found}
    if in_doubt and found is None:
        # It opened nothing, and what those keys opened may well be what
        # should have decided.
        opens = False
    settled = sync_secret.settle(key, opens, seals)
    sync_log.log('e2ee.compared', opens=opens, seals=seals,
                 nothing_sealed=not (found or decided or in_doubt))
    if not opens:
        return {'ok': False, 'error': 'e2ee_wrong_passphrase', 'settled': settled,
                'known': key in sync_secret.keyring(config)}
    if not settled and key not in [k for k, _ours in sync_secret.held(config)]:
        return {'ok': False, 'error': None}
    return {'ok': True, 'compared': bool(found or decided), 'seals': seals}


def enter_passphrase(config, passphrase):
    """
    Takes a passphrase somebody typed on a device of an encrypted account.

    The settings screen comes here rather than to sync_secret.unlock(), which
    cannot ask the server. A passphrase that does not fit is not kept. When
    the server cannot be asked it is, but nothing is sent until a cycle has
    tried it.

    :return: What _try_waiting_key() says, with 'waiting' for a passphrase
             that is kept and has not been tried yet, and 'known' for one this
             device had already while the server holds something it cannot
             read with any of them.
    :rtype: dict
    """
    before = sync_secret.keyring(config)
    try:
        state = sync_secret.unlock(config, passphrase)
        if state != sync_secret.UNCHECKED:
            return {'ok': False, 'error': _E2EE_NOT_READY[state]}
        outcome = _try_waiting_key(config)
    except sync_crypto.SealError:
        return {'ok': False, 'error': 'no_passphrase'}
    except LockTimeout:
        outcome = {'ok': False, 'error': 'local_busy'}
    except OSError as exc:
        sync_log.log('e2ee.local_io', detail=type(exc).__name__)
        outcome = {'ok': False, 'error': 'local_io'}
    state = sync_secret.status(config)[0]
    if not outcome['ok'] and outcome['error'] is None:
        outcome['error'] = _E2EE_NOT_READY.get(state, 'local_busy')
    outcome['waiting'] = state == sync_secret.UNCHECKED
    after = sync_secret.keyring(config)
    known = outcome.get('known') or (outcome['ok'] and before and before[0] == after[0]
                                     and set(before) == set(after))
    if known:
        # Then only what has become of the server's data since can have helped.
        account = sync_secret.account_context()
        known = _look_for_sealed(passes_over=lambda sealed, position: any(
            _opens(sealed, position, key, account) for key in after)) == 'e2ee_sealed_but_off'
    outcome['known'] = bool(known)
    if known:
        cured = failure_on_record()[0] != 'e2ee_unknown_key'
    else:
        cured = outcome['ok'] or outcome['waiting']
    if cured:
        # Here and not in the screen: a click while the server is being asked
        # ends the run of the script, and the worker would go on waiting out
        # the failure this has just cured.
        nudge(force=True)
    return outcome


def _run_cycle_locked(outbox):
    global _config_seen
    state = read_state()

    # Before anything is sent. The token belongs to the server that issued it,
    # and the setting can have been pointed somewhere else since - at a
    # different machine, or at a typo. Carrying on would keep synchronising
    # with the old address while the settings screen showed the new one, and
    # nothing would say so; following the setting instead would send a bearer
    # credential to whatever host it now names. Neither is acceptable, so this
    # stops and says why. See sync_client.address_changed().
    configured = state.get('configured_url')
    if configured and sync_client.address_changed(configured):
        sync_log.log('address.changed')
        return _record_failure('address_changed')

    # Before anything is sent or asked for. An account that is meant to be
    # encrypted and a machine that cannot take part must not talk to the
    # server at all: pushing would put readable operations into a log the
    # other machines expect to be sealed, and pulling would fetch sealed ones
    # this machine could only throw away. Each of these waits on a person, so
    # each is terminal and the interface says which. The one exception is a
    # passphrase that has not been tried yet: that is tried on what the server
    # holds, and nothing is sent before it was (issue #721).
    if _never_encrypted_here():
        current = _reread_settings()
        if sync_secret.is_set_up(current):
            _config_seen = current
    sealing, key, account = _sealing()
    if sealing == sync_secret.UNCHECKED:
        tried = _try_waiting_key(_config_seen)
        if tried['ok'] or tried.get('settled') is False or tried.get('known'):
            # In the second case the verdict is on one that has been replaced
            # meanwhile, and says nothing about the one in use now. In the
            # third it is the one in use, or was: what this device cannot read
            # comes up below.
            sealing, key, account = _sealing()
        elif tried['error']:
            return _record_failure(tried['error'])
        if sealing == sync_secret.UNCHECKED:
            # Another one was typed meanwhile, or somebody signed in elsewhere.
            return {'ok': True, 'sent': 0, 'received': 0,
                    'progressed': True, 'more': True}
        state = read_state()
    if sealing == sync_secret.LOCKED:
        if state.get('last_error') == 'e2ee_wrong_passphrase':
            # Still the reason there is no key, and the more useful one to read.
            return _record_failure('e2ee_wrong_passphrase')
        return _record_failure('e2ee_locked')
    if sealing == sync_secret.STALE:
        return _record_failure('e2ee_stale')
    if sealing == sync_secret.NO_SALT:
        return _record_failure('e2ee_no_salt')
    if sealing == sync_secret.NOT_SIGNED_IN:
        return _record_failure('not_signed_in')
    if key is not None:
        _note_where_sealing_began(state)

    # Nothing is sent by a machine that has not read what the server holds:
    # it could not tell which of its values are newer and which are only old.
    if not state.get('join'):
        if not state.get('seeded'):
            state = _start_join('first')
        elif _signed_in_to_another(state):
            state = _start_join('another_log')
        elif not state.get('joined') and outbox.offered_lcs():
            # A version before issue #720 queued the whole document and did
            # not get round to sending it.
            state = _start_join('older_offer')
    if state.get('join'):
        return _fetch_for_join(state, key, account)

    since = _since(state)

    # Only the front of the queue: no exchange carries more than this, and a
    # queue of hundreds of thousands - a whole document offered to an empty
    # server - would otherwise be read, parsed and sealed in full on every
    # cycle only to send the first few hundred (issue #647).
    sending = outbox.head(sync_client.MAX_OPS_PER_CALL)

    # Before anything leaves, operations here or a staged document at the end
    # of the cycle.
    who = _signed_in_as()
    never_encrypted = _never_encrypted_here()
    looked_as = None        # whose log was looked through in this cycle
    if never_encrypted and (sending or state.get('snapshot_staged')):
        stopped = _look_before_sending(len(sending))
        if stopped is not None:
            return stopped
        if _signed_in_as() != who:
            # Signed in elsewhere meanwhile. From the start, for that account.
            return {'ok': True, 'sent': 0, 'received': 0,
                    'progressed': True, 'more': True}
        looked_as = who
        state = read_state()

    if not sending:
        # Nothing that can be sent - but perhaps a line that never can, the
        # end of a write cut short, which would otherwise be counted as
        # waiting for ever. See Outbox.drop_damaged().
        try:
            if outbox.count():
                outbox.drop_damaged()
        except (OSError, LockTimeout):
            pass
        quiet = _nothing_to_do(state, since, outbox, looked_as)
        if quiet is not None:
            return quiet

    # By size, not just by count. The server reads a bounded amount of request
    # body and silently treats anything longer as an empty request - accepted,
    # acknowledged, and carrying nothing - so a batch that is too large does
    # not fail, it disappears.
    wire = [_wire(op) for op in sending]
    if key is not None:
        wire = _seal_batch(wire, key, account)
    fitted = sync_client.fit_batch(wire)
    batch = sending[:len(fitted)]
    queued = max(outbox.count(), len(sending))

    sync_log.log('push', since=since, sending=len(batch),
                 queued=queued,
                 bytes=sum(len(json.dumps(o, ensure_ascii=False)) for o in fitted))
    result = sync_client.push(since, fitted)
    if not result.get('ok'):
        sync_log.log('push.failed', error=result.get('error') or 'unreachable')
        return _record_failure(result.get('error') or 'unreachable')

    if _log_is_not_the_one_we_know(state, int(result.get('head', 0))):
        # Start again from zero against this log. Everything below depends on
        # `since` pointing into the same log the server is answering from, and
        # it no longer does. This push's reply was asked for from there as
        # well, so it is not filed: the log is read from its beginning, as by
        # a machine that has never seen it. What was sent just now is in it
        # and comes back that way; until then it stays queued.
        sync_log.log('reset', was=int(state.get('base_seq', 0)),
                     head=int(result.get('head', 0)),
                     why='head_behind_cursor' if int(result.get('head', 0)) <
                         int(state.get('base_seq', 0)) else 'different_account')
        # What is known of the old log goes with it - see _start_join().
        _start_join('another_log')
        return {'ok': True, 'sent': len(batch), 'received': 0,
                'progressed': True, 'more': True}

    dups = [int(x) for x in (result.get('dups') or [])]
    seq_of = {int(lc): int(seq) for lc, seq in (result.get('assigned') or [])}
    head = int(result.get('head', 0))
    truncated = bool(result.get('more'))
    failure = None

    # The log no longer reaches back as far as this machine has got: what is
    # missing has been folded into a snapshot and the early segments retired.
    # The server sends no operations at all in that case rather than the part
    # that survives, because that part begins in the middle - so taking the
    # snapshot is the only way anything after it makes sense.
    if result.get('needs_snapshot') or int(result.get('snapshot_seq') or 0) > since:
        try:
            taken = _take_server_snapshot(since)
        except _SealedButUnreadable as blocked:
            # Same rule as for operations: stop where we are rather than carry
            # on past something this machine cannot read. Nothing has been
            # filed and the cursor has not moved.
            sync_log.log('e2ee.blocked', error=blocked.code, where='snapshot')
            return _record_failure(blocked.code)
        if taken is None:
            return _record_failure('snapshot_unavailable')
        if taken:
            since = taken
            # Everything this machine needs now sits above the snapshot, and
            # the push reply was written before we had it. Draining below
            # fetches the tail, and unlike push it includes our own work.
            truncated = True

    if dups or truncated:
        # Two situations, one answer.
        #
        # Duplicates mean an earlier push landed but its answer never
        # arrived, so those operations are in the log at positions we were
        # never told. Truncation means the reply left some out, and this
        # machine's own operations sit above the cut - filing them now would
        # move the cursor past everything in the gap, and the log is only
        # ever read forwards, so that gap would never be offered again.
        #
        # In both cases the push reply is not a usable picture of the order,
        # and pull is: unlike push it includes this machine's own work, so
        # what comes back is the whole sequence, as the server has it.
        incoming = []
        cursor = since
        for _page in range(MAX_PAGES_PER_CYCLE):
            fetched = sync_client.pull(cursor)
            sync_log.log('pull', since=cursor,
                         got=len(fetched.get('ops') or []),
                         more=bool(fetched.get('more')),
                         error=fetched.get('error') or '-')
            if not fetched.get('ok'):
                # Keep the contiguous run we did get; the rest comes next
                # time. The cursor below advances only over what is in hand.
                failure = fetched.get('error') or 'unreachable'
                break
            if fetched.get('needs_snapshot'):
                # One went up since the push was answered. No operations come
                # with this, and it says nothing about being at the end: taken
                # for that, the cursor would pass what the snapshot stands
                # for. Left as unfinished, the next cycle fetches it.
                truncated = True
                break
            page = fetched.get('ops') or []
            incoming.extend(page)
            head = max(head, int(fetched.get('head', 0)))
            cursor = max([int(op.get('s', 0)) for op in page] or [cursor])
            if not fetched.get('more'):
                truncated = False
                break
        else:
            truncated = True
    else:
        incoming = list(result.get('ops') or [])
        # Our own operations are not echoed back, but we now know where they
        # went - and they belong in the same ordered stream, above everything
        # that was already there.
        for op in batch:
            seq = seq_of.get(int(op.get('lc', 0)))
            if seq:
                incoming.append(dict(_wire(op), s=seq))

    # Opened here, before anything is filed, so that the inbox on disk holds
    # operations in the same plain form it always has - and so that a batch
    # this machine cannot read stops the cycle without having moved the
    # cursor over it.
    try:
        incoming = _open_incoming(incoming, key, account)
        # Only for a sealed account. Without encryption the device stamp is
        # the server's unsupported word, and holding anything to it would be
        # holding it to a claim nobody made.
        counters = (_check_device_sequence(incoming, state.get('device_lc') or {})
                    if key is not None else None)
    except _SealedButUnreadable as blocked:
        sync_log.log('e2ee.blocked', error=blocked.code, ops=len(incoming))
        return _record_failure(blocked.code)

    # The cursor may only advance as far as we were actually given.
    highest_seen = max([int(op.get('s', 0)) for op in incoming] or [0])
    complete = not truncated and failure is None
    reached = max(head, highest_seen, since) if complete else max(highest_seen, since)

    if incoming or reached > since:
        _append_inbox({'base_seq': reached, 'ops': incoming})
        # Recorded only once what they describe is safely on disk. Raised
        # before that, a failure to file would leave the counters believing
        # they had seen operations that are about to arrive again - and the
        # next cycle would report its own retry as a replay.
        if counters is not None:
            write_state({'device_lc': counters, 'device_lc_at': reached})
        sync_log.log('filed', reached=reached, ops=len(incoming),
                     complete=complete)

    # Only now, once what came back is safely on disk - and only for what is
    # covered by it. An operation dropped from the queue before its place in
    # the order is recorded would be gone from both: the queue no longer has
    # it to replay, and the reply that carried it was never filed.
    acknowledged = [lc for lc, seq in seq_of.items() if seq <= reached]
    if complete:
        acknowledged.extend(dups)
    dropped = 0
    if acknowledged:
        dropped = outbox.drop(acknowledged)
        sync_log.log('acknowledged', lcs=len(acknowledged),
                     dups=len(dups), assigned=len(seq_of))

    if failure is not None:
        return _record_failure(failure)

    outcome = {
        'last_ok': int(time.time()),
        'last_error': None,
        'failures': 0,
        'next_attempt': 0,
        'server_head': max(head, reached),
        'account': who[1],
        'server': who[0],
    }
    if state.get('ahead'):
        outcome['ahead'] = dict(state['ahead'], head=max(head, reached))
    looked, snapshot = _plain_so_far(state, who)
    came_through = {int(op.get('s', 0)) for op in incoming}
    if (never_encrypted and _signed_in_as() == who
            and int(result.get('snapshot_seq') or 0) == snapshot
            and reached > looked
            and came_through.issuperset(range(looked + 1, reached + 1))):
        # Every operation above the point looked at was in hand just now, and
        # none was sealed. Without this the next look would fetch them all
        # again. Every one, because the reply to a push leaves out what this
        # device sent itself - sealed, perhaps, before its settings were lost.
        outcome['plain_to'] = _plain_mark(who, reached, snapshot)
    write_state(outcome)
    # Last, and only after a cycle that got everything: the server takes a
    # snapshot only from a machine that is at head, and this is the one moment
    # this machine knows it was.
    refused = _offer_staged_snapshot(max(head, reached), outbox, looked_as)
    if refused:
        return refused
    sync_log.log('cycle.ok', sent=len(batch), received=len(incoming),
                 head=head, reached=reached)
    return {'ok': True, 'sent': len(batch), 'received': len(incoming),
            # Whether this cycle moved anything forward: work of ours taken
            # off the queue, or the cursor past something new. Counted from
            # what drop() actually removed rather than from what the server
            # said it had: the worker carries on without a pause only after
            # a cycle that did either (see _loop()), and a reply confirming
            # numbers that are not queued here must not count.
            'progressed': dropped > 0 or reached > since,
            'more': truncated or queued > len(batch)}


def _wire(op):
    """Strips the queue's own bookkeeping down to what the server accepts."""
    allowed = ('op', 'lc', 'uid', 'f', 'ts', 'project', 'task', 'start', 'end')
    return {k: v for k, v in op.items() if k in allowed}


# ---------------------------------------------------------------------------
# Snapshots: taking one, and offering one.
#
# The server's log only ever grows. A snapshot is the document as it stood at
# one sequence number, so a machine joining late fetches that and then only
# the tail instead of replaying everything ever done.
#
# The server never builds one - it stores operations without understanding
# them, and teaching it to fold them into a document would put the merge rules
# in two languages where they could drift. So a client that has everything
# offers the document it already holds. Which means both halves of this module
# are involved: reading the document belongs to the drawing thread, talking to
# the server belongs to the worker, and a file passes it across.
# ---------------------------------------------------------------------------

def _take_server_snapshot(since, about=None, join=None):
    """
    Fetches the server's snapshot and files it for the drawing thread, in
    place of whatever was waiting there.

    :param about: A dict to be told in whether the document was 'sealed'.
    :param join: The mark of the join it is fetched for, if it is for one.
    :return: The sequence number it covers, 0 when there is nothing usable to
             take, or None when it could not be fetched - which is a failure
             worth backing off on, because without it nothing else this cycle
             would do makes sense.
    """
    reply = sync_client.get_snapshot()
    if not reply.get('ok'):
        if reply.get('error') == 'no_snapshot':
            # Told to fetch one, and there is none. A store rebuilt between
            # the two calls, or an installation in a state it should not be
            # in. Reporting it beats retrying for ever against a server that
            # will keep saying the same thing.
            sync_log.log('snapshot.missing')
            return 0
        sync_log.log('snapshot.fetch_failed', error=reply.get('error') or 'unreachable')
        return None

    seq = int(reply.get('seq') or 0)
    document = reply.get('document')
    if seq <= since or not isinstance(document, dict):
        sync_log.log('snapshot.unusable', seq=seq, since=since)
        return 0

    # Opened here, and everything checked here, because the next thing that
    # happens is clear_inbox(): from that line on this document is the only
    # truth this machine has, and anything found wrong with it afterwards
    # costs the queue that was already fetched.
    sealing, key, account = _sealing()
    if about is not None:
        about['sealed'] = sync_crypto.is_sealed_document(document)
    if sync_crypto.is_sealed_document(document):
        if key is None:
            raise _SealedButUnreadable('e2ee_sealed_but_off')
        # The sequence number the server claims is bound into the seal, so
        # this is also what stops it offering an old document under a new
        # number - the one claim the client otherwise has to take on trust
        # before throwing its own queue away.
        sealed = document
        document = _open_with_any(
            lambda k: sync_crypto.open_document(sealed, k, account, seq),
            sync_crypto.sealed_document_key_id(sealed))
    elif sealing != sync_secret.OFF:
        # Plain text arriving for an account that is meant to be encrypted.
        # Harmless while an account is being changed over - the other machine
        # simply has not switched yet - so it is taken, and noted.
        sync_log.log('snapshot.was_not_sealed', seq=seq)

    # What the server used to refuse on everybody's behalf, and cannot any
    # more once it is handed ciphertext: a document with nothing in it, which
    # is the shape of a data.json that was emptied or replaced. Adopting one
    # would replace this machine's document with nothing at all.
    if not document.get('projects'):
        sync_log.log('snapshot.empty', seq=seq)
        return 0

    try:
        # Whatever was already waiting sits below this point, and applying it
        # after the snapshot would put older values on top of newer ones. The
        # snapshot speaks for all of it, so it replaces the queue rather than
        # joining the back of it. Nothing above the point can be in there:
        # this machine would not have been sent any.
        clear_inbox()
        record = {'base_seq': seq, 'snapshot': document, 'ops': []}
        if join:
            record.update(join=join, since=0)
        _append_inbox(record)
    except (OSError, LockTimeout):
        return None

    write_state({'snapshot_seq': seq})
    sync_log.log('snapshot.taken', seq=seq,
                 projects=len(document.get('projects') or []))
    return seq


def change_passphrase(tracker, config, passphrase):
    """
    Changes the account's passphrase, or changes nothing at all.

    WHY THIS IS NOT "DERIVE A KEY AND CARRY ON"
    -------------------------------------------
    The obvious shape - make the new key current, let the next snapshot catch
    up - leaves a window in which the server's newest document is sealed with
    the old passphrase while new work is sealed with the new one. The window
    is not short: a snapshot is only accepted at head, another machine pushing
    loses the race, and each lost attempt costs six hours. During it the only
    thing that can read the account's history is a key nobody has been told
    about any more - the old passphrase is out of the user's head by then, and
    the key exists only as a file on the machines that happen to hold it. A
    laptop replaced in that window takes the history with it.

    So the new passphrase does not become this machine's until a document
    sealed with it is on the server. The order is: derive, seal, upload, and
    only then adopt. Interrupted anywhere before the last step, nothing has
    changed and the old passphrase is still the account's.

    That is why it insists on being caught up first. A machine that is not at
    head cannot have a snapshot accepted, so it could not finish, and starting
    would leave exactly the window this exists to avoid.

    :param tracker: The TimeTracker whose document this is. Read, not changed.
    :param config: The parsed config.json.
    :param passphrase: The new one. The old is not asked for - whoever is at
                       this machine already holds the key in a file here, so
                       requiring it would keep nobody out.
    :return: {'ok': True, 'fingerprint': ...} or {'ok': False, 'error': code}.
    :rtype: dict
    """
    state, current, account = _sealing()
    if state != sync_secret.READY:
        return {'ok': False, 'error': _E2EE_NOT_READY.get(state, 'e2ee_locked')}

    try:
        fresh = sync_secret.derive(config, passphrase)
    except sync_crypto.SealError:
        return {'ok': False, 'error': 'no_passphrase'}
    if fresh == current:
        return {'ok': False, 'error': 'passphrase_unchanged'}
    if fresh in sync_secret.keyring(config):
        # A device that knows both reads everything either way. It would never
        # stop, never be asked for this one, and go on sealing with the other.
        return {'ok': False, 'error': 'passphrase_used_before'}

    at = read_state()
    head = int(at.get('server_head') or 0)
    if head <= 0 or int(at.get('base_seq') or 0) != head:
        return {'ok': False, 'error': 'not_caught_up'}
    if read_inbox() or at.get('join') or not at.get('seeded'):
        return {'ok': False, 'error': 'not_caught_up'}
    try:
        if tracker.op_outbox is None or tracker.op_outbox.has_pending():
            return {'ok': False, 'error': 'not_caught_up'}
    except Exception:
        return {'ok': False, 'error': 'not_caught_up'}

    document = tracker.data
    if not isinstance(document, dict) or not document.get('projects'):
        # The same refusal offer_snapshot makes, for the same reason: an empty
        # document offered as the truth would be handed to every other machine.
        return {'ok': False, 'error': 'nothing_to_seal'}

    try:
        sealed = sync_crypto.seal_document(document, fresh, account, head)
    except sync_crypto.SealError:
        return {'ok': False, 'error': 'nothing_to_seal'}

    reply = sync_client.put_snapshot(head, sealed)
    if not reply.get('ok'):
        # Nothing has been adopted, so the account is exactly as it was and
        # the old passphrase still opens everything. Trying again after a sync
        # is the whole of the remedy.
        sync_log.log('e2ee.rekey_refused', error=reply.get('error') or 'unreachable',
                     seq=head)
        return {'ok': False, 'error': reply.get('error') or 'unreachable'}

    resulting = sync_secret.adopt(config, fresh)
    write_state({'snapshot_seq': int(reply.get('snapshot_seq') or head),
                 'snapshot_key': sync_crypto.key_id(fresh)})
    sync_log.log('e2ee.rekeyed', seq=head, was=sync_crypto.key_id(current),
                 now=sync_crypto.key_id(fresh))
    if resulting != sync_secret.READY:
        return {'ok': False, 'error': _E2EE_NOT_READY.get(resulting, 'e2ee_locked')}
    return {'ok': True, 'fingerprint': sync_crypto.fingerprint(fresh)}


def _read_staged_snapshot():
    try:
        with open(staged_snapshot_path(), 'r', encoding='utf-8') as handle:
            document = json.load(handle)
        return document if isinstance(document, dict) else None
    except (OSError, ValueError):
        return None


def _write_staged_snapshot(document):
    path = staged_snapshot_path()
    tmp = path + '.tmp'
    try:
        os.makedirs(sync_client.config_dir(), exist_ok=True)
        with open(tmp, 'w', encoding='utf-8') as handle:
            json.dump(document, handle, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def _discard_staged_snapshot():
    try:
        os.remove(staged_snapshot_path())
    except OSError:
        pass
    write_state({'snapshot_staged': 0})


def _offer_staged_snapshot(head, outbox, looked_as=None):
    """
    Sends a document the drawing thread prepared, if it still describes head.

    Called only at the end of a cycle that got everything, and it checks
    again anyway: between the staging and here the log can have moved, and a
    snapshot that does not sit exactly at head is refused by the server -
    rightly, because its uploader cannot then have held all of it.

    :param looked_as: Whose log this cycle looked through for sealed data
                      before sending anything, None when it did not.
    :return: The outcome to end the cycle with when the account turns out to
             be sealed with another key, None in every other case.
    """
    state = read_state()
    staged = int(state.get('snapshot_staged') or 0)
    if not staged:
        return

    try:
        still_queued = outbox.has_pending()
    except Exception:
        still_queued = True
    if staged != head or still_queued:
        # Stale. Thrown away rather than sent, and the drawing thread will
        # prepare a fresh one from the document as it stands then.
        sync_log.log('snapshot.stale', staged=staged, head=head, queued=still_queued)
        _discard_staged_snapshot()
        return

    never_encrypted = _never_encrypted_here()
    if never_encrypted:
        looked, _seen = _plain_so_far(state, looked_as)
        if looked_as is None or looked_as != _signed_in_as() or looked < staged:
            # Staged while the cycle was already under way, so nobody has
            # looked whether the account is encrypted. The next cycle finds
            # it at its start, and does.
            return

    document = _read_staged_snapshot()
    if document is None:
        _discard_staged_snapshot()
        return

    # Sealed here rather than when it was staged, and by what the settings say
    # now rather than what they said then. A document prepared before
    # encryption was switched on is sealed on its way out; one prepared while
    # it was on and sent after it was switched off goes plainly. Both are what
    # the switch means at the moment of sending, which is the moment that
    # matters - and the staged file stays in the one format everything else on
    # this disk is in.
    #
    # Before put_snapshot() rather than inside it: that is where the
    # 16 MiB limit is measured (MAX_SNAPSHOT_BYTES), and the size that has
    # to fit is the sealed one. Sealing afterwards would leave the check measuring something the
    # server never sees.
    sealing, key, account = _sealing()
    if key is not None:
        # A machine that is at head is not sent the snapshot, so it does not
        # notice a passphrase that was changed on another one. Its own would
        # then put the old passphrase back in force: the new one would be
        # refused on every device it is typed on (issue #721).
        #
        # Only a newer one than this machine knows of says that. What it sent
        # or took itself may be from before encryption was set up anew, and
        # has to be replaced, or no device could ever join. So has one that
        # the server has lost.
        there = sync_client.get_snapshot()
        if (not there.get('ok')
                and there.get('error') not in ('no_snapshot', 'snapshot_unreadable')):
            sync_log.log('snapshot.not_compared',
                         error=there.get('error') or 'unreachable')
            return              # stays, for the next cycle that got everything
        if (sync_crypto.is_sealed_document(there.get('document'))
                and int(there.get('seq') or 0) > int(state.get('snapshot_seq') or 0)
                and not any(_opens(there['document'], int(there.get('seq') or 0),
                                   k, account)
                            for k in sync_secret.keyring(_config_seen))):
            # Said, but not held against it for good: it can read the log, and
            # goes on after the pause. What the other device sends next is
            # what stops it until it has the new passphrase.
            sync_log.log('snapshot.not_replaced', seq=staged)
            _discard_staged_snapshot()
            return _record_failure('e2ee_unknown_key')
        try:
            document = sync_crypto.seal_document(document, key, account, staged)
        except sync_crypto.SealError:
            sync_log.log('snapshot.seal_failed', seq=staged)
            _discard_staged_snapshot()
            return
    elif sealing != sync_secret.OFF:
        # Encryption is on for this account but this machine cannot take part.
        # The cycle that got here should have stopped long before, so this is
        # belt and braces - but the one thing that must not happen is the
        # whole document going up in the clear from a machine in that state.
        sync_log.log('snapshot.not_sealable', state=sealing)
        _discard_staged_snapshot()
        return

    reply = sync_client.put_snapshot(staged, document)
    if reply.get('ok'):
        covers = int(reply.get('snapshot_seq') or staged)
        changes = {'snapshot_seq': covers}
        if never_encrypted and key is None and staged == covers:
            # Its own document, sent in plain text a moment ago: no need to
            # fetch it back to see that it is not sealed.
            changes['plain_to'] = _plain_mark(looked_as, looked, covers)
        write_state(changes)
        sync_log.log('snapshot.offered', seq=staged,
                     retired=int(reply.get('retired') or 0),
                     deleted=int(reply.get('deleted') or 0))
        _discard_staged_snapshot()
        return

    error = reply.get('error') or 'unreachable'
    sync_log.log('snapshot.refused', seq=staged, error=error)
    if error not in ('unreachable', 'timeout', 'busy'):
        # Either the timing was wrong - the log moved on, or another machine
        # got there first - or the document was refused on its own account.
        # Neither is worth keeping this file for: sending it again would fail
        # the same way, and the next attempt should describe the log as it
        # will be then. What stops that attempt from coming round on every
        # redraw is the clock in snapshot_tried.
        _discard_staged_snapshot()
    # Anything left is the network. The file stays, and the next complete
    # cycle offers it again as long as the log has not moved in the meantime.


def _record_failure(code):
    state = read_state()
    failures = int(state.get('failures', 0)) + 1
    if code in TERMINAL_ERRORS:
        # Nothing will change by asking again sooner. Wait out the longest
        # interval and let the user's next action - signing in, correcting
        # the address - be what resumes it.
        delay = BACKOFF_MAX_SECONDS
    else:
        delay = min(BACKOFF_START_SECONDS * (2 ** (failures - 1)), BACKOFF_MAX_SECONDS)
    write_state({
        'last_error': code,
        'failures': failures,
        'next_attempt': int(time.time()) + delay,
    })
    sync_log.log('backoff', error=code, failures=failures, wait_s=delay,
                 terminal=code in TERMINAL_ERRORS)
    return {'ok': False, 'error': code}


# ---------------------------------------------------------------------------
# The fast half: putting what arrived into the document.
# ---------------------------------------------------------------------------

def apply_pending(tracker):
    """
    Applies everything fetched so far to the tracker's document and saves it.

    Must be called on the thread that owns the document - in the interface,
    the one drawing it, immediately after it has been brought up to date with
    the disk (reload_data()). It works on that thread's own document object,
    so the change is visible to the rest of the redraw and cannot be
    overwritten by it.

    :raises OSError: if the document cannot be saved. Nothing is consumed in
                     that case, so the next call tries again - which is why
                     the caller must not simply swallow it.
    :raises LockTimeout: if another writer held the document, the inbox or
                     the queue for too long. The next call tries again here
                     as well.
    :return: A summary dict, or None when there was nothing to do.
    """
    join = read_state().get('join')
    if join:
        if not _join_is_ready(join) or _kept_for(join, tracker):
            return None
        return _apply_join(tracker)
    if not read_inbox():
        return None

    outbox = tracker.op_outbox or Outbox()

    try:
        with taken_inbox() as records:
            state = read_state()
            if state.get('join'):
                raise _NotNow       # began since it was asked above
            # What was fetched for a join that is finished is in the document
            # already. The whole log a second time is not harmless: hours moved
            # out of a task that was deleted later would be dropped with it.
            records = [record for record in records if not record.get('join')]
            if not records:
                return None         # and what was left over goes

            # Every record at once, in one pass. They are one stream of
            # operations that happens to have arrived in instalments, and
            # apply_ops orders by sequence number anyway. Applying them
            # record by record would replay this machine's own unsent work
            # once per record - and count the same discarded time entry once
            # per record along with it.
            incoming = [op for record in records for op in (record.get('ops') or [])]
            reached = max([int(record.get('base_seq', 0)) for record in records]
                          + [int(state.get('base_seq', 0))])

            queued = outbox.pending()
            local, settled = _split_placed(queued, incoming)
            contested = (_created_by_another_first(queued, incoming)
                         - set(state.get('settled') or ()))

            # A snapshot goes in first, and in a pass of its own. It stands
            # for everything up to its own sequence number, so applying it
            # after the operations that come later would lay an older picture
            # over a newer one. The separate pass is what orders it: apply_ops
            # sorts by sequence number within a call and remembers nothing
            # between calls, so being applied first is the ordering.
            # The document itself, held against the other writers while it is
            # read, changed and written back. Without this the interface or a
            # server could save its own copy over what arrived here, and the
            # incoming work would be gone with the records that carried it.
            #
            # Inside the inbox lock and outside the outgoing queue's, which is
            # the order every writing method takes them in too: nothing anywhere
            # takes them the other way round, so they cannot deadlock.
            with tracker.exclusive():
                if int(tracker.data.get('_sync_seq') or 0) > reached:
                    raise _NotNow       # see align_cursor()
                report = Report()
                for record in sorted(records, key=lambda r: int(r.get('base_seq', 0))):
                    if record.get('snapshot'):
                        report.absorb(adopt_snapshot(tracker.data, record['snapshot']))
                report.absorb(reconcile(tracker.data, incoming, local,
                                        contested=contested))

                # A session this machine had left running was ended because work
                # began elsewhere. That was worked out here, from the order alone,
                # so unless it is reported the other machines go on showing it as
                # running. Queued before the document is saved and before the
                # records are consumed: a machine switched off in between would
                # otherwise have the closure in its own file, no way to re-derive
                # it, and no way to pass it on.
                for entry_uid, end in report.auto_closed:
                    tracker._emit('entry.close', uid=entry_uid, end=end)
                for entry_uid in report.kept_ends:
                    entry = tracker._find_entry(entry_uid)
                    if entry and entry.get('end_time'):
                        tracker._emit('entry.close', uid=entry_uid, end=entry['end_time'])
                if '_not_sent' in tracker.data:
                    for op in incoming:
                        tracker.forget_not_sent(op.get('op') or '', op)
                    for record in records:
                        for op in seed_operations(record.get('snapshot') or {}):
                            tracker.forget_not_sent(op['op'], op)

                # Stamped into the document as well as into the state file. The
                # two travel differently: restoring data.json from a backup takes
                # the document back but leaves the state file where it was, and
                # the machine would then never re-fetch what the restored copy is
                # missing. align_cursor() below reads this back.
                tracker.data['_sync_seq'] = reached
                tracker._save_data()
                creating = {op.get('uid') for op in local if op.get('op') in _CREATING}
                write_state(lambda state: {
                    'base_seq': reached,
                    'settled': [uid for uid in {*(state.get('settled') or ()), *contested}
                                if uid in creating],
                    'marks': _marked(state, tracker, reached)}, required=True)
                if settled:
                    outbox.drop(settled)
    except _NotNow:
        return None

    sync_log.log('applied', ops=report.applied, ignored=report.ignored,
                 discarded_time=report.discarded_time,
                 auto_closed=len(report.auto_closed), reached=reached)
    for entry_uid, end in report.auto_closed:
        sync_log.log('auto_closed', entry=entry_uid)
    return {'applied': report.applied, 'discarded_time': report.discarded_time,
            'auto_closed': len(report.auto_closed), 'base_seq': reached}


_CREATING = ('project.create', 'task.create', 'entry.add')


def _created_by_another_first(queued, incoming):
    """
    What this machine created, or is about to, and another one before it.

    Every object gets a number of its own that no other machine hands out, so
    this only happens to documents offered: two copies of one, on their way to
    the server at the same time.

    A third may follow with the same objects, and is not the first any more.
    The state's 'settled' is for that.
    """
    ours = {op.get('uid') for op in queued if op.get('op') in _CREATING}
    first = {}
    try:
        mine = sync_client.device_identity()['device_uid']
    except Exception:
        return set()
    for op in sorted(incoming, key=lambda o: int(o.get('s', 0))):
        if op.get('op') in _CREATING:
            # The reply to a push has this machine's own without a device.
            own = op.get('dev') in (None, mine)
            first.setdefault(op.get('uid'), own)
            if own:
                ours.add(op.get('uid'))
    return {uid for uid, own in first.items() if not own and uid in ours}


def _document_name(tracker):
    return os.path.normcase(os.path.realpath(tracker.file_path))


def _marked(state, tracker, reached):
    """The state's 'marks' with this document's position, the oldest dropped."""
    here = _document_name(tracker)
    marks = {path: at for path, at in (state.get('marks') or {}).items() if path != here}
    marks[here] = reached
    return dict(list(marks.items())[-20:])


def _note_position(tracker):
    """
    Records a document that is in step and not on record yet: one an older
    version kept, or of a second installation that has applied nothing itself.
    """
    state = read_state()
    here, position = _document_name(tracker), tracker.data.get('_sync_seq')
    noted = tracker.data.get('_while_off')
    if isinstance(noted, dict) and noted.get('at') != position:
        return      # notes an older version left behind; see _apply_join()
    if (state.get('seeded') and not state.get('join') and position is not None
            and int(position) == int(state.get('base_seq', 0))
            and here not in (state.get('marks') or {})):
        write_state(lambda state: {'marks': _marked(state, tracker, int(position))})


def _split_placed(queued, incoming):
    """
    Separates queued operations the log has already placed from the rest.

    The replay in reconcile() rests on one assumption: that what it is given
    is work the server has NOT yet ordered, so putting it above everything
    incoming matches where the server will put it. An operation that is both
    queued here AND present in what just arrived breaks that assumption - it
    already has a place, further down, and lifting it back to the top inverts
    the order. The other machine, replaying the same log, keeps the other
    value, and the two quietly stop agreeing.

    The queue and the log can drift apart for several dull reasons: a push
    whose reply was lost, a catch-up cut short before the queue was drained, a
    machine switched off between filing what arrived and clearing the queue.
    Rather than trying to close each of those windows, this asks the only
    question that matters - is this operation already in the log? - which the
    entries answer themselves, since each carries the device and number it was
    sent with.

    :return: (still unplaced, numbers of queued operations now known to be
             in the log)
    """
    try:
        mine = sync_client.device_identity()['device_uid']
    except Exception:
        return list(queued), []

    placed = {int(op['lc']) for op in incoming
              if op.get('dev') == mine and op.get('lc') is not None}
    if not placed:
        return list(queued), []
    # Only the numbers still queued. The worker usually drops its own work
    # before it is applied, and handing drop() numbers that are no longer
    # there makes it read the whole queue looking for them (issue #647).
    still = {int(op.get('lc', 0)) for op in queued}
    return ([op for op in queued if int(op.get('lc', 0)) not in placed],
            sorted(placed & still))


def align_cursor(tracker):
    """
    Notices a data.json that is older than what was already applied to it, and
    has this machine join again.

    Call this on the drawing thread, before applying anything.

    The cursor lives in the state file, the document in data.json, and the two
    can be separated: restoring data.json from a backup - or copying yesterday's
    over today's - takes the document back while the state file stays where it
    was. Everything after that point has already been marked as applied, so it
    is never fetched again, and the restored copy silently stays missing
    whatever it was missing. The interface reports a healthy sync throughout.

    So the document carries its own mark. One that is behind, or carries none
    because the file comes from somewhere without synchronisation, no longer
    is what this machine described to the server. Going back to its mark and
    fetching from there was not enough (issue #720): the reply to a push
    leaves out this machine's own changes, so those were lost here; whatever
    only the file has was never sent; and a machine with encryption on took
    the operations it was given again for a replay, and stopped.

    One that is further on than anything fetched here is either from an
    account of before, whose log had got further, or another machine has just
    applied something to the same file on a shared drive. Then the server's
    log reaches that far too. So it is asked first, and until it has answered
    nothing is applied - see apply_pending().

    :return: Whether joining has begun just now.
    """
    def behind():
        state = read_state()
        if state.get('join') or not state.get('seeded'):
            return False
        if state.get('last_error') == 'e2ee_out_of_order':
            # Counters from further on than where this machine reads from call
            # everything in between a replay. A version before issue #720 left
            # it like that after an older file was put back.
            at = state.get('device_lc_at')
            if at is None or int(at) > _since(state):
                return True
        # Joining always leaves a mark. A machine that joined with an older
        # version and has applied nothing since has none either; it joins once
        # more, which changes nothing.
        stamped = tracker.data.get('_sync_seq')
        if stamped is None or int(stamped) < int(state.get('base_seq', 0)):
            return True
        if int(stamped) == int(state.get('base_seq', 0)) or int(stamped) <= _since(state):
            return False
        ahead = state.get('ahead') or {}
        if ahead.get('at') != stamped:
            write_state({'ahead': {'at': stamped}})
            nudge()
            return False
        return ahead.get('head') is not None and int(ahead['head']) < int(stamped)

    if not behind():
        _note_position(tracker)
        return False
    # Asked again of the file as it is now, with every other writer kept out.
    # Another process may have applied something between this one reading the
    # document and reading the state, and that is no older file.
    with tracker.exclusive():
        if not behind():
            return False
        _start_join('older_file', _document_name(tracker))
    nudge()
    return True


# ---------------------------------------------------------------------------
# Joining: reading the server's log from its beginning, and only then sending.
#
# A document that was not kept in step with the server - at the first sign-in,
# restored from an older copy, after synchronisation had been switched off -
# holds values nobody can date. This app used to send all of them at once. The
# server puts what it is sent last, so every old value replaced the newer one
# on every machine (issue #720).
#
# So the worker fetches the whole log first and sends nothing meanwhile. The
# drawing thread then sees both sides: what the server knows is taken from
# there, and what it does not know is offered. The rules are join_server()'s
# in tt/sync_apply.py.
# ---------------------------------------------------------------------------

class _NotNow(Exception):
    """Leaves the inbox as it is: what is in it is not for this caller."""


def _start_join(why, document=None):
    """
    Marks this machine as joining. The worker does the fetching.

    :param document: Which one asked for it, if one did - see _kept_for().
    :return: The state.
    """
    state = read_state()
    changes = {}
    if why == 'another_log':
        # Nothing known of the old log means anything in this one: not the
        # cursor, not how far this machine looked, and the counters would meet
        # the same numbers again from the start and call every one a replay.
        # What is known of the snapshot and of the sealing is replaced once it
        # has joined.
        changes.update({'base_seq': 0, 'seeded': False, 'marks': {},
                        'device_lc': {}, 'device_lc_at': None, 'plain_to': None,
                        'server': _signed_in_as()[0], 'account': _signed_in_as()[1]})
    join = {
        'why': why,
        'for': document,
        'id': uuid.uuid4().hex,     # marks what is fetched for it in the inbox
        'began': datetime.now().strftime('%Y%m%d-%H%M%S'),
    }
    join.update(_from_the_beginning(state, another_log=why == 'another_log'))
    # A document staged as a snapshot is one this machine no longer vouches
    # for.
    _discard_staged_snapshot()
    sync_log.log('join.began', why=why)
    changes['join'] = join
    if state.get('last_error') == 'e2ee_out_of_order':
        # Reading everything afresh is the way out of that, so do not wait.
        changes.update({'last_error': None, 'failures': 0, 'next_attempt': 0})
    return write_state(changes, required=True)


def _from_the_beginning(state, another_log=False):
    """
    The part of a join's state that says how far it has got: nowhere yet.

    :param another_log: The log is known not to be the one read before.
    """
    same = (not another_log and state.get('account') is not None
            and _signed_in_as()[1] is not None and not _signed_in_to_another(state))
    counted = same and state.get('device_lc_at') is not None
    return {
        'who': list(_signed_in_as()),
        'got': 0,           # how far the log has been fetched
        'done': False,      # and whether that was all of it
        'snapshot': 0,      # the point the snapshot in it covers
        'readable': 0,      # the last position that is not sealed
        'lc': {},           # each device's counter, as in 'device_lc'
        # What was already known of the same log. The position tells whether
        # the notes in a document are about this one; the counters still hold
        # for whatever lies beyond the point they were taken at.
        'base_seq': int(state.get('base_seq', 0)) if same else None,
        'floor': (state.get('device_lc') or {}) if counted else {},
        'floor_at': int(state['device_lc_at']) if counted else 0,
    }


def _join_is_ready(join):
    """Whether everything is fetched, from the account signed in to now."""
    return bool(join.get('done')) and join.get('who') == list(_signed_in_as())


def _fetch_for_join(state, key, account):
    """
    One cycle of a machine that is joining: fetches, and sends nothing.

    With pull, which unlike the reply to a push includes this machine's own
    earlier work. How far it got is kept, so a long log or a bad connection
    only takes more cycles.
    """
    join = dict(state['join'])
    if _join_is_ready(join):
        return {'ok': True, 'skipped': 'joining', 'sent': 0, 'received': 0}

    if join.get('who') != list(_signed_in_as()):
        join.update(_from_the_beginning(state))
    received = 0
    try:
        for _page in range(MAX_PAGES_PER_CYCLE):
            if not join['got']:
                # Whatever is there was fetched before, for a document that
                # was still in step, and is about to be fetched again.
                clear_inbox()
            fetched = sync_client.pull(join['got'])
            sync_log.log('join.pull', since=join['got'],
                         got=len(fetched.get('ops') or []),
                         more=bool(fetched.get('more')),
                         error=fetched.get('error') or '-')
            if not fetched.get('ok'):
                return _record_failure(fetched.get('error') or 'unreachable')
            if list(_signed_in_as()) != join['who']:
                # That was perhaps another account's.
                join.update(_from_the_beginning(state))
                write_state({'join': join}, required=True)
                continue
            head = int(fetched.get('head', 0))
            if head < max(join['got'], join['base_seq'] or 0, join['floor_at']):
                # A log only grows, so this is another one.
                join.update(_from_the_beginning(state, another_log=True))
                write_state({'join': join}, required=True)
                continue

            if fetched.get('needs_snapshot'):
                about = {}
                covers = _take_server_snapshot(join['got'], about, join['id'])
                if not covers:
                    return _record_failure('snapshot_unavailable')
                # One that anybody can read is only got rid of by another,
                # further on.
                join.update({'got': covers, 'snapshot': covers, 'lc': {},
                             'readable': 0 if about['sealed'] else covers + 1})
                write_state({'join': join}, required=True)
                continue

            page = fetched.get('ops') or []
            # Counted without encryption too: it may be switched on before
            # what is fetched here is applied.
            join['readable'] = max([join['readable']] + [
                int(op.get('s', 0)) for op in page if not sync_crypto.is_sealed(op)])
            ops = _open_incoming(page, key, account)
            if key is not None:
                join['lc'] = _check_device_sequence(ops, join['lc'])
                _check_against_floor(ops, join)
            more = bool(fetched.get('more'))
            reached = max([int(op.get('s', 0)) for op in ops] or [join['got']])
            if more and reached <= join['got']:
                return _record_failure('bad_response')
            since, join['got'] = join['got'], reached if more else max(reached, head)
            _append_inbox({'join': join['id'], 'since': since,
                           'base_seq': join['got'], 'ops': ops})
            received += len(ops)
            join['done'] = not more
            join['ready_at'] = time.time()
            if not more:
                break
            write_state({'join': join}, required=True)
    except _SealedButUnreadable as blocked:
        sync_log.log('e2ee.blocked', error=blocked.code, where='join')
        return _record_failure(blocked.code)

    outcome = {'join': join}
    if join['done']:
        outcome.update({'last_ok': int(time.time()), 'last_error': None,
                        'failures': 0, 'next_attempt': 0,
                        'server_head': join['got'],
                        'server': join['who'][0], 'account': join['who'][1]})
        if _never_encrypted_here():
            # All of it was in hand, and none was sealed.
            outcome['plain_to'] = _plain_mark(join['who'], join['got'], join['snapshot'])
    write_state(outcome, required=True)
    sync_log.log('join.fetched', got=join['got'], ops=received, done=join['done'])
    return {'ok': True, 'sent': 0, 'received': received,
            'progressed': True, 'more': not join['done']}


def _check_against_floor(ops, join):
    """
    What _check_device_sequence() cannot see when the log is read afresh:
    beyond the point this machine had already reached, no counter may be one
    it had already met.
    """
    beyond = [op for op in ops if int(op.get('s', 0)) > int(join['floor_at'])]
    _check_device_sequence(beyond, join['floor'])


# How long what was fetched for one document waits for it, in seconds.
KEPT_FOR = 60


def _kept_for(join, tracker):
    """
    Whether what was fetched is waiting for another document than this one.

    Two installations may share this directory. The one that is drawn more
    often would otherwise always be first, and the other - a server that is
    asked something now and then - would ask for the whole log each time and
    never get to send what was changed in it. Not for long, though: nothing
    else is synchronised meanwhile, and it may never come back.
    """
    return (join.get('for') not in (None, _document_name(tracker))
            and 0 <= time.time() - float(join.get('ready_at') or 0) < KEPT_FOR)


def _whole(records, join):
    """
    The records fetched for this join, or None if one is missing.

    A record a full disk or a crash cut off half way is skipped by whoever
    reads the inbox. In an ordinary cycle that is noticed, because the position
    to ask from is read from there as well. Here what is missing would count as
    unknown to the server, and be offered with this document's old values.
    """
    records = [record for record in records if record.get('join') == join.get('id')]
    reached = 0
    for record in records:
        if int(record.get('since', 0)) > reached:
            return None
        reached = max(reached, int(record.get('base_seq', 0)))
    return records if records and reached == int(join['got']) else None


def _from_elsewhere(incoming, since):
    """What other devices did after a position in the log."""
    try:
        mine = sync_client.device_identity()['device_uid']
    except Exception:
        return []
    return [op for op in incoming
            if op.get('dev') != mine and int(op.get('s', 0)) > since]


def _apply_join(tracker):
    """
    apply_pending() for a machine that was joining: brings the document
    together with the server's, and queues what the server does not have.

    Saved twice. The queue and the document cannot be written in one step, so
    the document goes first, still marked as not in step; only when what it
    offers is queued as well does it get its position. Interrupted anywhere in
    between, the whole is done again: what is queued by then is what would be
    offered. The other order would queue the document anew on every redraw for
    as long as data.json cannot be written.

    :raises OSError: if the document or the copy of it cannot be saved.
    :raises LockTimeout: as apply_pending() does.
    """
    outbox = tracker.op_outbox or Outbox()
    try:
        with taken_inbox() as records:
            state = read_state()
            join = state.get('join')
            if not join or not _join_is_ready(join):
                raise _NotNow
            records = _whole(records, join)
            if records is None:
                sync_log.log('join.incomplete', got=join['got'])
                join = dict(join, got=0, done=False, snapshot=0, readable=0, lc={})
                write_state({'join': join}, required=True)
                nudge()
                return None
            incoming = [op for record in records for op in (record.get('ops') or [])]
            server, gone, met = server_document(
                [record['snapshot'] for record in records if record.get('snapshot')],
                incoming)
            reached = int(join['got'])

            with tracker.exclusive():
                noted = tracker.data.get('_while_off')
                if not isinstance(noted, dict):
                    noted = None
                position = tracker.data.get('_sync_seq')
                mark = (state.get('marks') or {}).get(_document_name(tracker))
                # Whether the document still is where this machine left it. In
                # an older copy, what is noted may have been sent long ago, and
                # changed again since.
                tracked = (join.get('base_seq') is not None and mark is not None
                           and position == mark)
                # Without a mark, the notes have to name the position. An older
                # version takes the marks out of the state, sends everything,
                # and leaves the notes in the document.
                in_step = tracked or (
                    mark is None
                    and (position is None or position == join.get('base_seq'))
                    and (noted is None or noted.get('at') == position))
                # What the queue did not take may be older than what came from
                # elsewhere since. Then it gives way, but not unnoticed.
                unsent = copy.deepcopy(tracker.data.get('_not_sent'))
                if unsent:
                    if int(join.get('snapshot') or 0) > int(position or 0):
                        tracker.data.pop('_not_sent')
                    for op in _from_elsewhere(incoming, int(position or 0)):
                        tracker.forget_not_sent(op.get('op') or '', op)
                overtaken = unsent != tracker.data.get('_not_sent')
                changed = {}
                if in_step:
                    for notes in ((noted or {}).get('changed'),
                                  tracker.data.get('_not_sent')):
                        for uid, names in (notes or {}).items():
                            changed.setdefault(uid, set()).update(names)
                waiting, settled = _split_placed(outbox.pending(), incoming)
                if not state.get('joined'):
                    # What a version before issue #720 queued to offer its
                    # document: every value in it, however old. The document
                    # still has all of it, so it goes and says nothing. Not so
                    # what this version offers, should it be interrupted after
                    # that: the numbers are those of the first attempt.
                    if join.get('old_offer') is None:
                        join = dict(join, old_offer=max(outbox.offered_lcs(), default=0))
                    offered = {lc for lc in outbox.offered_lcs() if lc <= join['old_offer']}
                    settled += [lc for lc in offered if lc not in settled]
                    waiting = [op for op in waiting if int(op['lc']) not in offered]
                # What others added after this document's position it has never
                # had. A snapshot from further on does not tell those apart.
                countable = (position is not None and in_step
                             and int(join.get('snapshot') or 0) <= int(position))
                offers, report = join_server(
                    tracker.data, server, gone,
                    changed=changed, pending=waiting, ends=met.ends,
                    unseen=({op.get('uid') for op in _from_elsewhere(incoming, int(position))
                             if op.get('op') == 'entry.add'} if countable else None))

                # Whether every change made here is known: queued, or noted.
                accounted = (position is not None and in_step and not overtaken
                             and (bool(noted.get('complete')) if noted else tracked))
                if report.replaced and not accounted:
                    # Some of it may have been changed here and never sent.
                    # Nothing can tell, so the user gets to keep it.
                    join = dict(join, replaced={'count': report.replaced,
                                                'copy': _keep_a_copy(tracker, join)})
                if report.lost:
                    # Should this be interrupted, the document no longer shows
                    # it the next time.
                    join = dict(join, lost=sorted(report.lost.union(join.get('lost') or ())))
                if join != state['join']:
                    write_state({'join': join}, required=True)
                tracker._save_data()

                # What was queued goes as what is offered comes. Over the queue
                # limit if need be: a long history is a big one-off batch, not
                # a runaway, and it drains 500 at a time.
                outbox.extend(offers, allow_overflow=True,
                              replacing=settled + [int(op['lc']) for op in waiting])
                # As in apply_pending(). With the end the document has now: a
                # change queued here may have set another since.
                ended = {uid for uid, _end in met.auto_closed + report.auto_closed}
                for project in tracker.data.get('projects', []):
                    for task in project.get('tasks', []):
                        for entry in task.get('time_entries', []):
                            if entry.get('uid') in ended and entry.get('end_time'):
                                tracker._emit('entry.close', uid=entry['uid'],
                                              end=entry['end_time'])

                tracker.data['_sync_seq'] = reached
                tracker.data.pop('_while_off', None)
                tracker.data.pop('_not_sent', None)
                tracker._save_data()

                _discard_staged_snapshot()
                sealed = _sealing()[1] is not None
                counters = dict(join.get('floor') or {})
                for device, lc in (join.get('lc') or {}).items():
                    counters[device] = max(lc, counters.get(device, lc))
                another_log = join.get('base_seq') is None
                write_state(lambda state: {
                    'join': None, 'seeded': True, 'joined': True, 'was_off': False,
                    'settled': [], 'ahead': None,
                    'base_seq': reached,
                    'marks': _marked({} if another_log else state, tracker, reached),
                    'device_lc': counters, 'device_lc_at': reached,
                    # Of this log now, whichever it was before.
                    'snapshot_seq': int(join.get('snapshot') or 0),
                    'sealed_from': int(join.get('readable') or 0) if sealed else None,
                    'replaced': (state.get('replaced') or [])
                                + ([join['replaced']] if join.get('replaced') else []),
                }, required=True)
    except _NotNow:
        return None

    discarded = len(join.get('lost') or ())
    sync_log.log('joined', why=join.get('why'), ops=len(incoming), offered=len(offers),
                 replaced=report.replaced, discarded_time=discarded,
                 auto_closed=len(ended), reached=reached)
    return {'applied': met.applied, 'discarded_time': discarded,
            'auto_closed': len(ended), 'base_seq': reached, 'offered': len(offers)}


# Beside data.json, in a folder of its own that update.py leaves alone.
COPIES_FOLDER = 'before-sync'


def _keep_a_copy(tracker, join):
    """
    Copies data.json as it is on disk, before joining changes it.

    One per join, named after when it began: an attempt that could not be
    completed is repeated on every redraw, and by then the file may already
    be the changed one.

    :raises OSError: if it cannot be written. Nothing is replaced then.
    :return: Where the copy is.
    """
    source = os.path.abspath(tracker.file_path)
    folder = os.path.join(os.path.dirname(source), COPIES_FOLDER)
    stem, extension = os.path.splitext(os.path.basename(source))
    target = os.path.join(folder, '%s-%s%s' % (stem, join.get('began'), extension))
    if not os.path.exists(target):
        os.makedirs(folder, exist_ok=True)
        shutil.copy2(source, target + '.tmp')
        os.replace(target + '.tmp', target)
    return target


def forget_replaced(seen):
    """
    The user has seen the notices about replaced entries that name these
    copies. Not simply all of them: another may have come since the page was
    drawn.
    """
    write_state(lambda state: {'replaced': [
        one for one in state.get('replaced') or [] if one.get('copy') not in seen]})


def note_switched_off(tracker):
    """
    Notes in the document that synchronisation has just been switched off, and
    so that whatever TimeTracker._note_while_off() adds from here on is
    everything that was changed.

    Without this - switched off while no interface was open, or by an older
    version - the notes may begin too late. What they hold is still sent, but
    the user is told if anything else had to give way.

    A document that has never joined has nothing to compare with the server
    yet, but it may have changes queued already, and those must not win over
    what is changed after them.
    """
    if '_while_off' in tracker.data:
        return
    if '_sync_seq' not in tracker.data and not Outbox().has_pending():
        return
    with tracker.exclusive():
        if '_while_off' not in tracker.data:
            tracker.data['_while_off'] = {'complete': True, 'changed': {},
                                          'at': tracker.data.get('_sync_seq')}
            tracker._save_data()


def offer_document(tracker):
    """
    Has this machine join, if it has not yet or has to do it again.

    Whoever gets to an empty account first fills it; a machine joining later
    adds what it has too, so that a document built up before synchronisation
    was switched on is not left behind. Neither is queued here: first the
    worker reads what the server holds, then apply_pending() offers the rest.

    Again, when the document says it was changed while synchronisation was off.
    Usually _note_switch() has noticed that already, but a machine on which
    only a server runs has nobody to notice the switch.

    Called on every redraw, so the ordinary case has to be one cheap file read
    and nothing else.

    :return: Whether joining has begun just now.
    """
    def wanted():
        state = read_state()
        return not state.get('join') and (not state.get('seeded')
                                          or '_while_off' in tracker.data)

    if not wanted() or tracker.op_outbox is None or not sync_client.load_credentials():
        return False
    try:
        # Re-checked under a lock: two browser tabs redraw independently.
        with locked(_seed_lock_path()):
            if not wanted():
                return False
            _start_join('switched_on' if '_while_off' in tracker.data else 'first',
                        _document_name(tracker))
    except (OSError, LockTimeout):
        return False        # tried again on the next redraw
    nudge()
    return True


# How far the log may run past the snapshot before a new one is worth making.
# Four pages of catching up for a machine replaying the tail, which is quick,
# and on ordinary use somewhere around a fortnight - often enough that the log
# does not run away, rarely enough that a multi-megabyte upload is not a
# routine event.
SNAPSHOT_EVERY = 2000

# And a floor on how often this machine will try, whatever the numbers say. A
# snapshot that keeps being refused should not have the document written out
# again on every redraw.
SNAPSHOT_RETRY_SECONDS = 6 * 3600


def offer_snapshot(tracker):
    """
    Stages this machine's document for the worker to offer as a snapshot.

    Called on the drawing thread, beside offer_document, and for the same
    reason: it reads the document, which belongs to this thread. It does no
    network work of its own - it leaves a file, and the worker sends it at
    the end of a cycle that reached head.

    Every gate below is about one thing: only a machine that demonstrably
    holds the whole log may describe it to the others. Getting that wrong
    does not fail loudly, it publishes a wrong document as the truth.

    :return: The sequence number staged, or 0 when nothing was.
    """
    state = read_state()
    if state.get('join') or not state.get('seeded'):
        return 0        # has not read this log from its beginning
    if int(state.get('snapshot_staged') or 0):
        return 0                                  # one is already waiting

    base = int(state.get('base_seq', 0))
    head = int(state.get('server_head', 0))
    if base <= 0 or base != head:
        return 0                                  # not caught up
    # Normally a snapshot is worth the upload only once the log has run a long
    # way past the last one. There is one case where it is worth it at once:
    # an account that has just been encrypted, whose earlier work is still
    # lying in the log in the clear. A sealed snapshot is what takes those
    # segments out of the reading path, and waiting two thousand operations
    # for it - a fortnight of ordinary use - would mean a fortnight of the
    # settings screen saying the server holds only ciphertext while it holds
    # the whole history.
    if (head - int(state.get('snapshot_seq') or 0) < SNAPSHOT_EVERY
            and not history_is_still_readable(state)):
        return 0                                  # the log has not run far enough
    if int(time.time()) - int(state.get('snapshot_tried') or 0) < SNAPSHOT_RETRY_SECONDS:
        return 0

    if read_inbox():
        return 0        # fetched but not yet applied: the document is behind
    if not sync_client.load_credentials():
        return 0

    outbox = tracker.op_outbox
    if outbox is None:
        return 0
    try:
        if outbox.has_pending():
            return 0    # unsent work, which will move head out from under this
    except Exception:
        return 0

    document = tracker.data
    if not document.get('projects'):
        # The server refuses this and is right to. A document with nothing in
        # it, offered for a log with something in it, is the shape of a
        # data.json that was emptied or replaced while the cursor stayed put -
        # and it would be handed to every other machine as the truth. Stopping
        # here saves a round trip and a refusal in the log every six hours.
        sync_log.log('snapshot.not_offered', why='no_projects')
        return 0

    if not _write_staged_snapshot(document):
        return 0
    write_state({'snapshot_staged': base, 'snapshot_tried': int(time.time())})
    sync_log.log('snapshot.staged', seq=base,
                 projects=len(document.get('projects') or []))
    return base


def bring_up_to_date(tracker, config, snapshot=True):
    """
    Everything one entry point has to do about synchronisation, in order.

    Four processes reach this - the interface, and the MCP, REST and SOAP
    servers. They differ in what they make of the outcome and in nothing
    else, so the sequence lives here rather than in four copies that would
    drift apart. And the order is not arbitrary: a document that is not in
    step with the server is noticed before anything is applied to it, and a
    snapshot is offered only by a machine that managed to save what it was
    just given.

    Call it where the caller has this moment loaded the document from disk
    and owns it - the top of a redraw, or the start of a request. That is the
    whole reason the applying half exists separately from the worker: a
    background thread writing data.json would be overwritten by whatever the
    holder of the in-memory document did next.

    Never raises. Synchronisation is an optional extra, and nothing about it
    may stop a view from drawing or a request from being answered.

    Deliberately prints nothing. One of the callers is an MCP server speaking
    JSON-RPC over stdout, where a stray line of output corrupts the protocol
    itself - so what went wrong is returned and the caller decides where to
    put it.

    :param tracker: The TimeTracker whose document this is. Modified.
    :param config: The parsed config.json. Required rather than optional:
                   ensure_started() takes no config to mean "leave the worker
                   as it is", and would then start one for an installation
                   that has synchronisation switched off.
    :param snapshot: False when the caller is about to change the document
                     itself. A snapshot staged now would be out of date by
                     the time the worker sends it, and the next one is only
                     tried SNAPSHOT_RETRY_SECONDS later.
    :return: {'applied': the apply_pending summary or None,
              'save_error': why incoming changes could not be saved, or None,
              'busy': whether another writer held a file for too long, and
              something was left for the next call}
    """
    outcome = {'applied': None, 'save_error': None, 'busy': False}
    try:
        sync_log.configure(config)
        was_on = tracker.op_outbox is None and _was_switched_on()
        # Outside the check below on purpose: this call is what stops the
        # worker as well as what starts it.
        ensure_started(config)
        if tracker.op_outbox is None:
            if was_on:
                note_switched_off(tracker)
            return outcome

        # Before anything is applied: if data.json has been restored from a
        # backup, what is waiting does not fit it any more.
        align_cursor(tracker)
        offer_document(tracker)
        try:
            outcome['applied'] = apply_pending(tracker)
        except OSError as exc:
            # The document could not be written - a full disk, or a data file
            # on a share that has gone read-only. Nothing was consumed, so
            # this is retried; but silence would let the caller report the
            # incoming changes as saved when they were not.
            outcome['save_error'] = str(exc)
            return outcome
        if outcome['applied'] and outcome['applied'].get('offered'):
            nudge()         # do not wait out the interval to send it
        if snapshot:
            offer_snapshot(tracker)
    except LockTimeout:
        # No fault, and nothing is lost. But the document may be without what
        # has arrived, and a caller about to change it has to know.
        outcome['busy'] = True
    except Exception:
        pass
    return outcome


# ---------------------------------------------------------------------------
# The worker.
# ---------------------------------------------------------------------------

_worker = None
_worker_guard = threading.Lock()
_wake = threading.Event()

# Each worker gets a stop signal of its own rather than sharing one. A worker
# that is asked to stop while it happens to be inside a request cannot be
# waited for - the interface must not pause for a network timeout - so it is
# left to finish and die on its own. With a shared signal, starting the next
# worker would clear that signal and bring the abandoned one back to life,
# and two of them would then push the same queue.


_CURED_BY_A_KEY = ('e2ee_sealed_but_off', 'e2ee_locked', 'e2ee_stale')
_CURED_BY_ANOTHER_KEY = ('e2ee_unknown_key', 'e2ee_wrong_passphrase')


def _blocked(state):
    """
    Whether a failure is still being waited out.

    This holds against a nudge as well as against the interval. A nudge comes
    from changing view, which happens constantly, and a server that is down
    or a token that has been revoked answers the same way every time - so
    without this, the backoff would exist on paper and every navigation would
    still go and ask.

    One failure is not everybody's. The state is shared by every process on
    this machine, and a second installation without the encryption settings
    stops at sealed data. One that has them does not wait for that.

    Nor does one wait for a passphrase that has been typed since. Ordinarily
    enter_passphrase() has cleared the failure, but not when the app was
    closed while it was asking the server.
    """
    told = state.get('last_error')
    if told in _CURED_BY_A_KEY or told in _CURED_BY_ANOTHER_KEY:
        now = sync_secret.status(_config_seen)[0]
        if now == sync_secret.UNCHECKED or (now == sync_secret.READY
                                            and told in _CURED_BY_A_KEY):
            return False
    return int(state.get('next_attempt', 0)) > time.time()


def _interval_elapsed(state):
    last = state.get('last_ok')
    if not last:
        return True
    return time.time() - float(last) >= _interval_seconds()


_interval_minutes = DEFAULT_INTERVAL_MINUTES


def _interval_seconds():
    return max(60, int(_interval_minutes) * 60)


def _loop(stopping):
    while not stopping.is_set():
        try:
            woken = _wake.is_set()
            _wake.clear()
            state = read_state()
            if not _blocked(state) and (woken or _interval_elapsed(state)):
                outcome = run_cycle()
                if stopping.is_set():
                    return
                if outcome.get('error') == 'local_busy':
                    # Stopped at a lock of this machine's own (issue #654).
                    # Not a failure to back off from, so nothing in the
                    # state would bring the cycle round again before the
                    # interval: the wake does, after a short pause.
                    stopping.wait(LOCAL_BUSY_RETRY_SECONDS)
                    _wake.set()
                    continue
                if outcome.get('ok') and outcome.get('more'):
                    # A backlog too large for one exchange. Carry straight on
                    # rather than waiting out the interval between each batch,
                    # which would take hours to clear after a long absence -
                    # and without the tick below either: two seconds after
                    # every batch made a re-offer of 13,800 operations take
                    # 80 seconds instead of 15 (issue #647).
                    #
                    # Only after a cycle that got somewhere, though: something
                    # of ours acknowledged, or the cursor moved past something
                    # new. A server too busy to take a batch answers with a
                    # failure, which backs off anyway; one that said yes and
                    # confirmed nothing would otherwise be asked again without
                    # a pause, for ever.
                    _wake.set()
                    if outcome.get('progressed'):
                        continue
        except Exception:
            # The worker must outlive anything that goes wrong inside it.
            # A cycle that fails is one missed sync; a worker that dies is
            # no synchronisation at all until the app is restarted, with
            # nothing on screen to say so.
            pass
        stopping.wait(TICK_SECONDS)


def ensure_started(config=None):
    """
    Brings the worker into line with the setting: running, or not.

    Call this on every redraw, and call it whether or not synchronisation is
    switched on - it is what stops the worker as well as what starts it.
    Switching the feature off has to actually stop it: otherwise the thread
    goes on talking to the server with the stored token for as long as the
    application is open, filing operations into an inbox that nobody is
    reading any more, and the user who just turned it off has no way to tell.

    Safe to call constantly. Streamlit re-runs its script from the top on
    every redraw, so a guard placed in that script would start a thread per
    redraw; the guard lives here instead, in a module, which is imported once
    per process however many times the script above it runs.
    """
    global _worker, _interval_minutes, _config_seen

    if config is not None:
        # Kept before the switch below, so that a cycle already in flight on
        # the worker sees the current encryption settings even on the redraw
        # that turns synchronisation off.
        _config_seen = config
        sync_cfg = config.get('sync') if isinstance(config, dict) else None
        if not isinstance(sync_cfg, dict) or not sync_cfg.get('enabled'):
            stop()
            _note_switch(False)
            return False
        _note_switch(True)
        # Recorded on every redraw, so the cycle can tell whether the address
        # it is about to use is still the one being asked for.
        state = read_state()
        wanted = (sync_cfg.get('base_url') or '').strip() or None

        # A disagreement can also end without the setting moving at all -
        # by signing in to the new server, which is the intended way out of
        # it. The credential is only read when there is such a failure on
        # record, so the ordinary redraw costs nothing.
        settled = (state.get('last_error') == 'address_changed'
                   and not sync_client.address_changed(wanted or ''))

        if state.get('configured_url') != wanted or settled:
            # The slate goes with it. What the last cycle concluded was about
            # an address that no longer applies, and for a wrong one that
            # included a pause measured in half hours. Left standing, the
            # interface would go on reporting a problem the user has already
            # corrected, and refuse to try again long after they did.
            changes = {'configured_url': wanted, 'last_error': None,
                       'failures': 0, 'next_attempt': 0}
            if (state.get('account') and not state.get('server')
                    and state.get('last_error') != 'address_changed'):
                # A version before issue #720 did not note whose log it reads.
                changes['server'] = state.get('configured_url')
            write_state(changes)
        try:
            _interval_minutes = int(sync_cfg.get('interval_minutes')
                                    or DEFAULT_INTERVAL_MINUTES)
        except (TypeError, ValueError):
            _interval_minutes = DEFAULT_INTERVAL_MINUTES

    with _worker_guard:
        if _worker is not None and _worker.is_alive():
            return True
        stopping = threading.Event()
        # Daemon, because the interface exits with os._exit() and closing the
        # window terminates the process outright. Nothing here may delay that,
        # and nothing here needs to: every write it makes is atomic on its own.
        _worker = threading.Thread(target=_loop, args=(stopping,),
                                   name='tc-sync', daemon=True)
        _worker.stopping = stopping
        _worker.start()
        return True


def nudge(force=False):
    """
    Asks the worker to run a cycle now rather than at the next interval.

    :param force: Also cancels a failure the worker is waiting out. Only for
                  something the user did that could have fixed the cause -
                  signing in, correcting the address - never for a nudge the
                  interface generates on its own.
    """
    if force:
        write_state({'last_error': None, 'failures': 0, 'next_attempt': 0})
    _wake.set()


def stop():
    """
    Ends the worker if one is running.

    Cheap and safe to call when there is nothing to stop, which is what lets
    ensure_started() call it on every redraw where the feature is off.
    """
    global _worker
    with _worker_guard:
        worker = _worker
        _worker = None
    if worker is None:
        return
    worker.stopping.set()
    # Not joined for long. The thread may be inside a request, and the
    # interface must not wait out a network timeout to redraw; it is a daemon,
    # so an abandoned one dies with the process and every write it makes is
    # atomic on its own.
    worker.join(timeout=0.2)
    # A pending nudge belonged to the worker that has just gone. Nothing waits
    # on this event - the loop only reads it, and stopping.set() above is what
    # ends its wait - so leaving it standing wakes nobody; it only tells the
    # next worker to run a cycle at once, skipping both the interval and the
    # backoff. That is how a settings screen that stops and starts the worker
    # on every redraw could sync far more often than it was asked to, and how
    # one test's teardown could decide what the next test's worker did.
    _wake.clear()


def status_summary():
    """
    What the interface needs to show, without asking the network anything.

    Named for what it is rather than "snapshot", which in this module now
    means the document the server holds in place of the early log.

    :return: dict with 'state' as one of 'off', 'never', 'ok', 'failing';
             plus 'last_ok', 'error', 'pending' and 'incoming', and what the
             queue refused when it was full (issue #653): 'queue_full',
             whether the next change would be refused, and 'refused', the
             record Outbox.refused() keeps until the user has seen it, or
             None. 'replaced' is what joining took from the server instead of
             this machine's version (issue #720), see _DEFAULT_STATE.
    """
    state = read_state()
    pending, queue_full, refused = 0, False, None
    try:
        outbox = Outbox()
        pending = outbox.count()
    except Exception:
        outbox = None
    if outbox is not None:
        try:
            queue_full = bool(pending) and outbox.is_full()
        except Exception:
            queue_full = False
        try:
            refused = outbox.refused()
        except Exception:
            refused = None
    incoming = len(read_inbox())

    if state.get('last_error'):
        kind = 'failing'
    elif state.get('last_ok'):
        kind = 'ok'
    else:
        kind = 'never'

    return {
        'state': kind,
        'last_ok': state.get('last_ok'),
        'error': state.get('last_error'),
        'failures': int(state.get('failures', 0)),
        'pending': pending,
        'incoming': incoming,
        'base_seq': state.get('base_seq', 0),
        'queue_full': queue_full,
        'refused': refused,
        'replaced': state.get('replaced') or [],
    }
