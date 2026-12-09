import builtins
import importlib.util
import unittest
from unittest.mock import MagicMock, patch
import sys
import traceback
import tempfile
import shutil
import os

# Add parent directory to path to import modules from root
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))


# The servers run a synchronisation step on every request (see _synchronise
# in the module under test). That reaches tt/sync_client's config directory,
# which is per user rather than per checkout: the installed application uses
# the same one, so a test run that reaches it writes into somebody's live
# cursor and credential. It is pointed somewhere disposable instead.
#
# In setUpModule rather than at import, or the override would still be in
# place while other test modules run - including the ones whose subject is
# how that directory is chosen.
_TC_CONFIG_DIR = None
_TC_CONFIG_DIR_WAS = None


def setUpModule():
    global _TC_CONFIG_DIR, _TC_CONFIG_DIR_WAS
    _TC_CONFIG_DIR = tempfile.mkdtemp(prefix='tc-test-config-')
    _TC_CONFIG_DIR_WAS = os.environ.get('TC_CONFIG_DIR')
    os.environ['TC_CONFIG_DIR'] = _TC_CONFIG_DIR


def tearDownModule():
    if _TC_CONFIG_DIR_WAS is None:
        os.environ.pop('TC_CONFIG_DIR', None)
    else:
        os.environ['TC_CONFIG_DIR'] = _TC_CONFIG_DIR_WAS
    shutil.rmtree(_TC_CONFIG_DIR, ignore_errors=True)


def _missing_libraries():
    """
    Which of the libraries the tests need are not installed: the server's
    own, and the HTTP client TestClient drives it with - httpx2, or httpx
    before it, whichever starlette finds.
    """
    missing = [name for name in ('fastapi', 'pydantic', 'uvicorn')
               if importlib.util.find_spec(name) is None]
    if importlib.util.find_spec('httpx2') is None and importlib.util.find_spec('httpx') is None:
        missing.append('httpx2')
    return missing


def _import_the_server():
    """
    TimeTrackerREST_Server, or SkipTest where a library it needs is not
    installed.

    Only there (issue #669). With all of them installed, an import that
    fails is a fault - the way a Python version that breaks one of them
    shows - and catching every ImportError hid it as a skip. The server
    turns its own ImportError into sys.exit(1), which unittest does not
    catch in setUpClass and would let end the whole run, so it becomes an
    ImportError again here.
    """
    missing = _missing_libraries()
    if missing:
        raise unittest.SkipTest('not installed: ' + ', '.join(missing))
    try:
        import TimeTrackerREST_Server
    except SystemExit as stopped:
        # The error that made the server stop goes into the message, frames
        # and all, and the context is suppressed. Python 3.15's traceback,
        # writing out a chain that leads to such an error, imports the broken
        # package once more to look for an extension built for another
        # Python version - and fails with it, taking the whole test run down
        # with no result at all. format_tb() only walks the frames.
        broken = stopped.__context__
        detail = ''
        if broken is not None:
            detail = ': %r\n%s' % (broken, ''.join(traceback.format_tb(broken.__traceback__)))
        raise ImportError('TimeTrackerREST_Server stopped while being imported (exit code %r)%s'
                          % (stopped.code, detail)) from None
    return TimeTrackerREST_Server


