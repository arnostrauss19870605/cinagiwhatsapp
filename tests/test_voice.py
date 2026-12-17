"""Phone calls.

A call button is a way to ring anyone's phone on the company's account, and a
recording is the most sensitive thing this platform holds. These tests pin
down who may dial whom, that Twilio's word is checked before it is trusted,
that a recording is never deleted at Twilio before ours is proven good, that
it is kept for its five years and no longer, and that none of it crosses a
workspace boundary.

Nothing here reaches Twilio or Claude: every transport call is a mock.
"""

import base64
import datetime as dt
import hashlib
import hmac
import io
import json
import shutil
import tempfile
import wave
from unittest import mock

import requests
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.channels_voice import calling, hooks, numbers, recordings, speech, tasks
from apps.channels_voice.models import (
    Call, CallbackAttempt, CallRecording, CallTranscript, VoiceChannel, WebhookSubscription, digest,
)
from apps.channels_voice.transport import TwilioVoice, VoiceTransportError
from apps.channels_voice.transport.twilio_voice import call_blocked
from apps.contacts.models import Contact
from apps.core.models import AuditLog
from apps.channels_wa.models import WhatsAppChannel
from apps.inbox.models import Conversation, Message
from apps.integrations.models import ApiKey
from apps.workspaces.models import Workspace, WorkspaceMembership

BASE = "https://wa.example.test"
TWILIO = "apps.channels_voice.transport.twilio_voice.TwilioVoice."
ACCOUNT = "AC" + "1" * 32
MEDIA = tempfile.mkdtemp(prefix="voice-tests-")


def tearDownModule():
    shutil.rmtree(MEDIA, ignore_errors=True)


def wav_bytes(seconds=3, rate=8000, channels=2):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\x01\x02" * channels * rate * seconds)
    return buffer.getvalue()


def downloads(data, content_type="audio/x-wav"):
    def download(self, sid, destination):
        destination.write(data)
        return content_type, len(data)
    return download


@override_settings(PUBLIC_BASE_URL=BASE, OUTBOUND_COMMS_MODE="live", MEDIA_ROOT=MEDIA, ANTHROPIC_API_KEY="")
class VoiceBase(TestCase):
    def setUp(self):
        # Anything not mocked by a test meets a dead line, never the real Twilio or anyone else.
        offline = mock.patch("requests.sessions.Session.request",
                             side_effect=requests.ConnectionError("tests are offline"))
        self.outside_requests = offline.start()
        self.addCleanup(offline.stop)
        claude_offline = mock.patch("anthropic.Anthropic", side_effect=RuntimeError("tests are offline"))
        claude_offline.start()
        self.addCleanup(claude_offline.stop)
        User = get_user_model()
        self.workspace = Workspace.objects.create(name="Claims")
        self.agent = User.objects.create_user("michelle", "michelle@example.com", "pw12345678")
        self.membership = WorkspaceMembership.objects.create(
            user=self.agent, workspace=self.workspace, role="agent", can_make_calls=True)
        self.channel = VoiceChannel.objects.create(
            workspace=self.workspace, display_name="Claims line", phone_number="+27870000000",
            twilio_account_sid=ACCOUNT, api_key_sid="SK" + "2" * 32, api_key_secret="key-secret",
            auth_token="auth-token", twiml_app_sid="AP" + "3" * 32,
        )
        self.contact = Contact.objects.create(workspace=self.workspace, wa_id="27821234567", profile_name="Thabo")

    def place(self, **kwargs):
        return calling.place_call(self.workspace, self.agent, "0821234567", contact=self.contact, **kwargs)

    def twilio_post(self, name, params, *, token="auth-token"):
        path = f"/voice/twilio/{name}/"
        params = {"AccountSid": ACCOUNT, **params}
        data = BASE + path + "".join(f"{k}{params[k]}" for k in sorted(params))
        signature = base64.b64encode(hmac.new(token.encode(), data.encode(), hashlib.sha1).digest()).decode()
        return self.client.post(path, params, HTTP_X_TWILIO_SIGNATURE=signature)

    def dial(self, call=None):
        """Walk a call up to the moment Twilio has been told whom to ring."""
        if call is None:
            call, _ = self.place()
        code = call.issue_connect_code()
        call.save()
        response = self.twilio_post("voice", {
            "Call": str(call.pk), "Code": code, "CallSid": "CA-parent", "From": f"client:agent{self.agent.pk}"})
        call.refresh_from_db()
        return call, response

    def answered_call(self, seconds=3):
        call, _ = self.dial()
        calling.apply_status(call.pk, "ringing", child_sid="CA-child")
        calling.apply_status(call.pk, "in_progress")
        calling.apply_status(call.pk, "completed", duration=seconds)
        call.refresh_from_db()
        return call


class NumberTests(TestCase):
    def test_south_african_numbers_in_every_usual_spelling(self):
        for written in ("0821234567", "+27 82 123 4567", "27821234567", "082-123-4567"):
            self.assertEqual(numbers.to_e164(written), "+27821234567")

    def test_foreign_and_premium_numbers_are_refused(self):
        for written in ("+447911123456", "0901234567", "12345", ""):
            with self.assertRaises(numbers.NumberRefused):
                numbers.to_e164(written)

    def test_mask_hides_the_middle(self):
        self.assertNotIn("123", numbers.mask("+27821234567"))
        self.assertTrue(numbers.mask("+27821234567").endswith("4567"))


