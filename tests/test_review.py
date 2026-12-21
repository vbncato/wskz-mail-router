"""Offline regressions for model replies, Reply-To and E2E measurement. No live services."""
import email
import io
import unittest
from contextlib import redirect_stdout
from email import policy
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from app import main, ollama
from tests import e2e, evaluate, smoke
from tests.test_flow import Base, FakeSMTP, S06, SENDER, call, ollama_answer


class AdapterChecks(Base):
    def test_bad_finish_type_is_a_controlled_refusal(self):
        for reason in ([], {}, ["stop"], {"value": "stop"}):
            with self.subTest(reason=reason):
                self.answer = ollama_answer([call(smoke.EXPECTED)], done_reason=reason)
                client = TestClient(main.app, raise_server_exceptions=False)
                self.addCleanup(client.close)
                result = client.post("/api/v1/messages", json={"email": SENDER, "message": S06})
                self.assertNoSmtp()
                self.assertEqual(result.status_code, 502)
                self.assertEqual(result.json()["error"], "invalid_tool_call")

    def test_warmup_refuses_broken_answers(self):
        def warm(body):
            adapter = httpx.MockTransport(lambda req: httpx.Response(200, json=body))
            with httpx.Client(base_url="http://ollama", transport=adapter) as client:
                ollama.warm_up(client, main.MODEL, "start", {}, 5)

        warm(ollama_answer(done_reason="length", eval_count=1))
        for bad in (ollama_answer(error="load failed"), {"done": True}):
            with self.subTest(bad=bad):
                with self.assertRaises((ollama.ModelBadResponse, ollama.ModelUnavailable)):
                    warm(bad)
        self.assertNoSmtp()

    def test_reply_to_is_serializable_or_rejected_early(self):
        for sender in ("Anna+PL@EXAMPLE.COM", "łukasz@example.com", "zofia@żółć.pl"):
            with self.subTest(sender=sender):
                FakeSMTP.reset()
                self.model_requests.clear()
                response = self.post({"email": sender, "message": S06})
                if not sender.isascii() and response.status_code == 422:
                    self.assertFalse(self.model_requests)
                    self.assertNoSmtp()
                    continue
                self.assertEqual(response.status_code, 200)
                hdr = email.message_from_bytes(FakeSMTP.sent[0]["data"], policy=policy.default)["Reply-To"]
                self.assertFalse(hdr.defects)
                self.assertEqual(str(hdr), sender)


class ReportChecks(unittest.TestCase):
    def test_smoke_checks_api_contract(self):
        good = {"http_status": 200, "status": "accepted_by_smtp", "request_id": "a" * 32,
                "message_id": "<" + "a" * 32 + "@router.example.com>", "api_ms": 100,
                "tool_call": {"name": "send_email", "count": 1}, "to": smoke.EXPECTED}
        checked = dict(ok=True, found=True, single_copy=True, mail_ms=105, poll_ms=5, to=True,
                       reply_to=True, ids=True, body=True, no_cc_bcc=True)
        for changes in ({}, {"status": "pending"}, {"tool_call": {"name": "other", "count": 1}},
                        {"tool_call": {"name": "send_email", "count": 2}},
                        {"tool_call": {"name": "send_email", "count": True}},
                        {"message_id": "<wrong@router.example.com>"}):
            with self.subTest(changes=changes), redirect_stdout(io.StringIO()), \
                    patch.object(smoke, "post_message", return_value={**good, **changes}), \
                    patch.object(smoke, "verify_mail", return_value=checked):
                self.assertEqual(smoke.main(), 1 if changes else 0)

    def test_transport_is_separate_from_correct_delivery(self):
        row = dict(expected="it", actual="it", http_status=200, api_ms=100,
                   valid_call=True, mail_ok=True, correct=True, error=None, reason=None)
        bad = dict(row, actual="kadry", correct=False, api_ms=200)
        timeout = dict(row, actual=None, correct=False, http_status=504, api_ms=180000,
                       valid_call=False, mail_ok=False, error="model_timeout")
        stats = evaluate.summarize([row, bad, timeout], 3)
        self.assertEqual(stats["http_to_mail_ok"], 1)
        self.assertEqual(stats["mail_verified"], 2)

    def test_time_sample_includes_failures(self):
        row = dict(expected="it", actual="it", http_status=200, api_ms=100,
                   valid_call=True, mail_ok=True, correct=True, error=None, reason=None)
        timeout = dict(row, actual=None, correct=False, http_status=504, api_ms=180000,
                       valid_call=False, mail_ok=False, error="model_timeout")
        stats = evaluate.summarize([row, timeout], 2)
        self.assertEqual((stats["api_ms_n"], stats["api_ms_p95"]), (2, 180000))

    def test_poll_time_does_not_replace_end_to_end_time(self):
        result = dict(message_id="<a@router.example.com>", request_id="a", to=smoke.EXPECTED,
                      api_ms=2400, _started=100.0)
        msg = email.message.EmailMessage()
        for key, value in [("To", result["to"]), ("Reply-To", SENDER), ("Message-ID", result["message_id"]),
                           ("X-Request-ID", "a")]:
            msg[key] = value
        text = "Pierwsza linia\r\nDruga linia"
        msg.set_content(text)
        detail = {"ID": "1", "MessageID": result["message_id"], "To": [{"Address": result["to"]}],
                  "ReplyTo": [{"Address": SENDER}]}
        replies = [{"messages": [detail], "messages_count": 1}, msg.as_bytes(policy=policy.SMTP), detail]
        with patch.object(e2e, "_get", side_effect=replies), patch.object(e2e, "time") as clock:
            clock.monotonic.side_effect = [102.400, 102.405, 102.405]
            checks = e2e.verify_mail(result, SENDER, text)
        self.assertEqual(checks["mail_ms"], 2405)
        self.assertEqual(checks["poll_ms"], 5)
        self.assertTrue(checks["ok"])
