"""
Pictures in the notes (issue #683), as the editor's script takes them: a
picture pasted into a note, or a picture file dropped onto it, is typed in at
the caret as a reference, ``![image](media/image-...png)``, as on GitHub, and
handed to Python through a text field the page does not show.

Two halves, as in tt/markdown_editor.py. Which files are taken, what a
picture is named and described by, where its reference goes and how it is
coloured is text in, text out, and runs under node as it is. What a paste or
a drop does needs a page: the real script runs under node against a stand-in
for one - a note, the hidden field the pictures go to Python through, a
reader for files that answers later, as a browser's does, a clock that stands
still and random digits that do not - and the test looks at what came of
each step. Where the script meets Python, what it hands over is checked
against tt/note_media.py, which stores the pictures and finds them again for
the preview.
"""

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from tt import note_media
from tt.markdown_editor import INDENT, _PURE_JS, editor_html, editor_script

NODE = shutil.which('node')

# The kinds of picture taken and the most one may have, as Python gives them
# to the script (sl/SL_Menu.py, _note_media()).
TYPES = note_media.EXTENSIONS
MOST = note_media.MAX_BYTES

# The most characters of pictures handed over at once, as Python gives it.
# Far more than any picture here has, but where a test says otherwise.
SEND_MOST = 64 * 1024 * 1024

# What a picture without a name of its own is described by. Not "image", so
# that it is seen to come from the labels the page is given.
LABEL = 'Bild'

# The stand-in's clock stands at 4 March 2026, 05:06:07, the computer's own
# time: every part of it below ten, so every one needs its zero.
STAMP = '20260304-050607'

# Its random bytes count up from 0x0a, so the six hex digits the script makes
# of them are these, in this order.
FIRST, SECOND, THIRD, FOURTH = '0a0b0c', '0d0e0f', '101112', '131415'

PNG = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR'
JPEG = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00'
GIF = b'GIF89a\x01\x00\x01\x00\x00'
WEBP = b'RIFF\x1a\x00\x00\x00WEBPVP8 '

_PURE = """
const fs = require('fs');
eval(fs.readFileSync(process.argv[2], 'utf8'));
const calls = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const out = calls.map(function (call) {
  const a = call.args;
  switch (call.fn) {
    case 'take': return tcPicturesToTake(a[0], a[1], a[2], a[3]);
    case 'name': return tcPictureName(a[0], new Date(a[1][0], a[1][1] - 1, a[1][2], a[1][3], a[1][4], a[1][5]),
                                      a[2]);
    case 'alt': return a.length > 1 ? tcPictureAlt(a[0], a[1]) : tcPictureAlt(undefined, a[0]);
    case 'markdown': return tcPictureMarkdown(a[0], a[1], a[2]);
    case 'insert': return tcPictureInsert(a[0], a[1], a[2], a[3], a[4]);
    case 'highlight': return tcHighlight(a[0], a[1] ? tcKnownIndex(a[1]) : null);
  }
});
process.stdout.write(JSON.stringify(out));
"""

