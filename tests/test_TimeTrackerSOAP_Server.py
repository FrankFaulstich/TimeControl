import builtins
import importlib.util
import io
import socket
import unittest
from unittest.mock import MagicMock, patch
import sys
import traceback
import tempfile
import shutil
import os
from datetime import date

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


def _import_the_server():
    """
    TimeTrackerSOAP_Server, or SkipTest where spyne or lxml is not installed.

    Only there. With both installed, an import that fails is a fault - as
    when Python 3.12 and then 3.15 each broke the copy of six that spyne
    brings along - and catching every ImportError hid it as a skip. The
    server turns its own ImportError into sys.exit(1), which unittest does
    not catch in setUpClass and would let end the whole run, so it becomes
    an ImportError again here.
    """
    missing = [name for name in ('spyne', 'lxml') if importlib.util.find_spec(name) is None]
    if missing:
        raise unittest.SkipTest('not installed: ' + ', '.join(missing))
    try:
        import TimeTrackerSOAP_Server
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
        raise ImportError('TimeTrackerSOAP_Server stopped while being imported (exit code %r)%s'
                          % (stopped.code, detail)) from None
    return TimeTrackerSOAP_Server


class TestTimeTrackerSOAP_Server(unittest.TestCase):
    
    @classmethod
    def setUpClass(cls):
        """
        Prepares the environment for testing the SOAP server.
        We patch TimeTracker to avoid file I/O during import and testing.
        """
        # Patch the TimeTracker class where it is defined. A class cleanup
        # undoes it, not tearDownClass: that does not run when setUpClass
        # fails, as the import below did on Python 3.15, and the patch then
        # stayed for every test module after this one - 211 failures
        # elsewhere for the one here.
        cls.tt_patcher = patch('tt.TimeTracker.TimeTracker')
        cls.MockTimeTrackerClass = cls.tt_patcher.start()
        cls.addClassCleanup(cls.tt_patcher.stop)
        cls.soap_server = _import_the_server()

    def setUp(self):
        # Reset mock for every test
        self.MockTimeTrackerClass.reset_mock()

        # Real spyne dispatches @rpc methods as unbound functions on the
        # service *class*; it never instantiates TimeControlService and
        # never sets a 'service' attribute on ctx. Per-request state is
        # carried via ctx.udc instead (see TimeTrackerSOAP_Server.py's
        # 'method_call' event listener), so we mock that directly here.
        self.mock_tracker = self.MockTimeTrackerClass.return_value

        # Context object for Spyne methods (often needed, mocked here)
        self.ctx = MagicMock()
        self.ctx.udc = self.mock_tracker

    def test_get_version(self):
        self.mock_tracker.get_version.return_value = "1.2.3"
        result = self.soap_server.TimeControlService.get_version(self.ctx)
        self.assertEqual(result, "1.2.3")
        self.mock_tracker.get_version.assert_called_once()

    def test_add_main_project(self):
        result = self.soap_server.TimeControlService.add_main_project(self.ctx, "Test Project")
        self.mock_tracker.add_main_project.assert_called_with("Test Project")
        self.assertTrue(result)

    def test_add_task(self):
        self.mock_tracker.add_task.return_value = True
        result = self.soap_server.TimeControlService.add_task(
            self.ctx, "Main", "Sub", "2025-12-24", True, "Note"
        )
        self.mock_tracker.add_task.assert_called_with(
            "Main", "Sub", "2025-12-24", True, "Note", False, "daily", 1, 0,
            start_date=None
        )
        self.assertTrue(result)

    def test_add_task_with_priority(self):
        self.mock_tracker.add_task.return_value = True
        result = self.soap_server.TimeControlService.add_task(
            self.ctx, "Main", "Sub", "2025-12-24", True, "Note", False, "daily", 1, 9,
            start_date=None
        )
        self.mock_tracker.add_task.assert_called_with(
            "Main", "Sub", "2025-12-24", True, "Note", False, "daily", 1, 9,
            start_date=None
        )
        self.assertTrue(result)

    def test_list_main_projects(self):
        # Setup mock return values
        self.mock_tracker.list_main_projects.return_value = [
            {'main_project_name': 'Project A', 'status': 'open'},
            {'main_project_name': 'Project B', 'status': 'closed'}
        ]
        
        # Call the SOAP method
        results = self.soap_server.TimeControlService.list_main_projects(self.ctx, 'all')
        
        # Verify the call
        self.mock_tracker.list_main_projects.assert_called_with('all')
        
        # Verify conversion to Spyne models
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0].main_project_name, 'Project A')
        self.assertEqual(results[0].status, 'open')
        self.assertIsInstance(results[0], self.soap_server.MainProjectModel)

    def test_demote_main_project(self):
        self.mock_tracker.demote_main_project.return_value = (True, "Demoted successfully")
        
        result = self.soap_server.TimeControlService.demote_main_project(self.ctx, "Old", "NewParent")
        
        self.mock_tracker.demote_main_project.assert_called_with("Old", "NewParent")
        self.assertIsInstance(result, self.soap_server.OperationResultModel)
        self.assertTrue(result.success)
        self.assertEqual(result.message, "Demoted successfully")

    def test_list_tasks(self):
        self.mock_tracker.list_tasks.return_value = [
            {'main_project_name': 'Main', 'task_name': 'Sub 1', 'status': 'open'}
        ]
        
        results = self.soap_server.TimeControlService.list_tasks(self.ctx, 'Main', 'open')
        
        self.mock_tracker.list_tasks.assert_called_with('Main', 'open')
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].task_name, 'Sub 1')
        self.assertIsInstance(results[0], self.soap_server.TaskModel)

    def test_update_task(self):
        self.mock_tracker.update_task.return_value = True
        result = self.soap_server.TimeControlService.update_task(
            self.ctx, "Main", "Old", "New", "2025-01-01", True, "Note", "done"
        )
        self.mock_tracker.update_task.assert_called_with(
            "Main", "Old", "New", "2025-01-01", True, "Note", "done", None, None, None,
            priority=None, clear_due_date=False,
            start_date=None, clear_start_date=False
        )
        self.assertTrue(result)

    def test_update_task_with_priority(self):
        """
        priority is appended after task_id in the @rpc signature (not
        grouped with the other content fields before it), so existing
        positional callers that already pass task_id aren't shifted - see
        TimeTrackerSOAP_Server.py's update_task comment for why.
        """
        self.mock_tracker.update_task.return_value = True
        result = self.soap_server.TimeControlService.update_task(
            self.ctx, "Main", "Old", "New", "2025-01-01", True, "Note", "done", None, None, None, 7, 4
        )
        self.mock_tracker.update_task.assert_called_with(
            "Main", "Old", "New", "2025-01-01", True, "Note", "done", None, None, None,
            priority=4, task_id=7, clear_due_date=False,
            start_date=None, clear_start_date=False
        )
        self.assertTrue(result)

    def test_update_task_clear_due_date(self):
        """
        clear_due_date is appended last in the @rpc signature, for the same
        positional-dispatch reason as priority. A caller that omits it gets
        None from spyne, which must not read as a request to clear.
        """
        self.mock_tracker.update_task.return_value = True
        result = self.soap_server.TimeControlService.update_task(
            self.ctx, "Main", "Old", None, None, None, None, None, None, None, None, None, None, True
        )
        _args, kwargs = self.mock_tracker.update_task.call_args
        self.assertTrue(kwargs["clear_due_date"])
        self.assertTrue(result)

    def test_start_work(self):
        self.mock_tracker.start_work.return_value = True
        self.assertTrue(self.soap_server.TimeControlService.start_work(self.ctx, "Main", "Sub"))
        self.mock_tracker.start_work.assert_called_with("Main", "Sub")

    def test_stop_work(self):
        self.mock_tracker.stop_work.return_value = False
        self.assertFalse(self.soap_server.TimeControlService.stop_work(self.ctx))
        self.mock_tracker.stop_work.assert_called_once()

    def test_get_current_work_active(self):
        self.mock_tracker.get_current_work.return_value = {
            'main_project_name': 'M',
            'task_name': 'S',
            'start_time': '2023-01-01',
            'id': 7,
        }
        
        result = self.soap_server.TimeControlService.get_current_work(self.ctx)
        
        self.assertIsInstance(result, self.soap_server.CurrentWorkModel)
        self.assertEqual(result.main_project_name, 'M')
        self.assertEqual(result.task_name, 'S')
        self.assertEqual(result.id, 7)

    def test_get_current_work_none(self):
        self.mock_tracker.get_current_work.return_value = None
        result = self.soap_server.TimeControlService.get_current_work(self.ctx)
        self.assertIsNone(result)

    def test_generate_daily_report_valid_date(self):
        self.mock_tracker.generate_daily_report.return_value = "Report"
        self.soap_server.TimeControlService.generate_daily_report(self.ctx, "2025-10-20")
        self.mock_tracker.generate_daily_report.assert_called_with(date(2025, 10, 20))

    def test_generate_daily_report_invalid_date(self):
        result = self.soap_server.TimeControlService.generate_daily_report(self.ctx, "not-a-date")
        self.assertTrue(result.startswith("Fehler"))
        self.mock_tracker.generate_daily_report.assert_not_called()

    def test_generate_date_range_report(self):
        self.mock_tracker.generate_date_range_report.return_value = "Range Report"
        self.soap_server.TimeControlService.generate_date_range_report(self.ctx, "2025-01-01", "2025-01-31")
        self.mock_tracker.generate_date_range_report.assert_called_with(date(2025, 1, 1), date(2025, 1, 31))


