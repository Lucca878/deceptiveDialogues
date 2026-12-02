"""Server-enforced phase gates, private checks, and configurable dialogue turns."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from threading import Barrier
import unittest
from unittest.mock import patch

from sqlalchemy import MetaData, Table, select
from werkzeug.datastructures import MultiDict

import server
from app.database import db
from screening_fixtures import assert_initial_phase_acknowledged
import test_role_readiness as readiness


class StudyPhaseMarkup(HTMLParser):
    """Inspect rendered form structure without depending on whitespace or CSS."""

    def __init__(self, html):
        super().__init__()
        self.elements = []
        self.stack = []
        self.legend_text = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs), tuple(self.stack)))
        if tag not in {"input", "meta", "link", "br", "hr", "img"}:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in self.stack:
            del self.stack[len(self.stack) - 1 - self.stack[::-1].index(tag):]

    def handle_data(self, data):
        if "legend" in self.stack:
            self.legend_text.append(data)


class StudyPhaseTests(unittest.TestCase):
    # Reuse setup without inheriting and rerunning the existing protocol tests.
    eligible_client = readiness.RoleReadinessTests.eligible_client
    pair = readiness.RoleReadinessTests.pair
    tearDown = readiness.RoleReadinessTests.tearDown

    def setUp(self):
        integrated_configuration = deepcopy(server.STUDY_CONFIGURATION)
        readiness.RoleReadinessTests.setUp(self)
        self.now = 1000.0
        self.base = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
        for target, options in (
            ("server.STUDY_CONFIGURATION", {"new": integrated_configuration}),
            ("server._utc_timestamp", {"side_effect": self.utc}),
            ("server._timeout_utc", {"side_effect": self.utc}),
            ("server.monotonic", {"side_effect": lambda: self.now}),
            ("server._timeout_now", {"side_effect": lambda: self.now}),
            ("server.choice", {"side_effect": lambda values: values[0]}),
            ("server.sample", {"side_effect": lambda values, count: list(values)[:count]}),
            ("server.shuffle", {"side_effect": lambda values: None}),
        ):
            replacement = patch(target, **options)
            mocked = replacement.start()
            if target == "server.sample":
                self.sample = mocked
            elif target == "server.shuffle":
                self.shuffle = mocked
            self.addCleanup(replacement.stop)
        self.configuration = server.STUDY_CONFIGURATION

    def utc(self):
        return (self.base + timedelta(seconds=self.now - 1000)).isoformat(timespec="milliseconds")

    def prepare_pair(self, condition="feedback"):
        self.pair()
        self.room = server.rooms["ROOM01"]
        clients = {"first": self.first, "second": self.second}
        self.roles = {
            role: (clients[pid], pid) for pid, role in self.room["participants"].items()
        }
        self.room["conditions"] = {self.roles["interviewer"][1]: condition}

    def start_pair(self, condition="feedback"):
        self.prepare_pair(condition)
        clients = {"first": self.first, "second": self.second}
        for client in clients.values():
            instructions = client.get("/role-instructions")
            self.assertEqual(instructions.status_code, 200)
            self.assertIn(f'{self.configuration["questions_per_dialogue"]} questions'.encode(), instructions.data)
            self.assertNotIn(b"{{ questions_per_dialogue }}", instructions.data)
            self.assertIn(self.configuration["phases"][0]["announcement"][condition].encode(), instructions.data)
            self.assertEqual(client.post("/role-instructions").status_code, 302)
        assert_initial_phase_acknowledged(self, tuple(clients.values()))
        self.assertEqual(len(self.events("phase_started")), 1)
        self.assertEqual(len(self.events("phase_ready")), 2)
        self.assertEqual(len(self.events("participant_ready")), 2)

    def events(self, kind):
        return [event for event in self.room["raw_events"] if event["event_type"] == kind]

    def submit(self, client, gate=None, city=None, visit=True, **extra):
        gate = gate or self.room["phase_gate"]
        if visit:
            self.assertEqual(client.get("/study-phase").status_code, 200)
        data = {"phase_id": gate["phase_id"], "stage": gate["stage"], **extra}
        if city is not None:
            data["city_id"] = city
        return client.post("/study-phase", data=data)

    def acknowledge(self):
        gate = self.room["phase_gate"]
        self.assertEqual(gate["stage"], "announcement")
        self.assertGreater(gate["phase_index"], 1)
        for client in (self.first, self.second):
            page = client.get("/study-phase")
            self.assertNotIn(b"The next conversations", page.data)
            self.assertNotIn(b"A question about the conversation", page.data)
        self.assertEqual(self.submit(self.first, gate).location, "/study-phase")
        waiting = self.first.get("/study-phase")
        self.assertIn(b"Waiting for your partner", waiting.data)
        self.assertNotIn(b'id="study-phase-form"', waiting.data)
        self.assertEqual(self.first.get("/dialogue").location, "/study-phase")
        self.assertEqual(self.submit(self.second, gate).location, "/dialogue")
        self.assertIsNone(self.room["phase_gate"])

    def action(self, role, suffix, **data):
        client, pid = self.roles[role]
        return client.post(f"/api/rooms/ROOM01/{suffix}", json={"room_participant_id": pid, **data})

    def finish_dialogue(self, expected_feedback=False):
        for client in (self.first, self.second):
            response = client.get("/dialogue")
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(b'id="dialogue-counter"', response.data)
            self.assertIn(f'aria-valuemax="{self.configuration["questions_per_dialogue"]}"'.encode(), response.data)
        number = self.room["current_claim"]["dialogue_id"]
        question_count = self.configuration["questions_per_dialogue"]
        for client, pid in self.roles.values():
            payload = client.get("/api/rooms/ROOM01/messages", query_string={"room_participant_id": pid}).get_json()
            self.assertEqual(payload["questions_per_dialogue"], question_count)
            self.assertEqual(payload["question_number"], 1)
        for turn in range(1, question_count + 1):
            self.assertEqual(self.action("interviewer", "messages", text=f"Question {turn}?").status_code, 201)
            self.assertEqual(self.action("interviewee", "messages", text=f"Answer {turn}.").status_code, 201)
            self.assertEqual(self.action("interviewer", "question-type", question_type="open-ended").status_code, 200)
            self.assertEqual(self.action("interviewee", "question-heat", heat_rating=3,
                                         dialogue_number=number, turn_number=turn).status_code, 201)
        self.assertTrue(self.room["current_claim"]["question_turns_ended"])
        self.assertEqual(self.action("interviewer", "messages", text="One too many?").status_code, 403)
        response = self.action("interviewer", "judgement", judgement="true", confidence=70)
        self.assertEqual(response.status_code, 201)
        expected = {"status": "ok"}
        if expected_feedback:
            expected["correct"] = self.room["current_claim"]["truth_status"]
        self.assertEqual(response.get_json(), expected)
        for client, pid in self.roles.values():
            payload = client.get("/api/rooms/ROOM01/messages", query_string={"room_participant_id": pid}).get_json()
            if number == 10 and self.room["participants"][pid] == "interviewee":
                self.assertEqual(payload["next_url"], "/study-phase" if self.configuration["phases"][-1]["attention_check"] else "/feedback")
                self.assertNotIn("seconds_remaining", payload)
            else:
                self.assertEqual(payload["question_number"], question_count)
            for private in ("correct", "ground_truth", "truth_status", "conditions"):
                self.assertNotIn(private, payload)
        self.assertEqual(self.action("interviewer", "judgement", judgement="true", confidence=70).get_json(), expected)
        self.assertEqual(self.action("interviewer", "judgement", judgement="false", confidence=70).status_code, 409)
        self.assertEqual(len([event for event in self.events("judgement_submitted")
                              if event["dialogue_number"] == number]), 1)
        self.assertEqual(self.action("interviewer", "continue").status_code, 201)
        self.assertEqual(self.action("interviewer", "continue").status_code, 200 if number == 10 else 409)
        self.now += 4
        client, pid = self.roles["interviewer"]
        self.assertEqual(client.get("/api/rooms/ROOM01/messages", query_string={
            "room_participant_id": pid,
        }).status_code, 200)

    def answer_check(self):
        final = self.room["current_claim_index"] == 10
        gate = (self.room["phase_gate_history"][(self.configuration["phases"][-1]["id"], "attention_check")]
            if final else self.room["phase_gate"])
        self.assertEqual(gate["stage"], "attention_check")
        last_claim = self.room["dialogues"][-1]
        self.assertEqual(gate["correct_city_id"], last_claim["city_id"])
        option_ids = [option["id"] for option in gate["options"]]
        self.assertEqual(len(option_ids), 5)
        self.assertEqual(len(set(option_ids)), 5)
        self.assertEqual(option_ids.count(last_claim["city_id"]), 1)
        distractors = set(option_ids) - {last_claim["city_id"]}
        self.assertEqual(len(distractors), 4)
        self.assertTrue(distractors <= set(self.configuration["attention_check"]["distractor_city_ids"]))
        wrong = next(city for city in option_ids if city != last_claim["city_id"])
        for client in (self.first, self.second):
            response = client.get("/study-phase")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            for private in (b"correct_city_id", b"ground_truth", b"truth_status", b"conditions", b"familiarity"):
                self.assertNotIn(private, response.data)
        self.assertEqual(self.submit(self.first, gate, wrong, visit=False).location, "/feedback" if final else "/study-phase")
        waiting = self.first.get("/study-phase")
        if final:
            self.assertEqual(waiting.location, "/feedback")
        else:
            self.assertIn(b"Waiting for your partner", waiting.data)
        self.assertNotIn(b"correct", waiting.data.lower())
        self.assertNotIn(b"city-id", waiting.data)
        self.assertEqual(self.second.get("/dialogue").location, "/study-phase")
        self.assertEqual(self.submit(self.second, gate, last_claim["city_id"], visit=False).status_code, 302)
        accepted = deepcopy(self.events("attention_check_submitted"))
        self.assertEqual(self.submit(self.first, gate, wrong, visit=False).status_code, 302)
        self.assertEqual(self.submit(self.first, gate, last_claim["city_id"], visit=False).status_code, 409)
        self.assertEqual(self.events("attention_check_submitted"), accepted)
        return gate

    def rows(self, name):
        with server.app.app_context():
            table = Table(name, MetaData(), autoload_with=db.engine)
            with db.engine.connect() as connection:
                return list(connection.execute(select(table)).mappings())

    def prepare_final_answer(self, check_enabled=True):
        """Complete earlier paired phases through HTTP, leaving final category/rating pending."""
        self.configuration["questions_per_dialogue"] = 1
        self.configuration["phases"][-1]["attention_check"] = check_enabled
        self.start_pair()
        for number in range(1, 10):
            if number in (3, 9):
                self.acknowledge()
            self.finish_dialogue(expected_feedback=3 <= number <= 8)
            if number in (2, 8):
                self.answer_check()
        for client, _ in self.roles.values():
            self.assertEqual(client.get("/dialogue").status_code, 200)
        self.assertEqual(self.room["current_claim"]["dialogue_id"], 10)
        self.assertEqual(self.action("interviewer", "messages", text="Final question?").status_code, 201)
        self.assertEqual(self.action("interviewee", "messages", text="Final answer.").status_code, 201)

    def rate_final_answer(self, destination="/study-phase"):
        response = self.action("interviewee", "question-heat", heat_rating=3,
                               dialogue_number=10, turn_number=1)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json(), {"ok": True, "next_url": destination})

    def final_gate(self):
        return self.room["phase_gate_history"][(self.configuration["phases"][-1]["id"], "attention_check")]

    def assert_downstream_blocked(self, role, destination):
        client, _ = self.roles[role]
        events_before = deepcopy(self.room["raw_events"])
        for path in ("/feedback", "/debriefing", "/study-ended", "/complete-study"):
            with self.subTest(role=role, path=path, destination=destination):
                self.assertEqual(client.get(path).location, destination)
        self.assertEqual(client.post("/submit_feedback", data=self.feedback_form()).location, destination)
        self.assertEqual(self.room["raw_events"], events_before)
        self.assertNotIn(self.roles[role][1], self.room.get("feedback_submissions", {}))
        self.assertNotIn(self.roles[role][1], self.room.get("participants_completed_at", {}))

    def feedback_form(self):
        return {"task_skill": "5", "task_difficulty": "4", "task_motivation": "6",
                "strategy": "Ask focused questions", "additional_feedback": ""}

    def complete_own_check(self, role):
        client, _ = self.roles[role]
        gate = self.final_gate()
        self.assertEqual(self.submit(client, gate, gate["correct_city_id"]).location, "/feedback")
        self.assertEqual(client.get("/study-phase").location, "/feedback")
        self.assertEqual(client.get("/api/study-phase", query_string={
            "phase_id": gate["phase_id"], "stage": gate["stage"],
        }).get_json(), {"next_url": "/feedback"})

    def complete_own_handoff(self, role):
        client, _ = self.roles[role]
        self.assertEqual(client.get("/feedback").status_code, 200)
        self.assertEqual(client.post("/submit_feedback", data=self.feedback_form()).location, "/debriefing")
        self.assertEqual(client.get("/debriefing").status_code, 200)
        self.assertEqual(client.get("/study-ended").status_code, 200)
        self.assertEqual(client.get("/complete-study").location, server.app.config["PROLIFIC_COMPLETION_URL"])

    def finish_final_judgement(self, destination="/study-phase"):
        self.assertEqual(self.action("interviewer", "question-type", question_type="open-ended").status_code, 200)
        self.assertEqual(self.action("interviewer", "judgement", judgement="true", confidence=70).status_code, 201)
        response = self.action("interviewer", "continue")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json(), {"status": "ok", "next_url": destination})

    def test_final_rating_is_required_and_interviewee_handoff_does_not_wait_for_partner_work(self):
        self.prepare_final_answer()
        for role in self.roles:
            self.assert_downstream_blocked(role, "/dialogue")
            self.assertEqual(self.roles[role][0].get("/study-phase").location, "/dialogue")
        self.assertEqual(self.action("interviewer", "continue").status_code, 403)
        self.assertEqual(self.action("interviewer", "judgement", judgement="true", confidence=70).status_code, 403)
        self.assertNotIn(("final", "attention_check"), self.room["phase_gate_history"])
        self.rate_final_answer()
        self.assertIsNone(self.room["phase_gate"])
        self.assert_downstream_blocked("interviewee", "/study-phase")
        self.assert_downstream_blocked("interviewer", "/dialogue")
        interviewer, interviewer_pid = self.roles["interviewer"]
        gate = self.final_gate()
        self.assertEqual(self.submit(interviewer, gate, gate["correct_city_id"], visit=False).status_code, 409)
        self.assertEqual(self.action("interviewee", "continue").status_code, 403)
        self.assertEqual(self.action("interviewee", "judgement", judgement="true", confidence=70).status_code, 403)
        self.complete_own_check("interviewee")
        self.complete_own_handoff("interviewee")
        self.assertEqual(set(gate["submissions"]), {self.roles["interviewee"][1]})
        self.assertEqual(self.room["current_claim_index"], 9)
        self.assertIsNone(self.room["current_claim"].get("judgement"))
        self.assertIsNotNone(self.room["current_claim"]["pending_question_type_message_id"])
        self.assertEqual([event["dialogue_number"] for event in self.events("phase_completed")], [2, 8])
        self.assert_downstream_blocked("interviewer", "/dialogue")
        self.now += 10000
        server._sweep_message_timeouts()
        self.assertIsNone(self.room.get("message_timeout"))
        self.assertNotIn("termination", self.room)
        # The departed interviewee must not turn the saved final check into a paired mutation gate.
        self.finish_final_judgement()
        self.assert_downstream_blocked("interviewer", "/study-phase")
        self.assertNotIn(interviewer_pid, self.room.get("participants_completed_at", {}))
        self.complete_own_check("interviewer")
        self.complete_own_handoff("interviewer")
        saved = self.rows("raw_test")
        self.assertEqual(len([row for row in saved if row["event_type"] == "study_completed"]), 2)
        final_checks = [row for row in saved if row["event_type"] == "attention_check_submitted" and row["dialogue_number"] == 10]
        final_phase = next(row for row in saved if row["event_type"] == "phase_completed" and row["dialogue_number"] == 10)
        self.assertLess(next(row for row in final_checks if row["participant_id"] == self.room["participant_ids"][self.roles["interviewee"][1]])["occurred_at"], final_phase["occurred_at"])
        self.assertEqual(len(final_checks), 2)
        self.assertEqual(self.rows("unfinished_test"), [])

    def test_interviewer_can_finish_first_but_cannot_skip_judgement_continue_or_own_check(self):
        self.prepare_final_answer()
        self.rate_final_answer()
        interviewer, _ = self.roles["interviewer"]
        self.assertEqual(self.action("interviewer", "question-type", question_type="open-ended").status_code, 200)
        self.assert_downstream_blocked("interviewer", "/dialogue")
        self.assertEqual(self.action("interviewer", "continue").status_code, 403)
        self.assertEqual(self.action("interviewer", "judgement", judgement="true", confidence=70).get_json(), {"status": "ok"})
        self.assert_downstream_blocked("interviewer", "/dialogue")
        gate = self.final_gate()
        self.assertEqual(self.submit(interviewer, gate, gate["correct_city_id"], visit=False).status_code, 409)
        self.assertEqual(self.action("interviewer", "continue").get_json(), {"status": "ok", "next_url": "/study-phase"})
        self.assertEqual(self.room["current_claim_index"], 10)
        self.assertIsNone(self.room["current_claim"])
        self.assertIsNone(self.room["phase_gate"])
        self.assert_downstream_blocked("interviewer", "/study-phase")
        self.complete_own_check("interviewer")
        self.complete_own_handoff("interviewer")
        self.assert_downstream_blocked("interviewee", "/study-phase")
        self.complete_own_check("interviewee")
        self.complete_own_handoff("interviewee")
        self.assertTrue(self.room["phases_resolved"])

    def test_final_check_options_and_retries_stay_stable_without_countdown_or_partner_wait(self):
        self.prepare_final_answer()
        self.sample.reset_mock()
        self.shuffle.reset_mock()
        self.rate_final_answer()
        gate = self.final_gate()
        options = deepcopy(gate["options"])
        correct = gate["correct_city_id"]
        option_ids = [option["id"] for option in options]
        self.assertEqual(len(set(option_ids)), 5)
        self.assertEqual(option_ids.count(correct), 1)
        self.assertEqual(correct, self.room["current_claim"]["city_id"])
        self.assertTrue(set(option_ids) - {correct} <= set(self.configuration["attention_check"]["distractor_city_ids"]))
        interviewee, pid = self.roles["interviewee"]
        self.assertEqual(self.submit(interviewee, gate, correct, visit=False).status_code, 409)
        self.assertEqual(gate["started_at"], {})
        for _ in range(2):
            page = interviewee.get("/study-phase")
            self.assertEqual(page.headers["Cache-Control"], "no-store")
            markup = StudyPhaseMarkup(page.get_data(as_text=True))
            self.assertEqual([attrs["value"] for tag, attrs, _ in markup.elements if tag == "input" and attrs.get("type") == "radio"], option_ids)
            self.assertNotIn(b"Waiting for your partner", page.data)
            for private in (b"correct_city_id", b"truth_status", b"ground_truth", b"conditions"):
                self.assertNotIn(private, page.data)
            self.assertEqual(interviewee.get("/api/rooms/ROOM01/messages", query_string={"room_participant_id": pid}).get_json(),
                             {"next_url": "/study-phase", "dialogue_complete": False})
        started_at = gate["started_at"][pid]
        self.assertEqual(self.submit(interviewee, gate, "not-an-option", visit=False).status_code, 400)
        self.now += 9
        self.assertEqual(self.submit(interviewee, gate, correct, visit=False, room_participant_id=self.roles["interviewer"][1],
                                     role="interviewer", occurred_at="1900-01-01").location, "/feedback")
        event = self.events("attention_check_submitted")[-1]
        self.assertEqual(event["participant_id"], self.room["participant_ids"][pid])
        self.assertEqual(event["event_data"]["role"], "interviewee")
        self.assertEqual(event["started_at"], started_at)
        self.assertEqual(event["occurred_at"], self.utc())
        self.assertEqual(event["duration_seconds"], 9.0)
        accepted = deepcopy(self.events("attention_check_submitted"))
        self.assertEqual(self.submit(interviewee, gate, correct, visit=False).location, "/feedback")
        wrong = next(city for city in option_ids if city != correct)
        self.assertEqual(self.submit(interviewee, gate, wrong, visit=False).status_code, 409)
        self.finish_final_judgement()
        for key in ("transition_end", "transition_pending", "transition_advanced"):
            self.assertNotIn(key, self.room)
        self.assertIsNone(self.room.get("message_timeout"))
        snapshot = deepcopy(self.room["dialogues"])
        self.assertEqual(self.action("interviewer", "continue").status_code, 200)
        self.assertEqual(self.room["dialogues"], snapshot)
        self.assertEqual(len([event for event in self.events("dialogue_continued") if event["dialogue_number"] == 10]), 1)
        interviewer, _ = self.roles["interviewer"]
        page = interviewer.get("/study-phase")
        markup = StudyPhaseMarkup(page.get_data(as_text=True))
        self.assertEqual([attrs["value"] for tag, attrs, _ in markup.elements if tag == "input" and attrs.get("type") == "radio"], option_ids)
        self.assertEqual(self.events("attention_check_submitted"), accepted)
        self.complete_own_check("interviewer")
        accepted = deepcopy(self.events("attention_check_submitted"))
        self.assertEqual(self.submit(interviewee, gate, correct, visit=False).location, "/feedback")
        self.assertEqual(self.submit(interviewer, gate, correct, visit=False).location, "/feedback")
        self.assertEqual(self.events("attention_check_submitted"), accepted)
        self.assertEqual(gate["options"], options)
        self.sample.assert_called_once()
        self.shuffle.assert_called_once()

    def test_disabled_final_check_still_requires_own_role_completion(self):
        self.prepare_final_answer(check_enabled=False)
        self.assert_downstream_blocked("interviewee", "/dialogue")
        self.rate_final_answer(destination="/feedback")
        self.complete_own_handoff("interviewee")
        self.assert_downstream_blocked("interviewer", "/dialogue")
        self.finish_final_judgement(destination="/feedback")
        self.complete_own_handoff("interviewer")
        self.assertNotIn(("final", "attention_check"), self.room["phase_gate_history"])
        self.assertEqual([event["dialogue_number"] for event in self.events("attention_check_submitted")], [2, 2, 8, 8])
        self.assertTrue(self.room["phases_resolved"])

    def test_early_feedback_withholds_open_partner_intervals_and_later_saves_full_duration_once(self):
        self.prepare_final_answer()
        self.rate_final_answer()
        self.assertEqual(self.action("interviewer", "question-type", question_type="open-ended").status_code, 200)
        self.now += 7
        self.assertEqual(self.action("interviewer", "judgement", judgement="true", confidence=70).status_code, 201)
        judgement = self.events("judgement_submitted")[-1]
        self.assertIsNone(judgement["ended_at"])
        interviewer, interviewer_pid = self.roles["interviewer"]
        state = server.study_sessions[self.room["participant_ids"][interviewer_pid]]
        visit = deepcopy(state["open_page_visit"])
        self.complete_own_check("interviewee")
        interviewee, _ = self.roles["interviewee"]
        self.assertEqual(interviewee.get("/feedback").status_code, 200)
        self.assertEqual(interviewee.post("/submit_feedback", data=self.feedback_form()).location, "/debriefing")
        saved = {row["event_id"]: row for row in self.rows("raw_test")}
        self.assertNotIn(judgement["event_id"], saved)
        self.assertNotIn(visit["event_id"], saved)
        self.assertIn(self.events("attention_check_submitted")[-1]["event_id"], saved)
        self.assertIn(self.events("feedback_submitted")[-1]["event_id"], saved)
        self.assertEqual(interviewee.get("/debriefing").status_code, 200)
        self.assertEqual(interviewee.get("/complete-study").location, server.app.config["PROLIFIC_COMPLETION_URL"])
        saved = {row["event_id"]: row for row in self.rows("raw_test")}
        self.assertNotIn(judgement["event_id"], saved)
        self.assertNotIn(visit["event_id"], saved)
        self.now += 23
        continued_at = self.utc()
        self.assertEqual(self.action("interviewer", "continue").status_code, 201)
        saved = {row["event_id"]: row for row in self.rows("raw_test")}
        self.assertEqual(saved[judgement["event_id"]]["duration_seconds"], 30.0)
        self.assertEqual(saved[judgement["event_id"]]["ended_at"], datetime.fromisoformat(continued_at).replace(tzinfo=None))
        self.assertEqual(saved[judgement["event_id"]]["event_data"], judgement["event_data"])
        self.assertNotIn(visit["event_id"], saved)
        self.assertEqual(interviewer.get("/study-phase").status_code, 200)
        self.now += 5
        self.complete_own_check("interviewer")
        saved = {row["event_id"]: row for row in self.rows("raw_test")}
        self.assertEqual(saved[visit["event_id"]]["duration_seconds"], 30.0)
        self.assertEqual(saved[visit["event_id"]]["started_at"], datetime.fromisoformat(visit["entered_at"]).replace(tzinfo=None))
        self.assertEqual(saved[visit["event_id"]]["ended_at"], datetime.fromisoformat(continued_at).replace(tzinfo=None))
        self.assertEqual(self.action("interviewer", "continue").get_json(), {"status": "ok", "next_url": "/feedback"})
        self.complete_own_handoff("interviewer")
        rows = self.rows("raw_test")
        self.assertEqual(len({row["event_id"] for row in rows}), len(rows))
        self.assertEqual(next(row for row in rows if row["event_id"] == judgement["event_id"]), saved[judgement["event_id"]])
        self.assertEqual(next(row for row in rows if row["event_id"] == visit["event_id"]), saved[visit["event_id"]])

    def test_default_layout_keeps_ten_balanced_claims_and_persists_all_phase_events(self):
        self.configuration["questions_per_dialogue"] = 2
        self.start_pair()
        for number in range(1, 11):
            if number in (3, 9):
                self.assertEqual(self.room["phase_gate"]["phase_index"], 2 if number == 3 else 3)
                self.acknowledge()
            else:
                self.assertIsNone(self.room.get("phase_gate"))
            self.finish_dialogue(expected_feedback=3 <= number <= 8)
            if number in (2, 8, 10):
                if number == 10:
                    self.assertIsNone(self.room["phase_gate"])
                    for client in (self.first, self.second):
                        for path in ("/feedback", "/debriefing", "/complete-study"):
                            self.assertEqual(client.get(path).location, "/study-phase")
                        self.assertEqual(client.post("/submit_feedback", data={}).location, "/study-phase")
                    self.assertNotIn("feedback_submissions", self.room)
                else:
                    self.assertEqual(self.room["phase_gate"]["stage"], "attention_check")
                self.answer_check()
        self.assertTrue(self.room["phases_resolved"])
        self.assertIsNone(self.room["phase_gate"])
        self.assertEqual(len(self.room["dialogues"]), 10)
        self.assertEqual(sum(claim["truth_status"] for claim in self.room["dialogues"]), 5)
        self.assertEqual(len(self.events("phase_started")), 3)
        self.assertEqual(len(self.events("phase_completed")), 3)
        self.assertEqual(len(self.events("phase_ready")), 6)
        checks = self.events("attention_check_submitted")
        self.assertEqual(len(checks), 6)
        self.assertEqual(sum(event["event_data"]["correct"] for event in checks), 3)
        starts = self.events("dialogue_started")
        self.assertEqual([event["event_data"]["phase_id"] for event in starts],
                         ["baseline"] * 2 + ["training"] * 6 + ["final"] * 2)
        self.assertEqual([event["event_data"]["phase_index"] for event in starts], [1] * 2 + [2] * 6 + [3] * 2)
        self.assertEqual([event["event_data"]["feedback_enabled"] for event in starts],
                         [False] * 2 + [True] * 6 + [False] * 2)
        self.assertTrue(all(event["event_data"]["questions_per_dialogue"] == 2 for event in starts))
        for client in (self.first, self.second, self.first):
            self.assertEqual(client.get("/dialogue").location, "/feedback")
            self.assertEqual(client.post("/submit_feedback", data={
                "task_skill": "5", "task_difficulty": "4", "task_motivation": "6",
                "strategy": "Focused questions", "additional_feedback": "",
            }).location, "/debriefing")
        saved = self.rows("raw_test")
        self.assertEqual(len({row["event_id"] for row in saved}), len(saved))
        for kind in ("phase_started", "phase_completed", "phase_ready", "attention_check_submitted"):
            actual = {row["event_id"]: row for row in saved if row["event_type"] == kind}
            self.assertEqual(set(actual), {event["event_id"] for event in self.events(kind)})
            for event in self.events(kind):
                self.assertEqual(actual[event["event_id"]]["event_data"], event["event_data"])
                self.assertEqual(actual[event["event_id"]]["duration_seconds"], event.get("duration_seconds"))
        self.assertEqual(self.rows("unfinished_test"), [])

    def test_alternate_ordered_layout_skips_disabled_checks_and_uses_one_question(self):
        self.configuration["questions_per_dialogue"] = 1
        template = self.configuration["phases"][0]
        self.configuration["phases"] = [
            {**deepcopy(template), "id": name, "dialogue_count": count, "attention_check": enabled}
            for name, count, enabled in (("one", 1, False), ("two", 3, True), ("three", 6, False))
        ]
        self.start_pair("control")
        for number in range(1, 11):
            if number in (2, 5):
                self.assertEqual(self.room["phase_gate"]["phase_index"], 2 if number == 2 else 3)
                self.acknowledge()
            else:
                self.assertIsNone(self.room.get("phase_gate"))
            self.finish_dialogue()
            if number == 4:
                self.answer_check()
        self.assertEqual([event["dialogue_number"] for event in self.events("phase_started")], [1, 2, 5])
        self.assertEqual([event["dialogue_number"] for event in self.events("phase_completed")], [1, 4, 10])
        self.assertEqual(len(self.events("attention_check_submitted")), 2)
        self.assertTrue(self.room["phases_resolved"])
        self.assertEqual(self.first.get("/dialogue").location, "/feedback")

    def test_later_gate_requires_both_roles_and_blocks_chat_actions_and_timers(self):
        gate = self.prepare_announcement()
        self.assertEqual(gate["stage"], "announcement")
        self.assertEqual(gate["phase_index"], 2)
        messages_before = deepcopy(self.room["messages"])
        events_before = deepcopy(self.room["raw_events"])
        for role, (client, pid) in self.roles.items():
            for suffix, data in (
                ("messages", {"text": "Bypass?"}), ("typing", {}),
                ("question-type", {"question_type": "open-ended"}),
                ("question-heat", {"heat_rating": 3, "dialogue_number": gate["dialogue_number"], "turn_number": 1}),
                ("judgement", {"judgement": "true", "confidence": 80}), ("continue", {}),
                ("report-inappropriate", {"dialogue_number": 1}),
                ("presence", {"turn_id": "stale-turn", "present": True}),
            ):
                with self.subTest(role=role, action=suffix):
                    self.assertEqual(self.action(role, suffix, **data).status_code,
                                     403 if suffix == "question-heat" else 409)
            poll = client.get("/api/rooms/ROOM01/messages", query_string={"room_participant_id": pid})
            self.assertEqual(poll.get_json(), {"next_url": "/study-phase"})
        self.assertEqual(self.room["messages"], messages_before)
        self.assertEqual(self.room["raw_events"], events_before)
        self.assertEqual(self.submit(self.first, gate).location, "/study-phase")
        self.now += 10000
        server._sweep_message_timeouts()
        self.assertIsNone(self.room.get("message_timeout"))
        self.assertNotIn("termination", self.room)
        self.assertEqual(self.first.get("/api/study-phase", query_string={
            "phase_id": gate["phase_id"], "stage": gate["stage"],
        }).get_json(), {"next_url": None})
        self.assertEqual(self.submit(self.second, gate).location, "/dialogue")
        self.assertEqual(self.first.get("/api/study-phase", query_string={
            "phase_id": gate["phase_id"], "stage": gate["stage"],
        }).get_json(), {"next_url": "/dialogue"})
        self.assertEqual(self.first.get("/dialogue").status_code, 200)
        self.assertEqual(self.room["message_timeout"]["deadline"], self.now + 30)

    def test_later_gate_timing_starts_on_first_get_and_ignores_client_identity_and_clock(self):
        gate = self.prepare_announcement()
        started_at = self.utc()
        client, pid = self.roles["interviewee"]
        self.assertEqual(client.get("/api/study-phase").status_code, 200)
        self.assertNotIn(pid, gate["started_at"])
        self.assertEqual(self.submit(client, gate, visit=False).status_code, 409)
        self.assertEqual(client.get("/study-phase").status_code, 200)
        self.now += 20
        self.assertEqual(client.get("/study-phase").status_code, 200)
        self.now += 15
        response = self.submit(client, gate, visit=False, role="interviewer", participant_id="forged",
                               occurred_at="1900-01-01", started_at="forged", duration_seconds="999")
        self.assertEqual(response.status_code, 302)
        events = [event for event in self.events("phase_ready") if event["event_data"]["phase_index"] == 2]
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["participant_id"], self.room["participant_ids"][pid])
        self.assertEqual(event["event_data"], {"phase_id": "training", "phase_index": 2, "role": "interviewee"})
        self.assertEqual(event["room_id"], self.room["archive_id"])
        self.assertEqual(event["room_code"], "ROOM01")
        self.assertEqual(event["started_at"], started_at)
        self.assertEqual(event["occurred_at"], self.utc())
        self.assertEqual(event["ended_at"], self.utc())
        self.assertEqual(event["duration_seconds"], 35.0)
        self.assertEqual(self.submit(client, gate, visit=False).status_code, 302)
        self.assertEqual(len(self.events("phase_ready")), 3)

    def test_initial_readiness_timing_uses_first_instruction_get_and_allows_no_get(self):
        self.prepare_pair()
        client, pid = self.roles["interviewee"]
        partner, partner_pid = self.roles["interviewer"]
        self.assertEqual(client.get("/role-instructions").status_code, 200)
        started_at = self.utc()
        self.assertEqual(self.events("phase_started"), [])
        self.now += 20
        self.assertEqual(client.get("/role-instructions").status_code, 200)
        self.now += 15
        self.assertEqual(client.post("/role-instructions", data={
            "role": "interviewer", "participant_id": "forged", "phase_id": "training",
            "occurred_at": "1900-01-01", "started_at": "forged", "duration_seconds": "999",
        }).location, "/role-instructions")
        event = self.events("phase_ready")[0]
        self.assertEqual(event["participant_id"], self.room["participant_ids"][pid])
        self.assertEqual(event["event_data"], {"phase_id": "baseline", "phase_index": 1, "role": "interviewee"})
        self.assertEqual(event["room_id"], self.room["archive_id"])
        self.assertEqual(event["room_code"], "ROOM01")
        self.assertEqual(event["dialogue_number"], 1)
        self.assertEqual(event["started_at"], started_at)
        self.assertEqual(event["occurred_at"], self.utc())
        self.assertEqual(event["ended_at"], self.utc())
        self.assertEqual(event["duration_seconds"], 35.0)
        phase_start = self.events("phase_started")[0]
        self.assertEqual(phase_start["occurred_at"], self.utc())
        self.assertEqual(phase_start["event_data"], {
            "phase_id": "baseline", "phase_index": 1, "feedback_enabled": False,
        })
        self.assertEqual(phase_start["dialogue_number"], 1)
        accepted = deepcopy(self.room["raw_events"])
        self.now += 10
        self.assertEqual(client.get("/role-instructions").status_code, 200)
        self.assertEqual(client.post("/role-instructions").status_code, 302)
        self.assertEqual(self.room["raw_events"], accepted)
        self.assertEqual(partner.post("/role-instructions").status_code, 302)
        partner_event = self.events("phase_ready")[1]
        self.assertEqual(partner_event["participant_id"], self.room["participant_ids"][partner_pid])
        self.assertEqual(partner_event["event_data"]["role"], "interviewer")
        self.assertIsNone(partner_event["started_at"])
        self.assertIsNone(partner_event["duration_seconds"])
        self.assertEqual(partner_event["occurred_at"], self.utc())
        self.assertEqual(partner_event["ended_at"], self.utc())
        self.assertEqual(self.events("phase_started"), [phase_start])
        assert_initial_phase_acknowledged(self, (client, partner))

    def test_initial_readiness_and_writing_remain_paused_until_opening_claim(self):
        self.prepare_pair()
        self.assertEqual(self.first.get("/role-instructions").status_code, 200)
        self.assertEqual(self.first.post("/role-instructions").status_code, 302)
        self.now += 10000
        server._sweep_message_timeouts()
        self.assertEqual(self.first.get("/dialogue").location, "/role-instructions")
        self.assertIn(b"Waiting for your partner", self.first.get("/role-instructions").data)
        self.assertIsNone(self.room.get("message_timeout"))
        self.assertNotIn("termination", self.room)
        self.assertEqual(self.second.post("/role-instructions").status_code, 302)
        assert_initial_phase_acknowledged(self, (self.first, self.second))
        self.now += 10000
        server._sweep_message_timeouts()
        self.assertIsNone(self.room.get("message_timeout"))
        self.assertNotIn("termination", self.room)
        self.assertIsNone(self.room["current_claim"])
        self.assertEqual(self.room["messages"], [])
        for role in self.roles:
            for suffix, data in (("messages", {"text": "Too early"}), ("typing", {})):
                self.assertEqual(self.action(role, suffix, **data).status_code, 403)
        self.assertEqual(self.first.get("/dialogue").status_code, 200)
        self.assertEqual(self.room["message_timeout"]["deadline"], self.now + 30)
        self.assertEqual(len(self.events("dialogue_started")), 1)
        self.assertEqual(self.second.get("/dialogue").status_code, 200)
        self.assertEqual(len(self.events("dialogue_started")), 1)
        self.assertEqual(len(self.events("phase_started")), 1)

    def prepare_check(self, correct_in_pool=None):
        self.configuration["questions_per_dialogue"] = 1
        self.configuration["phases"][0]["dialogue_count"] = 1
        self.configuration["phases"][1]["dialogue_count"] = 7
        self.start_pair()
        if correct_in_pool is not None:
            self.assertEqual(self.first.get("/dialogue").status_code, 200)
            correct = self.room["current_claim"]["city_id"]
            others = [city for city in self.configuration["attention_check"]["distractor_city_ids"]
                      if city != correct][:6]
            self.configuration["attention_check"]["distractor_city_ids"] = (
                [correct, *others] if correct_in_pool else others
            )
        # Ignore the separate screening/claim samples; only the gate should sample now.
        self.sample.reset_mock()
        self.shuffle.reset_mock()
        if correct_in_pool is not None:
            # Exercise a known shuffled order, rather than asserting random lists differ.
            self.shuffle.side_effect = lambda options: options.reverse()
        self.finish_dialogue()
        return self.room["phase_gate"]

    def assert_sampled_check_stays_stable(self, correct_in_pool):
        gate = self.prepare_check(correct_in_pool=correct_in_pool)
        correct = gate["correct_city_id"]
        pool = self.configuration["attention_check"]["distractor_city_ids"]
        eligible = [city for city in pool if city != correct]
        self.assertEqual(correct in pool, correct_in_pool)
        self.sample.assert_called_once_with(eligible, 4)
        options = deepcopy(gate["options"])
        option_ids = [option["id"] for option in options]
        self.assertEqual(option_ids, list(reversed([correct, *eligible[:4]])))
        self.shuffle.assert_called_once_with(gate["options"])
        self.assertEqual(len(set(option_ids)), 5)
        names = {city_id: name for city_id, name, _ in server.CANDIDATE_CITIES}
        self.assertEqual(options, [{"id": city, "name": names[city]} for city in option_ids])
        for role, (client, _) in self.roles.items():
            for refresh in range(2):
                with self.subTest(role=role, refresh=refresh):
                    page = client.get("/study-phase")
                    self.assertEqual(page.status_code, 200)
                    markup = StudyPhaseMarkup(page.get_data(as_text=True))
                    radios = [(attrs, parents) for tag, attrs, parents in markup.elements
                              if tag == "input" and attrs.get("type") == "radio"]
                    self.assertEqual([attrs.get("value") for attrs, _ in radios], option_ids)
                    legends = [parents for tag, _, parents in markup.elements if tag == "legend"]
                    self.assertEqual(len(legends), 1)
                    self.assertIn("fieldset", legends[0])
                    self.assertEqual("".join(markup.legend_text).strip(),
                                     "Which city was the last conversation about?")
                    self.assertEqual(self.configuration["attention_check"]["prompt"],
                                     "Which city was the last conversation about?")
                    for attrs, parents in radios:
                        self.assertEqual(attrs.get("name"), "city_id")
                        self.assertIn("required", attrs)
                        self.assertIn("fieldset", parents)
                    self.assertFalse(any(tag == "select" for tag, _, _ in markup.elements))
                    self.assertNotIn(b"A question about the conversation", page.data)
                    self.assertNotIn(b"The next conversations", page.data)
                    self.assertEqual(client.get("/api/study-phase", query_string={
                        "phase_id": gate["phase_id"], "stage": gate["stage"],
                    }).get_json(), {"next_url": None})
                    self.assertIs(self.room["phase_gate"], gate)
                    self.assertEqual(gate["options"], options)
        # A configured but unsampled city is just as invalid as an unknown city.
        unsampled = next(city for city in eligible if city not in option_ids)
        rejected = self.submit(self.first, gate, unsampled, visit=False)
        self.assertEqual(rejected.status_code, 400)
        rejected_markup = StudyPhaseMarkup(rejected.get_data(as_text=True))
        self.assertEqual([attrs["value"] for tag, attrs, _ in rejected_markup.elements
                          if tag == "input" and attrs.get("type") == "radio"], option_ids)
        self.assertEqual(gate["submissions"], {})
        self.assertEqual(self.events("attention_check_submitted"), [])
        self.assertEqual(self.submit(self.first, gate, correct, visit=False).status_code, 302)
        accepted = deepcopy(self.events("attention_check_submitted"))
        self.assertEqual(self.first.get("/study-phase").status_code, 200)
        self.assertEqual(self.submit(self.first, gate, correct, visit=False).status_code, 302)
        self.assertEqual(self.submit(self.first, gate, eligible[0], visit=False).status_code, 409)
        self.assertEqual(self.events("attention_check_submitted"), accepted)
        self.assertEqual(self.submit(self.second, gate, correct, visit=False).status_code, 302)
        accepted = deepcopy(self.events("attention_check_submitted"))
        self.assertEqual(self.submit(self.first, gate, correct, visit=False).status_code, 302)
        self.assertEqual(self.submit(self.second, gate, correct, visit=False).status_code, 302)
        self.assertEqual(self.events("attention_check_submitted"), accepted)
        self.assertEqual(len(accepted), 2)
        self.assertEqual(gate["options"], options)
        self.assertIs(self.room["phase_gate_history"][(gate["phase_id"], gate["stage"])], gate)
        self.sample.assert_called_once_with(eligible, 4)
        self.shuffle.assert_called_once_with(gate["options"])

    def test_check_samples_four_distractors_when_correct_city_is_in_pool(self):
        self.assert_sampled_check_stays_stable(correct_in_pool=True)

    def test_check_samples_four_distractors_when_correct_city_is_outside_pool(self):
        self.assert_sampled_check_stays_stable(correct_in_pool=False)

    def prepare_announcement(self):
        self.prepare_check()
        self.answer_check()
        gate = self.room["phase_gate"]
        self.assertEqual((gate["phase_index"], gate["stage"]), (2, "announcement"))
        return gate

    def test_check_rejects_malformed_or_stale_forms_without_recording_an_answer(self):
        gate = self.prepare_check()
        self.assertEqual(self.first.get("/study-phase").status_code, 200)
        base = {"phase_id": gate["phase_id"], "stage": gate["stage"]}
        for data, expected in (
            ({}, 400), ({**base, "city_id": ""}, 400),
            ({**base, "city_id": "not-an-option"}, 400),
            ({**base, "city_id": "x" * 129}, 400),
            ({**base, "phase_id": "training", "city_id": gate["correct_city_id"]}, 409),
            (MultiDict([*base.items(), ("city_id", "bristol"), ("city_id", "derby")]), 400),
            (MultiDict([*base.items(), ("phase_id", "training"), ("city_id", "bristol")]), 400),
        ):
            with self.subTest(data=data):
                self.assertEqual(self.first.post("/study-phase", data=data).status_code, expected)
        self.assertEqual(self.events("attention_check_submitted"), [])
        self.assertEqual(gate["submissions"], {})
        self.now += 10000
        server._sweep_message_timeouts()
        self.assertIsNone(self.room.get("message_timeout"))
        self.assertNotIn("termination", self.room)

    def test_check_is_session_bound_and_stale_tabs_cannot_submit_for_partner(self):
        gate = self.prepare_check()
        outsider = self.eligible_client()
        self.assertEqual(outsider.get("/api/study-phase").status_code, 403)
        self.assertEqual(self.submit(outsider, gate, gate["correct_city_id"], visit=False).location, "/room")
        self.assertEqual(self.first.get("/study-phase").status_code, 200)
        self.assertEqual(self.submit(self.first, gate, gate["correct_city_id"], visit=False,
                                     room_participant_id="second").status_code, 302)
        self.assertEqual(set(gate["submissions"]), {"first"})
        self.assertEqual(self.submit(self.second, gate, gate["correct_city_id"], visit=False).status_code, 409)
        with self.second.session_transaction() as browser_session:
            saved_token = browser_session["room_token"]
            browser_session["room_token"] = "expired"
        self.assertEqual(self.second.get("/api/study-phase").status_code, 403)
        self.assertEqual(self.submit(self.second, gate, gate["correct_city_id"], visit=False).location, "/room")
        with self.second.session_transaction() as browser_session:
            browser_session["room_token"] = saved_token
        self.assertEqual(self.submit(self.second, gate, gate["correct_city_id"]).location, "/study-phase")
        next_gate = self.room["phase_gate"]
        self.assertEqual(next_gate["stage"], "announcement")
        self.assertEqual(next_gate["submissions"], {})
        self.assertEqual(self.submit(self.first, gate, gate["correct_city_id"], visit=False).status_code, 302)
        self.assertEqual(next_gate["submissions"], {})
        accepted = deepcopy(self.events("phase_ready"))
        # Phase one has no standalone gate: a stale/forged form cannot ready phase two.
        self.assertEqual(self.first.post("/study-phase", data={
            "phase_id": "baseline", "stage": "announcement",
        }).status_code, 409)
        self.assertEqual(self.events("phase_ready"), accepted)
        self.assertEqual(next_gate["submissions"], {})
        self.acknowledge()
        accepted = deepcopy(self.events("phase_ready"))
        self.assertEqual(self.submit(self.first, next_gate, visit=False).status_code, 302)
        self.assertEqual(self.events("phase_ready"), accepted)

    def test_concurrent_check_retries_create_one_timed_event_and_cannot_change_answer(self):
        gate = self.prepare_check()
        self.assertEqual(self.first.get("/study-phase").status_code, 200)
        with self.first.session_transaction() as browser_session:
            saved_session = dict(browser_session)
        self.now += 9
        barrier = Barrier(2)

        def send(_):
            client = server.app.test_client()
            with client.session_transaction() as browser_session:
                browser_session.update(saved_session)
            barrier.wait(timeout=10)
            return self.submit(client, gate, gate["correct_city_id"], visit=False).status_code

        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertEqual(list(executor.map(send, range(2))), [302, 302])
        event = self.events("attention_check_submitted")[0]
        self.assertEqual(len(self.events("attention_check_submitted")), 1)
        self.assertEqual(event["duration_seconds"], 9.0)
        self.assertEqual(event["occurred_at"], self.utc())
        self.assertEqual(event["ended_at"], self.utc())
        self.assertEqual(event["event_data"]["selected_city_id"], gate["correct_city_id"])
        self.assertIs(event["event_data"]["correct"], True)
        other = next(option["id"] for option in gate["options"] if option["id"] != gate["correct_city_id"])
        self.assertEqual(self.submit(self.first, gate, other, visit=False).status_code, 409)

    def test_general_condition_switch_can_never_be_overridden_by_phase_feedback(self):
        self.configuration["questions_per_dialogue"] = 1
        # Deliberately enable the phase for control; the general switch still forbids feedback.
        self.configuration["phases"][0]["feedback"]["control"] = True
        self.start_pair("control")
        self.finish_dialogue(expected_feedback=False)
        self.assertIs(self.events("dialogue_started")[0]["event_data"]["feedback_enabled"], False)
        for role, (client, pid) in self.roles.items():
            poll = client.get("/api/rooms/ROOM01/messages", query_string={"room_participant_id": pid})
            for private in ("correct", "ground_truth", "truth_status", "conditions"):
                self.assertNotIn(private, poll.get_json())
            self.assertEqual(self.action(role, "judgement", judgement="true", confidence=70).status_code, 403)

    def test_completed_phase_and_check_events_are_preserved_in_unfinished_storage(self):
        self.prepare_check()
        self.answer_check()
        self.acknowledge()
        self.assertEqual(self.first.get("/dialogue").status_code, 200)
        self.now += 40
        server._sweep_message_timeouts()
        self.assertEqual(self.room["termination"]["reason"], "confirmation_timeout")
        saved = self.rows("unfinished_test")
        for kind in ("phase_started", "phase_completed", "phase_ready", "attention_check_submitted"):
            expected = self.events(kind)
            actual = {row["event_id"]: row for row in saved if row["event_type"] == kind}
            self.assertEqual(set(actual), {event["event_id"] for event in expected})
            for event in expected:
                self.assertEqual(actual[event["event_id"]]["event_data"], event["event_data"])
                self.assertEqual(actual[event["event_id"]]["duration_seconds"], event.get("duration_seconds"))
        self.assertEqual(self.rows("raw_test"), [])


if __name__ == "__main__":
    unittest.main()