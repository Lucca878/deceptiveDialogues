"""Private eligible records for tests that deliberately seed synthetic progress."""

from datetime import datetime, timezone
from secrets import token_hex

import server


def assert_initial_phase_acknowledged(test, clients, code="ROOM01"):
    """The first announcement is acknowledged by role readiness, not a phase page."""
    room = server.rooms[code]
    test.assertEqual(room["ready"], set(room["participants"]))
    test.assertEqual(room["phases_announced"], {1})
    test.assertIsNone(room.get("phase_gate"))
    test.assertNotIn((server.STUDY_CONFIGURATION["phases"][0]["id"], "announcement"),
                     room.get("phase_gate_history", {}))
    for client in clients:
        test.assertEqual(client.get("/study-phase").location, "/dialogue")
        test.assertEqual(client.get("/role-instructions").location, "/dialogue")


def ready_pair(test, clients, code="ROOM01"):
    """Use the existing single readiness click per participant to start phase one."""
    for client in clients:
        test.assertEqual(client.get("/role-instructions").status_code, 200)
        test.assertEqual(client.post("/role-instructions").location, "/role-instructions")
    assert_initial_phase_acknowledged(test, clients, code)


def acknowledge_phase(test, clients, code="ROOM01"):
    """Visit and acknowledge a later announcement through each bound browser."""
    for client in clients:
        test.assertEqual(client.get("/study-phase").status_code, 200)
    gate = server.rooms[code]["phase_gate"]
    test.assertEqual(gate["stage"], "announcement")
    test.assertGreater(gate["phase_index"], 1)
    data = {"phase_id": gate["phase_id"], "stage": "announcement"}
    for client in clients:
        test.assertEqual(client.post("/study-phase", data=data).status_code, 302)
    test.assertIsNone(server.rooms[code]["phase_gate"])


def retain_eligible_submission(client):
    # Avoid 20,000 extra HTTP screenings in the full-capacity matching tests.
    # Real validation and retention are exercised through HTTP in screening tests.
    submission_id = token_hex(32)
    answers = {
        city_id: {"visited": "yes" if index < 5 else "no", "familiarity": 4}
        for index, (city_id, _, _) in enumerate(server.CANDIDATE_CITIES)
    }
    with server.rooms_lock:
        server.screening_submissions[submission_id] = {
            "version": server.SCREENING_VERSION,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "answers": answers,
            "order": list(answers)[:10],
        }
    with client.session_transaction() as browser_session:
        browser_session["screening_submission_id"] = submission_id
    return submission_id