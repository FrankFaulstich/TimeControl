"""
A click on the header of a settings section opens or closes it, every time
(issue #679).

A section got its remembered state as expanded=, which is part of an
element's identity: after a click the next run drew it as a different one,
and the next click on the same header went to the one that was gone. Every
second click was lost, until some other run came in between.

The clicks are what the browser sends: the expander's new state under the
element id the page shows, with the next run. AppTest has nothing of its own
for an expander - see _click().
"""

import ast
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

from tt.TimeTracker import TimeTracker

KEY = 'settings_expander_'

# The sections that are one form, which can be saved as it stands.
FORMS = ('language', 'report_format', 'port', 'email', 'css', 'view_mode',
         'project_groups', 'long_lists', 'mcp')


def _calls(name):
    """Every call of that function or method in the interface's source."""
    with open(VIEW, encoding='utf-8') as handle:
        tree = ast.parse(handle.read(), VIEW)
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call)
            and getattr(node.func, 'id', getattr(node.func, 'attr', None)) == name]


# Every section there is, in the order of the source.
SECTIONS = [call.args[0].value for call in sorted(_calls('_settings_section'), key=lambda c: c.lineno)]


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestTheHeaderOfASection(unittest.TestCase):

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix='tc-sections-')
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.scratch)
        # A fresh one is signed in nowhere, so the section for an invitation
        # code is there, inside the one for the sync server.
        environment = mock.patch.dict(
            os.environ, {'TC_CONFIG_DIR': os.path.join(self.scratch, 'config')})
        environment.start()
        self.addCleanup(environment.stop)
        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump({'language': 'en', 'data_file': 'data.json',
                       'mcp_server_enabled': False, 'update': {'github_repo': ''}}, handle)
        TimeTracker('data.json', op_outbox=None)

        self.app = AppTest.from_file(VIEW, default_timeout=20)
        self._show('settings')

    def _show(self, menu):
        self.app.session_state['menu'] = menu
        self._run()

    def _run(self):
        self.app.run()
        self._no_exception()

    def _no_exception(self):
        self.assertFalse(self.app.exception, [e.value for e in self.app.exception])

    def _section(self, name):
        """By its key, which the element's id ends with."""
        found = [e for e in self.app.expander if e.proto.id.endswith('-' + KEY + name)]
        self.assertEqual(len(found), 1, [e.proto.id for e in self.app.expander])
        return found[0]

    def _click(self, name, open_):
        """
        The section's header clicked: its new state, and the run that follows
        - with whatever else was done on the page since the last one.
        """
        states = self.app._tree.get_widget_states()
        state = states.widgets.add()
        state.id = self._section(name).proto.id
        state.bool_value = open_
        self.app._run(states)
        self._no_exception()

    def _submit(self, name):
        """The Save button of the section's form pressed, for the next run."""
        [save] = [b for b in self._section(name).button if b.form_id]
        save.click()

    def assertOpen(self, name, open_=True):
        self.assertEqual(self._section(name).proto.expanded, open_, name)
        self.assertEqual(self.app.session_state['settings_expanded_sections'].get(name, False), open_, name)

    def test_all_of_them_are_on_the_page(self):
        """What the tests below go through, the one inside another included."""
        on_the_page = [e.proto.id.split(KEY)[1] for e in self.app.expander if KEY in e.proto.id]
        self.assertEqual(sorted(on_the_page), sorted(SECTIONS))
        self.assertIn('sync_register', SECTIONS)
        self.assertLessEqual(set(FORMS), set(SECTIONS))
        for name in SECTIONS:
            self.assertOpen(name, False)

    def test_opens_it_and_the_next_click_closes_it(self):
        """And it is the same element all along, or the next click would miss it."""
        for name in SECTIONS:
            with self.subTest(section=name):
                before = self._section(name).proto.id
                for open_ in (True, False, True, False):
                    self._click(name, open_)
                    self.assertOpen(name, open_)
                    self.assertEqual(self._section(name).proto.id, before)

    def test_the_others_stay_as_they_are(self):
        self._click('port', True)
        self._click('css', True)
        self._click('port', False)
        self._run()
        for name in SECTIONS:
            self.assertOpen(name, name == 'css')

    def test_the_state_outlasts_a_visit_elsewhere(self):
        self._click('port', True)
        self._click('css', True)
        self._click('css', False)
        self._show('list_main_projects')
        self._show('settings')
        self.assertOpen('port')
        self.assertOpen('css', False)
        self._click('port', False)
        self.assertOpen('port', False)

    def test_saving_leaves_the_section_open_under_what_it_says(self):
        for name in FORMS:
            with self.subTest(section=name):
                self._click(name, True)
                self._submit(name)
                self._run()
                self.assertEqual(len(self.app.success), 1)
                self.assertOpen(name)
                self._click(name, False)
                self.assertOpen(name, False)

    def test_and_one_below_it(self):
        self._click('port', True)
        self._click('long_lists', True)
        self._submit('port')
        self._run()
        self.assertEqual(len(self.app.success), 1)
        self.assertOpen('port')
        self.assertOpen('long_lists')

    def test_a_click_that_comes_with_a_form_saved_above_is_kept(self):
        """
        Saving ends the run before the clicked section is reached. Streamlit
        1.55 then dropped the click.
        """
        self._click('port', True)
        for open_ in (True, False):
            with self.subTest(open=open_):
                self._submit('port')
                self._click('long_lists', open_)
                self.assertEqual(len(self.app.success), 1)
                self.assertOpen('long_lists', open_)
                self.assertOpen('port')

    def test_and_one_that_comes_with_its_own_form_saved(self):
        self._click('port', True)
        self._submit('port')
        self._click('port', False)
        self.assertEqual(len(self.app.success), 1)
        self.assertOpen('port', False)


class TestEveryExpander(unittest.TestCase):

    def test_with_a_key_is_not_given_its_state_as_expanded(self):
        """Which would make it another element whenever the state changes."""
        calls = _calls('expander')
        self.assertTrue(calls)
        for call in calls:
            given = {keyword.arg: keyword.value for keyword in call.keywords}
            if 'key' in given:
                with self.subTest(line=call.lineno):
                    self.assertIsInstance(given.get('expanded', ast.Constant(False)), ast.Constant)
                    # expanded is also the second positional argument.
                    self.assertEqual(len(call.args), 1)


if __name__ == '__main__':
    unittest.main()
