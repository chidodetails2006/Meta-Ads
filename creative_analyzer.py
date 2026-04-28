#!/usr/bin/env python3
"""
Meta Ads Creative Internal Analyzer
Fetches campaign → ad-set → ad-level data (including creative details) from the
Meta Graph API, applies internal rule-based scoring across quantitative metrics
and qualitative creative signals, and writes a structured CSV report intended
for the Head of Creative.

Usage:
    pip install -r requirements.txt
    cp .env.example .env          # then fill META_ACCESS_TOKEN
    python creative_analyzer.py [--output report.csv] [--date-preset last_30d]
"""

import os
import sys
import csv
import json
import argparse
import datetime
from typing import Optional

import requests
from dotenv import load_dotenv
from colorama import init, Fore, Style

init(autoreset=True)
load_dotenv()

API_VERSION = "v19.0"
BASE_URL = f"https://graph.facebook.com/{API_VERSION}"

TOKEN = os.getenv("META_ACCESS_TOKEN", "").strip()
ACCOUNT_FILTER = os.getenv("META_AD_ACCOUNT_ID", "").strip()

# ─── Benchmark thresholds (industry defaults – override via env) ──────────────
CTR_EXCELLENT   = float(os.getenv("BENCH_CTR_EXCELLENT",   "3.0"))   # %
CTR_GOOD        = float(os.getenv("BENCH_CTR_GOOD",        "1.5"))
CTR_POOR        = float(os.getenv("BENCH_CTR_POOR",        "0.8"))
FREQ_HIGH       = float(os.getenv("BENCH_FREQ_HIGH",       "3.5"))
FREQ_MODERATE   = float(os.getenv("BENCH_FREQ_MODERATE",   "2.0"))
CPM_HIGH        = float(os.getenv("BENCH_CPM_HIGH",        "30.0"))
CPC_HIGH        = float(os.getenv("BENCH_CPC_HIGH",        "5.0"))
ROAS_WINNER     = float(os.getenv("BENCH_ROAS_WINNER",     "4.0"))
ROAS_SCALING    = float(os.getenv("BENCH_ROAS_SCALING",    "2.5"))
ROAS_MARGINAL   = float(os.getenv("BENCH_ROAS_MARGINAL",   "1.5"))
CPL_EXCELLENT   = float(os.getenv("BENCH_CPL_EXCELLENT",   "10.0"))
CPL_HIGH        = float(os.getenv("BENCH_CPL_HIGH",        "50.0"))
CONV_RATE_POOR  = float(os.getenv("BENCH_CONV_RATE_POOR",  "1.0"))   # %

# Minimum spend before we attempt scoring (avoids noise from $1 test ads)
MIN_SPEND_FOR_SCORE = float(os.getenv("MIN_SPEND_FOR_SCORE", "20.0"))

# ─── Fields ───────────────────────────────────────────────────────────────────
INSIGHT_FIELDS = ",".join([
    "spend", "impressions", "clicks", "ctr", "cpc", "cpm",
    "reach", "frequency",
    "actions", "action_values", "cost_per_action_type",
    "conversions", "conversion_values", "purchase_roas",
])

CREATIVE_FIELDS = "id,name,title,body,call_to_action_type,object_type,video_id,image_url,thumbnail_url"

# ─── API helpers ──────────────────────────────────────────────────────────────

def api_get(path: str, params: dict) -> dict:
    params = {**params, "access_token": TOKEN}
    try:
        resp = requests.get(f"{BASE_URL}{path}", params=params, timeout=30)
        data = resp.json()
    except requests.RequestException as exc:
        _die(f"Network error calling {path}: {exc}")
    if "error" in data:
        _die(f"API error on {path}: {data['error'].get('message', data['error'])}")
    return data


def paginate(path: str, params: dict) -> list:
    results = []
    data = api_get(path, params)
    results.extend(data.get("data", []))
    while "paging" in data and "next" in data["paging"]:
        try:
            resp = requests.get(data["paging"]["next"], timeout=30)
            data = resp.json()
        except requests.RequestException as exc:
            _warn(f"Pagination error: {exc}. Returning partial results.")
            break
        results.extend(data.get("data", []))
    return results


def _die(msg: str):
    print(Fore.RED + f"ERROR: {msg}")
    sys.exit(1)


def _warn(msg: str):
    print(Fore.YELLOW + f"WARN:  {msg}")


