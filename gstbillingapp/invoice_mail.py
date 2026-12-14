"""Mailing an invoice to the customer — by itself when the invoice is made, or by hand.

The rule is short: an invoice is mailed when it is created, to the customer's email, from
the business's own Gmail. No email on the customer, or no mail set up for the business,
and nothing is sent — and nothing is queued to go out later by surprise either.

How it gets sent without slowing the counter down
-------------------------------------------------
Signing in to Gmail and sending takes a second or two, and a busy counter makes invoices
back to back, so the mail does not go out while the invoice is being saved. Instead:

  1. Creating an invoice marks it `mail_pending` (only if it can actually be mailed).
  2. Once the page has been sent back to the browser, the same request sends it — see
     after_reply.py for why that is the safe place on a host with no threads.
  3. If that never ran (a worker restarted, say), /cron/syncup sends what is still pending.

Whichever gets there first claims the invoice by flipping `mail_pending` off in a single
UPDATE, so the two can never both send it.

Three places make invoices — the invoice form and two quotation conversions — so the trigger
is a signal on the model, not code in any one view.
"""
import json
import logging

import num2words
from django.db.models import Sum
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.template.loader import render_to_string
from django.utils import timezone

from . import after_reply, business_mail
from .models import Book, BookLog, Invoice, UserProfile

log = logging.getLogger(__name__)

# Gmail allows a free account about 500 recipients a day, and the cron runs every 15
# minutes; this is plenty for the stragglers it exists to catch.
CRON_BATCH = 20


# --------------------------------------------------------------------------- #
# Who it goes to, and whether it can go at all
# --------------------------------------------------------------------------- #
def recipient(invoice):
    """The customer's email, or "" — the address on the customer as it stands now."""
    customer = invoice.invoice_customer
    return ((customer.customer_email or "").strip() if customer else "")


def _profile(invoice):
    return UserProfile.objects.filter(user_id=invoice.user_id).first()


def mail_ready(profile):
    return bool(profile and profile.smtp_password and (profile.business_email or "").strip())


def number(invoice):
    """How the invoice is numbered on paper: plain for GST invoices, INV- for the rest."""
    return str(invoice.invoice_number) if invoice.is_gst else "INV-%s" % invoice.invoice_number


# --------------------------------------------------------------------------- #
# The mail itself
# --------------------------------------------------------------------------- #

def _side(signed):
    """A ledger figure (negative = the customer owes) as an amount and which way it lies."""
    return {"amount": abs(round(signed, 2)),
            "kind": "owes" if signed < -0.004 else ("advance" if signed > 0.004 else "clear")}


def invoice_balance(invoice, invoice_total):
    """The customer's whole account with this invoice counted in, set out as the balance
    before it, the invoice itself, and the total — so it's plain the invoice is included.

    Normally the invoice is already on the ledger by the time its mail is built: the
    invoice is posted to the books before the page goes back, and the mail goes after.
    If it isn't — a ledger entry removed by hand, say — its amount is added here, and an
    invoice that is on the ledger is never counted twice."""
    signed = 0.0
    if invoice.invoice_customer_id:
        signed = (Book.objects.filter(user_id=invoice.user_id,
                                      customer_id=invoice.invoice_customer_id)
                  .aggregate(t=Sum("current_balance"))["t"] or 0.0)
    on_ledger = bool(invoice.pk) and BookLog.objects.filter(
        associated_invoice_id=invoice.pk, is_active=True).exists()
    total = signed if on_ledger else signed - invoice_total     # the ledger's minus = owed
    return {"previous": _side(total + invoice_total), "this": round(invoice_total, 2),
            "total": _side(total), "as_of": timezone.localtime().strftime("%d %b %Y")}


def _num(value):
    """A stored amount as a float. The invoice JSON holds numbers and strings alike."""
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _qty(value):
    """2.0 reads as 2; 2.5 stays 2.5."""
    n = _num(value)
    return int(n) if n == int(n) else n


def _signature(profile):
    """Who signs the mail: the brand, and under it the registered business name."""
    brand = (profile.business_brand or "").strip()
    title = (profile.business_title or "").strip()
    if not brand:
        brand, title = title, ""
    return {"sign_brand": brand or "Us",
            "sign_title": title if title and title.upper() != brand.upper() else ""}


