# $aveMate web app

A standalone version of the $aveMate prototype. It runs full screen as a Telegram Mini App, as an iPhone Home Screen app, or in any browser.

## What's in this folder

| File | What it is |
|---|---|
| `index.html` | The page Telegram opens |
| `app.js` | Runs the screens and moves between them (iOS-style push/back, Telegram Back button) |
| `preact.min.js` | Small UI library the app uses |
| `screens/*.dc.html` | The screens, copied unchanged from the design canvas |
| `avatar.png` | Cameron's profile photo |

To update a screen after changing the design, replace its file in `screens/`.

## 1. Serve the folder from your server

Copy the whole `savemate` folder into your repo, then make your server serve it at `/savemate/` as static files. The URL must end in a slash so the files load.

**Node (Express)**
```js
const path = require('path');
app.use('/savemate', express.static(path.join(__dirname, 'savemate')));
```

**Python (FastAPI)**
```python
from fastapi.staticfiles import StaticFiles
app.mount("/savemate", StaticFiles(directory="savemate", html=True), name="savemate")
```

**Python (aiohttp)**
```python
app.router.add_static("/savemate/", path="savemate", show_index=False)
# and serve index.html for /savemate/
```

Deploy to Railway, then open `https://YOUR-APP.up.railway.app/savemate/` in a browser to check it loads.

## 2. Open it from your Telegram bot

**Option A, no code (BotFather)**
1. In BotFather send `/newapp` and choose your bot.
2. Give it a title ($aveMate), a short description and a photo (640 × 360).
3. When asked for the URL, send `https://YOUR-APP.up.railway.app/savemate/`
4. Give it a short name, for example `savemate`.
5. Your link is `https://t.me/YOUR_BOT/savemate`. Anyone who taps it opens $aveMate inside Telegram.

**Option B, a button in the chat (`/savemate` command)**

Reply to `/savemate` with an inline button of type `web_app`:

```js
// grammY / Telegraf (Node)
bot.command('savemate', (ctx) => ctx.reply('Open $aveMate', {
  reply_markup: { inline_keyboard: [[{ text: '🐷 Open $aveMate', web_app: { url: process.env.BASE_URL + '/savemate/' } }]] }
}));
```

```python
# python-telegram-bot
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
async def savemate(update, context):
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🐷 Open $aveMate", web_app=WebAppInfo(url=BASE_URL + "/savemate/"))]])
    await update.message.reply_text("Open $aveMate", reply_markup=kb)
app.add_handler(CommandHandler("savemate", savemate))
```

```python
# aiogram 3
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
@dp.message(Command("savemate"))
async def savemate(m):
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🐷 Open $aveMate", web_app=WebAppInfo(url=BASE_URL + "/savemate/"))]])
    await m.answer("Open $aveMate", reply_markup=kb)
```

Then add the command to the bot's menu in BotFather: `/setcommands` → `savemate - Open $aveMate`.

Your Sprint Tasks menu button stays as it is.

## Opening a specific screen

Add `?screen=` to the URL: `/savemate/?screen=Home`, `Wallet`, `Goals`, `Expenses`, `Notifications` or `Profile`.
With the BotFather link, use `https://t.me/YOUR_BOT/savemate?startapp=Home`.

## Notes

- Inside Telegram the app opens full screen, uses Telegram's Back button and stops swipe-down from closing it by accident.
- It's a prototype: data is sample data and resets when the app is reopened. Each screen starts fresh when you open it, as on the design canvas.
- No real payments, sign-ins or bank links happen.
