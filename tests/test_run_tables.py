import json
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import click
from sqlalchemy import create_engine, inspect, select, text

from app.run_tables import (
    STUDY_PROTOCOL_VERSION, _run_tables, _table_names, _unfinished_table,
    load_study_configuration, initialize_study_run, persist_raw_events,
    persist_unfinished_raw_events,
)
from city_candidates import CANDIDATE_CITIES, CANDIDATE_CITIES_SOURCE
import server


class RunTableInitializationTests(unittest.TestCase):
    def setUp(self):
        # Use a private in-memory database so run-specific test tables cannot leak between tests.
        self.engine = create_engine("sqlite:///:memory:")
        self.configuration = {
            "dialogue_count": 10,
            "questions_per_dialogue": 10,
            "human_verification_required": True,
            "target_n_pairs": 50,
            "target_n_overall": 100,
            "target_n_rooms": 50,
        }

    def tearDown(self):
        # Close the in-memory database after each isolated schema test.
        self.engine.dispose()

    def test_initialization_creates_three_tables_with_matching_event_schema_and_run_default(self):
        created = initialize_study_run(
            self.engine,
            "test",
            self.configuration,
            "dialogue_v1",
            "abc1234",
        )

        self.assertTrue(created)
        inspector = inspect(self.engine)
        self.assertIn("raw_test", inspector.get_table_names())
        self.assertIn("metadata_test", inspector.get_table_names())
        self.assertEqual(set(inspector.get_table_names()), {"raw_test", "metadata_test", "unfinished_test"})
        def schema(name):
            return [{**column, "type": str(column["type"])} for column in inspector.get_columns(name)]
        self.assertEqual(schema("unfinished_test"), schema("raw_test"))
        self.assertEqual(_table_names("test"), ("raw_test", "metadata_test"))
        self.assertEqual(len(_run_tables("test")), 3)
        self.assertEqual(
            {column["name"] for column in inspector.get_columns("raw_test")},
            {
                "event_id", "study_run_id", "participant_id", "room_id", "room_code",
                "event_type", "dialogue_number", "turn_number", "occurred_at", "started_at",
                "ended_at", "duration_seconds", "event_data",
            },
        )

        # The table default supplies run identity; the application does not send it with each event.
        with self.engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO raw_test (event_id, event_type, event_data) "
                "VALUES ('event-1', 'message_sent', '{\"message\": \"Hello\"}')"
            ))
            row = connection.execute(text(
                "SELECT study_run_id, event_data FROM raw_test WHERE event_id = 'event-1'"
            )).one()
        self.assertEqual(row.study_run_id, "test")
        self.assertEqual(row.event_data, '{"message": "Hello"}')

    def test_repeated_initialization_preserves_original_snapshot(self):
        self.assertTrue(initialize_study_run(
            self.engine, "pilot_2", self.configuration, "dialogue_v1", "first-revision",
        ))
        self.assertFalse(initialize_study_run(
            self.engine, "pilot_2", self.configuration, "dialogue_v1", "later-revision",
        ))

        with self.engine.connect() as connection:
            metadata = connection.execute(text(
                "SELECT application_revision FROM metadata_pilot_2 WHERE study_run_id = 'pilot_2'"
            )).scalar_one()
        self.assertEqual(metadata, "first-revision")

    def test_initialization_refuses_changed_metadata_and_invalid_identifiers(self):
        initialize_study_run(self.engine, "test", self.configuration, "dialogue_v1")
        changed_configuration = {**self.configuration, "dialogue_count": 12}

        with self.assertRaisesRegex(ValueError, "different immutable metadata"):
            initialize_study_run(self.engine, "test", changed_configuration, "dialogue_v1")
        with self.assertRaisesRegex(ValueError, "Run ID"):
            initialize_study_run(self.engine, "test;drop_tables", self.configuration, "dialogue_v1")

    def test_explicit_replacement_recreates_all_three_tables(self):
        initialize_study_run(self.engine, "test", self.configuration, "dialogue_v1", "old-revision")
        with self.engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO raw_test (event_id, event_type, event_data) "
                "VALUES ('old-event', 'message_sent', '{\"message\": \"test\"}')"
            ))
        persist_unfinished_raw_events(self.engine, "test", [{
            "event_id": "old-unfinished", "event_type": "study_terminated", "event_data": {},
        }])

        # A development reset removes all raw events and stores the new run snapshot.
        changed_configuration = {**self.configuration, "dialogue_count": 12}
        replaced = initialize_study_run(
            self.engine,
            "test",
            changed_configuration,
            "dialogue_v2",
            "new-revision",
            replace_existing=True,
        )

        self.assertTrue(replaced)
        with self.engine.connect() as connection:
            raw_event_count = connection.execute(text("SELECT COUNT(*) FROM raw_test")).scalar_one()
            unfinished_event_count = connection.execute(text("SELECT COUNT(*) FROM unfinished_test")).scalar_one()
            saved = connection.execute(text(
                "SELECT protocol_version, application_revision, configuration "
                "FROM metadata_test WHERE study_run_id = 'test'"
            )).one()
        self.assertEqual(raw_event_count, 0)
        self.assertEqual(unfinished_event_count, 0)
        self.assertEqual(saved.protocol_version, "dialogue_v2")
        self.assertEqual(saved.application_revision, "new-revision")
        self.assertEqual(json.loads(saved.configuration), changed_configuration)

    def test_participant_materials_targets_and_city_candidates_are_snapshotted(self):
        loaded = load_study_configuration(Path("config/study_test.json"))

        self.assertEqual(loaded["target_n_pairs"], None)
        self.assertEqual(loaded["target_n_overall"], None)
        self.assertEqual(loaded["target_n_rooms"], None)
        # Metadata retains the exact ordered city source used by screening and exports.
        expected_cities = [
            {"id": city_id, "name": name, "country": country}
            for city_id, name, country in CANDIDATE_CITIES
        ]
        self.assertEqual(loaded["candidate_cities_source"], CANDIDATE_CITIES_SOURCE)
        self.assertEqual(loaded["candidate_cities"], expected_cities)
        materials = loaded["participant_materials"]
        self.assertEqual(set(materials), {"consent", "information_letter", "general_instructions", "debriefing", "unfinished_study_ended", "study_phase", "entry_verification"})
        self.assertEqual(materials["entry_verification"], {
            "source": "app/templates/verify_human.html",
            "text": Path("app/templates/verify_human.html").read_text(encoding="utf-8").strip(),
        })
        self.assertEqual(materials["information_letter"], {
            "source": "app/templates/participant_materials/information_letter.html",
            "text": Path("app/templates/participant_materials/information_letter.html").read_text(encoding="utf-8"),
        })
        self.assertEqual(materials["study_phase"]["text"], Path(materials["study_phase"]["source"]).read_text().strip())
        self.assertEqual(materials["unfinished_study_ended"]["text"], Path(materials["unfinished_study_ended"]["source"]).read_text().strip())
        self.assertEqual(loaded["message_timeouts"], {"message_seconds": 30, "confirmation_seconds": 10, "extension_seconds": 20})
        self.assertIn("By clicking", materials["consent"]["text"])
        self.assertIn("The Deception Game", materials["debriefing"]["text"])

        # Every condition has separate editable sources for both assigned roles.
        conditions = loaded["condition_allocation"]["conditions"]
        self.assertEqual(set(conditions), {"feedback", "control"})
        for condition in conditions.values():
            self.assertEqual(set(condition["role_instructions"]), {"interviewer", "interviewee"})
            for instruction in condition["role_instructions"].values():
                self.assertTrue(instruction["source"].startswith("app/templates/participant_materials/role_instructions/"))
                self.assertTrue(instruction["text"])

        # Persisting the loaded config stores the same candidate snapshot in metadata.
        initialize_study_run(self.engine, "test", loaded, STUDY_PROTOCOL_VERSION)
        _, _, metadata = _run_tables("test")
        with self.engine.connect() as connection:
            saved = connection.execute(select(metadata)).mappings().one()
        saved_configuration = saved["configuration"]
        self.assertEqual(saved["protocol_version"], "dialogue_v9")
        self.assertEqual(saved["schema_version"], 1)
        self.assertEqual(saved_configuration["candidate_cities"], expected_cities)
        self.assertEqual(saved_configuration["condition_allocation"], loaded["condition_allocation"])
        self.assertEqual(saved_configuration["phases"], loaded["phases"])
        self.assertEqual(saved_configuration["attention_check"], loaded["attention_check"])
        self.assertEqual(loaded["attention_check"]["prompt"], "Which city was the last conversation about?")
        self.assertEqual(saved_configuration["participant_materials"]["study_phase"], materials["study_phase"])
        self.assertEqual(saved_configuration["participant_materials"]["information_letter"], materials["information_letter"])
        self.assertEqual(saved_configuration["participant_materials"]["entry_verification"], materials["entry_verification"])
        self.assertEqual([phase["dialogue_count"] for phase in loaded["phases"]], [2, 6, 2])
        self.assertEqual([phase["feedback"] for phase in loaded["phases"]], [
            {"feedback": False, "control": False},
            {"feedback": True, "control": False},
            {"feedback": False, "control": False},
        ])

    def test_sample_targets_must_be_non_negative_or_null(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "study.json"
            config_path.write_text(json.dumps({
                **self.configuration,
                "target_n_pairs": -1,
            }), encoding="utf-8")
            with self.assertRaisesRegex(Exception, "target_n_pairs"):
                load_study_configuration(config_path)

    def test_partial_run_schema_is_not_silently_repaired(self):
        with self.engine.begin() as connection:
            connection.execute(text("CREATE TABLE raw_test (event_id TEXT PRIMARY KEY)"))

        with self.assertRaisesRegex(ValueError, "partial run initialization"):
            initialize_study_run(self.engine, "test", self.configuration, "dialogue_v1")

    def test_cli_requires_human_verification_for_the_study_run_config(self):
        runner = server.app.test_cli_runner()
        with patch.dict(server.app.config, TURNSTILE_ENABLED=False):
            result = runner.invoke(args=[
                "init-study-run",
                "--run-id", "verification_test",
                "--config", "config/study_test.json",
                "--protocol-version", "dialogue_v1",
            ])

        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("requires human verification", result.output)

    def load_configuration(self, value):
        """Keep real material paths while substituting only the synthetic config JSON."""
        path = Path("config/study_test.json")
        original_read = Path.read_text
        def read(source, *args, **kwargs):
            return json.dumps(value) if source == path else original_read(source, *args, **kwargs)
        with patch.object(Path, "read_text", autospec=True, side_effect=read):
            return load_study_configuration(path)

    def test_information_letter_uses_alternate_source_and_preserves_full_snapshot(self):
        value = json.loads(Path("config/study_test.json").read_text())
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "alternate-letter.html"
            exact_text = "\n  <h2>Alternate information letter</h2>\n<p>Full text — café.</p>  \n\n"
            source.write_text(exact_text, encoding="utf-8")
            value["participant_materials"]["information_letter"] = str(source)
            loaded = self.load_configuration(value)

        expected = {"source": str(source), "text": exact_text}
        self.assertEqual(loaded["participant_materials"]["information_letter"], expected)
        # The snapshot remains complete even after its source no longer exists.
        initialize_study_run(self.engine, "test", loaded, STUDY_PROTOCOL_VERSION)
        _, _, metadata = _run_tables("test")
        with self.engine.connect() as connection:
            saved = connection.execute(select(metadata)).mappings().one()
        self.assertEqual(saved["configuration"]["participant_materials"]["information_letter"], expected)

    def test_entry_verification_override_is_snapshotted_and_immutable(self):
        value = json.loads(Path("config/study_test.json").read_text())
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "entry.html"
            source.write_text("\n<p>Alternate entry check — continue regardless.</p>\n", encoding="utf-8")
            value["participant_materials"]["entry_verification"] = str(source)
            loaded = self.load_configuration(value)
        expected = {"source": str(source), "text": "<p>Alternate entry check — continue regardless.</p>"}
        self.assertEqual(loaded["participant_materials"]["entry_verification"], expected)
        initialize_study_run(self.engine, "test", loaded, STUDY_PROTOCOL_VERSION)
        _, _, metadata = _run_tables("test")
        with self.engine.connect() as connection:
            saved = connection.execute(select(metadata)).mappings().one()
        self.assertEqual(saved["configuration"]["participant_materials"]["entry_verification"], expected)
        changed = deepcopy(loaded)
        changed["participant_materials"]["entry_verification"]["text"] += " Changed."
        with self.assertRaisesRegex(ValueError, "different immutable metadata"):
            initialize_study_run(self.engine, "test", changed, STUDY_PROTOCOL_VERSION)

    def test_entry_verification_override_rejects_invalid_paths_and_unreadable_or_empty_sources(self):
        original = json.loads(Path("config/study_test.json").read_text())
        for invalid in (None, True, 42, [], {}, "", " \n\t"):
            with self.subTest(path=invalid):
                value = deepcopy(original)
                value["participant_materials"]["entry_verification"] = invalid
                with self.assertRaisesRegex(click.ClickException, r"participant_materials\.entry_verification must be a file path"):
                    self.load_configuration(value)
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "entry.html"
            value = deepcopy(original)
            value["participant_materials"]["entry_verification"] = str(source)
            with self.assertRaisesRegex(click.ClickException, "Could not read participant material entry_verification"):
                self.load_configuration(value)
            for content in (b"", b" \n\t", b"\xff"):
                with self.subTest(content=content):
                    source.write_bytes(content)
                    with self.assertRaisesRegex(click.ClickException, "entry_verification"):
                        self.load_configuration(value)
            source.write_text("<p>Entry</p>")
            original_read = Path.read_text

            def read(path, *args, **kwargs):
                if path == source:
                    raise PermissionError("Unreadable material")
                return original_read(path, *args, **kwargs)

            with patch.object(Path, "read_text", new=read):
                with self.assertRaisesRegex(click.ClickException, "Could not read participant material entry_verification"):
                    self.load_configuration(value)

    def test_information_letter_path_is_required_and_must_be_a_nonempty_string(self):
        original = json.loads(Path("config/study_test.json").read_text())
        missing = deepcopy(original)
        del missing["participant_materials"]["information_letter"]
        with self.assertRaisesRegex(click.ClickException, r"participant_materials\.information_letter must be a file path"):
            self.load_configuration(missing)
        for invalid in (None, True, 42, [], {}, "", " \n\t"):
            with self.subTest(path=invalid):
                value = deepcopy(original)
                value["participant_materials"]["information_letter"] = invalid
                with self.assertRaisesRegex(click.ClickException, r"participant_materials\.information_letter must be a file path"):
                    self.load_configuration(value)

    def test_information_letter_missing_unreadable_or_undecodable_source_is_rejected(self):
        value = json.loads(Path("config/study_test.json").read_text())
        letter_path = Path(value["participant_materials"]["information_letter"])
        original_read = Path.read_text

        def read(source, *args, **kwargs):
            if source == Path(server.__file__).resolve().parent / letter_path:
                raise read_error
            return original_read(source, *args, **kwargs)

        for read_error in (FileNotFoundError("Missing letter"), PermissionError("Unreadable letter"),
                           UnicodeDecodeError("utf-8", b"\xff", 0, 1, "Invalid letter encoding")):
            with self.subTest(error=type(read_error).__name__), patch.object(Path, "read_text", new=read):
                with self.assertRaisesRegex(click.ClickException, "Could not read participant material information_letter"):
                    self.load_configuration(value)

    def test_information_letter_empty_or_whitespace_only_source_is_rejected(self):
        value = json.loads(Path("config/study_test.json").read_text())
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "empty-letter.html"
            value["participant_materials"]["information_letter"] = str(source)
            for content in ("", " \n\t\n"):
                with self.subTest(content=content):
                    source.write_text(content, encoding="utf-8")
                    with self.assertRaisesRegex(click.ClickException, "Participant material information_letter is empty"):
                        self.load_configuration(value)

    def test_information_letter_text_changes_refuse_to_rewrite_immutable_metadata(self):
        loaded = load_study_configuration(Path("config/study_test.json"))
        initialize_study_run(self.engine, "test", loaded, STUDY_PROTOCOL_VERSION)
        _, _, metadata = _run_tables("test")
        with self.engine.connect() as connection:
            original = connection.execute(select(metadata)).mappings().one()
        for addition in ("<p>Changed information letter.</p>", "\n"):
            with self.subTest(addition=addition):
                changed = deepcopy(loaded)
                changed["participant_materials"]["information_letter"]["text"] += addition
                with self.assertRaisesRegex(ValueError, "different immutable metadata"):
                    initialize_study_run(self.engine, "test", changed, STUDY_PROTOCOL_VERSION)
                with self.engine.connect() as connection:
                    self.assertEqual(connection.execute(select(metadata)).mappings().one(), original)
        self.assertFalse(initialize_study_run(self.engine, "test", loaded, STUDY_PROTOCOL_VERSION))

    def test_timeout_defaults_and_custom_positive_integer_settings_are_snapshotted(self):
        value = json.loads(Path("config/study_test.json").read_text())
        value.pop("message_timeouts", None)
        self.assertEqual(self.load_configuration(value)["message_timeouts"], {
            "message_seconds": 30, "confirmation_seconds": 10, "extension_seconds": 20,
        })
        value["message_timeouts"] = {"message_seconds": 45, "extension_seconds": 25}
        loaded = self.load_configuration(value)
        self.assertEqual(loaded["message_timeouts"], {
            "message_seconds": 45, "confirmation_seconds": 10, "extension_seconds": 25,
        })
        initialize_study_run(self.engine, "test", loaded, "dialogue_v4")
        _, _, metadata = _run_tables("test")
        with self.engine.connect() as connection:
            saved = connection.execute(select(metadata)).mappings().one()
        self.assertEqual(saved["protocol_version"], "dialogue_v4")
        self.assertEqual(saved["configuration"]["message_timeouts"], loaded["message_timeouts"])

    def test_phase_layout_and_question_count_are_configurable_but_total_stays_ten(self):
        value = json.loads(Path("config/study_test.json").read_text())
        value["questions_per_dialogue"] = 3
        value["phases"] = [
            {**deepcopy(value["phases"][1]), "id": "practice", "dialogue_count": 7, "attention_check": False},
            {**deepcopy(value["phases"][0]), "id": "assessment", "dialogue_count": 3},
        ]
        loaded = self.load_configuration(value)
        self.assertEqual(loaded["questions_per_dialogue"], 3)
        self.assertEqual(loaded["phases"], value["phases"])
        initialize_study_run(self.engine, "test", loaded, "dialogue_v5")
        changed = deepcopy(loaded)
        changed["phases"][0]["feedback"]["feedback"] = False
        with self.assertRaisesRegex(ValueError, "immutable metadata"):
            initialize_study_run(self.engine, "test", changed, "dialogue_v5")

    def test_new_phase_configuration_fields_are_required_without_legacy_defaults(self):
        original = json.loads(Path("config/study_test.json").read_text())
        for field in ("dialogue_count", "questions_per_dialogue", "phases", "attention_check"):
            with self.subTest(field=field):
                value = deepcopy(original)
                del value[field]
                with self.assertRaises(click.ClickException):
                    self.load_configuration(value)
        for field in ("id", "dialogue_count", "announcement", "feedback", "attention_check"):
            with self.subTest(phase_field=field):
                value = deepcopy(original)
                del value["phases"][0][field]
                with self.assertRaises(click.ClickException):
                    self.load_configuration(value)
        value = deepcopy(original)
        del value["condition_allocation"]["conditions"]["feedback"]["feedback_enabled"]
        with self.assertRaisesRegex(click.ClickException, "feedback_enabled"):
            self.load_configuration(value)

    def test_configuration_rejects_non_integer_totals_and_question_counts(self):
        original = json.loads(Path("config/study_test.json").read_text())
        for field, invalid_values in (
            ("dialogue_count", (True, 9, 11, 10.0, "10", None)),
            ("questions_per_dialogue", (True, False, 0, -1, 2.0, "2", None)),
        ):
            for value in invalid_values:
                with self.subTest(field=field, value=value), self.assertRaisesRegex(click.ClickException, field):
                    self.load_configuration({**original, field: value})

    def test_phase_validation_rejects_invalid_shapes_maps_ids_and_counts(self):
        original = json.loads(Path("config/study_test.json").read_text())
        invalid = [None, {}, [], [None]]
        for field, values in (
            ("id", ("baseline", "Bad id", "x" * 65, None)),
            ("dialogue_count", (True, 0, -1, 6.0, "6", 5)),
            ("attention_check", (1, "true", None)),
            ("feedback", ({"feedback": True}, {"feedback": True, "control": False, "extra": False},
                          {"feedback": 1, "control": False}, None)),
            ("announcement", ({"feedback": "Text"}, {"feedback": "Text", "control": " "},
                              {"feedback": 3, "control": "Text"}, None)),
        ):
            for value in values:
                phases = deepcopy(original["phases"])
                phases[1][field] = value
                invalid.append(phases)
        for phases in invalid:
            with self.subTest(phases=phases), self.assertRaises(click.ClickException):
                self.load_configuration({**original, "phases": phases})

    def test_attention_distractors_and_condition_feedback_are_strictly_validated(self):
        original = json.loads(Path("config/study_test.json").read_text())
        valid_ids = original["attention_check"]["distractor_city_ids"][:5]
        invalid = [None, [], {}, {"prompt": "", "distractor_city_ids": ["bristol", "derby"]}]
        invalid.extend({"prompt": "City?", "distractor_city_ids": valid_ids[:count]}
                       for count in range(5))
        invalid.extend({"prompt": "City?", "distractor_city_ids": cities} for cities in (
            None, "bristol", [], ["bristol"], ["bristol", "bristol"],
            ["bristol", "unknown"], ["bristol", True], ["bristol", []],
            [*valid_ids, valid_ids[0]],
            [*valid_ids[:-1], "unknown"], [*valid_ids[:-1], True], [*valid_ids[:-1], []],
        ))
        for attention in invalid:
            with self.subTest(attention=attention), self.assertRaisesRegex(click.ClickException, "attention_check"):
                self.load_configuration({**original, "attention_check": attention})
        for enabled in (None, 0, 1, "false", []):
            value = deepcopy(original)
            value["condition_allocation"]["conditions"]["control"]["feedback_enabled"] = enabled
            with self.subTest(enabled=enabled), self.assertRaisesRegex(click.ClickException, "feedback_enabled"):
                self.load_configuration(value)

    def test_attention_pool_accepts_exactly_five_unique_configured_city_ids(self):
        value = json.loads(Path("config/study_test.json").read_text())
        value["attention_check"]["distractor_city_ids"] = value["attention_check"]["distractor_city_ids"][:5]
        loaded = self.load_configuration(value)
        self.assertEqual(len(set(loaded["attention_check"]["distractor_city_ids"])), 5)
        self.assertEqual(loaded["attention_check"], value["attention_check"])

    def test_timeout_configuration_rejects_unknown_shapes_and_non_integer_durations(self):
        value = json.loads(Path("config/study_test.json").read_text())
        invalid = [None, [], True, {"unknown_seconds": 30}]
        invalid.extend({"message_seconds": seconds} for seconds in (True, False, 0, -1, 1.5, 30.0, "30", None, 86401))
        invalid.extend({key: 0} for key in ("confirmation_seconds", "extension_seconds"))
        for timeouts in invalid:
            with self.subTest(timeouts=timeouts), self.assertRaisesRegex(Exception, "message_timeouts"):
                self.load_configuration({**value, "message_timeouts": timeouts})

    def test_existing_two_table_run_is_refused_without_modifying_data(self):
        initialize_study_run(self.engine, "test", self.configuration, "dialogue_v3", "original")
        persist_raw_events(self.engine, "test", [{
            "event_id": "legacy-event", "event_type": "study_started", "event_data": {},
        }])
        _unfinished_table("test").drop(self.engine)
        _, raw, metadata = _run_tables("test")
        with self.engine.connect() as connection:
            before = (list(connection.execute(select(raw)).mappings()),
                      list(connection.execute(select(metadata)).mappings()))
        with self.assertRaisesRegex(ValueError, "use a new run ID"):
            initialize_study_run(self.engine, "test", self.configuration, "dialogue_v3", "later")
        self.assertNotIn("unfinished_test", inspect(self.engine).get_table_names())
        with self.engine.connect() as connection:
            self.assertEqual(list(connection.execute(select(raw)).mappings()), before[0])
            self.assertEqual(list(connection.execute(select(metadata)).mappings()), before[1])

    def test_unfinished_retries_are_insert_only_but_normal_intervals_still_close(self):
        initialize_study_run(self.engine, "test", self.configuration, "dialogue_v4")
        event = {"event_id": "page", "event_type": "page_visit", "event_data": {"page_name": "dialogue"},
                 "started_at": "2026-12-01T10:00:00+00:00"}
        closed = {**event, "ended_at": "2026-12-01T10:00:01+00:00", "duration_seconds": 1.0,
                  "event_data": {"page_name": "forged-rewrite"}}
        self.assertEqual(persist_unfinished_raw_events(self.engine, "test", [event]), 1)
        self.assertEqual(persist_unfinished_raw_events(self.engine, "test", [closed]), 0)
        self.assertEqual(persist_raw_events(self.engine, "test", [event]), 1)
        self.assertEqual(persist_raw_events(self.engine, "test", [closed]), 0)
        _, raw, _ = _run_tables("test")
        with self.engine.connect() as connection:
            unfinished = connection.execute(select(_unfinished_table("test"))).mappings().one()
            normal = connection.execute(select(raw)).mappings().one()
        self.assertIsNone(unfinished["ended_at"])
        self.assertIsNone(unfinished["duration_seconds"])
        self.assertEqual(unfinished["event_data"], event["event_data"])
        self.assertIsNotNone(normal["ended_at"])
        self.assertEqual(normal["duration_seconds"], 1.0)

    def test_initialization_cli_reports_all_three_tables(self):
        with server.app.app_context(), patch.dict(server.db.engines, {None: self.engine}), patch.dict(server.app.config, TURNSTILE_ENABLED=True):
            result = server.app.test_cli_runner().invoke(args=[
                "init-study-run", "--run-id", "test", "--config", "config/study_test.json",
            ])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("raw_test, metadata_test and unfinished_test", result.output)
        _, _, metadata = _run_tables("test")
        with self.engine.connect() as connection:
            saved = connection.execute(select(metadata)).mappings().one()
        self.assertEqual(saved["protocol_version"], "dialogue_v9")
        self.assertEqual(saved["schema_version"], 1)


if __name__ == "__main__":
    unittest.main()