def _info(msg: str):
    print(Fore.CYAN + f"  {msg}")

# ─── Fetch helpers ────────────────────────────────────────────────────────────

def get_ad_accounts() -> list:
    accounts = paginate("/me/adaccounts", {
        "fields": "id,name,currency,account_status,timezone_name",
        "limit": 100,
    })
    if ACCOUNT_FILTER:
        needle = ACCOUNT_FILTER.lstrip("act_")
        accounts = [a for a in accounts if a["id"].lstrip("act_") == needle]
    return accounts


def get_campaigns(account_id: str) -> list:
    return paginate(f"/{account_id}/campaigns", {
        "fields": "id,name,status,objective,daily_budget,lifetime_budget",
        "limit": 200,
    })


def get_adsets(account_id: str) -> list:
    return paginate(f"/{account_id}/adsets", {
        "fields": "id,name,campaign_id,status,optimization_goal",
        "limit": 500,
    })


def get_ads_with_creatives(account_id: str) -> list:
    ads = paginate(f"/{account_id}/ads", {
        "fields": f"id,name,adset_id,campaign_id,status,creative{{{CREATIVE_FIELDS}}}",
        "limit": 500,
    })
    return ads


def get_insights(object_id: str, level: str, date_preset: str) -> list:
    return paginate(f"/{object_id}/insights", {
        "level": level,
        "fields": INSIGHT_FIELDS,
        "date_preset": date_preset,
        "time_increment": "all_days",
        "limit": 500,
    })

# ─── Metric computation ───────────────────────────────────────────────────────

def _f(val) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


def _action(actions: list, *keys) -> float:
    for key in keys:
        for a in (actions or []):
            if a.get("action_type") == key:
                v = _f(a.get("value", 0))
                if v:
                    return v
    return 0.0


def compute_metrics(row: dict, currency: str = "USD") -> dict:
    spend       = _f(row.get("spend", 0))
    impressions = _f(row.get("impressions", 0))
    clicks      = _f(row.get("clicks", 0))
    reach       = _f(row.get("reach", 0))
    frequency   = _f(row.get("frequency", 0))
    ctr         = _f(row.get("ctr", 0))
    cpc         = _f(row.get("cpc", 0))
    cpm         = _f(row.get("cpm", 0))

    actions      = row.get("actions", [])
    action_vals  = row.get("action_values", [])

    leads     = _action(actions, "lead", "leadgen_grouped", "onsite_conversion.lead_grouped")
    purchases = _action(actions, "purchase", "omni_purchase", "offsite_conversion.fb_pixel_purchase")
    revenue   = _action(action_vals, "purchase", "omni_purchase", "offsite_conversion.fb_pixel_purchase")

    roas_raw = row.get("purchase_roas", [])
    api_roas = 0.0
    if isinstance(roas_raw, list) and roas_raw:
        api_roas = _f(roas_raw[0].get("value", 0))
    elif isinstance(roas_raw, (int, float, str)):
        api_roas = _f(roas_raw)

    cpl       = spend / leads     if leads > 0       else None
    cpp       = spend / purchases if purchases > 0   else None
    roas      = revenue / spend   if spend > 0       else api_roas
    roi_pct   = ((revenue - spend) / spend * 100)    if spend > 0 and revenue > 0 else None
    conv_rate = (purchases / clicks * 100)           if clicks > 0 and purchases > 0 else None
    lead_rate = (leads / clicks * 100)               if clicks > 0 and leads > 0 else None

    return {
        "spend": spend, "impressions": impressions, "clicks": clicks,
        "reach": reach, "frequency": frequency, "ctr": ctr, "cpc": cpc, "cpm": cpm,
        "leads": leads, "purchases": purchases, "revenue": revenue,
        "cpl": cpl, "cpp": cpp, "roas": roas, "roi_pct": roi_pct,
        "conv_rate": conv_rate, "lead_rate": lead_rate, "currency": currency,
    }

# ─── Creative signal extraction ───────────────────────────────────────────────

