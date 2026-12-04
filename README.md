# Deceptive Dialogues

Web interface for a game-based study collecting deceptive and truthful dialogues.
Two anonymous participants chat by text: an interviewer asks questions trying to
determine credibility, the interviewee tries to convince them (truthfully or not).

**Status:** Flask serves the study flow, pairs participants, and enforces the dialogue protocol. Active rooms and chats remain in process memory. Finished study records are archived to SQLite when feedback is submitted; message-inactivity termination immediately archives both participants' accumulated records separately. Valid but ineligible travel questionnaires immediately archive the unpaired participant's closed records to the unfinished store. The browser does not receive private condition, correctness, or interviewer question-category data unless the protocol permits it.

## Requirements

- [Node.js](https://nodejs.org/) (LTS version)
- [Miniconda](https://docs.conda.io/projects/miniconda/en/latest/) (for the Python/Flask environment)

## Getting started

Run all commands from the project root (the folder containing `package.json`).

```bash
conda env create --file environment.yml  # first time only: create the Python environment
conda activate deceptive-dialogues       # activate it in each new terminal
npm install          # install TypeScript and esbuild (first time only)
npm run dev          # build TypeScript and start the Flask development server
```

The Conda environment pins Python to 3.12 and installs Flask. Open <http://localhost:8000/> after the server starts. Stop it with `Ctrl+C`.

### Cloudflare Turnstile entry verification

The entry-verification step is required for every participant study run, but a
successful challenge is **not** required to continue. Local development and
automated tests may explicitly disable the step, but the deployed study service
forces `TURNSTILE_ENABLED=true`; missing credentials or host allowlists fail closed with
HTTP 503. Create a Cloudflare Turnstile widget in **Managed** mode, configure its
permitted hostnames in Cloudflare, and put the following values in the server-only
`/etc/study2.env` file:

| Variable | Required value when enabled |
| --- | --- |
| `TURNSTILE_ENABLED` | `true` (also accepts `1`, `yes`, `on`) |
| `TURNSTILE_SITE_KEY` | The widget's public site key; intentionally rendered in HTML |
| `TURNSTILE_SECRET_KEY` | The private server-side validation key; never put it in browser code or Git |
| `TURNSTILE_HOSTNAMES` | Explicit comma-separated, exact hostnames, without schemes, ports or paths; for example `lpstudies.net` in production, or `localhost` for a separately configured local widget |
| `FLASK_SECRET_KEY` | A strong randomly generated signing secret, stored securely and kept stable across process restarts; not the Turnstile secret |

The hostnames must match both the Cloudflare widget configuration and the server's
explicit allowlist. The request's Host header never adds an allowed hostname.
When enabled, missing keys, an empty allowlist, or a missing stable signing key return
HTTP 503 rather than bypassing verification. No generated development signing key is
used when enabled at startup. When disabled, the existing temporary development key
fallback remains available; production should still set a stable `FLASK_SECRET_KEY`.

Verification runs **before landing and consent**, and protects all registered study
pages and all read/write APIs globally. Only verification and public static files are
exempt; unknown routes remain 404. The calm entry page discloses Cloudflare's processing
of technical/browser information and IP addresses, links its privacy information, and
explains that verification is not study consent. Turnstile's script loads on this page
before consent; review the provider relationship, lawful basis, ethics approval,
information letter and accessibility/support arrangements before participant use.
People without JavaScript or access to Cloudflare can select **Continue**; the
server records a non-passing outcome without excluding them. This behavior and the
disclosure do not establish legal, ethics, accessibility or provider-policy compliance.

The server validates each submitted token via an HTTPS POST to Cloudflare using only
Python's standard library. The request uses a five-second network timeout and reads
at most 16 KiB plus one overflow-detection byte. This is a socket/network timeout,
not an absolute end-to-end deadline. Strict boolean success, action `study-entry`,
and an allowlisted hostname record `passed`. Missing, duplicate, empty or
over-2048-character tokens record `not_completed` locally. An explicit provider
failure or wrong action/hostname records `failed`; provider/network errors, malformed
responses and oversized responses record `unavailable`. Every recorded outcome
permits continuation; none is a screening exclusion. No token, private key, provider
response body, additional mouse tracking, or duplicate IP
record is stored by this integration; the optional `remoteip` field is not sent.
Cloudflare still receives the browser's IP through the widget, and existing web-server
access logs are unaffected. Do not configure request-body or secret logging upstream.

POST **Continue** records the outcome and adds a signed-session completion flag and
a configuration fingerprint, independently of whether verification passed,
preserving consent, screening, screen-out and room progress, including on GET `/start`.
It always redirects to landing, never to a `next` URL, and never replays an interrupted
POST. API denials are JSON HTTP 403 with `error` and `verification_url`, not HTML
redirects (configuration failures are HTTP 503). Verification responses and all enabled
non-static responses use `Cache-Control: no-store`; proxy/CDN configuration must also
avoid caching study pages/APIs and must not override this header.

GET still shows the entry step before it is completed; GET alone records no outcome.
Repeated continuation requests retain the same event/outcome for a configuration
fingerprint. Existing valid legacy pass sessions remain accepted.
There is no repeated challenge during a conversation in the same valid session.
Changing the site key, validation secret or hostname allowlist invalidates its
verification fingerprint; changing the signing key invalidates the entire session
and its study progress. Disabling and re-enabling with identical configuration does
not revoke old signed cookies; use a new site key/configuration if revocation is needed.
Turnstile is a bot-resistance measure, **not identity authentication, one-person-one-entry,
CSRF protection, rate limiting, or proof that later messages were written by a person**.
Cookies can be copied, and clearing them requires a new entry step. Existing process-memory
storage and protocol limitations remain unchanged.

The study flow is landing → consent → travel introduction → one questionnaire at `/travel-cities` → shared explanation at `/instructions` → **Find a partner** → automatic matching at `/room` → private instructions at `/role-instructions` → each selects **I'm ready** → chat at `/dialogue` only when both are ready. England eligibility is handled by Prolific only; the app asks no location question. The questionnaire loads its ordered city list from [config/city_candidates.json](config/city_candidates.json) through [city_candidates.py](city_candidates.py); run metadata snapshots each city's ID, display name, country, and order. The current list has 20 English cities with stable slug IDs. For every city, participants must answer Yes/No to visiting in the past 3 years and rate familiarity from 1 to 7. The server validates all 40 fields before checking eligibility: at least five Yes and at least five No answers are required (5–15 Yes inclusive). Familiarity does not affect eligibility. Invalid or missing answers return HTTP 400 with valid selections preserved, not a screen-out. The form needs no JavaScript.

Eligible questionnaire submissions are retained privately in `screening_submissions`, an in-process dictionary protected by `rooms_lock`. Each opaque, server-generated random submission ID selects a record containing `version`, a server UTC ISO `timestamp`, and `answers`: all 20 canonical city IDs mapped to `visited` (`yes`/`no`) and `familiarity` (integer 1–7). Invalid or ineligible submissions create no eligible record. The signed, readable browser session contains only the opaque `screening_submission_id` reference alongside existing progress/ownership fields, never city answers or the submission timestamp. Each room privately maps its participant IDs to their own submission IDs in `screening_submission_ids`; room APIs, chat responses and partner pages do not expose these references or answers. Eligible records feed the normal `screening_completed` event; valid ineligible answers instead persist immediately through the separate `screened_out` contract described below, without a sampled claim order or room.

A current versioned completion marker **and a retained record of the current version** are required to open instructions, room, dialogue, or any room API. If process memory is lost on restart, or the version changes, participants must repeat screening even if their signed cookies still contain completed flags. Refreshes, GET `/start`, return visits and renewed consent preserve an existing eligible record and reference. Re-screening replaces only that owner's reference, never another participant's data; previous records remain in memory until restart, with no expiry or cleanup mechanism yet. Consent and the introduction remain prerequisites, and screen-out remains in force on return visits in the same session. Clearing cookies loses the reference without deleting retained records and can reset this prototype state; Prolific identity is not yet authenticated by the app. Storage is single-process only: separate workers would not share submissions or rooms.

The shared explanation says: “In the next part of this study, you will be matched with another human participant for a text conversation. After you have been paired, you will receive instructions for your assigned role.” Viewing it does not grant access: **Find a partner** submits a POST that sets the existing `instructions_complete=True` pre-match flag and redirects to the room. Before continuation, room, role-instruction and dialogue requests redirect to the shared explanation and every room API returns JSON HTTP 403. Both instruction routes require consent and current eligible screening; screened-out participants cannot continue. Completed screening return routes lead to `/instructions`, which redirects to the room if continuation is already complete. Renewed consent preserves this progress; a newly completed screening or new screen-out clears an obsolete instructions flag. This flag records pre-match continuation only, not role readiness or whether instructions were read or understood.

On entering `/room`, participants are automatically paired in arrival order using 20 fixed internal codes (`ROOM01`–`ROOM20`), with capacity for 40 participants. No code entry or sharing is needed. The first arrival waits; the next joins the same room and the server randomly assigns interviewer/interviewee roles. Successful matching binds the participant ID and room to the signed Flask session using a private ownership token also held in room memory. Returning requests from that session reuse the assignment; another session cannot claim it by posting the same ID, and a bound session cannot switch to a different participant ID. At full capacity, new arrivals see an all-rooms-occupied message. Rooms are not recycled, and abandoned waiting participants are not removed automatically yet.

Once paired, each browser opens `/role-instructions`. The server chooses both role and condition from server-side room state; the browser cannot select either. The editable condition map in [config/study_test.json](config/study_test.json) defines the assignment method and a separate instruction source for each role in each condition. The four sources are [feedback interviewer instructions](app/templates/participant_materials/role_instructions/interviewer_feedback.html), [control interviewer instructions](app/templates/participant_materials/role_instructions/interviewer_control.html), [feedback interviewee instructions](app/templates/participant_materials/role_instructions/interviewee_feedback.html), and [control interviewee instructions](app/templates/participant_materials/role_instructions/interviewee_control.html). They currently preserve the same wording by role; the four files can be edited independently when condition-specific text is approved. The server renders only the assigned participant's selected source and never includes the condition label in page data, session state, or room-status responses. The configured method currently supports `equal_random_choice`; add other allocation methods in code and tests before using them in configuration.

**I'm ready** posts to `/role-instructions`; the server records that participant in the room's readiness set under the room lock. Repeated POSTs, refreshes and matching retries do not reset readiness. Until both participants are ready, the ready participant sees only “Waiting for your partner. Please keep this page open.” The page polls the existing `GET /api/rooms/<code>` endpoint, whose `chat_ready` boolean reports whether chat is available; it exposes no partner ID, instruction content or individual readiness flag. Existing `waiting`/`paired` matching semantics remain unchanged. Direct dialogue requests go to matching before pairing, or role instructions before both are ready. Message send/retrieve and typing APIs require both readiness and session-bound membership, returning JSON HTTP 403 otherwise; room-status polling remains available before readiness. Message timestamps remain private, server-generated UTC values.

The initial phase announcement is included in `/role-instructions`; the existing
**I'm ready** click acknowledges it too. Chat opens when both participants are ready,
without a separate initial announcement page. Later phase boundaries
use `/study-phase` with a both-ready gate. Earlier optional attention checks require
both answers before the next announcement. The final check and feedback questionnaire
are independent per participant; see the [asynchronous final path](#asynchronous-final-completion-dialogue_v7)
and [phase configuration and data contract](#configurable-phases-and-attention-checks-dialogue_v6).

For local pair testing, use **two separate browser profiles or private contexts** (not two tabs sharing cookies), complete consent and screening, then select **Find a partner** in each. Check the role instructions and integrated first-phase wording, select **I'm ready** in one and confirm neutral waiting, then select it in the other and confirm both enter chat directly. Readiness, ownership tokens, rooms, assignments and messages are in memory and disappear on restart. Signed-session binding prevents simple ID swapping but is not durable participant authentication; clearing cookies loses access to an existing assignment, and Prolific identity is still not authenticated. This remains a technical prototype, not a collection-ready study.

## Project structure

```
deceptiveDialogues/
├── app/
│   ├── database.py         # Flask-SQLAlchemy database binding
│   ├── raw_exports.py      # participant and room exports from raw events
│   ├── run_tables.py       # run metadata and raw-event table initialization
│   ├── static/
│   │   ├── css/style.css
│   │   ├── fonts/          # bundled font files and license
│   │   └── js/             # generated JavaScript bundles and source maps
│   └── templates/          # Flask-rendered pages and shared fragments
│       ├── participant_materials/
│       │   ├── consent.html
│       │   ├── debriefing.html
│       │   ├── general_instructions.html
│       │   └── role_instructions/
│       │       ├── interviewer_feedback.html
│       │       ├── interviewer_control.html
│       │       ├── interviewee_feedback.html
│       │       └── interviewee_control.html
│       ├── consent.html
│       ├── debriefing.html
│       ├── dialogue.html
│       ├── feedback.html
│       ├── instructions.html
│       ├── landing.html
│       ├── no_consent.html
│       ├── role_instructions.html
│       ├── room.html
│       ├── screened_out.html
│       ├── study_ended.html
│       ├── travel_cities.html
│       ├── travel_intro.html
│       └── verify_human.html
├── config/
│   ├── city_candidates.json # ordered editable city source, copied into run metadata
│   └── study_test.json      # test-run protocol, targets, and participant materials
├── deploy/
│   ├── study2.nginx.conf
│   └── study2.service
├── frontend/src/            # TypeScript sources compiled into app/static/js/
│   ├── dialogue.ts
│   ├── landing.ts
│   ├── role_instructions.ts
│   └── room.ts
├── tests/                   # screening, matching, verification, export, and run-table tests
├── .github/agents/          # repository-specific coding agent instructions
├── city_candidates.py       # validates and loads the shared city list
├── deploy.sh                # remote deployment script
├── environment.yml          # Conda environment
├── form-prefill.md          # participant-form prefill notes
├── package.json             # npm scripts and frontend build dependencies
├── package-lock.json        # locked npm dependency versions
├── requirements.txt         # Python dependencies
├── server-explanation.md    # backend behavior notes
├── server.py                # Flask routes and study protocol
├── tsconfig.json            # TypeScript type-checking settings
└── README.md
```

TypeScript is written in `frontend/src/` and compiled by esbuild into `app/static/js/`.
Never edit files in `app/static/js/` directly; they are generated build output and are
overwritten on every build. Flask renders files in `app/templates/`; those templates are
not exposed as raw files. Files in `app/static/` are served publicly, so do not put secrets
or private data there. Edit `config/city_candidates.json` to exchange the questionnaire
candidates; keep each ID unique and stable when changing only a display name.
Each `country` must be a string but may be empty (`"country": ""`): the questionnaire
then shows only the city name, without a trailing comma. Whitespace-only countries
are trimmed to empty; non-empty countries continue to display as “City, Country”.

## Scripts

| Command             | What it does                                                    |
| ------------------- | --------------------------------------------------------------- |
| `npm run dev`       | Build TypeScript and start Flask locally (Ctrl+C stops)          |
| `npm run build`     | Compile TypeScript into `app/static/js/` (used for deployment)  |
| `npm run typecheck` | Check types with `tsc` (esbuild does not check types)           |

`npm run dev` builds TypeScript into `app/static/js/` before Flask starts. Re-run `npm run build`
after changing TypeScript while the server is running.

Run `npm run typecheck` before every commit.

Run the backend tests from the project root with the Conda environment active:
`python -m unittest discover -s tests -v`. The suite covers questionnaire validation,
eligibility boundaries, consent/screening/instructions access gates, POST-only
pre-match continuation and return progress, full room capacity, concurrent matching,
private role rendering, session-bound authorization, readiness retries/refreshes/concurrency,
both-ready API gating, and private server-generated message timestamps.

Entry-verification tests use mocked Cloudflare replies only; they need no real keys,
network access or new dependencies. Existing study-test fixtures explicitly disable
Turnstile; there is no `TESTING`-based production bypass. Run the focused suite with
`python -m unittest discover -s tests -p test_human_verification.py -v`, then the full
backend command above, `npm run typecheck`, `npm run build`, and `git diff --check`.
For a later manual smoke test, configure a Managed widget and matching environment,
restart locally, and confirm entry/direct-page/API blocking, successful landing-only
continuation and preserved study progress. Separately test a fresh browser session
and an unavailable-provider/configuration scenario. Mocked tests cannot certify the
live Cloudflare configuration, third-party widget accessibility, or production caching.

## Tech stack

- **Frontend:** TypeScript (compiled with esbuild), HTML, plain CSS; no frontend framework
- **Backend:** Python with Flask
- **Hosting:** Hetzner CPX22, Ubuntu (deployed prototype)

## Backend

Flask serves the study pages and temporarily holds active screening submissions, private room associations, room codes, participant roles, session-ownership tokens, readiness sets, and live room state in memory. The browser polls Flask once per second for matching, chat availability after readiness, or new messages. Restarting the server clears active sessions. Completed study data is archived transactionally at feedback submission, and Prolific handoff times are recorded afterward. The app uses one Gunicorn worker because active rooms are in memory.

## Data collection

The active collection stores run-specific events and metadata in the configured database: `raw_<run_id>` for the normal finished flow, `unfinished_<run_id>` for pairs terminated by message inactivity and unpaired travel screen-outs, and shared `metadata_<run_id>`. Active room state is still process-memory only, so a restart clears ongoing sessions; committed records remain in the configured database. Exports select one event store, never merge the two. Downloading the SQLite database file alone does **not** create CSV/JSON exports.

### Target raw-event design

The run-specific tables, initializer, and raw-derived participant/room exports are implemented. The server buffers `human_verification_completed`, `study_started`, `consent_decided`, `screening_completed`, `instructions_completed`, `page_visit`, `room_paired`, `participant_ready`, `dialogue_started`, `message_sent`, `question_type_assigned`, `question_heat_rated`, `dialogue_report_recorded`, `dialogue_completed`, `judgement_submitted`, `dialogue_continued`, `feedback_submitted`, and `study_completed` events in memory. The message-inactivity contract adds `message_timeout_prompted`, `message_presence_confirmed`, and `study_terminated`; phases add `phase_started`, `phase_completed`, `phase_ready`, and `attention_check_submitted`; travel ineligibility adds `screened_out` (described below). Normal completion incrementally saves closed events for both participants at feedback and completion handoff, and on subsequent accepted check/Continue actions once feedback persistence has begun. Open page visits and judgement intervals are withheld until closed; the handoff closes that participant's final page interval and saves `study_completed`. Terminated pairs instead save immediately and on later exit/debriefing/handoff actions to the unfinished table. Travel screen-outs immediately save that unpaired participant's closed events there. Repeated persistence uses opaque event IDs to avoid duplicate rows.

- Each newly initialized run has three tables: `raw_<run_id>`, `unfinished_<run_id>`, and `metadata_<run_id>`. For the test run these are `raw_test`, `unfinished_test`, and `metadata_test`. Legacy two-table runs remain exportable without migration.
- The raw table includes `event_id`, `study_run_id`, `participant_id`, `room_id`, `room_code`, `event_type`, `dialogue_number`, `turn_number`, `occurred_at`, `started_at`, `ended_at`, `duration_seconds`, and `event_data`. Fields that do not apply to an event are nullable. `study_run_id` is assigned by the table's default and is not sent by the server.
- `event_id` is an opaque unique key. `dialogue_number` and `turn_number` locate an event in the study flow. Names use lowercase `snake_case`; judgement fields retain the server's `judgement` spelling.
- `participant_id` means the stable server-issued study participant ID. `room_participant_id` means the temporary ID used to bind a browser session to room membership. `room_id` is the opaque stable room ID; `room_code` is generated by the server for pairing and is not participant-entered. `prolific_id` is an external nullable ID, not a replacement for `participant_id`.
- The server and browser room API now use `participant_id` only for the stable internal ID and `room_participant_id` for room membership. Existing signed cookies with `study_session_id` migrate to `participant_id` without changing the value. All persisted study data uses run-specific raw event tables.
- `event_data` is one structured JSON object per event, containing event-specific values. `message_sent` stores the message text and role; `question_type_assigned` refers to its question's `event_id`; `question_heat_rated` is recorded by the interviewee after answering, with `target_event_id` referencing the interviewer question and integer `heat_rating` from 1 (very cold) to 5 (very hot; felt like it might expose them); `judgement_submitted` stores judgement, confidence, and correctness.
- The first study event is `human_verification_completed`, recorded when entry **Continue** is accepted, whether the challenge passed or not. The entry step is required, not a passing result. The Prolific ID is captured from the incoming link in server memory and included in that event; it is not copied into the signed cookie. See the `dialogue_v9` field contract below.
- Events receive server UTC timestamps when actions occur. Normal studies stay in memory until either participant's feedback persistence; terminated pairs are committed at detection, and travel screen-outs at the accepted ineligible questionnaire. The completion handoff records each participant's final timing independently. A process restart loses active in-memory state and events not yet committed, including withheld open intervals; database records cannot restore active rooms. A committed normal-flow room may therefore contain only one participant's final check, feedback or completion.
- `room_paired` records both stable participant IDs, their assigned roles, the assigned `condition`, `room_id`, and generated `room_code`. `dialogue_started` records `started_at`, `dialogue_number`, and the claim, city ID, truth status, and interviewee participant ID. `message_sent` records the stable actor ID, role, message text, dialogue number, and turn number. `question_type_assigned` records the category and its target message `event_id`; `question_heat_rated` records the interviewee's 1–5 rating against that question. Under `dialogue_v5`, the interviewer may type/send the next question while the interviewee rates the previous question, provided the interviewer's own category is complete. The interviewee must record that rating before typing/sending their next answer; its target remains the previous question even if the next question has arrived. Final judgement still requires the final rating. Message-writing deadlines follow these actionable turns: partner rating does not pause the interviewer, while the interviewee's own rating time is excluded. Event fields and export columns are unchanged. `dialogue_completed` and `judgement_submitted` carry intervals needed for their duration columns; `page_visit` intervals produce participant page-duration totals.
- The metadata table stores the run ID, creation time, schema and protocol versions, application revision, and an immutable configuration snapshot. The snapshot includes the ordered city candidate IDs, display names, countries, and source path from `config/city_candidates.json`; the allocation method and condition names; and the source path and full text of every condition/role instruction variant. It also records dialogue/question counts, screening version and allowed question types, but never secrets or participant-level assignments.
- The consent page includes a collapsed, expandable information-letter disclosure. Its separate source is configured by `participant_materials.information_letter` in [config/study_test.json](config/study_test.json), currently [app/templates/participant_materials/information_letter.html](app/templates/participant_materials/information_letter.html). When `participant_materials` is configured, this path is required: missing/invalid paths, unreadable files and empty or whitespace-only text are rejected; there is no fallback letter. The existing behavior when the entire `participant_materials` setting is absent is unchanged.
- At run initialization, `configuration.participant_materials.information_letter` is stored in metadata as an object with `source` (string: configured source path, relative to the workspace where applicable) and `text` (string: the complete UTF-8 template source, including surrounding whitespace). Consent renders that loaded `text` snapshot as a trusted application template, rather than rereading a separate template file; this records the exact source used for the disclosure, not rendered HTML or browser-supplied content. That materials change alone added no raw-event fields, event types or export columns and retained raw schema **1** and protocol **dialogue_v7**; the later screen-out contract below requires **dialogue_v8**. Existing runs retain their original snapshots. Adding the letter or changing its path/text requires a **fresh run ID**: immutable-metadata comparison refuses reinitialization of an existing run with the changed snapshot without modifying its records; do not reset retained data.
- The canonical `export-study` command derives participant and room CSV/JSON files from `raw_<run_id>`, not the legacy tables. The room-wide export remains one row per dialogue, with columns such as `interviewer_message_5`, `question_type_interviewer_message_5`, `question_heat_interviewer_message_5`, and `interviewee_message_5`; `dialogue_number` identifies which dialogue that row represents. Older runs without `question_heat_rated` events export an empty rating cell. Output headers use lowercase `snake_case`, including `prolific_id`, `interviewee_participant_id`, and `judgement`. The separate `export-study-tables` command writes the raw and metadata database tables directly as CSV and JSON.
- Initialize a **new run ID**, for example `flask --app server init-study-run --run-id entry_v9 --config config/study_test.json --protocol-version dialogue_v9`, and set the service's `STUDY_RUN_ID` to that same fresh ID before collection. The CLI defaults to `dialogue_v9` when the protocol option is omitted. It creates all three run tables and the immutable effective configuration snapshot. Repeating matching configuration is safe; changed configuration/protocol/schema versions and partial initialization are refused without modifying existing data. No existing-run migration is supported. `RAW_TABLE_SCHEMA_VERSION` remains **1**: these changes affect events and timing, not table columns. `dialogue_v4` introduced timeouts/termination; `dialogue_v5` permits hot/cold ratings to overlap the next interviewer question; `dialogue_v6` introduces configurable phases, questions and attention checks; `dialogue_v7` makes final completion independent per role and incrementally persists closed events; `dialogue_v8` immediately archives unpaired travel screen-outs; `dialogue_v9` records nonblocking entry-verification outcomes and snapshots the entry material. Protocol labels are not runtime feature flags. Earlier runs remain readable and are not relabeled. The explicit `--replace-existing` option **deletes and recreates all three tables and all their events**; development resets only, never retained research data. The development deployment still invokes this destructive reset and must not be used for retained collection data.
- Exports are written directly under `/var/lib/study2/exports/`, with a run ID and timestamp in each filename. The live SQLite database is `/var/lib/study2/study2.sqlite`; table names are inside that database file.

### Nonblocking entry verification (`dialogue_v9`)

An accepted POST **Continue** on the entry page records
`human_verification_completed` with the stable server `participant_id` and server UTC
`occurred_at`. Room/dialogue/turn fields do not apply. GET alone records no outcome.
The existing top-level `started_at` is the first captured entry visit's start,
`ended_at` is completion time, and `duration_seconds` sums captured visit durations.
The existing event name denotes completion of the entry step, **not** proof of a
human participant. Its `event_data` fields are:

| Field | Type / allowed values | When recorded / meaning |
| --- | --- | --- |
| `outcome` | string enum: `passed`, `failed`, `not_completed`, `unavailable` | Accepted entry Continue: trusted provider success with expected action and hostname; explicit provider failure or action/hostname mismatch; missing/invalid token; or provider error/malformed, transport-failed or oversized response, respectively. All four permit entry. |
| `verified` | nullable boolean | `true` for `passed`, `false` for `failed`, `null` for `not_completed` or `unavailable`; never treat null as false. |
| `prolific_id` | nullable string | Existing server-captured incoming-link identifier, if available; unchanged identity source, not authenticated. |
| `verification_page_visits` | array of objects | Existing cumulative server-observed entry visits, each with `started_at`, `ended_at` (UTC ISO timestamps) and `duration_seconds` (number); unchanged timing contract. |

Missing/invalid **server configuration** remains an operator fault returning HTTP
503 without recording a permissive outcome. A valid recorded outcome is stable for
the same configuration fingerprint; retries do not create another event or change
that result. Valid legacy pass sessions remain allowed. Challenge tokens, secrets
and raw provider responses are never stored in events, metadata or exports.

All derived participant JSON and CSV exports (normal completion, unfinished pairs
and unpaired travel screen-outs) share these fields:

| Export field | Type | Source / meaning |
| --- | --- | --- |
| `entry_verification_outcome` | nullable string enum | Recorded `outcome`, unchanged. Legacy events missing it export null/blank; do **not** infer `passed` from `verified: true`. |
| `entry_verified` | nullable boolean | Recorded `verified`, preserving true, false and null, including legacy true. |
| `entry_verification_at` | nullable UTC ISO 8601 timestamp | Verification event's server `occurred_at`, normalized to an explicit UTC offset. |

No verification event means all three fields are JSON `null` / CSV blank. Explicit
booleans use the existing CSV `True`/`False` representation. Direct raw-table
CSV/JSON exports preserve the `event_data` object, including `verified: null`,
without coercion. No outcome is a study exclusion or compensation determination.

When `participant_materials` is configured, its optional `entry_verification`
path defaults to [app/templates/verify_human.html](app/templates/verify_human.html).
The loader uses the existing optional-material pattern: metadata stores
`configuration.participant_materials.entry_verification.source` (string, source
path relative to the workspace where applicable) and `.text` (string, UTF-8
template source with surrounding whitespace stripped). Explicit invalid, unreadable
or empty sources are rejected. No new configuration-file edit is required; absence
of the entire `participant_materials` setting retains the existing no-snapshot
behavior. The snapshot captures the entry wording, not rendered HTML or provider
responses. It makes no claim that provider processing is policy-approved.

New runs use protocol **dialogue_v9**, raw schema **1**, and the expanded immutable
material snapshot. Use a fresh run ID: older runs keep their original events,
labels and snapshots, with no backfilled outcomes or entry text. Reinitialization
with changed metadata is refused without modifying retained records.

### Unpaired travel screen-outs (`dialogue_v8`)

After validating every questionnaire answer, the server records exactly one
`screened_out` event when fewer than five cities are visited or fewer than five
are unvisited. Invalid/incomplete questionnaires record no screen-out. The event
uses the existing schema **1** columns: opaque server `event_id`, stable server
`participant_id`, server UTC `occurred_at`, and table-default `study_run_id`.
`room_id`, `room_code`, `dialogue_number`, `turn_number`, `started_at`, `ended_at`
and `duration_seconds` are null. No room is allocated, and this outcome emits no
`screening_completed`, sampled `claim_order`, or `study_completed`.

The `event_data` object contains exactly these fields:

| Field | Type / allowed values | Meaning |
| --- | --- | --- |
| `reason` | string, `travel_eligibility` | The validated answers do not meet the travel balance requirement. |
| `screening_version` | string, current server `SCREENING_VERSION` (`english-cities-v1`) | Questionnaire contract used to validate the answers. |
| `eligible` | boolean, `false` | Explicit ineligible outcome, not a completion or departure status. |
| `visited_city_count` | integer | Number of canonical city answers with `visited: "yes"`. |
| `not_visited_city_count` | integer | Number of canonical city answers with `visited: "no"`. |
| `answers` | object keyed by canonical city ID | Every validated city answer; each value contains exactly `visited` (string, `yes` or `no`) and `familiarity` (integer, 1–7). |

The server closes the current questionnaire page interval at the rejection time
and immediately commits the event and **all closed buffered participant events**
atomically to `unfinished_<run_id>`, not `raw_<run_id>`, before acknowledging the
screen-out redirect. This includes existing verification (with captured
`prolific_id` where available), study-start, consent and closed page records.
No visit to the screen-out page is required for this initial archive. Later
page transitions append newly closed events; the current open page visit remains
withheld. Retry/double-click/concurrent requests keep the original outcome and
opaque event ID, skip already committed IDs, allocate no room, and append no
duplicate screen-out. A failed write returns HTTP **503**, retains the in-memory
buffer for retry, and does not acknowledge successful archival. Restart before a
successful commit can still lose buffered data; committed records survive but do
not restore a live participant session.

Derived participant JSON and CSV from `export-study --unfinished` include this
unpaired participant even when there is no `room_paired` event. They add:

| Export field | Type | Source / meaning |
| --- | --- | --- |
| `screened_out` | nullable boolean | `true` only for an explicit `screened_out` event; never inferred `false`. |
| `screened_out_at` | nullable UTC ISO 8601 timestamp | The event's server `occurred_at`, with an explicit UTC offset. |
| `screenout_reason` | nullable string | Event `reason` (`travel_eligibility`). |
| `screening_visited_city_count` | nullable integer | Event `visited_city_count`; not recomputed from other events. |
| `screening_not_visited_city_count` | nullable integer | Event `not_visited_city_count`; not recomputed from other events. |

Without an explicit screen-out event, **all five fields remain JSON `null` / CSV
blank**, including older runs and eligible or completed participants. CSV renders
an explicit `true` as `True`. Screen-out answers populate the normal per-city
`screening_<city_id>_visited` and `screening_<city_id>_familiarity` columns. JSON
`screening` contains the recorded `version`, `submitted_at` (server event time),
and `answers` array (`city_id`, `visited`, `familiarity`); no `submission_id` or
`claim_order` is invented. Eligible screening JSON retains its existing submission
ID and sampled claim order. Without a screening event, `screening` remains null.

For an unpaired screen-out, room ID/code, role, condition and completion time stay
null; no room object, dialogue CSV row or per-room file is fabricated. A screen-out
alone leaves `departure_status`, `termination_reason` and
`departed_participant_id` null: those still derive **only** from explicit
message-timeout `study_terminated` events, never from travel ineligibility.
Normal and unfinished exports remain separate; direct table exports retain the
same columns and carry the new payload in `event_data`.

`prolific_id` still comes only from the participant's existing
`human_verification_completed` event, including a valid ID captured before
verification completed; if absent there, it stays null/blank. It is not copied
into `screened_out`, invented, authenticated, or an assurance of payment. Travel
answers, familiarity, outcome and any existing Prolific identifier are private
research data in the existing database/private export paths, not browser cookies,
partner responses, logs or metadata. No extra external identifier, challenge
token or secret is recorded. Compensation remains externally administered; these
records do not guarantee payment or determine compensation eligibility.

The screen-out contract introduced protocol **dialogue_v8** with raw schema **1**, retaining
the existing immutable configuration, ordered cities, screening version and
participant-material snapshots. No new metadata field or configuration is needed.
Pre-v8 runs retain their original labels and data; no historical screen-outs,
answers, counts, timestamps or Prolific IDs are backfilled.

### Dialogue inappropriate-content reports (`dialogue_v3`)

`dialogue_report_recorded` records whether a participant reported inappropriate content
in a particular dialogue. Its existing top-level raw columns have these meanings:

| Field | Type | Meaning |
| --- | --- | --- |
| `event_id` | string | Opaque server-generated unique event ID. |
| `participant_id` | string | Server-issued stable ID of the participant whose report status is recorded. |
| `room_id` | string | Server-issued opaque ID of that participant's room. |
| `room_code` | string | Server-assigned code of that room. |
| `dialogue_number` | integer | Server-assigned dialogue number within the room. |
| `occurred_at` | UTC ISO 8601 timestamp | Server time when the report click or interviewer Continue is accepted. |
| `event_data.report_inappropriate` | boolean | `true` for an accepted report click; explicit `false` at interviewer Continue if this participant has not reported. |
| `event_data.role` | string | That participant's server-assigned role: `interviewer` or `interviewee`. |

`event_data` contains exactly `report_inappropriate` and `role`; `turn_number` and
interval fields do not apply. `study_run_id` still comes from the raw table default.
A `true` event is buffered immediately on an accepted report-button click, not
deferred until Continue. When the interviewer successfully selects Continue, the
server buffers `false` separately for each participant who has not reported. It
does not infer or record `false` for an unfinished or uncontinued dialogue. There is
at most one event per participant per dialogue, and exactly one for each participant
once that dialogue is continued: retries, double-clicks and concurrent requests do
not duplicate the event or overwrite a recorded `true` with `false`.

The event contains no report text, reason, additional external identifier, or new
participant-identifying information. Identity, role, dialogue and time come from
validated server state, not browser claims. Report status is private research data;
the partner does not receive it, and it does not change feedback, truth disclosure,
turn order, or condition behavior. The event stays in the existing in-memory
`raw_events` buffer until normal feedback persistence or, under `dialogue_v4`,
termination persistence to the separate unfinished table. An accepted report click
alone is not an immediate durable write; restarting before persistence can lose it.
The report contract introduces no top-level raw-table schema change.

Each dialogue object in room JSON (including combined and per-room JSON exports) and
each room CSV row adds `interviewer_report_inappropriate` and
`interviewee_report_inappropriate`. Each is a nullable boolean for the named
participant: `true` means an explicit report event, `false` means an explicit
no-report event at accepted Continue. CSV writes these as `True` / `False`.
The export matches explicit events by room ID/code, dialogue number and the stable
participant identity from `room_paired`; a supplied role label alone is insufficient.
Without a matching boolean event, JSON contains `null` and CSV a blank cell, never
an inferred `false`. This includes legacy runs without report events and incomplete
sessions; a recorded `true` can still be exported for an uncontinued dialogue if its
buffer was persisted through normal feedback or unfinished termination. Raw/metadata table exports keep their
existing columns and retain report values inside `event_data`.

### Message inactivity and unfinished pairs (`dialogue_v4`)

Effective settings come from `message_timeouts` in [config/study_test.json](config/study_test.json):

| Setting | Default seconds | Server behavior |
| --- | --- | --- |
| `message_seconds` | 30 | Time to send on the participant's actionable writing turn. |
| `confirmation_seconds` | 10 | Time to answer the presence prompt after the writing deadline. |
| `extension_seconds` | 20 | Extra writing time from the first accepted Yes. |

Each value must be a finite numeric **whole number of seconds from 1 to 86400**;
integral JSON numbers such as `30.0` are normalized to integers. Booleans, null,
strings, fractions, zero, negatives, non-finite numbers, unknown keys and non-object
settings fail configuration loading. Omitted keys (or the omitted object in older
config files) acquire defaults in the effective configuration and **new** metadata
snapshots; existing saved metadata is never rewritten. These settings are used by
the server loader at startup, with no additional environment settings. The snapshot
also retains the source path and full source text of
[app/templates/unfinished_study_ended.html](app/templates/unfinished_study_ended.html),
alongside the existing participant materials and unchanged role-instruction sources.

Only actionable message-writing turns count. Partner waiting, question categories,
heat ratings, and judgements do not count as writing time. Refresh/polling do not
reset deadlines. The server's monotonic clock enforces deadlines, advancing from
the original deadline even if polling is late; persisted action times are server UTC.
Yes grants one extension; No, an unanswered prompt, or an expired extension ends the
pair. Browser typing/drafts are not recorded by this change; accepted `message_sent`
events still contain their normal message text. Conditions share the same behavior.

The added events use existing top-level columns: `participant_id` (stable server ID
of the actor/status owner), `room_id` and `room_code` (server room identity),
`dialogue_number` and `turn_number` (integers locating the writing turn), and
`occurred_at` (server UTC timestamp). They have opaque unique `event_id` values;
`study_run_id` comes from the chosen table default. Interval columns are null.

| Event | When recorded | `event_data` fields and types |
| --- | --- | --- |
| `message_timeout_prompted` | Server observes the writing deadline and enters confirmation. | `role`: `interviewer` or `interviewee`; `turn_id`: opaque string identifying this writing turn. |
| `message_presence_confirmed` | Server accepts the writing participant's response before the confirmation deadline. | `role`, `turn_id`: as above; `present`: boolean (`true` for Yes, `false` for No). |
| `study_terminated` | Once for **each** participant when the pair is terminated. | `departure_status`: `left` for the writing participant, `partner_left` for the other; `reason`: `declined`, `confirmation_timeout`, or `extension_timeout`; `departed_participant_id`: stable server ID of the departing writer; `role`: status owner's server-assigned role. |

These events contain no message draft or new external identifier. A successful pair
can legitimately have prompt and Yes events in its normal raw table. A termination
instead writes both participants' accumulated participant and room buffers together,
atomically, to `unfinished_<run_id>` without writing them into the normal raw table.
The background sweeper detects timeouts even when both browser tabs are closed.
Persistence failures remain retryable and do not discard buffers; a restart before
detection or a successful commit can still lose active data. Already committed rows
survive restart, but later navigation still depends on the in-memory session/room.

Unfinished writes are strictly append-only: retries skip existing `event_id` values,
never update them. Only closed page-interval snapshots are submitted; later exit,
debriefing and handoff events append to this same table. This does **not** change the
normal raw writer's existing interval-closure behavior. The remaining participant
gets an explanation, debriefing, then the regular Prolific route. Their
`study_completed` event retains the normal payload `handoff_initiated: true`
(boolean) and server study start/end/duration interval; it means handoff was initiated,
not that ten dialogues finished or payment occurred. The departing participant sees
the separate non-compensation message. These are recorded departure/routing statuses,
**not automated payment or compensation eligibility decisions**; payment is administered
externally. No `compensation_eligible` field is derived.

Participant CSV and JSON add three nullable fields from that participant's explicit
`study_terminated` event: `departure_status` (string), `termination_reason` (string,
copied from `reason`), and `departed_participant_id` (stable server ID string).
Older runs and participants without termination events export blank CSV cells / JSON
`null`, never inferred outcomes. Each affected dialogue JSON adds `terminations`,
an array containing each participant's `participant_id`, `occurred_at`, and the four
termination payload fields; unaffected dialogues have an empty array. Unfinished
room exports include started but incomplete dialogues; missing messages, ratings,
judgements and durations remain blank/null, not invented completion outcomes.

Both export commands accept **`--unfinished`**:

- `flask --app server export-study-tables --run-id test --unfinished --output /var/lib/study2/exports/unfinished-tables`
	selects only `unfinished_test` plus shared `metadata_test`, writing those table
	names as CSV/JSON. Without the flag it still selects `raw_test` and metadata only.
- `flask --app server export-study --run-id test --unfinished --output /var/lib/study2/exports`
	reconstructs the same participant/room format from unfinished events only. Names
	start with `unfinished_participants_`, `unfinished_rooms_`, `unfinished_complete_`,
	and `unfinished_room_`, followed by the normal run/room IDs and timestamp, so normal
	exports are not overwritten or mixed. Existing normal export names are unchanged.

A missing selected event table produces a clear error, never a fallback to the other
store. Commands report counts, not event contents. Both modes retain private directory
and file permissions (0700/0600) and refuse output inside the public static directory.
The Python helpers `export_run_tables`, `export_raw_study`, and `_read_events` accept
the optional keyword `unfinished=True`; their defaults preserve normal behavior.
`persist_unfinished_raw_events(engine, run_id, events)` returns the number of new
rows committed in its atomic batch, returning zero for a duplicate-only retry.

#### New runs only

Start a fresh run ID with `dialogue_v9` for the current protocol. Existing runs are not
migrated: `init-study-run` refuses partial table sets and changed immutable metadata,
leaving existing data untouched. Older runs remain exportable through the normal
export commands. New runs create all three tables together.

### Configurable phases and attention checks (`dialogue_v6`)

#### Configuration and participant flow

Edit [config/study_test.json](config/study_test.json), the same configuration supplied
to the runtime and fresh-run initializer:

- `dialogue_count` must remain **10**. Screening still requires at least five visited
	and five unvisited cities and selects five of each; neither eligibility nor claim
	balance changes.
- `questions_per_dialogue` is a required positive integer **N**, enforced by the
	server and used by the dialogue UI/instructions. Ten is the current default, not
	a fixed export or runtime limit.
- `phases` is a required nonempty ordered array. Every item has a unique lowercase
	`id` (at most 64 characters), positive integer `dialogue_count`,
	`announcement` mapping every configured condition to nonempty text, `feedback`
	mapping every configured condition to a boolean, and boolean `attention_check`.
	Counts **must sum to 10**. Defaults are baseline **2**, training **6**, final **2**.
	Announcements describe “a few” dialogues; no batch counts are shown to participants.
- `condition_allocation.conditions.<condition>.feedback_enabled` is the general
	boolean switch. Effective feedback is this switch **AND** the current phase's
	`feedback.<condition>`. Defaults allow feedback only in the feedback condition's
	training phase. Correctness is delivered only to the interviewer after judgement
	when both switches allow it, never to the control participant or interviewee.
- `attention_check.prompt` is configurable nonempty text, currently exactly
	“Which city was the last conversation about?”.
	`attention_check.distractor_city_ids` configures the multiple-choice distractor
	pool and must list at least **five unique** IDs from
	[config/city_candidates.json](config/city_candidates.json). The default lists all
	**20** screening cities. Five pool IDs guarantee four distractors even if the
	correct city belongs to the pool. For each enabled check, the server excludes
	the actual final claim's city from the pool, randomly samples **four distinct**
	distractors without replacement, adds the correct city exactly once, and shuffles
	the final **five** options. Sampling happens once per gate; both roles see the
	same saved options in the same order, unchanged by refreshes, polling or retries.
	A custom pool omitting the correct city still produces exactly five options.

The first announcement appears within role instructions; both participants acknowledge
it with their existing **I'm ready** click, without an additional page.
After each phase, both answer its attention check if enabled. A wrong answer is
recorded but never blocks continuation or displays an outcome. Earlier checks require
both submissions, followed by both acknowledging the next announcement. The final
optional check and feedback questionnaire are independent per role under `dialogue_v7`
(see below). Disabled checks create no answer records. Message-writing
deadlines do not run during these gates. Missing new phase/question/attention settings
are rejected by the loader, not supplied by runtime fallback configuration.

Metadata already snapshots the full ordered phase settings, general and per-phase
feedback switches, attention prompt/pool, question count, candidate cities and
participant materials, including source/text for
[app/templates/study_phase.html](app/templates/study_phase.html). Configuration or
material edits require a **fresh run ID** and current `dialogue_v9` initialization; do not
migrate/relabel an old run or reset retained data. No deployment/reset is part of
this change. [deploy.sh](deploy.sh) still explicitly initializes with `dialogue_v8`, overriding
the initializer's `dialogue_v9` default, and uses a destructive development reset
(its reset-description comment still names `dialogue_v6`).
The Lead must resolve that version mismatch before collection; never use that reset
for retained data.

The revised prompt and five-option sampling do not change event types, raw fields,
field meanings, timing, identity or export columns. `RAW_TABLE_SCHEMA_VERSION`
remains **1**; that wording/choice-cardinality change alone retained `dialogue_v6`.
The later asynchronous final path below requires `dialogue_v7`. Earlier runs retain their
original prompt/pool snapshots and recorded answers; fresh runs snapshot the new
prompt/pool and display five choices. Changed configuration hashes prevent reuse
of an existing run ID with the revised configuration. The existing raw/export
contract does not record the displayed option list or its order.

#### Raw event fields

All four events use the existing raw columns and opaque `event_id`, server room
identity (`room_id`, `room_code`), and server UTC `occurred_at`. `turn_number` is
null. `phase_index` is **one-based** in the configured phase order.

| Event | When recorded / identity | `event_data` fields and types |
| --- | --- | --- |
| `phase_started` | Once on the first accepted role-readiness click for the initial phase; later phases when the server creates their announcement gate. Room-level (`participant_id` null), `dialogue_number` is the phase's first dialogue. | `phase_id`: string; `phase_index`: integer; `feedback_enabled`: boolean effective general-AND-phase switch. |
| `phase_completed` | Once when the server observes advancement past the phase's last dialogue; before earlier optional checks, but at final interviewer Continue even if the interviewee has already submitted the final check. Room-level (`participant_id` null), `dialogue_number` is that last dialogue. | `phase_id`: string; `phase_index`: integer; `feedback_enabled`: boolean effective switch. |
| `phase_ready` | Accepted role-readiness POST for the initial phase, otherwise announcement POST; once per participant per phase. Stable `participant_id`, `dialogue_number` is the phase's first dialogue. | `phase_id`: string; `phase_index`: integer; `role`: `interviewer` or `interviewee`. |
| `attention_check_submitted` | Accepted check POST, once per participant per enabled phase; stable `participant_id`, `dialogue_number` is the phase's last dialogue. Under `dialogue_v7`, the interviewee's final submission may precede final category, judgement, `dialogue_continued` and `phase_completed`; the interviewer's follows final Continue. | `phase_id`: string; `phase_index`: integer; `role`: string as above; `selected_city_id`: chosen string ID; `correct_city_id`: actual final claim's string city ID; `correct`: boolean comparing those IDs. |

`phase_ready` and `attention_check_submitted` also record `started_at` (server UTC
at the first successful GET of that participant's gate, or role instructions for
initial readiness), `ended_at` and `occurred_at`
(server UTC at accepted POST), and numeric `duration_seconds` (nonnegative elapsed
seconds between those boundaries). Refresh does not reset the start; polling does
not start it. Invalid requests record no accepted action; identical retries do not
duplicate or overwrite accepted responses. Waiting **after** submitting is outside
the action interval. If initial readiness is posted without a rendered role-instruction
GET, its start and duration remain null rather than inventing a duration. Room-level
phase boundaries have null interval fields.

`dialogue_started.event_data` additionally records `phase_id` (string), `phase_index`
(one-based integer), `feedback_enabled` (effective boolean), and
`questions_per_dialogue` (positive integer N). Existing claim/city/truth/role fields
remain unchanged. Generic `page_visit.event_data.page_name` includes `study-phase`;
its page interval is separate from the acknowledgement/answer interval and may
include subsequent waiting. No attention answer/correctness is sent to the partner,
and neither participant is shown attention correctness. Private research exports
retain both chosen and correct city IDs and correctness.

All these events remain buffered with the room and persist through the existing
normal and unfinished paths, with incremental closed-event writes under `dialogue_v7`.
Submitting a check alone adds no immediate durability guarantee before feedback;
restart before persistence can still lose active room data.

#### Asynchronous final completion (`dialogue_v7`)

After their own final answer in dialogue **10** and its final hot/cold rating, the
interviewee immediately leaves the dialogue, without waiting for the interviewer's
final category, judgement or Continue. The interviewer leaves only after judgement
and Continue. Final Continue archives the dialogue in room memory and advances
immediately, with **no countdown**; it still records `dialogue_continued` and closes
the judgement interval. Final `phase_completed` is recorded once at that advancement,
not when the interviewee leaves or submits their check.

If enabled, the final check uses one saved history entry with the same five options
and order for both roles. Each participant submits independently and can then submit
feedback, view debriefing and complete the handoff without waiting for the partner.
If disabled, each proceeds directly to feedback at their own final boundary. Earlier
phase checks, announcements and readiness remain paired. No event fields, identity
rules, CSV columns or correctness disclosure change; the protocol is `dialogue_v7`
and raw schema remains **1**. Existing metadata snapshots already include all relevant
configuration and materials; older runs keep their original version and snapshots.

`_persist_finished_room` incrementally flushes accumulated closed room events and
both participants' closed events. A partner's open `page_visit` or unclosed
`judgement_submitted` interval is not inserted early; it is inserted with its final
`ended_at` and `duration_seconds` after closure. Thus an early finisher's durable
record can coexist with an incomplete partner record, without freezing partner
timing. Final Continue itself is not an unconditional database write: it flushes
when a feedback submission already exists; otherwise the next feedback write saves it.
Database insertion order need not match server event time, because a withheld
judgement can be inserted after events with later `occurred_at` values.

#### Derived export contract

- Participant JSON adds `phase_events` (room `phase_started`/`phase_completed` plus
	that participant's `phase_ready` records) and `attention_checks` (only that
	participant's submissions). Participant CSV adds columns of the same names,
	containing JSON arrays, preserving any number of configured phases without
	fixed phase-specific headers. Room JSON, including combined and per-room files,
	adds both arrays with **both** participants' actions. Each array entry has
	`event_id`, `event_type`, nullable `participant_id`, `room_id`, `room_code`,
	`dialogue_number`, all four timestamp/duration fields, and the event's payload
	fields listed above. Room phase history includes announcements even if no
	dialogue has started, and unfinished checks retain whichever answers exist.
- Final checks are joined by recorded room/dialogue and phase ID/index, not by
	whether `phase_completed`, `dialogue_continued` or the partner's submission exists.
	Each participant's check is retained even when it precedes those events. Histories
	use server event timestamps rather than database insertion order. Partial normal
	and unfinished exports keep recorded checks and leave absent partner check,
	judgement and completion fields null/blank; no missing action is inferred.
- Participant CSV/JSON adds nullable numeric `study_phase_duration_seconds`
	(sum of recorded `study-phase` page intervals),
	`phase_announcement_duration_seconds` (sum of recorded `phase_ready` intervals),
	and `attention_check_duration_seconds` (sum of recorded check intervals), rounded
	to three decimals. The page total is not an alias for the two action totals;
	waiting/navigation can make them differ. No recorded interval means null/blank,
	not an invented zero.
- Each dialogue JSON and wide room CSV row adds nullable `phase_id`, `phase_index`,
	`feedback_enabled`, and `questions_per_dialogue`, copied only from its recorded
	`dialogue_started`, not reconstructed from today's configuration. Dialogue JSON
	also adds `attention_checks`, matching phase ID/index and that dialogue number.
	Thus phase checks appear on the phase's **last dialogue only**.
- Wide CSV adds `interviewer_attention_check_` and `interviewee_attention_check_`
	prefixes, each followed by `selected_city_id`, `correct_city_id`, `correct`,
	`occurred_at`, `started_at`, `ended_at`, and `duration_seconds`. IDs are strings,
	correctness is a nullable boolean, timestamps are server UTC ISO 8601 and duration
	is numeric seconds. Stable identities from `room_paired`, not the action's role
	label alone, select the role columns. Non-check dialogues and missing submissions
	remain blank; explicit wrong answers are `False`, not blank.
- The four existing question/message columns repeat from **1 through N** according
	to the recorded question count, even for an incomplete conversation with no
	messages. A file uses the maximum required width across its dialogues, with
	unique headers. Observed turns beyond the recorded count are retained rather
	than silently dropped. **Legacy raw events only:** when the count is missing,
	width falls back to the maximum observed turn, or 10 if none exist. The fallback
	never fills `questions_per_dialogue` or enables missing runtime configuration.
	Consequently legacy dialogues with fewer than ten observed turns can have fewer
	than ten question groups; analysis should read headers rather than assume width.
- Old data with no phase/check fields exports scalar fields as JSON `null` / CSV
	blank, and histories/check lists as empty arrays (`[]` in CSV). It does not infer
	feedback-disabled, an incorrect answer, a skipped check or a phase assignment.
	Explicit booleans retain their values (`True` / `False` in CSV). Raw-table exports
	need no new columns: event payloads and top-level timing remain intact. Both
	normal and `--unfinished` exports use this same contract; no tables are migrated.

### Future configurability roadmap

The long-term goal is a reusable study skeleton whose validated configuration is the
source of truth for both runtime behavior and the run's metadata snapshot. Current
configuration fields should be audited so each is either actually used by the server
or clearly identified as metadata-only.

- **Condition effects:** General and per-phase feedback switches are now validated settings; extend other condition effects only when approved.
- **Protocol values:** Questions and phases are configurable; total dialogues remain ten with unchanged five/five claim selection. Extend other values only where the study design intends them to vary.
- **Validation and privacy:** Reject unsupported methods or settings at startup, and test that configured behavior is enforced server-side without exposing private condition or participant data.
- **Reproducibility:** Snapshot effective settings and participant-material text for each run so later configuration edits cannot make existing records ambiguous.

#### Export participant and room files from the VPS

This section has five separate data products. Keep them in their own Mac folders:

| Product | What it contains | Mac folder |
| --- | --- | --- |
| Participant/room exports | Readable CSV/JSON derived from `raw_test`; the recommended analysis files | `~/study2-current-exports/` |
| Raw/metadata tables | The event rows and run configuration snapshot, exported directly from SQLite | `~/study2-raw-tables/` |
| Unfinished/metadata tables | Inactivity-ended pairs' event rows and the shared run configuration snapshot | `~/study2-unfinished-tables/` |
| Legacy exports | Older preserved bundles from before the shared export directory | `~/study2-legacy-exports/` |
| SQLite database | The database file itself, not a CSV/JSON export | `~/study2.sqlite` |

All of these files contain private research data. Keep them out of Git and public web
folders. The commands below run on your Mac; enter any SSH passphrase only in the
terminal.

##### Download the latest participant/room export set (recommended)

`export-study` reads `raw_test` and writes a new timestamped set on the VPS each time;
it does not change or clear database rows. Older timestamped sets remain on the VPS.
The commands below transfer only the newest set and replace older generated files in
the dedicated Mac folder. They do not download or delete the legacy archive or touch
the database. The temporary Mac staging folder means existing local exports are kept
until the new set has downloaded successfully.

1. Generate a fresh timestamped set on the VPS:

```sh
ssh root@157.90.127.76 "cd /var/www/study2 && sudo -u www-data env STUDY_RUN_ID=test STUDY_DATABASE_URL=sqlite:////var/lib/study2/study2.sqlite .venv/bin/flask --app server export-study --output /var/lib/study2/exports --run-id test"
```

2. Download only that newest set into the dedicated folder on your Mac:

```sh
set -euo pipefail
mkdir -p -m 700 "$HOME/study2-current-exports"
chmod 700 "$HOME/study2-current-exports"
download_dir=$(mktemp -d "$HOME/study2-export-download.XXXXXX")
trap 'rm -rf "$download_dir"' EXIT

ssh root@157.90.127.76 'set -euo pipefail
export_dir=/var/lib/study2/exports
latest=$(find "$export_dir" -maxdepth 1 -type f -name "participants_test_*.csv" -printf "%f\n" | sort | tail -n 1)
[ -n "$latest" ]
stamp=${latest#participants_test_}
stamp=${stamp%.csv}
find "$export_dir" -maxdepth 1 -type f -name "*_test_${stamp}.*" -printf "%f\0" | tar -C "$export_dir" --null -T - -czf -' \
	| tar -xzf - -C "$download_dir"

latest_file=$(find "$download_dir" -type f -name 'participants_test_*.csv' -print -quit)
if [ -z "$latest_file" ]; then
	echo "No participant export was received; the existing Mac export folder was left unchanged." >&2
	exit 1
fi
stamp=${latest_file##*participants_test_}
stamp=${stamp%.csv}
find "$HOME/study2-current-exports" -type f \( -name 'participants_test_*' -o -name 'rooms_test_*' -o -name 'complete_test_*' -o -name 'room_*_test_*' \) ! -name "*_test_${stamp}.*" -delete
cp "$download_dir"/* "$HOME/study2-current-exports/"
open "$HOME/study2-current-exports"
```

The destination holds one current timestamped set: participant and room CSV/JSON,
the combined JSON, and one JSON file per room. Only older files matching these generated
export names in `study2-current-exports` are removed; unrelated files and all VPS copies
are left alone. To inspect old VPS-generated sets before considering any manual cleanup,
list them without deleting anything:

```sh
ssh root@157.90.127.76 "find /var/lib/study2/exports -maxdepth 1 -type f \( -name 'participants_test_*' -o -name 'rooms_test_*' -o -name 'complete_test_*' -o -name 'room_*_test_*' \) -print"
```

##### Download the preserved legacy exports (optional)

This is a separate archive and is not included in the latest-set download. It is copied
to its own Mac folder; repeating the command overwrites files with the same names there.

```sh
mkdir -p -m 700 "$HOME/study2-legacy-exports"
scp -r "root@157.90.127.76:/var/lib/study2/exports/legacy_test_exports/." "$HOME/study2-legacy-exports/"
open "$HOME/study2-legacy-exports"
```

##### Export the raw and metadata tables (optional)

Run the first command to generate four stable-named files in a private folder on the
VPS. It uses the application's existing database connection, so the VPS does not need
the `sqlite3` command-line program. The command only reads the tables; rerunning it
replaces the same files instead of accumulating timestamped copies. Then run the
remaining commands on your Mac to download those files into their separate folder.

```sh
set -e
umask 077
ssh root@157.90.127.76 "cd /var/www/study2 && sudo -u www-data env STUDY_RUN_ID=test STUDY_DATABASE_URL=sqlite:////var/lib/study2/study2.sqlite .venv/bin/flask --app server export-study-tables --run-id test --output /var/lib/study2/raw-tables"
mkdir -p -m 700 "$HOME/study2-raw-tables"
chmod 700 "$HOME/study2-raw-tables"
scp root@157.90.127.76:/var/lib/study2/raw-tables/raw_test.csv root@157.90.127.76:/var/lib/study2/raw-tables/raw_test.json root@157.90.127.76:/var/lib/study2/raw-tables/metadata_test.csv root@157.90.127.76:/var/lib/study2/raw-tables/metadata_test.json "$HOME/study2-raw-tables/"
chmod 600 "$HOME/study2-raw-tables/raw_test.csv" "$HOME/study2-raw-tables/raw_test.json" "$HOME/study2-raw-tables/metadata_test.csv" "$HOME/study2-raw-tables/metadata_test.json"
open "$HOME/study2-raw-tables"
```

The CSV files contain one table row per record; the JSON files contain arrays of
column-keyed records. For another run, change `--run-id test` and the four source names
to that run's `raw_<run_id>` and `metadata_<run_id>` names.

##### Export and download unfinished tables to your Mac

Run all commands below in your **Mac terminal**. The first generates the unfinished
event-table and metadata CSV/JSON files on the VPS; the remaining commands download
them into a separate private folder and open it in Finder. These commands only read
the database: they do not delete or change study records. Rerunning replaces the
same export files, not database rows.

```sh
set -e
umask 077
ssh root@157.90.127.76 "cd /var/www/study2 && sudo -u www-data env STUDY_RUN_ID=test STUDY_DATABASE_URL=sqlite:////var/lib/study2/study2.sqlite .venv/bin/flask --app server export-study-tables --run-id test --unfinished --output /var/lib/study2/exports/unfinished-tables"
mkdir -p -m 700 "$HOME/study2-unfinished-tables"
chmod 700 "$HOME/study2-unfinished-tables"
scp -r "root@157.90.127.76:/var/lib/study2/exports/unfinished-tables/." "$HOME/study2-unfinished-tables/"
chmod 600 "$HOME/study2-unfinished-tables/unfinished_test.csv" "$HOME/study2-unfinished-tables/unfinished_test.json" "$HOME/study2-unfinished-tables/metadata_test.csv" "$HOME/study2-unfinished-tables/metadata_test.json"
open "$HOME/study2-unfinished-tables"
```

Expected files: `unfinished_test.csv`, `unfinished_test.json`, `metadata_test.csv`,
and `metadata_test.json`. Where recorded, unfinished events include `study_terminated`
records identifying `left` versus `partner_left` and the termination reason, or
unpaired `screened_out` records under `dialogue_v8`. Metadata is the
shared run snapshot, not a separate unfinished configuration. Keep these private
research files outside Git and public web folders.

These commands assume run ID `test`. For another run, change both `STUDY_RUN_ID=test`
and `--run-id test`, and use that run's filenames in the permission command. To obtain
derived participant/room files instead of raw table rows, use `export-study` with
`--unfinished` as described in the unfinished-export section above.

##### Download the SQLite database file (optional)

This copies the database itself; it does not produce CSV/JSON files. If the application
may be writing while the copy runs, use the export commands above instead of copying the
live database file.

```sh
scp root@157.90.127.76:/var/lib/study2/study2.sqlite "$HOME/study2.sqlite"
```

#### Operator checklist

Use this runbook for routine collection/export operations.

1. Initialize run tables (once per run ID).

```sh
ssh root@157.90.127.76 "cd /var/www/study2 && sudo -u www-data env TURNSTILE_ENABLED=true STUDY_RUN_ID=entry_v9 STUDY_DATABASE_URL=sqlite:////var/lib/study2/study2.sqlite .venv/bin/flask --app server init-study-run --run-id entry_v9 --config config/study_test.json --protocol-version dialogue_v9"
```

2. Verify run tables exist.

The `init-study-run` command in step 1 reports whether all three run tables were initialized
or already matched their saved configuration. It refuses to modify partial or mismatched
run metadata.

`entry_v9` is an example **fresh** ID: choose another unused ID if it already exists
with different metadata. Before collecting, the Lead must separately align the
service run ID and deployment initializer without invoking a retained-data reset.
For exports of this run, substitute `entry_v9` for `test` in the earlier commands
and generated filenames; those earlier examples still target the older test run.

3. Generate and download the latest participant/room export set using the steps in
	**Download the latest participant/room export set** above.

4. Download the raw/metadata table files separately if needed, using the commands in
	**Export the raw and metadata tables** above.

5. Run a quick event count sanity check.

The `export-study` command in step 3 prints the participant, room, and dialogue totals
for a quick export sanity check.

## Deployment

Study 2 is deployed from the public Git repository `https://github.com/Lucca878/deceptiveDialogues` to `/var/www/study2` on the Hetzner VPS. It runs as a single Gunicorn worker on `127.0.0.1:8001`. Its systemd unit and Nginx config are in `deploy/study2.service` and `deploy/study2.nginx.conf`.

### Deploy an update

#### One-time environment configuration for verification (manual, not performed here)

[deploy/study2.service](deploy/study2.service) reads the optional systemd environment
file `/etc/study2.env` for the private Turnstile credentials, allowlist, and stable
Flask signing key. Create that file on the server as root-owned, mode **0600**, outside
the checkout, using systemd `NAME=value` syntax (no `export`). Keep private values out
of Git, screenshots, and command history. The service forces `TURNSTILE_ENABLED=true`;
if required verification configuration is absent or invalid, participants receive a
closed 503 response instead of bypassing the challenge. Schedule deployment outside
participant sessions because restarting clears active rooms and chats.

The deployment script installs the unit and reloads systemd. For a manual unit edit,
copy `deploy/study2.service` to `/etc/systemd/system/study2.service`, then run
`systemctl daemon-reload` and restart the service. Check
`systemctl status study2.service --no-pager` without dumping environment secrets.
After later edits to the environment file, restart the service. The unit labels the run
`test` and points SQLite to `/var/lib/study2/study2.sqlite`, outside the checkout. The
unit sets `STUDY_CONFIG_PATH` to `/var/www/study2/config/study_test.json`; this is the
same file passed to `init-study-run` so runtime behavior matches the metadata snapshot.
The deployment script creates the shared database and exports directories and initializes
`raw_test`, `unfinished_test` and `metadata_test` for the `test` run. This is a development reset: every
deployment deletes and recreates all three tables, including all finished and unfinished events, then writes a
fresh metadata snapshot from the current configuration. Do not use this deployment
behavior once research data must be retained; production collection should initialize
a fresh run ID instead. This deployment also removes the old
`/var/lib/study2/test/study2-test.sqlite` database and its SQLite sidecars. Running
locally without `STUDY_DATABASE_URL` uses ephemeral
in-memory SQLite; it creates no persistent local database file. The database file is
runtime data and is not committed. The database contains only run-specific raw event and metadata tables. Feedback and handoff
recording is implemented. No production keys or configuration are supplied by this repo.

First, test the change locally, then commit and push it to the `main` branch.
From the repository root on your Mac, run:

```bash
sh deploy.sh
```

The script connects to the VPS over SSH, pulls the latest changes in `/var/www/study2`,
installs the updated systemd unit and dependencies, builds the frontend, initializes
the TEST run tables with a full development reset, restarts
`study2.service`, and displays its status.
It stops if a command fails. SSH access to `root@157.90.127.76` is required;
enter any SSH password or key passphrase directly in your terminal if prompted.
Restarting clears all active rooms and chats. After deployment, check the site at
<https://lpstudies.net>.

### Switch which study `lpstudies.net` serves

Study 1 is at `/var/www/study1`; study 2 is at `/var/www/study2`. Both deployments remain on the server. To serve study 2 at the domain root:

```bash
ln -sfn /etc/nginx/sites-available/lpstudies-study2 /etc/nginx/sites-enabled/lpstudies
nginx -t && systemctl reload nginx
```

To switch back to study 1:

```bash
ln -sfn /etc/nginx/sites-available/lpstudies /etc/nginx/sites-enabled/lpstudies
nginx -t && systemctl reload nginx
```

The room and message state is in process memory, so the one-worker service is intentional for this prototype. Restarting it clears active rooms and chats. This is suitable for an online technical test, not a real participant collection run until persistent storage and production participant authentication are added.