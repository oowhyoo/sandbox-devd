'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { runHarnessTests } = require('./sw_vm_common');

const EXT_DIR = path.join(__dirname, '..', 'extension');

function createFakeElement(tagName) {
  const el = {
    tagName: String(tagName || 'div').toUpperCase(),
    children: [],
    _text: '',
    focused: false,
    dispatchedEvents: [],
    classList: {
      _set: new Set(['ql-editor', 'ql-blank']),
      remove(cls) { this._set.delete(cls); },
      add(cls) { this._set.add(cls); },
      contains(cls) { return this._set.has(cls); }
    },
    focus() { this.focused = true; },
    appendChild(child) {
      if (child && child.isFragment) {
        this.children.push(...child.children);
      } else if (child) {
        this.children.push(child);
      }
      return child;
    },
    replaceChildren(...nodes) {
      this.children = [];
      this._text = '';
      for (const n of nodes) this.appendChild(n);
    },
    dispatchEvent(ev) {
      this.dispatchedEvents.push(ev);
      return true;
    },
    get textContent() {
      if (this.children.length > 0) {
        return this.children.map((c) => c.textContent).join('');
      }
      return this._text;
    },
    set textContent(val) {
      this.children = [];
      this._text = String(val === null || val === undefined ? '' : val);
    }
  };
  return el;
}

function createContentLeaseEnv({ hasComposer = true, respCount = 2, execCommandImpl = null } = {}) {
  const ce = hasComposer ? createFakeElement('div') : null;
  const execCalls = [];

  class FakeEvent {
    constructor(type, init = {}) {
      this.type = type;
      this.bubbles = Boolean(init.bubbles);
    }
  }
  class FakeInputEvent extends FakeEvent {
    constructor(type, init = {}) {
      super(type, init);
      this.data = init.data;
      this.inputType = init.inputType;
    }
  }

  const document = {
    querySelector(sel) {
      if (sel === 'rich-textarea [contenteditable="true"]') return ce;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === 'model-response') return new Array(respCount).fill({});
      return [];
    },
    createDocumentFragment() {
      return {
        isFragment: true,
        children: [],
        appendChild(child) { this.children.push(child); return child; }
      };
    },
    createElement(tag) {
      return createFakeElement(tag);
    },
    execCommand(cmd, showUi, value) {
      execCalls.push({ cmd, showUi, value });
      if (execCommandImpl) return execCommandImpl(cmd, value, ce);
      if (cmd === 'delete' && ce) {
        ce.textContent = '';
        return true;
      }
      if (cmd === 'insertText' && ce) {
        // Default simulates Gemini Web Quill bug: drops everything from first \n onward while returning true.
        const firstLine = String(value || '').split(/\r?\n/)[0];
        ce.textContent = firstLine;
        return true;
      }
      return true;
    }
  };

  const windowObj = {
    location: { href: 'https://gemini.google.com/app' }
  };
  windowObj.top = windowObj;
  windowObj.window = windowObj;

  const sandbox = {
    console,
    window: windowObj,
    document,
    location: windowObj.location,
    Event: FakeEvent,
    InputEvent: FakeInputEvent,
    setTimeout,
    clearTimeout,
    Date,
    Array,
    Object,
    String,
    Number,
    Boolean,
    Set,
    Map,
    Promise,
    Error
  };
  sandbox.globalThis = sandbox;

  const src = fs.readFileSync(path.join(EXT_DIR, 'content_lease.js'), 'utf8');
  vm.runInNewContext(src, sandbox, { filename: 'content_lease.js' });

  return {
    ctl: windowObj.__gautoLeaseCtl,
    ce,
    execCalls
  };
}

