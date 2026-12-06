"""
Module quét hóa đơn bằng AI Vision (Gemini — google-genai SDK mới) với fallback chuẩn hóa.

Chức năng chính:
- Chuẩn hóa ảnh (xoay EXIF, chuyển RGB, resize giữ tỉ lệ, nén JPEG sạch)
- Gọi Gemini Vision API (google-genai) với JSON schema có cấu trúc
- Chuẩn hóa & ánh xạ danh mục khớp DB FinLab
- Hỗ trợ normalize_and_validate và fallback_scan (cho unit test / tương thích ngược)
"""

import json
import os
import re
import logging
import unicodedata
from datetime import datetime
from typing import Dict, List, Optional, Any
from io import BytesIO

try:
    from PIL import Image, ImageOps, ImageEnhance
except ImportError:
    raise ImportError("Cần cài đặt Pillow: pip install pillow")

# Hỗ trợ SDK mới (google-genai) và giữ tương thích với SDK cũ nếu môi trường cũ còn cài
GEMINI_SDK = None
GEMINI_AVAILABLE = False
try:
    from google import genai as google_genai
    from google.genai import types as google_genai_types
    GEMINI_SDK = "google-genai"
    GEMINI_AVAILABLE = True
except ImportError:
    google_genai = None
    google_genai_types = None
    try:
        import google.generativeai as legacy_genai  # type: ignore
        GEMINI_SDK = "legacy"
        GEMINI_AVAILABLE = True
    except ImportError:
        legacy_genai = None

# Thử import local OCR (optional)
try:
    import pytesseract
    TESSERACT_AVAILABLE = True
except ImportError:
    TESSERACT_AVAILABLE = False

# Cấu hình logging
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Đọc cấu hình từ biến môi trường (có thể được monkeypatch trong unit test)
GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY')
GEMINI_MODEL = os.environ.get('GEMINI_MODEL', 'gemini-3.5-flash-lite')
GEMINI_FALLBACK_MODEL = os.environ.get('GEMINI_FALLBACK_MODEL', 'gemini-3.7-flash')
MAX_IMAGE_SIZE = 1600  # px
JPEG_QUALITY = 88

# Danh sách rổ chi tiêu mặc định (tương thích ngược khi không truyền danh mục từ DB)
DEFAULT_CATEGORIES = [
    'Ăn uống', 'Cà phê', 'Đi lại', 'Mua sắm',
    'Hóa đơn sinh hoạt', 'Giải trí', 'Sức khỏe',
    'Giáo dục', 'Khác'
]

# Mã phương thức thanh toán chuẩn hóa
VALID_PAYMENT_METHODS = (
    'CASH',
    'QR',
    'TRANSFER',
    'CARD',
    'E_WALLET',
    'OTHER_NON_CASH',
    'UNKNOWN',
)

PAYMENT_METHOD_LABELS = {
    'CASH': 'Tiền mặt',
    'QR': 'Thanh toán QR',
    'TRANSFER': 'Chuyển khoản ngân hàng',
    'CARD': 'Thẻ ngân hàng / POS',
    'E_WALLET': 'Ví điện tử',
    'OTHER_NON_CASH': 'Không dùng tiền mặt',
    'UNKNOWN': 'Không xác định',
}

_NON_PAYMENT_QR_HINTS = (
    'XUAT HOA DON', 'HOA DON DIEN TU', 'XUATHOADON', 'CUNG CAP THONG TIN',
    'TAI APP', 'APP THANH VIEN', 'CHIA SE Y KIEN', 'KHAO SAT', 'DANH GIA',
    'FEEDBACK', 'SURVEY', 'E-INVOICE', 'EINVOICE', 'VAT INVOICE', 'HOA DON GTGT',
)

_NON_PAYMENT_CASHIER_HINTS = (
    'THU NGAN', 'CASHIER', 'NHAN VIEN', 'NV:', 'STAFF',
)

_NON_PAYMENT_CARD_HINTS = (
    'BAN:', 'TABLE', 'THE RUNG', 'THE THANH VIEN', 'THE TICH DIEM',
    'MEMBER CARD', 'LOYALTY CARD', 'PAGER', 'SHOPID',
)


