#!/usr/bin/env python3
"""
mist_label_audit.py
--------------------
Finds all labels in a Mist org and exports a CSV showing:
  - Label name & type
  - Where it is used (WxRules, NAC rules - matching/apply_tags, WLANs, PSKs)
  - Whether it is currently in use (True/False)
 
Usage:
    export MIST_API_TOKEN="your_token_here"
    python3 mist_label_audit.py --org-id <uuid>
 
    # Or pass token directly:
    python3 mist_label_audit.py --org-id <uuid> --token <token>
 
    # Export to a specific file:
    python3 mist_label_audit.py --org-id <uuid> --output my_labels.csv
 
Requirements:
    pip install requests
"""
 
import argparse
import csv
import json
import os
import sys
from collections import defaultdict
from typing import Any
 
import requests
 
BASE_URL = "https://api.mist.com/api/v1"
 
 
# ---------------------------------------------------------------------------
# API helpers
# ---------------------------------------------------------------------------
 
def get_headers(token: str) -> dict:
    return {"Authorization": f"Token {token}", "Content-Type": "application/json"}
 
 
def api_get(token: str, path: str, params: dict | None = None) -> Any:
    """GET with basic error handling."""
    url = f"{BASE_URL}{path}"
    resp = requests.get(url, headers=get_headers(token), params=params, timeout=30)
    if resp.status_code == 404:
        return []
    resp.raise_for_status()
    data = resp.json()
    # Some endpoints return a list, others wrap in {"results": [...]}
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and "results" in data:
        return data["results"]
    return data
 
 
def paginate(token: str, path: str, page_size: int = 200) -> list:
    """Collect all pages from a paginated endpoint."""
    results = []
    page = 1
    while True:
        data = api_get(token, path, params={"limit": page_size, "page": page})
        if not data:
            break
        if isinstance(data, dict):
            # Shouldn't happen after api_get normalisation, but guard anyway
            break
        results.extend(data)
        if len(data) < page_size:
            break
        page += 1
    return results
 
 
def get_sites(token: str, org_id: str) -> list:
    return paginate(token, f"/orgs/{org_id}/sites")
 
 
# ---------------------------------------------------------------------------
# Label fetchers
# ---------------------------------------------------------------------------
 
def fetch_wxtags(token: str, org_id: str) -> list:
    """Org-level WxTags."""
    tags = paginate(token, f"/orgs/{org_id}/wxtags")
    for t in tags:
        t["_label_type"] = "WxTag"
        t["_scope"] = "org"
    return tags
 
 
def fetch_nactags(token: str, org_id: str) -> list:
    """Org-level NAC Tags."""
    tags = paginate(token, f"/orgs/{org_id}/nactags")
    for t in tags:
        t["_label_type"] = "NACTag"
        t["_scope"] = "org"
    return tags
 
 
def fetch_site_wxtags(token: str, site_id: str, site_name: str) -> list:
    """Site-level WxTags (overrides / additions)."""
    tags = paginate(token, f"/sites/{site_id}/wxtags")
    for t in tags:
        t["_label_type"] = "WxTag"
        t["_scope"] = f"site:{site_name}"
    return tags
 
 
# ---------------------------------------------------------------------------
# Usage fetchers - WxRules
# ---------------------------------------------------------------------------
 
def fetch_wxrules(token: str, org_id: str, sites: list) -> list:
    """Collect all WxRules (org + per-site)."""
    rules = []
    org_rules = paginate(token, f"/orgs/{org_id}/wxrules")
    for r in org_rules:
        r["_scope"] = "org"
    rules.extend(org_rules)
 
    for site in sites:
        site_rules = paginate(token, f"/sites/{site['id']}/wxrules")
        for r in site_rules:
            r["_scope"] = f"site:{site['name']}"
        rules.extend(site_rules)
    return rules
 
 
# ---------------------------------------------------------------------------
# Usage fetchers - NAC Rules
# ---------------------------------------------------------------------------
 
def fetch_nacrules_detail(token: str, org_id: str) -> list:
    """
    NAC rules list endpoint is shallow - fetch each rule individually
    to get matching.nactags and apply_tags.
    """
    summary = paginate(token, f"/orgs/{org_id}/nacrules")
    detailed = []
    for rule in summary:
        try:
            detail = api_get(token, f"/orgs/{org_id}/nacrules/{rule['id']}")
            if isinstance(detail, dict):
                detailed.append(detail)
        except Exception as e:
            print(f"  [warn] Could not fetch NAC rule {rule['id']}: {e}", file=sys.stderr)
    return detailed
 
 
