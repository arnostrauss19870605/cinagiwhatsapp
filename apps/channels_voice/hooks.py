"""Telling other systems that something happened to a call.

The message carries the call's id and the caller's own reference, and is
signed. It deliberately carries nothing else: the receiver asks the API for
the details, so a forged or replayed message can never plant a transcript.
"""

import json
import logging

import requests
from django.utils import timezone

from apps.workflows.webhooks import signature

logger = logging.getLogger(__name__)

TIMEOUT = 10
# Seconds to wait before each further try: about 24 hours in all.
BACKOFF = [60, 300, 900, 3600, 3 * 3600, 6 * 3600, 12 * 3600]


def announce(workspace, event, *, call=None, attempt=None):
    from . import tasks
    from .models import WebhookSubscription

    payload = {"event": event, "sent_at": timezone.now().isoformat()}
    if call is not None:
        payload.update({"call_id": str(call.pk), "context": call.context or {}})
    if attempt is not None:
        payload.update({"attempt_id": attempt.pk, "at": attempt.at.isoformat(),
                        "contact_id": attempt.contact_id})
    for subscription in WebhookSubscription.objects.for_workspace(workspace).filter(is_active=True):
        if subscription.wants(event):
            tasks.enqueue(tasks.deliver_webhook, subscription.pk, payload)


def deliver(subscription, payload):
    """One try. Returns (ok, retry) - a 4xx will not get better by asking again."""
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    headers = {
        "Content-Type": "application/json",
        "X-Cinagi-Signature": signature(subscription.secret, body),
        "X-Cinagi-Event": payload.get("event", ""),
        "User-Agent": "Cinagi-Voice/1",
    }
    try:
        response = requests.post(subscription.url, data=body, headers=headers, timeout=TIMEOUT)
    except requests.RequestException as exc:
        _note(subscription, f"could not be reached ({exc.__class__.__name__})")
        return False, True
    if response.status_code < 300:
        type(subscription).objects.filter(pk=subscription.pk).update(
            last_success_at=timezone.now(), last_error="")
        return True, False
    _note(subscription, f"answered with an error ({response.status_code})")
    return False, response.status_code >= 500 or response.status_code == 429


def _note(subscription, problem):
    logger.warning("voice webhook %s %s", subscription.pk, problem)
    type(subscription).objects.filter(pk=subscription.pk).update(
        last_error=f"{timezone.localtime():%d %b %H:%M}: {problem}"[:255])