_HOOK_QUESTION_WORDS = {
    "are you", "do you", "did you", "have you", "can you", "is your",
    "what if", "why is", "why are", "how to", "how do", "?",
}
_HOOK_POWER_WORDS = {
    "secret", "free", "guarantee", "proven", "instantly", "limited",
    "exclusive", "urgent", "warning", "stop", "never", "always", "discover",
    "save", "boost", "double", "triple", "zero", "hack", "trick", "mistake",
}
_SOCIAL_PROOF_WORDS = {
    "testimonial", "client", "customer", "review", "rated", "award",
    "trusted", "as seen", "featured", "five star", "5 star", "10k", "50k",
    "100k", "1m", "verified",
}
_CTA_STRENGTH = {
    "SHOP_NOW": 5, "BUY_NOW": 5, "ORDER_NOW": 5, "GET_OFFER": 5,
    "SUBSCRIBE": 4, "SIGN_UP": 4, "DOWNLOAD": 4, "GET_QUOTE": 4,
    "LEARN_MORE": 3, "WATCH_MORE": 3, "CONTACT_US": 3,
    "APPLY_NOW": 4, "BOOK_TRAVEL": 4, "GET_DIRECTIONS": 3,
    "MESSAGE_PAGE": 2, "FOLLOW_PAGE": 2, "LIKE_PAGE": 1, "NO_BUTTON": 1,
}


def detect_creative_format(creative: dict) -> str:
    if not creative:
        return "UNKNOWN"
    obj_type = (creative.get("object_type") or "").upper()
    if obj_type == "VIDEO" or creative.get("video_id"):
        return "VIDEO"
    if obj_type == "SHARE":
        return "CAROUSEL"
    if obj_type in ("PHOTO", "IMAGE") or creative.get("image_url"):
        return "IMAGE"
    return obj_type or "UNKNOWN"


def detect_hook_type(text: str) -> str:
    t = (text or "").lower()
    for q in _HOOK_QUESTION_WORDS:
        if q in t:
            return "QUESTION"
    for p in _HOOK_POWER_WORDS:
        if p in t:
            return "POWER_WORD"
    for s in _SOCIAL_PROOF_WORDS:
        if s in t:
            return "SOCIAL_PROOF"
    if t:
        return "STATEMENT"
    return "UNKNOWN"


def score_hook_strength(ctr: float) -> str:
    if ctr >= CTR_EXCELLENT:
        return "STRONG"
    if ctr >= CTR_GOOD:
        return "MODERATE"
    return "WEAK"


def score_audience_fatigue(frequency: float) -> str:
    if frequency >= FREQ_HIGH:
        return "HIGH"
    if frequency >= FREQ_MODERATE:
        return "MODERATE"
    return "LOW"


def score_engagement_quality(ctr: float, cpm: float) -> str:
    # High engagement = high CTR even when CPM is elevated
    ratio = ctr / cpm if cpm > 0 else 0
    if ratio >= 0.1:
        return "HIGH"
    if ratio >= 0.04:
        return "MODERATE"
    return "LOW"


def score_conversion_efficiency(conv_rate: Optional[float], lead_rate: Optional[float]) -> str:
    rate = conv_rate or lead_rate
    if rate is None:
        return "UNKNOWN"
    if rate >= 3.0:
        return "HIGH"
    if rate >= CONV_RATE_POOR:
        return "MODERATE"
    return "LOW"


def compute_creative_score(m: dict) -> int:
    """
    Internal 0-100 score based purely on weighted metric performance.
    No external AI required – all reasoning is encoded in thresholds.
    """
    if m["spend"] < MIN_SPEND_FOR_SCORE:
        return -1  # insufficient data

    score = 50  # baseline

    # CTR contribution (±20 pts)
    ctr = m["ctr"]
    if ctr >= CTR_EXCELLENT:
        score += 20
    elif ctr >= CTR_GOOD:
        score += 10
    elif ctr < CTR_POOR:
        score -= 20
    else:
        score -= 5

    # ROAS / ROI contribution (±25 pts)
    roas = m["roas"]
    if roas >= ROAS_WINNER:
        score += 25
    elif roas >= ROAS_SCALING:
        score += 15
    elif roas >= ROAS_MARGINAL:
        score += 0
    elif roas > 0:
        score -= 20

    roi = m["roi_pct"]
    if roi is not None:
        if roi < 0:
            score -= 10
        elif roi >= 50:
            score += 5

    # CPL contribution (±15 pts)
    cpl = m["cpl"]
    if cpl is not None:
        if cpl <= CPL_EXCELLENT:
            score += 15
        elif cpl <= CPL_HIGH:
            score += 0
        else:
            score -= 15

    # Frequency penalty (up to -15)
    freq = m["frequency"]
    if freq >= FREQ_HIGH:
        score -= 15
    elif freq >= FREQ_MODERATE:
        score -= 5

    # CPM efficiency (±10)
    cpm = m["cpm"]
    if cpm > CPM_HIGH:
        score -= 10
    elif 0 < cpm <= CPM_HIGH * 0.5:
        score += 10

    # Conversion rate (±10)
    cr = m["conv_rate"] or m["lead_rate"]
    if cr is not None:
        if cr >= 3.0:
            score += 10
        elif cr < CONV_RATE_POOR:
            score -= 10

    return max(0, min(100, score))


