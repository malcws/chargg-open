"""
partner_analysis_store.py
---------------------------
Persistence for /v1/analyses (Sustaine Engine API) — §8 of the spec.

Deliberately separate from storage_adapter.py/sqlite_storage.py/
json_storage.py, which serve the internal product's match-record storage and
are explicitly not partner-aware (Phase 2 migration of that system is
deferred — see memory). A partner analysis needs a different shape
(partner_id + partner_facility_ref keying, a content-hash dataset_version,
new/duplicate/re_analysis classification) that doesn't map cleanly onto that
system, so this is its own small SQLite table rather than a forced fit.

Spec: ~/Downloads/sustaine-engine-api-requirements.md §8 (not in this repo).
"""

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Optional, Dict, Any, List

from config import DATA_DIR

DB_PATH = Path(DATA_DIR) / "partner_analyses.db"


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _ensure_schema() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _connect() as conn:
        # input_deidentified_json: name is legacy — it no longer strips
        # address (see get_last_known_address). Kept as-is rather than
        # renamed to avoid a column-rename migration against the live
        # production table.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS analyses (
                analysis_id TEXT PRIMARY KEY,
                partner_id TEXT NOT NULL,
                partner_facility_ref TEXT NOT NULL,
                input_hash TEXT NOT NULL,
                output_hash TEXT NOT NULL,
                dataset_version TEXT NOT NULL,
                computed_at TEXT NOT NULL,
                kind TEXT NOT NULL,
                response_json TEXT NOT NULL,
                input_deidentified_json TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_analyses_partner_ref
            ON analyses (partner_id, partner_facility_ref, computed_at)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS quote_requests (
                quote_request_id TEXT PRIMARY KEY,
                partner_id TEXT NOT NULL,
                analysis_id TEXT NOT NULL,
                solution_id TEXT NOT NULL,
                site_address TEXT NOT NULL,
                customer_name TEXT NOT NULL,
                customer_company TEXT,
                customer_email TEXT NOT NULL,
                customer_phone TEXT,
                quotes_requested INTEGER NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                answers_json TEXT
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_quote_requests_partner
            ON quote_requests (partner_id, created_at)
        """)
        # answers_json: added after quote_requests first shipped - a table
        # already created on a live deploy won't pick up the column above
        # (CREATE TABLE IF NOT EXISTS is a no-op once the table exists), so
        # add it explicitly for that case.
        existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(quote_requests)").fetchall()}
        if "answers_json" not in existing_cols:
            conn.execute("ALTER TABLE quote_requests ADD COLUMN answers_json TEXT")
        conn.commit()


_ensure_schema()


def compute_input_hash(request_dict: Dict[str, Any]) -> str:
    """Hash of the full normalized request payload — used to detect an exact
    repeat submission for the same partner_facility_ref. Callers should pass
    the *effective* address here (the one actually used for computation,
    whether supplied this call or inherited via get_last_known_address), not
    necessarily the literal request field — otherwise a call that merely
    omits an address already on file would be misclassified as a
    re-analysis instead of a duplicate."""
    normalized = json.dumps(request_dict, sort_keys=True, default=str)
    return hashlib.sha256(normalized.encode()).hexdigest()


def compute_output_hash(solutions: List[Dict[str, Any]], note: Optional[str]) -> str:
    """Hash of only the deterministic parts of the result — excludes
    analysis_id (a fresh uuid every call) and computed_at (always changes),
    so two calls that produced the same real result hash identically."""
    normalized = json.dumps({"solutions": solutions, "note": note}, sort_keys=True, default=str)
    return hashlib.sha256(normalized.encode()).hexdigest()


def compute_dataset_version(solutions_config_data: Dict[str, Any]) -> str:
    """
    Content hash of every reference file that can change a result:
    tariff_library.json, incentives_config.json, state_rates.json, and the
    resolved client's own solutions_config.json. Changes automatically and
    deterministically whenever any of them change — no manual bump process,
    and it's the literal truth of "which snapshot of reference data produced
    this result," not an approximation of it.
    """
    h = hashlib.sha256()
    for filename in ("tariff_library.json", "incentives_config.json", "state_rates.json"):
        path = Path(DATA_DIR) / "shared" / filename
        if path.exists():
            h.update(path.read_bytes())
    h.update(json.dumps(solutions_config_data, sort_keys=True, default=str).encode())
    return h.hexdigest()[:16]


def record_analysis(
    *,
    analysis_id: str,
    partner_id: str,
    partner_facility_ref: str,
    request_dict: Dict[str, Any],
    response_dict: Dict[str, Any],
    dataset_version: str,
    computed_at: str,
) -> str:
    """
    Persist one analysis and classify it against the most recent prior
    submission for the same (partner_id, partner_facility_ref) — §8:
      - "new": first time this ref has been seen for this partner.
      - "duplicate": same ref, same input_hash AND output_hash as the prior.
      - "re_analysis": same ref, but either hash differs — includes the case
        where inputs are unchanged but reference data moved, which §8 calls
        out as the most commercially interesting variant (the engine found
        something new with no action from the customer).
    Returns the classification.
    """
    input_hash = compute_input_hash(request_dict)
    output_hash = compute_output_hash(response_dict.get("solutions", []), response_dict.get("note"))

    with _connect() as conn:
        prior = conn.execute(
            """
            SELECT input_hash, output_hash FROM analyses
            WHERE partner_id = ? AND partner_facility_ref = ?
            ORDER BY computed_at DESC LIMIT 1
            """,
            (partner_id, partner_facility_ref),
        ).fetchone()

        if prior is None:
            kind = "new"
        elif prior["input_hash"] == input_hash and prior["output_hash"] == output_hash:
            kind = "duplicate"
        else:
            kind = "re_analysis"

        conn.execute(
            """
            INSERT INTO analyses (
                analysis_id, partner_id, partner_facility_ref, input_hash, output_hash,
                dataset_version, computed_at, kind, response_json, input_deidentified_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                analysis_id, partner_id, partner_facility_ref, input_hash, output_hash,
                dataset_version, computed_at, kind,
                json.dumps(response_dict), json.dumps(request_dict),
            ),
        )
        conn.commit()

    return kind


