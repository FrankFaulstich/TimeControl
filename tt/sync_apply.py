"""
Applying operations that came from another machine.

A deliberately pure module: it takes a document and a list of operations and
changes the document. No network, no files, no clock it did not receive. That
is what makes the awkward cases - a deletion racing an edit, time booked
against a task somebody else removed - testable exhaustively rather than by
hoping.

THE RULES, IN ONE PLACE
-----------------------
*Order.* Operations are applied strictly in the server's sequence order. That
number, not any timestamp, decides who wins: the two machines' clocks are
allowed to disagree by minutes, but they cannot disagree about the order the
server put things in.

*Same object, different fields.* Both survive. Operations carry only the
fields that actually changed, so a priority set here and a due date set there
compose instead of overwriting each other.

*Same object, same field.* The later sequence number wins.

*Deletion beats editing, and takes the tracked time with it.* A deleted
object stays deleted, and any later operation naming it is dropped -
including a time entry booked against it. Without the first part, a deletion
here plus any edit there would resurrect the object on every reconcile, for
ever. The second part is what makes the two machines agree: deleting a task
in this application has always discarded its hours, so a machine that
receives the deletion must discard them too. Re-homing them somewhere safe
was tried and rejected - it left the machine that did the deleting with
nothing and the machine that received it with the hours, permanently, and
divergence that reports nothing is worse than the loss it was avoiding.

So: work booked on the other machine and not yet sent, against a task deleted
here, is gone. That is a deliberate choice, not an oversight.
"""

# Fields an incoming operation is allowed to set. Anything else is ignored:
# the server stores operations without understanding them, so this is where a
# malformed or hostile field would otherwise reach the document.
TASK_FIELDS = frozenset((
    "task_name", "status", "start_date", "due_date", "today", "note",
    "recurring", "frequency", "userdefined_days", "priority", "last_started",
))
PROJECT_FIELDS = frozenset(("name", "status", "last_started"))
ENTRY_FIELDS = frozenset(("start_time", "end_time"))


class Report:
    """What happened, for the caller to log or show."""

    def __init__(self):
        self.applied = 0
        self.ignored = 0
        # Time entries discarded because the task they belong to had been
        # deleted. Counted separately from the rest of `ignored` because this
        # is the one kind of dropped operation that costs the user something.
        self.discarded_time = 0
        # Sessions this machine had left running that were closed because
        # work had since begun elsewhere: (entry_uid, end_time) pairs. The
        # caller is expected to report these back, or only this machine will
        # know they ended.
        self.auto_closed = []
        self.highest_seq = 0

    def absorb(self, other):
        """
        Folds a later pass's report into this one.

        Applying happens in several passes - what a snapshot brought, then
        what the log carried, then this machine's own unsent work - and the
        caller wants one account of all of them.
        """
        self.applied += other.applied
        self.ignored += other.ignored
        self.discarded_time += other.discarded_time
        self.auto_closed.extend(other.auto_closed)
        self.highest_seq = max(self.highest_seq, other.highest_seq)
        return self

    def __repr__(self):
        return ("<applied=%d ignored=%d discarded_time=%d auto_closed=%d "
                "highest_seq=%d>"
                % (self.applied, self.ignored, self.discarded_time,
                   len(self.auto_closed), self.highest_seq))


