"""
Module AI OCR Hóa đơn đa tầng — FinLab
Kiến trúc nhận diện & dự phòng (Multi-Tier Pipeline):
- Tiền xử lý ảnh thích ứng: EXIF, RGB, Resize <= 2000px, đánh giá độ sáng/nét (Laplacian),
  hỗ trợ 4 chế độ: normalize, light, balanced, aggressive (OpenCV Denoise + CLAHE + Adaptive Threshold).
- Tầng nhận diện đa lớp:
  + Gemini Vision (google-genai SDK) khi có GEMINI_API_KEY & kết nối mạng (hoặc dự phòng cho Tesseract)
  + Tesseract OCR local offline 3 bước (light -> balanced -> aggressive OpenCV)
  + OCR.space API fallback khi offline engine không khả dụng hoặc không đọc được tổng tiền
- Nguyên tắc trung thực dữ liệu: KHÔNG bao giờ trả hóa đơn mẫu giả nếu mọi tầng đều thất bại.
"""

import os
import re
import logging
import unicodedata
import requests
import numpy as np
from datetime import datetime
from typing import Dict, List, Optional, Any, Tuple
from io import BytesIO

try:
    from PIL import Image, ImageOps, ImageEnhance
    import cv2
except ImportError:
    raise ImportError("Cần cài đặt Pillow và OpenCV: pip install pillow opencv-python")

from .ocr_scanner import (
    GEMINI_AVAILABLE,
    map_category_to_allowed,
    scan_receipt_gemini,
    build_payment_method_info,
    _resolve_gemini_api_key,
)


class ReceiptProcessingError(Exception):
    """Lỗi xử lý ảnh hóa đơn"""
    pass


# Kiểm tra Tesseract
TESSERACT_AVAILABLE = False
try:
    import pytesseract

    possible_paths = [
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        r"C:\Tesseract-OCR\tesseract.exe",
    ]

    for path in possible_paths:
        if os.path.exists(path):
            pytesseract.pytesseract.tesseract_cmd = path
            TESSERACT_AVAILABLE = True
            break

    if not TESSERACT_AVAILABLE:
        try:
            pytesseract.get_tesseract_version()
            TESSERACT_AVAILABLE = True
        except Exception:
            pass
except ImportError:
    pass

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# OCR.space API fallback (ưu tiên env OCR_SPACE_API_KEY nếu có)
OCR_SPACE_API_KEY = os.environ.get("OCR_SPACE_API_KEY", "K87899142388957")
OCR_SPACE_URL = "https://api.ocr.space/parse/image"

DEFAULT_CATEGORIES = [
    'Ăn uống', 'Cà phê', 'Đi lại', 'Mua sắm',
    'Hóa đơn sinh hoạt', 'Giải trí', 'Sức khỏe',
    'Giáo dục', 'Khác'
]

# Từ khóa chuẩn hóa KHÔNG DẤU (IN HOA) để đối sánh ổn định với cả bill có dấu & không dấu
HEADER_KEYWORDS = [
    'HOA DON THANH TOAN', 'HOA DON BAN HANG', 'HOA DON', 'PHIEU THANH TOAN',
    'PHIEU TINH TIEN', 'PHIEU THU', 'INVOICE', 'RECEIPT', 'TAX INVOICE', 'BILL'
]

MERCHANT_KEYWORDS = [
    'HIGHLANDS', 'PHUC LONG', 'STARBUCKS', 'THE COFFEE HOUSE', 'KATINAT',
    'WINMART', 'COOPMART', 'CIRCLE K', 'GS25', 'BACH HOA XANH', 'FAMILYMART',
    'PHARMACITY', 'LONG CHAU', 'PETROLIMEX', 'CGV', 'LOTTE',
    'COFFEE', 'CAFE', 'CA PHE', 'TEA', 'TRA SUA', 'BAKERY', 'RESTAURANT',
    'NHA HANG', 'CONG TY', 'STORE', 'SHOP', 'MART', 'PHARMACY', 'NHA THUOC',
    'PHO ', 'BUN ', 'COM ', 'LAU ', 'PIZZA', 'BBQ', 'BISTRO'
]

STRONG_TOTAL_KEYWORDS = [
    'TONG THANH TOAN', 'TONG CONG', 'TONG TIEN', 'KHACH PHAI TRA',
    'PHAI THANH TOAN', 'PHAI TRA', 'GRAND TOTAL', 'NET TOTAL', 'AMOUNT DUE',
    'TO PAY', 'TOTAL AMOUNT', 'TOTAL'
]

TOTAL_KEYWORDS = STRONG_TOTAL_KEYWORDS + ['THANH TOAN', 'CONG', 'TONG', 'SUM']
SUBTOTAL_KEYWORDS = ['THANH TIEN', 'SUBTOTAL', 'TIEN HANG', 'TAM TINH']
TAX_KEYWORDS = ['VAT', 'THUE', 'TAX']
DISCOUNT_KEYWORDS = ['GIAM GIA', 'DISCOUNT', 'KHUYEN MAI', 'PROMOTION', 'COUPON', 'VOUCHER', 'ECODE', 'GIAM']

METADATA_LINE_KEYWORDS = [
    'SO HD', 'MA HD', 'SO HOA DON', 'CHECK:', 'CHECK ', 'SHOPID', 'SHOP ID',
    'PAGER', 'POS', 'THU NGAN', 'NHAN VIEN', 'CASHIER', 'BAN:', 'TABLE',
    'NGAY', 'DATE', 'GIO VAO', 'GIO RA', 'TIME', 'SDT', 'DT:', 'TEL', 'PHONE',
    'HOTLINE', 'PASS WIFI', 'WIFI', 'DIA CHI', 'ADDRESS', 'MST', 'MA SO THUE',
    'KHACH HANG', 'MEMBER', 'IN STORE', 'TAKE AWAY', 'DELIVERY',
    'CAM ON', 'THANK YOU', 'POWERED BY', 'QUET MA', 'CHIA SE Y KIEN',
    'CUSTOMERSERVICE', 'WWW.', 'HTTP', '@',
    'VIETQR', 'QRPAY', 'TRANSFER', 'CHUYEN KHOAN', 'TIEN MAT', 'CASH',
    'KHACH DUA', 'TIEN THUA', 'CHANGE', 'MOMO', 'ZALOPAY', 'VNPAY', 'VISA', 'MASTERCARD'
]

TABLE_HEADER_KEYWORDS = [
    'STT', 'TEN MON', 'TEN HANG', 'SAN PHAM', 'DON GIA', 'THANH TIEN',
    'SO LUONG', 'QTY', 'QUANTITY', 'UNIT PRICE', 'AMOUNT', 'ITEM', 'PRICE'
]


def _strip_accents(text: str) -> str:
    """Loại bỏ dấu tiếng Việt và đưa về chữ IN HOA để đối sánh chính xác."""
    if not text:
        return ""
    nfkd = unicodedata.normalize("NFKD", str(text))
    cleaned = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return cleaned.replace("đ", "d").replace("Đ", "D").upper()


def _is_header_line(norm_line: str) -> bool:
    return any(kw in norm_line for kw in HEADER_KEYWORDS)


def _is_metadata_line(norm_line: str) -> bool:
    if any(kw in norm_line for kw in METADATA_LINE_KEYWORDS):
        return True
    # Dòng địa chỉ điển hình (Phường, Quận, Đường, Ngõ, Hà Nội, TP.HCM)
    if re.search(r'\b(PHUONG|QUAN|DUONG|NGO|TP\.?\s*HCM|HA NOI|VIET NAM|HANOI)\b', norm_line):
        # Trừ khi là dòng tên quán kiểu "Tiny Cafe - 42 Ngõ 120 Trường Chinh"
        if not any(mk in norm_line for mk in MERCHANT_KEYWORDS):
            return True
    return False


