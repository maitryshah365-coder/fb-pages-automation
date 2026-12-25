import os
import sys
import json
import sqlite3
import subprocess
import urllib.request
from datetime import datetime, timezone, timedelta

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(BASE_DIR, "data", "posted_videos.db")
PAGES_PATH = os.path.join(BASE_DIR, "docs", "data", "pages_data.json")

# Explicitly held individual page IDs (do NOT count for watchdog dispatches)
HELD_PAGE_IDS = {
    "883354574851891",  # Torres Matthew (ON HOLD per user request)
}

DAILY_TARGET = 4

print("=" * 80)
print("🛡️ AUTONOMOUS 4-SLOT GUARANTEE WATCHDOG ENGINE (DB + META + DRIVE AWARE)")
print("=" * 80)

now_utc = datetime.now(timezone.utc)
current_hour = now_utc.hour
current_date_str = now_utc.strftime("%Y-%m-%d")

print(f"Current UTC Time: {now_utc.strftime('%Y-%m-%d %H:%M:%S UTC')}")
print(f"Current UTC Hour: {current_hour}")

with open(PAGES_PATH, "r", encoding="utf-8") as f:
    pages_data = json.load(f)

pages = pages_data.get("pages", [])

# Build per-page Meta video stats (today count + latest timestamp) and Drive stock
meta_today = {}
meta_recent_4h = {}
drive_stock = {}
account_pages = {}
cutoff_4h_dt = now_utc - timedelta(hours=3, minutes=45)

for p in pages:
    pid = str(p.get("id"))
    acc = p.get("account", "Unknown")
    account_pages.setdefault(acc, []).append(pid)
    drive_stock[pid] = int(p.get("drive_videos_count") or 0)
    t_cnt = 0
    r_cnt = 0
    seen_ids = set()
    for v in (p.get("videos") or []):
        vid = str(v.get("id") or "")
        if not vid or vid in seen_ids:
            continue
        seen_ids.add(vid)
        iso = v.get("created_time_iso") or ""
        if not iso:
            continue
        try:
            dt = datetime.fromisoformat(iso.replace("+0000", "+00:00").replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt = dt.astimezone(timezone.utc)
        except Exception:
            continue
        if dt.strftime("%Y-%m-%d") == current_date_str:
            t_cnt += 1
        if dt >= cutoff_4h_dt:
            r_cnt += 1
    meta_today[pid] = t_cnt
    meta_recent_4h[pid] = r_cnt

conn = sqlite3.connect(DB_PATH)
cursor = conn.cursor()
cutoff_4h_iso = cutoff_4h_dt.isoformat()
cutoff_today = f"{current_date_str}T00:00:00"

dispatches = []

usa_accounts = [
    {"name": "Meghal Chauhan (USA)", "flag": "usa1", "workflow": "post.yml"},
    {"name": "Mia Shah (USA)", "flag": "usa2", "workflow": "post.yml", "on_hold": True},
    {"name": "Radika Patel (USA)", "flag": "usa3", "workflow": "post.yml", "on_hold": True},
    {"name": "Rohini Dutt (USA)", "flag": "usa4", "workflow": "post.yml"},
    {"name": "Sejal Soni (USA)", "flag": "usa5", "workflow": "post.yml"},
    {"name": "Kalpesh Shah (USA)", "flag": "usa6", "workflow": "post.yml"},
    {"name": "Henny Panchal (USA)", "flag": "usa7", "workflow": "post.yml"},
    {"name": "Kiya Taily (USA)", "flag": "usa8", "workflow": "post.yml"},
    {"name": "Prince Shah (USA)", "flag": "usa9", "workflow": "post.yml"},
    {"name": "Sweta Mummu (USA)", "flag": "usa10", "workflow": "post.yml"},
]

uk_accounts = [
    {"name": "Binjal Mehra (UK)", "flag": "uk_account_1", "workflow": "uk_london_post.yml"},
    {"name": "Chanda Nai (UK)", "flag": "uk_account_2", "workflow": "uk_london_post.yml"},
    {"name": "Mahi Patel (UK)", "flag": "uk_account_3", "workflow": "uk_london_post.yml"},
    {"name": "Nidhi Desai (UK)", "flag": "uk_account_4", "workflow": "uk_london_post.yml"},
    {"name": "Richi Patel (UK)", "flag": "uk_account_5", "workflow": "uk_london_post.yml"},
    {"name": "Sweta Shah (UK)", "flag": "uk_account_6", "workflow": "uk_london_post.yml"},
    {"name": "Riya Gaur (UK)", "flag": "uk_account_7", "workflow": "uk_london_post.yml"},
]


def is_workflow_busy(wf_name: str, gh_repo: str, gh_token: str) -> bool:
    """Avoid spam-dispatching when multiple runs of the workflow are already queued/running."""
    if not (gh_repo and gh_token):
        return False
    try:
        url = f"https://api.github.com/repos/{gh_repo}/actions/workflows/{wf_name}/runs?status=in_progress&per_page=10"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {gh_token}",
                "Accept": "application/vnd.github.v3+json",
                "User-Agent": "Slot-Watchdog-Bot",
            },
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("total_count", 0) >= 4:
                return True
    except Exception:
        pass
    return False


