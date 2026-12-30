import hashlib
import json
import re
import subprocess
import sys
import os
import threading
import time
from i18n import _
import requests
import zipfile
import shutil
from packaging.version import parse as parse_version
from i18n import _ # Import translation function
from tt import config_file
# The deadline every network call here runs under - see tt/deadline.py.
# Kept under this name: tt/sync_client.py imports it from here.
from tt.deadline import call_with_deadline as _call_with_deadline

UPDATE_ZIP_FILE = "update.zip"
CONFIG_FILE = "config.json"
PROTECTED_FILES = ["data.json", "config.json"] # Files that should not be overwritten during an update if they already exist

# Where the releases come from, when the configuration does not say.
#
# This is a property of the application rather than of an installation: this
# build was made from this repository and there is nothing for a user to
# decide. Reading it from config.json ALONE is what made the update check
# silently do nothing on Windows - the published release is one .exe, so a
# fresh installation is a directory holding that .exe and nothing else, and
# the config.json the application then writes for itself has a language in it
# and no repository. Every check found no repository to ask, said so on a
# console nobody sees, and reported "no update available" for ever.
#
# config.json still overrides it, which is what someone running a fork needs.
# An empty value there is a deliberate "do not check at all" and is honoured
# as such; only an absent one falls back here.
DEFAULT_GITHUB_REPO = "FrankFaulstich/TimeControl"

# --- Frozen (PyInstaller) build ---------------------------------------------
#
# A frozen build cannot be updated the way a source install is: there are no
# loose .py files to overwrite, and Windows refuses to overwrite an .exe that
# is currently running. What it does allow - established on a real Windows
# runner by a throwaway probe workflow, kept only in the git history as
# .github/workflows/probe-windows-selfupdate.yaml - is renaming
# the running image aside and putting a new one in its place, even with
# several processes started from that same image.
#
# So the update is split in two. The new build is downloaded next to the
# application while it runs, under a name of its own; the swap happens on the
# next start, at the one moment when only a single process is alive (see
# TimeTrackerSL_GUI.py). Nothing about the running installation is touched
# until the download is complete and has been checked.
WINDOWS_ASSET = "TimeControl.exe"       # release asset published by build-windows.yaml
PENDING_EXE = "TimeControl.exe.new"     # verified download, waiting for the next start
PREVIOUS_EXE = "TimeControl.exe.old"    # the image we replaced - our rollback
PARTIAL_EXE = "TimeControl.exe.part"    # download in progress, never swapped in
# Not a memory of the version rolled back from - only the name the running
# executable is moved aside under during a rollback, deleted at the next
# start. What the user declined is kept by remember_declined_version().
REJECTED_EXE = "TimeControl.exe.bad"
CHECKSUM_SUFFIX = ".sha256"

# A onefile build of this application is tens of megabytes. Anything close to
# this size is a truncated download or a GitHub error page that arrived with a
# 200, not a program - and the whole point of checking is that we are about to
# put the result in the place of the user's working executable.
MIN_EXE_BYTES = 5 * 1024 * 1024

# requests' own `timeout=` only bounds the connect()/read() phases of a
# socket that already knows its target address - it does NOT cover DNS
# resolution (socket.getaddrinfo()), which runs first. With no internet
# connection at all (especially on Windows, or whenever DNS packets are
# silently dropped rather than actively refused), that lookup can hang far
# longer than any requests-level timeout - the classic "app hangs with no
# internet" gotcha. These deadlines are set comfortably above the request's
# own worst case (timeout applies separately to connect and read, so
# ~2x timeout) so they only ever kick in for that pathological hang.
UPDATE_CHECK_DEADLINE = 15   # seconds - hard ceiling for the "is there a new release" request
DOWNLOAD_DEADLINE = 65       # seconds - hard ceiling for opening the download connection

# Exit code with which the application asks to be started again.
#
# Nothing in this module can restart the application itself. Every caller of
# the two functions below now runs inside the Streamlit script process, which
# is a child of TimeTrackerSL_GUI.py and does not know the command line that
# started the application: Streamlit overwrites it on the way in with just
# the script's own path (streamlit/web/bootstrap.py, _fix_sys_argv:
# `sys.argv = [main_script_path, *args]`). Re-executing sys.argv from there
# runs `python sl/SL_Menu.py` - the script on its own, with no Streamlit
# server around it - which is not the application.
#
# So the request travels outwards instead: this process ends with this code,
# and the launcher, which does know how it was started, acts on it.
RESTART_EXIT_CODE = 17


