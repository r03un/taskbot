"""Personal task reminder bot for Telegram.

Setup: put your BotFather token in token.txt next to this file, then run:
    pip install -r requirements.txt
    python bot.py
The first person who sends /start becomes the owner. The owner invites the team with a link.
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, unquote
from zoneinfo import ZoneInfo

from aiohttp import ClientConnectorDNSError, ClientError, ClientSession, ClientSSLError, ClientTimeout, web
from telegram import (InlineKeyboardButton as Btn, InlineKeyboardMarkup, MenuButtonDefault,
                      MenuButtonWebApp, Update, WebAppInfo)
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          MessageHandler, filters)

# ---------- Settings you can change ----------
TZ = ZoneInfo("Asia/Phnom_Penh")
# Only for an online server: its address and where to keep tasks. Leave empty on your PC.
PUBLIC_URL = (os.environ.get("PUBLIC_URL")
              or ("https://" + os.environ["RAILWAY_PUBLIC_DOMAIN"]
                  if os.environ.get("RAILWAY_PUBLIC_DOMAIN") else "")).rstrip("/")
APP_NAME = "Sprint Tasks"   # the name under the icon on the home screen
TEAM = "[Product Team]"      # put in front of every sprint task
FLOWS = {                   # the statuses of each kind of sprint task, in order
    "ui": {"notyet": "Not yet", "doing": "In progress", "review": "Review", "feedback": "Feedback",
           "done": "Done", "changed": "Changed with other task", "ended": "Terminated"},
    "dev": {"todo": "To do", "progress": "In progress", "testdev": "Testing development",
            "faildev": "Failed testing development", "donedev": "Done testing development",
            "testuat": "Mobile testing UAT", "failuat": "Failed testing UAT",
            "doneuat": "Done testing UAT", "prod": "Done production"}}
STATUS = {**FLOWS["ui"], **FLOWS["dev"]}
NEXT = {"notyet": "doing", "doing": "review", "review": "done", "feedback": "review",
        "todo": "progress", "progress": "testdev", "testdev": "donedev", "faildev": "testdev",
        "donedev": "testuat", "testuat": "doneuat", "failuat": "testuat", "doneuat": "prod"}
CLOSED = ("done", "changed", "ended", "prod")   # these stop the reminders
SPRINTS, MOST_SPRINTS = 2, 6  # sprints in a normal month, and the most you can add up to
TRANSLATION = {"": "Not needed", "todo": "To do", "done": "Done"}
MAX_FILE = 20 * 1024 * 1024
SESSION_DAYS = 90
ONLINE = bool(os.environ.get("RAILWAY_ENVIRONMENT_NAME") or os.environ.get("RAILWAY_PROJECT_ID"))
SUMMARY_TIME = (8, 30)   # morning summary, 24-hour clock
DEFAULT_TIME = (9, 30)    # used when you give a date but no time
DEADLINE_TIME = (17, 0)  # used when a deadline has no time
# ---------------------------------------------

HERE = Path(__file__).resolve().parent
log = logging.getLogger("taskbot")


def now():
    return datetime.now(TZ).replace(microsecond=0)


# ================= Understanding dates =================
DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
FULL_DAY = "|".join(DAYS)
ANY_DAY = FULL_DAY + "|mon|tues|tue|wed|thurs|thur|thu|fri|sat|sun"
MONTH = (r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|"
         r"aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")


def day_index(word):
    return next(i for i, d in enumerate(DAYS) if d.startswith(word.lower()[:3]))


def next_repeat(rule, after, hour, minute):
    """First time after `after` that matches rule: daily, weekdays or 0-6."""
    d = after.replace(hour=hour, minute=minute, second=0)
    while True:
        ok = (rule == "daily" or (rule == "weekdays" and d.weekday() < 5)
              or rule == str(d.weekday()))
        if ok and d > after:
            return d
        d += timedelta(days=1)


def parse(text, base, default=DEFAULT_TIME):
    """Return (title, due or None, repeat or None)."""
    rest = " ".join(text.split())
    original = rest

    def take(pattern):
        nonlocal rest
        m = re.search(r"(?<![\w#/])(?:" + pattern + r")(?![\w/])", rest, re.I)
        if m:
            rest = rest[:m.start()] + " " + rest[m.end():]
        return m

    date = repeat = clock = None

    m = take(r"in (\d{1,4}|an?) ?(minutes?|mins?|hours?|hrs?|days?|weeks?)")
    if m:
        n = 1 if m[1].lower() in ("a", "an") else int(m[1])
        unit = m[2].lower()
        if unit.startswith(("min", "h")):
            due = base + (timedelta(minutes=n) if unit[0] == "m" else timedelta(hours=n))
            return clean(rest, original), due, None
        date = (base + timedelta(days=n * (7 if unit[0] == "w" else 1))).date()

    # Clock time
    m = take(r"(?:at |by )?(1[0-2]|0?[1-9])(?:[:.]([0-5]\d))? ?(am|pm)")
    if m:
        clock = (int(m[1]) % 12 + (12 if m[3].lower() == "pm" else 0), int(m[2] or 0))
    else:
        m = take(r"(?:at |by )?([01]?\d|2[0-3]):([0-5]\d)")
        if m:
            clock = (int(m[1]), int(m[2]))
        elif take(r"(?:at |by )noon"):
            clock = (12, 0)

    # Repeats
    m = take(r"every ?(day|weekday|" + ANY_DAY + r")|(daily)")
    if m:
        word = (m[1] or "day").lower()
        repeat = {"day": "daily", "weekday": "weekdays"}.get(word) or str(day_index(word))
        h, mi = clock or default
        return clean(rest, original), next_repeat(repeat, base, h, mi), repeat

    # Dates
    if date is None:
        if take(r"tonight"):
            date, clock = base.date(), clock or (20, 0)
        elif take(r"(?:by )?today"):
            date = base.date()
        elif take(r"(?:by )?(?:tomorrow|tmr|tmrw)"):
            date = base.date() + timedelta(days=1)
    if date is None:
        year = month = day = None
        if m := take(r"(?:on |by )?(20\d\d)-(\d\d?)-(\d\d?)"):
            year, month, day = int(m[1]), int(m[2]), int(m[3])
        elif m := take(r"(?:on |by )?(\d\d?)/(\d\d?)/(20\d\d)"):
            year, month, day = int(m[3]), int(m[2]), int(m[1])
        elif m := take(r"(?:on |by )(\d\d?)/(\d\d?)"):
            month, day = int(m[2]), int(m[1])
        elif m := take(r"(?:on |by )?(\d\d?)(?:st|nd|rd|th)? " + MONTH + r"(?: (20\d\d))?"):
            day, month = int(m[1]), MONTHS.index(m[2].lower()[:3]) + 1
            year = int(m[3]) if m[3] else None
        elif m := take(r"(?:on |by )?" + MONTH + r" (\d\d?)(?:st|nd|rd|th)?(?:,? (20\d\d))?"):
            month, day = MONTHS.index(m[1].lower()[:3]) + 1, int(m[2])
            year = int(m[3]) if m[3] else None
        if day:
            try:
                date = datetime(year or base.year, month, day).date()
                if not year and date < base.date():
                    date = datetime(base.year + 1, month, day).date()
            except ValueError:
                return original, None, None   # e.g. 31 Feb: ask instead of guessing
    if date is None:
        m = take(r"(?:on |by |next |this )(" + ANY_DAY + r")|(" + FULL_DAY + r")")
        if m:
            ahead = (day_index(m[1] or m[2]) - base.weekday()) % 7 or 7
            date = base.date() + timedelta(days=ahead)

    if date is None and clock is None:
        return original, None, None
    h, mi = clock or default
    if date is None:             # only a time: today, or tomorrow if already past
        due = base.replace(hour=h, minute=mi, second=0)
        if due <= base:
            due += timedelta(days=1)
    else:
        due = datetime(date.year, date.month, date.day, h, mi, tzinfo=TZ)
    return clean(rest, original), due, None


def clean(rest, original):
    return " ".join(rest.split()).strip(" ,-") or original


# ================= Storage =================
class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS task(
                id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
                due INTEGER, remind_at INTEGER, repeat TEXT,
                hour INTEGER, minute INTEGER, done_at INTEGER);
            CREATE TABLE IF NOT EXISTS setting(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS history(task_id INTEGER, day TEXT, PRIMARY KEY(task_id, day));
            CREATE TABLE IF NOT EXISTS member(id INTEGER PRIMARY KEY, name TEXT, role TEXT);
            CREATE TABLE IF NOT EXISTS session(hash TEXT PRIMARY KEY, user INTEGER, created INTEGER);
            CREATE TABLE IF NOT EXISTS file(id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER,
                name TEXT, size INTEGER, telegram_id TEXT);""")
        # Upgrade a database made by an older version (existing tasks are kept)
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(task)")}
        for col, kind in [("description", "TEXT"), ("deadline", "INTEGER"),
                          ("deadline_sent", "INTEGER"), ("start", "TEXT"), ("sprint", "TEXT"), ("status", "TEXT"),
                          ("prev_status", "TEXT"), ("assignee", "TEXT"), ("rule", "TEXT"),
                          ("kind", "TEXT"), ("link", "TEXT"), ("begins", "TEXT"), ("translation", "TEXT"),
                          ("swap_id", "INTEGER"), ("creator", "INTEGER"), ("assignee_id", "INTEGER")]:
            if col not in have:
                self.run(f"ALTER TABLE task ADD COLUMN {col} {kind}")
        for r in self.run("SELECT id, due FROM task WHERE repeat IS NOT NULL AND start IS NULL").fetchall():
            self.run("UPDATE task SET start=? WHERE id=?", day_of(r["due"]), r["id"])

    def run(self, sql, *args):
        with self.db:
            return self.db.execute(sql, args)

    def get(self, key):
        r = self.run("SELECT value FROM setting WHERE key=?", key).fetchone()
        return r["value"] if r else None

    def set(self, key, value):
        self.run("INSERT OR REPLACE INTO setting VALUES(?,?)", key, str(value))

    def member(self, uid):
        """The team member with this Telegram id, or None."""
        if str(uid) == self.get("owner"):
            self.run("INSERT OR IGNORE INTO member VALUES(?,?,?)", int(uid), "Owner", "owner")
        return self.run("SELECT * FROM member WHERE id=?", int(uid)).fetchone()

    def members(self):
        if self.get("owner"):
            self.member(self.get("owner"))
        return self.run("SELECT * FROM member ORDER BY role DESC, name").fetchall()

    def add_member(self, uid, name, role="member"):
        name = shorten(" ".join((name or "").split()), 60) or "Member"
        self.run("INSERT INTO member VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name", int(uid), name, role)
        # tasks given to this name before the person joined now belong to them
        self.run("UPDATE task SET assignee_id=? WHERE assignee_id IS NULL AND assignee=?", int(uid), name)
        self.run("UPDATE task SET assignee=? WHERE assignee_id=?", name, int(uid))

    def remove_member(self, uid):
        self.run("DELETE FROM session WHERE user=?", uid)
        self.run("UPDATE task SET assignee_id=NULL WHERE assignee_id=?", uid)
        self.run("DELETE FROM member WHERE id=? AND role!='owner'", uid)

    def creator(self, t):
        return t["creator"] or int(self.get("owner") or 0)

    def sees(self, uid, t):
        """Sprint tasks are shared with the team. Routines are private."""
        return bool(t) and (bool(t["sprint"]) or self.creator(t) == int(uid))

    def person(self, t):
        """Who gets the reminders: the responsible person, else whoever made the task."""
        uid = t["assignee_id"] or self.creator(t)
        return uid if self.member(uid) else int(self.get("owner") or 0)

    def may_delete(self, uid, t):
        return self.creator(t) == int(uid) or str(uid) == self.get("owner")

    def sign_in(self, uid):
        token = secrets.token_urlsafe(32)
        self.run("INSERT INTO session VALUES(?,?,?)", hashed(token), int(uid), int(time.time()))
        return token

    def session(self, token):
        r = self.run("SELECT user FROM session WHERE hash=? AND created>?", hashed(token),
                     int(time.time()) - SESSION_DAYS * 86400).fetchone()
        return r["user"] if r else None

    def add(self, title, due=None, repeat=None, description=None, deadline=None, creator=None):
        ts = stamp(due)
        cur = self.run(
            "INSERT INTO task(title,due,remind_at,repeat,hour,minute,start,description,deadline,creator) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)", shorten(title, 300), ts, ts, repeat,
            due.hour if due else None, due.minute if due else None,
            due.date().isoformat() if repeat else None,
            shorten(description, 1500) if description else None, stamp(deadline), creator)
        return self.task(cur.lastrowid)

    def task(self, tid):
        return self.run("SELECT * FROM task WHERE id=? AND done_at IS NULL", tid).fetchone()

    def open(self, before=None, user=None):
        limit = stamp(before) or 1 << 60
        rows = self.run(
            "SELECT * FROM task WHERE done_at IS NULL AND (? OR due<? OR deadline<?) "
            "ORDER BY COALESCE(due,deadline) IS NULL, COALESCE(due,deadline), id",
            before is None, limit, limit).fetchall()
        return [t for t in rows if user is None or self.person(t) == int(user)]

    def schedule(self, t, when):
        """Move a one-off task, or snooze this round of a repeating one."""
        ts = stamp(when)
        if t["repeat"]:
            self.run("UPDATE task SET remind_at=? WHERE id=?", ts, t["id"])
        else:
            self.run("UPDATE task SET due=?, remind_at=? WHERE id=?", ts, ts, t["id"])

    def set_repeat(self, t, due, repeat):
        start = t["start"] if t["repeat"] else due.date().isoformat()
        self.run("UPDATE task SET repeat=?, due=?, remind_at=?, hour=?, minute=?, start=? WHERE id=?",
                 repeat, stamp(due), stamp(due), due.hour, due.minute, start, t["id"])

    def set_deadline(self, t, deadline):
        self.run("UPDATE task SET deadline=?, deadline_sent=NULL WHERE id=?",
                 stamp(deadline), t["id"])
        t = self.any(t["id"])
        if t["rule"] in ("before", "sameday"):
            shift = timedelta(days=t["rule"] == "sameday")
            due = day_before(deadline + shift, t["hour"], t["minute"]) if deadline else None
            self.run("UPDATE task SET due=?, remind_at=? WHERE id=?", stamp(due), stamp(due), t["id"])
        if t["repeat"]:          # reminders may start or stop because of the new deadline
            nxt = upcoming(t, now())
            self.run("UPDATE task SET remind_at=? WHERE id=?", stamp(nxt), t["id"])

    def any(self, tid):
        """A task whether it is open or finished."""
        return self.run("SELECT * FROM task WHERE id=?", tid).fetchone()

    def set_status(self, t, status):
        done = stamp(now()) if status in CLOSED else None
        if status == t["status"]:
            return
        self.run("UPDATE task SET status=?, prev_status=?, done_at=? WHERE id=?",
                 status, t["status"], done, t["id"])

    def close(self, t):
        if t["sprint"]:
            return self.set_status(t, "prod" if t["kind"] == "dev" else "done")
        self.run("UPDATE task SET done_at=? WHERE id=?", stamp(now()), t["id"])

    def complete(self, t):
        """Finish a task, or today's round of a repeating one (returns the next time)."""
        nxt = None
        if t["repeat"]:
            self.run("INSERT OR IGNORE INTO history VALUES(?,?)", t["id"], day_of(t["due"]))
            nxt = upcoming(t, max(now(), local(t["due"])))
        if nxt:
            self.run("UPDATE task SET due=?, remind_at=? WHERE id=?", stamp(nxt), stamp(nxt), t["id"])
        else:
            self.close(t)
        return nxt

    def history(self, tid):
        return {r["day"] for r in self.run("SELECT day FROM history WHERE task_id=?", tid)}

    def undo(self, tid):
        """Take back the last 'done' of a task."""
        t = self.run("SELECT * FROM task WHERE id=?", tid).fetchone()
        if not t:
            return
        if t["done_at"] and t["sprint"]:
            self.set_status(t, t["prev_status"] or next(iter(FLOWS[t["kind"]])))
        elif t["done_at"]:
            self.run("UPDATE task SET done_at=NULL WHERE id=?", tid)
            if t["repeat"]:
                self.run("DELETE FROM history WHERE task_id=? AND day=?", tid, day_of(t["due"]))
        elif t["repeat"] and (days := self.history(tid)):
            last = max(days)
            due = datetime.combine(date.fromisoformat(last), datetime.min.time(), TZ).replace(
                hour=t["hour"], minute=t["minute"])
            nxt = due if due > now() else upcoming(t, now())
            self.run("DELETE FROM history WHERE task_id=? AND day=?", tid, last)
            self.run("UPDATE task SET due=?, remind_at=? WHERE id=?", stamp(due), stamp(nxt), tid)

    def delete(self, tid):
        self.run("DELETE FROM task WHERE id=?", tid)
        self.run("DELETE FROM history WHERE task_id=?", tid)
        self.run("DELETE FROM file WHERE task_id=?", tid)

    def files(self, tid):
        return self.run("SELECT * FROM file WHERE task_id=? ORDER BY id", tid).fetchall()

    def add_file(self, name, size, telegram_id, tid=None):
        return self.run("INSERT INTO file(task_id,name,size,telegram_id) VALUES(?,?,?,?)",
                        tid, shorten(name or "File", 120), size or 0, telegram_id).lastrowid


