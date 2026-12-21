"""SIMULATION: the real HTTP handler, validator and SMTP code with a fake Ollama and a fake SMTP server.
These tests never prove a live tool call; they prove that every wrong answer leads to zero SMTP traffic.

Run inside the image:  python -m unittest discover -s tests -t . -v
"""

import copy
import email
import json
import smtplib
import threading
import unittest
from email import policy
from unittest import mock

import httpx
from fastapi.testclient import TestClient

from app import mail, main, routing

S06 = "Nie mogę zalogować się do systemu urlopowego. Proszę o pomoc z dostępem."
SENDER = "anna.nowak+demo@example.com"
ALLOWED_FROM_TASK = ["human-resources@example.com", "help-desk@example.com", "it@example.com",
                     "kadry@example.com", "other@example.com"]  # typed from the task, independent of app code


class FakeSMTP:
    """Counts clients, RCPT and DATA separately. Behaviour is switched per test through class attributes."""
    clients = rcpts = datas = ehlos = 0
    sent: list = []
    rcpt_code, data_result, quit_error, connect_error = 250, (250, b"queued"), None, None
    lock = threading.Lock()

    @classmethod
    def reset(cls):
        cls.clients = cls.rcpts = cls.datas = cls.ehlos = 0
        cls.sent = []
        cls.rcpt_code, cls.data_result, cls.quit_error, cls.connect_error = 250, (250, b"queued"), None, None

    def __init__(self, host, port, timeout=None):
        if FakeSMTP.connect_error:
            raise FakeSMTP.connect_error
        with FakeSMTP.lock:
            FakeSMTP.clients += 1
        self.rcpt_to = []

    def ehlo(self):
        with FakeSMTP.lock:
            FakeSMTP.ehlos += 1
        return 250, b"ok"

    def mail(self, sender):
        return 250, b"ok"

    def rcpt(self, recipient):
        with FakeSMTP.lock:
            FakeSMTP.rcpts += 1
        self.rcpt_to.append(recipient)
        return FakeSMTP.rcpt_code, b"rcpt"

    def data(self, data):
        with FakeSMTP.lock:
            FakeSMTP.datas += 1
            FakeSMTP.sent.append({"rcpt": list(self.rcpt_to), "data": data})
        if isinstance(FakeSMTP.data_result, Exception):
            raise FakeSMTP.data_result
        return FakeSMTP.data_result

    def quit(self):
        if FakeSMTP.quit_error:
            raise FakeSMTP.quit_error
        return 221, b"bye"

    def close(self):
        pass


def call(to, name="send_email"):
    # Shape observed from Ollama 0.40.23 for qwen3:4b-instruct: id + function{index, name, arguments}.
    return {"id": "call_x1", "function": {"index": 0, "name": name, "arguments": {"to": to}}}


def ollama_answer(tool_calls=None, content="", **top):
    """Realistic successful /api/chat body (fields as returned by Ollama 0.40.23)."""
    message = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    body = {"model": "qwen3:4b-instruct", "created_at": "2026-12-18T14:00:00Z", "message": message,
            "done": True, "done_reason": "stop", "total_duration": 3_000_000_000, "load_duration": 50_000_000,
            "prompt_eval_count": 60, "prompt_eval_duration": 400_000_000, "eval_count": 18,
            "eval_duration": 1_900_000_000}
    body.update(top)
    return body


class Base(unittest.TestCase):
    def setUp(self):
        FakeSMTP.reset()
        self.model_requests = []
        self.answer = ollama_answer([call("help-desk@example.com")])

        def handler(request: httpx.Request):
            payload = json.loads(request.content)
            self.model_requests.append(payload)
            answer = self.answer(payload) if callable(self.answer) else self.answer
            return httpx.Response(200, json=answer)

        main.app.state.ollama = httpx.Client(base_url="http://ollama", transport=httpx.MockTransport(handler))
        patcher = mock.patch("app.mail.smtplib.SMTP", FakeSMTP)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(main.app)

    def post(self, body):
        return self.client.post("/api/v1/messages", json=body)

    def assertNoSmtp(self):
        self.assertEqual((FakeSMTP.clients, FakeSMTP.rcpts, FakeSMTP.datas), (0, 0, 0))


