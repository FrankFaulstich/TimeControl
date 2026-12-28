import unittest
import unittest.mock
import email
import io
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, date

# Add parent directory to path to import modules from root
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from tt.TimeTracker import TimeTracker
from i18n import _

# The temporary file path for tests
TEST_FILE_PATH = 'test_data.json'


# Every report ends in TimeTracker._copy_to_clipboard(), which puts the text
# on the system clipboard and says so. The application should; a test run
# should not - each report test replaced whatever the developer had copied
# last. While this module runs, the step is a stand-in that only records what
# it was given (_CLIPBOARD), so a new report test is covered without anyone
# having to remember it. The tests whose subject is the step itself call the
# real one (_COPY_TO_CLIPBOARD) with pyperclip mocked, and
# TestReportsLeaveTheClipboardAlone is the guard.
#
# In setUpModule rather than at import, so the stand-in is gone again before
# the other test modules run.
_COPY_TO_CLIPBOARD = TimeTracker._copy_to_clipboard
_CLIPBOARD_PATCH = unittest.mock.patch.object(TimeTracker, '_copy_to_clipboard', autospec=True)
_CLIPBOARD = None


def setUpModule():
    global _CLIPBOARD
    _CLIPBOARD = _CLIPBOARD_PATCH.start()


def tearDownModule():
    _CLIPBOARD_PATCH.stop()


