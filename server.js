// CheckinMe Glass: one small server that runs the Telegram bot and serves the Mini App.
const express = require('express');
const crypto = require('crypto');
const path = require('path');
const db = require('./db');

const TOKEN = process.env.CHECKINME_BOT_TOKEN || '';
const WEB_APP_URL = (process.env.WEB_APP_URL || '').replace(/\/$/, '');
const OWNER_ID = Number(process.env.OWNER_ID || 0);
const TZ = process.env.TZ_NAME || 'Asia/Phnom_Penh';
const WORK_START = process.env.WORK_START || '08:00';
const DEV = !!process.env.DEV_USER;
const PORT = Number(process.env.PORT || 3000);

// ---------- time, in the team's time zone ----------
const parts = (d = new Date()) => Object.fromEntries(new Intl.DateTimeFormat('en-CA', {
  timeZone: TZ, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
}).formatToParts(d).map(p => [p.type, p.value]));
const today = () => { const p = parts(); return `${p.year}-${p.month}-${p.day}`; };
const nowTime = () => { const p = parts(); return `${p.hour === '24' ? '00' : p.hour}:${p.minute}`; };
const addDays = (day, n) => { const d = new Date(day + 'T12:00:00Z'); d.setUTCDate(d.getUTCDate() + n); return d.toISOString().slice(0, 10); };
const mins = t => { const [h, m] = (t || '0:0').split(':').map(Number); return h * 60 + m; };
const stamp = () => new Date().toISOString();

// ---------- Telegram ----------
async function tg(method, body) {
  if (!TOKEN) return null;
  try {
    const r = await fetch(`https://api.telegram.org/bot${TOKEN}/${method}`, {
      method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body),
    });
    return await r.json();
  } catch (e) { console.error('telegram', method, e.message); return null; }
}
const tell = (chatId, text) => chatId && tg('sendMessage', { chat_id: chatId, text, parse_mode: 'HTML' });
const esc = s => String(s ?? '').replace(/[&<>]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));

// Mini App sign-in: check that initData really came from Telegram for this bot
function checkInitData(initData) {
  if (!initData || !TOKEN) return null;
  const p = new URLSearchParams(initData);
  const hash = p.get('hash'); if (!hash) return null;
  p.delete('hash');
  const check = [...p.entries()].sort(([a], [b]) => a.localeCompare(b)).map(([k, v]) => `${k}=${v}`).join('\n');
  const secret = crypto.createHmac('sha256', 'WebAppData').update(TOKEN).digest();
  const mine = crypto.createHmac('sha256', secret).update(check).digest('hex');
  if (mine.length !== hash.length || !crypto.timingSafeEqual(Buffer.from(mine), Buffer.from(hash))) return null;
  if (Date.now() / 1000 - Number(p.get('auth_date') || 0) > 86400) return null;   // older than a day
  try { return JSON.parse(p.get('user')); } catch { return null; }
}

function upsertUser(u) {
  const name = [u.first_name, u.last_name].filter(Boolean).join(' ') || u.username || 'Member';
  db.prepare(`INSERT INTO users (id, name, username, photo_url, joined_at) VALUES (?, ?, ?, ?, ?)
    ON CONFLICT(id) DO UPDATE SET name = excluded.name, username = excluded.username, photo_url = COALESCE(excluded.photo_url, users.photo_url)`)
    .run(u.id, name, u.username || null, u.photo_url || null, stamp());
  return db.prepare('SELECT * FROM users WHERE id = ?').get(u.id);
}

// ---------- app ----------
const app = express();
app.use(express.json({ limit: '200kb' }));
app.use(express.static(path.join(__dirname, 'public'), { maxAge: '1h' }));

app.use('/api', (req, res, next) => {
  let u = checkInitData(req.get('x-init-data'));
  if (!u && DEV) u = { id: 1, first_name: 'Demo', last_name: 'User', username: 'demo' };
  if (!u) return res.status(401).json({ error: 'Open CheckinMe from Telegram to sign in.' });
  req.user = upsertUser(u);
  req.isOwner = req.user.id === OWNER_ID || (DEV && !OWNER_ID);
  next();
});
const ok = (res, data) => res.json(data ?? { ok: true });
const bad = (res, msg, code = 400) => res.status(code).json({ error: msg });

