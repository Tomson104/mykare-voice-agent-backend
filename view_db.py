"""Print the appointments database as readable tables.

Usage:
    uv run python view_db.py
"""

import sqlite3

import db


def print_table(conn: sqlite3.Connection, table: str) -> None:
    cur = conn.execute(f"SELECT * FROM {table}")
    cols = [d[0] for d in cur.description]
    rows = [[("" if v is None else str(v)) for v in r] for r in cur.fetchall()]

    # Column widths sized to the longest value (or header).
    widths = [
        max(len(cols[i]), *(len(r[i]) for r in rows)) if rows else len(cols[i])
        for i in range(len(cols))
    ]

    def line(values):
        return " | ".join(v.ljust(widths[i]) for i, v in enumerate(values))

    print(f"\n=== {table} ({len(rows)} rows) ===")
    print(line(cols))
    print("-+-".join("-" * w for w in widths))
    for r in rows:
        print(line(r))


if __name__ == "__main__":
    conn = sqlite3.connect(db.DB_PATH)
    for table in ("users", "appointments"):
        print_table(conn, table)
    conn.close()
