"""
The behaviour that turns the notes field into a Markdown editor.

A note is Markdown, and until now the field it was typed into knew nothing
about that: Enter in the middle of a list ended the list, Tab jumped to the
next control, and the source was one undifferentiated wall of grey. This adds
the three things that make writing Markdown bearable - lists that carry on by
themselves, Tab that indents, and colour that tells the markers apart from
the text.

WHY THIS IS JAVASCRIPT, AND WHY IT LIVES IN A STRING
----------------------------------------------------
Streamlit's text_area is a plain <textarea> in the browser. Nothing Python
can do at redraw time changes what a keystroke does inside it, so the
behaviour has to run in the page.

Streamlit strips <script> out of st.markdown, so it is delivered through
st.components.v1.html(), which renders an iframe. That iframe is sandboxed
with allow-same-origin, which is what lets the script reach back into the
page that hosts it and find the real textarea. Verified rather than assumed;
if a future Streamlit drops that permission the editor quietly stops
enhancing anything and the field goes back to being an ordinary text box,
which is the right way for this to fail.

The script is a string here rather than a .js file beside it because of the
Windows build. A frozen build contains the modules PyInstaller can see by
following imports; a data file has to be listed separately in
TimeControl.spec and copied by hand, and issue #556 was exactly that kind of
omission - silent, and only visible on the one platform that is hardest to
try. A string in a module cannot be left behind.

HOW AN EDIT IS MADE
-------------------
Never by assigning to textarea.value. Streamlit's field is a React component
that holds its own copy of the text; an assignment changes what is on screen
and nothing else, and the note would save as though the typing had never
happened. document.execCommand('insertText') performs a real edit instead -
the browser moves the caret, keeps the undo history, and raises the input
event React is listening for. It is deprecated and universally implemented,
and there is no replacement that does the same job.

WHY THE HIGHLIGHTING ONLY CHANGES COLOUR
----------------------------------------
The colour comes from a second element sitting exactly behind the textarea,
holding the same text marked up, with the textarea's own glyphs made
transparent. That only works while both agree on where every character is.
Bold or italic in the overlay would move the characters after it on that
line, and the caret - drawn by the textarea, which does not know - would
drift further from the text the further along the line you typed. So
headings, emphasis and code are told apart by colour, and the markers
themselves are dimmed rather than restyled.

Colour alone is not quite enough to keep them in step, though. The textarea
holds the note as one run of text, the overlay as many elements - one per
marker and per marked word - and WebKit, the engine of the Mac app, applies
kerning and ligatures within a run but never across the edge of an element.
So at every marker the overlay set the rest of the line a little differently
from the textarea, and the caret drifted off the text it was typing into.
Both therefore have kerning and ligatures turned off: every character then
takes the same room in each, whatever its neighbours.

THE SPELL CHECK
---------------
Issue #688. Every word the user's own list of known words does not hold is
underlined - by the overlay, with a wavy line, which like the colours moves
nothing. The list is tt/known_words.py's, one per language the interface
comes in, and it starts empty: the user adds a word with a right click on it,
to the language it belongs to. The same menu offers the known words that are
one or two letters away, grouped by language, the interface's own first.

Code, web and mail addresses, and the Markdown markers are not checked, nor
are single letters or anything that touches a digit.

The list comes from Python with every redraw. A word added on the page goes
back the only way a page can reach Python - through a Streamlit text field
the user never sees, whose value Streamlit sends with the redraw it starts -
and is written into the file there (render_markdown_editor() in
sl/SL_Menu.py). Until the file brings it back, the page uses it already.

THE WORD SUGGESTIONS
--------------------
Issue #689. While a word is typed, a list under it offers the known words it
is the beginning of - once it has three letters, and only where the spell
check reads, so not in code or in an address. The arrow keys pick one, Enter
puts it in place of what was typed, and Escape closes the list. Until an
arrow key has picked one, Enter is what it always is - a new line, or the
next item of a list: a note is prose, and most lines end in a word that some
longer one begins with.
"""

import json

# Two spaces. Markdown's own nesting unit for list items, and the one thing
# that indents identically wherever the note is later read - a tab character
# is eight columns in some viewers and four in others.
INDENT = '  '


# ---------------------------------------------------------------------------
# The part with no browser in it.
#
# Everything here is text in, text out: what a key should do to a string and
# a caret position, and how to mark that string up. Kept apart from the DOM
# work below so that tests/test_markdown_editor.py can run it under node and
# check the answers - the wiring underneath needs a browser and a running
# Streamlit, this does not.
# ---------------------------------------------------------------------------