def _is_discount_line(norm_line: str) -> bool:
    return any(kw in norm_line for kw in DISCOUNT_KEYWORDS)


def _extract_amounts_from_line(line: str, allow_negative: bool = False) -> List[int]:
    """
    Trích xuất các số tiền VNĐ hợp lệ (>= 1,000đ) từ một dòng text,
    loại bỏ ngày tháng, giờ, SĐT, mã hóa đơn dài và không làm vỡ số thiếu dấu phân cách.
    """
    if not line:
        return []

    cleaned = line
    # 1. Loại bỏ ngày tháng (DD/MM/YYYY, DD.MM.YYYY, DD-MM-YYYY, YYYY-MM-DD)
    cleaned = re.sub(r'\b\d{4}[/.-]\d{1,2}[/.-]\d{1,2}\b', ' ', cleaned)
    cleaned = re.sub(r'\b\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}\b', ' ', cleaned)
    # 2. Loại bỏ giờ phút (HH:MM hoặc HH:MM:SS)
    cleaned = re.sub(r'\b\d{1,2}:\d{2}(?::\d{2})?\b', ' ', cleaned)
    # 3. Loại bỏ số điện thoại dạng 024.7108.5353, 0912-345-678, 84334025905
    cleaned = re.sub(r'(?:\+?84|0)\d{1,3}[.\-\s]\d{3,4}[.\-\s]\d{3,4}\b', ' ', cleaned)
    cleaned = re.sub(r'\b(?:\+?84|0)\d{8,11}\b', ' ', cleaned)
    # 4. Loại bỏ phần thập phân .00 / ,00 (ví dụ 55,000.00 -> 55,000)
    cleaned = re.sub(r'(\d)[.,]00(?=\s*(?:đ|d|vnd)?(?:\s|$))', r'\1', cleaned, flags=re.IGNORECASE)

    # 5. Match cả số có dấu phân cách ngàn (16.000, 1,250,000) lẫn số nguyên liền (55000, 120000)
    pattern = r'(-)?(?<!\d)(\d{1,3}(?:[.,]\d{3})+|\d{4,9})(?!\d)'
    amounts: List[int] = []
    for neg, num_raw in re.findall(pattern, cleaned):
        digits = num_raw.replace(',', '').replace('.', '')
        if len(digits) >= 10:
            continue
        try:
            val = int(digits)
        except ValueError:
            continue
        if val < 1000:
            continue
        if neg:
            if allow_negative:
                amounts.append(-val)
        else:
            amounts.append(val)
    return amounts


def assess_image_quality(img_array: np.ndarray) -> Dict[str, Any]:
    """
    Đánh giá chất lượng ảnh bằng OpenCV (độ sáng trung bình & phương sai Laplacian).
    """
    if len(img_array.shape) == 3:
        gray = cv2.cvtColor(img_array, cv2.COLOR_RGB2GRAY)
    else:
        gray = img_array

    brightness = float(np.mean(gray))
    sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())

    is_dark = brightness < 90
    is_bright = brightness > 200
    is_blurry = sharpness < 100
    is_good = not (is_dark or is_bright or is_blurry)

    return {
        'brightness': brightness,
        'sharpness': sharpness,
        'is_dark': is_dark,
        'is_bright': is_bright,
        'is_blurry': is_blurry,
        'is_good': is_good
    }


def adaptive_preprocess(img: Image.Image, quality_info: Dict) -> Image.Image:
    """
    Tiền xử lý thích ứng OpenCV (Grayscale -> Denoise -> CLAHE -> Adaptive Threshold -> MORPH_CLOSE -> Sharpen).
    """
    img_array = np.array(img)

    if len(img_array.shape) == 3:
        gray = cv2.cvtColor(img_array, cv2.COLOR_RGB2GRAY)
    else:
        gray = img_array

    if quality_info.get('is_blurry', False):
        gray = cv2.fastNlMeansDenoising(gray, None, h=10, templateWindowSize=7, searchWindowSize=21)

    if quality_info.get('is_dark', False) or quality_info.get('is_bright', False):
        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        gray = clahe.apply(gray)

    binary = cv2.adaptiveThreshold(
        gray,
        255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY,
        blockSize=15,
        C=6
    )

    kernel = np.ones((1, 1), np.uint8)
    binary = cv2.morphologyEx(binary, cv2.MORPH_CLOSE, kernel)

    if quality_info.get('is_blurry', False):
        kernel_sharpen = np.array([[-1, -1, -1],
                                   [-1,  9, -1],
                                   [-1, -1, -1]])
        binary = cv2.filter2D(binary, -1, kernel_sharpen)

    return Image.fromarray(binary)


def preprocess_image(file_or_bytes, mode: str = 'normalize') -> bytes:
    """
    Chuẩn hóa ảnh hóa đơn.
    Args:
        file_or_bytes: File object hoặc bytes
        mode:
          - 'normalize': chỉ xoay EXIF, chuyển RGB, resize <= 2000px (tránh tăng contrast lặp 2 lần)
          - 'light': tăng nhẹ contrast & sharpness
          - 'balanced': đánh giá chất lượng OpenCV và cân bằng sáng/nét nhẹ
          - 'aggressive': full OpenCV adaptive_preprocess (Denoise + CLAHE + Adaptive Threshold)
    """
    try:
        if isinstance(file_or_bytes, bytes):
            img = Image.open(BytesIO(file_or_bytes))
        else:
            img = Image.open(file_or_bytes)

        # 1. EXIF rotation
        img = ImageOps.exif_transpose(img)

        # 2. RGB conversion
        if img.mode in ('RGBA', 'LA', 'P'):
            background = Image.new('RGB', img.size, (255, 255, 255))
            if img.mode == 'P':
                img = img.convert('RGBA')
            background.paste(img, mask=img.split()[-1] if img.mode in ('RGBA', 'LA') else None)
            img = background
        elif img.mode != 'RGB':
            img = img.convert('RGB')

        # 3. Resize nếu quá lớn
        width, height = img.size
        max_dim = 2000
        if max(width, height) > max_dim:
            ratio = max_dim / max(width, height)
            new_size = (int(width * ratio), int(height * ratio))
            img = img.resize(new_size, Image.Resampling.LANCZOS)
            logger.info(f"Resized from {width}x{height} to {new_size[0]}x{new_size[1]}")

        # 4. Preprocessing theo mode
        if mode == 'light':
            img = ImageEnhance.Contrast(img).enhance(1.25)
            img = ImageEnhance.Sharpness(img).enhance(1.15)
        elif mode == 'balanced':
            img_array = np.array(img)
            quality_info = assess_image_quality(img_array)
            logger.info(
                f"Image quality: brightness={quality_info['brightness']:.1f}, "
                f"sharpness={quality_info['sharpness']:.1f}"
            )
            if quality_info.get('is_dark'):
                img = ImageEnhance.Brightness(img).enhance(1.25)
            elif quality_info.get('is_bright'):
                img = ImageEnhance.Brightness(img).enhance(0.92)
            img = ImageEnhance.Contrast(img).enhance(1.35)
            if quality_info.get('is_blurry'):
                img = ImageEnhance.Sharpness(img).enhance(1.4)
        elif mode == 'aggressive':
            img_array = np.array(img)
            quality_info = assess_image_quality(img_array)
            img = adaptive_preprocess(img, quality_info)
        # mode == 'normalize' giữ nguyên màu sắc/độ nét gốc

        output = BytesIO()
        img.save(output, format='JPEG', quality=95)
        output.seek(0)
        return output.getvalue()

    except Exception as e:
        logger.error(f"Lỗi xử lý ảnh: {e}")
        raise ReceiptProcessingError(f"Không thể xử lý ảnh: {e}")


