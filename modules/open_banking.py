import json
import os
import secrets
import time
import base64
import hashlib
import hmac
from datetime import datetime, timedelta
from cryptography.fernet import Fernet

from modules.database import Category, SessionLocal, Transaction, Wallet

DATA_FILE = os.path.join(os.path.dirname(__file__), '..', 'data', 'mock_transactions.json')

# Danh mục các tổ chức tín dụng & trung gian thanh toán hỗ trợ Open Banking API
AVAILABLE_PROVIDERS = [
    {
        "id": "VCB",
        "name": "Vietcombank",
        "short_name": "VCB",
        "type": "bank",
        "account_no": "1028475938",
        "account_type": "Tài khoản thanh toán (VND)",
        "default_balance": 18200000,
        "description": "STK: 1028475938 · Nhận lương & Chi tiêu",
        "api_standard": "Open API v2.1 (Thông tư 64/2024/TT-NHNN)",
        "color": "#006837",
        "gradient": "linear-gradient(135deg, #0A4D2E 0%, #006837 60%, #15803D 100%)",
        "icon": "fa-building-columns",
        "auth_url_mock": "https://digibank.vietcombank.com.vn/open-api/oauth/authorize"
    },
    {
        "id": "TCB",
        "name": "Techcombank",
        "short_name": "TCB",
        "type": "bank",
        "account_no": "19038475920",
        "account_type": "Tài khoản thanh toán (VND)",
        "default_balance": 28500000,
        "description": "STK: 19038475920 · Chi tiêu hàng ngày & Quẹt thẻ",
        "api_standard": "Open API v2.1 (Thông tư 64/2024/TT-NHNN)",
        "color": "#E31B23",
        "gradient": "linear-gradient(135deg, #1A1A1A 0%, #2A2A2A 50%, #E8632A 100%)",
        "icon": "fa-building-columns",
        "auth_url_mock": "https://techcombank.com.vn/open-banking/oauth"
    },
    {
        "id": "MBB",
        "name": "MB Bank",
        "short_name": "MB",
        "type": "bank",
        "account_no": "0987654321",
        "account_type": "Tài khoản số đẹp (VND)",
        "default_balance": 7500000,
        "description": "STK: 0987654321 · Tiết kiệm số & Đầu tư",
        "api_standard": "Open API v2.1 (Thông tư 64/2024/TT-NHNN)",
        "color": "#002060",
        "gradient": "linear-gradient(135deg, #0B1D4F 0%, #002060 60%, #1D4ED8 100%)",
        "icon": "fa-building-columns",
        "auth_url_mock": "https://mbbank.com.vn/oauth/v2"
    },
    {
        "id": "CTG",
        "name": "VietinBank",
        "short_name": "Vietin",
        "type": "bank",
        "account_no": "10982736451",
        "account_type": "Tài khoản iPay (VND)",
        "default_balance": 12000000,
        "description": "STK: 10982736451 · Tài khoản iPay",
        "api_standard": "Open API v2.1 (Thông tư 64/2024/TT-NHNN)",
        "color": "#00558F",
        "gradient": "linear-gradient(135deg, #003366 0%, #00558F 100%)",
        "icon": "fa-building-columns",
        "auth_url_mock": "https://vietinbank.vn/open-api"
    },
    {
        "id": "BIDV",
        "name": "BIDV",
        "short_name": "BIDV",
        "type": "bank",
        "account_no": "1209876543",
        "account_type": "SmartBanking (VND)",
        "default_balance": 9800000,
        "description": "STK: 1209876543 · BIDV SmartBanking",
        "api_standard": "Open API v2.1 (Thông tư 64/2024/TT-NHNN)",
        "color": "#007A3D",
        "gradient": "linear-gradient(135deg, #004D25 0%, #007A3D 100%)",
        "icon": "fa-building-columns",
        "auth_url_mock": "https://smartbanking.bidv.com.vn"
    },
    {
        "id": "ACB",
        "name": "ACB",
        "short_name": "ACB",
        "type": "bank",
        "account_no": "246813579",
        "account_type": "ACB ONE (VND)",
        "default_balance": 15400000,
        "description": "STK: 246813579 · ACB ONE Digital",
        "api_standard": "Open API v2.1 (Thông tư 64/2024/TT-NHNN)",
        "color": "#005BAA",
        "gradient": "linear-gradient(135deg, #003F7A 0%, #005BAA 100%)",
        "icon": "fa-building-columns",
        "auth_url_mock": "https://acb.com.vn/oauth"
    },
    {
        "id": "MOMO",
        "name": "MoMo",
        "short_name": "MoMo",
        "type": "ewallet",
        "account_no": "0912345678",
        "account_type": "Ví điện tử MoMo",
        "default_balance": 3150000,
        "description": "Ví SĐT: 0912345678 · Thanh toán hóa đơn & Ăn uống",
        "api_standard": "Open API AIS v1.0",
        "color": "#A50064",
        "gradient": "linear-gradient(135deg, #A50064 0%, #C4167E 60%, #E8632A 100%)",
        "icon": "fa-mobile-screen-button",
        "auth_url_mock": "https://momo.vn/open-api/oauth"
    },
    {
        "id": "ZALOPAY",
        "name": "ZaloPay",
        "short_name": "ZaloPay",
        "type": "ewallet",
        "account_no": "0987654321",
        "account_type": "Ví điện tử ZaloPay",
        "default_balance": 1850000,
        "description": "Ví SĐT: 0987654321 · Chuyển tiền & Mua sắm",
        "api_standard": "Open API AIS v1.0",
        "color": "#0068FF",
        "gradient": "linear-gradient(135deg, #004ecc 0%, #0068FF 100%)",
        "icon": "fa-mobile-screen-button",
        "auth_url_mock": "https://zalopay.vn/oauth"
    },
    {
        "id": "SHOPEEPAY",
        "name": "ShopeePay",
        "short_name": "ShopeePay",
        "type": "ewallet",
        "account_no": "0934567890",
        "account_type": "Ví điện tử ShopeePay",
        "default_balance": 920000,
        "description": "Ví ShopeePay · Săn sale & Giao đồ ăn",
        "api_standard": "Open API AIS v1.0",
        "color": "#EE4D2D",
        "gradient": "linear-gradient(135deg, #C23518 0%, #EE4D2D 100%)",
        "icon": "fa-bag-shopping",
        "auth_url_mock": "https://shopeepay.vn/oauth"
    }
]

