"""
Pictures in the notes (issue #683).

A picture pasted into the notes field - from the clipboard, or dropped onto
it - goes where GitHub puts one pasted into an issue: into a file of its own,
with a reference to it typed into the text at the caret,
``![image](media/image-20261217-143005-a1b2c3.png)``. The file is kept in a
folder named ``media`` beside data.json, the way the spell check keeps its
words there (tt/known_words.py), so the reference is relative to the data
file and stays right wherever the two are moved together.

The note itself stays text. That is what the sync carries, what an MCP
client and the REST and SOAP servers are handed, and what a data: address
the size of a screenshot would make unusable for all of them - the sync
refuses an operation of more than a megabyte, and a note would be sent
whole again with every change to it.

WHY THE NAME COMES FROM THE PAGE
--------------------------------
The reference is in the note the moment the picture is pasted, as on GitHub,
and is typed there by the editor's script (tt/markdown_editor.py) - so the
name is chosen on the page, before Python has seen a byte of the picture,
and handed over with it. Python takes nothing on trust from that: the name
must be one the script would have made up, a plain file name with the
extension of a picture, and the bytes must be a picture of a kind taken.
Not necessarily the kind the extension names: the script takes that from
the type the browser gives the file, which comes from the file's own name,
and a JPEG saved as .png is still a JPEG. It is shown as what it is.

WHAT IS TAKEN
-------------
PNG, JPEG, GIF and WebP - what every browser shows, and what the window of
the desktop app gets from the clipboard: WebKit hands over a Mac's
screenshots, which are TIFF on the pasteboard, as PNG, and Chromium every
pasted picture. Up to MAX_BYTES each, which is GitHub's limit for a picture.
Not SVG: it can carry script.

HOW THE PREVIEW SHOWS IT
------------------------
The page cannot load ``media/...``: the address is relative to the page,
which Streamlit serves, and Streamlit knows nothing of the folder. So what
the Preview tab is given has the picture itself, as a data: address - only
there; the note keeps its reference. The address goes into a link reference
definition at the top, which Markdown shows nothing of, and the reference
becomes one to it: ``![shot](media/x.png)`` is drawn as
``![shot][tc-picture-1]``, below ``[tc-picture-1]: data:image/png;...``.

Not where Streamlit shows the reference as the text it is - in code, in an
HTML comment or block - where it stays as typed. Which that is, is read the
way Streamlit's Markdown reads it - GitHub's, which CommonMark is the core
of: the blocks as CommonMark's reference reader finds them (_Reader), with
what GitHub's reader, micromark, does otherwise; in the text, code spans,
HTML, links and the addresses GitHub makes links of as they are. The cases
were checked against what micromark makes of them, and against what
Streamlit 1.55 and 1.68 draw. Not formulas: Streamlit 1.55 reads text
between two dollar signs as one, 1.68 does not. Nor a note of more than
_LONGEST lines, drawn as it is, nor blocks in more than _DEEPEST others,
read as text. Where the preview is wrong in this way, what shows is the
short label - not megabytes of base64 as text, which a data: address in
place of the reference would be.

What is drawn in place of a reference is read otherwise than the reference
in one way or another: it ends in "]", not ")", and has no space in it, no
quote, angle bracket or line break, nor the "|" an address may have. Where
that would change what Markdown makes of what is around it - a table, a
link, HTML or a definition that takes it in - a zero width space, a
character reference or a backslash keeps it as it was: the text is read once
more as drawn to find out (_kept_apart()). So does what is shown in place
of a picture not shown, which may be slanted text, from the bold or slanted
text next to it.

A picture that is not on this machine, as on a second computer the note was
synced to, is said to be missing instead of drawn as a broken image.

WHAT IS NOT DONE HERE
---------------------
The sync carries no files. A picture stays on the machine it was pasted on,
and the preview on another one says it is not there.

Nothing removes a picture no note refers to any more - one pasted into a
task that was then not saved, or whose task was deleted. GitHub keeps those
as well. They are in the folder, for anyone who wants to clear it out.
"""

import base64
import binascii
import bisect
import collections
import html
import itertools
import os
import re
import shutil
import stat
import textwrap
import threading
import unicodedata
import urllib.parse

# The folder beside data.json, and the start of every reference to a picture.
FOLDER = 'media'

# The kinds of picture taken, by the type a browser gives a file, and the
# extension a picture of that kind is stored under.
EXTENSIONS = {
    'image/png': 'png',
    'image/jpeg': 'jpg',
    'image/gif': 'gif',
    'image/webp': 'webp',
}

# The type a picture is shown as, by its extension. "jpeg" as well as "jpg":
# a picture put into the folder by hand may have either.
_TYPES = {'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg',
          'gif': 'image/gif', 'webp': 'image/webp'}

# The most a picture may have, as GitHub allows for one.
MAX_BYTES = 10 * 1024 * 1024

# A name the editor's script makes up, or anyone could type: letters, digits,
# hyphens and underscores, then the extension. No dot but that one, so
# nothing hidden and nothing that is not a picture.
_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,119}\.(png|jpg|jpeg|gif|webp)\Z')

# A name Windows takes for a device, whatever follows its first dot:
# "CON.png" is the console, "COM1.png" a serial port.
_DEVICE = re.compile(r'(?i)(?:con|prn|aux|nul|conin\$|conout\$|com[0-9\u00b9\u00b2\u00b3]'
                     r'|lpt[0-9\u00b9\u00b2\u00b3])[ ]*(?:\..*)?\Z', re.DOTALL)


class PictureNotStored(Exception):
    """A picture handed over that could not be stored, and why: the subclass."""

    def __init__(self, name, detail=''):
        super().__init__(name if not detail else '%s: %s' % (name, detail))
        self.name = name


class BadName(PictureNotStored):
    """The name is not one a picture can be stored under."""


class NotAPicture(PictureNotStored):
    """The bytes are not a picture of a kind that is taken, or not the kind the name says."""


class TooLarge(PictureNotStored):
    """The picture has more than MAX_BYTES."""


class NameTaken(PictureNotStored):
    """A different picture is stored under the name already."""


def folder_beside(data_file):
    """
    Where the pictures of a data file are kept: in a folder named ``media``
    in the same directory.

    :param data_file: The path of data.json, as the tracker has it.
    :return: The path of the folder, which need not exist yet.
    """
    return os.path.join(os.path.dirname(os.path.abspath(data_file)), FOLDER)


def kind_of(data):
    """
    What kind of picture the bytes are, by how they begin - the type a
    browser gives a file comes from its extension, which says nothing about
    what is in it.

    :param data: The bytes.
    :return: The extension it is stored under ("png", "jpg", "gif", "webp"),
        or None for anything else.
    """
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'gif'
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp'
    return None


def is_name(name):
    """Whether a picture can be stored under the name: see _NAME."""
    return isinstance(name, str) and _NAME.match(name) is not None and not _DEVICE.match(name)


def decode(text, name=''):
    """
    The bytes of a picture handed over from the page, where they are base64 -
    the page can only hand Python text.

    :param text: The base64, without the "data:...;base64," a browser puts in
        front of it.
    :param name: The picture's name, for the error.
    :raises NotAPicture: The text is not base64.
    """
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as error:
        raise NotAPicture(name, str(error)) from None


def store(data_file, name, data):
    """
    Writes a picture into the folder beside the data file, making the folder
    if it is not there yet.

    Handed over twice - the page sends again what it has not seen stored, in
    case a redraw lost it - it is there already, and that is taken as done.
    A different picture under the same name is never written over.

    :param data_file: The path of data.json.
    :param name: The file name, as the note refers to it.
    :param data: The picture's bytes.
    :return: The path of the stored file.
    :raises BadName: The name is not one a picture can have.
    :raises TooLarge: More than MAX_BYTES.
    :raises NotAPicture: Not a PNG, JPEG, GIF or WebP.
    :raises NameTaken: Another picture has the name.
    :raises OSError: The folder or the file could not be written.
    """
    if not is_name(name):
        raise BadName(name)
    if len(data) > MAX_BYTES:
        raise TooLarge(name)
    # Of any of the kinds, whatever the extension says: the page takes the
    # extension from the type the browser gives the file, which it takes from
    # the file's own name, and a JPEG saved as .png is a JPEG all the same.
    # It is shown as what it is (_data_address()), and the reference to it
    # is in the note already.
    if kind_of(data) is None:
        raise NotAPicture(name)
    folder = folder_beside(data_file)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name)
    try:
        target = open(path, 'xb')
    except FileExistsError:
        if _same_content(path, data):
            return path
        raise NameTaken(name) from None
    try:
        with target:
            target.write(data)
    except BaseException:
        # Half a picture would be taken for the whole one the next time it is
        # handed over, and refused as a different one.
        try:
            os.remove(path)
        except OSError:
            pass
        raise
    return path


def _same_content(path, data):
    """Whether the file at path holds exactly these bytes."""
    try:
        if os.path.getsize(path) != len(data):
            return False
        with open(path, 'rb') as stored:
            return stored.read() == data
    except OSError:
        return False


# ---------------------------------------------------------------------------
# The preview.
# ---------------------------------------------------------------------------

# What may begin a block, after a line's indentation: the first character
# of a quote's marker, a heading's, a fence's, HTML's, a rule's, a list
# item's or a footnote's, or of the line under a heading (see _Reader).
_MAYBE_BLOCK = frozenset('#`~*+_=<>0123456789[-')

# A heading of "#" to "######".
_ATX = re.compile(r'#{1,6}(?:[ \t]+|$)')

# A fence opening a block of code: three or more backticks or tildes - no
# backtick after backticks on the line, which make code within the line -
# and one closing it, of the same character and as long at least.
_FENCE_OPENS = re.compile(r'`{3,}+(?!.*`)|~{3,}')
_FENCE_CLOSES = re.compile(r'(`{3,}|~{3,})[ \t]*$')

# The line under a paragraph that makes it a heading.
_SETEXT = re.compile(r'(?:=++|-++)[ \t]*+$')

# A rule: three or more of "*", "-" or "_", all the same, spaces between
# them or not.
_RULE = re.compile(r'(?:(?:\*[ \t]*+){3,}+|(?:-[ \t]*+){3,}+|(?:_[ \t]*+){3,}+)$')

# The marker of a list item: a bullet, or a number of up to nine digits.
_MARKER = re.compile(r'[*+-]|(\d{1,9})[.)]')

# A footnote, as GitHub's Markdown - and so Streamlit's - has them:
# "[^label]: text", a block of its own, as a list item is. Its label has
# no space, tab or bracket - but one after a backslash - and at most 999
# characters (see _footnote()).
_FOOTNOTE = re.compile(r'\[\^(?:\\[\[\\\]]|\\|[^ \t\n\[\]\\])++\]')

