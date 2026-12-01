# Hamqadam Printers & e Stamp Vendor — WhatsApp Business agent

Free webhook server. Agent name: **Syed Abdur Rahman**.
Backend: Muse. The reply rules are in `../agent-instructions.txt` and
in `app.py` (`generate_reply`). The agent talks politely, like a human,
mostly in pure Urdu, no AI language. Price always depends on the service —
no fixed price is ever invented.

Shop: Hamqadam Printers, Shop No. 4, near Secretariat Gate, Kacheri Road,
Mardan, Khyber Pakhtunkhwa, Pakistan.
Timing: 9am–6pm, Monday to Saturday. Sunday off.

## What is in this folder

| File | What it is |
| --- | --- |
| `app.py` | The Flask server. GET `/webhook` = Meta verification. POST `/webhook` = a client's message comes in, a polite Urdu reply goes back through Meta. |
| `requirements.txt` | Flask, requests, gunicorn. |
| `.env.example` | Copy to `.env` for a local test. No real secrets in it. |
| `vercel.json` | Vercel routing: sends `/webhook` (and `/`) to the serverless function. |
| `api/index.py` | Vercel serverless entry point. It imports the same Flask app from `app.py`, so Render and Vercel share the same code. |
| `README.md` | This file. |

No access token, secret, or client phone number is written in the code.
The token is read at run time from `WHATSAPP_TOKEN`.

## Step 1 — Get the token (free, in Meta)

1. Go to developers.facebook.com, open your app **Hamqadam Printers**.
2. Left side: WhatsApp → API Setup.
3. Under **From**, choose the Connected number.
4. Under **Access Token**, generate a token. For a permanent token:
   Business Settings → System Users → Add (Admin) → Assign Assets → your app,
   Full Control → Generate New Token → your app, expiry **Never** →
   tick `whatsapp_business_messaging` and `whatsapp_business_management`.
5. Save that token in Muse's secure connector form, **never in chat**.
   The connector is `custom.whatsapp-cloud`, host `graph.facebook.com`.

Phone Number ID for the Connected number: `1442990835572020`
(already set as the default in `app.py` / `.env.example` — change it in
the server settings if Meta ever gives you a different number).

## Step 2 — Put the server on the internet, free

Meta cannot call a server on your laptop. It needs a public HTTPS address.
Use Render's free tier (no card needed to start):

1. Put this `webhook` folder in a GitHub repo (or use Render's
   "Deploy from a Git repo" with the folder as the root).
