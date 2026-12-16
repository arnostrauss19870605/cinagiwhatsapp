import datetime as dt
import re

from django.contrib import messages as flash
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Q, Sum
from django.http import Http404, HttpResponse, StreamingHttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from apps.core.audit import audit
from apps.core.scoping import require_right, require_role, scoped_get_or_404
from apps.workspaces.models import WorkspaceMembership

from . import calling, tasks
from .forms import VoiceChannelForm, WebhookSubscriptionForm
from .models import Call, VoiceChannel, WebhookSubscription
from .transport import VoiceTransportError

CHUNK = 64 * 1024


# -- who may see and hear what ----------------------------------------------------


def sees_all_calls(membership):
    return membership is not None and (membership.can_supervise or membership.may_listen_to_calls)


def may_listen(request, call):
    membership = request.membership
    if membership is None:
        return False
    if membership.may_listen_to_calls:
        return True
    return call.agent_id == request.user.id and call.channel.agents_hear_own_calls


def _visible_calls(request):
    calls = Call.objects.for_request(request)
    if not sees_all_calls(request.membership):
        calls = calls.filter(agent=request.user)
    return calls


def _call_or_404(request, pk):
    call = scoped_get_or_404(Call, request, pk=pk)
    if not sees_all_calls(request.membership) and call.agent_id != request.user.id:
        audit("access.denied", request=request, model="Call", lookup={"pk": str(pk)})
        raise Http404
    return call


# -- the phone number's settings --------------------------------------------------


@login_required
def channel_list(request):
    if request.workspace is None:
        return redirect("workspaces:list")
    require_role(request, *WorkspaceMembership.MANAGE_ROLES)
    channels = list(VoiceChannel.objects.for_request(request))
    if len(channels) == 1:
        return redirect("voice:channel_edit", pk=channels[0].pk)
    return render(request, "channels_voice/channel_list.html", {"channels": channels})


@login_required
def channel_edit(request, pk=None):
    if request.workspace is None:
        return redirect("workspaces:list")
    require_role(request, *WorkspaceMembership.MANAGE_ROLES)
    channel = scoped_get_or_404(VoiceChannel, request, pk=pk) if pk else None
    if request.method == "POST":
        form = VoiceChannelForm(request.POST, request.FILES, instance=channel, workspace=request.workspace)
        if form.is_valid():
            saved = form.save(commit=False)
            saved.workspace = request.workspace
            saved.save()
            audit("voice_channel.saved", request=request, target=saved,
                  fields=[f for f in form.changed_data if f not in ("api_key_secret", "auth_token",
                                                                    "speech_key", "summary_api_key")],
                  secrets_changed=[f for f in ("api_key_secret", "auth_token", "speech_key", "summary_api_key")
                                   if request.POST.get(f)])
            flash.success(request, "Saved.")
            return redirect("voice:channel_edit", pk=saved.pk)
        flash.error(request, "Some details need fixing. Nothing was saved yet.")
    else:
        form = VoiceChannelForm(instance=channel, workspace=request.workspace)
    return render(request, "channels_voice/channel_form.html", {
        "form": form,
        "channel": channel,
        "subscriptions": WebhookSubscription.objects.for_request(request) if channel else [],
        "subscription_form": WebhookSubscriptionForm(),
        "new_secret": request.session.pop("voice_webhook_secret", None),
    })


@login_required
@require_POST
def channel_check(request, pk):
    """Prove the Twilio details work together."""
    require_role(request, *WorkspaceMembership.MANAGE_ROLES)
    channel = scoped_get_or_404(VoiceChannel, request, pk=pk)
    if channel.missing:
        flash.error(request, "Still needed before we can check: " + ", ".join(channel.missing) + ".")
        return redirect("voice:channel_edit", pk=pk)
    try:
        owned = channel.client().owns_number()
    except VoiceTransportError as exc:
        channel.status, channel.status_detail = VoiceChannel.Status.ERROR, exc.friendly[:255]
        channel.save(update_fields=["status", "status_detail", "updated_at"])
        audit("voice_channel.check_failed", request=request, target=channel, error=str(exc)[:200])
        flash.error(request, exc.friendly)
        return redirect("voice:channel_edit", pk=pk)
    if not owned:
        detail = f"Twilio accepted the key, but {channel.phone_number} is not a number on that account."
        channel.status, channel.status_detail = VoiceChannel.Status.ERROR, detail
        channel.save(update_fields=["status", "status_detail", "updated_at"])
        audit("voice_channel.check_failed", request=request, target=channel, error="number not on account")
        flash.error(request, detail)
        return redirect("voice:channel_edit", pk=pk)
    channel.status, channel.status_detail = VoiceChannel.Status.CONNECTED, ""
    channel.last_verified_at = timezone.now()
    channel.save(update_fields=["status", "status_detail", "last_verified_at", "updated_at"])
    audit("voice_channel.checked", request=request, target=channel)
    flash.success(request, f"Connected. Twilio accepted the key and {channel.phone_number} is on the account.")
    return redirect("voice:channel_edit", pk=pk)


