#!/usr/bin/env python3
"""
Pre-Flight IP Health & Meta Reputation Auditor
Verifies IP geolocation and checks against Meta edge challenges.
Avoids false-positive permanent blacklisting from rate-limited geo APIs
or SMTP-only DNS blacklists (e.g. Spamhaus PBL on shared egress ranges).
"""

import os
import sys
import json
import socket
import argparse
from datetime import datetime, timezone
import requests

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

DIRTY_IPS_FILE = "data/dirty_ips.json"
CLEAN_IPS_FILE = "data/clean_ips.json"


def get_telemetry():
    """Fetches public IP telemetry with multi-provider fallback."""
    providers = [
        ("https://ipinfo.io/json", lambda d: {
            "ip": d.get("ip", ""),
            "city": d.get("city", ""),
            "region": d.get("region", ""),
            "country": (d.get("country") or "").strip().upper(),
            "org": d.get("org", ""),
        }),
        ("https://freeipapi.com/api/json", lambda d: {
            "ip": d.get("ipAddress", ""),
            "city": d.get("cityName", ""),
            "region": d.get("regionName", ""),
            "country": (d.get("countryCode") or d.get("country") or "").strip().upper(),
            "org": d.get("isp") or d.get("asnOrganization") or "Unknown",
        }),
        ("https://ipapi.co/json", lambda d: {
            "ip": d.get("ip", ""),
            "city": d.get("city", ""),
            "region": d.get("region", ""),
            "country": (d.get("country") or "").strip().upper(),
            "org": d.get("org", ""),
        }),
        ("https://ifconfig.co/json", lambda d: {
            "ip": d.get("ip", ""),
            "city": d.get("city", ""),
            "region": d.get("region_name", ""),
            "country": (d.get("country_iso") or "").strip().upper(),
            "org": d.get("asn_org", ""),
        }),
    ]
    partial = {}
    for url, parser in providers:
        try:
            resp = requests.get(url, timeout=6, headers={"User-Agent": "curl/8.0"})
            if resp.status_code == 200:
                parsed = parser(resp.json())
                if parsed.get("ip") and parsed.get("country"):
                    return parsed
                if parsed.get("ip") and not partial:
                    partial = parsed
        except Exception:
            continue
    return partial


def check_meta_reputation():
    """
    Sends handshake pings to Meta endpoints to verify the IP
    is not blocked by Cloudflare/Meta edge or security checkpoints.
    """
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }

    meta_urls = [
        "https://graph.facebook.com",
        "https://m.facebook.com",
    ]

    results = {}
    for url in meta_urls:
        try:
            res = requests.get(url, headers=headers, timeout=8, allow_redirects=True)
            status = res.status_code
            content = res.text.lower()

            if status in [403, 429]:
                results[url] = {"clean": False, "hard_block": True, "status": status, "reason": f"HTTP {status} Blocked"}
            elif "security check" in content or "bot challenge" in content or "unusual traffic" in content:
                results[url] = {"clean": False, "hard_block": True, "status": status, "reason": "Meta Security Checkpoint Triggered"}
            else:
                results[url] = {"clean": True, "hard_block": False, "status": status, "reason": "Clean Response"}
        except requests.exceptions.RequestException as e:
            results[url] = {"clean": False, "hard_block": False, "status": 0, "reason": f"Connection Error: {e}"}

    is_all_clean = all(r["clean"] for r in results.values())
    return is_all_clean, results


def check_dnsbl_reputation(ip):
    """Informational DNSBL check (warnings only — SMTP lists often flag clean shared NAT egress)."""
    try:
        parts = ip.split(".")
        if len(parts) != 4:
            return True, "Skipped (non-IPv4)"
        reversed_ip = ".".join(reversed(parts))
    except Exception:
        return True, "Skipped"

    blacklists = ["zen.spamhaus.org", "bl.spamcop.net"]
    flagged = []
    for bl in blacklists:
        query = f"{reversed_ip}.{bl}"
        try:
            socket.gethostbyname(query)
            flagged.append(bl)
        except socket.gaierror:
            pass
        except Exception:
            pass

    if flagged:
        return False, f"Listed in SMTP DNSBL (info only): {', '.join(flagged)}"
    return True, "Clean (Not listed in Spamhaus/Spamcop)"


def load_json_cache(filepath):
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_json_cache(filepath, data):
    try:
        os.makedirs(os.path.dirname(filepath), exist_ok=True)
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        for root_dir in ("docs", "web"):
            mirror_copy = os.path.join(root_dir, filepath)
            os.makedirs(os.path.dirname(mirror_copy), exist_ok=True)
            with open(mirror_copy, "w", encoding="utf-8") as df:
                json.dump(data, df, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"⚠️ [WARN] Failed to write IP cache to {filepath}: {e}")


def record_dirty_ip(ip, reasons, country, city, org):
    cache = load_json_cache(DIRTY_IPS_FILE)
    if "dirty_ips" not in cache:
        cache["dirty_ips"] = {}
    cache["updated_at"] = datetime.now(timezone.utc).isoformat()
    cache["dirty_ips"][ip] = {
        "flagged_at": datetime.now(timezone.utc).isoformat(),
        "reasons": reasons,
        "country": country,
        "city": city,
        "org": org,
        "hit_count": cache["dirty_ips"].get(ip, {}).get("hit_count", 0) + 1,
    }
    save_json_cache(DIRTY_IPS_FILE, cache)