def check_account_status(acc_info, is_usa):
    name = acc_info["name"]
    if acc_info.get("on_hold"):
        print(f"[{name}] ⏸️ ON HOLD. Skipping watchdog dispatch.")
        return

    all_pids = account_pages.get(name, [])
    if not all_pids:
        for k in account_pages:
            if acc_info["flag"].lower() in k.lower() or name.split()[0].lower() in k.lower():
                all_pids = account_pages[k]
                break

    if not all_pids:
        print(f"⚠️ Account {name}: No registered pages found.")
        return

    # Only evaluate active, non-held pages that actually have Drive videos left!
    eligible_pids = [
        pid for pid in all_pids
        if pid not in HELD_PAGE_IDS and drive_stock.get(pid, 0) > 0
    ]
    if not eligible_pids:
        print(f"[{name}] 📭 No eligible pages with Drive stock (total={len(all_pids)}). Skipping.")
        return

    needing_post = []
    recent_posts_any = 0
    min_posts_today = 999
    for pid in eligible_pids:
        cursor.execute(
            "SELECT COUNT(*) FROM videos WHERE status='posted' AND page_id=? AND posted_at >= ?",
            (pid, cutoff_today),
        )
        db_t = cursor.fetchone()[0]
        cursor.execute(
            "SELECT COUNT(*) FROM videos WHERE status='posted' AND page_id=? AND posted_at >= ?",
            (pid, cutoff_4h_iso),
        )
        db_r = cursor.fetchone()[0]
        eff_t = max(db_t, meta_today.get(pid, 0))
        eff_r = max(db_r, meta_recent_4h.get(pid, 0))
        if eff_r > 0:
            recent_posts_any += 1
        if eff_t < min_posts_today:
            min_posts_today = eff_t
        if eff_t < DAILY_TARGET and eff_r == 0:
            needing_post.append((pid, eff_t))

    print(
        f"[{name}] Eligible(Stock>0): {len(eligible_pids)}/{len(all_pids)}p | "
        f"Recent(~4h): {recent_posts_any}p | Needing slot: {len(needing_post)}p | MinToday: {min_posts_today}/{DAILY_TARGET}"
    )

    if not needing_post or recent_posts_any > 0:
        print("  ✅ Healthy cadence (recently posted or all stocked pages at 4/4).")
        return

    should_run = False
    if is_usa:
        if current_hour in [3, 4, 5, 6, 12, 13, 14, 15, 17, 18, 19, 20, 22, 23, 0, 1]:
            should_run = True
    else:
        if current_hour in [8, 9, 10, 11, 13, 14, 15, 16, 18, 19, 20, 22, 23, 0, 1]:
            should_run = True

    if should_run:
        print(f"  🚨 MISSED SLOT CONFIRMED (DB+Meta) for {name}: {len(needing_post)} stocked pages below 4/4!")
        dispatches.append((acc_info["workflow"], acc_info["flag"], name))
    else:
        print("  ⏳ Outside target slot window. Normal idle.")


print("\n--- CHECKING USA FLEET ---")
for acc in usa_accounts:
    check_account_status(acc, is_usa=True)

print("\n--- CHECKING UK FLEET ---")
for acc in uk_accounts:
    check_account_status(acc, is_usa=False)

conn.close()

print("\n" + "=" * 80)
if dispatches:
    gh_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    gh_repo = os.environ.get("GITHUB_REPOSITORY") or ""
    print(f"🚨 FOUND {len(dispatches)} CONFIRMED MISSED SLOTS:")
    for wf, flag, acc_name in dispatches:
        if is_workflow_busy(wf, gh_repo, gh_token):
            print(f"  ⏳ Skipping dispatch for {acc_name} ({wf}): workflow already running >=4 concurrent jobs.")
            continue
        print(f"  🚀 Dispatching: {wf} (Account: {acc_name}, Flag: {flag})")
        dispatched = False
        if gh_repo and gh_token:
            try:
                api_url = f"https://api.github.com/repos/{gh_repo}/actions/workflows/{wf}/dispatches"
                headers = {
                    "Authorization": f"Bearer {gh_token}",
                    "Accept": "application/vnd.github.v3+json",
                    "User-Agent": "Slot-Watchdog-Bot",
                }
                body = json.dumps({"ref": "main", "inputs": {"page": flag}}).encode("utf-8")
                req = urllib.request.Request(api_url, data=body, headers=headers, method="POST")
                with urllib.request.urlopen(req) as resp:
                    if resp.status in (200, 204):
                        print("    ✅ Dispatched via GitHub Actions REST API!")
                        dispatched = True
            except Exception as e:
                print(f"    ⚠️ REST API dispatch note: {e}")

        if not dispatched:
            try:
                env = dict(os.environ)
                if gh_token:
                    env["GH_TOKEN"] = gh_token
                res = subprocess.run(
                    ["gh", "workflow", "run", wf, "-f", f"page={flag}"],
                    capture_output=True, text=True, env=env,
                )
                if res.returncode == 0:
                    print("    ✅ Triggered via gh CLI!")
                else:
                    print(f"    ℹ️ gh CLI response: {res.stderr.strip()}")
            except Exception as e:
                print(f"    ⚠️ Could not run gh command: {e}")
else:
    print("🎉 ALL STOCKED ACTIVE ACCOUNTS ARE ON TRACK! ZERO MISSED SLOTS.")
print("=" * 80)
