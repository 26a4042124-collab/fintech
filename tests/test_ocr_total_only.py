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


class TestOCREndpointsPhase2:
    """Test tích hợp /api/ocr/scan và /api/ocr/save (chỉ chấp nhận tiền mặt)"""

    def _login_client(self):
        import app as app_module
        app_module.app.config['TESTING'] = True
        client = app_module.app.test_client()
        res = client.post(
            '/login',
            data={'username': 'nguyen_van_a', 'password': 'password123'},
            follow_redirects=True,
        )
        assert res.status_code == 200
        return app_module, client

    def test_scan_handles_none_timestamp_without_crash(self, monkeypatch):
        """Regression: /api/ocr/scan không bị crash AttributeError khi Gemini trả timestamp=None"""
        app_module, client = self._login_client()
        monkeypatch.setattr(app_module, 'log_action', lambda *a, **kw: None)
        monkeypatch.setattr(
            app_module,
            'scan_receipt_gemini',
            lambda img, cats: {
                'merchant': 'Highlands Coffee',
                'total_amount': 55000,
                'timestamp': None,
                'category': 'Ăn uống & Cà phê ngoài',
                'total_evidence': 'TONG CONG 55,000d',
                'other_candidates': [60000],
                'confidence': 0.92,
                'payment_method': 'CASH',
                'payment_method_label': 'Tiền mặt',
                'payment_method_evidence': 'Tiền mặt 55,000đ',
                'is_cash_payment': True,
                'payment_eligible': True,
                'payment_rejection_reason': None,
                'warnings': [],
            },
        )
        monkeypatch.setattr(
            app_module,
            'tesseract_extract_total_only',
            lambda img, cats=None: {'total_vnd': 55000, 'confidence': 0.9, 'total_evidence': 'TONG CONG 55,000'},
        )

        img_bytes = create_test_image()
        resp = client.post(
            '/api/ocr/scan',
            data={'receipt': (BytesIO(img_bytes), 'receipt.jpg')},
            content_type='multipart/form-data',
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body['ok'] is True
        assert body['data']['date'] is None
        assert body['data']['total_vnd'] == 55000
        assert body['data']['ocr_status'] == 'match'
        assert body['payment_eligible'] is True
        assert body['scan_token']

    def test_save_blocks_non_cash_and_tampered_client_method(self, monkeypatch):
        """Server bắt buộc chặn hóa đơn QR/Chuyển khoản/Thẻ/Không rõ, kể cả khi client sửa payload thành CASH"""
        app_module, client = self._login_client()
        monkeypatch.setattr(app_module, 'log_action', lambda *a, **kw: None)

        # 1. Server quét được QR
        monkeypatch.setattr(
            app_module,
            'scan_receipt_gemini',
            lambda img, cats: {
                'merchant': 'Phuc Long',
                'total_amount': 65000,
                'timestamp': '2026-12-10T10:30:00',
                'category': 'Ăn uống & Cà phê ngoài',
                'total_evidence': 'TONG 65,000',
                'other_candidates': [],
                'confidence': 0.95,
                'payment_method': 'QR',
                'payment_method_label': 'QR Code',
                'payment_method_evidence': 'VietQRPay 65,000',
                'is_cash_payment': False,
                'payment_eligible': False,
                'payment_rejection_reason': 'Hóa đơn QR được đồng bộ qua Open Banking',
                'warnings': [],
            },
        )
        monkeypatch.setattr(
            app_module,
            'tesseract_extract_total_only',
            lambda img, cats=None: {'total_vnd': None, 'confidence': 0.0, 'total_evidence': None},
        )

        scan_resp = client.post(
            '/api/ocr/scan',
            data={'receipt': (BytesIO(create_test_image()), 'qr_bill.jpg')},
            content_type='multipart/form-data',
        )
        assert scan_resp.status_code == 200
        scan_token = scan_resp.get_json()['scan_token']

        # 2. Client cố tình giả mạo payment_method='CASH' vẫn phải bị chặn theo session server
        save_resp = client.post(
            '/api/ocr/save',
            json={
                'merchant': 'Phuc Long',
                'date': '2026-12-10',
                'total_vnd': '65.000',
                'category': 'Ăn uống & Cà phê ngoài',
                'scan_token': scan_token,
                'payment_method': 'CASH',
            },
        )
        assert save_resp.status_code == 400
        save_body = save_resp.get_json()
        assert save_body['success'] is False
        assert save_body['code'] == 'NON_CASH_PAYMENT_NOT_ALLOWED'

        # 3. Chặn phương thức UNKNOWN khi không có session draft
        with client.session_transaction() as sess:
            sess.pop('ocr_scan_draft', None)
        unk_resp = client.post(
            '/api/ocr/save',
            json={
                'merchant': 'Shop ABC',
                'total_vnd': 50000,
                'payment_method': 'UNKNOWN',
            },
        )
        assert unk_resp.status_code == 400
        assert unk_resp.get_json()['code'] == 'NON_CASH_PAYMENT_NOT_ALLOWED'

    def test_scan_receipt_simple_no_keyerror_without_items(self, monkeypatch):
        """Regression: scan_receipt_simple không bị KeyError 'items' khi Gemini trả schema mới với total=0"""
        import modules.ocr.simple_ocr as so
        monkeypatch.setenv('GEMINI_API_KEY', 'dummy')
        monkeypatch.setattr(so, 'GEMINI_AVAILABLE', True)
        monkeypatch.setattr(so, 'TESSERACT_AVAILABLE', False)
        monkeypatch.setattr(
            so,
            'scan_receipt_gemini',
            lambda img, cats: {
                'merchant': 'Unknown Cafe',
                'total_amount': 0,
                'timestamp': None,
                'category': 'Khác',
                'confidence': 0.3,
                'source': 'gemini_vision',
                'warnings': [],
            },
        )
        monkeypatch.setattr(so, 'ocr_with_api', lambda img: '')

        result = so.scan_receipt_simple(create_test_image())
        assert result['merchant'] == 'Unknown Cafe'
        assert result['total_amount'] == 0


if __name__ == '__main__':
    pytest.main([__file__, '-v'])