# A page with one note on it, already focused, the text field the pictures
# are handed to Python through, and what a browser sends as files are pasted
# or dragged - a paste's own text put in when the script does not prevent it.
# Around the note: the element Streamlit draws it in and the page, and
# beside it a file uploader.
_PAGE = r"""
const fs = require('fs');
const script = fs.readFileSync(process.argv[2], 'utf8');
const scenario = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const timers = [];
// The frame's own timers - those it waits for Python's answer with - kept
// apart: run only when a step says time goes by, and never once their frame
// has gone. With each, the delay it was asked for.
const later = [];
const delays = [];
const log = [];       // what happened to the note and to the hidden field, in order
const handed = [];    // the values put into the hidden field the way React notices
const direct = [];    // those put in the way React takes for its own, and never reports
const sent = [];      // the events sent to the hidden field
const reads = [];     // the names of the files read
let doc;
let blurs = 0;
let fieldThere = true;

// The computer's clock, standing still: 4 March 2026, 05:06:07, its own
// time. A date asked for by its parts is that date.
const RealDate = Date;
const NOW = new RealDate(2026, 2, 4, 5, 6, 7).getTime();
global.Date = class extends RealDate {
  constructor(...args) {
    if (args.length) { super(...args); } else { super(NOW); }
  }
  static now() { return NOW; }
};

// Random bytes, counted up from 0x0a.
let nextByte = 0x0a;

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
    // The one kind of selector the script asks it for: [data-testid="..."].
    closest(selector) {
      const wanted = /^\[data-testid="([^"]*)"\]$/.exec(selector);
      if (!wanted) throw new Error('the stand-in does not know the selector ' + selector);
      for (let n = this; n; n = n.parentElement) {
        if (n.getAttribute && n.getAttribute('data-testid') === wanted[1]) return n;
      }
      return null;
    },
    get isConnected() {
      for (let n = this; n; n = n.parentElement) { if (n === doc.body || n === doc.head) return true; }
      return false;
    },
    get textContent() { return this._text; },
    set textContent(value) { this._text = String(value); },
    get innerHTML() { return this._html; },
    set innerHTML(value) { this._html = value; this._text = unescapeHtml(value); },
    getBoundingClientRect() { return {left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0}; },
    querySelectorAll() { return []; }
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
// A page that does not let the frame give the note the focus, if the
// scenario says so: the focus stays where it is.
area.focus = function () {
  if (scenario.focusIgnored) {
    log.push('focus ignored');
    return;
  }
  if (doc.activeElement !== this) {
    log.push('focus');
    doc.activeElement = this;
  }
};
area.dispatchEvent = function (event) {
  fire(this, Object.assign({}, event));
  return true;
};
area.blur = function () {
  if (doc.activeElement === this) {
    blurs += 1;
    log.push('blur');
    doc.activeElement = doc.body;
    fire(this, {type: 'blur'});
  }
};
area.getBoundingClientRect = function () {
  return {left: 10, top: 100, right: 510, bottom: 300, width: 500, height: 200};
};

// The hidden text area the pictures go to Python through, as React has it:
// a value set through the setter of the element's prototype is a change
// React notices and hands Streamlit; one set through the setter React puts
// on the element itself is one it takes for its own doing, and never
// reports. The note's prototype is the same: see further down.
function HTMLTextAreaElement() {}
const hidden = Object.create(HTMLTextAreaElement.prototype);
hidden.tagName = 'TEXTAREA';
// What Python puts into it when it is first drawn: its answer, with nothing
// dealt with yet. See answerOf().
hidden.current = '{"handled": [], "answered": null}';
// A one-line field's setter, as a browser has it, takes no other element.
function HTMLInputElement() {}
Object.defineProperty(HTMLInputElement.prototype, 'value', {
  get() { return this.current; },
  set(value) {
    if (this.tagName !== 'INPUT') { throw new TypeError('Illegal invocation'); }
    this.current = String(value);
  }
});
Object.defineProperty(hidden, 'value', {
  get() { return this.current; },
  set(value) { this.current = String(value); direct.push(String(value)); }
});
hidden.dispatchEvent = function (event) {
  sent.push({kind: event.kind, type: event.type, key: event.key === undefined ? null : event.key,
             keyCode: event.keyCode === undefined ? null : event.keyCode, bubbles: !!event.bubbles});
  log.push(event.type);
  return true;
};

doc = {
  head: element('head'), body: element('body'), listeners: [],
  getElementById(id) { return find(this.head, id) || find(this.body, id); },
  createElement: element,
  querySelectorAll(selector) { return /textarea/.test(selector) ? [area] : []; },
  // Only a text area: in WebKit a one-line field would cut the pictures short.
  querySelector(selector) {
    const asked = selector.split(',').map(part => part.trim());
    return fieldThere && asked.indexOf('.st-key-tc_note_picture textarea') >= 0 ? hidden : null;
  },
  addEventListener(type, fn, capture) { this.listeners.push([type, fn, !!capture, global.document]); },
  removeEventListener(type, fn, capture) {
    this.listeners = this.listeners.filter(l => !(l[0] === type && l[1] === fn && l[2] === !!capture));
  },
  execCommand(command, ui, text) {
    if (command === 'insertText' && this.activeElement === area) {
      insert(text, 'insertText');
    }
    return true;
  }
};
doc.body.appendChild(host);
host.appendChild(area);
const uploader = element('section');
uploader.setAttribute('data-testid', 'stFileUploader');
const dropZone = element('div');
uploader.appendChild(dropZone);
doc.body.appendChild(uploader);
doc.activeElement = area;
const TARGETS = {note: area, around: host, page: doc.body, uploader: dropZone};

// Reads a file once the handler that asked for it has returned, as a
// browser does: through the page's queue of timers - and, as Chromium does,
// does not call back into a frame that has been taken off the page since;
// WebKit does, if the scenario says it is WebKit. A file marked unreadable
// fails.
function FileReader() {
  const reader = this;
  this.result = null;
  this.readAsDataURL = function (file) {
    reads.push(file.name);
    timers.push([function () {
      if (file.unreadable) {
        reader.onerror({type: 'error'});
        return;
      }
      reader.result = 'data:' + file.type + ';base64,' + file.data;
      reader.onload({type: 'load'});
    }, scenario.webkit ? null : global.document]);
  };
}

// The note's value as React sets it: through the setter of the element's
// prototype, a change React notices - and the hidden text area's.
Object.defineProperty(HTMLTextAreaElement.prototype, 'value', {
  get() { return this.current; },
  set(value) {
    if (this === hidden) {
      this.current = String(value);
      handed.push(this.current);
      log.push('value');
    } else {
      area.value = String(value);
      log.push('note set');
    }
  }
});

// Streamlit's text area: it hands the note over - what Python then has -
// when it is left, or at Ctrl+Enter, and only if it was changed since.
let committed = area.value;
let dirty = false;
function streamlitCommit() {
  if (dirty) {
    committed = area.value;
    dirty = false;
    log.push('commit');
  }
}
area.addEventListener('input', function () { dirty = true; });
area.addEventListener('blur', streamlitCommit);
area.addEventListener('keydown', function (event) {
  if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
    event.preventDefault();
    streamlitCommit();
  }
});

function eventKind(kind) {
  return function (type, init) { this.kind = kind; this.type = type; Object.assign(this, init || {}); };
}

const style = {
  color: 'rgb(49, 51, 63)', fontFamily: 'Source Sans', fontSize: '14px',
  paddingLeft: '12px', paddingRight: '12px', borderLeftWidth: '1px', borderRightWidth: '1px',
  wordBreak: 'normal'
};
const win = {
  document: doc, innerWidth: 1000, innerHeight: 800, listeners: [],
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
  setTimeout(fn) { timers.push([fn, global.document]); return timers.length; },
  clearTimeout() {},
  HTMLInputElement: HTMLInputElement,
  HTMLTextAreaElement: HTMLTextAreaElement,
  Event: eventKind('Event'),
  FocusEvent: eventKind('FocusEvent'),
  KeyboardEvent: eventKind('KeyboardEvent'),
  FileReader: FileReader,
  Uint8Array: Uint8Array,
  crypto: {
    getRandomValues(bytes) {
      for (let at = 0; at < bytes.length; at += 1) { bytes[at] = nextByte & 255; nextByte += 1; }
      return bytes;
    }
  }
};

// What a frame that has been taken off the page left behind is never
// called again - its listeners and its timers - as in a browser.
function alive(l) {
  return !l[3] || l[3].defaultView !== null;
}

function nameOf(node) {
  if (node === win) return 'window';
  if (node === doc) return 'document';
  if (node === area) return 'note';
  return node.tagName.toLowerCase();
}

// An event goes down from the window to its target and, unless it is one
// that does not, back up through the elements around it. Who prevented its
// default first is noted: the page's listeners and the note's own are told
// apart.
const STAYS = ['blur', 'focus', 'scroll'];

function fire(target, props) {
  const event = Object.assign({
    target: target, defaultPrevented: false, preventedBy: null, stopped: false,
    preventDefault() {
      if (!this.defaultPrevented) this.preventedBy = nameOf(this.currentTarget);
      this.defaultPrevented = true;
    },
    stopPropagation() { this.stopped = true; }
  }, props);
  function call(node, capturing) {
    if (event.stopped) return;
    for (const l of (node.listeners || []).slice()) {
      if (l[0] === event.type && l[2] === capturing && alive(l)) {
        event.currentTarget = node;
        l[1](event);
      }
    }
  }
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

function insert(text, inputType) {
  const value = area.value;
  area.value = value.slice(0, area.selectionStart) + text + value.slice(area.selectionEnd);
  area.selectionStart = area.selectionEnd = area.selectionStart + text.length;
  log.push('note');
  fire(area, {type: 'input', inputType: inputType});
}

function flush() {
  while (timers.length) {
    const timer = timers.shift();
    if (alive([null, null, null, timer[1]])) timer[0]();
  }
}

// Time going by for the frame's own timers: each waiting now runs, once.
// A file still being read is not read by it: only at the end of the step,
// unless the step holds it.
function tick() {
  const due = later.splice(0, later.length);
  for (const timer of due) {
    if (alive([null, null, null, timer[1]])) timer[0]();
  }
}

// Python's answer, as sl/SL_Menu.py's _media_answer() writes it into the
// field - json.dumps(), spaces and all: the ids it has dealt with, and the
// "at" of the newest hand-over, unless the step names another.
function answerOf(step) {
  const newest = handed.length ? JSON.parse(handed[handed.length - 1]).at : null;
  const answered = 'answeredHandOver' in step ? JSON.parse(handed[step.answeredHandOver]).at
                   : 'answered' in step ? step.answered : newest;
  return '{"handled": [' + step.answer.map(id => JSON.stringify(id)).join(', ') + '], "answered": '
         + JSON.stringify(answered) + '}';
}

// What a browser hands with a paste or a drop. Lists as a browser has them:
// a length and an index, none of an array's methods. While a drag is under
// way only the kinds of what it carries are known - no file, no text.
function listOf(array) {
  const list = {length: array.length};
  array.forEach(function (x, at) { list[at] = x; });
  return list;
}

function fileOf(spec) {
  return {name: spec.name, type: spec.type, data: spec.data || '', unreadable: !!spec.unreadable,
          size: 'size' in spec ? spec.size : Buffer.from(spec.data || '', 'base64').length};
}

function transfer(spec, dragging) {
  const files = (spec.files || []).map(fileOf);
  const items = (spec.items || []).map(function (item) {
    const file = item.file ? fileOf(item.file) : null;
    return {kind: file ? 'file' : 'string', type: file ? file.type : item.type,
            getAsFile() { return dragging ? null : file; }};
  });
  const types = spec.types || [].concat(
    files.length || items.some(item => item.kind === 'file') ? ['Files'] : [],
    'html' in spec ? ['text/html'] : [], 'text' in spec ? ['text/plain'] : []);
  return {
    files: listOf(dragging ? [] : files), items: listOf(items), types: listOf(types),
    dropEffect: spec.dropEffect || 'none',
    getData(type) {
      if (dragging) return '';
      if (type === 'text/html') return spec.html || '';
      if (type === 'text/plain') return spec.text || '';
      return '';
    }
  };
}

// A frame: its own window and document, which its script sees - also when
// it is called after the frame has gone, as WebKit does. Its timers go
// with it.
function frameWindow(frameDoc) {
  return {
    parent: win,
    setTimeout(fn, delay) {
      later.push([fn, frameDoc]);
      delays.push(delay);
      return later.length;
    }
  };
}

function runFrame(window, document, source) {
  eval(source);
}

global.document = {defaultView: {}};
runFrame(frameWindow(global.document), global.document, script);

const seen = [];
for (const step of scenario.steps) {
  let event = null;
  let data = null;
  if ('paste' in step) {
    data = transfer(step.paste, false);
    event = fire(area, {type: 'paste', clipboardData: data});
    // A paste no one prevented: the browser puts its text in.
    if (!event.defaultPrevented && data.getData('text/plain')) {
      insert(data.getData('text/plain'), 'insertFromPaste');
    }
  } else if ('dragover' in step) {
    data = transfer(step.dragover, true);
    event = fire(TARGETS[step.on || 'note'], {type: 'dragover', dataTransfer: data});
  } else if ('drop' in step) {
    data = transfer(step.drop, false);
    event = fire(TARGETS[step.on || 'note'], {type: 'drop', dataTransfer: data});
  } else if ('select' in step) {
    area.setSelectionRange(step.select[0], step.select[1]);
  } else if ('blur' in step) {
    area.blur();
  } else if ('field' in step) {
    fieldThere = step.field;
  } else if ('compose' in step) {
    // What a composition types goes in before it ends.
    if (step.text) {
      insert(step.text, 'insertCompositionText');
    }
    fire(area, {type: 'composition' + step.compose});
  } else if ('setField' in step) {
    hidden.current = step.setField;
  }
  // Python's answer in the field - before a new frame, should the same
  // redraw bring both.
  if ('answer' in step) {
    hidden.current = answerOf(step);
    log.push('answer');
  }
  if ('leave' in step) {
    // A view without the editor: the frame is taken off the page, and none
    // comes in its place.
    global.document.defaultView = null;
    global.document = {defaultView: {}};
  }
  if ('frame' in step) {
    // Streamlit takes the frame off the page and puts a new one there,
    // given what the page has now.
    global.document.defaultView = null;
    global.document = {defaultView: {}};
    runFrame(frameWindow(global.document), global.document, scenario.frames[step.frame]);
  }
  // Time going by: the frame looks for the answer.
  for (let round = 0; round < ('tick' in step ? step.tick : 'answer' in step ? 1 : 0); round += 1) {
    tick();
  }
  // What was handed over before anything the step left for later was done.
  const handedAtOnce = handed.length;
  // A step that holds leaves it for later still: a file still being read
  // while the next step - a new frame, say - comes.
  if (!step.hold) {
    flush();
  }
  seen.push({
    value: area.value,
    selection: [area.selectionStart, area.selectionEnd],
    focused: doc.activeElement === area,
    committed: committed,
    blurs: blurs,
    prevented: event ? event.defaultPrevented : null,
    preventedBy: event ? event.preventedBy : null,
    dropEffect: data ? data.dropEffect : null,
    handedAtOnce: handedAtOnce,
    handed: handed.slice(),
    direct: direct.slice(),
    sent: sent.slice(),
    log: log.slice(),
    reads: reads.slice(),
    field: hidden.current.slice(0, 200),
    waiting: later.filter(timer => alive([null, null, null, timer[1]])).length,
    delays: delays.slice(),
    now: NOW
  });
}
process.stdout.write(JSON.stringify(seen));
"""


def _node(program, source, payload):
    workspace = tempfile.mkdtemp(prefix='tc-pictures-')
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


def _pure_all(calls):
    source = _PURE_JS.replace('__INDENT__', INDENT).replace('__WIDTH__', str(len(INDENT)))
    return _node(_PURE, source, [{'fn': fn, 'args': list(args)} for fn, *args in calls])


def _pure(fn, *args):
    return _pure_all([(fn,) + args])[0]


def _media(label=LABEL, send_most=SEND_MOST):
    """What Python gives the script, as sl/SL_Menu.py's _note_media() makes it."""
    return {'key': 'tc_note_picture', 'folder': note_media.FOLDER, 'types': dict(TYPES),
            'maxBytes': MOST, 'sendMost': send_most, 'labels': {'picture': label}}


def _page(steps, value='', media=None, off=False, frames=(), focus_ignored=False, webkit=False):
    """
    The steps taken on the stand-in page, and what it looked like after each.
    focus_ignored: the page does not let the frame give the note the focus.
    webkit: a file read by a frame that has gone is still handed to it.
    """
    script = editor_script(['note'], media=None if off else (media or _media()))
    scenario = {'value': value, 'steps': steps, 'focusIgnored': focus_ignored, 'webkit': webkit,
                'frames': [editor_script(['note'], media=frame) for frame in frames]}
    return _node(_PAGE, script, scenario)


def _file(name, kind='image/png', content=PNG, **more):
    """A file as a paste or a drop has it; size= and unreadable= as wanted."""
    spec = {'name': name, 'type': kind, 'data': base64.b64encode(content).decode('ascii')}
    spec.update(more)
    return spec


def _named(random, extension='png'):
    return 'image-%s-%s.%s' % (STAMP, random, extension)


def _reference(random, alt=LABEL, extension='png'):
    return '![%s](media/%s)' % (alt, _named(random, extension))


def _handed(step):
    """What Python was handed through the hidden field, up to this step."""
    return [json.loads(value) for value in step['handed']]


def _encoded(content):
    return base64.b64encode(content).decode('ascii')


