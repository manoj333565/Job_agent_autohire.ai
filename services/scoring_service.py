"""
services/scoring_service.py — Production-Grade Google Gemini AI Engine & Intelligent Scoring (F3)
==================================================================================================
Handles:
  - Google Gemini 3.1 Flash Lite integration with multi-model fallback (3.1-flash-lite, 3.5-flash-lite, 3.8-flash)
  - Exponential backoff retry with jitter for temporary 429 (ResourceExhausted) and 503 (ServerError) errors
  - Strict request timeout and API quota rate-limit awareness
  - Sanitized logging with zero credential disclosure
  - Intelligent structured job evaluation:
      * Technical skill match (required vs preferred)
      * Education compatibility (B.Tech CSE from Satya Sai Engineering College)
      * Experience requirements (fresher / entry-level 0-2 yrs alignment)
      * Job description relevance and candidate skills gap analysis
  - Personalized recruiter cold-email pitch generation (Gemini + truth-preserving deterministic fallback)
  - Resilient deterministic heuristic fallback engine guaranteeing complete structured output in offline/sandboxed mode
  - Automated SQLite persistence to `job_scores` and `applications` tables
"""

import os
import re
import html
import json
import time
import random
import hashlib
import logging
from typing import List, Dict, Any, Optional

import config as cfg

logger = logging.getLogger("CareerPilot.ScoringService")

MAX_BACKOFF_SECONDS = 30.0


class TransientGeminiError(RuntimeError):
    """Raised when Gemini fails across retries due to transient 503/429/timeout errors."""


def compute_url_hash(url: str) -> str:
    """Return deterministic SHA-256 job hash matching database schema."""
    from database.db_manager import DatabaseManager
    return DatabaseManager.make_job_hash(url)


def resolve_job_hash(job: Dict[str, Any]) -> str:
    """
    Resolve a consistent SHA-256 job hash from an existing valid hash or job URL.
    Never invents a colliding title-only hash when the URL is missing.
    """
    existing = job.get("job_hash")
    if isinstance(existing, str) and existing.strip():
        return existing.strip()
    url = (job.get("job_url") or job.get("url") or "").strip()
    return compute_url_hash(url) if url else ""


def mask_key(key: str) -> str:
    """Mask sensitive API keys for safe logging."""
    if not key or len(key) < 8:
        return "[UNCONFIGURED]"
    return f"{key[:4]}...{key[-3:]}"


