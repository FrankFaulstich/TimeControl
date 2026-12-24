"""
Pictures in the notes in the running view (issue #683): what
render_markdown_editor() gives the editor's script to take pictures with,
what it does with a picture the script hands back, and how the Preview tab
shows one.

A picture pasted into a note, or a picture file dropped onto it, is stored in
a folder named "media" beside data.json, and the note refers to it as
![alt](media/<name>). The script that reads the picture and types the
reference (tt/markdown_editor.py) needs a browser. Here it is stood in for:
it hands pictures over by setting the value of a text area the page does
not show, to JSON -
{"pictures": [{"id", "name", "file", "note", "data"}], "refused": [{"id",
"file", "why", "note"}], "more": false, "at": n} - which is just what a
test can do too. Python answers in the same field, {"handled": [ids],
"answered": n}, which the script reads.

Python takes nothing from the page on trust: not the name, not the bytes,
not the kind of picture. Most of what is here is the page sending something
it should not have, and the view saying so without writing a byte.

As in tests/test_spell_check_view.py, every test runs in a directory of its
own, with TC_CONFIG_DIR pointing into it - the synchronisation state lives in
the user's configuration directory - and the update check, which would ask
GitHub, kept from importing.
"""

import ast
import base64
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import unittest
import zlib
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

from tt import known_words, note_media
from tt.TimeTracker import TimeTracker

KEY = 'tc_note_picture'
NOTE_KEY = 'edit_task_note'
# The field the spell check hands a new word over through, beside it.
LEARN = 'tc_spell_learn'

# Names as the script makes them up: see tcPictureName().
FIRST = 'image-20261217-143005-a1b2c3.png'
SECOND = 'image-20261217-143006-d4e5f6.png'

# What is said of anything the page refused that is not a picture of a kind taken.
NOT_A_PICTURE = '“{name}” cannot be put into a note: only pictures in PNG, JPEG, GIF or WebP can.'

# What is added when a picture's reference is in the note already - the page
# types it before the picture is read - and the picture is not stored.
LEADS_NOWHERE = ' Its reference in the note leads nowhere: remove it, or paste the picture again.'

# What is said of a hand-over cut short on its way: which pictures it held,
# nobody knows. The editor sends them again a while later (see
# tt/markdown_editor.py, awaitAnswer()).
CUT_SHORT = ('Pictures pasted into a note did not arrive whole, and are not stored yet. '
             "The note's editor sends them once more by itself; should their references still lead "
             'nowhere, paste the pictures again.')

# What is said of anything handed over as a picture that is not one.
NOT_STORED = '“{name}” is not stored: it is not a picture in PNG, JPEG, GIF or WebP.' + LEADS_NOWHERE

# What is said of a picture too large to be stored.
TOO_LARGE = '“{name}” cannot be put into a note: a picture may have no more than {limit} MB.'

# The most Streamlit takes from the page at once - every field on it together
# - in Streamlit 1.68: server.maxWidgetStateSize, 25 MB unless set otherwise,
# which TimeControl does not. 1.55 has no such limit.
STREAMLIT_PAGE_MOST = 25 * 1000 * 1000


def _png(red, green, blue):
    """A real PNG: one pixel, of the given colour."""
    def chunk(kind, body):
        return (struct.pack('>I', len(body)) + kind + body
                + struct.pack('>I', zlib.crc32(kind + body) & 0xffffffff))
    return (b'\x89PNG\r\n\x1a\n'
            + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(bytes([0, red, green, blue])))
            + chunk(b'IEND', b''))


RED = _png(255, 0, 0)
BLUE = _png(0, 0, 255)


def _base64(data):
    return base64.b64encode(data).decode('ascii')


def _picture(name, data, ident=None, file=None):
    """A picture as the script hands it over: its id is its name, file the user's own name for it."""
    picture = {'id': name if ident is None else ident, 'name': name, 'data': _base64(data)}
    if file is not None:
        picture['file'] = file
    return picture


def _constant(name):
    """A constant of sl/SL_Menu.py, read from its source: importing it would run the page."""
    with open(VIEW, encoding='utf-8') as handle:
        tree = ast.parse(handle.read(), VIEW)
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(target, 'id', None) == name
                                                for target in node.targets):
            return ast.literal_eval(node.value)
    raise LookupError(name)


@unittest.skipIf(AppTest is None, 'streamlit is not installed')
class _View(unittest.TestCase):

    LANGUAGE = 'en'

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix='tc-pictures-view-')
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.scratch)
        for patcher in (mock.patch.dict(os.environ, {'TC_CONFIG_DIR': os.path.join(self.scratch, 'sync')}),
                        mock.patch.dict(sys.modules, {'update': None})):
            patcher.start()
            self.addCleanup(patcher.stop)
        # The guard the docstring promises: never against the real directory.
        self.assertTrue(os.environ['TC_CONFIG_DIR'].startswith(self.scratch))
        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump({'language': self.LANGUAGE, 'data_file': 'data.json',
                       'mcp_server_enabled': False, 'email': {'enabled': False}}, handle)
        # i18n settles on a language when it is first imported, as
        # tests/test_task_forms.py explains.
        sys.modules.pop('i18n', None)
        tracker = TimeTracker('data.json', op_outbox=None)
        tracker.add_main_project('Work')
        tracker.add_task('Work', 'Alpha', note='A note')
        self.task_id = tracker.list_tasks('Work')[0]['id']
        self.folder = os.path.join(self.scratch, note_media.FOLDER)
        self.sent = 0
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
        """What the script does once a paste is read: the hidden field's value, set."""
        self.app.text_area(key=KEY).input(value)
        self._run()

    def send(self, pictures=(), refused=()):
        """Hands pictures and refusals over in the shape the script sends them."""
        self.sent += 1
        self.hand_over(json.dumps({'pictures': list(pictures), 'refused': list(refused),
                                   'at': self.sent}))

    def places(self):
        """
        Where each notes field and each error is on the page, as Streamlit
        tells elements apart: by their path of positions. A field whose path
        changes from one run to the next is drawn as a new one.
        """
        found = {'errors': []}

        def walk(node, path):
            for index, child in sorted(getattr(node, 'children', {}).items()):
                here = path + (index,)
                if getattr(child, 'type', None) == 'text_area':
                    found[child.key] = here
                elif type(child).__name__ == 'Error':
                    found['errors'].append(here)
                walk(child, here)

        walk(self.app._tree, ())
        return found

    def errors(self):
        """The errors as shown: their Markdown's backslashes gone - see test_say_a_name_as_it_is()."""
        return [re.sub(r'\\(.)', r'\1', element.value) for element in self.app.error]

    def raw_errors(self):
        return [element.value for element in self.app.error]

    def script(self):
        frames = [element.proto.srcdoc for element in self.app.get('iframe')
                  if 'var MEDIA' in element.proto.srcdoc]
        self.assertEqual(len(frames), 1)
        return frames[0]

    def media(self):
        script = self.script()
        start = script.index('var MEDIA = ') + len('var MEDIA = ')
        return json.JSONDecoder().raw_decode(script, start)[0]

    def answer(self):
        """Python's answer in the field the script hands pictures over through: see _media_answer()."""
        value = self.app.text_area(key=KEY).value
        self.assertTrue(value.startswith('{"handled": '), value[:60])
        return json.loads(value)

    def handled(self):
        """The ids of the pictures and refusals Python has dealt with, as its answer has them."""
        return self.answer()['handled']

    def stored(self, name):
        """The bytes of the picture stored under name, or None."""
        try:
            with open(os.path.join(self.folder, name), 'rb') as handle:
                return handle.read()
        except FileNotFoundError:
            return None

    def everything(self):
        """Every file under the scratch directory, with its bytes."""
        found = {}
        for directory, _, names in os.walk(self.scratch):
            for name in names:
                path = os.path.join(directory, name)
                with open(path, 'rb') as handle:
                    found[os.path.relpath(path, self.scratch)] = handle.read()
        return found


