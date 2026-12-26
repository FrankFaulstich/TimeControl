import ast
import unittest
import unittest.mock
import os
import shutil
import sys
import tempfile
import types
import zipfile

# Add parent directory to path to import modules from root
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import TimeTrackerSL_GUI
import update
from tests.streamlit_support import importing_streamlit, streamlit_installed

class TestStreamlitGUI(unittest.TestCase):
    """
    Unit tests for the Streamlit GUI startup script.
    These tests use mocks to avoid actually starting servers or opening windows.
    """

    @unittest.mock.patch('TimeTrackerSL_GUI.os.path.exists')
    @unittest.mock.patch('TimeTrackerSL_GUI.json.load')
    @unittest.mock.patch('TimeTrackerSL_GUI.subprocess.Popen')
    @unittest.mock.patch('TimeTrackerSL_GUI.webview.create_window')
    @unittest.mock.patch('TimeTrackerSL_GUI.webview.start')
    @unittest.mock.patch('TimeTrackerSL_GUI.time.sleep')
    def test_start_streamlit_server_default_port(self, mock_sleep, mock_webview_start, mock_create_window, mock_popen, mock_json_load, mock_exists):
        """
        Tests if the server and window are created with default values when config is empty.
        """
        # --- Setup ---
        # Simulate that config.json exists but is empty or doesn't contain the port
        mock_exists.return_value = True
        mock_json_load.return_value = {}

        # --- Action ---
        TimeTrackerSL_GUI.start_streamlit_server()

        # --- Assertions ---
        # 1. Check if Streamlit process was started with the default port 8501
        mock_popen.assert_called_once()
        args, _ = mock_popen.call_args
        self.assertIn('8501', args[0])

        # 2. Check if the webview window was created
        mock_create_window.assert_called_once()
        _args, kwargs = mock_create_window.call_args
        self.assertEqual('http://localhost:8501', _args[1])
        self.assertEqual(kwargs.get('width'), 800) # Check default width

        # 3. Check if the webview event loop was started
        mock_webview_start.assert_called_once()

    @unittest.mock.patch('TimeTrackerSL_GUI.os.path.exists')
    @unittest.mock.patch('TimeTrackerSL_GUI.json.load')
    @unittest.mock.patch('TimeTrackerSL_GUI.subprocess.Popen')
    @unittest.mock.patch('TimeTrackerSL_GUI.webview.create_window')
    @unittest.mock.patch('TimeTrackerSL_GUI.webview.start')
    @unittest.mock.patch('TimeTrackerSL_GUI.time.sleep')
    def test_start_streamlit_server_restores_window_position(self, mock_sleep, mock_webview_start, mock_create_window, mock_popen, mock_json_load, mock_exists):
        """
        Regression test: the window's last saved position (window_x/window_y)
        must be restored on startup, not just its size - as long as that
        position is still on a currently connected screen. sys.platform on
        the test runner may or may not be 'darwin'; either way
        _safe_window_position must pass an on-main-screen position through
        unchanged (on non-macOS it's always a no-op passthrough; on macOS
        (0, 0, 1512, 982) is squarely inside the real main screen).
        """
        # --- Setup ---
        mock_exists.return_value = True
        mock_json_load.return_value = {
            'window_width': 1200,
            'window_height': 800,
            'window_x': 100,
            'window_y': 100,
        }

        # --- Action ---
        TimeTrackerSL_GUI.start_streamlit_server()

        # --- Assertions ---
        mock_create_window.assert_called_once()
        _args, kwargs = mock_create_window.call_args
        self.assertEqual(kwargs.get('width'), 1200)
        self.assertEqual(kwargs.get('height'), 800)
        self.assertEqual(kwargs.get('x'), 100)
        self.assertEqual(kwargs.get('y'), 100)

    # --- _safe_window_position: direct unit tests ---
    #
    # pywebview's Cocoa backend expresses x/y relative to the *main*
    # screen's own top-left corner, y increasing downward (see move()/
    # get_position() in webview/platforms/cocoa.py) - not the raw AppKit
    # frame coordinates webview.screens reports (origin at the bottom-left
    # of the whole desktop, y increasing upward). These tests fake out
    # AppKit directly (rather than webview.screens) so they can exercise
    # that exact conversion with real, verified monitor geometry: a 1512x982
    # main screen at (0, 0) and a 2560x1440 second screen at (-415, 982) -
    # i.e. positioned *above* the main screen and offset slightly to the
    # left, which is what produces the legitimate negative y values a naive
    # same-space comparison mistakes for "off-screen".

    @staticmethod
    def _fake_appkit(main_frame, screen_frames):
        """Builds a minimal fake `AppKit` good enough to stand in for NSScreen/NSMakeRect/NSIntersectsRect."""
        def make_rect(x, y, w, h):
            return types.SimpleNamespace(
                origin=types.SimpleNamespace(x=x, y=y),
                size=types.SimpleNamespace(width=w, height=h),
            )

        def intersects(a, b):
            return not (
                a.origin.x + a.size.width <= b.origin.x
                or b.origin.x + b.size.width <= a.origin.x
                or a.origin.y + a.size.height <= b.origin.y
                or b.origin.y + b.size.height <= a.origin.y
            )

        def fake_screen(frame):
            screen = unittest.mock.MagicMock()
            screen.frame.return_value = frame
            return screen

        fake = unittest.mock.MagicMock()
        fake.NSMakeRect.side_effect = make_rect
        fake.NSIntersectsRect.side_effect = intersects
        fake.NSScreen.mainScreen.return_value.frame.return_value = make_rect(*main_frame)
        fake.NSScreen.screens.return_value = [fake_screen(make_rect(*fr)) for fr in screen_frames]
        return fake

    def test_safe_window_position_noop_on_non_darwin(self):
        """Not a macOS-specific concept there, and no AppKit to talk to - always pass x/y through unchanged."""
        with unittest.mock.patch('TimeTrackerSL_GUI.sys.platform', 'win32'):
            result = TimeTrackerSL_GUI._safe_window_position(265, -662, 1200, 800)
        self.assertEqual(result, (265, -662))

    def test_safe_window_position_none_input_passes_through(self):
        result = TimeTrackerSL_GUI._safe_window_position(None, None, 1200, 800)
        self.assertEqual(result, (None, None))

    def test_safe_window_position_on_main_screen(self):
        fake_appkit = self._fake_appkit(
            main_frame=(0, 0, 1512, 982),
            screen_frames=[(0, 0, 1512, 982), (-415, 982, 2560, 1440)],
        )
        with unittest.mock.patch('TimeTrackerSL_GUI.sys.platform', 'darwin'), \
             unittest.mock.patch.dict(sys.modules, {'AppKit': fake_appkit}):
            result = TimeTrackerSL_GUI._safe_window_position(100, 100, 1200, 800)
        self.assertEqual(result, (100, 100))

    def test_safe_window_position_on_second_screen_above_main(self):
        """
        Regression test: this is the exact (265, -662) value from the
        original bug report. A naive comparison against webview.screens'
        raw coordinates rejects it as "off-screen" every time - but given
        this real monitor arrangement (second screen above and slightly
        left of the main one), it is a perfectly valid, currently-visible
        position spanning both screens, and must be preserved.
        """
        fake_appkit = self._fake_appkit(
            main_frame=(0, 0, 1512, 982),
            screen_frames=[(0, 0, 1512, 982), (-415, 982, 2560, 1440)],
        )
        with unittest.mock.patch('TimeTrackerSL_GUI.sys.platform', 'darwin'), \
             unittest.mock.patch.dict(sys.modules, {'AppKit': fake_appkit}):
            result = TimeTrackerSL_GUI._safe_window_position(265, -662, 1200, 800)
        self.assertEqual(result, (265, -662))

    def test_safe_window_position_ignores_offscreen_saved_position(self):
        """
        A position from a monitor arrangement that no longer applies (e.g.
        the second screen above the main one, from the previous test, has
        since been unplugged) must not be handed to pywebview as-is -
        passing an (x, y) that isn't on any currently connected screen
        crashes the Cocoa backend outright on window creation. Falling back
        to (None, None) lets pywebview pick a safe default placement
        instead.

        y=-1800 (deep within where the removed second screen used to be)
        rather than the -662 used above: with only the main screen left, the
        window's bottom edge at -662 would still dip down far enough to
        overlap the top of the main screen (800px is a lot of window), which
        would make it a bad example of "genuinely off-screen".
        """
        fake_appkit = self._fake_appkit(
            main_frame=(0, 0, 1512, 982),
            screen_frames=[(0, 0, 1512, 982)],  # second screen no longer connected
        )
        with unittest.mock.patch('TimeTrackerSL_GUI.sys.platform', 'darwin'), \
             unittest.mock.patch.dict(sys.modules, {'AppKit': fake_appkit}):
            result = TimeTrackerSL_GUI._safe_window_position(265, -1800, 1200, 800)
        self.assertEqual(result, (None, None))

    def test_safe_window_position_handles_no_screens_reported(self):
        """No connected screens at all must also fall back safely, not crash."""
        fake_appkit = self._fake_appkit(main_frame=(0, 0, 1512, 982), screen_frames=[])
        with unittest.mock.patch('TimeTrackerSL_GUI.sys.platform', 'darwin'), \
             unittest.mock.patch.dict(sys.modules, {'AppKit': fake_appkit}):
            result = TimeTrackerSL_GUI._safe_window_position(100, 100, 1200, 800)
        self.assertEqual(result, (None, None))

    def test_safe_window_position_swallows_errors(self):
        """Purely defensive - any AppKit failure must fall back, not crash startup."""
        fake_appkit = unittest.mock.MagicMock()
        fake_appkit.NSScreen.mainScreen.side_effect = RuntimeError("boom")
        with unittest.mock.patch('TimeTrackerSL_GUI.sys.platform', 'darwin'), \
             unittest.mock.patch.dict(sys.modules, {'AppKit': fake_appkit}):
            result = TimeTrackerSL_GUI._safe_window_position(100, 100, 1200, 800)
        self.assertEqual(result, (None, None))

    @unittest.mock.patch('TimeTrackerSL_GUI.os.path.exists')
    @unittest.mock.patch('TimeTrackerSL_GUI.json.load')
    @unittest.mock.patch('TimeTrackerSL_GUI.subprocess.Popen')
    @unittest.mock.patch('TimeTrackerSL_GUI.webview.create_window')
    @unittest.mock.patch('TimeTrackerSL_GUI.webview.start')
    @unittest.mock.patch('TimeTrackerSL_GUI.time.sleep')
    def test_start_streamlit_server_starts_mcp_server_when_enabled(self, mock_sleep, mock_webview_start, mock_create_window, mock_popen, mock_json_load, mock_exists):
        """
        The optional MCP server must only be started as a second subprocess
        when explicitly enabled in config.json, using the configured port.
        """
        mock_exists.return_value = True
        mock_json_load.return_value = {'mcp_server_enabled': True, 'mcp_port': 8765}

        TimeTrackerSL_GUI.start_streamlit_server()

        self.assertEqual(mock_popen.call_count, 2)
        mcp_call_args = mock_popen.call_args_list[1][0][0]
        self.assertIn('TimeTrackerMCP_Server.py', mcp_call_args)

    @unittest.mock.patch('TimeTrackerSL_GUI.os.path.exists')
    @unittest.mock.patch('TimeTrackerSL_GUI.json.load')
    @unittest.mock.patch('TimeTrackerSL_GUI.subprocess.Popen')
    @unittest.mock.patch('TimeTrackerSL_GUI.webview.create_window')
    @unittest.mock.patch('TimeTrackerSL_GUI.webview.start')
    @unittest.mock.patch('TimeTrackerSL_GUI.time.sleep')
    def test_start_streamlit_server_skips_mcp_server_by_default(self, mock_sleep, mock_webview_start, mock_create_window, mock_popen, mock_json_load, mock_exists):
        """The MCP server must not be started unless explicitly enabled."""
        mock_exists.return_value = True
        mock_json_load.return_value = {}

        TimeTrackerSL_GUI.start_streamlit_server()

        mock_popen.assert_called_once()

    @unittest.mock.patch('TimeTrackerSL_GUI.os.path.exists')
    @unittest.mock.patch('TimeTrackerSL_GUI.json.load')
    @unittest.mock.patch('TimeTrackerSL_GUI.subprocess.Popen')
    @unittest.mock.patch('TimeTrackerSL_GUI.webview.create_window')
    @unittest.mock.patch('TimeTrackerSL_GUI.webview.start')
    @unittest.mock.patch('TimeTrackerSL_GUI.time.sleep')
    def test_start_streamlit_server_skips_mcp_server_for_stdio_transport(self, mock_sleep, mock_webview_start, mock_create_window, mock_popen, mock_json_load, mock_exists):
        """
        With the stdio transport, the MCP client spawns
        TimeTrackerMCP_Server.py itself and talks to it over stdin/stdout, so
        the GUI must not also launch it as a background subprocess - even if
        'mcp_server_enabled' is true.
        """
        mock_exists.return_value = True
        mock_json_load.return_value = {'mcp_server_enabled': True, 'mcp_transport': 'stdio', 'mcp_port': 8765}

        TimeTrackerSL_GUI.start_streamlit_server()

        mock_popen.assert_called_once()

    def test_save_window_state_persists_position(self):
        """
        Regression test: closing the window must persist both size AND
        position to config.json (a prior refactor accidentally dropped
        window_x/window_y, so only the size was ever restored).
        """
        mock_window = unittest.mock.MagicMock()
        mock_window.width = 1024
        mock_window.height = 768
        mock_window.x = 50
        mock_window.y = 75

        with unittest.mock.patch('TimeTrackerSL_GUI.os.path.exists', return_value=True), \
             unittest.mock.patch('builtins.open', unittest.mock.mock_open()), \
             unittest.mock.patch('TimeTrackerSL_GUI.json.load', return_value={}), \
             unittest.mock.patch('TimeTrackerSL_GUI.json.dump') as mock_json_dump:
            TimeTrackerSL_GUI.save_window_state(mock_window)

        saved_config = mock_json_dump.call_args[0][0]
        self.assertEqual(saved_config['window_width'], 1024)
        self.assertEqual(saved_config['window_height'], 768)
        self.assertEqual(saved_config['window_x'], 50)
        self.assertEqual(saved_config['window_y'], 75)

    def test_set_macos_dock_icon_noop_on_non_darwin(self):
        """
        The Dock-icon override is a macOS-only concept (AppKit doesn't exist
        elsewhere); it must not even attempt to import AppKit on other
        platforms.
        """
        fake_appkit = unittest.mock.MagicMock()
        with unittest.mock.patch('TimeTrackerSL_GUI.sys.platform', 'win32'), \
             unittest.mock.patch.dict(sys.modules, {'AppKit': fake_appkit}):
            TimeTrackerSL_GUI._set_macos_dock_icon()

        fake_appkit.NSImage.alloc.assert_not_called()
        fake_appkit.NSApplication.sharedApplication.assert_not_called()

    def test_set_macos_dock_icon_sets_icon_on_darwin(self):
        """
        On macOS, the Dock icon shown while this app runs must be replaced
        with our own icon (see _set_macos_dock_icon's docstring for why:
        launching via python.org's python3 otherwise shows the Python.app
        rocket-ship icon instead).
        """
        fake_appkit = unittest.mock.MagicMock()
        fake_image = fake_appkit.NSImage.alloc.return_value.initByReferencingFile_.return_value
        fake_image.isValid.return_value = True

        with unittest.mock.patch('TimeTrackerSL_GUI.sys.platform', 'darwin'), \
             unittest.mock.patch.dict(sys.modules, {'AppKit': fake_appkit}):
            TimeTrackerSL_GUI._set_macos_dock_icon()

        fake_appkit.NSImage.alloc.return_value.initByReferencingFile_.assert_called_once_with(TimeTrackerSL_GUI.ICON_FILE)
        fake_appkit.NSApplication.sharedApplication.return_value.setApplicationIconImage_.assert_called_once_with(fake_image)

    def test_set_macos_dock_icon_swallows_errors(self):
        """Icon setting is purely cosmetic - any failure here must never break startup."""
        fake_appkit = unittest.mock.MagicMock()
        fake_appkit.NSImage.alloc.side_effect = RuntimeError("boom")

        with unittest.mock.patch('TimeTrackerSL_GUI.sys.platform', 'darwin'), \
             unittest.mock.patch.dict(sys.modules, {'AppKit': fake_appkit}):
            TimeTrackerSL_GUI._set_macos_dock_icon()  # must not raise