def request_restart():
    """
    Ends this process, asking the launcher to start the application again.

    Does not return. os._exit is deliberate - the same abrupt end the Exit
    button uses - because a Streamlit script cannot unwind to an exit from a
    widget callback. It also skips flushing, hence the two lines above it:
    without them the caller's last words are lost with the process.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(RESTART_EXIT_CODE)


# --- The check the interface makes ------------------------------------------
#
# The interface used to ask GitHub on every change of view and wait for the
# answer: 76-96 ms a time, some 640 ms the first, and up to the whole
# UPDATE_CHECK_DEADLINE on a bad network. The request is unauthenticated too,
# which GitHub allows sixty times an hour - nine steps through the menus spent
# six of them (issue #641).
#
# So the answer is kept for UPDATE_CHECK_INTERVAL and fetched by a thread of
# its own, and a view only ever reads what is already there. It is kept here
# and not in sl/SL_Menu.py: Streamlit runs that script as a new module on
# every run, so whatever it kept at module level would be gone by the next,
# while this module stays imported for the life of the process. That also
# makes it one answer for every browser tab, and so one request an hour
# however many are open.
#
# The thread never touches st.session_state - this module does not even
# import Streamlit. The interface copies the answer across on its next run,
# and render_header() reads it from there.
#
# A request that fails is no answer, and is not kept as one: "no update" for
# an hour would take a notice already showing away from every tab, because
# the Wi-Fi dropped for a moment. The last answer stands, and GitHub is asked
# again after UPDATE_RETRY_INTERVAL - six times an hour at most while it
# cannot be reached, still well within the sixty.
#
# Nor is GitHub asked sooner than that because the application was started
# again (issue #661). What is kept here ends with the process, and the
# launcher, which asks on the way out, is another process anyway - so a few
# minutes with the application were two requests, however few. Both ask
# through check_for_updates_if_due() now, which notes every request in
# LAST_CHECK_FILE.

UPDATE_CHECK_INTERVAL = 60 * 60   # seconds - how long an answer is good for
UPDATE_RETRY_INTERVAL = 10 * 60   # seconds - how soon GitHub may be asked again at all


class _ReleaseCheck:
    """The last answer about new releases, shared by every session of this process."""

    def __init__(self):
        self.lock = threading.Lock()
        self.version = None     # the running version the answer is for
        self.asked_at = None    # time.monotonic() when GitHub was last asked
        self.ask_again_after = UPDATE_CHECK_INTERVAL    # seconds after asked_at
        self.answer = None      # what known_update() hands out
        self.asking = False     # a thread is waiting for GitHub


_release_check = _ReleaseCheck()


def should_check_for_updates(asked_at, now, interval=UPDATE_CHECK_INTERVAL):
    """
    Whether the last answer about new releases has run out.

    Kept apart from known_update() so that the decision can be tested without
    a thread or a clock.

    :param asked_at: time.monotonic() when GitHub was last asked, or None if
        it never has been
    :param now: time.monotonic() now
    :param interval: how long an answer is good for, in seconds
    :return: True if it is time to ask again
    """
    return asked_at is None or now - asked_at >= interval


def known_update(current_version_str):
    """
    What is known about a new release - without ever waiting for GitHub.

    Returns at once with the last answer for this version, in the form the
    interface keeps as ``update_check``: ``{'available': True, 'version': ...,
    'url': ...}`` or ``{'available': False}``. None while there has not been
    one yet. If the answer has run out, or there is none, a thread is started
    first to ask again, and a later call returns what it brings. There is
    never more than one request under way, and never more than one per
    UPDATE_CHECK_INTERVAL - or per UPDATE_RETRY_INTERVAL while GitHub gives
    no answer, in which case the last one stands. Right after a start the
    thread may find that GitHub was asked only just before it, and what it
    brings is the answer from then - see check_for_updates_if_due().

    :param current_version_str: The version this process is running.
    :return: The last answer, or None.
    """
    check = _release_check
    with check.lock:
        if check.version != current_version_str:
            check.version, check.asked_at, check.answer = current_version_str, None, None
        now = time.monotonic()
        if not check.asking and should_check_for_updates(check.asked_at, now,
                                                         check.ask_again_after):
            check.asking, check.asked_at = True, now
            try:
                threading.Thread(target=_ask_in_background, args=(check, current_version_str),
                                 name='update-check', daemon=True).start()
            except RuntimeError:
                # No thread to be had. Nothing is under way, then, and the
                # next try comes as after a request that failed.
                check.asking, check.ask_again_after = False, UPDATE_RETRY_INTERVAL
        return dict(check.answer) if check.answer is not None else None


def _ask_in_background(check, version):
    """known_update()'s thread: asks GitHub once and keeps the answer in `check`."""
    answer, age = None, 0
    try:
        found, age = check_for_updates_if_due(version)
        if found is not None:
            is_available, new_version, url = found
            answer = ({'available': True, 'version': new_version, 'url': url} if is_available
                      else {'available': False})
    except Exception as e:
        # check_for_updates() catches what the network throws at it, and this
        # is for anything else - which would otherwise end the thread with a
        # traceback on a console nobody reads.
        print(_("An unexpected error occurred while checking for updates: {error}").format(error=e))
    finally:
        with check.lock:
            check.asking = False
            # Not if the version running is no longer the one asked about.
            if check.version == version:
                check.asked_at = time.monotonic() - age
                if answer is not None:
                    check.answer, check.ask_again_after = answer, UPDATE_CHECK_INTERVAL
                else:
                    check.ask_again_after = UPDATE_RETRY_INTERVAL


