"""Bringing a recording home, and only then deleting it at Twilio.

The order is the whole point: download, check, store, read back what was
stored, record it - and delete Twilio's copy last. If any step before the
delete fails, Twilio's copy stays where it is and we try again. A recording
is never lost to save a few minutes.
"""

import hashlib
import logging
import os
import shutil
import subprocess
import tempfile
import uuid
import wave

from django.core.files import File
from django.utils import timezone

from apps.core.audit import audit

from .models import CallRecording
from .transport import VoiceTransportError

logger = logging.getLogger(__name__)

DURATION_TOLERANCE = 2  # seconds between what Twilio reports and what we received
MIN_BYTES = 1024


class RecordingProblem(Exception):
    pass


def file_sha256(handle):
    digest = hashlib.sha256()
    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def wav_seconds(path):
    """Length of a PCM WAV in seconds, or None when the file is not one we can measure."""
    try:
        with wave.open(path, "rb") as wav:
            rate = wav.getframerate()
            return wav.getnframes() / rate if rate else None
    except (wave.Error, EOFError):
        return None


def _ffmpeg():
    return shutil.which("ffmpeg")


def _audio_md5(ffmpeg, path):
    """A fingerprint of the sound itself, whatever the file format around it."""
    result = subprocess.run(
        [ffmpeg, "-v", "error", "-i", path, "-map", "0:a", "-f", "md5", "-"],
        capture_output=True, timeout=240, check=False,
    )
    return result.stdout.decode().strip() if result.returncode == 0 else ""


def compress(wav_path):
    """The WAV as FLAC, or None when it cannot be proved identical.

    FLAC is lossless, so the sound decoded from it must match the original
    exactly. If the tool is missing or the proof fails we keep the WAV:
    bigger, but certainly right.
    """
    ffmpeg = _ffmpeg()
    if not ffmpeg:
        return None
    flac_path = wav_path[:-4] + ".flac"
    try:
        made = subprocess.run(
            [ffmpeg, "-v", "error", "-y", "-i", wav_path, "-c:a", "flac", flac_path],
            capture_output=True, timeout=240, check=False,
        )
        if made.returncode != 0 or not os.path.exists(flac_path):
            return None
        original, packed = _audio_md5(ffmpeg, wav_path), _audio_md5(ffmpeg, flac_path)
        if not original or original != packed:
            logger.warning("flac did not match its wav; keeping the wav")
            os.remove(flac_path)
            return None
        return flac_path
    except (OSError, subprocess.SubprocessError):
        logger.warning("ffmpeg failed; keeping the wav", exc_info=True)
        return None


def fetch_and_store(recording):
    """Returns True when the recording is safely here and gone from Twilio."""
    if recording.state == CallRecording.State.PURGED:
        return True
    client = recording.call.channel.client()
    if recording.state != CallRecording.State.FETCHED:
        try:
            _bring_home(recording, client)
        except (RecordingProblem, VoiceTransportError, OSError) as exc:
            recording.state = CallRecording.State.FAILED
            recording.attempts += 1
            recording.error = str(exc)[:255]
            recording.save(update_fields=["state", "attempts", "error", "updated_at"])
            logger.warning("recording %s not fetched (attempt %s): %s", recording.recording_sid,
                           recording.attempts, exc)
            return False
    return delete_at_twilio(recording, client)


def _bring_home(recording, client):
    workdir = tempfile.mkdtemp(prefix="callrec_")
    try:
        wav_path = os.path.join(workdir, "recording.wav")
        with open(wav_path, "wb") as handle:
            content_type, size = client.download_recording(recording.recording_sid, handle)

        if size < MIN_BYTES:
            raise RecordingProblem(f"only {size} bytes arrived")
        if content_type and not content_type.lower().startswith("audio/"):
            raise RecordingProblem(f"Twilio sent '{content_type}', not audio")
        seconds = wav_seconds(wav_path)
        expected = recording.duration_seconds
        if seconds is not None and expected and abs(seconds - expected) > DURATION_TOLERANCE:
            raise RecordingProblem(f"{seconds:.0f}s arrived but Twilio reported {expected}s")

        with open(wav_path, "rb") as handle:
            source_sha = file_sha256(handle)
        store_path = compress(wav_path) or wav_path
        extension = os.path.splitext(store_path)[1]
        with open(store_path, "rb") as handle:
            local_sha = file_sha256(handle)
            handle.seek(0)
            recording.file.save(f"{uuid.uuid4().hex}{extension}", File(handle), save=False)

        # Read back what storage actually holds: a full disk or a bad mount
        # must be found now, while Twilio still has its copy.
        with recording.file.open("rb") as stored:
            stored_sha = file_sha256(stored)
        if stored_sha != local_sha:
            recording.file.delete(save=False)
            raise RecordingProblem("the stored file does not match what was downloaded")

        recording.size_bytes = recording.file.size
        recording.source_sha256 = source_sha
        recording.sha256 = stored_sha
        if seconds is not None and not recording.duration_seconds:
            recording.duration_seconds = int(round(seconds))
        recording.fetched_at = recording.last_verified_at = timezone.now()
        recording.state = CallRecording.State.FETCHED
        recording.error = ""
        recording.save()
        audit("call.recording_fetched", workspace=recording.workspace, target=recording.call,
              recording=recording.recording_sid, bytes=recording.size_bytes, sha256=stored_sha)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def delete_at_twilio(recording, client=None):
    if recording.deleted_at_twilio is not None:
        return True
    if recording.state != CallRecording.State.FETCHED or not recording.sha256:
        return False
    client = client or recording.call.channel.client()
    try:
        client.delete_recording(recording.recording_sid)
    except VoiceTransportError as exc:
        logger.warning("recording %s stored here but not yet deleted at Twilio: %s",
                       recording.recording_sid, exc)
        return False
    recording.deleted_at_twilio = timezone.now()
    recording.save(update_fields=["deleted_at_twilio", "updated_at"])
    audit("call.recording_deleted_at_twilio", workspace=recording.workspace, target=recording.call,
          recording=recording.recording_sid)
    return True


def verify(recording):
    """Re-read a stored recording against its checksum. Returns True when it is intact."""
    if recording.state != CallRecording.State.FETCHED or not recording.file:
        return True
    try:
        with recording.file.open("rb") as stored:
            intact = file_sha256(stored) == recording.sha256
    except OSError:
        intact = False
    if intact:
        recording.last_verified_at = timezone.now()
        recording.save(update_fields=["last_verified_at", "updated_at"])
    return intact
