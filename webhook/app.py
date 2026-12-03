"""
Hamqadam Printers & e Stamp Vendor - WhatsApp Business webhook
Agent name: Syed Abdur Rahman. Backend: Muse.

What this file does, in plain words:
  1. Meta asks "is this really your server?" with a GET request.
     We check the secret word and answer back. That is the webhook check.
  2. When a client sends a WhatsApp message, Meta sends it here with a POST.
     We read who sent it and what they said.
  3. We write a polite reply in pure Urdu, like a human, using the rules
     in ../agent-instructions.txt, and send it back through Meta.

Secrets are NEVER written in this file.
  - WHATSAPP_TOKEN: the Access Token from Meta. Read from the server settings.
  - VERIFY_TOKEN: a secret word you choose. It must match what you type
    in Meta > Configure Webhooks > Verify token.
  - PHONE_NUMBER_ID: the ID Meta gave for the Connected business number.
    Set it in the server settings too (see .env.example).

Voice messages:
  When a client sends a voice note, we reply in text for now.
  To send a real voice reply later, the server would need to:
    a) download the voice note from Meta, or record a short reply,
    b) upload that audio file to Meta (POST /media), get a media ID,
    c) send a message of type "audio" with that media ID, instead of "text".
  That needs an audio file and a voice. The text reply below already tells
  the client, in Urdu, that we got their voice message.
"""

import json
import os

import requests
from flask import Flask, jsonify, request

app = Flask(__name__)

# Settings - read from the server, never written here as secrets.
VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "")
WHATSAPP_TOKEN = os.environ.get("WHATSAPP_TOKEN", "")
PHONE_NUMBER_ID = os.environ.get("PHONE_NUMBER_ID", "1442990835572020")
GRAPH_URL = "https://graph.facebook.com/v22.0"

SHOP_ADDRESS = (
    "Hamqadam Printers, Shop No. 4, Secretariat Gate ke paas, "
    "Kacheri Road, Mardan"
)
SHOP_TIMING = "subah 9 baje se shaam 6 baje tak, Monday se Saturday. Sunday ko shop band rehti hai."


# ---------------------------------------------------------------------------
# Reply rules - polite, human, pure Urdu. No fixed price is ever invented.
# ---------------------------------------------------------------------------

def _has(text, *words):
    """True if any of the words appear in the text."""
    return any(w in text for w in words)


def _is_greeting(text):
    """True only if the client greeted in this message (Salam, AoA, hello).

    The greeting is answered once, in that message only. Every other
    message is answered directly, with no greeting at all - repeating
    "Walaikum Assalam" in every reply sounds like a machine, not a person.
    """
    return _has(
        text, "salam", "assalam", "aoa", "a.o.a", "adab",
        "hello", "hi ", "hey", "salaam",
    )


