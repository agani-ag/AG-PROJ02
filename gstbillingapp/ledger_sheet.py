"""
The ledger spreadsheet: a ledger shown as an Excel-like grid where cells are edited,
rows added or marked for deleting, and everything goes in with one Save.

Shared by the customer ledger (BookLog, views/books.py) and the vendor ledger
(PurchaseLog, views/vendor_purchase.py). Each one says what differs: its type names,
its text columns, how amounts round, which rows are locked, and what to do after a save.
One template, templates/sheets/ledger_sheet.html, draws both.

A save is all-or-nothing: every row is checked first, and if any is wrong nothing is
saved and each bad row gets its message back.
"""
import datetime
import json

from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone

PAID, PURCHASE, RETURN, OTHER = 0, 1, 2, 3
TYPE_COLORS = ['#15803d', '#dc2626', '#d97706', '#2563eb']   # by type id 0..3


def signed(kind, amount):
    """Both ledgers keep purchases negative, payments and returns positive, and leave
    'other' entries with the sign they were given."""
    if kind == PURCHASE:
        return -abs(amount)
    if kind == OTHER:
        return amount
    return abs(amount)


def when(day, keep=None):
    """A date from the sheet as a datetime: an edited entry keeps its time of day,
    a new one takes the time now."""
    clock = timezone.localtime(keep) if keep else timezone.localtime()
    return timezone.make_aware(datetime.datetime.combine(day, clock.time().replace(microsecond=0)))


def rows(entries, types, texts, lock=None, active=None):
    out = []
    for e in entries:
        row = {
            'id': e.id,
            'date': timezone.localtime(e.date).strftime('%Y-%m-%d') if e.date else '',
            'type': types.get(e.change_type, e.get_change_type_display()),
            'amount': e.change,
            'locked': lock(e) if lock else '',
            'active': bool(active(e)) if active else True,
        }
        for t in texts:
            row[t['field']] = getattr(e, t['field']) or ''
        out.append(row)
    return out


def config(save_url, types, texts, owe_when_positive, abs_totals=False, locked_hint=''):
    """What the page needs to draw the grid (sent as JSON)."""
    return {
        'save_url': save_url,
        'types': list(types.values()),
        'colors': {label: TYPE_COLORS[n] for n, label in types.items()},
        'purchase': types[PURCHASE],
        'other': types[OTHER],
        'texts': texts,
        'owe_when_positive': owe_when_positive,
        'abs_totals': abs_totals,
        'locked_hint': locked_hint,
    }


def save(request, existing, *, types, texts, rounding, make, remove, lock=None, finish=None):
    """Apply one Save. `existing` maps id -> entry for this ledger only, so an id from
    anywhere else is refused. Returns a JsonResponse on errors, else (saved, deleted)."""
    try:
        sent = json.loads(request.body or b'{}').get('rows') or []
    except (ValueError, AttributeError):
        sent = None
    if not isinstance(sent, list):
        return JsonResponse({'ok': False, 'error': 'Could not read the sheet.'}, status=400)

    type_ids = {label: n for n, label in types.items()}
    errors, plan, removals = {}, [], []
    for row in sent:
        if not isinstance(row, dict):
            continue
        key = str(row.get('key', ''))
        entry = None
        if row.get('id'):
            try:
                entry = existing.get(int(row['id']))
            except (TypeError, ValueError):
                entry = None
            if entry is None:
                errors[key] = "This entry is no longer in the ledger."
                continue
            if lock and lock(entry):
                errors[key] = "This entry can't be changed here."
                continue
            if row.get('delete'):
                removals.append(entry)
                continue

        problems = []
        try:
            day = datetime.datetime.strptime(str(row.get('date') or '').strip(), '%Y-%m-%d').date()
        except ValueError:
            day = None
            problems.append("date")
        kind = type_ids.get(str(row.get('type') or '').strip())
        if kind is None:
            problems.append("type")
        try:
            amount = rounding(float(str(row.get('amount')).replace(',', '').strip()))
        except (TypeError, ValueError):
            amount = None
        if not amount:
            problems.append("amount")
        values = {}
        for t in texts:
            value = str(row.get(t['field']) or '').strip()
            if t.get('required') and not value:
                problems.append(t['label'].lower())
            elif len(value) > t['max']:
                problems.append("%s (%d letters at most)" % (t['label'].lower(), t['max']))
            values[t['field']] = value
        if problems:
            errors[key] = "Check the " + ", ".join(problems) + "."
            continue
        plan.append((entry, day, kind, signed(kind, amount), values))

    if errors:
        return JsonResponse({'ok': False, 'errors': errors,
                             'error': 'Nothing was saved. Fix the rows marked in red.'}, status=400)

    with transaction.atomic():
        for entry in removals:
            remove(entry)
        for entry, day, kind, amount, values in plan:
            if entry is None:
                entry = make()
                entry.date = when(day)
            elif entry.date is None or timezone.localtime(entry.date).date() != day:
                entry.date = when(day, entry.date)
            entry.change_type = kind
            entry.change = amount
            for field, value in values.items():
                setattr(entry, field, value)
            entry.save()
        if finish:
            finish()
    return len(plan), len(removals)
