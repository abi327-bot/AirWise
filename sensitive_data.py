"""Encryption helpers for browser push subscription secrets."""

import base64
import hashlib
import hmac

from cryptography.fernet import Fernet
from flask import current_app


def _fernet():
    key = current_app.config["PUSH_SUBSCRIPTION_ENCRYPTION_KEY"]
    return Fernet(key.encode("ascii") if isinstance(key, str) else key)


def encrypt_subscription_value(value):
    return _fernet().encrypt(value.encode("utf-8")).decode("ascii")


def subscription_endpoint_fingerprint(endpoint):
    key = current_app.config["PUSH_SUBSCRIPTION_ENCRYPTION_KEY"]
    raw_key = base64.urlsafe_b64decode(key.encode("ascii") if isinstance(key, str) else key)
    message = b"airwise-endpoint-fingerprint-v1:" + endpoint.encode("utf-8")
    return hmac.new(raw_key, message, hashlib.sha256).hexdigest()
