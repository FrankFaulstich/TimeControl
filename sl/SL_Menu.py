import streamlit as st
import streamlit.components.v1 as components
import json
import os
import sys
import re
import time
import contextlib
from datetime import datetime, timedelta, date
import shutil

# Add parent directory to path to import modules from root
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from tt.TimeTracker import TimeTracker
from tt import config_file
from tt.filelock import LockTimeout
from tt.task_order import (
    TASK_ORDER_NONE,
    TASK_ORDER_PRIORITY,
    TASK_ORDER_ALPHABETICAL,
    TASK_ORDERS,
    sort_tasks,
)
from tt.task_progress import completion_counts, completion_ratio
from tt.task_calendar import month_grid, shift_month
from tt.gc_freeze import freeze_after_read
from tt.sync_messages import (register_error_message, sign_in_error_message,
                              sync_error_message)
from tt.markdown_editor import editor_html
from tt import known_words
from tt import note_media
from i18n import _

try:
    from update import (restore_previous_version, known_update, apply_update,
                        download_exe_update,
                        restore_previous_exe, request_restart, PREVIOUS_EXE,
                        forget_declined_version, DECLINED_UPDATE_FILE)
    UPDATE_MODULE_AVAILABLE = True
except (ImportError, ModuleNotFoundError):
    UPDATE_MODULE_AVAILABLE = False

try:
    # Its own import and its own flag, deliberately apart from the block
    # below. This one pulls in `cryptography`, which synchronisation itself
    # does not need - folding it into that try would mean a missing optional
    # dependency switching off the whole sync screen and explaining itself
    # with the wrong reason entirely.
    from tt import sync_secret
    E2EE_AVAILABLE = True
except (ImportError, ModuleNotFoundError):
    E2EE_AVAILABLE = False

try:
    from tt import sync_client, sync_engine, sync_log
    from tt.sync_outbox import default_outbox_if_enabled
    SYNC_AVAILABLE = True
except (ImportError, ModuleNotFoundError):
    # Only reachable if requests is missing, which requirements.txt rules
    # out - but the settings screen should degrade to an explanation rather
    # than taking the whole app down with it.
    SYNC_AVAILABLE = False

# How many failed cycles in a row before a merely-flaky connection is worth
# saying out loud. Below this the header stays clean, because a lost network
# fixes itself; above it, the silence has lasted long enough to be the more
# misleading of the two.
SYNC_QUIET_FAILURES = 5

try:
    # Internal (not officially public) API, but it's the only way to tell a
    # fragment's own run_every tick apart from an ordinary rerun - see the
    # usage in _auto_refresh_on_external_changes() for why that distinction
    # matters. Guarded so a future Streamlit release that moves/removes this
    # degrades to the older, less precise timing-based heuristic instead of
    # crashing the app outright.
    from streamlit.runtime.scriptrunner_utils.script_run_context import get_script_run_ctx
except ImportError:
    get_script_run_ctx = None

# --- Configuration & Setup ---
CONFIG_FILE = 'config.json'
SL_DIR = os.path.dirname(os.path.abspath(__file__))

st.set_page_config(
    page_title="Time Control",
    page_icon="⏱️",
    layout="centered",
    initial_sidebar_state="collapsed"
)

# Why the last get_config() of this run could not read config.json, or None.
_config_problem = None

def get_config():
    """
    Reads the configuration from config.json.

    :return: A dictionary containing the configuration. Empty if there is no
        file yet - and if there is one that cannot be read: _config_problem
        then says why, render_config_notice() tells the user, and
        save_config() refuses to save it.
    """
    global _config_problem
    _config_problem = None
    try:
        return config_file.read(CONFIG_FILE)
    except config_file.ConfigUnreadable as error:
        _config_problem = error
        return {}

def save_config(config):
    """
    Saves the given configuration dictionary to config.json.

    A file that cannot be read is left as it is (issue #724) - also when it
    can be again by now: what get_config() returned instead of its content
    has only the settings of the form being saved in it, and all the others
    would be gone.

    :param config: The configuration dictionary to save.
    :return: True if it was saved. False if not: the file is the one from
        before then, and the feedback line says why.
    """
    try:
        if _config_problem is not None:
            raise _config_problem
        config_file.write(config, CONFIG_FILE)
    except (config_file.ConfigUnreadable, OSError) as error:
        set_feedback(_("The settings could not be saved: {error}").format(error=error), 'error')
        return False
    return True

# Themes whose file was renamed, by their old name. A config.json written
# before the rename still names the old file. A new installation does not
# have it, so without this local_css() would find nothing and the app would
# lose its theme, and the settings would show a current file that is not in
# their list. An installation updated from source still has it: an update
# unpacks the new release over the old files and removes none. So the
# settings leave the old file out of their list as well.
_RENAMED_CSS_FILES = {'style_claude.css': 'style_warm.css'}


def css_file_from_config(config):
    """
    The theme config.json chooses, under the name its file has now.

    :param config: The configuration dictionary.
    :return: The name of the CSS file in the sl directory.
    """
    name = config.get('css_file', 'style.css')
    return _RENAMED_CSS_FILES.get(name, name)


def local_css(file_name):
    """
    Loads a local CSS file and injects it into the Streamlit app.

    :param file_name: The path to the CSS file.
    """
    file_path = os.path.join(SL_DIR, file_name)
    if os.path.exists(file_path):
        with open(file_path, 'r', encoding='utf-8') as f:
            st.markdown(f'<style>{f.read()}</style>', unsafe_allow_html=True)

def _css_string(text):
    """A CSS string literal that shows the text as it is, for `content:`."""
    return '"' + text.replace('\\', '\\\\').replace('"', '\\"').replace('\n', ' ') + '"'


def _row_tooltip_css():
    """
    The tooltips of the buttons on the rows of Today's Tasks and Task
    Planning, as CSS (issue #649).

    They used to be help= on each button. Streamlit 1.55 draws a button with
    help= twice - once inside the tooltip's target, once as a hidden copy -
    which made it 16 elements in the page rather than 7, on every row: a
    long list's rows came to some 90 elements each, 55 without. The text is
    the same on every row of a kind, so one rule here serves them all and
    adds nothing to the page. The bubble looks like the one of the priority
    field below, but comes up after a moment, as Streamlit's own tooltips
    do, so that moving the mouse along a row does not flash one bubble
    after another.

    On the button's own container, not the button: a disabled button still
    says what it would do.
    """
    tooltips = (
        ('start_today_task', _("Start work on task")),
        ('edit_today_task', _("Edit Task")),
        ('done_today_task', _("Done")),
        ('start_task_planning', _("Start work on task")),
        ('edit_task_planning', _("Edit Task")),
        ('today_task_planning', _("Today")),
        ('done_task_planning', _("Done")),
    )
    hosts = ",\n".join(f'[class*="st-key-{prefix}"]' for prefix, _text in tooltips)
    bubbles = ",\n".join(f'[class*="st-key-{prefix}"]:hover::after' for prefix, _text in tooltips)
    texts = "\n".join(f'[class*="st-key-{prefix}"]:hover::after {{ content: {_css_string(text)}; }}'
                      for prefix, text in tooltips)
    return f"""
        {hosts} {{
            position: relative !important;
        }}
        {bubbles} {{
            position: absolute;
            bottom: 100%;
            left: 50%;
            transform: translateX(-50%);
            margin-bottom: 4px;
            background: rgba(0, 0, 0, 0.75);
            color: #fff;
            padding: 2px 6px;
            border-radius: 4px;
            font-family: "Source Sans", sans-serif;
            font-size: 0.75rem;
            font-weight: 400;
            line-height: 1.4;
            white-space: nowrap;
            z-index: 1000;
            pointer-events: none;
            animation: tc-row-tooltip 0.1s ease-in 0.4s both;
        }}
        @keyframes tc-row-tooltip {{
            from {{ opacity: 0; }}
            to {{ opacity: 1; }}
        }}
        {texts}
    """


def render_icon_button_css():
    """
    Keeps icon-only action buttons visually consistent across all Streamlit views.
    """
    button_selectors = [
        # st.popover's `key=` doesn't get reflected as a "st-key-*" class
        # anywhere in its rendered DOM (unlike st.button/st.expander), so a
        # per-key selector like the ones below can never match it - every
        # popover trigger in this app is one of these three toolbar icons,
        # so targeting the testid directly covers all of them.
        '[data-testid="stPopoverButton"]',
        '[class*="st-key-toolbar_email_btn"] button',
        '[class*="st-key-toolbar_start_btn"] button',
        '[class*="st-key-main_info_button"] button',
        '[class*="st-key-toolbar_stop_btn"] button',
        '[class*="st-key-toolbar_settings_btn"] button',
        '[class*="st-key-toolbar_export_btn"] button',
        '[class*="st-key-main_done_button"] button',
        '[class*="st-key-main_edit_button"] button',
        '[class*="st-key-start_task_planning"] button',
        '[class*="st-key-edit_task_planning"] button',
        '[class*="st-key-today_task_planning"] button',
        '[class*="st-key-done_task_planning"] button',
        '[class*="st-key-start_today_task"] button',
        '[class*="st-key-edit_today_task"] button',
        '[class*="st-key-done_today_task"] button',
        '[class*="st-key-del_email_"] button',
        '[class*="st-key-clear_email_due_date_"] button',
        '[class*="st-key-edit_clear_due_date_btn"] button',
        '[class*="st-key-edit_clear_start_date_btn"] button',
        '[class*="st-key-new_clear_due_date_btn"] button',
        '[class*="st-key-new_clear_start_date_btn"] button',
        '[class*="st-key-close_inactive_"] button',
    ]
    icon_buttons = ",\n        ".join(button_selectors)

    st.markdown(f"""
        <style>
        {icon_buttons} {{
            width: 40px !important;
            min-width: 40px !important;
            max-width: 40px !important;
            height: 40px !important;
            min-height: 40px !important;
            max-height: 40px !important;
            aspect-ratio: 1 / 1 !important;
            padding: 0 !important;
            margin: 0 !important;
            display: inline-flex !important;
            align-items: center !important;
            justify-content: center !important;
            gap: 0 !important;
            color: var(--tc-icon-color, #3f3f3f) !important;
            font-family: Arial, Helvetica, sans-serif !important;
            font-size: 20px !important;
            font-weight: 700 !important;
            line-height: 1 !important;
            border-radius: 4px !important;
            box-sizing: border-box !important;
            background-color: transparent !important;
            overflow: hidden !important;
            vertical-align: top !important;
        }}

        {icon_buttons} [data-testid="stMarkdownContainer"] {{
            align-items: center !important;
            display: flex !important;
            height: 40px !important;
            justify-content: center !important;
            margin: 0 !important;
            padding: 0 !important;
            width: 40px !important;
        }}

        [data-testid="stHorizontalBlock"]:has([class*="st-key-toolbar_new_popover"]) {{
            align-items: flex-start !important;
            column-gap: 0.35rem !important;
            row-gap: 0 !important;
        }}

        /* Adds breathing room above the toolbar itself. Deliberately its own
           rule rather than folded into the one above: that one's selector
           (:has st-key-toolbar_new_popover) never actually matches anything
           - st.popover()'s key= doesn't get reflected as a "st-key-*" class
           in this Streamlit version (same root cause worked around in
           button_selectors above) - so touching it would newly activate its
           existing align-items/column-gap rules too, changing more than
           just spacing. st-key-toolbar_email_btn is a plain st.button, whose
           key correctly does become a class, so it reliably identifies the
           same toolbar row without that side effect. (It used to be
           toolbar_today_btn, which was removed when Today's Tasks and Task
           Planning became tabs - any plain button in the row will do.) */
        [data-testid="stHorizontalBlock"]:has([class*="st-key-toolbar_email_btn"]) {{
            margin-top: 1rem !important;
        }}

        [class*="st-key-toolbar_"],
        [class*="st-key-main_done_button"],
        [class*="st-key-main_edit_button"],
        [class*="st-key-start_task_planning"],
        [class*="st-key-edit_task_planning"],
        [class*="st-key-today_task_planning"],
        [class*="st-key-done_task_planning"],
        [class*="st-key-start_today_task"],
        [class*="st-key-edit_today_task"],
        [class*="st-key-done_today_task"],
        [class*="st-key-del_email_"],
        [class*="st-key-clear_email_due_date_"],
        [class*="st-key-edit_clear_due_date_btn"],
        [class*="st-key-edit_clear_start_date_btn"],
        [class*="st-key-new_clear_due_date_btn"],
        [class*="st-key-new_clear_start_date_btn"],
        [class*="st-key-close_inactive_"] {{
            width: 40px !important;
            min-width: 40px !important;
            max-width: 40px !important;
            height: 40px !important;
            min-height: 40px !important;
            max-height: 40px !important;
            display: flex !important;
            align-items: flex-start !important;
            justify-content: center !important;
            margin: 0 !important;
        }}

        [class*="st-key-toolbar_"] {{
            align-items: flex-start !important;
            display: flex !important;
            justify-content: center !important;
            margin: 0 !important;
            padding: 0 !important;
        }}

        /* The inline priority spinner in the today_view task list (see
           _today_tasks_body()) only ever holds a single digit (0-9) - narrow
           its number field down from the default width so the +/- steppers
           it needs (which only render at all once their column has enough
           width - too narrow and Streamlit silently falls back to a bare,
           stretched-to-fill input with no steppers) don't end up surrounded
           by unnecessary empty space. The visible gray field is actually
           BaseWeb's [data-baseweb="input"]/"base-input" wrapper around the
           <input> - narrowing just the <input> itself leaves that wrapper
           (and its background) at the old width, so both need the same rule.
        */
        [class*="st-key-today_priority_"] input[type="number"],
        [class*="st-key-today_priority_"] [data-baseweb="input"],
        [class*="st-key-today_priority_"] [data-baseweb="base-input"] {{
            width: 2.2rem !important;
            min-width: 2.2rem !important;
            flex: 0 0 2.2rem !important;
        }}

        [class*="st-key-today_priority_"] input[type="number"] {{
            padding-left: 0.3rem !important;
            padding-right: 0.3rem !important;
            text-align: center !important;
        }}

        /* The column itself stays wide enough to make Streamlit render the
           +/- steppers at all (see the comment above) - without this, the
           now-narrower input/steppers cluster above would otherwise be left
           stranded inside that unchanged, wider container, showing as a
           dangling empty (but still bordered) box after the "+" button.
           margin-left: auto then pushes that now fit-content-width box to
           the right edge of its (still wide) column, right up against the
           start/edit/done buttons next to it - giving it the same gap to
           its neighbor as those buttons have to each other, instead of
           sitting stranded on the left with a large empty gap after it. */
        [class*="st-key-today_priority_"] [data-testid="stNumberInputContainer"] {{
            width: fit-content !important;
            margin-left: auto !important;
        }}

        /* Its label is collapsed (see above), so there is nothing left to
           tell the user what this field is - restore that as a plain hover
           tooltip. A native <input> can't take a ::after (it's a replaced
           element), so it's attached to the surrounding stNumberInput wrapper
           instead (not stNumberInputContainer - that one has overflow:hidden
           from Streamlit itself, which clips a ::after positioned above it
           via bottom:100%). :hover still fires whenever the pointer is over
           the input or the steppers, since the wrapper's box surrounds both. */
        [class*="st-key-today_priority_"] [data-testid="stNumberInput"] {{
            position: relative !important;
        }}
        [class*="st-key-today_priority_"] [data-testid="stNumberInput"]:hover::after {{
            content: {_css_string(_("Priority") + " – " + _("0 (lowest) to 9 (highest)"))};
            position: absolute;
            bottom: 100%;
            left: 50%;
            transform: translateX(-50%);
            margin-bottom: 4px;
            background: rgba(0, 0, 0, 0.75);
            color: #fff;
            padding: 2px 6px;
            border-radius: 4px;
            font-size: 0.75rem;
            white-space: nowrap;
            z-index: 1000;
            pointer-events: none;
        }}

        /* st.divider()'s <hr> defaults to a large 32px top/bottom margin -
           between the today_view's current-work box and the task list
           below it, that reads as a much bigger gap than the one above it
           (toolbar to current-work box, which is just Streamlit's normal
           ~1rem inter-element spacing). These offsets (found empirically -
           the container this <hr> sits in contributes its own spacing on
           top of the <hr>'s own margin, unevenly) bring both sides down to
           that same ~16px gap instead of dwarfing it. */
        [class*="st-key-today_view_work_divider"] hr {{
            margin: -8px 0 9px 0 !important;
        }}

        {_row_tooltip_css()}
        </style>
    """, unsafe_allow_html=True)

config = get_config()
local_css(css_file_from_config(config))
render_icon_button_css()

# --- State Management ---

if 'tracker' not in st.session_state:
    # Before the tracker, which may fail to be made and is tried again by the
    # next run. See _another_data_file().
    st.session_state.tracker_on_defaults = _config_problem is not None
    st.session_state.tracker = TimeTracker()
    st.session_state.tracker.initialize_dependencies()
    st.session_state.update_check = {'available': False}
else:
    # Checked against the disk on every rerun (i.e. on every click/navigation),
    # so changes made by another process sharing the same data file - the
    # SOAP server, or the optional MCP server - show up here too, without
    # needing to restart the whole GUI session. The file is only
    # read again when it may have changed since this session last read or
    # wrote it (issue #640, see TimeTracker.is_current()), and only taken in
    # again when it says something else (issue #650). _save_data() writes
    # atomically (temp file + os.replace), but this stays wrapped as a
    # defensive fallback: if the reload ever lands on an unreadable file
    # (e.g. a transient OS/antivirus lock), keep the previously loaded data
    # for this run instead of crashing the whole script - which, since this
    # runs on every auto-refresh tick too, used to reset the visible view
    # back to the main menu once the user reloaded after such a crash.
    # LockTimeout belongs here too: reload_data() waits for an earlier redraw
    # of this session still writing, and one that will not finish is no
    # reason to fail this one.
    try:
        st.session_state.tracker.reload_data()
    except (json.JSONDecodeError, OSError, LockTimeout):
        pass

# Out of the sight of the collection Streamlit runs after every run, once it
# has been read (issue #642). Here rather than at the end, so that this run's
# collection already skips it - and a document read later in a run, by a
# write that found the file changed, is frozen by the next.
freeze_after_read(st.session_state.tracker)

if 'menu' not in st.session_state:
    st.session_state.menu = 'today_view'

# Whether this run has to mark the tasks due today - see below, after
# synchronisation. The date is read once, here, so that a midnight on the
# way there is not missed.
_today = date.today()
_marks_due = st.session_state.get('today_flags_set_on') != _today

def _another_data_file():
    """
    The data file the settings name, if this session works on the default one
    only because config.json could not be read when it began, and the settings
    can be read again and name another (issue #724). None otherwise.

    The session is not taken over to the other file. What is on the screen
    names tasks by their number and projects by their name, and both may
    exist there as well: the click that found the settings repaired would
    then delete a project in the file nobody has seen yet.
    render_config_notice() asks for a new start instead, and until then this
    document is not synchronised.
    """
    if _config_problem is not None or not st.session_state.get('tracker_on_defaults'):
        return None
    data_file = config.get('data_file', 'data.json')
    if not data_file or not isinstance(data_file, str):
        return None
    shown = st.session_state.tracker.file_path
    same = os.path.abspath(data_file) == os.path.abspath(shown)
    if not same:
        try:
            there = os.stat(data_file)
            # Some file systems number no files: 0 says nothing.
            same = there.st_ino != 0 and os.path.samestat(there, os.stat(shown))
        except (OSError, ValueError):
            pass # One of them may not exist
    if not same:
        return os.path.abspath(data_file)
    if 'data_file' in config:
        # The right file after all, and a session like any other from here on.
        # Settings that name none do not say so: the file may have been
        # renamed, and a new one begun, before it is repaired and put back.
        st.session_state.tracker_on_defaults = False
    return None

_other_data_file = _another_data_file()

# --- Synchronisation ---
#
# Three things happen here, in this order, and all of them are cheap: the
# network half runs in a worker thread and nothing below waits on it.
#
# The binding first, because the tracker is built once per browser session
# and reads config.json at that moment. Without this, switching
# synchronisation on in Settings would leave the running session recording
# nothing until the app was restarted - and the settings screen never said so.
#
# Then applying, on this thread, into the document this thread has just
# brought up to date with the disk and is about to draw. That is deliberate:
# the interface keeps its document in memory between redraws, so a background
# thread writing the file would be silently overwritten by the next thing the
# user did.
if SYNC_AVAILABLE:
    try:
        # Rebound before the sequence below, and only here: this tracker
        # lives across redraws, so a setting changed on the settings screen
        # has to reach it. The servers build a fresh tracker per request and
        # get their outbox from the constructor.
        #
        # None, as if it was switched off, for a session that is not on the
        # data file the settings name: the tasks of that other file would go
        # to every machine.
        st.session_state.tracker.op_outbox = (default_outbox_if_enabled(config)
                                              if _other_data_file is None else None)

        # The notice from a previous run has been drawn by now, so it can go.
        # Cleared here rather than where it is shown, because a run that
        # draws it can still be abandoned by an st.rerun() further down the
        # page, and a message consumed by such a run would have been seen by
        # nobody.
        if st.session_state.pop('sync_discarded_shown', False):
            st.session_state.pop('sync_discarded', None)

        # The same sequence the MCP, REST and SOAP servers run; only what is
        # done with the outcome differs, and that part is below. No snapshot
        # in a run that marks the tasks due today: the marks are made after
        # it, and would leave it out of date before it was sent.
        _sync = sync_engine.bring_up_to_date(st.session_state.tracker, config,
                                             snapshot=not _marks_due)
        if _sync['save_error']:
            # Staying silent would show the incoming changes on screen as
            # though they had been saved, and they would vanish at the next
            # restart.
            st.session_state.sync_apply_error = _sync['save_error']
        else:
            st.session_state.pop('sync_apply_error', None)
            if _sync['applied'] and _sync['applied']['discarded_time']:
                st.session_state['sync_discarded'] = (
                    st.session_state.get('sync_discarded', 0)
                    + _sync['applied']['discarded_time'])

        if _sync['save_error'] or _sync['busy']:
            # Something that arrived may still be missing from the document,
            # and the marks for today go by what it says.
            _marks_due = False

        # What the automatic refresh compares with on its next tick, noted
        # now that this run has applied what there was (issue #643).
        st.session_state._sync_failure_seen = sync_engine.failure_on_record()

        # A change of view is the moment the user is most likely to want
        # current figures, so ask for a cycle then. It only wakes the
        # worker - nothing here blocks on the answer.
        if st.session_state.get('_synced_for_menu') != st.session_state.menu:
            st.session_state._synced_for_menu = st.session_state.menu
            sync_engine.nudge()
    except Exception:
        # Synchronisation is an optional extra. Nothing about it may stop the
        # application from starting or a view from drawing.
        pass

# The 'today' flag for the tasks due today: once a day, at the first run of
# a session on that day. Once per session was not enough (issue #722): one
# left open past midnight never marked the new day's tasks. And no more than
# once, so that a session does not put back a mark taken off by hand that day.
#
# After synchronisation has applied what arrived, because a task put off on
# another machine the evening before would otherwise be marked by its old
# date - and the mark be sent to every machine. So not in a run that could
# not apply or save what arrived, either: _marks_due is False then.
#
# A data file that another program holds just now (issue #654), or that
# cannot be read or written, is no reason to fail the run here: the next one
# tries again.
if _marks_due:
    try:
        st.session_state.tracker.set_today_flag_for_due_tasks()
        st.session_state.today_flags_set_on = _today
    except (json.JSONDecodeError, OSError, LockTimeout):
        pass

# Whether there is a new release, as far as is known. This used to ask GitHub
# on every change of view and wait for the answer (issue #641). known_update()
# never waits: it answers from what update.py last heard, which is kept there
# for an hour for every session of this process, and once that has run out
# it asks again in a thread of its own - the answer comes with a later run.
# Nothing here reaches the network, so a dead connection cannot hold up a run.
# A frozen build used to be excluded here, having no loose source files to
# overwrite. It now updates by replacing its own executable instead, so the
# check applies to it as well - what differs is only what the button below
# does with the answer.
if UPDATE_MODULE_AVAILABLE:
    _release = known_update(st.session_state.tracker.get_version())
    if _release is not None:
        st.session_state.update_check = _release

if 'feedback' not in st.session_state:
    st.session_state.feedback = None

# Context for multi-step operations (e.g. selecting main then sub project)
if 'context' not in st.session_state:
    st.session_state.context = {}

# --- Helper Functions ---

def navigate_to(menu_name):
    """
    Updates the session state to navigate to a different menu view.

    It ends the run with st.rerun(), so a click handled this way costs two
    runs: the one that acts on it and the one that draws the result. The
    frequent clicks use nav_cb() and the other callbacks below instead.

    :param menu_name: The key of the menu to navigate to (must exist in menu_map).
    """
    st.session_state.menu = menu_name
    st.rerun()


# Callbacks for the frequent clicks (issue #648).
#
# A button that acts on `if st.button(...)` costs two runs of the whole
# script: the first does the work and ends with st.rerun() or navigate_to(),
# and only the second draws the result. Given as on_click, the work is done
# before the one run that draws it.
#
# Four things follow from that:
#
# - A callback runs before the top of the script, so before reload_data()
#   and before synchronisation applies what has arrived. That is safe for
#   what changes the document: every such method of TimeTracker is
#   @_exclusive, and reads the file itself first if it has changed.
# - st.rerun() does nothing in a callback, so none of these call it, nor
#   navigate_to().
# - An exception in a callback takes the place of the whole page. The ones
#   that write catch what a write can raise and say so in the feedback line.
# - The clicked button is still pressed in the run that follows, for every
#   widget with the same id - and without a key, the id is made of the label
#   and the options. A screen reached this way with a button that looks the
#   same and acts on `if st.button(...)` would act on the click as well: a
#   Back button leading to another screen's Back button, say, would be
#   passed straight through it. No screen has such a button now, but so that
#   none can, every button given one of these callbacks has a key of its own.

def nav_cb(menu, **context):
    """
    navigate_to() for on_click: sets the menu, and the context entries given,
    without a run of its own.

    :param menu: The key of the menu to show (must exist in menu_map).
    :param context: Entries to set in st.session_state.context; the others
        are kept.
    """
    st.session_state.setdefault('context', {}).update(context)
    st.session_state.menu = menu


def nav_fresh_cb(menu):
    """
    nav_cb() with an empty context, for the Cancel buttons that used to
    clear it before leaving.

    :param menu: The key of the menu to show.
    """
    st.session_state.context = {}
    st.session_state.menu = menu


def _lock_busy_message():
    """What a LockTimeout means to the user (issue #654)."""
    return _("The data file is busy: it is being saved elsewhere at the moment, "
             "for example by the MCP server. What you just did was not saved. "
             "Please try again in a moment.")


def _report_unsaved(error):
    """
    The feedback line for a change a callback could not save. A data file
    that was busy is said in words rather than as the lock file's path.
    """
    if isinstance(error, LockTimeout):
        set_feedback(_lock_busy_message(), 'error')
        return
    set_feedback(_("The change could not be saved: {error}").format(error=error), 'error')


def _start_work_cb(main_project_name, task_id):
    """▶ on a task row: starts work on it."""
    try:
        st.session_state.tracker.start_work(main_project_name, task_id=task_id)
    except (LockTimeout, OSError) as error:
        _report_unsaved(error)


def _mark_done_cb(main_project_name, task_name, task_id):
    """
    ✓ on a task row or on the current work: marks the task done.

    Recurrence is left to the task as the file holds it at the moment of
    the click. The buttons used to pass on what the row was drawn with, and
    a value changed in between - by another process, or by synchronisation -
    would have been written back over the new one.
    """
    try:
        st.session_state.tracker.update_task(
            main_project_name, task_name, status='done', task_id=task_id)
    except (LockTimeout, OSError) as error:
        _report_unsaved(error)


def _stop_work_cb():
    """■ in the toolbar: stops the work running."""
    try:
        if st.session_state.tracker.stop_work():
            set_feedback(_("Work session stopped successfully."))
        else:
            set_feedback(_("No active work session to stop."), 'info')
    except (LockTimeout, OSError) as error:
        _report_unsaved(error)


def _daily_report_cb(return_to):
    """The toolbar's "Daily Report (Today)": the report, and the screen showing it."""
    report = st.session_state.tracker.generate_daily_report()
    nav_cb('view_report', return_to=return_to, report=report)


def _cancel_task_form_cb(kind, menu):
    """Cancel on a task form: forgets what it held, then leaves."""
    close_task_form(kind)
    st.session_state.menu = menu


def _delete_closed_tasks_cb(tasks, menu):
    """
    "Delete All" on the screen that deletes the closed tasks (issue #652).

    It is given the tasks that screen listed - project and id of each - as
    the run that drew it collected them, and deletes those, in one pass with
    one save.
    A task closed elsewhere since is not among them and stays; so does one
    reopened since, and every task in the hidden project, which the screen
    does not list. The count reported is the number actually deleted.
    """
    try:
        count = st.session_state.tracker.delete_tasks(tasks, only_closed=True)
    except (LockTimeout, OSError) as error:
        _report_unsaved(error)
        return
    set_feedback(_("Successfully deleted {count} tasks.").format(count=count))
    st.session_state.menu = menu


def _leave_email_cb(menu):
    """
    Back from the e-mail assignment: the mails are fetched again on the
    next visit.
    """
    st.session_state.pop('email_fetched', None)
    st.session_state.pop('email_task_total', None)
    st.session_state.menu = menu


def _readable(text):
    """
    Text as Streamlit can send it to the page: half of a UTF-16 pair on its
    own - which a file's name may hold, on Windows, or read from a folder
    on Linux that is not UTF-8 - as "?". Streamlit would fail on it with
    every run.
    """
    return text.encode("utf-8", "replace").decode("utf-8")


def set_feedback(message, type='success'):
    """
    Sets a feedback message to be displayed in the header of the next view.

    :param message: The message text.
    :param type: The type of message ('success', 'info', 'error'). Defaults to 'success'.
    """
    st.session_state.feedback = {'message': _readable(message), 'type': type}

