"""Render every page against a throwaway database.

    DB_ENGINE=sqlite CHANNELS_IN_MEMORY=True python scripts/smoke.py

Nothing touches the real database and no message can leave the building.
"""

import django, os
os.environ.setdefault("DJANGO_SETTINGS_MODULE","config.settings")
django.setup()
from django.test.utils import setup_test_environment, teardown_test_environment
from django.test.runner import DiscoverRunner
setup_test_environment()
runner = DiscoverRunner(verbosity=0)
old = runner.setup_databases()

from django.test import Client
from django.contrib.auth import get_user_model
from apps.workspaces.models import Workspace, WorkspaceMembership, BusinessHours
from apps.channels_wa.models import WhatsAppChannel
from apps.contacts.models import Contact
from apps.inbox.models import Conversation, Message
from apps.library.models import QuickSnippet, MessageTemplate
from django.utils import timezone
import datetime as dt

U = get_user_model()
u = U.objects.create_user("arno","arno@example.com","pw12345678", is_staff=True)
ws = Workspace.objects.create(name="Cinagi Support", description="Main line")
WorkspaceMembership.objects.create(user=u, workspace=ws, role="owner")
for d in range(7): BusinessHours.objects.create(workspace=ws, weekday=d, is_closed=d>=5)
ch = WhatsAppChannel.objects.create(workspace=ws, display_name="Claims", phone_number="+27110000000",
                                    phone_number_id="123", waba_id="456", access_token="EAAtok", app_secret="sec",
                                    status="connected")
c = Contact.objects.create(workspace=ws, wa_id="27820000001", profile_name="Thandi")
conv = Conversation.objects.create(workspace=ws, channel=ch, contact=c,
    last_inbound_at=timezone.now(), window_expires_at=timezone.now()+dt.timedelta(hours=24))
Message.objects.create(workspace=ws, conversation=conv, direction="in", body="Hi, I need help with a claim")
Message.objects.create(workspace=ws, conversation=conv, direction="out", actor="agent", author=u, body="Sure, happy to help", wa_status="read")
QuickSnippet.objects.create(workspace=ws, title="Office hours", shortcut="hours", body="We are open 08:00-17:00.")
MessageTemplate.objects.create(workspace=ws, channel=ch, name="claim_update", language="en_US", status="APPROVED",
    components=[{"type":"BODY","text":"Hi {{1}}, your claim {{2}} was received."}])

# closed-window conversation
c2 = Contact.objects.create(workspace=ws, wa_id="27820000002", profile_name="Sipho")
conv2 = Conversation.objects.create(workspace=ws, channel=ch, contact=c2,
    last_inbound_at=timezone.now()-dt.timedelta(hours=30), window_expires_at=timezone.now()-dt.timedelta(hours=6))
Message.objects.create(workspace=ws, conversation=conv2, direction="in", body="Old question")

# phone calls: a number, an answered call with a recording and transcript, and a missed one
from apps.channels_voice.models import VoiceChannel, Call, CallRecording, CallTranscript
from apps.channels_voice import timeline
from django.core.files.base import ContentFile
import tempfile
from django.conf import settings
settings.MEDIA_ROOT = tempfile.mkdtemp(prefix='smoke-media-')  # recordings never land in the real media folder
WorkspaceMembership.objects.filter(user=u, workspace=ws).update(can_make_calls=True, can_listen_to_calls=True)
vc = VoiceChannel.objects.create(workspace=ws, display_name="Claims line", phone_number="+27870000000",
    twilio_account_sid="AC"+"0"*32, api_key_sid="SK"+"0"*32, api_key_secret="s", auth_token="t",
    twiml_app_sid="AP"+"0"*32, speech_key="k", speech_region="southafricanorth")
now = timezone.now()
call1 = Call.objects.create(workspace=ws, channel=vc, contact=c, conversation=conv, agent=u, contact_name="Thandi",
    to_number="+27820000001", from_number=vc.phone_number, status="completed", answered_at=now, ended_at=now,
    duration_seconds=95, note="Confirmed the claim number.", context={"label": "CG8073", "url": "https://example.com/c/1"},
    delete_after=now+dt.timedelta(days=1826))
