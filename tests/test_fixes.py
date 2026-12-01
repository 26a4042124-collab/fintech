import os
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

if __name__ == "__main__":
    unittest.main()