def get_analysis(analysis_id: str, partner_id: str) -> Optional[Dict[str, Any]]:
    """Fetch a previously computed analysis, scoped to the requesting
    credential's own partner_id. A mismatch (exists, but belongs to a
    different partner) is treated identically to a missing id — the caller
    should 404 either way, never leak existence across partners."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM analyses WHERE analysis_id = ?", (analysis_id,)
        ).fetchone()

    if row is None or row["partner_id"] != partner_id:
        return None

    return {
        "analysis_id": row["analysis_id"],
        "partner_facility_ref": row["partner_facility_ref"],
        "dataset_version": row["dataset_version"],
        "computed_at": row["computed_at"],
        "response": json.loads(row["response_json"]),
        "address": json.loads(row["input_deidentified_json"]).get("address") or None,
    }


def get_last_known_address(partner_id: str, partner_facility_ref: str) -> Optional[str]:
    """Address from the most recent prior analysis for this
    (partner_id, partner_facility_ref), so a call that omits address still
    gets solar-yield and geocode-gated-incentive results instead of silently
    losing them. Returns None if there's no prior call, or the prior call
    never had an address either (including rows from before this fallback
    existed, when the address was discarded rather than stored)."""
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT input_deidentified_json FROM analyses
            WHERE partner_id = ? AND partner_facility_ref = ?
            ORDER BY computed_at DESC LIMIT 1
            """,
            (partner_id, partner_facility_ref),
        ).fetchone()

    if row is None:
        return None
    return json.loads(row["input_deidentified_json"]).get("address") or None


def record_quote_request(
    *,
    quote_request_id: str,
    partner_id: str,
    analysis_id: str,
    solution_id: str,
    site_address: str,
    customer: Dict[str, Any],
    quotes_requested: int,
    created_at: str,
    answers: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """Persist one quote request. site_address is a snapshot taken from the
    analysis at request time, not a live reference — if the facility's
    address-of-record is later updated by a newer analysis, this row stays
    an accurate record of what was actually requested.

    answers, if given, is already resolved to [{question_id, label, answer}]
    by the caller (see partner_api._resolve_answer_labels) - label is
    snapshotted here for the same reason as site_address: a question's
    wording can be edited later, and an installer reading this row later
    should see what the question meant at the time, not a bare id."""
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO quote_requests (
                quote_request_id, partner_id, analysis_id, solution_id, site_address,
                customer_name, customer_company, customer_email, customer_phone,
                quotes_requested, status, created_at, answers_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                quote_request_id, partner_id, analysis_id, solution_id, site_address,
                customer.get("name"), customer.get("company"), customer.get("email"),
                customer.get("phone"), quotes_requested, "received", created_at,
                json.dumps(answers) if answers else None,
            ),
        )
        conn.commit()