class SignatureTests(VoiceBase):
    def test_every_twilio_address_refuses_an_unsigned_request(self):
        for name in ("voice", "notice", "dial-done", "status", "recording", "callback"):
            response = self.client.post(f"/voice/twilio/{name}/", {"AccountSid": ACCOUNT, "CallSid": "CA1"})
            self.assertEqual(response.status_code, 403, name)

    def test_a_signature_made_with_the_wrong_token_is_refused(self):
        response = self.twilio_post("status", {"CallSid": "CA1", "CallStatus": "completed"}, token="guess")
        self.assertEqual(response.status_code, 403)

    def test_a_changed_field_breaks_the_signature(self):
        params = {"AccountSid": ACCOUNT, "CallSid": "CA1", "CallStatus": "ringing"}
        client = TwilioVoice(self.channel)
        url = BASE + "/voice/twilio/status/"
        data = url + "".join(f"{k}{params[k]}" for k in sorted(params))
        good = base64.b64encode(hmac.new(b"auth-token", data.encode(), hashlib.sha1).digest()).decode()
        self.assertTrue(client.valid_signature(url, params, good))
        self.assertFalse(client.valid_signature(url, {**params, "CallStatus": "completed"}, good))
        self.assertFalse(client.valid_signature(url + "?x=1", params, good))

    def test_refused_requests_change_nothing(self):
        call, _ = self.place()
        self.client.post("/voice/twilio/callback/", {"AccountSid": ACCOUNT, "CallSid": "CA9", "From": "+27820000000"})
        self.assertEqual(CallbackAttempt.objects.count(), 0)
        call.refresh_from_db()
        self.assertEqual(call.status, "queued")


class TokenTests(VoiceBase):
    def test_token_allows_outgoing_calls_only(self):
        token = TwilioVoice(self.channel).access_token("agent1")
        header, payload, signature = token.split(".")
        pad = lambda part: part + "=" * (-len(part) % 4)  # noqa: E731
        claims = json.loads(base64.urlsafe_b64decode(pad(payload)))
        self.assertEqual(claims["grants"]["voice"], {"outgoing": {"application_sid": self.channel.twiml_app_sid}})
        self.assertNotIn("incoming", json.dumps(claims))
        self.assertEqual(claims["exp"] - claims["iat"],
                         self.channel.ring_seconds + self.channel.max_call_minutes * 60 + 300)
        expected = hmac.new(b"key-secret", f"{header}.{payload}".encode(), hashlib.sha256).digest()
        self.assertEqual(base64.urlsafe_b64decode(pad(signature)), expected)


class PlacingTests(VoiceBase):
    def test_a_person_without_the_right_cannot_call(self):
        self.membership.can_make_calls = False
        self.membership.save()
        with self.assertRaises(calling.CallRefused) as raised:
            self.place()
        self.assertEqual(raised.exception.status, 403)
        self.assertEqual(Call.objects.count(), 0)

    def test_someone_from_another_workspace_cannot_call_from_this_one(self):
        outsider = get_user_model().objects.create_user("x", "x@example.com", "pw12345678")
        other = Workspace.objects.create(name="Other")
        WorkspaceMembership.objects.create(user=outsider, workspace=other, role="owner")
        with self.assertRaises(calling.CallRefused):
            calling.place_call(self.workspace, outsider, "0821234567")

    def test_one_call_at_a_time(self):
        call, _ = self.dial()
        with self.assertRaises(calling.CallRefused) as raised:
            self.place()
        self.assertEqual(raised.exception.status, 409)

    def test_a_window_that_was_never_dialled_does_not_block_the_next_call(self):
        first, _ = self.place()
        second, _ = self.place()
        first.refresh_from_db()
        self.assertEqual(first.status, "cancelled")
        self.assertEqual(second.status, "queued")
        self.assertFalse(Message.objects.filter(payload__call=str(first.pk)).exists())

    def test_daily_limit(self):
        self.channel.daily_call_cap = 1
        self.channel.save()
        call, _ = self.place()
        calling.cancel(call)
        with self.assertRaises(calling.CallRefused) as raised:
            self.place()
        self.assertEqual(raised.exception.status, 429)

    def test_missing_twilio_details_stop_a_call_with_a_plain_reason(self):
        self.channel.auth_token = ""
        self.channel.save()
        with self.assertRaises(calling.CallRefused) as raised:
            self.place()
        self.assertEqual(raised.exception.status, 409)

    def test_the_call_button_opens_the_window_and_dials_nothing(self):
        self.client.force_login(self.agent)
        with mock.patch("requests.request") as request, mock.patch("requests.post") as post:
            response = self.client.post("/voice/call/start/", {"contact": self.contact.pk})
        call = Call.objects.get()
        self.assertRedirects(response, f"/voice/call/w/{call.pk}/", fetch_redirect_response=False)
        self.assertEqual(call.to_number, "+27821234567")
        self.assertEqual(call.status, "queued")
        request.assert_not_called()
        post.assert_not_called()

    def test_the_call_button_cannot_reach_another_workspaces_contact(self):
        other = Workspace.objects.create(name="Other")
        stranger = Contact.objects.create(workspace=other, wa_id="27829999999")
        self.client.force_login(self.agent)
        response = self.client.post("/voice/call/start/", {"contact": stranger.pk})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(Call.objects.count(), 0)


class TicketTests(VoiceBase):
    def test_a_ticket_opens_the_window_once(self):
        call, ticket = self.place()
        first = self.client.get(f"/voice/call/{ticket}/")
        self.assertRedirects(first, f"/voice/call/w/{call.pk}/", fetch_redirect_response=False)
        self.assertEqual(self.client.get(f"/voice/call/w/{call.pk}/").status_code, 200)
        fresh = self.client_class()
        self.assertEqual(fresh.get(f"/voice/call/{ticket}/").status_code, 410)

    def test_a_ticket_expires(self):
        call, ticket = self.place()
        Call.objects.filter(pk=call.pk).update(ticket_expires_at=timezone.now() - dt.timedelta(seconds=1))
        self.assertEqual(self.client.get(f"/voice/call/{ticket}/").status_code, 410)

    def test_the_ticket_is_stored_only_as_a_hash(self):
        call, ticket = self.place()
        self.assertEqual(call.ticket_hash, digest(ticket))
        self.assertNotIn(ticket, json.dumps(list(Call.objects.values("ticket_hash", "context"))))

    def test_the_window_is_closed_to_anyone_without_the_ticket(self):
        call, _ = self.place()
        self.assertEqual(self.client.get(f"/voice/call/w/{call.pk}/").status_code, 404)
        self.assertEqual(self.client.post(f"/voice/call/w/{call.pk}/token/").status_code, 404)
        other = get_user_model().objects.create_user("o", "o@example.com", "pw12345678")
        WorkspaceMembership.objects.create(user=other, workspace=self.workspace, role="owner")
        self.client.force_login(other)
        self.assertEqual(self.client.post(f"/voice/call/w/{call.pk}/token/").status_code, 404)

    def test_the_window_hands_out_a_token_for_this_call_only(self):
        call, ticket = self.place()
        self.client.get(f"/voice/call/{ticket}/")
        answer = self.client.post(f"/voice/call/w/{call.pk}/token/").json()
        self.assertTrue(answer["ok"])
        self.assertEqual(answer["params"]["Call"], str(call.pk))
        self.assertNotIn("To", answer["params"])
        self.assertNotIn("+27821234567", json.dumps(answer))


