// -*- coding: utf-8 -*-
/**
 * lib/fock_worker.js —— 常驻 Fock 解密 worker（Node 侧，长连接 NDJSON 协议）
 *
 * 为什么要有这个文件（相对 fock_unlock.js 的改进）：
 *   1. fock_unlock.js 每次调用都 spawn 一个 node 进程、写 2 个临时 JSON、
 *      把 191KB 的 patched glue 落盘再 require、还要固定 sleep 2500ms + 600ms；
 *      单章回退路径实测 3.4s/章，批量 30 章光固定等待就 3.1s。
 *   2. glue 的 setupUserKey 内部自带就绪队列（Es/Is）：模块异步初始化期间
 *      调用的 onkeyfocus / unlock 会按 FIFO 排队，就绪后自动依次放行
 *      （见 research 结论 + 本 worker 的 30 章全量对照回归）。
 *      所以本 worker 在 init 里 setupUserKey → onkeyfocus 连发即可，不 sleep。
 *   3. 打进 glue 的补丁只做一次：用 Module._compile 在内存里编译，不落盘。
 *
 * 协议（一行一个 JSON，stdout 只走协议，日志走 stderr）：
 *   父 → 子：{"id":1,"op":"init","fuid":"<32位>","key":"<128字符>","ts":1642763424}
 *   子 → 父：{"id":1,"ok":true}
 *   父 → 子：{"id":2,"op":"unlock","cid":"31","content":"<base64 密文>"}
 *   子 → 父：{"id":2,"ok":true,"text":"<已解密 HTML>"}
 *            {"id":2,"ok":false,"error":"unlock code=-2"}
 *   父 → 子：{"id":9,"op":"quit"}
 *
 * 启动：node lib/fock_worker.js [gluePath]
 * 多 worker 并行由 Python 侧 FockWorkerPool 负责（每个进程独立 V8 实例）。
 */
'use strict';
const fs = require('fs');
const path = require('path');
const readline = require('readline');
const Module = require('module');

const DEBUG = !!process.env.QQREAD_FOCK_DEBUG;
const say = (...a) => { if (DEBUG) process.stderr.write(a.join(' ') + '\n'); };

// 给 protocol 专用 dio: 任何库往 stdout 打日志都会污染协议，这里把 console.log 改到 stderr。
console.log = (...a) => { if (DEBUG) process.stderr.write(a.map(String).join(' ') + '\n'); };

// ---------- 1) 浏览器环境桩（与 fock_unlock.js 保持一致） ----------
// 1.1 setTimeout/setInterval 遇字符串回调（反调试 "debugger"）直接返回 0
const _st = globalThis.setTimeout, _si = globalThis.setInterval;
globalThis.setTimeout = function (fn, ms, ...r) {
  return typeof fn === 'string' ? 0 : _st(fn, Math.min(Number(ms) || 0, 5000), ...r);
};
globalThis.setInterval = function (fn, ms, ...r) {
  return typeof fn === 'string' ? 0 : _si(fn, ms, ...r);
};

// 1.2 宽松 DOM 桩：Proxy 不能加 has 陷阱（否则 `p in o` 恒真）
function perm(name) {
  const t = { __name: name, style: {}, classList: { add() {}, remove() {} }, dataset: {} };
  const c = new Map();
  return new Proxy(t, {
    get(o, p) {
      if (typeof p === 'symbol') return o[p];
      if (Object.prototype.hasOwnProperty.call(o, p)) return o[p];
      if (p === 'then') return undefined;
      if (!c.has(p)) {
        c.set(p, function () { return perm(name + '.' + String(p) + '()'); });
      }
      return c.get(p);
    },
    set(o, p, v) { o[p] = v; return true; },
  });
}

globalThis.window = globalThis;
globalThis.self = globalThis;
if (!globalThis.navigator || !globalThis.navigator.userAgent) {
  try {
    Object.defineProperty(globalThis, 'navigator', {
      value: {
        userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36 Edg/146.0.0.0',
        platform: 'Win32', language: 'zh-CN', languages: ['zh-CN', 'zh'],
        webdriver: false, hardwareConcurrency: 8, maxTouchPoints: 0,
      },
      writable: true, configurable: true, enumerable: true,
    });
  } catch (e) { /* 保持 Node 原生 navigator 即可 */ }
}
globalThis.location = {
  href: 'https://book.qq.com/book-read/0/0/', protocol: 'https:',
  host: 'book.qq.com', hostname: 'book.qq.com', origin: 'https://book.qq.com',
};
globalThis.document = {
  documentMode: undefined,
  currentScript: null,
  head: perm('head'),
  body: perm('body'),
  documentElement: perm('documentElement'),
  createElement: (t) => perm('el:' + t),
  createTextNode: () => perm('text'),
  getElementsByTagName: () => [],
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {}, removeEventListener() {},
  cookie: '',
};
globalThis.fetch = undefined;          // 逼 glue 走同步解码分支
globalThis.XMLHttpRequest = function () {};
globalThis.say = say;

