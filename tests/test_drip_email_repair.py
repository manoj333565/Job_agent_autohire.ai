"""
tests/test_drip_email_repair.py — Isolated Tests for HR PDF Drip & Cold Email Repair
====================================================================================
Uses temporary SQLite databases and mocked SMTP/DNS only.
Never touches active database/tracker.db and never sends real emails.
"""

import os
import json
import smtplib
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import config as cfg
from database.db_manager import DatabaseManager
from services.drip_service import DripService
from services.email_service import EmailService
from tools.email_sender import EmailSender
from tools.inbox_monitor import CATEGORY_HARD_BOUNCE


def _create_valid_dummy_pdf(path: Path) -> Path:
    padding = b"%" + (b"x" * 160) + b"\n"
    path.write_bytes(b"%PDF-1.4\n%Test resume payload\n" + padding + b"%%EOF\n")
    return path


def _make_temp_db(tmp_path: Path) -> DatabaseManager:
    db_file = tmp_path / "test_tracker.db"
    return DatabaseManager(str(db_file))


def _insert_verified_hr(db: DatabaseManager, email: str, company: str = "AcmeAI", name: str = "Alex HR"):
    db.add_hr_contact(company=company, domain=email.split("@")[-1], hr_name=name, email=email, source="test")
    with db._get_conn() as conn:
        conn.execute("UPDATE hr_contacts SET verified = 1 WHERE LOWER(TRIM(hr_email)) = ?", (email.lower(),))


def test_01_pdf_contact_extraction_and_table_parsing():
    """T1: Verify DripService.extract_pdf_contacts parses structured tables from CompanyWise HR contact.pdf."""
    pdf_path = Path(cfg.PDF_HR_PATH)
    assert pdf_path.exists(), f"Missing fixture PDF at {pdf_path}"

    svc = DripService(db_manager=None, dry_run=True) if False else None
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        db = _make_temp_db(Path(td))
        drip = DripService(db_manager=db, dry_run=True)
        contacts = drip.extract_pdf_contacts(str(pdf_path))
        assert len(contacts) > 1000
        sample = contacts[0]
        assert "@" in sample["email"]
        assert sample["company"]
        assert sample["designation"]
        assert sample["name"]


def test_02_contact_validation_deduplication_and_unverified_rule(tmp_path):
    """T2: Verify syntax-valid emails stay syntax_only_unverified without MX, irrelevant/duplicates blocked."""
    db = _make_temp_db(tmp_path)
    drip = DripService(db_manager=db, dry_run=True)

    # Syntax-valid but check_mx=False MUST NOT mark as verified
    res_no_mx = drip.validate_contact_email("alice@realcompany.com", check_mx=False)
    assert res_no_mx["syntax_valid"] is True
    assert res_no_mx["mx_verified"] is False
    assert res_no_mx["verification_status"] == "syntax_only_unverified"
    assert res_no_mx["eligible_to_send"] is False

    # Irrelevant role mailbox rejected
    res_noreply = drip.validate_contact_email("noreply@realcompany.com", check_mx=True)
    assert res_noreply["verification_status"] == "irrelevant"
    assert res_noreply["eligible_to_send"] is False

    # Pre-seed an existing sent email and existing pdf contact for deduplication
    with db._get_conn() as conn:
        conn.execute(
            "INSERT INTO pdf_hr_outreach (email, name, company, designation, status) VALUES (?, ?, ?, ?, 'hold_review')",
            ("existing@dup.com", "Old", "DupCo", "HR"),
        )
        conn.execute(
            "INSERT INTO email_history (recipient_email, subject, body, email_type, status, sent_at) VALUES (?, 'Sub', 'Body', 'job_outreach', 'sent', CURRENT_TIMESTAMP)",
            ("alreadysent@corp.io",),
        )

    fake_rows = [
        {"sno": "1", "name": "Alice", "email": "alice@mxok.com", "designation": "Talent Lead", "company": "MxOk"},
        {"sno": "2", "name": "Alice Dup", "email": "alice@mxok.com", "designation": "Talent Lead", "company": "MxOk"},
        {"sno": "3", "name": "NoMX", "email": "bob@nomx.invalidtld", "designation": "HR", "company": "NoMxCo"},
        {"sno": "4", "name": "NoReply", "email": "noreply@mxok.com", "designation": "Bot", "company": "MxOk"},
        {"sno": "5", "name": "Existing", "email": "existing@dup.com", "designation": "HR", "company": "DupCo"},
        {"sno": "6", "name": "AlreadySent", "email": "alreadysent@corp.io", "designation": "HR", "company": "CorpIO"},
    ]

    def fake_mx(domain: str) -> bool:
        return domain == "mxok.com"

    with patch.object(drip, "extract_pdf_contacts", return_value=fake_rows), \
         patch.object(drip, "_check_domain_mx", side_effect=fake_mx):
        imp = drip.import_pdf_contacts("dummy.pdf", check_mx=True)

    assert imp["imported"] == 3  # alice@mxok.com, bob@nomx.invalidtld, noreply@mxok.com
    assert imp["verified"] == 1
    assert imp["syntax_only_unverified"] == 1
    assert imp["invalid"] == 1
    assert imp["duplicates"] == 3  # in-file dup + existing + alreadysent

    batch = db.get_pdf_hr_batch(limit=10, require_verified=True)
    assert len(batch) == 1
    assert batch[0]["email"] == "alice@mxok.com"


