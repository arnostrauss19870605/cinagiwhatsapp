import datetime as dt
import hashlib
import secrets
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.core.fields import EncryptedTextField
from apps.core.models import TimeStampedModel
from apps.core.scoping import WorkspaceScopedModel

from . import numbers

TICKET_MINUTES = 2


def digest(raw):
    return hashlib.sha256(str(raw).encode()).hexdigest()


def clip_path(instance, filename):
    # Twilio fetches these to play them, so they are public on purpose. They
    # hold a generic notice, never anything about a member.
    return f"voice_clips/{instance.workspace_id}/{secrets.token_hex(8)}_{filename}"


def recording_path(instance, filename):
    # Everything under calls/ is refused by nginx and served only through the
    # authenticated, audited view.
    now = timezone.now()
    return f"calls/{instance.workspace_id}/{now:%Y}/{now:%m}/{filename}"


class VoiceChannel(WorkspaceScopedModel, TimeStampedModel):
    """One Twilio number that this workspace phones people from.

    Calls only go out. Someone who phones the number hears a short message
    and the call ends; it never rings an agent.
    """

    class Status(models.TextChoices):
        DRAFT = "draft", "Not connected yet"
        CONNECTED = "connected", "Connected"
        ERROR = "error", "Needs attention"

    display_name = models.CharField(max_length=120, help_text="What your team calls this number.")
    phone_number = models.CharField(
        max_length=20, unique=True, help_text="The Twilio number people see when we call, e.g. +27600180545."
    )
    twilio_account_sid = models.CharField(max_length=64, blank=True)
    api_key_sid = models.CharField(max_length=64, blank=True)
    api_key_secret = EncryptedTextField(blank=True)
    auth_token = EncryptedTextField(blank=True)
    twiml_app_sid = models.CharField(max_length=64, blank=True)

    is_active = models.BooleanField(default=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    status_detail = models.CharField(max_length=255, blank=True)
    last_verified_at = models.DateTimeField(null=True, blank=True)

    record_calls = models.BooleanField(default=True)
    transcribe_calls = models.BooleanField(default=True)
    summarise_calls = models.BooleanField(default=False)
    agents_hear_own_calls = models.BooleanField(
        default=True,
        help_text="Off means only people with the 'listen to calls' right can play a recording.",
    )

    recording_notice_audio = models.FileField(upload_to=clip_path, blank=True, null=True)
    recording_notice_text = models.CharField(
        max_length=300, default="This call from Cinagi is recorded.",
    )
    callback_message_audio = models.FileField(upload_to=clip_path, blank=True, null=True)
    callback_message_text = models.CharField(
        max_length=400,
        default="Thank you for calling Cinagi. This number cannot take calls. "
                "Please send us a WhatsApp and we will help you.",
    )
    say_voice = models.CharField(
        max_length=60, default="Polly.Ayanda-Neural",
        help_text="The computer voice that reads a message when no recorded clip is loaded.",
    )

    heads_up_text = models.CharField(
        max_length=400, default="Hi {name}, {agent} from Cinagi will phone you in a minute from {number}.",
    )
    missed_call_text = models.CharField(
        max_length=400,
        default="Hi {name}, {agent} from Cinagi tried to phone you just now. When is a good time to call?",
    )
    callback_whatsapp = models.BooleanField(default=False)
    callback_whatsapp_text = models.CharField(
        max_length=400,
        default="You tried to phone us. That number cannot take calls. Reply here and we will help.",
    )
    heads_up_template = models.ForeignKey(
        "library.MessageTemplate", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    missed_call_template = models.ForeignKey(
        "library.MessageTemplate", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    callback_template = models.ForeignKey(
        "library.MessageTemplate", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    retention_years = models.PositiveSmallIntegerField(default=5)
    daily_call_cap = models.PositiveIntegerField(default=80)
    ring_seconds = models.PositiveSmallIntegerField(default=30)
    max_call_minutes = models.PositiveSmallIntegerField(default=60)

    speech_region = models.CharField(max_length=40, default="southafricanorth", blank=True)
    speech_key = EncryptedTextField(blank=True)
    speech_locales = models.CharField(max_length=120, default="en-ZA,af-ZA")
    agent_channel = models.PositiveSmallIntegerField(
        default=0, help_text="Which side of the recording is the agent (0 or 1). One test call settles it."
    )
    summary_api_key = EncryptedTextField(blank=True)

    twilio_checked_at = models.DateTimeField(null=True, blank=True)
    twilio_leftovers = models.PositiveIntegerField(default=0)
    twilio_leftover_detail = models.CharField(max_length=255, blank=True)
    alerted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("display_name",)

    def __str__(self):
        return f"{self.display_name} ({self.phone_number})"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        from .context import forget

        forget(self.workspace_id)

    def delete(self, *args, **kwargs):
        workspace_id = self.workspace_id
        result = super().delete(*args, **kwargs)
        from .context import forget

        forget(workspace_id)
        return result

    @classmethod
    def for_workspace(cls, workspace):
        return cls.objects.for_workspace(workspace).filter(is_active=True).order_by("id").first()

    @property
    def has_credentials(self):
        return bool(self.twilio_account_sid and self.api_key_sid and self.api_key_secret)

    @property
    def can_call(self):
        return self.is_active and self.has_credentials and bool(self.twiml_app_sid and self.auth_token)

    @property
    def missing(self):
        """What still has to be filled in before a call can be placed, in plain words."""
        gaps = []
        if not self.twilio_account_sid:
            gaps.append("the Twilio account SID")
        if not (self.api_key_sid and self.api_key_secret):
            gaps.append("the Twilio API key and its secret")
        if not self.auth_token:
            gaps.append("the Twilio auth token")
        if not self.twiml_app_sid:
            gaps.append("the TwiML app SID")
        return gaps

    def url(self, name):
        return f"{settings.PUBLIC_BASE_URL}/voice/twilio/{name}/"

    @property
    def url_voice(self):
        return self.url("voice")

    @property
    def url_status(self):
        return self.url("status")

    @property
    def url_callback(self):
        return self.url("callback")

    def client(self):
        from .transport import get_voice_client

        return get_voice_client(self)

    @property
    def twilio_state(self):
        """The 'is anything still stored at Twilio?' line for the settings screen."""
        if self.twilio_checked_at is None:
            return ("unknown", "Not checked yet.")
        when = timezone.localtime(self.twilio_checked_at).strftime("%H:%M")
        if self.twilio_leftovers:
            return ("warning", f"{self.twilio_leftover_detail or 'Something is still stored at Twilio'}. "
                               f"We are retrying. Checked {when}.")
        return ("ok", f"Nothing is stored at Twilio. Checked {when}.")


class Call(WorkspaceScopedModel, TimeStampedModel):
    class Status(models.TextChoices):
        QUEUED = "queued", "Not started"
        RINGING = "ringing", "Ringing"
        IN_PROGRESS = "in_progress", "Connected"
        COMPLETED = "completed", "Ended"
        NO_ANSWER = "no_answer", "No answer"
        BUSY = "busy", "Line busy"
        FAILED = "failed", "Could not connect"
        CANCELLED = "cancelled", "Cancelled"

    class Outcome(models.TextChoices):
        SPOKE = "spoke", "Spoke to them"
        NO_ANSWER = "no_answer", "No answer"
        VOICEMAIL = "voicemail", "Voicemail"
        WRONG_NUMBER = "wrong_number", "Wrong number"
        CALL_BACK = "call_back", "Asked for a call back"
        BUSY = "busy", "Line busy"
        FAILED = "failed", "Could not connect"
        CANCELLED = "cancelled", "Cancelled before it rang"

    STATUS_ORDER = {"queued": 0, "ringing": 1, "in_progress": 2}
    LIVE = (Status.QUEUED, Status.RINGING, Status.IN_PROGRESS)
    ENDED = (Status.COMPLETED, Status.NO_ANSWER, Status.BUSY, Status.FAILED, Status.CANCELLED)
    AGENT_OUTCOMES = (Outcome.SPOKE, Outcome.NO_ANSWER, Outcome.VOICEMAIL, Outcome.WRONG_NUMBER,
                      Outcome.CALL_BACK)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    channel = models.ForeignKey(VoiceChannel, on_delete=models.PROTECT, related_name="calls")
    # A call outlives the contact and the chat: deleting or merging either
    # must not take the record of the call with it.
    contact = models.ForeignKey(
        "contacts.Contact", null=True, blank=True, on_delete=models.SET_NULL, related_name="calls"
    )
    conversation = models.ForeignKey(
        "inbox.Conversation", null=True, blank=True, on_delete=models.SET_NULL, related_name="calls"
    )
    agent = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="calls"
    )
    contact_name = models.CharField(max_length=120, blank=True)
    to_number = models.CharField(max_length=20, blank=True)
    from_number = models.CharField(max_length=20, blank=True)

    status = models.CharField(max_length=20, choices=Status.choices, default=Status.QUEUED)
    status_detail = models.CharField(max_length=200, blank=True)
    outcome = models.CharField(max_length=20, choices=Outcome.choices, blank=True)
    note = models.TextField(blank=True)
    follow_up_at = models.DateTimeField(null=True, blank=True)
    follow_up_done_at = models.DateTimeField(null=True, blank=True)

    call_sid = models.CharField(max_length=64, blank=True, db_index=True)
    child_call_sid = models.CharField(max_length=64, blank=True, db_index=True)
    queued_at = models.DateTimeField(default=timezone.now)
    answered_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    duration_seconds = models.PositiveIntegerField(default=0)
    cost = models.DecimalField(max_digits=8, decimal_places=4, null=True, blank=True)

    ticket_hash = models.CharField(max_length=64, blank=True, db_index=True)
    ticket_expires_at = models.DateTimeField(null=True, blank=True)
    ticket_used_at = models.DateTimeField(null=True, blank=True)
    connect_hash = models.CharField(max_length=64, blank=True)

    context = models.JSONField(default=dict, blank=True)
    api_key = models.ForeignKey(
        "integrations.ApiKey", null=True, blank=True, on_delete=models.SET_NULL, related_name="calls"
    )

    twilio_deleted_at = models.DateTimeField(null=True, blank=True)
    delete_after = models.DateField(null=True, blank=True, db_index=True)
    on_hold = models.BooleanField(default=False)
    purged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-queued_at",)
        indexes = [
            models.Index(fields=["workspace", "-queued_at"]),
            models.Index(fields=["workspace", "agent", "status"]),
        ]

    def __str__(self):
        return f"Call to {self.masked_number} ({self.get_status_display()})"

    # -- how it is shown -----------------------------------------------------

    @property
    def masked_number(self):
        return numbers.mask(self.to_number) if self.to_number else "number removed"

    @property
    def display_name(self):
        if self.contact_id and self.contact:
            return self.contact.name if self.contact.display_name or self.contact.profile_name else (
                self.contact_name or self.masked_number)
        return self.contact_name or self.masked_number

    @property
    def is_live(self):
        return self.status in self.LIVE

    @property
    def is_ended(self):
        return self.status in self.ENDED

    @property
    def was_answered(self):
        return self.answered_at is not None

    @property
    def duration_label(self):
        minutes, seconds = divmod(int(self.duration_seconds or 0), 60)
        return f"{minutes}:{seconds:02d}"

    @property
    def result_label(self):
        """One plain phrase for what happened, the agent's word winning over ours."""
        if self.outcome:
            return self.get_outcome_display()
        return self.get_status_display()

    @property
    def summary_line(self):
        who = self.agent.display_name if self.agent_id and self.agent else "Someone"
        if self.was_answered:
            return f"Phone call by {who}, {self.duration_label}. {self.result_label}."
        return f"Phone call by {who}. {self.result_label}."

    @property
    def recording(self):
        return self.recordings.filter(state=CallRecording.State.FETCHED).first()

    @property
    def transcript(self):
        return self.transcripts.order_by("-id").first()

    # -- the one-time ticket ---------------------------------------------------

    def issue_ticket(self):
        raw = secrets.token_urlsafe(32)
        self.ticket_hash = digest(raw)
        self.ticket_expires_at = timezone.now() + dt.timedelta(minutes=TICKET_MINUTES)
        self.ticket_used_at = None
        return raw

    def issue_connect_code(self):
        raw = secrets.token_urlsafe(24)
        self.connect_hash = digest(raw)
        return raw

    # -- status ----------------------------------------------------------------

    def advance_status(self, new_status, at=None, detail=""):
        """Status only moves forward, and an ended call stays ended.

        Twilio sends several callbacks per call and does not promise their
        order: a late 'ringing' must not bring a finished call back to life.
        """
        if self.status in self.ENDED:
            return False
        at = at or timezone.now()
        if new_status in self.ENDED:
            self.status = new_status
            self.ended_at = self.ended_at or at
            self.status_detail = detail[:200]
            if self.answered_at and not self.duration_seconds:
                self.duration_seconds = max(0, int((self.ended_at - self.answered_at).total_seconds()))
            self.delete_after = self.retention_date()
            if not self.outcome and new_status != self.Status.COMPLETED:
                self.outcome = new_status
            return True
        if self.STATUS_ORDER.get(new_status, 0) <= self.STATUS_ORDER.get(self.status, 0):
            return False
        self.status = new_status
        if new_status == self.Status.IN_PROGRESS:
            self.answered_at = self.answered_at or at
        return True

    def retention_date(self):
        ended = (self.ended_at or timezone.now()).date()
        years = self.channel.retention_years or 5
        try:
            return ended.replace(year=ended.year + years)
        except ValueError:  # 29 February
            return ended.replace(year=ended.year + years, day=28)


class CallRecording(WorkspaceScopedModel, TimeStampedModel):
    class State(models.TextChoices):
        PENDING = "pending", "Being fetched"
        FETCHED = "fetched", "Stored here"
        FAILED = "failed", "Could not be fetched"
        PURGED = "purged", "Deleted at the end of its keeping period"

    call = models.ForeignKey(Call, on_delete=models.CASCADE, related_name="recordings")
    recording_sid = models.CharField(max_length=64, unique=True)
    channels = models.PositiveSmallIntegerField(default=2)
    duration_seconds = models.PositiveIntegerField(default=0)
    file = models.FileField(upload_to=recording_path, blank=True, null=True, max_length=255)
    size_bytes = models.PositiveBigIntegerField(default=0)
    source_sha256 = models.CharField(max_length=64, blank=True)
    sha256 = models.CharField(max_length=64, blank=True)
    fetched_at = models.DateTimeField(null=True, blank=True)
    deleted_at_twilio = models.DateTimeField(null=True, blank=True)
    last_verified_at = models.DateTimeField(null=True, blank=True)
    state = models.CharField(max_length=20, choices=State.choices, default=State.PENDING)
    error = models.CharField(max_length=255, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self):
        return f"Recording of {self.call_id} ({self.state})"

    @property
    def mime(self):
        name = (self.file.name if self.file else "").lower()
        return "audio/flac" if name.endswith(".flac") else "audio/wav"


class CallTranscript(WorkspaceScopedModel, TimeStampedModel):
    class State(models.TextChoices):
        PENDING = "pending", "Being written"
        DONE = "done", "Ready"
        FAILED = "failed", "Could not be written"

    call = models.ForeignKey(Call, on_delete=models.CASCADE, related_name="transcripts")
    provider = models.CharField(max_length=20, default="azure")
    locale = models.CharField(max_length=40, blank=True)
    state = models.CharField(max_length=20, choices=State.choices, default=State.PENDING)
    segments = models.JSONField(default=list, blank=True)
    text = models.TextField(blank=True)
    summary = models.TextField(blank=True)
    error = models.CharField(max_length=255, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self):
        return f"Transcript of {self.call_id} ({self.state})"


class CallbackAttempt(WorkspaceScopedModel):
    """Someone phoned the number. We did not take the call; this is the note that they tried."""

    channel = models.ForeignKey(VoiceChannel, on_delete=models.CASCADE, related_name="callback_attempts")
    contact = models.ForeignKey(
        "contacts.Contact", null=True, blank=True, on_delete=models.SET_NULL, related_name="callback_attempts"
    )
    from_number = models.CharField(max_length=20, blank=True)
    call_sid = models.CharField(max_length=64, blank=True, db_index=True)
    at = models.DateTimeField(default=timezone.now)
    twilio_deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-at",)

    def __str__(self):
        return f"Call back from {numbers.mask(self.from_number)}"


class ProcessedVoiceEvent(models.Model):
    """Twilio repeats callbacks. This is how each one is acted on once."""

    key = models.CharField(max_length=160, unique=True)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["received_at"])]

    @classmethod
    def first_time(cls, *parts):
        from django.db import IntegrityError, transaction

        key = ":".join(str(p) for p in parts)[:160]
        try:
            with transaction.atomic():
                cls.objects.create(key=key)
        except IntegrityError:
            return False
        return True


class WebhookSubscription(WorkspaceScopedModel, TimeStampedModel):
    """Where another system is told that a call ended or its transcript is ready."""

    EVENTS = [
        ("call.completed", "A call ended"),
        ("transcript.ready", "A transcript is ready"),
        ("call.callback_attempt", "Someone tried to phone the number"),
    ]

    name = models.CharField(max_length=120)
    url = models.URLField(max_length=500)
    secret = EncryptedTextField(help_text="Signs every message so the receiver knows it came from us.")
    events = models.JSONField(default=list, blank=True, help_text="Empty means every event.")
    is_active = models.BooleanField(default=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ("name",)

    def __str__(self):
        return self.name

    def wants(self, event):
        return self.is_active and (not self.events or event in self.events)