# Backward compatibility alias
AVAILABLE_BANKS = AVAILABLE_PROVIDERS


def _fernet():
    key = os.environ.get("FINLAB_CRYPTO_KEY")
    if not key:
        raise RuntimeError("FINLAB_CRYPTO_KEY must be configured to encrypt financial data.")
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise RuntimeError("FINLAB_CRYPTO_KEY is not a valid Fernet key.") from exc


def encrypt_access_token(token):
    if token in (None, ""):
        return None
    return _fernet().encrypt(str(token).encode("utf-8"))


def decrypt_access_token(encrypted_token):
    if encrypted_token in (None, b""):
        return None
    return _fernet().decrypt(bytes(encrypted_token)).decode("utf-8")


def encrypt_account_number(account_number):
    if account_number in (None, ""):
        return None
    return _fernet().encrypt(str(account_number).encode("utf-8"))


def decrypt_account_number(encrypted_account_number):
    if encrypted_account_number in (None, b""):
        return None
    return _fernet().decrypt(bytes(encrypted_account_number)).decode("utf-8")


def account_number_hmac(provider_code, account_number):
    if account_number in (None, ""):
        return None
    secret = os.environ.get("FINLAB_ACCOUNT_HMAC_KEY")
    if not secret:
        raise RuntimeError(
            "FINLAB_ACCOUNT_HMAC_KEY must be configured to detect duplicate bank accounts."
        )
    canonical = f"{str(provider_code).strip().upper()}:{str(account_number).strip()}"
    return hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()