@unittest.skipUnless(NODE, 'node is not installed')
class TestWhichFilesAreTakenAsPictures(unittest.TestCase):

    def taken(self, files, html='', most=MOST):
        return _pure('take', files, TYPES, most, html)

    def test_none_without_files(self):
        self.assertIsNone(self.taken([]))
        self.assertIsNone(self.taken([], html='<img src="x.png">'))

    def test_none_with_html_that_has_no_picture_in_it(self):
        """An office program's copy: the text as HTML, and a picture of the text besides."""
        files = [{'type': 'image/png', 'size': 100, 'name': 'image.png'}]
        self.assertIsNone(self.taken(files, html='<p>Statik <b>pruefen</b></p>'))
        self.assertIsNone(self.taken(files, html='<p>siehe <imgur.com></p>'))

    def test_all_with_html_that_has_one(self):
        """A picture copied in a browser comes with HTML that is that picture."""
        files = [{'type': 'image/png', 'size': 100, 'name': 'image.png'}]
        for html in ('<img src="https://x.de/a.png">', '<p>Text<IMG\nsrc=a.png></p>', '<img>'):
            with self.subTest(html=html):
                self.assertEqual(self.taken(files, html=html), {'take': [0], 'refused': []})

    def test_each_kind_python_takes(self):
        for kind in TYPES:
            with self.subTest(kind=kind):
                self.assertEqual(self.taken([{'type': kind, 'size': 100, 'name': 'a'}]),
                                 {'take': [0], 'refused': []})

    def test_anything_else_refused_by_its_kind_and_named(self):
        for kind, name in (('image/svg+xml', 'logo.svg'), ('image/tiff', 'scan.tiff'),
                           ('application/pdf', 'Angebot.pdf'), ('', 'ohne Typ')):
            with self.subTest(kind=kind):
                self.assertEqual(self.taken([{'type': kind, 'size': 100, 'name': name}]),
                                 {'take': [], 'refused': [{'name': name, 'why': 'kind'}]})
        self.assertEqual(self.taken([{'type': 'application/pdf', 'size': 100}]),
                         {'take': [], 'refused': [{'name': '', 'why': 'kind'}]})

    def test_a_type_every_object_has_a_property_for_is_no_kind_taken(self):
        """Looked up in the kinds as a key, "constructor" would be found on any object."""
        for kind in ('constructor', 'toString', '__proto__', 'hasOwnProperty', 'valueOf'):
            with self.subTest(kind=kind):
                self.assertEqual(self.taken([{'type': kind, 'size': 100, 'name': 'x'}]),
                                 {'take': [], 'refused': [{'name': 'x', 'why': 'kind'}]})

    def test_one_larger_than_allowed_refused_by_its_size_and_the_largest_allowed_taken(self):
        self.assertEqual(self.taken([{'type': 'image/png', 'size': MOST + 1, 'name': 'gross.png'}]),
                         {'take': [], 'refused': [{'name': 'gross.png', 'why': 'size'}]})
        self.assertEqual(self.taken([{'type': 'image/png', 'size': MOST, 'name': 'genau.png'}]),
                         {'take': [0], 'refused': []})

    def test_one_that_is_no_picture_refused_as_that_however_large(self):
        """Told it is too large, the user would make it smaller - and have it refused all the same."""
        self.assertEqual(self.taken([{'type': 'application/pdf', 'size': MOST + 1, 'name': 'Plan.pdf'}]),
                         {'take': [], 'refused': [{'name': 'Plan.pdf', 'why': 'kind'}]})

    def test_among_others_each_by_its_own_place(self):
        files = [{'type': 'application/pdf', 'size': 1, 'name': 'a.pdf'},
                 {'type': 'image/png', 'size': 1, 'name': 'b.png'},
                 {'type': 'image/svg+xml', 'size': 1, 'name': 'c.svg'},
                 {'type': 'image/jpeg', 'size': MOST + 1, 'name': 'd.jpg'},
                 {'type': 'image/gif', 'size': 1, 'name': 'e.gif'}]
        self.assertEqual(self.taken(files),
                         {'take': [1, 4], 'refused': [{'name': 'a.pdf', 'why': 'kind'},
                                                      {'name': 'c.svg', 'why': 'kind'},
                                                      {'name': 'd.jpg', 'why': 'size'}]})


@unittest.skipUnless(NODE, 'node is not installed')
class TestTheNameAPictureIsStoredUnder(unittest.TestCase):

    def test_the_date_and_time_with_their_zeros_then_the_random_digits_and_the_extension(self):
        self.assertEqual(_pure('name', 'png', [2026, 3, 4, 5, 6, 7], '0a0b0c'),
                         'image-20260304-050607-0a0b0c.png')
        self.assertEqual(_pure('name', 'webp', [2026, 12, 17, 14, 30, 59], 'a1b2c3'),
                         'image-20261217-143059-a1b2c3.webp')

    def test_a_ten_has_no_zero_in_front(self):
        self.assertEqual(_pure('name', 'png', [2026, 10, 10, 10, 10, 10], '0a0b0c'),
                         'image-20261010-101010-0a0b0c.png')

    def test_is_one_python_stores_a_picture_under(self):
        extensions = sorted(set(TYPES.values()))
        names = _pure_all([('name', extension, [2026, 1, 2, 3, 4, 5], 'ff00a9') for extension in extensions])
        for extension, name in zip(extensions, names):
            with self.subTest(name=name):
                self.assertTrue(note_media.is_name(name))
                self.assertTrue(name.endswith('-ff00a9.' + extension))


@unittest.skipUnless(NODE, 'node is not installed')
class TestWhatAPictureIsDescribedBy(unittest.TestCase):

    def described(self, *names):
        return _pure_all([('alt', name, LABEL) for name in names])

    def test_one_from_the_clipboard_by_the_word_for_a_picture(self):
        """Every pasted picture is called image.png, whatever it shows."""
        self.assertEqual(self.described('image.png', 'IMAGE.PNG', 'Image.jpeg', 'image'), [LABEL] * 4)

    def test_a_file_by_its_name_without_the_extension(self):
        self.assertEqual(self.described('Grundriss EG.png', 'plan.v2.png', 'images.png', 'image (1).png'),
                         ['Grundriss EG', 'plan.v2', 'images', 'image (1)'])

    def test_without_what_markdown_would_read_as_its_own(self):
        self.assertEqual(self.described('Plan [v2] \\ final.png', 'a]b[c.png'), ['Plan v2 final', 'abc'])

    def test_on_one_line_and_trimmed(self):
        self.assertEqual(self.described('Zeile\neins\r\n\tzwei.png', '  Plan  .png', 'a\x00\x7fb.png'),
                         ['Zeile eins zwei', 'Plan', 'a b'])

    def test_no_longer_than_a_hundred_characters_and_no_half_of_one(self):
        """An emoji is two UTF-16 units: cut between them, the description ends in a broken character."""
        self.assertEqual(self.described('x' * 150 + '.png', 'a' * 99 + '😀' + 'tail.png'),
                         ['x' * 100, 'a' * 99 + '😀'])

    def test_and_trimmed_again_where_it_was_cut(self):
        self.assertEqual(self.described('x' * 99 + ' Ende.png'), ['x' * 99])

    def test_by_the_word_for_a_picture_when_nothing_is_left(self):
        self.assertEqual(self.described('', None, '[[]].png', '\\\\.png', '.png', '   .png'), [LABEL] * 6)
        self.assertEqual(_pure('alt', LABEL), LABEL)     # no name at all


@unittest.skipUnless(NODE, 'node is not installed')
class TestTheMarkdownForThePictures(unittest.TestCase):

    def test_one_reference_for_each_into_the_folder_with_what_goes_between(self):
        pictures = [{'alt': 'Plan', 'name': 'a.png'}, {'alt': LABEL, 'name': 'b.gif'}]
        self.assertEqual(_pure('markdown', pictures, 'media', '\n'), '![Plan](media/a.png)\n![Bild](media/b.gif)')
        self.assertEqual(_pure('markdown', pictures, 'bilder', ' '), '![Plan](bilder/a.png) ![Bild](bilder/b.gif)')

    def test_none_for_none(self):
        self.assertEqual(_pure('markdown', [], 'media', '\n'), '')


@unittest.skipUnless(NODE, 'node is not installed')
class TestWhereThePicturesGoInTheNote(unittest.TestCase):
    """tcPictureInsert(): a paragraph of their own where nothing follows on the line, as on GitHub."""

    A = {'alt': 'a', 'name': 'a.png'}
    B = {'alt': 'b', 'name': 'b.png'}
    RA = '![a](media/a.png)'
    RB = '![b](media/b.png)'

    def inserted(self, text, start, end=None, pictures=None):
        """The note after the pictures went in, and where the caret then is."""
        end = start if end is None else end
        action = _pure('insert', text, start, end, pictures or [self.A], 'media')
        self.assertEqual(action['select'], [start, end])
        return text[:start] + action['insert'] + text[end:], action['caret']

    def test_into_an_empty_note_the_reference_alone(self):
        self.assertEqual(self.inserted('', 0), (self.RA, len(self.RA)))

    def test_at_the_end_of_a_line_of_text_a_paragraph_of_its_own(self):
        """A single line break is a space to Markdown: the picture would stand beside the last word."""
        self.assertEqual(self.inserted('Text', 4), ('Text\n\n' + self.RA, 6 + len(self.RA)))

    def test_on_an_empty_line_under_text_the_one_line_break_missing(self):
        self.assertEqual(self.inserted('Text\n', 5), ('Text\n\n' + self.RA, 6 + len(self.RA)))

    def test_after_a_blank_line_no_more(self):
        self.assertEqual(self.inserted('Text\n\n', 6), ('Text\n\n' + self.RA, 6 + len(self.RA)))

    def test_with_text_below_a_blank_line_after_it_and_the_caret_after_the_reference(self):
        for text in ('Text\nMehr', 'Text\n\nMehr'):
            with self.subTest(text=text):
                self.assertEqual(self.inserted(text, 4),
                                 ('Text\n\n%s\n\nMehr' % self.RA, 6 + len(self.RA)))

    def test_blanks_after_the_caret_are_nothing_following_on_the_line_a_tab_as_well(self):
        """A tab left at the end of a line is no text: the picture would stand beside the last word."""
        for blank in (' ', '\t', ' \t'):
            with self.subTest(blank=blank):
                self.assertEqual(self.inserted('Text' + blank, 4),
                                 ('Text\n\n%s%s' % (self.RA, blank), 6 + len(self.RA)))

    def test_in_front_of_text_where_the_caret_is(self):
        self.assertEqual(self.inserted('Vorher Nachher', 7), ('Vorher %sNachher' % self.RA, 7 + len(self.RA)))

    def test_in_place_of_a_selection_inside_a_line(self):
        self.assertEqual(self.inserted('Hier kommt XXX hin', 11, 14),
                         ('Hier kommt %s hin' % self.RA, 11 + len(self.RA)))

    def test_in_a_list_item_or_a_quote_where_the_caret_is(self):
        """There it is meant to be part of the item; a paragraph would end the list."""
        for line in ('- Punkt ', '1. Schritt ', '> Zitat ', '- [ ] Aufgabe '):
            with self.subTest(line=line):
                self.assertEqual(self.inserted(line, len(line)), (line + self.RA, len(line) + len(self.RA)))

    def test_two_as_paragraphs_with_an_empty_line_between_or_inline_with_a_space(self):
        self.assertEqual(self.inserted('', 0, pictures=[self.A, self.B]),
                         ('%s\n\n%s' % (self.RA, self.RB), len(self.RA) + 2 + len(self.RB)))
        self.assertEqual(self.inserted('x y', 2, pictures=[self.A, self.B]),
                         ('x %s %sy' % (self.RA, self.RB), 2 + len(self.RA) + 1 + len(self.RB)))


