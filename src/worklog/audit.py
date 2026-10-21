"""The audit trail for reports: who or what did what to which proposal, and when. Same table P1 and P2 write to.

Rows hold decisions and outcomes, never report text, and never a web address, because an error from a publisher can carry the address of a
flow together with its access signature.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from spine.storage.db import get_connection

_URL = re.compile(r"""['"]?https?://[^\s'"]+['"]?""")
DETAIL_LIMIT = 300


def scrub(text: str) -> str:
    """Remove web addresses from a message and keep it short."""
    cleaned = _URL.sub("<address removed>", " ".join(str(text).split()))
    return cleaned if len(cleaned) <= DETAIL_LIMIT else cleaned[: DETAIL_LIMIT - 1] + "…"


def write_audit(db_path: str | Path, *, actor: str, action: str, entity_id: str, details: dict[str, Any] | None = None) -> None:
    safe = {k: (scrub(v) if isinstance(v, str) else v) for k, v in (details or {}).items()}
    conn = get_connection(db_path)
    try:
        conn.execute(
            "INSERT INTO audit (actor, action, entity_type, entity_id, details) VALUES (?, ?, ?, ?, ?)",
            (actor, action, "proposal", entity_id, json.dumps(safe)),
        )
        conn.commit()
    finally:
        conn.close()


def read_audit(db_path: str | Path, entity_id: str) -> list[dict[str, Any]]:
    conn = get_connection(db_path)
    try:
        rows = conn.execute("SELECT actor, action, details, created_at FROM audit WHERE entity_id = ? ORDER BY id", (entity_id,)).fetchall()
    finally:
        conn.close()
    return [{"actor": r["actor"], "action": r["action"], "details": json.loads(r["details"]), "created_at": r["created_at"]} for r in rows]