def _note_section_choice(section_key, widget_key):
    """
    Notes the state the user gave a settings section by clicking its header.

    The expander's on_change, called before the run that the click starts. A
    form saved in a section above ends that run with st.rerun() before the
    clicked section is reached, and Streamlit 1.55 then drops the click;
    noted here, it outlasts that run (issue #679).

    :param section_key: The section's name in settings_expanded_sections.
    :param widget_key: The key of its expander, which holds the state clicked.
    """
    state = st.session_state.get(widget_key)
    if state is not None:
        st.session_state.setdefault('settings_expanded_sections', {})[section_key] = state

@contextlib.contextmanager
def _settings_section(section_key, label):
    """
    A collapsible settings section whose open or closed state is remembered:
    an on_change other than the default, "ignore", is required for
    st.expander to track its state in st.session_state[key] at all
    ("ignore" makes it a purely client-side toggle Python never learns
    about) - here _note_section_choice() - and that state is then
    mirrored into a plain session-state dict because the expander's own
    (key-bound) state would otherwise reset to collapsed every time a
    different top-level view is shown (e.g. navigating to "Main Menu") and
    this one is returned to.

    As with the project groups, the remembered state goes back to the
    expander through its key and not as expanded=: that argument is part of
    the element's identity, so a section given its state that way was drawn
    as a different element after a click on its header, and every second
    click on the same header was lost (issue #679, see
    _settle_group_states()).

    A click is in the mirror before the run, by the callback. The state the
    section was drawn with goes there as well, in a `finally` as with the
    groups, since the run can end inside the section - saving its form calls
    st.rerun() - and the mirror is what the key is set from in the next one.
    """
    if "settings_expanded_sections" not in st.session_state:
        st.session_state.settings_expanded_sections = {}
    widget_key = f"settings_expander_{section_key}"
    st.session_state[widget_key] = st.session_state.settings_expanded_sections.get(section_key, False)
    with st.expander(label, expanded=False, key=widget_key,
                     on_change=_note_section_choice, args=(section_key, widget_key)) as section:
        try:
            yield section
        finally:
            st.session_state.settings_expanded_sections[section_key] = st.session_state[widget_key]

# Views the automatic refresh redraws on every tick, whatever else has
# happened: they show a clock that runs.
_MENUS_REDRAWN_ON_EVERY_TICK = {'show_current_work'}

def _tick_has_something_to_show():
    """
    Whether a tick of the automatic refresh has anything new to draw (issue
    #643) - one of four things:

    - the view shows a running clock;
    - the data file has changed, which is what the refresh is for: another
      process wrote it, the MCP server most often;
    - something synchronisation fetched is waiting to be applied, which only
      a full run does;
    - the failure on record is not the one the last full run saw, and the
      notice that synchronisation is paused is drawn from it.

    The last two only while this session synchronises. The inbox counts for
    as long as it is not empty, not only when it changed: a run that could
    not save what it applied leaves it as it was, and has to try again. And
    the data file is compared with what was noted, without the time limit of
    is_current() - see TimeTracker.looks_unchanged().
    """
    if st.session_state.menu in _MENUS_REDRAWN_ON_EVERY_TICK:
        return True
    tracker = st.session_state.tracker
    if not tracker.looks_unchanged():
        return True
    if SYNC_AVAILABLE and tracker.op_outbox is not None:
        if sync_engine.inbox_waiting():
            return True
        if sync_engine.failure_on_record() != st.session_state.get('_sync_failure_seen'):
            return True
    return False

@st.fragment(run_every=5)
def _auto_refresh_on_external_changes():
    """
    Periodically triggers a full rerun so changes made by another process
    sharing the same data file (in particular the optional MCP server)
    become visible on their own, without the user needing to
    click or navigate first - but only when there is something to show, see
    _tick_has_something_to_show(). It used to on every tick: a whole run of
    the script every five seconds, a tenth to nearly half a second of the
    server's time at the large test size, and a redraw in the browser, all
    for a screen that looked the same afterwards (issue #643).

    Only called while MCP is in use in some form (see the call site below) -
    with the stdio transport this is always, since an MCP client can be
    spawning that process independently of what this app's own config says,
    so there's no reliable way to know it isn't.

    This function is invoked two different ways: inline, as a normal part of
    every full script run (a click anywhere in the app, navigate_to(), ...),
    and separately, on its own, every `run_every` seconds via the fragment's
    own timer. Only the second case should trigger a rerun here - Streamlit
    runs a timer-triggered tick as a fragment-scoped rerun that calls only
    this function's body and nothing else in the script (see
    streamlit/runtime/scriptrunner/script_runner.py: a rerun with a non-empty
    fragment_id_queue calls just the stored fragment closure instead of
    exec()-ing the rest of the script), so escalating to a full st.rerun()
    is genuinely needed there for the data reload and current view to
    actually refresh. An inline call, by contrast, is already running as
    part of a full script execution - calling st.rerun() there would abort
    that very run before it reaches whatever code (a button's own handler,
    say) triggered it in the first place, silently discarding that
    interaction. That was a real, user-reported bug: clicks made after a few
    seconds of idling (long enough to make this look like a timer tick by
    elapsed time alone, which is what an earlier version of this function
    compared against) would occasionally do nothing on the first try.
    ctx.fragment_ids_this_run tells the two cases apart directly instead of
    guessing from elapsed time.
    """
    ctx = get_script_run_ctx() if get_script_run_ctx else None
    if ctx is not None:
        if ctx.fragment_ids_this_run and _tick_has_something_to_show():
            st.rerun()
        return

    # Fallback if a future Streamlit release moves/removes the internal hook
    # above: less precise (can still occasionally preempt a click that lands
    # in the same ~4s window), but keeps the periodic refresh itself working.
    now = time.monotonic()
    last_refresh = st.session_state.get("_last_auto_refresh")
    st.session_state["_last_auto_refresh"] = now
    if last_refresh is not None and (now - last_refresh) >= 4 and _tick_has_something_to_show():
        st.rerun()

# --- UI Components ---

def render_header(title=None, subtitle=None):
    """
    Renders the standard header for a view: the app version (always, at the
    very top, above the title), the view's title, an optional subtitle
    below it, and any pending feedback message.

    :param title: The main title of the view. Falsy omits it, which is what
        a view whose tabs already name the section wants - repeating the
        active tab's label directly above it says nothing twice.
    :param subtitle: An optional subtitle.
    """
    st.caption(_("Version {version}").format(version=st.session_state.tracker.get_version()))
    # Everything below that comes and goes - an update, a word about the
    # synchronisation, the feedback of the last change - in one container
    # that is always there: Streamlit tells blocks apart by their position,
    # so an element that came or went up here would make every field below
    # it a new one, its caret lost and the typing not yet handed over with
    # it (issues #636 and #683). Empty, the container is not drawn at all,
    # and leaves no gap.
    with st.container(key="tc_header_notices"):
        update_check = st.session_state.get('update_check', {})
        if update_check.get('available'):
            col_update_msg, col_update_btn = st.columns([10, 1])
            with col_update_msg:
                st.info(_("A new version ({version}) is available.").format(version=update_check['version']))
            with col_update_btn:
                # A frozen build cannot replace the .exe it is running from, so
                # its button only fetches the new one; the swap happens at the
                # next start (see update.py). Saying "restart and install" there
                # would promise something this click does not do.
                frozen = getattr(sys, 'frozen', False)
                help_text = (_("Download the update and install it at the next start")
                             if frozen else _("Restart and install the update"))
                if st.button("⟳", help=help_text, key="update_restart_btn"):
                    # The one way a version the user rolled back from comes back:
                    # by asking for it here. The note that keeps the launcher from
                    # installing it by itself goes once the update is on its way,
                    # or the launcher would discard what was just asked for.
                    if frozen:
                        with st.spinner(_("Downloading update...")):
                            downloaded = download_exe_update(update_check['url'])
                        if downloaded:
                            forget_declined_version()
                        set_feedback(
                            _("Update downloaded. It will be installed the next "
                              "time you start the application.") if downloaded
                            else _("The update could not be downloaded."),
                            'success' if downloaded else 'error')
                        st.rerun()
                    else:
                        with st.spinner(_("Downloading update...")):
                            restart = apply_update(update_check['url'])
                        if restart and forget_declined_version():
                            # Ends this process. The launcher installs the
                            # downloaded zip on its way back in and comes up on
                            # the new version - see update.request_restart().
                            request_restart()
                        if restart:
                            # Downloaded, but the note is still there, and the
                            # launcher would throw away what was just asked for.
                            # Naming the file is the most useful thing to say.
                            set_feedback(_("Error during update installation: {error}").format(
                                error=os.path.abspath(DECLINED_UPDATE_FILE)), 'error')
                        else:
                            set_feedback(_("The update could not be downloaded."), 'error')
                        st.rerun()
        render_config_notice()
        render_sync_notice()
        if title:
            st.title(title)
        if subtitle:
            st.caption(subtitle)
        if st.session_state.feedback:
            f = st.session_state.feedback
            if f['type'] == 'success': st.success(f['message'])
            elif f['type'] == 'info': st.info(f['message'])
            elif f['type'] == 'error': st.error(f['message'])
            st.session_state.feedback = None # Clear after showing


def _sync_moment(iso):
    """'2026-12-25T10:15:00' as '2026-12-25 10:15'; anything else as it is."""
    try:
        return datetime.fromisoformat(str(iso)).strftime('%Y-%m-%d %H:%M')
    except (TypeError, ValueError):
        return str(iso or '?')


def _forget_refused_cb(seen):
    """
    OK under the notice about changes the full queue refused: the user has
    seen it - as many as it said, `seen`. A record that has grown since is
    kept and shown again with its new count. Nothing is lost if the record
    cannot be removed either: the notice is then shown again.
    """
    try:
        st.session_state.tracker.op_outbox.forget_refused(seen)
    except (LockTimeout, OSError, AttributeError):
        pass


def _forget_replaced_cb(seen):
    """OK under the notices about what joining the sync account replaced."""
    try:
        sync_engine.forget_replaced(seen)
    except (LockTimeout, OSError):
        pass


def render_config_notice():
    """
    Says that config.json cannot be read, on every page for as long as it is
    so: the page looks as if all settings were lost, and with another data
    file as if the tasks were. And that this is still the default data file,
    once they can be read again and name another - see _another_data_file().
    """
    if _other_data_file is not None:
        st.warning(_("The settings name {path} as the data file, but {other} is still open "
                     "here. Start the application again to change over. Until then, what you "
                     "enter here is kept in {other} only and is not synchronised.").format(
                         path='`%s`' % _readable(_other_data_file),
                         other='`%s`' % _readable(os.path.abspath(st.session_state.tracker.file_path))))
    if _config_problem is None:
        return
    st.error(_("The settings in {path} cannot be read, so the default settings are used: "
               "{error}").format(path='`%s`' % _readable(os.path.abspath(CONFIG_FILE)),
                                 error=_readable(str(_config_problem)))
             + "\n\n" +
             _("The file is left as it is, and no settings can be changed until it can be "
               "read again. Correct it, or rename it to start over with the default "
               "settings, and then start the application again. Until then, tasks may "
               "be missing here if they are kept in another file than data.json."))


def render_sync_notice():
    """
    Says something about synchronisation only when there is something to say.

    Working synchronisation is meant to be invisible; a permanent "last
    synced at" line on every screen would be noise that stops being read, and
    would then be no use on the day it matters. So this shows four things
    and nothing else: tracked time that was discarded, because that is a loss
    the user did not ask for on this machine and would otherwise never learn
    about; changes that never left this machine because the queue of changes
    waiting to be sent was full, a loss of the same kind (issue #653); entries
    of this machine that gave way to the server's version when it joined
    (issue #720); and a failure that only they can clear.
    """
    if not SYNC_AVAILABLE or st.session_state.tracker.op_outbox is None:
        return

    discarded = st.session_state.get('sync_discarded') or 0
    if discarded:
        # Marked as shown rather than removed. A run can be abandoned partway
        # by st.rerun() - a button handler further down the page, say - and a
        # message consumed by such a run would be seen by nobody. The mark is
        # cleared at the top of the next run, which by then has drawn it.
        st.session_state.sync_discarded_shown = True
        st.warning(_("{count} time entries were discarded because the task they "
                     "belonged to had been deleted on another machine.").format(
                         count=discarded))

    failed_to_save = st.session_state.get('sync_apply_error')
    if failed_to_save:
        st.error(sync_error_message('local_io'))

    try:
        snapshot = sync_engine.status_summary()
    except Exception:
        return

    # Changes the full queue refused (issue #653). The change itself was
    # made and saved here, only the other machines never hear of it - and
    # nothing sends it later, so the notice stays until the user has seen
    # it: while the queue is still full as it is, afterwards with an OK.
    refused = snapshot.get('refused')
    if snapshot.get('queue_full'):
        message = _("Changes are not being synchronised: the queue of changes "
                    "waiting to be sent is full.")
        if refused:
            message += " " + _("{count} changes made since {since} were kept on "
                               "this machine only.").format(
                                   count=refused['count'], since=_sync_moment(refused['since']))
        st.warning(message)
    elif refused:
        st.warning(_("{count} changes made between {since} and {last} were not "
                     "synchronised, because the queue of changes waiting to be "
                     "sent was full. They were kept on this machine only.").format(
                         count=refused['count'], since=_sync_moment(refused['since']),
                         last=_sync_moment(refused['last'])))
        st.button(_("OK"), key="sync_refused_seen", on_click=_forget_refused_cb,
                  args=(refused['count'],))

    # Entries that differed when this machine joined (issue #720). It cannot
    # tell an old value from a change that was never sent, so the user is told
    # where to look, and it stays until they have seen it.
    replaced = snapshot.get('replaced') or []
    for one in replaced:
        st.warning(_("{count} entries on this device differed from the sync server. "
                     "The server's version was kept. The data as it was before is "
                     "in {path}").format(count=one.get('count'),
                                         path='`%s`' % one.get('copy')))
    if replaced:
        st.button(_("OK"), key="sync_replaced_seen", on_click=_forget_replaced_cb,
                  args=([one.get('copy') for one in replaced],))

    if snapshot['state'] != 'failing':
        return

    # An error the user has to clear is shown at once. A dropped connection
    # usually clears itself, so it is left alone at first - but not for ever:
    # a sync that has been failing all week while the app looks perfectly
    # normal is how two machines quietly become two different documents.
    # quota_exceeded belongs here: changes pile up on this device while it
    # lasts, and waiting for a run of failures before saying so would hide
    # exactly the thing somebody would want to act on.
    actionable = snapshot['error'] in ('not_signed_in', 'invalid_token', 'https_required',
                                       'not_installed', 'bad_response', 'local_io',
                                       'address_changed', 'quota_exceeded')
    if not actionable and int(snapshot.get('failures', 0)) < SYNC_QUIET_FAILURES:
        return
    st.warning(_("Synchronisation is paused: {reason}").format(
        reason=sync_error_message(snapshot['error'])))


_NOT_SEEN_YET = object()


def follow_stored_value(widget_key, stored):
    """
    Keeps a widget in step with what is on disk, without discarding an edit.

    Streamlit's `value=` is only the value a widget *starts* with. Once the
    widget exists its key owns the value, and `value=` is ignored on every
    redraw after the first. A form that reads the stored value each time,
    passes it to `value=`, and then saves whatever differs therefore has the
    comparison backwards: what it saves is the widget's own stale copy,
    written over whatever changed in the meantime - and, where the field
    synchronises, sent to the other machine as a change somebody made.

    That is what made Today flags come and go. The daily sweep sets one, or
    the star is pressed in another view, or the other machine sends one; this
    form still holds the value it was drawn with, notices the difference, and
    puts it back.

    So the stored value is remembered beside the widget. When it changes while
    the widget did not, the widget is moved to it. When somebody typed
    something, theirs stands. When both happened at once the stored value
    wins - a conflict either way, and taking what is on disk at least invents
    nothing.

    The widget is also seeded again whenever its key has gone missing, and
    that half matters as much as the other (issue #662). Streamlit throws away
    the state of every widget a run did not get round to drawing - and a run
    that ends in st.rerun() counts, so pressing anything in a list drops the
    widgets of every entry below it. The remembered value is not a widget and
    stays. Going by that alone, the field looked seen and up to date, was left
    unseeded, and came back as its type's empty default; the form that saves
    whatever differs then wrote that over the document. That is how imported
    mails lost their notes: assigning one emptied the next, and only the first
    in each session kept its text.

    Call it before creating the widget, and give the widget no `value=`.

    :param widget_key: The key the widget is created with.
    :param stored: The value as it currently is in the document.
    :return: `stored`, so the caller can compare the widget against it.
    """
    seen_key = widget_key + '__seen'
    if (widget_key not in st.session_state
            or st.session_state.get(seen_key, _NOT_SEEN_YET) != stored):
        st.session_state[seen_key] = stored
        st.session_state[widget_key] = stored
    return stored


def clear_widget(widget_key):
    """
    Empties a widget, as a button's on_click callback.

    A callback runs before the script draws anything, which is what this
    needs twice over. Streamlit refuses to have a drawn widget's value set in
    the same run - the email form's clear button raised exactly that once
    follow_stored_value() took its date over. And it needs no st.rerun() of
    its own: a rerun before the rest of the form is drawn drops whatever was
    just typed into those fields, so a note edited a moment before the click
    was lost. This way the cleared date and that edit are saved together.

    :param widget_key: The key of the widget to empty.
    """
    st.session_state[widget_key] = None


def render_encryption_settings(config):
    """
    The end-to-end encryption block of the sync settings.

    Off by default and off for almost everybody, so this draws as little as it
    can in that state: a line saying what it would do and the form that turns
    it on. Everything louder is reserved for the states where the user has to
    act before synchronisation can carry on at all.

    Kept as a function of its own rather than inline in the settings screen
    for the reason the rest of this file's logic is: what it decides can be
    read out of the source and tested, which a Streamlit script cannot be by
    running it.

    :param config: The parsed config.json. Saved here when it changes.
    """
    st.markdown("**" + _("End-to-end encryption") + "**")

    if not E2EE_AVAILABLE:
        st.info(_("Encryption is unavailable because the 'cryptography' package "
                  "is missing. Synchronisation itself is unaffected."))
        return

    state = sync_secret.status(config)[0]

    if state == sync_secret.READY:
        # Two different truths, and saying the first one while the second
        # holds would be a false promise about the data that matters most:
        # everything written before the switch is still in the server's log
        # exactly as it was. A sealed snapshot is what takes those segments
        # out of it, and until one has gone up this says so.
        if sync_engine.history_is_still_readable():
            st.warning(_("On for everything from now on. What was synchronised "
                         "before is still on the server in plain text: it goes "
                         "as soon as this device has sent an encrypted summary, "
                         "which happens by itself on one of the next few syncs."))
        else:
            st.success(_("On. The server stores only ciphertext it cannot read."))
        st.caption(_("Key fingerprint: {fingerprint}").format(
            fingerprint=sync_secret.fingerprint_of(config)))
        st.caption(_("This must read the same on every device of this account, "
                     "unless the passphrase has just been changed on one of them."))
        _render_key_from_elsewhere(config)
        _render_change_passphrase(config)
        _render_encryption_off_buttons(config)
        return

    if state == sync_secret.NOT_SIGNED_IN:
        # The account name is sealed into every operation, so it has to be
        # known before anything can be encrypted - and both machines learn it
        # the same way, by signing in.
        st.info(_("Sign in above first. Encryption is tied to the account, so "
                  "it cannot be set up before this device knows which one it is."))
        return

    if state == sync_secret.NO_SALT:
        st.error(_("Encryption is switched on for this account, but the settings "
                   "carry no salt to derive the key from. Copy config.json from "
                   "the device that has it."))
        return

    if state in (sync_secret.LOCKED, sync_secret.UNCHECKED, sync_secret.STALE):
        if state == sync_secret.UNCHECKED:
            st.warning(_("The passphrase entered here could not be compared with the "
                         "encrypted data on the server yet. Nothing is sent until "
                         "that has happened. It is tried again with every "
                         "synchronisation."))
            st.caption(_("Key fingerprint: {fingerprint}").format(
                fingerprint=sync_secret.fingerprint_of(config)))
        elif sync_engine.failure_on_record()[0] == 'e2ee_wrong_passphrase':
            # Typed while the server was out of reach, and refused since.
            st.warning(sync_error_message('e2ee_wrong_passphrase'))
        elif state == sync_secret.LOCKED:
            st.warning(_("On for this account, but this device does not have the "
                         "key yet. Nothing is being synchronised until you enter "
                         "the passphrase."))
        else:
            st.warning(_("The key stored here does not belong to these settings - "
                         "the salt or the account has changed since it was made. "
                         "Enter the passphrase again."))
        with st.form("e2ee_unlock_form"):
            passphrase = st.text_input(_("Passphrase"), type="password",
                                       key="e2ee_unlock_pass")
            if st.form_submit_button(_("Unlock this device"), use_container_width=True):
                if not passphrase:
                    set_feedback(_("Please enter the passphrase."), 'error')
                else:
                    outcome = _enter_passphrase(config, passphrase)
                    if outcome and outcome.get('compared'):
                        set_feedback(_("Key stored. It opens the encrypted data on "
                                       "the server."))
                    elif outcome:
                        # Nothing sealed there yet, so nothing could tell a
                        # mistyped one. Only the person who sees both devices
                        # can.
                        set_feedback(_("Key stored. Check that the fingerprint matches "
                                       "your other device."))
                st.rerun()
        return

    if sync_secret.is_set_up(config):
        # Off, but this account has been encrypted before and its salt is
        # still in the settings. Switching it back on must keep that salt: a
        # new one would leave everything already sealed on the server
        # unreadable to everybody, which is why there is a button here and
        # not the passphrase form below.
        st.info(_("Off. This account has been encrypted before, so switching it "
                  "back on uses the same passphrase as then - nothing is asked "
                  "for again. What is on the server from the meantime was sent "
                  "unencrypted."))
        if st.button(_("Switch encryption back on"), use_container_width=True,
                     key="e2ee_resume_btn"):
            updated, result = sync_secret.enable(config)
            if save_config(updated):
                if result in (sync_secret.READY, sync_secret.UNCHECKED):
                    set_feedback(_("Encryption is on again."))
                elif result == sync_secret.LOCKED:
                    set_feedback(_("Encryption is on again. This device no longer "
                                   "has the key - enter the passphrase."))
                else:
                    set_feedback(sync_error_message(result), 'error')
                sync_engine.nudge(force=True)
            st.rerun()
        return

    if sync_engine.failure_on_record()[0] == 'e2ee_sealed_but_off':
        # Never set up here, but another device has encrypted this account.
        # The form below would make a second salt, and with it a key no other
        # device has (issue #717) - what is missing here is the first one.
        st.warning(_("This account is already encrypted, but this device does not "
                     "have its settings. Nothing is being sent; changes made here "
                     "are kept until it can join in. Copy config.json from a "
                     "device where encryption is on - it carries the salt - and "
                     "start the app again. Then enter the same passphrase here."))
        return

    # Off and never set up: the state nearly every installation is in.
    st.caption(_("Project and task names, notes and times are stored on the sync "
                 "server in plain text. Switching this on seals them on this "
                 "device first, so the server only ever holds ciphertext."))
    st.caption(_("The passphrase is not your account password, and it is never "
                 "sent to the server. Nobody can recover it for you: if it is "
                 "lost, so is everything the server holds."))
    with st.form("e2ee_enable_form"):
        first = st.text_input(_("Passphrase"), type="password", key="e2ee_new_pass")
        again = st.text_input(_("Repeat the passphrase"), type="password",
                              key="e2ee_new_pass_repeat")
        st.caption(_("Update your other devices and the sync server first. An "
                     "older version does not recognise encrypted data: the "
                     "server refuses it outright, and an older device would "
                     "quietly stop receiving anything."))
        st.caption(_("Your other devices then need this same passphrase, and "
                     "the config.json from this one - it carries the salt."))
        if st.form_submit_button(_("Switch encryption on"), use_container_width=True):
            if not first:
                set_feedback(_("Please enter a passphrase."), 'error')
            elif first != again:
                # Checked because there is no way back from a typing mistake:
                # whatever was typed becomes the key, and the data sealed with
                # it can only be opened by typing the same mistake again.
                set_feedback(_("The two passphrases are not the same."), 'error')
            else:
                with st.spinner(_("Deriving the key...")):
                    # Asks the server first whether another device has
                    # encrypted this account already.
                    updated, result = sync_engine.set_up_encryption(config, first)
                if result == sync_secret.READY:
                    # Not saved, encryption stays off: the key derived here is
                    # used by nothing, and the next try makes another.
                    if save_config(updated):
                        set_feedback(_("Encryption is on. Write the passphrase down "
                                       "somewhere safe - it cannot be recovered."))
                        sync_engine.nudge(force=True)
                else:
                    set_feedback(sync_error_message(result), 'error')
            st.rerun()


def _enter_passphrase(config, passphrase):
    """
    Hands a typed passphrase to the engine, which tries it on what the server
    holds, and says so when it does not fit or could not be tried (issue #721).

    :return: The engine's answer when this device seals with the passphrase
             from now on. What to say then is up to the caller. None in every
             other case, which has been explained already.
    """
    with st.spinner(_("Comparing the passphrase with the server...")):
        outcome = sync_engine.enter_passphrase(config, passphrase)
    if outcome.get('waiting'):
        set_feedback(_("The passphrase could not be compared with the encrypted data "
                       "on the server yet, and nothing is sent until that has "
                       "happened. The reason: {reason}").format(
                           reason=sync_error_message(outcome.get('error'))), 'info')
    elif outcome.get('known'):
        set_feedback(_("This device already has that passphrase. What it "
                       "cannot read was sealed with another one, perhaps "
                       "mistyped on another device."), 'info')
    elif not outcome.get('ok'):
        set_feedback(sync_error_message(outcome.get('error')), 'error')
    elif not outcome.get('seals'):
        set_feedback(_("Key added, but only for reading. This device goes "
                       "on using the passphrase it had. If that one was "
                       "mistyped or is out of date, set a new one for all "
                       "devices with \"Change the passphrase\"."), 'info')
    else:
        return outcome
    return None


def _render_key_from_elsewhere(config):
    """
    The way back in when somebody changed the passphrase on another device.

    This machine still holds a perfectly good key - the old one - so the key
    store calls it ready and the screen draws the ready view. Only the last
    cycle knows better, and without this there would be nowhere at all to type
    the new passphrase: the form for that lives in the branch for a machine
    with no key, which this is not. The one control that was reachable is the
    one that forgets the key, and that cannot be undone.
    """
    try:
        last = sync_engine.status_summary().get('error')
    except Exception:
        return
    if last not in ('e2ee_unknown_key', 'e2ee_wrong_passphrase'):
        return

    st.warning(sync_error_message(last))
    with st.form("e2ee_add_key_form"):
        passphrase = st.text_input(_("New passphrase"), type="password",
                                   key="e2ee_add_pass")
        if st.form_submit_button(_("Add this passphrase"), use_container_width=True):
            if not passphrase:
                set_feedback(sync_error_message('no_passphrase'), 'error')
            else:
                # Added beside the key already here, never in place of it:
                # the log still holds work sealed with the older one.
                if _enter_passphrase(config, passphrase):
                    set_feedback(_("Key added. The older one is kept, so what was "
                                   "synchronised before stays readable."))
            st.rerun()


def _render_change_passphrase(config):
    """
    Changing the passphrase, which either happens completely or not at all.

    Behind an expander because it is rare and because the screen above it is
    the one people came for. The work is sync_engine's: it has to seal the
    whole document with the new key and have the server accept it before the
    key becomes this machine's, or there would be a stretch of time in which
    the account could only be opened with a passphrase nobody has been told.
    """
    with st.expander(_("Change the passphrase")):
        st.caption(_("The new one has to reach your other devices as well. Until "
                     "it does, they stop synchronising and say so - nothing is "
                     "lost, and the old passphrase is not needed again."))
        with st.form("e2ee_change_form"):
            first = st.text_input(_("New passphrase"), type="password",
                                  key="e2ee_change_pass")
            again = st.text_input(_("Repeat the new passphrase"), type="password",
                                  key="e2ee_change_repeat")
            if st.form_submit_button(_("Change it"), use_container_width=True):
                if not first:
                    set_feedback(sync_error_message('no_passphrase'), 'error')
                elif first != again:
                    set_feedback(_("The two passphrases are not the same."), 'error')
                else:
                    with st.spinner(_("Sealing everything with the new key...")):
                        done = sync_engine.change_passphrase(
                            st.session_state.tracker, config, first)
                    if done.get('ok'):
                        set_feedback(_("The passphrase has been changed. Its "
                                       "fingerprint is {fingerprint} - enter the new "
                                       "passphrase on your other devices and check "
                                       "that theirs matches.").format(
                                           fingerprint=done.get('fingerprint')))
                    else:
                        set_feedback(sync_error_message(done.get('error')), 'error')
                st.rerun()


def _render_encryption_off_buttons(config):
    """
    Switching encryption off, and the separate business of forgetting the key.

    Two actions rather than one, because they are not the same size. Switching
    off only stops new work being sealed; the key stays, so what is already on
    the server can still be read and turning it back on costs nothing.
    Forgetting the key cannot be undone from here, so it asks first.
    """
    if 'confirm_forget_e2ee_key' not in st.session_state:
        st.session_state.confirm_forget_e2ee_key = False

    col_off, col_forget = st.columns(2)
    with col_off:
        if st.button(_("Switch off"), use_container_width=True, key="e2ee_off_btn"):
            if save_config(sync_secret.disable(config)):
                set_feedback(_("Encryption off. New changes are sent unencrypted; the "
                               "key is kept so what is already on the server stays "
                               "readable."))
            st.rerun()
    with col_forget:
        if st.button(_("Forget key"), use_container_width=True, key="e2ee_forget_btn"):
            st.session_state.confirm_forget_e2ee_key = True

    if st.session_state.confirm_forget_e2ee_key:
        st.warning(_("Forgetting the key on this device cannot be undone. Without "
                     "the passphrase, everything this account has on the server "
                     "becomes unreadable here."))
        col_yes, col_no = st.columns(2)
        with col_yes:
            if st.button(_("Yes, forget it"), use_container_width=True,
                         key="e2ee_forget_yes"):
                sync_secret.forget_key()
                st.session_state.confirm_forget_e2ee_key = False
                set_feedback(_("The key has been removed from this device."))
                st.rerun()
        with col_no:
            if st.button(_("No, keep it"), use_container_width=True,
                         key="e2ee_forget_no"):
                st.session_state.confirm_forget_e2ee_key = False
                st.rerun()

