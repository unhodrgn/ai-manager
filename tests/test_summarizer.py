"""Unit tests for Gemini AI summarizer and Obsidian AI summary rendering."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from src.config import (
    DEFAULT_CONFIG_PATH,
    PROJECT_ROOT,
    AISettings,
    AppSettings,
    GoogleSettings,
    LMSSettings,
    PathsSettings,
    Settings,
    SyncSettings,
    load_settings,
)
from src.processors.summarizer import GeminiSummarizer
from src.storage.db import Database
from src.storage.obsidian import ObsidianDashboardGenerator


class _FakeResponse:
    def __init__(self, text: str) -> None:
        self.text = text


class FakeGenAIClient:
    """Mock google-genai Client recording generate_content calls."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        parent = self

        class _Models:
            def generate_content(self, *, model: str, contents: str, config: Any) -> _FakeResponse:
                parent.calls.append({"model": model, "contents": contents, "config": config})
                payload = json.loads(contents)
                if payload["type"] == "announcement":
                    return _FakeResponse(
                        json.dumps(
                            {
                                "core_requirement": "Lớp học thứ Sáu nghỉ học, học bù tuần sau.",
                                "next_action": "Cập nhật lịch cá nhân và kiểm tra thông báo bù.",
                                "is_urgent": True,
                            },
                            ensure_ascii=False,
                        )
                    )
                return _FakeResponse(
                    json.dumps(
                        {
                            "core_requirement": "Nộp báo cáo thuật toán DP qua Canvas.",
                            "next_action": "Hoàn thành PDF và tải lên trước hạn chót.",
                            "is_urgent": False,
                        },
                        ensure_ascii=False,
                    )
                )

        self.models = _Models()


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        app=AppSettings(
            timezone="Asia/Seoul",
            log_level="INFO",
            log_file=tmp_path / "logs" / "app.log",
            log_max_bytes=1024 * 1024,
            log_backup_count=2,
        ),
        paths=PathsSettings(
            obsidian_vault=tmp_path / "SecondBrain",
            obsidian_areas_dir="02-Areas",
            obsidian_dashboard_file="LMS_Dashboard.md",
            database=tmp_path / "data" / "state.db",
            extracted_text_dir=tmp_path / "data" / "extracted_text",
        ),
        lms=LMSSettings(
            base_url="https://canvas.ssu.ac.kr",
            request_timeout_seconds=10,
            per_page=100,
            announcements_lookback_days=180,
            download_materials=True,
            max_file_size_mb=50,
            allowed_extensions=(".pdf",),
        ),
        google=GoogleSettings(),
        sync=SyncSettings(),
        ai=AISettings(
            model="gemini-3.5-flash-lite",
            request_delay_seconds=4.5,
            rate_limit_max_retries=3,
            rate_limit_base_backoff_seconds=15.0,
        ),
    )