def test_03_approved_drip_queue_selection_and_mocked_smtp_dispatch(tmp_path):
    """T3 & T4: Staging never sends; unapproved/hold_review blocked; approved eligible drip invokes mocked SMTP."""
    db = _make_temp_db(tmp_path)
    resume = _create_valid_dummy_pdf(tmp_path / "resume.pdf")

    with db._get_conn() as conn:
        conn.execute(
            """
            INSERT INTO pdf_hr_outreach (email, name, company, designation, status, verification_status, is_test)
            VALUES ('hr@verified.ai', 'Priya', 'VerifiedAI', 'Talent Partner', 'pending', 'mx_verified', 0)
            """
        )
        conn.execute(
            """
            INSERT INTO pdf_hr_outreach (email, name, company, designation, status, verification_status, is_test)
            VALUES ('hold@unverified.ai', 'Hold', 'HoldAI', 'HR', 'hold_review', 'syntax_only_unverified', 0)
            """
        )

    drip_dry = DripService(db_manager=db, dry_run=True, resume_path=str(resume))
    with patch("services.scoring_service.ScoringService.generate_recruiter_email", return_value={
        "subject": "AI Engineer Inquiry",
        "body_text": "Hello Priya, attaching my resume.",
        "body_html": "<p>Hello Priya</p>",
    }):
        staged_ids = drip_dry.stage_pending_for_approval(limit=10, include_pdf=True)

    # Staging alone must NOT send any SMTP email and hold_review must NOT be staged
    assert len(staged_ids) == 1
    assert db.get_daily_sent_email_count() == 0

    qid = staged_ids[0]
    drip_live = DripService(db_manager=db, dry_run=False, resume_path=str(resume))
    drip_live.sender = EmailSender(
        gmail_address="sender@gmail.com",
        app_password="abcd efgh ijkl mnop",
        resume_path=str(resume),
        dry_run=False,
    )

    # Unapproved cannot send
    with pytest.raises(PermissionError, match="not 'approved'"):
        drip_live.send_approved_drip(qid)

    # Approve and verify mocked SMTP dispatch
    assert db.decide_approval(qid, "approved", "OK") is True

    mock_ssl = MagicMock()
    mock_ctx = mock_ssl.return_value.__enter__.return_value
    with patch("smtplib.SMTP_SSL", mock_ssl), patch("time.sleep"):
        res = drip_live.send_approved_drip(qid)

    assert res["status"] == "sent"
    assert res["dry_run"] is False
    # Verify normalized app password (spaces stripped) was passed to login
    mock_ctx.login.assert_called_once_with("sender@gmail.com", "abcdefghijklmnop")
    mock_ctx.send_message.assert_called_once()
    assert db.get_daily_sent_email_count() == 1

    # Manually crafted approved item pointing to hold_review unverified contact must still be refused
    q_bad = db.enqueue_for_approval(
        item_type="drip_email",
        reference_id="pdf:2",
        title="Bad Unverified",
        company="HoldAI",
        details="Blocked",
        preview_payload={
            "pdf_contact_id": 2,
            "recipient_email": "hold@unverified.ai",
            "company": "HoldAI",
            "source": "pdf_drip_campaign",
        },
    )
    db.decide_approval(q_bad, "approved")
    with pytest.raises(PermissionError):
        drip_live.send_approved_drip(q_bad)


def test_05_daily_limit_15_concurrency_and_restart(tmp_path):
    """T5: Enforce 15/day limit across concurrent workers and DB restarts; never count dry_run/test/failed."""
    db = _make_temp_db(tmp_path)
    resume = _create_valid_dummy_pdf(tmp_path / "resume.pdf")

    assert cfg.MAX_EMAILS_PER_DAY == 15
    assert cfg.DAILY_DRIP_LIMIT == 15

    # Insert 13 real sent + 5 dry_run + 5 synthetic test + 3 failed
    with db._get_conn() as conn:
        for i in range(13):
            conn.execute(
                "INSERT INTO email_history (recipient_email, subject, body, email_type, status, sent_at, is_test) VALUES (?, 'S', 'B', 'drip_outreach', 'sent', CURRENT_TIMESTAMP, 0)",
                (f"real{i}@co.com",),
            )
        for i in range(5):
            conn.execute(
                "INSERT INTO email_history (recipient_email, subject, body, email_type, status, sent_at, is_test) VALUES (?, 'S', 'B', 'drip_outreach', 'dry_run', CURRENT_TIMESTAMP, 0)",
                (f"dry{i}@co.com",),
            )
            conn.execute(
                "INSERT INTO email_history (recipient_email, subject, body, email_type, status, sent_at, is_test) VALUES (?, 'S', 'B', 'drip_outreach', 'sent', CURRENT_TIMESTAMP, 1)",
                (f"syn{i}@example.com",),
            )
        for i in range(3):
            conn.execute(
                "INSERT INTO email_history (recipient_email, subject, body, email_type, status, sent_at, is_test) VALUES (?, 'S', 'B', 'drip_outreach', 'failed', CURRENT_TIMESTAMP, 0)",
                (f"fail{i}@co.com",),
            )

    # Simulate process restart with new DatabaseManager instance
    db_restarted = DatabaseManager(str(tmp_path / "test_tracker.db"))
    assert db_restarted.get_daily_sent_email_count() == 13
    ok, _ = db_restarted.can_send_email()
    assert ok is True

    # Stage & approve 4 distinct contacts when only 2 quota slots remain (13/15)
    qids = []
    for i in range(4):
        qid = db_restarted.enqueue_for_approval(
            item_type="drip_email",
            reference_id=f"c_{i}",
            title=f"Race {i}",
            company=f"Co{i}",
            details="Race test",
            preview_payload={
                "recipient_email": f"race{i}@co.com",
                "company": f"Co{i}",
                "role": "ML",
                "subject": "Hi",
                "body_text": "Body",
            },
        )
        db_restarted.decide_approval(qid, "approved")
        qids.append(qid)

    # Concurrent claim race for same queue_id -> only 1 succeeds; across 4 items only 2 can claim (13 + 2 = 15)
    def claim_same():
        return db_restarted.claim_email_execution(qids[0], daily_limit=15)

    with ThreadPoolExecutor(max_workers=4) as ex:
        results_same = list(ex.map(lambda _: claim_same(), range(4)))
    same_item_tokens = [t for t in results_same if t is not None]
    assert len(same_item_tokens) == 1

    # Now 14 used (13 sent + 1 in-flight). Race remaining 3 queue IDs concurrently -> at most 1 more allowed!
    def claim_other(qid):
        return db_restarted.claim_email_execution(qid, daily_limit=15)

    with ThreadPoolExecutor(max_workers=3) as ex:
        other_tokens = list(ex.map(claim_other, qids[1:]))
    won_others = [t for t in other_tokens if t is not None]
    assert len(won_others) == 1

    # Quota is now 15 (13 sent + 2 in-flight): next claim blocked
    can_more, reason = db_restarted.can_send_email(limit=15)
    assert can_more is False
    assert "15" in reason