# The line under the first of a table: its columns, which only hyphens,
# colons and pipes make - indented by three spaces at most, unless the
# first is a pipe.
_DELIMITER = re.compile(r' {0,3}(?:\|[ \t]*+)?:?-++:?[ \t]*+(?:\|[ \t]*+:?-++:?[ \t]*+)*+\|?[ \t]*+$')

# A pipe that parts the cells of a row of a table - or a backslash and
# what it makes text of, a pipe or a backslash: read in order.
_PIPE = re.compile(r'\\[\\|]|\|')

# The blocks of HTML, as CommonMark has them - and the Markdown of
# Streamlit, whose names of the sixth kind are CommonMark's of 0.31: how
# each begins, after at most three spaces, and what ends it - None for an
# empty line. Streamlit shows one as the text it is, Markdown in it
# included. As micromark reads it, "]]>" ends the fifth kind only after
# as many "]" as make pairs. The last kind, any tag alone on its line, does not end a
# paragraph, as the others do.
_HTML_NAMES = ('address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|dd'
               '|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset'
               '|h[1-6]|head|header|hr|html|iframe|legend|li|link|main|menu|menuitem|nav|noframes|ol'
               '|optgroup|option|p|param|search|section|summary|table|tbody|td|tfoot|th|thead'
               '|title|tr|track|ul')
_HTML_BLOCKS = (
    (re.compile(r'<(?:script|pre|style|textarea)(?:[ \t>]|$)', re.I),
     re.compile(r'</(?:script|pre|style|textarea)>', re.I)),
    # Only "-->" ends a comment, as micromark reads it - not "--!>", which a
    # browser takes as one: this filters nothing, it finds where Streamlit
    # shows text as it is.
    (re.compile(r'<!--'), re.compile(r'-->')),
    (re.compile(r'<\?'), re.compile(r'\?>')),
    (re.compile(r'<![A-Za-z]'), re.compile(r'>')),
    (re.compile(r'<!\[CDATA\['), re.compile(r'(?<!\])(?:\]\])++>')),
    (re.compile(r'</?(?:%s)(?:[ \t>]|/>|$)' % _HTML_NAMES, re.I), None),
)
# As micromark has it, a value without quotes has no "/" in it - but may
# be empty before one - and may be followed by another "=" and value.
_HTML_TAG_LINE = re.compile(r'''
    (?:<[A-Za-z][A-Za-z0-9-]*
       (?:[ \t]+[A-Za-z_:][A-Za-z0-9_.:-]*
          (?:[ \t]*=[ \t]*(?:[^ \t\n"'=<>`/]+|(?=/)))*
          (?:[ \t]*=[ \t]*(?:'[^'\n]*'|"[^"\n]*"))?)*
       [ \t]*/?>
     |</[A-Za-z][A-Za-z0-9-]*[ \t]*>)
    [ \t]*$''', re.VERBOSE | re.IGNORECASE)

# HTML within a line, and an address in angle brackets, as CommonMark has
# them: what begins with "<" and is one - a backtick in it included, which
# opens no code span there. Comments and the like are looked for apart:
# see _html_end(). As micromark has it, a value without quotes has no "/"
# in it but the first character.
_INLINE = re.compile(r'''
    <(?:[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\x00-\x20\x7f<>]*>
      |[A-Za-z0-9.\#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?
         (?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*>
      |[A-Za-z][A-Za-z0-9-]*
         (?:[ \t\n]+[A-Za-z_:][A-Za-z0-9_.:-]*
            (?:[ \t\n]*=[ \t\n]*(?:[^ \t\n"'=<>`][^ \t\n"'=<>`/]*|'[^']*'|"[^"]*"))?)*
         [ \t\n]*/?>
      |/[A-Za-z][A-Za-z0-9-]*[ \t\n]*>)''', re.VERBOSE)


# The kinds of blocks of HTML, 1 to 7, as above - the last any tag alone on
# its line, "</pre>" among them.
_HTML_KINDS = _HTML_BLOCKS + ((_HTML_TAG_LINE, None),)

def _nested(atom, opening, closing, depth):
    """
    A pattern of what ``atom`` matches, and of that between ``opening`` and
    ``closing`` in pairs, up to ``depth`` deep: one of it - repeat it.
    """
    pattern = atom
    for _level in range(depth):
        pattern = '(?:%s|%s(?:%s)*+%s)' % (atom, opening, pattern, closing)
    return pattern


# An address without angle brackets, as micromark reads one: no space, tab,
# line ending or other control character in it - spaces of other kinds are
# - and parentheses in pairs, up to 32 deep, or after a backslash.
_BARE = r'(?!<)(?:%s)++' % _nested(r'\\[()\\]|[^\x00-\x20\x7f()]', r'\(', r'\)', 32)
_RAW = re.compile(_BARE)

# An address in angle brackets, on one line.
_ANGLED = re.compile(r'<((?:\\[^\n]|[^<>\\\n])*+)>')

# Between the parts of the address and around them: spaces, tabs and one
# line ending at most - before the title at least one of them - and the
# parenthesis that ends it.
_GAP = re.compile(r'[ \t]*+(?:\n[ \t]*+)?')
_BEFORE_TITLE = re.compile(r'[ \t]++(?:\n[ \t]*+)?|\n[ \t]*+')
_CLOSE = re.compile(r'[ \t]*+(?:\n[ \t]*+)?\)')

# What may end a title - or a backslash and what it makes text of: read in
# order.
_CLOSERS = re.compile(r'\\.|["\')]', re.DOTALL)

# A link reference definition at the start of a paragraph, which Markdown
# shows nothing of: [label]: address "title" - the title optional, and
# nothing after it on its line.
_DEFINITION = re.compile(r"""
    \[(?P<label>(?:\\.|[^\\\[\]]){1,999})\]:
    [ \t]*+(?:\n[ \t]*+)?
    (?:<(?P<angled>(?:\\[^\n]|[^<>\\\n])*+)>|(?P<bare>%s))
    (?:(?:[ \t]++(?:\n[ \t]*+)?|\n[ \t]*+)
       (?P<title>"(?:\\.|[^"\\])*+"|'(?:\\.|[^'\\])*+'|\((?:\\.|[^)\\])*+\)))?
    [ \t]*(?:\n|\Z)""" % _BARE, re.VERBOSE | re.DOTALL)

# A space, as micromark has one where it ends an address made a link of
# as it is: what JavaScript's \s matches - a byte order mark among them,
# but no control character other than tabs and line endings.
_SPACE = '\\t\\n\\v\\f\\r \\u00a0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000\\ufeff'

_PUNCTUATION = [code for code in range(0x10000) if unicodedata.category(chr(code))[0] in 'PS']


def _punctuation(exclude=''):
    """
    The characters micromark takes for punctuation, but those in
    ``exclude``, as a class of a regular expression: those of the first
    65536 that Unicode has as punctuation or a symbol.
    """
    ranges = []
    for code in _PUNCTUATION:
        if chr(code) not in exclude:
            if ranges and ranges[-1][1] == code - 1:
                ranges[-1][1] = code
            else:
                ranges.append([code, code])
    return ''.join(re.escape(chr(first)) if first == last else '%s-%s' % (re.escape(chr(first)), re.escape(chr(last)))
                   for first, last in ranges)


# The beginning of an address GitHub's Markdown makes a link of as it is:
# "http://" or "https://" not after a letter, "www." at the beginning or
# after a space, "(", "*", "_", "~", "[" or "]". Then comes a domain, and
# the link goes on to the next space, "<", or "]" before "(" or "[". It
# takes in a picture right after it, which Streamlit then shows as text.
_LITERAL = re.compile(r'(?<![A-Za-z])(?P<scheme>[Hh][Tt][Tt][Pp][Ss]?://)|(?<![^ \t\n\r(*_~\[\]])[Ww][Ww][Ww]\.')
# A domain as micromark reads one: up to a space or punctuation - a symbol
# as well - other than "-", "." and "_". It reads text as JavaScript has it,
# in halves for a character beyond the first 65536: neither is either.
_DOMAIN = re.compile('[^%s%s]*+' % (_SPACE, _punctuation(exclude='-._')))
# What may end the domain of one, or the address: "." and "_" do not
# belong to it if only such marks follow them, up to its end - a space,
# "<", or "]" before "(" or "[".
_TRAIL = re.compile(r'(?:[!"\')*,.:;?_~]|&[A-Za-z]++;|\](?=[^(\[%s]))*+(?:[<\]%s]|\Z)' % (_SPACE, _SPACE))
# What may follow "http://": no control character, space nor punctuation.
_AFTER_SCHEME = re.compile('[^\\x00-\\x1f\\x7f%s%s]' % (_SPACE, _punctuation()))
_LETTERS = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz')
# What begins an address made a link of as it is in the text Markdown reads
# - not as it reads it - and an e-mail address it makes one of there.
_SCHEME = re.compile(r'[Hh][Tt][Tt][Pp][Ss]?://')
# The labels in a text: what is between a "[" and the "]" after it.
_LABELS = re.compile(r'\[((?:\\.|[^\[\]\\])*)\]', re.DOTALL)
# What is before the text of a block that begins a line: the marks of those
# it is in - quotes, list items, footnotes.
_BEFORE_LINE = re.compile(r'(?:[ \t]|>|[-+*](?=[ \t])|\d{1,9}[.)](?=[ \t])|\[\^[^\]\s]{1,999}\]:)*')
# The beginning of an address in angle brackets, up to its ":".
_SCHEME_COLON = re.compile(r'<[A-Za-z][A-Za-z0-9+.\-]{1,31}:')
_TEXT_EMAIL = re.compile(r'[-.A-Za-z0-9_+]+@[-A-Za-z0-9_]+(?:\.[-A-Za-z0-9_]+)+')
# The marks of emphasis and of text struck through.
_MARKS = frozenset('*_~')
_SPACES = frozenset('\t\n\x0b\x0c\r \u00a0\u1680\u2028\u2029\u202f\u205f\u3000\ufeff'
                    + ''.join(map(chr, range(0x2000, 0x200b))))
_LITERAL_END = re.compile(r'[<%s]|\](?=[(\[])' % _SPACE)

# Where an e-mail address GitHub's Markdown makes a link of as it is may
# begin, up to its "@" - tried before an address beginning with "www." or
# "http" is: one may take it in. Then its domain, as far as micromark reads
# it: a "." in it only before a letter or digit (see _email_end()).
_EMAIL = re.compile(r'(?<![A-Za-z0-9+\-._/])[A-Za-z0-9+\-._]++@')
_EMAIL_DOMAIN = re.compile(r'(?:[A-Za-z0-9_-]++|\.(?=[A-Za-z0-9]))*+')
# The label of a link or picture by reference after its text: "[label]",
# "\\" making a bracket or backslash text.
_LABEL = re.compile(r'\[((?:\\[\[\\\]]|\\|[^\[\]\\])*+)\]')
# What Markdown reads first within a line, one after another (see
# _inline()): a backslash and the punctuation it makes text of, a run of
# backticks, "<", what begins the text of a picture or a link, and what
# ends it.
_TOKEN = re.compile(r'\\[!-/:-@\[-`{-~]|`++|<|!\[|\[|\]')
_TICKS = re.compile(r'`++')

