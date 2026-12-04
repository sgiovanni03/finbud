import os
import json
import time
import threading
import urllib.request
import urllib.error
from datetime import date, timedelta
from collections import defaultdict, deque
from typing import Dict, Any, List, Optional

from app.database import (
    get_all_accounts,
    get_transactions,
    get_recurring_rules,
    get_all_debt_profiles,
)
from app.cash_engine import calculate_cash_projection, calculate_monthly_expense_breakdown

DEFAULT_GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"

# Simple in-memory per-user sliding-window rate limiter (protects free API quota)
_rate_lock = threading.Lock()
_rate_buckets: Dict[str, deque] = defaultdict(deque)
RATE_LIMIT_MAX_REQUESTS = 20
RATE_LIMIT_WINDOW_SECONDS = 60


def is_assistant_configured() -> bool:
    return bool(os.environ.get("GEMINI_API_KEY", "").strip())


def check_rate_limit(user_key: str) -> Optional[int]:
    """
    Returns None if allowed, or retry-after seconds if rate-limited.
    """
    now = time.time()
    with _rate_lock:
        bucket = _rate_buckets[user_key]
        while bucket and (now - bucket[0]) > RATE_LIMIT_WINDOW_SECONDS:
            bucket.popleft()
        if len(bucket) >= RATE_LIMIT_MAX_REQUESTS:
            retry_after = max(1, int(RATE_LIMIT_WINDOW_SECONDS - (now - bucket[0])))
            return retry_after
        bucket.append(now)
    return None


def build_financial_context(
    start_date: Optional[str] = None,
    target_date: Optional[str] = None,
    include_recurring: bool = True,
) -> Dict[str, Any]:
    """
    Builds a read-only, tenant-scoped, minimized financial snapshot for the LLM.
    Never includes user emails, passwords, or auth metadata.
    """
    today_str = date.today().strftime("%Y-%m-%d")
    proj = calculate_cash_projection(
        start_date_str=start_date or None,
        target_date_str=target_date or None,
        include_recurring=include_recurring,
        include_hidden=False,
    )
    summary = proj.get("summary", {})
    timeline = proj.get("daily_timeline", [])

    # Summarize accounts compactly
    accounts = get_all_accounts()
    compact_accounts = [
        {
            "id": a["account_id"],
            "name": a["account_name"],
            "type": a.get("type", "General"),
            "starting_balance": round(float(a.get("starting_balance") or 0.0), 2),
            "pending_net": round(float(a.get("total_amount") or 0.0), 2),
            "pending_count": int(a.get("transaction_count") or 0),
            "hidden": bool(a.get("is_hidden")),
        }
        for a in accounts
        if (float(a.get("starting_balance") or 0.0) != 0.0 or int(a.get("transaction_count") or 0) > 0)
    ]

    # Summarize active recurring rules
    rules = [r for r in get_recurring_rules() if r.get("active")]
    compact_rules = [
        {
            "description": r.get("description") or "Recurring",
            "account": f"{r.get('account_name', '')} (#{r.get('account_id')})",
            "amount": round(float(r.get("amount") or 0.0), 2),
            "frequency": r.get("frequency"),
            "start_date": r.get("start_date"),
            "end_date": r.get("end_date"),
        }
        for r in rules
    ]

    # Upcoming pending transactions (next 60 items from today or start_date)
    pending_txs = get_transactions(status="pending", order_by="date", order_dir="asc", limit=500)
    window_start = summary.get("start_date") or today_str
    window_end = summary.get("target_date") or (date.today() + timedelta(days=90)).strftime("%Y-%m-%d")

    in_window_txs = [
        {
            "date": t["transaction_date"],
            "account": t.get("account_name") or f"#{t['account_id']}",
            "type": t.get("account_type") or "",
            "amount": round(float(t.get("transaction_amount") or 0.0), 2),
            "description": t.get("description") or "",
            "recurring": bool(t.get("recurring_rule_id")),
        }
        for t in pending_txs
        if not t.get("account_is_hidden") and window_start <= (t.get("transaction_date") or "") <= window_end
    ]

    # Key timeline days (min cash day + top 12 largest net-change days in window)
    active_days = [
        {
            "date": d["date"],
            "inflow": d["inflow"],
            "outflow": d["outflow"],
            "net_change": d["net_change"],
            "cash_on_hand": d["cash_on_hand"],
            "items": [
                f"{ev.get('account_name', '')}: {ev.get('transaction_amount')} ({ev.get('description', '')})".strip()
                for ev in d.get("transactions", [])[:6]
            ],
        }
        for d in timeline
        if d.get("transaction_count", 0) > 0
    ]
    # Keep chronological first 25 active days + any days around min_cash_date
    min_date = summary.get("min_cash_date")
    key_days = active_days[:25]
    if min_date:
        min_day_entries = [d for d in active_days if d["date"] == min_date and d not in key_days]
        key_days.extend(min_day_entries)

    return {
        "today": today_str,
        "forecast_summary": summary,
        "active_accounts": compact_accounts[:60],
        "active_recurring_rules": compact_rules[:40],
        "upcoming_pending_transactions_sample": in_window_txs[:80],
        "total_pending_in_window": len(in_window_txs),
        "key_forecast_days": key_days,
    }