def test_06_duplicate_recipient_cross_posting_followup_and_suppression(tmp_path):
    """T6: Prevent cross-posting/cross-batch duplicates; allow explicit follow-up; enforce unsubscribe & bounce suppression."""
    db = _make_temp_db(tmp_path)
    resume = _create_valid_dummy_pdf(tmp_path / "resume.pdf")
    target_email = "hr@multirole.ai"
    _insert_verified_hr(db, target_email, company="MultiRole")

    # 1. Stage first cold_email for job A and send it
    email_svc = EmailService(db_manager=db, dry_run=False)
    email_svc.sender = EmailSender("s@gmail.com", "pw", resume_path=str(resume), dry_run=False)
    email_svc.resume_path = resume

    q1 = db.enqueue_for_approval(
        item_type="cold_email",
        reference_id="job_a_hash_1234",
        title="Job A",
        company="MultiRole",
        details="Job A outreach",
        preview_payload={"job_hash": "job_a_hash_1234", "recipient_email": target_email, "company": "MultiRole", "title": "ML"},
    )
    db.decide_approval(q1, "approved")
    with patch("smtplib.SMTP_SSL") as mock_ssl, patch("time.sleep"):
        mock_ssl.return_value.__enter__.return_value = MagicMock()
        res1 = email_svc.send_approved_outreach(q1)
    assert res1["status"] == "sent"

    # 2. Second distinct job posting B to same recipient is blocked from staging & sending
    with patch.object(email_svc, "discover_recruiter", return_value={"email": target_email, "verified": True, "source": "cache"}), \
         patch("services.scoring_service.ScoringService.generate_recruiter_email", return_value={"subject": "S", "body_text": "B", "body_html": "B"}):
        staged_b = email_svc.stage_outreach_for_approval({"company": "MultiRole", "title": "AI Eng", "job_url": "https://ex.com/b"})
    assert staged_b is None

    # Also blocked across drip_email batch
    with db._get_conn() as conn:
        conn.execute(
            "INSERT INTO csv_drip_contacts (company, name, email, role, status) VALUES ('MultiRole', 'HR', ?, 'AI', 'pending')",
            (target_email,),
        )
    drip = DripService(db_manager=db, dry_run=False, resume_path=str(resume))
    drip.sender = email_svc.sender
    drip_staged = drip.stage_pending_for_approval(limit=5, include_pdf=False)
    assert drip_staged == []

    # 3. Explicit legitimate follow-up is allowed when not suppressed
    q_follow = db.enqueue_for_approval(
        item_type="cold_email",
        reference_id="job_a_followup_1",
        title="Follow-up",
        company="MultiRole",
        details="Follow up",
        preview_payload={
            "job_hash": "job_a_hash_1234",
            "recipient_email": target_email,
            "company": "MultiRole",
            "title": "ML",
            "allow_followup": True,
            "followup_reason": "7_day_polite_followup",
        },
    )
    db.decide_approval(q_follow, "approved")
    with patch("smtplib.SMTP_SSL") as mock_ssl, patch("time.sleep"):
        mock_ssl.return_value.__enter__.return_value = MagicMock()
        res_f = email_svc.send_approved_outreach(q_follow)
    assert res_f["status"] == "sent"

    # 4. Unsubscribe reply suppresses recipient permanently (even explicit follow-ups blocked!)
    mock_unsub = {
        "sender": "HR <hr@multirole.ai>",
        "subject": "Re: Inquiry - Please unsubscribe me",
        "snippet": "Kindly remove me from your mailing list.",
        "classification": {"category": "general"},
    }
    with patch.object(email_svc.monitor, "fetch_inbox_activity", return_value=[mock_unsub]):
        mon = email_svc.run_inbox_monitor_cycle(days_back=1)
    assert mon["stats"]["unsubscribes_handled"] == 1

    suppressed, sup_reason = db.is_recipient_suppressed(target_email)
    assert suppressed is True
    assert sup_reason == "suppressed:unsubscribed"

    q_after_unsub = db.enqueue_for_approval(
        item_type="cold_email",
        reference_id="job_a_followup_2",
        title="Blocked Followup",
        company="MultiRole",
        details="Should fail",
        preview_payload={
            "recipient_email": target_email,
            "company": "MultiRole",
            "title": "ML",
            "allow_followup": True,
            "followup_reason": "followup",
        },
    )
    db.decide_approval(q_after_unsub, "approved")
    with pytest.raises(PermissionError):
        email_svc.send_approved_outreach(q_after_unsub)

    q_drip_sup = db.enqueue_for_approval(
        item_type="drip_email",
        reference_id="drip_sup_1",
        title="Blocked Drip",
        company="MultiRole",
        details="Blocked",
        preview_payload={
            "recipient_email": target_email,
            "company": "MultiRole",
            "role": "ML",
            "allow_followup": True,
            "followup_reason": "followup",
        },
    )
    db.decide_approval(q_drip_sup, "approved")
    with pytest.raises(PermissionError, match="suppressed:unsubscribed"):
        drip.send_approved_drip(q_drip_sup)