class _Index:
    """uid -> object lookups, kept current as operations are applied."""

    def __init__(self, document):
        self.document = document
        self.projects = {}
        self.tasks = {}
        self.task_parent = {}
        self.entries = {}
        self.entry_parent = {}
        for project in document.get("projects", []):
            if project.get("uid"):
                self.projects[project["uid"]] = project
            for task in project.get("tasks", []):
                if task.get("uid"):
                    self.tasks[task["uid"]] = task
                    self.task_parent[task["uid"]] = project
                for entry in task.get("time_entries", []):
                    if entry.get("uid"):
                        self.entries[entry["uid"]] = entry
                        self.entry_parent[entry["uid"]] = task

    def add_project(self, project):
        self.document.setdefault("projects", []).append(project)
        self.projects[project["uid"]] = project

    def add_task(self, task, project):
        project.setdefault("tasks", []).append(task)
        self.tasks[task["uid"]] = task
        self.task_parent[task["uid"]] = project

    def add_entry(self, entry, task):
        task.setdefault("time_entries", []).append(entry)
        self.entries[entry["uid"]] = entry
        self.entry_parent[entry["uid"]] = task

    def move_task(self, uid, project):
        task = self.tasks[uid]
        old = self.task_parent[uid]
        if old is project:
            return
        old["tasks"] = [t for t in old.get("tasks", []) if t.get("uid") != uid]
        project.setdefault("tasks", []).append(task)
        self.task_parent[uid] = project

    def move_entry(self, uid, task):
        entry = self.entries[uid]
        old = self.entry_parent[uid]
        if old is task:
            return
        old["time_entries"] = [e for e in old.get("time_entries", []) if e.get("uid") != uid]
        task.setdefault("time_entries", []).append(entry)
        self.entry_parent[uid] = task

    def drop_project(self, uid):
        project = self.projects.pop(uid, None)
        if project is None:
            return []
        self.document["projects"] = [p for p in self.document.get("projects", [])
                                     if p.get("uid") != uid]
        gone = []
        for task in project.get("tasks", []):
            gone.extend(self.drop_task_bookkeeping(task))
        return gone

    def drop_task_bookkeeping(self, task):
        uid = task.get("uid")
        self.tasks.pop(uid, None)
        self.task_parent.pop(uid, None)
        for entry in task.get("time_entries", []):
            self.entries.pop(entry.get("uid"), None)
            self.entry_parent.pop(entry.get("uid"), None)
        return [uid] if uid else []

    def drop_task(self, uid):
        task = self.tasks.get(uid)
        if task is None:
            return []
        parent = self.task_parent.get(uid)
        if parent is not None:
            parent["tasks"] = [t for t in parent.get("tasks", []) if t.get("uid") != uid]
        return self.drop_task_bookkeeping(task)

    def drop_entry(self, uid):
        entry = self.entries.pop(uid, None)
        if entry is None:
            return
        parent = self.entry_parent.pop(uid, None)
        if parent is not None:
            parent["time_entries"] = [e for e in parent.get("time_entries", [])
                                      if e.get("uid") != uid]


def _next_local_id(document):
    """
    Hands out the next integer id for a task arriving from elsewhere.

    These ids never travel. They are a local convenience - short handles for
    the interface and the MCP/REST/SOAP calls - and the same task is allowed
    to carry different ones on different machines.
    """
    nid = int(document.get("next_id", 1))
    document["next_id"] = nid + 1
    return nid


def _tombstones(document):
    return {t.get("uid") for t in document.get("_deleted", []) if t.get("uid")}


def _add_tombstone(document, uid, kind, when):
    for existing in document.setdefault("_deleted", []):
        if existing.get("uid") == uid:
            return
    document["_deleted"].append({"uid": uid, "kind": kind, "at": when})


