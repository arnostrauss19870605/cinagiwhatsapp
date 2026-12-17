import datetime as dt
import logging
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime

from celery import shared_task
from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

SETTLE_MINUTES = 15   # after this, nothing about a call should still be at Twilio
ALERT_MINUTES = 60
CHILD_STATUS = {
    "initiated": "ringing", "ringing": "ringing", "in-progress": "in_progress", "answered": "in_progress",
    "completed": "completed", "busy": "busy", "no-answer": "no_answer", "failed": "failed",
    "canceled": "cancelled",
}
TWILIO_ENDED = {"completed", "busy", "no-answer", "failed", "canceled"}


def enqueue(task, *args, countdown=None):
    """Queue a task; if the broker is down, do the work now instead of losing it."""
    try:
        task.apply_async(args=args, countdown=countdown)
    except Exception:
        logger.warning("celery unavailable, running %s inline", task.name, exc_info=True)
        task(*args)


def _when(value):
    try:
        parsed = parsedate_to_datetime(value) if value else None
    except (TypeError, ValueError):
        return None
    if parsed is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


# -- status ---------------------------------------------------------------------


@shared_task(name="apps.channels_voice.tasks.process_status_event", ignore_result=True)
def process_status_event(params):
    """One status callback from Twilio, for either leg of a call."""
    from .calling import apply_status
    from .models import Call

    sid = params.get("CallSid", "")
    parent_sid = params.get("ParentCallSid", "")
    status = (params.get("CallStatus") or "").lower()
    duration = int(params.get("CallDuration") or 0)
    now = timezone.now()

    if parent_sid:
        call = Call.objects.filter(call_sid=parent_sid).first()
        if call is None:
            return
        new = CHILD_STATUS.get(status)
        if new is None:
            return
        if new == "completed":
            if not call.answered_at and duration:
                # The "answered" callback never arrived; the length proves it was.
                apply_status(call.pk, Call.Status.IN_PROGRESS, at=now - dt.timedelta(seconds=duration),
                             child_sid=sid)
            elif not call.answered_at:
                new = "no_answer"
        apply_status(call.pk, new, at=now, duration=duration, child_sid=sid)
        return

    call = Call.objects.filter(call_sid=sid).first()
    if call is None or status not in TWILIO_ENDED:
        return
    # The agent's own leg ended. If the other leg never told us how it went,
    # this is the last word: answered calls are complete, the rest never rang through.
    if status == "completed":
        apply_status(call.pk, Call.Status.COMPLETED if call.answered_at else Call.Status.CANCELLED, at=now,
                     detail="" if call.answered_at else "Ended before it was answered.")
    else:
        apply_status(call.pk, Call.Status.FAILED, at=now, detail=f"Twilio reported: {status}")


# -- recordings -----------------------------------------------------------------


@shared_task(name="apps.channels_voice.tasks.fetch_recording", ignore_result=True)
def fetch_recording(params):
    """Twilio says a recording is ready: bring it home, then delete theirs."""
    from . import recordings
    from .models import Call, CallRecording

    recording_sid = params.get("RecordingSid", "")
    call = Call.objects.filter(call_sid=params.get("CallSid", "")).select_related("channel").first()
    if not recording_sid or call is None:
        logger.warning("recording callback for an unknown call ignored")
        return False
    recording, _ = CallRecording.objects.get_or_create(
        recording_sid=recording_sid,
        defaults={
            "workspace": call.workspace, "call": call,
            "duration_seconds": int(params.get("RecordingDuration") or 0),
            "channels": int(params.get("RecordingChannels") or 2),
        },
    )
    return _settle_recording(recording)


def _settle_recording(recording):
    from . import recordings
    from .models import CallRecording

    was_fetched = recording.state == CallRecording.State.FETCHED
    done = recordings.fetch_and_store(recording)
    if recording.state == CallRecording.State.FETCHED and not was_fetched:
        from .calling import broadcast

        broadcast(recording.call)
        if recording.call.channel.transcribe_calls:
            enqueue(transcribe_call, str(recording.call_id))
    if done:
        enqueue(tidy_twilio_call, str(recording.call_id))
    return done