# A character Markdown takes as it is after a backslash in an address, and
# a character reference: what the address names once they are read - in
# one go, so that an escaped "&" begins none.
_ESCAPED = re.compile(r'\\([!-/:-@\[-`{-~])'
                      r'|&(?:#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});')

# How deep blocks that hold others - quotes, list items, footnotes - are
# read inside one another, and how many lines of a note are read at all:
# only a note made to be read slowly has more. Deeper, a line is read as
# text; longer, the note is drawn as it is, its pictures not shown.
_DEEPEST = 64
_LONGEST = 10000


# The most bytes of pictures one note shows in the preview. All of them go
# to the page, as base64, with every redraw of its form - and Streamlit
# sends nothing larger than 200 MB (server.maxMessageSize).
SHOWN_MOST = 64 * 1024 * 1024

# The most characters of data: addresses kept for the preview to show again
# (_data_address()), the newest first: what the app holds as long as it runs.
# Room for all one note may show, as base64, which is a third larger: read
# in the same order with every redraw, they would otherwise each push out
# the one needed next.
KEPT_MOST = 96 * 1024 * 1024


class _Kept(collections.OrderedDict):
    """
    The data: addresses kept, the newest last, and how many characters they
    have together - counted as they come and go, not all over again with
    every one: a note may show thousands of small pictures.
    """

    def __init__(self):
        super().__init__()
        self.size = 0

    def clear(self):
        super().clear()
        self.size = 0


_kept = _Kept()
# Streamlit draws each session in a thread of its own.
_kept_lock = threading.Lock()

# The characters that mean something to Markdown, for text put into it -
# "$" to Streamlit's, which takes text between two of them as a formula, and
# "&" to every one, which takes "&amp;" as "&".
_MARKDOWN = re.compile(r'([\\`*_{}\[\]()#+\-.!|<>~$&])')


def error_text(error):
    """
    An OSError as the user reads it: its paths as they are. Python gives them
    quoted as in code - on Windows, every backslash doubled.
    """
    if not isinstance(error, OSError) or error.filename is None or not error.strerror:
        return str(error)
    text = '%s: %s' % (error.strerror, os.fsdecode(error.filename))
    if error.filename2 is not None:
        text += ' -> %s' % os.fsdecode(error.filename2)
    return text


def escape(text):
    """
    Text as Markdown that shows it as it is: every marker backslashed - a
    backtick as a character reference, which ends no code begun before it.
    """
    return _MARKDOWN.sub(lambda mark: '&#96;' if mark.group(1) == '`' else '\\' + mark.group(1), text)


def for_display(note, data_file, missing, too_large=None):
    """
    The note as the Preview tab draws it: every picture in the folder beside
    the data file shown, as a data: address - the page cannot load the
    folder's files itself.

    The data go into link reference definitions at the top, which Markdown
    shows nothing of, and each reference becomes one to its definition:
    ``![shot](media/x.png)`` is drawn as ``![shot][tc-picture-1]``. Should
    a reference be in code after all where the note is not read as such (see
    _Reader), or in a formula, as Streamlit 1.55 reads one between two
    dollar signs, what is shown there is that short label - not megabytes of
    base64 as text.

    Only references to the folder change, and only where Markdown reads
    them as pictures: in the text of a paragraph, a heading or a cell of a
    table, not in code or HTML. One whose file is not there is replaced by
    what ``missing`` makes of it; one whose file is there but is not a
    picture of a kind shown - or no file at all, but a folder or a pipe -
    stays as it is. One larger than a picture may be - put there by hand -
    or than what is left of SHOWN_MOST once the pictures before it are shown
    is replaced by what ``too_large`` makes of it: all of it goes to the page
    with every redraw, and Streamlit sends nothing larger than 200 MB. A
    picture referred to more than once goes once, with the title of the
    first reference: a reference to a definition has none of its own. A note
    of more than _LONGEST lines is drawn as it is.

    :param note: The note, as typed.
    :param data_file: The path of data.json.
    :param missing: Given the address as the note has it, returns the
        Markdown to show in place of a picture that is not on this machine.
    :param too_large: The same for one too large to be shown; ``missing``
        if not given.
    :return: The note to draw, the way st.markdown() draws it: the
        indentation all its lines share, and the blanks at its ends, taken
        off already.
    """
    # The address as typed may have the folder's name %-escaped.
    if FOLDER not in note and FOLDER not in urllib.parse.unquote(note):
        return note
    # What Streamlit draws of it: st.markdown() takes the indentation all
    # its lines share off them, and the blanks off its ends - which the
    # definitions put on top would keep it from doing, and which must be
    # done before the note is read as Streamlit's Markdown reads it. Of the
    # note as typed, as st.markdown() does it.
    note = textwrap.dedent(note).strip()
    # A byte order mark it begins with - pasted from a file - Markdown
    # takes no notice of. It goes first again, before the definitions: the
    # indentation of the first line after it is kept, which st.markdown()
    # would take off otherwise.
    bom = ''
    if note.startswith('\ufeff'):
        bom, note = '\ufeff', note[1:]
    # Read with every line ending as one: Markdown takes a "\r\n" and a
    # "\r" on its own for the end of a line as well, which none of what
    # follows would - and a NUL character for U+FFFD. Drawn as typed: where
    # each place of the note read is in it, the note as typed (see typed()).
    as_typed = note
    note = note.replace('\r\n', '\n').replace('\r', '\n').replace('\x00', '\ufffd')
    crlf = []
    at = as_typed.find('\r\n')
    while at >= 0:
        crlf.append(at - len(crlf))
        at = as_typed.find('\r\n', at + 2)

    def typed(offset):
        return offset + bisect.bisect_left(crlf, offset)

    if note.count('\n') >= _LONGEST:
        return bom + as_typed
    too_large = too_large or missing
    folder = folder_beside(data_file)
    labels = {}
    definitions = []
    changes = []
    left = [SHOWN_MOST]

    found = {}
    sent = set()

    def look_up(match):
        """
        The file a reference or a definition names in the folder, and what
        it is: (its data: address, its size), the Markdown to show in its
        place, or None to leave it as it is. None for no file of the folder.
        """
        address = match.group('angled')
        if address is None:
            address = match.group('bare')
        name = _name_in_folder(address)
        if name is None:
            return None
        path = os.path.join(folder, name)
        # Straight inside the folder, on any system: what Windows makes of a
        # name is not always what it looks like.
        if os.path.dirname(os.path.abspath(path)) != os.path.abspath(folder):
            return None
        if path not in found:
            found[path] = read(path, address)
        return path, found[path]

    def read(path, address):
        try:
            info = os.stat(path)
        except (OSError, ValueError):
            # Not there - or no name a file can have, such as one with half
            # a character in it: a note's JSON may have "\ud800".
            return missing(address)
        # A folder, a pipe, a device: nothing a picture is read from - a
        # pipe would never be read to its end.
        if not stat.S_ISREG(info.st_mode):
            return None
        most = min(MAX_BYTES, left[0])
        if info.st_size > most:
            return too_large(address)
        got = _data_address(path, info, most)
        if got is None:
            return None
        data, size = got
        if data is None:
            return too_large(address)
        left[0] -= size
        return data, size

    def send(path, size):
        """Whether a picture's data may go to the page once more: each time counts."""
        if path in sent:
            if size > left[0]:
                return False
            left[0] -= size
        sent.add(path)
        return True

    reader = _Reader(note)
    regions = sorted(reader.regions, key=lambda region: region[0][0])
    # The labels of the note's link reference definitions, which links and
    # pictures by reference are read with - and its footnotes'.
    defined = set()
    for lines, paragraph in regions:
        if paragraph and note.startswith('[', lines[0][0]):
            text = '\n'.join(note[start:end] for start, end in lines)
            at = 0
            while True:
                definition = _DEFINITION.match(text, at)
                if definition is None or not _is_label(definition.group('label')):
                    break
                defined.add(_identifier(definition.group('label')))
                at = definition.end()
    # The labels drawn: none the note has.
    taken = set(re.findall(r'TC-PICTURE(\d*)-', note.lower().upper()))
    number = 1
    while ('' if number == 1 else str(number)) in taken:
        number += 1
    prefix = 'tc-picture-' if number == 1 else 'tc-picture%d-' % number
    # Those and the labels drawn so far, as references are read with them.
    drawn_labels = set(defined)
    # Whether the text of a picture holds a link, by that text.
    has_link = {}
    # Where a line of a region begins a line.
    line_starts = []
    line_breaks = [-1] + [found.start() for found in re.finditer('\n', note)]
    for lines, paragraph in regions:
        if paragraph:
            line_starts.extend(start for start, _end in lines)
        else:
            begin = line_breaks[bisect.bisect_left(line_breaks, lines[0][0]) - 1] + 1
            if (not line_starts or line_starts[-1] < begin) and _BEFORE_LINE.fullmatch(note, begin, lines[0][0]):
                line_starts.append(lines[0][0])
    for lines, paragraph in regions:
        # The region's text, its lines one after another, and where each
        # begins in it and in the note.
        text = '\n'.join(note[start:end] for start, end in lines)
        if '![' not in text and not (paragraph and text.startswith('[')):
            continue
        begins = []
        at = 0
        for start, end in lines:
            begins.append(at)
            at += end - start + 1

        def where(offset):
            line = bisect.bisect_right(begins, offset) - 1
            return lines[line][0] + offset - begins[line]

        # The changes, in the region's text: (start, end, what goes there).
        # Those that draw a picture are in ``drawn_at`` as well. A picture
        # drawn by its label changes from the "]" after its text on: the
        # text stays as it is in the note - over lines, with the markers
        # and indentation of the blocks it is in - and so does what is in
        # it.
        local = []
        drawn_at = set()
        # Those in place of a picture whose text holds a link: no "[" before
        # it begins one, as none did before it (see _kept_apart()).
        unlinking = set()

        def message(start, end, alt_start, alt_end, shown, bracketed):
            """``shown`` in place of the whole picture."""
            alt = text[alt_start:alt_end]
            linked = has_link.get(alt)
            if linked is None:
                linked = False
                # A link needs an address after its text, or a label
                # defined.
                if '](' in alt or '][' in alt or any(_identifier(label) in drawn_labels or label.startswith('^')
                                                     for label in _LABELS.findall(alt)):
                    made, _code = _inline('[%s]' % alt, 0, drawn_labels, reader.footnotes)
                    linked = any(not is_picture and link.start() > 0 for link, is_picture, _bracketed in made)
                if len(has_link) < 1000:
                    has_link[alt] = linked
            if linked:
                unlinking.add(start)
            change(start, end, shown, bracketed)
        # The lines of the region whose cells the changes may make fewer.
        touched = set()

        def change(start, end, replacement, bracketed):
            """
            A picture, or a definition's address, drawn otherwise. What is
            drawn in place of a picture shown is ``![text][label]``; of one
            not shown, whatever ``missing`` or ``too_large`` make of it.

            What the picture was next to reads it as punctuation - "!" and
            ")" - that neither begins nor ends emphasis. So it reads what is
            drawn in its place: "*", "_" or "~" around a message are kept
            apart from what is next to them by a zero width space, as a
            character reference, which Markdown reads as such punctuation.
            Before the message, if a letter or one of them is: the "*" would
            end emphasis. After it, if a letter or one of them is: the "*"
            would end none - or more.

            After it, an address made a link of as it is begins as it
            began after the picture: Markdown makes a link of it as it
            reads it - which a zero width space before it keeps - or of the
            text it has read, if that begins with it, which one would not:
            its first letter goes as a character reference then, which
            Markdown reads as punctuation.
            """
            following = None
            if replacement[:1] in _MARKS and start > 0:
                before = local[-1][2][-1] if local and local[-1][1] == start else text[start - 1]
                if before in _MARKS or _kind(before) == 0:
                    replacement = '&#8203;' + replacement
            if replacement[-1:] in _MARKS and end < len(text):
                after = text[end]
                if after in _MARKS:
                    # Read as a mark of its own - but after a mark, "*"
                    # may end emphasis it would not have.
                    if after == replacement[-1] or after == '*':
                        replacement += '&#8203;'
                elif not bracketed and _is_literal(text, end):
                    replacement += '&#8203;'
                elif text[end:end + 4].lower() == 'www.' or _TEXT_EMAIL.match(text, end) or _SCHEME.match(text, end):
                    following = (end, end + 1, '&#%d;' % ord(after))
                elif _kind(after) == 0:
                    replacement += '&#8203;'
            local.append((start, end, replacement))
            drawn_at.add(start)
            if following is not None:
                local.append(following)
            # What is drawn ends in "]", not ")": after it, "www." would
            # begin an address made a link of as it is - and take in a
            # picture right after it. Its "w" goes as a character reference,
            # which begins none.
            if (replacement.endswith(']') and text[end:end + 4].lower() == 'www.'
                    and not _is_email(text, end)):
                local.append((end, end + 1, '&#%d;' % ord(text[end])))
            if paragraph:
                touched.add(bisect.bisect_right(begins, max(start, end - 1)) - 1)

        for start, end, alt_start, alt_end, match, bracketed in _pictures(text, paragraph, defined, reader.footnotes):
            named = look_up(match)
            if named is None or named[1] is None:
                continue
            path, picture = named
            address = match.group('angled') if match.group('angled') is not None else match.group('bare')
            if alt_start is None:
                # One of the note's own definitions: the picture's data in
                # place of its address. Markdown shows nothing of it, and
                # so nothing in place of a picture not shown.
                if isinstance(picture, tuple) and send(path, picture[1]):
                    address_start, address_end = match.span('angled' if match.group('angled') is not None else 'bare')
                    if address_end > address_start:
                        local.append((address_start, address_end, picture[0]))
                        touched.add(bisect.bisect_right(begins, address_start) - 1)
                continue
            if isinstance(picture, tuple):
                label = labels.get(path)
                if label is None:
                    if not send(path, picture[1]):
                        message(start, end, alt_start, alt_end, too_large(address), bracketed)
                        continue
                    label = labels[path] = '%s%d' % (prefix, len(labels) + 1)
                    drawn_labels.add(_identifier(label))
                    # On the definition's one line: a line break in a title
                    # would be read as the paragraph's, a line that begins a
                    # block among it.
                    title = re.sub(r'[ \t]*\n[ \t]*', ' ', match.group('title') or '').strip()
                    definitions.append('[%s]: %s%s' % (label, picture[0], ' ' + title if title else ''))
                change(alt_end, end, '][%s]' % label, bracketed)
                continue
            message(start, end, alt_start, alt_end, picture, bracketed)

        if local:
            local.extend(_kept_apart(text, paragraph, local, drawn_at, drawn_labels, reader.footnotes, unlinking))
        for start, end, replacement in local:
            changes.append((where(start), where(end - 1) + 1 if end > start else where(start), replacement))

        # A line under one whose pictures are drawn by their labels, that
        # would make a table of it with as many cells as it has: but for the
        # "|" the picture's address or title had, which part cells, it did
        # not. Not one now either: a zero width space before its first mark
        # - as it is, as the line may be in code, which shows a backslash or
        # a character reference as it is.
        drawn_lines = None
        for line in sorted(touched):
            if line + 1 < len(lines):
                start, end = lines[line + 1]
                under = _DELIMITER.match(note, start, end)
                if under is not None and under.end() == end:
                    if drawn_lines is None:
                        drawn_lines = _lines_drawn(text, local)
                    header = drawn_lines.get(begins[line + 1] - 1)
                    cells = _cells(note[start:end])
                    # One the changes make of more lines than one: what
                    # those had no table begin with.
                    merged = line > 0 and begins[line] - 1 not in drawn_lines
                    if header is not None and _cells(header) == cells and (
                            merged or _cells(text[begins[line]:begins[line + 1] - 1]) != cells):
                        mark = start + len(note[start:end]) - len(note[start:end].lstrip(' '))
                        changes.append((mark, mark, '\u200b'))

    # A line that would begin a fence once drawn.
    for at in _fences_drawn(note, changes, line_starts):
        changes.append((at, at, '\u200b'))

    if not changes:
        return bom + as_typed
    drawn = [bom]
    at = 0
    for start, end, text in sorted(changes):
        if start == end < at:
            # In what another takes the place of.
            continue
        drawn.append(as_typed[typed(at):typed(start)])
        drawn.append(text)
        at = end
    drawn.append(as_typed[typed(at):])
    drawn = ''.join(drawn)
    if not definitions:
        return drawn
    # First, where nothing of the note can take them in - a fence left open
    # at its end, say - and where they win over any of the note's own
    # under the same label.
    return bom + '\n'.join(definitions) + '\n\n' + drawn[len(bom):]


