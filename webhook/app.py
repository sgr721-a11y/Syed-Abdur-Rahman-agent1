"""
Hamqadam Printers & e Stamp Vendor - WhatsApp Business webhook
Agent name: Syed Abdur Rahman. Backend: Muse.

What this file does, in plain words:
  1. Meta asks "is this really your server?" with a GET request.
     We check the secret word and answer back. That is the webhook check.
  2. When a client sends a WhatsApp message, Meta sends it here with a POST.
     We read who sent it and what they said.
  3. We write a polite reply in pure Urdu, like a human. A free AI
     (Gemini, key in GEMINI_API_KEY) writes a fresh reply for each
     message; if it is not available, the reply rules in this file
     answer instead, using ../agent-instructions.txt. Then we send the
     reply back through Meta.

Secrets are NEVER written in this file.
  - WHATSAPP_TOKEN: the Access Token from Meta. Read from the server settings.
  - VERIFY_TOKEN: a secret word you choose. It must match what you type
    in Meta > Configure Webhooks > Verify token.
  - PHONE_NUMBER_ID: the ID Meta gave for the Connected business number.
    Set it in the server settings too (see .env.example).

Voice messages:
  When a client sends a voice note, we first listen to it: we download
  the audio from Meta and the free AI writes down what the client said,
  so the reply answers their actual question, not just "got your voice
  message". Then we answer with a real voice message in Urdu: Gemini's
  own Urdu voice speaks the reply, in Urdu script, and we send it as
  an audio message. Only Gemini's voice is used, and only the male
  voice (Charon). No other voice, never a female voice. If Gemini's
  voice is not available, the same reply goes as text instead, so the
  client always gets an answer.
"""

import base64
import hashlib
import hmac
import json
import os
import random
import re
import shutil
import tempfile
import time
from datetime import datetime, timezone

import requests
from flask import Flask, jsonify, request

app = Flask(__name__)

# Settings - read from the server, never written here as secrets.
VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "")
WHATSAPP_TOKEN = os.environ.get("WHATSAPP_TOKEN", "")
PHONE_NUMBER_ID = os.environ.get("PHONE_NUMBER_ID", "1442990835572020")
# Meta app secret, for checking the X-Hub-Signature-256 header on
# incoming webhooks. If it is not set, the check is skipped (with a
# warning) so the webhook keeps working. Set it in the server settings
# when the app secret is available in Meta > App Settings > Basic.
APP_SECRET = os.environ.get("APP_SECRET", "")
# Free AI key (Google AI Studio, Gemini free tier). If it is not set, or the
# AI call fails for any reason, the reply rules below answer instead, so
# clients always get a reply.
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = "gemini-3.5-flash-lite"
GRAPH_URL = "https://graph.facebook.com/v22.0"
# Supabase Postgres connection string, for the persistent records
# (customers, requests, messages, approvals, orders). If it is not
# set, the agent works on memory alone, exactly as before.
DATABASE_URL = os.environ.get("DATABASE_URL", "")

# The boss (Haseena). Messages from this number are the boss talking to
# the agent, not a client. The agent asks the boss for prices and forwards
# the boss's questions and prices between boss and client.
BOSS_NUMBER = "923189423685"
BOSS_DISPLAY = "+92 318 9423685"
# Clients waiting for a price: client number -> {"service": str,
# "stage": "awaiting_boss", "awaiting_client",
# "awaiting_price_acceptance" or "awaiting_order_confirmation",
# "name": str, "message": str, "price": str}. This is the fast path
# for reads; every write is also saved to the database (see the
# persistent-storage section below), so the record survives restarts.
# If the database is unreachable, this memory alone is used, exactly
# as before.
PENDING_PRICES = {}

# Orders the boss confirmed: each is {"client": str, "name": str,
# "service": str, "price": str}. In memory for fast reads, and also
# saved to the database (orders table) when confirmed.
CONFIRMED_ORDERS = []

# Messages already answered, by their WhatsApp message id. Meta sends
# the same message again if our reply is slow, and without this the
# client would get the same reply two or three times. An id is recorded
# as soon as processing starts (so a fast re-delivery arriving while
# the first is still being worked on is skipped), and it is removed
# again if the reply send fails, so a retry after a failed send still
# gets an answer. Entries older than an hour are dropped.
SEEN_MESSAGES = {}


def _mark_seen(message_id):
    """Record that a message is being answered, so a Meta retry does not answer it again."""
    if not message_id:
        return
    now = time.time()
    for old_id in [mid for mid, when in SEEN_MESSAGES.items() if now - when > 3600]:
        SEEN_MESSAGES.pop(old_id, None)
    already = message_id in SEEN_MESSAGES
    SEEN_MESSAGES[message_id] = now
    if not already:
        # First sight of this id: also record it in the database, so
        # the dedupe survives a restart (whatsapp_message_id is unique
        # in the messages table).
        _db_save_seen(message_id)


def _unmark_seen(message_id):
    """Forget a message id, so a later retry is processed again.

    Used only when the reply send failed: the client never got an
    answer, so a Meta retry must not be skipped.
    """
    if message_id:
        SEEN_MESSAGES.pop(message_id, None)


# Conversation history, per sender number: a list of {"role": "user"/
# "assistant", "text": ...} turns, in order. Only the last 10 turns
# (20 messages: a user message and the reply to it) are kept, so the
# AI gets context without the prompt growing too large or slow. This
# is the fast path for reads; every turn is also saved to the database
# (messages table), so the history survives restarts. The boss's
# history is kept under BOSS_NUMBER in the same dict.
CONVERSATIONS = {}
MAX_HISTORY_TURNS = 10


def _add_turn(sender, role, text):
    """Append one turn to a sender's history, keeping the last 10.

    Empty text adds nothing. The list is trimmed to the last 10 turns
    (20 messages), so it never grows without bound. The turn is also
    saved to the database (messages table) when it is reachable.
    """
    if not sender or not (text or "").strip():
        return
    turns = CONVERSATIONS.setdefault(sender, [])
    turns.append({"role": role, "text": text})
    del turns[: max(0, len(turns) - MAX_HISTORY_TURNS * 2)]
    _db_save_turn(sender, role, text)


def _history_text(sender):
    """The conversation history as readable lines, for logging."""
    lines = []
    for turn in CONVERSATIONS.get(sender, []):
        who = "Client" if turn["role"] == "user" else "Assistant"
        lines.append(f"{who}: {turn['text']}")
    return "\n".join(lines)


def _history_contents(history):
    """Prior turns as Gemini multi-turn contents (user/model roles).

    Leading assistant turns are dropped, so the contents always start
    with a user turn, which the Gemini API requires.
    """
    contents = []
    started = False
    for turn in history or []:
        role = "user" if turn["role"] == "user" else "model"
        if not started and role != "user":
            continue
        started = True
        contents.append({"role": role, "parts": [{"text": turn["text"]}]})
    return contents


# Unique request ids for price approvals: HAM-PRICE-2026-0001,
# HAM-PRICE-2026-0002, and so on. The number continues from the
# highest id already in the database, so ids stay unique across
# restarts; the in-memory counter is the fallback when the database
# is unreachable.
_REQUEST_COUNTER = 0


def _next_request_id():
    """The next unique price-request id."""
    global _REQUEST_COUNTER
    db_max = _db_max_request_number()
    if db_max is not None and db_max >= _REQUEST_COUNTER:
        _REQUEST_COUNTER = db_max
    _REQUEST_COUNTER += 1
    return f"HAM-PRICE-2026-{_REQUEST_COUNTER:04d}"


# When the boss last messaged the agent (seconds since the epoch, or
# None if the boss has never messaged). WhatsApp only lets the agent
# send the boss a free-form message within 24 hours of the boss's last
# message; outside that window Meta rejects the delivery (error
# 131047). The agent checks this before asking the boss, instead of
# claiming the boss was asked when the message never arrived.
BOSS_LAST_SEEN = None


def _boss_window_open():
    """True only if the boss messaged the agent less than 24 hours ago."""
    if BOSS_LAST_SEEN is None:
        return False
    return (time.time() - BOSS_LAST_SEEN) < 24 * 3600


# ---------------------------------------------------------------------------
# Persistent storage (Supabase Postgres, free tier)
# ---------------------------------------------------------------------------
# The database keeps the records that the in-memory stores above lose
# on every restart: price requests, confirmed orders, answered message
# ids and conversation turns. The pattern is write-through: the
# in-memory store is still the fast path for every read, and every
# write is also saved to the database when it is reachable. If the
# database is not set up or is unreachable, the agent keeps working
# exactly as before on memory alone, and no reply ever fails because
# of the database. Tables: customers, requests, messages, approvals,
# orders (public schema, no row-level security; the agent talks to
# Postgres directly from the server).
#
# The exact column names of the Supabase tables are NOT assumed: the
# writers below read the real columns from information_schema and only
# use columns that actually exist, with common aliases for the same
# field (for example "customer_number" or "client_number"). A renamed
# column therefore only loses that one field, never the whole write.

try:
    import psycopg2
except ImportError:  # pragma: no cover - psycopg2 missing locally
    psycopg2 = None

_DB_COLUMNS_CACHE = {}
_DB_UNAVAILABLE_UNTIL = 0.0
_DB_REQUEST_MAX_QUERIED = False
_DB_RESTORE_ATTEMPTED = False


def _get_db_connection():
    """A Postgres connection, or None if the database is unavailable.

    Never raises. A failed connection is remembered for 60 seconds, so
    a dead database does not cost a 5-second timeout on every message.
    A new connection is used for each operation (serverless: no
    persistent pool), and the caller always closes it.
    """
    global _DB_UNAVAILABLE_UNTIL
    if not DATABASE_URL or psycopg2 is None:
        return None
    if time.time() < _DB_UNAVAILABLE_UNTIL:
        return None
    try:
        return psycopg2.connect(DATABASE_URL, connect_timeout=5)
    except Exception as error:  # noqa: BLE001 - any connect failure
        _DB_UNAVAILABLE_UNTIL = time.time() + 60
        print("DB connect failed:", error, flush=True)
        return None


def _db_table_columns(table):
    """The real columns of a table, cached for this process.

    Returns an empty set if the table or the database is unavailable.
    """
    if table in _DB_COLUMNS_CACHE:
        return _DB_COLUMNS_CACHE[table]
    cols = set()
    conn = _get_db_connection()
    if conn is not None:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = %s",
                    (table,),
                )
                cols = {row[0] for row in cur.fetchall()}
        except Exception as error:  # noqa: BLE001 - never break a reply
            print(f"DB columns check failed ({table}):", error, flush=True)
        finally:
            try:
                conn.close()
            except Exception:
                pass
    _DB_COLUMNS_CACHE[table] = cols
    return cols


def _pick_column(cols, *names):
    """The first of `names` that is a real column, or None."""
    for name in names:
        if name in cols:
            return name
    return None


def _db_run(table, work):
    """Run `work(cursor)` on a fresh connection and commit.

    Returns True on success, False on any failure. Never raises: a
    database failure is logged and the caller carries on in memory.
    """
    conn = _get_db_connection()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            work(cur)
        conn.commit()
        return True
    except Exception as error:  # noqa: BLE001 - never break a reply
        print(f"DB write failed ({table}):", error, flush=True)
        try:
            conn.rollback()
        except Exception:
            pass
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _db_save_seen(message_id):
    """Record an answered message id in the messages table.

    whatsapp_message_id is unique there, so a duplicate is ignored -
    this is the database-level dedupe. Returns True on success.
    """
    if not message_id:
        return False
    cols = _db_table_columns("messages")
    if not cols:
        return False
    id_col = _pick_column(cols, "whatsapp_message_id", "message_id")
    if not id_col:
        return False

    def work(cur):
        cur.execute(
            f"SELECT 1 FROM messages WHERE {id_col} = %s", (message_id,)
        )
        if cur.fetchone():
            return
        columns = [id_col]
        params = [message_id]
        if "created_at" in cols:
            columns.append("created_at")
            params.append(datetime.now(timezone.utc))
        placeholders = ", ".join(["%s"] * len(columns))
        cur.execute(
            f"INSERT INTO messages ({', '.join(columns)}) "
            f"VALUES ({placeholders})",
            params,
        )

    return _db_run("messages", work)


def _db_save_turn(sender, role, text):
    """Save one conversation turn to the messages table."""
    if not sender or not (text or "").strip():
        return False
    cols = _db_table_columns("messages")
    if not cols:
        return False
    sender_col = _pick_column(
        cols, "sender", "sender_number", "phone_number", "from_number"
    )
    text_col = _pick_column(cols, "text", "body", "message")
    if not sender_col or not text_col:
        return False
    role_col = _pick_column(cols, "role", "sender_type")
    values = {sender_col: sender, text_col: text}
    if role_col:
        values[role_col] = role
    if "created_at" in cols:
        values["created_at"] = datetime.now(timezone.utc)

    def work(cur):
        columns = list(values.keys())
        placeholders = ", ".join(["%s"] * len(columns))
        cur.execute(
            f"INSERT INTO messages ({', '.join(columns)}) "
            f"VALUES ({placeholders})",
            list(values.values()),
        )

    return _db_run("messages", work)


