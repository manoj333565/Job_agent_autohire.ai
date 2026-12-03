"""
services/drip_service.py — Secondary CSV HR Drip Campaign Service (F5 Bonus)
=============================================================================
Provides a secondary cold outreach channel directly from curated CSV contact lists:
  1. CSV Contact Ingestion & Strict Deduplication (email unique constraint)
  2. Sequential Drafting & Human Approval Gate (item_type='drip_email')
  3. Strict Resume Attachment Guard (Magic PDF header verification)
  4. Shared Daily Sending Limits (Tracked persistently via SQLite email_history)
  5. Atomic Execution Claims (email_execution_claims concurrency protection)
  6. Randomized Inter-Email Pacing Delays (Protecting SMTP reputation)
"""

import os
import re
import csv
import time
import json
import smtplib
import logging
from pathlib import Path
from typing import List, Dict, Any, Optional

import config as cfg
from database.db_manager import DatabaseManager
from tools.email_sender import EmailSender
from services.scoring_service import ScoringService

logger = logging.getLogger("CareerPilot.DripService")

EMAIL_SYNTAX_REGEX = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")
IRRELEVANT_LOCAL_PARTS = {
    "noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon",
    "postmaster", "bounce", "bounces", "unsubscribe", "notifications", "alerts",
}