# When GitHub was last asked, and what it said. A file of its own beside the
# application, and left out of the backup before an update, for the reasons
# DECLINED_UPDATE_FILE is.
LAST_CHECK_FILE = "last_update_check.json"


def check_for_updates_if_due(current_version_str):
    """
    check_for_updates(), unless GitHub was asked less than
    UPDATE_RETRY_INTERVAL ago - then what it said that time.

    For the checks the application makes by itself: the interface's, through
    known_update(), and the launcher's on the way out. The note they share is
    about one version, one repository and one kind of build; the answer for
    any other is not theirs, and GitHub is asked. A note that cannot be
    written or read is no error either, only a request more.

    :param current_version_str: The version this process is running.
    :return: A tuple (found, age): what check_for_updates() returns, or None
        if there was no answer, and how many seconds ago GitHub was asked.
    """
    github_repo = _get_github_repo_from_config()
    if not github_repo:
        # Switched off. Nobody is asked, so there is nothing to note.
        return check_for_updates(current_version_str, unanswered=None), 0
    about = {"version": current_version_str, "github_repo": github_repo, "frozen": is_frozen()}
    now = time.time()
    last = _last_check(about, now)
    if last is not None:
        return last
    # Before the request too: the application may be closed while it is under
    # way, and the launcher asks next.
    _note_check(about, now, None)
    found = check_for_updates(current_version_str, unanswered=None)
    if found is not None:
        _note_check(about, now, found)
    return found, 0


def _note_check(about, asked_at, found):
    """Notes in LAST_CHECK_FILE that GitHub was asked, and what it said - None for no answer."""
    _write_whole(LAST_CHECK_FILE, {**about, "asked_at": asked_at, "found": found})


def _last_check(about, now):
    """
    What check_for_updates_if_due() returns for a request already made, or
    None if it has to make one.

    :param about: what the answer has to be about, as _note_check() was given it
    :param now: time.time() now
    """
    try:
        with open(LAST_CHECK_FILE, encoding='utf-8') as handle:
            note = json.load(handle)
        # Less than nothing after the clock was put back. It is asked again
        # then, or a clock that was a year ahead would mean a year of silence.
        age = now - note["asked_at"]
        if not 0 <= age < UPDATE_RETRY_INTERVAL or any(note[key] != about[key] for key in about):
            return None
        found = note["found"]
        if found is not None:
            is_available, version, url = found
            if is_available is True and isinstance(version, str) and isinstance(url, str):
                found = (True, version, url)
            elif is_available is False:
                found = (False, None, None)
            else:
                return None
        return found, age
    except Exception:
        # Missing, unreadable, or not what _note_check() writes.
        return None


def _write_whole(path, content):
    """
    Writes a small JSON file whole and then renames it into place, so that it
    is either there or not. Never raises.

    Tried again for a second while Windows refuses the renaming because a
    reader, or the scanner looking at what was just written, has the file
    open - as TimeTracker._replace_when_windows_lets_go() does. The answer
    from GitHub goes over the note of the request a moment after it.

    :return: True if it was written.
    """
    partial = path + ".tmp"
    try:
        with open(partial, 'w', encoding='utf-8') as handle:
            json.dump(content, handle)
        for tries_left in reversed(range(40)):
            try:
                os.replace(partial, path)
                break
            except PermissionError:
                if not tries_left:
                    raise
                time.sleep(0.025)
        return True
    except (OSError, TypeError, ValueError):
        _discard(partial)
        return False


def _get_github_repo_from_config():
    """
    The repository to ask about new releases.

    The configured one when config.json names it, and the application's own
    otherwise - see DEFAULT_GITHUB_REPO for why the fallback has to exist.
    A configured empty value is not "unset": it is somebody switching the
    update check off, and it comes back as None so the check stops.

    An unreadable config.json also falls back rather than giving up. The
    repository is not a secret and not a preference; refusing to look for
    updates because of a stray comma helps nobody.
    """
    config = {}
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                config = json.load(f)
        except (json.JSONDecodeError, UnicodeDecodeError, IOError):
            config = {}
    if not isinstance(config, dict):
        config = {}
    update_section = config.get("update")
    if not isinstance(update_section, dict) or "github_repo" not in update_section:
        return DEFAULT_GITHUB_REPO
    configured = update_section.get("github_repo")
    return configured.strip() or None if isinstance(configured, str) else None