class TestTimeTrackerSOAP_ServerEndToEnd(unittest.TestCase):
    """
    Drives a real spyne WsgiApplication end-to-end with real SOAP envelopes,
    instead of mocking `ctx`. This exercises spyne's actual context/dispatch
    machinery (spyne.service.ServiceBase.call_wrapper calling the unbound
    @rpc functions), which is what caught that TimeControlService relied on
    a per-request `ctx.service` instance spyne never creates. The
    TestTimeTrackerSOAP_Server tests above call methods directly with a
    hand-built ctx and would not catch a regression of that bug.
    """

    @classmethod
    def setUpClass(cls):
        TimeTrackerSOAP_Server = _import_the_server()
        from spyne import Application
        from spyne.protocol.soap import Soap11
        from spyne.server.wsgi import WsgiApplication

        cls.soap_server = TimeTrackerSOAP_Server
        cls.wsgi_app = WsgiApplication(Application(
            [TimeTrackerSOAP_Server.TimeControlService],
            tns='spyne.examples.timecontrol',
            in_protocol=Soap11(validator='lxml'),
            out_protocol=Soap11(),
        ))

    def setUp(self):
        # Patch the name as bound inside TimeTrackerSOAP_Server (it was
        # imported there via `from tt.TimeTracker import TimeTracker`), so
        # the real TimeTracker (with its file I/O) never runs.
        patcher = patch('TimeTrackerSOAP_Server.TimeTracker')
        self.MockTimeTrackerClass = patcher.start()
        self.addCleanup(patcher.stop)
        self.mock_tracker = self.MockTimeTrackerClass.return_value

    def _post_soap(self, body_xml):
        envelope = (
            '<soap11env:Envelope '
            'xmlns:soap11env="http://schemas.xmlsoap.org/soap/envelope/" '
            'xmlns:tns="spyne.examples.timecontrol">'
            '<soap11env:Body>%s</soap11env:Body>'
            '</soap11env:Envelope>' % body_xml
        ).encode('utf-8')

        environ = {
            'REQUEST_METHOD': 'POST',
            'PATH_INFO': '/',
            'CONTENT_TYPE': 'text/xml; charset=utf-8',
            'CONTENT_LENGTH': str(len(envelope)),
            'wsgi.input': io.BytesIO(envelope),
            'wsgi.url_scheme': 'http',
            'SERVER_NAME': 'localhost',
            'SERVER_PORT': '8600',
        }

        captured = {}
        def start_response(status, headers):
            captured['status'] = status
            captured['headers'] = headers

        response_body = b''.join(self.wsgi_app(environ, start_response))
        return captured['status'], response_body

    def test_get_version_via_real_wsgi_dispatch(self):
        self.mock_tracker.get_version.return_value = "9.9.9"

        status, body = self._post_soap('<tns:get_version/>')

        self.assertTrue(status.startswith('200'), "status=%r body=%r" % (status, body))
        self.assertNotIn(b'Fault', body)
        self.assertIn(b'9.9.9', body)
        # Proves the 'method_call' event actually constructed a tracker for
        # this request -- under the old ctx.service-based code, spyne never
        # instantiated TimeControlService, so TimeTracker() was never called.
        self.MockTimeTrackerClass.assert_called_once()
        self.mock_tracker.get_version.assert_called_once()

    def test_add_main_project_via_real_wsgi_dispatch(self):
        status, body = self._post_soap(
            '<tns:add_main_project>'
            '<tns:main_project_name>Acme</tns:main_project_name>'
            '</tns:add_main_project>'
        )

        self.assertTrue(status.startswith('200'), "status=%r body=%r" % (status, body))
        self.assertNotIn(b'Fault', body)
        self.mock_tracker.add_main_project.assert_called_once_with("Acme")



    def test_a_call_gives_synchronisation_its_turn(self):
        """
        The reported failure: the worker was only ever started by the GUI, so
        a machine driven through this server recorded its changes correctly
        and then sat on them until somebody opened the interface.
        """
        if not self.soap_server.SYNC_AVAILABLE:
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
        ctx = MagicMock()
        with patch.object(self.soap_server.sync_engine, 'bring_up_to_date',
                          return_value={'applied': None, 'save_error': None}) as brought, \
             patch.object(self.soap_server.sync_engine, 'nudge') as nudged:
            self.soap_server._init_tracker_context(ctx)

        brought.assert_called_once()
        self.assertIs(brought.call_args[0][0], ctx.udc,
                      "synchronised something other than the tracker for this call")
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
                    patch.object(self.soap_server, 'SYNC_AVAILABLE', False), \
                    patch.object(importlib.util, 'find_spec', find_spec):
                type(self)('test_a_call_gives_synchronisation_its_turn').run(result)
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


