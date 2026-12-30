"""
config.json survives whatever goes wrong while it is saved, and one that
cannot be read is left for its owner to repair (issue #724).

It was opened for writing in four places, which empties it first. A process
stopped right then, or a full disk, left an empty or a cut-off file, and the
next start wrote a new one over it that said nothing but the language: where
the tasks are kept, the mail import and the salt of the encryption were gone.

A write that fails is a real one here: the child process that saves may only
write files of a few bytes, so the system refuses the rest, as it does on a
full disk. Everything happens in directories of their own, with TC_CONFIG_DIR
pointing into them, for the synchronisation state.
"""

import contextlib
import errno
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
import zipfile
from datetime import date
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
VIEW = os.path.join(REPO_ROOT, 'sl', 'SL_Menu.py')
sys.path.append(REPO_ROOT)

from tests.streamlit_support import importing_streamlit, streamlit_installed

# None where streamlit is not installed, and only there (issue #669).
AppTest = None
if streamlit_installed():
    with importing_streamlit():
        from streamlit.testing.v1 import AppTest

import TimeTrackerSL_GUI
import update
from tt import config_file, sync_secret
from tt.TimeTracker import TimeTracker

SETTINGS = {'language': 'en', 'data_file': 'data.json', 'mcp_server_enabled': False,
            'email': {'enabled': False, 'user': 'somebody'},
            'sync': {'enabled': False, 'e2ee': {'enabled': False, 'salt': '00ff'}}}

# What somebody finds after editing the file by hand, or after an earlier
# version was stopped while saving.
UNREADABLE = {
    'a missing comma': b'{"language": "de" "data_file": "work.json"}',
    'cut off half way': b'{\n    "language": "de",\n    "data_f',
    'empty': b'',
    'not an object': b'["language", "de"]',
    'null': b'null',
    'not UTF-8': '{"language": "de", "data_file": "Aufträge.json"}'.encode('cp1252'),
}

WINDOW = SimpleNamespace(width=1024, height=768, x=50, y=75)


class ScratchDirectory(unittest.TestCase):

    def setUp(self):
        self.scratch = os.path.realpath(tempfile.mkdtemp(prefix='tc-config-'))
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.scratch)
        environment = mock.patch.dict(os.environ, {'TC_CONFIG_DIR': os.path.join(self.scratch, 'sync')})
        environment.start()
        self.addCleanup(environment.stop)

    @staticmethod
    def put(content):
        """Writes config.json: bytes as they are, anything else as JSON."""
        with open('config.json', 'wb') as handle:
            handle.write(content if isinstance(content, bytes) else json.dumps(content).encode())

    @staticmethod
    def content():
        with open('config.json', 'rb') as handle:
            return handle.read()

    def stored(self):
        return json.loads(self.content().decode('utf-8'))

    def leftovers(self):
        return [name for name in os.listdir('.') if name.startswith('.tmp_')]

    def child(self, code):
        """Runs this in a process of its own, in the scratch directory."""
        return subprocess.run(
            [sys.executable, '-c', textwrap.dedent(code)], cwd=self.scratch,
            # No bytecode: Python up to 3.12 at least would put cut-off files
            # into its caches where DISK_FULL applies, and fail on them later.
            env=dict(os.environ, PYTHONPATH=REPO_ROOT, PYTHONIOENCODING='utf-8',
                     PYTHONDONTWRITEBYTECODE='1'),
            capture_output=True, text=True, encoding='utf-8', timeout=120)


class TestReading(ScratchDirectory):

    def test_what_the_file_says(self):
        self.put(SETTINGS)
        self.assertEqual(config_file.read(), SETTINGS)

    def test_no_file_is_no_settings(self):
        self.assertEqual(config_file.read(), {})

    def test_one_that_cannot_be_read_is_not_the_same(self):
        for what, content in UNREADABLE.items():
            with self.subTest(what):
                self.put(content)
                with self.assertRaises(config_file.ConfigUnreadable) as caught:
                    config_file.read()
                self.assertTrue(str(caught.exception))

    def test_who_only_reads_gets_the_defaults_and_is_told_why_once(self):
        """
        A server reads the settings with every request, and the file may
        break long after i18n.py was imported. On stderr: stdout belongs to
        the client of an MCP server.
        """
        def said():
            with contextlib.redirect_stderr(io.StringIO()) as err, \
                 contextlib.redirect_stdout(io.StringIO()) as out:
                self.read = config_file.read_or_defaults()
            self.assertEqual(out.getvalue(), '')
            return err.getvalue()

        self.put(SETTINGS)
        self.assertEqual((said(), self.read), ('', SETTINGS))
        for what, content in UNREADABLE.items():
            with self.subTest(what):
                self.put(content)
                self.assertIn(os.path.join(self.scratch, 'config.json') + ' cannot be read', said())
                self.assertEqual(self.read, {})
                self.assertEqual((said(), self.read), ('', {}))
        self.put(SETTINGS)
        self.assertEqual((said(), self.read), ('', SETTINGS))
        self.put(content)
        self.assertIn('cannot be read', said())

    def test_nor_is_a_folder_by_that_name(self):
        os.mkdir('config.json')
        with self.assertRaises(config_file.ConfigUnreadable):
            config_file.read()

    def refusing(self, times):
        """open() that is refused this often - Windows, while a new file is put in place."""
        really, self.tries = open, 0

        def refuse(*args, **kwargs):
            self.tries += 1
            if times is None or self.tries <= times:
                raise PermissionError(errno.EACCES, 'Access is denied')
            return really(*args, **kwargs)
        return mock.patch.object(config_file, 'open', refuse, create=True)

    def test_a_refusal_that_passes_is_waited_out(self):
        self.put(SETTINGS)
        with self.refusing(2):
            self.assertEqual(config_file.read(), SETTINGS)
        self.assertEqual(self.tries, 3)

    def test_and_one_that_does_not_is_said(self):
        self.put(SETTINGS)
        with self.refusing(None), self.assertRaisesRegex(config_file.ConfigUnreadable, 'denied'):
            config_file.read()


