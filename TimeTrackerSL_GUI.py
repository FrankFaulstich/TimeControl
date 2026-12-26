import json
import os
import subprocess
import sys
import webbrowser
try:
    import webview
except ImportError:
    webview = None
import time
import threading

from tt.TimeTracker import TimeTracker

try:
    from update import (check_for_updates_if_due, download_update, install_update,
                        clear_update_leftovers, install_exe_update,
                        pending_exe_update, relaunch_frozen, RESTART_EXIT_CODE,
                        UPDATE_ZIP_FILE, is_declined, waiting_update_version)
    UPDATE_AVAILABLE = True
except ImportError:
    UPDATE_AVAILABLE = False
    # Without the module nothing can ask for a restart. None rather than a
    # number so it cannot be matched by accident - a process that was killed
    # rather than exited reports None as its code.
    RESTART_EXIT_CODE = None

CONFIG_FILE = 'config.json'
ICON_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'sl', 'icon.png')

# Passed to Streamlit by both ways of starting it below (issue #642).
#
# Usage statistics are gathered by default, and the gathering wraps every
# st.* call: 10-27% of the time spent building the page - at the large test
# size 86 ms of a Today run, 118 ms of going back.
#
# On the command line, where this one list reaches both, rather than in a
# .streamlit/config.toml: Streamlit looks for that in the user's home, in the
# working directory and beside the script it runs - which in the Windows build
# is inside the .exe, so TimeControl.spec would have to bundle it as one more
# file.
STREAMLIT_OPTIONS = ['--browser.gatherUsageStats', 'false']


def _is_frozen():
    """Whether this is running as a PyInstaller-bundled executable."""
    return getattr(sys, 'frozen', False)


def _app_root():
    """
    Directory config.json/data.json should be read from and written to.

    In a normal source checkout this is simply this file's own directory -
    today's implicit assumption everywhere in this app, since every
    relative path to these two files already resolves against the
    process's cwd, which is the repo root whenever this script is launched
    the usual way. A PyInstaller-frozen build has no such checkout: this
    script and its bundled resources (sl/, locale/) live inside a temporary
    extraction folder that's recreated (and wiped) on every run, so
    config.json/data.json have to live next to the actual .exe instead, or
    the user's tasks would reset every time they start the app.
    """
    if _is_frozen():
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def _run_streamlit_subprocess(port, headless):
    """
    Runs Streamlit in-process for sl/SL_Menu.py.

    Only used when this exe is re-invoked with the '--tc-streamlit-subprocess'
    flag (see start_streamlit_server() below) - a frozen build has no
    separate Python interpreter or 'streamlit' command to hand to
    subprocess.Popen, only this one .exe, so it re-launches itself with this
    flag instead and takes this path rather than the normal GUI flow. A
    non-frozen run is unaffected: it still spawns 'python -m streamlit run'
    as a real subprocess, same as before.
    """
    # Streamlit defaults global.developmentMode to True unless its own
    # config.py's __file__ path contains "site-packages"/"dist-packages" -
    # true for a normal pip install, but never true for a PyInstaller-frozen
    # bundle (its modules live inside an archive, not a real site-packages
    # directory). Left alone, that misdetection makes Streamlit itself
    # reject the --server.port flag below with "server.port does not work
    # when global.developmentMode is true." Overriding it via this env var
    # (Streamlit's own documented STREAMLIT_<SECTION>_<OPTION> convention)
    # is the one override that's read before that check runs, regardless of
    # how the config option would otherwise resolve.
    os.environ['STREAMLIT_GLOBAL_DEVELOPMENT_MODE'] = 'false'
    from streamlit.web import cli as stcli
    base_dir = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
    sys.argv = [
        'streamlit', 'run', os.path.join(base_dir, 'sl', 'SL_Menu.py'),
        '--server.port', port, '--server.headless', headless,
    ] + STREAMLIT_OPTIONS
    stcli.main()

def _set_macos_dock_icon():
    """
    Replaces the Dock icon shown while this app runs.

    Launching a script with python.org's python3 goes through its bundled
    "Python.app" as soon as GUI features (like pywebview's Cocoa backend)
    are used, which shows that bundle's own icon - a rocket ship - in the
    Dock. pywebview doesn't offer any way to override this itself (its
    `icon=` option is GTK/QT only), but AppKit does, directly.
    """
    if sys.platform != 'darwin':
        return
    try:
        import AppKit
        image = AppKit.NSImage.alloc().initByReferencingFile_(ICON_FILE)
        if image and image.isValid():
            AppKit.NSApplication.sharedApplication().setApplicationIconImage_(image)
    except Exception:
        pass  # Cosmetic only - never let icon issues break startup.