class TestTheEditorIsGivenThePictures(_View):

    def test_through_a_field_that_is_not_shown(self):
        self.open_edit()
        self.assertEqual(self.answer(), {'handled': [], 'answered': None})
        styles = ' '.join(element.value for element in self.app.markdown)
        self.assertIn('.st-key-%s' % KEY, styles)
        self.assertIn('display: none !important', styles.split('.st-key-%s ' % KEY, 1)[1][:60])

    def test_and_what_the_script_needs_to_take_them(self):
        self.open_edit()
        media = self.media()
        self.assertEqual(media['key'], KEY)
        self.assertEqual(media['folder'], 'media')
        self.assertEqual(media['types'], note_media.EXTENSIONS)
        self.assertEqual(media['maxBytes'], note_media.MAX_BYTES)
        self.assertEqual(media['labels'], {'picture': 'image'})
        # What Python has dealt with is not among it: see TestTheAnswer.
        self.assertNotIn('handled', media)
        self.assertFalse(os.path.exists(self.folder))

    def test_and_how_much_of_them_to_hand_over_at_once(self):
        """
        The script hands pictures over in batches of at most sendMost
        characters of base64. More than Streamlit takes from the page at
        once, and it closes the connection: every picture in it is lost. That
        carries every other field on the page as well, the notes among them
        - the mail view has one for every mail - so a batch leaves room for
        10 MB of them. And there is room for a picture at its largest: with
        less, it could not go over at all.
        """
        self.open_edit()
        most = self.media()['sendMost']
        largest = 4 * -(-note_media.MAX_BYTES // 3)     # MAX_BYTES, as base64
        self.assertLessEqual(most + 10 * 1000 * 1000, STREAMLIT_PAGE_MOST)
        self.assertGreaterEqual(most, largest)

    def test_even_while_the_spell_check_is_off(self):
        """An unreadable dictionary turns the spell check off; pictures have nothing to do with it."""
        with open(known_words.FILE_NAME, 'w', encoding='utf-8') as handle:
            handle.write('{')
        self.open_edit()
        self.assertIn('var SPELL = null;', self.script())
        self.assertEqual(self.media()['key'], KEY)
        self.send([_picture(FIRST, RED)])
        self.assertEqual(self.stored(FIRST), RED)


class TestAPictureHandedOver(_View):

    def test_is_stored_beside_the_data_as_it_was_sent(self):
        self.open_edit()
        self.send([_picture(FIRST, RED)])
        self.assertEqual(os.listdir(self.folder), [FIRST])
        self.assertEqual(self.stored(FIRST), RED)
        self.assertEqual(self.answer()['answered'], self.sent)
        self.assertEqual(self.errors(), [])
        self.assertEqual(self.handled(), [FIRST])

    def test_and_every_one_still_waiting_beside_it(self):
        """
        Streamlit keeps only the newest value when two redraws are asked for
        at once; the script therefore sends all pictures not yet dealt with.
        """
        self.open_edit()
        self.send([_picture(FIRST, RED), _picture(SECOND, BLUE)])
        self.assertEqual((self.stored(FIRST), self.stored(SECOND)), (RED, BLUE))
        self.assertEqual(self.handled(), [FIRST, SECOND])
        self.assertEqual(self.errors(), [])

    def test_once_dealt_with_it_is_not_looked_at_again(self):
        """
        The page sends it again until a frame tells it otherwise. Under the
        same id, even different bytes are not looked at: they are not stored,
        and nothing is said.
        """
        self.open_edit()
        self.send([_picture(FIRST, RED)])
        self.send([_picture(FIRST, RED), _picture(SECOND, BLUE)])
        self.send([_picture(FIRST, BLUE)])
        self.assertEqual(self.stored(FIRST), RED)
        self.assertEqual(self.stored(SECOND), BLUE)
        self.assertEqual(self.errors(), [])
        self.assertEqual(self.handled(), [FIRST, SECOND])

    def test_again_in_a_session_that_has_not_seen_it_changes_nothing(self):
        """
        A session that was lost knows nothing of what it dealt with, and the
        page, which is still the same, sends it all again.
        """
        self.open_edit()
        self.send([_picture(FIRST, RED)])
        before = os.stat(os.path.join(self.folder, FIRST)).st_mtime_ns
        self.app = AppTest.from_file(VIEW, default_timeout=20)
        self.open_edit()
        self.send([_picture(FIRST, RED)])
        self.assertEqual(self.errors(), [])
        self.assertEqual(self.stored(FIRST), RED)
        self.assertEqual(os.stat(os.path.join(self.folder, FIRST)).st_mtime_ns, before)
        self.assertEqual(self.handled(), [FIRST])

    def test_a_different_picture_under_a_name_taken_is_said_and_not_stored(self):
        self.open_edit()
        self.send([_picture(FIRST, RED)])
        self.send([_picture(FIRST, BLUE, ident='another')])
        self.assertEqual(self.errors(), ['A different picture is stored as “%s” already.' % FIRST])
        self.assertEqual(self.stored(FIRST), RED)
        self.assertEqual(os.listdir(self.folder), [FIRST])

    def test_what_the_page_should_not_have_sent_is_said_and_nothing_written(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        for name, data in (('../evil.png', _base64(RED)),
                           ('x.svg', _base64(svg)),
                           ('.hidden.png', _base64(RED)),
                           ('media/x.png', _base64(RED)),
                           ('../data.json', _base64(RED)),
                           ('image-1.jpg', _base64(b'\x00\x00\x00\x18ftypheic' + bytes(16))),
                           ('image-2.png', 'this is not base64!')):
            with self.subTest(name=name, data=data[:12]):
                self.open_edit()
                before = self.everything()
                self.send([{'id': name, 'name': name, 'data': data}])
                self.assertEqual(self.errors(), [NOT_STORED.format(name=name)])
                self.assertEqual(self.everything(), before)
                self.assertFalse(os.path.exists(self.folder))
                # Said once, and not sent again.
                self.assertIn(name, self.handled())

    def test_too_large_is_refused_however_it_came(self):
        """The page leaves out what is too large itself; this is the page not doing so."""
        self.open_edit()
        before = self.everything()
        large = b'\x89PNG\r\n\x1a\n' + bytes(note_media.MAX_BYTES - 7)
        self.send([_picture(FIRST, large)])
        self.assertEqual(self.errors(), ['“%s” cannot be put into a note: a picture may have no more than '
                                         '%d MB.' % (FIRST, note_media.MAX_BYTES // (1024 * 1024))
                                         + LEADS_NOWHERE])
        self.assertEqual(self.everything(), before)

    def test_of_another_kind_than_its_extension_says_is_stored(self):
        """
        The page takes the extension from the type the browser gives a file,
        which comes from the file's own name: a PNG saved as .jpg arrives as
        .jpg, its reference in the note already.
        """
        self.open_edit()
        self.send([_picture('image-20261217-143007-0a0b0c.jpg', RED, file='Grundriss.jpg')])
        self.assertEqual(self.errors(), [])
        self.assertEqual(self.stored('image-20261217-143007-0a0b0c.jpg'), RED)

    def test_is_said_by_the_name_the_user_gave_it(self):
        """The name in the note is made up by the page, and means nothing to whoever pasted the file."""
        self.open_edit()
        heic = b'\x00\x00\x00\x18ftypheic' + bytes(16)
        self.send([_picture(FIRST, heic, file='Urlaub.jpg'),
                   _picture(SECOND, heic, file='')])
        self.assertEqual(self.errors(), [' '.join((NOT_STORED.format(name='Urlaub.jpg'),
                                                   NOT_STORED.format(name=SECOND)))])
        self.assertFalse(os.path.exists(self.folder))

    def test_is_said_by_the_name_the_user_gave_it_as_it_is(self):
        """As test_say_a_name_as_it_is(), for a picture handed over: "_Plan_ $2.jpg" is no formula in italics."""
        self.open_edit()
        name = '_Plan_ $2 & [1].jpg'
        self.send([_picture(FIRST, b'%PDF-1.7', file=name)])
        self.assertEqual(self.raw_errors(), [NOT_STORED.format(name=note_media.escape(name))])
        self.assertEqual(self.errors(), [NOT_STORED.format(name=name)])

    def test_with_a_name_of_its_own_that_is_not_text_is_said_by_the_one_in_the_note(self):
        """Nothing from the page is taken on trust, not even that a name is text."""
        self.open_edit()
        self.send([_picture(FIRST, b'%PDF-1.7', file=5)])
        self.assertEqual(self.errors(), [NOT_STORED.format(name=FIRST)])

    def test_too_large_is_said_by_the_name_the_user_gave_it(self):
        """As test_is_said_by_the_name_the_user_gave_it(): the one in the note means nothing to them."""
        self.open_edit()
        large = b'\x89PNG\r\n\x1a\n' + bytes(note_media.MAX_BYTES - 7)
        self.send([_picture(FIRST, large, file='Scan 3.png')])
        self.assertEqual(self.errors(), [TOO_LARGE.format(name='Scan 3.png',
                                                          limit=note_media.MAX_BYTES // (1024 * 1024))
                                         + LEADS_NOWHERE])
        self.assertFalse(os.path.exists(self.folder))

    def test_a_different_picture_under_a_name_taken_is_said_by_the_name_taken(self):
        """
        Not by the user's own name for the new one: what is taken is the
        name in the folder, the one the note refers to.
        """
        self.open_edit()
        self.send([_picture(FIRST, RED)])
        self.send([_picture(FIRST, BLUE, ident='another', file='Grundriss.png')])
        self.assertEqual(self.errors(), ['A different picture is stored as “%s” already.' % FIRST])
        self.assertEqual(self.stored(FIRST), RED)

    def test_that_cannot_be_written_is_said_by_its_name_and_why(self):
        """
        Here a file named "media" stands where the folder would be made, which
        stops it as a full disk or a folder that may not be written to would.
        What is said: the user's own name for the picture, why, both as they
        are, and that the reference the page typed into the note leads
        nowhere.
        """
        with open(note_media.FOLDER, 'w', encoding='utf-8') as handle:
            handle.write('not a folder')
        with self.assertRaises(OSError) as caught:
            os.makedirs(note_media.folder_beside('data.json'), exist_ok=True)
        self.open_edit()
        self.send([_picture(FIRST, RED, file='Grundriss_2.png')])
        self.assertEqual(self.raw_errors(), ['The picture “%s” could not be stored: %s' % (
            note_media.escape('Grundriss_2.png'), note_media.escape(note_media.error_text(caught.exception))) + LEADS_NOWHERE])
        with open(note_media.FOLDER, encoding='utf-8') as handle:
            self.assertEqual(handle.read(), 'not a folder')
        # Said once, and not sent again.
        self.assertEqual(self.handled(), [FIRST])

    def test_without_its_name_or_its_bytes_as_text_is_let_go_without_a_word(self):
        """
        There is nothing to store, nor a name to say it by - but its id is
        remembered all the same, so that the page stops sending it.
        """
        self.open_edit()
        self.send([{'id': 'no-bytes', 'name': FIRST},
                   {'id': 'no-name', 'data': _base64(RED)},
                   {'id': 'bytes-a-number', 'name': FIRST, 'data': 5},
                   {'id': 'name-a-list', 'name': [FIRST], 'data': _base64(RED)}])
        self.assertEqual(self.errors(), [])
        self.assertFalse(os.path.exists(self.folder))
        self.assertEqual(self.handled(), ['no-bytes', 'no-name', 'bytes-a-number', 'name-a-list'])


class TestWhatThePageRefused(_View):

    def test_is_said_by_why(self):
        limit = note_media.MAX_BYTES // (1024 * 1024)
        for refusal, said in (
                ({'file': 'notes.pdf', 'why': 'kind'}, NOT_A_PICTURE.format(name='notes.pdf')),
                ({'file': '', 'why': 'kind'},
                 'What was pasted cannot be put into a note: only pictures in PNG, JPEG, GIF or WebP can.'),
                ({'file': 'holiday.png', 'why': 'size'},
                 '“holiday.png” cannot be put into a note: a picture may have no more than %d MB.' % limit),
                ({'file': '', 'why': 'size'},
                 '“image” cannot be put into a note: a picture may have no more than %d MB.' % limit),
                ({'file': 'Grundriss.png', 'why': 'read'},
                 'The picture “Grundriss.png” could not be read, and is not stored.' + LEADS_NOWHERE)):
            with self.subTest(**refusal):
                self.open_edit()
                self.send(refused=[dict(refusal, id='refused-%s-%s' % (refusal['why'], refusal['file']))])
                self.assertEqual(self.errors(), [said])
        self.assertFalse(os.path.exists(self.folder))

    def test_say_a_name_as_it_is(self):
        """
        The message is Markdown: unescaped, "_draft_ $5.heic" would be shown as
        "draft" in italics and a formula. Every marker in it is backslashed.
        """
        self.open_edit()
        name = '_draft_ $5 & [x](y) *1*.heic'
        self.send(refused=[{'id': 'refused-a1b2c3', 'file': name, 'why': 'kind'}])
        self.assertEqual(self.raw_errors(), [NOT_A_PICTURE.format(name=note_media.escape(name))])
        self.assertEqual(self.errors(), [NOT_A_PICTURE.format(name=name)])
        self.assertEqual(note_media.escape(name), r'\_draft\_ \$5 \& \[x\]\(y\) \*1\*\.heic')

    def test_a_name_with_half_a_pair_of_utf_16_in_it(self):
        """
        Windows lets a file's name have one, and the page hands it on.
        Streamlit cannot send it: said as it was, it failed with every run,
        and the form could be neither saved nor left.
        """
        self.open_edit()
        self.send(refused=[{'id': 'refused-a1b2c3', 'file': 'Plan\udc80.pdf', 'why': 'kind', 'note': NOTE_KEY}])
        self.assertEqual(self.errors(), [NOT_A_PICTURE.format(name='Plan?.pdf')])
        self._run()
        self.assertEqual(self.errors(), [])

    def test_once_only(self):
        self.open_edit()
        refusal = {'id': 'refused-a1b2c3', 'file': 'notes.pdf', 'why': 'kind'}
        self.send(refused=[refusal])
        self.assertEqual(len(self.errors()), 1)
        self.send(refused=[refusal])
        self.assertEqual(self.errors(), [])
        self.assertEqual(self.handled(), ['refused-a1b2c3'])

    def test_with_every_other_problem_in_one_message(self):
        """A second message would take the place of the first."""
        self.open_edit()
        self.send([_picture(FIRST, RED), _picture('image-3.jpg', b'%PDF-1.7', file='Plan.jpg')],
                  [{'id': 'refused-a1b2c3', 'file': 'notes.pdf', 'why': 'kind'},
                   {'id': 'refused-d4e5f6', 'file': 'Skizze.png', 'why': 'read'}])
        errors = self.errors()
        self.assertEqual(len(errors), 1, errors)
        for said in (NOT_STORED.format(name='Plan.jpg'),
                     NOT_A_PICTURE.format(name='notes.pdf'),
                     'The picture “Skizze.png” could not be read, and is not stored.' + LEADS_NOWHERE):
            self.assertIn(said, errors[0])
        # The good one among them is stored all the same.
        self.assertEqual(self.stored(FIRST), RED)

    def test_a_picture_that_could_not_be_read_is_called_an_image_when_it_has_no_name(self):
        """As one pasted from the clipboard may have none."""
        self.open_edit()
        self.send(refused=[{'id': 'refused-a1b2c3', 'file': '', 'why': 'read'}])
        self.assertEqual(self.errors(), ['The picture “image” could not be read, and is not stored.'
                                         + LEADS_NOWHERE])

    def test_with_a_name_or_a_note_that_is_not_text_is_said_all_the_same(self):
        """Nothing from the page is taken on trust, not even that a name is text: said under them all."""
        self.open_edit()
        self.send(refused=[{'id': 'refused-a1b2c3', 'file': 5, 'why': 'kind', 'note': [NOTE_KEY]},
                           {'id': 'refused-d4e5f6', 'file': None, 'why': 'size', 'note': {'key': NOTE_KEY}}])
        self.assertEqual(self.errors(), [' '.join((
            'What was pasted cannot be put into a note: only pictures in PNG, JPEG, GIF or WebP can.',
            TOO_LARGE.format(name='image', limit=note_media.MAX_BYTES // (1024 * 1024))))])
        self.assertEqual(self.handled(), ['refused-a1b2c3', 'refused-d4e5f6'])


class TestWhatNobodyHandedOver(_View):

    def test_one_cut_short_on_its_way_is_said(self):
        """
        As WebKit cut what a one-line field held at 524,288 characters: which
        pictures it held, nobody knows - but their references are in the note.
        """
        self.open_edit()
        whole = json.dumps({'pictures': [_picture(FIRST, RED)], 'refused': [], 'at': 1})
        # Nested deeper than Python reads: it gives up, with a RecursionError.
        deep = 1000 * 1000
        for value in (whole[:len(whole) // 2], 'garbage', '[]', '"%s"' % FIRST, '5', 'null',
                      '[' * deep + ']' * deep, '{"a":' * deep + '1' + '}' * deep):
            with self.subTest(value=value[:40]):
                self.hand_over(value)
                self.assertIsNone(self.answer()['answered'])
                self.assertEqual(self.errors(), [CUT_SHORT])
        self.assertFalse(os.path.exists(self.folder))
        self.assertEqual(self.handled(), [])

    def test_what_holds_no_picture_or_refusal_is_let_go_without_a_word(self):
        self.open_edit()
        for value in (json.dumps({'pictures': FIRST, 'refused': 'notes.pdf'}),
                      json.dumps({'pictures': [5, None, _picture(FIRST, RED, ident=7)],
                                  'refused': [{'file': 'notes.pdf', 'why': 'kind'}]})):
            with self.subTest(value=value[:40]):
                self.hand_over(value)
                self.assertIsNone(self.answer()['answered'])
                self.assertEqual(self.errors(), [])
        self.assertFalse(os.path.exists(self.folder))
        self.assertEqual(self.handled(), [])

    def test_nor_a_number_where_a_list_belongs(self):
        self.open_edit()
        for value in ({'pictures': 5, 'refused': []}, {'pictures': [], 'refused': True}):
            with self.subTest(value=value):
                self.hand_over(json.dumps(value))
                self.assertIsNone(self.answer()['answered'])
                self.assertEqual(self.errors(), [])
        self.assertEqual(self.handled(), [])


class TestTheIdsRemembered(_View):

    def test_are_all_those_handed_over_at_once(self):
        """
        Several pictures pasted together go over together. The page sends
        again any it is not told of, with a redraw of the page each time.
        """
        names = ['image-20261217-14300%d-a1b2c3.png' % second for second in range(6)]
        self.open_edit()
        self.send([_picture(name, RED) for name in names])
        self.assertEqual(sorted(os.listdir(self.folder)), names)
        self.assertEqual(self.handled(), names)

    def test_are_the_newest_and_no_more_than_the_most(self):
        most = _constant('MEDIA_HANDLED_MOST')
        ids = ['refused-%06x' % n for n in range(most + 5)]
        self.open_edit()
        self.send(refused=[{'id': ident, 'file': 'notes.pdf', 'why': 'kind'} for ident in ids])
        self.assertEqual(self.handled(), ids[-most:])
        self.send(refused=[{'id': 'refused-last', 'file': 'notes.pdf', 'why': 'kind'}])
        self.assertEqual(self.handled(), ids[-most + 1:] + ['refused-last'])

    def test_come_from_the_page_and_never_go_into_its_script(self):
        """They go back in the field they came in: the script reads them as the text they are."""
        self.open_edit()
        script = self.script()
        ident = '</script><script>alert(1)</script>'
        self.send(refused=[{'id': ident, 'file': 'notes.pdf', 'why': 'kind'}])
        self.assertEqual(self.script(), script)
        self.assertEqual(self.handled(), [ident])


class TestTheAnswer(_View):
    """What Python writes into the field once it has dealt with a hand-over, for the script to read."""

    def test_names_the_hand_over_it_answers(self):
        """The script waits for the answer to its newest hand-over before it sends the rest."""
        self.open_edit()
        self.hand_over(json.dumps({'pictures': [_picture(FIRST, RED)], 'refused': [], 'more': True,
                                   'at': 1766400000123}))
        self.assertEqual(self.answer(), {'handled': [FIRST], 'answered': 1766400000123})
        self.hand_over(json.dumps({'pictures': [_picture(SECOND, BLUE)], 'refused': [], 'at': 'second'}))
        self.assertEqual(self.answer(), {'handled': [FIRST, SECOND], 'answered': 'second'})
        for at in (True, None, [1], {'a': 1}):
            with self.subTest(at=at):
                self.hand_over(json.dumps({'pictures': [], 'refused': [], 'at': at}))
                self.assertIsNone(self.answer()['answered'])

    def test_an_older_one_handed_back_leaves_the_newest_as_it_is(self):
        """
        The page sends every field's value with a click elsewhere - one
        Python wrote a moment ago included, should a newer not have reached
        the page yet. Answered with nothing, the editor would wait for an
        answer to its newest hand-over in vain.
        """
        self.open_edit()
        self.send([_picture(FIRST, RED)])
        older = self.app.text_area(key=KEY).value
        self.send([_picture(SECOND, BLUE)])
        self.hand_over(older)
        self.assertEqual(self.answer(), {'handled': [FIRST, SECOND], 'answered': 2})

    def test_and_the_editor_s_frame_stays_as_it_is(self):
        """
        Given what Python has dealt with, as it once was, the frame changed
        with every hand-over, and a frame that changes is loaded anew - and
        WebKit forgets all the page could undo: Cmd+Z could not take back
        the picture just pasted, nor anything typed before it.
        """
        self.open_edit()
        script = self.script()
        self.send([_picture(FIRST, RED)])
        self.send(refused=[{'id': 'refused-a1b2c3', 'file': 'notes.pdf', 'why': 'kind', 'note': NOTE_KEY}])
        self.assertEqual(self.script(), script)

    def test_is_in_the_field_when_it_is_drawn_anew(self):
        """After a view without it: a new frame of the editor reads there what not to send again."""
        self.open_edit()
        self.send([_picture(FIRST, RED)])
        self.app.session_state['menu'] = 'settings'
        self._run()
        self.assertNotIn(KEY, [area.key for area in self.app.text_area])
        self.open_edit()
        self.assertEqual(self.handled(), [FIRST])
        # The hand-over it answered as well: the editor may be waiting for it.
        self.assertEqual(self.answer()['answered'], self.sent)

    def test_of_python_s_own_is_never_taken_for_a_hand_over(self):
        """
        Should the page ever hand it back, it says nothing, and leaves be
        what is still to be said - here, while more of a paste are to come.
        """
        self.open_edit()
        problem = NOT_A_PICTURE.format(name='first.pdf')
        self.app.session_state[KEY + '_problems'] = {NOTE_KEY: [problem]}
        self.app.session_state[KEY + '_problems_kept'] = True
        self.hand_over(json.dumps({'handled': ['refused-a1b2c3'], 'answered': 1}))
        self.assertEqual(self.errors(), [problem])
        self._run()
        self.assertEqual(self.errors(), [problem])
        self._run()
        self.assertEqual(self.errors(), [])


class TestThePreview(_View):

    def preview(self):
        return [element.value for element in self.app.markdown]

    def test_shows_a_stored_picture_and_the_note_keeps_its_reference(self):
        """
        The page cannot load media/... itself, so the Preview tab is given
        the picture; the note, which is what is saved and synced, is not.
        """
        note = 'Before\n\n![shot](media/%s)\n\nAfter' % FIRST
        self.open_edit()
        # What the script does: the reference typed into the note, which is
        # handed over first (with Ctrl+Enter, the note keeping the focus),
        # and the picture with it.
        self.app.text_area(key=NOTE_KEY).input(note)
        self.app.text_area(key=KEY).input(json.dumps({'pictures': [_picture(FIRST, RED)],
                                                       'refused': [], 'at': 1}))
        self._run()
        self.assertIn('[tc-picture-1]: data:image/png;base64,%s\n\nBefore\n\n![shot][tc-picture-1]\n\nAfter'
                      % _base64(RED), self.preview())
        self.assertEqual(self.app.text_area(key=NOTE_KEY).value, note)
        [save] = [button for button in self.app.button if button.label == 'Save Changes']
        save.click()
        self._run()
        with open('data.json', encoding='utf-8') as handle:
            [task] = [task for project in json.load(handle)['projects'] for task in project['tasks']
                      if task['id'] == self.task_id]
        self.assertEqual(task['note'], note)

    def test_says_a_picture_that_is_not_on_this_computer(self):
        """As on a second computer the note was synced to: the sync carries no files."""
        note = '![old](media/old_shot-1.png)'
        self.open_edit()
        self.app.text_area(key=NOTE_KEY).input(note)
        self._run()
        self.assertIn(r'*The picture media/old\_shot\-1\.png is not on this computer.*', self.preview())
        self.assertEqual(self.app.text_area(key=NOTE_KEY).value, note)
        self.assertFalse(any('data:image' in shown for shown in self.preview()))

    def test_says_a_picture_too_large_to_be_shown(self):
        """
        One put into the folder by hand: every redraw would send all of it,
        and Streamlit sends nothing larger than 200 MB.
        """
        os.makedirs(self.folder)
        with open(os.path.join(self.folder, 'huge_scan.png'), 'wb') as handle:
            handle.write(b'\x89PNG\r\n\x1a\n' + bytes(2048))
        note = '![scan](media/huge_scan.png)'
        with mock.patch.object(note_media, 'MAX_BYTES', 1024):
            self.open_edit()
            self.app.text_area(key=NOTE_KEY).input(note)
            self._run()
        self.assertIn(r'*The picture media/huge\_scan\.png is too large to be shown here.*', self.preview())
        self.assertFalse(any('data:image' in shown for shown in self.preview()))


class TestInGerman(_View):

    LANGUAGE = 'de'

    def test_the_preview_says_what_it_cannot_show(self):
        os.makedirs(self.folder)
        with open(os.path.join(self.folder, 'huge.png'), 'wb') as handle:
            handle.write(b'\x89PNG\r\n\x1a\n' + bytes(2048))
        with mock.patch.object(note_media, 'MAX_BYTES', 1024):
            self.open_edit()
            self.app.text_area(key=NOTE_KEY).input('![a](media/huge.png) ![b](media/gone.png)')
            self._run()
        shown = ' '.join(element.value for element in self.app.markdown)
        self.assertIn(r'Das Bild media/huge\.png ist zu groß, um hier angezeigt zu werden.', shown)
        self.assertIn(r'Das Bild media/gone\.png ist nicht auf diesem Computer.', shown)

    def test_a_picture_without_a_name_and_what_is_said(self):
        self.open_edit()
        self.assertEqual(self.media()['labels']['picture'], 'Bild')
        self.send(refused=[{'id': 'refused-a1b2c3', 'file': '', 'why': 'kind'},
                           {'id': 'refused-d4e5f6', 'file': '', 'why': 'size'}])
        errors = self.errors()
        self.assertEqual(len(errors), 1, errors)
        self.assertIn('Das Eingefügte kann nicht in eine Notiz übernommen werden: '
                      'Das geht nur mit Bildern im Format PNG, JPEG, GIF oder WebP.', errors[0])
        self.assertIn('„Bild“ kann nicht in eine Notiz eingefügt werden: Ein Bild darf höchstens %d MB groß sein.'
                      % (note_media.MAX_BYTES // (1024 * 1024)), errors[0])


class TestWhereAProblemIsSaid(_View):

    def test_under_the_note_and_nothing_above_it_comes_or_goes(self):
        """
        An element that came or went above the note would make Streamlit draw
        it as a new one: its caret lost - which a message at the top of the
        page, with set_feedback(), would do.
        """
        self.open_edit()
        before = self.places()
        self.send(refused=[{'id': 'refused-a1b2c3', 'file': 'notes.pdf', 'why': 'kind', 'note': NOTE_KEY}])
        after = self.places()
        self.assertEqual(after[NOTE_KEY], before[NOTE_KEY])
        [error] = after['errors']
        self.assertEqual(error[:-1], after[NOTE_KEY][:-1])
        self.assertGreater(error[-1], after[NOTE_KEY][-1])
        self.send()
        self.assertEqual(self.places(), dict(before))

    def editor_places(self):
        """Where the editor's frame and the fields it hands words and pictures over through are: see places()."""
        found = {}

        def walk(node, path):
            for index, child in sorted(getattr(node, 'children', {}).items()):
                here = path + (index,)
                kind = getattr(child, 'type', None)
                if kind == 'iframe' and 'var MEDIA' in child.proto.srcdoc:
                    found['editor'] = here
                elif kind in ('text_input', 'text_area') and child.key in (KEY, LEARN):
                    found[child.key] = here
                walk(child, here)

        walk(self.app._tree, ())
        return found

    def test_after_the_editor_whose_frame_and_hidden_fields_stay_where_they_are(self):
        """
        Under the frame of the editor's script and the fields it hands words
        and pictures over through, too: above them, the message coming and
        going would make Streamlit draw them anew - the script started again
        while it may be reading a picture, and the field while a picture may
        be on its way through it.
        """
        self.open_edit()
        before = self.editor_places()
        self.assertEqual(set(before), {'editor', KEY, LEARN})
        self.send(refused=[{'id': 'refused-a1b2c3', 'file': 'notes.pdf', 'why': 'kind', 'note': NOTE_KEY}])
        self.assertEqual(len(self.errors()), 1)
        self.assertEqual(self.editor_places(), before)
        self.send()
        self.assertEqual(self.errors(), [])
        self.assertEqual(self.editor_places(), before)


class TestHowLongAProblemIsSaid(_View):
    """Until a run has said it that is not broken off - and over a paste handed over in parts."""

    def test_while_more_of_the_same_paste_follow_it_is_said_by_their_run_as_well(self):
        """
        The editor sends the rest of a large paste at once, a second later:
        without this, what went wrong with the first part would be gone
        before anyone could read it.
        """
        self.open_edit()
        refusal = {'id': 'refused-a1b2c3', 'file': 'IMG_3.HEIC', 'why': 'kind', 'note': NOTE_KEY}
        self.hand_over(json.dumps({'pictures': [_picture(FIRST, RED)], 'refused': [refusal],
                                   'more': True, 'at': 1}))
        self.assertEqual(self.errors(), [NOT_A_PICTURE.format(name='IMG_3.HEIC')])
        self.hand_over(json.dumps({'pictures': [_picture(SECOND, BLUE)], 'refused': [],
                                   'more': False, 'at': 2}))
        self.assertEqual((self.stored(FIRST), self.stored(SECOND)), (RED, BLUE))
        self.assertEqual(self.errors(), [NOT_A_PICTURE.format(name='IMG_3.HEIC')])
        self._run()
        self.assertEqual(self.errors(), [])

    def test_but_not_forever_should_the_rest_never_come(self):
        """The page was reloaded before it sent them, say: the run after the next one says it no more."""
        self.open_edit()
        self.hand_over(json.dumps({'pictures': [], 'more': True, 'at': 1, 'refused': [
            {'id': 'refused-a1b2c3', 'file': 'IMG_3.HEIC', 'why': 'kind', 'note': NOTE_KEY}]}))
        self.assertEqual(self.errors(), [NOT_A_PICTURE.format(name='IMG_3.HEIC')])
        self._run()
        self.assertEqual(self.errors(), [NOT_A_PICTURE.format(name='IMG_3.HEIC')])
        self._run()
        self.assertEqual(self.errors(), [])

    def test_a_hand_over_with_nothing_more_to_come_says_so_whatever_was_said_before(self):
        """Left from a run broken off before it was forgotten, "more" would keep the message a run longer."""
        self.open_edit()
        self.app.session_state[KEY + '_problems_kept'] = True
        self.send(refused=[{'id': 'refused-a1b2c3', 'file': 'notes.pdf', 'why': 'kind', 'note': NOTE_KEY}])
        self.assertEqual(self.errors(), [NOT_A_PICTURE.format(name='notes.pdf')])
        self._run()
        self.assertEqual(self.errors(), [])

    def test_handed_over_with_a_click_that_leaves_the_editor_it_is_said_where_that_leads(self):
        """
        At the end of the page: there is no note there to say it under.
        Else it would be gone before anyone could read it.
        """
        self.open_edit()
        self.app.text_area(key=KEY).input(json.dumps({'pictures': [], 'at': 1, 'refused': [
            {'id': 'refused-a1b2c3', 'file': 'notes.pdf', 'why': 'kind', 'note': NOTE_KEY}]}))
        self.app.session_state['menu'] = 'settings'
        self._run()
        self.assertNotIn(KEY, [area.key for area in self.app.text_area])
        # The settings say update.py is missing, which the tests keep from importing.
        self.assertIn(NOT_A_PICTURE.format(name='notes.pdf'), self.errors())
        self.assertEqual(self.errors()[-1], NOT_A_PICTURE.format(name='notes.pdf'))
        self._run()
        self.assertNotIn(NOT_A_PICTURE.format(name='notes.pdf'), self.errors())

    def test_what_went_wrong_with_the_rest_is_said_with_it(self):
        self.open_edit()
        self.hand_over(json.dumps({'pictures': [], 'more': True, 'at': 1, 'refused': [
            {'id': 'refused-a1b2c3', 'file': 'IMG_3.HEIC', 'why': 'kind', 'note': NOTE_KEY}]}))
        self.hand_over(json.dumps({'pictures': [], 'more': False, 'at': 2, 'refused': [
            {'id': 'refused-d4e5f6', 'file': 'IMG_9.HEIC', 'why': 'kind', 'note': NOTE_KEY}]}))
        self.assertEqual(self.errors(), [' '.join((NOT_A_PICTURE.format(name='IMG_3.HEIC'),
                                                   NOT_A_PICTURE.format(name='IMG_9.HEIC')))])

    def test_a_second_hand_over_adds_to_what_is_still_to_be_said(self):
        """
        One that comes before the run of the first has said anything - the
        browser asks for a redraw, and Streamlit gives up the one under way.
        """
        self.open_edit()
        self.app.session_state[KEY + '_problems'] = {NOTE_KEY: [NOT_A_PICTURE.format(name='first.pdf')]}
        self.send(refused=[{'id': 'refused-a1b2c3', 'file': 'second.pdf', 'why': 'kind', 'note': NOTE_KEY}])
        self.assertEqual(self.errors(), [' '.join((NOT_A_PICTURE.format(name='first.pdf'),
                                                   NOT_A_PICTURE.format(name='second.pdf')))])


class TestTheEmailView(_View):
    """Every imported mail has a notes field; a picture pasted into one is taken the same way."""

    def mails(self, count):
        tracker = TimeTracker('data.json', op_outbox=None)
        tracker.add_main_project(TimeTracker.HIDDEN_PROJECT)
        for number in range(count):
            tracker.add_task(TimeTracker.HIDDEN_PROJECT, 'Invoice %d' % number,
                             due_date=date.today().isoformat(), note='From: billing@example.com')
        self.app.session_state['menu'] = 'email_assignment'
        self.app.session_state['context'] = {'return_to': 'today_view'}
        return ['email_task_note_%s' % mail['id'] for mail in tracker.list_tasks(TimeTracker.HIDDEN_PROJECT)]

    def test_the_notes_stay_where_they_are_while_a_picture_goes_over(self):
        """
        The view's first run says what fetching found - here, that mail is not
        set up - and a change made in it is said at the top; neither is there
        on the next run, which a picture going over starts. Had they moved
        the mails, every note would be drawn as a new one, its caret lost.
        """
        notes = self.mails(3)
        self._run()
        self.assertTrue(any('Error fetching emails' in error for error in self.errors()), self.errors())
        first = self.places()
        self.send([_picture(FIRST, RED)])
        self.assertEqual(self.stored(FIRST), RED)
        self.assertEqual([self.places()[note] for note in notes], [first[note] for note in notes])
        # A change saved: "Task details updated successfully." at the top.
        self.app.text_area(key=notes[0]).input('From: billing@example.com\n\nPaid.')
        self._run()
        self.assertTrue(any('Task details updated successfully.' in shown.value for shown in self.app.success))
        saved = self.places()
        self.send([_picture(SECOND, BLUE)])
        self.assertFalse(any('Task details updated successfully.' in shown.value for shown in self.app.success))
        self.assertEqual([self.places()[note] for note in notes], [saved[note] for note in notes])
        self.assertEqual([saved[note] for note in notes], [first[note] for note in notes])

    def test_a_problem_is_said_under_the_note_it_concerns(self):
        """Not under the last mail, which may be far below - and the drop seem to have done nothing."""
        notes = self.mails(3)
        self.app.session_state['email_fetched'] = True
        self._run()
        self.send(refused=[{'id': 'refused-a1b2c3', 'file': 'notes.pdf', 'why': 'kind', 'note': notes[1]}])
        places = self.places()
        [error] = places['errors']
        self.assertEqual(error[:-1], places[notes[1]][:-1])
        self.assertGreater(error[-1], places[notes[1]][-1])
        self.assertEqual(self.errors(), [NOT_A_PICTURE.format(name='notes.pdf')])

    def test_a_problem_is_said_under_its_note_once_a_change_to_the_note_is_saved(self):
        """
        The script hands what was typed into the note over with the picture
        (commitNotes() in tt/markdown_editor.py). A note that changed is saved
        and the run broken off for the page to be drawn again - and what a
        run broken off drew, the browser throws away once the next one has
        ended. So what is said under the note is said after the save.

        AppTest keeps what a run broken off drew, so here it is what was
        drawn after the last redraw asked for that is looked at: what the
        user sees.
        """
        with importing_streamlit():
            import streamlit
        notes = self.mails(2)
        self.app.session_state['email_fetched'] = True
        self._run()
        shown = []
        real_error, real_rerun = streamlit.error, streamlit.rerun

        def said(body, *args, **kwargs):
            shown.append(re.sub(r'\\(.)', r'\1', body))
            return real_error(body, *args, **kwargs)

        def broken_off(*args, **kwargs):
            del shown[:]
            return real_rerun(*args, **kwargs)

        self.app.text_area(key=notes[1]).input('From: billing@example.com\n\nSee the plan.')
        self.app.text_area(key=KEY).input(json.dumps({
            'pictures': [],
            'refused': [{'id': 'refused-a1b2c3', 'file': 'plan.pdf', 'why': 'kind', 'note': notes[1]}],
            'at': 1}))
        with mock.patch.object(streamlit, 'error', said), mock.patch.object(streamlit, 'rerun', broken_off):
            self._run()
        self.assertTrue(any('Task details updated successfully.' in success.value for success in self.app.success))
        self.assertEqual(self.app.text_area(key=notes[1]).value, 'From: billing@example.com\n\nSee the plan.')
        self.assertEqual(shown, [NOT_A_PICTURE.format(name='plan.pdf')])
        places = self.places()
        [error] = places['errors']
        self.assertEqual(error[:-1], places[notes[1]][:-1])
        self.assertGreater(error[-1], places[notes[1]][-1])

    def test_two_notes_handed_over_in_one_run_are_both_saved(self):
        """
        A picture dropped onto one mail's note while another's has typing:
        the script hands both over with the picture (commitNotes() in
        tt/markdown_editor.py). Saved one by one, the run broken off after
        the first, Streamlit 1.55 let go of the second mail's fields, and the
        redraw took its note from the file again - the typing lost, or the
        reference. (Streamlit 1.68 keeps them: run this with python3.)
        """
        notes = self.mails(3)
        self.app.session_state['email_fetched'] = True
        self._run()
        reference = '![shot](media/%s)' % FIRST
        for dropped, typed in ((0, 2), (2, 0)):
            with self.subTest(dropped=dropped, typed=typed):
                was = {note: self.app.text_area(key=note).value for note in notes}
                with_reference = was[notes[dropped]] + '\n\n' + reference
                with_typing = was[notes[typed]] + '\n\nPaid on the 3rd, reference %d.' % dropped
                self.app.text_area(key=notes[dropped]).input(with_reference)
                self.app.text_area(key=notes[typed]).input(with_typing)
                self.send([_picture(FIRST, RED)])
                with open('data.json', encoding='utf-8') as handle:
                    stored = {'email_task_note_%s' % task['id']: task['note']
                              for project in json.load(handle)['projects'] for task in project['tasks']}
                self.assertEqual((stored[notes[dropped]], stored[notes[typed]]), (with_reference, with_typing))
                self.assertEqual((self.app.text_area(key=notes[dropped]).value,
                                  self.app.text_area(key=notes[typed]).value), (with_reference, with_typing))
                self._run()
                self.assertEqual((self.app.text_area(key=notes[dropped]).value,
                                  self.app.text_area(key=notes[typed]).value), (with_reference, with_typing))

    def test_a_problem_under_one_mail_is_still_said_when_a_mail_below_is_saved(self):
        """
        A file that is no picture dropped onto the first mail's note while
        the second's has typing, which goes over with it: the save of the
        second breaks the run off after the first mail has said its problem
        - and what a run broken off drew, the browser throws away.
        """
        with importing_streamlit():
            import streamlit
        notes = self.mails(2)
        self.app.session_state['email_fetched'] = True
        self._run()
        shown = []
        real_error, real_rerun = streamlit.error, streamlit.rerun

        def said(body, *args, **kwargs):
            shown.append(re.sub(r'\\(.)', r'\1', body))
            return real_error(body, *args, **kwargs)

        def broken_off(*args, **kwargs):
            del shown[:]
            return real_rerun(*args, **kwargs)

        self.app.text_area(key=notes[1]).input('From: billing@example.com\n\nPaid.')
        self.app.text_area(key=KEY).input(json.dumps({
            'pictures': [], 'at': 1,
            'refused': [{'id': 'refused-a1b2c3', 'file': 'notes.pdf', 'why': 'kind', 'note': notes[0]}]}))
        with mock.patch.object(streamlit, 'error', said), mock.patch.object(streamlit, 'rerun', broken_off):
            self._run()
        self.assertTrue(any('Task details updated successfully.' in success.value for success in self.app.success))
        self.assertEqual(shown, [NOT_A_PICTURE.format(name='notes.pdf')])
        places = self.places()
        [error] = places['errors']
        self.assertEqual(error[:-1], places[notes[0]][:-1])
        self._run()
        self.assertEqual(self.errors(), [])

    def test_one_from_a_note_it_cannot_name_or_that_is_gone_under_them_all(self):
        """Said somewhere rather than nowhere, and all in one message."""
        notes = self.mails(2)
        self.app.session_state['email_fetched'] = True
        self._run()
        self.send(refused=[{'id': 'refused-a1b2c3', 'file': 'notes.pdf', 'why': 'kind', 'note': 'gone'},
                           {'id': 'refused-d4e5f6', 'file': 'plan.pdf', 'why': 'kind'},
                           {'id': 'refused-g7h8i9', 'file': 'memo.pdf', 'why': 'kind', 'note': notes[0]}])
        places = self.places()
        self.assertEqual(len(places['errors']), 2)
        self.assertEqual(places['errors'][0][:-1], places[notes[0]][:-1])
        self.assertGreater(places['errors'][1], max(places[note] for note in notes))
        self.assertEqual(self.errors(), [NOT_A_PICTURE.format(name='memo.pdf'),
                                         ' '.join((NOT_A_PICTURE.format(name='notes.pdf'),
                                                   NOT_A_PICTURE.format(name='plan.pdf')))])
        self.send()
        self.assertEqual(self.errors(), [])

    def test_takes_pictures_too(self):
        tracker = TimeTracker('data.json', op_outbox=None)
        tracker.add_main_project(TimeTracker.HIDDEN_PROJECT)
        tracker.add_task(TimeTracker.HIDDEN_PROJECT, 'Invoice 17', due_date=date.today().isoformat(),
                         note='From: billing@example.com')
        [mail] = tracker.list_tasks(TimeTracker.HIDDEN_PROJECT)
        self.app.session_state['menu'] = 'email_assignment'
        self.app.session_state['context'] = {'return_to': 'today_view'}
        # Fetching is not what is tested here; with mail set up, it would
        # ask the server.
        self.app.session_state['email_fetched'] = True
        self._run()
        self.assertIn('"email_task_note_%s"' % mail['id'], self.script())
        self.assertEqual(self.answer(), {'handled': [], 'answered': None})
        self.assertEqual(self.media()['key'], KEY)
        self.send([_picture(FIRST, RED)])
        self.assertEqual(self.stored(FIRST), RED)
        self.assertEqual(self.errors(), [])
        self.assertEqual(self.handled(), [FIRST])


class TestMovingTheData(_View):
    """Settings, Change Data Storage Location: the pictures go along, the notes refer to them relatively."""

    def move_to(self, path):
        self.app.session_state['menu'] = 'settings'
        self._run()
        [field] = [w for w in self.app.text_input if w.label == 'New Path for data file']
        field.input(path)
        [save] = [b for b in self.app.button if b.proto.form_id == 'storage_form']
        save.click()
        self._run()

    def test_they_move_with_the_data_file(self):
        self.open_edit()
        self.send([_picture(FIRST, RED), _picture(SECOND, BLUE)])
        os.makedirs('elsewhere')
        self.move_to(os.path.join('elsewhere', 'data.json'))
        self.assertTrue(os.path.exists(os.path.join('elsewhere', 'data.json')))
        moved = os.path.join(self.scratch, 'elsewhere', note_media.FOLDER)
        self.assertEqual(sorted(os.listdir(moved)), [FIRST, SECOND])
        with open(os.path.join(moved, FIRST), 'rb') as handle:
            self.assertEqual(handle.read(), RED)
        self.assertFalse(os.path.exists(self.folder))
        self.assertFalse(any('picture' in error for error in self.errors()), self.errors())

    def test_and_one_whose_name_is_taken_there_stays_and_is_said(self):
        self.open_edit()
        self.send([_picture(FIRST, RED), _picture(SECOND, BLUE)])
        there = os.path.join(self.scratch, 'elsewhere', note_media.FOLDER)
        os.makedirs(there)
        with open(os.path.join(there, FIRST), 'wb') as handle:
            handle.write(BLUE)
        self.move_to(os.path.join('elsewhere', 'data.json'))
        self.assertTrue(any('Data moved successfully.' in error and 'These pictures stayed in' in error
                            and error.endswith(': ' + FIRST) for error in self.errors()), self.errors())
        self.assertEqual(os.listdir(self.folder), [FIRST])
        self.assertEqual(self.stored(FIRST), RED)
        with open(os.path.join(there, FIRST), 'rb') as handle:
            self.assertEqual(handle.read(), BLUE)
        with open(os.path.join(there, SECOND), 'rb') as handle:
            self.assertEqual(handle.read(), BLUE)

    def test_and_what_stayed_is_said_with_both_folders_and_every_name_as_they_are(self):
        """
        Where the pictures stayed, which folder holds the others, and every
        one left behind - as they are: the message is Markdown, where the "-"
        and "_" of a path or a name would be taken for something else.
        """
        self.open_edit()
        self.send([_picture(FIRST, RED), _picture(SECOND, BLUE)])
        there = os.path.join(self.scratch, 'elsewhere', note_media.FOLDER)
        os.makedirs(there)
        for name in (FIRST, SECOND):
            with open(os.path.join(there, name), 'wb') as handle:
                handle.write(_png(0, 255, 0))
        self.move_to(os.path.join('elsewhere', 'data.json'))
        said = 'These pictures stayed in %s, because %s holds different ones of the same name: %s, %s' % tuple(
            note_media.escape(part) for part in (note_media.folder_beside('data.json'),
                                                 note_media.folder_beside(os.path.join('elsewhere', 'data.json')),
                                                 FIRST, SECOND))
        self.assertTrue(any('Data moved successfully.' in error and error.endswith(said)
                            for error in self.raw_errors()), self.raw_errors())
        self.assertEqual(sorted(os.listdir(self.folder)), [FIRST, SECOND])

    def test_and_a_name_that_is_not_all_text_is_said_all_the_same(self):
        """
        Read from a folder that is not UTF-8, on Linux, a name holds half a
        UTF-16 pair. Said as it was, every run would fail, the message never
        cleared.
        """
        self.open_edit()
        self.send([_picture(FIRST, RED)])
        os.makedirs('elsewhere')
        with mock.patch.object(note_media, 'move_beside', return_value=['Plan\udcfc.png']):
            self.move_to(os.path.join('elsewhere', 'data.json'))
        self.assertTrue(any(error.endswith(': Plan?.png') for error in self.errors()), self.errors())
        self._run()

    def test_and_what_could_not_be_moved_is_said_and_stays_where_it_was(self):
        """
        Here a file named "media" stands where their folder would go, which
        stops them as a full disk or a folder that may not be written to
        would. The data has moved all the same; no picture is lost, and the
        message says why, as it is.
        """
        self.open_edit()
        self.send([_picture(FIRST, RED)])
        os.makedirs('elsewhere')
        blocking = os.path.join('elsewhere', note_media.FOLDER)
        with open(blocking, 'w', encoding='utf-8') as handle:
            handle.write('not a folder')
        self.move_to(os.path.join('elsewhere', 'data.json'))
        self.assertTrue(os.path.exists(os.path.join('elsewhere', 'data.json')))
        [said] = [error for error in self.raw_errors() if 'Data moved successfully.' in error]
        self.assertIn('The pictures in the notes could not all be moved: ', said)
        # The error names the picture it stopped at, its path escaped like the rest.
        self.assertIn(note_media.escape(os.path.join(blocking, FIRST)), said)
        self.assertEqual(self.stored(FIRST), RED)
        with open(blocking, encoding='utf-8') as handle:
            self.assertEqual(handle.read(), 'not a folder')

    def test_and_after_a_restart_are_found_there(self):
        """
        Once the application has started again on the data file's new place,
        the Preview tab shows the pictures from there, and one pasted then
        goes there too - not into the directory the application started in.
        """
        self.open_edit()
        self.send([_picture(FIRST, RED)])
        os.makedirs('elsewhere')
        self.move_to(os.path.join('elsewhere', 'data.json'))
        self.app = AppTest.from_file(VIEW, default_timeout=20)
        self.open_edit()
        self.app.text_area(key=NOTE_KEY).input('![shot](media/%s)' % FIRST)
        self._run()
        self.assertIn('[tc-picture-1]: data:image/png;base64,%s\n\n![shot][tc-picture-1]' % _base64(RED),
                      [element.value for element in self.app.markdown])
        self.send([_picture(SECOND, BLUE)])
        moved = os.path.join(self.scratch, 'elsewhere', note_media.FOLDER)
        self.assertEqual(sorted(os.listdir(moved)), [FIRST, SECOND])
        self.assertFalse(os.path.exists(self.folder))


if __name__ == '__main__':
    unittest.main()
