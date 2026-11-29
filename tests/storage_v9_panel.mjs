// The real version module and shared update drawer, with an in-memory DOM and local IPC instead of a socket.
import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {readFileSync} from 'node:fs';
import {join} from 'node:path';
import {pathToFileURL} from 'node:url';

const [front, back, python, probe, project, other, action, raw = '{}'] = process.argv.slice(2);
const inputs = JSON.parse(raw);
const route = inputs.route || 'version';
const traces = [];
const errors = [];
const messages = [];
let phase = 'mount';

function backend(spec, kit = back) {
  const result = spawnSync(python, [probe, kit, project, other, JSON.stringify(spec)], {
    encoding: 'utf8', timeout: 45000, maxBuffer: 2 ** 20,
  });
  assert.equal(result.status, 0, `${result.error ?? ''}\n${result.stderr ?? ''}\n${result.stdout ?? ''}`);
  const data = result.stdout.split('\n').find(line => line.startsWith('AC '));
  assert.ok(data, 'cockpit IPC returned no JSON');
  return JSON.parse(data.slice(3));
}

function matches(node, selector) {
  if (selector.startsWith('#')) return node.id === selector.slice(1);
  if (selector.startsWith('.')) return node.classes?.has(selector.slice(1)) || node.className?.split(' ').includes(selector.slice(1));
  if (selector.startsWith('[')) return Object.hasOwn(node.attrs || {}, selector.slice(1, -1));
  return node.tagName === selector.toUpperCase();
}