def check_for_updates(current_version_str, unanswered=(False, None, None)):
    """
    Checks GitHub for a new release.

    :param current_version_str: The current version of the application (e.g., "1.4").
    :param unanswered: What to return when GitHub could not be asked, or what
        it said could not be used. Whoever only wants to know whether to
        download is served by "no"; check_for_updates_if_due() passes None,
        so that known_update() can keep the answer it had and ask again soon.
    :return: A tuple (is_update_available, new_version, download_url),
        (False, None, None) if there is nothing new, or `unanswered`.
    """
    github_repo = _get_github_repo_from_config()
    if not github_repo:
        # Only reachable now by writing an empty 'github_repo' into
        # config.json, which is how the check is switched off.
        print(_("Update check skipped: no repository is configured."))
        return False, None, None

    api_url = f"https://api.github.com/repos/{github_repo}/releases/latest"
    try:
        response = _call_with_deadline(requests.get, UPDATE_CHECK_DEADLINE, api_url, timeout=5)
        response.raise_for_status()
        latest_release = response.json()

        latest_version_str = latest_release.get("tag_name", "").lstrip('v')
        current_version = parse_version(current_version_str)
        latest_version = parse_version(latest_version_str)

        if latest_version > current_version:
            print(_("A new version ({version}) is available.").format(version=latest_version_str))
            # A frozen build wants the published executable, not the source
            # zip - unpacking .py files next to an .exe would achieve nothing.
            if is_frozen():
                asset_url = _asset_url(latest_release)
                if asset_url:
                    return True, latest_version_str, asset_url
                print(_("Error: Download URL for the new version not found."))
                return unanswered
            # Find the asset for the source code zip
            zip_url = latest_release.get("zipball_url")
            if zip_url:
                return True, latest_version_str, zip_url
            else:
                print(_("Error: Download URL for the new version not found."))
                return unanswered
        return False, None, None

    except TimeoutError:
        print(_("Warning: Update check timed out (no internet connection?). Skipping."))
    except requests.exceptions.RequestException as e:
        print(_("Error checking for updates: {error}").format(error=e))
    except Exception as e:
        print(_("An unexpected error occurred while checking for updates: {error}").format(error=e))

    return unanswered

def download_update(url):
    """
    Downloads the update file from the given URL.

    :param url: The URL to the update zip file.
    :return: True if download was successful, False otherwise.
    """
    try:
        print(_("Downloading update..."))
        response = _call_with_deadline(requests.get, DOWNLOAD_DEADLINE, url, stream=True, timeout=30)
        response.raise_for_status()
        with open(UPDATE_ZIP_FILE, 'wb') as f:
            for chunk in response.iter_content(chunk_size=8192):
                f.write(chunk)
        print(_("Download complete. The update will be installed on the next start."))
        return True
    except TimeoutError:
        print(_("Error: Connecting to the update server timed out (no internet connection?)."))
        if os.path.exists(UPDATE_ZIP_FILE):
            os.remove(UPDATE_ZIP_FILE) # Clean up partial download
        return False
    except requests.exceptions.RequestException as e:
        print(_("Error downloading the update: {error}").format(error=e))
        if os.path.exists(UPDATE_ZIP_FILE):
            os.remove(UPDATE_ZIP_FILE) # Clean up partial download
        return False

# --- Frozen build: fetch, verify, swap, roll back ---------------------------

def is_frozen():
    """True when running from a PyInstaller bundle rather than from source."""
    return getattr(sys, 'frozen', False)


def _app_dir(target=None):
    """
    The directory the application executable lives in - where the downloaded
    build, the rollback copy and the user's data.json all sit side by side.

    `target` stands in for sys.executable so this is testable without an .exe.
    """
    return os.path.dirname(os.path.abspath(target or sys.executable))


def _discard(path):
    """Removes a file we no longer want, without making a fuss if it is gone."""
    try:
        os.remove(path)
    except OSError:
        pass


def _asset_url(release):
    """
    Download URL of the published executable in a GitHub release payload, or
    None when the release carries no such asset - true of every release made
    before build-windows.yaml existed, and of any whose build failed.
    """
    for asset in release.get("assets") or []:
        if asset.get("name") == WINDOWS_ASSET:
            return asset.get("browser_download_url")
    return None


def _published_checksum(url):
    """
    The SHA-256 published next to the executable, or None if this release
    does not carry one.

    Absent is not fatal: releases predating the checksum have none, and
    refusing to update from those would be worse than the size and format
    checks that run either way. A mismatch, on the other hand, is fatal.
    """
    try:
        response = _call_with_deadline(
            requests.get, UPDATE_CHECK_DEADLINE, url + CHECKSUM_SUFFIX, timeout=10)
        if response.status_code != 200:
            return None
        # The published file reads "<hex>  TimeControl.exe".
        return response.text.split()[0].strip().lower()
    except (TimeoutError, requests.exceptions.RequestException, IndexError):
        return None


