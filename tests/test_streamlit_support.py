"""
The tests that run the interface through Streamlit's AppTest skip where
streamlit is not installed, and only there (issue #669).

Until then each of them caught any ImportError on its way to AppTest and
took it for streamlit not being there - including one from a streamlit that
is installed and broken on a new Python version, which is exactly what these
tests would have to show. Every test module that imports from streamlit is
held to tests/streamlit_support.py here, a new one included.
"""

import ast
import builtins
import importlib.machinery
import importlib.util
import os
import shutil
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(TESTS_DIR)
sys.path.append(REPO_ROOT)

from tests.streamlit_support import importing_streamlit


def _parse(path):
    with open(path, encoding='utf-8') as f:
        return ast.parse(f.read(), path)


def _is_an_import_from_streamlit(node):
    if isinstance(node, ast.ImportFrom):
        return node.level == 0 and node.module.split('.')[0] == 'streamlit'
    if isinstance(node, ast.Import):
        return any(alias.name.split('.')[0] == 'streamlit' for alias in node.names)
    return False


def _imports_streamlit_at_its_top(path):
    """Whether the module at path imports from streamlit when it is loaded - not only inside a function or class."""
    pending = list(_parse(path).body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if _is_an_import_from_streamlit(node):
            return True
        pending.extend(ast.iter_child_nodes(node))
    return False


def _named(node):
    """The name a call is made by: `patch` for both patch(...) and mock.patch(...)."""
    return getattr(node, 'id', getattr(node, 'attr', None))


def _unguarded_streamlit(path):
    """
    The lines of the module at path that import from streamlit other than
    through `with importing_streamlit():`.

    That is an import statement outside one, and a mock.patch() of a
    streamlit target outside one, which imports the target's module itself -
    unless that module was imported through one before: at the module's top,
    or further up in the same function. A decorator runs before its
    function's body, so only an import at the top counts for it.
    """
    def guards(node):
        return isinstance(node, ast.With) and any(
            isinstance(item.context_expr, ast.Call) and _named(item.context_expr.func) == 'importing_streamlit'
            for item in node.items)

    unguarded = []
    imported = []   # (function or None for the module's top, line, module name)
    patches = []    # (line, the target's module, function)
    pending = [(_parse(path), False, None)]
    while pending:
        node, guarded, function = pending.pop()
        guarded = guarded or guards(node)
        if _is_an_import_from_streamlit(node):
            if not guarded:
                unguarded.append(node.lineno)
            elif isinstance(node, ast.Import):
                imported.extend((function, node.lineno, alias.name) for alias in node.names)
            else:
                imported.extend((function, node.lineno, name) for name in
                                [node.module] + ['%s.%s' % (node.module, alias.name) for alias in node.names])
        if (isinstance(node, ast.Call) and _named(node.func) == 'patch' and node.args
                and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
                and node.args[0].value.split('.')[0] == 'streamlit' and not guarded):
            patches.append((node.lineno, node.args[0].value.rpartition('.')[0], function))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            pending.extend((decorator, guarded, function) for decorator in node.decorator_list)
            pending.extend((child, guarded, node) for child in ast.iter_child_nodes(node)
                           if child not in node.decorator_list)
        else:
            pending.extend((child, guarded, function) for child in ast.iter_child_nodes(node))
    for line, module, function in patches:
        if not any((where is None or (where is function and at < line))
                   and (name == module or name.startswith(module + '.'))
                   for where, at, name in imported):
            unguarded.append(line)
    return sorted(unguarded)


def _streamlit_test_modules():
    """The file names of the test modules that import from streamlit when they are loaded."""
    return sorted(name for name in os.listdir(TESTS_DIR)
                  if name.startswith('test') and name.endswith('.py')
                  and _imports_streamlit_at_its_top(os.path.join(TESTS_DIR, name)))


def _load_again(name, installed, broken):
    """
    Runs the test module `name` once more, as Python would on loading it.

    `installed` is what importlib.util.find_spec() says about streamlit,
    and `broken` is the error every import from streamlit then fails with.
    """
    real_find_spec = importlib.util.find_spec
    real_import = builtins.__import__

    def find_spec(module, package=None):
        if module.split('.')[0] == 'streamlit':
            return importlib.machinery.ModuleSpec(module, None) if installed else None
        return real_find_spec(module, package)

    def breaking(module, globals=None, locals=None, fromlist=(), level=0):
        if level == 0 and module.split('.')[0] == 'streamlit':
            raise broken
        return real_import(module, globals, locals, fromlist, level)

    spec = importlib.util.spec_from_file_location('_%s_again' % name[:-3], os.path.join(TESTS_DIR, name))
    again = importlib.util.module_from_spec(spec)
    with mock.patch.object(importlib.util, 'find_spec', find_spec), \
            mock.patch.object(builtins, '__import__', breaking), \
            mock.patch.object(sys, 'path', list(sys.path)):
        spec.loader.exec_module(again)
    return again


class TestEveryStreamlitTestModule(unittest.TestCase):

    def test_they_are_found(self):
        found = _streamlit_test_modules()
        self.assertIn('test_task_forms.py', found)
        self.assertIn('test_auto_refresh.py', found)
        # Imports streamlit only inside two of its tests - see the next test.
        self.assertNotIn('test_TimeTrackerSL_GUI.py', found)

    def test_every_import_from_streamlit_goes_through_the_helper(self):
        # Inside a test as much as at the top, and the one mock.patch() does
        # as well: on Python 3.15, an error from a broken streamlit that
        # reaches unittest as it is can end the whole run - see
        # streamlit_support.py.
        names = [name for name in sorted(os.listdir(TESTS_DIR)) if name.startswith('test') and name.endswith('.py')]
        self.assertIn('test_TimeTrackerSL_GUI.py', names)
        for name in names:
            with self.subTest(name):
                self.assertEqual(_unguarded_streamlit(os.path.join(TESTS_DIR, name)), [])

    def test_fails_to_load_where_streamlit_is_installed_and_broken(self):
        for name in _streamlit_test_modules():
            with self.subTest(name):
                # A dependency of streamlit's, broken the way a new Python
                # version breaks one.
                broken = ModuleNotFoundError("No module named 'pyarrow.lib'", name='pyarrow.lib')
                with self.assertRaises(ImportError) as caught:
                    _load_again(name, installed=True, broken=broken)
                error = caught.exception
                # Plain, not ModuleNotFoundError, whose traceback Python 3.15
                # would look up the broken package for - see streamlit_support.py.
                self.assertIs(type(error), ImportError)
                self.assertIn('streamlit is installed and does not import', str(error))
                self.assertIn("No module named 'pyarrow.lib'", str(error))
                # Where it failed: the module's own import line.
                self.assertIn(name, str(error))
                self.assertIsNone(error.__cause__)
                self.assertTrue(error.__suppress_context__)

    def test_loads_and_skips_where_streamlit_is_not_installed(self):
        for name in _streamlit_test_modules():
            with self.subTest(name):
                # Never asked for: not installed means not imported at all.
                again = _load_again(name, installed=False,
                                    broken=AssertionError('imported from streamlit although it is not installed'))
                self.assertIsNone(again.AppTest)


class TestTheCheckForUnguardedImports(unittest.TestCase):
    """_unguarded_streamlit() itself, on a module with every case in it."""

    SAMPLE = textwrap.dedent('''\
        import unittest
        from unittest import mock
        from unittest.mock import patch
        from tests.streamlit_support import importing_streamlit

        with importing_streamlit():
            import streamlit.runtime.state
        from streamlit.testing.v1 import AppTest            # unguarded


        class Sample(unittest.TestCase):

            def test_imported_first(self):
                with importing_streamlit():
                    import streamlit.web.cli
                with mock.patch('streamlit.web.cli.main'):
                    pass

            def test_imported_first_by_name(self):
                with importing_streamlit():
                    from streamlit.web import cli
                with patch('streamlit.web.cli.main'):
                    pass

            def test_imported_too_late(self):
                with mock.patch('streamlit.web.cli.main'):          # unguarded
                    pass
                with importing_streamlit():
                    import streamlit.web.cli

            def test_imported_at_the_top(self):
                with mock.patch('streamlit.runtime.state.SessionState'):
                    pass

            def test_imported_by_the_patch(self):
                with mock.patch('streamlit.config.get_option'):     # unguarded
                    pass

            def test_imported_by_a_bare_patch(self):
                with patch('streamlit.config.get_option'):          # unguarded
                    pass

            def test_patched_inside_the_helper(self):
                with importing_streamlit(), mock.patch('streamlit.config.get_option'):
                    pass

            def test_imported_only_in_another_test(self):
                with mock.patch('streamlit.web.cli.main'):          # unguarded
                    pass

            def test_imported_under_another_with(self):
                with mock.patch('os.getcwd'):
                    from streamlit import config                     # unguarded

            @mock.patch('streamlit.web.cli.main')                   # unguarded
            def test_decorated_before_its_import(self, main):
                with importing_streamlit():
                    import streamlit.web.cli

            @mock.patch('streamlit.runtime.state.SessionState')
            def test_decorated_after_the_top_import(self, state):
                from streamlit import config                         # unguarded

            def test_decorating_after_the_import(self):
                with importing_streamlit():
                    import streamlit.web.cli

                @mock.patch('streamlit.web.cli.main')
                def started(main):
                    pass
                started()

            def test_not_about_streamlit(self):
                with mock.patch('os.getcwd'):
                    import json
        ''')

    def test_finds_each_unguarded_line_and_no_other(self):
        scratch = tempfile.mkdtemp(prefix='timecontrol_streamlit_check_')
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        sample = os.path.join(scratch, 'test_sample.py')
        with open(sample, 'w', encoding='utf-8') as f:
            f.write(self.SAMPLE)
        expected = [number for number, line in enumerate(self.SAMPLE.splitlines(), 1) if '# unguarded' in line]
        self.assertEqual(len(expected), 8)
        self.assertEqual(_unguarded_streamlit(sample), expected)


class TestImportingStreamlit(unittest.TestCase):

    def test_lets_any_other_error_through_as_it_is(self):
        error = ValueError('not about importing')
        with self.assertRaises(ValueError) as caught, importing_streamlit():
            raise error
        self.assertIs(caught.exception, error)

    def test_changes_nothing_where_the_import_works(self):
        with importing_streamlit():
            imported = True
        self.assertTrue(imported)


if __name__ == '__main__':
    unittest.main()