def test_07_smtp_auth_fail_fast_and_uncertain_delivery_handling(tmp_path):
    """T7: SMTPAuthenticationError never falls back to port 587 and hides password; post-DATA disconnect becomes 'uncertain' without blind retry."""
    db = _make_temp_db(tmp_path)
    resume = _create_valid_dummy_pdf(tmp_path / "resume.pdf")

    # Part A: Auth failure on SSL 465 must NOT try SMTP(587)
    sender = EmailSender("sender@gmail.com", "secret app pw 1234", resume_path=str(resume), dry_run=False)
    mock_ssl = MagicMock()
    mock_ssl_conn = mock_ssl.return_value.__enter__.return_value
    mock_ssl_conn.login.side_effect = smtplib.SMTPAuthenticationError(535, b"Invalid secret app pw 1234")

    mock_starttls = MagicMock()
    with patch("smtplib.SMTP_SSL", mock_ssl), patch("smtplib.SMTP", mock_starttls):
        with pytest.raises(smtplib.SMTPAuthenticationError):
            sender.send_cold_email("to@company.com", "ML Eng", "CompanyA")
    assert mock_starttls.call_count == 0
    assert sender._sanitize_error(Exception("failed with secretapppw1234")) == "failed with ***"

    # Part B: Post-DATA disconnect returns 'uncertain', logs email_history='uncertain', and prevents reclaim/retry
    q_unc = db.enqueue_for_approval(
        item_type="drip_email",
        reference_id="unc_1",
        title="Uncertain Test",
        company="UncCorp",
        details="Uncertain",
        preview_payload={"recipient_email": "uncertain@unccorp.com", "company": "UncCorp", "role": "AI", "subject": "S", "body_text": "B"},
    )
    db.decide_approval(q_unc, "approved")

    drip = DripService(db_manager=db, dry_run=False, resume_path=str(resume))
    drip.sender = EmailSender("sender@gmail.com", "abcdefghijklmnop", resume_path=str(resume), dry_run=False)

    mock_ssl2 = MagicMock()
    mock_ssl2_conn = mock_ssl2.return_value.__enter__.return_value
    mock_ssl2_conn.send_message.side_effect = smtplib.SMTPServerDisconnected("Connection lost after DATA")
    mock_starttls2 = MagicMock()

    with patch("smtplib.SMTP_SSL", mock_ssl2), patch("smtplib.SMTP", mock_starttls2), patch("time.sleep"):
        res = drip.send_approved_drip(q_unc)

    # Did NOT fall back to 587 or retry after DATA failure
    assert mock_starttls2.call_count == 0
    assert res["status"] == "uncertain"

    with db._get_conn() as conn:
        claim = conn.execute("SELECT final_status FROM email_execution_claims WHERE queue_id = ?", (q_unc,)).fetchone()
        eh = conn.execute("SELECT status FROM email_history WHERE queue_id = ?", (q_unc,)).fetchone()
    assert claim["final_status"] == "uncertain"
    assert eh["status"] == "uncertain"

    # Attempting to reclaim or resend is blocked
    assert db.claim_email_execution(q_unc) is None
    with pytest.raises(PermissionError, match="uncertain_previous_delivery"):
        drip.send_approved_drip(q_unc)