async function testMultilineParagraphInsertionWithoutTruncation() {
  const env = createContentLeaseEnv({ respCount: 2 });
  const prompt = 'Line 1: header\n\n- Bullet A\n- Bullet B\nFinal line';
  const res = env.ctl.fillComposerText(prompt);

  assert.strictEqual(res.ok, true, 'fillComposerText must succeed for multi-line prompt');
  assert.strictEqual(res.respCount, 2);
  assert.strictEqual(
    env.execCalls.some((c) => c.cmd === 'insertText'),
    false,
    'Multi-line prompt must bypass execCommand(insertText) to prevent truncation/Enter side effects'
  );
  assert.strictEqual(env.ce.children.length, 5, 'Should create one <p> per line without raw textContent clobber');
  assert.deepStrictEqual(
    env.ce.children.map((p) => p.tagName),
    ['P', 'P', 'P', 'P', 'P']
  );
  assert.strictEqual(env.ce.children[0].textContent, 'Line 1: header');
  assert.strictEqual(env.ce.children[1].children.length, 1);
  assert.strictEqual(env.ce.children[1].children[0].tagName, 'BR', 'Blank line must use <p><br></p> for Quill');
  assert.strictEqual(env.ce.children[2].textContent, '- Bullet A');
  assert.strictEqual(env.ce.children[3].textContent, '- Bullet B');
  assert.strictEqual(env.ce.children[4].textContent, 'Final line');
  assert.strictEqual(env.ce.classList.contains('ql-blank'), false, 'ql-blank class must be cleared');
  assert.strictEqual(env.ce.dispatchedEvents.length, 1);
  assert.strictEqual(env.ce.dispatchedEvents[0].type, 'input');
  assert.strictEqual(env.ce.dispatchedEvents[0].inputType, 'insertFromPaste');
  assert.strictEqual(
    env.ce.dispatchedEvents.some((e) => e.type === 'keydown' || e.type === 'keypress'),
    false,
    'Must not dispatch Enter/keyboard events'
  );
}

async function testCrlfMultilinePrompt() {
  const env = createContentLeaseEnv();
  const res = env.ctl.fillComposerText('First line\r\nSecond line\r\nThird line');
  assert.strictEqual(res.ok, true);
  assert.strictEqual(env.ce.children.length, 3);
  assert.deepStrictEqual(
    env.ce.children.map((p) => p.textContent),
    ['First line', 'Second line', 'Third line']
  );
}

async function testSingleLineExecCommandSuccess() {
  const env = createContentLeaseEnv();
  const res = env.ctl.fillComposerText('Single line prompt');
  assert.strictEqual(res.ok, true);
  assert.strictEqual(env.execCalls.some((c) => c.cmd === 'insertText'), true);
  assert.strictEqual(env.ce.textContent, 'Single line prompt');
}

async function testSingleLineSilentTruncationFallsBackToParagraphs() {
  const env = createContentLeaseEnv({
    execCommandImpl(cmd, value, ce) {
      if (cmd === 'delete' && ce) { ce.textContent = ''; return true; }
      if (cmd === 'insertText' && ce) {
        ce.textContent = String(value || '').slice(0, 5);
        return true;
      }
      return true;
    }
  });
  const res = env.ctl.fillComposerText('Single line prompt that gets truncated');
  assert.strictEqual(res.ok, true);
  assert.strictEqual(env.ce.children.length, 1);
  assert.strictEqual(env.ce.children[0].textContent, 'Single line prompt that gets truncated');
}

async function testEmptyAndMissingComposerRejected() {
  const env = createContentLeaseEnv();
  assert.strictEqual(env.ctl.fillComposerText('').ok, false);
  assert.strictEqual(env.ctl.fillComposerText('   \n\t  ').ok, false);

  const missing = createContentLeaseEnv({ hasComposer: false });
  const missingRes = missing.ctl.fillComposerText('Hello');
  assert.strictEqual(missingRes.ok, false);
  assert.strictEqual(missingRes.respCount, 0);
}

runHarnessTests([
  ['multiline_paragraph_insertion_without_truncation', testMultilineParagraphInsertionWithoutTruncation],
  ['crlf_multiline_prompt', testCrlfMultilinePrompt],
  ['single_line_exec_command_success', testSingleLineExecCommandSuccess],
  ['single_line_silent_truncation_fallback', testSingleLineSilentTruncationFallsBackToParagraphs],
  ['empty_and_missing_composer_rejected', testEmptyAndMissingComposerRejected]
]);