# --- Views ---

def render_toolbar(return_to):
    """
    Renders the shared icon toolbar (New/Management/E-Mail/Start/Info/Stop/
    Reporting/Settings), used at the top of the working views.

    Today's Tasks and Task Planning used to have buttons of their own here.
    They are tabs now - see view_work() - and a button that merely selects
    the tab you are looking at is one control too many.

    :param return_to: The menu key to navigate back to once the user is
        done with whatever the toolbar sends them to (closes a form, backs
        out of Settings, ...). Passing the calling view's own key here is
        what lets the toolbar be embedded in more than one view while still
        returning each visitor to wherever they actually came from, instead
        of always landing back on the main menu.
    """
    current_work = st.session_state.tracker.get_current_work()

    def go(label, menu, **options):
        """
        A button that opens another screen, which returns here afterwards.
        A callback, so that the click costs one run rather than two (issue
        #648); every one has a key, for the reason given above nav_cb().
        """
        st.button(label, on_click=nav_cb, args=(menu,), kwargs={'return_to': return_to}, **options)

    # "Show current work" is not here any more: it sits behind the box that
    # says what the current work is, in the today view, where what it opens
    # is what the reader is already looking at.
    t_col_new, t_col_mgmt, t_col_email, t_col_start, t_col_stop, t_col_report, t_col_settings, _col = st.columns([1, 1, 1, 1, 1, 1, 1, 5])
    with t_col_new:
        with st.popover("+", help=_("New"), key="toolbar_new_popover"):
            go(_("New Project"), 'add_main_project', use_container_width=True, key="pop_new_proj")
            go(_("New Task"), 'add_task', use_container_width=True, key="pop_new_task")

    with t_col_mgmt:
        with st.popover("☷", help=_("Project & Task Management"), key="toolbar_mgmt_popover"):
            with st.expander(_("Main Project Management"), expanded=False):
                go(_("Add Project"), 'add_main_project', use_container_width=True, key="pop_mgmt_add_proj")
                go(_("List Projects"), 'list_main_projects', use_container_width=True, key="pop_mgmt_list_proj")
                go(_("Rename Project"), 'rename_main_project', use_container_width=True, key="pop_mgmt_rename_proj")
                go(_("Close Project"), 'close_main_project', use_container_width=True, key="pop_mgmt_close_proj")
                go(_("Re-open Project"), 'reopen_main_project', use_container_width=True, key="pop_mgmt_reopen_proj")
                go(_("Delete Project"), 'delete_main_project', use_container_width=True, key="pop_mgmt_del_proj")
                go(_("List Inactive Projects"), 'list_inactive_main', use_container_width=True, key="pop_mgmt_list_inact_proj")
                go(_("Demote Project to Task"), 'demote_main_project', use_container_width=True, key="pop_mgmt_demote_proj")
                go(_("List Completed Projects"), 'list_completed_main', use_container_width=True, key="pop_mgmt_list_comp_proj")

            with st.expander(_("Task Management"), expanded=False):
                go(_("Add Task"), 'add_task', use_container_width=True, key="pop_t_mgmt_add")
                go(_("List Tasks"), 'list_tasks', use_container_width=True, key="pop_t_mgmt_list")
                go(_("Rename Task"), 'rename_task', use_container_width=True, key="pop_t_mgmt_rename")
                go(_("Close Task"), 'close_task', use_container_width=True, key="pop_t_mgmt_close")
                go(_("Re-open Task"), 'reopen_task', use_container_width=True, key="pop_t_mgmt_reopen")
                go(_("Delete Task"), 'delete_task', use_container_width=True, key="pop_t_mgmt_del")
                go(_("Move Task"), 'move_task', use_container_width=True, key="pop_t_mgmt_move")
                go(_("List Inactive Tasks"), 'list_inactive_tasks', use_container_width=True, key="pop_t_mgmt_list_inact")
                go(_("List All Closed Tasks"), 'list_closed_tasks', use_container_width=True, key="pop_t_mgmt_list_closed")
                go(_("Edit Task"), 'edit_task', use_container_width=True, key="pop_task_mgmt_edit_task")
                go(_("Delete All Closed Tasks"), 'delete_all_closed_tasks', use_container_width=True, key="pop_t_mgmt_del_all")
                go(_("Promote Task to Project"), 'promote_task_to_project', use_container_width=True, key="pop_t_mgmt_promote")

    with t_col_email:
        go("@", 'email_assignment', help=_("E-Mail Task Assignment"), key="toolbar_email_btn")

    with t_col_start:
        go("▶", 'start_work', help=_("Start work on task"), key="toolbar_start_btn")

    with t_col_stop:
        st.button("■", help=_("Stop current work"), key="toolbar_stop_btn", disabled=not current_work,
                  on_click=_stop_work_cb)

    with t_col_report:
        with st.popover("▥", help=_("Reporting"), key="toolbar_report_popover"):
            st.button(_("Daily Report (Today)"), use_container_width=True, key="pop_report_today",
                      on_click=_daily_report_cb, args=(return_to,))
            go(_("Daily Report (Specific Day)"), 'report_specific_day', use_container_width=True, key="pop_report_spec")
            go(_("Date Range Report"), 'report_date_range', use_container_width=True, key="pop_report_range")
            go(_("Detailed Task Report"), 'report_detailed_task', use_container_width=True, key="pop_report_det_task")
            go(_("Detailed Project Report"), 'report_detailed_main', use_container_width=True, key="pop_report_det_proj")
            go(_("Detailed Daily Report"), 'report_detailed_daily', use_container_width=True, key="pop_report_det_daily")

    with t_col_settings:
        go("⚙", 'settings', help=_("Settings"), key="toolbar_settings_btn")

# The two halves of the working day, shown as tabs rather than as separate
# screens. Both keep their own menu key: a great deal of the app navigates
# back to one of them through `return_to`, and 'today_view' is the app's home.
# The key decides which tab opens, and switching tabs sets the key - so the
# two stay mirrored and everything that returns here still lands where it
# meant to.
_WORK_ROUTES = ('today_view', 'task_planning', 'calendar')
_WORK_TABS_KEY = 'work_tabs'


def _work_tab_labels():
    """Translated at call time, like every other label in this file."""
    return {'today_view': _("Today's Tasks"),
            'task_planning': _("Task Planning"),
            'calendar': _("Calendar")}


def task_marker(is_active, is_done):
    """
    What goes in front of a task in the lists you work from.

    A hammer for the one being worked on, a tick for one that is finished,
    and nothing at all for the rest. The dash that used to sit there, and the
    fixed-width column it sat in, are both gone (issue #624): the dash said
    only "this is an item in a list", which the list says for itself, and the
    column held an empty space in front of nearly every name.

    So a name with no marker begins at the margin, and one with a marker is
    pushed along by it. That is the trade for having no indentation at all -
    starting work on a task nudges its name to the right.

    Not translated, and deliberately: these are pictures, not words.

    One function rather than the three copies of the same three lines this
    replaces - the lists are drawn in two places and a third would have been
    written the same way, which is how one of them ends up keeping a marker
    the others have lost.

    :param is_active: Whether work is running on this task right now.
    :param is_done: Whether it is finished.
    :return: The whole prefix, separator included, so that the callers have
             nothing left to decide - either a marker and the space after it,
             or an empty string.
    :rtype: str
    """
    if is_active:
        return "🔨 "
    if is_done:
        return "✔ "
    return ""


def view_work():
    """
    The home screen: header, toolbar, and the three working views as tabs.

    Only the open tab's body runs. `on_change="rerun"` is what makes that
    possible - without it Streamlit computes every tab on every redraw, and
    these are the most expensive screens in the app.
    """
    labels = _work_tab_labels()
    route_of = {label: route for route, label in labels.items()}
    from_menu = st.session_state.menu if st.session_state.menu in _WORK_ROUTES \
        else _WORK_ROUTES[0]

    # Which tab is the right one has three possible answers, and they have
    # to be tried in this order.
    #
    # The route wins when it changed behind the tabs' back - a form
    # returning to 'task_planning', say - which is what the remembered
    # _work_tab_route detects.
    #
    # The route also wins when the widget has no state at all. Streamlit
    # discards a widget's state while the widget is not drawn, so every
    # detour through a form or the settings screen wipes it; left to itself
    # the strip would then fall back to its first tab while the body below
    # rendered the route's, and the two would disagree on screen.
    #
    # Otherwise the widget wins: the user has just clicked a tab, and the
    # menu is the stale one.
    stored = st.session_state.get(_WORK_TABS_KEY)
    if stored is None or st.session_state.get('_work_tab_route') != from_menu:
        active = from_menu
    else:
        active = route_of.get(stored, from_menu)

    # Written back before the widget is created, so the strip and the body
    # below it can never show different tabs.
    st.session_state[_WORK_TABS_KEY] = labels[active]
    st.session_state['_work_tab_route'] = active
    _note_screen(active)
    # Settled before anything is drawn, so the toolbar's "return here"
    # target and the rest of the run all agree on which tab this is.
    st.session_state.menu = active

    # No title: the tabs below name the section, and a heading repeating the
    # active tab's label would say the same thing twice.
    render_header()
    render_toolbar(active)

    # Icon action buttons are styled globally by render_icon_button_css().
    tabs = st.tabs([labels[r] for r in _WORK_ROUTES],
                   key=_WORK_TABS_KEY, on_change="rerun")

    for route, tab in zip(_WORK_ROUTES, tabs):
        with tab:
            if route != active:
                continue
            if route == 'today_view':
                _today_tasks_body()
            elif route == 'task_planning':
                _task_planning_body()
            else:
                _calendar_body()


def _task_planning_body():
    """
    The task planning list: everything not closed, filtered by due date.

    The header and the toolbar are not drawn here - this is one of three
    tabs inside view_work(), which draws both once for all of them.
    """

    filter_options = [
        _("Today"), 
        _("Tomorrow"), 
        _("Weekly overview"), 
        _("Overdue tasks"), 
        _("Unplanned tasks"), 
        _("All")
    ]
    # See the comment in _today_tasks_body() for why the persisted index is
    # tracked separately from the widget's own (key-bound) session state.
    if "task_planning_filter_index" not in st.session_state:
        st.session_state.task_planning_filter_index = 0
    selected_filter = st.selectbox(
        _("Filter"),
        options=filter_options,
        index=st.session_state.task_planning_filter_index,
        key="task_planning_filter_select",
    )
    st.session_state.task_planning_filter_index = filter_options.index(selected_filter)

    filter_map = {
        _("Today"): 'today',
        _("Tomorrow"): 'tomorrow',
        _("Weekly overview"): 'weekly',
        _("Overdue tasks"): 'overdue',
        _("Unplanned tasks"): 'unplanned'
    }
    planning_filter = filter_map.get(selected_filter)

    # Housekeeping, see _today_tasks_body(). For every filter, not only
    # Today's: a list of overdue tasks would otherwise show the mark on a task
    # that has been given one since the last sweep - by the edit form, by the
    # MCP server, or the day before - and the star, which cannot be pressed on
    # a marked task, could not then make it due today (issue #676). The sweep
    # looks before it locks, so a redraw with nothing to clear writes nothing.
    try:
        st.session_state.tracker.cleanup_overdue_today_tasks()
    except LockTimeout:
        pass

    st.header(_("Tasks"))

    current_work = st.session_state.tracker.get_current_work()
    tasks = st.session_state.tracker.list_tasks(planning_filter=planning_filter)
    # Noted on every run, not only on those that draw project groups: a
    # filter shown in between that has none - the Weekly overview, or one
    # with no tasks - is a list of its own too, and coming back from it is
    # coming back to the groups (issue #645).
    groups_drawn = _group_visit("task_planning_group_visit", planning_filter)
    # At most this many rows, for all days or groups together (issue #646):
    # a long list drew a row of widgets for every one of its tasks.
    rows_left = _rows_to_draw("task_planning_rows", planning_filter)
    rows_shown = 0
    row_keys = set()    # for all days or groups together, see _row_key()

    if tasks:
        if planning_filter == 'weekly':
            weekday_names = [_("Monday"), _("Tuesday"), _("Wednesday"), _("Thursday"), _("Friday"), _("Saturday"), _("Sunday")]
            tasks_by_day = {}
            for task in tasks:
                due = task.get('due_date')
                if due:
                    try:
                        day_idx = datetime.fromisoformat(due).weekday()
                        tasks_by_day.setdefault(day_idx, []).append(task)
                    except (ValueError, TypeError):
                        continue
            
            listed = sum(len(day) for day in tasks_by_day.values())
            # Start the overview at the current weekday
            current_weekday = datetime.now().weekday()
            for i in range(7):
                day_idx = (current_weekday + i) % 7
                if day_idx in tasks_by_day and rows_left > 0:
                    st.subheader(weekday_names[day_idx])
                    day_rows = tasks_by_day[day_idx][:rows_left]
                    rows_left -= len(day_rows)
                    rows_shown += len(day_rows)
                    # Layout für jede Aufgabe mit Bearbeiten-Button
                    for t_idx, task in enumerate(day_rows):
                        row_key = _row_key(task, t_idx, row_keys)
                        col_task, col_start_btn, col_edit_btn, col_today_btn, col_done_btn = st.columns([10, 1, 1, 1, 1])
                        with col_task:
                            name = task['task_name']
                            is_active = _is_running(current_work, task)
                            is_done = task.get('status') == 'done'
                            display_name = f"{name} (done)" if is_done else name
                            if is_active: display_name = f"**{display_name}**"
                            today_info = " ⭐" if task.get('today') else ""
                            recurring_info = " ↻" if task.get('recurring') else ""
                            priority_info = _priority_mark(task)
                            marker = task_marker(is_active, is_done)
                            st.markdown(f"{marker}**{task['main_project_name']}**: {display_name}{today_info}{recurring_info}{priority_info}")
                        with col_start_btn:
                            if st.button("▶", key=f"start_task_planning_weekly_{row_key}", disabled=is_active or task.get('status') == 'done'):
                                st.session_state.tracker.start_work(task['main_project_name'], task_id=task.get('id'))
                                st.rerun()
                        with col_edit_btn:
                            if st.button("✎", key=f"edit_task_planning_weekly_{row_key}"):
                                st.session_state.context['selected_main'] = task['main_project_name']
                                st.session_state.context['selected_task'] = task['task_name']
                                st.session_state.context['selected_task_id'] = task.get('id')
                                st.session_state.context['return_to'] = 'task_planning'
                                navigate_to('edit_task_form')
                        with col_today_btn:
                            if st.button("★", key=f"today_task_planning_weekly_{row_key}", disabled=task.get('today', False)):
                                # The same call as the grouped list's star
                                # below, so that both follow one rule. This
                                # list holds no overdue task - its tasks are
                                # due from today to six days on - so here
                                # the call only sets the mark.
                                st.session_state.tracker.mark_task_for_today(
                                    task['main_project_name'], task['task_name'], task_id=task.get('id'))
                                st.rerun()
                        with col_done_btn:
                            if st.button("✓", key=f"done_task_planning_weekly_{row_key}", disabled=is_done):
                                st.session_state.tracker.update_task(
                                    task['main_project_name'],
                                    task['task_name'],
                                    status='done',
                                    recurring=task.get('recurring'),
                                    frequency=task.get('frequency'),
                                    userdefined_days=task.get('userdefined_days'),
                                    task_id=task.get('id'),
                                )
                                st.rerun()
        else:
            # Group tasks by main project and show each group inside a
            # collapsible expander, so projects with many tasks don't crowd
            # out the rest of the list - same pattern (and same reasoning)
            # as _today_tasks_body(): an on_change other than the default,
            # "ignore", is required for st.expander to track its state in
            # session_state at all - here a callback that notes the state the
            # user clicked (issue #645) - and the state each group was drawn
            # with is mirrored into a plain session-state dict for when
            # Streamlit drops an expander's key in the middle of a visit.
            # Handed back through the key, for all groups before any is
            # drawn, as _settle_group_states() explains, and only an open
            # group's rows built, as the today view explains (issue #644).
            # Each filter is a list of its own, and its groups take their
            # defaults afresh when it is picked (issue #645).
            listed = len(tasks)
            tasks_grouped = {}
            for task in tasks:
                tasks_grouped.setdefault(task['main_project_name'], []).append(task)

            if "task_planning_expanded_projects" not in st.session_state:
                st.session_state.task_planning_expanded_projects = {}
            if "task_planning_group_choices" not in st.session_state:
                st.session_state.task_planning_group_choices = {}
            expander_prefix = "task_planning_expander_"
            group_states = _settle_group_states(
                tasks_grouped, expander_prefix, st.session_state.task_planning_expanded_projects,
                st.session_state.task_planning_group_choices,
                _default_group_states(tasks_grouped, current_work),
                groups_drawn)

            # The rows are counted against the limit in the order the groups
            # come, a closed group's not at all - none are built - and the
            # groups after the last row are left out until "Show more"
            # reaches them (issue #646). Their states are settled above all
            # the same, and _settle_group_states() counts them as drawn in
            # this visit, so the state each is given there goes into the
            # mirror, as a drawn group's goes in its `finally`: once
            # Streamlit has dropped the key - after the toolbar's Stop, say -
            # the mirror is what the settle falls back to, and without this
            # it would still hold the state from another filter or visit.
            # Before any row is drawn, since a row's st.rerun() can end the
            # run before the loop gets to the cut.
            reached = []
            budget = rows_left
            for main_proj_name, sub_tasks in tasks_grouped.items():
                if budget <= 0:
                    st.session_state.task_planning_expanded_projects[main_proj_name] = (
                        group_states[main_proj_name])
                    continue
                reached.append((main_proj_name, sub_tasks))
                if group_states[main_proj_name]:
                    budget -= len(sub_tasks)
            for main_proj_name, sub_tasks in reached:
                expander_key = expander_prefix + main_proj_name
                is_expanded = group_states[main_proj_name]
                if is_expanded:
                    drawn = sub_tasks[:rows_left]
                    rows_left -= len(drawn)
                    rows_shown += len(drawn)
                else:
                    drawn = ()
                    rows_shown += len(sub_tasks)
                with st.expander(f"{main_proj_name} ({len(sub_tasks)})", expanded=True, key=expander_key,
                                 on_change=_note_group_choice,
                                 args=("task_planning_group_choices", main_proj_name, expander_key)):
                    # The mirror is updated in a `finally` for the same
                    # reason as in the today view: the run can end inside
                    # this group - a row's st.rerun() or navigate_to(), or a
                    # newer click interrupting it - and the mirror is what
                    # _settle_group_states() falls back to when Streamlit
                    # drops this expander's key later in the visit.
                    try:
                        for t_idx, task in enumerate(drawn):
                            row_key = _row_key(task, t_idx, row_keys)
                            col_task, col_start_btn, col_edit_btn, col_today_btn, col_done_btn = st.columns([10, 1, 1, 1, 1])
                            with col_task:
                                name = task['task_name']
                                status = task.get('status')
                                is_done = status == 'done'
                                is_active = _is_running(current_work, task)
                                display_name = f"{name} (done)" if is_done else name
                                if is_active: display_name = f"**{display_name}**"
                                due_info = f" ({_('Due')}: {task['due_date']})" if task.get('due_date') else ""
                                today_info = " ⭐" if task.get('today') else ""
                                recurring_info = " ↻" if task.get('recurring') else ""
                                priority_info = _priority_mark(task)
                                marker = task_marker(is_active, is_done)
                                st.markdown(f"{marker}{display_name}{due_info}{today_info}{recurring_info}{priority_info}")
                            with col_start_btn:
                                if st.button("▶", key=f"start_task_planning_{row_key}", disabled=is_active or status == 'done'):
                                    st.session_state.tracker.start_work(task['main_project_name'], task_id=task.get('id'))
                                    st.rerun()
                            with col_edit_btn:
                                if st.button("✎", key=f"edit_task_planning_{row_key}"):
                                    st.session_state.context['selected_main'] = task['main_project_name']
                                    st.session_state.context['selected_task'] = task['task_name']
                                    st.session_state.context['selected_task_id'] = task.get('id')
                                    st.session_state.context['return_to'] = 'task_planning'
                                    navigate_to('edit_task_form')
                            with col_today_btn:
                                if st.button("★", key=f"today_task_planning_{row_key}", disabled=task.get('today', False)):
                                    # An overdue open task - the Overdue
                                    # filter lists them, and so does All - is
                                    # made due today as well, or the sweep
                                    # that clears overdue marks would take
                                    # the star off again (issue #676). All
                                    # lists finished tasks too; their due
                                    # dates stay as they are.
                                    st.session_state.tracker.mark_task_for_today(
                                        task['main_project_name'], task['task_name'], task_id=task.get('id'))
                                    st.rerun()
                            with col_done_btn:
                                if st.button("✓", key=f"done_task_planning_{row_key}", disabled=is_done):
                                    st.session_state.tracker.update_task(
                                        task['main_project_name'],
                                        task['task_name'],
                                        status='done',
                                        recurring=task.get('recurring'),
                                        frequency=task.get('frequency'),
                                        userdefined_days=task.get('userdefined_days'),
                                        task_id=task.get('id'),
                                    )
                                    st.rerun()
                    finally:
                        # .get, for the same reason as the today view's copy
                        # of this line: an exception is normally already on
                        # its way out here - the one st.rerun() raises - and
                        # a KeyError thrown in a finally replaces it, so a
                        # failure of the bookkeeping would be reported in
                        # place of what actually happened. The state the
                        # expander was drawn with is the honest fallback:
                        # nothing told us it changed.
                        st.session_state.task_planning_expanded_projects[main_proj_name] = (
                            st.session_state.get(expander_key, is_expanded))
        render_show_more("task_planning_rows", rows_shown, listed)
    else:
        st.info(_("No tasks found."))

    # No "Back" button any more: this is a tab, and the tab strip above is
    # the way out. It used to lead to whatever opened this screen, which is
    # now almost always the other tab.

def _month_names():
    """Translated at call time, like every other label in this file."""
    return [_("January"), _("February"), _("March"), _("April"), _("May"),
            _("June"), _("July"), _("August"), _("September"), _("October"),
            _("November"), _("December")]


def _weekday_abbreviations():
    """
    Monday first, matching the week the grid is built with.

    Spelled out as their own translatable strings rather than cut from the
    full names: two letters happens to be right for all five languages
    shipped today, but that is a coincidence of these five and not a rule.
    """
    return [_("Mon"), _("Tue"), _("Wed"), _("Thu"), _("Fri"), _("Sat"),
            _("Sun")]


# The text field the editor hands a word for the known words through (issue
# #688). Never shown; see tt/markdown_editor.py, learn().
SPELL_LEARN_KEY = "tc_spell_learn"


def _known_words_path():
    """Where the known words are kept: beside the data file, see tt/known_words.py."""
    return known_words.path_beside(st.session_state.tracker.file_path)


def _learn_word():
    """
    Writes the words the editor handed over into the known words, and empties
    the field again for the next ones.

    What arrives is JSON, {"words": [{"language": ..., "word": ...}, ...]},
    put there by the script: every word added on the page that the file has
    not brought back yet, since Streamlit keeps only the newest value when
    two redraws are asked for at once, and a word in an older one would be
    lost. Anything else in the field is let go without a word - nobody typed
    it. A word known_words does not take is said, since somebody did ask for
    it; so is a file that cannot be read, which is left as it is rather than
    written over.
    """
    raw = st.session_state.get(SPELL_LEARN_KEY) or ""
    st.session_state[SPELL_LEARN_KEY] = ""
    try:
        asked = json.loads(raw)
    except ValueError:
        return
    if not isinstance(asked, dict) or not isinstance(asked.get("words"), list):
        return
    try:
        for entry in asked["words"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("word"), str):
                continue
            if not known_words.add(_known_words_path(), entry.get("language"), entry["word"]):
                set_feedback(_("“{word}” cannot be added to the dictionary.").format(
                    word=entry["word"]), "error")
    except (known_words.KnownWordsUnreadable, LockTimeout, OSError) as error:
        set_feedback(_("The word could not be added to the dictionary: {error}").format(error=error),
                     "error")


def _spell_check():
    """
    What the editor's spell check is given (issue #688): the known words, the
    languages in the order the menu offers them - the interface's own first -
    and the menu's words. None, and so no spell check, while the file of
    known words cannot be read: underlining every word, or adding to a list
    that cannot be read back, would both be wrong. That is said where the
    notes are.
    """
    try:
        known = known_words.load(_known_words_path())
    except known_words.KnownWordsUnreadable as error:
        st.warning(_("The dictionary {path} cannot be read, so the spell check is off: {error}").format(
            path=_known_words_path(), error=error))
        return None
    interface = config.get('language', 'en')
    order = [interface] if interface in known_words.LANGUAGES else []
    order += [language for language in known_words.LANGUAGES if language not in order]
    return {
        "known": known,
        "order": order,
        "labels": {"add": _("Add to dictionary"), "none": _("No suggestions"),
                   "names": known_words.LANGUAGE_NAMES},
        "learnKey": SPELL_LEARN_KEY,
    }


def _move_known_words(old_data_file, new_data_file):
    """
    Takes the spell check's known words along when the data file moves to
    another directory (issue #688): they are kept beside it. Where the new
    directory has a list of its own already, the words are added to it, and
    the old file is left where it was.

    :return: What went wrong, to be said with the rest of the move - drawn
        here, it would be gone with the redraw the move ends in - or None.
    """
    old = known_words.path_beside(old_data_file)
    new = known_words.path_beside(new_data_file)
    if not os.path.exists(old) or os.path.abspath(old) == os.path.abspath(new):
        return None
    try:
        if os.path.exists(new):
            known_words.merge_into(old, new)
        else:
            shutil.move(old, new)
    except (known_words.KnownWordsUnreadable, LockTimeout, OSError) as error:
        return _("The dictionary could not be moved: {error}").format(error=error)
    return None


# The text area the editor hands pictures pasted into a note through (issue
# #683), and the ids of those dealt with in this session, which Python writes
# back into it once it has dealt with a hand-over, so that the editor stops
# sending them: see _media_answer(). Never shown; see tt/markdown_editor.py,
# sendPictures(). A text area, not a text field: WebKit, the macOS app's
# engine, cuts what a one-line field holds at 524,288 characters - a picture
# of 400 KB, as base64 - and every picture handed over with it was lost.
MEDIA_KEY = "tc_note_picture"
MEDIA_HANDLED_KEY = "tc_note_picture_handled"
# What went wrong with the pictures handed over, by the key of the note each
# went into, to be said under it: see render_picture_problems(). And whether
# the editor said more of the same paste are on their way, whose run should
# still say it.
MEDIA_PROBLEMS_KEY = "tc_note_picture_problems"
MEDIA_KEEP_KEY = "tc_note_picture_problems_kept"
# The "at" of the newest hand-over Python has dealt with, for its answer:
# see _media_answer(). Kept apart from the field, whose value Streamlit
# forgets once a run does not draw it.
MEDIA_ANSWERED_KEY = "tc_note_picture_answered"

# Whether this run has said what went wrong with pictures where the editor
# is: see forget_picture_problems(). The script runs anew with every run.
_picture_problems_placed = False

# The most characters of pictures, as base64, the editor hands over at once.
# It sends the rest once these are dealt with. Streamlit 1.68 takes no more
# than 25 MB from the page at once - every field on it together, the notes
# among them (server.maxWidgetStateSize, which 1.55 does not know): a larger
# message closes the connection, and every picture in it is lost. Room for
# one picture at its largest, as base64 - 13,981,016 characters - and as
# much as can be for the rest of the page: the mail view has a note for
# every mail.
MEDIA_SEND_MOST = 14 * 1000 * 1000

# How many ids of pictures dealt with are remembered. The editor sends again
# only what it has read and not yet been told of, which is never more than a
# few pictures - and every id it is told goes out again with every answer.
MEDIA_HANDLED_MOST = 200


def _media_answer():
    """
    What Python writes into the field pictures are handed over through, for
    the editor to read (answer() in tt/markdown_editor.py): the ids of all
    it has dealt with, and the newest hand-over it has dealt with - its
    "at" - or None. Every answer names that one: the editor waits for the
    answer to its newest hand-over, and sends it again should another stay.

    Not with the editor's frame, as it once was: a frame drawn anew loads
    anew, and WebKit then forgets all the page could undo - the picture just
    pasted among it. "handled" first: the editor tells an answer from a
    hand-over by how it begins.
    """
    return json.dumps({"handled": list(st.session_state.get(MEDIA_HANDLED_KEY, [])),
                       "answered": st.session_state.get(MEDIA_ANSWERED_KEY)})