class DialTests(VoiceBase):
    def test_the_number_comes_from_the_call_row_never_from_the_request(self):
        call, _ = self.place()
        code = call.issue_connect_code()
        call.save()
        response = self.twilio_post("voice", {
            "Call": str(call.pk), "Code": code, "CallSid": "CA-parent", "From": f"client:agent{self.agent.pk}",
            "To": "+27839999999", "Number": "+27839999999",
        })
        body = response.content.decode()
        self.assertIn("+27821234567", body)
        self.assertNotIn("+27839999999", body)
        self.assertIn('callerId="+27870000000"', body)
        self.assertIn("record-from-answer-dual", body)

    def test_a_connect_code_works_once(self):
        call, first = self.dial()
        self.assertIn("<Dial", first.content.decode())
        again = self.twilio_post("voice", {
            "Call": str(call.pk), "Code": "anything", "CallSid": "CA-two", "From": f"client:agent{self.agent.pk}"})
        self.assertNotIn("<Dial", again.content.decode())

    def test_a_wrong_code_or_another_persons_browser_dials_nobody(self):
        call, _ = self.place()
        code = call.issue_connect_code()
        call.save()
        for params in (
            {"Call": str(call.pk), "Code": "wrong", "From": f"client:agent{self.agent.pk}"},
            {"Call": str(call.pk), "Code": code, "From": "client:agent999999"},
            {"Call": "not-a-uuid", "Code": code, "From": f"client:agent{self.agent.pk}"},
            {"To": "+27821234567", "From": f"client:agent{self.agent.pk}"},
        ):
            body = self.twilio_post("voice", {"CallSid": "CA-x", **params}).content.decode()
            self.assertNotIn("<Dial", body)
            self.assertNotIn("<Number", body)

    def test_recording_can_be_switched_off(self):
        self.channel.record_calls = False
        self.channel.save()
        _, response = self.dial()
        self.assertNotIn("record", response.content.decode().lower().replace("recordingstatus", ""))

    def test_test_mode_dials_nobody_even_if_the_call_row_exists(self):
        call, _ = self.place()
        with override_settings(OUTBOUND_COMMS_MODE="suppress"):
            call, response = self.dial(call)
        self.assertNotIn("<Dial", response.content.decode())
        self.assertNotIn("+27821234567", response.content.decode())
        self.assertEqual(call.status, "failed")

    def test_the_guard_refuses_before_a_call_row_is_made(self):
        with override_settings(OUTBOUND_COMMS_MODE="allowlist", OUTBOUND_ALLOWLIST=["0829999999"]):
            self.assertTrue(call_blocked("+27821234567"))
            self.assertIsNone(call_blocked("+27829999999"))
            with self.assertRaises(calling.CallRefused) as raised:
                self.place()
        self.assertEqual(raised.exception.status, 422)
        self.assertEqual(Call.objects.count(), 0)


class StatusTests(VoiceBase):
    def test_status_only_moves_forward(self):
        call = self.answered_call()
        self.assertEqual(call.status, "completed")
        calling.apply_status(call.pk, "ringing")
        calling.apply_status(call.pk, "no_answer")
        call.refresh_from_db()
        self.assertEqual(call.status, "completed")
        self.assertIsNotNone(call.answered_at)

    def test_twilio_callbacks_walk_the_call_through_and_repeat_safely(self):
        whatsapp = WhatsAppChannel.objects.create(
            workspace=self.workspace, display_name="Claims", phone_number_id="123", is_active=True)
        Conversation.objects.create(workspace=self.workspace, channel=whatsapp, contact=self.contact)
        call, _ = self.dial()
        for status in ("ringing", "in-progress", "in-progress", "completed", "completed"):
            response = self.twilio_post("status", {
                "CallSid": "CA-child", "ParentCallSid": "CA-parent", "CallStatus": status, "CallDuration": "42"})
            self.assertEqual(response.status_code, 200)
        call.refresh_from_db()
        self.assertEqual(call.status, "completed")
        self.assertEqual(call.duration_seconds, 42)
        self.assertEqual(call.child_call_sid, "CA-child")
        self.assertEqual(Message.objects.filter(payload__call=str(call.pk)).count(), 1)
        self.assertEqual(AuditLog.objects.filter(action="call.ended").count(), 1)

    def test_a_call_that_rings_out_is_no_answer(self):
        call, _ = self.dial()
        self.twilio_post("dial-done", {"CallSid": "CA-parent", "DialCallStatus": "no-answer"})
        call.refresh_from_db()
        self.assertEqual(call.status, "no_answer")
        self.assertIsNone(call.answered_at)

    def test_keeping_date_is_five_years_after_the_call(self):
        call = self.answered_call()
        self.assertEqual(call.delete_after, call.retention_date())
        self.assertEqual(call.delete_after.year, timezone.localdate().year + 5)

    def test_a_call_outlives_its_contact(self):
        call = self.answered_call()
        self.contact.delete()
        call.refresh_from_db()
        self.assertIsNone(call.contact)
        self.assertEqual(call.to_number, "+27821234567")
        self.assertEqual(call.display_name, "Thabo")


class CallbackTests(VoiceBase):
    def test_someone_phoning_the_number_hears_a_message_and_nobody_is_dialled(self):
        with mock.patch("requests.request") as request, mock.patch("requests.post") as post:
            response = self.twilio_post("callback", {
                "CallSid": "CA-in", "From": "+27821234567", "To": "+27870000000"})
        body = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("<Dial", body)
        self.assertNotIn("<Client", body)
        self.assertIn("<Hangup", body)
        request.assert_not_called()
        post.assert_not_called()
        attempt = CallbackAttempt.objects.get()
        self.assertEqual(attempt.contact, self.contact)
        self.assertEqual(Call.objects.count(), 0)

    def test_a_repeated_callback_is_noted_once(self):
        for _ in range(3):
            self.twilio_post("callback", {"CallSid": "CA-in", "From": "+27821234567", "To": "+27870000000"})
        self.assertEqual(CallbackAttempt.objects.count(), 1)