class TestTimeTracker(unittest.TestCase):
    """Unit tests for the TimeTracker class."""

    def setUp(self):
        """Runs before each test to create a clean TimeTracker instance."""
        self.tracker = TimeTracker(file_path=TEST_FILE_PATH)
        # Ensure the file does not exist before the test
        if os.path.exists(TEST_FILE_PATH):
            os.remove(TEST_FILE_PATH)
            if os.path.exists(TEST_FILE_PATH + ".lock"):
                os.remove(TEST_FILE_PATH + ".lock")
        self.tracker = TimeTracker(file_path=TEST_FILE_PATH)
        
    def tearDown(self):
        """Runs after each test to delete the temporary file."""
        if os.path.exists(TEST_FILE_PATH):
            os.remove(TEST_FILE_PATH)
            if os.path.exists(TEST_FILE_PATH + ".lock"):
                os.remove(TEST_FILE_PATH + ".lock")

    # --- Helper Method Tests (Private Methods) ---

    def test_get_project_helper(self):
        """Tests the _get_project helper method."""
        self.tracker.add_main_project("Helper Main")
        
        # Test finding existing project
        project = self.tracker._get_project("Helper Main")
        self.assertIsNotNone(project)
        self.assertEqual(project["main_project_name"], "Helper Main")
        
        # Test finding non-existent project
        self.assertIsNone(self.tracker._get_project("Non Existent"))

    def test_get_task_helper(self):
        """Tests the _get_task helper method."""
        self.tracker.add_main_project("Helper Main")
        self.tracker.add_task("Helper Main", "Helper Sub")
        task_id = self.tracker.list_tasks("Helper Main")[0]["id"]
        
        # Test finding existing sub-project
        task = self.tracker._get_task("Helper Main", "Helper Sub")
        self.assertIsNotNone(task)
        self.assertEqual(task["task_name"], "Helper Sub")
        self.assertEqual(task["id"], task_id)

        # Test finding by ID
        task_by_id = self.tracker._get_task("Helper Main", task_id=task_id)
        self.assertIsNotNone(task_by_id)
        self.assertEqual(task_by_id["task_name"], "Helper Sub")
        
        # Test finding non-existent sub-project in existing main
        self.assertIsNone(self.tracker._get_task("Helper Main", "Non Existent"))
        
        # Test finding sub-project in non-existent main
        self.assertIsNone(self.tracker._get_task("Non Existent Main", "Helper Sub"))

    def test_load_data_initial_empty(self):
        """Tests if _load_data returns an empty dictionary when no file exists."""
        self.assertEqual(
            self.tracker.data,
            {"projects": [], "next_id": 1, "_deleted": [], "schema_version": 2},
        )

    def test_save_and_load_data(self):
        """Tests the interaction of _save_data and _load_data."""
        # Manual data modification and saving
        self.tracker.data["projects"].append({"main_project_name": "Test"})
        self.tracker._save_data()
        
        # Reloading the data in a new instance
        new_tracker = TimeTracker(file_path=TEST_FILE_PATH)
        self.assertEqual(len(new_tracker.data["projects"]), 1)
        self.assertEqual(new_tracker.data["projects"][0]["main_project_name"], "Test")
        
    def test_migrate_data_structure_adds_new_fields(self):
        """Tests that the migration logic adds missing fields (status, due_date, today, note)."""
        # 1. Create a data file with an old structure
        old_data = {
            "projects": [{
                "main_project_name": "Old Project",
                "sub_projects": [{
                    "task_name": "Sub without new fields",
                    "time_entries": []
                }]
            }]
        }
        with open(TEST_FILE_PATH, 'w') as f:
            json.dump(old_data, f)

        # 2. Initialize the tracker, which should trigger the migration
        tracker = TimeTracker(file_path=TEST_FILE_PATH)

        # 3. Check if fields were added
        main_project = tracker.data["projects"][0]
        self.assertIn("status", main_project)

        task = tracker.data["projects"][0]["tasks"][0]
        self.assertEqual(task.get("status"), "open")
        self.assertIn("due_date", task)
        self.assertEqual(task.get("today"), False)
        self.assertEqual(task.get("note"), "")
        self.assertIn("id", task)
        self.assertIsInstance(task["id"], int)
        # priority is the lowest (0) by default, same as an old task that
        # predates the field entirely.
        self.assertEqual(task.get("priority"), 0)

    def test_migration_assigns_uids_to_everything(self):
        """A schema-1 file gains a uid on every project, task and time entry."""
        old_data = {
            "projects": [{
                "main_project_name": "Old Project",
                "tasks": [{
                    "task_name": "Old Task",
                    "time_entries": [
                        {"start_time": "2026-01-02T09:00:00", "end_time": "2026-01-02T10:00:00"},
                        {"start_time": "2026-01-03T09:00:00"},
                    ]
                }]
            }]
        }
        with open(TEST_FILE_PATH, 'w') as f:
            json.dump(old_data, f)

        tracker = TimeTracker(file_path=TEST_FILE_PATH)

        self.assertEqual(tracker.data["schema_version"], TimeTracker.SCHEMA_VERSION)
        self.assertEqual(tracker.data["_deleted"], [])

        project = tracker.data["projects"][0]
        task = project["tasks"][0]
        uids = [project["uid"], task["uid"]] + [e["uid"] for e in task["time_entries"]]

        for uid in uids:
            self.assertIsInstance(uid, str)
            self.assertEqual(len(uid), 16)
        # Every entity must get its OWN identity - a shared one would make
        # them indistinguishable to anything addressing them by uid.
        self.assertEqual(len(set(uids)), len(uids))

        # last_started is seeded from the newest entry so the existing
        # most-recently-used ordering survives the later switch away from
        # array position.
        self.assertEqual(task["last_started"], "2026-01-03T09:00:00")
        self.assertEqual(project["last_started"], "2026-01-03T09:00:00")

    def test_migration_is_idempotent(self):
        """Running the migration again must not re-issue uids or bump next_id."""
        self.tracker.add_main_project("P")
        self.tracker.add_task("P", "T")
        self.tracker.start_work("P", "T")

        before = json.dumps(self.tracker.data, sort_keys=True)

        reloaded = TimeTracker(file_path=TEST_FILE_PATH)
        self.assertFalse(reloaded._migrate_data_structure())
        self.assertEqual(json.dumps(reloaded.data, sort_keys=True), before)

    def test_new_entities_get_a_uid_without_a_restart(self):
        """Projects, tasks and time entries are born with a uid, not given one later."""
        # Fetched again after each change rather than held across it: a
        # method that writes the document reads it back first whenever the
        # file has changed (see TimeTracker.exclusive()), so anything looked
        # up beforehand may be a copy of how things were.
        self.tracker.add_main_project("Fresh Project")
        project = self.tracker.data["projects"][0]
        self.assertTrue(project.get("uid"))

        self.tracker.add_task("Fresh Project", "Fresh Task")
        project = self.tracker.data["projects"][0]
        task = project["tasks"][0]
        self.assertTrue(task.get("uid"))
        self.assertNotEqual(task["uid"], project["uid"])

        self.tracker.start_work("Fresh Project", "Fresh Task")
        task = self.tracker._get_task("Fresh Project", "Fresh Task")
        entry = task["time_entries"][0]
        self.assertTrue(entry.get("uid"))
        self.assertNotEqual(entry["uid"], task["uid"])

    def test_promote_and_demote_store_complete_objects(self):
        """
        Both used to persist half-built objects that only the next start
        completed. A uid has to be assigned exactly once, at creation, so
        they must now be stored whole.
        """
        self.tracker.add_main_project("Source")
        self.tracker.add_task("Source", "Rising Task")
        self.tracker.start_work("Source", "Rising Task")
        self.tracker.stop_work()
        moved_entry_uid = self.tracker._get_task("Source", "Rising Task")["time_entries"][0]["uid"]

        ok, _msg = self.tracker.promote_task_to_project("Source", "Rising Task")
        self.assertTrue(ok)

        promoted = self.tracker._get_project("Rising Task")
        self.assertTrue(promoted.get("uid"))
        self.assertEqual(promoted.get("status"), "open")
        general = promoted["tasks"][0]
        self.assertTrue(general.get("uid"))
        self.assertIsInstance(general.get("id"), int)
        self.assertEqual(general.get("priority"), 0)
        # The entry moved with the task - it is the same entry, so it keeps
        # the identity it already had rather than becoming a new one.
        self.assertEqual(general["time_entries"][0]["uid"], moved_entry_uid)

        ok, _msg = self.tracker.demote_main_project("Rising Task", "Source")
        self.assertTrue(ok)

        demoted = self.tracker._get_task("Source", "Rising Task")
        self.assertTrue(demoted.get("uid"))
        self.assertIsInstance(demoted.get("id"), int)
        self.assertEqual(demoted.get("status"), "open")
        self.assertEqual(demoted["time_entries"][0]["uid"], moved_entry_uid)

    def test_next_id_is_lifted_above_a_stale_counter(self):
        """
        next_id used to be seeded only when absent and never re-checked, so a
        file arriving from elsewhere could leave it at or below a live id -
        and the next add_task() would then mint a duplicate.
        """
        stale = {
            "next_id": 2,
            "projects": [{
                "main_project_name": "P",
                "tasks": [
                    {"task_name": "A", "id": 7, "time_entries": []},
                    {"task_name": "B", "id": 9, "time_entries": []},
                ]
            }]
        }
        with open(TEST_FILE_PATH, 'w') as f:
            json.dump(stale, f)

        tracker = TimeTracker(file_path=TEST_FILE_PATH)
        self.assertEqual(tracker.data["next_id"], 10)

        tracker.add_task("P", "C")
        ids = [t["id"] for t in tracker.data["projects"][0]["tasks"]]
        self.assertEqual(len(set(ids)), len(ids), "add_task reused an id already in use")

    def test_get_task_prefers_the_id_over_an_earlier_name_match(self):
        """
        Callers routinely pass an id and a name together. The id names exactly
        one task; the name may name several, since duplicates are creatable.
        Both checks used to run in one pass, so the first name match won.
        """
        self.tracker.add_main_project("P")
        self.tracker.add_task("P", "Same Name")
        self.tracker.add_task("P", "Same Name")
        wanted = self.tracker.data["projects"][0]["tasks"][1]

        found = self.tracker._get_task("P", "Same Name", task_id=wanted["id"])

        self.assertEqual(found["uid"], wanted["uid"])

    def test_start_work_starts_the_task_carrying_the_given_id(self):
        """The same precedence, on the path that used to carry its own copy."""
        self.tracker.add_main_project("P")
        self.tracker.add_task("P", "Same Name")
        self.tracker.add_task("P", "Same Name")
        wanted_id = self.tracker.data["projects"][0]["tasks"][1]["id"]

        self.assertTrue(self.tracker.start_work("P", "Same Name", task_id=wanted_id))

        # Looked up again rather than held across the call: start_work() reads
        # the file back before it changes anything, so the dictionaries taken
        # beforehand describe how things were, not how they are.
        tasks = self.tracker.data["projects"][0]["tasks"]
        wanted = next(t for t in tasks if t["id"] == wanted_id)
        other = next(t for t in tasks if t["id"] != wanted_id)
        self.assertEqual(len(wanted["time_entries"]), 1)
        self.assertEqual(other["time_entries"], [])

    def test_stop_work_never_ends_an_entry_before_it_began(self):
        """
        Durations are these two timestamps subtracted, so a negative one does
        not announce itself - it just makes every report containing it wrong.
        """
        self.tracker.add_main_project("P")
        self.tracker.add_task("P", "T")
        self.tracker.start_work("P", "T")

        # Stand in for a clock corrected backwards between start and stop.
        entry = self.tracker._get_task("P", "T")["time_entries"][-1]
        future_start = (datetime.now() + timedelta(hours=2)).isoformat()
        entry["start_time"] = future_start
        # Written out, because stop_work() reads the file back before it
        # changes anything - a document only altered in memory is not one
        # another writer could ever have seen.
        self.tracker._save_data()

        self.assertTrue(self.tracker.stop_work())

        entry = self.tracker._get_task("P", "T")["time_entries"][-1]
        self.assertEqual(entry["end_time"], future_start)
        self.assertGreaterEqual(entry["end_time"], entry["start_time"])

    def test_reload_data_migrates_what_it_reads(self):
        """
        Picking up another process's changes has to normalise too - the file
        can come from an older version or another machine, and add_task reads
        next_id with no guard for its absence.
        """
        self.tracker.add_main_project("Placeholder")

        legacy = {
            "projects": [{
                "main_project_name": "From Elsewhere",
                "sub_projects": [{"task_name": "Legacy", "time_entries": []}]
            }]
        }
        with open(TEST_FILE_PATH, 'w') as f:
            json.dump(legacy, f)

        self.tracker.reload_data()

        self.assertEqual(self.tracker.data["schema_version"], TimeTracker.SCHEMA_VERSION)
        self.assertIn("next_id", self.tracker.data)
        task = self.tracker.data["projects"][0]["tasks"][0]
        self.assertTrue(task.get("uid"))
        self.assertEqual(task.get("priority"), 0)

        # The point of all of it: the class can work with what it just read.
        self.assertTrue(self.tracker.add_task("From Elsewhere", "Fresh"))

    def test_reload_data_keeps_previous_data_when_the_file_is_unreadable(self):
        """A transient read failure must not leave the tracker holding nothing."""
        self.tracker.add_main_project("Keep Me")

        with open(TEST_FILE_PATH, 'w') as f:
            f.write("{ this is not json")

        with self.assertRaises(json.JSONDecodeError):
            self.tracker.reload_data()

        self.assertEqual(
            [p["main_project_name"] for p in self.tracker.data["projects"]], ["Keep Me"]
        )

    def test_format_duration(self):
        """Tests the _format_duration helper method."""
        # Test case 1: 8 hours -> 0,200 DLP
        duration1 = timedelta(hours=8)
        self.assertEqual(self.tracker._format_duration(duration1), "8,000 hours (0,200 DLP)")
        # Test case 2: 40 hours -> 1,000 DLP
        duration2 = timedelta(hours=40)
        self.assertEqual(self.tracker._format_duration(duration2), "40,000 hours (1,000 DLP)")
        # Test case 3: 1.5 hours
        duration3 = timedelta(hours=1.5)
        self.assertEqual(self.tracker._format_duration(duration3), "1,500 hours (0,038 DLP)")

    @unittest.mock.patch('tt.TimeTracker.pyperclip')
    @unittest.mock.patch('builtins.print')
    def test_copy_to_clipboard_success(self, mock_print, mock_pyperclip):
        """Tests copying to clipboard when pyperclip is available."""
        # Setup mock
        mock_pyperclip.copy = unittest.mock.MagicMock()

        # Call the real method, not the module's stand-in
        text = "Test Report"
        _COPY_TO_CLIPBOARD(self.tracker, text)

        # Assert
        mock_pyperclip.copy.assert_called_with(text)
        mock_print.assert_called_with(_("Info: Report content has been copied to the clipboard."))

    @unittest.mock.patch('tt.TimeTracker.pyperclip', None)
    @unittest.mock.patch('builtins.print')
    def test_copy_to_clipboard_not_installed(self, mock_print):
        """Tests behavior when pyperclip is not installed."""
        _COPY_TO_CLIPBOARD(self.tracker, "Test")
        # Should print a warning
        args, _kwargs = mock_print.call_args
        expected_msg = _("Warning: Could not copy to clipboard. Please install 'pyperclip' (`pip install pyperclip`).")
        self.assertIn(expected_msg, args[0])

    @unittest.mock.patch('tt.TimeTracker.distributions')
    @unittest.mock.patch('subprocess.check_call')
    @unittest.mock.patch('sys.exit')
    @unittest.mock.patch('builtins.open', new_callable=unittest.mock.mock_open, read_data="packageA==1.0\npackageB")
    @unittest.mock.patch('os.path.exists')
    def test_check_and_install_dependencies_missing(self, mock_exists, mock_open, mock_exit, mock_subprocess, mock_distributions):
        """Tests dependency installation when packages are missing."""
        mock_exists.return_value = True # requirements.txt exists
        
        # Mock installed packages: only packageA is installed
        mock_dist = unittest.mock.MagicMock()
        mock_dist.metadata = {'Name': 'packageA'}
        mock_distributions.return_value = [mock_dist]
        
        # Run
        self.tracker._check_and_install_dependencies()
        
        # Assert packageB was installed
        mock_subprocess.assert_called()
        args, _kwargs = mock_subprocess.call_args
        self.assertIn("packageB", args[0])
        
        # Assert sys.exit(0) was called (restart)
        mock_exit.assert_called_with(0)

    @unittest.mock.patch('tt.TimeTracker.distributions')
    @unittest.mock.patch('subprocess.check_call')
    @unittest.mock.patch('sys.exit')
    @unittest.mock.patch('builtins.open', new_callable=unittest.mock.mock_open, read_data='mcp; python_version >= "3.10"')
    @unittest.mock.patch('os.path.exists')
    def test_check_and_install_dependencies_ignores_environment_marker(self, mock_exists, mock_open, mock_exit, mock_subprocess, mock_distributions):
        """
        Regression test: a requirement with a PEP 508 environment marker
        (e.g. "mcp; python_version >= \"3.10\"") must still be recognized as
        already installed. The naive '>=' -based parsing used to treat the
        marker's own '>=' as a version specifier, mangling the package name
        into "mcp; python_version" - which never matches anything, so the
        already-installed package was endlessly "reinstalled" and the
        process exited every time.
        """
        mock_exists.return_value = True

        mock_dist = unittest.mock.MagicMock()
        mock_dist.metadata = {'Name': 'mcp'}
        mock_distributions.return_value = [mock_dist]

        self.tracker._check_and_install_dependencies()

        mock_subprocess.assert_not_called()
        mock_exit.assert_not_called()

    @unittest.mock.patch('tt.TimeTracker.distributions')
    @unittest.mock.patch('subprocess.check_call')
    @unittest.mock.patch('sys.exit')
    @unittest.mock.patch('builtins.open', new_callable=unittest.mock.mock_open, read_data="packageB")
    @unittest.mock.patch('os.path.exists')
    def test_check_and_install_dependencies_timeout(self, mock_exists, mock_open, mock_exit, mock_subprocess, mock_distributions):
        """
        Regression test: with no internet connection, pip's own DNS
        resolution can hang far longer than any of pip's own request
        timeouts (which never even start ticking until DNS resolves), so
        subprocess.check_call() needs an explicit timeout= or it will wait
        forever - hanging the whole app before any UI is shown, since this
        runs from initialize_dependencies() at startup. Simulates that hang
        via subprocess.TimeoutExpired (what check_call raises once its own
        timeout=PIP_INSTALL_TIMEOUT fires and kills the child) and asserts
        the app logs a warning and keeps going instead of hanging or
        crashing.
        """
        mock_exists.return_value = True
        mock_distributions.return_value = []  # nothing installed
        mock_subprocess.side_effect = subprocess.TimeoutExpired(cmd="pip", timeout=self.tracker.PIP_INSTALL_TIMEOUT)

        self.tracker._check_and_install_dependencies()

        mock_subprocess.assert_called_once()
        _args, kwargs = mock_subprocess.call_args
        self.assertEqual(kwargs.get('timeout'), self.tracker.PIP_INSTALL_TIMEOUT)
        # Installation "failed" (timed out) - must NOT exit(0) to restart,
        # since there is nothing new to restart into.
        mock_exit.assert_not_called()

    # --- General Method Tests ---

    def test_get_version(self):
        """Tests retrieving the application version."""
        # Compare the method's output with the class attribute
        self.assertEqual(self.tracker.get_version(), TimeTracker.VERSION)

    # --- Main Project Method Tests ---

    def test_add_main_project(self):
        """Tests adding a main project."""
        self.tracker.add_main_project("Project A")
        self.assertEqual(len(self.tracker.data["projects"]), 1)
        self.assertEqual(self.tracker.data["projects"][0]["main_project_name"], "Project A")
        
    def test_list_main_projects_returns_dicts(self):
        """Tests listing main projects returns dicts with status."""
        self.tracker.add_main_project("Project Alpha")
        self.tracker.add_main_project("Project Beta")
        projects = self.tracker.list_main_projects()
        self.assertEqual(len(projects), 2)
        self.assertEqual(projects[0]['main_project_name'], "Project Alpha")
        self.assertEqual(projects[0]['status'], "open")
        self.assertEqual(projects[1]['main_project_name'], "Project Beta")
        
    def test_delete_main_project_success(self):
        """Tests the successful deletion of a main project."""
        self.tracker.add_main_project("To Delete")
        self.tracker.add_main_project("To Keep")
        success = self.tracker.delete_main_project("To Delete")
        self.assertTrue(success)
        projects = self.tracker.list_main_projects()
        self.assertEqual([p['main_project_name'] for p in projects], ["To Keep"])

    def test_delete_main_project_not_found(self):
        """Tests deleting a non-existent main project."""
        self.tracker.add_main_project("Project 1")
        success = self.tracker.delete_main_project("Non Existent")
        self.assertFalse(success)
        self.assertEqual(len(self.tracker.data["projects"]), 1)

    # --- Tombstones -------------------------------------------------------
    # A deleted object leaves no trace in the data that is left behind, so
    # "the other copy has something we do not" cannot be told apart from "we
    # deleted it" without one of these notes.

    def _tombstones(self, kind=None):
        """Returns the recorded tombstones, optionally filtered by kind."""
        notes = self.tracker.data.get("_deleted", [])
        return [n for n in notes if kind is None or n["kind"] == kind]

    def test_delete_project_records_project_and_its_tasks(self):
        """Deleting a project notes the project and every task it took down."""
        self.tracker.add_main_project("Doomed")
        self.tracker.add_task("Doomed", "T1")
        self.tracker.add_task("Doomed", "T2")
        self.tracker.start_work("Doomed", "T1")
        self.tracker.stop_work()

        project = self.tracker._get_project("Doomed")
        project_uid = project["uid"]
        task_uids = {t["uid"] for t in project["tasks"]}

        self.assertTrue(self.tracker.delete_main_project("Doomed"))

        self.assertEqual([n["uid"] for n in self._tombstones("project")], [project_uid])
        self.assertEqual({n["uid"] for n in self._tombstones("task")}, task_uids)
        # Time entries cannot be deleted on their own anywhere in this class,
        # so they are covered by their task's note and get none themselves.
        self.assertEqual(self._tombstones("entry"), [])

    def test_delete_task_records_a_tombstone(self):
        """Deleting a single task notes exactly that task."""
        self.tracker.add_main_project("P")
        self.tracker.add_task("P", "Keep")
        self.tracker.add_task("P", "Drop")
        dropped_uid = self.tracker._get_task("P", "Drop")["uid"]

        self.assertTrue(self.tracker.delete_task("P", "Drop"))

        self.assertEqual([n["uid"] for n in self._tombstones()], [dropped_uid])

    def test_delete_all_closed_tasks_records_each_one(self):
        """The bulk delete notes every task it removes, not just one."""
        self.tracker.add_main_project("P")
        for name in ("A", "B", "C"):
            self.tracker.add_task("P", name)
        self.tracker.close_task("P", "A")
        self.tracker.close_task("P", "C")
        closed_uids = {
            self.tracker._get_task("P", n, )["uid"] for n in ("A", "C")
        }

        self.assertEqual(self.tracker.delete_all_closed_tasks(), 2)
        self.assertEqual({n["uid"] for n in self._tombstones("task")}, closed_uids)

    def test_moving_a_task_records_nothing(self):
        """
        move_task takes a task out of one project to put it in another. The
        task lives on, so noting it as deleted would destroy it on every other
        copy - the note has to follow intent, not the list operation.
        """
        self.tracker.add_main_project("From")
        self.tracker.add_main_project("To")
        self.tracker.add_task("From", "Traveller")
        uid_before = self.tracker._get_task("From", "Traveller")["uid"]

        self.assertTrue(self.tracker.move_task("From", "Traveller", "To"))

        self.assertEqual(self._tombstones(), [])
        # ...and it is still the same task, not a copy.
        self.assertEqual(self.tracker._get_task("To", "Traveller")["uid"], uid_before)

    def test_promote_records_the_task_but_not_its_entries(self):
        """Promoting destroys the task object; its time entries are re-homed."""
        self.tracker.add_main_project("P")
        self.tracker.add_task("P", "Rising")
        self.tracker.start_work("P", "Rising")
        self.tracker.stop_work()
        task = self.tracker._get_task("P", "Rising")
        task_uid, entry_uid = task["uid"], task["time_entries"][0]["uid"]

        ok, _msg = self.tracker.promote_task_to_project("P", "Rising")
        self.assertTrue(ok)

        self.assertEqual([n["uid"] for n in self._tombstones()], [task_uid])
        surviving = self.tracker._get_project("Rising")["tasks"][0]["time_entries"][0]
        self.assertEqual(surviving["uid"], entry_uid)

    def test_demote_records_the_project_and_its_tasks(self):
        """Demoting destroys the project and its tasks; the entries survive."""
        self.tracker.add_main_project("Parent")
        self.tracker.add_main_project("Sinking")
        self.tracker.add_task("Sinking", "Inner")
        self.tracker.start_work("Sinking", "Inner")
        self.tracker.stop_work()

        sinking = self.tracker._get_project("Sinking")
        project_uid = sinking["uid"]
        inner_uid = sinking["tasks"][0]["uid"]
        entry_uid = sinking["tasks"][0]["time_entries"][0]["uid"]

        ok, _msg = self.tracker.demote_main_project("Sinking", "Parent")
        self.assertTrue(ok)

        self.assertEqual([n["uid"] for n in self._tombstones("project")], [project_uid])
        self.assertEqual([n["uid"] for n in self._tombstones("task")], [inner_uid])
        merged = self.tracker._get_task("Parent", "Sinking")
        self.assertEqual(merged["time_entries"][0]["uid"], entry_uid)

    def test_expired_tombstones_are_swept_but_recent_ones_kept(self):
        """
        Tombstones expire, or the document would grow for ever - but only well
        past the point any copy could still be carrying the deleted object.
        """
        old = (datetime.now() - timedelta(days=TimeTracker.TOMBSTONE_RETENTION_DAYS + 1)).isoformat()
        recent = (datetime.now() - timedelta(days=1)).isoformat()
        data = {
            "schema_version": 2,
            "next_id": 1,
            "projects": [],
            "_deleted": [
                {"uid": "expired000000000", "kind": "task", "at": old},
                {"uid": "recent0000000000", "kind": "task", "at": recent},
            ],
        }
        with open(TEST_FILE_PATH, 'w') as f:
            json.dump(data, f)

        tracker = TimeTracker(file_path=TEST_FILE_PATH)

        self.assertEqual(
            [n["uid"] for n in tracker.data["_deleted"]], ["recent0000000000"]
        )

    def test_rename_main_project_success(self):
        """Tests the successful renaming of a main project."""
        self.tracker.add_main_project("Old Project Name")
        success = self.tracker.rename_main_project("Old Project Name", "New Project Name")
        self.assertTrue(success)
        projects = self.tracker.list_main_projects()
        self.assertEqual([p['main_project_name'] for p in projects], ["New Project Name"])

    def test_rename_main_project_not_found(self):
        """Tests renaming a non-existent main project."""
        self.tracker.add_main_project("Existing Project")
        success = self.tracker.rename_main_project("Non-Existent", "New Name")
        self.assertFalse(success)

    def test_rename_main_project_new_name_exists(self):
        """Tests that renaming fails if the new name already exists."""
        self.tracker.add_main_project("Project A")
        self.tracker.add_main_project("Project B")
        self.assertFalse(self.tracker.rename_main_project("Project A", "Project B"))

    def test_close_and_reopen_main_project(self):
        """Tests closing and reopening a main project."""
        self.tracker.add_main_project("Main Project")
        
        # Close
        self.assertTrue(self.tracker.close_main_project("Main Project"))
        projects = self.tracker.list_main_projects(status_filter='closed')
        self.assertEqual(len(projects), 1)
        self.assertEqual(projects[0]['main_project_name'], "Main Project")
        self.assertEqual(projects[0]['status'], "closed")
        self.assertEqual(len(self.tracker.list_main_projects(status_filter='open')), 0)

        # Reopen
        self.assertTrue(self.tracker.reopen_main_project("Main Project"))
        projects = self.tracker.list_main_projects(status_filter='open')
        self.assertEqual(len(projects), 1)
        self.assertEqual(projects[0]['main_project_name'], "Main Project")
        self.assertEqual(projects[0]['status'], "open")

    # --- Task Method Tests ---

    def test_add_task_success(self):
        """Tests the successful addition of a task."""
        self.tracker.add_main_project("Main Test")
        success = self.tracker.add_task("Main Test", "Sub Task 1")
        self.assertTrue(success)
        tasks = self.tracker.data["projects"][0]["tasks"]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["task_name"], "Sub Task 1")
        self.assertIn("id", tasks[0])
        self.assertIsInstance(tasks[0]["id"], int)

    def test_add_task_with_new_fields(self):
        """Tests adding a task with due_date, today, and note."""
        self.tracker.add_main_project("Main")
        self.tracker.add_task("Main", "Task", due_date="2025-12-31", today=True, note="Test Note")

        sub = self.tracker.list_tasks("Main")[0]
        self.assertEqual(sub["due_date"], "2025-12-31")
        self.assertEqual(sub["today"], True)
        self.assertEqual(sub["note"], "Test Note")

    def test_add_task_default_priority_is_zero(self):
        """A task added without an explicit priority defaults to 0 (the lowest)."""
        self.tracker.add_main_project("Main")
        self.tracker.add_task("Main", "Task")
        sub = self.tracker.list_tasks("Main")[0]
        self.assertEqual(sub["priority"], 0)

    def test_add_task_with_priority(self):
        """Tests adding a task with an explicit priority."""
        self.tracker.add_main_project("Main")
        self.tracker.add_task("Main", "Task", priority=9)
        sub = self.tracker.list_tasks("Main")[0]
        self.assertEqual(sub["priority"], 9)

    def test_update_task_success(self):
        """Tests updating all new task properties."""
        self.tracker.add_main_project("Main")
        self.tracker.add_task("Main", "OldName")

        success = self.tracker.update_task(
            "Main", "OldName",
            new_task_name="NewName",
            due_date="2025-01-01",
            today=True,
            note="Updated Note",
            status="done",
            priority=5
        )

        self.assertTrue(success)
        sub = self.tracker.list_tasks("Main", status_filter='all')[0]
        self.assertEqual(sub["task_name"], "NewName")
        self.assertEqual(sub["due_date"], "2025-01-01")
        self.assertEqual(sub["today"], True)
        self.assertEqual(sub["note"], "Updated Note")
        self.assertEqual(sub["status"], "done")
        self.assertEqual(sub["priority"], 5)

    def test_update_task_priority_unchanged_when_omitted(self):
        """Omitting priority in update_task() must leave the existing value alone."""
        self.tracker.add_main_project("Main")
        self.tracker.add_task("Main", "Task", priority=7)

        self.tracker.update_task("Main", "Task", note="Just a note change")

        sub = self.tracker.list_tasks("Main")[0]
        self.assertEqual(sub["priority"], 7)

    def test_update_task_due_date_unchanged_when_omitted(self):
        """
        Regression test: due_date used to be the one parameter that was
        written unconditionally, so every caller that omitted it - a REST
        PATCH of just the priority, a GUI button toggling 'today' - erased
        the task's due date as a side effect of the change it did ask for.
        """
        self.tracker.add_main_project("Main")
        self.tracker.add_task("Main", "Task", due_date="2026-08-09", priority=1)

        self.tracker.update_task("Main", "Task", priority=4)

        sub = self.tracker.list_tasks("Main")[0]
        self.assertEqual(sub["due_date"], "2026-08-09")
        self.assertEqual(sub["priority"], 4)

    def test_update_task_clear_due_date(self):
        """Removing a due date is possible, but has to be asked for."""
        self.tracker.add_main_project("Main")
        self.tracker.add_task("Main", "Task", due_date="2026-08-09")

        self.tracker.update_task("Main", "Task", clear_due_date=True)

        self.assertIsNone(self.tracker.list_tasks("Main")[0]["due_date"])

    def test_update_task_clear_due_date_beats_a_passed_due_date(self):
        """clear_due_date wins over due_date, as its docstring promises."""
        self.tracker.add_main_project("Main")
        self.tracker.add_task("Main", "Task", due_date="2026-08-09")

        self.tracker.update_task("Main", "Task", due_date="2026-09-01", clear_due_date=True)

        self.assertIsNone(self.tracker.list_tasks("Main")[0]["due_date"])

    def test_update_task_recurring_instance_still_follows_the_old_due_date(self):
        """
        Completing a recurring task without restating its due date has to keep
        scheduling the next instance from the current one, and leave the
        completed task's own due date intact.
        """
        self.tracker.add_main_project("Recurring Due Test")
        self.tracker.add_task("Recurring Due Test", "Daily Task",
                              due_date="2026-08-09", recurring=True, frequency="daily")

        self.tracker.update_task("Recurring Due Test", "Daily Task", status="done")

        tasks = self.tracker.list_tasks("Recurring Due Test", status_filter='all')
        done_task = next(t for t in tasks if t["status"] == "done")
        open_task = next(t for t in tasks if t["status"] == "open")
        self.assertEqual(done_task["due_date"], "2026-08-09")
        self.assertEqual(open_task["due_date"], "2026-08-10")

    def test_recurring_task_new_instance_today_flag(self):
        """Tests that a new instance of a recurring task is created with today=False."""
        self.tracker.add_main_project("Recurring Test")
        self.tracker.add_task("Recurring Test", "Daily Task", today=True, recurring=True, frequency="daily")
        
        # Mark as done to trigger new instance creation
        self.tracker.update_task("Recurring Test", "Daily Task", status="done")
        
        # Get all tasks for this project
        tasks = self.tracker.list_tasks("Recurring Test", status_filter='all')
        
        # There should be two tasks: the one marked 'done' and the new 'open' one
        self.assertEqual(len(tasks), 2)
        
        done_task = next(t for t in tasks if t["status"] == "done")
        open_task = next(t for t in tasks if t["status"] == "open")
        
        # The NEW task MUST be today=False, even if the completed one was today=True
        self.assertFalse(open_task["today"], "The new recurring instance should not have the 'today' flag set.")

    def test_recurring_task_new_instance_copies_note(self):
        """Tests that a new instance of a recurring task copies the note from the previous instance."""
        self.tracker.add_main_project("Recurring Note Test")
        self.tracker.add_task("Recurring Note Test", "Daily Task", note="Old Note Content", recurring=True)
        
        # Mark as done and update note at the same time
        self.tracker.update_task("Recurring Note Test", "Daily Task", status="done", note="Updated note content")
        
        # Get all tasks for this project
        tasks = self.tracker.list_tasks("Recurring Note Test", status_filter='all')
        
        open_task = next(t for t in tasks if t["status"] == "open")
        
        # The NEW task MUST have the updated note
        self.assertEqual(open_task["note"], "Updated note content")

    def test_recurring_task_new_instance_inherits_priority(self):
        """A new instance of a recurring task carries over the previous instance's priority."""
        self.tracker.add_main_project("Recurring Priority Test")
        self.tracker.add_task("Recurring Priority Test", "Daily Task", recurring=True, priority=8)

        self.tracker.update_task("Recurring Priority Test", "Daily Task", status="done")

        tasks = self.tracker.list_tasks("Recurring Priority Test", status_filter='all')
        open_task = next(t for t in tasks if t["status"] == "open")
        self.assertEqual(open_task["priority"], 8)

    def test_list_tasks_done_status(self):
        """Tests that 'done' tasks are included when filtering for 'open'."""
        self.tracker.add_main_project("Main")
        self.tracker.add_task("Main", "OpenTask")
        self.tracker.add_task("Main", "DoneTask")
        self.tracker.update_task("Main", "DoneTask", status="done")
        
        open_tasks = self.tracker.list_tasks("Main", status_filter='open')
        task_names = [t["task_name"] for t in open_tasks]
        self.assertIn("OpenTask", task_names)
        self.assertIn("DoneTask", task_names)

    def test_list_tasks_planning_filters(self):
        """Tests the new planning filters in list_tasks."""
        self.tracker.add_main_project("Planning")
        today_str = date.today().isoformat()
        tomorrow_str = (date.today() + timedelta(days=1)).isoformat()
        
        self.tracker.add_task("Planning", "DueToday", due_date=today_str)
        self.tracker.add_task("Planning", "StarredOnly", today=True)
        self.tracker.add_task("Planning", "DueTomorrow", due_date=tomorrow_str)
        self.tracker.add_task("Planning", "Unplanned", today=False, due_date=None)
        self.tracker.add_task("Planning", "FutureTask", due_date="2099-01-01")
        
        # Test 'today' filter (should show ONLY due today)
        today_tasks = self.tracker.list_tasks(planning_filter='today')
        names = [t['task_name'] for t in today_tasks]
        self.assertIn("DueToday", names)
        self.assertNotIn("StarredOnly", names)
        self.assertNotIn("DueTomorrow", names)
        self.assertNotIn("FutureTask", names)
        self.assertEqual(len(names), 1)

        # Test 'tomorrow' filter
        tomorrow_tasks = self.tracker.list_tasks(planning_filter='tomorrow')
        self.assertEqual(len(tomorrow_tasks), 1)
        self.assertEqual(tomorrow_tasks[0]['task_name'], "DueTomorrow")

        # Test 'unplanned' filter
        # Tasks without a due date are unplanned, regardless of the 'today' flag.
        unplanned_tasks = self.tracker.list_tasks(planning_filter='unplanned')
        names = [t['task_name'] for t in unplanned_tasks]
        self.assertEqual(len(names), 2)
        self.assertIn("Unplanned", names)
        self.assertIn("StarredOnly", names)

    def test_cleanup_overdue_today_tasks(self):
        """Tests the auto-cleanup logic for starred tasks."""
        self.tracker.add_main_project("Cleanup")
        yesterday_str = (date.today() - timedelta(days=1)).isoformat()
        
        # This task is marked for 'today' but its due date was yesterday
        self.tracker.add_task("Cleanup", "LateTask", due_date=yesterday_str, today=True)
        
        # Run cleanup
        changed = self.tracker.cleanup_overdue_today_tasks()
        self.assertTrue(changed)
        
        # Check results: Star should be gone, but task remains
        tasks = self.tracker.list_tasks("Cleanup", planning_filter='today')
        self.assertEqual(len(tasks), 0) # No longer in 'today' filter
        
        all_tasks = self.tracker.list_tasks("Cleanup")
        self.assertEqual(all_tasks[0]['task_name'], "LateTask")
        self.assertFalse(all_tasks[0]['today'])

    def test_add_task_main_not_found(self):
        """Tests adding a task to a non-existent main project."""
        success = self.tracker.add_task("Non Existent", "Sub Task 1")
        self.assertFalse(success)

    def test_list_tasks_unified_method(self):
        """Tests the unified list_tasks method with various filters."""
        self.tracker.add_main_project("Main List")
        self.tracker.add_task("Main List", "Sub A")
        self.tracker.add_task("Main List", "Sub B")
        self.tracker.add_task("Main List", "Closed Sub")
        self.tracker.close_task("Main List", "Closed Sub")

        # Test 1: List all for a specific main project
        all_subs = self.tracker.list_tasks(main_project_name="Main List", status_filter='all')
        self.assertEqual(len(all_subs), 3)
        self.assertEqual([s['task_name'] for s in all_subs], ["Sub A", "Sub B", "Closed Sub"])

        # Test 2: List only open for a specific main project
        open_subs = self.tracker.list_tasks(main_project_name="Main List", status_filter='open')
        self.assertEqual(len(open_subs), 2)
        self.assertEqual([s['task_name'] for s in open_subs], ["Sub A", "Sub B"])

        # Test 3: List only closed for a specific main project
        closed_subs = self.tracker.list_tasks(main_project_name="Main List", status_filter='closed')
        self.assertEqual(len(closed_subs), 1)
        self.assertEqual(closed_subs[0]['task_name'], "Closed Sub")

        # Test 4: List all closed across all projects
        self.tracker.add_main_project("Another Main")
        self.tracker.add_task("Another Main", "Another Closed")
        self.tracker.close_task("Another Main", "Another Closed")
        all_closed = self.tracker.list_tasks(status_filter='closed')
        self.assertEqual(len(all_closed), 2)
        closed_names = {s['task_name'] for s in all_closed}
        self.assertEqual(closed_names, {"Closed Sub", "Another Closed"})

    def test_close_and_reopen_task(self):
        """Tests closing and reopening a task and verifies status changes."""
        self.tracker.add_main_project("Main")
        self.tracker.add_task("Main", "Open Sub 1") # status: 'open' by default
        self.tracker.add_task("Main", "To Be Closed")
        self.tracker.add_task("Main", "Open Sub 2")

        # Verify it's open first
        open_subs_before = [s['task_name'] for s in self.tracker.list_tasks("Main", status_filter='open')]
        self.assertIn("To Be Closed", open_subs_before)

        # Close it
        success = self.tracker.close_task("Main", "To Be Closed")
        self.assertTrue(success)

        # Verify it's now closed
        open_subs_after_close = [s['task_name'] for s in self.tracker.list_tasks("Main", status_filter='open')]
        self.assertNotIn("To Be Closed", open_subs_after_close)
        closed_subs = [s['task_name'] for s in self.tracker.list_tasks("Main", status_filter='closed')]
        self.assertIn("To Be Closed", closed_subs)

        # Reopen it
        success_reopen = self.tracker.reopen_task("Main", "To Be Closed")
        self.assertTrue(success_reopen)
        open_subs_after_reopen = [s['task_name'] for s in self.tracker.list_tasks("Main", status_filter='open')]
        self.assertIn("To Be Closed", open_subs_after_reopen)

    def test_close_task_not_found(self):
        """Tests closing a non-existent task."""
        self.tracker.add_main_project("Main")
        self.assertFalse(self.tracker.close_task("Main", "Non-Existent"))

    def test_delete_task_success(self):
        """Tests the successful deletion of a task."""
        self.tracker.add_main_project("Main Test")
        self.tracker.add_task("Main Test", "Sub To Delete")
        self.tracker.add_task("Main Test", "Sub To Keep")

        success = self.tracker.delete_task("Main Test", "Sub To Delete")
        self.assertTrue(success)
        self.assertEqual([s['task_name'] for s in self.tracker.list_tasks("Main Test")], ["Sub To Keep"])

    def test_delete_task_by_id(self):
        """Tests deleting a specific task by ID when names are identical."""
        self.tracker.add_main_project("ID Test")
        self.tracker.add_task("ID Test", "Same Name")
        self.tracker.add_task("ID Test", "Same Name")
        
        tasks = self.tracker.list_tasks("ID Test")
        id_to_delete = tasks[1]["id"]
        id_to_keep = tasks[0]["id"]

        success = self.tracker.delete_task("ID Test", "Same Name", task_id=id_to_delete)
        self.assertTrue(success)
        
        remaining_tasks = self.tracker.list_tasks("ID Test")
        self.assertEqual(len(remaining_tasks), 1)
        self.assertEqual(remaining_tasks[0]["id"], id_to_keep)

    def test_start_work_with_duplicate_names_prioritizes_open(self):
        """Tests that starting work by name picks the open task over a done one (the original bug)."""
        self.tracker.add_main_project("Bug Test")
        # Task 1: Done (today)
        self.tracker.add_task("Bug Test", "Recurring", today=True)
        self.tracker.update_task("Bug Test", "Recurring", status="done")
        
        # Task 2: Open (tomorrow)
        tomorrow_str = (date.today() + timedelta(days=1)).isoformat()
        self.tracker.add_task("Bug Test", "Recurring", due_date=tomorrow_str)
        
        # Action: Start work by name
        success = self.tracker.start_work("Bug Test", "Recurring")
        self.assertTrue(success)
        
        # Verification: The open task should have a running time entry
        tasks = self.tracker.data["projects"][0]["tasks"]
        open_task = next(t for t in tasks if t["status"] == "open")
        done_task = next(t for t in tasks if t["status"] == "done")
        
        self.assertEqual(len(open_task["time_entries"]), 1)
        self.assertEqual(len(done_task["time_entries"]), 0)

    def test_delete_task_not_found(self):
        """Tests deleting a non-existent task."""
        self.tracker.add_main_project("Main Test")
        self.tracker.add_task("Main Test", "Sub 1")
        
        success = self.tracker.delete_task("Main Test", "Non Existent Sub")
        self.assertFalse(success)
        self.assertEqual(len(self.tracker.list_tasks("Main Test")), 1)

    def test_delete_all_closed_tasks(self):
        """Tests deleting all closed tasks across all main projects."""
        # Setup
        self.tracker.add_main_project("P1")
        self.tracker.add_task("P1", "Open1")
        self.tracker.add_task("P1", "Closed1")
        self.tracker.close_task("P1", "Closed1")
        
        self.tracker.add_main_project("P2")
        self.tracker.add_task("P2", "Closed2")
        self.tracker.close_task("P2", "Closed2")
        self.tracker.add_task("P2", "Closed3")
        self.tracker.close_task("P2", "Closed3")
        
        self.tracker.add_main_project("P3")
        self.tracker.add_task("P3", "Open2")

        # Action
        deleted_count = self.tracker.delete_all_closed_tasks()

        # Assertions
        self.assertEqual(deleted_count, 3)
        self.assertEqual([s['task_name'] for s in self.tracker.list_tasks("P1")], ["Open1"])
        self.assertEqual(self.tracker.list_tasks("P2"), [])
        self.assertEqual([s['task_name'] for s in self.tracker.list_tasks("P3")], ["Open2"])

    def test_rename_task_success(self):
        """Tests the successful renaming of a task."""
        self.tracker.add_main_project("Main")
        self.tracker.add_task("Main", "Old Name")
        success = self.tracker.rename_task("Main", "Old Name", "New Name")
        self.assertTrue(success)
        self.assertEqual([s['task_name'] for s in self.tracker.list_tasks("Main")], ["New Name"])

    def test_rename_task_main_not_found(self):
        """Tests renaming when the main project does not exist."""
        self.assertFalse(self.tracker.rename_task("Non-Existent", "Old", "New"))

    def test_rename_task_sub_not_found(self):
        """Tests renaming when the task does not exist."""
        self.tracker.add_main_project("Main")
        self.assertFalse(self.tracker.rename_task("Main", "Non-Existent", "New"))

    def test_rename_task_new_name_exists(self):
        """Tests that renaming succeeds even if the new name already exists."""
        self.tracker.add_main_project("Main")
        self.tracker.add_task("Main", "Sub A")
        self.tracker.add_task("Main", "Sub B")
        # Attempt to rename "Sub A" to "Sub B"
        success = self.tracker.rename_task("Main", "Sub A", "Sub B")
        self.assertTrue(success)
        self.assertEqual([s['task_name'] for s in self.tracker.list_tasks("Main")], ["Sub B", "Sub B"])

    def test_move_task_success(self):
        """Tests moving a task successfully."""
        self.tracker.add_main_project("Source")
        self.tracker.add_task("Source", "Task 1")
        self.tracker.add_main_project("Destination")

        success, msg = self.tracker.move_task("Source", "Task 1", "Destination")
        self.assertTrue(success)
        self.assertEqual(self.tracker.list_tasks("Source"), [])
        self.assertEqual([s['task_name'] for s in self.tracker.list_tasks("Destination")], ["Task 1"])

    def test_move_task_source_not_found(self):
        """Tests moving from a non-existent source main project."""
        self.tracker.add_main_project("Destination")
        success, msg = self.tracker.move_task("Non-Existent", "Task 1", "Destination")
        self.assertFalse(success)
        self.assertEqual(msg, _("Source main project '{name}' not found.").format(name="Non-Existent"))

    def test_move_task_dest_not_found(self):
        """Tests moving to a non-existent destination main project."""
        self.tracker.add_main_project("Source")
        self.tracker.add_task("Source", "Task 1")
        success, msg = self.tracker.move_task("Source", "Task 1", "Non-Existent")
        self.assertFalse(success)
        self.assertEqual(msg, _("Destination main project '{name}' not found.").format(name="Non-Existent"))

    def test_move_task_name_conflict(self):
        """Tests moving a task when the name exists in the destination."""
        self.tracker.add_main_project("Source")
        self.tracker.add_task("Source", "Task 1")
        self.tracker.add_main_project("Destination")
        self.tracker.add_task("Destination", "Task 1")
        success, msg = self.tracker.move_task("Source", "Task 1", "Destination")
        self.assertTrue(success)
        self.assertIn("moved successfully", msg)
        
    def test_promote_task_to_project_success(self):
        """Tests promoting a task to a main project successfully."""
        self.tracker.add_main_project("Source Main")
        self.tracker.add_task("Source Main", "Promotable Sub")
        # Add a time entry to ensure it's carried over
        self.tracker.start_work("Source Main", "Promotable Sub")
        self.tracker.stop_work()

        success, msg = self.tracker.promote_task_to_project("Source Main", "Promotable Sub")
        
        self.assertTrue(success)
        self.assertIn("was promoted", msg)

        # 1. Check if original sub-project is gone
        self.assertEqual(self.tracker.list_tasks("Source Main"), [])

        # 2. Check if new main project exists
        main_projects = [p['main_project_name'] for p in self.tracker.list_main_projects()]
        self.assertIn("Promotable Sub", main_projects)

        # 3. Check if new main project has a "General" sub-project with the time entries
        new_main_tasks = [s['task_name'] for s in self.tracker.list_tasks("Promotable Sub")]
        self.assertEqual(new_main_tasks, [_("General")])
        
        new_main_project_data = next(p for p in self.tracker.data["projects"] if p["main_project_name"] == "Promotable Sub")
        general_task = new_main_project_data["tasks"][0]
        self.assertEqual(len(general_task["time_entries"]), 1)
        self.assertIn("start_time", general_task["time_entries"][0])
        self.assertIn("end_time", general_task["time_entries"][0])

    EMAIL_CONFIG = json.dumps({
        "email": {
            "enabled": True,
            "imap_server": "imap.example.com",
            "user": "user@example.com",
            "password": "secret",
        }
    })

    def _import_one_email(self, mock_imap_cls, mock_open, mock_exists, raw):
        """
        Runs the import against a fake server holding one message.

        Only config.json is faked. Every method that writes the document now
        takes a lock, and the lock opens a file of its own - a blanket
        mock_open hands it a Mock whose fileno() the operating system cannot
        use. io.open is the real one: patching builtins.open rebinds the
        name, not the function object io holds.

        :param raw: The message, as RFC822 bytes.
        :return: What fetch_emails_to_tasks() returned.
        """
        return self._import_emails(mock_imap_cls, mock_open, mock_exists, raw)

    def _import_emails(self, mock_imap_cls, mock_open, mock_exists, *raws):
        """
        The same, against a fake server holding these messages in this order.

        :return: What fetch_emails_to_tasks() returned.
        """
        mock_exists.return_value = True
        real_open = io.open

        def only_config(path, *args, **kwargs):
            if path == 'config.json':
                return unittest.mock.mock_open(read_data=self.EMAIL_CONFIG)(
                    path, *args, **kwargs)
            return real_open(path, *args, **kwargs)

        mock_open.side_effect = only_config

        mock_mail = mock_imap_cls.return_value
        mock_mail.search.return_value = (
            "OK", [b" ".join(str(n).encode() for n in range(1, len(raws) + 1))])
        mock_mail.fetch.side_effect = [("OK", [(None, raw)]) for raw in raws]

        return self.tracker.fetch_emails_to_tasks()

    def _imported_tasks(self):
        return self.tracker.list_tasks(
            main_project_name=self.tracker.HIDDEN_PROJECT, status_filter='all')

    @unittest.mock.patch('tt.TimeTracker.os.path.exists')
    @unittest.mock.patch('builtins.open', new_callable=unittest.mock.mock_open)
    @unittest.mock.patch('tt.TimeTracker.imaplib.IMAP4_SSL')
    def test_fetch_emails_to_tasks_sets_due_date_to_today(self, mock_imap_cls, mock_open, mock_exists):
        """
        Regression test: a task created from an imported email must have
        today's date written into its 'due_date' field right away. It used
        to only show up as a default in the GUI's date picker while the
        stored task actually had due_date=None.
        """
        count, error = self._import_one_email(
            mock_imap_cls, mock_open, mock_exists,
            b"Subject: Test Email\r\n\r\nThis is the body.")

        self.assertIsNone(error)
        self.assertEqual(count, 1)

        tasks = self._imported_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]['due_date'], date.today().isoformat())

    @unittest.mock.patch('tt.TimeTracker.os.path.exists')
    @unittest.mock.patch('builtins.open', new_callable=unittest.mock.mock_open)
    @unittest.mock.patch('tt.TimeTracker.imaplib.IMAP4_SSL')
    def test_fetch_emails_to_tasks_drops_the_forwarding_markers(self, mock_imap_cls, mock_open, mock_exists):
        """
        Issue #619. A task made by forwarding a mail to oneself arrives
        called "WG: AW: Angebot Halle 3".

        tt/mail_subject.py is tested on its own; this is the other half of
        the question - that the import calls it at all, and on the subject
        rather than on anything else.
        """
        count, error = self._import_one_email(
            mock_imap_cls, mock_open, mock_exists,
            b"Subject: WG: AW: Angebot Halle 3\r\n\r\nWG: bleibt hier stehen.")

        self.assertIsNone(error)
        self.assertEqual(count, 1)

        tasks = self._imported_tasks()
        self.assertEqual([t['task_name'] for t in tasks], ['Angebot Halle 3'])
        self.assertEqual(tasks[0]['note'], 'WG: bleibt hier stehen.',
                         "the body was treated as a subject line")

    @unittest.mock.patch('tt.TimeTracker.os.path.exists')
    @unittest.mock.patch('builtins.open', new_callable=unittest.mock.mock_open)
    @unittest.mock.patch('tt.TimeTracker.imaplib.IMAP4_SSL')
    def test_fetch_emails_to_tasks_strips_after_decoding_the_header(self, mock_imap_cls, mock_open, mock_exists):
        """
        A subject with an umlaut in it travels encoded, and the marker
        travels inside the encoding with it. Stripping before decoding would
        find nothing to strip and nothing would say so - the task would just
        keep its "WG: ".

        The header below is "WG: Angebot Halle 3 für Prüfung", base64 in
        UTF-8, as any mail program would send it.
        """
        count, error = self._import_one_email(
            mock_imap_cls, mock_open, mock_exists,
            b"Subject: =?utf-8?B?V0c6IEFuZ2Vib3QgSGFsbGUgMyBmw7xyIFByw7xmdW5n?=\r\n"
            b"\r\nBody.")

        self.assertIsNone(error)
        self.assertEqual([t['task_name'] for t in self._imported_tasks()],
                         ['Angebot Halle 3 für Prüfung'])

    @unittest.mock.patch('tt.TimeTracker.os.path.exists')
    @unittest.mock.patch('builtins.open', new_callable=unittest.mock.mock_open)
    @unittest.mock.patch('tt.TimeTracker.imaplib.IMAP4_SSL')
    def test_fetch_emails_to_tasks_reads_a_folded_subject_and_an_html_body(self, mock_imap_cls, mock_open, mock_exists):
        """
        Issue #662. The fold of a long subject went into the task name, and
        a mail with no plain-text part gave an empty note. tt/mail_subject.py
        and tt/mail_body.py are tested on their own; this is that the import
        uses them.
        """
        count, error = self._import_one_email(
            mock_imap_cls, mock_open, mock_exists,
            b"Subject: WG: Bugs | 4711 - Plastic RC\r\n Hinges fail\r\n"
            b"Content-Type: text/html; charset=utf-8\r\n\r\n"
            b"<html><head><style>p{}</style></head><body>"
            b"<p>Bug 4711</p><p>Status: open</p></body></html>\r\n")

        self.assertIsNone(error)
        self.assertEqual(count, 1)
        tasks = self._imported_tasks()
        self.assertEqual(tasks[0]['task_name'], 'Bugs | 4711 - Plastic RC Hinges fail')
        self.assertEqual(tasks[0]['note'], 'Bug 4711\nStatus: open')

    @unittest.mock.patch('tt.TimeTracker.os.path.exists')
    @unittest.mock.patch('builtins.open', new_callable=unittest.mock.mock_open)
    @unittest.mock.patch('tt.TimeTracker.imaplib.IMAP4_SSL')
    def test_fetch_emails_to_tasks_an_empty_subject_is_named_anyway(self, mock_imap_cls, mock_open, mock_exists):
        """A row with no name has nothing to click on."""
        self._import_one_email(mock_imap_cls, mock_open, mock_exists,
                               b"Subject: \r\n\r\nBody.")
        self.assertEqual([t['task_name'] for t in self._imported_tasks()],
                         [_("No Subject")])

    @unittest.mock.patch('tt.TimeTracker.os.path.exists')
    @unittest.mock.patch('builtins.open', new_callable=unittest.mock.mock_open)
    @unittest.mock.patch('tt.TimeTracker.imaplib.IMAP4_SSL')
    def test_fetch_emails_to_tasks_one_odd_message_does_not_stop_the_rest(self, mock_imap_cls, mock_open, mock_exists):
        """
        A charset Python does not know raised, the import stopped half way,
        and the messages it had already imported were never expunged - to be
        imported again on the next run, and on every run after that.
        """
        odd = (b"Subject: =?x-unknown?Q?Gr=F6=DFe?=\r\n"
               b"Content-Type: text/plain; charset=x-unknown\r\n"
               b"Content-Transfer-Encoding: 8bit\r\n\r\nGr\xf6\xdfe")
        plain = b"Subject: Second\r\n\r\nBody."

        count, error = self._import_emails(mock_imap_cls, mock_open, mock_exists,
                                           odd, plain)

        self.assertIsNone(error)
        self.assertEqual(count, 2)
        self.assertTrue(mock_imap_cls.return_value.expunge.called)
        tasks = self._imported_tasks()
        self.assertEqual([(t['task_name'], t['note']) for t in tasks],
                         [('Größe', 'Größe'), ('Second', 'Body.')])

    @unittest.mock.patch('tt.TimeTracker.os.path.exists')
    @unittest.mock.patch('builtins.open', new_callable=unittest.mock.mock_open)
    @unittest.mock.patch('tt.TimeTracker.imaplib.IMAP4_SSL')
    def test_fetch_emails_to_tasks_a_mail_that_cannot_be_parsed_stays_in_the_mailbox(self, mock_imap_cls, mock_open, mock_exists):
        """
        Python's parser itself gives up on a mail nested a thousand levels
        deep. That mail is left where it is; the others still come in, and
        are still deleted from the mailbox afterwards.
        """
        real_parse = email.message_from_bytes

        def parse(raw, *args, **kwargs):
            if b'Subject: Deep' in raw:
                raise RecursionError('maximum recursion depth exceeded')
            return real_parse(raw, *args, **kwargs)

        with unittest.mock.patch('tt.TimeTracker.email.message_from_bytes', side_effect=parse):
            count, error = self._import_emails(
                mock_imap_cls, mock_open, mock_exists,
                b"Subject: First\r\n\r\nOne.", b"Subject: Deep\r\n\r\nx",
                b"Subject: Last\r\n\r\nThree.")

        self.assertIsNone(error)
        self.assertEqual(count, 2)
        self.assertEqual([t['task_name'] for t in self._imported_tasks()], ['First', 'Last'])
        mock_mail = mock_imap_cls.return_value
        deleted = [c.args[0] for c in mock_mail.store.call_args_list]
        self.assertEqual(deleted, [b'1', b'3'])
        self.assertTrue(mock_mail.expunge.called)

    # --- issue #667: a mail server that does not answer ---------------------

    TIMED_OUT = _("The mail server did not answer in time. Check the server "
                  "address and the internet connection.")

    @unittest.mock.patch('tt.TimeTracker.os.path.exists')
    @unittest.mock.patch('builtins.open', new_callable=unittest.mock.mock_open)
    @unittest.mock.patch('tt.TimeTracker.imaplib.IMAP4_SSL')
    def test_fetch_emails_to_tasks_a_connection_that_never_opens_gives_up(self, mock_imap_cls, mock_open, mock_exists):
        """
        A name lookup that never answers - no network, or DNS packets
        dropped - is not covered by imaplib's own timeout, and left the
        window waiting for good behind its spinner.
        """
        released = threading.Event()
        self.addCleanup(released.set)      # lets the abandoned thread finish
        # Bounded, so that without the deadline this fails rather than hangs.
        mock_imap_cls.side_effect = lambda *args, **kwargs: released.wait(10)
        started = time.monotonic()
        with unittest.mock.patch.object(TimeTracker, 'IMAP_CONNECT_DEADLINE', 0.3):
            count, error = self._import_emails(mock_imap_cls, mock_open, mock_exists,
                                               b"Subject: Never fetched\r\n\r\nx")
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual((count, error), (0, self.TIMED_OUT))
        self.assertEqual(self._imported_tasks(), [])

    @unittest.mock.patch('tt.TimeTracker.os.path.exists')
    @unittest.mock.patch('builtins.open', new_callable=unittest.mock.mock_open)
    @unittest.mock.patch('tt.TimeTracker.imaplib.IMAP4_SSL')
    def test_fetch_emails_to_tasks_every_read_after_it_is_bounded_too(self, mock_imap_cls, mock_open, mock_exists):
        """A server that answers and then falls silent: imaplib's timeout covers that."""
        self._import_emails(mock_imap_cls, mock_open, mock_exists, b"Subject: One\r\n\r\nx")
        mock_imap_cls.assert_called_once_with('imap.example.com', 993,
                                              timeout=TimeTracker.IMAP_SOCKET_TIMEOUT,
                                              ssl_context=unittest.mock.ANY)

    @unittest.mock.patch('tt.TimeTracker.os.path.exists')
    @unittest.mock.patch('builtins.open', new_callable=unittest.mock.mock_open)
    @unittest.mock.patch('tt.TimeTracker.imaplib.IMAP4')
    def test_fetch_emails_to_tasks_without_ssl_as_well(self, mock_imap_cls, mock_open, mock_exists):
        self.EMAIL_CONFIG = json.dumps({"email": {
            "enabled": True, "imap_server": "imap.example.com", "imap_port": 143,
            "user": "user@example.com", "password": "secret", "use_ssl": False}})
        released = threading.Event()
        self.addCleanup(released.set)
        # Bounded, so that without the deadline this fails rather than hangs.
        mock_imap_cls.side_effect = lambda *args, **kwargs: released.wait(10)
        started = time.monotonic()
        with unittest.mock.patch.object(TimeTracker, 'IMAP_CONNECT_DEADLINE', 0.3):
            count, error = self._import_emails(mock_imap_cls, mock_open, mock_exists,
                                               b"Subject: Never fetched\r\n\r\nx")
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual((count, error), (0, self.TIMED_OUT))
        mock_imap_cls.assert_called_once_with('imap.example.com', 143,
                                              timeout=TimeTracker.IMAP_SOCKET_TIMEOUT)

    @unittest.mock.patch('tt.TimeTracker.os.path.exists')
    @unittest.mock.patch('builtins.open', new_callable=unittest.mock.mock_open)
    @unittest.mock.patch('tt.TimeTracker.imaplib.IMAP4_SSL')
    def test_fetch_emails_to_tasks_a_server_that_falls_silent_half_way(self, mock_imap_cls, mock_open, mock_exists):
        """
        What was imported stays imported and is counted; the dead connection
        is closed rather than logged out of, which could hang again.
        """
        mock_mail = mock_imap_cls.return_value
        first = b"Subject: First\r\n\r\nOne."
        self._import_emails(mock_imap_cls, mock_open, mock_exists, first)   # sets up the mocks
        self.tracker.delete_task(self.tracker.HIDDEN_PROJECT, 'First')
        mock_mail.reset_mock()
        mock_mail.search.return_value = ("OK", [b"1 2"])
        mock_mail.fetch.side_effect = [("OK", [(None, first)]), TimeoutError('timed out')]

        count, error = self.tracker.fetch_emails_to_tasks()

        self.assertEqual((count, error), (1, self.TIMED_OUT))
        self.assertEqual([t['task_name'] for t in self._imported_tasks()], ['First'])
        self.assertEqual([c.args[0] for c in mock_mail.store.call_args_list], [b'1'])
        mock_mail.shutdown.assert_called_once_with()
        mock_mail.expunge.assert_not_called()
        mock_mail.logout.assert_not_called()

    @unittest.mock.patch('tt.TimeTracker.os.path.exists')
    @unittest.mock.patch('builtins.open', new_callable=unittest.mock.mock_open)
    @unittest.mock.patch('tt.TimeTracker.imaplib.IMAP4_SSL')
    def test_fetch_emails_to_tasks_leaves_out_what_a_broken_off_run_flagged(self, mock_imap_cls, mock_open, mock_exists):
        """
        A run that broke off flagged what it had imported, but never got to
        expunge it. Searching for everything would import those again.
        """
        self._import_emails(mock_imap_cls, mock_open, mock_exists, b"Subject: One\r\n\r\nx")
        mock_imap_cls.return_value.search.assert_called_once_with(None, "UNDELETED")

    def test_promote_task_to_project_name_conflict(self):
        """Tests that promoting fails if a main project with the same name already exists."""
        self.tracker.add_main_project("Source Main")
        self.tracker.add_task("Source Main", "Existing Name")
        self.tracker.add_main_project("Existing Name") # This is the conflict

        success, msg = self.tracker.promote_task_to_project("Source Main", "Existing Name")
        self.assertFalse(success)
        self.assertEqual(msg, _("A main project named '{name}' already exists.").format(name="Existing Name"))

    def test_demote_main_project_success(self):
        """Tests demoting a main project to a sub-project successfully."""
        # Setup: Main project to be demoted with two sub-projects
        self.tracker.add_main_project("Old Main")
        self.tracker.add_task("Old Main", "Sub 1")
        self.tracker.start_work("Old Main", "Sub 1") # Entry 1
        self.tracker.stop_work()
        self.tracker.add_task("Old Main", "Sub 2")
        self.tracker.start_work("Old Main", "Sub 2") # Entry 2
        self.tracker.stop_work()

        # Setup: New parent project
        self.tracker.add_main_project("New Parent")

        success, msg = self.tracker.demote_main_project("Old Main", "New Parent")
        self.assertTrue(success)
        self.assertIn("demoted", msg)

        # 1. Check if old main project is gone
        main_projects = [p['main_project_name'] for p in self.tracker.list_main_projects()]
        self.assertNotIn("Old Main", main_projects)

        # 2. Check if new task exists under the new parent
        new_parent_tasks = [t['task_name'] for t in self.tracker.list_tasks("New Parent")]
        self.assertIn("Old Main", new_parent_tasks)

        # 3. Check if all time entries were consolidated
        new_parent_project_data = next(p for p in self.tracker.data["projects"] if p["main_project_name"] == "New Parent")
        newly_demoted_task = next(t for t in new_parent_project_data["tasks"] if t["task_name"] == "Old Main")
        self.assertEqual(len(newly_demoted_task["time_entries"]), 2)

    def test_demote_main_project_name_conflict(self):
        """Tests that demoting succeeds even if a task with the same name already exists in the parent."""
        self.tracker.add_main_project("To Demote")
        self.tracker.add_main_project("Parent")
        self.tracker.add_task("Parent", "To Demote") # Name conflict
        success, msg = self.tracker.demote_main_project("To Demote", "Parent")
        self.assertTrue(success)
        self.assertIn("was demoted", msg)

    def test_list_completed_main_projects(self):
        """Tests listing main projects with only closed or no sub-projects."""
        # 1. Empty main project -> Should be listed
        self.tracker.add_main_project("Empty Main")

        # 2. Main with only closed sub-projects -> Should be listed
        self.tracker.add_main_project("Closed Main")
        self.tracker.add_task("Closed Main", "Sub 1")
        self.tracker.close_task("Closed Main", "Sub 1")

        # 3. Main with open sub-project -> Should NOT be listed
        self.tracker.add_main_project("Open Main")
        self.tracker.add_task("Open Main", "Sub 2") # Open by default

        # 4. Main with mixed sub-projects -> Should NOT be listed
        self.tracker.add_main_project("Mixed Main")
        self.tracker.add_task("Mixed Main", "Closed Sub")
        self.tracker.close_task("Mixed Main", "Closed Sub")
        self.tracker.add_task("Mixed Main", "Open Sub")

        completed_list = self.tracker.list_completed_main_projects()
        
        self.assertIn("Empty Main", completed_list)
        self.assertIn("Closed Main", completed_list)
        self.assertNotIn("Open Main", completed_list)
        self.assertNotIn("Mixed Main", completed_list)

    # --- Time Tracking Method Tests ---
    
    def _create_mock_project_with_task(self, main_name, task_name):
        """Helper function to set up a project for time tracking tests."""
        self.tracker.add_main_project(main_name)
        self.tracker.add_task(main_name, task_name)

    def test_start_work_success(self):
        """Tests the successful start of a work session."""
        self._create_mock_project_with_task("Work Test", "Task X")
        success = self.tracker.start_work("Work Test", "Task X")
        self.assertTrue(success)
        
        entries = self.tracker.data["projects"][0]["tasks"][0]["time_entries"]
        self.assertEqual(len(entries), 1)
        self.assertIn("start_time", entries[0])
        self.assertNotIn("end_time", entries[0])
        
    def test_start_work_main_not_found(self):
        """Tests starting work on a non-existent main project."""
        self.assertFalse(self.tracker.start_work("Non Existent", "Task"))

    def test_start_work_invalid_target_does_not_stop_previous(self):
        """
        Regression test: trying to start work on a task/project that does
        not exist must not stop whatever session is currently running. It
        used to unconditionally stop the previous session before even
        checking whether the new target existed.
        """
        self._create_mock_project_with_task("P1", "T1")
        self.tracker.start_work("P1", "T1")

        success = self.tracker.start_work("P1", "Nonexistent Task")
        self.assertFalse(success)

        entries = self.tracker.data["projects"][0]["tasks"][0]["time_entries"]
        self.assertEqual(len(entries), 1)
        self.assertNotIn("end_time", entries[0])

    def test_start_work_stops_previous(self):
        """Tests if a running session is stopped when a new one is started."""
        self._create_mock_project_with_task("P1", "T1") # Initially at index 0
        self._create_mock_project_with_task("P2", "T2") # Initially at index 1
        
        # Start T1
        self.tracker.start_work("P1", "T1")
        # Start T2 (should stop T1 and move P2 to the front)
        self.tracker.start_work("P2", "T2")
        
        # After starting T2, P2 is at index 0, P1 is at index 1.
        
        # Check if T1 (in P1 at index 1) has an end_time entry
        t1_entry = self.tracker.data["projects"][1]["tasks"][0]["time_entries"][0]
        self.assertIn("end_time", t1_entry)
        
        # Check if T2 (in P2 at index 0) only has a start_time
        self.assertNotIn("end_time", self.tracker.data["projects"][0]["tasks"][0]["time_entries"][0])

    def test_start_work_reorders_projects(self):
        """Tests that starting work moves the project and sub-project to the top."""
        # Setup: P1 with S1, S2. P2 with S3.
        self.tracker.add_main_project("P1")
        self.tracker.add_task("P1", "S1")
        self.tracker.add_task("P1", "S2") # P1 tasks: [S1, S2]
        self.tracker.add_main_project("P2")
        self.tracker.add_task("P2", "S3") # Main projects: [P1, P2]

        # Action 1: Start work on P1, S2. This moves S2 to the top of P1's sub-projects.
        # Main project order should not change as P1 is already at the top.
        self.tracker.start_work("P1", "S2")
        self.assertEqual([p['main_project_name'] for p in self.tracker.data['projects']], ["P1", "P2"])
        self.assertEqual([sp['task_name'] for sp in self.tracker._get_project("P1")['tasks']], ["S2", "S1"])

        # Action 2: Start work on P2, S3. This moves P2 to the top of the main projects list.
        self.tracker.start_work("P2", "S3")
        self.assertEqual([p['main_project_name'] for p in self.tracker.data['projects']], ["P2", "P1"])

    def test_ordering_holds_when_the_clock_cannot_tell_two_starts_apart(self):
        """
        `datetime.now()` resolves to about 16 milliseconds on Windows, so two
        starts in quick succession land on the same value there and the
        most-recently-used order comes out backwards - the older one stays in
        front. Frozen here so the property is checked everywhere, not only on
        the platform coarse enough to expose it.
        """
        from datetime import datetime as _real
        import tt.TimeTracker as module

        frozen = _real(2026, 8, 12, 17, 54, 6, 534224)

        class Stopped(_real):
            @classmethod
            def now(cls, tz=None):
                return frozen

        self.tracker.add_main_project("P1")
        self.tracker.add_task("P1", "T1")
        self.tracker.add_main_project("P2")
        self.tracker.add_task("P2", "T2")

        original = module.datetime
        module.datetime = Stopped
        try:
            self.tracker.start_work("P1", "T1")
            self.tracker.start_work("P2", "T2")
        finally:
            module.datetime = original

        self.assertEqual([p['main_project_name'] for p in self.tracker.data['projects']],
                         ["P2", "P1"],
                         "the more recent start did not come first")
        stamps = [p['last_started'] for p in self.tracker.data['projects']]
        self.assertGreater(stamps[0], stamps[1],
                           "two starts share a timestamp, so nothing orders them")
        self.assertIn("end_time",
                      self.tracker._get_task("P1", "T1")['time_entries'][0],
                      "the previous session was left running")

    def test_a_clock_that_steps_backwards_does_not_reorder_the_past(self):
        """An NTP correction or a daylight-saving change moves it back."""
        from datetime import datetime as _real, timedelta as _delta
        import tt.TimeTracker as module

        self.tracker.add_main_project("P1")
        self.tracker.add_task("P1", "T1")
        self.tracker.add_main_project("P2")
        self.tracker.add_task("P2", "T2")
        self.tracker.start_work("P1", "T1")

        earlier = _real.now() - _delta(hours=2)

        class WoundBack(_real):
            @classmethod
            def now(cls, tz=None):
                return earlier

        original = module.datetime
        module.datetime = WoundBack
        try:
            self.tracker.start_work("P2", "T2")
        finally:
            module.datetime = original

        self.assertEqual([p['main_project_name'] for p in self.tracker.data['projects']],
                         ["P2", "P1"],
                         "the later start was filed behind the earlier one")

    def test_start_work_records_last_started(self):
        """Starting work stamps the task and its project, not just their position."""
        self.tracker.add_main_project("P1")
        self.tracker.add_task("P1", "T1")
        self.tracker.start_work("P1", "T1")

        task = self.tracker._get_task("P1", "T1")
        entry_start = task["time_entries"][-1]["start_time"]

        self.assertEqual(task["last_started"], entry_start)
        self.assertEqual(self.tracker._get_project("P1")["last_started"], entry_start)

    def test_ordering_is_derivable_from_last_started(self):
        """
        The property a future sync rests on: the most-recently-used order is a
        function of last_started, not of where an item happens to sit in the
        array. Two machines that agree on last_started therefore arrive at the
        same order without ever exchanging positions - which is what makes the
        ordering reconcilable at all.
        """
        self.tracker.add_main_project("P1")
        self.tracker.add_task("P1", "T1")
        self.tracker.add_task("P1", "T2")
        self.tracker.add_main_project("P2")
        self.tracker.add_task("P2", "T3")

        self.tracker.start_work("P1", "T2")
        self.tracker.start_work("P2", "T3")
        self.tracker.start_work("P1", "T1")

        expected_projects = [p["main_project_name"] for p in self.tracker.data["projects"]]
        expected_tasks = [t["task_name"] for t in self.tracker._get_project("P1")["tasks"]]

        # Scramble the stored order, then rebuild it from last_started alone.
        self.tracker.data["projects"].reverse()
        self.tracker._get_project("P1")["tasks"].reverse()
        self.tracker._sort_by_last_started(self.tracker.data["projects"])
        self.tracker._sort_by_last_started(self.tracker._get_project("P1")["tasks"])

        self.assertEqual(
            [p["main_project_name"] for p in self.tracker.data["projects"]],
            expected_projects,
        )
        self.assertEqual(
            [t["task_name"] for t in self.tracker._get_project("P1")["tasks"]],
            expected_tasks,
        )

    def test_never_started_items_sort_last_in_creation_order(self):
        """
        A project nobody has worked on has no last_started to sort by. It goes
        to the end, and among such projects creation order survives - which is
        where an unstarted project sat before the switch too.
        """
        self.tracker.add_main_project("Never A")
        self.tracker.add_main_project("Worked")
        self.tracker.add_task("Worked", "T")
        self.tracker.add_main_project("Never B")

        self.tracker.start_work("Worked", "T")

        self.assertEqual(
            [p["main_project_name"] for p in self.tracker.data["projects"]],
            ["Worked", "Never A", "Never B"],
        )

    def test_stop_work_success(self):
        """Tests the successful stopping of work."""
        self._create_mock_project_with_task("P1", "T1")
        self.tracker.start_work("P1", "T1")
        
        success = self.tracker.stop_work()
        self.assertTrue(success)
        
        entry = self.tracker.data["projects"][0]["tasks"][0]["time_entries"][0]
        self.assertIn("end_time", entry)
        
    def test_stop_work_no_active_session(self):
        """Tests stopping when no active session is running."""
        self._create_mock_project_with_task("P1", "T1")
        
        # Stop without having started before
        success = self.tracker.stop_work()
        self.assertFalse(success)
        
        # Start and stop
        self.tracker.start_work("P1", "T1")
        self.tracker.stop_work()
        
        # Stop again
        success = self.tracker.stop_work()
        self.assertFalse(success)

    def test_get_current_work(self):
        """Tests retrieving the current working project."""
        # Case 1: No active work
        self.assertIsNone(self.tracker.get_current_work())

        # Case 2: Start work
        self._create_mock_project_with_task("Main", "Sub")
        self.tracker.start_work("Main", "Sub")
        
        current_work = self.tracker.get_current_work()
        self.assertIsNotNone(current_work)
        self.assertEqual(current_work["main_project_name"], "Main")
        self.assertEqual(current_work["task_name"], "Sub")
        self.assertIn("start_time", current_work)

        # Case 3: Stop work
        self.tracker.stop_work()
        self.assertIsNone(self.tracker.get_current_work())
        
    # --- Inactivity Method Tests ---

    def test_list_inactive_tasks(self):
        """Tests listing inactive sub-projects."""
        now = datetime.now()
        
        # P1: Active project (started 1 week ago, stopped 1 day ago) -> should NOT be listed
        self._create_mock_project_with_task("P1_Active", "T1_Recent")
        self.tracker.data["projects"][0]["tasks"][0]["time_entries"].append({
            "start_time": (now - timedelta(weeks=1)).isoformat(),
            "end_time": (now - timedelta(days=1)).isoformat()
        })
        self.tracker._save_data()

        # P2: Inactive project (stopped 5 weeks ago) -> should be listed (at 4 weeks threshold)
        self._create_mock_project_with_task("P2_Inactive", "T2_Old")
        self.tracker.data["projects"][1]["tasks"][0]["time_entries"].append({
            "start_time": (now - timedelta(weeks=5, days=1)).isoformat(),
            "end_time": (now - timedelta(weeks=5)).isoformat()
        })
        self.tracker._save_data()

        # P3: Running project (should be ignored)
        self._create_mock_project_with_task("P3_Running", "T3_Open")
        self.tracker.data["projects"][2]["tasks"][0]["time_entries"].append({
            "start_time": (now - timedelta(days=1)).isoformat()
        })
        self.tracker._save_data()

        # P4: 'done' task, inactive for 5 weeks -> SHOULD be listed (not yet closed).
        self._create_mock_project_with_task("P4_Done", "T4_Done")
        self.tracker.data["projects"][3]["tasks"][0]["time_entries"].append({
            "start_time": (now - timedelta(weeks=5, days=1)).isoformat(),
            "end_time": (now - timedelta(weeks=5)).isoformat()
        })
        self.tracker._save_data()
        self.tracker.data["projects"][3]["tasks"][0]["status"] = self.tracker.STATUS_DONE
        self.tracker._save_data()

        # P5: 'closed' task, inactive for 5 weeks -> should NOT be listed (already archived).
        self._create_mock_project_with_task("P5_Closed", "T5_Closed")
        self.tracker.data["projects"][4]["tasks"][0]["time_entries"].append({
            "start_time": (now - timedelta(weeks=5, days=1)).isoformat(),
            "end_time": (now - timedelta(weeks=5)).isoformat()
        })
        self.tracker._save_data()
        self.tracker.data["projects"][4]["tasks"][0]["status"] = self.tracker.STATUS_CLOSED
        self.tracker._save_data()

        # P6: inactive for 5 weeks but due today -> should NOT be listed (still scheduled).
        self._create_mock_project_with_task("P6_DueToday", "T6_DueToday")
        self.tracker.data["projects"][5]["tasks"][0]["time_entries"].append({
            "start_time": (now - timedelta(weeks=5, days=1)).isoformat(),
            "end_time": (now - timedelta(weeks=5)).isoformat()
        })
        self.tracker._save_data()
        self.tracker.data["projects"][5]["tasks"][0]["due_date"] = date.today().isoformat()
        self.tracker._save_data()

        # P7: inactive for 5 weeks but due in the future -> should NOT be listed (still scheduled).
        self._create_mock_project_with_task("P7_DueFuture", "T7_DueFuture")
        self.tracker.data["projects"][6]["tasks"][0]["time_entries"].append({
            "start_time": (now - timedelta(weeks=5, days=1)).isoformat(),
            "end_time": (now - timedelta(weeks=5)).isoformat()
        })
        self.tracker._save_data()
        self.tracker.data["projects"][6]["tasks"][0]["due_date"] = (date.today() + timedelta(days=7)).isoformat()
        self.tracker._save_data()

        # P8: inactive for 5 weeks and overdue (due date in the past) -> SHOULD still be listed.
        self._create_mock_project_with_task("P8_Overdue", "T8_Overdue")
        self.tracker.data["projects"][7]["tasks"][0]["time_entries"].append({
            "start_time": (now - timedelta(weeks=5, days=1)).isoformat(),
            "end_time": (now - timedelta(weeks=5)).isoformat()
        })
        self.tracker._save_data()
        self.tracker.data["projects"][7]["tasks"][0]["due_date"] = (date.today() - timedelta(days=1)).isoformat()
        self.tracker._save_data()

        # Save to ensure data consistency
        self.tracker._save_data()

        # Test with 4 weeks inactivity threshold
        inactive_list = self.tracker.list_inactive_tasks(inactive_weeks=4)

        # Expectation: P2_Inactive (open), P4_Done ('done') and P8_Overdue should be listed;
        # P5_Closed ('closed') must stay excluded, as must P6_DueToday and P7_DueFuture
        # since they are still actively scheduled (due date today or in the future).
        task_names = {item['task_name'] for item in inactive_list}
        self.assertEqual(task_names, {"T2_Old", "T4_Done", "T8_Overdue"})

        # Test with 6 weeks inactivity threshold (should be empty)
        inactive_list_6w = self.tracker.list_inactive_tasks(inactive_weeks=6)
        self.assertEqual(len(inactive_list_6w), 0)

    def _never_worked_on(self, name, due_date=None, status=None):
        """A task with no time entries at all, optionally overdue."""
        self._create_mock_project_with_task("MP_" + name, name)
        task = self.tracker.data["projects"][-1]["tasks"][0]
        task["time_entries"] = []
        if due_date is not None:
            task["due_date"] = due_date.isoformat()
        if status is not None:
            task["status"] = status
        # Written out: every method that changes the document reads the file
        # back first, so a fixture only built in memory is discarded by the
        # next call rather than being what the test set up.
        self.tracker._save_data()
        return task

    def test_a_task_never_worked_on_is_listed_once_its_due_date_is_that_old(self):
        """
        The second way a task can look abandoned: nobody ever started it and
        the day it was wanted has long gone.
        """
        today = date.today()
        self._never_worked_on("LongOverdue", due_date=today - timedelta(weeks=6))

        listed = self.tracker.list_inactive_tasks(inactive_weeks=4)

        self.assertEqual({item["task_name"] for item in listed}, {"LongOverdue"})
        self.assertIsNone(listed[0]["last_activity"],
                          "there is no activity to report, and none should be invented")
        self.assertEqual(listed[0]["due_date"], (today - timedelta(weeks=6)).isoformat(),
                         "the due date is why it is here, so it has to come with it")

    def test_both_conditions_are_needed_not_either(self):
        """
        The point of the rule. Each of these fails exactly one half of it and
        must therefore stay out - a task with no due date says nothing about
        when it was last wanted, and one that came due this week is late
        rather than abandoned.
        """
        today = date.today()
        self._never_worked_on("NoDueDate")
        self._never_worked_on("DueLastWeek", due_date=today - timedelta(weeks=1))
        self._never_worked_on("DueToday", due_date=today)
        self._never_worked_on("DueNextMonth", due_date=today + timedelta(weeks=4))

        listed = self.tracker.list_inactive_tasks(inactive_weeks=4)

        self.assertEqual(listed, [], [item["task_name"] for item in listed])

    def test_the_due_date_is_measured_against_the_same_threshold(self):
        """
        "As far back as the setting" means exactly that: a due date on the
        threshold counts, the day after it does not - and raising the setting
        pushes both out again.
        """
        today = date.today()
        self._never_worked_on("OnTheLine", due_date=today - timedelta(weeks=4))
        self._never_worked_on("ADayShort", due_date=today - timedelta(weeks=4) + timedelta(days=1))

        listed = self.tracker.list_inactive_tasks(inactive_weeks=4)
        self.assertEqual({item["task_name"] for item in listed}, {"OnTheLine"})

        self.assertEqual(self.tracker.list_inactive_tasks(inactive_weeks=6), [],
                         "a longer threshold has to exclude both")

    def test_a_task_never_worked_on_obeys_the_same_status_rules(self):
        """
        Closed means archived and out, whichever route put the task in this
        list; 'done' stays, because it may still need closing.
        """
        long_ago = date.today() - timedelta(weeks=8)
        self._never_worked_on("Closed", due_date=long_ago,
                              status=self.tracker.STATUS_CLOSED)
        self._never_worked_on("Done", due_date=long_ago,
                              status=self.tracker.STATUS_DONE)

        listed = self.tracker.list_inactive_tasks(inactive_weeks=4)

        self.assertEqual({item["task_name"] for item in listed}, {"Done"})

    def test_a_task_never_worked_on_can_be_closed_from_the_list(self):
        """
        The list exists to be acted on, and the button needs the same handle
        every other entry carries.
        """
        self._never_worked_on("Forgotten", due_date=date.today() - timedelta(weeks=9))

        listed = self.tracker.list_inactive_tasks(inactive_weeks=4)

        self.assertIsNotNone(listed[0]["id"])
        self.assertTrue(self.tracker.close_task("MP_Forgotten", "Forgotten",
                                                task_id=listed[0]["id"]))
        self.assertEqual(self.tracker.list_inactive_tasks(inactive_weeks=4), [])

    def test_a_task_that_was_worked_on_still_reports_its_activity(self):
        """
        The original route into the list is untouched, and now carries the due
        date alongside - the two kinds sit in one list and are told apart by
        whether there is a timestamp.
        """
        now = datetime.now()
        due = date.today() - timedelta(weeks=2)
        self._create_mock_project_with_task("MP_Dropped", "Dropped")
        task = self.tracker.data["projects"][-1]["tasks"][0]
        task["due_date"] = due.isoformat()
        task["time_entries"].append({
            "start_time": (now - timedelta(weeks=5, days=1)).isoformat(),
            "end_time": (now - timedelta(weeks=5)).isoformat(),
        })

        listed = self.tracker.list_inactive_tasks(inactive_weeks=4)

        self.assertEqual(len(listed), 1)
        self.assertIsNotNone(listed[0]["last_activity"])
        self.assertEqual(listed[0]["due_date"], due.isoformat())

    def test_list_inactive_main_projects(self):
        """Tests listing inactive main projects."""
        now = datetime.now()
        
        # P1: Active main project (last activity 1 day ago) -> should NOT be listed
        self.tracker.add_main_project("P1_Active")
        self.tracker.add_task("P1_Active", "T1_Recent")
        self.tracker.data["projects"][0]["tasks"][0]["time_entries"].append({
            "start_time": (now - timedelta(days=2)).isoformat(),
            "end_time": (now - timedelta(days=1)).isoformat()
        })
        self.tracker._save_data()

        # P2: Inactive main project (last activity 5 weeks ago) -> should be listed (at 4 weeks threshold)
        self.tracker.add_main_project("P2_Inactive")
        self.tracker.add_task("P2_Inactive", "T2_Old")
        self.tracker.data["projects"][1]["tasks"][0]["time_entries"].append({
            "start_time": (now - timedelta(weeks=5, days=1)).isoformat(),
            "end_time": (now - timedelta(weeks=5)).isoformat()
        })
        self.tracker._save_data()

        # P3: Running main project (contains an open sub-entry) -> should be ignored
        self.tracker.add_main_project("P3_Running")
        self.tracker.add_task("P3_Running", "T3_Open")
        self.tracker.data["projects"][2]["tasks"][0]["time_entries"].append({
            "start_time": (now - timedelta(days=1)).isoformat()
        })
        self.tracker._save_data()
        
        # P4: Empty main project (no activity) -> should be ignored
        self.tracker.add_main_project("P4_Empty")

        # Save to ensure data consistency
        self.tracker._save_data()
        
        # Test with 4 weeks inactivity threshold
        inactive_list = self.tracker.list_inactive_main_projects(inactive_weeks=4)
        
        # Expectation: Only P2_Inactive should be listed
        self.assertEqual(len(inactive_list), 1)
        self.assertEqual(inactive_list[0]['main_project'], "P2_Inactive")
        
        # Test with 6 weeks inactivity threshold (should be empty)
        inactive_list_6w = self.tracker.list_inactive_main_projects(inactive_weeks=6)
        self.assertEqual(len(inactive_list_6w), 0)
    # --- Report Method Tests ---

    def test_generate_daily_report_formatting(self):
        """Tests report generation, especially comma formatting and summation."""
        
        now = datetime.now()
        today_date = now.date()
        
        # P1: 1.5 hours today
        self._create_mock_project_with_task("Report P1", "R_Sub1")
        self.tracker.data["projects"][0]["tasks"][0]["time_entries"].append({
            "start_time": now.replace(hour=8, minute=0, second=0, microsecond=0).isoformat(),
            "end_time": now.replace(hour=9, minute=30, second=0, microsecond=0).isoformat()
        })
        self.tracker._save_data()
        
        # P2: 2.0 hours today
        self._create_mock_project_with_task("Report P2", "R_Sub2")
        self.tracker.data["projects"][1]["tasks"][0]["time_entries"].append({
            "start_time": now.replace(hour=10, minute=0, second=0, microsecond=0).isoformat(),
            "end_time": now.replace(hour=12, minute=0, second=0, microsecond=0).isoformat()
        })
        self.tracker._save_data()
        
        # P3: Entry for yesterday (should be ignored)
        yesterday = now - timedelta(days=1)
        self._create_mock_project_with_task("Report P3", "R_Sub3_Old")
        self.tracker.data["projects"][2]["tasks"][0]["time_entries"].append({
            "start_time": yesterday.replace(hour=8, minute=0, second=0, microsecond=0).isoformat(),
            "end_time": yesterday.replace(hour=9, minute=0, second=0, microsecond=0).isoformat()
        })
        self.tracker._save_data()
        
        report = self.tracker.generate_daily_report(today_date)
        
        # Expected total time: 1.5 + 2.0 = 3.5 hours

        # Check for correct comma formatting of hours
        self.assertIn(_("- {name}: {hours} hours").format(name="R_Sub1", hours="1,500"), report)
        self.assertIn(_("- {name}: {hours} hours").format(name="R_Sub2", hours="2,000"), report)
        self.assertIn(_("**Total Daily Time: {hours} hours**").format(hours="3,500"), report)
        
        # Check if P3 was ignored
        self.assertNotIn("R_Sub3_Old", report)

        # Check the overall structure
        self.assertTrue(report.startswith(_("# Daily Time Report: {date}\n").format(date=today_date.strftime('%Y-%m-%d')).strip()))
        self.assertIn(_("## {name} ({hours} hours)").format(name="Report P1", hours="1,500"), report)
        self.assertIn(_("## {name} ({hours} hours)").format(name="Report P2", hours="2,000"), report)
        
    def test_generate_date_range_report(self):
        """Tests report generation for a date range."""
        
        # Setup: Create entries on different days
        day1 = datetime(2025, 10, 20)
        day2 = datetime(2025, 10, 22)
        day_outside = datetime(2025, 10, 25)

        # P1: 1 hour on day 1
        self._create_mock_project_with_task("Range P1", "R_Sub1")
        self.tracker.data["projects"][0]["tasks"][0]["time_entries"].append({
            "start_time": day1.replace(hour=9).isoformat(),
            "end_time": day1.replace(hour=10).isoformat()
        })
        self.tracker._save_data()
        
        # P2: 2 hours on day 2
        self._create_mock_project_with_task("Range P2", "R_Sub2")
        self.tracker.data["projects"][1]["tasks"][0]["time_entries"].append({
            "start_time": day2.replace(hour=11).isoformat(),
            "end_time": day2.replace(hour=13).isoformat()
        })
        self.tracker._save_data()
        
        # P3: Entry outside the range (should be ignored)
        self._create_mock_project_with_task("Range P3", "R_Sub3_Outside")
        self.tracker.data["projects"][2]["tasks"][0]["time_entries"].append({
            "start_time": day_outside.replace(hour=9).isoformat(),
            "end_time": day_outside.replace(hour=10).isoformat()
        })
        self.tracker._save_data()
        
        # Test: Generate report for the range from day 1 to day 2
        start_date = day1.date()
        end_date = day2.date()
        report = self.tracker.generate_date_range_report(start_date, end_date)
        
        # Expected total time: 1 + 2 = 3 hours
        # 1h = 0.025 DLP; 2h = 0.050 DLP; 3h = 0.075 DLP
        
        # Use _format_duration to get the expected string in the correct language
        dur_1h = self.tracker._format_duration(timedelta(hours=1))
        dur_2h = self.tracker._format_duration(timedelta(hours=2))
        dur_3h = self.tracker._format_duration(timedelta(hours=3))

        self.assertIn(f"## Range P1 ({dur_1h})", report)
        self.assertIn(f"## Range P2 ({dur_2h})", report)
        self.assertNotIn("Range P3", report)
        self.assertIn(_("\n**Total Time in Period: {total_time}**").format(total_time=dur_3h), report)
        self.assertTrue(report.startswith(_("# Time Report: {start_date} to {end_date}\n").format(start_date=start_date.strftime('%Y-%m-%d'), end_date=end_date.strftime('%Y-%m-%d')).strip()))

    def test_generate_task_report(self):
        """Tests the detailed report generation for a single task."""
        main_proj = "Detailed Report Main"
        task_name = "Detailed Report Sub"
        self._create_mock_project_with_task(main_proj, task_name)

        # Entry 1: Yesterday
        # Use fixed dates to make weekday predictable. 2025-11-03 is a Monday.
        day1 = datetime(2025, 11, 3, 10, 0, 0) # Monday
        entry1_start = day1
        entry1_end = day1 + timedelta(hours=1, minutes=30) # 1.5 hours
        
        # Entry 2: A Tuesday
        day2 = datetime(2025, 11, 4, 14, 0, 0) # Tuesday
        entry2_start = day2
        entry2_end = day2 + timedelta(hours=1) # 1 hour

        # Manually add entries to control times precisely
        task_data = self.tracker.data["projects"][0]["tasks"][0]
        task_data["time_entries"].append({
            "start_time": entry1_start.isoformat(),
            "end_time": entry1_end.isoformat()
        })
        task_data["time_entries"].append({
            "start_time": entry2_start.isoformat(),
            "end_time": entry2_end.isoformat()
        })
        self.tracker._save_data()

        report = self.tracker.generate_task_report(main_proj, task_name)

        # Check for key information
        self.assertIn(f"# {_('Detailed Report for Task')}: {task_name}", report)
        self.assertIn(f"{_('Part of Main Project')}: {main_proj}", report)
        self.assertIn(f"**{_('Total recorded time')}:** 2:30:00", report)
        self.assertIn(f"**{_('Total work sessions')}:** 2", report)
        self.assertIn(f"**{_('Average session duration')}:** 1:15:00", report)
        self.assertIn(f"## {_('Weekday Distribution')}", report)
        self.assertIn(f"- **{_('Monday')}**: 1:30:00 (60.0%)", report) # 1.5h of 2.5h total
        self.assertIn(f"- **{_('Tuesday')}**: 1:00:00 (40.0%)", report) # 1h of 2.5h total
        self.assertIn(f"### {day1.strftime('%Y-%m-%d')}", report)
        self.assertIn(f"### {day2.strftime('%Y-%m-%d')}", report)
        self.assertIn(f"({_('Duration')}: 1:30:00)", report)
        self.assertIn(f"({_('Duration')}: 1:00:00)", report)

    def test_generate_main_project_report(self):
        """Tests the detailed report generation for a single main project."""
        main_proj = "Main Project Report Test"
        sub_proj_1 = "Sub 1"
        sub_proj_2 = "Sub 2"
        self.tracker.add_main_project(main_proj)
        self.tracker.add_task(main_proj, sub_proj_1)
        self.tracker.add_task(main_proj, sub_proj_2)

        # Use fixed dates for predictable weekdays
        # Entry 1 for Sub 1: 1 hour on a Monday
        day1 = datetime(2025, 11, 3, 10, 0, 0)
        self.tracker.data["projects"][0]["tasks"][0]["time_entries"].append({
            "start_time": day1.isoformat(),
            "end_time": (day1 + timedelta(hours=1)).isoformat()
        })
        # Entry 2 for Sub 1: 30 minutes on a Tuesday
        day2 = datetime(2025, 11, 4, 14, 0, 0)
        self.tracker.data["projects"][0]["tasks"][0]["time_entries"].append({
            "start_time": day2.isoformat(),
            "end_time": (day2 + timedelta(minutes=30)).isoformat()
        })
        # Entry 1 for Sub 2: 2 hours, also on a Monday
        self.tracker.data["projects"][0]["tasks"][1]["time_entries"].append({
            "start_time": day1.replace(hour=12).isoformat(),
            "end_time": (day1.replace(hour=12) + timedelta(hours=2)).isoformat()
        })
        self.tracker._save_data()

        report = self.tracker.generate_main_project_report(main_proj)

        # Check for key information
        self.assertIn(f"# {_('Detailed Report for Main Project')}: {main_proj}", report)
        self.assertIn(f"**{_('Total recorded time')}:** 3:30:00", report)
        self.assertIn(f"**{_('Number of tasks')}:** 2", report)
        self.assertIn(f"**{_('Total work sessions')}:** 3", report)
        self.assertIn(f"**{_('Average session duration')}:** 1:10:00", report)
        self.assertIn(f"## {_('Weekday Distribution')}", report)
        self.assertIn(f"- **{_('Monday')}**: 3:00:00 (85.7%)", report) # 1h + 2h = 3h of 3.5h total
        self.assertIn(f"- **{_('Tuesday')}**: 0:30:00 (14.3%)", report) # 0.5h of 3.5h total
        self.assertIn(f"## {_('Task Breakdown')}", report)
        
        sessions_str_1 = _('{num_sessions} sessions').format(num_sessions=1)
        sessions_str_2 = _('{num_sessions} sessions').format(num_sessions=2)
        
        self.assertIn(f"- **Sub 2**: 2:00:00 ({sessions_str_1}, 57.1%)", report) # 2h of 3.5h total
        self.assertIn(f"- **Sub 1**: 1:30:00 ({sessions_str_2}, 42.9%)", report) # 1.5h of 3.5h total

    def test_generate_detailed_daily_report(self):
        """Tests the detailed daily report listing individual time entries."""
        main_proj = "Detailed Daily Main"
        task_1 = "Detailed Daily Task 1"
        task_2 = "Detailed Daily Task 2"
        self.tracker.add_main_project(main_proj)
        self.tracker.add_task(main_proj, task_1)
        self.tracker.add_task(main_proj, task_2)

        today = datetime.now().date()
        day_start = datetime.combine(today, datetime.min.time())
        entry1_start = day_start.replace(hour=8)
        entry1_end = entry1_start + timedelta(hours=1)
        entry2_start = day_start.replace(hour=10)
        entry2_end = entry2_start + timedelta(minutes=45)

        self.tracker.data["projects"][0]["tasks"][0]["time_entries"].append({
            "start_time": entry1_start.isoformat(),
            "end_time": entry1_end.isoformat()
        })
        self.tracker.data["projects"][0]["tasks"][1]["time_entries"].append({
            "start_time": entry2_start.isoformat(),
            "end_time": entry2_end.isoformat()
        })

        # An entry from yesterday must be excluded from today's report.
        yesterday_start = entry1_start - timedelta(days=1)
        self.tracker.data["projects"][0]["tasks"][0]["time_entries"].append({
            "start_time": yesterday_start.isoformat(),
            "end_time": (yesterday_start + timedelta(hours=1)).isoformat()
        })
        self.tracker._save_data()

        report = self.tracker.generate_detailed_daily_report(today)

        self.assertTrue(report.startswith(_("# Detailed Daily Report: {date}").format(date=today.strftime('%Y-%m-%d'))))
        self.assertIn(f"- 08:00:00, 09:00:00, 1:00:00, {main_proj}, {task_1}", report)
        self.assertIn(f"- 10:00:00, 10:45:00, 0:45:00, {main_proj}, {task_2}", report)
        # Entries must be listed in chronological order (08:00 before 10:00).
        self.assertLess(report.index(task_1), report.index(task_2))
        # The entry from yesterday must not show up (only 2 lines reference the main project).
        self.assertEqual(report.count(main_proj), 2)

    def test_report_translations_have_correct_placeholder_spacing(self):
        """
        Regression test for a translation bug where several report strings
        were missing the space around a `{placeholder}` in non-English
        locales, e.g. German "##{name}({hours}Stunden)" instead of the
        correct "## {name} ({hours} Stunden)".
        """
        import gettext
        locale_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'locale'))
        name, hours, dlp = "Sample Project", "1,500", "0,038"

        for lang in ('en', 'de', 'fr', 'es', 'cs'):
            translation = gettext.translation('timetracker', localedir=locale_dir, languages=[lang], fallback=True)
            t = translation.gettext

            heading = t("## {name} ({hours} hours)\n").format(name=name, hours=hours)
            self.assertTrue(heading.startswith(f"## {name} ("), f"[{lang}] heading: {heading!r}")
            self.assertIn(f"{hours} ", heading.split('(', 1)[1], f"[{lang}] heading: {heading!r}")

            bullet = t("- {name}: {hours} hours").format(name=name, hours=hours)
            self.assertTrue(bullet.startswith(f"- {name}: {hours} "), f"[{lang}] bullet: {bullet!r}")

            duration = t("{hours} hours ({dlp} DLP)").format(hours=hours, dlp=dlp)
            self.assertTrue(duration.startswith(f"{hours} "), f"[{lang}] duration: {duration!r}")
            self.assertIn(f"({dlp} ", duration, f"[{lang}] duration: {duration!r}")

            for template in (
                "# Detailed Report for Task: {name}",
                "# Detailed Report for Main Project: {name}",
                "Part of Main Project: {name}",
            ):
                rendered = t(template).format(name=name)
                self.assertIn(f": {name}", rendered, f"[{lang}] {template!r}: {rendered!r}")

        # End-to-end sanity check: the actual report output must contain the
        # correctly spaced heading and bullet, not just the raw translation.
        self._create_mock_project_with_task("Sample Project", "Sample Task")
        now = datetime.now()
        self.tracker.data["projects"][0]["tasks"][0]["time_entries"].append({
            "start_time": now.replace(hour=8, minute=0, second=0, microsecond=0).isoformat(),
            "end_time": now.replace(hour=9, minute=30, second=0, microsecond=0).isoformat()
        })
        report = self.tracker.generate_daily_report(now.date())
        self.assertIn("## Sample Project (1,500 hours)", report)
        self.assertIn("- Sample Task: 1,500 hours", report)

    def test_markdown_to_rtf_logic(self):
        """Tests basic Markdown to RTF conversion logic."""
        md = "# H1\n## H2\n### H3\n- Bullet\n**Bold**\nLine"
        rtf = self.tracker._markdown_to_rtf(md)
        self.assertIn(r"\fs32 H1", rtf)
        self.assertIn(r"\fs28 H2", rtf)
        self.assertIn(r"\fs26 H3", rtf)
        self.assertIn(r"\bullet  Bullet", rtf)
        self.assertIn(r"\b Bold\b0", rtf)
        self.assertIn("Line", rtf)

    @unittest.mock.patch('tt.TimeTracker.os.path.exists')
    @unittest.mock.patch('builtins.open', new_callable=unittest.mock.mock_open)
    def test_format_and_copy_report_formats(self, mock_open, mock_exists):
        """Tests that reports are correctly formatted and copied to clipboard based on config."""
        md_text = "# Title"

        # Test RTF
        mock_exists.return_value = True
        mock_open.return_value.__enter__.return_value.read.return_value = json.dumps({"report_format": "rtf"})
        res = self.tracker._format_and_copy_report(md_text)
        self.assertIn(r"{\rtf1", res)
        _CLIPBOARD.assert_called_with(self.tracker, res)

        # Test Markdown
        mock_open.return_value.__enter__.return_value.read.return_value = json.dumps({"report_format": "markdown"})
        res = self.tracker._format_and_copy_report(md_text)
        self.assertEqual(res, md_text)
        _CLIPBOARD.assert_called_with(self.tracker, md_text)

        # Test HTML (if markdown module is present)
        import tt.TimeTracker
        if tt.TimeTracker.markdown:
            mock_open.return_value.__enter__.return_value.read.return_value = json.dumps({"report_format": "html"})
            res = self.tracker._format_and_copy_report(md_text)
            # Expect basic HTML wrapping for a header
            self.assertIn("<h1>Title</h1>", res)
            _CLIPBOARD.assert_called_with(self.tracker, res)