def _picture_problem(entry):
    """
    What is said of a picture the editor did not take, by why: see
    tcPicturesToTake(). The file's name as it is, not as Markdown, which the
    message is: "_draft_.heic" is not "draft.heic" in italics.
    """
    name = note_media.escape(entry.get("file")) if isinstance(entry.get("file"), str) else ""
    why = entry.get("why")
    if why == "size":
        return _("“{name}” cannot be put into a note: a picture may have no more than {limit} MB.").format(
            name=name or _("image"), limit=note_media.MAX_BYTES // (1024 * 1024))
    if why == "read":
        return _placed(_("The picture “{name}” could not be read, and is not stored.").format(
            name=name or _("image")))
    if name:
        return _("“{name}” cannot be put into a note: only pictures in PNG, JPEG, GIF or WebP can.").format(
            name=name)
    return _("What was pasted cannot be put into a note: only pictures in PNG, JPEG, GIF or WebP can.")


def _placed(problem):
    """
    What is said of a picture whose reference the editor has put into the
    note already - it does so at once, before the picture is read and
    handed over (tcPictureInsert()) - and that is not stored after all.
    """
    return problem + " " + _("Its reference in the note leads nowhere: remove it, or paste the picture again.")


def _store_pictures():
    """
    Stores the pictures the editor handed over in the folder beside the data
    file (tt/note_media.py), and puts Python's answer into the field in
    their place: see _media_answer().

    What arrives is JSON, {"pictures": [{"id", "name", "file", "note",
    "data"}, ...], "refused": [{"id", "file", "why", "note"}, ...]}, put
    there by the script: every picture pasted on the page that it has not
    been told is dealt with, as base64, and every file it did not take - see
    sendPictures() in tt/markdown_editor.py. "name" is the one in the note,
    made up by the editor, "file" the user's own, which is the one a message
    names, and "note" the key of the note it went into. Each is dealt with
    once, and its id remembered so the editor stops sending it.

    "more" says the editor holds back pictures of the same paste for the
    next hand-over: there is a limit to what one may carry. "at" tells one
    hand-over from another, and is in the answer to it.

    What went wrong is said all at once, under the note - not with
    set_feedback(), at the top of the page: a message there would move
    whatever is below it, should it ever stand outside the header's place
    for messages, and Streamlit draws a field that has moved as a new one
    (see render_task_fields()), its caret lost. It is added to what is still
    to be said, not put in its place: a second hand-over may come before the
    run of the first has said anything. See render_picture_problems().
    """
    raw = st.session_state.get(MEDIA_KEY) or ""
    try:
        handed = json.loads(raw)
    except (ValueError, RecursionError):
        handed = None
    # The page may hand Python's own answer back - one older than the one
    # it gave since, sent along with a click elsewhere: it answers nothing.
    if isinstance(handed, dict) and not ("handled" in handed and "pictures" not in handed):
        answered = handed.get("at")
        if isinstance(answered, bool) or not isinstance(answered, (int, float, str)):
            answered = None
        st.session_state[MEDIA_ANSWERED_KEY] = answered
    try:
        _store_handed(raw, handed)
    finally:
        st.session_state[MEDIA_KEY] = _media_answer()


def _store_handed(raw, handed):
    """What _store_pictures() does with a hand-over, read already."""
    problems = st.session_state.get(MEDIA_PROBLEMS_KEY)
    if not isinstance(problems, dict):
        problems = st.session_state[MEDIA_PROBLEMS_KEY] = {}

    def said(entry, problem):
        note = entry.get("note") if isinstance(entry.get("note"), str) else ""
        problems.setdefault(note, []).append(problem)

    if not isinstance(handed, dict):
        # Cut short on its way - which pictures it held, nobody knows.
        if raw:
            said({}, _("Pictures pasted into a note did not arrive whole, and are not stored yet. "
                       "The note's editor sends them once more by itself; should their references still lead "
                       "nowhere, paste the pictures again."))
        return
    if "handled" in handed and "pictures" not in handed:
        return      # an answer of Python's own, never a hand-over
    st.session_state[MEDIA_KEEP_KEY] = handed.get("more") is True
    handled = st.session_state.setdefault(MEDIA_HANDLED_KEY, [])

    pictures = handed.get("pictures") if isinstance(handed.get("pictures"), list) else []
    refused = handed.get("refused") if isinstance(handed.get("refused"), list) else []
    for entry in pictures:
        if (not isinstance(entry, dict) or not isinstance(entry.get("id"), str)
                or entry["id"] in handled):
            continue
        handled.append(entry["id"])
        name = entry.get("name")
        data = entry.get("data")
        if not isinstance(name, str) or not isinstance(data, str):
            continue
        own = note_media.escape(entry.get("file") if isinstance(entry.get("file"), str)
                                and entry.get("file") else name)
        try:
            note_media.store(st.session_state.tracker.file_path, name,
                             note_media.decode(data, name))
        except note_media.TooLarge:
            said(entry, _placed(_("“{name}” cannot be put into a note: a picture may have no more than {limit} MB.").format(
                name=own, limit=note_media.MAX_BYTES // (1024 * 1024))))
        except note_media.NameTaken:
            said(entry, _("A different picture is stored as “{name}” already.").format(
                name=note_media.escape(name)))
        except note_media.PictureNotStored:
            said(entry, _placed(_("“{name}” is not stored: it is not a picture in PNG, JPEG, GIF or WebP.").format(
                name=own)))
        except OSError as error:
            said(entry, _placed(_("The picture “{name}” could not be stored: {error}").format(
                name=own, error=note_media.escape(note_media.error_text(error)))))
    for entry in refused:
        if (not isinstance(entry, dict) or not isinstance(entry.get("id"), str)
                or entry["id"] in handled):
            continue
        handled.append(entry["id"])
        said(entry, _picture_problem(entry))
    del handled[:-MEDIA_HANDLED_MOST]


def _note_media():
    """What the editor's script is given to take pictures with (issue #683)."""
    return {
        "key": MEDIA_KEY,
        "folder": note_media.FOLDER,
        "types": note_media.EXTENSIONS,
        "maxBytes": note_media.MAX_BYTES,
        "sendMost": MEDIA_SEND_MOST,
        "labels": {"picture": _("image")},
    }


def _missing_picture(address):
    """What the preview shows in place of a picture that is not on this computer."""
    return "*%s*" % _("The picture {name} is not on this computer.").format(
        name=note_media.escape(address))


def _too_large_picture(address):
    """
    What the preview shows in place of a picture too large to be shown - one
    put into the folder by hand, or one too many in a note full of them:
    see note_media.for_display().
    """
    return "*%s*" % _("The picture {name} is too large to be shown here.").format(
        name=note_media.escape(address))


def _move_media(old_data_file, new_data_file):
    """
    Takes the pictures in the notes along when the data file moves to
    another directory (issue #683): the notes refer to them relative to it.
    See note_media.move_beside().

    :return: What went wrong, to be said with the rest of the move, or None.
    """
    try:
        left = note_media.move_beside(old_data_file, new_data_file)
    except OSError as error:
        return _("The pictures in the notes could not all be moved: {error}").format(
            error=note_media.escape(note_media.error_text(error)))
    if left:
        return _("These pictures stayed in {folder}, because {target} holds different ones of the same name: {names}").format(
            folder=note_media.escape(note_media.folder_beside(old_data_file)),
            target=note_media.escape(note_media.folder_beside(new_data_file)),
            names=", ".join(note_media.escape(name) for name in left))
    return None


def render_markdown_editor(*keys, under_each=False):
    """
    Gives the named note fields list continuation, Tab indenting, colour and
    a spell check.

    Call it once per view, with the keys of every notes field on it, after
    anything that may break the run off. The
    order does not matter: the script finds a field by the class Streamlit
    writes its key into, and watches for the ones Streamlit has not drawn
    yet - which is most of them, since a redraw replaces the page.

    The component renders nothing of its own. Streamlit still gives an iframe
    a slot in the layout, so the slot is taken back out below; without that
    every notes field would sit under a blank strip. The same goes for the
    text field the spell check hands a new word to Python through (issue
    #688) and the text area the editor hands a picture pasted into a note
    through (issue #683): they are there for the script, not for anyone to
    see. What went wrong with a
    picture is said under them, which is under the note on the task forms.

    See tt/markdown_editor.py for what the script does and why it has to be
    a script at all, tt/known_words.py for the known words and
    tt/note_media.py for the pictures.

    :param under_each: The view says under each note what went wrong with
        pictures pasted into it (render_picture_problems()).
    """
    st.markdown("""
        <style>
        /* The editor's own component: no height, no margin, no gap. */
        [data-testid="stElementContainer"]:has(> [data-testid="stIFrame"][height="0"]) {
            display: none !important;
        }
        .st-key-%s {
            display: none !important;
        }
        .st-key-%s {
            display: none !important;
        }
        </style>
        """ % (SPELL_LEARN_KEY, MEDIA_KEY), unsafe_allow_html=True)
    spell = _spell_check()
    if spell is not None:
        st.text_input(_("Add to dictionary"), key=SPELL_LEARN_KEY, label_visibility="collapsed",
                      on_change=_learn_word)
    # What the field holds when it is drawn anew - a view without it in
    # between - is what Python has dealt with already: a new frame of the
    # editor reads it there.
    if MEDIA_KEY not in st.session_state:
        st.session_state[MEDIA_KEY] = _media_answer()
    st.text_area(_("Picture"), key=MEDIA_KEY, label_visibility="collapsed",
                 on_change=_store_pictures)
    components.html(editor_html(keys, spell=spell, media=_note_media()), height=0)
    # Last, so that coming and going it moves nothing: see _store_pictures().
    # Under the note on the task forms. A view that says them under each note
    # itself has done so already; what is left - from a note the editor could
    # not name, or one no longer on the page - is said here, under them all.
    render_picture_problems(*([] if under_each else keys), rest=True, besides=keys)


def render_picture_problems(*keys, rest=False, besides=()):
    """
    Says what went wrong with the pictures pasted into the notes with these
    keys, under them, in one message: see _store_pictures().

    Said by every run until one has run to its end (see
    forget_picture_problems()): a run that st.rerun() breaks off - a save
    of a note further down - is never shown, and would take the message
    with it.

    :param rest: Say what there is for any note not among keys or besides
        as well - one the editor could not name, or one no longer on the page.
    :param besides: The notes whose problems are said elsewhere.
    """
    problems = st.session_state.get(MEDIA_PROBLEMS_KEY)
    if not isinstance(problems, dict):
        return
    said = [problem for key in keys for problem in problems.get(key, [])]
    if rest:
        said += [problem for key, listed in problems.items()
                 if key not in keys and key not in besides for problem in listed]
    if rest:
        global _picture_problems_placed
        _picture_problems_placed = True
    if said:
        st.error(_readable(" ".join(said)))


def forget_picture_problems():
    """
    Forgets what went wrong with pictures, once a run has said it: called
    at the end of the script, which a run broken off never reaches. Said at
    the end of the page first, should the run have drawn no editor to say
    it under - a note saved, its view left, in the run the hand-over came
    with. Unless the editor holds more of the same paste back for the next
    hand-over: then that one's run says it again, with whatever goes wrong
    with those.
    """
    if not _picture_problems_placed:
        render_picture_problems(rest=True)
    if st.session_state.pop(MEDIA_KEEP_KEY, False):
        return
    st.session_state.pop(MEDIA_PROBLEMS_KEY, None)


def render_progress_css():
    """
    Turns the help icon beside the progress bar into the bar's own tooltip.

    st.progress cannot carry a tooltip: it has no help= of its own, and its
    text= prints a caption above the bar, which is the one thing the bar was
    asked not to have. An empty st.markdown next to it does have help=, and
    that is Streamlit's own tooltip - the same bubble as every button in this
    app, rather than a second kind invented here.

    What Streamlit draws for it, though, is a 16px question mark on a line of
    its own below the bar. So the markdown is lifted out of the flow and laid
    over the bar, its button stretched to the full width, and the question
    mark itself hidden: what is left is the bar, with the figures appearing
    when the pointer rests on it.

    The hover target carries inline styles, hence the !important - a
    stylesheet cannot outrank those any other way.
    """
    st.markdown("""
        <style>
        /* The box the tooltip target measures itself against. */
        [class*="st-key-today_progress"] {
            position: relative;
            gap: 0 !important;
        }
        /* The markdown's slot keeps its place in the flow but is given no
           height, so the bar's row does not grow a second line. */
        [class*="st-key-today_progress"] > [data-testid="stElementContainer"]:last-child {
            height: 0 !important;
            overflow: visible;
        }
        /* An absolutely positioned box measures itself against its nearest
           ancestor that establishes a containing block, and Streamlit puts
           three of those between the tooltip target and the bar: the slot
           and the label are `position: relative`, and the span around the
           icon carries a `transform` that nudges it 1.6px - a transform
           establishes one just as position does, which is the part that is
           easy to miss. All three are zero-sized boxes sitting below the
           bar. Standing them down leaves the container above as the frame.

           The :not() matters: without it this rule also matches the target
           itself - it is a span inside the markdown too - and being the more
           specific of the two, its `position: static` would beat the
           `position: absolute` set below. */
        [class*="st-key-today_progress"] > [data-testid="stElementContainer"]:last-child,
        [class*="st-key-today_progress"] .stMarkdown,
        [class*="st-key-today_progress"] .stMarkdown span:not([data-testid="stTooltipHoverTarget"]),
        [class*="st-key-today_progress"] [data-testid="stTooltipIcon"],
        [class*="st-key-today_progress"] label {
            position: static !important;
            transform: none !important;
        }
        [class*="st-key-today_progress"] [data-testid="stTooltipHoverTarget"] {
            position: absolute !important;
            inset: 0 !important;
            width: auto !important;
            height: auto !important;
        }
        [class*="st-key-today_progress"] [data-testid="stTooltipHoverTarget"] button {
            width: 100%;
            height: 100%;
            cursor: help;
        }
        /* The question mark would sit on top of the bar. The button around
           it stays: that is the surface being hovered. */
        [class*="st-key-today_progress"] [data-testid="stTooltipHoverTarget"] svg {
            display: none;
        }
        </style>
    """, unsafe_allow_html=True)


def render_calendar_css():
    """
    Makes the task buttons fit a calendar square.

    A square is about 44px wide, and Streamlit's default button is sized for
    a sentence: 16px type that breaks mid-word when it runs out of room, so
    "Angebot schreiben" comes out as "Angebot schreibe / n". Smaller type
    breaking only at spaces, two lines at most, and the rest to an ellipsis -
    the full name and its project are on the button's tooltip, which is what
    that tooltip is for.

    Only sizes, spacing and one step of transparency, no colours, so both
    themes are left alone.
    """
    st.markdown("""
        <style>
        [class*="st-key-calendar_task_"] button {
            padding: 0.15rem 0.35rem;
            min-height: 0;
            justify-content: flex-start;
            text-align: left;
        }
        /* The days before the deadline, one shade back, so a stretch of
           squares still reads as leading up to something. Not a colour:
           opacity is the one way to say "less" that works in both themes. */
        [class*="st-key-calendar_task_run_"] button p {
            opacity: 0.55;
        }
        [class*="st-key-calendar_task_"] button p {
            font-size: 0.72rem;
            line-height: 1.2;
            overflow-wrap: normal;
            word-break: normal;
            overflow: hidden;
            display: -webkit-box;
            -webkit-line-clamp: 2;
            line-clamp: 2;
            -webkit-box-orient: vertical;
        }
        </style>
    """, unsafe_allow_html=True)


def _calendar_body():
    """
    A month at a glance, with every task spread over the days it runs.

    A task with only a due date sits on that one day. One that carries a start
    date as well occupies every day from the start to the due date - the same
    stretch that puts it into Today's Tasks - with the last of them, the day
    it is wanted by, left the darker.

    The header and the toolbar are not drawn here - this is one of three tabs
    inside view_work(), which draws both once for all of them.
    """
    render_calendar_css()
    today = date.today()

    # Same session-state-mirroring reasoning as the today view's controls:
    # Streamlit discards a widget's own state while the widget is not drawn,
    # so without a plain key of our own, every trip to the edit form would
    # snap the calendar back to the current month - and editing a task is the
    # main thing this page is for.
    if 'calendar_month_value' not in st.session_state:
        st.session_state.calendar_month_value = (today.year, today.month)
    year, month = st.session_state.calendar_month_value

    col_back, col_label, col_forward, col_today = st.columns([1, 6, 1, 2])
    with col_back:
        if st.button("‹", key="calendar_prev_month", help=_("Previous month"),
                     use_container_width=True):
            st.session_state.calendar_month_value = shift_month(year, month, -1)
            st.rerun()
    with col_label:
        st.markdown("### %s %d" % (_month_names()[month - 1], year))
    with col_forward:
        if st.button("›", key="calendar_next_month", help=_("Next month"),
                     use_container_width=True):
            st.session_state.calendar_month_value = shift_month(year, month, 1)
            st.rerun()
    with col_today:
        # Without this, coming back from six months away means six clicks.
        if st.button(_("Today"), key="calendar_this_month",
                     use_container_width=True,
                     disabled=(year, month) == (today.year, today.month)):
            st.session_state.calendar_month_value = (today.year, today.month)
            st.rerun()

    # Only what is still outstanding. status_filter='open' leaves out closed
    # tasks but takes finished ones along, so those are dropped here: this
    # page is read to see what is still coming, and squares filled with work
    # already behind you crowd that out. It used to show them, marked with a
    # tick - see issue #610.
    tasks = [task
             for task in st.session_state.tracker.list_tasks(status_filter='open')
             if task.get('status') != 'done']

    for column, name in zip(st.columns(7), _weekday_abbreviations()):
        column.markdown("**%s**" % name)

    for week in month_grid(year, month, tasks):
        for column, day in zip(st.columns(7), week):
            with column:
                if day.date == today:
                    number = "**%d**" % day.date.day
                elif day.in_month:
                    number = str(day.date.day)
                else:
                    # Dimmed by opacity rather than a colour, so it stays
                    # readable in both the light and the dark theme.
                    number = ("<span style='opacity:.4'>%d</span>"
                              % day.date.day)
                st.markdown(number, unsafe_allow_html=True)

                for position, (task, is_due) in enumerate(day.tasks):
                    name = task['task_name']
                    # No tick for finished tasks any more: none reach this
                    # far, so the marker would be a branch that can never
                    # run. The project and the full name go in the tooltip -
                    # a square this narrow cuts the label off, and the name
                    # alone does not always say which task is meant. A task
                    # that runs across several days says so there too; there
                    # is no room for it on the button.
                    tooltip = "%s / %s" % (task['main_project_name'], name)
                    if task.get('start_date') and task.get('start_date') != task.get('due_date'):
                        tooltip += " (%s - %s)" % (task['start_date'], task['due_date'])
                    # The day it is wanted by is keyed apart from the days
                    # leading up to it, which is what lets the stylesheet
                    # keep the deadline the darker of the two.
                    if st.button(name,
                                 key="calendar_task_%s_%s_%d" % (
                                     "due" if is_due else "run",
                                     day.date.isoformat(), position),
                                 help=tooltip,
                                 use_container_width=True):
                        st.session_state.context['selected_main'] = task['main_project_name']
                        st.session_state.context['selected_task'] = name
                        st.session_state.context['selected_task_id'] = task.get('id')
                        st.session_state.context['return_to'] = 'calendar'
                        navigate_to('edit_task_form')


# Above how many tasks a list counts as long, when the settings say to
# collapse the project groups of a long list but give no number (issue #645),
# and the largest number they can give.
COLLAPSE_GROUPS_ABOVE = 20
COLLAPSE_GROUPS_ABOVE_MAX = 100000


def collapse_groups_setting(config):
    """
    Whether the project groups of a long list start collapsed, and above how
    many tasks a list is long, as config.json has them (issue #645).

    On when config.json leaves the setting out, or its switch (issue #649):
    a long list draws a row of widgets for every task in an open group, and
    at the large test size the today list took 0.8 s for each click with
    all groups open, 0.3 s with them closed. Anything given for the switch
    other than true is off - a configuration that says false keeps the
    groups open, and so does one that says something else. So does a
    setting that is not a dictionary, null included: only a setting left
    out is taken as on.

    A number that is not a whole number from 0 to COLLAPSE_GROUPS_ABOVE_MAX
    is taken as COLLAPSE_GROUPS_ABOVE - the settings' number field could not
    show it.

    :param config: The configuration dictionary.
    :return: (enabled, above).
    """
    if 'collapse_groups' not in config:
        return True, COLLAPSE_GROUPS_ABOVE
    setting = config['collapse_groups']
    if not isinstance(setting, dict):
        return False, COLLAPSE_GROUPS_ABOVE
    above = setting.get('above', COLLAPSE_GROUPS_ABOVE)
    if (isinstance(above, bool) or not isinstance(above, int)
            or not 0 <= above <= COLLAPSE_GROUPS_ABOVE_MAX):
        above = COLLAPSE_GROUPS_ABOVE
    return setting.get('enabled', True) is True, above


def _default_group_states(groups, current_work):
    """
    The state of each project group the user has not opened or closed
    (issue #645).

    Open, unless the settings say to collapse the groups of a long list and
    this one has more tasks than they allow. Then all start closed but the
    one that holds the running task, so that its row is still to be seen.

    A group takes it the first time it is drawn in a visit to its tab, see
    _group_visit(). For the rest of the visit it stays as it was drawn: a
    list that grows past the number, a change in the settings or the running
    task stopping shows at the next visit.

    :param groups: The tab's tasks, by project name.
    :param current_work: What get_current_work() answered, or None.
    :return: The state of each group, by project name.
    """
    enabled, above = collapse_groups_setting(config)
    if not enabled or sum(len(tasks) for tasks in groups.values()) <= above:
        return dict.fromkeys(groups, True)
    running = None
    if current_work:
        project = current_work['main_project_name']
        if any(task['task_name'] == current_work['task_name']
               for task in groups.get(project, ())):
            running = project
    return {name: name == running for name in groups}


def _note_screen(screen):
    """
    Counts the visits to the screens (issue #645).

    Called for every run with the screen it shows - for the working screen,
    the tab. The count goes up whenever that differs from the screen of the
    last run that showed one, so a trip to a form and back, or to another
    tab, starts a new visit. A run that st.rerun() ends before the screen is
    drawn still belongs to its visit.

    :param screen: The menu the run shows, or the working screen's tab.
    """
    if st.session_state.get('_screen') != screen:
        st.session_state._screen = screen
        st.session_state._screen_visits = st.session_state.get('_screen_visits', 0) + 1


def _group_visit(name, shown):
    """
    The project groups a tab has drawn in the current visit to it (issue
    #645), for _settle_group_states().

    A visit begins with a run that shows the tab after another screen or tab
    (see _note_screen()), and with a run in which the tab lists something
    else: another Planning filter, or Today with or without its done tasks.
    The tab calls this on every run, whether or not it draws any groups, so
    that a list without them - the Weekly overview, an empty one - counts
    as another list too. Those runs come from the toolbar, a form or the
    filter, never with a click on a group's row, so no row is lost to a
    group that takes its default there.

    :param name: Where the tab keeps the record in session state.
    :param shown: What the tab lists, as far as that can change while it is up.
    :return: The set of project names drawn so far, which the settle adds to.
    """
    visit = (st.session_state.get('_screen_visits'), shown)
    record = st.session_state.get(name)
    if record is None or record['visit'] != visit:
        record = {'visit': visit, 'drawn': set()}
        st.session_state[name] = record
    return record['drawn']


def _note_group_choice(choices_key, project, expander_key):
    """
    Notes the state the user gave a project group by clicking its header
    (issue #645).

    The expander's on_change: Streamlit calls it before the run that the
    click starts, and only for a click - not for the state that
    _settle_group_states() hands the expander through its key. From then on
    the group keeps that state, whatever its default.

    :param choices_key: Where the tab's dict of such states is in session state.
    :param project: The group's project name.
    :param expander_key: The key of the group's expander, which holds the
        state clicked.
    """
    state = st.session_state.get(expander_key)
    if state is not None:
        st.session_state.setdefault(choices_key, {})[project] = state


def _settle_group_states(group_names, key_prefix, mirror, choices, defaults, drawn):
    """
    The open or closed state of every project group in a tab, handed back
    to each group's expander through its key before any group is drawn
    (issue #644).

    A group the user opened or closed has the state they gave it. Any other
    group has its default the first time it is drawn in a visit to the tab,
    and after that the state it was drawn with: its expander's own, under
    the key, or the mirror's once Streamlit has dropped the key - 1.55 does
    after a run that st.rerun() ended before the groups were reached, as the
    toolbar's Stop does. A default that changes during the visit is left for
    the next one (issue #645): a group that closed under the user's hand
    would take the click on one of its rows with it, since a closed group's
    rows are not built.

    The state goes back to the expander through the key, not
    as expanded=: that argument is part of the element's identity, so a
    group given its own state that way was drawn as a different element in
    the run after each click on its header. The next click on that header
    went to the element that was gone and was lost, unless some other run
    had come in between - and on these tabs nothing reruns by itself, so
    that was every second click, however long the user waited.

    All groups before any is drawn, because a row can end the run with
    st.rerun() before the groups below it are reached. Streamlit 1.55 then
    drops the click that opened one of those as stale, and with only an open
    group's rows built, the group would stay open in the browser with nothing
    in it. Noted in the choices before the run, the click outlasts that run,
    and the run the row's st.rerun() starts draws the group the way it was
    clicked.

    :param group_names: The groups' project names, in any iterable.
    :param key_prefix: What each group's expander key starts with.
    :param mirror: The tab's dict of the states its groups were last drawn
        with, by project name.
    :param choices: The states the user gave groups, by project name, see
        _note_group_choice().
    :param defaults: Each group's state for when the user gave it none, from
        _default_group_states().
    :param drawn: The groups drawn in this visit, from _group_visit().
    :return: The state of each group, by project name.
    """
    states = {}
    for name in group_names:
        key = key_prefix + name
        if name in choices:
            states[name] = choices[name]
        elif name in drawn:
            states[name] = st.session_state.get(key, mirror.get(name, defaults[name]))
        else:
            states[name] = defaults[name]
        st.session_state[key] = states[name]
        drawn.add(name)
    return states


# How many task rows a long list draws at first, and adds with each "Show
# more", when the settings give no number (issue #646), and the largest
# number they can give.
LIST_ROWS = 50
LIST_ROWS_MAX = 100000


def list_rows_setting(config):
    """
    How many task rows a long list draws at first, and adds with each "Show
    more", as config.json has it (issue #646).

    A number that is not a whole number from 1 to LIST_ROWS_MAX is taken as
    LIST_ROWS - the settings' number field could not show it.

    :param config: The configuration dictionary.
    :return: The number of rows.
    """
    rows = config.get('list_rows', LIST_ROWS)
    if (isinstance(rows, bool) or not isinstance(rows, int)
            or not 1 <= rows <= LIST_ROWS_MAX):
        return LIST_ROWS
    return rows


def _rows_to_draw(name, shown):
    """
    How many task rows a list draws in this run (issue #646): the number
    from the settings, and as many again for each "Show more" pressed.

    Back to the settings' number with every visit to the screen, as
    _group_visit() counts them, and whenever the screen lists something
    else: another Planning filter, or another number of weeks.

    :param name: Where the list keeps the count in session state.
    :param shown: What the list holds, as far as that can change while it is up.
    :return: The number of rows.
    """
    visit = (st.session_state.get('_screen_visits'), shown)
    record = st.session_state.get(name)
    if record is None or record['visit'] != visit:
        record = {'visit': visit, 'rows': list_rows_setting(config)}
        st.session_state[name] = record
    return record['rows']


def _show_more(name):
    """The "Show more" button's on_click: the next rows, in the run it starts."""
    record = st.session_state.get(name)
    if record is not None:
        record['rows'] += list_rows_setting(config)


def render_show_more(name, shown, total):
    """
    Under a list that was cut short (issue #646): how many of its tasks are
    shown, and the button that shows the next ones. Nothing under a list
    that is shown whole.

    :param name: Where the list keeps its count, see _rows_to_draw().
    :param shown: How many of its tasks the list shows.
    :param total: How many it holds.
    """
    if shown >= total:
        return
    st.caption(_("{shown} of {total} tasks shown").format(shown=shown, total=total))
    st.button(_("Show more"), key=name + "_more", on_click=_show_more, args=(name,),
              use_container_width=True)


def _shown_priority(task):
    """
    A task's priority as the lists show it: a whole number from 0 to 9, as
    the edit form takes it. A writer that does not check may have stored
    something else, or None - which broke every list it was in (issue #651).
    """
    return _whole(task.get('priority'), 0, 0, 9)


def _priority_mark(task):
    """The 🔺 after a task's name in the lists, or nothing for priority 0."""
    priority = _shown_priority(task)
    return f" 🔺{priority}" if priority > 0 else ""


def _row_key(task, t_idx, taken):
    """
    What tells the keys of one task row's buttons from every other row's
    (issue #677). A button's key is what it does, "start_today_task_" say -
    the stylesheet finds the buttons by that - and then this.

    The names do not do it alone: project 'a' with task 'b_c' and 'a_b' with
    task 'c' are both a_b_c, and a project can hold two tasks of one name.
    Nor does the row's position, which every project group and every day of
    the Weekly overview counts from 0. The task's id does, unless the file
    holds one twice, which nothing repairs. So a key that this list has
    already is made another one: two buttons with one key in one run are an
    error that takes the rest of the page with it, in every run from then on.

    :param task: The row's task, as list_tasks() returns it.
    :param t_idx: The row's position in its project group or its day.
    :param taken: The set of what this returned for the rows drawn before in
                  this run, to which this one is added.
    :return: The end of the row's keys.
    """
    key = f"{task['main_project_name']}_{task['task_name']}_{task.get('id')}_{t_idx}"
    while key in taken:
        key += "_again"
    taken.add(key)
    return key


def _today_priority_key(task, t_idx):
    """
    The key of a today-view row's priority field.

    The project name's length comes first, so that no other project and
    task name can add up to the same key where they meet at an
    underscore: 'a' with task 'b_c' and 'a_b' with task 'c' would both be
    a_b_c without it, and two fields with one key in one run are an error
    that takes the whole list with it.
    """
    project = task['main_project_name']
    return f"today_priority_{len(project)}_{project}_{task['task_name']}_{t_idx}"


def _today_priority_cb(widget_key, project, task_name, task_id):
    """
    Stores what the user set in a today-view row's priority field, as the
    field's on_change callback (issue #651).

    The field used to be compared with the stored priority on every run, and
    whatever differed was saved. But a keyed number_input ignores value=
    once it exists, so a priority changed elsewhere - by the MCP, REST or
    SOAP server, or another machine through sync - left the field holding
    the old one, and the next run saved that back and sent it on as a
    change. Now the field is seeded with follow_stored_value(), and only a
    change the user made is stored: Streamlit calls this only for a value
    the browser sends that differs from what the field last held. One case
    is left, and it is narrow: a browser that has not yet drawn the run in
    which a change from elsewhere arrived still holds the old value, and a
    click in those few milliseconds sends it along. Telling that apart from
    a user who sets the old value again on purpose - undoing the change
    with the - button - is not possible here, and swallowing the second
    would be worse than the first.

    Streamlit calls it before the run, with what the field was registered
    with in the run that drew it. So a value that arrives in the run that
    closes its group, whose fields that run does not build, is stored all
    the same (issue #644), and so is one whose row has moved since.

    Only the priority, and the task by its id: what the row was drawn with
    may be out of date by now, and update_task() reads the file again
    under the lock. The user's value wins over one that came from elsewhere
    in the same moment - it is the one somebody just chose, open group or
    closing one. A task moved to another project or deleted since is not
    found, and nothing is stored; nor is anything when the file cannot be
    written, which is reported as for the row's buttons.

    Whatever happened, the field is seeded again from the document at the
    next run: after a failure it goes back to the stored priority rather
    than show a value that is not saved, and after a save its key may by
    then be another task's - two tasks of one name in one project that
    swap places as the list is sorted by priority - which must not show
    this one's value.

    :param widget_key: The field's key, from _today_priority_key().
    :param project: The task's project when the row was drawn.
    :param task_name: The task's name when the row was drawn.
    :param task_id: The task's id, which survives a rename.
    """
    value = st.session_state.get(widget_key)
    if value is None:
        return
    try:
        st.session_state.tracker.update_task(
            project, task_name, priority=int(value), task_id=task_id)
    except (LockTimeout, OSError) as error:
        _report_unsaved(error)
    # Forgotten, so that follow_stored_value() seeds the field anew.
    st.session_state.pop(widget_key + '__seen', None)


def _today_tasks_body():
    """
    Everything marked for today, plus the current work session and the Exit
    button - this is the app's home, so those live here.

    The header and the toolbar are not drawn here - this is one of three
    tabs inside view_work(), which draws both once for all of them.
    """

    # The sweep waits for an earlier redraw of this session still writing,
    # as reload_data() does (issue #640). It is housekeeping that the next
    # redraw repeats, so one that cannot run now is no reason to fail this one.
    try:
        st.session_state.tracker.cleanup_overdue_today_tasks()
    except LockTimeout:
        pass
    current_work = st.session_state.tracker.get_current_work()

    # The tasks explicitly marked as 'today' (⭐). Read up here, before the
    # list further down needs them, because the progress bar under the
    # active-work box is drawn from the same set - asking twice would let the
    # bar and the list it sits above disagree about what today holds.
    # status_filter='open' takes finished tasks along too (it excludes only
    # closed ones), which is what both of them want: a day's work is not
    # measured against only the part of it still outstanding.
    all_open = st.session_state.tracker.list_tasks(status_filter='open')
    today_tasks_all = [t for t in all_open if t.get('today')]

    task_details = {}
    is_done = False
    if current_work:
        all_tasks = st.session_state.tracker.list_tasks(main_project_name=current_work['main_project_name'], status_filter='all')
        # By its id: a project can hold another task of the same name - one
        # moved there from the edit form, say (issue #674) - and the buttons
        # below would act on that one.
        task_details = next((t for t in all_tasks if t.get('id') == current_work.get('id')), None) \
            or next((t for t in all_tasks if t['task_name'] == current_work['task_name']), {})
        is_done = task_details.get('status') == 'done'

    # Weighted 11 rather than 10 so the three buttons sit at the spacing of
    # the three on every task row below.
    #
    # Matching that spacing is not just a matter of using the same weights.
    # Streamlit gives each column `flex: 1 1 calc(share% - 16px)` and the
    # buttons are a fixed 40px, so the gap between two of them works out as
    # `16 + (row width / total weight - 12 - 40)`. The task rows use
    # [7, 3, 1, 1, 1], the same 1/13 share - but they are drawn inside an
    # expander, whose padding makes their row about 34px narrower, and a
    # share of a narrower row is a narrower column. Dividing by 14 here
    # instead of 13 takes that difference back out: measured, it brings the
    # gap from 18px to within half a pixel of the task rows' 15.
    col_info, col_done, col_edit, col_show = st.columns([11, 1, 1, 1])
    with col_info:
        if current_work:
            display_name = f"{current_work['task_name']} (done)" if is_done else current_work['task_name']
            st.info(f"**{_('Current Active Work')}:** {display_name} ({current_work['main_project_name']})")
        else:
            st.info(_("No active work session."))

        # How much of today is behind you. Just the bar, no figure: the list
        # below already names every task and marks the finished ones, so a
        # number here would only repeat it. Drawn inside this column so it
        # lines up with the box above rather than running on under the
        # buttons beside it. Nothing at all on a day with no tasks - see
        # completion_ratio().
        done_ratio = completion_ratio(today_tasks_all)
        if done_ratio is not None:
            done, total = completion_counts(today_tasks_all)
            render_progress_css()
            with st.container(key="today_progress"):
                st.progress(done_ratio)
                # The figures live in a tooltip rather than beside the bar.
                # st.progress has no help= of its own and its text= prints
                # above the bar, so the tooltip is borrowed from an empty
                # markdown and stretched over the bar by render_progress_css()
                # - which keeps Streamlit's own tooltip, the same one every
                # button in this app uses, instead of inventing another.
                st.markdown("", help=_("{done} of {total} tasks done").format(
                    done=done, total=total))

    # As on the task rows below, callbacks (issue #648). Without a running
    # session the first two are disabled, and there is nothing to act on.
    current_project = current_work['main_project_name'] if current_work else None
    current_name = current_work['task_name'] if current_work else None
    with col_done:
        st.button("✓", help=_("Done"), disabled=not current_work or is_done, key="main_done_button",
                  on_click=_mark_done_cb, args=(current_project, current_name, task_details.get('id')))

    with col_edit:
        st.button("✎", help=_("Edit current task"), disabled=not current_work, key="main_edit_button",
                  on_click=nav_cb, args=('edit_task_form',),
                  kwargs={'selected_main': current_project,
                          'selected_task': current_name,
                          'selected_task_id': task_details.get('id'),
                          'return_to': 'today_view'})

    with col_show:
        # Moved here from the toolbar. Deliberately not disabled without a
        # running session, as it was not in the toolbar either: what it opens
        # says there is none, which is an answer to the question.
        st.button("i", help=_("Show current work"), key="main_info_button",
                  on_click=nav_cb, args=('show_current_work',), kwargs={'return_to': 'today_view'})

    with st.container(key="today_view_work_divider"):
        st.divider()

    # A widget's own session-state entry (keyed via `key=`) is cleared by
    # Streamlit whenever the widget isn't instantiated during a script run
    # (e.g. while the edit-task form is showing) - so a control appears to
    # "forget" its setting on returning to this view. Persisting the value in
    # a plain, non-widget-bound key survives that gap for the rest of the
    # session, while still starting fresh on the next app start.
    col_show_only_open, col_task_order = st.columns(2)
    with col_show_only_open:
        if "today_show_only_open_value" not in st.session_state:
            st.session_state.today_show_only_open_value = False
        show_only_open = st.checkbox(
            _("Show only open tasks"),
            value=st.session_state.today_show_only_open_value,
            key="today_show_only_open",
        )
        st.session_state.today_show_only_open_value = show_only_open

    with col_task_order:
        # Same session-state-mirroring reasoning as today_show_only_open_value
        # above: a plain widget key would forget its value across a trip to
        # the edit-task form and back.
        #
        # What is mirrored is the order's own name, not the label shown for
        # it. The labels are translated, so storing one would tie the
        # remembered choice to the language it was made in.
        order_labels = {
            TASK_ORDER_NONE: _("None"),
            TASK_ORDER_PRIORITY: _("By priority"),
            TASK_ORDER_ALPHABETICAL: _("Alphabetically"),
        }
        if st.session_state.get("today_task_order_value") not in TASK_ORDERS:
            st.session_state.today_task_order_value = TASK_ORDER_NONE
        task_order = st.selectbox(
            _("Sort tasks"),
            TASK_ORDERS,
            index=TASK_ORDERS.index(st.session_state.today_task_order_value),
            format_func=lambda order: order_labels[order],
            key="today_task_order",
        )
        st.session_state.today_task_order_value = task_order

    today_tasks = [t for t in today_tasks_all if t.get('status') != 'done'] if show_only_open else today_tasks_all
    # Noted on every run, not only on those that draw project groups, as in
    # _task_planning_body(): only the open tasks, shown in between with none
    # of them left, are a list of its own too (issue #645).
    groups_drawn = _group_visit("today_view_group_visit", show_only_open)

    if today_tasks:
        # Group tasks by main project for better organization
        today_tasks_grouped = {}
        for task in today_tasks:
            main_proj = task['main_project_name']
            if main_proj not in today_tasks_grouped:
                today_tasks_grouped[main_proj] = []
            today_tasks_grouped[main_proj].append(task)

        if task_order != TASK_ORDER_NONE:
            # Sorted within each project group rather than flattened across
            # all of them, so the existing per-project grouping/expanders
            # stay intact.
            for main_proj, tasks_in_group in today_tasks_grouped.items():
                today_tasks_grouped[main_proj] = sort_tasks(tasks_in_group, task_order)

        # Each project's tasks are shown inside a collapsible expander so
        # projects with many tasks don't crowd out the rest of the list.
        # An on_change other than the default, "ignore", is required for
        # st.expander to track its state in st.session_state[key] at all
        # ("ignore" makes it a purely client-side toggle Python never learns
        # about). The callback given here notes the state the user clicked
        # (issue #645), which the group keeps from then on; the others take
        # their default at the start of each visit. The state each group was
        # drawn with is mirrored into a plain session-state dict, for when
        # Streamlit drops an expander's key in the middle of a visit. How the state is handed back to the
        # expander, and why for all groups before any is drawn, is explained
        # in _settle_group_states() (issues #644 and #645).
        if "today_view_expanded_projects" not in st.session_state:
            st.session_state.today_view_expanded_projects = {}
        if "today_view_group_choices" not in st.session_state:
            st.session_state.today_view_group_choices = {}
        expander_prefix = "today_expander_"
        group_states = _settle_group_states(
            today_tasks_grouped, expander_prefix, st.session_state.today_view_expanded_projects,
            st.session_state.today_view_group_choices,
            _default_group_states(today_tasks_grouped, current_work),
            groups_drawn)
        row_keys = set()    # for all groups together, see _row_key()
        for main_proj_name, sub_tasks in today_tasks_grouped.items(): # Grouped by main project
            expander_key = expander_prefix + main_proj_name
            is_expanded = group_states[main_proj_name]
            with st.expander(f"{main_proj_name} ({len(sub_tasks)})", expanded=True, key=expander_key,
                             on_change=_note_group_choice,
                             args=("today_view_group_choices", main_proj_name, expander_key)):
                # The mirror is updated in a `finally` because the run can
                # end inside this group: a newer click that interrupts the
                # run while it is still drawing the rows raises to unwind
                # the script. (The row's widgets have callbacks - the
                # buttons since issue #648, the priority since #651 - and
                # end no run themselves.) It has to hold the state each
                # group was drawn with all the same, for
                # _settle_group_states(), which falls back to it when
                # Streamlit drops this expander's key later in the visit. A
                # state the user clicked does not depend on it - that is in
                # today_view_group_choices before the run (issue #645).
                try:
                    # The rows of a closed group are not built at all. The
                    # expander would only hide them - every widget, some 94
                    # nodes in the page and one to three milliseconds of the
                    # run for each task at the large test size (issue #644).
                    # Opening the group is a run of its own - a widget with
                    # an on_change callback starts one - and that run draws
                    # them.
                    drawn = sub_tasks if is_expanded else ()
                    for t_idx, task in enumerate(drawn): # Iterate through tasks in the group
                        row_key = _row_key(task, t_idx, row_keys)
                        col_task, col_priority, col_start_btn, col_edit_btn, col_done_btn = st.columns([7, 3, 1, 1, 1])
                        with col_task:
                            name = task['task_name']
                            status = task.get('status')
                            is_done = status == 'done'
                            is_active = _is_running(current_work, task)
                            display_name = f"{name} (done)" if is_done else name
                            if is_active: display_name = f"**{display_name}**"
                            due_info = f" ({_('Due')}: {task['due_date']})" if task.get('due_date') else ""
                            recurring_info = " ↻" if task.get('recurring') else ""
                            priority_info = _priority_mark(task)
                            marker = task_marker(is_active, is_done)
                            st.markdown(f"{marker}{display_name}{due_info}{recurring_info}{priority_info}")
                        with col_priority:
                            # Seeded from the document rather than given
                            # value=, which a keyed field ignores once it
                            # exists, and stored only when the user changes
                            # it (issue #651). Clamped as the edit form
                            # does: a writer that does not check could have
                            # stored something outside 0-9, or nothing.
                            priority_key = _today_priority_key(task, t_idx)
                            follow_stored_value(priority_key, _shown_priority(task))
                            st.number_input(
                                _("Priority"), min_value=0, max_value=9, step=1,
                                key=priority_key,
                                label_visibility="collapsed",
                                on_change=_today_priority_cb,
                                args=(priority_key, task['main_project_name'],
                                      task['task_name'], task.get('id')),
                            )
                        # Callbacks, so that a click costs one run rather
                        # than two (issue #648).
                        with col_start_btn:
                            st.button("▶", key=f"start_today_task_{row_key}",
                                      disabled=is_active or status == 'done',
                                      on_click=_start_work_cb, args=(task['main_project_name'], task.get('id')))
                        with col_edit_btn:
                            st.button("✎", key=f"edit_today_task_{row_key}",
                                      on_click=nav_cb, args=('edit_task_form',),
                                      kwargs={'selected_main': task['main_project_name'],
                                              'selected_task': task['task_name'],
                                              'selected_task_id': task.get('id'),
                                              'return_to': 'today_view'})
                        with col_done_btn:
                            st.button("✓", key=f"done_today_task_{row_key}",
                                      disabled=is_done, on_click=_mark_done_cb,
                                      args=(task['main_project_name'], task['task_name'], task.get('id')))
                finally:
                    # .get, because this runs while an exception may already
                    # be on its way out - the one a newer click's rerun
                    # raises, which is expected here. A KeyError raised in
                    # a finally replaces that exception with itself, so
                    # bookkeeping that failed would be reported instead of
                    # what actually happened. Keeping the value we drew with is right in
                    # either case: the widget did not report a new one.
                    st.session_state.today_view_expanded_projects[main_proj_name] = (
                        st.session_state.get(expander_key, is_expanded))
    elif show_only_open and today_tasks_all:
        st.info(_("No open tasks for today."))
    else:
        st.info(_("No tasks for today."))

    st.divider()

    if st.button(_("Exit"), use_container_width=True):
        os._exit(0)

def view_email_assignment():
    """
    Renders the view to assign tasks fetched from emails to active projects.
    """
    render_header(_("E-Mail Task Assignment"))

    if 'confirm_delete_email_task_id' not in st.session_state:
        st.session_state.confirm_delete_email_task_id = None

    # Drawn on the first run only - the spinner and what the fetch found -
    # and so in a container that is there on every run: the mails below
    # would otherwise all be drawn as new ones on the next, their notes with
    # them, the caret and what was typed in them lost (issue #683).
    with st.container():
        if 'email_fetched' not in st.session_state:
            with st.spinner(_("Fetching emails...")):
                count, error = st.session_state.tracker.fetch_emails_to_tasks()
                if error:
                    st.error(_("Error fetching emails: {error}").format(error=error))
                else:
                    if count > 0:
                        st.success(_("{count} new tasks created from emails.").format(count=count))
                    else:
                        st.info(_("No new emails found."))

            # Tasks imported before this due date was tracked (or simply left
            # unassigned since an earlier day) should show today's date again
            # whenever this view is opened, instead of a stale or missing one.
            today_str = datetime.now().date().isoformat()
            for task in st.session_state.tracker.list_tasks(main_project_name="hide", status_filter='open'):
                if not task.get('due_date') or task['due_date'] < today_str:
                    st.session_state.tracker.update_task(
                        "hide", task['task_name'], due_date=today_str, task_id=task.get('id')
                    )

            st.session_state.email_fetched = True

    hidden_tasks = st.session_state.tracker.list_tasks(main_project_name="hide", status_filter='open')

    # Remember how many tasks there were when this view was opened, so the
    # progress bar below has a stable total to measure against even as
    # tasks are assigned or deleted (which shrinks hidden_tasks itself).
    # It can also grow: mails fetched through the MCP server, or arriving from
    # the other machine, land here while the view is open, and measured
    # against the old total they made the bar's value negative - which
    # st.progress refuses, on every redraw, until Back was pressed.
    st.session_state.email_task_total = max(
        st.session_state.get('email_task_total', 0), len(hidden_tasks))

    total_tasks = st.session_state.email_task_total
    remaining_tasks = len(hidden_tasks)
    if total_tasks > 0:
        st.markdown(f"**{_('{remaining} of {total} emails still to process').format(remaining=remaining_tasks, total=total_tasks)}**")
        st.progress((total_tasks - remaining_tasks) / total_tasks)

    saved = False
    if not hidden_tasks:
        st.info(_("No unassigned email tasks available."))
    else:
        active_projects = st.session_state.tracker.list_main_projects(status_filter='open')
        project_names = [""] + [p['main_project_name'] for p in active_projects]

        for i, task in enumerate(hidden_tasks):
            if i > 0:
                st.divider()
            col_name, col_move, col_del_btn_placeholder = st.columns([10, 5, 1])
            with col_name:
                st.write(f"**{task['task_name']}**")
            with col_move:
                selected_proj = st.selectbox(_("Assign Project"), options=project_names, key=f"move_email_{task['id']}", label_visibility="collapsed")
                if selected_proj:
                    success, msg = st.session_state.tracker.move_task("hide", task['task_name'], selected_proj, task_id=task['id'])
                    if success:
                        st.session_state.confirm_delete_email_task_id = None # Clear any pending delete
                        st.rerun()
                    else:
                        st.error(msg)
            
            # Confirmation logic for deletion (outside expander for clarity)
            if st.session_state.confirm_delete_email_task_id == task['id']:
                st.warning(_("Are you sure you want to delete this task?"))
                col_yes, col_no = st.columns(2)
                with col_yes:
                    if st.button(_("Yes, delete"), key=f"confirm_del_yes_{task['id']}", use_container_width=True):
                        if st.session_state.tracker.delete_task("hide", task['task_name'], task_id=task['id']):
                            st.session_state.confirm_delete_email_task_id = None
                            st.rerun()
                with col_no:
                    if st.button(_("No, cancel"), key=f"confirm_del_no_{task['id']}", use_container_width=True):
                        st.session_state.confirm_delete_email_task_id = None
                        st.rerun()
            else:
                # Placeholder for delete button if no confirmation is pending
                with col_del_btn_placeholder:
                    # 'use_container_width' ensures the button fills the column, centering the icon
                    if st.button("⌫", key=f"del_email_{task['id']}", help=_("Delete"), use_container_width=True):
                        st.session_state.confirm_delete_email_task_id = task['id']
                        st.rerun()

            with st.expander(_("Edit Details"), expanded=True):
                # Current values for pre-filling
                current_due_date_str = task.get('due_date')
                current_due_date_obj = datetime.fromisoformat(current_due_date_str).date() if current_due_date_str else None
                current_today_flag = task.get('today', False)
                current_task_name = task.get('task_name', '')
                current_note = task.get('note', '')

                # Every field below follows what is on disk rather than being
                # handed it as a starting value - see follow_stored_value()
                # for why the difference is the whole bug. None of them may
                # carry `value=` any more: it would be ignored on every redraw
                # but the first, which is exactly the trap.
                name_key = f"email_task_name_{task['id']}"
                date_key = f"email_task_due_date_{task['id']}"
                today_key = f"email_task_today_{task['id']}"
                note_key = f"email_task_note_{task['id']}"

                # An emptied name is not an edit: a task has to be called
                # something, and update_task() keeps the old name when given
                # none. Saved as one all the same, it left the field still
                # differing from the document, so the form saved again, and
                # again, for as long as the field stayed empty. The field is
                # put back instead.
                if not str(st.session_state.get(name_key, current_task_name)).strip():
                    st.session_state.pop(name_key + '__seen', None)
                follow_stored_value(name_key, current_task_name)
                new_task_name = st.text_input(_("Task Name"), key=name_key)

                # A task with no due date shows an empty field. It used to
                # show today's, which made the clear button below pointless:
                # the date it had just removed came straight back as today's
                # and was saved again. Opening this view still gives every
                # task without a date today's (see above), so the only task
                # that shows an empty field here is one somebody cleared.
                follow_stored_value(date_key, current_due_date_obj)

                col_date, col_clear_date, col_today = st.columns([5, 1, 2])
                with col_date:
                    new_due_date = st.date_input(
                        _("Due Date"),
                        format="YYYY-MM-DD",
                        key=date_key,
                    )
                with col_clear_date:
                    st.markdown("<div style='padding-top: 28px;'></div>", unsafe_allow_html=True)
                    # Emptying the field is an edit like any other: the
                    # widget is cleared and the save below sees it differ
                    # from the stored date. See clear_widget() for why in a
                    # callback.
                    st.button("×", key=f"clear_email_due_date_{task['id']}", use_container_width=True,
                              help=_("Clear"), on_click=clear_widget, args=(date_key,))
                with col_today:
                    st.markdown("<div style='padding-top: 28px;'></div>", unsafe_allow_html=True)
                    follow_stored_value(today_key, current_today_flag)
                    new_today_flag = st.checkbox(_("Today"), key=today_key)

                follow_stored_value(note_key, current_note)
                new_note = st.text_area(_("Notes (Markdown)"), key=note_key, height=150)

                # No explicit "Save" button: as soon as a field differs from
                # what is stored, it is persisted right away. That only means
                # "somebody edited it" because the widgets above are kept in
                # step with the document - without that, a value changed
                # anywhere else reads as an edit here and is put back.
                final_due_date = new_due_date.isoformat() if new_due_date else None
                if (new_task_name != current_task_name
                        or final_due_date != current_due_date_str
                        or new_today_flag != current_today_flag
                        or new_note != current_note):
                    if st.session_state.tracker.update_task(
                        "hide",
                        task['task_name'],
                        new_task_name=new_task_name,
                        due_date=final_due_date,
                        today=new_today_flag,
                        note=new_note,
                        task_id=task['id'],
                        # This form always shows the whole task, so an empty
                        # date field means the user cleared it - not that they
                        # left the current one alone (which is what an omitted
                        # due_date means to update_task).
                        clear_due_date=final_due_date is None,
                    ):
                        set_feedback(_("Task details updated successfully."))
                        # Nothing to clear here any more. The separate mirror
                        # of the date is gone, and the widgets pick the saved
                        # values up by themselves on the next redraw - after
                        # the last mail: see below.
                        saved = True
                    else:
                        st.error(_("Error updating task details."))
                # What went wrong with a picture pasted into this note, under
                # it.
                render_picture_problems(note_key)

    # Drawn again once every mail changed has been saved, not after the first:
    # two notes may be handed over in one run - a picture pasted into one
    # while the other has typing, which goes along (see commitNotes() in
    # tt/markdown_editor.py). Broken off before the second mail is drawn,
    # the run ends Streamlit's hold on that mail's fields (in 1.55; 1.68
    # keeps them), and the redraw takes its note from the file again: the
    # typing gone, or the reference to the picture.
    if saved:
        st.rerun()

    # One call for the whole list: every imported email has a notes field of
    # its own, and they are all on the page at once.
    if hidden_tasks:
        render_markdown_editor(*[f"email_task_note_{task['id']}"
                                 for task in hidden_tasks], under_each=True)

    st.button(_("Back"), use_container_width=True, key="email_assignment_back",
              on_click=_leave_email_cb, args=(st.session_state.context.get('return_to', 'today_view'),))

def view_project_management():
    """
    Renders the project management submenu view.
    """
    render_header(_("Project Management"))
    
    if st.button(_("Main Project Management"), use_container_width=True):
        navigate_to('main_project_mgmt')
    if st.button(_("Task Management"), use_container_width=True):
        navigate_to('task_mgmt')
    
    st.divider()
    
    st.button(_("Back"), use_container_width=True, key="project_management_back",
              on_click=nav_cb, args=('today_view',))

def view_main_project_mgmt():
    """
    Renders the main project management submenu view.
    """
    render_header(_("Project Management"))
    
    if st.button(_("Add Project"), use_container_width=True, key="mgmt_add_proj"):
        st.session_state.context['return_to'] = 'main_project_mgmt'
        navigate_to('add_main_project')
    if st.button(_("List Projects"), use_container_width=True, key="mgmt_list_proj"):
        st.session_state.context['return_to'] = 'main_project_mgmt'
        navigate_to('list_main_projects')
    if st.button(_("Rename Project"), use_container_width=True, key="mgmt_rename_proj"):
        st.session_state.context['return_to'] = 'main_project_mgmt'
        navigate_to('rename_main_project')
    if st.button(_("Close Project"), use_container_width=True, key="mgmt_close_proj"):
        st.session_state.context['return_to'] = 'main_project_mgmt'
        navigate_to('close_main_project')
    if st.button(_("Re-open Project"), use_container_width=True, key="mgmt_reopen_proj"):
        st.session_state.context['return_to'] = 'main_project_mgmt'
        navigate_to('reopen_main_project')
    if st.button(_("Delete Project"), use_container_width=True, key="mgmt_del_proj"):
        st.session_state.context['return_to'] = 'main_project_mgmt'
        navigate_to('delete_main_project')
    if st.button(_("List Inactive Projects"), use_container_width=True, key="mgmt_list_inact_proj"):
        st.session_state.context['return_to'] = 'main_project_mgmt'
        navigate_to('list_inactive_main')
    if st.button(_("Demote Project to Task"), use_container_width=True, key="mgmt_demote_proj"):
        st.session_state.context['return_to'] = 'main_project_mgmt'
        navigate_to('demote_main_project')
    if st.button(_("List Completed Projects"), use_container_width=True, key="mgmt_list_comp_proj"):
        st.session_state.context['return_to'] = 'main_project_mgmt'
        navigate_to('list_completed_main')
    
    st.divider()
    
    st.button(_("Back"), use_container_width=True, key="mgmt_back_proj",
              on_click=nav_cb, args=('project_management',))

def view_task_mgmt():
    """
    Renders the task management submenu view.
    """
    render_header(_("Task Management"))
    
    if st.button(_("Add Task"), use_container_width=True, key="t_mgmt_add"):
        st.session_state.context['return_to'] = 'task_mgmt'
        navigate_to('add_task')
    if st.button(_("List Tasks"), use_container_width=True, key="t_mgmt_list"):
        st.session_state.context['return_to'] = 'task_mgmt'
        navigate_to('list_tasks')
    if st.button(_("Rename Task"), use_container_width=True, key="t_mgmt_rename"):
        st.session_state.context['return_to'] = 'task_mgmt'
        navigate_to('rename_task')
    if st.button(_("Close Task"), use_container_width=True, key="t_mgmt_close"):
        st.session_state.context['return_to'] = 'task_mgmt'
        navigate_to('close_task')
    if st.button(_("Re-open Task"), use_container_width=True, key="t_mgmt_reopen"):
        st.session_state.context['return_to'] = 'task_mgmt'
        navigate_to('reopen_task')
    if st.button(_("Delete Task"), use_container_width=True, key="t_mgmt_del"):
        st.session_state.context['return_to'] = 'task_mgmt'
        navigate_to('delete_task')
    if st.button(_("Move Task"), use_container_width=True, key="t_mgmt_move"):
        st.session_state.context['return_to'] = 'task_mgmt'
        navigate_to('move_task')
    if st.button(_("List Inactive Tasks"), use_container_width=True, key="t_mgmt_list_inact"):
        st.session_state.context['return_to'] = 'task_mgmt'
        navigate_to('list_inactive_tasks')
    if st.button(_("List All Closed Tasks"), use_container_width=True, key="t_mgmt_list_closed"):
        st.session_state.context['return_to'] = 'task_mgmt'
        navigate_to('list_closed_tasks')
    if st.button(_("Edit Task"), use_container_width=True, key="task_mgmt_edit_task"):
        st.session_state.context['return_to'] = 'task_mgmt'
        navigate_to('edit_task')
    if st.button(_("Delete All Closed Tasks"), use_container_width=True, key="t_mgmt_del_all"):
        st.session_state.context['return_to'] = 'task_mgmt'
        navigate_to('delete_all_closed_tasks')
    if st.button(_("Promote Task to Project"), use_container_width=True, key="t_mgmt_promote"):
        st.session_state.context['return_to'] = 'task_mgmt'
        navigate_to('promote_task_to_project')
    
    st.divider()
    
    st.button(_("Back"), use_container_width=True, key="t_mgmt_back",
              on_click=nav_cb, args=('project_management',))

def view_reporting():
    """
    Renders the reporting submenu view.
    """
    render_header(_("Reporting"))
    tt = st.session_state.tracker
    
    if st.button(_("Daily Report (Today)"), use_container_width=True):
        report = tt.generate_daily_report()
        st.session_state.context['return_to'] = 'reporting'
        st.session_state.context['report'] = report
        navigate_to('view_report')
    if st.button(_("Daily Report (Specific Day)"), use_container_width=True):
        st.session_state.context['return_to'] = 'reporting'
        navigate_to('report_specific_day')
    if st.button(_("Date Range Report"), use_container_width=True):
        st.session_state.context['return_to'] = 'reporting'
        navigate_to('report_date_range')
    if st.button(_("Detailed Task Report"), use_container_width=True):
        st.session_state.context['return_to'] = 'reporting'
        navigate_to('report_detailed_task')
    if st.button(_("Detailed Project Report"), use_container_width=True):
        st.session_state.context['return_to'] = 'reporting'
        navigate_to('report_detailed_main')
    if st.button(_("Detailed Daily Report"), use_container_width=True):
        st.session_state.context['return_to'] = 'reporting'
        navigate_to('report_detailed_daily')
    
    st.divider()
    
    st.button(_("Back"), use_container_width=True, key="reporting_back",
              on_click=nav_cb, args=('today_view',))

def view_settings():
    """
    Renders every application setting as a collapsible section in one view
    (see _settings_section for the expand/collapse persistence pattern).
    Each section reads and writes config.json independently via the shared
    `config` dict read once below - safe because only one section's form can
    actually be submitted per script rerun.

    No section while config.json cannot be read. Each would show the defaults
    as if they were what is set, and none could be saved; the header says what
    is wrong instead.
    """
    config = get_config()
    render_header(_("Settings"))
    if _config_problem is not None:
        _settings_back_button()
        return

    with _settings_section("language", _("Change Language")):
        supported_languages = {'en': 'English', 'de': 'Deutsch', 'fr': 'Français', 'es': 'Español', 'cs': 'Čeština'}
        # 'en' is always available as the default
        available_languages = {'en': 'English'}
        # Add other languages if their locale directory exists
        for lang, name in supported_languages.items():
            if lang != 'en' and os.path.isdir(os.path.join('locale', lang)):
                available_languages[lang] = name

        lang_codes = list(available_languages.keys())
        lang_names = [f"{name} ({code})" for code, name in available_languages.items()]
        current_lang_code = config.get('language', 'en')
        try:
            current_lang_index = lang_codes.index(current_lang_code)
        except ValueError:
            current_lang_index = 0

        with st.form("language_form"):
            selected_lang_name = st.selectbox(_("Select Language"), options=lang_names, index=current_lang_index)
            submitted = st.form_submit_button(_("Save"), use_container_width=True)
            if submitted:
                selected_index = lang_names.index(selected_lang_name)
                new_lang_code = lang_codes[selected_index]
                config['language'] = new_lang_code
                if save_config(config):
                    set_feedback(_("Language changed. Please restart the application for the changes to take effect."))
                st.rerun()

    with _settings_section("restore", _("Restore Previous Version")):
        backup_zip_file = "prev-version.zip"
        if not UPDATE_MODULE_AVAILABLE:
            st.error(_("The 'update' module is not available. This feature is disabled."))
        elif getattr(sys, 'frozen', False):
            # For a frozen build the rollback is not an archive but the
            # executable the last update renamed aside, so putting it back is
            # a rename rather than an unpack. It does not restart either: a
            # running .exe cannot be swapped for the one just put back, so
            # the next start is the earliest this can take effect anyway.
            previous = os.path.join(
                os.path.dirname(os.path.abspath(sys.executable)), PREVIOUS_EXE)
            if not os.path.exists(previous):
                st.info(_("No previous version backup '{filename}' found.").format(
                    filename=PREVIOUS_EXE))
            else:
                st.warning(_("This will put the previous version back in place. It takes "
                             "effect the next time you start the application."))
                if st.button(_("Restore Previous Version"), type="primary",
                             use_container_width=True, key="settings_restore_btn"):
                    restored = restore_previous_exe(
                        rolled_back_from=st.session_state.tracker.get_version())
                    set_feedback(
                        _("Previous version restored. Please restart the application.")
                        if restored else _("The previous version could not be restored."),
                        'success' if restored else 'error')
                    st.rerun()
        elif not os.path.exists(backup_zip_file):
            st.info(_("No previous version backup '{filename}' found.").format(filename=backup_zip_file))
        else:
            st.warning(_("This will restore the application to the previously backed-up version. The application will then restart. You may need to manually refresh your browser if it does not reconnect automatically."))
            if st.button(_("Restore and Restart"), type="primary", use_container_width=True, key="settings_restore_btn"):
                with st.spinner(_("Restoring and restarting...")):
                    # The version running now is the one rolled back from.
                    # Remembered, so the launcher does not put it straight
                    # back at the next start (issue #597).
                    restored = restore_previous_version(
                        rolled_back_from=st.session_state.tracker.get_version())
                if restored:
                    # Ends this process; the launcher brings the restored
                    # version up. Nothing after this line runs.
                    request_restart()
                set_feedback(_("The previous version could not be restored."), 'error')
                st.rerun()

    with _settings_section("storage", _("Change Data Storage Location")):
        current_path = st.session_state.tracker.file_path
        st.markdown(f"**{_('Current data file')}:** `{current_path}`")

        with st.form("storage_form"):
            new_path_input = st.text_input(_("New Path for data file"), placeholder="data.json").strip()

            # Offer to move data only if the old file exists and a new path is provided
            can_move = os.path.exists(current_path) and new_path_input and os.path.abspath(new_path_input) != os.path.abspath(current_path)

            move_data = st.checkbox(
                _("Move existing data to the new location"),
                value=True,
                disabled=not can_move,
                help=_("If unchecked, the old data file will remain, and a new empty one might be created at the new location on restart.")
            )

            submitted = st.form_submit_button(_("Save"), use_container_width=True)

            if submitted:
                if not new_path_input:
                    st.error(_("Please enter a new path."))
                else:
                    # --- Security Fix: Path Traversal ---
                    # Normalize the path and ensure it's within the application's directory.
                    app_root = os.path.abspath(os.getcwd())
                    safe_path = os.path.abspath(new_path_input)

                    if not safe_path.startswith(app_root):
                        st.error(_("Error: For security, the data file must be located within the application directory."))
                    else:
                        directory = os.path.dirname(safe_path)
                        if directory and not os.path.exists(directory):
                            st.error(_("Error: The directory '{dir}' does not exist.").format(dir=directory))
                        else:
                            config['data_file'] = new_path_input # Store user's relative/simple path
                            if not save_config(config):
                                st.rerun() # The data stays where the settings say it is

                            feedback_message = _("Storage location updated. Please restart the application for the changes to take effect.")
                            feedback_type = 'success'

                            if move_data and can_move:
                                try:
                                    shutil.move(current_path, safe_path)
                                    feedback_message += " " + _("Data moved successfully.")
                                except Exception as e:
                                    st.error(_("Error moving data: {error}").format(error=e))
                                    feedback_message = None # Prevent navigation on error
                                else:
                                    for problem in (_move_known_words(current_path, safe_path),
                                                    _move_media(current_path, safe_path)):
                                        if problem:
                                            feedback_message += " " + problem
                                            feedback_type = 'error'

                            if feedback_message:
                                set_feedback(feedback_message, feedback_type)
                                st.rerun()

    with _settings_section("report_format", _("Report Format")):
        current_format = config.get('report_format', 'markdown')
        formats = ['markdown', 'html', 'rtf']

        with st.form("report_format_form"):
            selected_format = st.selectbox(_("Select Format"), formats, index=formats.index(current_format))
            submitted = st.form_submit_button(_("Save"), use_container_width=True)
            if submitted:
                config['report_format'] = selected_format
                if save_config(config):
                    set_feedback(_("Report format updated."))
                st.rerun()

    with _settings_section("port", _("Streamlit Port Settings")):
        current_port = config.get('streamlit_port', 8501)
        st.markdown(f"**{_('Current Streamlit Port')}:** {current_port}")

        with st.form("port_form"):
            new_port = st.number_input(_("New Port"), min_value=1024, max_value=65535, value=current_port, key="settings_streamlit_port")
            submitted = st.form_submit_button(_("Save"), use_container_width=True)
            if submitted:
                config['streamlit_port'] = new_port
                if save_config(config):
                    set_feedback(_("Port updated to {port}. Please restart Streamlit.").format(port=new_port))
                st.rerun()

    with _settings_section("email", _("Email Settings")):
        email_cfg = config.get('email', {
            "imap_server": "", "imap_port": 993, "user": "", "password": "", "use_ssl": True, "enabled": False
        })

        with st.form("email_settings_form"):
            enabled = st.checkbox(_("Enable email import"), value=email_cfg.get('enabled', False))
            server = st.text_input(_("IMAP Server"), value=email_cfg.get('imap_server', ''))
            port = st.number_input(_("Port"), value=email_cfg.get('imap_port', 993), key="settings_email_port")
            user = st.text_input(_("Username"), value=email_cfg.get('user', ''))
            password = st.text_input(_("Password"), value=email_cfg.get('password', ''), type="password")
            use_ssl = st.checkbox(_("Use SSL"), value=email_cfg.get('use_ssl', True))

            submitted = st.form_submit_button(_("Save"), use_container_width=True)
            if submitted:
                config['email'] = {
                    "imap_server": server,
                    "imap_port": port,
                    "user": user,
                    "password": password,
                    "use_ssl": use_ssl,
                    "enabled": enabled
                }
                if save_config(config):
                    set_feedback(_("Email settings saved."))
                st.rerun()

    with _settings_section("css", _("Change CSS Style")):
        current_css = css_file_from_config(config)
        st.markdown(f"**{_('Current CSS file')}:** `{current_css}`")

        # The .css files beside this script, sorted so that the order does
        # not depend on the file system. A renamed theme's old file is left
        # out: it can only be a leftover of an update, and choosing it would
        # lead back to the new one (see _RENAMED_CSS_FILES).
        css_files = sorted(f for f in os.listdir(SL_DIR)
                           if f.endswith('.css') and f not in _RENAMED_CSS_FILES)
        if not css_files:
            css_files = ['style.css']

        # Ensure current_css is in the list for the selectbox index
        if current_css not in css_files and os.path.exists(os.path.join(SL_DIR, current_css)):
            css_files.append(current_css)

        try:
            current_index = css_files.index(current_css)
        except ValueError:
            current_index = 0

        with st.form("css_form"):
            selected_css = st.selectbox(_("Select CSS File"), css_files, index=current_index)
            submitted = st.form_submit_button(_("Save"), use_container_width=True)

            if submitted:
                config['css_file'] = selected_css
                if save_config(config):
                    set_feedback(_("CSS style updated. Please restart the application for the changes to take effect."))
                st.rerun()

    with _settings_section("view_mode", _("Change View Mode")):
        current_mode = config.get('view_mode', 'webview')

        # Map internal values to display labels
        modes = {'webview': _('App Window (Webview)'), 'browser': _('System Browser')}
        mode_keys = list(modes.keys())
        mode_labels = list(modes.values())

        try:
            current_index = mode_keys.index(current_mode)
        except ValueError:
            current_index = 0

        with st.form("view_mode_form"):
            selected_label = st.selectbox(_("Select View Mode"), mode_labels, index=current_index)
            submitted = st.form_submit_button(_("Save"), use_container_width=True)

            if submitted:
                new_mode = mode_keys[mode_labels.index(selected_label)]
                config['view_mode'] = new_mode
                if save_config(config):
                    set_feedback(_("View mode updated. Please restart the application for the changes to take effect."))
                st.rerun()

    with _settings_section("project_groups", _("Project Groups")):
        collapse_enabled, collapse_above = collapse_groups_setting(config)

        with st.form("project_groups_form"):
            enabled = st.checkbox(_("Collapse project groups by default"), value=collapse_enabled)
            above = st.number_input(
                _("When the number of tasks in a list exceeds"),
                min_value=0,
                max_value=COLLAPSE_GROUPS_ABOVE_MAX,
                value=collapse_above,
                step=1,
                key="settings_collapse_groups_above",
            )
            st.caption(_(
                "Applies to Today's Tasks and Task Planning. The group with the "
                "running task stays open, and a group you open or close yourself "
                "stays that way until the page is reloaded or the app is restarted."
            ))
            submitted = st.form_submit_button(_("Save"), use_container_width=True)
            if submitted:
                config['collapse_groups'] = {'enabled': enabled, 'above': int(above)}
                if save_config(config):
                    set_feedback(_("Project group settings saved."))
                st.rerun()

    with _settings_section("long_lists", _("Long Lists")):
        with st.form("long_lists_form"):
            rows = st.number_input(
                _("Tasks shown at first, and added with each “Show more”"),
                min_value=1,
                max_value=LIST_ROWS_MAX,
                value=list_rows_setting(config),
                step=1,
                key="settings_list_rows",
            )
            st.caption(_(
                "Applies to Task Planning and to the list of inactive tasks. "
                "In Task Planning the number counts the rows of all groups "
                "together; a collapsed group does not count."
            ))
            submitted = st.form_submit_button(_("Save"), use_container_width=True)
            if submitted:
                config['list_rows'] = int(rows)
                if save_config(config):
                    set_feedback(_("List settings saved."))
                st.rerun()

    with _settings_section("mcp", _("MCP Server Settings")):
        transport_options = {
            'http': _("HTTP (Streamable HTTP)"),
            'stdio': _("stdio (recommended)"),
        }
        transport_keys = list(transport_options.keys())
        transport_labels = list(transport_options.values())
        try:
            current_transport_index = transport_keys.index(config.get('mcp_transport', 'http'))
        except ValueError:
            current_transport_index = 0

        # Placed outside the form (unlike the fields below) so picking a
        # transport immediately updates whether "Enable MCP server" is shown
        # as available - a form only reruns the script on submit, so a
        # widget inside one can't react live to another widget in the same
        # form.
        selected_transport_label = st.selectbox(_("Transport"), transport_labels, index=current_transport_index, key="settings_mcp_transport_select")
        selected_transport = transport_keys[transport_labels.index(selected_transport_label)]
        is_stdio = selected_transport == 'stdio'

        with st.form("mcp_settings_form"):
            # With stdio, the MCP client starts and stops the server
            # itself - "Enable MCP server" has no effect at
            # all in that mode (see the GUI-launch and auto-refresh checks
            # that key off mcp_transport instead), so it's disabled rather
            # than left as a checkbox that silently does nothing.
            enabled = st.checkbox(
                _("Enable MCP server"),
                value=False if is_stdio else config.get('mcp_server_enabled', False),
                disabled=is_stdio,
                help=_("Not used with stdio - the MCP client starts and stops the server itself.") if is_stdio else None,
            )
            port = st.number_input(
                _("Port (HTTP only)"),
                min_value=1024,
                max_value=65535,
                value=config.get('mcp_port', 8700),
                key="settings_mcp_port",
            )
            st.caption(_(
                "With stdio, the app does not start the MCP server itself - the "
                "MCP client launches it directly, and the port is ignored."
            ))

            submitted = st.form_submit_button(_("Save"), use_container_width=True)
            if submitted:
                config['mcp_server_enabled'] = False if is_stdio else enabled
                config['mcp_transport'] = selected_transport
                config['mcp_port'] = port
                if save_config(config):
                    set_feedback(_("MCP server settings saved. Please restart the application for the changes to take effect."))
                st.rerun()

    with _settings_section("sync", _("Sync Server Settings")):
        if not SYNC_AVAILABLE:
            st.error(_("The sync client is unavailable because the 'requests' package is missing."))
        else:
            sync_cfg = config.get('sync', {}) if isinstance(config.get('sync'), dict) else {}

            # Two addresses exist and they can disagree: the one being asked
            # for, in config.json, and the one requests actually go to, stored
            # beside the token when it was issued. Editing the setting cannot
            # move an existing token - see sync_client.address_changed() for
            # why that would be the wrong thing to do - so the difference has
            # to be visible, or the setting looks broken.
            address_in_use = sync_client.active_base_url()
            address_moved = sync_client.address_changed(sync_cfg.get('base_url', ''))

            # The address and the on/off switch are ordinary settings and
            # belong in config.json - copying that file to a second machine
            # to give it the same server is exactly the right thing to do.
            # The token is not here: see tt/sync_client.py for why it must
            # never travel with this file.
            with st.form("sync_server_form"):
                server_url = st.text_input(
                    _("Server address"),
                    value=sync_cfg.get('base_url', ''),
                    placeholder="https://example.com/tc/",
                )
                if address_in_use:
                    st.caption(_("Currently in use: {url}").format(url=address_in_use))
                sync_enabled = st.checkbox(
                    _("Enable synchronisation"),
                    value=bool(sync_cfg.get('enabled', False)),
                    help=_("Without this, TimeControl works entirely locally, exactly as before."),
                )
                sync_interval = st.number_input(
                    _("Sync every (minutes)"),
                    min_value=1, max_value=120,
                    value=int(sync_cfg.get('interval_minutes', 5) or 5),
                    step=1,
                    help=_("Synchronisation also runs whenever you switch to a different view."),
                )
                sync_logging = st.checkbox(
                    _("Write a diagnostic log"),
                    value=bool(sync_cfg.get('log_enabled', False)),
                    help=_("Records what synchronisation did, so a problem can be "
                           "traced afterwards. Counts and identifiers only - never "
                           "project or task names."),
                )
                if st.form_submit_button(_("Save"), use_container_width=True):
                    # Updated key by key rather than replaced wholesale, so a
                    # setting this form does not show is not silently dropped
                    # by saving the ones it does.
                    saved = dict(sync_cfg)
                    saved.update({
                        'enabled': bool(sync_enabled),
                        'base_url': server_url.strip(),
                        'interval_minutes': int(sync_interval),
                        'log_enabled': bool(sync_logging),
                    })
                    config['sync'] = saved
                    if save_config(config):
                        set_feedback(_("Sync server settings saved."))
                    st.rerun()

            st.divider()

            # Read from what the background worker last recorded rather than
            # asking the server. This runs on every redraw of the settings
            # screen - a collapsed section still executes - so a request here
            # would put a network round trip behind every keystroke in every
            # other form on this page.
            creds = sync_client.load_credentials()
            snapshot = sync_engine.status_summary()

            # A stored credential is not the same as a working one. The token
            # expires after ninety days and the server replaces it when this
            # account signs in on a third machine, and in both cases the file
            # is still sitting here saying "signed in". Trusting it alone left
            # the screen showing "Signed in as ..." with no way to sign in
            # again - the one thing the user needs at that moment.
            rejected = snapshot['error'] in ('invalid_token', 'not_signed_in')
            # A saved address the token does not belong to needs the same
            # thing a rejected token needs - a fresh sign-in - so it leads to
            # the same form rather than to a "signed in" box that would be
            # true of the old server and misleading about the new one.
            moved = bool(creds) and address_moved
            state = ({'state': 'address_changed'} if moved
                     else {'state': 'rejected'} if creds and rejected
                     else {'state': 'ok', 'username': creds.get('username'),
                           'expires_at': creds.get('expires_at')} if creds
                     else {'state': 'not_configured'})

            if snapshot['last_ok']:
                st.caption(_("Last synchronised at {time}.").format(
                    time=datetime.fromtimestamp(int(snapshot['last_ok'])).strftime('%Y-%m-%d %H:%M')))
            elif sync_cfg.get('enabled'):
                st.caption(_("Not synchronised yet."))
            if snapshot['pending']:
                st.caption(_("{count} changes are waiting to be sent.").format(
                    count=snapshot['pending']))
            if snapshot.get('queue_full'):
                st.caption(_("Changes are not being synchronised: the queue of changes "
                             "waiting to be sent is full."))
            show_error = bool(snapshot['error']) and not rejected and not moved
            if show_error and snapshot['error'] == 'address_changed':
                # The two addresses agree again - the setting was put back, or
                # this device signed in to the new server - and the state file
                # only finds that out on the next cycle. Repeating it now
                # would be telling the user to fix what they have just fixed.
                # While they still disagree, the block below says it in
                # context instead, next to the form that resolves it.
                show_error = False
            if show_error:
                st.warning(sync_error_message(snapshot['error']))

            if state['state'] == 'ok':
                st.success(_("Signed in as {user}.").format(user=state.get('username')))
                if state.get('expires_at'):
                    st.caption(_("Access expires on {date}.").format(
                        date=datetime.fromtimestamp(int(state['expires_at'])).strftime('%Y-%m-%d')))
                col_check, col_out = st.columns(2)
                with col_check:
                    if st.button(_("Check connection"), use_container_width=True,
                                 key="sync_check_btn"):
                        with st.spinner(_("Contacting the server...")):
                            checked = sync_client.status()
                        # Reported once, through the ordinary feedback slot,
                        # rather than stored. A pinned result goes stale: one
                        # failed check on a train would keep saying the server
                        # is unreachable long after it came back, next to a
                        # "last synchronised" line proving otherwise.
                        if checked['state'] == 'ok':
                            set_feedback(_("The server answered."))
                        else:
                            set_feedback(sync_error_message(
                                checked.get('error') or checked['state']), 'error')
                        # Asked for explicitly, so this also lifts any pause
                        # a run of failures has put the worker into.
                        sync_engine.nudge(force=True)
                        st.rerun()
                with col_out:
                    if st.button(_("Sign out"), use_container_width=True, key="sync_logout_btn"):
                        with st.spinner(_("Contacting the server...")):
                            sync_client.logout()
                        set_feedback(_("Signed out on this device."))
                        st.rerun()
            else:
                if state['state'] == 'address_changed':
                    st.warning(_("The saved address is not the one this device is signed "
                                 "in to, so nothing is being sent to it yet. Signing in "
                                 "again is what switches over - a token belongs to the "
                                 "server that issued it and cannot be pointed elsewhere."))
                elif state['state'] == 'rejected':
                    # Expired, revoked elsewhere, or the account was switched
                    # off. The user's next move is the same in every case.
                    st.warning(_("This device is no longer signed in. Please sign in again."))

                # There is no branch for a server that could not be reached,
                # and there should not be: `state` is worked out from the
                # stored credential, which cannot know that. A dead connection
                # reaches this screen through what the last cycle recorded and
                # is reported further up, next to the other sync failures. An
                # explicit check is what the Check connection button is for,
                # and it answers in the feedback slot rather than here, so a
                # failure on a train does not sit on the page after the
                # connection comes back.

                with st.form("sync_login_form"):
                    st.caption(_("Signing in stores an access token for this device only. "
                                 "It is kept outside the project directory and is never "
                                 "written to config.json."))
                    sync_user = st.text_input(_("Username"), key="sync_login_user")
                    sync_pass = st.text_input(_("Password"), type="password", key="sync_login_pass")
                    if st.form_submit_button(_("Sign in"), use_container_width=True):
                        with st.spinner(_("Contacting the server...")):
                            result = sync_client.login(sync_cfg.get('base_url', ''),
                                                       sync_user, sync_pass)
                        if result.get('ok'):
                            # force, because the reason the worker had given
                            # up - no credential - is exactly what just changed.
                            sync_engine.nudge(force=True)
                            set_feedback(_("Signed in successfully."))
                        else:
                            set_feedback(sign_in_error_message(result.get('error')), 'error')
                        st.rerun()

                # Issue #588: somebody the server's operator has invited gets
                # an account here, with a password nobody else has seen. Not
                # offered when this device's own sign-in has merely lapsed -
                # that account exists, and a second one is not what is wanted.
                #
                # A section with remembered state rather than a bare expander:
                # a refusal puts its message at the top of the page, that
                # shifts everything below it, and a bare expander is then
                # drawn afresh - closed, over the very form that needs another
                # try.
                if state['state'] != 'rejected':
                    with _settings_section("sync_register",
                                           _("Create an account with an invitation code")):
                        render_register_form(sync_cfg.get('base_url', ''))
                else:
                    # The way out when there is nothing left to sign in to:
                    # the account was deleted, or replaced by one made from an
                    # invitation. Sign out lives with the signed-in state, so
                    # without this the device would stay here for good, and
                    # the invitation form could never be reached.
                    st.caption(_("If this account was deleted or replaced - by one made "
                                 "from an invitation code, say - let this device forget "
                                 "it. The form for an invitation code then appears here. "
                                 "An account that nothing was ever stored in is also "
                                 "removed after a month without use; ask whoever runs "
                                 "the server for a new code then."))
                    if st.button(_("Forget this sign-in on this device"),
                                 use_container_width=True, key="sync_forget_btn"):
                        with st.spinner(_("Contacting the server...")):
                            # Drops the credential even when the server cannot
                            # be reached, which is the case this is for.
                            sync_client.logout()
                        set_feedback(_("This device has forgotten its sign-in."))
                        st.rerun()

            # After the sign-in block rather than beside the switches above:
            # encryption is tied to the account, so the form that turns it on
            # is useless until this device knows which account it is - and
            # reading downwards, that is the order the two are done in.
            st.divider()
            render_encryption_settings(config)

            identity = sync_client.device_identity()
            st.caption(_("This device: {name} ({uid})").format(
                name=identity['device_name'], uid=identity['device_uid']))

            # Only once there is something to show. An empty box explaining
            # that the log is off is noise on a screen that already has the
            # switch for it three lines up.
            entries = sync_log.tail() if sync_log.is_enabled() else []
            if entries:
                st.divider()
                st.caption(_("Diagnostic log ({size} KB)").format(
                    size=max(1, sync_log.size() // 1024)))
                st.code('\n'.join(entries), language=None)
                col_save, col_clear = st.columns(2)
                with col_save:
                    st.download_button(
                        _("Save log"), '\n'.join(entries) + '\n',
                        file_name="timecontrol-sync.log", mime="text/plain",
                        use_container_width=True, key="sync_log_download")
                with col_clear:
                    if st.button(_("Clear log"), use_container_width=True,
                                 key="sync_log_clear"):
                        sync_log.clear()
                        set_feedback(_("Diagnostic log cleared."))
                        st.rerun()

    st.divider()
    _settings_back_button()

def _settings_back_button():
    """Leaves the settings for the view they were opened from."""
    st.button(_("Back"), use_container_width=True, key="settings_back",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'today_view'),))

def render_register_form(base_url):
    """
    Redeems an invitation code for a new account, and signs this device in.

    The password is asked for twice because nobody can recover it: the server
    keeps only a hash, and the operator never knew it.

    :param base_url: The saved server address - the one the code belongs to.
    """
    with st.form("sync_register_form"):
        st.caption(_("For the first device of a new account, with the code the server's "
                     "operator gave you. On your other devices, sign in above with the "
                     "username and password you choose here."))
        code = st.text_input(_("Invitation code"), key="sync_register_code")
        username = st.text_input(
            _("Username"), key="sync_register_user",
            help=_("3 to 32 characters: a-z or A-Z without accents, digits, dots, "
                   "underscores or hyphens."))
        password = st.text_input(_("Password"), type="password", key="sync_register_pass",
                                 help=_("At least 12 characters."))
        repeated = st.text_input(_("Repeat password"), type="password",
                                 key="sync_register_pass_repeat")
        if st.form_submit_button(_("Create account"), use_container_width=True):
            if password != repeated:
                set_feedback(register_error_message('passwords_differ'), 'error')
            else:
                with st.spinner(_("Contacting the server...")):
                    result = sync_client.register(base_url, code, username, password)
                if result.get('ok'):
                    # force, for the reason the sign-in form gives: having no
                    # credential is what the worker had stopped for.
                    sync_engine.nudge(force=True)
                    set_feedback(_("Account created, and this device is signed in. On your "
                                   "other devices, sign in with this username and password - "
                                   "the invitation code works only once. An account that "
                                   "nothing is ever stored in, and that no device uses for a "
                                   "month, is removed again."))
                else:
                    set_feedback(register_error_message(result.get('error')), 'error')
            st.rerun()


# --- Action Views (Forms) ---

def view_add_main_project():
    """
    Renders the form to add a new main project.
    """
    render_header(_("Add New Project"))
    return_to = st.session_state.context.get('return_to', 'main_project_mgmt')
    with st.form("add_main_form"):
        name = st.text_input(_("Name of the project"))
        submitted = st.form_submit_button(_("Add Project"), use_container_width=True)
        if submitted and name:
            st.session_state.tracker.add_main_project(name)
            set_feedback(_("Project '{name}' added.").format(name=name))
            st.session_state.context = {}
            navigate_to(return_to)
    st.button(_("Cancel"), use_container_width=True, key="add_main_project_cancel",
              on_click=nav_fresh_cb, args=(return_to,))

def view_close_task():
    """
    Renders the form to close a task.
    """
    render_header(_("Close Task"))
    
    main_projects = st.session_state.tracker.list_main_projects(status_filter='open')
    if not main_projects:
        st.info(_("No open projects found."))
        st.button(_("Back"), use_container_width=True, key="close_task_back",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))
        return

    main_options = [p['main_project_name'] for p in main_projects]
    selected_main = st.selectbox(_("Select Project"), main_options)
    
    sub_projects = st.session_state.tracker.list_tasks(main_project_name=selected_main, status_filter='open')
    
    if not sub_projects:
        st.info(_("No open tasks to close in '{name}'.").format(name=selected_main))
        st.button(_("Back"), use_container_width=True, key="close_task_back_2",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))
        return

    with st.form("close_sub_form"):
        selected_idx = st.selectbox(
            _("Select Task"), 
            range(len(sub_projects)), 
            format_func=lambda i: f"{sub_projects[i]['task_name']}{' (done)' if sub_projects[i].get('status') == 'done' else ''}{' ↻' if sub_projects[i].get('recurring') else ''}"
        )
        submitted = st.form_submit_button(_("Close Task"), use_container_width=True)
        
        if submitted:
            selected_sub = sub_projects[selected_idx]['task_name']
            selected_id = sub_projects[selected_idx].get('id')
            if st.session_state.tracker.close_task(selected_main, selected_sub, task_id=selected_id):
                set_feedback(_("Task '{sub_name}' in '{main_name}' has been closed.").format(sub_name=selected_sub, main_name=selected_main))
                navigate_to(st.session_state.context.get('return_to', 'task_mgmt'))
            else:
                st.error(_("Error: Main project or task not found."))

    st.button(_("Cancel"), use_container_width=True, key="close_task_cancel",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))

def view_reopen_task():
    """
    Renders the form to re-open a closed task.
    """
    render_header(_("Re-open Task"))
    
    main_projects = st.session_state.tracker.list_main_projects(status_filter='open')
    if not main_projects:
        st.info(_("No open projects found."))
        st.button(_("Back"), use_container_width=True, key="reopen_task_back",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))
        return

    main_options = [p['main_project_name'] for p in main_projects]
    selected_main = st.selectbox(_("Select Project"), main_options)
    
    sub_projects = st.session_state.tracker.list_tasks(main_project_name=selected_main, status_filter='closed')
    
    if not sub_projects:
        st.info(_("No closed tasks to reopen in '{name}'.").format(name=selected_main))
        st.button(_("Back"), use_container_width=True, key="reopen_task_back_2",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))
        return

    with st.form("reopen_sub_form"):
        selected_idx = st.selectbox(
            _("Select Task"), 
            range(len(sub_projects)), 
            format_func=lambda i: f"{sub_projects[i]['task_name']}{' (done)' if sub_projects[i].get('status') == 'done' else ''}{' ↻' if sub_projects[i].get('recurring') else ''}"
        )
        submitted = st.form_submit_button(_("Re-open Task"), use_container_width=True)
        
        if submitted:
            selected_sub = sub_projects[selected_idx]['task_name']
            selected_id = sub_projects[selected_idx].get('id')
            if st.session_state.tracker.reopen_task(selected_main, selected_sub, task_id=selected_id):
                set_feedback(_("Task '{sub_name}' in '{main_name}' has been reopened.").format(sub_name=selected_sub, main_name=selected_main))
                navigate_to(st.session_state.context.get('return_to', 'task_mgmt'))
            else:
                st.error(_("Error: Main project or task not found."))

    st.button(_("Cancel"), use_container_width=True, key="reopen_task_cancel",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))

