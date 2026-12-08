"""
What Python 3.15 changed under the application (issue #669) - held in place
for the versions before it too.

Two of its changes reach this code directly. Text files are read and
written as UTF-8 unless the code says otherwise (PEP 686); up to 3.14 it was
the locale's encoding, cp1252 on a German Windows, so a file opened without
an encoding was read one way by one version and another way by the next.
And importlib.metadata no longer answers None for what a broken
installation lacks, but raises - which ended the check for missing packages
before it had looked at a single one.

The third, that the import system no longer falls back on load_module(),
struck spyne's copy of six and is tested where it struck, in
test_TimeTrackerSOAP_Server.py.
"""

import ast
import importlib
import os
import shutil
import sys
import tempfile
import unittest
import warnings
from importlib.metadata import PathDistribution
from pathlib import Path
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path.append(REPO_ROOT)

import install  # noqa: E402
from tt.TimeTracker import TimeTracker  # noqa: E402

tracker_module = importlib.import_module('tt.TimeTracker')

# Everything that runs as part of the application or is handed to its users
# to run. The tests are left out: they write files of their own, for
# themselves, and what they write is ASCII.
APPLICATION_FOLDERS = ('tt', 'sl', 'examples', 'php-server')


class TestTheInstalledPackages(unittest.TestCase):
    """
    The check for missing packages - at startup, and in install.py - on an
    installation that an interrupted pip left behind: one dist-info folder
    without its METADATA file, and one whose METADATA has no Name.

    Up to 3.14 both came back as None - from 3.12 on with a
    DeprecationWarning saying "will raise KeyErrors" - and 3.15 raises. The
    tests turn that warning into an error, so that they find the old code
    wanting from 3.12 on and not only on 3.15. On 3.11 the old code still
    worked, and there they pass with it.
    """

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix='tc-installed-')
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        site = Path(self.scratch, 'site-packages')
        self.distributions = []
        for folder, metadata in (
                ('healthy-1.0.dist-info', 'Metadata-Version: 2.1\nName: Healthy\nVersion: 1.0\n'),
                ('without_metadata-1.0.dist-info', None),
                ('without_name-1.0.dist-info', 'Metadata-Version: 2.1\nVersion: 1.0\n')):
            path = site / folder
            path.mkdir(parents=True)
            if metadata is not None:
                path.joinpath('METADATA').write_text(metadata, encoding='utf-8')
            self.distributions.append(PathDistribution(path))

        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.scratch)
        with open('requirements.txt', 'w', encoding='utf-8') as handle:
            handle.write('# a comment\nHealthy==1.0\nmissing-one\n')

        strict = warnings.catch_warnings()
        strict.__enter__()
        self.addCleanup(strict.__exit__, None, None, None)
        warnings.simplefilter('error', DeprecationWarning)

    def _installed(self, module):
        return mock.patch.object(module, 'distributions', return_value=list(self.distributions))

    def test_the_broken_ones_are_left_out_and_the_rest_counted(self):
        for module in (tracker_module, install):
            with self.subTest(module=module.__name__), self._installed(module):
                self.assertEqual(module._installed_package_names(), {'healthy'})

    def test_so_the_check_at_startup_installs_what_is_missing(self):
        """Not "An unexpected error occurred during dependency check" - and nothing installed."""
        with self._installed(tracker_module), \
                mock.patch('subprocess.check_call') as pip, \
                mock.patch('sys.exit') as leaving, \
                mock.patch('builtins.print'):
            TimeTracker.__new__(TimeTracker)._check_and_install_dependencies()
        pip.assert_called_once()
        self.assertEqual(pip.call_args.args[0][-1], 'missing-one')
        leaving.assert_called_once_with(0)

    def test_and_so_does_install_py(self):
        """It did not even say why: the error went straight through."""
        with self._installed(install), \
                mock.patch('subprocess.check_call') as pip, \
                mock.patch('builtins.print'):
            install.check_and_install_requirements()
        pip.assert_called_once()
        self.assertEqual(pip.call_args.args[0][4:], ['missing-one'])