def ocr_with_tesseract(image_bytes: bytes) -> Tuple[str, List[Dict]]:
    """
    OCR bằng Tesseract local (offline, nhanh) với confidence scores & bounding boxes.
    """
    if not TESSERACT_AVAILABLE:
        raise RuntimeError("Tesseract chưa được cài đặt")

    try:
        logger.info("OCR bằng Tesseract local...")
        img = Image.open(BytesIO(image_bytes))
        custom_config = r'--oem 3 --psm 6'
        text = pytesseract.image_to_string(img, lang='vie+eng', config=custom_config)
        data = pytesseract.image_to_data(
            img, lang='vie+eng', config=custom_config, output_type=pytesseract.Output.DICT
        )

        word_data = []
        n_boxes = len(data['text'])
        for i in range(n_boxes):
            text_word = data['text'][i].strip()
            if text_word:
                conf = float(data['conf'][i])
                if conf < 0:
                    continue
                word_data.append({
                    'text': text_word,
                    'conf': conf / 100.0,
                    'left': data['left'][i],
                    'top': data['top'][i],
                    'width': data['width'][i],
                    'height': data['height'][i]
                })

        if word_data:
            avg_conf = sum(w['conf'] for w in word_data) / len(word_data)
            logger.info(f"Tesseract OCR thành công: {len(text)} chars, {len(word_data)} words, avg_conf={avg_conf:.2%}")
        else:
            logger.warning("Tesseract không nhận diện được text nào")

        return text, word_data

    except Exception as e:
        logger.error(f"Lỗi Tesseract: {e}")
        raise


def ocr_with_api(image_bytes: bytes) -> str:
    """
    Gọi OCR.space API để OCR ảnh (fallback cuối cùng).
    """
    try:
        logger.info("Gọi OCR.space API...")
        payload = {
            'apikey': OCR_SPACE_API_KEY,
            'language': 'vie',
            'isOverlayRequired': False,
            'detectOrientation': True,
            'scale': True,
            'OCREngine': 2
        }
        files = {'file': ('receipt.jpg', image_bytes, 'image/jpeg')}
        response = requests.post(OCR_SPACE_URL, data=payload, files=files, timeout=25)
        result = response.json()

        if result.get('IsErroredOnProcessing'):
            error_msg = result.get('ErrorMessage', ['Unknown error'])
            if isinstance(error_msg, list):
                error_msg = ', '.join(str(x) for x in error_msg)
            logger.error(f"OCR API error: {error_msg}")
            raise RuntimeError(f"OCR API error: {error_msg}")

        if result.get('ParsedResults'):
            text = result['ParsedResults'][0].get('ParsedText', '')
            logger.info(f"OCR.space thành công, nhận diện {len(text)} ký tự")
            return text

        return ""
    except Exception as e:
        logger.error(f"Lỗi OCR API: {e}")
        raise


def _clean_merchant_display(line: str) -> str:
    """Làm gọn tên cửa hàng (vd: 'Tiny Cafe - 42 Ngõ 120 Trường Chinh' -> 'Tiny Cafe')."""
    cleaned = line.strip()
    if ' - ' in cleaned:
        left, right = cleaned.split(' - ', 1)
        if len(left.strip()) >= 3 and re.search(r'\d|NGO|DUONG|PHUONG|QUAN', _strip_accents(right)):
            cleaned = left.strip()
    return cleaned[:50]


def extract_merchant_name(lines: List[str], word_data: List[Dict]) -> Tuple[str, float]:
    """
    Trích xuất tên cửa hàng thông minh:
    1. Quét toàn bộ dòng tìm từ khóa thương hiệu/cửa hàng (hỗ trợ cả bill iPOS in tên quán ở chân trang)
    2. Bỏ qua dòng header chung (HÓA ĐƠN THANH TOÁN), metadata (Số HĐ, Thu ngân, Địa chỉ, SĐT)
    3. Tận dụng chiều cao font từ word_data (nếu có) cho các dòng đầu
    """
    if not lines:
        return "Hóa đơn", 0.3

    # 1. Tìm dòng có từ khóa cửa hàng / thương hiệu trên toàn bộ hóa đơn
    for idx, line in enumerate(lines):
        norm = _strip_accents(line)
        if _is_header_line(norm):
            continue
        if any(bad in norm for bad in ('CUSTOMERSERVICE', 'POWERED BY', '@', 'WWW.', 'HTTP', 'PASS WIFI')):
            continue
        if any(kw in norm for kw in MERCHANT_KEYWORDS):
            # Tránh dòng món hàng có giá tiền (vd "1 Phin Sua Da 45.000")
            if _extract_amounts_from_line(line):
                continue
            return _clean_merchant_display(line), 0.9

    # 2. Nếu có word_data (bounding box), ưu tiên dòng đầu có cỡ chữ lớn nhất
    line_heights: Dict[int, float] = {}
    if word_data:
        for idx, line in enumerate(lines[:6]):
            tokens = [t.lower() for t in line.split() if len(t) >= 2]
            matched_h = [w['height'] for w in word_data if w.get('text', '').lower() in tokens and w.get('height', 0) > 0]
            if matched_h:
                line_heights[idx] = sum(matched_h) / len(matched_h)

    # 3. Xét các dòng đầu không phải header / metadata / số tiền
    candidates = []
    for idx, line in enumerate(lines[:8]):
        norm = _strip_accents(line)
        if _is_header_line(norm) or _is_metadata_line(norm):
            continue
        if _extract_amounts_from_line(line):
            continue
        num_letters = sum(c.isalpha() for c in line)
        if num_letters >= 3:
            candidates.append({
                'line': line,
                'index': idx,
                'height': line_heights.get(idx, 0.0),
                'num_letters': num_letters,
            })

    if candidates:
        best = max(candidates, key=lambda x: (x['height'], -x['index'], x['num_letters']))
        return _clean_merchant_display(best['line']), 0.65

    # Fallback cuối cùng
    for line in lines:
        if not _is_header_line(_strip_accents(line)):
            return _clean_merchant_display(line), 0.35
    return _clean_merchant_display(lines[0]), 0.3