def view_delete_task():
    """
    Renders the form to delete a task.
    """
    render_header(_("Delete Task"))
    
    main_projects = st.session_state.tracker.list_main_projects(status_filter='open')
    if not main_projects:
        st.info(_("No open projects found."))
        st.button(_("Back"), use_container_width=True, key="delete_task_back",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))
        return

    main_options = [p['main_project_name'] for p in main_projects]
    selected_main = st.selectbox(_("Select Project"), main_options)
    
    sub_projects = st.session_state.tracker.list_tasks(main_project_name=selected_main, status_filter='open')
    
    if not sub_projects:
        st.info(_("No open tasks to delete in '{name}'.").format(name=selected_main))
        st.button(_("Back"), use_container_width=True, key="delete_task_back_2",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))
        return

    with st.form("delete_sub_form"):
        selected_idx = st.selectbox(
            _("Select Task"), 
            range(len(sub_projects)), 
            format_func=lambda i: f"{sub_projects[i]['task_name']}{' (done)' if sub_projects[i].get('status') == 'done' else ''}{' ↻' if sub_projects[i].get('recurring') else ''}"
        )
        st.warning(_("This action cannot be undone."))
        submitted = st.form_submit_button(_("Delete Task"), use_container_width=True)
        
        if submitted:
            selected_sub = sub_projects[selected_idx]['task_name']
            selected_id = sub_projects[selected_idx].get('id')
            if st.session_state.tracker.delete_task(selected_main, selected_sub, task_id=selected_id):
                set_feedback(_("Task '{sub_name}' deleted from '{main_name}'.").format(sub_name=selected_sub, main_name=selected_main))
                navigate_to(st.session_state.context.get('return_to', 'task_mgmt'))
            else:
                st.error(_("Error: Main project or task not found."))

    st.button(_("Cancel"), use_container_width=True, key="delete_task_cancel",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))

