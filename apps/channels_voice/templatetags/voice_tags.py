from django import template

register = template.Library()


@register.inclusion_tag("channels_voice/partials/call_card.html", takes_context=True)
def call_card(context, message):
    """The card for a call on the chat timeline, drawn from the call as it is now."""
    from apps.channels_voice.models import Call
    from apps.channels_voice.views import may_listen, sees_all_calls

    request = context.get("request")
    call = None
    workspace = getattr(request, "workspace", None)
    if workspace is not None:
        call = (Call.objects.for_workspace(workspace).filter(pk=message.payload.get("call"))
                .select_related("agent", "channel").first())
    listen = bool(call and request is not None and may_listen(request, call))
    membership = getattr(request, "membership", None)
    can_open = bool(call and membership and (sees_all_calls(membership) or call.agent_id == request.user.id))
    return {
        "call": call,
        "message": message,
        "listen": listen,
        "can_open": can_open,
        "recording": call.recording if call else None,
        "transcript": call.transcript if (call and listen) else None,
    }
