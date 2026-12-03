# Autohire.ai (CareerPilot AI) — Technical Report

**Project:** Autonomous AI Job Application Agent  
**Candidate:** Manoj Kumar Mandal (`manojkumarmandal1111@gmail.com`)  
**Stack:** Python 3.12 · LangGraph (`StateGraph` + `SqliteSaver`) · Google Gemini · SQLite (WAL) · Flask + SSE · Playwright  

---

## 1. Problem Statement
Entry-level AI/ML and Python engineers spend 4–6 hours daily searching fragmented job boards, filtering irrelevant or senior-only listings, tailoring application payloads, discovering recruiter contacts, and tracking follow-ups. **Autohire.ai (CareerPilot AI)** solves this end-to-end as a stateful, scheduled, safety-gated multi-agent pipeline with human-in-the-loop approval and full SQLite auditability.

---

## 2. System Architecture & Design Decisions

### 2.1 LangGraph Orchestration (`agent/graph.py`)
The pipeline is modeled as a stateful directed graph (`StateGraph(AgentState)`) persisted across runs using `langgraph-checkpoint-sqlite` (`SqliteSaver` backed by `database/checkpoints.db`) and stable `thread_id` tracking:

1. `load_memory` → synthesizes recent daily summaries, previously applied hashes, and emailed recipients from SQLite.
2. `scrape` → runs isolated multi-portal scrapers (`remoteok`, `weworkremotely`, `internshala`, `wellfound`, `linkedin`, `naukri`, `ats`, and optional `tavily`) with cross-portal deduplication.
3. `filter` → 7-stage funnel (SHA-256 deduplication, keyword blacklist, Java-heavy filter, role/tech whitelist, seniority exclusion, location filter, NLP skills-gap detector).
4. Conditional edge `should_continue_after_filter` → skips scoring/approval/apply if 0 new jobs pass filtering and jumps straight to `inbox_monitor` → `drip`.
5. `score` → batched Gemini structured evaluation with transient circuit breaker, heuristic fallback, and optional `sentence-transformers` semantic similarity.
6. `stage_approvals` → stages jobs scoring `>= 7.0` into SQLite `approval_queue` and retrieves eligible candidate-approved items.
7. `apply` → enforces double-apply protection (`can_apply`), human approval verification, atomic execution claims (`approval_execution_claims`), and Playwright/ATS handlers (`dry_run=True` halts before external actions).
8. `email` → stages/dispatches personalized cold emails only for independently verified HR contacts.
9. `inbox_monitor` → IMAP reply classification (`positive_reply`, `hard_bounce`, `auto_reply`, `rejection`).
10. `drip` → stages sequential CSV/PDF recruiter outreach within daily caps.
11. `save_memory` → persists daily summaries locally (skipping Mem0 cloud sync during `dry_run=True`).
12. `report` → writes `logs/reports/daily_report_YYYY-MM-DD.html` (with embedded 7-day trend mini-chart) and emails it when `dry_run=False`.

### 2.2 Safety & Concurrency Guarantees
- **Mandatory Dual Safety Gate:** `DRY_RUN=True` and `REQUIRE_HUMAN_APPROVAL=True` prevent live form submissions, SMTP dispatches, DNS MX probing, and Mem0 cloud writes during testing.
- **SQLite WAL Mode + Busy Timeout:** 14 relational tables with `UNIQUE` constraints, foreign keys, `PRAGMA journal_mode=WAL`, and `PRAGMA busy_timeout=30000` prevent Windows lock contention.
- **Atomic Execution Claims:** `approval_execution_claims` and `email_execution_claims` guarantee at-most-once live execution per approved queue item.

---

## 3. LLM Prompt Design (`services/scoring_service.py`)

### 3.1 Batched Job Scoring Prompt
All filtered jobs are serialized into a single JSON array payload containing `job_id`, `title`, `company`, `location`, `experience`, and truncated `description` alongside the candidate's verified 3-tier skills (`Proficient=1.0`, `Intermediate=0.7`, `Learning=0.3`), education, and real projects.  
The prompt enforces:
- Zero hallucination of unverified qualifications.
- Strict JSON array output matching a fixed schema (`match_score`, `skills_match_ratio`, `matched_skills`, `missing_skills`, `education_compatibility`, `experience_compatibility`, `explanation`, `recommendation`, `skills_gap_analysis`).
- Markdown code-fence stripping (`_extract_json_string`) and strict per-item schema validation (`_validate_gemini_score_entry`), ensuring missing or malformed items never fabricate `"gemini"` scores.

