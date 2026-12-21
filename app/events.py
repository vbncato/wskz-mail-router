"""Compact structured events on stdout. Never pass the message text, the sender address or model free text here."""

import json
from datetime import datetime, timezone


def event(name: str, **fields) -> None:
    record = {"event": name, "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), **fields}
    print(json.dumps(record, ensure_ascii=False), flush=True)