class TestTheServerNamesItselfWithoutAsking(unittest.TestCase):
    """
    The class main() serves with. wsgiref's own asks a name server for the
    machine's name between taking the port and listening on it - which on
    GitHub's macOS runners went unanswered for longer than the example smoke
    test waits for the server. That test covers main(); this one, quickly,
    what the server calls itself instead.
    """

    @classmethod
    def setUpClass(cls):
        cls.soap_server = _import_the_server()

    def test_binds_and_has_its_name_and_port(self):
        from wsgiref.simple_server import WSGIRequestHandler
        asked = AssertionError('a name server was asked')
        with patch('socket.getfqdn', side_effect=asked), \
                patch('socket.gethostbyaddr', side_effect=asked), \
                patch('socket.gethostbyname', side_effect=asked), \
                patch('socket.gethostbyname_ex', side_effect=asked):
            server = self.soap_server._ServerWithoutNameLookup(('127.0.0.1', 0), WSGIRequestHandler)
        self.addCleanup(server.server_close)
        self.assertEqual(server.base_environ['SERVER_NAME'], socket.gethostname())
        self.assertEqual(server.base_environ['SERVER_PORT'], str(server.server_address[1]))


class TestImportingTheServer(unittest.TestCase):
    """
    How the two classes above deal with a server that will not import
    (issue #669). On Python 3.15 it would not, and what followed was worse
    than the error itself: the patch on tt.TimeTracker stayed for the rest
    of the run, and 211 tests elsewhere failed for it.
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

    def test_without_spyne_or_lxml_the_tests_are_skipped(self):
        real = importlib.util.find_spec
        for name in ('spyne', 'lxml'):
            with self.subTest(missing=name):
                def find_spec(wanted, *args, **kwargs):
                    return None if wanted == name else real(wanted, *args, **kwargs)
                # The server itself out of reach: a helper that went on to
                # import it after all fails here instead of importing it.
                with patch.object(importlib.util, 'find_spec', find_spec), \
                        patch.dict(sys.modules, {'TimeTrackerSOAP_Server': None}), \
                        self.assertRaises(unittest.SkipTest) as caught:
                    _import_the_server()
                self.assertIn(name, str(caught.exception))

    def test_with_both_installed_a_server_that_stops_is_an_error(self):
        """
        The server answers an ImportError of its own with sys.exit(1) - which
        is how the Python 3.12 break showed - and that was taken for "spyne
        is not installed".
        """
        real_import = builtins.__import__

        def stopping(name, *args, **kwargs):
            if name == 'TimeTrackerSOAP_Server':
                # As the server does it: sys.exit(1) while handling the
                # ImportError that stopped it.
                try:
                    raise ModuleNotFoundError("No module named 'spyne.util.six.moves'")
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
        self.assertIn("No module named 'spyne.util.six.moves'", str(error))
        self.assertIn('in stopping', str(error))

    def test_and_any_other_import_error_is_not_a_skip_either(self):
        with patch.object(importlib.util, 'find_spec', return_value=object()), \
                patch.dict(sys.modules, {'TimeTrackerSOAP_Server': None}):
            self.assertIsInstance(self._raised(_import_the_server), ImportError)

    def test_a_failed_import_takes_the_patch_on_tt_timetracker_away_again(self):
        import tt.TimeTracker
        real = tt.TimeTracker.TimeTracker

        class Probe(TestTimeTrackerSOAP_Server):
            pass
        # Should the class not see to it, this test does - or the patch
        # would stay for every test after it, the very thing tested here.
        self.addCleanup(lambda: 'tt_patcher' in Probe.__dict__ and Probe.tt_patcher.stop())

        with patch.object(sys.modules[__name__], '_import_the_server',
                          side_effect=ImportError('as on Python 3.15')):
            self.assertIsInstance(self._raised(Probe.setUpClass), ImportError)
        # What unittest does after a setUpClass that failed - tearDownClass
        # it leaves out.
        Probe.doClassCleanups()
        self.assertIs(tt.TimeTracker.TimeTracker, real)


if __name__ == '__main__':
    unittest.main()