def ask_finbud_assistant(
    message: str,
    history: Optional[List[Dict[str, str]]] = None,
    start_date: Optional[str] = None,
    target_date: Optional[str] = None,
    include_recurring: bool = True,
) -> Dict[str, Any]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise ValueError("GEMINI_API_KEY is not configured on the server.")

    clean_msg = (message or "").strip()
    if not clean_msg:
        raise ValueError("Message cannot be empty.")
    if len(clean_msg) > 1000:
        clean_msg = clean_msg[:1000]

    context_data = build_financial_context(
        start_date=start_date,
        target_date=target_date,
        include_recurring=include_recurring,
    )

    system_instruction = (
        "You are FinBud AI, a concise, accurate, read-only personal cash-flow assistant.\n"
        "Use ONLY the verified JSON financial snapshot provided below to answer the user's question.\n"
        "Rules:\n"
        "1. Always cite exact dollar amounts (formatted like $1,234.56) and exact dates from the snapshot.\n"
        "2. Understand FinBud's forecast logic: 'starting_cash' is the end-of-day balance on 'start_date' "
        "(already including transactions on 'start_date'), and 'net_cash_flow' is the net change from "
        "after 'start_date' through 'target_date' (starting_cash + net_cash_flow = projected_cash_on_hand).\n"
        "3. Hidden accounts (hidden=true) are excluded from cash-on-hand calculations.\n"
        "4. If the snapshot doesn't contain enough detail (for example, beyond the sampled rows), say so honestly instead of guessing.\n"
        "5. Keep answers concise, structured with short bullet points, and directly actionable.\n\n"
        f"CURRENT VAULT SNAPSHOT:\n{json.dumps(context_data, separators=(',', ':'))}"
    )

    contents: List[Dict[str, Any]] = []
    if history:
        for turn in history[-6:]:
            role = "model" if turn.get("role") == "assistant" else "user"
            text = str(turn.get("content") or "").strip()[:1000]
            if text:
                contents.append({"role": role, "parts": [{"text": text}]})

    contents.append({"role": "user", "parts": [{"text": clean_msg}]})

    payload = {
        "system_instruction": {"parts": [{"text": system_instruction}]},
        "contents": contents,
        "generationConfig": {
            "temperature": 0.2,
            "maxOutputTokens": 900,
        },
    }

    models_to_try = []
    for m in [DEFAULT_GEMINI_MODEL, "gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-flash-latest"]:
        if m and m not in models_to_try:
            models_to_try.append(m)

    last_error = None
    resp_data = None
    used_model = DEFAULT_GEMINI_MODEL

    for model in models_to_try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                resp_data = json.loads(resp.read().decode("utf-8"))
                used_model = model
                break
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8")
                err_json = json.loads(err_body)
                err_msg = err_json.get("error", {}).get("message") or err_body
            except Exception:
                err_msg = err_body or str(e)

            if e.code == 402:
                raise RuntimeError(
                    "Gemini API key project has depleted prepayment credits (HTTP 402). "
                    "Create a Free-tier API key in Google AI Studio (https://aistudio.google.com/apikey -> Create API key in new project)."
                )
            if e.code in (404, 429, 500, 503):
                last_error = f"Gemini API ({model}) returned {e.code}: {err_msg}"
                continue
            raise RuntimeError(f"Gemini API error ({e.code}): {err_msg}")
        except Exception as e:
            last_error = f"Failed to reach Gemini API ({model}): {str(e)}"
            continue

    if resp_data is None:
        raise RuntimeError(last_error or "Unable to reach any Gemini model.")

    candidates = resp_data.get("candidates") or []
    if not candidates:
        raise RuntimeError("Gemini returned no response candidates.")

    parts = candidates[0].get("content", {}).get("parts") or []
    reply_text = "".join(p.get("text", "") for p in parts).strip()
    if not reply_text:
        raise RuntimeError("Gemini returned an empty reply.")

    return {
        "reply": reply_text,
        "model": used_model,
    }


