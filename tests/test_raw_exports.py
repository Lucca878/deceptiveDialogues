import csv
import json
from pathlib import Path
import shutil
import stat
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

from sqlalchemy import MetaData, Table, create_engine, select

import server
from app.database import db
from app.raw_exports import PARTICIPANT_COLUMNS, _room_columns, export_raw_study, export_run_tables
from app.run_tables import STUDY_PROTOCOL_VERSION, initialize_study_run, insert_raw_events, persist_unfinished_raw_events
from city_candidates import CANDIDATE_CITIES


class RawEventExportTests(unittest.TestCase):
    def setUp(self):
        # Isolate the dynamic raw_test table from the application's legacy ORM schema.
        self.engine = create_engine("sqlite:///:memory:")
        initialize_study_run(
            self.engine,
            "test",
            {"dialogue_count": 10, "human_verification_required": True},
            "dialogue_v2",
        )
        self.events = self._fixture_events()
        with self.engine.begin() as connection:
            insert_raw_events(connection, "test", self.events)

    def tearDown(self):
        # Dispose the in-memory database once export assertions finish.
        self.engine.dispose()

    def _fixture_events(self):
        participant_ids = ("participant-interviewer", "participant-interviewee")
        room_id = "opaque-room-id"
        room_code = "ROOM01"
        first_time = "2026-01-01T10:00:00.000+00:00"
        answers = {
            city_id: {"visited": "yes" if index < 10 else "no", "familiarity": 4 + (index % 3)}
            for index, (city_id, _, _) in enumerate(CANDIDATE_CITIES)
        }
        events = []

        def add(event_id, event_type, *, participant_id=None, dialogue_number=None, turn_number=None,
                occurred_at=None, started_at=None, ended_at=None, duration_seconds=None,
                event_data=None, event_room_id=room_id, event_room_code=room_code):
            events.append({
                "event_id": event_id,
                "participant_id": participant_id,
                "room_id": event_room_id,
                "room_code": event_room_code,
                "event_type": event_type,
                "dialogue_number": dialogue_number,
                "turn_number": turn_number,
                "occurred_at": occurred_at,
                "started_at": started_at,
                "ended_at": ended_at,
                "duration_seconds": duration_seconds,
                "event_data": event_data or {},
            })

        for index, participant_id in enumerate(participant_ids):
            participant_start = f"2026-01-01T10:00:{index:02d}.000+00:00"
            add(
                f"verification-{index}", "human_verification_completed", participant_id=participant_id,
                occurred_at="2026-01-01T10:00:01.000+00:00",
                started_at="2026-01-01T10:00:00.000+00:00",
                ended_at="2026-01-01T10:00:01.000+00:00", duration_seconds=1.0,
                # Keep one legacy pass to protect nullable outcome compatibility.
                event_data={
                    "verified": True,
                    **({"outcome": "passed"} if index == 0 else {}),
                    "prolific_id": f"prolific-{index}",
                    "verification_page_visits": ([{
                        "started_at": "2026-01-01T10:00:00.000+00:00",
                        "ended_at": "2026-01-01T10:00:01.000+00:00",
                        "duration_seconds": 1.0,
                    }] if index == 0 else []),
                },
                event_room_id=None, event_room_code=None,
            )
            add(f"start-{index}", "study_started", participant_id=participant_id, occurred_at=participant_start, event_room_id=None, event_room_code=None)
            add(f"consent-{index}", "consent_decided", participant_id=participant_id, occurred_at="2026-01-01T10:01:00.000+00:00", event_data={"decision": "accept"}, event_room_id=None, event_room_code=None)
            add(
                f"screening-{index}", "screening_completed", participant_id=participant_id,
                occurred_at="2026-01-01T10:02:00.000+00:00",
                event_data={"submission_id": f"screen-{index}", "screening_version": server.SCREENING_VERSION,
                            "claim_order": ["liverpool"], "answers": answers},
                event_room_id=None, event_room_code=None,
            )
            add(f"instructions-{index}", "instructions_completed", participant_id=participant_id, occurred_at="2026-01-01T10:03:00.000+00:00", event_room_id=None, event_room_code=None)
            add(
                f"page-dialogue-{index}", "page_visit", participant_id=participant_id,
                started_at="2026-01-01T10:04:00.000+00:00", ended_at="2026-01-01T10:10:40.000+00:00",
                duration_seconds=400.0, event_data={"page_name": "dialogue"},
            )

        add(
            "pair-1", "room_paired", occurred_at="2026-01-01T10:03:10.000+00:00",
            event_data={"participants": [
                {"participant_id": participant_ids[0], "role": "interviewer"},
                {"participant_id": participant_ids[1], "role": "interviewee"},
            ], "condition": "feedback"},
        )
        add("claim-1", "dialogue_started", participant_id=participant_ids[1], dialogue_number=1,
            started_at="2026-01-01T10:04:00.000+00:00",
            event_data={"role": "interviewee", "city_id": "liverpool", "claim": "I visited Liverpool.", "ground_truth": True})
        add("question-1", "message_sent", participant_id=participant_ids[0], dialogue_number=1, turn_number=1,
            occurred_at="2026-01-01T10:05:00.000+00:00",
            event_data={"role": "interviewer", "message": "What did you do there?", "is_claim": False})
        add("category-1", "question_type_assigned", participant_id=participant_ids[0], dialogue_number=1, turn_number=1,
            occurred_at="2026-01-01T10:05:01.000+00:00",
            event_data={"target_event_id": "question-1", "question_type": "open-ended"})
        add("answer-1", "message_sent", participant_id=participant_ids[1], dialogue_number=1, turn_number=1,
            occurred_at="2026-01-01T10:06:00.000+00:00",
            event_data={"role": "interviewee", "message": "I visited the waterfront.", "is_claim": False})
        add("dialogue-end-1", "dialogue_completed", participant_id=participant_ids[1], dialogue_number=1,
            started_at="2026-01-01T10:04:00.000+00:00", ended_at="2026-01-01T10:10:00.000+00:00",
            duration_seconds=360.0, event_data={"claim": "I visited Liverpool.", "ground_truth": True})
        add("judgement-1", "judgement_submitted", participant_id=participant_ids[0], dialogue_number=1,
            occurred_at="2026-01-01T10:10:10.000+00:00", started_at="2026-01-01T10:10:00.000+00:00",
            ended_at="2026-01-01T10:10:40.000+00:00", duration_seconds=40.0,
            event_data={"judgement": "true", "confidence": 80, "correct": True})
        add("continue-1", "dialogue_continued", participant_id=participant_ids[0], dialogue_number=1,
            occurred_at="2026-01-01T10:10:40.000+00:00")
        for index, participant_id in enumerate(participant_ids):
            add(f"feedback-{index}", "feedback_submitted", participant_id=participant_id,
                occurred_at="2026-01-01T10:14:30.000+00:00",
                event_data={"task_skill": 5 + index, "task_difficulty": 3, "task_motivation": 6,
                            "strategy": "Ask focused questions", "additional_feedback": "Optional comment"})
            add(f"completed-{index}", "study_completed", participant_id=participant_id,
                occurred_at="2026-01-01T10:15:00.000+00:00", started_at=participant_start,
                ended_at="2026-01-01T10:15:00.000+00:00", duration_seconds=900.0,
                event_data={"handoff_initiated": True})
        return events

    def test_raw_events_reconstruct_participant_and_room_csvs(self):
        output_directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, output_directory)
        with server.app.app_context():
            counts = export_raw_study(output_directory, "test", self.engine)

        self.assertEqual(counts, {"participants": 2, "rooms": 1, "dialogues": 1})
        participant_csv = next(output_directory.glob("participants_test_*.csv"))
        room_csv = next(output_directory.glob("rooms_test_*.csv"))
        with participant_csv.open(encoding="utf-8-sig", newline="") as source:
            reader = csv.DictReader(source)
            participants = list(reader)
            self.assertEqual(reader.fieldnames, list(PARTICIPANT_COLUMNS))
        interviewer_row = next(row for row in participants if row["role"] == "interviewer")
        interviewee_row = next(row for row in participants if row["role"] == "interviewee")
        self.assertEqual(interviewer_row["participant_id"], "participant-interviewer")
        self.assertEqual(interviewer_row["prolific_id"], "prolific-0")
        self.assertEqual(interviewer_row["study_run_id"], "test")
        self.assertEqual(interviewer_row["room_id"], "opaque-room-id")
        self.assertEqual(interviewer_row["condition"], "feedback")
        self.assertEqual(interviewee_row["condition"], "feedback")
        self.assertEqual(interviewer_row["entry_verification_outcome"], "passed")
        self.assertEqual(interviewee_row["entry_verification_outcome"], "")
        for row in (interviewer_row, interviewee_row):
            self.assertEqual(row["entry_verified"], "True")
            self.assertEqual(row["entry_verification_at"], "2026-01-01T10:00:01+00:00")
        self.assertEqual(interviewer_row["verification_duration_seconds"], "1.0")
        self.assertEqual(interviewer_row["screening_liverpool_visited"], "yes")
        self.assertEqual(interviewer_row["screening_liverpool_familiarity"], "4")
        self.assertEqual(interviewer_row["dialogue_duration_seconds"], "400.0")
        screenout_fields = ("screened_out", "screened_out_at", "screenout_reason",
                            "screening_visited_city_count", "screening_not_visited_city_count")
        for field in screenout_fields:
            self.assertEqual(interviewer_row[field], "")
            self.assertEqual(interviewee_row[field], "")
        for field in ("departure_status", "termination_reason", "departed_participant_id"):
            self.assertEqual(interviewer_row[field], "")
            self.assertEqual(interviewee_row[field], "")

        with room_csv.open(encoding="utf-8-sig", newline="") as source:
            reader = csv.DictReader(source)
            dialogues = list(reader)
            self.assertEqual(reader.fieldnames, list(_room_columns(1)))
        self.assertEqual(len(dialogues), 1)
        self.assertEqual(dialogues[0]["interviewer_participant_id"], "participant-interviewer")
        self.assertEqual(dialogues[0]["interviewee_participant_id"], "participant-interviewee")
        self.assertEqual(dialogues[0]["dialogue_duration_seconds"], "360.0")
        self.assertEqual(dialogues[0]["judgement_duration_seconds"], "40.0")
        self.assertEqual(dialogues[0]["judgement"], "true")
        self.assertEqual(dialogues[0]["interviewer_message_1"], "What did you do there?")
        self.assertEqual(dialogues[0]["question_type_interviewer_message_1"], "open-ended")
        self.assertEqual(dialogues[0]["question_heat_interviewer_message_1"], "")
        self.assertEqual(dialogues[0]["interviewee_message_1"], "I visited the waterfront.")
        self.assertEqual(dialogues[0]["interviewer_report_inappropriate"], "")
        self.assertEqual(dialogues[0]["interviewee_report_inappropriate"], "")

        complete_json = json.loads(next(output_directory.glob("complete_test_*.json")).read_text())
        room_json = json.loads(next(output_directory.glob("room_opaque-room-id_test_*.json")).read_text())
        self.assertEqual(len(complete_json["participants"]), 2)
        self.assertEqual(len(complete_json["rooms"]), 1)
        interviewer_json = next(
            item for item in complete_json["participants"]
            if item["participant_id"] == "participant-interviewer"
        )
        for participant in complete_json["participants"]:
            self.assertIs(participant["entry_verified"], True)
            self.assertEqual(participant["entry_verification_at"], "2026-01-01T10:00:01+00:00")
            self.assertEqual(participant["entry_verification_outcome"],
                             "passed" if participant["participant_id"] == "participant-interviewer" else None)
            for field in screenout_fields:
                self.assertIsNone(participant[field])
        self.assertEqual(interviewer_json["page_visits"][0], {
            "page_name": "verification",
            "entered_at": "2026-01-01T10:00:00.000+00:00",
            "exited_at": "2026-01-01T10:00:01.000+00:00",
            "duration_seconds": 1.0,
            "room_id": None,
            "sequence": 1,
        })
        self.assertEqual(room_json["room"]["dialogues"][0]["turns"][0]["question_type_interviewer_message"], "open-ended")
        self.assertIsNone(room_json["room"]["dialogues"][0]["turns"][0]["question_heat_interviewer_message"])
        self.assertIsNone(room_json["room"]["dialogues"][0]["interviewer_report_inappropriate"])
        self.assertIsNone(room_json["room"]["dialogues"][0]["interviewee_report_inappropriate"])
        self.assertEqual(room_json["room"]["dialogues"][0]["terminations"], [])

    def _report_event(self, role, value, dialogue_number=1, **overrides):
        return {
            "event_id": f"report-{role}-{dialogue_number}",
            "participant_id": f"participant-{role}",
            "room_id": "opaque-room-id",
            "room_code": "ROOM01",
            "event_type": "dialogue_report_recorded",
            "dialogue_number": dialogue_number,
            "occurred_at": "2026-01-01T10:10:40.000+00:00",
            "event_data": {"report_inappropriate": value, "role": role},
            **overrides,
        }

    def _export_room_reports(self, extra_events):
        with self.engine.begin() as connection:
            insert_raw_events(connection, "test", extra_events)
        output_directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, output_directory)
        with server.app.app_context():
            export_raw_study(output_directory, "test", self.engine)
        with next(output_directory.glob("rooms_test_*.csv")).open(encoding="utf-8-sig", newline="") as source:
            csv_rows = list(csv.DictReader(source))
        room = json.loads(next(output_directory.glob("room_opaque-room-id_test_*.json")).read_text())["room"]
        combined = json.loads(next(output_directory.glob("complete_test_*.json")).read_text())
        rooms = json.loads(next(output_directory.glob("rooms_test_*.json")).read_text())
        self.assertEqual(combined["rooms"][0]["dialogues"], room["dialogues"])
        self.assertEqual(rooms["rooms"][0]["dialogues"], room["dialogues"])
        return room["dialogues"], csv_rows

    def test_dialogue_reports_preserve_true_and_false_separately_by_participant(self):
        dialogues, csv_rows = self._export_room_reports([
            self._report_event("interviewer", True),
            self._report_event("interviewee", False),
        ])
        self.assertIs(dialogues[0]["interviewer_report_inappropriate"], True)
        self.assertIs(dialogues[0]["interviewee_report_inappropriate"], False)
        self.assertEqual(csv_rows[0]["interviewer_report_inappropriate"], "True")
        self.assertEqual(csv_rows[0]["interviewee_report_inappropriate"], "False")

    def test_dialogue_reports_use_pairing_identity_not_event_role_label(self):
        dialogues, csv_rows = self._export_room_reports([
            self._report_event("interviewer", False, event_data={"report_inappropriate": False, "role": "interviewee"}),
            self._report_event("interviewee", True, event_data={"report_inappropriate": True, "role": "interviewer"}),
        ])
        self.assertIs(dialogues[0]["interviewer_report_inappropriate"], False)
        self.assertIs(dialogues[0]["interviewee_report_inappropriate"], True)
        self.assertEqual(csv_rows[0]["interviewer_report_inappropriate"], "False")
        self.assertEqual(csv_rows[0]["interviewee_report_inappropriate"], "True")

    def test_dialogue_reports_do_not_leak_into_another_dialogue(self):
        second_start = next(event for event in self.events if event["event_type"] == "dialogue_started")
        dialogues, csv_rows = self._export_room_reports([
            {**second_start, "event_id": "claim-2", "dialogue_number": 2},
            self._report_event("interviewer", True),
            self._report_event("interviewee", False, dialogue_number=2),
        ])
        by_number = {dialogue["dialogue_number"]: dialogue for dialogue in dialogues}
        csv_by_number = {int(row["dialogue_number"]): row for row in csv_rows}
        self.assertIs(by_number[1]["interviewer_report_inappropriate"], True)
        self.assertIsNone(by_number[1]["interviewee_report_inappropriate"])
        self.assertIsNone(by_number[2]["interviewer_report_inappropriate"])
        self.assertIs(by_number[2]["interviewee_report_inappropriate"], False)
        self.assertEqual(csv_by_number[1]["interviewee_report_inappropriate"], "")
        self.assertEqual(csv_by_number[2]["interviewer_report_inappropriate"], "")

    def test_unfinished_dialogue_exports_only_explicit_report_and_leaves_other_status_blank(self):
        second_start = next(event for event in self.events if event["event_type"] == "dialogue_started")
        dialogues, csv_rows = self._export_room_reports([
            {**second_start, "event_id": "unfinished-claim", "dialogue_number": 2},
            {**second_start, "event_id": "unreported-claim", "dialogue_number": 3},
            self._report_event("interviewee", True, dialogue_number=2),
        ])
        by_number = {dialogue["dialogue_number"]: dialogue for dialogue in dialogues}
        csv_by_number = {int(row["dialogue_number"]): row for row in csv_rows}
        self.assertIs(by_number[2]["interviewee_report_inappropriate"], True)
        self.assertEqual(csv_by_number[2]["interviewee_report_inappropriate"], "True")
        for number, role in ((2, "interviewer"), (3, "interviewer"), (3, "interviewee")):
            with self.subTest(dialogue_number=number, role=role):
                self.assertIsNone(by_number[number][f"{role}_report_inappropriate"])
                self.assertEqual(csv_by_number[number][f"{role}_report_inappropriate"], "")

    def test_reports_require_matching_room_dialogue_participant_and_boolean_value(self):
        invalid_events = [
            self._report_event("interviewer", True, room_id="different-room"),
            self._report_event("interviewer", True, room_code="ROOM02"),
            self._report_event("interviewer", True, participant_id="outsider"),
            self._report_event("interviewer", True, participant_id=None),
            self._report_event("interviewer", True, dialogue_number=99),
            self._report_event("interviewer", True, dialogue_number=None),
            self._report_event("interviewer", "false"),
            self._report_event("interviewer", 1),
            self._report_event("interviewer", None),
        ]
        for index, event in enumerate(invalid_events):
            event["event_id"] = f"invalid-report-{index}"
        dialogues, csv_rows = self._export_room_reports(invalid_events)
        for role in ("interviewer", "interviewee"):
            with self.subTest(role=role):
                self.assertIsNone(dialogues[0][f"{role}_report_inappropriate"])
                self.assertEqual(csv_rows[0][f"{role}_report_inappropriate"], "")

    def test_report_exports_leave_raw_table_unchanged_and_round_trip_awkward_text(self):
        awkward_text = 'Liverpool, "waterfront"\nCafé — 日本語'
        report = self._report_event("interviewer", True)
        message = next(event for event in self.events if event["event_id"] == "answer-1")
        with self.engine.begin() as connection:
            insert_raw_events(connection, "test", [
                report,
                {**message, "event_id": "awkward-answer", "event_data": {**message["event_data"], "message": awkward_text}},
            ])
        raw_table = Table("raw_test", MetaData(), autoload_with=self.engine)
        columns_before = list(raw_table.columns.keys())
        with self.engine.connect() as connection:
            before = [dict(row) for row in connection.execute(select(raw_table).order_by(raw_table.c.event_id)).mappings()]

        dialogues, csv_rows = self._export_room_reports([])
        self.assertEqual(dialogues[0]["turns"][0]["interviewee_message"], awkward_text)
        self.assertEqual(csv_rows[0]["interviewee_message_1"], awkward_text)
        with tempfile.TemporaryDirectory() as output_directory, server.app.app_context():
            output = Path(output_directory)
            export_run_tables(output, "test", self.engine)
            with (output / "raw_test.csv").open(encoding="utf-8-sig", newline="") as source:
                reader = csv.DictReader(source)
                raw_rows = list(reader)
                self.assertEqual(reader.fieldnames, columns_before)
            raw_json = json.loads((output / "raw_test.json").read_text())
            for rows in (raw_rows, raw_json):
                raw_report = next(row for row in rows if row["event_id"] == report["event_id"])
                data = raw_report["event_data"]
                self.assertEqual(json.loads(data) if isinstance(data, str) else data, report["event_data"])
                raw_message = next(row for row in rows if row["event_id"] == "awkward-answer")
                data = raw_message["event_data"]
                self.assertEqual((json.loads(data) if isinstance(data, str) else data)["message"], awkward_text)

        reflected_after = Table("raw_test", MetaData(), autoload_with=self.engine)
        self.assertEqual(list(reflected_after.columns.keys()), columns_before)
        with self.engine.connect() as connection:
            after = [dict(row) for row in connection.execute(select(raw_table).order_by(raw_table.c.event_id)).mappings()]
        self.assertEqual(after, before)

    def test_question_heat_rating_is_linked_to_its_question_in_room_exports(self):
        with self.engine.begin() as connection:
            insert_raw_events(connection, "test", [{
                "event_id": "question-heat-1",
                "participant_id": "participant-interviewee",
                "room_id": "opaque-room-id",
                "room_code": "ROOM01",
                "event_type": "question_heat_rated",
                "dialogue_number": 1,
                "turn_number": 1,
                "occurred_at": "2026-01-01T10:06:01.000+00:00",
                "event_data": {"target_event_id": "question-1", "heat_rating": 4},
            }])

        output_directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, output_directory)
        with server.app.app_context():
            export_raw_study(output_directory, "test", self.engine)

        room_csv = next(output_directory.glob("rooms_test_*.csv"))
        with room_csv.open(encoding="utf-8-sig", newline="") as source:
            row = next(csv.DictReader(source))
        self.assertEqual(row["question_heat_interviewer_message_1"], "4")

        room_json = json.loads(next(output_directory.glob("room_opaque-room-id_test_*.json")).read_text())
        dialogue = room_json["room"]["dialogues"][0]
        self.assertEqual(dialogue["turns"][0]["question_heat_interviewer_message"], 4)
        question_message = next(
            message for message in room_json["room"]["messages"]
            if message.get("role") == "interviewer" and message.get("turn_number") == 1
        )
        self.assertEqual(question_message["interviewee_heat_rating"], 4)

    def test_cumulative_verification_snapshots_are_not_double_counted(self):
        # A second successful verification stores the full visit history, not only new intervals.
        verification_visits = [
            {
                "started_at": f"2026-01-01T10:00:0{second}.000+00:00",
                "ended_at": f"2026-01-01T10:00:0{second + 1}.000+00:00",
                "duration_seconds": 1.0,
            }
            for second in range(3)
        ]
        with self.engine.begin() as connection:
            insert_raw_events(connection, "test", [{
                "event_id": "verification-retry",
                "participant_id": "participant-interviewer",
                "event_type": "human_verification_completed",
                "occurred_at": "2026-01-01T10:00:03.000+00:00",
                "event_data": {
                    "verified": True,
                    "verification_page_visits": verification_visits,
                },
            }])

        output_directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, output_directory)
        with server.app.app_context():
            export_raw_study(output_directory, "test", self.engine)

        complete_json = json.loads(next(output_directory.glob("complete_test_*.json")).read_text())
        participant = next(
            item for item in complete_json["participants"]
            if item["participant_id"] == "participant-interviewer"
        )
        verification_visits_exported = [
            visit for visit in participant["page_visits"] if visit["page_name"] == "verification"
        ]
        self.assertEqual(len(verification_visits_exported), 3)
        self.assertEqual(
            [visit["entered_at"] for visit in verification_visits_exported],
            [visit["started_at"] for visit in verification_visits],
        )
        self.assertEqual(participant["verification_duration_seconds"], 3.0)

    def test_all_entry_outcomes_and_missing_legacy_values_round_trip_in_both_stores(self):
        events = []
        expected = {}
        for label, outcome, verified in (("pass", "passed", True), ("fail", "failed", False),
                                          ("blank", "not_completed", None), ("provider", "unavailable", None),
                                          ("legacy-pass", None, True), ("legacy-empty", None, None),
                                          ("disabled", None, None)):
            participant_id = f"entry-{label}"
            expected[participant_id] = (outcome, verified, None if label == "disabled" else "2026-01-01T10:00:01+00:00")
            events.append({"event_id": f"entry-start-{label}", "event_type": "study_started",
                           "participant_id": participant_id, "occurred_at": "2026-01-01T10:00:02+00:00", "event_data": {}})
            if label != "disabled":
                data = {} if label == "legacy-empty" else {"verified": verified}
                if outcome is not None:
                    data["outcome"] = outcome
                events.append({"event_id": f"entry-outcome-{label}", "event_type": "human_verification_completed",
                               "participant_id": participant_id, "occurred_at": "2026-01-01T10:00:01+00:00",
                               "event_data": data})
        with self.engine.begin() as connection:
            insert_raw_events(connection, "test", events)
        persist_unfinished_raw_events(self.engine, "test", events)
        for unfinished in (False, True):
            with self.subTest(unfinished=unfinished), tempfile.TemporaryDirectory() as directory, server.app.app_context():
                output = Path(directory)
                export_raw_study(output, "test", self.engine, unfinished=unfinished)
                prefix = "unfinished_" if unfinished else ""
                complete = json.loads(next(output.glob(f"{prefix}complete_test_*.json")).read_text())
                with next(output.glob(f"{prefix}participants_test_*.csv")).open(encoding="utf-8-sig", newline="") as source:
                    reader = csv.DictReader(source)
                    rows = {row["participant_id"]: row for row in reader}
                    for field in ("entry_verification_outcome", "entry_verified", "entry_verification_at"):
                        self.assertEqual(reader.fieldnames.count(field), 1)
                participants = {item["participant_id"]: item for item in complete["participants"]}
                for participant_id, values in expected.items():
                    for field, value in zip(("entry_verification_outcome", "entry_verified", "entry_verification_at"), values):
                        self.assertEqual(participants[participant_id][field], value)
                        if field == "entry_verified":
                            self.assertIs(participants[participant_id][field], value)
                        self.assertEqual(rows[participant_id][field], "" if value is None else str(value))

    def test_raw_export_rejects_uninitialized_run_and_public_static_path(self):
        with server.app.app_context():
            with tempfile.TemporaryDirectory() as output_directory:
                with self.assertRaises(Exception):
                    export_raw_study(Path(output_directory), "missing", self.engine)
            with self.assertRaises(Exception):
                export_raw_study(Path(server.app.static_folder), "test", self.engine)

    def test_run_table_export_writes_private_csv_and_json(self):
        output_directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, output_directory)
        with server.app.app_context():
            counts = export_run_tables(output_directory, "test", self.engine)

        self.assertEqual(counts["metadata_records"], 1)
        self.assertGreater(counts["raw_events"], 0)
        raw_csv = output_directory / "raw_test.csv"
        raw_json = output_directory / "raw_test.json"
        metadata_csv = output_directory / "metadata_test.csv"
        metadata_json = output_directory / "metadata_test.json"
        for path in (raw_csv, raw_json, metadata_csv, metadata_json):
            self.assertTrue(path.is_file())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

        with raw_csv.open(encoding="utf-8-sig", newline="") as source:
            raw_rows = list(csv.DictReader(source))
        self.assertEqual(len(raw_rows), counts["raw_events"])
        self.assertIsInstance(json.loads(raw_rows[0]["event_data"]), dict)

        raw_records = json.loads(raw_json.read_text(encoding="utf-8"))
        self.assertEqual(len(raw_records), counts["raw_events"])
        self.assertIsInstance(raw_records[0]["event_data"], dict)

        with metadata_csv.open(encoding="utf-8-sig", newline="") as source:
            metadata_row = next(csv.DictReader(source))
        self.assertEqual(metadata_row["study_run_id"], "test")
        self.assertIsInstance(json.loads(metadata_row["configuration"]), dict)
        metadata_records = json.loads(metadata_json.read_text(encoding="utf-8"))
        self.assertEqual(len(metadata_records), 1)
        self.assertIsInstance(metadata_records[0]["configuration"], dict)

    def test_export_study_cli_uses_raw_test(self):
        # Exercise the registered production command against the app's selected SQLite engine.
        with patch.dict(server.app.config, TURNSTILE_ENABLED=False, STUDY_RUN_ID="test"), server.app.app_context():
            engine = db.engine
            with engine.begin() as connection:
                connection.exec_driver_sql("DROP TABLE IF EXISTS raw_test")
                connection.exec_driver_sql("DROP TABLE IF EXISTS metadata_test")
                connection.exec_driver_sql("DROP TABLE IF EXISTS unfinished_test")
            initialize_study_run(engine, "test", {"human_verification_required": True}, "dialogue_v2")
            with engine.begin() as connection:
                insert_raw_events(connection, "test", [{
                    "event_id": "cli-start-event",
                    "participant_id": "cli-participant",
                    "event_type": "study_started",
                    "occurred_at": "2026-01-01T10:00:00.000+00:00",
                    "event_data": {},
                }])

        output_directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, output_directory)
        result = server.app.test_cli_runner().invoke(args=[
            "export-study", "--output", str(output_directory), "--run-id", "test",
        ])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("from raw events", result.output)
        participant_csv = next(output_directory.glob("participants_test_*.csv"))
        with participant_csv.open(encoding="utf-8-sig", newline="") as source:
            rows = list(csv.DictReader(source))
        self.assertEqual(rows[0]["participant_id"], "cli-participant")

        table_output_directory = output_directory / "raw-tables"
        table_result = server.app.test_cli_runner().invoke(args=[
            "export-study-tables", "--output", str(table_output_directory), "--run-id", "test",
        ])
        self.assertEqual(table_result.exit_code, 0, table_result.output)
        self.assertTrue((table_output_directory / "raw_test.csv").is_file())
        self.assertTrue((table_output_directory / "raw_test.json").is_file())
        self.assertTrue((table_output_directory / "metadata_test.csv").is_file())
        self.assertTrue((table_output_directory / "metadata_test.json").is_file())

        # Drop dynamic test-run tables so this CLI integration does not leak state across suites.
        with server.app.app_context(), db.engine.begin() as connection:
            connection.exec_driver_sql("DROP TABLE IF EXISTS raw_test")
            connection.exec_driver_sql("DROP TABLE IF EXISTS metadata_test")
            connection.exec_driver_sql("DROP TABLE IF EXISTS unfinished_test")

    def unfinished_events(self):
        # Preserve a partial dialogue and the full pair's preceding lifecycle, not finished feedback.
        excluded = {"feedback_submitted", "study_completed", "dialogue_completed", "judgement_submitted", "dialogue_continued"}
        events = [event for event in self.events if event["event_type"] not in excluded]
        for role, status in (("interviewer", "left"), ("interviewee", "partner_left")):
            events.append({
                "event_id": f"terminated-{role}", "event_type": "study_terminated",
                "participant_id": f"participant-{role}", "room_id": "opaque-room-id", "room_code": "ROOM01",
                "dialogue_number": 1, "turn_number": 2, "occurred_at": "2026-01-01T10:07:00.000+00:00",
                "event_data": {"departure_status": status, "reason": "confirmation_timeout",
                               "departed_participant_id": "participant-interviewer", "role": role},
            })
        persist_unfinished_raw_events(self.engine, "test", events)
        return events

    def test_unfinished_derived_exports_use_distinct_prefixes_and_explicit_departure_outcomes(self):
        self.unfinished_events()
        started = next(event for event in self.events if event["event_type"] == "dialogue_started")
        persist_unfinished_raw_events(self.engine, "test", [{**started, "event_id": "second-start", "dialogue_number": 2}])
        with tempfile.TemporaryDirectory() as directory, server.app.app_context():
            output = Path(directory)
            normal_counts = export_raw_study(output, "test", self.engine)
            normal_files = {path.name: path.read_bytes() for path in output.iterdir()}
            counts = export_raw_study(output, "test", self.engine, unfinished=True)
            self.assertEqual(normal_counts, {"participants": 2, "rooms": 1, "dialogues": 1})
            self.assertEqual(counts, {"participants": 2, "rooms": 1, "dialogues": 2})
            self.assertEqual({name: (output / name).read_bytes() for name in normal_files}, normal_files)
            unfinished_files = [path for path in output.iterdir() if path.name not in normal_files]
            self.assertTrue(unfinished_files)
            self.assertTrue(all(path.name.startswith("unfinished_") for path in unfinished_files))
            self.assertTrue(all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in unfinished_files))
            with next(output.glob("unfinished_participants_test_*.csv")).open(encoding="utf-8-sig", newline="") as source:
                participants = list(csv.DictReader(source))
            by_role = {row["role"]: row for row in participants}
            self.assertEqual(by_role["interviewer"]["departure_status"], "left")
            self.assertEqual(by_role["interviewee"]["departure_status"], "partner_left")
            for row in participants:
                self.assertEqual(row["termination_reason"], "confirmation_timeout")
                self.assertEqual(row["departed_participant_id"], "participant-interviewer")
                self.assertEqual(row["study_completed_at"], "")
            complete = json.loads(next(output.glob("unfinished_complete_test_*.json")).read_text())
            dialogues = {item["dialogue_number"]: item for item in complete["rooms"][0]["dialogues"]}
            self.assertEqual(len(dialogues[1]["terminations"]), 2)
            self.assertEqual({item["departure_status"] for item in dialogues[1]["terminations"]}, {"left", "partner_left"})
            self.assertEqual(dialogues[2]["terminations"], [])
            self.assertIsNone(dialogues[1]["judgement"])
            for role in ("interviewer", "interviewee"):
                self.assertIsNone(dialogues[1][f"{role}_report_inappropriate"])

    def test_roomless_screenout_exports_answers_counts_utc_and_verification_id_without_fabricated_completion(self):
        answers = {
            city_id: {"visited": "yes" if index < 4 else "no", "familiarity": index % 7 + 1}
            for index, (city_id, _, _) in enumerate(CANDIDATE_CITIES)
        }
        events = []
        for label, prolific_id in (("captured", "synthetic-prolific-screenout"), ("absent", None)):
            participant_id = f"screenout-{label}"
            for event in self.events:
                if event["participant_id"] != "participant-interviewer" or event["event_type"] not in {
                    "human_verification_completed", "study_started", "consent_decided",
                }:
                    continue
                data = dict(event["event_data"])
                if event["event_type"] == "human_verification_completed":
                    data["prolific_id"] = prolific_id
                    data.update(outcome="failed", verified=False)
                events.append({**event, "event_id": f"{label}-{event['event_id']}",
                               "participant_id": participant_id, "event_data": data})
            events.append({
                "event_id": f"screenout-{label}", "event_type": "screened_out",
                "participant_id": participant_id,
                # SQLite reads this UTC timestamp back without timezone information.
                "occurred_at": "2026-01-01T10:02:00+00:00",
                "event_data": {
                    "reason": "travel_eligibility", "screening_version": server.SCREENING_VERSION,
                    "eligible": False, "visited_city_count": 4, "not_visited_city_count": 16,
                    "answers": answers,
                },
            })
        persist_unfinished_raw_events(self.engine, "test", events)
        unfinished = Table("unfinished_test", MetaData(), autoload_with=self.engine)
        with self.engine.connect() as connection:
            before = list(connection.execute(select(unfinished).order_by(unfinished.c.event_id)).mappings())
        with tempfile.TemporaryDirectory() as directory, server.app.app_context():
            output = Path(directory)
            self.assertEqual(export_raw_study(output, "test", self.engine, unfinished=True),
                             {"participants": 2, "rooms": 0, "dialogues": 0})
            complete = json.loads(next(output.glob("unfinished_complete_test_*.json")).read_text())
            self.assertEqual(complete["rooms"], [])
            self.assertEqual(list(output.glob("unfinished_room_*")), [])
            with next(output.glob("unfinished_participants_test_*.csv")).open(encoding="utf-8-sig", newline="") as source:
                reader = csv.DictReader(source)
                csv_rows = {row["participant_id"]: row for row in reader}
                for field in ("screened_out", "screened_out_at", "screenout_reason",
                              "screening_visited_city_count", "screening_not_visited_city_count"):
                    self.assertEqual(reader.fieldnames.count(field), 1)
            with next(output.glob("unfinished_rooms_test_*.csv")).open(encoding="utf-8-sig", newline="") as source:
                self.assertEqual(list(csv.DictReader(source)), [])
            for participant in complete["participants"]:
                row = csv_rows[participant["participant_id"]]
                captured = participant["participant_id"] == "screenout-captured"
                self.assertEqual(participant["prolific_id"], "synthetic-prolific-screenout" if captured else None)
                self.assertEqual(row["prolific_id"], "synthetic-prolific-screenout" if captured else "")
                self.assertEqual(participant["entry_verification_outcome"], "failed")
                self.assertIs(participant["entry_verified"], False)
                self.assertEqual(participant["entry_verification_at"], "2026-01-01T10:00:01+00:00")
                self.assertEqual(row["entry_verification_outcome"], "failed")
                self.assertEqual(row["entry_verified"], "False")
                self.assertEqual(row["entry_verification_at"], participant["entry_verification_at"])
                self.assertIs(participant["screened_out"], True)
                self.assertEqual(row["screened_out"], "True")
                self.assertEqual(participant["screened_out_at"], "2026-01-01T10:02:00+00:00")
                self.assertEqual(row["screened_out_at"], participant["screened_out_at"])
                self.assertEqual(participant["screenout_reason"], "travel_eligibility")
                self.assertEqual(row["screenout_reason"], "travel_eligibility")
                self.assertEqual(participant["screening_visited_city_count"], 4)
                self.assertEqual(participant["screening_not_visited_city_count"], 16)
                self.assertEqual(row["screening_visited_city_count"], "4")
                self.assertEqual(row["screening_not_visited_city_count"], "16")
                self.assertEqual(set(participant["screening"]), {"version", "submitted_at", "answers"})
                self.assertEqual(participant["screening"]["version"], server.SCREENING_VERSION)
                reconstructed = {answer["city_id"]: {key: answer[key] for key in ("visited", "familiarity")}
                                 for answer in participant["screening"]["answers"]}
                self.assertEqual(reconstructed, answers)
                for city_id, answer in answers.items():
                    self.assertEqual(participant[f"screening_{city_id}_visited"], answer["visited"])
                    self.assertEqual(participant[f"screening_{city_id}_familiarity"], answer["familiarity"])
                    self.assertEqual(row[f"screening_{city_id}_visited"], answer["visited"])
                    self.assertEqual(row[f"screening_{city_id}_familiarity"], str(answer["familiarity"]))
                for field in ("room_id", "room_code", "role", "condition", "departure_status",
                              "termination_reason", "departed_participant_id", "study_completed_at"):
                    self.assertIsNone(participant[field])
                    self.assertEqual(row[field], "")
                self.assertNotIn("claim_order", participant)
            export_run_tables(output, "test", self.engine, unfinished=True)
            raw = json.loads((output / "unfinished_test.json").read_text())
            self.assertFalse(any(event["event_type"] in {"screening_completed", "room_paired", "study_completed", "study_terminated"}
                                 for event in raw))
            metadata = json.loads((output / "metadata_test.json").read_text())[0]
            self.assertEqual(metadata["protocol_version"], "dialogue_v2")
            self.assertEqual(metadata["schema_version"], 1)
        with self.engine.connect() as connection:
            self.assertEqual(list(connection.execute(select(unfinished).order_by(unfinished.c.event_id)).mappings()), before)

    def test_unfinished_timeout_participants_keep_screenout_fields_nullable(self):
        self.unfinished_events()
        with tempfile.TemporaryDirectory() as directory, server.app.app_context():
            output = Path(directory)
            export_raw_study(output, "test", self.engine, unfinished=True)
            complete = json.loads(next(output.glob("unfinished_complete_test_*.json")).read_text())
            with next(output.glob("unfinished_participants_test_*.csv")).open(encoding="utf-8-sig", newline="") as source:
                rows = {row["participant_id"]: row for row in csv.DictReader(source)}
            for participant in complete["participants"]:
                self.assertIn(participant["departure_status"], {"left", "partner_left"})
                for field in ("screened_out", "screened_out_at", "screenout_reason",
                              "screening_visited_city_count", "screening_not_visited_city_count"):
                    self.assertIsNone(participant[field])
                    self.assertEqual(rows[participant["participant_id"]][field], "")

    def test_unfinished_table_exports_keep_metadata_identical_and_do_not_mix_stores(self):
        events = self.unfinished_events()
        with tempfile.TemporaryDirectory() as directory, server.app.app_context():
            normal = Path(directory) / "normal"
            unfinished = Path(directory) / "unfinished"
            export_run_tables(normal, "test", self.engine)
            counts = export_run_tables(unfinished, "test", self.engine, unfinished=True)
            self.assertEqual(counts, {"raw_events": len(events), "metadata_records": 1})
            self.assertEqual({path.name for path in unfinished.iterdir()}, {
                "unfinished_test.csv", "unfinished_test.json", "metadata_test.csv", "metadata_test.json",
            })
            for suffix in ("csv", "json"):
                self.assertEqual((normal / f"metadata_test.{suffix}").read_bytes(), (unfinished / f"metadata_test.{suffix}").read_bytes())
            records = json.loads((unfinished / "unfinished_test.json").read_text())
            self.assertEqual({row["event_id"] for row in records}, {event["event_id"] for event in events})
            self.assertFalse(any(row["event_type"] == "study_completed" for row in records))
            normal_records = json.loads((normal / "raw_test.json").read_text())
            self.assertFalse(any(row["event_type"] == "study_terminated" for row in normal_records))
            self.assertTrue(all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in unfinished.iterdir()))
            for exporter in (export_run_tables, export_raw_study):
                with self.subTest(exporter=exporter.__name__), self.assertRaises(Exception):
                    exporter(Path(server.app.static_folder), "test", self.engine, unfinished=True)

    def test_unfinished_cli_switch_selects_sibling_for_both_export_commands(self):
        self.unfinished_events()
        with tempfile.TemporaryDirectory() as directory, server.app.app_context(), patch.dict(db.engines, {None: self.engine}):
            runner = server.app.test_cli_runner()
            for command in ("export-study", "export-study-tables"):
                with self.subTest(command=command):
                    output = Path(directory) / command
                    result = runner.invoke(args=[command, "--run-id", "test", "--output", str(output), "--unfinished"])
                    self.assertEqual(result.exit_code, 0, result.output)
                    self.assertIn("unfinished", result.output)
                    self.assertFalse((output / "raw_test.json").exists())
                    if command == "export-study":
                        self.assertTrue(list(output.glob("unfinished_participants_test_*.csv")))
                    else:
                        self.assertTrue((output / "unfinished_test.json").is_file())
                        self.assertTrue((output / "metadata_test.json").is_file())

    def phase_event(self, identifier, kind, participant_id=None, number=2, **overrides):
        return {
            "event_id": identifier, "event_type": kind, "participant_id": participant_id,
            "room_id": "opaque-room-id", "room_code": "ROOM01", "dialogue_number": number,
            "occurred_at": "2026-01-01T10:12:07+00:00",
            "event_data": {"phase_id": "baseline", "phase_index": 1},
            **overrides,
        }

    def phase_export(self, extra_events, unfinished=False):
        if unfinished:
            persist_unfinished_raw_events(self.engine, "test", self.events + extra_events)
        else:
            with self.engine.begin() as connection:
                insert_raw_events(connection, "test", extra_events)
        output = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, output)
        with server.app.app_context():
            export_raw_study(output, "test", self.engine, unfinished=unfinished)
        prefix = "unfinished_" if unfinished else ""
        with next(output.glob(f"{prefix}rooms_test_*.csv")).open(encoding="utf-8-sig", newline="") as source:
            reader = csv.DictReader(source)
            rows, headers = list(reader), reader.fieldnames
        with next(output.glob(f"{prefix}participants_test_*.csv")).open(encoding="utf-8-sig", newline="") as source:
            participants = {row["participant_id"]: row for row in csv.DictReader(source)}
        complete = json.loads(next(output.glob(f"{prefix}complete_test_*.json")).read_text())
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o700)
        self.assertTrue(all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in output.iterdir()))
        if unfinished:
            self.assertTrue(all(path.name.startswith(prefix) for path in output.iterdir()))
        return rows, headers, participants, complete

    def phase_fixture(self):
        facts = {"phase_id": "baseline", "phase_index": 1, "feedback_enabled": False}
        return [
            self.phase_event("phase-start", "phase_started", number=1, event_data=facts),
            self.phase_event("phase-end", "phase_completed", event_data=facts),
            self.phase_event("phased-claim", "dialogue_started", event_data={
                **facts, "questions_per_dialogue": 2, "claim": "A synthetic claim about Bristol.",
                "ground_truth": False, "city_id": "bristol",
            }),
            self.phase_event("phase-ready", "phase_ready", "participant-interviewer", number=1,
                             started_at="2026-01-01T10:12:00+00:00", ended_at="2026-01-01T10:12:03+00:00",
                             duration_seconds=3.0, event_data={"phase_id": "baseline", "phase_index": 1, "role": "interviewer"}),
            self.phase_event("check-interviewer", "attention_check_submitted", "participant-interviewer",
                             started_at="2026-01-01T10:12:07+00:00", ended_at="2026-01-01T10:12:07+00:00",
                             duration_seconds=0.0, event_data={
                                 "phase_id": "baseline", "phase_index": 1,
                                 # Pairing identity, not this deliberately wrong label, selects the CSV role.
                                 "role": "interviewee", "selected_city_id": "derby",
                                 "correct_city_id": "bristol", "correct": False,
                             }),
            self.phase_event("phase-page", "page_visit", "participant-interviewer",
                             started_at="2026-01-01T10:12:00+00:00", ended_at="2026-01-01T10:12:15+00:00",
                             duration_seconds=15.0, event_data={"page_name": "study-phase"}),
        ]

    def test_phase_exports_preserve_partial_checks_zero_timing_and_identity_in_both_stores(self):
        for unfinished in (False, True):
            with self.subTest(unfinished=unfinished):
                rows, headers, participants, complete = self.phase_export(self.phase_fixture(), unfinished)
                self.assertIn("interviewer_message_2", headers)
                self.assertNotIn("interviewer_message_3", headers)
                legacy, phased = sorted(rows, key=lambda row: int(row["dialogue_number"]))
                self.assertEqual(phased["phase_id"], "baseline")
                self.assertEqual(phased["phase_index"], "1")
                self.assertEqual(phased["feedback_enabled"], "False")
                self.assertEqual(phased["questions_per_dialogue"], "2")
                self.assertEqual(phased["interviewer_attention_check_selected_city_id"], "derby")
                self.assertEqual(phased["interviewer_attention_check_correct_city_id"], "bristol")
                self.assertEqual(phased["interviewer_attention_check_correct"], "False")
                self.assertEqual(phased["interviewer_attention_check_duration_seconds"], "0.0")
                self.assertEqual(phased["interviewer_attention_check_occurred_at"], "2026-01-01T10:12:07")
                for field in ("selected_city_id", "correct_city_id", "correct", "occurred_at", "started_at", "ended_at", "duration_seconds"):
                    self.assertEqual(phased[f"interviewee_attention_check_{field}"], "")
                    self.assertEqual(legacy[f"interviewer_attention_check_{field}"], "")
                interviewer = participants["participant-interviewer"]
                interviewee = participants["participant-interviewee"]
                self.assertEqual(interviewer["study_phase_duration_seconds"], "15.0")
                self.assertEqual(interviewer["phase_announcement_duration_seconds"], "3.0")
                self.assertEqual(interviewer["attention_check_duration_seconds"], "0.0")
                self.assertEqual(interviewee["attention_check_duration_seconds"], "")
                self.assertEqual(json.loads(interviewee["attention_checks"]), [])
                self.assertEqual(len(json.loads(interviewer["attention_checks"])), 1)
                records = {record["participant_id"]: record for record in complete["participants"]}
                self.assertIsNone(records["participant-interviewee"]["attention_check_duration_seconds"])
                self.assertEqual(records["participant-interviewer"]["attention_check_duration_seconds"], 0.0)
                room = complete["rooms"][0]
                self.assertEqual(len(room["phase_events"]), 3)
                self.assertEqual(len(records["participant-interviewer"]["phase_events"]), 3)
                self.assertEqual(len(records["participant-interviewee"]["phase_events"]), 2)
                by_number = {dialogue["dialogue_number"]: dialogue for dialogue in room["dialogues"]}
                self.assertEqual(by_number[1]["attention_checks"], [])
                self.assertEqual(len(by_number[2]["attention_checks"]), 1)
                self.assertIs(by_number[2]["attention_checks"][0]["correct"], False)

    def test_legacy_phase_fields_remain_null_and_absent_timing_is_not_zero(self):
        rows, _, participants, complete = self.phase_export([])
        dialogue = complete["rooms"][0]["dialogues"][0]
        for field in ("phase_id", "phase_index", "feedback_enabled", "questions_per_dialogue"):
            self.assertIsNone(dialogue[field])
            self.assertEqual(rows[0][field], "")
        for participant in complete["participants"]:
            self.assertEqual(participant["phase_events"], [])
            self.assertEqual(participant["attention_checks"], [])
            for field in ("study_phase_duration_seconds", "phase_announcement_duration_seconds", "attention_check_duration_seconds"):
                self.assertIsNone(participant[field])
                self.assertEqual(participants[participant["participant_id"]][field], "")

    def test_partial_final_export_preserves_early_check_before_later_phase_completion(self):
        # A separate current-protocol run contains only events closed at the interviewee's early handoff.
        initialize_study_run(self.engine, "final", {"dialogue_count": 10}, STUDY_PROTOCOL_VERSION)
        facts = {"phase_id": "final", "phase_index": 3, "feedback_enabled": False}
        early = [event for event in self.events if event["event_type"] in {"room_paired", "study_started"}]
        early += [
            self.phase_event("final-start", "phase_started", number=9, event_data=facts,
                             occurred_at="2026-01-01T10:11:00+00:00"),
            self.phase_event("final-claim", "dialogue_started", "participant-interviewee", number=10,
                             started_at="2026-01-01T10:12:00+00:00", occurred_at=None,
                             event_data={**facts, "questions_per_dialogue": 1, "city_id": "bristol",
                                         "claim": "I visited Bristol.", "ground_truth": False}),
            self.phase_event("early-check", "attention_check_submitted", "participant-interviewee", number=10,
                             occurred_at="2026-01-01T10:12:10+00:00", started_at="2026-01-01T10:12:07+00:00",
                             ended_at="2026-01-01T10:12:10+00:00", duration_seconds=3.0,
                             event_data={"phase_id": "final", "phase_index": 3, "role": "interviewee",
                                         "selected_city_id": "derby", "correct_city_id": "bristol", "correct": False}),
            self.phase_event("early-feedback", "feedback_submitted", "participant-interviewee", number=10,
                             occurred_at="2026-01-01T10:12:20+00:00", event_data={"strategy": "Recall locations"}),
        ]
        late = [
            self.phase_event("late-phase-end", "phase_completed", number=10, event_data=facts,
                             occurred_at="2026-01-01T10:13:00+00:00"),
            self.phase_event("late-check", "attention_check_submitted", "participant-interviewer", number=10,
                             occurred_at="2026-01-01T10:13:05+00:00", started_at="2026-01-01T10:13:00+00:00",
                             ended_at="2026-01-01T10:13:05+00:00", duration_seconds=5.0,
                             event_data={"phase_id": "final", "phase_index": 3, "role": "interviewer",
                                         "selected_city_id": "bristol", "correct_city_id": "bristol", "correct": True}),
        ]
        for label, added in (("partial", early), ("later", late)):
            with self.subTest(snapshot=label), self.engine.begin() as connection:
                insert_raw_events(connection, "final", added)
            with tempfile.TemporaryDirectory() as directory, server.app.app_context():
                output = Path(directory)
                export_raw_study(output, "final", self.engine)
                export_run_tables(output, "final", self.engine)
                complete = json.loads(next(output.glob("complete_final_*.json")).read_text())
                room = complete["rooms"][0]
                dialogue = room["dialogues"][0]
                self.assertEqual(dialogue["dialogue_number"], 10)
                self.assertEqual(dialogue["phase_id"], "final")
                self.assertIsNone(dialogue["judgement"])
                self.assertEqual(dialogue["attention_checks"][0]["selected_city_id"], "derby")
                self.assertIs(dialogue["attention_checks"][0]["correct"], False)
                self.assertEqual(len(dialogue["attention_checks"]), 1 if label == "partial" else 2)
                participants = {item["participant_id"]: item for item in complete["participants"]}
                self.assertEqual(participants["participant-interviewee"]["attention_check_duration_seconds"], 3.0)
                self.assertEqual(participants["participant-interviewee"]["strategy"], "Recall locations")
                with next(output.glob("rooms_final_*.csv")).open(encoding="utf-8-sig", newline="") as source:
                    row = next(csv.DictReader(source))
                self.assertEqual(row["interviewee_attention_check_selected_city_id"], "derby")
                self.assertEqual(row["interviewee_attention_check_duration_seconds"], "3.0")
                raw = json.loads((output / "raw_final.json").read_text())
                identifiers = [event["event_id"] for event in raw]
                self.assertEqual(len(set(identifiers)), len(identifiers))
                if label == "partial":
                    self.assertFalse(any(event["event_type"] == "phase_completed" for event in raw))
                    self.assertEqual(row["interviewer_attention_check_selected_city_id"], "")
                    self.assertEqual(participants["participant-interviewer"]["attention_checks"], [])
                    self.assertIsNone(participants["participant-interviewer"]["attention_check_duration_seconds"])
                else:
                    self.assertLess(identifiers.index("early-check"), identifiers.index("late-phase-end"))
                    self.assertEqual(row["interviewer_attention_check_selected_city_id"], "bristol")
                    self.assertEqual(participants["participant-interviewer"]["attention_check_duration_seconds"], 5.0)
                metadata = json.loads((output / "metadata_final.json").read_text())[0]
                self.assertEqual(metadata["protocol_version"], "dialogue_v9")
                self.assertEqual(metadata["schema_version"], 1)

    def test_dynamic_question_columns_keep_observed_turns_and_use_recorded_not_runtime_n(self):
        events = self.phase_fixture()
        for number in (3, 12):
            events.append(self.phase_event(f"observed-{number}", "message_sent", "participant-interviewer",
                                           turn_number=number, event_data={
                                               "role": "interviewer", "message": f"Observed question {number}?",
                                           }))
        with patch.dict(server.STUDY_CONFIGURATION, questions_per_dialogue=1):
            rows, headers, _, complete = self.phase_export(events)
        self.assertIn("interviewer_message_12", headers)
        self.assertIn("interviewee_message_12", headers)
        self.assertNotIn("interviewer_message_13", headers)
        row = next(row for row in rows if row["dialogue_number"] == "2")
        self.assertEqual(row["questions_per_dialogue"], "2")
        self.assertEqual(row["interviewer_message_12"], "Observed question 12?")
        self.assertEqual(row["interviewer_message_3"], "Observed question 3?")
        self.assertEqual(row["interviewer_message_2"], "")
        dialogue = next(dialogue for dialogue in complete["rooms"][0]["dialogues"] if dialogue["dialogue_number"] == 2)
        self.assertEqual(len(dialogue["turns"]), 2)

    def test_legacy_empty_dialogue_keeps_ten_question_columns(self):
        rows, headers, _, _ = self.phase_export([
            self.phase_event("legacy-empty", "dialogue_started", event_data={"claim": "Legacy claim", "ground_truth": True}),
        ])
        self.assertIn("interviewer_message_10", headers)
        self.assertNotIn("interviewer_message_11", headers)
        self.assertEqual(next(row for row in rows if row["dialogue_number"] == "2")["interviewer_message_10"], "")


if __name__ == "__main__":
    unittest.main()