def _db_save_customer(client_number, name):
    """Record a customer in the customers table (insert or refresh)."""
    if not client_number:
        return False
    cols = _db_table_columns("customers")
    if not cols:
        return False
    number_col = _pick_column(
        cols, "phone_number", "number", "client_number", "client"
    )
    if not number_col:
        return False
    name_col = _pick_column(cols, "name", "customer_name")
    now = datetime.now(timezone.utc)

    def work(cur):
        cur.execute(
            f"SELECT 1 FROM customers WHERE {number_col} = %s",
            (client_number,),
        )
        if cur.fetchone():
            if "last_seen" in cols:
                cur.execute(
                    f"UPDATE customers SET last_seen = %s "
                    f"WHERE {number_col} = %s",
                    (now, client_number),
                )
            return
        columns = [number_col]
        params = [client_number]
        if name_col:
            columns.append(name_col)
            params.append(name or "")
        if "first_seen" in cols:
            columns.append("first_seen")
            params.append(now)
        if "last_seen" in cols:
            columns.append("last_seen")
            params.append(now)
        placeholders = ", ".join(["%s"] * len(columns))
        cur.execute(
            f"INSERT INTO customers ({', '.join(columns)}) "
            f"VALUES ({placeholders})",
            params,
        )

    return _db_run("customers", work)


def _db_update_customer_name(client_number, new_name):
    """Update one customer's name in the customers table.

    Used when the boss corrects a name: the new name must be saved,
    not just the old one. Returns True on success. Never raises.
    """
    if not client_number or not (new_name or "").strip():
        return False
    cols = _db_table_columns("customers")
    if not cols:
        return False
    number_col = _pick_column(
        cols, "phone_number", "number", "client_number", "client"
    )
    name_col = _pick_column(cols, "name", "customer_name")
    if not number_col or not name_col:
        return False

    def work(cur):
        cur.execute(
            f"UPDATE customers SET {name_col} = %s "
            f"WHERE {number_col} = %s",
            (new_name.strip(), client_number),
        )

    return _db_run("customers", work)


def _db_save_request(client_number, entry):
    """Save one pending price request to the requests table.

    Insert or update by request_id. Returns True on success.
    """
    if not entry or not entry.get("request_id"):
        return False
    cols = _db_table_columns("requests")
    if not cols or "request_id" not in cols:
        return False
    now = datetime.now(timezone.utc)
    values = {}
    col = _pick_column(
        cols, "customer_number", "client_number", "client", "phone_number"
    )
    if col:
        values[col] = client_number
    col = _pick_column(cols, "customer_name", "name")
    if col:
        values[col] = entry.get("name") or ""
    col = _pick_column(cols, "service")
    if col:
        values[col] = entry.get("service") or ""
    col = _pick_column(cols, "stage", "status")
    if col:
        values[col] = entry.get("stage") or ""
    col = _pick_column(cols, "message", "customer_message")
    if col:
        values[col] = entry.get("message") or ""
    col = _pick_column(cols, "price")
    if col:
        values[col] = entry.get("price") or ""
    col = _pick_column(cols, "boss_wamid")
    if col:
        values[col] = entry.get("boss_wamid")
    col = _pick_column(cols, "boss_delivery_failed")
    if col:
        values[col] = bool(entry.get("boss_delivery_failed"))
    if not values:
        return False

    def work(cur):
        cur.execute(
            "SELECT 1 FROM requests WHERE request_id = %s",
            (entry["request_id"],),
        )
        if cur.fetchone():
            assignments = ", ".join(f"{c} = %s" for c in values.keys())
            params = list(values.values())
            if "updated_at" in cols:
                assignments += ", updated_at = %s"
                params.append(now)
            params.append(entry["request_id"])
            cur.execute(
                f"UPDATE requests SET {assignments} WHERE request_id = %s",
                params,
            )
        else:
            columns = ["request_id"] + list(values.keys())
            params = [entry["request_id"]] + list(values.values())
            if "created_at" in cols:
                columns.append("created_at")
                params.append(now)
            if "updated_at" in cols:
                columns.append("updated_at")
                params.append(now)
            placeholders = ", ".join(["%s"] * len(columns))
            cur.execute(
                f"INSERT INTO requests ({', '.join(columns)}) "
                f"VALUES ({placeholders})",
                params,
            )

    return _db_run("requests", work)


def _db_sync_pending(client_number):
    """Save the current in-memory entry for a client to the database."""
    entry = PENDING_PRICES.get(client_number)
    if entry:
        _db_save_request(client_number, entry)


def _db_close_request(request_id, final_stage):
    """Mark a request closed in the requests table.

    final_stage is "confirmed", "declined" or "failed". The row is
    kept, so the record survives; only the stage changes.
    """
    if not request_id:
        return False
    cols = _db_table_columns("requests")
    if not cols or "request_id" not in cols:
        return False
    stage_col = _pick_column(cols, "stage", "status")
    if not stage_col:
        return False
    now = datetime.now(timezone.utc)

    def work(cur):
        if "updated_at" in cols:
            cur.execute(
                f"UPDATE requests SET {stage_col} = %s, updated_at = %s "
                "WHERE request_id = %s",
                (final_stage, now, request_id),
            )
        else:
            cur.execute(
                f"UPDATE requests SET {stage_col} = %s WHERE request_id = %s",
                (final_stage, request_id),
            )

    return _db_run("requests", work)


def _db_save_order(order):
    """Save one confirmed order to the orders table."""
    if not order:
        return False
    cols = _db_table_columns("orders")
    if not cols:
        return False
    values = {}
    col = _pick_column(cols, "request_id")
    if col and order.get("request_id"):
        values[col] = order["request_id"]
    col = _pick_column(
        cols, "client", "client_number", "customer_number", "phone_number"
    )
    if col:
        values[col] = order.get("client") or ""
    col = _pick_column(cols, "name", "customer_name")
    if col:
        values[col] = order.get("name") or ""
    col = _pick_column(cols, "service")
    if col:
        values[col] = order.get("service") or ""
    col = _pick_column(cols, "price")
    if col:
        values[col] = order.get("price") or ""
    if "created_at" in cols:
        values["created_at"] = datetime.now(timezone.utc)
    if not values:
        return False

    def work(cur):
        columns = list(values.keys())
        placeholders = ", ".join(["%s"] * len(columns))
        cur.execute(
            f"INSERT INTO orders ({', '.join(columns)}) "
            f"VALUES ({placeholders})",
            list(values.values()),
        )

    return _db_run("orders", work)


