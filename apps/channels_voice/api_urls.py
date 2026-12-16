"""The calls API, mounted at /api/voice/v1/."""

from django.urls import path

from . import api

urlpatterns = [
    path("calls", api.calls, name="calls"),
    path("calls/<uuid:call_id>", api.call_detail, name="call"),
    path("calls/<uuid:call_id>/transcript", api.call_transcript, name="transcript"),
    path("calls/<uuid:call_id>/recording", api.call_recording, name="recording"),
]
