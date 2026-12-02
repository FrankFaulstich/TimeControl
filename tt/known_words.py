"""
The words the spell check of the notes editor knows (issue #688).

One JSON file beside data.json, so it goes where the data goes and is backed
up with it. It holds a list of words for each language the interface comes
in, each list sorted, and keeps whatever else it holds as it is::

    {
      "cs": [],
      "de": ["Angebot", "Besprechung"],
      "en": ["invoice"],
      "es": [],
      "fr": []
    }

It starts out empty. Every word the editor does not find in it is underlined,
and a right click on one offers to add it to one of the languages - which is
the only way a word gets in. No dictionary is shipped with the application:
the word lists that exist for these languages come under licences that do not
all sit well with this one's, and a list the user builds holds exactly the
words they write.

A word counts as known when any of the languages has it. The rules for
capitals are the editor's (tcIsKnown() in tt/markdown_editor.py): a word stored
in lower case also covers its capitalised and upper-case forms, because a
sentence can start with it; a word stored with a capital covers only itself
and its upper-case form, so "Weg" being known does not make "weg" right.

Written by whichever process adds a word - the interface, and a second
browser tab - so every change is a read, an addition and a write under one
lock, and the write goes through a temporary file, so a reader never sees half
a file. The file is not synchronised: the sync service carries data.json's
operations, and this is not data.json.
"""

import json
import os
import tempfile
import time
import unicodedata

from tt.filelock import locked

FILE_NAME = 'known_words.json'

# The interface's languages, in the order Settings lists them. The order the
# editor groups its suggestions in starts with the interface's own language
# and follows this one after that.
LANGUAGES = ('en', 'de', 'fr', 'es', 'cs')

# Each language by its own name, which is how a speaker of it looks for it in
# a list - and the same in every interface language, so nothing to translate.
LANGUAGE_NAMES = {'en': 'English', 'de': 'Deutsch', 'fr': 'Français',
                  'es': 'Español', 'cs': 'Čeština'}

# Longer than any real word, short enough that a pasted paragraph is not one.
# The editor's script holds the same number (TC_MAX_WORD), and a test checks
# the two agree.
MAX_LENGTH = 64

# How long a replace Windows refuses is tried again, as for data.json (see
# TimeTracker._replace_when_windows_lets_go): a reader or a scanner holding
# the file open makes it refuse for a moment.
REPLACE_RETRY_SECONDS = 1.0

APOSTROPHES = ("'", '’')


class KnownWordsUnreadable(RuntimeError):
    """The file is there but cannot be read as a word list."""


def path_beside(data_file):
    """
    Where the known words of a data file are kept: in the same directory.

    :param data_file: The path of data.json, as the tracker has it.
    :return: The path of the word list.
    """
    return os.path.join(os.path.dirname(os.path.abspath(data_file)), FILE_NAME)


def _is_word(word):
    """
    A letter, then letters and the marks that go with them, with apostrophes
    inside it - "don't", "aujourd'hui", and scripts whose vowels are marks.
    The editor cuts words out of a note by the same rule (tcIsWord() in
    tt/markdown_editor.py), so a word it offers to add is one this accepts;
    a test runs the editor's words through this one to keep it so.
    """
    if not word or unicodedata.category(word[0])[0] != 'L':
        return False
    for at, char in enumerate(word):
        kind = unicodedata.category(char)[0]
        if kind in 'LM':
            continue
        if char in APOSTROPHES and at + 1 < len(word) \
                and unicodedata.category(word[at + 1])[0] == 'L':
            continue
        return False
    return True


def clean_word(word):
    """
    The word as it is stored, or None if it is not one.

    :param word: What the editor sent.
    :return: The word without surrounding blanks, or None.
    """
    if not isinstance(word, str):
        return None
    # One way of writing each letter: an accent typed as a letter of its own
    # and one typed as a mark after its letter are the same word.
    word = unicodedata.normalize('NFC', word.strip())
    if len(word) > MAX_LENGTH or not _is_word(word):
        return None
    return word


def _sorted(words):
    """Each word once, in an order that does not depend on capitals first."""
    return sorted(set(words), key=lambda word: (word.casefold(), word))


def _read(path):
    """
    The file as it is: a missing one is empty, an unreadable one raises.

    Kept whole, so that writing a word back changes nothing but that word:
    a language the interface does not have (yet - or no longer, after going
    back a version), or an entry that is not a word to this version, is the
    user's and stays.
    """
    try:
        with open(path, encoding='utf-8') as handle:
            stored = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise KnownWordsUnreadable(str(error)) from error
    if not isinstance(stored, dict):
        raise KnownWordsUnreadable('not a JSON object')
    for language in LANGUAGES:
        if not isinstance(stored.get(language, []), list):
            raise KnownWordsUnreadable('the list for %r is not a list' % language)
    return stored


def _clean(stored):
    """What the editor gets: a sorted list of words for every language."""
    return {language: _sorted(word for word in map(clean_word, stored.get(language, [])) if word)
            for language in LANGUAGES}


def load(path):
    """
    The known words, by language.

    A file that is not there is an empty list - that is how every user
    starts. A file that is there and cannot be read raises, rather than being
    taken for an empty one: whatever would be written over it next holds one
    word, and every word in it would be gone.

    Languages the file has and the interface does not are left out, and so
    is anything in a list that is not a word - here, not in the file.

    :param path: The file, see path_beside().
    :return: A dict with a sorted list for every language in LANGUAGES.
    :raises KnownWordsUnreadable: when the file cannot be read as a word list.
    """
    return _clean(_read(path))


def _ordered(entries):
    """A list as it is written: its words sorted, anything else after them."""
    words = [entry for entry in entries if isinstance(entry, str)]
    return (sorted(dict.fromkeys(words), key=lambda word: (word.casefold(), word))
            + [entry for entry in entries if not isinstance(entry, str)])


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


def _write(path, stored):
    """
    Writes the file through a temporary one in the same directory: every
    key it had, each language's list sorted.
    """
    stored = dict(stored)
    for language in LANGUAGES:
        stored[language] = _ordered(stored.get(language, []))
    directory = os.path.dirname(os.path.abspath(path))
    handle, temporary = tempfile.mkstemp(prefix='.known_words-', suffix='.tmp', dir=directory)
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as stream:
            json.dump(stored, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write('\n')
        _replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def add(path, language, word):
    """
    Adds a word to a language's list.

    :param path: The file, see path_beside().
    :param language: One of LANGUAGES.
    :param word: The word, as the editor cut it out of the note.
    :return: True if the word is in the list afterwards, False if it was not
        a word or the language is not one of the interface's.
    :raises KnownWordsUnreadable: when the file is there and cannot be read;
        it is then left as it is.
    """
    word = clean_word(word)
    if word is None or language not in LANGUAGES:
        return False
    with locked(path + '.lock'):
        stored = _read(path)
        if word not in _clean(stored)[language]:
            stored[language] = list(stored.get(language, [])) + [word]
            _write(path, stored)
    return True


def merge_into(source, target):
    """
    Adds the words of one file to another - for the data file moving to a
    directory that already has a list of its own.

    :param source: The file whose words are added.
    :param target: The file they are added to; written only if it gains any.
    :raises KnownWordsUnreadable: when either file cannot be read.
    """
    adding = load(source)
    with locked(target + '.lock'):
        stored = _read(target)
        known = _clean(stored)
        new = {language: [word for word in adding[language] if word not in known[language]]
               for language in LANGUAGES}
        if not any(new.values()):
            return
        for language in LANGUAGES:
            stored[language] = list(stored.get(language, [])) + new[language]
        _write(target, stored)