def save_window_state(window):
    """Saves the current window dimensions and position to config.json.

    This function is typically called when the window is closing. It reads the
    existing configuration, updates it with the window's geometry, and writes
    it back to the file.

    Args:
        window: The pywebview window object whose state is to be saved.

    """
    try:
        config = {}
        if os.path.exists(CONFIG_FILE):
            with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                config = json.load(f)

        config['window_width'] = int(window.width)
        config['window_height'] = int(window.height)
        config['window_x'] = int(window.x)
        config['window_y'] = int(window.y)

        with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
            json.dump(config, f, indent=4)
    except Exception as e:
        print(f"Error saving window state: {e}")

def _safe_window_position(x, y, width, height):
    """
    Returns (x, y) unchanged if a window of the given size at that position
    would land on (at least partially overlap) a currently connected screen,
    otherwise (None, None) so pywebview falls back to its own default
    placement.

    A position saved from a monitor arrangement that no longer matches -
    most commonly, an external display that has since been disconnected -
    otherwise crashes the Cocoa pywebview backend outright on window
    creation: it can't resolve an NSScreen for a point that isn't on any
    screen, and its own move handler dies with
    "AttributeError: 'NoneType' object has no attribute 'frame'".

    This only does anything on macOS, and deliberately talks to AppKit
    directly rather than using webview.screens: pywebview's Cocoa backend
    expresses x/y relative to the *main* screen's own top-left corner, with
    y increasing downward (see its move()/get_position() in
    webview/platforms/cocoa.py), but webview.screens reports each screen's
    raw AppKit frame - origin at the bottom-left of the whole desktop, y
    increasing upward. Comparing the two directly (as an earlier version of
    this function did) silently rejects perfectly valid positions on any
    monitor other than the main one - in particular, a second monitor placed
    above the main one legitimately produces a *negative* y here, which is
    indistinguishable from "off-screen" without converting coordinate
    spaces first. On any other platform this just returns (x, y) unchanged;
    there's no evidence of the equivalent crash happening there.
    """
    if x is None or y is None:
        return None, None
    if sys.platform != 'darwin':
        return x, y
    try:
        import AppKit
        main = AppKit.NSScreen.mainScreen().frame()
        raw_x = main.origin.x + x
        raw_top = main.origin.y + main.size.height - y
        target = AppKit.NSMakeRect(raw_x, raw_top - height, width, height)
        for screen in AppKit.NSScreen.screens():
            if AppKit.NSIntersectsRect(target, screen.frame()):
                return x, y
        return None, None
    except Exception:
        return None, None

def install_waiting_update():
    """
    Installs an update.zip left by an earlier session, unless it is the
    version the user rolled back from.

    A source checkout only. The update unpacks .py files over the checkout,
    which is meaningless for a frozen build: it has none to overwrite and
    would not pick up the change anyway.

    The waiting zip is checked against the rollback because an update.zip
    does not say who wanted it. One the user asked for - with the button -
    comes with the note already taken away (see update.forget_declined_version),
    so what is left matching it is one nobody asked for.

    :return: True if an update was installed and the application has to be
        started again to run it.
    """
    if not UPDATE_AVAILABLE or _is_frozen() or not os.path.exists(UPDATE_ZIP_FILE):
        return False
    version = waiting_update_version()
    if is_declined(version):
        print(f"Not installing version {version}: you rolled back from it. "
              "The update button in the application still installs it.")
        try:
            os.remove(UPDATE_ZIP_FILE)
        except OSError:
            pass
        return False
    print("Update found. Installing...")
    install_update()
    return True


def fetch_update_for_next_start(current_version):
    """
    Downloads a newer release on the way out, for install_waiting_update() to
    install at the next start - unless it is the version the user rolled back
    from. Then it is only reported; the notice in the application still
    offers it.

    GitHub is not asked again if it was only just now, by the interface or at
    the last start: then the answer from that time does.

    A source checkout only, like the install. A frozen build never fetches
    anything the user did not click.

    :param current_version: The version this process is running.
    """
    if not UPDATE_AVAILABLE or _is_frozen():
        return
    print("Checking for updates...")
    try:
        found, _age = check_for_updates_if_due(current_version)
        if found is None:       # no answer from GitHub
            return
        is_update, new_version, url = found
        if not (is_update and url):
            return
        if is_declined(new_version):
            print(f"Version {new_version} is available, but you rolled back from it, "
                  "so it is not downloaded. The update button in the application "
                  "still installs it.")
            return
        print("New version " + new_version + " is available. Downloading...")
        download_update(url)
    except Exception as e:
        print(f"Error checking for updates: {e}")