def build_ai_briefing_payload(horizon_days: int = 180) -> Dict[str, Any]:
    """
    Generates a comprehensive, pre-aggregated, privacy-safe JSON snapshot
    designed for external AI agents (Gemini, Claude, ChatGPT).
    """
    today = date.today()
    days = max(30, min(365, int(horizon_days or 180)))
    today_str = today.strftime("%Y-%m-%d")
    target_str = (today + timedelta(days=days)).strftime("%Y-%m-%d")

    proj = calculate_cash_projection(
        start_date_str=today_str,
        target_date_str=target_str,
        include_recurring=True,
        include_hidden=False,
    )
    breakdown = calculate_monthly_expense_breakdown(
        month_str=today.strftime("%Y-%m"),
        months_trend=12,
        include_settled=True,
        include_recurring=True,
        include_hidden=False,
    )
    accounts = get_all_accounts()
    recurring = [r for r in get_recurring_rules() if r.get("active")]
    debts = get_all_debt_profiles()
    pending_txs = get_transactions(status="pending", order_by="date", order_dir="asc", limit=1000)

    upcoming_txs = [
        {
            "date": t["transaction_date"],
            "account": f"#{t['account_id']} {t.get('account_name') or ''}".strip(),
            "type": t.get("account_type") or "",
            "amount": round(float(t.get("transaction_amount") or 0.0), 2),
            "description": t.get("description") or "",
            "recurring": bool(t.get("recurring_rule_id")),
        }
        for t in pending_txs
        if not t.get("account_is_hidden") and today_str <= (t.get("transaction_date") or "") <= target_str
    ]

    return {
        "generated_on": today_str,
        "horizon_days": days,
        "forecast_summary": proj.get("summary", {}),
        "current_month_breakdown": breakdown.get("selected_summary", {}),
        "current_month_income_sources": breakdown.get("income_sources", []),
        "current_month_top_expenses": breakdown.get("account_breakdown", []),
        "twelve_month_trend": breakdown.get("monthly_trend", []),
        "debt_payoff_plans": [
            {
                "account": f"#{d['account_id']} {d.get('account_name', '')}".strip(),
                "balance": d["total_balance"],
                "standard_apr": d["standard_apr"],
                "minimum_payment": d["minimum_payment"],
                "extra_payment": d["extra_payment"],
                "payoff_date": d["payoff_date"],
                "months_to_payoff": d["months_to_payoff"],
                "total_interest": d["total_interest"],
                "promo_tranches": d.get("promo_tranches", []),
            }
            for d in debts
        ],
        "active_recurring_rules": [
            {
                "description": r.get("description") or "Recurring",
                "account": f"#{r['account_id']} {r.get('account_name', '')}".strip(),
                "amount": r["amount"],
                "frequency": r["frequency"],
                "start_date": r["start_date"],
                "end_date": r.get("end_date"),
            }
            for r in recurring
        ],
        "accounts": [
            {
                "account_id": a["account_id"],
                "name": a["account_name"],
                "type": a.get("type", ""),
                "starting_balance": a.get("starting_balance", 0.0),
                "pending_net": a.get("total_amount", 0.0),
                "hidden": bool(a.get("is_hidden")),
            }
            for a in accounts
        ],
        "upcoming_pending_transactions": upcoming_txs,
    }


