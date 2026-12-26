import os
import tempfile
import unittest
from datetime import datetime, timedelta
from app.core import db


class TestBugfixRegressions(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "test_bugfixes.db")
        self.upload_dir = os.path.join(self.temp_dir.name, "uploads")
        os.makedirs(self.upload_dir, exist_ok=True)

        self.orig_db_path = db.get_db_path()
        self.orig_upload_dir = db.UPLOAD_DIR

        os.environ["SQLITE_DB_PATH"] = self.db_path
        db.UPLOAD_DIR = self.upload_dir
        db.init_db()

    def tearDown(self):
        os.environ["SQLITE_DB_PATH"] = self.orig_db_path
        db.UPLOAD_DIR = self.orig_upload_dir
        self.temp_dir.cleanup()

    def test_prune_preserves_active_paid_and_cash_orders(self):
        """Draft uploads beyond max_vendor_docs must NOT delete paid/cash/claimed orders."""
        v_dir = os.path.join(self.upload_dir, "v_protect")
        os.makedirs(v_dir, exist_ok=True)

        paid_file = os.path.join(v_dir, "ORD-PAID_1.pdf")
        cash_file = os.path.join(v_dir, "ORD-CASH_1.pdf")
        for fp in (paid_file, cash_file):
            with open(fp, "w") as f:
                f.write("important pdf")

        base_time = datetime.now() - timedelta(hours=2)
        db.save_order({
            "order_id": "ORD-PAID",
            "vendor_id": "v_protect",
            "status": "paid",
            "payment_status": "PAID",
            "created_at": base_time.isoformat(),
            "files": [paid_file],
        }, max_vendor_docs=5)
        db.save_order({
            "order_id": "ORD-CASH",
            "vendor_id": "v_protect",
            "status": "pending_cash",
            "payment_status": "CASH_AT_COUNTER",
            "created_at": (base_time + timedelta(minutes=1)).isoformat(),
            "files": [cash_file],
        }, max_vendor_docs=5)

        draft_files = []
        for i in range(6):
            fp = os.path.join(v_dir, f"ORD-DRAFT-{i}_1.pdf")
            with open(fp, "w") as f:
                f.write(f"draft {i}")
            draft_files.append(fp)
            db.save_order({
                "order_id": f"ORD-DRAFT-{i}",
                "vendor_id": "v_protect",
                "status": "awaiting_payment",
                "created_at": (base_time + timedelta(minutes=10 + i)).isoformat(),
                "files": [fp],
            }, max_vendor_docs=5)

        self.assertIsNotNone(db.get_order("ORD-PAID"))
        self.assertTrue(os.path.exists(paid_file))
        self.assertIsNotNone(db.get_order("ORD-CASH"))
        self.assertTrue(os.path.exists(cash_file))
        self.assertIsNone(db.get_order("ORD-DRAFT-0"))
        self.assertFalse(os.path.exists(draft_files[0]))

    def test_atomic_status_transition_blocks_terminal_resurrection(self):
        """A cancelled or completed order must never be overwritten back to printing/paid."""
        db.save_order({
            "order_id": "ORD-TERM-1",
            "vendor_id": "v_term",
            "status": "cancelled",
            "cart_invalidated": True,
        })
        updated, reason = db.transition_order_status("ORD-TERM-1", "printing")
        self.assertIsNone(updated)
        self.assertEqual(reason, "terminal_state")
        self.assertEqual(db.get_order("ORD-TERM-1")["status"], "cancelled")

        db.save_order({
            "order_id": "ORD-TERM-2",
            "vendor_id": "v_term",
            "status": "paid",
            "payment_status": "PAID",
        })
        updated2, reason2 = db.transition_order_status("ORD-TERM-2", "printing")
        self.assertIsNotNone(updated2)
        self.assertIsNone(reason2)
        self.assertEqual(updated2["status"], "printing")
        self.assertIsNotNone(updated2.get("printing_started_at"))

    def test_vendor_persistence_in_sqlite(self):
        """Vendor records persisted in SQLite must survive dict clears and report exists correctly."""
        self.assertFalse(db.vendor_exists("john_doe"))
        profile = {
            "vendor_id": "john_doe",
            "email": "john.doe@gmail.com",
            "shop_name": "John Prints",
            "vendor_name": "John Prints",
            "upi_id": "john@okaxis",
            "bw_price": 3.0,
            "color_price": 12.0,
            "onboarded": True,
            "onboarding_completed": True,
        }
        db.save_vendor(profile)
        self.assertTrue(db.vendor_exists("john_doe"))
        loaded = db.get_vendor("john_doe")
        self.assertEqual(loaded["shop_name"], "John Prints")
        self.assertEqual(loaded["upi_id"], "john@okaxis")
        self.assertEqual(loaded["bw_price"], 3.0)

    def test_prune_keeps_new_draft_when_protected_orders_fill_cap(self):
        """A newly saved draft must not be immediately deleted when 5 protected orders fill the limit."""
        v_dir = os.path.join(self.upload_dir, "v_full")
        os.makedirs(v_dir, exist_ok=True)
        base_time = datetime.now() - timedelta(hours=1)

        paid_files = []
        for i in range(5):
            fp = os.path.join(v_dir, f"ORD-FULL-PAID-{i}_1.pdf")
            with open(fp, "w") as f:
                f.write(f"paid {i}")
            paid_files.append(fp)
            db.save_order({
                "order_id": f"ORD-FULL-PAID-{i}",
                "vendor_id": "v_full",
                "status": "paid",
                "payment_status": "PAID",
                "created_at": (base_time + timedelta(minutes=i)).isoformat(),
                "files": [fp],
            }, max_vendor_docs=5)

        draft_fp = os.path.join(v_dir, "ORD-NEW-DRAFT_1.pdf")
        with open(draft_fp, "w") as f:
            f.write("new draft")
        db.save_order({
            "order_id": "ORD-NEW-DRAFT",
            "vendor_id": "v_full",
            "status": "awaiting_payment",
            "created_at": (base_time + timedelta(minutes=10)).isoformat(),
            "files": [draft_fp],
        }, max_vendor_docs=5)

        self.assertIsNotNone(db.get_order("ORD-NEW-DRAFT"))
        self.assertTrue(os.path.exists(draft_fp))
        for i, fp in enumerate(paid_files):
            self.assertIsNotNone(db.get_order(f"ORD-FULL-PAID-{i}"))
            self.assertTrue(os.path.exists(fp))

    def test_normalize_vendor_id(self):
        """normalize_vendor_id should strip path traversal, lowercase, and unify dots/spaces."""
        self.assertEqual(db.normalize_vendor_id(" John.Doe "), "john_doe")
        self.assertEqual(db.normalize_vendor_id("../ABHAYV175"), "abhayv175")
        self.assertEqual(db.normalize_vendor_id("shop_alpha"), "shop_alpha")
        self.assertEqual(db.normalize_vendor_id(""), "")

    def test_transition_blocks_unpaid_jump_and_rejected_terminal(self):
        """Unpaid drafts cannot jump to printing/completed, and rejected orders are terminal."""
        db.save_order({
            "order_id": "ORD-DRAFT-JMP",
            "vendor_id": "v_state",
            "status": "awaiting_payment",
        })
        res, err = db.transition_order_status("ORD-DRAFT-JMP", "printing")
        self.assertIsNone(res)
        self.assertEqual(err, "invalid_transition")

        res2, err2 = db.transition_order_status("ORD-DRAFT-JMP", "rejected")
        self.assertIsNotNone(res2)
        self.assertIsNone(err2)
        self.assertEqual(res2["payment_status"], "REJECTED")

        res3, err3 = db.transition_order_status("ORD-DRAFT-JMP", "paid")
        self.assertIsNone(res3)
        self.assertEqual(err3, "terminal_state")

        db.save_order({
            "order_id": "ORD-TO-PAID",
            "vendor_id": "v_state",
            "status": "upi_claimed",
            "payment_status": "PAYMENT_CLAIMED",
        })
        paid_res, paid_err = db.transition_order_status("ORD-TO-PAID", "paid")
        self.assertIsNone(paid_err)
        self.assertEqual(paid_res["payment_status"], "PAID")
        self.assertIsNotNone(paid_res.get("paid_at"))

    def test_prune_exempts_completed_orders(self):
        """Completed order receipts must not be deleted when drafts exceed max_vendor_docs."""
        base_time = datetime.now() - timedelta(hours=2)
        db.save_order({
            "order_id": "ORD-DONE-1",
            "vendor_id": "v_hist",
            "status": "completed",
            "payment_status": "COMPLETED",
            "total_amount": 42.0,
            "created_at": base_time.isoformat(),
        }, max_vendor_docs=5)
        for i in range(6):
            db.save_order({
                "order_id": f"ORD-HIST-DRAFT-{i}",
                "vendor_id": "v_hist",
                "status": "awaiting_payment",
                "created_at": (base_time + timedelta(minutes=10 + i)).isoformat(),
            }, max_vendor_docs=5)
        self.assertIsNotNone(db.get_order("ORD-DONE-1"))
        self.assertEqual(db.get_order("ORD-DONE-1")["total_amount"], 42.0)

    def test_cleanup_expired_orders_preserves_paid_orders(self):
        """Expiry sweep must never wipe unprinted paid/cash/printing orders."""
        old_time = (datetime.now() - timedelta(hours=48)).isoformat()
        with db.get_db_connection() as conn:
            for oid, st, pst in (
                ("ORD-EXP-PAID", "paid", "PAID"),
                ("ORD-EXP-DRAFT", "awaiting_payment", "PENDING_PAYMENT"),
            ):
                payload = {"order_id": oid, "vendor_id": "v_exp", "status": st, "payment_status": pst, "created_at": old_time}
                import json
                conn.execute(
                    """
                    INSERT INTO orders (order_id, vendor_id, status, payload_json, created_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (oid, "v_exp", st, json.dumps(payload), old_time, old_time),
                )
        purged = db.cleanup_expired_orders(ttl_hours=24)
        self.assertEqual(purged, 1)
        self.assertIsNotNone(db.get_order("ORD-EXP-PAID"))
        self.assertIsNone(db.get_order("ORD-EXP-DRAFT"))

    def test_orphan_cleanup_preserves_ord_underscore_ids(self):
        """Orphan sweep must recognize ord_ IDs containing underscores and remove truly orphaned files."""
        import time
        v_dir = os.path.join(self.upload_dir, "v_orph")
        os.makedirs(v_dir, exist_ok=True)
        db.save_order({
            "order_id": "ord_abc123def456",
            "vendor_id": "v_orph",
            "status": "awaiting_payment",
        })
        keep_fp = os.path.join(v_dir, "ord_abc123def456_doc1.pdf")
        drop_fp = os.path.join(v_dir, "ord_stale000000_doc1.pdf")
        for fp in (keep_fp, drop_fp):
            with open(fp, "w") as f:
                f.write("data")
            old_ts = time.time() - 10800
            os.utime(fp, (old_ts, old_ts))

        removed = db._cleanup_orphan_files_on_disk(max_age_hours=2)
        self.assertEqual(removed, 1)
        self.assertTrue(os.path.exists(keep_fp))
        self.assertFalse(os.path.exists(drop_fp))

    def test_save_vendor_preserving_session_keeps_latest_hash(self):
        """Atomic profile updates must preserve SQLite's current session_token_hash and strip plaintext."""
        db.save_vendor({
            "vendor_id": "v_sess",
            "upi_id": "old@okaxis",
            "session_token_hash": "hash_newer_login",
        })
        saved = db.save_vendor_preserving_session({
            "vendor_id": "v_sess",
            "upi_id": "new@okaxis",
            "session_token_hash": "hash_stale_cache",
            "session_token": "should_never_persist",
        })
        reloaded = db.get_vendor("v_sess")
        self.assertEqual(saved["upi_id"], "new@okaxis")
        self.assertEqual(reloaded["upi_id"], "new@okaxis")
        self.assertEqual(reloaded["session_token_hash"], "hash_newer_login")
        self.assertNotIn("session_token", reloaded)

    def test_completing_expired_paid_order_resets_retention_deadline(self):
        """Completing an already-expired paid order must extend expires_at from completion time."""
        import json
        old_time = (datetime.now() - timedelta(hours=48)).isoformat()
        with db.get_db_connection() as conn:
            payload = {
                "order_id": "ORD-COMP-RET",
                "vendor_id": "v_ret",
                "status": "paid",
                "payment_status": "PAID",
                "created_at": old_time,
                "expires_at": old_time,
            }
            conn.execute(
                """
                INSERT INTO orders (order_id, vendor_id, status, payload_json, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?);
                """,
                ("ORD-COMP-RET", "v_ret", "paid", json.dumps(payload), old_time, old_time),
            )
        updated, err = db.transition_order_status("ORD-COMP-RET", "completed")
        self.assertIsNone(err)
        self.assertEqual(updated["status"], "completed")
        self.assertGreater(updated["expires_at"], datetime.now().isoformat())
        purged = db.cleanup_expired_orders(ttl_hours=24)
        self.assertEqual(purged, 0)
        self.assertIsNotNone(db.get_order("ORD-COMP-RET"))

    def test_update_vendor_fields_merges_without_clobbering_concurrent_edits(self):
        """Partial field updates must preserve unrelated fields and session_token_hash."""
        db.save_vendor({
            "vendor_id": "v_merge",
            "upi_id": "fresh@okaxis",
            "bw_price": 2.0,
            "session_token_hash": "hash_active",
        })
        # Pricing patch must keep fresh UPI and active session hash
        after_price = db.update_vendor_fields(
            "v_merge", {"bw_price": 3.5}, preserve_session_hash=True
        )
        self.assertEqual(after_price["upi_id"], "fresh@okaxis")
        self.assertEqual(after_price["bw_price"], 3.5)
        self.assertEqual(after_price["session_token_hash"], "hash_active")
        # Auth patch updates hash without reverting UPI or pricing
        after_auth = db.update_vendor_fields(
            "v_merge",
            {"session_token_hash": "hash_new", "status": "authenticated"},
            defaults={"upi_id": "stale@okaxis", "bw_price": 1.0},
            preserve_session_hash=False,
        )
        self.assertEqual(after_auth["upi_id"], "fresh@okaxis")
        self.assertEqual(after_auth["bw_price"], 3.5)
        self.assertEqual(after_auth["session_token_hash"], "hash_new")


if __name__ == "__main__":
    unittest.main()