class TestWriting(ScratchDirectory):

    def test_all_of_it_as_it_always_looked(self):
        config_file.write(SETTINGS)
        self.assertEqual(self.content().decode().replace(os.linesep, '\n'),
                         json.dumps(SETTINGS, indent=4))
        self.assertEqual(self.leftovers(), [])

    def test_over_the_file_there_is(self):
        self.put({'language': 'fr', 'gone': True})
        config_file.write(SETTINGS)
        self.assertEqual(self.stored(), SETTINGS)

    def test_never_over_one_that_cannot_be_read(self):
        for what, content in UNREADABLE.items():
            with self.subTest(what):
                self.put(content)
                with self.assertRaises(config_file.ConfigUnreadable):
                    config_file.write(SETTINGS)
                self.assertEqual(self.content(), content)
                self.assertEqual(self.leftovers(), [])

    def test_something_that_is_no_json_leaves_the_file_alone(self):
        self.put(SETTINGS)
        with self.assertRaises(TypeError):
            config_file.write({'language': object()})
        self.assertEqual(self.stored(), SETTINGS)

    def test_a_failure_at_any_step_leaves_the_file_from_before(self):
        for step in ('fsync', 'replace'):
            with self.subTest(step):
                self.put(SETTINGS)
                with mock.patch('tt.config_file.os.' + step, side_effect=OSError(errno.ENOSPC, 'disk full')):
                    with self.assertRaisesRegex(OSError, 'disk full'):
                        config_file.write({'language': 'fr'})
                self.assertEqual(self.stored(), SETTINGS)
                self.assertEqual(self.leftovers(), [])

    def test_so_does_a_process_that_is_stopped(self):
        """What it had written so far may stay behind, beside the file."""
        for step in ('fsync', 'replace'):
            with self.subTest(step):
                self.put(SETTINGS)
                done = self.child("""
                    import os
                    from tt import config_file
                    os.%s = lambda *args: os._exit(9)
                    config_file.write({'language': 'fr'})
                    """ % step)
                self.assertEqual(done.returncode, 9, done.stderr)
                self.assertEqual(self.stored(), SETTINGS)

    def test_a_refusal_that_passes_is_waited_out(self):
        self.put(SETTINGS)
        really, refusals = os.replace, [PermissionError(errno.EACCES, 'Access is denied')] * 2

        def refuse(*args):
            if refusals:
                raise refusals.pop()
            return really(*args)
        with mock.patch('tt.config_file.os.replace', refuse):
            config_file.write({'language': 'fr'})
        self.assertEqual(self.stored(), {'language': 'fr'})

    def test_and_one_that_does_not_is_said(self):
        self.put(SETTINGS)
        with mock.patch.object(config_file, 'REPLACE_RETRY_SECONDS', 0.05), \
             mock.patch('tt.config_file.os.replace', side_effect=PermissionError(errno.EACCES, 'denied')), \
             self.assertRaises(PermissionError):
            config_file.write({'language': 'fr'})
        self.assertEqual(self.stored(), SETTINGS)
        self.assertEqual(self.leftovers(), [])

    def test_what_a_stopped_process_leaves_is_never_committed(self):
        """It holds what config.json does, the password of a mailbox included."""
        names = []
        with mock.patch('tt.config_file.os.replace', lambda source, target: names.append(source)):
            config_file.write(SETTINGS)
        with open(os.path.join(REPO_ROOT, '.gitignore'), encoding='utf-8') as handle:
            self.assertIn('.tmp_config_*.json', handle.read().split())
        self.assertRegex(os.path.basename(names[0]), r'^\.tmp_config_.*\.json$')
        self.assertEqual(os.path.dirname(names[0]), self.scratch)


