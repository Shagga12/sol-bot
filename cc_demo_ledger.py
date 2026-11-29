"""Durable bot state and closed trades for the Capital Connect paper demo."""


class PaperStateConflict(Exception):
    pass


class PaperLedger:
    def __init__(self, database_url):
        from psycopg import connect
        from psycopg.types.json import Jsonb

        self.database_url = database_url
        self.connect = connect
        self.jsonb = Jsonb

    def restore(self):
        with self.connect(self.database_url, connect_timeout=3) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS cc_binance_demo_v2_closed_trades (
                    sequence bigint GENERATED ALWAYS AS IDENTITY,
                    trade_id uuid PRIMARY KEY,
                    trade jsonb NOT NULL,
                    realized_pnl double precision NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS cc_binance_demo_v2_state (
                    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
                    version uuid,
                    state jsonb NOT NULL
                )
            """)
            db.execute("""
                INSERT INTO cc_binance_demo_v2_state (state)
                VALUES ('{}') ON CONFLICT DO NOTHING
            """)
            version, state = db.execute("""
                SELECT version, state FROM cc_binance_demo_v2_state FOR UPDATE
            """).fetchone()
            rows = db.execute("""
                SELECT trade, realized_pnl
                FROM cc_binance_demo_v2_closed_trades
                ORDER BY sequence
            """).fetchall()
        return version, state, [trade for trade, _ in rows], sum(pnl for _, pnl in rows)

    def save(self, previous_version, version, state, closed_trade=None):
        with self.connect(self.database_url, connect_timeout=3) as db:
            result = db.execute("""
                UPDATE cc_binance_demo_v2_state SET version = %s, state = %s
                WHERE version IS NOT DISTINCT FROM %s::uuid
            """, (version, self.jsonb(state), previous_version))
            if not result.rowcount:
                current, = db.execute("""
                    SELECT version FROM cc_binance_demo_v2_state
                """).fetchone()
                if current == version:
                    return
                raise PaperStateConflict
            if closed_trade is not None:
                trade_id, trade, realized_pnl = closed_trade
                db.execute("""
                    INSERT INTO cc_binance_demo_v2_closed_trades (trade_id, trade, realized_pnl)
                    VALUES (%s, %s, %s)
                """, (trade_id, self.jsonb(trade), realized_pnl))
