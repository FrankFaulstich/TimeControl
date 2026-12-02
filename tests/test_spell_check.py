"""
The spell check of the notes editor (issue #688): the part of
tt/markdown_editor.py that needs no browser, run under node as
tests/test_markdown_editor.py runs the rest of it.

What it decides: which words a note holds, which of them the user's known
words cover, how the overlay marks the others, and what the right-click menu
offers in place of one.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from html import unescape

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from tt.known_words import MAX_LENGTH, clean_word
from tt.markdown_editor import INDENT, _PURE_JS, editor_script

NODE = shutil.which('node')

_HARNESS = """
const fs = require('fs');
eval(fs.readFileSync(process.argv[2], 'utf8'));
const calls = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const out = calls.map(function (call) {
  const a = call.args;
  switch (call.fn) {
    case 'words': return tcWords(a[0]);
    case 'known': return tcIsKnown(tcKnownIndex(a[0]), a[1]);
    case 'highlight': return tcHighlight(a[1], a[0] === null ? null : tcKnownIndex(a[0]));
    case 'distance': return tcDistance(a[0], a[1], a[2]);
    case 'suggest': return tcSuggest(a[0], a[1], a[2], a[3]);
  }
});
process.stdout.write(JSON.stringify(out));
"""


def _run_js(calls):
    workspace = tempfile.mkdtemp(prefix='tc-spelljs-')
    try:
        source = os.path.join(workspace, 'editor.js')
        harness = os.path.join(workspace, 'harness.js')
        payload = os.path.join(workspace, 'calls.json')
        with open(source, 'w', encoding='utf-8') as handle:
            handle.write(_PURE_JS.replace('__INDENT__', INDENT)
                         .replace('__WIDTH__', str(len(INDENT))))
        with open(harness, 'w', encoding='utf-8') as handle:
            handle.write(_HARNESS)
        with open(payload, 'w', encoding='utf-8') as handle:
            json.dump(calls, handle)
        finished = subprocess.run([NODE, harness, source, payload], capture_output=True,
                                  text=True, encoding='utf-8', timeout=60)
        if finished.returncode != 0:
            raise AssertionError('node could not run the editor:\n%s' % finished.stderr.strip())
        return json.loads(finished.stdout)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def _one(fn, *args):
    return _run_js([{'fn': fn, 'args': list(args)}])[0]


def _marked(html):
    """The words the overlay underlines."""
    return [unescape(word) for word in re.findall(r'<span class="tcx">(.*?)</span>', html)]


def _text(html):
    """What the overlay shows, without its markup - which must be the note, character for character."""
    return unescape(re.sub(r'<[^>]+>', '', html))


@unittest.skipUnless(NODE, 'node is not installed')
class TestTheWordsOfANote(unittest.TestCase):

    def words(self, text):
        return [(found['word'], found['start'], found['end']) for found in _one('words', text)]

    def test_runs_of_letters_and_where_they_are(self):
        self.assertEqual(self.words('Die Besprechung, morgen.'),
                         [('Die', 0, 3), ('Besprechung', 4, 15), ('morgen', 17, 23)])

    def test_in_every_language_of_the_interface(self):
        self.assertEqual([w for w, _s, _e in self.words('Straße café příliš señal')],
                         ['Straße', 'café', 'příliš', 'señal'])

    def test_an_apostrophe_inside_belongs_to_the_word_one_outside_does_not(self):
        self.assertEqual(self.words("don't 'quoted' aujourd'hui"),
                         [("don't", 0, 5), ('quoted', 7, 13), ("aujourd'hui", 15, 26)])

    def test_a_hyphen_parts_two_words(self):
        self.assertEqual([w for w, _s, _e in self.words('E-Mail Haus-Tür')], ['Mail', 'Haus', 'Tür'])

    def test_single_letters_and_anything_touching_a_digit_or_underscore_are_left_alone(self):
        self.assertEqual([w for w, _s, _e in self.words('a b Version2 3D snake_case ok')], ['ok'])

    def test_a_word_starts_at_a_letter_so_an_emoji_keeps_its_selector(self):
        """U+FE0F after the warning sign is a mark; glued to the word it would be checked with it."""
        self.assertEqual(self.words('\u26a0\ufe0fAchtung'), [('Achtung', 2, 9)])

    def test_what_is_no_word_by_the_list_s_rule_is_not_checked(self):
        long = 'Donaudampfschifffahrtselektrizitätenhauptbetriebswerkbauunterbeamtengesellschaft'
        self.assertEqual([w for w, _s, _e in self.words("rock''n %s ok" % long)], ['ok'])

    def test_letters_whose_vowels_are_marks(self):
        self.assertEqual([w for w, _s, _e in self.words('\u0939\u093f\u0928\u094d\u0926\u0940 ok')],
                         ['\u0939\u093f\u0928\u094d\u0926\u0940', 'ok'])

    def test_every_word_it_checks_is_one_the_list_takes(self):
        """
        The editor offers to add the words it underlines; the list must take
        every one of them, or the word looks added and is gone after a reload.
        """
        text = ("\u26a0\ufe0fAchtung \u2714\ufe0ferledigt #\ufe0f\u20e3Termin rock''n "
                "l\u2019\u2019homme don't aujourd'hui cafe\u0301 x\u0303yz "
                "\u0939\u093f\u0928\u094d\u0926\u0940 Stra\u00dfe se\u00f1al "
                + 'x' * 70 + ' ' + 'y' * MAX_LENGTH + " 'quoted' trailing' ab\u0301c")
        found = _one('words', text)
        self.assertTrue(found)
        for item in found:
            with self.subTest(word=item['word']):
                self.assertIsNotNone(clean_word(item['word']))

    def test_the_longest_word_is_the_list_s(self):
        self.assertIn('var TC_MAX_WORD = %d;' % MAX_LENGTH, _PURE_JS)

    def test_addresses_are_left_alone(self):
        text = 'Siehe https://example.com/pfad und www.beispiel.de oder max@firma.de bitte'
        self.assertEqual([w for w, _s, _e in self.words(text)], ['Siehe', 'und', 'oder', 'bitte'])


@unittest.skipUnless(NODE, 'node is not installed')
class TestWhatIsKnown(unittest.TestCase):

    def known(self, stored, word):
        return _one('known', stored, word)

    def test_nothing_is_known_at_first(self):
        self.assertFalse(self.known({'de': [], 'en': []}, 'Haus'))

    def test_a_word_any_language_has(self):
        self.assertTrue(self.known({'de': [], 'en': ['invoice']}, 'invoice'))

    def test_one_stored_in_lower_case_covers_a_capital_and_capitals(self):
        for word in ('morgen', 'Morgen', 'MORGEN'):
            with self.subTest(word=word):
                self.assertTrue(self.known({'de': ['morgen']}, word))

    def test_one_stored_with_a_capital_covers_itself_and_capitals_only(self):
        stored = {'de': ['Weg']}
        self.assertTrue(self.known(stored, 'Weg'))
        self.assertTrue(self.known(stored, 'WEG'))
        self.assertFalse(self.known(stored, 'weg'))

    def test_one_way_of_writing_each_letter(self):
        self.assertTrue(self.known({'fr': ['café']}, 'café'))

    def test_only_the_forms_a_sentence_gives_a_word_in_lower_case(self):
        for word in ('mORGEN', 'MoRgEn', 'morGen'):
            with self.subTest(word=word):
                self.assertFalse(self.known({'de': ['morgen']}, word))

    def test_a_sharp_s_in_capitals_is_one_whichever_way_it_is_written(self):
        for word in ('STRASSE', 'STRA\u00dfE', 'STRA\u1e9eE', 'Stra\u00dfe'):
            with self.subTest(word=word):
                self.assertTrue(self.known({'de': ['Stra\u00dfe']}, word))
        for word in ('GRO\u00df', 'GROSS', 'GRO\u1e9e', 'Gro\u00df', 'gro\u00df'):
            with self.subTest(word=word):
                self.assertTrue(self.known({'de': ['gro\u00df']}, word))
        self.assertFalse(self.known({'de': ['Stra\u00dfe']}, 'stra\u00dfe'))


@unittest.skipUnless(NODE, 'node is not installed')
class TestWhatTheOverlayMarks(unittest.TestCase):

    KNOWN = {'de': ['Die', 'ist', 'fertig', 'Liste'], 'en': ['the']}

    def highlight(self, text, known=KNOWN):
        return _one('highlight', known, text)

    def test_the_words_no_language_knows(self):
        self.assertEqual(_marked(self.highlight('Die Liste ist fertgi')), ['fertgi'])

    def test_without_a_spell_check_nothing(self):
        self.assertEqual(_marked(_one('highlight', None, 'Die Liste ist fertgi')), [])

    def test_and_the_note_itself_is_unchanged_character_for_character(self):
        text = ('# Überschrift mit Fehlre\n- [ ] Punkt **fett** und _kursiv_ ~~weg~~\n'
                '> Zitat <script> & co\n[Linktext](https://x.de/pfad) `code wrod`\n'
                '```\nfenced wrod\n```\n1. Nummer')
        self.assertEqual(_text(self.highlight(text)), text + '\n')

    def test_headings_emphasis_strike_quotes_lists_and_link_texts_are_checked(self):
        text = '# Kopf\n**fett** _kursiv_ ~~durch~~\n> zitat\n- punkt\n[linktext](https://x.de)'
        self.assertEqual(_marked(self.highlight(text)),
                         ['Kopf', 'fett', 'kursiv', 'durch', 'zitat', 'punkt', 'linktext'])

    def test_code_link_targets_addresses_and_markers_are_not(self):
        text = ('`kode`\n```\nfenced wrod\n```\n[](https://example.com/wrod) siehe www.wrod.de\n'
                '[](notizen/wrod.md)')
        self.assertEqual(_marked(self.highlight(text)), ['siehe'])

    def test_an_underscore_inside_a_word_is_no_emphasis_and_nothing_is_checked_there(self):
        for text in ('tc_spell_learn', 'snake_case_word', 'Gr\u00fc\u00dfe_an_alle',
                     'https://en.wikipedia.org/wiki/Time_management_software',
                     'max_maria_mustermann@firma.de'):
            with self.subTest(text=text):
                html = self.highlight(text)
                self.assertEqual(_marked(html), [])
                self.assertNotIn('tci', html)
                self.assertEqual(_text(html), text + '\n')

    def test_but_an_underscore_around_a_word_still_is(self):
        html = self.highlight('ganz _kursiv_ hier')
        self.assertIn('<span class="tci">', html)
        self.assertEqual(_marked(html), ['ganz', 'kursiv', 'hier'])

    def test_what_the_note_holds_is_escaped(self):
        html = self.highlight('<b>fett</b>')
        self.assertNotIn('<b>', html)
        self.assertEqual(_marked(html), ['fett'])


@unittest.skipUnless(NODE, 'node is not installed')
class TestWhatIsSuggested(unittest.TestCase):

    def suggest(self, known, word, order=('de', 'en', 'fr', 'es', 'cs'), most=5):
        return [(group['language'], group['words'])
                for group in _one('suggest', known, word, list(order), most)]

    def test_the_distance_counts_single_letter_edits_and_swaps(self):
        self.assertEqual(_one('distance', 'fertig', 'fertig', 2), 0)
        self.assertEqual(_one('distance', 'fertgi', 'fertig', 2), 1)
        self.assertEqual(_one('distance', 'fertg', 'fertig', 2), 1)
        self.assertEqual(_one('distance', 'ferttig', 'fertig', 2), 1)
        self.assertEqual(_one('distance', 'fartig', 'fertig', 2), 1)
        self.assertEqual(_one('distance', 'abc', 'xyzuvw', 2), 3)

    def test_grouped_by_language_in_the_order_given(self):
        known = {'de': ['Liste'], 'en': ['list'], 'fr': ['liste'], 'es': [], 'cs': []}
        self.assertEqual(self.suggest(known, 'Lsite', order=('en', 'de', 'fr', 'es', 'cs')),
                         [('en', ['List']), ('de', ['Liste']), ('fr', ['Liste'])])

    def test_languages_with_nothing_near_are_left_out(self):
        self.assertEqual(self.suggest({'de': ['Haus'], 'en': ['house']}, 'Hasu'), [('de', ['Haus'])])

    def test_nearest_first_then_alphabetically_and_no_more_than_asked(self):
        known = {'de': ['fertig', 'fertige', 'Ferti', 'artig', 'fertiger', 'zertig']}
        # Ferti and fertig are one edit away, fertige and zertig two.
        self.assertEqual(self.suggest(known, 'fertgi', most=3), [('de', ['Ferti', 'fertig', 'fertige'])])

    def test_a_short_word_only_one_edit_away(self):
        # cat and coast are one edit from cast, mist two.
        self.assertEqual(self.suggest({'en': ['cat', 'coast', 'mist']}, 'cast'), [('en', ['cat', 'coast'])])
        # Two edits apart: too far for four letters, near enough for five.
        self.assertEqual(self.suggest({'en': ['cart']}, 'kast'), [])
        self.assertEqual(self.suggest({'en': ['carts']}, 'kasts'), [('en', ['carts'])])

    def test_written_the_way_the_word_was(self):
        known = {'en': ['invoice'], 'de': ['Rechnung']}
        self.assertEqual(self.suggest(known, 'Invocie'), [('en', ['Invoice'])])
        self.assertEqual(self.suggest(known, 'INVOCIE'), [('en', ['INVOICE'])])
        self.assertEqual(self.suggest(known, 'rechnugn'), [('de', ['Rechnung'])])

    def test_a_word_that_differs_only_in_capitals_is_offered(self):
        self.assertEqual(self.suggest({'de': ['Weg']}, 'weg'), [('de', ['Weg'])])

    def test_nothing_known_nothing_offered(self):
        self.assertEqual(self.suggest({'de': [], 'en': []}, 'Haus'), [])


class TestWhatTheScriptIsGiven(unittest.TestCase):

    SPELL = {'known': {'de': ['Haus']}, 'order': ['de', 'en'],
             'labels': {'add': 'Add to dictionary', 'none': 'No suggestions',
                        'names': {'de': 'Deutsch', 'en': 'English'}},
             'learnKey': 'tc_spell_learn'}

    def test_the_known_words_and_the_menu_s_words(self):
        script = editor_script(['k'], spell=self.SPELL)
        self.assertIn('var SPELL = %s;' % json.dumps(self.SPELL), script)

    def test_no_spell_check_is_null(self):
        self.assertIn('var SPELL = null;', editor_script(['k']))

    def test_nothing_in_them_can_end_the_script_tag(self):
        spell = dict(self.SPELL, labels=dict(self.SPELL['labels'], add='</script><b>'))
        self.assertNotIn('</script><b>', editor_script(['k'], spell=spell))


if __name__ == '__main__':
    unittest.main()