class TestStreamlitGathersNoUsageStatistics(unittest.TestCase):
    """
    Issue #642: the gathering wrapped every st.* call, 10-27% of building a
    page. Switched off on the command line, on both ways Streamlit is started.
    """

    OPTION = ['--browser.gatherUsageStats', 'false']

    def _started_with(self, frozen):
        """The command line start_streamlit_server() hands to Popen."""
        with unittest.mock.patch.object(TimeTrackerSL_GUI, '_is_frozen', return_value=frozen), \
             unittest.mock.patch('TimeTrackerSL_GUI.os.path.exists', return_value=False), \
             unittest.mock.patch('TimeTrackerSL_GUI.subprocess.Popen') as popen, \
             unittest.mock.patch('TimeTrackerSL_GUI.webview.create_window'), \
             unittest.mock.patch('TimeTrackerSL_GUI.webview.start'), \
             unittest.mock.patch('TimeTrackerSL_GUI.time.sleep'):
            TimeTrackerSL_GUI.start_streamlit_server()
        return popen.call_args_list[0].args[0]

    def _passes_the_option(self, command):
        pairs = [command[i:i + 2] for i in range(len(command) - 1)]
        self.assertIn(self.OPTION, pairs, command)

    def test_a_source_checkout(self):
        command = self._started_with(frozen=False)
        self.assertEqual(command[1:4], ['-m', 'streamlit', 'run'])
        self._passes_the_option(command)

    def test_the_windows_build(self):
        """It starts itself again, and that run hands Streamlit its command line."""
        self.assertIn('--tc-streamlit-subprocess', self._started_with(frozen=True))
        if not streamlit_installed():
            self.skipTest('streamlit is not installed')
        # Imported here, and not by the patch below on its own: see
        # tests/streamlit_support.py.
        with importing_streamlit():
            import streamlit.web.cli    # noqa: F401
        with unittest.mock.patch.object(sys, 'argv', ['TimeControl.exe']), \
             unittest.mock.patch.dict(os.environ), \
             unittest.mock.patch('streamlit.web.cli.main') as streamlit_main:
            TimeTrackerSL_GUI._run_streamlit_subprocess('8501', 'true')
            command = list(sys.argv)
        streamlit_main.assert_called_once_with()
        self.assertEqual(command[:2], ['streamlit', 'run'])
        self._passes_the_option(command)

    def test_each_option_is_one_streamlit_knows(self):
        """A misspelt one would stop Streamlit starting at all."""
        if not streamlit_installed():
            self.skipTest('streamlit is not installed')
        with importing_streamlit():
            from streamlit import config
        options = TimeTrackerSL_GUI.STREAMLIT_OPTIONS
        self.assertEqual(len(options) % 2, 0)
        for name in options[::2]:
            self.assertTrue(name.startswith('--'), name)
            config.get_option(name[2:])     # raises for an unknown one