# ---------------------------------------------------------------------------
# Usage fetchers - WLANs
# ---------------------------------------------------------------------------
 
def fetch_wlans(token: str, org_id: str, sites: list) -> list:
    """Org-level and per-site WLANs."""
    wlans = []
    org_wlans = paginate(token, f"/orgs/{org_id}/wlans")
    for w in org_wlans:
        w["_scope"] = "org"
    wlans.extend(org_wlans)
 
    for site in sites:
        site_wlans = paginate(token, f"/sites/{site['id']}/wlans")
        for w in site_wlans:
            w["_scope"] = f"site:{site['name']}"
        wlans.extend(site_wlans)
    return wlans
 
 
# ---------------------------------------------------------------------------
# Usage fetchers - PSKs
# ---------------------------------------------------------------------------
 
def fetch_psks(token: str, org_id: str, sites: list) -> list:
    psks = []
    org_psks = paginate(token, f"/orgs/{org_id}/psks")
    for p in org_psks:
        p["_scope"] = "org"
    psks.extend(org_psks)
 
    for site in sites:
        site_psks = paginate(token, f"/sites/{site['id']}/psks")
        for p in site_psks:
            p["_scope"] = f"site:{site['name']}"
        psks.extend(site_psks)
    return psks
 
 
# ---------------------------------------------------------------------------
# Build usage index
# ---------------------------------------------------------------------------
 
def build_usage_index(
    wxrules: list,
    nacrules: list,
    wlans: list,
    psks: list,
) -> dict[str, list[str]]:
    """
    Returns a dict: tag_id -> [list of human-readable usage descriptions].
    Works for both WxTag IDs and NACTag IDs.
    """
    usage: dict[str, list[str]] = defaultdict(list)
 
    # --- WxRules ---
    # WxRule references tags in: src_wxtags, dst_wxtags, action.apply_tags
    for rule in wxrules:
        rule_label = f"WxRule '{rule.get('name', rule.get('id', '?'))}' ({rule.get('_scope', '')})"
        for field in ("src_wxtags", "dst_wxtags"):
            for tag_id in rule.get(field) or []:
                usage[tag_id].append(f"{rule_label} [{field}]")
        action = rule.get("action", {})
        for tag_id in action.get("apply_tags") or []:
            usage[tag_id].append(f"{rule_label} [action.apply_tags]")
 
    # --- NAC Rules ---
    # matching.nactags = condition tags (by ID or by value string like "cert")
    # apply_tags = action/result tags (by ID)
    for rule in nacrules:
        rule_label = f"NACRule '{rule.get('name') or rule.get('id', '?')}' (order={rule.get('order', '?')})"
        matching = rule.get("matching") or {}
        for tag_id in matching.get("nactags") or []:
            usage[tag_id].append(f"{rule_label} [matching.nactags]")
        for tag_id in rule.get("apply_tags") or []:
            usage[tag_id].append(f"{rule_label} [apply_tags]")
 
    # --- WLANs (WxTag references in wlan.wxtag_id or wxtags list) ---
    for wlan in wlans:
        wlan_label = f"WLAN '{wlan.get('ssid', wlan.get('id', '?'))}' ({wlan.get('_scope', '')})"
        for field in ("wxtag_id", "wxtags"):
            val = wlan.get(field)
            if val:
                ids = val if isinstance(val, list) else [val]
                for tag_id in ids:
                    usage[tag_id].append(f"{wlan_label} [{field}]")
 
    # --- PSKs (can carry wxtag_id for policy) ---
    for psk in psks:
        psk_label = f"PSK '{psk.get('name', psk.get('id', '?'))}' ({psk.get('_scope', '')})"
        tag_id = psk.get("wxtag_id")
        if tag_id:
            usage[tag_id].append(f"{psk_label} [wxtag_id]")
 
    return dict(usage)
 
 
# ---------------------------------------------------------------------------
# Main audit
# ---------------------------------------------------------------------------
 