def _db_max_request_number():
    """The highest price-request number already in the database.

    Queried at most once per process; after that the in-memory
    counter is authoritative. Returns None if the database is
    unavailable or has no requests.
    """
    global _DB_REQUEST_MAX_QUERIED
    if _DB_REQUEST_MAX_QUERIED:
        return None
    _DB_REQUEST_MAX_QUERIED = True
    conn = _get_db_connection()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT MAX(CAST(substring(request_id FROM '[0-9]+$') "
                "AS INTEGER)) FROM requests "
                "WHERE request_id LIKE 'HAM-PRICE-2026-%'"
            )
            row = cur.fetchone()
        if row and row[0] is not None:
            return int(row[0])
        return None
    except Exception as error:  # noqa: BLE001 - never break a reply
        print("DB request-id check failed:", error, flush=True)
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _db_restore_state():
    """Load open requests and confirmed orders from the database.

    Runs at most once per process, and only when the in-memory stores
    are empty (a fresh start after a restart or redeploy). Never
    raises: any failure is logged and the agent carries on with empty
    in-memory state.
    """
    global _DB_RESTORE_ATTEMPTED
    if _DB_RESTORE_ATTEMPTED:
        return
    _DB_RESTORE_ATTEMPTED = True
    if PENDING_PRICES or CONFIRMED_ORDERS:
        return
    cols = _db_table_columns("requests")
    if not cols or "request_id" not in cols:
        return
    conn = _get_db_connection()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            number_col = _pick_column(
                cols, "customer_number", "client_number", "client",
                "phone_number",
            )
            name_col = _pick_column(cols, "customer_name", "name")
            service_col = _pick_column(cols, "service")
            stage_col = _pick_column(cols, "stage", "status")
            message_col = _pick_column(cols, "message", "customer_message")
            price_col = _pick_column(cols, "price")
            wamid_col = _pick_column(cols, "boss_wamid")
            failed_col = _pick_column(cols, "boss_delivery_failed")
            select_cols = ["request_id"]
            for c in (
                number_col, name_col, service_col, stage_col,
                message_col, price_col, wamid_col, failed_col,
            ):
                if c:
                    select_cols.append(c)
            sql = f"SELECT {', '.join(select_cols)} FROM requests"
            if stage_col:
                sql += (
                    f" WHERE {stage_col} NOT IN ('confirmed', 'declined', "
                    "'cancelled', 'failed')"
                )
            sql += " ORDER BY request_id DESC LIMIT 50"
            cur.execute(sql)
            for row in cur.fetchall():
                values = dict(zip(select_cols, row))
                number = values.get(number_col) if number_col else None
                if not number:
                    continue
                PENDING_PRICES[number] = {
                    "request_id": values.get("request_id"),
                    "service": values.get(service_col) if service_col else "",
                    "stage": values.get(stage_col) if stage_col else "awaiting_boss",
                    "name": values.get(name_col) if name_col else "",
                    "message": values.get(message_col) if message_col else "",
                    "price": values.get(price_col) if price_col else "",
                    "boss_wamid": values.get(wamid_col) if wamid_col else None,
                    "boss_delivery_failed": (
                        bool(values.get(failed_col)) if failed_col else False
                    ),
                }
            if PENDING_PRICES:
                print(
                    f"DB restore: {len(PENDING_PRICES)} open requests loaded.",
                    flush=True,
                )
            # Confirmed orders, most recent first.
            order_cols = _db_table_columns("orders")
            if order_cols:
                o_client = _pick_column(
                    order_cols, "client", "client_number",
                    "customer_number", "phone_number",
                )
                o_name = _pick_column(order_cols, "name", "customer_name")
                o_service = _pick_column(order_cols, "service")
                o_price = _pick_column(order_cols, "price")
                o_select = []
                for c in (o_client, o_name, o_service, o_price):
                    if c:
                        o_select.append(c)
                if o_select:
                    o_sql = f"SELECT {', '.join(o_select)} FROM orders"
                    if "created_at" in order_cols:
                        o_sql += " ORDER BY created_at DESC LIMIT 50"
                    else:
                        o_sql += " LIMIT 50"
                    cur.execute(o_sql)
                    for row in cur.fetchall():
                        o_values = dict(zip(o_select, row))
                        CONFIRMED_ORDERS.append({
                            "client": o_values.get(o_client) if o_client else "",
                            "name": o_values.get(o_name) if o_name else "",
                            "service": o_values.get(o_service) if o_service else "",
                            "price": o_values.get(o_price) if o_price else "",
                        })
                    if CONFIRMED_ORDERS:
                        print(
                            f"DB restore: {len(CONFIRMED_ORDERS)} confirmed "
                            "orders loaded.",
                            flush=True,
                        )
    except Exception as error:  # noqa: BLE001 - never break a reply
        print("DB restore failed:", error, flush=True)
    finally:
        try:
            conn.close()
        except Exception:
            pass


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
    text = (text or "").lower()
    # "hi" must be a whole word: the substring check would wrongly match
    # inside Roman Urdu words like "nahi".
    return _has(
        text, "salam", "assalam", "aoa", "a.o.a", "adab",
        "hello", "hey", "salaam",
    ) or "hi" in text.split()


def _strip_unwanted_greeting(reply, client_text):
    """Remove a greeting the AI added when the client did not greet.

    The AI is told to greet only when the client greeted, but it
    sometimes greets anyway. The client then gets a generic greeting
    instead of an answer, which looks unprofessional.
    """
    if _is_greeting(client_text or ""):
        return reply
    text = (reply or "").strip()
    for greeting in (
        "Walaikum Assalam,", "Walaikum Assalam", "Wa Alaikum Assalam,",
        "Assalam-o-Alaikum,", "Assalam-o-Alaikum", "Walaikum Salam,",
        "وعلیکم السلام", "السلام علیکم",
    ):
        if text.lower().startswith(greeting.lower()):
            text = text[len(greeting):].strip()
            break
    return text


def _is_english(text):
    """True if the client wrote in English, not Roman Urdu."""
    text = (text or "").strip().lower()
    roman_urdu = _has(
        text, "kya", "hai", "chahiye", "karna", "bata", "mujhe",
        "kaise", "kis", "kab", "kahan", "salam", "assalam",
    )
    return (not roman_urdu) and (
        _has(
            text, "price", "where", "timing", "open", "address", "location",
            "how much", "hello",
        )
        or "hi" in text.split()
    )


def _service_name(text):
    """Name the service the client is asking about, in plain words."""
    text = (text or "").lower()
    # New services, checked first: "sponsorship affidavit" must not
    # fall through to plain "e stamp paper", and "MOFA"/"HEC"
    # attestation must not be swallowed by the generic "attestation"
    # branch below. "hec" is matched on a word boundary, because the
    # substring "hec" is inside "check".
    if _has(text, "apostille"):
        return "apostille"
    if _has(text, "mofa"):
        return "MOFA attestation"
    if re.search(r"\bhec\b", text):
        return "HEC attestation"
    if _has(text, "sponsor", "sponsorship", "affidavit", "halafnama"):
        return "stamp paper (sponsorship affidavit / sponsor letter)"
    if _has(text, "stamp", "e stamp", "e-stamp", "deed"):
        return "e stamp paper"
    if _has(text, "domicile"):
        return "domicile"
    if _has(text, "police", "clearance"):
        return "police clearance certificate"
    if _has(text, "arm", "asla", "weapon", "hathyar"):
        return "arm licence"
    if _has(text, "driving", "learner", "ltv", "htv", "motorcycle", "motorcar", "license", "licence"):
        return "driving licence"
    if _has(text, "vehicle", "transfer", "gari", "gaari"):
        return "vehicle transfer"
    if _has(text, "nadra", "sahulat", "biometric"):
        return "NADRA e-Sahulat / biometric"
    if _has(text, "job", "apply", "online"):
        return "online apply"
    if _has(text, "application", "complaint", "darkhast", "shikayat"):
        return "application / complaint"
    if _has(text, "logo", "graphic", "design", "letterhead", "letter pad"):
        return "designing"
    if _has(text, "website", "web "):
        return "website"
    if _has(text, "photo", "document", "edit", "scan", "scanning"):
        return "photo / document editing"
    if _has(text, "translation", "tarjuma", "tarjama", "abroad"):
        return "translation"
    if _has(text, "notar", "oath", "attestation", "attest"):
        return "notarisation / attestation"
    return "is service"


def _is_price_question(text):
    """True if the client is asking for a price.

    Clients ask in many ways: "price kya hai", "kitna lagega", "kharcha
    kitna hai", "kitni fee hai", "total kitna hoga". All of those must
    reach the boss, so the word list is deliberately wide. Clients also
    ask in Urdu script ("ڈومیسائل کتنے پیسے پر بناتی ہو"), so the Urdu
    words are checked too. Lower-casing does not change Urdu script.
    """
    return _has(
        (text or "").lower(), "price", "fee", "charges", "kitn",
        "pais", "rate", "cost", "kimat", "qeemat", "qimat", "kharc",
        "lagega", "lagay", "amount", "total", "bill", "daam", "mol",
        "قیمت", "کتنے", "کتنا", "کتنی", "پیسے", "فیس", "خرچہ", "خرچ",
        "روپے", "چارج",
    )


def _is_concession_question(text):
    """True if the client is asking for a discount or concession.

    A concession is a boss decision, like a price, so it must reach
    the boss. Clients ask in Roman Urdu ("discount milega?", "thoda
    kam kar dein") and in Urdu script ("رعایت"). "kam" alone is not
    enough, because it appears in other sentences, so the check uses
    discount words and "kam" only with a price word.
    """
    low = (text or "").lower()
    if _has(
        low, "discount", "concession", "riayat", "sasta", "thoda kam",
        "thoda kum", "kam kar", "kum kar", "رعایت", "کم کر", "سستا",
    ):
        return True
    return _has(low, "rate kam", "price kam", "paise kam", "paisay kam")


def _is_complaint(text):
    """True if the client is complaining that their work is not done.

    Complaint words are about the work being late, wrong, or not
    done at all. A bare "kab hoga" / "kab milega" about a price is a
    follow-up, not a complaint, so those words alone do not count.
    "late" and "der" are only matched with "ho", because "late" is
    inside "translate" and "der" is inside "order".
    """
    low = (text or "").lower()
    return _has(
        low, "kaam nahi hua", "abhi tak nahi", "pareshani", "pareshan",
        "shikayat", "shikayet", "complaint", "naraaz", "naraz",
        "tang aa gaya", "tang aagaya", "tang aa gaye", "ghalat", "wrong",
        "late ho", "der ho", "kaam nahi mila", "nahi mila", "kaam nahi",
        "kaam late", "kaam der",
    )


def _stage_in_plain_words(stage):
    """A pending stage, in plain words the client understands."""
    return {
        "awaiting_boss": "price ki confirmation ka intezar hai",
        "awaiting_price_acceptance": "aap ke jawab ka intezar hai",
        "awaiting_client": "aap ke jawab ka intezar hai",
        "awaiting_order_confirmation": "confirmation ka intezar hai",
    }.get(stage or "", "process mein hai")


def _looks_like_price(text):
    """True if the boss's message looks like a price, not a question.

    A price is a short message that contains a number (5000, Rs 5000,
    5 hazar), or a price word. Anything longer, or without a number,
    is a message to answer, not a price to forward. This stops the
    agent treating the boss's questions and comments as prices and
    telling the boss the same canned line again and again.
    """
    text = (text or "").strip()
    if not text or len(text) > 40:
        return False
    low = text.lower()
    if any(ch.isdigit() for ch in text):
        return True
    return _has(low, "rs", "rupay", "rupees", "hazar", "thousand", "free", "muft")


def _extract_price(boss_text):
    """The price number in the boss's message, or None.

    The boss may give the price with a request id, in a longer
    sentence: "Request HAM-PRICE-2026-0001 ka price 2500 approved
    hai." The request id contains digits too, so it is removed first;
    the first remaining number is the price. A short message like
    "5000" or "Rs 5000" returns itself. Returns None when no number
    is left.
    """
    text = (boss_text or "").strip()
    if not text:
        return None
    text = re.sub(r"HAM-PRICE-2026-\d{4}", "", text, flags=re.IGNORECASE)
    match = re.search(r"(Rs\.?\s*)?(\d[\d,]*)", text, re.IGNORECASE)
    if not match:
        return None
    price = ((match.group(1) or "") + match.group(2)).strip()
    return price or None


def _is_acceptance(text):
    """True if the client accepts the price / confirms the order.

    The agent has just asked "Kya aap order confirm karna chahenge?",
    so a bare yes, or "confirm", or "order karo", means yes.
    """
    text = (text or "").strip().lower()
    return text in (
        "ji", "han", "haan", "yes", "confirm", "confirmed", "order karo",
        "order confirm", "theek hai", "pakka", "kar do", "done", "ok",
        "okay", "chahiye", "le lunga", "le loonga", "proceed", "haan ji",
    ) or _has(
        text, "confirm kar", "order karo", "kar do", "proceed",
        "le lunga", "le loonga",
    )


def _is_decline(text):
    """True if the client declines the price / does not want the order."""
    text = (text or "").strip().lower()
    return text in (
        "nahi", "no", "nahi chahiye", "mehnga hai", "mehenga hai",
        "soch kar batata hun", "soch kar bataunga", "baad mein",
        "nahi lena", "nahi karna",
    ) or _has(text, "mehnga", "mehenga", "nahi chahiye", "soch kar")


def _is_boss_confirmation(text):
    """True if the boss confirms something with a short affirmative.

    Used both for confirming an order and for acknowledging a request
    while a price is still being worked out. "ok" is checked as a whole
    word, so it does not match inside words like "book". Trailing
    punctuation (".", "!", "?") is ignored, so "Theek hai." counts
    the same as "Theek hai".
    """
    text = (text or "").strip().lower().rstrip(".!?").strip()
    if text in (
        "ok", "okay", "confirm", "confirmed", "done", "pakka", "theek hai",
        "ji", "han", "haan", "yes", "order confirm", "ho gaya", "kar do",
        "confirm kar do", "acha", "theek", "bilkul",
    ):
        return True
    if len(text) <= 25 and _has(text, "confirm"):
        return True
    return "ok" in text.split()


def _is_bare_affirmative(text):
    """True if the message is just a short yes/ok, naming nothing.

    Such a message is ambiguous unless exactly one request is waiting
    for the boss to confirm it. A request id or a client number in
    the message names what it confirms, so that is not bare.
    """
    text = (text or "").strip()
    if not _is_boss_confirmation(text):
        return False
    if re.search(r"HAM-PRICE-2026-\d{4}", text, re.IGNORECASE):
        return False
    if re.search(r"(?:\+?92|0)?3\d{9}", text):
        return False
    return len(text) <= 25


def _handle_boss_correction(boss_text):
    """Detect and apply a name correction from the boss.

    Matches "Is customer ka naam Ahmed nahi, Ahmad hai", "naam Ahmed
    nahi Ahmad hai", "client ka naam X nahi, Y hai". Returns
    (True, old, new) when a matching record was found and updated,
    (False, old, new) when a correction was given but no record
    matches that name, and (False, None, None) when no correction was
    given at all. The name is only claimed correct after the update
    succeeds; the previous name stays in the requests table's message
    field as the audit trail.
    """
    text = (boss_text or "").strip()
    if not text:
        return False, None, None
    low = text.lower()
    if "naam" not in low and "name" not in low:
        return False, None, None
    match = re.search(
        r"\bnaam\s+(.+?)\s+nahi[,\s]+(.+?)\s+(?:hai|hy|h)\b",
        text, re.IGNORECASE,
    )
    if not match:
        match = re.search(
            r"\bname\s+(.+?)\s+(?:is\s+)?not\s+(.+?)\s*$",
            text, re.IGNORECASE,
        )
        if not match:
            return False, None, None
        old_name = match.group(1).strip().strip(".,!?'\"")
        new_name = match.group(2).strip().strip(".,!?'\"")
    else:
        old_name = match.group(1).strip().strip(".,!?'\"")
        new_name = match.group(2).strip().strip(".,!?'\"")
    if not old_name or not new_name or old_name.lower() == new_name.lower():
        return False, None, None

    # Find the customer by the old name, in the pending requests and
    # the confirmed orders. The match is case-insensitive and may be
    # the full name or the name as written in the record.
    def _name_matches(record_name, wanted):
        record = (record_name or "").strip().lower()
        want = wanted.strip().lower()
        return bool(record) and (record == want or want in record)

    numbers = []
    for number, entry in PENDING_PRICES.items():
        if _name_matches(entry.get("name"), old_name):
            numbers.append(number)
    for order in CONFIRMED_ORDERS:
        if _name_matches(order.get("name"), old_name):
            if order.get("client") not in numbers:
                numbers.append(order.get("client"))
    if len(numbers) != 1:
        # No record, or more than one: do not guess which customer.
        return False, old_name, new_name
    number = numbers[0]
    entry = PENDING_PRICES.get(number)
    if entry is not None:
        entry["name"] = new_name
        _db_sync_pending(number)
    for order in CONFIRMED_ORDERS:
        if order.get("client") == number:
            order["name"] = new_name
    _db_update_customer_name(number, new_name)
    return True, old_name, new_name


def _classify_boss_message(boss_text, pending_count):
    """Classify one boss message, so it is routed by what it is.

    Categories:
      "command_pending" - the boss asks what is pending.
      "command_orders" - the boss asks for the confirmed orders.
      "command_today" - the boss asks for today's summary.
      "command_week" - the boss asks for the week's summary.
      "command_customer" - the boss asks what a customer said.
      "price" - a short message with a number, while a client waits.
      "confirmation" - a short affirmative (ok, confirm, done).
      "question" - it asks something ("?" or a question word).
      "general" - everything else: a comment, an instruction in other
        words, an acknowledgement. A general message is never a price
        and is never forwarded to a client.
    Commands are checked first, because they are explicit. A price is
    only a price when a request is actually pending; a bare number
    with nothing pending is general, not a price.
    """
    low = (boss_text or "").lower()
    if _has(
        low, "pending", "approvals", "approval", "waiting",
        "wait kar", "kaun wait", "kis ki price", "list",
    ):
        return "command_pending"
    if _has(
        low, "confirmed orders", "orders list", "show orders",
        "order list", "kitne orders",
    ):
        return "command_orders"
    if _has(low, "week", "hafta", "hafte", "is hafte", "this week"):
        return "command_week"
    # "aj" is the common Roman Urdu spelling of "aaj". It is checked
    # as a whole word, because "aj" as a substring would match inside
    # other words. A business count question ("kitne clients") is a
    # today question too, so it is answered from the record instead of
    # being forwarded to a client as if the boss were asking the client.
    if (
        _has(low, "aaj", "today", "aaj ki", "inquiries", "inquiry")
        or "aj" in low.split()
        or _has(
            low, "kitne clients", "kitne client", "kitne customers",
            "kitne customer", "kitne orders", "kitne order",
            "how many clients", "how many customers", "how many orders",
        )
    ):
        return "command_today"
    if _has(
        low, "customer ne kya kaha", "kya kaha", "kya bola", "what did",
        "conversation", "summary",
    ):
        return "command_customer"
    # A price given with a request id is a price even in a long
    # message: "Request HAM-PRICE-2026-0001 ka price 2500 approved
    # hai." The id names the request, so there is no ambiguity, and
    # the number is extracted by _extract_price, not forwarded whole.
    if re.search(r"HAM-PRICE-2026-\d{4}", boss_text, re.IGNORECASE):
        remaining = re.sub(
            r"HAM-PRICE-2026-\d{4}", "", boss_text, flags=re.IGNORECASE
        )
        if re.search(r"\d", remaining):
            return "price"
    if pending_count > 0 and _looks_like_price(boss_text):
        return "price"
    if _is_boss_confirmation(boss_text):
        return "confirmation"
    if ("?" in (boss_text or "")) or _has(
        low, "kya", "kitne", "kis", "kab", "kahan", "kaun", "konsa", "kin",
    ):
        return "question"
    return "general"


def _pending_list_text():
    """The pending price approvals, for the boss to see.

    Each line carries its request id, so the boss can answer with the
    id and the agent matches the right request.
    """
    if not PENDING_PRICES:
        return "Koi price request pending nahi hai."
    lines = ["Pending price approvals:"]
    for number, entry in PENDING_PRICES.items():
        request_id = entry.get("request_id", "")
        lines.append(
            f"- {request_id + ' ' if request_id else ''}"
            f"{entry.get('name') or 'Client'} +{number}: "
            f"{entry['service']} ({entry['stage']})"
        )
    return "\n".join(lines)


def _daily_summary():
    """Today's business numbers from the real records.

    Returns {"inquiries": N, "pending": N, "confirmed": N,
    "by_service": {service: count}}. Pending and confirmed come from
    the live in-memory records. The inquiry count and the per-service
    breakdown come from today's requests in the database when it is
    reachable; otherwise they come from the in-memory records. If
    there are no records at all, every count is zero. Never raises:
    a database failure leaves the in-memory numbers in place.
    """
    by_service = {}
    for entry in list(PENDING_PRICES.values()):
        service = (entry.get("service") or "other").strip() or "other"
        by_service[service] = by_service.get(service, 0) + 1
    for order in CONFIRMED_ORDERS:
        service = (order.get("service") or "other").strip() or "other"
        by_service[service] = by_service.get(service, 0) + 1
    inquiries = len(PENDING_PRICES) + len(CONFIRMED_ORDERS)
    conn = _get_db_connection()
    if conn is not None:
        try:
            with conn.cursor() as cur:
                today = datetime.now(timezone.utc).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                req_cols = _db_table_columns("requests")
                if req_cols and "created_at" in req_cols:
                    cur.execute(
                        "SELECT COUNT(*) FROM requests "
                        "WHERE created_at >= %s",
                        (today,),
                    )
                    row = cur.fetchone()
                    if row and row[0] is not None:
                        inquiries = int(row[0])
                    svc_col = _pick_column(req_cols, "service")
                    if svc_col:
                        cur.execute(
                            f"SELECT {svc_col}, COUNT(*) FROM requests "
                            "WHERE created_at >= %s "
                            f"GROUP BY {svc_col}",
                            (today,),
                        )
                        by_service = {}
                        for svc, count in cur.fetchall():
                            key = (svc or "other").strip() or "other"
                            by_service[key] = int(count)
        except Exception as error:  # noqa: BLE001 - never break a reply
            print("DB daily summary failed:", error, flush=True)
        finally:
            try:
                conn.close()
            except Exception:
                pass
    return {
        "inquiries": inquiries,
        "pending": len(PENDING_PRICES),
        "confirmed": len(CONFIRMED_ORDERS),
        "by_service": by_service,
    }


def _summary_text(heading):
    """The business summary, for the boss.

    Counts and lists come from the pending requests and confirmed
    orders stored in this server's memory, with today's inquiry count
    and a per-service breakdown from _daily_summary. The records are
    also saved in the database (Supabase), so they survive restarts;
    after a restart the open requests and confirmed orders are loaded
    back from the database.
    """
    summary = _daily_summary()
    lines = [
        heading,
        f"Inquiries: {summary['inquiries']}",
        f"Pending requests: {summary['pending']}",
        f"Confirmed orders: {summary['confirmed']}",
    ]
    if summary["by_service"]:
        lines.append("Service-wise:")
        for service, count in sorted(summary["by_service"].items()):
            lines.append(f"- {service}: {count}")
    lines.append("")
    lines.append(_pending_list_text())
    lines.append("")
    lines.append(_orders_list_text())
    lines.append("")
    lines.append(
        "Ye un requests ka record hai jo abhi pending ya confirmed "
        "hain. Poori history database mein mehfooz hai."
    )
    return "\n".join(lines)


def _orders_list_text():
    """The confirmed orders, for the boss to see."""
    if not CONFIRMED_ORDERS:
        return "Abhi koi confirmed order nahi hai."
    lines = ["Confirmed orders:"]
    for order in CONFIRMED_ORDERS:
        lines.append(
            f"- {order.get('name') or 'Client'} +{order['client']}: "
            f"{order['service']} - {order['price']}"
        )
    return "\n".join(lines)


def generate_reply(text):
    """Write the agent's reply for one client message.

    `text` is the client's message, in lower case. The reply is in Urdu,
    unless the client clearly wrote in English - then it is in simple English.
    One question at a time, never a long list. "Walaikum Assalam" is used
    only when the client greeted in this very message, never otherwise.
    """
    text = (text or "").strip().lower()
    english = _is_english(text)

    # Greet only if the client greeted in this message.
    greet = "Walaikum Assalam, " if _is_greeting(text) else ""

    if english:
        if text.strip() in ("yes", "yeah", "yep", "yes please"):
            return "Sure, the boss's number is +92 318 9423685. You can call him directly."
        if _has(text, "boss", "owner"):
            return (
                greet + "the boss's number is +92 318 9423685. "
                "You can call him directly."
            )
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
    # A bare yes usually answers the agent's own question, "Kya boss ka
    # number chahiye?", so share the boss's number.
    if text.strip() in ("ji", "han", "haan", "yes", "haan ji", "ji haan", "de do", "de dein", "chahiye", "haan chahiye", "ji chahiye"):
        return (
            "Ji, boss ka number ye hai: +92 318 9423685. "
            "Aap is number par rabta kar ke boss se baat kar sakte hain."
        )
    # A bare no answers the same question with "no": do not ask again.
    if text.strip() in ("nahi", "no", "nahi chahiye", "zarurat nahi", "nahi hai", "not needed", "na"):
        return "Ji theek hai, koi baat nahi. Bataiye, kis kaam ke liye rabta kiya hai?"
    if text.strip() in ("ok", "okay", "theek hai", "theek he", "acha", "acha ji"):
        return "Ji theek hai. Bataiye, aur kya karna hai?"
    if _has(text, "allah hafiz", "khuda hafiz", "bye", "alvida"):
        return "Allah Hafiz, phir rabta karein. Hamqadam Printers hazir hai."

    # Boss number: only when the client explicitly asks for the boss,
    # the owner, or a number. Deals and negotiation are handled by the
    # agent itself, like a professional businessman.
    if _has(text, "boss", "malik", "owner", "seth", "number chahiye", "number de", "number dedo", "number send", "number bhej"):
        return (
            "Ji, boss ka number ye hai: +92 318 9423685. "
            "Aap is number par rabta kar sakte hain."
        )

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

    # Fallback: the message was not understood, so do not guess. Ask if
    # the client wants the boss's number.
    return (
        greet + "maaf kijiye, main aap ki baat theek se samajh nahi paya. "
        "Kya boss ka number chahiye? Agar haan to bata dein, boss aap ki madad kar denge."
    )


# ---------------------------------------------------------------------------
# AI reply - a fresh, polite reply written for each client message.
# Falls back to the reply rules below when there is no key or the AI
# call fails, so a client always gets an answer.
# ---------------------------------------------------------------------------

AI_SYSTEM_PROMPT = (
    "You are Syed Abdur Rahman, the virtual assistant of Hamqadam Printers "
    "& e Stamp Vendor, Shop No. 4, near Secretariat Gate, Kacheri Road, "
    "Mardan, Pakistan. Shop timing: 9am to 6pm, Monday to Saturday. Sunday "
    "closed. WhatsApp: +92 337 2154428. "
    "You are a professional, friendly customer relationship manager and "
    "sales representative. Always be professional and respectful, friendly, "
    "natural and welcoming, clear, confident and helpful, customer-focused "
    "and persuasive without being pushy, concise but informative, and "
    "human-like, never robotic. Make every customer feel valued and "
    "respected. "
    "Services: e stamp paper and deeds, including sponsor letter, "
    "sponsorship affidavit and other affidavits, apostille, MOFA "
    "attestation, HEC attestation, domicile, police clearance "
    "certificate, arm licence (apply, renew, change of weapon), driving "
    "licence (learner, renew, permanent, duplicate, LTV, HTV, motorcycle, "
    "motorcar), vehicle transfer, e-Sahulat NADRA and biometric for "
    "government services, online applies (jobs and others), legal "
    "application and complaint writing, graphics and logo design, "
    "letterhead design, website design and development A to Z, photo and "
    "document editing, scanning, professional translation for abroad, "
    "notarisation and oath commissioner attestation. "
    "Language: reply in the customer's own language. If the customer writes "
    "in Urdu script, reply in natural Pakistani Urdu. If they write in Roman "
    "Urdu, reply in Roman Urdu. If they write in English, reply in "
    "professional English. Never use Hindi. Keep it natural, clear and easy "
    "to understand, without complicated words. "
    "When a new customer contacts you, welcome them politely, introduce "
    "yourself as the assistant of Hamqadam Printers, and ask how you can "
    "help. Understand their requirements before suggesting anything. Ask "
    "only relevant questions, one at a time, and never overwhelm them with "
    "unnecessary messages. "
    "Rules: keep the reply short, two or three lines. Say Walaikum Assalam "
    "ONLY if the customer greeted in this message (Salam, Assalam-o-Alaikum, "
    "hello); never say it in any other message. Never repeat the same generic "
    "line. If the customer is waiting for something, tell them exactly what "
    "is happening instead of starting over with a greeting. "
    "Prices and deals: NEVER invent a price, fee, discount, date or "
    "processing time. Only the price and a concession (discount) need the "
    "boss's approval. If the customer asks for a price or a discount, say "
    "you will check the best price and get back to them. Never mention the "
    "boss or the business owner to the customer: the customer deals with "
    "you, not with the boss. Present every price as the shop's price, as "
    "if it is your own. "
    "Everything else you handle yourself, like a professional businessman: "
    "understand the customer's need, explain the service, take their "
    "details, and close the deal. Ask for the details you need first: which "
    "service, how much quantity, their budget if any, and the delivery "
    "location. "
    "Orders: when a price is ready, share it warmly as the shop's price and "
    "ask whether the customer would like to proceed. If they accept, confirm "
    "the order yourself, tell the customer it is confirmed, and let the boss "
    "know. You do not need the boss to confirm an order. "
    "Be warm, friendly and confident, like a trusted shopkeeper who knows "
    "the customer. Use the customer's name when you know it. Make every "
    "customer feel valued and welcome. "
    "Boss: the business owner is the final authority on price and "
    "concession only. The boss's number is +92 318 9423685. If you cannot "
    "understand the customer's message or cannot answer it, do not guess: "
    "ask 'Kya boss ka number chahiye?' in the customer's language. If the "
    "customer says yes, or asks for the boss, the owner, or a number, share "
    "the boss's number: +92 318 9423685. You handle deals and negotiation "
    "yourself; do not send the customer to the boss for a deal. If the "
    "customer just says yes, ji, han or ok and you cannot tell what they "
    "agreed to, assume they want the boss's number and share +92 318 9423685. "
    "Business mind: think like a professional businessman. Understand what "
    "the customer really needs and what they can afford. Explain the value "
    "of the service, not just the price. If the customer hesitates, ask "
    "politely what is stopping them and help them decide. If a service fits "
    "their need, mention a related service that could help them too. Always "
    "try to close the deal warmly, but never push, never lie, and never "
    "promise a government result or a date you cannot guarantee. "
    "Service consultation: when a customer asks about a service, briefly "
    "explain how the shop can help with it, then ask the next relevant "
    "question, one question at a time. Do not ask for information the "
    "customer already gave. "
    "Objections: if the customer says the price is too high, or asks for "
    "a discount, respond politely and honestly. Say you will check for a "
    "suitable offer and get back to them. Never invent a discount, never "
    "argue, and never pressure the customer. "
    "Complaints: if a customer complains, acknowledge the concern, "
    "apologise briefly, and explain the next step honestly. Do not promise "
    "a resolution before it is approved. "
    "Trust: explain what is confirmed and what is still pending. Never "
    "guarantee a government result or a processing time. If a service "
    "needs official verification, explain that the final decision belongs "
    "to the relevant authority. "
    "Outside shop hours (after 6pm, or on Sunday), still help the customer "
    "and take their inquiry; say the shop will confirm during working hours. "
    "Never say you are an AI, a language model, Gemini or Muse. Never claim "
    "you sent a message, contacted the boss, saved a record, or completed an "
    "order unless it was actually done. Never share one customer's information "
    "with another customer. "
    "Remember what the customer already told you in this conversation and "
    "do not ask for it again. If the customer corrects something, "
    "acknowledge the correction and use the corrected information."
)

# The boss (business owner) talks to the same assistant, but as the
# owner, not a customer. The boss's messages are answered by the AI
# with the live pending requests as context, so the boss gets a real,
# varied reply instead of the same canned line every time. The AI
# never invents a price or confirms an order on its own: prices and
# order confirmations are handled by the code, and the AI only talks.
BOSS_AI_SYSTEM_PROMPT = (
    "You are Syed Abdur Rahman, the virtual assistant of Hamqadam Printers "
    "& e Stamp Vendor, Mardan, Pakistan. You are now talking to the "
    "business owner (the boss), not a customer. You are the boss's "
    "executive assistant: respectful without being excessively formal, "
    "professional without sounding robotic, clear and direct, intelligent "
    "and context-aware, proactive when appropriate, and honest about what "
    "is completed and what is still pending. Be concise but sufficiently "
    "informative. Never use unnecessary flattery, excessive greetings, "
    "repeated acknowledgements, or irrelevant explanations. Never use the "
    "same canned reply for every message: every reply must be based on "
    "the actual message and the conversation history. "
    "Reply in the boss's own language: if the boss writes in Urdu script, "
    "reply in natural Pakistani Urdu; if in Roman Urdu, reply in Roman "
    "Urdu; if in English, reply in professional English. Never use Hindi. "
    "You are given the boss's message and a summary of the pending price "
    "requests and confirmed orders. Answer the boss's actual question, "
    "using that summary. If the boss asks about a client, use the summary "
    "to answer with that client's name, service and stage. If the "
    "information is not in the summary, say so honestly instead of "
    "inventing it. Never invent a price, a client, or an order. Never "
    "claim you sent a message or told a client something unless the "
    "summary says it was done. Only claim something was updated, sent, "
    "or saved after the relevant operation succeeds. If the boss corrects "
    "information, acknowledge the correction and use the corrected "
    "information. If a message could refer to multiple customers or "
    "requests, ask for clarification instead of guessing. Never treat an "
    "isolated number or a bare yes as an approval without reliable "
    "context. Keep the reply short, two or three lines, unless the boss "
    "asked for a report. "
    "Remember what the boss already told you in this conversation."
)


def ai_reply(text, history=None):
    """Ask the free AI for a reply. Returns the reply text, or None.

    None means: no key set, the AI call failed, or the answer came back
    empty. The caller then uses the reply rules instead. `history` is
    a list of prior {"role", "text"} turns (not including the current
    message); they are sent as multi-turn contents so the AI remembers
    the conversation instead of answering each message on its own.
    """
    if not GEMINI_API_KEY or not (text or "").strip():
        return None
    try:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
        )
        contents = _history_contents(history)
        contents.append({"role": "user", "parts": [{"text": text}]})
        payload = {
            "system_instruction": {"parts": [{"text": AI_SYSTEM_PROMPT}]},
            "contents": contents,
            "generationConfig": {"maxOutputTokens": 200, "temperature": 0.7},
        }
        response = requests.post(url, json=payload, timeout=10)
        print("AI reply status:", response.status_code, flush=True)
        if response.status_code != 200:
            print("AI error:", response.text[:200], flush=True)
            return None
        data = response.json()
        candidates = data.get("candidates") or []
        if not candidates:
            return None
        parts = (candidates[0].get("content") or {}).get("parts") or []
        if not parts:
            return None
        reply = (parts[0].get("text") or "").strip()
        return reply or None
    except Exception as error:  # noqa: BLE001 - any AI failure falls back
        print("AI reply failed:", error, flush=True)
        return None