def view_move_task():
    """
    Renders the form to move a task to another main project.
    """
    render_header(_("Move Task"))
    
    main_projects = st.session_state.tracker.list_main_projects(status_filter='open')
    if not main_projects:
        st.info(_("No open projects found."))
        st.button(_("Back"), use_container_width=True, key="move_task_back",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))
        return

    main_options = [p['main_project_name'] for p in main_projects]
    source_main = st.selectbox(_("Select Source Project"), main_options)
    
    sub_projects = st.session_state.tracker.list_tasks(main_project_name=source_main, status_filter='all')
    
    if not sub_projects:
        st.info(_("No tasks found in '{name}'.").format(name=source_main))
        st.button(_("Back"), use_container_width=True, key="move_task_back_2",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))
        return

    target_options = [p for p in main_options if p != source_main]
    
    if not target_options:
        st.warning(_("No other projects available to move to."))
        st.button(_("Back"), use_container_width=True, key="move_task_back_3",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))
        return

    with st.form("move_sub_form"):
        selected_idx = st.selectbox(
            _("Select Task"), 
            range(len(sub_projects)), 
            format_func=lambda i: f"{sub_projects[i]['task_name']}{' (done)' if sub_projects[i].get('status') == 'done' else ''}{' ↻' if sub_projects[i].get('recurring') else ''}"
        )
        target_main = st.selectbox(_("Select Target Project"), target_options)
        
        submitted = st.form_submit_button(_("Move Task"), use_container_width=True)
        
        if submitted:
            selected_sub = sub_projects[selected_idx]['task_name']
            selected_id = sub_projects[selected_idx].get('id')
            if st.session_state.tracker.move_task(source_main, selected_sub, target_main, task_id=selected_id):
                set_feedback(_("Task '{sub}' moved from '{src}' to '{dst}'.").format(sub=selected_sub, src=source_main, dst=target_main))
                navigate_to(st.session_state.context.get('return_to', 'task_mgmt'))
            else:
                st.error(_("Error: Could not move task."))

    st.button(_("Cancel"), use_container_width=True, key="move_task_cancel",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))