class TestTimeTrackerREST_Server(unittest.TestCase):
    """
    Unlike TimeTrackerSOAP_Server.py's tests (which have to mock a hand-built
    `ctx` because spyne dispatches @rpc methods as unbound functions on the
    service class), FastAPI's TestClient already exercises the real routing,
    request-parsing and dependency-injection machinery for every call below -
    there is no separate "real dispatch" test class needed the way SOAP has
    one, since this already *is* that.  TimeTracker itself is swapped out via
    FastAPI's dependency_overrides so no real file I/O happens.
    """

    @classmethod
    def setUpClass(cls):
        # A class cleanup undoes the patch, not tearDownClass: that does not
        # run when setUpClass fails, and the patch would then stay for every
        # test module after this one (issue #669).
        cls.tt_patcher = patch('tt.TimeTracker.TimeTracker')
        cls.MockTimeTrackerClass = cls.tt_patcher.start()
        cls.addClassCleanup(cls.tt_patcher.stop)

        cls.rest_server = _import_the_server()
        from fastapi.testclient import TestClient
        cls.client = TestClient(cls.rest_server.app)

    def setUp(self):
        self.MockTimeTrackerClass.reset_mock()
        # get_tracker() creates TimeTracker() fresh for every request; since
        # the class itself is mocked, every such call returns this same mock
        # instance, so tests can set expectations on it directly.
        self.mock_tracker = self.MockTimeTrackerClass.return_value

    # --- Main Project Management ---

    def test_get_version(self):
        self.mock_tracker.get_version.return_value = "1.2.3"
        r = self.client.get("/version")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"version": "1.2.3"})

    def test_add_main_project(self):
        r = self.client.post("/projects", json={"main_project_name": "Test Project"})
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.add_main_project.assert_called_once_with("Test Project")
        self.assertEqual(r.json(), {"success": True})

    def test_list_main_projects(self):
        self.mock_tracker.list_main_projects.return_value = [
            {'main_project_name': 'Project A', 'status': 'open'},
            {'main_project_name': 'Project B', 'status': 'closed'},
        ]
        r = self.client.get("/projects", params={"status_filter": "all"})
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.list_main_projects.assert_called_once_with("all")
        self.assertEqual(r.json(), [
            {'main_project_name': 'Project A', 'status': 'open'},
            {'main_project_name': 'Project B', 'status': 'closed'},
        ])

    def test_list_main_projects_default_status_filter(self):
        self.mock_tracker.list_main_projects.return_value = []
        r = self.client.get("/projects")
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.list_main_projects.assert_called_once_with("all")

    def test_list_completed_main_projects(self):
        self.mock_tracker.list_completed_main_projects.return_value = ["Done Project"]
        r = self.client.get("/projects/completed")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), ["Done Project"])

    def test_list_inactive_main_projects(self):
        self.mock_tracker.list_inactive_main_projects.return_value = [
            {'main_project': 'Old', 'task_name': None, 'last_activity': '2020-01-01'}
        ]
        r = self.client.get("/projects/inactive", params={"weeks": 4})
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.list_inactive_main_projects.assert_called_once_with(4)
        self.assertEqual(r.json()[0]['main_project'], 'Old')

    def test_delete_main_project_success(self):
        self.mock_tracker.delete_main_project.return_value = True
        r = self.client.delete("/projects/Acme")
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.delete_main_project.assert_called_once_with("Acme")
        self.assertEqual(r.json(), {"success": True})

    def test_delete_main_project_not_found(self):
        self.mock_tracker.delete_main_project.return_value = False
        r = self.client.delete("/projects/Nope")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"success": False})

    def test_rename_main_project(self):
        self.mock_tracker.rename_main_project.return_value = True
        r = self.client.post("/projects/Old/rename", json={"new_name": "New"})
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.rename_main_project.assert_called_once_with("Old", "New")
        self.assertEqual(r.json(), {"success": True})

    def test_close_main_project(self):
        self.mock_tracker.close_main_project.return_value = True
        r = self.client.post("/projects/Acme/close")
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.close_main_project.assert_called_once_with("Acme")

    def test_reopen_main_project(self):
        self.mock_tracker.reopen_main_project.return_value = True
        r = self.client.post("/projects/Acme/reopen")
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.reopen_main_project.assert_called_once_with("Acme")

    def test_demote_main_project(self):
        self.mock_tracker.demote_main_project.return_value = (True, "Demoted successfully")
        r = self.client.post("/projects/Old/demote", json={"new_parent": "NewParent"})
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.demote_main_project.assert_called_once_with("Old", "NewParent")
        self.assertEqual(r.json(), {"success": True, "message": "Demoted successfully"})

    # --- Task Management ---

    def test_add_task(self):
        self.mock_tracker.add_task.return_value = True
        r = self.client.post("/projects/Main/tasks", json={
            "task_name": "Sub",
            "due_date": "2025-12-24",
            "today": True,
            "note": "Note",
        })
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.add_task.assert_called_once_with(
            "Main", "Sub", "2025-12-24", True, "Note", False, "daily", 1, 0,
            start_date=None
        )
        self.assertEqual(r.json(), {"success": True})

    def test_add_task_with_priority(self):
        self.mock_tracker.add_task.return_value = True
        r = self.client.post("/projects/Main/tasks", json={"task_name": "Sub", "priority": 9})
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.add_task.assert_called_once_with(
            "Main", "Sub", None, False, "", False, "daily", 1, 9,
            start_date=None
        )

    def test_add_task_priority_out_of_range_rejected(self):
        r = self.client.post("/projects/Main/tasks", json={"task_name": "Sub", "priority": 10})
        self.assertEqual(r.status_code, 422)
        self.mock_tracker.add_task.assert_not_called()

    def test_list_tasks(self):
        self.mock_tracker.list_tasks.return_value = [
            {
                'id': 1, 'main_project_name': 'Main', 'task_name': 'Sub 1', 'status': 'open',
                'due_date': None, 'today': False, 'note': '', 'recurring': False,
                'frequency': 'daily', 'userdefined_days': 1, 'priority': 0,
            }
        ]
        r = self.client.get("/tasks", params={"main_project_name": "Main", "status_filter": "open"})
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.list_tasks.assert_called_once_with("Main", "open")
        self.assertEqual(r.json()[0]['task_name'], 'Sub 1')

    def test_list_tasks_with_planning_filter(self):
        self.mock_tracker.list_tasks.return_value = []
        r = self.client.get("/tasks", params={"planning_filter": "today"})
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.list_tasks.assert_called_once_with(None, "all", "today")

    def test_list_inactive_tasks(self):
        self.mock_tracker.list_inactive_tasks.return_value = [
            {'main_project': 'Main', 'task_name': 'Sub', 'last_activity': '2020-01-01'}
        ]
        r = self.client.get("/tasks/inactive", params={"weeks": 2})
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.list_inactive_tasks.assert_called_once_with(2)

    def test_list_inactive_tasks_that_were_never_worked_on(self):
        """
        Such a task has no last activity at all - it is listed for a due date
        that went by long ago. A response model insisting on a timestamp
        would turn the whole request into a 500 the moment one appears.
        """
        self.mock_tracker.list_inactive_tasks.return_value = [
            {'main_project': 'Main', 'task_name': 'Never', 'id': 7,
             'last_activity': None, 'due_date': '2020-01-01'}
        ]
        r = self.client.get("/tasks/inactive", params={"weeks": 2})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()[0]
        self.assertIsNone(body['last_activity'])
        self.assertEqual(body['due_date'], '2020-01-01')

    def test_cleanup_overdue_today_tasks(self):
        self.mock_tracker.cleanup_overdue_today_tasks.return_value = True
        r = self.client.post("/tasks/cleanup-overdue-today")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"success": True})

    def test_delete_all_closed_tasks(self):
        self.mock_tracker.delete_all_closed_tasks.return_value = 3
        r = self.client.delete("/tasks/closed")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"count": 3})

    def test_delete_task(self):
        self.mock_tracker.delete_task.return_value = True
        r = self.client.delete("/projects/Main/tasks/Sub")
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.delete_task.assert_called_once_with("Main", "Sub", task_id=None)
        self.assertEqual(r.json(), {"success": True})

    def test_delete_task_with_task_id(self):
        self.mock_tracker.delete_task.return_value = True
        r = self.client.delete("/projects/Main/tasks/Sub", params={"task_id": 7})
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.delete_task.assert_called_once_with("Main", "Sub", task_id=7)

    def test_close_task(self):
        self.mock_tracker.close_task.return_value = True
        r = self.client.post("/projects/Main/tasks/Sub/close")
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.close_task.assert_called_once_with("Main", "Sub", task_id=None)

    def test_reopen_task(self):
        self.mock_tracker.reopen_task.return_value = True
        r = self.client.post("/projects/Main/tasks/Sub/reopen")
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.reopen_task.assert_called_once_with("Main", "Sub", task_id=None)

    def test_rename_task(self):
        self.mock_tracker.rename_task.return_value = True
        r = self.client.post("/projects/Main/tasks/Old/rename", json={"new_name": "New"})
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.rename_task.assert_called_once_with("Main", "Old", "New", task_id=None)

    def test_update_task(self):
        self.mock_tracker.update_task.return_value = True
        r = self.client.patch("/projects/Main/tasks/Old", json={
            "new_name": "New", "due_date": "2025-01-01", "today": True, "note": "Note", "status": "done",
        })
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.update_task.assert_called_once_with(
            "Main", "Old", "New", "2025-01-01", True, "Note", "done", None, None, None, None,
            task_id=None, clear_due_date=False,
            start_date=None, clear_start_date=False
        )
        self.assertEqual(r.json(), {"success": True})

    def test_update_task_priority(self):
        self.mock_tracker.update_task.return_value = True
        r = self.client.patch("/projects/Main/tasks/Old", json={"priority": 3})
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.update_task.assert_called_once_with(
            "Main", "Old", None, None, None, None, None, None, None, None, 3,
            task_id=None, clear_due_date=False,
            start_date=None, clear_start_date=False
        )

    def test_update_task_priority_out_of_range_rejected(self):
        r = self.client.patch("/projects/Main/tasks/Old", json={"priority": -1})
        self.assertEqual(r.status_code, 422)
        self.mock_tracker.update_task.assert_not_called()

    def test_update_task_omitting_due_date_does_not_clear_it(self):
        """
        A PATCH says nothing about the fields it leaves out, so a body without
        a due_date must not ask for the due date to be removed - it used to,
        which erased the date whenever anything else was patched.
        """
        self.mock_tracker.update_task.return_value = True
        r = self.client.patch("/projects/Main/tasks/Old", json={"note": "Note"})
        self.assertEqual(r.status_code, 200)
        _args, kwargs = self.mock_tracker.update_task.call_args
        self.assertFalse(kwargs["clear_due_date"])

    def test_update_task_clear_due_date(self):
        """Removing a due date over REST is an explicit request."""
        self.mock_tracker.update_task.return_value = True
        r = self.client.patch("/projects/Main/tasks/Old", json={"clear_due_date": True})
        self.assertEqual(r.status_code, 200)
        _args, kwargs = self.mock_tracker.update_task.call_args
        self.assertTrue(kwargs["clear_due_date"])

    def test_move_task(self):
        self.mock_tracker.move_task.return_value = (True, "Moved successfully")
        r = self.client.post("/projects/Main/tasks/Sub/move", json={"new_main_project_name": "Other"})
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.move_task.assert_called_once_with("Main", "Sub", "Other", task_id=None)
        self.assertEqual(r.json(), {"success": True, "message": "Moved successfully"})

    def test_promote_task_to_project(self):
        self.mock_tracker.promote_task_to_project.return_value = (True, "Promoted successfully")
        r = self.client.post("/projects/Main/tasks/Sub/promote")
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.promote_task_to_project.assert_called_once_with("Main", "Sub", task_id=None)
        self.assertEqual(r.json(), {"success": True, "message": "Promoted successfully"})

    # --- Time Tracking ---

    def test_start_work(self):
        self.mock_tracker.start_work.return_value = True
        r = self.client.post("/work/start", json={"main_project_name": "Main", "task_name": "Sub"})
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.start_work.assert_called_once_with("Main", "Sub")
        self.assertEqual(r.json(), {"success": True})

    def test_start_work_with_task_id(self):
        self.mock_tracker.start_work.return_value = True
        r = self.client.post("/work/start", json={"main_project_name": "Main", "task_id": 5})
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.start_work.assert_called_once_with("Main", task_id=5)

    def test_stop_work(self):
        self.mock_tracker.stop_work.return_value = False
        r = self.client.post("/work/stop")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"success": False})
        self.mock_tracker.stop_work.assert_called_once()

    def test_get_current_work_active(self):
        self.mock_tracker.get_current_work.return_value = {
            'main_project_name': 'M', 'task_name': 'S', 'start_time': '2023-01-01', 'id': 7,
        }
        r = self.client.get("/work/current")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['main_project_name'], 'M')
        self.assertEqual(r.json()['id'], 7)

    def test_get_current_work_none(self):
        self.mock_tracker.get_current_work.return_value = None
        r = self.client.get("/work/current")
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.json())

    # --- Reporting ---

    def test_generate_daily_report_today(self):
        self.mock_tracker.generate_daily_report.return_value = "# Report"
        r = self.client.get("/reports/daily")
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.generate_daily_report.assert_called_once_with(None)
        self.assertEqual(r.json(), {"report": "# Report"})

    def test_generate_daily_report_specific_date(self):
        from datetime import date
        self.mock_tracker.generate_daily_report.return_value = "# Report"
        r = self.client.get("/reports/daily", params={"report_date": "2025-10-20"})
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.generate_daily_report.assert_called_once_with(date(2025, 10, 20))

    def test_generate_daily_report_invalid_date(self):
        r = self.client.get("/reports/daily", params={"report_date": "not-a-date"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("report_date", r.json()["detail"])
        self.mock_tracker.generate_daily_report.assert_not_called()

    def test_generate_detailed_daily_report(self):
        self.mock_tracker.generate_detailed_daily_report.return_value = "# Detailed Report"
        r = self.client.get("/reports/daily/detailed")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"report": "# Detailed Report"})

    def test_generate_date_range_report(self):
        from datetime import date
        self.mock_tracker.generate_date_range_report.return_value = "# Range Report"
        r = self.client.get("/reports/range", params={"start_date": "2025-01-01", "end_date": "2025-01-31"})
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.generate_date_range_report.assert_called_once_with(date(2025, 1, 1), date(2025, 1, 31))

    def test_generate_date_range_report_invalid_start(self):
        r = self.client.get("/reports/range", params={"start_date": "nope", "end_date": "2025-01-31"})
        self.assertEqual(r.status_code, 400)
        self.mock_tracker.generate_date_range_report.assert_not_called()

    def test_generate_task_report(self):
        self.mock_tracker.generate_task_report.return_value = "# Task Report"
        r = self.client.get("/reports/task", params={"main_project_name": "Main", "task_name": "Sub"})
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.generate_task_report.assert_called_once_with("Main", "Sub")
        self.assertEqual(r.json(), {"report": "# Task Report"})

    def test_generate_main_project_report(self):
        self.mock_tracker.generate_main_project_report.return_value = "# Project Report"
        r = self.client.get("/reports/project", params={"main_project_name": "Main"})
        self.assertEqual(r.status_code, 200)
        self.mock_tracker.generate_main_project_report.assert_called_once_with("Main")



    def test_a_request_gives_synchronisation_its_turn(self):
        """
        The reported failure: the worker was only ever started by the GUI, so
        a machine driven through this server recorded its changes correctly
        and then sat on them until somebody opened the interface.

        get_tracker() is where it belongs, because it is the one function
        every endpoint depends on and the only moment the document has just
        been read and is owned by this thread.
        """
        if not self.rest_server.SYNC_AVAILABLE:
            missing = [name for name in ('requests', 'cryptography')
                       if importlib.util.find_spec(name) is None]
            if missing:
                self.skipTest('not installed: ' + ', '.join(missing))
            # Why not, as far as importing it again tells - outside the
            # except, so that the failure does not chain to it (see
            # _import_the_server()).
            reason = ''
            try:
                importlib.import_module('tt.sync_engine')
            except ImportError as broken:
                reason = ': %r' % (broken,)
            self.fail('the sync client does not import, with requests and '
                      'cryptography installed' + reason)
        with patch.object(self.rest_server.sync_engine, 'bring_up_to_date',
                          return_value={'applied': None, 'save_error': None}) as brought, \
             patch.object(self.rest_server.sync_engine, 'nudge') as nudged:
            tracker = self.rest_server.get_tracker()

        brought.assert_called_once()
        self.assertIs(brought.call_args[0][0], tracker,
                      "synchronised something other than the tracker being returned")
        nudged.assert_called_once()


    def test_without_the_sync_client_only_a_missing_library_is_a_skip(self):
        """
        As with the server itself (issue #669): with requests and
        cryptography installed, a sync client that does not import is a
        fault, and the test above fails instead of passing for a skip.
        """
        real = importlib.util.find_spec

        def run(missing, broken=False):
            def find_spec(wanted, *args, **kwargs):
                if wanted in ('requests', 'cryptography'):
                    return None if wanted in missing else object()
                return real(wanted, *args, **kwargs)
            result = unittest.TestResult()
            # None in sys.modules: the sync client failing to import again,
            # for the test to say why.
            with patch.dict(sys.modules, {'tt.sync_engine': None} if broken else {}), \
                    patch.object(self.rest_server, 'SYNC_AVAILABLE', False), \
                    patch.object(importlib.util, 'find_spec', find_spec):
                type(self)('test_a_request_gives_synchronisation_its_turn').run(result)
            return result

        for missing in ('requests', 'cryptography'):
            with self.subTest(missing=missing):
                result = run((missing,))
                self.assertEqual([reason for _, reason in result.skipped],
                                 ['not installed: ' + missing])
        result = run(())
        self.assertEqual(result.skipped, [])
        self.assertEqual(len(result.failures), 1)
        self.assertIn('the sync client does not import', result.failures[0][1])
        result = run((), broken=True)
        self.assertEqual(result.skipped, [])
        self.assertEqual(len(result.failures), 1)
        self.assertIn('import of tt.sync_engine halted', result.failures[0][1])


