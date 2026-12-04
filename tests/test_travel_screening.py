from copy import deepcopy
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from werkzeug.datastructures import MultiDict
from sqlalchemy import MetaData, Table, select

import server
from city_candidates import load_candidate_cities
from screening_fixtures import assert_initial_phase_acknowledged, isolate_screening_run


EXPECTED_CITIES = (
    ("liverpool", "Liverpool", "England"),
    ("bristol", "Bristol", "England"),
    ("leicester", "Leicester", "England"),
    ("coventry", "Coventry", "England"),
    ("wakefield", "Wakefield", "England"),
    ("nottingham", "Nottingham", "England"),
    ("newcastle-upon-tyne", "Newcastle upon Tyne", "England"),
    ("doncaster", "Doncaster", "England"),
    ("milton-keynes", "Milton Keynes", "England"),
    ("salford", "Salford", "England"),
    ("sunderland", "Sunderland", "England"),
    ("brighton-and-hove", "Brighton and Hove", "England"),
    ("wolverhampton", "Wolverhampton", "England"),
    ("kingston-upon-hull", "Kingston upon Hull", "England"),
    ("plymouth", "Plymouth", "England"),
    ("derby", "Derby", "England"),
    ("stoke-on-trent", "Stoke-on-Trent", "England"),
    ("southampton", "Southampton", "England"),
    ("peterborough", "Peterborough", "England"),
    ("westminster", "Westminster", "England"),
)


class FormParser(HTMLParser):
    def __init__(self, response):
        super().__init__()
        self.inputs = []
        self.headings = []
        self.scripts = []
        self.forms = []
        self.buttons = []
        self.structure = []
        self.feed(response.get_data(as_text=True))

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.structure.append((tag, attrs))
        if tag == "input":
            self.inputs.append(attrs)
        if tag == "h2":
            self.headings.append(attrs.get("id"))
        if tag == "script":
            self.scripts.append(attrs)
        if tag == "form":
            self.forms.append(attrs)
        if tag == "button":
            self.buttons.append(attrs)

    def handle_endtag(self, tag):
        self.structure.append((f"/{tag}", {}))


