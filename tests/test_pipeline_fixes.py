"""
tests/test_pipeline_fixes.py — Isolated Verification Suite for Pipeline Fixes
============================================================================
Uses temporary SQLite databases and mocked external services ONLY.
Never modifies database/tracker.db or runs the live automation workflow.
"""

import builtins
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import config as cfg
from database.db_manager import DatabaseManager
from services.apply_service import ApplyService
from services.embedding_service import EmbeddingService
from services.filter_service import FilterService
from services.memory_service import MemoryService
from services.report_service import ReportService
from services.scoring_service import ScoringService
from scrapers.base_scraper import BaseScraper
from scrapers.scraper_engine import ScraperEngine
from agent.nodes.apply_node import apply_jobs_node
from agent.nodes.memory_node import save_memory_node
from agent.nodes.score_node import score_jobs_node
from agent.nodes.scrape_node import scrape_jobs_node
from agent.nodes.stage_approvals_node import stage_approvals_node


def _make_temp_db(tmp_path: Path, name: str = "test_isolated.db") -> DatabaseManager:
    db_path = tmp_path / name
    return DatabaseManager(str(db_path))


def _sample_jobs(count: int = 3):
    jobs = []
    for i in range(count):
        url = f"https://boards.greenhouse.io/acme/jobs/{1000 + i}"
        jobs.append(
            {
                "title": f"Python AI Engineer {i}",
                "company": f"Acme AI {i}",
                "location": "Remote",
                "job_url": url,
                "url": url,
                "portal": "ats",
                "experience": "0-2 years",
                "description": "Build Python, RAG, LangGraph, and FastAPI services.",
            }
        )
    return jobs


# ── Issue 1: Gemini 503 Circuit Breaker, Validation & Honest Labeling ────────


def test_gemini_503_circuit_breaker_and_honest_heuristic_labeling(tmp_path):
    db = _make_temp_db(tmp_path)
    jobs = _sample_jobs(4)
    for j in jobs:
        db.add_job(j)

    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = RuntimeError(
        "503 UNAVAILABLE. This model is currently experiencing high demand."
    )

    service = ScoringService(db_manager=db, api_key="test-key-12345678", mock_mode=False)
    service._client = mock_client
    service.max_retries = 2
    service.backoff_factor = 0.01
    service.delay_between_calls = 0

    with patch("services.scoring_service.time.sleep"):
        scored = service.score_jobs(jobs, persist_to_db=True)

    # Circuit breaker stops after the single batch retry exhaustion (2 calls),
    # instead of retrying 4 more single-job loops (would have been 10 calls).
    assert mock_client.models.generate_content.call_count == 2
    assert len(scored) == 4

    for item in scored:
        assert item["is_ai_generated"] is False
        assert item["scoring_engine"] == "heuristic_fallback"
        assert item["llm_score"] is None
        assert isinstance(item["heuristic_score"], float)
        persisted = db.get_job_score(item["job_hash"])
        assert persisted is not None
        assert persisted["llm_score"] is None


def test_score_node_does_not_label_heuristic_as_llm(tmp_path):
    db = _make_temp_db(tmp_path)
    jobs = _sample_jobs(2)
    for j in jobs:
        db.add_job(j)

    with patch.object(cfg, "DB_PATH", str(db.db_path)), \
         patch.object(cfg, "MOCK_MODE", True):
        out = score_jobs_node({"filtered_jobs": jobs, "mock_mode": True, "dry_run": True, "stats": {}})

    assert out["stats"]["ai_scored_count"] == 0
    assert out["stats"]["heuristic_scored_count"] == 2
    assert out["stats"]["avg_llm_score"] is None
    assert out["stats"]["avg_heuristic_score"] is not None
    assert "Avg LLM" not in out["logs"][0]
    assert "Avg Heuristic" in out["logs"][0]


def test_gemini_batch_strict_validation_rejects_omitted_items(tmp_path):
    db = _make_temp_db(tmp_path)
    jobs = _sample_jobs(2)

    # Gemini returns only job_id=0 and omits job_id=1
    partial_json = json.dumps([
        {
            "job_id": 0,
            "match_score": 8.6,
            "skills_match_ratio": 0.8,
            "matched_skills": ["Python", "RAG"],
            "missing_skills": [],
            "explanation": "Strong match.",
        }
    ])
    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = SimpleNamespace(text=partial_json)

    service = ScoringService(db_manager=db, api_key="test-key-12345678", mock_mode=False)
    service._client = mock_client
    service.delay_between_calls = 0

    indexed = service._batch_score_with_gemini_indexed(jobs, service._get_candidate_context())
    assert 0 in indexed
    assert indexed[0]["is_ai_generated"] is True
    assert indexed[0]["relevance_score"] == 8.6
    # Omitted job 1 must NOT be fabricated as a 6.0 Gemini score
    assert 1 not in indexed


