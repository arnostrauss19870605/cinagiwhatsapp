# Voice calls (softphone): spec

Status: built on branch `feat/voice`, 15 December 2026, and covered by `tests/test_voice.py`. Not yet tried
against a real Twilio account: the credentials and the decisions in section 17 are still to come.

Decided (Arno, 15 Dec): **we do not accept incoming calls**; **calls and recordings are deleted from
Twilio as soon as possible**; **everything is kept here for 5 years**.

## 1. Why

Staff phone members from their own phones today, so a call leaves no trace: no record, no recording,
no transcript. CG8073 (14 Dec) shows what a call while the member is still online achieves — paid 43
minutes after the member's portal visit started — and the team incentive needs proof that the call
happened.

This adds **voice calls to this platform**, beside WhatsApp, so every conversation with a member —
chat or call — sits in one place and any Cinagi system can use it. The claims portal is the first
user: a "Call member" button on a claim places the call here, and the transcript comes back to the
claim.

## 2. Scope

**Phase 1 (this spec)**
- Outbound calls from the browser (no desk phone, no app), placed from this platform's inbox or from
  another system through the API.
- A softphone that staff can use without training (§7).
- Every call recorded, with a recording notice played to the member first.
- Recording copied here, checked, then deleted from Twilio together with Twilio's call log (§13).
- Recording, transcript and call record kept here for 5 years (§14).
- Transcribed (two speakers), optionally summarised.
- Calls on the contact's timeline next to their WhatsApp messages, and a "Calls" list for supervisors.
- A helpful path when the member does not answer, and a polite answer when they phone back (§8).
- API for other systems: place a call tied to their own record, read the result, and get told when a
  transcript is ready.

