#!/usr/bin/env python3
"""
Row-level union merger for data/posted_videos.db.

Usage:
    python scripts/merge_sqlite_db.py <source_db> <target_db>

Merges all rows from <source_db> into <target_db> WITHOUT losing writes from
either database. Checkpoints WAL mode into a clean single SQLite file.
"""

import os
import sqlite3
import sys


STATUS_PRIORITY = {
    "posted": 5,
    "success": 5,
    "selected": 3,
    "failed_retryable": 2,
    "failed_permanent": 4,
    "no_content": 2,
    "skipped": 2,
    "failed": 2,
    "running": 1,
}


def checkpoint_wal(db_path: str) -> None:
    if not os.path.exists(db_path):
        return
    try:
        conn = sqlite3.connect(db_path, timeout=30.0)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[merge_sqlite_db] WARN checkpoint {db_path}: {e}")


def get_tables(conn: sqlite3.Connection) -> set:
    cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    return {r[0] for r in cur.fetchall()}


def get_columns(conn: sqlite3.Connection, table: str) -> list:
    cur = conn.execute(f"PRAGMA table_info({table})")
    return [r[1] for r in cur.fetchall()]


def merge_videos(src: sqlite3.Connection, dst: sqlite3.Connection) -> int:
    src_cols = [c for c in get_columns(src, "videos") if c != "id"]
    dst_cols = [c for c in get_columns(dst, "videos") if c != "id"]
    cols = [c for c in src_cols if c in dst_cols]
    if not cols:
        return 0

    col_list = ", ".join(cols)
    placeholders = ", ".join(["?"] * len(cols))
    idx_pid = cols.index("page_id")
    idx_fid = cols.index("drive_file_id")
    idx_status = cols.index("status") if "status" in cols else -1
    idx_fbid = cols.index("facebook_video_id") if "facebook_video_id" in cols else -1
    idx_posted = cols.index("posted_at") if "posted_at" in cols else -1

    existing = {}
    for row in dst.execute(f"SELECT id, {col_list} FROM videos"):
        row_id = row[0]
        vals = row[1:]
        key = (str(vals[idx_pid]), str(vals[idx_fid]))
        existing[key] = (
            row_id,
            str(vals[idx_status] or "") if idx_status >= 0 else "",
            vals[idx_fbid] if idx_fbid >= 0 else None,
            vals[idx_posted] if idx_posted >= 0 else None,
        )

    merged = 0
    for row in src.execute(f"SELECT {col_list} FROM videos"):
        key = (str(row[idx_pid]), str(row[idx_fid]))
        if key not in existing:
            dst.execute(f"INSERT OR IGNORE INTO videos ({col_list}) VALUES ({placeholders})", row)
            merged += 1
        else:
            row_id, dst_status, dst_fbid, dst_posted = existing[key]
            src_status = str(row[idx_status] or "") if idx_status >= 0 else ""
            src_fbid = row[idx_fbid] if idx_fbid >= 0 else None
            src_posted = row[idx_posted] if idx_posted >= 0 else None
            src_prio = STATUS_PRIORITY.get(src_status, 0)
            dst_prio = STATUS_PRIORITY.get(dst_status, 0)
            # Upgrade row if source has higher-priority status or missing facebook_video_id
            if src_prio > dst_prio or (src_prio == dst_prio and src_fbid and not dst_fbid):
                set_clause = ", ".join(f"{c} = ?" for c in cols)
                dst.execute(f"UPDATE videos SET {set_clause} WHERE id = ?", (*row, row_id))
                merged += 1
            elif src_status == "posted" and dst_status == "posted" and src_posted and (not dst_posted or str(src_posted) > str(dst_posted)):
                dst.execute("UPDATE videos SET posted_at = ? WHERE id = ?", (src_posted, row_id))
                merged += 1

    dst.commit()
    return merged


def merge_runs(src: sqlite3.Connection, dst: sqlite3.Connection) -> int:
    src_cols = [c for c in get_columns(src, "runs") if c != "id"]
    dst_cols = [c for c in get_columns(dst, "runs") if c != "id"]
    cols = [c for c in src_cols if c in dst_cols]
    if not cols:
        return 0

    col_list = ", ".join(cols)
    placeholders = ", ".join(["?"] * len(cols))
    idx_pid = cols.index("page_id")
    idx_rid = cols.index("run_id") if "run_id" in cols else -1
    idx_started = cols.index("started_at")
    idx_status = cols.index("status") if "status" in cols else -1

    existing = {}
    for row in dst.execute(f"SELECT id, {col_list} FROM runs"):
        row_id = row[0]
        vals = row[1:]
        key = (str(vals[idx_pid]), str(vals[idx_rid] or "") if idx_rid >= 0 else "", str(vals[idx_started]))
        existing[key] = (row_id, str(vals[idx_status] or "") if idx_status >= 0 else "")

    merged = 0
    for row in src.execute(f"SELECT {col_list} FROM runs"):
        key = (str(row[idx_pid]), str(row[idx_rid] or "") if idx_rid >= 0 else "", str(row[idx_started]))
        if key not in existing:
            dst.execute(f"INSERT INTO runs ({col_list}) VALUES ({placeholders})", row)
            merged += 1
        else:
            row_id, dst_status = existing[key]
            src_status = str(row[idx_status] or "") if idx_status >= 0 else ""
            if dst_status == "running" and src_status != "running":
                set_clause = ", ".join(f"{c} = ?" for c in cols)
                dst.execute(f"UPDATE runs SET {set_clause} WHERE id = ?", (*row, row_id))
                merged += 1

    dst.commit()
    return merged


