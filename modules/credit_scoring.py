"""
FINLAB - CREDIT SCORING (TECH-08)
Gồm 3 nhóm kết quả:
  1. compute_cashflow_credit_score(...)  -> điểm 300-850, hạng A-E, giải thích 5 tiêu chí
  2. analyze_credit_cards(...)           -> tỷ lệ sử dụng hạn mức + "bẫy trả tối thiểu 5%"
  3. simulate_loan(...)                  -> EMI, DTI mới, đối chiếu ngân sách, kết luận 3 mức

Ngoài ra: compute_credit_profile(...) để dashboard/chatbot dùng,
và calculate_credit_score / calculate_emi giữ lại để tương thích code cũ.
"""

from collections import defaultdict
from datetime import datetime

# ---------------------------------------------------------------------------
# Hằng số
# ---------------------------------------------------------------------------
SCORE_MIN = 300
SCORE_MAX = 850
SCORE_RANGE = SCORE_MAX - SCORE_MIN  # 550

WEIGHTS = {
    "income_stability": 0.25,
    "dti": 0.25,
    "bill_discipline": 0.20,
    "savings_buffer": 0.15,
    "risky_behavior": 0.15,
}

DTI_SAFE = 0.35          # < 35%: an toàn
DTI_WARN = 0.50          # 35-50%: cảnh báo, > 50%: quá tải (khi chấm điểm)
LOAN_DTI_SAFE = 0.35     # What-If: < 35% khả thi
LOAN_DTI_LIMIT = 0.45    # What-If: > 45% từ chối khuyến nghị

UTILIZATION_WARN = 0.30  # dư nợ / hạn mức > 30% thì cảnh báo
MIN_PAYMENT_RATE = 0.05  # trả tối thiểu 5% dư nợ
MIN_PAYMENT_FLOOR = 50_000
DEFAULT_CARD_APR = 30.0  # %/năm, dùng khi thẻ chưa nhập lãi suất (khoảng 28-35%)
INSTALLMENT_ASSUMED_MONTHS = 12  # khoản TRẢ GÓP chưa có kỳ hạn trong DB -> giả định còn 12 tháng
MAX_SIM_MONTHS = 600

NIGHT_PENALTY_PER_TXN = 0.12   # mỗi giao dịch bốc đồng ban đêm / tháng trừ 12% điểm tiêu chí
NIGHT_PENALTY_CAP = 0.50

RATING_BANDS = [
    (750, "A", "Rất tốt"),
    (670, "B", "Tốt"),
    (580, "C", "Trung bình"),
    (480, "D", "Cảnh báo"),
    (0, "E", "Rủi ro cao"),
]

BILL_GROUPS = {
    "Tiền nhà": ["THUE NHA", "TIEN NHA"],
    "Tiền điện": ["TIEN DIEN", "EVN"],
    "Nước": ["NUOC SACH", "TIEN NUOC"],
    "Internet": ["INTERNET", "VNPT", "FPT", "VIETTEL FIBER"],
    "Điện thoại": ["DIEN THOAI", "NAP TIEN DIEN THOAI", "TRA SAU"],
}


# ---------------------------------------------------------------------------
# Tiện ích
# ---------------------------------------------------------------------------
def _num(value, default=0.0):
    try:
        if value is None or isinstance(value, bool):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _ascii_upper(text):
    try:
        from modules.ai_categorizer import remove_accents
        return remove_accents((text or "").upper())
    except Exception:  # module thuần vẫn chạy được khi không import được
        return (text or "").upper()


def _month_key(timestamp):
    try:
        return datetime.strptime(str(timestamp)[:10], "%Y-%m-%d").strftime("%Y-%m")
    except (ValueError, TypeError):
        return None


def _hour(timestamp):
    try:
        return int(str(timestamp)[11:13])
    except (ValueError, TypeError):
        return None


def _is_internal_transfer(txn):
    desc = _ascii_upper(txn.get("description"))
    cat = _ascii_upper(txn.get("ai_category"))
    return "NOI BO" in desc or "NOI BO" in cat


def _is_income_inflow(txn):
    """INFLOW thật sự là thu nhập (không tính chuyển nội bộ / hoàn tiền)."""
    if txn.get("type") != "INFLOW" or _is_internal_transfer(txn):
        return False
    cat = _ascii_upper(txn.get("ai_category"))
    return "HOAN TIEN" not in cat


def _clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


