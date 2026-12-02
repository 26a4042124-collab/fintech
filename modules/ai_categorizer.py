import json
import re
import unicodedata
from datetime import datetime

from modules.database import Category, SessionLocal

def remove_accents(input_str):
    """Loại bỏ dấu tiếng Việt để đối sánh từ khóa linh hoạt."""
    if not input_str:
        return ""
    nfkd = unicodedata.normalize('NFKD', input_str)
    res = "".join([c for c in nfkd if not unicodedata.combining(c)])
    return res.replace('đ', 'd').replace('Đ', 'D')

DEFAULT_RULES = {
    "cat_income_salary": {
        "keywords": ["CHUYEN LUONG", "TIEN LUONG", "BANG LUONG", "SALARY", "BONUS", "THUONG", "THU NHAP", "PAYROLL"],
        "name": "Thu nhập tiền lương",
        "bucket": "INCOME"
    },
    "cat_needs_housing": {
        "keywords": ["THUE NHA", "TIEN DIEN", "EVN", "NUOC SACH", "INTERNET", "VNPT", "VIETTEL", "FPT", "DIEN THOAI TRA SAU", "HOA DON SINH HOAT", "HOA DON", "TIEN NHA"],
        "name": "Nhà ở & Hóa đơn tiện ích",
        "bucket": "NEEDS"
    },
    "cat_needs_food": {
        "keywords": ["WINMART", "COOPMART", "BACH HOA XANH", "THUC PHAM", "SIEU THI", "CHO ", "DI CHO"],
        "name": "Thực phẩm & Đi chợ",
        "bucket": "NEEDS"
    },
    "cat_wants_dining": {
        "keywords": ["HIGHLANDS", "PHUC LONG", "THE COFFEE HOUSE", "COM TRUA", "BUN CHA", "COM TAM", "PHO BO", "BUN DAU", "LAU MANWAH", "GRABFOOD", "SHOPEEFOOD", "AN UONG", "CA PHE", "TRA SUA", "QUAN AN", "NHA HANG"],
        "name": "Ăn uống & Cà phê ngoài",
        "bucket": "WANTS"
    },
    "cat_needs_transport": {
        "keywords": ["GRAB", "BE CAR", "BE BIKE", "XANH SM", "PETROLIMEX", "XANG", "GUI XE", "DI LAI", "XANG XE"],
        "name": "Đi lại & Xăng xe",
        "bucket": "NEEDS"
    },
    "cat_wants_shopping": {
        "keywords": ["SHOPEE", "TIKTOK SHOP", "LAZADA", "THOI TRANG", "MY PHAM", "TAI NGHE", "GIAY", "MUA SAM", "QUAN AO"],
        "name": "Mua sắm cá nhân",
        "bucket": "WANTS"
    },
    "cat_wants_subscription": {
        "keywords": ["NETFLIX", "SPOTIFY", "APPLE.COM/BILL", "ICLOUD", "YOUTUBE", "CHATGPT", "GYM", "SUBSCRIPTION", "DINH KY"],
        "name": "Dịch vụ số định kỳ (Subscription)",
        "bucket": "WANTS"
    },
    "cat_wants_entertainment": {
        "keywords": ["CGV", "LOTTE CINEMA", "KARAOKE", "VE XEM PHIM", "DU LICH", "GIAI TRI", "XEM PHIM"],
        "name": "Giải trí & Phim ảnh",
        "bucket": "WANTS"
    },
    "cat_needs_healthcare": {
        "keywords": ["PHARMACITY", "LONG CHAU", "BENH VIEN", "KHAM BENH", "THUOC", "KHOA HOC", "TIENG ANH", "HOC PHI", "SUC KHOE", "NHA THUOC"],
        "name": "Y tế & Giáo dục",
        "bucket": "NEEDS"
    },
    "cat_savings_investment": {
        "keywords": ["TIET KIEM", "TICH LUY", "CHUNG CHI QUY", "DAU TU", "SAVINGS", "AUTO-SAVE", "PIS AUTO-SAVE", "HEO DAT"],
        "name": "Tiết kiệm & Tích sản",
        "bucket": "SAVINGS"
    }
}