def extract_total_amount(lines: List[str], word_data: List[Dict]) -> Tuple[int, float]:
    """
    Trích xuất tổng tiền cuối cùng thực trả:
    1. Bỏ qua dòng tiêu đề (HÓA ĐƠN THANH TOÁN), SĐT, Pass Wifi, Số HĐ
    2. Ưu tiên dòng có từ khóa tổng mạnh (TỔNG TIỀN, TỔNG CỘNG, TOTAL, PHẢI TRẢ)
       và lấy số tiền cuối cùng / lớn nhất trên dòng đó (ưu tiên dòng tổng cuối cùng)
    3. Dự phòng: dòng SUBTOTAL/THÀNH TIỀN, hoặc số tiền hợp lệ lớn nhất/cuối cùng
    """
    strong_candidates = []
    normal_total_candidates = []
    subtotal_candidates = []
    fallback_candidates = []

    for i, line in enumerate(lines):
        norm = _strip_accents(line)
        if _is_header_line(norm):
            continue
        if _is_discount_line(norm):
            continue
        # Bỏ qua dòng SĐT / Wifi / Số HĐ / Mã Check (nhưng giữ dòng thanh toán VietQR/Transfer)
        if any(k in norm for k in ('SDT', 'TEL', 'HOTLINE', 'PASS WIFI', 'WIFI', 'SO HD', 'MA HD', 'CHECK:', 'CHECK ', 'SHOPID', 'MST')):
            continue

        amounts = _extract_amounts_from_line(line, allow_negative=False)
        if not amounts:
            continue

        # Trên 1 dòng tổng, số tiền tổng nằm cuối dòng (và thường là số lớn nhất trên dòng)
        line_amount = max(amounts)

        if any(kw in norm for kw in STRONG_TOTAL_KEYWORDS):
            strong_candidates.append({'amount': line_amount, 'conf': 0.95, 'line_idx': i})
        elif any(kw in norm for kw in TOTAL_KEYWORDS):
            normal_total_candidates.append({'amount': line_amount, 'conf': 0.88, 'line_idx': i})
        elif any(kw in norm for kw in SUBTOTAL_KEYWORDS):
            subtotal_candidates.append({'amount': line_amount, 'conf': 0.78, 'line_idx': i})
        elif not _is_metadata_line(norm):
            fallback_candidates.append({'amount': line_amount, 'conf': 0.45, 'line_idx': i})

    if strong_candidates:
        # Lấy dòng tổng mạnh xuất hiện sau cùng (thường là tổng sau giảm giá/VAT)
        best = strong_candidates[-1]
        return best['amount'], best['conf']

    if normal_total_candidates:
        best = normal_total_candidates[-1]
        return best['amount'], best['conf']

    if subtotal_candidates:
        best = subtotal_candidates[-1]
        return best['amount'], best['conf']

    if fallback_candidates:
        # Ưu tiên số tiền nằm gần cuối hóa đơn
        best = max(fallback_candidates, key=lambda x: (x['line_idx'], x['amount']))
        return best['amount'], best['conf']

    return 0, 0.1


def extract_transaction_date(text: str) -> Tuple[Optional[str], float]:
    """
    Trích xuất ngày giờ giao dịch (hỗ trợ DD/MM/YYYY, DD-MM-YYYY, DD.MM.YYYY, YYYY-MM-DD và AM/PM).
    """
    date_patterns = [
        (r'(\d{4})[/-](\d{1,2})[/-](\d{1,2})', 'YMD', 0.95),
        (r'(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})', 'DMY4', 0.90),
        (r'(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2})(?!\d)', 'DMY2', 0.80),
    ]
    time_pattern = r'(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)?'

    best_match = None
    best_conf = 0.0
    now = datetime.now()

    for pattern, fmt, base_conf in date_patterns:
        for match in re.finditer(pattern, text):
            try:
                g1, g2, g3 = match.groups()
                if fmt == 'YMD':
                    year, month, day = int(g1), int(g2), int(g3)
                elif fmt == 'DMY4':
                    day, month, year = int(g1), int(g2), int(g3)
                else:
                    day, month, yy = int(g1), int(g2), int(g3)
                    year = (2000 + yy) if yy < 50 else (1900 + yy)

                dt = datetime(year, month, day, 12, 0, 0)
                conf = base_conf

                # Tìm giờ gần vị trí ngày
                start_pos = max(0, match.start() - 40)
                end_pos = min(len(text), match.end() + 45)
                context = text[start_pos:end_pos]
                time_match = re.search(time_pattern, context, re.IGNORECASE)
                if time_match:
                    hour = int(time_match.group(1))
                    minute = int(time_match.group(2))
                    ampm = (time_match.group(4) or '').upper()
                    if ampm == 'PM' and 1 <= hour < 12:
                        hour += 12
                    elif ampm == 'AM' and hour == 12:
                        hour = 0
                    if 0 <= hour <= 23 and 0 <= minute <= 59:
                        dt = dt.replace(hour=hour, minute=minute)
                        conf = min(0.98, conf + 0.05)

                # Không lấy ngày ở tương lai hoặc quá 5 năm trước
                if dt > now or (now - dt).days > 365 * 5:
                    continue

                if conf > best_conf:
                    best_match = dt.isoformat(timespec='seconds')
                    best_conf = conf
            except (ValueError, IndexError):
                continue

    if best_match:
        return best_match, best_conf

    return now.isoformat(timespec='seconds'), 0.2


def extract_items(lines: List[str], total_amount: int, category: str) -> List[Dict[str, Any]]:
    """
    Trích xuất danh sách món hàng thông minh:
    - Hỗ trợ format 2 dòng: dòng N = tên món, dòng N+1 = '2 x 15.000'
    - Hỗ trợ format 1 dòng bảng iPOS/POS: '1 Cold brew nguyên bản 1 55,000 55,000' hoặc '1 Phin Sua Da L 45.000'
    - Hỗ trợ hóa đơn 1 món (amount == total_amount) và hóa đơn có coupon giảm giá
    - Lọc sạch metadata (SĐT, Pass Wifi, Số HĐ, Ngày, Phương thức thanh toán)
    """
    items: List[Dict[str, Any]] = []
    total_discount = 0

    for i, line in enumerate(lines):
        stripped = line.strip()
        if len(stripped) < 3:
            continue

        norm = _strip_accents(stripped)

        # Ghi nhận dòng giảm giá / coupon riêng, không đưa thành món hàng
        if _is_discount_line(norm):
            neg_amts = _extract_amounts_from_line(stripped, allow_negative=True)
            for a in neg_amts:
                total_discount += abs(a)
            continue

        # Bỏ qua header, tổng, subtotal, thuế, table header, metadata
        if (
            _is_header_line(norm)
            or _is_metadata_line(norm)
            or any(kw in norm for kw in TOTAL_KEYWORDS + SUBTOTAL_KEYWORDS + TAX_KEYWORDS + TABLE_HEADER_KEYWORDS)
        ):
            continue

        # CASE A: Format 2 dòng — dòng hiện tại chỉ có "2 x 15.000" hoặc "1 x 35,000"
        two_line_match = re.match(r'^(\d{1,2})\s*[xX×]\s*(\d{1,3}(?:[.,]\d{3})+|\d{4,8})(?:\s*(?:đ|d|vnd))?$', stripped, re.IGNORECASE)
        if two_line_match:
            qty = max(1, int(two_line_match.group(1)))
            unit_price = int(two_line_match.group(2).replace('.', '').replace(',', ''))
            amount = qty * unit_price
            item_name = ""
            if i > 0:
                prev_line = lines[i - 1].strip()
                prev_norm = _strip_accents(prev_line)
                if (
                    len(prev_line) >= 2
                    and not _is_header_line(prev_norm)
                    and not _is_metadata_line(prev_norm)
                    and not _extract_amounts_from_line(prev_line)
                ):
                    item_name = prev_line
            if item_name and unit_price >= 1000:
                items.append({
                    'name': item_name[:60],
                    'quantity': qty,
                    'unit_price': unit_price,
                    'amount': amount,
                    'category': category,
                })
            continue

        # CASE B: Format 1 dòng có số tiền
        amounts = _extract_amounts_from_line(stripped, allow_negative=False)
        if not amounts:
            continue

        # Thành tiền thường là số tiền cuối cùng trên dòng
        item_price = amounts[-1]
        # Cho phép <= total_amount (hỗ trợ hóa đơn 1 món), hoặc > total khi có coupon giảm giá
        if total_amount > 0 and item_price > max(total_amount * 3, total_amount + 500000):
            continue

        # Tách tên món: bỏ số thứ tự/số lượng đầu dòng (vd "1 Phin Sua Da L 45.000")
        name_part = re.sub(r'^\s*\d{1,2}[.)]?\s+', '', stripped)
        # Cắt phần từ cụm giá/SL trở về cuối dòng
        price_token_match = re.search(r'(?:\s+\d{1,2}\s+)?(?:\d{1,3}(?:[.,]\d{3})+|\d{4,9})', name_part)
        if price_token_match:
            item_name = name_part[:price_token_match.start()].strip(' -|:\t')
        else:
            item_name = re.sub(r'\d+.*', '', name_part).strip(' -|:\t')

        if len(item_name) < 2 or sum(c.isalpha() for c in item_name) < 2:
            continue

        # Tìm số lượng hợp lệ (1..50): nằm ở đầu dòng hoặc ngay trước đơn giá
        quantity = 1
        unit_price = item_price
        if len(amounts) >= 2 and amounts[-2] > 0 and item_price % amounts[-2] == 0:
            ratio = item_price // amounts[-2]
            if 1 <= ratio <= 50:
                quantity = ratio
                unit_price = amounts[-2]
        else:
            qty_mid = re.search(r'\s(\d{1,2})\s+(?:\d{1,3}(?:[.,]\d{3})+|\d{4,9})', stripped)
            if qty_mid:
                q = int(qty_mid.group(1))
                if 1 <= q <= 50:
                    quantity = q
                    unit_price = item_price // q if item_price >= q else item_price
            else:
                qty_lead = re.match(r'^\s*(\d{1,2})\s+[A-Za-zÀ-ỹ]', stripped)
                if qty_lead:
                    q = int(qty_lead.group(1))
                    if 1 <= q <= 20:
                        quantity = q
                        unit_price = item_price // q if item_price >= q else item_price

        items.append({
            'name': item_name[:60],
            'quantity': quantity,
            'unit_price': unit_price,
            'amount': item_price,
            'category': category,
        })

    # Nếu hóa đơn có coupon giảm giá (vd Phin Sua Da 45.000 - Coupon 29.000 = 16.000),
    # đồng bộ số tiền thực trả cho item để không bị lưu nhầm giá gốc trước giảm giá
    if items and total_amount > 0 and total_discount > 0:
        raw_sum = sum(it['amount'] for it in items)
        if abs((raw_sum - total_discount) - total_amount) <= max(1000, int(total_amount * 0.02)):
            if len(items) == 1:
                items[0]['amount'] = total_amount
                items[0]['unit_price'] = total_amount // max(1, items[0]['quantity'])
                if 'giảm giá' not in items[0]['name'].lower():
                    items[0]['name'] = f"{items[0]['name']} (sau giảm {total_discount:,}đ)"[:70]

    # Fallback: không parse được món lẻ thì tạo 1 item tổng
    if not items and total_amount > 0:
        items.append({
            'name': 'Tổng hóa đơn',
            'quantity': 1,
            'unit_price': total_amount,
            'amount': total_amount,
            'category': category,
        })

    return items


