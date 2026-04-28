#!/usr/bin/env python3
"""
Meta Ads Performance Analyzer
Fetches campaign, ad set, and ad-level data from the Meta Graph API,
calculates CPL / ROI / ROAS and prints actionable improvement recommendations.

Usage:
    pip install -r requirements.txt
    cp .env.example .env          # then fill in META_ACCESS_TOKEN
    python analyze_ads.py
"""

import os
import sys
import json
from typing import Optional
import requests
from dotenv import load_dotenv
from tabulate import tabulate
from colorama import init, Fore, Style

init(autoreset=True)
load_dotenv()

API_VERSION = "v19.0"
BASE_URL = f"https://graph.facebook.com/{API_VERSION}"

TOKEN = os.getenv("META_ACCESS_TOKEN", "").strip()
ACCOUNT_FILTER = os.getenv("META_AD_ACCOUNT_ID", "").strip()
DATE_PRESET = os.getenv("DATE_PRESET", "last_30d").strip()

# Insight fields to pull for every level
INSIGHT_FIELDS = ",".join([
    "spend",
    "impressions",
    "clicks",
    "ctr",
    "cpc",
    "cpm",
    "reach",
    "frequency",
    "actions",
    "action_values",
    "cost_per_action_type",
    "conversions",
    "conversion_values",
    "purchase_roas",
])


# ---------------------------------------------------------------------------
# API helpers
# ---------------------------------------------------------------------------

def api_get(path: str, params: dict) -> dict:
    params["access_token"] = TOKEN
    resp = requests.get(f"{BASE_URL}{path}", params=params, timeout=30)
    data = resp.json()
    if "error" in data:
        print(Fore.RED + f"API error on {path}: {data['error'].get('message', data['error'])}")
        sys.exit(1)
    return data


def paginate(path: str, params: dict) -> list:
    results = []
    data = api_get(path, params)
    results.extend(data.get("data", []))
    while "paging" in data and "next" in data["paging"]:
        resp = requests.get(data["paging"]["next"], timeout=30)
        data = resp.json()
        results.extend(data.get("data", []))
    return results


# ---------------------------------------------------------------------------
# Fetch data
# ---------------------------------------------------------------------------

def get_ad_accounts() -> list:
    accounts = paginate("/me/adaccounts", {
        "fields": "id,name,currency,account_status,timezone_name",
        "limit": 100,
    })
    if ACCOUNT_FILTER:
        accounts = [a for a in accounts if a["id"] == ACCOUNT_FILTER or a["id"] == f"act_{ACCOUNT_FILTER.lstrip('act_')}"]
    return accounts


def get_insights(object_id: str, level: str = "campaign") -> list:
    return paginate(f"/{object_id}/insights", {
        "level": level,
        "fields": INSIGHT_FIELDS,
        "date_preset": DATE_PRESET,
        "time_increment": "all_days",
        "limit": 500,
    })


def get_campaigns(account_id: str) -> list:
    return paginate(f"/{account_id}/campaigns", {
        "fields": "id,name,status,objective,daily_budget,lifetime_budget",
        "limit": 200,
    })


def get_adsets(account_id: str) -> list:
    return paginate(f"/{account_id}/adsets", {
        "fields": "id,name,campaign_id,status,targeting,optimization_goal,billing_event,bid_amount,daily_budget",
        "limit": 500,
    })


def get_ads(account_id: str) -> list:
    return paginate(f"/{account_id}/ads", {
        "fields": "id,name,adset_id,campaign_id,status,creative",
        "limit": 500,
    })


# ---------------------------------------------------------------------------
# Metric calculations
# ---------------------------------------------------------------------------

def safe_float(val) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


def extract_action(actions: list, action_type: str) -> float:
    for a in (actions or []):
        if a.get("action_type") == action_type:
            return safe_float(a.get("value", 0))
    return 0.0


def extract_action_value(action_values: list, action_type: str) -> float:
    for a in (action_values or []):
        if a.get("action_type") == action_type:
            return safe_float(a.get("value", 0))
    return 0.0