@unittest.skipUnless(NODE, 'node is not installed')
class TestTheReferenceInTheColouredNote(unittest.TestCase):

    def test_is_coloured_as_a_link_is_with_its_mark_dimmed_with_the_bracket(self):
        picture, link = _pure_all([('highlight', '![alt](media/x.png)', None),
                                   ('highlight', '[alt](media/x.png)', None)])
        self.assertIn('<span class="tcm">[</span>', link)
        self.assertEqual(picture, link.replace('<span class="tcm">[</span>', '<span class="tcm">![</span>', 1))
        self.assertIn('<span class="tcu">media/x.png</span>', picture)

    def test_an_exclamation_mark_apart_from_the_bracket_is_text(self):
        html = _pure('highlight', 'Toll! [a](b)', None)
        self.assertTrue(html.startswith('Toll! <span class="tcm">[</span>'), html)

    def test_of_two_exclamation_marks_before_it_only_the_second_is_its_mark(self):
        """The first is the end of a sentence, and the preview shows it as one."""
        html = _pure('highlight', 'Achtung!![Plan](media/x.png)', None)
        self.assertTrue(html.startswith('Achtung!<span class="tcm">![</span>'), html)

    def test_its_address_is_no_word_to_the_spell_check(self):
        html = _pure('highlight', 'Text ![Grundriss](media/image-20260304-050607-0a0b0c.png)', {'de': []})
        self.assertIn('<span class="tcu">media/image-20260304-050607-0a0b0c.png</span>', html)
        self.assertIn('<span class="tcx">Grundriss</span>', html)


@unittest.skipUnless(NODE, 'node is not installed')
class TestPastingAPicture(unittest.TestCase):

    def test_puts_its_reference_in_place_of_what_is_selected_and_the_caret_after_it(self):
        seen = _page([{'select': [11, 14]}, {'paste': {'files': [_file('image.png')]}}],
                     value='Hier kommt XXX hin')
        reference = _reference(FIRST)
        self.assertEqual(seen[-1]['value'], 'Hier kommt %s hin' % reference)
        self.assertEqual(seen[-1]['selection'], [11 + len(reference)] * 2)
        self.assertEqual((seen[-1]['prevented'], seen[-1]['preventedBy']), (True, 'note'))
        self.assertTrue(seen[-1]['focused'])

    def test_at_the_end_of_a_line_as_a_paragraph_of_its_own(self):
        seen = _page([{'select': [8, 8]}, {'paste': {'files': [_file('image.png')]}}], value='Seite 1\n\nSeite 2')
        reference = _reference(FIRST)
        self.assertEqual(seen[-1]['value'], 'Seite 1\n\n%s\n\nSeite 2' % reference)
        self.assertEqual(seen[-1]['selection'], [9 + len(reference)] * 2)

    def test_described_in_the_language_of_the_page(self):
        seen = _page([{'paste': {'files': [_file('image.png')]}}], media=_media(label='obrázek'))
        self.assertEqual(seen[-1]['value'], _reference(FIRST, alt='obrázek'))

    def test_in_the_language_of_the_newest_frame(self):
        """The interface's language was changed: the page stays, the frame is a new one."""
        seen = _page([{'frame': 0}, {'paste': {'files': [_file('image.png')]}}], frames=[_media(label='obrázek')])
        self.assertEqual(seen[-1]['value'], _reference(FIRST, alt='obrázek'))

    def test_a_file_with_a_name_of_its_own_by_that_under_the_extension_of_its_kind(self):
        seen = _page([{'paste': {'files': [_file('Grundriss EG.jpeg', 'image/jpeg', JPEG)]}}])
        self.assertEqual(seen[-1]['value'], _reference(FIRST, alt='Grundriss EG', extension='jpg'))

    def test_hands_it_to_python_through_the_hidden_field(self):
        """
        Set the way React notices - through the setter of the element's
        prototype, not the one React puts on the element - and then left,
        which is when Streamlit's text area hands a value over. A text area,
        not a text field: see test_offers_the_pictures_a_text_area_only().
        """
        seen = _page([{'paste': {'files': [_file('image.png')]}}])
        last = seen[-1]
        self.assertEqual(_handed(last), [{
            'pictures': [{'id': _named(FIRST), 'name': _named(FIRST), 'file': 'image.png',
                          'note': 'note', 'data': _encoded(PNG)}],
            'refused': [], 'more': False, 'at': last['now']}])
        self.assertEqual(last['direct'], [])
        self.assertEqual(last['sent'], [
            {'kind': 'Event', 'type': 'input', 'key': None, 'keyCode': None, 'bubbles': True},
            {'kind': 'FocusEvent', 'type': 'focusout', 'key': None, 'keyCode': None, 'bubbles': True},
            {'kind': 'KeyboardEvent', 'type': 'keypress', 'key': 'Enter', 'keyCode': 13, 'bubbles': True}])

    def test_once_it_is_read_and_not_before(self):
        seen = _page([{'paste': {'files': [_file('image.png')]}}])
        self.assertEqual(seen[-1]['handedAtOnce'], 0)
        self.assertEqual(seen[-1]['reads'], ['image.png'])
        self.assertEqual(len(seen[-1]['handed']), 1)

    def test_and_the_note_keeps_the_focus_with_the_caret_after_the_reference(self):
        """
        The note is handed over first - so that the reference is safe should
        the redraw draw the note as a new one - but not left, which would take
        the focus away while the user goes on typing: Ctrl+Enter, which
        Streamlit's text area takes as leaving it.
        """
        seen = _page([{'paste': {'files': [_file('image.png')]}}], value='Text')
        last = seen[-1]
        self.assertEqual(last['log'], ['note', 'commit', 'value', 'input', 'focusout', 'keypress'])
        self.assertEqual(last['committed'], last['value'])
        self.assertEqual(last['blurs'], 0)
        self.assertTrue(last['focused'])
        self.assertEqual(last['selection'], [len('Text\n\n' + _reference(FIRST))] * 2)

    def test_a_note_handed_over_already_is_not_handed_over_again(self):
        """Ctrl+Enter is sent all the same; Streamlit does nothing with a note that holds nothing new."""
        seen = _page([{'paste': {'files': [_file('image.png')]}}, {'blur': True},
                      {'paste': {'files': [_file('Angebot.pdf', 'application/pdf')]}}], value='Text')
        self.assertEqual(seen[-1]['log'].count('commit'), 1)
        self.assertEqual(len(seen[-1]['handed']), 2)

    def test_two_at_once_go_in_together_and_over_together(self):
        seen = _page([{'paste': {'files': [_file('image.png'), _file('Skizze.gif', 'image/gif', GIF)]}}])
        self.assertEqual(seen[-1]['value'],
                         '%s\n\n%s' % (_reference(FIRST), _reference(SECOND, alt='Skizze', extension='gif')))
        handed = _handed(seen[-1])
        self.assertEqual(len(handed), 1)
        self.assertEqual([(picture['id'], picture['data']) for picture in handed[0]['pictures']],
                         [(_named(FIRST), _encoded(PNG)), (_named(SECOND, 'gif'), _encoded(GIF))])

    def test_two_pasted_before_either_is_read_go_over_together(self):
        """A large picture takes a while to read, and the next one may be pasted in the meantime."""
        seen = _page([{'paste': {'files': [_file('image.png')]}, 'hold': True},
                      {'paste': {'files': [_file('Grundriss.png')]}}])
        self.assertEqual(seen[-1]['value'], '%s\n\n%s' % (_reference(FIRST), _reference(SECOND, alt='Grundriss')))
        self.assertEqual([[picture['id'] for picture in handed['pictures']] for handed in _handed(seen[-1])],
                         [[_named(FIRST), _named(SECOND)]])

    def test_found_among_the_items_when_the_files_are_empty(self):
        """Some browsers fill only the items of a paste."""
        seen = _page([{'paste': {'items': [{'type': 'text/plain'}, {'file': _file('image.png')}]}}])
        self.assertEqual(seen[-1]['value'], _reference(FIRST))
        self.assertTrue(seen[-1]['prevented'])
        self.assertEqual([picture['name'] for picture in _handed(seen[-1])[0]['pictures']], [_named(FIRST)])

    def test_once_when_it_is_among_both_the_files_and_the_items(self):
        """Chromium fills both with the same picture."""
        seen = _page([{'paste': {'files': [_file('image.png')], 'items': [{'file': _file('image.png')}]}}])
        self.assertEqual(seen[-1]['value'], _reference(FIRST))
        self.assertEqual(len(_handed(seen[-1])[0]['pictures']), 1)

    def test_with_html_that_shows_it_it_is_taken(self):
        seen = _page([{'paste': {'files': [_file('image.png')], 'html': '<img src="https://x.de/a.png">'}}])
        self.assertEqual(seen[-1]['value'], _reference(FIRST))
        self.assertTrue(seen[-1]['prevented'])

    def test_is_handed_over_as_python_stores_it_and_the_preview_finds_it(self):
        """Where the script meets tt/note_media.py: the names, the bytes and the references."""
        files = [_file('Plan [v2] (final).png', 'image/png', PNG), _file('foto.jpg', 'image/jpeg', JPEG),
                 _file('image.gif', 'image/gif', GIF), _file('Skizze.webp', 'image/webp', WEBP)]
        note = _page([{'paste': {'files': files}}])[-1]
        self.assertEqual(note['value'].split('\n\n'),
                         [_reference(FIRST, alt='Plan v2 (final)'), _reference(SECOND, alt='foto', extension='jpg'),
                          _reference(THIRD, extension='gif'), _reference(FOURTH, alt='Skizze', extension='webp')])
        scratch = tempfile.mkdtemp(prefix='tc-pictures-')
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        data_file = os.path.join(scratch, 'data.json')
        for picture in _handed(note)[0]['pictures']:
            note_media.store(data_file, picture['name'], note_media.decode(picture['data'], picture['name']))
        self.assertEqual(sorted(os.listdir(note_media.folder_beside(data_file))),
                         sorted([_named(FIRST), _named(SECOND, 'jpg'), _named(THIRD, 'gif'),
                                 _named(FOURTH, 'webp')]))
        shown = note_media.for_display(note['value'], data_file, lambda address: 'MISSING ' + address)
        self.assertEqual(shown.count(']: data:image/'), 4)
        self.assertEqual(shown.count('][tc-picture-'), 4)
        self.assertNotIn('media/', shown)
        self.assertNotIn('MISSING', shown)