# ── Issue 2: Embedding Dependency & Transparent Weights ──────────────────────


def test_requirements_declares_sentence_transformers():
    req_text = (BASE_DIR / "requirements.txt").read_text(encoding="utf-8")
    assert "sentence-transformers" in req_text


def test_embedding_unavailable_reports_disabled_and_correct_weights():
    emb = EmbeddingService(enabled=True)
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "sentence_transformers":
            raise ModuleNotFoundError("No module named 'sentence_transformers'", name="sentence_transformers")
        return real_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=fake_import):
        assert emb.is_available() is False

    status = emb.get_status()
    assert status["available"] is False
    assert status["hybrid_active"] is False
    assert status["primary_weight"] == 1.0
    assert status["embedding_weight"] == 0.0
    assert "sentence_transformers" in (status["reason"] or "")

    assert emb.combine_scores(7.5, None) == 7.5


def test_embedding_active_weights_when_model_loaded():
    emb = EmbeddingService(enabled=True, llm_weight=0.7, embedding_weight=0.3)
    emb._model = MagicMock()
    emb._model_initialized = True
    emb.available = True
    emb.fallback_reason = None

    weights = emb.get_effective_weights()
    assert weights["hybrid_active"] is True
    assert weights["primary_weight"] == 0.7
    assert weights["embedding_weight"] == 0.3
    assert emb.combine_scores(8.0, 6.0) == 7.4


# ── Issue 3: Approval Queue Discrepancy & Eligibility ────────────────────────


def test_stage_approvals_distinguishes_new_vs_previous_and_skips_stale_records(tmp_path):
    db = _make_temp_db(tmp_path)

    # 1. Legitimate previously approved real job
    real_url = "https://boards.greenhouse.io/figma/jobs/999111"
    real_hash = db.make_job_hash(real_url)
    db.add_job({
        "job_url": real_url,
        "title": "AI Systems Engineer",
        "company": "Figma",
        "portal": "ats",
    })
    real_qid = db.enqueue_for_approval(
        item_type="job_application",
        reference_id=real_hash,
        title="AI Systems Engineer",
        company="Figma",
        details="Score: 8.5/10",
        preview_payload={"job_url": real_url, "portal": "ats", "title": "AI Systems Engineer", "company": "Figma"},
        score=8.5,
    )
    db.decide_approval(real_qid, "approved")

    # 2. Broken record missing URL (origin of REJECT_NO_HASH)
    broken_qid = db.enqueue_for_approval(
        item_type="job_application",
        reference_id="test_m12_approval_ref",
        title="Senior AI Agent Engineer",
        company="DeepMind Technologies",
        details="Broken payload",
        preview_payload={"portal": "direct", "score": 9.5},
        score=9.5,
    )
    db.decide_approval(broken_qid, "approved")

    # 3. Stale synthetic test record (example.com)
    stale_qid = db.enqueue_for_approval(
        item_type="job_application",
        reference_id=db.make_job_hash("https://example.com/apply/12345"),
        title="Lead Agentic AI Architect",
        company="Autonomous Systems Corp",
        details="Stale fixture",
        preview_payload={"job_url": "https://example.com/apply/12345", "portal": "remoteok"},
        score=9.5,
    )
    db.decide_approval(stale_qid, "approved")

    # 4. Already applied job should not re-enter approved_jobs
    applied_url = "https://boards.greenhouse.io/gitlab/jobs/777"
    applied_hash = db.make_job_hash(applied_url)
    db.add_job({"job_url": applied_url, "title": "ML Dev", "company": "GitLab", "portal": "ats"})
    db.update_application_status(applied_hash, "applied", "Already applied")
    applied_qid = db.enqueue_for_approval(
        item_type="job_application",
        reference_id=applied_hash,
        title="ML Dev",
        company="GitLab",
        details="Score: 8.0/10",
        preview_payload={"job_url": applied_url, "portal": "ats", "job_hash": applied_hash},
        score=8.0,
    )
    db.decide_approval(applied_qid, "approved")

    # 5. Newly scored job in current run
    new_url = "https://boards.greenhouse.io/linear/jobs/555"
    new_hash = db.make_job_hash(new_url)
    scored_jobs = [{
        "title": "Backend AI Engineer",
        "company": "Linear",
        "job_url": new_url,
        "url": new_url,
        "job_hash": new_hash,
        "portal": "ats",
        "relevance_score": 8.4,
        "matched_skills": ["Python", "RAG"],
    }]

    with patch.object(cfg, "DB_PATH", str(db.db_path)):
        out = stage_approvals_node({
            "scored_jobs": scored_jobs,
            "mock_mode": False,
            "dry_run": True,
            "stats": {},
        })

    # Newly staged = 1; eligible previously approved = only real_qid; 3 skipped (not deleted)
    assert len(out["staged_approvals"]) == 1
    assert len(out["approved_jobs"]) == 1
    assert out["approved_jobs"][0]["queue_id"] == real_qid
    assert out["approved_jobs"][0]["job_hash"] == real_hash
    assert out["stats"]["skipped_approved_count"] == 3

    # Ensure zero historical rows were deleted
    with db._get_conn() as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM approval_queue").fetchone()[0]
    assert cnt == 5