def hashed(token):
    return hashlib.sha256(token.encode()).hexdigest()


def day_before(deadline, hour, minute):
    """Reminder the day before a deadline, or None when that moment is already gone."""
    due = at_time(deadline - timedelta(days=1), (hour or 0, minute or 0))
    return due if due > now() else None


def sprint_name(sprint):
    year, month, number = sprint.split("-")
    return f"Sprint {number}, {date(int(year), int(month), 1).strftime('%B %Y')}"


def default_sprint():
    return (now() + timedelta(days=7)).strftime("%Y-%m-1")


def day_of(ts):
    return local(ts).date().isoformat()


def stamp(d):
    return int(d.timestamp()) if d else None


def local(ts):
    return datetime.fromtimestamp(ts, TZ)


def is_day(rule, d):
    """Does a repeating rule fall on this date?"""
    return rule == "daily" or (rule == "weekdays" and d.weekday() < 5) or rule == str(d.weekday())


def current_round(t):
    """Time of the latest round that has started; earlier unfinished ones count as missed."""
    d = min(now(), local(t["deadline"])) if t["deadline"] else now()
    at = d.replace(hour=t["hour"], minute=t["minute"], second=0)
    while at > d or not is_day(t["repeat"], at):
        at -= timedelta(days=1)
    return max(at, local(t["due"]))


