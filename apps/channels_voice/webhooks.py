"""The addresses Twilio calls.

Same rules as the WhatsApp webhook: check the signature before trusting a
byte, answer at once, do the real work in a queue, and say nothing useful to
a prober. The exception is a request for instructions (TwiML): Twilio is
waiting on the line for the answer, so those do one small database read or
write and reply.
"""

import logging

from django.conf import settings
from django.http import HttpResponse, HttpResponseForbidden
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import tasks
from .calling import apply_status
from .models import Call, CallbackAttempt, ProcessedVoiceEvent, VoiceChannel, digest
from .transport import TwilioVoice

logger = logging.getLogger(__name__)

DIAL_STATUS = {"completed": "completed", "answered": "completed", "busy": "busy", "no-answer": "no_answer",
               "failed": "failed", "canceled": "cancelled"}
SORRY = "<Response><Say>Sorry, this call could not be started.</Say><Hangup/></Response>"


def identity_for(call):
    return f"agent{call.agent_id}"


def _xml(body):
    return HttpResponse(body, content_type="text/xml")


def _verified(request):
    """(channels on the account that signed this request, the posted fields) or (None, fields)."""
    params = request.POST.dict()
    url = settings.PUBLIC_BASE_URL + request.get_full_path()
    signature = request.headers.get("X-Twilio-Signature", "")
    account = params.get("AccountSid", "")
    channels = [
        channel for channel in VoiceChannel.objects.filter(twilio_account_sid=account, is_active=True)
        if account and channel.client().valid_signature(url, params, signature)
    ]
    if not channels:
        logger.warning("twilio webhook signature rejected path=%s", request.path)
        return None, params
    return channels, params


def _for_number(channels, number):
    return next((c for c in channels if c.phone_number == number), None)


@csrf_exempt
@require_POST
def voice(request):
    """The browser asked Twilio to start a call; Twilio asks us whom to dial.

    The answer comes from the Call row the one-time code names. Nothing the
    browser sent is used as a number.
    """
    channels, params = _verified(request)
    if channels is None:
        return HttpResponseForbidden("")
    code = params.get("Code", "")
    call = None
    if _is_uuid(params.get("Call")):
        call = Call.objects.filter(pk=params["Call"]).select_related("channel").first()
    if (
        call is None or not code or call.connect_hash != digest(code)
        or call.status != Call.Status.QUEUED or call.call_sid
        or call.channel not in channels
        or params.get("From") != f"client:{identity_for(call)}"
    ):
        logger.warning("voice request did not match a waiting call")
        return _xml(SORRY)

    call.call_sid = params.get("CallSid", "")
    call.connect_hash = ""
    call.save(update_fields=["call_sid", "connect_hash", "updated_at"])
    twiml, refused = call.channel.client().dial_twiml(call)
    if refused:
        apply_status(call.pk, Call.Status.FAILED, detail=refused)
    return _xml(twiml)


def _is_uuid(value):
    import uuid

    try:
        uuid.UUID(str(value))
    except (TypeError, ValueError):
        return False
    return True


@csrf_exempt
@require_POST
def notice(request):
    """The person we phoned has answered: play the recording notice before connecting them."""
    channels, params = _verified(request)
    if channels is None:
        return HttpResponseForbidden("")
    channel = _for_number(channels, params.get("From", "")) or channels[0]
    return _xml(channel.client().notice_twiml())


@csrf_exempt
@require_POST
def dial_done(request):
    """Twilio reports how the dialled leg ended. Nothing follows, so the agent's leg ends too."""
    channels, params = _verified(request)
    if channels is None:
        return HttpResponseForbidden("")
    call = Call.objects.filter(call_sid=params.get("CallSid", ""), channel__in=channels).first()
    status = DIAL_STATUS.get((params.get("DialCallStatus") or "").lower())
    if call is not None and status:
        if status == "completed" and not call.answered_at:
            status = "no_answer"
        apply_status(call.pk, status, duration=int(params.get("DialCallDuration") or 0),
                     child_sid=params.get("DialCallSid", ""))
    return _xml(TwilioVoice.empty_twiml())


@csrf_exempt
@require_POST
def status(request):
    channels, params = _verified(request)
    if channels is None:
        return HttpResponseForbidden("")
    if ProcessedVoiceEvent.first_time("status", params.get("CallSid", ""), params.get("CallStatus", "")):
        tasks.enqueue(tasks.process_status_event, params)
    return HttpResponse("")


@csrf_exempt
@require_POST
def recording(request):
    channels, params = _verified(request)
    if channels is None:
        return HttpResponseForbidden("")
    if (params.get("RecordingStatus") or "").lower() == "completed" and ProcessedVoiceEvent.first_time(
        "recording", params.get("RecordingSid", "")
    ):
        tasks.enqueue(tasks.fetch_recording, params)
    return HttpResponse("")


@csrf_exempt
@require_POST
def callback(request):
    """Someone phoned the number. Play the message and hang up; note that they tried."""
    channels, params = _verified(request)
    if channels is None:
        return HttpResponseForbidden("")
    channel = _for_number(channels, params.get("To", "")) or channels[0]
    sid = params.get("CallSid", "")
    if ProcessedVoiceEvent.first_time("callback", sid):
        attempt = CallbackAttempt.objects.create(
            workspace=channel.workspace, channel=channel, from_number=params.get("From", "")[:20], call_sid=sid
        )
        tasks.enqueue(tasks.handle_callback_attempt, attempt.pk)
    return _xml(channel.client().callback_twiml())
