"""Deterministic server deadlines and separate archival for unfinished pairs."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from threading import Barrier
import unittest
from unittest.mock import patch

from sqlalchemy import MetaData, Table, select

import server
from app.database import db
import test_role_readiness as readiness


class MessageTimeoutTests(unittest.TestCase):
    # Reuse the real consent/screening/pairing fixture without inheriting its test cases.
    eligible_client = readiness.RoleReadinessTests.eligible_client
    pair = readiness.RoleReadinessTests.pair
    prepare_message_turn = readiness.RoleReadinessTests.prepare_message_turn
    prepare_judgement = readiness.RoleReadinessTests.prepare_judgement
    tearDown = readiness.RoleReadinessTests.tearDown

    def setUp(self):
        self.now = 1000.0
        self.base = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
        utc = patch("server._utc_timestamp", side_effect=self.utc)
        utc.start()
        self.addCleanup(utc.stop)
        readiness.RoleReadinessTests.setUp(self)
        for target, kwargs in (
            ("server._timeout_now", {"side_effect": lambda: self.now}),
            ("server._timeout_utc", {"side_effect": self.utc}),
            ("server.choice", {"side_effect": lambda values: values[0]}),
        ):
            replacement = patch(target, **kwargs)
            replacement.start()
            self.addCleanup(replacement.stop)

    def utc(self):
        return (self.base + timedelta(seconds=self.now - 1000)).isoformat(timespec="milliseconds")

    def start_turn(self):
        self.room, self.owner, self.owner_id, self.partner, self.partner_id = self.prepare_message_turn()
        self.turn_id = self.room["message_timeout"]["turn_id"]

    def poll(self, client=None, pid=None):
        return (client or self.owner).get("/api/rooms/ROOM01/messages", query_string={
            "room_participant_id": pid or self.owner_id,
        })

    def presence(self, present, **extra):
        return self.owner.post("/api/rooms/ROOM01/presence", json={
            "room_participant_id": self.owner_id, "turn_id": self.turn_id,
            "present": present, **extra,
        })

    def send(self, client=None, pid=None, **extra):
        return (client or self.owner).post("/api/rooms/ROOM01/messages", json={
            "room_participant_id": pid or self.owner_id, "text": "A complete message",
            **extra,
        })

    def rows(self, name="unfinished_test"):
        with server.app.app_context():
            table = Table(name, MetaData(), autoload_with=db.engine)
            with db.engine.connect() as connection:
                return [dict(row) for row in connection.execute(select(table).order_by(table.c.event_id)).mappings()]

    def events(self, kind):
        return [event for event in self.room["raw_events"] if event["event_type"] == kind]

    def assert_terminal(self, response, status):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            "study_terminated": True, "termination_url": "/study-ended", "departure_status": status,
        })

    def test_only_actionable_owner_receives_timer_and_popup_is_shared_by_roles(self):
        self.start_turn()
        timer = self.poll().get_json()["message_timeout"]
        self.assertEqual(timer, {"turn_id": self.turn_id, "phase": "writing", "seconds_remaining": 30.0})
        self.assertIsNone(self.poll(self.partner, self.partner_id).get_json()["message_timeout"])
        for client in (self.owner, self.partner):
            html = client.get("/dialogue").get_data(as_text=True)
            for expected in ('id="presence-dialog"', 'id="presence-yes"', 'id="presence-no"',
                             'id="partner-left-dialog"', "Are you still there? Please confirm."):
                self.assertIn(expected, html)
        self.assertEqual(self.room["message_timeout"]["deadline"], 1030.0)
        for payload in (self.poll().get_json(), self.poll(self.partner, self.partner_id).get_json()):
            for private in ("condition", "truth_status", "ground_truth", "participant_ids", "deadline", "owner"):
                self.assertNotIn(private, str(payload))

    def test_reload_poll_typing_and_report_do_not_reset_deadline(self):
        self.start_turn()
        original = deepcopy(self.room["message_timeout"])
        self.now = 1029.0
        self.assertEqual(self.owner.get("/dialogue").status_code, 200)
        self.assertEqual(self.poll().status_code, 200)
        self.assertEqual(self.owner.post("/api/rooms/ROOM01/typing", json={"room_participant_id": self.owner_id}).status_code, 200)
        self.assertEqual(self.owner.post("/api/rooms/ROOM01/report-inappropriate", json={
            "room_participant_id": self.owner_id, "dialogue_number": 1,
        }).status_code, 201)
        self.assertEqual(self.room["message_timeout"], original)
        self.now = 1030.0
        payload = self.poll().get_json()
        self.assertFalse(payload["can_send"])
        self.assertEqual(payload["message_timeout"], {"turn_id": self.turn_id, "phase": "confirmation", "seconds_remaining": 10.0})
        self.assertEqual(self.send().status_code, 409)
        self.assertEqual(len(self.events("message_timeout_prompted")), 1)
        self.assertEqual(self.owner.get("/dialogue").status_code, 200)
        self.assertEqual(self.poll().get_json()["message_timeout"], payload["message_timeout"])

    def test_yes_extension_is_from_acceptance_and_retries_cannot_restart_or_reverse_it(self):
        self.start_turn()
        self.now = 1030.0
        self.poll()
        self.now = 1037.0
        self.assertEqual(self.presence(True, deadline=999999, timestamp="forged", role="interviewee").status_code, 200)
        self.assertEqual(self.room["message_timeout"]["deadline"], 1057.0)
        self.now = 1040.0
        self.assertEqual(self.presence(True).status_code, 200)
        self.assertEqual(self.presence(False).status_code, 409)
        self.assertEqual(self.room["message_timeout"]["deadline"], 1057.0)
        self.assertEqual(len(self.events("message_presence_confirmed")), 1)
        event = self.events("message_presence_confirmed")[0]
        self.assertEqual(event["occurred_at"], "2026-12-01T10:00:37.000+00:00")
        self.assertEqual(event["event_data"], {"role": "interviewer", "turn_id": self.turn_id, "present": True})
        self.now = 1056.999
        self.assertEqual(self.send(turn_id=self.turn_id).status_code, 201)
        self.assertNotEqual(self.room["message_timeout"]["turn_id"], self.turn_id)
        self.assertEqual(self.room["message_timeout"]["owner"], self.partner_id)
        self.assertAlmostEqual(self.room["message_timeout"]["deadline"], self.now + 30)

    def test_extension_boundary_rejects_message_without_archiving_draft(self):
        self.start_turn()
        self.now = 1030.0
        self.assertEqual(self.presence(True).status_code, 200)
        self.now = 1050.0
        response = self.send(text="UNSENT PRIVATE DRAFT", turn_id=self.turn_id, deadline=999999)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.room["termination"]["reason"], "extension_timeout")
        self.assertNotIn("UNSENT PRIVATE DRAFT", str(self.rows()))
        self.assertEqual(self.events("message_sent"), [])
        self.assertEqual(self.rows("raw_test"), [])

    def test_writing_boundary_rejects_send_until_yes_and_confirmation_deadline_terminates(self):
        self.start_turn()
        self.now = 1030.0
        self.assertEqual(self.send().status_code, 409)
        self.assertEqual(self.room["message_timeout"]["deadline"], 1040.0)
        self.now = 1040.0
        self.assert_terminal(self.presence(True), "left")
        self.assertEqual(self.room["termination"]["reason"], "confirmation_timeout")
        self.assertEqual(self.events("message_presence_confirmed"), [])

    def test_send_just_before_writing_deadline_is_accepted(self):
        self.start_turn()
        self.now = 1029.999
        self.assertEqual(self.send(turn_id=self.turn_id).status_code, 201)
        self.assertEqual(self.events("message_timeout_prompted"), [])
        self.assertEqual(self.room["message_timeout"]["owner"], self.partner_id)

    def test_no_terminates_both_once_and_immediately_archives_all_buffers_only_as_unfinished(self):
        self.start_turn()
        expected_ids = {event["event_id"] for event in self.room["raw_events"]}
        for participant_id in self.room["participant_ids"].values():
            expected_ids.update(event["event_id"] for event in server.study_sessions[participant_id]["raw_events"])
        self.now = 1030.0
        self.assert_terminal(self.presence(False), "left")
        saved = self.rows()
        saved_ids = {event["event_id"] for event in saved}
        self.assertTrue(expected_ids <= saved_ids)
        self.assertEqual(self.rows("raw_test"), [])
        self.assert_terminal(self.poll(self.partner, self.partner_id), "partner_left")
        self.assert_terminal(self.presence(False), "left")
        server._sweep_message_timeouts()
        self.assertEqual(self.rows(), saved)
        terminations = self.events("study_terminated")
        self.assertEqual(len(terminations), 2)
        for event in terminations:
            is_owner = event["participant_id"] == self.room["participant_ids"][self.owner_id]
            self.assertEqual(event["event_data"], {
                "departure_status": "left" if is_owner else "partner_left", "reason": "declined",
                "departed_participant_id": self.room["participant_ids"][self.owner_id],
                "role": "interviewer" if is_owner else "interviewee",
            })
            self.assertEqual((event["room_id"], event["room_code"], event["dialogue_number"], event["turn_number"]),
                             (self.room["archive_id"], "ROOM01", 1, 1))
            self.assertEqual(event["occurred_at"], self.utc())
        prompt = self.events("message_timeout_prompted")[0]
        self.assertEqual(prompt["participant_id"], self.room["participant_ids"][self.owner_id])
        self.assertEqual(prompt["event_data"], {"role": "interviewer", "turn_id": self.turn_id})
        self.assertEqual(prompt["occurred_at"], self.utc())

    def test_both_tabs_closed_sweeper_advances_original_deadline_and_persists(self):
        self.start_turn()
        self.now = 1041.0
        server._sweep_message_timeouts()
        self.assertEqual(self.room["termination"]["reason"], "confirmation_timeout")
        self.assertEqual(len(self.events("study_terminated")), 2)
        self.assertEqual(len(self.events("message_timeout_prompted")), 1)
        self.assertGreater(len(self.rows()), 2)
        self.assertEqual(self.rows("raw_test"), [])

    def test_database_failure_retains_stable_events_and_sweep_retries_atomically(self):
        self.start_turn()
        self.now = 1040.0
        with patch("server.persist_unfinished_raw_events", side_effect=RuntimeError("synthetic failure")):
            response = self.poll()
            self.assertEqual(response.status_code, 503)
            ids = {event["event_id"] for event in self.room["raw_events"]}
            server._sweep_message_timeouts()
            self.assertEqual({event["event_id"] for event in self.room["raw_events"]}, ids)
            self.assertEqual(self.rows(), [])
        server._sweep_message_timeouts()
        self.assertTrue(ids <= {event["event_id"] for event in self.rows()})
        self.assertEqual(len(self.events("study_terminated")), 2)
        self.assertEqual(self.rows("raw_test"), [])

    def test_concurrent_sweepers_terminate_and_insert_only_once(self):
        self.start_turn()
        self.now = 1040.0
        barrier = Barrier(2)
        def sweep():
            barrier.wait()
            server._sweep_message_timeouts()
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: sweep(), range(2)))
        self.assertEqual(len(self.events("study_terminated")), 2)
        rows = self.rows()
        self.assertEqual(len(rows), len({event["event_id"] for event in rows}))
        self.assertEqual(sum(event["event_type"] == "study_terminated" for event in rows), 2)

    def test_terminal_pair_cannot_resume_any_mutation_or_rematch(self):
        self.start_turn()
        self.now = 1040.0
        server._sweep_message_timeouts()
        before = deepcopy(self.room)
        for client, pid, status in ((self.owner, self.owner_id, "left"), (self.partner, self.partner_id, "partner_left")):
            for suffix, data in (
                ("messages", {"text": "late message"}), ("typing", {}),
                ("question-type", {"question_type": "open-ended"}),
                ("question-heat", {"heat_rating": 3, "dialogue_number": 1, "turn_number": 1}),
                ("judgement", {"judgement": "true", "confidence": 80}),
                ("continue", {}), ("report-inappropriate", {"dialogue_number": 1}),
            ):
                with self.subTest(pid=pid, action=suffix):
                    response = client.post(f"/api/rooms/ROOM01/{suffix}", json={"room_participant_id": pid, **data})
                    self.assertEqual(response.status_code, 409)
                    self.assertEqual(response.get_json(), {"study_terminated": True, "termination_url": "/study-ended", "departure_status": status})
            self.assertEqual(client.post("/api/rooms", json={"room_participant_id": pid}).status_code, 409)
            self.assertEqual(client.post("/api/rooms", json={"room_participant_id": "new-identity"}).status_code, 403)
        self.assertEqual(self.room, before)
        self.assertEqual(set(server.rooms), {"ROOM01"})

    def test_presence_validates_shape_type_turn_owner_membership_and_readiness(self):
        self.start_turn()
        valid = {"room_participant_id": self.owner_id, "turn_id": self.turn_id, "present": True}
        invalid = [None, [], "yes", {}, {**valid, "present": 1}, {**valid, "present": "true"},
                   {**valid, "turn_id": None}, {**valid, "turn_id": ""}, {**valid, "turn_id": "x" * 65}]
        before = deepcopy(self.room)
        for body in invalid:
            with self.subTest(body=body):
                self.assertEqual(self.owner.post("/api/rooms/ROOM01/presence", json=body).status_code, 400)
        self.assertEqual(self.presence(True).status_code, 409)  # Too early.
        self.now = 1030.0
        self.poll()
        self.assertEqual(self.presence(True, turn_id="stale").status_code, 409)
        self.assertEqual(self.partner.post("/api/rooms/ROOM01/presence", json={**valid, "room_participant_id": self.partner_id}).status_code, 409)
        self.assertEqual(self.partner.post("/api/rooms/ROOM01/presence", json=valid).status_code, 403)
        outsider = self.eligible_client()
        self.assertEqual(outsider.post("/api/rooms/ROOM01/presence", json=valid).status_code, 403)
        with server.rooms_lock:
            self.room["ready"].clear()
        self.assertEqual(self.presence(True).status_code, 403)
        self.assertEqual(self.events("message_presence_confirmed"), [])
        self.assertEqual(self.room["messages"], before["messages"])

    def test_outsider_or_forged_identity_cannot_advance_an_expired_turn(self):
        self.start_turn()
        self.now = 1041.0
        for client, pid in ((self.partner, self.owner_id), (self.owner, self.partner_id), (self.eligible_client(), self.owner_id)):
            with self.subTest(pid=pid):
                self.assertEqual(self.poll(client, pid).status_code, 403)
                self.assertEqual(client.post("/api/rooms/ROOM01/presence", json={
                    "room_participant_id": pid, "turn_id": self.turn_id, "present": True,
                }).status_code, 403)
        self.assertNotIn("termination", self.room)
        self.assertEqual(self.room["message_timeout"]["phase"], "writing")
        self.assertEqual(self.rows(), [])

    def test_category_starts_interviewer_timer_while_rating_pauses_next_answer_timer(self):
        self.start_turn()
        first_id = self.turn_id
        self.assertEqual(self.send().status_code, 201)
        answer_turn = self.room["message_timeout"]["turn_id"]
        self.assertNotEqual(answer_turn, first_id)
        self.assertIsNone(self.poll().get_json()["message_timeout"])
        self.assertEqual(self.send(self.partner, self.partner_id).status_code, 201)
        self.assertIsNone(self.room["message_timeout"])
        self.now = 2000.0
        server._sweep_message_timeouts()
        self.assertNotIn("termination", self.room)
        self.assertEqual(self.owner.post("/api/rooms/ROOM01/question-type", json={
            "room_participant_id": self.owner_id, "question_type": "open-ended",
        }).status_code, 200)
        interviewer_timer = deepcopy(self.room["message_timeout"])
        self.assertEqual(
            (interviewer_timer["owner"], interviewer_timer["turn_number"], interviewer_timer["deadline"]),
            (self.owner_id, 2, 2030.0),
        )
        self.assertNotIn(interviewer_timer["turn_id"], (first_id, answer_turn))
        self.assertEqual(self.poll().get_json()["message_timeout"]["turn_id"], interviewer_timer["turn_id"])
        self.assertIsNone(self.poll(self.partner, self.partner_id).get_json()["message_timeout"])
        self.now = 2010.0
        self.assertEqual(self.send(turn_id=interviewer_timer["turn_id"]).status_code, 201)
        self.assertIsNone(self.room["message_timeout"])
        # Even after the next question is categorized, rating time is not answer-writing time.
        self.now = 2500.0
        self.assertEqual(self.owner.post("/api/rooms/ROOM01/question-type", json={
            "room_participant_id": self.owner_id, "question_type": "follow-up",
        }).status_code, 200)
        self.assertIsNone(self.poll(self.partner, self.partner_id).get_json()["message_timeout"])
        server._sweep_message_timeouts()
        self.assertNotIn("termination", self.room)
        self.assertEqual(self.events("message_timeout_prompted"), [])
        self.now = 3000.0
        self.assertEqual(self.partner.post("/api/rooms/ROOM01/question-heat", json={
            "room_participant_id": self.partner_id, "heat_rating": 3, "dialogue_number": 1, "turn_number": 1,
        }).status_code, 201)
        timer = self.room["message_timeout"]
        self.assertEqual((timer["owner"], timer["turn_number"], timer["deadline"]), (self.partner_id, 2, 3030.0))
        self.assertNotIn(timer["turn_id"], (first_id, answer_turn, interviewer_timer["turn_id"]))
        self.assertEqual(self.poll(self.partner, self.partner_id).get_json()["message_timeout"], {
            "turn_id": timer["turn_id"], "phase": "writing", "seconds_remaining": 30.0,
        })
        self.assertIsNone(self.poll().get_json()["message_timeout"])
        self.assertEqual(self.send(self.partner, self.partner_id, turn_id=answer_turn).status_code, 409)
        self.now = 3029.999
        self.assertEqual(self.send(self.partner, self.partner_id, turn_id=timer["turn_id"]).status_code, 201)

    def test_rating_before_next_question_preserves_interviewer_deadline_and_next_answer_gets_full_timer(self):
        self.start_turn()
        self.assertEqual(self.send().status_code, 201)
        answer_timer = deepcopy(self.room["message_timeout"])
        self.now = 1005.0
        self.assertEqual(self.owner.post("/api/rooms/ROOM01/question-type", json={
            "room_participant_id": self.owner_id, "question_type": "open-ended",
        }).status_code, 200)
        self.assertEqual(self.room["message_timeout"], answer_timer)
        self.now = 1010.0
        self.assertEqual(self.send(self.partner, self.partner_id).status_code, 201)
        interviewer_timer = deepcopy(self.room["message_timeout"])
        self.assertEqual(
            (interviewer_timer["owner"], interviewer_timer["turn_number"], interviewer_timer["deadline"]),
            (self.owner_id, 2, 1040.0),
        )
        self.now = 1020.0
        self.assertEqual(self.partner.post("/api/rooms/ROOM01/question-heat", json={
            "room_participant_id": self.partner_id, "heat_rating": 3, "dialogue_number": 1, "turn_number": 1,
        }).status_code, 201)
        self.assertEqual(self.room["message_timeout"], interviewer_timer)
        self.assertEqual(self.poll().get_json()["message_timeout"]["seconds_remaining"], 20.0)
        self.now = 1035.0
        self.assertEqual(self.send(turn_id=interviewer_timer["turn_id"]).status_code, 201)
        timer = self.room["message_timeout"]
        self.assertEqual((timer["owner"], timer["turn_number"], timer["deadline"]), (self.partner_id, 2, 1065.0))
        self.assertNotIn(timer["turn_id"], (self.turn_id, answer_timer["turn_id"], interviewer_timer["turn_id"]))
        self.assertEqual(self.poll(self.partner, self.partner_id).get_json()["message_timeout"], {
            "turn_id": timer["turn_id"], "phase": "writing", "seconds_remaining": 30.0,
        })

    def test_waiting_readiness_and_judgement_do_not_create_writing_deadlines(self):
        self.pair()
        room = server.rooms["ROOM01"]
        self.now = 2000.0
        self.assertEqual(self.first.get("/api/rooms/ROOM01").status_code, 200)
        self.assertIsNone(room.get("message_timeout"))
        with server.rooms_lock:
            server.rooms.clear()
        room, interviewer, interviewer_id, _, _ = self.prepare_judgement("control")
        self.now = 3000.0
        payload = interviewer.get("/api/rooms/ROOM01/messages", query_string={"room_participant_id": interviewer_id}).get_json()
        self.assertIsNone(payload["message_timeout"])
        server._sweep_message_timeouts()
        self.assertNotIn("termination", room)
        self.assertEqual(interviewer.post("/api/rooms/ROOM01/judgement", json={
            "room_participant_id": interviewer_id, "judgement": "true", "confidence": 80,
        }).status_code, 201)

    def test_custom_configuration_controls_all_three_deadlines(self):
        with patch.dict(server.STUDY_CONFIGURATION, message_timeouts={
            "message_seconds": 45, "confirmation_seconds": 5, "extension_seconds": 12,
        }):
            self.start_turn()
            self.assertEqual(self.room["message_timeout"]["deadline"], 1045)
            self.now = 1045
            self.poll()
            self.assertEqual(self.room["message_timeout"]["deadline"], 1050)
            self.now = 1048
            self.assertEqual(self.presence(True).status_code, 200)
            self.assertEqual(self.room["message_timeout"]["deadline"], 1060)
            self.now = 1060
            server._sweep_message_timeouts()
            self.assertEqual(self.room["termination"]["reason"], "extension_timeout")

    def test_departing_participant_cannot_bypass_non_compensation_page(self):
        self.start_turn()
        self.now = 1040
        server._sweep_message_timeouts()
        response = self.owner.get("/study-ended")
        self.assertEqual(response.status_code, 200)
        self.assertIn("You left the study. Unfortunately, we will not compensate you.", response.get_data(as_text=True))
        self.assertNotIn('href="/debriefing"', response.get_data(as_text=True))
        self.assertNotIn("/complete-study", response.get_data(as_text=True))
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        for path in ("/debriefing", "/complete-study", "/feedback", "/dialogue", "/room"):
            with self.subTest(path=path):
                self.assertEqual(self.owner.get(path).location, "/study-ended")
        self.assertFalse(any(event["event_type"] == "study_completed" for event in self.rows()))
        self.assertEqual(self.rows("raw_test"), [])

    def test_partner_handoff_requires_successful_debrief_not_feedback_and_stays_unfinished(self):
        self.start_turn()
        self.now = 1040
        server._sweep_message_timeouts()
        self.assertEqual(self.partner.get("/complete-study").location, "/debriefing")
        ended = self.partner.get("/study-ended")
        self.assertIn('href="/debriefing"', ended.get_data(as_text=True))
        self.assertIn("Your conversation partner left the conversation.", ended.get_data(as_text=True))
        debrief = self.partner.get("/debriefing")
        self.assertEqual(debrief.status_code, 200)
        self.assertIn('href="/complete-study"', debrief.get_data(as_text=True))
        with server.app.app_context():
            shared = server.render_template("participant_materials/debriefing.html")
        self.assertIn(shared, debrief.get_data(as_text=True))
        self.now = 1042
        with patch.dict(server.app.config, PROLIFIC_COMPLETION_URL="https://app.prolific.com/submissions/complete?cc=TEST"):
            for _ in range(2):
                response = self.partner.get("/complete-study")
                self.assertEqual(response.location, server.app.config["PROLIFIC_COMPLETION_URL"])
        rows = self.rows()
        completions = [event for event in rows if event["event_type"] == "study_completed"]
        self.assertEqual(len(completions), 1)
        self.assertEqual(completions[0]["participant_id"], self.room["participant_ids"][self.partner_id])
        self.assertEqual(completions[0]["event_data"], {"handoff_initiated": True})
        self.assertFalse(any(event["event_type"] == "feedback_submitted" for event in rows))
        pages = [event for event in rows if event["event_type"] == "page_visit"]
        self.assertTrue({"study-ended", "debriefing"} <= {event["event_data"]["page_name"] for event in pages})
        self.assertTrue(all(event["ended_at"] is not None for event in pages))
        self.assertEqual(self.rows("raw_test"), [])

    def test_failed_debrief_persistence_does_not_unlock_partner_completion(self):
        self.start_turn()
        self.now = 1040
        server._sweep_message_timeouts()
        # A previous open page must close on debriefing entry to exercise a real save failure.
        self.assertEqual(self.partner.get("/study-ended").status_code, 200)
        with patch("server.persist_unfinished_raw_events", side_effect=RuntimeError("synthetic failure")):
            response = self.partner.get("/debriefing")
            self.assertEqual(response.status_code, 503)
        state = server.study_sessions[self.room["participant_ids"][self.partner_id]]
        self.assertFalse(state.get("unfinished_debriefing_seen", False))
        self.assertEqual(self.partner.get("/complete-study").location, "/debriefing")


if __name__ == "__main__":
    unittest.main()