def generate_reply(text):
    """Write the agent's reply for one client message.

    `text` is the client's message, in lower case. The reply is in Urdu,
    unless the client clearly wrote in English - then it is in simple English.
    One question at a time, never a long list. "Walaikum Assalam" is used
    only when the client greeted in this very message, never otherwise.
    """
    text = (text or "").strip().lower()
    # English only if the client wrote in English: no Roman-Urdu words
    # like "kya", "hai", "chahiye" in the message.
    roman_urdu = _has(
        text, "kya", "hai", "chahiye", "karna", "bata", "mujhe",
        "kaise", "kis", "kab", "kahan", "salam", "assalam",
    )
    english = (not roman_urdu) and _has(
        text, "price", "where", "timing", "open", "address", "location",
        "how much", "hello", "hi ",
    )

    # Greet only if the client greeted in this message.
    greet = "Walaikum Assalam, " if _is_greeting(text) else ""

    if english:
        if _has(text, "price", "how much", "charges", "fee"):
            return (
                greet + "the price depends on the work. "
                "Please tell me which service you need, and I will tell you the right price."
            )
        if _has(text, "where", "address", "location"):
            return (
                greet + "our shop is Hamqadam Printers, Shop No. 4, "
                "near Secretariat Gate, Kacheri Road, Mardan. "
                "We are open 9am to 6pm, Monday to Saturday. Sunday is closed."
            )
        if _has(text, "timing", "open", "close"):
            return (
                greet + "our shop is open 9am to 6pm, Monday to Saturday. "
                "Sunday is closed."
            )
        if _has(text, "thank"):
            return "You are welcome. Please tell me if you need anything else."
        return (
            greet + "welcome to Hamqadam Printers & e Stamp Vendor. "
            "How can I help you? Please tell me which service you need."
        )

    # Short polite answers that need no greeting and no service question.
    if _has(text, "shukriya", "shukran", "thanks", "thank you", "mehrbani"):
        return "Koi baat nahi, khushi hui. Aur koi kaam ho to bataiye ga."
    if text.strip() in ("ok", "okay", "theek hai", "theek he", "acha", "acha ji", "ji", "han", "haan", "yes"):
        return "Ji theek hai. Bataiye, aur kya karna hai?"
    if _has(text, "allah hafiz", "khuda hafiz", "bye", "alvida"):
        return "Allah Hafiz, phir rabta karein. Hamqadam Printers hazir hai."

    # --- Pure Urdu replies, one service at a time ---
    if _has(text, "stamp", "e stamp", "e-stamp", "deed"):
        return (
            greet + "ji bilkul mil jayega. Bataiye, kis kaam ke liye stamp paper "
            "chahiye, aur kitne ka chahiye?"
        )
    if _has(text, "domicile"):
        return (
            greet + "ji domicile apply ho jayega. Aap apne documents ki tafseel "
            "bata dein, main aap ko batata hun ke kya kya chahiye."
        )
    if _has(text, "police", "clearance"):
        return (
            greet + "ji police clearance certificate apply ho jayega. "
            "Bataiye, aap ko kis mulk ke liye chahiye?"
        )
    if _has(text, "arm", "asla", "license", "licence", "licence"):
        # Arm licence and driving licence share the word licence in English,
        # so check the arm words first, then the driving words below.
        if _has(text, "arm", "asla", "weapon", "hathyar"):
            return (
                greet + "ji arm licence ka kaam ho jayega. Bataiye, renew karna hai, "
                "ya weapon change karna hai?"
            )
        return (
            greet + "ji driving licence ka kaam ho jayega. Bataiye, learner hai, "
            "renew karna hai, permanent banana hai, ya duplicate chahiye?"
        )
    if _has(text, "driving", "learner", "ltv", "htv", "motorcycle", "motorcar"):
        return (
            greet + "ji driving licence ka kaam ho jayega. Bataiye, aap ko kis type "
            "ka licence chahiye, learner, renew, permanent ya duplicate?"
        )
    if _has(text, "vehicle", "transfer", "gari", "gaari"):
        return (
            greet + "ji vehicle transfer ho jayega. Bataiye, gari kis ki hai, "
            "aur kis sheher ki hai?"
        )
    if _has(text, "nadra", "sahulat", "biometric"):
        return (
            greet + "ji e-Sahulat NADRA aur biometric ka kaam ho jayega. "
            "Bataiye, kis kaam ke liye biometric chahiye?"
        )
    if _has(text, "job", "apply", "online"):
        return (
            greet + "ji online apply ho jayega. Bataiye, kis job ya kis kaam ke liye "
            "apply karna hai?"
        )
    if _has(text, "application", "complaint", "darkhast", "shikayat"):
        return (
            greet + "ji application aur complaint likh di jayegi. Bataiye, kis bare "
            "mein likhni hai?"
        )
    if _has(text, "logo", "graphic", "design", "letterhead", "letter pad"):
        return (
            greet + "ji designing ho jayegi. Bataiye, aap ko logo chahiye, ya "
            "letterhead, ya koi aur design?"
        )
    if _has(text, "website", "web "):
        return (
            greet + "ji website design aur develop ho jayegi, A to Z. Bataiye, "
            "aap ki website kis kaam ke liye hai?"
        )
    if _has(text, "photo", "document", "edit", "scan", "scanning"):
        return (
            greet + "ji photo aur document editing aur scanning ho jayegi. "
            "Bataiye, kis document ka kaam hai?"
        )
    if _has(text, "translation", "tarjuma", "tarjama", "abroad"):
        return (
            greet + "ji professional translation ho jayegi. Bataiye, kis document "
            "ka tarjuma chahiye, aur kis zuban mein?"
        )
    if _has(text, "notar", "oath", "attestation", "attest"):
        return (
            greet + "ji notarization aur oath commissioner attestation ho jayegi. "
            "Bataiye, kis document ki attestation chahiye?"
        )
    if _has(text, "price", "fee", "charges", "kitne", "paisa", "rate"):
        return (
            greet + "price kaam par depend karta hai. Bataiye, aap ko kis service "
            "ki zaroorat hai, main aap ko sahi price bata dunga."
        )
    if _has(text, "address", "kahan", "location", "pata", "shop"):
        return (
            greet + "hamari shop ka pata hai: " + SHOP_ADDRESS + ". "
            "Shop " + SHOP_TIMING
        )
    if _has(text, "timing", "time", "khula", "band", "sunday"):
        return (
            greet + "shop " + SHOP_TIMING
        )
    if _has(text, "offer"):
        return (
            greet + "is waqt ki offer ke bare mein main shop se confirm kar ke "
            "aap ko batata hun. Bataiye, aap ko kis service ki zaroorat hai?"
        )

    # Fallback: polite, human, ask for details, never invent an answer.
    return (
        greet + "Hamqadam Printers and e Stamp Vendor me khush amdeed. "
        "Bataiye, kis kaam ke liye rabta kiya hai?"
    )