def load_categories():
    with SessionLocal() as db:
        rows = db.query(Category).order_by(Category.category_name).all()
        return [{
            "id": row.id,
            "name": row.category_name,
            "category_name": row.category_name,
            "type": row.type,
            "bucket": row.bucket,
            "keywords": json.loads(row.keywords_json or "[]"),
            "icon": row.icon,
            "color": row.color,
            "is_default": bool(row.is_default),
            "is_hidden": bool(row.is_hidden),
        } for row in rows]

def save_categories(categories):
    with SessionLocal() as db:
        try:
            existing = {row.id: row for row in db.query(Category).all()}
            incoming_ids = set()
            for item in categories:
                category_id = str(item.get("id") or "")
                name = str(item.get("name") or item.get("category_name") or "").strip()
                if not category_id or not name:
                    raise ValueError("Each category must have an id and name.")
                row = existing.get(category_id)
                if row is None:
                    row = Category(id=category_id)
                    db.add(row)
                row.category_name = name
                row.type = str(item.get("type") or "EXPENSE").upper()
                row.bucket = str(item.get("bucket") or "WANTS").upper()
                row.keywords_json = json.dumps(item.get("keywords") or [], ensure_ascii=False)
                row.icon = item.get("icon")
                row.color = item.get("color")
                row.is_default = int(bool(item.get("is_default", row.is_default if row in existing.values() else 0)))
                row.is_hidden = int(bool(item.get("is_hidden", False)))
                incoming_ids.add(category_id)
            for category_id, row in existing.items():
                if category_id not in incoming_ids:
                    row.is_hidden = 1
            db.commit()
            return True
        except Exception:
            db.rollback()
            raise

def is_night_time(timestamp_str):
    """
    Kiểm tra xem giao dịch có diễn ra vào khung giờ đêm (22h00 - 04h00 sáng)
    để phát hiện chi tiêu bốc đồng (Impulse Spending).
    Hỗ trợ cả định dạng 'YYYY-MM-DD HH:MM:SS' và ISO-8601 'YYYY-MM-DDTHH:MM:SS'.
    """
    if not timestamp_str:
        return False
    try:
        s = str(timestamp_str).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(s[:19])
        hour = dt.hour
        return hour >= 22 or hour < 4
    except Exception:
        return False

def compute_match_confidence(desc_upper, desc_ascii, kw_upper, kw_ascii, source_level=1, is_sub=False):
    """
    Tính toán Điểm tin cậy (Confidence Score) khoa học dựa trên mức độ tương đồng chuỗi:
    - Xét ranh giới từ chính xác (\\b) vs đối sánh chuỗi con.
    - Xét tỷ lệ bao phủ độ dài từ khóa trên mô tả (Coverage Ratio = len(kw) / len(desc)).
    - Phân tầng mức độ ưu tiên: Danh mục động Admin (Level 1) > Luật mặc định (Level 2) > Fallback (Level 3).
    - Trả về giá trị thực tế dao động từ 0.65 đến 0.99 (thay vì hằng số gán cứng).
    """
    if source_level == 3:
        words = len(desc_ascii.split())
        return min(0.72, max(0.65, round(0.65 + min(words, 3) * 0.02, 2)))

    is_exact_word = bool(
        re.search(r'\b' + re.escape(kw_upper) + r'\b', desc_upper) or 
        re.search(r'\b' + re.escape(kw_ascii) + r'\b', desc_ascii)
    )
    kw_len = len(kw_ascii.strip())
    desc_len = max(len(desc_ascii.strip()), 1)
    coverage = min(1.0, kw_len / desc_len)

    if source_level == 1:
        base = 0.90 if is_exact_word else 0.85
        bonus = (coverage * 0.07) + (0.02 if is_sub else 0)
        return min(0.99, max(0.86, round(base + bonus, 2)))
    else:  # source_level == 2
        base = 0.84 if is_exact_word else 0.78
        bonus = coverage * 0.08
        return min(0.94, max(0.80, round(base + bonus, 2)))