@login_required
@require_POST
def channel_sweep(request, pk):
    """Check now whether anything is still stored at Twilio."""
    require_role(request, *WorkspaceMembership.MANAGE_ROLES)
    channel = scoped_get_or_404(VoiceChannel, request, pk=pk)
    if not channel.has_credentials:
        flash.error(request, "Fill in the Twilio details first.")
    else:
        tasks.sweep_twilio(channel.pk)
        channel.refresh_from_db()
        level, text = channel.twilio_state
        (flash.success if level == "ok" else flash.warning)(request, text)
    return redirect("voice:channel_edit", pk=pk)


@login_required
@require_POST
def subscription_add(request, pk):
    require_role(request, *WorkspaceMembership.MANAGE_ROLES)
    channel = scoped_get_or_404(VoiceChannel, request, pk=pk)
    form = WebhookSubscriptionForm(request.POST)
    if form.is_valid():
        import secrets

        subscription = form.save(commit=False)
        subscription.workspace = request.workspace
        subscription.secret = secrets.token_urlsafe(32)
        subscription.save()
        request.session["voice_webhook_secret"] = {"name": subscription.name, "secret": subscription.secret}
        audit("voice_webhook.created", request=request, target=subscription, name=subscription.name)
    else:
        flash.error(request, next(iter(form.errors.values()))[0])
    return redirect("voice:channel_edit", pk=channel.pk)


@login_required
@require_POST
def subscription_delete(request, pk):
    require_role(request, *WorkspaceMembership.MANAGE_ROLES)
    subscription = scoped_get_or_404(WebhookSubscription, request, pk=pk)
    audit("voice_webhook.deleted", request=request, target=subscription, name=subscription.name)
    subscription.delete()
    flash.success(request, "Removed.")
    return redirect("voice:channels")


# -- starting a call from this platform -------------------------------------------


@login_required
@require_POST
def start(request):
    """The Call button. Opens in the call window; nothing is dialled until Call is pressed there."""
    from apps.contacts.models import Contact
    from apps.inbox.models import Conversation

    if request.workspace is None:
        return redirect("workspaces:list")
    contact = conversation = None
    number = (request.POST.get("number") or "").strip()
    try:
        require_right(request, "make_calls")
        if request.POST.get("conversation"):
            conversation = scoped_get_or_404(Conversation, request, pk=request.POST["conversation"])
            contact = conversation.contact
        elif request.POST.get("contact"):
            contact = scoped_get_or_404(Contact, request, pk=request.POST["contact"])
        if contact is not None:
            number = contact.wa_id
        call, _ = calling.place_call(request.workspace, request.user, number, contact=contact,
                                     conversation=conversation)
    except PermissionDenied:
        return render(request, "channels_voice/ticket_expired.html", {
            "heading": "You cannot make calls yet",
            "message": "You have not been given the right to make phone calls. An administrator can switch "
                       "it on for you under Users.",
        }, status=403)
    except calling.CallRefused as exc:
        return render(request, "channels_voice/ticket_expired.html",
                      {"heading": "This call cannot be made", "message": exc.message}, status=exc.status)
    call.ticket_used_at = timezone.now()
    call.save(update_fields=["ticket_used_at", "updated_at"])
    return redirect("voice:window", pk=call.pk)


@login_required
def live(request):
    """The slim strip shown on every page: the call you are on, and call-backs that are due."""
    if request.workspace is None:
        return HttpResponse("")
    call = calling.live_call(request.user, request.workspace)
    if call is not None and call.status == Call.Status.QUEUED and not call.ticket_used_at:
        call = None
    due = Call.objects.for_request(request).filter(
        agent=request.user, follow_up_at__lte=timezone.now(), follow_up_done_at__isnull=True
    ).select_related("contact").order_by("follow_up_at")[:5]
    if call is None and not due:
        return HttpResponse("")
    return render(request, "channels_voice/partials/live_strip.html", {"call": call, "due": due})