def format_ai_briefing_markdown(horizon_days: int = 180) -> str:
    data = build_ai_briefing_payload(horizon_days=horizon_days)
    fs = data["forecast_summary"]
    cm = data["current_month_breakdown"]

    lines = [
        f"# FinBud Financial Briefing (Generated {data['generated_on']} · {data['horizon_days']}-Day Horizon)",
        "",
        "## Suggested Prompt for Gemini / AI Advisor",
        "> Act as my personal CFO. Using the verified numbers and upcoming transactions below, analyze my cash flow, highlight any cash-crunch dates, identify recurring expenses eating into my income, and recommend concrete actions to increase free cash flow or pay off debt faster.",
        "",
        "## 1. Cash Position & Forecast Summary",
        f"- **Window**: `{fs.get('start_date')}` to `{fs.get('target_date')}`",
        f"- **Base Cash Reserves**: `${fs.get('base_reserves', 0):,.2f}`",
        f"- **Starting Cash (Anchor Date)**: `${fs.get('starting_cash', 0):,.2f}`",
        f"- **Projected Cash at Horizon**: `${fs.get('projected_cash_on_hand', 0):,.2f}`",
        f"- **Net Window Flow**: `${fs.get('net_cash_flow', 0):+,.2f}` (`+${fs.get('total_inflows', 0):,.2f}` in / `-${fs.get('total_outflows', 0):,.2f}` out)",
        f"- **Lowest Cash Dip**: `${fs.get('min_cash_balance', 0):,.2f}` on `{fs.get('min_cash_date')}`",
        "",
        "## 2. Current Month Cash Allocation",
        f"- **Income**: `${cm.get('total_income', 0):,.2f}`",
        f"- **Total Outflows**: `${cm.get('total_expenses', 0):,.2f}` (**{cm.get('pct_consumed', 0)}%** of income consumed)",
        f"- **Recurring Outflows**: `${cm.get('recurring_expenses', 0):,.2f}` | **Scheduled / 1x**: `${cm.get('one_time_expenses', 0):,.2f}`",
        f"- **Free Surplus**: `${cm.get('net_surplus', 0):+,.2f}`",
        "",
        "### Top Income Sources (Current Month)",
        "| Account | Category | Type | Amount | % of Income |",
        "| :--- | :--- | :--- | ---: | ---: |",
    ]
    for s in data["current_month_income_sources"][:15]:
        lines.append(f"| {s['account_name']} (#{s['account_id']}) | {s['account_type']} | {s['flow_kind']} | +${s['amount']:,.2f} | {s['pct_of_income']}% |")

    lines.extend([
        "",
        "### Top Income Eaters / Expenses (Current Month)",
        "| Account | Category | Type | Amount | % of Income |",
        "| :--- | :--- | :--- | ---: | ---: |",
    ])
    for e in data["current_month_top_expenses"][:25]:
        lines.append(f"| {e['account_name']} (#{e['account_id']}) | {e['account_type']} | {e['flow_kind']} | -${e['amount']:,.2f} | {e['pct_of_income']}% |")

    lines.extend([
        "",
        "## 3. 12-Month Income vs. Expense Trend",
        "| Month | Income | Recurring Exp | Scheduled/1x Exp | Total Exp | Surplus | % Consumed |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for m in data["twelve_month_trend"]:
        lines.append(
            f"| {m['label']} | ${m['income']:,.2f} | ${m['recurring_expenses']:,.2f} | "
            f"${m['one_time_expenses']:,.2f} | ${m['total_expenses']:,.2f} | ${m['net_surplus']:+,.2f} | {m['pct_consumed']}% |"
        )

    if data["debt_payoff_plans"]:
        lines.extend([
            "",
            "## 4. Debt & Promo APR Payoff Plans",
            "| Account | Balance | Std APR | Min Pay | Payoff Date | Total Interest | Promos |",
            "| :--- | ---: | ---: | ---: | :--- | ---: | :--- |",
        ])
        for d in data["debt_payoff_plans"]:
            promos = ", ".join(
                f"{p.get('label','Promo')} ({p.get('apr',0)}% on ${float(p.get('balance',0)):,.2f} exp {p.get('expires_on','N/A')})"
                for p in (d.get("promo_tranches") or [])
            ) or "None"
            lines.append(
                f"| {d['account']} | ${d['balance']:,.2f} | {d['standard_apr']}% | ${d['minimum_payment']:,.2f} | "
                f"{d['payoff_date'] or 'N/A'} | ${d['total_interest']:,.2f} | {promos} |"
            )

    if data["active_recurring_rules"]:
        lines.extend([
            "",
            "## 5. Active Recurring Rules",
            "| Description | Account | Amount | Frequency | Start -> End |",
            "| :--- | :--- | ---: | :--- | :--- |",
        ])
        for r in data["active_recurring_rules"]:
            lines.append(f"| {r['description']} | {r['account']} | ${r['amount']:+,.2f} | {r['frequency']} | {r['start_date']} -> {r.get('end_date') or 'Ongoing'} |")

    lines.extend([
        "",
        f"## 6. Upcoming Pending Transactions (Next {data['horizon_days']} Days — {len(data['upcoming_pending_transactions'])} entries)",
        "| Date | Account | Type | Amount | Description |",
        "| :--- | :--- | :--- | ---: | :--- |",
    ])
    for t in data["upcoming_pending_transactions"]:
        desc = str(t["description"]).replace("|", "/").replace("\n", " ")
        lines.append(f"| {t['date']} | {t['account']} | {t['type']} | ${t['amount']:+,.2f} | {desc} |")

    return "\n".join(lines)

