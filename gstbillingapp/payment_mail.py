"""Mailing the customer a receipt when their payment is received.

Same rule as invoices: it goes from the business's own Gmail to the customer's email, and
only when both exist. No email on the customer, or no mail set up, and nothing is sent or
queued for later.

When is a payment "received"?
-----------------------------
When it starts to count on the books — the moment the SyncUp push for payments uses too:

  * recorded on the desktop, or by an admin in the staff app: at once;
  * recorded by a regular employee: only once an admin approves it, never while it waits
    (a payment that's then rejected must not have produced a receipt);
  * an entry converted to "Paid" from the pending list — a cheque clearing, say.

Editing a payment that already counted sends nothing more, so correcting a note can't
mail the customer a second receipt.

It goes out after the page has gone back (after_reply.py), with /cron/syncup sweeping up
anything that didn't, and a claim on `mail_pending` so the two never both send it.
"""
import logging

import num2words
from django.db.models import Sum
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver
from django.template.loader import render_to_string
from django.utils import timezone

from . import after_reply, business_mail
from .invoice_mail import _side, _signature, mail_ready
from .models import Book, BookLog, UserProfile

log = logging.getLogger(__name__)

CRON_BATCH = 20


def _counts(change_type, is_active):
    return change_type == 0 and bool(is_active)


def _customer(entry):
    book = entry.parent_book
    return book.customer if book else None


def recipient(entry):
    customer = _customer(entry)
    return (customer.customer_email or "").strip() if customer else ""


def _profile(entry):
    book = entry.parent_book
    return UserProfile.objects.filter(user_id=book.user_id).first() if book else None


# --------------------------------------------------------------------------- #
# When a payment comes to count
# --------------------------------------------------------------------------- #
@receiver(pre_save, sender=BookLog, dispatch_uid="payment_mail_before")
def _before(sender, instance, raw=False, **kwargs):
    """Remember whether this entry already counted as a payment before this save."""
    if raw or not instance.pk:
        instance._payment_counted = False
        return
    row = (BookLog.objects.filter(pk=instance.pk)
           .values_list("change_type", "is_active").first())
    instance._payment_counted = bool(row) and _counts(*row)


@receiver(post_save, sender=BookLog, dispatch_uid="payment_mail_saved")
def _saved(sender, instance, created, raw=False, **kwargs):
    if raw or not _counts(instance.change_type, instance.is_active):
        return
    if getattr(instance, "_payment_counted", False):
        return                                  # it counted already: an edit, not a payment
    if instance.mail_sent_at or not recipient(instance) or not mail_ready(_profile(instance)):
        return                                  # no email, no mail set up: nothing at all
    BookLog.objects.filter(pk=instance.pk).update(mail_pending=True)
    after_reply.later(send_claimed, instance.pk)


# --------------------------------------------------------------------------- #
# The receipt
# --------------------------------------------------------------------------- #
def account(entry, amount):
    """The customer's whole account with this payment taken off, as previous balance less
    the payment equals what's left — the same shape as the invoice mail's."""
    book = entry.parent_book
    signed = (Book.objects.filter(user_id=book.user_id, customer_id=book.customer_id)
              .aggregate(t=Sum("current_balance"))["t"] or 0.0)
    return {"previous": _side(signed - amount), "this": round(amount, 2),
            "total": _side(signed), "as_of": timezone.localtime().strftime("%d %b %Y")}


def build(entry, profile):
    """(subject, plain text, html) for this payment."""
    amount = abs(float(entry.change or 0))
    customer = _customer(entry)
    business = (profile.business_brand or profile.business_title or "").strip() or "Us"
    try:
        words = num2words.num2words(int(round(amount)), lang="en_IN").title()
    except (ValueError, TypeError, NotImplementedError):
        words = ""
    when = timezone.localtime(entry.date) if entry.date else timezone.localtime()
    note = (entry.description or "").strip()
    context = {
        "entry": entry, "profile": profile, "business": business, "amount": amount,
        "words": words, "when": when, "receipt": "R-%d" % entry.pk,
        # The ledger's own stock phrases say nothing to a customer; a real note does.
        "note": "" if note.lower() in ("", "payment (mobile)") else note,
        "collected_by": entry.recorded_by.name if entry.recorded_by_id else "",
        "customer": {"name": (customer.customer_name or "").strip() if customer else ""},
        "account": account(entry, amount),
        **_signature(profile),
    }
    subject = "Payment received — ₹%s — %s" % ("{:,.2f}".format(amount), business)
    return (subject,
            render_to_string("payments/payment_email.txt", context),
            render_to_string("payments/payment_email.html", context))


def deliver(entry):
    """Send the receipt now. (ok, message). Never raises; a failure is kept on the entry."""
    to = recipient(entry)
    profile = _profile(entry)
    if not to or not mail_ready(profile):
        return False, "No email on this customer, or mail isn't set up."
    try:
        subject, text, html = build(entry, profile)
        business_mail.send(profile, to, subject, text, html=html)
    except business_mail.MailError as e:
        BookLog.objects.filter(pk=entry.pk).update(mail_error=str(e)[:300])
        return False, str(e)
    except Exception as e:                      # noqa: BLE001 — a bad entry mustn't 500
        log.exception("Payment receipt %s failed", entry.pk)
        BookLog.objects.filter(pk=entry.pk).update(
            mail_error="Couldn't prepare the mail: %s" % e.__class__.__name__)
        return False, "Couldn't prepare the mail."
    BookLog.objects.filter(pk=entry.pk).update(mail_sent_at=timezone.now(), mail_error="")
    return True, "Receipt mailed to %s." % to


def send_claimed(entry_id):
    """Take a pending receipt for sending — True for exactly one caller, ever — and send."""
    if not BookLog.objects.filter(pk=entry_id, mail_pending=True).update(mail_pending=False):
        return None
    entry = (BookLog.objects.select_related("parent_book__customer", "recorded_by")
             .filter(pk=entry_id).first())
    # Rejected or reversed since it was queued? Then it's no longer a payment received.
    if entry is None or not _counts(entry.change_type, entry.is_active):
        return None
    return deliver(entry)


def send_pending():
    """For /cron/syncup: receipts that never went out after their reply. Returns a count."""
    ids = list(BookLog.objects.filter(mail_pending=True)
               .order_by("id").values_list("id", flat=True)[:CRON_BATCH])
    sent = 0
    for entry_id in ids:
        result = send_claimed(entry_id)
        sent += 1 if result and result[0] else 0
    return sent