class RecordingTests(VoiceBase):
    def recording_for(self, call, seconds=3):
        return CallRecording.objects.create(
            workspace=self.workspace, call=call, recording_sid="RE-1", duration_seconds=seconds)

    def test_brought_home_checked_and_only_then_deleted_at_twilio(self):
        call = self.answered_call()
        recording = self.recording_for(call)
        order = []
        data = wav_bytes(3)

        def download(client, sid, destination):
            order.append("download")
            destination.write(data)
            return "audio/x-wav", len(data)

        def delete(client, sid):
            stored = CallRecording.objects.get(pk=recording.pk)
            self.assertEqual(stored.state, "fetched")
            with stored.file.open("rb") as handle:
                self.assertEqual(hashlib.sha256(handle.read()).hexdigest(), stored.sha256)
            order.append("delete")

        with mock.patch(TWILIO + "download_recording", download), mock.patch(TWILIO + "delete_recording", delete):
            self.assertTrue(recordings.fetch_and_store(recording))
        self.assertEqual(order, ["download", "delete"])
        recording.refresh_from_db()
        self.assertIsNotNone(recording.deleted_at_twilio)
        self.assertEqual(recording.source_sha256, hashlib.sha256(data).hexdigest())
        self.assertTrue(recording.file.name.startswith(f"calls/{self.workspace.pk}/"))
        self.assertTrue(recordings.verify(recording))

    def test_a_bad_download_leaves_twilios_copy_alone(self):
        call = self.answered_call()
        for data, content_type, seconds in (
            (b"tiny", "audio/x-wav", 3),
            (b"<html>" + b"x" * 4000, "text/html", 3),
            (wav_bytes(3), "audio/x-wav", 60),
        ):
            CallRecording.objects.all().delete()
            recording = self.recording_for(call, seconds)
            with mock.patch(TWILIO + "download_recording", downloads(data, content_type)), \
                    mock.patch(TWILIO + "delete_recording") as delete:
                self.assertFalse(recordings.fetch_and_store(recording))
            delete.assert_not_called()
            recording.refresh_from_db()
            self.assertEqual(recording.state, "failed")
            self.assertIsNone(recording.deleted_at_twilio)

    def test_a_copy_that_does_not_read_back_the_same_is_not_trusted(self):
        call = self.answered_call()
        recording = self.recording_for(call)
        with mock.patch(TWILIO + "download_recording", downloads(wav_bytes(3))), \
                mock.patch(TWILIO + "delete_recording") as delete, \
                mock.patch("apps.channels_voice.recordings.file_sha256", side_effect=["a", "b", "c"]):
            self.assertFalse(recordings.fetch_and_store(recording))
        delete.assert_not_called()

    def test_twilio_failing_to_delete_is_retried_without_downloading_again(self):
        call = self.answered_call()
        recording = self.recording_for(call)
        with mock.patch(TWILIO + "download_recording", downloads(wav_bytes(3))), \
                mock.patch(TWILIO + "delete_recording", side_effect=VoiceTransportError("down")):
            self.assertFalse(recordings.fetch_and_store(recording))
        recording.refresh_from_db()
        self.assertEqual(recording.state, "fetched")
        with mock.patch(TWILIO + "download_recording") as download, mock.patch(TWILIO + "delete_recording"):
            self.assertTrue(recordings.fetch_and_store(recording))
        download.assert_not_called()

    def test_the_call_log_is_not_deleted_while_a_recording_is_still_at_twilio(self):
        call = self.answered_call()
        self.recording_for(call)
        with mock.patch(TWILIO + "delete_call") as delete_call:
            self.assertFalse(tasks.tidy_twilio_call(str(call.pk)))
            Call.objects.filter(pk=call.pk).update(twilio_deleted_at=None)
        delete_call.assert_not_called()

    def test_an_answered_call_with_no_recording_yet_keeps_its_log(self):
        call = self.answered_call()
        with mock.patch(TWILIO + "delete_call") as delete_call:
            self.assertFalse(tasks.tidy_twilio_call(str(call.pk)))
        delete_call.assert_not_called()

    def test_the_recording_callback_brings_it_home_then_clears_both_call_logs(self):
        call = self.answered_call()
        deleted = []
        with mock.patch(TWILIO + "download_recording", downloads(wav_bytes(3))), \
                mock.patch(TWILIO + "delete_recording") as delete_recording, \
                mock.patch(TWILIO + "fetch_call", return_value={"price": "-0.35"}), \
                mock.patch(TWILIO + "delete_call", lambda client, sid: deleted.append(sid)):
            for _ in range(2):
                self.twilio_post("recording", {
                    "CallSid": "CA-parent", "RecordingSid": "RE-9", "RecordingStatus": "completed",
                    "RecordingDuration": "3", "RecordingChannels": "2"})
        delete_recording.assert_called_once()
        self.assertEqual(sorted(deleted), ["CA-child", "CA-parent"])
        call.refresh_from_db()
        self.assertIsNotNone(call.twilio_deleted_at)
        self.assertEqual(CallRecording.objects.filter(call=call, state="fetched").count(), 1)

    def test_the_sweeper_finds_a_recording_whose_callback_never_came(self):
        call = self.answered_call()
        listed = [{"sid": "RE-lost", "call_sid": "CA-parent", "duration": "3", "channels": 2,
                   "date_created": "Mon, 14 Dec 2026 08:00:00 +0000"}]
        with mock.patch(TWILIO + "list_recordings", return_value=listed), \
                mock.patch(TWILIO + "list_calls", return_value=[]), \
                mock.patch(TWILIO + "download_recording", downloads(wav_bytes(3))), \
                mock.patch(TWILIO + "delete_recording") as delete_recording, \
                mock.patch(TWILIO + "fetch_call", return_value={}), \
                mock.patch(TWILIO + "delete_call") as delete_call:
            tasks.sweep_twilio()
        delete_recording.assert_called_once()
        self.assertEqual(delete_call.call_count, 2)
        self.assertEqual(CallRecording.objects.get(recording_sid="RE-lost").state, "fetched")
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.twilio_leftovers, 0)
        self.assertIsNotNone(self.channel.twilio_checked_at)

    def test_the_sweeper_reports_what_it_cannot_clear(self):
        listed = [{"sid": "RE-unknown", "call_sid": "CA-nobody", "date_created": "Mon, 14 Dec 2026 08:00:00 +0000"}]
        with mock.patch(TWILIO + "list_recordings", return_value=listed), \
                mock.patch(TWILIO + "list_calls", return_value=[]), \
                mock.patch(TWILIO + "delete_recording") as delete_recording:
            tasks.sweep_twilio()
        delete_recording.assert_not_called()
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.twilio_leftovers, 1)
        self.assertIn("recording", self.channel.twilio_leftover_detail)