_PURE_JS = r"""
var TC_INDENT = "__INDENT__";

function tcLineStart(text, pos) {
  var i = text.lastIndexOf("\n", pos - 1);
  return i < 0 ? 0 : i + 1;
}

function tcLineEnd(text, pos) {
  var i = text.indexOf("\n", pos);
  return i < 0 ? text.length : i;
}

/* What kind of list item a line is, if any.

   `prefix` is everything the reader of the note will not see as content -
   the indentation, the marker and the space after it. `next` is what the
   line below has to start with to belong to the same list. */
function tcListMarker(line) {
  var m = line.match(/^([ \t]*)([-*+])([ \t]+)(\[[ xX]\][ \t]+)?([\s\S]*)$/);
  if (m) {
    return {
      kind: "bullet",
      indent: m[1],
      prefix: m[1] + m[2] + m[3] + (m[4] || ""),
      body: m[5],
      /* A ticked box carries on as an empty one. Repeating "[x] " would
         announce the next thing as done before it has been written. */
      next: m[1] + m[2] + m[3] + (m[4] ? "[ ] " : "")
    };
  }
  m = line.match(/^([ \t]*)(\d+)([.)])([ \t]+)([\s\S]*)$/);
  if (m) {
    return {
      kind: "ordered",
      indent: m[1],
      prefix: m[1] + m[2] + m[3] + m[4],
      body: m[5],
      next: m[1] + (parseInt(m[2], 10) + 1) + m[3] + m[4]
    };
  }
  m = line.match(/^([ \t]*)((?:>[ \t]?)+)([\s\S]*)$/);
  if (m) {
    return {
      kind: "quote",
      indent: m[1],
      prefix: m[1] + m[2],
      body: m[3],
      next: m[1] + m[2]
    };
  }
  return null;
}

/* What pressing Enter should do.

   Returns null to mean "nothing special - let the browser insert its own
   newline", or {select: [from, to], insert: "..."} for an edit to make in
   its place. */
function tcEnterAction(text, selStart, selEnd) {
  if (selStart !== selEnd) {
    return null;      /* replacing a selection is the browser's own business */
  }
  var ls = tcLineStart(text, selStart);
  var le = tcLineEnd(text, selStart);
  var marker = tcListMarker(text.slice(ls, le));
  if (!marker) {
    return null;
  }
  if (selStart < ls + marker.prefix.length) {
    /* The caret is in the marker itself, or in front of it. Enter there
       pushes the item down a line; carrying the marker along as well would
       write a second one in front of the first. */
    return null;
  }
  if (marker.body.trim() === "") {
    /* An item with nothing in it. Enter there means "I am done with the
       list" - or, one level in, "I am done with this level". */
    if (marker.indent.length) {
      var less = marker.indent.startsWith(TC_INDENT)
        ? marker.indent.slice(TC_INDENT.length)
        : marker.indent.replace(/^[ \t]/, "");
      var shortened = less + text.slice(ls + marker.indent.length, le);
      return {select: [ls, le], insert: shortened,
              caret: ls + shortened.length};
    }
    return {select: [ls, le], insert: "", caret: ls};
  }
  return {select: [selStart, selStart], insert: "\n" + marker.next};
}

/* What pressing Tab, or Shift+Tab, should do. */
function tcIndentAction(text, selStart, selEnd, outdent) {
  var ls = tcLineStart(text, selStart);
  var le = tcLineEnd(text, selEnd);
  var oneLine = ls === tcLineStart(text, selEnd);

  if (!outdent && selStart === selEnd && oneLine) {
    var marker = tcListMarker(text.slice(ls, le));
    var inTheMargin = marker
      ? selStart <= ls + marker.prefix.length
      : selStart <= ls + text.slice(ls, le).match(/^[ \t]*/)[0].length;
    if (!inTheMargin) {
      /* Mid-word: an indent here is just a wider space, the way Tab behaves
         in any editor that does not know what the line means. */
      return {select: [selStart, selStart], insert: TC_INDENT,
              caret: selStart + TC_INDENT.length};
    }
  }

  var block = text.slice(ls, le);
  var moved = 0;
  var lines = block.split("\n").map(function (line) {
    if (outdent) {
      var m = line.match(/^(?: {1,__WIDTH__}|\t)/);
      if (!m) {
        return line;
      }
      moved -= m[0].length;
      return line.slice(m[0].length);
    }
    if (line === "") {
      /* Indenting nothing would leave trailing spaces behind on a blank
         line, which some Markdown readers turn into a line break. */
      return line;
    }
    moved += TC_INDENT.length;
    return TC_INDENT + line;
  });
  var replacement = lines.join("\n");
  if (replacement === block) {
    return null;
  }
  var firstLineMoved = outdent
    ? -Math.min(TC_INDENT.length, block.match(/^(?: *|\t)/)[0].length)
    : (block.split("\n")[0] === "" ? 0 : TC_INDENT.length);
  return {
    select: [ls, le],
    insert: replacement,
    /* Keep hold of whatever was selected, so Tab can be pressed twice. */
    selectAfter: selStart === selEnd
      ? [Math.max(ls, selStart + firstLineMoved),
         Math.max(ls, selStart + firstLineMoved)]
      : [Math.max(ls, selStart + firstLineMoved), le + moved]
  };
}

/* ---- the colours ------------------------------------------------------ */

function tcEscape(text) {
  return text.replace(/&/g, "&amp;").replace(/</g, "&lt;")
             .replace(/>/g, "&gt;");
}

function tcRun(text, cls) {
  return cls ? '<span class="' + cls + '">' + tcEscape(text) + "</span>"
             : tcEscape(text);
}

/* An asterisk followed by a variation selector (U+FE0E, U+FE0F) or the
   enclosing keycap (U+20E3) is the start of an emoji, the keycap asterisk,
   and not a marker. Cut there, the overlay drew a bare asterisk and a box
   where the textarea draws one keycap, and everything after it on the line
   was out of step with the caret. Hence the lookahead on the two openers.

   An underscore inside a word marks nothing, as in CommonMark and in the
   preview: snake_case and an address with two underscores in it are not
   emphasis - and so not checked piece by piece as words (issue #688).
   Hence the lookbehind on the underscore openers and the lookahead after
   their closers. */
var TC_INLINE = /(`+)([\s\S]*?)\1|(\*\*|(?<![\p{L}\p{N}_])__)(?![\uFE0E\uFE0F\u20E3])([\s\S]+?)\3(?!(?<=_)[\p{L}\p{N}])|(~~)([\s\S]+?)\5|(\*|(?<![\p{L}\p{N}_])_)(?![\uFE0E\uFE0F\u20E3])([^*_\n]+?)\7(?!(?<=_)[\p{L}\p{N}])|(\[)([^\]\n]*)(\]\()([^)\n]*)(\))/gu;

/* Inline markup, on one line, as a string of <span>s.

   Markers get their own class so they can be dimmed: what is wanted at a
   glance is the text, with the asterisks and brackets fading into the
   background rather than competing with it. */
function tcInline(line, index, probe, from) {
  var out = "";
  var at = 0;
  var m;
  TC_INLINE.lastIndex = 0;
  while ((m = TC_INLINE.exec(line)) !== null) {
    if (m.index > at) {
      out += tcSpellRun(line.slice(at, m.index), "", index, probe, from + at);
    }
    if (m[1] !== undefined) {
      out += tcRun(m[1], "tcm") + tcRun(m[2], "tcc") + tcRun(m[1], "tcm");
    } else if (m[3] !== undefined) {
      out += tcRun(m[3], "tcm") + tcSpellRun(m[4], "tcb", index, probe, from + m.index + m[3].length)
           + tcRun(m[3], "tcm");
    } else if (m[5] !== undefined) {
      out += tcRun(m[5], "tcm") + tcSpellRun(m[6], "tcs", index, probe, from + m.index + m[5].length)
           + tcRun(m[5], "tcm");
    } else if (m[7] !== undefined) {
      out += tcRun(m[7], "tcm") + tcSpellRun(m[8], "tci", index, probe, from + m.index + m[7].length)
           + tcRun(m[7], "tcm");
    } else {
      out += tcRun(m[9], "tcm") + tcSpellRun(m[10], "tcl", index, probe, from + m.index + m[9].length)
           + tcRun(m[11], "tcm") + tcRun(m[12], "tcu") + tcRun(m[13], "tcm");
    }
    at = m.index + m[0].length;
  }
  return out + tcSpellRun(line.slice(at), "", index, probe, from + at);
}

/* The whole note, marked up line by line.

   Line by line because that is the only reading that cannot lose track: a
   note is edited while it is half-written, and a construction that spans
   lines is as often unfinished as it is wrong. The one exception is the
   fenced code block, which is too useful to leave out and can be followed
   with a single flag.

   `index` is the spell check's, from tcKnownIndex(), or nothing for no spell
   check: the words it does not know are wrapped in a span of their own, so
   they can be underlined. Code, addresses and the markers are not checked.

   `probe`, if there is one, is {at: a position in the note}, and is given
   the part the spell check reads that the position is in, as {text, start},
   in `run` - for the word suggestions (issue #689), which are offered where
   words are checked and nowhere else. */
function tcHighlight(text, index, probe) {
  var fenced = false;
  var from = 0;
  var lines = text.split("\n").map(function (line) {
    var start = from;
    from += line.length + 1;
    var fence = line.match(/^([ \t]*)(```+|~~~+)([\s\S]*)$/);
    if (fence) {
      fenced = !fenced;
      return tcRun(fence[1], "") + tcRun(fence[2], "tcm")
           + tcRun(fence[3], "tcc");
    }
    if (fenced) {
      return tcRun(line, "tcc");
    }
    var heading = line.match(/^([ \t]*)(#{1,6})([ \t]+)([\s\S]*)$/);
    if (heading) {
      return tcRun(heading[1], "") + tcRun(heading[2] + heading[3], "tcm")
           + tcSpellRun(heading[4], "tch", index, probe,
                        start + heading[1].length + heading[2].length + heading[3].length);
    }
    if (/^[ \t]*(?:[-*_][ \t]*){3,}$/.test(line) && line.trim() !== "") {
      return tcRun(line, "tcm");
    }
    var marker = tcListMarker(line);
    if (marker) {
      var body = tcInline(marker.body, index, probe, start + marker.prefix.length);
      var rest = marker.kind === "quote"
        ? '<span class="tcq">' + body + "</span>"
        : body;
      return tcRun(marker.prefix, "tcm") + rest;
    }
    return tcInline(line, index, probe, start);
  });
  /* A trailing empty line has no height of its own; without this the
     overlay ends a line short of the textarea and the last line of a long
     note scrolls out of step. */
  return lines.join("\n") + "\n";
}

/* ---- the spell check (issue #688) -------------------------------------- */

/* What is checked: runs of letters, with apostrophes inside a word. A run
   that touches a digit or an underscore belongs to something else - a
   version number, an identifier - and is left alone, and so is everything
   inside a web or mail address. A word starts at a letter, so the selector
   an emoji carries (U+FE0F) stays with the emoji. And it is checked only if
   it is one by tt/known_words.py's rule (tcIsWord()), so that a word offered
   for the list is one the list takes; a test keeps the two in step. */
var TC_WORDISH = /[\p{L}\p{M}\p{N}_'\u2019]+/gu;
var TC_MAX_WORD = 64;     /* known_words.MAX_LENGTH */
var TC_WORD = /^\p{L}\p{M}*(?:\p{L}\p{M}*|['\u2019](?=\p{L}))*$/u;

/* Whether something is a word by the rule tt/known_words.py stores by: a
   letter, then letters and their marks, with apostrophes inside it, and no
   longer than a word gets. */
function tcIsWord(word) {
  word = word.normalize("NFC");
  return TC_WORD.test(word) && Array.from(word).length <= TC_MAX_WORD;
}
var TC_ADDRESS = /(?:https?:\/\/|www\.)\S+|[^\s@]+@[^\s@]+\.[^\s@]+/gi;

function tcWords(text) {
  var skip = [];
  var m;
  TC_ADDRESS.lastIndex = 0;
  while ((m = TC_ADDRESS.exec(text)) !== null) {
    skip.push([m.index, m.index + m[0].length]);
  }
  var words = [];
  TC_WORDISH.lastIndex = 0;
  while ((m = TC_WORDISH.exec(text)) !== null) {
    var chunk = m[0];
    /* A chunk with a digit or an underscore in it is no word by the rule
       below, and so is left alone as a whole. */
    var lead = chunk.match(/^[\p{M}'\u2019]*/u)[0].length;
    var core = chunk.slice(lead).replace(/['\u2019]+$/, "");
    /* One letter is an initial, a variable, the "a" of English - nothing a
       list of words is for. */
    if (Array.from(core).length < 2 || !tcIsWord(core)) {
      continue;
    }
    var start = m.index + lead;
    var end = start + core.length;
    if (skip.some(function (s) { return start < s[1] && end > s[0]; })) {
      continue;
    }
    words.push({word: core, start: start, end: end});
  }
  return words;
}

/* The known words, by language, made quick to look up. */
function tcKnownIndex(known) {
  var index = {};
  Object.keys(known || {}).forEach(function (language) {
    var exact = new Set();
    var lower = new Set();
    var upper = new Set();
    (known[language] || []).forEach(function (word) {
      exact.add(word);
      upper.add(tcShout(word));
      if (word === word.toLowerCase()) {
        lower.add(word);
      }
    });
    index[language] = {exact: exact, lower: lower, upper: upper};
  });
  return index;
}

/* A word in capitals, one way: a sharp s in capitals is written SS, ẞ, or
   left small - "STRASSE", "STRAẞE", "STRAßE" - and all three are one. */
function tcShout(word) {
  return word.replace(/\u1E9E/g, "SS").toUpperCase();
}

/* Whether a word is written in capitals, a small sharp s allowed. */
function tcIsShouting(word) {
  var rest = word.replace(/\u00DF/g, "");
  return rest === rest.toUpperCase() && rest !== rest.toLowerCase();
}

/* Whether any language knows the word. A word stored in lower case also
   covers the forms a sentence gives it - a capital first, or all capitals;
   one stored with a capital covers only itself and its capitals - "Weg"
   being known does not make "weg" right, nor "mORGEN" "morgen". */
function tcIsKnown(index, word) {
  /* One way of writing each letter, as tt/known_words.py stores them. */
  word = word.normalize("NFC");
  var lower = word.toLowerCase();
  var letters = Array.from(lower);
  var capitalised = letters[0].toUpperCase() + letters.slice(1).join("");
  var shouting = tcIsShouting(word);
  var shout = tcShout(word);
  return Object.keys(index).some(function (language) {
    var entry = index[language];
    return entry.exact.has(word)
      || (entry.lower.has(lower) && (word === lower || word === capitalised || shouting))
      || (shouting && entry.upper.has(shout));
  });
}

/* A run of text as tcRun() would give it, with every word the index does
   not know in a span of its own. Without an index it is tcRun() itself.
   Only spans are added: the text, and so where each character sits, is the
   textarea's. `probe` and `from` are tcHighlight()'s: the probe is told of
   this run, which starts at `from` in the note, if its position is in it. */
function tcSpellRun(text, cls, index, probe, from) {
  if (probe && probe.at >= from && probe.at <= from + text.length) {
    probe.run = {text: text, start: from};
  }
  if (!index) {
    return tcRun(text, cls);
  }
  var out = "";
  var at = 0;
  tcWords(text).forEach(function (found) {
    if (tcIsKnown(index, found.word)) {
      return;
    }
    out += tcEscape(text.slice(at, found.start))
         + '<span class="tcx">' + tcEscape(found.word) + "</span>";
    at = found.end;
  });
  out += tcEscape(text.slice(at));
  return cls ? '<span class="' + cls + '">' + out + "</span>" : out;
}

/* How many single-letter edits apart two words are - an insertion, a
   deletion, a substitution, or two neighbours swapped. Gives up as soon as
   the answer is past `limit`, which is all the suggestions need to know. */
function tcDistance(a, b, limit) {
  if (Math.abs(a.length - b.length) > limit) {
    return limit + 1;
  }
  var before = null;
  var previous = [];
  for (var j = 0; j <= b.length; j++) {
    previous.push(j);
  }
  for (var i = 1; i <= a.length; i++) {
    var current = [i];
    var best = i;
    for (j = 1; j <= b.length; j++) {
      var cost = a[i - 1] === b[j - 1] ? 0 : 1;
      var value = Math.min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost);
      if (i > 1 && j > 1 && a[i - 1] === b[j - 2] && a[i - 2] === b[j - 1]) {
        value = Math.min(value, before[j - 2] + 1);
      }
      current.push(value);
      best = Math.min(best, value);
    }
    if (best > limit) {
      return limit + 1;
    }
    before = previous;
    previous = current;
  }
  return previous[b.length];
}

/* A suggestion written the way the word it replaces was: in capitals if
   that was, with a capital first letter if that had one. A word stored
   with capitals of its own - a German noun, a name - keeps them. */
function tcMatchCase(word, suggestion) {
  if (suggestion !== suggestion.toLowerCase()) {
    return suggestion;
  }
  if (word.length > 1 && tcIsShouting(word)) {
    return suggestion.toUpperCase();
  }
  var first = word.charAt(0);
  if (first !== first.toLowerCase()) {
    return suggestion.charAt(0).toUpperCase() + suggestion.slice(1);
  }
  return suggestion;
}

/* What to offer in place of a word, by language: for each language in
   `order` that has any, its known words at most one edit away (two, for a
   word of five letters or more), the nearest first, at most `most` of
   them. */
function tcSuggest(known, word, order, most) {
  var lowered = word.normalize("NFC").toLowerCase();
  var limit = Array.from(lowered).length <= 4 ? 1 : 2;
  var groups = [];
  (order || []).forEach(function (language) {
    var found = [];
    ((known || {})[language] || []).forEach(function (candidate) {
      var distance = tcDistance(lowered, candidate.toLowerCase(), limit);
      if (distance <= limit) {
        found.push({word: tcMatchCase(word, candidate), distance: distance});
      }
    });
    found.sort(function (x, y) {
      var a = x.word.toLowerCase();
      var b = y.word.toLowerCase();
      return x.distance - y.distance || (a < b ? -1 : a > b ? 1 : 0);
    });
    var words = [];
    found.forEach(function (item) {
      if (item.word !== word && words.indexOf(item.word) < 0) {
        words.push(item.word);
      }
    });
    if (words.length) {
      groups.push({language: language, words: words.slice(0, most || 5)});
    }
  });
  return groups;
}

/* ---- the word suggestions (issue #689) --------------------------------- */

/* How many letters of a word have to be typed before anything is offered:
   fewer begin too many words for a list of them to help. */
var TC_COMPLETE_FROM = 3;

/* The word the caret is at the end of, as {word, start, end} - or null when
   it is not at the end of one, or in a part of the note the spell check does
   not read: code, an address, a link's target. Whatever is a word to the
   spell check (tcWords()) is one here. */
function tcTypedAt(text, caret) {
  var probe = {at: caret, run: null};
  tcHighlight(text, null, probe);
  var run = probe.run;
  if (!run) {
    return null;
  }
  var typed = null;
  tcWords(run.text).forEach(function (found) {
    if (run.start + found.end === caret) {
      typed = {word: found.word, start: run.start + found.start, end: caret};
    }
  });
  return typed;
}

/* The known words of every language in one list, by their capitals - the
   order in which all the words that begin with the same letters stand
   together, so tcComplete() finds them by halving rather than by reading
   every word there is at every key. */
function tcCompleteIndex(known) {
  var all = [];
  Object.keys(known || {}).forEach(function (language) {
    (known[language] || []).forEach(function (word) {
      all.push({word: word, shout: tcShout(word.normalize("NFC"))});
    });
  });
  all.sort(function (a, b) {
    return a.shout < b.shout ? -1 : a.shout > b.shout ? 1 : 0;
  });
  return all;
}

/* The known words a beginning goes on to, at most `most`, in the order of
   the alphabet of `language` - the interface's: "Veränderung" before
   "Vertrag" in German, "prahy" before "prach" in Czech. Capitals do not
   count in finding them - "proj" finds "Projekt" - and each is written the
   way the beginning was (tcMatchCase()): a beginning in capitals goes on in
   capitals, whatever word it is, as the spell check reads it. Only longer
   words: one that is no more than what was typed has nothing left to put
   in. */
function tcComplete(index, typed, most, language) {
  var shouting = tcIsShouting(typed);
  var prefix = tcShout(typed.normalize("NFC"));
  var low = 0;
  var high = index.length;
  while (low < high) {
    var middle = (low + high) >> 1;
    if (index[middle].shout < prefix) {
      low = middle + 1;
    } else {
      high = middle;
    }
  }
  var seen = new Set();
  var found = [];
  for (var i = low; i < index.length && index[i].shout.startsWith(prefix); i++) {
    if (index[i].shout.length > prefix.length) {
      var word = shouting ? index[i].word.toUpperCase() : tcMatchCase(typed, index[i].word);
      if (!seen.has(word)) {
        seen.add(word);
        found.push(word);
      }
    }
  }
  found.sort(new Intl.Collator(language || undefined).compare);
  return found.slice(0, most);
}

/* What the list under the caret offers: the word typed so far and where it
   is, and the known words it begins, as {word, start, end, words} - or null
   for no list. `index` is tcCompleteIndex()'s, `language` the interface's. */
function tcCompletion(index, text, caret, most, language) {
  var typed = tcTypedAt(text, caret);
  if (!typed || (typed.word.match(/\p{L}/gu) || []).length < TC_COMPLETE_FROM) {
    return null;
  }
  var words = tcComplete(index, typed.word, most, language);
  if (!words.length) {
    return null;
  }
  typed.words = words;
  return typed;
}
"""