def _is_consent_active(consent):
    """Kiểm tra consent còn hiệu lực (status == ACTIVE và chưa quá hạn expires_at)."""
    if not consent or consent.get("status") != "ACTIVE":
        return False
    exp = str(consent.get("expires_at") or consent.get("valid_until") or "").strip()
    if exp:
        try:
            exp_dt = datetime.fromisoformat(exp[:10]).date()
            if exp_dt < datetime.now().date():
                return False
        except Exception:
            pass
    return True


def get_available_banks(user_consents=None):
    """
    Trả về danh sách các ngân hàng & ví điện tử,
    tự động đối chiếu với danh sách ủy quyền (consents) của người dùng để trả về trạng thái CONNECTED / NOT_CONNECTED.
    """
    consents_map = {}
    if user_consents:
        for c in user_consents:
            bank_id = (c.get("bank_id") or "").upper()
            if not bank_id:
                continue
            # Ưu tiên giữ consent đang ACTIVE nếu cùng bank có cả REVOKED cũ
            if bank_id not in consents_map or _is_consent_active(c):
                consents_map[bank_id] = c

    result = []
    for p in AVAILABLE_PROVIDERS:
        item = dict(p)
        item["category"] = "bank" if p.get("type") == "bank" else "ewallet"
        c = consents_map.get(item["id"].upper())
        if c and _is_consent_active(c):
            item["status"] = "CONNECTED"
            item["connected"] = True
            item["consent_id"] = c.get("consent_id")
            item["granted_at"] = c.get("granted_at")
            item["expires_at"] = c.get("expires_at")
            item["scopes"] = c.get("scopes", {})
        elif c and c.get("status") == "REVOKED":
            item["status"] = "REVOKED"
            item["connected"] = False
            item["consent_id"] = c.get("consent_id")
            item["scopes"] = c.get("scopes", {})
        else:
            item["status"] = "NOT_CONNECTED"
            item["connected"] = False
        result.append(item)
    return result

def get_provider_by_id(provider_id):
    if not provider_id:
        return None
    pid = provider_id.upper().strip()
    for p in AVAILABLE_PROVIDERS:
        if p["id"].upper() == pid or p["short_name"].upper() == pid:
            return p
    return None

