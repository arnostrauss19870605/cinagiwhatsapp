from django.urls import path

from . import views, webhooks, window

urlpatterns = [
    # Twilio calls these.
    path("twilio/voice/", webhooks.voice, name="twilio_voice"),
    path("twilio/notice/", webhooks.notice, name="twilio_notice"),
    path("twilio/dial-done/", webhooks.dial_done, name="twilio_dial_done"),
    path("twilio/status/", webhooks.status, name="twilio_status"),
    path("twilio/recording/", webhooks.recording, name="twilio_recording"),
    path("twilio/callback/", webhooks.callback, name="twilio_callback"),

    # The call window.
    path("call/start/", views.start, name="start"),
    path("call/w/<uuid:pk>/", window.window, name="window"),
    path("call/w/<uuid:pk>/token/", window.token, name="token"),
    path("call/w/<uuid:pk>/state/", window.state, name="state"),
    path("call/w/<uuid:pk>/note/", window.note, name="note"),
    path("call/w/<uuid:pk>/wrap-up/", window.wrap_up, name="wrap_up"),
    path("call/w/<uuid:pk>/whatsapp/", window.nudge, name="nudge"),
    path("call/w/<uuid:pk>/cancel/", window.cancel, name="cancel"),
    path("call/w/<uuid:pk>/problem/", window.problem, name="problem"),
    path("call/w/<uuid:pk>/again/", window.again, name="again"),
    path("call/<str:ticket>/", window.open_ticket, name="open"),

    # Pages for people signed in here.
    path("live/", views.live, name="live"),
    path("calls/", views.calls, name="calls"),
    path("calls/<uuid:pk>/", views.call_detail, name="call"),
    path("calls/<uuid:pk>/update/", views.call_update, name="call_update"),
    path("calls/<uuid:pk>/hold/", views.call_hold, name="call_hold"),
    path("calls/<uuid:pk>/transcribe/", views.call_transcribe, name="call_transcribe"),
    path("calls/<uuid:pk>/follow-up-done/", views.follow_up_done, name="follow_up_done"),
    path("calls/<uuid:pk>/recording/", views.recording, name="recording"),
    path("numbers/", views.channel_list, name="channels"),
    path("numbers/new/", views.channel_edit, name="channel_new"),
    path("numbers/<int:pk>/", views.channel_edit, name="channel_edit"),
    path("numbers/<int:pk>/check/", views.channel_check, name="channel_check"),
    path("numbers/<int:pk>/sweep/", views.channel_sweep, name="channel_sweep"),
    path("numbers/<int:pk>/webhooks/add/", views.subscription_add, name="subscription_add"),
    path("webhooks/<int:pk>/delete/", views.subscription_delete, name="subscription_delete"),
]