def test_08_dashboard_metrics_accuracy_and_explicit_drip_dispatch(tmp_path, monkeypatch):
    """T8: Dashboard API returns accurate 10-point metrics, excludes synthetic tests, and exposes explicit dispatch."""
    db_path = tmp_path / "dash_test.db"
    db = DatabaseManager(str(db_path))

    # Seed synthetic test + invalid + hold_review + verified + approved drip item + uncertain email
    with db._get_conn() as conn:
        conn.execute(
            "INSERT INTO pdf_hr_outreach (email, name, company, designation, status, verification_status, is_test) VALUES ('test_recruiter@tech.corp', 'Syn', 'Tech', 'HR', 'sent', 'synthetic_test', 1)"
        )
        conn.execute(
            "INSERT INTO pdf_hr_outreach (email, name, company, designation, status, verification_status, is_test) VALUES ('hold@co.com', 'Hold', 'Co', 'HR', 'hold_review', 'awaiting_review', 0)"
        )
        conn.execute(
            "INSERT INTO pdf_hr_outreach (email, name, company, designation, status, verification_status, is_test) VALUES ('bad@co.com', 'Bad', 'Co', 'HR', 'invalid', 'invalid', 0)"
        )
        conn.execute(
            "INSERT INTO pdf_hr_outreach (email, name, company, designation, status, verification_status, is_test) VALUES ('good@co.com', 'Good', 'Co', 'HR', 'pending', 'mx_verified', 0)"
        )
        conn.execute(
            "INSERT INTO email_history (recipient_email, subject, body, email_type, status, sent_at, is_test) VALUES ('test_limit@example.com', 'S', 'B', 'job_outreach', 'sent', CURRENT_TIMESTAMP, 1)"
        )
        conn.execute(
            "INSERT INTO email_history (recipient_email, subject, body, email_type, status, created_at, is_test) VALUES ('realunc@co.com', 'S', 'B', 'drip_outreach', 'uncertain', CURRENT_TIMESTAMP, 0)"
        )

    q_pending = db.enqueue_for_approval("drip_email", "pdf:4", "Pending Drip", "Co", "D", {"recipient_email": "good@co.com", "company": "Co"})
    q_approved = db.enqueue_for_approval(
        "drip_email",
        "c_99",
        "Approved Drip",
        "Co2",
        "D2",
        {"recipient_email": "approved@co2.com", "company": "Co2", "role": "AI"},
    )
    db.decide_approval(q_approved, "approved")

    import re as _re
    import dashboard.app as dash_app
    monkeypatch.setattr(cfg, "DB_PATH", str(db_path))
    monkeypatch.setattr(cfg, "DRY_RUN", True)
    monkeypatch.setattr(dash_app, "get_db", lambda: DatabaseManager(str(db_path)))
    dash_app.app.config.update(TESTING=True, WTF_CSRF_ENABLED=True)

    client = dash_app.app.test_client()
    login_page = client.get("/login")
    csrf_match = _re.search(rb'<meta name="csrf-token" content="([^"]+)"', login_page.data)
    assert csrf_match, "CSRF token meta tag not found"
    csrf_token = csrf_match.group(1).decode("utf-8")

    with client.session_transaction() as sess:
        sess["authenticated"] = True

    resp_stats = client.get("/api/drip-stats")
    assert resp_stats.status_code == 200
    d = resp_stats.get_json()
    assert d["total_contacts"] == 3  # excludes synthetic test row
    assert d["sent"] == 0  # synthetic 'sent' excluded
    assert d["sent_emails"] == 0
    assert d["uncertain_emails"] == 1
    assert d["verified_contacts"] == 1
    assert d["invalid_contacts"] == 1
    assert d["awaiting_review_contacts"] == 1
    assert d["messages_awaiting_approval"] == 1
    assert d["approved_awaiting_dispatch"] == 1
    assert d["remaining_daily_capacity"] == 15
    assert d["daily_quota"] == 15
    assert d["synthetic_test_contacts"] == 1
    assert d["synthetic_email_records"] == 1

    # Explicit dispatch action requires CSRF and works safely in DRY_RUN=True without sending live SMTP
    resume = _create_valid_dummy_pdf(tmp_path / "resume.pdf")
    monkeypatch.setattr(cfg, "RESUME_PATH", str(resume))
    resp_no_csrf = client.post(f"/api/drip/dispatch/{q_approved}")
    assert resp_no_csrf.status_code == 400
    resp_disp = client.post(
        f"/api/drip/dispatch/{q_approved}",
        headers={"X-CSRFToken": csrf_token},
    )
    assert resp_disp.status_code == 200
    disp_json = resp_disp.get_json()
    assert disp_json["dry_run"] is True
    assert disp_json["dispatch_result"]["status"] == "simulated_sent"

    resp_logs = client.get("/api/outreach/logs")
    assert resp_logs.status_code == 200
    logs_json = resp_logs.get_json()
    assert len(logs_json["logs"]) == 2
    assert len(logs_json["approved_ready"]) == 1