@shared_task(name="apps.channels_voice.tasks.tidy_twilio_call", ignore_result=True)
def tidy_twilio_call(call_id, reconciled=False):
    """Delete Twilio's log of a finished call, once its recording is safely here.

    `reconciled` means the caller has just asked Twilio what recordings it
    holds, so "we have no recording row" really means there is none.
    """
    from apps.core.audit import audit

    from .models import Call
    from .transport import VoiceTransportError

    call = Call.objects.filter(pk=call_id).select_related("channel").first()
    if call is None or call.twilio_deleted_at is not None or not call.is_ended:
        return False
    if not call.call_sid:
        Call.objects.filter(pk=call.pk).update(twilio_deleted_at=timezone.now())
        return True

    rows = list(call.recordings.all())
    if any(row.deleted_at_twilio is None for row in rows):
        return False
    if not rows and call.was_answered and call.channel.record_calls:
        settled = call.ended_at and timezone.now() - call.ended_at > dt.timedelta(minutes=SETTLE_MINUTES)
        if not (reconciled and settled):
            return False

    client = call.channel.client()
    cost = Decimal("0")
    try:
        for sid in filter(None, (call.child_call_sid, call.call_sid)):
            try:
                price = client.fetch_call(sid).get("price")
                if price not in (None, ""):
                    cost += abs(Decimal(str(price)))
            except (VoiceTransportError, InvalidOperation):
                pass
            client.delete_call(sid)
    except VoiceTransportError as exc:
        logger.warning("call %s not yet deleted at Twilio: %s", call.pk, exc)
        return False
    Call.objects.filter(pk=call.pk).update(twilio_deleted_at=timezone.now(), cost=cost or None)
    audit("call.deleted_at_twilio", workspace=call.workspace, target=call)
    return True


# -- transcripts ----------------------------------------------------------------


# Transcribing runs on our own processor and a long call takes many minutes, far past the usual limit.
@shared_task(name="apps.channels_voice.tasks.transcribe_call", ignore_result=True,
             soft_time_limit=55 * 60, time_limit=60 * 60)
def transcribe_call(call_id):
    from . import hooks, speech, summary
    from .calling import broadcast
    from .models import Call, CallTranscript

    call = Call.objects.filter(pk=call_id).select_related("channel", "workspace").first()
    if call is None or call.purged_at:
        return False
    channel, recording = call.channel, call.recording
    if recording is None or not recording.file:
        return False

    transcript = call.transcripts.first() or CallTranscript(workspace=call.workspace, call=call)
    transcript.state, transcript.error = CallTranscript.State.PENDING, ""
    transcript.save()
    try:
        with recording.file.open("rb") as audio:
            segments, text, locale = speech.transcribe(channel, audio)
    except speech.SpeechError as exc:
        transcript.state, transcript.error = CallTranscript.State.FAILED, exc.friendly[:255]
        transcript.save()
        logger.warning("transcription failed call=%s: %s", call.pk, exc)
        broadcast(call)
        return False
    transcript.segments, transcript.text, transcript.locale = segments, text, locale
    transcript.state, transcript.completed_at = CallTranscript.State.DONE, timezone.now()
    if channel.summarise_calls and text:
        try:
            transcript.summary = summary.summarise(channel, text)
        except summary.SummaryError as exc:
            logger.warning("summary failed call=%s: %s", call.pk, exc)
        except Exception:
            logger.exception("summary failed call=%s", call.pk)
    transcript.save()
    broadcast(call)
    hooks.announce(call.workspace, "transcript.ready", call=call)
    return True


# -- people who phone the number ------------------------------------------------


@shared_task(name="apps.channels_voice.tasks.handle_callback_attempt", ignore_result=True)
def handle_callback_attempt(attempt_id):
    from apps.contacts.models import Contact
    from apps.inbox.models import Conversation

    from . import hooks, nudges, timeline
    from .models import CallbackAttempt

    attempt = CallbackAttempt.objects.filter(pk=attempt_id).select_related("channel", "workspace").first()
    if attempt is None:
        return
    digits = "".join(ch for ch in attempt.from_number if ch.isdigit())
    contact = Contact.objects.for_workspace(attempt.workspace).filter(wa_id=digits).first() if digits else None
    conversation = None
    if contact is not None:
        CallbackAttempt.objects.filter(pk=attempt.pk).update(contact=contact)
        attempt.contact = contact
        conversation = (Conversation.objects.for_workspace(attempt.workspace).filter(contact=contact)
                        .order_by("-last_activity_at").first())
    if conversation is not None:
        timeline.post_callback_attempt(attempt, conversation)
        if attempt.channel.callback_whatsapp:
            try:
                nudges.send(attempt.channel, conversation, "callback")
            except Exception:
                logger.exception("callback WhatsApp failed attempt=%s", attempt.pk)
    hooks.announce(attempt.workspace, "call.callback_attempt", attempt=attempt)