def get_rating(score):
    for threshold, grade, label in RATING_BANDS:
        if score >= threshold:
            return grade, label
    return "E", "Rủi ro cao"


def _round_money(x):
    return int(round(x))


# ---------------------------------------------------------------------------
# Thẻ tín dụng
# ---------------------------------------------------------------------------
def _account_value(acc, *names, default=0):
    """Đọc thuộc tính từ dict hoặc object SQLAlchemy."""
    for n in names:
        if isinstance(acc, dict) and n in acc:
            return acc[n]
        if hasattr(acc, n):
            return getattr(acc, n)
    return default


def _normalize_account(acc):
    status = str(_account_value(acc, "status", default="ACTIVE") or "ACTIVE").upper()
    return {
        "id": _account_value(acc, "id", default=""),
        "name": _account_value(acc, "account_name", "name", default="Thẻ tín dụng"),
        "type": str(_account_value(acc, "account_type", "type", default="CREDIT_CARD") or "CREDIT_CARD").upper(),
        "limit": _num(_account_value(acc, "credit_limit", "limit")),
        "debt": _num(_account_value(acc, "current_debt", "debt")),
        "apr": _num(_account_value(acc, "apr_percent", "apr")),
        "statement_day": _account_value(acc, "statement_day", default=None),
        "due_day": _account_value(acc, "due_day", default=None),
        "status": status,
    }


def calculate_emi(principal, annual_rate, months):
    """EMI (gốc + lãi) theo dư nợ giảm dần."""
    principal = _num(principal)
    annual_rate = _num(annual_rate)
    try:
        months = int(months)
    except (TypeError, ValueError):
        return 0
    if principal <= 0 or months <= 0 or annual_rate < 0:
        return 0
    r = annual_rate / 1200
    if r == 0:
        return round(principal / months)
    f = (1 + r) ** months
    return round(principal * r * f / (f - 1))


def simulate_min_payment_trap(debt, apr_percent, min_rate=MIN_PAYMENT_RATE,
                              floor=MIN_PAYMENT_FLOOR, max_months=MAX_SIM_MONTHS):
    """
    Cách 1: chỉ trả tối thiểu mỗi tháng. Do mất miễn lãi, lãi tính trên TOÀN BỘ dư nợ.
    Mỗi tháng: nợ += nợ*APR/12; trả = max(5% nợ, floor), tối đa bằng dư nợ.
    """
    debt = _num(debt)
    if apr_percent is None or str(apr_percent).strip() == "":
        apr = DEFAULT_CARD_APR
    else:
        apr = max(0.0, _num(apr_percent, DEFAULT_CARD_APR))
    monthly_rate = apr / 1200
    if debt <= 0:
        return {"months": 0, "total_interest": 0, "total_paid": 0, "never_paid_off": False,
                "first_payment": 0, "apr_used": apr}

    balance = debt
    total_interest = 0.0
    total_paid = 0.0
    first_payment = None
    months = 0
    while balance > 0.5 and months < max_months:
        months += 1
        interest = balance * monthly_rate
        balance += interest
        total_interest += interest
        pay = min(balance, max(balance * min_rate, floor))
        if first_payment is None:
            first_payment = pay
        balance -= pay
        total_paid += pay

    return {
        "months": months,
        "total_interest": _round_money(total_interest),
        "total_paid": _round_money(total_paid),
        "never_paid_off": balance > 0.5,
        "first_payment": _round_money(first_payment or 0),
        "apr_used": apr,
    }