@unittest.skipIf(os.name == 'nt', 'permissions and links as POSIX has them')
class TestTheFileItselfStaysWhatItWas(ScratchDirectory):

    def test_who_may_read_it(self):
        for mode in (0o600, 0o640, 0o664):
            with self.subTest(oct(mode)):
                self.put(SETTINGS)
                os.chmod('config.json', mode)
                config_file.write({'language': 'fr'})
                self.assertEqual(stat.S_IMODE(os.stat('config.json').st_mode), mode)

    def test_and_nobody_else_may_read_it_on_the_way(self):
        self.put(SETTINGS)
        os.chmod('config.json', 0o600)
        seen = []
        with mock.patch('tt.config_file.os.fsync', lambda number: seen.append(os.fstat(number))):
            config_file.write({'language': 'fr'})
        [then] = seen
        self.assertEqual(stat.S_IMODE(then.st_mode), 0o600)
        # And all of it was there to be put on the disk.
        self.assertEqual(then.st_size, len(self.content()))

    def test_a_new_one_is_like_any_other_new_file(self):
        with open('other', 'w'):
            pass
        config_file.write(SETTINGS)
        self.assertEqual(os.stat('config.json').st_mode, os.stat('other').st_mode)

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root may write anything')
    def test_one_made_read_only_is_not_replaced(self):
        self.put(SETTINGS)
        os.chmod('config.json', 0o444)
        with self.assertRaises(PermissionError):
            config_file.write({'language': 'fr'})
        self.assertEqual(self.stored(), SETTINGS)
        self.assertEqual(self.leftovers(), [])

    def test_a_link_stays_a_link(self):
        os.mkdir('elsewhere')
        with open('elsewhere/settings.json', 'w') as handle:
            json.dump(SETTINGS, handle)
        os.symlink('elsewhere/settings.json', 'config.json')
        config_file.write({'language': 'fr'})
        self.assertTrue(os.path.islink('config.json'))
        with open('elsewhere/settings.json') as handle:
            self.assertEqual(json.load(handle), {'language': 'fr'})


# From here on no file may grow past a few bytes, and a write that tries is
# refused by the system. What is written for config.json is longer.
DISK_FULL = """
import resource
resource.setrlimit(resource.RLIMIT_FSIZE, (20, resource.RLIM_INFINITY))
"""


@unittest.skipIf(os.name == 'nt', 'there is no such limit on Windows')
class TestAWriteThatFailsInEachOfTheFourPlaces(ScratchDirectory):

    def failed(self, before, code, after=''):
        """Runs `before`, then `code` on the full disk, and config.json is what it was."""
        content = self.content()
        done = self.child(textwrap.dedent(before) + DISK_FULL + textwrap.dedent(code))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.content(), content)
        self.assertEqual(self.leftovers(), [])
        return done

    def test_i18n_on_import(self):
        self.put({key: value for key, value in SETTINGS.items() if key != 'language'})
        done = self.failed('', 'import i18n')
        self.assertIn('Could not write language setting', done.stderr)
        self.assertEqual(done.stdout, '')

    def test_the_window_s_position(self):
        self.put(SETTINGS)
        done = self.failed(
            'import TimeTrackerSL_GUI\nfrom types import SimpleNamespace',
            'TimeTrackerSL_GUI.save_window_state(SimpleNamespace(width=1, height=2, x=3, y=4))')
        self.assertIn('Error saving window state', done.stdout)

    def test_restoring_the_previous_version(self):
        self.put(SETTINGS)
        with zipfile.ZipFile('prev-version.zip', 'w') as archive:
            archive.writestr('config.json', json.dumps(dict(SETTINGS, language='fr')))
        done = self.failed('import update', 'print(update.restore_previous_version())')
        self.assertIn('Error during restoration', done.stdout)
        self.assertTrue(done.stdout.rstrip().endswith('False'), done.stdout)
        self.assertTrue(os.path.exists('prev-version.zip'))

    @unittest.skipIf(AppTest is None, 'streamlit is not installed')
    def test_the_settings(self):
        self.put(SETTINGS)
        done = self.failed("""
            import sys
            sys.modules['update'] = None
            from streamlit.testing.v1 import AppTest
            app = AppTest.from_file(%r, default_timeout=60)
            app.session_state['menu'] = 'settings'
            app.run()
            """ % VIEW, """
            [box] = [box for box in app.selectbox if box.proto.form_id == 'report_format_form']
            box.set_value('html')
            [button] = [one for one in app.button if one.proto.form_id == 'report_format_form']
            button.click()
            app.run()
            assert not app.exception, [error.value for error in app.exception]
            print([error.value for error in app.error], [one.value for one in app.success])
            """)
        self.assertIn('The settings could not be saved: ', done.stdout)
        self.assertTrue(done.stdout.rstrip().endswith('[]'), done.stdout)


