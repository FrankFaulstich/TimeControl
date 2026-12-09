"""
End-to-end smoke test for the example scripts in examples/SOAP/.

Unlike test_TimeTrackerSOAP_Server.py (which mocks TimeTracker and calls the
rpc-decorated methods directly in-process, never touching real SOAP wire
traffic), this test starts the *actual* SOAP server as a subprocess and runs
each example script exactly as a user would from the command line, in the
order documented in examples/SOAP/README.md. Its purpose is to catch the
examples silently going out of sync with the real interface (e.g. a renamed
method or parameter) - a class of bug the mocked tests cannot see.

The server is pointed at a throwaway temporary directory for its
config.json/data.json, so this test never touches the real project data.
Nor does it send anything to the port the examples are written for: a
TimeControl server in real use may be listening there, and the examples
create projects and start work. The server started here gets a free port
of its own, and each example runs from a copy pointed at that port - the
change examples/SOAP/README.md asks of anyone whose server listens on
another port. Before the first example runs, the server answering there
has to show it is the one started here.

This test needs the 'zeep' package (the SOAP client library the examples
use) and 'spyne' and 'lxml' (the SOAP server's) to run, and skips itself
where one of them is not installed. Only there: with all three installed, a
server that does not start is a failure. Hidden as a skip, a Python version
that breaks spyne - 3.12 did, and 3.15 again - would go unnoticed.
"""

import builtins
import http.server
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tokenize
import unittest
import urllib.error
import urllib.request
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
EXAMPLES_DIR = os.path.join(REPO_ROOT, 'examples', 'SOAP')
SOAP_SERVER_SCRIPT = os.path.join(REPO_ROOT, 'TimeTrackerSOAP_Server.py')

# The address the examples are written for. This test never sends anything
# there; it is what gets replaced in their copies.
DOCUMENTED_PORT = 8600
DOCUMENTED_URL = f"http://localhost:{DOCUMENTED_PORT}"
# Must match the PROJECT_NAME / TASK_NAME constants hardcoded in the example
# scripts themselves.
PROJECT_NAME = "SOAP Example Project"
TASK_NAME = "Write SOAP documentation"

# Asks for the projects as the examples' zeep would. Written out, so this
# test does not need the client library whose use it is testing.
LIST_PROJECTS_REQUEST = (
    '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
    'xmlns:tns="spyne.examples.timecontrol"><soapenv:Body><tns:list_main_projects>'
    '<tns:status_filter>all</tns:status_filter></tns:list_main_projects>'
    '</soapenv:Body></soapenv:Envelope>'
).encode('utf-8')

# Whether it is installed - not whether it imports, which is for the test
# itself to find out.
ZEEP_AVAILABLE = importlib.util.find_spec('zeep') is not None


def _missing_server_libraries():
    """Which of the libraries the SOAP server needs are not installed."""
    return [name for name in ('spyne', 'lxml') if importlib.util.find_spec(name) is None]


# Straight to the sandbox, whatever proxy the environment or the system
# names: a proxy would answer in its place, and the usual ways of exempting
# local addresses from one cover localhost, but not always 127.0.0.1.
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _environment_without_proxies():
    """
    os.environ for the examples, to the same effect for them: no proxy named,
    and NO_PROXY='*', which also keeps their client library from looking for
    one in the system settings.
    """
    environment = {name: value for name, value in os.environ.items()
                   if not name.lower().endswith('_proxy')}
    environment['NO_PROXY'] = '*'
    return environment


def _free_port():
    """A port of 127.0.0.1 nothing listens on right now, as the operating system picks one."""
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def _point_at(script, base_url, target_dir):
    """
    Copies an example into target_dir with DOCUMENTED_URL replaced by
    base_url, and returns the copy's path.

    Refuses an example it cannot point at base_url that way: one without
    DOCUMENTED_URL, or one whose code would still reach the documented port
    by other means - an f-string around the port number, say. Comments do
    not count; several examples explain the port in one.
    """
    with open(script, encoding='utf-8') as f:
        original = f.read()
    if DOCUMENTED_URL not in original:
        raise RuntimeError(f"{os.path.basename(script)} does not contain {DOCUMENTED_URL}, "
                           f"so it cannot be pointed at the server started for this test")
    copy = os.path.join(target_dir, os.path.basename(script))
    with open(copy, 'w', encoding='utf-8') as f:
        f.write(original.replace(DOCUMENTED_URL, base_url))
    # The port as a number of its own: base_url's may well have it inside.
    documented_port = re.compile(r'(?<![0-9])%d(?![0-9])' % DOCUMENTED_PORT)
    with open(copy, encoding='utf-8') as f:
        for token in tokenize.generate_tokens(f.readline):
            if token.type != tokenize.COMMENT and documented_port.search(token.string):
                raise RuntimeError(f"{os.path.basename(script)} line {token.start[0]} still "
                                   f"reaches port {DOCUMENTED_PORT}: {token.line.strip()}")
    return copy


