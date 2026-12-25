#!/usr/bin/env bash
set -e

COMMIT_MSG="${1:-chore: update Facebook automation state [skip ci]}"
MAX_RETRIES=8
TMP_DIR=$(mktemp -d -t fb_safe_push_XXXXXX)
trap 'rm -rf "$TMP_DIR"' EXIT

git config --global user.name "github-actions[bot]"
git config --global user.email "github-actions[bot]@users.noreply.github.com"

# 1. Checkpoint SQLite WAL so data/posted_videos.db is a single clean file
if [ -f "data/posted_videos.db" ]; then
  python3 -c "
import sqlite3
conn = sqlite3.connect('data/posted_videos.db', timeout=30.0)
conn.execute('PRAGMA wal_checkpoint(TRUNCATE);')
conn.commit()
conn.close()
" 2>/dev/null || true
fi

# Remove stray WAL/SHM files before staging
rm -f data/posted_videos.db-wal data/posted_videos.db-shm

# 2. Ensure docs/data and web/data stay mirrored before snapshot
python3 -c "
import os, shutil
for name in ('pages_data.json', 'upload_history.json', 'upload_history_recent.json', 'latest_run_summary.json', 'clean_ips.json', 'dirty_ips.json'):
    d = os.path.join('docs/data', name)
    w = os.path.join('web/data', name)
    if os.path.exists(d) and os.path.exists(w):
        if os.path.getmtime(d) >= os.path.getmtime(w):
            shutil.copy2(d, w)
        else:
            shutil.copy2(w, d)
    elif os.path.exists(d) and not os.path.exists(w):
        os.makedirs('web/data', exist_ok=True)
        shutil.copy2(d, w)
    elif os.path.exists(w) and not os.path.exists(d):
        os.makedirs('docs/data', exist_ok=True)
        shutil.copy2(w, d)
" 2>/dev/null || true

# 3. Check if anything actually changed
if [ -z "$(git status --porcelain)" ]; then
  echo "[safe_git_push] No state changes to commit."
  exit 0
fi

# 4. Snapshot every modified/untracked file we care about so merges NEVER lose data
echo "[safe_git_push] Snapshotting local artifacts..."
if [ -f "data/posted_videos.db" ]; then
  cp -f "data/posted_videos.db" "$TMP_DIR/local_posted_videos.db"
fi

# Track exact changed non-DB files safely (handles modified + untracked)
{
  git diff --name-only
  git diff --cached --name-only
  git ls-files --others --exclude-standard
} | sort -u | while IFS= read -r fpath; do
  if [ -n "$fpath" ] && [ "$fpath" != "data/posted_videos.db" ] && [ "$fpath" != "data/posted_videos.db-wal" ] && [ "$fpath" != "data/posted_videos.db-shm" ] && [ -f "$fpath" ]; then
    mkdir -p "$TMP_DIR/files/$(dirname "$fpath")"
    cp -f "$fpath" "$TMP_DIR/files/$fpath"
  fi
done

# 5. Merge + Push retry loop (zero destructive rebase -X theirs on binary DB!)
for i in $(seq 1 "$MAX_RETRIES"); do
  echo "[safe_git_push] Attempt $i/$MAX_RETRIES: fetching origin/main..."
  git fetch origin main

  # Reset cleanly to latest remote HEAD
  git reset --hard origin/main
  git clean -fd data/posted_videos.db-wal data/posted_videos.db-shm 2>/dev/null || true

  # Restore non-DB modified files (merge clean_ips/dirty_ips dicts cleanly)
  if [ -d "$TMP_DIR/files" ]; then
    (cd "$TMP_DIR/files" && find . -type f) | while IFS= read -r rel; do
      clean_rel="${rel#./}"
      if [[ "$clean_rel" == *"clean_ips.json" ]] || [[ "$clean_rel" == *"dirty_ips.json" ]]; then
        python3 - "$TMP_DIR/files/$clean_rel" "$clean_rel" << 'PYEOF'
import json, os, sys
src_p, dst_p = sys.argv[1], sys.argv[2]
key = "clean_ips" if "clean_ips" in dst_p else "dirty_ips"
def load(p):
    if os.path.exists(p):
        try:
            return json.load(open(p, encoding="utf-8"))
        except Exception:
            return {}
    return {}
s = load(src_p)
d = load(dst_p)
merged = dict(d)
if key in s or key in d:
    m_dict = dict(d.get(key, {}))
    m_dict.update(s.get(key, {}))
    merged[key] = m_dict
if s.get("updated_at"):
    merged["updated_at"] = max(str(d.get("updated_at", "")), str(s.get("updated_at", "")))
os.makedirs(os.path.dirname(os.path.abspath(dst_p)), exist_ok=True)
with open(dst_p, "w", encoding="utf-8") as fp:
    json.dump(merged, fp, indent=2, ensure_ascii=False)
PYEOF
      else
        mkdir -p "$(dirname "$clean_rel")"
        cp -f "$TMP_DIR/files/$clean_rel" "$clean_rel"
      fi
    done
  fi

  # UNION-MERGE SQLite rows from our snapshot into origin/main's DB
  if [ -f "$TMP_DIR/local_posted_videos.db" ]; then
    python3 scripts/merge_sqlite_db.py "$TMP_DIR/local_posted_videos.db" "data/posted_videos.db"
  fi

  # Enforce docs/data <-> web/data mirror sync on final commit
  python3 -c "
import os, shutil
for name in ('pages_data.json', 'upload_history.json', 'upload_history_recent.json', 'latest_run_summary.json', 'clean_ips.json', 'dirty_ips.json'):
    d = os.path.join('docs/data', name)
    w = os.path.join('web/data', name)
    if os.path.exists(d):
        os.makedirs('web/data', exist_ok=True)
        shutil.copy2(d, w)
" 2>/dev/null || true

  rm -f data/posted_videos.db-wal data/posted_videos.db-shm
  git add -A

  if [ -z "$(git status --porcelain)" ]; then
    echo "[safe_git_push] Nothing new to push after merge."
    exit 0
  fi

  git commit -m "$COMMIT_MSG"
  if git push origin main; then
    echo "[safe_git_push] SUCCESS on attempt $i!"
    exit 0
  fi

  SLEEP_S=$(( 2 + RANDOM % 6 ))
  echo "[safe_git_push] Push contended; retrying after ${SLEEP_S}s..."
  sleep "$SLEEP_S"
done

echo "[safe_git_push] ERROR: Failed to push after $MAX_RETRIES attempts."
exit 1