def view_list_inactive_tasks():
    """
    Renders the view to list inactive tasks based on a configurable threshold.
    """
    render_header(_("List Inactive Tasks"))
    
    weeks = st.number_input(
        _("Weeks of inactivity"), min_value=1, value=4, step=1,
        help=_("Covers two kinds of task: those whose last time entry is older "
               "than this, and those never worked on at all whose due date "
               "passed at least this long ago."))

    inactive_list = st.session_state.tracker.list_inactive_tasks(weeks)

    if inactive_list:
        st.markdown(_("Inactive Tasks (> {weeks} weeks):").format(weeks=weeks))
        # Not all of a long list at once (issue #646), see _rows_to_draw().
        drawn = inactive_list[:_rows_to_draw("inactive_tasks_rows", weeks)]
        for i, item in enumerate(drawn):
            col_info, col_btn = st.columns([10, 1])
            with col_info:
                st.markdown(f"**{item['main_project']}** / {item['task_name']}")
                if item.get('last_activity'):
                    st.caption(f"{_('Last Activity')}: {item['last_activity']}")
                else:
                    # Never worked on. The due date is the whole reason this
                    # one is here, so it is what belongs in its place.
                    st.caption(_("Never worked on, due {date}").format(
                        date=item.get('due_date')))
            with col_btn:
                if st.button("■", key=f"close_inactive_{i}", help=_("Close Task")):
                    st.session_state.tracker.close_task(item['main_project'], item['task_name'], task_id=item.get('id'))
                    st.rerun()
        render_show_more("inactive_tasks_rows", len(drawn), len(inactive_list))
    else:
        st.info(_("No tasks found inactive for more than {weeks} weeks.").format(weeks=weeks))
        
    st.button(_("Back"), use_container_width=True, key="list_inactive_tasks_back",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))

def _as_paragraph(text):
    """
    A name as a paragraph of Markdown that shows it as it is (issue #646).

    Its markers escaped, and its white space put the way the page would show
    it anyway - one space wherever there was any, none at either end - so
    that no line break in it starts something new, a heading underlined
    with "===" say, and no indentation turns it into code.

    A colon escaped as well: an address in the name is still a link, as it
    was, but GFM finds "http://" in the text as written, and then takes the
    backslashes in front of its dots for part of the address. After "\\:" it
    finds it in the text as read, without them.

    What Streamlit replaces in the text once Markdown has read it stays as
    it was before: ":streamlit:", ":material/...:" and arrows such as " -> ".
    """
    return note_media.escape(' '.join(text.split())).replace(':', '\\:')


def closed_tasks_markdown(tasks):
    """
    The closed tasks as one block of Markdown (issue #646): each project's
    name in bold, followed by the names of its tasks, a paragraph each - as
    the list was drawn before, one element per paragraph.

    :param tasks: What list_tasks(status_filter='closed') answered, which
        lists each project's tasks together.
    :return: The Markdown.
    """
    paragraphs = []
    project = None
    for task in tasks:
        if task['main_project_name'] != project:
            project = task['main_project_name']
            paragraphs.append('**%s**' % _as_paragraph(project))
        paragraphs.append(_as_paragraph(task['task_name']))
    return '\n\n'.join(paragraphs)


def view_list_closed_tasks():
    """
    Renders the view listing all closed tasks.
    """
    render_header(_("List All Closed Tasks"))

    # One call for all projects, and one block of Markdown for all of them
    # (issue #646): an element of its own for every name, and a call of its
    # own for every project, was what took the time in a long list.
    closed_tasks = st.session_state.tracker.list_tasks(status_filter='closed')
    if closed_tasks:
        st.markdown(closed_tasks_markdown(closed_tasks))
    else:
        st.info(_("No closed tasks found."))
        
    st.button(_("Back"), use_container_width=True, key="list_closed_tasks_back",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))

def view_delete_all_closed_tasks():
    """
    Renders the view to delete all closed tasks at once.
    """
    render_header(_("Delete All Closed Tasks"))
    
    main_projects = st.session_state.tracker.list_main_projects(status_filter='all')
    to_delete = []
    
    if main_projects:
        for mp in main_projects:
            mp_name = mp['main_project_name']
            closed_subs = st.session_state.tracker.list_tasks(main_project_name=mp_name, status_filter='closed')
            if closed_subs:
                for sp in closed_subs:
                    to_delete.append((mp_name, sp['task_name'], sp['id']))
    
    if not to_delete:
        st.info(_("No closed tasks found."))
        st.button(_("Back"), use_container_width=True, key="delete_all_closed_tasks_back",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))
        return

    st.warning(_("Are you sure you want to delete {count} closed tasks? This action cannot be undone.").format(count=len(to_delete)))
    
    with st.expander(_("Show projects to delete")):
        for mp, sp, _task_id in to_delete:
            st.markdown(f"**{mp}** / {sp}")

    # The tasks go to the callback as this run collected them: the ones listed
    # above are the ones confirmed, by project and id, not by name (issue #652).
    st.button(_("Delete All"), type="primary", use_container_width=True,
              key="delete_all_closed_tasks_confirm", on_click=_delete_closed_tasks_cb,
              args=([(mp, task_id) for mp, _sp, task_id in to_delete],
                    st.session_state.context.get('return_to', 'task_mgmt')))

    st.button(_("Cancel"), use_container_width=True, key="delete_all_closed_tasks_cancel",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))

def view_promote_task():
    """
    Renders the form to promote a task to a project.
    """
    render_header(_("Promote Task to Project"))
    
    main_projects = st.session_state.tracker.list_main_projects(status_filter='open')
    if not main_projects:
        st.info(_("No open projects found."))
        st.button(_("Back"), use_container_width=True, key="promote_task_back",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))
        return

    main_options = [p['main_project_name'] for p in main_projects]
    selected_main = st.selectbox(_("Select Project"), main_options)
    
    sub_projects = st.session_state.tracker.list_tasks(main_project_name=selected_main, status_filter='open')
    
    if not sub_projects:
        st.info(_("No open tasks to promote in '{name}'.").format(name=selected_main))
        st.button(_("Back"), use_container_width=True, key="promote_task_back_2",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))
        return

    with st.form("promote_sub_form"):
        selected_idx = st.selectbox(
            _("Select Task"), 
            range(len(sub_projects)), 
            format_func=lambda i: f"{sub_projects[i]['task_name']}{' (done)' if sub_projects[i].get('status') == 'done' else ''}{' ↻' if sub_projects[i].get('recurring') else ''}"
        )
        st.info(_("This will create a new Project with the task's name and move all time entries to a 'General' task within it."))
        
        submitted = st.form_submit_button(_("Promote to Project"), use_container_width=True)
        
        if submitted:
            selected_sub = sub_projects[selected_idx]['task_name']
            selected_id = sub_projects[selected_idx].get('id')
            success, message = st.session_state.tracker.promote_task_to_project(selected_main, selected_sub, task_id=selected_id)
            if success:
                set_feedback(message)
                navigate_to(st.session_state.context.get('return_to', 'task_mgmt'))
            else:
                st.error(f"Error: {message}")

    st.button(_("Cancel"), use_container_width=True, key="promote_task_cancel",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))

def view_list_main_projects():
    """
    Renders the list of all main projects.
    """
    render_header(_("List Projects"))
    projects = st.session_state.tracker.list_main_projects(status_filter='all')
    if projects:
        for p in projects:
            status = f"({_('closed')})" if p['status'] == 'closed' else ""
            st.markdown(f"**{p['main_project_name']}** {status}")
    else:
        st.info(_("No projects found."))
    st.button(_("Back"), use_container_width=True, key="list_main_projects_back",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'main_project_mgmt'),))

def view_rename_main_project():
    """
    Renders the form to rename a project.
    """
    render_header(_("Rename Project"))
    projects = st.session_state.tracker.list_main_projects(status_filter='open')
    
    if not projects:
        st.info(_("No open projects to rename."))
        st.button(_("Back"), use_container_width=True, key="rename_main_project_back",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'main_project_mgmt'),))
        return

    options = [p['main_project_name'] for p in projects]
    selected_project = st.selectbox(_("Select Project"), options)
    
    with st.form("rename_main_form"):
        new_name = st.text_input(_("New Name"), value=selected_project)
        submitted = st.form_submit_button(_("Rename"), use_container_width=True)
        
        if submitted:
            if not new_name:
                st.error(_("Please enter a new name."))
            elif new_name == selected_project:
                st.warning(_("New name is the same as the old name."))
            elif st.session_state.tracker.rename_main_project(selected_project, new_name):
                set_feedback(_("Project '{old_name}' successfully renamed to '{new_name}'.").format(old_name=selected_project, new_name=new_name))
                navigate_to(st.session_state.context.get('return_to', 'main_project_mgmt'))
            else:
                st.error(_("Error: Could not rename. The new name '{new_name}' might already exist.").format(new_name=new_name))

    st.button(_("Cancel"), use_container_width=True, key="rename_main_project_cancel",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'main_project_mgmt'),))

def view_list_tasks():
    """
    Renders the list of tasks for a selected main project.
    """
    render_header(_("List Tasks"))
    
    main_projects = st.session_state.tracker.list_main_projects(status_filter='all')
    if not main_projects:
        st.info(_("No projects found."))
        st.button(_("Back"), use_container_width=True, key="list_tasks_back",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))
        return

    options = [p['main_project_name'] for p in main_projects]
    selected_main = st.selectbox(_("Select Project"), options)
    
    tasks = st.session_state.tracker.list_tasks(main_project_name=selected_main, status_filter='all')
    
    if tasks:
        st.markdown(_("Tasks for '{name}':").format(name=selected_main))
        for t in tasks:
            name = t['task_name']
            status_text = f"({_('closed')})" if t['status'] == 'closed' else ""
            display_name = f"{name} (done)" if t['status'] == 'done' else name
            recurring_info = " ↻" if t.get('recurring') else ""
            priority_info = _priority_mark(t)
            st.markdown(f"{display_name} {status_text}{recurring_info}{priority_info}")
    else:
        st.info(_("No tasks found for '{name}'.").format(name=selected_main))
        
    st.button(_("Back"), use_container_width=True, key="list_tasks_back_2",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))

def view_rename_task():
    """
    Renders the form to rename a task.
    """
    render_header(_("Rename Task"))
    
    main_projects = st.session_state.tracker.list_main_projects(status_filter='open')
    if not main_projects:
        st.info(_("No open projects found."))
        st.button(_("Back"), use_container_width=True, key="rename_task_back",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))
        return

    main_options = [p['main_project_name'] for p in main_projects]
    selected_main = st.selectbox(_("Select Project"), main_options)
    
    tasks = st.session_state.tracker.list_tasks(main_project_name=selected_main, status_filter='open')
    
    if not tasks:
        st.info(_("No open tasks to rename in '{name}'.").format(name=selected_main))
        st.button(_("Back"), use_container_width=True, key="rename_task_back_2",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))
        return

    selected_idx = st.selectbox(_("Select Task"), range(len(tasks)), format_func=lambda i: f"{tasks[i]['task_name']} (done)" if tasks[i].get('status') == 'done' else tasks[i]['task_name'])
    selected_task = tasks[selected_idx]['task_name']
    selected_id = tasks[selected_idx].get('id')

    with st.form("rename_task_form"):
        new_name = st.text_input(_("New Name"), value=selected_task)
        submitted = st.form_submit_button(_("Rename"), use_container_width=True)
        
        if submitted:
            if not new_name:
                st.error(_("Please enter a new name."))
            elif new_name == selected_task:
                st.warning(_("New name is the same as the old name."))
            elif st.session_state.tracker.rename_task(selected_main, selected_task, new_name, task_id=selected_id):
                set_feedback(_("Task '{old_name}' renamed to '{new_name}'.").format(old_name=selected_task, new_name=new_name))
                navigate_to(st.session_state.context.get('return_to', 'task_mgmt'))
            else:
                st.error(_("Error: Could not rename. The new name might already exist."))

    st.button(_("Cancel"), use_container_width=True, key="rename_task_cancel",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'task_mgmt'),))
        
def view_close_main_project():
    """
    Renders the form to close a project.
    """
    render_header(_("Close Project"))
    projects = st.session_state.tracker.list_main_projects(status_filter='open')
    
    if not projects:
        st.info(_("No open projects to close."))
        st.button(_("Back"), use_container_width=True, key="close_main_project_back",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'main_project_mgmt'),))
        return

    options = [p['main_project_name'] for p in projects]
    
    with st.form("close_main_form"):
        selected_project = st.selectbox(_("Select Project"), options)
        submitted = st.form_submit_button(_("Close Project"), use_container_width=True)
        
        if submitted:
            if st.session_state.tracker.close_main_project(selected_project):
                set_feedback(_("Project '{name}' has been closed.").format(name=selected_project))
                navigate_to(st.session_state.context.get('return_to', 'main_project_mgmt'))
            else:
                st.error(_("Error: Project not found."))

    st.button(_("Cancel"), use_container_width=True, key="close_main_project_cancel",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'main_project_mgmt'),))

def view_reopen_main_project():
    """
    Renders the form to re-open a closed project.
    """
    render_header(_("Re-open Project"))
    projects = st.session_state.tracker.list_main_projects(status_filter='closed')
    
    if not projects:
        st.info(_("No closed projects to reopen."))
        st.button(_("Back"), use_container_width=True, key="reopen_main_project_back",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'main_project_mgmt'),))
        return

    options = [p['main_project_name'] for p in projects]
    
    with st.form("reopen_main_form"):
        selected_project = st.selectbox(_("Select Project"), options)
        submitted = st.form_submit_button(_("Re-open Project"), use_container_width=True)
        
        if submitted:
            if st.session_state.tracker.reopen_main_project(selected_project):
                set_feedback(_("Project '{name}' has been reopened.").format(name=selected_project))
                navigate_to(st.session_state.context.get('return_to', 'main_project_mgmt'))
            else:
                st.error(_("Error: Project not found."))

    st.button(_("Cancel"), use_container_width=True, key="reopen_main_project_cancel",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'main_project_mgmt'),))

def view_delete_main_project():
    """
    Renders the form to delete a project.
    """
    render_header(_("Delete Project"))
    projects = st.session_state.tracker.list_main_projects(status_filter='all')
    
    if not projects:
        st.info(_("No projects found."))
        st.button(_("Back"), use_container_width=True, key="delete_main_project_back",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'main_project_mgmt'),))
        return

    options = [p['main_project_name'] for p in projects]
    
    with st.form("delete_main_form"):
        selected_project = st.selectbox(_("Select Project"), options)
        st.warning(_("This action cannot be undone. All associated tasks and time entries will be deleted."))
        submitted = st.form_submit_button(_("Delete Project"), use_container_width=True)
        
        if submitted:
            if st.session_state.tracker.delete_main_project(selected_project):
                set_feedback(_("Project '{name}' has been deleted.").format(name=selected_project))
                navigate_to(st.session_state.context.get('return_to', 'main_project_mgmt'))
            else:
                st.error(_("Error: Project not found."))

    st.button(_("Cancel"), use_container_width=True, key="delete_main_project_cancel",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'main_project_mgmt'),))

def view_list_inactive_main_projects():
    """
    Renders the view to list inactive projects based on a configurable threshold.
    """
    render_header(_("List Inactive Projects"))
    
    weeks = st.number_input(_("Weeks of inactivity"), min_value=1, value=4, step=1)
    
    inactive_list = st.session_state.tracker.list_inactive_main_projects(weeks)
    
    if inactive_list:
        st.markdown(_("Inactive Projects (> {weeks} weeks):").format(weeks=weeks))
        for item in inactive_list:
            st.markdown(f"**{item['main_project']}**")
            st.caption(f"{_('Last Activity')}: {item['last_activity']}")
    else:
        st.info(_("No projects found inactive for more than {weeks} weeks.").format(weeks=weeks))
        
    st.button(_("Back"), use_container_width=True, key="list_inactive_main_projects_back",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'main_project_mgmt'),))

def view_demote_main_project():
    """
    Renders the form to demote a project to a task.
    """
    render_header(_("Demote Project"))
    
    projects = st.session_state.tracker.list_main_projects(status_filter='open')
    if not projects:
        st.info(_("No open projects found."))
        st.button(_("Back"), use_container_width=True, key="demote_main_project_back",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'main_project_mgmt'),))
        return

    options = [p['main_project_name'] for p in projects]
    
    with st.form("demote_main_form"):
        selected_project = st.selectbox(_("Select Project to Demote"), options)
        
        target_options = [p for p in options if p != selected_project]
        target_project = None
        
        if not target_options:
            st.warning(_("No other projects available to demote into."))
        else:
            target_project = st.selectbox(_("Select Target Project"), target_options)
            st.info(_("This will convert '{src}' into a task of '{dst}'.").format(src=selected_project, dst=target_project))
            
        submitted = st.form_submit_button(_("Demote Project"), disabled=not target_options, use_container_width=True)
        
        if submitted and target_project:
            success, message = st.session_state.tracker.demote_main_project(selected_project, target_project)
            if success:
                set_feedback(message)
                navigate_to(st.session_state.context.get('return_to', 'main_project_mgmt'))
            else:
                st.error(f"Error: {message}")

    st.button(_("Cancel"), use_container_width=True, key="demote_main_project_cancel",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'main_project_mgmt'),))

def view_list_completed_main():
    """
    Renders the list of completed projects (those with only closed or no tasks).
    """
    render_header(_("List Completed Projects"))
    
    completed_projects = st.session_state.tracker.list_completed_main_projects()
    
    if completed_projects:
        st.markdown(_("Projects with only closed or no tasks:"))
        for project_name in completed_projects:
            st.markdown(f"**{project_name}**")
    else:
        st.info(_("No completed projects found."))
        
    st.button(_("Back"), use_container_width=True, key="list_completed_main_back",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'main_project_mgmt'),))

def view_add_task():
    """
    Renders the first step of adding a task: selecting the project.
    """
    render_header(_("Add Task"), _("Step 1: Select Project"))
    return_to = st.session_state.context.get('return_to', 'task_mgmt')
    projects = st.session_state.tracker.list_main_projects(status_filter='open')
    if not projects:
        st.warning(_("No open projects found. Please add one first."))
        st.button(_("Back"), use_container_width=True, key="add_task_back",
                  on_click=nav_cb, args=(return_to,))
        return

    options = [p['main_project_name'] for p in projects]
    selected = st.selectbox(_("Project"), options)
    
    if st.button(_("Next"), use_container_width=True):
        st.session_state.context['selected_main'] = selected
        navigate_to('add_task_form')
    st.button(_("Cancel"), use_container_width=True, key="add_task_cancel",
              on_click=nav_fresh_cb, args=(return_to,))

def render_note_area_css(min_height):
    """
    Sizes the notes field of the task forms to the window, without holding it
    there.

    It starts as tall as the window allows (issue #327), never less than
    min_height, and its corner can still be dragged to make it taller or
    shorter (issue #636). That size used to be forced: the field was set to
    100% of a box whose height was fixed with !important, and a browser obeys
    !important over the size a drag gives the field itself - so the handle
    could be grabbed, and the field stayed exactly where it was. On every
    platform, not only the Mac.

    Now the window only gives the starting height, as an ordinary rule, and
    the inline size a drag sets wins over it. The size a drag chose survives
    the field being drawn again: tt/markdown_editor.py remembers it.

    The Preview tab is given the field's starting height as a minimum, so a
    short note does not make the page collapse when switching to it. Only the
    tab that does not hold the field: on the Edit tab a minimum would keep
    the page from shrinking with a field dragged shorter. Named both ways:
    Streamlit's own test id is what older versions put on a panel, BaseWeb's
    attribute is what 1.55 puts there instead.

    The frame on that tab - see render_note_preview() - starts at the same
    height, so the note sits in a box the size of the field it was typed
    into, and grows with a longer one. Border, corners and padding are the
    bordered container's own, in the colours of the theme.

    :param min_height: The least the field starts with, in pixels, however
                       small the window is.
    """
    start = "max(%dpx, calc(100vh - 560px))" % min_height
    st.markdown("""
        <style>
        div[data-testid="stTabPanel"]:not(:has(textarea)),
        div[data-baseweb="tab-panel"]:not(:has(textarea)) {
            min-height: %s;
        }
        div[data-baseweb='textarea'] textarea {
            height: %s;
        }
        .st-key-note_preview {
            min-height: %s;
            overflow-y: auto;
        }
        </style>
        """ % (start, start, start), unsafe_allow_html=True)


def render_note_preview(note):
    """
    Shows a task's note, rendered and framed: the Preview tab of the task
    forms.

    The frame is a container, and the note is drawn inside it. It used to be
    a <div> opened by one st.markdown and closed by another - but every
    st.markdown is an element of its own, so the browser closed the <div>
    where the first one ended. What showed was an empty bordered strip, with
    the note below it, unframed. Nor is the note written into an HTML string
    along with the frame: it is Markdown, and HTML typed into a note is shown
    as text rather than made part of the page.

    A picture pasted into the note (issue #683) is shown from the folder
    beside the data file, which the page cannot load by itself - see
    tt/note_media.py, for_display(). The note keeps its reference.

    :param note: The note as typed. Empty shows a placeholder instead.
    """
    with st.container(border=True, key="note_preview"):
        st.markdown(note_media.for_display(note, st.session_state.tracker.file_path,
                                           _missing_picture, _too_large_picture)
                    if note else f"*{_('No notes provided.')}*")


# How often a recurring task comes back, as stored, in the order offered.
TASK_FREQUENCIES = ("daily", "on all business days", "weekly", "monthly", "userdefined")

# The fields of the task forms. Their keys are "<kind>_task_<field>".
TASK_FORM_FIELDS = ("project", "name", "start_date", "due_date", "today", "done", "recurring",
                    "frequency", "userdefined_days", "priority", "note")


def _frequency_label(frequency):
    """A frequency as the forms show it, in the interface's language."""
    return {"daily": _("daily"), "on all business days": _("on all business days"),
            "weekly": _("weekly"), "monthly": _("monthly"),
            "userdefined": _("userdefined")}.get(frequency, frequency)


def _whole(value, default, lowest, highest):
    """A stored number as an int within bounds, or the default if it is not one."""
    try:
        return min(highest, max(lowest, int(value)))
    except (TypeError, ValueError):
        return default


def _as_date(value):
    """A stored ISO date as a date, or None for no date or one that cannot be read."""
    try:
        return datetime.fromisoformat(value).date() if value else None
    except (TypeError, ValueError):
        return None


def render_task_fields(kind, identity, task, projects=None):
    """
    The fields of a task, drawn the same way for adding one and for editing one
    (issue #637).

    The two forms had grown apart: different labels for the same fields,
    the dates side by side in one and below each other in the other, a
    button to clear a date in only one of them, the flags in rows of
    different widths, and a check for an empty name in only one. They share
    this now, so a field added or changed here is added or changed in both.
    What still differs is what has to: editing has a Done box and a choice
    of project (issue #674) - a task being added goes to the project picked
    before the form opens - and each form has its own heading and its own
    button to save.

    Every field has a key and follows `task` the way follow_stored_value()
    describes: one that has not been touched moves with a change made
    elsewhere while the form is open - the MCP server, the other machine,
    another tab - so saving does not put the old value back; one that has
    been changed keeps what was typed. Opened for another task, the form
    starts from that one. The edit form used to keep its two dates in keys
    of their own that nothing cleared when the form was left any other way
    than by Cancel, so the next task opened showed the dates of the last one,
    and saving wrote them into it.

    :param kind: "new" or "edit". The fields' keys start with it; the notes
        field is "<kind>_task_note", which tt/markdown_editor.py is given.
    :param identity: What the form is open for - the task, or the project a
        task is being added to. A different one fills the fields in afresh.
    :param task: The values to start from, shaped like a stored task, with
        the project it is in under "main_project_name".
    :param projects: The project names to offer, the task's own among them,
        or None to offer no choice of project.
    :return: The values entered, as a dict, with "problem" holding the reason
        they cannot be saved yet, or None.
    """
    keys = {field: "%s_task_%s" % (kind, field) for field in TASK_FORM_FIELDS}
    starting = _task_form_values(task)
    opened_for = kind + "_task__for"
    if st.session_state.get(opened_for) != identity:
        # Another task, or another project to add one to: nothing the fields
        # hold, nor what they remember having seen, belongs to it.
        _forget_task_fields(kind)
        st.session_state[opened_for] = identity
    for field, key in keys.items():
        follow_stored_value(key, starting[field])

    if projects is not None:
        st.selectbox(_("Project"), projects, key=keys["project"])
    st.text_input(_("Task Name"), key=keys["name"])

    # The two dates on a row of their own, and the flags below them. Each
    # date can be emptied: a start date is something you ask for, and a task
    # without a due date is an ordinary one.
    col_start, col_clear_start, col_due, col_clear_due = st.columns([5, 1, 5, 1])
    with col_start:
        st.date_input(_("Start Date"), format="YYYY-MM-DD", key=keys["start_date"],
                      help=_("From this day until the due date the task is listed under Today's Tasks."))
    with col_clear_start:
        st.markdown("<div style='padding-top: 28px;'></div>", unsafe_allow_html=True)
        st.button("×", use_container_width=True, help=_("Clear"), key="%s_clear_start_date_btn" % kind,
                  on_click=clear_widget, args=(keys["start_date"],))
    with col_due:
        st.date_input(_("Due Date"), format="YYYY-MM-DD", key=keys["due_date"])
    with col_clear_due:
        st.markdown("<div style='padding-top: 28px;'></div>", unsafe_allow_html=True)
        st.button("×", use_container_width=True, help=_("Clear"), key="%s_clear_due_date_btn" % kind,
                  on_click=clear_widget, args=(keys["due_date"],))

    # Four columns in both forms, so the flags sit in the same places; the
    # checkboxes are pushed down to line up with the priority's field.
    col_today, col_recurring, col_priority, col_done = st.columns(4)
    with col_today:
        st.markdown("<div style='padding-top: 28px;'></div>", unsafe_allow_html=True)
        st.checkbox(_("Today"), key=keys["today"])
    with col_recurring:
        st.markdown("<div style='padding-top: 28px;'></div>", unsafe_allow_html=True)
        recurring = st.checkbox(_("Recurring"), key=keys["recurring"])
    with col_priority:
        st.number_input(_("Priority"), min_value=0, max_value=9, step=1, key=keys["priority"],
                        help=_("0 (lowest) to 9 (highest)"))
    with col_done:
        if kind == "edit":
            st.markdown("<div style='padding-top: 28px;'></div>", unsafe_allow_html=True)
            st.checkbox(_("Done"), key=keys["done"])

    values = {field: st.session_state[key] for field, key in keys.items()}

    problem = _task_fields_problem(values)
    # Written on every run, empty when there is nothing wrong, rather than
    # only when there is: Streamlit 1.55 tells blocks apart by their position,
    # so an element that comes and goes up here makes everything below it new
    # - the notes field among them, which then loses the size it was dragged
    # to and drops back to the Edit tab (issue #636).
    st.markdown("""
        <style>
        div[data-testid="stDateInput"] > div {
            border: 2px solid red !important;
        }
        </style>
    """ if problem else "", unsafe_allow_html=True)

    col_freq, col_days = st.columns([2, 1])
    with col_freq:
        frequency = st.selectbox(_("Frequency"), options=TASK_FREQUENCIES, format_func=_frequency_label,
                                 key=keys["frequency"], disabled=not recurring)
    with col_days:
        st.number_input(_("Days"), min_value=1, step=1, key=keys["userdefined_days"],
                        disabled=not (recurring and frequency == "userdefined"))

    task_note_key = f"{kind}_task_note"
    tab_edit, tab_preview = st.tabs([_("Edit"), _("Preview")])
    with tab_edit:
        st.text_area(_("Notes (Markdown)"), key=task_note_key, label_visibility="collapsed")
        render_markdown_editor(task_note_key)
    with tab_preview:
        render_note_preview(st.session_state[task_note_key])

    st.divider()
    if problem:
        st.error(problem)

    values = {field: st.session_state[key] for field, key in keys.items()}
    values["problem"] = problem
    return values


