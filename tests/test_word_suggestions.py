"""
The word suggestions of the notes editor (issue #689): while a word is typed,
a list under it offers the known words of the spell check it is the
beginning of; the arrow keys pick one and Enter puts it in.

Two halves, as in tt/markdown_editor.py. What is offered for which word is
text in, text out, and runs under node as it is. What the keys and the mouse
do with the list needs a page: the real script runs under node against a
stand-in for one - a field, the page around it, and the events a browser
would send - and the test looks at what came of each key.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from tt.markdown_editor import INDENT, _PURE_JS, editor_script

NODE = shutil.which('node')

KNOWN = {'de': ['Besprechung', 'Besprechungen', 'Projekt', 'Straße', 'haus', 'Hausaufgabe'],
         'en': ['invoice', 'Service', 'project', 'meeting'],
         'fr': ['réunion'], 'es': [], 'cs': ['příliš']}

_PURE = """
const fs = require('fs');
eval(fs.readFileSync(process.argv[2], 'utf8'));
const calls = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const out = calls.map(function (call) {
  const a = call.args;
  switch (call.fn) {
    case 'typed': return tcTypedAt(a[0], a[1]);
    case 'completion': return tcCompletion(tcCompleteIndex(a[0]), a[1], a[2], a[3], a[4]);
    case 'highlight': return [tcHighlight(a[1], tcKnownIndex(a[0])),
                              tcHighlight(a[1], tcKnownIndex(a[0]), {at: a[2]})];
  }
});
process.stdout.write(JSON.stringify(out));
"""

# A page with one notes field on it, already focused, and the events a
# browser sends as keys are pressed in it - each key's own effect included
# when the script does not prevent it. Characters sit on a grid in the
# overlay: 8 pixels wide, lines 20 apart, the field's top left at (10, 100).
_PAGE = r"""
const fs = require('fs');
const script = fs.readFileSync(process.argv[2], 'utf8');
const scenario = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const timers = [];
let doc;
let pageScroll = 0;
let pageShift = 0;
const sizeWatchers = [];

function unescapeHtml(html) {
  return html.replace(/<[^>]*>/g, '').replace(/&lt;/g, '<').replace(/&gt;/g, '>')
             .replace(/&amp;/g, '&');
}

function element(tag) {
  const e = {
    tagName: tag.toUpperCase(), id: '', className: '', children: [], parentElement: null,
    dataset: {}, attributes: {}, listeners: [], _text: '', _html: '',
    style: {setProperty: function (name, value) { this[name] = value; }},
    setAttribute(name, value) { this.attributes[name] = String(value); },
    getAttribute(name) { return name in this.attributes ? this.attributes[name] : null; },
    removeAttribute(name) { delete this.attributes[name]; },
    addEventListener(type, fn, capture) { this.listeners.push([type, fn, !!capture, global.document]); },
    removeEventListener(type, fn, capture) {
      this.listeners = this.listeners.filter(l => !(l[0] === type && l[1] === fn && l[2] === !!capture));
    },
    appendChild(node) { node.remove(); node.parentElement = this; this.children.push(node); return node; },
    insertBefore(node, before) {
      node.parentElement = this;
      const at = this.children.indexOf(before);
      this.children.splice(at < 0 ? this.children.length : at, 0, node);
      return node;
    },
    remove() {
      if (this.parentElement) {
        const parent = this.parentElement;
        parent.children = parent.children.filter(c => c !== this);
        this.parentElement = null;
      }
    },
    contains(node) {
      for (let n = node; n; n = n.parentElement) { if (n === this) return true; }
      return false;
    },
    get isConnected() {
      for (let n = this; n; n = n.parentElement) { if (n === doc.body || n === doc.head) return true; }
      return false;
    },
    get textContent() { return this._text; },
    set textContent(value) { this._text = String(value); },
    get innerHTML() { return this._html; },
    set innerHTML(value) { this._html = value; this._text = unescapeHtml(value); },
    getBoundingClientRect() {
      const height = 22 * this.children.length;
      return {left: 0, top: 0, right: 150, bottom: height, width: 150, height: height};
    },
    // The words the overlay underlines, where they are drawn.
    querySelectorAll(selector) {
      const spans = [];
      if (selector !== '.tcx') return spans;
      const pattern = /<span class="tcx">([^<]*)<\/span>/g;
      let m;
      while ((m = pattern.exec(this._html)) !== null) {
        const start = unescapeHtml(this._html.slice(0, m.index)).length;
        const word = unescapeHtml(m[1]);
        const root = this;
        spans.push({textContent: word, _start: start,
                    getClientRects() { return [rectAt(root, start, start + word.length)]; }});
      }
      return spans;
    }
  };
  e.classList = {
    names() { return e.className.split(/\s+/).filter(Boolean); },
    add(name) { if (!this.contains(name)) e.className = this.names().concat([name]).join(' '); },
    remove(name) { e.className = this.names().filter(c => c !== name).join(' '); },
    contains(name) { return this.names().indexOf(name) >= 0; },
    toggle(name, force) {
      const on = force === undefined ? !this.contains(name) : force;
      if (on) { this.add(name); } else { this.remove(name); }
      return on;
    }
  };
  return e;
}

// Where the characters from `start` to `end` of the overlay are drawn.
function rectAt(root, start, end) {
  const before = root._text.slice(0, start);
  const line = before.split('\n').length - 1;
  const column = before.length - (before.lastIndexOf('\n') + 1);
  const top = 100 + 20 * line - (root.scrollTop || 0) - pageScroll;
  const left = 10 + pageShift + 8 * column;
  return {left: left, right: left + 8 * (end - start), top: top, bottom: top + 18};
}