def compute_metrics(row: dict, currency: str = "USD") -> dict:
    spend = safe_float(row.get("spend", 0))
    impressions = safe_float(row.get("impressions", 0))
    clicks = safe_float(row.get("clicks", 0))
    reach = safe_float(row.get("reach", 0))
    frequency = safe_float(row.get("frequency", 0))
    ctr = safe_float(row.get("ctr", 0))
    cpc = safe_float(row.get("cpc", 0))
    cpm = safe_float(row.get("cpm", 0))

    actions = row.get("actions", [])
    action_values = row.get("action_values", [])

    # Leads: lead gen form fills or landing-page leads
    leads = (
        extract_action(actions, "lead")
        or extract_action(actions, "leadgen_grouped")
        or extract_action(actions, "onsite_conversion.lead_grouped")
    )

    # Purchases / conversions
    purchases = (
        extract_action(actions, "purchase")
        or extract_action(actions, "omni_purchase")
        or extract_action(actions, "offsite_conversion.fb_pixel_purchase")
    )

    # Revenue
    revenue = (
        extract_action_value(action_values, "purchase")
        or extract_action_value(action_values, "omni_purchase")
        or extract_action_value(action_values, "offsite_conversion.fb_pixel_purchase")
    )

    # ROAS from API (may be a list)
    purchase_roas_raw = row.get("purchase_roas", [])
    api_roas = 0.0
    if isinstance(purchase_roas_raw, list) and purchase_roas_raw:
        api_roas = safe_float(purchase_roas_raw[0].get("value", 0))
    elif isinstance(purchase_roas_raw, (int, float, str)):
        api_roas = safe_float(purchase_roas_raw)

    cpl = spend / leads if leads > 0 else None
    cpp = spend / purchases if purchases > 0 else None  # cost per purchase
    roas = revenue / spend if spend > 0 else api_roas
    roi_pct = ((revenue - spend) / spend * 100) if spend > 0 and revenue > 0 else None
    conv_rate = (purchases / clicks * 100) if clicks > 0 and purchases > 0 else None
    lead_rate = (leads / clicks * 100) if clicks > 0 and leads > 0 else None

    return {
        "spend": spend,
        "impressions": impressions,
        "clicks": clicks,
        "reach": reach,
        "frequency": frequency,
        "ctr": ctr,
        "cpc": cpc,
        "cpm": cpm,
        "leads": leads,
        "purchases": purchases,
        "revenue": revenue,
        "cpl": cpl,
        "cpp": cpp,
        "roas": roas,
        "roi_pct": roi_pct,
        "conv_rate": conv_rate,
        "lead_rate": lead_rate,
        "currency": currency,
    }


# ---------------------------------------------------------------------------
# Diagnosis & recommendations
# ---------------------------------------------------------------------------