# -- telling other systems --------------------------------------------------------


@shared_task(name="apps.channels_voice.tasks.deliver_webhook", ignore_result=True)
def deliver_webhook(subscription_id, payload, attempt=0):
    from . import hooks
    from .models import WebhookSubscription

    subscription = WebhookSubscription.objects.filter(pk=subscription_id, is_active=True).first()
    if subscription is None:
        return False
    ok, retry = hooks.deliver(subscription, payload)
    if ok or not retry or attempt >= len(hooks.BACKOFF):
        return ok
    if getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False):
        return False  # no queue to wait in: retrying now would only hammer the receiver
    deliver_webhook.apply_async(args=(subscription_id, payload, attempt + 1), countdown=hooks.BACKOFF[attempt])
    return False


# -- the sweeper ------------------------------------------------------------------


@shared_task(name="apps.channels_voice.tasks.sweep_twilio", ignore_result=True)
def sweep_twilio(channel_id=None):
    """Every ten minutes: finish anything a lost callback left undone, and check Twilio is empty."""
    from .calling import STALE_QUEUED_MINUTES, apply_status
    from .models import Call, ProcessedVoiceEvent, VoiceChannel

    now = timezone.now()
    stale = now - dt.timedelta(minutes=STALE_QUEUED_MINUTES)
    for call in Call.objects.filter(status=Call.Status.QUEUED, queued_at__lt=stale):
        apply_status(call.pk, Call.Status.CANCELLED, detail="The call was never started.")
    in_flight = Call.objects.filter(status__in=[Call.Status.RINGING, Call.Status.IN_PROGRESS])
    for call in in_flight.select_related("channel"):
        limit = dt.timedelta(minutes=(call.channel.max_call_minutes or 60) + SETTLE_MINUTES)
        if now - call.queued_at > limit:
            apply_status(call.pk, Call.Status.COMPLETED if call.answered_at else Call.Status.FAILED,
                         detail="We lost track of this call; closed by the clean-up.")
    ProcessedVoiceEvent.objects.filter(received_at__lt=now - dt.timedelta(days=7)).delete()

    channels = VoiceChannel.objects.filter(is_active=True)
    if channel_id:
        channels = channels.filter(pk=channel_id)
    for channel in channels.select_related("workspace"):
        if not channel.has_credentials:
            continue
        try:
            _sweep_channel(channel, now)
        except Exception:
            logger.exception("twilio sweep failed channel=%s", channel.pk)