def performance_tier(m: dict, creative_score: int) -> str:
    if m["spend"] < MIN_SPEND_FOR_SCORE:
        return "NO_DATA"
    if m["roi_pct"] is not None and m["roi_pct"] < 0:
        return "LOSING_MONEY"
    if creative_score >= 75:
        return "WINNER"
    if creative_score >= 55:
        return "SCALING"
    if creative_score >= 35:
        return "TESTING"
    return "UNDERPERFORMER"


def budget_recommendation(tier: str, m: dict) -> str:
    if tier == "WINNER":
        return "SCALE – increase budget 20-30% and duplicate to LAL audiences"
    if tier == "SCALING":
        return "MAINTAIN – monitor frequency; test 1-2 creative variants"
    if tier == "TESTING":
        return "OPTIMIZE – A/B test hook/CTA; improve landing page alignment"
    if tier == "LOSING_MONEY":
        return "PAUSE – negative ROI; investigate offer and LP immediately"
    if tier == "UNDERPERFORMER":
        return "PAUSE OR REDUCE – reallocate budget to winners"
    return "MONITOR – insufficient spend data; let run to $" + str(int(MIN_SPEND_FOR_SCORE))

# ─── Qualitative diagnosis ────────────────────────────────────────────────────

def creative_diagnosis(m: dict, creative: dict, ad_name: str) -> str:
    parts = []

    fmt    = detect_creative_format(creative)
    text   = " ".join(filter(None, [
        creative.get("title", ""),
        creative.get("body", ""),
        ad_name,
    ])) if creative else ad_name
    hook   = detect_hook_type(text)
    cta_raw = (creative or {}).get("call_to_action_type", "")
    cta_score = _CTA_STRENGTH.get(cta_raw, 2)

    parts.append(f"Format: {fmt}.")
    parts.append(f"Hook pattern: {hook}.")

    if cta_score >= 4:
        parts.append(f"CTA '{cta_raw}' is strong (conversion-intent).")
    elif cta_score <= 2:
        parts.append(f"CTA '{cta_raw}' is weak; consider switching to a higher-intent button.")

    ctr = m["ctr"]
    freq = m["frequency"]
    roas = m["roas"]
    cpl  = m["cpl"]
    conv = m["conv_rate"] or m["lead_rate"]

    if ctr < CTR_POOR:
        parts.append(
            f"CTR is critically low ({ctr:.2f}%). "
            "The creative hook or thumbnail is not stopping the scroll. "
            "Test a bold opening frame, pattern-interrupt visual, or a direct question hook."
        )
    elif ctr >= CTR_EXCELLENT:
        parts.append(f"CTR is excellent ({ctr:.2f}%) — the hook resonates well with this audience.")

    if freq >= FREQ_HIGH:
        parts.append(
            f"Frequency {freq:.1f}x signals audience fatigue. "
            "Rotate creative immediately: try a different format ("
            + ("static image" if fmt == "VIDEO" else "short-form video")
            + "), new angle, or fresh UGC."
        )

    if roas > 0 and roas < ROAS_MARGINAL:
        parts.append(
            f"ROAS {roas:.2f}x is below break-even. "
            "Check offer-to-ad alignment: does the LP match the ad promise? "
            "Add urgency (countdown, limited stock) or test a stronger guarantee."
        )

    if cpl is not None and cpl > CPL_HIGH:
        parts.append(
            f"CPL ${cpl:.2f} is above benchmark. "
            "Reduce form fields to 3 or fewer, use native Lead Ads instead of external LP, "
            "or add a stronger lead magnet (checklist, free trial, exclusive discount)."
        )

    if conv is not None and conv < CONV_RATE_POOR:
        parts.append(
            f"Post-click conversion rate {conv:.2f}% is low. "
            "The ad attracts clicks but the LP doesn't convert: "
            "ensure visual/message continuity, reduce page load time, "
            "and place the CTA above the fold."
        )

    if not parts[3:]:  # no issues after the first 3 format/hook/cta lines
        parts.append("Metrics look healthy. Focus on scaling and testing new audiences.")

    return " | ".join(parts)