def _detect_payment_brand_detail(evidence_norm: str, method: str) -> str:
    """Trích tên cụ thể (vd: VietQRPay, MoMo, Visa, TRANSFER) để hiển thị rõ cho người dùng."""
    if not evidence_norm:
        return ""
    if method == 'QR':
        for kw, label in (
            ('VIETQRPAY', 'VietQRPay'),
            ('VIETQR', 'VietQR'),
            ('VNPAY-QR', 'VNPay-QR'),
            ('VNPAY QR', 'VNPay-QR'),
            ('QRPAY', 'QRPay'),
            ('MOMO QR', 'MoMo QR'),
            ('ZALOPAY QR', 'ZaloPay QR'),
            ('BANK QR', 'Bank QR'),
        ):
            if kw in evidence_norm:
                return label
    elif method == 'E_WALLET':
        for kw, label in (
            ('MOMO', 'MoMo'),
            ('ZALOPAY', 'ZaloPay'),
            ('ZALO PAY', 'ZaloPay'),
            ('VNPAY', 'VNPay'),
            ('SHOPEEPAY', 'ShopeePay'),
            ('GRABPAY', 'GrabPay'),
            ('VIETTEL MONEY', 'Viettel Money'),
            ('VIETTELPAY', 'ViettelPay'),
            ('VNPT PAY', 'VNPT Pay'),
            ('PAYOO', 'Payoo'),
            ('MOCA', 'Moca'),
            ('SMARTPAY', 'SmartPay'),
            ('AIRPAY', 'AirPay'),
        ):
            if kw in evidence_norm:
                return label
    elif method == 'CARD':
        for kw, label in (
            ('APPLE PAY', 'Apple Pay'),
            ('GOOGLE PAY', 'Google Pay'),
            ('SAMSUNG PAY', 'Samsung Pay'),
            ('MASTERCARD', 'Mastercard'),
            ('MASTER CARD', 'Mastercard'),
            ('VISA', 'Visa'),
            ('JCB', 'JCB'),
            ('AMEX', 'AMEX'),
            ('NAPAS', 'Napas'),
            ('ATM', 'ATM'),
            ('MPOS', 'mPOS'),
            ('CREDIT', 'Thẻ tín dụng'),
            ('DEBIT', 'Thẻ ghi nợ'),
        ):
            if kw in evidence_norm:
                return label
    elif method == 'TRANSFER':
        for kw, label in (
            ('TRANSFER', 'TRANSFER'),
            ('CHUYEN KHOAN', 'Chuyển khoản'),
            ('INTERNET BANKING', 'Internet Banking'),
            ('MOBILE BANKING', 'Mobile Banking'),
            ('NAPAS 247', 'Napas 247'),
            ('IBFT', 'IBFT'),
        ):
            if kw in evidence_norm:
                return label
    return ""