# -- the Calls list and one call --------------------------------------------------


@login_required
def calls(request):
    if request.workspace is None:
        return redirect("workspaces:list")
    membership = request.membership
    if not (membership.may_make_calls or sees_all_calls(membership)):
        raise PermissionDenied("You do not have permission to do that.")

    qs = _visible_calls(request).select_related("agent", "contact", "channel")
    days = request.GET.get("days", "7")
    days = int(days) if days.isdigit() and 0 < int(days) <= 3660 else 7
    since = timezone.now() - dt.timedelta(days=days)
    qs = qs.filter(queued_at__gte=since)
    agent_id, result, system, query = (request.GET.get(k, "").strip() for k in ("agent", "result", "system", "q"))
    if agent_id.isdigit() and sees_all_calls(membership):
        qs = qs.filter(agent_id=agent_id)
    if result == "answered":
        qs = qs.filter(answered_at__isnull=False)
    elif result == "not_answered":
        qs = qs.filter(answered_at__isnull=True, status__in=Call.ENDED)
    elif result in dict(Call.Outcome.choices):
        qs = qs.filter(outcome=result)
    if system:
        qs = qs.filter(context__system=system)
    if query:
        digits = "".join(ch for ch in query if ch.isdigit())
        match = Q(contact_name__icontains=query) | Q(note__icontains=query) | Q(context__label__icontains=query)
        if digits:
            match |= Q(to_number__contains=digits)
        if membership.may_listen_to_calls:
            match |= Q(transcripts__text__icontains=query) | Q(transcripts__summary__icontains=query)
        qs = qs.filter(match).distinct()

    totals = []
    if sees_all_calls(membership):
        totals = list(
            qs.order_by().values("agent__first_name", "agent__last_name", "agent__email")
            .annotate(made=Count("pk", distinct=True),
                      answered=Count("pk", filter=Q(answered_at__isnull=False), distinct=True),
                      seconds=Sum("duration_seconds"))
            .order_by("-made")
        )
        for row in totals:
            row["name"] = (f"{row['agent__first_name']} {row['agent__last_name']}".strip()
                           or row["agent__email"] or "Unknown")
            row["minutes"] = round((row["seconds"] or 0) / 60)

    channel = VoiceChannel.for_workspace(request.workspace)
    return render(request, "channels_voice/calls.html", {
        "calls": qs.order_by("-queued_at")[:300],
        "totals": totals,
        "days": days,
        "filters": {"agent": agent_id, "result": result, "system": system, "q": query},
        "agents": WorkspaceMembership.objects.filter(workspace=request.workspace, is_active=True)
                  .select_related("user") if sees_all_calls(membership) else [],
        "outcomes": Call.Outcome.choices,
        "period_choices": [(1, "Today and yesterday"), (7, "Last 7 days"), (30, "Last 30 days"),
                           (90, "Last 3 months"), (365, "Last year"), (1830, "Last 5 years")],
        "channel": channel,
        "sees_all": sees_all_calls(membership),
        "due": Call.objects.for_request(request).filter(
            agent=request.user, follow_up_at__isnull=False, follow_up_done_at__isnull=True
        ).select_related("contact").order_by("follow_up_at")[:20],
    })


@login_required
def call_detail(request, pk):
    call = _call_or_404(request, pk)
    listen = may_listen(request, call)
    transcript = call.transcript if listen else None
    if transcript is not None and request.method == "GET":
        audit("call.transcript_read", request=request, target=call)
    return render(request, "channels_voice/call_detail.html", {
        "call": call,
        "may_listen": listen,
        "recording": call.recording,
        "transcript": transcript,
        "may_supervise": request.membership.can_supervise,
        "outcome_choices": [(v, label) for v, label in Call.Outcome.choices if v in Call.AGENT_OUTCOMES],
        "can_transcribe": bool(call.channel.speech_key),
    })