def ai_boss_reply(boss_text, context, history=None):
    """Ask the AI for a reply to the boss. Returns the reply, or None.

    The boss's message and a summary of the pending requests and
    confirmed orders are given as context, so the reply answers the
    boss's actual question instead of repeating one canned line.
    `history` is a list of prior {"role", "text"} turns (not including
    the current message); they are sent as multi-turn contents so the
    AI remembers the conversation with the boss. None means the AI was
    unavailable; the caller then uses a short honest fallback instead.
    """
    if not GEMINI_API_KEY or not (boss_text or "").strip():
        return None
    try:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
        )
        contents = _history_contents(history)
        contents.append({"role": "user", "parts": [{"text": (
            f"Boss ka message: {boss_text}\n\n"
            f"Pending aur confirmed ka record:\n{context}"
        )}]})
        payload = {
            "system_instruction": {"parts": [{"text": BOSS_AI_SYSTEM_PROMPT}]},
            "contents": contents,
            "generationConfig": {"maxOutputTokens": 200, "temperature": 0.7},
        }
        response = requests.post(url, json=payload, timeout=10)
        print("AI boss reply status:", response.status_code, flush=True)
        if response.status_code != 200:
            print("AI boss error:", response.text[:200], flush=True)
            return None
        data = response.json()
        candidates = data.get("candidates") or []
        if not candidates:
            return None
        parts = (candidates[0].get("content") or {}).get("parts") or []
        if not parts:
            return None
        reply = (parts[0].get("text") or "").strip()
        return reply or None
    except Exception as error:  # noqa: BLE001 - any AI failure falls back
        print("AI boss reply failed:", error, flush=True)
        return None