// Me and Home
app.get('/api/me', (req, res) => {
  const att = db.prepare('SELECT * FROM attendance WHERE user_id = ? AND day = ?').get(req.user.id, today());
  const pending = db.prepare("SELECT COUNT(*) n FROM requests WHERE status = 'pending' AND (user_id = ? OR ?)").get(req.user.id, req.isOwner ? 1 : 0).n;
  ok(res, { user: req.user, isOwner: req.isOwner, today: today(), now: nowTime(), workStart: WORK_START, attendance: att || null, pending });
});

// Attendance
app.post('/api/attendance', (req, res) => {
  const { action, lat, lng } = req.body || {};
  const day = today(), t = nowTime(), uid = req.user.id;
  const row = db.prepare('SELECT * FROM attendance WHERE user_id = ? AND day = ?').get(uid, day);
  if (action === 'in') {
    if (row?.check_in) return bad(res, `You already checked in at ${row.check_in}.`);
    db.prepare('INSERT INTO attendance (user_id, day, check_in, in_lat, in_lng) VALUES (?, ?, ?, ?, ?)').run(uid, day, t, lat ?? null, lng ?? null);
  } else if (action === 'out') {
    if (!row?.check_in) return bad(res, 'Check in first.');
    if (row.check_out) return bad(res, `You already checked out at ${row.check_out}.`);
    db.prepare('UPDATE attendance SET check_out = ?, out_lat = ?, out_lng = ? WHERE id = ?').run(t, lat ?? null, lng ?? null, row.id);
  } else return bad(res, 'Unknown action.');
  ok(res, db.prepare('SELECT * FROM attendance WHERE user_id = ? AND day = ?').get(uid, day));
});
app.get('/api/attendance', (req, res) => {
  ok(res, db.prepare('SELECT * FROM attendance WHERE user_id = ? ORDER BY day DESC LIMIT 30').all(req.user.id));
});

// Tasks
app.get('/api/tasks', (req, res) => ok(res, db.prepare(`SELECT * FROM tasks WHERE user_id = ? ORDER BY done, COALESCE(due, '9999'), id DESC`).all(req.user.id)));
app.post('/api/tasks', (req, res) => {
  const title = String(req.body?.title || '').trim().slice(0, 200);
  if (!title) return bad(res, 'Give the task a name.');
  db.prepare('INSERT INTO tasks (user_id, title, due, created_at) VALUES (?, ?, ?, ?)').run(req.user.id, title, req.body?.due || null, stamp());
  ok(res);
});
app.patch('/api/tasks/:id', (req, res) => {
  db.prepare('UPDATE tasks SET done = ? WHERE id = ? AND user_id = ?').run(req.body?.done ? 1 : 0, Number(req.params.id), req.user.id);
  ok(res);
});
app.delete('/api/tasks/:id', (req, res) => { db.prepare('DELETE FROM tasks WHERE id = ? AND user_id = ?').run(Number(req.params.id), req.user.id); ok(res); });

// Activity
app.get('/api/activities', (req, res) => ok(res, db.prepare('SELECT * FROM activities WHERE user_id = ? ORDER BY id DESC LIMIT 50').all(req.user.id)));
app.post('/api/activities', (req, res) => {
  const note = String(req.body?.note || '').trim().slice(0, 500);
  if (!note) return bad(res, 'Write what you did.');
  db.prepare('INSERT INTO activities (user_id, note, place, lat, lng, created_at) VALUES (?, ?, ?, ?, ?, ?)')
    .run(req.user.id, note, String(req.body?.place || '').slice(0, 120) || null, req.body?.lat ?? null, req.body?.lng ?? null, stamp());
  ok(res);
});