class TestCarryingOutARestart(unittest.TestCase):
    """
    The half of issue #572 that lives here.

    The application cannot restart itself from inside the Streamlit process:
    that process is a child, and Streamlit has replaced its sys.argv with the
    script path alone, so the command line the user started is not knowable
    there. It ends with a distinct exit code instead, and this process - the
    one that does still hold that command line - acts on it.
    """

    def _run(self, exit_code, view_mode='webview'):
        """start_streamlit_server() with a child that ended in a given way."""
        child = unittest.mock.MagicMock()
        child.poll.return_value = exit_code
        child.returncode = exit_code
        with unittest.mock.patch('TimeTrackerSL_GUI.os.path.exists', return_value=True), \
             unittest.mock.patch('TimeTrackerSL_GUI.json.load',
                                 return_value={'view_mode': view_mode}), \
             unittest.mock.patch('TimeTrackerSL_GUI.subprocess.Popen',
                                 return_value=child), \
             unittest.mock.patch('TimeTrackerSL_GUI.webview.create_window'), \
             unittest.mock.patch('TimeTrackerSL_GUI.webview.start'), \
             unittest.mock.patch('TimeTrackerSL_GUI.webbrowser.open'), \
             unittest.mock.patch('TimeTrackerSL_GUI.time.sleep'):
            return TimeTrackerSL_GUI.start_streamlit_server(), child

    def test_the_request_is_passed_back_to_the_caller(self):
        asked, _child = self._run(TimeTrackerSL_GUI.RESTART_EXIT_CODE)
        self.assertTrue(asked)

    def test_a_plain_exit_is_not_a_restart(self):
        """The Exit button ends the same process with 0. It must stay closed."""
        asked, _child = self._run(0)
        self.assertFalse(asked)

    def test_a_crash_is_not_a_restart(self):
        asked, _child = self._run(1)
        self.assertFalse(asked)

    def test_closing_the_window_is_not_a_restart(self):
        """
        Then the child is still running and we kill it. None is what a
        process that never exited reports - and it must not match.
        """
        asked, child = self._run(None)
        self.assertFalse(asked)
        child.terminate.assert_called_once_with()

    def test_a_request_still_arrives_without_the_webview_window(self):
        """The browser branch reaches the same end by a different route."""
        asked, _child = self._run(TimeTrackerSL_GUI.RESTART_EXIT_CODE,
                                  view_mode='browser')
        self.assertTrue(asked)

    def test_a_running_child_is_not_killed_when_it_asked_for_a_restart(self):
        """It has already gone; terminate() would be aimed at nothing."""
        _asked, child = self._run(TimeTrackerSL_GUI.RESTART_EXIT_CODE)
        child.terminate.assert_not_called()

    def test_nothing_can_ask_when_the_update_module_is_missing(self):
        """
        RESTART_EXIT_CODE falls back to None there, and None is exactly what
        a killed child reports - so the fallback must not be matchable.
        """
        with unittest.mock.patch.object(TimeTrackerSL_GUI,
                                        'RESTART_EXIT_CODE', None):
            self.assertFalse(TimeTrackerSL_GUI._asked_for_restart(None))