function find(node, id) {
  for (const child of node.children) {
    if (child.id === id) return child;
    const deeper = find(child, id);
    if (deeper) return deeper;
  }
  return null;
}

const host = element('div');
const area = element('textarea');
area.value = scenario.value || '';
area.selectionStart = area.selectionEnd = area.value.length;
area.scrollTop = 0;
area.scrollLeft = 0;
area.setSelectionRange = function (from, to) { this.selectionStart = from; this.selectionEnd = to; };
area.focus = function () { doc.activeElement = this; };
let blurs = 0;
area.blur = function () {
  if (doc.activeElement === this) {
    blurs += 1;
    doc.activeElement = doc.body;
    fire(this, {type: 'blur'});
  }
};
area.getBoundingClientRect = function () {
  return {left: 10 + pageShift, top: 100 - pageScroll, right: 510 + pageShift, bottom: 300 - pageScroll,
          width: 500, height: 200};
};

doc = {
  head: element('head'), body: element('body'), listeners: [],
  getElementById(id) { return find(this.head, id) || find(this.body, id); },
  createElement: element,
  querySelectorAll(selector) { return /textarea$/.test(selector) ? [area] : []; },
  querySelector() { return null; },
  addEventListener(type, fn, capture) { this.listeners.push([type, fn, !!capture, global.document]); },
  removeEventListener(type, fn, capture) {
    this.listeners = this.listeners.filter(l => !(l[0] === type && l[1] === fn && l[2] === !!capture));
  },
  execCommand(command, ui, text) {
    if (command === 'insertText' && this.activeElement === area) {
      insert(text, 'insertText');
    }
    return true;
  },
  // The overlay's text, one node for each run between its tags, as a
  // browser makes of it.
  createTreeWalker(root) {
    const runs = root._html.split(/<[^>]*>/).map(unescapeHtml).filter(run => run.length);
    let next = 0;
    let base = 0;
    return {nextNode() {
      if (next >= runs.length) return null;
      const node = {nodeValue: runs[next], root: root, base: base};
      base += runs[next].length;
      next += 1;
      return node;
    }};
  },
  createRange() {
    return {
      setStart(node, offset) { this.node = node; this.start = offset; },
      setEnd(node, offset) { this.end = offset; },
      setEndBefore(span) { this.before = span; },
      toString() { return this.node._text.slice(this.start, this.before._start); },
      getClientRects() {
        const base = this.node.base || 0;
        return [rectAt(this.node.root, base + this.start, base + this.end)];
      }
    };
  }
};
doc.body.appendChild(host);
host.appendChild(area);
doc.activeElement = area;

const style = {
  color: 'rgb(49, 51, 63)', fontFamily: 'Source Sans', fontSize: '14px',
  paddingLeft: '12px', paddingRight: '12px', borderLeftWidth: '1px', borderRightWidth: '1px',
  wordBreak: 'normal'
};
const win = {
  document: doc, innerWidth: 1000, innerHeight: scenario.innerHeight || 800, listeners: [],
  getComputedStyle(node) {
    if (node === area) return style;
    if (node === doc.body) return {backgroundColor: 'rgb(255, 255, 255)'};
    return {position: 'relative'};
  },
  addEventListener(type, fn, capture) { this.listeners.push([type, fn, !!capture, global.document]); },
  removeEventListener(type, fn, capture) {
    this.listeners = this.listeners.filter(l => !(l[0] === type && l[1] === fn && l[2] === !!capture));
  },
  CSS: {escape: function (s) { return s; }},
  MutationObserver: function () { this.observe = function () {}; this.disconnect = function () {}; },
  ResizeObserver: function (callback) {
    const watcher = [callback, global.document];
    this.observe = function () { sizeWatchers.push(watcher); };
    this.disconnect = function () {
      const at = sizeWatchers.indexOf(watcher);
      if (at >= 0) sizeWatchers.splice(at, 1);
    };
  },
  setTimeout(fn) { timers.push([fn, global.document]); return timers.length; },
  clearTimeout() {}
};

// What a frame that has been taken off the page left behind is never
// called again - its listeners and its timers - as in a browser.
function alive(l) {
  return !l[3] || l[3].defaultView !== null;
}

// An event goes down from the window to its target and, unless it is one
// that does not, back up through the elements around it.
const STAYS = ['blur', 'focus', 'scroll'];

function fire(target, props) {
  const event = Object.assign({
    target: target, defaultPrevented: false, stopped: false, isComposing: false,
    shiftKey: false, metaKey: false, ctrlKey: false, altKey: false,
    preventDefault() { this.defaultPrevented = true; },
    stopPropagation() { this.stopped = true; }
  }, props);
  function call(node, capturing) {
    if (event.stopped) return;     // stopPropagation: the rest of this node's listeners still run
    for (const l of (node.listeners || []).slice()) {
      if (l[0] === event.type && l[2] === capturing && alive(l)) {
        event.currentTarget = node;
        l[1](event);
      }
    }
  }
  // The path is fixed before the event is sent: the target's ancestors,
  // innermost first, then the document.
  const around = [];
  for (let node = target.parentElement; node; node = node.parentElement) around.push(node);
  if (target !== doc) around.push(doc);
  call(win, true);
  for (let at = around.length - 1; at >= 0; at -= 1) call(around[at], true);
  call(target, true);
  call(target, false);
  if (STAYS.indexOf(event.type) < 0) {
    for (const node of around) call(node, false);
    call(win, false);
  }
  return event;
}

