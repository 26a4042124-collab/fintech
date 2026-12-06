import os
import re
import sys
import json
import unittest
import uuid
from unittest.mock import patch

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from modules.ai_categorizer import categorize_transaction, process_all_transactions
from modules.auth import get_user_by_id, sanitize_user
from modules.health_scoring import compute_financial_health
from modules.chatbot_ai import generate_chatbot_response, mask_pii
from app import app


def _login_demo_session(client):
    """Thiết lập phiên đăng nhập demo cho kiểm thử mà không viết cứng mật khẩu trong mã nguồn."""
    demo_user = sanitize_user(get_user_by_id("usr_001"))
    with client.session_transaction() as sess:
        sess["user"] = demo_user
    return demo_user

class TestFinLabFixes(unittest.TestCase):

    def test_01_icloud_categorization(self):
        # iCloud should be Subscription, WANTS, NOT night spending even at 03:10
        res = categorize_transaction("APPLE.COM/BILL GIA HAN GOI DUNG LUONG ICLOUD 2TB & APP", "2026-10-15 03:10:00", txn_type="OUTFLOW")
        self.assertEqual(res["bucket"], "WANTS")
        self.assertEqual(res["category"], "Dịch vụ số định kỳ (Subscription)")
        self.assertTrue(res["is_subscription"])
        self.assertFalse(res["is_night_spending"], "Subscription at 3am must NOT be tagged as night impulse spending")

    def test_02_netflix_spotify_subscription(self):
        # Netflix at 3am
        res_nf = categorize_transaction("NETFLIX.COM GIA HAN GOI PREMIUM DINH KY HANG THANG", "2026-10-15 03:00:00", txn_type="OUTFLOW")
        self.assertTrue(res_nf["is_subscription"])
        self.assertFalse(res_nf["is_night_spending"])

        # Spotify at 3:05am
        res_sp = categorize_transaction("SPOTIFY VIETNAM GIA HAN GOI INDIVIDUAL HANG THANG", "2026-10-15 03:05:00", txn_type="OUTFLOW")
        self.assertTrue(res_sp["is_subscription"])
        self.assertFalse(res_sp["is_night_spending"])

    def test_03_genuine_night_impulse(self):
        # Shopee order at 23:45
        res_sp = categorize_transaction("SHOPEEPAY CHOT DON AO KHOAC THOI TRANG SHOPEE LIVE", "2026-10-06 23:45:00", txn_type="OUTFLOW")
        self.assertFalse(res_sp["is_subscription"])
        self.assertTrue(res_sp["is_night_spending"])

    def test_04_user_custom_categories(self):
        # Food with accent
        res_food = categorize_transaction("Ăn uống: Bún bò huế", "2026-10-23 12:00:00", txn_type="OUTFLOW")
        self.assertIn("Ăn uống", res_food["category"])
        self.assertEqual(res_food["bucket"], "WANTS")

        # Transport with accent
        res_trans = categorize_transaction("Đi lại: Grab bike", "2026-10-23 12:00:00", txn_type="OUTFLOW")
        self.assertIn("Đi lại", res_trans["category"])
        self.assertEqual(res_trans["bucket"], "NEEDS")

        # Housing bills with accent
        res_house = categorize_transaction("Hóa đơn sinh hoạt: Tiền điện nước", "2026-10-23 12:00:00", txn_type="OUTFLOW")
        self.assertIn("Nhà ở", res_house["category"])
        self.assertEqual(res_house["bucket"], "NEEDS")

    def test_05_health_scoring_and_subscription_leak(self):
        with open(os.path.join(BASE_DIR, "data", "mock_transactions.json"), "r", encoding="utf-8") as f:
            txns = json.load(f)
        enriched = process_all_transactions(txns)
        health = compute_financial_health(enriched)

        # Keys
        self.assertIn("items", health["subscription_leaks"])
        self.assertIn("list", health["subscription_leaks"])
        self.assertIn("items", health["impulse_night_spending"])
        self.assertIn("list", health["impulse_night_spending"])

        # Count of subscriptions: Netflix, Spotify, iCloud = 3
        self.assertEqual(health["subscription_leaks"]["count"], 3)
        self.assertEqual(len(health["subscription_leaks"]["items"]), 3)
        sub_merchants = [s["merchant"] for s in health["subscription_leaks"]["items"]]
        self.assertTrue(any("ICLOUD" in m for m in sub_merchants))
        self.assertTrue(any("NETFLIX" in m for m in sub_merchants))
        self.assertTrue(any("SPOTIFY" in m for m in sub_merchants))

        # Check total amount
        self.assertEqual(health["subscription_leaks"]["total_amount"], 260000 + 59000 + 290000)

    def test_06_chatbot_responses(self):
        with open(os.path.join(BASE_DIR, "data", "mock_transactions.json"), "r", encoding="utf-8") as f:
            txns = json.load(f)
        enriched = process_all_transactions(txns)
        health = compute_financial_health(enriched)

        # 1. Total expense chip
        r1 = generate_chatbot_response("Tháng này tôi tiêu bao nhiêu?", health)
        self.assertTrue("Tổng đã chi" in r1 or "Tổng chi tiêu" in r1)
        self.assertIn("Thiết yếu (Needs)", r1)
        self.assertIn("Mong muốn (Wants)", r1)

        # 2. Subscription chip
        r2 = generate_chatbot_response("Có subscription nào đang trừ tiền không?", health)
        self.assertIn("3 dịch vụ", r2)
        self.assertIn("ICLOUD", r2)

        # 3. Dining
        r3 = generate_chatbot_response("Ăn uống tháng này thế nào?", health)
        self.assertIn("Ăn uống & Cà phê ngoài", r3)

        # 4. No false-positive on 'ăn' in băn khoăn
        r4 = generate_chatbot_response("Tôi đang rất băn khoăn về ngân sách", health)
        self.assertNotIn("Ăn uống & Cà phê ngoài", r4)

    def test_07_http_routes_and_sorting(self):
        client = app.test_client()
        _login_demo_session(client)

        # Check dashboard
        dash = client.get("/dashboard")
        self.assertEqual(dash.status_code, 200)

        # Check transactions page
        tx_page = client.get("/transactions")
        self.assertEqual(tx_page.status_code, 200)

        # Check analytics page
        an_page = client.get("/analytics")
        self.assertEqual(an_page.status_code, 200)
        an_html = an_page.data.decode("utf-8")
        self.assertNotIn("rgba(255,255,255,0.65)", an_html, "White text on white card was not fixed!")

        # Check chat api
        chat_res = client.post("/api/chat", json={"message": "Tháng này tôi tiêu bao nhiêu?"})
        self.assertEqual(chat_res.status_code, 200)
        chat_data = chat_res.get_json()
        self.assertIn("Tổng đã chi", chat_data.get("reply", ""))
        self.assertIn("meta", chat_data)
        self.assertTrue(chat_data["meta"].get("pii_masked"))

    def test_08_pii_masking_decree_13(self):
        """TECH-11: Đảm bảo mask_pii() ẩn danh sạch PII theo NĐ 13 và không làm hỏng số tiền VNĐ"""
        user_profile = {
            "full_name": "Nguyễn Văn A",
            "username": "nguyen_van_a",
            "email": "nguyenvana.fintech@example.com",
            "phone": "0988776655",
        }
        consents = [
            {"bank_name": "Vietcombank", "account_no": "1028475938", "status": "ACTIVE"},
            {"bank_name": "Techcombank", "account_no": "19038475920", "status": "ACTIVE"},
        ]
        raw_text = (
            "Tôi là Nguyễn Văn A (Nguyen Van A), email nguyenvana.fintech@example.com, "
            "SĐT 0988776655, CCCD 001204012345, STK 1028475938 và TK 19038475920, "
            "thẻ 4532-1234-5678-9012. Thu nhập 18,000,000đ, vừa uống cà phê 45000đ."
        )
        masked, fields = mask_pii(raw_text, user_profile=user_profile, consents=consents)

        # Khẳng định KHÔNG còn dữ liệu định danh cá nhân
        for secret in [
            "Nguyễn Văn A",
            "Nguyen Van A",
            "nguyenvana.fintech@example.com",
            "0988776655",
            "001204012345",
            "1028475938",
            "19038475920",
            "4532-1234-5678-9012",
        ]:
            self.assertNotIn(secret, masked, f"PII '{secret}' bị lọt qua mask_pii()!")

        # Khẳng định giữ nguyên số tiền VNĐ để AI không tính sai
        self.assertIn("18,000,000đ", masked)
        self.assertIn("45000đ", masked)
        self.assertIn("[KHACH_HANG]", masked)
        self.assertIn("[SDT_AN_DANH]", masked)
        self.assertIn("[STK_AN_DANH]", masked)
        self.assertIn("[EMAIL_AN_DANH]", masked)
        self.assertIn("[CCCD_AN_DANH]", masked)
        self.assertIn("[SO_THE_AN_DANH]", masked)
        self.assertGreaterEqual(len(fields), 5)

    def test_09_chatbot_hybrid_rag_and_offline_fallback(self):
        """TECH-11: Kiểm chứng Hybrid RAG gửi prompt đã ẩn danh PII, tôn trọng Consent & Fallback Offline"""
        with open(os.path.join(BASE_DIR, "data", "mock_transactions.json"), "r", encoding="utf-8") as f:
            txns = json.load(f)
        enriched = process_all_transactions(txns)
        health = compute_financial_health(enriched)
        health["consents"] = [
            {"bank_name": "Vietcombank", "account_no": "1028475938", "status": "ACTIVE"}
        ]
        user_profile = {
            "full_name": "Nguyễn Văn A",
            "phone": "0988776655",
            "email": "nguyenvana.fintech@example.com",
            "open_banking_consent": {"ai_analytics": True},
        }
        prompt_with_pii = "Tôi là Nguyễn Văn A, SĐT 0988776655, STK 1028475938. Tháng này tôi tiêu bao nhiêu?"

        # 1. Mock Gemini online: kiểm tra payload gửi lên Gemini KHÔNG chứa bất kỳ PII nào
        captured = {}
        def fake_gemini(masked_q, safe_ctx, masked_draft):
            captured["q"] = masked_q
            captured["ctx"] = safe_ctx
            captured["draft"] = masked_draft
            return "Trả lời từ Gemini Hybrid dựa trên số liệu Python.", "gemini-3.5-flash-lite"

        with patch("modules.chatbot_ai._call_gemini_hybrid", side_effect=fake_gemini):
            reply, meta = generate_chatbot_response(
                prompt_with_pii, health, user_profile=user_profile, use_llm=True, return_meta=True
            )
        self.assertEqual(meta["engine"], "gemini-hybrid (gemini-3.5-flash-lite)")
        self.assertIn("Gemini Hybrid", reply)
        combined_outbound = captured["q"] + captured["ctx"] + captured["draft"]
        for secret in ["Nguyễn Văn A", "0988776655", "1028475938", "nguyenvana.fintech@example.com"]:
            self.assertNotIn(secret, combined_outbound)

        # 2. Mô phỏng mất mạng / 503 (Gemini trả về None, None): rơi êm về Rule-Based Offline
        with patch("modules.chatbot_ai._call_gemini_hybrid", return_value=(None, None)):
            reply_off, meta_off = generate_chatbot_response(
                prompt_with_pii, health, user_profile=user_profile, use_llm=True, return_meta=True
            )
        self.assertEqual(meta_off["engine"], "rule-based-offline")
        self.assertEqual(meta_off["fallback_reason"], "api_unavailable_or_no_key")
        self.assertIn("Tổng đã chi", reply_off)

        # 3. Khi user tắt quyền AI Analytics theo NĐ 13: không gọi LLM bên ngoài
        user_no_ai = dict(user_profile, open_banking_consent={"ai_analytics": False})
        with patch("modules.chatbot_ai._call_gemini_hybrid") as mock_llm:
            _, meta_no_ai = generate_chatbot_response(
                prompt_with_pii, health, user_profile=user_no_ai, use_llm=True, return_meta=True
            )
            mock_llm.assert_not_called()
        self.assertEqual(meta_no_ai["fallback_reason"], "ai_consent_disabled")

    def test_10_chatbot_ocr_credit_and_dashboard_widgets(self):
        # 1. Test Chatbot trả lời câu hỏi về hóa đơn OCR & năng lực trả góp DTI
        health = {
            "income": 18000000,
            "total_expense": 13549000,
            "net_remaining": 4451000,
            "last_ocr_receipt": {
                "merchant": "Highlands Coffee",
                "timestamp": "2026-10-26 14:30",
                "wallet": "Tiền mặt",
                "total_amount": 95000,
                "status": "saved",
                "items": [
                    {"name": "Phin Sữa Đá", "amount": 45000, "category": "Ăn uống & Cà phê ngoài"},
                    {"name": "Trà Sen Vàng", "amount": 50000, "category": "Ăn uống & Cà phê ngoài"},
                ],
            },
        }
        ocr_reply = generate_chatbot_response("Hóa đơn vừa quét OCR gồm những món gì?", health, use_llm=False)
        self.assertIn("Highlands Coffee", ocr_reply)
        self.assertIn("95,000", ocr_reply)
        self.assertIn("Phin Sữa Đá", ocr_reply)

        dti_reply = generate_chatbot_response("Điểm tín dụng và mức trả góp an toàn DTI của tôi thế nào?", health, use_llm=False)
        self.assertIn("DTI", dti_reply)
        self.assertIn("6,300,000", dti_reply)

        # 2. Test Dashboard & Drawer render đúng widget OCR + Chatbot quick chips
        app.config["TESTING"] = True
        with app.test_client() as client:
            _login_demo_session(client)
            dash = client.get("/dashboard")
            self.assertEqual(dash.status_code, 200)
            html = dash.data.decode("utf-8")
            self.assertIn("Quét hóa đơn OCR", html)
            self.assertIn("Hóa đơn OCR?", html)
            self.assertIn("Năng lực trả góp?", html)

            # Test /api/chat sử dụng session last_ocr_receipt
            with client.session_transaction() as sess:
                sess["last_ocr_receipt"] = health["last_ocr_receipt"]
            chat_res = client.post("/api/chat", json={"message": "Hóa đơn vừa quét OCR?"})
            self.assertEqual(chat_res.status_code, 200)
            payload = chat_res.get_json()
            self.assertIn("Highlands Coffee", payload.get("reply", ""))

    def test_11_auth_json_load_hash_and_fernet(self):
        """QA-02: Kiểm chứng sửa lỗi _json_load, hash mật khẩu & mã hóa Fernet NĐ 13"""
        from modules.auth import _json_load, _password_fields
        from modules.open_banking import encrypt_access_token, decrypt_access_token, encrypt_account_number, account_number_hmac
        from werkzeug.security import check_password_hash

        # 1. _json_load phải parse đúng JSON thay vì trả None
        self.assertEqual(_json_load('["read_balance","read_transactions"]', []), ["read_balance", "read_transactions"])
        self.assertEqual(_json_load("", ["default"]), ["default"])

        # 2. Password hash (PBKDF2/scrypt) & verify (dùng chuỗi sinh ngẫu nhiên lúc chạy)
        sample_secret = f"sample-{uuid.uuid4().hex}"
        other_secret = f"other-{uuid.uuid4().hex}"
        pw_hash, salt_bytes = _password_fields(sample_secret)
        self.assertNotIn(sample_secret, pw_hash)
        self.assertTrue(len(salt_bytes) > 0)
        self.assertTrue(check_password_hash(pw_hash, sample_secret))
        self.assertFalse(check_password_hash(pw_hash, other_secret))

        # 3. Fernet AES token & account number encryption + HMAC fingerprint
        sample_tok = f"tok-{uuid.uuid4().hex}"
        enc_tok = encrypt_access_token(sample_tok)
        self.assertNotEqual(enc_tok, sample_tok)
        self.assertEqual(decrypt_access_token(enc_tok), sample_tok)

        enc_acc = encrypt_account_number("1028475938")
        self.assertNotEqual(enc_acc, "1028475938")
        self.assertEqual(decrypt_access_token(enc_acc), "1028475938")
        hmac_1 = account_number_hmac("VCB", "1028475938")
        hmac_2 = account_number_hmac("VCB", "1028475938")
        self.assertEqual(hmac_1, hmac_2)
        self.assertNotIn("1028475938", hmac_1)

    def test_12_credit_scoring_emi_and_chatbot_sync(self):
        """QA-02: Kiểm chứng CreditTech mới (compute_credit_profile, /api/credit/simulate, /credit & đồng bộ Chatbot)"""
        from app import _load_credit_accounts
        from modules.credit_scoring import calculate_emi, compute_credit_profile

        emi_25m = calculate_emi(25000000, 12, 24)
        self.assertEqual(emi_25m, 1176837)
        self.assertEqual(calculate_emi(12000000, 0, 12), 1000000)

        app.config["TESTING"] = True
        with app.test_client() as client:
            demo_user = _login_demo_session(client)
            txns_payload = client.get("/api/transactions").get_json()["transactions"]
            health = compute_financial_health(txns_payload)
            accounts = _load_credit_accounts(demo_user)
            profile = compute_credit_profile(demo_user, txns_payload, health, accounts)

            self.assertGreaterEqual(profile["score"], 300)
            self.assertLessEqual(profile["score"], 850)
            self.assertIn(profile["grade"], ("A", "B", "C", "D", "E"))

            # 1. Trang /credit hiển thị đúng điểm tín dụng từ compute_credit_profile
            res = client.get("/credit")
            self.assertEqual(res.status_code, 200)
            html = res.data.decode("utf-8")
            self.assertIn(str(profile["score"]), html)

            # 2. API mô phỏng What-If vay Laptop 25tr / 24 tháng / 12%
            sim_res = client.post("/api/credit/simulate", json={"principal": 25000000, "months": 24, "rate": 12})
            self.assertEqual(sim_res.status_code, 200)
            sim_data = sim_res.get_json()
            self.assertTrue(sim_data["success"])
            self.assertEqual(sim_data["result"]["emi"], 1176837)
            self.assertIn("dti_after", sim_data["result"])

            # Kiểm tra validation đầu vào sai (months > 120 -> 400)
            bad = client.post("/api/credit/simulate", json={"principal": 25000000, "months": 999, "rate": 12})
            self.assertEqual(bad.status_code, 400)

            # 3. Chatbot phải lấy đúng điểm tín dụng thật từ compute_credit_profile
            chat_res = client.post("/api/chat", json={"message": "Điểm tín dụng của tôi bao nhiêu?"})
            self.assertEqual(chat_res.status_code, 200)
            reply = chat_res.get_json().get("reply", "")
            self.assertIn(f"{profile['score']}/850", reply)

    def test_13_pis_autosave_smartotp_flow(self):
        """QA-02: Kiểm chứng luồng Open Banking PIS Auto-Save + SmartOTP 6 số & ACID SQLite"""
        import app as app_mod
        from modules.database import BankConsent, SavingsGoal, SessionLocal, Transaction, User, Wallet, session_scope

        app.config["TESTING"] = True
        with SessionLocal() as db:
            u = db.query(User).filter_by(username="nguyen_van_a").first()
            w = db.query(Wallet).filter_by(user_id=u.id, wallet_type="BANK").first()
            g = db.query(SavingsGoal).filter_by(user_id=u.id).first()
            c_row = db.query(BankConsent).filter_by(consent_id=w.consent_id).first()
            wallet_id, goal_id, consent_id = w.id, g.id, c_row.consent_id
            orig_scopes, orig_bal, orig_goal = c_row.scopes, w.current_balance, g.current_amount

        try:
            with app.test_client() as client:
                _login_demo_session(client)

                # 1. Chưa có quyền initiate_payment -> chặn 403
                r_denied = client.post("/api/pis/create", json={"method": "auto_save", "wallet_id": wallet_id, "goal_id": goal_id})
                self.assertEqual(r_denied.status_code, 403)

                # 2. Cấp tạm quyền initiate_payment -> tạo lệnh Auto-Save 20% thành công
                with session_scope() as db:
                    c_row = db.query(BankConsent).filter_by(consent_id=consent_id).first()
                    sc = json.loads(c_row.scopes or "[]")
                    if "initiate_payment" not in sc:
                        sc.append("initiate_payment")
                        c_row.scopes = json.dumps(sc)

                r_create = client.post("/api/pis/create", json={"method": "auto_save", "wallet_id": wallet_id, "goal_id": goal_id})
                self.assertEqual(r_create.status_code, 200)
                create_data = r_create.get_json()
                self.assertTrue(create_data["success"])
                self.assertEqual(create_data["amount"], 3600000)
                pid = create_data["payment_id"]

                # 3. Nhập sai OTP -> 400
                r_wrong = client.post("/api/pis/confirm", json={"payment_id": pid, "otp": "000000"})
                if app_mod.PIS_PENDING_PAYMENTS[pid]["otp"] != "000000":
                    self.assertEqual(r_wrong.status_code, 400)

                # 4. Nhập đúng SmartOTP -> 200, trừ ví & cộng hũ mục tiêu
                real_otp = app_mod.PIS_PENDING_PAYMENTS[pid]["otp"]
                r_ok = client.post("/api/pis/confirm", json={"payment_id": pid, "otp": real_otp})
                self.assertEqual(r_ok.status_code, 200)
                ok_data = r_ok.get_json()
                self.assertTrue(ok_data["success"])
                self.assertEqual(ok_data["wallet_balance"], orig_bal - 3600000)
                self.assertEqual(ok_data["goal_amount"], orig_goal + 3600000)
        finally:
            with session_scope() as db:
                db.query(Transaction).filter(Transaction.source == "PIS_SAVINGS").delete()
                c_row = db.query(BankConsent).filter_by(consent_id=consent_id).first()
                c_row.scopes = orig_scopes
                w_row = db.query(Wallet).filter_by(id=wallet_id).first()
                w_row.current_balance = orig_bal
                g_row = db.query(SavingsGoal).filter_by(id=goal_id).first()
                g_row.current_amount = orig_goal

    def test_14_sqlite_acid_baseline_integrity(self):
        """QA-02: Kiểm chứng 10 bảng SQLite & số liệu baseline nguyen_van_a (35 GD, dư ròng 4.451.000đ)"""
        from sqlalchemy import inspect as sa_inspect
        from modules.database import engine

        tables = set(sa_inspect(engine).get_table_names())
        expected_tables = {
            "users", "bank_consents", "wallets", "categories", "transactions",
            "category_budgets", "savings_goals", "credit_accounts", "audit_logs", "system_settings"
        }
        self.assertTrue(expected_tables.issubset(tables))

        app.config["TESTING"] = True
        with app.test_client() as client:
            _login_demo_session(client)
            txns_res = client.get("/api/transactions")
            self.assertEqual(txns_res.status_code, 200)
            payload = txns_res.get_json()
            self.assertEqual(payload["total"], 35)
            health = compute_financial_health(payload["transactions"])
            self.assertEqual(health["income"], 18000000)
            self.assertEqual(health["total_expense"], 13549000)
            self.assertEqual(health["net_remaining"], 4451000)

    def test_15_dashboard_and_menu_sync(self):
        """QA-02: Kiểm chứng Dashboard không lặp nút & đồng bộ đủ OCR, Credit AI, Chatbot"""
        app.config["TESTING"] = True
        with app.test_client() as client:
            _login_demo_session(client)
            dash = client.get("/dashboard")
            self.assertEqual(dash.status_code, 200)
            html = dash.data.decode("utf-8")
            self.assertIn("Quét hóa đơn OCR", html)
            self.assertIn("Điểm tín dụng AI", html)
            self.assertIn("Chấm điểm tín dụng AI", html)
            self.assertIn("/850", html)
            self.assertIn("Trợ lý AI FinLab", html)

    def test_16_ocr_parser_and_category_mapping(self):
        """Kiểm chứng parser OCR trên 4 mẫu hóa đơn thực tế (không dấu, iPOS, 2 dòng, không dấu chấm) & map danh mục DB."""
        from modules.ocr import parse_receipt_text, map_category_to_allowed
        from modules.ocr.ocr_scanner import normalize_and_validate
        from modules.ai_categorizer import load_categories

        db_cats = [c["name"] for c in load_categories() if not c.get("is_hidden", False) and c.get("type") == "EXPENSE"]

        # 1. Highlands không dấu + coupon giảm giá + SĐT (không được bóc nhầm SĐT thành món!)
        hd2_text = (
            "HIGHLANDS COFFEE\nMai Hac De, Hai Ba Trung, Ha Noi\nSDT:024.7108.5353\n"
            "Hoa Don Thanh Toan\nCheck: 200497\nNgay : 11-04-2026 13:16 POS01\n"
            "1 Phin Sua Da L 45.000\n-Ecode Coupon giam -29.000\nThanh tien: 16.000\nTong tien: 16.000\nVietQRPay 16.000"
        )
        r1 = parse_receipt_text(hd2_text, db_cats)
        self.assertEqual(r1["merchant"], "HIGHLANDS COFFEE")
        self.assertEqual(r1["total_amount"], 16000)
        self.assertEqual(r1["category"], "Ăn uống & Cà phê ngoài")
        self.assertEqual(len(r1["items"]), 1)
        self.assertEqual(r1["items"][0]["amount"], 16000)
        self.assertNotIn("SDT", r1["items"][0]["name"].upper())
        # Phát hiện VietQRPay -> QR -> KHÔNG được tính
        self.assertEqual(r1["payment_method"], "QR")
        self.assertFalse(r1["is_cash_payment"])
        self.assertFalse(r1["payment_eligible"])

        # 2. Bill iPOS 1 món (tên quán ở dưới, món == tổng tiền, +Thanh toán TRANSFER + QR xuất hóa đơn điện tử)
        hd1_text = (
            "HÓA ĐƠN THANH TOÁN\nSố HĐ: 260357\nBàn: Thẻ 3 - Thẻ\nTN: THU NGÂN - 120\nTRƯỜNG CHINH\n"
            "Ngày: 26/11/2026\nGiờ ra: 12:54\nSTT Tên món SL Đơn giá Thành tiền\n"
            "1 Cold brew nguyên bản 1 55,000 55,000\nTổng tiền: 55,000 đ\n"
            "+Thanh toán (TRANSFER) 55,000 đ\n"
            "Tiny Cafe - 42 Ngõ 120 Trường Chinh\nPass Wifi: 12345678\n"
            "Quét mã QR dưới đây để cung cấp thông tin hóa đơn điện tử"
        )
        r2 = parse_receipt_text(hd1_text, db_cats)
        self.assertEqual(r2["merchant"], "Tiny Cafe")
        self.assertEqual(r2["total_amount"], 55000)
        self.assertEqual(r2["items"][0]["name"], "Cold brew nguyên bản")
        self.assertEqual(r2["payment_method"], "TRANSFER")
        self.assertFalse(r2["payment_eligible"])

        # 2b. Bill Tiền mặt The Coffee House (có Thu ngân: CASH2 nhưng có + Tiền mặt VND 48 000) -> CASH hợp lệ
        hd5_text = (
            "THE COFFEE HOUSE\nThu ngân: CASH2\n1 Trà ổi thanh long 1 48,000 48,000\n"
            "Thanh Toán : 48,000\nTiền khách đưa : 48,000\nTiền thừa : 0\n+ Tiền mặt VND 48,000"
        )
        r_cash_vn = parse_receipt_text(hd5_text, db_cats)
        self.assertEqual(r_cash_vn["payment_method"], "CASH")
        self.assertTrue(r_cash_vn["is_cash_payment"])
        self.assertTrue(r_cash_vn["payment_eligible"])

        # 2c. Bill Tiền mặt Starbucks (Cash + Change back) -> CASH hợp lệ
        hd6_text = (
            "STARBUCKS\nSubtotal 186,363\nTotal 205,000\nCash 220,000\nChange back (Cash) 15,000"
        )
        r_cash_en = parse_receipt_text(hd6_text, db_cats)
        self.assertEqual(r_cash_en["payment_method"], "CASH")
        self.assertTrue(r_cash_en["payment_eligible"])

        # 2d. Phiếu tính tiền WinMart chỉ có QR xuất hóa đơn điện tử (KHÔNG có dòng thanh toán) -> UNKNOWN (không nhầm QR, không tính)
        hd3_text = (
            "WinMart+\nPHIẾU TÍNH TIỀN\nTỔNG TIỀN 237,576\nTiền cần thanh toán 237,576\n"
            "Quét QR để xuất hóa đơn hoặc truy cập xuathoadon.winmart.vn"
        )
        r_unknown = parse_receipt_text(hd3_text, db_cats)
        self.assertEqual(r_unknown["payment_method"], "UNKNOWN")
        self.assertFalse(r_unknown["payment_eligible"])

        # 2e. Bill Ví điện tử MoMo + Tiền thừa: 0 -> vẫn phải nhận là E_WALLET (không bị lọt qua làm Tiền mặt!)
        momo_text = (
            "PHUC LONG COFFEE\nTổng cộng: 65,000\nThanh toán MoMo: 65,000\nTiền thừa: 0"
        )
        r_momo = parse_receipt_text(momo_text, db_cats)
        self.assertEqual(r_momo["payment_method"], "E_WALLET")
        self.assertFalse(r_momo["payment_eligible"])

        # 2f. Bill Thẻ Visa -> CARD -> không tính
        visa_text = "WINMART\nTổng cộng: 150,000\nThanh toán thẻ VISA: 150,000"
        r_card = parse_receipt_text(visa_text, db_cats)
        self.assertEqual(r_card["payment_method"], "CARD")
        self.assertFalse(r_card["payment_eligible"])

        # 2g. Thu ngân: CASH2 nhưng KHÔNG có dòng thanh toán tiền mặt -> UNKNOWN (không dương tính giả CASH)
        cashier_only_text = "THE COFFEE HOUSE\nThu ngân: CASH2\nTổng cộng: 48,000"
        r_cashier_only = parse_receipt_text(cashier_only_text, db_cats)
        self.assertEqual(r_cashier_only["payment_method"], "UNKNOWN")
        self.assertFalse(r_cashier_only["payment_eligible"])

        # 3. Format 2 dòng + số lượng x đơn giá
        sample_text = (
            "HIGHLANDS COFFEE\n15/01/2024 10:30 AM\n"
            "Ca phe sua da\n1 x 35.000\nBanh mi que\n2 x 15.000\nTra dao\n1 x 45.000\nTONG CONG: 110.000 VND"
        )
        r3 = parse_receipt_text(sample_text, db_cats)
        self.assertEqual(r3["total_amount"], 110000)
        self.assertEqual(len(r3["items"]), 3)
        self.assertEqual(sum(i["amount"] for i in r3["items"]), 110000)
        self.assertEqual(r3["items"][1]["quantity"], 2)

        # 4. Không có dấu phân cách ngàn + ngày dấu chấm + tiếng Việt có dấu
        no_sep = "PHỞ BÒ HÀ NỘI\nNgày: 15.10.2026\nPhở tái nạm 2 55000 110000\nQuẩy nóng 1 10000 10000\nTổng cộng: 120000đ"
        r4 = parse_receipt_text(no_sep, db_cats)
        self.assertEqual(r4["total_amount"], 120000)
        self.assertTrue(r4["timestamp"].startswith("2026-10-15"))
        self.assertEqual(r4["category"], "Ăn uống & Cà phê ngoài")

        # 5. normalize_and_validate xử lý an toàn timestamp hậu tố Z, map category DB & lọc QR xuất hóa đơn
        norm = normalize_and_validate({
            "merchant": "Highlands",
            "total_amount": "45.000đ",
            "timestamp": "2026-04-11T13:16:00Z",
            "category": "Cà phê",
            "payment_method": "CASH",
            "payment_method_raw": "+ Tiền mặt VND 45.000",
            "items": [{"name": "Phin Sữa Đá", "quantity": 1, "unit_price": 45000, "amount": 45000, "category": "Cà phê"}],
            "confidence": 0.96,
            "source": "gemini_vision",
        }, db_cats)
        self.assertEqual(norm["total_amount"], 45000)
        self.assertEqual(norm["category"], "Ăn uống & Cà phê ngoài")
        self.assertEqual(norm["timestamp"], "2026-04-11T13:16:00")
        self.assertEqual(norm["payment_method"], "CASH")
        self.assertTrue(norm["payment_eligible"])
        self.assertEqual(map_category_to_allowed("Khác", db_cats), "Chi tiêu khác")

        norm_false_qr = normalize_and_validate({
            "merchant": "WinMart",
            "total_amount": 237576,
            "category": "Thực phẩm",
            "payment_method": "QR",
            "payment_method_raw": "Quét QR để xuất hóa đơn điện tử",
            "items": [{"name": "Táo", "quantity": 1, "unit_price": 237576, "amount": 237576, "category": "Thực phẩm"}],
        }, db_cats)
        self.assertEqual(norm_false_qr["payment_method"], "UNKNOWN")
        self.assertFalse(norm_false_qr["payment_eligible"])

    def test_17_ocr_api_endpoints_and_acid_wallet_deduction(self):
        """Kiểm chứng 3 API /api/ocr/*: nhận diện phương thức thanh toán, chặn QR/Transfer/Card/Unknown, chỉ lưu Tiền mặt vào Ví Tiền mặt."""
        import base64
        import io
        from PIL import Image
        from modules.database import AuditLog, Transaction, User, Wallet, session_scope

        # Tạo ảnh JPEG hợp lệ nhỏ trong bộ nhớ
        buf = io.BytesIO()
        Image.new("RGB", (200, 100), color=(255, 255, 255)).save(buf, format="JPEG")
        jpeg_bytes = buf.getvalue()
        b64_data_url = "data:image/jpeg;base64," + base64.b64encode(jpeg_bytes).decode("ascii")

        fake_cash_ocr_result = {
            "merchant": "Highlands Coffee",
            "total_amount": 95000,
            "timestamp": "2026-10-26T14:30:00",
            "category": "Ăn uống & Cà phê ngoài",
            "payment_method": "CASH",
            "payment_method_evidence": "+ Tiền mặt VND 95,000",
            "items": [
                {"name": "Phin Sữa Đá", "quantity": 1, "unit_price": 45000, "amount": 45000, "category": "Ăn uống & Cà phê ngoài"},
                {"name": "Trà Sen Vàng", "quantity": 1, "unit_price": 50000, "amount": 50000, "category": "Ăn uống & Cà phê ngoài"},
            ],
            "confidence": 0.96,
            "source": "gemini_vision (gemini-3.5-flash-lite)",
            "warnings": [],
        }

        fake_qr_ocr_result = {
            "merchant": "Highlands Coffee",
            "total_amount": 16000,
            "timestamp": "2026-04-11T13:16:00",
            "category": "Ăn uống & Cà phê ngoài",
            "payment_method": "QR",
            "payment_method_evidence": "VietQRPay 16.000",
            "items": [
                {"name": "Phin Sữa Đá L", "quantity": 1, "unit_price": 16000, "amount": 16000, "category": "Ăn uống & Cà phê ngoài"},
            ],
            "confidence": 0.97,
            "source": "gemini_vision (gemini-3.5-flash-lite)",
            "warnings": [],
        }

        bank_wallet_id = "W_OB_VCB_1028475938"
        cash_wallet_id = None
        cash_wallet_created_for_test = False
        with session_scope() as db:
            orig_ru_acc = db.get(User, "usr_001").round_up_accumulated
            existing_cash = db.query(Wallet).filter_by(user_id="usr_001", wallet_type="CASH").first()
            if existing_cash:
                cash_wallet_id = existing_cash.id
                orig_cash_bal = existing_cash.current_balance
                existing_cash.current_balance = 500000
            else:
                cash_wallet_id = "wallet_cash_test_ocr_01"
                cash_wallet_created_for_test = True
                orig_cash_bal = 500000
                db.add(Wallet(
                    id=cash_wallet_id,
                    user_id="usr_001",
                    wallet_name="Ví Tiền mặt",
                    wallet_type="CASH",
                    initial_balance=500000,
                    current_balance=500000,
                    currency="VND",
                    connection_status="MANUAL",
                    created_at="2026-10-01T00:00:00",
                    updated_at="2026-10-01T00:00:00",
                ))

        created_ref = None
        app.config["TESTING"] = True
        try:
            with app.test_client() as client:
                _login_demo_session(client)

                # 1. GET /add-transaction render đúng ví & danh mục động + thông báo chỉ tính Tiền mặt
                page = client.get("/add-transaction?mode=ocr")
                self.assertEqual(page.status_code, 200)
                page_html = page.data.decode("utf-8")
                self.assertIn("Ví Tiền mặt", page_html)
                self.assertIn("OCR_CATEGORIES", page_html)
                self.assertIn("ocr-payment-card", page_html)
                m_cats = re.search(r"const OCR_CATEGORIES = (\[.*?\]);", page_html)
                self.assertIsNotNone(m_cats)
                rendered_cats = json.loads(m_cats.group(1))
                self.assertIn("Ăn uống & Cà phê ngoài", rendered_cats)

                # 2. POST /api/ocr/camera-capture với base64 lỗi -> HTTP 400 JSON
                bad_cam = client.post("/api/ocr/camera-capture", json={"image": "not-valid-base64!!!"})
                self.assertEqual(bad_cam.status_code, 400)
                self.assertFalse(bad_cam.get_json()["ok"])

                # 3. Quét hóa đơn QR (VietQRPay) -> trả payment_eligible=False và CHẶN lưu kể cả khi client giả mạo payment_method='CASH'
                with patch("app.scan_with_fallback", return_value=fake_qr_ocr_result):
                    qr_scan = client.post(
                        "/api/ocr/scan-receipt",
                        data={"receipt": (io.BytesIO(jpeg_bytes), "qr_bill.jpg", "image/jpeg")},
                        content_type="multipart/form-data",
                    )
                    self.assertEqual(qr_scan.status_code, 200)
                    qr_json = qr_scan.get_json()
                    self.assertTrue(qr_json["ok"])
                    self.assertEqual(qr_json["payment_method"], "QR")
                    self.assertFalse(qr_json["is_cash_payment"])
                    self.assertFalse(qr_json["payment_eligible"])
                    qr_token = qr_json["scan_token"]

                # Cố tình gửi confirm cho hóa đơn QR (kể cả giả mạo payment_method='CASH') -> phải bị CHẶN 400!
                qr_confirm = client.post("/api/ocr/confirm-receipt", json={
                    "merchant": "Highlands Coffee",
                    "timestamp": "2026-04-11T13:16",
                    "wallet": "Ví Tiền mặt",
                    "wallet_id": cash_wallet_id,
                    "scan_token": qr_token,
                    "payment_method": "CASH",
                    "items": [
                        {"name": "Phin Sữa Đá L", "quantity": 1, "unit_price": 16000, "amount": 16000, "category": "Cà phê"},
                    ],
                })
                self.assertEqual(qr_confirm.status_code, 400)
                qr_cjson = qr_confirm.get_json()
                self.assertFalse(qr_cjson["success"])
                self.assertEqual(qr_cjson["code"], "NON_CASH_PAYMENT_NOT_ALLOWED")

                # 4. Quét hóa đơn TIỀN MẶT qua upload + camera Base64 -> payment_eligible=True
                with patch("app.scan_with_fallback", return_value=fake_cash_ocr_result):
                    scan_res = client.post(
                        "/api/ocr/scan-receipt",
                        data={"receipt": (io.BytesIO(jpeg_bytes), "blob", "image/jpeg")},
                        content_type="multipart/form-data",
                    )
                    self.assertEqual(scan_res.status_code, 200)
                    scan_json = scan_res.get_json()
                    self.assertTrue(scan_json["ok"])
                    self.assertEqual(scan_json["data"]["total_amount"], 95000)
                    self.assertEqual(scan_json["payment_method"], "CASH")
                    self.assertTrue(scan_json["payment_eligible"])

                    cam_res = client.post("/api/ocr/camera-capture", json={"image": b64_data_url})
                    self.assertEqual(cam_res.status_code, 200)
                    cam_json = cam_res.get_json()
                    self.assertTrue(cam_json["ok"])
                    self.assertTrue(cam_json["payment_eligible"])
                    cash_token = cam_json["scan_token"]

                # 4b. Cố tình lưu hóa đơn Tiền mặt vào ví Ngân hàng -> phải bị chặn (CASH_WALLET_REQUIRED)
                wrong_wallet_res = client.post("/api/ocr/confirm-receipt", json={
                    "merchant": "Highlands Coffee",
                    "timestamp": "2026-10-26T14:30",
                    "wallet": "Vietcombank · 5938",
                    "wallet_id": bank_wallet_id,
                    "scan_token": cash_token,
                    "payment_method": "CASH",
                    "items": [
                        {"name": "Phin Sữa Đá", "quantity": 1, "unit_price": 45000, "amount": 45000, "category": "Cà phê"},
                    ],
                })
                self.assertEqual(wrong_wallet_res.status_code, 400)
                self.assertEqual(wrong_wallet_res.get_json()["code"], "CASH_WALLET_REQUIRED")

                # 5. POST /api/ocr/confirm-receipt lưu 2 món TIỀN MẶT vào Ví Tiền mặt -> thành công ACID
                confirm_res = client.post("/api/ocr/confirm-receipt", json={
                    "merchant": "Highlands Coffee",
                    "timestamp": "2026-10-26T14:30",
                    "wallet": "Ví Tiền mặt",
                    "wallet_id": cash_wallet_id,
                    "scan_token": cash_token,
                    "payment_method": "CASH",
                    "items": [
                        {"name": "Phin Sữa Đá", "quantity": 1, "unit_price": 45000, "amount": 45000, "category": "Cà phê"},
                        {"name": "Trà Sen Vàng", "quantity": 1, "unit_price": 50000, "amount": 50000, "category": "Ăn uống & Cà phê ngoài"},
                    ],
                })
                self.assertEqual(confirm_res.status_code, 200)
                cjson = confirm_res.get_json()
                self.assertTrue(cjson["success"])
                self.assertEqual(cjson["transaction_count"], 2)
                self.assertEqual(cjson["total_amount"], 95000)
                self.assertEqual(cjson["wallet_balance"], 500000 - 95000)
                self.assertEqual(cjson["payment_method"], "CASH")
                created_ref = cjson["reference_code"]

                # Kiểm tra trực tiếp trong SQLite
                with session_scope() as db:
                    saved_txns = db.query(Transaction).filter(
                        Transaction.source == "OCR",
                        Transaction.reference_code.like(f"{created_ref}%"),
                    ).all()
                    self.assertEqual(len(saved_txns), 2)
                    for t in saved_txns:
                        self.assertEqual(t.wallet_id, cash_wallet_id)
                        self.assertIsNotNone(t.category_id, "OCR transaction must have valid category_id")
                        meta = json.loads(t.receipt_meta_json or "{}")
                        self.assertEqual(meta.get("payment_method"), "CASH")
                    w_after = db.query(Wallet).filter_by(id=cash_wallet_id).first()
                    self.assertEqual(w_after.current_balance, 500000 - 95000)
                    ocr_aud = db.query(AuditLog).filter(AuditLog.target.like(f"%{created_ref}%")).first()
                    self.assertIsNotNone(ocr_aud)
                    self.assertNotIn("T", ocr_aud.timestamp)
                    self.assertEqual(ocr_aud.user_id, "usr_001")
        finally:
            # Rollback sạch để giữ nguyên trạng thái baseline
            with session_scope() as db:
                if created_ref:
                    db.query(Transaction).filter(Transaction.reference_code.like(f"{created_ref}%")).delete(synchronize_session=False)
                    db.query(AuditLog).filter(AuditLog.target.like(f"%{created_ref}%")).delete(synchronize_session=False)
                db.query(AuditLog).filter(AuditLog.action.in_([
                    "Quét hóa đơn AI OCR",
                    "Quét hóa đơn từ camera (AI OCR)",
                    "Từ chối lưu hóa đơn OCR (Không phải tiền mặt)",
                ])).delete(synchronize_session=False)
                if cash_wallet_created_for_test:
                    db.query(Wallet).filter_by(id=cash_wallet_id).delete(synchronize_session=False)
                else:
                    w_row = db.query(Wallet).filter_by(id=cash_wallet_id).first()
                    if w_row:
                        w_row.current_balance = orig_cash_bal
                u_row = db.get(User, "usr_001")
                if u_row:
                    u_row.round_up_accumulated = orig_ru_acc

    def test_18_open_banking_connect_preserves_existing_wallets_and_consent_enforcement(self):
        """Kiểm chứng connect Open Banking không xóa ví cũ, bật/tắt scope & chặn sync khi revoke."""
        from modules.database import User, Wallet, BankConsent, AuditLog, session_scope
        from modules.auth import get_user_by_id, sanitize_user

        with session_scope() as db:
            orig_wallets = {
                w.id: (w.connection_status, w.current_balance, w.consent_id)
                for w in db.query(Wallet).filter_by(user_id="usr_001").all()
            }
            orig_consents = {
                c.consent_id: (c.status, c.scopes, c.expires_at)
                for c in db.query(BankConsent).filter_by(user_id="usr_001").all()
            }

        created_wallet_id = None
        created_consent_id = None
        try:
            with app.test_client() as client:
                with client.session_transaction() as sess:
                    sess['user'] = sanitize_user(get_user_by_id("usr_001"))

                # 1. Liên kết thêm BIDV -> không được archive 3 ví cũ
                res = client.post("/api/open-banking/connect", json={
                    "bank_id": "BIDV",
                    "consent_confirmed": True,
                    "scopes": ["read_balance", "read_transactions", "analyze_ai"],
                })
                self.assertEqual(res.status_code, 200)
                data = res.get_json()
                self.assertTrue(data["success"])
                created_wallet_id = data["wallet"]["id"]
                created_consent_id = data["consent"]["consent_id"]

                with session_scope() as db:
                    for wid in orig_wallets:
                        w = db.query(Wallet).filter_by(id=wid).first()
                        self.assertIsNotNone(w)
                        self.assertNotEqual(w.connection_status, "ARCHIVED", "Connect must NOT archive existing wallets!")

                # 2. Tắt scope read_balance -> GET /api/wallets phải ẩn số dư ví vừa tạo
                r_toggle = client.post("/api/consent/toggle-scope", json={
                    "consent_id": created_consent_id,
                    "scope": "read_balance",
                    "enabled": False,
                })
                self.assertEqual(r_toggle.status_code, 200)
                r_wallets = client.get("/api/wallets")
                w_match = next(w for w in r_wallets.get_json()["wallets"] if w["id"] == created_wallet_id)
                self.assertTrue(w_match.get("balanceHidden"))
                self.assertIsNone(w_match.get("currentBalance"))

                # 3. Unknown consent ID phải trả 404
                r_404 = client.post("/api/consent/revoke", json={"consent_id": "CONSENT_NOT_EXIST"})
                self.assertEqual(r_404.status_code, 404)

                # 4. Revoke consent -> /api/sync-bank phải bị chặn (403)
                r_rev = client.post("/api/consent/revoke", json={"consent_id": created_consent_id})
                self.assertEqual(r_rev.status_code, 200)
                r_sync = client.post("/api/sync-bank", json={"bank": "BIDV"})
                self.assertEqual(r_sync.status_code, 403)
        finally:
            with session_scope() as db:
                if created_wallet_id:
                    db.query(Wallet).filter_by(id=created_wallet_id).delete(synchronize_session=False)
                if created_consent_id:
                    db.query(BankConsent).filter_by(consent_id=created_consent_id).delete(synchronize_session=False)
                for wid, (st, bal, cid) in orig_wallets.items():
                    w = db.query(Wallet).filter_by(id=wid).first()
                    if w:
                        w.connection_status = st
                        w.current_balance = bal
                        w.consent_id = cid
                for cid, (st, sc, exp) in orig_consents.items():
                    c = db.query(BankConsent).filter_by(consent_id=cid).first()
                    if c:
                        c.status = st
                        c.scopes = sc
                        c.expires_at = exp
                db.query(AuditLog).filter(AuditLog.target.like("%BIDV%")).delete(synchronize_session=False)

    def test_19_manual_add_transaction_acid_and_float_amount_parser(self):
        """Kiểm chứng parser tiền không nhân 10x với float và POST /add-transaction ACID (OUTFLOW, INFLOW, TRANSFER)."""
        from app import _parse_vnd_amount
        from modules.database import User, Wallet, Transaction, session_scope
        from modules.auth import get_user_by_id, sanitize_user

        # 1. Parser kiểm chứng không bị lỗi 10x và giữ nguyên dấu âm
        self.assertEqual(_parse_vnd_amount("50000.0"), 50000)
        self.assertEqual(_parse_vnd_amount(50000.0), 50000)
        self.assertEqual(_parse_vnd_amount("1.500.000"), 1500000)
        self.assertEqual(_parse_vnd_amount("-500000"), -500000)

        with session_scope() as db:
            u = db.query(User).filter_by(id="usr_001").first()
            orig_ru = int(u.round_up_accumulated or 0)
            vcb = db.query(Wallet).filter(Wallet.user_id == "usr_001", Wallet.provider_code == "VCB").first()
            vcb_id = vcb.id
            vcb_name = vcb.wallet_name
            orig_bal = int(vcb.current_balance)
            orig_txn_ids = {t.id for t in db.query(Transaction.id).filter_by(wallet_id=vcb_id).all()}

        try:
            with app.test_client() as client:
                with client.session_transaction() as sess:
                    sess['user'] = sanitize_user(get_user_by_id("usr_001"))

                # OUTFLOW 43,000đ -> trừ ví 43,000đ và tăng round_up (+7,000đ với bước 10,000đ)
                r1 = client.post("/add-transaction", data={
                    "type": "OUTFLOW",
                    "amount": "43000",
                    "category": "Cà phê",
                    "bank": vcb_name,
                    "note": "TEST_MANUAL_COFFEE",
                    "date": "2026-10-26",
                })
                self.assertEqual(r1.status_code, 302)

                # TRANSFER 100,000đ -> không crash CheckConstraint
                r2 = client.post("/add-transaction", data={
                    "type": "TRANSFER",
                    "amount": "100000",
                    "category": "Khác",
                    "bank": vcb_name,
                    "note": "TEST_MANUAL_TRANSFER",
                    "date": "2026-10-26",
                })
                self.assertEqual(r2.status_code, 302)

                # INFLOW 200,000đ -> cộng ví 200,000đ
                r3 = client.post("/add-transaction", data={
                    "type": "INFLOW",
                    "amount": "200000",
                    "category": "Tiền thưởng",
                    "bank": vcb_name,
                    "note": "TEST_MANUAL_BONUS",
                    "date": "2026-10-26",
                })
                self.assertEqual(r3.status_code, 302)

                with session_scope() as db:
                    new_txns = db.query(Transaction).filter(
                        Transaction.wallet_id == vcb_id,
                        ~Transaction.id.in_(orig_txn_ids),
                    ).all()
                    self.assertEqual(len(new_txns), 3)
                    for nt in new_txns:
                        self.assertIsNotNone(nt.category_id)
                        self.assertEqual(nt.wallet_id, vcb_id)
                    vcb_after = db.query(Wallet).filter_by(id=vcb_id).first()
                    self.assertEqual(vcb_after.current_balance, orig_bal - 43000 - 100000 + 200000)
                    u_after = db.query(User).filter_by(id="usr_001").first()
                    self.assertEqual(u_after.round_up_accumulated, orig_ru + 7000)
        finally:
            with session_scope() as db:
                db.query(Transaction).filter(
                    Transaction.wallet_id == vcb_id,
                    ~Transaction.id.in_(orig_txn_ids),
                ).delete(synchronize_session=False)
                vcb_row = db.query(Wallet).filter_by(id=vcb_id).first()
                if vcb_row:
                    vcb_row.current_balance = orig_bal
                u_row = db.query(User).filter_by(id="usr_001").first()
                if u_row:
                    u_row.round_up_accumulated = orig_ru

    def test_20_credit_scoring_edge_cases_and_card_delete(self):
        """Kiểm chứng sửa lỗi tín dụng: 0% APR, 0% loan interest, thu nhập 0đ DTI=0, tách INSTALLMENT & DELETE card."""
        from modules.credit_scoring import compute_cashflow_credit_score, simulate_loan, analyze_credit_cards
        from modules.database import CreditAccount, session_scope
        from modules.auth import get_user_by_id, sanitize_user

        # 1. 0% APR phải giữ nguyên 0% và INSTALLMENT không tính vào utilization thẻ tín dụng
        cards_res = analyze_credit_cards([
            {"id": "c_zero", "account_name": "Thẻ 0%", "account_type": "CREDIT_CARD", "credit_limit": 20_000_000, "current_debt": 2_000_000, "interest_rate_apr": 0},
            {"id": "c_inst", "account_name": "Trả góp Laptop", "account_type": "INSTALLMENT", "credit_limit": 15_000_000, "current_debt": 12_000_000, "interest_rate_apr": 0},
        ])
        zero_card = next(c for c in cards_res["cards"] if c["id"] == "c_zero")
        self.assertEqual(zero_card["apr"], 0.0)
        self.assertEqual(zero_card["scenario_min"]["total_interest"], 0)
        self.assertAlmostEqual(cards_res["totals"]["utilization"], 10.0, places=1)

        # 2. Vay 0% lãi suất -> total_interest == 0 (không bao giờ âm)
        sim = simulate_loan(principal=10_000_000, months=12, annual_rate=0, monthly_income=18_000_000)
        self.assertEqual(sim["total_interest"], 0)

        # 3. Thu nhập = 0 -> điểm DTI phải = 0 (không tặng 100%)
        zero_inc_profile = compute_cashflow_credit_score([], monthly_income=0, credit_accounts=[])
        dti_cmp = next(c for c in zero_inc_profile["components"] if c["key"] == "dti")
        self.assertEqual(dti_cmp["percent"], 0.0)

        # 4. Tạo & DELETE /api/credit/cards/<id>
        created_card_id = None
        try:
            with app.test_client() as client:
                with client.session_transaction() as sess:
                    sess['user'] = sanitize_user(get_user_by_id("usr_001"))
                r_add = client.post("/api/credit/cards", json={
                    "name": "Test Delete Card",
                    "type": "CREDIT_CARD",
                    "limit": 10000000,
                    "debt": 0,
                    "apr": 0,
                })
                self.assertEqual(r_add.status_code, 200)
                created_card_id = r_add.get_json()["id"]

                r_del = client.delete(f"/api/credit/cards/{created_card_id}")
                self.assertEqual(r_del.status_code, 200)
                self.assertTrue(r_del.get_json()["success"])
                with session_scope() as db:
                    row = db.query(CreditAccount).filter_by(id=created_card_id).first()
                    self.assertEqual(row.status, "CLOSED")
        finally:
            if created_card_id:
                with session_scope() as db:
                    db.query(CreditAccount).filter_by(id=created_card_id).delete(synchronize_session=False)

    def test_21_round_up_config_target_goal_and_pis_ui_presence(self):
        """Kiểm chứng cập nhật/xóa target_goal_id Round-up và trang /goals có đủ hàm confirmPISPayment/cancelPISPayment."""
        from modules.database import User, SavingsGoal, session_scope
        from modules.auth import get_user_by_id, sanitize_user

        with session_scope() as db:
            u = db.query(User).filter_by(id="usr_001").first()
            orig_state = (u.round_up_enabled, u.round_up_step, u.round_up_goal_id)
            g = db.query(SavingsGoal).filter_by(user_id="usr_001").first()
            sample_gid = g.id if g else None

        try:
            with app.test_client() as client:
                with client.session_transaction() as sess:
                    sess['user'] = sanitize_user(get_user_by_id("usr_001"))

                if sample_gid:
                    r1 = client.post("/api/user/round-up/config", json={
                        "enabled": True,
                        "step": 50000,
                        "target_goal_id": sample_gid,
                    })
                    self.assertEqual(r1.status_code, 200)
                    self.assertEqual(r1.get_json()["round_up"]["target_goal_id"], sample_gid)

                    r2 = client.post("/api/user/round-up/config", json={
                        "enabled": True,
                        "step": 10000,
                        "target_goal_id": None,
                    })
                    self.assertEqual(r2.status_code, 200)
                    self.assertIsNone(r2.get_json()["round_up"]["target_goal_id"])

                rg = client.get("/goals")
                self.assertEqual(rg.status_code, 200)
                html = rg.get_data(as_text=True)
                self.assertIn("async function confirmPISPayment()", html)
                self.assertIn("function cancelPISPayment()", html)
                self.assertIn("saveRoundUpConfig()", html)
        finally:
            with session_scope() as db:
                u = db.query(User).filter_by(id="usr_001").first()
                if u:
                    u.round_up_enabled, u.round_up_step, u.round_up_goal_id = orig_state

    def test_22_admin_privilege_revocation_and_security_guards(self):
        """Kiểm chứng thu hồi quyền Admin có hiệu lực ngay, bảo vệ /api/ai/categorize, /qr & ẩn widget khi chưa login."""
        from modules.auth import get_user_by_id, sanitize_user

        with app.test_client() as client:
            # 1. Chưa đăng nhập -> /api/ai/categorize trả 401, /qr chuyển hướng login, /login không có chatbot FAB
            r_ai = client.post("/api/ai/categorize", json={"description": "Highlands 45k"})
            self.assertEqual(r_ai.status_code, 401)
            r_qr = client.get("/qr")
            self.assertEqual(r_qr.status_code, 302)
            r_login = client.get("/login")
            login_html = r_login.get_data(as_text=True)
            self.assertNotIn('id="chatbot-global-fab"', login_html)
            self.assertNotIn('id="desktop-demo-panel"', login_html)

            # 2. Giả mạo role='admin' trong session cookie của user thường -> @admin_required phải chặn bằng DB check (403 JSON)
            spoofed = sanitize_user(get_user_by_id("usr_001"))
            spoofed["role"] = "admin"
            with client.session_transaction() as sess:
                sess["user"] = spoofed
            r_admin_api = client.post("/admin/api/settings", json={"app_name": "Hacked"})
            self.assertEqual(r_admin_api.status_code, 403)
            self.assertFalse(r_admin_api.get_json()["success"])

    def test_23_chatbot_intent_routing_and_pii_masking(self):
        """Kiểm chứng routing intent Chatbot, không in (STK: None) và mask PII username ngắn + CMND 9 số."""
        from modules.chatbot_ai import generate_chatbot_response, mask_pii
        from modules.auth import get_user_by_id, sanitize_user
        from modules.open_banking import fetch_open_banking_transactions
        from modules.ai_categorizer import process_all_transactions
        from modules.health_scoring import compute_financial_health

        user = sanitize_user(get_user_by_id("usr_001"))
        txns = process_all_transactions(fetch_open_banking_transactions(user_id="usr_001", user_consents=user.get("consents", [])))
        health = compute_financial_health(txns)

        # 1. Hỏi tiết kiệm có chữ "làm sao / thế nào" -> phải ra lời khuyên tiết kiệm
        r_save = generate_chatbot_response("Làm sao để tiết kiệm thêm thế nào?", health, user_profile=user)
        self.assertTrue("tiết kiệm" in r_save.lower() or "kế hoạch" in r_save.lower())

        # 2. Hỏi ngân hàng liên kết -> tuyệt đối không chứa "None"
        r_bank = generate_chatbot_response("Tài khoản ngân hàng liên kết thế nào?", health, user_profile=user)
        self.assertNotIn("STK: None", r_bank)
        self.assertNotIn("•••• None", r_bank)

        # 3. Mask PII: username 4+ ký tự và CMND 9 số có nhãn
        masked, fields = mask_pii("User minh1234 dùng CMND: 123456789 thanh toán 500,000đ", user_profile={"username": "minh1234"})
        self.assertNotIn("minh1234", masked)
        self.assertNotIn("123456789", masked)
        self.assertIn("500,000đ", masked)

    def test_24_register_full_flow_and_duplicate_guards(self):
        """Kiểm chứng toàn bộ luồng đăng ký 4 bước (email -> OTP -> create -> goals -> login), readonly email & round_up_step=10000."""
        import app as finlab_app
        from modules.database import AuditLog, SessionLocal, User

        client = finlab_app.app.test_client()
        test_email = "test_audit_reg_24@finlab.local"
        test_phone = "0909887766"
        created_uid = None
        orig_mail_sender = os.environ.get("MAIL_SENDER")
        os.environ["MAIL_SENDER"] = ""  # dùng dev mode không gửi SMTP thật
        try:
            # 1. Trùng email đã có -> báo lỗi ngay bước 1
            with SessionLocal() as db:
                existing_u = db.get(User, "usr_001")
                existing_email = existing_u.email
                existing_phone = existing_u.phone

            r_dup = client.post("/register", data={"email": existing_email})
            self.assertEqual(r_dup.status_code, 200)
            self.assertIn("đã được đăng ký", r_dup.get_data(as_text=True))

            # 2. Bước 1: Đăng ký email mới -> sinh OTP trong REG_OTP_STORE
            r1 = client.post("/register", data={"email": test_email})
            self.assertEqual(r1.status_code, 302)
            self.assertIn("/register/otp", r1.headers.get("Location", ""))

            with client.session_transaction() as sess:
                token = sess.get("reg_otp_token")
            self.assertIsNotNone(token)
            otp_code = finlab_app.REG_OTP_STORE[token]["otp"]

            # 3. Bước 2: Nhập sai OTP -> báo lỗi, nhập đúng -> redirect /register/create
            r2_bad = client.post("/register/otp", data={"action": "verify", "otp": "000000"})
            self.assertEqual(r2_bad.status_code, 200)
            r2_ok = client.post("/register/otp", data={"action": "verify", "otp": otp_code})
            self.assertEqual(r2_ok.status_code, 302)
            self.assertIn("/register/create", r2_ok.headers.get("Location", ""))

            # 4. Bước 3: GET /register/create phải có readonly email & minlength động
            r3_get = client.get("/register/create")
            html3 = r3_get.get_data(as_text=True)
            self.assertIn("readonly", html3)
            self.assertIn(test_email, html3)

            # Trùng SĐT tại bước 3 phải bị chặn ngay
            if existing_phone:
                r3_dup_phone = client.post("/register/create", data={
                    "full_name": "Test User 24",
                    "email": test_email,
                    "phone": existing_phone,
                    "password": "TestPass24!",
                    "confirm_password": "TestPass24!",
                })
                self.assertEqual(r3_dup_phone.status_code, 200)
                self.assertIn("đã được đăng ký", r3_dup_phone.get_data(as_text=True))

            r3_ok = client.post("/register/create", data={
                "full_name": "Test User 24",
                "email": test_email,
                "phone": test_phone,
                "password": "TestPass24!",
                "confirm_password": "TestPass24!",
            })
            self.assertEqual(r3_ok.status_code, 302)
            self.assertIn("/register/goals", r3_ok.headers.get("Location", ""))

            # 5. Bước 4: Tỷ lệ sai (!= 100%) bị chặn; tỷ lệ đúng tạo user thành công
            r4_bad = client.post("/register/goals", data={
                "monthly_income": "15000000",
                "ratio_needs": "60", "ratio_wants": "30", "ratio_savings": "20",
            })
            self.assertEqual(r4_bad.status_code, 200)
            self.assertIn("100%", r4_bad.get_data(as_text=True))

            r4_ok = client.post("/register/goals", data={
                "goals": ["record", "saving"],
                "monthly_income": "15000000",
                "ratio_needs": "55", "ratio_wants": "25", "ratio_savings": "20",
            })
            self.assertEqual(r4_ok.status_code, 302)
            self.assertIn("/login", r4_ok.headers.get("Location", ""))

            with SessionLocal() as db:
                new_u = db.query(User).filter(User.email == test_email).first()
                self.assertIsNotNone(new_u)
                created_uid = new_u.id
                self.assertEqual(new_u.round_up_step, 10000)
                self.assertEqual(new_u.monthly_income, 15000000)
                self.assertEqual((new_u.needs_ratio, new_u.wants_ratio, new_u.savings_ratio), (55, 25, 20))

            # 6. Đăng nhập thành công bằng email mới & vào được /notifications (empty state)
            r_login = client.post("/login", data={"username": test_email, "password": "TestPass24!"})
            self.assertEqual(r_login.status_code, 302)
            self.assertIn("/dashboard", r_login.headers.get("Location", ""))
            r_notif = client.get("/notifications")
            self.assertEqual(r_notif.status_code, 200)
            self.assertIn("notif-empty-state", r_notif.get_data(as_text=True))
        finally:
            if orig_mail_sender is None:
                os.environ.pop("MAIL_SENDER", None)
            else:
                os.environ["MAIL_SENDER"] = orig_mail_sender
            if created_uid:
                with SessionLocal() as db:
                    u_del = db.get(User, created_uid)
                    if u_del:
                        db.query(AuditLog).filter(AuditLog.actor_name == u_del.username).delete()
                        db.delete(u_del)
                    db.commit()

    def test_25_profile_update_change_password_and_min_pwd_policy(self):
        """Kiểm chứng cập nhật hồ sơ, đổi mật khẩu theo chính sách min_password_length và Consent Center có PIS toggle."""
        import app as finlab_app
        from modules.auth import authenticate_user, get_user_by_id, reset_user_password, sanitize_user
        from modules.database import AuditLog, SessionLocal, User

        client = finlab_app.app.test_client()
        with SessionLocal() as db:
            u0 = db.get(User, "usr_002")
            orig = (u0.full_name, u0.email, u0.phone, u0.occupation, u0.monthly_income, u0.password_hash, u0.password_salt)
            other_email = db.get(User, "usr_001").email

        try:
            with client.session_transaction() as sess:
                sess["user"] = finlab_app._compact_session_user(sanitize_user(get_user_by_id("usr_002")))

            # Trang /profile phải chứa PIS scope toggle và MIN_PWD_LEN
            r_pg = client.get("/profile")
            self.assertEqual(r_pg.status_code, 200)
            pg_html = r_pg.get_data(as_text=True)
            self.assertIn("initiate_payment", pg_html)
            self.assertIn("MIN_PWD_LEN", pg_html)

            # Chặn trùng email người khác & chặn thu nhập <= 0
            r_dup = client.post("/api/profile/update", json={"email": other_email})
            self.assertEqual(r_dup.status_code, 400)
            r_bad_inc = client.post("/api/profile/update", json={"monthly_income": 0})
            self.assertEqual(r_bad_inc.status_code, 400)

            # Cập nhật hợp lệ
            r_ok = client.post("/api/profile/update", json={
                "full_name": "Demo Updated",
                "occupation": "Kỹ sư FinTech",
                "monthly_income": 22000000,
            })
            self.assertEqual(r_ok.status_code, 200)
            self.assertEqual(r_ok.get_json()["status"], "success")
            self.assertEqual(get_user_by_id("usr_002")["monthly_income"], 22000000)

            # Đổi mật khẩu: sai MK cũ -> 400; MK mới quá ngắn -> 400; hợp lệ -> 200
            r_pw_short = client.post("/api/profile/change-password", json={"old_password": "123", "new_password": "abc"})
            self.assertEqual(r_pw_short.status_code, 400)
            r_pw_wrong = client.post("/api/profile/change-password", json={"old_password": "wrong", "new_password": "NewPass25!"})
            self.assertEqual(r_pw_wrong.status_code, 400)
            r_pw_ok = client.post("/api/profile/change-password", json={"old_password": "123", "new_password": "NewPass25!"})
            self.assertEqual(r_pw_ok.status_code, 200)
            self.assertTrue(authenticate_user("demo", "NewPass25!", log_event=False)["success"])
        finally:
            with SessionLocal() as db:
                u = db.get(User, "usr_002")
                u.full_name, u.email, u.phone, u.occupation, u.monthly_income, u.password_hash, u.password_salt = orig
                db.query(AuditLog).filter(AuditLog.actor_name == "demo", AuditLog.action.in_(["Cập nhật thông tin cá nhân", "Đổi mật khẩu tài khoản"])).delete()
                db.commit()

    def test_26_budgets_ratio_suggestion_category_limits_and_locked_guard(self):
        """Kiểm chứng Budgets CRUD, tự chia tỷ lệ, gợi ý theo thu nhập và chặn tài khoản bị khóa ở mọi API."""
        import app as finlab_app
        from modules.auth import get_user_by_id, sanitize_user
        from modules.database import AuditLog, SessionLocal, User

        client = finlab_app.app.test_client()
        with SessionLocal() as db:
            u0 = db.get(User, "usr_002")
            orig_ratio = (u0.needs_ratio, u0.wants_ratio, u0.savings_ratio, u0.monthly_income, u0.status)
            orig_budgets = {b.category.category_name: b.amount_limit for b in u0.category_budgets if b.category}

        try:
            with client.session_transaction() as sess:
                sess["user"] = finlab_app._compact_session_user(sanitize_user(get_user_by_id("usr_002")))

            # 1. Gợi ý theo thu nhập
            r_sug = client.get("/api/user/budget-suggestion?income=30000000")
            self.assertEqual(r_sug.status_code, 200)
            self.assertEqual(r_sug.get_json()["suggestion"]["savings"], 35)

            # 2. Tự chia tỷ lệ: tổng != 100 -> 400; tổng == 100 -> 200
            r_bad = client.post("/api/user/budget-ratio", json={"needs": 50, "wants": 30, "savings": 10})
            self.assertEqual(r_bad.status_code, 400)
            r_good = client.post("/api/user/budget-ratio", json={"needs": 45, "wants": 25, "savings": 30, "monthly_income": 25000000})
            self.assertEqual(r_good.status_code, 200)
            self.assertTrue(r_good.get_json()["success"])

            # 3. Cập nhật hạn mức danh mục (/api/budgets/update & /api/user/category-budgets)
            r_b_bad = client.post("/api/budgets/update", json={"category": "Danh mục không tồn tại", "limit": 1000000})
            self.assertEqual(r_b_bad.status_code, 400)
            r_b_ok = client.post("/api/budgets/update", json={"category": "Mua sắm cá nhân", "limit": 2500000})
            self.assertEqual(r_b_ok.status_code, 200)
            self.assertEqual(get_user_by_id("usr_002")["category_budgets"].get("Mua sắm cá nhân"), 2500000)

            r_cb = client.post("/api/user/category-budgets", json={"Ăn uống & Cà phê ngoài": 3200000})
            self.assertEqual(r_cb.status_code, 200)
            self.assertEqual(get_user_by_id("usr_002")["category_budgets"].get("Ăn uống & Cà phê ngoài"), 3200000)

            # 4. Khóa user -> mọi API kể cả budget-ratio, budget-suggestion, pis/create đều phải trả 401!
            with SessionLocal() as db:
                db.get(User, "usr_002").status = "locked"
                db.commit()
            for ep, method in [
                ("/api/user/budget-ratio", "POST"),
                ("/api/user/budget-suggestion", "GET"),
                ("/api/pis/create", "POST"),
                ("/api/pis/confirm", "POST"),
            ]:
                with client.session_transaction() as sess:
                    sess["user"] = {"id": "usr_002", "username": "demo", "role": "user"}
                resp = client.post(ep, json={}) if method == "POST" else client.get(ep)
                self.assertEqual(resp.status_code, 401, f"Locked user must get 401 on {ep}")
        finally:
            with SessionLocal() as db:
                u = db.get(User, "usr_002")
                u.needs_ratio, u.wants_ratio, u.savings_ratio, u.monthly_income, u.status = orig_ratio
                db.query(AuditLog).filter(
                    AuditLog.actor_name == "demo",
                    AuditLog.action.in_(["Tự chia ngân sách theo thu nhập", "Điều chỉnh hạn mức danh mục", "Cập nhật hạn mức chi tiêu"]),
                ).delete()
                db.commit()
            from modules.auth import update_user_field
            update_user_field("usr_002", "category_budgets", orig_budgets)

    def test_27_goals_crud_acid_wallet_deposit_and_roundup_ui_sync(self):
        """Kiểm chứng Goals CRUD, nạp tiền trừ ví ACID, đồng bộ hiển thị accumulated_total của Heo đất và đổ tiền lẻ."""
        import app as finlab_app
        from modules.auth import get_user_by_id, sanitize_user
        from modules.database import AuditLog, SavingsGoal, SessionLocal, Transaction, User, Wallet

        client = finlab_app.app.test_client()
        created_goal_id = None
        with SessionLocal() as db:
            u0 = db.get(User, "usr_001")
            orig_ru = (u0.round_up_enabled, u0.round_up_step, u0.round_up_accumulated, u0.round_up_goal_id)
            w0 = db.query(Wallet).filter(Wallet.user_id == "usr_001", Wallet.connection_status != "ARCHIVED").first()
            orig_w_id, orig_w_bal = w0.id, w0.current_balance
            before_txn_ids = {t.id for t in db.query(Transaction.id).all()}

        try:
            with client.session_transaction() as sess:
                sess["user"] = finlab_app._compact_session_user(sanitize_user(get_user_by_id("usr_001")))

            # 1. Tạo mục tiêu mới
            r_add = client.post("/api/goals", json={
                "name": "Quỹ Test Audit 27",
                "target": 5000000,
                "current": 200000,
                "deadline": "2027-06",
                "icon": "laptop",
                "color": "#2563EB",
            })
            self.assertEqual(r_add.status_code, 200)
            created_goal_id = r_add.get_json()["goal"]["id"]

            # 2. Nạp tiền vào mục tiêu CÓ trừ ví nguồn (ACID)
            r_dep = client.post(f"/api/goals/{created_goal_id}/deposit", json={
                "amount": 300000,
                "wallet_id": orig_w_id,
            })
            self.assertEqual(r_dep.status_code, 200)
            self.assertEqual(r_dep.get_json()["goal"]["current_amount"], 500000)
            with SessionLocal() as db:
                self.assertEqual(db.get(Wallet, orig_w_id).current_balance, orig_w_bal - 300000)

            # 3. Kiểm tra trang /goals hiển thị đúng accumulated_total (không bị lỗi ru_cfg.accumulated Undefined)
            with SessionLocal() as db:
                db.get(User, "usr_001").round_up_accumulated = 27000
                db.commit()
            r_goals_pg = client.get("/goals")
            self.assertEqual(r_goals_pg.status_code, 200)
            self.assertIn("27,000đ", r_goals_pg.get_data(as_text=True))

            # 4. Đổ tiền lẻ Heo đất vào mục tiêu mới -> accumulated_total về 0 và UI hiện 0đ
            r_ru = client.post("/api/user/round-up/transfer", json={"goal_id": created_goal_id})
            self.assertEqual(r_ru.status_code, 200)
            self.assertEqual(r_ru.get_json()["accumulated_total"], 0)
            r_goals_after = client.get("/goals")
            self.assertIn('id="ru-accumulated-display">0đ<', r_goals_after.get_data(as_text=True))

            # 5. Xóa mục tiêu
            r_del = client.delete(f"/api/goals/{created_goal_id}")
            self.assertEqual(r_del.status_code, 200)
            created_goal_id = None
        finally:
            with SessionLocal() as db:
                if created_goal_id:
                    g = db.get(SavingsGoal, created_goal_id)
                    if g:
                        db.delete(g)
                u = db.get(User, "usr_001")
                u.round_up_enabled, u.round_up_step, u.round_up_accumulated, u.round_up_goal_id = orig_ru
                w = db.get(Wallet, orig_w_id)
                if w:
                    w.current_balance = orig_w_bal
                for tid in {t.id for t in db.query(Transaction.id).all()} - before_txn_ids:
                    t = db.get(Transaction, tid)
                    if t:
                        db.delete(t)
                db.query(AuditLog).filter(AuditLog.target.in_(["Quỹ Test Audit 27"])).delete()
                db.commit()

    def test_28_wallets_crud_transfer_consent_revoke_and_decrypt(self):
        """Kiểm chứng Wallet CRUD (có cả error/message), chuyển ví ACID từ /api/wallets/transfer & /add-transaction TRANSFER, decrypt_account_number và UI revoke consent."""
        import app as finlab_app
        from modules.auth import get_user_by_id, sanitize_user
        from modules.open_banking import decrypt_account_number, encrypt_account_number
        from modules.database import AuditLog, BankConsent, SessionLocal, Transaction, Wallet

        # 1. Kiểm tra decrypt_account_number hoạt động chính xác
        enc = encrypt_account_number("1028475938")
        self.assertEqual(decrypt_account_number(enc), "1028475938")

        client = finlab_app.app.test_client()
        created_w_ids = []
        with SessionLocal() as db:
            before_txn_ids = {t.id for t in db.query(Transaction.id).all()}
            c0 = db.query(BankConsent).filter(BankConsent.user_id == "usr_001", BankConsent.status == "ACTIVE").first()
            orig_cid = c0.consent_id if c0 else None
            orig_c_scopes = c0.scopes if c0 else None

        try:
            with client.session_transaction() as sess:
                sess["user"] = finlab_app._compact_session_user(sanitize_user(get_user_by_id("usr_001")))

            # 2. Validation lỗi phải trả cả 'error' và 'message'
            r_bad_w = client.post("/api/wallets", json={"name": ""})
            self.assertEqual(r_bad_w.status_code, 400)
            self.assertTrue(r_bad_w.get_json().get("message"))
            self.assertTrue(r_bad_w.get_json().get("error"))

            # 3. Tạo 2 ví thủ công -> sửa -> chuyển nội bộ qua /api/wallets/transfer -> chuyển qua /add-transaction TRANSFER
            r_w1 = client.post("/api/wallets", json={"name": "Ví Audit A", "type": "cash", "initialBalance": 1000000})
            r_w2 = client.post("/api/wallets", json={"name": "Ví Audit B", "type": "cash", "initialBalance": 500000})
            self.assertEqual(r_w1.status_code, 201)
            self.assertEqual(r_w2.status_code, 201)
            w1_id = r_w1.get_json()["wallet"]["id"]
            w2_id = r_w2.get_json()["wallet"]["id"]
            created_w_ids.extend([w1_id, w2_id])

            r_upd = client.put(f"/api/wallets/{w1_id}", json={"name": "Ví Audit A1", "currentBalance": 1200000})
            self.assertEqual(r_upd.status_code, 200)

            r_trf_bad = client.post("/api/wallets/transfer", json={"fromId": w1_id, "toId": w2_id, "amount": 99999999})
            self.assertEqual(r_trf_bad.status_code, 400)
            self.assertTrue(r_trf_bad.get_json().get("message"))

            r_trf = client.post("/api/wallets/transfer", json={"fromId": w1_id, "toId": w2_id, "amount": 200000})
            self.assertEqual(r_trf.status_code, 200)
            self.assertEqual(r_trf.get_json()["fromBalance"], 1000000)
            self.assertEqual(r_trf.get_json()["toBalance"], 700000)

            # Chuyển qua form /add-transaction tab TRANSFER -> trừ A1 và cộng B!
            r_form_trf = client.post("/add-transaction", data={
                "type": "TRANSFER",
                "amount": "150000",
                "bank": "Ví Audit A1",
                "to_bank": "Ví Audit B",
                "note": "Chuyển thử tab transfer",
                "date": "2026-12-04",
            })
            self.assertEqual(r_form_trf.status_code, 302)
            with SessionLocal() as db:
                self.assertEqual(db.get(Wallet, w1_id).current_balance, 850000)
                self.assertEqual(db.get(Wallet, w2_id).current_balance, 850000)

            # 4. Revoke consent -> managementMode phải thành 'manual' và connectionStatus == 'DISCONNECTED'
            if orig_cid:
                r_rev = client.post("/api/consent/revoke", json={"consent_id": orig_cid})
                self.assertEqual(r_rev.status_code, 200)
                u_after_rev = get_user_by_id("usr_001")
                rev_w = next((w for w in u_after_rev["wallets"] if w.get("consentId") == orig_cid), None)
                if rev_w:
                    self.assertEqual(rev_w["connectionStatus"], "DISCONNECTED")
                    self.assertEqual(rev_w["managementMode"], "manual")
                # Cấp lại quyền
                r_reauth = client.post("/api/consent/reauthorize", json={"consent_id": orig_cid})
                self.assertEqual(r_reauth.status_code, 200)
                u_after_re = get_user_by_id("usr_001")
                re_w = next((w for w in u_after_re["wallets"] if w.get("consentId") == orig_cid), None)
                if re_w:
                    self.assertEqual(re_w["connectionStatus"], "CONNECTED")
                    self.assertEqual(re_w["managementMode"], "connect")

            # Xóa ví
            for wid in created_w_ids:
                self.assertEqual(client.delete(f"/api/wallets/{wid}").status_code, 200)
        finally:
            with SessionLocal() as db:
                for tid in {t.id for t in db.query(Transaction.id).all()} - before_txn_ids:
                    t = db.get(Transaction, tid)
                    if t:
                        db.delete(t)
                for wid in created_w_ids:
                    w = db.get(Wallet, wid)
                    if w:
                        db.delete(w)
                if orig_cid and orig_c_scopes is not None:
                    c = db.get(BankConsent, orig_cid)
                    if c:
                        c.status = "ACTIVE"
                        c.scopes = orig_c_scopes
                    for w in db.query(Wallet).filter_by(consent_id=orig_cid).all():
                        w.connection_status = "CONNECTED"
                db.query(AuditLog).filter(AuditLog.target.like("%Ví Audit%")).delete()
                db.commit()

    def test_29_dashboard_analytics_ai_categorize_webhook_and_qr(self):
        """Kiểm chứng đồng bộ tháng Dashboard/Analytics, /api/ai/categorize, /api/sync-bank, /mobile-access và /qr."""
        import app as finlab_app
        from modules.auth import get_user_by_id, sanitize_user

        client = finlab_app.app.test_client()
        with client.session_transaction() as sess:
            sess["user"] = finlab_app._compact_session_user(sanitize_user(get_user_by_id("usr_001")))

        # 1. /api/ai/categorize: nhận diện chi tiêu + trích xuất số tiền 45k & 1.5tr
        r_ai1 = client.post("/api/ai/categorize", json={"description": "Cà phê Highlands 45k", "type": "OUTFLOW"})
        self.assertEqual(r_ai1.status_code, 200)
        d1 = r_ai1.get_json()
        self.assertEqual(d1["category"], "Cà phê")
        self.assertEqual(d1["suggested_amount"], 45000)

        r_ai2 = client.post("/api/ai/categorize", json={"description": "Lương công ty 1.5tr", "type": "INFLOW"})
        self.assertEqual(r_ai2.status_code, 200)
        d2 = r_ai2.get_json()
        self.assertEqual(d2["category"], "Tiền lương")
        self.assertEqual(d2["suggested_amount"], 1500000)

        # 2. /api/sync-bank cho ngân hàng đang có consent ACTIVE
        r_sync = client.post("/api/sync-bank", json={"bank": "VCB"})
        self.assertEqual(r_sync.status_code, 200)
        self.assertTrue(r_sync.get_json()["success"])

        # 3. /mobile-access & /qr
        r_mob = client.get("/mobile-access")
        self.assertEqual(r_mob.status_code, 200)
        r_qr = client.get("/qr")
        self.assertIn(r_qr.status_code, (200, 501))
        if r_qr.status_code == 200:
            self.assertEqual(r_qr.mimetype, "image/png")

    def test_30_admin_portal_categories_settings_and_audit_logs(self):
        """Kiểm chứng Admin Categories CRUD + ràng buộc type/bucket, Settings validation bounds, và Audit Logs export."""
        import app as finlab_app
        from modules.auth import get_user_by_id, sanitize_user
        from modules.database import AuditLog, Category, SessionLocal

        client = finlab_app.app.test_client()
        orig_settings = finlab_app.load_system_settings()
        created_cat_id = None

        try:
            with client.session_transaction() as sess:
                sess["user"] = finlab_app._compact_session_user(sanitize_user(get_user_by_id("usr_admin")))

            # 1. Không cho phép tạo danh mục EXPENSE với bucket INCOME
            r_bad_cat = client.post("/admin/api/categories", json={
                "name": "Test Bad Bucket", "type": "EXPENSE", "bucket": "INCOME",
            })
            self.assertEqual(r_bad_cat.status_code, 400)

            # 2. Tạo danh mục INCOME tự ép bucket=INCOME -> sửa -> ẩn -> hiện
            r_add_cat = client.post("/admin/api/categories", json={
                "name": "Test Audit Income 30", "type": "INCOME", "bucket": "WANTS", "keywords": ["TESTINC30"],
            })
            self.assertEqual(r_add_cat.status_code, 200)
            cat_obj = r_add_cat.get_json()["category"]
            created_cat_id = cat_obj["id"]
            self.assertEqual(cat_obj["bucket"], "INCOME")

            r_toggle = client.post(f"/admin/api/categories/{created_cat_id}/toggle-hidden")
            self.assertEqual(r_toggle.status_code, 200)
            self.assertTrue(r_toggle.get_json()["is_hidden"])

            # 3. Settings validation bounds (timeout < 5 hoặc min_pwd < 4 -> 400)
            r_set_bad = client.post("/admin/api/settings", json={"session_timeout_minutes": 2, "min_password_length": 6})
            self.assertEqual(r_set_bad.status_code, 400)
            r_set_ok = client.post("/admin/api/settings", json={
                "app_name": orig_settings.get("app_name", "FinLab"),
                "currency": orig_settings.get("currency", "VNĐ"),
                "date_format": orig_settings.get("date_format", "DD/MM/YYYY"),
                "session_timeout_minutes": 45,
                "min_password_length": 6,
                "open_banking_sandbox": True,
            })
            self.assertEqual(r_set_ok.status_code, 200)

            # 4. Audit logs page & export JSON
            r_logs = client.get("/admin/audit-logs")
            self.assertEqual(r_logs.status_code, 200)
            r_exp = client.get("/admin/api/audit-logs/export")
            self.assertEqual(r_exp.status_code, 200)
            self.assertIsInstance(r_exp.get_json(), list)
        finally:
            finlab_app.save_system_settings(orig_settings)
            if created_cat_id:
                with SessionLocal() as db:
                    c = db.get(Category, created_cat_id)
                    if c:
                        db.delete(c)
                    db.query(AuditLog).filter(AuditLog.target.like(f"%{created_cat_id}%")).delete()
                    db.commit()


if __name__ == "__main__":
    unittest.main()