def _pictures(text, paragraph, defined, footnotes):
    """
    The pictures in the text of a paragraph - or a heading or a cell, if
    not ``paragraph`` - as (start, end, start of the text between the
    brackets, its end, match, whether a "[" is open after it): those
    Markdown reads as pictures - in the text of a link as well, but not in
    its address (see _inline()). First the link reference definitions a
    paragraph may begin with, as (start, end, None, None, match, False) of
    _DEFINITION: any may be a picture's.
    """
    at = 0
    if paragraph:
        while True:
            definition = _DEFINITION.match(text, at)
            if definition is None or not _is_label(definition.group('label')):
                break
            yield definition.start(), definition.end(), None, None, definition, False
            at = definition.end()
    made, _code = _inline(text, at, defined, footnotes)
    # Not one in the text of another, which is shown as text, the picture's
    # with it: drawn with the other's - or left as it is, in one by
    # reference.
    end = 0
    for found, is_picture, bracketed in sorted(made, key=lambda link: link[0].start()):
        if is_picture and found.start() >= end:
            if found.span('bare')[0] < 0 and found.span('angled')[0] < 0:
                end = found.end()
                continue
            alt_start, alt_end = found.span('alt')
            yield found.start(), found.end(), alt_start, alt_end, _Found(found, text), bracketed
            end = found.end()


def _kept_apart(text, paragraph, changes, drawn_at, defined, footnotes, unlinking=frozenset()):
    """
    What else changes in the text of a paragraph, a heading or a cell once
    its pictures are drawn - ``changes``, as (start, end, what goes there),
    the pictures' beginning at ``drawn_at`` - so that each is still read
    where it was: as (start, end, what goes there) in the text as it is.

    What is drawn in place of a picture has neither spaces, nor quotes, nor
    angle brackets, nor a line break, which the picture's address and title
    may have. So what the picture is in may become what it was not: the
    address of a link before it - "[a](![x](media/x.png "t"))" - HTML -
    "<a title="![x](media/x.png "t")">" - or a link reference definition -
    "[a]: ![x](media/x.png "t")b". Each is kept from it: by a zero width
    space before the "(" of the address or after the "<", the ":" of an
    address in angle brackets as a character reference, a zero width space
    before the definition's ":" - which may be in code, which shows a
    backslash - or a backslash before the mark its title begins with, if
    that is on a line of its own; which shows each as it is.

    What is shown in place of a picture whose text held a link - those in
    ``unlinking`` - holds none: a "[" before it would begin a link, which
    that one kept from it. It is read as if the link were there.

    The text drawn is read once: what is kept from being one is read on as
    Markdown reads it then (see _inline()). Neither the "(" nor the "<"
    changes: a link around it - "[a](b [c](![x](media/x.png "t")))" - holds
    as many "(" as before, and an address in angle brackets as many "<".
    """
    # The text as drawn, and where each piece of it kept as it was is in
    # both: (where in the text drawn, where in the text, length).
    pieces = []
    kept = []
    drawn = []
    unlinked = []
    at = length = 0
    for start, end, replacement in sorted(changes):
        if replacement.startswith('data:'):
            # A picture's data in place of a definition's address: read as
            # it is, but for megabytes of it.
            replacement = 'data:,'
        kept.append((length, at, start - at))
        pieces.append(text[at:start])
        length += start - at
        if start in drawn_at and start >= at:
            drawn.append(length)
            if start in unlinking:
                unlinked.append(length)
        pieces.append(replacement)
        length += len(replacement)
        at = max(at, end)
    kept.append((length, at, len(text) - at))
    pieces.append(text[at:])
    new = ''.join(pieces)
    starts = [piece[0] for piece in kept]

    def where(offset):
        """Where a character of the text drawn is in the text - None if in no piece kept."""
        piece = bisect.bisect_right(starts, offset) - 1
        begin, origin, size = kept[piece]
        return origin + offset - begin if offset < begin + size else None

    escapes = []
    at = 0
    if paragraph:
        while True:
            definition = _DEFINITION.match(new, at)
            if definition is None or not _is_label(definition.group('label')):
                break
            if _holds(drawn, definition.start(), definition.end()):
                title = definition.start('title')
                address = definition.end('bare') if definition.group('bare') is not None else definition.end('angled') + 1
                if title >= 0 and '\n' in new[address:title] and not _holds(drawn, definition.start(), title):
                    # Only its title on a line of its own, which Markdown
                    # did not read as one: the definition ends with the
                    # line before, the title's mark is text.
                    escapes.append((title, '\\', 0))
                    at = new.rfind('\n', 0, title) + 1
                else:
                    # No definition, nor any after it: the text of the
                    # paragraph from it on.
                    escapes.append((definition.end('label') + 1, '\u200b', 0))
                break
            at = definition.end()
    _inline(new, at, defined, footnotes, (drawn, escapes, unlinked))
    added = []
    for escape, mark, length in escapes:
        start = where(escape)
        if start is not None and (length == 0 or where(escape + length - 1) == start + length - 1):
            added.append((start, start + length, mark))
    return added