class TestARollbackSticks(unittest.TestCase):
    """
    Issue #597. A source checkout updates itself, in two halves that run here:
    on the way out it downloads a newer release, on the way in it installs
    whatever update.zip is waiting. After Restore Previous Version both halves
    put the version the user had just rolled back from straight back, at the
    next start, without asking.
    """

    def setUp(self):
        # The note and update.zip both live in the installation, which for
        # these tests is a scratch directory to work in.
        scratch = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, scratch, True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(scratch)
        for name, value in (('_is_frozen', unittest.mock.MagicMock(return_value=False)),
                            ('install_update', unittest.mock.MagicMock()),
                            ('download_update', unittest.mock.MagicMock()),
                            ('check_for_updates_if_due', unittest.mock.MagicMock(
                                return_value=((True, '4.25', 'https://example.invalid/4.25.zip'), 0)))):
            patcher = unittest.mock.patch.object(TimeTrackerSL_GUI, name, value)
            setattr(self, name.strip('_'), patcher.start())
            self.addCleanup(patcher.stop)

    def _waiting(self, version):
        with zipfile.ZipFile(update.UPDATE_ZIP_FILE, 'w') as archive:
            archive.writestr('Owner-TimeControl-abc/tt/TimeTracker.py',
                             '    VERSION = "%s"\n' % version)

    def _roll_back_from(self, version):
        with zipfile.ZipFile('prev-version.zip', 'w') as archive:
            archive.writestr('Owner-TimeControl-old/marker.py', 'x')
        self.assertTrue(update.restore_previous_version(rolled_back_from=version))

    def test_the_whole_story_from_the_issue(self):
        """
        On 4.24 with 4.25 released: update, roll back, close, start again.
        It has to stay on 4.24 - and the button must still bring 4.25 back.
        """
        self._roll_back_from('4.25')

        TimeTrackerSL_GUI.fetch_update_for_next_start('4.24')
        self.download_update.assert_not_called()

        self._waiting('4.25')         # left by some earlier session
        self.assertFalse(TimeTrackerSL_GUI.install_waiting_update())
        self.install_update.assert_not_called()
        self.assertFalse(os.path.exists(update.UPDATE_ZIP_FILE),
                         'kept, it would be offered for install at every start')

        update.forget_declined_version()          # what the button does
        self._waiting('4.25')
        self.assertTrue(TimeTrackerSL_GUI.install_waiting_update())
        self.install_update.assert_called_once_with()

    def test_a_later_release_still_comes_in_by_itself(self):
        self._roll_back_from('4.25')
        self.check_for_updates_if_due.return_value = (
            (True, '4.26', 'https://example.invalid/4.26.zip'), 0)
        TimeTrackerSL_GUI.fetch_update_for_next_start('4.24')
        self.download_update.assert_called_once_with('https://example.invalid/4.26.zip')
        self._waiting('4.26')
        self.assertTrue(TimeTrackerSL_GUI.install_waiting_update())

    def test_without_a_rollback_nothing_changes(self):
        TimeTrackerSL_GUI.fetch_update_for_next_start('4.24')
        self.download_update.assert_called_once_with('https://example.invalid/4.25.zip')
        self._waiting('4.25')
        self.assertTrue(TimeTrackerSL_GUI.install_waiting_update())

    def test_a_waiting_zip_that_does_not_say_its_version_is_installed(self):
        """As every update.zip always was: nobody can tell it is the declined one."""
        self._roll_back_from('4.25')
        with open(update.UPDATE_ZIP_FILE, 'wb') as handle:
            handle.write(b'not readable')
        self.assertTrue(TimeTrackerSL_GUI.install_waiting_update())

    def test_nothing_waiting_installs_nothing(self):
        self.assertFalse(TimeTrackerSL_GUI.install_waiting_update())
        self.install_update.assert_not_called()

    def test_nothing_for_a_frozen_build(self):
        """It never fetches or installs anything the user did not click."""
        self.is_frozen.return_value = True
        self._waiting('4.25')
        self.assertFalse(TimeTrackerSL_GUI.install_waiting_update())
        TimeTrackerSL_GUI.fetch_update_for_next_start('4.24')
        self.check_for_updates_if_due.assert_not_called()
        self.install_update.assert_not_called()

    def test_nor_without_the_update_module(self):
        self._waiting('4.25')
        with unittest.mock.patch.object(TimeTrackerSL_GUI, 'UPDATE_AVAILABLE', False):
            self.assertFalse(TimeTrackerSL_GUI.install_waiting_update())
            TimeTrackerSL_GUI.fetch_update_for_next_start('4.24')
        self.check_for_updates_if_due.assert_not_called()

    def test_no_release_means_no_download(self):
        self.check_for_updates_if_due.return_value = ((False, None, None), 0)
        TimeTrackerSL_GUI.fetch_update_for_next_start('4.25')
        self.download_update.assert_not_called()

    def test_nor_does_no_answer(self):
        self.check_for_updates_if_due.return_value = (None, 0)
        with unittest.mock.patch('builtins.print') as said:
            TimeTrackerSL_GUI.fetch_update_for_next_start('4.24')
        self.download_update.assert_not_called()
        said.assert_called_once_with('Checking for updates...')     # and not an error

    def test_what_github_said_a_moment_ago_does(self):
        """Issue #661: closed within ten minutes of the interface asking."""
        self.check_for_updates_if_due.return_value = (
            (True, '4.25', 'https://example.invalid/4.25.zip'), 540.0)
        TimeTrackerSL_GUI.fetch_update_for_next_start('4.24')
        self.download_update.assert_called_once_with('https://example.invalid/4.25.zip')

    def test_a_failing_check_does_not_stop_the_application_closing(self):
        self.check_for_updates_if_due.side_effect = RuntimeError('offline')
        TimeTrackerSL_GUI.fetch_update_for_next_start('4.24')
        self.download_update.assert_not_called()

    def test_the_check_is_against_the_version_running(self):
        TimeTrackerSL_GUI.fetch_update_for_next_start('4.24')
        self.check_for_updates_if_due.assert_called_once_with('4.24')

    def test_a_declined_zip_that_cannot_be_deleted_does_not_stop_the_start(self):
        self._roll_back_from('4.25')
        self._waiting('4.25')
        with unittest.mock.patch('TimeTrackerSL_GUI.os.remove',
                                 side_effect=PermissionError('locked')):
            self.assertFalse(TimeTrackerSL_GUI.install_waiting_update())
        self.install_update.assert_not_called()