def analyze_credit_cards(credit_accounts):
    """
    Nhóm kết quả 2: từng thẻ -> tỷ lệ sử dụng + so sánh 2 kịch bản trả nợ.
    Trả về {"cards": [...], "totals": {...}}.
    """
    cards = []
    total_debt = total_limit = total_min_payment = 0.0
    total_trap_interest = 0

    for raw in credit_accounts or []:
        acc = _normalize_account(raw)
        if acc["status"] not in ("ACTIVE", ""):
            continue

        is_installment = acc["type"] == "INSTALLMENT"
        utilization = (acc["debt"] / acc["limit"]) if (not is_installment and acc["limit"] > 0) else 0.0
        over = (not is_installment) and (utilization > UTILIZATION_WARN)
        if is_installment:
            min_payment = calculate_emi(acc["debt"], acc["apr"], INSTALLMENT_ASSUMED_MONTHS) if acc["debt"] > 0 else 0
            emi_total = (acc["debt"] if acc["apr"] == 0 else min_payment * INSTALLMENT_ASSUMED_MONTHS) if acc["debt"] > 0 else 0
            trap = {
                "months": INSTALLMENT_ASSUMED_MONTHS if acc["debt"] > 0 else 0,
                "total_interest": max(0, _round_money(emi_total - acc["debt"])),
                "total_paid": _round_money(emi_total),
                "never_paid_off": False,
                "first_payment": _round_money(min_payment),
                "apr_used": acc["apr"],
            }
        else:
            min_payment = max(acc["debt"] * MIN_PAYMENT_RATE, MIN_PAYMENT_FLOOR) if acc["debt"] > 0 else 0
            min_payment = min(min_payment, acc["debt"]) if acc["debt"] > 0 else 0
            trap = simulate_min_payment_trap(acc["debt"], acc["apr"])
        safe_debt_for_30 = acc["limit"] * UTILIZATION_WARN
        to_pay_down = max(0, acc["debt"] - safe_debt_for_30)

        if acc["debt"] <= 0:
            warning = "Khoản vay/thẻ chưa phát sinh dư nợ."
        elif is_installment:
            warning = f"Khoản trả góp cố định ~{_round_money(min_payment):,}đ/tháng (kỳ hạn ước tính {INSTALLMENT_ASSUMED_MONTHS} tháng)."
        elif over:
            warning = (f"Bạn đang dùng {utilization*100:.1f}% hạn mức, vượt ngưỡng an toàn 30%. "
                       f"Nên trả bớt ít nhất {_round_money(to_pay_down):,}đ để không bị kéo tụt điểm tín dụng.")
        else:
            warning = f"Tỷ lệ sử dụng {utilization*100:.1f}% hạn mức, đang trong ngưỡng an toàn (≤ 30%)."

        cards.append({
            "id": acc["id"],
            "name": acc["name"],
            "type": acc["type"],
            "limit": _round_money(acc["limit"]),
            "debt": _round_money(acc["debt"]),
            "apr": acc["apr"],
            "statement_day": acc["statement_day"],
            "due_day": acc["due_day"],
            "utilization": round(utilization * 100, 1),
            "over_threshold": over,
            "level": "danger" if utilization > 0.7 else ("warning" if over else "safe"),
            "min_payment": _round_money(min_payment),
            "warning": warning,
            "scenario_min": {
                "label": "Trả góp đều hàng tháng" if is_installment else "Chỉ trả tối thiểu 5%/tháng",
                "months": trap["months"],
                "never_paid_off": trap["never_paid_off"],
                "total_interest": trap["total_interest"],
                "total_paid": trap["total_paid"],
                "first_payment": trap["first_payment"],
                "apr_used": trap["apr_used"],
            },
            "scenario_full": {
                "label": "Trả dứt điểm 100% trước ngày đến hạn",
                "months": 1 if acc["debt"] > 0 else 0,
                "total_interest": 0,
                "total_paid": _round_money(acc["debt"]),
            },
            "extra_interest_vs_full": trap["total_interest"],
        })

        total_debt += acc["debt"]
        if not is_installment:
            total_limit += acc["limit"]
        total_min_payment += min_payment
        total_trap_interest += trap["total_interest"]

    revolving_debt = sum(c["debt"] for c in cards if c["type"] != "INSTALLMENT")
    overall_util = revolving_debt / total_limit if total_limit > 0 else 0.0
    return {
        "cards": cards,
        "totals": {
            "debt": _round_money(total_debt),
            "limit": _round_money(total_limit),
            "utilization": round(overall_util * 100, 1),
            "monthly_min_payment": _round_money(total_min_payment),
            "trap_interest": total_trap_interest,
        },
    }


def monthly_debt_obligation(credit_accounts):
    """Tổng tiền phải trả nợ hàng tháng: thẻ = trả tối thiểu 5%, trả góp = EMI giả định còn 12 tháng."""
    total = 0.0
    for raw in credit_accounts or []:
        acc = _normalize_account(raw)
        if acc["status"] not in ("ACTIVE", "") or acc["debt"] <= 0:
            continue
        if acc["type"] == "INSTALLMENT":
            total += calculate_emi(acc["debt"], acc["apr"], INSTALLMENT_ASSUMED_MONTHS)
        else:
            total += min(acc["debt"], max(acc["debt"] * MIN_PAYMENT_RATE, MIN_PAYMENT_FLOOR))
    return total


