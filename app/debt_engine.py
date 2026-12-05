import os
import json
import math
import base64
import calendar
import urllib.request
import urllib.error
from datetime import datetime, date
from typing import List, Dict, Any, Optional


MAX_AMORTIZATION_MONTHS = 600


def _add_months(base_date: date, months: int, preferred_day: Optional[int] = None) -> date:
    total_months = (base_date.year * 12 + (base_date.month - 1)) + months
    year = total_months // 12
    month = (total_months % 12) + 1
    max_day = calendar.monthrange(year, month)[1]
    target_day = preferred_day if preferred_day is not None else base_date.day
    day = min(max(1, int(target_day)), max_day)
    return date(year, month, day)


def compute_amortization_schedule(
    total_balance: float,
    standard_apr: float,
    minimum_payment: float,
    start_date_str: str,
    payment_day: Optional[int] = None,
    promo_tranches: Optional[List[Dict[str, Any]]] = None,
    allocation_strategy: str = "highest_apr_first",
    extra_payment: float = 0.0,
    post_promo_min_mode: str = "auto_issuer",
    post_promo_minimum_payment: float = 0.0,
    pay_promo_on_time: bool = False,
) -> Dict[str, Any]:
    """
    Computes a month-by-month amortization schedule supporting:
      - Standard APR balance
      - Multiple promotional APR tranches (each with its own balance, APR, expiration date, and post-promo APR)
      - Flexible payment allocation ('highest_apr_first' CARD-Act style vs 'promo_first')
      - Post-promo minimum payment adjustment ('auto_issuer' = max(min, 1% bal + interest), 'fixed', or 'none')
      - Optional extra monthly payment simulation
    """
    total_bal = max(0.0, round(float(total_balance or 0.0), 2))
    std_apr = max(0.0, float(standard_apr or 0.0))
    min_pay = max(0.0, round(float(minimum_payment or 0.0), 2))
    extra_pay = max(0.0, round(float(extra_payment or 0.0), 2))
    fixed_post_min = max(0.0, round(float(post_promo_minimum_payment or 0.0), 2))
    post_mode = (post_promo_min_mode or "auto_issuer").strip().lower()
    if post_mode not in ("auto_issuer", "fixed", "none"):
        post_mode = "auto_issuer"
    monthly_budget = round(min_pay + extra_pay, 2)

    try:
        start_d = datetime.strptime(start_date_str[:10], "%Y-%m-%d").date()
    except Exception:
        start_d = date.today()

    pref_day = int(payment_day) if payment_day else start_d.day

    # Build buckets: standard bucket + 0..N promo buckets
    buckets: List[Dict[str, Any]] = []
    promo_sum = 0.0

    for idx, tr in enumerate(promo_tranches or []):
        tr_bal = max(0.0, round(float(tr.get("balance") or 0.0), 2))
        if tr_bal <= 0:
            continue
        remaining_room = max(0.0, round(total_bal - promo_sum, 2))
        if tr_bal > remaining_room:
            tr_bal = remaining_room
        if tr_bal <= 0:
            continue
        promo_sum = round(promo_sum + tr_bal, 2)
        buckets.append({
            "id": f"promo_{idx}",
            "label": (tr.get("label") or f"Promo #{idx + 1}").strip(),
            "balance": tr_bal,
            "apr": max(0.0, float(tr.get("apr") or 0.0)),
            "expires_on": (tr.get("expires_on") or "").strip()[:10] or None,
            "post_promo_apr": float(tr["post_promo_apr"]) if tr.get("post_promo_apr") not in (None, "") else std_apr,
            "is_promo": True,
            "expired": False,
        })

    std_bal = max(0.0, round(total_bal - promo_sum, 2))
    buckets.append({
        "id": "standard",
        "label": "Standard Balance",
        "balance": std_bal,
        "apr": std_apr,
        "expires_on": None,
        "post_promo_apr": std_apr,
        "is_promo": False,
        "expired": False,
    })

    if total_bal <= 0:
        return {
            "payoff_date": start_d.strftime("%Y-%m-%d"),
            "months_to_payoff": 0,
            "total_interest": 0.0,
            "total_paid": 0.0,
            "never_pays_off": False,
            "post_promo_transition_date": None,
            "post_promo_min_payment_peak": min_pay,
            "promo_payoff_monthly_payment": min_pay,
            "promo_payoff_end_date": None,
            "payment_phases": [],
            "schedule": [],
        }

    # Pre-compute target monthly payment slices when pay_promo_on_time=True
    promo_payoff_monthly_payment = min_pay
    promo_payoff_end_date: Optional[str] = None
    if pay_promo_on_time:
        total_promo_slice = 0.0
        for b in buckets:
            if b["is_promo"] and b["balance"] > 0 and b["expires_on"]:
                n_cycles = 0
                for m_i in range(MAX_AMORTIZATION_MONTHS):
                    d_i = _add_months(start_d, m_i, pref_day).strftime("%Y-%m-%d")
                    if d_i < b["expires_on"]:
                        n_cycles += 1
                    else:
                        break
                n_cycles = max(1, n_cycles)
                r_m = (b["apr"] / 100.0) / 12.0
                if r_m <= 0:
                    pmt = math.ceil((b["balance"] / n_cycles) * 100.0) / 100.0
                else:
                    pmt = math.ceil((b["balance"] * r_m / (1.0 - (1.0 + r_m) ** (-n_cycles))) * 100.0) / 100.0
                b["target_monthly_slice"] = pmt
                b["target_months"] = n_cycles
                total_promo_slice = round(total_promo_slice + pmt, 2)
        if total_promo_slice > 0:
            promo_payoff_monthly_payment = max(min_pay, total_promo_slice)

    if monthly_budget <= 0 and not (pay_promo_on_time and promo_payoff_monthly_payment > 0):
        return {
            "payoff_date": None,
            "months_to_payoff": 0,
            "total_interest": 0.0,
            "total_paid": 0.0,
            "never_pays_off": True,
            "post_promo_transition_date": None,
            "post_promo_min_payment_peak": min_pay,
            "promo_payoff_monthly_payment": min_pay,
            "promo_payoff_end_date": None,
            "payment_phases": [],
            "schedule": [],
        }

    schedule: List[Dict[str, Any]] = []
    payment_phases: List[Dict[str, Any]] = []
    total_interest_paid = 0.0
    total_amount_paid = 0.0
    never_pays_off = False
    payoff_date_str: Optional[str] = None
    any_promo_expired = False
    post_promo_transition_date: Optional[str] = None
    post_promo_min_peak = min_pay

    for month_idx in range(MAX_AMORTIZATION_MONTHS):
        pay_date = _add_months(start_d, month_idx, pref_day)
        pay_date_str = pay_date.strftime("%Y-%m-%d")
        notes: List[str] = []
        just_expired_this_month = False

        # 1. Check promo expirations on or before this payment date
        for b in buckets:
            if b["is_promo"] and not b["expired"] and b["balance"] > 0 and b["expires_on"]:
                if pay_date_str >= b["expires_on"]:
                    b["expired"] = True
                    b["apr"] = b["post_promo_apr"]
                    any_promo_expired = True
                    just_expired_this_month = True
                    notes.append(f"Promo '{b['label']}' expired -> {b['apr']:.2f}% APR")

        # 2. Accrue monthly interest on every active bucket
        month_interest_total = 0.0
        for b in buckets:
            if b["balance"] > 0:
                monthly_rate = (b["apr"] / 100.0) / 12.0
                accrued = round(b["balance"] * monthly_rate, 2)
                b["interest_due"] = accrued
                month_interest_total = round(month_interest_total + accrued, 2)
            else:
                b["interest_due"] = 0.0

        total_principal_before = round(sum(b["balance"] for b in buckets), 2)
        total_due = round(total_principal_before + month_interest_total, 2)

        # 2b. Adjust minimum payment if a promo has expired
        effective_min_pay = min_pay
        if any_promo_expired:
            if post_mode == "fixed" and fixed_post_min > 0:
                effective_min_pay = max(min_pay, fixed_post_min)
            elif post_mode == "auto_issuer":
                # Standard issuer minimum formula: 1% of principal + monthly interest (floored at original min_pay)
                issuer_calc = round((total_principal_before * 0.01) + month_interest_total, 2)
                effective_min_pay = max(min_pay, issuer_calc)

        if effective_min_pay > post_promo_min_peak:
            post_promo_min_peak = effective_min_pay
        if just_expired_this_month and effective_min_pay > min_pay:
            if post_promo_transition_date is None:
                post_promo_transition_date = pay_date_str
            notes.append(f"Min payment adjusted to ${effective_min_pay:,.2f}/mo")

        # 2c. If planning to pay promo off on time, ensure monthly budget covers active promo slices
        active_promo_slice = 0.0
        if pay_promo_on_time:
            for b in buckets:
                if b["is_promo"] and not b["expired"] and b["balance"] > 0 and b.get("target_monthly_slice"):
                    active_promo_slice = round(active_promo_slice + min(b["target_monthly_slice"], b["balance"] + b["interest_due"]), 2)
            if active_promo_slice > 0:
                promo_payoff_end_date = pay_date_str
                if month_idx == 0 and active_promo_slice > effective_min_pay:
                    notes.append(f"On-time promo payoff plan: ${max(effective_min_pay, active_promo_slice):,.2f}/mo")

        base_required = max(effective_min_pay, active_promo_slice) if pay_promo_on_time else effective_min_pay
        effective_budget = round(base_required + extra_pay, 2)
        payment = min(effective_budget, total_due)

        # 3. Apply payment to accrued interest first, then principal
        remaining_payment = payment
        interest_paid_this_month = 0.0

        # Order buckets for interest & principal allocation
        if allocation_strategy == "promo_first":
            # Expiring promos first (earliest expires_on), then non-expiring promos, then standard
            ordered = sorted(
                buckets,
                key=lambda x: (
                    0 if (x["is_promo"] and not x["expired"]) else 1,
                    x["expires_on"] or "9999-12-31",
                    -x["apr"],
                ),
            )
        else:
            # Default: highest APR first (US CARD Act style)
            ordered = sorted(
                buckets,
                key=lambda x: (-x["apr"], 0 if not x["is_promo"] else 1, x["expires_on"] or "9999-12-31"),
            )

        # Pay accrued interest first
        for b in ordered:
            if remaining_payment <= 0:
                break
            if b["interest_due"] > 0:
                pay_int = min(remaining_payment, b["interest_due"])
                b["interest_due"] = round(b["interest_due"] - pay_int, 2)
                remaining_payment = round(remaining_payment - pay_int, 2)
                interest_paid_this_month = round(interest_paid_this_month + pay_int, 2)

        # Any unpaid interest capitalizes into the bucket
        for b in buckets:
            if b["interest_due"] > 0:
                b["balance"] = round(b["balance"] + b["interest_due"], 2)
                b["interest_due"] = 0.0

        # Pay principal according to strategy (prioritizing targeted promo slices first if pay_promo_on_time=True)
        principal_paid_this_month = 0.0
        if pay_promo_on_time:
            for b in buckets:
                if remaining_payment <= 0:
                    break
                if b["is_promo"] and not b["expired"] and b["balance"] > 0 and b.get("target_monthly_slice"):
                    target_prin = min(remaining_payment, b["balance"], b["target_monthly_slice"])
                    if target_prin > 0:
                        b["balance"] = round(b["balance"] - target_prin, 2)
                        remaining_payment = round(remaining_payment - target_prin, 2)
                        principal_paid_this_month = round(principal_paid_this_month + target_prin, 2)

        for b in ordered:
            if remaining_payment <= 0:
                break
            if b["balance"] > 0:
                pay_prin = min(remaining_payment, b["balance"])
                b["balance"] = round(b["balance"] - pay_prin, 2)
                remaining_payment = round(remaining_payment - pay_prin, 2)
                principal_paid_this_month = round(principal_paid_this_month + pay_prin, 2)

        ending_total = round(sum(b["balance"] for b in buckets), 2)
        ending_promo = round(sum(b["balance"] for b in buckets if b["is_promo"] and not b["expired"]), 2)
        ending_standard = round(ending_total - ending_promo, 2)

        total_interest_paid = round(total_interest_paid + interest_paid_this_month, 2)
        total_amount_paid = round(total_amount_paid + payment, 2)

        schedule.append({
            "month": month_idx + 1,
            "date": pay_date_str,
            "payment": round(payment, 2),
            "principal": round(principal_paid_this_month, 2),
            "interest": round(interest_paid_this_month, 2),
            "standard_balance": ending_standard,
            "promo_balance": ending_promo,
            "ending_balance": ending_total,
            "notes": "; ".join(notes),
        })

        # Track contiguous recurring payment phases
        phase_kind = "promo_ontime" if (pay_promo_on_time and active_promo_slice > 0) else ("post_promo" if any_promo_expired else "standard")
        if not payment_phases:
            payment_phases.append({
                "amount": round(effective_budget, 2),
                "start_date": pay_date_str,
                "end_date": pay_date_str,
                "months": 1,
                "kind": phase_kind,
            })
        else:
            last_ph = payment_phases[-1]
            same_kind = (last_ph["kind"] == phase_kind)
            # Keep auto_issuer post-promo drift in one phase using peak/initial amount; split on >$1.00 jumps
            within_tol = abs(effective_budget - last_ph["amount"]) <= 1.00 or (phase_kind == "post_promo" and post_mode == "auto_issuer" and same_kind)
            if same_kind and within_tol:
                last_ph["end_date"] = pay_date_str
                last_ph["months"] += 1
            else:
                payment_phases.append({
                    "amount": round(effective_budget, 2),
                    "start_date": pay_date_str,
                    "end_date": pay_date_str,
                    "months": 1,
                    "kind": phase_kind,
                })

        if ending_total <= 0.009:
            payoff_date_str = pay_date_str
            break
    else:
        never_pays_off = True
        payoff_date_str = None

    return {
        "payoff_date": payoff_date_str,
        "months_to_payoff": len(schedule) if not never_pays_off else MAX_AMORTIZATION_MONTHS,
        "total_interest": round(total_interest_paid, 2),
        "total_paid": round(total_amount_paid, 2),
        "never_pays_off": never_pays_off,
        "post_promo_transition_date": post_promo_transition_date,
        "post_promo_min_payment_peak": round(post_promo_min_peak, 2),
        "promo_payoff_monthly_payment": round(promo_payoff_monthly_payment, 2),
        "promo_payoff_end_date": promo_payoff_end_date,
        "payment_phases": payment_phases,
        "schedule": schedule,
    }