def test_09_hr_role_matching_and_individual_outreach_dispatch_isolation(tmp_path, monkeypatch):
    """T9: HR role matcher excludes irrelevant PDF designations; individual dispatch runs ONLY requested queue_id for both cold_email and drip_email."""
    db_path = tmp_path / "role_and_single_dispatch.db"
    db = DatabaseManager(str(db_path))
    resume = _create_valid_dummy_pdf(tmp_path / "resume.pdf")
    drip = DripService(db_manager=db, dry_run=True, resume_path=str(resume))

    # 1. Role matching verification
    assert drip.is_relevant_hr_role("Associate Director HR")[0] is True
    assert drip.is_relevant_hr_role("Senior Talent Acquisition Lead")[0] is True
    assert drip.is_relevant_hr_role("Engineering Manager")[0] is True
    assert drip.is_relevant_hr_role("Senior Tax Accountant")[0] is False
    assert drip.is_relevant_hr_role("Front Desk Receptionist")[0] is False

    fake_pdf_rows = [
        {"sno": "1", "name": "Priya", "email": "priya@techhr.com", "designation": "Talent Acquisition Manager", "company": "TechHR"},
        {"sno": "2", "name": "Ramesh", "email": "ramesh@techhr.com", "designation": "Senior Tax Accountant", "company": "TechHR"},
    ]
    with patch.object(drip, "extract_pdf_contacts", return_value=fake_pdf_rows), \
         patch.object(drip, "_check_domain_mx", return_value=True):
        imp = drip.import_pdf_contacts("dummy.pdf", check_mx=True)
    assert imp["verified"] == 1
    assert imp["invalid"] == 1  # irrelevant role rejected from verified pool

    with patch("services.scoring_service.ScoringService.generate_recruiter_email", return_value={"subject": "S", "body_text": "B", "body_html": "B"}):
        staged = drip.stage_pending_for_approval(limit=10, include_pdf=True)
    assert len(staged) == 1

    # 2. Individual dispatch isolation via /api/outreach/dispatch/<queue_id> (both cold_email and drip_email)
    cold_target = "hiring@verifiedcold.com"
    _insert_verified_hr(db, cold_target, company="VerifiedCold")
    q_cold_1 = db.enqueue_for_approval(
        item_type="cold_email",
        reference_id="job_hash_iso_1",
        title="Cold Iso 1",
        company="VerifiedCold",
        details="Iso 1",
        preview_payload={"job_hash": "job_hash_iso_1", "recipient_email": cold_target, "company": "VerifiedCold", "title": "ML"},
    )
    q_cold_2 = db.enqueue_for_approval(
        item_type="cold_email",
        reference_id="job_hash_iso_2",
        title="Cold Iso 2 (untouched)",
        company="OtherCo",
        details="Iso 2",
        preview_payload={"job_hash": "job_hash_iso_2", "recipient_email": "other@otherco.com", "company": "OtherCo", "title": "ML"},
    )
    q_drip_1 = staged[0]
    db.decide_approval(q_cold_1, "approved")
    db.decide_approval(q_cold_2, "approved")
    db.decide_approval(q_drip_1, "approved")

    import re as _re
    import dashboard.app as dash_app
    monkeypatch.setattr(cfg, "DB_PATH", str(db_path))
    monkeypatch.setattr(cfg, "RESUME_PATH", str(resume))
    monkeypatch.setattr(cfg, "DRY_RUN", False)
    monkeypatch.setattr(cfg, "GMAIL_ADDRESS", "sender@gmail.com")
    monkeypatch.setattr(cfg, "GMAIL_APP_PASSWORD", "abcdefghijklmnop")
    monkeypatch.setattr(dash_app, "get_db", lambda: DatabaseManager(str(db_path)))
    dash_app.app.config.update(TESTING=True, WTF_CSRF_ENABLED=True)

    client = dash_app.app.test_client()
    login_page = client.get("/login")
    csrf_token = _re.search(rb'<meta name="csrf-token" content="([^"]+)"', login_page.data).group(1).decode("utf-8")
    with client.session_transaction() as sess:
        sess["authenticated"] = True

    mock_ssl = MagicMock()
    mock_ssl.return_value.__enter__.return_value = MagicMock()
    with patch("smtplib.SMTP_SSL", mock_ssl), patch("time.sleep"), \
         patch.object(DripService, "dispatch_approved_batch", side_effect=AssertionError("Must never call batch dispatch!")):
        res_cold = client.post(f"/api/outreach/dispatch/{q_cold_1}", headers={"X-CSRFToken": csrf_token})
        assert res_cold.status_code == 200
        assert res_cold.get_json()["item_type"] == "cold_email"
        assert res_cold.get_json()["dispatch_result"]["status"] == "sent"

        res_drip = client.post(f"/api/outreach/dispatch/{q_drip_1}", headers={"X-CSRFToken": csrf_token})
        assert res_drip.status_code == 200
        assert res_drip.get_json()["item_type"] == "drip_email"
        assert res_drip.get_json()["dispatch_result"]["status"] == "sent"

    # Exactly 2 emails sent; q_cold_2 remained completely untouched with no execution claim!
    assert db.get_daily_sent_email_count() == 2
    with db._get_conn() as conn:
        claim_cold2 = conn.execute("SELECT 1 FROM email_execution_claims WHERE queue_id = ?", (q_cold_2,)).fetchone()
    assert claim_cold2 is None