def _categorize(text_upper: str, categories: List[str]) -> str:
    """
    Phân loại hóa đơn không phân biệt dấu tiếng Việt và ánh xạ chính xác vào danh sách categories
    (hỗ trợ cả 12 danh mục SQLite lẫn 9 danh mục rút gọn).
    """
    norm_text = _strip_accents(text_upper)

    keyword_groups = [
        ('Cà phê', [
            'CAFE', 'CA PHE', 'COFFEE', 'HIGHLANDS', 'PHUC LONG', 'STARBUCKS',
            'THE COFFEE HOUSE', 'KATINAT', 'COLD BREW', 'PHIN SUA', 'CA CAO', 'CACAO',
            'TRA SUA', 'TRA DAO', 'CAPPUCCINO', 'LATTE', 'ESPRESSO', 'TINY CAFE'
        ]),
        ('Thực phẩm', [
            'WINMART', 'COOPMART', 'BACH HOA XANH', 'SIEU THI', 'THUC PHAM',
            'CIRCLE K', 'GS25', 'FAMILYMART', 'DI CHO', 'RAU CU'
        ]),
        ('Ăn uống', [
            'PHO ', 'PHO\n', 'COM ', 'BUN ', 'BANH MI', 'PIZZA', 'LAU ', 'BBQ',
            'NHA HANG', 'QUAN AN', 'GRABFOOD', 'SHOPEEFOOD', 'BISTRO', 'QUAY NONG', 'BAKERY'
        ]),
        ('Đi lại', [
            'XANG', 'PETROL', 'PETROLIMEX', 'GRAB', 'BE BIKE', 'BE CAR', 'XANH SM',
            'TAXI', 'GUI XE', 'VE XE', 'BOT ', 'TOLL'
        ]),
        ('Mua sắm', [
            'SHOPEE', 'LAZADA', 'TIKTOK', 'QUAN AO', 'GIAY', 'MY PHAM', 'THOI TRANG', 'UNIQLO'
        ]),
        ('Hóa đơn sinh hoạt', [
            'TIEN DIEN', 'EVN', 'DIEN LUC', 'NUOC SACH', 'INTERNET', 'VNPT', 'VIETTEL', 'FPT', 'TIEN NHA'
        ]),
        ('Giải trí', [
            'CGV', 'LOTTE CINEMA', 'XEM PHIM', 'KARAOKE', 'NETFLIX', 'SPOTIFY', 'GAME'
        ]),
        ('Sức khỏe', [
            'PHARMACITY', 'LONG CHAU', 'NHA THUOC', 'THUOC', 'BENH VIEN', 'PHARMACY', 'KHAM BENH'
        ]),
        ('Giáo dục', [
            'HOC PHI', 'KHOA HOC', 'NHA SACH', 'FAHASA', 'GIAO DUC', 'DAI HOC'
        ]),
    ]

    for logical_cat, words in keyword_groups:
        if any(w in norm_text for w in words):
            return map_category_to_allowed(logical_cat, categories)

    return map_category_to_allowed('Khác', categories)


