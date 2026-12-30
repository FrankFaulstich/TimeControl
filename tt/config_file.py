"""
config.json, the file the settings are kept in: read, and written whole.

Four places write it - the settings, the launcher when its window closes,
i18n.py for an installation that has none yet, and Restore Previous Version.
All of them used to open it for writing, which empties it first. A process
stopped right then, or a full disk, left an empty or a cut-off file, and the
next start took that for no settings at all and wrote a new file over it:
where the tasks are kept, the mail import and the salt of the encryption were
gone (issue #724).

So the new content goes into a file beside it first, which then takes its
place: whatever happens on the way, config.json is the old one or the new one.
And one that is there but cannot be read - with a typo from editing it by
hand, say - is never written over. read() raises ConfigUnreadable for it, and
so does write().

Nothing of this application is imported here: i18n.py needs this module, and
nearly everything else needs i18n.py. For the same reason what an error says
is not translated.
"""

import errno
import json
import os
import stat
import sys
import time
import uuid

CONFIG_FILE = 'config.json'

# How long Windows may refuse to put the new file in place, because a reader
# or a scanner has the old one open - see TimeTracker.REPLACE_RETRY_SECONDS -
# and how long it may refuse to open the file, because that is just happening.
REPLACE_RETRY_SECONDS = 1.0
READ_RETRY_SECONDS = 0.2


class ConfigUnreadable(Exception):
    """The file is there, but no settings can be read from it."""


def parse(content):
    """
    The settings in the content of such a file.

    :param content: What the file holds, as bytes.
    :rtype: dict
    :raises ConfigUnreadable: if it is not a JSON object in UTF-8.
    """
    try:
        config = json.loads(content.decode('utf-8'))
    except (ValueError, RecursionError) as error:
        raise ConfigUnreadable(str(error)) from error
    if not isinstance(config, dict):
        raise ConfigUnreadable('a JSON object was expected, not %s' % type(config).__name__)
    return config


def read(path=CONFIG_FILE):
    """
    The settings as the file has them now.

    :return: The settings, {} when there is no file.
    :rtype: dict
    :raises ConfigUnreadable: if there is one that cannot be read. It must
        not be taken for an empty one then: whoever saves what it is missing
        writes over what somebody may still want to repair.
    """
    deadline = time.monotonic() + READ_RETRY_SECONDS
    while True:
        try:
            with open(path, 'rb') as handle:
                content = handle.read()
            return parse(content)
        except FileNotFoundError:
            return {}
        except OSError as error:
            if not isinstance(error, PermissionError) or time.monotonic() >= deadline:
                raise ConfigUnreadable(str(error)) from error
            time.sleep(0.025)


def read_or_defaults(path=CONFIG_FILE):
    """
    The settings for somebody who only reads them: {} as well when the file
    cannot be read, so that the defaults apply - which say_unreadable() says.

    Never save what this returns.
    """
    global _said
    try:
        config = read(path)
    except ConfigUnreadable as error:
        say_unreadable(error, path)
        return {}
    _said = None
    return config


# What say_unreadable() said last, until the file has been read again.
_said = None


def say_unreadable(error, path=CONFIG_FILE):
    """
    Says on stderr that the defaults apply - stdout belongs to the client of
    an MCP server. Once for each error, and not with every request a server
    reads the settings for.

    :param error: What read() raised.
    """
    global _said
    message = ("Warning: %s cannot be read, so the default settings are used. The file is "
               "left as it is. Error: %s" % (os.path.abspath(path), error))
    if message != _said:
        _said = message
        print(message, file=sys.stderr)


def write(config, path=CONFIG_FILE):
    """
    Saves the settings.

    :param config: All of them, not only the ones that have changed.
    :raises ConfigUnreadable: if there is a file that cannot be read. It is
        left as it is.
    :raises OSError: if they cannot be written. The file is the one from
        before then.
    """
    text = json.dumps(config, indent=4)
    read(path)
    put_in_place(text.replace('\n', os.linesep).encode('utf-8'), path)


def put_in_place(content, path=CONFIG_FILE):
    """
    Makes this the content of the file, all of it or nothing.

    :param content: What the file is to hold, as bytes.
    :raises OSError: if that is not possible. The file is as it was then.
    """
    # Where the file is a link, what it leads to is replaced and not the link.
    path = os.path.realpath(path)
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except FileNotFoundError:
        mode = None
    if mode is not None and not os.access(path, os.W_OK):
        # os.replace() asks for the right to change the folder only, and would
        # put a file somebody has made read-only out of the way.
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)

    # A name of its own: the settings and the launcher can save at once.
    temporary = os.path.join(os.path.dirname(path), '.tmp_config_%s.json' % uuid.uuid4().hex)
    try:
        # Never open to more people than the file itself, which may hold the
        # password of a mailbox.
        with open(temporary, 'xb', opener=lambda name, flags: os.open(
                name, flags, 0o666 if mode is None else mode)) as handle:
            handle.write(content)
            handle.flush()
            # On the disk before it gets its name. After a power failure there
            # could be an empty file by that name otherwise.
            os.fsync(handle.fileno())
        if mode is not None:
            try:
                os.chmod(temporary, mode)
            except OSError:
                pass        # a file system without permissions
        _replace(temporary, path)
    except BaseException:
        try:
            os.remove(temporary)
        except OSError:
            pass
        raise


def _replace(temporary, path):
    """os.replace(), tried again for a moment while Windows refuses."""
    deadline = time.monotonic() + REPLACE_RETRY_SECONDS
    while True:
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.025)
