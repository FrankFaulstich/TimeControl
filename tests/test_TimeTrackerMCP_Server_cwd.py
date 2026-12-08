"""
Regression tests for TimeTrackerMCP_Server.py's MCP-SDK compatibility.

Covers two things:

1. The server must resolve config.json/data.json relative to its OWN
   location on disk, not the process's current working directory.

   Why this matters: MCP clients launch this script with an undefined,
   unpredictable working directory - not the repo root - and do not
   reliably honor a `cwd` override in their server config even though
   some setups suggest one. Without the fix, every relative path
   here and inside TimeTracker/i18n (config.json, data.json, ...) resolves
   against that undefined cwd instead, so config.json is silently "not
   found" and the server falls back to defaults - including the wrong
   transport (streamable-http instead of the configured stdio) - which
   breaks the handshake with a stdio-based client without any visible
   error. See TimeTrackerMCP_Server.py's SCRIPT_DIR/os.chdir() comment for
   the fix itself.

2. The server must work correctly against BOTH major versions of the mcp
   Python SDK - v1.x (mcp.server.fastmcp.FastMCP) and v2.x
   (mcp.server.mcpserver.MCPServer).

   Why this matters: mcp 2.0 renamed/moved FastMCP to MCPServer with an
   incompatible constructor and no backwards-compatible import shim, which
   once already broke this server outright (see TimeTrackerMCP_Server.py's
   import-time comment). Neither this repo's own requirements pin nor an end
   user's own system Python (which is what an MCP client's stdio config
   often actually points at) is guaranteed to have one SDK major version
   over the other, so both need to keep working - and a future mcp release
   could silently break either code path again without a test exercising it.

Both build one minimal, self-contained copy of the server and its
dependencies (tt/, i18n.py) in a temporary "install" directory with its own
config.json (mcp_transport: "stdio"), then launch it with a *different*
temporary directory as its cwd - mirroring how an MCP client invokes it -
and drive a real MCP stdio client against it. Neither ever touches the real
project's config.json/data.json.

What differs for the SDK-version tests is which Python interpreter launches
that install: two disposable venvs are created, one with "mcp<2" and one
with "mcp>=2", so both SDK major versions actually get exercised end-to-end
rather than just whichever one happens to be installed in the environment
running the test suite itself. The test client side (ClientSession,
stdio_client) is unaffected by which SDK major version the server-side venv
has - the two communicate over the wire protocol, not shared Python
imports - so the outer test process's own installed mcp version is used for
that regardless of which server venv is under test.
"""

import asyncio
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import traceback
import tempfile
import unittest
import venv
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))

# Skipped where mcp is not installed, and only there (issue #669). An mcp
# that is installed and will not import is a fault - the way a Python
# version that breaks it shows - and fails this module rather than
# passing for one without it.
MCP_SDK_AVAILABLE = importlib.util.find_spec('mcp') is not None
if MCP_SDK_AVAILABLE:
    try:
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client, StdioServerParameters
    except ImportError as broken:
        # What went wrong goes into the message, frames and all, and the
        # context is suppressed: Python 3.15's traceback, writing out a chain
        # that leads to such an error, imports the broken package once more
        # and fails with it, taking the whole test run down with no result
        # at all. format_tb() only walks the frames.
        raise ImportError('mcp is installed and does not import: %r\n%s'
                          % (broken, ''.join(traceback.format_tb(broken.__traceback__)))) from None


def _venv_python(venv_dir):
    """Path to the interpreter inside a venv created by venv.create()."""
    if sys.platform == 'win32':
        return os.path.join(venv_dir, 'Scripts', 'python.exe')
    return os.path.join(venv_dir, 'bin', 'python')


def _what_went_wrong(failed):
    """What a failed venv or pip step says about itself, with the end of what it printed."""
    printed = getattr(failed, 'stderr', None) or getattr(failed, 'output', None) or ''
    if isinstance(printed, bytes):
        # As venv's ensurepip step and a timed-out pip hand it over.
        printed = printed.decode('utf-8', 'replace')
    return ('%s %s' % (failed, printed.strip()[-500:])).strip()


