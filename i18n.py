import gettext
import os
import sys

from tt import config_file

CONFIG_FILE = 'config.json'

# File-relative (not cwd-relative, unlike CONFIG_FILE above): a PyInstaller-
# frozen build extracts this module and the locale/ directory together into
# a temporary bundle folder whose path has nothing to do with the process's
# cwd (that's reserved for config.json/data.json instead - see
# TimeTrackerSL_GUI.py's _app_root()), so resolving 'locale' against cwd
# would silently fail to find any translation there.
_LOCALE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'locale')

def _initialize_translator():
    """
    Reads config, sets up gettext, and returns the translation function.
    This logic runs once when the module is first imported.
    """
    lang = 'en'

    # What goes wrong is said on stderr: this runs in the MCP server too,
    # whose stdout is the channel to its client.
    try:
        config = config_file.read(CONFIG_FILE)
        lang = config.get('language', 'en')
        if 'language' not in config:
            config['language'] = lang
            config_file.write(config, CONFIG_FILE)
    except config_file.ConfigUnreadable as error:
        # Left as it is, for its owner to repair (issue #724). The interface
        # says so on every page; this is for everything else.
        config_file.say_unreadable(error, CONFIG_FILE)
    except OSError:
        print(f"Warning: Could not write language setting to {CONFIG_FILE}", file=sys.stderr)

    # If the language is English, we use the source strings directly.
    # This avoids issues where a stale or incorrect 'en' translation file (MO)
    # might contain translations from another language (e.g. copied from 'de').
    if lang == 'en':
        return lambda s: s

    try:
        translation = gettext.translation('timetracker', localedir=_LOCALE_DIR, languages=[lang], fallback=True)
        return translation.gettext
    except FileNotFoundError:
        return gettext.gettext

# The setup runs on import, and '_' is assigned the correct function.
# Any subsequent import of 'from i18n import _' will get this exact function.
_ = _initialize_translator()