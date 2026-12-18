// ==UserScript==
// @name         SafeXTM 网页监控 -> 本地信号看板
// @namespace    signal-app
// @version      0.1.0
// @description  只监控钻石VIP群与禁言发单群：盯会话列表，新消息自动点开提取全文，送本地信号程序。交流群不碰。
// @match        https://web.safextm.com/*
// @grant        GM_xmlhttpRequest
// @connect      127.0.0.1
// @run-at       document-idle
// ==/UserScript==
(function () {
  'use strict';
  const API = 'http://127.0.0.1:8765/api/webmon';
  const ALLOW = ['钻石VIP', '禁言发单'];
  const DENY = ['交流群'];
  const allowed = t => ALLOW.some(k => t.includes(k)) && !DENY.some(k => t.includes(k));
  const seen = new Set(JSON.parse(localStorage.getItem('webmon_seen') || '[]'));
  const baselined = new Set(JSON.parse(localStorage.getItem('webmon_base') || '[]'));
  const chatState = {};   // title -> {preview, unread}
  let queue = [], busy = false;

  function save() {
    localStorage.setItem('webmon_seen', JSON.stringify([...seen].slice(-3000)));
    localStorage.setItem('webmon_base', JSON.stringify([...baselined]));
  }
  function post(path, data) {
    return new Promise(res => {
      GM_xmlhttpRequest({
        method: 'POST', url: API + path,
        headers: { 'Content-Type': 'application/json' },
        data: JSON.stringify(data),
        onload: r => res(r.status), onerror: () => res(0), ontimeout: () => res(0),
        timeout: 8000,
      });
    });
  }
  function hash(s) {
    let h = 5381;
    for (let i = 0; i < s.length; i++) h = ((h << 5) + h + s.charCodeAt(i)) >>> 0;
    return h.toString(36);
  }
  const clean = s => (s || '').replace(/\u00a0/g, ' ').trim();

  // ---- 会话列表：以 h3 标题为锚，向上找整行容器 ----
  function chatItems() {
    const out = [];
    for (const h of document.querySelectorAll('h3')) {
      const title = clean(h.textContent);
      if (!allowed(title)) continue;
      let item = h;
      for (let i = 0; i < 8 && item.parentElement; i++) {
        const p = item.parentElement;
        if (p.querySelectorAll('h3').length > 1) break;
        item = p;
        if (item.getAttribute('role') === 'button' || item.tagName === 'BUTTON') break;
      }
      const text = clean(item.innerText);
      // 未读徽标：行内独立的纯数字叶子（排除时间里的数字）
      let unread = 0;
      for (const el of item.querySelectorAll('*')) {
        if (el.children.length === 0 && /^\d{1,3}$/.test(clean(el.textContent))) {
          unread = Math.max(unread, parseInt(el.textContent, 10));
        }
      }
      out.push({ title, item, text, unread });
    }
    return out;
  }

  function openChatTitle() {
    // 消息区顶部标题：取不在会话列表里的白名单 h3（列表在左侧，x 较小）
    for (const h of document.querySelectorAll('h3')) {
      const t = clean(h.textContent);
      if (allowed(t) && h.getBoundingClientRect().left > 320) return t;
    }
    return '';
  }

  // ---- 消息提取：以时间叶子为锚，向上找气泡容器 ----
  const TIME_RE = /^\d{1,2}:\d{2}\s?(AM|PM)?$/i;
  function extractMessages(chat) {
    const msgs = [];
    const leaves = [...document.querySelectorAll('*')].filter(el =>
      el.children.length === 0 && TIME_RE.test(clean(el.textContent)) &&
      el.getBoundingClientRect().left > 320);
    for (const leaf of leaves) {
      let bubble = leaf;
      for (let i = 0; i < 7 && bubble.parentElement; i++) {
        const p = bubble.parentElement;
        const times = [...p.querySelectorAll('*')].filter(el =>
          el.children.length === 0 && TIME_RE.test(clean(el.textContent)));
        if (times.length > 1) break;
        bubble = p;
        if (clean(bubble.innerText).length > clean(leaf.textContent).length + 8) break;
      }
      let text = clean(bubble.innerText);
      text = text.replace(new RegExp(clean(leaf.textContent).replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '\\s*$'), '').trim();
      text = text.replace(/\n管理员\n?/g, '\n').trim();
      if (!text || text.length < 2) continue;
      if (/^(昨天|今天|未读消息)$/.test(text)) continue;
      msgs.push({ key: hash(chat + '|' + clean(leaf.textContent) + '|' + text),
                  text, time: clean(leaf.textContent) });
    }
    // 同一气泡可能被多个时间叶子重复命中，按 key 去重保序
    const uniq = [], ks = new Set();
    for (const m of msgs) if (!ks.has(m.key)) { ks.add(m.key); uniq.push(m); }
    return uniq;
  }

  async function harvest(chat, sendLast) {
    const msgs = extractMessages(chat);
    if (!msgs.length) return;
    if (!baselined.has(chat)) {
      // 首次打开：已有消息只记基线不发送；若因未读触发，补发最后 sendLast 条
      const tail = sendLast > 0 ? msgs.slice(-Math.min(sendLast, 10)) : [];
      msgs.forEach(m => seen.add(m.key));
      baselined.add(chat); save();
      if (tail.length) await post('/messages', { chat, messages: tail });
      console.log('[webmon] 基线', chat, msgs.length, '补发', tail.length);
      return;
    }
    const fresh = msgs.filter(m => !seen.has(m.key));
    if (!fresh.length) return;
    fresh.forEach(m => seen.add(m.key)); save();
    const st = await post('/messages', { chat, messages: fresh });
    console.log('[webmon] 新消息', chat, fresh.length, '送达状态', st);
  }

  async function processQueue() {
    if (busy) return;
    busy = true;
    while (queue.length) {
      const { title, unread } = queue.shift();
      const it = chatItems().find(c => c.title === title);
      if (!it) continue;
      if (openChatTitle() !== title) {
        it.item.click();
        await new Promise(r => setTimeout(r, 1500));
      }
      await harvest(title, unread || 0);
    }
    busy = false;
  }

  function scan() {
    for (const c of chatItems()) {
      const prev = chatState[c.title] || {};
      const changed = prev.text !== undefined && prev.text !== c.text;
      chatState[c.title] = { text: c.text, unread: c.unread };
      if (openChatTitle() === c.title) {
        harvest(c.title, 0);           // 正在打开的群：直接提取新消息
      } else if (c.unread > 0 || changed) {
        if (!queue.some(q => q.title === c.title)) queue.push({ title: c.title, unread: c.unread });
      }
    }
    processQueue();
  }

  // ---- 诊断：把页面结构样本发本地程序，供校准选择器（只发本机） ----
  function diag() {
    const cls = {};
    document.querySelectorAll('[class]').forEach(el => {
      String(el.className).split(/\s+/).forEach(c => { if (c) cls[c] = (cls[c] || 0) + 1; });
    });
    const top = Object.entries(cls).sort((a, b) => b[1] - a[1]).slice(0, 60);
    const items = chatItems();
    post('/diag', {
      url: location.href, at: new Date().toISOString(),
      h3: [...document.querySelectorAll('h3')].map(h => clean(h.textContent)),
      topClasses: top,
      chatItemSample: items.length ? items[0].item.outerHTML.slice(0, 3000) : '',
      openChat: openChatTitle(),
    });
  }

  let timer = null;
  new MutationObserver(() => { clearTimeout(timer); timer = setTimeout(scan, 800); })
    .observe(document.body, { subtree: true, childList: true, characterData: true });
  setInterval(scan, 4000);
  setInterval(() => post('/heartbeat', { detail: '打开中: ' + (openChatTitle() || '无') }), 30000);
  post('/heartbeat', { detail: '脚本启动' });
  setTimeout(diag, 3000);
  setTimeout(scan, 2000);
  console.log('[webmon] 已启动，只监控:', ALLOW.join('/'));
})();
