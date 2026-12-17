"""The only code that talks to Twilio.

Everything a call needs from Twilio is here: the short-lived token the
browser uses, the instructions (TwiML) that tell Twilio whom to dial, the
check that a webhook really came from Twilio, and the fetching and deleting
of what Twilio keeps afterwards.

The comms guard lives here too. A number is only ever dialled because
`dial_twiml` wrote it into the instructions, so checking there means no code
path can place a call around the guard.
"""

import base64
import hashlib
import hmac
import json
import logging
import time
from xml.sax.saxutils import escape, quoteattr

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

API = "https://api.twilio.com/2010-04-01"
TIMEOUT = 30
DOWNLOAD_TIMEOUT = 240
TOKEN_SPARE_SECONDS = 300


class VoiceTransportError(Exception):
    def __init__(self, message, *, status=None, friendly=None):
        super().__init__(message)
        self.status = status
        self.friendly = friendly or "Twilio could not do that just now."


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def call_blocked(to_number):
    """Why this number must not be called in this environment, or None."""
    from apps.channels_wa.comms_guard import LIVE, SUPPRESS, outbound_blocked

    reason = outbound_blocked(to_number)
    if not reason:
        return None
    mode = getattr(settings, "OUTBOUND_COMMS_MODE", SUPPRESS)
    if mode == SUPPRESS:
        return "Calls are switched off on this system at the moment."
    if mode != LIVE:
        return "This system is in test mode and that number is not on the test list, so it was not called."
    return reason


