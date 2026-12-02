from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import unittest
from unittest.mock import patch

import server
from screening_fixtures import assert_initial_phase_acknowledged, retain_eligible_submission


class RoomMatchingTests(unittest.TestCase):
    def setUp(self):
        config = patch.dict(server.app.config, TURNSTILE_ENABLED=False, TIMEOUT_SWEEPER_ENABLED=False)
        config.start()
        self.addCleanup(config.stop)
        self.clients = {}
        with server.rooms_lock:
            server.rooms.clear()
            server.screening_submissions.clear()
            server.study_sessions.clear()

    def tearDown(self):
        with server.rooms_lock:
            server.rooms.clear()
            server.screening_submissions.clear()
            server.study_sessions.clear()

    def client(self):
        client = server.app.test_client()
        retain_eligible_submission(client)
        with client.session_transaction() as browser_session:
            browser_session["consent_accepted"] = True
            browser_session["travel_intro_seen"] = True
            browser_session["travel_screening_complete"] = server.SCREENING_VERSION
            browser_session["instructions_complete"] = True
        return client

    def match(self, participant_id):
        if participant_id not in self.clients:
            self.clients[participant_id] = self.client()
        return self.clients[participant_id].post("/api/rooms", json={"room_participant_id": participant_id})

    def test_consecutive_people_share_room_and_receive_opposite_roles(self):
        first = self.match("first").get_json()
        second = self.match("second").get_json()
        third = self.match("third").get_json()
        self.assertEqual(first, {"code": "ROOM01", "status": "waiting"})
        self.assertEqual(second["code"], "ROOM01")
        self.assertEqual(second["status"], "paired")
        status = self.clients["first"].get("/api/rooms/ROOM01?room_participant_id=first").get_json()
        self.assertEqual({status["role"], second["role"]}, {"interviewer", "interviewee"})
        self.assertEqual(third, {"code": "ROOM02", "status": "waiting"})

    def test_room_condition_is_assigned_once_to_interviewer_and_stays_private(self):
        # Fix random draws so both possible second-arrival roles are covered deterministically.
        with patch("server.choice", side_effect=[False, "feedback", True, "control"]):
            first_waiting = self.match("first").get_json()
            first_paired = self.match("second").get_json()
            first_retry = self.match("first").get_json()
            second_waiting = self.match("third").get_json()
            second_paired = self.match("fourth").get_json()

        self.assertEqual(first_waiting, {"code": "ROOM01", "status": "waiting"})
        self.assertEqual(second_waiting, {"code": "ROOM02", "status": "waiting"})
        self.assertEqual(set(first_paired), {"code", "status", "role"})
        self.assertEqual(set(second_paired), {"code", "status", "role"})
        self.assertEqual(set(first_retry), {"code", "status", "role"})
        self.assertEqual(first_retry["status"], "paired")

        expected_conditions = {"ROOM01": "feedback", "ROOM02": "control"}
        room_clients = {
            "ROOM01": ((self.clients["first"], "first"), (self.clients["second"], "second")),
            "ROOM02": ((self.clients["third"], "third"), (self.clients["fourth"], "fourth")),
        }
        for room_code, condition in expected_conditions.items():
            with self.subTest(room_code=room_code, condition=condition):
                room = server.rooms[room_code]
                interviewer_id = next(
                    pid for pid, role in room["participants"].items() if role == "interviewer"
                )
                self.assertEqual(room["conditions"], {interviewer_id: condition})

                # Status responses and signed browser sessions must not reveal the condition.
                for client, participant_id in room_clients[room_code]:
                    status = client.get(
                            f"/api/rooms/{room_code}?room_participant_id={participant_id}"
                    )
                    self.assertEqual(status.status_code, 200)
                    self.assertNotIn("condition", status.get_json())
                    self.assertNotIn("conditions", status.get_json())
                    with client.session_transaction() as browser_session:
                        self.assertNotIn("condition", browser_session)
                        self.assertNotIn("conditions", browser_session)

    def test_refresh_and_retry_keep_existing_membership(self):
        first = self.match("first").get_json()
        self.assertEqual(self.match("first").get_json(), first)
        self.match("second")
        paired = self.match("first").get_json()
        self.assertEqual(paired["status"], "paired")
        self.assertEqual(self.match("first").get_json(), paired)
        self.assertEqual(len(server.rooms), 1)

    def test_configured_capacity_with_no_recycling(self):
        for index in range(2 * len(server.ROOM_CODES)):
            self.assertEqual(self.match(f"person-{index}").status_code, 200)
        overflow = self.match("overflow")
        self.assertEqual(overflow.status_code, 409)
        self.assertEqual(overflow.get_json()["error"], "All rooms are currently occupied.")
        self.assertEqual(len(server.rooms), len(server.ROOM_CODES))
        self.assertEqual(self.match("person-0").status_code, 200)

    def test_concurrent_arrivals_never_overfill_or_duplicate_memberships(self):
        ids = [f"person-{index}" for index in range(2 * len(server.ROOM_CODES))]
        self.clients = {pid: self.client() for pid in ids}
        with ThreadPoolExecutor(max_workers=8) as executor:
            responses = list(executor.map(self.match, ids))
            responses += list(executor.map(self.match, ids))
        self.assertTrue(all(response.status_code == 200 for response in responses))
        self.assertEqual(len(server.rooms), len(server.ROOM_CODES))
        memberships = []
        for room in server.rooms.values():
            self.assertEqual(len(room["participants"]), 2)
            self.assertEqual(set(room["participants"].values()), {"interviewer", "interviewee"})
            memberships.extend(room["participants"])
        self.assertCountEqual(memberships, ids)

    def test_manual_join_removed_and_inputs_guarded(self):
        self.assertEqual(self.client().post("/api/rooms/ROOM01/join", json={"room_participant_id": "p"}).status_code, 404)
        self.assertEqual(self.client().post("/api/rooms", json={}).status_code, 400)
        self.assertEqual(self.client().post("/api/rooms", json={"participant_id": "ambiguous-old-field"}).status_code, 400)
        self.assertEqual(server.app.test_client().post("/api/rooms", json={"room_participant_id": "p"}).status_code, 403)

    def test_message_timestamp_is_server_generated_and_not_exposed(self):
        client = self.client()
        partner = self.client()
        client.post("/api/rooms", json={"room_participant_id": "first"})
        partner.post("/api/rooms", json={"room_participant_id": "second"})
        client.post("/role-instructions")
        partner.post("/role-instructions")
        assert_initial_phase_acknowledged(self, (client, partner))
        self.assertEqual(client.get("/dialogue").status_code, 200)
        # Room roles are random; send from the interviewer, who owns the first turn.
        first_status = client.get("/api/rooms/ROOM01?room_participant_id=first").get_json()
        sender, sender_id = (client, "first") if first_status["role"] == "interviewer" else (partner, "second")

        sent = sender.post(
            "/api/rooms/ROOM01/messages",
            json={"room_participant_id": sender_id, "text": "Hello", "timestamp": "client value"},
        )
        self.assertEqual(sent.status_code, 201)
        self.assertNotIn("timestamp", sent.get_json()["message"])

        stored_message = server.rooms["ROOM01"]["messages"][-1]
        timestamp = datetime.fromisoformat(stored_message["timestamp"])
        self.assertEqual(timestamp.tzinfo, timezone.utc)
        self.assertNotEqual(stored_message["timestamp"], "client value")
        assigned_category = sender.post("/api/rooms/ROOM01/question-type", json={
            "room_participant_id": sender_id,
            "question_type": "open-ended",
        })
        self.assertEqual(assigned_category.status_code, 200)

        received = sender.get(
              f"/api/rooms/ROOM01/messages?room_participant_id={sender_id}&after_id=0"
        ).get_json()
        sent_message = next(message for message in received["messages"] if message["text"] == "Hello")
        self.assertNotIn("timestamp", sent_message)


if __name__ == "__main__":
    unittest.main()