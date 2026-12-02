"""
The spell check's known words, as a file (issue #688): tt/known_words.py.
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from tt import known_words
from tt.known_words import KnownWordsUnreadable


class _Scratch(unittest.TestCase):

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix='tc-known-words-')
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.path = os.path.join(self.scratch, known_words.FILE_NAME)

    def stored(self):
        with open(self.path, encoding='utf-8') as handle:
            return json.load(handle)

    def write(self, content):
        with open(self.path, 'w', encoding='utf-8') as handle:
            handle.write(content)


class TestWhereItIs(unittest.TestCase):

    def test_beside_the_data_file(self):
        self.assertEqual(known_words.path_beside(os.path.join('somewhere', 'data.json')),
                         os.path.join(os.path.abspath('somewhere'), 'known_words.json'))

    def test_and_the_languages_are_the_interface_s(self):
        self.assertEqual(sorted(known_words.LANGUAGES), ['cs', 'de', 'en', 'es', 'fr'])
        self.assertEqual(set(known_words.LANGUAGE_NAMES), set(known_words.LANGUAGES))


class TestWhatIsAWord(unittest.TestCase):

    def test_letters_of_any_of_the_languages(self):
        for word in ('Besprechung', 'café', 'příliš', 'señal', 'Straße', 'ŽLUŤOUČKÝ'):
            with self.subTest(word=word):
                self.assertEqual(known_words.clean_word(word), word)

    def test_with_an_apostrophe_inside(self):
        for word in ("don't", "aujourd'hui", "rock’n’roll"):
            with self.subTest(word=word):
                self.assertEqual(known_words.clean_word(word), word)

    def test_blanks_around_it_are_not_part_of_it(self):
        self.assertEqual(known_words.clean_word('  Angebot\n'), 'Angebot')

    def test_one_way_of_writing_each_letter(self):
        """An accent typed as a mark after its letter is the same word."""
        self.assertEqual(known_words.clean_word('café'), 'café')

    def test_letters_whose_vowels_are_marks(self):
        """Scripts such as Devanagari write some vowels as marks after a letter."""
        for word in ('हिन्दी', 'สวัสดี', 'x\u0303yz'):
            with self.subTest(word=word):
                self.assertEqual(known_words.clean_word(word), word)

    def test_what_is_not(self):
        for thing in ('', '   ', 'two words', 'abc123', 'snake_case', "'quoted", "trailing'",
                      "rock''n", '\u0301ab', '\ufe0fAchtung', "ab'\u0301c",
                      'a-b', 'x' * (known_words.MAX_LENGTH + 1), None, 42, ['list']):
            with self.subTest(thing=thing):
                self.assertIsNone(known_words.clean_word(thing))

    def test_the_longest_there_is(self):
        self.assertIsNotNone(known_words.clean_word('x' * known_words.MAX_LENGTH))


class TestReading(_Scratch):

    def test_no_file_is_no_words(self):
        self.assertEqual(known_words.load(self.path),
                         {language: [] for language in known_words.LANGUAGES})

    def test_a_file_is_read_by_language_and_sorted(self):
        self.write(json.dumps({'de': ['Zebra', 'apfel'], 'en': ['invoice']}))
        words = known_words.load(self.path)
        self.assertEqual(words['de'], ['apfel', 'Zebra'])
        self.assertEqual(words['en'], ['invoice'])
        self.assertEqual(words['cs'], [])

    def test_what_is_not_a_word_or_a_language_is_left_out(self):
        self.write(json.dumps({'de': ['Haus', 'two words', 7], 'xx': ['Wort']}))
        words = known_words.load(self.path)
        self.assertEqual(words['de'], ['Haus'])
        self.assertNotIn('xx', words)

    def test_a_file_that_cannot_be_read_is_not_taken_for_an_empty_one(self):
        for content in ('{', '[]', '"words"', json.dumps({'de': 'Haus'})):
            with self.subTest(content=content):
                self.write(content)
                with self.assertRaises(KnownWordsUnreadable):
                    known_words.load(self.path)


class TestAdding(_Scratch):

    def test_the_first_word_makes_the_file(self):
        self.assertTrue(known_words.add(self.path, 'de', 'Besprechung'))
        self.assertEqual(self.stored(), {'cs': [], 'de': ['Besprechung'], 'en': [], 'es': [], 'fr': []})

    def test_the_file_lists_the_languages_in_order_and_each_list_sorted(self):
        for word in ('Zebra', 'apfel', 'Apfel', 'zebra', 'Mitte'):
            known_words.add(self.path, 'de', word)
        with open(self.path, encoding='utf-8') as handle:
            text = handle.read()
        self.assertEqual(json.loads(text)['de'], ['Apfel', 'apfel', 'Mitte', 'Zebra', 'zebra'])
        self.assertEqual(list(json.loads(text)), ['cs', 'de', 'en', 'es', 'fr'])
        self.assertIn('"Zebra"', text)
        self.assertTrue(text.endswith('\n'))

    def test_written_as_the_letters_they_are(self):
        known_words.add(self.path, 'cs', 'příliš')
        with open(self.path, encoding='utf-8') as handle:
            self.assertIn('příliš', handle.read())

    def test_a_word_is_listed_once(self):
        known_words.add(self.path, 'en', 'invoice')
        self.assertTrue(known_words.add(self.path, 'en', 'invoice'))
        self.assertEqual(self.stored()['en'], ['invoice'])

    def test_but_may_stand_in_two_languages(self):
        known_words.add(self.path, 'en', 'Service')
        known_words.add(self.path, 'de', 'Service')
        self.assertEqual((self.stored()['en'], self.stored()['de']), (['Service'], ['Service']))

    def test_what_is_not_a_word_or_a_language_is_refused_and_nothing_written(self):
        for language, word in (('xx', 'Wort'), (None, 'Wort'), ('de', 'zwei Wörter'), ('de', '')):
            with self.subTest(language=language, word=word):
                self.assertFalse(known_words.add(self.path, language, word))
        self.assertFalse(os.path.exists(self.path))

    def test_a_file_that_cannot_be_read_is_left_as_it_is(self):
        self.write('{"de": ["Haus"')
        with self.assertRaises(KnownWordsUnreadable):
            known_words.add(self.path, 'de', 'Garten')
        with open(self.path, encoding='utf-8') as handle:
            self.assertEqual(handle.read(), '{"de": ["Haus"')

    def test_nothing_is_left_behind_beside_it(self):
        known_words.add(self.path, 'de', 'Haus')
        self.assertEqual(sorted(name for name in os.listdir(self.scratch) if not name.endswith('.lock')),
                         ['known_words.json'])

    def test_nothing_else_in_the_file_is_lost(self):
        """
        A language this version does not have, or an entry that is not a word
        to it, is the user's - written by hand, or by another version.
        """
        self.write(json.dumps({'de': ['Haus', 'E-Mail', 'COVID-19', 5], 'it': ['casa', 'perché'],
                               'note': 'kept'}))
        known_words.add(self.path, 'en', 'invoice')
        stored = self.stored()
        self.assertEqual(stored['de'], ['COVID-19', 'E-Mail', 'Haus', 5])
        self.assertEqual((stored['it'], stored['note'], stored['en']), (['casa', 'perché'], 'kept', ['invoice']))
        self.assertEqual(known_words.load(self.path)['de'], ['Haus'])

    def test_a_replace_windows_refuses_for_a_moment_is_tried_again(self):
        """A reader or a scanner holding the file open makes Windows refuse."""
        refusals = [PermissionError(13, 'Access is denied')] * 3
        real = os.replace

        def refusing(source, target):
            if refusals:
                raise refusals.pop()
            return real(source, target)

        with mock.patch('tt.known_words.os.replace', side_effect=refusing):
            self.assertTrue(known_words.add(self.path, 'de', 'Haus'))
        self.assertEqual(self.stored()['de'], ['Haus'])

    def test_two_writers_at_once_lose_nothing(self):
        words = ['Wort%s' % letter for letter in 'abcdefghijklmnopqrst']
        threads = [threading.Thread(target=known_words.add, args=(self.path, 'de', word)) for word in words]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(self.stored()['de'], sorted(words))


class TestMerging(_Scratch):

    def setUp(self):
        super().setUp()
        self.other = os.path.join(self.scratch, 'elsewhere', known_words.FILE_NAME)
        os.makedirs(os.path.dirname(self.other))

    def test_the_words_of_one_are_added_to_the_other(self):
        known_words.add(self.path, 'de', 'Haus')
        known_words.add(self.other, 'de', 'Garten')
        known_words.add(self.other, 'en', 'garden')
        known_words.merge_into(self.path, self.other)
        merged = known_words.load(self.other)
        self.assertEqual((merged['de'], merged['en']), (['Garten', 'Haus'], ['garden']))
        self.assertEqual(known_words.load(self.path)['de'], ['Haus'])

    def test_one_that_gains_nothing_is_not_written(self):
        known_words.add(self.path, 'de', 'Haus')
        known_words.add(self.other, 'de', 'Haus')
        before = os.stat(self.other).st_mtime_ns
        os.utime(self.other, ns=(before - 10 ** 9, before - 10 ** 9))
        known_words.merge_into(self.path, self.other)
        self.assertEqual(os.stat(self.other).st_mtime_ns, before - 10 ** 9)

    def test_and_what_else_the_other_holds_stays(self):
        known_words.add(self.path, 'de', 'Haus')
        with open(self.other, 'w', encoding='utf-8') as handle:
            json.dump({'de': ['Garten', 'E-Mail'], 'it': ['casa']}, handle)
        known_words.merge_into(self.path, self.other)
        with open(self.other, encoding='utf-8') as handle:
            stored = json.load(handle)
        self.assertEqual((stored['de'], stored['it']), (['E-Mail', 'Garten', 'Haus'], ['casa']))

    def test_neither_file_unreadable_is_written_over(self):
        known_words.add(self.other, 'de', 'Garten')
        self.write('{')
        with self.assertRaises(KnownWordsUnreadable):
            known_words.merge_into(self.path, self.other)
        self.assertEqual(known_words.load(self.other)['de'], ['Garten'])


if __name__ == '__main__':
    unittest.main()
