from .twilio_voice import TwilioVoice, VoiceTransportError


def get_voice_client(channel):
    """The transport for a VoiceChannel. Twilio is the only one today."""
    return TwilioVoice(channel)


__all__ = ["TwilioVoice", "VoiceTransportError", "get_voice_client"]