def build_payment_method_info(
    raw_method: Optional[str],
    evidence: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Chuẩn hóa phương thức thanh toán và đánh giá điều kiện ghi nhận OCR (chỉ tính Tiền mặt).
    Chống nhận nhầm QR xuất hóa đơn điện tử, mã thu ngân CASH2 hay số thẻ bàn.
    """
    raw_norm = _strip_accents(raw_method or '').upper().strip()
    ev_clean = str(evidence or '').strip()[:120]
    ev_norm = _strip_accents(ev_clean).upper()

    code = 'UNKNOWN'
    if raw_norm in VALID_PAYMENT_METHODS:
        code = raw_norm
    elif raw_norm:
        if any(k in raw_norm for k in ('VIETQR', 'QRPAY', 'QR PAY', 'VNPAY-QR', 'VNPAY QR', 'QR')):
            code = 'QR'
        elif any(k in raw_norm for k in (
            'MOMO', 'ZALOPAY', 'ZALO PAY', 'VNPAY', 'SHOPEEPAY', 'GRABPAY',
            'VIETTEL MONEY', 'VIETTELPAY', 'PAYOO', 'MOCA', 'SMARTPAY', 'VI DIEN TU', 'E_WALLET', 'EWALLET', 'E-WALLET'
        )):
            code = 'E_WALLET'
        elif any(k in raw_norm for k in ('TRANSFER', 'CHUYEN KHOAN', 'BANKING', 'IBFT', 'CK')):
            code = 'TRANSFER'
        elif any(k in raw_norm for k in (
            'CARD', 'THE ', 'QUET THE', 'VISA', 'MASTER', 'JCB', 'AMEX', 'ATM',
            'CREDIT', 'DEBIT', 'NAPAS', 'POS', 'APPLE PAY', 'GOOGLE PAY', 'SAMSUNG PAY', 'CONTACTLESS'
        )):
            code = 'CARD'
        elif any(k in raw_norm for k in ('TIEN MAT', 'CASH', 'TIEN THOI', 'TIEN THUA', 'CHANGE')):
            code = 'CASH'
        elif any(k in raw_norm for k in ('NON_CASH', 'NON-CASH', 'VOUCHER', 'TRA SAU', 'PAYLATER', 'KHONG DUNG TIEN MAT')):
            code = 'OTHER_NON_CASH'

    # Kiểm tra lại bằng chứng gốc để lọc dương tính giả
    if code == 'QR' and ev_norm:
        has_einvoice_hint = any(h in ev_norm for h in _NON_PAYMENT_QR_HINTS)
        has_pay_qr = any(k in ev_norm for k in ('VIETQR', 'QRPAY', 'QR PAY', 'VNPAY', 'THANH TOAN QR', 'TT QR', 'PAY QR', 'BANK QR'))
        if has_einvoice_hint and not has_pay_qr:
            code = 'UNKNOWN'
            ev_clean = ''
            ev_norm = ''

    if code == 'CASH' and ev_norm:
        has_cashier_hint = any(h in ev_norm for h in _NON_PAYMENT_CASHIER_HINTS)
        has_real_cash = any(k in ev_norm for k in ('TIEN MAT', 'KHACH DUA', 'TIEN THUA', 'TIEN THOI', 'CHANGE')) or bool(
            re.search(r'\bCASH\b(?!\d)', ev_norm)
        )
        if has_cashier_hint and not has_real_cash:
            code = 'UNKNOWN'
            ev_clean = ''
            ev_norm = ''

    if code == 'CARD' and ev_norm:
        has_non_pay_card = any(h in ev_norm for h in _NON_PAYMENT_CARD_HINTS) or bool(re.search(r'\bPOS\d+\b', ev_norm))
        has_real_card = any(k in ev_norm for k in (
            'VISA', 'MASTER', 'JCB', 'AMEX', 'ATM', 'QUET THE', 'THE TIN DUNG',
            'THE GHI NO', 'THE NGAN HANG', 'CREDIT', 'DEBIT', 'NAPAS',
            'APPLE PAY', 'GOOGLE PAY', 'SAMSUNG PAY', 'MPOS', 'CONTACTLESS'
        ))
        if has_non_pay_card and not has_real_card:
            code = 'UNKNOWN'
            ev_clean = ''
            ev_norm = ''

    # Nếu raw_method chưa rõ nhưng evidence lại có từ khóa thanh toán rõ ràng, suy luận bổ sung
    if code == 'UNKNOWN' and ev_norm:
        if any(k in ev_norm for k in ('VIETQR', 'QRPAY', 'QR PAY', 'VNPAY-QR', 'VNPAY QR')):
            code = 'QR'
        elif any(k in ev_norm for k in ('MOMO', 'ZALOPAY', 'VNPAY', 'SHOPEEPAY', 'GRABPAY', 'VI DIEN TU', 'VIETTEL MONEY')):
            code = 'E_WALLET'
        elif any(k in ev_norm for k in ('TRANSFER', 'CHUYEN KHOAN', 'BANK TRANSFER', 'INTERNET BANKING', 'MOBILE BANKING')):
            code = 'TRANSFER'
        elif any(k in ev_norm for k in ('VISA', 'MASTERCARD', 'MASTER CARD', 'JCB', 'QUET THE', 'THE ATM', 'THE TIN DUNG', 'THE GHI NO', 'APPLE PAY', 'GOOGLE PAY', 'SAMSUNG PAY', 'MPOS')):
            code = 'CARD'
        elif any(k in ev_norm for k in ('TIEN MAT', 'CHANGE BACK', 'TIEN THOI', 'TIEN TRA LAI')) or (
            bool(re.search(r'\bCASH\b(?!\d)', ev_norm)) and not any(h in ev_norm for h in _NON_PAYMENT_CASHIER_HINTS)
        ):
            code = 'CASH'

    base_label = PAYMENT_METHOD_LABELS.get(code, 'Không xác định')
    detail = _detect_payment_brand_detail(ev_norm, code)
    display_label = f"{base_label} ({detail})" if detail and detail.upper() not in _strip_accents(base_label).upper() else base_label

    is_cash = (code == 'CASH')
    rejection_reason = None
    if not is_cash:
        if code == 'QR':
            rejection_reason = (
                f"Hóa đơn thanh toán qua {display_label}. "
                "FinLab chỉ tính hóa đơn thanh toán bằng Tiền mặt qua OCR để tránh trùng lặp với giao dịch ngân hàng/Open Banking."
            )
        elif code == 'TRANSFER':
            rejection_reason = (
                f"Hóa đơn thanh toán bằng {display_label}. "
                "FinLab chỉ tính hóa đơn thanh toán bằng Tiền mặt qua OCR để tránh trùng lặp với sao kê ngân hàng/Open Banking."
            )
        elif code == 'CARD':
            rejection_reason = (
                f"Hóa đơn thanh toán bằng {display_label}. "
                "FinLab chỉ tính hóa đơn thanh toán bằng Tiền mặt qua OCR để tránh trùng lặp với giao dịch thẻ/ngân hàng."
            )
        elif code == 'E_WALLET':
            rejection_reason = (
                f"Hóa đơn thanh toán qua {display_label}. "
                "FinLab chỉ tính hóa đơn thanh toán bằng Tiền mặt qua OCR để tránh trùng lặp với giao dịch ví điện tử."
            )
        elif code == 'OTHER_NON_CASH':
            rejection_reason = (
                f"Hóa đơn không thanh toán bằng Tiền mặt ({display_label}). "
                "FinLab chỉ ghi nhận hóa đơn Tiền mặt qua OCR."
            )
        else:
            rejection_reason = (
                "Không xác định được phương thức thanh toán trên hóa đơn. "
                "FinLab chỉ tự động tính các hóa đơn thể hiện rõ thanh toán bằng Tiền mặt."
            )

    return {
        'payment_method': code,
        'payment_method_label': display_label,
        'payment_method_evidence': ev_clean or None,
        'is_cash_payment': is_cash,
        'payment_eligible': is_cash,
        'payment_rejection_reason': rejection_reason,
    }


class ReceiptProcessingError(Exception):
    """Lỗi xử lý ảnh hóa đơn"""
    pass


def _strip_accents(text: str) -> str:
    if not text:
        return ""
    nfkd = unicodedata.normalize("NFKD", str(text))
    cleaned = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return cleaned.replace("đ", "d").replace("Đ", "D")


def _resolve_gemini_api_key() -> Optional[str]:
    """Lấy GEMINI_API_KEY ưu tiên biến module (nếu đã cấu hình/test) hoặc os.environ."""
    key = GEMINI_API_KEY if GEMINI_API_KEY is not None else os.environ.get('GEMINI_API_KEY')
    if key is None:
        return None
    key = str(key).strip()
    if not key or key in ('your_gemini_api_key_here', 'invalid'):
        return None
    return key


def map_category_to_allowed(raw_category: Optional[str], allowed_categories: Optional[List[str]] = None) -> str:
    """
    Ánh xạ linh hoạt tên danh mục (ngắn hoặc đầy đủ) về đúng danh sách danh mục hợp lệ.
    Đảm bảo tương thích đồng thời với 12 danh mục chuẩn SQLite và DEFAULT_CATEGORIES ngắn.
    """
    allowed = [c for c in (allowed_categories or DEFAULT_CATEGORIES) if c]
    if not allowed:
        return 'Khác'

    raw = (raw_category or '').strip()
    if raw in allowed:
        return raw

    raw_norm = _strip_accents(raw).upper()
    allowed_norm_map = {_strip_accents(c).upper(): c for c in allowed}

    # 1. Exact accent-insensitive match
    if raw_norm in allowed_norm_map:
        return allowed_norm_map[raw_norm]

    # 2. Semantic group mapping (short names <-> full SQLite category names)
    semantic_groups = [
        (['CA PHE', 'COFFEE', 'TRA SUA', 'DO UONG', 'AN UONG', 'NHA HANG', 'QUAN AN', 'DINING'],
         ['AN UONG & CA PHE NGOAI', 'CA PHE', 'AN UONG']),
        (['THUC PHAM', 'DI CHO', 'SIEU THI', 'GROCERY', 'MARKET', 'WINMART', 'COOPMART'],
         ['THUC PHAM & DI CHO', 'AN UONG & CA PHE NGOAI', 'AN UONG']),
        (['DI LAI', 'XANG', 'TAXI', 'GRAB', 'TRANSPORT', 'GUI XE', 'VE XE'],
         ['DI LAI & XANG XE', 'DI LAI']),
        (['MUA SAM', 'SHOPPING', 'QUAN AO', 'THOI TRANG', 'MY PHAM', 'DIEN TU'],
         ['MUA SAM CA NHAN', 'MUA SAM']),
        (['HOA DON', 'DIEN', 'NUOC', 'INTERNET', 'NHA O', 'TIEN NHA', 'TIEN ICH', 'SINH HOAT'],
         ['NHA O & HOA DON TIEN ICH', 'HOA DON SINH HOAT']),
        (['SUBSCRIPTION', 'DICH VU SO', 'DINH KY', 'NETFLIX', 'SPOTIFY', 'ICLOUD'],
         ['DICH VU SO DINH KY (SUBSCRIPTION)', 'GIAI TRI & PHIM ANH', 'GIAI TRI']),
        (['GIAI TRI', 'PHIM', 'GAME', 'KARAOKE', 'DU LICH', 'ENTERTAINMENT'],
         ['GIAI TRI & PHIM ANH', 'GIAI TRI']),
        (['SUC KHOE', 'Y TE', 'THUOC', 'BENH VIEN', 'KHAM', 'GIAO DUC', 'HOC PHI', 'SACH'],
         ['Y TE & GIAO DUC', 'SUC KHOE', 'GIAO DUC']),
        (['TIET KIEM', 'TICH SAN', 'DAU TU', 'SAVINGS'],
         ['TIET KIEM & TICH SAN']),
        (['KHAC', 'CHI TIEU KHAC', 'OTHER'],
         ['CHI TIEU KHAC', 'KHAC']),
    ]

    for triggers, preferred_targets in semantic_groups:
        if any(t in raw_norm for t in triggers):
            for target in preferred_targets:
                if target in allowed_norm_map:
                    return allowed_norm_map[target]
            # Partial match against allowed list
            for target in preferred_targets:
                for anorm, original in allowed_norm_map.items():
                    if target in anorm or anorm in target:
                        return original

    # 3. Fallback: prefer 'Chi tiêu khác' or 'Khác' if present in allowed
    for fallback_norm in ('CHI TIEU KHAC', 'KHAC'):
        if fallback_norm in allowed_norm_map:
            return allowed_norm_map[fallback_norm]

    return allowed[-1]


def preprocess_image(file_or_bytes) -> bytes:
    """
    Chuẩn hóa ảnh trước khi gửi Gemini Vision API.
    """
    try:
        if isinstance(file_or_bytes, bytes):
            img = Image.open(BytesIO(file_or_bytes))
        else:
            img = Image.open(file_or_bytes)

        # Xoay đúng chiều theo EXIF
        img = ImageOps.exif_transpose(img)

        # Chuyển sang RGB (xử lý PNG alpha, CMYK)
        if img.mode in ('RGBA', 'LA', 'P'):
            background = Image.new('RGB', img.size, (255, 255, 255))
            if img.mode == 'P':
                img = img.convert('RGBA')
            background.paste(img, mask=img.split()[-1] if img.mode in ('RGBA', 'LA') else None)
            img = background
        elif img.mode != 'RGB':
            img = img.convert('RGB')

        # Resize nếu quá lớn (giữ tỉ lệ)
        width, height = img.size
        if max(width, height) > MAX_IMAGE_SIZE:
            ratio = MAX_IMAGE_SIZE / max(width, height)
            new_size = (int(width * ratio), int(height * ratio))
            img = img.resize(new_size, Image.Resampling.LANCZOS)
            logger.info(f"Đã resize ảnh từ {width}x{height} xuống {new_size[0]}x{new_size[1]}")

        # Tăng rất nhẹ độ tương phản & độ nét để giữ chữ hóa đơn nhiệt rõ ràng
        img = ImageEnhance.Contrast(img).enhance(1.1)
        img = ImageEnhance.Sharpness(img).enhance(1.05)

        output = BytesIO()
        img.save(output, format='JPEG', quality=JPEG_QUALITY, optimize=True)
        output.seek(0)
        return output.getvalue()

    except Exception as e:
        logger.error(f"Lỗi xử lý ảnh: {str(e)}")
        raise ReceiptProcessingError(f"Không thể xử lý ảnh: {str(e)}")


def scan_receipt(image_bytes: bytes, categories: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    Quét hóa đơn bằng Gemini Vision API (ưu tiên SDK google-genai mới).
    """
    if not GEMINI_AVAILABLE:
        raise ImportError("Thiếu thư viện google-genai")

    api_key = _resolve_gemini_api_key()
    if not api_key:
        raise ValueError("Thiếu GEMINI_API_KEY trong biến môi trường")

    categories = categories or DEFAULT_CATEGORIES
    clean_jpeg = preprocess_image(image_bytes)

    prompt = f"""Bạn là chuyên gia AI bóc tách hóa đơn bán lẻ tại Việt Nam.
Phân tích ảnh hóa đơn đính kèm và trả về DUY NHẤT một JSON hợp lệ theo schema sau:

{{
  "merchant": "Tên cửa hàng/thương hiệu (ví dụ: Highlands Coffee, Tiny Cafe, WinMart) hoặc null nếu không rõ",
  "total_amount": 0,
  "timestamp": "YYYY-MM-DDTHH:MM:SS hoặc null",
  "category": "Chọn CHÍNH XÁC 1 giá trị trong danh sách: {', '.join(categories)}",
  "payment_method": "CHỌN CHÍNH XÁC 1 trong: CASH, QR, TRANSFER, CARD, E_WALLET, OTHER_NON_CASH, UNKNOWN",
  "payment_method_raw": "Trích NGUYÊN VĂN dòng phương thức thanh toán trên hóa đơn (ví dụ: '+ Tiền mặt VND 48 000', 'Cash 220,000', 'VietQRPay 16.000', '+Thanh toán (TRANSFER) 55,000 đ') hoặc null nếu hóa đơn không ghi",
  "items": [
    {{"name": "Tên món hàng/dịch vụ", "quantity": 1, "unit_price": 0, "amount": 0, "category": "Chọn trong danh sách trên"}}
  ],
  "confidence": 0.95,
  "source": "gemini_vision"
}}

QUY TẮC BẮT BUỘC:
1. Tất cả số tiền là SỐ NGUYÊN VNĐ (ví dụ 45000, không dùng chuỗi "45.000").
2. total_amount là TỔNG TIỀN THỰC TRẢ CUỐI CÙNG (sau khi trừ giảm giá/coupon/voucher nếu có).
3. Nếu hóa đơn có mã giảm giá/coupon (ví dụ Phin Sữa Đá 45.000, Coupon -29.000, Tổng 16.000):
   - Đặt amount của món hàng là số tiền thực trả sau giảm giá (16000) và ghi chú "(đã áp dụng giảm giá)" vào tên món, SAO CHO tổng các items bằng đúng total_amount.
   - KHÔNG tạo item có số tiền âm và KHÔNG đưa SĐT, Pass Wifi, Số HĐ, Mã Check, Tiền thừa làm món hàng.
4. Tên cửa hàng (merchant): chú ý một số hóa đơn iPOS Việt Nam in tên quán ở phần dưới sau tổng tiền (ví dụ "Tiny Cafe - 42 Ngõ 120 Trường Chinh" -> merchant là "Tiny Cafe").
5. Ngày giờ theo ISO 8601 (YYYY-MM-DDTHH:MM:SS). Hóa đơn Việt Nam thường ghi DD/MM/YYYY hoặc DD-MM-YYYY (riêng Starbucks có thể ghi MM/DD/YYYY). Nếu chỉ có ngày thì dùng 12:00:00.
6. category của hóa đơn và từng item PHẢI chọn CHÍNH XÁC một trong: {', '.join(categories)}.
7. PHƯƠNG THỨC THANH TOÁN (CỰC KỲ QUAN TRỌNG — đọc kỹ khu vực ngay dưới Tổng tiền / Thanh toán):
   - "CASH": CHỈ chọn khi hóa đơn thể hiện rõ trả bằng tiền mặt (ví dụ: "Tiền mặt", "+ Tiền mặt VND", "Cash", "Change back (Cash)", "Tiền khách đưa" kèm tiền trả lại bằng tiền mặt). KHÔNG nhầm tên/mã thu ngân như "Thu ngân: CASH2" hay "Cashier" thành thanh toán tiền mặt nếu không có dòng thanh toán tiền mặt!
   - "QR": Khi hóa đơn ghi thanh toán bằng mã QR (ví dụ: "VietQRPay", "VietQR", "QRPay", "VNPay-QR", "TT QR", "Thanh toán QR"). CỰC KỲ LƯU Ý: KHÔNG nhầm mã QR in ở chân hóa đơn để "xuất hóa đơn điện tử" ("Quét QR để xuất hóa đơn", "cung cấp thông tin hóa đơn điện tử"), "tải app thành viên", hoặc "khảo sát/đánh giá" thành thanh toán QR!
   - "TRANSFER": Khi ghi "TRANSFER", "+Thanh toán (TRANSFER)", "Chuyển khoản", "CK", "Bank Transfer", "Internet Banking", "Mobile Banking", "Napas 247".
   - "CARD": Khi ghi thanh toán bằng thẻ ("Visa", "Mastercard", "JCB", "Napas", "ATM", "Quẹt thẻ", "Thẻ tín dụng", "Thẻ ghi nợ", "Credit", "Debit", "mPOS", "Apple Pay", "Google Pay", "Samsung Pay"). KHÔNG nhầm số thẻ bàn ("Bàn: Thẻ 3 - Thẻ"), mã máy bán hàng ("POS01") hay "Thẻ thành viên" thành thanh toán bằng thẻ!
   - "E_WALLET": Khi ghi ví điện tử ("MoMo", "ZaloPay", "VNPay", "ShopeePay", "GrabPay", "Viettel Money", "ViettelPay", "Payoo", "Moca", "SmartPay", "Ví điện tử").
   - "OTHER_NON_CASH": Phương thức không dùng tiền mặt khác (vd Voucher 100%, Trả sau/PayLater, Đổi điểm thưởng).
   - "UNKNOWN": Khi hóa đơn KHÔNG ghi phương thức thanh toán nào (ví dụ phiếu tính tiền chỉ ghi "Tiền cần thanh toán" mà không ghi đã trả bằng tiền mặt hay QR/chuyển khoản). TUYỆT ĐỐI KHÔNG tự đoán là "CASH" nếu hóa đơn không ghi!
8. Nếu không đọc được trường nào thì để null, KHÔNG bịa dữ liệu.
9. Trả về JSON thuần, không bọc markdown fence, không thêm lời giải thích."""

    primary_model = (os.environ.get('GEMINI_MODEL') or GEMINI_MODEL or 'gemini-3.5-flash-lite').strip()
    fallback_model = (os.environ.get('GEMINI_FALLBACK_MODEL') or GEMINI_FALLBACK_MODEL or 'gemini-3.7-flash').strip()
    models_to_try = list(dict.fromkeys([m for m in (primary_model, fallback_model) if m]))

    last_error = None

    if GEMINI_SDK == "google-genai" and google_genai is not None:
        client = google_genai.Client(
            api_key=api_key,
            vertexai=False,
            http_options=google_genai_types.HttpOptions(
                timeout=18000,
                retry_options=google_genai_types.HttpRetryOptions(attempts=1),
            ),
        )
        img_part = google_genai_types.Part.from_bytes(data=clean_jpeg, mime_type='image/jpeg')
        cfg = google_genai_types.GenerateContentConfig(
            temperature=0.1,
            max_output_tokens=2048,
            response_mime_type="application/json",
            thinking_config=google_genai_types.ThinkingConfig(
                thinking_level=google_genai_types.ThinkingLevel.MINIMAL
            ),
        )

        for model_name in models_to_try:
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=[prompt, img_part],
                    config=cfg,
                )
                result_text = (getattr(response, 'text', None) or '').strip()
                if not result_text:
                    raise ValueError(f"Model {model_name} trả về nội dung rỗng")

                if result_text.startswith('```'):
                    result_text = re.sub(r'^```(?:json)?\s*', '', result_text)
                    result_text = re.sub(r'\s*```$', '', result_text)

                result = json.loads(result_text)
                if not isinstance(result, dict):
                    raise ValueError("JSON từ Gemini không phải object")

                result['source'] = f'gemini_vision ({model_name})'
                logger.info(
                    f"Gemini Vision ({model_name}) thành công: {result.get('merchant', 'N/A')}, "
                    f"{len(result.get('items', []))} món, tổng {result.get('total_amount', 0)}"
                )
                return result
            except Exception as e:
                last_error = e
                logger.warning(f"Gemini Vision model {model_name} thất bại: {e}")

        raise RuntimeError(f"Gemini Vision thất bại trên tất cả model: {last_error}")

    # Legacy fallback (nếu môi trường chỉ có google-generativeai cũ)
    if legacy_genai is not None:
        legacy_genai.configure(api_key=api_key)
        model = legacy_genai.GenerativeModel(primary_model)
        response = model.generate_content(
            [prompt, {'mime_type': 'image/jpeg', 'data': clean_jpeg}],
            generation_config=legacy_genai.GenerationConfig(
                temperature=0.1,
                max_output_tokens=2048,
            ),
            request_options={'timeout': 20},
        )
        result_text = (response.text or '').strip()
        if result_text.startswith('```'):
            result_text = re.sub(r'^```(?:json)?\s*', '', result_text)
            result_text = re.sub(r'\s*```$', '', result_text)
        result = json.loads(result_text)
        result['source'] = f'gemini_vision ({primary_model})'
        return result

    raise ImportError("Không tìm thấy SDK Gemini hợp lệ")