# ── Issue 4: Missing Job Hash & Duplicate Protection ─────────────────────────


def test_filter_attaches_consistent_hash_and_apply_rejects_missing_hash(tmp_path):
    db = _make_temp_db(tmp_path)
    filter_svc = FilterService(db_manager=db)

    url = "https://boards.greenhouse.io/acme/jobs/4242"
    passed, rejected = filter_svc.run_pipeline([
        {
            "title": "Python AI Engineer",
            "company": "Acme",
            "location": "Remote",
            "job_url": url,
            "description": "Python, RAG, LangGraph, FastAPI.",
        },
        {
            "title": "No URL Role",
            "company": "Acme",
            "location": "Remote",
            "job_url": "",
            "description": "Python, RAG.",
        },
    ])

    assert len(passed) == 1
    assert passed[0]["job_hash"] == db.make_job_hash(url)
    assert len(rejected) == 1
    assert "REJECT_NO_URL" in rejected[0]["rejection_reason"]

    apply_svc = ApplyService(db_manager=db, dry_run=True, require_approval=True)
    ok_empty, reason_empty = apply_svc.can_apply("")
    assert ok_empty is False
    assert reason_empty.startswith("REJECT_NO_HASH")

    ok_bad, reason_bad = apply_svc.can_apply("bad hash!")
    assert ok_bad is False
    assert reason_bad.startswith("REJECT_NO_HASH")

    # apply_jobs_node also blocks missing hash cleanly without crashing
    with patch.object(cfg, "DB_PATH", str(db.db_path)):
        node_out = apply_jobs_node({
            "dry_run": True,
            "require_human_approval": True,
            "approved_jobs": [{"queue_id": 999, "title": "Broken Role", "company": "BrokenCo"}],
            "stats": {},
        })
    assert node_out["applied_jobs"][0]["status"] == "blocked"
    assert node_out["applied_jobs"][0]["reason"].startswith("REJECT_NO_HASH")


def test_duplicate_application_protection(tmp_path):
    db = _make_temp_db(tmp_path)
    apply_svc = ApplyService(db_manager=db, dry_run=True, require_approval=True)
    url = "https://boards.greenhouse.io/acme/jobs/8888"
    job_hash = db.make_job_hash(url)

    db.add_job({"job_url": url, "title": "AI Engineer", "company": "Acme", "portal": "ats"})
    db.update_application_status(job_hash, "applied", "Submitted")

    allowed, reason = apply_svc.can_apply(job_hash)
    assert allowed is False
    assert reason.startswith("REJECT_ALREADY_APPLIED")


# ── Issue 5: Dry-Run Safety (No Mem0 Cloud, No MX/SMTP, No Playwright) ───────