@unittest.skipUnless(NODE, 'node is not installed')
class TestWhatAPasteLeavesToTheBrowser(unittest.TestCase):

    def test_text_alone(self):
        seen = _page([{'paste': {'text': 'Hallo'}}])
        self.assertEqual((seen[-1]['value'], seen[-1]['prevented'], seen[-1]['handed']), ('Hallo', False, []))

    def test_files_with_html_that_has_no_picture_in_it(self):
        """An office program's copy: the text is wanted, not the picture of it."""
        seen = _page([{'paste': {'files': [_file('image.png')], 'html': '<p>Statik pruefen</p>',
                                 'text': 'Statik pruefen'}}])
        self.assertEqual(seen[-1]['value'], 'Statik pruefen')
        self.assertFalse(seen[-1]['prevented'])
        self.assertEqual((seen[-1]['handed'], seen[-1]['reads']), ([], []))

    def test_everything_on_a_page_that_takes_no_pictures(self):
        seen = _page([{'paste': {'files': [_file('image.png')], 'text': 'Hallo'}}], off=True)
        self.assertEqual((seen[-1]['value'], seen[-1]['prevented']), ('Hallo', False))
        self.assertEqual((seen[-1]['handed'], seen[-1]['reads']), ([], []))


@unittest.skipUnless(NODE, 'node is not installed')
class TestWhatIsNotTaken(unittest.TestCase):

    def test_a_file_that_is_no_picture_puts_nothing_in_and_python_is_told(self):
        seen = _page([{'paste': {'files': [_file('Angebot.pdf', 'application/pdf', b'%PDF-1.4')]}}],
                     value='Text')
        self.assertEqual(seen[-1]['value'], 'Text')
        self.assertTrue(seen[-1]['prevented'])
        self.assertEqual(seen[-1]['reads'], [])
        self.assertEqual(_handed(seen[-1]), [{'pictures': [], 'more': False, 'at': seen[-1]['now'], 'refused': [
            {'id': 'refused-' + FIRST, 'file': 'Angebot.pdf', 'why': 'kind', 'note': 'note'}]}])

    def test_a_picture_too_large_likewise(self):
        seen = _page([{'paste': {'files': [_file('Riesig.png', size=MOST + 1)]}}], value='Text')
        self.assertEqual(seen[-1]['value'], 'Text')
        self.assertTrue(seen[-1]['prevented'])
        self.assertEqual(seen[-1]['reads'], [])
        self.assertEqual(_handed(seen[-1]), [{'pictures': [], 'more': False, 'at': seen[-1]['now'], 'refused': [
            {'id': 'refused-' + FIRST, 'file': 'Riesig.png', 'why': 'size', 'note': 'note'}]}])

    def test_a_picture_that_cannot_be_read_is_named_as_the_user_has_it(self):
        """
        Its reference was typed before it was read; Python says which one is
        not stored, by the name the user knows - the one in the note is made up.
        """
        seen = _page([{'paste': {'files': [_file('Grundriss.png', unreadable=True)]}}])
        self.assertEqual(seen[-1]['value'], _reference(FIRST, alt='Grundriss'))
        self.assertEqual(_handed(seen[-1]), [{'pictures': [], 'more': False, 'at': seen[-1]['now'], 'refused': [
            {'id': 'refused-' + SECOND, 'file': 'Grundriss.png', 'why': 'read', 'note': 'note'}]}])

    def test_a_file_without_a_name_is_named_as_the_note_has_it(self):
        """A picture pasted from some programs has no file name at all."""
        seen = _page([{'paste': {'files': [_file('', unreadable=True)]}},
                      {'paste': {'files': [_file('')]}}])
        handed = _handed(seen[-1])[-1]
        self.assertEqual(handed['refused'][0]['file'], _named(FIRST))
        self.assertEqual(handed['pictures'][0]['file'], handed['pictures'][0]['name'])

    def test_beside_a_picture_goes_over_with_it(self):
        seen = _page([{'paste': {'files': [_file('Angebot.pdf', 'application/pdf'), _file('image.png')]}}])
        self.assertEqual(seen[-1]['value'], _reference(SECOND))
        handed = _handed(seen[-1])
        self.assertEqual(len(handed), 1)
        self.assertEqual([picture['id'] for picture in handed[0]['pictures']], [_named(SECOND)])
        self.assertEqual(handed[0]['refused'],
                         [{'id': 'refused-' + FIRST, 'file': 'Angebot.pdf', 'why': 'kind', 'note': 'note'}])