def _task_form_values(task):
    """
    A stored task as the task form's fields show it.

    :param task: Shaped like a stored task, with the project it is in under
        "main_project_name".
    :return: A dict with a value for each of TASK_FORM_FIELDS.
    """
    frequency = task.get("frequency") if task.get("frequency") in TASK_FREQUENCIES else "daily"
    return {
        "project": task.get("main_project_name"),
        "name": task.get("task_name", ""),
        "start_date": _as_date(task.get("start_date")),
        "due_date": _as_date(task.get("due_date")),
        "today": bool(task.get("today", False)),
        "done": task.get("status") == "done",
        "recurring": bool(task.get("recurring", False)),
        "frequency": frequency,
        "userdefined_days": _whole(task.get("userdefined_days"), 1, 1, 10 ** 6),
        "priority": _shown_priority(task),
        "note": task.get("note") or "",
    }


def _task_fields_problem(values):
    """
    Why the task form's values cannot be saved, or None.

    A start date after the due date describes a window that never opens, and
    nothing would ever be flagged for it. Caught here rather than in the
    tracker, because this is where the pair is chosen.
    """
    if values["start_date"] and values["due_date"] and values["start_date"] > values["due_date"]:
        return _("The start date cannot be after the due date.")
    if values["recurring"] and not values["due_date"]:
        return _("A due date is required for recurring tasks.")
    return None


def _touched_task_fields(kind):
    """
    The fields of a task form the user has changed: the ones whose value is
    not the stored value they last followed (see follow_stored_value()).
    """
    touched = set()
    for field in TASK_FORM_FIELDS:
        key = "%s_task_%s" % (kind, field)
        if st.session_state.get(key) != st.session_state.get(key + "__seen", _NOT_SEEN_YET):
            touched.add(field)
    return touched


def _as_stored_where_untouched(values, touched, stored):
    """
    The form's values, with every field the user did not change taken from
    the task as it is stored now (issue #656).

    The fields already follow what is stored, but only as of the start of
    the run: the save writes every field at once, under the lock, a moment
    later. A change that arrived in between - from the MCP server, the other
    machine, another tab - was written over with the value the form had
    read, and with sync on, sent on to the other machines as an edit. Taken
    under the lock, from the document the save then writes, it cannot be.

    :param values: What render_task_fields() returned.
    :param touched: The fields the user changed, from _touched_task_fields().
    :param stored: The task as the document holds it now, with the project it
        is in under "main_project_name".
    """
    merged = dict(values)
    for field, value in _task_form_values(stored).items():
        if field not in touched and field != "project":
            merged[field] = value
    return merged


def _forget_task_fields(kind):
    """Drops what a task form's fields hold and what they last saw stored."""
    for field in TASK_FORM_FIELDS:
        key = "%s_task_%s" % (kind, field)
        st.session_state.pop(key, None)
        st.session_state.pop(key + "__seen", None)


def close_task_form(kind):
    """
    Forgets what a task form held, once it is saved or cancelled, so the
    next one opened starts from its task rather than from this.
    """
    _forget_task_fields(kind)
    st.session_state.pop(kind + "_task__for", None)
    st.session_state.context = {}


def view_add_task_form():
    """
    Renders the second step of adding a task: the task's fields.
    """
    main_project = st.session_state.context.get('selected_main')
    return_to = st.session_state.context.get('return_to', 'task_mgmt')
    if not main_project:
        set_feedback(_("No project selected. Please start again."), "error")
        navigate_to('add_task')
        return

    render_header(_("Add Task"), f"{_('To Project:')} {main_project}")
    render_note_area_css(min_height=250)

    values = render_task_fields("new", ("add", main_project),
                                {"due_date": datetime.now().date().isoformat()})

    col_btn1, col_btn2 = st.columns(2)
    with col_btn1:
        if st.button(_("Add Task"), type="primary", use_container_width=True):
            name = values["name"]
            if values["problem"]:
                pass
            elif not name.strip():
                st.error(_("Please enter a name."))
            elif st.session_state.tracker.add_task(
                main_project,
                name,
                values["due_date"].isoformat() if values["due_date"] else None,
                values["today"],
                values["note"],
                recurring=values["recurring"],
                frequency=values["frequency"],
                userdefined_days=values["userdefined_days"],
                priority=values["priority"],
                start_date=values["start_date"].isoformat() if values["start_date"] else None
            ):
                set_feedback(_("Task '{sub_name}' added to '{main_name}'.").format(sub_name=name, main_name=main_project))
                close_task_form("new")
                navigate_to(return_to)
            else:
                # The project went while the form was open - renamed or
                # deleted elsewhere. Saying nothing left the user looking at
                # a form that did not save, as the edit form already says.
                st.error(_("Main project '{name}' not found.").format(name=main_project))
    with col_btn2:
        st.button(_("Cancel"), use_container_width=True, key="add_task_form_cancel",
                  on_click=_cancel_task_form_cb, args=('new', return_to))

def view_edit_task():
    """Step 1 of editing a task: Select the main project."""
    render_header(_("Edit Task"), _("Step 1: Select Project"))
    return_to = st.session_state.context.get('return_to', 'task_mgmt')
    projects = st.session_state.tracker.list_main_projects(status_filter='open')
    if not projects:
        st.warning(_("No open projects found."))
        st.button(_("Back"), use_container_width=True, key="edit_task_back",
                  on_click=nav_cb, args=(return_to,))
        return
    selected = st.selectbox(_("Project"), [p['main_project_name'] for p in projects])
    if st.button(_("Next"), use_container_width=True):
        st.session_state.context['selected_main'] = selected
        navigate_to('edit_task_select_task')
    st.button(_("Cancel"), use_container_width=True, key="edit_task_cancel",
              on_click=nav_fresh_cb, args=(return_to,))

def view_edit_task_select_task():
    """Step 2 of editing a task: Select the task from the chosen project."""
    main_project = st.session_state.context.get('selected_main')
    return_to = st.session_state.context.get('return_to', 'task_mgmt')
    render_header(_("Edit Task"), f"{_('Step 2: Select Task from')} {main_project}")
    tasks = st.session_state.tracker.list_tasks(main_project_name=main_project, status_filter='open')
    if not tasks:
        st.info(_("No open tasks found."))
        st.button(_("Back"), use_container_width=True, key="edit_task_select_task_back",
                  on_click=nav_cb, args=('edit_task',))
        return
    selected_idx = st.selectbox(
        _("Select Task"), 
        range(len(tasks)), 
        format_func=lambda i: f"{tasks[i]['task_name']}{' (done)' if tasks[i].get('status') == 'done' else ''}{' ↻' if tasks[i].get('recurring') else ''}"
    )
    selected_task = tasks[selected_idx]['task_name']
    if st.button(_("Next"), use_container_width=True):
        st.session_state.context['selected_task'] = selected_task
        st.session_state.context['selected_task_id'] = tasks[selected_idx].get('id')
        navigate_to('edit_task_form')
    st.button(_("Back"), use_container_width=True, key="edit_task_select_task_back_2",
              on_click=nav_cb, args=('edit_task',))

def _is_running(current_work, task):
    """
    Whether a listed task is the one being worked on. By id: a project can
    hold two tasks of one name - a task moved there from the edit form, or a
    recurring task's next instance beside the finished one (issue #674) -
    and by name both would look running, with neither start button usable.
    """
    return bool(current_work) and current_work.get('id') is not None \
        and current_work.get('id') == task.get('id')


def _project_statuses():
    """
    Each project name with the status of the project it leads to. A move
    goes by name, to the first project of that name, so that is the one
    whose status counts.
    """
    statuses = {}
    for project in st.session_state.tracker.list_main_projects(status_filter='all'):
        statuses.setdefault(project['main_project_name'], project['status'])
    return statuses


def _projects_to_move_to(current):
    """
    The projects the edit form offers a task (issue #674): the open ones, and
    the task's own even when that is closed, so the choice starts where the
    task is. Each name once, and only where the first project of that name is
    open: an open project behind a closed one of the same name could not be
    reached by it.
    """
    names = [name for name, status in _project_statuses().items() if status == 'open']
    if current not in names:
        names.insert(0, current)
    return names


def view_edit_task_form():
    """Step 3 of editing a task: the task's fields, as they are stored."""
    main_project = st.session_state.context.get('selected_main')
    task_name = st.session_state.context.get('selected_task')
    task_id = st.session_state.context.get('selected_task_id')
    return_to = st.session_state.context.get('return_to', 'task_mgmt')

    # Find current details to pre-fill the form
    task_details = st.session_state.tracker._get_task(main_project, task_name, task_id)
    if not task_details:
        st.error(_("Task not found."))
        st.button(_("Back"), use_container_width=True, key="edit_task_form_back",
                  on_click=nav_cb, args=(return_to,))
        return
    # From here on the task the form shows, by its id, whatever led here.
    # Found by name - the current-work box used to open the form that way -
    # the move and the save would each look it up by name again, and with
    # two tasks of one name in play they need not find the same one, nor
    # this one (issue #674).
    task_id = task_details.get('id', task_id)

    render_header(_("Edit Task"), f"{main_project} / {task_name}")
    render_note_area_css(min_height=250)

    identity = ("edit", main_project, task_name, task_id)
    projects = _projects_to_move_to(main_project)
    chosen = st.session_state.get("edit_task_project")
    if st.session_state.get("edit_task__for") == identity and chosen and chosen not in projects:
        # Chosen here, and then renamed, deleted or closed elsewhere before
        # the save. Kept on offer, so that the save says it cannot move the
        # task there - the move finds no such project, or the check before it
        # finds it closed. Streamlit would otherwise put the choice back to
        # the first project without a word, and the task would stay put.
        projects.append(chosen)
    values = render_task_fields("edit", identity, dict(task_details, main_project_name=main_project),
                                projects=projects)
    # Which fields the user changed, read now: once the save below has
    # looked the task up again, the stored values the fields followed are
    # the ones to compare with, not whatever the document holds by then.
    touched = _touched_task_fields("edit")

    col_save, col_cancel = st.columns(2)
    with col_save:
        if st.button(_("Save Changes"), type="primary", use_container_width=True):
            new_name = values["name"]
            if values["problem"]:
                pass
            elif not new_name.strip():
                st.error(_("Please enter a name."))
            else:
                tracker = st.session_state.tracker
                target = values["project"] or main_project
                problem = None
                # Moved first, in one hold on the document with the rest, and
                # written with the rest in one save (issue #674). The fields
                # are then saved where the task now is - which is where a
                # recurring task that this save completes starts its next
                # instance - and a move that fails, or a save that fails,
                # leaves data.json and the form as they were, never the task
                # moved without its fields. (With sync on, what was already
                # queued for the server still goes out, as it does for every
                # change whose save fails.) Only to an open project: one
                # closed since it was chosen is refused here.
                with tracker.exclusive():
                    # The task as the document holds it now, under the lock:
                    # what the user left alone is saved as it is there, not
                    # as the form read it (issue #656).
                    current = tracker._get_task(main_project, task_name, task_id)
                    if current is None:
                        target, problem = None, _("Task not found.")
                    else:
                        values = _as_stored_where_untouched(
                            values, touched, dict(current, main_project_name=main_project))
                        problem = _task_fields_problem(values)
                        if problem:
                            target = None
                    new_name = values["name"]
                    # The Done box knows two states, the document three: a
                    # task closed elsewhere shows as not done, and saving
                    # 'open' for it would reopen it although nobody touched
                    # the box. Left alone, the status is saved as it is.
                    if "done" in touched or current is None:
                        status = 'done' if values["done"] else 'open'
                    else:
                        status = current.get("status")
                    final_due = values["due_date"].isoformat() if values["due_date"] else None
                    final_start = values["start_date"].isoformat() if values["start_date"] else None
                    if target is not None and target != main_project:
                        if _project_statuses().get(target, 'open') != 'open':
                            moved, problem = False, _("Project '{name}' has been closed.").format(name=target)
                        else:
                            moved, problem = tracker._move_task_unsaved(main_project, task_name, target,
                                                                        task_id=task_id)
                        if not moved:
                            target = None
                    saved = target is not None and tracker.update_task(
                        target,
                        task_name,
                        new_name,
                        final_due,
                        values["today"],
                        values["note"],
                        status,
                        recurring=values["recurring"],
                        frequency=values["frequency"],
                        userdefined_days=values["userdefined_days"],
                        priority=values["priority"],
                        task_id=task_id,
                        # The edit form submits every field at once, so an
                        # empty date field is the user removing the due date
                        # rather than declining to change it.
                        clear_due_date=final_due is None,
                        start_date=final_start,
                        clear_start_date=final_start is None,
                    )
                if saved:
                    if target != main_project:
                        set_feedback(_("Task '{sub}' moved from '{src}' to '{dst}'.").format(
                            sub=new_name, src=main_project, dst=target))
                    else:
                        set_feedback(_("Task updated successfully."))
                    close_task_form("edit")
                    navigate_to(return_to)
                else:
                    st.error(problem if target is None else _("Error: Could not update task."))

    with col_cancel:
        st.button(_("Cancel"), use_container_width=True, key="edit_task_form_cancel",
                  on_click=_cancel_task_form_cb, args=('edit', return_to))

def view_start_work():
    """
    Renders the form to start work on a task.
    """
    render_header(_("Start Work on Task"))
    return_to = st.session_state.context.get('return_to', 'today_view')

    projects = st.session_state.tracker.list_main_projects(status_filter='open')
    if not projects:
        st.info(_("No open projects found. Please add one first."))
        st.button(_("Back"), use_container_width=True, key="start_work_back",
                  on_click=nav_cb, args=(return_to,))
        return

    options = [p['main_project_name'] for p in projects]
    selected_main = st.selectbox(_("Select Project"), options)

    tasks = st.session_state.tracker.list_tasks(main_project_name=selected_main, status_filter='open')
    if not tasks:
        st.info(_("No open tasks to start work on in '{name}'.").format(name=selected_main))
        st.button(_("Back"), use_container_width=True, key="start_work_back_2",
                  on_click=nav_cb, args=(return_to,))
        return

    with st.form("start_work_form"):
        selected_idx = st.selectbox(
            _("Select Task"),
            range(len(tasks)),
            format_func=lambda i: f"{tasks[i]['task_name']}{' (done)' if tasks[i].get('status') == 'done' else ''}{' ↻' if tasks[i].get('recurring') else ''}"
        )
        submitted = st.form_submit_button(_("Start Work"), use_container_width=True)

        if submitted:
            selected_task_name = tasks[selected_idx]['task_name']
            selected_task_id = tasks[selected_idx].get('id')
            if st.session_state.tracker.start_work(selected_main, task_name=selected_task_name, task_id=selected_task_id):
                set_feedback(_("Work started on '{task_name}' in project '{main_name}'.").format(task_name=selected_task_name, main_name=selected_main))
                navigate_to(return_to)
            else:
                st.error(_("Error starting work."))

    st.button(_("Cancel"), use_container_width=True, key="start_work_cancel",
              on_click=nav_cb, args=(return_to,))

def view_show_current_work():
    """
    Renders the view showing the currently active work session.
    """
    render_header(_("Current Active Work"))
    current = st.session_state.tracker.get_current_work()
    if current:
        start_time = datetime.fromisoformat(current['start_time'])
        duration = datetime.now() - start_time
        hours, remainder = divmod(duration.total_seconds(), 3600)
        minutes, seconds = divmod(remainder, 60)
        
        st.markdown(f"**{_('Project')}:** {current['main_project_name']}")
        st.markdown(f"**{_('Task')}:** {current['task_name']}")
        st.markdown(f"**{_('Started at')}:** {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
        st.markdown(f"**{_('Duration')}:** {int(hours):02}:{int(minutes):02}:{int(seconds):02}")
    else:
        st.info(_("No active work session."))

    st.button(_("Back"), use_container_width=True, key="show_current_work_back",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'today_view'),))

def view_report_specific_day():
    """
    Renders the form to generate a daily report for a specific date.
    """
    render_header(_("Daily Report (Specific Day)"))
    
    with st.form("specific_day_form"):
        selected_date = st.date_input(_("Select Date"), value=datetime.now(), format="YYYY-MM-DD")
        submitted = st.form_submit_button(_("Generate Report"), use_container_width=True)
        
        if submitted:
            report = st.session_state.tracker.generate_daily_report(selected_date)
            st.session_state.context['report'] = report
            navigate_to('view_report')

    st.button(_("Back"), use_container_width=True, key="report_specific_day_back",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'reporting'),))

def view_report_date_range():
    """
    Renders the form to generate a report for a date range.
    """
    render_header(_("Date Range Report"))
    
    with st.form("date_range_form"):
        col1, col2 = st.columns(2)
        with col1:
            start_date = st.date_input(_("Start Date"), value=datetime.now(), format="YYYY-MM-DD")
        with col2:
            end_date = st.date_input(_("End Date"), value=datetime.now(), format="YYYY-MM-DD")
            
        submitted = st.form_submit_button(_("Generate Report"), use_container_width=True)
        
        if submitted:
            if start_date > end_date:
                st.error(_("Error: The start date cannot be after the end date."))
            else:
                report = st.session_state.tracker.generate_date_range_report(start_date, end_date)
                st.session_state.context['report'] = report
                navigate_to('view_report')

    st.button(_("Back"), use_container_width=True, key="report_date_range_back",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'reporting'),))

def view_report_detailed_task():
    """
    Renders the first step of the detailed task report: selecting the project.
    """
    render_header(_("Detailed Task Report"), _("Step 1: Select Project"))

    main_projects = st.session_state.tracker.list_main_projects(status_filter='all')
    if not main_projects:
        st.info(_("No projects found."))
        st.button(_("Back"), use_container_width=True, key="report_detailed_task_back",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'reporting'),))
        return

    main_options = [p['main_project_name'] for p in main_projects]
    selected_main = st.selectbox(_("Select Project"), main_options)

    if st.button(_("Next"), use_container_width=True):
        st.session_state.context['selected_main'] = selected_main
        navigate_to('report_detailed_task_select_task')

    st.button(_("Back"), use_container_width=True, key="report_detailed_task_back_2",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'reporting'),))

def view_report_detailed_task_select_task():
    """
    Renders the second step of the detailed task report: selecting the task.
    """
    main_project = st.session_state.context.get('selected_main')
    if not main_project:
        set_feedback(_("No project selected. Please start again."), "error")
        navigate_to('report_detailed_task')
        return

    render_header(_("Detailed Task Report"), f"{_('Step 2: Select Task from')} {main_project}")
    
    tasks = st.session_state.tracker.list_tasks(main_project_name=main_project, status_filter='all')
    if not tasks:
        st.info(_("No tasks found for '{name}'.").format(name=main_project))
        st.button(_("Back"), use_container_width=True, key="report_detailed_task_select_task_back",
                  on_click=nav_cb, args=('report_detailed_task',))
        return

    selected_idx = st.selectbox(
        _("Select Task"), 
        range(len(tasks)), 
        format_func=lambda i: f"{tasks[i]['task_name']}{' (done)' if tasks[i].get('status') == 'done' else ''}{' ↻' if tasks[i].get('recurring') else ''}"
    )
    selected_task = tasks[selected_idx]['task_name']
    if st.button(_("Generate Report"), use_container_width=True):
        report = st.session_state.tracker.generate_task_report(
            main_project, selected_task, task_id=tasks[selected_idx].get('id'))
        st.session_state.context['report'] = report
        navigate_to('view_report')

    st.button(_("Back"), use_container_width=True, key="report_detailed_task_select_task_back_2",
              on_click=nav_cb, args=('report_detailed_task',))

def view_report_detailed_main():
    """
    Renders the form to generate a detailed report for a project.
    """
    render_header(_("Detailed Project Report"))
    
    main_projects = st.session_state.tracker.list_main_projects(status_filter='all')
    if not main_projects:
        st.info(_("No projects found."))
        st.button(_("Back"), use_container_width=True, key="report_detailed_main_back",
                  on_click=nav_cb, args=(st.session_state.context.get('return_to', 'reporting'),))
        return

    main_options = [p['main_project_name'] for p in main_projects]

    with st.form("detailed_main_report_form"):
        selected_main = st.selectbox(_("Select Project"), main_options)
        submitted = st.form_submit_button(_("Generate Report"), use_container_width=True)
        if submitted:
            report = st.session_state.tracker.generate_main_project_report(selected_main)
            st.session_state.context['report'] = report
            navigate_to('view_report')

    st.button(_("Back"), use_container_width=True, key="report_detailed_main_back_2",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'reporting'),))

def view_report_detailed_daily():
    """
    Renders the form to generate a detailed daily report.
    """
    render_header(_("Detailed Daily Report"))

    with st.form("detailed_daily_report_form"):
        selected_date = st.date_input(_("Select Date"), value=datetime.now(), format="YYYY-MM-DD")
        submitted = st.form_submit_button(_("Generate Report"), use_container_width=True)

        if submitted:
            report = st.session_state.tracker.generate_detailed_daily_report(selected_date)
            st.session_state.context['report'] = report
            navigate_to('view_report')

    st.button(_("Back"), use_container_width=True, key="report_detailed_daily_back",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'reporting'),))

def view_report_display():
    """
    Renders the generated report content.
    """
    render_header(_("Report Result"))
    report = st.session_state.context.get('report', '')
    
    config = get_config()
    report_format = config.get('report_format', 'markdown')
    
    # Preview based on format
    if report_format == 'html':
        st.markdown(report, unsafe_allow_html=True)
    elif report_format == 'rtf':
        st.code(report, language='rtf')
    else:
        st.markdown(report)
        
    st.divider()
    
    # Export Button Logic (unten rechts angeordnet)
    ext_map = {'markdown': 'md', 'html': 'html', 'rtf': 'rtf'}
    mime_map = {'markdown': 'text/markdown', 'html': 'text/html', 'rtf': 'application/rtf'}
    filename = f"report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.{ext_map.get(report_format, 'md')}"
    
    col_spacer, col_btn = st.columns([11, 1])
    with col_btn:
        st.download_button(
            label="⍈",
            data=report,
            file_name=filename,
            mime=mime_map.get(report_format, 'text/plain'),
            key="toolbar_export_btn",
            help=_("Export Report")
        )
    
    st.divider()
    
    st.button(_("Back"), use_container_width=True, key="report_display_back",
              on_click=nav_cb, args=(st.session_state.context.get('return_to', 'reporting'),))

# --- Main Router ---

menu_map = {
    # All three keys reach the same screen; which tab opens is decided there.
    'task_planning': view_work,
    'today_view': view_work,        # Default/home view - see view_work()
    'calendar': view_work,
    'email_assignment': view_email_assignment,
    'project_management': view_project_management,
    'main_project_mgmt': view_main_project_mgmt,
    'task_mgmt': view_task_mgmt,
    'reporting': view_reporting,
    'settings': view_settings,
    
    # Actions
    'add_main_project': view_add_main_project,
    'list_main_projects': view_list_main_projects,
    'start_work': view_start_work,
    'show_current_work': view_show_current_work,
    'view_report': view_report_display,
    
    'rename_main_project': view_rename_main_project,
    'close_main_project': view_close_main_project,
    'reopen_main_project': view_reopen_main_project,
    'delete_main_project': view_delete_main_project,
    'list_inactive_main': view_list_inactive_main_projects,
    'demote_main_project': view_demote_main_project,
    'list_completed_main': view_list_completed_main,
    
    'add_task': view_add_task,
    'add_task_form': view_add_task_form,
    'list_tasks': view_list_tasks,
    'edit_task': view_edit_task,
    'edit_task_select_task': view_edit_task_select_task,
    'edit_task_form': view_edit_task_form,
    'rename_task': view_rename_task,
    'close_task': view_close_task,
    'reopen_task': view_reopen_task,
    'delete_task': view_delete_task,
    'move_task': view_move_task,
    'list_inactive_tasks': view_list_inactive_tasks,
    'list_closed_tasks': view_list_closed_tasks,
    'delete_all_closed_tasks': view_delete_all_closed_tasks,
    'promote_task_to_project': view_promote_task,
    
    'report_specific_day': view_report_specific_day,
    'report_date_range': view_report_date_range,
    'report_detailed_task': view_report_detailed_task,
    'report_detailed_task_select_task': view_report_detailed_task_select_task,
    'report_detailed_main': view_report_detailed_main,
    'report_detailed_daily': view_report_detailed_daily,
}

# --- Execution ---

# Menus where the periodic auto-refresh's full-script rerun is more likely
# to disrupt the user than to help them:
# - Menus with a free-text/number input the user might be actively typing
#   into (task/project names, notes, storage paths, email/port settings,
#   ...). Streamlit keeps in-progress edits across most reruns, but one
#   triggered while the browser tab is backgrounded (and its timers
#   throttled) can still surface as the field reverting to its last-saved
#   value once the tab reconnects.
# - 'today_view', the default/home view, because its toolbar's
#   New/Management/Reporting menus are plain st.popover()s: unlike
#   st.expander, popover has no `expanded=`-style parameter to keep it
#   programmatically open across a rerun, so a background rerun while one
#   is open always closes it under the user's cursor - visibly "jumping"
#   back to the collapsed toolbar mid-browse.
# Neither exclusion affects whether the MCP server can still write to
# data.json in the meantime, only how quickly the GUI's own display picks
# that up, so skipping the refresh here is safe: leaving the view (by
# saving, cancelling, or clicking anything else on the toolbar) triggers an
# immediate rerun anyway, which then shows whatever changed while it was
# suppressed.
_MENUS_TO_SKIP_AUTOREFRESH = {
    # All three tabs of the working screen: a rerun underneath the user
    # closes the toolbar's popovers and can undo an edit in progress. The
    # calendar was left out when it became the third (issue #643).
    'today_view', 'task_planning', 'calendar',
    'email_assignment', 'settings', 'add_main_project',
    'rename_main_project', 'list_inactive_main', 'add_task_form',
    'edit_task_form', 'rename_task', 'list_inactive_tasks',
}

mcp_in_use = config.get('mcp_server_enabled', False) or config.get('mcp_transport', 'http') == 'stdio'
if mcp_in_use and st.session_state.menu not in _MENUS_TO_SKIP_AUTOREFRESH:
    _auto_refresh_on_external_changes()

if st.session_state.menu in menu_map:
    # The working screen notes its tab itself, once it knows which one the
    # user clicked (issue #645).
    if st.session_state.menu not in _WORK_ROUTES:
        _note_screen(st.session_state.menu)
    try:
        menu_map[st.session_state.menu]()
    except LockTimeout:
        # A change the data file could not take in time: another program -
        # the MCP server, say - was saving it, and with a large file that
        # can take seconds (issue #654). Each writing method of the tracker
        # gives up before it alters anything, so the change that met the
        # lock was not made - one a view had saved just before it stays.
        # Said here, once for every view, rather than left to Streamlit's
        # error page; the next click starts over with the file as it is.
        st.error(_lock_busy_message())
else:
    st.error(f"Menu '{st.session_state.menu}' not found.")
    if st.button("Reset"):
        navigate_to('today_view')

# --- Sidebar Footer ---
with st.sidebar:
    st.markdown("---")
    st.caption("Time Control © 2026")
    st.caption(f"Port: {get_config().get('streamlit_port', 8501)}")

# The end of a run that was not broken off: what it said of the pictures
# pasted into a note has been seen.
forget_picture_problems()