def extract_payment_method(lines: List[str]) -> Dict[str, Any]:
    """
    Nhận diện phương thức thanh toán từ nội dung text OCR hóa đơn.
    Phân biệt rõ:
    - CASH (Tiền mặt) -> hợp lệ để ghi nhận chi tiêu OCR
    - QR (VietQR / VietQRPay / QRPay / VNPay-QR...) -> không hợp lệ
    - TRANSFER (Chuyển khoản / TRANSFER / Internet Banking...) -> không hợp lệ
    - CARD (Visa / Mastercard / ATM / Quẹt thẻ / Apple Pay...) -> không hợp lệ
    - E_WALLET (MoMo / ZaloPay / VNPay / ShopeePay...) -> không hợp lệ
    - OTHER_NON_CASH / UNKNOWN -> không hợp lệ

    Bỏ qua các dòng gây dương tính giả:
    - QR xuất hóa đơn điện tử / tải app thành viên / khảo sát
    - Mã thu ngân kiểu "Thu ngân: CASH2" / "Cashier"
    - Số thẻ bàn ("Bàn: Thẻ 3 - Thẻ"), mã máy ("POS01"), thẻ thành viên
    """
    if not lines:
        return build_payment_method_info('UNKNOWN')

    ignore_qr_hints = (
        'XUAT HOA DON', 'HOA DON DIEN TU', 'XUATHOADON', 'CUNG CAP THONG TIN',
        'TAI APP', 'APP THANH VIEN', 'CHIA SE Y KIEN', 'KHAO SAT', 'DANH GIA',
        'FEEDBACK', 'SURVEY', 'E-INVOICE', 'EINVOICE', 'VAT INVOICE', 'HOA DON GTGT',
        'PASS WIFI', 'PASSWORD WIFI', 'WIFI:',
    )
    cashier_or_table_hints = (
        'THU NGAN', 'CASHIER', 'NHAN VIEN', 'NV:', 'KHACH HANG', 'MEMBER',
        'PAGER', 'SHOPID', 'BAN:', 'TABLE', 'THE THANH VIEN', 'THE TICH DIEM',
        'THE RUNG',
    )

    qr_keywords = (
        'VIETQRPAY', 'VIETQR', 'QRPAY', 'QR PAY', 'VNPAY-QR', 'VNPAY QR',
        'MOMO QR', 'ZALOPAY QR', 'BANK QR', 'PAY QR', 'TT QR',
        'THANH TOAN QR', 'THANH TOAN QUA QR', 'THANH TOAN (QR)',
        'MA QR THANH TOAN', 'QR CODE THANH TOAN', 'QUOC TE QR',
    )
    ewallet_keywords = (
        'MOMO', 'ZALOPAY', 'ZALO PAY', 'VNPAY', 'VN PAY', 'SHOPEEPAY', 'SHOPEE PAY',
        'AIRPAY', 'GRABPAY', 'GRAB PAY', 'MOCA', 'SMARTPAY', 'VIETTEL MONEY',
        'VIETTELPAY', 'VNPT PAY', 'PAYOO', 'FOXPAY', 'TRUEMONEY', '9PAY',
        'VI DIEN TU', 'E-WALLET', 'EWALLET',
    )
    transfer_keywords = (
        'TRANSFER', 'CHUYEN KHOAN', 'BANK TRANSFER', 'INTERNET BANKING',
        'MOBILE BANKING', 'EBANKING', 'IBFT', 'NAPAS 247', 'TT CHUYEN KHOAN',
        'THANH TOAN (CK)', 'THANH TOAN CK', 'HTTT: CK', 'TT CK',
    )
    card_keywords = (
        'VISA', 'MASTERCARD', 'MASTER CARD', 'JCB', 'AMEX', 'AMERICAN EXPRESS',
        'NAPAS', 'QUET THE', 'THE ATM', 'THE TIN DUNG', 'THE GHI NO',
        'THE NGAN HANG', 'THE QUOC TE', 'THE NOI DIA', 'CREDIT CARD', 'DEBIT CARD',
        'CARD PAYMENT', 'TT THE', 'THANH TOAN THE', 'THANH TOAN (CARD)',
        'THANH TOAN (THE)', 'APPLE PAY', 'GOOGLE PAY', 'SAMSUNG PAY',
        'CONTACTLESS', 'MPOS', 'PAYWAVE', 'PAYPASS',
    )
    other_non_cash_keywords = (
        'TRA SAU', 'PAYLATER', 'POSTPAID', 'DOI DIEM', 'DIEM THUONG', 'LOYALTY POINT',
    )
    strong_cash_keywords = (
        'TIEN MAT', 'TT TIEN MAT', 'THANH TOAN TIEN MAT', 'THANH TOAN (TIEN MAT)',
        'THANH TOAN (CASH)', 'BY CASH', 'PAID CASH', 'CASH TENDERED',
        'CHANGE BACK', 'CHANGE DUE', 'TIEN THOI', 'TIEN TRA LAI',
    )

    non_cash_matches: List[Tuple[int, int, str, str]] = []  # (priority, line_idx, method, raw_line)
    strong_cash_matches: List[Tuple[int, str]] = []
    support_cash_matches: List[Tuple[int, str]] = []

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        norm = _strip_accents(stripped)

        # Bỏ qua dòng metadata thu ngân / bàn / wifi / thẻ thành viên
        if any(h in norm for h in cashier_or_table_hints):
            continue

        is_einvoice_or_app_qr = any(h in norm for h in ignore_qr_hints)
        amounts_on_line = _extract_amounts_from_line(stripped, allow_negative=False)

        # 1. QR Payment (loại trừ dòng QR xuất hóa đơn điện tử / tải app)
        if not is_einvoice_or_app_qr:
            if any(kw in norm for kw in qr_keywords):
                non_cash_matches.append((1, idx, 'QR', stripped))
                continue
            if re.search(r'\bQR\b', norm) and (
                amounts_on_line
                or any(k in norm for k in ('THANH TOAN', 'HTTT', 'PHUONG THUC', 'HINH THUC', 'PAY', '+'))
            ):
                non_cash_matches.append((1, idx, 'QR', stripped))
                continue

        # 2. Ví điện tử (E-Wallet)
        if any(kw in norm for kw in ewallet_keywords):
            non_cash_matches.append((2, idx, 'E_WALLET', stripped))
            continue

        # 3. Chuyển khoản (Transfer)
        if any(kw in norm for kw in transfer_keywords) or (
            re.search(r'\bCK\b', norm)
            and (amounts_on_line or any(k in norm for k in ('THANH TOAN', 'HTTT', 'PHUONG THUC', 'HINH THUC', '+')))
        ):
            non_cash_matches.append((3, idx, 'TRANSFER', stripped))
            continue

        # 4. Thẻ ngân hàng / POS / Contactless (tránh POS01, số thẻ bàn)
        if any(kw in norm for kw in card_keywords):
            non_cash_matches.append((4, idx, 'CARD', stripped))
            continue
        if (
            re.search(r'\b(ATM|CARD|CREDIT|DEBIT)\b', norm)
            and not re.search(r'\bPOS\d+\b', norm)
            and (amounts_on_line or any(k in norm for k in ('THANH TOAN', 'HTTT', 'PHUONG THUC', 'HINH THUC', 'PAY', '+')))
        ):
            non_cash_matches.append((4, idx, 'CARD', stripped))
            continue

        # 5. Phương thức không dùng tiền mặt khác
        if any(kw in norm for kw in other_non_cash_keywords):
            non_cash_matches.append((5, idx, 'OTHER_NON_CASH', stripped))
            continue

        # 6. Tiền mặt (Strong CASH)
        if any(kw in norm for kw in strong_cash_keywords) or (
            re.search(r'\bCASH\b(?!\d)', norm) and 'CASHBACK' not in norm and 'CASHIER' not in norm
        ):
            strong_cash_matches.append((idx, stripped))
            continue

        # 7. Dấu hiệu phụ của Tiền mặt (chỉ tính nếu có số tiền > 0 và KHÔNG có phương thức phi tiền mặt)
        if any(kw in norm for kw in ('TIEN KHACH DUA', 'KHACH DUA', 'TIEN THUA')):
            # Hỗ trợ cả số có dấu cách ngăn ngàn (vd "48 000")
            has_pos_amount = bool(amounts_on_line) or bool(re.search(r'\b\d{1,3}\s\d{3}\b', stripped))
            if has_pos_amount:
                support_cash_matches.append((idx, stripped))

    # Ưu tiên an toàn: nếu phát hiện bất kỳ phương thức phi tiền mặt nào -> TỪ CHỐI (không cho lọt qua làm Tiền mặt)
    if non_cash_matches:
        non_cash_matches.sort(key=lambda x: (x[0], -x[1]))
        _, _, method_code, evidence_line = non_cash_matches[0]
        return build_payment_method_info(method_code, evidence_line)

    if strong_cash_matches:
        _, evidence_line = strong_cash_matches[-1]
        return build_payment_method_info('CASH', evidence_line)

    if support_cash_matches:
        _, evidence_line = support_cash_matches[0]
        return build_payment_method_info('CASH', evidence_line)

    return build_payment_method_info('UNKNOWN')