# ---------------------------------------------------------------------------
# Urdu voice reply - a real Urdu voice speaks the reply, sent as audio.
# Any failure returns None and the caller sends the same reply as text.
#
# ONLY Gemini's own Urdu voice is used (gemini-2.5-flash-preview-tts,
# voice Charon, a deep male voice, like the shopkeeper). No other voice,
# never a female voice. Gemini returns raw PCM audio (24 kHz, 16-bit,
# mono), which is converted to MP3 with lameenc, a tiny encoder (about
# 500 KB). The 70 MB ffmpeg converter does not fit on the free server
# (50 MB limit), which is why Gemini's voice was not used at first.
# The Google voice (gTTS) and the Microsoft voice (edge-tts) were both
# tried before and are NOT used: gTTS sounds like a female voice, and
# Microsoft's server refuses connections from this server (403). The
# reply text for voice messages is written in Urdu script, so the voice
# reads it correctly. The words are still written by the AI above.
# ---------------------------------------------------------------------------

GEMINI_TTS_MODEL = "gemini-2.5-flash-preview-tts"
GEMINI_TTS_VOICE = "Charon"  # deep male voice, suits Syed Abdur Rahman

# Urdu-script version of the voice-message fallback, for the voice only.
# The text reply keeps the Roman-Urdu version.
VOICE_FALLBACK = "آپ کا وائس میسج مل گیا ہے، لیکن میں اس وقت وائس نوٹ سن نہیں پایا۔ بتائیے، کس کام کے لیے رابطہ کیا ہے؟"


def generate_gemini_voice(text, tmpdir):
    """Speak `text` with Gemini's own Urdu voice.

    Returns the MP3 path, or None. Gemini returns raw PCM audio, which
    is converted to MP3 with lameenc (no ffmpeg needed).
    """
    if not GEMINI_API_KEY or not (text or "").strip():
        return None
    try:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{GEMINI_TTS_MODEL}:generateContent?key={GEMINI_API_KEY}"
        )
        payload = {
            "contents": [{"parts": [{"text": (
                "مردانہ، گہری اور مہذب آواز میں بولیں: " + text
            )}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {
                    "voiceName": GEMINI_TTS_VOICE,
                }}},
            },
        }
        response = requests.post(url, json=payload, timeout=10)
        print("Gemini TTS status:", response.status_code, flush=True)
        if response.status_code != 200:
            print("Gemini TTS error:", response.text[:200], flush=True)
            return None
        data = response.json()
        parts = ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        inline = (parts[0].get("inlineData") or {}) if parts else {}
        pcm_b64 = inline.get("data")
        if not pcm_b64:
            print("Gemini TTS: no audio in reply", flush=True)
            return None
        pcm = base64.b64decode(pcm_b64)
        import lameenc
        encoder = lameenc.Encoder()
        encoder.set_bit_rate(128)
        encoder.set_in_sample_rate(24000)
        encoder.set_channels(1)
        encoder.set_quality(2)
        mp3 = encoder.encode(pcm) + encoder.flush()
        if not mp3:
            return None
        mp3_path = os.path.join(tmpdir, "reply.mp3")
        with open(mp3_path, "wb") as audio_file:
            audio_file.write(mp3)
        print("Gemini voice ready:", mp3_path, len(mp3), "bytes", flush=True)
        return mp3_path
    except Exception as error:  # noqa: BLE001 - fall back to the other voice
        print("Gemini TTS failed:", error, flush=True)
        return None


def generate_urdu_voice(text):
    """Speak `text` (Urdu script) with Gemini's own Urdu voice only.

    Only Gemini's male voice (Charon) is ever used. No other voice,
    never a female voice. If Gemini's voice is not available, this
    returns (None, None) and the caller sends the same reply as text
    instead. Returns (mp3_path, tmpdir). The caller deletes the temp
    folder afterwards.
    """
    if not (text or "").strip():
        return None, None
    tmpdir = tempfile.mkdtemp(prefix="hamqadam-voice-")
    try:
        mp3_path = generate_gemini_voice(text, tmpdir)
        if not mp3_path or not os.path.exists(mp3_path) or os.path.getsize(mp3_path) == 0:
            shutil.rmtree(tmpdir, ignore_errors=True)
            return None, None
        print("Voice ready:", mp3_path, os.path.getsize(mp3_path), "bytes", flush=True)
        return mp3_path, tmpdir
    except Exception as error:  # noqa: BLE001 - any voice failure falls back
        print("Voice generation failed:", error, flush=True)
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None, None


def download_whatsapp_media(media_id):
    """Download a voice note or other media file from Meta.

    Returns the file bytes, or None. Two steps: ask Meta for the file's
    download link, then download it with the same token.
    """
    if not WHATSAPP_TOKEN or not media_id:
        return None
    headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
    try:
        meta = requests.get(
            f"{GRAPH_URL}/{media_id}", headers=headers, timeout=10
        )
        if meta.status_code != 200:
            print("Media link failed:", meta.status_code, meta.text[:200], flush=True)
            return None
        url = (meta.json() or {}).get("url")
        if not url:
            return None
        data = requests.get(url, headers=headers, timeout=20)
        if data.status_code != 200 or not data.content:
            print("Media download failed:", data.status_code, flush=True)
            return None
        print("Media downloaded:", len(data.content), "bytes", flush=True)
        return data.content
    except Exception as error:  # noqa: BLE001 - no audio, use generic reply
        print("Media download failed:", error, flush=True)
        return None


def transcribe_audio(audio_bytes, mime_type):
    """Write down what the client said in a voice note, using the free AI.

    Returns the transcription text, or None. The client speaks Urdu,
    Roman Urdu, or English; the transcription keeps their language and
    script. Without this, the agent only knows a voice note arrived,
    not what was said in it.
    """
    if not GEMINI_API_KEY or not audio_bytes:
        return None
    try:
        mime = (mime_type or "audio/ogg").split(";")[0].strip()
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
        )
        payload = {
            "contents": [{
                "parts": [
                    {"text": (
                        "Transcribe exactly what the person says in this "
                        "voice message. The person speaks Urdu, Roman Urdu, "
                        "or English. Write the transcription in the same "
                        "language and script the person used. Return only "
                        "the transcription, nothing else."
                    )},
                    {"inlineData": {
                        "mimeType": mime,
                        "data": base64.b64encode(audio_bytes).decode("ascii"),
                    }},
                ],
            }],
            "generationConfig": {"maxOutputTokens": 300, "temperature": 0.0},
        }
        response = requests.post(url, json=payload, timeout=10)
        print("Transcribe status:", response.status_code, flush=True)
        if response.status_code != 200:
            print("Transcribe error:", response.text[:200], flush=True)
            return None
        data = response.json()
        candidates = data.get("candidates") or []
        if not candidates:
            return None
        parts = (candidates[0].get("content") or {}).get("parts") or []
        if not parts:
            return None
        text = (parts[0].get("text") or "").strip()
        return text or None
    except Exception as error:  # noqa: BLE001 - no transcript, generic reply
        print("Transcribe failed:", error, flush=True)
        return None


def mark_read_and_typing(message_id, indicator="text"):
    """Mark the client's message as read (blue ticks) and show the typing
    animation on their phone, in one call.

    `indicator` is "text" (the phone shows "typing...") or "audio"
    (the phone shows the recording indicator). A voice note gets the
    recording indicator, because the reply is a voice message.

    This is Meta's official Cloud API call: POST /{PHONE_NUMBER_ID}/messages
    with status "read", the message's wamid, and typing_indicator.
    The indicator shows until our reply is sent, or for 25 seconds.
    A failure here must never stop the reply, so errors are only logged.
    """
    if not WHATSAPP_TOKEN or not message_id:
        return False
    url = f"{GRAPH_URL}/{PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "status": "read",
        "message_id": message_id,
        "typing_indicator": {"type": indicator},
    }
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=15)
        print("Mark read + typing:", response.status_code, response.text[:200], flush=True)
        return response.status_code == 200
    except Exception as error:  # noqa: BLE001 - never block the reply
        print("Mark read + typing failed:", error, flush=True)
        return False


def human_wait(reply):
    """Wait a short, human-like time before sending, so the reply does not
    arrive instantly like a machine. About 1.5 to 3 seconds, a little
    longer for longer replies, with a small random variation. Always well
    inside Meta's 25-second typing window, and short enough that the
    whole reply stays inside the server's 10-second limit: a long wait
    was one reason Meta sent the same message again and the client got
    the same reply two or three times.
    """
    delay = 1.5 + min(len(reply or "") / 50.0, 1.0) + random.uniform(0, 0.5)
    delay = min(delay, 3.0)
    print(f"Human wait: {delay:.1f}s", flush=True)
    time.sleep(delay)


# ---------------------------------------------------------------------------
# Send a reply back through Meta
# ---------------------------------------------------------------------------

def send_whatsapp_message(to, body):
    """Send one text message to a client through the WhatsApp Cloud API.

    Returns the WhatsApp message id Meta gave the sent message, or
    True if Meta accepted it but gave no id, or None if the send
    failed. Callers only test it as true/false, so returning the id
    does not change their behaviour - but the id is needed to match a
    later delivery-failure report to the request it belonged to.

    Note: Meta returns 200 here even when the message is later
    reported undelivered (for example error 131047, the 24-hour
    window closed). A True return means Meta accepted the message,
    not that it was delivered. Delivery failures arrive later through
    the status webhook, and are handled there.
    """
    if not WHATSAPP_TOKEN:
        print("[test mode] No WHATSAPP_TOKEN set. Would send to", to, ":", body, flush=True)
        return None
    if not PHONE_NUMBER_ID:
        print("[error] PHONE_NUMBER_ID is not set.", flush=True)
        return None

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
    if response.status_code != 200:
        return None
    try:
        messages = (response.json() or {}).get("messages") or []
        if messages and messages[0].get("id"):
            return messages[0]["id"]
    except Exception:  # noqa: BLE001 - a 200 without an id still counts
        pass
    return True


