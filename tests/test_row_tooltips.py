"""
The buttons on the rows of Today's Tasks and Task Planning take their
tooltips from CSS, not from help= (issue #649).

Streamlit 1.55 draws a button with help= twice - once inside the tooltip's
target, once as a hidden copy - so every row carried some 35 elements more
than it needed. The text is the same on every row of a kind, so one CSS rule
per kind serves them all.

Also here: the rules for `[data-testid="column"]` are gone. Streamlit 1.55
names its columns stColumn, so they never matched anything.
"""

import ast
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import date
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

ROW_KEYS = ('start_today_task', 'edit_today_task', 'done_today_task',
            'start_task_planning', 'edit_task_planning', 'today_task_planning', 'done_task_planning')


class NoOutbox:
    """The sync queue, switched off whatever config.json says."""

    def append(self, op, **fields):
        pass


def _source():
    with open(VIEW, encoding='utf-8') as handle:
        return handle.read()


def _functions(*names, translate=lambda text: text):
    """The named top-level functions of SL_Menu.py, run with the given _()."""
    tree = ast.parse(_source(), VIEW)
    body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    namespace = {'_': translate}
    exec(compile(ast.Module(body=body, type_ignores=[]), VIEW, 'exec'), namespace)
    return namespace


class TestTheButtonsAsWritten(unittest.TestCase):

    def _row_buttons(self):
        """Every st.button() call whose key starts with one of the row prefixes."""
        found = []
        for node in ast.walk(ast.parse(_source(), VIEW)):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == 'button'):
                key = next((k.value for k in node.keywords if k.arg == 'key'), None)
                if isinstance(key, ast.JoinedStr) and isinstance(key.values[0], ast.Constant) \
                        and key.values[0].value.startswith(ROW_KEYS):
                    found.append(node)
        return found

    def test_no_row_button_has_help(self):
        buttons = self._row_buttons()
        self.assertEqual(len(buttons), 11, 'three in Today, four in each of the two Planning lists')
        self.assertEqual([b.lineno for b in buttons if any(k.arg == 'help' for k in b.keywords)], [])

    def test_nor_the_priority_field(self):
        """Its label is hidden, and its tooltip is CSS too."""
        for node in ast.walk(ast.parse(_source(), VIEW)):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == 'number_input'
                    and any(k.arg == 'key' and 'today_priority_key' in ast.unparse(k.value)
                            for k in node.keywords)):
                self.assertFalse(any(k.arg == 'help' for k in node.keywords))
                return
        self.fail('the priority field of the today rows is not there any more')

    def test_the_rules_for_columns_that_never_matched_are_gone(self):
        self.assertNotIn('data-testid="column"', _source())


class TestTheTooltips(unittest.TestCase):

    def test_one_rule_for_each_kind_of_row_button(self):
        css = _functions('_css_string', '_row_tooltip_css')['_row_tooltip_css']()
        expected = {'start_today_task': 'Start work on task', 'edit_today_task': 'Edit Task',
                    'done_today_task': 'Done', 'start_task_planning': 'Start work on task',
                    'edit_task_planning': 'Edit Task', 'today_task_planning': 'Today',
                    'done_task_planning': 'Done'}
        for prefix, text in expected.items():
            with self.subTest(prefix=prefix):
                self.assertIn('[class*="st-key-%s"]:hover::after { content: "%s"; }' % (prefix, text), css)

    def test_in_the_interface_s_language(self):
        import gettext
        catalog = gettext.translation('timetracker', os.path.join(REPO, 'locale'), languages=['de'])
        css = _functions('_css_string', '_row_tooltip_css', translate=catalog.gettext)['_row_tooltip_css']()
        self.assertIn('content: "Arbeit an Aufgabe beginnen";', css)
        self.assertIn('content: "Heute";', css)

    def test_a_text_is_shown_as_it_is(self):
        """Quotes and backslashes in a translation would otherwise end the CSS string."""
        css_string = _functions('_css_string')['_css_string']
        self.assertEqual(css_string('say "hi"'), '"say \\"hi\\""')
        self.assertEqual(css_string('a\\b'), '"a\\\\b"')
        self.assertEqual(css_string('two\nlines'), '"two lines"')


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestTheRowsInThePage(unittest.TestCase):

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix='tc-row-tooltips-')
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.scratch)
        environment = mock.patch.dict(
            os.environ, {'TC_CONFIG_DIR': os.path.join(self.scratch, 'config')})
        environment.start()
        self.addCleanup(environment.stop)
        os.makedirs(os.path.join(self.scratch, 'config'))
        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump({'language': 'en', 'data_file': 'data.json', 'mcp_server_enabled': False,
                       'update': {'github_repo': ''}}, handle)
        tracker = TimeTracker('data.json', op_outbox=NoOutbox())
        tracker.add_main_project('Alpha')
        tracker.add_task('Alpha', 'One', due_date=date.today().isoformat(), today=True)

    def _open(self, menu):
        app = AppTest.from_file(VIEW, default_timeout=60)
        app.session_state['menu'] = menu
        app.run()
        self.assertFalse(app.exception, [e.value for e in app.exception])
        return app

    def test_the_rows_have_no_help_and_the_page_has_the_rules(self):
        for menu, prefixes in (('today_view', ('start_today_task', 'edit_today_task', 'done_today_task')),
                               ('task_planning', ('start_task_planning', 'edit_task_planning',
                                                  'today_task_planning', 'done_task_planning'))):
            with self.subTest(menu=menu):
                app = self._open(menu)
                buttons = [b for b in app.button if b.key and b.key.startswith(prefixes)]
                self.assertEqual(len(buttons), len(prefixes))
                self.assertEqual([b.key for b in buttons if b.help], [])
                styles = '\n'.join(m.value for m in app.markdown if '<style>' in m.value)
                for prefix in prefixes:
                    self.assertIn('[class*="st-key-%s"]:hover::after { content: ' % prefix, styles)


if __name__ == '__main__':
    unittest.main()