def _fences_drawn(note, changes, line_starts):
    """
    Where a line of the note begins with backticks that would open a fence
    once ``changes`` are made - (start, end, what goes there), in order or
    not - but do not: the only backtick after them was in a picture's title,
    or in what of it a message takes the place of. ``line_starts`` are where
    the lines of the text Markdown reads begin, in order.

    A zero width space before the backticks keeps the line the text it is:
    as it is, not as a character reference, as they may end code begun on
    a line before, which shows that as it is.
    """
    changes = sorted(changes)
    ends = list(itertools.accumulate((end for _start, end, _replacement in changes), max))
    found = []
    for line in line_starts:
        stop = note.find('\n', line)
        stop = len(note) if stop < 0 else stop
        indent = len(note[line:stop]) - len(note[line:stop].lstrip(' \t'))
        if not note.startswith('```', line + indent) or _FENCE_OPENS.match(note, line + indent, stop):
            continue
        first = bisect.bisect_left(changes, (line,))
        if first > 0 and ends[first - 1] > line:
            # In what a change takes the place of.
            continue
        pieces = []
        at = line
        while first < len(changes) and changes[first][0] <= stop:
            start, end, replacement = changes[first]
            pieces.append(note[at:start])
            pieces.append(replacement)
            at = max(at, end)
            first += 1
            if at > stop:
                stop = note.find('\n', at)
                stop = len(note) if stop < 0 else stop
        if not pieces:
            continue
        pieces.append(note[at:stop])
        drawn = ''.join(pieces).split('\n', 1)[0]
        if _FENCE_OPENS.match(drawn, indent):
            found.append(line + indent)
    return found


def _lines_drawn(text, changes):
    """
    The lines of ``text`` once ``changes`` are made, by where the line
    break after each is in it: those that end in one no change takes the
    place of.
    """
    drawn = []
    length = 0
    # (where in the text, where drawn, how long) of what is as it was.
    kept = []
    at = 0
    for start, end, replacement in sorted(changes):
        if start < at:
            continue
        kept.append((at, length, start - at))
        drawn.append(text[at:start])
        length += start - at
        drawn.append(replacement)
        length += len(replacement)
        at = end
    kept.append((at, length, len(text) - at))
    drawn.append(text[at:])
    drawn = ''.join(drawn)
    lines = {}
    for start, where, size in kept:
        line_break = text.find('\n', start, start + size)
        while line_break >= 0:
            end = where + line_break - start
            lines[line_break] = drawn[drawn.rfind('\n', 0, end) + 1:end]
            line_break = text.find('\n', line_break + 1, start + size)
    return lines


def _holds(drawn, start, end):
    """Whether one of the places in ``drawn``, in order, is from ``start`` on, before ``end``."""
    first = bisect.bisect_left(drawn, start)
    return first < len(drawn) and drawn[first] < end


def _inline(text, at=0, defined=frozenset(), footnotes=frozenset(), keep=None):
    """
    The links and pictures Markdown reads in the text of a paragraph, a
    heading or a cell, from ``at`` on, as (_Made, is_picture, whether a "["
    is open after it) in order of their ends; and where its code spans,
    HTML and addresses in angle brackets are, as (start, end).

    Read as micromark reads it, from the start on: whatever begins first is
    one, and what it holds is none of the others.

    - A backslash makes punctuation after it text: "\\[" begins no link,
      "\\!" no picture - the link after it is one.
    - A run of backticks begins a code span that the next run as long ends,
      whatever comes before that: in code, a backslash is a backslash.
    - "<" may begin HTML or an address (see _html_end()). One that nothing
      ends is text, as is a run of backticks.
    - "[" and "![" begin the text of a link or a picture, "]" ends the one
      begun last: if an address follows it, which is read then - and so
      before anything that begins in it - the link or picture is one. So it
      is if its text, or a label after it, is that of a link reference
      definition in ``defined`` (see _reference()). A link in the text of a
      link makes the outer text; pictures in its text are pictures.
      Brackets that end no link go in pairs.
    - "[^label]" is a footnote's, if its label is in ``footnotes``: no "["
      that begins a link.
    - An address that GitHub's Markdown makes a link of as it is: only
      where no "[" or "![" is open (see _literal()).

    ``keep``, if given - (places in order, escapes, places that end every
    link begun before them, in order) - keeps a link one of the last kind
    would have ended from being one, and what holds one
    of the places from being a link, a picture or HTML (see _kept_apart()):
    adds a zero width space between its "]" and "(", or after its "<" - or
    the ":" of an address in angle brackets as a character reference - to
    the escapes, as (where, what goes there, how many characters it takes
    the place of), and reads on as if it were.

    Looked up rather than searched for: a note with many runs of as many
    lengths, or many "<!--" and nothing to close them, would otherwise be
    read once for every one of them, with every redraw.
    """
    made = []
    code = []
    # The runs of backticks of each length, where they begin: one that ends
    # a code span is the next as long.
    runs = collections.defaultdict(list)
    for run in _TICKS.finditer(text, at):
        runs[run.end() - run.start()].append(run.start())
    # Where each end of HTML was found last, and from where: looked for
    # again only past it.
    found = {}

    def next_end(end, start):
        last = found.get(end)
        if last is not None and last[0] <= start and (last[1] < 0 or start <= last[1]):
            return last[1]
        where = text.find(end, start)
        found[end] = (start, where)
        return where

    resources = _Resources(text)
    literals = _Literals(text, at)
    # The "[" and "![" begun and not yet ended: where each begins, and
    # whether it begins a picture. Those of links below ``inactive`` in it
    # can begin none: they would hold one.
    opened = []
    inactive = 0
    # How many brackets that are no text were read: those of a link's text
    # are its own if as many as one more were when it ends.
    brackets = 0
    # The next token, looked for again only once read past: an address
    # read past it may end far before it.
    token = None
    searched = -1
    unlinked = keep[2] if keep is not None else ()
    passed = 0
    # Those below ``cut`` in ``opened`` begin no link either, but would in
    # the text as it is: kept from it (see ``keep``).
    cut = 0
    while True:
        if searched < 0 or (token is not None and token.start() < at):
            token = _TOKEN.search(text, at)
            searched = at
        until = token.start() if token is not None else len(text)
        if not opened:
            literal_end = literals.first(at, until)
            if literal_end is not None:
                at = literal_end
                continue
        if token is None:
            return made, code
        begin, end = token.span()
        kind = text[begin]
        at = end
        while passed < len(unlinked) and unlinked[passed] <= begin:
            cut = len(opened)
            passed += 1
        if kind == '`':
            same = runs[end - begin]
            after = bisect.bisect_left(same, end)
            if after < len(same):
                at = same[after] + end - begin
                code.append((begin, at))
        elif kind == '<':
            close = _html_end(text, begin, next_end)
            if close is not None and keep is not None and _holds(keep[0], begin, close):
                scheme = _SCHEME_COLON.match(text, begin)
                if scheme is not None and scheme.end() <= close and (opened or not _is_literal(text, begin + 1)):
                    # An address: its ":" as a character reference. One
                    # made a link of as it is that begins after the "<" -
                    # as Markdown reads it, or of the text it has read -
                    # stays one, after it as before.
                    keep[1].append((scheme.end() - 1, '&#58;', 1))
                else:
                    keep[1].append((begin + 1, '&#8203;', 0))
            elif close is not None:
                code.append((begin, close))
                at = close
        elif kind == '[' and footnotes and text.startswith('^', end):
            call = _FOOTNOTE.match(text, begin)
            if (call is not None and call.end() - begin <= 1002
                    and _identifier(text[begin + 2:call.end() - 1]) in footnotes):
                at = call.end()
            else:
                opened.append((begin, False, brackets))
                brackets += 1
        elif kind in '![':
            opened.append((begin, kind == '!', brackets))
            brackets += 1
        elif kind == ']' and opened:
            start, is_picture, before = opened.pop()
            bracketed = brackets != before + 1
            brackets += 1
            held = not is_picture and len(opened) < inactive
            inactive = min(inactive, len(opened))
            kept_from = not is_picture and len(opened) < cut
            cut = min(cut, len(opened))
            if held:
                continue
            link = None
            if text.startswith('(', end):
                link = resources.read(start, is_picture, start + is_picture, begin)
                if link is not None and keep is not None and _holds(keep[0], end, link.end()):
                    keep[1].append((end, '&#8203;', 0))
                    link = None
            if link is None and defined:
                link = _reference(text, start, is_picture, start + is_picture, begin, defined, bracketed)
            if kept_from:
                if link is not None and (not keep[1] or keep[1][-1][0] != end):
                    keep[1].append((end, '&#8203;', 0))
                continue
            if link is not None:
                made.append((link, is_picture, bool(opened)))
                at = link.end()
                if not is_picture:
                    inactive = len(opened)


def _is_literal(text, at):
    """
    Whether Markdown makes a link of an address beginning at ``at`` as it
    reads it, after what is before it - an e-mail address, or one beginning
    with "http" - where no "[" is open.
    """
    if _is_email(text, at):
        return True
    literal = _LITERAL.match(text, at)
    return (literal is not None and literal.group('scheme') is not None
            and _Literals(text, at, False).end(literal) is not None)


def _is_email(text, at):
    """Whether an e-mail address GitHub's Markdown makes a link of as it is begins at ``at``, after what is before it."""
    email = _EMAIL.match(text, at)
    return email is not None and _email_end(text, email.end()) is not None


def _email_end(text, at):
    """
    Where the e-mail address whose "@" is before ``at`` ends - None if it is
    none: its domain has a "." and ends in a letter.
    """
    end = _EMAIL_DOMAIN.match(text, at).end()
    if '.' in text[at:end] and text[end - 1] in _LETTERS:
        return end
    return None


def _kind(char):
    """
    What Markdown takes a character for next to "*", "_" or "~": 1 a space,
    2 punctuation or a symbol, 0 anything else - a letter, say.
    """
    if char in _SPACES:
        return 1
    # One beyond the first 65536 is two halves to micromark, as JavaScript
    # has it: neither punctuation nor a space.
    if char > '\uffff':
        return 0
    return 2 if unicodedata.category(char)[0] in 'PS' else 0


def _identifier(label):
    """A label as Markdown matches it: its spaces and line endings as one space, its case as none."""
    return re.sub(r'[\t\n\r ]+', ' ', label).strip(' ').lower().upper()


