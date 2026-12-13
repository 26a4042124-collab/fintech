"""
Test module cho tính năng OCR CHỈ ĐỌC TỔNG TIỀN (Phase 2)
"""

import os
import sys
import pytest
from io import BytesIO
from PIL import Image

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from modules.ocr.ocr_scanner import _parse_amount, normalize_and_validate
from modules.ocr.simple_ocr import compare_ocr_results


def create_test_image(width=800, height=600):
    """Tạo ảnh test đơn giản"""
    img = Image.new('RGB', (width, height), (255, 255, 255))
    buffer = BytesIO()
    img.save(buffer, format='JPEG')
    buffer.seek(0)
    return buffer.getvalue()


class TestParseAmount:
    """Test chuẩn hóa số tiền VND"""
    
    def test_parse_integer(self):
        assert _parse_amount(45000) == 45000
        assert _parse_amount(250000) == 250000
    
    def test_parse_float(self):
        assert _parse_amount(45000.0) == 45000
        assert _parse_amount(250000.5) == 250000
    
    def test_parse_string_clean(self):
        assert _parse_amount("45000") == 45000
        assert _parse_amount("250000") == 250000
    
    def test_parse_string_with_separators_dot(self):
        """Test dấu chấm ngăn cách hàng nghìn (Việt Nam)"""
        assert _parse_amount("45.000") == 45000
        assert _parse_amount("250.000") == 250000
        assert _parse_amount("1.500.000") == 1500000
    
    def test_parse_string_with_separators_comma(self):
        """Test dấu phẩy ngăn cách hàng nghìn"""
        assert _parse_amount("45,000") == 45000
        assert _parse_amount("250,000") == 250000
        assert _parse_amount("1,500,000") == 1500000
    
    def test_parse_string_with_currency(self):
        assert _parse_amount("45.000đ") == 45000
        assert _parse_amount("250,000 VND") == 250000
        assert _parse_amount("VND 1.500.000") == 1500000
    
    def test_parse_mixed_format(self):
        """Test format hỗn hợp"""
        # Note: "250000.0" sẽ bị xóa .0 cuối thành "250000" nên OK
        assert _parse_amount("250000") == 250000
        assert _parse_amount("250 000") == 250000   # Space separator
    
    def test_parse_invalid(self):
        assert _parse_amount("abc") == 0
        assert _parse_amount("") == 0
        assert _parse_amount(None) == 0
        assert _parse_amount("-100") == 0  # Không chấp nhận số âm
    
    def test_parse_negative(self):
        """Số âm nên trả về 0 (không hợp lệ cho tổng tiền)"""
        assert _parse_amount(-45000) == 0
        assert _parse_amount("-250.000") == 0


class TestNormalizeAndValidate:
    """Test chuẩn hóa response từ Gemini (schema mới)"""
    
    def test_normalize_simple_receipt(self):
        """Test hóa đơn đơn giản chỉ có tổng tiền"""
        raw = {
            'merchant': 'Highlands Coffee',
            'date': '2024-01-15',
            'total_vnd': 45000,
            'total_evidence': 'TỔNG CỘNG 45,000đ',
            'other_candidates': [48000, 42000],
            'confidence': 0.95,
            'category': 'Ăn uống',
            'payment_method': 'CASH',
            'payment_method_raw': '+ Tiền mặt VND 45 000'
        }
        
        result = normalize_and_validate(raw, ['Ăn uống', 'Mua sắm', 'Khác'])
        
        assert result['merchant'] == 'Highlands Coffee'
        assert result['total_amount'] == 45000
        assert result['timestamp'] == '2024-01-15T12:00:00'
        assert result['category'] == 'Ăn uống'
        assert result['total_evidence'] == 'TỔNG CỘNG 45,000đ'
        assert 48000 in result['other_candidates']
        assert result['confidence'] == 0.95
        assert result['payment_method'] == 'CASH'
        assert result['payment_eligible'] is True
    
    def test_normalize_with_timestamp(self):
        """Test hóa đơn có ngày giờ đầy đủ"""
        raw = {
            'merchant': 'The Coffee House',
            'date': '2024-01-15T14:30:00',
            'total_vnd': 65000,
            'confidence': 0.90,
            'category': 'Cà phê',
            'payment_method': 'CASH'
        }
        
        result = normalize_and_validate(raw, ['Cà phê', 'Khác'])
        
        assert result['timestamp'] == '2024-01-15T14:30:00'
        assert result['total_amount'] == 65000
    
    def test_normalize_non_cash_payment(self):
        """Test hóa đơn thanh toán QR (không hợp lệ)"""
        raw = {
            'merchant': 'Phúc Long',
            'date': '2024-01-15',
            'total_vnd': 50000,
            'confidence': 0.92,
            'category': 'Trà sữa',
            'payment_method': 'QR',
            'payment_method_raw': 'VietQRPay 50,000đ'
        }
        
        result = normalize_and_validate(raw, ['Ăn uống', 'Khác'])
        
        assert result['total_amount'] == 50000
        assert result['payment_method'] == 'QR'
        assert result['payment_eligible'] is False
        assert 'QR' in result['payment_rejection_reason']
    
    def test_normalize_missing_total(self):
        """Test hóa đơn không đọc được tổng tiền"""
        raw = {
            'merchant': 'Circle K',
            'date': '2024-01-15',
            'total_vnd': None,
            'confidence': 0.4,
            'category': 'Mua sắm',
            'payment_method': 'UNKNOWN'
        }
        
        result = normalize_and_validate(raw, ['Mua sắm', 'Khác'])
        
        assert result['total_amount'] == 0
        assert any('Không đọc được tổng tiền' in w for w in result['warnings'])
    
    def test_normalize_future_date(self):
        """Test hóa đơn có ngày ở tương lai (cảnh báo)"""
        raw = {
            'merchant': 'WinMart',
            'date': '2099-12-31',
            'total_vnd': 100000,
            'confidence': 0.85,
            'category': 'Thực phẩm',
            'payment_method': 'CASH'
        }
        
        result = normalize_and_validate(raw, ['Thực phẩm', 'Khác'])
        
        assert result['timestamp'] is None
        assert 'tương lai' in ' '.join(result['warnings']).lower()