@unittest.skipUnless(ZEEP_AVAILABLE, "zeep is not installed (pip install zeep); skipping SOAP example smoke test")
class TestSoapExamplesSmoke(unittest.TestCase):

    startup_timeout = 60

    @classmethod
    def setUpClass(cls):
        missing = _missing_server_libraries()
        if missing:
            raise unittest.SkipTest("The SOAP server needs %s (pip install spyne lxml)"
                                    % " and ".join(missing))
        cls.sandbox_dir = tempfile.mkdtemp(prefix="timecontrol_soap_smoke_")
        port = _free_port()
        cls.base_url = f"http://127.0.0.1:{port}"
        # A project no other server has, as the name of the sandbox is
        # unique: the proof that the server answering at base_url is the one
        # started here. It is not part of the request asking for it, so a
        # server cannot answer with it by repeating what it was sent.
        cls.marker = "Smoke test " + os.path.basename(cls.sandbox_dir)
        with open(os.path.join(cls.sandbox_dir, 'config.json'), 'w', encoding='utf-8') as f:
            json.dump({"soap_port": port, "data_file": "data.json", "language": "en"}, f)
        with open(os.path.join(cls.sandbox_dir, 'data.json'), 'w', encoding='utf-8') as f:
            json.dump({"projects": [{"main_project_name": cls.marker, "tasks": [], "status": "open"}]}, f)
        os.mkdir(os.path.join(cls.sandbox_dir, 'examples'))

        # Run from the sandbox directory so the server reads/writes its
        # config.json and data.json there instead of the real project files.
        # Unbuffered: a server that is stopped for not answering would take
        # what it had printed but not yet written with it, and the report
        # below would not say how far it got.
        cls.server_process = subprocess.Popen(
            [sys.executable, '-u', SOAP_SERVER_SCRIPT],
            cwd=cls.sandbox_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

        # A cold CI runner can take a while to build spyne's lxml-based
        # schema validator the first time it runs, so this is deliberately
        # generous: a healthy server usually answers within a second or
        # two, but a slow machine should not turn into a flaky build.
        try:
            ready = cls._wait_for_server(timeout=cls.startup_timeout)
        except Exception:
            cls._stop_server()
            shutil.rmtree(cls.sandbox_dir, ignore_errors=True)
            raise
        if not ready:
            output = cls._stop_server() or "(no output captured)"
            shutil.rmtree(cls.sandbox_dir, ignore_errors=True)
            raise RuntimeError(f"SOAP server did not become ready in time. Last attempt: "
                               f"{cls.last_attempt}. Output:\n{output}")

    @classmethod
    def _wait_for_server(cls, timeout):
        """
        Waits for the server started here to answer, and makes sure it is that one.

        True once the answer lists the sandbox's own project, False if the
        process exits or nothing answers in time. Anything else answering
        at base_url is an error: the examples would then be run against a
        server that is not this test's.
        """
        deadline = time.time() + timeout
        # For the report if nothing answers. URLError(...) means no connection
        # was made: refused, or left to time out, as macOS does with a port
        # that is taken but not yet listened on. A bare TimeoutError or
        # RemoteDisconnected means one was made and no answer came.
        cls.last_attempt = "none made"
        while time.time() < deadline:
            if cls.server_process.poll() is not None:
                return False
            try:
                request = urllib.request.Request(f"{cls.base_url}/", data=LIST_PROJECTS_REQUEST, headers={
                    'Content-Type': 'text/xml; charset=utf-8', 'SOAPAction': '"list_main_projects"'})
                with DIRECT.open(request, timeout=2) as response:
                    answer = response.read().decode('utf-8', 'replace')
            except urllib.error.HTTPError as error:
                # Something answered, and not as this server would.
                answer = f"HTTP {error.code} {error.reason}"
                error.close()
            except OSError as error:
                # Not listening yet, or no answer in time - a refused
                # connection, a reset one or a timeout alike.
                cls.last_attempt = repr(error)
                time.sleep(0.5)
                continue
            if cls.marker in answer:
                return True
            raise RuntimeError(f"Something other than the SOAP server started for this test answers "
                               f"at {cls.base_url}, so the examples are not run against it. "
                               f"It answered: {answer[:300]!r}")
        return False

    @classmethod
    def _stop_server(cls):
        """Terminates the server process (if still running) and returns whatever it printed."""
        if cls.server_process.poll() is None:
            cls.server_process.terminate()
            try:
                cls.server_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                cls.server_process.kill()
                cls.server_process.wait(timeout=5)
        try:
            return cls.server_process.stdout.read()
        except ValueError:
            return ""
        finally:
            cls.server_process.stdout.close()

    @classmethod
    def tearDownClass(cls):
        cls._stop_server()
        shutil.rmtree(cls.sandbox_dir, ignore_errors=True)

    def _run_example(self, script_name):
        """Runs an example script as documented (`python examples/SOAP/<script>`), from its copy for this server."""
        script = _point_at(os.path.join(EXAMPLES_DIR, script_name), self.base_url,
                           os.path.join(self.sandbox_dir, 'examples'))
        result = subprocess.run(
            [sys.executable, script],
            capture_output=True,
            text=True,
            timeout=15,
            env=_environment_without_proxies(),
        )
        self.assertEqual(
            result.returncode, 0,
            f"{script_name} exited with {result.returncode}.\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        return result.stdout

    # Test methods are numbered (and therefore run in that order, since
    # unittest sorts test names alphabetically by default) because the
    # examples themselves are a sequence: each one builds on state created
    # by the previous one, just like a user following the README would.

    def test_01_create_project(self):
        output = self._run_example("01_create_project.py")
        self.assertIn(PROJECT_NAME, output)

    def test_02_create_task(self):
        output = self._run_example("02_create_task.py")
        self.assertIn(TASK_NAME, output)

    def test_03_start_work(self):
        output = self._run_example("03_start_work.py")
        self.assertIn("Started work on", output)
        self.assertIn("Currently active", output)
        self.assertIn(TASK_NAME, output)

    def test_04_stop_work(self):
        output = self._run_example("04_stop_work.py")
        self.assertIn("stopped", output)

    def test_05_daily_report(self):
        output = self._run_example("05_daily_report.py")
        # The task we started and stopped work on above should show up in
        # today's report.
        self.assertIn(TASK_NAME, output)


class TestAServerThatDoesNotStart(unittest.TestCase):
    """
    Is a failure, not a skip (issue #669). Until then, a server whose output
    so much as mentioned spyne was taken for one where spyne is not
    installed - and on Python 3.12 the break was just such an output.
    """

    def test_is_reported_with_what_it_printed(self):
        if _missing_server_libraries():
            self.skipTest("spyne and lxml are not installed, so the smoke test skips instead")
        scratch = tempfile.mkdtemp(prefix="timecontrol_soap_broken_")
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        broken = os.path.join(scratch, 'broken_server.py')
        with open(broken, 'w', encoding='utf-8') as f:
            f.write("print(\"ModuleNotFoundError: No module named 'spyne.util.six.moves'\")\n"
                    "raise SystemExit(1)\n")

        class Probe(TestSoapExamplesSmoke):
            pass
        module = sys.modules[__name__]
        with mock.patch.object(module, 'SOAP_SERVER_SCRIPT', broken):
            try:
                Probe.setUpClass()
            except unittest.SkipTest as skipped:
                self.fail("skipped instead: %s" % skipped)
            except RuntimeError as error:
                self.assertIn("spyne.util.six.moves", str(error))
                # Read and closed, not left for the garbage collector.
                self.assertTrue(Probe.server_process.stdout.closed)
            else:
                Probe._stop_server()
                shutil.rmtree(Probe.sandbox_dir, ignore_errors=True)
                self.fail("the broken server was taken for a running one")

    def test_nor_is_one_that_never_answers_reported_without_what_it_printed(self):
        """
        Which it would lose to being stopped if it held it in a buffer - and
        that is all there is to tell how far it got.
        """
        if _missing_server_libraries():
            self.skipTest("spyne and lxml are not installed, so the smoke test skips instead")
        scratch = tempfile.mkdtemp(prefix="timecontrol_soap_silent_")
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        silent = os.path.join(scratch, 'silent_server.py')
        with open(silent, 'w', encoding='utf-8') as f:
            f.write("import time\nprint('About to listen')\ntime.sleep(60)\n")

        class Probe(TestSoapExamplesSmoke):
            startup_timeout = 3
        module = sys.modules[__name__]
        with mock.patch.object(module, 'SOAP_SERVER_SCRIPT', silent):
            with self.assertRaises(RuntimeError) as stopped:
                Probe.setUpClass()
        self.assertIn("About to listen", str(stopped.exception))
        # Refused or timed out, as the system has it - but an attempt that failed.
        self.assertIn("Last attempt: URLError(", str(stopped.exception))
        self.assertIsNotNone(Probe.server_process.poll())
        self.assertFalse(os.path.exists(Probe.sandbox_dir))


class TestAMachineWhoseNameNobodyAnswersFor(unittest.TestCase):
    """
    As on GitHub's macOS runners, where looking up the machine's own name
    goes unanswered for a minute and more. The server used to make that
    lookup between taking its port and listening on it, so the smoke test
    above gave up on a server that had not even begun to listen - on every
    macOS run, unnoticed until issue #669, as it then passed for a skip.
    """

    def test_does_not_keep_the_server_from_answering(self):
        if _missing_server_libraries():
            self.skipTest("spyne and lxml are not installed, so the smoke test skips instead")
        scratch = tempfile.mkdtemp(prefix="timecontrol_soap_unnamed_")
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        # The real server, with every lookup of a host name or address
        # waiting for an answer that does not come.
        unnamed = os.path.join(scratch, 'server_on_an_unnamed_machine.py')
        with open(unnamed, 'w', encoding='utf-8') as f:
            f.write("import runpy, socket, sys, time\n"
                    "def unanswered(*args, **kwargs):\n"
                    "    time.sleep(3600)\n"
                    "for name in ('getfqdn', 'gethostbyaddr', 'gethostbyname', 'gethostbyname_ex'):\n"
                    "    setattr(socket, name, unanswered)\n"
                    "sys.path.insert(0, %r)\n"
                    "runpy.run_path(%r, run_name='__main__')\n"
                    % (os.path.dirname(SOAP_SERVER_SCRIPT), SOAP_SERVER_SCRIPT))

        class Probe(TestSoapExamplesSmoke):
            pass
        module = sys.modules[__name__]
        with mock.patch.object(module, 'SOAP_SERVER_SCRIPT', unnamed):
            Probe.setUpClass()
        self.addCleanup(Probe.tearDownClass)


class _Recorder(http.server.BaseHTTPRequestHandler):
    """Answers every request with the server's `status` and `body`, and notes what was asked."""

    def _answer(self):
        self.rfile.read(int(self.headers.get('Content-Length') or 0))
        self.server.seen.append((self.command, self.path))
        self.send_response(self.server.status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(self.server.body)))
        self.end_headers()
        self.wfile.write(self.server.body)

    do_GET = do_POST = do_PUT = do_DELETE = _answer

    def log_message(self, *args):
        pass


def _serve(test, status=200, body=b'[]'):
    """A _Recorder on a free port of 127.0.0.1, until `test` ends."""
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Recorder)
    server.seen, server.status, server.body = [], status, body
    threading.Thread(target=server.serve_forever, daemon=True).start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    return server