def _rejection_reason(path, digest, expected):
    """
    Why the downloaded file must not be swapped in, or None if it passes.

    Worth being strict about: whatever comes back from this download is about
    to take the place of the user's working program. A truncated transfer or
    an error page that arrived with a 200 both look like a file, and neither
    is one we should install.

    Phrased to slot into the one sentence the caller prints, and translated
    here rather than left in English: half a message in the user's language
    reads worse than none of it.

    :param path: the downloaded file
    :param digest: its SHA-256, computed while it was being written
    :param expected: the checksum published with the release, or None
    """
    size = os.path.getsize(path)
    if size < MIN_EXE_BYTES:
        return _("the download is only {size} bytes and cannot be a complete "
                 "program").format(size=size)
    with open(path, 'rb') as handle:
        if handle.read(2) != b'MZ':
            return _("the download is not a Windows executable")
    if expected and digest != expected:
        return _("the checksum does not match the one published with the release")
    return None


def download_exe_update(url, target=None):
    """
    Downloads the published executable next to the running one and leaves it
    as PENDING_EXE, ready for the next start to swap in.

    While in flight the file carries a third name, so an interrupted download
    can never be mistaken for a finished one. It is renamed to PENDING_EXE
    only once its size, its format and - when the release publishes one - its
    checksum have been checked. Nothing about the running installation is
    touched here.

    :param url: the asset URL returned by check_for_updates()
    :return: True if a verified update is now waiting for the next start
    """
    here = _app_dir(target)
    partial = os.path.join(here, PARTIAL_EXE)
    pending = os.path.join(here, PENDING_EXE)

    expected = _published_checksum(url)
    if expected is None:
        print(_("Warning: this release publishes no checksum. Checking size and format only."))

    digest = hashlib.sha256()
    try:
        print(_("Downloading update..."))
        response = _call_with_deadline(requests.get, DOWNLOAD_DEADLINE, url, stream=True, timeout=30)
        response.raise_for_status()
        with open(partial, 'wb') as handle:
            for chunk in response.iter_content(chunk_size=65536):
                handle.write(chunk)
                digest.update(chunk)
    except TimeoutError:
        print(_("Error: Connecting to the update server timed out (no internet connection?)."))
        _discard(partial)
        return False
    except (requests.exceptions.RequestException, OSError) as exc:
        print(_("Error downloading the update: {error}").format(error=exc))
        _discard(partial)
        return False

    reason = _rejection_reason(partial, digest.hexdigest(), expected)
    if reason:
        print(_("The downloaded update was rejected: {reason}").format(reason=reason))
        _discard(partial)
        return False

    try:
        os.replace(partial, pending)
    except OSError as exc:
        print(_("Error downloading the update: {error}").format(error=exc))
        _discard(partial)
        return False

    print(_("Download complete. The update will be installed on the next start."))
    return True


def pending_exe_update(target=None):
    """True if a verified download is waiting to be swapped in."""
    return os.path.exists(os.path.join(_app_dir(target), PENDING_EXE))


def clear_update_leftovers(target=None):
    """
    Removes what an earlier session left lying around and nobody needs: the
    build a rollback pushed aside, and any download interrupted mid-transfer.

    Meant for startup. The rolled-back build could not be deleted at the time
    because it was still running; by now it is not. Neither of these is the
    rollback copy, which is kept on purpose until the next update replaces it.
    """
    here = _app_dir(target)
    _discard(os.path.join(here, REJECTED_EXE))
    _discard(os.path.join(here, PARTIAL_EXE))


def _clean_environment():
    """
    A copy of the environment without PyInstaller's handover variables.

    A onefile build unpacks itself into a temporary directory and tells the
    second stage where that is through the environment (_MEIPASS2 on older
    versions, _PYI_* on 6.x). A frozen process that starts its own image
    passes those straight on, so the new process takes itself for that second
    stage, skips unpacking, and reads from a directory belonging to the
    process it is meant to replace - out of an archive the swap has just
    renamed. It dies immediately.

    Measured rather than reasoned: with these left in place the relaunch never
    runs, no matter whether the launcher detaches it or waits around for a
    while afterwards, and stripping them is the only thing that helps. See
    .github/workflows/probe-windows-selfupdate.yaml, in the git history.
    """
    return {name: value for name, value in os.environ.items()
            if not name.startswith('_MEI') and not name.startswith('_PYI')}


def relaunch_frozen(target=None):
    """
    Starts the executable again once its image has been swapped.

    Only for the process that owns the application's lifetime - the one in
    TimeTrackerSL_GUI's __main__, before any subprocess has been spawned.
    Calling this from the Streamlit subprocess would start a second copy of
    the whole application alongside the running one.

    :return: True if the new process was started.
    """
    running = os.path.abspath(target or sys.executable)
    try:
        subprocess.Popen([running], env=_clean_environment())
        return True
    except OSError as exc:
        print(_("Error during update installation: {error}").format(error=exc))
        return False