def _is_label(label):
    """Whether a link reference definition's label, or a reference's, is one: not only blanks, nor over 999 characters."""
    return label.strip(' \t\n') != '' and len(label) - label.count('\n') <= 999


def _reference(text, start, bang, opening, end, defined, bracketed):
    """
    The link or picture by reference whose "[" is at ``opening`` and "]" at
    ``end`` - None if it is none: as micromark reads it, its label is that
    of one of the note's link reference definitions. After its text, a
    label - "[label]" - or "[]", or nothing that is one. Its text is no
    such label if ``bracketed``: if a bracket that is no text is in it, as
    none is in a definition's label - looked at no further, which a note of
    brackets in brackets would be at every "]".
    """
    spans = {'bang': (start, start + 1) if bang else (-1, -1), 'alt': (opening + 1, end)}
    after = end + 1
    if text.startswith('[', after):
        full = _LABEL.match(text, after)
        if full is not None and _is_label(full.group(1)) and _identifier(full.group(1)) in defined:
            return _Made(start, full.end(), spans)
        if text.startswith('[]', after) and not bracketed and _identifier(text[opening + 1:end]) in defined:
            return _Made(start, after + 2, spans)
        return None
    if not bracketed and _identifier(text[opening + 1:end]) in defined:
        return _Made(start, after, spans)
    return None


class _Literals:
    """
    The addresses in a text that GitHub's Markdown makes links of as they
    are: e-mail addresses, and those beginning with "www.", "http://" or
    "https://". Where one may begin is found at once - unless not to
    ``search`` - whether one does when the text is read up to it.
    """

    def __init__(self, text, at, search=True):
        self.text = text
        found = []
        if search and ('://' in text or 'ww.' in text.lower()):
            found = [(literal.start(), 1, literal) for literal in _LITERAL.finditer(text, at)]
        if search and '@' in text:
            # Tried first where both begin: an e-mail address may take one
            # in.
            found += [(email.start(), 0, email) for email in _EMAIL.finditer(text, at)]
            found.sort(key=lambda candidate: candidate[:2])
        self.found = found
        self.next = 0
        # The domain last read: where it begins, ends, where its last two
        # parts begin and the last "_" in them - the same for each "www."
        # in it.
        self.domain = (-1, -1, -1, -1)

    def first(self, at, until):
        """
        Where the first address that begins from ``at`` on, before
        ``until``, ends - None if none does.
        """
        found = self.found
        while self.next < len(found) and found[self.next][0] < until:
            begin, is_literal, candidate = found[self.next]
            self.next += 1
            if begin < at:
                continue
            end = self.end(candidate) if is_literal else self.email(candidate)
            if end is not None:
                return end
        return None

    def email(self, candidate):
        """Where an e-mail address ends, if it is one."""
        return _email_end(self.text, candidate.end())

    def end(self, candidate):
        """
        Where an address beginning with "www." or "http" ends - None if its
        domain has an "_" in either of its last two parts, or no letter or
        digit follows "http://". The "."s and "_"s it ends with, before only
        such marks, are not the domain's.
        """
        text = self.text
        after = candidate.end()
        start, end, tail, underscore = self.domain
        if not start <= after <= end:
            end = _DOMAIN.match(text, after).end()
            marks = len(text[after:end].rstrip('._'))
            if after + marks < end and _TRAIL.match(text, after + marks):
                end = after + marks
            last = text.rfind('.', after, end)
            tail = text.rfind('.', after, last) + 1 if last >= 0 else after
            tail = max(tail, after)
            underscore = text.rfind('_', tail, end)
            self.domain = start, end, tail, underscore = after, end, tail, underscore
        if underscore >= max(tail, after):
            return None
        if candidate.group('scheme') and _AFTER_SCHEME.match(text, after) is None:
            # After "http://", a letter or digit - or a character neither
            # a space nor punctuation.
            return None
        stop = _LITERAL_END.search(text, after)
        return stop.start() if stop is not None else len(text)


class _Made:
    """A link or a picture Markdown reads: where it is, and its parts."""

    __slots__ = ('begins', 'ends', 'spans')

    def __init__(self, start, end, spans):
        self.begins = start
        self.ends = end
        # (start, end) of each part: "bang", "alt", "angled" or "bare",
        # "title" - (-1, -1) for one it does not have.
        self.spans = spans

    def start(self):
        return self.begins

    def end(self, name=None):
        return self.ends if name is None else self.span(name)[1]

    def span(self, name):
        return self.spans.get(name, (-1, -1))


class _Resources:
    """The addresses of links and pictures in a text, read where Markdown reads them."""

    def __init__(self, text):
        self.text = text
        self.closers = None

    def read(self, start, bang, opening, end):
        """
        The link or picture whose "[" is at ``opening`` and "]" at ``end``,
        if what follows is its address: as micromark reads it.
        """
        text = self.text
        spans = {'bang': (start, start + 1) if bang else (-1, -1), 'alt': (opening + 1, end)}
        at = _GAP.match(text, end + 2).end()
        if text.startswith(')', at):
            spans['bare'] = (at, at)
            return _Made(start, at + 1, spans)
        if text.startswith('<', at):
            address = _ANGLED.match(text, at)
            if address is None:
                return None
            spans['angled'] = address.span(1)
        else:
            address = _RAW.match(text, at)
            if address is None:
                return None
            spans['bare'] = address.span()
        at = address.end()
        close = _CLOSE.match(text, at)
        if close is None:
            gap = _BEFORE_TITLE.match(text, at)
            if gap is None:
                return None
            at = gap.end()
            mark = text[at:at + 1]
            if mark not in ('"', "'", '('):
                return None
            title_end = self.closer(')' if mark == '(' else mark, at + 1)
            if title_end < 0:
                return None
            spans['title'] = (at, title_end + 1)
            close = _CLOSE.match(text, title_end + 1)
            if close is None:
                return None
        return _Made(start, close.end(), spans)

    def closer(self, mark, after):
        """
        Where the first ``mark`` after ``after`` is that no backslash makes
        text of, -1 if none: looked up, so that a title never ended is not
        looked through again from every link.
        """
        if self.closers is None:
            self.closers = {'"': [], "'": [], ')': []}
            for found in _CLOSERS.finditer(self.text):
                if found.group() in self.closers:
                    self.closers[found.group()].append(found.start())
        positions = self.closers[mark]
        at = bisect.bisect_left(positions, after)
        return positions[at] if at < len(positions) else -1


class _Found:
    """A link reference definition, or a picture, its parts read in the text as it is."""

    __slots__ = ('match', 'text')

    def __init__(self, match, text):
        self.match = match
        self.text = text

    def group(self, name):
        start, end = self.match.span(name)
        return None if start < 0 else self.text[start:end]

    def span(self, name):
        return self.match.span(name)


def _name_in_folder(address):
    """
    The file name an address refers to in the folder - "media/x.png" or
    "./media/x.png", spaces and the like %-escaped as Markdown wants them,
    backslash escapes and character references read - or None for any other
    address. A file straight inside the folder only: nothing that climbs out
    of it or goes further in.
    """
    address = _ESCAPED.sub(lambda found: found.group(1) if found.group(1) is not None
                           else html.unescape(found.group(0)), address)
    address = urllib.parse.unquote(address)
    for start in (FOLDER + '/', './' + FOLDER + '/'):
        if address.startswith(start):
            name = address[len(start):]
            if (name and name not in ('.', '..') and not re.search(r'[/\\:\x00]', name)
                    and not name.endswith(('.', ' ')) and not _DEVICE.match(name)):
                return name
    return None


