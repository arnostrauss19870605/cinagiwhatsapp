"""The calls API, mounted at /api/voice/v1/.

    POST /calls                    ask for a call; answers with the address of the call window
    GET  /calls?system=..&ref=..   the calls made for one of your records
    GET  /calls/{id}               how one call went
    GET  /calls/{id}/transcript    what was said
    GET  /calls/{id}/recording     the audio (only for keys allowed to fetch it)

Authorization is "Bearer <key>", the same keys as the messaging API. A key
belongs to one workspace and can only ever see that workspace's calls.

The other system never talks to Twilio and never names a number to the
browser: it asks here, gets a one-time address, and opens it. The number is
written on the Call row by this server and dialled from there.
"""

from django.conf import settings
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone

from apps.core.audit import audit
from apps.integrations.api import ApiError, endpoint

from . import calling
from .models import Call
from .views import stream_file


def _iso(value):
    return value.isoformat() if value else None


def _describe(call):
    transcript = call.transcript
    return {
        "call_id": str(call.pk),
        "status": call.status,
        "status_text": call.get_status_display(),
        "outcome": call.outcome,
        "outcome_text": call.result_label,
        "note": call.note,
        "agent": {"email": call.agent.email, "name": call.agent.display_name} if call.agent else None,
        "to": call.masked_number,
        "queued_at": _iso(call.queued_at),
        "answered_at": _iso(call.answered_at),
        "ended_at": _iso(call.ended_at),
        "duration_seconds": call.duration_seconds,
        "answered": call.was_answered,
        "recording_available": call.recording is not None,
        "transcript_state": transcript.state if transcript else "",
        "summary": transcript.summary if transcript else "",
        "follow_up_at": _iso(call.follow_up_at),
        "kept_until": call.delete_after.isoformat() if call.delete_after else None,
        "context": call.context or {},
    }


def _get(key, call_id):
    try:
        call = Call.objects.for_workspace(key.workspace).filter(pk=call_id).select_related("agent", "channel").first()
    except (ValueError, TypeError):
        call = None
    if call is None:
        raise ApiError(404, "No call with that id in this workspace.")
    return call


def _context(raw):
    """The caller's own reference. Kept small and flat: it is echoed back, never interpreted."""
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        raise ApiError(400, "'context' must be an object, e.g. {\"system\": \"claims\", \"ref\": \"claim:1511\"}.")
    clean = {}
    for name in ("system", "ref", "label", "url"):
        value = raw.get(name)
        if value in (None, ""):
            continue
        if not isinstance(value, (str, int)):
            raise ApiError(400, f"context.{name} must be text.")
        clean[name] = str(value)[:300]
    if clean.get("url") and not clean["url"].startswith("https://"):
        raise ApiError(400, "context.url must be an https address.")
    return clean


def _create(key, body):
    from django.contrib.auth import get_user_model

    if not key.can_place_calls:
        raise ApiError(403, "This API key is not allowed to place calls. An administrator can switch it on.")
    kind, _, value = str(body.get("to") or "").partition(":")
    if kind.strip().lower() != "phone" or not value.strip():
        raise ApiError(400, "'to' must look like 'phone:+27821234567'.")
    email = str(body.get("agent_email") or "").strip()
    if not email:
        raise ApiError(400, "'agent_email' is needed: the person who will make the call.")
    agent = get_user_model().objects.filter(email__iexact=email, is_active=True).first()
    if agent is None:
        raise ApiError(400, f"{email} does not have a login here. Ask an administrator to add them.")
    context = _context(body.get("context"))
    try:
        call, ticket = calling.place_call(key.workspace, agent, value.strip(), context=context, api_key=key)
    except calling.CallRefused as exc:
        audit("api.call_refused", workspace=key.workspace, api_key=key.name, reason=exc.message)
        raise ApiError(exc.status, exc.message) from exc
    return JsonResponse({
        "call_id": str(call.pk),
        "call_url": settings.PUBLIC_BASE_URL + reverse("voice:open", args=[ticket]),
        "expires_at": _iso(call.ticket_expires_at),
        "window_name": "cinagi-call",
    }, status=201)


@endpoint(["GET", "POST"])
def calls(request, key, body):
    if request.method == "POST":
        return _create(key, body)
    system, ref = request.GET.get("system", "").strip(), request.GET.get("ref", "").strip()
    if not ref:
        raise ApiError(400, "Say which record you mean: ?system=claims&ref=claim:1511")
    found = Call.objects.for_workspace(key.workspace).filter(context__ref=ref).select_related("agent", "channel")
    if system:
        found = found.filter(context__system=system)
    return JsonResponse({"calls": [_describe(call) for call in found.order_by("-queued_at")[:100]]})


@endpoint(["GET"])
def call_detail(request, key, body, call_id):
    return JsonResponse(_describe(_get(key, call_id)))


@endpoint(["GET"])
def call_transcript(request, key, body, call_id):
    call = _get(key, call_id)
    transcript = call.transcript
    if transcript is None:
        raise ApiError(404, "There is no transcript for this call (yet).")
    audit("api.transcript_read", workspace=key.workspace, target=call, api_key=key.name)
    return JsonResponse({
        "call_id": str(call.pk),
        "state": transcript.state,
        "locale": transcript.locale,
        "segments": transcript.segments,
        "text": transcript.text,
        "summary": transcript.summary,
        "completed_at": _iso(transcript.completed_at),
        "note": "Written by speech recognition. It can contain mistakes; the recording is the record.",
    })


@endpoint(["GET"])
def call_recording(request, key, body, call_id):
    call = _get(key, call_id)
    if not key.can_fetch_recordings:
        audit("api.recording_refused", workspace=key.workspace, target=call, api_key=key.name)
        raise ApiError(403, "This API key is not allowed to fetch recordings.")
    stored = call.recording
    if stored is None or not stored.file:
        raise ApiError(404, "There is no recording for this call.")
    response, start = stream_file(stored.file, stored.mime, request.headers.get("Range", ""))
    if start == 0:
        audit("api.recording_fetched", workspace=key.workspace, target=call, api_key=key.name,
              at=timezone.now().isoformat())
    return response
