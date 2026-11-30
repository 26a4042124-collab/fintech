"""
FINLAB - ALTERNATIVE CREDIT SCORING
Chấm điểm tín dụng dựa trên dữ liệu dòng tiền.
Thang điểm: 300 - 850.
"""

from datetime import datetime


def calculate_credit_score(transactions, monthly_income):
    """
    Tính điểm tín dụng thay thế dựa trên:
    - Thu nhập hàng tháng.
    - Chi tiêu hàng tháng.
    - Khả năng duy trì dòng tiền dương.
    """

    try:
        monthly_income = float(monthly_income or 0)
    except (ValueError, TypeError):
        monthly_income = 0

    if monthly_income <= 0:
        return {
            "score": 300,
            "rating": "Chưa đủ dữ liệu",
            "income": 0,
            "expense": 0,
            "savings_rate": 0,
            "expense_ratio": 0,
            "reasons": ["Chưa có thông tin thu nhập hợp lệ."]
        }

    # Xác định số tháng có dữ liệu giao dịch
    observed_months = set()

    for t in transactions:
        timestamp = t.get("timestamp", "")

        try:
            month = datetime.strptime(
                timestamp[:10], "%Y-%m-%d"
            ).strftime("%Y-%m")

            observed_months.add(month)

        except (ValueError, TypeError):
            continue

    number_of_months = max(len(observed_months), 1)

    # Tính tổng thu và chi
    total_income = sum(
        float(t.get("amount", 0) or 0)
        for t in transactions
        if t.get("type") == "INFLOW"
    )

    total_expense = sum(
        float(t.get("amount", 0) or 0)
        for t in transactions
        if t.get("type") == "OUTFLOW"
    )

    # Chi tiêu trung bình tháng
    monthly_expense = total_expense / number_of_months

    # Tỷ lệ chi tiêu so với thu nhập khai báo
    expense_ratio = monthly_expense / monthly_income

    # Tỷ lệ tiền còn lại
    savings_rate = max(0, 1 - expense_ratio)

    # Khởi tạo điểm
    score = 500
    reasons = []

    # 1. Đánh giá khả năng kiểm soát chi tiêu
    if expense_ratio <= 0.5:
        score += 100
        reasons.append("Chi tiêu được kiểm soát tốt.")

    elif expense_ratio <= 0.7:
        score += 60
        reasons.append("Chi tiêu ở mức tương đối hợp lý.")

    elif expense_ratio <= 0.9:
        score += 20
        reasons.append("Chi tiêu đang chiếm tỷ trọng khá cao.")

    else:
        score -= 80
        reasons.append("Chi tiêu gần bằng hoặc vượt thu nhập.")

    # 2. Đánh giá khả năng tích lũy
    if savings_rate >= 0.3:
        score += 100
        reasons.append("Khả năng tích lũy dòng tiền tốt.")

    elif savings_rate >= 0.15:
        score += 60
        reasons.append("Có khả năng duy trì khoản tiết kiệm.")

    elif savings_rate > 0:
        score += 20
        reasons.append("Khả năng tích lũy còn hạn chế.")

    else:
        score -= 50
        reasons.append("Dòng tiền có nguy cơ thâm hụt.")

    # 3. Kiểm tra dữ liệu dòng tiền vào
    if total_income > 0:
        score += 50
        reasons.append("Có ghi nhận giao dịch tiền vào.")

    else:
        reasons.append("Chưa ghi nhận giao dịch tiền vào.")

    # Giới hạn điểm 300 - 850
    score = max(300, min(850, score))

    # Phân loại tín nhiệm
    if score >= 750:
        rating = "Rất tốt"

    elif score >= 700:
        rating = "Tốt"

    elif score >= 650:
        rating = "Khá"

    elif score >= 550:
        rating = "Trung bình"

    else:
        rating = "Rủi ro cao"

    return {
        "score": score,
        "rating": rating,
        "income": monthly_income,
        "expense": round(monthly_expense),
        "savings_rate": round(savings_rate * 100, 2),
        "expense_ratio": round(expense_ratio * 100, 2),
        "reasons": reasons
    }


def calculate_emi(principal, annual_rate, months):
    """
    Tính khoản trả góp hàng tháng theo dư nợ giảm dần.
    """

    principal = float(principal)
    annual_rate = float(annual_rate)
    months = int(months)

    if principal <= 0 or months <= 0 or annual_rate < 0:
        return 0

    monthly_rate = annual_rate / 1200

    if monthly_rate == 0:
        return round(principal / months)

    emi = (
        principal * monthly_rate *
        (1 + monthly_rate) ** months
    ) / (
        (1 + monthly_rate) ** months - 1
    )

    return round(emi)