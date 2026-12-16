"""The call window: the small browser window a call lives in.

It is opened either by someone signed in here, or by another system that
was given a one-time ticket for one call. Either way the window can do
exactly one thing - run that call - and every request it makes is checked
against that call.
"""

import datetime as dt
import json

from django.core import signing
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_deny
from django.views.decorators.http import require_GET, require_POST

from apps.core.audit import audit

from . import calling, nudges
from .models import Call
from .webhooks import identity_for

COOKIE_SALT = "voice.call-window"
COOKIE_HOURS = 4
SDK_URL = "https://cdn.jsdelivr.net/npm/@twilio/voice-sdk@2.19.1/dist/twilio.min.js"
SDK_INTEGRITY = "sha384-tLJGju79ssnYo3T4aW0kf9wM4NspUp3ITOtupV6W/bBGf6sA38I8gqxqwvWjQCSr"


def _cookie_name(call_id):
    return f"vc_{str(call_id).replace('-', '')}"


def _window_call(request, pk):
    """The call this window is allowed to run, or 404."""
    call = Call.objects.filter(pk=pk).select_related("channel", "workspace", "agent", "contact",
                                                     "conversation", "api_key").first()
    if call is None:
        raise Http404
    if request.user.is_authenticated and call.agent_id == request.user.id:
        return call
    try:
        granted = signing.loads(request.COOKIES.get(_cookie_name(pk), ""), salt=COOKIE_SALT,
                                max_age=COOKIE_HOURS * 3600)
    except signing.BadSignature:
        granted = None
    if granted != str(call.pk):
        audit("access.denied", request=request, model="Call", lookup={"pk": str(pk)})
        raise Http404
    return call


@require_GET
def open_ticket(request, ticket):
    """Spend a one-time ticket: it becomes a cookie that opens this one call window."""
    call = calling.call_for_ticket(ticket)
    if call is None:
        return render(request, "channels_voice/ticket_expired.html", status=410)
    call.ticket_used_at = timezone.now()
    call.save(update_fields=["ticket_used_at", "updated_at"])
    return _grant(redirect("voice:window", pk=call.pk), request, call)


def _state(call):
    transcript = call.transcript
    return {
        "id": str(call.pk),
        "status": call.status,
        "label": call.get_status_display(),
        "detail": call.status_detail,
        "answered": call.was_answered,
        "ended": call.is_ended,
        "seconds": call.duration_seconds,
        "outcome": call.outcome,
        "result": call.result_label,
        "recorded": call.channel.record_calls,
        "has_recording": call.recording is not None,
        "transcript": transcript.state if transcript else "",
    }


@xframe_options_deny
@require_GET
def window(request, pk):
    call = _window_call(request, pk)
    channel = call.channel
    return render(request, "channels_voice/call_window.html", {
        "call": call,
        "channel": channel,
        "warnings": calling.warnings_for(call) if call.status == Call.Status.QUEUED else [],
        "heads_up": nudges.availability(channel, call.conversation, "heads_up"),
        "missed": nudges.availability(channel, call.conversation, "missed"),
        "outcomes": [(value, label) for value, label in Call.Outcome.choices if value in Call.AGENT_OUTCOMES],
        "state_json": json.dumps(_state(call)),
        "origins_json": json.dumps(call.api_key.origins if call.api_key else []),
        "sdk_url": SDK_URL,
        "sdk_integrity": SDK_INTEGRITY,
    })


@require_POST
def token(request, pk):
    """A short-lived Twilio token and a one-time code that names this call and nothing else."""
    call = _window_call(request, pk)
    if call.status != Call.Status.QUEUED or call.call_sid:
        return JsonResponse({"ok": False, "message": "This call has already been made. Close this window and "
                                                     "start a new call."}, status=409)
    other = calling.live_call(call.agent)
    if other is not None and other.pk != call.pk:
        return JsonResponse({"ok": False, "message": "Finish the call you are on first."}, status=409)
    if not call.channel.can_call:
        return JsonResponse({"ok": False, "message": "Calls are not working right now. Your supervisor "
                                                     "has been told."}, status=503)
    code = call.issue_connect_code()
    call.save(update_fields=["connect_hash", "updated_at"])
    return JsonResponse({
        "ok": True,
        "token": call.channel.client().access_token(identity_for(call)),
        "params": {"Call": str(call.pk), "Code": code},
    })


