// 共用冰箱管家 - 前端
// 前端只做兩件事：把資料畫出來、把操作送給後端。剩幾天、要不要提醒都是後端算的。

(function () {
  // ---- 後端位置 ----
  const raw = window.__API_BASE__ || '';
  const unresolved = raw.startsWith('__PORT_');
  // 本機用 python app.py 跑：前後端同一個網域，直接用相對路徑
  const API = unresolved ? '' : raw.replace(/\/$/, '');

  // 後端來的字一律跳脫再塞進 innerHTML，免得有人在食物名稱裡塞 HTML
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const $ = (s) => document.querySelector(s);
  const $$ = (s) => Array.from(document.querySelectorAll(s));

  let state = null;
  let me = null;            // 目前這支手機是誰
  let filter = 'all';
  let category = '';
  let zone = 'fridge';      // 冷藏 / 冷凍

  const ICONS = {
    '熟食／便當': '🍱', '飲品（開封）': '🧃', '乳製品': '🥛', '蛋': '🥚', '葉菜類': '🥬',
    '水果': '🍎', '生肉／海鮮': '🥩', '豆腐／豆製品': '🧈', '冷凍食品': '🥟', '其他': '🍽️',
  };
  const NOTE_ICON = { soon: '⏰', expired: '🗑️', door: '🚪', temp: '🌡️', info: '✅', recovered: '✅' };
  const TAG_TEXT = { soon: '快到期', expired: '過期了', door: '門沒關', temp: '溫度太高', recovered: '沒事了', info: '公告' };

  // ---- 小工具 ----
  function toast(msg, bad) {
    const t = $('#toast');
    t.textContent = msg;
    t.className = 'toast show' + (bad ? ' bad' : '');
    clearTimeout(toast._t);
    toast._t = setTimeout(() => (t.className = 'toast'), 2400);
  }

  async function api(path, body) {
    const opt = body === undefined ? {} : {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    };
    const r = await fetch(API + path, opt);
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || '後端沒回應');
    return data;
  }

  const md = (iso) => iso.slice(5).replace('-', '/');           // 2026-11-11 -> 11/11
  const hm = (iso) => iso.slice(11, 16);                        // 時:分
  const dateLabel = (iso) => {
    if (!state) return md(iso);
    const d = iso.slice(0, 10);
    if (d === state.real_today) return '今天 ' + hm(iso);
    return md(d) + ' ' + hm(iso);
  };
  const daysText = (f) => {
    if (f.days_left < 0) return `過期 ${-f.days_left} 天`;
    if (f.days_left === 0) return '今天到期';
    if (f.days_left === 1) return '明天到期';
    return `剩 ${f.days_left} 天`;
  };

  // 內容一樣就不動，選單開著的時候才不會被重畫關掉
  const setHtml = (el, html) => { if (el.dataset.h !== html) { el.dataset.h = html; el.innerHTML = html; } };

  // ---- 載入 ----
  // quiet = 背景定時抓：資料沒變就不重畫，連不上也不吵
  let lastSig = '';
  async function load(quiet) {
    let next;
    try {
      next = await api('/api/state');
    } catch (e) {
      if (quiet !== true) toast('連不上後端，確認 app.py 有在跑：' + e.message, true);
      return;
    }
    const sig = JSON.stringify(next);
    if (quiet === true && sig === lastSig) return;
    lastSig = sig;
    state = next;
    if (me === null || !state.members.some((m) => m.id === me)) me = state.members[0].id;
    render();
    if (!load.urlDone) { load.urlDone = true; applyUrl(); }
  }

  // ---- 畫面 ----
  function render() {
    const meObj = state.members.find((m) => m.id === me);
    $('#me-dot').textContent = meObj.name.slice(-1);
    $('#alerts-who').textContent = meObj.name;

    // 身分選單
    if (!state.members.some((m) => m.id === me)) me = state.members[0].id;
    const sel = $('#me');
    setHtml(sel, state.members.map((m) => `<option value="${m.id}" ${m.id === me ? 'selected' : ''}>${esc(m.name)}</option>`).join(''));

    const n = state.foods.length;
    $('#subline').textContent = `${state.scene.space}・${n} 樣東西`;
    const WEEK = ['日', '一', '二', '三', '四', '五', '六'];
    const td = new Date(state.today + 'T00:00:00');
    $('#topdate').textContent = `${td.getMonth() + 1} 月 ${td.getDate()} 日　週${WEEK[td.getDay()]}`;
    $('#offset-badge').hidden = !state.day_offset;
    $('#offset-badge').textContent = `快轉 ${state.day_offset} 天`;

    // 場域選單
    const sc = $('#scene');
    setHtml(sc, state.scenes.map((x) => `<option value="${x.key}" ${x.key === state.scene.key ? 'selected' : ''}>${esc(x.space)}</option>`).join(''));

    // 規則
    $('#rule-days').textContent = state.rules.remind_days;
    $('#rule-temp').textContent = state.rules.temp_max;
    $('#rule-ftemp-text').textContent = state.rules.freezer_max;

    renderAddForm();
    renderList();
    renderAlerts();
    renderStatus();
    renderChat();
    renderLabels();
    renderSettings();
    renderDemo();
  }

  // ---- 標籤：每人一張 QR，掃了直接進登記頁、擁有者已選好 ----
  // 標籤連到哪：手機要連得到才行。
  // 在公開網址或區網 IP 上開，就用現在這個網址；其他情況（預覽頁、localhost）手機進不來，一律連到公開網址。
  const PUBLIC_URL = 'https://shared-fridge.pplx.app/';
  const pageUrl = () => {
    const h = location.hostname;
    const lan = /^(192\.168\.|10\.|172\.(1[6-9]|2\d|3[01])\.)/.test(h);
    if (!lan && h !== new URL(PUBLIC_URL).hostname) return PUBLIC_URL;
    const b = (location.origin + location.pathname).replace(/\/+$/, '');
    return /\.html?$/.test(b) ? b : b + '/';
  };
  const qrSrc = (url) => `${API}/api/qr.svg?text=${encodeURIComponent(url)}`;
  function renderLabels() {
    const box = $('#label-grid');
    const key = pageUrl() + '|' + state.scene.key + '|' + state.members.map((m) => m.name).join(',');
    if (box.dataset.key === key) return;  // 沒變就不重畫，免得 QR 一直閃
    box.dataset.key = key;
    if (!state.qr_ready) {
      box.innerHTML = '<div class="empty">後端還沒裝 segno，先 <code>pip install segno</code> 再重開 app.py 就會有 QR 了。</div>';
      return;
    }
    const fridge = `
      <div class="sticker fridge">
        <img src="${qrSrc(pageUrl() + '?tab=add')}" alt="冰箱登記 QR">
        <div class="nm">${esc(state.scene.space)}</div>
        <div class="muted">放東西前掃一下登記</div>
      </div>`;
    const people = state.members.map((m) => `
      <div class="sticker">
        <img src="${qrSrc(pageUrl() + '?owner=' + encodeURIComponent(m.name))}" alt="${esc(m.name)} 的標籤">
        <div class="nm"><span class="dot">${esc(m.name.slice(-1))}</span>${esc(m.name)}</div>
        <div class="muted">貼在${esc(m.name)}的收納盒，掃了就算${esc(m.name)}的</div>
      </div>`).join('');
    box.innerHTML = fridge + people;
  }

  // ---- 示範：把現在的數字填進去，方便改 ----
  let simDoor = 'closed';
  function setDoor(v) {
    simDoor = v;
    document.querySelectorAll('#d-door button').forEach((b) => b.classList.toggle('on', b.dataset.v === v));
    $('#d-open-row').hidden = v !== 'open';
  }
  function renderDemo() {
    const r = state.rules;
    $('#d-limits').textContent = `冷藏超過 ${r.temp_max}°C、冷凍高於 ${r.freezer_max}°C、門開超過 ${r.door_open_limit} 秒會跳提醒。`;
    const td = new Date(state.today + 'T00:00:00');
    $('#d-today').textContent = `現在算 ${td.getMonth() + 1}/${td.getDate()}` + (state.day_offset ? `，比今天多 ${state.day_offset} 天` : '，就是今天');
    if ($('#form-sim').dataset.dirty) return;  // 正在改就不要蓋掉
    $('#d-temp').value = state.sensor.temp;
    $('#d-ftemp').value = state.sensor.temp_freezer;
    setDoor(state.sensor.door);
  }

  // ---- 設定 ----
  function renderSettings() {
    const f = $('#form-settings');
    if (f.dataset.dirty) return;  // 正在改就不要蓋掉
    $('#s-remind').value = state.rules.remind_days;
    $('#s-door').value = state.rules.door_open_limit;
    $('#s-temp').value = state.rules.temp_max;
    $('#s-ftemp').value = state.rules.freezer_max;
  }

  function renderAddForm() {
    // 擁有者 chips：預設選「我」
    const oc = $('#owner-chips');
    if (!oc.dataset.owner || !state.members.some((m) => String(m.id) === oc.dataset.owner)) oc.dataset.owner = String(me);
    oc.innerHTML = state.members.map((m) =>
      `<button type="button" class="chip ${String(m.id) === oc.dataset.owner ? 'on' : ''}" data-id="${m.id}">${esc(m.name)}</button>`).join('');

    // 分類 chips
    const cc = $('#cat-chips');
    cc.innerHTML = Object.keys(state.category_days).map((c) =>
      `<button type="button" class="chip ${c === category ? 'on' : ''}" data-cat="${esc(c)}">${ICONS[c] || ''} ${esc(c)}</button>`).join('');

    // 日期預設今天（系統時間）
    const p = $('#f-putin');
    if (!p.value) p.value = state.today;
  }

  function renderList() {
    $('#c-ok').textContent = state.counts.ok;
    $('#c-soon').textContent = state.counts.soon;
    $('#c-expired').textContent = state.counts.expired;

    let foods = state.foods;
    if (filter === 'mine') foods = foods.filter((f) => f.owner_id === me);
    if (filter === 'fridge' || filter === 'freezer') foods = foods.filter((f) => f.zone === filter);
    if (filter === 'attention') foods = foods.filter((f) => f.status !== 'ok');

    const box = $('#food-list');
    if (!foods.length) {
      box.innerHTML = `<div class="empty">${filter === 'mine' ? '你目前沒有東西在冰箱裡。' : filter === 'attention' ? '沒有待清理的，不錯。' : filter === 'freezer' ? '冷凍庫是空的。' : '冰箱空的。'}</div>`;
      return;
    }
    box.innerHTML = foods.map((f) => {
      const mine = f.owner_id === me;
      const acts = (f.status !== 'ok' || mine) ? `
        <div class="acts">
          <button class="main" data-done="${f.id}">${f.status === 'expired' ? '丟掉了' : '吃掉了'}</button>
          ${f.status === 'soon' && mine ? `<button data-snooze="${f.id}">延一天</button>` : ''}
          ${!mine && f.status === 'expired' ? `<span class="muted" style="align-self:center">（${esc(f.owner)}的，順手幫忙丟也行）</span>` : ''}
        </div>` : '';
      return `
      <div class="food ${f.status} ${f.zone}">
        <div>
          <div class="name">${ICONS[f.category] || ''} ${esc(f.name)} ${mine ? '<span class="badge blue">我的</span>' : ''}${f.status === 'expired' ? '<span class="badge expired">待清理</span>' : ''}</div>
          <div class="meta">${esc(f.owner)}・${md(f.put_in)} 放的・${esc(f.category)}${f.zone === 'freezer' ? '・<b style="color:var(--blue)">冷凍</b>' : ''}</div>
        </div>
        <div class="days">${daysText(f)}<div class="muted" style="font-weight:400">到 ${md(f.expires)}</div></div>
        ${acts}
      </div>`;
    }).join('');
  }

  function renderAlerts() {
    const mine = state.notifications.filter((x) => x.target === 'member' && x.member_id === me);
    const unread = mine.filter((x) => !x.read).length;
    const pill = $('#pill-alerts');
    pill.hidden = !unread;
    pill.textContent = unread;

    const box = $('#alert-list');
    if (!mine.length) {
      box.innerHTML = '<div class="empty">沒有新提醒，東西都還好。</div>';
      return;
    }
    let lastDay = '';
    box.innerHTML = mine.map((x) => {
      const day = x.created_at.slice(0, 10);
      const head = day !== lastDay ? `<div class="section-title">${day === state.real_today ? '今天' : md(day)}</div>` : '';
      lastDay = day;
      const food = state.foods.find((f) => f.id === x.food_id);
      const acts = food && (x.kind === 'soon' || x.kind === 'expired') ? `
        <div class="acts" style="display:flex;gap:var(--s2);margin-top:var(--s2)">
          <button class="btn sm" data-done="${food.id}">${x.kind === 'expired' ? '丟掉了' : '吃掉了'}</button>
          ${x.kind === 'soon' ? `<button class="btn sm ghost" data-snooze="${food.id}">延一天</button>` : ''}
        </div>` : '';
      return head + `
      <div class="notice ${x.kind} ${x.read ? '' : 'unread'}">
        <div class="ic">${NOTE_ICON[x.kind] || '🔔'}</div>
        <div>
          <div class="t">${esc(x.title)}</div>
          <div class="b">${esc(x.body)}</div>
          <div class="when">${dateLabel(x.created_at)}</div>
          ${acts}
        </div>
      </div>`;
    }).join('');
  }

  function renderStatus() {
    const s = state.sensor;
    const open = s.door === 'open';
    $('#door').className = 'door-gfx' + (open ? ' open' : '');
    $('#door-text').textContent = open ? '開著' : '關著';
    $('#door-text').className = 'big ' + (open && s.door_open_secs > state.rules.door_open_limit ? 'bad' : 'ok');
    $('#door-sub').innerHTML = open ? `已開 ${Math.floor(s.door_open_secs / 60)} 分 ${s.door_open_secs % 60} 秒` : '&nbsp;';

    const fhot = s.temp_freezer > state.rules.freezer_max;
    $('#ftemp-text').textContent = s.temp_freezer.toFixed(1) + '°C';
    $('#ftemp-text').className = 'big ' + (fhot ? 'bad' : 'ok');
    // -25°C 在最左，0°C 在最右
    $('#ftemp-dot').style.left = Math.max(2, Math.min(98, ((s.temp_freezer + 25) / 25) * 100)) + '%';

    const hot = s.temp > state.rules.temp_max;
    $('#temp-text').textContent = s.temp.toFixed(1) + '°C';
    $('#temp-text').className = 'big ' + (hot ? 'bad' : 'ok');
    // 0°C 在最左，12°C 在最右
    const pct = Math.max(2, Math.min(98, (s.temp / 12) * 100));
    $('#temp-dot').style.left = pct + '%';
    $('#sensor-upd').textContent = hm(s.updated_at);

    const problems = [];
    if (open && s.door_open_secs > state.rules.door_open_limit) problems.push('門沒關');
    if (hot) problems.push('冷藏太熱');
    if (fhot) problems.push('冷凍在退冰');
    const pill = $('#pill-status');
    pill.hidden = !problems.length;
    pill.textContent = problems.length;
    $('#status-alert').innerHTML = problems.length ? `
      <div class="notice door">
        <div class="ic">⚠️</div>
        <div><div class="t">${problems.join('，')}</div><div class="b">群組已經收到訊息了，看誰${state.scene.here}去看一下。</div></div>
      </div>` : `
      <div class="notice recovered">
        <div class="ic">✅</div>
        <div><div class="t">目前沒事</div><div class="b">門關著，溫度也正常。</div></div>
      </div>`;

    $('#sensor-log').innerHTML = state.sensor_log.map((l) => `
      <div class="row"><span>${dateLabel(l.at)}　${esc(l.event)}</span>
      <span class="badge ${l.level === 'ok' ? 'ok' : l.level === 'warn' ? 'soon' : 'expired'}">${l.level === 'ok' ? '正常' : l.level === 'warn' ? '注意' : '異常'}</span></div>`).join('') || '<div class="empty">還沒有紀錄</div>';
  }

  function renderChat() {
    const box = $('#chat');
    const meName = state.members.find((m) => m.id === me).name;
    box.innerHTML = state.group_messages.map((m) => {
      const bot = m.sender === 'bot';
      const name = bot ? '冰箱管家' : m.sender;
      return `
      <div class="msg">
        <div class="av ${bot ? '' : 'user'}">${bot ? '冰' : esc(name.slice(-1))}</div>
        <div>
          <div class="who">${esc(name)}${!bot && m.sender === meName ? '（我）' : ''}</div>
          <div class="bubble">${esc(m.text)}${m.tag ? `<br><span class="tag ${esc(m.tag)}">${esc(TAG_TEXT[m.tag] || m.tag)}</span>` : ''}</div>
          <div class="stamp">${dateLabel(m.created_at)}</div>
        </div>
      </div>`;
    }).join('');
    // 有新訊息才捲到底，不然往上翻舊訊息會一直被拉回來
    if (box.dataset.n !== String(state.group_messages.length)) {
      box.dataset.n = String(state.group_messages.length);
      box.scrollTop = box.scrollHeight;
    }
    $('#typing').hidden = !state.pending_messages;

    // 快速回覆：依冰箱現況產生幾句常講的話，點了就送
    const notMine = state.foods.filter((f) => f.owner !== meName);
    const bad = notMine.find((f) => f.status === 'expired') || notMine.find((f) => f.status === 'soon');
    const mineSoon = state.foods.find((f) => f.owner === meName && f.status !== 'expired');
    const borrow = notMine.find((f) => f.status === 'ok');
    const quick = [
      bad ? `${bad.name.split('（')[0]}是誰的？快壞了` : null,
      mineSoon ? `我的${mineSoon.name.split('（')[0]}快到期了，大家可以拿去` : null,
      borrow ? `${borrow.owner}，${borrow.name.split('（')[0]}可以吃一點嗎` : null,
      '冰箱還有牛奶嗎',
      '冰箱門是誰沒關？',
      '冰箱有味道欸',
      '今天好熱',
      '週末一起清冰箱？',
      '要不要一起團購？',
    ].filter(Boolean).slice(0, 8);
    $('#quick').innerHTML = quick.map((q) => `<button type="button" class="chip" data-q="${esc(q)}">${esc(q)}</button>`).join('');
  }

  // ---- 事件 ----
  function showTab(name) {
    if (!$('#panel-' + name)) return;
    $$('.tab').forEach((t) => t.classList.toggle('active', t.dataset.tab === name));
    $$('.panel').forEach((p) => p.classList.toggle('active', p.id === 'panel-' + name));
    if (name === 'alerts') {
      api('/api/notifications/read', { member_id: me }).then(load).catch(() => {});
    }
    if (name === 'group') {
      const box = $('#chat');
      box.scrollTop = box.scrollHeight; // 切過來時直接看最新的訊息
    }
  }
  $('#tabs').addEventListener('click', (e) => {
    const b = e.target.closest('.tab');
    if (b) showTab(b.dataset.tab);
  });

  // 從標籤 QR 進來：?owner=小華 → 以小華身分開登記頁；?tab=add → 直接開登記頁
  function applyUrl() {
    const q = new URLSearchParams(location.search);
    const owner = q.get('owner');
    const tab = q.get('tab');
    if (!owner && !tab) return;
    if (owner) {
      const m = state.members.find((x) => x.name === owner);
      if (m) {
        me = m.id;
        $('#owner-chips').dataset.owner = String(me);
        render();
        toast(`掃的是${m.name}的標籤，這次登記算${m.name}的。`);
      } else {
        toast(`這張標籤是「${owner}」的，但這個空間沒有這個人。`, true);
      }
      showTab('add');
    } else if (tab) {
      showTab(tab);
    }
    history.replaceState(null, '', location.pathname);  // 網址清乾淨，重新整理不會再跳
  }

  $('#me').addEventListener('change', (e) => {
    me = Number(e.target.value);
    $('#owner-chips').dataset.owner = String(me);
    render();
  });

  $('#owner-chips').addEventListener('click', (e) => {
    const b = e.target.closest('[data-id]');
    if (!b) return;
    $('#owner-chips').dataset.owner = b.dataset.id;
    renderAddForm();
  });

  $('#cat-chips').addEventListener('click', (e) => {
    const b = e.target.closest('[data-cat]');
    if (!b) return;
    category = b.dataset.cat;
    if (category === '冷凍食品' && zone !== 'freezer') setZone('freezer');
    fillExpiry();
    renderAddForm();
  });

  function setZone(z) {
    zone = z;
    $$('#zone-seg button').forEach((x) => x.classList.toggle('on', x.dataset.zone === z));
  }
  $('#zone-seg').addEventListener('click', (e) => {
    const b = e.target.closest('[data-zone]');
    if (!b) return;
    setZone(b.dataset.zone);
    if (category) fillExpiry();
  });

  function fillExpiry() {
    const days = (zone === 'freezer' ? state.freezer_days : state.category_days)[category];
    const base = $('#f-putin').value || state.today;
    const d = new Date(base + 'T00:00:00');
    d.setDate(d.getDate() + days);
    $('#f-exp').value = d.toISOString().slice(0, 10);
    $('#cat-hint').innerHTML = `${category}${zone === 'freezer' ? '冷凍' : '冷藏'}大概放 <b>${days} 天</b>，我先幫你填 ${md($('#f-exp').value)}。包裝有寫日期的話就改成包裝上的。<br><span class="muted">天數是查美國農業部 FoodKeeper 和食藥署的建議抓的</span>`;
  }

  $('#form-add').addEventListener('submit', async (e) => {
    e.preventDefault();
    const body = {
      owner_id: Number($('#owner-chips').dataset.owner),
      name: $('#f-name').value.trim(),
      category: category || '其他',
      zone,
      put_in: $('#f-putin').value,
      expires: $('#f-exp').value,
    };
    try {
      const r = await api('/api/foods', body);
      toast(`${body.name} 記好了，${r.owner}的，快到期會提醒。`);
      $('#f-name').value = '';
      $('#f-exp').value = '';
      category = '';
      setZone('fridge');
      $('#cat-hint').textContent = '選分類會自動填到期日，包裝有寫的話照包裝改。';
      await load();
    } catch (err) {
      toast(err.message, true);
    }
  });

  $('#list-filter').addEventListener('click', (e) => {
    const b = e.target.closest('[data-f]');
    if (!b) return;
    filter = b.dataset.f;
    $$('#list-filter .chip').forEach((c) => c.classList.toggle('on', c === b));
    renderList();
  });

  // 吃掉／丟掉／延一天（清單與提醒共用）
  document.addEventListener('click', async (e) => {
    const done = e.target.closest('[data-done]');
    const snooze = e.target.closest('[data-snooze]');
    try {
      if (done) {
        await api(`/api/foods/${done.dataset.done}/done`, { action: 'done' });
        toast('好，從冰箱拿掉了。');
        await load();
      } else if (snooze) {
        const r = await api(`/api/foods/${snooze.dataset.snooze}/snooze`, {});
        toast(`好，改成 ${md(r.expires)} 到期。`);
        await load();
      }
    } catch (err) {
      toast(err.message, true);
    }
  });

  $('#form-chat').addEventListener('submit', async (e) => {
    e.preventDefault();
    const text = $('#chat-text').value.trim();
    if (!text) return;
    const sender = state.members.find((m) => m.id === me).name;
    try {
      const r = await api('/api/group/messages', { sender, text });
      $('#chat-text').value = '';
      await load();
      waitReplies(r.wait || 0);
    } catch (err) {
      toast(err.message, true);
    }
  });

  // 室友「過幾秒才回」：在那段時間內每秒重抓一次
  let replyTimer = null;
  function waitReplies(secs) {
    clearInterval(replyTimer);
    let left = secs + 1;
    replyTimer = setInterval(async () => {
      await load();
      if (--left <= 0 && !state.pending_messages) clearInterval(replyTimer);
    }, 1000);
  }

  $('#quick').addEventListener('click', (e) => {
    const b = e.target.closest('[data-q]');
    if (!b) return;
    $('#chat-text').value = b.dataset.q;
    $('#form-chat').requestSubmit();
  });

  $('#scene').addEventListener('change', async (e) => {
    try {
      await api('/api/scene', { scene: e.target.value });
      me = null;
      await load();
      toast(`切到${state.scene.space}`);
    } catch (err) { toast(err.message, true); }
  });

  // ---- 示範控制台 ----
  const sim = async (path, body, msg) => {
    try {
      await api(path, body);
      if (msg) toast(msg);
      await load();
    } catch (err) {
      toast(err.message, true);
    }
  };
  // 數字自己填：冷藏、冷凍、門
  const simForm = $('#form-sim');
  simForm.querySelectorAll('#d-door button').forEach((b) => (b.onclick = () => { simForm.dataset.dirty = '1'; setDoor(b.dataset.v); }));
  simForm.addEventListener('input', () => (simForm.dataset.dirty = '1'));
  simForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    const t = Number($('#d-temp').value), tf = Number($('#d-ftemp').value);
    const mins = simDoor === 'open' ? Number($('#d-mins').value || 0) : 0;
    const body = { temp: t, temp_freezer: tf, door: simDoor, opened_for: Math.round(mins * 60) };
    delete simForm.dataset.dirty;
    await sim('/api/sensor', body, `冷藏 ${t}°C、冷凍 ${tf}°C，門${simDoor === 'open' ? `開了 ${mins} 分鐘` : '關著'}`);
  });
  $('#sim-ok').onclick = async () => {
    delete simForm.dataset.dirty;
    await sim('/api/sensor', { door: 'closed', temp: 4.0, temp_freezer: -18 }, '門關上，冷藏 4°C、冷凍 -18°C');
  };

  // 標籤列印
  $('#print-labels').onclick = () => window.print();
  // 設定
  const sf = $('#form-settings');
  sf.addEventListener('input', () => (sf.dataset.dirty = '1'));
  sf.addEventListener('submit', async (e) => {
    e.preventDefault();
    const body = {
      remind_days: Number($('#s-remind').value),
      door_open_limit: Number($('#s-door').value),
      temp_max: Number($('#s-temp').value),
      freezer_max: Number($('#s-ftemp').value),
    };
    try {
      await api('/api/settings', body);
      delete sf.dataset.dirty;
      toast('設定存好了，提醒會照新的規則跑。');
      await load();
    } catch (err) {
      toast(err.message, true);
    }
  });
  $('#s-default').onclick = async () => {
    try {
      await api('/api/settings', state.rule_defaults);
      delete sf.dataset.dirty;
      toast('改回預設值了。');
      await load();
    } catch (err) { toast(err.message, true); }
  };
  $('#sim-next').onclick = () => {
    const d = Math.round(Number($('#d-days').value));
    if (!(d >= 1 && d <= 365)) return toast('天數填 1 到 365', true);
    sim('/api/sim/day', { days: d }, `往後撥了 ${d} 天`);
  };
  $('#sim-reset-day').onclick = () => sim('/api/sim/day', { reset: true }, '回到今天了');
  $('#sim-reset').onclick = () => sim('/api/reset', {}, '重設好了');

  load();
  // 每 4 秒抓一次：別人在他的手機吃掉、丟掉、登記、講話，這邊也會跟著變
  setInterval(() => { if (!document.hidden) load(true); }, 4000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) load(true); });
})();
