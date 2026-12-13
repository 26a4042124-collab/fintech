"""
Test OCR với ảnh hóa đơn thật (hd1.jpg đến hd7.jpg)
"""
# -*- coding: utf-8 -*-
import sys
import os

# Force UTF-8 encoding for stdout
if sys.stdout and hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# Load .env trước
try:
    from dotenv import load_dotenv
    env_path = os.path.join(BASE_DIR, '.env')
    load_dotenv(dotenv_path=env_path, override=True)
    has_gemini_key = bool(os.environ.get('GEMINI_API_KEY'))
    print(f"Loaded .env: GEMINI_API_KEY={has_gemini_key}")
except ImportError:
    has_gemini_key = False
    print("Warning: python-dotenv not installed")

from modules.ocr.ocr_scanner import scan_receipt_gemini
from modules.ocr.simple_ocr import tesseract_extract_total_only, compare_ocr_results, preprocess_image


def test_real_receipt_images():
    """Test với 7 ảnh hóa đơn thực tế"""
    
    images_dir = os.path.join(BASE_DIR, 'static', 'images')
    image_files = [f'hd{i}.jpg' for i in range(1, 8)] + [f'hd{i}.png' for i in range(1, 8)]
    
    results = []
    
    for img_file in image_files:
        img_path = os.path.join(images_dir, img_file)
        if not os.path.exists(img_path):
            continue
        
        print(f"\n{'='*60}")
        print(f"Testing: {img_file}")
        print('='*60)
        
        try:
            # Đọc và tiền xử lý ảnh
            with open(img_path, 'rb') as f:
                image_bytes = f.read()
            
            processed = preprocess_image(image_bytes, mode='normalize')
            
            # 1. Gemini Vision (chỉ chạy nếu có API key)
            gemini_total = None
            gemini_merchant = None
            gemini_payment = None
            if has_gemini_key:
                try:
                    gemini_result = scan_receipt_gemini(processed, [])
                    gemini_total = gemini_result.get('total_amount')
                    gemini_merchant = gemini_result.get('merchant')
                    gemini_payment = gemini_result.get('payment_method')
                    print(f"[OK] Gemini: {gemini_merchant or 'N/A'} - {gemini_total:,}d ({gemini_payment})")
                    print(f"  Evidence: {gemini_result.get('total_evidence', 'N/A')}")
                except Exception as e:
                    print(f"[FAIL] Gemini failed: {e}")
            else:
                print("[SKIP] Gemini: No API key")
            
            # 2. Tesseract
            tesseract_total = None
            try:
                tess_result = tesseract_extract_total_only(processed)
                tesseract_total = tess_result.get('total_vnd')
                if tesseract_total:
                    print(f"[OK] Tesseract: {tesseract_total:,}d")
                    print(f"  Evidence: {tess_result.get('total_evidence', 'N/A')}")
                else:
                    print(f"[FAIL] Tesseract: Khong doc duoc")
            except Exception as e:
                print(f"[FAIL] Tesseract failed: {e}")
            
            # 3. So sanh
            comparison = compare_ocr_results(gemini_total, tesseract_total)
            print(f"\nKet qua: {comparison['status'].upper()}")
            print(f"Message: {comparison['message']}")
            
            results.append({
                'file': img_file,
                'merchant': gemini_merchant,
                'gemini_total': gemini_total,
                'tesseract_total': tesseract_total,
                'status': comparison['status'],
                'payment_method': gemini_payment
            })
        
        except Exception as e:
            print(f"[FAIL] Error processing {img_file}: {e}")
            results.append({
                'file': img_file,
                'error': str(e)
            })
    
    # Tong ket
    print(f"\n{'='*60}")
    print("TONG KET")
    print('='*60)
    
    for r in results:
        if 'error' in r:
            print(f"{r['file']}: ERROR - {r['error']}")
        else:
            g = f"{r['gemini_total']:,}d" if r['gemini_total'] else "N/A"
            t = f"{r['tesseract_total']:,}d" if r['tesseract_total'] else "N/A"
            print(f"{r['file']}: {r['merchant'] or 'N/A'} | Gemini: {g} | Tesseract: {t} | Status: {r['status']} | Payment: {r['payment_method'] or 'N/A'}")
    
    # Assert: It nhat phai co 1 anh doc duoc (Tesseract co the hoat dong offline)
    success_count = sum(1 for r in results if 'error' not in r and (r['gemini_total'] or r['tesseract_total']))
    print(f"\nThanh cong: {success_count}/{len(results)} anh")
    
    # Neu co Gemini key thi yeu cau cao hon
    min_required = 3 if has_gemini_key else 1
    assert success_count >= min_required, f"Chi doc duoc {success_count} anh, can it nhat {min_required}!"


if __name__ == '__main__':
    test_real_receipt_images()
