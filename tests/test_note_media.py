"""
The pictures in the notes (issue #683): tt/note_media.py.

A picture pasted or dropped into a note is stored in a folder named "media"
beside data.json, and the note refers to it as ``![image](media/<name>)``.
What is tested here is the Python half: which names and which bytes are
taken, how a picture is stored without ever writing over another one or
leaving half of one behind, how the Preview tab is given the pictures in
place of their references - and only where Markdown reads them as pictures,
not inside code - and how the folder goes along when the data file moves.

The name is chosen by the editor's script on the page and handed over with
the bytes, so the checks on both are what keeps a page from writing anything
but a picture, or anywhere but into the folder.
"""

import base64
import errno
import os
import re
import shutil
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest import mock

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from tt import note_media
from tt.note_media import BadName, NameTaken, NotAPicture, PictureNotStored, TooLarge

# What each kind of picture begins with, and a little more. Nothing reads
# further than the beginning.
PNG = b'\x89PNG\r\n\x1a\n' + b'\x00\x00\x00\rIHDR' + bytes(range(40))
JPEG = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00' + bytes(range(40))
GIF = b'GIF89a' + bytes(range(40))
WEBP = b'RIFF' + (40).to_bytes(4, 'little') + b'WEBPVP8 ' + bytes(range(32))
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'

# A name such as the editor makes up: tcPictureName() in tt/markdown_editor.py.
EDITOR_NAME = 'image-20261217-143005-a1b2c3.png'


def data_address(mime, data):
    return 'data:%s;base64,%s' % (mime, base64.b64encode(data).decode('ascii'))


# What for_display() puts at the top: a link reference definition for each
# picture shown, and a blank line.
_DEFINITION = re.compile(r'''\[(tc-picture-\d+)\]:\x20(data:[^\s]+)
                         ((?:\x20(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\((?:\\.|[^()\\])*\)))?)\n''', re.X)
_LABELLED = re.compile(r'!\[((?:\\.|[^\\\[\]]|\[(?:\\.|[^\\\[\]])*\])*)\]\[(tc-picture-\d+)\]')


def clean(note):
    """
    The note as st.markdown() draws it: without the indentation all its lines
    share, nor blanks at its ends, as textwrap takes them off the note as it
    is. Its line endings stay as typed: Markdown reads "\r\n" and "\r" as
    "\n", and keeps them in the text of code.
    """
    return textwrap.dedent(note).strip()


def inline(drawn):
    """
    The note for_display() drew with each picture where its reference is, as
    Markdown reads it: its label looked up among the definitions at the top.
    Every definition is one the note uses, numbered in order.
    """
    definitions = {}
    at = 0
    while True:
        definition = _DEFINITION.match(drawn, at)
        if definition is None:
            break
        definitions[definition.group(1)] = definition.group(2) + definition.group(3)
        at = definition.end()
    if not definitions:
        return drawn
    assert drawn[at] == '\n', 'no blank line after the definitions'
    assert list(definitions) == ['tc-picture-%d' % n for n in range(1, len(definitions) + 1)], definitions
    body = drawn[at + 1:]
    assert set(_LABELLED.findall(body) and [label for _alt, label in _LABELLED.findall(body)]) == set(definitions)
    return _LABELLED.sub(lambda match: '![%s](%s)' % (match.group(1), definitions[match.group(2)]), body)


class _Said:
    """What os.stat() says of a file - with some of it changed."""

    def __init__(self, info, **changed):
        for name in ('st_mode', 'st_dev', 'st_ino', 'st_size', 'st_mtime_ns'):
            setattr(self, name, changed.get(name, getattr(info, name)))


