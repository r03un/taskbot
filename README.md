# CheckinMe Glass

CheckinMe Glass is a Telegram Mini App with a liquid-glass look and its own bot. It is separate from Sprint Tasks.

It has these screens:
- Home and Dashboard
- Attendance (check in and out, with location)
- Task, Activity, Leave, Overtime, Claim/Budget and My Calendar
- Explore (work certificate requests) and Profile

When someone sends a request, the owner gets Approve and Reject buttons in Telegram. The owner can also approve inside the app.

Sign-in uses Telegram, so there are no passwords. Data is kept in one SQLite file. It runs on Node 22 or later with a single dependency, Express.

## Set it up (about 10 minutes)

### 1. Make the bot
1. In Telegram, open **@BotFather** and send `/newbot`.
2. Give it a name, for example *CheckinMe Glass*, and a username ending in `bot`.
3. BotFather replies with a **token**. Keep it private: don't paste it in chats. It goes into Railway in step 4.

### 2. Add the folder to your repo
Unzip the package and copy the `checkinme` folder into the top of your `taskbot` repo:

```
taskbot/
  ... (Sprint Tasks files, unchanged)
  checkinme/
```

Then commit and push:

```
git add checkinme
git commit -m "Add CheckinMe Glass mini app"
git push
```

### 3. Add a Railway service
1. In the same Railway project, click **+ New → GitHub Repo** and pick `r03un/taskbot` again.
2. In that new service's **Settings**:
   - Set **Root Directory** to `checkinme`.
   - Leave the start command as is. Railway runs `npm start`.
   - Under **Networking**, click **Generate Domain** and copy the `https://…up.railway.app` address.
3. Right-click the service and choose **Attach volume**, with the mount path `/data`. Without a volume, your data is wiped on every deploy.

### 4. Add the variables
In the service, open **Variables** and add:

| Name | Value |
|---|---|
| `CHECKINME_BOT_TOKEN` | the token from BotFather |
| `WEB_APP_URL` | the domain from step 3, e.g. `https://checkinme-production.up.railway.app` |
| `DATA_DIR` | `/data` |
| `OWNER_ID` | your Telegram id (see step 5) |
| `WORK_START` | optional, default `08:00`. A check-in at or before this time counts as on time |
| `TZ_NAME` | optional, default `Asia/Phnom_Penh` |

### 5. Find your Telegram id
1. Deploy once.
2. Open your new bot and send `/id`.
3. It replies with your number. Put that number in `OWNER_ID`, and Railway redeploys.

### 6. Open it
Send `/start` to the bot and tap **Open CheckinMe**. The menu button next to the chat box opens the app too.

To add teammates, send them the bot link (`t.me/yourbot`). Each person who opens the app becomes a member.

## Try it on your computer
```
cd checkinme
npm install
npm run dev
```
Then open http://localhost:3000. Dev mode signs you in as a demo user, and that user is the owner. Never set `DEV_USER` on Railway.

## Files
- `server.js`: the API, the Telegram sign-in check and the bot
- `db.js`: the tables
- `public/`: the app (index.html, style.css, app.js, logo.png)

## If something goes wrong
- **"Open CheckinMe from Telegram to sign in."** You opened the web address in a normal browser. Open the app from the bot instead.
- **The bot doesn't reply.** Check `CHECKINME_BOT_TOKEN`. Also make sure this token isn't used by another running service, because only one service can read a bot's messages.
- **The data reset after a deploy.** The `/data` volume is missing, or `DATA_DIR` isn't set.
- **The location is empty.** The phone blocked location access for Telegram. Check-in still works without it.