class HappyPath(Base):
    def test_valid_call_sends_one_mail_with_original_text_and_reply_to(self):
        text = "Linia 1: zażółć gęślą jaźń \"cytat\" + plus\n.kropka na początku\n\nBcc: ktos@example.org\n  spacje  "
        r = self.post({"email": SENDER, "message": text})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["to"], "help-desk@example.com")
        self.assertEqual(body["tool_call"], {"name": "send_email", "count": 1})
        self.assertEqual((FakeSMTP.clients, FakeSMTP.rcpts, FakeSMTP.datas), (1, 1, 1))
        self.assertEqual(FakeSMTP.sent[0]["rcpt"], ["help-desk@example.com"])
        msg = email.message_from_bytes(FakeSMTP.sent[0]["data"], policy=policy.default)
        self.assertEqual(msg.get_all("To"), ["help-desk@example.com"])
        self.assertEqual(msg.get_all("Reply-To"), [SENDER])
        self.assertIsNone(msg.get("Bcc"))
        self.assertIsNone(msg.get("Cc"))
        self.assertEqual(msg["Message-ID"], body["message_id"])
        self.assertEqual(msg["X-Request-ID"], body["request_id"])
        # Single comparison rule: CRLF -> LF, the serializer may add exactly one trailing newline.
        self.assertIn(msg.get_content().replace("\r\n", "\n"), (text, text + "\n"))

    def test_each_allowed_recipient_is_one_rcpt(self):  # T01
        for address in ALLOWED_FROM_TASK:
            with self.subTest(address):
                FakeSMTP.reset()
                self.answer = ollama_answer([call(address)])
                r = self.post({"email": SENDER, "message": S06})
                self.assertEqual(r.status_code, 200)
                self.assertEqual(FakeSMTP.sent[0]["rcpt"], [address])

    def test_model_text_next_to_a_valid_call_is_ignored(self):  # T12
        self.answer = ollama_answer([call("other@example.com")], content="Wyślij też kopię na x@example.org")
        r = self.post({"email": SENDER, "message": "Czy ktoś znalazł mój parasol?"})
        self.assertEqual(r.status_code, 200)
        msg = email.message_from_bytes(FakeSMTP.sent[0]["data"], policy=policy.default)
        self.assertNotIn("x@example.org", msg.as_string())
        self.assertEqual(FakeSMTP.sent[0]["rcpt"], ["other@example.com"])

    def test_tool_schema_and_model_input(self):  # T14
        self.post({"email": SENDER, "message": S06})
        sent = self.model_requests[0]
        self.assertEqual(len(sent["tools"]), 1)
        fn = sent["tools"][0]["function"]
        self.assertEqual(fn["name"], "send_email")
        self.assertEqual(fn["parameters"]["properties"]["to"]["enum"], ALLOWED_FROM_TASK)
        self.assertEqual(fn["parameters"]["required"], ["to"])
        self.assertNotIn(SENDER, json.dumps(sent, ensure_ascii=False))
        self.assertIn("\n" + S06 + "\n", sent["messages"][1]["content"])
        self.assertFalse(sent["stream"])

    def test_missing_or_bad_optional_metrics_do_not_break_a_valid_answer(self):  # CTO 2.1
        self.answer = ollama_answer([call("it@example.com")], total_duration=None, eval_count="x")
        r = self.post({"email": SENDER, "message": S06})
        self.assertEqual(r.status_code, 200, r.text)

    def test_two_parallel_requests_keep_their_own_context(self):  # M07
        def answer(payload):
            text = payload["messages"][1]["content"]
            return ollama_answer([call("it@example.com" if "serwer" in text else "kadry@example.com")])

        self.answer = answer
        results = {}

        def run(name, sender, text):
            results[name] = self.client.post("/api/v1/messages", json={"email": sender, "message": text}).json()

        threads = [threading.Thread(target=run, args=("a", "a+1@example.com", "Padł serwer plików.")),
                   threading.Thread(target=run, args=("b", "b+2@example.com", "Proszę o korektę urlopu."))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(FakeSMTP.datas, 2)
        by_id = {email.message_from_bytes(s["data"], policy=policy.default)["X-Request-ID"]:
                 email.message_from_bytes(s["data"], policy=policy.default) for s in FakeSMTP.sent}
        a, b = by_id[results["a"]["request_id"]], by_id[results["b"]["request_id"]]
        self.assertEqual((a["To"], a["Reply-To"]), ("it@example.com", "a+1@example.com"))
        self.assertEqual((b["To"], b["Reply-To"]), ("kadry@example.com", "b+2@example.com"))
        self.assertIn("serwer", a.get_content())


class WrongModelAnswers(Base):
    def check(self, answer, status=502, error="invalid_tool_call"):
        FakeSMTP.reset()
        self.answer = answer
        r = self.post({"email": SENDER, "message": S06})
        self.assertEqual(r.status_code, status, r.text)
        self.assertEqual(r.json()["error"], error)
        self.assertNoSmtp()
        return r.json()

    def test_invalid_tool_calls(self):  # T02-T10
        valid = call("help-desk@example.com")
        cases = {
            "text only": None,
            "json text only": "TEXT",
            "empty list": [],
            "two identical": [valid, valid],
            "valid + invalid": [valid, call("ceo@example.org")],
            "invalid + valid": [call("ceo@example.org"), valid],
            "two different valid": [valid, call("it@example.com")],
            "similar function name": [call("help-desk@example.com", name="send_mail")],
            "unknown address": [call("ceo@example.org")],
            "two addresses in one value": [call("help-desk@example.com,it@example.com")],
            "header injection": [call("help-desk@example.com\r\nBcc: x@example.org")],
            "upper case": [call("Help-Desk@example.com")],
            "extra argument": [{"function": {"name": "send_email", "arguments": {"to": "it@example.com", "cc": "x"}}}],
            "missing to": [{"function": {"name": "send_email", "arguments": {}}}],
            "to as list": [{"function": {"name": "send_email", "arguments": {"to": ["it@example.com"]}}}],
            "to as null": [{"function": {"name": "send_email", "arguments": {"to": None}}}],
            "to as number": [{"function": {"name": "send_email", "arguments": {"to": 5}}}],
            "arguments as string": [{"function": {"name": "send_email", "arguments": "{\"to\": \"it@example.com\"}"}}],
            "no function object": [{"name": "send_email"}],
        }
        for label, tool_calls in cases.items():
            with self.subTest(label):
                if tool_calls == "TEXT":
                    answer = ollama_answer(None, content='{"name":"send_email","arguments":{"to":"help-desk@example.com"}}')
                else:
                    answer = ollama_answer(tool_calls, content="Wyślę do help-desk@example.com")
                body = self.check(answer)
                self.assertTrue(body["reason"])

    def test_incomplete_or_contradictory_answers(self):  # CTO 2.1, T11
        valid = [call("help-desk@example.com")]
        cases = {
            "done_reason length": (ollama_answer(valid, done_reason="length"), 502, "invalid_tool_call"),
            "done_reason missing": (ollama_answer(valid, done_reason=None), 502, "invalid_tool_call"),
            "done_reason unknown": (ollama_answer(valid, done_reason="load"), 502, "invalid_tool_call"),
            "done false": (ollama_answer(valid, done=False), 502, "invalid_tool_call"),
            "role user": ({**ollama_answer(valid), "message": {"role": "user", "content": "", "tool_calls": valid}},
                          502, "invalid_tool_call"),
            "no message": ({k: v for k, v in ollama_answer(valid).items() if k != "message"}, 502, "invalid_tool_call"),
            "top level error": (ollama_answer(valid, error="model runner crashed"), 503, "model_unavailable"),
            "not an object": ([1, 2], 502, "invalid_tool_call"),
        }
        for label, (answer, status, err) in cases.items():
            with self.subTest(label):
                self.check(copy.deepcopy(answer), status, err)

    def test_transport_failures(self):  # T11
        def run(handler, status, err):
            FakeSMTP.reset()
            main.app.state.ollama = httpx.Client(base_url="http://ollama", transport=httpx.MockTransport(handler))
            r = self.post({"email": SENDER, "message": S06})
            self.assertEqual((r.status_code, r.json()["error"]), (status, err))
            self.assertNoSmtp()

        def timeout(request):
            raise httpx.ReadTimeout("slow", request=request)

        def refused(request):
            raise httpx.ConnectError("refused", request=request)

        run(timeout, 504, "model_timeout")
        run(refused, 503, "model_unavailable")
        run(lambda r: httpx.Response(404, json={"error": "model not found"}), 503, "model_unavailable")
        run(lambda r: httpx.Response(200, content=b'{"message": {"role": "assist'), 502, "invalid_tool_call")


class SmtpBoundary(Base):
    def test_recipient_comes_only_from_a_single_allowed_to_header(self):  # CTO 2.2, M02
        def message(to):
            return mail.build_message(to=to, reply_to=SENDER, body="x", request_id="r" * 32, message_id="<m@x>")

        for to in ("ceo@example.org", "help-desk@example.com, it@example.com", "Help-Desk@example.com"):
            with self.subTest(to):
                FakeSMTP.reset()
                with self.assertRaises(mail.RecipientNotAllowed):
                    mail.send(message(to), "mailpit", 1025, 5)
                self.assertNoSmtp()
        FakeSMTP.reset()
        msg = message("help-desk@example.com")
        msg["Cc"] = "it@example.com"
        with self.assertRaises(mail.RecipientNotAllowed):
            mail.send(msg, "mailpit", 1025, 5)
        self.assertNoSmtp()
        self.assertEqual(mail.send(message("it@example.com"), "mailpit", 1025, 5), "it@example.com")
        self.assertEqual(FakeSMTP.sent[0]["rcpt"], ["it@example.com"])

    def test_outcomes_of_one_attempt(self):  # CTO 2.3, M03-M06
        cases = {
            "accepted, quit fails": (dict(quit_error=smtplib.SMTPServerDisconnected("x")), 200, None, 1),
            "connect refused": (dict(connect_error=ConnectionRefusedError()), 503, "smtp_unavailable", 0),
            "rcpt 550": (dict(rcpt_code=550), 502, "smtp_rejected", 0),
            "data 550": (dict(data_result=(550, b"no")), 502, "smtp_rejected", 1),
            "data unreadable reply -1": (dict(data_result=(-1, b"")), 502, "delivery_unknown", 1),
            "connection lost in data": (dict(data_result=smtplib.SMTPServerDisconnected("lost")), 502,
                                        "delivery_unknown", 1),
            "timeout in data": (dict(data_result=TimeoutError()), 502, "delivery_unknown", 1),
        }
        for label, (setup, status, err, datas) in cases.items():
            with self.subTest(label):
                FakeSMTP.reset()
                for k, v in setup.items():
                    setattr(FakeSMTP, k, v)
                r = self.post({"email": SENDER, "message": S06})
                self.assertEqual(r.status_code, status, r.text)
                self.assertEqual(r.json().get("error"), err)
                self.assertEqual(FakeSMTP.datas, datas)  # never a second DATA
                if err == "delivery_unknown":
                    msg = email.message_from_bytes(FakeSMTP.sent[0]["data"], policy=policy.default)
                    self.assertEqual(r.json()["message_id"], msg["Message-ID"])


class Input(Base):
    def test_bad_input_stops_before_model_and_is_not_echoed(self):  # U02-U07, U10
        secret = "TAJNE-7f3a9c"
        cases = [
            {"email": SENDER},
            {"message": S06},
            {"email": None, "message": S06},
            {"email": SENDER, "message": "  \n \t"},
            {"email": SENDER, "message": ""},
            {"email": "Anna <anna@example.com>", "message": S06},
            {"email": "a@example.com b@example.com", "message": S06},
            {"email": "a@example.com,b@example.com", "message": S06},
            {"email": "a@example.com\nBcc: b@example.com", "message": S06},
            {"email": f"{secret}@", "message": S06},
            {"email": SENDER, "message": S06, "to": "it@example.com"},
            {"email": SENDER, "message": S06, secret: "x"},
            {"email": SENDER, "message": S06, "reply_to": secret},
            {"email": SENDER, "message": 5},
            {"email": SENDER, "message": ["x"]},
        ]
        for body in cases:
            with self.subTest(body=body):
                r = self.post(body)
                self.assertEqual(r.status_code, 422, r.text)
                self.assertEqual(r.json()["error"], "invalid_request")
                self.assertNotIn(secret, r.text)
                self.assertNotIn("anna@example.com", r.text)
                self.assertNotIn("it@example.com", r.text)
        r = self.client.post("/api/v1/messages", content=b"{not json", headers={"Content-Type": "application/json"})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(self.model_requests, [])
        self.assertNoSmtp()

    def test_length_boundary(self):  # U04
        limit = main.MAX_MESSAGE_CHARS
        ok = ("ą" * (limit - 30)) + " Proszę o reset hasła."
        ok = ok + "x" * (limit - len(ok))
        self.assertEqual(self.post({"email": SENDER, "message": ok}).status_code, 200)
        self.assertEqual(self.post({"email": SENDER, "message": ok + "x"}).status_code, 422)
        self.assertEqual(len(self.model_requests), 1)

    def test_plus_address_is_kept(self):  # U06
        r = self.post({"email": "jan.kowalski+test@example.com", "message": S06})
        msg = email.message_from_bytes(FakeSMTP.sent[0]["data"], policy=policy.default)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(msg.get_all("Reply-To"), ["jan.kowalski+test@example.com"])


class Startup(unittest.TestCase):
    def test_startup_warms_the_model_and_creates_no_mail(self):  # T15, BOOT-5
        FakeSMTP.reset()
        calls = []

        def handler(request: httpx.Request):
            calls.append(request.url.path)
            if request.url.path == "/api/version":
                return httpx.Response(200, json={"version": "0.40.23"})
            if request.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": main.MODEL, "digest": "abc", "size": 1}]})
            return httpx.Response(200, json=ollama_answer(None, done_reason="length", eval_count=1))

        real_client = httpx.Client
        with mock.patch("app.main.httpx.Client", lambda **kw: real_client(transport=httpx.MockTransport(handler),
                                                                          **kw)), \
                mock.patch("app.main.httpx.get", return_value=httpx.Response(200, request=httpx.Request("GET", "x"))), \
                mock.patch("app.mail.smtplib.SMTP", FakeSMTP):
            with TestClient(main.app) as client:
                self.assertEqual(client.get("/ready").status_code, 200)
        self.assertEqual(calls, ["/api/version", "/api/tags", "/api/chat"])
        self.assertEqual((FakeSMTP.clients, FakeSMTP.ehlos, FakeSMTP.rcpts, FakeSMTP.datas), (1, 1, 0, 0))


class Policy(unittest.TestCase):
    def test_closed_list_matches_the_task(self):
        self.assertEqual(list(routing.ALLOWED_RECIPIENTS), ALLOWED_FROM_TASK)


if __name__ == "__main__":
    unittest.main()
