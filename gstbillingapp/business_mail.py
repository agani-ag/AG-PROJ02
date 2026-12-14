"""Sending mail from a business's own Gmail, with a Google App Password.

Each business sends as itself, from the address already on its profile (business_email),
so a customer's reply goes to the shop and the mail sits in the shop's own Sent folder.
Gmail's SMTP is used because it is free and the free PythonAnywhere plan allows it.

Only an App Password is accepted: 16 letters, made under the Google account's Security
settings, and only offered once 2-Step Verification is on. Insisting on that shape means a
business's real Google password is never stored here, even by mistake — and Gmail refuses
real passwords over SMTP anyway.
"""
import re
import smtplib
import socket
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from django.utils import timezone

from . import secretbox

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
# A button is waiting on this, so it has to give up in reasonable time.
SMTP_TIMEOUT = 15


class MailError(Exception):
    """Something to tell the business, in words they can act on."""


def clean_app_password(raw):
    """The 16 letters, without the spaces Google shows them with — or MailError."""
    value = re.sub(r"\s+", "", raw or "")
    if not re.fullmatch(r"[A-Za-z]{16}", value):
        raise MailError("An App Password is 16 letters — Google shows it as four groups of "
                        "four. Your normal Google password won't work here.")
    return value.lower()


MAX_BCC = 5


def clean_bcc(raw):
    """"a@x.com, b@y.com" -> ["a@x.com", "b@y.com"], or MailError naming the bad one.

    Every one of these goes on every mail, and each counts against Gmail's daily allowance,
    so a handful is plenty."""
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email
    out = []
    for part in re.split(r"[,;\s]+", raw or ""):
        part = part.strip()
        if not part:
            continue
        try:
            validate_email(part)
        except ValidationError:
            raise MailError("“%s” isn't an email address." % part)
        if part.lower() not in (a.lower() for a in out):
            out.append(part)
    if len(out) > MAX_BCC:
        raise MailError("Up to %d BCC addresses — every one is added to every mail." % MAX_BCC)
    return out


def save_bcc(profile, raw):
    profile.smtp_bcc = ", ".join(clean_bcc(raw))
    profile.save(update_fields=["smtp_bcc"])
    return profile.smtp_bcc


def bcc_list(profile):
    try:
        return clean_bcc(profile.smtp_bcc)
    except MailError:
        return []                               # a bad stored value must not block mail


def has_password(profile):
    return bool(profile.smtp_password)


def save_password(profile, raw):
    """Encrypt and keep it. Anything saved before is no longer verified."""
    profile.smtp_password = secretbox.seal(clean_app_password(raw))
    profile.smtp_verified_at = None
    profile.save(update_fields=["smtp_password", "smtp_verified_at"])


def clear_password(profile):
    profile.smtp_password = ""
    profile.smtp_verified_at = None
    profile.save(update_fields=["smtp_password", "smtp_verified_at"])


def _password(profile):
    if not profile.smtp_password:
        raise MailError("No App Password saved yet.")
    try:
        return secretbox.unseal(profile.smtp_password)
    except secretbox.Unreadable:
        # Sealed under a different SECRET_KEY — a server move or a key change.
        raise MailError("The saved App Password can't be read any more — please enter it "
                        "again.")


def _sender(profile):
    address = (profile.business_email or "").strip()
    if not address:
        raise MailError("Add your business email on your profile first — that's the Gmail "
                        "account mail is sent from.")
    return address


def send(profile, to, subject, body, html=None, reply_to=None):
    """Send one mail from the business's Gmail. Returns its Message-ID. Raises MailError.

    `body` is the plain-text version and is always sent; with `html`, the mail carries both
    and each mail client shows the richer one it can. `reply_to` is the Message-ID of an
    earlier mail: this one then joins that conversation instead of starting a new one."""
    sender = _sender(profile)
    password = _password(profile)
    msg = EmailMessage()
    name = (profile.business_brand or profile.business_title or "").strip()
    msg["From"] = "%s <%s>" % (name, sender) if name else sender
    msg["To"] = to
    # Gmail's sender removes the Bcc header before the mail leaves, so nobody sees it —
    # but every address in it still gets the copy.
    hidden = [a for a in bcc_list(profile) if a.lower() != to.lower()]
    if hidden:
        msg["Bcc"] = ", ".join(hidden)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    message_id = make_msgid(domain=sender.split("@")[-1])
    msg["Message-ID"] = message_id
    if reply_to:
        # Both are needed: In-Reply-To names the mail being answered, References carries the
        # chain, and mail clients thread on either.
        msg["In-Reply-To"] = reply_to
        msg["References"] = reply_to
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT) as smtp:
            smtp.starttls()
            smtp.login(sender, password)
            smtp.send_message(msg)
    except smtplib.SMTPAuthenticationError:
        raise MailError("Gmail refused the sign-in. Check that %s is the Google account the "
                        "App Password was made for, and that the App Password hasn't been "
                        "removed." % sender)
    except smtplib.SMTPRecipientsRefused:
        raise MailError("Gmail refused the address %s." % to)
    except (smtplib.SMTPException, OSError, socket.timeout) as e:
        raise MailError("Couldn't get through to Gmail: %s" % (e.__class__.__name__,))
    return message_id


def verify(profile):
    """Sign in and send a test mail to the business's own address. (ok, message).

    Signing in alone would prove the password; sending proves the mail actually goes out,
    which is the thing that matters. It goes to the business itself, so nobody else is
    mailed by pressing the button."""
    try:
        sender = _sender(profile)
        send(profile, sender, "GSTSync mail is working",
             "This is a test from GSTSync.\n\n"
             "Mail from your business will be sent from %s. Nothing else to do — you can "
             "delete this message.\n" % sender)
    except MailError as e:
        if profile.smtp_verified_at:
            profile.smtp_verified_at = None
            profile.save(update_fields=["smtp_verified_at"])
        return False, str(e)
    profile.smtp_verified_at = timezone.now()
    profile.save(update_fields=["smtp_verified_at"])
    return True, "Sent a test mail to %s — check that inbox." % sender