def run_audit(token: str, org_id: str, output_path: str):
    print(f"[+] Auditing org: {org_id}")
 
    # Discover sites
    print("[+] Fetching sites...")
    sites = get_sites(token, org_id)
    print(f"    {len(sites)} site(s) found")
 
    # Fetch all labels
    print("[+] Fetching WxTags (org)...")
    wxtags = fetch_wxtags(token, org_id)
    print(f"    {len(wxtags)} org WxTag(s)")
 
    print("[+] Fetching site-level WxTags...")
    site_wxtags = []
    for site in sites:
        stags = fetch_site_wxtags(token, site["id"], site["name"])
        site_wxtags.extend(stags)
    print(f"    {len(site_wxtags)} site WxTag(s)")
 
    print("[+] Fetching NAC Tags...")
    nactags = fetch_nactags(token, org_id)
    print(f"    {len(nactags)} NAC Tag(s)")
 
    all_labels = wxtags + site_wxtags + nactags
 
    # Fetch usage sources
    print("[+] Fetching WxRules...")
    wxrules = fetch_wxrules(token, org_id, sites)
    print(f"    {len(wxrules)} WxRule(s)")
 
    print("[+] Fetching NAC Rules (detailed)...")
    nacrules = fetch_nacrules_detail(token, org_id)
    print(f"    {len(nacrules)} NAC Rule(s)")
 
    print("[+] Fetching WLANs...")
    wlans = fetch_wlans(token, org_id, sites)
    print(f"    {len(wlans)} WLAN(s)")
 
    print("[+] Fetching PSKs...")
    psks = fetch_psks(token, org_id, sites)
    print(f"    {len(psks)} PSK(s)")
 
    # Build usage index
    print("[+] Building usage index...")
    usage_index = build_usage_index(wxrules, nacrules, wlans, psks)
 
    # Write CSV
    print(f"[+] Writing CSV to: {output_path}")
    rows = []
    for label in all_labels:
        label_id   = label.get("id", "")
        label_name = label.get("name", "")
        label_type = label.get("_label_type", "Unknown")
        scope      = label.get("_scope", "org")
 
        # Type-specific metadata
        match_field = label.get("match", "")       # WxTag: what it matches on
        match_op    = label.get("op", "")           # WxTag: in/not_in
        tag_type    = label.get("type", "")         # NACTag: vlan/match/radius_group
        tag_values  = label.get("values", [])       # NACTag: list of values
        match_value = label.get("match", "")        # NACTag match field
 
        # Usage
        usages = usage_index.get(label_id, [])
        in_use = len(usages) > 0
 
        if usages:
            for usage_desc in usages:
                rows.append({
                    "label_id":     label_id,
                    "label_name":   label_name,
                    "label_type":   label_type,
                    "scope":        scope,
                    "tag_subtype":  tag_type or match_field,
                    "match_field":  match_field or match_value,
                    "match_op":     match_op,
                    "tag_values":   "; ".join(str(v) for v in tag_values) if tag_values else "",
                    "in_use":       "Yes",
                    "used_in":      usage_desc,
                })
        else:
            rows.append({
                "label_id":     label_id,
                "label_name":   label_name,
                "label_type":   label_type,
                "scope":        scope,
                "tag_subtype":  tag_type or match_field,
                "match_field":  match_field or match_value,
                "match_op":     match_op,
                "tag_values":   "; ".join(str(v) for v in tag_values) if tag_values else "",
                "in_use":       "No",
                "used_in":      "",
            })
 
    fieldnames = [
        "label_name", "label_type", "scope", "tag_subtype",
        "match_field", "match_op", "tag_values",
        "in_use", "used_in", "label_id",
    ]
 
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
 
    total_labels = len(all_labels)
    used_labels  = len({r["label_id"] for r in rows if r["in_use"] == "Yes"})
    unused       = total_labels - used_labels
 
    print(f"\n{'='*50}")
    print(f"  Total labels found : {total_labels}")
    print(f"  In use             : {used_labels}")
    print(f"  Unused             : {unused}")
    print(f"  CSV rows written   : {len(rows)}")
    print(f"  Output             : {output_path}")
    print(f"{'='*50}\n")
 
 
# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
 
def main():
    parser = argparse.ArgumentParser(
        description="Audit all labels in a Mist org and export to CSV."
    )
    parser.add_argument(
        "--org-id", required=True,
        help="Mist org UUID (e.g. ac037b3d-0b29-451c-ae39-6ce09eacccec)"
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("MIST_API_TOKEN"),
        help="Mist API token. Falls back to MIST_API_TOKEN env var."
    )
    parser.add_argument(
        "--output", default="mist_label_audit.csv",
        help="Output CSV filename (default: mist_label_audit.csv)"
    )
    args = parser.parse_args()
 
    if not args.token:
        sys.exit("ERROR: Provide --token or set MIST_API_TOKEN environment variable.")
 
    run_audit(args.token, args.org_id, args.output)
 
 
if __name__ == "__main__":
    main()