@login_required
@require_POST
def call_update(request, pk):
    """The outcome and note, editable afterwards by the person who made the call or a supervisor."""
    call = _call_or_404(request, pk)
    if call.purged_at:
        return redirect("voice:call", pk=pk)
    outcome = request.POST.get("outcome", "")
    if outcome in Call.AGENT_OUTCOMES:
        call.outcome = outcome
    call.note = (request.POST.get("note") or "")[:5000]
    call.save(update_fields=["outcome", "note", "updated_at"])
    audit("call.updated", request=request, target=call, outcome=call.outcome)
    flash.success(request, "Saved.")
    return redirect("voice:call", pk=pk)


@login_required
@require_POST
def call_hold(request, pk):
    """Keep a call past its normal period, for a dispute or complaint - or release it again."""
    require_role(request, *WorkspaceMembership.SUPERVISE_ROLES)
    call = scoped_get_or_404(Call, request, pk=pk)
    call.on_hold = not call.on_hold
    call.save(update_fields=["on_hold", "updated_at"])
    audit("call.hold_set" if call.on_hold else "call.hold_released", request=request, target=call)
    flash.success(request, "This call will be kept until someone releases it." if call.on_hold
                  else "Released. It will be deleted at the end of its normal period.")
    return redirect("voice:call", pk=pk)


@login_required
@require_POST
def call_transcribe(request, pk):
    call = _call_or_404(request, pk)
    if not may_listen(request, call):
        raise PermissionDenied("You do not have permission to do that.")
    if call.recording is None:
        flash.error(request, "There is no recording to write a transcript from.")
    elif not call.channel.speech_key:
        flash.error(request, "Transcription is not set up yet: the speech key is missing.")
    else:
        tasks.enqueue(tasks.transcribe_call, str(call.pk))
        flash.success(request, "The transcript is being written. It will appear here in a minute or two.")
    return redirect("voice:call", pk=pk)


@login_required
@require_POST
def follow_up_done(request, pk):
    call = _call_or_404(request, pk)
    call.follow_up_done_at = timezone.now()
    call.save(update_fields=["follow_up_done_at", "updated_at"])
    next_url = request.POST.get("next", "")
    if next_url and url_has_allowed_host_and_scheme(next_url, {request.get_host()}, request.is_secure()):
        return redirect(next_url)
    return redirect("voice:calls")


def _file_chunks(handle, remaining):
    try:
        while remaining > 0:
            chunk = handle.read(min(CHUNK, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk
    finally:
        handle.close()


def stream_file(field_file, mime, range_header="", download_name=""):
    """Serve a stored file with byte ranges, so a player can skip to any moment."""
    size = field_file.size
    start, end, partial = 0, size - 1, False
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", (range_header or "").strip())
    if match and (match.group(1) or match.group(2)):
        if match.group(1):
            start = int(match.group(1))
            end = min(int(match.group(2)), size - 1) if match.group(2) else size - 1
        else:
            start = max(size - int(match.group(2)), 0)
        if start > end or start >= size:
            response = HttpResponse(status=416)
            response["Content-Range"] = f"bytes */{size}"
            return response, start
        partial = True
    handle = field_file.open("rb")
    handle.seek(start)
    length = end - start + 1
    response = StreamingHttpResponse(_file_chunks(handle, length), status=206 if partial else 200,
                                     content_type=mime)
    response["Content-Length"] = str(length)
    response["Accept-Ranges"] = "bytes"
    response["Cache-Control"] = "private, no-store"
    if partial:
        response["Content-Range"] = f"bytes {start}-{end}/{size}"
    if download_name:
        response["Content-Disposition"] = f'attachment; filename="{download_name}"'
    return response, start


@login_required
def recording(request, pk):
    """Recordings are never served straight off disk: every play is checked and written down."""
    call = _call_or_404(request, pk)
    if not may_listen(request, call):
        audit("call.recording_refused", request=request, target=call)
        raise PermissionDenied("You do not have permission to listen to this call.")
    stored = call.recording
    if stored is None or not stored.file:
        raise Http404
    download = request.GET.get("download") == "1"
    name = ""
    if download:
        require_role(request, *WorkspaceMembership.SUPERVISE_ROLES)
        extension = stored.file.name.rsplit(".", 1)[-1]
        name = f"call-{timezone.localtime(call.queued_at):%Y%m%d-%H%M}-{str(call.pk)[:8]}.{extension}"
    response, start = stream_file(stored.file, stored.mime, request.headers.get("Range", ""), name)
    # A player asks for the file in many pieces; the first piece is the play.
    if start == 0 and response.status_code in (200, 206):
        audit("call.recording_downloaded" if download else "call.recording_played", request=request, target=call)
    return response