class TestTheExamplesOnlyReachTheServerStartedForThem(unittest.TestCase):
    """
    A TimeControl server in real use may already listen where the examples
    expect theirs. They create projects and start work, and must never do
    that anywhere but in the sandbox.
    """

    def test_a_server_that_is_not_the_sandbox_gets_no_example_request(self):
        if not ZEEP_AVAILABLE or _missing_server_libraries():
            self.skipTest("zeep, spyne and lxml are not all installed, so the smoke test skips instead")
        scratch = tempfile.mkdtemp(prefix="timecontrol_soap_foreign_")
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        # Alive the whole time, as a server would be that found its port
        # taken by another on a more specific address and bound anyway.
        stand_in = os.path.join(scratch, 'stand_in_server.py')
        with open(stand_in, 'w', encoding='utf-8') as f:
            f.write("import time\ntime.sleep(60)\n")
        module = sys.modules[__name__]

        for status in (200, 404):
            with self.subTest(answering=status):
                foreign = _serve(self, status=status)

                class Probe(TestSoapExamplesSmoke):
                    # Not the minute a server may need to start: the stand-in
                    # never does, and only an answer from elsewhere ends the wait.
                    startup_timeout = 5
                result = unittest.TestResult()
                with mock.patch.object(module, 'SOAP_SERVER_SCRIPT', stand_in), \
                        mock.patch.object(module, '_free_port', return_value=foreign.server_address[1]):
                    unittest.defaultTestLoader.loadTestsFromTestCase(Probe).run(result)

                self.assertEqual(result.testsRun, 0)
                self.assertEqual(len(result.errors), 1, result.errors)
                self.assertIn("Something other than the SOAP server started for this test",
                              result.errors[0][1])
                # The one request that showed it - and no example's.
                self.assertEqual(foreign.seen, [('POST', '/')])
                self.assertIsNotNone(Probe.server_process.poll())
                self.assertTrue(Probe.server_process.stdout.closed)
                self.assertFalse(os.path.exists(Probe.sandbox_dir))

    def test_every_example_runs_from_a_copy_pointed_at_the_sandbox(self):
        scratch = tempfile.mkdtemp(prefix="timecontrol_soap_copies_")
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        os.mkdir(os.path.join(scratch, 'examples'))
        smoke = TestSoapExamplesSmoke('test_01_create_project')
        smoke.sandbox_dir = scratch
        # A free port can have the documented one inside, and is no less free for it.
        smoke.base_url = 'http://127.0.0.1:5%d' % DOCUMENTED_PORT
        ran = []

        def run(args, **kwargs):
            ran.append(args[-1])
            return subprocess.CompletedProcess(args, 0, stdout='', stderr='')

        scripts = sorted(name for name in os.listdir(EXAMPLES_DIR) if name.endswith('.py'))
        self.assertTrue(scripts)
        with mock.patch.object(subprocess, 'run', run):
            for name in scripts:
                smoke._run_example(name)
        self.assertEqual(len(ran), len(scripts))
        for name, script in zip(scripts, ran):
            with self.subTest(name):
                self.assertEqual(os.path.dirname(script), os.path.join(scratch, 'examples'))
                with open(os.path.join(EXAMPLES_DIR, name), encoding='utf-8') as f:
                    original = f.read()
                with open(script, encoding='utf-8') as f:
                    copy = f.read()
                self.assertIn(DOCUMENTED_URL, original)
                self.assertEqual(copy, original.replace(DOCUMENTED_URL, smoke.base_url))

    def test_an_example_that_cannot_be_pointed_at_the_sandbox_is_refused(self):
        scratch = tempfile.mkdtemp(prefix="timecontrol_soap_refused_")
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        target = os.path.join(scratch, 'copies')
        os.mkdir(target)
        examples = {
            # Neither DOCUMENTED_URL nor the port as one number.
            'computed_url.py': 'SOAP_URL = "http://localhost:%%d/?wsdl" %% (%d + 1)\n' % (DOCUMENTED_PORT - 1),
            'built_url.py': ('# Talks to %s, like the others.\n'
                             'PORT = %d\n'
                             'SOAP_URL = f"http://localhost:{PORT}/?wsdl"\n' % (DOCUMENTED_URL, DOCUMENTED_PORT)),
        }
        for name, text in examples.items():
            with self.subTest(name):
                script = os.path.join(scratch, name)
                with open(script, 'w', encoding='utf-8') as f:
                    f.write(text)
                with self.assertRaises(RuntimeError) as refused:
                    _point_at(script, 'http://127.0.0.1:1', target)
                self.assertIn(name, str(refused.exception))

    def test_waiting_rides_out_a_connection_that_times_out_or_is_reset(self):
        class Waiting(TestSoapExamplesSmoke):
            base_url = 'http://127.0.0.1:1'
            marker = 'Smoke test sandbox'
            server_process = mock.Mock(**{'poll.return_value': None})
        answer = mock.MagicMock()
        answer.__enter__.return_value.read.return_value = (
            b'<tns:main_project_name>Smoke test sandbox</tns:main_project_name>')
        tries = [TimeoutError('timed out'), ConnectionResetError('reset'),
                 urllib.error.URLError('refused'), answer]
        with mock.patch.object(DIRECT, 'open', side_effect=tries) as opening, \
                mock.patch.object(time, 'sleep'):
            self.assertTrue(Waiting._wait_for_server(timeout=5))
        self.assertEqual(opening.call_count, 4)

    def test_a_server_gone_before_the_first_attempt_is_not_reported_with_an_earlier_one(self):
        """The last attempt of a wait before it, which the report would otherwise repeat."""
        class Gone(TestSoapExamplesSmoke):
            base_url = 'http://127.0.0.1:1'
            server_process = mock.Mock(**{'poll.return_value': 1})
            last_attempt = "URLError(ConnectionRefusedError(61, 'from a wait before'))"
        with mock.patch.object(DIRECT, 'open') as opening:
            self.assertFalse(Gone._wait_for_server(timeout=5))
        opening.assert_not_called()
        self.assertEqual(Gone.last_attempt, "none made")

    def test_proxy_settings_are_passed_by(self):
        """Neither the probe nor an example goes by way of a proxy, which would answer for the sandbox."""
        sandbox = _serve(self, body=b'[{"main_project_name": "Smoke test sandbox"}]')
        proxy = _serve(self)
        scratch = tempfile.mkdtemp(prefix="timecontrol_soap_proxy_")
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        os.mkdir(os.path.join(scratch, 'examples'))
        source = os.path.join(scratch, 'source')
        os.mkdir(source)
        with open(os.path.join(source, 'asking.py'), 'w', encoding='utf-8') as f:
            f.write("import urllib.request\n"
                    "print(sorted(urllib.request.getproxies().items()))\n"
                    "urllib.request.urlopen('%s/projects').read()\n" % DOCUMENTED_URL)

        class Smoke(TestSoapExamplesSmoke):
            base_url = 'http://127.0.0.1:%d' % sandbox.server_address[1]
            marker = 'Smoke test sandbox'
            sandbox_dir = scratch
            server_process = mock.Mock(**{'poll.return_value': None})
        proxy_url = 'http://127.0.0.1:%d' % proxy.server_address[1]
        named = {name: proxy_url for name in ('HTTP_PROXY', 'http_proxy', 'ALL_PROXY', 'all_proxy')}
        # urlopen() keeps one opener per process and reads the proxy settings
        # only when it builds it - which an earlier test may have done.
        # Without it, a probe gone back to urlopen() would take no notice of
        # the proxy set here.
        with mock.patch.dict(os.environ, named), \
                mock.patch.object(urllib.request, '_opener', None), \
                mock.patch.object(sys.modules[__name__], 'EXAMPLES_DIR', source):
            for name in ('NO_PROXY', 'no_proxy'):
                os.environ.pop(name, None)
            self.assertTrue(Smoke._wait_for_server(timeout=5))
            output = Smoke('test_01_create_project')._run_example('asking.py')
        self.assertEqual(proxy.seen, [])
        self.assertEqual(len(sandbox.seen), 2, sandbox.seen)
        self.assertEqual(output.strip(), "[('no', '*')]")


class TestWhatCountsAsInstalled(unittest.TestCase):
    """
    The checks that decide on the skip ask whether zeep, spyne and lxml are
    installed, not whether they import (issue #669). One that is installed
    and will not import has to reach the smoke test above and fail it there.
    """

    def test_a_library_that_will_not_import_still_counts(self):
        # Asked here and not of the checks under test, which would
        # otherwise decide for themselves whether they are tested.
        if any(importlib.util.find_spec(name) is None for name in ('zeep', 'spyne', 'lxml')):
            self.skipTest("not installed here, so the smoke test skips anyway")
        real_import = builtins.__import__

        def breaking(name, *args, **kwargs):
            if name.split('.')[0] in ('zeep', 'spyne', 'lxml'):
                raise ImportError("as on a Python version that broke " + name)
            return real_import(name, *args, **kwargs)

        spec = importlib.util.spec_from_file_location('_soap_examples_again', __file__)
        again = importlib.util.module_from_spec(spec)
        with mock.patch.object(builtins, '__import__', breaking):
            spec.loader.exec_module(again)
            self.assertTrue(again.ZEEP_AVAILABLE)
            self.assertEqual(again._missing_server_libraries(), [])


if __name__ == '__main__':
    unittest.main()