// Requests: leave, overtime, claim, certificate
const KINDS = { leave: 'Leave', overtime: 'Overtime', claim: 'Claim', certificate: 'Certificate' };
app.get('/api/requests', (req, res) => {
  const kind = req.query.kind;
  const all = req.query.all && req.isOwner;
  const rows = db.prepare(`SELECT r.*, u.name FROM requests r JOIN users u ON u.id = r.user_id
    WHERE (? IS NULL OR r.kind = ?) AND (? OR r.user_id = ?) ORDER BY r.id DESC LIMIT 100`)
    .all(kind || null, kind || null, all ? 1 : 0, req.user.id);
  ok(res, rows);
});
app.post('/api/requests', (req, res) => {
  const b = req.body || {};
  if (!KINDS[b.kind]) return bad(res, 'Unknown request.');
  if (b.kind === 'leave' && (!b.start_day || !b.end_day || b.end_day < b.start_day)) return bad(res, 'Pick a start and end date.');
  if (b.kind === 'overtime' && !(Number(b.hours) > 0)) return bad(res, 'Enter the hours.');
  if (b.kind === 'claim' && !(Number(b.amount) > 0)) return bad(res, 'Enter the amount.');
  const r = db.prepare(`INSERT INTO requests (user_id, kind, type, start_day, end_day, hours, amount, note, created_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)`).run(req.user.id, b.kind, String(b.type || '').slice(0, 60) || null,
    b.start_day || null, b.end_day || b.start_day || null, Number(b.hours) || null, Number(b.amount) || null, String(b.note || '').slice(0, 500) || null, stamp());
  if (OWNER_ID && OWNER_ID !== req.user.id) {
    const what = b.kind === 'leave' ? `${esc(b.type || 'Leave')}, ${b.start_day} to ${b.end_day || b.start_day}`
      : b.kind === 'overtime' ? `${Number(b.hours)} h on ${b.start_day || today()}`
      : b.kind === 'claim' ? `${esc(b.type || 'Claim')}: ${Number(b.amount)}` : esc(b.type || 'Work certificate');
    tg('sendMessage', { chat_id: OWNER_ID, parse_mode: 'HTML', text: `📝 <b>${esc(req.user.name)}</b> asked for ${KINDS[b.kind].toLowerCase()}: ${what}${b.note ? `\n“${esc(b.note)}”` : ''}`,
      reply_markup: { inline_keyboard: [[{ text: 'Approve', callback_data: `ok:${r.lastInsertRowid}` }, { text: 'Reject', callback_data: `no:${r.lastInsertRowid}` }]] } });
  }
  ok(res, { id: Number(r.lastInsertRowid) });
});
function decide(id, approve, by) {
  const r = db.prepare('SELECT r.*, u.name FROM requests r JOIN users u ON u.id = r.user_id WHERE r.id = ?').get(id);
  if (!r || r.status !== 'pending') return r;
  const status = approve ? 'approved' : 'rejected';
  db.prepare('UPDATE requests SET status = ?, decided_by = ? WHERE id = ?').run(status, by, id);
  tell(r.user_id, `${approve ? '✅' : '❌'} Your ${KINDS[r.kind].toLowerCase()} request was ${status}.`);
  return { ...r, status };
}
app.post('/api/requests/:id/decide', (req, res) => {
  if (!req.isOwner) return bad(res, 'Only the owner can approve requests.', 403);
  ok(res, decide(Number(req.params.id), !!req.body?.approve, req.user.id));
});

// Calendar: one month of my attendance and approved leave
app.get('/api/calendar', (req, res) => {
  const month = /^\d{4}-\d{2}$/.test(req.query.month || '') ? req.query.month : today().slice(0, 7);
  const att = db.prepare("SELECT day, check_in, check_out FROM attendance WHERE user_id = ? AND day LIKE ?").all(req.user.id, month + '%');
  const leave = db.prepare("SELECT type, start_day, end_day, status FROM requests WHERE user_id = ? AND kind = 'leave' AND status != 'rejected' AND start_day <= ? AND end_day >= ?")
    .all(req.user.id, month + '-31', month + '-01');
  const tasks = db.prepare("SELECT title, due, done FROM tasks WHERE user_id = ? AND due LIKE ?").all(req.user.id, month + '%');
  ok(res, { month, attendance: att, leave, tasks });
});