class TwilioVoice:
    def __init__(self, channel):
        self.channel = channel

    # -- the browser's token -------------------------------------------------

    def access_token(self, identity):
        """A token that lets one browser place calls through our TwiML app, and nothing else.

        It carries no incoming grant: a browser holding it cannot be rung. It lasts as long as the
        longest call this number allows, because Twilio cuts the browser's line to it when the token
        runs out, and that ends a call in progress.
        """
        channel = self.channel
        now = int(time.time())
        ttl = (channel.ring_seconds or 30) + (channel.max_call_minutes or 60) * 60 + TOKEN_SPARE_SECONDS
        header = {"typ": "JWT", "alg": "HS256", "cty": "twilio-fpa;v=1"}
        payload = {
            "jti": f"{channel.api_key_sid}-{now}",
            "iss": channel.api_key_sid,
            "sub": channel.twilio_account_sid,
            "iat": now,
            "exp": now + ttl,
            "grants": {
                "identity": identity,
                "voice": {"outgoing": {"application_sid": channel.twiml_app_sid}},
            },
        }
        signing_input = (
            _b64url(json.dumps(header, separators=(",", ":")).encode())
            + "."
            + _b64url(json.dumps(payload, separators=(",", ":")).encode())
        )
        signature = hmac.new(channel.api_key_secret.encode(), signing_input.encode(), hashlib.sha256).digest()
        return signing_input + "." + _b64url(signature)

    # -- webhooks ------------------------------------------------------------

    def valid_signature(self, url, params, signature):
        """Twilio signs the full address plus every posted field, sorted by name."""
        if not signature or not self.channel.auth_token:
            return False
        data = url + "".join(f"{key}{params[key]}" for key in sorted(params))
        expected = base64.b64encode(
            hmac.new(self.channel.auth_token.encode(), data.encode(), hashlib.sha1).digest()
        ).decode()
        return hmac.compare_digest(expected, signature)

    # -- instructions to Twilio ----------------------------------------------

    def _speak(self, audio, text):
        if audio:
            return f"<Play>{escape(settings.PUBLIC_BASE_URL + audio.url)}</Play>"
        voice = self.channel.say_voice or "alice"
        return f"<Say voice={quoteattr(voice)}>{escape(text)}</Say>"

    def dial_twiml(self, call):
        """Returns (twiml, reason). `reason` is set when the call was refused and nobody is dialled."""
        blocked = call_blocked(call.to_number)
        if blocked:
            logger.info("call blocked by the comms guard call=%s", call.pk)
            return f"<Response><Say>{escape(blocked)}</Say><Hangup/></Response>", blocked

        channel = self.channel
        dial = {
            "answerOnBridge": "true",
            "callerId": channel.phone_number,
            "timeout": str(channel.ring_seconds or 30),
            "timeLimit": str((channel.max_call_minutes or 60) * 60),
            "action": channel.url("dial-done"),
            "method": "POST",
        }
        if channel.record_calls:
            dial.update({
                "record": "record-from-answer-dual",
                "recordingStatusCallback": channel.url("recording"),
                "recordingStatusCallbackEvent": "completed",
                "recordingStatusCallbackMethod": "POST",
            })
        number = {
            "statusCallback": channel.url("status"),
            "statusCallbackEvent": "initiated ringing answered completed",
            "statusCallbackMethod": "POST",
        }
        if channel.record_calls:
            number.update({"url": channel.url("notice"), "method": "POST"})
        attrs = lambda d: " ".join(f"{k}={quoteattr(v)}" for k, v in d.items())  # noqa: E731
        return (
            f"<Response><Dial {attrs(dial)}><Number {attrs(number)}>"
            f"{escape(call.to_number)}</Number></Dial></Response>"
        ), None

    def notice_twiml(self):
        """Played to the person we phoned, before they are connected to the agent."""
        return "<Response>" + self._speak(
            self.channel.recording_notice_audio, self.channel.recording_notice_text
        ) + "</Response>"

    def callback_twiml(self):
        """What someone hears when they phone the number. It never dials anyone."""
        return "<Response>" + self._speak(
            self.channel.callback_message_audio, self.channel.callback_message_text
        ) + "<Hangup/></Response>"

    @staticmethod
    def empty_twiml():
        return "<Response/>"

    # -- REST ----------------------------------------------------------------

    def _auth(self):
        return (self.channel.api_key_sid, self.channel.api_key_secret)

    def _url(self, path):
        account = f"{API}/Accounts/{self.channel.twilio_account_sid}"
        return f"{account}/{path}" if path else f"{account}.json"

    def _request(self, method, path, **kwargs):
        if not self.channel.has_credentials:
            raise VoiceTransportError("no credentials", friendly="The Twilio details have not been filled in yet.")
        try:
            response = requests.request(method, self._url(path), auth=self._auth(),
                                        timeout=kwargs.pop("timeout", TIMEOUT), **kwargs)
        except requests.RequestException as exc:
            raise VoiceTransportError(f"twilio unreachable: {exc.__class__.__name__}",
                                      friendly="We could not reach Twilio.") from exc
        return response

    def _json(self, method, path, **kwargs):
        response = self._request(method, path, **kwargs)
        if response.status_code >= 400:
            friendly = None
            if response.status_code in (401, 403):
                friendly = "Twilio did not accept the API key. Check the key, its secret and the account SID."
            raise VoiceTransportError(f"twilio {method} {path} -> {response.status_code}",
                                      status=response.status_code, friendly=friendly)
        try:
            return response.json()
        except ValueError:
            return {}

    def owns_number(self):
        """Proves the account SID and API key work together, and says whether the number is on
        this account. A Standard key may not read the account record itself, so we ask for the
        number instead."""
        found = self._json("GET", "IncomingPhoneNumbers.json",
                           params={"PhoneNumber": self.channel.phone_number, "PageSize": 1})
        return bool(found.get("incoming_phone_numbers"))

    def fetch_call(self, call_sid):
        return self._json("GET", f"Calls/{call_sid}.json")

    def _delete(self, path):
        """True when it is gone, whether we deleted it or it was already gone."""
        response = self._request("DELETE", path)
        if response.status_code in (200, 204, 404):
            return True
        raise VoiceTransportError(f"twilio DELETE {path} -> {response.status_code}", status=response.status_code)

    def delete_recording(self, recording_sid):
        return self._delete(f"Recordings/{recording_sid}.json")

    def delete_call(self, call_sid):
        return self._delete(f"Calls/{call_sid}.json")

    def list_recordings(self, limit=200):
        return self._json("GET", "Recordings.json", params={"PageSize": limit}).get("recordings", [])

    def list_calls(self, limit=200):
        return self._json("GET", "Calls.json", params={"PageSize": limit}).get("calls", [])

    def download_recording(self, recording_sid, destination):
        """Stream the two-sided WAV into `destination` (a binary file). Returns (content type, bytes)."""
        response = self._request("GET", f"Recordings/{recording_sid}.wav",
                                 params={"RequestedChannels": 2}, stream=True, timeout=DOWNLOAD_TIMEOUT)
        if response.status_code != 200:
            raise VoiceTransportError(f"twilio recording {recording_sid} -> {response.status_code}",
                                      status=response.status_code)
        size = 0
        try:
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if chunk:
                    destination.write(chunk)
                    size += len(chunk)
        except requests.RequestException as exc:
            raise VoiceTransportError("recording download was cut off") from exc
        return response.headers.get("Content-Type", ""), size