class TestTheLanguageOnImport(ScratchDirectory):

    LANGUAGE = 'import i18n; print(i18n._("Settings"))'

    def test_a_missing_file_is_still_created(self):
        done = self.child(self.LANGUAGE)
        self.assertEqual((done.stdout.strip(), done.stderr), ('Settings', ''))
        self.assertEqual(self.stored(), {'language': 'en'})

    def test_a_missing_language_is_still_added(self):
        self.put({'data_file': 'work.json'})
        self.child(self.LANGUAGE)
        self.assertEqual(self.stored(), {'data_file': 'work.json', 'language': 'en'})

    def test_a_complete_file_is_not_written_at_all(self):
        self.put({'language': 'de'})
        before = os.stat('config.json')
        self.assertEqual(self.child(self.LANGUAGE).stdout.strip(), 'Einstellungen')
        self.assertEqual((os.stat('config.json').st_mtime_ns, os.stat('config.json').st_ino),
                         (before.st_mtime_ns, before.st_ino))

    def test_one_that_cannot_be_read_stays_and_that_is_said(self):
        """On stderr: stdout belongs to the client of an MCP server."""
        for what, content in UNREADABLE.items():
            with self.subTest(what):
                self.put(content)
                done = self.child(self.LANGUAGE)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(done.stdout.strip(), 'Settings')
                self.assertIn('config.json cannot be read', done.stderr)
                self.assertIn(self.scratch, done.stderr)
                self.assertEqual(self.content(), content)

    def test_nor_is_one_written_that_can_be_read_a_moment_later(self):
        """All that is known of it then is that it could not be read."""
        self.put({'data_file': 'work.json'})
        done = self.child("""
            from tt import config_file
            really = config_file.read
            def refused_once(path):
                config_file.read = really
                raise config_file.ConfigUnreadable('Access is denied')
            config_file.read = refused_once
            import i18n
            """)
        self.assertIn('Access is denied', done.stderr)
        self.assertEqual(self.stored(), {'data_file': 'work.json'})


class TestTheLauncher(ScratchDirectory):

    def save_window(self):
        with contextlib.redirect_stdout(io.StringIO()) as said:
            TimeTrackerSL_GUI.save_window_state(WINDOW)
        return said.getvalue()

    def test_the_position_joins_what_is_there(self):
        self.put(SETTINGS)
        self.assertEqual(self.save_window(), '')
        self.assertEqual(self.stored(), dict(SETTINGS, window_width=1024, window_height=768,
                                             window_x=50, window_y=75))

    def test_and_a_missing_file_is_still_created(self):
        self.save_window()
        self.assertEqual(self.stored()['window_x'], 50)

    def test_one_that_cannot_be_read_stays_and_that_is_said(self):
        for what, content in UNREADABLE.items():
            with self.subTest(what):
                self.put(content)
                self.assertIn('Error saving window state', self.save_window())
                self.assertEqual(self.content(), content)

    def test_nor_is_one_written_that_can_be_read_a_moment_later(self):
        self.put(SETTINGS)
        really = config_file.read

        def refused_once(path):
            config_file.read = really
            raise config_file.ConfigUnreadable('Access is denied')
        self.addCleanup(setattr, config_file, 'read', really)
        config_file.read = refused_once
        self.assertIn('Access is denied', self.save_window())
        self.assertEqual(self.stored(), SETTINGS)

    def test_the_application_starts_with_the_defaults_then(self):
        for what, content in UNREADABLE.items():
            with self.subTest(what), \
                 mock.patch('TimeTrackerSL_GUI.subprocess.Popen') as popen, \
                 mock.patch('TimeTrackerSL_GUI.webview', None), \
                 mock.patch('TimeTrackerSL_GUI.webbrowser.open'), \
                 mock.patch('TimeTrackerSL_GUI.time.sleep'), \
                 contextlib.redirect_stdout(io.StringIO()) as said:
                self.put(content)
                TimeTrackerSL_GUI.start_streamlit_server()
                self.assertIn('8501', popen.call_args_list[0].args[0])
                self.assertIn('Could not read config.json', said.getvalue())


