"""Whether a workspace has a phone number for calls, without asking the database on every page."""

from django.core.cache import cache

SECONDS = 60


def _key(workspace_id):
    return f"voice.enabled.{workspace_id}"


def voice_enabled(workspace):
    if workspace is None:
        return False
    key = _key(workspace.pk)
    enabled = cache.get(key)
    if enabled is None:
        from .models import VoiceChannel

        enabled = VoiceChannel.objects.for_workspace(workspace).filter(is_active=True).exists()
        cache.set(key, enabled, SECONDS)
    return enabled


def forget(workspace_id):
    cache.delete(_key(workspace_id))


def voice_context(request):
    membership = getattr(request, "membership", None)
    workspace = getattr(request, "workspace", None)
    has_number = voice_enabled(workspace) if membership is not None else False
    return {
        "voice_has_number": has_number,
        "voice_can_call": bool(has_number and membership.may_make_calls),
        "voice_sees_calls": bool(has_number and (membership.may_make_calls or membership.can_supervise
                                                 or membership.may_listen_to_calls)),
    }