class KeepingTests(VoiceBase):
    def stored_call(self):
        call = self.answered_call()
        recording = CallRecording(workspace=self.workspace, call=call, recording_sid="RE-k", state="fetched",
                                  fetched_at=timezone.now())
        recording.file.save("kept.wav", ContentFile(wav_bytes(1)))
        recording.save()
        CallTranscript.objects.create(workspace=self.workspace, call=call, state="done", text="Agent: hello")
        return call, recording

    def test_nothing_is_deleted_before_its_date(self):
        call, recording = self.stored_call()
        self.assertEqual(tasks.purge_expired_calls(), 0)
        recording.refresh_from_db()
        self.assertTrue(recording.file.storage.exists(recording.file.name))

    def test_past_its_date_the_recording_transcript_and_number_go_and_the_fact_of_the_call_stays(self):
        call, recording = self.stored_call()
        name = recording.file.name
        Call.objects.filter(pk=call.pk).update(delete_after=timezone.localdate() - dt.timedelta(days=1), note="x")
        self.assertEqual(tasks.purge_expired_calls(), 1)
        call.refresh_from_db()
        recording.refresh_from_db()
        self.assertFalse(recording.file.storage.exists(name))
        self.assertEqual(recording.state, "purged")
        self.assertEqual(call.transcripts.count(), 0)
        self.assertEqual((call.to_number, call.note), ("", ""))
        self.assertIsNotNone(call.purged_at)
        self.assertEqual(call.status, "completed")
        self.assertTrue(AuditLog.objects.filter(action="call.purged").exists())

    def test_a_call_on_hold_is_kept(self):
        call, recording = self.stored_call()
        Call.objects.filter(pk=call.pk).update(
            delete_after=timezone.localdate() - dt.timedelta(days=400), on_hold=True)
        self.assertEqual(tasks.purge_expired_calls(), 0)
        recording.refresh_from_db()
        self.assertTrue(recording.file.storage.exists(recording.file.name))

    def test_a_changed_or_missing_file_is_noticed(self):
        call, recording = self.stored_call()
        with recording.file.open("rb") as handle:
            recording.sha256 = hashlib.sha256(handle.read()).hexdigest()
        recording.save()
        with mock.patch("apps.channels_voice.alerts.tell_supervisors") as tell:
            self.assertEqual(tasks.verify_recordings(), 0)
            recording.file.storage.delete(recording.file.name)
            self.assertEqual(tasks.verify_recordings(), 1)
        tell.assert_called_once()


class ListeningTests(VoiceBase):
    def setUp(self):
        super().setUp()
        self.call = self.answered_call()
        recording = CallRecording(workspace=self.workspace, call=self.call, recording_sid="RE-l", state="fetched")
        recording.file.save("listen.wav", ContentFile(wav_bytes(1)))
        recording.save()
        self.recording = recording
        CallTranscript.objects.create(workspace=self.workspace, call=self.call, state="done",
                                      text="Agent: the secret word", summary="Secret summary",
                                      segments=[{"speaker": "agent", "start": 0, "end": 1, "text": "the secret word"}])
        self.url = f"/voice/calls/{self.call.pk}/recording/"

    def test_the_agent_hears_their_own_call_and_it_is_written_down(self):
        self.client.force_login(self.agent)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        b"".join(response.streaming_content)
        self.assertTrue(AuditLog.objects.filter(action="call.recording_played").exists())

    def test_part_of_a_file_can_be_asked_for(self):
        self.client.force_login(self.agent)
        response = self.client.get(self.url, HTTP_RANGE="bytes=10-19")
        self.assertEqual(response.status_code, 206)
        self.assertEqual(len(b"".join(response.streaming_content)), 10)

    def test_the_workspace_can_stop_agents_hearing_their_own_calls(self):
        self.channel.agents_hear_own_calls = False
        self.channel.save()
        self.client.force_login(self.agent)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        page = self.client.get(f"/voice/calls/{self.call.pk}/")
        self.assertNotContains(page, "the secret word")
        self.assertNotContains(page, "Secret summary")

    def test_another_agent_cannot_open_the_call_at_all(self):
        other = get_user_model().objects.create_user("o", "o@example.com", "pw12345678")
        WorkspaceMembership.objects.create(user=other, workspace=self.workspace, role="agent", can_make_calls=True)
        self.client.force_login(other)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.get(f"/voice/calls/{self.call.pk}/").status_code, 404)
        self.assertNotContains(self.client.get("/voice/calls/"), str(self.call.pk))

    def test_only_a_supervisor_downloads(self):
        self.client.force_login(self.agent)
        self.assertEqual(self.client.get(self.url + "?download=1").status_code, 403)

    def test_recordings_are_stored_where_the_web_server_refuses_to_serve(self):
        self.assertTrue(self.recording.file.name.startswith("calls/"))
        with open("nginx/nginx.conf", encoding="utf-8") as handle:
            self.assertIn("location ^~ /media/calls/ { return 404; }", handle.read())


