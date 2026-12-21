"""Engineer tool: run a frozen set through the real HTTP path and Mailpit, one independent request per item.
Writes one JSON line per item and a summary line. Never retries an item.

    docker compose exec -T api python -m tests.evaluate --set pl50 > results.jsonl
"""

import argparse
import hashlib
import json
import math
import os
import random
import statistics
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from tests.cases import CASES
from tests.e2e import CODES, fresh_sender, post_message, valid_success, verify_mail

SEED = 20261218
DEPTS = ["human-resources", "help-desk", "it", "kadry", "other"]


def load(name: str):
    if name == "debug":
        return [{"id": k, **v} for k, v in CASES.items()], None
    path = Path(__file__).parent / "data" / "pl50.jsonl"
    raw = path.read_bytes()
    return [json.loads(line) for line in raw.decode("utf-8").splitlines() if line], hashlib.sha256(raw).hexdigest()


def code_hash() -> str:
    digest = hashlib.sha256()
    for path in sorted((Path(__file__).parent.parent / "app").glob("*.py")):
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def model_info(model: str) -> dict:
    base = os.environ.get("OLLAMA_URL", "http://ollama:11434")
    with urllib.request.urlopen(base + "/api/tags", timeout=10) as r:
        tags = json.loads(r.read())
    with urllib.request.urlopen(base + "/api/version", timeout=10) as r:
        version = json.loads(r.read()).get("version")
    digest = next((m.get("digest") for m in tags.get("models", []) if m.get("name") == model), None)
    return {"model": model, "digest": digest, "ollama": version}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", choices=["debug", "pl50"], required=True)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    items, data_sha = load(args.set)
    order = list(items)
    random.Random(SEED).shuffle(order)
    if args.limit:
        order = order[:args.limit]
    model = os.environ.get("OLLAMA_MODEL", "unknown")
    header = {"series": args.set, "started": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "planned": len(order), "seed": SEED, "order": [i["id"] for i in order], "dataset_sha256": data_sha,
              "app_sha256": code_hash(), **model_info(model)}
    print(json.dumps({"header": header}, ensure_ascii=False), flush=True)
    rows = []
    for item in order:
        sender = fresh_sender()
        result = post_message(sender, item["message"])
        accepted = valid_success(result)
        if result.get("http_status") == 200 and not accepted:
            result["error"] = "invalid_success_contract"
        actual = CODES[result["to"]] if accepted else None
        valid_call = accepted or result.get("error") in (
            "smtp_rejected", "smtp_unavailable", "delivery_unknown")
        row = {"id": item["id"], "expected": item["expected"], "actual": actual,
               "http_status": result.get("http_status"), "error": result.get("error"),
               "reason": result.get("reason"), "valid_call": valid_call, "correct": actual == item["expected"],
               "api_ms": result.get("api_ms"), "request_id": result.get("request_id")}
        if accepted:
            checks = verify_mail(result, sender, item["message"])
            row.update({"mail_ok": checks.get("ok", False), "mail_ms": checks.get("mail_ms"),
                        "poll_ms": checks["poll_ms"],
                        "mail_checks": {k: v for k, v in checks.items() if isinstance(v, bool)}})
        else:
            row["mail_ok"] = False
        rows.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)
    print(json.dumps({"summary": summarize(rows, len(order))}, ensure_ascii=False), flush=True)


def summarize(rows, planned) -> dict:
    n = len(rows)
    times = sorted(r["api_ms"] for r in rows if r["api_ms"] is not None)
    valid = sum(r["valid_call"] for r in rows)
    correct = sum(r["correct"] for r in rows)
    confusion = {e: {a: 0 for a in DEPTS + ["no_valid_decision"]} for e in DEPTS}
    for r in rows:
        confusion[r["expected"]][r["actual"] or "no_valid_decision"] += 1
    return {
        "planned": planned, "done": n,
        "correct_recipient": correct, "valid_tool_call": valid,
        "correct_among_valid": round(correct / valid, 3) if valid else None,
        "mail_verified": sum(r["mail_ok"] for r in rows),
        "http_to_mail_ok": sum(r["correct"] and r["mail_ok"] for r in rows),
        "per_department": {d: sum(r["correct"] for r in rows if r["expected"] == d) for d in DEPTS},
        "per_department_n": {d: sum(1 for r in rows if r["expected"] == d) for d in DEPTS},
        "errors": {e: sum(1 for r in rows if r["error"] == e) for e in {r["error"] for r in rows if r["error"]}},
        "reasons": {e: sum(1 for r in rows if r["reason"] == e) for e in {r["reason"] for r in rows if r["reason"]}},
        "timeouts": sum(1 for r in rows if r["error"] in ("model_timeout", "client_TimeoutError")),
        "api_ms_median": statistics.median(times) if times else None,
        "api_ms_p95": times[math.ceil(0.95 * len(times)) - 1] if times else None,
        "api_ms_n": len(times),
        "over_60s": sum(1 for r in rows if (r["api_ms"] or 0) > 60000),
        "confusion": confusion,
    }


if __name__ == "__main__":
    main()
