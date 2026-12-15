"""Telegram update handlers, split out of api/webhook.py for 2.0.

api/webhook.py keeps the HTTP entry point and the dispatchers
(process_update, handle_callback) and re-exports every handler.
"""