class TestCompareOCRResults:
    """Test so sánh kết quả 2 nguồn OCR (Gemini vs Tesseract)"""
    
    def test_compare_match(self):
        """Test 2 nguồn đọc giống nhau (match)"""
        result = compare_ocr_results(45000, 45000)
        
        assert result['status'] == 'match'
        assert result['final_total'] == 45000
        assert result['gemini_total'] == 45000
        assert result['tesseract_total'] == 45000
        assert result['diff_percent'] == 0.0
        assert 'Tin cậy cao' in result['message']
    
    def test_compare_mismatch_small_diff(self):
        """Test 2 nguồn lệch nhỏ (<10%)"""
        result = compare_ocr_results(45000, 46000)
        
        assert result['status'] == 'mismatch'
        assert result['final_total'] == 45000  # Ưu tiên Gemini
        assert result['gemini_total'] == 45000
        assert result['tesseract_total'] == 46000
        assert result['diff_percent'] < 10
        assert 'lệch' in result['message'].lower()
    
    def test_compare_mismatch_large_diff(self):
        """Test 2 nguồn lệch lớn (>10%)"""
        result = compare_ocr_results(45000, 60000)
        
        assert result['status'] == 'mismatch'
        assert result['final_total'] == 60000  # Chọn số lớn hơn
        assert result['gemini_total'] == 45000
        assert result['tesseract_total'] == 60000
        assert result['diff_percent'] > 10
    
    def test_compare_single_source_gemini(self):
        """Test chỉ Gemini đọc được"""
        result = compare_ocr_results(45000, None)
        
        assert result['status'] == 'single_source'
        assert result['final_total'] == 45000
        assert result['gemini_total'] == 45000
        assert result['tesseract_total'] is None
        assert 'Chỉ Gemini' in result['message']
    
    def test_compare_single_source_tesseract(self):
        """Test chỉ Tesseract đọc được"""
        result = compare_ocr_results(None, 50000)
        
        assert result['status'] == 'single_source'
        assert result['final_total'] == 50000
        assert result['gemini_total'] is None
        assert result['tesseract_total'] == 50000
        assert 'Chỉ Tesseract' in result['message']
    
    def test_compare_not_found(self):
        """Test không nguồn nào đọc được"""
        result = compare_ocr_results(None, None)
        
        assert result['status'] == 'not_found'
        assert result['final_total'] is None
        assert result['gemini_total'] is None
        assert result['tesseract_total'] is None
        assert 'ocr nào' in result['message'].lower()
    
    def test_compare_zero_values(self):
        """Test giá trị 0 được coi là không đọc được"""
        result = compare_ocr_results(0, 0)
        
        assert result['status'] == 'not_found'
        assert result['final_total'] is None


if __name__ == '__main__':
    pytest.main([__file__, '-v'])