@require_GET
def state(request, pk):
    return JsonResponse(_state(_window_call(request, pk)))


@require_POST
def note(request, pk):
    call = _window_call(request, pk)
    call.note = (request.POST.get("note") or "")[:5000]
    call.save(update_fields=["note", "updated_at"])
    return JsonResponse({"ok": True})


def _follow_up_time(call, choice, custom):
    now = timezone.now()
    if choice == "1h":
        return now + dt.timedelta(hours=1)
    if choice == "tomorrow":
        local = call.workspace.local_now() + dt.timedelta(days=1)
        return local.replace(hour=8, minute=30, second=0, microsecond=0)
    if choice == "custom" and custom:
        try:
            parsed = dt.datetime.fromisoformat(custom)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=call.workspace.tz)
        return parsed
    return None


@require_POST
def wrap_up(request, pk):
    call = _window_call(request, pk)
    fields = ["updated_at"]
    outcome = request.POST.get("outcome", "")
    if outcome in Call.AGENT_OUTCOMES:
        call.outcome = outcome
        fields.append("outcome")
    if "note" in request.POST:
        call.note = (request.POST.get("note") or "")[:5000]
        fields.append("note")
    if "follow_up" in request.POST:
        call.follow_up_at = _follow_up_time(call, request.POST.get("follow_up"), request.POST.get("follow_up_at"))
        call.follow_up_done_at = None
        fields += ["follow_up_at", "follow_up_done_at"]
    call.save(update_fields=fields)
    calling.broadcast(call)
    audit("call.wrapped_up", workspace=call.workspace, actor=call.agent, target=call, outcome=call.outcome)
    reminder = ""
    if call.follow_up_at:
        reminder = timezone.localtime(call.follow_up_at, call.workspace.tz).strftime("%a %d %b, %H:%M")
    return JsonResponse({"ok": True, "result": call.result_label, "reminder": reminder})


@require_POST
def nudge(request, pk):
    call = _window_call(request, pk)
    kind = request.POST.get("kind", "")
    if kind not in ("heads_up", "missed"):
        return JsonResponse({"ok": False, "message": "Unknown message."}, status=400)
    ok, message = nudges.send(call.channel, call.conversation, kind, agent=call.agent)
    audit("call.whatsapp_nudge", workspace=call.workspace, actor=call.agent, target=call, kind=kind, sent=ok)
    return JsonResponse({"ok": ok, "message": message})


@require_POST
def cancel(request, pk):
    call = _window_call(request, pk)
    if call.status == Call.Status.QUEUED and not call.call_sid:
        calling.cancel(call)
    return JsonResponse({"ok": True})


@require_POST
def problem(request, pk):
    """The browser could not make or keep the call. Record why; close the call if it never started."""
    call = _window_call(request, pk)
    code = (request.POST.get("code") or "")[:20]
    message = (request.POST.get("message") or "")[:200]
    audit("call.client_problem", workspace=call.workspace, actor=call.agent, target=call, code=code,
          message=message)
    if request.POST.get("fatal") == "1" and call.status == Call.Status.QUEUED and not call.call_sid:
        calling.apply_status(call.pk, Call.Status.FAILED, detail=f"The call could not start ({code or 'browser'}).")
    return JsonResponse({"ok": True})


def _grant(response, request, call):
    response.set_cookie(
        _cookie_name(call.pk), signing.dumps(str(call.pk), salt=COOKIE_SALT),
        max_age=COOKIE_HOURS * 3600, httponly=True, secure=request.is_secure(), samesite="Lax", path="/voice/",
    )
    return response


@require_POST
def again(request, pk):
    """Call the same person again from the same window: a new call, the same reference."""
    call = _window_call(request, pk)
    if not call.is_ended:
        return redirect("voice:window", pk=call.pk)
    try:
        fresh, _ = calling.place_call(
            call.workspace, call.agent, call.to_number, contact=call.contact,
            conversation=call.conversation, context=call.context, api_key=call.api_key,
        )
    except calling.CallRefused as exc:
        return render(request, "channels_voice/ticket_expired.html",
                      {"heading": "This call cannot be made", "message": exc.message}, status=409)
    fresh.ticket_used_at = timezone.now()
    fresh.save(update_fields=["ticket_used_at", "updated_at"])
    return _grant(redirect("voice:window", pk=fresh.pk), request, fresh)