class TravelScreeningTests(unittest.TestCase):
    def setUp(self):
        config = patch.dict(server.app.config, TURNSTILE_ENABLED=False, TIMEOUT_SWEEPER_ENABLED=False)
        config.start()
        self.addCleanup(config.stop)
        self.engine = isolate_screening_run(self)
        network = patch("server.urlopen", side_effect=AssertionError("Unexpected network call"))
        self.urlopen = network.start()
        self.addCleanup(network.stop)
        self.client = server.app.test_client()
        with server.rooms_lock:
            server.rooms.clear()
            server.screening_submissions.clear()
            server.study_sessions.clear()

    def tearDown(self):
        with server.rooms_lock:
            server.rooms.clear()
            server.screening_submissions.clear()
            server.study_sessions.clear()

    def assert_redirect(self, response, path):
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], path)

    def accept_consent(self, destination="/travel-intro"):
        self.assert_redirect(self.client.post("/consent", data={"decision": "accept"}), destination)

    def begin_screening(self):
        self.accept_consent()
        self.assert_redirect(self.client.post("/travel-intro"), "/travel-cities")

    def answers(self, yes_count=5, rating="4"):
        data = {}
        for index, (city_id, _, _) in enumerate(EXPECTED_CITIES):
            data[f"visited_{city_id}"] = "yes" if index < yes_count else "no"
            data[f"familiarity_{city_id}"] = rating
        return data

    def assert_all_gates_blocked(self, destination):
        for path in ("/room", "/dialogue", "/role-instructions", "/study-phase"):
            self.assert_redirect(self.client.get(path), destination)
        self.assert_redirect(self.client.post("/role-instructions"), destination)
        self.assert_redirect(self.client.post("/study-phase"), destination)
        for method, path in (
            ("POST", "/api/rooms"),
            ("GET", "/api/study-phase"),
            ("GET", "/api/rooms/ROOM01?room_participant_id=test"),
            ("POST", "/api/rooms/ROOM01/messages"),
            ("GET", "/api/rooms/ROOM01/messages?room_participant_id=test"),
            ("POST", "/api/rooms/ROOM01/typing"),
            ("POST", "/api/rooms/ROOM01/report-inappropriate"),
        ):
            with self.subTest(method=method, path=path):
                response = self.client.open(path, method=method, json={"room_participant_id": "test", "text": "Hello", "dialogue_number": 1})
                self.assertEqual(response.status_code, 403)
                self.assertIn("error", response.get_json())
        self.assertEqual(server.rooms, {})

    def test_consent_has_native_collapsed_information_letter_before_consent_and_decisions(self):
        response = self.client.get("/consent")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        form = FormParser(response)
        details = [(index, attrs) for index, (tag, attrs) in enumerate(form.structure) if tag == "details"]
        self.assertEqual(len(details), 1)
        details_start, attributes = details[0]
        self.assertNotIn("open", attributes)
        self.assertEqual(form.structure[details_start + 1][0], "summary")
        self.assertEqual(sum(tag == "summary" for tag, _ in form.structure), 1)
        self.assertRegex(html, r"<summary\b[^>]*>\s*Information letter\s*</summary>")
        details_end = form.structure.index(("/details", {}))
        consent_start = next(index for index, (tag, attrs) in enumerate(form.structure)
                             if tag == "div" and "consent-content" in attrs.get("class", "").split())
        form_start = next(index for index, (tag, _) in enumerate(form.structure) if tag == "form")
        self.assertLess(details_start, details_end)
        self.assertLess(details_end, consent_start)
        self.assertLess(consent_start, form_start)
        original_consent = Path("app/templates/participant_materials/consent.html").read_text(encoding="utf-8").strip()
        self.assertIn(original_consent, html[html.index("</details>"):html.index("<form")])
        self.assertEqual(len(form.forms), 1)
        self.assertEqual(form.forms[0]["method"].lower(), "post")
        self.assertEqual(form.forms[0]["action"], "/consent")
        self.assertEqual([(button["type"], button["name"], button["value"]) for button in form.buttons], [
            ("submit", "decision", "accept"), ("submit", "decision", "deny"),
        ])
        self.assertRegex(html, r'value="accept">\s*Agree\s*</button>')
        self.assertRegex(html, r'value="deny">\s*Deny\s*</button>')
        self.assertEqual(form.inputs, [])
        self.assertEqual(form.scripts, [])
        with self.client.session_transaction() as browser_session:
            self.assertNotIn("consent_accepted", browser_session)
            participant_id = browser_session["participant_id"]
        self.assertFalse(any(event["event_type"] == "consent_decided"
                             for event in server.study_sessions[participant_id]["raw_events"]))

    def test_information_letter_body_and_contact_links_are_rendered_inside_disclosure(self):
        html = self.client.get("/consent").get_data(as_text=True)
        letter = html[html.index("</summary>") + len("</summary>"):html.index("</details>")]
        source = Path("app/templates/participant_materials/information_letter.html").read_text(encoding="utf-8")
        self.assertIn(source.strip(), letter)
        for heading in (
            "THE DECEPTION GAME", "Researchers", "Introduction", "WHAT IS THIS STUDY ABOUT?",
            "Purpose", "Background", "Nature and duration of the study",
            "WHAT DOES PARTICIPATION IN THIS STUDY INVOLVE?", "Contents",
            "Potential negative consequences of participation", "PARTICIPATION INFORMATION",
            "Voluntariness of participation", "For personal data: What rights do I have?",
            "Confidentiality", "Reward/Reimbursement", "Research Data Management Policy",
            "Data processing", "Ethical Approval", "Participation", "Contact",
        ):
            with self.subTest(heading=heading):
                self.assertTrue(any(f"<h{level}>{heading}</h{level}>" in letter for level in (2, 3, 4)))
        for text in (
            "will take ca. 30 minutes", "4.50 pounds", "hourly payment of 9 pounds",
            "right to withdraw your data within 7 days", "TSB_RP2905",
            "statistical software", "non-scientific purposes by other parties",
        ):
            self.assertIn(text, letter)
        retention = "The anonymized research data will be stored safely for a period of 10 years."
        self.assertEqual(letter.count(retention), 2)
        self.assertIn(f"{retention} {retention}", letter)
        self.assertIn('<a href="http://www.tilburguniversity.edu/privacy">www.tilburguniversity.edu/privacy</a>', letter)
        contact_link = '<a href="mailto:Bennett.Kleinberg@tilburguniversity.edu">Bennett.Kleinberg@tilburguniversity.edu</a>'
        self.assertEqual(letter.count(contact_link), 2)
        # The approved body ends at Contact, without unrelated document footer titles.
        self.assertTrue(source.rstrip().endswith(f"{contact_link}</p>"))

    def test_information_letter_renders_configured_snapshot_and_escapes_participant_data(self):
        marker = '<section id="configured-letter">Snapshot marker: {{ session["letter_test_value"] }}</section>'
        with self.client.session_transaction() as browser_session:
            browser_session["letter_test_value"] = '<img src=x onerror="alert(1)"> & participant'
        material = server.STUDY_CONFIGURATION["participant_materials"]["information_letter"]
        # Leave the source pointing at the real letter: only the loaded text changes.
        with patch.dict(material, text=marker):
            response = self.client.get("/consent")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        letter = html[html.index("</summary>"):html.index("</details>")]
        self.assertIn('<section id="configured-letter">Snapshot marker:', letter)
        self.assertIn('&lt;img src=x onerror=&#34;alert(1)&#34;&gt; &amp; participant', letter)
        self.assertNotIn("<img", html)
        self.assertNotIn("{{ session", html)
        self.assertNotIn("Research Data Management Policy", letter)

    def test_consent_decisions_need_no_letter_acknowledgement_and_keep_existing_behavior(self):
        for decision in ("accept", "deny", "invalid", None):
            with self.subTest(decision=decision):
                self.client = server.app.test_client()
                self.assertEqual(self.client.get("/consent").status_code, 200)
                data = {} if decision is None else {"decision": decision}
                response = self.client.post("/consent", data=data)
                with self.client.session_transaction() as browser_session:
                    participant_id = browser_session["participant_id"]
                    self.assertEqual(browser_session.get("consent_accepted", False), decision == "accept")
                events = [event for event in server.study_sessions[participant_id]["raw_events"]
                          if event["event_type"] == "consent_decided"]
                if decision == "accept":
                    self.assert_redirect(response, "/travel-intro")
                    self.assertEqual([event["event_data"] for event in events], [{"decision": "accept"}])
                    self.accept_consent()
                    self.assertEqual(len([event for event in server.study_sessions[participant_id]["raw_events"]
                                          if event["event_type"] == "consent_decided"]), 1)
                else:
                    self.assertEqual(response.status_code, 200 if decision == "deny" else 400)
                    self.assertEqual(events, [])
                    self.assert_redirect(self.client.get("/travel-intro"), "/consent")

    def test_exact_city_ids_names_order_and_complete_rendered_form(self):
        self.assertEqual(server.CANDIDATE_CITIES, EXPECTED_CITIES)
        self.begin_screening()
        response = self.client.get("/travel-cities")
        self.assertEqual(response.status_code, 200)
        form = FormParser(response)
        self.assertEqual(form.headings, [f"candidate-{city_id}" for city_id, _, _ in EXPECTED_CITIES])
        self.assertEqual(len(form.inputs), 180)
        self.assertEqual(len({entry["id"] for entry in form.inputs}), 180)
        self.assertEqual({entry["name"] for entry in form.inputs}, set(self.answers()))
        self.assertTrue(all(entry["type"] == "radio" and "required" in entry for entry in form.inputs))
        self.assertFalse(any("checked" in entry for entry in form.inputs))
        self.assertEqual(form.scripts, [])
        for city_id, name, country in EXPECTED_CITIES:
            self.assertIn(f">{name}, {country}</h2>", response.get_data(as_text=True))
            for field, options in (("visited", ["yes", "no"]), ("familiarity", list("1234567"))):
                self.assertEqual([entry["value"] for entry in form.inputs if entry["name"] == f"{field}_{city_id}"], options)
        self.assertIn(b"past 3 years", response.data)

    def test_empty_country_renders_city_without_comma(self):
        self.begin_screening()
        with patch.object(server, "CANDIDATE_CITIES", (("liverpool", "Liverpool", ""),)):
            response = self.client.get("/travel-cities")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'>Liverpool</h2>', response.data)
        self.assertNotIn(b'>Liverpool,', response.data)

    def test_city_loader_accepts_empty_country_and_trims_labels(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "cities.json"
            for country, expected in (("", ""), ("   ", ""), (" England ", "England")):
                with self.subTest(country=country):
                    path.write_text(json.dumps([{"id": "liverpool", "name": " Liverpool ", "country": country}]), encoding="utf-8")
                    self.assertEqual(load_candidate_cities(path), (("liverpool", "Liverpool", expected),))

    def test_city_loader_still_rejects_invalid_country_types_and_empty_names(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "cities.json"
            for overrides in ({"country": None}, {"country": 1}, {"name": " "}):
                with self.subTest(overrides=overrides):
                    path.write_text(json.dumps([{"id": "liverpool", "name": "Liverpool", "country": "", **overrides}]), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        load_candidate_cities(path)

    def test_get_refresh_is_stable_and_stores_no_city_selection(self):
        self.begin_screening()
        self.assertEqual(self.client.get("/travel-cities").data, self.client.get("/travel-cities").data)
        with self.client.session_transaction() as browser_session:
            self.assertEqual(
                set(browser_session),
                {"consent_accepted", "consent_accepted_at", "participant_id", "study_started_at", "travel_intro_seen"},
            )
            self.assertEqual(len(browser_session["participant_id"]), 32)
            self.assertIsNotNone(datetime.fromisoformat(browser_session["study_started_at"]))
            self.assertIsNotNone(datetime.fromisoformat(browser_session["consent_accepted_at"]))

    def test_legacy_study_session_cookie_key_migrates_without_changing_identity(self):
        legacy_participant_id = "a" * 32
        with self.client.session_transaction() as browser_session:
            browser_session["study_session_id"] = legacy_participant_id

        self.assertEqual(self.client.get("/").status_code, 200)

        with self.client.session_transaction() as browser_session:
            self.assertEqual(browser_session["participant_id"], legacy_participant_id)
            self.assertNotIn("study_session_id", browser_session)
        self.assertIn(legacy_participant_id, server.study_sessions)

    def test_consent_and_intro_are_required_for_get_post_and_all_gates(self):
        for method, path in (("GET", "/travel-intro"), ("POST", "/travel-intro"), ("GET", "/travel-cities"), ("POST", "/travel-cities")):
            self.assert_redirect(self.client.open(path, method=method, data=self.answers()), "/consent")
        self.assert_all_gates_blocked("/consent")
        self.accept_consent()
        for method in ("GET", "POST"):
            self.assert_redirect(self.client.open("/travel-cities", method=method, data=self.answers()), "/travel-intro")
        self.assert_all_gates_blocked("/travel-intro")
        self.assertEqual(self.client.get("/travel-intro").status_code, 200)
        self.assert_redirect(self.client.get("/travel-cities"), "/travel-intro")

    def test_yes_count_boundaries_and_only_opaque_answer_reference_in_session(self):
        for yes_count in (0, 4, 5, 15, 16, 20):
            with self.subTest(yes_count=yes_count):
                self.client = server.app.test_client()
                self.begin_screening()
                eligible = 5 <= yes_count <= 15
                with server.rooms_lock:
                    before_count = len(server.screening_submissions)
                response = self.client.post("/travel-cities", data=self.answers(yes_count))
                self.assert_redirect(response, "/instructions" if eligible else "/screened-out-cities")
                with self.client.session_transaction() as browser_session:
                    expected = {"consent_accepted": True, "travel_intro_seen": True}
                    expected.update({
                        "participant_id": browser_session["participant_id"],
                        "study_started_at": browser_session["study_started_at"],
                        "consent_accepted_at": browser_session["consent_accepted_at"],
                    })
                    expected.update({"travel_screening_complete": server.SCREENING_VERSION} if eligible else {"travel_screened_out": True})
                    if eligible:
                        expected["screening_submission_id"] = browser_session["screening_submission_id"]
                    self.assertEqual(dict(browser_session), expected)
                with server.rooms_lock:
                    self.assertEqual(len(server.screening_submissions), before_count + int(eligible))
                if eligible:
                    self.assert_all_gates_blocked("/instructions")
                else:
                    self.assert_all_gates_blocked("/screened-out-cities")

    def test_every_familiarity_rating_is_valid_and_does_not_change_eligibility(self):
        for rating in map(str, range(1, 8)):
            for yes_count in (4, 5, 15, 16):
                with self.subTest(rating=rating, yes_count=yes_count):
                    self.client = server.app.test_client()
                    self.begin_screening()
                    self.assert_redirect(self.client.post("/travel-cities", data=self.answers(yes_count, rating)), "/instructions" if 5 <= yes_count <= 15 else "/screened-out-cities")

    def test_invalid_or_missing_fields_return_400_preserve_selections_and_do_not_screen_out(self):
        for field in ("visited", "familiarity"):
            for invalid in (None, "", "8", "invalid"):
                for yes_count in (0, 5, 20):
                    with self.subTest(field=field, invalid=invalid, yes_count=yes_count):
                        self.client = server.app.test_client()
                        self.begin_screening()
                        data = self.answers(yes_count)
                        key = f"{field}_westminster"
                        if invalid is None:
                            del data[key]
                        else:
                            data[key] = invalid
                        with server.rooms_lock:
                            before = deepcopy(server.screening_submissions)
                        response = self.client.post("/travel-cities", data=data)
                        self.assertEqual(response.status_code, 400)
                        with server.rooms_lock:
                            self.assertEqual(server.screening_submissions, before)
                        checked = {entry["name"]: entry["value"] for entry in FormParser(response).inputs if "checked" in entry}
                        self.assertEqual(checked, {name: value for name, value in data.items() if name != key})
                        with self.client.session_transaction() as browser_session:
                            self.assertEqual(
                                set(browser_session),
                                {"consent_accepted", "consent_accepted_at", "participant_id", "study_started_at", "travel_intro_seen"},
                            )
                        self.assert_all_gates_blocked("/travel-intro")
                        self.assert_redirect(self.client.post("/travel-cities", data=self.answers()), "/instructions")

    def test_all_missing_fields_report_errors_before_eligibility(self):
        self.begin_screening()
        response = self.client.post("/travel-cities", data={})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data.count(b"Please choose Yes or No."), 20)
        self.assertEqual(response.data.count(b"Please choose a rating from 1 to 7."), 20)
        self.assertEqual(self.client.get("/travel-cities").status_code, 200)

    def test_duplicate_field_values_are_rejected(self):
        self.begin_screening()
        for key in ("visited_liverpool", "familiarity_liverpool"):
            data = MultiDict(self.answers())
            data.add(key, data[key])
            self.assertEqual(self.client.post("/travel-cities", data=data).status_code, 400)
        with server.rooms_lock:
            self.assertEqual(server.screening_submissions, {})

    def retained(self, client=None):
        client = client or self.client
        with client.session_transaction() as browser_session:
            submission_id = browser_session["screening_submission_id"]
        with server.rooms_lock:
            return submission_id, deepcopy(server.screening_submissions[submission_id])

    def test_retained_canonical_answers_server_utc_timestamp_and_cookie_privacy(self):
        self.begin_screening()
        answers = self.answers(9)
        for index, (city_id, _, _) in enumerate(EXPECTED_CITIES):
            answers[f"familiarity_{city_id}"] = str(index % 7 + 1)
        before = datetime.now(timezone.utc)
        self.assert_redirect(self.client.post("/travel-cities", data=answers), "/instructions")
        after = datetime.now(timezone.utc)
        submission_id, record = self.retained()
        self.assertRegex(submission_id, r"^[0-9a-f]{64}$")
        self.assertEqual(set(record), {"version", "timestamp", "answers", "order"})
        self.assertEqual(record["version"], server.SCREENING_VERSION)
        timestamp = datetime.fromisoformat(record["timestamp"])
        self.assertEqual(timestamp.tzinfo, timezone.utc)
        self.assertLessEqual(before.replace(microsecond=0), timestamp)
        self.assertLessEqual(timestamp, after)
        self.assertEqual(list(record["answers"]), [city_id for city_id, _, _ in EXPECTED_CITIES])
        self.assertEqual(len(record["order"]), 10)
        self.assertEqual(len(set(record["order"])), 10)
        yes_count = sum(record["answers"][city_id]["visited"] == "yes" for city_id in record["order"])
        no_count = sum(record["answers"][city_id]["visited"] == "no" for city_id in record["order"])
        self.assertEqual(yes_count, 5)
        self.assertEqual(no_count, 5)
        self.assertEqual(record["answers"], {
            city_id: {"visited": answers[f"visited_{city_id}"], "familiarity": int(answers[f"familiarity_{city_id}"])}
            for city_id, _, _ in EXPECTED_CITIES
        })
        # Decode the actual signed cookie, rather than assuming it is encrypted.
        cookie = self.client.get_cookie(server.app.config["SESSION_COOKIE_NAME"])
        decoded = server.app.session_interface.get_signing_serializer(server.app).loads(cookie.value)
        self.assertEqual(decoded, {
            "consent_accepted": True, "travel_intro_seen": True,
            "travel_screening_complete": server.SCREENING_VERSION,
            "screening_submission_id": submission_id,
            "participant_id": decoded["participant_id"],
            "study_started_at": decoded["study_started_at"],
            "consent_accepted_at": decoded["consent_accepted_at"],
        })
        # A consent timestamp is intentionally in the signed session; the screening record's timestamp key is not.
        self.assertNotIn("timestamp", decoded)
        for city_id, _, _ in EXPECTED_CITIES:
            self.assertNotIn(city_id, str(decoded))

    def test_record_and_reference_stable_on_refresh_start_and_reaccept(self):
        self.begin_screening()
        self.client.post("/travel-cities", data=self.answers())
        retained = self.retained()
        self.client.post("/instructions")
        for _ in range(2):
            for path in ("/start", "/consent", "/travel-intro", "/travel-cities", "/instructions", "/room"):
                self.client.get(path)
            for decision in ("accept", "deny", "accept"):
                self.client.post("/consent", data={"decision": decision})
            self.client.post("/travel-cities", data=self.answers(0))
            self.assertEqual(self.retained(), retained)
        with server.rooms_lock:
            self.assertEqual(len(server.screening_submissions), 1)

    def test_client_supplied_private_keys_cannot_select_or_overwrite_records(self):
        self.begin_screening()
        self.client.post("/travel-cities", data=self.answers())
        original_client = self.client
        original_id, original = self.retained()
        self.client = server.app.test_client()
        self.begin_screening()
        malicious = {
            "screening_submission_id": original_id, "submission_id": original_id,
            "timestamp": "2000-01-01T00:00:00+00:00", "version": "forged",
            "travel_screening_complete": server.SCREENING_VERSION,
            "answers": "forged", "truth": "forged", "visited_unknown-city": "yes",
        }
        # A query parameter alone cannot turn synthetic completion into retention.
        with self.client.session_transaction() as browser_session:
            browser_session["travel_screening_complete"] = server.SCREENING_VERSION
        self.assert_redirect(self.client.get(f"/room?screening_submission_id={original_id}"), "/travel-intro")
        response = self.client.post(f"/travel-cities?screening_submission_id={original_id}", data={**self.answers(15, "7"), **malicious})
        self.assert_redirect(response, "/instructions")
        new_id, new_record = self.retained()
        self.assertNotEqual(new_id, original_id)
        self.assertEqual(self.retained(original_client), (original_id, original))
        self.assertEqual(new_record["version"], server.SCREENING_VERSION)
        self.assertNotEqual(new_record["timestamp"], malicious["timestamp"])
        self.assertEqual(new_record["answers"]["westminster"], {"visited": "no", "familiarity": 7})
        self.assertEqual(set(new_record), {"answers", "timestamp", "version", "order"})
        self.assertEqual(len(new_record["order"]), 10)
        self.assertEqual(len(set(new_record["order"])), 10)
        yes_count = sum(new_record["answers"][city_id]["visited"] == "yes" for city_id in new_record["order"])
        no_count = sum(new_record["answers"][city_id]["visited"] == "no" for city_id in new_record["order"])
        self.assertEqual(yes_count, 5)
        self.assertEqual(no_count, 5)
        # Clearing one browser's progress must not clear either private record.
        with self.client.session_transaction() as browser_session:
            browser_session.clear()
        self.client.get("/start")
        with server.rooms_lock:
            self.assertEqual(set(server.screening_submissions), {original_id, new_id})
        self.assertEqual(self.retained(original_client), (original_id, original))

    def test_missing_or_outdated_record_blocks_all_completed_room_and_chat_gates(self):
        for failure in ("no-reference", "missing-record", "record-version", "completion-version"):
            with self.subTest(failure=failure):
                self.client = server.app.test_client()
                self.begin_screening()
                self.client.post("/travel-cities", data=self.answers())
                self.client.post("/instructions")
                submission_id, _ = self.retained()
                with self.client.session_transaction() as browser_session:
                    if failure == "no-reference":
                        browser_session.pop("screening_submission_id")
                    elif failure == "completion-version":
                        browser_session["travel_screening_complete"] = "obsolete"
                with server.rooms_lock:
                    if failure == "missing-record":
                        server.screening_submissions.pop(submission_id)
                    elif failure == "record-version":
                        server.screening_submissions[submission_id]["version"] = "obsolete"
                self.assert_all_gates_blocked("/travel-intro")
                self.assert_redirect(self.client.get("/consent"), "/travel-intro")
                self.accept_consent()
                self.assertEqual(self.client.get("/travel-intro").status_code, 200)
                self.assertEqual(self.client.get("/travel-cities").status_code, 200)
                self.assert_redirect(self.client.post("/instructions"), "/travel-intro")
                self.assert_redirect(self.client.post("/travel-cities", data=self.answers()), "/instructions")
                self.assertNotEqual(self.retained()[0], submission_id)
                self.assert_all_gates_blocked("/instructions")

    def test_private_room_association_and_chat_payloads_and_missing_record_recovery(self):
        first = self.client
        self.begin_screening()
        first.post("/travel-cities", data=self.answers(5, "1"))
        first_id, first_record = self.retained(first)
        self.client = server.app.test_client()
        second = self.client
        self.begin_screening()
        second.post("/travel-cities", data=self.answers(15, "7"))
        second_id, second_record = self.retained(second)
        self.assertNotEqual(first_id, second_id)
        for client, pid, other_id in ((first, "first", second_id), (second, "second", first_id)):
            client.post("/instructions")
            response = client.post("/api/rooms", json={"room_participant_id": pid, "screening_submission_id": other_id, "answers": "forged"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(set(response.get_json()), {"code", "status"} if pid == "first" else {"code", "status", "role"})
        with server.rooms_lock:
            self.assertEqual(server.rooms["ROOM01"]["screening_submission_ids"], {"first": first_id, "second": second_id})
        roles = {}
        for client, pid in ((first, "first"), (second, "second")):
            status = client.get("/api/rooms/ROOM01").get_json()
            self.assertEqual(set(status), {"code", "status", "role", "chat_ready"})
            roles[status["role"]] = (client, pid)
            client.post("/role-instructions")
        assert_initial_phase_acknowledged(self, (first, second))
        for client, _ in ((first, "first"), (second, "second")):
            self.assertEqual(client.get("/dialogue").status_code, 200)
        interviewer, interviewer_id = roles["interviewer"]
        sent = interviewer.post("/api/rooms/ROOM01/messages", json={
            "room_participant_id": interviewer_id, "text": "Hello", "screening_submission_id": second_id,
            "answers": first_record["answers"], "truth": "forged", "timestamp": "forged",
        })
        self.assertEqual(sent.status_code, 201)
        self.assertEqual(set(sent.get_json()), {"message"})
        self.assertEqual(set(sent.get_json()["message"]), {"id", "room_participant_id", "role", "text", "is_claim"})
        assigned_category = interviewer.post("/api/rooms/ROOM01/question-type", json={
            "room_participant_id": interviewer_id,
            "question_type": "open-ended",
            "screening_submission_id": second_id,
        })
        self.assertEqual(assigned_category.status_code, 200)
        for client, pid in ((first, "first"), (second, "second")):
            received = client.get(f"/api/rooms/ROOM01/messages?room_participant_id={pid}").get_json()
            expected_keys = {"message_timeout", "messages", "partner_typing", "can_send", "question_number", "questions_per_dialogue", "question_turns_ended", "dialogue_complete", "seconds_remaining", "transition_complete", "dialogue_number", "report_inappropriate", "report_available"}
            if pid == interviewer_id:
                expected_keys.add("judgement_available")
            self.assertEqual(set(received), expected_keys)
            self.assertIs(received["report_inappropriate"], False)
            self.assertIs(received["report_available"], True)
            self.assertEqual(received["dialogue_number"], 1)
            self.assertIsNone(received["seconds_remaining"])
            self.assertFalse(received["transition_complete"])
            self.assertEqual(len(received["messages"]), 2)
            self.assertEqual(received["messages"][0]["role"], "interviewee")
            self.assertEqual(received["messages"][1], sent.get_json()["message"])
            visible = str(received) + client.get("/dialogue").get_data(as_text=True)
            for private_value in (first_id, second_id, first_record["timestamp"], second_record["timestamp"], "familiarity", "screening_submission_ids"):
                self.assertNotIn(private_value, visible)
        # Simulate lost private state with the signed cookie and room still present.
        with server.rooms_lock:
            server.screening_submissions.pop(first_id)
        self.assert_redirect(first.get("/dialogue"), "/travel-intro")
        self.assertEqual(first.get("/api/rooms/ROOM01").status_code, 403)
        self.assertEqual(first.post("/api/rooms/ROOM01/messages", json={"room_participant_id": "first", "text": "Blocked"}).status_code, 403)
        self.assertEqual(first.get("/api/rooms/ROOM01/messages?room_participant_id=first").status_code, 403)
        self.assertEqual(first.post("/api/rooms/ROOM01/typing", json={"room_participant_id": "first"}).status_code, 403)
        self.assertEqual(first.post("/api/rooms/ROOM01/report-inappropriate", json={"room_participant_id": "first", "dialogue_number": 1}).status_code, 403)
        self.assert_redirect(first.post("/travel-cities", data=self.answers(6, "3")), "/instructions")
        replacement_id, _ = self.retained(first)
        self.assertNotEqual(replacement_id, first_id)
        self.assertEqual(self.retained(second), (second_id, second_record))
        with server.rooms_lock:
            self.assertEqual(server.rooms["ROOM01"]["screening_submission_ids"], {"first": replacement_id, "second": second_id})
            self.assertEqual(server.rooms["ROOM01"]["ready"], {"first", "second"})
            self.assertEqual(len(server.rooms["ROOM01"]["messages"]), 2)
        first.post("/instructions")
        self.assertEqual(first.post("/api/rooms", json={"room_participant_id": "first"}).status_code, 200)
        self.assertEqual(first.get("/dialogue").status_code, 200)

    def test_screen_out_survives_return_and_resubmission(self):
        self.begin_screening()
        self.client.post("/travel-cities", data=self.answers(16))
        response = self.client.get("/screened-out-cities")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"you can't take part in this study", response.data)
        self.assert_redirect(self.client.get("/start"), "/consent")
        self.assert_redirect(self.client.get("/consent"), "/travel-intro")
        for decision in ("accept", "deny", "accept"):
            self.client.post("/consent", data={"decision": decision})
        for method, path in (("GET", "/travel-intro"), ("POST", "/travel-intro"), ("GET", "/travel-cities"), ("POST", "/travel-cities")):
            self.assert_redirect(self.client.open(path, method=method, data=self.answers()), "/screened-out-cities")
        self.assert_all_gates_blocked("/screened-out-cities")

    def test_old_completion_flags_cannot_bypass_new_screening(self):
        for marker in (True, "old-version"):
            with self.subTest(marker=marker):
                self.client = server.app.test_client()
                with self.client.session_transaction() as browser_session:
                    browser_session.update(consent_accepted=True, travel_intro_seen=True, travel_screening_complete=marker, other_cities_complete=True, other_city_ids=["paris"], instructions_complete=True)
                self.assert_all_gates_blocked("/travel-intro")
                self.assertEqual(self.client.get("/travel-intro").status_code, 200)
                self.assertEqual(self.client.get("/travel-cities").status_code, 200)
                self.assert_redirect(self.client.post("/travel-cities", data=self.answers()), "/instructions")
                with self.client.session_transaction() as browser_session:
                    self.assertEqual(dict(browser_session), {
                        "consent_accepted": True, "travel_intro_seen": True,
                        "travel_screening_complete": server.SCREENING_VERSION,
                        "screening_submission_id": browser_session["screening_submission_id"],
                        "participant_id": browser_session["participant_id"],
                    })
                self.assert_all_gates_blocked("/instructions")

    def test_current_completion_still_requires_intro_and_screen_out_takes_precedence(self):
        self.accept_consent()
        with self.client.session_transaction() as browser_session:
            browser_session["travel_screening_complete"] = server.SCREENING_VERSION
        self.assert_all_gates_blocked("/travel-intro")
        with self.client.session_transaction() as browser_session:
            browser_session["travel_intro_seen"] = True
            browser_session["travel_screened_out"] = True
        self.assert_all_gates_blocked("/screened-out-cities")

    def test_completed_screening_returns_to_instructions_without_resubmitting(self):
        self.begin_screening()
        self.client.post("/travel-cities", data=self.answers())
        self.assert_redirect(self.client.get("/consent"), "/instructions")
        self.accept_consent("/instructions")
        for method, path in (("GET", "/travel-intro"), ("POST", "/travel-intro"), ("GET", "/travel-cities"), ("POST", "/travel-cities")):
            self.assert_redirect(self.client.open(path, method=method, data=self.answers(0)), "/instructions")
        self.assert_all_gates_blocked("/instructions")

    def test_instructions_get_and_post_require_consent_and_current_screening(self):
        for state, destination in (
            ({}, "/consent"),
            ({"consent_accepted": True}, "/travel-intro"),
            ({"consent_accepted": True, "travel_intro_seen": True}, "/travel-intro"),
            ({"consent_accepted": True, "travel_intro_seen": True, "travel_screening_complete": "old-version"}, "/travel-intro"),
            ({"consent_accepted": True, "travel_screening_complete": server.SCREENING_VERSION}, "/travel-intro"),
            ({"travel_intro_seen": True, "travel_screening_complete": server.SCREENING_VERSION}, "/consent"),
        ):
            for method in ("GET", "POST"):
                with self.subTest(state=state, method=method):
                    self.client = server.app.test_client()
                    with self.client.session_transaction() as browser_session:
                        browser_session.update(state)
                    self.assert_redirect(self.client.open("/instructions", method=method), destination)
                    with self.client.session_transaction() as browser_session:
                        self.assertEqual(dict(browser_session), state)

    def test_instructions_get_is_shared_explanation_and_does_not_grant_access(self):
        self.begin_screening()
        self.client.post("/travel-cities", data=self.answers())
        with self.client.session_transaction() as browser_session:
            before = dict(browser_session)
        response = self.client.get("/instructions")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'<h1 id="instructions-title">Instructions</h1>', response.data)
        self.assertIn(b"In the next part of this study, you will be matched with another human participant for a text conversation. After you have been paired, you will receive instructions for your assigned role.", response.data)
        self.assertIn(b"Find a partner</button>", response.data)
        form = FormParser(response)
        self.assertEqual(form.forms, [{"method": "post", "action": "/instructions"}])
        self.assertEqual(form.buttons, [{"class": "button travel-primary", "type": "submit"}])
        self.assertEqual(form.scripts, [])
        self.assertEqual(self.client.get("/instructions").data, response.data)
        with self.client.session_transaction() as browser_session:
            self.assertEqual(dict(browser_session), before)
        self.assert_all_gates_blocked("/instructions")

    def test_instructions_post_grants_matching_but_not_dialogue_access(self):
        self.begin_screening()
        self.client.post("/travel-cities", data=self.answers())
        self.assert_redirect(self.client.post("/instructions"), "/room")
        with self.client.session_transaction() as browser_session:
            self.assertIs(browser_session["instructions_complete"], True)
        self.assertEqual(self.client.get("/room").status_code, 200)
        self.assert_redirect(self.client.get("/dialogue"), "/room")
        self.assertEqual(self.client.post("/api/rooms", json={"room_participant_id": "test"}).status_code, 200)
        self.assertEqual(self.client.post("/api/rooms", json={"room_participant_id": "partner"}).status_code, 403)
        self.assertEqual(self.client.get("/api/rooms/ROOM01?room_participant_id=test").status_code, 200)
        self.assertEqual(self.client.post("/api/rooms/ROOM01/messages", json={"room_participant_id": "test", "text": "Hello"}).status_code, 403)
        self.assertEqual(self.client.get("/api/rooms/ROOM01/messages?room_participant_id=test").status_code, 403)
        self.assertEqual(self.client.post("/api/rooms/ROOM01/typing", json={"room_participant_id": "test"}).status_code, 403)
        self.assert_redirect(self.client.get("/instructions"), "/room")
        self.assert_redirect(self.client.post("/instructions"), "/room")

    def test_return_and_renewed_consent_retain_instructions_progress(self):
        self.begin_screening()
        self.client.post("/travel-cities", data=self.answers())
        self.client.post("/instructions")
        self.assert_redirect(self.client.get("/start"), "/consent")
        self.assert_redirect(self.client.get("/consent"), "/instructions")
        for decision in ("accept", "deny", "accept"):
            response = self.client.post("/consent", data={"decision": decision})
            if decision == "deny":
                self.assertEqual(response.status_code, 200)
                self.assert_redirect(self.client.post("/instructions"), "/consent")
            else:
                self.assert_redirect(response, "/instructions")
            with self.client.session_transaction() as browser_session:
                self.assertIs(browser_session["instructions_complete"], True)
        for method, path in (("GET", "/travel-intro"), ("POST", "/travel-intro"), ("GET", "/travel-cities"), ("POST", "/travel-cities")):
            self.assert_redirect(self.client.open(path, method=method, data=self.answers(0)), "/instructions")
        self.assert_redirect(self.client.get("/instructions"), "/room")
        self.assertEqual(self.client.post("/api/rooms", json={"room_participant_id": "test"}).status_code, 200)

    def test_new_screening_outcome_invalidates_obsolete_instructions_progress(self):
        for yes_count in (4, 5):
            with self.subTest(yes_count=yes_count):
                self.client = server.app.test_client()
                self.begin_screening()
                with self.client.session_transaction() as browser_session:
                    browser_session["instructions_complete"] = True
                destination = "/instructions" if yes_count == 5 else "/screened-out-cities"
                self.assert_redirect(self.client.post("/travel-cities", data=self.answers(yes_count)), destination)
                with self.client.session_transaction() as browser_session:
                    self.assertNotIn("instructions_complete", browser_session)
                self.assert_all_gates_blocked(destination)

    def test_screenout_blocks_instructions_even_with_obsolete_completion_flags(self):
        self.begin_screening()
        self.client.post("/travel-cities", data=self.answers(4))
        for stale_progress in (False, True):
            with self.subTest(stale_progress=stale_progress):
                if stale_progress:
                    with self.client.session_transaction() as browser_session:
                        browser_session.update(travel_screening_complete=server.SCREENING_VERSION, instructions_complete=True)
                for method in ("GET", "POST"):
                    self.assert_redirect(self.client.open("/instructions", method=method), "/screened-out-cities")
                with self.client.session_transaction() as browser_session:
                    self.assertEqual(browser_session.get("instructions_complete"), True if stale_progress else None)
                self.assert_all_gates_blocked("/screened-out-cities")

    def test_instructions_flag_must_be_boolean_true(self):
        self.begin_screening()
        self.client.post("/travel-cities", data=self.answers())
        for marker in (False, "true", 1):
            with self.subTest(marker=marker):
                with self.client.session_transaction() as browser_session:
                    browser_session["instructions_complete"] = marker
                self.assertEqual(self.client.get("/instructions").status_code, 200)
                self.assert_all_gates_blocked("/instructions")

    def test_obsolete_routes_are_absent_and_screenout_page_is_gated(self):
        for path in ("/other-cities", "/travel-cities/unable"):
            for method in ("GET", "POST"):
                self.assertEqual(self.client.open(path, method=method).status_code, 404)
        self.assert_redirect(self.client.get("/screened-out-cities"), "/consent")
        self.accept_consent()
        self.assert_redirect(self.client.get("/screened-out-cities"), "/travel-intro")


class ScreenoutPersistenceTests(unittest.TestCase):
    """Exercise production inserts, including the POST before any redirect is followed."""

    answers = TravelScreeningTests.answers
    begin_screening = TravelScreeningTests.begin_screening
    accept_consent = TravelScreeningTests.accept_consent
    assert_redirect = TravelScreeningTests.assert_redirect
    tearDown = TravelScreeningTests.tearDown

    def setUp(self):
        TravelScreeningTests.setUp(self)
        self.now = datetime(2026, 12, 4, 10, tzinfo=timezone.utc)
        clock = patch("server._utc_timestamp", side_effect=lambda: self.now.isoformat(timespec="milliseconds"))
        clock.start()
        self.addCleanup(clock.stop)

    def rows(self, name="unfinished_test"):
        table = Table(name, MetaData(), autoload_with=self.engine)
        with self.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(table).order_by(table.c.event_id)).mappings()]

    def participant_state(self):
        with self.client.session_transaction() as browser_session:
            participant_id = browser_session["participant_id"]
        return participant_id, server.study_sessions[participant_id]

    def questionnaire(self, prolific_id=None, verification_success=True):
        # Exercise the real verification event while replacing the external service only.
        with patch.dict(server.app.config, TURNSTILE_ENABLED=True,
                        TURNSTILE_SITE_KEY="test-public", TURNSTILE_SECRET_KEY="test-private",
                        TURNSTILE_HOSTNAMES=("localhost",),
                        FLASK_SECRET_KEY=server.app.config["SECRET_KEY"]):
            query = {"PROLIFIC_PID": prolific_id} if prolific_id else {}
            self.assert_redirect(self.client.get("/", query_string=query), "/verify-human")
            self.assertEqual(self.client.get("/verify-human").status_code, 200)
            self.now += timedelta(seconds=2)
            upstream = io.BytesIO(json.dumps({
                "success": verification_success, "action": "study-entry", "hostname": "localhost",
            }).encode())
            with patch("server.urlopen", return_value=upstream):
                self.assert_redirect(self.client.post("/verify-human", data={
                    "cf-turnstile-response": "synthetic-response",
                }), "/")
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/consent").status_code, 200)
        self.begin_screening()
        self.assertEqual(self.client.get("/travel-intro").status_code, 200)
        self.now += timedelta(seconds=8)
        self.assertEqual(self.client.get("/travel-cities").status_code, 200)
        self.now += timedelta(seconds=20)

    def test_failed_entry_check_continues_to_screening_and_archives_outcome_with_prolific_id(self):
        self.questionnaire("synthetic-failed-entry-prolific", verification_success=False)
        self.assert_redirect(self.client.post("/travel-cities", data=self.answers(4)), "/screened-out-cities")
        participant_id, state = self.participant_state()
        events = [row for row in self.rows() if row["participant_id"] == participant_id]
        verification = next(row for row in events if row["event_type"] == "human_verification_completed")
        self.assertEqual(verification["event_data"]["outcome"], "failed")
        self.assertIs(verification["event_data"]["verified"], False)
        self.assertEqual(verification["event_data"]["prolific_id"], "synthetic-failed-entry-prolific")
        self.assertEqual(verification["duration_seconds"], 2.0)
        self.assertIs(state["entry_verified"], False)
        self.assertEqual(sum(row["event_type"] == "screened_out" for row in events), 1)
        self.assertEqual(self.rows("raw_test"), [])
        with self.client.session_transaction() as browser_session:
            self.assertNotIn("prolific_id", browser_session)
            self.assertIs(browser_session["human_verified"], False)

    def test_ineligible_boundaries_immediately_archive_exact_private_event_and_closed_history(self):
        for yes_count in (4, 16):
            with self.subTest(yes_count=yes_count):
                self.client = server.app.test_client()
                self.questionnaire("synthetic-screenout-prolific")
                participant_id, state = self.participant_state()
                previous_ids = {event["event_id"] for event in state["raw_events"]}
                submitted = self.answers(yes_count)
                for index, (city_id, _, _) in enumerate(EXPECTED_CITIES):
                    submitted[f"familiarity_{city_id}"] = str(index % 7 + 1)
                forged = {
                    "event_id": "client-event", "participant_id": "client-participant",
                    "screened_out_event_id": "client-marker", "room_id": "client-room",
                    "room_code": "CLIENT", "claim_order": "forged", "eligible": "true",
                    "timestamp": "2000-01-01T00:00:00+00:00", "occurred_at": "forged",
                    "screening_version": "forged", "answers": "forged", "extra": "ignored",
                    "prolific_id": "client-prolific", "visited_city_count": "10",
                }
                # The POST itself must close timing before its first database call.
                persist = server.persist_unfinished_raw_events
                batches = []

                def capture(engine, run_id, pending):
                    batches.append(deepcopy(pending))
                    return persist(engine, run_id, pending)

                with patch("server.persist_unfinished_raw_events", side_effect=capture):
                    response = self.client.post("/travel-cities", data={**submitted, **forged})
                self.assert_redirect(response, "/screened-out-cities")
                self.assertEqual(len(batches), 1)
                saved = [row for row in self.rows() if row["participant_id"] == participant_id]
                event = next(row for row in saved if row["event_type"] == "screened_out")
                self.assertEqual({row["event_id"] for row in saved}, previous_ids | {event["event_id"]})
                expected_data = {
                    "reason": "travel_eligibility", "screening_version": server.SCREENING_VERSION,
                    "eligible": False, "visited_city_count": yes_count,
                    "not_visited_city_count": 20 - yes_count,
                    "answers": {
                        city_id: {"visited": submitted[f"visited_{city_id}"],
                                  "familiarity": int(submitted[f"familiarity_{city_id}"])}
                        for city_id, _, _ in EXPECTED_CITIES
                    },
                }
                self.assertEqual(event["event_data"], expected_data)
                self.assertEqual(set(event), {
                    "event_id", "study_run_id", "participant_id", "room_id", "room_code",
                    "event_type", "dialogue_number", "turn_number", "occurred_at",
                    "started_at", "ended_at", "duration_seconds", "event_data",
                })
                self.assertRegex(event["event_id"], r"^[0-9a-f]{32}$")
                self.assertEqual(state["screened_out_event_id"], event["event_id"])
                self.assertEqual(event["study_run_id"], "test")
                self.assertEqual(event["occurred_at"].replace(tzinfo=timezone.utc), self.now)
                buffered = next(item for item in batches[0] if item["event_type"] == "screened_out")
                self.assertEqual(datetime.fromisoformat(buffered["occurred_at"]), self.now)
                self.assertEqual(datetime.fromisoformat(buffered["occurred_at"]).tzinfo, timezone.utc)
                questionnaire = next(item for item in batches[0]
                                     if item["event_data"].get("page_name") == "travel-cities")
                self.assertEqual(questionnaire["ended_at"], buffered["occurred_at"])
                self.assertEqual(questionnaire["duration_seconds"], 20.0)
                self.assertIsNone(state["open_page_visit"])
                self.assertEqual(state["unfinished_saved_event_ids"], {row["event_id"] for row in saved})
                for row in saved:
                    for field in ("room_id", "room_code", "dialogue_number", "turn_number"):
                        self.assertIsNone(row[field])
                    self.assertNotIn("claim_order", row["event_data"])
                    if row["started_at"] is not None:
                        self.assertIsNotNone(row["ended_at"])
                self.assertFalse({"screening_completed", "study_completed", "room_paired", "study_terminated"}
                                 & {row["event_type"] for row in saved})
                verification = next(row for row in saved if row["event_type"] == "human_verification_completed")
                self.assertEqual(verification["event_data"]["prolific_id"], "synthetic-screenout-prolific")
                self.assertEqual(verification["event_data"]["outcome"], "passed")
                self.assertIs(verification["event_data"]["verified"], True)
                self.assertEqual(self.rows("raw_test"), [])
                self.assertEqual(server.rooms, {})
                self.assertEqual(server.screening_submissions, {})
                with self.client.session_transaction() as browser_session:
                    self.assertIs(browser_session["travel_screened_out"], True)
                    for key in ("screened_out_event_id", "answers", "prolific_id", "screening_submission_id",
                                "travel_screening_complete", "room_code", "claim_order"):
                        self.assertNotIn(key, browser_session)

    def test_repeated_refresh_posts_and_stale_cookie_keep_original_outcome_and_append_only_intervals(self):
        self.questionnaire()
        self.assert_redirect(self.client.post("/travel-cities", data=self.answers(4)), "/screened-out-cities")
        participant_id, state = self.participant_state()
        original = self.rows()
        event_id = state["screened_out_event_id"]
        for _ in range(2):
            for method, path in (("GET", "/screened-out-cities"), ("GET", "/travel-intro"),
                                 ("POST", "/travel-intro"), ("GET", "/travel-cities"),
                                 ("POST", "/travel-cities")):
                self.now += timedelta(seconds=3)
                response = self.client.open(path, method=method, data=self.answers(15))
                self.assertEqual(response.status_code, 200 if path == "/screened-out-cities" else 302)
                rows = self.rows()
                by_id = {row["event_id"]: row for row in rows}
                self.assertEqual([by_id[row["event_id"]] for row in original], original)
                self.assertNotIn(state["open_page_visit"]["event_id"], by_id)
                self.assertTrue(all(row["ended_at"] is not None for row in rows if row["started_at"] is not None))
        with self.client.session_transaction() as browser_session:
            browser_session.pop("travel_screened_out")
        self.assert_redirect(self.client.post("/travel-cities", data=self.answers(5)), "/screened-out-cities")
        self.assertEqual(state["screened_out_event_id"], event_id)
        self.assertEqual(len([row for row in self.rows() if row["event_type"] == "screened_out"]), 1)
        self.assertEqual(server.screening_submissions, {})
        self.assertEqual(self.participant_state()[0], participant_id)

    def test_database_failure_retains_closed_buffer_and_each_travel_route_retries_without_duplicates(self):
        for method, path in (("GET", "/travel-intro"), ("POST", "/travel-intro"),
                             ("GET", "/travel-cities"), ("POST", "/travel-cities"),
                             ("GET", "/screened-out-cities")):
            with self.subTest(method=method, path=path):
                self.client = server.app.test_client()
                self.questionnaire()
                participant_id, state = self.participant_state()
                # A non-page interval must also stay mutable, not just open_page_visit.
                open_interval = server._new_raw_event("synthetic_open_interval", {},
                                                     participant_id=participant_id, started_at=self.now.isoformat())
                state["raw_events"].append(open_interval)
                with patch("server.persist_unfinished_raw_events", side_effect=RuntimeError("PRIVATE DB DETAILS")):
                    response = self.client.post("/travel-cities", data=self.answers(16))
                    self.assertEqual(response.status_code, 503)
                    self.assertNotIn(b"PRIVATE DB DETAILS", response.data)
                    retained = deepcopy(state["raw_events"])
                    event_id = state["screened_out_event_id"]
                    self.assertEqual(state["unfinished_saved_event_ids"], set())
                    self.assertFalse(any(row["participant_id"] == participant_id for row in self.rows()))
                    self.assertEqual(self.client.open(path, method=method, data=self.answers(5)).status_code, 503)
                    self.assertEqual(state["raw_events"], retained)
                self.assertEqual(self.client.open(path, method=method, data=self.answers(5)).status_code,
                                 200 if path == "/screened-out-cities" else 302)
                saved = [row for row in self.rows() if row["participant_id"] == participant_id]
                self.assertEqual({row["event_id"] for row in saved},
                                 {event["event_id"] for event in retained} - {open_interval["event_id"]})
                self.assertEqual(state["screened_out_event_id"], event_id)
                snapshot = {row["event_id"]: row for row in saved}
                self.assertEqual(self.client.open(path, method=method, data=self.answers(4)).status_code,
                                 200 if path == "/screened-out-cities" else 302)
                by_id = {row["event_id"]: row for row in self.rows()}
                self.assertEqual({key: by_id[key] for key in snapshot}, snapshot)
                self.assertEqual(len([row for row in self.rows() if row["event_id"] == event_id]), 1)
                self.assertEqual(self.rows("raw_test"), [])

    def test_after_request_failed_closed_screenout_interval_is_retried_but_current_page_stays_open(self):
        self.questionnaire()
        self.client.post("/travel-cities", data=self.answers(4))
        self.assertEqual(self.client.get("/screened-out-cities").status_code, 200)
        _, state = self.participant_state()
        first_page_id = state["open_page_visit"]["event_id"]
        before = self.rows()
        self.now += timedelta(seconds=7)
        with patch("server.persist_unfinished_raw_events", side_effect=RuntimeError("synthetic failure")):
            self.assertEqual(self.client.get("/screened-out-cities").status_code, 503)
        self.assertEqual(self.rows(), before)
        self.now += timedelta(seconds=5)
        self.assertEqual(self.client.get("/screened-out-cities").status_code, 200)
        by_id = {row["event_id"]: row for row in self.rows()}
        self.assertEqual(by_id[first_page_id]["duration_seconds"], 7.0)
        self.assertNotIn(state["open_page_visit"]["event_id"], by_id)
        self.assertTrue(all(row["ended_at"] is not None for row in by_id.values() if row["started_at"] is not None))

    def test_invalid_forms_and_eligible_boundaries_never_persist_unfinished_screenout(self):
        for kind in ("missing", "invalid", "duplicate", "eligible-five", "eligible-fifteen"):
            with self.subTest(kind=kind):
                self.client = server.app.test_client()
                self.begin_screening()
                yes_count = {"eligible-five": 5, "eligible-fifteen": 15, "invalid": 16}.get(kind, 4)
                data = MultiDict(self.answers(yes_count))
                if kind == "missing":
                    del data["visited_westminster"]
                elif kind == "invalid":
                    data["familiarity_westminster"] = "8"
                elif kind == "duplicate":
                    data.add("visited_westminster", "yes")
                with patch("server.persist_unfinished_raw_events", wraps=server.persist_unfinished_raw_events) as persist:
                    response = self.client.post("/travel-cities", data=data)
                    persist.assert_not_called()
                eligible = kind.startswith("eligible")
                self.assertEqual(response.status_code, 302 if eligible else 400)
                if eligible:
                    self.assertEqual(response.location, "/instructions")
                _, state = self.participant_state()
                self.assertNotIn("screened_out_event_id", state)
                self.assertEqual(sum(event["event_type"] == "screening_completed" for event in state["raw_events"]), int(eligible))
                self.assertEqual(self.rows(), [])
                self.assertEqual(self.rows("raw_test"), [])


if __name__ == "__main__":
    unittest.main()
