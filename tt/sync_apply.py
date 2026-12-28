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
        # Only join_server() sets these: how many objects of this document
        # are not what they were, because the server's version was taken, and
        # which time entries make up discarded_time.
        self.replaced = 0
        self.lost = set()
        # Contested time entries that ended here and not in the log: their
        # uids. To be reported like the ones above.
        self.kept_ends = []
        # When a session ended, as the operations have it: {uid: end}. Also of
        # those that went with their task afterwards.
        self.ends = {}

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
        self.kept_ends.extend(other.kept_ends)
        self.ends.update(other.ends)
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


def apply_ops(document, ops, on_conflict=None, now=None, unpushed=(), index=None,
              spare=False, contested=()):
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
    :param spare: Leave a time entry where it is when the task it is to go to
                  is gone, instead of dropping it, and running sessions as
                  they are. For operations the document has been through
                  already - see _catch_up(), which decides neither.
    :param contested: uids of objects this machine offered as new although
                      another had been quicker, as when two fill an empty
                      account at the same time. The log knows them from the
                      other's operation, so its values are taken here too.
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
    contested = set(contested)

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

        if uid in contested and kind in ("project.create", "task.create", "entry.add"):
            contested.discard(uid)          # only the first counts
            if _as_the_log_has_it(index, op):
                report.kept_ends.append(uid)
            if kind == "entry.add" and op.get("task") in dead and uid in index.entries:
                # The task is gone because this machine made something else of
                # it. Where it put the entry follows, in its own operations.
                report.applied += 1
                continue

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
            if spare and (task is None or target_uid in dead):
                handled = False
            elif task is None or target_uid in dead:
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
                        entry["end_time"] = report.ends[uid] = op["end"]
                    index.add_entry(entry, task)
            else:
                if uid in index.entries:
                    index.move_entry(uid, task)
                else:
                    handled = False

        elif kind == "entry.close":
            entry = index.entries.get(uid)
            if uid in report.kept_ends:
                report.kept_ends.remove(uid)    # the log has one after all
            if op.get("end"):
                report.ends[uid] = op["end"]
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
                if "end_time" in (op.get("f") or {}):
                    report.ends[uid] = entry["end_time"]

        elif kind == "entry.delete":
            index.drop_entry(uid)

        else:
            handled = False

        if handled:
            report.applied += 1
        else:
            report.ignored += 1

    if not spare:
        _settle(document, report, on_conflict, placed, set(unpushed))
    return report


def _as_the_log_has_it(index, op):
    """
    Gives an object that is here already what the operation creating it says.

    Except that a session which ended here and not there stays ended.

    :return: Whether that was the case; the others have to be told.
    """
    uid = op.get("uid")
    fields = op.get("f") or {}
    if uid in index.projects:
        index.projects[uid].update({
            "main_project_name" if k == "name" else k: v
            for k, v in fields.items() if k in PROJECT_FIELDS})
    elif uid in index.tasks:
        index.tasks[uid].update({k: v for k, v in fields.items() if k in TASK_FIELDS})
        if op.get("project") in index.projects:
            index.move_task(uid, index.projects[op["project"]])
    elif uid in index.entries:
        entry = index.entries[uid]
        entry["start_time"] = op.get("start")
        if op.get("end"):
            entry["end_time"] = op["end"]
        return bool(entry.get("end_time")) and not op.get("end")
    return False


def reconcile(document, incoming, local=None, on_conflict=None, now=None, contested=()):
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
    :param contested: See apply_ops(). Only for what is incoming.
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
                       unpushed=unpushed, index=index, contested=contested)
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


