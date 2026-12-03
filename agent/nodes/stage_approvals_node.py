
"""
agent/nodes/stage_approvals_node.py — Human Approval Staging Safety Gate (F4 Safety)
====================================================================================
Enforces mandatory human-in-the-loop oversight before any application submission
or external communication. Enqueues qualified jobs into SQLite `approval_queue`.
"""

import logging
from typing import Dict, Any
from agent.state import AgentState
import config as cfg
from database.db_manager import DatabaseManager

logger = logging.getLogger("CareerPilot.Nodes.StageApprovals")

_SYNTHETIC_TEST_COMPANIES = {
    "TestCompany",
    "Safety Corp",
    "ApproveCo",
    "FailCo",
    "Autonomous Systems Corp",
}


def _evaluate_approved_item_eligibility(
    db: DatabaseManager,
    item: Dict[str, Any],
    candidate_job: Dict[str, Any],
    mock_mode: bool,
) -> tuple[bool, str]:
    """
    Validate whether a candidate-approved queue item is legitimately eligible
    for execution without deleting or mutating historical records.
    """
    job_hash = (candidate_job.get("job_hash") or "").strip()
    job_url = (candidate_job.get("job_url") or candidate_job.get("url") or "").strip()
    ref_id = (item.get("reference_id") or "").strip()
    company = (candidate_job.get("company") or "").strip()

    if not db.is_valid_job_hash(job_hash):
        return False, "invalid_or_missing_job_hash"

    if not job_url or not job_url.lower().startswith(("http://", "https://")):
        return False, "missing_or_invalid_job_url"

    with db._get_conn() as conn:
        app_row = conn.execute(
            "SELECT status FROM applications WHERE job_hash = ?",
            (job_hash,),
        ).fetchone()

    if app_row and (app_row["status"] or "").lower() in (
        "applied",
        "interview",
        "offered",
        "rejected_by_company",
    ):
        return False, f"already_{app_row['status'].lower()}"

    if not mock_mode:
        lower_url = job_url.lower()
        is_test_domain = any(d in lower_url for d in ("example.com", "localhost", ".test"))
        is_test_ref = ref_id.startswith(("test_", "safety_hash_", "hash_"))
        is_test_company = company in _SYNTHETIC_TEST_COMPANIES and app_row is None
        if is_test_domain or is_test_ref or is_test_company:
            return False, "stale_or_synthetic_test_record"

    return True, "eligible"


