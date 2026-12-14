"""Encrypting a secret GSTSync has to be able to read back — a business's Gmail App Password.

A password people sign in *with* is hashed, because it only ever has to be checked. A
password GSTSync signs in to somebody else *as* can't be: SMTP needs the real thing. So it
is encrypted, with a key that lives in settings and never in the database. The database
file travels — it goes to Telegram every night, it can be opened on the console's Data
page — and with this, a copy of it alone doesn't give anybody a business's mailbox.

Standard library only, so it needs nothing installed on a free host. The construction is a
textbook one, not an invention: HMAC-SHA256 used as a keystream in counter mode with a
random nonce, then encrypt-then-MAC with a second, separate HMAC key, checked in constant
time. Both keys come from settings.SECRET_KEY under their own labels.

Changing SECRET_KEY makes every sealed value unreadable — the business re-enters it. The
"s1:" prefix leaves room to move to another scheme later without guessing what a stored
value is.
"""
import base64
import hashlib
import hmac
import secrets

from django.conf import settings

PREFIX = "s1:"
_NONCE = 16
_TAG = 32


class Unreadable(ValueError):
    """The value was altered, is not one of ours, or was sealed under another key."""


def _keys():
    root = settings.SECRET_KEY.encode("utf-8")
    enc = hmac.new(root, b"gstsync/secretbox/v1/encrypt", hashlib.sha256).digest()
    mac = hmac.new(root, b"gstsync/secretbox/v1/authenticate", hashlib.sha256).digest()
    return enc, mac


def _keystream(key, nonce, length):
    out = bytearray()
    block = 0
    while len(out) < length:
        out += hmac.new(key, nonce + block.to_bytes(8, "big"), hashlib.sha256).digest()
        block += 1
    return bytes(out[:length])


def _xor(data, stream):
    return bytes(a ^ b for a, b in zip(data, stream))


def seal(text):
    """Encrypt `text` into a string safe to store in a text column."""
    enc, mac = _keys()
    nonce = secrets.token_bytes(_NONCE)
    plain = text.encode("utf-8")
    body = _xor(plain, _keystream(enc, nonce, len(plain)))
    tag = hmac.new(mac, PREFIX.encode() + nonce + body, hashlib.sha256).digest()
    return PREFIX + base64.urlsafe_b64encode(nonce + body + tag).decode("ascii")


def unseal(value):
    """Decrypt what seal() produced. Raises Unreadable rather than returning garbage."""
    if not value or not value.startswith(PREFIX):
        raise Unreadable("not a sealed value")
    try:
        raw = base64.urlsafe_b64decode(value[len(PREFIX):].encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        raise Unreadable("not a sealed value")
    if len(raw) < _NONCE + _TAG:
        raise Unreadable("too short")
    nonce, body, tag = raw[:_NONCE], raw[_NONCE:-_TAG], raw[-_TAG:]
    enc, mac = _keys()
    expected = hmac.new(mac, PREFIX.encode() + nonce + body, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):
        raise Unreadable("altered, or sealed under a different SECRET_KEY")
    return _xor(body, _keystream(enc, nonce, len(body))).decode("utf-8")