@unittest.skipUnless(NODE, 'node is not installed')
class TestPicturesPythonHasNotDealtWith(unittest.TestCase):
    """
    Python answers each hand-over in the field it came through: the ids of
    all it has dealt with, and which hand-over it answers. The script looks
    for the answer, forgets what it names, and sends the rest of a paste too
    large for one hand-over only then.
    """

    def ids(self, step):
        return [[picture['id'] for picture in handed['pictures']] for handed in _handed(step)]

    def test_go_again_with_the_next_paste(self):
        """Streamlit keeps only the newest value when two redraws are asked for at once."""
        seen = _page([{'paste': {'files': [_file('image.png')]}}, {'paste': {'files': [_file('image.png')]}}])
        self.assertEqual(self.ids(seen[-1]), [[_named(FIRST)], [_named(FIRST), _named(SECOND)]])

    def test_not_once_python_answers_it_has(self):
        dealt = ['refused-' + FIRST, _named(SECOND)]
        seen = _page([{'paste': {'files': [_file('Angebot.pdf', 'application/pdf'), _file('image.png')]}},
                      {'answer': dealt}, {'paste': {'files': [_file('image.png')]}}])
        first, last = _handed(seen[0])[-1], _handed(seen[-1])[-1]
        # What the answer says was dealt with is what was handed over before.
        self.assertEqual(sorted(entry['id'] for entry in first['pictures'] + first['refused']), sorted(dealt))
        self.assertEqual([picture['id'] for picture in last['pictures']], [_named(THIRD)])
        self.assertEqual(last['refused'], [])

    def test_but_with_an_answer_that_does_not_say_so(self):
        seen = _page([{'paste': {'files': [_file('Angebot.pdf', 'application/pdf'), _file('image.png')]}},
                      {'answer': [_named(FOURTH)]}, {'paste': {'files': [_file('image.png')]}}])
        last = _handed(seen[-1])[-1]
        self.assertEqual([picture['id'] for picture in last['pictures']], [_named(SECOND), _named(THIRD)])
        self.assertEqual([refusal['id'] for refusal in last['refused']], ['refused-' + FIRST])

    def test_nor_with_what_is_not_an_answer_of_python_s(self):
        """The hand-over itself, as the field holds it until Python has run - or anything else."""
        seen = _page([{'paste': {'files': [_file('image.png')]}}, {'tick': 3},
                      {'paste': {'files': [_file('image.png')]}}])
        self.assertEqual(self.ids(seen[-1])[-1], [_named(FIRST), _named(SECOND)])
        for value in ('{"handled": "%s", "answered": 1}' % _named(FIRST), '{"handled": [', '',
                      ' {"handled": ["%s"]}' % _named(FIRST), '[{"handled": ["%s"]}]' % _named(FIRST)):
            with self.subTest(value=value):
                probe = _page([{'paste': {'files': [_file('image.png')]}}, {'setField': value, 'tick': 2},
                               {'paste': {'files': [_file('image.png')]}}])
                self.assertEqual(self.ids(probe[-1])[-1], [_named(FIRST), _named(SECOND)])

    def test_each_hand_over_is_told_from_the_one_before(self):
        """By its "at", which the answer names: two in the same millisecond would be taken for one."""
        seen = _page([{'paste': {'files': [_file('image.png')]}}, {'paste': {'files': [_file('image.png')]}},
                      {'paste': {'files': [_file('Angebot.pdf', 'application/pdf')]}}])
        self.assertEqual([handed['at'] for handed in _handed(seen[-1])],
                         [seen[0]['now'], seen[0]['now'] + 1, seen[0]['now'] + 2])

    def test_one_still_being_read_when_a_new_frame_comes_is_read_again_from_there(self):
        """
        Chromium does not call back into a frame that has gone, and the frame
        is replaced whenever what it is given changes - a word added to the
        spell check: the second picture, pasted while that redraw was on its
        way, would never be handed over, its reference in the note.
        """
        seen = _page([{'paste': {'files': [_file('image.png')]}},
                      {'paste': {'files': [_file('Grundriss.png')]}, 'hold': True},
                      {'answer': [_named(FIRST)], 'hold': True},
                      {'frame': 0}],
                     frames=[_media()])
        self.assertEqual(seen[1]['handed'], seen[0]['handed'])
        self.assertEqual(self.ids(seen[-1]), [[_named(FIRST)], [_named(SECOND)]])
        self.assertEqual(seen[-1]['reads'], ['image.png', 'Grundriss.png', 'Grundriss.png'])

    def test_read_twice_where_the_frame_that_has_gone_still_hears_of_it_it_goes_once(self):
        """WebKit still hands the first read to the frame that has gone: whichever ends first counts."""
        seen = _page([{'paste': {'files': [_file('image.png')]}},
                      {'paste': {'files': [_file('Grundriss.png')]}, 'hold': True},
                      {'answer': [_named(FIRST)], 'hold': True},
                      {'frame': 0}],
                     frames=[_media()], webkit=True)
        self.assertEqual(self.ids(seen[-1]), [[_named(FIRST)], [_named(SECOND)]])

    def test_no_more_at_once_than_the_page_may_send_the_rest_once_these_are_dealt_with(self):
        """
        Streamlit takes no more than 25 MB from the page at once, and closes
        the connection instead - and then every later paste would send it all
        again. One at least, however large.
        """
        each = len(_encoded(PNG))
        files = [_file('a.png'), _file('b.png'), _file('c.png')]
        seen = _page([{'paste': {'files': files}}, {'tick': 1},
                      {'answer': [_named(FIRST), _named(SECOND)]},
                      {'answer': [_named(FIRST), _named(SECOND), _named(THIRD)]}],
                     media=_media(send_most=2 * each))
        self.assertEqual(self.ids(seen[1]), [[_named(FIRST), _named(SECOND)]])
        self.assertEqual(self.ids(seen[-1]), [[_named(FIRST), _named(SECOND)], [_named(THIRD)]])
        self.assertEqual(seen[-1]['waiting'], 0)
        one = _page([{'paste': {'files': files}}], media=_media(send_most=each - 1))
        self.assertEqual(self.ids(one[-1]), [[_named(FIRST)]])

    def test_python_is_told_when_more_of_the_same_paste_follow(self):
        """
        So that what went wrong with the first of them is still said while
        the rest are stored: the run of the next hand-over would otherwise
        draw the page without it, a second later.
        """
        each = len(_encoded(PNG))
        files = [_file('a.png'), _file('b.png'), _file('Plan.pdf', 'application/pdf'), _file('c.png')]
        # The refusal is named first, then the pictures.
        seen = _page([{'paste': {'files': files}},
                      {'answer': ['refused-' + FIRST, _named(SECOND), _named(THIRD)]},
                      {'answer': ['refused-' + FIRST, _named(SECOND), _named(THIRD), _named(FOURTH)]}],
                     media=_media(send_most=2 * each))
        self.assertEqual([(len(handed['pictures']), len(handed['refused']), handed['more'])
                          for handed in _handed(seen[-1])],
                         [(2, 1, True), (1, 0, False)])
        alone = _page([{'paste': {'files': files[:2]}}], media=_media(send_most=2 * each))
        self.assertEqual([handed['more'] for handed in _handed(alone[-1])], [False])

    def test_the_rest_go_in_the_order_they_were_put_in(self):
        """A smaller picture put in later does not overtake a larger one waiting for its turn."""
        small, large = len(_encoded(PNG)), len(_encoded(PNG * 3))
        files = [_file('a.png', content=PNG * 3), _file('b.png', content=PNG * 3), _file('c.png')]
        seen = _page([{'paste': {'files': files}}], media=_media(send_most=large + small))
        self.assertEqual(self.ids(seen[-1]), [[_named(FIRST)]])

    def test_the_answer_waits_for_one_still_being_read_before_the_rest_go(self):
        """
        Once read, that one sends them anyway: sent from the answer as well,
        the same pictures would go over twice, and be redrawn for twice.
        """
        each = len(_encoded(PNG))
        seen = _page([{'paste': {'files': [_file('a.png'), _file('b.png')]}},
                      {'paste': {'files': [_file('c.png')]}, 'hold': True},
                      {'answer': [_named(FIRST)]}],
                     media=_media(send_most=each))
        self.assertEqual(self.ids(seen[-1]), [[_named(FIRST)], [_named(SECOND)]])

    def test_an_answer_to_an_older_hand_over_sends_nothing(self):
        """
        The newest went with what is left already, and its own answer will
        say so: sent again, it is one redraw more - and the same pictures,
        maybe megabytes of them, over again.
        """
        each = len(_encoded(PNG))
        seen = _page([{'paste': {'files': [_file('image.png')]}},
                      {'paste': {'files': [_file('Angebot.pdf', 'application/pdf')]}},
                      {'answer': [_named(FIRST)], 'answered': 'older'}])
        self.assertEqual(len(seen[1]['handed']), 2)
        self.assertEqual(seen[-1]['handed'], seen[1]['handed'])
        # What it says is dealt with is not sent again all the same.
        later = _page([{'paste': {'files': [_file('a.png'), _file('b.png')]}},
                       {'paste': {'files': [_file('c.png')]}},
                       {'answer': [_named(FIRST)], 'answered': 'older'},
                       {'paste': {'files': [_file('d.png')]}}],
                      media=_media(send_most=each))
        self.assertEqual(self.ids(later[-1]), [[_named(FIRST)], [_named(FIRST)], [_named(SECOND)]])

    def test_an_answer_that_has_dealt_with_nothing_new_sends_nothing(self):
        """Else a picture Python never says it has dealt with would go again and again."""
        each = len(_encoded(PNG))
        files = [_file('a.png'), _file('b.png')]
        seen = _page([{'paste': {'files': files}}, {'answer': []}, {'answer': []}, {'tick': 5}],
                     media=_media(send_most=each))
        self.assertEqual(len(seen[-1]['handed']), 1)

    def test_the_answer_is_looked_for_ever_less_often_and_not_for_ever(self):
        """
        One that never comes - a hand-over cut short, which Python answers
        without naming it - leaves the rest for the next paste.
        """
        seen = _page([{'paste': {'files': [_file('image.png')]}}, {'tick': 100}])
        delays = seen[-1]['delays']
        self.assertEqual(seen[-1]['waiting'], 0)
        self.assertEqual(delays[:4], [200, 200, 300, 450])
        self.assertEqual(delays, sorted(delays))
        self.assertEqual(max(delays), 5000)
        self.assertLessEqual(len(delays), 60)
        # Long enough for a redraw of a page full of pictures, though.
        self.assertGreater(sum(delays), 2 * 60 * 1000)
        self.assertEqual(seen[-1]['handed'], seen[0]['handed'])

    def test_one_frame_looks_for_it_at_a_time(self):
        """A second hand-over before the first is answered: one waits, not two, each redrawing."""
        seen = _page([{'paste': {'files': [_file('image.png')]}}, {'paste': {'files': [_file('image.png')]}},
                      {'tick': 1}])
        self.assertEqual(seen[-1]['waiting'], 1)

    def test_a_new_frame_looks_for_it_in_place_of_the_one_that_has_gone(self):
        """Whose timers went with it."""
        each = len(_encoded(PNG))
        seen = _page([{'paste': {'files': [_file('a.png'), _file('b.png')]}}, {'frame': 0},
                      {'answer': [_named(FIRST)]}],
                     media=_media(send_most=each), frames=[_media(send_most=each)])
        self.assertEqual(seen[1]['waiting'], 1)
        self.assertEqual(self.ids(seen[-1]), [[_named(FIRST)], [_named(SECOND)]])

    def test_a_new_frame_brought_with_the_answer_finds_it_there(self):
        each = len(_encoded(PNG))
        seen = _page([{'paste': {'files': [_file('a.png'), _file('b.png')]}},
                      {'answer': [_named(FIRST)], 'frame': 0, 'tick': 0}],
                     media=_media(send_most=each), frames=[_media(send_most=each)])
        self.assertEqual(self.ids(seen[-1]), [[_named(FIRST)], [_named(SECOND)]])

    def test_a_new_frame_with_nothing_waiting_looks_for_nothing(self):
        seen = _page([{'paste': {'files': [_file('image.png')]}}, {'answer': [_named(FIRST)]},
                      {'frame': 0}], frames=[_media()])
        self.assertEqual(seen[-1]['waiting'], 0)
        self.assertEqual(len(seen[-1]['handed']), 1)

    def test_and_a_new_frame_that_has_dealt_with_nothing_new_sends_nothing(self):
        each = len(_encoded(PNG))
        seen = _page([{'paste': {'files': [_file('a.png'), _file('b.png')]}}, {'answer': []},
                      {'frame': 0}, {'frame': 0}],
                     media=_media(send_most=each), frames=[_media(send_most=each)])
        self.assertEqual(len(seen[-1]['handed']), 1)

    def test_an_older_answer_and_then_the_newest_that_names_nothing_new_send_the_rest(self):
        """
        Python dealt with the first picture in answering the older hand-over
        already: that it did is what counts, not that the newest names
        nothing new.
        """
        each = len(_encoded(PNG))
        seen = _page([{'paste': {'files': [_file('a.png'), _file('b.png')]}},
                      {'paste': {'files': [_file('Angebot.pdf', 'application/pdf')]}},
                      {'answer': [_named(FIRST)], 'answeredHandOver': 0},
                      {'answer': [_named(FIRST)]}],
                     media=_media(send_most=each))
        self.assertEqual(len(seen[2]['handed']), 2)
        self.assertEqual(self.ids(seen[-1]), [[_named(FIRST)], [_named(FIRST)], [_named(SECOND)]])

    def test_an_answer_that_stays_older_than_the_newest_hand_over_sends_it_again(self):
        """
        The newest never reached Python - Streamlit kept a newer value of the
        field instead, or it was cut short. Some 30 seconds on - time enough
        for Python to store what is slow to store - what is not dealt with
        goes again; twice at most.
        """
        seen = _page([{'paste': {'files': [_file('image.png')]}},
                      {'answer': [], 'answered': None, 'tick': 12},
                      {'tick': 1},
                      {'answer': [], 'answered': None, 'tick': 13},
                      {'answer': [], 'answered': None, 'tick': 100}])
        self.assertEqual(len(seen[1]['handed']), 1)
        self.assertEqual(len(seen[2]['handed']), 2)
        self.assertEqual(len(seen[3]['handed']), 3)
        self.assertEqual(len(seen[-1]['handed']), 3)
        self.assertEqual(self.ids(seen[-1]), [[_named(FIRST)]] * 3)
        self.assertGreater(sum(seen[2]['delays'][:13]), 25 * 1000)
        self.assertEqual(seen[-1]['waiting'], 0)

    def test_but_not_while_a_picture_is_still_being_read(self):
        """Once read, it sends what is left itself: sent now as well, it would go twice."""
        seen = _page([{'paste': {'files': [_file('a.png')]}},
                      {'paste': {'files': [_file('b.png')]}, 'hold': True},
                      {'answer': [], 'answered': None, 'tick': 13, 'hold': True}])
        self.assertEqual(len(seen[-1]['handed']), 1)

    def test_and_twice_again_for_the_rest_of_the_paste_once_the_newest_is_answered(self):
        each = len(_encoded(PNG))
        stale = {'answer': [], 'answered': None, 'tick': 13}
        seen = _page([{'paste': {'files': [_file('a.png'), _file('b.png')]}},
                      stale, stale, stale,
                      {'answer': [_named(FIRST)]},
                      stale],
                     media=_media(send_most=each))
        self.assertEqual(self.ids(seen[3]), [[_named(FIRST)]] * 3)
        self.assertEqual(self.ids(seen[-1]), [[_named(FIRST)]] * 3 + [[_named(SECOND)]] * 2)

    def test_but_not_while_python_has_not_answered_at_all(self):
        """The field still holds the hand-over: Python is at it."""
        seen = _page([{'paste': {'files': [_file('image.png')]}}, {'tick': 100}])
        self.assertEqual(len(seen[-1]['handed']), 1)

    def test_and_not_once_the_newest_is_answered(self):
        seen = _page([{'paste': {'files': [_file('image.png')]}}, {'answer': [_named(FIRST)]},
                      {'setField': '{"handled": [], "answered": null}', 'tick': 100}])
        self.assertEqual(len(seen[-1]['handed']), 1)

    def test_read_after_its_frame_has_gone_what_is_left_still_goes(self):
        """
        WebKit hands the read to the frame that has gone, whose timers went
        with it: sent from there, nothing would look for the answer, and the
        rest of the paste would never go.
        """
        each = len(_encoded(PNG))
        for webkit in (False, True):
            with self.subTest(webkit=webkit):
                seen = _page([{'paste': {'files': [_file('a.png'), _file('b.png')]}, 'hold': True},
                              {'frame': 0},
                              {'answer': [_named(FIRST)]},
                              {'answer': [_named(FIRST), _named(SECOND)]}],
                             media=_media(send_most=each), frames=[_media(send_most=each)], webkit=webkit)
                self.assertEqual(self.ids(seen[-1]), [[_named(FIRST)], [_named(SECOND)]])
                self.assertEqual(seen[-1]['waiting'], 0)

    def test_read_while_the_page_has_no_editor_it_goes_once_the_editor_is_back(self):
        for webkit in (False, True):
            with self.subTest(webkit=webkit):
                seen = _page([{'paste': {'files': [_file('image.png')]}, 'hold': True},
                              {'leave': True, 'field': False},
                              {'field': True, 'frame': 0}],
                             frames=[_media()], webkit=webkit)
                self.assertEqual(seen[1]['handed'], [])
                self.assertEqual(self.ids(seen[-1]), [[_named(FIRST)]])

    def test_wait_while_the_page_has_no_field_for_them(self):
        seen = _page([{'field': False}, {'paste': {'files': [_file('image.png')]}},
                      {'field': True}, {'paste': {'files': [_file('image.png')]}}])
        self.assertEqual(seen[1]['value'], _reference(FIRST))
        self.assertEqual(seen[1]['handed'], [])
        self.assertEqual(self.ids(seen[-1]), [[_named(FIRST), _named(SECOND)]])