def stage_approvals_node(state: AgentState) -> Dict[str, Any]:
    """
    Stage qualified jobs into the approval queue for human review,
    and fetch previously approved jobs ready for execution.
    """
    scored_jobs = state.get("scored_jobs", [])
    threshold = cfg.MATCH_SCORE_THRESHOLD
    mock_mode = bool(state.get("mock_mode", getattr(cfg, "MOCK_MODE", False)))

    logger.info(
        f"[StageApprovalsNode] Enforcing human-approval safety gate "
        f"(Threshold: {threshold}/10)..."
    )

    db = DatabaseManager(cfg.DB_PATH)
    staged_items = []
    already_queued_ids = []

    # 1. Enqueue newly scored jobs meeting threshold into approval queue
    for job in scored_jobs:
        score = job.get("relevance_score", 0.0)

        if score >= threshold:
            job_url = (job.get("job_url") or job.get("url") or "").strip()
            job_hash = (job.get("job_hash") or db.make_job_hash(job_url)).strip()
            if not db.is_valid_job_hash(job_hash):
                logger.warning(
                    "[StageApprovalsNode] Skipping staging for '%s': missing valid job_hash/URL.",
                    job.get("title", "Untitled Job"),
                )
                continue

            title = job.get("title", "Untitled Job")
            company = job.get("company", "Confidential")

            llm_sc = job.get("llm_score")
            heur_sc = job.get("heuristic_score")
            emb_sc = job.get("embedding_score")
            score_breakdown = f"Score: {score}/10"
            if llm_sc is not None:
                score_breakdown += f" (LLM: {llm_sc}"
                if emb_sc is not None:
                    score_breakdown += f" | Emb: {emb_sc}"
                score_breakdown += ")"
            elif heur_sc is not None:
                score_breakdown += f" (Heuristic: {heur_sc})"

            details = (
                f"{score_breakdown} | Matched: "
                f"{', '.join(job.get('matched_skills', [])[:4])}"
            )

            try:
                existing_id = db.get_active_approval_id("job_application", job_hash)
                if existing_id is not None:
                    already_queued_ids.append(existing_id)
                    logger.info(
                        f"[ALREADY_QUEUED] '{title}' at {company} -> existing Queue ID {existing_id}"
                    )
                    continue

                payload_to_save = {**job, "job_hash": job_hash}
                queue_id = db.enqueue_for_approval(
                    item_type="job_application",
                    reference_id=job_hash,
                    title=title,
                    company=company,
                    details=details,
                    preview_payload=payload_to_save,
                    score=score
                )

                if queue_id:
                    staged_items.append({
                        **payload_to_save,
                        "queue_id": queue_id
                    })

                    logger.info(
                        f"[STAGED NEW] '{title}' at {company} "
                        f"(Score: {score}) -> Queue ID {queue_id}"
                    )

            except Exception as e:
                logger.debug(
                    f"[StageApprovalsNode] Item already staged "
                    f"or queue conflict: {e}"
                )

    # 2. Retrieve ONLY eligible previously approved job applications.
    # Cold emails and other approval types must never enter
    # the application workflow.
    approved_queue_items = db.get_approval_queue(
        status="approved",
        limit=cfg.MAX_APPLICATIONS_PER_DAY,
        item_type="job_application",
        execution_status="not_started"
    )

    approved_jobs = []
    skipped_items = []

    for item in approved_queue_items:
        # Reject cold emails and all other approval types.
        if item.get("item_type") != "job_application":
            continue

        queue_id = item.get("id") or item.get("queue_id")
        preview_payload = item.get("preview_payload")

        # Reject invalid or missing job payloads.
        if not isinstance(preview_payload, dict):
            logger.warning(
                "[StageApprovalsNode] Skipping invalid job approval payload. Queue ID: %s",
                queue_id,
            )
            skipped_items.append({"queue_id": queue_id, "reason": "invalid_preview_payload"})
            continue

        resolved_hash = (preview_payload.get("job_hash") or item.get("reference_id") or "").strip()
        resolved_title = (
            preview_payload.get("title")
            or preview_payload.get("job_title")
            or item.get("title")
            or "Untitled Job"
        )
        resolved_company = (
            preview_payload.get("company")
            or preview_payload.get("company_name")
            or item.get("company")
            or "Confidential"
        )
        resolved_url = (preview_payload.get("job_url") or preview_payload.get("url") or "").strip()

        candidate_job = {
            **preview_payload,
            "job_hash": resolved_hash,
            "title": resolved_title,
            "company": resolved_company,
            "job_url": resolved_url,
            "url": resolved_url,
            "queue_id": queue_id,
            "reference_id": item.get("reference_id"),
            "approved_at": item.get("decided_at"),
            "queued_at": item.get("created_at"),
        }

        eligible, reason = _evaluate_approved_item_eligibility(
            db, item, candidate_job, mock_mode=mock_mode
        )
        if not eligible:
            skipped_items.append({"queue_id": queue_id, "reason": reason, "title": resolved_title})
            continue

        approved_jobs.append(candidate_job)

    if skipped_items:
        logger.info(
            "[StageApprovalsNode] Skipped %s ineligible/stale approved queue items (preserved in DB): %s",
            len(skipped_items),
            [(s["queue_id"], s["reason"]) for s in skipped_items],
        )

    newly_staged_ids = [s.get("queue_id") for s in staged_items]
    ready_ids = [j.get("queue_id") for j in approved_jobs]

    # 3. Generate clear execution summary separating newly staged vs previously approved items.
    summary_log = (
        f"Newly staged {len(staged_items)} jobs (Queue IDs: {newly_staged_ids}; "
        f"{len(already_queued_ids)} already queued). "
        f"{len(approved_jobs)} previously candidate-approved jobs ready for execution "
        f"(Queue IDs: {ready_ids}; {len(skipped_items)} stale/ineligible skipped)."
    )

    logger.info(f"[StageApprovalsNode] {summary_log}")

    return {
        "staged_approvals": staged_items,
        "approved_jobs": approved_jobs,
        "logs": [summary_log],
        "stats": {
            **state.get("stats", {}),
            "staged_for_approval": len(staged_items),
            "newly_staged_queue_ids": newly_staged_ids,
            "already_queued_ids": already_queued_ids,
            "approved_ready_count": len(approved_jobs),
            "previously_approved_queue_ids": ready_ids,
            "skipped_approved_count": len(skipped_items),
        }
    }