class DripService:
    """Unified PDF & CSV Recruiter Outreach & Drip Campaign Service."""

    def __init__(
        self,
        db_manager: Optional[DatabaseManager] = None,
        dry_run: bool = True,
        require_approval: bool = True,
        resume_path: Optional[str] = None
    ):
        self.db = db_manager or DatabaseManager(cfg.DB_PATH)
        self.dry_run = dry_run
        self.require_approval = require_approval
        self.resume_path = Path(resume_path or cfg.RESUME_PATH)
        self.sender = EmailSender(dry_run=dry_run, resume_path=str(self.resume_path))
        self._last_send_timestamp: Optional[float] = None
        self._mx_cache: Dict[str, bool] = {}

    def apply_inter_email_delay(self, delay_seconds: Optional[float] = None) -> float:
        """
        Enforce randomized/configurable pacing delay between consecutive outbound emails.
        Protects SMTP reputation and adheres to provider rate limits.
        """
        target_delay = (
            delay_seconds
            if delay_seconds is not None
            else getattr(cfg, "EMAIL_DELAY_SECONDS", 5.0)
        )
        if self._last_send_timestamp is not None:
            elapsed = time.time() - self._last_send_timestamp
            sleep_needed = max(0.0, target_delay - elapsed)
            if sleep_needed > 0:
                logger.info(f"[DripService] Applying inter-email pacing delay: {sleep_needed:.2f}s")
                time.sleep(sleep_needed)

        self._last_send_timestamp = time.time()
        return target_delay

    def import_csv(self, csv_path: str) -> Dict[str, Any]:
        """
        Import recruiter contacts from a CSV file into csv_drip_contacts table.
        Enforces schema validation and strict email deduplication.
        """
        file_p = Path(csv_path)
        if not file_p.exists():
            raise FileNotFoundError(f"CSV file not found: {csv_path}")

        contacts = []
        total_rows = 0
        invalid_rows = 0

        with open(file_p, mode="r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            # Normalize headers
            if not reader.fieldnames:
                return {"imported": 0, "duplicates": 0, "invalid": 0, "total_rows": 0}

            field_map = {fn.strip().lower(): fn for fn in reader.fieldnames}
            company_key = field_map.get("company")
            name_key = field_map.get("name")
            email_key = field_map.get("email")
            role_key = field_map.get("role") or field_map.get("title")

            if not email_key or not company_key:
                raise ValueError("CSV must contain at least 'company' and 'email' columns.")

            for row in reader:
                total_rows += 1
                company = (row.get(company_key) or "").strip()
                email_addr = (row.get(email_key) or "").strip().lower()
                name = (row.get(name_key) or "").strip() if name_key else "Hiring Manager"
                role = (row.get(role_key) or "").strip() if role_key else "Engineering Lead"

                # Validate email syntax
                if (
                    not email_addr
                    or "@" not in email_addr
                    or "." not in email_addr.split("@")[-1]
                    or " " in email_addr
                    or not company
                ):
                    invalid_rows += 1
                    continue

                contacts.append({
                    "company": company,
                    "name": name or "Hiring Manager",
                    "email": email_addr,
                    "role": role or "Engineering Lead"
                })

        db_stats = self.db.import_csv_drip_contacts(contacts, source_file=file_p.name)
        return {
            "imported": db_stats.get("imported", 0),
            "duplicates": db_stats.get("duplicates", 0),
            "invalid": invalid_rows + db_stats.get("invalid", 0),
            "total_rows": total_rows
        }

    def is_relevant_hr_role(self, designation: Optional[str]) -> tuple:
        """
        Evaluate whether a contact's designation matches HR, Talent Acquisition,
        Recruiting, or Engineering Hiring Leadership roles.
        Returns (is_relevant: bool, reason: str).
        """
        text = " ".join((designation or "").strip().lower().split())
        if not text:
            return False, "missing_designation"

        exclude_only_keywords = (
            "accountant", "accounts payable", "accounts receivable", "payroll",
            "receptionist", "facility", "security guard", "driver", "telecaller",
            "customer support", "support agent", "cashier", "clerk", "tax",
            "auditor", "nurse", "pharmacist", "housekeeping", "chef", "waiter",
            "office boy", "peon", "storekeeper", "warehouse",
        )
        relevant_keywords = (
            "hr", "human resource", "recruit", "talent", "people", "hiring",
            "staffing", "sourcing", "acquisition", "head of", "director",
            "vp", "vice president", "founder", "cofounder", "co-founder",
            "cto", "ceo", "coo", "chro", "engineering manager", "tech lead",
            "lead", "manager", "ai", "ml", "data science", "generalist",
            "partner", "specialist", "coordinator", "executive", "officer",
            "team", "campus", "placement",
        )

        has_relevant = any(kw in text for kw in relevant_keywords)
        if has_relevant:
            return True, "relevant_hr_or_hiring_role"

        if any(kw in text for kw in exclude_only_keywords):
            return False, f"irrelevant_role:{text[:60]}"

        return False, f"unmatched_role:{text[:60]}"

    def _check_domain_mx(self, domain: str) -> bool:
        """Check whether domain publishes at least one DNS MX record (cached per service instance)."""
        clean_domain = (domain or "").strip().lower()
        if not clean_domain or "." not in clean_domain:
            return False
        if clean_domain in self._mx_cache:
            return self._mx_cache[clean_domain]
        try:
            import dns.resolver
            answers = dns.resolver.resolve(clean_domain, "MX", lifetime=3.0)
            has_mx = len(answers) > 0
        except Exception:
            has_mx = False
        self._mx_cache[clean_domain] = has_mx
        return has_mx

    def validate_contact_email(self, email: str, check_mx: bool = True) -> Dict[str, Any]:
        """
        Validate a candidate contact email safely:
          - Never marks a syntax-valid email as verified without MX verification.
          - Rejects invalid syntax, role/no-reply addresses, and suppressed recipients.
        """
        clean_email = (email or "").strip().lower()
        if not clean_email or not EMAIL_SYNTAX_REGEX.match(clean_email):
            return {
                "email": clean_email,
                "syntax_valid": False,
                "mx_verified": False,
                "verification_status": "invalid",
                "eligible_to_send": False,
                "reason": "invalid_syntax",
            }

        local_part, domain = clean_email.split("@", 1)
        if local_part in IRRELEVANT_LOCAL_PARTS:
            return {
                "email": clean_email,
                "syntax_valid": True,
                "mx_verified": False,
                "verification_status": "irrelevant",
                "eligible_to_send": False,
                "reason": f"irrelevant_mailbox:{local_part}",
            }

        suppressed, sup_reason = self.db.is_recipient_suppressed(clean_email)
        if suppressed:
            return {
                "email": clean_email,
                "syntax_valid": True,
                "mx_verified": False,
                "verification_status": "invalid",
                "eligible_to_send": False,
                "reason": sup_reason,
            }

        if not check_mx:
            return {
                "email": clean_email,
                "syntax_valid": True,
                "mx_verified": False,
                "verification_status": "syntax_only_unverified",
                "eligible_to_send": False,
                "reason": "mx_check_skipped",
            }

        has_mx = self._check_domain_mx(domain)
        if not has_mx:
            return {
                "email": clean_email,
                "syntax_valid": True,
                "mx_verified": False,
                "verification_status": "syntax_only_unverified",
                "eligible_to_send": False,
                "reason": "mx_record_unavailable",
            }

        return {
            "email": clean_email,
            "syntax_valid": True,
            "mx_verified": True,
            "verification_status": "mx_verified",
            "eligible_to_send": True,
            "reason": "mx_verified",
        }

    def extract_pdf_contacts(self, pdf_path: Optional[str] = None) -> List[Dict[str, Any]]:
        """Extract structured HR contacts (Name, Email, Title, Company) from CompanyWise PDF via pdfplumber."""
        import pdfplumber

        resolved_path = Path(pdf_path or cfg.PDF_HR_PATH)
        if not resolved_path.exists():
            raise FileNotFoundError(f"HR PDF file not found: {resolved_path}")

        extracted: List[Dict[str, Any]] = []
        with pdfplumber.open(str(resolved_path)) as pdf:
            for page in pdf.pages:
                tables = page.extract_tables() or []
                for table in tables:
                    for row in table:
                        if not row or len(row) < 5:
                            continue
                        sno = (row[0] or "").strip()
                        if sno.lower() in ("sno", "s.no", "sr", "id"):
                            continue
                        name = " ".join((row[1] or "").split())
                        email_addr = "".join((row[2] or "").split()).lower()
                        designation = " ".join((row[3] or "").split())
                        company = " ".join((row[4] or "").split())
                        extracted.append({
                            "sno": sno,
                            "name": name or "Hiring Manager",
                            "email": email_addr,
                            "designation": designation or "HR / Talent Acquisition",
                            "company": company or "Company",
                        })
        return extracted

    def import_pdf_contacts(
        self,
        pdf_path: Optional[str] = None,
        check_mx: bool = True,
    ) -> Dict[str, Any]:
        """
        Parse, validate, and deduplicate contacts from CompanyWise HR PDF into pdf_hr_outreach.
        Preserves all existing database rows cleanly without deleting or resetting history.
        """
        rows = self.extract_pdf_contacts(pdf_path=pdf_path)
        summary = {
            "total_rows": len(rows),
            "imported": 0,
            "verified": 0,
            "syntax_only_unverified": 0,
            "invalid": 0,
            "duplicates": 0,
        }
        seen_in_file = set()

        with self.db._get_conn() as conn:
            existing_pdf = {
                (r["email"] or "").strip().lower()
                for r in conn.execute("SELECT email FROM pdf_hr_outreach").fetchall()
            }
            existing_csv = {
                (r["email"] or "").strip().lower()
                for r in conn.execute("SELECT email FROM csv_drip_contacts").fetchall()
            }
            sent_or_suppressed = {
                (r["recipient_email"] or "").strip().lower()
                for r in conn.execute(
                    "SELECT recipient_email FROM email_history WHERE status IN ('sent', 'uncertain') AND COALESCE(is_test, 0) = 0"
                ).fetchall()
            }

            for item in rows:
                clean_email = item["email"]
                if not clean_email or "@" not in clean_email:
                    summary["invalid"] += 1
                    continue

                if clean_email in seen_in_file or clean_email in existing_pdf or clean_email in existing_csv or clean_email in sent_or_suppressed:
                    summary["duplicates"] += 1
                    continue
                seen_in_file.add(clean_email)

                val = self.validate_contact_email(clean_email, check_mx=check_mx)
                role_ok, role_reason = self.is_relevant_hr_role(item.get("designation"))
                verif_status = val["verification_status"]
                notes_val = val["reason"]
                if not role_ok and verif_status == "mx_verified":
                    verif_status = "irrelevant"
                    row_status = "irrelevant"
                    notes_val = role_reason
                    summary["invalid"] += 1
                elif verif_status == "mx_verified":
                    row_status = "pending"
                    notes_val = f"{val['reason']}|{role_reason}"
                    summary["verified"] += 1
                elif verif_status in ("invalid", "irrelevant"):
                    row_status = verif_status
                    summary["invalid"] += 1
                else:
                    row_status = "hold_review"
                    notes_val = f"{val['reason']}|{role_reason}"
                    summary["syntax_only_unverified"] += 1

                cur = conn.execute(
                    """
                    INSERT INTO pdf_hr_outreach (
                        email, name, company, designation, status,
                        verification_status, validation_notes, is_test,
                        record_origin, normalized_company, normalized_designation
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'pdf_import', ?, ?)
                    ON CONFLICT(email) DO NOTHING
                    """,
                    (
                        clean_email,
                        item["name"],
                        item["company"],
                        item["designation"],
                        row_status,
                        verif_status,
                        notes_val,
                        item["company"],
                        item["designation"],
                    ),
                )
                if cur.rowcount == 1:
                    summary["imported"] += 1
                    existing_pdf.add(clean_email)
                else:
                    summary["duplicates"] += 1

        return summary

    def select_target_role_for_company(self, company: str = "", recipient_designation: str = "") -> str:
        """
        Select an accurate candidate target role from user_profile.json (never the HR recipient's own title).
        """
        profile = cfg.load_user_profile() or {}
        target_roles = [r for r in (profile.get("target_roles") or []) if isinstance(r, str) and r.strip()]
        if not target_roles:
            target_roles = list(getattr(cfg, "TARGET_ROLES", []) or []) or [
                "AI Engineer",
                "Machine Learning Engineer",
                "Generative AI Engineer",
                "Python Developer",
            ]
        blob = f"{company} {recipient_designation}".lower()
        preferred = None
        if any(k in blob for k in ("ai", "ml", "analytics", "data", "cloud", "intel")):
            preferred = next((r for r in target_roles if "generative ai" in r.lower() or "ai engineer" in r.lower() or "machine learning" in r.lower()), None)
        elif any(k in blob for k in ("software", "tech", "infotech", "consult", "systems", "solution", "labs")):
            preferred = next((r for r in target_roles if "ai engineer" in r.lower() or "python developer" in r.lower()), None)
        return preferred or target_roles[0]

    def repair_and_verify_pdf_cohort(
        self,
        pdf_path: Optional[str] = None,
        check_mx: bool = True,
        verify_cohorts: tuple = ("dry_run", "new_import"),
    ) -> Dict[str, Any]:
        """
        Non-destructively repair pdf_hr_outreach metadata from authoritative CompanyWise PDF:
          - Repairs 1,731 column-shifted & 99 company/designation swapped rows while keeping IDs, emails, historical_status & sent_date.
          - Preserves 1,156 historical_status='sent' in hold_review ('historical_sent_paused').
          - Preserves 570 historical_status='failed' in hold_review ('historical_failed_quarantined').
          - Marks & suppresses 67 historical_status='invalid' contacts into email_suppression.
          - Imports missing PDF contacts with historical_status='new_import'.
          - Excludes irrelevant designations via is_relevant_hr_role().
          - Runs domain-cached DNS MX verification ONLY on verify_cohorts ('dry_run', 'new_import').
        """
        pdf_rows = self.extract_pdf_contacts(pdf_path=pdf_path)
        pdf_by_email: Dict[str, Dict[str, Any]] = {}
        for item in pdf_rows:
            em = (item.get("email") or "").strip().lower()
            if em and em not in pdf_by_email:
                pdf_by_email[em] = item

        summary: Dict[str, Any] = {
            "pdf_extracted": len(pdf_by_email),
            "repaired_shifted_or_swapped": 0,
            "missing_imported": 0,
            "historical_sent_paused": 0,
            "historical_failed_quarantined": 0,
            "invalid_suppressed": 0,
            "irrelevant_excluded": 0,
            "mx_verified": 0,
            "mx_failed_unverified": 0,
            "unique_domains_checked": 0,
            "mx_domains_valid": 0,
            "mx_domains_failed": 0,
            "eligible_domains": [],
            "excluded_details": [],
        }

        domains_checked_before = set(self._mx_cache.keys())

        with self.db._get_conn() as conn:
            existing_rows = {
                (r["email"] or "").strip().lower(): dict(r)
                for r in conn.execute("SELECT * FROM pdf_hr_outreach WHERE COALESCE(is_test, 0) = 0").fetchall()
            }

            # 1. Repair existing non-test rows from authoritative PDF source without deleting anything
            for em, gt in pdf_by_email.items():
                if em in existing_rows:
                    db_r = existing_rows[em]
                    orig_name = (db_r.get("name") or "").strip()
                    orig_comp = (db_r.get("company") or "").strip()
                    orig_desig = (db_r.get("designation") or "").strip()
                    if orig_name != gt["name"] or orig_comp != gt["company"] or orig_desig != gt["designation"]:
                        summary["repaired_shifted_or_swapped"] += 1
                    hist_st = (db_r.get("historical_status") or "").strip().lower()
                    audit_snap = (
                        f"repaired_from_pdf|hist={hist_st}|orig_name={orig_name[:40]}"
                        f"|orig_comp={orig_comp[:40]}|orig_desig={orig_desig[:40]}"
                    )
                    conn.execute(
                        """
                        UPDATE pdf_hr_outreach
                        SET name = ?,
                            company = ?,
                            designation = ?,
                            normalized_company = ?,
                            normalized_designation = ?,
                            validation_notes = CASE
                                WHEN COALESCE(validation_notes, '') LIKE 'repaired_from_pdf%' THEN validation_notes
                                ELSE ?
                            END,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                        """,
                        (
                            gt["name"],
                            gt["company"],
                            gt["designation"],
                            gt["company"],
                            gt["designation"],
                            audit_snap,
                            db_r["id"],
                        ),
                    )
                else:
                    # 2. Import missing PDF contacts as new_import
                    cur = conn.execute(
                        """
                        INSERT INTO pdf_hr_outreach (
                            email, name, company, designation, status,
                            verification_status, validation_notes, is_test,
                            record_origin, historical_status, normalized_company, normalized_designation
                        ) VALUES (?, ?, ?, ?, 'hold_review', 'awaiting_review', 'imported_from_pdf_cohort', 0, 'pdf_import', 'new_import', ?, ?)
                        ON CONFLICT(email) DO NOTHING
                        """,
                        (em, gt["name"], gt["company"], gt["designation"], gt["company"], gt["designation"]),
                    )
                    if cur.rowcount == 1:
                        summary["missing_imported"] += 1

            # Reload non-test rows in deterministic order to enforce cohort & MX verification rules
            all_real = conn.execute(
                "SELECT id, email, name, company, designation, status, historical_status FROM pdf_hr_outreach WHERE COALESCE(is_test, 0) = 0 ORDER BY id ASC"
            ).fetchall()

        for row in all_real:
            em = (row["email"] or "").strip().lower()
            hist_st = (row["historical_status"] or "").strip().lower()
            role_ok, role_reason = self.is_relevant_hr_role(row["designation"])

            # Cohort 1: Pause all historical_status='sent' in hold_review
            if hist_st == "sent":
                summary["historical_sent_paused"] += 1
                with self.db._get_conn() as conn:
                    conn.execute(
                        "UPDATE pdf_hr_outreach SET status = 'hold_review', verification_status = 'historical_sent_paused', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (row["id"],),
                    )
                continue

            # Cohort 4: Quarantine all historical_status='failed' in hold_review
            if hist_st == "failed":
                summary["historical_failed_quarantined"] += 1
                with self.db._get_conn() as conn:
                    conn.execute(
                        "UPDATE pdf_hr_outreach SET status = 'hold_review', verification_status = 'historical_failed_quarantined', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (row["id"],),
                    )
                continue

            # Cohort 5: Exclude and suppress all historical_status='invalid'
            if hist_st == "invalid":
                summary["invalid_suppressed"] += 1
                self.db.suppress_recipient(
                    em,
                    reason="invalid",
                    source="pdf_historical_audit",
                    details="Excluded historical_status=invalid (record preserved)",
                )
                continue

            # Cohort 6: Exclude irrelevant designations in eligible cohorts
            if not role_ok:
                summary["irrelevant_excluded"] += 1
                summary["excluded_details"].append({"id": row["id"], "email": em, "designation": row["designation"], "reason": role_reason})
                with self.db._get_conn() as conn:
                    conn.execute(
                        "UPDATE pdf_hr_outreach SET status = 'irrelevant', verification_status = 'irrelevant', validation_notes = COALESCE(validation_notes,'') || ' | ' || ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (role_reason, row["id"]),
                    )
                continue

            # Cohorts 2 & 3: dry_run (38) and new_import (12)
            if hist_st in verify_cohorts:
                val = self.validate_contact_email(em, check_mx=check_mx)
                if val["verification_status"] == "mx_verified":
                    summary["mx_verified"] += 1
                    with self.db._get_conn() as conn:
                        conn.execute(
                            "UPDATE pdf_hr_outreach SET status = 'pending', verification_status = 'mx_verified', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                            (row["id"],),
                        )
                else:
                    summary["mx_failed_unverified"] += 1
                    summary["excluded_details"].append({"id": row["id"], "email": em, "designation": row["designation"], "reason": val["reason"]})
                    with self.db._get_conn() as conn:
                        conn.execute(
                            "UPDATE pdf_hr_outreach SET status = 'hold_review', verification_status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                            (val["verification_status"], row["id"]),
                        )

        newly_checked = {k: v for k, v in self._mx_cache.items() if k not in domains_checked_before}
        summary["unique_domains_checked"] = len(newly_checked)
        summary["mx_domains_valid"] = sum(1 for v in newly_checked.values() if v)
        summary["mx_domains_failed"] = sum(1 for v in newly_checked.values() if not v)
        return summary

    def stage_pending_for_approval(
        self,
        limit: int = 10,
        score: float = 8.0,
        include_pdf: bool = True,
        include_csv: bool = True,
    ) -> List[int]:
        """
        Sequentially fetch eligible pending CSV & verified PDF contacts and stage
        personalized cold emails in approval_queue (item_type='drip_email').
        Never sends SMTP emails during staging.
        """
        queued_ids: List[int] = []
        scoring = ScoringService(db_manager=self.db)

        # 1. Stage pending CSV contacts with deduplication & suppression checks
        pending_csv = self.db.get_pending_csv_drip_contacts(limit=limit) if include_csv else []
        for c in pending_csv:
            if len(queued_ids) >= limit:
                break
            contact_id = c["id"]
            company = c["company"]
            role = c["role"]
            email_addr = (c["email"] or "").strip().lower()
            name = c["name"]

            eligible, reason = self.db.check_recipient_eligibility(email_addr)
            if not eligible:
                self.db.update_csv_drip_contact_status(contact_id, status="skipped", error_message=reason)
                logger.info(f"[DripService] Skipped staging CSV contact #{contact_id} ({email_addr}): {reason}")
                continue

            target_role = self.select_target_role_for_company(company, role) if "hr" in role.lower() or "recruit" in role.lower() or "talent" in role.lower() else role
            pseudo_job = {
                "company": company,
                "title": target_role,
                "target_role": target_role,
                "recipient_name": name,
                "recipient_designation": role,
                "job_url": f"csv://drip/{contact_id}",
                "url": f"csv://drip/{contact_id}",
                "description": f"Entry-level {target_role} outreach to {name} ({role}) at {company}."
            }
            pitch = scoring.generate_recruiter_email(pseudo_job)
            subject = pitch.get("subject") or f"{target_role} Inquiry for {company} - {cfg.CANDIDATE_NAME}"
            body_text = pitch.get("body_text") or ""
            body_html = pitch.get("body_html") or ""

            preview_payload = {
                "drip_contact_id": contact_id,
                "recipient_email": email_addr,
                "recipient_name": name,
                "recipient_designation": role,
                "target_role": target_role,
                "company": company,
                "role": target_role,
                "title": target_role,
                "subject": subject,
                "body_text": body_text,
                "body_html": body_html,
                "attachment_path": "data/resume.pdf",
                "source": "csv_drip_campaign"
            }

            queue_id = self.db.enqueue_for_approval(
                item_type="drip_email",
                reference_id=str(contact_id),
                title=f"HR Drip: {company} — {name} ({target_role})",
                company=company,
                details=f"CSV outreach to {name} ({role}) <{email_addr}> at {company} for {target_role}.",
                preview_payload=preview_payload,
                score=score
            )
            self.db.update_csv_drip_contact_status(contact_id, status="staged", queue_id=queue_id)
            queued_ids.append(queue_id)
            logger.info(f"[DripService] Staged CSV drip contact #{contact_id} ({email_addr}) -> Queue #{queue_id}")

        # 2. Stage verified, eligible PDF HR contacts for remaining slots
        remaining_slots = max(0, int(limit) - len(queued_ids))
        if include_pdf and remaining_slots > 0:
            pdf_candidates = self.db.get_pdf_hr_batch(limit=remaining_slots, require_verified=True)
            for pc in pdf_candidates:
                pdf_id = pc["id"]
                email_addr = (pc["email"] or "").strip().lower()
                company = pc.get("company") or "Company"
                recipient_designation = pc.get("designation") or "Talent Acquisition"
                name = pc.get("name") or "Hiring Manager"

                eligible, reason = self.db.check_recipient_eligibility(email_addr)
                if not eligible:
                    logger.info(f"[DripService] Skipped staging PDF contact #{pdf_id} ({email_addr}): {reason}")
                    continue

                role_ok, role_reason = self.is_relevant_hr_role(recipient_designation)
                if not role_ok:
                    self.db.mark_pdf_hr_sent(email_addr, status="irrelevant")
                    logger.info(f"[DripService] Skipped irrelevant PDF role for #{pdf_id} ({email_addr}): {role_reason}")
                    continue

                target_role = self.select_target_role_for_company(company, recipient_designation)
                pseudo_job = {
                    "company": company,
                    "title": target_role,
                    "target_role": target_role,
                    "recipient_name": name,
                    "recipient_designation": recipient_designation,
                    "job_url": f"pdf://drip/{pdf_id}",
                    "url": f"pdf://drip/{pdf_id}",
                    "description": f"Personalized outreach to {name} ({recipient_designation}) at {company} for entry-level {target_role}."
                }
                pitch = scoring.generate_recruiter_email(pseudo_job)
                subject = pitch.get("subject") or f"{target_role} Inquiry for {company} — {cfg.CANDIDATE_NAME}"
                body_text = pitch.get("body_text") or ""
                body_html = pitch.get("body_html") or ""

                preview_payload = {
                    "pdf_contact_id": pdf_id,
                    "recipient_email": email_addr,
                    "recipient_name": name,
                    "recipient_designation": recipient_designation,
                    "target_role": target_role,
                    "company": company,
                    "role": target_role,
                    "title": target_role,
                    "subject": subject,
                    "body_text": body_text,
                    "body_html": body_html,
                    "attachment_path": "data/resume.pdf",
                    "verification_status": pc.get("verification_status"),
                    "source": "pdf_drip_campaign"
                }

                queue_id = self.db.enqueue_for_approval(
                    item_type="drip_email",
                    reference_id=f"pdf:{pdf_id}",
                    title=f"HR PDF Drip: {company} — {name} ({target_role})",
                    company=company,
                    details=f"PDF HR outreach to {name} ({recipient_designation}) <{email_addr}> at {company} for {target_role}.",
                    preview_payload=preview_payload,
                    score=score,
                )
                self.db.mark_pdf_hr_sent(email_addr, status="staged", queue_id=queue_id)
                queued_ids.append(queue_id)
                logger.info(f"[DripService] Staged PDF drip contact #{pdf_id} ({email_addr}) -> Queue #{queue_id}")

        return queued_ids

    def send_approved_drip(
        self,
        queue_id: int,
        allow_followup: bool = False,
        followup_reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Send outreach only for an approved, eligible drip_email queue item.
        Enforces:
          - Mandatory human approval ('approved' status)
          - Verification check (blocks unverified, syntax-only, hold_review, irrelevant PDF contacts)
          - Suppression & cross-batch duplicate protection
          - Persistent daily sending limit (50/day real sends)
          - Strict resume attachment check (magic header & size)
          - Atomic execution claims & safe uncertain SMTP outcome handling
        """
        # 1. Fetch and validate queue item
        with self.db._get_conn() as conn:
            row = conn.execute(
                """
                SELECT id, status, item_type, preview_payload, reference_id
                FROM approval_queue
                WHERE id = ?
                """,
                (queue_id,)
            ).fetchone()

            if not row:
                raise ValueError(f"Approval queue item #{queue_id} not found.")

            if row["item_type"] != "drip_email":
                raise PermissionError(f"Queue item #{queue_id} is not a drip_email item (type: '{row['item_type']}').")

            if row["status"] != "approved":
                raise PermissionError(f"Queue item #{queue_id} has status '{row['status']}', not 'approved'.")

            preview_raw = row["preview_payload"]
            reference_id = row["reference_id"]

        # 2. Parse payload
        try:
            payload = json.loads(preview_raw) if isinstance(preview_raw, str) else preview_raw
        except Exception as e:
            raise ValueError(f"Invalid preview JSON in queue item #{queue_id}: {e}")

        recipient = (payload.get("recipient_email") or "").strip().lower()
        company = payload.get("company") or "Company"
        role = payload.get("role") or payload.get("title") or "Engineering"
        recipient_name = payload.get("recipient_name") or "Hiring Manager"
        contact_id = payload.get("drip_contact_id") or (int(reference_id) if reference_id and reference_id.isdigit() else None)
        pdf_contact_id = payload.get("pdf_contact_id")
        if pdf_contact_id is None and isinstance(reference_id, str) and reference_id.startswith("pdf:"):
            try:
                pdf_contact_id = int(reference_id.split(":", 1)[1])
            except Exception:
                pdf_contact_id = None
        is_pdf_source = bool(pdf_contact_id or payload.get("source") == "pdf_drip_campaign")

        if not recipient or not EMAIL_SYNTAX_REGEX.match(recipient):
            raise ValueError(f"Invalid recipient email in queue item #{queue_id}: '{recipient}'")

        # 2b. Verify PDF HR contact eligibility (never send to unverified/syntax-only/irrelevant/hold_review)
        with self.db._get_conn() as conn:
            pdf_row = None
            if pdf_contact_id:
                pdf_row = conn.execute(
                    "SELECT id, status, verification_status, designation, is_test FROM pdf_hr_outreach WHERE id = ?",
                    (pdf_contact_id,),
                ).fetchone()
            elif is_pdf_source:
                pdf_row = conn.execute(
                    "SELECT id, status, verification_status, designation, is_test FROM pdf_hr_outreach WHERE LOWER(TRIM(email)) = ? LIMIT 1",
                    (recipient,),
                ).fetchone()

            if is_pdf_source or pdf_row is not None:
                if not pdf_row:
                    raise PermissionError(f"PDF HR contact for '{recipient}' not found.")
                if int(pdf_row["is_test"] or 0) == 1:
                    raise PermissionError(f"Refusing to dispatch synthetic test PDF contact '{recipient}'.")
                if pdf_row["status"] in ("hold_review", "invalid", "bounced", "unsubscribed", "irrelevant", "uncertain"):
                    raise PermissionError(f"PDF contact '{recipient}' is not eligible (status='{pdf_row['status']}').")
                if pdf_row["verification_status"] != "mx_verified":
                    raise PermissionError(
                        f"PDF contact '{recipient}' is not MX-verified (verification_status='{pdf_row['verification_status']}')."
                    )
                hr_desig = payload.get("recipient_designation") or pdf_row["designation"] or role
                role_ok, role_reason = self.is_relevant_hr_role(hr_desig)
                if not role_ok:
                    raise PermissionError(
                        f"PDF contact '{recipient}' excluded by HR role filter ({role_reason})."
                    )

        # 2c. Suppression + duplicate prevention across job postings and drip batches
        eligible, elig_reason = self.db.check_recipient_eligibility(
            recipient,
            allow_followup=allow_followup or bool(payload.get("allow_followup")),
            followup_reason=followup_reason or payload.get("followup_reason"),
            exclude_queue_id=queue_id,
        )
        if not eligible:
            raise PermissionError(f"Recipient '{recipient}' blocked: {elig_reason}")

        # 3. Check persistent daily sending limit
        can_send, reason = self.db.can_send_email()
        if not can_send:
            raise PermissionError(f"Daily email limit reached: {reason}")

        # 4. Strict resume verification (mandatory guard for all cold outreach)
        if not self.resume_path.exists():
            raise FileNotFoundError(f"Required resume PDF not found at {self.resume_path}")
        with open(self.resume_path, "rb") as rf:
            magic = rf.read(5)
            if not magic.startswith(b"%PDF-"):
                raise ValueError(f"Invalid resume file: Not a valid PDF format at {self.resume_path}")

        # 5. Dry-run mode: return simulated success without network or state changes
        if self.dry_run:
            logger.info(f"[DripService] [DRY RUN] Simulated dispatch for queue item #{queue_id} to {recipient}.")
            return {
                "status": "simulated_sent",
                "recipient": recipient,
                "company": company,
                "role": role,
                "dry_run": True,
                "queue_id": queue_id
            }

        # 6. Atomic claim (also enforces 50/day quota across concurrent workers)
        claim_token = self.db.claim_email_execution(queue_id)
        if not claim_token:
            raise RuntimeError(f"Queue item #{queue_id} is already claimed, executed, or daily limit reached.")

        # 7. Apply inter-email pacing delay
        self.apply_inter_email_delay()

        # 8. Live dispatch
        subject = payload.get("subject") or f"Inquiry regarding {role} at {company}"
        body_content = payload.get("body_text") or subject
        try:
            result = self.sender.send_cold_email(
                recipient_email=recipient,
                job_title=role,
                company_name=company,
                recipient_name=recipient_name,
                custom_subject=subject,
                custom_text_body=payload.get("body_text"),
                custom_html_body=payload.get("body_html")
            )
        except Exception as exc:
            err_msg = self.sender._sanitize_error(exc) if hasattr(self.sender, "_sanitize_error") else str(exc)
            self.db.finalize_email_execution(queue_id, claim_token, "failed")
            if contact_id:
                self.db.update_csv_drip_contact_status(contact_id, status="failed", error_message=err_msg)
            if pdf_contact_id or is_pdf_source:
                self.db.mark_pdf_hr_sent(recipient, status="failed", queue_id=queue_id)
            if isinstance(exc, smtplib.SMTPRecipientsRefused) or any(code in err_msg for code in ("550", "551", "553")):
                self.db.suppress_recipient(recipient, reason="bounced", source="smtp_dispatch", details=err_msg[:300])
            with self.db._get_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO email_history (
                        queue_id, recipient_email, recipient_name, company, subject, body, email_type, status, error_message
                    ) VALUES (?, ?, ?, ?, ?, ?, 'drip_outreach', 'failed', ?)
                    """,
                    (queue_id, recipient, recipient_name, company, subject, body_content, err_msg)
                )
            raise

        result_status = result.get("status") if isinstance(result, dict) else None
        is_sent = result_status == "sent" and result.get("dry_run") is False
        is_uncertain = result_status == "uncertain" and result.get("dry_run") is False

        if is_sent:
            self.db.finalize_email_execution(queue_id, claim_token, "sent")
            if contact_id:
                self.db.update_csv_drip_contact_status(contact_id, status="sent")
            if pdf_contact_id or is_pdf_source:
                self.db.mark_pdf_hr_sent(recipient, status="sent", queue_id=queue_id)
            with self.db._get_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO email_history (
                        queue_id, recipient_email, recipient_name, company, subject, body, email_type, status, sent_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'drip_outreach', 'sent', CURRENT_TIMESTAMP)
                    """,
                    (queue_id, recipient, recipient_name, company, subject, body_content)
                )
            logger.info(f"[DripService] Confirmed live dispatch for queue #{queue_id} to {recipient}.")
        elif is_uncertain:
            err_msg = str(result.get("error") or "Uncertain SMTP delivery state after DATA")
            self.db.finalize_email_execution(queue_id, claim_token, "uncertain")
            if contact_id:
                self.db.update_csv_drip_contact_status(contact_id, status="failed", error_message=f"UNCERTAIN_SMTP_OUTCOME: {err_msg}")
            if pdf_contact_id or is_pdf_source:
                self.db.mark_pdf_hr_sent(recipient, status="uncertain", queue_id=queue_id)
            with self.db._get_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO email_history (
                        queue_id, recipient_email, recipient_name, company, subject, body, email_type, status, error_message
                    ) VALUES (?, ?, ?, ?, ?, ?, 'drip_outreach', 'uncertain', ?)
                    """,
                    (queue_id, recipient, recipient_name, company, subject, body_content, err_msg)
                )
            logger.warning(f"[DripService] Uncertain SMTP outcome recorded for queue #{queue_id} ({recipient}); no blind retry performed.")
        else:
            self.db.finalize_email_execution(queue_id, claim_token, "failed")
            if contact_id:
                self.db.update_csv_drip_contact_status(contact_id, status="failed", error_message="Non-sent status returned")
            if pdf_contact_id or is_pdf_source:
                self.db.mark_pdf_hr_sent(recipient, status="failed", queue_id=queue_id)
            with self.db._get_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO email_history (
                        queue_id, recipient_email, recipient_name, company, subject, body, email_type, status
                    ) VALUES (?, ?, ?, ?, ?, ?, 'drip_outreach', 'failed')
                    """,
                    (queue_id, recipient, recipient_name, company, subject, body_content)
                )

        return result

    def dispatch_approved_batch(self, limit: Optional[int] = None) -> Dict[str, Any]:
        """
        Dispatch approved, unclaimed drip_email items sequentially up to remaining daily quota.
        Stops cleanly if daily quota is hit or Gmail SMTP authentication fails.
        """
        max_limit = int(limit) if limit is not None else int(getattr(cfg, "MAX_EMAILS_PER_DAY", 15))
        with self.db._get_conn() as conn:
            rows = conn.execute(
                """
                SELECT aq.id
                FROM approval_queue aq
                LEFT JOIN email_execution_claims c ON c.queue_id = aq.id
                WHERE aq.item_type = 'drip_email'
                  AND aq.status = 'approved'
                  AND c.queue_id IS NULL
                ORDER BY aq.decided_at ASC, aq.id ASC
                LIMIT ?
                """,
                (max(1, max_limit),),
            ).fetchall()

        summary: Dict[str, Any] = {
            "attempted": 0,
            "sent": 0,
            "simulated": 0,
            "uncertain": 0,
            "failed": 0,
            "blocked": 0,
            "stopped_reason": None,
            "results": [],
        }

        for r in rows:
            qid = int(r["id"])
            can_send, reason = self.db.can_send_email()
            if not can_send and not self.dry_run:
                summary["stopped_reason"] = reason
                break

            summary["attempted"] += 1
            try:
                res = self.send_approved_drip(qid)
                st = res.get("status")
                if st == "sent":
                    summary["sent"] += 1
                elif st == "simulated_sent":
                    summary["simulated"] += 1
                elif st == "uncertain":
                    summary["uncertain"] += 1
                else:
                    summary["failed"] += 1
                summary["results"].append({"queue_id": qid, **res})
            except PermissionError as exc:
                summary["blocked"] += 1
                summary["results"].append({"queue_id": qid, "status": "blocked", "error": str(exc)})
                if "Daily email limit reached" in str(exc):
                    summary["stopped_reason"] = str(exc)
                    break
            except smtplib.SMTPAuthenticationError as exc:
                summary["failed"] += 1
                summary["stopped_reason"] = "smtp_authentication_error"
                summary["results"].append({"queue_id": qid, "status": "auth_failed", "error": self.sender._sanitize_error(exc)})
                break
            except Exception as exc:
                summary["failed"] += 1
                summary["results"].append({"queue_id": qid, "status": "failed", "error": str(exc)})

        return summary

    def get_stats(self) -> Dict[str, Any]:
        """Return campaign metrics combining CSV drip counts with verified PDF/overview stats."""
        csv_stats = self.db.get_csv_drip_stats()
        overview = self.db.get_outreach_overview_metrics()
        return {
            **csv_stats,
            "overview": overview,
        }