# ---------------------------------------------------------------------------
# Thống kê dòng tiền từ giao dịch
# ---------------------------------------------------------------------------
def _cashflow_stats(transactions):
    months = set()
    income_by_month = defaultdict(float)
    expense_by_month = defaultdict(float)       # chi tiêu thật (không tiết kiệm, không nội bộ)
    savings_by_month = defaultdict(float)
    needs_by_month = defaultdict(float)
    wants_by_month = defaultdict(float)
    category_month = defaultdict(float)
    night_by_month = defaultdict(int)
    bill_months = {g: set() for g in BILL_GROUPS}
    subscription_months = set()

    for t in transactions or []:
        m = _month_key(t.get("timestamp"))
        if not m:
            continue
        months.add(m)
        amount = _num(t.get("amount"))

        if t.get("type") == "INFLOW":
            if _is_income_inflow(t):
                income_by_month[m] += amount
            continue
        if t.get("type") != "OUTFLOW" or _is_internal_transfer(t):
            continue

        bucket = (t.get("ai_bucket") or t.get("bucket") or "").upper()
        if bucket == "SAVINGS":
            savings_by_month[m] += amount
        else:
            expense_by_month[m] += amount
            if bucket == "NEEDS":
                needs_by_month[m] += amount
            elif bucket == "WANTS":
                wants_by_month[m] += amount
            category_month[(t.get("ai_category") or "Khác", m)] += amount

        if t.get("is_night_spending"):
            h = _hour(t.get("timestamp"))
            if h is None or h >= 22 or h < 4:
                night_by_month[m] += 1

        desc = _ascii_upper(t.get("description"))
        for group, kws in BILL_GROUPS.items():
            if any(k in desc for k in kws):
                bill_months[group].add(m)
        if t.get("is_subscription"):
            subscription_months.add(m)

    if subscription_months:
        bill_months["Subscription"] = subscription_months

    n = max(len(months), 1)
    return {
        "months": sorted(months),
        "n": n,
        "avg_income": sum(income_by_month.values()) / n,
        "income_months": len([m for m in months if income_by_month.get(m, 0) > 0]),
        "avg_expense": sum(expense_by_month.values()) / n,
        "avg_savings": sum(savings_by_month.values()) / n,
        "avg_needs": sum(needs_by_month.values()) / n,
        "avg_wants": sum(wants_by_month.values()) / n,
        "category_month": category_month,
        "night_by_month": night_by_month,
        "bill_months": bill_months,
    }


# ---------------------------------------------------------------------------
# 1. Chấm điểm 5 tiêu chí
# ---------------------------------------------------------------------------
def _component(key, name, pct, note, extra=None):
    pct = _clamp(pct)
    weight = WEIGHTS[key]
    max_points = weight * SCORE_RANGE
    points = max_points * pct
    item = {
        "key": key,
        "name": name,
        "weight": int(round(weight * 100)),
        "percent": round(pct * 100),
        "points": round(points, 1),
        "max_points": round(max_points, 1),
        "lost_points": round(max_points - points, 1),
        "level": "good" if pct >= 0.75 else ("mid" if pct >= 0.5 else "bad"),
        "note": note,
    }
    if extra:
        item.update(extra)
    return item