class IsolationTests(VoiceBase):
    def setUp(self):
        super().setUp()
        self.call = self.answered_call()
        recording = CallRecording(workspace=self.workspace, call=self.call, recording_sid="RE-i", state="fetched")
        recording.file.save("iso.wav", ContentFile(wav_bytes(1)))
        recording.save()
        CallTranscript.objects.create(workspace=self.workspace, call=self.call, state="done", text="private")
        self.other = Workspace.objects.create(name="Brokers")
        self.intruder = get_user_model().objects.create_user("i", "i@example.com", "pw12345678")
        WorkspaceMembership.objects.create(user=self.intruder, workspace=self.other, role="owner")
        self.other_key, self.other_raw = ApiKey.issue(self.other, "Other system")
        ApiKey.objects.filter(pk=self.other_key.pk).update(can_place_calls=True, can_fetch_recordings=True)

    def test_an_owner_of_another_workspace_sees_none_of_it(self):
        self.client.force_login(self.intruder)
        for path in ("", "recording/", "update/", "hold/", "transcribe/"):
            url = f"/voice/calls/{self.call.pk}/{path}"
            response = self.client.post(url) if path in ("update/", "hold/", "transcribe/") else self.client.get(url)
            self.assertEqual(response.status_code, 404, url)
        self.assertNotContains(self.client.get("/voice/calls/?days=365"), "Thabo")
        self.assertEqual(self.client.get(f"/voice/numbers/{self.channel.pk}/").status_code, 404)
        self.assertTrue(AuditLog.objects.filter(action="access.denied").exists())

    def test_another_workspaces_api_key_sees_none_of_it(self):
        auth = {"HTTP_AUTHORIZATION": f"Bearer {self.other_raw}"}
        for path in ("", "/transcript", "/recording"):
            response = self.client.get(f"/api/voice/v1/calls/{self.call.pk}{path}", **auth)
            self.assertEqual(response.status_code, 404, path)

    def test_scoped_managers_keep_rows_apart(self):
        for model in (Call, CallRecording, CallTranscript, VoiceChannel):
            self.assertEqual(model.objects.for_workspace(self.other).count(), 0, model.__name__)
            self.assertEqual(model.objects.for_workspace(self.workspace).count(), 1, model.__name__)


class ApiTests(VoiceBase):
    def setUp(self):
        super().setUp()
        self.key, self.raw = ApiKey.issue(self.workspace, "Claims portal")
        self.key.can_place_calls = True
        self.key.allowed_origins = "https://claims.example.test"
        self.key.save()
        self.body = {"to": "phone:+27821234567", "agent_email": "Michelle@example.com",
                     "context": {"system": "claims", "ref": "claim:1511", "label": "CG8073",
                                 "url": "https://claims.example.test/manage/1511"}}

    def api(self, path="calls", body=None, method="post", raw=None):
        auth = {"HTTP_AUTHORIZATION": f"Bearer {raw or self.raw}"}
        if method == "get":
            return self.client.get(f"/api/voice/v1/{path}", **auth)
        return self.client.post(f"/api/voice/v1/{path}", json.dumps(body if body is not None else self.body),
                                content_type="application/json", **auth)

    def test_asking_for_a_call_gives_a_window_address_and_dials_nothing(self):
        with mock.patch("requests.request") as request:
            response = self.api()
        self.assertEqual(response.status_code, 201)
        data = response.json()
        call = Call.objects.get(pk=data["call_id"])
        self.assertTrue(data["call_url"].startswith(BASE + "/voice/call/"))
        self.assertEqual(data["window_name"], "cinagi-call")
        self.assertEqual(call.status, "queued")
        self.assertEqual(call.context["ref"], "claim:1511")
        self.assertEqual(call.agent, self.agent)
        request.assert_not_called()
        opened = self.client.get(data["call_url"][len(BASE):])
        self.assertEqual(opened.status_code, 302)
        page = self.client.get(opened["Location"])
        self.assertContains(page, "https://claims.example.test")
        self.assertNotContains(page, "+27821234567")

    def test_a_key_without_the_switch_cannot_place_calls(self):
        ApiKey.objects.filter(pk=self.key.pk).update(can_place_calls=False)
        response = self.api()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Call.objects.count(), 0)

    def test_no_key_no_call(self):
        self.assertEqual(self.api(raw="nonsense").status_code, 401)
        self.assertEqual(Call.objects.count(), 0)

    def test_the_named_person_must_have_the_right_here(self):
        self.membership.can_make_calls = False
        self.membership.save()
        self.assertEqual(self.api().status_code, 403)
        self.assertEqual(self.api(body={**self.body, "agent_email": "nobody@example.com"}).status_code, 400)
        self.assertEqual(Call.objects.count(), 0)

    def test_bad_requests_are_explained(self):
        for change in ({"to": "+27821234567"}, {"to": "phone:+447911123456"}, {"agent_email": ""},
                       {"context": "claim"}, {"context": {"url": "http://insecure.example"}}):
            response = self.api(body={**self.body, **change})
            self.assertEqual(response.status_code, 400, change)
            self.assertTrue(response.json().get("message"), change)

    def test_test_mode_answers_422(self):
        with override_settings(OUTBOUND_COMMS_MODE="suppress"):
            self.assertEqual(self.api().status_code, 422)

    def test_calls_can_be_found_by_the_other_systems_reference(self):
        call_id = self.api().json()["call_id"]
        found = self.api("calls?system=claims&ref=claim:1511", method="get").json()["calls"]
        self.assertEqual([row["call_id"] for row in found], [call_id])
        self.assertEqual(self.api("calls?system=claims&ref=claim:9", method="get").json()["calls"], [])
        self.assertEqual(self.api(f"calls/{call_id}", method="get").json()["status"], "queued")

    def test_recordings_need_their_own_switch(self):
        call = self.answered_call()
        recording = CallRecording(workspace=self.workspace, call=call, recording_sid="RE-a", state="fetched")
        recording.file.save("api.wav", ContentFile(wav_bytes(1)))
        recording.save()
        self.assertEqual(self.api(f"calls/{call.pk}/recording", method="get").status_code, 403)
        ApiKey.objects.filter(pk=self.key.pk).update(can_fetch_recordings=True)
        response = self.api(f"calls/{call.pk}/recording", method="get")
        self.assertEqual(response.status_code, 200)
        b"".join(response.streaming_content)
        self.assertTrue(AuditLog.objects.filter(action="api.recording_fetched").exists())