**Later, if wanted**
- Live transcription during the call.
- Pausing the recording while a member reads out bank details.
- Calls inside WhatsApp (Meta's calling API) instead of the phone network. Worth a look once this has
  run for a while: the member sees the business name and pays nothing, but Meta gives no recording, so
  it is a bigger build.

**Never**: incoming calls to agents, call queues, IVR menus, voicemail boxes.
**Not planned**: calls to numbers outside South Africa, hold, transfer, conference.

## 3. Twilio account (as checked 15 Dec 2026)

| Item | State |
|---|---|
| Account | "Cinagi", pay-as-you-go, US1 region |
| Number | +27600180545 "Cinagi Softphone", SA mobile, voice + SMS; no webhooks; not in any messaging service |
| Geo permissions | South Africa only |
| Media protection | HTTP Basic auth on (recordings are not public) |
| Auto-recharge | **Off — to be set before go-live** |
| AI/ML addendum | Not accepted (Twilio transcription is not used) |
| Voice Insights advanced features | Leave off (it is another copy of call data at Twilio) |

Still to create when building: a Standard **API key** and a **TwiML app** (§11).

## 4. Where it lives

A new app, **`apps/channels_voice/`**, mirroring `apps/channels_wa/`. The house rules apply as they
are:

| House rule | How voice follows it |
|---|---|
| 1. Workspace scoping | `VoiceChannel`, `Call` etc. are `WorkspaceScopedModel`s. A voice number belongs to one workspace. |
| 2. One transport class | `apps/channels_voice/transport/twilio_voice.py` is the only code that talks to `api.twilio.com`. |
| 3. Comms guard in the transport | `OUTBOUND_COMMS_MODE` is checked when a call is placed: `suppress` refuses, test mode allows only the allow-listed numbers. |
| 4. Webhooks answer 200 at once | Verify `X-Twilio-Signature`, record the event id (`ProcessedVoiceEvent`, unique on CallSid/RecordingSid + event), enqueue, return. TwiML requests are the exception: they must answer with TwiML, so they do only a database lookup. |
| 5. Credentials in the database, encrypted | Twilio SIDs/secrets and the summary key are `EncryptedTextField`s on `VoiceChannel`, not settings. Transcription has no credentials: it runs on this server. |
| 6. Realtime sends signals | Call state changes broadcast `{"event": "call.updated", "call_id": ...}`; the browser refetches the fragment. |
| 7. Status only moves forward | `Call.advance_status` refuses to move `completed` back to `ringing`. |
| 8. Plain language | "No answer", not "no-answer"; copy in `UiCopy` (§7.5). |
| 9. Audit | Every call placed, recording fetched, recording deleted at Twilio, recording played or downloaded, transcript read, purge at 5 years. |

### Changes outside the new app

These exist in the codebase today and each one would quietly break a promise in this spec if missed:

| Where | Today | Needed |
|---|---|---|
| `nginx/nginx.conf` | Only `/media/conversations/` is refused; everything else under `/media/` is **served to anyone with the link** | Recordings stored under `media/calls/…` and `location ^~ /media/calls/ { return 404; }` added. Audio is served only by an authenticated, audited Django view (with byte-range support, so the player can skip around). |
| `docker-compose.prod.yml` | Workers listen on `webhooks` and `default,outbound,ai` | Add the `voice` queue to the second worker and to `CELERY_TASK_ROUTES`. Voice tasks do not live under `apps.ai.*`, so the transcription task needs its own route to `ai`. |
| `Dockerfile` | No audio tools | `ffmpeg` (compressing recordings for storage, §14). |
| `docs/DEPLOY.md` §7 | Nightly database dump kept 30 days on the same machine; **uploaded files are not backed up at all** | Recordings backed up off the server (§14). Without this "kept for 5 years" depends on one disk. |
| `WorkspaceMembership` | Per-person rights `can_send_bulk`, `can_edit_hours` | Add `can_make_calls` and `can_listen_to_calls`. |
| `integrations.ApiKey` | Name, hash, revoked | Add `can_place_calls`, `can_fetch_recordings`, `allowed_origins`. |

## 5. Data model

```
VoiceChannel (workspace)          one Twilio number
  phone_number, display_name
  twilio_account_sid, api_key_sid, api_key_secret*, auth_token*, twiml_app_sid   (* encrypted)
  recording_notice_audio (file) / recording_notice_text (spoken if no file)
  callback_message_audio / callback_message_text      what a member hears if they phone the number
  record_calls = True, transcribe_calls = True, summarise_calls = False
  retention_years = 5
  twilio_checked_at, twilio_leftovers     last "is Twilio empty?" check (§13)

Call (workspace)
  channel → VoiceChannel, contact → Contact (matched/created by number; SET_NULL), conversation → Conversation (nullable)
  agent → User
  to_number, from_number
  status (queued, ringing, in_progress, completed, no_answer, busy, failed, cancelled)
  outcome (agent's choice, §7.4), note (text), follow_up_at (nullable)
  call_sid (unique), child_call_sid
  queued_at, answered_at, ended_at, duration_seconds, cost (nullable)
  ticket_hash, ticket_expires_at          one-time ticket that authorises the browser leg
  context (JSON: {"system": "claims", "ref": "claim:1511", "label": "CG8073", "url": "..."})
  api_key → ApiKey (nullable: which system asked for the call)
  twilio_deleted_at                       when both call legs were deleted at Twilio
  delete_after (date = ended_at + retention), on_hold (bool: never purge while set), purged_at

CallRecording (workspace)
  call, recording_sid (unique), channels (2), duration_seconds
  file (media/calls/<workspace>/<yyyy>/<mm>/<uuid>.flac), size_bytes
  source_sha256 (the file as Twilio gave it), sha256 (the file as stored)
  fetched_at, deleted_at_twilio, last_verified_at
  state (pending, fetched, failed, purged)

CallTranscript (workspace)
  call, provider ("whisper"), locale, state (pending, done, failed)
  segments (JSON: [{"speaker": "agent"|"member", "start": s, "end": s, "text": ...}])
  text, summary (nullable), error, completed_at

CallbackAttempt (workspace)       a member phoned the number; we did not take the call (§8)
  channel, contact (nullable), from_number, at

ProcessedVoiceEvent               idempotency for webhooks
WebhookSubscription (workspace)   where to tell other systems about calls (url, secret*, events)
```

A `Call` appears on the contact's inbox timeline as a call card (who, when, length, outcome, note,
play recording, transcript). A `CallbackAttempt` appears as a one-line note: "Tried to phone us back
at 14:02."