def apply_ops(document, ops, on_conflict=None, now=None, unpushed=(), index=None):
    """
    Applies operations from the server to a document, in place.

    :param document: A schema-2 document. Modified.
    :param ops: Operations as the server returned them, each with 's' (the
                sequence number that decides order) and 'op'.
    :param now: A timestamp to date a tombstone that arrives without one -
                from a version that predates sending it. This module takes no
                clock of its own; an undated tombstone is swept the moment it
                is written, and the deletion it records can then be undone by
                any later edit. Passing nothing keeps the old behaviour.
    :param on_conflict: Optional callable, invoked as (kind, detail) whenever
                        something had to be decided rather than simply done:
                        'discarded_time' when a time entry went with a deleted
                        task, 'auto_closed' when a session left running here
                        was ended because work began elsewhere.
    :param unpushed: uids of time entries this machine has started and not yet
                     sent. Only _settle() reads them, and only to work out
                     which of two running sessions the log will end up
                     calling the later one - see the note there.
    :param index: An _Index of this document to work with, if the caller has
                  one already. Only reconcile() passes one: it applies twice
                  in a row to the same document, and building the lookups
                  again for the second pass was a tenth of a second wasted on
                  a large document, on the thread that draws the interface
                  (issue #647). The index stays current as operations are
                  applied, and _settle() moves nothing between objects, so for
                  a document whose uids are unique - which is every document
                  this app writes - the one the first pass leaves is the one
                  the second would build. With a uid repeated by hand the
                  index is approximate anyway, within one call as much as
                  across two.
    :return: A Report.
    """
    report = Report()
    # Where the log put each session that this batch starts. The wall clock
    # cannot answer that: it is naive local time on machines that are allowed
    # to disagree.
    placed = {}
    if index is None:
        index = _Index(document)
    dead = _tombstones(document)

    for op in sorted(ops, key=lambda o: int(o.get("s", 0))):
        seq = int(op.get("s", 0))
        report.highest_seq = max(report.highest_seq, seq)
        kind = op.get("op")
        uid = op.get("uid")
        when = op.get("ts") or op.get("start") or op.get("end") or now or ""

        # An operation naming something already deleted is dropped. The one
        # exception is below: it is about time entries, and losing tracked
        # time silently is the one outcome worth complicating this for.
        if uid in dead and kind not in ("entry.add", "entry.move"):
            report.ignored += 1
            continue

        handled = True

        if kind == "project.create":
            if uid not in index.projects:
                fields = op.get("f") or {}
                index.add_project({
                    "uid": uid,
                    "main_project_name": fields.get("name", ""),
                    "tasks": [],
                    "status": fields.get("status", "open"),
                    "last_started": fields.get("last_started"),
                })

        elif kind == "project.set":
            project = index.projects.get(uid)
            if project is None:
                handled = False
            else:
                for key, value in (op.get("f") or {}).items():
                    if key not in PROJECT_FIELDS:
                        continue
                    project["main_project_name" if key == "name" else key] = value

        elif kind == "project.delete":
            for task_uid in index.drop_project(uid):
                _add_tombstone(document, task_uid, "task", when)
                dead.add(task_uid)
            _add_tombstone(document, uid, "project", when)
            dead.add(uid)

        elif kind == "task.create":
            if uid not in index.tasks:
                project = index.projects.get(op.get("project"))
                if project is None:
                    handled = False
                else:
                    fields = {k: v for k, v in (op.get("f") or {}).items() if k in TASK_FIELDS}
                    task = {
                        "uid": uid,
                        "id": _next_local_id(document),
                        "task_name": "",
                        "time_entries": [],
                        "status": "open",
                        "start_date": None,
                        "due_date": None,
                        "today": False,
                        "note": "",
                        "recurring": False,
                        "frequency": "daily",
                        "userdefined_days": 1,
                        "priority": 0,
                        "last_started": None,
                    }
                    task.update(fields)
                    index.add_task(task, project)

        elif kind == "task.set":
            task = index.tasks.get(uid)
            if task is None:
                handled = False
            else:
                for key, value in (op.get("f") or {}).items():
                    if key in TASK_FIELDS:
                        task[key] = value

        elif kind == "task.move":
            task = index.tasks.get(uid)
            project = index.projects.get(op.get("project"))
            if task is None or project is None:
                handled = False
            else:
                index.move_task(uid, project)

        elif kind == "task.delete":
            index.drop_task(uid)
            _add_tombstone(document, uid, "task", when)
            dead.add(uid)

        elif kind in ("entry.add", "entry.move"):
            target_uid = op.get("task")
            task = index.tasks.get(target_uid)
            if task is None or target_uid in dead:
                # The task this time belongs to is gone here - deleted on this
                # machine, or never created because its project was. The entry
                # goes with it, which is what deleting a task has always done
                # locally, and is the only answer that leaves both machines
                # holding the same document: the one that did the deleting
                # discarded these hours the moment the user asked it to, and
                # it has no way to get them back.
                index.drop_entry(uid)
                report.discarded_time += 1
                if on_conflict:
                    on_conflict('discarded_time',
                                {'entry': uid, 'task': target_uid})
                handled = False
            elif kind == "entry.add":
                # Recorded whether or not the entry is new: a machine's own
                # operation comes back to it carrying the sequence number the
                # server gave it, and that is the one moment this machine
                # learns where its own session sits in the order.
                placed.setdefault(uid, seq)
                if uid in index.entries:
                    index.move_entry(uid, task)
                else:
                    entry = {"uid": uid, "start_time": op.get("start")}
                    if op.get("end"):
                        entry["end_time"] = op["end"]
                    index.add_entry(entry, task)
            else:
                if uid in index.entries:
                    index.move_entry(uid, task)
                else:
                    handled = False

        elif kind == "entry.close":
            entry = index.entries.get(uid)
            if entry is None:
                handled = False
            else:
                end = op.get("end")
                start = entry.get("start_time")
                # Never before it began: durations are these two subtracted,
                # and a negative one does not announce itself, it just makes
                # the numbers wrong. Clocks on the two machines are allowed
                # to disagree, so this really can happen.
                if end and start and end < start:
                    end = start
                if end:
                    entry["end_time"] = end

        elif kind == "entry.set":
            entry = index.entries.get(uid)
            if entry is None:
                handled = False
            else:
                for key, value in (op.get("f") or {}).items():
                    if key in ENTRY_FIELDS:
                        entry[key] = value
                start, end = entry.get("start_time"), entry.get("end_time")
                if start and end and end < start:
                    entry["end_time"] = start

        elif kind == "entry.delete":
            index.drop_entry(uid)

        else:
            handled = False

        if handled:
            report.applied += 1
        else:
            report.ignored += 1

    _settle(document, report, on_conflict, placed, set(unpushed))
    return report