class TestRestoringThePreviousVersion(ScratchDirectory):

    BACKUP = dict(SETTINGS, language='fr')

    def restore(self, content, root=''):
        with zipfile.ZipFile('prev-version.zip', 'w') as archive:
            archive.writestr(root + 'config.json', content)
            archive.writestr(root + 'marker.py', 'OLD = True\n')
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertTrue(update.restore_previous_version())
        self.assertTrue(os.path.exists('marker.py'))
        return said.getvalue()

    def test_brings_the_settings_back_as_they_were(self):
        self.put(SETTINGS)
        content = json.dumps(self.BACKUP).encode()
        self.restore(content)
        self.assertEqual(self.content(), content)

    def test_also_where_there_are_none(self):
        self.restore(json.dumps(self.BACKUP))
        self.assertEqual(self.stored(), self.BACKUP)

    def test_stopped_on_the_way_leaves_the_ones_there_are(self):
        self.put(SETTINGS)
        with zipfile.ZipFile('prev-version.zip', 'w') as archive:
            archive.writestr('config.json', json.dumps(self.BACKUP))
        done = self.child("""
            import os, update
            os.replace = lambda *args: os._exit(9)
            update.restore_previous_version()
            """)
        self.assertEqual(done.returncode, 9, done.stderr)
        self.assertEqual(self.stored(), SETTINGS)

    def test_leaves_a_file_that_cannot_be_read_as_it_is(self):
        for what, content in UNREADABLE.items():
            with self.subTest(what):
                self.put(content)
                self.assertIn('config.json', self.restore(json.dumps(self.BACKUP)))
                self.assertEqual(self.content(), content)

    def test_nor_does_a_root_folder_in_the_zip_change_that(self):
        self.put(SETTINGS)
        self.restore(json.dumps(self.BACKUP), root='TimeControl-1/')
        self.assertEqual(self.stored(), self.BACKUP)
        self.put(UNREADABLE['empty'])
        self.assertIn('config.json', self.restore(json.dumps(self.BACKUP), root='TimeControl-1/'))
        self.assertEqual(self.content(), UNREADABLE['empty'])
        self.assertFalse(os.path.exists('TimeControl-1'))

    def test_and_a_good_one_when_the_backup_is_broken(self):
        for what, content in UNREADABLE.items():
            with self.subTest(what):
                self.put(SETTINGS)
                self.assertIn('config.json', self.restore(content))
                self.assertEqual(self.stored(), SETTINGS)

    def test_other_files_by_that_name_are_not_its_business(self):
        os.mkdir('plugin')
        with zipfile.ZipFile('prev-version.zip', 'w') as archive:
            archive.writestr('marker.py', '')
            archive.writestr('plugin/config.json', '[1, 2]')
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(update.restore_previous_version())
        with open('plugin/config.json') as handle:
            self.assertEqual(handle.read(), '[1, 2]')


class TestTheServers(ScratchDirectory):

    def test_start_with_the_defaults_when_it_cannot_be_read(self):
        """
        In a process of its own, and of the server only what loads the
        settings: its libraries need not be installed for that, and one of
        the three changes to its own folder when it is imported.
        """
        for name in ('MCP', 'REST', 'SOAP'):
            with self.subTest(name):
                self.put(UNREADABLE['a missing comma'])
                server = os.path.join(REPO_ROOT, 'TimeTracker%s_Server.py' % name)
                done = self.child("""
                    import ast
                    from tt import config_file
                    with open(%r, encoding='utf-8') as handle:
                        tree = ast.parse(handle.read())
                    tree.body = [node for node in tree.body
                                 if getattr(node, 'name', '') == 'load_config']
                    names = {'config_file': config_file, 'CONFIG_FILE': 'config.json'}
                    exec(compile(tree, 'server', 'exec'), names)
                    print(names['load_config']())
                    """ % server)
                self.assertEqual(done.stdout.strip(), '{}', done.stderr)
                self.assertIn('cannot be read', done.stderr)
                self.assertEqual(self.content(), UNREADABLE['a missing comma'])


