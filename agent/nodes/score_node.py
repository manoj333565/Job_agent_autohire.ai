"""
agent/nodes/score_node.py — LLM Job Scoring Node (F3)
=====================================================
Scores filtered opportunities using Gemini Flash with structured schema,
weighted candidate skill tiers (Proficient=1.0, Intermediate=0.7, Learning=0.3),
and persists score records in SQLite.
"""

import logging
from typing import Dict, Any
from agent.state import AgentState
import config as cfg
from database.db_manager import DatabaseManager
from services.profile_service import ProfileService
from services.scoring_service import ScoringService

logger = logging.getLogger("CareerPilot.Nodes.Score")


def score_jobs_node(state: AgentState) -> Dict[str, Any]:
    """
    Score all filtered jobs and rank them descending by relevance score.
    """
    filtered_jobs = state.get("filtered_jobs", [])
    if not filtered_jobs:
        logger.info("[ScoreNode] No filtered jobs to score.")
        return {
            "scored_jobs": [],
            "logs": ["No new jobs passed filtering; scoring skipped."]
        }

    logger.info(f"[ScoreNode] Scoring {len(filtered_jobs)} filtered opportunities...")

    db = DatabaseManager(cfg.DB_PATH)
    profile_service = ProfileService(db)
    dry_run = state.get("dry_run", True)
    mock_mode = state.get("mock_mode")
    if mock_mode is None:
        mock_mode = getattr(cfg, "MOCK_MODE", False) or not bool(cfg.GEMINI_API_KEY)

    scoring_service = ScoringService(
        db_manager=db,
        profile_service=profile_service,
        api_key=cfg.GEMINI_API_KEY,
        model_name=cfg.GEMINI_MODEL,
        mock_mode=mock_mode
    )

    scored_jobs = scoring_service.score_jobs(filtered_jobs, persist_to_db=True)

    top_score = scored_jobs[0]["relevance_score"] if scored_jobs else 0.0
    avg_score = round(sum(j["relevance_score"] for j in scored_jobs) / len(scored_jobs), 2) if scored_jobs else 0.0

    valid_embs = [j.get("embedding_score") for j in scored_jobs if j.get("embedding_score") is not None]
    avg_embedding = round(sum(valid_embs) / len(valid_embs), 2) if valid_embs else None

    ai_jobs = [j for j in scored_jobs if j.get("is_ai_generated") and j.get("llm_score") is not None]
    heur_jobs = [j for j in scored_jobs if not j.get("is_ai_generated")]
    avg_llm = round(sum(j["llm_score"] for j in ai_jobs) / len(ai_jobs), 2) if ai_jobs else None
    avg_heuristic = round(
        sum(j.get("heuristic_score", j.get("primary_score", j["relevance_score"])) for j in heur_jobs) / len(heur_jobs),
        2,
    ) if heur_jobs else None
    hybrid_active = any(j.get("hybrid_scoring_active") for j in scored_jobs)

    detail_parts = []
    if avg_llm is not None:
        detail_parts.append(f"Avg LLM: {avg_llm}/10 ({len(ai_jobs)} jobs)")
    if avg_heuristic is not None:
        detail_parts.append(f"Avg Heuristic: {avg_heuristic}/10 ({len(heur_jobs)} jobs)")
    if avg_embedding is not None:
        detail_parts.append(f"Avg Emb: {avg_embedding}/10")
    else:
        detail_parts.append("Hybrid Embedding: disabled")

    log_entry = (
        f"Scored {len(scored_jobs)} jobs. Top match: {top_score}/10, Average: {avg_score}/10 "
        f"({', '.join(detail_parts)})."
    )
    logger.info(f"[ScoreNode] {log_entry}")

    return {
        "scored_jobs": scored_jobs,
        "logs": [log_entry],
        "stats": {
            **state.get("stats", {}),
            "scored_count": len(scored_jobs),
            "ai_scored_count": len(ai_jobs),
            "heuristic_scored_count": len(heur_jobs),
            "hybrid_scoring_active": hybrid_active,
            "top_score": top_score,
            "average_score": avg_score,
            "avg_embedding_score": avg_embedding,
            "avg_llm_score": avg_llm,
            "avg_heuristic_score": avg_heuristic,
        }
    }