def diagnose(m: dict, name: str) -> list[str]:
    recs = []
    spend = m["spend"]
    ctr = m["ctr"]
    cpc = m["cpc"]
    cpm = m["cpm"]
    frequency = m["frequency"]
    roas = m["roas"]
    roi_pct = m["roi_pct"]
    cpl = m["cpl"]
    cpp = m["cpp"]
    conv_rate = m["conv_rate"]
    lead_rate = m["lead_rate"]
    clicks = m["clicks"]
    leads = m["leads"]
    purchases = m["purchases"]
    revenue = m["revenue"]

    if spend == 0:
        recs.append("No spend recorded — ad may be paused or in review.")
        return recs

    # --- CTR ---
    if ctr < 1.0:
        recs.append(
            f"CTR is low ({ctr:.2f}% < 1%). Test new creative angles, stronger hooks in the "
            "first 3 seconds of video, or clearer value propositions in static images."
        )
    elif ctr > 5.0:
        recs.append(f"CTR is excellent ({ctr:.2f}%). Scale budget or duplicate to similar audiences.")

    # --- Frequency ---
    if frequency > 3.5:
        recs.append(
            f"Frequency is high ({frequency:.1f}). Audience is fatigued — refresh creative, "
            "expand audience, or add exclusions for recent visitors/purchasers."
        )

    # --- CPM ---
    if cpm > 30:
        recs.append(
            f"CPM is high (${cpm:.2f}). Consider broader audiences, lower competition placements "
            "(Audience Network, Reels), or shifting budget to off-peak hours."
        )

    # --- CPC ---
    if cpc > 5:
        recs.append(
            f"CPC is high (${cpc:.2f}). Improve ad relevance score by tightening audience "
            "targeting or A/B testing headlines and CTAs."
        )

    # --- ROAS / ROI ---
    if roas > 0:
        if roas < 1.5:
            recs.append(
                f"ROAS is below break-even ({roas:.2f}x). Pause or significantly reduce budget. "
                "Investigate landing page conversion rate and offer competitiveness."
            )
        elif roas < 3.0:
            recs.append(
                f"ROAS is marginal ({roas:.2f}x). Optimize landing page, add upsells/order bumps, "
                "or improve post-click experience to push above 3x."
            )
        elif roas >= 4.0:
            recs.append(f"ROAS is strong ({roas:.2f}x). Increase budget by 20-30% and test lookalike audiences.")

    if roi_pct is not None:
        if roi_pct < 0:
            recs.append(f"ROI is negative ({roi_pct:.1f}%). This campaign is losing money — pause immediately.")
        elif roi_pct < 20:
            recs.append(f"ROI is slim ({roi_pct:.1f}%). Reduce CPL/CPP or raise average order value.")

    # --- CPL ---
    if cpl is not None:
        if cpl > 50:
            recs.append(
                f"CPL is high (${cpl:.2f}). Simplify your lead form (fewer fields), "
                "use native lead gen forms instead of external landing pages, "
                "or narrow audience to higher-intent segments."
            )
        elif cpl < 10:
            recs.append(f"CPL is excellent (${cpl:.2f}). Scale this campaign — increase budget 20% every 2 days.")
    elif leads == 0 and clicks > 50:
        recs.append(
            "Zero leads despite significant clicks. Check landing page load speed (<3s), "
            "form visibility above the fold, and mobile responsiveness."
        )

    # --- CPP / Purchases ---
    if cpp is not None and cpp > 0:
        if cpp > 100:
            recs.append(
                f"Cost per purchase is high (${cpp:.2f}). A/B test checkout flow, "
                "add social proof near CTA, and retarget add-to-cart abandoners."
            )

    # --- Conversion rate ---
    if conv_rate is not None and conv_rate < 1.0:
        recs.append(
            f"Post-click conversion rate is low ({conv_rate:.2f}%). "
            "The ad attracts clicks but the landing page doesn't convert. "
            "Test headline/offer alignment between ad and page, reduce friction."
        )
    if lead_rate is not None and lead_rate < 2.0:
        recs.append(
            f"Lead conversion rate is low ({lead_rate:.2f}%). "
            "Offer a stronger lead magnet, reduce form fields, or add trust signals."
        )

    if not recs:
        recs.append("Performance looks solid. Monitor frequency and test new audiences for scale.")

    return recs


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------

def fmt_currency(val: Optional[float], currency: str = "USD") -> str:
    if val is None:
        return "—"
    symbol = "$" if currency == "USD" else currency + " "
    return f"{symbol}{val:,.2f}"


def fmt_pct(val: Optional[float]) -> str:
    if val is None:
        return "—"
    return f"{val:.2f}%"


def fmt_x(val: float) -> str:
    if val == 0:
        return "—"
    return f"{val:.2f}x"


def color_roas(roas: float) -> str:
    if roas == 0:
        return "—"
    s = f"{roas:.2f}x"
    if roas >= 4:
        return Fore.GREEN + s
    elif roas >= 2:
        return Fore.YELLOW + s
    else:
        return Fore.RED + s


def color_cpl(cpl: Optional[float], currency: str) -> str:
    if cpl is None:
        return "—"
    s = fmt_currency(cpl, currency)
    if cpl <= 15:
        return Fore.GREEN + s
    elif cpl <= 40:
        return Fore.YELLOW + s
    else:
        return Fore.RED + s