@unittest.skipUnless(NODE, 'node is not installed')
class TestAPictureReadWhileAWordIsComposed(unittest.TestCase):
    """
    An accent made with a dead key, a word from an input method: the note
    is not handed over half-made, and the redraw cannot end the composition.
    """

    def test_the_note_goes_over_once_the_composition_is_done(self):
        seen = _page([{'paste': {'files': [_file('image.png')]}, 'hold': True},
                      {'compose': 'start'},
                      {},
                      {'compose': 'end'}],
                     value='Text ')
        self.assertEqual(len(seen[2]['handed']), 1)        # the picture goes all the same
        self.assertNotIn('commit', seen[2]['log'])
        self.assertEqual(seen[-1]['log'].count('commit'), 1)
        self.assertEqual(seen[-1]['committed'], seen[-1]['value'])

    def test_and_not_at_all_when_nothing_was_held_back(self):
        """A composition that typed something: Streamlit would have that to hand over."""
        seen = _page([{'compose': 'start'}, {'compose': 'end', 'text': 'é'}], value='Text ')
        self.assertEqual(seen[-1]['value'], 'Text é')
        self.assertNotIn('commit', seen[-1]['log'])

    def test_nor_with_every_composition_after_one_that_was(self):
        """Else every accent typed later would hand the note over, and redraw the page."""
        seen = _page([{'paste': {'files': [_file('image.png')]}, 'hold': True},
                      {'compose': 'start'},
                      {'compose': 'end', 'text': 'é'},
                      {'compose': 'start'}, {'compose': 'end', 'text': 'à'},
                      {'compose': 'start'}, {'compose': 'end', 'text': 'ü'}],
                     value='Text ')
        self.assertEqual(seen[-1]['log'].count('commit'), 1)
        self.assertTrue(seen[-1]['value'].endswith('éàü'))


@unittest.skipUnless(NODE, 'node is not installed')
class TestDroppingOntoANote(unittest.TestCase):

    def test_a_drag_with_files_over_it_may_drop_there_as_a_copy(self):
        seen = _page([{'dragover': {'files': [_file('Grundriss.png')]}}])
        self.assertEqual((seen[-1]['prevented'], seen[-1]['preventedBy'], seen[-1]['dropEffect']),
                         (True, 'note', 'copy'))

    def test_a_drag_without_files_is_left_alone(self):
        seen = _page([{'dragover': {'text': 'Hallo'}}])
        self.assertEqual((seen[-1]['prevented'], seen[-1]['dropEffect']), (False, 'none'))

    def test_a_picture_goes_in_at_the_caret_even_while_the_note_is_not_focused(self):
        """Where the caret is, as on GitHub - not where the pointer is, which the textarea does not say."""
        seen = _page([{'select': [5, 5]}, {'blur': True}, {'drop': {'files': [_file('Grundriss.png')]}}],
                     value='Plan: siehe')
        reference = _reference(FIRST, alt='Grundriss')
        self.assertEqual(seen[-1]['value'], 'Plan:%s siehe' % reference)
        self.assertEqual((seen[-1]['prevented'], seen[-1]['preventedBy']), (True, 'note'))
        self.assertTrue(seen[-1]['focused'])
        self.assertEqual(seen[-1]['selection'], [5 + len(reference)] * 2)
        self.assertEqual(seen[-1]['log'][-7:],
                         ['focus', 'note', 'commit', 'value', 'input', 'focusout', 'keypress'])
        self.assertEqual([picture['id'] for picture in _handed(seen[-1])[0]['pictures']], [_named(FIRST)])

    def test_and_into_that_note_even_where_the_page_does_not_let_it_have_the_focus(self):
        """
        Typed in, the reference would go into whatever has the focus - the
        task's name, say - and the picture be stored with nothing pointing to
        it. Set instead, the way React notices, and handed over with the note.
        """
        seen = _page([{'select': [5, 5]}, {'blur': True}, {'drop': {'files': [_file('Grundriss.png')]}}],
                     value='Plan: siehe', focus_ignored=True)
        reference = _reference(FIRST, alt='Grundriss')
        last = seen[-1]
        self.assertEqual(last['value'], 'Plan:%s siehe' % reference)
        self.assertFalse(last['focused'])
        self.assertEqual(last['selection'], [5 + len(reference)] * 2)
        self.assertEqual(last['log'][-7:], ['focus ignored', 'note set', 'commit', 'value', 'input',
                                            'focusout', 'keypress'])
        self.assertEqual(last['committed'], last['value'])
        self.assertEqual([picture['id'] for picture in _handed(last)[0]['pictures']], [_named(FIRST)])

    def test_in_place_of_what_is_selected_whether_the_note_can_have_the_focus_or_not(self):
        for focus_ignored in (False, True):
            with self.subTest(focus_ignored=focus_ignored):
                seen = _page([{'select': [11, 14]}, {'blur': True}, {'drop': {'files': [_file('Grundriss.png')]}}],
                             value='Hier kommt XXX hin', focus_ignored=focus_ignored)
                reference = _reference(FIRST, alt='Grundriss')
                self.assertEqual(seen[-1]['value'], 'Hier kommt %s hin' % reference)
                self.assertEqual(seen[-1]['selection'], [11 + len(reference)] * 2)

    def test_a_picture_taken_brings_nothing_else_of_the_drop_with_it(self):
        """A picture dragged out of a web page comes with HTML and text as well: its address."""
        seen = _page([{'select': [5, 5]},
                      {'drop': {'files': [_file('Grundriss.png')], 'html': '<img src="https://x.de/g.png">',
                                'text': 'https://x.de/g.png'}}],
                     value='Plan: siehe')
        self.assertEqual(seen[-1]['value'], 'Plan:%s siehe' % _reference(FIRST, alt='Grundriss'))

    def test_whatever_is_dropped_without_files_is_the_browser_s(self):
        """Text, and a link dragged in with nothing but its address."""
        for drop in ({'text': 'Hallo'}, {'html': '<b>Hallo</b>'}, {'types': ['text/uri-list']}):
            with self.subTest(drop=drop):
                seen = _page([{'drop': drop}])
                self.assertEqual((seen[-1]['prevented'], seen[-1]['handed']), (False, []))

    def test_files_with_no_picture_among_them_are_refused_and_not_opened(self):
        seen = _page([{'drop': {'files': [_file('Angebot.pdf', 'application/pdf')]}}], value='Text')
        self.assertEqual((seen[-1]['value'], seen[-1]['prevented'], seen[-1]['preventedBy']),
                         ('Text', True, 'note'))
        self.assertEqual(_handed(seen[-1])[0]['refused'],
                         [{'id': 'refused-' + FIRST, 'file': 'Angebot.pdf', 'why': 'kind', 'note': 'note'}])

    def test_the_text_that_came_with_files_no_picture_is_taken_from_is_put_in_here(self):
        """
        The note took the drag over (onDragOver()) - nothing says what it
        holds before the drop - and a browser puts nothing in itself where a
        page did that. Left alone, the drop would open the files instead.
        """
        for drop, off, value in (
                ({'files': [_file('image.png')], 'html': '<p>neu</p>', 'text': ' neu'}, False, 'Text neu'),
                ({'files': [_file('image.png')], 'html': '<p>neu</p>'}, False, 'Text'),
                ({'types': ['Files', 'text/plain'], 'text': ' neu'}, False, 'Text neu'),
                ({'files': [_file('image.png')], 'text': ' neu'}, True, 'Text neu')):
            with self.subTest(drop=drop, off=off):
                seen = _page([{'drop': drop}], value='Text', off=off)
                self.assertEqual((seen[-1]['prevented'], seen[-1]['preventedBy']), (True, 'note'))
                self.assertEqual((seen[-1]['value'], seen[-1]['handed']), (value, []))
                self.assertEqual(seen[-1]['selection'], [len(value)] * 2)

    def test_that_text_reaches_python_even_when_the_note_cannot_have_the_focus(self):
        """
        Put in without it, the note is never left - which is when Streamlit
        hands a note over - and Save would store it without the text.
        """
        drop = {'files': [_file('image.png')], 'html': '<p>neu</p>', 'text': ' neu'}
        seen = _page([{'select': [4, 4]}, {'blur': True}, {'drop': drop}], value='Text', focus_ignored=True)
        self.assertEqual((seen[-1]['value'], seen[-1]['committed'], seen[-1]['focused']),
                         ('Text neu', 'Text neu', False))
        # With the focus, it is handed over when the note is left, as typing is.
        seen = _page([{'select': [4, 4]}, {'drop': drop}], value='Text')
        self.assertEqual((seen[-1]['value'], seen[-1]['committed'], seen[-1]['focused']),
                         ('Text neu', 'Text', True))

    def test_so_does_a_reference_put_in_without_the_focus_before_its_picture_is_read(self):
        """Should the redraw the read brings draw the note as a new one, the reference is safe."""
        seen = _page([{'select': [4, 4]}, {'blur': True},
                      {'drop': {'files': [_file('Grundriss.png')]}, 'hold': True}],
                     value='Text', focus_ignored=True)
        reference = _reference(FIRST, alt='Grundriss')
        self.assertEqual((seen[-1]['committed'], seen[-1]['handed']), ('Text\n\n' + reference, []))

    def test_that_text_takes_the_place_of_what_is_selected_and_the_caret_goes_after_it(self):
        seen = _page([{'select': [4, 10]}, {'drop': {'types': ['Files', 'text/plain'], 'text': 'Ende'}}],
                     value='Vom Anfang an')
        self.assertEqual((seen[-1]['value'], seen[-1]['selection']), ('Vom Ende an', [8, 8]))

    def test_a_drop_with_nothing_to_put_in_leaves_the_note_as_it_was(self):
        """What is selected in it stays, and so does the focus, wherever it is."""
        seen = _page([{'select': [0, 4]}, {'blur': True}, {'drop': {'types': ['Files']}}], value='Text')
        self.assertEqual((seen[-1]['value'], seen[-1]['selection'], seen[-1]['focused']), ('Text', [0, 4], False))
        self.assertTrue(seen[-1]['prevented'])

    def test_files_alone_never_are_the_window_would_open_them(self):
        for drop, off in (({'types': ['Files']}, False), ({'files': [_file('image.png')]}, True)):
            with self.subTest(drop=drop, off=off):
                seen = _page([{'drop': drop}], value='Text', off=off)
                self.assertEqual((seen[-1]['prevented'], seen[-1]['preventedBy']), (True, 'note'))
                self.assertEqual((seen[-1]['value'], seen[-1]['handed']), ('Text', []))