def upcoming(t, after):
    """Next reminder of a repeating task, or None once it would be past the deadline."""
    nxt = next_repeat(t["repeat"], after, t["hour"], t["minute"])
    return None if t["deadline"] and stamp(nxt) > t["deadline"] else nxt


# ================= Text and buttons =================
def shorten(text, size):
    return text if len(text) <= size else text[:size - 1] + "…"


def nice(d):
    days = (d.date() - now().date()).days
    day = {0: "Today", 1: "Tomorrow", -1: "Yesterday"}.get(days) or d.strftime("%a %d %b")
    if d.year != now().year and abs(days) > 1:
        day += d.strftime(" %Y")
    return f"{day}, {d.strftime('%I:%M %p').lstrip('0')}"


def repeat_text(rule):
    if not rule:
        return ""
    names = {"daily": "every day", "weekdays": "every weekday"}
    return " 🔁 " + (names.get(rule) or "every " + DAYS[int(rule)].title())


def deadline_text(ts):
    d = local(ts)
    days = (d.date() - now().date()).days
    if d < now():
        left = "overdue"
    elif days == 0:
        left = "today"
    else:
        left = f"{days} day{'s' if days > 1 else ''} left"
    return f"⏳ Deadline: {nice(d)} ({left})"


def card(t, icon="📝"):
    """Full details of one task."""
    out = [f"{icon} {t['title']}"]
    if t["description"]:
        out.append(f"💬 {t['description']}")
    if t["sprint"]:
        out.append(f"🏃 {sprint_name(t['sprint'])}\n📍 {STATUS[t['status']]}")
        if t["assignee"]:
            out.append(f"👤 {t['assignee']}")
        if t["link"]:
            out.append(f"🎨 {t['link']}")
        if t["translation"]:
            out.append(f"🌐 Translation: {TRANSLATION[t['translation']]}")
    if t["deadline"]:
        out.append(deadline_text(t["deadline"]))
    if t["remind_at"]:
        out.append(f"⏰ Reminder: {nice(local(t['remind_at']))}{repeat_text(t['repeat'])}")
    out.append(f"(task {t['id']})")
    return "\n".join(out)


def line(t):
    """Short version for lists."""
    end = t["due"] if t["repeat"] or not t["deadline"] else t["deadline"]
    late = any(x and local(x) < now() for x in (end, t["deadline"]))
    out = f"{'🔴 ' if late else ''}{t['id']}. {shorten(t['title'], 80)}"
    if t["due"]:
        out += f"\n     ⏰ {nice(local(t['due']))}{repeat_text(t['repeat'])}"
    if t["deadline"]:
        out += f"\n     {deadline_text(t['deadline'])}"
    if t["sprint"]:
        out += f"\n     📍 {STATUS[t['status']]}" + (f", {t['assignee']}" if t["assignee"] else "")
    return out


def keyboard(t, kind):
    i = t["id"]
    done = Btn("✅ Done today" if t["repeat"] == "daily" or t["repeat"] == "weekdays" else "✅ Done",
               callback_data=f"done:{i}:{t['due'] or 0}")
    if t["sprint"] and t["status"] in NEXT:     # sprint tasks move one step instead of finishing
        done = Btn("➡️ " + STATUS[NEXT[t["status"]]], callback_data=f"status:{i}:{NEXT[t['status']]}")
    finish_all = [Btn("🏁 Finish completely", callback_data=f"close:{i}")] if t["repeat"] else []
    if kind == "remind":
        link = [Btn("Open task", web_app=WebAppInfo(f"{PUBLIC_URL}/?task={i}"))] if PUBLIC_URL else []
        later = [Btn("⏰ 1 hour", callback_data=f"hour:{i}"),
                 Btn("📅 Tomorrow", callback_data=f"tomorrow:{i}")]
        rows = [[done], later, link] if t["sprint"] else [[done, *later], finish_all, link]
    elif kind == "when":
        rows = [[Btn("1 hour", callback_data=f"hour:{i}"),
                 Btn(f"Tomorrow {DEFAULT_TEXT}", callback_data=f"tomorrow:{i}")],
                [Btn(f"Monday {DEFAULT_TEXT}", callback_data=f"monday:{i}"),
                 Btn("No reminder", callback_data=f"keep:{i}")],
                [Btn("🗑 Delete", callback_data=f"delete:{i}")]]
    else:
        rows = [[done, Btn("🗑 Delete", callback_data=f"delete:{i}")], finish_all]
    return InlineKeyboardMarkup([r for r in rows if r])


def clock_text(hm):
    return f"{hm[0] % 12 or 12}:{hm[1]:02d} {'PM' if hm[0] >= 12 else 'AM'}"


DEFAULT_TEXT = clock_text(DEFAULT_TIME)

HELP = """Tap the Tasks button next to the message box to open the app.

You can also work right here in the chat. Send /new and I'll ask you for the task, description, deadline and reminder.

Or type it all in one message:

Check client certificate every weekday 9:30am
Deadline: 15 Jan 5pm
Look for expired or missing files

You can also forward any message to me to save it as a task.

To change a task, reply to my message with:
• Friday 2pm  (new reminder)
• Deadline 20 Jan 5pm
• Note: your new description

/new  add a task step by step
/today  due today and overdue
/list  all open tasks
/view 3  full details of task 3
/done 3  finish task 3
/delete 3  remove task 3"""

MENU = [("new", "Add a task step by step"), ("today", "Due today and overdue"),
        ("list", "All open tasks"), ("cancel", "Stop adding a task"), ("help", "How to use me")]


# ================= Reading a message =================
def only_date(text, default):
    """Parse text that should contain nothing but a date/time."""
    title, due, repeat = parse(text, now(), default)
    if due and title == " ".join(text.split()):
        return due, repeat
    return None, None


def read_quick(text):
    """Split a typed message into title, due, repeat, description, deadline.
    Raises ValueError with a message for the user when the deadline is unclear."""
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    first, deadline_raw, notes = lines[0], None, []
    m = re.search(r"\s[,-]?\s*deadline\s*:?\s+(.+)$", first, re.I)
    if m and only_date(m[1], DEADLINE_TIME)[0]:
        first, deadline_raw = first[:m.start()].strip(), m[1]
    for x in lines[1:]:
        m = re.match(r"deadline\s*[: ]\s*(.+)$", x, re.I)
        if m:
            deadline_raw = m[1]
        else:
            notes.append(re.sub(r"^(?:note|description)\s*:\s*", "", x, flags=re.I))
    deadline = None
    if deadline_raw:
        deadline, rep = only_date(deadline_raw, DEADLINE_TIME)
        if not deadline or rep:
            raise ValueError("I couldn't read that deadline, so nothing was saved. "
                             "Try: Deadline: 15 Jan 5pm")
        if deadline <= now():
            raise ValueError("That deadline has already passed, so nothing was saved.")
    title, due, repeat = parse(first, now())
    if due and deadline and due > deadline:
        raise ValueError(f"The first reminder ({nice(due)}) is after the deadline "
                         f"({nice(deadline)}), so nothing was saved.")
    return title, due, repeat, "\n".join(notes) or None, deadline


# ================= Step-by-step form (/new) =================
def ask(draft):
    """Question text and buttons for the current step."""
    step = draft["step"]
    b = lambda text, value: Btn(text, callback_data=f"w:{step}:{value}")
    if step == "title":
        return "1/4  What is the task?", None
    if step == "note":
        return "2/4  Add a description, or skip.", InlineKeyboardMarkup([[b("Skip", "skip")]])
    if step == "deadline":
        at = clock_text(DEADLINE_TIME)
        rows = [[b(f"Today {at}", "0"), b(f"Tomorrow {at}", "1")],
                [b(f"Friday {at}", "fri"), b("No deadline", "skip")]]
        return ("3/4  What is the deadline?\nTap one, or type it, e.g. 15 Jan 5pm",
                InlineKeyboardMarkup(rows))
    rows = [[b(f"Every weekday {DEFAULT_TEXT}", "weekdays")], [b(f"Every day {DEFAULT_TEXT}", "daily")]]
    if draft["deadline"]:
        rows += [[b("1 day before", "day"), b("1 hour before", "hour")],
                 [b("Only at the deadline", "skip")]]
    else:
        rows += [[b(f"Tomorrow {DEFAULT_TEXT}", "tomorrow"), b("No reminder", "skip")]]
    return ("4/4  When should I remind you?\nTap one, or type it, e.g. every Monday 2pm",
            InlineKeyboardMarkup(rows))


def get_draft(ctx, user):
    d = ctx.application.bot_data.setdefault("drafts", {}).get(user)
    return d if d and now() - d["at"] < timedelta(minutes=30) else None