def fetch_open_banking_transactions(bank_filter=None, user_consents=None, user_id=None):
    """
    Giả lập gọi Open Banking RESTful API (GET /api/v1/accounts/transactions)
    Có kiểm tra ủy quyền dữ liệu (Consent Check) tuân thủ Nghị định 13/2023/NĐ-CP.
    Nếu quyền 'read_transactions' bị thu hồi (Revoked) hoặc ngân hàng chưa được cấp phép,
    giao dịch từ ngân hàng đó sẽ bị lọc bỏ.
    """
    if user_id is None:
        if not os.path.exists(DATA_FILE):
            return []
        with open(DATA_FILE, 'r', encoding='utf-8') as f:
            transactions = json.load(f)
    else:
        consent_by_id = {
            str(c.get("consent_id")): c
            for c in (user_consents or [])
            if c.get("consent_id")
        }
        with SessionLocal() as db:
            rows = (
                db.query(Transaction, Wallet, Category)
                .join(Wallet, Transaction.wallet_id == Wallet.id)
                .outerjoin(Category, Transaction.category_id == Category.id)
                .filter(Wallet.user_id == user_id)
                .order_by(Transaction.timestamp.desc())
                .all()
            )
            transactions = []
            for txn, wallet, cat in rows:
                consent = consent_by_id.get(str(wallet.consent_id)) if wallet.consent_id else None
                if txn.source == "OPEN_BANKING":
                    if user_consents is not None:
                        if not _is_consent_active(consent):
                            continue
                        scopes = consent.get("scopes", [])
                        has_tx_scope = (
                            "read_transactions" in scopes
                            if isinstance(scopes, list)
                            else bool(scopes.get("read_transactions", False))
                        )
                        if not has_tx_scope:
                            continue
                bank_name = (
                    (consent or {}).get("bank_name")
                    or (consent or {}).get("provider_name")
                    or wallet.wallet_name
                )
                bank_code = (
                    (consent or {}).get("bank_id")
                    or (consent or {}).get("provider_code")
                    or wallet.provider_code
                    or ""
                )
                transactions.append({
                    "id": txn.id,
                    "timestamp": txn.timestamp,
                    "bank": bank_name,
                    "bank_id": bank_code,
                    "wallet_id": wallet.id,
                    "account_number": wallet.account_no_masked or "",
                    "type": txn.type,
                    "amount": txn.amount,
                    "description": txn.description or "",
                    "reference_code": txn.reference_code,
                    "source": txn.source,
                    "category": cat.category_name if cat else None,
                    "category_id": txn.category_id,
                    "saved_bucket": cat.bucket if cat else None,
                })

    # Kiểm tra Consent nếu danh sách ủy quyền được truyền vào
    if user_id is None and user_consents is not None:
        allowed_bank_keywords = []
        for consent in user_consents:
            scopes = consent.get("scopes", {})
            if isinstance(scopes, list):
                has_tx_scope = "read_transactions" in scopes
            elif isinstance(scopes, dict):
                has_tx_scope = bool(scopes.get("read_transactions", True))
            else:
                has_tx_scope = True

            if consent.get("status") == "ACTIVE" and has_tx_scope:
                b_name = consent.get("bank_name", "").lower()
                b_id = consent.get("bank_id", "").lower()
                if b_name:
                    allowed_bank_keywords.append(b_name)
                if b_id:
                    allowed_bank_keywords.append(b_id)
                # Map short names
                p = get_provider_by_id(b_id)
                if p:
                    allowed_bank_keywords.append(p["name"].lower())
                    allowed_bank_keywords.append(p["short_name"].lower())

        # Nếu người dùng không có ngân hàng nào được cấp quyền xem giao dịch -> Trả về rỗng
        if not allowed_bank_keywords:
            return []

        # Lọc giao dịch chỉ thuộc các ngân hàng đã được ủy quyền
        transactions = [
            t for t in transactions 
            if any(kw in t.get("bank", "").lower() for kw in allowed_bank_keywords)
        ]
        
    if bank_filter and bank_filter != 'ALL':
        bf = bank_filter.lower()
        transactions = [
            t for t in transactions
            if bf in t.get('bank', '').lower() or bf == str(t.get('bank_id', '')).lower()
        ]
        
    return transactions