def _asked_for_restart(exit_code):
    """
    Whether the Streamlit process ended by asking to be started again.

    A process that was killed rather than ended reports None, which must not
    be read as a request - and is what RESTART_EXIT_CODE falls back to when
    the update module is missing, so both halves of this check matter.
    """
    return exit_code is not None and exit_code == RESTART_EXIT_CODE


def start_streamlit_server():
    """
    Initializes and runs the pywebview GUI for the Streamlit app.

    This function performs the following steps:

    1. Reads `config.json` to get the configured port and last window geometry.
    2. Starts the Streamlit server as a background subprocess.
    3. Creates a `pywebview` window pointing to the local Streamlit URL.
    4. Sets up an event handler to save the window state upon closing.
    5. Starts a monitoring thread that closes the window if the Streamlit
       server process terminates unexpectedly (e.g., via the Exit button).
    6. Starts the main `pywebview` event loop.
    7. Terminates the Streamlit subprocess when the `pywebview` window is closed.

    :return: True if the application asked to be started again rather than
        closed - see update.request_restart(). The Streamlit process cannot
        do that itself; this is the process that knows how it was started.
    """

    port = 8501 # Default Streamlit port
    width = 800
    height = 600
    x = None
    y = None
    view_mode = 'webview'
    mcp_server_enabled = False
    mcp_transport = 'http'
    mcp_port = 8700

    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                config = json.load(f)
                port = config.get('streamlit_port', 8501)
                width = config.get('window_width', 800)
                height = config.get('window_height', 600)
                x = config.get('window_x', None)
                y = config.get('window_y', None)
                view_mode = config.get('view_mode', 'webview')
                mcp_server_enabled = config.get('mcp_server_enabled', False)
                mcp_transport = config.get('mcp_transport', 'http')
                mcp_port = config.get('mcp_port', 8700)
        except (json.JSONDecodeError, IOError) as e:
            print(f"Warning: Could not read config.json. Using default settings. Error: {e}")

    print(f"Starting TimeControl GUI on port {port}...")

    # Determine headless mode based on webview availability
    headless_mode = "true"

    # Use sys.executable to ensure the same python environment is used. A
    # frozen build has no separate interpreter/script to point at here -
    # sys.executable IS this .exe - so it re-invokes itself with a sentinel
    # flag instead (handled at the top of __main__ below) rather than
    # "python -m streamlit run ...".
    if _is_frozen():
        cmd = [sys.executable, '--tc-streamlit-subprocess', str(port), headless_mode]
    else:
        cmd = [sys.executable, "-m", "streamlit", "run", os.path.join("sl", "SL_Menu.py"), "--server.port", str(port), "--server.headless", headless_mode] + STREAMLIT_OPTIONS

    process = subprocess.Popen(cmd)

    # The MCP server is a separate, optional long-running process (like the
    # SOAP server), started here only if the user opted in via config.json.
    # With the stdio transport there is nothing useful to launch here at
    # all - the MCP client spawns that process itself and talks to it
    # over its stdin/stdout directly.
    mcp_process = None
    if mcp_server_enabled and mcp_transport != 'stdio':
        print(f"Starting TimeControl MCP server on port {mcp_port}...")
        if _is_frozen():
            mcp_process = subprocess.Popen([sys.executable, '--tc-mcp-subprocess'])
        else:
            mcp_process = subprocess.Popen([sys.executable, "TimeTrackerMCP_Server.py"])

    def stop_mcp_server():
        if mcp_process and mcp_process.poll() is None:
            mcp_process.terminate()

    if webview and view_mode == 'webview':
        _set_macos_dock_icon()
        time.sleep(2) # Wait for Streamlit to initialize

        x, y = _safe_window_position(x, y, int(width), int(height))

        window = webview.create_window(
            "Time Control",
            f"http://localhost:{port}",
            width=int(width),
            height=int(height),
            x=x,
            y=y,
            frameless=False
        )
        
        # Save state when closing the window
        window.events.closing += lambda: save_window_state(window)
        
        # Monitor the Streamlit process and close the window if it exits
        def monitor_streamlit(proc, win):
            """Monitors the Streamlit process and closes the window if it exits.

            This function runs in a separate thread. It blocks until the Streamlit
            subprocess terminates, and then destroys the pywebview window. This
            ensures the GUI window closes when the server is stopped from within
            the Streamlit app (e.g., by clicking an 'Exit' button).

            Args:
                proc: The subprocess object for the Streamlit server.
                win: The pywebview window object.

            """
            proc.wait()
            try:
                win.destroy()
            except Exception:
                pass

        monitor_thread = threading.Thread(target=monitor_streamlit, args=(process, window))
        monitor_thread.daemon = True
        monitor_thread.start()

        webview.start()

        # Asked once, so the decision to kill it and the decision to come
        # back rest on the same observation. Polling again below could
        # answer differently - the child is free to exit in between - and
        # then the two would disagree about what just happened.
        exit_code = process.poll()
        if exit_code is None:
            process.terminate()
        stop_mcp_server()
        return _asked_for_restart(exit_code)
    else:
        if not webview:
            print("Warning: 'webview' module not found. Opening in system browser instead.")

        time.sleep(2)
        webbrowser.open(f"http://localhost:{port}")
        try:
            process.wait()
        except KeyboardInterrupt:
            if process.poll() is None:
                process.terminate()
        finally:
            stop_mcp_server()
        return _asked_for_restart(process.poll())