## 6. How a call works

```
Agent's browser        Claims portal            This platform               Twilio            Member
     |  "Call member"        |                         |                       |                 |
     |---------------------->| POST /api/voice/v1/calls (Bearer key)          |                 |
     |                       |------------------------>| Call(queued) + ticket |                 |
     |                       |<------------------------| {call_id, call_url}   |                 |
     |<-- call window opens at call_url ---------------|                       |                 |
     |-- agent presses Call ------------------------->| Twilio access token   |                 |
     |-- device.connect({ticket}) ------------------------------------------->|                 |
     |                       |                         |<-- POST /voice/twilio/voice/ (signed)    |
     |                       |                         |-- TwiML: <Dial answerOnBridge record=dual><Number url=notice>
     |                       |                         |                       |--- rings ------>|
     |<-- agent hears the real ringing ---------------------------------------|                 |
     |                       |                         |                       | notice played   |
     |<=========================== call audio ===============================>|<===============>|
     |                       |                         |<-- status + recording callbacks         |
     |                       |                         | fetch + check recording, delete at Twilio, transcribe
     |                       |<-- webhook call.completed / transcript.ready (HMAC) |              |
```

Rules that keep it safe:
- **The number dialled always comes from the `Call` row**, found by the ticket. Nothing the browser
  sends can choose the number (toll-fraud guard).
- The ticket is random, stored as a hash, single-use, valid for 2 minutes, bound to one agent. Its
  first use swaps it for a cookie tied to that one call, so refreshing the call window does not lose
  the call screen.
- The Twilio access token has no incoming grant; the browser never registers to receive calls. It
  lasts as long as the longest call the number allows (ring time + `max_call_minutes` + 5 minutes):
  a token that runs out mid-call cuts the browser's line to Twilio and the call with it.
- One live call per agent at a time. A daily cap per agent (default 80 calls) and Twilio usage alerts
  catch runaway use.