def _data_address(path, info, most):
    """
    The picture at path as a data: address, and how many bytes it has.
    None if it is not a picture of a kind shown, cannot be read, or is no
    longer the file ``info`` - os.stat() - says it is; (None, its size) if it
    has grown past ``most`` bytes since.

    Kept for as long as the file is unchanged - what os.stat() says of it is
    part of what it is kept by - since the preview is drawn again with every
    redraw of its form: the newest kept, up to KEPT_MOST characters of them
    all. Read no further than ``most`` bytes, and only from the file itself:
    put there in place of the picture, a pipe would never be read to its
    end.
    """
    key = (path, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
    with _kept_lock:
        if key in _kept:
            _kept.move_to_end(key)
            return _kept[key], info.st_size
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        handle = os.open(path, flags)
    except (OSError, ValueError):
        return None
    chunks = []
    got = 0
    try:
        opened = os.fstat(handle)
        # Replaced since it was looked at - by a pipe, say.
        if (not stat.S_ISREG(opened.st_mode)
                or (opened.st_size, opened.st_mtime_ns) != (info.st_size, info.st_mtime_ns)):
            return None
        while got <= most:
            chunk = os.read(handle, min(1024 * 1024, most + 1 - got))
            if not chunk:
                break
            chunks.append(chunk)
            got += len(chunk)
    except OSError:
        return None
    finally:
        os.close(handle)
    if got > most:
        return None, got
    data = b''.join(chunks)
    kind = kind_of(data)
    if kind is None:
        return None
    address = 'data:%s;base64,%s' % (_TYPES[kind], base64.b64encode(data).decode('ascii'))
    # Kept only as it was when looked at: one still being written goes
    # again with the next redraw.
    if got == info.st_size:
        with _kept_lock:
            if key not in _kept:
                _kept[key] = address
                _kept.size += len(address)
            _kept.move_to_end(key)
            while _kept.size > KEPT_MOST and len(_kept) > 1:
                _kept.size -= len(_kept.popitem(last=False)[1])
    return address, got


class _Block:
    """
    A block of the note being read (see _Reader): its kind, and what the
    reading needs to know of it.
    """

    __slots__ = ('kind', 'has_child', 'indent', 'fence', 'html', 'lines', 'delimiter', 'text', 'lazy')

    def __init__(self, kind):
        self.kind = kind
        self.has_child = False
        # A list item's: the column what it holds begins in.
        self.indent = 0
        # A fenced block of code's: its fence.
        self.fence = ''
        # A block of HTML's: its kind, 1 to 7 (see _HTML_KINDS).
        self.html = 0
        # A paragraph's: where the text of each of its lines is in the note.
        self.lines = []
        # A table's: whether its next line is the one under its first.
        self.delimiter = False
        # A paragraph's: whether it has text other than the link reference
        # definitions it may begin with - True once known (see has_text()).
        self.text = False
        # Indented code's: whether it began on a line that left a block it
        # did not end - and has had no other line of code since.
        self.lazy = False


# The blocks that hold no others, and of those the ones that take a line as
# it is, whatever it begins with.
_LEAVES = frozenset(('paragraph', 'fence', 'indented', 'html', 'table'))
_TAKE_LINES = frozenset(('fence', 'indented', 'html', 'table'))


class _Reader:
    """
    The note read block by block, as Streamlit's Markdown - micromark, with
    GitHub's extensions - reads it: the way CommonMark describes it, and
    its reference implementation reads it, line by line. Quotes, list items
    and footnotes hold other blocks: what a line says in one is what is left
    once the markers and indentation of the blocks it is in are taken off,
    counted in columns, a tab going on to the next fourth. A paragraph goes
    on, lazily, with a line that is in none of them, but would be text in
    it. Where micromark reads a note otherwise than the reference does, it
    is followed: what a quote, list item or footnote holds is read anew
    once a line is not in it, and so may begin a list at any number, an
    empty list item or a block of HTML of the last kind. But a list item
    that would not end a paragraph the line goes on with ends none in a
    quote, list item or footnote it begins on that line either - nor after
    indented code. Tables, footnotes and tasks are GitHub's, as micromark
    has them.

    ``regions`` is what comes of it: the text Markdown reads for what is
    within a line - pictures among it - of each paragraph, heading and cell
    of a table, as (lines, is_paragraph). ``lines`` are (start, end) offsets
    in the note, one pair per line, without the markers and indentation
    before it. All else is code, HTML, a rule, or markers.
    """

    def __init__(self, note):
        self.note = note
        self.regions = []
        self.stack = [_Block('document')]
        self.empty_left = False
        # The labels of the note's footnotes (see _identifier()).
        self.footnotes = set()
        self.lines = note.split('\n')
        self.at = 0
        for self.index, line in enumerate(self.lines):
            self.read(line)
            self.at += len(line) + 1
        while len(self.stack) > 1:
            self.close()

    # Where the line is read: ``offset`` in it, ``column`` - and whether a
    # tab before it is only partly read.

    def look(self):
        """Finds the next character on the line that is neither a space nor a tab."""
        line = self.line
        at = self.offset
        if self.looked <= at <= self.nonspace:
            # Found already, from before where the line is read.
            self.indent = self.nonspace_column - self.column
            return
        self.looked = at
        column = self.column
        end = len(line)
        while at < end:
            char = line[at]
            if char == ' ':
                column += 1
            elif char == '\t':
                column += 4 - column % 4
            else:
                break
            at += 1
        self.nonspace = at
        self.nonspace_column = column
        self.indent = column - self.column
        self.blank = at == end

    def advance(self, count, columns=False):
        """Reads on by ``count`` characters - or columns, which may be part of a tab."""
        line = self.line
        end = len(line)
        while count > 0 and self.offset < end:
            if line[self.offset] == '\t':
                to_tab = 4 - self.column % 4
                if columns:
                    self.partial = to_tab > count
                    step = min(to_tab, count)
                    self.column += step
                    if not self.partial:
                        self.offset += 1
                    count -= step
                else:
                    self.partial = False
                    self.column += to_tab
                    self.offset += 1
                    count -= 1
            else:
                self.partial = False
                self.offset += 1
                self.column += 1
                count -= 1

    def to_nonspace(self):
        """Reads on to what look() found."""
        self.offset = self.nonspace
        self.column = self.nonspace_column
        self.partial = False

    def read(self, line):
        """Reads one line of the note."""
        self.line = line
        self.offset = self.column = 0
        self.partial = False
        self.looked = self.nonspace = -1
        self.footnote_indent = False
        stack = self.stack
        matched = 1
        for block in stack[1:]:
            self.look()
            going_on = self.goes_on(block)
            if going_on is None:
                self.close()        # the fence this line closes
                return
            if not going_on:
                break
            matched += 1
        self.matched = matched
        self.all_closed = matched == len(stack)
        container = stack[matched - 1]
        # How deep in others a block that begins with the line is.
        self.depth = matched
        # Whether the line leaves a quote, list item or footnote that it
        # does not end: one it is not in - or an item that began empty,
        # which micromark ends only with the line after the blank ones.
        self.leaves = self.empty_left or any(block.kind in ('quote', 'item', 'footnote')
                                             for block in stack[matched:])
        self.empty_left = not line.strip(' \t') and (
            self.empty_left or (matched < len(stack) and stack[matched].kind == 'item'
                                and not stack[matched].has_child))
        # Whether the line would go on with a paragraph: a list item that
        # begins with it ends the paragraph only if it is not empty, and is
        # numbered 1 if numbered - and so does one in a quote, list item or
        # footnote that ends the paragraph on the same line, as micromark
        # reads it. And as it reads it, so does one after indented code -
        # unless that began on a line that left a block, and has had no
        # other line since.
        self.interrupting = (container.kind == 'paragraph'
                             or (matched == len(stack) - 1 and stack[-1].kind == 'indented'
                                 and not stack[-1].lazy))
        if container.kind in _TAKE_LINES:
            self.take(container)
            return
        while True:
            self.look()
            if self.indent < 4 and (self.blank or line[self.nonspace] not in _MAYBE_BLOCK):
                self.to_nonspace()
                break
            begun = self.begin(container)
            if begun is None:
                self.to_nonspace()
                break
            if begun is True:
                return              # the line is the block's that begins with it
            container = begun       # one that holds others: read on in it
            self.depth += 1
        tip = stack[-1]
        if not self.all_closed and not self.blank and tip.kind == 'paragraph':
            if self.table_begins():
                # The first row of a table on a line the paragraph would go
                # on with lazily: micromark begins it where the paragraph
                # is, if the line under it is in all its blocks.
                self.close()
                self.all_closed = True
                self.open_table()
            else:
                tip.lines.append((self.at + self.offset, self.at + len(line)))
            return
        self.close_unmatched()
        container = stack[-1]
        if container.kind == 'paragraph':
            if self.table_begins():
                self.close()
                if self.indent < 4 and self.html_kind(self.nonspace) == 7:
                    # As micromark reads it: the table ends the paragraph,
                    # then the line is read anew - and is HTML.
                    self.add('html').html = 7
                else:
                    self.open_table()
            else:
                container.lines.append((self.at + self.offset, self.at + len(line)))
        elif not self.blank:
            if self.table_begins():
                self.open_table()
            else:
                self.add('paragraph').lines.append((self.at + self.offset, self.at + len(line)))

    def goes_on(self, block):
        """
        Whether the line goes on with a block it is in, read past its
        markers if it does - None if it is the fence that closes the block.
        """
        kind = block.kind
        line = self.line
        after_footnote = self.footnote_indent
        self.footnote_indent = False
        if kind == 'quote':
            if self.indent <= 3 and line.startswith('>', self.nonspace):
                self.to_nonspace()
                self.advance(1)
                if line.startswith((' ', '\t'), self.offset):
                    self.advance(1, True)
                return True
            return False
        if kind == 'item':
            if self.blank:
                # An item that begins with an empty line ends with the next.
                if not block.has_child:
                    return False
                self.to_nonspace()
                return True
            if self.indent >= block.indent:
                self.advance(block.indent, True)
                return True
            return False
        if kind == 'footnote':
            if self.blank:
                self.to_nonspace()
                return True
            if self.indent >= 4:
                self.advance(4, True)
                self.footnote_indent = True
                return True
            # As micromark reads it: if what was read last is the four
            # columns of a footnote this one is in - no space after them -
            # the line goes on with this one as well, and so with one in it.
            if after_footnote and self.indent == 0:
                self.footnote_indent = True
                return True
            return False
        if kind == 'paragraph':
            return not self.blank
        if kind == 'fence':
            if self.indent <= 3:
                closing = _FENCE_CLOSES.match(line, self.nonspace)
                if (closing and closing.group(1)[0] == block.fence[0]
                        and len(closing.group(1)) >= len(block.fence)):
                    return None
            return True
        if kind == 'indented':
            return self.blank or self.indent >= 4
        if kind == 'html':
            return not (self.blank and block.html >= 6)
        if kind == 'table':
            if block.delimiter:
                return True
            return not (self.blank or self.indent >= 4 or self.begins_block())
        return False

    def begins_block(self):
        """Whether the line begins a block other than a paragraph: which ends a table."""
        line = self.line
        at = self.nonspace
        char = line[at]
        if char == '>':
            return True
        if char == '#':
            return bool(_ATX.match(line, at))
        if char in '`~':
            return bool(_FENCE_OPENS.match(line, at))
        if char == '<':
            return bool(self.html_kind(at))
        if char == '[':
            return _footnote(line, at) is not None
        if char in '*-_' and _RULE.match(line, at):
            return True
        marker = _MARKER.match(line, at)
        return bool(marker and (marker.end() == len(line) or line[marker.end()] in ' \t'))

    def html_kind(self, at):
        """The kind of block of HTML the line begins at ``at`` - 0 for none."""
        line = self.line
        for kind, (opens, _closes) in enumerate(_HTML_KINDS, 1):
            if opens.match(line, at):
                return kind
        return 0

    def begin(self, container):
        """
        A block that begins where the line is read: True if it holds no
        others - the line is its - or the block, which may hold others; None
        if none begins.
        """
        line = self.line
        at = self.nonspace
        char = '' if self.blank else line[at]
        shallow = self.depth <= _DEEPEST
        if self.indent < 4:
            if char == '>' and shallow:
                self.to_nonspace()
                self.advance(1)
                if line.startswith((' ', '\t'), self.offset):
                    self.advance(1, True)
                return self.add('quote')
            if char == '#' and _ATX.match(line, at):
                self.heading(_ATX.match(line, at).end())
                return True
            if char in '`~':
                fence = _FENCE_OPENS.match(line, at)
                if fence:
                    self.add('fence').fence = fence.group(0)
                    return True
            if char == '<':
                kind = self.html_kind(at)
                # The last kind does not end a paragraph the line would go
                # on with.
                if kind and (kind < 7 or container.kind != 'paragraph'):
                    tip = self.stack[-1]
                    if kind == 7 and not self.all_closed and tip.kind == 'paragraph':
                        # On a line the paragraph would go on with lazily,
                        # micromark begins it where the paragraph is: it
                        # goes on only with lines in all the blocks the
                        # paragraph is in.
                        self.close()
                        self.all_closed = True
                        self.stack[-1].has_child = True
                        self.stack.append(_Block('html'))
                        self.stack[-1].html = kind
                        return True
                    self.add('html').html = kind
                    closes = _HTML_KINDS[kind - 1][1]
                    if closes is not None and closes.search(line, at):
                        self.close()
                    return True
            if (char in '=-' and container.kind == 'paragraph' and _SETEXT.match(line, at)
                    and self.has_text(container)):
                self.close()        # the paragraph is the heading's text
                return True
            if char in '*-_' and _RULE.match(line, at):
                self.add(None)
                return True
            if shallow:
                item = self.item(container)
                if item is not None:
                    return item
                if char == '[':
                    footnote = _footnote(line, at)
                    if footnote is not None:
                        self.footnotes.add(_identifier(line[at + 2:footnote - 2]))
                        self.to_nonspace()
                        self.advance(footnote - at)
                        # The spaces after it are its: what follows is no
                        # code, however far it is indented.
                        self.look()
                        self.to_nonspace()
                        return self.add('footnote')
        elif not self.blank and self.stack[-1].kind != 'paragraph':
            self.add('indented').lazy = self.leaves and self.depth == self.matched
            return True
        return None

    def heading(self, start):
        """A heading of "#"s: its text, from ``start`` on, without those that close it."""
        self.add(None)
        line = self.line
        end = len(line)
        if line[start:].strip(' \t').strip('#') == '':
            return
        # Without the "#"s that close it, after a space.
        end = len(line.rstrip(' \t'))
        closed = len(line[:end].rstrip('#'))
        if closed < end and line[closed - 1] in ' \t':
            end = len(line[:closed].rstrip(' \t'))
        if start < end:
            self.regions.append(([(self.at + start, self.at + end)], False))

    def item(self, container):
        """The list item that begins where the line is read, or None."""
        line = self.line
        at = self.nonspace
        marker = _MARKER.match(line, at)
        if marker is None:
            return None
        end = marker.end()
        if end < len(line) and line[end] not in ' \t':
            return None
        # A paragraph the line would go on with ends only with an item that
        # is not empty - one of a numbered list only if numbered 1.
        if self.interrupting:
            if marker.group(1) not in (None, '1') or not line[end:].strip(' \t'):
                return None
        indent = self.indent
        self.to_nonspace()
        self.advance(end - at, True)
        column, offset = self.column, self.offset
        while True:
            self.advance(1, True)
            if not (self.column - column < 5 and line.startswith((' ', '\t'), self.offset)):
                break
        spaces = self.column - column
        if spaces >= 5 or spaces < 1 or self.offset >= len(line):
            # Code after the marker, or nothing: what the item holds begins
            # one column after it.
            spaces = 1
            self.column, self.offset, self.partial = column, offset, False
            if line.startswith((' ', '\t'), offset):
                self.advance(1, True)
        block = self.add('item')
        block.indent = indent + end - at + spaces
        return block

    def has_text(self, paragraph):
        """
        Whether a paragraph has text other than the link reference
        definitions it may begin with: micromark reads them as part of it,
        but makes a heading only of text.
        """
        if not paragraph.text:
            # Not looked through: one that does not begin with "[" has.
            paragraph.text = (self.note[paragraph.lines[0][0]] != '['
                              or bool(_after_definitions('\n'.join(
                                  self.note[start:end] for start, end in paragraph.lines)).strip()))
        return paragraph.text

    def table_begins(self):
        """
        Whether the line is the first of a table: the next one, in the same
        blocks, is the line under it, which makes as many columns.
        """
        if self.indent > 3 or self.index + 1 >= len(self.lines):
            return False
        header = self.line[self.offset:]
        following = self.lines[self.index + 1]
        # A pipe alone is no row.
        if '-' not in following or header.strip(' \t') == '|':
            return False
        state = (self.line, self.offset, self.column, self.partial, self.nonspace,
                 self.nonspace_column, self.indent, self.blank, self.looked, self.footnote_indent)
        try:
            self.line = following
            self.offset = self.column = 0
            self.partial = False
            self.looked = self.nonspace = -1
            self.footnote_indent = False
            for block in self.stack[1:]:
                if block.kind in _LEAVES:
                    break
                self.look()
                if not self.goes_on(block):
                    return False
            self.look()
            if self.blank or self.indent > 3:
                return False
            under = following[self.nonspace:]
            # The line under a heading, or a list item, before a table.
            if _SETEXT.match(under) or re.match(r'[*+-][ \t]+[^ \t]', under):
                return False
            return bool(_DELIMITER.match(under)) and _cells(header) == _cells(under)
        finally:
            (self.line, self.offset, self.column, self.partial, self.nonspace,
             self.nonspace_column, self.indent, self.blank, self.looked, self.footnote_indent) = state

    def open_table(self):
        """A table that begins with the line: its first row."""
        self.add('table').delimiter = True
        self.row()

    def take(self, block):
        """A line of a block that takes it as it is: code, HTML or a row of a table."""
        if block.kind == 'indented':
            if not self.blank:
                block.lazy = False
        elif block.kind == 'html':
            closes = _HTML_KINDS[block.html - 1][1]
            if closes is not None and closes.search(self.line, self.offset):
                self.close()
        elif block.kind == 'table':
            if block.delimiter:
                block.delimiter = False
            else:
                self.look()
                self.to_nonspace()
                self.row()

    def row(self):
        """The cells of a row of a table, from where the line is read: GFM reads each apart."""
        line = self.line
        start = self.offset
        end = len(line)
        while end > start and line[end - 1] in ' \t':
            end -= 1
        for start, end in _split(line, start, end):
            self.cell(start, end)

    def cell(self, start, end):
        line = self.line
        while start < end and line[start] in ' \t':
            start += 1
        while end > start and line[end - 1] in ' \t':
            end -= 1
        if start < end:
            self.regions.append(([(self.at + start, self.at + end)], False))

    def add(self, kind):
        """
        A block that begins with the line, in the one it is read in: those
        it is not in are closed, and a paragraph it ends. None for one that
        ends with the line - a heading or a rule.
        """
        self.close_unmatched()
        while self.stack[-1].kind in _LEAVES:
            self.close()
        self.stack[-1].has_child = True
        if kind is None:
            return None
        block = _Block(kind)
        self.stack.append(block)
        return block

    def close_unmatched(self):
        """Closes the blocks the line is not in, once."""
        if not self.all_closed:
            while len(self.stack) > self.matched:
                self.close()
            self.all_closed = True

    def close(self):
        """Closes the innermost block: a paragraph's text is a region."""
        block = self.stack.pop()
        if block.kind == 'paragraph' and block.lines:
            self.regions.append((block.lines, True))


def _footnote(line, at):
    """
    Where the "[^label]:" of a footnote that begins at ``at`` ends - None if
    none does: its label has at most 999 characters.
    """
    footnote = _FOOTNOTE.match(line, at)
    if footnote is None or footnote.end() - at > 1002 or not line.startswith(':', footnote.end()):
        return None
    return footnote.end() + 1


def _after_definitions(text):
    """The text of a paragraph after the link reference definitions it may begin with."""
    at = 0
    while True:
        definition = _DEFINITION.match(text, at)
        if definition is None or not _is_label(definition.group('label')):
            return text[at:]
        at = definition.end()


def _split(row, start, end):
    """
    The cells of a row of a table, from ``start`` to ``end`` in it, as
    (start, end) - without the pipes at its ends, which part no cells.
    """
    while end > start and row[end - 1] in ' \t':
        end -= 1
    while start < end and row[start] in ' \t':
        start += 1
    if start < end and row[start] == '|':
        start += 1
    pipes = [pipe.start() for pipe in _PIPE.finditer(row, start, end) if pipe.group() == '|']
    if pipes and pipes[-1] == end - 1:
        end -= 1
        pipes.pop()
    cells = []
    for pipe in pipes:
        cells.append((start, pipe))
        start = pipe + 1
    cells.append((start, end))
    return cells


def _cells(row):
    """How many cells a row of a table has."""
    return len(_split(row, 0, len(row)))


def _html_end(text, begin, next_end):
    """
    Where HTML or an address in angle brackets that begins at ``begin``, at
    a "<", ends - or None, where none does. A comment ("<!--" to "-->",
    "<!-->" being one as well), an instruction ("<?" to "?>"), CDATA and a
    declaration ("<!" and a letter, to ">") end where their end is next
    found, by ``next_end(end, start)``; a tag and an address are _INLINE.
    """
    for opener, end, skip in (('<!--', '-->', 2), ('<?', '?>', 2), ('<![CDATA[', ']]>', 9)):
        if text.startswith(opener, begin):
            where = next_end(end, begin + skip)
            return None if where < 0 else where + len(end)
    if text.startswith('<!', begin) and text[begin + 2:begin + 3].isascii() \
            and text[begin + 2:begin + 3].isalpha():
        where = next_end('>', begin + 2)
        return None if where < 0 else where + 1
    tag = _INLINE.match(text, begin)
    return tag.end() if tag else None


# ---------------------------------------------------------------------------
# Moving the data file.
# ---------------------------------------------------------------------------

# What a system puts into a folder by itself: a Mac's .DS_Store and the ._
# files it keeps beside others on a disk not its own, Windows' Thumbs.db and
# desktop.ini.
_SYSTEM = re.compile(r'(?i)(?:\.DS_Store|\._.*|Thumbs\.db|desktop\.ini)\Z', re.DOTALL)


def _move_one(source, target, name):
    """
    One of the pictures to the new folder (see move_beside()): whether it
    went - or was a copy of the one there, and is gone.
    """
    if os.path.lexists(target) and _SYSTEM.match(name) and os.path.isfile(source):
        os.remove(source)
        return True
    if not os.path.lexists(target):
        shutil.move(source, target)
        return True
    if not os.path.isfile(source):
        return False
    if os.path.exists(target):
        # Read and closed before it is removed: Windows removes no file
        # that is open.
        with open(source, 'rb') as picture:
            data = picture.read()
        if not _same_content(target, data):
            return False
        os.remove(source)
        return True
    shutil.move(source, target)
    return True


def move_beside(old_data_file, new_data_file):
    """
    Takes the pictures along when the data file moves to another directory:
    the notes refer to them relative to it. Where the new directory has a
    folder of pictures already, they are added to it one by one; a picture
    there under the same name stays, and so does the one here, unless the
    two are the same.

    What the system puts into a folder of its own accord - a Mac's
    .DS_Store, Windows' Thumbs.db - goes along as well, but is never said to
    be left behind: where the new folder has its own, the old one is
    dropped. Nobody put it there, and nobody wants to hear of it.

    :return: The names of the pictures left behind, because the new folder
        has a different one under the same name - empty when all went.
    :raises OSError: A picture could not be moved; those before it were.
        It names the picture, as Windows' copying of a file does not.
    """
    old = folder_beside(old_data_file)
    new = folder_beside(new_data_file)
    if not os.path.isdir(old):
        return []
    # The same folder by another path - through a symbolic link, or in other
    # capitals where the file system ignores them, as a Mac's and Windows'
    # do: every picture would be found "there already" and, being the very
    # same file, removed as a copy.
    if os.path.abspath(old) == os.path.abspath(new) or (
            os.path.exists(new) and os.path.samefile(old, new)):
        return []
    if not os.path.exists(new):
        shutil.move(old, new)
        return []
    left = []
    for name in sorted(os.listdir(old)):
        source = os.path.join(old, name)
        target = os.path.join(new, name)
        try:
            if not _move_one(source, target, name):
                left.append(name)
        except OSError as error:
            if error.filename is None:
                error.filename, error.filename2 = source, target
            raise
    if not left:
        try:
            os.rmdir(old)
        except OSError:
            pass
    return left