def _sweep_channel(channel, now):
    from . import alerts
    from .models import Call, CallbackAttempt, CallRecording
    from .transport import VoiceTransportError

    client = channel.client()
    settle = dt.timedelta(minutes=SETTLE_MINUTES)
    leftovers, oldest = [], None

    def note(kind, created):
        nonlocal oldest
        leftovers.append(kind)
        if created and (oldest is None or created < oldest):
            oldest = created

    try:
        listed_recordings = client.list_recordings()
        reconciled = True
    except VoiceTransportError as exc:
        logger.warning("could not list Twilio recordings channel=%s: %s", channel.pk, exc)
        listed_recordings, reconciled = [], False

    for item in listed_recordings:
        sid = item.get("sid", "")
        recording = CallRecording.objects.filter(recording_sid=sid).select_related("call__channel").first()
        if recording is None:
            call = Call.objects.filter(channel=channel, call_sid=item.get("call_sid", "")).first()
            if call is not None:
                try:
                    seconds = int(float(item.get("duration") or 0))
                except (TypeError, ValueError):
                    seconds = 0
                recording = CallRecording.objects.create(
                    workspace=call.workspace, call=call, recording_sid=sid, duration_seconds=seconds,
                    channels=int(item.get("channels") or 2),
                )
                recording.call = call
        if recording is None or not _settle_recording(recording):
            created = _when(item.get("date_created"))
            if created is None or now - created > settle:
                note("recording", created)

    for recording in CallRecording.objects.filter(
        call__channel=channel, state__in=[CallRecording.State.PENDING, CallRecording.State.FAILED]
    ).select_related("call__channel"):
        if recording.recording_sid not in {item.get("sid") for item in listed_recordings}:
            _settle_recording(recording)

    for call in Call.objects.filter(channel=channel, status__in=Call.ENDED, twilio_deleted_at__isnull=True)[:300]:
        tidy_twilio_call(str(call.pk), reconciled=reconciled)

    try:
        listed_calls = client.list_calls()
    except VoiceTransportError as exc:
        logger.warning("could not list Twilio calls channel=%s: %s", channel.pk, exc)
        listed_calls, reconciled = [], False

    for item in listed_calls:
        if (item.get("status") or "").lower() not in TWILIO_ENDED:
            continue
        sid = item.get("sid", "")
        attempt = CallbackAttempt.objects.filter(channel=channel, call_sid=sid).first()
        if attempt is not None:
            try:
                client.delete_call(sid)
                CallbackAttempt.objects.filter(pk=attempt.pk).update(twilio_deleted_at=now)
                continue
            except VoiceTransportError:
                pass
        created = _when(item.get("end_time") or item.get("date_created"))
        if created is None or now - created > settle:
            note("call log", created)

    channel.twilio_checked_at = now
    channel.twilio_leftovers = len(leftovers) if reconciled else channel.twilio_leftovers
    if not reconciled:
        channel.twilio_leftover_detail = "We could not reach Twilio to check"
        channel.twilio_leftovers = max(channel.twilio_leftovers, 1)
    elif leftovers:
        recordings_left, logs_left = leftovers.count("recording"), leftovers.count("call log")
        parts = []
        if recordings_left:
            parts.append(f"{recordings_left} recording{'s' if recordings_left != 1 else ''}")
        if logs_left:
            parts.append(f"{logs_left} call log{'s' if logs_left != 1 else ''}")
        verb = "is" if len(leftovers) == 1 else "are"
        channel.twilio_leftover_detail = f"{' and '.join(parts)} {verb} still at Twilio"
    else:
        channel.twilio_leftover_detail = ""
    channel.save(update_fields=["twilio_checked_at", "twilio_leftovers", "twilio_leftover_detail", "updated_at"])

    if leftovers and oldest and now - oldest > dt.timedelta(minutes=ALERT_MINUTES):
        alerts.tell_supervisors(
            channel, "Call data is still stored at Twilio",
            [channel.twilio_leftover_detail + " after more than an hour.",
             "We keep retrying. If it does not clear, check the Twilio details on the phone number's settings page."],
        )


# -- five years -------------------------------------------------------------------


@shared_task(name="apps.channels_voice.tasks.purge_expired_calls", ignore_result=True)
def purge_expired_calls():
    """Daily: calls past their keeping period lose their recording, transcript, note and number."""
    from apps.core.audit import audit

    from .models import Call, CallRecording

    today = timezone.localdate()
    purged = 0
    for call in Call.objects.filter(
        delete_after__lte=today, on_hold=False, purged_at__isnull=True, status__in=Call.ENDED
    ).select_related("workspace")[:500]:
        for recording in call.recordings.all():
            if recording.file:
                recording.file.delete(save=False)
            recording.file = None
            recording.state = CallRecording.State.PURGED
            recording.save(update_fields=["file", "state", "updated_at"])
        call.transcripts.all().delete()
        call.note, call.to_number, call.contact_name = "", "", ""
        call.contact, call.conversation = None, None
        call.follow_up_at = None
        call.purged_at = timezone.now()
        call.save()
        audit("call.purged", workspace=call.workspace, target=call, kept_until=str(call.delete_after))
        purged += 1
    return purged


@shared_task(name="apps.channels_voice.tasks.verify_recordings", ignore_result=True)
def verify_recordings():
    """Monthly: re-read every stored recording against its checksum, while backups still hold a good copy."""
    from . import alerts, recordings
    from .models import CallRecording

    damaged = {}
    for recording in CallRecording.objects.filter(state=CallRecording.State.FETCHED).select_related(
        "call__channel__workspace"
    ).iterator():
        if not recordings.verify(recording):
            damaged.setdefault(recording.call.channel, []).append(recording)
    for channel, rows in damaged.items():
        alerts.tell_supervisors(
            channel, "Stored call recordings are damaged or missing",
            [f"{len(rows)} recording(s) no longer match the checksum taken when they were stored.",
             "Restore them from the backup. Calls affected: " + ", ".join(str(r.call_id) for r in rows[:20])],
        )
    return sum(len(rows) for rows in damaged.values())