class _Scratch(unittest.TestCase):

    def setUp(self):
        self.scratch = tempfile.mkdtemp(prefix='tc-note-media-')
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.data_file = os.path.join(self.scratch, 'data.json')
        self.folder = os.path.join(self.scratch, 'media')

    def put(self, name, data, folder=None):
        """A file in the folder, written as anyone could - not through store()."""
        path = os.path.join(folder or self.folder, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as handle:
            handle.write(data)
        return path

    def read(self, path):
        with open(path, 'rb') as handle:
            return handle.read()


class TestWhereThePicturesAreKept(unittest.TestCase):

    def test_in_a_folder_named_media_beside_the_data_file(self):
        data_file = os.path.join(tempfile.gettempdir(), 'somewhere', 'data.json')
        self.assertEqual(note_media.folder_beside(data_file),
                         os.path.join(tempfile.gettempdir(), 'somewhere', 'media'))

    def test_a_relative_data_file_is_taken_from_the_working_directory(self):
        """config.json may name the data file relative to where the app runs."""
        self.assertEqual(note_media.folder_beside(os.path.join('somewhere', 'data.json')),
                         os.path.join(os.path.abspath('somewhere'), 'media'))
        self.assertEqual(note_media.folder_beside('data.json'), os.path.join(os.getcwd(), 'media'))


class TestWhatKindOfPictureTheBytesAre(unittest.TestCase):

    def test_by_how_they_begin(self):
        for data, kind in ((PNG, 'png'), (JPEG, 'jpg'), (GIF, 'gif'),
                           (b'GIF87a' + bytes(10), 'gif'), (WEBP, 'webp')):
            with self.subTest(kind=kind, start=data[:12]):
                self.assertEqual(note_media.kind_of(data), kind)

    def test_anything_else_is_no_picture_taken(self):
        for data in (SVG, b'<?xml version="1.0"?><svg/>',
                     b'II*\x00' + bytes(20), b'MM\x00*' + bytes(20),     # TIFF, both byte orders
                     b'BM' + bytes(20),                                   # BMP
                     b'', b'GIF88a' + bytes(10),
                     b'RIFF' + bytes(4) + b'WAVEfmt ' + bytes(20),      # a RIFF that is a sound
                     b'RIFF' + bytes(4) + b'WEB',                         # cut short before the kind
                     b'\x89PNG\r\n', b'\xff\xd8', b'just some text'):
            with self.subTest(start=data[:12]):
                self.assertIsNone(note_media.kind_of(data))

    def test_twelve_bytes_are_enough_to_tell_a_webp(self):
        """A WebP names its kind in its first twelve bytes, and nothing reads further."""
        self.assertEqual(note_media.kind_of(b'RIFF' + bytes(4) + b'WEBP'), 'webp')

    def test_a_webp_is_a_riff_file_of_exactly_that_kind(self):
        for data in (b'RIFX' + bytes(4) + b'WEBPVP8 ' + bytes(20),    # a RIFF the other way round
                     b'\x00' * 8 + b'WEBPVP8 ' + bytes(20),           # no RIFF at all
                     b'RIFF' + bytes(4) + b'WEBMVP8 ' + bytes(20)):   # a RIFF of another kind
            with self.subTest(start=data[:12]):
                self.assertIsNone(note_media.kind_of(data))


class TestWhichNamesAPictureMayHave(unittest.TestCase):

    def test_the_names_the_editor_makes_up(self):
        for name in (EDITOR_NAME, 'image-20261217-143005-a1b2c3.jpg', 'image-20261217-143005-a1b2c3.jpeg',
                     'image-20261217-143005-a1b2c3.gif', 'image-20261217-143005-a1b2c3.webp'):
            with self.subTest(name=name):
                self.assertTrue(note_media.is_name(name))

    def test_and_others_of_letters_digits_hyphens_and_underscores(self):
        for name in ('x.png', '1.png', 'Screen_Shot-2.png', 'a' * 120 + '.png'):
            with self.subTest(name=name):
                self.assertTrue(note_media.is_name(name))

    def test_what_is_refused(self):
        for name in ('', 'sub/x.png', 'sub\\x.png', '..', '../x.png', '..png', '.x.png', '.png',
                     '-x.png', 'my picture.png', 'bild-ä.png', 'x.svg', 'x', 'x.',
                     'x.png.exe', 'x.exe.png', 'x.tiff', 'a' * 121 + '.png',
                     'x.png\n', 'x.png\x00', ' x.png', 'C:x.png'):
            with self.subTest(name=name):
                self.assertFalse(note_media.is_name(name))

    def test_not_one_windows_takes_for_a_device(self):
        """Stored, "CON.png" would be written to the console, "COM1.png" to a serial port."""
        for name in ('CON.png', 'con.png', 'PRN.jpg', 'AUX.gif', 'NUL.webp', 'COM1.png', 'com9.png',
                     'LPT1.png', 'lpt3.jpeg'):
            with self.subTest(name=name):
                self.assertFalse(note_media.is_name(name))
        for name in ('CONTRACT.png', 'console.png', 'COM10.png', 'nully.png', 'LPT.png', 'auxiliary.png'):
            with self.subTest(name=name):
                self.assertTrue(note_media.is_name(name))

    def test_nor_com0_or_lpt0_which_windows_reserves_as_well(self):
        for name in ('COM0.png', 'lpt0.gif'):
            with self.subTest(name=name):
                self.assertFalse(note_media.is_name(name))

    def test_what_is_not_text_is_no_name(self):
        for name in (None, 42, b'x.png', ['x.png']):
            with self.subTest(name=name):
                self.assertFalse(note_media.is_name(name))


class TestTheBytesFromThePage(unittest.TestCase):

    def test_base64_is_the_bytes(self):
        self.assertEqual(note_media.decode(base64.b64encode(PNG).decode('ascii'), 'x.png'), PNG)

    def test_what_is_not_base64_is_not_a_picture(self):
        """
        Not binascii.Error: the view tells what went wrong with a picture by
        catching what store() raises, and the bytes come from decode().
        """
        encoded = base64.b64encode(PNG).decode('ascii')
        for text in ('not base64!', 'abc', 'data:image/png;base64,' + encoded, encoded + '\n', 'äöü'):
            with self.subTest(text=text):
                with self.assertRaises(NotAPicture) as raised:
                    note_media.decode(text, 'x.png')
                self.assertIsInstance(raised.exception, PictureNotStored)
                self.assertEqual(raised.exception.name, 'x.png')


class TestStoring(_Scratch):

    def test_the_first_picture_makes_the_folder(self):
        self.assertFalse(os.path.exists(self.folder))
        path = note_media.store(self.data_file, EDITOR_NAME, PNG)
        self.assertEqual(path, os.path.join(self.folder, EDITOR_NAME))
        self.assertEqual(self.read(path), PNG)

    def test_each_kind_under_its_extension(self):
        for name, data in (('a.png', PNG), ('b.jpg', JPEG), ('c.jpeg', JPEG), ('d.gif', GIF), ('e.webp', WEBP)):
            with self.subTest(name=name):
                self.assertEqual(self.read(note_media.store(self.data_file, name, data)), data)

    def test_the_same_picture_handed_over_twice_is_stored_once(self):
        """The page sends again what it has not seen stored, in case a redraw lost it."""
        first = note_media.store(self.data_file, EDITOR_NAME, PNG)
        self.assertEqual(note_media.store(self.data_file, EDITOR_NAME, PNG), first)
        self.assertEqual(os.listdir(self.folder), [EDITOR_NAME])
        self.assertEqual(self.read(first), PNG)

    def test_a_different_picture_is_never_written_over(self):
        path = note_media.store(self.data_file, EDITOR_NAME, PNG)
        for other in (PNG + b'more', PNG[:-1] + b'\xff'):    # a different size, and the same size
            with self.subTest(size=len(other)):
                with self.assertRaises(NameTaken) as raised:
                    note_media.store(self.data_file, EDITOR_NAME, other)
                self.assertEqual(raised.exception.name, EDITOR_NAME)
                self.assertEqual(self.read(path), PNG)

    def test_no_more_than_the_limit(self):
        with mock.patch.object(note_media, 'MAX_BYTES', 64):
            note_media.store(self.data_file, 'full.png', PNG.ljust(64, b'\x00'))
            with self.assertRaises(TooLarge):
                note_media.store(self.data_file, 'over.png', PNG.ljust(65, b'\x00'))
        self.assertEqual(os.listdir(self.folder), ['full.png'])

    def test_the_limit_is_the_one_the_readme_gives(self):
        """GitHub's limit for a picture, and what the README promises: "up to 10 MB each"."""
        readme = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'README.md')
        with open(readme, encoding='utf-8') as handle:
            text = handle.read()
        self.assertEqual(note_media.MAX_BYTES % (1024 * 1024), 0)
        self.assertIn('up to %d MB each' % (note_media.MAX_BYTES // (1024 * 1024)), text)

    def test_the_bytes_must_be_a_picture(self):
        for name, data in (('x.png', SVG), ('x.png', b''), ('x.jpg', b'\xff\xd8'), ('x.gif', b'GIF8'),
                           ('x.webp', b'RIFF\x00\x00\x00\x00WEB'), ('x.png', b'%PDF-1.7')):
            with self.subTest(name=name, start=data[:8]):
                with self.assertRaises(NotAPicture):
                    note_media.store(self.data_file, name, data)
                self.assertFalse(os.path.exists(os.path.join(self.folder, name)))

    def test_a_picture_under_another_kind_s_extension_is_stored_and_shown_as_what_it_is(self):
        """
        The page takes the extension from the type the browser gives a file,
        which comes from the file's own name: a JPEG saved as .png arrives
        as .png, its reference already in the note.
        """
        for name, data, kind in (('x.png', JPEG, 'jpeg'), ('y.jpg', PNG, 'png'), ('z.webp', GIF, 'gif'),
                                 ('w.gif', WEBP, 'webp'), ('v.jpeg', PNG, 'png')):
            with self.subTest(name=name):
                self.assertEqual(self.read(note_media.store(self.data_file, name, data)), data)
                shown = inline(note_media.for_display('![a](media/%s)' % name, self.data_file, None))
                self.assertTrue(shown.startswith('![a](data:image/%s;base64,' % kind), shown[:40])

    def test_a_name_that_is_refused_writes_nothing_anywhere(self):
        for name in ('../x.png', 'sub/x.png', '.x.png', 'x.svg', 'x.png.exe', 'x.png\n', None):
            with self.subTest(name=name):
                with self.assertRaises(BadName):
                    note_media.store(self.data_file, name, PNG)
        self.assertEqual(os.listdir(self.scratch), [])

    def _failing_write(self, error, written):
        """The picture's file opened for real, its write breaking off halfway with error."""
        real_open = open

        class HalfWritten:
            def __init__(self, handle):
                self.handle = handle

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.handle.close()

            def write(self, data):
                self.handle.write(data[:len(data) // 2])
                self.handle.flush()
                written.append(os.path.getsize(self.handle.name))
                raise error

        def opening(path, mode='r', *args, **kwargs):
            handle = real_open(path, mode, *args, **kwargs)
            return HalfWritten(handle) if 'x' in mode else handle

        return mock.patch('tt.note_media.open', opening, create=True)

    def test_a_write_that_fails_leaves_no_half_picture(self):
        """
        Half a picture would be taken for the whole one the next time it is
        handed over, and that one refused as a different picture.
        """
        for error in (OSError(28, 'No space left on device'), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                written = []
                with self._failing_write(error, written), self.assertRaises(type(error)):
                    note_media.store(self.data_file, EDITOR_NAME, PNG)
                self.assertEqual(written, [len(PNG) // 2])
                self.assertFalse(os.path.exists(os.path.join(self.folder, EDITOR_NAME)))

        path = note_media.store(self.data_file, EDITOR_NAME, PNG)
        self.assertEqual(self.read(path), PNG)

    def test_what_broke_the_write_off_is_raised_even_when_the_half_picture_cannot_be_removed(self):
        """
        The view tells what went wrong from what store() raises - and an
        interrupt must stay an interrupt, not become a picture not stored.
        """
        for error in (OSError(28, 'No space left on device'), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                written = []
                with self._failing_write(error, written), \
                        mock.patch.object(note_media.os, 'remove',
                                          side_effect=PermissionError(13, 'Permission denied')), \
                        self.assertRaises(type(error)) as raised:
                    note_media.store(self.data_file, EDITOR_NAME, PNG)
                self.assertIs(raised.exception, error)
                os.unlink(os.path.join(self.folder, EDITOR_NAME))


class _Preview(_Scratch):

    def setUp(self):
        super().setUp()
        self.put('x.png', PNG)
        self.png = data_address('image/png', PNG)
        self.missed = []

    def missing(self, address):
        self.missed.append(address)
        return '*%s is not here*' % address

    def shown(self, note):
        """The note as drawn, each picture where its reference is: see inline()."""
        return inline(note_media.for_display(note, self.data_file, self.missing))

    def drawn(self, note, *alts):
        """
        The note with the references to x.png of these alt texts drawn, the
        rest as typed - as st.markdown() draws it: see clean().
        """
        note = clean(note)
        for alt in alts:
            note = note.replace('![%s](media/x.png)' % alt, '![%s](%s)' % (alt, self.png))
        return note

    def assertLeftAlone(self, note):
        self.assertEqual(self.shown(note), clean(note))
        self.assertEqual(self.missed, [])


class TestThePreview(_Preview):

    def test_a_stored_picture_is_shown_as_itself(self):
        self.assertEqual(self.shown('Before\n\n![image](media/x.png)\n\nafter'),
                         'Before\n\n![image](%s)\n\nafter' % self.png)
        self.assertEqual(self.missed, [])

    def test_each_kind_with_its_type(self):
        """A picture put into the folder by hand may be called .jpeg as well as .jpg."""
        for name, data, mime in (('a.jpg', JPEG, 'image/jpeg'), ('b.jpeg', JPEG, 'image/jpeg'),
                                 ('c.gif', GIF, 'image/gif'), ('d.webp', WEBP, 'image/webp')):
            with self.subTest(name=name):
                self.put(name, data)
                self.assertEqual(self.shown('![p](media/%s)' % name), '![p](%s)' % data_address(mime, data))

    def test_the_text_and_a_title_are_kept(self):
        for title in (' "A title"', " 'A title'", ' (A title)', '\n  "A title"'):
            with self.subTest(title=title):
                self.assertEqual(self.shown('![A cat, asleep](media/x.png%s)' % title),
                                 '![A cat, asleep](%s %s)' % (self.png, title.strip()))

    def test_the_ways_markdown_lets_an_address_be_written(self):
        for reference in ('![p](<media/x.png>)', '![p](./media/x.png)', '![p]( media/x.png )',
                          '![p](\nmedia/x.png\n)'):
            with self.subTest(reference=reference):
                self.assertEqual(self.shown(reference), '![p](%s)' % self.png)

    def test_a_name_with_a_space_in_it(self):
        """store() refuses such a name; a file put into the folder by hand may have one."""
        self.put('my picture.png', PNG)
        for reference in ('![p](media/my%20picture.png)', '![p](<media/my picture.png>)'):
            with self.subTest(reference=reference):
                self.assertEqual(self.shown(reference), '![p](%s)' % self.png)

    def test_a_picture_not_on_this_computer_is_said_to_be_missing(self):
        """As on a second computer the note was synced to: the sync carries no files."""
        note = 'One ![gone](media/gone%20away.png "t") two ![p](media/x.png)'
        self.assertEqual(self.shown(note),
                         'One *media/gone%%20away.png is not here* two ![p](%s)' % self.png)
        self.assertEqual(self.missed, ['media/gone%20away.png'])

    def test_a_file_in_the_folder_that_is_no_picture_stays_a_reference(self):
        self.put('drawing.png', SVG)
        self.assertLeftAlone('![p](media/drawing.png)')

    def test_one_that_cannot_be_read_stays_a_reference_and_the_preview_is_drawn(self):
        """A folder given a picture's name, or a picture copied from an account this one may not read."""
        os.makedirs(os.path.join(self.folder, 'folder.png'))
        self.assertLeftAlone('![p](media/folder.png)')
        locked = self.put('locked.png', PNG)
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o644)
        if not os.access(locked, os.R_OK):
            self.assertLeftAlone('![p](media/locked.png)')

    def test_references_to_anything_but_a_file_straight_in_the_folder_are_left_alone(self):
        """
        Each would find a picture if it were taken for one in the folder:
        x.png there, sub/x.png in a folder inside it, secret.png beside the
        data file.
        """
        self.put(os.path.join('sub', 'x.png'), PNG)
        self.put('secret.png', PNG, folder=self.scratch)
        for note in ('![p](pictures/x.png)', '![p](media/sub/x.png)', '![p](../media/x.png)',
                     '![p](/media/x.png)', '![p](mediax.png)', '![p](media/../media/x.png)',
                     '![p](media/..%2Fsecret.png)', '![p](media/%2E%2E%2Fsecret.png)',
                     '![p](media/..%5Csecret.png)', '![p](media/..)', '![p](media/)',
                     '![p](https://example.com/media/x.png)', '![p](http://example.com/media/x.png)',
                     '[a link](media/x.png)', 'just media/x.png in the text'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)

    def test_inside_a_fenced_block_of_code_left_alone(self):
        for opening, closing in (('```', '```'), ('~~~', '~~~'), ('```python', '```'),
                                 ('````', '````'), ('~~~', '~~~~~')):
            with self.subTest(opening=opening, closing=closing):
                note = ('![a](media/x.png)\n%s\n![b](media/x.png)\n%s\n![c](media/x.png)\n'
                        % (opening, closing))
                self.assertEqual(self.shown(note), self.drawn(note, 'a', 'c'))

    def test_a_fence_is_closed_only_by_one_of_its_own_kind_at_least_as_long(self):
        for note in ('````\n```\n![b](media/x.png)\n```\n````\n![c](media/x.png)',
                     '~~~\n```\n![b](media/x.png)\n~~~\n![c](media/x.png)',
                     '```\n~~~\n![b](media/x.png)\n```\n![c](media/x.png)',
                     '```\n``` not the end\n![b](media/x.png)\n```\n![c](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'c'))

    def test_a_fence_never_closed_runs_to_the_end(self):
        note = '![a](media/x.png)\n```\n![b](media/x.png)\n\nlater\n\n![c](media/x.png)\n'
        self.assertEqual(self.shown(note), self.drawn(note, 'a'))

    def test_a_fence_may_be_indented_by_up_to_three_spaces(self):
        """Not on the first line: st.markdown() takes the blanks off the start of the note."""
        for indent in (' ', '  ', '   '):
            for fence in ('```', '~~~'):
                with self.subTest(indent=len(indent), fence=fence):
                    note = 'Text\n\n%s%s\n![b](media/x.png)\n%s%s\n![c](media/x.png)' % (
                        indent, fence, indent, fence)
                    self.assertEqual(self.shown(note), self.drawn(note, 'c'))

    def test_and_a_block_of_html_as_well(self):
        for indent in (' ', '  ', '   '):
            with self.subTest(indent=len(indent)):
                self.assertLeftAlone('Text\n\n%s<div>\n![b](media/x.png)' % indent)
        note = 'Text\n\n    <div>\n![b](media/x.png)'
        self.assertEqual(self.shown(note), self.drawn(note, 'b'))

    def test_but_one_indented_by_four_is_no_fence(self):
        """
        It is a line of indented code, and the picture under it a picture -
        but not as the first line: st.markdown() takes the blanks off the
        start of the note, and the line is a fence.
        """
        note = 'Text\n\n    ```\n![b](media/x.png)\n'
        self.assertEqual(self.shown(note), self.drawn(note, 'b'))
        self.assertLeftAlone('    ```\n![b](media/x.png)\n')

    def test_three_backticks_closed_on_the_same_line_are_a_code_span_not_a_fence(self):
        note = '```![a](media/x.png)``` and ![b](media/x.png)\n![c](media/x.png)'
        self.assertEqual(self.shown(note), self.drawn(note, 'b', 'c'))

    def test_inside_a_code_span_left_alone(self):
        for note in ('see `![a](media/x.png)` and ![b](media/x.png)',
                     'see ``![a](media/x.png) ` inside`` and ![b](media/x.png)',
                     'see `a span\n![a](media/x.png)\nover lines` and ![b](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'b'))

    def test_a_lone_backtick_does_not_make_the_rest_code(self):
        note = 'Type a ` and see ![b](media/x.png)'
        self.assertEqual(self.shown(note), self.drawn(note, 'b'))

    def test_a_run_of_backticks_is_closed_only_by_an_equal_run(self):
        note = 'Two `` then ![b](media/x.png) and one `'
        self.assertEqual(self.shown(note), self.drawn(note, 'b'))

    def test_an_escaped_backtick_opens_no_code_span(self):
        note = 'A \\` and ![b](media/x.png) then `code`'
        self.assertEqual(self.shown(note), self.drawn(note, 'b'))

    # A code span cannot run past the end of a paragraph. Paired across blank
    # lines, a stray backtick in one paragraph and a code span in a later one
    # made everything between them code, and a stored picture there was drawn
    # by the preview as a broken image.
    def test_a_code_span_does_not_run_past_a_blank_line(self):
        note = 'Press the ` key.\n\n![b](media/x.png)\n\nThen run `ls`.'
        self.assertEqual(self.shown(note), self.drawn(note, 'b'))

    # A code span binds more tightly than the brackets around it, so a
    # picture whose text holds one is still a picture. Cut into code and
    # prose before pictures were looked for, the reference was cut apart and
    # the preview showed a broken image. tcPictureAlt() in
    # tt/markdown_editor.py keeps backticks, so dropping a file called
    # "notes `v2`.png" makes just such a reference.
    def test_a_code_span_in_the_text_of_a_picture_does_not_hide_it(self):
        note = '![notes `v2`](media/x.png)'
        self.assertEqual(self.shown(note), self.drawn(note, 'notes `v2`'))

    def test_nor_one_at_the_very_start_of_its_text(self):
        note = '![`v2` notes](media/x.png)'
        self.assertEqual(self.shown(note), self.drawn(note, '`v2` notes'))

    def test_code_right_before_or_right_after_a_picture_does_not_hide_it(self):
        for note in ('![b](media/x.png)`code`', '`code`![b](media/x.png)',
                     '![b](media/x.png)$x$', '$x$![b](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'b'))

    def test_an_escaped_bracket_in_the_text_of_a_picture(self):
        for alt in ('a \\] b', 'step \\[1\\]'):
            with self.subTest(alt=alt):
                note = '![%s](media/x.png)' % alt
                self.assertEqual(self.shown(note), self.drawn(note, alt))

    def test_an_address_in_angle_brackets_does_not_run_over_a_line_break(self):
        """Markdown takes no such address, so the reference is text, and nothing is missing."""
        for note in ('![p](<media/x.png\n>)', '![p](<media/x\n.png>)'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)

    def test_a_fence_of_tildes_may_be_indented_by_three_spaces_too(self):
        note = 'Text\n\n   ~~~\n![b](media/x.png)\n   ~~~\n![c](media/x.png)'
        self.assertEqual(self.shown(note), self.drawn(note, 'c'))

    def test_one_that_closes_it_may_be_as_well_but_not_by_four(self):
        """Indented by four, it is a line of the code - in a list item, how deep is not told."""
        note = '```\n![a](media/x.png)\n   ```\n![b](media/x.png)'
        self.assertEqual(self.shown(note), self.drawn(note, 'b'))
        for note in ('```\ncode\n    ```\n![x](media/x.png)', '~~~\ncode\n\t~~~\n![x](media/x.png)'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)

    def test_one_indented_by_a_tab_is_no_fence(self):
        """A tab at the start of a line goes as far as four spaces: the line is indented code."""
        note = 'Text\n\n\t```\n![b](media/x.png)\n'
        self.assertEqual(self.shown(note), self.drawn(note, 'b'))

    def test_two_backticks_or_tildes_at_the_start_of_a_line_open_no_block(self):
        """Two tildes are a strikethrough, two backticks a code span that may never close."""
        for note in ('``\n\n![b](media/x.png)', '~~struck out~~\n![b](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'b'))

    def test_a_note_that_ends_in_an_escaped_mark(self):
        for note in ('Taxi ![b](media/x.png) for 20\\$', 'Type ![b](media/x.png) and a \\`'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'b'))

    def test_a_backslash_at_the_end_of_a_note_escapes_nothing_at_its_start(self):
        """As a Windows folder at the end does: the note's first backtick still opens a span."""
        note = '`build.bat` ![b](media/x.png) `run.bat` in C:\\Tools\\'
        self.assertEqual(self.shown(note), self.drawn(note, 'b'))

    def test_a_note_that_does_not_mention_the_folder_is_returned_as_it_is(self):
        note = '  ![p](pictures/x.png) and ![q](images/x.png)\n```\ncode\n'
        self.assertEqual(note_media.for_display(note, self.data_file, self.missing), note)

    def test_cutting_out_the_code_loses_nothing(self):
        """Every line ending, fence and stray backtick comes back as typed."""
        self.assertLeftAlone('Social media plan\r\n\r\n```\r\nmedia\r\n```\r\n'
                             'A `span` and `` a ` b `` and a lone ` here\n'
                             '~~~~ text\n~~~\n   ```\nnot closed\u2028 and media/x.png at the end')

    def test_every_line_ending_is_one(self):
        """
        Markdown takes "\r\n" and "\r" for the end of a line as well - an
        MCP client may send either - and nothing else: not a line or a page
        separator, which Python would split lines at.
        """
        for note in ('Text\r\n\r\n    ![x](media/x.png)', 'Text\r\r    ![x](media/x.png)',
                     'Text `x\u2028# h ![x](media/x.png) `', 'Text `x\x0c# h ![x](media/x.png) `',
                     'Text `x\x85# h ![x](media/x.png) `', 'Text `x\x1c# h ![x](media/x.png) `'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)
        for note in ('> ```\r\n> code\r\nplain ![x](media/x.png)', 'Text `x\r# h ![x](media/x.png) `',
                     'Text `x\r\n# h ![x](media/x.png) `'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))

    def test_the_line_endings_drawn_as_typed(self):
        """Markdown keeps them in code: a "\r" on its own in it is shown as a space, not a line break."""
        note = '```\ra\rb\r```\n![x](media/x.png)\r\n![y\r\nz](media/x.png)\r\nc'
        drawn = note_media.for_display(note, self.data_file, self.missing)
        self.assertTrue(drawn.endswith('\n\n```\ra\rb\r```\n![x][tc-picture-1]\r\n![y\r\nz][tc-picture-1]\r\nc'), drawn)

    def test_the_indentation_taken_off_the_note_as_it_is(self):
        """
        As st.markdown() does: its lines told apart by "\n" only. Taken off
        once they are all "\n", it would be more than Streamlit takes.
        """
        for note in ('    a\r\r    ![x](media/x.png)', '  Text\r\r      ![x](media/x.png)'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)
        note = '    a\n\n    ![x](media/x.png)'
        self.assertEqual(self.shown(note), self.drawn(note, 'x'))

    def test_a_picture_changed_since_it_was_last_shown_is_shown_as_it_is_now(self):
        """The data: address is kept for as long as the file is unchanged."""
        self.assertEqual(self.shown('![p](media/x.png)'), '![p](%s)' % self.png)
        changed = PNG + b'a larger picture'
        self.put('x.png', changed)
        self.assertEqual(self.shown('![p](media/x.png)'), '![p](%s)' % data_address('image/png', changed))


class TestThePreviewOfWhatIsNotPlainProse(_Preview):
    """Formulas, code in quotes and lists, headings, and names only Windows reads otherwise."""

    def test_a_reference_between_dollar_signs_is_drawn_and_in_a_formula_only_its_label(self):
        """
        Streamlit 1.55 takes "$20 ... $3" as a formula; 1.68 does not, and
        shows the picture. Drawn either way: in 1.55's formula there is the
        short label, not megabytes of base64 - the data are at the top.
        """
        for note in ('- Taxi $20 ![a](media/x.png) plus tip $3',
                     '$$![a](media/x.png)$$',
                     '$$\n![a](media/x.png)\n$$\n',
                     '$$\n![a](media/x.png)\n\n$$',
                     '  $$$\n![a](media/x.png)\n  $$$'):
            with self.subTest(note=note):
                drawn = note_media.for_display(note, self.data_file, self.missing)
                self.assertEqual(drawn, '[tc-picture-1]: %s\n\n%s'
                                 % (self.png, clean(note).replace('](media/x.png)', '][tc-picture-1]')))

    def test_but_not_where_the_dollar_signs_make_no_formula(self):
        for note in ('Taxi $20 ![a](media/x.png)',
                     'Taxi \\$20 ![a](media/x.png) plus \\$3',
                     'Taxi $20\n\n![a](media/x.png)\n\nplus $3',
                     'Taxi $$20 ![a](media/x.png) plus $3',
                     '`$` ![a](media/x.png) `$`',
                     '$$ a $$\n![a](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'a'))

    def test_code_in_a_quote_or_in_a_list_in_a_list(self):
        for note in ('> ```\n> ![a](media/x.png)\n> ```\n',
                     '> > ~~~\n> > ![a](media/x.png)\n> > ~~~',
                     '- a\n  - b\n    ~~~\n    ![a](media/x.png)\n    ~~~',
                     '1. a\n    ```\n    ![a](media/x.png)\n    ```'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)

    def test_a_deep_fence_after_the_list_has_ended_is_indented_code_not_a_fence(self):
        note = '- a\n\nText\n    ```\n![b](media/x.png)\n'
        self.assertEqual(self.shown(note), self.drawn(note, 'b'))

    def test_a_heading_is_a_line_of_its_own(self):
        """Its backtick does not reach into the next line."""
        note = '# h `x\n![a](media/x.png) `'
        self.assertEqual(self.shown(note), self.drawn(note, 'a'))


    def test_code_in_a_list_item_of_any_kind(self):
        """Numbered with a parenthesis, or an item whose first line is empty."""
        for note in ('1) a\n    ~~~\n    ![a](media/x.png)\n    ~~~',
                     '-\n    ~~~\n    ![a](media/x.png)\n    ~~~'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)

    def test_a_code_span_does_not_reach_into_a_heading_an_item_a_quote_or_past_a_rule(self):
        """Each begins a block of its own, even right under a line of text."""
        for block in ('# A heading with ![a](media/x.png) and a `', '- ![a](media/x.png) and a `',
                      '+ ![a](media/x.png) and a `', '* ![a](media/x.png) and a `',
                      '1. ![a](media/x.png) and a `', '1) ![a](media/x.png) and a `',
                      '> ![a](media/x.png) and a `', '[^1]: ![a](media/x.png) and a `',
                      '***\n![a](media/x.png) and a `', '___\n![a](media/x.png) and a `',
                      '- - -\n![a](media/x.png) and a `', '   #  A heading ![a](media/x.png) and a `'):
            with self.subTest(block=block):
                note = 'Text with a ` in it\n' + block
                self.assertEqual(self.shown(note), self.drawn(note, 'a'))

    def test_what_looks_like_one_of_them_and_is_not(self):
        """Two marks are no rule, nor three of different kinds; nor is "0." the first of a list."""
        for line in ('**', '-*-', '#tag', '0.', '2.', '[^a b]:', '[^]:'):
            with self.subTest(line=line):
                self.assertLeftAlone('Text with a `x\n%s ![a](media/x.png) `' % line)

    def test_a_hashtag_is_no_heading(self):
        """Without a blank after it, "#" begins no heading: the span goes on into the next line."""
        self.assertLeftAlone('#tag `x\n![a](media/x.png) `')

    def test_nor_is_a_hash_indented_by_four_spaces_under_a_line_of_text(self):
        """The line goes on with the text above it, and the span from there into it."""
        for line in ('    # not a heading', '    - not an item', '     1. nor this', '    > nor a quote',
                     '    ***'):
            with self.subTest(line=line):
                self.assertLeftAlone('Text `x\n%s ![a](media/x.png) `' % line)
        self.assertLeftAlone('Text\n    # not a heading `x\n![a](media/x.png) `')

    def test_a_device_name_is_not_looked_up_in_any_spelling_windows_reads_as_one(self):
        """
        Blanks before the dot, no extension at all, a raised digit, the
        console's input and output, or anything after the first dot - a line
        break too.
        """
        for name in ('CON%20.png', 'nul%20%20.gif', 'CON', 'aux', 'COM%C2%B9.png', 'lpt%C2%B3.jpg',
                     'COM0.png', 'CONIN$.png', 'conout$.webp', 'CON.png%0A'):
            with self.subTest(name=name):
                self.assertLeftAlone('![a](media/%s)' % name)

    def test_a_name_with_a_nul_character_in_it_is_not_looked_up(self):
        """No file system has such a name - and asked for one, Python raises rather than not find it."""
        for name in ('x%00.png', 'x.png%00'):
            with self.subTest(name=name):
                self.assertLeftAlone('![a](media/%s)' % name)

    def test_a_name_windows_would_read_otherwise_is_not_looked_up(self):
        """
        "D:x.png" is x.png in the directory D: was last in, "CON.png" the
        console - nothing in the folder, on Windows, whatever it is here.
        """
        for name in ('D:x.png', 'x.png:stream', 'CON.png', 'com1.png', 'x.png.', 'x.png%20'):
            with self.subTest(name=name):
                self.assertLeftAlone('![a](media/%s)' % name)

    def test_only_what_is_straight_inside_the_folder(self):
        with mock.patch.object(note_media, '_name_in_folder', lambda address: '../x.png'):
            self.put('x.png', PNG, folder=self.scratch)
            self.assertLeftAlone('![a](media/x.png)')


class TestThePreviewsSize(_Preview):
    """All of a note's pictures go to the page with every redraw; Streamlit sends nothing over 200 MB."""

    def too_large(self, address):
        return '*%s is too large*' % address

    def shown_with_limit(self, note):
        return note_media.for_display(note, self.data_file, self.missing, self.too_large)

    def test_a_picture_larger_than_one_may_be_is_not_read(self):
        """One put there by hand: what the editor stores is never that large."""
        self.put('big.png', PNG.ljust(65, b'\x00'))
        with mock.patch.object(note_media, 'MAX_BYTES', 64), \
                mock.patch.object(note_media, '_data_address', side_effect=AssertionError('read')):
            self.assertEqual(self.shown_with_limit('![a](media/big.png)'), '*media/big.png is too large*')

    def test_one_of_exactly_that_size_is_shown(self):
        self.put('full.png', PNG.ljust(64, b'\x00'))
        with mock.patch.object(note_media, 'MAX_BYTES', 64):
            self.assertIn('data:image/png', self.shown_with_limit('![a](media/full.png)'))

    def test_no_more_of_them_all_than_the_note_may_show(self):
        """A picture shown twice goes to the page once: its second reference is to the same definition."""
        self.put('a.png', PNG + bytes(40))
        self.put('b.png', PNG + bytes(40))
        self.put('c.png', PNG)
        self.put('d.png', PNG + bytes(1))
        note = '![a](media/a.png)\n![b](media/b.png)\n![c](media/c.png)\n![a](media/a.png)\n![d](media/d.png)'
        # Room for a and c, not b - nor d, which is one byte too many.
        with mock.patch.object(note_media, 'SHOWN_MOST', len(PNG) * 2 + 40 + 4):
            shown = inline(self.shown_with_limit(note)).split('\n')
            # Drawn again, from what is kept: the same, counted the same.
            self.assertEqual(inline(self.shown_with_limit(note)).split('\n'), shown)
        self.assertIn('data:image/png', shown[0])
        self.assertEqual(shown[1], '*media/b.png is too large*')
        self.assertIn('data:image/png', shown[2])
        self.assertEqual(shown[3], shown[0])
        self.assertEqual(shown[4], '*media/d.png is too large*')

    def test_without_a_word_for_it_it_is_said_to_be_missing(self):
        self.put('big.png', PNG.ljust(65, b'\x00'))
        with mock.patch.object(note_media, 'MAX_BYTES', 64):
            self.assertEqual(self.shown('![a](media/big.png)'), '*media/big.png is not here*')

    def test_what_is_kept_to_be_shown_again_has_a_limit_of_its_own(self):
        """The app runs all day: without one, every picture ever looked at would be kept."""
        note_media._kept.clear()
        self.addCleanup(note_media._kept.clear)
        for name in ('a.png', 'b.png', 'c.png'):
            self.put(name, PNG + name.encode() * 10)
        each = len(data_address('image/png', PNG + b'a.png' * 10))
        with mock.patch.object(note_media, 'KEPT_MOST', 2 * each):
            for name in ('a.png', 'b.png', 'a.png', 'c.png'):
                note_media.for_display('![x](media/%s)' % name, self.data_file, self.missing)
            self.assertEqual([os.path.basename(key[0]) for key in note_media._kept], ['a.png', 'c.png'])
            self.assertLessEqual(sum(len(value) for value in note_media._kept.values()), 2 * each)
            # Counted as they come and go, not all over again.
            self.assertEqual(note_media._kept.size, sum(len(value) for value in note_media._kept.values()))

    def test_a_picture_changed_since_is_read_again(self):
        note_media._kept.clear()
        self.addCleanup(note_media._kept.clear)
        self.assertEqual(self.shown('![x](media/x.png)'), '![x](%s)' % self.png)
        os.remove(os.path.join(self.folder, 'x.png'))
        self.put('x.png', GIF + b'longer')
        self.assertEqual(self.shown('![x](media/x.png)'), '![x](%s)' % data_address('image/gif', GIF + b'longer'))

    def _changed(self, data, keep_time):
        """x.png, shown once, written over with data - its time moved on a second, or put back."""
        note_media._kept.clear()
        self.addCleanup(note_media._kept.clear)
        self.assertEqual(self.shown('![x](media/x.png)'), '![x](%s)' % self.png)
        path = os.path.join(self.folder, 'x.png')
        before = os.stat(path)
        self.put('x.png', data)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + (0 if keep_time else 10 ** 9)))
        return self.shown('![x](media/x.png)')

    def test_a_picture_changed_to_one_of_the_same_size_is_read_again(self):
        same_size = PNG[:-1] + b'\xff'
        self.assertEqual(self._changed(same_size, keep_time=False),
                         '![x](%s)' % data_address('image/png', same_size))

    def test_a_picture_put_back_with_the_time_the_old_one_had_is_read_again(self):
        """Copied back from a backup that keeps the times of its files - as cp -p and rsync -t do."""
        other = PNG + b'from the backup'
        self.assertEqual(self._changed(other, keep_time=True),
                         '![x](%s)' % data_address('image/png', other))

    def test_a_few_screenshots_are_not_read_again_with_every_redraw(self):
        """That is what keeping them is for: the preview is drawn again with every redraw of its form."""
        note_media._kept.clear()
        self.addCleanup(note_media._kept.clear)
        for name in ('a.png', 'b.png', 'c.png'):
            self.put(name, PNG + bytes(300 * 1024))
        note = '![a](media/a.png)\n![b](media/b.png)\n![c](media/c.png)'
        read = []
        real_open = os.open

        def opening(path, *args, **kwargs):
            read.append(os.path.basename(path))
            return real_open(path, *args, **kwargs)

        with mock.patch('os.open', opening):
            first = self.shown(note)
            self.assertEqual(self.shown(note), first)
            self.assertEqual(self.shown(note), first)
        self.assertEqual(read, ['a.png', 'b.png', 'c.png'])

    def test_a_file_that_is_no_picture_takes_none_of_the_room(self):
        """It is not sent to the page: the pictures after it are."""
        self.put('drawing.png', SVG)
        note = '![d](media/drawing.png)\n![x](media/x.png)'
        with mock.patch.object(note_media, 'SHOWN_MOST', len(SVG) + len(PNG) - 1):
            self.assertEqual(inline(self.shown_with_limit(note)), self.drawn(note, 'x'))

    def test_what_one_note_may_show_fits_into_a_message_streamlit_sends(self):
        """
        Each picture goes to the page as base64, a third larger than itself,
        and Streamlit sends nothing larger than 200 MB (server.maxMessageSize,
        in millions of bytes): a note with more would not be drawn at all.
        """
        as_base64 = 4 * -(-note_media.SHOWN_MOST // 3)
        self.assertLess(as_base64, 200 * 1000 * 1000)

    def test_and_all_of_it_is_kept_to_be_shown_again(self):
        """With less, read in the same order with every redraw, each would push out the one needed next."""
        self.assertGreaterEqual(note_media.KEPT_MOST, 4 * -(-note_media.SHOWN_MOST // 3))

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'no named pipes here')
    def test_a_pipe_in_a_picture_s_place_is_not_waited_for(self):
        """Opened to be read, a pipe waits for someone to write into it - and the preview, with every redraw."""
        os.mkfifo(os.path.join(self.folder, 'pipe.png'))
        done = []
        drawing = threading.Thread(target=lambda: done.append(self.shown('![p](media/pipe.png)')), daemon=True)
        drawing.start()
        drawing.join(5)
        self.assertEqual(done, ['![p](media/pipe.png)'])

    @unittest.skipUnless(os.path.exists('/dev/zero') and hasattr(os, 'symlink'), 'no /dev/zero to link to')
    def test_nor_is_a_device_read(self):
        """It has no size, and no end: the preview would read until the memory ran out."""
        os.symlink('/dev/zero', os.path.join(self.folder, 'zero.png'))
        self.assertLeftAlone('![p](media/zero.png)')

    def test_one_that_grew_since_it_was_looked_at_is_read_no_further_than_it_may_be(self):
        """Copied in, or synced, while the preview is drawn: what it read, past the limit, is not sent."""
        note_media._kept.clear()
        self.addCleanup(note_media._kept.clear)
        path = self.put('grows.png', PNG + bytes(100))
        real_stat, real_fstat = os.stat, os.fstat

        def stat(name, *args, **kwargs):
            info = real_stat(name, *args, **kwargs)
            return _Said(info, st_size=len(PNG)) if name == path else info

        with mock.patch.object(note_media, 'MAX_BYTES', len(PNG) + 10), \
                mock.patch('os.stat', stat), \
                mock.patch('os.fstat', lambda handle: _Said(real_fstat(handle), st_size=len(PNG))):
            self.assertEqual(self.shown_with_limit('![g](media/grows.png)'), '*media/grows.png is too large*')
        self.assertEqual(list(note_media._kept), [])

    def test_one_that_shrank_since_it_was_looked_at_is_shown_as_it_is_and_not_kept(self):
        """Kept, what was read would be shown on as if it were all there was, until the file changed again."""
        note_media._kept.clear()
        self.addCleanup(note_media._kept.clear)
        path = self.put('shrank.png', PNG)
        real_stat, real_fstat = os.stat, os.fstat
        with mock.patch('os.stat', lambda name, *args, **kwargs: (
                _Said(real_stat(name), st_size=len(PNG) + 10) if name == path else real_stat(name))), \
                mock.patch('os.fstat', lambda handle: _Said(real_fstat(handle), st_size=len(PNG) + 10)):
            self.assertIn(base64.b64encode(PNG).decode('ascii'), self.shown('![s](media/shrank.png)'))
        self.assertEqual(list(note_media._kept), [])

    def test_one_changed_between_being_looked_at_and_being_opened_is_left_for_the_next_redraw(self):
        """Not kept either: a moment later, it is what the next redraw reads."""
        note_media._kept.clear()
        self.addCleanup(note_media._kept.clear)
        path = self.put('changed.png', PNG)
        real_stat = os.stat
        for change in ({'st_size': len(PNG) - 1}, {'st_mtime_ns': 0}):
            with self.subTest(change=change), mock.patch('os.stat', lambda name, *args, **kwargs: (
                    _Said(real_stat(name), **change) if name == path else real_stat(name))):
                self.assertLeftAlone('![c](media/changed.png)')
        self.assertEqual(list(note_media._kept), [])
        self.assertIn('data:image/png', self.shown('![c](media/changed.png)'))


    def test_a_picture_in_a_definition_and_drawn_as_well_goes_twice(self):
        """Into the definition, and into the one at the top: each counts."""
        self.put('a.png', PNG)
        note = '[d]: media/a.png\n\n![a](media/a.png)'
        with mock.patch.object(note_media, 'SHOWN_MOST', len(PNG) * 2):
            self.assertNotIn('too large', self.shown_with_limit(note))
        with mock.patch.object(note_media, 'SHOWN_MOST', len(PNG) * 2 - 1):
            self.assertTrue(self.shown_with_limit(note).endswith('\n\n*media/a.png is too large*'))

    def test_one_too_large_leaves_those_after_it_shown(self):
        self.put('big.png', PNG.ljust(65, b'\x00'))
        with mock.patch.object(note_media, 'MAX_BYTES', 64):
            drawn = self.shown_with_limit('![a](media/big.png) ![x](media/x.png)')
        self.assertTrue(drawn.endswith('\n\n*media/big.png is too large* ![x][tc-picture-1]'), drawn)

    def test_what_is_shown_in_place_of_a_second_copy_too_large_keeps_apart_as_well(self):
        """From the text around it, and from the line under it, which it would make a table of without its "|"."""
        self.put('a.png', PNG)
        with mock.patch.object(note_media, 'SHOWN_MOST', len(PNG) + 1):
            drawn = self.shown_with_limit('[d]: media/a.png\n\n![a](media/a.png)www.e.com')
            self.assertTrue(drawn.endswith('\n\n*media/a.png is too large*&#119;ww.e.com'), drawn)
            drawn = self.shown_with_limit('[d]: media/a.png\n\na | ![a](media/a.png "|")\n--|--')
            self.assertTrue(drawn.endswith('\n\na | *media/a.png is too large*\n\u200b--|--'), drawn)


class TestThePreviewOfAHostileNote(_Preview):
    """A note can come from anywhere - an imported mail, an MCP client - and is read with every redraw."""

    def assertQuick(self, note):
        """
        The quickest of three counts, the other two only taken if they are
        needed: a shared machine can stand still for a second in the middle
        of one, which says nothing about this code. What is gone through
        again and again takes too long every time.
        """
        taken = []
        while len(taken) < 3:
            began = time.perf_counter()
            note_media.for_display(note, self.data_file, self.missing)
            taken.append(time.perf_counter() - began)
            if taken[-1] < 1.0:
                return
        self.fail('took %s seconds' % ', '.join('%.2f' % seconds for seconds in taken))

    def test_many_blanks_where_a_reference_may_have_some(self):
        """Each with the folder's name in it: one without is not read at all."""
        for note in ('media ![a](' + ' ' * 100000 + 'x',
                     '![a](media/x.png' + ' ' * 100000 + 'x',
                     '![a](media/x.png' + ' \t' * 50000 + '\n' + ' ' * 50000 + 'x',
                     'media ![a](\n' + ' ' * 100000):
            with self.subTest(start=note[:20]):
                self.assertQuick(note)

    def test_many_pictures_among_many_code_spans(self):
        """Each picture is held against the code near it, not against all of it."""
        self.assertQuick('media `c` ![a](x) ' * 5500)
        self.assertQuick('`c` ![a](media/x.png) ' * 4500)

    def test_many_runs_of_backticks_or_dollar_signs_each_of_another_length(self):
        for mark in '`$':
            with self.subTest(mark=mark):
                self.assertQuick('media ' + ''.join(mark * length + ' x ' for length in range(1, 1500)))

    def test_many_beginnings_of_html_that_nothing_ends(self):
        """Each "<!--" would otherwise be looked for the end of to the end of the paragraph."""
        for start in ('a<!--', 'a<?', 'a<![CDATA[', 'a<!X', '<a b="', "<a b='", 'a<b@', 'a<ab:'):
            with self.subTest(start=start):
                self.assertQuick('media ' + start * 100000)

    def test_many_markers_of_quotes_or_many_tabs(self):
        for note in ('media\n' + '>' * 1000000, 'media\n' + '> ' * 500000, 'media\n' + ' ' * 1000000 + '>',
                     'media\n' + ('> ' * 200 + 'x\n') * 2500, 'media\n' + ('\t' * 100 + 'x\n') * 10000,
                     '![a](\n' + '>' * 1000000 + 'x', '![a\n' + ('> ' * 1000 + '\n') * 500 + ']',
                     'media ' + '![a [b' * 100000, 'media ![a](media/' + '()' * 300000,
                     'media ' + '![a](media/(x)' * 18000, ('- ```\n' * 100000) + ' media'):
            with self.subTest(start=note[:12]):
                self.assertQuick(note)

    def test_many_titles_addresses_or_spaces_nothing_ends(self):
        """Each would otherwise be looked for the end of from every link."""
        picture = '![x](media/x.png)'
        for note in (picture + '\n\n' + '[a](b (' * 40000, picture + ' ' + '![a](b "' * 30000,
                     '![a](media/x.png (x ' * 30000, picture + ' ' + 'www._' * 60000, picture + ' ' + '_www.' * 60000,
                     picture + ' ' + 'a@b.' * 60000, '[a](' * 20000 + picture, 'a\n:-' + ' ' * 300000 + 'x\n\n' + picture,
                     '## a' + '\t' * 300000 + 'b\n\n' + picture, '## a' + ' #' * 200000 + 'b\n\n' + picture,
                     '[a](' * 6000 + '![p](media/x.png "t")' * 6000, '<span title="' * 12000 + '![p](media/x.png "t")' * 12000,
                     '![' + '[' * 100000 + 'a' + ']' * 100000 + '](media/x.png)', '[' * 30000 + '[a](b)' * 30000 + picture,
                     ''.join('\t' * i + '- a\n' for i in range(63)) + ('\t' * 63 + 'b\n') * 5000 + picture,
                     '\n'.join(['- ' * 60 + picture] * 2000)):
            with self.subTest(start=note[:12]):
                self.assertQuick(note)

    def test_many_labels_like_those_drawn(self):
        """Each is looked for once."""
        self.assertQuick('media ' + ' '.join('tc-picture%d-' % number for number in range(60000, 1, -1)) + ' tc-picture- ![a](media/x.png)')

    def test_many_addresses_in_one_with_an_underscore_at_its_end(self):
        """Its last parts are read once, not for each "www." in it."""
        self.assertQuick('_www.' * 60000 + 'a' * 300000 + '_b ![b](media/x.png)')

    def test_a_wide_table(self):
        """Where the line each cell is on begins is looked up, not searched for."""
        self.assertQuick('a|' * 70000 + '\n' + '-|' * 70000 + '\n' + 'b|' * 70000 + '\n\n![x](media/x.png)')

    def test_many_lines_of_backticks(self):
        """
        Each is drawn on its own: not all the changes after it. Asked
        directly, with many changes: in a note, the pictures that make them
        take longer than that would.
        """
        lines = '```a```\n' * 10000
        note = lines + 'x' * 200000
        changes = [(at, at + 1, 'y') for at in range(len(lines), len(note))]
        began = time.perf_counter()
        self.assertEqual(note_media._fences_drawn(note, changes, list(range(0, len(lines), 8))), [])
        self.assertLess(time.perf_counter() - began, 1.0)

    def test_many_definitions_and_many_pictures_drawn(self):
        """Neither the definitions nor the labels are gone through again for each cell a picture is drawn in."""
        self.assertQuick(''.join('[%d]: b\n' % i for i in range(9990)) + '\n|a|\n|-|\n|' + '![](media/a)|' * 15000 + '\n')
        self.assertQuick('[![[a](b)](media/q.png)](u) ' * 15000)

    def test_many_definitions_of_a_picture_of_the_note(self):
        """Its data, as long as they may be, are not read once more."""
        self.put('big.png', PNG + bytes(3 << 20))
        self.assertQuick('Shots: ![a][s1] ![b][s2] ![c][s3]\n\n[s1]: media/big.png\n[s2]: media/big.png\n[s3]: media/big.png')

    def test_many_pictures_kept_from_what_they_are_in(self):
        """The text drawn is read once, not once more for each link or HTML a picture is kept from."""
        for note in ('www.<a b=![](media/x.png "")> ' * 10000, 'www.x<a title="![p](media/x.png "t")"> ' * 10000,
                     '< ' * 150000 + '[](' * 7 + '![](media/x.png "t"))',
                     '[a](' * 8 + '![x](media/x.png "t")' + ')' * 8 + ' ' + '[a](' * 20000,
                     '[a](' * 5000 + '![p](media/x.png "t")' + ')' * 5000):
            with self.subTest(start=note[:12]):
                self.assertQuick(note)

    def test_many_brackets_or_addresses_made_links_of_as_they_are(self):
        """Each "[" after a backslash would otherwise be looked for the end of to the end of the note."""
        picture = '![x](media/x.png)'
        for note in ('\\[' * 100000 + 'http://x' + picture, 'http://x.com`a ' * 50000 + picture,
                     ('http://x`' + ' `') * 40000 + picture, '[' * 200000 + 'http://x' + picture,
                     '![' + '[a]' * 60000 + '](x)' + picture, '![' + '[[a](b)]' * 30000 + '](x)',
                     ('[a] http://x.com' + picture + ' ') * 15000, (picture + 'www.') * 15000,
                     '[a]: b' + picture * 30000, ('![x](media/x.png "|")\n| - |\n') * 5000):
            with self.subTest(start=note[:12]):
                self.assertQuick(note)

    def test_no_empty_line_in_a_reference(self):
        """
        It ends the paragraph, and the reference is none - nor may the title
        the preview copies into its definition have one: the definition
        would be text, and the picture's data shown as such. In a quote, a
        line with nothing but its markers is empty; and so is one between
        two line endings of any kind.
        """
        for note in ('![x](media/x.png "a\n\nb")', "![x](media/x.png 'a\n \nb')", '![x](media/x.png (a\n\t\nb))',
                     '![x](media/x.png\n\n"t")', '![a\n\nb](media/x.png)', '![a\n  \nb](media/x.png)',
                     '> ![x](media/x.png "a\n>\n> b")', '> ![x](media/x.png "a\n> >\nb")', '> ![a\n> \n> b](media/x.png)',
                     '![x](media/x.png "a\r\rb")', '![x](media/x.png "a\r\n\r\nb")', '![x](media/x.png "a\n\r\nb")'):
            with self.subTest(note=note):
                self.assertNotIn('data:', note_media.for_display(note, self.data_file, self.missing))
        # One line ending is no empty line.
        for note in ('![x](media/x.png "a\nb")', '![a\nb](media/x.png)', '![x](media/x.png\n"t")'):
            with self.subTest(note=note):
                self.assertIn('data:image/png', self.shown(note))

    def test_and_with_blanks_the_reference_is_still_found(self):
        for note in ('![a](media/x.png)', '![a]( media/x.png )', '![a](media/x.png\n)', '![a](\nmedia/x.png)',
                     '![a](\n  media/x.png "t"\n  )', '![a](media/x.png "t" )',
                     # In a quote, the next line has its markers; any line
                     # ending is one.
                     '> ![x](media/x.png\n> "t")', '> ![x](\n> media/x.png)', '> > ![x](\n> > media/x.png\n> > )',
                     '![a](\r\nmedia/x.png\r\n)', '![a](media/x.png\r\n"t")', '![a](\rmedia/x.png)',
                     # Brackets in pairs in its text.
                     '![a [b] c](media/x.png)', '![Figure [1]](media/x.png)'):
            with self.subTest(note=note):
                self.assertIn('data:image/png', self.shown(note))
        for note in ('![a](\n\nmedia/x.png)', '![a](media/x.png\n\n)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), note)


class TestThePreviewAsDrawn(_Preview):
    """What for_display() gives Streamlit: the data at the top, the references pointing there."""

    def assertOneLineEach(self, drawn, titles):
        """The definitions at the top, a line each, with these titles."""
        head = drawn.split('\n\n', 1)[0].split('\n')
        self.assertEqual(len(head), len(titles), head)
        for line, title in zip(head, titles):
            definition = _DEFINITION.match(line + '\n')
            self.assertIsNotNone(definition, line)
            self.assertEqual(definition.group(3), ' ' + title if title else '')

    def test_a_title_over_lines_is_one_line_in_its_definition(self):
        """
        Copied as it is, it would end the definition's paragraph where its
        next line has the markers of a quote the definition is not in - and
        the picture's data be shown as text.
        """
        for note, title in (('> The customer sent this:\n> ![Screenshot](media/x.png "Error dialog,\n> second attempt")',
                             '"Error dialog, second attempt"'),
                            ('> > ![x](media/x.png "a\n> > b")', '"a b"'),
                            ('> - ![x](media/x.png "a\n>   b")', '"a b"'),
                            ('> ![x](media/x.png "a\nb")', '"a b"'),
                            ('![x](media/x.png "Steps:\n2. open the menu")', '"Steps: 2. open the menu"'),
                            ('![x](media/x.png "a\n-b")', '"a -b"'),
                            ('![x](media/x.png "a\n#b")', '"a #b"'),
                            ('![x](media/x.png "a\n    # b")', '"a # b"'),
                            ('![x](media/x.png "a\n| - | - |\nb")', '"a | - | - | b"'),
                            ('![x](media/x.png "a\n<span>b")', '"a <span>b"'),
                            ('![x](media/x.png "a\n    <div>\nb")', '"a <div> b"'),
                            ('![x](media/x.png "a\n---b")', '"a ---b"'),
                            ('> ![x](media/x.png "a\r\n> b")', '"a b"'),
                            ('![x](media/x.png\n  "t")', '"t"')):
            with self.subTest(note=note):
                drawn = self.drawn_as_is(note)
                self.assertOneLineEach(drawn, [title])
                self.assertIn('![', drawn.split('\n\n', 1)[1])

    def test_nor_is_there_a_picture_over_a_line_that_begins_a_block(self):
        """
        It ends the paragraph the picture began in first - a heading, a list
        item, a rule, a fence, a quote, the line under a heading, a block of
        HTML: there is none, and its data would be shown as text.
        """
        for note in ('![x](media/x.png "Steps:\n1. open the menu")', '![x](media/x.png "a\n- b")',
                     '![x](media/x.png "a\n* b")', '![x](media/x.png "a\n+ b")', '![x](media/x.png "a\n1) b")',
                     '![x](media/x.png "a\n# b")', '![x](media/x.png "a\n   ###### b")',
                     '![x](media/x.png "a\n> b")', '> ![x](media/x.png "a\n> > b")',
                     '![x](media/x.png "a\n***\nb")', '![x](media/x.png "a\n_ _ _\nb")',
                     '![x](media/x.png "a\n=\nb")', '![x](media/x.png "a\n---\nb")',
                     '![x](media/x.png (a\n  # b))', "![x](media/x.png 'a\n```\nb')",
                     "![x](media/x.png 'a\n~~~\nb')", '![x](media/x.png "a\r# b")',
                     '![x](media/x.png "a\n<div>\nb")', '![x](media/x.png "a\n<!-- c -->")',
                     '![x](media/x.png "a\n[^1]: b")', '![x\n# y](media/x.png)', '![x](\n# media/x.png)'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)

    def drawn_as_is(self, note):
        return note_media.for_display(note, self.data_file, self.missing)

    def test_the_data_are_at_the_top_and_the_reference_points_there(self):
        self.assertEqual(self.drawn_as_is('Before ![shot](media/x.png) after'),
                         '[tc-picture-1]: %s\n\nBefore ![shot][tc-picture-1] after' % self.png)

    def test_a_picture_referred_to_more_than_once_goes_once_with_the_first_title(self):
        """
        Each title its own copy, a picture of 10 MB referred to under eight
        of them would go to the page six times - and the seventh be said to
        be too large, under the same picture. A reference to a definition
        has no title of its own: the first one's is the picture's.
        """
        self.put('y.gif', GIF)
        note = '![a](media/x.png) ![b](media/y.gif) ![c](./media/x.png) ![d](media/x.png "T")'
        self.assertEqual(self.drawn_as_is(note),
                         '[tc-picture-1]: %s\n[tc-picture-2]: %s\n\n'
                         '![a][tc-picture-1] ![b][tc-picture-2] ![c][tc-picture-1] ![d][tc-picture-1]'
                         % (self.png, data_address('image/gif', GIF)))
        note = '![a](media/x.png "One") ![b](media/x.png "Two")'
        self.assertEqual(self.drawn_as_is(note),
                         '[tc-picture-1]: %s "One"\n\n![a][tc-picture-1] ![b][tc-picture-1]' % self.png)

    def test_nothing_is_put_on_top_of_a_note_with_no_picture_to_show(self):
        for note in ('![gone](media/gone.png)', '`![a](media/x.png)`', 'media, but no picture'):
            with self.subTest(note=note):
                self.assertFalse(self.drawn_as_is(note).startswith('[tc-picture'))

    def test_the_definitions_go_where_nothing_of_the_note_can_take_them_in(self):
        """At the top: not even a fence left open at its end does."""
        note = '![a](media/x.png)\n```\nnever closed'
        drawn = self.drawn_as_is(note)
        definitions, body = drawn.split('\n\n', 1)
        self.assertEqual(definitions, '[tc-picture-1]: %s' % self.png)
        self.assertNotIn('data:', body)
        self.assertEqual(body, note.replace('](media/x.png)', '][tc-picture-1]'))

    def test_indented_code_deep_in_a_list_item_is_told_apart(self):
        """Four columns past where the item's text begins: the reference in it is left as typed."""
        for note in ('- a\n\n        ![a](media/x.png)', '10. a\n\n        ![a](media/x.png)',
                     '> - a\n>\n>       ![a](media/x.png)', '[^1]: a\n\n        ![a](media/x.png)'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)


class TestThePreviewAsGfmReadsIt(_Preview):
    """Where a code span ends, or a fence, as Streamlit's Markdown has it."""

    def test_a_table_cell_is_where_a_code_span_ends(self):
        """GFM cuts a row into its cells before anything else."""
        for note in ('| a | b |\n| - | - |\n| `x | ![x](media/x.png) | y` |',
                     '> | a | b |\n> |---|:-:|\n> | `x | ![x](media/x.png) `y |',
                     'Some text\n| a | b |\n| - | - |\n| `x | ![x](media/x.png) | y` |',
                     '- | a | b |\n  | - | - |\n  | `x | ![x](media/x.png) | y` |',
                     # Without the pipes at either end, in either line.
                     'a | b\n--- | ---\n`x | ![x](media/x.png) | y`',
                     'a | b\n|---|---|\n`x | ![x](media/x.png) | y`',
                     '| a | b |\n| - | -\n| `x | ![x](media/x.png) | y` |',
                     '   a | b\n   --- | ---\n`x | ![x](media/x.png) | y`',
                     # An escaped pipe parts no cells.
                     'a \\| b | c\n--- | ---\n`x | ![x](media/x.png) | y`',
                     # The picture in the first row of a table right under text.
                     'Some text\n| a | b |\n| - | - |\n| ![x](media/x.png) | `c` |'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))
        # Within one cell, a code span is one - an escaped pipe in it too.
        for note in ('| a | b |\n| - | - |\n| `![x](media/x.png)` | y |',
                     '| a | b |\n| - | - |\n| `x \\| ![x](media/x.png)` | y |'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)
        # Without the line of hyphens it is no table, nor with another
        # number of cells in it, nor where that line is not in the quote the
        # first is in, nor indented by four. A heading ends the table.
        for note in ('a | `b\n![x](media/x.png) | c`',
                     'a | b\n| - | - | - |\n| `x | ![x](media/x.png) | y` |',
                     '> `a | ![x](media/x.png)`\n| - | - |',
                     'a | b\n    --- | ---\n`x | ![x](media/x.png) | y`',
                     '| a | b |\n| - | - |\n# h `x | ![x](media/x.png) | y`'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)

    def test_lines_of_a_quote_are_one_paragraph(self):
        for note in ('> `a\n> ![x](media/x.png)`', '> > `a\n> > ![x](media/x.png)`', '> `a\n![x](media/x.png)`'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)
        # A quote in it begins one of its own.
        note = '> `a\n> > ![x](media/x.png) `'
        self.assertEqual(self.shown(note), self.drawn(note, 'x'))

    def test_the_line_under_a_heading_ends_it(self):
        for underline in ('===', '---', '-', '  ='):
            with self.subTest(underline=underline):
                note = 'Price `5\n%s\n![x](media/x.png) and `3' % underline
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))

    def test_a_backslash_escaped_is_no_escape(self):
        for note in ('\\\\`![x](media/x.png)`', 'a \\\\\\\\``![x](media/x.png)``'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)
        for note in ('\\`![x](media/x.png)`', 'a \\\\\\`![x](media/x.png)`'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))

    def test_a_fence_ends_with_the_quote_or_the_list_item_it_is_in(self):
        """An empty line without the quote's marker ends the quote, and what is in it."""
        for note in ('> ```\n> code\nplain ![x](media/x.png)',
                     '> > ~~~\n> > code\n> after ![x](media/x.png)',
                     '- step\n  ```\n  code\nNew paragraph ![x](media/x.png)',
                     '> ```\n\n> ![x](media/x.png)', '> <!-- note\n\n> ![x](media/x.png)',
                     '>     code\n\n> ![x](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))
        # A blank line in it, or one indented as deep as the item, does not;
        # nor does a fence in a quote of its own in it, which is code.
        for note in ('> ```\n>\n> ![x](media/x.png)', '- step\n  ```\n\n  ![x](media/x.png)',
                     '> ```\n> > ```\n> ![x](media/x.png)\n> ```',
                     '> ```\n> > ![x](media/x.png)\n> ```'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)

    def test_a_quote_s_marker_and_what_is_indented_after_it(self):
        """
        One space after the marker is the marker's; of a tab, one column.
        Tabs go on to the next column of four, counted from the line's start.
        """
        for note in ('> text\n>\n>    ![x](media/x.png)', '> \t![x](media/x.png)', '>  \t![x](media/x.png)',
                     '> text\n>\n> \t![x](media/x.png)', '>\t![x](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))
        for note in ('> text\n>\n>     ![x](media/x.png)', '> > \t![x](media/x.png)',
                     'Text\n\n   >     ![x](media/x.png)', 'Text\n\n   > text\n   >\n   >     ![x](media/x.png)',
                     '>\t  ![x](media/x.png)', '>\t\t![x](media/x.png)', 'Text\n\n    > ![x](media/x.png)'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)

    def test_a_list_item_goes_on_with_its_text_and_what_is_in_it(self):
        """
        A line that goes on with the text of an item, though not indented,
        or a quote in it, keeps the lines indented after it in the item -
        and a picture there no code.
        """
        for note in ('- Step one\nwrapped\n\n    ![image](media/x.png)\n\n- Step two',
                     '1. Called the customer about the\ninvoice, they want a screenshot\n\n    ![image](media/x.png)',
                     '- Project\n  - Called the customer about the\ninvoice\n\n    ![image](media/x.png)',
                     '1. Called the customer\n   > Please send a screenshot\n\n    ![image](media/x.png)',
                     '- a\n\n  > quote\n\n    ![image](media/x.png)',
                     '> - a\n> lazy\n>\n>     ![image](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'image'))
        # Not one that begins a block, nor one after an empty line.
        for note in ('- a\n# h\n\n    ![image](media/x.png)', '- a\n> q\n\n    ![image](media/x.png)',
                     '- a\n\nb\n\n    ![image](media/x.png)', '- a\n```\n![image](media/x.png)'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)

    def test_a_block_that_begins_after_the_marker_of_a_list_item_or_a_footnote(self):
        """In it: indented as the item's text is, it goes on; what is not ends both."""
        for note in ('- ```\n  ![x](media/x.png)\n  ```', '1. ~~~\n   ![x](media/x.png)',
                     '* ```\n  ![x](media/x.png)', '[^1]: ```\n    ![x](media/x.png)\n    ```',
                     'Text\n- ```\n  ![x](media/x.png)', '- <div>\n  ![x](media/x.png)',
                     '- <!-- ![x](media/x.png) -->', '- a\n- ```\n  ![x](media/x.png)',
                     '> - ```\n>   ![x](media/x.png)', '- ``` ![x](media/x.png) ```',
                     # Any tag alone on the line begins a block in an item: no text comes before it.
                     '- <span>\n  ![x](media/x.png)', 'Text\n- <span>\n  ![x](media/x.png)',
                     # A fence where the item ended opens one of its own.
                     '- ```\n  code\n```\n![x](media/x.png)'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)
        for note in ('- ```\n  code\n  ```\n\n  ![x](media/x.png)', '- ```\n  code\n\n![x](media/x.png)',
                     '- `code` ![x](media/x.png)', '-     ```\n  ![x](media/x.png)', '1. ```\n   code\n   ```\n2. ![x](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))

    def test_nor_does_a_rule_or_a_line_indented_by_four_begin_a_list(self):
        for note in ('* * *\n\n    ![x](media/x.png)', 'Text\n\n        - ![x](media/x.png)',
                     '- - -\n\n    ![x](media/x.png)'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)

    def test_a_footnote_is_a_block_as_a_list_item_is(self):
        """GitHub's Markdown, and so Streamlit's, has them: what is indented under one is in it."""
        for note in ('Text[^1]\n\n[^1]: Note\n\n    ![x](media/x.png)',
                     'Press `x\n[^1]: ![x](media/x.png) `\n\nSee[^1]',
                     'Text[^note]\n\n[^note]: ![x](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))

    def test_a_list_in_a_quote(self):
        for note in ('> - a\n>\n>     ```\n>     ![x](media/x.png)\n>     ```',
                     '> - a\n>     ```\n>     ![x](media/x.png)\n>     ```',
                     '> - a\n>   - b\n>     ~~~\n>     ![x](media/x.png)\n>     ~~~'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)

    def test_a_picture_commented_out(self):
        """
        As on GitHub - but Streamlit shows the comment as the text it is. At
        the start of a line, it begins a block of HTML, which runs to the
        line that closes it, and all of that line; in text, it ends where
        the comment does, or is no comment if nothing in the paragraph does.
        """
        for note in ('<!-- ![x](media/x.png) -->', '<!--\n\n![x](media/x.png)\n\n-->',
                     '<!-- never closed\n\n![x](media/x.png)', '<!-- old --> ![x](media/x.png)',
                     'Text <!-- ![x](media/x.png) --> after', 'Text\n<!-- a\n![x](media/x.png)',
                     'Text \\\\<!-- ![x](media/x.png) -->'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)
        for note in ('Text <!-- old --> ![x](media/x.png)', 'Text <!-- never closed\n\n![x](media/x.png)',
                     '`<!--` ![x](media/x.png)', '```\n<!--\n```\n![x](media/x.png)',
                     'Text \\<!-- ![x](media/x.png) -->', '<!-- a -->\n![x](media/x.png)',
                     'Text <!-- note ![x](media/x.png)\nmore', 'Text <!--> ![x](media/x.png) -->',
                     'Text <!---> ![x](media/x.png) -->'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))

    def test_a_picture_in_a_block_of_html(self):
        """Streamlit shows the block as the text it is, Markdown in it included."""
        for note in ('<div>\n![x](media/x.png)\n</div>', 'Text\n<search>\n![x](media/x.png)',
                     '<span>\n![x](media/x.png)', '</pre>\n![x](media/x.png)',
                     '<pre>\n\n![x](media/x.png)\n</pre>', '<!DOCTYPE x\n![x](media/x.png)\n>',
                     '> <div>\n> ![x](media/x.png)', '<DIV CLASS="a">\n![x](media/x.png)',
                     '<a href="x" title=\'y\' hidden/>\n![x](media/x.png)'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)
        # A blank line ends most of them; what closes the others, the line
        # it is on. A tag alone on its line, nor one Streamlit does not know
        # as one of a block, does not end a paragraph.
        for note in ('<div>\n\n![x](media/x.png)', '<details>\n<summary>S</summary>\n\n![x](media/x.png)',
                     '<pre>\na\n</pre>\n![x](media/x.png)', 'Text\n<span>\n![x](media/x.png)',
                     'Text\n<source>\n![x](media/x.png)', '> <div>\n![x](media/x.png)',
                     '<span> text\n![x](media/x.png)', '<a b=">\n![x](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))
        # A tag of a block ends a paragraph, closed in itself or not, and
        # "<pre" at the end of the line begins one; "</span >" is a tag
        # alone on its line, CDATA no declaration.
        for note in ('Text\n<hr/>\n![x](media/x.png)', '<pre\n![x](media/x.png)', '</span >\n![x](media/x.png)',
                     '<![CDATA[ a > b\n![x](media/x.png)\n]]>', '<?php a\n![x](media/x.png)\n?>'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)

    def test_html_and_addresses_in_angle_brackets_within_a_line(self):
        """
        Each is read before a code span that would begin in it: a backtick
        in it opens none. What is in it, Streamlit shows as text, or as the
        address it is.
        """
        for note in ('See <https://example.com/a`b> ![x](media/x.png) and `c',
                     'Text <span title="`"> ![x](media/x.png) </span> and a ` here',
                     'Mail <a`b@example.com> ![x](media/x.png) and `c',
                     'Text </span\t> ![x](media/x.png) `c', 'Text <?a`?> ![x](media/x.png) `c',
                     'Text <!X `> ![x](media/x.png) `c', 'Text <![CDATA[`]]> ![x](media/x.png) `c'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))
        for note in ('<https://example.com/![x](media/x.png)>', 'Text <span title="![x](media/x.png)">',
                     'Text <a\nhref="![x](media/x.png)">', 'Text <?a ![x](media/x.png) ?>'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)
        # Not without its end, escaped, or with what is not allowed in it.
        for note in ('Text <span title="`> ![x](media/x.png) `c', 'Text \\<b `> ![x](media/x.png) `c',
                     'Text <a b c=`> ![x](media/x.png) `c', 'Text <a:`b> ![x](media/x.png) `c'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)

    def test_indented_code(self):
        """Four spaces deep, not under text - in a paragraph, they are its."""
        for note in ('Text\n\n    ![x](media/x.png)', 'Text\n\n\t![x](media/x.png)',
                     '# Heading\n    ![x](media/x.png)', '> text\n>\n>     ![x](media/x.png)',
                     '  Text\n\n      ![x](media/x.png)'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)
        for note in ('Text\n    ![x](media/x.png)', '- a\n\n    ![x](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))

    def test_what_st_markdown_takes_off_first(self):
        """
        The indentation all lines share, and the blanks before the first:
        the note is read without them, as Streamlit draws it - and drawn
        without them, since the definitions on top would keep Streamlit
        from taking them off.
        """
        for note in ('    ![x](media/x.png)', '\t![x](media/x.png)', '    a\n\n    ![x](media/x.png)',
                     '    ![x](media/x.png)\nText', '\n\n      ![x](media/x.png)\n\n',
                     '        a\n\n            ![y](media/x.png)\n\n        ![x](media/x.png)'):
            with self.subTest(note=note):
                drawn = note_media.for_display(note, self.data_file, self.missing)
                self.assertTrue(drawn.startswith('[tc-picture-1]: data:'))
                self.assertEqual(inline(drawn), self.drawn(note, 'x'))

    def test_only_a_list_that_starts_at_one_interrupts_a_paragraph(self):
        self.assertLeftAlone('Total `x\n2. ![x](media/x.png) `')
        for note in ('Total `x\n1. ![x](media/x.png) `', '1. a `x\n2. ![x](media/x.png) `'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))

    def test_the_folder_s_name_percent_escaped(self):
        note = '![x](m%65dia/x.png)'
        self.assertIn('data:image/png', self.shown(note))

    def test_an_address_with_parentheses_in_pairs_or_after_a_backslash(self):
        """Markdown takes both, and backslashes and character references for what they stand for."""
        self.put('shot(1).png', PNG)
        self.put('x_y.png', PNG)
        for note in ('![p](media/shot(1).png)', '![p](media/shot\\(1\\).png)',
                     '![p](media/x\\_y.png)', '![p](media/x&#95;y.png)', '![p](media/x&lowbar;y.png "t")'):
            with self.subTest(note=note):
                self.assertTrue(self.shown(note).startswith('![p](data:image/png'), self.shown(note))
        # Not in pairs: the first closes the reference.
        self.assertEqual(self.shown('![p](media/shot(1.png)'), '![p](media/shot(1.png)')

    @unittest.skipIf(os.name == 'nt', 'Windows has no file names with ">" in them')
    def test_an_address_with_angle_brackets_in_it(self):
        """Markdown takes them in an address that does not begin with one: a picture put there by hand."""
        self.put('a>b.png', PNG)
        self.assertIn('data:image/png', self.shown('![p](media/a>b.png)'))
        self.assertEqual(self.shown('![p](media/a<gone>.png)'), '*media/a<gone>.png is not here*')

    def test_a_title_in_parentheses_with_one_in_it(self):
        """Markdown takes a "(" in it, only not a ")"."""
        drawn = note_media.for_display('![x](media/x.png (a(b))', self.data_file, self.missing)
        self.assertTrue(drawn.startswith('[tc-picture-1]: %s (a(b)\n' % self.png), drawn)

    def test_what_looks_like_a_picture_in_the_address_of_a_link(self):
        """The link takes it in: an address, text. In the link's text, a picture is one."""
        for note in ('[a](media/y.png![x](media/x.png))', '\\![s](media/x.png![x](media/x.png))',
                     '![[a](](media/x.png))'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)
        for note in ('[a ![x](media/x.png) b](c)', '[a](b) ![x](media/x.png)', '![a [b](c) d](media/x.png)',
                     '[a [b](c) ![x](media/x.png)](d)'):
            with self.subTest(note=note):
                alt = re.search(r'!\[((?:[^\[\]]|\[[^\]]*\])*)\]\(media/x\.png\)', note).group(1)
                self.assertEqual(self.shown(note), self.drawn(note, alt))

    def test_an_address_made_a_link_of_as_it_is_takes_in_a_picture_right_after_it(self):
        """
        GitHub's Markdown makes a link of "http://..." and "www..." as they
        are, up to the next space - or "<", or "]" before "(" or "[". But not
        after a "[" no "]" has come for yet, nor "www." after a letter, ":" or
        "-", say, nor with an "_" in the last parts of its domain.
        """
        for note in ('See http://example.com![x](media/x.png)', 'www.example.com![x](media/x.png)',
                     '(www.x![x](media/x.png)', 'https://x.com/a`b`![x](media/x.png)',
                     'HTTP://X.COM/![x](media/x.png) b', '[a] http://x.com![x](media/x.png)',
                     '[a](b) http://x.com![x](media/x.png)', '_www.x![x](media/x.png)'):
            with self.subTest(note=note):
                self.assertLeftAlone(note)
        for note in ('See http://example.com ![x](media/x.png)', 'awww.x![x](media/x.png)', ':www.x![x](media/x.png)',
                     '[a [b] http://x.com![x](media/x.png)', 'http://x_![x](media/x.png)', 'www.a.b_c![x](media/x.png)',
                     'http://-![x](media/x.png)', '<http://a>![x](media/x.png)', '`http://x.com`![x](media/x.png)',
                     'http://x.com](y)![x](media/x.png)', 'http://x.com][y![x](media/x.png)',
                     # The "`" it takes in begins no code.
                     'http://x.com`a ![x](media/x.png) `'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))

    def test_what_is_drawn_in_place_of_a_picture_lets_no_address_take_in_the_next(self):
        """
        It ends in "]" or "*", not ")" - after which "www." would begin a
        link. Its "w" goes as a character reference, which begins none.
        """
        drawn = note_media.for_display('![x](media/x.png)www.example.com![x](media/x.png)',
                                       self.data_file, self.missing)
        self.assertTrue(drawn.endswith('\n\n![x][tc-picture-1]&#119;ww.example.com![x][tc-picture-1]'), drawn)
        drawn = note_media.for_display('![x](media/gone.png)WWW.example.com![x](media/x.png)',
                                       self.data_file, self.missing)
        self.assertTrue(drawn.endswith('\n\n*media/gone.png is not here*&#87;WW.example.com![x][tc-picture-1]'), drawn)

    def test_what_is_drawn_in_place_of_a_picture_makes_no_definition_nor_table(self):
        """
        It has no space in it, nor the "|" its address or title may have had:
        the line it is on may become a link reference definition - shown as
        nothing - or a table's first row. A zero width space keeps either
        from it.
        """
        drawn = note_media.for_display('[a]: b![x](media/x.png "t")', self.data_file, self.missing)
        self.assertTrue(drawn.endswith('\n\n[a]\u200b: b![x][tc-picture-1]'), drawn)
        drawn = note_media.for_display('![x](media/x.png "a|b")\n| - |', self.data_file, self.missing)
        self.assertTrue(drawn.endswith('\n\n![x][tc-picture-1]\n\u200b| - |'), drawn)
        # Where it is one already, nothing changes.
        drawn = note_media.for_display('[a]: b\n![x](media/x.png "t")', self.data_file, self.missing)
        self.assertTrue(drawn.endswith('\n\n[a]: b\n![x][tc-picture-1]'), drawn)

    def test_a_numbered_item_that_ends_no_paragraph_ends_none_in_a_quote_either(self):
        """
        Nor after indented code: only one numbered 1 does. What follows its
        number is the paragraph's text, not code.
        """
        for note in ('Text\n> 2.     ![x](media/x.png)', 'Text\n\n    code\n2.      ![x](media/x.png)',
                     'Text\n2.      ![x](media/x.png)', 'Text\n- 2.     ![x](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))
        self.assertLeftAlone('Text\n\n> 2.     ![x](media/x.png)')

    def test_a_pipe_alone_begins_no_table(self):
        """What is indented by four under it goes on with the paragraph: not code after a table."""
        for note in ('|\n| - |\n    ![x](media/x.png)', 'a\n|\n| - |\n    ![x](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))
        self.assertLeftAlone('| |\n| - |\n    ![x](media/x.png)')

    def body(self, note):
        """What for_display() draws of the note, without the definitions at the top."""
        drawn = note_media.for_display(note, self.data_file, self.missing)
        return drawn.split('\n\n', 1)[1] if drawn.startswith('[tc-picture-') else drawn

    def test_a_line_a_paragraph_goes_on_with_lazily_may_begin_a_table(self):
        """If the line under it is in the quote or list item: GFM looks for that alone."""
        self.assertLeftAlone('> a\n![a|b](media/x.png)\n> |-|-|')
        self.assertLeftAlone('- a\n![a|b](media/x.png)\n  |-|-|')
        # The picture is in the table's first cell, and nothing keeps the
        # line under it from making it one.
        note = '> a\n![x](media/x.png)\n> | - |'
        self.assertEqual(self.shown(note), self.drawn(note, 'x'))
        self.assertLeftAlone('> x\na|b\n> -|-\n> ![a|b](media/x.png)')

    def test_a_backslash_before_a_backslash_leaves_a_pipe_parting_cells(self):
        self.assertLeftAlone('a\\\\|b\n-|-\n![x](media/x.png "a|b")')
        # Two cells, under them one: no table.
        note = '![s][d]\t\\\\|\t<http://x>\n| - |\n![a|b](media/x.png)x'
        self.assertEqual(self.shown(note), self.drawn(note, 'a|b'))

    def test_a_footnote_in_a_footnote_goes_on_with_the_outer_one_s_indentation(self):
        """As micromark reads it: four columns, not eight."""
        self.assertLeftAlone('[^1]: Note one.\n\n    [^2]: ```\n    ![x](media/x.png)\n    ```')
        self.assertLeftAlone('[^a]: [^b]: <pre>\n    ![x](media/x.png)')

    def test_a_footnote_s_label_has_no_space_even_after_a_backslash(self):
        """It is a link reference definition: what is indented under it is no code."""
        for note in ('[^a\\ b]: ```\n    ![x](media/x.png)', '[^\\ ]: ```\n    ![x](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))

    def test_many_definitions_before_a_line_of_equals_signs(self):
        """It underlines no heading, however many: the line under it goes on with the paragraph."""
        note = ''.join('[a%d]: b\n' % i for i in range(60)) + '===\n    ![x](media/x.png)'
        self.assertEqual(self.shown(note), self.drawn(note, 'x'))

    def test_a_list_item_after_one_deep_in_others_is_one(self):
        """Only the blocks a line is in count towards how deep one may begin."""
        self.assertLeftAlone('- ' * 62 + 'a\n-     ![x](media/x.png)')

    def test_a_heading_without_the_signs_that_close_it(self):
        for note in ('# ![x](media/x.png) #', '# ![x](media/x.png)#', '# ![x](media/x.png) \\#', '## ![x](media/x.png) ## b'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))

    def test_what_is_shown_in_place_of_a_picture_keeps_apart_from_the_text_around_it(self):
        """
        "**" and the "*" it begins with would make "***"; before a letter, the
        "*" it ends with ends nothing after a ".". Then the bold or the
        slanted text around it would be neither.
        """
        self.assertEqual(self.shown('**Before:**![image](media/gone.png)'), '**Before:**&#8203;*media/gone.png is not here*')
        self.assertEqual(self.shown('![a](media/gone.png)*b*'), '*media/gone.png is not here*&#8203;*b*')
        # A letter next to it: a zero width space between, as a character
        # reference, which Markdown reads as punctuation.
        self.assertEqual(self.shown('a![a](media/gone.png)を*b*'), 'a&#8203;*media/gone.png is not here*&#8203;を*b*')
        self.assertEqual(self.shown('![a](media/gone.png)www.example.com'),
                         '*media/gone.png is not here*&#119;ww.example.com')
        self.assertEqual(self.shown('a ![a](media/gone.png) b'), 'a *media/gone.png is not here* b')

    def test_an_address_with_parentheses_deep_in_others_or_spaces_of_other_kinds(self):
        """Markdown takes parentheses in pairs up to 32 deep, and only spaces, tabs and line endings end an address."""
        for note in ('[w]: https://en.wikipedia.org/wiki/A_(b_(c_(d)))\n![p](media/x.png)',
                     '[a]: http://e.com/a\u00a0b\n![p](media/x.png)', '[a]: http://e.com/a\u2003b\n![p](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'p'))
        self.assertLeftAlone('[l](a\u00a0b![x](media/x.png))')
        self.assertLeftAlone('[l](' + '(' * 32 + 'a' + ')' * 32 + '![x](media/x.png))')
        note = '[l](' + '(' * 33 + 'a' + ')' * 33 + '![x](media/x.png))'
        self.assertEqual(self.shown(note), self.drawn(note, 'x'))
        # A control character ends one, which is then none.
        self.assertLeftAlone('![x](media/x.png\x01) after')
        note = '[l](b\x01![x](media/x.png))'
        self.assertEqual(self.shown(note), self.drawn(note, 'x'))

    def test_a_backtick_or_a_less_than_sign_in_an_address_or_a_title_begins_nothing(self):
        """Markdown reads the address before anything that begins in it."""
        note = '![a](media/x.png "it`s") ![b](media/x.png) `x`'
        self.assertEqual(self.body(note), '![a][tc-picture-1] ![b][tc-picture-1] `x`')
        self.assertEqual(self.body('[doc](http://e.com "it`s") ![b](media/x.png) and `x`'),
                         '[doc](http://e.com "it`s") ![b][tc-picture-1] and `x`')
        self.assertLeftAlone('[a](u "`") `![q](media/x.png)`')
        self.assertEqual(self.body('![a](media/x.png "<!--") ![q](media/x.png) -->'),
                         '![a][tc-picture-1] ![q][tc-picture-1] -->')

    def test_a_tag_with_a_slash_in_a_value_without_quotes_is_text(self):
        """As micromark reads it: no HTML, but the text it looks like."""
        for note in ('<img src=media/y.png>\n![p](media/x.png)', '<a href=https://e.com/x>\n![p](media/x.png)\n</a>',
                     '<a href=/x>\n![p](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'p'))
        # The first character may be one, inline - and one before ">".
        self.assertLeftAlone('a <a href=/x title="![p](media/x.png)">')
        self.assertEqual(self.body('a <a href=x/>![p](media/x.png)'), 'a <a href=x/>![p][tc-picture-1]')
        self.assertLeftAlone('<a href=/>\n![p](media/x.png)')

    def test_what_is_drawn_in_place_of_a_picture_makes_nothing_around_it_take_it_in(self):
        """
        It has no space, quote, angle bracket nor line break: what it is in
        may become the address of a link, HTML or a definition, which it was
        not. A zero width space before its "(" or after its "<", the ":" of
        an address in angle brackets as a character reference, or a zero
        width space before its ":", keeps it from that.
        """
        self.assertEqual(self.body('[Figure](![p](media/x.png "t"))'), '[Figure]&#8203;(![p][tc-picture-1])')
        self.assertEqual(self.body('[a](x![p](media/x.png\n))'), '[a]&#8203;(x![p][tc-picture-1])')
        self.assertEqual(self.body('<span title="![p](media/x.png "t")">'), '<&#8203;span title="![p][tc-picture-1]">')
        self.assertEqual(self.body('<xy:z![p](media/x.png "t")>'), '<xy&#58;z![p][tc-picture-1]>')
        self.assertEqual(self.body('[r]:![q](media/x.png "t")x'), '[r]\u200b:![q][tc-picture-1]x')
        self.assertEqual(self.body('[r]:\n![q](media/x.png "t")x'), '[r]\u200b:\n![q][tc-picture-1]x')
        # Where it does not, nothing more changes.
        self.assertEqual(self.body('[a](b) ![p](media/x.png "t") <span>'), '[a](b) ![p][tc-picture-1] <span>')

    def test_an_e_mail_address_made_a_link_of_as_it_is_ends_where_its_domain_does(self):
        """It is read before an address beginning with "www." or "http": it may take that in."""
        for note in ('mail www.info@e.com![p](media/x.png)', 'www.e.com@b.c![p](media/x.png)',
                     'www.a.b@c.d.![p](media/x.png)', 'a@b.c_http://e.com![p](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'p'))
        # One whose domain ends in "-" is none.
        self.assertLeftAlone('a@b.c- www.e.com![p](media/x.png)')

    def test_where_an_address_made_a_link_of_as_it_is_begins_and_what_its_domain_is(self):
        """
        After "http://" a letter or digit; "www." after a space, but not one
        of another kind. The "."s and "_"s a domain ends with are not its,
        nor is an "_" in them one in its last two parts.
        """
        for note in ('http://-e.com![x](media/x.png)', 'http://.e.com![x](media/x.png)', 'http://_e.come.com![x](media/x.png)',
                     'a\u00a0www.e.com![x](media/x.png)', 'www.e.c_om_.![x](media/x.png)', 'www.e.com_![x](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))
        self.assertLeftAlone('http://e.com![x](media/x.png)')
        self.assertLeftAlone('www.e.com![x](media/x.png)')

    def test_html_a_picture_is_in_right_after_an_address_made_a_link_of_as_it_is(self):
        """
        One that ends at the "<" would take in a backslash before it. A zero
        width space after it keeps it from beginning anything - HTML, CDATA
        - and leaves an address in it the link it was. An address in angle
        brackets is kept by its ":" as a character reference, unless one
        made a link of as it is begins after the "<": then it is that one.
        """
        self.assertEqual(self.body('www.x<xy:z![p](media/x.png "t")>'), 'www.x<xy&#58;z![p][tc-picture-1]>')
        self.assertEqual(self.body('www.x<span title="![p](media/x.png "t")">'), 'www.x<&#8203;span title="![p][tc-picture-1]">')
        self.assertEqual(self.body('www.x.<span title="![p](media/x.png "t")">'), 'www.x.<&#8203;span title="![p][tc-picture-1]">')
        self.assertEqual(self.body('www.x<![CDATA[![p](media/x.png)]>x'), 'www.x<&#8203;![CDATA[![p][tc-picture-1]]>x')
        self.assertEqual(self.body('www.x<http://y[a](![p](media/x.png "t")>'), 'www.x<&#8203;http://y[a](![p][tc-picture-1]>')
        self.assertEqual(self.body('a@b.co<a title="![p](media/x.png "t")">'), 'a@b.co<&#8203;a title="![p][tc-picture-1]">')

    def test_an_address_in_angle_brackets_a_picture_is_in_and_one_made_a_link_of_as_it_is(self):
        """
        Markdown makes a link of the text after the "<" - "www." or, in the
        text of a link, "http" - as it reads it: the ":" as a character
        reference keeps it so. Where it makes a link of "http" as it is,
        that begins right after the "<", which a zero width space keeps.
        """
        self.assertEqual(self.body('<www.x.co:![p](media/x.png "t")>'), '<www.x.co&#58;![p][tc-picture-1]>')
        self.assertEqual(self.body('[x <http://x.co/![p](media/x.png "t")>'), '[x <http&#58;//x.co/![p][tc-picture-1]>')
        self.assertEqual(self.body('www.x<http://y[a](![p](media/x.png "t")>'), 'www.x<&#8203;http://y[a](![p][tc-picture-1]>')
        # One Markdown makes no link of as it reads it - but of the text it
        # has read.
        self.assertEqual(self.body('<http://.(![p](media/x.png "t")>'), '<http&#58;//.(![p][tc-picture-1]>')
        self.assertEqual(self.body('_<http://a.b_![p](media/x.png "t")>'), '_<http&#58;//a.b_![p][tc-picture-1]>')
        self.assertEqual(self.body('<http://-x.com/![p](media/x.png "t")>'), '<http&#58;//-x.com/![p][tc-picture-1]>')

    def test_a_line_under_one_a_picture_is_drawn_on_in_code_or_html(self):
        """
        Its cells as many as before: no table, and no backslash, which code
        and HTML would show. Nor one in what a message takes the place of.
        """
        self.assertEqual(self.body('a | ![p](media/x.png) `\n| - |\n`'), 'a | ![p][tc-picture-1] `\n| - |\n`')
        self.assertEqual(self.body('a | ![p](media/x.png) <!--\n| - |\n-->'), 'a | ![p][tc-picture-1] <!--\n| - |\n-->')
        self.assertEqual(self.body('![a](media/x.png) `\n-|-\n`'), '![a][tc-picture-1] `\n-|-\n`')
        self.assertEqual(self.shown('a ![x](media/gone.png) ![`\n-|-\n`](media/gone.png)'),
                         'a *media/gone.png is not here* *media/gone.png is not here*')
        # One that would make a table: a zero width space, as code shows a
        # backslash as it is.
        self.assertEqual(self.body('a ![x](media/x.png "|") `\n|-|\n`'), 'a ![x][tc-picture-1] `\n\u200b|-|\n`')
        self.assertEqual(self.body('[`]: `![x](media/x.png "t")'), '[`]\u200b: `![x][tc-picture-1]')
        # Lines a picture over them makes one of: what they were has no say.
        self.assertEqual(self.body('a ![x](media/x.png\n    "t") | b\n-|-'), 'a ![x][tc-picture-1] | b\n\u200b-|-')

    def test_a_table_on_the_first_line_of_a_footnote(self):
        """Its first cell begins the line the footnote's text begins on: backticks there would open a fence."""
        self.assertEqual(self.body('[^1]: ```a | ![x](media/x.png "`")\n    -|-'), '[^1]: \u200b```a | ![x][tc-picture-1]\n    -|-')

    def test_backticks_in_a_message_after_code_begun_before_it(self):
        """They are no backticks: code begun before the picture, which the picture did not end, they do not end either."""
        missing = note_media.escape('media/a``b.png')
        self.assertEqual(missing, 'media/a&#96;&#96;b\\.png')

    def test_a_link_in_the_text_of_a_missing_picture_over_lines(self):
        """A label with a backslash before a line break in it is one as well."""
        self.assertEqual(self.shown('[q ![[a\\\nb]](media/gone.png)](u)\n\n[a\\\nb]: /d'),
                         '[q *media/gone.png is not here*]&#8203;(u)\n\n[a\\\nb]: /d')

    def test_a_definition_whose_title_on_a_line_of_its_own_a_picture_is_in(self):
        """
        Markdown did not read that line as a title: the definition ends
        before it, and the mark the title begins with is text - kept so by
        a backslash. One after it is none, as before.
        """
        self.assertEqual(self.body('[a]: /u\n"![p](media/x.png "t")"\n\n[a]'), '[a]: /u\n\\"![p][tc-picture-1]"\n\n[a]')
        self.assertEqual(self.body("[a]:\n/u\n'![p](media/x.png 't')'\n[b]: /v"), "[a]:\n/u\n\\'![p][tc-picture-1]'\n[b]: /v")
        self.assertEqual(self.body('> [a]: /u\n> (![p](media/x.png "t"))'), '> [a]: /u\n> \\(![p][tc-picture-1])')
        # On the address's line, it was no definition at all.
        self.assertEqual(self.body('[a]: /u "![p](media/x.png "t")"'), '[a]\u200b: /u "![p][tc-picture-1]"')

    def test_a_link_in_the_text_of_a_picture_a_message_takes_the_place_of(self):
        """It kept a link around the picture from being one: one the message is in is not one either."""
        for note, drawn in (('[![[a](b)](media/gone.png)](u)', '[*media/gone.png is not here*]&#8203;(u)'),
                            ('[x ![[a](b)](media/gone.png)](u)', '[x *media/gone.png is not here*]&#8203;(u)'),
                            ('[![[a][r]](media/gone.png)][r]\n\n[r]: /v', '[*media/gone.png is not here*]&#8203;[r]\n\n[r]: /v'),
                            ('[[![[a](b)](media/gone.png)](u)](w)', '[[*media/gone.png is not here*]&#8203;(u)]&#8203;(w)'),
                            ('[![[a](b)](media/gone.png)](u) [c](d)', '[*media/gone.png is not here*]&#8203;(u) [c](d)'),
                            # A picture in its text makes no link of it.
                            ('[![![x](media/x.png)](media/gone.png)](u)', '[*media/gone.png is not here*](u)')):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), drawn)

    def test_a_line_of_backticks_that_a_picture_held_the_only_other_one_of(self):
        """
        It would begin a fenced code block once the picture is drawn - its
        title held the backtick - or a message takes its place: a zero width
        space before the backticks keeps it the text it was.
        """
        self.assertEqual(self.body('```a ![p](media/x.png "`")\nb'), '\u200b```a ![p][tc-picture-1]\nb')
        self.assertEqual(self.body('> x\n> ```a ![p](media/x.png "`")'), '> x\n> \u200b```a ![p][tc-picture-1]')
        # As it is, not as a character reference: in code the backticks
        # end, that would show.
        self.assertEqual(self.body('p ```a\n```![p](media/x.png "`")'), 'p ```a\n\u200b```![p][tc-picture-1]')
        # Each cell of a row, and pictures over lines, drawn as one.
        self.assertEqual(self.body('a | b\n-|-\n```a | ![p](media/x.png "`")'), 'a | b\n-|-\n\u200b```a | ![p][tc-picture-1]')
        self.assertEqual(self.body('```a ![p](media/x.png "`\n") ![q](media/x.png "`")'),
                         '\u200b```a ![p][tc-picture-1] ![q][tc-picture-1]')
        self.assertEqual(self.shown('x\n```![`](media/gone.png)\ny'), 'x\n\u200b```*media/gone.png is not here*\ny')
        # One that holds another backtick does not begin one.
        self.assertEqual(self.body('```a ![p](media/x.png "`") `'), '```a ![p][tc-picture-1] `')

    def test_addresses_made_links_of_as_they_are_with_marks_or_invisible_characters_in_them(self):
        """
        micromark takes all but spaces and punctuation into a domain - a
        soft hyphen, a combining mark, a character beyond the first 65536 -
        and reads text as JavaScript has it: such a character as two
        halves, neither punctuation nor a space.
        """
        # The "_" in the domain's last part: no link, and the picture after it one.
        for note in ('http://x.co\u200b_![x](media/x.png)', 'www.x.co\u0301_![x](media/x.png)', 'http://x.co\U0001F600_![x](media/x.png)'):
            with self.subTest(note=note):
                self.assertEqual(self.shown(note), self.drawn(note, 'x'))
        # A link that takes in what would be a picture.
        self.assertLeftAlone('http://\xad![x](media/x.png)')
        self.assertEqual(self.shown('![x](media/gone.png)http://\xad'), '*media/gone.png is not here*&#8203;http://\xad')
        self.assertEqual(self.shown('\U0001F600![x](media/gone.png)\U0001F600'),
                         '\U0001F600&#8203;*media/gone.png is not here*&#8203;\U0001F600')

    def test_a_note_that_has_the_labels_drawn_and_more(self):
        """Each one it has is passed over for the next."""
        drawn = self.shown('tc-picture- tc-picture2- TC-PICTURE3- ![a](media/x.png)')
        self.assertTrue(drawn.startswith('[tc-picture4-1]: data:image/png;base64,'), drawn)
        self.assertTrue(drawn.endswith('\n\ntc-picture- tc-picture2- TC-PICTURE3- ![a][tc-picture4-1]'), drawn)

    def test_links_and_html_a_picture_is_in_many_deep(self):
        """
        Each one around it is kept from holding it, however deep - and from
        holding it once one in it is kept from it: its "(" are as many.
        """
        picture = '![p](media/x.png "t")'
        self.assertEqual(self.body('[a](' * 12 + picture + ')' * 12), '[a]&#8203;(' * 12 + '![p][tc-picture-1]' + ')' * 12)
        self.assertEqual(self.body('<a b="' * 3 + picture + '">' * 3), '<a b="<a b="<&#8203;a b="![p][tc-picture-1]">">">')
        self.assertEqual(self.body('![s](media/x.png![s](media/x.png' + picture + '|).'),
                         '![s](media/x.png![s]&#8203;(media/x.png![p][tc-picture-1]|).')
        self.assertEqual(self.body('[a](<b <c d="' + picture + '">)'), '[a](<b <&#8203;c d="![p][tc-picture-1]">)')

    def test_html_in_the_text_of_a_picture_that_holds_another(self):
        """The text of one drawn by its label stays as it is: what is kept apart in it as well."""
        self.put('y.png', PNG)
        self.assertEqual(self.body("![<xy:z&#41;](media/x.png)!$![s](media/y.png 't')**[r]:-->"),
                         "![<xy&#58;z&#41;][tc-picture-1]!$![s][tc-picture-2]**[r]:-->")

    def test_an_e_mail_address_after_a_picture_keeps_its_first_letter(self):
        """It is a link from that letter on: no character reference keeps "www." from being one there."""
        self.assertEqual(self.body('![x](media/x.png)www.a@b.c'), '![x][tc-picture-1]www.a@b.c')
        self.assertEqual(self.shown('![x](media/gone.png)www.a@b.c'), '*media/gone.png is not here*&#8203;www.a@b.c')

    def test_notes_whose_reading_the_tests_left_open(self):
        """
        Each read otherwise by a change to the code that no other test
        noticed: tabs, footnotes, list items, HTML, tables, titles and the
        ends of HTML looked up - drawn as micromark reads them.
        """
        self.put('y.png', PNG)
        # A picture referred to by a definition of the note and as it is.
        drawn = self.body('[x]: media/x.png\n\n![s][x] ![s](media/x.png)')
        self.assertTrue(drawn.startswith('[x]: data:image/png;base64,'), drawn)
        self.assertTrue(drawn.endswith('\n\n![s][x] ![s][tc-picture-1]'), drawn)
        for note, drawn in (
            ('t ![s\n    # h](media/x.png)',
             't ![s\n    # h][tc-picture-1]'),
            ("![s](<media/x.png>)![s](media/x.pnga![![s](media/y.png 't')<xy:z![s](media/y.png (t)).-->![s](<media/x.png>)",
             '![s][tc-picture-1]![s](media/x.pnga![![s][tc-picture-2]<xy&#58;z![s][tc-picture-2].-->![s][tc-picture-1]'),
            ('e.com](media/x.png "|<!--\\!\t<!--![s](media/y.png\n"t")a@b.c](![s](<media/x.png>)www.',
             'e.com](media/x.png "|<!--\\!\t<!--![s][tc-picture-1]a@b.c](![s][tc-picture-2]&#119;ww.'),
            ('.](media/x.png "\\]![s](media/y.png \'t\')![s](media/y.png "t")![s](media/y.png\n"t")http://\t<!-->[<!--',
             '.](media/x.png "\\]![s][tc-picture-1]![s][tc-picture-1]![s][tc-picture-1]http://\t<!-->[<!--'),
            ('\\\\<http://a>![a](media/x.png)',
             '\\\\<http://a>![a][tc-picture-1]'),
            ('[a](u` ![p](media/x.png) `)',
             '[a](u` ![p](media/x.png) `)'),
            ('[a](b (c\\)) ![p](media/x.png))',
             '[a](b (c\\)) ![p][tc-picture-1])'),
            ('[^n]: `\n    ![s](media/x.png)\n\n1.\n\n</pre>',
             '[^n]: `\n    ![s][tc-picture-1]\n\n1.\n\n</pre>'),
            ('-\t```\n  ![s](media/x.png)',
             '-\t```\n  ![s][tc-picture-1]'),
            ('- \t<!-- ![s](media/x.png)\n![s](media/x.png)',
             '- \t<!-- ![s](media/x.png)\n![s][tc-picture-1]'),
            ('[^n]: ```\n  ![s](media/x.png)\n\nx[^n]',
             '[^n]: ```\n  ![s][tc-picture-1]\n\nx[^n]'),
            ('[^a]: - [^b]: ```\n      ![x](media/x.png)',
             '[^a]: - [^b]: ```\n      ![x][tc-picture-1]'),
            ('- t ![s](media/x.png\n\t1) a)',
             '- t ![s](media/x.png\n\t1) a)'),
            ('- a\n</span>\n![s](media/x.png)',
             '- a\n</span>\n![s][tc-picture-1]'),
            ('> a\n<span>\n![s](media/x.png)',
             '> a\n<span>\n![s][tc-picture-1]'),
            ('-   a\n\n       ![s](media/x.png)',
             '-   a\n\n       ![s][tc-picture-1]'),
            ('-     ``` py\n      ![s](media/x.png)\n  ```\n![s](media/x.png)',
             '-     ``` py\n      ![s](media/x.png)\n  ```\n![s][tc-picture-1]'),
            ('![s](media/x.png "a|b")\n- | -',
             '![s][tc-picture-1]\n- | -'),
            ('![s](media/x.png<span>|---|1) \n  |---|',
             '*media/x.png<span>|---|1 is not here* \n  |---|'),
            ('!1. \\!b c![x](media/gone.png)a@b.c-->1) ',
             '!1. \\!b c&#8203;*media/gone.png is not here*&#97;@b.c-->1)'),
            ('## [r]: ![shttp://x.com---:-](media/x.png)[^n]: ',
             '## [r]: ![shttp://x.com---:-][tc-picture-1][^n]:'),
            ("01. <a href=x/y>\n\n- - ~~~![s](media/x.png) 2) \n](!-->](media/x.png)![s](media/y.png 't')",
             '01. <a href=x/y>\n\n- - ~~~![s](media/x.png) 2) \n](!-->](media/x.png)![s][tc-picture-1]'),
            ('<span title="b:-](media/x.png)\n 1. \t![s](media/x.png)1. > ',
             '<span title="b:-](media/x.png)\n 1. \t![s](media/x.png)1. >'),
            ("<span>**![x](media/gone.png)&#41;| |![s](media/x.png)[a]: b![s](media/y.png 't')",
             '<span>**&#8203;*media/gone.png is not here*&#41;| |![s][tc-picture-1][a]: b![s][tc-picture-2]'),
            ('> \t\n    >![s](media/x.png)[a]: b>"t"',
             '> \t\n    >![s](media/x.png)[a]: b>"t"'),
            ('[^n]: ![s\n\t![x](media/gone.png)__\n[^n]: $:-[^n]: )~~~',
             '[^n]: ![s\n\t*media/gone.png is not here*__\n[^n]: $:-[^n]: )~~~'),
            ('[^n]:2. \t\\]\\]</pre>![s](media/y.png \'t\')](media/x.png "1) ![s](media/x.png) [^1]',
             '[^n]:2. \t\\]\\]</pre>![s](media/y.png \'t\')](media/x.png "1) ![s](media/x.png) [^1]'),
            ('](y)]01. <http://a>| www.![s](media/y.png "t")\n\n  ',
             '](y)]01. <http://a>| www.![s](media/y.png "t")'),
            ('b c1. ?>:(www.*_-|-```\\!![s](media/y.png (t))',
             'b c1. ?>:(www.*_-|-```\\!![s](media/y.png (t))'),
            ('|a\n\twww.~- - [x]: y[^n]: ![s](media/y.png\n"t")> - \n:-',
             '|a\n\twww.~- - [x]: y[^n]: ![s](media/y.png\n"t")> - \n:-'),
        ):
            with self.subTest(note=note):
                self.assertEqual(self.body(note), drawn)

    def test_the_line_under_one_a_picture_over_lines_ends_on(self):
        """The picture drawn by its label is on its first line, with all that came after it: so is the line under it."""
        self.assertEqual(self.body('a|b ![x](media/x.png\n"t")\n-|-'), 'a|b ![x][tc-picture-1]\n\u200b-|-')

    def test_a_line_under_with_spaces_after_it(self):
        """The zero width space goes before its first mark: not as far in as it has spaces after it."""
        self.assertEqual(self.body('![x](media/x.png "|")\n| - |  \nx'), '![x][tc-picture-1]\n\u200b| - |  \nx')

    def test_a_picture_in_the_paragraph_after_a_definition_of_it(self):
        drawn = self.body('[d]: media/x.png\n![x](media/x.png)')
        self.assertTrue(drawn.startswith('[d]: data:image/png;base64,'), drawn)
        self.assertTrue(drawn.endswith('\n![x][tc-picture-1]'), drawn)

    @unittest.skipIf(os.name == 'nt', 'Windows allows no "|" in a file name')
    def test_a_definition_whose_address_has_a_pipe(self):
        """Its data have none: the line under it would make a table of the definition."""
        self.put('a|b.png', PNG)
        drawn = self.body("[e]: c\n[d]: media/a|b.png 'x|y'\n--|--\n\n![d]")
        self.assertTrue(drawn.endswith("'x|y'\n\u200b--|--\n\n![d]"), drawn)

    def test_the_message_the_app_shows_in_place_of_a_picture_and_the_text_around_it(self):
        """
        Emphasis, as the app's message is, keeps apart from the text around
        it: from a second message, from emphasis it is in - after a letter
        or a mark - and from what follows it, an address made a link of as
        it is among it, which begins as it began after the picture.
        """
        def message(name):
            return '*The picture media/%s\\.png is not on this computer.*' % name
        for note, drawn in (
                ('![a](media/a.png)![b](media/b.png)', message('a') + '&#8203;' + message('b')),
                ('*Screenshot![x](media/m.png) of the dialog*', '*Screenshot&#8203;' + message('m') + ' of the dialog*'),
                ('*_![x](media/m.png)*', '*_&#8203;' + message('m') + '&#8203;*'),
                ('![x](media/m.png)a_b_ c', message('m') + '&#8203;a_b_ c'),
                ('**a![x](media/m.png)a**q', '**a&#8203;' + message('m') + '&#8203;a**q'),
                ('![x](media/m.png)http://localhost:8501', message('m') + '&#8203;http://localhost:8501'),
                ('![x](media/m.png)\u200bok', message('m') + '&#8203;\u200bok'),
                ('![x](media/m.png)\xadok', message('m') + '&#8203;\xadok'),
                # After a "[" that is open, Markdown makes a link of the
                # address only in the text it has read.
                ('[![x](media/m.png)a@b.co', '[' + message('m') + '&#97;@b.co'),
                ('![x](media/m.png)_a@b.co', message('m') + '_a@b.co'),
                ('x*_![x](media/m.png)https://x.co_*y', 'x*_&#8203;' + message('m') + '&#104;ttps://x.co_*y')):
            with self.subTest(note=note):
                shown = note_media.for_display(
                    note, self.data_file, lambda address: '*The picture %s is not on this computer.*' % note_media.escape(address))
                self.assertEqual(shown, drawn)

    def test_what_is_shown_in_place_of_a_picture_right_after_a_mark(self):
        self.assertEqual(self.shown('*![a](media/gone.png)'), '*&#8203;*media/gone.png is not here*')
        # Slanted with "_", which after a letter would begin nothing.
        drawn = note_media.for_display('a![x](media/gone.png)b', self.data_file, lambda address: '_%s_' % address)
        self.assertEqual(drawn, 'a&#8203;_media/gone.png_&#8203;b')

    def test_a_note_of_too_many_lines_is_drawn_as_it_is(self):
        with mock.patch.object(note_media, '_LONGEST', 3):
            self.assertLeftAlone('a\nb\nc\n![x](media/x.png)')
            note = 'a\nb\n![x](media/x.png)'
            self.assertEqual(self.shown(note), self.drawn(note, 'x'))

    def test_brackets_deep_in_others_in_the_text_of_a_picture_or_a_link(self):
        self.assertEqual(self.body('![Diagram [v2 [draft [old]]]](media/x.png)'), '![Diagram [v2 [draft [old]]]][tc-picture-1]')
        self.assertEqual(self.body('![' + '[' * 40 + 'a' + ']' * 40 + '](media/x.png)'),
                         '![' + '[' * 40 + 'a' + ']' * 40 + '][tc-picture-1]')
        self.assertLeftAlone('[x [y [z [w]]]](![a](media/x.png))')

    def test_a_picture_in_the_text_of_another_is_drawn_with_it(self):
        """Markdown shows it as text: only the outer one is a picture."""
        self.assertEqual(self.body('![a ![b](media/x.png) c](media/x.png)'), '![a ![b](media/x.png) c][tc-picture-1]')
        # In that of a link, which is not one, it is a picture.
        note = '[a [b](c) d](![s](media/x.png))'
        self.assertEqual(self.shown(note), self.drawn(note, 's'))

    def test_a_name_no_file_can_have(self):
        """Half a character, as a note's JSON may have it: "\\ud800". The picture is not on this computer."""
        self.assertEqual(self.shown('![x](media/a\ud800.png)'), '*media/a\ud800.png is not here*')

    def test_a_byte_order_mark_the_note_begins_with(self):
        """
        Markdown takes no notice of it at the beginning: it goes before the
        definitions, and keeps st.markdown() from taking the indentation
        after it off - code would be a paragraph.
        """
        for note in ('\ufeff# Title\n\n![x](media/x.png)', '\ufeff- item\n\n![x](media/x.png)', '\ufeff![x](media/x.png)'):
            with self.subTest(note=note):
                drawn = note_media.for_display(note, self.data_file, self.missing)
                self.assertTrue(drawn.startswith('\ufeff[tc-picture-1]: '), drawn)
                self.assertEqual(inline(drawn[1:]), self.drawn(note[1:], 'x'))
        for note in ('\ufeff    code ![x](media/x.png)', '\ufeff    a\n![x](media/gone.png)', '\ufeff\ufeffmedia'):
            with self.subTest(note=note):
                drawn = note_media.for_display(note, self.data_file, self.missing)
                self.assertTrue(drawn.startswith(note[:5]), drawn)
                self.assertEqual(clean(drawn), drawn)


class TestEscaping(unittest.TestCase):

    # "$" for Streamlit's formulas, "&" for "&amp;".
    MARKERS = '\\`*_{}[]()#+-.!|<>~$&'

    def test_every_markdown_marker_is_backslashed(self):
        """A backtick as a character reference: in code begun before it, a backslash would not keep it from ending it."""
        def escaped(marker):
            return '&#96;' if marker == '`' else '\\' + marker
        for marker in self.MARKERS:
            with self.subTest(marker=marker):
                self.assertEqual(note_media.escape(marker), escaped(marker))
        self.assertEqual(note_media.escape(self.MARKERS), ''.join(escaped(marker) for marker in self.MARKERS))

    def test_and_nothing_else(self):
        for text in ('image 20261217 a1b2c3', 'Straße příliš', 'x/y%20z'):
            with self.subTest(text=text):
                self.assertEqual(note_media.escape(text), text)


class TestMovingWithTheDataFile(_Scratch):

    def setUp(self):
        super().setUp()
        self.old = os.path.join(self.scratch, 'old')
        self.new = os.path.join(self.scratch, 'new')
        os.makedirs(self.old)
        os.makedirs(self.new)
        self.old_media = os.path.join(self.old, 'media')
        self.new_media = os.path.join(self.new, 'media')

    def move(self, new_directory=None):
        return note_media.move_beside(os.path.join(self.old, 'data.json'),
                                      os.path.join(new_directory or self.new, 'data.json'))

    def test_without_pictures_nothing_is_done(self):
        self.assertEqual(self.move(), [])
        self.assertEqual(os.listdir(self.new), [])

    def test_within_the_same_directory_nothing_is_done(self):
        self.put('x.png', PNG, folder=self.old_media)
        for other in (os.path.join(self.old, 'other.json'), os.path.join(self.old, '.', 'data.json')):
            with self.subTest(other=other):
                self.assertEqual(note_media.move_beside(os.path.join(self.old, 'data.json'), other), [])
                self.assertEqual(self.read(os.path.join(self.old_media, 'x.png')), PNG)

    # Compared by their paths only, the same folder reached by another path -
    # a symbolic link, or other capitals where the file system ignores them,
    # as macOS and Windows do by default - was taken for a different one:
    # every picture was found "already there" with the same content, removed
    # as a copy of itself, and the folder deleted. All pictures were lost.
    def test_the_same_directory_by_another_path_loses_no_picture(self):
        others = []
        link = os.path.join(self.scratch, 'link')
        try:
            os.symlink(self.old, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            pass
        else:
            others.append(link)
        if os.path.isdir(os.path.join(self.scratch, 'OLD')):
            others.append(os.path.join(self.scratch, 'OLD'))
        if not others:
            self.skipTest('neither a symbolic link nor a file system that ignores capitals')
        for other in others:
            with self.subTest(other=other):
                self.put('x.png', PNG, folder=self.old_media)
                self.move(other)
                self.assertTrue(os.path.isfile(os.path.join(self.old_media, 'x.png')))
                self.assertEqual(self.read(os.path.join(self.old_media, 'x.png')), PNG)

    def test_to_a_directory_without_a_folder_the_whole_folder_moves(self):
        self.put('x.png', PNG, folder=self.old_media)
        self.put(os.path.join('sub', 'y.gif'), GIF, folder=self.old_media)
        self.assertEqual(self.move(), [])
        self.assertFalse(os.path.exists(self.old_media))
        self.assertEqual(self.read(os.path.join(self.new_media, 'x.png')), PNG)
        self.assertEqual(self.read(os.path.join(self.new_media, 'sub', 'y.gif')), GIF)

    def test_into_a_folder_already_there_the_pictures_are_added(self):
        self.put('there.gif', GIF, folder=self.new_media)
        self.put('x.png', PNG, folder=self.old_media)
        self.put('y.jpg', JPEG, folder=self.old_media)
        self.assertEqual(self.move(), [])
        self.assertEqual(sorted(os.listdir(self.new_media)), ['there.gif', 'x.png', 'y.jpg'])
        self.assertEqual(self.read(os.path.join(self.new_media, 'x.png')), PNG)
        self.assertEqual(self.read(os.path.join(self.new_media, 'there.gif')), GIF)
        self.assertFalse(os.path.exists(self.old_media))

    def test_a_picture_there_already_is_not_kept_twice(self):
        self.put('x.png', PNG, folder=self.new_media)
        self.put('x.png', PNG, folder=self.old_media)
        self.assertEqual(self.move(), [])
        self.assertEqual(self.read(os.path.join(self.new_media, 'x.png')), PNG)
        self.assertFalse(os.path.exists(self.old_media))

    def test_a_copy_is_closed_before_it_is_removed(self):
        """Windows removes no file that is open: the copy here was still open when it was removed."""
        self.put('x.png', PNG, folder=self.new_media)
        self.put('x.png', PNG, folder=self.old_media)
        handles = []
        real_open, real_remove = open, os.remove

        def opening(*args, **kwargs):
            handles.append(real_open(*args, **kwargs))
            return handles[-1]

        def removing(path):
            still_open = [handle.name for handle in handles if not handle.closed
                          and os.path.abspath(handle.name) == os.path.abspath(path)]
            self.assertEqual(still_open, [])
            real_remove(path)
        with mock.patch('tt.note_media.open', opening, create=True), mock.patch.object(note_media.os, 'remove', removing):
            self.assertEqual(self.move(), [])
        self.assertFalse(os.path.exists(self.old_media))

    def test_a_picture_that_could_not_be_moved_is_named(self):
        """Windows copies a file with an error that names none: the picture is named all the same."""
        self.put('x.png', PNG, folder=self.new_media)
        self.put('y.png', PNG, folder=self.old_media)
        unnamed = OSError(errno.ENOENT, 'The system cannot find the path specified')
        with mock.patch.object(note_media.shutil, 'move', side_effect=unnamed):
            with self.assertRaises(OSError) as caught:
                self.move()
        said = note_media.error_text(caught.exception)
        self.assertIn(os.path.join(self.old_media, 'y.png'), said)
        self.assertIn(os.path.join(self.new_media, 'y.png'), said)
        self.assertEqual(self.read(os.path.join(self.old_media, 'y.png')), PNG)

    def test_an_error_is_said_with_its_paths_as_they_are(self):
        """Python quotes them as in code: on Windows, with every backslash doubled."""
        error = OSError(errno.ENOENT, 'Not found')
        error.filename, error.filename2 = 'C:\\a\\x.png', 'D:\\b\\x.png'
        self.assertEqual(note_media.error_text(error), 'Not found: C:\\a\\x.png -> D:\\b\\x.png')
        error = OSError(errno.ENOENT, 'Not found', b'a/x.png')
        self.assertEqual(note_media.error_text(error), 'Not found: a/x.png')
        self.assertEqual(note_media.error_text(OSError('the volume went away')), 'the volume went away')
        self.assertEqual(note_media.error_text(OSError(errno.ENOSPC, 'No space left')), '[Errno 28] No space left')

    def test_a_different_picture_under_the_same_name_is_left_on_both_sides(self):
        self.put('x.png', PNG + b'another', folder=self.new_media)
        self.put('x.png', PNG, folder=self.old_media)
        self.put('y.png', PNG, folder=self.old_media)
        self.assertEqual(self.move(), ['x.png'])
        self.assertEqual(self.read(os.path.join(self.old_media, 'x.png')), PNG)
        self.assertEqual(self.read(os.path.join(self.new_media, 'x.png')), PNG + b'another')
        self.assertEqual(os.listdir(self.old_media), ['x.png'])
        self.assertEqual(self.read(os.path.join(self.new_media, 'y.png')), PNG)

    def test_a_folder_inside_goes_along_unless_the_new_one_has_one_of_its_name(self):
        """
        The editor makes no folders in it; one put there by hand is moved like
        a picture - and, where its name is taken, left and named like one.
        """
        self.put('there.gif', GIF, folder=self.new_media)
        self.put(os.path.join('sub', 'y.png'), PNG, folder=self.old_media)
        self.put(os.path.join('kept', 'z.png'), PNG, folder=self.old_media)
        self.put(os.path.join('kept', 'w.png'), GIF, folder=self.new_media)
        self.put('x.png', PNG, folder=self.old_media)
        self.put('a.png', PNG + b'old', folder=self.old_media)
        self.put('a.png', PNG + b'new', folder=self.new_media)
        self.assertEqual(self.move(), ['a.png', 'kept'])
        self.assertEqual(sorted(os.listdir(self.old_media)), ['a.png', 'kept'])
        self.assertEqual(self.read(os.path.join(self.new_media, 'sub', 'y.png')), PNG)
        self.assertEqual(self.read(os.path.join(self.old_media, 'kept', 'z.png')), PNG)
        self.assertEqual(self.read(os.path.join(self.new_media, 'x.png')), PNG)

    def test_what_the_system_put_there_goes_along_and_is_never_named(self):
        """
        Finder leaves a .DS_Store in a folder it has shown: the move would be
        reported as having left a "picture" behind, and the old folder stay.
        """
        system = ('.DS_Store', '._x.png', 'Thumbs.db', 'desktop.ini')
        for name in system:
            self.put(name, b'old ' + name.encode(), folder=self.old_media)
        for name in system[:3]:
            self.put(name, b'new ' + name.encode(), folder=self.new_media)
        self.put('x.png', PNG, folder=self.old_media)
        self.assertEqual(self.move(), [])
        self.assertFalse(os.path.exists(self.old_media))
        for name in system[:3]:
            self.assertEqual(self.read(os.path.join(self.new_media, name)), b'new ' + name.encode())
        self.assertEqual(self.read(os.path.join(self.new_media, 'desktop.ini')), b'old desktop.ini')
        self.assertEqual(self.read(os.path.join(self.new_media, 'x.png')), PNG)
        # Windows writes them in any capitals.
        for name in ('THUMBS.DB', 'Desktop.INI', '.ds_store'):
            self.assertTrue(note_media._SYSTEM.match(name), name)
        for name in ('Thumbs.db.png', 'x.DS_Store', '_x.png', 'desktop.ini\n'):
            self.assertFalse(note_media._SYSTEM.match(name), name)

    def test_a_picture_whose_name_merely_looks_like_one_of_the_system_s_is_still_compared(self):
        self.put('Thumbs.db.png', PNG + b'old', folder=self.old_media)
        self.put('Thumbs.db.png', PNG + b'new', folder=self.new_media)
        self.assertEqual(self.move(), ['Thumbs.db.png'])

    def test_a_folder_with_the_name_of_one_of_the_system_s_files_is_left_like_any_folder(self):
        os.makedirs(os.path.join(self.old_media, '.DS_Store'))
        self.put('.DS_Store', b'new', folder=self.new_media)
        self.put('x.png', PNG, folder=self.old_media)
        self.assertEqual(self.move(), ['.DS_Store'])
        self.assertTrue(os.path.isdir(os.path.join(self.old_media, '.DS_Store')))
        self.assertEqual(self.read(os.path.join(self.new_media, 'x.png')), PNG)

    def test_a_picture_there_that_cannot_be_read_is_not_taken_for_the_same_one(self):
        """Taken for the same, the one here would be removed as a copy - and it may be the only one."""
        there = self.put('x.png', PNG[:-1] + b'\xff', folder=self.new_media)
        self.put('x.png', PNG, folder=self.old_media)
        os.chmod(there, 0)
        self.addCleanup(os.chmod, there, 0o644)
        if os.access(there, os.R_OK):
            self.skipTest('this user may read a file nobody may read')
        self.assertEqual(self.move(), ['x.png'])
        self.assertEqual(self.read(os.path.join(self.old_media, 'x.png')), PNG)

    def test_a_link_in_the_new_folder_that_leads_nowhere(self):
        """A picture takes its place; a folder, which cannot, is left and named like one whose name is taken."""
        self.put('x.png', PNG, folder=self.old_media)
        self.put(os.path.join('sub', 'y.png'), PNG, folder=self.old_media)
        os.makedirs(self.new_media)
        try:
            os.symlink(os.path.join(self.scratch, 'gone.png'), os.path.join(self.new_media, 'x.png'))
            os.symlink(os.path.join(self.scratch, 'gone'), os.path.join(self.new_media, 'sub'),
                       target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('no symbolic links here')
        self.assertEqual(self.move(), ['sub'])
        self.assertEqual(self.read(os.path.join(self.new_media, 'x.png')), PNG)
        self.assertEqual(self.read(os.path.join(self.old_media, 'sub', 'y.png')), PNG)

    def test_the_pictures_left_behind_are_named_in_order(self):
        """In the order of their names, whatever order the file system lists them in."""
        for name in ('b.png', 'a.png', 'c.png'):
            self.put(name, PNG + b'old', folder=self.old_media)
            self.put(name, PNG + b'new', folder=self.new_media)
        real_listdir = os.listdir
        with mock.patch('os.listdir', lambda path: sorted(real_listdir(path), reverse=True)):
            self.assertEqual(self.move(), ['a.png', 'b.png', 'c.png'])

    def test_an_old_folder_that_cannot_be_removed_does_not_make_the_move_fail(self):
        """Every picture went: the empty folder left over is no reason to say otherwise."""
        self.put('there.gif', GIF, folder=self.new_media)
        self.put('x.png', PNG, folder=self.old_media)
        os.chmod(self.old, 0o555)
        self.addCleanup(os.chmod, self.old, 0o755)
        if os.access(self.old, os.W_OK):
            self.skipTest('this user may change a directory nobody may change')
        self.assertEqual(self.move(), [])
        self.assertEqual(self.read(os.path.join(self.new_media, 'x.png')), PNG)
        self.assertEqual(os.listdir(self.old_media), [])


if __name__ == '__main__':
    unittest.main()