# ---------------------------------------------------------------------------
# Send a reply back through Meta
# ---------------------------------------------------------------------------

def send_whatsapp_message(to, body):
    """Send one text message to a client through the WhatsApp Cloud API.

    Returns True if Meta accepted it. If no token is set (local test),
    it only prints the reply and returns False - it never sends anything.
    """
    if not WHATSAPP_TOKEN:
        print("[test mode] No WHATSAPP_TOKEN set. Would send to", to, ":", body, flush=True)
        return False
    if not PHONE_NUMBER_ID:
        print("[error] PHONE_NUMBER_ID is not set.", flush=True)
        return False

    url = f"{GRAPH_URL}/{PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "text",
        "text": {"preview_url": False, "body": body},
    }
    response = requests.post(url, headers=headers, json=payload, timeout=30)
    print("Meta reply:", response.status_code, response.text[:300], flush=True)
    return response.status_code == 200


# ---------------------------------------------------------------------------
# Webhook routes
# ---------------------------------------------------------------------------

@app.route("/", methods=["GET"])
def home():
    """Simple check that the server is running, with the shop logo."""
    html = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" type="image/x-icon" href="/static/favicon.ico">
<link rel="shortcut icon" type="image/x-icon" href="/static/favicon.ico">
<title>Hamqadam Printers &amp; e Stamp Vendor</title>
<style>
body { font-family: Arial, Helvetica, sans-serif; max-width: 700px; margin: 40px auto; padding: 0 20px; color: #222; line-height: 1.6; text-align: center; }
img.logo { width: 220px; height: auto; }
</style>
</head>
<body>
<img class="logo" src="/static/logo.png" alt="Hamqadam Printers logo">
<h1>Hamqadam Printers &amp; e Stamp Vendor</h1>
<p>Hamqadam Printers WhatsApp agent is running.</p>
<p>Shop No. 4, near Secretariat Gate, Kacheri Road, Mardan.<br>
9am to 6pm, Monday to Saturday. Sunday closed.<br>
WhatsApp: +92 337 2154428</p>
<p><a href="/privacy">Privacy Policy</a></p>
</body>
</html>"""
    return html, 200, {"Content-Type": "text/html; charset=utf-8"}


@app.route("/privacy", methods=["GET"])
def privacy_policy():
    """Privacy Policy page for the Hamqadam Printers WhatsApp agent.

    Meta needs a public Privacy Policy URL to publish the app.
    Plain and short, in English.
    """
    html = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" type="image/x-icon" href="/static/favicon.ico">
<link rel="shortcut icon" type="image/x-icon" href="/static/favicon.ico">
<title>Privacy Policy - Hamqadam Printers &amp; e Stamp Vendor</title>
<style>
body { font-family: Arial, Helvetica, sans-serif; max-width: 700px; margin: 40px auto; padding: 0 20px; color: #222; line-height: 1.6; }
img.logo { width: 180px; height: auto; display: block; margin: 0 auto 10px; }
h1 { font-size: 26px; }
h2 { font-size: 18px; margin-top: 28px; }
p, li { font-size: 15px; }
</style>
</head>
<body>
<img class="logo" src="/static/logo.png" alt="Hamqadam Printers logo">
<h1>Privacy Policy</h1>
<p>Last updated: 2 December 2026</p>
<p>This Privacy Policy is for Hamqadam Printers &amp; e Stamp Vendor, Shop No. 4, near Secretariat Gate, Kacheri Road, Mardan, Khyber Pakhtunkhwa, Pakistan. Owner: Syed Abdur Rahman. WhatsApp: +92 337 2154428. Shop timing: 9am to 6pm, Monday to Saturday. Sunday closed.</p>

<h2>What we collect</h2>
<p>When you send us a message on WhatsApp, we receive your phone number and the content of your message. If you send us a document, photo, or voice message for a service, we receive that too. We do not collect any other information about you.</p>

<h2>How we use it</h2>
<p>We use your message only to reply to you and to provide the service you asked for, such as e stamp paper, domicile, police clearance, arm licence, driving licence, vehicle transfer, NADRA e-Sahulat, biometric, online applies, legal writing, graphics and logo design, website design, photo and document editing, scanning, translation, and notarisation. We do not use your information for any other purpose.</p>

<h2>Sharing</h2>
<p>We do not sell your information. We do not share it with anyone, except Meta and WhatsApp, because they deliver the messages between you and us. That is the only sharing, and only so your message can reach us and our reply can reach you.</p>

<h2>How long we keep it</h2>
<p>We keep your messages only as long as needed to complete your work and to answer any follow-up question about it. After that, we delete them when you ask us to.</p>

<h2>Ask for deletion</h2>
<p>If you want your messages or information deleted, send us a message on WhatsApp at +92 337 2154428 and ask for deletion, or visit our shop at Shop No. 4, near Secretariat Gate, Kacheri Road, Mardan. We will delete it.</p>

<h2>Contact us</h2>
<p>Hamqadam Printers &amp; e Stamp Vendor<br>
Shop No. 4, near Secretariat Gate, Kacheri Road, Mardan, Khyber Pakhtunkhwa, Pakistan<br>
WhatsApp: +92 337 2154428<br>
Timing: 9am to 6pm, Monday to Saturday. Sunday closed.</p>
</body>
</html>"""
    return html, 200, {"Content-Type": "text/html; charset=utf-8"}


@app.route("/webhook", methods=["GET"])
def verify_webhook():
    """Meta's check: GET /webhook?hub.mode=subscribe&hub.verify_token=...&hub.challenge=...

    If the secret word matches VERIFY_TOKEN, return the challenge back.
    If not, say no (403). This is how Meta knows this is really your server.
    """
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")
    if mode == "subscribe" and token and token == VERIFY_TOKEN:
        return challenge or "", 200
    return "Verification failed.", 403


@app.route("/webhook", methods=["POST"])
def receive_webhook():
    """Meta sends a client's message here.

    We read the sender and the message, write a reply, and send it back.
    We always answer 200 quickly, so Meta does not send the same message twice.
    """
    data = request.get_json(silent=True) or {}
    print("Incoming webhook:", json.dumps(data)[:1000], flush=True)

    try:
        entries = data.get("entry", [])
        for entry in entries:
            for change in entry.get("changes", []):
                value = change.get("value", {})
                for message in value.get("messages", []):
                    sender = message.get("from", "")
                    msg_type = message.get("type", "")
                    if msg_type == "text":
                        text = message.get("text", {}).get("body", "")
                    elif msg_type == "audio":
                        # Voice note: reply in text for now (see the note at the
                        # top of this file for how a real voice reply works).
                        text = "voice message"
                    else:
                        # Photo, document, sticker, etc: ask what they need.
                        text = ""
                    if not sender:
                        continue
                    if msg_type == "audio":
                        reply = (
                            "Aap ka voice message mil gaya hai. "
                            "Bataiye, kis kaam ke liye rabta kiya hai?"
                        )
                    else:
                        reply = generate_reply(text)
                    send_whatsapp_message(sender, reply)
    except Exception as error:  # noqa: BLE001 - never crash the webhook
        print("Error handling webhook:", error, flush=True)

    return jsonify({"status": "ok"}), 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)
