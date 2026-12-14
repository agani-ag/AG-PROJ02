"""Slow work done after the page has gone back to the browser.

PythonAnywhere runs web apps without threads, so there is no background worker to hand a
two-second Gmail send to. What there is: Django fires `request_finished` when the server
closes the response — after the reply has been sent — and that is the one safe place to do
slow work without the person waiting on it.

    after_reply.later(send_claimed, invoice.pk)

queues a call for once the current save has committed (so a rolled-back save never acts)
and the request has answered. Anything queued outside a request — a management command, a
cron that doesn't finish the request normally — simply isn't run here, which is why every
user of this also has a cron that sweeps up what's left.
"""
import contextvars
import logging

from django.core.signals import request_finished
from django.db import transaction
from django.dispatch import receiver

log = logging.getLogger(__name__)

_queue = contextvars.ContextVar("gstsync_after_reply", default=None)


def later(fn, *args):
    """Run fn(*args) once this save commits and the reply has gone. Never raises."""
    def add():
        queue = _queue.get()
        if queue is None:
            queue = []
            _queue.set(queue)
        queue.append((fn, args))
    transaction.on_commit(add)


@receiver(request_finished, dispatch_uid="gstsync_after_reply")
def _run(sender, **kwargs):
    queue = _queue.get()
    if not queue:
        return
    _queue.set(None)                            # never carried into the next request
    for fn, args in queue:
        try:
            fn(*args)
        except Exception:                       # noqa: BLE001 — the reply has already gone
            log.exception("After-reply work (%s) failed", getattr(fn, "__name__", fn))