rec = CallRecording(workspace=ws, call=call1, recording_sid="RE1", state="fetched", duration_seconds=95, fetched_at=now)
rec.file.save("smoke.wav", ContentFile(b"RIFF"+b"0"*64)); rec.save()
CallTranscript.objects.create(workspace=ws, call=call1, state="done", summary="Thandi confirmed her claim.",
    segments=[{"speaker":"agent","start":0.5,"end":2.0,"text":"Hello, is that Thandi?"},
              {"speaker":"member","start":2.2,"end":3.0,"text":"Yes, speaking."}], text="Hello, is that Thandi? Yes, speaking.")
call2 = Call.objects.create(workspace=ws, channel=vc, contact=c2, conversation=conv2, agent=u, contact_name="Sipho",
    to_number="+27820000002", from_number=vc.phone_number, status="no_answer", ended_at=now,
    follow_up_at=now-dt.timedelta(minutes=5))
timeline.post_call(call1); timeline.post_call(call2)
call3 = Call.objects.create(workspace=ws, channel=vc, contact=c, conversation=conv, agent=u, contact_name="Thandi",
    to_number="+27820000001", from_number=vc.phone_number)

cl = Client(); cl.force_login(u)
pages = [
 ("phone calls","/voice/calls/"),("phone calls search","/voice/calls/?q=thandi&days=30&result=answered"),
 ("answered call",f"/voice/calls/{call1.pk}/"),("missed call",f"/voice/calls/{call2.pk}/"),
 ("call window",f"/voice/call/w/{call3.pk}/"),("call window ended",f"/voice/call/w/{call2.pk}/"),
 ("call state",f"/voice/call/w/{call3.pk}/state/"),("live strip","/voice/live/"),
 ("recording",f"/voice/calls/{call1.pk}/recording/"),
 ("call numbers","/voice/numbers/"),("new call number","/voice/numbers/new/"),("edit call number",f"/voice/numbers/{vc.pk}/"),
 ("expired call link","/voice/call/not-a-real-ticket/"),
 ("contact with calls",f"/contacts/{c.pk}/"),
 ("dashboard","/"),("inbox","/inbox/"),("conversation",f"/inbox/{conv.pk}/"),
 ("closed-window conversation",f"/inbox/{conv2.pk}/"),
 ("thread fragment",f"/inbox/{conv.pk}/thread/"),("list fragment","/inbox/?fragment=list&view=open"),
 ("snippet search","/inbox/snippets/?q=hours"),
 ("numbers","/wa/numbers/"),("connect","/wa/numbers/connect/"),("verify",f"/wa/numbers/{ch.pk}/check/"),
 ("edit channel",f"/wa/numbers/{ch.pk}/edit/"),
 ("templates","/library/templates/"),("snippets","/library/replies/"),("new snippet","/library/replies/new/"),
 ("hours","/workspaces/hours/"),("team","/workspaces/team/"),("settings","/workspaces/settings/"),
 ("workspace list","/workspaces/"),("new workspace","/workspaces/new/"),
 ("my availability","/agents/me/"),("team availability","/agents/availability/"),
 ("send template form",f"/inbox/{conv2.pk}/send-template/?template_id={MessageTemplate.objects.first().pk}"),
 ("analytics","/analytics/"),("analytics 7 days","/analytics/?days=7"),
 ("new template","/library/templates/new/"),
 ("audiences","/contacts/audiences/"),("audience import","/contacts/audiences/import/"),
 ("workflows","/workflows/"),("workflow webhooks","/workflows/webhooks/"),("workflow files","/workflows/files/"),("api keys","/integrations/api-keys/"),
 ("questions","/questions/"),("new question","/questions/new/"),("prize draw","/questions/prize-draw/"),
 ("users","/accounts/users/"),("new user","/accounts/users/new/"),(f"edit user","/accounts/users/1/"),
 ("healthz","/healthz"),
]
fails=0
for name,url in pages:
    r = cl.get(url, HTTP_HOST="testserver")
    ok = r.status_code in (200,204) or (name == 'expired call link' and r.status_code in (404,410)) or (name == 'call numbers' and r.status_code == 302)
    if not ok: fails+=1
    print(f"{'OK ' if ok else 'FAIL'} {r.status_code} {name:28s} {url}")
print("FAILURES:", fails)
runner.teardown_databases(old); teardown_test_environment()
