// ==UserScript==
// @name         SafeXTM 网页监控 -> 本地信号看板
// @namespace    signal-app
// @version      1.9
// @description  只监控钻石VIP群与禁言发单群：盯会话列表，新消息自动点开提取全文，送本地信号程序。交流群不碰。
// @match        https://web.safextm.com/*
// @grant        GM_xmlhttpRequest
// @grant        unsafeWindow
// @connect      127.0.0.1
// @run-at       document-idle
// ==/UserScript==
(function () {
  'use strict';
  // 单例守卫：iframe 内不跑；同页重复注入只跑第一份
  if (window.top !== window.self) return;
  if (window.__webmon_started) return;
  window.__webmon_started = true;
  const API = 'http://127.0.0.1:8765/api/webmon';
  const ALLOW = ['钻石VIP', '禁言发单'];
  const DENY = ['交流群'];
  const allowed = t => ALLOW.some(k => t.includes(k)) && !DENY.some(k => t.includes(k));
  const seen = new Set(JSON.parse(localStorage.getItem('webmon_seen_v3') || '[]'));
  const baselined = new Set(JSON.parse(localStorage.getItem('webmon_base_v3') || '[]'));
  const chatState = {};   // title -> {preview, unread}
  let queue = [], busy = false;
  const harvestedAt = {};  // title -> {text, at}
  const maxId = JSON.parse(localStorage.getItem('webmon_maxid') || '{}');
  const midOf = m => m.key.startsWith('mid') ? parseInt(m.key.slice(3), 10) || 0 : 0;

  function save() {
    localStorage.setItem('webmon_seen_v3', JSON.stringify([...seen].slice(-3000)));
    localStorage.setItem('webmon_base_v3', JSON.stringify([...baselined]));
    localStorage.setItem('webmon_maxid', JSON.stringify(maxId));
  }
  function post(path, data) {
    return new Promise(res => {
      GM_xmlhttpRequest({
        method: 'POST', url: API + path,
        headers: { 'Content-Type': 'application/json' },
        data: JSON.stringify(data),
        onload: r => { let b = null; try { b = JSON.parse(r.responseText); } catch (e) {} res({ status: r.status, body: b }); },
        onerror: () => res({ status: 0 }), ontimeout: () => res({ status: 0 }),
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

  // ---- 会话列表（Telegram Web A 结构，2026-12-19 诊断实证） ----
  function chatItems() {
    const out = [];
    for (const item of document.querySelectorAll('a.ListItem-button')) {
      const h = item.querySelector('h3.fullName');
      const title = clean(h && h.textContent);
      if (!allowed(title)) continue;
      const badge = item.querySelector('.ChatBadge.unread');
      const unread = badge ? parseInt(clean(badge.textContent), 10) || 0 : 0;
      const preview = clean((item.querySelector('.last-message') || {}).textContent);
      const time = clean((item.querySelector('.LastMessageMeta .time') || {}).textContent);
      out.push({ title, item, text: time + '|' + preview, unread,
                 peer: item.getAttribute('href') || '' });
    }
    return out;
  }

  function openChatTitle() {
    // 以 URL hash 的会话标识为准（页眉标题元素结构不稳定）
    for (const c of chatItems()) {
      if (c.peer && location.hash === c.peer) return c.title;
    }
    return '';
  }

  // ---- 消息提取（.message-list-item > .Message，诊断实证） ----
  function extractMessages(chat) {
    const msgs = [];
    let lastSender = '';
    const items = document.querySelectorAll('.message-list-item');
    let bubbles = 0, contents = 0;
    for (const item of items) {
      const bubble = item.classList.contains('Message') ? item
        : item.querySelector('.Message');
      if (!bubble) continue;
      bubbles++;
      const senderEl = bubble.querySelector('.message-title-name');
      if (senderEl) lastSender = clean(senderEl.textContent);
      const content = bubble.querySelector('.text-content') || bubble.querySelector('.message-content');
      if (!content) continue;
      contents++;
      const clone = content.cloneNode(true);
      clone.querySelectorAll('.MessageMeta, .message-time').forEach(e => e.remove());
      let text = clean(clone.textContent);
      if (!text || text.length < 2) continue;
      const timeEl = bubble.querySelector('.message-time');
      const time = clean((timeEl || {}).textContent);
      const mid = item.getAttribute('data-message-id') || bubble.getAttribute('data-message-id') || '';
      msgs.push({ key: mid ? 'mid' + mid : hash(chat + '|' + time + '|' + text),
                  sender: lastSender, text, time,
                  ts: parseMsgTime(timeEl, time) });
    }
    if (!contents) console.log('[webmon] 提取诊断', chat, '消息项', items.length, '气泡', bubbles, '正文', contents);
    const uniq = [], ks = new Set();
    for (const m of msgs) if (!ks.has(m.key)) { ks.add(m.key); uniq.push(m); }
    return uniq;
  }

  // 消息本身的时间 -> epoch 秒。优先 .message-time 的 title 全日期，
  // 否则解析 HH:MM（今天，晚于当前时刻则算昨天）
  function parseMsgTime(el, text) {
    const title = el && (el.getAttribute('title') || '');
    // 中文全日期 title: 2026年12月20日 下午1:40 / 2026-12-20 13:40
    const full = (title || '').match(
      /(\d{4})[-年\/](\d{1,2})[-月\/](\d{1,2})日?\D{0,4}?(上午|下午|凌晨|晚上|中午|AM|PM)?\s*(\d{1,2}):(\d{2})/i);
    if (full) {
      let h = +full[5];
      if (/下午|晚上|PM/i.test(full[4] || '') && h < 12) h += 12;
      if (/上午|凌晨|AM/i.test(full[4] || '') && h === 12) h = 0;
      const d = new Date(+full[1], +full[2] - 1, +full[3], h, +full[6]);
      if (!isNaN(d)) return Math.floor(d.getTime() / 1000);
    }
    if (title) {
      const d = new Date(title);
      if (!isNaN(d)) return Math.floor(d.getTime() / 1000);
    }
    const m = (text || '').match(/(上午|下午|凌晨|晚上|中午|AM|PM)?\s*(\d{1,2}):(\d{2})/i);
    if (!m) return null;
    let h = +m[2];
    if (/下午|晚上|PM/i.test(m[1] || '') && h < 12) h += 12;
    if (/上午|凌晨|AM/i.test(m[1] || '') && h === 12) h = 0;
    const now = new Date();
    const d = new Date(now.getFullYear(), now.getMonth(), now.getDate(),
                       h, +m[3]);
    if (d.getTime() > now.getTime() + 5 * 60000) d.setDate(d.getDate() - 1);
    return Math.floor(d.getTime() / 1000);
  }

  function summarize(results) {
    if (!results) return '(服务端旧版无结果明细)';
    const c = {};
    results.forEach(x => { c[x] = (c[x] || 0) + 1; });
    return Object.entries(c).map(([k, v]) => k + '×' + v).join('；');
  }

  async function harvest(chat, sendLast, force) {
   try {
    const msgs = extractMessages(chat);
    if (!baselined.has(chat)) console.log('[webmon] 提取', chat, msgs.length, '条');
    if (!msgs.length) return;
    if (!baselined.has(chat) && !force) {
      // 首次打开：已有消息只记基线不发送；若因未读触发，补发最后 sendLast 条
      const want = sendLast;
      const tail = want > 0 ? msgs.slice(-Math.min(want, 10)) : [];
      msgs.forEach(m => seen.add(m.key));
      maxId[chat] = Math.max(maxId[chat] || 0, ...msgs.map(midOf));
      baselined.add(chat); save();
      let ins = null;
      if (tail.length) { console.log('[webmon] 准备补发', chat, tail.length, '条'); const r = await post('/messages', { chat, messages: tail }); console.log('[webmon] 补发返回', r.status, r.body); ins = r.body && r.body.inserted; }
      console.log('[webmon] 基线', chat, msgs.length, '补发', tail.length, '入库', ins);
      return;
    }
    const fresh = force ? msgs.slice(-50) : msgs.filter(m => !seen.has(m.key) &&
      (!midOf(m) || !maxId[chat] || midOf(m) > maxId[chat]));
    if (!fresh.length) return;
    fresh.forEach(m => seen.add(m.key));
    maxId[chat] = Math.max(maxId[chat] || 0, ...fresh.map(midOf)); save();
    console.log('[webmon] 准备发送', chat, fresh.length, '条');
    const r = await post('/messages', { chat, messages: fresh });
    console.log('[webmon] 新消息', chat, fresh.length, '送达状态', r.status, '入库', r.body && r.body.inserted,
      '处理结果', summarize(r.body && r.body.results));
   } catch (e) { console.log('[webmon] harvest出错', chat, e); }
  }

  async function processQueue() {
    if (busy) return;
    busy = true;
    try {
    while (queue.length) {
      const { title, unread } = queue.shift();
      const it = chatItems().find(c => c.title === title);
      if (!it) continue;
      if (openChatTitle() !== title) {
        console.log('[webmon] 点开', title, it.peer);
        const target = it.item.querySelector('.info') || it.item;
        for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
          target.dispatchEvent(new MouseEvent(type, { bubbles: true, cancelable: true }));
        }
        it.item.click();
        if (it.peer && location.hash !== it.peer) location.hash = it.peer;
        await new Promise(r => setTimeout(r, 1800));
        console.log('[webmon] 点开后当前群', openChatTitle() || '(未识别)');
      }
      await harvest(title, unread || 0);
      const now = chatItems().find(c => c.title === title);
      harvestedAt[title] = { text: now ? now.text : '', at: Date.now() };
    }
    } catch (e) { console.log('[webmon] 处理出错', e); }
    busy = false;
  }

  function scan() {
    const items = chatItems();
    const scanKey = items.map(c => c.title + c.unread).join('/') + '|' + openChatTitle();
    if (scanKey !== scan._last) {
      scan._last = scanKey;
      console.log('[webmon] 扫描', items.map(c => c.title + ' 未读' + c.unread).join(' / ') || '未找到白名单群',
                  '| 当前打开', openChatTitle() || '(无)');
    }
    for (const c of items) {
      const prev = chatState[c.title] || {};
      const changed = prev.text !== undefined && prev.text !== c.text;
      chatState[c.title] = { text: c.text, unread: c.unread };
      if (openChatTitle() === c.title) {
        harvest(c.title, 0);           // 正在打开的群：直接提取新消息
      } else if ((c.unread > 0 || changed) &&
                 !(harvestedAt[c.title] && harvestedAt[c.title].text === c.text &&
                   Date.now() - harvestedAt[c.title].at < 120000)) {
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
      messageSample: (() => { const m = document.querySelector('.message-list-item');
        return m ? m.outerHTML.replace(/src="data:[^"]*"/g, 'src="data:..."').slice(0, 3000) : ''; })(),
    });
  }

  // 手动重发当前打开群的全部可见消息（诊断过滤用）：控制台输入 webmonResend()
  unsafeWindow.webmonResend = async () => {
    const chat = openChatTitle();
    if (!chat) { console.log('[webmon] 先点开钻石VIP或禁言发单群再运行 webmonResend()'); return; }
    console.log('[webmon] 手动重发', chat);
    baselined.add(chat);
    await harvest(chat, 0, true);
  };
  console.log('[webmon] 脚本 v1.6 已加载，诊断重发命令: webmonResend()');

  let timer = null;
  new MutationObserver(() => { clearTimeout(timer); timer = setTimeout(scan, 800); })
    .observe(document.body, { subtree: true, childList: true, characterData: true });
  setInterval(scan, 4000);
  setInterval(() => post('/heartbeat', { detail: '脚本v1.9 · 打开中: ' + (openChatTitle() || '无') }), 30000);
  post('/heartbeat', { detail: '脚本v1.9 启动' });
  console.log('[webmon] 脚本 v1.9 已启动');
  setTimeout(diag, 3000);
  let diagTries = 0;
  const diagTimer = setInterval(() => {
    diagTries++;
    if (document.querySelector('.message-list-item') || diagTries > 20) {
      diag(); clearInterval(diagTimer);
      console.log('[webmon] 诊断已发送，消息样本', !!document.querySelector('.message-list-item'));
    }
  }, 5000);
  setTimeout(scan, 2000);
  console.log('[webmon] 已启动，只监控:', ALLOW.join('/'));
})();