# ---------------------------------------------------------------------------
# The part that needs a browser: finding Streamlit's textareas, keeping the
# overlay on top of them, and putting the answers above into effect.
# ---------------------------------------------------------------------------

_WIRING_JS = r"""
(function () {
  var KEYS = __KEYS__;
  var SPELL = __SPELL__;
  /* The frame's own document, which the listeners it adds belong to; see
     aliveFrom(). */
  var OWN = typeof document !== "undefined" ? document : null;
  var doc, win;
  try {
    doc = window.parent.document;
    win = window.parent;
  } catch (err) {
    /* No reach into the page. The field stays an ordinary text box, which
       is a working notes editor - just not an improved one. */
    return;
  }
  if (!doc || !doc.body) {
    return;
  }

  /* Brought up to date by every frame, not only made by the first: the
     page outlives the server - an update restarts it, and the tab connects
     again without loading anew - and a sheet left from the version before
     would lack whatever this one added (the spell check's, issue #688). */
  function styleSheet() {
    var dark = isDark();
    var rules = [
      ".tc-md-overlay {",
      "  position: absolute; inset: 0; overflow: hidden;",
      "  pointer-events: none; z-index: 0;",
      "  -webkit-user-select: none; user-select: none;",
      "}",
      ".tc-md-live { position: relative !important; z-index: 1 !important;",
      "  background-color: transparent !important; }",
      /* Every glyph as wide as itself, whatever stands next to it. The
         textarea is one run of text and kerns it; the overlay is cut into
         elements at every Markdown marker, and WebKit kerns nothing across
         the edge of an element. Each cut moved the rest of the line, and the
         caret - drawn by the textarea - ended up beside the text the overlay
         showed. Off on both, so the two agree again. */
      ".tc-md-overlay, .tc-md-live {",
      "  font-kerning: none !important;",
      "  font-variant-ligatures: none !important;",
      "  font-feature-settings: 'kern' 0, 'liga' 0, 'clig' 0, 'calt' 0 !important;",
      "}",
      /* Translucent, so the coloured text behind stays readable while it is
         selected. An opaque selection would paint over the only copy of the
         text there is. */
      ".tc-md-live::selection { background: " +
        (dark ? "rgba(120,160,255,0.35)" : "rgba(60,110,220,0.25)") + "; }",
      ".tcm { color: " + (dark ? "#7b8494" : "#9aa0aa") + "; }",
      ".tch { color: " + (dark ? "#7fb2ff" : "#1f5fd0") + "; }",
      ".tcb { color: " + (dark ? "#ffc46b" : "#9a5b00") + "; }",
      ".tci { color: " + (dark ? "#c7a2ff" : "#6b3fb8") + "; }",
      ".tcs { color: " + (dark ? "#7b8494" : "#9aa0aa") + ";",
      "  text-decoration: line-through; }",
      ".tcc { color: " + (dark ? "#7ddba1" : "#0f7b46") + "; }",
      ".tcq { color: " + (dark ? "#9fb0c9" : "#5a6b84") + "; }",
      ".tcl { color: " + (dark ? "#7fb2ff" : "#1f5fd0") + "; }",
      ".tcu { color: " + (dark ? "#7b8494" : "#9aa0aa") + ";",
      "  text-decoration: underline; }",
      /* A word the spell check does not know. A line under it changes
         nothing about where any character sits, so the overlay and the
         textarea stay in step. */
      ".tcx { text-decoration: underline wavy " + (dark ? "#ff6b6b" : "#d93636") + ";",
      "  text-decoration-skip-ink: none; }",
      ".tc-spell-menu { position: fixed; z-index: 100000; min-width: 12em;",
      "  max-height: 60vh; overflow-y: auto; padding: 4px 0;",
      "  font: 14px/1.4 -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;",
      "  background: " + (dark ? "#262730" : "#ffffff") + ";",
      "  color: " + (dark ? "#fafafa" : "#31333f") + ";",
      "  border: 1px solid " + (dark ? "#4a4c58" : "#d6d6d9") + ";",
      "  border-radius: 6px; box-shadow: 0 4px 16px rgba(0,0,0,0.25); }",
      ".tc-spell-head { padding: 4px 12px 2px; font-size: 12px; opacity: 0.65; }",
      ".tc-spell-item { padding: 3px 12px 3px 20px; cursor: pointer; }",
      ".tc-spell-item:hover { background: " + (dark ? "#3a3c48" : "#eef1f8") + "; }",
      ".tc-spell-none { padding: 3px 12px 3px 20px; opacity: 0.65; font-style: italic; }",
      ".tc-spell-sep { margin: 4px 0; border-top: 1px solid " +
        (dark ? "#4a4c58" : "#e3e3e6") + "; }",
      /* The word suggestions (issue #689), in the menu's clothes. */
      ".tc-complete { position: fixed; z-index: 100000; min-width: 8em;",
      "  max-width: 24em; padding: 4px 0;",
      "  font: 14px/1.4 -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;",
      "  background: " + (dark ? "#262730" : "#ffffff") + ";",
      "  color: " + (dark ? "#fafafa" : "#31333f") + ";",
      "  border: 1px solid " + (dark ? "#4a4c58" : "#d6d6d9") + ";",
      "  border-radius: 6px; box-shadow: 0 4px 16px rgba(0,0,0,0.25); }",
      ".tc-complete-item { padding: 2px 12px; cursor: pointer; white-space: nowrap;",
      "  overflow: hidden; text-overflow: ellipsis; }",
      ".tc-complete-item:hover { background: " + (dark ? "#3a3c48" : "#eef1f8") + "; }",
      ".tc-complete-item.tc-complete-on { background: " + (dark ? "#3d5a99" : "#d4e0fa") + "; }"
    ].join("\n");
    var css = doc.getElementById("tc-md-editor-style");
    if (!css) {
      css = doc.createElement("style");
      css.id = "tc-md-editor-style";
      css.textContent = rules;
      doc.head.appendChild(css);
    } else if (css.textContent !== rules) {
      css.textContent = rules;
    }
  }

  /* Which of the two palettes to use. Read from what is actually painted
     rather than from a setting, because the theme can be the operating
     system's and never appear in config.json at all. */
  function isDark() {
    var body = win.getComputedStyle(doc.body).backgroundColor;
    var rgb = (body || "").match(/\d+/g);
    if (!rgb || rgb.length < 3) {
      return false;
    }
    var luminance = (0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]) / 255;
    return luminance < 0.5;
  }

  var METRICS = [
    "fontFamily", "fontSize", "fontWeight", "fontStyle", "lineHeight",
    "letterSpacing", "wordSpacing", "textIndent", "textTransform",
    "paddingTop", "paddingRight", "paddingBottom", "paddingLeft",
    "borderTopWidth", "borderRightWidth", "borderBottomWidth",
    "borderLeftWidth", "boxSizing", "tabSize"
  ];

  /* @param textWidth The width the textarea leaves for its text, as a
     ResizeObserver reports it - in fractions of a pixel. Absent at first. */
  function copyMetrics(area, overlay, textWidth) {
    var from = win.getComputedStyle(area);
    METRICS.forEach(function (name) {
      overlay.style[name] = from[name];
    });
    /* A scrollbar takes its width out of the textarea's text, not out of
       the overlay's, which has none: a long note would wrap at different
       places in the two, and every line after that be out of step. Given
       back as padding - nothing where scrollbars float over the text, as
       they usually do on a Mac, a scrollbar's width where they do not.
       Worked out from the exact width when there is one: offsetWidth and
       clientWidth are whole pixels, a scrollbar under zoom or display
       scaling is not, and a line ending in the difference wraps in one of
       the two and not in the other. */
    var left = parseFloat(from.borderLeftWidth), right = parseFloat(from.borderRightWidth);
    var padding = parseFloat(from.paddingRight);
    var bar = typeof textWidth === "number"
      ? area.getBoundingClientRect().width - left - right
        - parseFloat(from.paddingLeft) - padding - textWidth
      : area.offsetWidth - area.clientWidth - left - right;
    overlay.style.paddingRight = (padding + Math.max(0, bar)) + "px";
    overlay.style.borderStyle = "solid";
    overlay.style.borderColor = "transparent";
    overlay.style.whiteSpace = "pre-wrap";
    overlay.style.overflowWrap = "break-word";
    overlay.style.wordBreak = from.wordBreak;
    /* Not from `from`: getComputedStyle hands back a live view of the
       element, and by the time this runs again the textarea's own colour is
       the transparent one set below. Copying that would make every
       unmarked word - which is most of the note - invisible. */
    overlay.style.color = area.tcInk || from.color;
  }

  function paint(area) {
    var overlay = area.tcOverlay;
    if (!overlay) {
      return;
    }
    overlay.innerHTML = tcHighlight(area.value, win.tcSpellIndex || null);
    overlay.scrollTop = area.scrollTop;
    overlay.scrollLeft = area.scrollLeft;
    /* The suggestions stay under their word, which may just have moved. */
    var list = completionFor(area);
    if (list) {
      place(list);
    }
  }

  function overlayFor(area) {
    var host = area.parentElement;
    if (!host) {
      return;
    }
    if (win.getComputedStyle(host).position === "static") {
      host.style.position = "relative";
    }
    var overlay = doc.createElement("div");
    overlay.className = "tc-md-overlay";
    host.insertBefore(overlay, area);
    area.tcOverlay = overlay;
    /* The colour the note is written in, remembered before the textarea's
       own glyphs are made transparent - it is the one thing here that
       cannot be read back off the element afterwards. */
    area.tcInk = win.getComputedStyle(area).color;
    area.classList.add("tc-md-live");
    copyMetrics(area, overlay);
    /* The glyphs go, the caret stays. */
    area.style.setProperty("caret-color", area.tcInk, "important");
    area.style.setProperty("color", "transparent", "important");
  }

  /* Carries out one of the answers from the pure half. What it puts in was
     not typed, so it offers no suggestions (see typing()) - not the ones
     for the word a suggestion has just completed, nor any for the last word
     of lines Tab has moved. */
  function apply(area, action) {
    if (!action) {
      return false;
    }
    area.setSelectionRange(action.select[0], action.select[1]);
    area.tcApplying = true;
    try {
      doc.execCommand("insertText", false, action.insert);
    } finally {
      area.tcApplying = false;
    }
    if (action.selectAfter) {
      area.setSelectionRange(action.selectAfter[0], action.selectAfter[1]);
    } else if (typeof action.caret === "number") {
      area.setSelectionRange(action.caret, action.caret);
    }
    paint(area);
    return true;
  }

  /* ---- the spell check (issue #688) ------------------------------------

     The known words come from Python with every redraw, in SPELL. They are
     kept on the page's window, with the index built from them, so that the
     fields this script attached on an earlier redraw - through the very
     same functions, which their listeners still hold - check against the
     newest list. A word added here is used at once, before the redraw that
     brings it back from the file. */
  function spellKnown() {
    var known = {};
    var spell = win.tcSpell;
    Object.keys(spell.known).forEach(function (language) {
      known[language] = spell.known[language].slice();
    });
    (win.tcSpellAdded || []).forEach(function (added) {
      if (known[added.language] && known[added.language].indexOf(added.word) < 0) {
        known[added.language].push(added.word);
      }
    });
    return known;
  }

  function spellUpdate() {
    var known = win.tcSpell ? spellKnown() : null;
    win.tcSpellIndex = known ? tcKnownIndex(known) : null;
    /* The word suggestions offer the same words (issue #689). */
    win.tcCompleteIndex = known ? tcCompleteIndex(known) : null;
    closeCompletion();
    doc.querySelectorAll("textarea[data-tc-md-editor]").forEach(function (area) {
      if (area.tcRepaint) {
        area.tcRepaint();
      }
    });
  }

  function closeMenu() {
    var open = doc.getElementById("tc-spell-menu");
    if (open) {
      open.remove();
    }
  }

  /* Hands a word to Python, which writes it into the file. Through a text
     field Streamlit draws for the purpose and the page never shows: a
     script in the page has no other way to reach Python, and a field's
     value is what Streamlit already sends with a redraw. Its value is set
     the way React notices a change, and then the field is "left" - which is
     when Streamlit's text field hands over a changed value. Enter does the
     same, and is sent as well, in case leaving is ever not enough. */
  function learn(area, language, word) {
    win.tcSpellAdded = (win.tcSpellAdded || []).concat(
      [{language: language, word: word.normalize("NFC")}]);
    spellUpdate();
    var spell = win.tcSpell;
    var selector = ".st-key-" + (win.CSS && win.CSS.escape
      ? win.CSS.escape(spell.learnKey) : spell.learnKey) + " input";
    var input = doc.querySelector(selector);
    if (!input) {
      return;     /* still used for as long as the page is open */
    }
    /* The note first: a redraw while it has typing Streamlit has not been
       given yet would not carry it. Leaving the field gives it over. */
    area.blur();
    var setter = Object.getOwnPropertyDescriptor(
      win.HTMLInputElement.prototype, "value").set;
    /* Every word added and not yet back from the file, not only this one:
       Streamlit keeps only the newest value of a field when two redraws
       are asked for before the first has begun, and the older word would
       be lost with it. Adding a word twice changes nothing. */
    setter.call(input, JSON.stringify({words: win.tcSpellAdded, at: Date.now()}));
    input.dispatchEvent(new win.Event("input", {bubbles: true}));
    input.dispatchEvent(new win.FocusEvent("focusout", {bubbles: true}));
    input.dispatchEvent(new win.KeyboardEvent("keypress", {
      key: "Enter", code: "Enter", keyCode: 13, charCode: 13, which: 13,
      bubbles: true}));
  }

  function menuEntry(menu, cls, text, action) {
    var entry = doc.createElement("div");
    entry.className = cls;
    entry.textContent = text;
    if (action) {
      /* Pressing an entry must not take the focus from the note: the
         replacement is typed into it. */
      entry.addEventListener("mousedown", function (event) {
        event.preventDefault();
      });
      entry.addEventListener("click", function (event) {
        event.preventDefault();
        closeMenu();
        action();
      });
    }
    menu.appendChild(entry);
  }

  function openMenu(area, word, start, x, y) {
    closeMenu();
    closeCompletion();
    var spell = win.tcSpell;
    var labels = spell.labels;
    var menu = doc.createElement("div");
    menu.id = "tc-spell-menu";
    menu.className = "tc-spell-menu";
    menu.style.position = "fixed";
    menu.style.zIndex = "100000";
    /* Its entries listen from this frame; see aliveFrom(). */
    menu.tcOwner = OWN;
    menu.setAttribute("role", "menu");
    var groups = tcSuggest(spellKnown(), word, spell.order, 5);
    if (!groups.length) {
      menuEntry(menu, "tc-spell-none", labels.none);
    }
    groups.forEach(function (group) {
      menuEntry(menu, "tc-spell-head", labels.names[group.language] || group.language);
      group.words.forEach(function (suggestion) {
        menuEntry(menu, "tc-spell-item", suggestion, function () {
          if (!area.isConnected
              || area.value.slice(start, start + word.length) !== word) {
            return;     /* the note changed under the menu */
          }
          area.focus();
          apply(area, {select: [start, start + word.length], insert: suggestion,
                       caret: start + suggestion.length});
        });
      });
    });
    menuEntry(menu, "tc-spell-sep", "");
    menuEntry(menu, "tc-spell-head", labels.add);
    spell.order.forEach(function (language) {
      menuEntry(menu, "tc-spell-item", labels.names[language] || language,
                function () { learn(area, language, word); });
    });
    doc.body.appendChild(menu);
    /* Opened where the pointer is, and moved back in if it would run off
       the window. */
    var box = menu.getBoundingClientRect();
    menu.style.left = Math.max(0, Math.min(x, win.innerWidth - box.width - 4)) + "px";
    menu.style.top = Math.max(0, Math.min(y, win.innerHeight - box.height - 4)) + "px";
  }

  /* A right click on an underlined word opens the menu; anywhere else the
     browser's own one, with Copy and Paste, as before - and so does a right
     click into a selection of more than that word, which is there to be
     copied. The word is found by where its underline is drawn: the overlay
     knows where every word sits, the textarea does not tell. */
  function onContextMenu(event) {
    var area = event.currentTarget;
    if (!win.tcSpell || !area.tcOverlay) {
      return;
    }
    var hit = null;
    area.tcOverlay.querySelectorAll(".tcx").forEach(function (span) {
      if (hit) {
        return;
      }
      Array.prototype.forEach.call(span.getClientRects(), function (rect) {
        if (event.clientX >= rect.left && event.clientX <= rect.right
            && event.clientY >= rect.top && event.clientY <= rect.bottom) {
          hit = span;
        }
      });
    });
    if (!hit) {
      return;
    }
    var before = doc.createRange();
    before.setStart(area.tcOverlay, 0);
    before.setEndBefore(hit);
    var start = before.toString().length;
    var word = hit.textContent;
    if (area.value.slice(start, start + word.length) !== word) {
      return;     /* the overlay is behind the text; the browser's menu then */
    }
    var from = area.selectionStart;
    var to = area.selectionEnd;
    if (from !== to && area.value.slice(from, to).trim() !== word) {
      return;
    }
    event.preventDefault();
    openMenu(area, word, start, event.clientX, event.clientY);
  }

  /* ---- the word suggestions (issue #689) -------------------------------

     A list under the word being typed, in the page like the menu. It is
     made afresh at every key that types, and holds what it was made for:
     the field (tcArea), the word and where it is, and the words offered
     (tcTyped), and which of them the arrow keys have picked (tcPicked, -1
     for none). Most is how many it offers. */
  var MOST = 6;

  function closeCompletion() {
    var open = doc.getElementById("tc-complete");
    if (open) {
      open.remove();
    }
  }

  /* The list, if one is open under this field. */
  function completionFor(area) {
    var open = doc.getElementById("tc-complete");
    return open && open.tcArea === area ? open : null;
  }

  /* Where a character of the note is drawn: in the overlay, which holds the
     same text in the same place - the textarea does not tell. */
  function charRect(overlay, offset) {
    var walker = doc.createTreeWalker(overlay, 4 /* NodeFilter.SHOW_TEXT */);
    var at = 0;
    var node;
    while ((node = walker.nextNode())) {
      var length = node.nodeValue.length;
      if (offset < at + length) {
        var range = doc.createRange();
        var within = offset - at;
        range.setStart(node, within);
        range.setEnd(node, within + String.fromCodePoint(node.nodeValue.codePointAt(within)).length);
        var rects = range.getClientRects();
        return rects.length ? rects[0] : null;
      }
      at += length;
    }
    return null;
  }

  /* Puts the list under the beginning of its word, or above it where there
     is no room below; closes it once the word is out of sight. */
  function place(list) {
    var area = list.tcArea;
    var overlay = area.tcOverlay;
    if (!area.isConnected || !overlay) {
      closeCompletion();
      return;
    }
    /* The overlay follows the textarea's scrolling when the textarea says it
       has scrolled, which may be after this is asked. */
    overlay.scrollTop = area.scrollTop;
    overlay.scrollLeft = area.scrollLeft;
    var at = charRect(overlay, list.tcTyped.start);
    /* In sight is inside the field and inside the window: when the page
       scrolls, the field and its word go together. */
    var field = area.getBoundingClientRect();
    var seenTop = Math.max(field.top, 0);
    var seenBottom = Math.min(field.bottom, win.innerHeight);
    if (!at || at.bottom <= seenTop || at.top >= seenBottom) {
      closeCompletion();
      return;
    }
    var box = list.getBoundingClientRect();
    var top = at.bottom + 2;
    if (top + box.height > win.innerHeight - 4 && at.top - box.height - 2 >= 0) {
      top = at.top - box.height - 2;
    }
    list.style.left = Math.max(0, Math.min(at.left, win.innerWidth - box.width - 4)) + "px";
    list.style.top = Math.max(0, top) + "px";
  }

  /* Whether the list still belongs where the caret is: at the end of the
     word it was made for, nothing selected, the word unchanged. */
  function stillAt(list) {
    var area = list.tcArea;
    var typed = list.tcTyped;
    return area.isConnected && area.selectionStart === typed.end
      && area.selectionEnd === typed.end
      && area.value.slice(typed.start, typed.end) === typed.word;
  }

  /* Opens the list for the word the caret is at the end of, if any known
     word goes on from it. */
  function suggest(area) {
    closeCompletion();
    if (!win.tcCompleteIndex || doc.activeElement !== area
        || area.selectionStart !== area.selectionEnd) {
      return;
    }
    var typed = tcCompletion(win.tcCompleteIndex, area.value, area.selectionEnd, MOST,
                             (win.tcSpell.order || [])[0]);
    if (!typed) {
      return;
    }
    var list = doc.createElement("div");
    list.id = "tc-complete";
    list.className = "tc-complete";
    list.style.position = "fixed";
    list.style.zIndex = "100000";
    list.setAttribute("role", "listbox");
    /* Its entries listen from this frame; see aliveFrom(). */
    list.tcOwner = OWN;
    list.tcArea = area;
    list.tcTyped = typed;
    list.tcPicked = -1;
    /* Pressing anywhere on the list - an entry, its edge - must not take the
       focus from the note, which the word is put into. */
    list.addEventListener("mousedown", function (event) {
      event.preventDefault();
    });
    typed.words.forEach(function (word, at) {
      var entry = doc.createElement("div");
      entry.className = "tc-complete-item";
      entry.textContent = word;
      entry.setAttribute("role", "option");
      entry.setAttribute("aria-selected", "false");
      entry.addEventListener("click", function (event) {
        event.preventDefault();
        accept(list, at);
      });
      list.appendChild(entry);
    });
    doc.body.appendChild(list);
    place(list);
  }

  /* The note has changed: the list follows what was typed - a letter more,
     or one less while it is open - and goes with anything else. */
  function typing(area, event) {
    var kind = (event && event.inputType) || "";
    if (area.tcApplying || (event && event.isComposing)) {
      closeCompletion();
    } else if (kind === "insertText" || kind === "insertCompositionText"
               || kind === "insertFromComposition"
               || (kind.indexOf("delete") === 0 && completionFor(area))) {
      suggest(area);
    } else {
      closeCompletion();
    }
  }

  /* Moves the pick one entry down or up, round from the last to the first. */
  function pick(list, step) {
    var entries = list.children;
    var count = entries.length;
    var picked = list.tcPicked < 0
      ? (step > 0 ? 0 : count - 1)
      : (list.tcPicked + step + count) % count;
    Array.prototype.forEach.call(entries, function (entry, at) {
      entry.classList.toggle("tc-complete-on", at === picked);
      entry.setAttribute("aria-selected", at === picked ? "true" : "false");
    });
    list.tcPicked = picked;
  }

  /* Puts the word offered at `at` in place of what was typed of it. */
  function accept(list, at) {
    var area = list.tcArea;
    var typed = list.tcTyped;
    closeCompletion();
    if (!stillAt(list)) {
      return;     /* the note changed under the list */
    }
    area.focus();
    var word = typed.words[at];
    apply(area, {select: [typed.start, typed.end], insert: word,
                 caret: typed.start + word.length});
  }

  /* The keys the list answers to while it is open. Whether one was. */
  function completionKey(list, event) {
    if (event.isComposing || event.metaKey || event.ctrlKey || event.altKey
        || event.shiftKey) {
      return false;
    }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      pick(list, event.key === "ArrowDown" ? 1 : -1);
      return true;
    }
    if (event.key === "Enter" && list.tcPicked >= 0) {
      event.preventDefault();
      accept(list, list.tcPicked);
      return true;
    }
    if (event.key === "Escape") {
      /* The list's, not the note's: the note's own Escape would leave it. */
      event.preventDefault();
      closeCompletion();
      return true;
    }
    return false;
  }

  function onKeyDown(event) {
    var area = event.currentTarget;
    var list = completionFor(area);
    if (list && !stillAt(list) && event.key !== "Escape") {
      /* Left behind: the selection moved, or the note was drawn again, without
         a key the list saw - Select All from the menu bar, say. Every key is
         the note's again - but Escape, which still closes the list that is
         shown and goes no further. */
      closeCompletion();
      list = null;
    }
    if (list && completionKey(list, event)) {
      return;
    }
    if (list) {
      /* Whatever else the key does, it may take the caret away from the
         word - a key that types makes a new list before this looks. */
      win.setTimeout(function () {
        if (doc.getElementById("tc-complete") === list && !stillAt(list)) {
          closeCompletion();
        }
      }, 0);
    }
    if (event.isComposing || event.metaKey || event.ctrlKey || event.altKey) {
      return;     /* Ctrl+Enter still submits, and shortcuts still work */
    }
    if (event.key === "Enter" && !event.shiftKey) {
      if (apply(area, tcEnterAction(area.value, area.selectionStart,
                                    area.selectionEnd))) {
        event.preventDefault();
      }
      return;
    }
    if (event.key === "Tab") {
      var action = tcIndentAction(area.value, area.selectionStart,
                                  area.selectionEnd, event.shiftKey);
      /* Even when there is nothing to outdent, Tab must not move the focus
         away - the note is being written, not filled in. */
      event.preventDefault();
      apply(area, action);
      return;
    }
    if (event.key === "Escape") {
      /* The way out, for a keyboard. Tab belongs to the editor now, so
         something else has to hand the focus on. */
      area.blur();
    }
  }

  /* The size a field was dragged to, given back when Streamlit draws it
     again (issue #636). It replaces a field whenever an element above it
     comes or goes - a message, a warning - and the new one starts at the
     height the page gives it: a drag undone without anybody touching it.
     Only a drag writes a height onto the element itself, so that is what is
     remembered. Kept on the page's window, which lasts as long as the
     window: a new start begins at the size the page gives it, as before. */
  function keepSize(area, key) {
    var sizes = win.tcMdEditorSizes = win.tcMdEditorSizes || {};
    if (sizes[key] && !area.style.height) {
      area.style.height = sizes[key];
    }
    if (!win.ResizeObserver) {
      return;
    }
    var size = new win.ResizeObserver(function () {
      if (area.style.height) {
        sizes[key] = area.style.height;
      }
    });
    size.observe(area);
    area.tcObservers.push(size);
  }

  /* Whether the listeners a field has came from a frame that is still
     there. They do not outlive it: the browser stops calling a function
     whose frame has been taken off the page, and Streamlit replaces this
     frame whenever what it is given changes - as the known words do, the
     moment one is added (issue #688). So a frame finding a field another
     frame set up checks this, and takes the field over if that frame has
     gone. */
  function aliveFrom(owner) {
    return !!(owner && owner.defaultView);
  }

  /* Everything a field listens with, from this frame, in place of what an
     earlier frame left. */
  function listen(area) {
    (area.tcListeners || []).forEach(function (pair) {
      area.removeEventListener(pair[0], pair[1]);
    });
    (area.tcObservers || []).forEach(function (observer) {
      observer.disconnect();
    });
    var repaint = function () { paint(area); };
    /* A changed note takes the menu with it: its suggestions were for the
       word as it stood. The word suggestions follow the typing instead. */
    var edited = function (event) { closeMenu(); paint(area); typing(area, event); };
    /* A composition - an accent made with a dead key, a word from an input
       method - offers nothing while it is under way, and the word it ends
       in once it is done. */
    var composed = function () { suggest(area); };
    var left = function () {
      if (completionFor(area)) {
        closeCompletion();
      }
    };
    /* A selection made without a key or a click - Select All from the menu
       bar - takes the list with it. */
    var selected = function () {
      var list = completionFor(area);
      if (list && !stillAt(list)) {
        closeCompletion();
      }
    };
    area.tcListeners = [["keydown", onKeyDown], ["contextmenu", onContextMenu],
                        ["scroll", repaint], ["input", edited],
                        ["compositionend", composed], ["blur", left],
                        ["select", selected]];
    area.tcListeners.forEach(function (pair) {
      area.addEventListener(pair[0], pair[1]);
    });
    area.tcObservers = [];
    area.tcRepaint = repaint;
    area.tcOwner = OWN;
    if (win.ResizeObserver) {
      /* Fires once as soon as it is watching, and again whenever the room
         for the text changes - a scrollbar appearing as the note grows, or
         going again as it shrinks. */
      var metrics = new win.ResizeObserver(function (entries) {
        var box = entries && entries[0] && entries[0].contentRect;
        copyMetrics(area, area.tcOverlay, box ? box.width : undefined);
        paint(area);
      });
      metrics.observe(area);
      area.tcObservers.push(metrics);
    }
    paint(area);
  }

  function attach(area, key) {
    if (area.dataset.tcMdEditor && aliveFrom(area.tcOwner)) {
      return;     /* set up, by a frame that is still listening */
    }
    styleSheet();
    if (!area.dataset.tcMdEditor) {
      area.dataset.tcMdEditor = "1";
      overlayFor(area);
    }
    if (area.tcOverlay) {
      listen(area);
      keepSize(area, key);
    }
  }

  function scan() {
    KEYS.forEach(function (key) {
      var selector = ".st-key-" + (win.CSS && win.CSS.escape
        ? win.CSS.escape(key) : key) + " textarea";
      doc.querySelectorAll(selector).forEach(function (area) {
        attach(area, key);
      });
    });
  }

  /* The newest known words, from this redraw. A word added on the page
     stays added until the file brings it back; one the file never brings -
     its write went wrong - goes again with the next new page. */
  styleSheet();
  /* A menu a frame that has gone opened cannot be used: its entries listen
     from there (see aliveFrom()). A list of word suggestions goes in any
     case, with spellUpdate() below: it was made from the words before. */
  var stale = doc.getElementById("tc-spell-menu");
  if (stale && !aliveFrom(stale.tcOwner)) {
    stale.remove();
  }
  win.tcSpell = SPELL;
  if (SPELL) {
    win.tcSpellAdded = (win.tcSpellAdded || []).filter(function (added) {
      return (SPELL.known[added.language] || []).indexOf(added.word) < 0;
    });
  }
  spellUpdate();
  /* What closes the menu and the word suggestions: a click elsewhere,
     Escape, leaving the window - and what keeps the suggestions under their
     word while the page scrolls. Listened for from this frame once the
     frame that did it has gone, as a field's own listeners are (see
     aliveFrom()). */
  if (!aliveFrom(win.tcSpellMenuOwner)) {
    (win.tcSpellMenuListeners || []).forEach(function (entry) {
      if (entry[0].removeEventListener) {
        entry[0].removeEventListener(entry[1], entry[2], true);
      }
    });
    var outside = function (event) {
      ["tc-spell-menu", "tc-complete"].forEach(function (id) {
        var open = doc.getElementById(id);
        if (open && !open.contains(event.target)) {
          open.remove();
        }
      });
    };
    var away = function () {
      closeMenu();
      closeCompletion();
    };
    var follow = function () {
      var open = doc.getElementById("tc-complete");
      if (open) {
        place(open);
      }
    };
    /* While the menu is open, Escape is the menu's, as with the browser's
       own: it closes it and goes no further - the note's own Escape would
       leave the note. Any other key closes the menu and goes on to the note. */
    var escape = function (event) {
      if (!doc.getElementById("tc-spell-menu")) {
        return;
      }
      closeMenu();
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
      }
    };
    win.tcSpellMenuListeners = [[doc, "mousedown", outside], [doc, "keydown", escape],
                                [win, "blur", away], [doc, "scroll", follow],
                                [win, "resize", follow]];
    win.tcSpellMenuListeners.forEach(function (entry) {
      if (entry[0].addEventListener) {
        entry[0].addEventListener(entry[1], entry[2], true);
      }
    });
    win.tcSpellMenuOwner = OWN;
  }

  scan();
  /* Streamlit rebuilds the page on every redraw, and a redraw happens
     whenever anything at all is clicked. Whatever it puts back has to be
     found again. The watching is done from a frame that is still there:
     one whose frame has gone is replaced, and so are the scans of frames
     that have gone, which could only set fields up with listeners that are
     never called. */
  if (!aliveFrom(win.tcMdEditorObserverOwner)) {
    if (win.tcMdEditorObserver) {
      win.tcMdEditorObserver.disconnect();
    }
    win.tcMdEditorObserver = new win.MutationObserver(function () {
      win.clearTimeout(win.tcMdEditorTimer);
      win.tcMdEditorTimer = win.setTimeout(function () {
        (win.tcMdEditorScans || []).forEach(function (again) {
          if (aliveFrom(again.tcOwner)) {
            again();
          }
        });
      }, 60);
    });
    win.tcMdEditorObserver.observe(doc.body, {childList: true, subtree: true});
    win.tcMdEditorObserverOwner = OWN;
  }
  win.tcMdEditorScans = (win.tcMdEditorScans || []).filter(function (fn) {
    return fn.tcKeys !== JSON.stringify(KEYS) && aliveFrom(fn.tcOwner);
  });
  scan.tcKeys = JSON.stringify(KEYS);
  scan.tcOwner = OWN;
  win.tcMdEditorScans.push(scan);
})();
"""


