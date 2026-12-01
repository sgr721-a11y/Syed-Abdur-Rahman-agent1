"""
Vercel serverless entry point for the Hamqadam Printers WhatsApp webhook.

Vercel runs files under api/ as serverless functions. This file imports
the same Flask app from app.py (one folder up), so the Render version and
the Vercel version share exactly the same reply rules — nothing is
duplicated, and app.py is not changed for Vercel.

Vercel's Python runtime serves a Flask app exposed here as `app`.
No gunicorn is used on Vercel: it is serverless, not a long-running server.

Routes (via vercel.json rewrites):
  GET  /webhook  -> Meta verification (hub.mode / hub.verify_token)
  POST /webhook  -> incoming client message, reply via WhatsApp Cloud API
  GET  /         -> health check
"""

import os
import sys

# app.py lives in the webhook/ folder, one level above api/.
# Add that folder to the import path so `from app import app` works
# both on Vercel and when testing locally.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import app  # noqa: E402  (import after sys.path setup)

# Vercel looks for `app` in this module.
__all__ = ["app"]
