"""Placing a call and following it to its end.

The rule that keeps the softphone safe: the number that gets dialled is
always the one on the Call row, written here, on the server. The browser
only ever presents a ticket that names a row; it cannot name a number.
"""

import datetime as dt
import logging

from django.db import transaction
from django.utils import timezone

from apps.core.audit import audit

from . import numbers
from .models import Call, VoiceChannel, digest
from .transport.twilio_voice import call_blocked

logger = logging.getLogger(__name__)

STALE_QUEUED_MINUTES = 5
REPEAT_MINUTES = 10


class CallRefused(Exception):
    """The call will not be placed. The message is shown to the person as it is."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


def membership_for(user, workspace):
    from apps.workspaces.models import WorkspaceMembership

    if user is None or workspace is None:
        return None
    return WorkspaceMembership.objects.filter(
        user=user, workspace=workspace, is_active=True, workspace__is_active=True
    ).first()


def live_call(agent, workspace=None):
    """The call this person is on right now, if any. One call per person, across workspaces."""
    fresh = timezone.now() - dt.timedelta(minutes=STALE_QUEUED_MINUTES)
    calls = Call.objects.filter(agent=agent, status__in=Call.LIVE).exclude(
        status=Call.Status.QUEUED, queued_at__lt=fresh
    )
    if workspace is not None:
        calls = calls.filter(workspace=workspace)
    return calls.order_by("-queued_at").first()


def place_call(workspace, agent, to, *, contact=None, conversation=None, context=None, api_key=None):
    """Create the Call row and its one-time ticket. Returns (call, raw ticket). Raises CallRefused."""
    from apps.contacts.models import Contact
    from apps.inbox.models import Conversation

    channel = VoiceChannel.for_workspace(workspace)
    if channel is None:
        raise CallRefused("This workspace has no phone number for calls yet.", 409)
    if not channel.can_call:
        raise CallRefused("Calls are not set up yet. Still needed: " + ", ".join(channel.missing) + ".", 409)

    membership = membership_for(agent, workspace)
    if membership is None or not membership.may_make_calls:
        raise CallRefused("This person has not been given the right to make phone calls here.", 403)

    try:
        number = numbers.to_e164(to)
    except numbers.NumberRefused as exc:
        raise CallRefused(str(exc)) from exc
    if number == channel.phone_number:
        raise CallRefused("That is our own number.")

    blocked = call_blocked(number)
    if blocked:
        raise CallRefused(blocked, 422)

    current = live_call(agent)
    if current is not None and current.status == Call.Status.QUEUED and not current.call_sid:
        # A call window that was opened and never dialled must not block the next call.
        cancel(current, "Closed before it was dialled.")
        current = None
    if current is not None:
        raise CallRefused("Finish the call you are on first.", 409)

    today = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    made_today = Call.objects.filter(agent=agent, workspace=workspace, queued_at__gte=today).count()
    if channel.daily_call_cap and made_today >= channel.daily_call_cap:
        raise CallRefused(
            f"You have reached today's limit of {channel.daily_call_cap} calls. A supervisor can raise it.", 429
        )

    if contact is None:
        contact, _ = Contact.objects.get_or_create(workspace=workspace, wa_id=number.lstrip("+"))
    if conversation is None:
        conversation = (
            Conversation.objects.for_workspace(workspace).filter(contact=contact)
            .order_by("-last_activity_at").first()
        )

    call = Call(
        workspace=workspace, channel=channel, contact=contact, conversation=conversation, agent=agent,
        contact_name=contact.name if (contact.display_name or contact.profile_name) else "",
        to_number=number, from_number=channel.phone_number, context=context or {}, api_key=api_key,
    )
    raw = call.issue_ticket()
    call.save()
    audit("call.requested", workspace=workspace, actor=agent, target=call, to=numbers.mask(number),
          source=(context or {}).get("system") or "inbox", api_key=api_key.name if api_key else "")
    return call, raw


def call_for_ticket(raw):
    """The call a ticket opens, or None. A ticket works once and only for two minutes."""
    if not raw:
        return None
    call = Call.objects.filter(ticket_hash=digest(raw)).select_related("channel", "workspace", "agent").first()
    if call is None or call.ticket_used_at is not None:
        return None
    if call.ticket_expires_at is None or call.ticket_expires_at < timezone.now():
        return None
    return call


def warnings_for(call):
    """Things worth a second thought before dialling. None of them stops the call."""
    notes = []
    workspace = call.workspace
    if not workspace.is_open():
        now = workspace.local_now()
        notes.append(f"It is {now:%H:%M}, outside working hours. You can still call.")
    contact = call.contact
    if contact is not None:
        if contact.is_blocked:
            notes.append("This person is blocked in the inbox.")
        if contact.is_opted_out:
            notes.append("This person replied STOP on WhatsApp. A phone call about their own matter is still allowed.")
    recent = timezone.now() - dt.timedelta(minutes=REPEAT_MINUTES)
    again = Call.objects.for_workspace(workspace).filter(
        to_number=call.to_number, queued_at__gte=recent
    ).exclude(pk=call.pk).exclude(status=Call.Status.CANCELLED).first()
    if again is not None:
        who = again.agent.display_name if again.agent else "Someone"
        notes.append(f"{who} phoned this number {timezone.localtime(again.queued_at):%H:%M} today.")
    return notes


def broadcast(call):
    from apps.inbox.events import _send, workspace_group

    _send(workspace_group(call.workspace_id), {"event": "call.updated", "call_id": str(call.pk)})


def apply_status(call_id, new_status, *, at=None, detail="", duration=None, child_sid=""):
    """Move a call forward. Safe to call for the same event twice and in any order."""
    with transaction.atomic():
        call = Call.objects.select_for_update().select_related("channel").filter(pk=call_id).first()
        if call is None:
            return None
        was_ended = call.is_ended
        changed = call.advance_status(new_status, at=at, detail=detail)
        if child_sid and not call.child_call_sid:
            call.child_call_sid = child_sid
            changed = True
        if duration and call.answered_at and int(duration) > call.duration_seconds:
            call.duration_seconds = int(duration)
            changed = True
        if changed:
            call.save()
        ended_now = call.is_ended and not was_ended
    if changed:
        broadcast(call)
    if ended_now:
        _after_ended(call)
    return call


def _after_ended(call):
    """Everything that follows a call ending. None of it may stop the others."""
    from . import hooks, tasks, timeline

    audit("call.ended", workspace=call.workspace, actor=call.agent, target=call, status=call.status,
          seconds=call.duration_seconds, to=numbers.mask(call.to_number))
    never_dialled = call.status == Call.Status.CANCELLED and not call.call_sid
    for step in (
        lambda: None if never_dialled else timeline.post_call(call),
        lambda: hooks.announce(call.workspace, "call.completed", call=call),
        lambda: tasks.enqueue(tasks.tidy_twilio_call, str(call.pk)),
        lambda: _watch_for_failures(call),
    ):
        try:
            step()
        except Exception:
            logger.exception("after-call step failed call=%s", call.pk)


def _watch_for_failures(call):
    """Three calls in a row that could not connect usually means Twilio credit or the account."""
    if call.status != Call.Status.FAILED:
        return
    last = list(Call.objects.filter(channel=call.channel, status__in=Call.ENDED)
                .order_by("-ended_at").values_list("status", flat=True)[:3])
    if len(last) == 3 and all(status == Call.Status.FAILED for status in last):
        from . import alerts

        alerts.tell_supervisors(
            call.channel, "Phone calls are not connecting",
            ["The last three calls could not connect.",
             "This is usually Twilio credit running out or the Twilio account needing attention."],
        )


def cancel(call, reason="Cancelled before it rang."):
    return apply_status(call.pk, Call.Status.CANCELLED, detail=reason)