def install_exe_update(target=None):
    """
    Puts the downloaded build in the place of the running executable.

    Call this at startup, before any child process has been spawned from the
    same image. The running .exe is renamed aside rather than overwritten -
    Windows permits the first and refuses the second - and the copy left
    behind under PREVIOUS_EXE is what restore_previous_exe() rolls back to.

    Between the two moves there is a brief moment in which no file carries
    the application's name. If the second fails the first is undone, so a
    failed update leaves the old version in place rather than nothing at all.

    :return: True if the swap happened.
    """
    running = os.path.abspath(target or sys.executable)
    here = os.path.dirname(running)
    pending = os.path.join(here, PENDING_EXE)
    previous = os.path.join(here, PREVIOUS_EXE)

    if not os.path.exists(pending):
        return False

    try:
        # os.replace overwrites, so the copy kept from the previous update is
        # gone the moment this succeeds: only one step back is ever available.
        os.replace(running, previous)
    except OSError as exc:
        print(_("Error during update installation: {error}").format(error=exc))
        return False

    try:
        os.replace(pending, running)
    except OSError as exc:
        print(_("Error during update installation: {error}").format(error=exc))
        try:
            os.replace(previous, running)
        except OSError:
            # Both moves failed, so the application is sitting under its old
            # name and nothing answers to the one the user double-clicks.
            # Say so plainly: this is the one case they have to fix by hand,
            # and silence would leave them with a program that has vanished.
            print(_("The previous version is still available as {filename}.").format(
                filename=PREVIOUS_EXE))
        return False

    print(_("Update installed successfully."))
    return True


def restore_previous_exe(target=None, rolled_back_from=None):
    """
    Rolls a frozen build back to the version it replaced.

    The same manoeuvre as the update, in reverse: the running executable is
    renamed aside and the copy kept from the last update takes its place.
    What was rolled back is kept under REJECTED_EXE rather than deleted,
    because it is still running - clear_update_leftovers() clears it at the
    next start.

    :param rolled_back_from: The version being rolled back from, remembered
        as declined - see remember_declined_version(). A frozen build never
        updates unasked, so nothing reads it there today; it is kept all the
        same, so the two builds know the same thing.
    :return: True if the rollback happened.
    """
    running = os.path.abspath(target or sys.executable)
    here = os.path.dirname(running)
    previous = os.path.join(here, PREVIOUS_EXE)
    rejected = os.path.join(here, REJECTED_EXE)

    if not os.path.exists(previous):
        print(_("Error: No previous version backup '{filename}' found.").format(
            filename=PREVIOUS_EXE))
        return False

    _discard(rejected)
    try:
        os.replace(running, rejected)
    except OSError as exc:
        print(_("Error during restoration: {error}").format(error=exc))
        return False

    try:
        os.replace(previous, running)
    except OSError as exc:
        print(_("Error during restoration: {error}").format(error=exc))
        try:
            os.replace(rejected, running)
        except OSError:
            pass
        return False

    print(_("Previous version restored successfully."))
    if rolled_back_from:
        remember_declined_version(rolled_back_from)
    return True


def apply_update(url):
    """
    Puts the given update in place to be installed, ready for a restart.

    Downloading is all that happens now. Unpacking the zip over the .py files
    of the process that is running them is the one thing this cannot do
    safely, and it does not have to: the launcher already installs a waiting
    update.zip on its way in, in a process that has not imported any of the
    files being replaced. download_update() has always said so in as many
    words - "the update will be installed on the next start" - and the caller
    below turns "the next start" into "now".

    :param url: The download URL for the update, as returned by check_for_updates().
    :return: True if the application should restart to pick the update up.
        False means there is nothing to restart for, either because the
        download failed or because this is a frozen build, which swaps its
        own executable at the next start instead - see install_exe_update().
    """
    if is_frozen():
        download_exe_update(url)
        return False

    if not os.path.exists(UPDATE_ZIP_FILE):
        if not download_update(url):
            return False
    return True