class TranscriptTests(VoiceBase):
    SPOKEN = [
        {"channel": 1, "start": 2.2, "end": 3.0, "text": " Yes, speaking.", "locale": "en-ZA"},
        {"channel": 0, "start": 0.5, "end": 2.0, "text": " Hello, is that Thabo?", "locale": "en-ZA"},
        {"channel": 0, "start": 4.0, "end": 4.01, "text": "  "},
    ]

    def test_each_side_of_the_line_is_one_speaker_in_spoken_order(self):
        segments, text, locale = speech.shape(self.SPOKEN, agent_channel=0)
        self.assertEqual([s["speaker"] for s in segments], ["agent", "member"])
        self.assertEqual(text, "Agent: Hello, is that Thabo?\nMember: Yes, speaking.")
        self.assertEqual(locale, "en-ZA")

    def test_the_agent_side_is_a_setting(self):
        segments, _, _ = speech.shape(self.SPOKEN, agent_channel=1)
        self.assertEqual([s["speaker"] for s in segments], ["member", "agent"])

    def test_a_call_is_transcribed_and_the_other_system_is_told(self):
        call = self.answered_call()
        recording = CallRecording(workspace=self.workspace, call=call, recording_sid="RE-t", state="fetched")
        recording.file.save("t.wav", ContentFile(wav_bytes(1)))
        recording.save()
        shaped = speech.shape(self.SPOKEN)
        with mock.patch("apps.channels_voice.speech.transcribe", return_value=shaped) as transcribe, \
                mock.patch("apps.channels_voice.hooks.announce") as announce, \
                mock.patch("apps.channels_voice.summary.summarise") as summarise:
            tasks.transcribe_call(str(call.pk))
        transcribe.assert_called_once()
        summarise.assert_not_called()
        transcript = call.transcript
        self.assertEqual(transcript.state, "done")
        self.assertEqual(len(transcript.segments), 2)
        self.assertEqual(announce.call_args.args[1], "transcript.ready")

    def test_the_languages_come_from_the_numbers_settings(self):
        self.assertEqual(speech.languages("en-ZA, af-ZA"), {"en": "en-ZA", "af": "af-ZA"})
        self.assertEqual(speech.languages(""), {"en": "en-ZA"})


class FakeWhisper:
    """Stands in for the speech model: each side of the line says one thing."""

    made = []

    def __init__(self, name, **options):
        if options.get("local_files_only") and getattr(FakeWhisper, "missing", False):
            raise RuntimeError("not on disk")
        self.name, self.options, self.asked = name, options, []
        FakeWhisper.made.append(self)

    def detect_language(self, audio, **options):
        return "zu", 0.5, [("zu", 0.5), ("af", 0.3), ("en", 0.2)]

    def transcribe(self, audio, **options):
        self.asked.append(options)
        said = "Hallo, is dit Thabo?" if audio == "left" else "Ja, dis ek."
        start = 0.5 if audio == "left" else 2.0
        return iter([mock.Mock(start=start, end=start + 1, text=said)]), None


