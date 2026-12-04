"""Create and describe run-specific raw-event and metadata tables."""

from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Any

import click
from flask import Flask, current_app
from sqlalchemy import (
    Column,
    DateTime,
    Float,
    Integer,
    JSON,
    MetaData,
    String,
    Table,
    inspect,
    select,
    text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.engine import Connection

from city_candidates import CANDIDATE_CITIES, CANDIDATE_CITIES_SOURCE


RUN_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
RAW_TABLE_SCHEMA_VERSION = 1
STUDY_PROTOCOL_VERSION = "dialogue_v9"


def _table_names(run_id: str) -> tuple[str, str]:
    """Validate the run ID before using it as part of dynamic SQL table names."""
    if not RUN_ID_PATTERN.fullmatch(run_id):
        raise ValueError("Run ID must start with a lowercase letter and contain only lowercase letters, digits, or underscores (max 32 characters).")
    return f"raw_{run_id}", f"metadata_{run_id}"


def _run_tables(run_id: str) -> tuple[MetaData, Table, Table]:
    """Define one run's raw event table and its single-row metadata table."""
    raw_table_name, metadata_table_name = _table_names(run_id)
    metadata = MetaData()
    raw_table = Table(raw_table_name, metadata, *_raw_columns(run_id))
    run_metadata = Table(
        metadata_table_name,
        metadata,
        Column("study_run_id", String(32), primary_key=True),
        Column("created_at", DateTime(timezone=True), nullable=False),
        Column("schema_version", Integer, nullable=False),
        Column("protocol_version", String(64), nullable=False),
        Column("application_revision", String(64)),
        Column("configuration", JSON, nullable=False),
        Column("configuration_hash", String(64), nullable=False),
    )
    return metadata, raw_table, run_metadata


def _raw_columns(run_id: str) -> list[Column]:
    """Return fresh, identical column definitions for the two event stores."""
    _table_names(run_id)
    return [
        Column("event_id", String(64), primary_key=True),
        Column("study_run_id", String(32), nullable=False, server_default=text(f"'{run_id}'")),
        Column("participant_id", String(64)),
        Column("room_id", String(64)),
        Column("room_code", String(16)),
        Column("event_type", String(64), nullable=False, index=True),
        Column("dialogue_number", Integer),
        Column("turn_number", Integer),
        Column("occurred_at", DateTime(timezone=True)),
        Column("started_at", DateTime(timezone=True)),
        Column("ended_at", DateTime(timezone=True)),
        Column("duration_seconds", Float),
        Column("event_data", JSON, nullable=False),
    ]


def _unfinished_table(run_id: str) -> Table:
    """Define the separate append-only store without changing _run_tables' API."""
    _table_names(run_id)
    return Table(f"unfinished_{run_id}", MetaData(), *_raw_columns(run_id))


def _configuration_hash(configuration: dict[str, Any]) -> str:
    """Hash canonical JSON so run settings can be compared without leaking values."""
    import hashlib

    encoded = json.dumps(configuration, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def initialize_study_run(
    engine: Engine,
    run_id: str,
    configuration: dict[str, Any],
    protocol_version: str,
    application_revision: str | None = None,
    replace_existing: bool = False,
) -> bool:
    """Create a fresh run's three tables, or validate an already complete initialization."""
    if not isinstance(configuration, dict):
        raise ValueError("Run configuration must be a JSON object.")
    if not isinstance(protocol_version, str) or not protocol_version.strip():
        raise ValueError("Protocol version must be a non-empty string.")

    metadata, raw_table, run_metadata = _run_tables(run_id)
    unfinished = _unfinished_table(run_id)
    expected_tables = {raw_table.name, run_metadata.name, unfinished.name}
    existing_tables = set(inspect(engine).get_table_names()) & expected_tables
    configuration_hash = _configuration_hash(configuration)

    # Keep existing run data immutable unless the caller explicitly requests a reset.
    if existing_tables and not replace_existing:
        if existing_tables != expected_tables:
            raise ValueError("A partial run initialization exists; use a new run ID. Existing tables were not modified.")
        with engine.connect() as connection:
            saved = connection.execute(
                select(run_metadata).where(run_metadata.c.study_run_id == run_id)
            ).mappings().one_or_none()
        if saved is None:
            raise ValueError("Run tables exist without their metadata row; refusing to guess configuration.")
        if (
            saved["schema_version"] != RAW_TABLE_SCHEMA_VERSION
            or saved["protocol_version"] != protocol_version
            or saved["configuration_hash"] != configuration_hash
        ):
            raise ValueError("Run is already initialized with different immutable metadata.")
        return False

    # Replace only this run's known tables in one transaction when a reset was requested.
    with engine.begin() as connection:
        if existing_tables:
            unfinished.drop(connection, checkfirst=True)
            metadata.drop_all(connection, tables=[raw_table, run_metadata], checkfirst=True)
        metadata.create_all(connection)
        unfinished.create(connection)
        # Store a fresh metadata snapshot alongside the newly created raw-event table.
        connection.execute(run_metadata.insert().values(
            study_run_id=run_id,
            created_at=datetime.now(timezone.utc),
            schema_version=RAW_TABLE_SCHEMA_VERSION,
            protocol_version=protocol_version,
            application_revision=application_revision,
            configuration=configuration,
            configuration_hash=configuration_hash,
        ))
    return True


def insert_raw_events(connection: Connection, run_id: str, events: list[dict[str, Any]]) -> int:
    """Insert buffered events once, omitting study_run_id so the table default supplies it."""
    _, raw_table, _ = _run_tables(run_id)
    return _insert_events(connection, raw_table, events, close_existing_intervals=True)


def _insert_events(
    connection: Connection, raw_table: Table, events: list[dict[str, Any]],
    *, close_existing_intervals: bool = False,
) -> int:
    """Reuse row validation/conversion; unfinished retries never update an existing row."""
    if not events:
        return 0

    event_ids = [event.get("event_id") for event in events]
    if any(not isinstance(event_id, str) or not event_id for event_id in event_ids):
        raise ValueError("Every raw event must have a non-empty event_id.")
    if len(set(event_ids)) != len(event_ids):
        raise ValueError("A raw event batch cannot contain duplicate event_id values.")

    # Finished storage keeps its legacy interval-closure behavior; unfinished is insert-only.
    existing_rows = {
        row["event_id"]: row
        for row in connection.execute(
            select(raw_table.c.event_id, raw_table.c.ended_at, raw_table.c.duration_seconds)
            .where(raw_table.c.event_id.in_(event_ids))
        ).mappings()
    }
    timestamp_columns = {"occurred_at", "started_at", "ended_at"}
    allowed_columns = {column.name for column in raw_table.columns} - {"study_run_id"}
    rows = []
    for event in events:
        if "study_run_id" in event:
            raise ValueError("Raw events must rely on the table-specific study_run_id default.")
        if not isinstance(event.get("event_type"), str) or not isinstance(event.get("event_data"), dict):
            raise ValueError("Raw events require an event_type and one event_data object.")
        existing = existing_rows.get(event["event_id"])
        if existing is not None:
            if not close_existing_intervals:
                continue
            # Intervals are buffered open at feedback, then closed later by the next page or study-completion request.
            updates = {}
            if event.get("ended_at") is not None and existing["ended_at"] is None:
                updates["ended_at"] = event["ended_at"]
                if isinstance(updates["ended_at"], str):
                    updates["ended_at"] = datetime.fromisoformat(updates["ended_at"])
            if event.get("duration_seconds") is not None and existing["duration_seconds"] is None:
                updates["duration_seconds"] = event["duration_seconds"]
            if updates:
                connection.execute(
                    raw_table.update().where(raw_table.c.event_id == event["event_id"]).values(**updates)
                )
            continue

        # Convert server ISO timestamps to SQLAlchemy datetime values for the raw table's typed time columns.
        # Supply explicit NULLs for absent optional fields so mixed event types batch consistently.
        row = {key: event.get(key) for key in allowed_columns}
        for key in timestamp_columns:
            timestamp = row.get(key)
            if isinstance(timestamp, str):
                row[key] = datetime.fromisoformat(timestamp)
        rows.append(row)

    if rows:
        # Use the caller's transaction so raw events and the feedback archive commit or roll back together.
        connection.execute(raw_table.insert(), rows)
    return len(rows)


def persist_raw_events(engine: Engine, run_id: str, events: list[dict[str, Any]]) -> int:
    """Commit one buffered event batch atomically to the selected raw run table."""
    if not events:
        return 0
    with engine.begin() as connection:
        return insert_raw_events(connection, run_id, events)


def persist_unfinished_raw_events(engine: Engine, run_id: str, events: list[dict[str, Any]]) -> int:
    """Atomically append both participants' events, idempotently by event_id, with no updates."""
    unfinished = _unfinished_table(run_id)
    if not events:
        return 0
    with engine.begin() as connection:
        return _insert_events(connection, unfinished, events)


def load_study_configuration(path: Path) -> dict[str, Any]:
    """Load and validate study settings while snapshotting editable participant materials."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise click.ClickException(f"Could not read run configuration JSON: {error}") from error
    if not isinstance(value, dict):
        raise click.ClickException("Run configuration must be a JSON object.")

    def reject_secret_keys(item: Any, location: str = "configuration") -> None:
        if isinstance(item, dict):
            for key, child in item.items():
                normalized_key = str(key).lower()
                if any(marker in normalized_key for marker in ("secret", "password", "token", "api_key", "private_key")):
                    raise click.ClickException(f"Sensitive-looking setting is not allowed in metadata: {location}.{key}")
                reject_secret_keys(child, f"{location}.{key}")
        elif isinstance(item, list):
            for index, child in enumerate(item):
                reject_secret_keys(child, f"{location}[{index}]")

    reject_secret_keys(value)

    # Ten claims retain the existing five-visited/five-unvisited screening design.
    if type(value.get("dialogue_count")) is not int or value["dialogue_count"] != 10:
        raise click.ClickException("dialogue_count must be 10.")
    if type(value.get("questions_per_dialogue")) is not int or value["questions_per_dialogue"] < 1:
        raise click.ClickException("questions_per_dialogue must be a positive integer.")

    # Old config files acquire explicit effective defaults in new snapshots, never saved metadata.
    timeout_defaults = {"message_seconds": 30, "confirmation_seconds": 10, "extension_seconds": 20}
    timeouts = value.get("message_timeouts", {})
    if not isinstance(timeouts, dict) or set(timeouts) - set(timeout_defaults):
        raise click.ClickException("message_timeouts must be an object containing only message_seconds, confirmation_seconds, extension_seconds.")
    for name, seconds in timeouts.items():
        # Whole seconds bounded to one day avoid non-finite, fractional and impractical deadlines.
        if type(seconds) is not int or not 1 <= seconds <= 86400:
            raise click.ClickException(f"message_timeouts.{name} must be a positive whole number of seconds (1–86400).")
    value["message_timeouts"] = {**timeout_defaults, **{name: int(seconds) for name, seconds in timeouts.items()}}

    # Snapshot the exact ordered cities used by screening and exports into the run metadata.
    value["candidate_cities_source"] = CANDIDATE_CITIES_SOURCE
    value["candidate_cities"] = [
        {"id": city_id, "name": name, "country": country}
        for city_id, name, country in CANDIDATE_CITIES
    ]

    for field in ("target_n_pairs", "target_n_overall", "target_n_rooms"):
        target = value.get(field)
        if target is not None and (not isinstance(target, int) or isinstance(target, bool) or target < 0):
            raise click.ClickException(f"{field} must be a non-negative integer or null.")

    # Validate that the configured assignment method and condition map are supported by this server.
    condition_allocation = value.get("condition_allocation")
    if not isinstance(condition_allocation, dict):
        raise click.ClickException("condition_allocation must be a JSON object.")
    if condition_allocation.get("method") != "equal_random_choice":
        raise click.ClickException("condition_allocation.method must be equal_random_choice.")
    conditions = condition_allocation.get("conditions")
    if not isinstance(conditions, dict) or len(conditions) < 2:
        raise click.ClickException("condition_allocation.conditions must define at least two conditions.")

    workspace_root = path.resolve().parent.parent
    template_root = (workspace_root / "app" / "templates").resolve()
    role_names = {"interviewer", "interviewee"}
    for condition_name, condition in conditions.items():
        if not isinstance(condition_name, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", condition_name):
            raise click.ClickException("Condition names must be lowercase identifiers.")
        if not isinstance(condition, dict):
            raise click.ClickException(f"condition_allocation.conditions.{condition_name} must be an object.")
        if type(condition.get("feedback_enabled")) is not bool:
            raise click.ClickException(f"condition_allocation.conditions.{condition_name}.feedback_enabled must be a boolean.")
        role_instructions = condition.get("role_instructions")
        if not isinstance(role_instructions, dict) or set(role_instructions) != role_names:
            raise click.ClickException(
                f"Each condition must define role_instructions for interviewer and interviewee."
            )

        # Snapshot each role's source and template name so runtime rendering and metadata use the same material.
        instruction_snapshots = {}
        for role_name, material_path in role_instructions.items():
            if not isinstance(material_path, str) or not material_path.strip():
                raise click.ClickException(
                    f"condition_allocation.conditions.{condition_name}.role_instructions.{role_name} must be a file path."
                )
            source_path = Path(material_path)
            if not source_path.is_absolute():
                source_path = workspace_root / source_path
            source_path = source_path.resolve()
            if not source_path.is_relative_to(template_root):
                raise click.ClickException("Role instruction files must be inside app/templates/.")
            try:
                text_snapshot = source_path.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeDecodeError) as error:
                raise click.ClickException(f"Could not read {condition_name} {role_name} instructions: {error}") from error
            if not text_snapshot:
                raise click.ClickException(f"The {condition_name} {role_name} instruction file is empty.")
            instruction_snapshots[role_name] = {
                "source": str(source_path.relative_to(workspace_root)),
                "text": text_snapshot,
            }
        condition["role_instructions"] = instruction_snapshots

    phases = value.get("phases")
    if not isinstance(phases, list) or not phases:
        raise click.ClickException("phases must be a non-empty ordered list.")
    phase_ids = set()
    for phase in phases:
        if not isinstance(phase, dict):
            raise click.ClickException("Each phase must be an object.")
        phase_id = phase.get("id")
        if not isinstance(phase_id, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", phase_id) or phase_id in phase_ids:
            raise click.ClickException("Phase ids must be unique lowercase identifiers (max 64 characters).")
        phase_ids.add(phase_id)
        if type(phase.get("dialogue_count")) is not int or phase["dialogue_count"] < 1:
            raise click.ClickException(f"phases.{phase_id}.dialogue_count must be a positive integer.")
        if type(phase.get("attention_check")) is not bool:
            raise click.ClickException(f"phases.{phase_id}.attention_check must be a boolean.")
        for field in ("announcement", "feedback"):
            mapping = phase.get(field)
            if not isinstance(mapping, dict) or set(mapping) != set(conditions):
                raise click.ClickException(f"phases.{phase_id}.{field} must define every configured condition exactly once.")
        if any(type(enabled) is not bool for enabled in phase["feedback"].values()):
            raise click.ClickException(f"phases.{phase_id}.feedback values must be booleans.")
        if any(not isinstance(text, str) or not text.strip() for text in phase["announcement"].values()):
            raise click.ClickException(f"phases.{phase_id}.announcement values must be non-empty text.")
    if sum(phase["dialogue_count"] for phase in phases) != 10:
        raise click.ClickException("Phase dialogue counts must sum to 10.")
    attention = value.get("attention_check")
    if not isinstance(attention, dict) or not isinstance(attention.get("prompt"), str) or not attention["prompt"].strip():
        raise click.ClickException("attention_check.prompt must be non-empty text.")
    distractors = attention.get("distractor_city_ids")
    city_ids = {city_id for city_id, _, _ in CANDIDATE_CITIES}
    # Five pool cities leave four distinct distractors even when the correct city is in the pool.
    if (
        not isinstance(distractors, list) or len(distractors) < 5
        or any(not isinstance(city_id, str) or city_id not in city_ids for city_id in distractors)
        or len(set(distractors)) != len(distractors)
    ):
        raise click.ClickException("attention_check.distractor_city_ids must contain at least five unique configured city ids.")

    participant_materials = value.get("participant_materials")
    if participant_materials is not None:
        if not isinstance(participant_materials, dict):
            raise click.ClickException("participant_materials must be a JSON object.")
        snapshots = {}
        material_paths = dict(participant_materials)
        # Snapshot the rendered exit source without changing the existing role instruction sources.
        material_paths.setdefault("unfinished_study_ended", "app/templates/unfinished_study_ended.html")
        material_paths.setdefault("study_phase", "app/templates/study_phase.html")
        material_paths.setdefault("entry_verification", "app/templates/verify_human.html")
        for material_name in ("consent", "information_letter", "general_instructions", "debriefing", "unfinished_study_ended", "study_phase", "entry_verification"):
            material_path = material_paths.get(material_name)
            if not isinstance(material_path, str) or not material_path.strip():
                raise click.ClickException(f"participant_materials.{material_name} must be a file path.")
            source_path = Path(material_path)
            if not source_path.is_absolute():
                source_path = workspace_root / source_path
            try:
                text_snapshot = source_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as error:
                raise click.ClickException(f"Could not read participant material {material_name}: {error}") from error
            if not text_snapshot.strip():
                raise click.ClickException(f"Participant material {material_name} is empty.")
            # Consent renders this exact source snapshot; retain the letter's surrounding whitespace too.
            if material_name != "information_letter":
                text_snapshot = text_snapshot.strip()
            snapshots[material_name] = {
                "source": str(source_path.relative_to(workspace_root)) if source_path.is_relative_to(workspace_root) else str(source_path),
                "text": text_snapshot,
            }
        value["participant_materials"] = snapshots
    return value


def register_run_table_commands(app: Flask) -> None:
    """Register the explicit command that initializes one run's tables."""
    @app.cli.command("init-study-run")
    @click.option("--run-id", required=True, help="Lowercase table suffix, for example test.")
    @click.option("--config", "config_path", type=click.Path(path_type=Path, exists=True, dir_okay=False), required=True)
    @click.option("--protocol-version", default=STUDY_PROTOCOL_VERSION, show_default=True)
    @click.option("--application-revision", default=None)
    @click.option("--replace-existing", is_flag=True, help="DEVELOPMENT ONLY: delete and recreate all three run tables and all their events.")
    def init_study_run_command(
        run_id: str,
        config_path: Path,
        protocol_version: str,
        application_revision: str | None,
        replace_existing: bool,
    ) -> None:
        """Initialize run tables; replacement is destructive and development-only."""
        configuration = load_study_configuration(config_path)
        # Refuse to initialize a participant run that declares mandatory verification while the app has it disabled.
        if configuration.get("human_verification_required") is True and current_app.config.get("TURNSTILE_ENABLED") is not True:
            raise click.ClickException("This study run requires human verification, but TURNSTILE_ENABLED is not true.")
        try:
            created = initialize_study_run(
                current_app.extensions["sqlalchemy"].engine,
                run_id,
                configuration,
                protocol_version,
                application_revision,
                replace_existing=replace_existing,
            )
        except ValueError as error:
            raise click.ClickException(str(error)) from error
        raw_table, metadata_table = _table_names(run_id)
        # State whether the caller opted into the destructive replacement mode.
        if replace_existing:
            action = "Initialized with replacement enabled"
        elif created:
            action = "Initialized"
        else:
            action = "Already initialized"
        click.echo(f"{action} {raw_table}, {metadata_table} and unfinished_{run_id}.")