def normalize_and_validate(raw: Dict[str, Any], categories: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    Chuẩn hóa và kiểm tra tính hợp lệ của dữ liệu từ Gemini Vision.
    """
    warnings = []
    allowed_categories = categories or DEFAULT_CATEGORIES

    # Ép kiểu số tiền
    try:
        total_amount = _parse_amount(raw.get('total_amount', 0))
    except Exception:
        total_amount = 0
        warnings.append("Không đọc được tổng tiền, đặt về 0")

    # Parse timestamp (xử lý an toàn cả chuỗi có 'Z' / timezone offset)
    timestamp = raw.get('timestamp')
    if timestamp:
        try:
            dt = datetime.fromisoformat(str(timestamp).replace('Z', '+00:00'))
            dt_naive = dt.replace(tzinfo=None)
            if dt_naive > datetime.now():
                warnings.append("Ngày giao dịch ở tương lai, vui lòng kiểm tra lại")
                timestamp = None
            else:
                timestamp = dt_naive.isoformat(timespec='seconds')
        except Exception:
            warnings.append("Ngày giờ không đúng định dạng")
            timestamp = None

    receipt_category = map_category_to_allowed(raw.get('category'), allowed_categories)

    # Chuẩn hóa items
    items = []
    items_sum = 0
    for item in (raw.get('items') or []):
        if not isinstance(item, dict):
            continue
        try:
            qty = max(1, int(float(item.get('quantity') or 1)))
            unit_price = _parse_amount(item.get('unit_price', 0))
            amount = _parse_amount(item.get('amount', 0))
            if amount <= 0 and unit_price > 0:
                amount = unit_price * qty
            elif unit_price <= 0 and amount > 0:
                unit_price = amount // qty
            if amount <= 0:
                continue

            item_cat = map_category_to_allowed(item.get('category') or receipt_category, allowed_categories)
            items.append({
                'name': str(item.get('name') or 'Không rõ').strip()[:80],
                'quantity': qty,
                'unit_price': unit_price,
                'amount': amount,
                'category': item_cat,
            })
            items_sum += amount
        except Exception as e:
            logger.warning(f"Bỏ qua item không hợp lệ: {e}")

    # Nếu không có item hợp lệ nhưng có total_amount > 0, tạo 1 item tổng
    if not items and total_amount > 0:
        items.append({
            'name': raw.get('merchant') or 'Tổng hóa đơn',
            'quantity': 1,
            'unit_price': total_amount,
            'amount': total_amount,
            'category': receipt_category,
        })
        items_sum = total_amount
    elif total_amount == 0 and items_sum > 0:
        total_amount = items_sum

    # Kiểm tra lệch tổng
    if items_sum > 0 and total_amount > 0:
        diff_pct = abs(items_sum - total_amount) / total_amount * 100
        if diff_pct > 5:
            warnings.append(f"Tổng các món ({items_sum:,}đ) khác tổng hóa đơn ({total_amount:,}đ)")

    try:
        conf = max(0.0, min(1.0, float(raw.get('confidence', 0.85))))
    except Exception:
        conf = 0.85

    payment_info = build_payment_method_info(
        raw.get('payment_method'),
        raw.get('payment_method_raw') or raw.get('payment_method_evidence'),
    )

    return {
        'merchant': raw.get('merchant'),
        'total_amount': total_amount,
        'timestamp': timestamp,
        'category': receipt_category,
        'items': items,
        'confidence': conf,
        'source': raw.get('source', 'gemini_vision'),
        'warnings': warnings,
        **payment_info,
    }


def scan_receipt_gemini(image_bytes: bytes, categories: Optional[List[str]] = None) -> Dict[str, Any]:
    """Wrapper gọi Gemini Vision và chuẩn hóa kết quả theo danh mục."""
    raw_result = scan_receipt(image_bytes, categories)
    return normalize_and_validate(raw_result, categories)


def _parse_amount(value: Any) -> int:
    """Parse số tiền từ nhiều định dạng về int VND."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))

    if isinstance(value, str):
        s = value.strip()
        if not s or s.startswith('-'):
            return 0
        # Loại bỏ phần thập phân .00 / ,00 ở cuối nếu có (ví dụ 45,000.00 -> 45,000)
        s = re.sub(r'[.,]00(?=\s*(?:đ|d|vnd)?$)', '', s, flags=re.IGNORECASE)
        clean = re.sub(r'[^\d]', '', s)
        return int(clean) if clean else 0

    return 0


def fallback_scan(image_bytes: Optional[bytes] = None, reason: str = "") -> Dict[str, Any]:
    """
    Hàm dự phòng demo (chỉ dùng cho tương thích ngược với test_ocr_scanner.py;
    luồng production trong simple_ocr.scan_with_fallback KHÔNG trả dữ liệu mẫu giả).
    """
    logger.warning(f"Fallback được kích hoạt: {reason}")

    if image_bytes and TESSERACT_AVAILABLE:
        try:
            img = Image.open(BytesIO(image_bytes))
            text = pytesseract.image_to_string(img, lang='vie+eng')
            amounts = re.findall(r'\d{3,}\s*(?:đ|VND)?', text, re.IGNORECASE)
            if amounts:
                val = _parse_amount(amounts[-1])
                return {
                    'merchant': 'Hóa đơn (OCR local)',
                    'total_amount': val,
                    'timestamp': datetime.now().isoformat(),
                    'category': 'Khác',
                    'items': [{
                        'name': 'Món 1',
                        'quantity': 1,
                        'unit_price': val,
                        'amount': val,
                        'category': 'Khác',
                    }],
                    'confidence': 0.5,
                    'source': 'local_ocr',
                    **build_payment_method_info('UNKNOWN'),
                    'warnings': [
                        '⚠️ Sử dụng OCR cục bộ (độ tin cậy thấp)',
                        'Vui lòng kiểm tra kỹ dữ liệu trước khi lưu',
                    ],
                }
        except Exception as e:
            logger.warning(f"Local OCR thất bại: {e}")

    now = datetime.now().isoformat()
    samples = [
        {
            'merchant': 'HIGHLANDS COFFEE',
            'items': [
                {'name': 'Cà phê đá', 'qty': 2, 'price': 35000},
                {'name': 'Bánh mì', 'qty': 1, 'price': 25000},
                {'name': 'Nước suối', 'qty': 2, 'price': 15000},
            ],
            'category': 'Cà phê'
        },
        {
            'merchant': 'PHỞ BÒ BẰNG',
            'items': [
                {'name': 'Phở bò tái nạm', 'qty': 2, 'price': 55000},
                {'name': 'Bia Saigon', 'qty': 1, 'price': 25000},
            ],
            'category': 'Ăn uống'
        },
        {
            'merchant': 'PETROLIMEX',
            'items': [
                {'name': 'Xăng RON 95', 'qty': 1, 'price': 250000},
            ],
            'category': 'Đi lại'
        },
    ]

    import random
    sample = random.choice(samples)

    items = []
    total = 0
    for item in sample['items']:
        qty = max(1, int(item['qty']))
        price = max(0, int(item['price']))
        amount = price * qty
        items.append({
            'name': item['name'],
            'quantity': qty,
            'unit_price': price,
            'amount': amount,
            'category': sample['category'],
        })
        total += amount

    return {
        'merchant': sample['merchant'],
        'total_amount': total,
        'timestamp': now,
        'category': sample['category'],
        'items': items,
        'confidence': 0.0,
        'source': 'fallback',
        'is_sample': True,
        **build_payment_method_info('UNKNOWN'),
        'warnings': [
            '⚠️ ĐÂY LÀ DỮ LIỆU MẪU DEMO, KHÔNG PHẢI NỘI DUNG THẬT!',
            f'Lý do: {reason}',
            'Vui lòng nhập/sửa lại thông tin cho đúng hoặc cấu hình GEMINI_API_KEY.',
        ],
    }


def scan_with_fallback(image_bytes: bytes, categories: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    Hàm điều phối riêng của ocr_scanner.py: thử Gemini Vision, lỗi thì fallback_scan.
    """
    if not GEMINI_AVAILABLE:
        return fallback_scan(image_bytes, "Chưa cài đặt thư viện google-genai")

    if not _resolve_gemini_api_key():
        return fallback_scan(image_bytes, "Thiếu GEMINI_API_KEY trong cấu hình")

    try:
        raw_result = scan_receipt(image_bytes, categories)
        return normalize_and_validate(raw_result, categories)
    except Exception as e:
        logger.error(f"Scan thất bại, chuyển sang fallback: {str(e)}")
        reason = "Không thể kết nối dịch vụ AI"
        err_lower = str(e).lower()
        if "timeout" in err_lower:
            reason = "Hết thời gian chờ kết nối API"
        elif "api" in err_lower or "key" in err_lower:
            reason = "Lỗi xác thực API key"
        elif "quota" in err_lower or "limit" in err_lower or "429" in err_lower:
            reason = "Đã hết quota API miễn phí"
        return fallback_scan(image_bytes, reason)