def reconcile(document, incoming, local=None, on_conflict=None, now=None):
    """
    One merge: what came from elsewhere, then this machine's own unsent work.

    WHY THE SECOND PASS EXISTS
    --------------------------
    Local changes are written into the document the moment they are made -
    the app cannot wait for a server to agree before showing the user their
    own edit. But the server decides the order, and it puts everything this
    machine sends AFTER everything already in the log. So a value set here
    and not yet acknowledged has to end up on top of an incoming change to
    the same field, even though it was applied to the document first.

    Without the second pass this machine keeps the incoming value while the
    other machine, replaying both in the server's order, keeps ours - and the
    two never notice they disagree. Two identical files that quietly stopped
    being identical is the worst outcome this design has to avoid, worse than
    an error, because nothing reports it.

    Replaying is safe because every operation here is written to be repeatable
    - a create for something that exists does nothing, a set writes the same
    value again - so an operation the document already reflects costs nothing.

    :param document: The document to bring up to date. Modified.
    :param incoming: Operations from the server, each carrying its sequence.
    :param local: This machine's queued operations, carrying the 'lc' they
                  were queued under. They are ordered by that alone: the
                  server appends a batch in the order it was sent, so 'lc'
                  order is already the order the server will give them.
    :return: A Report covering both passes.
    """
    # Which running sessions this machine has started and not yet sent. The
    # server appends what it is sent, so these will land after everything in
    # the log - which is what decides, when two sessions are running at once,
    # that one of them is the later. Only reconcile() can know it: apply_ops
    # sees the log, not the queue.
    unpushed = {op.get('uid') for op in (local or [])
                if op.get('op') == 'entry.add' and op.get('uid')}

    # One index for both passes - see apply_ops().
    index = _Index(document)
    report = apply_ops(document, incoming, on_conflict=on_conflict, now=now,
                       unpushed=unpushed, index=index)
    if not local:
        return report

    floor = report.highest_seq
    replay = []
    for position, op in enumerate(sorted(local, key=lambda o: int(o.get('lc', 0))), 1):
        op = dict(op)
        op['s'] = floor + position
        replay.append(op)

    second = apply_ops(document, replay, on_conflict=on_conflict, now=now,
                       unpushed=unpushed, index=index)
    return report.absorb(second)