async def advance(ctx, draft, send, **values):
    draft.update(values, at=now())
    steps = ["title", "note", "deadline", "remind"]
    if draft["step"] == "remind":
        ctx.application.bot_data["drafts"].pop(draft["user"], None)
        t = store(ctx).add(draft["title"], draft["due"], draft["repeat"], draft["note"], draft["deadline"],
                           draft["user"])
        await send("Saved!\n\n" + card(t), reply_markup=keyboard(t, "saved"))
        return
    draft["step"] = steps[steps.index(draft["step"]) + 1]
    text, buttons = ask(draft)
    await send(text, reply_markup=buttons)


async def form_text(ctx, draft, text, send):
    """The person typed an answer."""
    step = draft["step"]
    if not text:
        await send("Please answer with text, or send /cancel to stop.")
    elif step == "title":
        await advance(ctx, draft, send, title=" ".join(text.split()))
    elif step == "note":
        await advance(ctx, draft, send, note=text)
    elif step == "deadline":
        when, repeat = only_date(text, DEADLINE_TIME)
        if not when or repeat or when <= now():
            await send("I need a future date, e.g. 15 Jan 5pm or Friday. Or send /cancel to stop.")
        else:
            await advance(ctx, draft, send, deadline=when)
    else:
        when, repeat = only_date(text, DEFAULT_TIME)
        await form_reminder(ctx, draft, when, repeat, send)


async def form_reminder(ctx, draft, when, repeat, send):
    if not when or when <= now():
        await send("I need a future time, e.g. tomorrow 9:30am or every weekday 9:30am. "
                   "Or send /cancel to stop.")
    elif draft["deadline"] and when > draft["deadline"]:
        await send(f"That reminder is after your deadline ({nice(draft['deadline'])}). "
                   "Please choose an earlier one.")
    else:
        await advance(ctx, draft, send, due=when, repeat=repeat)


async def form_button(ctx, q, step, value, user):
    draft = get_draft(ctx, user)
    if not draft or draft["step"] != step:
        await q.answer("This form is closed. Send /new to start again.")
        return
    await q.answer()

    async def send(text, **kw):
        await ctx.bot.send_message(q.message.chat.id, text, **kw)
    base = now()
    if step == "note":
        await advance(ctx, draft, send)
    elif step == "deadline":
        if value == "skip":
            await advance(ctx, draft, send)
            return
        days = (4 - base.weekday()) % 7 if value == "fri" else int(value)
        when = at_time(base, DEADLINE_TIME) + timedelta(days=days)
        if value == "fri" and when <= base:
            when += timedelta(days=7)
        if when <= base:
            await send("That time has already passed today. Please choose another.")
        else:
            await advance(ctx, draft, send, deadline=when)
    elif value == "skip":
        await advance(ctx, draft, send)
    elif value in ("weekdays", "daily"):
        await form_reminder(ctx, draft, next_repeat(value, base, *DEFAULT_TIME), value, send)
    elif value == "tomorrow":
        await form_reminder(ctx, draft, at_time(base, DEFAULT_TIME) + timedelta(days=1), None, send)
    else:
        gap = timedelta(days=1) if value == "day" else timedelta(hours=1)
        await form_reminder(ctx, draft, draft["deadline"] - gap, None, send)


def at_time(d, hm):
    return d.replace(hour=hm[0], minute=hm[1], second=0)


# ================= Handlers =================
def store(ctx):
    return ctx.application.bot_data["store"]


async def start(update, ctx):
    """/start alone, from an invite link (join_...) or from the app's sign-in button (login_...)."""
    s, chat, reply = store(ctx), update.effective_chat, update.message.reply_text
    user = getattr(update, "effective_user", None)
    name = user.full_name if user else ""
    code = (ctx.args or [""])[0]
    if s.get("owner") is None:
        s.set("owner", chat.id)
        s.add_member(chat.id, name, "owner")
        await show_button(ctx.application)
    member = s.member(chat.id)
    if not member and code.startswith("join_") and s.get("invite") and secrets.compare_digest(code[5:].encode(), s.get("invite").encode()):
        s.add_member(chat.id, name)
        await show_button(ctx.application, chat.id)
        rows = [[Btn("Open the app", url=PUBLIC_URL)]] if PUBLIC_URL else []
        await reply(f"👋 Welcome to the team, {s.member(chat.id)['name']}!\n\n"
                    "I'll remind you here about tasks you're responsible for.\n"
                    "Tap Tasks next to the message box, or open the app and add it to your home screen.",
                    reply_markup=InlineKeyboardMarkup(rows))
        await tell(ctx.bot, s, int(s.get("owner")), f"👥 {s.member(chat.id)['name']} joined the team.")
        return
    if not member:
        await reply("This is a private team app. Ask your team's owner for an invite link.")
        return
    if name and name != member["name"]:
        s.add_member(chat.id, name)
    if code.startswith("login_"):
        ask_in = ctx.application.bot_data.get("logins", {}).get(code[6:])
        if not ask_in or ask_in["until"] < time.time() or ask_in["user"]:
            await reply("That sign-in has expired. Go back to the app and try again.")
            return
        await reply(f"Sign in to the app?\n\nThe app should be showing the number {ask_in['number']}.\n"
                    "If it isn't, or you didn't ask to sign in, tap No.",
                    reply_markup=InlineKeyboardMarkup([[Btn("Yes, sign me in", callback_data=f"login:{code[6:]}"),
                                                        Btn("No", callback_data="login:")]]))
        return
    await show_button(ctx.application, chat.id)
    await reply("👋 Ready!\n\n" + HELP)


async def tell(bot, s, uid, text, **more):
    """Message one person. Someone who blocked the bot must not hold up everyone else."""
    try:
        await bot.send_message(uid, text, **more)
    except (Forbidden, BadRequest) as e:
        log.warning("Could not message %s: %s", uid, e)


def members_only(fn):
    async def wrapped(update, ctx):
        if store(ctx).member(update.effective_chat.id):
            await fn(update, ctx)
    return wrapped


@members_only
async def help_cmd(update, ctx):
    await update.message.reply_text(HELP)


@members_only
async def new_cmd(update, ctx):
    me = update.effective_chat.id
    draft = dict(user=me, step="title", at=now(), title=None, note=None, deadline=None, due=None, repeat=None)
    ctx.application.bot_data.setdefault("drafts", {})[me] = draft
    await update.message.reply_text(ask(draft)[0])


@members_only
async def cancel_cmd(update, ctx):
    had = get_draft(ctx, update.effective_chat.id)
    ctx.application.bot_data.get("drafts", {}).pop(update.effective_chat.id, None)
    await update.message.reply_text("Cancelled. Nothing was saved." if had else "Nothing to cancel.")


async def send_list(send, tasks, heading, empty):
    if not tasks:
        return await send(empty)
    shown = tasks[:20]
    text = heading + "\n\n" + "\n".join(line(t) for t in shown)
    if len(tasks) > 20:
        text += f"\n\n…and {len(tasks) - 20} more"
    buttons = [Btn(f"✅ {t['id']}", callback_data=f"done:{t['id']}:{t['due'] or 0}")
               for t in shown if not t["sprint"]]
    rows = [buttons[i:i + 5] for i in range(0, len(buttons), 5)]
    await send(text, reply_markup=InlineKeyboardMarkup(rows))


def end_of_today():
    return at_time(now(), (0, 0)) + timedelta(days=1)


@members_only
async def today_cmd(update, ctx):
    await send_list(update.message.reply_text, store(ctx).open(end_of_today(), update.effective_chat.id),
                    "📌 Today", "Nothing due today 🎉")


@members_only
async def list_cmd(update, ctx):
    await send_list(update.message.reply_text, store(ctx).open(None, update.effective_chat.id),
                    "📋 Open tasks", "No open tasks 🎉")


async def numbered(update, ctx):
    arg = ctx.args[0] if ctx.args else ""
    t = store(ctx).task(int(arg)) if re.fullmatch(r"[0-9]{1,9}", arg) else None
    if not store(ctx).sees(update.effective_chat.id, t):
        t = None
    if not t:
        await update.message.reply_text("I can't find that task. See the numbers in /list.")
    return t


@members_only
async def view_cmd(update, ctx):
    if t := await numbered(update, ctx):
        await update.message.reply_text(card(t), reply_markup=keyboard(t, "saved"))


@members_only
async def done_cmd(update, ctx):
    if t := await numbered(update, ctx):
        await update.message.reply_text(finish(store(ctx), t))


@members_only
async def delete_cmd(update, ctx):
    if t := await numbered(update, ctx):
        allowed = store(ctx).may_delete(update.effective_chat.id, t)
        await update.message.reply_text(remove(store(ctx), t) if allowed else NOT_YOURS)


def finish(s, t):
    nxt = s.complete(t)
    if t["sprint"]:
        return f"✅ Done: {t['title']}"
    return f"✅ Done: {t['title']}" + (f"\nNext: {nice(nxt)}" if nxt else "")


NOT_YOURS = "Only the person who made this task or the team owner can delete it."


def remove(s, t):
    s.delete(t["id"])
    return f"🗑 Deleted: {t['title']}"