### 3.2 Personalized Cold Email Prompt
Generates a 3-paragraph outreach pitch referencing only verified candidate projects (*EduNexora AI*, *Customer Purchase Analysis*, *AI-Powered Attendance Management*) and verified rankings, with a deterministic truth-preserving fallback template if Gemini is unavailable.

---

## 4. Challenges Encountered & Resolutions

1. **LangGraph SQLite Checkpointer Missing in `.venv`:**  
   `langgraph-checkpoint-sqlite` was present globally but missing from `.venv` and `requirements.txt`, causing `ModuleNotFoundError: No module named 'langgraph.checkpoint.sqlite'`. Resolved by installing `langgraph-checkpoint-sqlite==3.1.3` into `.venv` and pinning `langgraph-checkpoint-sqlite>=3.0.0,<4.0.0` in `requirements.txt`.
2. **Gemini `503 UNAVAILABLE` Retry Amplification & Score Labeling:**  
   Batch 503 failures previously triggered N additional single-job retry loops and copied heuristic scores into `llm_score`. Added a per-run transient circuit breaker, capped exponential backoff with proportional jitter, fixed `self.api_cache` initialization (`self.db`), and separated `llm_score` (`None` on fallback) from `heuristic_score`.
3. **Missing `sentence-transformers` & Honest Hybrid Weights:**  
   Updated `EmbeddingService` to expose explicit `available`, `fallback_reason`, and `get_effective_weights()` (`primary_weight=1.0, embedding_weight=0.0` when disabled) without falsely reporting hybrid scoring as active.
4. **Approval Queue Stale Test Fixtures & `REJECT_NO_HASH`:**  
   Historical test rows in `approval_queue` lacked URLs or dropped `reference_id` in `stage_approvals_node.py`, causing `REJECT_NO_HASH`. Standardized `job_hash` propagation from `FilterService` through `StageApprovalsNode` and `ApplyNode`, deduplicated `enqueue_for_approval`, and filtered stale/invalid items safely without deleting historical records.
5. **Protected Portal Reporting (`Wellfound` & `Naukri`):**  
   Anti-bot/access-denied pages are respected without bypass; added `last_status = "protected_unavailable"` so `ScraperEngine` and `scrape_jobs_node` report active vs. unavailable portals accurately.
6. **Dashboard `UnboundLocalError` & Missing `thread_id`:**  
   Fixed over-indented `db = get_db()` in `api_update_application_status`, removed unused test import, and passed `config={"configurable": {"thread_id": ...}}` with per-run UUID generation and checkpoint resumption in `_execute_agent_workflow`.

---

## 5. Verification Results (Dry-Run & Isolated Test Suites)
- **End-to-End Dry-Run (`python main.py --dry-run`):** Scraped `25` raw listings (`24` unique), filtered `6`, scored `6`, staged `1` new approval item, safely simulated `10` queued items (`0` live submissions, `0` SMTP emails), and generated `logs/reports/daily_report_2026-12-02.html`.
- **Isolated Verification Suites (Temp SQLite DBs & Mocks):**
  - `tests/test_dashboard_fixes.py`, `tests/test_pipeline_fixes.py`, `tests/test_approval_execution_claims.py`, `tests/test_email_execution_claims.py`: **26/26 passed**.
  - `tests/test_scrapers.py`: **4/4 passed**.
  - `tests/test_filter_service.py`: **11/11 passed**.

---

## 6. Future Improvements
- Add spaCy/transformer-based semantic JD filtering in `FilterService` (F2 bonus) alongside keyword rules.
- Install `sentence-transformers` in `.venv` for local offline vector scoring in environments with sufficient disk/RAM.
- Expand direct Greenhouse/Lever/Ashby company board targets and ATS form-field coverage for additional portals.