def action_items(m: dict, tier: str, creative: dict) -> str:
    items = []
    fmt = detect_creative_format(creative)

    if tier in ("LOSING_MONEY", "UNDERPERFORMER"):
        items.append("Pause ad and redistribute budget")

    if m["frequency"] >= FREQ_HIGH:
        alt = "static image" if fmt == "VIDEO" else "15-30s video"
        items.append(f"Rotate creative: test {alt} with fresh hook")

    if m["ctr"] < CTR_POOR:
        items.append("A/B test 3 thumbnail/opening-frame variants")

    if m["cpl"] is not None and m["cpl"] > CPL_HIGH:
        items.append("Reduce lead form to ≤3 fields or switch to native Lead Ad")

    if (m["conv_rate"] or m["lead_rate"] or 99) < CONV_RATE_POOR:
        items.append("Audit LP: speed, mobile layout, headline–ad alignment")

    if m["roas"] > 0 and m["roas"] < ROAS_MARGINAL:
        items.append("Test stronger offer: guarantee, urgency timer, upsell")

    if tier == "WINNER":
        items.append("Scale budget +20-30%; create LAL audience from converters")
        items.append("Capture learnings: document hook/format/offer for playbook")

    if not items:
        items.append("Monitor metrics weekly; test new audience segments")

    return "; ".join(items)

# ─── CSV output ───────────────────────────────────────────────────────────────

CSV_HEADERS = [
    "Report_Date", "Date_Range",
    "Account_Name", "Account_ID",
    "Campaign_Name", "Campaign_ID", "Campaign_Objective",
    "Ad_Set_Name", "Ad_Set_ID",
    "Ad_Name", "Ad_ID", "Ad_Status",
    "Creative_ID", "Creative_Format", "Creative_Title", "Creative_Body_Snippet", "Creative_CTA",
    "Hook_Type",
    "Spend", "Impressions", "Reach", "Frequency", "Clicks",
    "CTR_pct", "CPC", "CPM",
    "Leads", "CPL",
    "Purchases", "Revenue", "ROAS", "ROI_pct",
    "Conv_Rate_pct", "Lead_Rate_pct",
    "Creative_Score", "Performance_Tier",
    "Hook_Strength", "Audience_Fatigue", "Engagement_Quality", "Conversion_Efficiency",
    "Budget_Recommendation",
    "Creative_Diagnosis",
    "Action_Items",
]


def _fmt(val, decimals=2) -> str:
    if val is None:
        return ""
    if isinstance(val, float):
        return f"{val:.{decimals}f}"
    return str(val)