function insert(text, inputType, extra) {
  const value = area.value;
  area.value = value.slice(0, area.selectionStart) + text + value.slice(area.selectionEnd);
  area.selectionStart = area.selectionEnd = area.selectionStart + text.length;
  fire(area, Object.assign({type: 'input', inputType: inputType}, extra || {}));
}

function flush() {
  while (timers.length) {
    const timer = timers.shift();
    if (alive([null, null, null, timer[1]])) timer[0]();
  }
}

function press(step) {
  const event = fire(area, {type: 'keydown', key: step.key, shiftKey: !!step.shift, metaKey: !!step.meta,
                            ctrlKey: !!step.ctrl, altKey: !!step.alt, isComposing: !!step.composing});
  if (!event.defaultPrevented && doc.activeElement === area) {
    const s = area.selectionStart, e = area.selectionEnd;
    switch (step.key) {
      case 'Enter': insert('\n', 'insertLineBreak'); break;
      case 'Backspace':
        if (s === e && s > 0) area.selectionStart = s - 1;
        area.value = area.value.slice(0, area.selectionStart) + area.value.slice(e);
        area.selectionEnd = area.selectionStart;
        fire(area, {type: 'input', inputType: 'deleteContentBackward'});
        break;
      case 'ArrowLeft':
        if (step.shift) { area.selectionStart = Math.max(0, s - 1); }
        else { area.selectionStart = area.selectionEnd = Math.max(0, s - 1); }
        break;
      case 'ArrowDown':
        if (step.shift) { area.selectionEnd = area.value.length; }
        else { area.selectionStart = area.selectionEnd = area.value.length; }
        break;
      case 'ArrowUp':
        if (step.shift) { area.selectionStart = 0; }
        else { area.selectionStart = area.selectionEnd = 0; }
        break;
      default:
        if (step.key.length === 1 && !step.meta && !step.ctrl) insert(step.key, 'insertText');
    }
  }
  return event;
}

function mousedown(target, then) {
  const event = fire(target, {type: 'mousedown'});
  if (!event.defaultPrevented) then();
}

global.window = {parent: win};
global.document = {defaultView: {}};
eval(script);