def ensure_table_schema(src: sqlite3.Connection, dst: sqlite3.Connection, table: str) -> None:
    row = src.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    if row and row[0]:
        create_sql = row[0].replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1)
        dst.execute(create_sql)
        dst.commit()


def merge_generic_unique(src: sqlite3.Connection, dst: sqlite3.Connection, table: str) -> int:
    if table not in get_tables(dst):
        ensure_table_schema(src, dst, table)
    src_cols = [c for c in get_columns(src, table) if c != "id"]
    dst_cols = [c for c in get_columns(dst, table) if c != "id"]
    cols = [c for c in src_cols if c in dst_cols]
    if not cols:
        return 0
    col_list = ", ".join(cols)
    placeholders = ", ".join(["?"] * len(cols))

    before = dst.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    for row in src.execute(f"SELECT {col_list} FROM {table}"):
        dst.execute(f"INSERT OR IGNORE INTO {table} ({col_list}) VALUES ({placeholders})", row)
    dst.commit()
    after = dst.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    return after - before


def merge_posted_photos(src: sqlite3.Connection, dst: sqlite3.Connection) -> int:
    if "posted_photos" not in get_tables(dst):
        ensure_table_schema(src, dst, "posted_photos")
    return merge_generic_unique(src, dst, "posted_photos")


def merge_posted_infographics(src: sqlite3.Connection, dst: sqlite3.Connection) -> int:
    if "posted_infographics" not in get_tables(dst):
        ensure_table_schema(src, dst, "posted_infographics")
    src_cols = [c for c in get_columns(src, "posted_infographics") if c != "id"]
    dst_cols = [c for c in get_columns(dst, "posted_infographics") if c != "id"]
    cols = [c for c in src_cols if c in dst_cols]
    if not cols:
        return 0
    col_list = ", ".join(cols)
    placeholders = ", ".join(["?"] * len(cols))

    idx_pid = cols.index("page_id") if "page_id" in cols else -1
    idx_fbid = cols.index("fb_photo_id") if "fb_photo_id" in cols else -1
    idx_slug = cols.index("topic_slug") if "topic_slug" in cols else -1
    idx_posted = cols.index("posted_at") if "posted_at" in cols else -1

    seen = set()
    for row in dst.execute(f"SELECT {col_list} FROM posted_infographics"):
        seen.add((
            str(row[idx_pid]) if idx_pid >= 0 else "",
            str(row[idx_fbid] or "") if idx_fbid >= 0 else "",
            str(row[idx_slug] or "") if idx_slug >= 0 else "",
            str(row[idx_posted] or "") if idx_posted >= 0 else "",
        ))

    merged = 0
    for row in src.execute(f"SELECT {col_list} FROM posted_infographics"):
        key = (
            str(row[idx_pid]) if idx_pid >= 0 else "",
            str(row[idx_fbid] or "") if idx_fbid >= 0 else "",
            str(row[idx_slug] or "") if idx_slug >= 0 else "",
            str(row[idx_posted] or "") if idx_posted >= 0 else "",
        )
        if key not in seen:
            dst.execute(f"INSERT OR IGNORE INTO posted_infographics ({col_list}) VALUES ({placeholders})", row)
            seen.add(key)
            merged += 1
    dst.commit()
    return merged


def merge_databases(src_path: str, dst_path: str) -> None:
    if not os.path.exists(src_path) or os.path.getsize(src_path) == 0:
        print(f"[merge_sqlite_db] Source DB missing/empty: {src_path}")
        return
    if not os.path.exists(dst_path) or os.path.getsize(dst_path) == 0:
        import shutil
        os.makedirs(os.path.dirname(os.path.abspath(dst_path)), exist_ok=True)
        shutil.copy2(src_path, dst_path)
        checkpoint_wal(dst_path)
        print(f"[merge_sqlite_db] Target DB missing; copied {src_path} -> {dst_path}")
        return

    checkpoint_wal(src_path)
    checkpoint_wal(dst_path)

    src = sqlite3.connect(src_path, timeout=30.0)
    dst = sqlite3.connect(dst_path, timeout=30.0)
    try:
        src_tables = get_tables(src)
        summary = {}
        if "videos" in src_tables and "videos" in get_tables(dst):
            summary["videos"] = merge_videos(src, dst)
        if "runs" in src_tables and "runs" in get_tables(dst):
            summary["runs"] = merge_runs(src, dst)
        if "posted_photos" in src_tables:
            summary["posted_photos"] = merge_posted_photos(src, dst)
        if "posted_infographics" in src_tables:
            summary["posted_infographics"] = merge_posted_infographics(src, dst)
        for tbl in sorted(src_tables - {"videos", "runs", "posted_photos", "posted_infographics"}):
            summary[tbl] = merge_generic_unique(src, dst, tbl)
        print(f"[merge_sqlite_db] Merged cleanly into {dst_path}: {summary}")
    finally:
        src.close()
        dst.close()

    checkpoint_wal(dst_path)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print("Usage: python scripts/merge_sqlite_db.py <source_db> <target_db>")
        sys.exit(2)
    merge_databases(sys.argv[1], sys.argv[2])