def install_update():
    """
    Installs the downloaded update by extracting the zip file and overwriting old files.
    Protected files (like data.json) will not be overwritten if they already exist.
    """
    if not os.path.exists(UPDATE_ZIP_FILE):
        return

    # --- Create backup of the current version before installing the new update ---
    backup_zip_file = "prev-version.zip"
    # Files/directories to exclude from the backup
    exclude_from_backup = [
        "data.json",          # User data should not be in the backup
        "media",              # Nor the pictures in the notes (issue #683), kept beside it
        "before-sync",        # Nor the copies made of it before joining a sync account (issue #720)
        UPDATE_ZIP_FILE,      # The new update file itself
        DECLINED_UPDATE_FILE, # This installation's own notes, not its code
        LAST_CHECK_FILE,
        backup_zip_file,      # The old backup file
        "__pycache__",        # Python cache files
        ".git",               # Git directory
        ".vscode",            # VSCode settings
        "docs/_build"         # Sphinx build output
    ]

    print(_("Creating backup of current version before update..."))
    try:
        with zipfile.ZipFile(backup_zip_file, 'w', zipfile.ZIP_DEFLATED) as zipf:
            for root, dirs, files in os.walk('.'):
                # Exclude specified directories from being walked
                dirs[:] = [d for d in dirs if d not in exclude_from_backup]
                for file in files:
                    if file not in exclude_from_backup and not any(file.startswith(d) for d in exclude_from_backup if d.endswith('/')): # Also check for directory prefixes
                        file_path = os.path.join(root, file)
                        zipf.write(file_path, file_path) # arcname keeps the path structure
        print(_("Backup created successfully as {filename}.").format(filename=backup_zip_file))
    except Exception as e:
        print(_("Warning: Could not create backup. Error: {error}").format(error=e))

    print(_("Installing update..."))
    try:
        with zipfile.ZipFile(UPDATE_ZIP_FILE, 'r') as zip_ref:
            # The files are usually inside a root folder in the zip
            # e.g., FrankFaulstich-TimeControl-12345ab/
            root_folder = zip_ref.namelist()[0]
            
            for member in zip_ref.infolist():
                # Skip directories, extract only files
                if member.is_dir():
                    continue
                
                # Build the source and target paths
                source_path = member.filename
                # Remove the root folder from the path to get the relative path
                relative_path = source_path.replace(root_folder, '', 1)
                target_path = os.path.join(os.getcwd(), relative_path)

                # Check if the file is protected and already exists
                if os.path.basename(target_path) in PROTECTED_FILES and os.path.exists(target_path): # PROTECTED_FILES = ["data.json", "config.json"]
                    print(_("Skipping protected file: {filename}. It will not be overwritten.").format(filename=os.path.basename(target_path)))
                    continue # Skip this file
                # Ensure the target directory exists
                os.makedirs(os.path.dirname(target_path), exist_ok=True)
                
                # Extract and overwrite
                with zip_ref.open(source_path) as source, open(target_path, "wb") as target:
                    shutil.copyfileobj(source, target)

        print(_("Update installed successfully."))
    except Exception as e:
        print(_("Error during update installation: {error}").format(error=e))
    finally:
        # Clean up the zip file regardless of success
        if os.path.exists(UPDATE_ZIP_FILE):
            os.remove(UPDATE_ZIP_FILE)


def _restore_config(content, path):
    """
    Puts config.json back as the backup has it, all of it or nothing: a
    rollback cut short must not leave half a file (issue #724).

    Only a file that can be read takes the place of one that can be read. One
    the user still has to repair stays, and so does a good one when what the
    backup holds is broken.

    :param content: What the backup holds, as bytes.
    :param path: Where it goes.
    :raises OSError: if it cannot be written. The file is as it was then.
    """
    try:
        config_file.read(path)
        config_file.parse(content)
    except config_file.ConfigUnreadable as error:
        print(_("Leaving {filename} as it is, because it or its backup cannot be read: {error}").format(
            filename=os.path.basename(path), error=error))
        return
    config_file.put_in_place(content, path)


def restore_previous_version(rolled_back_from=None):
    """
    Restores the application to the previous version from 'prev-version.zip'.
    'data.json' (user data) is explicitly NOT overwritten.

    :param rolled_back_from: The version being rolled back from - the one
        running now. Remembered as declined once the files are back, so that
        the launcher does not install it again by itself at the next start
        (issue #597). See remember_declined_version().
    :return: True if the files were restored and the application should
        restart to run them. The code now in memory is still the version that
        was just replaced, so until it does, nothing has visibly changed.
    """
    backup_zip_file = "prev-version.zip"
    if not os.path.exists(backup_zip_file):
        print(_("Error: No previous version backup '{filename}' found.").format(filename=backup_zip_file))
        return False

    print(_("Restoring previous version from '{filename}'...").format(filename=backup_zip_file))
    try:
        with zipfile.ZipFile(backup_zip_file, 'r') as zip_ref:
            # Get the root folder name from the zip, if any (e.g., "FrankFaulstich-TimeControl-12345ab/")
            root_folder = ''
            if zip_ref.namelist():
                first_entry = zip_ref.namelist()[0]
                if '/' in first_entry:
                    root_folder = first_entry.split('/')[0] + '/'

            for member in zip_ref.infolist():
                if member.is_dir():
                    continue

                source_path = member.filename
                # Remove the root folder from the path to get the relative path
                relative_path = source_path.replace(root_folder, '', 1)
                target_path = os.path.join(os.getcwd(), relative_path)

                # Explicitly protect data.json from being overwritten during restore
                if os.path.basename(target_path) == "data.json" and os.path.exists(target_path):
                    print(_("Skipping user data file: {filename}. It will not be overwritten during restore.").format(filename=os.path.basename(target_path)))
                    continue

                os.makedirs(os.path.dirname(target_path), exist_ok=True)
                if os.path.normpath(relative_path) == CONFIG_FILE:
                    _restore_config(zip_ref.read(member), target_path)
                    continue
                with zip_ref.open(source_path) as source, open(target_path, "wb") as target:
                    shutil.copyfileobj(source, target)

        print(_("Previous version restored successfully."))
        os.remove(backup_zip_file)
    except Exception as e:
        print(_("Error during restoration: {error}").format(error=e))
        print(_("The backup file '{filename}' was not deleted.").format(filename=backup_zip_file))
        return False
    if rolled_back_from:
        remember_declined_version(rolled_back_from)
    return True