def test_dry_run_skips_mem0_cloud_and_cold_email_mx_lookups(tmp_path):
    db = _make_temp_db(tmp_path)
    cache_file = tmp_path / "mem0_cache.json"

    mem = MemoryService(db_manager=db, cache_path=str(cache_file), dry_run=True)
    with patch.object(cfg, "USE_MEM0", True), \
         patch.object(mem, "_sync_to_mem0_cloud") as mock_cloud:
        summary = mem.save_daily_summary(
            run_id="run_dry_test",
            date_str="2026-12-02",
            metrics={"total_scraped": 5, "passed_filters": 2, "scored": 2},
        )
    mock_cloud.assert_not_called()
    assert summary["dry_run"] is True
    assert "[DRY-RUN]" in summary["summary_text"]

    # ApplyService in dry_run=True must NOT trigger route_unsupported_to_cold_email / EmailFinder
    url = "https://remoteok.com/remote-jobs/test-dry-999"
    job_hash = db.make_job_hash(url)
    db.add_job({"job_url": url, "title": "AI Dev", "company": "RemoteCo", "portal": "remoteok"})
    qid = db.enqueue_for_approval(
        item_type="job_application",
        reference_id=job_hash,
        title="AI Dev",
        company="RemoteCo",
        details="Test",
        preview_payload={"job_url": url, "portal": "remoteok", "job_hash": job_hash},
        score=8.5,
    )
    db.decide_approval(qid, "approved")

    apply_svc = ApplyService(db_manager=db, dry_run=True, require_approval=True)
    with patch.object(apply_svc, "route_unsupported_to_cold_email") as mock_route:
        res = apply_svc.apply_to_job(
            {"job_hash": job_hash, "title": "AI Dev", "company": "RemoteCo", "job_url": url, "portal": "remoteok"},
            queue_id=qid,
        )
    mock_route.assert_not_called()
    assert res["status"] == "dry_run_preview"
    assert res["dry_run"] is True

    # ReportService in dry_run=True generates HTML/JSON locally without sending email
    report_svc = ReportService(db_manager=db, dry_run=True)
    report_svc.reports_dir = tmp_path / "reports"
    report_svc.reports_dir.mkdir(parents=True, exist_ok=True)
    with patch("services.report_service.EmailSender") as mock_sender:
        rep = report_svc.generate_daily_report(date_str="2026-12-02", send_email=True, dry_run=True)
    mock_sender.assert_not_called()
    assert rep["email_dispatched"] is False
    assert Path(rep["html_path"]).exists()


# ── Issue 6: Scraper Partial Failure & Protected Portal Reporting ────────────


def test_scraper_engine_and_node_report_protected_portals_accurately():
    class ActiveScraper(BaseScraper):
        def scrape(self, max_jobs: int = 10):
            return [
                self.normalize_job(
                    title="Python Engineer",
                    company="OpenCo",
                    location="Remote",
                    job_url="https://remoteok.com/jobs/1",
                    description="Python and FastAPI",
                )
            ]

        def get_mock_jobs(self, count: int = 5):
            return self.scrape(count)

    class ProtectedScraper(BaseScraper):
        def scrape(self, max_jobs: int = 10):
            self.last_status = "protected_unavailable"
            self.last_status_reason = "site_protection_challenge (access denied)"
            return []

        def get_mock_jobs(self, count: int = 5):
            return []

    class FailingScraper(BaseScraper):
        def scrape(self, max_jobs: int = 10):
            raise ConnectionError("timeout")

        def get_mock_jobs(self, count: int = 5):
            return []

    engine = ScraperEngine(mock_mode=False)
    engine.scrapers = {
        "remoteok": ActiveScraper("remoteok"),
        "wellfound": ProtectedScraper("wellfound"),
        "naukri": ProtectedScraper("naukri"),
        "ats": FailingScraper("ats"),
    }

    res = engine.run_all(max_jobs_per_portal=5)
    assert res["successful_portals"] == ["remoteok"]
    assert res["unavailable_portals"] == ["wellfound", "naukri"]
    assert res["failed_portals"] == ["ats"]
    assert res["portal_stats"]["wellfound"]["status"] == "PROTECTED / UNAVAILABLE"
    assert res["portal_stats"]["naukri"]["status"] == "PROTECTED / UNAVAILABLE"
    assert res["portal_stats"]["ats"]["status"] == "failed"

    with patch("agent.nodes.scrape_node.ScraperEngine", return_value=engine):
        node_out = scrape_jobs_node({"dry_run": True, "mock_mode": False, "stats": {}})

    assert node_out["stats"]["successful_portals"] == ["remoteok"]
    assert node_out["stats"]["unavailable_portals"] == ["wellfound", "naukri"]
    assert node_out["stats"]["failed_portals"] == ["ats"]
    assert "1/4 active portals" in node_out["logs"][0]
    assert "wellfound, naukri" in node_out["logs"][0]
