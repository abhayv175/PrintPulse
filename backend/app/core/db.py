import os
import re
import json
import sqlite3
import logging
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any, Iterator, Tuple
from collections.abc import MutableMapping
from contextlib import contextmanager

logger = logging.getLogger("printpulse.db")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_DB_PATH = os.path.join(BASE_DIR, "printpulse.db")
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")

PROTECTED_ACTIVE_STATUSES = frozenset({
    "paid",
    "paid_not_printed",
    "printing",
    "pending_cash",
    "cash_at_counter",
    "upi_claimed",
    "paid_queued",
})
PROTECTED_PAYMENT_STATUSES = frozenset({
    "PAID",
    "PAYMENT_CLAIMED",
    "UPI_CLAIMED",
    "CASH_AT_COUNTER",
})
TERMINAL_ORDER_STATUSES = frozenset({"cancelled", "completed", "rejected"})
_ALLOWED_TRANSITIONS = {
    "awaiting_payment": frozenset({"awaiting_payment", "pending_payment", "pending_cash", "cash_at_counter", "upi_claimed", "paid_queued", "paid", "cancelled", "rejected"}),
    "pending_payment": frozenset({"awaiting_payment", "pending_payment", "pending_cash", "cash_at_counter", "upi_claimed", "paid_queued", "paid", "cancelled", "rejected"}),
    "pending_cash": frozenset({"pending_cash", "paid", "cancelled", "rejected"}),
    "cash_at_counter": frozenset({"cash_at_counter", "pending_cash", "paid", "cancelled", "rejected"}),
    "upi_claimed": frozenset({"upi_claimed", "paid_queued", "paid", "cancelled", "rejected"}),
    "paid_queued": frozenset({"paid_queued", "upi_claimed", "paid", "cancelled", "rejected"}),
    "paid": frozenset({"paid", "printing", "completed", "cancelled"}),
    "paid_not_printed": frozenset({"paid_not_printed", "paid", "printing", "completed", "cancelled"}),
    "printing": frozenset({"printing", "paid", "completed", "cancelled"}),
}


def normalize_vendor_id(vendor_id: str) -> str:
    """
    Canonicalizes a vendor ID to match Google Auth slug generation:
    strips path segments, whitespace, lowercases, and replaces non-slug chars with '_'.
    """
    cleaned = os.path.basename(str(vendor_id or "").strip()).lower()
    if not cleaned:
        return ""
    return re.sub(r"[^a-z0-9_-]+", "_", cleaned).strip("_")


def get_db_path() -> str:
    return os.getenv("SQLITE_DB_PATH", DEFAULT_DB_PATH)