class WhisperTests(VoiceBase):
    def setUp(self):
        super().setUp()
        FakeWhisper.made, FakeWhisper.missing = [], False
        import faster_whisper
        import faster_whisper.audio
        for target, value in (("WhisperModel", FakeWhisper),):
            patcher = mock.patch.object(faster_whisper, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(faster_whisper.audio, "decode_audio", return_value=("left", "right"))
        self.decode = patcher.start()
        self.addCleanup(patcher.stop)

    def test_each_side_is_written_on_this_server_in_a_language_the_number_uses(self):
        segments, text, locale = speech.transcribe(self.channel, mock.sentinel.audio)
        self.decode.assert_called_once_with(mock.sentinel.audio, split_stereo=True)
        self.assertEqual(text, "Agent: Hallo, is dit Thabo?\nMember: Ja, dis ek.")
        self.assertEqual(locale, "af-ZA")
        model = FakeWhisper.made[0]
        self.assertTrue(model.options["local_files_only"])
        self.assertEqual([asked["language"] for asked in model.asked], ["af", "af"])
        self.assertTrue(all(asked["vad_filter"] for asked in model.asked))
        self.outside_requests.assert_not_called()

    def test_one_language_is_not_guessed_at(self):
        self.channel.speech_locales = "en-ZA"
        with mock.patch.object(FakeWhisper, "detect_language") as detect:
            _, _, locale = speech.transcribe(self.channel, mock.sentinel.audio)
        detect.assert_not_called()
        self.assertEqual(locale, "en-ZA")

    def test_a_model_that_is_not_here_yet_is_fetched(self):
        FakeWhisper.missing = True
        speech.transcribe(self.channel, mock.sentinel.audio)
        self.assertNotIn("local_files_only", FakeWhisper.made[0].options)

    def test_a_recording_that_cannot_be_read_says_so(self):
        self.decode.side_effect = ValueError("not audio")
        with self.assertRaises(speech.SpeechError) as caught:
            speech.transcribe(self.channel, mock.sentinel.audio)
        self.assertIn("could not be read", caught.exception.friendly)

    def test_a_model_that_fails_part_way_is_a_failed_transcript_not_a_crash(self):
        call = self.answered_call()
        recording = CallRecording(workspace=self.workspace, call=call, recording_sid="RE-f", state="fetched")
        recording.file.save("f.wav", ContentFile(wav_bytes(1)))
        recording.save()
        with mock.patch.object(FakeWhisper, "transcribe", side_effect=RuntimeError("out of memory")):
            tasks.transcribe_call(str(call.pk))
        self.assertEqual(call.transcript.state, "failed")
        self.assertEqual(call.transcript.error, "The transcript could not be written.")


class OutgoingWebhookTests(VoiceBase):
    def setUp(self):
        super().setUp()
        self.subscription = WebhookSubscription.objects.create(
            workspace=self.workspace, name="Claims", url="https://claims.example.test/hooks/calls", secret="s3cret")

    def test_the_message_is_signed_and_carries_no_personal_details(self):
        sent = {}

        def post(url, data=None, headers=None, timeout=None):
            sent.update(url=url, data=data, headers=headers)
            return mock.Mock(status_code=200)

        with mock.patch("apps.channels_voice.hooks.requests.post", post):
            call, _ = self.place(context={"system": "claims", "ref": "claim:1511"})
            self.dial(call)
            calling.apply_status(call.pk, "in_progress")
            calling.apply_status(call.pk, "completed", duration=5)
        self.assertEqual(sent["url"], self.subscription.url)
        expected = "sha256=" + hmac.new(b"s3cret", sent["data"], hashlib.sha256).hexdigest()
        self.assertEqual(sent["headers"]["X-Cinagi-Signature"], expected)
        payload = json.loads(sent["data"])
        self.assertEqual(payload["event"], "call.completed")
        self.assertEqual(payload["call_id"], str(call.pk))
        self.assertEqual(payload["context"]["ref"], "claim:1511")
        self.assertNotIn("821234567", sent["data"].decode())
        self.assertNotIn("Thabo", sent["data"].decode())

    def test_a_refusal_is_not_retried_and_an_outage_is(self):
        payload = {"event": "call.completed", "call_id": "x"}
        with mock.patch("apps.channels_voice.hooks.requests.post", return_value=mock.Mock(status_code=404)):
            self.assertEqual(hooks.deliver(self.subscription, payload), (False, False))
        with mock.patch("apps.channels_voice.hooks.requests.post", return_value=mock.Mock(status_code=503)):
            self.assertEqual(hooks.deliver(self.subscription, payload), (False, True))
        self.subscription.refresh_from_db()
        self.assertIn("503", self.subscription.last_error)


class SettingsScreenTests(VoiceBase):
    def setUp(self):
        super().setUp()
        self.owner = get_user_model().objects.create_user("owner", "owner@example.com", "pw12345678")
        WorkspaceMembership.objects.create(user=self.owner, workspace=self.workspace, role="owner")

    def test_secrets_are_never_shown_again(self):
        self.client.force_login(self.owner)
        page = self.client.get(f"/voice/numbers/{self.channel.pk}/").content.decode()
        self.assertNotIn("key-secret", page)
        self.assertNotIn("auth-token", page)
        self.assertIn(BASE + "/voice/twilio/voice/", page)

    def check(self, status, body):
        self.client.force_login(self.owner)
        with mock.patch("requests.request") as request:
            request.return_value = mock.Mock(status_code=status, json=lambda: body)
            self.client.post(f"/voice/numbers/{self.channel.pk}/check/")
        self.channel.refresh_from_db()
        return request

    def test_the_check_asks_for_the_number_which_a_standard_key_may_read(self):
        request = self.check(200, {"incoming_phone_numbers": [{"sid": "PN1"}]})
        self.assertTrue(request.call_args.args[1].endswith("/IncomingPhoneNumbers.json"))
        self.assertEqual(request.call_args.kwargs["params"]["PhoneNumber"], "+27870000000")
        self.assertEqual(self.channel.status, VoiceChannel.Status.CONNECTED)

    def test_a_number_on_another_account_is_not_connected(self):
        self.check(200, {"incoming_phone_numbers": []})
        self.assertEqual(self.channel.status, VoiceChannel.Status.ERROR)
        self.assertIn("not a number on that account", self.channel.status_detail)

    def test_a_refused_key_is_not_connected(self):
        self.check(401, {})
        self.assertEqual(self.channel.status, VoiceChannel.Status.ERROR)

    def test_secrets_are_encrypted_in_the_database(self):
        from django.db import connection

        with connection.cursor() as cursor:
            cursor.execute("SELECT api_key_secret, auth_token FROM channels_voice_voicechannel")
            row = cursor.fetchone()
        self.assertNotIn("key-secret", row[0])
        self.assertNotIn("auth-token", row[1])

    def test_an_agent_cannot_open_the_settings(self):
        self.client.force_login(self.agent)
        self.assertEqual(self.client.get(f"/voice/numbers/{self.channel.pk}/").status_code, 403)

    def test_the_call_button_shows_only_to_people_who_may_call(self):
        self.client.force_login(self.agent)
        self.assertContains(self.client.get(f"/contacts/{self.contact.pk}/"), "/voice/call/start/")
        self.membership.can_make_calls = False
        self.membership.save()
        self.assertNotContains(self.client.get(f"/contacts/{self.contact.pk}/"), "/voice/call/start/")


class OfflineTests(VoiceBase):
    def test_an_ended_call_cannot_reach_twilio_from_a_test(self):
        call, _ = self.dial()
        self.twilio_post("dial-done", {"CallSid": "CA-parent", "DialCallStatus": "busy"})
        call.refresh_from_db()
        self.assertEqual(call.status, "busy")
        self.assertIsNone(call.twilio_deleted_at)
        self.assertTrue(self.outside_requests.called)


class SummaryKeyTests(VoiceBase):
    def reply(self):
        return mock.Mock(stop_reason="end_turn", content=[mock.Mock(type="text", text="They agreed to call back.")])

    @override_settings(ANTHROPIC_API_KEY="server-key", ANTHROPIC_MODEL="claude-sonnet-5-5")
    def test_the_servers_key_and_model_are_used_when_the_workspace_has_none(self):
        from apps.channels_voice import summary
        with mock.patch("anthropic.Anthropic") as client:
            client.return_value.beta.messages.create.return_value = self.reply()
            self.assertEqual(summary.summarise(self.channel, "Agent: hello"), "They agreed to call back.")
        self.assertEqual(client.call_args.kwargs["api_key"], "server-key")
        self.assertEqual(client.return_value.beta.messages.create.call_args.kwargs["model"], "claude-sonnet-5-5")

    @override_settings(ANTHROPIC_API_KEY="server-key")
    def test_a_workspaces_own_key_wins(self):
        from apps.channels_voice import summary
        self.channel.summary_api_key = "workspace-key"
        with mock.patch("anthropic.Anthropic") as client:
            client.return_value.beta.messages.create.return_value = self.reply()
            summary.summarise(self.channel, "Agent: hello")
        self.assertEqual(client.call_args.kwargs["api_key"], "workspace-key")

    @override_settings(ANTHROPIC_API_KEY="")
    def test_no_key_anywhere_is_an_error_not_a_request(self):
        from apps.channels_voice import summary
        with self.assertRaises(summary.SummaryError):
            summary.summarise(self.channel, "Agent: hello")