def record_clean_ip(ip, country, city, org):
    cache = load_json_cache(CLEAN_IPS_FILE)
    if "clean_ips" not in cache:
        cache["clean_ips"] = {}
    cache["updated_at"] = datetime.now(timezone.utc).isoformat()
    cache["clean_ips"][ip] = {
        "last_verified_at": datetime.now(timezone.utc).isoformat(),
        "country": country,
        "city": city,
        "org": org,
        "success_count": cache["clean_ips"].get(ip, {}).get("success_count", 0) + 1,
    }
    save_json_cache(CLEAN_IPS_FILE, cache)


def main():
    parser = argparse.ArgumentParser(description="Pre-Flight IP Health & Reputation Auditor")
    parser.add_argument("--require-country", help="Required 2-letter Country Code (e.g. GB, US)")
    parser.add_argument("--require-city", help="Optional City Name match (case-insensitive)")
    parser.add_argument("--output-json", help="Path to save JSON health report")
    args = parser.parse_args()

    print("==================================================================")
    print("🔍 PRE-FLIGHT IP HEALTH & META REPUTATION AUDITOR")
    print("==================================================================")

    telemetry = get_telemetry()
    ip = telemetry.get("ip", "Unknown")
    city = telemetry.get("city", "Unknown")
    region = telemetry.get("region", "Unknown")
    country = (telemetry.get("country") or "").strip().upper()
    org = telemetry.get("org", "Unknown")

    print(f"📍 Egress IP:        {ip}")
    print(f"📍 Location:         {city}, {region}, {country}")
    print(f"📍 Network/ISP:      {org}")
    print("------------------------------------------------------------------")

    # Fast cache check: ONLY honor genuine Meta edge blocks (HTTP 403/429 or Security Checkpoint)
    dirty_cache = load_json_cache(DIRTY_IPS_FILE).get("dirty_ips", {})
    if ip in dirty_cache:
        bad_info = dirty_cache[ip]
        prior_reasons = bad_info.get("reasons", [])
        is_real_block = any(
            ("403" in r or "429" in r or "checkpoint" in r.lower())
            for r in prior_reasons
        )
        if is_real_block:
            record_dirty_ip(ip, prior_reasons, country, city, org)
            print("🚨 [CACHE HIT] IP has a confirmed Meta edge block!")
            print(f"   • Prior failure reasons: {prior_reasons}")
            sys.exit(1)

    report = {
        "ip": ip,
        "location": f"{city}, {region}, {country}",
        "country": country,
        "org": org,
        "passed": False,
        "reasons": [],
        "warnings": [],
    }
    has_hard_meta_block = False

    # Hard block raw GitHub/Azure runner IPs
    org_lower = (org or "").lower()
    if "as8075" in org_lower or "microsoft" in org_lower:
        err = f"Blocked Datacenter/GitHub Runner IP ({ip} / {org})"
        print(f"❌ [BLOCKED] {err}")
        report["reasons"].append(err)

    # Country verification (do NOT permanently blacklist on transient empty geo lookup)
    if args.require_country:
        req_c = args.require_country.strip().upper()
        if not country:
            err = f"Transient geo lookup failure (empty country) for {ip}"
            print(f"⚠️ [RETRY] {err}")
            report["reasons"].append(err)
        elif country != req_c:
            err = f"Country Mismatch: Detected '{country}', expected '{req_c}'"
            print(f"❌ [FAIL] {err}")
            report["reasons"].append(err)
        else:
            print(f"✅ [PASS] Country Verified: Matches target '{req_c}'")

    # Meta Edge Reputation Handshake (authoritative signal!)
    print("⏳ Probing Meta Edge Endpoints for IP reputation...")
    _, meta_results = check_meta_reputation()
    for u, res in meta_results.items():
        if res["clean"]:
            print(f"✅ [PASS] {u} -> Status {res['status']} ({res['reason']})")
        else:
            err = f"Meta Edge Block on {u}: {res['reason']}"
            print(f"❌ [DIRTY] {err}")
            report["reasons"].append(err)
            if res.get("hard_block"):
                has_hard_meta_block = True

    # DNSBL check is informational ONLY (SMTP blacklists commonly flag clean shared NAT IPs)
    if ip != "Unknown":
        print(f"⏳ Checking DNSBL Reputation (informational) for {ip}...")
        dns_clean, dns_msg = check_dnsbl_reputation(ip)
        if dns_clean:
            print(f"✅ [PASS] Spam Blacklists: {dns_msg}")
        else:
            print(f"⚠️ [WARN] {dns_msg} — NOT blocking because Meta endpoints decide reachability.")
            report["warnings"].append(dns_msg)

    if args.output_json:
        try:
            with open(args.output_json, "w", encoding="utf-8") as fp:
                json.dump(report, fp, indent=2)
        except Exception:
            pass

    if not report["reasons"]:
        report["passed"] = True
        record_clean_ip(ip, country, city, org)
        print("==================================================================")
        print("🎉 STATUS: 100% HEALTHY & CLEAN IP! SAFE TO PROCEED WITH UPLOADS.")
        print("==================================================================")
        sys.exit(0)

    report["passed"] = False
    if has_hard_meta_block and ip != "Unknown":
        record_dirty_ip(ip, [r for r in report["reasons"] if "Meta Edge Block" in r], country, city, org)
        print(f"💾 Recorded confirmed Meta-blocked IP {ip} to {DIRTY_IPS_FILE}")
    else:
        print(f"ℹ️ Not blacklisting {ip} permanently (no confirmed Meta 403/429/checkpoint block).")
    print("==================================================================")
    print("🚨 STATUS: IP FAILED HEALTH AUDIT! AUTO-ROTATION REQUIRED.")
    for r in report["reasons"]:
        print(f"   • {r}")
    print("==================================================================")
    sys.exit(1)


if __name__ == "__main__":
    main()