def parse_receipt_text(text: str, categories: Optional[List[str]] = None, word_data: Optional[List[Dict]] = None) -> Dict[str, Any]:
    """
    Parse text OCR thành dữ liệu hóa đơn có cấu trúc.
    """
    categories = categories or DEFAULT_CATEGORIES
    if word_data is None:
        word_data = []

    text_upper = text.upper()
    lines = [line.strip() for line in text.split('\n') if line.strip()]

    merchant, merchant_conf = extract_merchant_name(lines, word_data)
    total_amount, total_conf = extract_total_amount(lines, word_data)
    category = _categorize(text_upper, categories)
    timestamp, date_conf = extract_transaction_date(text)
    items = extract_items(lines, total_amount, category)
    payment_info = extract_payment_method(lines)

    # Nếu chưa tìm được total_amount nhưng bóc được items, lấy tổng items
    items_sum = sum(item['amount'] for item in items)
    if total_amount == 0 and items_sum > 0:
        total_amount = items_sum
        total_conf = max(total_conf, 0.55)

    overall_conf = round(
        merchant_conf * 0.30 +
        total_conf * 0.40 +
        date_conf * 0.20 +
        (0.85 if (items and items[0]['name'] != 'Tổng hóa đơn') else 0.50) * 0.10,
        4
    )

    warnings = []
    if merchant_conf < 0.7:
        warnings.append(f"Độ tin cậy tên cửa hàng thấp ({merchant_conf:.0%})")
    if total_conf < 0.7:
        warnings.append(f"Độ tin cậy tổng tiền thấp ({total_conf:.0%})")
    if date_conf < 0.5:
        warnings.append(f"Không tìm thấy ngày giao dịch rõ ràng ({date_conf:.0%})")
    if len(items) == 1 and items[0]['name'] == 'Tổng hóa đơn':
        warnings.append("Không tách được món riêng lẻ, đang gom thành 1 dòng tổng hóa đơn")
    if items_sum > 0 and total_amount > 0 and abs(items_sum - total_amount) > max(1000, int(total_amount * 0.05)):
        warnings.append(f"Tổng các món ({items_sum:,}đ) khác tổng hóa đơn ({total_amount:,}đ)")

    return {
        'merchant': merchant,
        'total_amount': total_amount,
        'timestamp': timestamp,
        'category': category,
        'items': items,
        'confidence': overall_conf,
        'field_confidence': {
            'merchant': merchant_conf,
            'total': total_conf,
            'date': date_conf,
        },
        'source': 'tesseract_ocr',
        'warnings': warnings,
        'raw_text': text[:500],
        **payment_info,
    }


def _run_tesseract_attempts(image_bytes: bytes, categories: List[str]) -> List[Dict[str, Any]]:
    """Chạy chiến lược 3 mức tiền xử lý offline với Tesseract: light -> balanced -> aggressive (OpenCV)."""
    results: List[Dict[str, Any]] = []
    if not TESSERACT_AVAILABLE:
        return results

    attempts = [
        ('light', 'tesseract_ocr_light'),
        ('balanced', 'tesseract_ocr_balanced'),
        ('aggressive', 'tesseract_ocr_aggressive'),
    ]
    for mode, source_tag in attempts:
        # Bỏ qua bước nặng hơn nếu bước trước đã đạt độ tin cậy cao và có tổng tiền
        if results:
            best_so_far = max(results, key=lambda r: (r['total_amount'] > 0, r['confidence']))
            if best_so_far['total_amount'] > 0 and best_so_far['confidence'] >= 0.75:
                break
        try:
            logger.info(f"=== Tesseract Attempt ({mode}) ===")
            img_proc = preprocess_image(BytesIO(image_bytes), mode=mode)
            text, word_data = ocr_with_tesseract(img_proc)
            if not text or not text.strip():
                continue
            res = parse_receipt_text(text, categories, word_data)
            res['source'] = source_tag
            results.append(res)
            logger.info(
                f"Tesseract ({mode}): confidence={res['confidence']:.0%}, total={res['total_amount']:,}đ"
            )
        except Exception as e:
            logger.warning(f"Tesseract ({mode}) failed: {e}")
    return results