# --- What the user rolled back from -----------------------------------------
#
# A source checkout updates itself: on the way out the launcher downloads any
# newer release, and on the way in it installs whatever update.zip is waiting.
# Neither knew about a rollback, so the version somebody had just rolled back
# from was fetched again as soon as they closed the application and installed
# the next time they opened it - without a word (issue #597).
#
# So the rollback leaves a note, and both automatic steps leave that one
# version alone. Nothing else is held back: a later release still comes in by
# itself, and the notice still offers the declined one, so the button remains
# the way to change one's mind - pressing it takes the note away.
#
# The note is a file of its own in the installation, beside update.zip and
# prev-version.zip, and like them it belongs to that installation alone. Not
# in the user's configuration directory: every installation of a user shares
# that one, and a rollback in a development checkout would then hold back the
# working one's updates - or an update asked for in one would undo another's
# rollback. Not in config.json either, which a rollback restores from the
# backup. Neither an update nor a rollback touches a file that is in neither
# archive, and install_update() leaves this one out of the backup it makes.

DECLINED_UPDATE_FILE = "declined_update.json"


def remember_declined_version(version):
    """
    Records that the user rolled back from this version.

    Never raises: a rollback that worked must not be reported as one that
    failed because of a note about it.

    :param version: The version rolled back from, as the application gives
        it (TimeTracker.VERSION).
    :return: True if the note was written.
    """
    if not version:
        return False
    return _write_whole(DECLINED_UPDATE_FILE, {"version": str(version)})


def declined_version():
    """The version the user last rolled back from, or None."""
    try:
        with open(DECLINED_UPDATE_FILE, encoding='utf-8') as handle:
            version = json.load(handle).get("version")
    except Exception:
        # Missing, unreadable, or not what remember_declined_version()
        # writes. Whatever it is, it runs at every start of the launcher,
        # and the application must still start.
        return None
    return version if isinstance(version, str) and version else None


def forget_declined_version():
    """
    Takes the note away - the user asked for the update after all.

    :return: True if there is no note any more, False if it is still there
        - then the launcher would discard the update just asked for, and the
        caller must not restart into that.
    """
    _discard(DECLINED_UPDATE_FILE)
    return not os.path.exists(DECLINED_UPDATE_FILE)


def is_declined(version):
    """
    Whether this is the version the user rolled back from.

    Compared as versions, not as text: the release is tagged "v4.25" and the
    application calls itself "4.25", and either may one day say "4.25.0".

    :param version: A version as check_for_updates() or waiting_update_version()
        gives it. None is never declined.
    """
    declined = declined_version()
    if not version or not declined:
        return False
    try:
        return parse_version(str(version).lstrip('v')) == parse_version(declined.lstrip('v'))
    except Exception:
        return str(version).lstrip('v') == declined.lstrip('v')


# The line that names the application's version, in its own source.
_VERSION_LINE = re.compile(r'^\s*VERSION\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)


def waiting_update_version():
    """
    The version of the update.zip waiting to be installed, read from the
    source inside it, or None if there is none or it does not say.

    The download is a snapshot of the repository, so the version is the one
    in tt/TimeTracker.py - or TimeTracker.py, in releases from before the
    tt/ package existed.
    """
    try:
        with zipfile.ZipFile(UPDATE_ZIP_FILE) as archive:
            for name in archive.namelist():
                parts = name.split('/')
                if parts[-2:] == ['tt', 'TimeTracker.py'] or parts[1:] == ['TimeTracker.py']:
                    found = _VERSION_LINE.search(
                        archive.read(name).decode('utf-8', errors='replace'))
                    if found:
                        return found.group(1)
    except Exception:
        # Missing, truncated, not a zip, compressed in a way Python does not
        # read: then nobody can say which version it is, and it is treated as
        # any update.zip always was.
        return None
    return None

if __name__ == "__main__":
    try:
        from tt.TimeTracker import TimeTracker
        current_version = TimeTracker.VERSION
    except ImportError:
        print(_("Error: Could not import TimeTracker to get the current version."))
        sys.exit(1)

    print(_("Checking for updates..."))
    is_update, new_version, url = check_for_updates(current_version)

    if is_update and url:
        if download_update(url):
            install_update()
    else:
        print(_("No updates available."))