@contextmanager
def get_db_connection() -> Iterator[sqlite3.Connection]:
    """
    Context manager that yields an active SQLite connection configured with:
    - WAL journal mode for non-blocking concurrent reads and crash protection
    - 5000ms busy timeout to prevent database lock contention
    - Normal synchronous mode for high performance
    - Row factory for named access
    - Automatic transaction commit/rollback
    - Guaranteed connection closure upon exit
    """
    conn = sqlite3.connect(get_db_path(), timeout=10.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        with conn:
            yield conn
    finally:
        conn.close()


def init_db() -> None:
    """Initializes the database schema for PrintPulse orders and files."""
    db_path = get_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    with get_db_connection() as conn:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                vendor_id TEXT NOT NULL,
                status TEXT NOT NULL,
                total_amount REAL DEFAULT 0.0,
                total_pages INTEGER DEFAULT 0,
                copies INTEGER DEFAULT 1,
                color_mode TEXT DEFAULT 'bw',
                files_json TEXT,
                documents_json TEXT,
                payload_json TEXT NOT NULL,
                created_at TIMESTAMP NOT NULL,
                expires_at TIMESTAMP NOT NULL
            );
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_vendor_created ON orders (vendor_id, created_at DESC);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_expires_at ON orders (expires_at);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_status ON orders (status);")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS vendors (
                vendor_id TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                updated_at TIMESTAMP NOT NULL
            );
            """
        )
    logger.info(f"SQLite initialized at {db_path}")


def save_vendor(vendor_dict: Dict[str, Any]) -> None:
    """Persists a registered vendor profile in SQLite so it survives restarts."""
    if not vendor_dict or not vendor_dict.get("vendor_id"):
        return
    clean_id = normalize_vendor_id(str(vendor_dict["vendor_id"]))
    if not clean_id:
        return
    payload = dict(vendor_dict)
    payload["vendor_id"] = clean_id
    with get_db_connection() as conn:
        conn.execute(
            """
            INSERT INTO vendors (vendor_id, payload_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(vendor_id) DO UPDATE SET
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at;
            """,
            (clean_id, json.dumps(payload, default=str), datetime.now().isoformat()),
        )


def update_vendor_fields(
    vendor_id: str,
    updates: Dict[str, Any],
    *,
    defaults: Optional[Dict[str, Any]] = None,
    preserve_session_hash: bool = True,
) -> Dict[str, Any]:
    """
    Atomically merges only the provided field updates onto the current SQLite vendor
    record inside BEGIN IMMEDIATE so concurrent mutations never clobber unrelated fields.
    """
    clean_id = normalize_vendor_id(str(vendor_id or ""))
    if not clean_id:
        merged = dict(defaults or {})
        merged.update(updates or {})
        merged.pop("session_token", None)
        merged["vendor_id"] = ""
        return merged

    conn = sqlite3.connect(get_db_path(), timeout=10.0, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("BEGIN IMMEDIATE;")
        row = conn.execute(
            "SELECT payload_json FROM vendors WHERE vendor_id = ? LIMIT 1;",
            (clean_id,),
        ).fetchone()
        fresh: Dict[str, Any] = {}
        if row and row["payload_json"]:
            try:
                loaded = json.loads(row["payload_json"])
                if isinstance(loaded, dict):
                    fresh = loaded
            except Exception:
                fresh = {}

        merged: Dict[str, Any] = dict(fresh)
        for key, value in (defaults or {}).items():
            if key not in merged or merged[key] in (None, ""):
                merged[key] = value
        for key, value in (updates or {}).items():
            if preserve_session_hash and key == "session_token_hash":
                continue
            merged[key] = value

        merged["vendor_id"] = clean_id
        merged.pop("session_token", None)
        if preserve_session_hash:
            if fresh.get("session_token_hash"):
                merged["session_token_hash"] = fresh["session_token_hash"]
            else:
                merged.pop("session_token_hash", None)

        conn.execute(
            """
            INSERT INTO vendors (vendor_id, payload_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(vendor_id) DO UPDATE SET
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at;
            """,
            (clean_id, json.dumps(merged, default=str), datetime.now().isoformat()),
        )
        conn.execute("COMMIT;")
        return merged
    except Exception:
        try:
            conn.execute("ROLLBACK;")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def save_vendor_preserving_session(vendor_dict: Dict[str, Any]) -> Dict[str, Any]:
    """
    Backwards-compatible wrapper that atomically updates a vendor profile while
    preserving SQLite's latest session_token_hash.
    """
    clean_id = normalize_vendor_id(str((vendor_dict or {}).get("vendor_id") or ""))
    updates = {
        k: v
        for k, v in (vendor_dict or {}).items()
        if k not in ("session_token", "session_token_hash")
    }
    return update_vendor_fields(clean_id, updates, preserve_session_hash=True)


def get_vendor(vendor_id: str) -> Optional[Dict[str, Any]]:
    """Loads a registered vendor profile from SQLite, or returns None if unknown."""
    clean_id = normalize_vendor_id(vendor_id)
    if not clean_id:
        return None
    with get_db_connection() as conn:
        cursor = conn.execute(
            "SELECT payload_json FROM vendors WHERE vendor_id = ? LIMIT 1;",
            (clean_id,),
        )
        row = cursor.fetchone()
        if row and row["payload_json"]:
            try:
                data = json.loads(row["payload_json"])
                if isinstance(data, dict):
                    return data
            except Exception as e:
                logger.warning(f"Failed to decode vendor payload for {clean_id}: {e}")
    return None


def vendor_exists(vendor_id: str) -> bool:
    """Returns True if vendor_id has been registered/authenticated in SQLite."""
    clean_id = normalize_vendor_id(vendor_id)
    if not clean_id:
        return False
    with get_db_connection() as conn:
        cursor = conn.execute(
            "SELECT 1 FROM vendors WHERE vendor_id = ? LIMIT 1;",
            (clean_id,),
        )
        return cursor.fetchone() is not None


def _parse_datetime(val: Any) -> datetime:
    if isinstance(val, datetime):
        return val
    if isinstance(val, str):
        try:
            return datetime.fromisoformat(val)
        except ValueError:
            for fmt in (
                "%Y-%m-%d %H:%M:%S.%f",
                "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%dT%H:%M:%SZ",
                "%Y-%m-%d",
            ):
                try:
                    return datetime.strptime(val, fmt)
                except ValueError:
                    continue
    return datetime.now()


def _resolve_file_path(fpath: str) -> str:
    """Resolves relative and absolute upload paths to their absolute location on disk."""
    if not fpath:
        return ""
    if os.path.isabs(fpath):
        return fpath
    clean_rel = fpath.lstrip("/")
    if clean_rel.startswith("uploads/"):
        clean_rel = clean_rel[len("uploads/") :]
    return os.path.join(UPLOAD_DIR, clean_rel)


def _delete_files_from_disk(files: List[str]) -> List[str]:
    """Deletes list of filepaths from disk safely."""
    deleted = []
    for fpath in files:
        if not fpath:
            continue
        try:
            target = _resolve_file_path(fpath)
            if target and os.path.isfile(target):
                os.remove(target)
                deleted.append(target)
        except (FileNotFoundError, OSError) as e:
            logger.debug(f"File delete note for {fpath}: {e}")
    return deleted


def _extract_all_files(order_dict: Dict[str, Any]) -> List[str]:
    """Extracts all physical file paths from both order['files'] and order['documents']."""
    files: List[str] = []
    for f in (order_dict.get("files") or []):
        if f and isinstance(f, str) and f not in files:
            files.append(f)
    for doc in (order_dict.get("documents") or []):
        if isinstance(doc, dict):
            for key in ("staged_path", "staged_file", "file_path", "filepath"):
                val = doc.get(key)
                if val and isinstance(val, str) and val not in files:
                    files.append(val)
    return files


def prune_vendor_documents(vendor_id: str, max_allowed: int = 5) -> List[str]:
    """
    Enforces the 'Max 5 documents/orders per vendor' rule.
    Any orders past the top 5 newest have their PDF/image files removed from disk
    and their database rows deleted.
    """
    if not vendor_id:
        return []

    clean_vendor = str(vendor_id).strip()
    pruned_order_ids: List[str] = []
    files_to_delete_after_commit: List[str] = []

    conn = sqlite3.connect(get_db_path(), timeout=10.0, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("BEGIN IMMEDIATE;")
        cursor = conn.execute(
            """
            SELECT order_id, status, files_json, payload_json
            FROM orders
            WHERE vendor_id = ?
            ORDER BY created_at DESC, rowid DESC;
            """,
            (clean_vendor,),
        )
        all_rows = cursor.fetchall()
        # Exclude completed orders from draft-upload cap so drafts never erase revenue/history
        non_completed_rows = [
            r for r in all_rows if str(r["status"] or "").lower() != "completed"
        ]
        excess_count = len(non_completed_rows) - max_allowed
        if excess_count <= 0:
            conn.execute("COMMIT;")
            return []

        # Only prune non-active, non-completed rows oldest-first, skipping the newest row
        # so a just-saved draft is never immediately discarded when protected orders fill the cap.
        prunable_rows = []
        for row in reversed(non_completed_rows[1:]):
            row_status = str(row["status"] or "").lower()
            payment_status = ""
            if row["payload_json"]:
                try:
                    data = json.loads(row["payload_json"])
                    payment_status = str(data.get("payment_status") or "").upper()
                except Exception:
                    pass
            if row_status in PROTECTED_ACTIVE_STATUSES or payment_status in PROTECTED_PAYMENT_STATUSES:
                continue
            prunable_rows.append(row)
            if len(prunable_rows) >= excess_count:
                break

        for row in prunable_rows:
            oid = row["order_id"]
            pruned_order_ids.append(oid)
            files = []
            if row["payload_json"]:
                try:
                    data = json.loads(row["payload_json"])
                    files = _extract_all_files(data)
                except Exception:
                    pass
            if not files and row["files_json"]:
                try:
                    files = json.loads(row["files_json"])
                except Exception:
                    pass
            files_to_delete_after_commit.extend(files)
            conn.execute("DELETE FROM orders WHERE order_id = ?;", (oid,))

        conn.execute("COMMIT;")
    except Exception:
        try:
            conn.execute("ROLLBACK;")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()

    # Delete physical files only AFTER database rows are committed deleted (prevents TOCTOU loss)
    if files_to_delete_after_commit:
        _delete_files_from_disk(files_to_delete_after_commit)

    vendor_dir = os.path.join(UPLOAD_DIR, clean_vendor)
    if pruned_order_ids and os.path.isdir(vendor_dir):
        upload_root = os.path.realpath(UPLOAD_DIR)
        for fname in os.listdir(vendor_dir):
            if any(fname.startswith(f"{oid}_") or fname.startswith(f"{oid}.") for oid in pruned_order_ids):
                fpath = os.path.join(vendor_dir, fname)
                try:
                    if os.path.commonpath([upload_root, os.path.realpath(fpath)]) == upload_root:
                        os.remove(fpath)
                except (FileNotFoundError, OSError, ValueError):
                    pass

    if pruned_order_ids:
        logger.info(
            f"Pruned {len(pruned_order_ids)} excess order(s) for vendor {clean_vendor} to enforce {max_allowed}-doc cap: {pruned_order_ids}"
        )

    return pruned_order_ids


class BoundOrderDict(dict):
    """
    A dictionary representing an order loaded from SQLite that auto-persists in-place mutations
    (e.g., order['status'] = ..., order.update(...), order.pop(...)) directly back to SQLite.
    This guarantees that route handlers mutating an order dictionary immediately sync to the database.
    """
    def __init__(self, order_id: str, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._order_id = str(order_id).strip()
        self._sync_enabled = False

    def _sync(self):
        if getattr(self, "_sync_enabled", False):
            self._sync_enabled = False
            try:
                save_order(self)
            finally:
                self._sync_enabled = True

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self._sync()

    def update(self, *args, **kwargs):
        super().update(*args, **kwargs)
        self._sync()

    def pop(self, key, default=None):
        val = super().pop(key, default)
        self._sync()
        return val

    def setdefault(self, key, default=None):
        val = super().setdefault(key, default)
        self._sync()
        return val


def save_order(order_dict: Dict[str, Any], max_vendor_docs: int = 5) -> None:
    """
    Persists an order dictionary to SQLite and enforces the 5-document cap for that vendor.
    """
    if not order_dict or not order_dict.get("order_id"):
        return

    order_id = str(order_dict["order_id"]).strip()

    # Query existing row directly from SQLite to avoid recursive wrapper instantiation
    existing = {}
    with get_db_connection() as conn:
        cursor = conn.execute("SELECT payload_json FROM orders WHERE order_id = ?;", (order_id,))
        row = cursor.fetchone()
        if row and row["payload_json"]:
            try:
                existing = json.loads(row["payload_json"])
            except Exception:
                pass

    merged = dict(existing)
    merged.update(dict(order_dict))

    vendor_id = str(merged.get("vendor_id", "default")).strip()
    status = str(merged.get("status", "awaiting_payment")).strip()
    total_amount = float(merged.get("total_amount", 0.0) or 0.0)
    total_pages = int(merged.get("total_pages", merged.get("pages", 0)) or 0)
    copies = int(merged.get("copies", 1) or 1)
    color_mode = str(merged.get("color_mode", "bw")).strip()

    created_at = _parse_datetime(merged.get("created_at"))
    expires_at = merged.get("expires_at")
    if expires_at:
        expires_at = _parse_datetime(expires_at)
    else:
        expires_at = created_at + timedelta(hours=24)

    files = merged.get("files", [])
    documents = merged.get("documents", [])

    files_json = json.dumps(files, default=str)
    documents_json = json.dumps(documents, default=str)
    payload_json = json.dumps(merged, default=str)

    with get_db_connection() as conn:
        conn.execute(
            """
            INSERT INTO orders (
                order_id, vendor_id, status, total_amount, total_pages, copies,
                color_mode, files_json, documents_json, payload_json,
                created_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(order_id) DO UPDATE SET
                status = excluded.status,
                total_amount = excluded.total_amount,
                total_pages = excluded.total_pages,
                copies = excluded.copies,
                color_mode = excluded.color_mode,
                files_json = excluded.files_json,
                documents_json = excluded.documents_json,
                payload_json = excluded.payload_json,
                expires_at = excluded.expires_at;
            """,
            (
                order_id,
                vendor_id,
                status,
                total_amount,
                total_pages,
                copies,
                color_mode,
                files_json,
                documents_json,
                payload_json,
                created_at.isoformat(),
                expires_at.isoformat(),
            ),
        )

    # Enforce maximum 5 documents/orders for this vendor
    prune_vendor_documents(vendor_id, max_allowed=max_vendor_docs)


def get_order(order_id: str) -> Optional[Dict[str, Any]]:
    """Retrieves an order dictionary by ID wrapped in a BoundOrderDict for automatic persistence."""
    if not order_id:
        return None
    with get_db_connection() as conn:
        cursor = conn.execute("SELECT payload_json FROM orders WHERE order_id = ?;", (order_id.strip(),))
        row = cursor.fetchone()
        if row and row["payload_json"]:
            try:
                data = json.loads(row["payload_json"])
                bound = BoundOrderDict(order_id.strip())
                bound.update(data)
                bound._sync_enabled = True
                return bound
            except Exception:
                pass
    return None


def delete_order(order_id: str) -> Optional[Dict[str, Any]]:
    """Deletes an order from SQLite and removes all associated files from disk."""
    if not order_id:
        return None
    clean_id = str(order_id).strip()
    order = get_order(clean_id)

    if order:
        files = _extract_all_files(order)
        upload_root = os.path.realpath(UPLOAD_DIR)
        safe_files = []
        for f in files:
            resolved = _resolve_file_path(f)
            if not resolved:
                continue
            try:
                if os.path.commonpath([upload_root, os.path.realpath(resolved)]) == upload_root:
                    safe_files.append(resolved)
            except (ValueError, OSError):
                continue
        _delete_files_from_disk(safe_files)

        vendor_id = order.get("vendor_id")
        if vendor_id:
            vendor_dir = os.path.join(UPLOAD_DIR, os.path.basename(str(vendor_id).strip()))
            if os.path.isdir(vendor_dir):
                for fname in os.listdir(vendor_dir):
                    if fname.startswith(f"{clean_id}_") or fname.startswith(f"{clean_id}."):
                        fpath = os.path.join(vendor_dir, fname)
                        try:
                            if os.path.commonpath([upload_root, os.path.realpath(fpath)]) == upload_root:
                                os.remove(fpath)
                        except (FileNotFoundError, OSError, ValueError):
                            pass

    with get_db_connection() as conn:
        conn.execute("DELETE FROM orders WHERE order_id = ?;", (clean_id,))

    return order


def transition_order_status(
    order_id: str,
    new_status: str,
    extra_updates: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    Atomically transitions an order's status inside a SQLite BEGIN IMMEDIATE transaction.
    Prevents terminal states ('cancelled', 'completed') from being overwritten by stale
    concurrent requests (e.g., 'printing' racing against 'cancelled').
    Returns (updated_order_dict, None) on success, or (None, error_reason) on failure.
    """
    if not order_id:
        return None, "not_found"

    clean_id = str(order_id).strip()
    target_status = str(new_status or "").strip().lower()
    now_iso = datetime.now().isoformat(timespec="seconds")

    conn = sqlite3.connect(get_db_path(), timeout=10.0, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("BEGIN IMMEDIATE;")
        row = conn.execute(
            "SELECT payload_json FROM orders WHERE order_id = ?;",
            (clean_id,),
        ).fetchone()
        if not row or not row["payload_json"]:
            conn.execute("ROLLBACK;")
            return None, "not_found"

        current = json.loads(row["payload_json"])
        curr_status = str(current.get("status") or "").strip().lower()
        if curr_status in TERMINAL_ORDER_STATUSES and target_status != curr_status:
            conn.execute("ROLLBACK;")
            return None, "terminal_state"

        allowed = _ALLOWED_TRANSITIONS.get(curr_status)
        if allowed is not None and target_status not in allowed:
            conn.execute("ROLLBACK;")
            return None, "invalid_transition"

        merged = dict(current)
        merged["status"] = target_status
        if extra_updates:
            merged.update(extra_updates)

        expires_at_update: Optional[str] = None
        if target_status == "printing" and not merged.get("printing_started_at"):
            merged["printing_started_at"] = now_iso
        elif target_status == "paid":
            merged["payment_status"] = "PAID"
            if not merged.get("paid_at"):
                merged["paid_at"] = now_iso
        elif target_status == "completed":
            if not merged.get("completed_at"):
                merged["completed_at"] = now_iso
            merged["payment_status"] = "COMPLETED"
            retention_iso = (
                _parse_datetime(merged["completed_at"]) + timedelta(hours=24)
            ).isoformat()
            merged["expires_at"] = retention_iso
            expires_at_update = retention_iso
        elif target_status == "cancelled":
            merged["cart_invalidated"] = True
            if str(merged.get("payment_status") or "").upper() != "COMPLETED":
                merged["payment_status"] = "CANCELLED"
        elif target_status == "rejected":
            merged["payment_status"] = "REJECTED"

        conn.execute(
            """
            UPDATE orders
            SET status = ?,
                total_amount = ?,
                files_json = ?,
                documents_json = ?,
                payload_json = ?,
                expires_at = COALESCE(?, expires_at)
            WHERE order_id = ?;
            """,
            (
                target_status,
                float(merged.get("total_amount", 0.0) or 0.0),
                json.dumps(merged.get("files", []), default=str),
                json.dumps(merged.get("documents", []), default=str),
                json.dumps(merged, default=str),
                expires_at_update,
                clean_id,
            ),
        )
        conn.execute("COMMIT;")
        return merged, None
    except Exception:
        try:
            conn.execute("ROLLBACK;")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def get_all_orders() -> Dict[str, Dict[str, Any]]:
    """Returns a dictionary of all active orders mapped by order_id."""
    res: Dict[str, Dict[str, Any]] = {}
    with get_db_connection() as conn:
        cursor = conn.execute("SELECT order_id, payload_json FROM orders ORDER BY created_at DESC;")
        for row in cursor.fetchall():
            try:
                res[row["order_id"]] = json.loads(row["payload_json"])
            except Exception:
                continue
    return res


def get_orders_by_vendor(vendor_id: str) -> List[Dict[str, Any]]:
    """Returns all active orders for a vendor, newest first."""
    if not vendor_id:
        return []
    orders: List[Dict[str, Any]] = []
    with get_db_connection() as conn:
        cursor = conn.execute(
            "SELECT payload_json FROM orders WHERE vendor_id = ? ORDER BY created_at DESC;",
            (str(vendor_id).strip(),),
        )
        for row in cursor.fetchall():
            try:
                orders.append(json.loads(row["payload_json"]))
            except Exception:
                continue
    return orders


def cleanup_expired_orders(ttl_hours: int = 24) -> int:
    """
    Periodic cleanup task:
    1. Removes all orders where expires_at <= now.
    2. Deletes all physical PDF files from disk.
    3. Scans for orphan files in uploads/ not tracked in SQLite.
    Returns the count of purged orders.
    """
    now = datetime.now()
    cutoff_iso = now.isoformat()
    purged_count = 0

    with get_db_connection() as conn:
        cursor = conn.execute(
            "SELECT order_id, status, files_json, payload_json FROM orders WHERE expires_at <= ?;",
            (cutoff_iso,),
        )
        expired_rows = cursor.fetchall()
        for row in expired_rows:
            row_status = str(row["status"] or "").lower()
            payment_status = ""
            data = {}
            if row["payload_json"]:
                try:
                    data = json.loads(row["payload_json"])
                    payment_status = str(data.get("payment_status") or "").upper()
                except Exception:
                    pass
            # Never wipe unprinted active paid/cash/claimed/printing orders via expiry sweep
            if row_status in PROTECTED_ACTIVE_STATUSES or payment_status in PROTECTED_PAYMENT_STATUSES:
                continue

            oid = row["order_id"]
            files = _extract_all_files(data) if data else []
            if not files and row["files_json"]:
                try:
                    files = json.loads(row["files_json"])
                except Exception:
                    pass

            conn.execute("DELETE FROM orders WHERE order_id = ?;", (oid,))
            _delete_files_from_disk(files)
            purged_count += 1

        if purged_count > 0:
            logger.info(f"Cleanup: Purged {purged_count} expired orders and their files from disk.")

    # Orphan file cleanup: remove any abandoned files in uploads/ older than 2 hours that are not in DB
    try:
        _cleanup_orphan_files_on_disk(max_age_hours=2)
    except Exception as e:
        logger.debug(f"Orphan file cleanup note: {e}")

    return purged_count


def _cleanup_orphan_files_on_disk(max_age_hours: int = 2) -> int:
    """Scans uploads/ and unlinks any orphaned files not referenced in SQLite."""
    if not os.path.isdir(UPLOAD_DIR):
        return 0

    orphans_removed = 0
    cutoff = datetime.now() - timedelta(hours=max_age_hours)

    with get_db_connection() as conn:
        cursor = conn.execute("SELECT order_id FROM orders;")
        active_order_ids = {row["order_id"] for row in cursor.fetchall()}

    for root, dirs, files in os.walk(UPLOAD_DIR):
        for fname in files:
            if fname.startswith("."):
                continue
            fpath = os.path.join(root, fname)
            try:
                mtime = datetime.fromtimestamp(os.path.getmtime(fpath))
                if mtime < cutoff:
                    if fname.startswith("ORD-") or fname.startswith("ord_"):
                        is_active = any(
                            fname.startswith(f"{oid}_") or fname.startswith(f"{oid}.")
                            for oid in active_order_ids
                        )
                        if not is_active:
                            os.remove(fpath)
                            orphans_removed += 1
            except (FileNotFoundError, OSError):
                continue

    return orphans_removed


class SQLiteOrderStore(MutableMapping):
    """
    Drop-in dictionary-compatible mapping backed directly by SQLite.
    Allows existing code using ORDERS[id], ORDERS.get(id), id in ORDERS, ORDERS.items(), etc.
    to execute high-speed atomic SQLite queries with zero code breakage.
    """

    def __getitem__(self, key: str) -> Dict[str, Any]:
        item = get_order(str(key))
        if item is None:
            raise KeyError(key)
        return item

    def __setitem__(self, key: str, value: Dict[str, Any]) -> None:
        if isinstance(value, dict):
            value["order_id"] = str(key)
            save_order(value)

    def __delitem__(self, key: str) -> None:
        deleted = delete_order(str(key))
        if deleted is None:
            raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        with get_db_connection() as conn:
            cursor = conn.execute("SELECT order_id FROM orders ORDER BY created_at DESC;")
            for row in cursor.fetchall():
                yield row["order_id"]

    def __len__(self) -> int:
        with get_db_connection() as conn:
            cursor = conn.execute("SELECT COUNT(*) AS cnt FROM orders;")
            row = cursor.fetchone()
            return int(row["cnt"]) if row else 0

    def __contains__(self, key: Any) -> bool:
        if not key:
            return False
        with get_db_connection() as conn:
            cursor = conn.execute("SELECT 1 FROM orders WHERE order_id = ? LIMIT 1;", (str(key).strip(),))
            return cursor.fetchone() is not None

    def get(self, key: str, default: Any = None) -> Any:
        item = get_order(str(key))
        return item if item is not None else default

    def pop(self, key: str, default: Any = None) -> Any:
        item = delete_order(str(key))
        return item if item is not None else default

    def items(self):
        return get_all_orders().items()

    def values(self):
        return get_all_orders().values()

    def keys(self):
        return list(self.__iter__())


# Singleton instance that acts as the in-memory/SQLite ORDERS dictionary
ORDERS: SQLiteOrderStore = SQLiteOrderStore()


def save_orders_to_disk(order: Optional[Dict[str, Any]] = None) -> None:
    """Compatibility helper: Persists order directly to SQLite."""
    if order and isinstance(order, dict) and order.get("order_id"):
        save_order(order)