- South African numbers only; premium-rate numbers (090…) refused.
- The member hears the recording notice before the call connects (`<Number url=...>` plays it to the
  member's leg). The notice is a short recorded clip (5 seconds or less) uploaded on the
  `VoiceChannel` screen; a spoken text version is the fallback.
- The call rings for 30 seconds, then ends as "No answer". A call is cut at 60 minutes so a line left
  open cannot run all night.

`answerOnBridge` matters for the agent: without it the browser shows "connected" the moment Twilio
picks up, and the agent hears silence instead of ringing.

## 7. The softphone

The aim: a staff member who has never used it places a call, knows at every moment what is happening,
and is never left with a silent screen and no explanation.

### 7.1 A call window, not a panel in the page

The call lives in **its own small window** (about 360 × 600), opened by the Call button.

- This is a multi-page app. A softphone inside the page dies on the next click, and so does the call.
  In its own window the agent can keep working — read the claim, open another chat, look something up
  — while talking.
- The button is a real `<form target="cinagi-call">`, so it works without JavaScript tricks, is never
  caught by a pop-up blocker, and a second click brings the same window forward instead of opening
  another.
- The microphone permission is asked once for `wa.cinagi.co.za` and remembered, whichever system
  opened the window.
- The page the agent came from shows a slim strip while the call is live: "On a call with Thandi M. ·
  02:13 · Show call". It follows the call through the usual realtime signal (rule 6).
- Closing the window during a call asks first: "You are on a call. Closing this window ends it."

### 7.2 Before the call

The window opens on a confirm screen, not a dialling call:

```
  Thandi Mokoena                      CG8073 ↗
  082 *** 4567
  ● This call will be recorded

  [ Let them know first ]   [  Call  ]
  Microphone: Headset (Jabra) ▾   ▮▮▮▯▯
```

- **Call** is the default button (Enter). Nothing is dialled until it is pressed, which prevents
  misdials and gives the browser the click it needs before it will play sound.
- **Sound check, once per browser**: the first time, a short guided check — allow the microphone,
  speak and watch the level bar move, play a test sound, pick the headset. It is offered again
  whenever something goes wrong.
- The Call button is disabled, with the reason beside it, when the call cannot work: microphone
  blocked, no microphone found, no internet, agent already on a call.
- **Gentle warnings, never blocks**: outside the workspace's working hours or on a holiday ("It is
  19:40, outside working hours. Call anyway?"); the contact has opted out or is blocked; the same
  number was called in the last 10 minutes.
- **Let them know first** sends a WhatsApp message — "Hi Thandi, Michelle from Cinagi will phone you
  in a minute from 060 018 0545" — as a saved reply while the chat is open, or as an approved
  template once it has been quiet for more than 24 hours. People answer numbers they expect.

Where calls start: a phone button in the conversation header and on the contact page, "Call again" on
a call card, "Dial a number" in the inbox for someone who is not a contact yet (the number goes to
the server, which checks it and creates the `Call`; the toll-fraud rule in §6 still holds), and the
API.

### 7.3 During the call

```
  Thandi Mokoena
  Connected · 02:13            ● Recording

  [ Mute ]  [ Keypad ]  [ Hang up ]

  Notes
  ┌────────────────────────────────┐
  │ Will send the invoice tonight  │
  └────────────────────────────────┘
```

- One state line, always in words: Calling… → Ringing… → Answered, playing the recording notice… →
  Connected (with a timer) → ended, with the reason.
- **Mute** shows clearly that it is on ("You are muted" across the window). **Keypad** sends tones
  for a switchboard menu. **Hang up** is large, red, and mouse-only so a stray key cannot end a call.
  M toggles mute.
- **Notes** can be typed while talking; they save as they are typed and become the call's note.
- Microphone and speaker can be switched mid-call. The level bar keeps showing that the microphone
  is picking the agent up.
- Problems are named as they happen, using the Twilio SDK's own quality warnings: "Your internet
  connection is weak — the member may not hear you clearly", "We cannot hear your microphone — check
  it is not muted on the headset", "Reconnecting…".
- State changes are announced to screen readers; every control has a text label, not only an icon.

### 7.4 After the call

The window stays open on a wrap-up screen. Nothing on it is compulsory; closing the window is enough.

- **What happened?** one tap: Spoke to them · No answer · Voicemail · Wrong number · Asked for a call
  back. "No answer", "busy" and "failed" are filled in automatically.
- The note typed during the call, still editable.
- **Next step**, one tap each: Call again · Send a WhatsApp · Remind me (in 1 hour / tomorrow
  morning / pick a time), which sets `follow_up_at` and shows up in the agent's inbox when due.
- If the call dropped: "The call was cut off after 03:41." with Call again in front.
- "Recording and transcript will be on the timeline in a few minutes."

If the member objects to being recorded, the agent ends the call and carries on by WhatsApp. There is
no "stop recording" button in phase 1.

### 7.5 Wording

All in `UiCopy`. The starting set:

| Situation | What the agent reads |
|---|---|
| Microphone blocked | "Your browser is blocking the microphone. Click the padlock next to the address, allow Microphone, then try again." |
| No microphone | "No microphone found. Plug in your headset and try again." |
| No answer | "No answer after 30 seconds." |
| Busy | "The line is busy." |
| Number not in service | "This number does not seem to be in use. Check it with the member on WhatsApp." |
| Outside South Africa | "We can only call South African numbers." |
| Already on a call | "Finish the call you are on first." |
| Calls switched off (comms guard) | "Calls are switched off on this system at the moment." |
| Twilio out of credit / down | "Calls are not working right now. Your supervisor has been told." (and tell them) |

### 7.6 Afterwards: the call card and the Calls list

- **Call card** on the timeline: agent, time, length, outcome, note. A player with speed control
  (1×, 1.5×, 2×); the transcript beside it as a two-sided conversation; clicking a line plays from
  that moment. "The transcript is made by a computer and can contain mistakes — the recording is the
  record."
- No download button for agents: audio is streamed. Supervisors can download one recording (for a
  member's access request or a dispute); it is audited.
- **Calls** page (supervisors): every call, filtered by agent, date, outcome and source system;
  search across transcripts; totals per agent. This is the proof the incentive needs, and the place
  to see calls that were tried but not answered.

Works in current Chrome and Edge over https. A headset is strongly recommended; laptop speakers put
the member's voice on the agent's side of the recording.

## 8. No answer, and members who phone back

The number shows on the member's phone, so some will ring it back. We do not take those calls, but a
dead line or an endless ring tells the member we are unreachable.

- **Phoning the number** plays a short message and hangs up: "Thank you for calling Cinagi. This
  number cannot take calls. Please send us a WhatsApp on … and we will help you." Not recorded, no
  menu, nothing to press, never rings an agent.
- The attempt is noted on the contact's timeline (`CallbackAttempt`) and the agent who last called
  them gets the usual inbox signal, so they can call again while the member has the phone in hand.
- Optionally the member also gets a WhatsApp: "You tried to phone us — this number cannot take calls.
  Reply here and we will help." Inside 24 hours of their last message this is ordinary text;
  otherwise it needs an approved template.
- **When a call is not answered**, the wrap-up screen puts "Send a WhatsApp" first, pre-filled with
  "We tried to phone you about … When is a good time?" (same 24-hour rule).
- SMS sent to the number is ignored; the number's messaging webhook stays empty.

## 9. Other systems

Other systems do **not** load the Twilio SDK themselves. They open this platform's call window:

- `POST /api/voice/v1/calls` returns a `call_url` (`/voice/call/<ticket>/`).
- The claims portal's "Call member" button is a form that posts to the portal with
  `target="cinagi-call"`; the portal calls the API from its server and redirects the new window to
  `call_url`.
- The call window is the same one the inbox uses (§7), with the calling system's label and link
  ("CG8073 ↗") in the header.
- It posts `{"type": "cinagi.call", "call_id": ..., "status": ...}` to the window that opened it
  (target origin restricted to the origins registered on the API key), so the claim page can show its
  own "on a call" strip without polling.
- The agent does not log in to this platform for a call started elsewhere: the ticket is the
  authority, and it names the agent (by email) that the calling system vouched for. The cookie it is
  swapped for opens that one call window and nothing else.

All telephony code therefore stays here, and the claims portal gains an API client and one form.
Nothing is framed, so `X_FRAME_OPTIONS = "DENY"` stays as it is.

## 10. API (`/api/voice/v1/`, `Authorization: Bearer <key>`, one workspace per key)

| Method | Path | Does |
|---|---|---|
| POST | `/calls` | Place a call. Body: `{"to": "phone:+27821234567", "agent_email": "...", "context": {"system": "claims", "ref": "claim:1511", "label": "CG8073", "url": "https://claims.cinagi.co.za/manage/..."}}`. Returns `{call_id, call_url, expires_at}`. Refuses numbers outside +27, premium-rate numbers, an unknown agent, an agent already on a call, a key without `can_place_calls`, or comms mode — each with a plain-language `message` the caller can show as it is. |
| GET | `/calls/{id}` | Status, times, agent, outcome, note, recording available, transcript state, summary. |
| GET | `/calls?ref=claim:1511&system=claims` | Calls for one record. |
| GET | `/calls/{id}/transcript` | Segments + text. Audited. |
| GET | `/calls/{id}/recording` | Streams the audio. Audited. Off by default per key (`can_fetch_recordings`). |

Outgoing webhooks (`WebhookSubscription`): `call.completed`, `transcript.ready` and
`call.callback_attempt`, JSON body with the call id and `context`, signed
`X-Cinagi-Signature: sha256=<hmac>`, retried with back-off for 24 h. The receiver fetches the details
with the API rather than trusting the webhook body.

An agent is a `User` here with an active `AgentProfile` in the workspace and `can_make_calls`. The
claims staff (Michelle, Dudu, Mandy) need accounts here with the same email as in the claims portal.

## 11. Twilio setup still to do (when building)

1. **API key** (Account → API keys & auth tokens → Standard), name "cinagi-voice". Entered on the
   `VoiceChannel` screen here; never in `.env`, never in chat.
2. **TwiML app**, name "Cinagi softphone": Voice URL `https://wa.cinagi.co.za/voice/twilio/voice/`
   (POST), status callback `https://wa.cinagi.co.za/voice/twilio/status/`.
3. **Number +27600180545**: Voice webhook `https://wa.cinagi.co.za/voice/twilio/callback/` (POST),
   which answers with the §8 message. Messaging webhook left empty.
4. **Auto-recharge** on, and a **usage alert** (daily spend) to Arno.

## 12. Recording and transcription

1. Recording callback → queue `voice` task: fetch, check, store, delete at Twilio (§13).
2. Queue `ai` task, from our stored copy: **Whisper, run on this server** (`faster-whisper`, on the
   processor). The recording is not sent anywhere to be transcribed. Each channel is transcribed on
   its own → channel per speaker (agent / member), so no guessing who spoke. Each side is written in
   whichever of the number's languages (`en-ZA`, `af-ZA`) it sounds most like. The model
   (`WHISPER_MODEL`, default `small`) is fetched into the image when it is built; a bigger one hears
   better and is slower. A transcript takes minutes, not seconds. *Still to settle:* how well it
   hears Afrikaans and local accents on real calls, and which channel Twilio puts the agent on (one
   test call settles it).
3. Optional summary (`summarise_calls`): a short neutral summary with Claude. Instructions in the
   system prompt; the transcript passed as untrusted content between delimiters; no tools.
4. Transcription never holds up the Twilio delete: it works from our copy and can be re-run at any
   time in the 5 years.

Cost per call: Twilio minutes + recording (held for minutes). Transcription costs processor time on our own server and nothing per call.

## 13. Deleting from Twilio

The target: **nothing about a call is left at Twilio 15 minutes after it ends.** Recordings sit in
Twilio's US region until deleted.

1. **Recording** (normally gone within 2–3 minutes of hang-up). On the recording callback:
   download the dual-channel WAV with Basic auth → check it (audio type, not empty, length within 2
   seconds of what Twilio reports) → store and record both checksums → **only then** delete it at
   Twilio and set `deleted_at_twilio`.
2. **Call log.** Once the final status is in and the recording is safe (or there was none — no
   answer, busy), both call legs are deleted at Twilio and `twilio_deleted_at` is set. Unanswered
   calls are deleted from Twilio too; our `Call` row is the record.
3. **Never delete first.** If the download or the check fails, the Twilio copy stays, the task
   retries with back-off, and a supervisor is told after an hour. A recording is never lost to save a
   few minutes.
4. **Sweeper**, every 10 minutes: asks Twilio for any recordings or calls older than 15 minutes.
   Anything found is fetched if we do not have it, then deleted. This covers callbacks that never
   arrived. Anything still there after an hour raises an alert.
5. The `VoiceChannel` screen shows the result in plain words: "Nothing is stored at Twilio. Checked
   10:40." or "2 recordings are still at Twilio — we are retrying."

What cannot be removed from Twilio, to be stated honestly in the privacy notice: monthly billing
totals, and Twilio's own short-lived operational logs. *To confirm with Twilio before go-live:* how
long a deleted recording's and call's details stay recoverable on their side, and how long their
request logs (which contain the number dialled) are kept.

Worth switching on, not required: Twilio's recording encryption with our public key, so the few
minutes a recording spends at Twilio are unreadable to anyone but us.

## 14. Keeping it here for 5 years

**What is kept:** the call record (answered or not), the recording, the transcript, the summary and
the note. **How long:** 5 years from the end of the call (`delete_after`), per `VoiceChannel`.

- **Format.** Stored as dual-channel FLAC: no loss of quality (it is evidence), about half the size
  of Twilio's WAV. Roughly 1 MB per minute. For scale: 30 calls a day of 6 minutes is about 45 GB a
  year, 225 GB at five years. The server's disk needs sizing for that before go-live.
- **Private.** Under `media/calls/`, refused by nginx, served only through the authenticated, audited
  view (§4).
- **Backed up.** Recordings copied nightly to storage off the server, encrypted before they leave it,
  with a restore tried at least twice a year. The database dump (which holds transcripts) goes with
  them and is kept longer than today's 30 days. A backup reaching its own 5-year date is deleted too.
- **Checked.** A monthly task re-reads every stored recording against its `sha256` and alerts on a
  missing or changed file, so damage is found while a backup still has a good copy.
- **Survives tidying.** Deleting or merging a contact does not delete their calls; the call keeps the
  number and stays until its date.
- **On hold.** A supervisor can mark a call "keep" (`on_hold`) for a dispute or complaint; it is not
  purged until released.
- **At 5 years.** A daily task deletes the recording, transcript, summary and note, and blanks the
  number. A bare line stays — date, agent, length, outcome, source reference — so old totals still
  add up. Audited.
- **Who may listen** (recommended): the agent who made the call, and anyone with
  `can_listen_to_calls`. Every play and download is audited with who and when.

## 15. Claims portal side (Cinagi 2.0, separate change)

- Settings: `COMMS_API_BASE_URL`, `COMMS_API_KEY`, `COMMS_WEBHOOK_SECRET` (env, as that project keeps
  secrets in `.env`).
- **"Call member"** in the claims desk live panel (replaces the `tel:` link) → a form that opens the
  call window (§9) with `context.ref = claim:<id>` and the signed-in staff member's email.
- `ClaimCall` (claim, comms call id, agent, times, outcome, note, transcript, summary) filled from
  the webhook + API.
- **Live assist**: starting a call marks today's `LiveAssist` row taken by that agent; the call
  outcome fills its outcome. This is the proof the incentive's "live rescue" credit needs.
- **Claim pack**: transcripts go in a "Phone calls" section between the UNTRUSTED EVIDENCE markers,
  like the chat transcript. Never shown to the member.
- Internal-user claims: a call is a reviewed, person-made contact, so it is allowed.
- The recording itself stays here. The claims portal links to it; it does not copy it, so there is
  one place to protect and one 5-year clock.

## 16. Privacy and safety

- Calls about health claims carry special personal information (POPIA). The member hears that the
  call is recorded before it connects.
- Recordings: private storage, Twilio copy deleted within minutes, access as in §14, every playback
  audited.
- The 5-year period and the use of Twilio (US) as a processor belong in the privacy notice.
- Numbers masked in logs and audit (`+27 82 *** 4567`).
- Twilio geo permissions stay South Africa only; Twilio's own transcription/AI stays off.
- Transcripts are evidence, not instructions, wherever they are used by AI.

## 17. Decisions

**Made**
1. No incoming calls. A member who phones the number hears a short message (§8).
2. Calls and recordings deleted from Twilio as soon as our copy is checked (§13).
3. Kept here for 5 years (§14).

**Still needed**
1. Who may listen to recordings: the calling agent plus supervisors (recommended), or supervisors only?
2. Where do off-server backups go, and is the server's disk big enough (§14)?
3. The wording of the call-back message, and which WhatsApp number it points to. Should the member
   also get the automatic WhatsApp?
4. AI summary on or off at launch? (Recommended: off until a few weeks of transcripts have been read
   and found good.)
5. Which workspace owns the voice number (the claims workspace, or a new "Claims calls" one)?
6. Who records the 5-second recording notice and the call-back message?

## 18. Build order

1. Models, `VoiceChannel` screen, transport class, comms guard, the nginx and worker changes (§4).
   Tests: isolation, guard, encryption.
2. Token + ticket + TwiML + status webhooks + the call window with its sound check (§7.1–7.3). One
   real test call to an allow-listed number; settle the channel order and when recording starts
   relative to the notice.
3. Recording fetch/check/delete, call-log delete, sweeper, the "is Twilio empty?" line (§13).
4. Storage, backups, integrity check, 5-year purge and hold (§14).
5. Transcription, call card with player, wrap-up screen, follow-ups, Calls list (§7.4–7.6).
6. Call-back message and no-answer WhatsApp (§8).
7. API + outgoing webhooks. Claims portal change (§15) on its own `feat/` branch there.

Tests (sqlite, no network, transport mocked): signature checks, ticket single-use/expiry, number
never taken from the request, workspace isolation of calls/recordings/transcripts, webhook
idempotency, comms guard, transcript channel mapping, outgoing webhook signing, **Twilio copy never
deleted before ours is checked**, sweeper picks up a recording whose callback never came, purge
respects `delete_after` and `on_hold`, a call survives its contact being deleted, the call-back
webhook never dials anyone, recordings are not reachable under `/media/`.