def build(invoice, profile):
    """(subject, plain text, html) for this invoice."""
    data = json.loads(invoice.invoice_json or "{}")
    business = (profile.business_brand or profile.business_title or "").strip() or "Us"
    kind = "Tax Invoice" if invoice.is_gst else "Invoice"

    lines = [{
        "name": (it.get("invoice_product") or "").strip(),
        "model": (it.get("invoice_model_no") or "").strip(),
        "hsn": (str(it.get("invoice_hsn") or "")).strip(),
        "qty": _qty(it.get("invoice_qty")),
        "rate": _num(it.get("invoice_rate_without_gst")),
        "amount": _num(it.get("invoice_amt_without_gst")),
        "gst": _qty(it.get("invoice_gst_percentage")),
        "discount": _qty(it.get("invoice_discount")),
    } for it in data.get("items") or []]
    totals = {
        "taxable": _num(data.get("invoice_total_amt_without_gst")),
        "cgst": _num(data.get("invoice_total_amt_cgst")),
        "sgst": _num(data.get("invoice_total_amt_sgst")),
        "igst": _num(data.get("invoice_total_amt_igst")),
        "round_off": _num(data.get("invoice_round_off")),
        "total": _num(data.get("invoice_total_amt_with_gst")),
    }
    try:
        words = num2words.num2words(int(round(totals["total"])), lang="en_IN").title()
    except (ValueError, TypeError, NotImplementedError):
        words = ""
    bank = profile.bankdetails
    if bank and not (bank.account_number or bank.upi_id):
        bank = None                             # nothing a customer could pay into

    context = {
        "invoice": invoice, "profile": profile, "business": business, "kind": kind,
        "number": number(invoice), "lines": lines, "totals": totals, "words": words,
        "bank": bank, "igst": bool(data.get("igstcheck")),
        "account": invoice_balance(invoice, totals["total"]),
        **_signature(profile),
        "customer": {"name": (data.get("customer_name") or "").strip(),
                     "address": (data.get("customer_address") or "").strip(),
                     "phone": (data.get("customer_phone") or "").strip(),
                     "gst": (data.get("customer_gst") or "").strip()},
    }
    subject = "%s %s from %s — ₹%s" % (kind, context["number"], business,
                                       "{:,.2f}".format(totals["total"]))
    html = render_to_string("invoices/invoice_email.html", context)
    text = render_to_string("invoices/invoice_email.txt", context)
    return subject, text, html


def _record(invoice_id, *, to="", error="", message_id="", subject=""):
    if error:
        Invoice.objects.filter(pk=invoice_id).update(mail_error=error[:300])
    else:
        Invoice.objects.filter(pk=invoice_id).update(
            mail_sent_at=timezone.now(), mail_sent_to=to, mail_error="",
            mail_message_id=message_id[:255], mail_subject=subject[:255])


def deliver(invoice):
    """Send it now. (ok, message). Never raises — a failure is recorded on the invoice."""
    to = recipient(invoice)
    if not to:
        return False, "This customer has no email."
    profile = _profile(invoice)
    if not mail_ready(profile):
        return False, "Mail isn't set up for your business yet — Profile → Edit → Mail."
    try:
        subject, text, html = build(invoice, profile)
        message_id = business_mail.send(profile, to, subject, text, html=html)
    except business_mail.MailError as e:
        _record(invoice.pk, error=str(e))
        return False, str(e)
    except Exception as e:                      # noqa: BLE001 — a broken invoice mustn't 500
        log.exception("Building invoice mail %s failed", invoice.pk)
        _record(invoice.pk, error="Couldn't prepare the mail: %s" % e.__class__.__name__)
        return False, "Couldn't prepare the mail."
    _record(invoice.pk, to=to, message_id=message_id or "", subject=subject)
    return True, "Mailed to %s." % to


# --------------------------------------------------------------------------- #
# When a mailed invoice is deleted
# --------------------------------------------------------------------------- #
def cancellation(invoice):
    """What a cancellation needs, taken before the invoice is deleted — or None.

    Only an invoice that actually reached a customer gets one: tell nobody about an invoice
    they never had. It goes to the address the invoice went to, as a reply to that mail, so
    it lands in the same conversation rather than as a new, unexplained message."""
    if not (invoice.mail_sent_at and invoice.mail_sent_to):
        return None
    profile = _profile(invoice)
    if not mail_ready(profile):
        return None
    data = json.loads(invoice.invoice_json or "{}")
    return {
        "user_id": invoice.user_id, "customer_id": invoice.invoice_customer_id,
        "to": invoice.mail_sent_to, "reply_to": invoice.mail_message_id,
        "subject": invoice.mail_subject, "number": number(invoice),
        "kind": "Tax Invoice" if invoice.is_gst else "Invoice",
        "date": invoice.invoice_date, "total": _num(data.get("invoice_total_amt_with_gst")),
        "customer": (data.get("customer_name") or "").strip(),
        # Where the account stood with the invoice still in it, to compare with afterwards.
        "ledger_before": _ledger(invoice.user_id, invoice.invoice_customer_id),
        "on_ledger": BookLog.objects.filter(associated_invoice_id=invoice.pk,
                                            is_active=True).exists(),
    }


def _ledger(user_id, customer_id):
    """The customer's signed ledger balance (negative = owed), or None with no account."""
    if not customer_id:
        return None
    rows = Book.objects.filter(user_id=user_id, customer_id=customer_id)
    if not rows.exists():
        return None
    return rows.aggregate(t=Sum("current_balance"))["t"] or 0.0


