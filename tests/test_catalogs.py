"""
Every entry of the compiled catalogs, checked for what goes wrong in them.

Issue #678: in French the last frequency was called "# Rapport de temps
journalier : {date}" - the text of the entry above it, copied and never
replaced. Other entries had lost the space beside a placeholder, or a view's
name was still in English. msgfmt --check-format reports none of that: besides
a line break missing at either end it compares placeholders only, and only in
entries flagged python-brace-format.

What is read is the .mo, which is what the application reads. A wrong meaning,
or a sentence cut short, is not found here; that takes somebody who reads the
language.
"""

import gettext
import os
import re
import unittest
from collections import Counter, defaultdict

LOCALE = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'locale'))
LANGUAGES = ('cs', 'de', 'en', 'es', 'fr')

# Different messages that do read the same in a language. Two that differ only
# in upper and lower case need no entry.
SAME_TRANSLATION = {
    'cs': [('Due', 'Due Date'), ('Please enter a passphrase.', 'Please enter the passphrase.')],
    'de': [('Picture', 'image')],
}

FIELD = re.compile(r'\{[^{}]*\}')
# A field with the quotes it is in, and the parenthesis it begins.
QUOTED_FIELD = re.compile(r"""\(?(?:['"„“‚«]\{[^{}]*\}['"“”‘’»]|\{[^{}]*\})""")
# What does not belong right before it or right after it, besides a letter or a
# digit, unless it is there in the original.
NOT_BEFORE = ':;,.!?)#}'
NOT_AFTER = '(#{'


def entries(language):
    """The catalog as {msgid: msgstr}, without its header."""
    with open(os.path.join(LOCALE, language, 'LC_MESSAGES', 'timetracker.mo'), 'rb') as handle:
        catalog = dict(gettext.GNUTranslations(handle)._catalog)
    del catalog['']
    return catalog


def fields(text):
    """How often each field is in the text."""
    return Counter(FIELD.findall(text))


def beside_fields(text):
    """The character before and the one after each field, as {field: (set, set)}."""
    found = defaultdict(lambda: (set(), set()))
    for match in QUOTED_FIELD.finditer(text):
        before, after = found[match.group()]
        before.add(text[:match.start()][-1:])
        after.add(text[match.end():][:1])
    return found


def glued(original, translation):
    """The fields that something is stuck to which is not in the original, and with what."""
    there = beside_fields(original)
    return [(field, char)
            for field, sides in beside_fields(translation).items()
            for side, wrong in enumerate((NOT_BEFORE, NOT_AFTER))
            for char in sorted(sides[side] - there[field][side])
            if char and (char.isalnum() or char in wrong)]


def frame(text):
    """White space at both ends, and the Markdown or the number inside it."""
    return (re.match(r'(\s*)(#+ |\*\*|\d+\. |- )?', text).groups(),
            re.search(r'(\*\*)?(\s*)\Z', text).groups())


def shared(catalog):
    """The messages that have one translation in common, as sorted tuples."""
    by_translation = defaultdict(dict)
    for original, translation in catalog.items():
        by_translation[translation.strip()].setdefault(original.lower(), original)
    return sorted(tuple(sorted(originals.values()))
                  for originals in by_translation.values() if len(originals) > 1)


def left_in_english(catalog):
    """(message, part): the part is a message too, has a translation, and was not translated here."""
    def has(text, part):
        return re.search(r'(?<!\w)%s(?!\w)' % re.escape(part), text)

    translated = {o: t for o, t in catalog.items() if o != t}
    return [(original, part)
            for original, translation in catalog.items()
            for part, its_own in translated.items()
            if part != original and part in translation
            and has(original, part) and has(translation, part) and not has(its_own, part)]