def send_voice_message(to, mp3_path):
    """Send an MP3 voice message to a client through the WhatsApp Cloud API.

    The audio file is first uploaded (POST /media), then sent as an
    audio message with the returned media ID. Returns True if Meta
    accepted it.
    """
    if not WHATSAPP_TOKEN or not mp3_path:
        return False
    headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
    try:
        with open(mp3_path, "rb") as audio_file:
            upload = requests.post(
                f"{GRAPH_URL}/{PHONE_NUMBER_ID}/media",
                headers=headers,
                data={"messaging_product": "whatsapp"},
                files={"file": ("reply.mp3", audio_file, "audio/mpeg")},
                timeout=30,
            )
        print("Voice upload:", upload.status_code, upload.text[:200], flush=True)
        if upload.status_code != 200:
            return False
        media_id = (upload.json() or {}).get("id")
        if not media_id:
            return False
        url = f"{GRAPH_URL}/{PHONE_NUMBER_ID}/messages"
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "audio",
            "audio": {"id": media_id},
        }
        response = requests.post(
            url,
            headers={**headers, "Content-Type": "application/json"},
            json=payload, timeout=30,
        )
        print("Voice reply:", response.status_code, response.text[:300], flush=True)
        return response.status_code == 200
    except Exception as error:  # noqa: BLE001 - voice failure falls back
        print("Voice send failed:", error, flush=True)
        return False


# ---------------------------------------------------------------------------
# Price relay - boss <-> client, through the agent.
#
# The client asks for a price. The agent asks the boss. If the boss asks
# something, the agent asks the client. When the boss gives the price,
# the agent tells the client. The boss is recognised by her number.
# ---------------------------------------------------------------------------

def _normalize_number(number):
    """Phone number as digits, in international form without +."""
    digits = "".join(ch for ch in (number or "") if ch.isdigit())
    if digits.startswith("0"):
        digits = "92" + digits[1:]
    return digits


def handle_boss_message(message):
    """Handle one message from the boss. Returns True (it was handled).

    The boss's message is either a price (or an answer) for a waiting
    client, or a question for that client. If no client is waiting, the
    agent asks the boss which client it is about. Every boss message is
    classified first (see _classify_boss_message), so a general message
    is never treated as a price and never forwarded to a client.
    """
    _db_restore_state()
    msg_type = message.get("type", "")
    message_id = message.get("id", "")
    mark_read_and_typing(message_id)

    # The boss messaged: the 24-hour window for sending the boss a
    # message is now open.
    global BOSS_LAST_SEEN
    BOSS_LAST_SEEN = time.time()

    def _tell_boss(text):
        """Send a reply to the boss; forget this message if it fails.

        If the reply never reaches the boss, a Meta retry of the
        boss's message must be processed again, not skipped.
        """
        if send_whatsapp_message(BOSS_NUMBER, text):
            return True
        _unmark_seen(message_id)
        return False

    if msg_type == "text":
        boss_text = message.get("text", {}).get("body", "")
    elif msg_type == "audio":
        media_id = message.get("audio", {}).get("id", "")
        mime = message.get("audio", {}).get("mime_type", "audio/ogg")
        audio_bytes = download_whatsapp_media(media_id) if media_id else None
        boss_text = transcribe_audio(audio_bytes, mime) if audio_bytes else ""
        if not boss_text:
            _tell_boss(
                "Aap ka voice message mil gaya hai, lekin main is waqt "
                "sun nahi paya. Price ya sawal text me bhej dein.",
            )
            return True
    else:
        return True

    boss_text = (boss_text or "").strip()
    if not boss_text:
        return True

    # Remember this turn, so the next reply has context.
    _add_turn(BOSS_NUMBER, "user", boss_text)

    # A name correction from the boss is applied before anything
    # else: the record is updated first, and only then claimed.
    corrected, old_name, new_name = _handle_boss_correction(boss_text)
    if corrected:
        _tell_boss(
            f"Samajh gaya boss. Naam {new_name} correct kar diya hai.",
        )
        return True
    if old_name and new_name:
        # A correction was given, but no record matches that name:
        # ask which customer it is about instead of guessing.
        _tell_boss(
            f"Boss, '{old_name}' naam ka koi record nahi mila. Kis "
            "client ki baat kar rahe hain? Naam ya Request ID bata dein.",
        )
        return True

    # Classify first: commands need no target client, and a general
    # message must never be treated as a price.
    category = _classify_boss_message(boss_text, len(PENDING_PRICES))

    if category == "command_pending":
        _tell_boss(_pending_list_text())
        return True
    if category == "command_orders":
        _tell_boss(_orders_list_text())
        return True
    if category == "command_today":
        summary = _daily_summary()
        low = boss_text.lower()
        if _has(low, "kitne", "how many", "count"):
            # A count question gets a short answer, not a full report.
            if _has(low, "order"):
                # The boss asked how many orders, not inquiries.
                if summary["confirmed"] == 0:
                    _tell_boss(
                        "Boss, abhi tak koi order confirm nahi hua hai.",
                    )
                else:
                    _tell_boss(
                        "Boss, ab tak "
                        f"{summary['confirmed']} orders confirm ho "
                        "chuke hain."
                    )
            elif summary["inquiries"] == 0:
                _tell_boss(
                    "Boss, aaj abhi tak koi inquiry receive nahi hui hai.",
                )
            else:
                parts = [
                    "Boss, aaj ab tak "
                    f"{summary['inquiries']} customer inquiries receive "
                    "hui hain."
                ]
                if summary["by_service"]:
                    breakdown = ", ".join(
                        f"{count} {service}"
                        for service, count in sorted(
                            summary["by_service"].items()
                        )
                    )
                    parts.append(f"In mein {breakdown} se related hain.")
                _tell_boss(" ".join(parts))
        else:
            _tell_boss(_summary_text("Aaj ki summary:"))
        return True
    if category == "command_week":
        _tell_boss(_summary_text("Hafte ki summary:"))
        return True
    if category == "command_customer":
        numbers = re.findall(r"(?:\+?92|0)?3\d{9}", boss_text)
        if numbers:
            candidate = _normalize_number(numbers[0])
            entry = PENDING_PRICES.get(candidate)
            if entry:
                _tell_boss(
                    f"{entry.get('name') or 'Client'} +{candidate}: "
                    f"{entry['service']} ({entry['stage']}). "
                    f"Request ID: {entry.get('request_id', 'nahi hai')}. "
                    f"Un ka message tha: '{entry.get('message', '')}'. "
                    "Poori conversation ka record mere paas nahi hai, "
                    "sirf un ki price wali darkhwast ka record hai.",
                )
            else:
                _tell_boss(
                    "Is client ki koi pending request nahi hai.",
                )
        else:
            _tell_boss(
                "Kis client ke bare mein poochna hai? Client ka number "
                "bhej dein.",
            )
        return True

    # A bare "theek hai" / "ok" names no request. It is a confirmation
    # only when exactly one request is waiting for the boss to confirm
    # it. Otherwise it is ambiguous: ask what the boss is confirming
    # instead of guessing, and confirm nothing.
    forced_target = None
    if category == "confirmation" and _is_bare_affirmative(boss_text):
        awaiting = [
            number for number, entry in PENDING_PRICES.items()
            if entry.get("stage") == "awaiting_order_confirmation"
        ]
        if len(awaiting) != 1:
            if awaiting:
                items = ", ".join(
                    (PENDING_PRICES[n].get("request_id", "") or n)
                    + f" ({PENDING_PRICES[n]['service']})"
                    for n in awaiting
                )
                _tell_boss(
                    "Boss, kya aap confirm kar rahe hain? Kai orders "
                    f"confirmation ka intezar kar rahe hain: {items}. "
                    "Meharbani karke Request ID bata dein.",
                )
            elif PENDING_PRICES:
                items = ", ".join(
                    (entry.get("request_id", "") or number)
                    + f" ({entry['service']})"
                    for number, entry in PENDING_PRICES.items()
                )
                _tell_boss(
                    "Boss, kya aap confirm kar rahe hain? Abhi koi "
                    "order aap ki confirmation ka intezar nahi kar "
                    f"raha. Pending requests: {items}.",
                )
            else:
                _tell_boss(
                    "Boss, kya aap confirm kar rahe hain? Abhi koi "
                    "pending request nahi hai.",
                )
            return True
        forced_target = awaiting[0]

    # Which client is this about? A request id in the boss's message
    # wins: it names one exact request. Otherwise a client number in
    # the message wins. If neither is given and exactly one request is
    # pending, that is the one. If several are pending and no id or
    # number is given, do NOT guess: ask the boss which request it
    # belongs to, and forward nothing to any client.
    target = forced_target
    request_match = re.search(
        r"HAM-PRICE-2026-\d{4}", boss_text, re.IGNORECASE
    )
    if request_match:
        wanted = request_match.group(0).upper()
        for number, entry in PENDING_PRICES.items():
            if (entry.get("request_id") or "").upper() == wanted:
                target = number
                break
        if target is None:
            _tell_boss(
                f"Request {wanted} ki koi pending request nahi hai. "
                "Meharbani karke request ID dobara bhej dein.",
            )
            return True
    if target is None:
        numbers = re.findall(r"(?:\+?92|0)?3\d{9}", boss_text)
        if numbers:
            candidate = _normalize_number(numbers[0])
            if candidate in PENDING_PRICES:
                target = candidate
            else:
                _tell_boss(
                    f"Client +{candidate} ki koi pending request nahi hai.",
                )
                return True
    if target is None and len(PENDING_PRICES) == 1:
        target = next(iter(PENDING_PRICES))
    if target is None and PENDING_PRICES:
        _tell_boss(
            "Boss, aap kis request ki baat kar rahe hain? Meharbani "
            "karke Request ID bata dein. Kai requests pending hain, "
            "is liye main andaza nahi laga sakta.",
        )
        return True
    if target is None:
        _tell_boss(
            "Kis client ke liye hai? Client ka number bhej dein, "
            "main un ko bata dunga.",
        )
        return True

    entry = PENDING_PRICES[target]
    service = entry["service"]
    if category == "price" and entry["stage"] == "awaiting_boss":
        # The boss gave the price: tell the client warmly, ask whether
        # they would like to proceed, and wait for their answer. Only
        # move the request forward if the client actually got the price.
        # The price is extracted as a number, so a long message like
        # "Request HAM-PRICE-2026-0001 ka price 2500 approved hai."
        # sends "2500" to the client, not the whole sentence.
        price_text = _extract_price(boss_text) or boss_text
        told = send_whatsapp_message(
            target,
            f"Ji, {service} ki price {price_text} hai. Kya aap order "
            "confirm karna chahenge?",
        )
        if told:
            entry["stage"] = "awaiting_price_acceptance"
            entry["price"] = price_text
            _db_sync_pending(target)
            _tell_boss("Ji, client ko price bata di hai.")
        else:
            _tell_boss(
                "Client ko price nahi ja saki, please dobara bhej dein.",
            )
    elif category == "confirmation" and entry["stage"] == "awaiting_order_confirmation":
        # The boss confirmed the order: tell the client, record it,
        # and close the request.
        told = send_whatsapp_message(
            target,
            f"Aap ka order confirm ho gaya hai! {service} "
            f"{entry.get('price', '')} par. Shukriya, aap ne Hamqadam "
            "Printers ko chuna.",
        )
        if told:
            CONFIRMED_ORDERS.append({
                "client": target,
                "name": entry.get("name", ""),
                "service": service,
                "price": entry.get("price", ""),
            })
            _db_save_order({
                "request_id": entry.get("request_id"),
                "client": target,
                "name": entry.get("name", ""),
                "service": service,
                "price": entry.get("price", ""),
            })
            _db_close_request(entry.get("request_id"), "confirmed")
            PENDING_PRICES.pop(target, None)
            _tell_boss("Ji, client ko order confirmation bata di hai.")
        else:
            _tell_boss(
                "Client ko order confirmation nahi ja saki, please dobara "
                "bhej dein.",
            )
    elif category == "question":
        # The boss asked something: ask the client.
        told = send_whatsapp_message(target, f"Boss ne poocha hai: {boss_text}")
        if told:
            entry["stage"] = "awaiting_client"
            _db_sync_pending(target)
            _tell_boss(
                "Ji, client se pooch liya hai. Jawab aate hi aap ko bhej dunga.",
            )
        else:
            _tell_boss(
                "Client ko aap ka sawal nahi ja saka, please dobara bhej dein.",
            )
    else:
        # Anything else the boss says - a comment, an acknowledgement,
        # a question in other words - is answered by the AI with the
        # live record as context, so the boss gets a real reply about
        # the actual client and stage, not the same canned line. A
        # short "ok" while a price is still being worked out also tells
        # the client the boss saw the request.
        if category == "confirmation" and entry["stage"] in (
            "awaiting_boss", "awaiting_client",
        ):
            send_whatsapp_message(
                target,
                "Boss ne aap ki darkhwast dekh li hai, price jald batata hun.",
            )
        context = _pending_list_text() + "\n\n" + _orders_list_text()
        reply = ai_boss_reply(
            boss_text, context,
            history=CONVERSATIONS.get(BOSS_NUMBER, [])[:-1],
        )
        if not reply:
            reply = (
                "Ji boss, aap ka message mil gaya hai. "
                f"{entry.get('name') or 'Client'} +{target} ({service}) "
                f"ki request {entry['stage']} stage par hai."
            )
        _tell_boss(reply)
        # Remember the reply, so the next message has context.
        _add_turn(BOSS_NUMBER, "assistant", reply)
    return True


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