// HTML assignments and text nodes are captured separately. No assertion reads a fake innerHTML as text.
class Element {
  tagName; nodeType = 1; children = []; dataset = {}; attrs = {}; style = {};
  classes = new Set(); _text = ''; _html = '';
  classList = {add: k => this.classes.add(k), remove: k => this.classes.delete(k),
    contains: k => this.classes.has(k), toggle: (k, on) => on ? this.classes.add(k) : this.classes.delete(k)};
  constructor(tag) { this.tagName = tag.toUpperCase(); }
  append(...kids) { this.children.push(...kids.filter(kid => kid != null).map(kid =>
    kid.nodeType ? kid : document.createTextNode(String(kid)))); }
  replaceChildren(...kids) { this.children = []; this._html = ''; this._text = ''; this.append(...kids); }
  setAttribute(key, value) { this.attrs[key] = String(value); if (key === 'id') this.id = String(value); }
  addEventListener(name, callback) { this[`on${name}`] = callback; }
  focus() {}
  set textContent(value) { this.replaceChildren(); this._text = String(value); }
  get textContent() { return [this._text, ...this.children.map(kid => kid.textContent)].join(' '); }
  set innerHTML(value) { this.replaceChildren(); this._html = String(value); }
  get innerHTML() { return this._html; }
  insertAdjacentHTML(_position, value) { this._html += String(value); }
  querySelectorAll(selector) {
    const descendant = selector.match(/^(#[\w-]+) (.+)$/);
    if (descendant) return this.querySelectorAll(descendant[1]).flatMap(node => node.querySelectorAll(descendant[2]));
    const alternatives = selector.split(',').map(s => s.trim());
    return this.children.flatMap(child => [
      ...(alternatives.some(s => matches(child, s)) ? [child] : []), ...(child.querySelectorAll?.(selector) || []),
    ]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
}

const page = new Element('body');
const root = new Element('section');
root.id = 'view-' + route;
page.append(root);
if (route === 'console') {
  const index = readFileSync(join(front, 'cockpit/ui/index.html'), 'utf8');
  const consoleTag = index.split('id="view-console"')[1]?.split('</section>')[0];
  if (/<div\s+data-storage-migration\b/.test(consoleTag || '')) {
    const slot = new Element('div'); slot.setAttribute('data-storage-migration', ''); root.append(slot);
  }
} else {
  const html = readFileSync(join(front, 'cockpit/modules/version/view.html'), 'utf8');
  for (const [, id] of html.matchAll(/\bid="([^"]+)"/g)) {
    const node = new Element('div'); node.id = id; root.append(node);
  }
}
for (const id of ['runOverlay', 'runDrawer', 'consoleApply', 'consoleOut', 'consoleRc', 'consoleCmd']) {
  const node = new Element('div'); node.id = id; page.append(node);
}
globalThis.window = new Element('window');
// Browsers expose window event methods on globalThis; Node does not.
globalThis.addEventListener = window.addEventListener.bind(window);
globalThis.document = Object.assign(page, {hidden: false, createElement: tag => new Element(tag),
  createTextNode: text => ({nodeType: 3, textContent: String(text)})});

const preview = action === 'preview';
const options = backend({bootstrap: true, preview});
// The Russian catalogue is embedded in the page from the same kit as the loaded JS.
if (front !== back) options.strings = backend({bootstrap: true}, front).strings;
const S = {view: route, project: options.project, state: {extra: true, commands: options.commands}, lang: 'ru'};
const toast = (...args) => messages.push(String(args[0]));
const subscribers = new Map();
const timers = new Map();
let nextTimer = 0;
let now = Date.now();
Date.now = () => now;
const schedule = (fn, keep, ms, args) => { timers.set(++nextTimer, {fn, keep, at: now + (Number(ms) || 0), args}); return nextTimer; };
globalThis.setInterval = (fn, ms, ...args) => schedule(fn, true, ms, args);
globalThis.setTimeout = (fn, ms, ...args) => schedule(fn, false, ms, args);
globalThis.clearTimeout = globalThis.clearInterval = id => timers.delete(id);
const settle = () => new Promise(resolve => setImmediate(resolve));

globalThis.fetch = async (path, opts = {}) => {
  const addr = String(path);
  const body = typeof opts.body === 'string' ? opts.body : (opts.body ? JSON.stringify(opts.body) : undefined);
  assert.ok(!/--apply|\/api\/kit\/update(?:\?|$)/.test(addr + (body || '')), 'preview must not apply');
  const limits = phase === 'compare' ? {expire: inputs.expire, byte_limit: inputs.byte_limit, seconds: inputs.seconds} : {};
  let reply;
  try {
    reply = backend({path: addr, method: opts.method, body, roster: options.roster, ...limits});
  } catch (error) {
    errors.push({phase, path: addr, method: opts.method || 'GET', body, error: String(error)});
    throw error;
  }
  traces.push({phase, path: addr, method: opts.method || 'GET', body, ...reply});
  return {status: reply.code, ok: reply.code < 400, json: async () => reply.data};
};

// Git for Windows checks the file out with CRLF; the slices below search
// for LF-only boundaries and must see the same text on every runner.
const shell = readFileSync(join(front, 'cockpit/ui/panel.js'), 'utf8').replaceAll('\r\n', '\n');
function topLevel(head, end = '\n}') {
  const start = shell.indexOf(head), last = shell.indexOf(end + '\n', start);
  assert.ok(start >= 0 && last > start, `shell adapter missing ${head}`);
  return shell.slice(start, last + end.length);
}
// Run the shell's real console dispatch. Resolve its browser-root import against
// this fixture's kit, so Version and Console load the same ES module instance.
const start = shell.indexOf('const fullStorageUpdate = ');
const end = shell.indexOf('\nlet RUN = null;', start);
assert.ok(start >= 0 && end > start, 'missing update/console controller');
const bridge = shell.slice(start, end).replace('import("/modules/version/storage.js")', 'loadStorage()');
const loadStorage = () => import(pathToFileURL(join(front, 'cockpit/modules/version/storage.js')).href);
const createShell = new Function('I18N', 'S', 'toast', 'loadStorage', 'moduleCtx', `
  const RU = I18N, TOKEN = 'ipc transport', $ = (s,r=document) => r.querySelector(s);
  const isEngineCmd = () => false, drawTaskButton = () => {},
        kindChip = () => null, llmCalls = async () => ({}), llmFor = () => [],
        argHint = () => '', pathMeta = () => null, destructive = () => '', dangerFlag = () => '',
        openDoc = () => {}, show = () => {}, poll = () => {}, closeRun = () => {}, showAuthGate = () => {};
  const esc = s => String(s ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
  const tick = esc;
  let RUN = null, PENDING_APPLY = null, LAST_TASKS = [];
  ${topLevel('const el = (', '\n};')}
  ${topLevel('function t(')}
  ${topLevel('const api = async ', '\n};')}
  ${bridge}
  ${topLevel('async function openRun(')}
  ${topLevel('function drawRun(')}
  ${topLevel('function flagLine(')}
  ${topLevel('function argField(')}
  ${topLevel('async function fire(')}
  return {t, el, api, openRun, refreshStorage: typeof refreshStorage === 'function' ? refreshStorage : undefined};
`);
const ctx = {
  ...createShell(options.strings, S, toast, loadStorage, (id, root) => ({...ctx, id, root})),
  id: route, view: route, root, project: options.project, state: S.state,
  api_version: 1, lifecycle: 1, toast,
  $: selector => root.querySelector(selector), $$: selector => root.querySelectorAll(selector),
  on(event, fn) {
    if (!subscribers.has(event)) subscribers.set(event, new Set());
    subscribers.get(event).add(fn);
    return () => subscribers.get(event).delete(fn);
  },
};
function snapshot() {
  function markup(node) { return [node._html || '', ...(node.children || []).flatMap(markup)]; }
  return {text: [page.textContent, ...messages].join(' ').replace(/\s+/g, ' ').trim(), html: markup(page).join('\n')};
}

if (route === 'version') {
  const source = await import(pathToFileURL(join(front, 'cockpit/modules/version/view.js')).href);
  const view = source.default || source;
  await view.mount?.(ctx);
  await view.refresh?.(ctx);
  await view.onShow?.(ctx);
  await settle();
} else {
  await ctx.refreshStorage(); // same dispatch used when the Console tab opens
}
const mounted = snapshot();
phase = 'reconnect';
await window.ononline?.();
await settle();
const initial = snapshot();
phase = 'poll';
for (const [id, {fn, keep, at, args}] of [...timers].sort((a, b) => a[1].at - b[1].at)) {
  if (!timers.has(id)) continue;
  now = Math.max(now, at);
  if (!keep) timers.delete(id);
  await fn(...args);
}
await settle();
const polled = snapshot();
let clicked = null;
if (action === 'preview' || action === 'compare') {
  phase = action;
  const label = action === 'preview' ? /предпросмотр.{0,30}обновлен/i : /сверить|сравнить|проверить версии/i;
  const button = page.querySelectorAll('button').find(node => !('disabled' in node.attrs) && label.test(node.textContent));
  assert.ok(button?.onclick, `missing public ${action} action: ${polled.text}`);
  clicked = {text: button.textContent, before: traces.length};
  await button.onclick({target: button, preventDefault() {}});
  await settle();
  clicked.after = traces.length;
}
console.log(JSON.stringify({route, mounted, initial, polled, result: snapshot(), project: options.project.name,
  traces, errors, clicked, messages}));