2. On [render.com](https://render.com), New → Web Service → your repo.
   - Runtime: **Python 3**
   - Build command: `pip install -r requirements.txt`
   - Start command: `gunicorn app:app`
   - Instance type: **Free**
3. In Render → Environment, add these three variables:
   - `WHATSAPP_TOKEN` = your Access Token from Step 1
   - `VERIFY_TOKEN` = a secret word you choose, e.g. `hamqadam-secret-123`
   - `PHONE_NUMBER_ID` = `1442990835572020`
4. Deploy. Render gives you an address like
   `https://hamqadam-agent.onrender.com`
   Your webhook address is that address plus `/webhook`:
   `https://hamqadam-agent.onrender.com/webhook`

> Free-tier note: Render's free web service sleeps after 15 minutes with
> no traffic and takes about a minute to wake up on the first message.
> That is normal on the free tier. Railway's free trial is the same idea,
> with the same three environment variables and the same start command.

## Step 2b — Vercel instead of Render (free, serverless)

Use this instead of Render if you prefer Vercel. The same `app.py`
is used — `api/index.py` just imports it, so the Render version is
not changed and still works.

1. On [vercel.com](https://vercel.com), sign in and click **Add New → Project**.
2. Import the GitHub repo **sgr721-a1ty / Syed-Abdur-Rahman-agent**.
3. Set the **Root Directory** to `webhook` (the folder with `app.py`,
   `vercel.json` and `api/index.py` in it).
4. In **Environment Variables**, add the same three variables:
   - `WHATSAPP_TOKEN` = your Access Token from Step 1
   - `VERIFY_TOKEN` = a secret word you choose, e.g. `hamqadam-secret-123`
   - `PHONE_NUMBER_ID` = `1442990835572020`
5. Click **Deploy**. Vercel gives you an address like
   `https://syed-abdur-rahman-agent.vercel.app`
   Your webhook address is that address plus `/webhook`:
   `https://syed-abdur-rahman-agent.vercel.app/webhook`
6. Then do Step 3 below with that address.

> Vercel notes: there is no long-running gunicorn server on Vercel —
> it runs the webhook as a serverless function, which starts when a
> message arrives. On the free tier the first message after a quiet
> period can take a few seconds (a cold start). That is normal.
> Do not set a Start Command on Vercel; `vercel.json` already routes
> `/webhook` to `api/index.py`.

## Step 3 — Tell Meta the webhook address

1. In developers.facebook.com, open your app → WhatsApp →
   Step 2. Production setup → **Configure Webhooks**.
2. Callback URL: your address from Step 2, ending in `/webhook`.
3. Verify token: the **same** secret word you put in Render or Vercel as
   `VERIFY_TOKEN`.
4. Click **Verify and save**. Meta will call GET `/webhook` with
   `hub.mode=subscribe`. If the word matches, it saves.
5. On the same page, subscribe to the webhook field **`messages`**
   (so Meta sends incoming client messages to your server).
6. **Publish your app note:** while the app is Unpublished, Meta only
   delivers *test* webhooks from the dashboard. Real client messages
   are delivered only after the app is published (Dashboard → Publish,
   after Step 3. Business verification, if Meta asks for it).

## Step 4 — Test it

Test on your own phone, from a different number than the business number:

1. Send a message to the business number, for example:
   `Salam, e stamp paper chahiye`
2. You should get a reply in pure Urdu, asking which stamp paper and
   for what work. Try also: `driving licence renew karna hai`,
   `shop kahan hai?`, `price kya hai?`, and a voice note.
   A voice note gets a polite text reply for now (see the voice note
   in `app.py` — a real voice reply needs an uploaded audio file).
3. If no reply comes: check Render → Logs (or Vercel → Deployments → Logs), and in Meta check that the
   webhook is subscribed to `messages` and the app is published.
   The most common mistakes are: the Verify token does not match,
   `WHATSAPP_TOKEN` is the 24-hour temporary token and has expired,
   or the app is still Unpublished.

## Test on your own computer (no token, no WhatsApp)

```bash
cd webhook
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
VERIFY_TOKEN=hamqadam-secret-123 python3 app.py
```

In a second terminal:

```bash
# 1. Meta verification check — should print the challenge back
curl "http://127.0.0.1:5000/webhook?hub.mode=subscribe&hub.verify_token=hamqadam-secret-123&hub.challenge=test123"

# 2. A client message — should print [test mode] and return {"status":"ok"}
curl -X POST http://127.0.0.1:5000/webhook \
  -H "Content-Type: application/json" \
  -d '{"entry":[{"changes":[{"value":{"messages":[{"from":"920000000000","type":"text","text":{"body":"Salam, e stamp paper chahiye"}}]}}]}]}'
```

With no `WHATSAPP_TOKEN` set, the server does **not** call Meta — it
only prints what it would send. That is the safe local test.

## What still needs the owner

- The real Access Token (Step 1) — only the owner can generate it in
  their Meta account, and it must go in Render / Vercel / the secure connector,
  never in chat or in code.
- A deployed public URL (Step 2) — Render free tier, or Vercel free tier (Step 2b).
- Pasting that URL into Meta and clicking Verify and save (Step 3),
  and publishing the app so real client messages are delivered.
"# Syed-Abdur-Rahman-agent1" 
