"""
Quick test script to verify OCR endpoints work correctly
"""
import requests
import os

BASE_URL = "http://localhost:5000"

def test_scan_endpoint():
    """Test /api/ocr/scan endpoint"""
    print("\n=== Testing /api/ocr/scan endpoint ===")
    
    # Use one of the sample images
    image_path = "static/images/hd1.jpg"
    if not os.path.exists(image_path):
        print(f"❌ Image not found: {image_path}")
        return False
    
    with open(image_path, 'rb') as f:
        files = {'receipt': ('hd1.jpg', f, 'image/jpeg')}
        response = requests.post(f"{BASE_URL}/api/ocr/scan", files=files)
    
    print(f"Status: {response.status_code}")
    
    if response.status_code == 200:
        data = response.json()
        print(f"✓ Response OK: {data.get('ok')}")
        if data.get('ok') and data.get('data'):
            result = data['data']
            print(f"  Merchant: {result.get('merchant')}")
            print(f"  Total VND: {result.get('total_vnd'):,}đ" if result.get('total_vnd') else "  Total VND: N/A")
            print(f"  OCR Status: {result.get('ocr_status')}")
            print(f"  Gemini Total: {result.get('gemini_total'):,}đ" if result.get('gemini_total') else "  Gemini Total: None")
            print(f"  Tesseract Total: {result.get('tesseract_total'):,}đ" if result.get('tesseract_total') else "  Tesseract Total: None")
            print(f"  Payment Method: {result.get('payment_method')}")
            print(f"  Payment Eligible: {result.get('payment_eligible')}")
            print(f"  Scan Token: {data.get('scan_token')}")
            return True
        else:
            print(f"❌ Error: {data.get('error')}")
            return False
    else:
        print(f"❌ Request failed: {response.text[:200]}")
        return False

def test_multiple_images():
    """Test multiple sample images"""
    print("\n=== Testing Multiple Sample Images ===")
    
    images = ["hd1.jpg", "hd2.jpg", "hd3.jpg", "hd4.jpg"]
    results = []
    
    for img_name in images:
        image_path = f"static/images/{img_name}"
        if not os.path.exists(image_path):
            print(f"⚠️  {img_name}: Not found")
            continue
        
        with open(image_path, 'rb') as f:
            files = {'receipt': (img_name, f, 'image/jpeg')}
            try:
                response = requests.post(f"{BASE_URL}/api/ocr/scan", files=files, timeout=30)
                if response.status_code == 200:
                    data = response.json()
                    if data.get('ok') and data.get('data'):
                        result = data['data']
                        total = result.get('total_vnd', 0)
                        status = result.get('ocr_status', 'unknown')
                        payment = result.get('payment_method', 'N/A')
                        print(f"✓ {img_name}: {total:,}đ | {status} | {payment}")
                        results.append((img_name, True, total, status))
                    else:
                        print(f"❌ {img_name}: {data.get('error', 'Unknown error')}")
                        results.append((img_name, False, 0, 'error'))
                else:
                    print(f"❌ {img_name}: HTTP {response.status_code}")
                    results.append((img_name, False, 0, 'http_error'))
            except Exception as e:
                print(f"❌ {img_name}: {str(e)[:50]}")
                results.append((img_name, False, 0, 'exception'))
    
    success_count = sum(1 for r in results if r[1])
    print(f"\n✓ Successfully processed: {success_count}/{len(results)}")
    return results

if __name__ == "__main__":
    print("=" * 60)
    print("OCR ENDPOINTS QUICK TEST")
    print("=" * 60)
    
    # Test scan endpoint
    scan_ok = test_scan_endpoint()
    
    # Test multiple images
    if scan_ok:
        test_multiple_images()
    
    print("\n" + "=" * 60)
    print("TEST COMPLETED")
    print("=" * 60)