class TestTheCatalogs(unittest.TestCase):

    # The whole list of what is wrong, however long.
    maxDiff = None

    def _none(self, wrong):
        """That no entry of any catalog is wrong; those that are, are in the message."""
        for language in LANGUAGES:
            with self.subTest(language=language):
                self.assertEqual([entry for entry in entries(language).items() if wrong(*entry)], [])

    def test_are_all_there(self):
        """And are read here: checks that find nothing in an empty catalog say nothing."""
        self.assertEqual(sorted(name for name in os.listdir(LOCALE)
                                if os.path.isdir(os.path.join(LOCALE, name))), sorted(LANGUAGES))
        for language in LANGUAGES:
            with self.subTest(language=language):
                self.assertGreater(len(entries(language)), 400)

    def test_a_translation_has_the_fields_of_its_message(self):
        self._none(lambda original, translation: fields(translation) != fields(original))

    def test_and_nothing_is_stuck_to_them(self):
        self._none(glued)

    def test_begins_and_ends_like_it(self):
        self._none(lambda original, translation: frame(translation) != frame(original))

    def test_and_is_not_that_of_another_message(self):
        for language in LANGUAGES:
            with self.subTest(language=language):
                self.assertEqual(shared(entries(language)), SAME_TRANSLATION.get(language, []))

    def test_and_names_nothing_in_english_that_has_a_translation(self):
        for language in LANGUAGES:
            with self.subTest(language=language):
                self.assertEqual(left_in_english(entries(language)), [])


class TestTheChecks(unittest.TestCase):
    """Each on what was in a catalog once, so that they do find it."""

    def test_the_fields(self):
        for original, translation in (
                ('Days', 'Aucun temps suivi pour le {date}.'),
                ('Failed: {error}', 'Échec : {error}Échec : {error}')):
            with self.subTest(translation=translation):
                self.assertNotEqual(fields(translation), fields(original))

    def test_what_is_stuck_to_a_field(self):
        for original, translation, found in (
                ('delete {count} tasks', 'Sie{count}geschlossene', [('{count}', 'e'), ('{count}', 'g')]),
                ('Time: {hours} hours', 'Durée\xa0:{hours} heures', [('{hours}', ':')]),
                ('install {package}. Going on', 'von {package}fehlgeschlagen.', [('{package}', 'f')]),
                ("version '{filename}' found", 'verze{filename}.', [('{filename}', 'e')]),
                ("version '{filename}' found", "verze'{filename}'.", [("'{filename}'", 'e')]),
                ('{hours} hours ({dlp} DLP)', '{hours} Stunden({dlp} DLP)', [('({dlp}', 'n')]),
                ('## {name} ({hours} hours)', '##{name} ({hours} Stunden)', [('{name}', '#')]),
                ('## {name} ({hours} hours)', '## {name}({hours} Stunden)', [('{name}', '('), ('({hours}', '}')])):
            with self.subTest(translation=translation):
                self.assertEqual(glued(original, translation), found)

    def test_and_what_may_stand_there(self):
        for original, translation in (
                ('{count} changes made', 'Změny ({count}) provedené'),
                ('is {path} - enter', 'es {path}: introduce'),
                ('called {name} here', 'nommé «\xa0{name}\xa0» ici'),
                ("task '{name}' closed", 'Aufgabe „{name}“ geschlossen'),
                ('install {package}', 'l’installation d’{package}'),
                ('{done} of {total} done', '{done}/{total} erledigt'),
                ('{count} tasks deleted.', '¡{count} tareas eliminadas!'),
                ('{first}{second}', '{first}{second}')):
            with self.subTest(translation=translation):
                self.assertEqual(glued(original, translation), [])

    def test_the_frame(self):
        for original, translation in (
                ('Change Language', '1. Changer de langue'), ('userdefined', '# Rapport'),
                ('## {name}', '##{name}'), ('\n**Total**', '**Total**'), ('**Total**', '**Total'),
                ('Report\n', 'Rapport')):
            with self.subTest(translation=translation):
                self.assertNotEqual(frame(translation), frame(original))

    def test_one_translation_for_two(self):
        self.assertEqual(shared({'Clear': 'Löschen', 'Delete': 'Löschen', 'Due Date': 'Termin',
                                 'Due date': 'Termin', 'Days': 'Kein Eintrag', 'No entry\n': 'Kein Eintrag\n',
                                 'Project': 'Projekt'}), [('Clear', 'Delete'), ('Days', 'No entry\n')])

    def test_a_name_left_in_english(self):
        catalog = {'Project': 'Projekt', 'To Project:': 'To Project:', 'Port': 'Port',
                   'Port Settings': 'Port-Einstellungen', "Today's Tasks": 'Heutige Aufgaben',
                   "Listed under Today's Tasks.": "Steht unter „Today's Tasks“."}
        self.assertEqual(left_in_english(catalog),
                         [('To Project:', 'Project'), ("Listed under Today's Tasks.", "Today's Tasks")])


if __name__ == '__main__':
    unittest.main()