process.on('uncaughtException', (e) => say('[uncaught]', String(e && e.message)));

// ---------- 2) 加载并给 glue 打补丁（只在内存里，不写文件） ----------
const gluePath = path.resolve(process.argv[2] || path.join(__dirname, 'fock_glue.js'));

function loadFock() {
  let src = fs.readFileSync(gluePath, 'utf8');
  const PATCH_ANCHOR =
    'var F={13820:function(A,r,n,t,e){return window.document.documentMode?window[B(e)](B(t)):window[B(A)][B(r)][B(n)](B(t))},';
  if (src.indexOf(PATCH_ANCHOR) < 0) {
    throw new Error('glue patch anchor not found (glue 版本可能变了)');
  }
  src = src.replace(PATCH_ANCHOR,
    'var F={13820:function(A,r,n,t,e){try{if(window.document.documentMode)return window[B(e)](B(t));var _o=window[B(A)][B(r)][B(n)];return "function"==typeof _o?_o(B(t)):0}catch(_e){return 0}},');
  // 用 Module._compile 在内存里 require：等价于「写临时文件 + require」，但零磁盘 IO
  const fakeFile = path.join(path.dirname(gluePath), '_fock_virtual_' + process.pid + '.js');
  const m = new Module(fakeFile, module);
  m.filename = fakeFile;
  m.paths = Module._nodeModulePaths(path.dirname(fakeFile));
  m._compile('var say=globalThis.say||function(){};\n' + src, fakeFile);
  return m.exports;
}

// ---------- 3) 请求处理 ----------
function send(obj) { process.stdout.write(JSON.stringify(obj) + '\n'); }

let Fock = null;
try {
  Fock = loadFock();
  if (typeof Fock !== 'function' && !(Fock && Fock.setupUserKey)) {
    throw new Error('Fock export missing, got ' + typeof Fock);
  }
} catch (e) {
  send({ id: -1, ok: false, error: 'load glue failed: ' + String(e && e.message) });
  process.exit(2);
}

let inited = false;
let fuid = null;
let key = null;
let ts = null;

function doInit(req) {
  if (!req.fuid) throw new Error('missing fuid');
  if (!req.key || req.ts == null) throw new Error('missing key/ts');
  // 同一 worker 只 init 一次（一本/一批共用一个 fkp）。若换 fkp，父进程会新起 worker。
  if (inited) {
    if (req.fuid === fuid && req.key === key && Number(req.ts) === ts) return;
    throw new Error('worker already inited with different fkp');
  }
  // 顺序连发即可：glue 的 setupUserKey 建模块是异步的，期间 onkeyfocus 会进就绪队列
  // （Es=false 时 Is.push），就绪后 FIFO 放行 —— 不需要 fock_unlock.js 里的 2500ms/600ms sleep。
  Fock.setupUserKey(req.fuid);
  window.onkeyfocus(req.key, Number(req.ts));
  fuid = req.fuid; key = req.key; ts = Number(req.ts); inited = true;
}

function doUnlock(req) {
  if (!inited) throw new Error('not inited');
  if (!req.content || !req.cid) throw new Error('missing content/cid');
  const id = req.id;
  let replied = false;
  // 解密回调可能是同步（就绪后）也可能是异步（排队中）：统一走回调，一次性回复
  Fock.unlock(req.content, String(req.cid), function (code, txt) {
    if (replied) return;
    replied = true;
    if (code !== 0) send({ id, ok: false, error: 'unlock code=' + code });
    else if (!txt || !txt.length) send({ id, ok: false, error: 'empty (cid 必须是章节号而非 ccid)' });
    else send({ id, ok: true, text: txt });
  });
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on('line', (line) => {
  const s = line.trim();
  if (!s) return;
  let req;
  try { req = JSON.parse(s); } catch (e) { send({ id: -1, ok: false, error: 'bad json' }); return; }
  const id = req.id;
  try {
    if (req.op === 'init') { doInit(req); send({ id, ok: true }); }
    else if (req.op === 'unlock') { doUnlock(req); }
    else if (req.op === 'quit') { send({ id, ok: true }); setTimeout(() => process.exit(0), 10); }
    else { send({ id, ok: false, error: 'unknown op: ' + req.op }); }
  } catch (e) {
    send({ id, ok: false, error: String(e && e.message) });
  }
});
rl.on('close', () => process.exit(0));