def compute_cashflow_credit_score(transactions, monthly_income, credit_accounts=None,
                                  category_budgets=None):
    """
    Điểm = 300 + 550 * (tổng điểm 5 tiêu chí theo trọng số / 100).
    Trả về dict: score, grade (A-E), rating, components[5], dti...
    """
    monthly_income = _num(monthly_income)
    stats = _cashflow_stats(transactions)
    n = stats["n"]
    has_txn = bool(stats["months"])

    # --- Tiêu chí 1: Độ ổn định thu nhập (25%) ---
    if monthly_income > 0 and has_txn:
        coverage = _clamp(stats["avg_income"] / monthly_income)
        regularity = stats["income_months"] / n
        pct1 = 0.6 * coverage + 0.4 * regularity
        note1 = (f"Thu nhập ghi nhận trung bình {_round_money(stats['avg_income']):,}đ/tháng "
                 f"({coverage*100:.0f}% mức khai báo), có lương {stats['income_months']}/{n} tháng.")
    else:
        pct1 = 0.0
        note1 = "Chưa có thu nhập khai báo hoặc chưa có giao dịch để đối chiếu."
    c1 = _component("income_stability", "Độ ổn định thu nhập", pct1, note1)

    # --- Tiêu chí 2: DTI (25%) ---
    accounts = analyze_credit_cards(credit_accounts)
    debt_payment = monthly_debt_obligation(credit_accounts)
    util = accounts["totals"]["utilization"] / 100
    util_penalty = 0.0
    if util > UTILIZATION_WARN:
        util_penalty = min(0.4, 0.4 * (util - UTILIZATION_WARN) / 0.7)
    if monthly_income <= 0:
        dti = 1.0 if debt_payment > 0 else 0.0
        pct2 = 0.0
        dti_state = "chưa có thu nhập khai báo"
    else:
        dti = debt_payment / monthly_income
        if dti <= DTI_SAFE:
            dti_pct = 1.0 - 0.2 * (dti / DTI_SAFE)                         # 100% -> 80%
        elif dti <= DTI_WARN:
            dti_pct = 0.8 - 0.4 * ((dti - DTI_SAFE) / (DTI_WARN - DTI_SAFE))  # 80% -> 40%
        else:
            dti_pct = max(0.0, 0.4 - 0.4 * ((dti - DTI_WARN) / 0.3))        # 40% -> 0%
        pct2 = _clamp(dti_pct - util_penalty)
        if dti > DTI_WARN:
            dti_state = "quá tải (> 50%)"
        elif dti > DTI_SAFE:
            dti_state = "cảnh báo (35%-50%)"
        else:
            dti_state = "an toàn (< 35%)"
    note2 = (f"DTI {dti*100:.1f}% - {dti_state}. Trả nợ hàng tháng ước tính {_round_money(debt_payment):,}đ.")
    if util_penalty > 0:
        note2 += f" Dùng {util*100:.1f}% tổng hạn mức thẻ (trên 30%) bị trừ thêm {util_penalty*100:.0f}% điểm tiêu chí."
    c2 = _component("dti", "Tỷ lệ nợ / thu nhập (DTI)", pct2, note2,
                    {"dti_ratio": round(dti * 100, 1), "utilization": round(util * 100, 1)})

    # --- Tiêu chí 3: Kỷ luật thanh toán hóa đơn (20%) ---
    bill_months = stats["bill_months"]
    present = {g: ms for g, ms in bill_months.items() if ms}
    if present and has_txn:
        scores = []
        for g, ms in present.items():
            scores.append(len(ms & set(stats["months"])) / n)
        pct3 = sum(scores) / len(scores)
        missed = [g for g, ms in present.items() if len(ms) < n]
        note3 = (f"Theo dõi {len(present)} khoản định kỳ ({', '.join(present)}), "
                 f"đóng đều {pct3*100:.0f}% số tháng.")
        if missed:
            note3 += f" Có tháng bị ngắt quãng: {', '.join(missed)}."
    else:
        pct3 = 0.0
        note3 = "Chưa thấy chi tiêu định kỳ (tiền nhà, điện nước, viễn thông, subscription)."
    c3 = _component("bill_discipline", "Kỷ luật thanh toán hóa đơn", pct3, note3)

    # --- Tiêu chí 4: Đệm tiết kiệm & dòng tiền ròng (15%) ---
    if has_txn and stats["avg_expense"] > 0:
        net = stats["avg_income"] - stats["avg_expense"] - stats["avg_savings"]
        buffer_amount = stats["avg_savings"] + max(net, 0)
        ratio = buffer_amount / stats["avg_expense"]
        pct4 = _clamp(ratio / 0.4)  # đệm >= 40% chi tiêu tháng -> điểm tối đa
        note4 = (f"Tiết kiệm {_round_money(stats['avg_savings']):,}đ + dư ròng {_round_money(max(net,0)):,}đ/tháng "
                 f"= {ratio*100:.0f}% chi tiêu tháng (mục tiêu 40%).")
        if net < 0:
            note4 += " Dòng tiền ròng đang âm."
    elif has_txn and (stats["avg_savings"] > 0 or stats["avg_income"] > 0):
        pct4 = 1.0
        note4 = "Chưa phát sinh chi tiêu ngoài tiết kiệm, đệm dự phòng rất tốt."
    else:
        pct4 = 0.0
        note4 = "Chưa đủ dữ liệu chi tiêu để tính đệm tiết kiệm."
    c4 = _component("savings_buffer", "Đệm tiết kiệm & dòng tiền ròng", pct4, note4)

    # --- Tiêu chí 5: Hành vi chi tiêu rủi ro (15%) ---
    night_avg = sum(stats["night_by_month"].values()) / n
    night_penalty = min(NIGHT_PENALTY_CAP, night_avg * NIGHT_PENALTY_PER_TXN)
    over_count = evaluated = 0
    budgets = category_budgets or {}
    if budgets:
        for (cat, _m), spent in stats["category_month"].items():
            limit = _num(budgets.get(cat))
            if limit > 0:
                evaluated += 1
                if spent > limit:
                    over_count += 1
    over_rate = over_count / evaluated if evaluated else 0.0
    over_penalty = 0.5 * over_rate
    pct5 = _clamp(1.0 - night_penalty - over_penalty) if has_txn else 0.0
    note5 = (f"{night_avg:.1f} giao dịch bốc đồng 22h-04h/tháng (trừ {night_penalty*100:.0f}%); "
             f"vượt trần danh mục {over_count}/{evaluated} lượt (trừ {over_penalty*100:.0f}%).")
    c5 = _component("risky_behavior", "Hành vi chi tiêu rủi ro", pct5, note5)

    components = [c1, c2, c3, c4, c5]
    weighted_pct = sum(c["percent"] / 100 * WEIGHTS[c["key"]] for c in components)
    score = int(round(SCORE_MIN + SCORE_RANGE * weighted_pct))
    score = max(SCORE_MIN, min(SCORE_MAX, score))
    grade, label = get_rating(score)

    return {
        "score": score,
        "grade": grade,
        "rating": label,
        "cic_rank": grade,
        "weighted_percent": round(weighted_pct * 100, 1),
        "components": components,
        "dti_ratio": round(dti * 100, 1),
        "monthly_debt_payment": _round_money(debt_payment),
        "monthly_income": _round_money(monthly_income),
        "avg_expense": _round_money(stats["avg_expense"]),
        "avg_savings": _round_money(stats["avg_savings"]),
        "avg_needs": _round_money(stats["avg_needs"]),
        "avg_wants": _round_money(stats["avg_wants"]),
        "months_observed": n if has_txn else 0,
    }


