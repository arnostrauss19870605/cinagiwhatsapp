"""Calls on the chat timeline.

A call is shown in the conversation as a system message that points at the
Call row; the card is drawn from the row, so it always shows the latest
outcome, note and transcript state.
"""

from django.utils import timezone

from apps.inbox.models import Message


def _post(conversation, body, payload, author=None, at=None):
    from apps.inbox import events

    message = Message.objects.create(
        workspace=conversation.workspace, conversation=conversation,
        direction=Message.Direction.SYSTEM, actor=Message.Actor.AGENT if author else Message.Actor.SYSTEM,
        author=author, kind=Message.Kind.TEXT, body=body, payload=payload,
        wa_status=Message.Status.SENT, created_at=at or timezone.now(),
    )
    events.conversation_changed(conversation, "call")
    return message


def post_call(call):
    if call.conversation_id is None:
        return None
    if Message.objects.filter(conversation_id=call.conversation_id, payload__call=str(call.pk)).exists():
        return None
    return _post(call.conversation, call.summary_line, {"call": str(call.pk)}, author=call.agent,
                 at=call.ended_at)


def post_callback_attempt(attempt, conversation):
    when = timezone.localtime(attempt.at)
    return _post(conversation, f"Tried to phone us back at {when:%H:%M}.",
                 {"call_event": "callback_attempt", "attempt": attempt.pk}, at=attempt.at)