def parse_credit_card_statement(file_bytes: bytes, filename: str, mime_type: str) -> Dict[str, Any]:
    """
    Parses an uploaded credit card / loan statement (PDF, image, or text/CSV) using
    Gemini multimodal API to extract balance, standard APR, minimum payment, due date,
    and any promotional APR balances + expiration dates.
    """
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise ValueError("GEMINI_API_KEY is required to auto-parse PDF/image statements.")

    lower_name = (filename or "").lower()
    if not mime_type or mime_type == "application/octet-stream":
        if lower_name.endswith(".pdf"):
            mime_type = "application/pdf"
        elif lower_name.endswith(".png"):
            mime_type = "image/png"
        elif lower_name.endswith((".jpg", ".jpeg")):
            mime_type = "image/jpeg"
        elif lower_name.endswith(".webp"):
            mime_type = "image/webp"
        elif lower_name.endswith((".txt", ".csv")):
            mime_type = "text/plain"

    prompt = (
        "Extract the credit card or loan statement details into strict JSON.\n"
        "Look carefully for:\n"
        "- issuer_or_card_name: string (e.g. 'Chase Sapphire', 'Citi Custom Cash', 'Capital One')\n"
        "- total_balance: number (New Balance / Statement Balance / Total Current Balance)\n"
        "- minimum_payment: number (Minimum Payment Due)\n"
        "- due_date: string YYYY-MM-DD or null (Payment Due Date)\n"
        "- statement_date: string YYYY-MM-DD or null (Closing / Statement Date)\n"
        "- standard_apr: number (Standard Purchase APR as percentage e.g. 24.99, NOT 0.2499)\n"
        "- promo_tranches: array of promotional balance objects found on the statement (e.g. 0% Balance Transfer, Intro Purchase APR, Deferred Interest). "
        "Each item MUST have: { \"label\": string, \"balance\": number, \"apr\": number, \"expires_on\": \"YYYY-MM-DD\" or null, \"post_promo_apr\": number or null }.\n"
        "  If there are no promotional balances, return [].\n"
        "- confidence_notes: short 1-sentence summary of what was extracted.\n\n"
        "Return ONLY valid JSON matching this exact schema."
    )

    parts: List[Dict[str, Any]] = [{"text": prompt}]
    if mime_type.startswith("text/") or lower_name.endswith((".txt", ".csv")):
        text_content = file_bytes.decode("utf-8", errors="ignore")[:50000]
        parts.append({"text": f"STATEMENT TEXT:\n{text_content}"})
    else:
        b64_data = base64.b64encode(file_bytes).decode("ascii")
        parts.append({
            "inlineData": {
                "mimeType": mime_type,
                "data": b64_data,
            }
        })

    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 1200,
            "responseMimeType": "application/json",
        },
    }

    default_model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    models_to_try = []
    for m in [default_model, "gemini-3.8-flash", "gemini-flash-latest"]:
        if m and m not in models_to_try:
            models_to_try.append(m)

    last_error = None
    resp_data = None
    for model in models_to_try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=40) as resp:
                resp_data = json.loads(resp.read().decode("utf-8"))
                break
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8")
            except Exception:
                pass
            if e.code in (404, 429, 500, 503):
                last_error = f"Gemini ({model}) returned {e.code}: {err_body}"
                continue
            raise RuntimeError(f"Statement parsing error ({e.code}): {err_body}")
        except Exception as e:
            last_error = str(e)
            continue

    if resp_data is None:
        raise RuntimeError(last_error or "Failed to parse statement with Gemini.")

    candidates = resp_data.get("candidates") or []
    if not candidates:
        raise RuntimeError("No parsed output returned for statement.")

    raw_text = "".join(p.get("text", "") for p in (candidates[0].get("content", {}).get("parts") or [])).strip()
    if raw_text.startswith("```"):
        raw_text = raw_text.strip("`")
        if raw_text.lower().startswith("json"):
            raw_text = raw_text[4:].strip()

    parsed = json.loads(raw_text)
    if isinstance(parsed, list) and parsed:
        parsed = parsed[0]

    return {
        "issuer_or_card_name": parsed.get("issuer_or_card_name") or "",
        "total_balance": round(float(parsed.get("total_balance") or 0.0), 2),
        "minimum_payment": round(float(parsed.get("minimum_payment") or 0.0), 2),
        "due_date": parsed.get("due_date") or None,
        "statement_date": parsed.get("statement_date") or None,
        "standard_apr": round(float(parsed.get("standard_apr") or 0.0), 3),
        "promo_tranches": parsed.get("promo_tranches") or [],
        "confidence_notes": parsed.get("confidence_notes") or "Statement parsed successfully.",
    }
