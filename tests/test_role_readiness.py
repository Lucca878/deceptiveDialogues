from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
from threading import Barrier
import unittest
from unittest.mock import patch

from sqlalchemy import MetaData, Table, select, text

import server
from app.database import db
from app.run_tables import initialize_study_run
from screening_fixtures import assert_initial_phase_acknowledged, ready_pair


class RoleReadinessTests(unittest.TestCase):
    def setUp(self):
        # Existing turn/feedback tests intentionally use one phase with the original
        # condition manipulation. Dedicated phase tests exercise the default layout.
        study = deepcopy(server.STUDY_CONFIGURATION)
        study["phases"] = [{
            "id": "protocol", "dialogue_count": 10, "attention_check": False,
            "announcement": {name: "A few conversations." for name in study["condition_allocation"]["conditions"]},
            "feedback": {name: name == "feedback" for name in study["condition_allocation"]["conditions"]},
        }]
        configuration = patch.object(server, "STUDY_CONFIGURATION", study)
        configuration.start()
        self.addCleanup(configuration.stop)
        config = patch.dict(server.app.config, TURNSTILE_ENABLED=False, TIMEOUT_SWEEPER_ENABLED=False)
        config.start()
        self.addCleanup(config.stop)
        # Protocol tests do not advance writing time unless they explicitly opt in.
        clock = patch("server._timeout_now", return_value=1000.0)
        clock.start()
        self.addCleanup(clock.stop)
        with server.app.app_context():
            # Drop dynamic run tables explicitly because they are not registered in Flask-SQLAlchemy's fixed metadata.
            with db.engine.begin() as connection:
                connection.execute(text("DROP TABLE IF EXISTS raw_test"))
                connection.execute(text("DROP TABLE IF EXISTS metadata_test"))
                connection.execute(text("DROP TABLE IF EXISTS unfinished_test"))
            # Create the raw event destination that the production initializer prepares before participant collection.
            initialize_study_run(
                db.engine,
                "test",
                {"human_verification_required": True},
                "dialogue_v2",
            )
        with server.rooms_lock:
            server.rooms.clear()
            server.screening_submissions.clear()
            server.study_sessions.clear()
        self.first = self.eligible_client()
        self.second = self.eligible_client()

    def tearDown(self):
        with server.rooms_lock:
            server.rooms.clear()
            server.screening_submissions.clear()
            server.study_sessions.clear()
        with server.app.app_context():
            db.session.remove()
            # Clean up the dynamically named run tables after the isolated test.
            with db.engine.begin() as connection:
                connection.execute(text("DROP TABLE IF EXISTS raw_test"))
                connection.execute(text("DROP TABLE IF EXISTS metadata_test"))
                connection.execute(text("DROP TABLE IF EXISTS unfinished_test"))

    def eligible_client(self):
        """Use separate real consent, screening and pre-match sessions."""
        client = server.app.test_client()
        self.assertEqual(client.post("/consent", data={"decision": "accept"}).status_code, 302)
        client.post("/travel-intro")
        answers = {}
        for index, (city_id, _, _) in enumerate(server.CANDIDATE_CITIES):
            answers[f"visited_{city_id}"] = "yes" if index < 5 else "no"
            answers[f"familiarity_{city_id}"] = "4"
        self.assertEqual(client.post("/travel-cities", data=answers).location, "/instructions")
        self.assertEqual(client.post("/instructions").location, "/room")
        return client

    def pair(self):
        self.assertEqual(self.first.post("/api/rooms", json={"room_participant_id": "first"}).get_json()["status"], "waiting")
        self.assertEqual(self.second.post("/api/rooms", json={"room_participant_id": "second"}).get_json()["status"], "paired")

    def complete_dialogues(self):
        """Prepare a paired room whose server-side claim order is complete."""
        self.pair()
        room = server.rooms["ROOM01"]
        ready_pair(self, (self.first, self.second))
        room["current_claim_index"] = 10
        room["current_claim"] = None
        room["next_speaker"] = None
        return room

    def prepare_judgement(self, condition):
        """Prepare a ready pair with a claim awaiting the interviewer's judgement."""
        self.pair()
        room = server.rooms["ROOM01"]
        ready_pair(self, (self.first, self.second))
        interviewer_id = next(
            pid for pid, role in room["participants"].items() if role == "interviewer"
        )
        interviewee_id = next(
            pid for pid, role in room["participants"].items() if role == "interviewee"
        )
        clients = {"first": self.first, "second": self.second}
        room["conditions"] = {interviewer_id: condition}
        room["current_claim"] = {
            "city_id": "test-city",
            "truth_status": True,
            "dialogue_id": 1,
            "opening_message_id": 1,
            "started_at": "2026-01-01T10:00:00.000+00:00",
            "conversation_ended_at": "2026-01-01T10:00:10.000+00:00",
            "dialogue_duration_seconds": 10.0,
            "judgement_started_at": "2026-01-01T10:00:10.000+00:00",
            "judgement_submitted_at": None,
            "judgement_ended_at": None,
            "judgement_duration_seconds": None,
            "interviewer_question_count": 10,
            "question_turns_ended": True,
            "judgement": None,
        }
        room["next_speaker"] = None
        return room, clients[interviewer_id], interviewer_id, clients[interviewee_id], interviewee_id

    def test_start_click_and_page_visits_use_server_timestamps(self):
        client = server.app.test_client()
        timestamps = iter((
            "2026-01-01T09:00:00.000+00:00",  # Landing page entry.
            "2026-01-01T09:01:00.000+00:00",  # First Start-the-study click.
            "2026-01-01T09:01:02.000+00:00",  # Consent page entry.
        ))

        with patch("server._utc_timestamp", side_effect=lambda: next(timestamps)):
            landing = client.get("/")
            self.assertEqual(landing.status_code, 200)
            start = client.get("/start")
            self.assertEqual(start.status_code, 302)
            consent = client.get("/consent")
            self.assertEqual(consent.status_code, 200)

        with client.session_transaction() as browser_session:
            participant_id = browser_session["participant_id"]
            self.assertEqual(browser_session["study_started_at"], "2026-01-01T09:01:00.000+00:00")
        self.assertEqual(len(participant_id), 32)
        state = server.study_sessions[participant_id]
        self.assertEqual(state["study_started_at"], "2026-01-01T09:01:00.000+00:00")
        self.assertEqual([visit["page_name"] for visit in state["page_visits"]], ["landing", "consent"])
        self.assertEqual(state["page_visits"][0]["exited_at"], "2026-01-01T09:01:00.000+00:00")
        self.assertEqual(state["page_visits"][0]["duration_seconds"], 60.0)
        self.assertIsNone(state["page_visits"][1]["exited_at"])
        lifecycle_events = state["raw_events"]
        self.assertEqual(
            [event["event_type"] for event in lifecycle_events],
            ["page_visit", "study_started", "page_visit"],
        )
        self.assertEqual(lifecycle_events[1]["occurred_at"], "2026-01-01T09:01:00.000+00:00")
        self.assertEqual(lifecycle_events[0]["ended_at"], "2026-01-01T09:01:00.000+00:00")

    def test_participant_lifecycle_events_are_buffered_until_feedback(self):
        with self.first.session_transaction() as browser_session:
            participant_id = browser_session["participant_id"]
        state = server.study_sessions[participant_id]
        lifecycle_events = state["raw_events"]
        self.assertEqual(
            [event["event_type"] for event in lifecycle_events],
            ["study_started", "consent_decided", "screening_completed", "instructions_completed"],
        )
        screening_event = lifecycle_events[2]
        self.assertEqual(screening_event["participant_id"], participant_id)
        self.assertEqual(screening_event["event_data"]["screening_version"], server.SCREENING_VERSION)
        self.assertEqual(len(screening_event["event_data"]["answers"]), len(server.CANDIDATE_CITIES))
        self.assertEqual(len(screening_event["event_data"]["claim_order"]), 10)

        # Study lifecycle events remain memory-only until this participant submits final feedback.
        with server.app.app_context():
            raw_table = Table("raw_test", MetaData(), autoload_with=db.engine)
            self.assertEqual(db.session.execute(select(raw_table)).mappings().all(), [])

    def test_dialogue_and_judgement_durations_include_feedback_until_continue(self):
        room, interviewer, interviewer_id, _, _ = self.prepare_judgement("feedback")
        judgement_submitted_at = "2026-01-01T10:00:20.000+00:00"
        continue_clicked_at = "2026-01-01T10:00:50.000+00:00"

        with patch("server._utc_timestamp", side_effect=(judgement_submitted_at, continue_clicked_at)):
            submitted = interviewer.post("/api/rooms/ROOM01/judgement", json={
                "room_participant_id": interviewer_id,
                "judgement": "true",
                "confidence": 80,
            })
            self.assertEqual(submitted.status_code, 201)
            continued = interviewer.post("/api/rooms/ROOM01/continue", json={
                "room_participant_id": interviewer_id,
            })

        self.assertEqual(continued.status_code, 201)
        claim = room["current_claim"]
        self.assertEqual(claim["conversation_ended_at"], "2026-01-01T10:00:10.000+00:00")
        self.assertEqual(claim["dialogue_duration_seconds"], 10.0)
        self.assertEqual(claim["judgement_submitted_at"], judgement_submitted_at)
        self.assertEqual(claim["judgement_ended_at"], continue_clicked_at)
        self.assertEqual(claim["judgement_duration_seconds"], 40.0)
        judgement_event = next(event for event in room["raw_events"] if event["event_type"] == "judgement_submitted")
        self.assertEqual(judgement_event["participant_id"], room["participant_ids"][interviewer_id])
        self.assertEqual(judgement_event["event_data"]["judgement"], "true")
        self.assertEqual(judgement_event["event_data"]["confidence"], 80)
        self.assertEqual(judgement_event["started_at"], claim["judgement_started_at"])
        self.assertEqual(judgement_event["occurred_at"], judgement_submitted_at)
        self.assertEqual(judgement_event["ended_at"], continue_clicked_at)
        self.assertEqual(judgement_event["duration_seconds"], 40.0)
        continuation_event = next(event for event in room["raw_events"] if event["event_type"] == "dialogue_continued")
        self.assertEqual(continuation_event["dialogue_number"], 1)
        self.assertEqual(continuation_event["occurred_at"], continue_clicked_at)

    def prepare_message_turn(self):
        """Prepare a ready pair with the interviewer allowed to send the first question."""
        self.pair()
        room = server.rooms["ROOM01"]
        clients = {"first": self.first, "second": self.second}
        ready_pair(self, tuple(clients.values()))
        for client in clients.values():
            self.assertEqual(client.get("/dialogue").status_code, 200)
        interviewer_id = next(
            pid for pid, role in room["participants"].items() if role == "interviewer"
        )
        interviewee_id = next(
            pid for pid, role in room["participants"].items() if role == "interviewee"
        )
        return room, clients[interviewer_id], interviewer_id, clients[interviewee_id], interviewee_id

    def status(self, client):
        response = client.get("/api/rooms/ROOM01")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def assert_chat_blocked(self, client, participant_id):
        for method, suffix in (("GET", "/messages"), ("POST", "/messages"), ("POST", "/typing"), ("POST", "/report-inappropriate")):
            with self.subTest(method=method, suffix=suffix, participant_id=participant_id):
                response = client.open(
                    f"/api/rooms/ROOM01{suffix}?room_participant_id={participant_id}",
                    method=method, json={"room_participant_id": participant_id, "text": "Hello", "dialogue_number": 1},
                )
                self.assertEqual(response.status_code, 403)
                self.assertIn("error", response.get_json())

    def report(self, client, room_participant_id, dialogue_number=1, **extra):
        return client.post("/api/rooms/ROOM01/report-inappropriate", json={
            "room_participant_id": room_participant_id,
            "dialogue_number": dialogue_number,
            **extra,
        })

    def report_events(self, room):
        return [event for event in room["raw_events"] if event["event_type"] == "dialogue_report_recorded"]

    def report_poll(self, client, participant_id):
        response = client.get("/api/rooms/ROOM01/messages", query_string={
            "room_participant_id": participant_id,
        })
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def test_reports_allowed_for_both_roles_conditions_and_stages(self):
        for condition in ("control", "feedback"):
            for stage in ("opening", "category", "reply", "answer", "heat", "judgement", "judged"):
                for role in ("interviewer", "interviewee"):
                    with self.subTest(condition=condition, stage=stage, role=role):
                        # Re-pair with the same eligible sessions for independent stage cases.
                        with server.rooms_lock:
                            server.rooms.clear()
                        if stage in ("judgement", "judged"):
                            prepared = self.prepare_judgement(condition)
                        else:
                            prepared = self.prepare_message_turn()
                        room, interviewer, interviewer_id, interviewee, interviewee_id = prepared
                        room["conditions"] = {interviewer_id: condition}
                        if stage in ("category", "reply", "answer", "heat"):
                            self.assertEqual(interviewer.post("/api/rooms/ROOM01/messages", json={
                                "room_participant_id": interviewer_id, "text": "What stood out?",
                            }).status_code, 201)
                        if stage in ("answer", "heat"):
                            self.assertEqual(interviewee.post("/api/rooms/ROOM01/messages", json={
                                "room_participant_id": interviewee_id, "text": "The architecture.",
                            }).status_code, 201)
                        if stage in ("reply", "heat"):
                            self.assertEqual(interviewer.post("/api/rooms/ROOM01/question-type", json={
                                "room_participant_id": interviewer_id, "question_type": "open-ended",
                            }).status_code, 200)
                        if stage == "judged":
                            self.assertEqual(interviewer.post("/api/rooms/ROOM01/judgement", json={
                                "room_participant_id": interviewer_id, "judgement": "true", "confidence": 80,
                            }).status_code, 201)
                        client, pid = (interviewer, interviewer_id) if role == "interviewer" else (interviewee, interviewee_id)
                        claim_before = deepcopy(room["current_claim"])
                        next_speaker = room["next_speaker"]
                        response = self.report(client, pid)
                        self.assertEqual(response.status_code, 201)
                        for private_key in ("truth_status", "ground_truth", "correct", "condition", "raw_events", "partner_report", "interviewer_report", "interviewee_report"):
                            self.assertNotIn(private_key, response.get_data(as_text=True))
                        self.assertEqual(room["current_claim"], claim_before)
                        self.assertEqual(room["next_speaker"], next_speaker)
                        self.assertEqual(len(self.report_events(room)), 1)
                        self.assertIs(self.report_poll(client, pid)["report_inappropriate"], True)
                        self.assertIs(self.report_poll(client, pid)["report_available"], True)

    def test_report_uses_server_identity_role_and_utc_timestamp(self):
        room, _, _, interviewee, interviewee_id = self.prepare_message_turn()
        reported_at = "2026-01-01T10:00:05.123+00:00"
        with patch("server._utc_timestamp", return_value=reported_at):
            response = self.report(
                interviewee, interviewee_id, role="interviewer", participant_id="forged-participant",
                timestamp="1900-01-01T00:00:00+00:00", occurred_at="forged-time",
                room_id="forged-room", event_id="forged-event", report_inappropriate=False,
            )
        self.assertEqual(response.status_code, 201)
        events = self.report_events(room)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["participant_id"], room["participant_ids"][interviewee_id])
        self.assertEqual(event["room_id"], room["archive_id"])
        self.assertEqual(event["room_code"], "ROOM01")
        self.assertEqual(event["dialogue_number"], 1)
        self.assertIsNone(event.get("turn_number"))
        self.assertEqual(event["occurred_at"], reported_at)
        self.assertEqual(datetime.fromisoformat(event["occurred_at"]).utcoffset().total_seconds(), 0)
        self.assertEqual(event["event_data"], {"report_inappropriate": True, "role": "interviewee"})
        self.assertIs(event["event_data"]["report_inappropriate"], True)
        self.assertRegex(event["event_id"], r"^[0-9a-f]{32}$")

    def test_report_poll_is_private_and_does_not_change_protocol(self):
        room, interviewer, interviewer_id, interviewee, interviewee_id = self.prepare_message_turn()
        with patch("server.monotonic", return_value=100.0):
            before_partner = self.report_poll(interviewer, interviewer_id)
            before_self = self.report_poll(interviewee, interviewee_id)
            state = deepcopy(room)
            self.assertEqual(self.report(interviewee, interviewee_id).status_code, 201)
            after_partner = self.report_poll(interviewer, interviewer_id)
            after_self = self.report_poll(interviewee, interviewee_id)
        self.assertEqual(after_partner, before_partner)
        self.assertEqual(after_self, {**before_self, "report_inappropriate": True})
        for key in ("messages", "typing", "next_speaker", "current_claim", "current_claim_index", "dialogues", "ready"):
            self.assertEqual(room[key], state[key], key)
        self.assertEqual(room["raw_events"][:-1], state["raw_events"])
        self.assertEqual(room["raw_events"][-1]["event_type"], "dialogue_report_recorded")
        for payload in (after_self, after_partner):
            self.assertEqual({key for key in payload if "report" in key}, {"report_inappropriate", "report_available"})
            for private_key in ("truth_status", "ground_truth", "condition", "conditions", "raw_events", "participant_ids"):
                self.assertNotIn(private_key, payload)

    def test_report_retry_is_idempotent(self):
        room, interviewer, interviewer_id, _, _ = self.prepare_message_turn()
        self.assertEqual(self.report(interviewer, interviewer_id).status_code, 201)
        first_event = deepcopy(self.report_events(room)[0])
        with patch("server._utc_timestamp", return_value="2026-01-01T11:00:00.000+00:00"):
            for _ in range(3):
                self.assertEqual(self.report(interviewer, interviewer_id).status_code, 200)
        self.assertEqual(self.report_events(room), [first_event])

    def test_concurrent_reports_create_one_event(self):
        room, _, _, interviewee, interviewee_id = self.prepare_message_turn()
        with interviewee.session_transaction() as browser_session:
            saved_session = dict(browser_session)
        barrier = Barrier(2)

        def submit_report(_):
            client = server.app.test_client()
            with client.session_transaction() as browser_session:
                browser_session.update(saved_session)
            barrier.wait(timeout=10)
            return self.report(client, interviewee_id).status_code

        with ThreadPoolExecutor(max_workers=2) as executor:
            statuses = list(executor.map(submit_report, range(2)))
        self.assertCountEqual(statuses, [200, 201])
        self.assertEqual(len(self.report_events(room)), 1)

    def test_report_racing_continue_records_one_final_value(self):
        room, interviewer, interviewer_id, interviewee, interviewee_id = self.prepare_judgement("feedback")
        self.assertEqual(interviewer.post("/api/rooms/ROOM01/judgement", json={
            "room_participant_id": interviewer_id, "judgement": "true", "confidence": 80,
        }).status_code, 201)
        sessions = {}
        for client, pid in ((interviewer, interviewer_id), (interviewee, interviewee_id)):
            with client.session_transaction() as browser_session:
                sessions[pid] = dict(browser_session)
        barrier = Barrier(2)

        def submit(action):
            pid = interviewee_id if action == "report-inappropriate" else interviewer_id
            client = server.app.test_client()
            with client.session_transaction() as browser_session:
                browser_session.update(sessions[pid])
            barrier.wait(timeout=10)
            return client.post(f"/api/rooms/ROOM01/{action}", json={
                "room_participant_id": pid, "dialogue_number": 1,
            }).status_code

        with patch("server.monotonic", return_value=100.0), ThreadPoolExecutor(max_workers=2) as executor:
            report_status, continue_status = list(executor.map(submit, ("report-inappropriate", "continue")))
        self.assertEqual(continue_status, 201)
        self.assertIn(report_status, (201, 409))
        events = self.report_events(room)
        self.assertEqual(len(events), 2)
        own_events = [event for event in events if event["participant_id"] == room["participant_ids"][interviewee_id]]
        self.assertEqual(len(own_events), 1)
        self.assertIs(own_events[0]["event_data"]["report_inappropriate"], report_status == 201)
        interviewer_events = [event for event in events if event["participant_id"] == room["participant_ids"][interviewer_id]]
        self.assertEqual(len(interviewer_events), 1)
        self.assertIs(interviewer_events[0]["event_data"]["report_inappropriate"], False)

    def test_report_rejects_non_object_or_malformed_json(self):
        room, interviewer, _, _, _ = self.prepare_message_turn()
        for body in ("", "{", "null", "[]", '[{"room_participant_id":"first","dialogue_number":1}]', '"text"', "true", "1", "1.5"):
            with self.subTest(body=body):
                response = interviewer.post("/api/rooms/ROOM01/report-inappropriate", data=body, content_type="application/json")
                self.assertEqual(response.status_code, 400)
                self.assertIn("error", response.get_json())
        response = interviewer.post("/api/rooms/ROOM01/report-inappropriate", data={
            "room_participant_id": "first", "dialogue_number": "1",
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.report_events(room), [])

    def test_report_requires_strict_dialogue_integer(self):
        room, interviewer, interviewer_id, _, _ = self.prepare_message_turn()
        for number in (None, True, False, 0, -1, 11, 999, 1.0, 1.5, "1", "10", [], {}):
            with self.subTest(number=number):
                response = self.report(interviewer, interviewer_id, dialogue_number=number)
                self.assertEqual(response.status_code, 400)
                self.assertIn("error", response.get_json())
        missing = interviewer.post("/api/rooms/ROOM01/report-inappropriate", json={"room_participant_id": interviewer_id})
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(self.report_events(room), [])

    def test_report_requires_valid_participant_id(self):
        room, interviewer, _, _, _ = self.prepare_message_turn()
        for invalid in (None, "", "x" * 65, True, 1, [], {}):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.report(interviewer, invalid).status_code, 400)
        self.assertEqual(interviewer.post("/api/rooms/ROOM01/report-inappropriate", json={"dialogue_number": 1}).status_code, 400)
        self.assertEqual(self.report_events(room), [])

    def test_report_requires_ready_bound_membership(self):
        room, interviewer, interviewer_id, interviewee, interviewee_id = self.prepare_message_turn()
        outsider = self.eligible_client()
        for client, pid in ((outsider, interviewer_id), (interviewer, interviewee_id), (interviewee, interviewer_id)):
            with self.subTest(claimed=pid, client=client):
                response = self.report(client, pid)
                self.assertEqual(response.status_code, 403)
                self.assertIn("error", response.get_json())
        for ready in (set(), {interviewer_id}, {interviewee_id}):
            room["ready"] = ready
            for client, pid in ((interviewer, interviewer_id), (interviewee, interviewee_id)):
                self.assertEqual(self.report(client, pid).status_code, 403)
        self.assertEqual(self.report_events(room), [])

    def test_report_rejects_missing_claim_transition_and_completed_study(self):
        room, interviewer, interviewer_id, _, _ = self.prepare_message_turn()
        original_claim = deepcopy(room["current_claim"])
        for state in ("before-claim", "transition", "after-transition", "completed"):
            with self.subTest(state=state):
                room["current_claim"] = deepcopy(original_claim)
                room["current_claim_index"] = 0
                room.pop("transition_end", None)
                if state in ("before-claim", "after-transition", "completed"):
                    room["current_claim"] = None
                if state in ("transition", "after-transition"):
                    room["transition_end"] = 103.0
                if state == "completed":
                    room["current_claim_index"] = 10
                response = self.report(interviewer, interviewer_id)
                self.assertEqual(response.status_code, 409)
                self.assertIn("error", response.get_json())
        self.assertEqual(self.report_events(room), [])

    def test_report_poll_flags_follow_claim_transition_and_completion(self):
        room, interviewer, interviewer_id, interviewee, interviewee_id = self.prepare_judgement("feedback")
        self.assertEqual(self.report(interviewee, interviewee_id).status_code, 201)
        self.assertEqual(interviewer.post("/api/rooms/ROOM01/judgement", json={
            "room_participant_id": interviewer_id, "judgement": "true", "confidence": 80,
        }).status_code, 201)
        with patch("server.monotonic", return_value=100.0):
            self.assertEqual(interviewer.post("/api/rooms/ROOM01/continue", json={"room_participant_id": interviewer_id}).status_code, 201)
            for client, pid, reported in ((interviewer, interviewer_id, False), (interviewee, interviewee_id, True)):
                poll = self.report_poll(client, pid)
                self.assertIs(poll["report_inappropriate"], reported)
                self.assertIs(poll["report_available"], False)
                self.assertEqual(poll["dialogue_number"], 1)
        with patch("server.monotonic", return_value=104.0):
            for client, pid in ((interviewer, interviewer_id), (interviewee, interviewee_id)):
                poll = self.report_poll(client, pid)
                self.assertIsNone(poll["dialogue_number"])
                self.assertIs(poll["report_inappropriate"], False)
                self.assertIs(poll["report_available"], False)
            room["current_claim_index"] = 10
            self.assertIs(self.report_poll(interviewer, interviewer_id)["dialogue_complete"], True)
            self.assertIs(self.report_poll(interviewer, interviewer_id)["report_available"], False)
            self.assertIs(self.report_poll(interviewer, interviewer_id)["report_inappropriate"], False)

    def test_true_report_replay_after_completion_remains_idempotent(self):
        room, interviewer, interviewer_id, interviewee, interviewee_id = self.prepare_message_turn()
        self.assertEqual(self.report(interviewee, interviewee_id).status_code, 201)
        first_event = deepcopy(self.report_events(room)[0])
        room["current_claim"] = None
        room["next_speaker"] = None
        for claim_index in (1, 10):
            with self.subTest(claim_index=claim_index):
                room["current_claim_index"] = claim_index
                self.assertEqual(self.report(interviewee, interviewee_id, 1).status_code, 200)
                self.assertEqual(self.report(interviewer, interviewer_id, 1).status_code, 409)
                self.assertEqual(self.report_events(room), [first_event])
                self.assertIs(self.report_poll(interviewee, interviewee_id)["report_inappropriate"], False)
        room["ready"].remove(interviewer_id)
        self.assertEqual(self.report(interviewee, interviewee_id, 1).status_code, 403)

    def test_continue_finalizes_only_nonreporters_at_continue_timestamp(self):
        reported_at = "2026-01-01T10:00:15.000+00:00"
        continued_at = "2026-01-01T10:00:50.000+00:00"
        for condition in ("control", "feedback"):
            for reported_roles in ((), ("interviewer",), ("interviewee",), ("interviewer", "interviewee")):
                with self.subTest(condition=condition, reported_roles=reported_roles):
                    with server.rooms_lock:
                        server.rooms.clear()
                    room, interviewer, interviewer_id, interviewee, interviewee_id = self.prepare_judgement(condition)
                    with patch("server._utc_timestamp", return_value=reported_at):
                        for client, pid in ((interviewer, interviewer_id), (interviewee, interviewee_id)):
                            if room["participants"][pid] in reported_roles:
                                self.assertEqual(self.report(client, pid).status_code, 201)
                    true_events = deepcopy(self.report_events(room))
                    self.assertEqual(interviewer.post("/api/rooms/ROOM01/judgement", json={
                        "room_participant_id": interviewer_id, "judgement": "true", "confidence": 80,
                    }).status_code, 201)
                    with patch("server._utc_timestamp", return_value=continued_at), patch("server.monotonic", return_value=100.0):
                        self.assertEqual(interviewer.post("/api/rooms/ROOM01/continue", json={"room_participant_id": interviewer_id}).status_code, 201)
                        self.assertEqual(interviewer.post("/api/rooms/ROOM01/continue", json={"room_participant_id": interviewer_id}).status_code, 409)
                    events = self.report_events(room)
                    self.assertEqual(len(events), 2)
                    self.assertEqual(len({event["event_id"] for event in events}), 2)
                    self.assertCountEqual([event["participant_id"] for event in events], list(room["participant_ids"].values()))
                    for event in events:
                        role = event["event_data"]["role"]
                        reported = role in reported_roles
                        pid = interviewer_id if role == "interviewer" else interviewee_id
                        self.assertEqual(event["participant_id"], room["participant_ids"][pid])
                        self.assertEqual(event["event_data"], {"report_inappropriate": reported, "role": role})
                        self.assertIs(event["event_data"]["report_inappropriate"], reported)
                        self.assertEqual(event["occurred_at"], reported_at if reported else continued_at)
                        self.assertEqual(event["dialogue_number"], 1)
                        self.assertEqual(event["room_id"], room["archive_id"])
                        self.assertEqual(event["room_code"], "ROOM01")
                        if reported:
                            self.assertIn(event, true_events)

    def test_invalid_continue_and_unfinished_dialogues_create_no_false_reports(self):
        room, interviewer, interviewer_id, interviewee, interviewee_id = self.prepare_judgement("control")
        self.assertEqual(interviewer.post("/api/rooms/ROOM01/continue", json={"room_participant_id": interviewer_id}).status_code, 403)
        self.assertEqual(self.report_events(room), [])
        self.assertEqual(interviewer.post("/api/rooms/ROOM01/judgement", json={
            "room_participant_id": interviewer_id, "judgement": "true", "confidence": 80,
        }).status_code, 201)
        self.assertEqual(interviewee.post("/api/rooms/ROOM01/continue", json={"room_participant_id": interviewee_id}).status_code, 403)
        self.assertEqual(interviewer.post("/api/rooms/ROOM01/continue", json={"room_participant_id": interviewee_id}).status_code, 403)
        for client, pid in ((interviewer, interviewer_id), (interviewee, interviewee_id)):
            self.report_poll(client, pid)
        self.assertEqual(self.report_events(room), [])
        self.assertEqual(self.report(interviewee, interviewee_id).status_code, 201)
        self.assertEqual(interviewer.get("/dialogue").status_code, 200)
        self.assertEqual(len(self.report_events(room)), 1)
        self.assertIs(self.report_events(room)[0]["event_data"]["report_inappropriate"], True)

    def test_report_reload_next_dialogue_and_stale_replays(self):
        room, interviewer, interviewer_id, interviewee, interviewee_id = self.prepare_message_turn()
        self.assertEqual(self.report(interviewee, interviewee_id).status_code, 201)
        first_event = deepcopy(self.report_events(room)[0])
        self.assertEqual(interviewee.get("/dialogue").status_code, 200)
        self.assertIs(self.report_poll(interviewee, interviewee_id)["report_inappropriate"], True)
        room["current_claim"]["judgement"] = {"judgement": "true", "confidence": 80, "correct": True}
        with patch("server.monotonic", return_value=100.0):
            self.assertEqual(interviewer.post("/api/rooms/ROOM01/continue", json={"room_participant_id": interviewer_id}).status_code, 201)
            self.assertEqual(self.report(interviewee, interviewee_id).status_code, 200)
            self.assertEqual(self.report(interviewer, interviewer_id).status_code, 409)
        with patch("server.monotonic", return_value=104.0):
            for client in (interviewer, interviewee):
                self.assertEqual(client.get("/dialogue").status_code, 200)
            for client, pid in ((interviewer, interviewer_id), (interviewee, interviewee_id)):
                poll = self.report_poll(client, pid)
                self.assertEqual(poll["dialogue_number"], 2)
                self.assertIs(poll["report_inappropriate"], False)
                self.assertIs(poll["report_available"], True)
            self.assertEqual(self.report(interviewee, interviewee_id, 1).status_code, 200)
            self.assertEqual(self.report(interviewer, interviewer_id, 1).status_code, 409)
            self.assertIs(self.report_poll(interviewee, interviewee_id)["report_inappropriate"], False)
            self.assertEqual(self.report(interviewee, interviewee_id, 2).status_code, 201)
        self.assertIn(first_event, self.report_events(room))
        self.assertEqual(len(self.report_events(room)), 3)

    def test_report_rejects_unreported_mismatched_dialogue(self):
        room, interviewer, interviewer_id, _, _ = self.prepare_message_turn()
        for number in (2, 10):
            self.assertEqual(self.report(interviewer, interviewer_id, number).status_code, 409)
        room["current_claim"]["dialogue_id"] = 2
        room["current_claim_index"] = 1
        self.assertEqual(self.report(interviewer, interviewer_id, 1).status_code, 409)
        self.assertEqual(self.report_events(room), [])

    def test_report_accepts_tenth_dialogue(self):
        room, interviewer, interviewer_id, interviewee, interviewee_id = self.prepare_message_turn()
        room["current_claim"]["dialogue_id"] = 10
        room["current_claim_index"] = 9
        for client, pid in ((interviewer, interviewer_id), (interviewee, interviewee_id)):
            self.assertEqual(self.report(client, pid, 10).status_code, 201)
            poll = self.report_poll(client, pid)
            self.assertEqual(poll["dialogue_number"], 10)
            self.assertIs(poll["report_inappropriate"], True)
        self.assertEqual([event["dialogue_number"] for event in self.report_events(room)], [10, 10])

    def test_report_events_persist_once_through_feedback(self):
        room, interviewer, interviewer_id, interviewee, interviewee_id = self.prepare_message_turn()
        reported_at = "2026-01-01T10:00:15.000+00:00"
        continued_at = "2026-01-01T10:00:50.000+00:00"
        with patch("server._utc_timestamp", return_value=reported_at):
            self.assertEqual(self.report(interviewee, interviewee_id).status_code, 201)
        room["current_claim"]["dialogue_id"] = 1
        room["current_claim"]["judgement"] = {"judgement": "true", "confidence": 80, "correct": True}
        with patch("server._utc_timestamp", return_value=continued_at), patch("server.monotonic", return_value=100.0):
            self.assertEqual(interviewer.post("/api/rooms/ROOM01/continue", json={"room_participant_id": interviewer_id}).status_code, 201)
        buffered = deepcopy(self.report_events(room))
        # Skip the remaining nine dialogues, not the production feedback persistence path.
        room["current_claim"] = None
        room["current_claim_index"] = 10
        room["next_speaker"] = None
        for client in (interviewer, interviewee, interviewer):
            response = client.post("/submit_feedback", data={
                "task_skill": "5", "task_difficulty": "4", "task_motivation": "6",
                "strategy": "Ask focused questions", "additional_feedback": "",
            })
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.location, "/debriefing")
        with server.app.app_context():
            raw_table = Table("raw_test", MetaData(), autoload_with=db.engine)
            saved = db.session.execute(select(raw_table).where(raw_table.c.event_type == "dialogue_report_recorded")).mappings().all()
        self.assertEqual(len(saved), 2)
        self.assertCountEqual([event["event_id"] for event in saved], [event["event_id"] for event in buffered])
        for expected in buffered:
            actual = next(event for event in saved if event["event_id"] == expected["event_id"])
            for key in ("participant_id", "room_id", "room_code", "dialogue_number", "event_data"):
                self.assertEqual(actual[key], expected[key])
            self.assertEqual(actual["occurred_at"], datetime.fromisoformat(expected["occurred_at"]).replace(tzinfo=None))

    def test_report_requires_human_verification(self):
        room, interviewer, interviewer_id, _, _ = self.prepare_message_turn()
        with patch.dict(server.app.config, TURNSTILE_ENABLED=True), patch("server._human_verification_configured", return_value=True), patch("server.urlopen") as upstream:
            response = self.report(interviewer, interviewer_id)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["verification_url"], "/verify-human")
        upstream.assert_not_called()
        self.assertEqual(self.report_events(room), [])

    def test_final_continue_routes_both_participants_to_feedback(self):
        self.pair()
        room = server.rooms["ROOM01"]
        clients = {"first": self.first, "second": self.second}
        ready_pair(self, tuple(clients.values()))
        interviewer_id = next(pid for pid, role in room["participants"].items() if role == "interviewer")
        interviewee_id = next(pid for pid, role in room["participants"].items() if role == "interviewee")
        for client in clients.values():
            self.assertEqual(client.get("/dialogue").status_code, 200)
        self.assertEqual(self.first.get("/feedback").location, "/dialogue")
        room["current_claim_index"] = 9
        room["current_claim"]["dialogue_id"] = 10
        room["current_claim"]["question_turns_ended"] = True
        room["current_claim"]["judgement"] = {"judgement": "true", "confidence": 80, "correct": True}

        with patch("server.monotonic", return_value=100.0) as clock:
            continued = clients[interviewer_id].post(
                "/api/rooms/ROOM01/continue",
                json={"room_participant_id": interviewer_id},
            )
            self.assertEqual(continued.status_code, 201)
            self.assertEqual(room["current_claim_index"], 9)
            self.assertIsNotNone(room["current_claim"])

            clock.return_value = 101.0
            countdown = clients[interviewee_id].get(
                f"/api/rooms/ROOM01/messages?room_participant_id={interviewee_id}"
            ).get_json()
            self.assertEqual(countdown["seconds_remaining"], 2.0)
            self.assertEqual(countdown["dialogue_number"], 10)
            self.assertFalse(countdown["transition_complete"])
            self.assertEqual(room["current_claim_index"], 9)
            interviewer_countdown = clients[interviewer_id].get(
                f"/api/rooms/ROOM01/messages?room_participant_id={interviewer_id}"
            ).get_json()
            self.assertEqual(interviewer_countdown["seconds_remaining"], countdown["seconds_remaining"])
            self.assertEqual(interviewer_countdown["dialogue_number"], countdown["dialogue_number"])

            clock.return_value = 104.0
            for participant_id, client in clients.items():
                with self.subTest(participant_id=participant_id):
                    poll = client.get(f"/api/rooms/ROOM01/messages?room_participant_id={participant_id}")
                    self.assertTrue(poll.get_json()["dialogue_complete"])
                    self.assertTrue(poll.get_json()["transition_complete"])
                    self.assertIsNone(poll.get_json()["dialogue_number"])
                    self.assertEqual(room["current_claim_index"], 10)
                    self.assertIsNone(room["current_claim"])
                    self.assertEqual(client.get("/dialogue").location, "/feedback")
                    feedback = client.get("/feedback")
                    self.assertEqual(feedback.status_code, 200)
                    self.assertIn(b"Thank you for completing all the dialogues.", feedback.data)
        self.assertNotIn("transition_pending", room)
        self.assertNotIn("transition_end", room)

    def test_feedback_submission_requires_all_ten_dialogues(self):
        self.pair()
        room = server.rooms["ROOM01"]
        room["ready"].update(room["participants"])

        response = self.first.post("/submit_feedback", data={})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/dialogue")
        self.assertNotIn("feedback_submissions", room)

    def test_feedback_validates_ratings_and_five_word_strategy_limit(self):
        room = self.complete_dialogues()
        response = self.first.post("/submit_feedback", data={
            "task_skill": "8",
            "task_difficulty": "4",
            "task_motivation": "",
            "strategy": "one two three four five six",
            "additional_feedback": "Optional note",
        })

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Choose one rating from 1 to 7.", response.data)
        self.assertIn(b"Use no more than five words.", response.data)
        self.assertIn(b'value="4" checked', response.data)
        self.assertEqual(room.get("feedback_submissions", {}), {})

    def test_feedback_saves_once_in_memory_and_redirects_to_debriefing(self):
        room = self.complete_dialogues()
        response = self.first.post("/submit_feedback", data={
            "task_skill": "6",
            "task_difficulty": "2",
            "task_motivation": "7",
            "strategy": "Ask focused follow-up questions",
            "additional_feedback": "",
        })

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/debriefing")
        saved = room["feedback_submissions"]["first"]
        self.assertEqual(saved["task_skill"], 6)
        self.assertEqual(saved["task_difficulty"], 2)
        self.assertEqual(saved["task_motivation"], 7)
        self.assertEqual(saved["strategy"], "Ask focused follow-up questions")
        self.assertEqual(saved["additional_feedback"], "")
        self.assertIn("timestamp", saved)

        duplicate = self.first.post("/submit_feedback", data={
            "task_skill": "1",
            "task_difficulty": "1",
            "task_motivation": "1",
            "strategy": "Changed answer",
            "additional_feedback": "Changed note",
        })
        self.assertEqual(duplicate.status_code, 302)
        self.assertEqual(duplicate.location, "/debriefing")
        self.assertEqual(room["feedback_submissions"]["first"], saved)

        second_feedback = self.second.post("/submit_feedback", data={
            "task_skill": "5",
            "task_difficulty": "3",
            "task_motivation": "6",
            "strategy": "Ask focused questions",
            "additional_feedback": "",
        })

        self.assertEqual(second_feedback.status_code, 302)
        self.assertEqual(second_feedback.location, "/debriefing")
        second_saved = room["feedback_submissions"]["second"]
        self.assertEqual(second_saved["task_skill"], 5)
        self.assertEqual(second_saved["task_difficulty"], 3)
        self.assertEqual(second_saved["task_motivation"], 6)
        self.assertEqual(second_saved["strategy"], "Ask focused questions")

        # A valid feedback submit stores the room's events and both participants' event buffers in raw_test.
        with server.app.app_context():
            raw_table = Table("raw_test", MetaData(), autoload_with=db.engine)
            saved_events = db.session.execute(select(raw_table)).mappings().all()
        self.assertIn("room_paired", {event["event_type"] for event in saved_events})

        with self.first.session_transaction() as browser_session:
            first_participant_id = browser_session["participant_id"]
        with self.second.session_transaction() as browser_session:
            second_participant_id = browser_session["participant_id"]

        server.study_sessions[first_participant_id]["study_started_at"] = "2026-01-01T10:00:00.000+00:00"
        server.study_sessions[second_participant_id]["study_started_at"] = "2026-01-01T10:00:00.000+00:00"

        for participant_id in (first_participant_id, second_participant_id):
            visit = {
                "sequence": 1,
                "page_name": "study-ended",
                "entered_at": "2026-01-01T10:01:00.000+00:00",
                "exited_at": None,
                "duration_seconds": None,
                "event_id": f"page-visit-{participant_id}",
            }
            state = server.study_sessions[participant_id]
            state["page_visits"] = [visit]
            state["open_page_visit"] = visit
            state.setdefault("raw_events", []).append({
                "event_id": visit["event_id"],
                "participant_id": participant_id,
                "room_id": room["archive_id"],
                "room_code": "ROOM01",
                "event_type": "page_visit",
                "dialogue_number": None,
                "turn_number": None,
                "occurred_at": None,
                "started_at": visit["entered_at"],
                "ended_at": None,
                "duration_seconds": None,
                "event_data": {"page_name": "study-ended"},
            })

        first_redirect_time = "2026-01-01T10:02:00.000+00:00"
        second_redirect_time = "2026-01-01T10:03:00.000+00:00"

        with patch("server._utc_timestamp", side_effect=(first_redirect_time, second_redirect_time)), patch.dict(
            server.app.config, {"PROLIFIC_COMPLETION_URL": "https://prolific.example/complete"},
        ):
            response = self.first.get("/complete-study")
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.location, "https://prolific.example/complete")
            self.assertIsNone(room.get("completed_at"))
            second_response = self.second.get("/complete-study")

        self.assertEqual(second_response.status_code, 302)
        first_state = server.study_sessions[first_participant_id]
        self.assertEqual(first_state["prolific_redirect_at"], first_redirect_time)
        self.assertEqual(first_state["duration_seconds"], 120.0)
        first_completion_events = [event for event in first_state["raw_events"] if event["event_type"] == "study_completed"]
        self.assertEqual(len(first_completion_events), 1)
        self.assertEqual(first_completion_events[0]["ended_at"], first_redirect_time)
        self.assertEqual(first_state["page_visits"][0]["exited_at"], first_redirect_time)
        self.assertEqual(first_state["page_visits"][0]["duration_seconds"], 60.0)
        second_state = server.study_sessions[second_participant_id]
        self.assertEqual(second_state["prolific_redirect_at"], second_redirect_time)
        self.assertEqual(second_state["duration_seconds"], 180.0)
        second_completion_events = [event for event in second_state["raw_events"] if event["event_type"] == "study_completed"]
        self.assertEqual(len(second_completion_events), 1)
        self.assertEqual(second_completion_events[0]["ended_at"], second_redirect_time)
        self.assertEqual(room["completed_at"], second_redirect_time)
        self.assertEqual(room["participants_completed_at"]["first"], first_redirect_time)
        self.assertEqual(room["participants_completed_at"]["second"], second_redirect_time)

        with server.app.app_context():
            raw_table = Table("raw_test", MetaData(), autoload_with=db.engine)
            raw_rows = db.session.execute(select(raw_table)).mappings().all()
            completion_events = [row for row in raw_rows if row["event_type"] == "study_completed"]
            self.assertCountEqual(
                [row["participant_id"] for row in completion_events],
                [first_participant_id, second_participant_id],
            )
            saved_visits = {row["event_id"]: row for row in raw_rows if row["event_type"] == "page_visit"}
            first_visit = saved_visits[f"page-visit-{first_participant_id}"]
            second_visit = saved_visits[f"page-visit-{second_participant_id}"]
            self.assertEqual(first_visit["ended_at"], datetime.fromisoformat(first_redirect_time).replace(tzinfo=None))
            self.assertEqual(first_visit["duration_seconds"], 60.0)
            self.assertEqual(second_visit["ended_at"], datetime.fromisoformat(second_redirect_time).replace(tzinfo=None))
            self.assertEqual(second_visit["duration_seconds"], 120.0)

    def test_interviewer_category_can_overlap_with_interviewee_reply(self):
        room, interviewer, interviewer_id, interviewee, interviewee_id = self.prepare_message_turn()
        endpoint = "/api/rooms/ROOM01/messages"

        sent_question = interviewer.post(endpoint, json={
            "room_participant_id": interviewer_id,
            "text": "What did you enjoy about the city?",
        })
        self.assertEqual(sent_question.status_code, 201)
        self.assertEqual(room["current_claim"]["interviewer_question_count"], 1)
        self.assertEqual(room["next_speaker"], "interviewee")
        pending_message = room["messages"][-1]
        self.assertIsNone(pending_message.get("question_type"))
        self.assertEqual(
            room["current_claim"]["pending_question_type_message_id"],
            pending_message["id"],
        )
        interviewer_poll = interviewer.get(endpoint, query_string={"room_participant_id": interviewer_id}).get_json()
        self.assertIs(interviewer_poll["can_send"], False)
        self.assertIs(interviewer_poll["question_type_pending"], True)
        self.assertEqual(interviewer_poll["question_number"], 1)

        # The interviewee can reply while the interviewer classifies the sent question.
        interviewee_poll = interviewee.get(endpoint, query_string={"room_participant_id": interviewee_id}).get_json()
        self.assertIs(interviewee_poll["can_send"], True)
        self.assertNotIn("question_type_pending", interviewee_poll)
        interviewer_repeat = interviewer.post(endpoint, json={
            "room_participant_id": interviewer_id,
            "text": "A second question cannot be sent yet.",
        })
        self.assertEqual(interviewer_repeat.status_code, 403)
        overlapping_reply = interviewee.post(endpoint, json={
            "room_participant_id": interviewee_id,
            "text": "I enjoyed the museums.",
        })
        self.assertEqual(overlapping_reply.status_code, 201)
        self.assertEqual(room["next_speaker"], "interviewer")
        interviewer_after_reply = interviewer.get(endpoint, query_string={"room_participant_id": interviewer_id}).get_json()
        self.assertIs(interviewer_after_reply["can_send"], False)
        self.assertIs(interviewer_after_reply["question_type_pending"], True)
        blocked_next_question = interviewer.post(endpoint, json={
            "room_participant_id": interviewer_id,
            "text": "The next question must wait for classification.",
        })
        self.assertEqual(blocked_next_question.status_code, 403)
        self.assertIn("categorize", blocked_next_question.get_json()["error"].lower())

        invalid_category = interviewer.post("/api/rooms/ROOM01/question-type", json={
            "room_participant_id": interviewer_id,
            "question_type": "unsupported",
        })
        self.assertEqual(invalid_category.status_code, 400)
        self.assertEqual(room["next_speaker"], "interviewer")

        accepted = interviewer.post("/api/rooms/ROOM01/question-type", json={
            "room_participant_id": interviewer_id,
            "question_type": "open-ended",
        })
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(pending_message["question_type"], "open-ended")
        self.assertEqual(pending_message["role"], "interviewer")
        self.assertNotIn("pending_question_type_message_id", room["current_claim"])
        self.assertEqual(room["next_speaker"], "interviewer")
        self.assertIs(interviewer.get(endpoint, query_string={"room_participant_id": interviewer_id}).get_json()["can_send"], True)
        rating = interviewee.post("/api/rooms/ROOM01/question-heat", json={
            "room_participant_id": interviewee_id,
            "heat_rating": 3,
            "dialogue_number": 1,
            "turn_number": 1,
        })
        self.assertEqual(rating.status_code, 201)
        self.assertIs(interviewer.get(endpoint, query_string={"room_participant_id": interviewer_id}).get_json()["can_send"], True)

        # Neither the interviewer nor interviewee receives the server-only category through polling.
        for client, participant_id in ((interviewer, interviewer_id), (interviewee, interviewee_id)):
            poll = client.get(endpoint, query_string={"room_participant_id": participant_id}).get_json()
            question = next(message for message in poll["messages"] if message["id"] == pending_message["id"])
            self.assertNotIn("question_type", question)

        interviewer_poll = interviewer.get(endpoint, query_string={"room_participant_id": interviewer_id}).get_json()
        self.assertNotIn("question_type_pending", interviewer_poll)
        self.assertIs(interviewer_poll["can_send"], True)

    def test_interviewer_next_question_overlaps_rating_without_replacing_pending_target(self):
        room, interviewer, interviewer_id, interviewee, interviewee_id = self.prepare_message_turn()
        message_endpoint = "/api/rooms/ROOM01/messages"
        question_response = interviewer.post(message_endpoint, json={
            "room_participant_id": interviewer_id,
            "text": "What did you enjoy about the city?",
        })
        self.assertEqual(question_response.status_code, 201)
        question_event = next(
            event for event in room["raw_events"]
            if event["event_type"] == "message_sent" and event["event_data"]["role"] == "interviewer"
        )
        premature_rating = interviewee.post("/api/rooms/ROOM01/question-heat", json={
            "room_participant_id": interviewee_id,
            "heat_rating": 4,
            "dialogue_number": 1,
            "turn_number": 1,
        })
        self.assertEqual(premature_rating.status_code, 403)

        answer = interviewee.post(message_endpoint, json={
            "room_participant_id": interviewee_id,
            "text": "I enjoyed the museums.",
        })
        self.assertEqual(answer.status_code, 201)
        interviewee_poll = interviewee.get(
            message_endpoint, query_string={"room_participant_id": interviewee_id},
        ).get_json()
        interviewer_poll = interviewer.get(
            message_endpoint, query_string={"room_participant_id": interviewer_id},
        ).get_json()
        self.assertIs(interviewee_poll["question_heat_pending"], True)
        self.assertNotIn("question_heat_pending", interviewer_poll)
        self.assertIs(interviewer_poll["judgement_available"], False)

        category = interviewer.post("/api/rooms/ROOM01/question-type", json={
            "room_participant_id": interviewer_id,
            "question_type": "open-ended",
        })
        self.assertEqual(category.status_code, 200)
        self.assertIs(interviewer.get(
            message_endpoint, query_string={"room_participant_id": interviewer_id},
        ).get_json()["can_send"], True)
        self.assertEqual(interviewer.post("/api/rooms/ROOM01/typing", json={
            "room_participant_id": interviewer_id,
        }).status_code, 200)
        next_question = interviewer.post(message_endpoint, json={
            "room_participant_id": interviewer_id,
            "text": "What else stands out?",
        })
        self.assertEqual(next_question.status_code, 201)
        next_question_event_id = room["messages"][-1]["raw_event_id"]
        self.assertEqual(room["current_claim"]["interviewer_question_count"], 2)
        self.assertEqual(room["current_claim"]["pending_question_heat_event_id"], question_event["event_id"])
        interviewee_poll = interviewee.get(
            message_endpoint, query_string={"room_participant_id": interviewee_id},
        ).get_json()
        self.assertIs(interviewee_poll["can_send"], False)
        self.assertIs(interviewee_poll["question_heat_pending"], True)
        self.assertEqual(interviewee_poll["question_heat_turn_number"], 1)
        self.assertEqual(interviewee_poll["question_number"], 2)
        interviewer_poll = interviewer.get(
            message_endpoint, query_string={"room_participant_id": interviewer_id},
        ).get_json()
        for private_key in ("question_heat_pending", "question_heat_turn_number"):
            self.assertNotIn(private_key, interviewer_poll)

        # Neither a direct answer nor a typing ping may bypass the interviewee's own rating.
        before_rejected_actions = deepcopy(room)
        for suffix, extra in (("messages", {"text": "An answer before rating."}), ("typing", {})):
            with self.subTest(blocked_action=suffix):
                rejected = interviewee.post(f"/api/rooms/ROOM01/{suffix}", json={
                    "room_participant_id": interviewee_id, **extra,
                })
                self.assertEqual(rejected.status_code, 403)
                self.assertEqual(room, before_rejected_actions)

        wrong_role = interviewer.post("/api/rooms/ROOM01/question-heat", json={
            "room_participant_id": interviewer_id,
            "heat_rating": 4,
            "dialogue_number": 1,
            "turn_number": 1,
        })
        self.assertEqual(wrong_role.status_code, 403)
        for invalid_rating in (0, 6, True, "4"):
            with self.subTest(invalid_rating=invalid_rating):
                rejected = interviewee.post("/api/rooms/ROOM01/question-heat", json={
                    "room_participant_id": interviewee_id,
                    "heat_rating": invalid_rating,
                    "dialogue_number": 1,
                    "turn_number": 1,
                })
                self.assertEqual(rejected.status_code, 400)

        rated_at = "2026-01-01T10:06:01.000+00:00"
        with patch("server._utc_timestamp", return_value=rated_at):
            rating = interviewee.post("/api/rooms/ROOM01/question-heat", json={
                "room_participant_id": interviewee_id,
                "heat_rating": 4,
                "dialogue_number": 1,
                "turn_number": 1,
            })
        self.assertEqual(rating.status_code, 201)
        rating_events = [event for event in room["raw_events"] if event["event_type"] == "question_heat_rated"]
        self.assertEqual(len(rating_events), 1)
        self.assertEqual(rating_events[0]["participant_id"], room["participant_ids"][interviewee_id])
        self.assertEqual(rating_events[0]["dialogue_number"], 1)
        self.assertEqual(rating_events[0]["turn_number"], 1)
        self.assertEqual(rating_events[0]["occurred_at"], rated_at)
        self.assertEqual(rating_events[0]["event_data"], {
            "target_event_id": question_event["event_id"],
            "heat_rating": 4,
        })
        self.assertNotIn("pending_question_heat_event_id", room["current_claim"])
        repeated_rating = interviewee.post("/api/rooms/ROOM01/question-heat", json={
            "room_participant_id": interviewee_id,
            "heat_rating": 4,
            "dialogue_number": 1,
            "turn_number": 1,
        })
        self.assertEqual(repeated_rating.status_code, 200)
        conflicting_rating = interviewee.post("/api/rooms/ROOM01/question-heat", json={
            "room_participant_id": interviewee_id,
            "heat_rating": 5,
            "dialogue_number": 1,
            "turn_number": 1,
        })
        self.assertEqual(conflicting_rating.status_code, 409)
        self.assertEqual(len([event for event in room["raw_events"] if event["event_type"] == "question_heat_rated"]), 1)
        self.assertIs(interviewee.get(
            message_endpoint, query_string={"room_participant_id": interviewee_id},
        ).get_json()["can_send"], True)
        self.assertEqual(interviewee.post("/api/rooms/ROOM01/typing", json={
            "room_participant_id": interviewee_id,
        }).status_code, 200)
        next_answer = interviewee.post(message_endpoint, json={
            "room_participant_id": interviewee_id,
            "text": "The architecture was memorable.",
        })
        self.assertEqual(next_answer.status_code, 201)
        self.assertEqual(room["messages"][-1]["turn_number"], 2)
        self.assertEqual(room["current_claim"]["pending_question_heat_event_id"], next_question_event_id)
        wrong_turn = interviewee.post("/api/rooms/ROOM01/question-heat", json={
            "room_participant_id": interviewee_id,
            "heat_rating": 4,
            "dialogue_number": 1,
            "turn_number": 3,
        })
        self.assertEqual(wrong_turn.status_code, 409)
        stale_retry = interviewee.post("/api/rooms/ROOM01/question-heat", json={
            "room_participant_id": interviewee_id,
            "heat_rating": 4,
            "dialogue_number": 1,
            "turn_number": 1,
        })
        self.assertEqual(stale_retry.status_code, 200)
        self.assertEqual(room["current_claim"]["pending_question_heat_event_id"], next_question_event_id)
        current_rating = interviewee.post("/api/rooms/ROOM01/question-heat", json={
            "room_participant_id": interviewee_id,
            "heat_rating": 2,
            "dialogue_number": 1,
            "turn_number": 2,
        })
        self.assertEqual(current_rating.status_code, 201)
        next_category = interviewer.post("/api/rooms/ROOM01/question-type", json={
            "room_participant_id": interviewer_id,
            "question_type": "follow-up",
        })
        self.assertEqual(next_category.status_code, 200)

        # A delayed retry from question 1 must not be reinterpreted as a question 1 rating in a later dialogue.
        room["current_claim"]["dialogue_id"] = 2
        room["current_claim"]["question_turns_ended"] = False
        room["current_claim"]["interviewer_question_count"] = 1
        room["current_claim"].pop("pending_question_heat_event_id", None)
        next_question = interviewer.post(message_endpoint, json={
            "room_participant_id": interviewer_id,
            "text": "A question in the next dialogue?",
        })
        self.assertEqual(next_question.status_code, 201)
        next_answer = interviewee.post(message_endpoint, json={
            "room_participant_id": interviewee_id,
            "text": "A new dialogue answer.",
        })
        self.assertEqual(next_answer.status_code, 201)
        wrong_dialogue = interviewee.post("/api/rooms/ROOM01/question-heat", json={
            "room_participant_id": interviewee_id,
            "heat_rating": 4,
            "dialogue_number": 99,
            "turn_number": 2,
        })
        self.assertEqual(wrong_dialogue.status_code, 409)
        replay_from_old_dialogue = interviewee.post("/api/rooms/ROOM01/question-heat", json={
            "room_participant_id": interviewee_id,
            "heat_rating": 4,
            "dialogue_number": 1,
            "turn_number": 1,
        })
        self.assertEqual(replay_from_old_dialogue.status_code, 200)
        current_dialogue_rating = interviewee.post("/api/rooms/ROOM01/question-heat", json={
            "room_participant_id": interviewee_id,
            "heat_rating": 2,
            "dialogue_number": 2,
            "turn_number": 2,
        })
        self.assertEqual(current_dialogue_rating.status_code, 201)
        self.assertEqual(
            len([event for event in room["raw_events"] if event["event_type"] == "question_heat_rated"]),
            3,
        )

    def test_final_question_rating_is_required_before_judgement(self):
        room, interviewer, interviewer_id, interviewee, interviewee_id = self.prepare_message_turn()
        room["current_claim"]["interviewer_question_count"] = 9
        message_endpoint = "/api/rooms/ROOM01/messages"
        question = interviewer.post(message_endpoint, json={
            "room_participant_id": interviewer_id,
            "text": "What is one final detail?",
        })
        self.assertEqual(question.status_code, 201)
        question_event = next(
            event for event in room["raw_events"]
            if event["event_type"] == "message_sent" and event["event_data"]["role"] == "interviewer"
        )
        answer = interviewee.post(message_endpoint, json={
            "room_participant_id": interviewee_id,
            "text": "That is my final answer.",
        })
        self.assertEqual(answer.status_code, 201)
        self.assertIs(room["current_claim"]["question_turns_ended"], True)

        categorized = interviewer.post("/api/rooms/ROOM01/question-type", json={
            "room_participant_id": interviewer_id,
            "question_type": "follow-up",
        })
        self.assertEqual(categorized.status_code, 200)
        judgement_endpoint = "/api/rooms/ROOM01/judgement"
        premature_judgement = interviewer.post(judgement_endpoint, json={
            "room_participant_id": interviewer_id,
            "judgement": "true",
            "confidence": 80,
        })
        self.assertEqual(premature_judgement.status_code, 403)

        rating = interviewee.post("/api/rooms/ROOM01/question-heat", json={
            "room_participant_id": interviewee_id,
            "heat_rating": 3,
            "dialogue_number": 1,
            "turn_number": 10,
        })
        self.assertEqual(rating.status_code, 201)
        rating_event = next(event for event in room["raw_events"] if event["event_type"] == "question_heat_rated")
        self.assertEqual(rating_event["event_data"]["target_event_id"], question_event["event_id"])
        interviewer_poll = interviewer.get(
            "/api/rooms/ROOM01/messages", query_string={"room_participant_id": interviewer_id},
        ).get_json()
        self.assertIs(interviewer_poll["judgement_available"], True)
        accepted_judgement = interviewer.post(judgement_endpoint, json={
            "room_participant_id": interviewer_id,
            "judgement": "true",
            "confidence": 80,
        })
        self.assertEqual(accepted_judgement.status_code, 201)
        self.assertIn("not available yet", premature_judgement.get_json()["error"].lower())
        self.assertNotIn("rate", premature_judgement.get_json()["error"].lower())

    def test_concurrent_identical_heat_ratings_create_one_event(self):
        room, interviewer, interviewer_id, interviewee, interviewee_id = self.prepare_message_turn()
        question = interviewer.post("/api/rooms/ROOM01/messages", json={
            "room_participant_id": interviewer_id,
            "text": "What detail stood out?",
        })
        self.assertEqual(question.status_code, 201)
        answer = interviewee.post("/api/rooms/ROOM01/messages", json={
            "room_participant_id": interviewee_id,
            "text": "The old town was memorable.",
        })
        self.assertEqual(answer.status_code, 201)
        with interviewee.session_transaction() as browser_session:
            interviewee_session = dict(browser_session)

        def submit_rating():
            client = server.app.test_client()
            with client.session_transaction() as browser_session:
                browser_session.update(interviewee_session)
            return client.post("/api/rooms/ROOM01/question-heat", json={
                "room_participant_id": interviewee_id,
                "heat_rating": 4,
                "dialogue_number": 1,
                "turn_number": 1,
            }).status_code

        with ThreadPoolExecutor(max_workers=2) as executor:
            statuses = list(executor.map(lambda _: submit_rating(), range(2)))
        self.assertCountEqual(statuses, [200, 201])
        ratings = [event for event in room["raw_events"] if event["event_type"] == "question_heat_rated"]
        self.assertEqual(len(ratings), 1)

    def test_interviewee_messages_reject_category_and_store_no_category(self):
        room, interviewer, interviewer_id, interviewee, interviewee_id = self.prepare_message_turn()
        endpoint = "/api/rooms/ROOM01/messages"

        bypassed_category = interviewer.post(endpoint, json={
            "room_participant_id": interviewer_id,
            "text": "What did you enjoy about the city?",
            "question_type": "follow-up",
        })
        self.assertEqual(bypassed_category.status_code, 400)
        self.assertEqual(len(room["messages"]), 1)

        interviewer_question = interviewer.post(endpoint, json={
            "room_participant_id": interviewer_id,
            "text": "What did you enjoy about the city?",
        })
        self.assertEqual(interviewer_question.status_code, 201)
        self.assertEqual(room["next_speaker"], "interviewee")

        rejected_answer_category = interviewee.post(endpoint, json={
            "room_participant_id": interviewee_id,
            "text": "I enjoyed the museums.",
            "question_type": "probing",
        })
        self.assertEqual(rejected_answer_category.status_code, 400)
        self.assertEqual(room["next_speaker"], "interviewee")
        self.assertEqual(len(room["messages"]), 2)

        accepted_answer = interviewee.post(endpoint, json={
            "room_participant_id": interviewee_id,
            "text": "I enjoyed the museums.",
        })
        self.assertEqual(accepted_answer.status_code, 201)
        self.assertEqual(room["next_speaker"], "interviewer")

        category = interviewer.post("/api/rooms/ROOM01/question-type", json={
            "room_participant_id": interviewer_id,
            "question_type": "follow-up",
        })
        self.assertEqual(category.status_code, 200)
        self.assertEqual(room["next_speaker"], "interviewer")
        self.assertIs(interviewer.get(endpoint, query_string={"room_participant_id": interviewer_id}).get_json()["can_send"], True)
        rating = interviewee.post("/api/rooms/ROOM01/question-heat", json={
            "room_participant_id": interviewee_id,
            "heat_rating": 4,
            "dialogue_number": 1,
            "turn_number": 1,
        })
        self.assertEqual(rating.status_code, 201)
        self.assertIs(interviewer.get(endpoint, query_string={"room_participant_id": interviewer_id}).get_json()["can_send"], True)
        self.assertNotIn("question_type", room["messages"][-1])
        self.assertNotIn("question_type", accepted_answer.get_json()["message"])
        for client, participant_id in ((interviewer, interviewer_id), (interviewee, interviewee_id)):
            poll = client.get(endpoint, query_string={"room_participant_id": participant_id}).get_json()
            self.assertTrue(all("question_type" not in message for message in poll["messages"]))

    def test_message_poll_only_returns_messages_from_active_dialogue(self):
        self.pair()
        room = server.rooms["ROOM01"]
        ready_pair(self, (self.first, self.second))
        for client in (self.first, self.second):
            self.assertEqual(client.get("/dialogue").status_code, 200)
        interviewer_id = next(pid for pid, role in room["participants"].items() if role == "interviewer")
        interviewer_client = self.first if interviewer_id == "first" else self.second
        room["messages"].append({
            "id": len(room["messages"]) + 1,
            "room_participant_id": interviewer_id,
            "role": "interviewer",
            "text": "Previous dialogue question",
            "timestamp": "server timestamp",
            "is_claim": False,
        })

        # Simulate the server advancing to dialogue two while preserving room history.
        room["current_claim_index"] = 1
        room["current_claim"] = None
        room["next_speaker"] = None
        next_dialogue = interviewer_client.get("/dialogue")
        self.assertEqual(next_dialogue.status_code, 200)

        current_messages = interviewer_client.get(
            f"/api/rooms/ROOM01/messages?room_participant_id={interviewer_id}"
        ).get_json()["messages"]

        self.assertEqual(len(room["messages"]), 3)  # Keep both dialogues in the room's server-side history.
        self.assertEqual(len(current_messages), 1)  # Show only the active dialogue in this browser view.
        self.assertTrue(current_messages[0]["is_claim"])
        self.assertIn("I have visited ", current_messages[0]["text"])

    def test_role_instruction_template_is_selected_by_role_and_condition(self):
        original_configuration = server.STUDY_CONFIGURATION
        test_configuration = deepcopy(original_configuration)
        conditions = test_configuration["condition_allocation"]["conditions"]
        for condition_name, condition in conditions.items():
            for role, instruction in condition["role_instructions"].items():
                instruction["text"] = f"<p>{condition_name}-{role}-only</p>"
            test_configuration["phases"][0]["announcement"][condition_name] = f"Initial announcement for {condition_name}."
        server.STUDY_CONFIGURATION = test_configuration
        try:
            self.pair()
            room = server.rooms["ROOM01"]
            interviewer_id = next(
                participant_id
                for participant_id, role in room["participants"].items()
                if role == "interviewer"
            )
            clients = {"first": self.first, "second": self.second}

            def capture_fragment(_template_name, **context):
                # Only the selected trusted fragment is passed to rendering; the condition label stays server-side.
                self.assertNotIn("condition", context)
                self.assertNotIn("conditions", context)
                self.assertEqual(context["initial_phase_text"],
                                 test_configuration["phases"][0]["announcement"][condition_name])
                return context["role_instruction_html"]

            for condition_name, condition in conditions.items():
                room["conditions"] = {interviewer_id: condition_name}
                for participant_id, role in room["participants"].items():
                    with self.subTest(condition=condition_name, role=role):
                        expected_text = condition["role_instructions"][role]["text"]
                        with patch("server.render_template", side_effect=capture_fragment):
                            response = clients[participant_id].get("/role-instructions")
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.get_data(as_text=True), expected_text)
                        self.assertEqual(response.headers["Cache-Control"], "no-store")
                        rendered = clients[participant_id].get("/role-instructions")
                        self.assertEqual(rendered.status_code, 200)
                        self.assertIn(expected_text.encode(), rendered.data)
                        self.assertIn(test_configuration["phases"][0]["announcement"][condition_name].encode(),
                                      rendered.data)
                        for other_condition in conditions:
                            if other_condition != condition_name:
                                self.assertNotIn(test_configuration["phases"][0]["announcement"][other_condition].encode(),
                                                 rendered.data)
                        self.assertEqual(rendered.data.count(b'type="submit"'), 1)
                        self.assertNotIn(b'action="/study-phase"', rendered.data)
        finally:
            server.STUDY_CONFIGURATION = original_configuration

    def test_full_lifecycle_private_instructions_and_both_ready(self):
        self.assertEqual(self.first.get("/dialogue").location, "/room")
        self.assertEqual(self.first.get("/role-instructions").location, "/room")
        self.first.post("/role-instructions")
        self.first.post("/api/rooms", json={"room_participant_id": "first"})
        self.assertEqual(self.first.get("/role-instructions").location, "/room")
        self.assertEqual(server.rooms["ROOM01"]["ready"], set())
        self.second.post("/api/rooms", json={"room_participant_id": "second"})
        for client, pid, other_pid in ((self.first, "first", "second"), (self.second, "second", "first")):
            status = self.status(client)
            self.assertEqual(set(status), {"code", "status", "role", "chat_ready"})
            self.assertFalse(status["chat_ready"])
            role = status["role"]
            other_role = "interviewee" if role == "interviewer" else "interviewer"
            response = client.get(f"/role-instructions?role={other_role}&chat-role={other_role}")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            private_text = {
                "interviewer": b"Your task is to decide whether their claim about visiting a city is true.",
                "interviewee": b"Your task is to convince them that your claim about visiting a city is true.",
            }
            self.assertIn(private_text[role], response.data)
            self.assertNotIn(private_text[other_role], response.data)
            self.assertNotIn(other_pid.encode(), response.data)
            self.assertIn(b"I'm ready", response.data)
            self.assertEqual(client.get("/dialogue").location, "/role-instructions")
            self.assert_chat_blocked(client, pid)
        self.assertEqual(server.rooms["ROOM01"]["ready"], set())

        self.assertEqual(self.first.post("/role-instructions").location, "/role-instructions")
        for _ in range(2):
            response = self.first.get("/role-instructions")
            self.assertIn(b"Waiting for your partner", response.data)
            self.assertIn(b"Please keep this page open while you are waiting.", response.data)
            self.assertIn(b"role-instructions-card--waiting", response.data)
            self.assertIn(b'id="readiness-motion-toggle"', response.data)
            self.assertNotIn(b"I'm ready", response.data)
            self.first.post("/role-instructions")
            self.first.post("/api/rooms", json={"room_participant_id": "first"})
            self.first.get("/room")
            self.assertEqual(server.rooms["ROOM01"]["ready"], {"first"})
        self.assertFalse(self.status(self.first)["chat_ready"])
        self.assertFalse(self.status(self.second)["chat_ready"])
        self.assert_chat_blocked(self.first, "first")
        self.assert_chat_blocked(self.second, "second")
        self.assertEqual(server.rooms["ROOM01"]["messages"], [])

        self.second.post("/role-instructions")
        ready_events = [event for event in server.rooms["ROOM01"]["raw_events"] if event["event_type"] == "participant_ready"]
        self.assertEqual(len(ready_events), 2)
        self.assertCountEqual(
            [event["participant_id"] for event in ready_events],
            list(server.rooms["ROOM01"]["participant_ids"].values()),
        )
        self.assertCountEqual(
            [event["event_data"]["role"] for event in ready_events],
            ["interviewer", "interviewee"],
        )
        assert_initial_phase_acknowledged(self, (self.first, self.second))
        for client, pid in ((self.first, "first"), (self.second, "second")):
            early_typing = client.post(
                "/api/rooms/ROOM01/typing",
                json={"room_participant_id": pid},
            )
            self.assertEqual(early_typing.status_code, 403)
            self.assertIn("opening claim", early_typing.get_json()["error"])
            early_message = client.post(
                "/api/rooms/ROOM01/messages",
                json={"room_participant_id": pid, "text": "Too early"},
            )
            self.assertEqual(early_message.status_code, 403)
            self.assertIn("opening claim", early_message.get_json()["error"])
        self.assertEqual(server.rooms["ROOM01"]["messages"], [])
        self.assertIsNone(server.rooms["ROOM01"]["current_claim"])
        self.assertEqual(server.rooms["ROOM01"]["typing"], {})

        clients_by_role = {}
        for client, pid in ((self.first, "first"), (self.second, "second")):
            status = self.status(client)
            self.assertTrue(status["chat_ready"])
            self.assertEqual(client.get("/role-instructions").location, "/dialogue")
            dialogue_response = client.get("/dialogue")
            self.assertEqual(dialogue_response.status_code, 200)
            self.assertNotIn(b'id="dialogue-counter"', dialogue_response.data)
            self.assertNotIn(b'id="dialogue-progress-track"', dialogue_response.data)
            self.assertIn(b'id="question-counter"', dialogue_response.data)
            self.assertIn(b'id="transition-countdown-label"', dialogue_response.data)
            self.assertIn(b'id="transition-countdown"', dialogue_response.data)
            self.assertIn(b'class="button chat-send"', dialogue_response.data)
            if status["role"] == "interviewee":
                self.assertIn(b'id="transition-maze"', dialogue_response.data)
                self.assertIn(b'class="maze-controls"', dialogue_response.data)
                self.assertIn(b'aria-label="9 by 9 maze board"', dialogue_response.data)
                self.assertIn(b"Exit: row 9, column 9.", dialogue_response.data)
                self.assertNotIn(b'id="judgement-form"', dialogue_response.data)
                self.assertNotIn(b'id="question-type-step"', dialogue_response.data)
                self.assertIn(b'id="question-heat-step"', dialogue_response.data)
                self.assertIn(b"A hot question felt like it might expose you.", dialogue_response.data)
                self.assertEqual(dialogue_response.data.count(b'name="question_heat"'), 5)
            else:
                self.assertNotIn(b'id="transition-maze"', dialogue_response.data)
                self.assertIn(b'id="question-type-step" hidden', dialogue_response.data)
                self.assertNotIn(b"While you wait for the reply, select the question type.", dialogue_response.data)
                self.assertNotIn(b'id="question-heat-step"', dialogue_response.data)
                self.assertIn(b'aria-label="Please select a question type"', dialogue_response.data)
                self.assertIn(b"Please select a question type", dialogue_response.data)
                self.assertIn(b'id="question-type" name="question_type"', dialogue_response.data)
                self.assertIn(b'value="open-ended"', dialogue_response.data)
                self.assertIn(b'value="closed-ended"', dialogue_response.data)
                self.assertIn(b'value="follow-up"', dialogue_response.data)
                self.assertIn(b'value="clarification"', dialogue_response.data)
                self.assertIn(b'value="probing"', dialogue_response.data)
                self.assertIn(b'id="chat-input"', dialogue_response.data)
                self.assertIn(b'type="submit" disabled>Send</button>', dialogue_response.data)
                self.assertIn(b'class="chat-composer judgement-form"', dialogue_response.data)
                self.assertIn(b'id="judgement-truth-step"', dialogue_response.data)
                self.assertIn(b'id="judgement-truth-submit" type="button" disabled>Submit', dialogue_response.data)
                self.assertIn(b'id="judgement-confidence-step" hidden', dialogue_response.data)
                self.assertIn(b'id="judgement-confidence-submit" type="submit" aria-label="Submit confidence rating" disabled>Submit', dialogue_response.data)
                self.assertIn(b'id="judgement-status"', dialogue_response.data)
            clients_by_role[status["role"]] = (client, pid)

        interviewer, interviewer_id = clients_by_role["interviewer"]
        interviewee, interviewee_id = clients_by_role["interviewee"]
        room = server.rooms["ROOM01"]
        self.assertEqual(room["next_speaker"], "interviewer")
        self.assertEqual(len(room["messages"]), 1)
        # Check can_send is true only for the interviewer, then follows each accepted turn.
        interviewer_poll = interviewer.get("/api/rooms/ROOM01/messages?room_participant_id=" + interviewer_id).get_json()
        interviewee_poll = interviewee.get("/api/rooms/ROOM01/messages?room_participant_id=" + interviewee_id).get_json()
        self.assertIs(interviewer_poll["can_send"], True)
        self.assertIs(interviewee_poll["can_send"], False)
        self.assertEqual(interviewer_poll["question_number"], 1)
        self.assertEqual(interviewee_poll["question_number"], 1)
        # Both roles receive the same active dialogue number without private claim data.
        self.assertEqual(interviewer_poll["dialogue_number"], 1)
        self.assertEqual(interviewee_poll["dialogue_number"], 1)
        self.assertNotIn("truth_status", interviewer_poll)
        self.assertNotIn("truth_status", interviewee_poll)
        self.assertIs(interviewer_poll["question_turns_ended"], False)

        # After the claim appears, test that the interviewee's out-of-turn message is rejected.
        interviewee_attempt = interviewee.post(
            "/api/rooms/ROOM01/messages",
            json={"room_participant_id": interviewee_id, "text": "Answer too early"},
        )
        self.assertEqual(interviewee_attempt.status_code, 403)
        self.assertIn("not your turn", interviewee_attempt.get_json()["error"].lower())
        self.assertEqual(room["next_speaker"], "interviewer")
        self.assertEqual(len(room["messages"]), 1)
        # Check that the server rejects an out-of-turn typing ping without changing the turn.
        early_typing = interviewee.post(
            "/api/rooms/ROOM01/typing",
            json={"room_participant_id": interviewee_id},
        )
        self.assertEqual(early_typing.status_code, 403)
        self.assertIn("not your turn", early_typing.get_json()["error"].lower())
        self.assertEqual(room["typing"], {})
        self.assertEqual(room["next_speaker"], "interviewer")

        # Test that an accepted interviewer message makes the interviewee the next allowed speaker.
        bypassed_category = interviewer.post(
            "/api/rooms/ROOM01/messages",
            json={"room_participant_id": interviewer_id, "text": "Question 1?", "role": "spoof", "question_type": "open-ended"},
        )
        self.assertEqual(bypassed_category.status_code, 400)
        self.assertEqual(len(room["messages"]), 1)

        interviewer_message = interviewer.post(
            "/api/rooms/ROOM01/messages",
            json={"room_participant_id": interviewer_id, "text": "Question 1?", "role": "spoof"},
        )
        self.assertEqual(interviewer_message.status_code, 201)
        self.assertEqual(interviewer_message.get_json()["message"]["role"], "interviewer")
        self.assertEqual(room["next_speaker"], "interviewee")
        self.assertEqual(len(room["messages"]), 2)
        interviewer_poll = interviewer.get(f"/api/rooms/ROOM01/messages?room_participant_id={interviewer_id}").get_json()
        interviewee_poll = interviewee.get(f"/api/rooms/ROOM01/messages?room_participant_id={interviewee_id}").get_json()
        self.assertIs(interviewer_poll["can_send"], False)
        self.assertIs(interviewee_poll["can_send"], True)
        self.assertEqual(interviewer_poll["question_number"], 1)
        self.assertEqual(interviewee_poll["question_number"], 1)
        self.assertTrue(interviewer_poll["question_type_pending"])

        category = interviewer.post("/api/rooms/ROOM01/question-type", json={
            "room_participant_id": interviewer_id,
            "question_type": "open-ended",
        })
        self.assertEqual(category.status_code, 200)
        self.assertEqual(room["next_speaker"], "interviewee")
        interviewee_poll = interviewee.get(f"/api/rooms/ROOM01/messages?room_participant_id={interviewee_id}").get_json()
        self.assertIs(interviewee_poll["can_send"], True)

        # Test that an out-of-turn rejection does not change whose turn it is.
        rejected_repeat = interviewer.post(
            "/api/rooms/ROOM01/messages",
            json={"room_participant_id": interviewer_id, "text": "Another question too soon"},
        )
        self.assertEqual(rejected_repeat.status_code, 403)
        self.assertIn("not your turn", rejected_repeat.get_json()["error"].lower())
        self.assertEqual(room["next_speaker"], "interviewee")
        self.assertEqual(len(room["messages"]), 2)

        interviewee_message = interviewee.post(
            "/api/rooms/ROOM01/messages",
            json={"room_participant_id": interviewee_id, "text": "Answer 1."},
        )
        self.assertEqual(interviewee_message.status_code, 201)
        self.assertEqual(interviewee_message.get_json()["message"]["role"], "interviewee")
        self.assertEqual(room["next_speaker"], "interviewer")
        self.assertEqual(len(room["messages"]), 3)
        question_heat = interviewee.post("/api/rooms/ROOM01/question-heat", json={
            "room_participant_id": interviewee_id,
            "heat_rating": 4,
            "dialogue_number": 1,
            "turn_number": 1,
        })
        self.assertEqual(question_heat.status_code, 201)
        interviewer_poll = interviewer.get(f"/api/rooms/ROOM01/messages?room_participant_id={interviewer_id}").get_json()
        interviewee_poll = interviewee.get(f"/api/rooms/ROOM01/messages?room_participant_id={interviewee_id}").get_json()
        self.assertIs(interviewer_poll["can_send"], True)
        self.assertIs(interviewee_poll["can_send"], False)
        self.assertEqual(interviewer_poll["question_number"], 2)
        self.assertEqual(interviewee_poll["question_number"], 2)

        for question_number in range(2, 11):
            question = interviewer.post(
                "/api/rooms/ROOM01/messages",
                json={"room_participant_id": interviewer_id, "text": f"Question {question_number}?"},
            )
            self.assertEqual(question.status_code, 201)
            self.assertEqual(room["current_claim"]["interviewer_question_count"], question_number)
            during_category_turn = interviewee.get(
                f"/api/rooms/ROOM01/messages?room_participant_id={interviewee_id}"
            ).get_json()
            self.assertIs(during_category_turn["can_send"], True)

            # Earlier answers can follow classification or overlap with it; the final answer exercises the race.
            if question_number < 10:
                category = interviewer.post("/api/rooms/ROOM01/question-type", json={
                    "room_participant_id": interviewer_id,
                    "question_type": "open-ended",
                })
                self.assertEqual(category.status_code, 200)
                during_answer_turn = interviewee.get(
                    f"/api/rooms/ROOM01/messages?room_participant_id={interviewee_id}"
                ).get_json()
                self.assertEqual(during_answer_turn["question_number"], question_number)
                self.assertIs(during_answer_turn["can_send"], True)

            answer = interviewee.post(
                "/api/rooms/ROOM01/messages",
                json={"room_participant_id": interviewee_id, "text": f"Answer {question_number}."},
            )
            self.assertEqual(answer.status_code, 201)
            if question_number == 10:
                # The final category remains a separate requirement from the interviewee's rating.
                self.assertTrue(room["current_claim"]["question_turns_ended"])
                final_pending_poll = interviewer.get(
                    f"/api/rooms/ROOM01/messages?room_participant_id={interviewer_id}"
                ).get_json()
                self.assertTrue(final_pending_poll["question_type_pending"])
                self.assertFalse(final_pending_poll["can_send"])
                premature_judgement = interviewer.post("/api/rooms/ROOM01/judgement", json={
                    "room_participant_id": interviewer_id,
                    "judgement": "true",
                    "confidence": 50,
                })
                self.assertEqual(premature_judgement.status_code, 403)
                self.assertIn("categorize", premature_judgement.get_json()["error"].lower())
                final_category = interviewer.post("/api/rooms/ROOM01/question-type", json={
                    "room_participant_id": interviewer_id,
                    "question_type": "open-ended",
                })
                self.assertEqual(final_category.status_code, 200)
            question_heat = interviewee.post("/api/rooms/ROOM01/question-heat", json={
                "room_participant_id": interviewee_id,
                "heat_rating": 4,
                    "dialogue_number": 1,
                "turn_number": question_number,
            })
            self.assertEqual(question_heat.status_code, 201)
            if question_number == 10:
                self.assertNotIn("question_heat_pending", interviewer.get(
                    f"/api/rooms/ROOM01/messages?room_participant_id={interviewer_id}"
                ).get_json())
            if question_number < 10:
                next_question_turn = interviewer.get(
                    f"/api/rooms/ROOM01/messages?room_participant_id={interviewer_id}"
                ).get_json()
                self.assertEqual(next_question_turn["question_number"], question_number + 1)
                self.assertIs(next_question_turn["can_send"], True)

        self.assertTrue(room["current_claim"]["question_turns_ended"])
        self.assertIsNone(room["next_speaker"])
        dialogue_completion_events = [event for event in room["raw_events"] if event["event_type"] == "dialogue_completed"]
        judgement_events = [event for event in room["raw_events"] if event["event_type"] == "judgement_submitted"]
        continuation_events = [event for event in room["raw_events"] if event["event_type"] == "dialogue_continued"]
        self.assertEqual(len(dialogue_completion_events), 1)
        self.assertEqual(judgement_events, [])
        self.assertEqual(continuation_events, [])
        self.assertEqual(dialogue_completion_events[0]["dialogue_number"], 1)
        self.assertEqual(dialogue_completion_events[0]["ended_at"], room["current_claim"]["conversation_ended_at"])
        self.assertEqual(dialogue_completion_events[0]["duration_seconds"], room["current_claim"]["dialogue_duration_seconds"])
        for client, pid in ((interviewer, interviewer_id), (interviewee, interviewee_id)):
            finished_poll = client.get(f"/api/rooms/ROOM01/messages?room_participant_id={pid}").get_json()
            self.assertEqual(finished_poll["question_number"], 10)
            self.assertIs(finished_poll["question_turns_ended"], True)
            self.assertIs(finished_poll["can_send"], False)
            extra_message = client.post(
                "/api/rooms/ROOM01/messages",
                json={"room_participant_id": pid, "text": "Extra message"},
            )
            self.assertEqual(extra_message.status_code, 403)
            extra_typing = client.post("/api/rooms/ROOM01/typing", json={"room_participant_id": pid})
            self.assertEqual(extra_typing.status_code, 403)

        for client, pid in ((self.first, "first"), (self.second, "second")):
            messages_response = client.get(f"/api/rooms/ROOM01/messages?room_participant_id={pid}")
            self.assertEqual(messages_response.status_code, 200)
            visible_messages = messages_response.get_json()["messages"]
            self.assertEqual(visible_messages[0]["role"], "interviewee")
            self.assertEqual(set(visible_messages[0]), {"id", "room_participant_id", "role", "text", "is_claim"})
            self.assertNotIn("truth_status", str(visible_messages))
            expected_typing_status = 200 if room["participants"][pid] == room["next_speaker"] else 403
            self.assertEqual(
                client.post("/api/rooms/ROOM01/typing", json={"room_participant_id": pid}).status_code,
                expected_typing_status,
            )
        interviewee_id = next(pid for pid, role in room["participants"].items() if role == "interviewee")
        submission_id = room["screening_submission_ids"][interviewee_id]
        submission = server.screening_submissions[submission_id]
        city_id = submission["order"][0]
        city_name = next(name for candidate_id, name, _ in server.CANDIDATE_CITIES if candidate_id == city_id)
        self.assertEqual(len(room["messages"]), 21)  # One claim, ten questions, and ten answers.
        self.assertEqual(room["current_claim"]["interviewer_question_count"], 10)
        self.assertEqual(room["messages"][0]["id"], 1)
        self.assertEqual(room["messages"][0]["room_participant_id"], interviewee_id)
        self.assertEqual(room["messages"][0]["text"], f"I have visited {city_name} in the past three years.")
        self.assertEqual(room["current_claim"]["city_id"], city_id)
        self.assertEqual(
            room["current_claim"]["truth_status"],
            submission["answers"][city_id]["visited"] == "yes",
        )
        self.assertEqual(room["current_claim"]["dialogue_id"], 1)
        self.assertEqual(room["current_claim"]["opening_message_id"], 1)
        self.assertEqual(room["current_claim"]["interviewer_question_count"], 10)
        self.assertTrue(room["current_claim"]["question_turns_ended"])
        self.assertIsNotNone(room["current_claim"]["started_at"])
        self.assertIsNotNone(room["current_claim"]["conversation_ended_at"])
        self.assertGreaterEqual(room["current_claim"]["dialogue_duration_seconds"], 0)
        self.assertEqual(
            room["current_claim"]["judgement_started_at"],
            room["current_claim"]["conversation_ended_at"],
        )

    def test_swapped_ids_and_new_session_cannot_claim_membership(self):
        self.pair()
        outsider = self.eligible_client()
        self.assertEqual(outsider.post("/api/rooms", json={"room_participant_id": "first"}).status_code, 403)
        self.assertEqual(self.first.post("/api/rooms", json={"room_participant_id": "second"}).status_code, 403)
        self.assertEqual(self.first.post("/api/rooms", json={"room_participant_id": "new-id"}).status_code, 403)
        for client, claimed in ((self.first, "second"), (self.second, "first"), (outsider, "first")):
            self.assertEqual(client.get(f"/api/rooms/ROOM01?room_participant_id={claimed}").status_code, 403)
            self.assertEqual(client.get(f"/role-instructions?room_participant_id={claimed}").status_code, 403)
            self.assertEqual(client.post("/role-instructions", data={"room_participant_id": claimed}).status_code, 403)
            self.assertEqual(client.post("/role-instructions", json={"room_participant_id": claimed}).status_code, 403)
            self.assert_chat_blocked(client, claimed)
        self.assertEqual(server.rooms["ROOM01"]["ready"], set())
        self.first.post("/role-instructions")
        self.second.post("/role-instructions")
        self.assert_chat_blocked(self.first, "second")
        self.assert_chat_blocked(self.second, "first")
        self.assert_chat_blocked(outsider, "first")
        self.assertEqual(outsider.get("/dialogue").location, "/room")

    def test_membership_binding_and_expired_room_are_checked(self):
        self.pair()
        for key, value in (("room_token", "wrong-token"), ("room_participant_id", "second"), ("room_code", "ROOM02")):
            with self.first.session_transaction() as browser_session:
                original = browser_session[key]
                browser_session[key] = value
            self.assertEqual(self.first.get("/role-instructions").location, "/room")
            self.assertEqual(self.first.get("/dialogue").location, "/room")
            self.assertEqual(self.first.get("/api/rooms/ROOM01").status_code, 403)
            self.assert_chat_blocked(self.first, "first")
            with self.first.session_transaction() as browser_session:
                browser_session[key] = original
        with server.rooms_lock:
            server.rooms.clear()
        self.assertEqual(self.first.get("/role-instructions").location, "/room")
        self.assertEqual(self.first.post("/api/rooms", json={"room_participant_id": "first"}).status_code, 200)
        self.assertEqual(server.rooms["ROOM01"]["ready"], set())

    def test_concurrent_ready_is_idempotent(self):
        self.pair()
        sessions = []
        for client in (self.first, self.second):
            with client.session_transaction() as browser_session:
                sessions.append(dict(browser_session))
        barrier = Barrier(4)

        def send(saved_session):
            client = server.app.test_client()
            with client.session_transaction() as browser_session:
                browser_session.update(saved_session)
            barrier.wait(timeout=10)
            return client.post("/role-instructions").status_code

        # Two tabs per participant race both the initial phase start and each ready event.
        with patch("server._utc_timestamp", return_value="2026-01-01T10:00:00.000+00:00"), ThreadPoolExecutor(max_workers=4) as executor:
            self.assertEqual(list(executor.map(send, sessions * 2)), [302] * 4)
        room = server.rooms["ROOM01"]
        accepted = deepcopy(room["raw_events"])
        for client in (self.first, self.second):
            self.assertEqual(client.post("/role-instructions").status_code, 302)
        self.assertEqual(room["raw_events"], accepted)
        self.assertEqual(room["ready"], {"first", "second"})
        starts = [event for event in accepted if event["event_type"] == "phase_started"]
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["event_data"]["phase_index"], 1)
        for kind in ("phase_ready", "participant_ready"):
            events = [event for event in accepted if event["event_type"] == kind]
            self.assertEqual(len(events), 2)
            self.assertCountEqual([event["participant_id"] for event in events], list(room["participant_ids"].values()))
            self.assertCountEqual([event["event_data"]["role"] for event in events], ["interviewer", "interviewee"])
        for event in accepted:
            if event["event_type"] == "phase_ready":
                self.assertIsNone(event["started_at"])
                self.assertIsNone(event["duration_seconds"])
                self.assertEqual(event["ended_at"], event["occurred_at"])
        assert_initial_phase_acknowledged(self, (self.first, self.second))
        self.assertTrue(self.status(self.first)["chat_ready"])


if __name__ == "__main__":
    unittest.main()