const seen = [];
for (const step of scenario.steps) {
  let prevented = null;
  if ('type' in step) {
    for (const key of step.type) press({key: key});
  } else if ('key' in step) {
    prevented = press(step).defaultPrevented;
  } else if ('select' in step) {
    area.setSelectionRange(step.select[0], step.select[1]);
    // Select All from the menu bar: no key, no click - at most this.
    if (step.event) fire(area, {type: 'select'});
  } else if ('paste' in step) {
    insert(step.paste, 'insertFromPaste');
  } else if ('compose' in step) {
    for (const key of step.compose) insert(key, 'insertCompositionText', {isComposing: true});
    if (step.end !== false) fire(area, {type: 'compositionend'});
  } else if ('click' in step) {
    const entry = doc.getElementById('tc-complete').children[step.click];
    mousedown(entry, function () { area.blur(); });
    // No click reaches an entry the mousedown took off the page.
    if (entry.isConnected) fire(entry, {type: 'click'});
  } else if ('clickList' in step) {
    const list = doc.getElementById('tc-complete');
    mousedown(list, function () { area.blur(); });   // its edge, between the entries' boxes
  } else if ('clickNote' in step) {
    mousedown(area, function () { area.focus(); area.setSelectionRange(step.clickNote, step.clickNote); });
  } else if ('clickAway' in step) {
    mousedown(doc.body, function () { area.blur(); });
  } else if ('scroll' in step) {
    area.scrollTop = step.scroll;
    fire(area, {type: 'scroll'});
  } else if ('setValue' in step) {
    area.value = step.setValue;     // as Streamlit does when it draws the field again
  } else if ('blur' in step) {
    area.blur();
  } else if ('rightClick' in step) {
    const span = area.tcOverlay.querySelectorAll('.tcx').find(s => s.textContent === step.rightClick);
    const rect = span.getClientRects()[0];
    fire(area, {type: 'mousedown', button: 2});
    prevented = fire(area, {type: 'contextmenu', clientX: (rect.left + rect.right) / 2,
                            clientY: (rect.top + rect.bottom) / 2}).defaultPrevented;
  } else if ('menu' in step) {
    const entry = doc.getElementById('tc-spell-menu').children.find(c => c.textContent === step.menu);
    mousedown(entry, function () { area.blur(); });
    // No click reaches an entry the mousedown took off the page.
    if (entry.isConnected) fire(entry, {type: 'click'});
  } else if ('scrollPage' in step) {
    pageScroll = step.scrollPage;
    fire(doc.body, {type: 'scroll'});
  } else if ('resizeWindow' in step) {
    // A centred page moves the field sideways and leaves its size alone.
    pageShift = step.resizeWindow;
    for (const l of win.listeners.slice()) { if (l[0] === 'resize' && alive(l)) l[1]({type: 'resize'}); }
  } else if ('fieldResized' in step) {
    pageShift = step.fieldResized;
    for (const watcher of sizeWatchers.slice()) {
      if (alive([null, null, null, watcher[1]])) watcher[0]([{contentRect: {width: 476}}]);
    }
  } else if ('leaveWindow' in step) {
    for (const l of win.listeners.slice()) { if (l[0] === 'blur' && alive(l)) l[1]({type: 'blur'}); }
  } else if ('frame' in step) {
    // Streamlit takes the frame off the page and puts a new one there,
    // given what the page has now.
    global.document.defaultView = null;
    global.document = {defaultView: {}};
    eval(scenario.frames[step.frame]);
  }
  flush();
  const list = doc.getElementById('tc-complete');
  seen.push({
    value: area.value,
    selection: [area.selectionStart, area.selectionEnd],
    focused: doc.activeElement === area,
    blurs: blurs,
    prevented: prevented,
    menu: !!doc.getElementById('tc-spell-menu'),
    words: list ? list.children.map(c => c.textContent) : null,
    picked: list ? list.children.map(c => c.classList.contains('tc-complete-on')).indexOf(true) : null,
    ariaSelected: list ? list.children.map(c => c.getAttribute('aria-selected')) : null,
    role: list ? [list.getAttribute('role')].concat(list.children.map(c => c.getAttribute('role'))) : null,
    at: list ? [list.style.left, list.style.top] : null
  });
}
process.stdout.write(JSON.stringify(seen));
"""


def _node(program, source, payload):
    workspace = tempfile.mkdtemp(prefix='tc-suggest-')
    try:
        paths = [os.path.join(workspace, name) for name in ('run.js', 'editor.js', 'input.json')]
        for path, content in zip(paths, (program, source, json.dumps(payload))):
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write(content)
        finished = subprocess.run([NODE] + paths, capture_output=True, text=True,
                                  encoding='utf-8', timeout=60)
        if finished.returncode != 0:
            raise AssertionError('node could not run the editor:\n%s' % finished.stderr.strip())
        return json.loads(finished.stdout)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def _pure(fn, *args):
    source = _PURE_JS.replace('__INDENT__', INDENT).replace('__WIDTH__', str(len(INDENT)))
    return _node(_PURE, source, [{'fn': fn, 'args': list(args)}])[0]


def _spell(known=None, order=('de', 'en', 'fr', 'es', 'cs')):
    return {'known': {language: list(words) for language, words in (known or KNOWN).items()},
            'order': list(order),
            'labels': {'add': 'Add to dictionary', 'none': 'No suggestions',
                       'names': {'de': 'Deutsch', 'en': 'English', 'fr': 'Français',
                                 'es': 'Español', 'cs': 'Čeština'}},
            'learnKey': 'tc_spell_learn'}


def _page(steps, value='', spell=None, inner_height=None, off=False, frames=()):
    script = editor_script(['note'], spell=None if off else (spell or _spell()))
    scenario = {'value': value, 'steps': steps,
                'frames': [editor_script(['note'], spell=_spell(known)) for known in frames]}
    if inner_height:
        scenario['innerHeight'] = inner_height
    return _node(_PAGE, script, scenario)


@unittest.skipUnless(NODE, 'node is not installed')
class TestTheWordBeingTyped(unittest.TestCase):

    def typed(self, text, caret=None):
        found = _pure('typed', text, len(text) if caret is None else caret)
        return found and (found['word'], found['start'], found['end'])

    def test_is_the_one_the_caret_is_at_the_end_of(self):
        self.assertEqual(self.typed('Die Besp'), ('Besp', 4, 8))
        self.assertEqual(self.typed('Die Besp und', 8), ('Besp', 4, 8))

    def test_not_one_the_caret_is_inside_or_in_front_of(self):
        self.assertIsNone(self.typed('Die Besprechung', 8))
        self.assertIsNone(self.typed('Die Besprechung', 4))
        self.assertIsNone(self.typed('Die ', 4))

    def test_in_every_part_of_a_note_the_spell_check_reads(self):
        for text in ('- Besp', '1. Besp', '> Besp', '# Besp', '**Besp', '**Besp**', '_Besp_', '~~Besp',
                     '~~Besp~~', '[Besp', '[Besp](x)', '**x** Besp **y**', '`x` Besp', 'Text\n\nBesp',
                     '- [ ] Besp', '## Kopf Besp'):
            with self.subTest(text=text):
                caret = text.index('Besp') + 4
                self.assertEqual(self.typed(text, caret), ('Besp', caret - 4, caret))

    def test_and_in_none_it_does_not(self):
        for text in ('`a Besp`', '```\nBesp', '~~~\ncode\nBesp', '[Text](https://x.de/Besp)',
                     '[x](Besp)', 'https://example.com/Besp', 'www.Besp', 'an max@firma.Besp'):
            with self.subTest(text=text):
                self.assertIsNone(self.typed(text, text.rindex('Besp') + 4))

    def test_what_is_not_closed_yet_is_text_to_the_spell_check_and_here(self):
        """Until its closing mark is typed, a code span or a link is the words in it."""
        for text in ('`a` `Besp', '[x](Besp', 'max@Besp'):
            with self.subTest(text=text):
                self.assertEqual(self.typed(text), ('Besp', len(text) - 4, len(text)))

    def test_after_a_code_block_again(self):
        self.assertEqual(self.typed('```\ncode\n```\nBesp'), ('Besp', 13, 17))

    def test_what_is_no_word_to_the_spell_check_is_none_here(self):
        for text in ('Besp2', 'snake_Besp', "don'", 'x' * 70):
            with self.subTest(text=text):
                self.assertIsNone(self.typed(text))

    def test_an_apostrophe_inside_is_part_of_it(self):
        self.assertEqual(self.typed("aujourd'h"), ("aujourd'h", 0, 9))

    def test_finding_it_changes_nothing_the_overlay_shows(self):
        text = '# Kopf\n- **Besp** und `code` [Link](http://x.de) _kursiv_\n```\nBesp\n```\n> Zitat'
        for caret in range(len(text) + 1):
            plain, probed = _pure('highlight', KNOWN, text, caret)
            self.assertEqual(plain, probed)


@unittest.skipUnless(NODE, 'node is not installed')
class TestWhatIsOffered(unittest.TestCase):

    def offered(self, text, known=None, most=6, language='en'):
        found = _pure('completion', KNOWN if known is None else known, text, len(text), most, language)
        return found and found['words']

    def test_the_known_words_it_begins(self):
        self.assertEqual(self.offered('Die Besp'), ['Besprechung', 'Besprechungen'])

    def test_only_from_three_letters_on(self):
        self.assertIsNone(self.offered('Be'))
        self.assertEqual(self.offered('Bes'), ['Besprechung', 'Besprechungen'])

    def test_three_letters_not_three_characters(self):
        """An accent typed as a mark after its letter is no letter of its own."""
        self.assertIsNone(self.offered('ré', known={'fr': ['réunion']}))
        self.assertEqual(self.offered('ré', known={'fr': ['réunion', 'rêve']}), None)
        self.assertEqual(self.offered('réu', known={'fr': ['réunion']}), ['réunion'])

    def test_from_every_language_alphabetically_each_once(self):
        self.assertEqual(self.offered('proj'), ['project', 'Projekt'])
        self.assertEqual(self.offered('Serv', known={'de': ['Service'], 'en': ['Service']}), ['Service'])

    def test_capitals_do_not_count_in_finding_them(self):
        self.assertEqual(self.offered('pro'), ['project', 'Projekt'])
        self.assertEqual(self.offered('PROJ'), ['PROJECT', 'PROJEKT'])

    def test_each_written_the_way_the_beginning_was(self):
        """A word with capitals of its own keeps them; one in lower case takes the beginning's."""
        self.assertEqual(self.offered('Proj'), ['Project', 'Projekt'])
        self.assertEqual(self.offered('hau'), ['haus', 'Hausaufgabe'])
        self.assertEqual(self.offered('Hau'), ['Haus', 'Hausaufgabe'])

    def test_a_beginning_in_capitals_goes_on_in_capitals_whatever_the_word(self):
        self.assertEqual(self.offered('HAU'), ['HAUS', 'HAUSAUFGABE'])
        self.assertEqual(self.offered('INV'), ['INVOICE'])

    def test_a_sharp_s_however_the_beginning_writes_it(self):
        self.assertEqual(self.offered('Stras'), ['Straße'])
        self.assertEqual(self.offered('straß'), ['Straße'])
        self.assertEqual(self.offered('STRAẞ'), ['STRASSE'])

    def test_only_words_longer_than_what_was_typed(self):
        self.assertEqual(self.offered('HAUS'), ['HAUSAUFGABE'])
        self.assertIsNone(self.offered('Besprechungen'))
        self.assertIsNone(self.offered('besprechungen'))

    def test_in_the_order_of_the_interface_language_s_alphabet(self):
        known = {'de': ['Verzug', 'Veränderung', 'Vertrag'], 'cs': ['prahy', 'prach']}
        self.assertEqual(self.offered('Ver', known=known, language='de'), ['Veränderung', 'Vertrag', 'Verzug'])
        self.assertEqual(self.offered('pra', known=known, language='cs'), ['prahy', 'prach'])
        self.assertEqual(self.offered('pra', known=known, language='en'), ['prach', 'prahy'])

    def test_no_more_than_asked_the_first_ones_alphabetically(self):
        known = {'de': ['Prob%s' % letter for letter in 'hgfedcba']}
        self.assertEqual(self.offered('pro', known=known, most=3), ['Proba', 'Probb', 'Probc'])

    def test_nothing_known_nothing_offered(self):
        self.assertIsNone(self.offered('Besp', known={}))
        self.assertIsNone(self.offered('Xyz'))

    def test_in_any_script(self):
        self.assertEqual(self.offered('pří'), ['příliš'])

    def test_among_very_many_words_quickly_and_the_same(self):
        """The words are found by halving; this is every word read one by one."""
        words = ['Wort' + ''.join(chr(97 + number // 26 ** place % 26) for place in (3, 2, 1, 0))
                 for number in range(20000)] + ['Besprechung', 'besprechen', 'Bestand']
        found = _pure('completion', {'de': words}, 'Bespr', 5, 6)
        self.assertEqual(found['words'], ['Besprechen', 'Besprechung'])
        found = _pure('completion', {'de': words}, 'Wortbc', 6, 3)
        self.assertEqual(found['words'], ['Wortbcaa', 'Wortbcab', 'Wortbcac'])


@unittest.skipUnless(NODE, 'node is not installed')
class TestTyping(unittest.TestCase):

    def test_a_list_once_three_letters_are_typed_and_it_follows_them(self):
        seen = _page([{'type': 'Die Be'}, {'type': 's'}, {'type': 'p'}, {'type': 'r'}, {'type': 'echungen'}])
        self.assertEqual([step['words'] for step in seen],
                         [None, ['Besprechung', 'Besprechungen'], ['Besprechung', 'Besprechungen'],
                          ['Besprechung', 'Besprechungen'], None])

    def test_under_the_beginning_of_the_word(self):
        seen = _page([{'type': 'Hallo\nDie Bes'}])
        self.assertEqual(seen[-1]['at'], ['42px', '140px'])

    def test_or_above_it_where_there_is_no_room_below(self):
        seen = _page([{'type': 'Hallo\nDie Bes'}], inner_height=170)
        self.assertEqual(seen[-1]['at'], ['42px', '74px'])

    def test_in_the_alphabet_of_the_interface_s_language(self):
        """Czech sorts ch after h; the interface's language is the first the page is given."""
        known = {'cs': ['prahy', 'prach']}
        self.assertEqual(_page([{'type': 'pra'}], spell=_spell(known, order=('cs', 'en')))[-1]['words'],
                         ['prahy', 'prach'])
        self.assertEqual(_page([{'type': 'pra'}], spell=_spell(known, order=('en', 'cs')))[-1]['words'],
                         ['prach', 'prahy'])

    def test_a_list_a_screen_reader_can_tell_as_one(self):
        seen = _page([{'type': 'Bes'}])
        self.assertEqual(seen[-1]['role'], ['listbox', 'option', 'option'])
        self.assertEqual(seen[-1]['ariaSelected'], ['false', 'false'])

    def test_none_without_a_spell_check(self):
        self.assertIsNone(_page([{'type': 'Die Besp'}], off=True)[-1]['words'])

    def test_none_for_what_was_pasted(self):
        self.assertIsNone(_page([{'paste': 'Die Besp'}])[-1]['words'])

    def test_none_while_an_accent_is_composed_and_the_list_once_it_is_done(self):
        seen = _page([{'type': 'r'}, {'compose': 'éu'}], spell=_spell({'fr': ['réunion']}))
        self.assertEqual(seen[-1]['words'], ['réunion'])
        seen = _page([{'type': 'r'}, {'compose': 'éu', 'end': False}], spell=_spell({'fr': ['réunion']}))
        self.assertIsNone(seen[-1]['words'])

    def test_a_word_just_added_on_the_page_is_offered_at_once(self):
        """Before the file has it: the redraw that brings it back may still be under way."""
        seen = _page([{'rightClick': 'Termin'}, {'menu': 'Deutsch'}, {'clickNote': 7}, {'type': 'und ter'}],
                     value='Termin ', spell=_spell({'de': ['Besprechung']}))
        self.assertTrue(seen[0]['prevented'] and seen[0]['menu'])
        self.assertEqual(seen[-1]['words'], ['Termin'])

    def test_a_word_known_since_the_page_was_drawn_is_offered(self):
        """
        A word added on the page comes back with the next redraw, and
        Streamlit then puts a new frame there; the fields go on with that one.
        """
        known = {'de': ['Besprechung']}
        seen = _page([{'type': 'Die Ter'}, {'frame': 0}, {'type': 'm'}, {'key': 'ArrowDown'}, {'key': 'Enter'}],
                     spell=_spell(known), frames=[{'de': ['Besprechung', 'Termin']}])
        self.assertEqual([step['words'] for step in seen[:3]], [None, None, ['Termin']])
        self.assertEqual(seen[-1]['value'], 'Die Termin')


@unittest.skipUnless(NODE, 'node is not installed')
class TestPickingOne(unittest.TestCase):

    def test_the_arrow_keys_move_through_the_list_and_round(self):
        seen = _page([{'type': 'Bes'}, {'key': 'ArrowDown'}, {'key': 'ArrowDown'}, {'key': 'ArrowDown'},
                      {'key': 'ArrowUp'}])
        self.assertEqual([step['picked'] for step in seen], [-1, 0, 1, 0, 1])
        self.assertEqual(seen[2]['ariaSelected'], ['false', 'true'])
        self.assertTrue(all(step['prevented'] for step in seen[1:]))
        self.assertTrue(all(step['selection'] == [3, 3] for step in seen))

    def test_up_first_picks_the_last(self):
        self.assertEqual(_page([{'type': 'Bes'}, {'key': 'ArrowUp'}])[-1]['picked'], 1)

    def test_enter_puts_the_picked_one_in_place_of_what_was_typed(self):
        seen = _page([{'type': 'Die bes'}, {'key': 'ArrowDown'}, {'key': 'ArrowDown'}, {'key': 'Enter'}],
                     value='')
        self.assertEqual(seen[-1]['value'], 'Die Besprechungen')
        self.assertEqual(seen[-1]['selection'], [17, 17])
        self.assertTrue(seen[-1]['prevented'])
        self.assertIsNone(seen[-1]['words'])
        self.assertTrue(seen[-1]['focused'])

    def test_and_offers_nothing_for_the_word_it_has_just_put_in(self):
        """Besprechung begins Besprechungen; the list must not open again for it."""
        seen = _page([{'type': 'bes'}, {'key': 'ArrowDown'}, {'key': 'Enter'}])
        self.assertEqual((seen[-1]['value'], seen[-1]['words']), ('Besprechung', None))

    def test_in_the_middle_of_the_note(self):
        seen = _page([{'select': [4, 4]}, {'type': 'Proj'}, {'key': 'ArrowDown'}, {'key': 'ArrowDown'},
                      {'key': 'Enter'}], value='Das  ist')
        self.assertEqual(seen[-1]['value'], 'Das Projekt ist')
        self.assertEqual(seen[-1]['selection'], [11, 11])

    def test_enter_with_nothing_picked_is_enter(self):
        seen = _page([{'type': 'Die Bes'}, {'key': 'Enter'}])
        self.assertEqual((seen[-1]['value'], seen[-1]['words']), ('Die Bes\n', None))
        self.assertFalse(seen[-1]['prevented'])

    def test_and_in_a_list_the_next_item(self):
        seen = _page([{'type': '- Bes'}, {'key': 'Enter'}])
        self.assertEqual((seen[-1]['value'], seen[-1]['words']), ('- Bes\n- ', None))

    def test_shift_enter_is_a_new_line_even_with_one_picked(self):
        seen = _page([{'type': 'Bes'}, {'key': 'ArrowDown'}, {'key': 'Enter', 'shift': True}])
        self.assertEqual((seen[-1]['value'], seen[-1]['words']), ('Bes\n', None))

    def test_enter_with_ctrl_or_cmd_or_while_composing_is_not_the_list_s(self):
        """Ctrl+Enter and Cmd+Enter apply the note in Streamlit."""
        for modifier in ('ctrl', 'meta', 'composing'):
            with self.subTest(modifier=modifier):
                seen = _page([{'type': 'Bes'}, {'key': 'ArrowDown'}, {'key': 'Enter', modifier: True}])
                self.assertFalse(seen[-1]['prevented'])
                self.assertNotIn('Besprechung', seen[-1]['value'])

    def test_arrows_with_a_modifier_move_the_caret_not_the_pick(self):
        for modifier, key in (('meta', 'ArrowDown'), ('ctrl', 'ArrowDown'), ('alt', 'ArrowUp')):
            with self.subTest(modifier=modifier, key=key):
                seen = _page([{'type': 'Bes'}, {'key': 'ArrowDown'}, {'key': key, modifier: True}])
                self.assertFalse(seen[-1]['prevented'])
                self.assertIn(seen[-1]['picked'], (0, None))

    def test_a_click_on_a_list_the_note_has_changed_under_puts_nothing_in(self):
        seen = _page([{'type': 'Die Bes'}, {'setValue': 'Ganz anders'}, {'click': 1}])
        self.assertEqual((seen[-1]['value'], seen[-1]['words']), ('Ganz anders', None))

    def test_a_click_puts_one_in_and_leaves_the_caret_in_the_note(self):
        seen = _page([{'type': 'Die Bes'}, {'click': 1}])
        self.assertEqual(seen[-1]['value'], 'Die Besprechungen')
        self.assertTrue(seen[-1]['focused'])
        self.assertEqual(seen[-1]['blurs'], 0)     # never left it, which in Streamlit would apply the note
        self.assertIsNone(seen[-1]['words'])

    def test_a_click_on_the_list_s_edge_leaves_the_caret_and_the_list(self):
        seen = _page([{'type': 'Die Bes'}, {'clickList': True}])
        self.assertEqual(seen[-1]['value'], 'Die Bes')
        self.assertTrue(seen[-1]['focused'])
        self.assertEqual(seen[-1]['blurs'], 0)
        self.assertEqual(seen[-1]['words'], ['Besprechung', 'Besprechungen'])


@unittest.skipUnless(NODE, 'node is not installed')
class TestTheListGoes(unittest.TestCase):

    def test_with_escape_and_the_caret_stays_in_the_note(self):
        seen = _page([{'type': 'Bes'}, {'key': 'Escape'}])
        self.assertIsNone(seen[-1]['words'])
        self.assertTrue(seen[-1]['focused'])
        self.assertTrue(seen[-1]['prevented'])

    def test_and_escape_once_it_is_gone_leaves_the_note_as_before(self):
        seen = _page([{'type': 'Bes'}, {'key': 'Escape'}, {'key': 'Escape'}])
        self.assertFalse(seen[-1]['focused'])

    def test_when_the_caret_leaves_the_word(self):
        seen = _page([{'type': 'Bes'}, {'key': 'ArrowLeft'}])
        self.assertIsNone(seen[-1]['words'])

    def test_when_more_than_the_caret_is_selected(self):
        seen = _page([{'type': 'Bes'}, {'key': 'ArrowLeft', 'shift': True}])
        self.assertIsNone(seen[-1]['words'])
        self.assertFalse(seen[-1]['prevented'])

    def test_when_everything_was_selected_without_a_key(self):
        """Select All from the menu bar: neither a key nor a click, perhaps a select event."""
        for event in (False, True):
            with self.subTest(event=event):
                seen = _page([{'type': 'Die Bes'}, {'select': [0, 7], 'event': event}, {'key': 'ArrowDown'},
                              {'key': 'Enter'}])
                self.assertFalse(seen[2]['prevented'])
                self.assertIsNone(seen[2]['words'])
                # ArrowDown went to the end of the line, as it does with nothing to pick.
                self.assertEqual((seen[-1]['value'], seen[-1]['prevented']), ('Die Bes\n', False))
                if event:
                    self.assertIsNone(seen[1]['words'])

    def test_a_key_that_finds_the_list_left_behind_is_the_note_s(self):
        """Select All from the menu bar, then Tab: the lines are indented, the focus stays."""
        seen = _page([{'type': 'Die Bes'}, {'select': [0, 7]}, {'key': 'Tab'}])
        self.assertEqual(seen[-1]['value'], '  Die Bes')
        self.assertTrue(seen[-1]['prevented'])
        self.assertTrue(seen[-1]['focused'])
        self.assertIsNone(seen[-1]['words'])

    def test_when_the_note_was_changed_under_it_the_keys_are_the_note_s(self):
        """Streamlit drew the field again with another word where the caret is."""
        seen = _page([{'type': 'Die Bes'}, {'setValue': 'Die Bxs'}, {'key': 'ArrowDown'}, {'key': 'Enter'}])
        self.assertFalse(seen[2]['prevented'])
        self.assertIsNone(seen[2]['words'])
        self.assertEqual((seen[-1]['value'], seen[-1]['prevented']), ('Die Bxs\n', False))

    def test_escape_on_a_list_left_behind_closes_it_and_the_caret_stays(self):
        """The note was drawn again, or its selection moved, with no key, no input and no
        select event: the list is still shown, and Escape is still the list's."""
        for moved in ({'setValue': 'Ganz anders'}, {'select': [0, 7]}):
            with self.subTest(moved=moved):
                seen = _page([{'type': 'Die Bes'}, moved, {'key': 'Escape'}])
                self.assertEqual(seen[1]['words'], ['Besprechung', 'Besprechungen'])
                self.assertIsNone(seen[-1]['words'])
                self.assertTrue(seen[-1]['focused'])
                self.assertEqual(seen[-1]['blurs'], 0)
                self.assertTrue(seen[-1]['prevented'])

    def test_when_the_word_is_finished(self):
        seen = _page([{'type': 'Bes'}, {'type': ' '}])
        self.assertIsNone(seen[-1]['words'])

    def test_a_letter_less_follows_until_there_are_fewer_than_three(self):
        seen = _page([{'type': 'Besp'}, {'key': 'Backspace'}, {'key': 'Backspace'}])
        self.assertEqual([step['words'] for step in seen],
                         [['Besprechung', 'Besprechungen'], ['Besprechung', 'Besprechungen'], None])

    def test_but_deleting_does_not_open_one(self):
        seen = _page([{'type': 'Bespx '}, {'key': 'Backspace'}, {'key': 'Backspace'}])
        self.assertEqual([step['words'] for step in seen], [None, None, None])

    def test_with_a_click_into_the_note_or_elsewhere(self):
        self.assertIsNone(_page([{'type': 'Bes'}, {'clickNote': 1}])[-1]['words'])
        self.assertIsNone(_page([{'type': 'Bes'}, {'clickAway': True}])[-1]['words'])

    def test_when_the_note_is_left_without_a_click(self):
        self.assertIsNone(_page([{'type': 'Bes'}, {'blur': True}])[-1]['words'])

    def test_when_the_spell_check_s_menu_opens(self):
        seen = _page([{'type': 'Die Bes'}, {'rightClick': 'Bes'}])
        self.assertEqual((seen[-1]['words'], seen[-1]['menu']), (None, True))

    def test_when_the_window_is_left(self):
        self.assertIsNone(_page([{'type': 'Bes'}, {'leaveWindow': True}])[-1]['words'])

    def test_it_follows_its_word_as_the_page_scrolls(self):
        seen = _page([{'type': 'Hallo\nDie Bes'}, {'scrollPage': 30}])
        self.assertEqual([step['at'] for step in seen], [['42px', '140px'], ['42px', '110px']])

    def test_when_the_page_scrolls_its_word_out_of_the_window(self):
        # -750: below the window's 800 high, though not past its 1000 wide.
        for shift in (250, -750):
            with self.subTest(shift=shift):
                seen = _page([{'type': 'Hallo\nDie Bes'}, {'scrollPage': shift}, {'key': 'ArrowDown'}])
                self.assertIsNone(seen[1]['words'])
                self.assertFalse(seen[2]['prevented'])

    def test_it_follows_its_word_as_the_window_is_resized(self):
        seen = _page([{'type': 'Hallo\nDie Bes'}, {'resizeWindow': 100}])
        self.assertEqual([step['at'] for step in seen], [['42px', '140px'], ['142px', '140px']])

    def test_it_follows_its_word_as_the_field_is_resized(self):
        seen = _page([{'type': 'Hallo\nDie Bes'}, {'fieldResized': 100}])
        self.assertEqual([step['at'] for step in seen], [['42px', '140px'], ['142px', '140px']])

    def test_and_when_it_is_scrolled_below_the_field(self):
        seen = _page([{'scroll': 60}, {'type': 'Bes'}, {'scroll': 0}], value='x\n' * 11)
        self.assertEqual(seen[1]['words'], ['Besprechung', 'Besprechungen'])
        self.assertIsNone(seen[-1]['words'])

    def test_when_its_word_is_scrolled_out_of_sight_and_follows_it_until_then(self):
        seen = _page([{'type': 'a\nb\nDie Bes'}, {'scroll': 20}, {'scroll': 80}])
        self.assertEqual([step['at'] for step in seen[:2]], [['42px', '160px'], ['42px', '140px']])
        self.assertIsNone(seen[-1]['words'])

    def test_tab_offers_nothing_for_the_lines_it_moves(self):
        seen = _page([{'select': [0, 9]}, {'key': 'Tab'}], value='eins\nBes')
        self.assertEqual(seen[-1]['value'], '  eins\n  Bes')
        self.assertIsNone(seen[-1]['words'])


@unittest.skipUnless(NODE, 'node is not installed')
class TestTheStandInSendsEventsAsABrowserDoes(unittest.TestCase):
    """The page the tests above run on is a stand-in: these keep it to the
    order a browser sends an event in."""

    _PROBE = r"""
    function heard(name, stop) {
      return function (event) { area.value += name + ' '; if (stop) event.stopPropagation(); };
    }
    [[win, 'win'], [doc, 'doc'], [doc.body, 'body'], [host, 'host']].forEach(function (pair) {
      pair[0].addEventListener('mousedown', heard(pair[1]));
      pair[0].addEventListener('mousedown', heard(pair[1] + '+'), true);
    });
    area.addEventListener('mousedown', heard('area'));
    area.addEventListener('mousedown', heard('area+'), true);
    area.addEventListener('select', heard('stop', true));
    area.addEventListener('select', heard('same-node'));
    host.addEventListener('select', heard('host'));
    """

    def test_down_through_every_element_and_back_up(self):
        seen = _node(_PAGE, self._PROBE, {'value': '', 'steps': [{'clickNote': 0}]})
        self.assertEqual(seen[-1]['value'].split(),
                         ['win+', 'doc+', 'body+', 'host+', 'area+', 'area', 'host', 'body', 'doc', 'win'])

    def test_a_stopped_event_still_reaches_the_rest_of_its_node(self):
        seen = _node(_PAGE, self._PROBE, {'value': '', 'steps': [{'select': [0, 0], 'event': True}]})
        self.assertEqual(seen[-1]['value'].split(), ['stop', 'same-node'])


if __name__ == '__main__':
    unittest.main()