def scan_receipt_simple(image_bytes: bytes, categories: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    Điều phối OCR đa tầng không trả dữ liệu giả:
    - Mặc định (online có GEMINI_API_KEY và không bật OCR_PREFER_OFFLINE=1):
      1. Gemini Vision AI (google-genai) — bóc tách JSON có cấu trúc tiếng Việt chính xác cao
      2. Dự phòng offline: Tesseract 3 bước (light -> balanced -> aggressive OpenCV)
      3. Dự phòng cuối: OCR.space API
    - Khi bật OCR_PREFER_OFFLINE=1 hoặc không có GEMINI_API_KEY:
      1. Tesseract 3 bước (light -> balanced -> aggressive OpenCV)
      2. Gemini Vision (nếu có key và Tesseract yếu/không khả dụng)
      3. OCR.space API
    """
    categories = categories or DEFAULT_CATEGORIES
    prefer_offline = str(os.environ.get("OCR_PREFER_OFFLINE", "0")).strip().lower() in ("1", "true", "yes")
    has_gemini = GEMINI_AVAILABLE and bool(_resolve_gemini_api_key())

    results: List[Dict[str, Any]] = []

    # 1. Nếu ưu tiên Gemini Vision (mặc định khi có API key)
    if has_gemini and not prefer_offline:
        try:
            logger.info("=== Tier 1: Gemini Vision (google-genai) ===")
            gem_res = scan_receipt_gemini(image_bytes, categories)
            if gem_res.get('total_amount', 0) > 0 or gem_res.get('items'):
                return gem_res
            results.append(gem_res)
        except Exception as e:
            logger.warning(f"Gemini Vision thất bại, chuyển sang fallback offline/API: {e}")

    # 2. Tầng Offline: Tesseract 3 mức (light -> balanced -> aggressive OpenCV)
    if TESSERACT_AVAILABLE:
        results.extend(_run_tesseract_attempts(image_bytes, categories))

    # 3. Nếu đang ở chế độ prefer_offline nhưng Tesseract không có hoặc kết quả yếu, thử Gemini Vision
    best_offline_ok = any(r['total_amount'] > 0 and r['confidence'] >= 0.72 for r in results)
    if has_gemini and prefer_offline and not best_offline_ok:
        try:
            logger.info("=== Fallback: Gemini Vision (google-genai) ===")
            gem_res = scan_receipt_gemini(image_bytes, categories)
            results.append(gem_res)
        except Exception as e:
            logger.warning(f"Gemini Vision fallback thất bại: {e}")

    # 4. Tầng dự phòng cuối: OCR.space API (khi chưa có kết quả hoặc mọi tầng đều total == 0)
    if not results or all(r['total_amount'] == 0 for r in results):
        try:
            logger.info("=== Fallback cuối: OCR.space API ===")
            img_light = preprocess_image(BytesIO(image_bytes), mode='light')
            text = ocr_with_api(img_light)
            if text and text.strip():
                api_res = parse_receipt_text(text, categories, [])
                api_res['source'] = 'ocr_space_api'
                results.append(api_res)
                logger.info(
                    f"OCR.space API: confidence={api_res['confidence']:.0%}, total={api_res['total_amount']:,}đ"
                )
        except Exception as e:
            logger.warning(f"OCR.space API failed: {e}")

    if not results:
        raise ValueError("Không đọc được nội dung hóa đơn từ ảnh sau tất cả các tầng nhận diện")

    results.sort(key=lambda x: (x['total_amount'] > 0, x['confidence']), reverse=True)
    best_result = results[0]

    logger.info(
        f"✓ Best OCR result: {best_result['source']}, {best_result['merchant']}, "
        f"{best_result['total_amount']:,}đ, confidence={best_result['confidence']:.0%}, "
        f"{len(best_result.get('items') or [])} món"
    )
    return best_result


def scan_with_fallback(image_bytes: bytes, categories: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    Hàm điều phối chính cho Flask API.
    Tuân thủ nguyên tắc trung thực dữ liệu (No Hallucinated Mock Receipt):
    nếu mọi tầng OCR đều thất bại sẽ raise RuntimeError kèm hướng dẫn xử lý.
    """
    try:
        return scan_receipt_simple(image_bytes, categories)
    except Exception as e:
        logger.error(f"OCR thất bại: {e}")

        error_msg = "Không thể nhận diện hóa đơn.\n\n"
        if not TESSERACT_AVAILABLE:
            error_msg += "⚠️ Tesseract OCR cục bộ chưa được cài đặt trên máy.\n"
        if not (GEMINI_AVAILABLE and _resolve_gemini_api_key()):
            error_msg += "⚠️ Chưa cấu hình GEMINI_API_KEY cho Gemini Vision.\n"

        error_msg += "\n🔧 Hướng dẫn khắc phục:\n"
        error_msg += "1. Kiểm tra kết nối Internet và GEMINI_API_KEY trong file .env\n"
        error_msg += "2. Hoặc cài Tesseract OCR để quét offline (xem docs/CAI_DAT_TESSERACT.md)\n"
        error_msg += "3. Chụp lại hóa đơn đủ sáng, rõ nét, không bị lóa\n"
        error_msg += "4. Hoặc nhập thủ công bằng form bên dưới\n\n"
        error_msg += f"Chi tiết lỗi: {str(e)}"
        raise RuntimeError(error_msg)


# =============================================================================
# PHASE 2: TESSERACT CHỈ ĐỌC TỔNG TIỀN & SO SÁNH 2 NGUỒN
# =============================================================================

def tesseract_extract_total_only(image_bytes: bytes, categories: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    Dùng Tesseract CHỈ ĐỂ ĐỌC TỔNG TIỀN (không parse items), kèm metadata cơ bản
    (merchant, timestamp/date, category, payment_method) làm dự phòng khi Gemini không khả dụng.
    """
    if not TESSERACT_AVAILABLE:
        return {'total_vnd': None, 'confidence': 0.0, 'total_evidence': None, 'source': 'tesseract_unavailable'}

    allowed_categories = categories or DEFAULT_CATEGORIES

    try:
        # Thử 3 mức tiền xử lý: light -> balanced -> aggressive
        modes = ['light', 'balanced', 'aggressive']
        best_result: Dict[str, Any] = {'total_vnd': None, 'confidence': 0.0, 'total_evidence': None}

        for mode in modes:
            try:
                img_processed = preprocess_image(BytesIO(image_bytes), mode=mode)
                text, word_data = ocr_with_tesseract(img_processed)
                if not text or not text.strip():
                    continue

                lines = [ln.strip() for ln in text.split('\n') if ln.strip()]
                total_amount, conf = extract_total_amount(lines, word_data)

                if total_amount > 0 and conf > best_result['confidence']:
                    # Tìm dòng chứa tổng tiền để lưu làm evidence
                    total_evidence = None
                    for line in lines:
                        norm = _strip_accents(line)
                        if any(kw in norm for kw in STRONG_TOTAL_KEYWORDS + TOTAL_KEYWORDS):
                            amounts = _extract_amounts_from_line(line, allow_negative=False)
                            if amounts and total_amount in amounts:
                                total_evidence = line.strip()[:200]
                                break

                    merchant, _ = extract_merchant_name(lines, word_data)
                    timestamp_val, date_conf = extract_transaction_date(text)
                    category_val = _categorize(text.upper(), allowed_categories)
                    payment_info = extract_payment_method(lines)

                    best_result = {
                        'total_vnd': total_amount,
                        'confidence': conf,
                        'total_evidence': total_evidence,
                        'merchant': merchant if merchant and merchant != "Hóa đơn" else None,
                        'timestamp': timestamp_val if date_conf >= 0.5 else None,
                        'date': timestamp_val.split('T')[0] if (timestamp_val and date_conf >= 0.5) else None,
                        'category': category_val,
                        'source': f'tesseract_{mode}',
                        **payment_info,
                    }

                    # Nếu đã đạt confidence cao, dừng sớm
                    if conf >= 0.9:
                        break
            except Exception as e:
                logger.warning(f"Tesseract {mode} failed: {e}")
                continue

        return best_result if best_result['total_vnd'] else {
            'total_vnd': None, 'confidence': 0.0, 'total_evidence': None, 'source': 'tesseract_failed'
        }

    except Exception as e:
        logger.error(f"Tesseract extract total error: {e}")
        return {'total_vnd': None, 'confidence': 0.0, 'total_evidence': None, 'source': 'tesseract_error'}


def compare_ocr_results(gemini_total: Optional[int], tesseract_total: Optional[int]) -> Dict[str, Any]:
    """
    So sánh 2 nguồn OCR (Gemini vs Tesseract) và trả về trạng thái.
    
    Returns:
        {
            'status': 'match' | 'mismatch' | 'single_source' | 'not_found',
            'final_total': int hoặc None,
            'gemini_total': int hoặc None,
            'tesseract_total': int hoặc None,
            'diff_percent': float hoặc None,
            'message': str
        }
    """
    has_gemini = gemini_total is not None and gemini_total > 0
    has_tesseract = tesseract_total is not None and tesseract_total > 0

    if not has_gemini and not has_tesseract:
        return {
            'status': 'not_found',
            'final_total': None,
            'gemini_total': None,
            'tesseract_total': None,
            'diff_percent': None,
            'message': 'Không nguồn OCR nào đọc được tổng tiền. Vui lòng nhập thủ công.'
        }

    if has_gemini and not has_tesseract:
        return {
            'status': 'single_source',
            'final_total': gemini_total,
            'gemini_total': gemini_total,
            'tesseract_total': None,
            'diff_percent': None,
            'message': 'Chỉ Gemini AI đọc được. Vui lòng kiểm tra kỹ trước khi lưu.'
        }

    if has_tesseract and not has_gemini:
        return {
            'status': 'single_source',
            'final_total': tesseract_total,
            'gemini_total': None,
            'tesseract_total': tesseract_total,
            'diff_percent': None,
            'message': 'Chỉ Tesseract đọc được. Vui lòng kiểm tra kỹ trước khi lưu.'
        }

    # Cả 2 đều đọc được, so sánh
    if gemini_total == tesseract_total:
        return {
            'status': 'match',
            'final_total': gemini_total,
            'gemini_total': gemini_total,
            'tesseract_total': tesseract_total,
            'diff_percent': 0.0,
            'message': f'✓ Gemini và Tesseract đều đọc {gemini_total:,}đ. Tin cậy cao!'
        }

    # Lệch nhau
    diff = abs(gemini_total - tesseract_total)
    avg = (gemini_total + tesseract_total) / 2
    diff_percent = (diff / avg * 100) if avg > 0 else 100.0

    # Chọn final_total: ưu tiên Gemini nếu chênh lệch < 10%, còn không thì chọn số lớn hơn
    if diff_percent < 10:
        final_total = gemini_total  # Gemini thường chính xác hơn
    else:
        final_total = max(gemini_total, tesseract_total)

    return {
        'status': 'mismatch',
        'final_total': final_total,
        'gemini_total': gemini_total,
        'tesseract_total': tesseract_total,
        'diff_percent': round(diff_percent, 1),
        'message': (
            f'⚠️ Gemini đọc {gemini_total:,}đ, Tesseract đọc {tesseract_total:,}đ '
            f'(lệch {diff_percent:.1f}%). Vui lòng kiểm tra kỹ!'
        )
    }