# ---------------------------------------------------------------------------
# 3. What-If khoản vay / trả góp
# ---------------------------------------------------------------------------
def _budget_split(monthly_income, budget_ratio):
    ratio = budget_ratio or {}
    needs = _num(ratio.get("needs"), 50)
    wants = _num(ratio.get("wants"), 30)
    savings = _num(ratio.get("savings"), 20)
    return {
        "needs": monthly_income * needs / 100,
        "wants": monthly_income * wants / 100,
        "savings": monthly_income * savings / 100,
        "needs_pct": needs, "wants_pct": wants, "savings_pct": savings,
    }


def simulate_loan(principal, months, annual_rate, monthly_income, existing_monthly_debt=0,
                  budget_ratio=None, avg_needs=0, avg_wants=0):
    """Chỉ tính thử, không lưu gì."""
    principal = _num(principal)
    annual_rate = _num(annual_rate)
    monthly_income = _num(monthly_income)
    existing = _num(existing_monthly_debt)
    try:
        months = int(months)
    except (TypeError, ValueError):
        months = 0

    if principal <= 0 or months <= 0 or annual_rate < 0:
        raise ValueError("Số tiền vay, kỳ hạn phải lớn hơn 0 và lãi suất không âm.")
    if monthly_income <= 0:
        raise ValueError("Chưa có thu nhập hợp lệ để tính DTI.")

    emi = calculate_emi(principal, annual_rate, months)
    if annual_rate == 0:
        total_payment = principal
        total_interest = 0
    else:
        total_payment = emi * months
        total_interest = max(0, total_payment - principal)

    dti_before = existing / monthly_income
    dti_after = (existing + emi) / monthly_income

    split = _budget_split(monthly_income, budget_ratio)
    needs_actual = _num(avg_needs)
    wants_actual = _num(avg_wants)

    free_after = monthly_income - needs_actual - wants_actual - existing - emi
    free_after_cut_wants = monthly_income - needs_actual - existing - emi
    savings_target = split["savings"]

    issues = []
    eats_needs = free_after_cut_wants < 0
    squeezes_savings = (not eats_needs) and free_after < savings_target
    if eats_needs:
        issues.append(f"Ngay cả khi cắt hết chi tiêu Mong muốn, thu nhập vẫn thiếu {_round_money(-free_after_cut_wants):,}đ/tháng cho rổ Thiết yếu.")
    elif free_after < 0:
        issues.append(f"Phải cắt khoảng {_round_money(-free_after):,}đ chi tiêu Mong muốn mỗi tháng để kịp trả góp.")
    if squeezes_savings and free_after >= 0:
        issues.append(f"Tiền dư chỉ còn {_round_money(free_after):,}đ, thấp hơn mục tiêu tiết kiệm {_round_money(savings_target):,}đ/tháng.")

    if dti_after > LOAN_DTI_LIMIT or eats_needs or free_after_cut_wants < 0:
        level, verdict = "danger", "Không khuyến nghị vay"
        if dti_after > DTI_WARN:
            advice = (f"DTI vọt lên {dti_after*100:.1f}% (quá tải nợ trên 50%). "
                      "Không nên vay; hãy giảm số tiền, kéo dài kỳ hạn hoặc tích lũy thêm trước.")
        else:
            advice = (f"DTI {dti_after*100:.1f}% vượt ngưỡng 45% hoặc dòng tiền âm - nguy cơ mất khả năng trả nợ. "
                      "Hãy giảm số vay hoặc tích lũy thêm.")
    elif dti_after > LOAN_DTI_SAFE or squeezes_savings:
        level, verdict = "warning", "Cần cân nhắc - cắt rò rỉ chi tiêu trước"
        advice = ("Khoản vay làm DTI tăng lên mức cảnh báo hoặc ép giảm tiết kiệm. "
                  "Nên cắt các khoản chi bốc đồng/subscription không cần thiết hoặc tích lũy thêm trước khi vay.")
    else:
        level, verdict = "safe", "Khả thi / An toàn"
        advice = "DTI vẫn dưới 35% và ngân sách cân đối được. Có thể vay, vẫn nên trả đúng hạn."

    max_safe_emi = max(0, _round_money(monthly_income * LOAN_DTI_SAFE - existing))

    return {
        "principal": _round_money(principal),
        "months": months,
        "annual_rate": annual_rate,
        "emi": emi,
        "total_payment": _round_money(total_payment),
        "total_interest": _round_money(total_interest),
        "dti_before": round(dti_before * 100, 1),
        "dti_after": round(dti_after * 100, 1),
        "level": level,
        "verdict": verdict,
        "advice": advice,
        "issues": issues,
        "max_safe_emi": max_safe_emi,
        "budget": {
            "needs_budget": _round_money(split["needs"]),
            "wants_budget": _round_money(split["wants"]),
            "savings_target": _round_money(savings_target),
            "needs_actual": _round_money(needs_actual),
            "wants_actual": _round_money(wants_actual),
            "free_after_loan": _round_money(free_after),
            "eats_needs": eats_needs,
            "squeezes_savings": bool(squeezes_savings),
        },
    }