async def change(s, t, text, send):
    """Reply to a bot message: new note, deadline or reminder time."""
    if m := re.match(r"(?:note|description)\s*:\s*(.+)$", text, re.I | re.S):
        s.run("UPDATE task SET description=? WHERE id=?", shorten(m[1].strip(), 1500), t["id"])
    elif m := re.match(r"deadline\s*[: ]\s*(.+)$", text, re.I):
        when, repeat = only_date(m[1], DEADLINE_TIME)
        if not when or repeat or when <= now():
            return await send('I need a future date, e.g. "Deadline 20 Jan 5pm".')
        s.set_deadline(t, when)
    else:
        when, repeat = only_date(text, DEFAULT_TIME)
        if not when or when <= now():
            return await send('To change this task, reply with a future time like "Friday 2pm", '
                              '"Deadline 20 Jan 5pm" or "Note: ...".')
        if repeat and t["deadline"] and stamp(when) > t["deadline"]:
            return await send("That is after the deadline. Change the deadline first.")
        s.set_repeat(t, when, repeat) if repeat else s.schedule(t, when)
    t = s.task(t["id"])
    await send("Updated!\n\n" + card(t), reply_markup=keyboard(t, "saved"))


@members_only
async def message(update, ctx):
    s, msg = store(ctx), update.message
    text = (msg.text or msg.caption or "").strip()
    me = update.effective_chat.id
    if draft := get_draft(ctx, me):
        await form_text(ctx, draft, text, msg.reply_text)
        return

    replied = msg.reply_to_message
    if replied and replied.from_user and replied.from_user.id == ctx.bot.id and not msg.forward_origin:
        m = re.search(r"\(task (\d+)\)$", replied.text or "", re.M)
        t = s.task(int(m[1])) if m else None
        t = t if s.sees(me, t) else None
        sent = msg.document or (msg.photo[-1] if msg.photo else None) or msg.video
        if t and sent:
            s.add_file(getattr(sent, "file_name", None) or "Photo", sent.file_size, sent.file_id, t["id"])
            await msg.reply_text(f"📎 Attached to {t['title']}")
            return
        if t:
            await change(s, t, text, msg.reply_text)
            return

    if msg.forward_origin:       # dates in someone else's message may be old, so ask
        flat = " ".join(text.split()) or "Forwarded message"
        t = s.add(shorten(flat, 80), description=text if len(flat) > 80 else None, creator=me)
    elif text:
        try:
            title, due, repeat, note, deadline = read_quick(text)
        except ValueError as e:
            await msg.reply_text(str(e))
            return
        if due and due <= now():
            due = None
            await msg.reply_text("That reminder time has already passed.")
        t = s.add(title, due, repeat, note, deadline, me)
    else:
        await msg.reply_text("Please send the task as text.")
        return
    if t["due"]:
        await msg.reply_text(card(t), reply_markup=keyboard(t, "saved"))
    else:
        extra = "I'll alert you at the deadline. Remind you earlier too?" if t["deadline"] \
            else "When should I remind you?"
        await msg.reply_text(card(t) + "\n\n" + extra, reply_markup=keyboard(t, "when"))


@members_only
async def button(update, ctx):
    q, s = update.callback_query, store(ctx)
    action, tid, *extra = q.data.split(":")
    me = update.effective_chat.id
    if action == "login":
        ask_in = ctx.application.bot_data.get("logins", {}).get(tid)
        good = ask_in and ask_in["until"] > time.time() and not ask_in["user"]
        if good:
            ask_in["user"] = me
        await q.answer()
        await q.edit_message_text("✅ Signed in. Go back to the app." if good else
                                  "That sign-in has expired. Try again in the app." if tid else "Sign-in cancelled.")
        return
    if action == "w":
        await form_button(ctx, q, tid, extra[0], me)
        return
    t = s.task(int(tid))
    if not s.sees(me, t):
        t = None
    if not t or (action == "done" and t["repeat"] and extra[0] != str(t["due"])):
        await q.answer("Already done, or replaced by a newer reminder")
        return
    base = now()
    usual = at_time(base, DEFAULT_TIME)
    when = {"hour": base + timedelta(hours=1), "tomorrow": usual + timedelta(days=1),
            "monday": usual + timedelta(days=(7 - base.weekday()))}.get(action)
    if when:
        s.schedule(t, when)
        text = card(s.task(t["id"]))
    elif action == "status":
        if extra[0] in STATUS:
            s.set_status(t, extra[0])
        text = card(s.any(t["id"]))
    elif action == "done":
        text = finish(s, t)
    elif action == "close":
        s.close(t)
        text = f"🏁 Finished: {t['title']}"
    elif action == "delete":
        text = remove(s, t) if s.may_delete(me, t) else NOT_YOURS
    else:
        text = card(t)
    await q.answer()
    if (q.message.text or "").startswith(("📋", "📌", "☀️")):   # keep lists, answer below
        await ctx.bot.send_message(q.message.chat.id, text)
        return
    try:
        await q.edit_message_text(text)
    except BadRequest:           # message too old to edit
        await ctx.bot.send_message(q.message.chat.id, text)


async def tick(ctx):
    """Runs every 20 seconds: sends reminders, deadline alerts and the morning summary."""
    s = store(ctx)
    owner = s.get("owner")
    if not owner:
        return
    base, ts = now(), stamp(now())
    for t in s.run("SELECT * FROM task WHERE done_at IS NULL AND (remind_at<=? OR "
                   "(deadline<=? AND deadline_sent IS NULL)) ORDER BY id", ts, ts).fetchall():
        at_deadline = t["deadline"] and t["deadline"] <= ts and not t["deadline_sent"]
        shown = dict(t, remind_at=None)
        if t["repeat"]:          # a new round starts; an older unfinished one counts as missed
            shown["due"] = stamp(current_round(t))
        text = card(shown, "🚨 Deadline reached:" if at_deadline else "🔔")
        # Send first, update after: if Telegram is unreachable we try again next time.
        await tell(ctx.bot, s, s.person(t), text, reply_markup=keyboard(shown, "remind"))
        if at_deadline:
            s.run("UPDATE task SET deadline_sent=? WHERE id=?", ts, t["id"])
        if t["remind_at"] and t["remind_at"] <= ts:
            nxt = upcoming(t, base) if t["repeat"] else None
            s.run("UPDATE task SET due=?, remind_at=? WHERE id=?", shown["due"], stamp(nxt), t["id"])

    today = base.date().isoformat()
    if SUMMARY_TIME <= (base.hour, base.minute) < (12, 0):
        for m in s.members():
            key = "summary" if str(m["id"]) == owner else f"summary:{m['id']}"
            if s.get(key) == today:
                continue

            async def send(text, uid=m["id"], **kw):
                await tell(ctx.bot, s, uid, text, **kw)
            await send_list(send, s.open(end_of_today(), m["id"]), "☀️ Good morning! Today's tasks:",
                            "☀️ Good morning! Nothing due today.")
            s.set(key, today)


async def on_error(update, ctx):
    log.error("Problem: %s", ctx.error, exc_info=ctx.error)


# ================= The app (Telegram Mini App) =================
def plain(ts):
    """Phnom Penh wall-clock time as text, so the phone's own time zone never matters."""
    return local(ts).strftime("%Y-%m-%dT%H:%M") if ts else None


