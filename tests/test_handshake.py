"""Tests for core.handshake native Imark review handshake and state persistence."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

from core.comments import format_note
from core.handshake import (
    MAX_WAIT_SECONDS,
    STALE_SWEEP_SECONDS,
    HandshakeError,
    ReviewNotFoundError,
    ReviewRequest,
    ReviewValidationError,
    VerdictConflictError,
    acknowledge_decision,
    approved_feedback,
    consume_decision,
    default_pending_dir,
    format_review_prompt,
    poll_pending_reviews,
    record_review_decision,
    recover_reviews,
    request_review,
    send_back_feedback,
    wait_for_decision,
    withdraw,
)
from core.safety import SafetyError


def _make_mock_file_safety(
    blocked_reads: set[str] | None = None,
    denied_writes: set[str] | None = None,
) -> tuple[types.ModuleType, list[str], list[str]]:
    blocked_reads = set() if blocked_reads is None else blocked_reads
    denied_writes = set() if denied_writes is None else denied_writes
    read_calls: list[str] = []
    write_calls: list[str] = []

    mod = types.ModuleType("agent.file_safety")

    def get_read_block_error(path: str) -> str | None:
        read_calls.append(path)
        if os.path.basename(path) == ".env" or path in blocked_reads:
            return f"Access denied: {path} is protected"
        return None

    def get_write_denied_error(path: str, *, verb: str = "Write", entry: bool = False) -> str | None:
        write_calls.append(path)
        if os.path.basename(path) == ".env" or path in denied_writes:
            return f"{verb} denied: {path} is protected"
        return None

    mod.get_read_block_error = get_read_block_error  # type: ignore[attr-defined]
    mod.get_write_denied_error = get_write_denied_error  # type: ignore[attr-defined]
    return mod, read_calls, write_calls


def _make_mock_plugin_storage(hermes_home: Path) -> types.ModuleType:
    mod = types.ModuleType("plugins.plugin_storage")

    def plugin_data_dir(name: str) -> Path:
        root = hermes_home / "plugin-data" / name
        root.mkdir(parents=True, exist_ok=True)
        return root

    mod.plugin_data_dir = plugin_data_dir  # type: ignore[attr-defined]
    return mod


class HandshakeTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_ctx = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_ctx.name)
        self.hermes_home = self.tmp / "hermes_home"
        self.pending_dir = self.tmp / "pending"
        self.hermes_home.mkdir()
        self.pending_dir.mkdir()

        self.env_patcher = patch.dict(
            os.environ,
            {
                "HERMES_HOME": str(self.hermes_home),
                "IMARK_PENDING_DIR": str(self.pending_dir),
            },
        )
        self.env_patcher.start()

        self.blocked_reads: set[str] = set()
        self.denied_writes: set[str] = set()
        self.mock_fs, self.read_calls, self.write_calls = _make_mock_file_safety(
            self.blocked_reads, self.denied_writes
        )
        self.mock_ps = _make_mock_plugin_storage(self.hermes_home)

        agent_pkg = types.ModuleType("agent")
        agent_pkg.file_safety = self.mock_fs  # type: ignore[attr-defined]
        plugins_pkg = types.ModuleType("plugins")
        plugins_pkg.plugin_storage = self.mock_ps  # type: ignore[attr-defined]

        self.mod_patcher = patch.dict(
            sys.modules,
            {
                "agent": agent_pkg,
                "agent.file_safety": self.mock_fs,
                "plugins": plugins_pkg,
                "plugins.plugin_storage": self.mock_ps,
            },
        )
        self.mod_patcher.start()

    def tearDown(self) -> None:
        self.mod_patcher.stop()
        self.env_patcher.stop()
        self.tmp_ctx.cleanup()

    def _write_doc(self, name: str, text: str) -> Path:
        p = self.tmp / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p


class HandshakeTests(HandshakeTestBase):
    def test_request_and_native_decision_roundtrip_both_verdicts(self) -> None:
        doc = self._write_doc("plan.md", "# Plan\n\nBody text.\n")
        req = request_review(doc, pending_dir=self.pending_dir, by="hermes", session_id="sess-1")
        self.assertIsInstance(req, ReviewRequest)
        self.assertRegex(req.nonce, r"^[0-9a-f]{12}$")
        self.assertTrue(req.pending_file.exists())

        payload = json.loads(req.pending_file.read_text(encoding="utf-8"))
        self.assertEqual(payload["file"], os.path.abspath(doc))
        self.assertEqual(payload["by"], "hermes")
        self.assertTrue(payload["at"].endswith("Z"))

        # Nothing decided yet
        self.assertIsNone(consume_decision(req))

        # Native-shaped approve decision
        req.decision_file.write_text(
            json.dumps({"decision": "approve", "notes": 0, "at": "2026-11-26T12:00:00Z"}),
            encoding="utf-8",
        )
        res = consume_decision(req)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertTrue(res.approved)
        self.assertEqual(res.verdict, "approve")
        self.assertEqual(res.notes, [])
        # Decision is NOT discarded before delivery acknowledgement
        self.assertTrue(req.decision_file.exists())
        self.assertTrue(acknowledge_decision(req))
        self.assertFalse(req.pending_file.exists())
        self.assertFalse(req.decision_file.exists())

        # Second round: request-changes with a note in document
        req2 = request_review(doc, pending_dir=self.pending_dir, by="hermes", session_id="sess-1")
        note_block = format_note(
            quote="Body text.",
            body="Clarify step 2.",
            author="reviewer",
            date="2026-11-26T12:05:00Z",
        )
        doc.write_text(f"# Plan\n\nBody text.\n{note_block}\n", encoding="utf-8")
        req2.decision_file.write_text(
            json.dumps({"decision": "request-changes", "notes": 1, "at": "2026-11-26T12:06:00Z"}),
            encoding="utf-8",
        )
        res2 = consume_decision(req2)
        self.assertIsNotNone(res2)
        assert res2 is not None
        self.assertFalse(res2.approved)
        self.assertEqual(res2.verdict, "request-changes")
        self.assertEqual(len(res2.notes), 1)
        self.assertEqual(res2.notes[0]["body"], "Clarify step 2.")
        self.assertTrue(acknowledge_decision(req2))
        self.assertFalse(req2.pending_file.exists())
        self.assertFalse(req2.decision_file.exists())

    def test_preexisting_verdict_ignored_and_normalized_verdict_with_feedback_filtering(self) -> None:
        old_approve = format_note(
            quote="Approve!",
            body="From round 1",
            author="reviewer",
            date="2026-11-26T10:00:00Z",
        )
        old_resolved = format_note(
            quote="Old issue",
            body="Already fixed",
            author="reviewer",
            date="2026-11-26T10:01:00Z",
            resolved="2026-11-26",
        )
        doc = self._write_doc(
            "review.md",
            f"# Doc\n\nApprove! Old issue.\n{old_approve}\n{old_resolved}\n",
        )
        req = request_review(doc, pending_dir=self.pending_dir, by="hermes")
        # Preexisting verdict note MUST be ignored
        self.assertIsNone(consume_decision(req))

        # Add a new feedback note (including an orphan) and a normalized accented verdict "révisé"
        new_feedback = format_note(
            quote="Missing anchor text",
            body="What does this mean?",
            author="reviewer",
            date="2026-11-26T11:00:00Z",
        )
        new_verdict = format_note(
            quote="révisé",
            body="Please address the note.",
            author="reviewer",
            date="2026-11-26T11:01:00Z",
        )
        doc.write_text(
            f"# Doc\n\nApprove! Old issue.\n{old_approve}\n{old_resolved}\n{new_feedback}\n{new_verdict}\n",
            encoding="utf-8",
        )

        res = consume_decision(req)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertFalse(res.approved)
        self.assertEqual(res.verdict, "request-changes")
        self.assertEqual(res.source, "in_file_note")
        # Verdict notes (both old "Approve!" and new "révisé") and resolved note excluded
        self.assertEqual(len(res.notes), 1)
        self.assertEqual(res.notes[0]["quote"], "Missing anchor text")
        self.assertTrue(res.notes[0]["orphan"])

        fb = send_back_feedback(res, doc, tool_name="imark_review")
        self.assertIn("THE REVIEWER DID NOT APPROVE THIS. Do not rewrite anything yet.", fb)
        self.assertIn("1. Read every note below.", fb)
        self.assertIn("2. Before changing anything, reply to the reviewer.", fb)
        self.assertIn("3. If a note is ambiguous", fb)
        self.assertIn("4. If you think a note is wrong", fb)
        self.assertIn('5. When you act on a note, mark it done instead of deleting it: add', fb)
        self.assertIn("6. Only once every note is answered", fb)
        self.assertIn("rewrite and call imark_review again.", fb)
        self.assertIn("treat a note marked orphan as having lost its anchor", fb)
        self.assertIn("Please address the note.", fb)
        self.assertIn("Orphan — the quoted text is no longer in the document.", fb)
        acknowledge_decision(req)

    def test_duplicate_note_multiset(self) -> None:
        dup_note = format_note(
            quote="approve",
            body="round 1",
            author="reviewer",
            date="2026-11-26T09:00:00Z",
        )
        doc = self._write_doc("dup.md", f"# Title\n\napprove\n{dup_note}\n{dup_note}\n")
        req = request_review(doc, pending_dir=self.pending_dir, by="hermes")
        # Both preexisting identical notes are consumed by the multiset
        self.assertIsNone(consume_decision(req))

        # Adding a 3rd identical note makes multiset count exceed before_lines (3 > 2)
        doc.write_text(
            f"# Title\n\napprove\n{dup_note}\n{dup_note}\n{dup_note}\n",
            encoding="utf-8",
        )
        res = consume_decision(req)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertTrue(res.approved)
        self.assertEqual(res.source, "in_file_note")
        acknowledge_decision(req)

    def test_500ms_polling_mocked_clock_and_changed_source(self) -> None:
        doc = self._write_doc("poll.md", "# Poll\n\nParagraph.\n")
        req = request_review(doc, pending_dir=self.pending_dir, by="hermes")

        now = [100.0]
        sleeps: list[float] = []

        def fake_clock() -> float:
            return now[0]

        def fake_sleep(dt: float) -> None:
            sleeps.append(dt)
            now[0] += dt
            if len(sleeps) == 3:
                # Write in-file verdict on 3rd poll and bump mtime/size
                verdict_block = format_note(
                    quote="approved",
                    body="Looks good",
                    author="reviewer",
                    date="2026-11-26T12:10:00Z",
                )
                doc.write_text(f"# Poll\n\nParagraph.\n{verdict_block}\n", encoding="utf-8")

        res = wait_for_decision(
            req,
            timeout_s=10.0,
            poll_s=0.5,
            clock=fake_clock,
            sleep_fn=fake_sleep,
        )
        self.assertIsNotNone(res)
        assert res is not None
        self.assertTrue(res.approved)
        self.assertEqual(res.source, "in_file_note")
        self.assertEqual(sleeps, [0.5, 0.5, 0.5])
        acknowledge_decision(req)

    def test_stale_sweep_allowlist(self) -> None:
        old_time = time.time() - STALE_SWEEP_SECONDS - 60
        fresh_time = time.time() - 60

        stale_matches = [
            self.pending_dir / "0123456789ab.json",
            self.pending_dir / "0123456789ab.decision.json",
            self.pending_dir / "fedcba987654.md",
        ]
        fresh_match = self.pending_dir / "abcdef012345.json"
        non_matching = [
            self.pending_dir / "notes.md",
            self.pending_dir / "ABCDEF012345.json",  # uppercase hex
            self.pending_dir / "0123456789a.json",  # 11 hex chars
            self.pending_dir / "0123456789abc.json",  # 13 hex chars
            self.pending_dir / "0123456789ab.txt",
            self.pending_dir / "state.json",
        ]
        subdir = self.pending_dir / "0123456789ab.json.dir"
        subdir.mkdir()

        for p in stale_matches + non_matching:
            p.write_text("x", encoding="utf-8")
            os.utime(p, (old_time, old_time))
        os.utime(subdir, (old_time, old_time))

        fresh_match.write_text("{}", encoding="utf-8")
        os.utime(fresh_match, (fresh_time, fresh_time))

        doc = self._write_doc("sweep.md", "# Sweep\n")
        req = request_review(doc, pending_dir=self.pending_dir, by="hermes")

        for p in stale_matches:
            self.assertFalse(p.exists(), f"Expected stale {p.name} to be swept")
        self.assertTrue(fresh_match.exists())
        for p in non_matching:
            self.assertTrue(p.exists(), f"Non-matching {p.name} must not be deleted")
        self.assertTrue(subdir.is_dir())
        withdraw(req)

    def test_symlink_realpath_duplicate(self) -> None:
        real_doc = self._write_doc("real.md", "# Real\n")
        other_doc = self._write_doc("other.md", "# Other\n")
        link_a = self.tmp / "link_a.md"
        link_b = self.tmp / "link_b.md"
        os.symlink(real_doc, link_a)
        os.symlink(real_doc, link_b)

        req_other = request_review(other_doc, pending_dir=self.pending_dir, by="hermes")
        req1 = request_review(link_a, pending_dir=self.pending_dir, by="hermes", session_id="s1")
        req1.decision_file.write_text(
            json.dumps({"decision": "approve", "notes": 0, "at": "2026-11-26T12:00:00Z"}),
            encoding="utf-8",
        )

        # Second request via different symlink to same realpath removes req1 + req1.decision_file
        req2 = request_review(link_b, pending_dir=self.pending_dir, by="hermes", session_id="s2")
        self.assertFalse(req1.pending_file.exists())
        self.assertFalse(req1.decision_file.exists())
        self.assertTrue(req2.pending_file.exists())
        self.assertTrue(req_other.pending_file.exists())

        # Blocked symlink target is rejected by safety guard
        env_target = self._write_doc(".env", "SECRET=1\n")
        bad_link = self.tmp / "bad.md"
        os.symlink(env_target, bad_link)
        with self.assertRaises(SafetyError):
            request_review(bad_link, pending_dir=self.pending_dir, by="hermes")

        withdraw(req2)
        withdraw(req_other)

    def test_nonce_collision_retries_and_exhaustion(self) -> None:
        doc = self._write_doc("collide.md", "# Collide\n")
        existing = self.pending_dir / "aaaaaaaaaaaa.json"
        existing.write_text('{"file": "/unrelated/other.md"}', encoding="utf-8")

        with patch("core.handshake.secrets.token_hex", side_effect=["aaaaaaaaaaaa", "aaaaaaaaaaaa", "bbbbbbbbbbbb"]):
            req = request_review(doc, pending_dir=self.pending_dir, by="hermes")
            self.assertEqual(req.nonce, "bbbbbbbbbbbb")
            withdraw(req)

        with patch("core.handshake.secrets.token_hex", return_value="aaaaaaaaaaaa"):
            with self.assertRaises(HandshakeError):
                request_review(doc, pending_dir=self.pending_dir, by="hermes")

    def test_ephemeral_nonce_collision_preserves_foreign_md_and_cleans_own_md(self) -> None:
        foreign_md = self.pending_dir / "aaaaaaaaaaaa.md"
        foreign_bytes = b"---\nimark: review\ntitle: \"Other\"\n---\n\nForeign review.\n"
        foreign_md.write_bytes(foreign_bytes)

        with patch("core.handshake.secrets.token_hex", side_effect=["aaaaaaaaaaaa", "bbbbbbbbbbbb"]):
            req = request_review(content="# Mine\n", pending_dir=self.pending_dir, by="hermes")
            self.assertEqual(req.nonce, "bbbbbbbbbbbb")
            self.assertTrue(foreign_md.exists())
            self.assertEqual(foreign_md.read_bytes(), foreign_bytes)
            withdraw(req)

        # When our attempt created <nonce>.md and then <nonce>.json collided, our .md is cleaned up
        (self.pending_dir / "cccccccccccc.json").write_text('{"file": "/other.md"}', encoding="utf-8")
        with patch("core.handshake.secrets.token_hex", side_effect=["cccccccccccc", "dddddddddddd"]):
            req2 = request_review(content="# Mine 2\n", pending_dir=self.pending_dir, by="hermes")
            self.assertEqual(req2.nonce, "dddddddddddd")
            self.assertFalse((self.pending_dir / "cccccccccccc.md").exists())
            withdraw(req2)

    def test_unreadable_target_defers_decision_until_readable(self) -> None:
        doc = self._write_doc("unreadable.md", "# Doc\n\nTarget text.\n")
        req = request_review(doc, pending_dir=self.pending_dir, by="hermes", session_id="sess-unreadable")

        note_block = format_note(
            quote="Target text.",
            body="Need more detail.",
            author="reviewer",
            date="2026-11-26T12:05:00Z",
        )
        doc.write_text(f"# Doc\n\nTarget text.\n{note_block}\n", encoding="utf-8")
        req.decision_file.write_text(
            json.dumps({"decision": "request-changes", "notes": 1, "at": "2026-11-26T12:06:00Z"}),
            encoding="utf-8",
        )

        orig_mode = doc.stat().st_mode
        try:
            os.chmod(doc, 0o000)
            # First consume while unreadable must return None and leave state pending
            self.assertIsNone(consume_decision(req))
            self.assertTrue(req.decision_file.exists())
            recovered = recover_reviews(session_id="sess-unreadable")
            self.assertEqual(len(recovered), 1)
            self.assertIsNone(recovered[0][1])
        finally:
            os.chmod(doc, orig_mode)

        # Second consume once readable delivers the decision with its note
        res = consume_decision(req)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertFalse(res.approved)
        self.assertEqual(res.verdict, "request-changes")
        self.assertEqual(len(res.notes), 1)
        self.assertEqual(res.notes[0]["body"], "Need more detail.")
        self.assertTrue(acknowledge_decision(req))

    def test_timeouts_bounded_390s_and_recoverable_pending_state(self) -> None:
        doc = self._write_doc("timeout.md", "# Timeout\n")
        req = request_review(doc, pending_dir=self.pending_dir, by="hermes", session_id="sess-timeout")

        now = [0.0]
        sleeps: list[float] = []

        def fake_clock() -> float:
            return now[0]

        def fake_sleep(dt: float) -> None:
            sleeps.append(dt)
            now[0] += dt

        # Passing timeout_s > 390 must be capped at MAX_WAIT_SECONDS (390.0)
        res = wait_for_decision(
            req,
            timeout_s=9999.0,
            poll_s=100.0,
            clock=fake_clock,
            sleep_fn=fake_sleep,
        )
        self.assertIsNone(res)
        self.assertEqual(now[0], MAX_WAIT_SECONDS)
        self.assertEqual(sleeps, [100.0, 100.0, 100.0, 90.0])

        # Pending request and state remain recoverable
        self.assertTrue(req.pending_file.exists())
        recovered = recover_reviews(session_id="sess-timeout")
        self.assertEqual(len(recovered), 1)
        rec_req, rec_dec = recovered[0]
        self.assertEqual(rec_req.nonce, req.nonce)
        self.assertIsNone(rec_dec)

        # Later decision can still be consumed using recovered request
        rec_req.decision_file.write_text(
            json.dumps({"decision": "approve", "notes": 0, "at": "2026-11-26T13:00:00Z"}),
            encoding="utf-8",
        )
        final = consume_decision(rec_req)
        self.assertIsNotNone(final)
        assert final is not None
        self.assertTrue(final.approved)
        self.assertTrue(acknowledge_decision(rec_req))

    def test_malformed_files(self) -> None:
        # Malformed <nonce>.json in pending_dir must not break request_review
        (self.pending_dir / "111111111111.json").write_text("{bad json", encoding="utf-8")
        (self.pending_dir / "222222222222.json").write_text('{"file": 123}', encoding="utf-8")

        # Malformed reviews.json state file must recover cleanly
        state_dir = self.hermes_home / "plugin-data" / "imark"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "reviews.json").write_text("{corrupt", encoding="utf-8")

        doc = self._write_doc("malformed.md", "# Malformed\n")
        req = request_review(doc, pending_dir=self.pending_dir, by="hermes", session_id="s-mal")

        # Malformed decision file is ignored (returns None, does not crash)
        req.decision_file.write_text("{not valid json", encoding="utf-8")
        self.assertIsNone(consume_decision(req))
        req.decision_file.write_text(json.dumps({"decision": "unknown"}), encoding="utf-8")
        self.assertIsNone(consume_decision(req))

        # Valid decision still succeeds afterwards
        req.decision_file.write_text(
            json.dumps({"decision": "approve", "notes": 0, "at": "2026-11-26T12:00:00Z"}),
            encoding="utf-8",
        )
        res = consume_decision(req)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertTrue(res.approved)
        acknowledge_decision(req)

    def test_ephemeral_content_and_multifile_cleanup(self) -> None:
        # 1. Content input -> ephemeral <nonce>.md with frontmatter + ## Decision footer
        req_content = request_review(
            content="# My Plan\n\nStep 1.\n",
            title="Plan Alpha",
            pending_dir=self.pending_dir,
            by="hermes: agent\nv1",
            session_id="s-eph",
        )
        self.assertTrue(req_content.ephemeral)
        self.assertRegex(req_content.target.name, r"^[0-9a-f]{12}\.md$")
        text = req_content.target.read_text(encoding="utf-8")
        self.assertIn("imark: review", text)
        self.assertIn('title: "Plan Alpha"', text)
        self.assertIn('by: "hermes: agent\\nv1"', text)
        self.assertIn("## Decision", text)

        # Approve -> ephemeral .md is cleaned up on ack
        req_content.decision_file.write_text(
            json.dumps({"decision": "approve", "notes": 0, "at": "2026-11-26T12:00:00Z"}),
            encoding="utf-8",
        )
        res = consume_decision(req_content)
        self.assertIsNotNone(res)
        self.assertTrue(acknowledge_decision(req_content))
        self.assertFalse(req_content.target.exists())

        # 2. Multi-file input -> guarded source reads, frontmatter fenced, kept on request-changes
        f1 = self._write_doc("a.md", "---\ntitle: Doc A\n---\n\nAlpha\n")
        f2 = self._write_doc("b.md", "Beta\n")
        req_multi = request_review([f1, f2], pending_dir=self.pending_dir, by="hermes")
        self.assertTrue(req_multi.ephemeral)
        multi_text = req_multi.target.read_text(encoding="utf-8")
        self.assertIn("```yaml\ntitle: Doc A\n```", multi_text)
        self.assertIn("Alpha", multi_text)
        self.assertIn("Beta", multi_text)
        self.assertIn("## Decision", multi_text)
        self.assertIn(str(f1.resolve()), self.read_calls)

        req_multi.decision_file.write_text(
            json.dumps({"decision": "request-changes", "notes": 0, "at": "2026-11-26T12:01:00Z"}),
            encoding="utf-8",
        )
        res_multi = consume_decision(req_multi)
        self.assertIsNotNone(res_multi)
        assert res_multi is not None
        self.assertFalse(res_multi.approved)
        self.assertTrue(acknowledge_decision(req_multi))
        # Sent-back ephemeral stays for agent to read notes
        self.assertTrue(req_multi.target.exists())

        # Guarded source read rejects non-markdown / protected files in multi-file
        bad = self._write_doc("secret.txt", "nope")
        with self.assertRaises(SafetyError):
            request_review([f1, bad], pending_dir=self.pending_dir, by="hermes")

    def test_session_state_recovery_and_duplication_races(self) -> None:
        doc = self._write_doc("race.md", "# Race\n")
        req = request_review(doc, pending_dir=self.pending_dir, by="hermes", session_id="sess-race")
        req.decision_file.write_text(
            json.dumps({"decision": "approve", "notes": 0, "at": "2026-11-26T12:00:00Z"}),
            encoding="utf-8",
        )

        # First consume persists "decided" state without discarding decision
        d1 = consume_decision(req)
        d2 = consume_decision(req)
        self.assertIsNotNone(d1)
        self.assertEqual(d1, d2)

        # Simulated crash before ack: recover_reviews surfaces unacknowledged decision + session_id
        recovered = recover_reviews(session_id="sess-race")
        self.assertEqual(len(recovered), 1)
        rec_req, rec_dec = recovered[0]
        self.assertEqual(rec_req.nonce, req.nonce)
        self.assertIsNotNone(rec_dec)
        assert rec_dec is not None
        self.assertTrue(rec_dec.approved)

        # Racing acknowledge_decision: first succeeds, second returns False
        self.assertTrue(acknowledge_decision(rec_req))
        self.assertFalse(acknowledge_decision(rec_req))
        self.assertIsNone(consume_decision(rec_req))
        self.assertEqual(recover_reviews(session_id="sess-race"), [])

    def test_multiprocess_consume_and_acknowledge_exactly_once(self) -> None:
        doc = self._write_doc("mprace.md", "# MP Race\n")
        req = request_review(doc, pending_dir=self.pending_dir, by="hermes", session_id="sess-mp")
        req.decision_file.write_text(
            json.dumps({"decision": "approve", "notes": 0, "at": "2026-11-26T12:00:00Z"}),
            encoding="utf-8",
        )

        worker_code = (
            "import json, os, sys, types\n"
            "from pathlib import Path\n"
            "hermes_home = Path(os.environ['HERMES_HOME'])\n"
            "fs = types.ModuleType('agent.file_safety')\n"
            "fs.get_read_block_error = lambda p: None\n"
            "fs.get_write_denied_error = lambda p, **kw: None\n"
            "ps = types.ModuleType('plugins.plugin_storage')\n"
            "ps.plugin_data_dir = lambda name: (hermes_home / 'plugin-data' / name)\n"
            "agent_pkg = types.ModuleType('agent')\n"
            "agent_pkg.file_safety = fs\n"
            "plugins_pkg = types.ModuleType('plugins')\n"
            "plugins_pkg.plugin_storage = ps\n"
            "sys.modules.update({'agent': agent_pkg, 'agent.file_safety': fs, 'plugins': plugins_pkg, 'plugins.plugin_storage': ps})\n"
            "from core.handshake import ReviewRequest, acknowledge_decision, consume_decision\n"
            "req = ReviewRequest.from_dict(json.loads(sys.argv[1]))\n"
            "dec = consume_decision(req)\n"
            "acked = acknowledge_decision(req) if dec is not None else False\n"
            "print(json.dumps({'decided': dec is not None, 'acked': acked}))\n"
        )
        req_json = json.dumps(req.to_dict())
        repo_root = str(Path(__file__).resolve().parent.parent)
        env = dict(os.environ)
        env["PYTHONPATH"] = repo_root
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", worker_code, req_json],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            for _ in range(4)
        ]
        results = []
        for p in procs:
            out, err = p.communicate(timeout=15)
            self.assertEqual(p.returncode, 0, msg=err)
            results.append(json.loads(out.strip()))

        self.assertEqual(sum(1 for r in results if r["acked"]), 1)
        self.assertGreaterEqual(sum(1 for r in results if r["decided"]), 1)

    def test_default_pending_dir_fallback(self) -> None:
        with patch.dict(os.environ, {"IMARK_PENDING_DIR": ""}, clear=False):
            self.assertEqual(default_pending_dir(), Path.home() / ".imark" / "pending")

    def test_record_review_decision_validation_idempotency_and_prompts(self) -> None:
        doc = self.tmp / "plan.md"
        orphan_note = format_note(
            quote="missing phrase",
            body="Check this",
            author="reviewer",
            date="2026-11-26T12:00:00Z",
        )
        doc.write_text("# Plan\n\nBody text.\n\n" + orphan_note + "\n", encoding="utf-8")
        other = self.tmp / "other.md"
        other.write_text("# Other\n", encoding="utf-8")

        req = request_review(doc, session_id="sess-1", profile="default")

        # Validation failures
        with self.assertRaises(ReviewNotFoundError):
            record_review_decision(nonce="000000000000", decision="approve")
        with self.assertRaises(ReviewValidationError) as ctx_prof:
            record_review_decision(nonce=req.nonce, decision="approve", profile="other-prof")
        self.assertEqual(ctx_prof.exception.code, "profile_mismatch")
        with self.assertRaises(ReviewValidationError) as ctx_sess:
            record_review_decision(nonce=req.nonce, decision="approve", session_id="sess-2")
        self.assertEqual(ctx_sess.exception.code, "session_mismatch")
        with self.assertRaises(ReviewValidationError) as ctx_path:
            record_review_decision(nonce=req.nonce, decision="approve", path=other)
        self.assertEqual(ctx_path.exception.code, "path_mismatch")

        # Approve records native-compatible .decision.json without deleting pending files
        rec_req, dec, delivery_state, newly = record_review_decision(
            nonce=req.nonce,
            decision="approve",
            session_id="sess-1",
            path=doc,
            profile="default",
        )
        self.assertTrue(newly)
        self.assertEqual(delivery_state, "decided")
        self.assertEqual(rec_req.nonce, req.nonce)
        self.assertTrue(req.pending_file.exists())
        self.assertTrue(req.decision_file.exists())
        native_payload = json.loads(req.decision_file.read_text(encoding="utf-8"))
        self.assertEqual(native_payload["decision"], "approve")

        # Approved prompt includes active notes and orphan warning
        prompt = format_review_prompt(dec, doc)
        self.assertIn("APPROVED", prompt)
        self.assertIn("missing phrase", prompt)
        self.assertIn("orphan", prompt.lower())

        # Repeated same verdict is idempotent; switching verdict raises VerdictConflictError
        _, dec2, ds2, newly2 = record_review_decision(nonce=req.nonce, decision="approve")
        self.assertFalse(newly2)
        self.assertEqual(ds2, "decided")
        self.assertEqual(dec2.verdict, "approve")
        with self.assertRaises(VerdictConflictError):
            record_review_decision(nonce=req.nonce, decision="request-changes")

        # Acknowledge cleans up pending files; repeated decide sees acknowledged
        self.assertTrue(acknowledge_decision(req))
        self.assertFalse(req.pending_file.exists())
        self.assertFalse(req.decision_file.exists())
        _, _, ds3, newly3 = record_review_decision(nonce=req.nonce, decision="approve")
        self.assertFalse(newly3)
        self.assertEqual(ds3, "acknowledged")

    def test_poll_pending_reviews_detects_verdict_word_once_and_preserves_notes(self) -> None:
        doc = self.tmp / "spec.md"
        preexisting = format_note(
            quote="revise",
            body="Old verdict",
            author="reviewer",
            date="2026-11-25T10:00:00Z",
        )
        doc.write_text("# Spec\n\nrevise this later\n\n" + preexisting + "\n", encoding="utf-8")

        req = request_review(doc, session_id="sess-a", profile="default")
        # Preexisting verdict word is ignored
        self.assertEqual(poll_pending_reviews(), [])

        # Add a feedback note + a new 'revise' verdict note
        feedback = format_note(
            quote="this later",
            body="Clarify section 2",
            author="reviewer",
            date="2026-11-26T12:01:00Z",
        )
        verdict = format_note(
            quote="revise",
            body="",
            author="reviewer",
            date="2026-11-26T12:02:00Z",
        )
        doc.write_text(
            doc.read_text(encoding="utf-8") + "\n" + feedback + "\n" + verdict + "\n",
            encoding="utf-8",
        )

        newly = poll_pending_reviews()
        self.assertEqual(len(newly), 1)
        got_req, got_dec = newly[0]
        self.assertEqual(got_req.nonce, req.nonce)
        self.assertFalse(got_dec.approved)
        self.assertEqual(got_dec.source, "in_file_note")
        self.assertEqual(len(got_dec.notes), 1)
        self.assertEqual(got_dec.notes[0]["body"], "Clarify section 2")

        # Subsequent poll does not duplicate transition
        self.assertEqual(poll_pending_reviews(), [])
        fb = format_review_prompt(got_dec, doc)
        self.assertIn("THE REVIEWER DID NOT APPROVE THIS", fb)
        self.assertIn("Clarify section 2", fb)
        self.assertIn("orphan", fb.lower())
