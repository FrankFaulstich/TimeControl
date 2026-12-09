"""
The spell check of the notes editor in the running view (issue #688): what
render_markdown_editor() gives the editor's script, and what it does with a
word the script hands back.

The script itself needs a browser; it is tested under node in
tests/test_spell_check.py. Here it is stood in for: it hands a word over by
setting the value of a text field the page does not show, which is just what
a test can do too.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
VIEW = os.path.join(REPO, 'sl', 'SL_Menu.py')
sys.path.append(REPO)

from tests.streamlit_support import importing_streamlit, streamlit_installed

# None where streamlit is not installed, and only there (issue #669).
AppTest = None
if streamlit_installed():
    with importing_streamlit():
        from streamlit.testing.v1 import AppTest

from tt import known_words
from tt.TimeTracker import TimeTracker

LEARN = 'tc_spell_learn'


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class _View(unittest.TestCase):

    LANGUAGE = 'en'

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix='tc-spell-view-')
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.scratch)
        for patcher in (mock.patch.dict(os.environ, {'TC_CONFIG_DIR': os.path.join(self.scratch, 'sync')}),
                        mock.patch.dict(sys.modules, {'update': None})):
            patcher.start()
            self.addCleanup(patcher.stop)
        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump({'language': self.LANGUAGE, 'data_file': 'data.json',
                       'mcp_server_enabled': False}, handle)
        # i18n settles on a language when it is first imported, as
        # tests/test_task_forms.py explains.
        sys.modules.pop('i18n', None)
        tracker = TimeTracker('data.json', op_outbox=None)
        tracker.add_main_project('Work')
        tracker.add_task('Work', 'Alpha', note='Eine Notiz')
        self.task_id = tracker.list_tasks('Work')[0]['id']
        self.words = os.path.join(self.scratch, known_words.FILE_NAME)
        self.app = AppTest.from_file(VIEW, default_timeout=20)

    def _run(self):
        self.app.run()
        self.assertFalse(self.app.exception, [e.value for e in self.app.exception])

    def open_edit(self):
        self.app.session_state['context'] = {'selected_main': 'Work', 'selected_task': 'Alpha',
                                             'selected_task_id': self.task_id, 'return_to': 'task_mgmt'}
        self.app.session_state['menu'] = 'edit_task_form'
        self._run()

    def hand_over(self, value):
        """What the script does on "Add to dictionary"."""
        self.app.text_input(key=LEARN).input(value)
        self._run()

    def learn(self, *pairs):
        """Hands words over as the script does: every one not yet back from the file."""
        self.hand_over(json.dumps({'words': [{'language': language, 'word': word}
                                             for language, word in pairs], 'at': 1}))

    def errors(self):
        return [element.value for element in self.app.error]

    def script(self):
        frames = [element.proto.srcdoc for element in self.app.get('iframe')
                  if 'var SPELL' in element.proto.srcdoc]
        self.assertEqual(len(frames), 1)
        return frames[0]

    def spell(self):
        script = self.script()
        start = script.index('var SPELL = ') + len('var SPELL = ')
        return json.JSONDecoder().raw_decode(script, start)[0]

    def stored(self):
        with open(self.words, encoding='utf-8') as handle:
            return json.load(handle)


class TestTheEditorIsGivenTheSpellCheck(_View):

    def test_with_no_words_known_yet(self):
        self.open_edit()
        spell = self.spell()
        self.assertEqual(spell['known'], {language: [] for language in known_words.LANGUAGES})
        self.assertEqual(spell['learnKey'], LEARN)
        self.assertEqual(spell['labels']['add'], 'Add to dictionary')
        self.assertEqual(spell['labels']['none'], 'No suggestions')
        self.assertEqual(spell['labels']['names'], known_words.LANGUAGE_NAMES)
        self.assertFalse(os.path.exists(self.words))

    def test_the_words_in_the_file_beside_the_data(self):
        with open(self.words, 'w', encoding='utf-8') as handle:
            json.dump({'de': ['Notiz', 'Eine'], 'fr': ['café']}, handle)
        self.open_edit()
        self.assertEqual(self.spell()['known']['de'], ['Eine', 'Notiz'])
        self.assertEqual(self.spell()['known']['fr'], ['café'])

    def test_the_interface_s_language_offered_first(self):
        self.open_edit()
        self.assertEqual(self.spell()['order'], ['en', 'de', 'fr', 'es', 'cs'])

    def test_and_the_field_it_hands_words_back_through_is_not_shown(self):
        self.open_edit()
        self.assertEqual(self.app.text_input(key=LEARN).value, '')
        styles = ' '.join(element.value for element in self.app.markdown)
        self.assertIn('.st-key-%s' % LEARN, styles)
        self.assertIn('display: none !important', styles.split('.st-key-%s' % LEARN, 1)[1][:60])


class TestInGerman(_View):

    LANGUAGE = 'de'

    def test_german_first_and_the_menu_in_german(self):
        self.open_edit()
        spell = self.spell()
        self.assertEqual(spell['order'], ['de', 'en', 'fr', 'es', 'cs'])
        self.assertEqual((spell['labels']['add'], spell['labels']['none']),
                         ('Zum Wörterbuch hinzufügen', 'Keine Vorschläge'))


class TestAWordHandedBack(_View):

    def test_is_written_into_the_file_and_the_field_emptied(self):
        self.open_edit()
        self.learn(('de', 'Notiz'))
        self.assertEqual(self.stored()['de'], ['Notiz'])
        self.assertEqual(self.app.text_input(key=LEARN).value, '')
        self.assertEqual(self.spell()['known']['de'], ['Notiz'])

    def test_and_the_next_one_beside_it(self):
        self.open_edit()
        self.learn(('de', 'Notiz'))
        self.learn(('de', 'Eine'))
        self.learn(('en', 'note'))
        self.assertEqual((self.stored()['de'], self.stored()['en']), (['Eine', 'Notiz'], ['note']))

    def test_every_word_still_waiting_comes_along(self):
        """
        Streamlit keeps only the newest value when two redraws are asked for
        at once; the script therefore sends all words the file has not yet.
        """
        self.open_edit()
        self.learn(('de', 'Notiz'), ('en', 'note'), ('de', 'Notiz'))
        self.assertEqual((self.stored()['de'], self.stored()['en']), (['Notiz'], ['note']))
        self.assertEqual(self.errors(), [])

    def test_what_nobody_typed_is_let_go_without_a_word(self):
        self.open_edit()
        for value in ('garbage', '[]', '"Notiz"', json.dumps({'language': 'de', 'word': 'Notiz'}),
                      json.dumps({'words': 'Notiz'}), json.dumps({'words': [5, None, {'language': 'de'}]})):
            with self.subTest(value=value):
                self.hand_over(value)
                self.assertEqual(self.app.text_input(key=LEARN).value, '')
                self.assertEqual(self.errors(), [])
        self.assertFalse(os.path.exists(self.words))

    def test_a_word_the_list_does_not_take_is_said(self):
        self.open_edit()
        for language, word in (('xx', 'Notiz'), ('de', 'zwei Wörter')):
            with self.subTest(word=word):
                self.learn((language, word))
                self.assertIn('“%s” cannot be added to the dictionary.' % word, self.errors())
        self.assertFalse(os.path.exists(self.words))

    def test_a_file_that_has_gone_unreadable_is_kept_and_said(self):
        self.open_edit()
        with open(self.words, 'w', encoding='utf-8') as handle:
            handle.write('{"de": ["Haus"')
        self.learn(('de', 'Notiz'))
        self.assertTrue(any('The word could not be added to the dictionary' in error
                            for error in self.errors()))
        with open(self.words, encoding='utf-8') as handle:
            self.assertEqual(handle.read(), '{"de": ["Haus"')


class TestAnUnreadableFile(_View):

    def test_turns_the_spell_check_off_says_so_and_is_left_alone(self):
        with open(self.words, 'w', encoding='utf-8') as handle:
            handle.write('{')
        self.open_edit()
        frames = [element.proto.srcdoc for element in self.app.get('iframe')]
        self.assertTrue(any('var SPELL = null;' in frame for frame in frames))
        self.assertTrue(any(self.words in element.value and 'spell check is off' in element.value
                            for element in self.app.warning))
        self.assertEqual([w for w in self.app.text_input if w.key == LEARN], [])
        with open(self.words, encoding='utf-8') as handle:
            self.assertEqual(handle.read(), '{')


class TestMovingTheData(_View):
    """Settings, Change Data Storage Location: the known words go along."""

    def move_to(self, path):
        self.app.session_state['menu'] = 'settings'
        self._run()
        [field] = [w for w in self.app.text_input if w.label == 'New Path for data file']
        field.input(path)
        [save] = [b for b in self.app.button if b.proto.form_id == 'storage_form']
        save.click()
        self._run()

    def test_they_move_with_the_data_file(self):
        known_words.add(self.words, 'de', 'Notiz')
        os.makedirs('elsewhere')
        self.move_to(os.path.join('elsewhere', 'data.json'))
        self.assertTrue(os.path.exists(os.path.join('elsewhere', 'data.json')))
        self.assertEqual(known_words.load(os.path.join('elsewhere', known_words.FILE_NAME))['de'], ['Notiz'])
        self.assertFalse(os.path.exists(self.words))

    def test_and_a_move_that_fails_is_said_with_the_rest(self):
        """The move of the data ends in a redraw; an error drawn on its own would go with it."""
        known_words.add(self.words, 'de', 'Notiz')
        os.makedirs('elsewhere')
        with open(os.path.join('elsewhere', known_words.FILE_NAME), 'w', encoding='utf-8') as handle:
            handle.write('{')
        self.move_to(os.path.join('elsewhere', 'data.json'))
        self.assertTrue(any('Data moved successfully.' in error and 'The dictionary could not be moved' in error
                            for error in self.errors()), self.errors())
        self.assertEqual(known_words.load(self.words)['de'], ['Notiz'])

    def test_into_a_list_that_is_there_already(self):
        known_words.add(self.words, 'de', 'Notiz')
        os.makedirs('elsewhere')
        known_words.add(os.path.join('elsewhere', known_words.FILE_NAME), 'en', 'note')
        self.move_to(os.path.join('elsewhere', 'data.json'))
        merged = known_words.load(os.path.join('elsewhere', known_words.FILE_NAME))
        self.assertEqual((merged['de'], merged['en']), (['Notiz'], ['note']))
        self.assertEqual(known_words.load(self.words)['de'], ['Notiz'])


if __name__ == '__main__':
    unittest.main()
