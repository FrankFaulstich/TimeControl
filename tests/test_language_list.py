"""
The settings offer the languages the interface can be shown in, whatever
folder the application runs from.

Issue #723: the translations are loaded from beside the code, but the list
looked for them in the current folder. Where the two are not the same - the
Windows .exe changes into the folder it lies in and unpacks its code
elsewhere - the list offered English only. An interface in German then had
English selected in its settings, and saving them without choosing anything
switched it over.

Driven with Streamlit's AppTest in a directory of its own, which has no
locale/ folder, with TC_CONFIG_DIR pointing into it too, for the
synchronisation state every run of the interface reads.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
VIEW = os.path.join(REPO_ROOT, 'sl', 'SL_Menu.py')
LOCALE = os.path.join(REPO_ROOT, 'locale')
sys.path.append(REPO_ROOT)

from tests.streamlit_support import importing_streamlit, streamlit_installed

# None where streamlit is not installed, and only there (issue #669).
AppTest = None
if streamlit_installed():
    with importing_streamlit():
        from streamlit.testing.v1 import AppTest

import i18n
from tt.TimeTracker import TimeTracker

ALL = ['English (en)', 'Deutsch (de)', 'Français (fr)', 'Español (es)', 'Čeština (cs)']


class ScratchDirectory(unittest.TestCase):

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix='tc-languages-')
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.scratch)

    def catalogues(self, *languages):
        """A locale/ folder of its own, with the catalogues of these languages."""
        folder = os.path.join(self.scratch, 'elsewhere', 'locale')
        for language in languages:
            shutil.copytree(os.path.join(LOCALE, language), os.path.join(folder, language))
        return folder


class TestWhetherALanguageIsAvailable(ScratchDirectory):

    def test_every_catalogue_beside_the_code_is(self):
        for language in ('cs', 'de', 'en', 'es', 'fr'):
            with self.subTest(language=language):
                self.assertTrue(i18n.language_available(language))

    def test_one_without_a_catalogue_is_not(self):
        self.assertFalse(i18n.language_available('it'))

    def test_a_folder_in_the_current_directory_makes_no_difference(self):
        os.makedirs(os.path.join('locale', 'it', 'LC_MESSAGES'))
        shutil.copy(os.path.join(LOCALE, 'de', 'LC_MESSAGES', 'timetracker.mo'),
                    os.path.join('locale', 'it', 'LC_MESSAGES'))
        self.assertFalse(i18n.language_available('it'))

    def test_a_folder_without_a_compiled_catalogue_is_not_enough(self):
        """The interface would stay in English with it."""
        folder = self.catalogues('de', 'fr')
        os.remove(os.path.join(folder, 'fr', 'LC_MESSAGES', 'timetracker.mo'))
        with mock.patch.object(i18n, '_LOCALE_DIR', folder):
            self.assertTrue(i18n.language_available('de'))
            self.assertFalse(i18n.language_available('fr'))

    def test_english_needs_none(self):
        with mock.patch.object(i18n, '_LOCALE_DIR', os.path.join(self.scratch, 'missing')):
            self.assertTrue(i18n.language_available('en'))
            self.assertFalse(i18n.language_available('de'))


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestTheSettings(ScratchDirectory):

    def setUp(self):
        super().setUp()
        for patcher in (mock.patch.dict(os.environ, {'TC_CONFIG_DIR': os.path.join(self.scratch, 'sync')}),
                        mock.patch.dict(sys.modules, {'update': None})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def open_settings(self, language):
        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump({'language': language, 'data_file': 'data.json',
                       'mcp_server_enabled': False}, handle)
        # i18n settles on a language when it is first imported, from the
        # config.json of the current directory. Imported afresh, then;
        # sys.modules is put back as it was afterwards.
        sys.modules.pop('i18n', None)
        TimeTracker('data.json', op_outbox=None).add_main_project('Work')
        self.app = AppTest.from_file(VIEW, default_timeout=20)
        self.app.session_state['menu'] = 'settings'
        self.run_app()

    def run_app(self):
        self.app.run()
        self.assertFalse(self.app.exception, [e.value for e in self.app.exception])

    def language_list(self):
        [box] = [box for box in self.app.selectbox if box.proto.form_id == 'language_form']
        return box

    def save(self):
        [button] = [button for button in self.app.button if button.proto.form_id == 'language_form']
        button.click()
        self.run_app()

    @staticmethod
    def stored():
        with open('config.json', encoding='utf-8') as handle:
            return json.load(handle)['language']

    def test_offer_every_language_from_another_folder(self):
        self.assertFalse(os.path.exists('locale'))
        self.open_settings('en')
        self.assertEqual(self.language_list().options, ALL)
        self.assertEqual(self.language_list().value, 'English (en)')

    def test_show_the_configured_one_and_keep_it_when_saved_unchanged(self):
        for language, shown in (('de', 'Deutsch (de)'), ('cs', 'Čeština (cs)')):
            with self.subTest(language=language):
                self.open_settings(language)
                self.assertEqual(self.language_list().value, shown)
                self.save()
                self.assertEqual(self.stored(), language)
                self.assertEqual(self.language_list().value, shown)

    def test_store_another_one_that_is_chosen(self):
        self.open_settings('de')
        self.language_list().set_value('Français (fr)')
        self.save()
        self.assertEqual(self.stored(), 'fr')
        self.assertEqual(self.language_list().value, 'Français (fr)')

    def test_and_english(self):
        self.open_settings('de')
        self.language_list().set_value('English (en)')
        self.save()
        self.assertEqual(self.stored(), 'en')

    def test_leave_out_a_language_that_has_no_catalogue(self):
        self.open_settings('en')
        # The module the view has just imported, not the one imported above.
        with mock.patch.object(sys.modules['i18n'], '_LOCALE_DIR', self.catalogues('de', 'cs')):
            self.run_app()
        self.assertEqual(self.language_list().options,
                         ['English (en)', 'Deutsch (de)', 'Čeština (cs)'])


if __name__ == '__main__':
    unittest.main()