class TestReportsReadTheClockNotTheList(unittest.TestCase):
    """
    Issue #557: the stored order of time_entries is not chronological.

    entry.add appends, nothing sorts, and a session that arrived from another
    machine lands where the operation log put it. Three things were read from
    the position in the list instead of from the times in it: the first entry,
    the last activity, and whether a session is still running.

    None of it needs synchronisation to go wrong - the entries below are
    written straight into the document, exactly as an incoming operation
    would leave them.
    """

    FILE = 'test_report_order.json'

    def setUp(self):
        self.tracker = TimeTracker(file_path=self.FILE)
        for pfad in (self.FILE, self.FILE + '.lock'):
            self.addCleanup(lambda p=pfad: os.path.exists(p) and os.remove(p))
        self.tracker.add_main_project("Projekt")
        self.tracker.add_task("Projekt", "Aufgabe")

    def entries(self, *pairs):
        """
        Writes the sessions in the order given, however unchronological.

        `None` for the end means a running session with no end_time key at
        all - what start_work leaves behind. For the other shape, a key that
        is present but empty, see entries_raw().
        """
        self.entries_raw(*({"start_time": start} if end is None
                           else {"start_time": start, "end_time": end}
                           for start, end in pairs))

    def entries_raw(self, *records):
        """The stored records verbatim, for shapes `entries()` cannot express."""
        task = self.tracker._get_task("Projekt", "Aufgabe")
        task["time_entries"] = list(records)

    def report(self):
        return self.tracker.generate_task_report("Projekt", "Aufgabe")

    def line(self, text, needle):
        found = [z.strip() for z in text.splitlines() if needle in z]
        self.assertTrue(found, '%r is not in the report' % needle)
        return found[0]

    # -- the case in the issue ------------------------------------------

    def test_the_first_entry_is_the_earliest_not_the_first_stored(self):
        self.entries(("2026-09-10T12:30:00", "2026-09-10T13:00:00"),
                     ("2026-09-10T09:00:00", "2026-09-10T10:00:00"))
        self.assertIn("2026-09-10 09:00:00", self.line(self.report(), "First entry"))

    def test_the_last_activity_is_the_latest_not_the_last_stored(self):
        self.entries(("2026-09-10T12:30:00", "2026-09-10T13:00:00"),
                     ("2026-09-10T09:00:00", "2026-09-10T10:00:00"))
        self.assertIn("2026-09-10 13:00:00", self.line(self.report(), "Last activity"))

    def test_a_days_sessions_are_listed_in_the_order_they_happened(self):
        self.entries(("2026-09-10T12:30:00", "2026-09-10T13:00:00"),
                     ("2026-09-10T09:00:00", "2026-09-10T10:00:00"),
                     ("2026-09-10T15:00:00", "2026-09-10T15:30:00"))
        zeilen = [z.strip() for z in self.report().splitlines()
                  if z.strip().startswith('- ') and ' - ' in z]
        self.assertEqual([z.split(' - ')[0].lstrip('- ') for z in zeilen],
                         ['09:00:00', '12:30:00', '15:00:00'])

    def test_the_days_themselves_stay_in_order_too(self):
        self.entries(("2026-09-12T09:00:00", "2026-09-12T10:00:00"),
                     ("2026-09-10T09:00:00", "2026-09-10T10:00:00"))
        tage = [z.strip() for z in self.report().splitlines() if z.startswith('### ')]
        self.assertEqual(tage, ['### 2026-09-10', '### 2026-09-12'])

    # -- the same mistake, found while fixing it ------------------------

    def test_a_running_session_counts_wherever_it_sits_in_the_list(self):
        """
        "Open" was decided by being last in the list. An entry that arrived
        out of order left both reports saying the work was idle while the
        clock was going.
        """
        running = (datetime.now() - timedelta(minutes=30)).isoformat(timespec='seconds')
        self.entries((running, None),
                     ("2026-09-10T09:00:00", "2026-09-10T10:00:00"))
        self.assertIn("Active", self.line(self.report(), "Status"))
        self.assertIn("Active", self.line(
            self.tracker.generate_main_project_report("Projekt"), "Status"))

    def test_a_running_session_last_in_the_list_still_counts(self):
        """The case that always worked, so the fix cannot have traded one for the other."""
        running = (datetime.now() - timedelta(minutes=30)).isoformat(timespec='seconds')
        self.entries(("2026-09-10T09:00:00", "2026-09-10T10:00:00"),
                     (running, None))
        self.assertIn("Active", self.line(self.report(), "Status"))
        self.assertIn("Active", self.line(
            self.tracker.generate_main_project_report("Projekt"), "Status"))

    def test_nothing_running_is_still_reported_as_idle(self):
        self.entries(("2026-09-10T09:00:00", "2026-09-10T10:00:00"))
        self.assertIn("Inactive", self.line(self.report(), "Status"))
        self.assertIn("Inactive", self.line(
            self.tracker.generate_main_project_report("Projekt"), "Status"))

    def test_an_end_that_was_left_empty_does_not_take_the_report_down(self):
        """
        _settle() can write end_time as None when it closes a session it has
        no better end for. The key is then present and the value unusable:
        `"end_time" in entry` was true, and fromisoformat(None) raises - so
        the report died on data the application itself produces.
        """
        self.entries_raw({"start_time": "2026-09-10T09:00:00", "end_time": None})
        self.assertIn("Active", self.line(self.report(), "Status"))
        self.assertIn("Active", self.line(
            self.tracker.generate_main_project_report("Projekt"), "Status"))

    def test_the_last_activity_is_the_latest_end_not_the_latest_start(self):
        """
        Sorting by start is not enough on its own. A long session that began
        first can still end last, and then the entry sorted last is not the
        one that finished last - which a plain assignment in the loop would
        report instead of the maximum.
        """
        self.entries(("2026-09-10T09:00:00", "2026-09-10T18:00:00"),
                     ("2026-09-10T10:00:00", "2026-09-10T11:00:00"))
        self.assertIn("2026-09-10 18:00:00",
                      self.line(self.report(), "Last activity"))

    def test_one_session_reports_itself_as_both_ends(self):
        self.entries(("2026-09-10T09:00:00", "2026-09-10T10:00:00"))
        text = self.report()
        self.assertIn("2026-09-10 09:00:00", self.line(text, "First entry"))
        self.assertIn("2026-09-10 10:00:00", self.line(text, "Last activity"))