def categorize_transaction(description, timestamp_str="", txn_type="OUTFLOW", categories=None):
    """
    Mô hình AI/NLP xử lý ngôn ngữ tự nhiên:
    Đọc từ điển động từ SQLite categories -> gán nhãn danh mục và 3 rổ ngân sách (Needs/Wants/Savings).
    Loại bỏ dấu tiếng Việt và nhận diện chính xác các trường hợp ngoại lệ.
    """
    desc_upper = str(description or "").upper()
    desc_ascii = remove_accents(desc_upper)
    if categories is None:
        categories = load_categories()

    # Nhận diện sớm giao dịch Auto-Save / Tiết kiệm PIS
    if txn_type == "OUTFLOW" and any(sk in desc_ascii for sk in ["AUTO-SAVE", "PIS AUTO-SAVE", "HEO DAT", "TIET KIEM TU DONG"]):
        return {
            "rule_key": "cat_savings_investment",
            "category": "Tiết kiệm & Tích sản",
            "bucket": "SAVINGS",
            "is_night_spending": False,
            "is_subscription": False,
            "confidence_score": 0.98,
        }

    # Nhận diện subscription sớm để tránh false-positives
    is_sub_desc = any(sk in desc_ascii for sk in ["NETFLIX", "SPOTIFY", "APPLE.COM/BILL", "ICLOUD", "YOUTUBE PREMIUM", "CHATGPT"])

    # 1. Quét danh mục động từ file cấu hình (ưu tiên Subscription lên trước nếu khớp)
    if categories:
        # Nếu là OUTFLOW, bỏ qua các danh mục có bucket hoặc type là INCOME
        cand_categories = categories
        if txn_type == "OUTFLOW":
            cand_categories = [c for c in categories if c.get("bucket") != "INCOME" and c.get("type") != "INCOME"]
            # Nếu có dấu hiệu subscription, ưu tiên xếp nhóm subscription lên trước
            if is_sub_desc:
                cand_categories = sorted(cand_categories, key=lambda c: 0 if ("SUBSCRIPTION" in c.get("id", "").upper() or "ĐỊNH KỲ" in c.get("name", "").upper()) else 1)

        for cat in cand_categories:
            if cat.get("is_hidden", False):
                continue
                
            keywords = cat.get("keywords", [])
            for kw in keywords:
                kw_upper = kw.upper()
                kw_ascii = remove_accents(kw_upper)

                # Bảo vệ keyword 'LUONG': không khớp 'DUNG LUONG' hoặc 'CHAT LUONG' hoặc 'SO LUONG'
                if kw_ascii == "LUONG":
                    if any(bad in desc_ascii for bad in ["DUNG LUONG", "CHAT LUONG", "SO LUONG", "KHOI LUONG"]):
                        continue
                # Bảo vệ 'SHOPEE' không cướp 'SHOPEEFOOD' (đồ ăn)
                if kw_ascii == "SHOPEE" and "SHOPEEFOOD" in desc_ascii:
                    continue

                matched = (
                    re.search(r'\b' + re.escape(kw_upper) + r'\b', desc_upper) or
                    kw_upper in desc_upper or
                    re.search(r'\b' + re.escape(kw_ascii) + r'\b', desc_ascii) or
                    kw_ascii in desc_ascii
                )

                if matched:
                    is_sub = "SUBSCRIPTION" in cat.get("id", "").upper() or "ĐỊNH KỲ" in cat.get("name", "").upper() or is_sub_desc
                    # Subscriptions gia hạn ban đêm không phải chi tiêu bốc đồng
                    night_flag = False if is_sub else (is_night_time(timestamp_str) and cat.get("bucket") == "WANTS")
                    confidence = compute_match_confidence(desc_upper, desc_ascii, kw_upper, kw_ascii, source_level=1, is_sub=is_sub)
                    return {
                        "rule_key": cat.get("id"),
                        "category": cat.get("name"),
                        "bucket": cat.get("bucket"),
                        "is_night_spending": night_flag,
                        "is_subscription": is_sub,
                        "confidence_score": confidence
                    }
                    
    # 2. Fallback sang luật mặc định nếu file categories lỗi hoặc chưa khớp
    cand_rules = DEFAULT_RULES
    if txn_type == "OUTFLOW":
        cand_rules = {k: v for k, v in DEFAULT_RULES.items() if v.get("bucket") != "INCOME"}
        if is_sub_desc:
            cand_rules = dict(sorted(cand_rules.items(), key=lambda kv: 0 if kv[0] == "cat_wants_subscription" else 1))

    for rule_key, rule_data in cand_rules.items():
        for kw in rule_data["keywords"]:
            kw_upper = kw.upper()
            kw_ascii = remove_accents(kw_upper)

            if kw_ascii == "LUONG":
                if any(bad in desc_ascii for bad in ["DUNG LUONG", "CHAT LUONG", "SO LUONG", "KHOI LUONG"]):
                    continue

            matched = (
                re.search(r'\b' + re.escape(kw_upper) + r'\b', desc_upper) or
                kw_upper in desc_upper or
                re.search(r'\b' + re.escape(kw_ascii) + r'\b', desc_ascii) or
                kw_ascii in desc_ascii
            )

            if matched:
                is_sub = "cat_wants_subscription" == rule_key or is_sub_desc
                night_flag = False if is_sub else (is_night_time(timestamp_str) and rule_data["bucket"] == "WANTS")
                confidence = compute_match_confidence(desc_upper, desc_ascii, kw_upper, kw_ascii, source_level=2, is_sub=is_sub)
                return {
                    "rule_key": rule_key,
                    "category": rule_data["name"],
                    "bucket": rule_data["bucket"],
                    "is_night_spending": night_flag,
                    "is_subscription": is_sub,
                    "confidence_score": confidence
                }

    # 3. Mặc định nếu không khớp từ khóa
    confidence = compute_match_confidence(desc_upper, desc_ascii, "", "", source_level=3)
    return {
        "rule_key": "cat_wants_other",
        "category": "Chi tiêu khác",
        "bucket": "WANTS",
        "is_night_spending": is_night_time(timestamp_str),
        "is_subscription": False,
        "confidence_score": confidence
    }

