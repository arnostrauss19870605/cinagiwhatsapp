"""The WhatsApp messages that go with a phone call.

"I am about to phone you", "I tried to phone you", and the reply to someone
who phoned a number that cannot take calls. Each goes through the same
sending functions as the inbox, so the 24-hour rule, opt-outs and test mode
apply exactly as they do everywhere else.
"""

from apps.inbox.models import Message

from . import numbers

KINDS = {
    "heads_up": ("heads_up_text", "heads_up_template"),
    "missed": ("missed_call_text", "missed_call_template"),
    "callback": ("callback_whatsapp_text", "callback_template"),
}


def _values(channel, contact, agent):
    name = ""
    if contact is not None:
        name = (contact.attributes or {}).get("first_name") or contact.name.split()[0]
    if name.startswith("+"):
        name = "there"
    return {
        "name": name or "there",
        "agent": (agent.first_name or agent.display_name) if agent else "Someone",
        "number": numbers.local(channel.phone_number),
    }


def _fill(text, values):
    for key, value in values.items():
        text = text.replace("{" + key + "}", str(value))
    return text


def availability(channel, conversation, kind):
    """(can send, reason it cannot). Used to enable or explain the button."""
    text_field, template_field = KINDS[kind]
    if conversation is None:
        return False, "This person has no WhatsApp chat with us yet."
    if conversation.window_open:
        return True, ""
    template = getattr(channel, template_field)
    if template is None:
        return False, ("This chat has been quiet for more than 24 hours, so WhatsApp only allows an approved "
                       "template, and none has been chosen for this message yet.")
    if conversation.contact.is_opted_out:
        return False, "This person replied STOP, so templates are not sent to them."
    return True, ""


def send(channel, conversation, kind, *, agent=None, actor=None):
    """Returns (ok, message for the person who pressed the button)."""
    from apps.channels_wa import outbound

    ok, reason = availability(channel, conversation, kind)
    if not ok:
        return False, reason
    text_field, template_field = KINDS[kind]
    values = _values(channel, conversation.contact, agent)
    actor = actor or (Message.Actor.AGENT if agent else Message.Actor.BOT)
    tag = {"auto": f"call_{kind}"}
    if conversation.window_open:
        sent = outbound.send_text(conversation, _fill(getattr(channel, text_field), values),
                                  author=agent, actor=actor, payload=tag)
    else:
        template = getattr(channel, template_field)
        ordered = [values["name"], values["agent"], values["number"]][: template.variable_count]
        sent = outbound.send_template(conversation, template, ordered, author=agent, actor=actor, payload=tag)
    if sent.wa_status == Message.Status.BLOCKED:
        return False, sent.wa_error.get("reason", "Not sent.")
    if sent.wa_status == Message.Status.FAILED:
        return False, sent.wa_error.get("reason", "WhatsApp did not accept the message.")
    return True, "WhatsApp message sent."
