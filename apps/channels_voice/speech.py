"""Turning a recording into a two-sided transcript with Azure AI Speech.

The recording has the agent on one channel and the member on the other, so
who said what comes from the channel, not from guessing at voices. Azure's
fast transcription answers in one request and is asked for nothing else.
"""

import json
import logging

import requests

logger = logging.getLogger(__name__)

API_VERSION = "2024-11-15"
TIMEOUT = 280


class SpeechError(Exception):
    def __init__(self, message, friendly=None):
        super().__init__(message)
        self.friendly = friendly or "The transcript could not be written."


def transcribe(channel, audio_file, filename, mime):
    """Returns (segments, text, locale). `audio_file` is an open binary file."""
    if not channel.speech_key or not channel.speech_region:
        raise SpeechError("no speech key", "Transcription is not set up yet: the speech key is missing.")
    locales = [code.strip() for code in (channel.speech_locales or "en-ZA").split(",") if code.strip()]
    url = (f"https://{channel.speech_region}.api.cognitive.microsoft.com"
           f"/speechtotext/transcriptions:transcribe?api-version={API_VERSION}")
    definition = {"locales": locales, "channels": [0, 1], "profanityFilterMode": "None"}
    try:
        response = requests.post(
            url,
            headers={"Ocp-Apim-Subscription-Key": channel.speech_key},
            files={"audio": (filename, audio_file, mime),
                   "definition": (None, json.dumps(definition), "application/json")},
            timeout=TIMEOUT,
        )
    except requests.RequestException as exc:
        raise SpeechError(f"azure unreachable: {exc.__class__.__name__}",
                          f"We could not reach Azure Speech in \"{channel.speech_region}\". "
                          "Check the region under Call settings.") from exc
    if response.status_code in (401, 403):
        raise SpeechError("azure refused the key", "Azure did not accept the speech key or region.")
    if response.status_code == 404:
        # Not every Azure region offers fast transcription, and that is the likeliest reason for a 404 here.
        raise SpeechError("azure answered 404",
                          f"Azure Speech in \"{channel.speech_region}\" does not seem to offer this kind of transcript. "
                          "Use a Speech resource in a region that does, such as uksouth or westeurope.")
    if response.status_code >= 400:
        raise SpeechError(f"azure answered {response.status_code}: {response.text[:300]}",
                          f"Azure Speech refused the recording ({response.status_code}){_reason(response)}")
    try:
        data = response.json()
    except ValueError as exc:
        raise SpeechError("azure answer was not JSON") from exc
    return shape(data, channel.agent_channel)


def _reason(response):
    try:
        message = (response.json().get("error") or {}).get("message") or response.json().get("message") or ""
    except (ValueError, AttributeError):
        message = ""
    message = str(message).strip()
    return f": {message[:150]}" if message else "."


def shape(data, agent_channel=0):
    """Azure's phrases as our segments, in the order they were spoken."""
    segments, found = [], []
    for phrase in data.get("phrases") or []:
        text = str(phrase.get("text") or "").strip()
        if not text:
            continue
        start = (phrase.get("offsetMilliseconds") or 0) / 1000
        end = start + (phrase.get("durationMilliseconds") or 0) / 1000
        speaker = "agent" if int(phrase.get("channel") or 0) == int(agent_channel) else "member"
        segments.append({"speaker": speaker, "start": round(start, 2), "end": round(end, 2), "text": text})
        if phrase.get("locale"):
            found.append(phrase["locale"])
    segments.sort(key=lambda s: s["start"])
    text = "\n".join(f"{'Agent' if s['speaker'] == 'agent' else 'Member'}: {s['text']}" for s in segments)
    locale = max(set(found), key=found.count) if found else ""
    return segments, text, locale