def adopt_snapshot(document, snapshot, on_conflict=None, now=None):
    """
    Folds a document the server holds into this machine's own.

    The server keeps every operation ever made, so a machine joining late
    would otherwise replay all of them. Instead the server may hold a
    snapshot - the document as it stood at one sequence number - and the
    newcomer takes that and then only the tail.

    WHY THIS IS THE SAME MACHINERY AS EVERYTHING ELSE
    -------------------------------------------------
    A snapshot arrives as a document, not as operations, and the obvious
    thing would be to install it over the top. It is not installed. It is
    turned back into the operations that would build it - seed_operations(),
    the same function that offers this machine's document to an empty server
    - and those go through apply_ops like anything else.

    That keeps one set of merge rules rather than two. It also decides the
    question the other approach would raise: what happens to something this
    machine has that the snapshot does not. Replacing the document would
    delete it; folding operations in keeps it, which is the same answer two
    machines meeting for the first time already get. Nothing this machine has
    can be lost by catching up.

    The cost is on the other side, and it is worth stating plainly: an object
    deleted so long ago that the deletion has aged out of the snapshot's
    tombstones will come back on a machine that still has it. That machine
    has to have been out of contact for longer than the tombstone retention
    (TOMBSTONE_RETENTION_DAYS, ninety days) for it to happen, and today - with
    the whole log still there to replay - it would not. The user sees a task
    they deleted reappear, which is annoying and visible, rather than two
    documents that quietly stopped agreeing.

    The sequence numbers handed to the operations here are positions within
    this call and nothing more: apply_ops sorts by them and keeps no memory
    of them between calls, so what orders the snapshot before the tail is
    that it is applied first, not the numbers it was given. For the same
    reason the report's highest_seq is cleared - it would otherwise look like
    a cursor, and it is not one.

    :param document: This machine's document. Modified.
    :param snapshot: The document the server returned.
    :return: A Report covering the fold.
    """
    ops = seed_operations(snapshot or {})
    for position, op in enumerate(ops, 1):
        op['s'] = position
    report = apply_ops(document, ops, on_conflict=on_conflict, now=now)
    report.highest_seq = 0
    return report


def seed_operations(document):
    """
    Describes an existing document as the operations that would build it.

    Used by whichever machine reaches an empty server first, and again by any
    machine that has to re-introduce itself - after synchronisation was
    switched off for a while, say. Everything in between is incremental; this
    is the only time the whole document is sent, and it goes as operations
    rather than as a file so the server never has to understand the format.

    Each object is described twice: created, then set. The create is what an
    unfamiliar machine needs, and it does nothing on one that already has the
    object - which is precisely the case this has to work for. Without the
    set, a machine re-introducing itself would announce objects the others
    already know and silently fail to pass on everything that changed about
    them while it was not talking.

    The order matters and is the same order the app itself would have
    produced: a project before its tasks, a task before its time.
    """
    ops = []
    for project in document.get("projects", []):
        if not project.get("uid"):
            continue
        fields = {'name': project.get("main_project_name", ""),
                  'status': project.get("status", "open"),
                  'last_started': project.get("last_started")}
        ops.append({'op': 'project.create', 'uid': project["uid"], 'f': fields})
        ops.append({'op': 'project.set', 'uid': project["uid"], 'f': fields})
        for task in project.get("tasks", []):
            if not task.get("uid"):
                continue
            fields = {k: task.get(k) for k in sorted(TASK_FIELDS) if k in task}
            ops.append({'op': 'task.create', 'uid': task["uid"],
                        'project': project["uid"], 'f': fields})
            ops.append({'op': 'task.set', 'uid': task["uid"], 'f': fields})
            # Where it sits now, in case it was moved while out of contact.
            ops.append({'op': 'task.move', 'uid': task["uid"],
                        'project': project["uid"]})
            for entry in task.get("time_entries", []):
                if not entry.get("uid") or not entry.get("start_time"):
                    continue
                ops.append({'op': 'entry.add', 'uid': entry["uid"],
                            'task': task["uid"], 'start': entry["start_time"]})
                times = {'start_time': entry["start_time"]}
                if entry.get("end_time"):
                    times['end_time'] = entry["end_time"]
                ops.append({'op': 'entry.set', 'uid': entry["uid"], 'f': times})

    # Deletions travel too, or a machine that seeds from a document still
    # carrying tombstones would hand the others no way to know those objects
    # are meant to stay gone.
    for stone in document.get("_deleted", []):
        kind = stone.get("kind")
        if kind in ("project", "task", "entry") and stone.get("uid"):
            ops.append({'op': kind + '.delete', 'uid': stone["uid"],
                        'ts': stone.get("at")})
    return ops