class ScoringService:
    """
    Production-Grade LLM & Heuristic Job Scoring & Outreach Generation Engine.
    """

    def __init__(
        self,
        db_manager=None,
        profile_service=None,
        api_key: Optional[str] = None,
        model_name: Optional[str] = None,
        mock_mode: bool = False
    ):
        self.db = db_manager
        self.profile_service = profile_service
        self.api_key = (api_key or cfg.GEMINI_API_KEY or "").strip()
        self.model_name = (model_name or cfg.GEMINI_MODEL or "gemini-3.1-flash-lite").strip()
        self.mock_mode = mock_mode or not bool(self.api_key)

        self.max_retries = getattr(cfg, "GEMINI_MAX_RETRIES", 3)
        self.timeout_seconds = getattr(cfg, "GEMINI_TIMEOUT_SECONDS", 20.0)
        self.backoff_factor = getattr(cfg, "GEMINI_BACKOFF_FACTOR", 1.5)
        self.delay_between_calls = getattr(cfg, "GEMINI_DELAY_BETWEEN_CALLS", 5)
        self.fallback_models = getattr(cfg, "GEMINI_FALLBACK_MODELS", ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-3.8-flash"])

        self._last_call_timestamp: float = 0.0
        self._transient_circuit_open: bool = False

        # Lazy init Google GenAI Client
        self._client = None
        if not self.mock_mode and self.api_key:
            try:
                from google import genai
                self._client = genai.Client(api_key=self.api_key)
                logger.info(
                    f"[ScoringService] Initialized Google GenAI Client with model '{self.model_name}' "
                    f"(Key: {mask_key(self.api_key)}, Timeout: {self.timeout_seconds}s, MaxRetries: {self.max_retries})"
                )
            except Exception as e:
                logger.warning(f"[ScoringService] Could not initialize Gemini client: {e}. Defaulting to heuristic fallback.")
                self.mock_mode = True

        # Modular Embedding Semantic Similarity Scorer (F3 Bonus)
        from services.embedding_service import EmbeddingService
        self.embedding_service = EmbeddingService(
            model_name=getattr(cfg, "EMBEDDING_MODEL_NAME", "all-MiniLM-L6-v2"),
            enabled=getattr(cfg, "EMBEDDING_SCORING_ENABLED", True),
            embedding_weight=getattr(cfg, "EMBEDDING_WEIGHT", 0.3),
            llm_weight=getattr(cfg, "LLM_WEIGHT", 0.7)
        )

        # API Response Cache for Gemini calls and prompt generations
        try:
            from services.api_cache_service import ApiCacheService
            self.api_cache = ApiCacheService(self.db) if self.db else None
        except Exception:
            self.api_cache = None

    # ------------------------------------------------------------------
    # Rate Limiting & Quota Awareness
    # ------------------------------------------------------------------

    def _enforce_quota_delay(self):
        """Enforce delay between calls to respect API rate limits."""
        elapsed = time.time() - self._last_call_timestamp
        if elapsed < self.delay_between_calls and self._last_call_timestamp > 0:
            wait_time = self.delay_between_calls - elapsed
            logger.debug(f"[ScoringService] Rate-limit pacing: sleeping {wait_time:.1f}s before next Gemini call.")
            time.sleep(wait_time)
        self._last_call_timestamp = time.time()

    # ------------------------------------------------------------------
    # Context Retrieval
    # ------------------------------------------------------------------

    def _get_candidate_context(self) -> Dict[str, Any]:
        """Fetch verified candidate profile context for scoring prompts."""
        if self.profile_service:
            try:
                return self.profile_service.get_candidate_context_for_scoring()
            except Exception as e:
                logger.warning(f"[ScoringService] Error loading context from ProfileService: {e}")

        # Fallback profile context matching verified user_profile.json & resume
        raw_profile = cfg.load_user_profile() or {}
        raw_vs = raw_profile.get("verified_skills", {}) if isinstance(raw_profile, dict) else {}
        return {
            "candidate_identity": {
                "name": "Manoj Kumar Mandal",
                "email": "manojkumarmandal1111@gmail.com",
                "phone": "+91 8404970494",
                "education": "Btech (Hon’s) Computer Science and Engineering - CGPA 8.01/10",
                "college": "Satya Sai Engineering College Balasore, Odisha",
                "location": "India (Remote / Hybrid / On-Site)"
            },
            "verified_skills_by_proficiency": {
                "Proficient": list(raw_vs.get("proficient") or ["RAG", "Agentic AI", "Vector Databases"]),
                "Intermediate": list(raw_vs.get("intermediate") or ["LangChain", "LangGraph", "Hugging Face / Transformers", "FastAPI"]),
                "Learning": list(raw_vs.get("learning") or ["Docker", "PyTorch", "TensorFlow"]),
            },
            "historical_resume_skills": raw_profile.get("resume_qualifications", {}) if isinstance(raw_profile, dict) else {},
            "projects": [
                {
                    "name": "EduNexora AI – Intelligent Student Performance Prediction System",
                    "tech": "Python, Streamlit, Scikit-learn, Random Forest, SHAP, SQLite",
                    "highlights": "Achieved 96% accuracy, automated performance dashboard, SHAP explainable AI"
                },
                {
                    "name": "Customer Purchase and Shopping Behavior Analysis",
                    "tech": "Python, Pandas, SQL(PostgreSQL), Power BI, Jupyter Notebook",
                    "highlights": "Analyzed 3900 customer records, cleaned and preprocessed data, Power BI dashboard"
                },
                {
                    "name": "AI-Powered Attendance Management System",
                    "tech": "Python, NumPy, Pandas, MySQL, OpenCV, LBPH Face Recognition",
                    "highlights": "Real-time face recognition with OpenCV and LBPH, secure database integration"
                }
            ],
            "certifications_achievements": [
                "GeeksForGeeks: Campus Ambassador (June 2024 - June 2025)",
                "GeeksforGeeks Coding Rank: institute Rank 1 (Top Performer)",
                "LeetCode Profile: 250+ problems solved",
                "Oracle Cloud Infrastructure Generative AI Professional certified",
                "McKinsey.org Forward Program Certificate",
                "IBM python for Data Science, AI and Development Certified"
            ],
            "target_preferences": {
                "target_roles": ["AI Engineer", "Machine Learning Engineer", "Generative AI Engineer", "Python Developer", "Data Scientist", "NLP Engineer"],
                "preferred_locations": ["Remote", "Work from Home", "Bangalore", "Pune", "Hyderabad", "Noida", "India"],
                "matching_threshold": cfg.MATCH_SCORE_THRESHOLD
            }
        }

    # ------------------------------------------------------------------
    # Public Scoring API
    # ------------------------------------------------------------------

    def _finalize_scored_job(
        self,
        scored: Dict[str, Any],
        emb_sc: Optional[float],
    ) -> Dict[str, Any]:
        """
        Attach embedding score, effective weights, and combined final score without
        ever mislabeling heuristic fallback scores as LLM-generated scores.
        """
        is_ai = bool(scored.get("is_ai_generated"))
        primary_sc = float(scored.get("match_score") or scored.get("relevance_score", 0.0))
        primary_sc = max(0.0, min(10.0, round(primary_sc, 1)))

        scored["primary_score"] = primary_sc
        scored["llm_score"] = primary_sc if is_ai else None
        scored["heuristic_score"] = None if is_ai else primary_sc
        scored["scoring_engine"] = "gemini" if is_ai else "heuristic_fallback"
        scored["embedding_score"] = round(emb_sc, 1) if emb_sc is not None else None

        final_sc = self.embedding_service.combine_scores(primary_sc, emb_sc)
        scored["final_score"] = final_sc
        scored["relevance_score"] = final_sc
        scored["match_score"] = final_sc
        scored["hybrid_scoring_active"] = emb_sc is not None
        scored["scoring_weights"] = (
            self.embedding_service.get_effective_weights()
            if emb_sc is not None
            else {
                "hybrid_active": False,
                "primary_weight": 1.0,
                "embedding_weight": 0.0,
                "reason": self.embedding_service.fallback_reason or "embedding_unavailable",
            }
        )

        if final_sc >= 8.0:
            scored["recommendation"] = "STRONG_APPLY"
        elif final_sc >= cfg.MATCH_SCORE_THRESHOLD:
            scored["recommendation"] = "APPLY"
        elif final_sc >= 5.0:
            scored["recommendation"] = "CONSIDER"
        else:
            scored["recommendation"] = "SKIP"

        return scored

    def score_jobs(
        self,
        jobs: List[Dict[str, Any]],
        persist_to_db: bool = True
    ) -> List[Dict[str, Any]]:
        """
        Score a list of normalized jobs, rank them descending by relevance score,
        and optionally persist results to SQLite.
        """
        if not jobs:
            return []

        candidate_context = self._get_candidate_context()
        self._transient_circuit_open = False
        logger.info(f"[ScoringService] Initiating scoring for {len(jobs)} jobs (Mock/Heuristic Mode: {self.mock_mode})...")

        gemini_by_index: Dict[int, Dict[str, Any]] = {}

        if not self.mock_mode and self._client:
            try:
                gemini_by_index = self._batch_score_with_gemini_indexed(jobs, candidate_context)
            except TransientGeminiError as e:
                self._transient_circuit_open = True
                logger.warning(
                    f"[ScoringService] Gemini transiently unavailable ({e}). "
                    f"Tripping circuit breaker for this run and using heuristic fallback."
                )
            except Exception as e:
                logger.warning(
                    f"[ScoringService] Batch Gemini scoring failed ({e}). "
                    f"Falling back cleanly per job."
                )

        scored_jobs: List[Dict[str, Any]] = []
        for idx, job in enumerate(jobs):
            if idx in gemini_by_index:
                scored_jobs.append(gemini_by_index[idx])
                continue

            if self._transient_circuit_open or self.mock_mode or not self._client:
                job_hash = resolve_job_hash(job)
                scored_jobs.append(self._heuristic_fallback_score(job, candidate_context, job_hash))
            else:
                scored_jobs.append(self._score_primary_single_job(job, candidate_context))

        emb_scores = self.embedding_service.compute_similarity_scores(jobs, candidate_context)
        for scored, emb_sc in zip(scored_jobs, emb_scores):
            self._finalize_scored_job(scored, emb_sc)

        # Sort jobs descending by relevance_score (which holds final_score)
        scored_jobs.sort(key=lambda x: x.get("relevance_score", 0.0), reverse=True)

        # Persist to database if enabled
        if persist_to_db and self.db:
            self._persist_scores_to_db(scored_jobs)

        ai_count = sum(1 for j in scored_jobs if j.get("is_ai_generated"))
        heur_count = len(scored_jobs) - ai_count
        hybrid_active = any(j.get("hybrid_scoring_active") for j in scored_jobs)
        logger.info(
            f"[ScoringService] Scored {len(scored_jobs)} jobs "
            f"(Gemini: {ai_count}, Heuristic: {heur_count}, HybridEmbedding: {hybrid_active})."
        )
        return scored_jobs

    def _score_primary_single_job(
        self,
        job: Dict[str, Any],
        candidate_context: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Score a single job using Gemini if available and circuit is closed, else heuristic fallback."""
        job_hash = resolve_job_hash(job)
        if not self.mock_mode and self._client and not self._transient_circuit_open:
            try:
                indexed = self._batch_score_with_gemini_indexed([job], candidate_context)
                if 0 in indexed:
                    return indexed[0]
            except TransientGeminiError as e:
                self._transient_circuit_open = True
                logger.warning(f"[ScoringService] Single-job Gemini call hit transient error: {e}. Using heuristic fallback.")
            except Exception as e:
                logger.debug(f"[ScoringService] Individual Gemini scoring exception: {e}")

        return self._heuristic_fallback_score(job, candidate_context, job_hash)

    def score_single_job(
        self,
        job: Dict[str, Any],
        candidate_context: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Score an individual job listing with heuristic fallback and semantic embedding."""
        ctx = candidate_context or self._get_candidate_context()
        scored = self._score_primary_single_job(job, ctx)
        emb_sc = self.embedding_service.compute_single_similarity(job, ctx)
        return self._finalize_scored_job(scored, emb_sc)

    # Convenience alias
    score_job = score_single_job

    # ------------------------------------------------------------------
    # Gemini Invocation with Multi-Model Fallback & Backoff
    # ------------------------------------------------------------------

    def _generate_content_with_timeout(self, model_cand: str, prompt: str) -> Any:
        """Invoke Gemini generate_content with configured HTTP timeout when supported."""
        try:
            from google.genai import types
            http_opts = types.HttpOptions(timeout=int(max(1.0, float(self.timeout_seconds)) * 1000))
            gen_cfg = types.GenerateContentConfig(http_options=http_opts)
            return self._client.models.generate_content(
                model=model_cand,
                contents=prompt,
                config=gen_cfg,
            )
        except TypeError:
            return self._client.models.generate_content(
                model=model_cand,
                contents=prompt,
            )

    def _call_gemini_with_retry(self, prompt: str) -> str:
        """
        Execute request against Gemini with capped exponential backoff + jitter and model progression fallback.
        Catches 429 (quota), 503 (demand spikes), timeouts, and 404 (deprecated model endpoints).
        """
        self._enforce_quota_delay()

        models_to_try = [self.model_name]
        for m in self.fallback_models:
            if m not in models_to_try:
                models_to_try.append(m)

        last_error = None
        saw_transient_error = False

        for model_cand in models_to_try:
            logger.debug(f"[ScoringService] Attempting generation with model candidate: '{model_cand}'")
            delay = max(0.5, float(self.backoff_factor))

            for attempt in range(1, self.max_retries + 1):
                try:
                    logger.debug(f"[ScoringService] Model '{model_cand}' - Attempt {attempt}/{self.max_retries}...")
                    response = self._generate_content_with_timeout(model_cand, prompt)
                    text = (getattr(response, "text", None) or "").strip()
                    if text:
                        return text
                    last_error = ValueError("Empty response text from Gemini")
                    saw_transient_error = True
                except Exception as e:
                    last_error = e
                    err_msg = str(e).lower()
                    # If 404 model not found, switch immediately to next candidate model
                    if "404" in err_msg or "not_found" in err_msg:
                        logger.warning(f"[ScoringService] Model '{model_cand}' not available (404). Switching candidate...")
                        break

                    is_retryable = any(
                        k in err_msg
                        for k in ["429", "503", "quota", "resource_exhausted", "unavailable", "timeout", "deadline", "service unavailable"]
                    )
                    if is_retryable:
                        saw_transient_error = True
                    if is_retryable and attempt < self.max_retries:
                        base_delay = min(MAX_BACKOFF_SECONDS, delay)
                        sleep_s = base_delay * random.uniform(0.5, 1.5)
                        logger.warning(
                            f"[ScoringService] Model '{model_cand}' attempt {attempt}/{self.max_retries} failed "
                            f"({type(e).__name__}). Retrying in {sleep_s:.1f}s..."
                        )
                        time.sleep(sleep_s)
                        delay = min(MAX_BACKOFF_SECONDS, delay * 2.0)
                    else:
                        logger.warning(
                            f"[ScoringService] Model '{model_cand}' attempt {attempt}/{self.max_retries} failed: {type(e).__name__}"
                        )
                        break

        msg = f"All Gemini models exhausted after retries. Last error: {last_error}"
        if saw_transient_error:
            raise TransientGeminiError(msg)
        raise RuntimeError(msg)

    # ------------------------------------------------------------------
    # Batch Gemini Scoring Prompt & Parser
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_gemini_score_entry(score_data: Any) -> Optional[float]:
        """Validate structured Gemini score payload and return clamped score or None if invalid."""
        if not isinstance(score_data, dict):
            return None
        raw_score = score_data.get("match_score")
        if raw_score is None:
            raw_score = score_data.get("relevance_score")
        if raw_score is None or isinstance(raw_score, bool):
            return None
        try:
            val = float(raw_score)
        except (TypeError, ValueError):
            return None
        if val != val:  # NaN check
            return None
        return max(0.0, min(10.0, round(val, 1)))

    def _batch_score_with_gemini_indexed(
        self,
        jobs: List[Dict[str, Any]],
        candidate_context: Dict[str, Any]
    ) -> Dict[int, Dict[str, Any]]:
        """
        Execute batched structured scoring via Gemini with response caching and strict schema validation.
        Returns a mapping {job_index: validated_scored_job_dict}. Missing or malformed items are omitted
        so callers fall back honestly instead of fabricating Gemini scores.
        """
        cache_params = {
            "model": self.model_name,
            "jobs": [
                {
                    "hash": resolve_job_hash(j),
                    "title": j.get("title", ""),
                    "company": j.get("company", ""),
                    "desc": (j.get("description") or "")[:600],
                }
                for j in jobs
            ],
            "skills": candidate_context.get("verified_skills_by_proficiency", {}),
        }

        raw_text = None
        if self.api_cache:
            cached = self.api_cache.get("gemini/batch_score", cache_params, source="gemini")
            if isinstance(cached, dict) and isinstance(cached.get("raw_text"), str):
                raw_text = cached["raw_text"]

        if raw_text is None:
            prompt = self._build_gemini_prompt(jobs, candidate_context)
            raw_text = self._call_gemini_with_retry(prompt)

        clean_json_str = self._extract_json_string(raw_text)
        score_entries = json.loads(clean_json_str)
        if not isinstance(score_entries, list):
            raise ValueError(f"Expected JSON array from Gemini, got {type(score_entries).__name__}")

        score_map: Dict[int, Dict[str, Any]] = {}
        for fallback_idx, item in enumerate(score_entries):
            if not isinstance(item, dict):
                continue
            raw_id = item.get("job_id", fallback_idx)
            try:
                norm_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if 0 <= norm_id < len(jobs):
                score_map[norm_id] = item

        validated_jobs: Dict[int, Dict[str, Any]] = {}
        for i, job in enumerate(jobs):
            score_data = score_map.get(i)
            rel_score = self._validate_gemini_score_entry(score_data)
            if rel_score is None:
                logger.warning(
                    f"[ScoringService] Invalid or missing Gemini entry for job index {i} "
                    f"('{job.get('title', '')}'); excluding from Gemini results."
                )
                continue

            job_hash = resolve_job_hash(job)

            edu_comp = score_data.get("education_compatibility")
            if not isinstance(edu_comp, dict):
                edu_comp = {
                    "compatible": bool(edu_comp) if edu_comp is not None else True,
                    "level": "High" if edu_comp else "Moderate",
                    "details": "B.Tech in Computer Science and Engineering is compatible."
                }

            exp_comp = score_data.get("experience_compatibility")
            if not isinstance(exp_comp, dict):
                exp_comp = {
                    "compatible": bool(score_data.get("experience_match", True)),
                    "level": "Entry-Level",
                    "details": "Evaluated against 0-2 years candidate profile."
                }

            matched_skills = score_data.get("matched_skills")
            if not isinstance(matched_skills, list):
                matched_skills = []
            missing_skills = score_data.get("missing_skills")
            if not isinstance(missing_skills, list):
                missing_skills = []

            try:
                skills_ratio = max(0.0, min(1.0, float(score_data.get("skills_match_ratio", 0.5))))
            except (TypeError, ValueError):
                skills_ratio = 0.5

            explanation = score_data.get("explanation") or score_data.get("reasoning") or "Evaluated by Gemini AI Engine."
            recommendation = score_data.get("recommendation") or ("APPLY" if rel_score >= cfg.MATCH_SCORE_THRESHOLD else "SKIP")

            scored_job = dict(job)
            scored_job["job_hash"] = job_hash
            scored_job["relevance_score"] = rel_score
            scored_job["match_score"] = rel_score
            scored_job["skills_match_ratio"] = skills_ratio
            scored_job["experience_match"] = bool(exp_comp.get("compatible", True))
            scored_job["location_match"] = bool(score_data.get("location_match", True))
            scored_job["matched_skills"] = matched_skills
            scored_job["missing_skills"] = missing_skills
            scored_job["required_skills_match"] = score_data.get("required_skills_match", matched_skills)
            scored_job["preferred_skills_match"] = score_data.get("preferred_skills_match", [])
            scored_job["education_compatibility"] = edu_comp
            scored_job["experience_compatibility"] = exp_comp
            scored_job["explanation"] = explanation
            scored_job["reasoning"] = explanation
            scored_job["recommendation"] = recommendation
            scored_job["skills_gap_analysis"] = score_data.get("skills_gap_analysis", f"Missing skills: {', '.join(missing_skills[:5])}")
            scored_job["raw_gemini_response"] = raw_text[:2000]
            scored_job["scoring_engine"] = "gemini"
            scored_job["is_ai_generated"] = True
            validated_jobs[i] = scored_job

        if self.api_cache and len(validated_jobs) == len(jobs) and validated_jobs:
            self.api_cache.set("gemini/batch_score", cache_params, {"raw_text": raw_text}, source="gemini", ttl_seconds=43200)

        return validated_jobs

    def _batch_score_with_gemini(
        self,
        jobs: List[Dict[str, Any]],
        candidate_context: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        """Execute batched structured scoring via Gemini and return validated entries in order."""
        indexed = self._batch_score_with_gemini_indexed(jobs, candidate_context)
        return [indexed[i] for i in sorted(indexed.keys())]

    def _build_gemini_prompt(self, jobs: List[Dict[str, Any]], candidate_context: Dict[str, Any]) -> str:
        """Construct a rigorous prompt enforcing structured JSON evaluation without hallucinations."""
        identity = candidate_context.get("candidate_identity", {})
        verified_skills = candidate_context.get("verified_skills_by_proficiency", {})
        proficient = verified_skills.get("Proficient", [])
        intermediate = verified_skills.get("Intermediate", [])
        learning = verified_skills.get("Learning", [])

        jobs_brief = []
        for i, j in enumerate(jobs):
            jobs_brief.append({
                "job_id": i,
                "title": j.get("title", ""),
                "company": j.get("company", ""),
                "location": j.get("location", ""),
                "experience": j.get("experience", ""),
                "description": j.get("description", "")[:1200]
            })

        prompt = f"""
You are an expert AI Technical Hiring Manager evaluating job listings for the candidate described below.
CRITICAL RULE: NEVER invent, hallucinate, or assume candidate qualifications, degrees, or skills not explicitly present in the candidate profile.

CANDIDATE VERIFIED PROFILE:
- Name: {identity.get('name', 'Manoj Kumar Mandal')}
- Education: {identity.get('education', 'Btech (Hon’s) Computer Science and Engineering - CGPA 8.01/10')}
- College: {identity.get('college', 'Satya Sai Engineering College Balasore, Odisha')}
- Experience: Recent Graduate / Fresher (0-2 years equivalent, hands-on production project experience)
- Proficient Skills (Weight 1.0): {', '.join(proficient)}
- Intermediate Skills (Weight 0.7): {', '.join(intermediate)}
- Learning Skills (Weight 0.3): {', '.join(learning)}
- Achievements: GeeksforGeeks institute Rank 1, LeetCode 250+ problems solved, Oracle Cloud GenAI Certified.

EVALUATION INSTRUCTIONS:
1. match_score / relevance_score (0.0 to 10.0): Calculate overall fit. Heavily weight Proficient skills and Intermediate skills.
2. skills_match_ratio (0.0 to 1.0): Ratio of required skills possessed.
3. matched_skills: Array of technical skills the candidate has that the job requires.
4. missing_skills: Array of technical skills the job requires that the candidate lacks.
5. required_skills_match: Subset of matched skills that represent core must-haves for this role.
6. preferred_skills_match: Subset of matched skills that represent bonus/nice-to-have skills.
7. education_compatibility: Object with "compatible" (bool), "level" ("High"|"Moderate"|"Low"), and "details" (str).
8. experience_compatibility: Object with "compatible" (bool), "level" ("Entry-Level"|"Mid-Level"|"Senior"), and "details" (str).
9. explanation: Detailed 2-3 sentence technical justification.
10. recommendation: One of "STRONG_APPLY" (>=8.0), "APPLY" (7.0-7.9), "CONSIDER" (5.0-6.9), "SKIP" (<5.0).
11. skills_gap_analysis: Concise summary of what skills the candidate would need to learn for full readiness.

JOBS TO EVALUATE:
{json.dumps(jobs_brief, indent=2)}

OUTPUT FORMAT:
Respond with a strict JSON array of objects only. No markdown fences outside the JSON.
Schema example:
[
  {{
    "job_id": 0,
    "match_score": 8.5,
    "relevance_score": 8.5,
    "skills_match_ratio": 0.8,
    "location_match": true,
    "matched_skills": ["Python", "Machine Learning", "FastAPI"],
    "missing_skills": ["AWS"],
    "required_skills_match": ["Python", "Machine Learning"],
    "preferred_skills_match": ["FastAPI"],
    "education_compatibility": {{
      "compatible": true,
      "level": "High",
      "details": "B.Tech CSE satisfies computer science degree requirement."
    }},
    "experience_compatibility": {{
      "compatible": true,
      "level": "Entry-Level",
      "details": "Role accepts freshers and junior engineers (0-2 years)."
    }},
    "explanation": "Strong alignment with candidate's Python, ML, and FastAPI experience.",
    "recommendation": "STRONG_APPLY",
    "skills_gap_analysis": "Minor cloud tooling (AWS) gap can be bridged quickly."
  }}
]
"""
        return prompt

    def _extract_json_string(self, raw_text: str) -> str:
        """Strip markdown fences and whitespace from LLM output."""
        text = raw_text.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            text = "\n".join(lines).strip()
        # Regex search for first [ and last ]
        start = text.find("[")
        end = text.rfind("]")
        if start != -1 and end != -1 and end > start:
            return text[start:end+1]
        return text

    # ------------------------------------------------------------------
    # Deterministic Heuristic Fallback Scorer (Matches Structured Schema)
    # ------------------------------------------------------------------

    def _heuristic_fallback_score(
        self,
        job: Dict[str, Any],
        candidate_context: Dict[str, Any],
        job_hash: str
    ) -> Dict[str, Any]:
        """
        Deterministic, weighted heuristic scorer when Gemini is offline or in mock mode.
        Produces the full structured schema including education, experience, gaps, and recommendations.
        """
        title = (job.get("title") or "").lower()
        desc = (job.get("description") or "").lower()
        exp_str = (job.get("experience") or "").lower()
        loc_str = (job.get("location") or "").lower()
        combined = f"{title} {desc}"

        verified = candidate_context.get("verified_skills_by_proficiency", {})
        proficient_skills = [s.lower() for s in verified.get("Proficient", ["rag", "agentic ai", "vector databases", "python", "sql", "machine learning"])]
        intermediate_skills = [s.lower() for s in verified.get("Intermediate", ["langchain", "langgraph", "fastapi", "scikit-learn", "opencv"])]
        learning_skills = [s.lower() for s in verified.get("Learning", ["docker", "pytorch", "tensorflow"])]

        matched = []
        required_matched = []
        preferred_matched = []
        weighted_score = 0.0
        max_possible = 0.0

        # Check Proficient skills (Weight 1.0)
        for s in proficient_skills:
            max_possible += 1.0
            if s in combined:
                matched.append(s.title())
                required_matched.append(s.title())
                weighted_score += 1.0

        # Check Intermediate skills (Weight 0.7)
        for s in intermediate_skills:
            max_possible += 0.7
            if s in combined:
                matched.append(s.title())
                preferred_matched.append(s.title())
                weighted_score += 0.7

        # Check Learning skills (Weight 0.3)
        for s in learning_skills:
            max_possible += 0.3
            if s in combined:
                matched.append(s.title())
                preferred_matched.append(s.title())
                weighted_score += 0.3

        # Base technical checks
        for b in ["python", "sql", "machine learning", "deep learning", "nlp", "ai"]:
            if b in combined and b.title() not in matched:
                matched.append(b.title())
                required_matched.append(b.title())

        # Experience compatibility check
        is_senior = bool(re.search(r"\b(3\+?\s*years?|4\+?\s*years?|5\+?\s*years?|senior|lead|principal)\b", f"{combined} {exp_str}"))
        exp_compatible = not is_senior
        exp_comp = {
            "compatible": exp_compatible,
            "level": "Senior" if is_senior else "Entry-Level",
            "details": "Requires 3+ years / senior level" if is_senior else "Compatible with 0-2 years / entry-level candidate background."
        }

        # Education compatibility check (B.Tech in CSE)
        edu_comp = {
            "compatible": True,
            "level": "High",
            "details": "Candidate's B.Tech in Computer Science and Engineering (Satya Sai Engineering College) satisfies degree requirements."
        }

        # Location compatibility check
        location_match = True
        disallowed_locs = ["tokyo", "japan", "germany", "berlin", "london", "sydney"]
        if any(d in loc_str for d in disallowed_locs) and "remote" not in loc_str:
            location_match = False

        # Target role alignment
        target_roles = [r.lower() for r in candidate_context.get("target_preferences", {}).get("target_roles", [])]
        role_aligned = any(r in title for r in target_roles) or any(k in title for k in ["python", "ai", "ml", "data"])

        # Compute final relevance score (0.0 to 10.0 scale)
        base_relevance = 4.0

        if role_aligned:
            base_relevance += 2.0
        base_relevance += min(3.8, weighted_score * 0.8)

        if not exp_compatible:
            base_relevance -= 2.0
        if not location_match:
            base_relevance -= 2.5

        final_score = max(1.0, min(9.8, round(base_relevance, 1)))
        skills_ratio_val = round(min(1.0, len(matched) / 8.0), 2)

        # Missing skills identification
        missing = []
        all_skills_flat = proficient_skills + intermediate_skills + learning_skills
        for s in all_skills_flat:
            if s not in combined and s.title() not in matched:
                missing.append(s.title())

        # Recommendation determination
        if final_score >= 8.0:
            rec = "STRONG_APPLY"
        elif final_score >= cfg.MATCH_SCORE_THRESHOLD:
            rec = "APPLY"
        elif final_score >= 5.0:
            rec = "CONSIDER"
        else:
            rec = "SKIP"

        explanation = (
            f"Heuristic evaluation {final_score}/10 based on {len(matched)} matched skills "
            f"({', '.join(matched[:4]) or 'General AI/Python'}). Role alignment: {role_aligned}. "
            f"Experience compatibility: {exp_comp['details']}"
        )

        gap_analysis = (
            f"Candidate matches {len(matched)} key skills. High priority skills to expand: {', '.join(missing[:4])}."
        )

        scored_job = dict(job)
        scored_job["job_hash"] = job_hash
        scored_job["relevance_score"] = final_score
        scored_job["match_score"] = final_score
        scored_job["skills_match_ratio"] = skills_ratio_val
        scored_job["experience_match"] = exp_compatible
        scored_job["location_match"] = location_match
        scored_job["matched_skills"] = matched
        scored_job["missing_skills"] = missing[:8]
        scored_job["required_skills_match"] = required_matched
        scored_job["preferred_skills_match"] = preferred_matched
        scored_job["education_compatibility"] = edu_comp
        scored_job["experience_compatibility"] = exp_comp
        scored_job["explanation"] = explanation
        scored_job["reasoning"] = explanation
        scored_job["recommendation"] = rec
        scored_job["skills_gap_analysis"] = gap_analysis
        scored_job["raw_gemini_response"] = "heuristic_fallback_engine"
        scored_job["scoring_engine"] = "heuristic_fallback"
        scored_job["is_ai_generated"] = False

        return scored_job

    # ------------------------------------------------------------------
    # Intelligent Recruiter Email Generation (F4 / Cold Outreach)
    # ------------------------------------------------------------------

    def generate_recruiter_email(
        self,
        job: Dict[str, Any],
        candidate_context: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """
        Generate a highly personalized, professional cold email tailored to the target role
        and recipient HR contact. Never applies for the HR contact's own job title.
        STRICT TRUTH REQUIREMENT: Uses only verified profile & resume qualifications.
        """
        ctx = candidate_context or self._get_candidate_context()
        raw_profile = cfg.load_user_profile() or {}
        personal = raw_profile.get("personal", {}) if isinstance(raw_profile, dict) else {}
        edu = raw_profile.get("education", {}) if isinstance(raw_profile, dict) else {}
        identity = ctx.get("candidate_identity", {})

        cand_name = (personal.get("name") or identity.get("name") or "Manoj Kumar Mandal").strip()
        cand_email = (personal.get("email") or identity.get("email") or "manojkumarmandal1111@gmail.com").strip()
        cand_phone = (personal.get("phone") or identity.get("phone") or "+91-8404970494").strip()
        cand_degree = (edu.get("degree") or "B.Tech in Computer Science and Engineering").strip()
        cand_college = (edu.get("college") or identity.get("college") or "Satya Sai Engineering College Balasore, Odisha").strip()
        cand_year = str(edu.get("year") or "2026").strip()
        cand_cgpa = str(edu.get("cgpa") or "8.01/10").strip()
        github_url = (personal.get("github_url") or "https://github.com/manoj333565").strip()
        linkedin_url = (personal.get("linkedin_url") or "https://www.linkedin.com/in/manoj-kumar-59668527a/").strip()

        target_role = (
            job.get("target_role")
            or job.get("title")
            or job.get("job_title")
            or "AI/ML & Python Developer"
        ).strip()
        company_name = (job.get("company") or "your team").strip()
        recipient_name = (job.get("recipient_name") or "").strip()
        recipient_designation = (job.get("recipient_designation") or "").strip()
        desc = (job.get("description") or "")[:800]

        generic_names = {"", "hiring manager", "hiring team", "talent lead", "hr team", "recruiter"}
        has_named_recipient = recipient_name.lower() not in generic_names
        salutation = f"Hi {recipient_name}," if has_named_recipient else f"Hi {company_name} Hiring Team,"

        cache_params = {
            "company": company_name,
            "target_role": target_role,
            "recipient_name": recipient_name,
            "recipient_designation": recipient_designation,
            "desc": desc[:300],
            "skill_format_v": 2,
        }

        skill_groups = self._format_candidate_skill_groups(ctx, raw_profile)
        proficient_str = skill_groups["proficient_str"]
        intermediate_str = skill_groups["intermediate_str"]
        learning_str = skill_groups["learning_str"]
        resume_quals_str = skill_groups["resume_quals_str"]

        # Check API response cache first (scoped by individual recipient + designation + company + target role)
        if self.api_cache:
            cached_email = self.api_cache.get(
                "gemini/recruiter_email",
                cache_params,
                source="gemini"
            )
            if cached_email:
                return cached_email

        role_context_line = (
            f"Given your role as {recipient_designation} at {company_name}, I wanted to connect regarding entry-level {target_role} or internship opportunities on your team."
            if recipient_designation
            else f"I am reaching out to express my interest in entry-level {target_role} or internship opportunities at {company_name}."
        )
        clean_cgpa = cand_cgpa.replace("(CGPA)", "").replace("CGPA", "").strip()
        cgpa_label = f"CGPA: {clean_cgpa}" if clean_cgpa else "CGPA: 8.01/10"

        # 1. Try Gemini generation if available
        if not self.mock_mode and self._client:
            prompt = f"""
Write a concise, respectful 3-paragraph cold outreach email from the candidate to a specific HR/recruiting leader.
CRITICAL CONSTRAINT: Use ONLY the candidate's actual qualifications. Do NOT invent work experience, companies, or degrees.

CANDIDATE:
- Name: {cand_name}
- Email: {cand_email}
- Education: Final-year {cand_degree} ({cand_year}) at {cand_college} ({cand_cgpa})
- Group A — Verified Proficiency (ONLY assign proficiency labels to these):
  * Proficient: {proficient_str}
  * Intermediate: {intermediate_str}
  * Learning: {learning_str} (never claim expertise in Learning tier skills)
- Group B — Additional Skills Listed in Resume Qualifications (list separately WITHOUT inventing proficiency levels):
  * {resume_quals_str}
- Core Projects:
  1. EduNexora AI (96% accuracy AI student performance prediction with Python, Streamlit, Scikit-learn, Random Forest, SHAP explainable AI)
  2. Customer Purchase & Shopping Behavior Analysis (3,900 records analyzed with Python, Pandas, PostgreSQL, Power BI)
  3. AI-Powered Attendance Management System (Real-time face recognition with Python, OpenCV, LBPH, MySQL)
- Experience & Achievements: GeeksforGeeks Campus Ambassador Intern (June 2024–June 2025), GeeksforGeeks Institute Rank 1, LeetCode 250+ problems solved, Oracle Cloud GenAI Certified.
- Links: GitHub ({github_url}), LinkedIn ({linkedin_url})

RECIPIENT & TARGET:
- Recipient Name: {recipient_name or 'Hiring Team'}
- Recipient Designation: {recipient_designation or 'Recruiting Team'}
- Company: {company_name}
- Candidate Target Role Being Sought: {target_role}
- Additional Context: {desc}

REQUIREMENTS:
1. Address the recipient personally ("{salutation}"). Never apply for the recipient's own HR title ({recipient_designation}); pitch the candidate for "{target_role}".
2. Subject line: Clear and specific to {target_role} at {company_name} (include "{cand_name}").
3. Keep projects and skills strictly accurate. Present "Verified Proficiency" (Proficient / Intermediate / Learning) separately from "Additional Skills Listed in Resume Qualifications", and NEVER invent or assign proficiency levels to Group B resume skills. Include GitHub ({github_url}) and LinkedIn ({linkedin_url}), mention attached resume, and end with an explicit unsubscribe line ('To unsubscribe from future direct communications, reply with "Unsubscribe".').

OUTPUT FORMAT:
Respond with a strict JSON object:
{{
  "subject": "Subject line text",
  "body_text": "Plaintext email content with proper line breaks",
  "body_html": "<p>HTML styled version of the email</p>"
}}
"""
            try:
                raw = self._call_gemini_with_retry(prompt)
                clean_json = self._extract_json_string(raw)
                if clean_json.startswith("[") and clean_json.endswith("]"):
                    data = json.loads(clean_json)[0]
                else:
                    data = json.loads(clean_json)

                if data.get("subject") and data.get("body_text"):
                    b_text = data["body_text"]
                    b_html = data.get("body_html") or f"<p>{b_text.replace(chr(10), '<br>')}</p>"
                    if "unsubscribe" not in b_text.lower():
                        b_text = b_text.rstrip() + '\n\nTo unsubscribe from future direct communications, reply with "Unsubscribe".'
                    if "unsubscribe" not in b_html.lower():
                        b_html = b_html.rstrip() + '<p style="font-size:12px;color:#64748b;">To unsubscribe from future direct communications, reply with &quot;Unsubscribe&quot;.</p>'
                    result = {
                        "subject": data["subject"],
                        "body_text": b_text,
                        "body_html": b_html,
                        "is_ai_generated": True,
                        "model_used": self.model_name
                    }
                    if self.api_cache:
                        self.api_cache.set(
                            "gemini/recruiter_email",
                            cache_params,
                            result,
                            source="gemini",
                            ttl_seconds=86400
                        )
                    return result
            except Exception as e:
                logger.warning(f"[ScoringService] Gemini cold-email generation failed: {e}. Using deterministic fallback.")

        # 2. Deterministic Personalized Template Fallback (100% truth-preserving)
        subject = f"{target_role} Inquiry for {company_name} — {cand_name} (B.Tech CSE {cand_year})"
        body_text = f"""{salutation}

{role_context_line} I am a final-year {cand_degree} ({cand_year}) student at {cand_college} ({cgpa_label}), specializing in Machine Learning, Generative AI, NLP, and Python development.

In my recent projects, I built EduNexora AI (96% accuracy prediction platform using Python, Scikit-learn, Random Forest, SHAP, and Streamlit), Customer Purchase Analysis (3,900 records using PostgreSQL and Power BI), and an AI-Powered Attendance Management System (OpenCV, LBPH, MySQL). I also served as GeeksforGeeks Campus Ambassador (2024–2025), hold Institute Rank 1 on GeeksforGeeks with 250+ LeetCode problems solved, and am Oracle Cloud Generative AI Certified.

Verified Proficiency:
- Proficient: {proficient_str}
- Intermediate: {intermediate_str}
- Learning: {learning_str}

Additional Skills Listed in Resume Qualifications:
- {resume_quals_str}

My resume is attached for your review. I would appreciate the opportunity to connect regarding suitable entry-level or intern roles with the engineering team at {company_name}.

Best regards,
{cand_name}
{cand_email} | {cand_phone}
GitHub: {github_url}
LinkedIn: {linkedin_url}

To unsubscribe from future direct communications, reply with "Unsubscribe"."""

        esc = html.escape
        body_html = f"""<div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; color: #1e293b; line-height: 1.6; max-width: 600px;">
  <p>{esc(salutation)}</p>
  <p>{esc(role_context_line)} I am a final-year <strong>{esc(cand_degree)} ({esc(cand_year)})</strong> student at <em>{esc(cand_college)}</em> ({esc(cgpa_label)}), specializing in Machine Learning, Generative AI, NLP, and Python development.</p>
  <p>In my recent projects, I built <strong>EduNexora AI</strong> (96% accuracy using Python, Scikit-learn, Random Forest, SHAP, and Streamlit), <strong>Customer Purchase Analysis</strong> (3,900 records using PostgreSQL and Power BI), and an <strong>AI-Powered Attendance Management System</strong> (OpenCV, LBPH, MySQL). I also served as GeeksforGeeks Campus Ambassador (2024–2025), hold <strong>Institute Rank 1</strong> on GeeksforGeeks with <strong>250+ LeetCode problems solved</strong>, and am Oracle Cloud Generative AI Certified.</p>
  <p style="margin-bottom:4px;"><strong>Verified Proficiency:</strong></p>
  <ul style="margin-top:0;">
    <li><strong>Proficient:</strong> {esc(proficient_str)}</li>
    <li><strong>Intermediate:</strong> {esc(intermediate_str)}</li>
    <li><strong>Learning:</strong> {esc(learning_str)}</li>
  </ul>
  <p style="margin-bottom:4px;"><strong>Additional Skills Listed in Resume Qualifications:</strong></p>
  <p style="margin-top:0;">{esc(resume_quals_str)}</p>
  <p>My resume is attached for your review. I would appreciate the opportunity to connect regarding suitable entry-level or intern roles with the engineering team at <strong>{esc(company_name)}</strong>.</p>
  <p>Best regards,<br>
  <strong>{esc(cand_name)}</strong><br>
  <a href="mailto:{esc(cand_email)}" style="color: #1a56db;">{esc(cand_email)}</a> | {esc(cand_phone)}<br>
  <a href="{esc(github_url)}" style="color: #1a56db;">GitHub</a> | <a href="{esc(linkedin_url)}" style="color: #1a56db;">LinkedIn</a></p>
  <p style="font-size:12px;color:#64748b;">To unsubscribe from future direct communications, reply with &quot;Unsubscribe&quot;.</p>
</div>"""

        return {
            "subject": subject,
            "body_text": body_text,
            "body_html": body_html,
            "is_ai_generated": False,
            "model_used": "deterministic_truth_preserving_template"
        }

    @staticmethod
    def _format_candidate_skill_groups(
        ctx: Dict[str, Any],
        raw_profile: Dict[str, Any],
    ) -> Dict[str, str]:
        """Separate verified proficiency skills from unrated resume qualifications."""
        vp = ctx.get("verified_skills_by_proficiency") or {}
        raw_vp = raw_profile.get("verified_skills", {}) if isinstance(raw_profile, dict) else {}

        proficient = list(raw_vp.get("proficient") or vp.get("Proficient") or ["RAG", "Agentic AI", "Vector Databases"])
        intermediate = list(raw_vp.get("intermediate") or vp.get("Intermediate") or ["LangChain", "LangGraph", "Hugging Face / Transformers", "FastAPI"])
        learning = list(raw_vp.get("learning") or vp.get("Learning") or ["Docker", "PyTorch", "TensorFlow"])

        verified_lower = {s.strip().lower() for s in (proficient + intermediate + learning) if isinstance(s, str)}

        hist_quals = (raw_profile.get("resume_qualifications") if isinstance(raw_profile, dict) else None) or ctx.get("historical_resume_skills") or {}
        collected_resume_skills: List[str] = []
        if isinstance(hist_quals, dict):
            # Ordered so core technical skills appear cleanly without claiming unverified proficiency
            preferred_order = ("languages", "databases", "libraries_frameworks", "machine_learning_ai")
            priority_highlight = ("Python", "SQL", "PostgreSQL", "MySQL", "SQLite", "Scikit-learn", "MLOps")
            raw_items: List[str] = []
            for key in preferred_order:
                vals = hist_quals.get(key) or []
                if isinstance(vals, list):
                    raw_items.extend([str(v).strip() for v in vals if str(v).strip()])
            raw_lower_map = {item.lower(): item for item in raw_items}
            seen = set()
            for item in priority_highlight:
                if item.lower() in raw_lower_map and item.lower() not in verified_lower and item.lower() not in seen:
                    collected_resume_skills.append(raw_lower_map[item.lower()])
                    seen.add(item.lower())

        if not collected_resume_skills:
            collected_resume_skills = ["Python", "SQL", "PostgreSQL", "MySQL", "SQLite", "Scikit-learn", "MLOps"]

        return {
            "proficient_str": ", ".join(proficient),
            "intermediate_str": ", ".join(intermediate),
            "learning_str": ", ".join(learning),
            "resume_quals_str": ", ".join(collected_resume_skills),
        }

    # ------------------------------------------------------------------
    # Persistence Helper
    # ------------------------------------------------------------------

    def _persist_scores_to_db(self, scored_jobs: List[Dict[str, Any]]):
        """Save scoring records to SQLite `job_scores` and update `applications`."""
        if not self.db:
            return

        for job in scored_jobs:
            job_hash = job.get("job_hash")
            if not job_hash:
                logger.warning(f"[ScoringService] Skipping DB score persistence for '{job.get('title')}': missing job_hash.")
                continue
            score_data = {
                "job_hash": job_hash,
                "relevance_score": job.get("relevance_score", 0.0),
                "skills_match_ratio": job.get("skills_match_ratio", 0.0),
                "experience_match": job.get("experience_match", True),
                "location_match": job.get("location_match", True),
                "matched_skills": job.get("matched_skills", []),
                "missing_skills": job.get("missing_skills", []),
                "reasoning": job.get("explanation") or job.get("reasoning", ""),
                "raw_gemini_response": job.get("raw_gemini_response", ""),
                "embedding_score": job.get("embedding_score"),
                "llm_score": job.get("llm_score") if job.get("is_ai_generated") else None,
                "final_score": job.get("final_score", job.get("relevance_score", 0.0)),
            }
            try:
                self.db.save_job_score(score_data)
            except Exception as e:
                logger.error(f"[ScoringService] Failed to persist score for job '{job.get('title')}': {e}")