# ---------------------------------------------------------------------------
# Gói tổng hợp cho trang /credit, dashboard và chatbot
# ---------------------------------------------------------------------------
def compute_credit_profile(user=None, transactions=None, health_data=None, credit_accounts=None):
    user = user or {}
    income = _num(user.get("monthly_income"))
    budgets = user.get("category_budgets") or user.get("category_limits") or {}
    score = compute_cashflow_credit_score(transactions or [], income, credit_accounts, budgets)
    cards = analyze_credit_cards(credit_accounts)

    if score["dti_ratio"] > 35:
        advice = "DTI đang cao, nên trả bớt nợ thẻ trước khi vay thêm."
    elif cards["totals"]["utilization"] > 30:
        advice = "Hãy trả bớt dư nợ thẻ để tỷ lệ sử dụng hạn mức xuống dưới 30%."
    else:
        advice = "Giữ DTI dưới 35% và thanh toán dư nợ thẻ 100% trước ngày đến hạn."

    profile = dict(score)
    profile.update({
        "cards": cards,
        "max_safe_emi": max(0, _round_money(income * LOAN_DTI_SAFE - score["monthly_debt_payment"])),
        "advice": advice,
    })
    return profile


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
def calculate_credit_score(transactions, monthly_income, credit_accounts=None, category_budgets=None):
    result = compute_cashflow_credit_score(transactions, monthly_income, credit_accounts, category_budgets)
    result["expense"] = result["avg_expense"]
    result["income"] = result["monthly_income"]
    return result
