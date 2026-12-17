from math import ceil
from time import time

MAX_DAILY_WRITES = 300
# Only a count is persisted. Ordinary calls and old rows each cost one.
_COUNT = (
    "SELECT COALESCE(SUM(CASE WHEN tool='forward_messages' AND action='send' "
    "AND CAST(args_summary AS INTEGER) BETWEEN 2 AND 20 THEN CAST(args_summary AS INTEGER) "
    "ELSE 1 END),0) FROM audit_log WHERE "
)
_DAILY_WRITES = (
    "action = 'send' AND ts > datetime('now', '-24 hours') "
    "AND decision IN ('allow', 'ask', 'ask_approved', 'ask_denied', 'ask_timeout')"
)


def daily_write_limit(db):
    row = db.execute("SELECT value FROM settings WHERE key = 'daily_write_limit'").fetchone()
    if row is None:
        return MAX_DAILY_WRITES
    value = row["value"]
    if value.isascii() and value.isdigit() and len(value) <= 3:
        limit = int(value)
        if limit <= MAX_DAILY_WRITES:
            return limit
    return 0


def daily_write_used(db):
    return db.execute(_COUNT + _DAILY_WRITES).fetchone()[0]


def daily_reservation_allowed(db, record_id):
    limit = daily_write_limit(db)
    if not limit or not db.execute(
        "SELECT 1 FROM audit_log WHERE id = ? AND " + _DAILY_WRITES, (record_id,),
    ).fetchone():
        return False
    return daily_write_used(db) <= limit


def flood_delay(db, account_id):
    row = db.execute(
        "SELECT value FROM settings WHERE key = ?", (f"write_pause:{account_id}",)
    ).fetchone()
    return max(0, ceil(float(row["value"]) - time())) if row else 0


def exhausted(db, client_id, account_id, action, limit):
    if limit is None:
        return False
    used = db.execute(
        _COUNT + """client_id = ? AND account_id = ? AND action = ?
             AND ts > datetime('now', '-1 hour')
             AND decision IN ('allow', 'ask', 'ask_approved', 'ask_denied', 'ask_timeout')""",
        (client_id, account_id, action),
    ).fetchone()[0]
    return used >= limit


def delivery_fits(db,when,units):
    """Check all rolling 24-hour windows containing the proposed delivery."""
    when=int(time()) if when is None else when
    limit=daily_write_limit(db)
    rows=db.execute("""WITH slots AS (
        SELECT CASE WHEN args_summary GLOB '*@[0-9]*'
                    THEN CAST(substr(args_summary,instr(args_summary,'@')+1) AS INTEGER)
                    ELSE unixepoch(ts) END AS at,
               CASE WHEN tool='forward_messages' AND CAST(args_summary AS INTEGER) BETWEEN 2 AND 20
                    THEN CAST(args_summary AS INTEGER) ELSE 1 END AS weight
        FROM audit_log WHERE action='send' AND decision IN ('allow','ask','ask_approved')
    ) SELECT at,weight FROM slots WHERE at>? AND at<? ORDER BY at""",(when-86400,when+86400))
    window=[]
    first=0
    total=units
    for at,weight in rows:
        while first<len(window) and window[first][0]<=at-86400:
            total-=window[first][1]
            first+=1
        window.append((at,weight))
        total+=weight
        if total>limit:
            return False
    return units<=limit