def _build_install_dir():
    """
    A minimal, self-contained copy of exactly what the MCP server needs to
    import and run - not the whole repo - so these tests never touch the
    real project's files.
    """
    install_dir = tempfile.mkdtemp(prefix="timecontrol_mcp_install_")
    shutil.copy(os.path.join(REPO_ROOT, 'TimeTrackerMCP_Server.py'), install_dir)
    shutil.copy(os.path.join(REPO_ROOT, 'i18n.py'), install_dir)
    shutil.copytree(
        os.path.join(REPO_ROOT, 'tt'),
        os.path.join(install_dir, 'tt'),
        ignore=shutil.ignore_patterns('__pycache__'),
    )
    with open(os.path.join(install_dir, 'config.json'), 'w', encoding='utf-8') as f:
        json.dump({"mcp_transport": "stdio", "language": "en", "data_file": "data.json"}, f)
    with open(os.path.join(install_dir, 'data.json'), 'w', encoding='utf-8') as f:
        json.dump({"projects": [], "next_id": 1}, f)
    return install_dir


async def _run_stdio_session(python_executable, server_script, launch_cwd, check):
    """
    Launches server_script over stdio with the given interpreter/cwd, drives
    a real MCP client session against it, and hands the session to `check`
    (an async callable) to do the actual assertions.
    """
    params = StdioServerParameters(
        command=python_executable,
        args=[server_script],
        # Deliberately NOT install_dir - this is the crux of the cwd
        # regression: the server must not need to be launched with any
        # particular cwd to find its own config.json/data.json.
        cwd=launch_cwd,
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await asyncio.wait_for(session.initialize(), timeout=15)
            await check(session)


async def _assert_server_responds(session, test_case):
    """Shared assertions for both the cwd test and the SDK-version tests."""
    tools = await session.list_tools()
    test_case.assertGreater(len(tools.tools), 0)

    result = await session.call_tool("get_version", {})
    text = result.content[0].text if result.content else None
    test_case.assertIsNotNone(text, "get_version returned no content")

    # A list-returning tool, not just get_version's plain string - v2
    # introduced explicit structured-output handling in its @tool()
    # decorator, so this specifically guards against a serialization
    # difference between the two SDK versions that a string-only check
    # wouldn't catch.
    projects_result = await session.call_tool("list_main_projects", {})
    test_case.assertIsNotNone(projects_result.content)


@unittest.skipUnless(MCP_SDK_AVAILABLE, "mcp SDK not installed (pip install mcp); skipping")
class TestMcpServerCwdIndependence(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.install_dir = _build_install_dir()
        cls.launch_cwd = tempfile.mkdtemp(prefix="timecontrol_mcp_launch_cwd_")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.install_dir, ignore_errors=True)
        shutil.rmtree(cls.launch_cwd, ignore_errors=True)

    def test_starts_in_stdio_mode_regardless_of_launch_cwd(self):
        server_script = os.path.join(self.install_dir, 'TimeTrackerMCP_Server.py')

        async def check(session):
            await _assert_server_responds(session, self)

        asyncio.run(_run_stdio_session(sys.executable, server_script, self.launch_cwd, check))


@unittest.skipUnless(MCP_SDK_AVAILABLE, "mcp SDK not installed (pip install mcp); skipping")
class TestMcpServerAcrossSdkMajorVersions(unittest.TestCase):
    """
    Runs the server under two disposable venvs - one pinned to "mcp<2", one
    to "mcp>=2" - so both SDK major versions are exercised end-to-end,
    regardless of which one happens to be installed in the environment
    running the test suite itself.
    """

    VENV_SPECS = {'v1': 'mcp<2', 'v2': 'mcp>=2'}

    @classmethod
    def setUpClass(cls):
        cls.install_dir = _build_install_dir()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.install_dir, ignore_errors=True)

    def _venv_with(self, label):
        """
        The interpreter of a disposable venv with VENV_SPECS[label] installed.

        Skips this test where that venv cannot be set up: no venv or pip
        support, no network, or no release of that SDK for this Python. Each
        test sets up its own, so the SDK version that cannot be installed
        does not take the other one's test with it.
        """
        constraint = self.VENV_SPECS[label]
        venv_dir = tempfile.mkdtemp(prefix=f"timecontrol_mcp_venv_{label}_")
        self.addCleanup(shutil.rmtree, venv_dir, ignore_errors=True)
        python_bin = _venv_python(venv_dir)
        problem = None
        try:
            venv.create(venv_dir, with_pip=True)
            subprocess.run(
                [python_bin, '-m', 'pip', 'install', '--quiet', constraint],
                check=True, timeout=180, capture_output=True, text=True,
            )
        except (OSError, subprocess.SubprocessError) as failed:
            problem = _what_went_wrong(failed)
        if problem is not None:
            self.skipTest(f"Could not set up an isolated venv for '{constraint}': {problem}")
        return python_bin

    def _check_under(self, label):
        python_bin = self._venv_with(label)
        server_script = os.path.join(self.install_dir, 'TimeTrackerMCP_Server.py')
        launch_cwd = tempfile.mkdtemp(prefix="timecontrol_mcp_launch_cwd_")
        try:
            async def check(session):
                await _assert_server_responds(session, self)

            asyncio.run(_run_stdio_session(python_bin, server_script, launch_cwd, check))
        finally:
            shutil.rmtree(launch_cwd, ignore_errors=True)

    def test_works_under_mcp_v1(self):
        self._check_under('v1')

    def test_works_under_mcp_v2(self):
        self._check_under('v2')