def test_10_pdf_repair_cohort_rules_and_personalization(tmp_path):
    """T10: Verify column-shift/swap repair, cohort rules (sent/failed/invalid/irrelevant/dry_run+new), and per-recipient personalization."""
    db = _make_temp_db(tmp_path)
    resume = _create_valid_dummy_pdf(tmp_path / "resume.pdf")
    drip = DripService(db_manager=db, dry_run=True, resume_path=str(resume))

    # Seed shifted, swapped, sent, failed, invalid, and dry_run rows preserving exact IDs & dates
    with db._get_conn() as conn:
        conn.execute(
            "INSERT INTO pdf_hr_outreach (id, email, name, company, designation, sent_date, status, historical_status, is_test) VALUES (10, 'sent@co.com', '10', 'Sent HR', 'Head HR', '2026-06-09', 'hold_review', 'sent', 0)"
        )
        conn.execute(
            "INSERT INTO pdf_hr_outreach (id, email, name, company, designation, sent_date, status, historical_status, is_test) VALUES (11, 'fail@co.com', 'Fail HR', 'Director HR', 'FailCo', '2026-06-10', 'hold_review', 'failed', 0)"
        )
        conn.execute(
            "INSERT INTO pdf_hr_outreach (id, email, name, company, designation, sent_date, status, historical_status, is_test) VALUES (12, 'inv@co.com', '12', 'Inv HR', 'Head HR', '2026-06-11', 'hold_review', 'invalid', 0)"
        )
        conn.execute(
            "INSERT INTO pdf_hr_outreach (id, email, name, company, designation, sent_date, status, historical_status, is_test) VALUES (13, 'dry@co.com', '13', 'Chandini M', 'VP-People & Culture', '2026-09-07', 'hold_review', 'dry_run', 0)"
        )

    pdf_gt = [
        {"sno": "10", "name": "Sent HR", "email": "sent@co.com", "designation": "Head HR", "company": "SentCo"},
        {"sno": "11", "name": "Fail HR", "email": "fail@co.com", "designation": "Director HR", "company": "FailCo"},
        {"sno": "12", "name": "Inv HR", "email": "inv@co.com", "designation": "Head HR", "company": "InvCo"},
        {"sno": "13", "name": "Chandini M", "email": "dry@co.com", "designation": "VP-People & Culture", "company": "Moolya"},
        {"sno": "14", "name": "New HR", "email": "new@co.com", "designation": "Head of Talent Acquisition", "company": "NewCo"},
        {"sno": "15", "name": "Payroll Person", "email": "pay@co.com", "designation": "HEAD PAYROLL And Compliances", "company": "PayCo"},
    ]

    with patch.object(drip, "extract_pdf_contacts", return_value=pdf_gt), \
         patch.object(drip, "_check_domain_mx", return_value=True):
        rep = drip.repair_and_verify_pdf_cohort("dummy.pdf", check_mx=True)

    assert rep["repaired_shifted_or_swapped"] == 4
    assert rep["missing_imported"] == 2
    assert rep["historical_sent_paused"] == 1
    assert rep["historical_failed_quarantined"] == 1
    assert rep["invalid_suppressed"] == 1
    assert rep["irrelevant_excluded"] == 1
    assert rep["mx_verified"] == 2  # dry@co.com + new@co.com only

    # Verify original IDs, historical_status & sent_date preserved and names/companies fixed
    with db._get_conn() as conn:
        r13 = dict(conn.execute("SELECT * FROM pdf_hr_outreach WHERE id = 13").fetchone())
        r10 = dict(conn.execute("SELECT * FROM pdf_hr_outreach WHERE id = 10").fetchone())
    assert r13["name"] == "Chandini M" and r13["company"] == "Moolya" and r13["sent_date"] == "2026-09-07"
    assert r10["status"] == "hold_review" and r10["verification_status"] == "historical_sent_paused"
    assert db.is_recipient_suppressed("inv@co.com") == (True, "suppressed:invalid")

    # Stage 2 verified contacts -> check separate personalization & target role (never HR title!)
    from services.scoring_service import ScoringService
    with patch.object(ScoringService, "_call_gemini_with_retry", side_effect=RuntimeError("offline")):
        qids = drip.stage_pending_for_approval(limit=5, include_pdf=True, include_csv=False)
    assert len(qids) == 2

    with db._get_conn() as conn:
        p0 = json.loads(conn.execute("SELECT preview_payload FROM approval_queue WHERE id = ?", (qids[0],)).fetchone()[0])
        p1 = json.loads(conn.execute("SELECT preview_payload FROM approval_queue WHERE id = ?", (qids[1],)).fetchone()[0])
    assert "Hi Chandini M," in p0["body_text"]
    assert "Hi New HR," in p1["body_text"]
    assert "https://github.com/manoj333565" in p0["body_text"]
    assert "unsubscribe" in p0["body_text"].lower()
    assert "Application for VP-People" not in p0["subject"]
    assert p0["recipient_designation"] == "VP-People & Culture"
    assert p0["target_role"] in cfg.load_user_profile()["target_roles"]


def test_17_skill_presentation_separates_verified_and_resume_qualifications(tmp_path):
    """T17: Verify Group A verified proficiency and Group B unrated resume qualifications remain separate."""
    from services.scoring_service import ScoringService

    db = _make_temp_db(tmp_path)
    scoring = ScoringService(db_manager=db, mock_mode=True)
    pitch = scoring.generate_recruiter_email({
        "company": "Moolya",
        "title": "Python Developer",
        "target_role": "Python Developer",
        "recipient_name": "Chandini Mokthar",
        "recipient_designation": "VP-People & Culture",
    })

    bt = pitch["body_text"]
    bh = pitch["body_html"]

    assert "Verified Proficiency:" in bt
    assert "- Proficient: RAG, Agentic AI, Vector Databases" in bt
    assert "- Intermediate: LangChain, LangGraph, Hugging Face / Transformers, FastAPI" in bt
    assert "- Learning: Docker, PyTorch, TensorFlow" in bt
    assert "Additional Skills Listed in Resume Qualifications:" in bt
    assert "Python, SQL, PostgreSQL, MySQL, SQLite, Scikit-learn, MLOps" in bt

    # Ensure Group B skills are never placed on Proficient/Intermediate/Learning lines
    for line in bt.splitlines():
        if line.startswith("- Proficient:") or line.startswith("- Intermediate:") or line.startswith("- Learning:"):
            for grp_b in ("Python", "PostgreSQL", "MySQL", "SQLite", "Scikit-learn", "MLOps"):
                assert grp_b not in line

    assert "Verified Proficiency:" in bh
    assert "Additional Skills Listed in Resume Qualifications:" in bh
    assert "Python, SQL, PostgreSQL, MySQL, SQLite, Scikit-learn, MLOps" in bh


