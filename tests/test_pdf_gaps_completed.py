"""
tests/test_pdf_gaps_completed.py — Isolated Verification of Newly Added PDF Features
=====================================================================================
Tests:
  1. Dashboard /api/report/latest inline HTML report endpoint & UI elements (tab-report + dark mode toggle)
  2. ReportService embedded 7-day trend mini-chart inside HTML report body
  3. ReportNode live vs dry-run send_email wiring (mocked ReportService)
  4. TavilyJobScraper mock/unconfigured/mocked-API behavior & ScraperEngine integration
  5. Configurable SEARCH_KEYWORDS & SEARCH_LOCATIONS in config.py
  6. Presence of .env.template, .github/workflows/daily_agent.yml, render.yaml, TECHNICAL_REPORT.md
"""

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import config as cfg
import dashboard.app as dash_app
from agent.nodes.report_node import generate_report_node
from database.db_manager import DatabaseManager
from scrapers.scraper_engine import ScraperEngine
from scrapers.tavily_scraper import TavilyJobScraper
from services.report_service import ReportService


@pytest.fixture
def isolated_dashboard(tmp_path):
    temp_db_path = str(tmp_path / "gap_dash.db")
    temp_db = DatabaseManager(temp_db_path)

    dash_app.app.config["TESTING"] = True
    dash_app.app.config["WTF_CSRF_ENABLED"] = False

    with patch.object(cfg, "DB_PATH", temp_db_path), \
         patch.object(dash_app, "_DB_INSTANCE", temp_db), \
         patch.object(dash_app, "_DB_INSTANCE_PATH", temp_db_path):
        client = dash_app.app.test_client()
        with client.session_transaction() as sess:
            sess["authenticated"] = True
            sess["user"] = "TestUser"
        yield client, temp_db


def test_dashboard_inline_report_endpoint_and_ui_elements(isolated_dashboard, tmp_path):
    client, db = isolated_dashboard
    db.update_daily_stats("2026-12-01", total_scraped=12, total_new=4, total_applied=2, total_emailed=1)
    db.update_daily_stats("2026-12-02", total_scraped=24, total_new=6, total_applied=3, total_emailed=2)

    with patch.object(cfg, "BASE_DIR", tmp_path):
        resp = client.get("/api/report/latest?refresh=1")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["status"] == "success"
    assert data["dry_run"] is True
    assert "7-Day Mini-Chart" in data["html_content"]
    assert "CareerPilot AI Daily Report" in data["html_content"]

    resp_html = client.get("/")
    assert resp_html.status_code == 200
    page = resp_html.data.decode("utf-8")
    assert 'id="tab-report"' in page
    assert 'id="dailyReportFrame"' in page
    assert 'id="themeToggleBtn"' in page
    assert "toggleDarkMode()" in page


def test_report_node_send_email_flag_respects_dry_run(tmp_path):
    db_path = str(tmp_path / "report_node.db")
    DatabaseManager(db_path)
    base_state = {
        "run_id": "run_test_rep",
        "start_time": 0.0,
        "raw_jobs": [],
        "filtered_jobs": [],
        "scored_jobs": [],
        "staged_approvals": [],
        "applied_jobs": [],
        "emailed_jobs": [],
        "pdf_drip_sent": [],
        "errors": [],
        "logs": [],
    }

    with patch.object(cfg, "DB_PATH", db_path), \
         patch("services.report_service.ReportService.generate_daily_report", return_value={"html_content": "<html/>", "html_path": "x.html", "email_dispatched": False}) as mock_gen:
        generate_report_node({**base_state, "dry_run": True})
        assert mock_gen.call_args.kwargs["send_email"] is False
        assert mock_gen.call_args.kwargs["dry_run"] is True

        generate_report_node({**base_state, "dry_run": False})
        assert mock_gen.call_args.kwargs["send_email"] is True
        assert mock_gen.call_args.kwargs["dry_run"] is False


def test_report_service_includes_7day_mini_chart(tmp_path):
    db = DatabaseManager(str(tmp_path / "rep_chart.db"))
    db.update_daily_stats("2026-12-01", total_scraped=10, total_new=4, total_applied=1, total_emailed=0)
    db.update_daily_stats("2026-12-02", total_scraped=20, total_new=6, total_applied=2, total_emailed=1)

    svc = ReportService(db_manager=db, dry_run=True)
    svc.reports_dir = tmp_path / "reports"
    svc.reports_dir.mkdir(parents=True, exist_ok=True)
    rep = svc.generate_daily_report(date_str="2026-12-02", send_email=False, dry_run=True)

    assert "7-Day Mini-Chart" in rep["html_content"]
    assert "12-01" in rep["html_content"]
    assert "12-02" in rep["html_content"]


def test_tavily_job_scraper_and_engine_integration():
    # 1. Mock mode
    mock_scraper = TavilyJobScraper(mock_mode=True)
    mock_jobs = mock_scraper.run_safe(max_jobs=5)
    assert len(mock_jobs) == 1
    assert mock_jobs[0]["portal"] == "tavily"

    # 2. Unconfigured key -> safe protected_unavailable status
    live_scraper = TavilyJobScraper(mock_mode=False)
    with patch.object(cfg, "TAVILY_API_KEY", ""):
        res_empty = live_scraper.run_safe(max_jobs=5)
    assert res_empty == []
    assert live_scraper.last_status == "protected_unavailable"

    # 3. Mocked TavilyClient -> normalizes search results
    fake_client = MagicMock()
    fake_client.search.return_value = {
        "results": [
            {
                "title": "Python AI Engineer - Acme",
                "url": "https://boards.greenhouse.io/acme/jobs/777?utm_source=tavily",
                "content": "Build RAG and LangGraph agents with Python.",
            }
        ]
    }
    fake_tavily_mod = SimpleNamespace(TavilyClient=MagicMock(return_value=fake_client))
    with patch.object(cfg, "TAVILY_API_KEY", "tvly-test-key"), \
         patch.dict(sys.modules, {"tavily": fake_tavily_mod}):
        live_jobs = live_scraper.run_safe(max_jobs=5)
    assert len(live_jobs) == 1
    assert live_jobs[0]["job_url"] == "https://boards.greenhouse.io/acme/jobs/777"
    assert live_jobs[0]["portal"] == "tavily"

    # 4. ScraperEngine preserves 7 portals by default in mock_mode, 8 when include_tavily=True
    eng_default = ScraperEngine(mock_mode=True)
    assert "tavily" not in eng_default.scrapers
    assert len(eng_default.scrapers) == 7

    eng_tavily = ScraperEngine(mock_mode=True, include_tavily=True)
    assert "tavily" in eng_tavily.scrapers
    assert len(eng_tavily.scrapers) == 8


def test_env_search_keywords_and_deliverable_files_present():
    assert hasattr(cfg, "SEARCH_KEYWORDS") and isinstance(cfg.SEARCH_KEYWORDS, list)
    assert hasattr(cfg, "SEARCH_LOCATIONS") and isinstance(cfg.SEARCH_LOCATIONS, list)

    for rel_path in [
        ".env.template",
        ".github/workflows/daily_agent.yml",
        "render.yaml",
        "TECHNICAL_REPORT.md",
    ]:
        p = BASE_DIR / rel_path
        assert p.exists(), f"Expected deliverable file missing: {rel_path}"

    template_text = (BASE_DIR / ".env.template").read_text(encoding="utf-8")
    assert "GEMINI_API_KEY=your_gemini_api_key_here" in template_text
    assert "SEARCH_KEYWORDS=" in template_text
    assert "DRY_RUN=True" in template_text
