"""Durable idempotency journal for Binance Futures Demo order submissions.

A request is reserved before any exchange call. Once marked SUBMITTING, it is
never automatically replayed: a timeout or process restart may have happened
after Binance accepted the order. This intentionally fails closed.
"""
import json


ACTIVE_STATUSES = (
    "PREPARED", "SUBMITTING", "UNKNOWN", "ENTRY_ACCEPTED", "PROTECTED"
)


class DuplicateOrderError(RuntimeError):
    pass


class BinanceOrderJournal:
    def __init__(self, database_url):
        if not database_url:
            raise ValueError("A database URL is required for Binance order journaling.")
        from psycopg import connect
        from psycopg.types.json import Jsonb
        self.database_url = database_url
        self.connect = connect
        self.jsonb = Jsonb

    def initialize(self):
        with self.connect(self.database_url, connect_timeout=3) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS cc_binance_demo_order_journal (
                    request_id text PRIMARY KEY,
                    symbol text NOT NULL,
                    status text NOT NULL,
                    request jsonb NOT NULL,
                    result jsonb,
                    error text,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now()
                )
            """)
            db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS
                cc_binance_demo_one_active_order_per_symbol
                ON cc_binance_demo_order_journal(symbol)
                WHERE status IN
                ('PREPARED','SUBMITTING','UNKNOWN','ENTRY_ACCEPTED','PROTECTED')
            """)

    def claim_one_time_test(self):
        """Atomically consume the lifetime single protected Demo-order allowance.

        Never release this claim, including after failure or reconciliation. This
        deliberately fails closed so this service can submit at most one order.
        """
        with self.connect(self.database_url, connect_timeout=3) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS cc_binance_demo_one_time_guard (
                    guard_key text PRIMARY KEY,
                    claimed_at timestamptz NOT NULL DEFAULT now()
                )
            """)
            claimed = db.execute("""
                INSERT INTO cc_binance_demo_one_time_guard (guard_key)
                VALUES ('single_protected_demo_order_test')
                ON CONFLICT (guard_key) DO NOTHING
                RETURNING guard_key
            """).fetchone()
        return claimed is not None

    def reserve(self, request_id, symbol, request):
        """Atomically reserve a unique request and one active order per symbol."""
        try:
            with self.connect(self.database_url, connect_timeout=3) as db:
                inserted = db.execute("""
                INSERT INTO cc_binance_demo_order_journal
                    (request_id, symbol, status, request)
                VALUES (%s, %s, 'PREPARED', %s)
                ON CONFLICT (request_id) DO NOTHING
                RETURNING request_id
            """, (request_id, symbol, self.jsonb(request))).fetchone()
                if inserted:
                    return {"created": True, "status": "PREPARED"}
                existing = db.execute("""
                    SELECT symbol, status FROM cc_binance_demo_order_journal
                    WHERE request_id = %s
                """, (request_id,)).fetchone()
                if existing:
                    return {"created": False, "status": existing[1], "symbol": existing[0]}
                raise DuplicateOrderError(
                    "Another Binance Demo order is already active or unresolved for this symbol."
                )
        except Exception as error:
            if type(error).__name__ == "UniqueViolation":
                raise DuplicateOrderError(
                    "Another Binance Demo order is already active or unresolved for this symbol."
                ) from None
            raise

    def set_status(self, request_id, status, result=None, error=None):
        allowed = {"SUBMITTING", "UNKNOWN", "ENTRY_ACCEPTED", "PROTECTED"}
        if status not in allowed:
            raise ValueError("Invalid order journal status.")
        with self.connect(self.database_url, connect_timeout=3) as db:
            changed = db.execute("""
                UPDATE cc_binance_demo_order_journal
                SET status = %s, result = %s, error = %s, updated_at = now()
                WHERE request_id = %s
            """, (status, self.jsonb(result) if result is not None else None,
                  error, request_id)).rowcount
            if changed != 1:
                raise RuntimeError("Order journal reservation disappeared.")

    def get(self, request_id):
        with self.connect(self.database_url, connect_timeout=3) as db:
            row = db.execute("""
                SELECT symbol, status, request, result, error
                FROM cc_binance_demo_order_journal WHERE request_id = %s
            """, (request_id,)).fetchone()
        if not row:
            return None
        return {"symbol": row[0], "status": row[1], "request": row[2],
                "result": row[3], "error": row[4]}

    def resolve(self, request_id):
        """Release the per-symbol lock only after exchange reconciliation succeeds."""
        with self.connect(self.database_url, connect_timeout=3) as db:
            changed = db.execute("""
                UPDATE cc_binance_demo_order_journal
                SET status = 'RESOLVED', updated_at = now()
                WHERE request_id = %s
                  AND status IN ('UNKNOWN','ENTRY_ACCEPTED','PROTECTED')
            """, (request_id,)).rowcount
            if changed != 1:
                raise RuntimeError("Only an existing unresolved order can be reconciled.")