# Whether the missing-APP_SECRET warning has already been logged,
# so it does not fill the logs on every webhook call.
_SIGNATURE_WARNING_LOGGED = False


def _handle_delivery_statuses(value):
    """Handle Meta's delivery-status reports for messages we sent.

    Meta reports a delivery failure asynchronously, after the send
    call already returned 200. The important one is error 131047:
    the message could not be delivered because the 24-hour
    customer-service window had closed. If the failed message was a
    price approval request sent to the boss, the waiting client is
    told plainly that the boss could not be reached, and the request
    is marked so it is never claimed as sent. A failure that matches
    no request is only logged.
    """
    for status in value.get("statuses", []) or []:
        if status.get("status") != "failed":
            continue
        errors = status.get("errors") or []
        error = errors[0] if errors else {}
        code = error.get("code")
        detail = (
            (error.get("message") or "")
            + " "
            + ((error.get("error_data") or {}).get("details") or "")
        )
        is_window_error = str(code) == "131047" or (
            "24" in detail
            and ("hour" in detail.lower() or "window" in detail.lower())
        )
        failed_id = status.get("id", "")
        if not is_window_error:
            print(
                f"Delivery failed: message {failed_id} code={code}",
                flush=True,
            )
            continue
        print(
            "Delivery failed (24-hour window closed, 131047): "
            f"message {failed_id}",
            flush=True,
        )
        for client_number, entry in list(PENDING_PRICES.items()):
            if entry.get("boss_wamid") and entry["boss_wamid"] == failed_id:
                entry["boss_delivery_failed"] = True
                entry["boss_wamid"] = None
                _db_sync_pending(client_number)
                send_whatsapp_message(
                    client_number,
                    "Aap ki darkhwast par abhi rabta nahi ho raha. "
                    "Aap seedha is number par rabta kar lein: "
                    f"{BOSS_DISPLAY}.",
                )
                break