// Dashboard
function onLeaveToday(day) {
  return db.prepare("SELECT user_id, type FROM requests WHERE kind = 'leave' AND status = 'approved' AND start_day <= ? AND end_day >= ?").all(day, day);
}
app.get('/api/dashboard', (req, res) => {
  const day = today();
  const members = db.prepare('SELECT COUNT(*) n FROM users').get().n;
  const present = db.prepare('SELECT COUNT(*) n FROM attendance WHERE day = ? AND check_in IS NOT NULL').get(day).n;
  const leaves = onLeaveToday(day);
  const dayOff = leaves.filter(l => /day off/i.test(l.type || '')).length;
  const onLeave = leaves.length - dayOff;
  const absent = Math.max(0, members - present - leaves.length);
  const period = req.query.period === 'month' ? 30 : 7;
  const from = addDays(day, -(period - 1));
  const top = db.prepare(`SELECT u.id, u.name, u.title, u.photo_url, COUNT(a.id) days,
      AVG(CAST(substr(a.check_in,1,2) AS INTEGER) * 60 + CAST(substr(a.check_in,4,2) AS INTEGER)) avg_in
    FROM users u JOIN attendance a ON a.user_id = u.id AND a.day BETWEEN ? AND ? AND a.check_in IS NOT NULL
    GROUP BY u.id ORDER BY days DESC, avg_in ASC LIMIT 10`).all(from, day);
  const mine = db.prepare('SELECT check_in, check_out FROM attendance WHERE user_id = ? AND day >= ? AND check_in IS NOT NULL').all(req.user.id, day.slice(0, 7) + '-01');
  const onTime = mine.filter(a => mins(a.check_in) <= mins(WORK_START)).length;
  const hours = mine.reduce((s, a) => s + (a.check_out ? Math.max(0, mins(a.check_out) - mins(a.check_in)) / 60 : 0), 0);
  ok(res, { members, present, absent, onLeave, dayOff, top, period,
    performance: { days: mine.length, onTime, onTimeRate: mine.length ? Math.round(onTime / mine.length * 100) : 0, hours: Math.round(hours * 10) / 10 } });
});

app.get('/health', (_, res) => res.send('ok'));
app.get('*', (_, res) => res.sendFile(path.join(__dirname, 'public', 'index.html')));

// ---------- the bot: long polling, no webhook to set up ----------
async function poll(offset = 0) {
  if (!TOKEN) return;
  const r = await tg('getUpdates', { offset, timeout: 50, allowed_updates: ['message', 'callback_query'] });
  let next = offset;
  for (const u of r?.result || []) {
    next = u.update_id + 1;
    try {
      if (u.message?.text?.startsWith('/start') || u.message?.text === '/app') {
        await tg('sendMessage', { chat_id: u.message.chat.id, parse_mode: 'HTML',
          text: `👋 Welcome to <b>CheckinMe</b>.\nCheck in, request leave and see your team, all in one place.`,
          reply_markup: WEB_APP_URL ? { inline_keyboard: [[{ text: 'Open CheckinMe', web_app: { url: WEB_APP_URL } }]] } : undefined });
      } else if (u.message?.text === '/id') {
        await tell(u.message.chat.id, `Your Telegram id is <code>${u.message.from.id}</code>`);
      } else if (u.callback_query) {
        const q = u.callback_query, [act, id] = String(q.data || '').split(':');
        if (q.from.id !== OWNER_ID) { await tg('answerCallbackQuery', { callback_query_id: q.id, text: 'Only the owner can decide.' }); continue; }
        const r2 = decide(Number(id), act === 'ok', q.from.id);
        await tg('answerCallbackQuery', { callback_query_id: q.id, text: r2 ? `Marked ${r2.status}` : 'Not found' });
        if (r2) await tg('editMessageReplyMarkup', { chat_id: q.message.chat.id, message_id: q.message.message_id, reply_markup: { inline_keyboard: [[{ text: r2.status === 'approved' ? '✅ Approved' : '❌ Rejected', callback_data: 'done' }]] } });
      }
    } catch (e) { console.error('update', e.message); }
  }
  setTimeout(() => poll(next), r ? 0 : 5000);
}

app.listen(PORT, async () => {
  console.log(`CheckinMe on :${PORT}${DEV ? ' (dev sign-in on)' : ''}`);
  if (TOKEN) {
    await tg('deleteWebhook', {});
    if (WEB_APP_URL) await tg('setChatMenuButton', { menu_button: { type: 'web_app', text: 'CheckinMe', web_app: { url: WEB_APP_URL } } });
    await tg('setMyCommands', { commands: [{ command: 'start', description: 'Open CheckinMe' }, { command: 'id', description: 'Show my Telegram id' }] });
    poll();
  } else console.log('No CHECKINME_BOT_TOKEN: the bot is off, the app runs in the browser only with DEV_USER=1.');
});