def _running_session_order(entry, placed, unpushed):
    """
    Where a running session sits in the order the server will settle on.

    The clock cannot answer this. start_time is naive local time on two
    machines that are allowed to disagree by minutes - a laptop woken from
    sleep with no NTP is enough - and sorting by it closed whichever session
    happened to carry the smaller number, which is not the same thing as
    whichever started first. The server's sequence numbers do carry the true
    order, and both machines compute the same answer from them.

    Three cases, in the order they are asked:

    Still in this machine's outgoing queue. The server appends what it is
    sent, so this one will land after everything already in the log: it is
    the later session, and the one that keeps running.

    Placed by this batch. The sequence number says exactly where.

    Neither. It reached the log before this batch - which is how a machine
    sees its own session once the push that carried it has been acknowledged
    - so it comes before anything this batch brought. Two of those cannot be
    told apart here, and fall back to the clock; both are already in the log,
    so neither is the newly started one this is really about.

    :return: A sort key. Earliest first.
    """
    uid = entry.get("uid")
    if uid in unpushed:
        return (2, 0, entry.get("start_time") or "")
    if uid in placed:
        return (1, placed[uid], "")
    return (0, 0, entry.get("start_time") or "")


def _settle(document, report, on_conflict=None, placed=None, unpushed=frozenset()):
    """
    Puts the document back into a shape the rest of the app relies on.

    Two invariants that applying operations can break, and that nothing else
    would notice until much later:

    The id counter must stay above every id in use, or the next task created
    here reuses one - and nothing anywhere checks for that.

    At most one time entry may be open. A running session is recognised as
    "the entry with no end_time"; two of them and the app stops the wrong
    one, leaving the other running for ever. Whichever the log places earlier
    is closed at the later one's start, so no stretch of time is counted
    twice. This is also what the user asked for in so many words: starting a
    task on the second machine should end the one still running on the first.
    Which of them is "earlier" is decided by the order the server settled on
    and not by the timestamps - see _running_session_order().

    And an open entry must be the LAST one in its task. Three places in the
    application - stopping work, showing what is running, and the per-task
    report - all recognise a running session as the final element of the
    list rather than by searching for one. An entry finished on the other
    machine can arrive after a session started here and is simply appended,
    which pushes the open one out of last place: the session then cannot be
    stopped, does not appear as running, and its hours are never counted.
    """
    highest = 0
    open_entries = []
    for project in document.get("projects", []):
        for task in project.get("tasks", []):
            try:
                highest = max(highest, int(task.get("id")))
            except (TypeError, ValueError):
                pass
            for entry in task.get("time_entries", []):
                if "end_time" not in entry and entry.get("start_time"):
                    open_entries.append(entry)

    if int(document.get("next_id", 1)) <= highest:
        document["next_id"] = highest + 1

    if len(open_entries) > 1:
        placed = placed or {}
        open_entries.sort(key=lambda e: _running_session_order(e, placed, unpushed))
        for earlier, later in zip(open_entries, open_entries[1:]):
            end = later.get("start_time")
            start = earlier.get("start_time")
            # Never before it began - the same rule entry.close applies, and
            # for the same reason: durations are these two subtracted, and a
            # negative one does not announce itself. It matters more here
            # than it used to. Sorting by the clock could not produce one;
            # sorting by the log can, because the session the log calls later
            # may carry the smaller timestamp. That is the disagreement this
            # ordering exists to ignore, and closing at its own start is the
            # honest answer when the two clocks cannot say how long it ran.
            if end and start and end < start:
                end = start
            earlier["end_time"] = end
            report.auto_closed.append((earlier.get("uid"), end))
            if on_conflict:
                on_conflict('auto_closed', {'entry': earlier.get("uid"), 'end': end})

    for project in document.get("projects", []):
        for task in project.get("tasks", []):
            entries = task.get("time_entries")
            if not entries or "end_time" not in entries[-1]:
                continue
            for position, entry in enumerate(entries):
                if "end_time" not in entry:
                    entries.append(entries.pop(position))
                    break