@unittest.skipUnless(NODE, 'node is not installed')
class TestAFileDraggedBesideANote(unittest.TestCase):
    """Dropped anywhere but on a note, the window would open the file in place of the app."""

    def test_is_not_let_drop_and_not_opened(self):
        for on in ('page', 'around'):
            for kind in ('dragover', 'drop'):
                with self.subTest(on=on, kind=kind):
                    seen = _page([{kind: {'files': [_file('Grundriss.png')]}, 'on': on}], value='Text')
                    self.assertEqual((seen[-1]['prevented'], seen[-1]['preventedBy']), (True, 'document'))
                    self.assertEqual((seen[-1]['value'], seen[-1]['handed'], seen[-1]['reads']), ('Text', [], []))

    def test_and_the_pointer_says_so(self):
        """Taken without a word, a drag would show the pointer of one that may drop - and then do nothing."""
        seen = _page([{'dragover': {'files': [_file('Grundriss.png')], 'dropEffect': 'copy'}, 'on': 'page'}])
        self.assertEqual(seen[-1]['dropEffect'], 'none')

    def test_on_a_page_that_takes_no_pictures_either(self):
        seen = _page([{'drop': {'files': [_file('Grundriss.png')]}, 'on': 'page'}], off=True)
        self.assertEqual((seen[-1]['prevented'], seen[-1]['preventedBy']), (True, 'document'))

    def test_on_the_note_the_note_decides(self):
        """The guard listens first, on the way down: it must leave the note's own drop alone."""
        seen = _page([{'dragover': {'files': [_file('Grundriss.png')], 'dropEffect': 'move'}},
                      {'drop': {'files': [_file('image.png')], 'html': '<p>Text</p>', 'text': 'Text'}}])
        self.assertEqual((seen[0]['preventedBy'], seen[0]['dropEffect']), ('note', 'copy'))
        self.assertEqual((seen[1]['preventedBy'], seen[1]['value']), ('note', 'Text'))

    def test_on_a_note_whose_frame_has_gone_as_beside_it(self):
        """
        A note the newest frame does not list - one Streamlit still shows from
        the redraw before - listens from a frame that has gone, which the
        browser no longer calls: no one would take the drop, and the window
        would open the file.
        """
        scenario = {'value': 'Text', 'focusIgnored': False, 'webkit': False,
                    'steps': [{'frame': 0}, {'drop': {'files': [_file('Grundriss.png')]}}],
                    'frames': [editor_script([], media=_media())]}
        seen = _node(_PAGE, editor_script(['note'], media=_media()), scenario)
        self.assertEqual((seen[-1]['prevented'], seen[-1]['preventedBy']), (True, 'document'))
        self.assertEqual((seen[-1]['value'], seen[-1]['handed'], seen[-1]['reads']), ('Text', [], []))

    def test_a_file_uploader_decides_for_itself(self):
        for kind in ('dragover', 'drop'):
            with self.subTest(kind=kind):
                seen = _page([{kind: {'files': [_file('Grundriss.png')]}, 'on': 'uploader'}])
                self.assertFalse(seen[-1]['prevented'])

    def test_a_drag_without_files_is_left_alone(self):
        for kind in ('dragover', 'drop'):
            with self.subTest(kind=kind):
                self.assertFalse(_page([{kind: {'text': 'Hallo'}, 'on': 'page'}])[-1]['prevented'])

    def test_still_once_a_new_frame_has_taken_the_page_over(self):
        seen = _page([{'frame': 0}, {'drop': {'files': [_file('Grundriss.png')]}, 'on': 'page'},
                      {'drop': {'files': [_file('image.png')], 'html': '<p>Text</p>', 'text': 'Text'}}],
                     frames=[_media()])
        self.assertEqual((seen[1]['prevented'], seen[1]['preventedBy']), (True, 'document'))
        self.assertEqual((seen[2]['preventedBy'], seen[2]['value']), ('note', 'Text'))


class TestWhatTheScriptIsGiven(unittest.TestCase):
    """The Python half, which needs neither node nor a browser."""

    @staticmethod
    def _given(script, name):
        """The value the script will see under the name, read back out of it."""
        start = script.index('var %s = ' % name) + len('var %s = ' % name)
        return json.loads(script[start:script.index('\n', start)].rstrip().rstrip(';'))

    @staticmethod
    def _embedded(script):
        """The MEDIA the script will see, read back out of it."""
        return TestWhatTheScriptIsGiven._given(script, 'MEDIA')

    def test_the_pictures_travel_as_json(self):
        media = _media(label='obrázek')
        self.assertEqual(self._embedded(editor_script(['note'], media=media)), media)

    def test_none_is_null(self):
        self.assertIsNone(self._embedded(editor_script(['note'])))

    def test_a_label_cannot_close_the_script_tag(self):
        """A translation, which anyone may write, ends up between <script> and </script>."""
        media = _media(label='x</script><img src=x onerror=alert(1)> y</SCRIPT >')
        html = editor_html(['note'], media=media)
        self.assertEqual(html.lower().count('</script'), 1)
        self.assertTrue(html.rstrip().endswith('</script>'))
        self.assertEqual(self._embedded(editor_script(['note'], media=media)), media)

    def test_nor_hold_the_tag_open(self):
        """
        After "<!--" and "<script", a browser no longer takes "</script>" for
        the end of the tag: the editor would run on into the page.
        """
        media = _media(label='<!--<script> x<!--')
        html = editor_html(['note'], media=media)
        self.assertNotIn('<!--', html)
        self.assertEqual(html.lower().count('<script'), 1)
        self.assertEqual(self._embedded(editor_script(['note'], media=media)), media)

    def test_what_reads_like_a_placeholder_arrives_as_it_is(self):
        """
        The keys, the known words and the label each go into their own place
        at once: put in one after the other, a label or a word reading
        "__MEDIA__" would itself be replaced, and the script be broken.
        """
        keys = ['__MEDIA__', '__SPELL__']
        spell = {'known': {'de': ['__MEDIA__', '__KEYS__']}, 'order': ['de'], 'labels': {}, 'learnKey': 'learn'}
        media = _media(label='__KEYS__ __SPELL__ __MEDIA__')
        script = editor_script(keys, spell=spell, media=media)
        self.assertEqual(self._given(script, 'KEYS'), keys)
        self.assertEqual(self._given(script, 'SPELL'), spell)
        self.assertEqual(self._embedded(script), media)


@unittest.skipUnless(NODE, 'node is not installed')
class TestTheStandIn(unittest.TestCase):
    """The page the tests above run on is a stand-in: these keep it to what they rely on."""

    def test_reads_a_file_once_the_handler_that_asked_has_returned(self):
        probe = r"""
        const reader = new win.FileReader();
        reader.onload = function () { area.value += ' ' + reader.result; };
        reader.readAsDataURL({name: 'x.png', type: 'image/png', data: 'AAAA'});
        area.value = 'asked';
        """
        seen = _node(_PAGE, probe, {'value': '', 'steps': [{}], 'frames': []})
        self.assertEqual(seen[-1]['value'], 'asked data:image/png;base64,AAAA')

    def test_tells_a_value_react_notices_from_one_it_does_not(self):
        probe = r"""
        const field = doc.querySelector('.st-key-tc_note_picture textarea');
        field.value = 'past React';
        Object.getOwnPropertyDescriptor(win.HTMLTextAreaElement.prototype, 'value').set.call(field, 'noticed');
        """
        seen = _node(_PAGE, probe, {'value': '', 'steps': [{}], 'frames': []})
        self.assertEqual((seen[-1]['direct'], seen[-1]['handed']), (['past React'], ['noticed']))

    def test_offers_the_pictures_a_text_area_only(self):
        """
        As Python draws it: in WebKit, a one-line field cuts its value at
        524,288 characters - a picture of 400 KB, as base64.
        """
        probe = r"""
        area.value = [doc.querySelector('.st-key-tc_note_picture input') === null,
                      doc.querySelector('.st-key-tc_note_picture textarea').tagName].join(' ');
        try {
          Object.getOwnPropertyDescriptor(win.HTMLInputElement.prototype, 'value').set.call(hidden, 'x');
        } catch (error) {
          area.value += ' ' + error.name;
        }
        """
        seen = _node(_PAGE, probe, {'value': '', 'steps': [{}], 'frames': []})
        self.assertEqual(seen[-1]['value'], 'true TEXTAREA TypeError')

    def test_answers_as_python_does(self):
        """As sl/SL_Menu.py's _media_answer() writes it: the script tells it from a hand-over by how it begins."""
        ids = ['image-20260304-050607-0a0b0c.png', 'refused-0d0e0f']
        seen = _node(_PAGE, '', {'value': '', 'frames': [], 'steps': [{'answer': ids, 'answered': 5}]})
        self.assertEqual(seen[-1]['field'], json.dumps({'handled': ids, 'answered': 5}))

    def test_a_frame_s_own_timers_go_with_it_and_wait_for_time_to_go_by(self):
        frame = "window.setTimeout(function () { area.value += 'new '; }, 200);"
        probe = "window.setTimeout(function () { area.value += 'old '; }, 200);"
        seen = _node(_PAGE, probe, {'value': '', 'frames': [frame],
                                    'steps': [{}, {'frame': 0}, {'tick': 1}]})
        self.assertEqual([step['value'] for step in seen], ['', '', 'new '])
        self.assertEqual(seen[-1]['delays'], [200, 200])

    def test_a_listener_on_the_document_hears_an_event_before_the_note_does(self):
        probe = r"""
        doc.addEventListener('drop', function () { area.value += 'document '; }, true);
        area.addEventListener('drop', function () { area.value += 'note '; });
        doc.addEventListener('drop', function () { area.value += 'bubbled '; });
        """
        seen = _node(_PAGE, probe, {'value': '', 'steps': [{'drop': {'types': ['Files']}}], 'frames': []})
        self.assertEqual(seen[-1]['value'].split(), ['document', 'note', 'bubbled'])


if __name__ == '__main__':
    unittest.main()