class TestImportingTheServer(unittest.TestCase):
    """
    How the class above deals with a server that will not import (issue
    #669): skipped where a library is missing, and a failure everywhere
    else - without leaving its patch on tt.TimeTracker behind for the rest
    of the run.
    """

    def _raised(self, call):
        """What call() raised - with a skip turned into a failure, as it would otherwise pass for one."""
        try:
            call()
        except unittest.SkipTest as skipped:
            self.fail('skipped instead: %s' % skipped)
        except Exception as error:      # noqa: BLE001 - the error is the result here
            return error
        self.fail('nothing was raised')

    def _without(self, *names):
        real = importlib.util.find_spec

        def find_spec(wanted, *args, **kwargs):
            return None if wanted in names else real(wanted, *args, **kwargs)
        return patch.object(importlib.util, 'find_spec', find_spec)

    def test_without_one_of_the_libraries_the_tests_are_skipped(self):
        for names, said in ((('fastapi',), 'fastapi'), (('pydantic',), 'pydantic'),
                            (('uvicorn',), 'uvicorn'), (('httpx2', 'httpx'), 'httpx2')):
            # The server itself out of reach: a helper that went on to import
            # it after all fails here instead of importing it.
            with self.subTest(missing=names), self._without(*names), \
                    patch.dict(sys.modules, {'TimeTrackerREST_Server': None}), \
                    self.assertRaises(unittest.SkipTest) as caught:
                _import_the_server()
            self.assertIn(said, str(caught.exception))

    def test_but_either_http_client_will_do(self):
        for gone in ('httpx2', 'httpx'):
            def find_spec(wanted, *args, **kwargs):
                return None if wanted == gone else object()
            with self.subTest(missing=gone), patch.object(importlib.util, 'find_spec', find_spec):
                self.assertEqual(_missing_libraries(), [])

    def test_with_all_installed_a_server_that_stops_is_an_error(self):
        """The server answers an ImportError of its own with sys.exit(1)."""
        real_import = builtins.__import__

        def stopping(name, *args, **kwargs):
            if name == 'TimeTrackerREST_Server':
                # As the server does it: sys.exit(1) while handling the
                # ImportError that stopped it.
                try:
                    raise ModuleNotFoundError("No module named 'pydantic_core._pydantic_core'")
                except ImportError:
                    raise SystemExit(1)
            return real_import(name, *args, **kwargs)

        with patch.object(importlib.util, 'find_spec', return_value=object()), \
                patch.object(builtins, '__import__', stopping):
            error = self._raised(_import_the_server)
        self.assertIsInstance(error, ImportError)
        # Its context suppressed, so that unittest does not walk into it (see
        # the helper), and what it would have shown in the message instead:
        # the error, and the frames down to where it was raised.
        self.assertIsNone(error.__cause__)
        self.assertTrue(error.__suppress_context__)
        self.assertIn('exit code 1', str(error))
        self.assertIn("No module named 'pydantic_core._pydantic_core'", str(error))
        self.assertIn('in stopping', str(error))

    def test_and_any_other_import_error_is_not_a_skip_either(self):
        with patch.object(importlib.util, 'find_spec', return_value=object()), \
                patch.dict(sys.modules, {'TimeTrackerREST_Server': None}):
            self.assertIsInstance(self._raised(_import_the_server), ImportError)

    def test_a_failed_set_up_takes_the_patch_on_tt_timetracker_away_again(self):
        import tt.TimeTracker
        real = tt.TimeTracker.TimeTracker

        class Probe(TestTimeTrackerREST_Server):
            pass
        # Should the class not see to it, this test does - or the patch
        # would stay for every test after it, the very thing tested here.
        self.addCleanup(lambda: 'tt_patcher' in Probe.__dict__ and Probe.tt_patcher.stop())

        with patch.object(sys.modules[__name__], '_import_the_server',
                          side_effect=TypeError('not an ImportError at all')):
            self.assertIsInstance(self._raised(Probe.setUpClass), TypeError)
        # What unittest does after a setUpClass that failed - tearDownClass
        # it leaves out.
        Probe.doClassCleanups()
        self.assertIs(tt.TimeTracker.TimeTracker, real)


if __name__ == '__main__':
    unittest.main()