def seed_operations(document, only_new=False):
    """
    Describes an existing document as the operations that would build it.

    All of it is sent only by whichever machine reaches an empty server first.
    One that finds something there sends what join_server() picks out of this,
    and adopt_snapshot() takes a server's document apart with it. It goes as
    operations rather than as a file so the server never has to understand
    the format.

    Each object is described twice: created, then set. The create is what an
    unfamiliar machine needs, and it does nothing on one that already has the
    object; the set is what a snapshot needs to bring such an object up to
    date.

    :param only_new: Leave the second out, for objects that are offered to the
                     server because it does not know them. Should another
                     machine be sending the same ones at this moment, its
                     values stay (issue #720). A time entry carries its end
                     from the start then: were the two sent apart, a machine
                     that fetches in between would see a session in progress.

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
        if not only_new:
            ops.append({'op': 'project.set', 'uid': project["uid"], 'f': fields})
        for task in project.get("tasks", []):
            if not task.get("uid"):
                continue
            fields = {k: task.get(k) for k in sorted(TASK_FIELDS) if k in task}
            ops.append({'op': 'task.create', 'uid': task["uid"],
                        'project': project["uid"], 'f': fields})
            if not only_new:
                ops.append({'op': 'task.set', 'uid': task["uid"], 'f': fields})
                # Where it sits now, in case it was moved while out of contact.
                ops.append({'op': 'task.move', 'uid': task["uid"],
                            'project': project["uid"]})
            for entry in task.get("time_entries", []):
                if not entry.get("uid") or not entry.get("start_time"):
                    continue
                add = {'op': 'entry.add', 'uid': entry["uid"],
                       'task': task["uid"], 'start': entry["start_time"]}
                ops.append(add)
                if only_new:
                    if entry.get("end_time"):
                        add['end'] = entry["end_time"]
                    continue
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


# ---------------------------------------------------------------------------
# Joining: a document that was built up without the server meets the log.
# ---------------------------------------------------------------------------

def server_document(snapshots, ops, now=None):
    """
    The document as the server's log describes it, from its beginning.

    :param snapshots: The snapshot documents to start from, usually none or
                      one, oldest first.
    :param ops: Every operation after that, with its sequence number.
    :return: (the document, uids of the time entries deleted on the way, the
             Report). Time entries leave no tombstone, so their deletion can
             only be learned from the operations.
    """
    document = {"projects": [], "next_id": 1, "_deleted": []}
    report = Report()
    for snapshot in snapshots:
        report.absorb(adopt_snapshot(document, snapshot, now=now))
    report.absorb(apply_ops(document, ops, now=now))
    gone = {op.get("uid") for op in ops if op.get("op") == "entry.delete"}
    return document, gone, report


def join_server(document, server, gone=(), changed=None, pending=(), unseen=None,
                ends=None, now=None):
    """
    Brings a document together with the server's, where they were not kept in
    step: a first sign-in, an older copy of data.json, or synchronisation
    switched on again (issue #720).

    WHY THIS IS NOT THE ORDINARY MERGE
    ----------------------------------
    A document is a state, not a list of changes. A value in it that differs
    from the server's may be an edit made here, or simply old, and nothing in
    the document says which. Sending it, as this app used to, makes the server
    place it last, and an old value then replaces a newer one on every
    machine.

    So what the server knows, the server decides. Offered to it is only what
    cannot be old:

    - projects, tasks and time entries it has never heard of,
    - deletions, which are recorded as such,
    - the end of a time entry it still has running,
    - and the fields known to have been changed here: those listed in
      `changed`, and those named by operations still queued.

    WHAT BECOMES OF THE QUEUE
    -------------------------
    The operations returned take its place; none of it is sent as well. The
    two would have to be sent in some order, and none is right: a deletion
    queued before a task was moved out takes the task along, a move queued
    before it was moved back wins over a comparison that saw no difference. So
    the queue only says what was changed, the document says to what, and the
    result is described once, in an order that loses nothing: sessions that
    ended, what is new, what else changed or moved, and deletions last.

    And it is applied here to exactly what the server holds, the way every
    other machine will apply it. That is what makes them agree.

    :param document: This machine's document. Modified.
    :param server: The server's, from server_document(). Not modified.
    :param gone: Time entries known to have been deleted.
    :param changed: {uid: names of the fields changed here}, or None. 'project'
                    and 'task' stand for having been moved, 'new' for the
                    whole object.
    :param pending: Operations still queued here.
    :param unseen: Time entries added elsewhere that this document has never
                   held. None if that is not known: then every one that goes
                   with a deletion made here is reported.
    :param ends: {uid: when it ended} from server_document()'s report. For
                 sessions the server no longer has, because their task was
                 deleted, but this document has elsewhere and still running.
    :return: (operations to offer, a Report). The report's `replaced` counts
             the objects that no longer are what they were in this document.
    """
    changed = {uid: set(names) for uid, names in (changed or {}).items()}
    pending = sorted(pending, key=lambda op: int(op.get("lc", 0)))
    before = _picture(document)
    known = _Index(server)
    _catch_up(document, known, pending, changed, now)
    ours = _picture(document)
    for op in pending:
        changed.setdefault(op.get("uid"), set()).update(_names_of(op))

    dead = _tombstones(server) | set(gone)
    for uid, entry in _Index(document).entries.items():
        if uid not in known.entries and "end_time" not in entry and (ends or {}).get(uid):
            entry["end_time"] = max(ends[uid], entry.get("start_time") or "")
    _end_older_session(document, known)
    offers = _only_here(document, known, dead, changed)
    # Time entries leave no tombstone, so only the queue knows of these.
    offers += [{'op': 'entry.delete', 'uid': op["uid"]} for op in pending
               if op.get("op") == "entry.delete" and op.get("uid") in known.entries]

    _take_over(document, server, dead)
    replay = [dict(op, lc=number) for number, op in enumerate(offers, 1)]
    report = reconcile(document, [], replay, now=now)
    report.highest_seq = 0

    after = _picture(document)
    report.replaced = sum(1 for uid, was in before.items() if after.get(uid) != was)
    # Time that was there and is nowhere now, because the task it was on was
    # deleted on one side while the other still worked with it. Not what went
    # with a task the user deleted knowing of it.
    deleted = {op.get("uid") for op in pending if op.get("op", "").endswith(".delete")}
    lost = {uid for uid in known.entries
            if uid not in after and uid not in deleted
            and (unseen is None or uid in ours or uid in unseen)}
    # Queued, but the document never had the task and the server no longer has.
    lost |= {op.get("uid") for op in pending
             if op.get("op") == "entry.add" and op.get("task") in dead - deleted
             and op.get("uid") not in after and op.get("uid") not in deleted}
    lost |= {uid for uid, names in changed.items()
             if "new" in names and uid not in known.entries and uid not in after
             and ours.get(uid, ("",))[0] == "entry"}
    report.lost = lost
    report.discarded_time = len(lost)
    return offers, report


def _names_of(op):
    """What an operation changes, in the words of join_server()'s `changed`."""
    kind = op.get("op") or ""
    if kind in ("project.create", "task.create", "entry.add"):
        return ("new",)
    if kind == "task.move":
        return ("project",)
    if kind == "entry.move":
        return ("task",)
    if kind == "entry.close":
        return ("end_time",)
    return tuple(op.get("f") or ())


def _borrow(document, index, known, buried, op):
    """
    Adds what a queued operation is about, if only the server has it.

    :param index: Of the document.
    :param known: Of the server's.
    :param buried: What was deleted in the document.
    """
    def project(uid):
        if uid in known.projects and uid not in index.projects and uid not in buried:
            index.add_project(dict(known.projects[uid], tasks=[]))
        return index.projects.get(uid)

    def task(uid):
        if uid in known.tasks and uid not in index.tasks and uid not in buried:
            parent = project(known.task_parent[uid].get("uid"))
            if parent is not None:
                index.add_task(dict(known.tasks[uid], id=_next_local_id(document),
                                    time_entries=[]), parent)
        return index.tasks.get(uid)

    def entry(uid):
        if uid in known.entries and uid not in index.entries:
            parent = task(known.entry_parent[uid].get("uid"))
            if parent is not None:
                index.add_entry(dict(known.entries[uid]), parent)

    project(op.get("project"))
    task(op.get("task"))
    kind = op.get("op") or ""
    if kind in ("project.set", "task.set", "task.move", "entry.set",
                "entry.move", "entry.close"):
        {"project": project, "task": task, "entry": entry}[kind.split(".")[0]](op.get("uid"))


def _catch_up(document, known, pending, changed, now):
    """
    Makes sure the document shows what is queued.

    It normally does: a change is written into the document first. But an older
    data.json may have been put back since, and what was done after it is then
    only in the queue. Where the document is known to be the newer of the two,
    because something was changed again while nothing was queued, it stays.

    That older file may not even have the task that was worked on. The server
    does, so it is taken from there: an operation that finds nothing to apply
    to would be gone, and with it the hours it stands for.
    """
    index, buried = _Index(document), _tombstones(document)
    ops = []
    for op in pending:
        uid, kind = op.get("uid"), op.get("op")
        names = changed.get(uid, ())
        if "new" in names or (kind == "entry.add" and uid in index.entries):
            continue
        if kind in ("task.move", "entry.move", "entry.close"):
            if _names_of(op)[0] in names:
                continue
        elif op.get("f") and not kind.endswith(".create"):
            op = dict(op, f={k: v for k, v in op["f"].items() if k not in names})
        _borrow(document, index, known, buried, op)
        ops.append(dict(op, s=len(ops) + 1))
    if ops:
        apply_ops(document, ops, now=now, index=index, spare=True,
                  unpushed={op["uid"] for op in ops if op["op"] == "entry.add"})


def _picture(document):
    """
    {uid: what the user would notice a change of}. Without last_started,
    which differs in every older copy and was never typed by anyone.
    """
    out = {}
    for project in document.get("projects", []):
        out[project.get("uid")] = ("project", project.get("main_project_name"),
                                   project.get("status"))
        for task in project.get("tasks", []):
            out[task.get("uid")] = ("task", project.get("uid")) + tuple(
                task.get(k) for k in sorted(TASK_FIELDS - {"last_started"}))
            for entry in task.get("time_entries", []):
                out[entry.get("uid")] = ("entry", task.get("uid"),
                                         entry.get("start_time"), entry.get("end_time"))
    out.pop(None, None)
    return out


def _end_older_session(document, known):
    """
    Ends a session left running here if one was started elsewhere after it.

    Offered as it is, it would come last in the log and end the other one -
    the one somebody is working in - at a moment before that began. There is
    no sequence number for it yet, so the clock has to decide.
    """
    ours = _Index(document).entries
    running = [e["start_time"] for uid, e in known.entries.items()
               if e.get("start_time") and "end_time" not in e
               and "end_time" not in ours.get(uid, {})]
    # And one started here later, if it is only in the queue and the document
    # is an older one.
    running += [e["start_time"] for uid, e in ours.items()
                if uid not in known.entries
                and e.get("start_time") and "end_time" not in e]
    if not running:
        return
    latest = max(running)
    for uid, entry in ours.items():
        if (uid not in known.entries and "end_time" not in entry
                and entry.get("start_time") and entry["start_time"] < latest):
            entry["end_time"] = latest


def _only_here(document, known, dead, changed):
    """
    What join_server() offers, in the order it has to be sent: when sessions
    ended, what is new, what else was changed or moved, what was deleted.

    The ends first, because it may take several exchanges. A machine that got
    to see a session started later, and not yet that the one before it had
    ended, would end that itself, hours too late - and say so to all others.
    """
    here = _Index(document)
    server_uids = set(known.projects) | set(known.tasks) | set(known.entries)

    created, deleted, lost = [], [], set()
    for op in seed_operations(document, only_new=True):
        uid = op["uid"]
        if op["op"].endswith(".delete"):
            if uid not in dead:
                deleted.append(op)
            continue
        if uid in dead:
            lost.add(uid)
            continue
        if uid in server_uids:
            continue
        inside = op.get("project") or op.get("task")
        if inside in dead or inside in lost:
            # What holds it was deleted elsewhere, and a deletion takes
            # along what is inside.
            lost.add(uid)
        if uid not in lost:
            created.append(op)

    def stays(uid):
        return uid not in dead and uid not in lost

    # Whatever a deletion made here would take along on the server although it
    # lives on in this document, in another place: moved out first. Turning a
    # task into a project does exactly that, and its hours would be lost.
    going = {op["uid"] for op in deleted}
    ended, changes = [], []
    for uid in known.projects:
        project = here.projects.get(uid)
        if project is None:
            continue
        fields = {k: project.get("main_project_name" if k == "name" else k)
                  for k in changed.get(uid, ()) if k in PROJECT_FIELDS}
        if fields:
            changes.append({'op': 'project.set', 'uid': uid, 'f': fields})
    for uid, parent in known.task_parent.items():
        task = here.tasks.get(uid)
        if task is None:
            continue
        names = changed.get(uid, ())
        fields = {k: task.get(k) for k in sorted(names) if k in TASK_FIELDS}
        if fields:
            changes.append({'op': 'task.set', 'uid': uid, 'f': fields})
        target = here.task_parent[uid].get("uid")
        if (target != parent.get("uid") and stays(target)
                and ("project" in names or parent.get("uid") in going)):
            changes.append({'op': 'task.move', 'uid': uid, 'project': target})
    moved = {op["uid"] for op in changes if op["op"] == "task.move"}
    for uid, parent in known.entry_parent.items():
        entry = here.entries.get(uid)
        if entry is None:
            continue
        holder = parent.get("uid")
        taken = holder in going or (
            holder not in moved
            and known.task_parent[holder].get("uid") in going)
        target = here.entry_parent[uid].get("uid")
        if (target != holder and stays(target)
                and ("task" in changed.get(uid, ()) or taken)):
            changes.append({'op': 'entry.move', 'uid': uid, 'task': target})
        theirs = known.entries[uid]
        fields = {k: entry[k] for k in ("start_time",)
                  if k in changed.get(uid, ()) and entry.get(k)}
        if fields:
            ended.append({'op': 'entry.set', 'uid': uid, 'f': fields})
        end = entry.get("end_time")
        if end and end != theirs.get("end_time") and (
                not theirs.get("end_time") or "end_time" in changed.get(uid, ())):
            ended.append({'op': 'entry.close', 'uid': uid, 'end': end})
    return ended + created + changes + deleted


def _take_over(document, server, dead):
    """
    Makes everything the server knows look here as it does there.

    What it does not know stays as it is. The short task ids stay too: they
    belong to this machine and never travel.
    """
    index = _Index(document)
    alive = _Index(server)
    # What was deleted here and not there is offered, and marked again when
    # that is replayed. Until then the marks would make this machine ignore
    # operations that all the others, who do not have them, carry out.
    document["_deleted"] = [t for t in document.get("_deleted", [])
                            if t.get("uid") in dead]

    for uid, theirs in alive.projects.items():
        ours = index.projects.get(uid)
        if ours is None:
            ours = {"uid": uid, "main_project_name": "", "tasks": []}
            index.add_project(ours)
        ours.update({k: v for k, v in theirs.items() if k not in ("uid", "tasks")})

    for uid, theirs in alive.tasks.items():
        project = index.projects[alive.task_parent[uid]["uid"]]
        ours = index.tasks.get(uid)
        if ours is None:
            ours = {"uid": uid, "id": _next_local_id(document), "time_entries": []}
            index.add_task(ours, project)
        else:
            index.move_task(uid, project)
        ours.update({k: v for k, v in theirs.items()
                     if k not in ("uid", "id", "time_entries")})

    for uid, theirs in alive.entries.items():
        task = index.tasks[alive.entry_parent[uid]["uid"]]
        ours = index.entries.get(uid)
        if ours is None:
            index.add_entry(dict(theirs), task)
            continue
        index.move_entry(uid, task)
        for key in ENTRY_FIELDS:
            if key in theirs:
                ours[key] = theirs[key]
            else:
                ours.pop(key, None)

    # Last, now that whatever lives on has been moved out of them.
    stones = {t.get("uid"): t for t in server.get("_deleted", [])}
    for uid in dead:
        when = (stones.get(uid) or {}).get("at") or ""
        if uid in index.projects:
            for task_uid in index.drop_project(uid):
                _add_tombstone(document, task_uid, "task", when)
        elif uid in index.tasks:
            index.drop_task(uid)
        elif uid in index.entries:
            index.drop_entry(uid)
    noted = _tombstones(document)
    document.setdefault("_deleted", []).extend(
        dict(t) for uid, t in stones.items() if uid and uid not in noted)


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