def editor_script(keys, indent=INDENT, spell=None):
    """
    The JavaScript that turns the named fields into Markdown editors.

    :param keys: The Streamlit widget keys of the text areas to enhance.
                 Streamlit writes each one into the page as a class,
                 ``st-key-<key>``, which is what the script looks for.
    :param indent: One level of indentation, for Tab.
    :param spell: The spell check (issue #688), or None for none: a dict with
                  "known" (the known words by language, see
                  tt/known_words.py), "order" (the languages in the order the
                  menu offers them), "labels" ("add", "none", and "names" by
                  language) and "learnKey" (the key of the text field a new
                  word is handed to Python through).
    :return: The script, without any surrounding <script> tag.
    :rtype: str
    """
    keys = [str(key) for key in keys]
    # json.dumps already makes each key a single JavaScript string, escapes
    # included. What it leaves alone is the slash, and this ends up between
    # <script> and </script>: a key containing "</script>" would close the
    # tag early and print the rest of the editor onto the page. Escaping the
    # slash means nothing to JSON and everything to the parser reading the
    # tag. The keys are built from task ids today, so this is insurance
    # rather than a fix.
    embedded = json.dumps(keys).replace('</', '<\\/')
    pure = (_PURE_JS
            .replace('__INDENT__', indent.replace('\\', '\\\\').replace('"', '\\"'))
            .replace('__WIDTH__', str(len(indent))))
    # The known words are the user's own, and anything at all can end up in
    # them through an older or hand-edited file - hence the same escaping.
    spelled = json.dumps(spell).replace('</', '<\\/')
    return pure + (_WIRING_JS.replace('__KEYS__', embedded)
                   .replace('__SPELL__', spelled))


def editor_html(keys, indent=INDENT, spell=None):
    """
    The same, wrapped for st.components.v1.html().

    :return: A complete fragment to hand to the components API, which renders
             it in an iframe of its own. The iframe shows nothing; everything
             it does, it does to the page around it.
    :rtype: str
    """
    return '<script>\n%s\n</script>' % editor_script(keys, indent, spell)
