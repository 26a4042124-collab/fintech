"""
OCR Module for FinLab - Receipt Scanner
Hỗ trợ kiến trúc OCR đa tầng: Gemini Vision (google-genai), Tesseract Local (OpenCV), OCR.space API và EasyOCR (optional).
"""

# Import từ simple_ocr (Multi-tier pipeline: Gemini Vision + Tesseract OpenCV + OCR.space)
from .simple_ocr import (
    preprocess_image,
    scan_with_fallback,
    scan_receipt_simple,
    parse_receipt_text,
    extract_payment_method,
    ocr_with_tesseract,
    ocr_with_api,
    ReceiptProcessingError,
    TESSERACT_AVAILABLE,
    DEFAULT_CATEGORIES,
)

# Import từ ocr_scanner (Gemini Vision SDK mới + chuẩn hóa danh mục & phương thức thanh toán)
from .ocr_scanner import (
    GEMINI_AVAILABLE,
    scan_receipt_gemini,
    normalize_and_validate,
    map_category_to_allowed,
    build_payment_method_info,
    VALID_PAYMENT_METHODS,
    PAYMENT_METHOD_LABELS,
)

# Import từ easyocr_scanner (EasyOCR - optional)
try:
    from .easyocr_scanner import (
        scan_receipt_easyocr,
        get_ocr_reader,
        EASYOCR_AVAILABLE,
    )
except ImportError:
    EASYOCR_AVAILABLE = False
    scan_receipt_easyocr = None
    get_ocr_reader = None

__all__ = [
    'preprocess_image',
    'scan_with_fallback',
    'scan_receipt_simple',
    'parse_receipt_text',
    'extract_payment_method',
    'ocr_with_tesseract',
    'ocr_with_api',
    'ReceiptProcessingError',
    'TESSERACT_AVAILABLE',
    'DEFAULT_CATEGORIES',
    'GEMINI_AVAILABLE',
    'scan_receipt_gemini',
    'normalize_and_validate',
    'map_category_to_allowed',
    'build_payment_method_info',
    'VALID_PAYMENT_METHODS',
    'PAYMENT_METHOD_LABELS',
    'EASYOCR_AVAILABLE',
    'scan_receipt_easyocr',
    'get_ocr_reader',
]