def build_csv_row(
    report_date: str, date_preset: str,
    account: dict,
    campaign: dict, adset: dict, ad: dict,
    metrics: dict, creative: dict,
) -> dict:
    creative = creative or {}
    m = metrics
    cs = compute_creative_score(m)
    tier = performance_tier(m, cs)
    fmt = detect_creative_format(creative)
    body = (creative.get("body") or "")[:120]
    hook_type = detect_hook_type(
        " ".join(filter(None, [creative.get("title", ""), creative.get("body", ""), ad.get("name", "")]))
    )

    return {
        "Report_Date":            report_date,
        "Date_Range":             date_preset,
        "Account_Name":           account.get("name", ""),
        "Account_ID":             account.get("id", ""),
        "Campaign_Name":          campaign.get("name", ""),
        "Campaign_ID":            campaign.get("id", ""),
        "Campaign_Objective":     campaign.get("objective", ""),
        "Ad_Set_Name":            adset.get("name", ""),
        "Ad_Set_ID":              adset.get("id", ""),
        "Ad_Name":                ad.get("name", ""),
        "Ad_ID":                  ad.get("id", ""),
        "Ad_Status":              ad.get("status", ""),
        "Creative_ID":            creative.get("id", ""),
        "Creative_Format":        fmt,
        "Creative_Title":         creative.get("title", ""),
        "Creative_Body_Snippet":  body,
        "Creative_CTA":           creative.get("call_to_action_type", ""),
        "Hook_Type":              hook_type,
        "Spend":                  _fmt(m["spend"]),
        "Impressions":            _fmt(m["impressions"], 0),
        "Reach":                  _fmt(m["reach"], 0),
        "Frequency":              _fmt(m["frequency"]),
        "Clicks":                 _fmt(m["clicks"], 0),
        "CTR_pct":                _fmt(m["ctr"]),
        "CPC":                    _fmt(m["cpc"]),
        "CPM":                    _fmt(m["cpm"]),
        "Leads":                  _fmt(m["leads"], 0),
        "CPL":                    _fmt(m["cpl"]),
        "Purchases":              _fmt(m["purchases"], 0),
        "Revenue":                _fmt(m["revenue"]),
        "ROAS":                   _fmt(m["roas"]),
        "ROI_pct":                _fmt(m["roi_pct"]),
        "Conv_Rate_pct":          _fmt(m["conv_rate"]),
        "Lead_Rate_pct":          _fmt(m["lead_rate"]),
        "Creative_Score":         str(cs) if cs >= 0 else "INSUFFICIENT_DATA",
        "Performance_Tier":       tier,
        "Hook_Strength":          score_hook_strength(m["ctr"]),
        "Audience_Fatigue":       score_audience_fatigue(m["frequency"]),
        "Engagement_Quality":     score_engagement_quality(m["ctr"], m["cpm"]),
        "Conversion_Efficiency":  score_conversion_efficiency(m["conv_rate"], m["lead_rate"]),
        "Budget_Recommendation":  budget_recommendation(tier, m),
        "Creative_Diagnosis":     creative_diagnosis(m, creative, ad.get("name", "")),
        "Action_Items":           action_items(m, tier, creative),
    }

# ─── Summary printed to terminal ─────────────────────────────────────────────

def print_summary(rows: list[dict]):
    print(Fore.CYAN + Style.BRIGHT + "\n" + "=" * 65)
    print(Fore.CYAN + Style.BRIGHT + "  META ADS CREATIVE REPORT  —  EXECUTIVE SUMMARY")
    print(Fore.CYAN + Style.BRIGHT + "=" * 65)

    total_ads = len(rows)
    scored = [r for r in rows if r["Creative_Score"] not in ("INSUFFICIENT_DATA", "")]
    if not scored:
        print(Fore.YELLOW + "  No ads had sufficient spend to score.")
        return

    tiers = {}
    for r in scored:
        t = r["Performance_Tier"]
        tiers[t] = tiers.get(t, 0) + 1

    print(f"\n  Total ads analysed : {total_ads}")
    print(f"  Ads scored         : {len(scored)}")
    print()

    tier_colors = {
        "WINNER": Fore.GREEN, "SCALING": Fore.CYAN,
        "TESTING": Fore.WHITE, "UNDERPERFORMER": Fore.YELLOW,
        "LOSING_MONEY": Fore.RED, "NO_DATA": Fore.WHITE,
    }
    for tier, count in sorted(tiers.items(), key=lambda x: x[0]):
        c = tier_colors.get(tier, "")
        print(c + f"  {tier:<18} : {count} ad(s)")

    # Top 5 winners
    winners = sorted(
        [r for r in scored if r["Performance_Tier"] == "WINNER"],
        key=lambda r: float(r["ROAS"] or 0), reverse=True,
    )[:5]
    if winners:
        print(Fore.GREEN + Style.BRIGHT + "\n  TOP WINNERS (scale these):")
        for r in winners:
            print(Fore.GREEN + f"  • [{r['Campaign_Name']}] {r['Ad_Name'][:50]}"
                  f"  ROAS:{r['ROAS']}x  Score:{r['Creative_Score']}")

    # Top 5 losers
    losers = sorted(
        [r for r in scored if r["Performance_Tier"] in ("LOSING_MONEY", "UNDERPERFORMER")],
        key=lambda r: float(r["ROI_pct"] or 0),
    )[:5]
    if losers:
        print(Fore.RED + Style.BRIGHT + "\n  IMMEDIATE ACTION (pause / fix):")
        for r in losers:
            print(Fore.RED + f"  • [{r['Campaign_Name']}] {r['Ad_Name'][:50]}"
                  f"  Tier:{r['Performance_Tier']}  Score:{r['Creative_Score']}")

    # Fatigue alerts
    fatigued = [r for r in scored if r["Audience_Fatigue"] == "HIGH"]
    if fatigued:
        print(Fore.YELLOW + Style.BRIGHT + f"\n  CREATIVE FATIGUE ALERTS ({len(fatigued)} ad(s)):")
        for r in fatigued[:5]:
            print(Fore.YELLOW + f"  • {r['Ad_Name'][:55]}  Freq:{r['Frequency']}")

    print()

# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Meta Ads Creative Internal Analyzer")
    parser.add_argument("--output",      default="", help="Output CSV path (default: auto-named)")
    parser.add_argument("--date-preset", default=os.getenv("DATE_PRESET", "last_30d"),
                        help="Meta date preset (default: last_30d)")
    args = parser.parse_args()

    if not TOKEN:
        _die("META_ACCESS_TOKEN is not set. Copy .env.example to .env and fill it in.")

    date_preset  = args.date_preset
    report_date  = datetime.date.today().isoformat()
    output_path  = args.output or f"creative_report_{report_date}_{date_preset}.csv"

    print(Fore.CYAN + Style.BRIGHT + f"\n{'='*65}")
    print(Fore.CYAN + Style.BRIGHT + "  META ADS CREATIVE INTERNAL ANALYZER")
    print(Fore.CYAN + Style.BRIGHT + f"  Date range : {date_preset}   |   Report date : {report_date}")
    print(Fore.CYAN + Style.BRIGHT + f"{'='*65}\n")

    # 1. Fetch accounts
    _info("Fetching ad accounts …")
    accounts = get_ad_accounts()
    if not accounts:
        _die("No ad accounts found. Verify token has ads_read permission.")

    all_rows = []

    for account in accounts:
        acct_id   = account["id"]
        acct_name = account.get("name", acct_id)
        currency  = account.get("currency", "USD")

        print(Fore.WHITE + Style.BRIGHT + f"\n  Account: {acct_name}  ({acct_id})")
        print("  " + "-" * 60)

        # 2. Fetch structural data
        _info("Fetching campaigns …")
        campaigns = get_campaigns(acct_id)
        camp_map  = {c["id"]: c for c in campaigns}

        _info("Fetching ad sets …")
        adsets   = get_adsets(acct_id)
        adset_map = {a["id"]: a for a in adsets}

        _info("Fetching ads + creatives …")
        ads = get_ads_with_creatives(acct_id)
        _info(f"Found {len(ads)} ads across {len(campaigns)} campaigns.")

        # 3. Fetch ad-level insights (keyed by ad_id)
        _info("Fetching ad-level insights …")
        ad_insights_raw = get_insights(acct_id, "ad", date_preset)
        ad_insights = {r["ad_id"]: r for r in ad_insights_raw if "ad_id" in r}

        # 4. Build rows
        for ad in ads:
            ad_id    = ad.get("id", "")
            campaign = camp_map.get(ad.get("campaign_id", ""), {})
            adset    = adset_map.get(ad.get("adset_id", ""), {})
            creative = ad.get("creative") or {}

            insight_row = ad_insights.get(ad_id, {})
            if not insight_row:
                # ad had no spend in date range – still include it with zero metrics
                insight_row = {}

            metrics = compute_metrics(insight_row, currency)
            row     = build_csv_row(
                report_date, date_preset,
                account, campaign, adset, ad,
                metrics, creative,
            )
            all_rows.append(row)

        _info(f"Processed {len(ads)} ads for account '{acct_name}'.")

    # 5. Sort: winners first, then by creative score desc
    tier_order = {
        "WINNER": 0, "SCALING": 1, "TESTING": 2,
        "UNDERPERFORMER": 3, "LOSING_MONEY": 4, "NO_DATA": 5,
    }
    all_rows.sort(key=lambda r: (
        tier_order.get(r["Performance_Tier"], 9),
        -float(r["Creative_Score"]) if r["Creative_Score"].lstrip("-").isdigit() else 0,
    ))

    # 6. Write CSV
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        writer.writeheader()
        writer.writerows(all_rows)

    print(Fore.GREEN + Style.BRIGHT + f"\n  CSV report written → {output_path}")
    print(f"  Total rows        : {len(all_rows)}")

    # 7. Terminal summary
    print_summary(all_rows)

    print(Fore.CYAN + "  Done.\n")


if __name__ == "__main__":
    main()