def test_18_approval_item_preview_api_and_xss_guard_assets(tmp_path, monkeypatch):
    """T18: Verify /api/approval-queue/<id> full preview payload, attachment metadata, missing-preview flags, and XSS UI guards."""
    import dashboard.app as dash_app

    db = _make_temp_db(tmp_path)
    resume = _create_valid_dummy_pdf(tmp_path / "resume.pdf")
    monkeypatch.setattr(cfg, "RESUME_PATH", str(resume))
    monkeypatch.setattr(cfg, "BASE_DIR", str(tmp_path))

    # Item 1: Complete preview with content review warning (e.g. Queue #222 scenario)
    qid_full = db.enqueue_for_approval(
        item_type="drip_email",
        reference_id="pdf:231",
        title="HR PDF Drip: SRINI PHARMACEUTICALS — Charan Singh (Python Developer)",
        company="SRINI PHARMACEUTICALS",
        details="Summary text",
        preview_payload={
            "recipient_name": "Charan Singh",
            "recipient_email": "charan@srinipharma.com",
            "recipient_designation": "HEAD /HR",
            "target_role": "Python Developer",
            "company": "SRINI PHARMACEUTICALS",
            "subject": "Python Developer Inquiry",
            "body_text": "Plain text body",
            "body_html": '<p>Safe HTML</p><script>alert("xss")</script><img src=x onerror=alert(1)>',
            "attachment_path": "resume.pdf",
            "requires_content_review": True,
            "review_warning": "Non-software business context",
        },
        score=8.5,
    )

    # Item 2: Incomplete preview (legacy GateCorp scenario)
    qid_incomplete = db.enqueue_for_approval(
        item_type="cold_email",
        reference_id="2d133866",
        title="Legacy Incomplete",
        company="GateCorp",
        details="Brief details only",
        preview_payload={"company": "GateCorp", "recipient_email": "careers@gatecorp.com"},
        score=7.0,
    )

    dash_app.app.config["TESTING"] = True
    monkeypatch.setattr(dash_app, "get_db", lambda: db)
    with dash_app.app.test_client() as client:
        with client.session_transaction() as sess:
            sess["authenticated"] = True

        resp_full = client.get(f"/api/approval-queue/{qid_full}")
        assert resp_full.status_code == 200
        item_full = resp_full.get_json()["item"]
        assert item_full["id"] == qid_full
        assert item_full["status"] == "pending"
        assert item_full["preview_payload"]["recipient_email"] == "charan@srinipharma.com"
        assert item_full["preview_payload"]["recipient_designation"] == "HEAD /HR"
        assert item_full["preview_payload"]["target_role"] == "Python Developer"
        assert item_full["preview_payload"]["requires_content_review"] is True
        assert item_full["attachment_info"]["exists"] is True
        assert item_full["attachment_info"]["is_pdf"] is True
        assert item_full["attachment_info"]["filename"] == "resume.pdf"

        resp_inc = client.get(f"/api/approval-queue/{qid_incomplete}")
        assert resp_inc.status_code == 200
        item_inc = resp_inc.get_json()["item"]
        assert "subject" not in item_inc["preview_payload"]
        assert "body_text" not in item_inc["preview_payload"]

        resp_missing = client.get("/api/approval-queue/999999")
        assert resp_missing.status_code == 404

    # Verify dashboard JS & HTML implement sandboxed iframe, HTML sanitizer, all fields, and batch confirmation guard
    js_src = Path("dashboard/static/js/dashboard.js").read_text(encoding="utf-8")
    html_src = Path("dashboard/templates/index.html").read_text(encoding="utf-8")
    assert "/api/approval-queue/${encodeURIComponent(itemId)}" in js_src
    assert "function sanitizeEmailHtml(" in js_src
    assert 'sandbox=""' in js_src
    assert "iframe.srcdoc" in js_src
    assert "Warning — Incomplete Preview Data" in js_src
    assert "Human Content Review Flagged" in js_src
    assert "btnDispatchApprovedDrip" in html_src and "btnDispatchApprovedDrip" in js_src
    assert "No approved drip emails ready to dispatch" in js_src
    assert "Confirm Drip Batch Dispatch" in js_src
    assert "will NEVER be dispatched" in js_src


def test_19_batch_dispatch_never_touches_pending_items_and_respects_quota(tmp_path):
    """T19: Verify POST /api/drip/dispatch-approved rejects pending items, enforces approval + quota + duplicates."""
    import dashboard.app as dash_app

    db = _make_temp_db(tmp_path)
    resume = _create_valid_dummy_pdf(tmp_path / "resume.pdf")
    drip = DripService(db_manager=db, dry_run=True, resume_path=str(resume))

    # Stage 2 pending drip items
    q_pending = db.enqueue_for_approval(
        item_type="drip_email",
        reference_id="1",
        title="Pending Drip",
        company="PendingCo",
        details="Pending item",
        preview_payload={
            "recipient_email": "pending@realco.com",
            "recipient_name": "Pat",
            "company": "PendingCo",
            "target_role": "Python Developer",
            "subject": "Sub",
            "body_text": "Body",
        },
        score=8.0,
    )
    q_approved = db.enqueue_for_approval(
        item_type="drip_email",
        reference_id="2",
        title="Approved Drip",
        company="ApprovedCo",
        details="Approved item",
        preview_payload={
            "recipient_email": "approved@realco.com",
            "recipient_name": "Alex",
            "company": "ApprovedCo",
            "target_role": "Python Developer",
            "subject": "Sub",
            "body_text": "Body",
        },
        score=8.0,
    )
    db.decide_approval(q_approved, "approved", "Human approved in test")

    # Run batch dispatch (dry_run=True) — ONLY q_approved is attempted; q_pending is completely untouched!
    summary = drip.dispatch_approved_batch(limit=15)
    assert summary["attempted"] == 1
    assert summary["simulated"] == 1
    assert summary["results"][0]["queue_id"] == q_approved

    item_p = db.get_approval_queue_item(q_pending)
    assert item_p["status"] == "pending"

    # Also ensure suppression blocks batch dispatch of approved items
    db.suppress_recipient("approved@realco.com", reason="unsubscribed", source="test")
    summary_blocked = drip.dispatch_approved_batch(limit=15)
    assert summary_blocked["blocked"] == 1
    assert summary_blocked["sent"] == 0