def test_summarizer_idempotency_and_dashboard_rendering(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    fake_client = FakeGenAIClient()

    with Database(settings.paths.database) as db:
        db.initialize()
        db.upsert_course("101", "CS101", "Algorithms", "2026-2", tmp_path / "Alg")
        db.upsert_announcement(
            announcement_id="ann1",
            course_id="101",
            title="[휴강] 금요일 수업 휴강 안내",
            posted_at="2026-12-09T09:00:00+09:00",
            raw_text="<p>금요일 휴강입니다.</p>",
        )
        db.upsert_assignment(
            assignment_id="a1",
            course_id="101",
            title="Homework 1",
            due_at="2026-12-15T23:59:00+09:00",
            submitted=0,
            html_url="https://canvas.ssu.ac.kr/courses/101/assignments/a1",
            description_raw="<p>Submit DP report</p>",
            last_updated="2026-12-09T09:00:00+09:00",
        )

        sleep_delays: list[float] = []
        summarizer = GeminiSummarizer(
            settings=settings, db=db, client=fake_client, sleep_fn=sleep_delays.append
        )
        s1 = summarizer.summarize_all(dry_run=False)
        assert s1.announcements_summarized == 1
        assert s1.assignments_summarized == 1
        assert len(fake_client.calls) == 2
        assert sleep_delays == [4.5]

        ann_row = db.get_announcement("ann1")
        assert ann_row["is_urgent"] == 1
        assert "Yêu cầu cốt lõi:" in ann_row["ai_summary"]
        assert "Hạn chót: Không có hạn chót" in ann_row["ai_summary"]
        assert "Việc cần làm tiếp theo:" in ann_row["ai_summary"]

        asg_row = db.get_assignment("a1")
        assert "Hạn chót: 2026-12-15 23:59 KST" in asg_row["description_summary"]
        assert "Yêu cầu cốt lõi:" in asg_row["description_summary"]

        # Run 2: idempotent — 0 additional Gemini calls
        s2 = summarizer.summarize_all(dry_run=False)
        assert s2.announcements_summarized == 0
        assert s2.assignments_summarized == 0
        assert len(fake_client.calls) == 2

        # Obsidian dashboard renders AI summaries & urgent icon
        ObsidianDashboardGenerator(settings=settings, db=db).generate(dry_run=False)
        dashboard_md = (settings.paths.obsidian_vault / "LMS_Dashboard.md").read_text(
            encoding="utf-8"
        )
        assert "🚨 **[휴강] 금요일 수업 휴강 안내**" in dashboard_md
        assert "Yêu cầu cốt lõi: Lớp học thứ Sáu nghỉ học" in dashboard_md
        assert "**Homework 1**" in dashboard_md
        assert "Hạn chót: 2026-12-15 23:59 KST" in dashboard_md


def test_default_ai_model_and_rate_limit_defaults() -> None:
    cfg_path = (
        DEFAULT_CONFIG_PATH
        if DEFAULT_CONFIG_PATH.exists()
        else PROJECT_ROOT / "config" / "settings.example.yaml"
    )
    cfg = load_settings(config_path=cfg_path).ai
    assert cfg.model == "gemini-3.5-flash-lite"
    assert cfg.request_delay_seconds == 4.5
    assert cfg.rate_limit_max_retries == 3
    assert cfg.rate_limit_base_backoff_seconds == 15.0


def test_summarizer_retries_transient_429_with_exponential_backoff(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    sleep_delays: list[float] = []

    class _RateLimit429Error(Exception):
        code = 429

    class _FlakyGenAI:
        def __init__(self) -> None:
            self.attempts = 0
            parent = self

            class _Models:
                def generate_content(self, *, model: str, contents: str, config: Any) -> _FakeResponse:
                    parent.attempts += 1
                    if parent.attempts <= 3:
                        raise _RateLimit429Error("429 RESOURCE_EXHAUSTED")
                    return _FakeResponse(
                        json.dumps(
                            {
                                "core_requirement": "Xem lại slide tuần 5.",
                                "next_action": "Đọc slide trước buổi học.",
                                "is_urgent": False,
                            },
                            ensure_ascii=False,
                        )
                    )

            self.models = _Models()

    with Database(settings.paths.database) as db:
        db.initialize()
        db.upsert_course("101", "CS101", "Algorithms", "2026-2", tmp_path / "Alg")
        db.upsert_announcement(
            announcement_id="ann1",
            course_id="101",
            title="Week 5 Slides",
            posted_at="2026-12-09T09:00:00+09:00",
            raw_text="Uploaded",
        )

        summarizer = GeminiSummarizer(
            settings=settings,
            db=db,
            client=_FlakyGenAI(),
            sleep_fn=sleep_delays.append,
        )
        result = summarizer.summarize_all(dry_run=False)
        assert result.status == "SUCCESS"
        assert result.rate_limited is False
        assert result.announcements_summarized == 1
        assert sleep_delays == [15.0, 30.0, 60.0]


def test_summarizer_stops_cleanly_on_persistent_429_and_resumes(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    sleep_delays: list[float] = []

    class _RateLimit429Error(Exception):
        status_code = 429

    class _Partial429Client:
        def __init__(self) -> None:
            self.calls = 0
            parent = self

            class _Models:
                def generate_content(self, *, model: str, contents: str, config: Any) -> _FakeResponse:
                    parent.calls += 1
                    if parent.calls == 1:
                        return _FakeResponse(
                            json.dumps(
                                {
                                    "core_requirement": "Hoàn thành bài đọc 1.",
                                    "next_action": "Đọc chương 3.",
                                    "is_urgent": False,
                                },
                                ensure_ascii=False,
                            )
                        )
                    raise _RateLimit429Error("429 Too Many Requests")

            self.models = _Models()

    with Database(settings.paths.database) as db:
        db.initialize()
        db.upsert_course("101", "CS101", "Algorithms", "2026-2", tmp_path / "Alg")
        for idx in (1, 2, 3):
            db.upsert_announcement(
                announcement_id=f"ann{idx}",
                course_id="101",
                title=f"Notice {idx}",
                posted_at=f"2026-12-0{10 - idx}T09:00:00+09:00",
                raw_text=f"Body {idx}",
            )

        # Run 1: ann1 succeeds and is saved immediately; ann2 exhausts 429 retries -> stops cleanly
        partial_client = _Partial429Client()
        res1 = GeminiSummarizer(
            settings=settings,
            db=db,
            client=partial_client,
            sleep_fn=sleep_delays.append,
        ).summarize_all(dry_run=False)

        assert res1.status == "RATE_LIMITED"
        assert res1.rate_limited is True
        assert res1.announcements_summarized == 1
        assert db.get_announcement("ann1")["ai_summary"] is not None
        assert db.get_announcement("ann2")["ai_summary"] is None
        assert db.get_announcement("ann3")["ai_summary"] is None
        # 1 call for ann1 + (1 initial + 3 retries) for ann2 = 5 calls total (ann3 never attempted)
        assert partial_client.calls == 5
        assert db.get_latest_sync_run("summarize")["status"] == "RATE_LIMITED"

        # Run 2: healthy client resumes ONLY ann2 & ann3 without re-calling ann1
        healthy_client = FakeGenAIClient()
        res2 = GeminiSummarizer(
            settings=settings,
            db=db,
            client=healthy_client,
            sleep_fn=sleep_delays.append,
        ).summarize_all(dry_run=False)

        assert res2.status == "SUCCESS"
        assert res2.rate_limited is False
        assert res2.announcements_summarized == 2
        assert len(healthy_client.calls) == 2
        assert db.get_announcement("ann2")["ai_summary"] is not None
        assert db.get_announcement("ann3")["ai_summary"] is not None


def test_summarizer_retries_transient_503_and_marks_partial_success(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    sleep_delays: list[float] = []

    class _ServiceUnavailable503Error(Exception):
        code = 503

    class _Transient503Client:
        def __init__(self) -> None:
            self.calls = 0
            parent = self

            class _Models:
                def generate_content(self, *, model: str, contents: str, config: Any) -> _FakeResponse:
                    parent.calls += 1
                    payload = json.loads(contents)
                    if payload["title"] == "Flaky Notice" and parent.calls <= 2:
                        raise _ServiceUnavailable503Error(
                            "503 UNAVAILABLE. This model is currently experiencing high demand."
                        )
                    if payload["title"] == "Always Broken":
                        raise _ServiceUnavailable503Error("503 UNAVAILABLE")
                    return _FakeResponse(
                        json.dumps(
                            {
                                "core_requirement": "Lịch học không thay đổi.",
                                "next_action": "Tham gia đúng giờ.",
                                "is_urgent": False,
                            },
                            ensure_ascii=False,
                        )
                    )

            self.models = _Models()

    with Database(settings.paths.database) as db:
        db.initialize()
        db.upsert_course("101", "CS101", "Algorithms", "2026-2", tmp_path / "Alg")
        db.upsert_announcement(
            announcement_id="ann_flaky",
            course_id="101",
            title="Flaky Notice",
            posted_at="2026-12-10T09:00:00+09:00",
            raw_text="Body flaky",
        )
        db.upsert_announcement(
            announcement_id="ann_broken",
            course_id="101",
            title="Always Broken",
            posted_at="2026-12-09T09:00:00+09:00",
            raw_text="Body broken",
        )

        client = _Transient503Client()
        res = GeminiSummarizer(
            settings=settings,
            db=db,
            client=client,
            sleep_fn=sleep_delays.append,
        ).summarize_all(dry_run=False)

        assert res.announcements_summarized == 1
        assert res.failed == 1
        assert res.status == "PARTIAL_SUCCESS"
        assert db.get_announcement("ann_flaky")["ai_summary"] is not None
        assert db.get_announcement("ann_broken")["ai_summary"] is None
        assert db.get_latest_sync_run("summarize")["status"] == "PARTIAL_SUCCESS"
        # Flaky Notice: 5s, 10s -> inter-item 4.5s -> Always Broken: 5s, 10s, 20s
        assert sleep_delays == [5.0, 10.0, 4.5, 5.0, 10.0, 20.0]


def test_summarizer_enforces_shared_budget_and_skips_submitted_assignments(
    tmp_path: Path,
) -> None:
    base = _make_settings(tmp_path)
    settings = Settings(
        app=base.app,
        paths=base.paths,
        lms=base.lms,
        google=base.google,
        sync=base.sync,
        ai=AISettings(
            model=base.ai.model,
            max_summarize_per_run=2,
            request_delay_seconds=0.0,
        ),
    )
    fake_client = FakeGenAIClient()

    with Database(settings.paths.database) as db:
        db.initialize()
        db.upsert_course("101", "CS101", "Algorithms", "2026-2", tmp_path / "Alg")
        db.upsert_announcement("ann1", "101", "Ann 1", "2026-12-10T09:00:00+09:00", "Body 1")
        # Already submitted assignment -> skipped to save Gemini quota
        db.upsert_assignment(
            "a_done", "101", "Done HW", "2026-12-11T23:59:00+09:00", 1, None, "Done", "2026-12-10T08:00:00+09:00"
        )
        db.upsert_assignment(
            "a_open_1", "101", "Open HW 1", "2026-12-12T23:59:00+09:00", 0, None, "Open 1", "2026-12-10T08:00:00+09:00"
        )
        db.upsert_assignment(
            "a_open_2", "101", "Open HW 2", "2026-12-13T23:59:00+09:00", 0, None, "Open 2", "2026-12-10T08:00:00+09:00"
        )

        res = GeminiSummarizer(
            settings=settings, db=db, client=fake_client, sleep_fn=lambda _: None
        ).summarize_all(dry_run=False)

        # Shared budget=2 -> 1 announcement + 1 open assignment (a_done skipped, a_open_2 deferred)
        assert res.announcements_summarized == 1
        assert res.assignments_summarized == 1
        assert len(fake_client.calls) == 2
        assert db.get_assignment("a_done")["description_summary"] is None
        assert db.get_assignment("a_open_1")["description_summary"] is not None
        assert db.get_assignment("a_open_2")["description_summary"] is None