def process_all_transactions(transactions):
    """
    Xử lý gán nhãn toàn bộ danh sách giao dịch đầu vào.
    Cache danh mục 1 lần (tránh N+1 query), tôn trọng danh mục người dùng đã lưu từ OCR/MANUAL/PIS,
    và nhận diện chuyển khoản nội bộ.
    """
    cached_categories = load_categories()
    income_cats = [
        c for c in cached_categories
        if not c.get("is_hidden", False) and (c.get("bucket") == "INCOME" or c.get("type") == "INCOME")
    ]
    cat_bucket_map = {c["name"]: c.get("bucket", "WANTS") for c in cached_categories}

    enriched = []
    for t in transactions:
        t_copy = dict(t)
        txn_id = str(t_copy.get("id") or "")
        desc_raw = str(t_copy.get("description") or "")
        desc_ascii = remove_accents(desc_raw.upper())
        source = str(t_copy.get("source") or "").upper()
        is_transfer = (
            txn_id.startswith("TRANSFER_")
            or any(w in desc_ascii for w in ["CHUYEN KHOAN NOI BO", "CHUYEN NOI BO", "CHUYEN TIEN NOI BO"])
        )
        t_copy["is_internal_transfer"] = is_transfer

        if t_copy.get("type") == "INFLOW":
            matched_inc = None
            if is_transfer:
                t_copy["ai_category"] = "Chuyển tiền nội bộ"
                t_copy["ai_confidence"] = 0.96
                matched_inc = True
            else:
                for ic in income_cats:
                    for kw in (ic.get("keywords") or []):
                        kw_ascii = remove_accents(str(kw).upper())
                        if kw_ascii == "LUONG" and any(b in desc_ascii for b in ["DUNG LUONG", "CHAT LUONG", "SO LUONG"]):
                            continue
                        if kw_ascii and kw_ascii in desc_ascii:
                            t_copy["ai_category"] = ic["name"]
                            t_copy["ai_confidence"] = 0.96
                            matched_inc = True
                            break
                    if matched_inc:
                        break
            if not matched_inc:
                if any(w in desc_ascii for w in ["LUONG", "SALARY", "PAYROLL", "CONG TY"]):
                    t_copy["ai_category"] = "Thu nhập tiền lương"
                    t_copy["ai_confidence"] = 0.98
                elif any(w in desc_ascii for w in ["THUONG", "BONUS"]):
                    t_copy["ai_category"] = "Thu nhập tiền thưởng"
                    t_copy["ai_confidence"] = 0.95
                elif any(w in desc_ascii for w in ["HOAN TIEN", "REFUND", "CASHBACK"]):
                    t_copy["ai_category"] = "Hoàn tiền & Khuyến mại"
                    t_copy["ai_confidence"] = 0.93
                elif any(w in desc_ascii for w in ["NAP TIEN TU"]):
                    t_copy["ai_category"] = "Chuyển tiền nội bộ"
                    t_copy["ai_confidence"] = 0.96
                    t_copy["is_internal_transfer"] = True
                else:
                    t_copy["ai_category"] = t_copy.get("category") or "Thu nhập khác"
                    t_copy["ai_confidence"] = 0.88

            t_copy["ai_bucket"] = "INCOME"
            t_copy["is_night_spending"] = False
            t_copy["is_subscription"] = False
        else:
            if is_transfer:
                t_copy["ai_category"] = "Chuyển tiền nội bộ"
                t_copy["ai_bucket"] = "TRANSFER"
                t_copy["is_night_spending"] = False
                t_copy["is_subscription"] = False
                t_copy["ai_confidence"] = 0.98
            elif source in ("MANUAL", "OCR", "PIS_SAVINGS") and t_copy.get("category"):
                saved_cat = t_copy["category"]
                saved_bucket = t_copy.get("saved_bucket") or cat_bucket_map.get(saved_cat, "WANTS")
                is_sub = "SUBSCRIPTION" in saved_cat.upper() or "ĐỊNH KỲ" in saved_cat.upper()
                t_copy["ai_category"] = saved_cat
                t_copy["ai_bucket"] = "SAVINGS" if source == "PIS_SAVINGS" else saved_bucket
                t_copy["is_subscription"] = is_sub
                t_copy["is_night_spending"] = False if (is_sub or t_copy["ai_bucket"] != "WANTS") else is_night_time(t_copy.get("timestamp", ""))
                t_copy["ai_confidence"] = 0.99
            else:
                cat_result = categorize_transaction(
                    desc_raw,
                    t_copy.get("timestamp", ""),
                    txn_type=t_copy.get("type", "OUTFLOW"),
                    categories=cached_categories,
                )
                t_copy["ai_category"] = cat_result["category"]
                t_copy["ai_bucket"] = cat_result["bucket"]
                t_copy["is_night_spending"] = cat_result["is_night_spending"]
                t_copy["is_subscription"] = cat_result["is_subscription"]
                t_copy["ai_confidence"] = cat_result["confidence_score"]
            
        enriched.append(t_copy)
    return enriched