def when_from(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M").replace(tzinfo=TZ)


def board(t, done):
    """Squares for the progress board of a repeating task."""
    if not t["repeat"]:
        return None
    today, start = now().date(), date.fromisoformat(t["start"])
    end = local(t["deadline"]).date() if t["deadline"] else None
    missed = left = 0
    d = start
    while d < today:
        missed += is_day(t["repeat"], d) and (not end or d <= end) and d.isoformat() not in done
        d += timedelta(days=1)
    d = today + timedelta(days=1)
    while end and d <= end:
        left += is_day(t["repeat"], d)
        d += timedelta(days=1)

    def cell(d):
        key = d.isoformat()
        kind = ("done" if key in done else "none" if d < start or (end and d > end)
                else "missed" if d < today else "today" if d == today
                else "deadline" if d == end else "left")
        return {"day": key, "kind": kind}

    grid = t["repeat"] in ("weekdays", "daily")
    if grid:
        width = 5 if t["repeat"] == "weekdays" else 7
        monday = lambda x: x - timedelta(days=x.weekday())
        first = max(monday(start), monday(today) - timedelta(days=14))
        last = min(end or today + timedelta(days=7), first + timedelta(days=41))
        cells = []
        while first <= monday(max(last, today)):
            cells += [cell(first + timedelta(days=i)) for i in range(width)]
            first += timedelta(days=7)
    else:
        d = max(start, today - timedelta(days=28))
        cells = []
        while len(cells) < 10 and (not end or d <= end) and d <= today + timedelta(days=70):
            if is_day(t["repeat"], d):
                cells.append(cell(d))
            d += timedelta(days=1)
        width = 5
    return {"grid": grid, "width": width, "cells": cells, "done": len(done), "missed": missed,
            "left": left if end else None}


def app_state(s, user):
    midnight = stamp(at_time(now(), (0, 0)))
    today = now().date().isoformat()
    tasks = []
    recent_sprints = (now() - timedelta(days=186)).strftime("%Y-%m-1")
    for t in s.run("SELECT * FROM task WHERE done_at IS NULL OR done_at>=? OR sprint>=? "
                   "ORDER BY COALESCE(due,deadline) IS NULL, COALESCE(due,deadline), id",
                   midnight, recent_sprints).fetchall():
        if not s.sees(user, t):
            continue
        days = s.history(t["id"]) if t["repeat"] else set()
        tasks.append({
            "id": t["id"], "title": t["title"], "description": t["description"] or "",
            "due": plain(t["due"]), "deadline": plain(t["deadline"]), "remind": plain(t["remind_at"]),
            "repeat": t["repeat"], "time": f"{t['hour']:02d}:{t['minute']:02d}" if t["hour"] is not None else None,
            "doneToday": (t["done_at"] or 0) >= midnight or today in days, "closed": bool(t["done_at"]),
            "sprint": t["sprint"], "status": t["status"], "assignee": t["assignee"] or "", "assigneeId": t["assignee_id"], "rule": t["rule"],
            "mine": s.person(t) == int(user), "canDelete": s.may_delete(user, t),
            "kind": t["kind"], "link": t["link"] or "", "begins": t["begins"], "swap": t["swap_id"],
            "translation": t["translation"] or "",
            "files": [{"id": f["id"], "name": f["name"], "size": f["size"]} for f in s.files(t["id"])],
            "board": board(t, days)})
    recent = [r["title"] for r in s.run(
        "SELECT title, MAX(id) AS last FROM task WHERE sprint IS NULL AND COALESCE(creator,?)=? "
        "GROUP BY title ORDER BY last DESC LIMIT 6", int(s.get("owner") or 0), int(user))]
    people = [r["assignee"] for r in s.run(
        "SELECT assignee, COUNT(*) AS n FROM task WHERE assignee IS NOT NULL AND assignee_id IS NULL GROUP BY assignee ORDER BY n DESC, assignee")]
    return {"now": plain(stamp(now())), "tasks": tasks, "recent": recent, "people": people,
            "sprint": s.get(f"sprint:{user}") or s.get("sprint") or default_sprint(), "counts": sprint_counts(s),
            "me": dict(s.member(user)), "members": [dict(m) for m in s.members()], "normal": SPRINTS, "most": MOST_SPRINTS, "team": TEAM, "flows": {k: list(v.items()) for k, v in FLOWS.items()}}


def sprint_counts(s):
    """Months with extra sprints, either added by hand or because tasks use them."""
    counts = {r["key"][8:]: int(r["value"]) for r in s.run("SELECT * FROM setting WHERE key LIKE 'sprints:%'")}
    for r in s.run("SELECT DISTINCT sprint FROM task WHERE sprint IS NOT NULL"):
        month, number = r["sprint"][:7], int(r["sprint"][8:])
        counts[month] = max(counts.get(month, SPRINTS), number)
    return {m: n for m, n in counts.items() if n > SPRINTS}


def valid_sprint(text):
    if not re.fullmatch(r"20[0-9]{2}-(0[1-9]|1[0-2])-[1-6]", str(text)):
        raise ValueError("Choose a sprint.")
    return text


def save_form(s, data, t=None, user=None):
    """Create or change a task from the app's form, and return its id.
    Raises ValueError with a message to show."""
    title = " ".join(str(data.get("title") or "").split())
    if not title:
        raise ValueError("Add a task name first.")
    note = str(data.get("description") or "").strip()
    rule = data.get("rule")
    sprint = status = person = person_id = kind = link = begins = translation = None
    if data.get("sprint"):
        sprint = valid_sprint(data["sprint"])
        kind = data.get("kind")
        if kind not in FLOWS or data.get("status") not in FLOWS[kind]:
            raise ValueError("Choose a status.")
        status = data["status"]
        link = str(data.get("link") or "").strip()[:1000] or None
        if link and "://" not in link:
            link = "https://" + link
        if link and not re.fullmatch(r"https?://[^\s<>\"]+\.[^\s<>\"]+", link):
            raise ValueError("That UI link doesn't look right. Copy the full address.")
        begins = data.get("begins") or None
        try:
            begins = begins and date.fromisoformat(begins).isoformat()
        except (ValueError, TypeError):
            raise ValueError("That start date isn't valid.")
        if begins and data.get("deadline") and begins > str(data["deadline"])[:10]:
            raise ValueError("The start date is after the end date.")
        translation = data.get("translation") or ""
        if translation not in TRANSLATION:
            raise ValueError("Choose a translation status.")
        person = shorten(" ".join(str(data.get("assignee") or "").split()), 60) or None
        if type(data.get("assigneeId")) is int:
            chosen = s.member(data["assigneeId"])
            if not chosen:
                raise ValueError("That person is no longer in the team.")
            person, person_id = chosen["name"], chosen["id"]
        if title.lower().startswith(TEAM.lower()):
            title = title[len(TEAM):].strip()
        if not title:
            raise ValueError("Add a task name first.")
        title = f"{TEAM} {title}"
        if rule not in ("before", "sameday", "none"):
            raise ValueError("Choose when to be reminded.")
    try:
        deadline = when_from(data["deadline"]) if data.get("deadline") else None
        hour, minute = map(int, str(data.get("time") or "9:30").split(":"))
        once = when_from(data["once"]) if rule == "once" else None
        at_time(now(), (hour, minute))
    except (ValueError, TypeError, KeyError):
        raise ValueError("That date or time isn't valid.")
    same_deadline = t is not None and stamp(deadline) == t["deadline"]
    if deadline and deadline <= now() and not same_deadline:
        raise ValueError("The deadline has already passed. Pick a later one.")

    repeat, keep = None, False
    if rule in ("weekdays", "daily") or rule in tuple("0123456"):
        repeat = rule
        due = next_repeat(rule, now(), hour, minute)
        keep = t is not None and (t["repeat"], t["hour"], t["minute"]) == (rule, hour, minute)
    elif rule == "once":
        due = once
        keep = t is not None and not t["repeat"] and t["due"] == stamp(due)
    elif rule == "before":
        if not deadline and not sprint:
            raise ValueError("Set a deadline to be reminded the day before.")
        due = at_time(deadline - timedelta(days=1), (hour, minute)) if deadline else None
        keep = t is not None and t["due"] == stamp(due)
        if due and due <= now() and not keep:
            due = None           # too late for that; the deadline alert still comes
    elif rule == "sameday":
        due = at_time(deadline, (hour, minute)) if deadline else None
        keep = t is not None and t["due"] == stamp(due)
        if due and due <= now() and not keep:
            due = None
    elif rule == "none":
        due = None
        keep = t is not None and t["due"] is None
    else:
        raise ValueError("Choose when to be reminded.")
    if not keep and due:
        if due <= now():
            raise ValueError("That reminder time has already passed. Pick a later one.")
        if deadline and due > deadline:
            raise ValueError("The first reminder would come after the deadline.")

    ids = [int(f["id"]) for f in data.get("files") or [] if isinstance(f, dict) and str(f.get("id")).isdigit()]

    def extras(tid):
        s.run("UPDATE task SET kind=?, link=?, begins=?, translation=?, assignee_id=? WHERE id=?",
              kind, link, begins, translation, person_id, tid)
        for f in s.files(tid):
            if f["id"] not in ids:
                s.run("DELETE FROM file WHERE id=?", f["id"])
        for i in ids:
            s.run("UPDATE file SET task_id=? WHERE id=? AND task_id IS NULL", tid, i)

    if t is None:
        t = s.add(title, due, repeat, note, deadline, user)
        extras(t["id"])
        s.run("UPDATE task SET rule=?, hour=?, minute=?, sprint=?, status=?, assignee=? WHERE id=?",
              rule, hour, minute, sprint, None, person, t["id"])
        if sprint:
            s.set_status(s.any(t["id"]), status)
        return t["id"]
    s.run("UPDATE task SET title=?, description=? WHERE id=?",
          shorten(title, 300), shorten(note, 1500) or None, t["id"])
    if not keep:
        if repeat:
            s.set_repeat(t, due, repeat)
        else:
            s.run("UPDATE task SET repeat=NULL, start=NULL, due=?, remind_at=?, hour=?, minute=? WHERE id=?",
                  stamp(due), stamp(due), hour, minute, t["id"])
            s.run("DELETE FROM history WHERE task_id=?", t["id"])
    s.run("UPDATE task SET rule=?, hour=?, minute=?, sprint=?, assignee=? WHERE id=?",
          rule, hour, minute, sprint, person, t["id"])
    extras(t["id"])
    if not same_deadline:
        s.set_deadline(s.any(t["id"]), deadline)
    if sprint:
        s.set_status(s.any(t["id"]), status)
    return t["id"]


def telegram_user(init_data, token):
    """The user in Telegram's signed launch data, or None if it isn't genuine."""
    try:
        fields = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
        given = fields.pop("hash")
        text = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
        key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        good = hmac.new(key, text.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(good.encode(), given.encode()):
            return None
        if time.time() - int(fields["auth_date"]) > 24 * 3600:
            return None
        return json.loads(fields["user"])["id"]
    except (KeyError, ValueError, TypeError):
        return None


def web_server(app):
    """The app's page and its data. Every data request must carry the owner's Telegram signature."""
    s = app.bot_data["store"]
    problem = lambda status, text: web.json_response({"error": text}, status=status)

    @web.middleware
    async def guard(request, handler):
        if request.path.startswith("/api/"):
            signed = request.headers.get("X-Telegram-Data", "")
            user = telegram_user(signed, app.bot.token) if signed else s.session(request.cookies.get("team", ""))
            if user is None:
                return problem(401, "Close this and open it again from your bot in Telegram." if signed else "Sign in first.")
            if not s.member(user):
                return problem(403, "You're not in this team yet. Ask the owner for an invite link.")
            # Other websites can't add this header, so they can't act with someone's sign-in.
            if request.method == "POST" and not signed and "X-App" not in request.headers:
                return problem(403, "Something went wrong. Reload the app.")
            request["user"] = user
        try:
            response = await handler(request)
        except ValueError as e:
            return problem(400, str(e))
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    async def sdk(request):
        """Telegram's own script, passed on by the bot so the phone needs only one address."""
        if "sdk" not in app.bot_data:
            try:
                async with ClientSession(timeout=ClientTimeout(total=8)) as c:
                    async with c.get("https://telegram.org/js/telegram-web-app.js") as r:
                        r.raise_for_status()
                        app.bot_data["sdk"] = await r.text()
            except (ClientError, asyncio.TimeoutError, OSError) as e:
                log.warning("Could not load Telegram's script: %s", e)
                return web.Response(text="", content_type="text/javascript")
        return web.Response(text=app.bot_data["sdk"], content_type="text/javascript")

    async def page(request):
        if "check" not in request.query:
            print(now().strftime("%H:%M:%S"), "The app was opened.", flush=True)
        return web.Response(text=(HERE / "app.html").read_text(encoding="utf-8"), content_type="text/html")

    async def state(request):
        return web.json_response(app_state(s, request["user"]))

    async def body(request):
        try:
            data = await request.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise ValueError("Something went wrong. Try again.")
        return data

    async def create(request):
        me = request["user"]
        t = s.any(save_form(s, await body(request), None, me))
        await assigned(t, None, me)
        return web.json_response(app_state(s, request["user"]))

    async def assigned(t, before, me):
        """Tell someone when another person makes them responsible."""
        new = t["assignee_id"]
        if new and new != me and new != before and not t["done_at"]:
            rows = [[Btn("Open task", web_app=WebAppInfo(f"{PUBLIC_URL}/?task={t['id']}"))]] if PUBLIC_URL else []
            try:
                await tell(app.bot, s, new, card(t, f"👋 {s.member(me)['name']} gave you a task:\n"),
                           reply_markup=InlineKeyboardMarkup(rows))
            except TelegramError as e:
                log.warning("Could not announce a task: %s", e)

    async def act(request):
        tid, action, me = int(request.match_info["id"]), request.match_info["action"], request["user"]
        if not s.sees(me, s.any(tid)):
            return problem(404, "This task is already finished or deleted.")
        if action == "delete" and not s.may_delete(me, s.any(tid)):
            return problem(403, NOT_YOURS)
        if action == "undo":
            s.undo(tid)
            return web.json_response(app_state(s, request["user"]))
        t = s.any(tid) if action in ("status", "delete", "save") else s.task(tid)
        if t and t["done_at"] and action == "save" and not t["sprint"]:
            t = None
        if not t:
            return problem(404, "This task is already finished or deleted.")
        if action == "done":
            s.complete(t)
        elif action == "status":
            data = await body(request)
            if not t["sprint"] or data.get("status") not in FLOWS[t["kind"]]:
                raise ValueError("Choose a status.")
            s.set_status(t, data["status"])
            other = data.get("other")
            other = other if data["status"] == "changed" and type(other) is int and other != tid and s.any(other) else None
            s.run("UPDATE task SET swap_id=? WHERE id=?", other, tid)
        elif action == "close":
            s.close(t)
        elif action == "delete":
            s.delete(tid)
        elif action == "snooze":
            s.schedule(t, now() + timedelta(hours=1))
        else:
            save_form(s, await body(request), t, me)
            await assigned(s.any(tid), t["assignee_id"], me)
        return web.json_response(app_state(s, request["user"]))

    async def upload(request):
        """Keep an attachment safely in the owner's own chat with the bot."""
        data = bytearray()
        async for part in request.content.iter_chunked(64 * 1024):
            data += part
            if len(data) > MAX_FILE:
                return problem(413, "That file is too big. The limit is 20 MB.")
        if not data:
            raise ValueError("That file is empty.")
        name = re.sub(r"[\x00-\x1f/\\\\]", "", unquote(request.headers.get("X-File-Name", ""))).strip()[:120] or "File"
        try:
            sent = await app.bot.send_document(request["user"], bytes(data), filename=name,
                                               caption="📎 Attachment", disable_notification=True,
                                               disable_content_type_detection=True,
                                               read_timeout=60, write_timeout=120)
        except TelegramError as e:
            log.error("Upload failed: %s", e)
            return problem(502, "Telegram didn't accept that file. Try again.")
        return web.json_response({"id": s.add_file(name, len(data), sent.document.file_id),
                                  "name": name, "size": len(data)})

    async def send_file(request):
        f = s.run("SELECT * FROM file WHERE id=?", int(request.match_info["id"])).fetchone()
        if not f or not f["task_id"] or not s.sees(request["user"], s.any(f["task_id"])):
            return problem(404, "That file is no longer attached.")
        owner = request["user"]
        try:
            await app.bot.send_document(owner, f["telegram_id"], caption=f["name"])
        except TelegramError:
            try:                 # photos and videos sent in the chat
                await app.bot.send_photo(owner, f["telegram_id"], caption=f["name"])
            except TelegramError as e:
                log.error("Could not send the file: %s", e)
                return problem(502, "Telegram couldn't send that file. Try again.")
        return web.json_response({"ok": True})

    async def choose_sprint(request):
        s.set(f"sprint:{request['user']}", valid_sprint((await body(request)).get("sprint")))
        return web.json_response(app_state(s, request["user"]))

    async def set_count(request):
        """Add or remove the last sprint of a month."""
        data = await body(request)
        month, count = str(data.get("month")), data.get("count")
        valid_sprint(month + "-1")
        if type(count) is not int or not SPRINTS <= count <= MOST_SPRINTS:
            raise ValueError(f"A month can have {SPRINTS} to {MOST_SPRINTS} sprints.")
        used = s.run("SELECT MAX(sprint) AS last FROM task WHERE sprint LIKE ?", month + "-%").fetchone()["last"]
        if used and int(used[8:]) > count:
            raise ValueError(f"Sprint {used[8:]} still has tasks. Move or delete them first.")
        s.set("sprints:" + month, count)
        s.run("UPDATE setting SET value=? WHERE (key='sprint' OR key LIKE 'sprint:%') AND value LIKE ? AND value>?",
              f"{month}-{count}", month + "-%", f"{month}-{count}")
        return web.json_response(app_state(s, request["user"]))

    # ----- signing in through Telegram
    logins = app.bot_data.setdefault("logins", {})

    async def login_start(request):
        for code in [c for c, x in logins.items() if x["until"] < time.time()]:
            del logins[code]
        if len(logins) > 500:
            return problem(429, "Too many people are signing in. Try again in a few minutes.")
        code, key = secrets.token_urlsafe(16), secrets.token_urlsafe(32)
        logins[code] = {"key": hashed(key), "number": secrets.randbelow(90) + 10, "user": None,
                        "until": time.time() + 300}
        return web.json_response({"key": key, "number": logins[code]["number"],
                                  "link": f"https://t.me/{app.bot.username}?start=login_{code}"})

    async def login_check(request):
        key = hashed(str((await body(request)).get("key")))
        code = next((c for c, x in logins.items() if secrets.compare_digest(x["key"], key)), None)
        if not code or logins[code]["until"] < time.time():
            return problem(410, "This sign-in has expired. Try again.")
        user = logins[code]["user"]
        if not user or not s.member(user):
            return web.json_response({"ready": False})
        del logins[code]
        response = web.json_response({"ready": True})
        response.set_cookie("team", s.sign_in(user), max_age=SESSION_DAYS * 86400, httponly=True,
                            secure=bool(PUBLIC_URL), samesite="Lax", path="/")
        return response

    async def logout(request):
        s.run("DELETE FROM session WHERE hash=?", hashed(request.cookies.get("team", "")))
        response = web.json_response({"ok": True})
        response.del_cookie("team", path="/")
        return response

    async def invite(request):
        """The team's invite link. Asking for a new one stops the old one."""
        if str(request["user"]) != s.get("owner"):
            return problem(403, "Only the team owner can invite people.")
        if not s.get("invite") or (await body(request)).get("new"):
            s.set("invite", secrets.token_urlsafe(16))
        return web.json_response({"link": f"https://t.me/{app.bot.username}?start=join_{s.get('invite')}"})

    async def remove_person(request):
        uid = int(request.match_info["id"])
        if str(request["user"]) != s.get("owner") or uid == request["user"]:
            return problem(403, "Only the team owner can remove people.")
        s.remove_member(uid)
        s.set("invite", secrets.token_urlsafe(16))      # so an old link can't bring them back
        try:
            await app.bot.set_chat_menu_button(uid, MenuButtonDefault())
        except TelegramError:
            pass
        return web.json_response(app_state(s, request["user"]))

    # ----- what a phone needs to install the app
    async def manifest(request):
        icons = [{"src": "/icon.png", "sizes": "512x512", "type": "image/png", "purpose": p} for p in ("any", "maskable")]
        return web.json_response({"name": APP_NAME, "short_name": APP_NAME, "id": "/", "start_url": "/", "scope": "/",
                                  "display": "standalone", "background_color": "#F2F2F7", "theme_color": "#F2F2F7",
                                  "icons": icons}, content_type="application/manifest+json")

    async def icon(request):
        return web.FileResponse(HERE / "icon.png", headers={"Cache-Control": "public, max-age=86400"})

    async def worker(request):
        return web.Response(content_type="text/javascript", text="""
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', (e) => {
  if (e.request.mode !== 'navigate') return;
  e.respondWith(fetch(e.request).then((r) => {
    if (r.ok) { const copy = r.clone(); e.waitUntil(caches.open('app').then((c) => c.put('/', copy))); }
    return r;
  }).catch(() => caches.match('/').then((r) => r || Response.error())));
});""")

    server = web.Application(middlewares=[guard], client_max_size=64 * 1024)
    server.add_routes([
        web.get("/", page), web.get("/sdk.js", sdk), web.get("/manifest.json", manifest),
        web.get("/icon.png", icon), web.get("/sw.js", worker),
        web.post("/login/start", login_start), web.post("/login/check", login_check),
        web.post("/api/logout", logout), web.post("/api/invite", invite),
        web.post(r"/api/members/{id:\d{1,15}}/remove", remove_person), web.get("/api/state", state), web.post("/api/tasks", create),
        web.post("/api/sprint", choose_sprint), web.post("/api/sprints", set_count), web.post("/api/files", upload),
        web.post(r"/api/files/{id:\d{1,9}}/send", send_file),
        web.post(r"/api/tasks/{id:\d{1,9}}/{action:done|undo|close|delete|snooze|save|status}", act)])
    return server


async def show_button(app, only=None):
    """Put the Tasks button next to the message box for one person, or for the whole team."""
    s, url = app.bot_data["store"], app.bot_data.get("url")
    if not url:
        return
    for m in s.members():
        if only and m["id"] != only:
            continue
        try:
            await app.bot.set_chat_menu_button(m["id"], MenuButtonWebApp("Tasks", WebAppInfo(url)))
        except (Forbidden, BadRequest) as e:
            log.warning("No Tasks button for %s: %s", m["name"], e)
    if not only and s.members():
        print("\nThe app is ready. In Telegram, open your bot and tap Tasks.\n", flush=True)


async def hide_button(app):
    for m in app.bot_data["store"].members():
        await app.bot.set_chat_menu_button(m["id"], MenuButtonDefault())


def find_cloudflared():
    places = [HERE / "cloudflared.exe", HERE / "cloudflared"]
    for base in ("ProgramFiles(x86)", "ProgramFiles"):
        if os.environ.get(base):
            places.append(Path(os.environ[base]) / "cloudflared" / "cloudflared.exe")
    return shutil.which("cloudflared") or next((str(p) for p in places if p.is_file()), None)


async def reachable(url):
    """Open the new address the way a phone would. Returns "ok", "dns" or "slow"."""
    async with ClientSession(timeout=ClientTimeout(total=10)) as c:
        # Ask Cloudflare first: asking your provider too early makes it remember "not found".
        name = url.split("//")[1]
        for _ in range(20):
            try:
                async with c.get("https://cloudflare-dns.com/dns-query", params={"name": name, "type": "A"},
                                 headers={"Accept": "application/dns-json"}) as r:
                    if (await r.json(content_type=None)).get("Answer"):
                        break
            except (ClientError, asyncio.TimeoutError, OSError, ValueError):
                pass
            await asyncio.sleep(2)
        result = "slow"
        for _ in range(4):
            await asyncio.sleep(3)
            try:
                async with c.get(url + "/?check=1") as r:
                    if r.status == 200 and "tasks" in await r.text():
                        return "ok"
                    result = "slow"
            except ClientSSLError:
                return "ok"      # it answered; some antivirus programs replace certificates
            except ClientConnectorDNSError:
                result = "dns"
            except (ClientError, asyncio.TimeoutError, OSError):
                result = "slow"
        return result


async def announce(app, url, process):
    """Check the address, then show the Tasks button, or restart the connection another way."""
    print("Connected. Checking that the app opens...", flush=True)
    result = await reachable(url)
    if result == "slow" and not app.bot_data.get("http2"):
        print("The connection is unstable on this network. Trying another way...", flush=True)
        app.bot_data["http2"] = True
        process.kill()
        return
    if result == "dns":
        print("\nPROBLEM: your internet provider can't find the app's address.\n"
              "On your phone, try mobile data instead of Wi-Fi (or the other way round).\n", flush=True)
    elif result == "slow":
        print("\nPROBLEM: this network blocks the app's connection.\n"
              "Try connecting this PC through your phone's hotspot.\n", flush=True)
    app.bot_data["url"] = url
    print("App address:", url, flush=True)
    try:
        await show_button(app)
    except Exception as e:
        log.error("Could not show the Tasks button: %s", e)


async def keep_tunnel(app, port):
    """Give the app on this PC a temporary https address, and renew it if the connection ends."""
    program = find_cloudflared()
    try:
        await hide_button(app)   # an old button would open an address that no longer exists
    except Exception:
        pass
    if not program:
        print("\nThe app needs cloudflared.exe in this folder:\n    " + str(HERE) +
              "\nReminders and chat commands work without it.\n", flush=True)
        return
    while True:
        print("Connecting the app. This can take a minute or two...", flush=True)
        extra = ["--protocol", "http2"] if app.bot_data.get("http2") else []
        process = await asyncio.create_subprocess_exec(
            program, "tunnel", "--no-autoupdate", *extra, "--url", f"http://127.0.0.1:{port}",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE)
        url, check, last, switched = None, None, "", app.bot_data.get("http2")
        try:
            async for raw in process.stderr:
                text = raw.decode("utf-8", "replace").strip()
                last = text or last
                m = re.search(r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com", text)
                url = url or (m[0] if m else None)
                if url and not check and "Registered tunnel connection" in text:
                    check = asyncio.create_task(announce(app, url, process))
        finally:
            if check:
                check.cancel()
            if process.returncode is None:
                process.kill()
            await process.wait()
        app.bot_data["url"] = None
        if app.bot_data.get("http2") and not switched:
            continue
        print("The app's connection ended. Trying again in 15 seconds.\n   ", last[-300:], flush=True)
        await asyncio.sleep(15)


async def on_start(app):
    await app.bot.set_my_commands(MENU)
    s = app.bot_data["store"]
    if s.get("owner"):           # use the owner's real name instead of "Owner"
        try:
            chat = await app.bot.get_chat(int(s.get("owner")))
            s.member(chat.id)
            s.add_member(chat.id, chat.full_name, "owner")
        except TelegramError as e:
            log.warning("Could not read the owner's name: %s", e)
    port = int(os.environ.get("PORT") or 8080)
    runner = web.AppRunner(web_server(app), access_log=None)
    await runner.setup()
    app.bot_data["runner"] = runner
    try:
        await web.TCPSite(runner, "0.0.0.0" if PUBLIC_URL or ONLINE else "127.0.0.1", port).start()
    except OSError:
        print(f"\nPort {port} is busy. Is the bot already running in another window?\n", flush=True)
        return
    if PUBLIC_URL:
        app.bot_data["url"] = PUBLIC_URL
        await show_button(app)
    elif ONLINE:
        print("NEXT STEP: create a public address (Settings, Networking, Generate Domain), then redeploy.", flush=True)
    else:
        app.bot_data["tunnel"] = asyncio.create_task(keep_tunnel(app, port))


async def on_stop(app):
    tunnel = app.bot_data.get("tunnel")
    if tunnel:
        tunnel.cancel()
        await asyncio.gather(tunnel, return_exceptions=True)
        try:                     # the temporary address is gone, so remove its button
            await hide_button(app)
        except Exception:
            pass
    if app.bot_data.get("runner"):
        await app.bot_data["runner"].cleanup()


def build(token, db_path):
    app = Application.builder().token(token).post_init(on_start).post_stop(on_stop).build()
    app.bot_data["store"] = Store(db_path)
    private = filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE
    for name, fn in [("start", start), ("help", help_cmd), ("new", new_cmd), ("cancel", cancel_cmd),
                     ("today", today_cmd), ("list", list_cmd), ("view", view_cmd),
                     ("done", done_cmd), ("delete", delete_cmd)]:
        app.add_handler(CommandHandler(name, fn, private))
    app.add_handler(CallbackQueryHandler(button))
    app.add_handler(MessageHandler(private & ~filters.COMMAND, message))
    app.add_error_handler(on_error)
    app.job_queue.run_repeating(tick, interval=20, first=2)
    return app


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("httpx", "apscheduler"):   # httpx would print the token in the log
        logging.getLogger(noisy).setLevel(logging.WARNING)
    token_file = HERE / "token.txt"
    token = os.environ.get("BOT_TOKEN") or (
        token_file.read_text(encoding="utf-8-sig").strip() if token_file.exists() else "")
    if not token:
        raise SystemExit("No token found. Save your BotFather token in token.txt next to bot.py.")
    volume = os.environ.get("DATA_DIR") or os.environ.get("RAILWAY_VOLUME_MOUNT_PATH")
    data = Path(volume or HERE)
    if ONLINE:
        print("Tasks are saved in", data if volume else "a TEMPORARY place. Add a volume, or they will be lost.", flush=True)
    print("Bot version 5 is running. Press Ctrl+C to stop.", flush=True)
    build(token, data / "tasks.db").run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