def color_roi(roi: Optional[float]) -> str:
    if roi is None:
        return "—"
    s = f"{roi:.1f}%"
    if roi >= 50:
        return Fore.GREEN + s
    elif roi >= 0:
        return Fore.YELLOW + s
    else:
        return Fore.RED + s


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    if not TOKEN:
        print(Fore.RED + "ERROR: META_ACCESS_TOKEN is not set.")
        print("Copy .env.example to .env and fill in your token.")
        sys.exit(1)

    print(Fore.CYAN + Style.BRIGHT + f"\n{'='*60}")
    print(Fore.CYAN + Style.BRIGHT + "  META ADS PERFORMANCE ANALYZER")
    print(Fore.CYAN + Style.BRIGHT + f"  Date range: {DATE_PRESET}")
    print(Fore.CYAN + Style.BRIGHT + f"{'='*60}\n")

    # 1. Ad accounts
    print("Fetching ad accounts...")
    accounts = get_ad_accounts()
    if not accounts:
        print(Fore.RED + "No ad accounts found (or token lacks ads_read permission).")
        sys.exit(1)

    print(f"Found {len(accounts)} account(s).\n")

    all_campaign_rows = []

    for account in accounts:
        account_id = account["id"]
        account_name = account.get("name", account_id)
        currency = account.get("currency", "USD")
        status_code = account.get("account_status", 0)
        status_label = {1: "ACTIVE", 2: "DISABLED", 3: "UNSETTLED", 7: "PENDING_RISK_REVIEW",
                        9: "IN_GRACE_PERIOD", 100: "PENDING_CLOSURE", 101: "CLOSED",
                        201: "ANY_ACTIVE", 202: "ANY_CLOSED"}.get(status_code, str(status_code))

        print(Fore.WHITE + Style.BRIGHT + f"Account: {account_name}  ({account_id})  Status: {status_label}  Currency: {currency}")
        print("-" * 60)

        # 2. Campaign-level insights
        print("  Fetching campaign insights...")
        campaign_insights = get_insights(account_id, level="campaign")

        if not campaign_insights:
            print(Fore.YELLOW + "  No campaign data for this date range.\n")
            continue

        # 3. Ad-set level insights (for deeper breakdown)
        print("  Fetching ad set insights...")
        adset_insights = get_insights(account_id, level="adset")

        # 4. Ad-level insights
        print("  Fetching ad-level insights...")
        ad_insights = get_insights(account_id, level="ad")

        print()

        # ---- Campaign summary table ----
        print(Fore.WHITE + Style.BRIGHT + "  CAMPAIGN SUMMARY")
        camp_table = []
        for row in campaign_insights:
            m = compute_metrics(row, currency)
            camp_table.append([
                row.get("campaign_name", row.get("campaign_id", "?")),
                fmt_currency(m["spend"], currency),
                fmt_pct(m["ctr"]),
                fmt_currency(m["cpc"], currency),
                fmt_currency(m["cpm"], currency),
                f"{m['frequency']:.1f}",
                f"{int(m['leads'])}",
                color_cpl(m["cpl"], currency),
                f"{int(m['purchases'])}",
                fmt_currency(m["revenue"], currency),
                color_roas(m["roas"]),
                color_roi(m["roi_pct"]),
            ])
            all_campaign_rows.append((account_name, row.get("campaign_name", "?"), m, currency))

        print(tabulate(
            camp_table,
            headers=["Campaign", "Spend", "CTR", "CPC", "CPM", "Freq",
                     "Leads", "CPL", "Purchases", "Revenue", "ROAS", "ROI"],
            tablefmt="rounded_outline",
            stralign="right",
        ))

        # ---- Ad-set breakdown ----
        if adset_insights:
            print()
            print(Fore.WHITE + Style.BRIGHT + "  AD SET BREAKDOWN")
            as_table = []
            for row in adset_insights:
                m = compute_metrics(row, currency)
                as_table.append([
                    row.get("adset_name", row.get("adset_id", "?"))[:40],
                    row.get("campaign_name", "")[:30],
                    fmt_currency(m["spend"], currency),
                    fmt_pct(m["ctr"]),
                    f"{m['frequency']:.1f}",
                    color_cpl(m["cpl"], currency),
                    color_roas(m["roas"]),
                ])
            print(tabulate(
                as_table,
                headers=["Ad Set", "Campaign", "Spend", "CTR", "Freq", "CPL", "ROAS"],
                tablefmt="rounded_outline",
                stralign="right",
            ))

        # ---- Ad-level breakdown ----
        if ad_insights:
            print()
            print(Fore.WHITE + Style.BRIGHT + "  AD-LEVEL BREAKDOWN")
            ad_table = []
            for row in sorted(ad_insights, key=lambda r: safe_float(r.get("spend", 0)), reverse=True)[:20]:
                m = compute_metrics(row, currency)
                ad_table.append([
                    row.get("ad_name", row.get("ad_id", "?"))[:45],
                    fmt_currency(m["spend"], currency),
                    fmt_pct(m["ctr"]),
                    fmt_currency(m["cpc"], currency),
                    color_cpl(m["cpl"], currency),
                    color_roas(m["roas"]),
                    color_roi(m["roi_pct"]),
                ])
            print(tabulate(
                ad_table,
                headers=["Ad", "Spend", "CTR", "CPC", "CPL", "ROAS", "ROI"],
                tablefmt="rounded_outline",
                stralign="right",
            ))

        print()

    # ---- Recommendations ----
    print(Fore.CYAN + Style.BRIGHT + f"\n{'='*60}")
    print(Fore.CYAN + Style.BRIGHT + "  RECOMMENDATIONS BY CAMPAIGN")
    print(Fore.CYAN + Style.BRIGHT + f"{'='*60}\n")

    for (acct_name, camp_name, m, currency) in all_campaign_rows:
        recs = diagnose(m, camp_name)
        print(Fore.WHITE + Style.BRIGHT + f"[{acct_name}]  {camp_name}")
        print(f"  Spend: {fmt_currency(m['spend'], currency)}  |  "
              f"ROAS: {fmt_x(m['roas'])}  |  "
              f"ROI: {fmt_pct(m['roi_pct'])}  |  "
              f"CPL: {fmt_currency(m['cpl'], currency)}  |  "
              f"CTR: {fmt_pct(m['ctr'])}  |  "
              f"Freq: {m['frequency']:.1f}")
        for i, rec in enumerate(recs, 1):
            print(Fore.YELLOW + f"  {i}. {rec}")
        print()

    # ---- Overall priority action list ----
    print(Fore.CYAN + Style.BRIGHT + f"{'='*60}")
    print(Fore.CYAN + Style.BRIGHT + "  TOP PRIORITY ACTIONS")
    print(Fore.CYAN + Style.BRIGHT + f"{'='*60}\n")

    # Sort: losing money first, then by ROAS ascending
    losers = [(n, m, c) for (_, n, m, c) in all_campaign_rows if m["roi_pct"] is not None and m["roi_pct"] < 0]
    poor_roas = [(n, m, c) for (_, n, m, c) in all_campaign_rows if 0 < m["roas"] < 1.5]
    winners = [(n, m, c) for (_, n, m, c) in all_campaign_rows if m["roas"] >= 4.0]

    priority = 1
    if losers:
        print(Fore.RED + Style.BRIGHT + "  PAUSE IMMEDIATELY (negative ROI):")
        for (n, m, c) in losers:
            print(Fore.RED + f"  {priority}. {n}  —  ROI: {fmt_pct(m['roi_pct'])}  |  Spend: {fmt_currency(m['spend'], c)}")
            priority += 1
        print()

    if poor_roas:
        print(Fore.YELLOW + Style.BRIGHT + "  OPTIMIZE OR CUT (ROAS < 1.5x):")
        for (n, m, c) in poor_roas:
            print(Fore.YELLOW + f"  {priority}. {n}  —  ROAS: {fmt_x(m['roas'])}  |  Spend: {fmt_currency(m['spend'], c)}")
            priority += 1
        print()

    if winners:
        print(Fore.GREEN + Style.BRIGHT + "  SCALE BUDGET (ROAS >= 4x):")
        for (n, m, c) in winners:
            print(Fore.GREEN + f"  {priority}. {n}  —  ROAS: {fmt_x(m['roas'])}  |  Revenue: {fmt_currency(m['revenue'], c)}")
            priority += 1
        print()

    if not losers and not poor_roas and not winners:
        print("  All campaigns are in the moderate range. Focus on creative testing to push ROAS above 4x.")

    print(Fore.CYAN + "\nDone.\n")


if __name__ == "__main__":
    main()