class TestABrokenSdkIsNotASkip(unittest.TestCase):
    """What the check above leaves to an mcp that is installed but broken."""

    def test_this_module_does_not_load(self):
        # Asked here and not of the check under test, which would otherwise
        # decide for itself whether it is tested.
        if importlib.util.find_spec('mcp') is None:
            self.skipTest("mcp is not installed")
        spec = importlib.util.spec_from_file_location('_mcp_cwd_again', __file__)
        again = importlib.util.module_from_spec(spec)
        # None in sys.modules makes that import fail, as a broken one would.
        with mock.patch.dict(sys.modules, {'mcp.client.stdio': None}), \
                self.assertRaises(ImportError) as caught:
            spec.loader.exec_module(again)
        self.assertIn('mcp is installed and does not import', str(caught.exception))
        self.assertIn(os.path.basename(__file__), str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)


class TestEachSdkVersionIsSetUpOnItsOwn(unittest.TestCase):
    """
    An SDK version that cannot be installed - no mcp 1.x for a new Python
    version, say - skips its own test and leaves the other one to run.

    venv.create(), pip and the MCP session are stand-ins here: nothing is
    installed or downloaded.
    """

    def _run(self, pip, create):
        """
        Runs TestMcpServerAcrossSdkMajorVersions with venv.create() doing
        what `create` does, and pip what `pip` does.
        """
        if importlib.util.find_spec('mcp') is None:
            self.skipTest("mcp is not installed, so the tests under both SDK versions skip anyway")

        class Probe(TestMcpServerAcrossSdkMajorVersions):
            pass
        made = []

        def creating(venv_dir, **kwargs):
            made.append(venv_dir)
            return create(venv_dir)
        session = mock.AsyncMock()
        result = unittest.TestResult()
        with mock.patch.object(venv, 'create', creating), \
                mock.patch.object(subprocess, 'run', lambda args, **kwargs: pip(args)), \
                mock.patch.object(sys.modules[__name__], '_run_stdio_session', session):
            unittest.defaultTestLoader.loadTestsFromTestCase(Probe).run(result)
        # One venv for each test, gone again whether the test ran, skipped
        # or failed.
        self.assertEqual(len(made), 2)
        for venv_dir in made:
            self.assertFalse(os.path.exists(venv_dir), venv_dir)
        return result, session

    def test_the_version_that_cannot_be_set_up_skips_alone(self):
        # Each way of failing gives pip and venv.create() stand-ins that fail
        # for one constraint, what the skip reason has to say, and what the
        # failing step printed, which the reason must not show as bytes.
        def no_release(constraint):
            def pip(args):
                if args[-1] == constraint:
                    raise subprocess.CalledProcessError(
                        1, args, output='', stderr='ERROR: No matching distribution found for ' + constraint)
                return subprocess.CompletedProcess(args, 0, '', '')
            return pip, lambda venv_dir: None, 'No matching distribution found for ' + constraint, None

        def hanging_pip(constraint):
            def pip(args):
                if args[-1] == constraint:
                    # Bytes, even though run() was asked for text.
                    raise subprocess.TimeoutExpired(args, 180, output=b'',
                                                    stderr=b'WARNING: Retrying after connection broken')
                return subprocess.CompletedProcess(args, 0, '', '')
            return (pip, lambda venv_dir: None,
                    'timed out after 180 seconds WARNING: Retrying after connection broken',
                    'WARNING: Retrying after connection broken')

        def no_interpreter(constraint):
            def pip(args):
                if args[-1] == constraint:
                    raise FileNotFoundError(2, 'No such file or directory', args[0])
                return subprocess.CompletedProcess(args, 0, '', '')
            return pip, lambda venv_dir: None, 'No such file or directory', None

        def no_ensurepip(constraint):
            label = next(name for name, spec in TestMcpServerAcrossSdkMajorVersions.VENV_SPECS.items()
                         if spec == constraint)

            def create(venv_dir):
                if os.path.basename(venv_dir).startswith('timecontrol_mcp_venv_%s_' % label):
                    raise subprocess.CalledProcessError(1, [_venv_python(venv_dir), '-m', 'ensurepip'],
                                                        output=b'python3: No module named ensurepip\n')
            return ((lambda args: subprocess.CompletedProcess(args, 0, '', '')), create,
                    'returned non-zero exit status 1. python3: No module named ensurepip',
                    'python3: No module named ensurepip')

        for label, constraint in TestMcpServerAcrossSdkMajorVersions.VENV_SPECS.items():
            for failing in (no_release, hanging_pip, no_interpreter, no_ensurepip):
                with self.subTest(constraint=constraint, failing=failing.__name__):
                    pip, create, said, printed = failing(constraint)
                    result, session = self._run(pip, create)
                    self.assertEqual(result.testsRun, 2)
                    self.assertEqual((result.failures, result.errors), ([], []))
                    self.assertEqual(len(result.skipped), 1, result.skipped)
                    skipped, reason = result.skipped[0]
                    self.assertTrue(skipped.id().endswith('test_works_under_mcp_' + label))
                    self.assertIn(said, reason)
                    if printed:
                        self.assertNotIn("b'" + printed, reason)
                    # The other version's test did run, in a venv of its own.
                    other = next(name for name in TestMcpServerAcrossSdkMajorVersions.VENV_SPECS if name != label)
                    session.assert_called_once()
                    self.assertIn('timecontrol_mcp_venv_%s_' % other, session.call_args.args[0])

    def test_a_mistake_in_setting_one_up_is_not_a_skip(self):
        def create(venv_dir):
            raise TypeError('not a missing SDK')
        result, session = self._run(lambda args: subprocess.CompletedProcess(args, 0, '', ''), create)
        self.assertEqual(result.skipped, [])
        self.assertEqual(len(result.errors), 2)
        session.assert_not_called()


if __name__ == '__main__':
    unittest.main()
