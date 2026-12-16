from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path

from apps.core.views import healthz

urlpatterns = [
    path("admin/", admin.site.urls),
    path("healthz", healthz, name="healthz"),
    path("", include(("apps.core.urls", "core"), namespace="core")),
    path("accounts/", include(("apps.accounts.urls", "accounts"), namespace="accounts")),
    path(
        "workspaces/",
        include(("apps.workspaces.urls", "workspaces"), namespace="workspaces"),
    ),
    path("contacts/", include(("apps.contacts.urls", "contacts"), namespace="contacts")),
    path("inbox/", include(("apps.inbox.urls", "inbox"), namespace="inbox")),
    path("library/", include(("apps.library.urls", "library"), namespace="library")),
    path("agents/", include(("apps.agents.urls", "agents"), namespace="agents")),
    path("wa/", include(("apps.channels_wa.urls", "channels_wa"), namespace="channels_wa")),
    path("e/", include(("apps.events.urls", "events"), namespace="events")),
    path("analytics/", include(("apps.reporting.urls", "reporting"), namespace="reporting")),
    path("questions/", include(("apps.questions.urls", "questions"), namespace="questions")),
    path("workflows/", include(("apps.workflows.urls", "workflows"), namespace="workflows")),
    path("integrations/", include(("apps.integrations.urls", "integrations"), namespace="integrations")),
    path("api/v2/", include(("apps.integrations.api_urls", "api"), namespace="api")),
    path("voice/", include(("apps.channels_voice.urls", "voice"), namespace="voice")),
    path("api/voice/v1/", include(("apps.channels_voice.api_urls", "voice_api"), namespace="voice_api")),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
