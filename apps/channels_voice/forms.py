from django import forms

from apps.library.models import MessageTemplate

from . import numbers
from .models import VoiceChannel, WebhookSubscription

CLIP_TYPES = (".mp3", ".wav")
CLIP_MAX_BYTES = 2 * 1024 * 1024
SECRET_FIELDS = ("api_key_secret", "auth_token", "speech_key", "summary_api_key")


class VoiceChannelForm(forms.ModelForm):
    """Worded for someone looking at the Twilio console, not a developer.

    A secret that is already stored is never sent back to the browser: its
    box is empty, and leaving it empty keeps what is stored.
    """

    class Meta:
        model = VoiceChannel
        fields = [
            "display_name", "phone_number",
            "twilio_account_sid", "api_key_sid", "api_key_secret", "auth_token", "twiml_app_sid",
            "record_calls", "recording_notice_audio", "recording_notice_text",
            "callback_message_audio", "callback_message_text", "say_voice",
            "heads_up_text", "heads_up_template", "missed_call_text", "missed_call_template",
            "callback_whatsapp", "callback_whatsapp_text", "callback_template",
            "agents_hear_own_calls", "retention_years", "daily_call_cap", "ring_seconds", "max_call_minutes",
            "transcribe_calls", "speech_region", "speech_key", "speech_locales", "agent_channel",
            "summarise_calls", "summary_api_key",
        ]
        labels = {
            "display_name": "What do you call this number?",
            "phone_number": "The number people see when we phone them",
            "twilio_account_sid": "Account SID",
            "api_key_sid": "API key SID",
            "api_key_secret": "API key secret",
            "auth_token": "Auth token",
            "twiml_app_sid": "TwiML app SID",
            "record_calls": "Record every call",
            "recording_notice_audio": "Recording notice: recorded clip",
            "recording_notice_text": "Recording notice: wording",
            "callback_message_audio": "Message for people who phone this number: recorded clip",
            "callback_message_text": "Message for people who phone this number: wording",
            "say_voice": "Computer voice",
            "heads_up_text": "\"I am about to phone you\" WhatsApp",
            "heads_up_template": "Approved template to use after 24 quiet hours",
            "missed_call_text": "\"I tried to phone you\" WhatsApp",
            "missed_call_template": "Approved template to use after 24 quiet hours",
            "callback_whatsapp": "Send a WhatsApp to someone who phones this number",
            "callback_whatsapp_text": "What that WhatsApp says",
            "callback_template": "Approved template to use after 24 quiet hours",
            "agents_hear_own_calls": "People can play back their own calls",
            "retention_years": "Keep calls for how many years?",
            "daily_call_cap": "Most calls one person can make in a day",
            "ring_seconds": "Ring for how many seconds?",
            "max_call_minutes": "Longest call, in minutes",
            "transcribe_calls": "Write a transcript of every recorded call",
            "speech_region": "Azure Speech region",
            "speech_key": "Azure Speech key",
            "speech_locales": "Languages spoken on calls",
            "agent_channel": "Which side of the recording is our staff member?",
            "summarise_calls": "Write a short summary of every call",
            "summary_api_key": "Claude API key (for summaries)",
        }
        help_texts = {
            "speech_region": "The region of your Azure Speech resource, e.g. uksouth. It must be a region that offers "
                             "fast transcription; southafricanorth does not.",
            "phone_number": "Your Twilio number, e.g. +27600180545.",
            "twilio_account_sid": "Twilio console home page. Starts with AC.",
            "api_key_sid": "Twilio: Account > API keys & tokens > Create API key (Standard). Starts with SK.",
            "api_key_secret": "Shown once when the key is made. Stored encrypted. Leave empty to keep the one saved.",
            "auth_token": "Twilio: Account > API keys & tokens > Auth token. We use it to check that calls to "
                          "this system really come from Twilio. Leave empty to keep the one saved.",
            "twiml_app_sid": "Twilio: Voice > TwiML apps. Starts with AP.",
            "recording_notice_audio": "MP3 or WAV, five seconds or less. Played to the person before they are "
                                      "connected. Without a clip, a computer voice reads the wording below.",
            "callback_message_audio": "MP3 or WAV. Without a clip, a computer voice reads the wording below.",
            "say_voice": "Only used when no clip is loaded.",
            "heads_up_text": "You can use {name}, {agent} and {number}.",
            "missed_call_text": "You can use {name}, {agent} and {number}.",
            "heads_up_template": "The template's values are filled in this order: their name, your name, this number.",
            "agents_hear_own_calls": "Switch off and only people with the \"Listen to everyone's recorded "
                                     "calls\" right can play any recording.",
            "retention_years": "After this the recording, transcript and note are deleted.",
            "speech_locales": "Language codes separated by commas, e.g. en-ZA,af-ZA.",
            "agent_channel": "0 or 1. Make one test call and look at the transcript: if the two sides are "
                             "swapped, change this.",
            "speech_key": "Stored encrypted. Leave empty to keep the one saved.",
            "summary_api_key": "Stored encrypted. Leave empty to keep the one saved, or to use the one set up on the server.",
        }
        widgets = {
            "api_key_secret": forms.PasswordInput(attrs={"autocomplete": "new-password"}),
            "auth_token": forms.PasswordInput(attrs={"autocomplete": "new-password"}),
            "speech_key": forms.PasswordInput(attrs={"autocomplete": "new-password"}),
            "summary_api_key": forms.PasswordInput(attrs={"autocomplete": "new-password"}),
            "recording_notice_audio": forms.ClearableFileInput(attrs={"accept": ".mp3,.wav"}),
            "callback_message_audio": forms.ClearableFileInput(attrs={"accept": ".mp3,.wav"}),
        }

    def __init__(self, *args, workspace=None, **kwargs):
        super().__init__(*args, **kwargs)
        templates = MessageTemplate.objects.for_workspace(workspace).filter(
            status=MessageTemplate.Status.APPROVED
        )
        for name in ("heads_up_template", "missed_call_template", "callback_template"):
            self.fields[name].queryset = templates
            self.fields[name].empty_label = "None chosen"
        self.stored = {}
        for name in SECRET_FIELDS:
            self.fields[name].required = False
            self.stored[name] = bool(self.instance.pk and getattr(self.instance, name))
            self.initial[name] = ""

    def clean_phone_number(self):
        try:
            return numbers.to_e164(self.cleaned_data["phone_number"])
        except numbers.NumberRefused as exc:
            raise forms.ValidationError(str(exc)) from exc

    def _clip(self, name):
        clip = self.cleaned_data.get(name)
        if clip and hasattr(clip, "size") and name in self.files:
            if not clip.name.lower().endswith(CLIP_TYPES):
                raise forms.ValidationError("Use an MP3 or WAV file.")
            if clip.size > CLIP_MAX_BYTES:
                raise forms.ValidationError("That clip is too big. Keep it under 2 MB.")
        return clip

    def clean_recording_notice_audio(self):
        return self._clip("recording_notice_audio")

    def clean_callback_message_audio(self):
        return self._clip("callback_message_audio")

    def clean_agent_channel(self):
        value = self.cleaned_data["agent_channel"]
        if value not in (0, 1):
            raise forms.ValidationError("Use 0 or 1.")
        return value

    def clean_retention_years(self):
        value = self.cleaned_data["retention_years"]
        if not 1 <= value <= 20:
            raise forms.ValidationError("Choose between 1 and 20 years.")
        return value

    def clean(self):
        cleaned = super().clean()
        for name in SECRET_FIELDS:
            if not cleaned.get(name) and self.instance.pk:
                cleaned[name] = getattr(self.instance, name)
        return cleaned


class WebhookSubscriptionForm(forms.ModelForm):
    class Meta:
        model = WebhookSubscription
        fields = ["name", "url"]
        labels = {"name": "Which system is told?", "url": "Its web address"}

    def clean_url(self):
        url = self.cleaned_data["url"]
        if not url.startswith("https://"):
            raise forms.ValidationError("Use an https address.")
        return url