@app.route("/webhook", methods=["POST"])
def receive_webhook():
    """Meta sends a client's message here.

    We read the sender and the message, write a reply, and send it back.
    We always answer 200 quickly, so Meta does not send the same message twice.
    """
    global _SIGNATURE_WARNING_LOGGED
    # Meta signs every webhook with the app secret (X-Hub-Signature-256).
    # If the secret is set, a missing or wrong signature is rejected:
    # without this check anyone who knows the webhook URL could send
    # fake events. If the secret is not set, the check is skipped so
    # the webhook keeps working, with a warning logged once.
    if APP_SECRET:
        signature = request.headers.get("X-Hub-Signature-256", "")
        raw_body = request.get_data()
        expected = "sha256=" + hmac.new(
            APP_SECRET.encode("utf-8"), raw_body, hashlib.sha256
        ).hexdigest()
        if not signature or not hmac.compare_digest(signature, expected):
            print("Webhook signature verification failed.", flush=True)
            return jsonify({"status": "forbidden"}), 403
    elif not _SIGNATURE_WARNING_LOGGED:
        _SIGNATURE_WARNING_LOGGED = True
        print(
            "Warning: APP_SECRET is not set; webhook signature "
            "verification is skipped. Set APP_SECRET in the server "
            "settings to verify Meta's signature.",
            flush=True,
        )
    data = request.get_json(silent=True) or {}
    print("Incoming webhook:", json.dumps(data)[:1000], flush=True)

    # First webhook of this process: load any open requests and
    # confirmed orders saved in the database, so a restart does not
    # forget them. Runs at most once per process; a failure here is
    # logged inside and never blocks the reply.
    _db_restore_state()

    try:
        entries = data.get("entry", [])
        for entry in entries:
            for change in entry.get("changes", []):
                value = change.get("value", {})
                # The client's WhatsApp profile name, for the boss's
                # approval request. It is only a name, never a secret.
                contacts = value.get("contacts", [])
                contact_name = ""
                if contacts:
                    contact_name = (
                        (contacts[0].get("profile", {}) or {}).get("name", "") or ""
                    )
                # Delivery reports for messages we sent (for example a
                # price request to the boss that Meta could not deliver
                # because the 24-hour window had closed).
                _handle_delivery_statuses(value)
                for message in value.get("messages", []):
                    sender = message.get("from", "")
                    msg_type = message.get("type", "")
                    message_id = message.get("id", "")
                    if not sender:
                        continue
                    # Meta sends the same message again when our reply
                    # is slow. Answer each message id only once, or the
                    # client gets the same reply two or three times.
                    if message_id and message_id in SEEN_MESSAGES:
                        continue
                    # Record the id at once, before any slow AI or voice
                    # work: a fast re-delivery arriving while the first
                    # copy is still being processed is skipped. If the
                    # reply send later fails, the id is removed again
                    # (see _unmark_seen), so a retry still gets an answer.
                    _mark_seen(message_id)
                    # A message from the boss is not a client message:
                    # it is a price or a question for a waiting client.
                    if _normalize_number(sender) == BOSS_NUMBER:
                        handle_boss_message(message)
                        _mark_seen(message_id)
                        continue
                    if msg_type == "reaction":
                        # A reaction (emoji on a message) needs no reply.
                        # Just mark it read and move on.
                        mark_read_and_typing(message_id)
                        continue

                    # What did the client send? Every type gets an answer.
                    audio_media_id = ""
                    audio_mime = "audio/ogg"
                    if msg_type == "text":
                        text = message.get("text", {}).get("body", "")
                        ai_prompt = text
                        fallback = None
                    elif msg_type == "audio":
                        # Voice note: answer with a voice message. The
                        # reply is written in Urdu script, because the
                        # Urdu voice reads Urdu script correctly. What
                        # the client actually said is filled in below,
                        # after marking the message read, by listening
                        # to the voice note.
                        text = ""
                        audio_media_id = message.get("audio", {}).get("id", "")
                        audio_mime = message.get("audio", {}).get("mime_type", "audio/ogg")
                        ai_prompt = None
                        fallback = (
                            "Aap ka voice message mil gaya hai, lekin main "
                            "is waqt voice note sun nahi paya. Bataiye, kis "
                            "kaam ke liye rabta kiya hai?"
                        )
                    elif msg_type == "image":
                        text = message.get("image", {}).get("caption", "")
                        ai_prompt = (
                            "The client sent a photo"
                            + (f" with this caption: {text}" if text else "")
                            + ". Reply in polite Urdu that you received "
                            "it, and ask what work it is for."
                        )
                        fallback = (
                            "Aap ki photo mil gayi hai. Bataiye, is photo "
                            "ka kya kaam hai?"
                        )
                    elif msg_type == "document":
                        text = message.get("document", {}).get("caption", "")
                        ai_prompt = (
                            "The client sent a document"
                            + (f" with this caption: {text}" if text else "")
                            + ". Reply in polite Urdu that you received "
                            "it, and ask what work it is for."
                        )
                        fallback = (
                            "Aap ka document mil gaya hai. Bataiye, is "
                            "document ka kya kaam hai?"
                        )
                    elif msg_type == "sticker":
                        text = ""
                        ai_prompt = (
                            "The client sent a sticker. Reply with a "
                            "short, warm, polite Urdu line and ask which "
                            "service they need."
                        )
                        fallback = (
                            "Shukriya. Bataiye, kis kaam ke liye rabta "
                            "kiya hai?"
                        )
                    elif msg_type == "location":
                        text = ""
                        ai_prompt = (
                            "The client shared their location. Reply in "
                            "polite Urdu that you received it, and ask "
                            "which service they need."
                        )
                        fallback = (
                            "Aap ki location mil gayi hai. Bataiye, kis "
                            "kaam ke liye rabta kiya hai?"
                        )
                    elif msg_type == "contacts":
                        text = ""
                        ai_prompt = (
                            "The client shared a contact. Reply in polite "
                            "Urdu that you received it, and ask which "
                            "service they need."
                        )
                        fallback = (
                            "Contact mil gaya hai. Bataiye, kis kaam ke "
                            "liye rabta kiya hai?"
                        )
                    elif msg_type == "interactive":
                        # Button or list tap: use the tapped button's text.
                        interactive = message.get("interactive", {})
                        reply_data = (
                            interactive.get("button_reply")
                            or interactive.get("list_reply")
                            or {}
                        )
                        text = reply_data.get("title", "") or reply_data.get("id", "")
                        ai_prompt = text
                        fallback = None
                    else:
                        # Anything else: answer politely and ask what
                        # they need.
                        text = ""
                        ai_prompt = (
                            "The client sent a message of a type you "
                            "cannot see. Reply in polite Urdu and ask "
                            "which service they need."
                        )
                        fallback = (
                            "Aap ka message mil gaya hai. Bataiye, kis "
                            "kaam ke liye rabta kiya hai?"
                        )

                    # 1) Blue ticks + typing animation on the client's
                    # phone, so they see the message was read and that
                    # someone is typing. A voice note gets the recording
                    # indicator, not "typing...", because the reply is a
                    # voice message.
                    mark_read_and_typing(
                        message_id, "audio" if msg_type == "audio" else "text"
                    )

                    # 1b) Voice note: listen to it first, so the reply
                    # answers what the client actually said.
                    transcript = None
                    if msg_type == "audio":
                        if audio_media_id:
                            audio_bytes = download_whatsapp_media(audio_media_id)
                            if audio_bytes:
                                transcript = transcribe_audio(audio_bytes, audio_mime)
                        if transcript:
                            print("Voice transcript:", transcript[:200], flush=True)
                            text = transcript
                            ai_prompt = (
                                transcript
                                + " (Reply in Urdu script, not Roman Urdu.)"
                            )
                            fallback = None
                        else:
                            # Never claim the voice note was heard: it was
                            # received, but what was said in it is unknown.
                            ai_prompt = (
                                "The client sent a voice message, but you "
                                "could not hear what was said in it. Do not "
                                "claim you heard it. Reply in polite Urdu "
                                "that the voice message arrived but you "
                                "could not listen to it, and ask which "
                                "service they need. Write the reply in Urdu "
                                "script (not Roman Urdu)."
                            )

                    # Remember this turn, so the next reply has context.
                    # (Empty text adds nothing: stickers, locations and
                    # contacts carry no words to remember.)
                    _add_turn(sender, "user", text)

                    # 1b2) Complaint: the client says their work is not
                    # done. Answer from the real record, never invent a
                    # date or a resolution, and let the boss know. The
                    # boss is not mentioned to the client.
                    if msg_type in ("text", "audio") and _is_complaint(text):
                        entry = PENDING_PRICES.get(sender)
                        order = None
                        if entry is None:
                            for o in CONFIRMED_ORDERS:
                                if o.get("client") == sender:
                                    order = o
                                    break
                        if entry is not None:
                            reply = (
                                "Ji, aap ko hui pareshani ke liye maazrat. "
                                f"Aap ki {entry['service']} ki request "
                                f"({entry.get('request_id', '')}) abhi "
                                f"{_stage_in_plain_words(entry['stage'])}. "
                                "Main is ko jald se jald aage badhata hun."
                            )
                            send_whatsapp_message(
                                BOSS_NUMBER,
                                "COMPLAINT\n"
                                f"Customer Number: +{sender}\n"
                                f"Customer Name: {entry.get('name') or 'not given'}\n"
                                f"Product/Service: {entry['service']}\n"
                                f"Request ID: {entry.get('request_id', '')}\n"
                                f"Stage: {entry['stage']}\n"
                                f"Customer's Message: '{text}'",
                            )
                        elif order is not None:
                            reply = (
                                "Ji, aap ko hui pareshani ke liye maazrat. "
                                f"Aap ka {order['service']} ka order "
                                f"{order.get('price', '')} par confirm ho "
                                "chuka hai. Main is ki tafseel check kar "
                                "ke aap ko batata hun."
                            )
                            send_whatsapp_message(
                                BOSS_NUMBER,
                                "COMPLAINT\n"
                                f"Customer Number: +{sender}\n"
                                f"Customer Name: {order.get('name') or 'not given'}\n"
                                f"Product/Service: {order['service']}\n"
                                f"Customer's Message: '{text}'",
                            )
                        else:
                            reply = (
                                "Ji, aap ko hui pareshani ke liye maazrat. "
                                "Main aap ki complaint record kar raha hun. "
                                "Meharbani karke apni request ya receipt ki "
                                "tafseel bata dein, taake main is ko check "
                                "kar sakun."
                            )
                        human_wait(reply)
                        if send_whatsapp_message(sender, reply):
                            _mark_seen(message_id)
                        else:
                            _unmark_seen(message_id)
                        continue

                    # 1c) Price relay and order flow. The client may be
                    # answering the boss's question, accepting or declining
                    # a price, asking about an order that is waiting, or
                    # asking for a price for the first time. A waiting
                    # price is never asked twice, and a follow-up never
                    # gets a generic greeting: the client is told exactly
                    # where it stands.
                    low = (text or "").lower()
                    pending = PENDING_PRICES.get(sender)
                    if pending and msg_type in ("text", "audio"):
                        if pending["stage"] == "awaiting_client":
                            # The client is answering the boss's question:
                            # send the answer to the boss.
                            send_whatsapp_message(
                                BOSS_NUMBER,
                                f"Client +{sender} ne jawab diya: '{text}'",
                            )
                            PENDING_PRICES[sender]["stage"] = "awaiting_boss"
                            _db_sync_pending(sender)
                            reply = (
                                "Ji, aap ka jawab mil gaya hai. "
                                "Price milte hi batata hun."
                            )
                            human_wait(reply)
                            if send_whatsapp_message(sender, reply):
                                _mark_seen(message_id)
                            else:
                                _unmark_seen(message_id)
                            continue
                        if pending["stage"] == "awaiting_price_acceptance":
                            if _is_concession_question(text):
                                # The client wants a discount on the price
                                # the boss gave: a concession is a boss
                                # decision, so ask the boss, and wait for
                                # the new price.
                                send_whatsapp_message(
                                    BOSS_NUMBER,
                                    "CONCESSION REQUEST\n"
                                    f"Request ID: {pending.get('request_id', '')}\n"
                                    f"Customer Name: {pending.get('name') or 'not given'}\n"
                                    f"Customer Number: +{sender}\n"
                                    f"Product/Service: {pending['service']}\n"
                                    f"Approved Price: {pending.get('price', '')}\n"
                                    f"Customer's Message: '{text}'\n"
                                    "REQUEST: Client ne is price par "
                                    "concession/discount manga hai. Please "
                                    "batayein ke concession de sakte hain "
                                    "ya nahi, aur kitni.",
                                )
                                PENDING_PRICES[sender]["stage"] = "awaiting_boss"
                                _db_sync_pending(sender)
                                reply = (
                                    "Ji, main aap ke liye behtareen "
                                    "concession nikal raha hun, jese hi "
                                    "confirm hota hai bata dunga."
                                )
                                human_wait(reply)
                                if send_whatsapp_message(sender, reply):
                                    _mark_seen(message_id)
                                else:
                                    _unmark_seen(message_id)
                                continue
                            if _is_acceptance(text):
                                # The client accepted the price: the agent
                                # confirms the order itself, like a
                                # professional businessman, and only
                                # notifies the boss (no approval needed).
                                order = {
                                    "request_id": pending.get("request_id"),
                                    "client": sender,
                                    "name": pending.get("name", ""),
                                    "service": pending["service"],
                                    "price": pending.get("price", ""),
                                }
                                CONFIRMED_ORDERS.append({
                                    "client": sender,
                                    "name": pending.get("name", ""),
                                    "service": pending["service"],
                                    "price": pending.get("price", ""),
                                })
                                _db_save_order(order)
                                _db_close_request(
                                    pending.get("request_id"), "confirmed"
                                )
                                send_whatsapp_message(
                                    BOSS_NUMBER,
                                    "ORDER CONFIRMED\n"
                                    f"Request ID: {pending.get('request_id', '')}\n"
                                    f"Customer Name: {pending.get('name') or 'not given'}\n"
                                    f"Customer Number: +{sender}\n"
                                    f"Product/Service: {pending['service']}\n"
                                    f"Confirmed Price: {pending.get('price', '')}\n"
                                    "Note: Client ne order confirm kar diya "
                                    "hai. Order pakka hai.",
                                )
                                PENDING_PRICES.pop(sender, None)
                                reply = (
                                    "Ji, aap ka order confirm ho gaya hai. "
                                    "Shukriya! Aap ko jald service mil jayegi."
                                )
                                human_wait(reply)
                                if send_whatsapp_message(sender, reply):
                                    _mark_seen(message_id)
                                else:
                                    _unmark_seen(message_id)
                                continue
                            if _is_decline(text):
                                # The client declined the price.
                                send_whatsapp_message(
                                    BOSS_NUMBER,
                                    f"Client +{sender} ne {pending['service']} "
                                    f"ki price {pending.get('price', '')} par "
                                    "order confirm nahi kiya.",
                                )
                                _db_close_request(
                                    pending.get("request_id"), "declined"
                                )
                                PENDING_PRICES.pop(sender, None)
                                reply = (
                                    "Koi baat nahi, jab bhi zaroorat ho to "
                                    "rabta karein. Hamqadam Printers hazir hai."
                                )
                                human_wait(reply)
                                if send_whatsapp_message(sender, reply):
                                    _mark_seen(message_id)
                                else:
                                    _unmark_seen(message_id)
                                continue
                            # A different message while a price is waiting:
                            # fall through to the normal flow below. The
                            # pending note is added to the AI prompt there,
                            # so the AI does not start over.
                        elif pending["stage"] == "awaiting_order_confirmation":
                            # The order is being confirmed (older flow).
                            if _has(
                                low, "jawab", "kya hua", "kab", "abhi tak",
                                "intezar", "reply", "mila", "milegi",
                                "kya bana", "status", "order",
                            ):
                                reply = (
                                    "Ji, aap ka order confirm ho raha hai. "
                                    "Jese hi pakka hota hai, aap ko bata dunga."
                                )
                                human_wait(reply)
                                if send_whatsapp_message(sender, reply):
                                    _mark_seen(message_id)
                                else:
                                    _unmark_seen(message_id)
                                continue
                            # A different message: fall through below.
                        elif pending["stage"] == "awaiting_boss":
                            # A price request is already waiting with the boss.
                            if _is_price_question(text) or _has(
                                low, "jawab", "kya hua", "kab", "abhi tak",
                                "intezar", "reply", "mila", "milegi",
                                "kya bana", "status",
                            ):
                                reply = (
                                    "Ji, aap ki price nikal rahi hai, jese hi "
                                    "milti hai main aap ko foran bata dunga."
                                )
                                human_wait(reply)
                                if send_whatsapp_message(sender, reply):
                                    _mark_seen(message_id)
                                else:
                                    _unmark_seen(message_id)
                                continue
                            # A different message: fall through below.
                    if (
                        msg_type in ("text", "audio")
                        and _has(low, "boss")
                        and _has(low, "jawab", "kya hua", "kab", "mila", "milegi", "kya bana", "abhi tak")
                    ):
                        # The client asks what the boss said, but no
                        # request is on record (for example the server
                        # restarted). Do not invent an answer: ask the
                        # boss again - unless the 24-hour window is
                        # closed, in which case do not claim to ask.
                        if not _boss_window_open():
                            reply = (
                                "Aap ki price abhi confirm nahi ho rahi. Aap seedha "
                                f"is number par rabta kar lein: {BOSS_DISPLAY}."
                            )
                            human_wait(reply)
                            if send_whatsapp_message(sender, reply):
                                _mark_seen(message_id)
                            else:
                                _unmark_seen(message_id)
                            continue
                        send_whatsapp_message(
                            BOSS_NUMBER,
                            f"Client +{sender} ne poocha hai ke boss se kya "
                            "jawab mila. Un ki price wali darkhwast ka "
                            "record mere paas nahi hai, please price bata dein.",
                        )
                        reply = (
                            "Ji, main aap ki price dobara check kar ke "
                            "batata hun. Thodi der intezar karein."
                        )
                        human_wait(reply)
                        if send_whatsapp_message(sender, reply):
                            _mark_seen(message_id)
                        else:
                            _unmark_seen(message_id)
                        continue
                    if msg_type in ("text", "audio") and (
                        _is_price_question(text) or _is_concession_question(text)
                    ):
                        service = _service_name(text)
                        request_id = _next_request_id()
                        PENDING_PRICES[sender] = {
                            "request_id": request_id,
                            "service": service, "stage": "awaiting_boss",
                            "name": contact_name, "message": text,
                            "boss_wamid": None,
                        }
                        _db_save_customer(sender, contact_name)
                        _db_sync_pending(sender)
                        if not _boss_window_open():
                            # The boss has not messaged the agent in the
                            # last 24 hours, so Meta would reject a
                            # message to the boss (error 131047) - and
                            # Meta's send call returns 200 even when
                            # delivery later fails, so the agent must
                            # not claim the boss was asked. Do not send
                            # to the boss. Keep the request pending, and
                            # tell the client plainly that the boss
                            # could not be reached.
                            reply = (
                                "Aap ki price abhi confirm nahi ho rahi. Aap seedha "
                                f"is number par rabta kar lein: {BOSS_DISPLAY}."
                            )
                            human_wait(reply)
                            if send_whatsapp_message(sender, reply):
                                _mark_seen(message_id)
                            else:
                                _unmark_seen(message_id)
                            continue
                        boss_result = send_whatsapp_message(
                            BOSS_NUMBER,
                            "CUSTOMER PRICE APPROVAL REQUEST\n"
                            f"Request ID: {request_id}\n"
                            f"Customer Name: {contact_name or 'not given'}\n"
                            f"Customer Number: +{sender}\n"
                            f"Product/Service: {service}\n"
                            f"Customer's Message: '{text}'\n"
                            "REQUEST: Please provide the approved price or "
                            "deal for this customer.",
                        )
                        boss_asked = bool(boss_result)
                        if isinstance(boss_result, str):
                            # The id Meta gave the boss message, so a
                            # later delivery-failure report can be
                            # matched to this request.
                            PENDING_PRICES[sender]["boss_wamid"] = boss_result
                            _db_sync_pending(sender)
                        if not boss_asked:
                            # The boss could not be reached: say so plainly
                            # and share the boss's number instead.
                            _db_close_request(request_id, "failed")
                            PENDING_PRICES.pop(sender, None)
                            reply = (
                                "Aap ki price abhi confirm nahi ho rahi. Aap seedha "
                                f"is number par rabta kar lein: {BOSS_DISPLAY}."
                            )
                        elif _is_english(text):
                            reply = (
                                "Thank you for your interest! Let me check "
                                "the best price for you, I will get back to "
                                "you shortly."
                            )
                        else:
                            reply = (
                                "Shukriya! Main aap ke liye behtareen price "
                                "nikal raha hun, jald batata hun."
                            )
                        human_wait(reply)
                        if send_whatsapp_message(sender, reply):
                            _mark_seen(message_id)
                        else:
                            _unmark_seen(message_id)
                        continue

                    # 2) Write the reply: the AI first, the rules if the
                    # AI is not available. If a price request is already
                    # waiting, the AI is told about it, so it does not
                    # start over with a generic greeting.
                    if pending and pending["stage"] == "awaiting_boss":
                        ai_prompt = (ai_prompt or "") + (
                            " [Note: this client already asked for the "
                            f"price of {pending['service']}. The price is "
                            "being checked and is not ready yet. Do not "
                            "ask about the price again. If the client asks "
                            "about it, say the price is being checked and "
                            "will be shared as soon as it is ready. Never "
                            "mention the boss.]"
                        )
                    elif pending and pending["stage"] == "awaiting_price_acceptance":
                        ai_prompt = (ai_prompt or "") + (
                            " [Note: a price of "
                            f"{pending.get('price', '')} has already been "
                            f"shared for {pending['service']}, and the "
                            "client has been asked whether they would like "
                            "to proceed. Do not ask about the price again.]"
                        )
                    elif pending and pending["stage"] == "awaiting_order_confirmation":
                        ai_prompt = (ai_prompt or "") + (
                            " [Note: the client accepted the price of "
                            f"{pending.get('price', '')} for "
                            f"{pending['service']}, and the order is being "
                            "confirmed. Do not ask about the price again.]"
                        )
                    reply = ai_reply(
                        ai_prompt,
                        history=CONVERSATIONS.get(sender, [])[:-1],
                    )
                    if reply:
                        reply = _strip_unwanted_greeting(reply, text)
                    if reply:
                        print("Reply source: AI", flush=True)
                        ai_used = True
                    else:
                        print("Reply source: rules", flush=True)
                        ai_used = False
                        reply = fallback if fallback is not None else generate_reply(text)
                    # Remember the reply, so the next message has context.
                    _add_turn(sender, "assistant", reply)

                    # 3) Voice note in: voice note out. The voice is
                    # made from the same reply, in Urdu script. Making
                    # it already takes a few seconds, like a human
                    # typing, so there is no extra wait. If any voice
                    # step fails, the same reply goes as text instead.
                    if msg_type == "audio":
                        # The AI reply is already in Urdu script. If the
                        # AI was not available but the voice note was
                        # understood, the reply still answers the actual
                        # question, so speak that. Otherwise use the
                        # Urdu-script generic version for the voice.
                        voice_text = reply if (ai_used or transcript) else VOICE_FALLBACK
                        mp3_path, tmpdir = generate_urdu_voice(voice_text)
                        sent_as_voice = bool(
                            mp3_path and send_voice_message(sender, mp3_path)
                        )
                        if tmpdir:
                            shutil.rmtree(tmpdir, ignore_errors=True)
                        if sent_as_voice:
                            _mark_seen(message_id)
                            continue

                    # 3) Wait like a human typing, then send.
                    human_wait(reply)
                    if send_whatsapp_message(sender, reply):
                        _mark_seen(message_id)
                    else:
                        _unmark_seen(message_id)
    except Exception as error:  # noqa: BLE001 - never crash the webhook
        print("Error handling webhook:", error, flush=True)

    return jsonify({"status": "ok"}), 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)