class TestTheLauncherUsesBothChecks(unittest.TestCase):
    """
    The two automatic steps of issue #597 run in the launcher's __main__,
    which a test cannot import. Read from the source instead: put back the old
    inline install or download there, and the rollback is undone again with
    every test still passing.
    """

    def _main_block(self):
        with open(TimeTrackerSL_GUI.__file__, encoding='utf-8') as handle:
            tree = ast.parse(handle.read())
        for node in tree.body:
            if (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
                    and isinstance(node.test.left, ast.Name)
                    and node.test.left.id == '__name__'):
                return node
        self.fail('no __main__ block')

    def _called(self, node):
        return [call.func.id for call in ast.walk(node)
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)]

    def test_both_steps_go_through_the_checks(self):
        called = self._called(self._main_block())
        self.assertIn('install_waiting_update', called)
        self.assertIn('fetch_update_for_next_start', called)

    def test_and_nothing_goes_round_them(self):
        called = self._called(self._main_block())
        for direct in ('install_update', 'download_update', 'check_for_updates',
                       'check_for_updates_if_due'):
            with self.subTest(call=direct):
                self.assertNotIn(direct, called)

    def test_the_running_version_is_what_it_checks_against(self):
        main = self._main_block()
        calls = [call for call in ast.walk(main) if isinstance(call, ast.Call)
                 and isinstance(call.func, ast.Name)
                 and call.func.id == 'fetch_update_for_next_start']
        self.assertEqual([ast.unparse(call.args[0]) for call in calls], ['tt.get_version()'])


if __name__ == '__main__':
    unittest.main()