def _application_files():
    for name in sorted(os.listdir(REPO_ROOT)):
        if name.endswith('.py'):
            yield os.path.join(REPO_ROOT, name)
    for folder in APPLICATION_FOLDERS:
        for directory, subfolders, names in os.walk(os.path.join(REPO_ROOT, folder)):
            subfolders[:] = sorted(sub for sub in subfolders if sub != '__pycache__')
            for name in sorted(names):
                if name.endswith('.py'):
                    yield os.path.join(directory, name)


def _opened_without_an_encoding(source):
    """
    The calls in source that open a text file and leave its encoding to
    the Python version: open(), io.open() and os.fdopen() in a text mode,
    and pathlib's read_text() and write_text(), without an encoding.

    A mode that is not written out as a constant counts as a text mode -
    the reader cannot tell otherwise either.
    """
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        callee = ast.unparse(node.func)
        keywords = {keyword.arg: keyword.value for keyword in node.keywords}
        if callee in ('open', 'io.open', 'os.fdopen'):
            mode = keywords.get('mode', node.args[1] if len(node.args) > 1 else None)
            if isinstance(mode, ast.Constant) and 'b' in str(mode.value):
                continue
            named = 'encoding' in keywords or len(node.args) > 3
        elif callee.endswith('.read_text'):
            named = 'encoding' in keywords or len(node.args) > 0
        elif callee.endswith('.write_text'):
            named = 'encoding' in keywords or len(node.args) > 1
        else:
            continue
        if not named:
            found.append((node.lineno, ast.unparse(node)))
    return found


class TestTextFilesSayHowTheyAreEncoded(unittest.TestCase):
    """
    So that every Python version reads them alike. The REST and SOAP servers
    and the update check read config.json in the locale's encoding, all the
    rest of the application as UTF-8. As the application writes it, the file
    is plain ASCII and reads the same either way; edited by hand, with an
    umlaut in it, it did not - on Windows before 3.15, and differently from
    3.15 on.
    """

    def test_everywhere_in_the_application(self):
        found = []
        for path in _application_files():
            with open(path, encoding='utf-8') as handle:
                source = handle.read()
            found += ['%s:%d: %s' % (os.path.relpath(path, REPO_ROOT), line, call)
                      for line, call in _opened_without_an_encoding(source)]
        self.assertEqual(found, [], 'open with encoding=\'utf-8\'')

    def test_the_files_looked_at_are_the_application(self):
        names = {os.path.relpath(path, REPO_ROOT).replace(os.sep, '/') for path in _application_files()}
        for expected in ('TimeTrackerSOAP_Server.py', 'TimeTrackerREST_Server.py',
                         'update.py', 'install.py', 'tt/TimeTracker.py', 'sl/SL_Menu.py'):
            self.assertIn(expected, names)
        self.assertFalse([name for name in names if name.startswith('tests/')])


class TestWhatCountsAsOpenedWithoutAnEncoding(unittest.TestCase):

    def assertFound(self, source):
        self.assertTrue(_opened_without_an_encoding(source), source)

    def assertNotFound(self, source):
        self.assertEqual(_opened_without_an_encoding(source), [], source)

    def test_a_text_mode_without_an_encoding(self):
        for source in ("open(p)", "open(p, 'r')", "open(p, mode='w')", "io.open(p, 'a')",
                       "os.fdopen(fd, 'w')", "open(p, mode)", "Path(p).read_text()",
                       "path.write_text(text)", "open(p, 'r', -1)"):
            with self.subTest(source=source):
                self.assertFound(source)

    def test_but_not_with_one(self):
        for source in ("open(p, encoding='utf-8')", "open(p, 'r', encoding='utf-8')",
                       "open(p, 'r', -1, 'utf-8')", "os.fdopen(fd, 'w', encoding='utf-8')",
                       "path.read_text(encoding='utf-8')", "path.read_text('utf-8')",
                       "path.write_text(text, encoding='utf-8')", "path.write_text(text, 'utf-8')"):
            with self.subTest(source=source):
                self.assertNotFound(source)

    def test_nor_in_a_binary_mode(self):
        for source in ("open(p, 'rb')", "open(p, mode='wb')", "os.fdopen(fd, 'r+b')",
                       "zip_ref.open(name)", "webbrowser.open(url)"):
            with self.subTest(source=source):
                self.assertNotFound(source)


if __name__ == '__main__':
    unittest.main()