if __name__ == '__main__':
    # Sentinel re-launches: see start_streamlit_server()'s cmd construction
    # and _run_streamlit_subprocess()'s docstring above for why a frozen
    # build needs this instead of a plain subprocess invocation. When
    # present, this process IS that subprocess - run just that and exit,
    # skipping the normal GUI flow below entirely.
    if len(sys.argv) > 1 and sys.argv[1] == '--tc-streamlit-subprocess':
        _run_streamlit_subprocess(sys.argv[2], sys.argv[3])
        sys.exit(0)
    if len(sys.argv) > 1 and sys.argv[1] == '--tc-mcp-subprocess':
        import TimeTrackerMCP_Server
        TimeTrackerMCP_Server.main()
        sys.exit(0)

    if _is_frozen():
        os.chdir(_app_root())

    # A frozen build cannot overwrite the .exe it is running from, so an
    # update downloaded during an earlier session is swapped in here instead.
    # This is the one moment it can be: the sentinel re-launches above have
    # already returned, so no second process has been started from that image
    # yet. Renaming it aside is what Windows does allow - see update.py and
    # .github/workflows/probe-windows-selfupdate.yaml, in the git history.
    #
    # If the relaunch does not come off, carry on rather than exit: the code
    # already in memory is the old version, which is a worse outcome than a
    # restart but a far better one than a program that refuses to open.
    if UPDATE_AVAILABLE and _is_frozen():
        clear_update_leftovers()
        if pending_exe_update() and install_exe_update():
            print("Update installed. Restarting...")
            if relaunch_frozen():
                sys.exit(0)
            print("Could not restart. The update takes effect the next time "
                  "you start the application.")

    # The update mechanism downloads and unpacks a source-code zip over the
    # existing .py files (see update.py) - meaningless for a frozen build,
    # which has no loose source files to overwrite and would not pick up
    # the change anyway, so install_waiting_update() leaves it alone.
    if install_waiting_update():
        print("Restarting application...")
        # execv replaces this process without flushing what Python has
        # buffered, so the line above would never reach the log it is
        # meant to explain.
        sys.stdout.flush()
        os.execv(sys.executable, [sys.executable] + sys.argv)

    tt = TimeTracker()
    tt.initialize_dependencies()

    restart_requested = start_streamlit_server()

    # The application asked to come straight back rather than close - after
    # staging an update, or after rolling one back. This is the only process
    # that can do that: sys.argv here is still the command line the user
    # started, which is not true inside the Streamlit process (see
    # update.RESTART_EXIT_CODE). Coming back in means going past the
    # install-a-waiting-update.zip block above, which is what makes a staged
    # update take effect. execv does not return.
    #
    # Only a source checkout asks for this today; a frozen build's button
    # downloads and says so, because swapping its .exe needs a start with no
    # process running from that image. Should one ever ask, this is the wrong
    # way to bring it back: a frozen image must hand nothing of its own
    # unpacking to the process replacing it, which is what relaunch_frozen()
    # is for (and what the block above the Streamlit server uses).
    if restart_requested:
        print("Restarting at the application's request...")
        sys.stdout.flush()   # execv does not - see above
        os.execv(sys.executable, [sys.executable] + sys.argv)

    fetch_update_for_next_start(tt.get_version())