def simulate_bank_connection(bank_id, account_no=None, custom_balance=None, scopes=None, consent_confirmed=True):
    """
    Giả lập quy trình người dùng hoàn tất OAuth 2.0 & xác nhận Consent
    để liên kết tài khoản ngân hàng hoặc ví điện tử theo chuẩn Open Banking API.
    """
    provider = get_provider_by_id(bank_id)
    if not provider:
        return {"success": False, "message": f"Nhà cung cấp '{bank_id}' không hợp lệ hoặc chưa được hỗ trợ."}
        
    if not consent_confirmed:
        return {
            "success": False,
            "message": "Bạn cần đánh dấu đồng ý cam kết chia sẻ dữ liệu theo Nghị định 13/2023/NĐ-CP để tiếp tục."
        }

    now = datetime.now()
    expiry = now + timedelta(days=90)  # Chuẩn 90 ngày của Open Banking Consent (AIS)

    selected_account = account_no or provider["account_no"]
    balance = custom_balance if (custom_balance is not None and custom_balance >= 0) else provider["default_balance"]

    default_scopes = {
        "read_balance": True,
        "read_transactions": True,
        "analyze_ai": True,
        "initiate_payment": False
    }

    
   # Xử lý khi frontend gửi quyền dưới dạng danh sách
    if isinstance(scopes, list):
        default_scopes = {
            key: key in scopes
            for key in default_scopes
        }

    # Xử lý khi frontend gửi quyền dưới dạng dictionary
    elif isinstance(scopes, dict):
        default_scopes = {
            key: scopes.get(key, False) is True
            for key in default_scopes
        }

    # Chuyển thành danh sách quyền để tương thích SQLite
    granted_scopes = [
        key for key, enabled in default_scopes.items()
        if enabled
    ]

    nonce = secrets.token_hex(3)
    consent_id = f"CONSENT_{provider['id']}_{int(time.time())}_{nonce}"

    consent_obj = {
        "consent_id": consent_id,
        "bank_id": provider["id"],
        "provider_code": provider["id"],
        "bank_name": provider["name"],
        "provider_name": provider["name"],
        "account_no": selected_account,
        "account_no_masked": f"****{selected_account[-4:] if len(selected_account) >= 4 else selected_account}",
        "status": "ACTIVE",
        "granted_at": now.strftime("%Y-%m-%d"),
        "expires_at": expiry.strftime("%Y-%m-%d"),
        "scopes": granted_scopes,
        "compliance": "Nghị định 13/2023/NĐ-CP & Thông tư 64/2024/TT-NHNN",
        "standard": provider["api_standard"]
    }

    # Tạo đối tượng ví liên kết tương ứng (đủ bank_id & provider_code để không xóa ví khác)
    wallet_obj = {
        "id": f"W_OB_{provider['id']}_{int(time.time())}_{nonce}",
        "name": f"{provider['name']} · {selected_account[-4:] if len(selected_account) >= 4 else selected_account}",
        "type": "BANK" if provider["type"] == "bank" else "E_WALLET",
        "ui_type": provider["type"],
        "bank_id": provider["id"],
        "provider_code": provider["id"],
        "provider": provider["name"],
        "account_number": selected_account,
        "account_no": f"•••• {selected_account[-4:] if len(selected_account) >= 4 else selected_account}",
        "initialBalance": balance,
        "currentBalance": balance,
        "managementMode": "connect",
        "connectionStatus": "CONNECTED",
        "consentId": consent_id,
        "note": f"Liên kết Open Banking ({provider['api_standard']})",
        "color": provider.get("gradient", provider.get("color")),
        "createdAt": now.strftime("%Y-%m-%dT%H:%M:%S"),
        "updatedAt": now.strftime("%Y-%m-%dT%H:%M:%S"),
        "lastSyncedAt": now.strftime("%Y-%m-%d %H:%M")
    }

    return {
        "success": True,
        "message": f"Kết nối Open Banking API thành công với {provider['name']}!",
        "consent": consent_obj,
        "wallet": wallet_obj,
        "provider": provider
    }


# Auto Save
def calculate_auto_save(monthly_income, ratio=0.2):
    """Tính số tiền tiết kiệm theo tỷ lệ thu nhập tháng (mặc định 20%)."""
    if monthly_income is None or monthly_income <= 0:
        raise ValueError("Thu nhập không hợp lệ")
    r = float(ratio) if ratio is not None and float(ratio) > 0 else 0.2
    if r > 1:
        r = r / 100.0
    return int(round(monthly_income * r))

def calculate_round_up(amount, step=10000):
    """Tính số tiền tiết kiệm từ phần tiền làm tròn."""    
    if amount <= 0 or step <= 0:        
        raise ValueError("Số tiền hoặc mức làm tròn không hợp lệ")    
    
    return (-amount) % step

def has_pis_permission(consent):
    """Kiểm tra quyền khởi tạo thanh toán PIS."""

    if not consent:
        return False

    if consent.get("status") != "ACTIVE":
        return False

    scopes = consent.get("scopes", {})

    if isinstance(scopes, list):
        return "initiate_payment" in scopes

    if isinstance(scopes, dict):
        return scopes.get("initiate_payment") is True

    return False