class TestTheTracker(ScratchDirectory):

    def test_opens_the_configured_file(self):
        self.put({'data_file': 'work.json'})
        self.assertEqual(TimeTracker(op_outbox=mock.Mock()).file_path, 'work.json')

    def test_starts_with_a_config_that_cannot_be_read(self):
        for what, content in UNREADABLE.items():
            with self.subTest(what):
                self.put(content)
                with contextlib.redirect_stderr(io.StringIO()) as said:
                    self.assertEqual(TimeTracker().file_path, 'data.json')
                self.assertIn('config.json cannot be read', said.getvalue())
                self.assertEqual(self.content(), content)


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class TestTheInterface(ScratchDirectory):

    NOTICE = 'cannot be read, so the default settings are used'

    def setUp(self):
        super().setUp()
        modules = mock.patch.dict(sys.modules, {'update': None})
        modules.start()
        self.addCleanup(modules.stop)
        TimeTracker('data.json', op_outbox=None).add_main_project('Work')

    def open(self, menu, content=None):
        if content is not None:
            self.put(content)
        # i18n settles on a language when it is first imported, from the
        # config.json of the current directory; sys.modules is put back as it
        # was afterwards.
        sys.modules.pop('i18n', None)
        self.app = AppTest.from_file(VIEW, default_timeout=20)
        self.app.session_state['menu'] = menu
        with contextlib.redirect_stderr(io.StringIO()):
            self.run_app()

    def run_app(self):
        self.app.run()
        self.assertFalse(self.app.exception, [error.value for error in self.app.exception])

    def forms(self):
        return {button.proto.form_id for button in self.app.button if button.proto.form_id}

    def said(self, kind='error'):
        """The messages of a kind, but for the one about `update`, which setUp() keeps away."""
        return [element.value for element in getattr(self.app, kind)
                if "'update' module" not in element.value]

    def save(self, form):
        [button] = [button for button in self.app.button if button.proto.form_id == form]
        button.click()
        self.run_app()

    def failing(self):
        """A disk that is full, for config.json only."""
        return mock.patch('tt.config_file._replace', side_effect=OSError(errno.ENOSPC, 'disk full'))

    def test_says_on_every_page_that_the_settings_cannot_be_read(self):
        for menu in ('today_view', 'task_planning', 'calendar', 'reporting', 'settings'):
            with self.subTest(menu):
                self.open(menu, UNREADABLE['a missing comma'])
                [notice] = [text for text in self.said() if self.NOTICE in text]
                self.assertIn(os.path.join(self.scratch, 'config.json'), notice)
                self.assertIn('line 1 column', notice)
        self.assertEqual(self.content(), UNREADABLE['a missing comma'])

    def test_whatever_the_reason(self):
        for what, content in UNREADABLE.items():
            with self.subTest(what):
                self.open('today_view', content)
                self.assertEqual(len([text for text in self.said() if self.NOTICE in text]), 1)
                self.assertEqual(self.content(), content)

    def test_and_nothing_of_the_kind_otherwise(self):
        self.open('today_view', SETTINGS)
        self.assertEqual(self.said(), [])
        os.remove('config.json')
        self.open('today_view')
        self.assertEqual(self.said(), [])

    def test_the_settings_offer_nothing_to_save_then(self):
        self.open('settings', UNREADABLE['cut off half way'])
        self.assertEqual(self.forms(), set())
        self.assertEqual(len(self.app.expander), 0)
        self.app.button(key='settings_back').click()
        self.run_app()
        self.assertEqual(self.app.session_state['menu'], 'today_view')

    def test_and_everything_again_once_it_is_repaired(self):
        self.open('settings', UNREADABLE['cut off half way'])
        self.put(SETTINGS)
        self.run_app()
        self.assertEqual(self.said(), [])
        self.save('report_format_form')
        self.assertEqual(self.stored(), dict(SETTINGS, report_format='markdown'))

    STILL_OPEN = 'is still open here'

    def names_another_file(self):
        """Whether the page says that the settings name another data file than the one open."""
        notices = [text for text in self.said('warning') if self.STILL_OPEN in text]
        for notice in notices:
            named, still_open = ('`%s`' % os.path.join(self.scratch, name)
                                 for name in ('work.json', 'data.json'))
            self.assertIn(named + ' as the data file, but ' + still_open, notice)
        self.assertLessEqual(len(notices), 1)
        return bool(notices)

    def two_files(self):
        """The same names and numbers in both, as when one is an old copy of the other."""
        for path in ('data.json', 'work.json'):
            tracker = TimeTracker(path, op_outbox=None)
            for name in ('Rubbish', 'Real'):
                tracker.add_main_project(name)
                tracker.add_task(name, 'Task')
        with open('work.json', 'rb') as handle:
            return handle.read()

    def test_says_that_another_data_file_is_open_once_the_settings_are_back(self):
        """
        Or the notice would be gone and the tasks still missing. And nothing
        is done in the other file until the next start: the first click after
        the repair was made on a page that showed this one.
        """
        before = self.two_files()
        self.open('delete_main_project', UNREADABLE['a missing comma'])
        tracker = self.app.session_state['tracker']
        self.assertFalse(self.names_another_file())
        self.app.selectbox[0].select('Rubbish')
        [button] = [button for button in self.app.button if button.proto.form_id]
        self.put(dict(SETTINGS, data_file='work.json'))
        button.click()
        self.run_app()
        self.assertTrue(self.names_another_file())
        self.assertEqual(self.said(), [])
        self.assertIs(self.app.session_state['tracker'], tracker)
        self.assertEqual([project['main_project_name'] for project in
                          TimeTracker('data.json', op_outbox=None).list_main_projects()],
                         ['Work', 'Real'])
        with open('work.json', 'rb') as handle:
            self.assertEqual(handle.read(), before)
        self.open('today_view')
        self.assertFalse(self.names_another_file())
        self.assertEqual(self.app.session_state['tracker'].file_path, 'work.json')

    @contextlib.contextmanager
    def synchronising(self):
        """Everything but the network: which documents were compared with what has arrived."""
        with mock.patch('tt.sync_engine.ensure_started') as started, \
             mock.patch('tt.sync_engine.offer_document') as offered, \
             mock.patch('tt.sync_engine.apply_pending', return_value=None):
            yield started, offered

    SYNCHRONISED = dict(SETTINGS, sync={'enabled': True, 'server_url': 'https://sync.example.invalid'})

    def test_and_does_not_synchronise_it_until_then(self):
        """
        The settings switch it on again, and it would send the tasks of the
        wrong file to every machine. Also where the file was renamed first,
        as the notice suggests, and then put back - with a setting saved in
        between, perhaps, which begins a new one.
        """
        self.two_files()
        settings = dict(self.SYNCHRONISED, data_file='work.json')
        for meanwhile in (None, {}, {'report_format': 'markdown'}):
            with self.subTest(meanwhile), self.synchronising() as (started, offered):
                self.open('today_view', UNREADABLE['a missing comma'])
                if meanwhile is not None:
                    os.remove('config.json')
                    if meanwhile:
                        self.put(meanwhile)
                    self.run_app()
                    self.assertFalse(self.names_another_file())
                self.put(settings)
                self.run_app()
                self.assertTrue(self.names_another_file())
                self.assertIsNone(self.app.session_state['tracker'].op_outbox)
                offered.assert_not_called()
                # The worker goes by the settings all the same.
                started.assert_called_with(settings)
                self.open('today_view')
                self.assertIsNotNone(self.app.session_state['tracker'].op_outbox)
                self.assertEqual({call.args[0].file_path for call in offered.call_args_list},
                                 {'work.json'})

    def test_a_session_on_the_right_file_goes_on_as_before(self):
        """
        Changing the storage location asks for a new start as well, but what
        is entered until then is still sent - a timer stopped, for one. Also
        in a session that began without settings and turned out to be on the
        right file.
        """
        for start in (None, UNREADABLE['a missing comma']):
            with self.subTest(start), self.synchronising():
                if start:
                    self.open('today_view', start)
                    self.put(self.SYNCHRONISED)
                    self.run_app()
                else:
                    self.open('today_view', self.SYNCHRONISED)
                self.assertIsNotNone(self.app.session_state['tracker'].op_outbox)
                self.put(dict(self.SYNCHRONISED, data_file='work.json'))
                self.run_app()
                self.assertFalse(self.names_another_file())
                self.assertIsNotNone(self.app.session_state['tracker'].op_outbox)

    def test_the_same_file_by_another_name_is_no_other(self):
        names = ['data.json', './data.json', os.path.join(self.scratch, 'data.json')]
        with contextlib.suppress(OSError, NotImplementedError):
            os.symlink('data.json', 'link.json')
            names.append('link.json')
        for name in names + [None, 5, '']:
            with self.subTest(name):
                self.open('today_view', UNREADABLE['a missing comma'])
                self.put(dict(SETTINGS, data_file=name))
                self.run_app()
                self.assertFalse(self.names_another_file())

    def test_but_not_because_the_file_system_numbers_no_files(self):
        self.two_files()
        self.open('today_view', UNREADABLE['a missing comma'])
        self.put(dict(SETTINGS, data_file='work.json'))
        really = os.stat

        def unnumbered(path, *args, **kwargs):
            status = really(path, *args, **kwargs)
            if str(path).endswith(('work.json', 'data.json')):
                status = os.stat_result([status[0], 0, 0] + list(status[3:]))
            return status
        with mock.patch('os.stat', unnumbered):
            self.run_app()
            self.assertTrue(self.names_another_file())
            self.put(SETTINGS)
            self.run_app()
            self.assertFalse(self.names_another_file())

    def test_a_name_the_page_cannot_show_does_not_stop_it(self):
        self.open('today_view', UNREADABLE['a missing comma'])
        self.put(dict(SETTINGS, data_file='work\ud800.json'))
        self.run_app()
        self.assertTrue([text for text in self.said('warning') if self.STILL_OPEN in text])

    def test_and_stays_open_when_the_settings_break_later(self):
        TimeTracker('work.json', op_outbox=None).add_main_project('Real')
        self.open('today_view', dict(SETTINGS, data_file='work.json'))
        tracker = self.app.session_state['tracker']
        self.put(UNREADABLE['a missing comma'])
        self.run_app()
        self.assertFalse(self.names_another_file())
        self.assertIs(self.app.session_state['tracker'], tracker)
        self.put(dict(SETTINGS, data_file='work.json'))
        self.run_app()
        self.assertIs(self.app.session_state['tracker'], tracker)

    def test_a_file_that_breaks_while_the_form_is_open_stays_as_it_is(self):
        self.open('settings', SETTINGS)
        self.put(UNREADABLE['a missing comma'])
        self.save('report_format_form')
        self.assertEqual(self.content(), UNREADABLE['a missing comma'])
        self.assertEqual(self.said('success'), [])
        self.assertIn(self.NOTICE, self.said()[0])

    def test_and_so_does_one_that_breaks_between_reading_and_saving(self):
        self.open('settings', SETTINGS)
        really = config_file.write

        def broken_by_now(config, path):
            self.put(UNREADABLE['a missing comma'])
            return really(config, path)
        with mock.patch('tt.config_file.write', broken_by_now):
            self.save('report_format_form')
        self.assertEqual(self.content(), UNREADABLE['a missing comma'])
        self.assertEqual(self.said('success'), [])
        self.assertTrue(any('could not be saved' in text for text in self.said()), self.said())

    def test_settings_that_could_not_be_read_are_not_saved_even_if_they_can_be_by_now(self):
        """
        get_config() came back empty-handed, and what the form then saves is
        that and its own setting. No view does so today; save_config() is
        asked directly.
        """
        self.put(UNREADABLE['a missing comma'])
        with open(VIEW, encoding='utf-8') as handle:
            source = handle.read()
        start = source.index('# Why the last get_config()')
        said = []
        names = {'config_file': config_file, 'CONFIG_FILE': 'config.json', '_': lambda text: text,
                 'set_feedback': lambda *args: said.append(args)}
        exec(source[start:source.index('# Themes whose file was renamed')], names)
        config = names['get_config']()
        self.assertEqual(config, {})
        self.put(SETTINGS)
        self.assertFalse(names['save_config'](dict(config, report_format='html')))
        self.assertEqual(self.stored(), SETTINGS)
        self.assertEqual([kind for _text, kind in said], ['error'])
        self.assertTrue(names['save_config'](dict(names['get_config'](), report_format='html')))
        self.assertEqual(self.stored(), dict(SETTINGS, report_format='html'))

    def test_no_form_says_saved_when_it_was_not(self):
        self.open('settings', SETTINGS)
        saving = self.forms() - {'sync_login_form', 'sync_register_form', 'e2ee_enable_form',
                                 'storage_form'}
        self.assertGreaterEqual(len(saving), 10, saving)
        for form in sorted(saving):
            with self.subTest(form):
                self.open('settings', SETTINGS)
                with self.failing():
                    self.save(form)
                self.assertEqual(self.said('success'), [])
                self.assertEqual(self.said(), ['The settings could not be saved: [Errno 28] disk full'])
                self.assertEqual(self.stored(), SETTINGS)

    def test_nor_does_the_encryption(self):
        """
        Switched on without the salt being saved, what this device sent next
        could be read by no other one.
        """
        updated = dict(SETTINGS, sync={'enabled': False, 'e2ee': {'enabled': True, 'salt': '11ee'}})
        for state, set_up, press in (
                (sync_secret.READY, True, lambda: self.app.button(key='e2ee_off_btn').click()),
                (sync_secret.OFF, True, lambda: self.app.button(key='e2ee_resume_btn').click()),
                (sync_secret.OFF, False, self.enter_two_passphrases)):
            with self.subTest(state=state, set_up=set_up), \
                 mock.patch('tt.sync_secret.status', return_value=(state, None)), \
                 mock.patch('tt.sync_secret.is_set_up', return_value=set_up), \
                 mock.patch('tt.sync_secret.fingerprint_of', return_value='ab cd'), \
                 mock.patch('tt.sync_secret.enable', return_value=(updated, sync_secret.READY)), \
                 mock.patch('tt.sync_secret.disable', return_value=updated), \
                 mock.patch('tt.sync_engine.set_up_encryption', return_value=(updated, sync_secret.READY)), \
                 mock.patch('tt.sync_engine.nudge') as nudge:
                self.open('settings', SETTINGS)
                press()
                with self.failing():
                    self.run_app()
                self.assertEqual(self.said(), ['The settings could not be saved: [Errno 28] disk full'])
                self.assertFalse([text for text in self.said('success') if 'ncryption' in text])
                self.assertEqual(self.stored(), SETTINGS)
                self.assertNotIn(mock.call(force=True), nudge.call_args_list)
                press()
                self.run_app()
                self.assertEqual(self.said(), [])
                self.assertEqual(self.stored(), updated)

    def enter_two_passphrases(self):
        self.app.text_input(key='e2ee_new_pass').set_value('one two three')
        self.app.text_input(key='e2ee_new_pass_repeat').set_value('one two three')
        [button] = [one for one in self.app.button if one.proto.form_id == 'e2ee_enable_form']
        button.click()

    def test_the_data_file_is_not_moved_when_its_new_place_was_not_saved(self):
        self.open('settings', SETTINGS)
        [field] = [field for field in self.app.text_input if field.proto.form_id == 'storage_form']
        field.set_value('moved.json')
        with self.failing():
            self.save('storage_form')
        self.assertTrue(os.path.exists('data.json'))
        self.assertFalse(os.path.exists('moved.json'))
        self.assertEqual(self.stored(), SETTINGS)
        self.assertEqual(self.said('success'), [])


if __name__ == '__main__':
    unittest.main()