class TestReportsLeaveTheClipboardAlone(unittest.TestCase):
    """
    The guard for setUpModule(): every report, made the way the tests above
    make them, and pyperclip - the real clipboard - not reached once. Should
    the stand-in go, or a report find another way to the clipboard, this
    fails instead of the suite quietly overwriting it again.
    """

    FILE = 'test_report_clipboard.json'

    def setUp(self):
        self.tracker = TimeTracker(file_path=self.FILE)
        for path in (self.FILE, self.FILE + '.lock'):
            self.addCleanup(lambda p=path: os.path.exists(p) and os.remove(p))
        self.tracker.add_main_project("Projekt")
        self.tracker.add_task("Projekt", "Aufgabe")
        # Without an entry some reports stop before the clipboard step, and
        # the guard would pass without having guarded anything.
        start = datetime.combine(date.today(), datetime.min.time()).replace(hour=9)
        self.tracker._get_task("Projekt", "Aufgabe")["time_entries"] = [
            {"start_time": start.isoformat(), "end_time": (start + timedelta(hours=1)).isoformat()}]

    @unittest.mock.patch('tt.TimeTracker.pyperclip')
    def test_no_report_reaches_the_system_clipboard(self, pyperclip):
        _CLIPBOARD.reset_mock()
        today = date.today()
        reports = [
            self.tracker.generate_daily_report(today),
            self.tracker.generate_detailed_daily_report(today),
            self.tracker.generate_date_range_report(today, today),
            self.tracker.generate_task_report("Projekt", "Aufgabe"),
            self.tracker.generate_main_project_report("Projekt"),
        ]
        pyperclip.copy.assert_not_called()
        self.assertEqual([c.args[1] for c in _CLIPBOARD.call_args_list], reports)


# Run the tests if the file is called directly
if __name__ == '__main__':
    unittest.main()