"""Unit tests for SQLite persistence and idempotency."""

from __future__ import annotations

from pathlib import Path

from src.storage.db import Database


def test_initialize_creates_tables_and_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    with Database(db_path) as db:
        db.initialize()
        db.initialize()

        tables = {
            row["name"]
            for row in db.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert {
            "schema_migrations",
            "courses",
            "assignments",
            "announcements",
            "materials",
            "daily_briefs",
            "sync_runs",
            "emails",
        }.issubset(tables)

        migrations = db.conn.execute("SELECT version FROM schema_migrations").fetchall()
        assert [row["version"] for row in migrations] == [1, 2, 3]

        for table in ("announcements", "assignments", "emails"):
            cols = {
                row["name"]
                for row in db.conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            assert "notified_at" in cols


def test_course_upsert_idempotency_and_deactivation(tmp_path: Path) -> None:
    with Database(tmp_path / "state.db") as db:
        db.initialize()

        assert db.upsert_course("101", "CS101", "Algorithms", "2026-2", "C:\\Vault\\Alg") == "inserted"
        assert db.upsert_course("101", "CS101", "Algorithms", "2026-2", "C:\\Vault\\Alg") == "unchanged"
        assert db.upsert_course("102", "CS102", "OS", "2026-2", "C:\\Vault\\OS") == "inserted"

        count = db.conn.execute("SELECT COUNT(*) FROM courses").fetchone()[0]
        assert count == 2

        deactivated = db.deactivate_missing_courses({"101"})
        assert deactivated == 1
        assert db.get_course("101")["is_active"] == 1
        assert db.get_course("102")["is_active"] == 0


def test_assignment_upsert_preserves_gcal_and_summary(tmp_path: Path) -> None:
    with Database(tmp_path / "state.db") as db:
        db.initialize()

        assert (
            db.upsert_assignment(
                assignment_id="a1",
                course_id="101",
                title="HW1",
                due_at="2026-12-15T23:59:00+09:00",
                submitted=0,
                html_url="https://canvas.ssu.ac.kr/courses/101/assignments/a1",
                description_raw="<p>Solve 3 problems</p>",
                last_updated="2026-12-01T10:00:00+09:00",
            )
            == "inserted"
        )

        # Simulate M2/M3 populating gcal_event_id and description_summary
        with db.conn:
            db.conn.execute(
                "UPDATE assignments SET gcal_event_id = ?, description_summary = ? WHERE id = ?",
                ("gcal_evt_123", "3 DP problems", "a1"),
            )

        # Re-upsert identical payload -> unchanged, preserves fields
        assert (
            db.upsert_assignment(
                assignment_id="a1",
                course_id="101",
                title="HW1",
                due_at="2026-12-15T23:59:00+09:00",
                submitted=0,
                html_url="https://canvas.ssu.ac.kr/courses/101/assignments/a1",
                description_raw="<p>Solve 3 problems</p>",
                last_updated="2026-12-01T10:00:00+09:00",
            )
            == "unchanged"
        )

        # Update submission status only -> preserves both gcal_event_id and description_summary
        assert (
            db.upsert_assignment(
                assignment_id="a1",
                course_id="101",
                title="HW1",
                due_at="2026-12-15T23:59:00+09:00",
                submitted=1,
                html_url="https://canvas.ssu.ac.kr/courses/101/assignments/a1",
                description_raw="<p>Solve 3 problems</p>",
                last_updated="2026-12-02T10:00:00+09:00",
            )
            == "updated"
        )
        row = db.get_assignment("a1")
        assert row["gcal_event_id"] == "gcal_evt_123"
        assert row["description_summary"] == "3 DP problems"
        assert row["submitted"] == 1

        # Update description_raw -> clears description_summary but keeps gcal_event_id
        assert (
            db.upsert_assignment(
                assignment_id="a1",
                course_id="101",
                title="HW1",
                due_at="2026-12-15T23:59:00+09:00",
                submitted=1,
                html_url="https://canvas.ssu.ac.kr/courses/101/assignments/a1",
                description_raw="<p>Solve 4 problems</p>",
                last_updated="2026-12-03T10:00:00+09:00",
            )
            == "updated"
        )
        row = db.get_assignment("a1")
        assert row["gcal_event_id"] == "gcal_evt_123"
        assert row["description_summary"] is None


def test_announcement_upsert_preserves_notified_and_urgency(tmp_path: Path) -> None:
    with Database(tmp_path / "state.db") as db:
        db.initialize()

        assert (
            db.upsert_announcement(
                announcement_id="ann1",
                course_id="101",
                title="Exam Notice",
                posted_at="2026-12-01T09:00:00+09:00",
                raw_text="Midterm on Friday",
            )
            == "inserted"
        )

        with db.conn:
            db.conn.execute(
                "UPDATE announcements SET ai_summary = ?, is_urgent = 1, notified = 1 WHERE id = ?",
                ("Exam Friday", "ann1"),
            )

        # Identical re-sync
        assert (
            db.upsert_announcement(
                announcement_id="ann1",
                course_id="101",
                title="Exam Notice",
                posted_at="2026-12-01T09:00:00+09:00",
                raw_text="Midterm on Friday",
            )
            == "unchanged"
        )

        # Title edit without raw_text change keeps ai_summary, is_urgent, notified
        assert (
            db.upsert_announcement(
                announcement_id="ann1",
                course_id="101",
                title="Exam Notice (Updated)",
                posted_at="2026-12-01T09:00:00+09:00",
                raw_text="Midterm on Friday",
            )
            == "updated"
        )
        row = db.get_announcement("ann1")
        assert row["notified"] == 1
        assert row["is_urgent"] == 1
        assert row["ai_summary"] == "Exam Friday"

        # Content change clears ai_summary while keeping notified/is_urgent
        assert (
            db.upsert_announcement(
                announcement_id="ann1",
                course_id="101",
                title="Exam Notice (Updated)",
                posted_at="2026-12-01T09:00:00+09:00",
                raw_text="Midterm moved to Monday",
            )
            == "updated"
        )
        row = db.get_announcement("ann1")
        assert row["notified"] == 1
        assert row["is_urgent"] == 1
        assert row["ai_summary"] is None


def test_material_needs_download_and_sync_runs(tmp_path: Path) -> None:
    file_path = tmp_path / "syllabus.pdf"
    with Database(tmp_path / "state.db") as db:
        db.initialize()

        assert db.material_needs_download("m1", "2026-12-01T10:00:00+09:00", file_path) is True

        file_path.write_bytes(b"pdf-bytes")
        db.upsert_material(
            material_id="m1",
            course_id="101",
            file_name="syllabus.pdf",
            remote_url="https://canvas.ssu.ac.kr/files/m1/download",
            local_path=file_path,
            remote_updated_at="2026-12-01T10:00:00+09:00",
            downloaded_at="2026-12-01T11:00:00+09:00",
        )
        with db.conn:
            db.conn.execute(
                "UPDATE materials SET extracted_text_hash = ? WHERE id = ?",
                ("abc123", "m1"),
            )

        # Unchanged + exists on disk -> False
        assert db.material_needs_download("m1", "2026-12-01T10:00:00+09:00", file_path) is False

        # Updated timestamp -> True
        assert db.material_needs_download("m1", "2026-12-02T10:00:00+09:00", file_path) is True

        # File deleted from disk -> True
        file_path.unlink()
        assert db.material_needs_download("m1", "2026-12-01T10:00:00+09:00", file_path) is True

        # Upsert with new remote_updated_at clears extracted_text_hash
        db.upsert_material(
            material_id="m1",
            course_id="101",
            file_name="syllabus.pdf",
            remote_url="https://canvas.ssu.ac.kr/files/m1/download",
            local_path=file_path,
            remote_updated_at="2026-12-02T10:00:00+09:00",
            downloaded_at="2026-12-02T11:00:00+09:00",
        )
        assert db.get_material("m1")["extracted_text_hash"] is None

        run_id = db.start_sync_run("lms", started_at="2026-12-01T00:00:00+00:00")
        db.finish_sync_run(run_id, "SUCCESS", "ok", finished_at="2026-12-01T00:00:05+00:00")
        latest = db.get_latest_sync_run("lms")
        assert latest is not None
        assert latest["status"] == "SUCCESS"
        assert latest["message"] == "ok"


def test_email_upsert_idempotency_and_dashboard_queries(tmp_path: Path) -> None:
    with Database(tmp_path / "state.db") as db:
        db.initialize()

        assert (
            db.upsert_email(
                email_id="msg_1",
                sender="prof@ssu.ac.kr",
                subject="Assignment update",
                received_at="2026-12-09T10:00:00+09:00",
                snippet="Deadline extended",
                is_unread=1,
                fetched_at="2026-12-09T10:05:00+09:00",
            )
            == "inserted"
        )
        assert (
            db.upsert_email(
                email_id="msg_1",
                sender="prof@ssu.ac.kr",
                subject="Assignment update",
                received_at="2026-12-09T10:00:00+09:00",
                snippet="Deadline extended",
                is_unread=1,
                fetched_at="2026-12-09T11:00:00+09:00",
            )
            == "unchanged"
        )
        assert (
            db.upsert_email(
                email_id="msg_1",
                sender="prof@ssu.ac.kr",
                subject="Assignment update",
                received_at="2026-12-09T10:00:00+09:00",
                snippet="Deadline extended",
                is_unread=0,
                fetched_at="2026-12-09T11:05:00+09:00",
            )
            == "updated"
        )
        assert db.get_email("msg_1")["is_unread"] == 0
        assert len(db.get_recent_emails(unread_only=True)) == 0

        db.upsert_course("101", "CS101", "Algorithms", "2026-2", tmp_path / "Alg")
        db.upsert_assignment(
            assignment_id="a1",
            course_id="101",
            title="HW1",
            due_at="2026-12-15T23:59:00+09:00",
            submitted=0,
            html_url="https://canvas.ssu.ac.kr/courses/101/assignments/a1",
            description_raw="",
            last_updated="2026-12-09T10:00:00+09:00",
        )
        db.update_assignment_gcal_event_id("a1", "evt_999")
        assert db.get_assignment("a1")["gcal_event_id"] == "evt_999"
        assert len(db.get_assignments_with_due_dates()) == 1