def cancelled_balance(notice):
    """The account once the invoice is gone, set out as the invoice mail set it out.

    The statement — previous balance, less the cancelled invoice, equals what's left — is
    only shown when the ledger really did drop the invoice. A business can delete an invoice
    and keep its ledger entry, and the mail must never quote a figure the books disagree
    with; then it shows the balance as it plainly stands."""
    now = _ledger(notice["user_id"], notice["customer_id"])
    if now is None:
        return None
    before, total = notice.get("ledger_before"), notice["total"]
    removed = (notice.get("on_ledger") and before is not None
               and abs((now - before) - total) < 0.01)
    account = {"total": _side(now), "removed": bool(removed),
               "as_of": timezone.localtime().strftime("%d %b %Y")}
    if removed:
        account.update(previous=_side(before), this=round(total, 2))
    return account


def send_cancellation(notice):
    """Mail the cancellation, once the invoice and its book entries are gone — so the
    balance it quotes is the one that now stands. (ok, message); never raises."""
    if not notice:
        return None
    profile = UserProfile.objects.filter(user_id=notice["user_id"]).first()
    if not mail_ready(profile):
        return False, "Mail isn't set up any more."
    business = (profile.business_brand or profile.business_title or "").strip() or "Us"
    context = {**notice, "profile": profile, "business": business,
               "account": cancelled_balance(notice), **_signature(profile)}
    original = notice["subject"] or "%s %s from %s" % (notice["kind"], notice["number"], business)
    # The same subject, answered: with the headers below, this is what keeps the thread.
    subject = original if original.lower().startswith("re:") else "Re: " + original
    try:
        text = render_to_string("invoices/invoice_cancel_email.txt", context)
        html = render_to_string("invoices/invoice_cancel_email.html", context)
        business_mail.send(profile, notice["to"], subject, text, html=html,
                           reply_to=notice["reply_to"] or None)
    except business_mail.MailError as e:
        return False, str(e)
    except Exception as e:                      # noqa: BLE001 — the invoice is already gone
        log.exception("Cancellation mail for %s failed", notice["number"])
        return False, "Couldn't prepare the mail: %s" % e.__class__.__name__
    return True, "Cancellation mailed to %s." % notice["to"]


def _claim(invoice_id):
    """Take a pending invoice for sending. True for exactly one caller, ever."""
    return Invoice.objects.filter(pk=invoice_id, mail_pending=True).update(
        mail_pending=False) == 1


def send_claimed(invoice_id):
    if not _claim(invoice_id):
        return None                             # somebody else already has it
    invoice = (Invoice.objects.select_related("invoice_customer")
               .filter(pk=invoice_id).first())
    return deliver(invoice) if invoice else None


# --------------------------------------------------------------------------- #
# When an invoice is made
# --------------------------------------------------------------------------- #
@receiver(post_save, sender=Invoice, dispatch_uid="invoice_mail_on_create")
def _invoice_created(sender, instance, created, raw=False, **kwargs):
    if not created or raw or not recipient(instance) or not mail_ready(_profile(instance)):
        return                                  # no email, no mail set up: nothing at all
    Invoice.objects.filter(pk=instance.pk).update(mail_pending=True)
    # Once committed — an invoice that was rolled back must never be mailed — and once
    # the page has gone back, so saving it is no slower.
    after_reply.later(send_claimed, instance.pk)


def send_pending():
    """For /cron/syncup: invoices whose mail never went out after their reply — a worker
    restarted mid-send, say. Racing the request that made them is harmless: the claim
    lets exactly one of the two send. Returns how many went."""
    ids = list(Invoice.objects.filter(mail_pending=True)
               .order_by("id").values_list("id", flat=True)[:CRON_BATCH])
    sent = 0
    for invoice_id in ids:
        result = send_claimed(invoice_id)
        sent += 1 if result and result[0] else 0
    return sent


# --------------------------------------------------------------------------- #
# What the invoice page shows
# --------------------------------------------------------------------------- #
def status(invoice, profile=None):
    """Everything the invoice viewer needs to draw its mail line and button."""
    profile = profile or _profile(invoice)
    to = recipient(invoice)
    if not to:
        state = "no_email"
    elif invoice.mail_pending:
        state = "sending"
    elif invoice.mail_sent_at:
        state = "sent"
    elif invoice.mail_error:
        state = "failed"
    elif not mail_ready(profile):
        state = "not_set_up"
    else:
        state = "not_sent"
    return {
        "state": state, "to": to,
        "sent_to": invoice.mail_sent_to,
        "sent_at": (timezone.localtime(invoice.mail_sent_at).strftime("%d %b %Y, %I:%M %p")
                    if invoice.mail_sent_at else ""),
        "error": invoice.mail_error,
        "can_send": bool(to) and mail_ready(profile) and not invoice.mail_pending,
    }
