"""Turning a recording into a two-sided transcript, on this server.

The recording has the agent on one channel and the member on the other, so
who said what comes from the channel, not from guessing at voices. Each side
is put through an open speech model (Whisper) that runs here: the recording
is never sent anywhere to be transcribed.
"""

import logging

from django.conf import settings

logger = logging.getLogger(__name__)


class SpeechError(Exception):
    def __init__(self, message, friendly=None):
        super().__init__(message)
        self.friendly = friendly or "The transcript could not be written."


def transcribe(channel, audio_file):
    """Returns (segments, text, locale). `audio_file` is an open binary file."""
    try:
        from faster_whisper import WhisperModel
        from faster_whisper.audio import decode_audio
    except ImportError as exc:
        raise SpeechError("faster-whisper is not installed",
                          "Transcription is not installed on this server.") from exc
    try:
        sides = decode_audio(audio_file, split_stereo=True)
    except Exception as exc:
        raise SpeechError(f"could not decode the recording: {exc.__class__.__name__}",
                          "The recording could not be read, so no transcript was written.") from exc
    model = _load(WhisperModel)
    locales = languages(channel.speech_locales)
    spoken = []
    try:
        for side, audio in enumerate(sides):
            if not len(audio):
                continue
            language = _language(model, audio, list(locales))
            # Each side is silent while the other speaks. The voice filter skips those stretches, and
            # not carrying text forward stops the model repeating itself across them.
            heard, _ = model.transcribe(audio, language=language, vad_filter=True,
                                        condition_on_previous_text=False)
            for segment in heard:
                spoken.append({"channel": side, "start": segment.start, "end": segment.end,
                               "text": segment.text, "locale": locales[language]})
    except SpeechError:
        raise
    except Exception as exc:
        raise SpeechError(f"transcription failed: {exc.__class__.__name__}: {exc}") from exc
    return shape(spoken, channel.agent_channel)


def _load(model_class):
    options = {"device": "cpu", "compute_type": "int8", "cpu_threads": settings.WHISPER_THREADS,
               "download_root": settings.WHISPER_MODEL_DIR or None}
    try:
        # The image carries the model, so the usual case needs no internet at all.
        return model_class(settings.WHISPER_MODEL, local_files_only=True, **options)
    except Exception:
        logger.info("speech model %s is not on this server yet; fetching it", settings.WHISPER_MODEL)
    try:
        return model_class(settings.WHISPER_MODEL, **options)
    except Exception as exc:
        raise SpeechError(f"could not load the speech model: {exc.__class__.__name__}: {exc}",
                          "The speech model could not be loaded on this server.") from exc


def languages(speech_locales):
    """{"en": "en-ZA", "af": "af-ZA"} from "en-ZA,af-ZA": the model works in languages, we report locales."""
    found = {}
    for code in (speech_locales or "").split(","):
        code = code.strip()
        if code:
            found.setdefault(code.split("-")[0].lower(), code)
    return found or {"en": "en-ZA"}


def _language(model, audio, allowed):
    """The likeliest of the languages this number is set up for. The model is never left to pick
    from every language it knows: on a short or noisy call it picks strange ones."""
    if len(allowed) == 1:
        return allowed[0]
    try:
        _, _, scores = model.detect_language(audio, vad_filter=True)
    except Exception:
        logger.warning("language detection failed; using %s", allowed[0], exc_info=True)
        return allowed[0]
    scores = dict(scores or [])
    return max(allowed, key=lambda code: scores.get(code, 0.0))


def shape(spoken, agent_channel=0):
    """What was heard on each side as our segments, in the order it was spoken."""
    segments, found = [], []
    for phrase in spoken or []:
        text = str(phrase.get("text") or "").strip()
        if not text:
            continue
        speaker = "agent" if int(phrase.get("channel") or 0) == int(agent_channel) else "member"
        segments.append({"speaker": speaker, "start": round(float(phrase.get("start") or 0), 2),
                         "end": round(float(phrase.get("end") or 0), 2), "text": text})
        if phrase.get("locale"):
            found.append(phrase["locale"])
    segments.sort(key=lambda s: s["start"])
    text = "\n".join(f"{'Agent' if s['speaker'] == 'agent' else 'Member'}: {s['text']}" for s in segments)
    locale = max(set(found), key=found.count) if found else ""
    return segments, text, locale
