import os
import sys
import time
import json
import re
import socket
import io
import uuid
import secrets
from datetime import datetime, timedelta
from threading import Lock
from sqlalchemy import text


if sys.stdout and hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')
if sys.stderr and hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8')

# Load .env TRƯỚC KHI import bất cứ thứ gì khác
try:
    from dotenv import load_dotenv
    _env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')
    load_dotenv(dotenv_path=_env_path, override=True)
    print(f"✓ Đã load .env từ: {_env_path}")
    print(f"✓ GEMINI_API_KEY được load: {bool(os.environ.get('GEMINI_API_KEY'))}")
except ImportError:
    pass

from flask import Flask, render_template, request, redirect, url_for, session, jsonify, send_file, abort, has_request_context
try:
    import qrcode
except ImportError:
    qrcode = None
from modules.auth import (
    authenticate_user, 
    register_user, 
    user_exists_by_phone,
    get_user_by_id, 
    get_all_users, 
    update_user_field,
    update_user,
    reset_user_password, 
    set_user_role, 
    toggle_user_status,
    sanitize_user,
    admin_required
)
from modules.audit_logger import log_action, get_audit_logs, load_audit_logs
from modules.open_banking import (
    get_available_banks, 
    fetch_open_banking_transactions, 
    simulate_bank_connection,
    get_provider_by_id,
    calculate_auto_save,
    calculate_round_up,
    has_pis_permission
)
from modules.ai_categorizer import (
    process_all_transactions, 
    load_categories, 
    save_categories,
    categorize_transaction,
    remove_accents
)
from modules.health_scoring import compute_financial_health, suggest_ratio_by_income
from modules.credit_scoring import (
    compute_credit_profile,
    simulate_loan,
    monthly_debt_obligation,
)
from modules.chatbot_ai import generate_chatbot_response
from modules.otp_service import (
    generate_otp,
    send_otp_email, 
    verify_otp,
    OTP_EXPIRE_SECONDS
)
from modules.database import (
    Category,
    SavingsGoal,
    SessionLocal,
    SystemSetting,
    Transaction,
    User,
    Wallet,
    session_scope,
    BankConsent,
    AuditLog,
    CreditAccount,
)

app = Flask(__name__)
app.secret_key = os.environ.get('FLASK_SECRET_KEY', 'finlab_canva_redesign_secret_2026')

def load_system_settings():
    settings = {}
    with SessionLocal() as db:
        for item in db.query(SystemSetting).all():
            if item.data_type == "BOOL":
                settings[item.key] = item.value.lower() == "true"
            elif item.data_type == "INT":
                settings[item.key] = int(item.value)
            elif item.data_type == "JSON":
                settings[item.key] = json.loads(item.value)
            else:
                settings[item.key] = item.value
    return settings or {
        "app_name": "FinLab PFM & Open Banking",
        "app_version": "v2.5 Enterprise",
        "currency": "VNĐ",
        "date_format": "DD/MM/YYYY",
        "session_timeout_minutes": 60,
        "min_password_length": 6,
        "open_banking_sandbox": True,
        "compliance_standard": "Nghị định 13/2023/NĐ-CP & Thông tư 64/2024/TT-NHNN"
    }

def save_system_settings(settings):
    descriptions = {
        "app_name": "Tên ứng dụng",
        "app_version": "Phiên bản ứng dụng",
        "currency": "Đơn vị tiền tệ hiển thị",
        "date_format": "Định dạng ngày",
        "session_timeout_minutes": "Thời hạn phiên đăng nhập",
        "min_password_length": "Độ dài mật khẩu tối thiểu",
        "open_banking_sandbox": "Chế độ Open Banking sandbox",
        "compliance_standard": "Chuẩn tuân thủ",
    }
    with SessionLocal() as db:
        try:
            for key, value in settings.items():
                if isinstance(value, bool):
                    data_type, stored = "BOOL", "true" if value else "false"
                elif isinstance(value, int):
                    data_type, stored = "INT", str(value)
                elif isinstance(value, (dict, list)):
                    data_type, stored = "JSON", json.dumps(value, ensure_ascii=False)
                else:
                    data_type, stored = "STRING", str(value)
                item = db.get(SystemSetting, key)
                if item is None:
                    item = SystemSetting(key=key, value=stored, updated_at=datetime.now().isoformat())
                    db.add(item)
                item.value = stored
                item.data_type = data_type
                item.description = descriptions.get(key)
                item.updated_at = datetime.now().isoformat(timespec="seconds")
                item.updated_by = (session.get("user") or {}).get("username") if has_request_context() else "system"
            db.commit()
        except Exception:
            db.rollback()
            raise

REG_OTP_STORE = {}
REG_OTP_LOCK = Lock()
REG_OTP_MAX_ATTEMPTS = 5


def _compact_session_user(sanitized):
    """Giữ session cookie gọn (< 4KB) bằng cách không nhồi mảng giao dịch lớn vào cookie."""
    if not isinstance(sanitized, dict):
        return sanitized
    compact = dict(sanitized)
    compact.pop('custom_transactions', None)
    return compact


def get_current_user():
    if 'user' not in session:
        return None
    user_id = (session.get('user') or {}).get('id')
    if not user_id:
        session.clear()
        return None
    db_user = get_user_by_id(user_id)
    if not db_user or str(db_user.get('status', '')).lower() == 'locked':
        session.clear()
        return None
    sanitized = sanitize_user(db_user)
    session['user'] = _compact_session_user(sanitized)
    return sanitized


# ==========================================================================
# Helpers & Auth Functions
# ==========================================================================
def login_required(f):
    from functools import wraps
    @wraps(f)
    def decorated(*args, **kwargs):
        is_api = request.path.startswith('/api/')
        if 'user' not in session:
            if is_api:
                return jsonify({"success": False, "ok": False, "message": "Vui lòng đăng nhập!", "error": "Vui lòng đăng nhập!"}), 401
            return redirect(url_for('login'))
        user = get_current_user()
        if not user:
            if is_api:
                return jsonify({"success": False, "ok": False, "message": "Phiên đăng nhập không hợp lệ hoặc tài khoản đã bị khóa!", "error": "Phiên đăng nhập không hợp lệ hoặc tài khoản đã bị khóa!"}), 401
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated


def get_financial_data():
    user = get_current_user() or session.get('user', {})
    monthly_income = user.get('monthly_income', 18000000)
    user_consents = user.get('consents', [])
    raw_txns = fetch_open_banking_transactions(user_consents=user_consents, user_id=user.get('id'))
    custom_txns = [] if user.get('id') else (user.get('custom_transactions') or session.get('custom_transactions', []))
    all_txns = list(custom_txns) + list(raw_txns)
    enriched_txns = process_all_transactions(all_txns)
    enriched_txns_sorted = sorted(enriched_txns, key=lambda x: x.get('timestamp', ''), reverse=True)
    health_data = compute_financial_health(
        enriched_txns,
        total_income=monthly_income,
        target_ratio=user.get('budget_ratio'),
        category_budgets=user.get('category_budgets') or user.get('category_limits'),
        round_up_config=user.get('round_up'),
        savings_goals=user.get('savings_goals')
    )
    health_data['consents'] = user_consents
    return enriched_txns_sorted, health_data


def _parse_vnd_amount(raw_val, default=None):
    """Chuẩn hóa số tiền VNĐ (giữ đúng dấu âm và xử lý chính xác float như 50000.0 -> 50000)."""
    import math
    if raw_val is None or isinstance(raw_val, bool):
        return default
    if isinstance(raw_val, (int, float)):
        if math.isnan(raw_val) or math.isinf(raw_val):
            return default
        return int(round(raw_val))
    s = str(raw_val).strip().lower().replace('vnđ', '').replace('vnd', '').replace('đ', '').strip()
    if not s:
        return default
    neg = s.startswith('-')
    if neg:
        s = s[1:].strip()
    # Số thập phân chuẩn (vd 50000.0, 50000.50) — không coi dấu chấm ngàn .000 là thập phân
    if re.fullmatch(r'\d+(\.\d{1,2})?', s):
        val = int(round(float(s)))
        return -val if neg else val
    # Số có dấu phân cách ngàn Việt Nam (vd 18.000.000 hoặc 18,000,000)
    digits = re.sub(r'[^\d]', '', s)
    if not digits:
        return default
    val = int(digits)
    return -val if neg else val

def get_bucket_labels(user):
    """Tạo nhãn 3 rổ ngân sách theo tỷ lệ người dùng đã tự chia hoặc gợi ý theo thu nhập."""
    user = user or {}
    monthly_income = user.get('monthly_income', 18000000)
    ratio = user.get('budget_ratio') or suggest_ratio_by_income(monthly_income)
    needs_pct = ratio.get('needs', 50)
    wants_pct = ratio.get('wants', 30)
    savings_pct = ratio.get('savings', 20)
    return {
        "NEEDS": f"{needs_pct}% Nhu cầu thiết yếu (Needs)",
        "WANTS": f"{wants_pct}% Nhu cầu linh hoạt (Wants)",
        "SAVINGS": f"{savings_pct}% Tích lũy & Đầu tư (Savings)",
        "INCOME": "Dòng thu nhập (Inflow)",
    }

# ==========================================================================
# 1. Landing / Onboarding
# ==========================================================================
@app.route('/')
def landing():
    # User requirement: truy cập link là vào thẳng trang login
    return redirect(url_for('login'))

@app.route('/landing')
def landing_page():
    return render_template('landing.html')

# ==========================================================================
# 2. Register Flow
# ==========================================================================
@app.route('/register', methods=['GET', 'POST'])
def register():
    if 'user' in session and get_current_user():
        return redirect(url_for('dashboard'))
    error = None
    email = ''
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        if not email or '@' not in email or '.' not in email.split('@')[-1]:
            error = 'Vui lòng nhập địa chỉ email hợp lệ!'
        else:
            # Kiểm tra email đã tồn tại trước khi gửi OTP
            with SessionLocal() as db:
                exists = db.query(User.id).filter(User.email.ilike(email)).first()
            if exists:
                error = 'Email này đã được đăng ký! Vui lòng đăng nhập hoặc dùng email khác.'
            else:
                otp = generate_otp()
                result = send_otp_email(email, otp)
                if result['success'] or not os.environ.get('MAIL_SENDER'):
                    token = secrets.token_hex(16)
                    with REG_OTP_LOCK:
                        # Dọn bớt phiên OTP quá hạn
                        now_ts = time.time()
                        for k in list(REG_OTP_STORE.keys()):
                            if now_ts - REG_OTP_STORE[k]['created_at'] > OTP_EXPIRE_SECONDS * 2:
                                REG_OTP_STORE.pop(k, None)
                        REG_OTP_STORE[token] = {
                            'email': email,
                            'otp': otp,
                            'created_at': now_ts,
                            'attempts': 0,
                        }
                    session['reg_email_contact'] = email
                    session['reg_otp_token'] = token
                    session.pop('reg_otp_verified', None)
                    if not result['success'] and not os.environ.get('MAIL_SENDER'):
                        session['dev_otp_hint'] = otp
                    return redirect(url_for('register_otp'))
                error = f'Không thể gửi email: {result["error"]}'
    return render_template('register.html', error=error, email=email)


@app.route('/register/otp', methods=['GET', 'POST'])
def register_otp():
    if 'reg_email_contact' not in session or 'reg_otp_token' not in session:
        return redirect(url_for('register'))
    error = None
    token = session.get('reg_otp_token')
    if request.method == 'POST':
        action = request.form.get('action', 'verify')
        if action == 'resend':
            otp = generate_otp()
            email = session['reg_email_contact']
            result = send_otp_email(email, otp)
            if result['success'] or not os.environ.get('MAIL_SENDER'):
                with REG_OTP_LOCK:
                    REG_OTP_STORE[token] = {
                        'email': email,
                        'otp': otp,
                        'created_at': time.time(),
                        'attempts': 0,
                    }
                session.pop('dev_otp_hint', None)
                if result['success']:
                    session['resend_success'] = True
                else:
                    session['dev_otp_hint'] = otp
                return redirect(url_for('register_otp'))
            else:
                error = f'Không thể gửi lại OTP: {result.get("error", "Lỗi máy chủ mail")}'
        else:
            otp_input = request.form.get('otp', '').strip()
            with REG_OTP_LOCK:
                record = REG_OTP_STORE.get(token)
            if not record:
                error = 'Phiên OTP đã hết hạn. Vui lòng gửi lại mã mới!'
            elif record['attempts'] >= REG_OTP_MAX_ATTEMPTS:
                error = 'Bạn đã nhập sai OTP quá 5 lần. Vui lòng nhấn Gửi lại mã mới!'
            else:
                result = verify_otp(record['otp'], record['created_at'], otp_input)
                if result['valid']:
                    with REG_OTP_LOCK:
                        REG_OTP_STORE.pop(token, None)
                    session['reg_otp_verified'] = True
                    session.pop('dev_otp_hint', None)
                    session.pop('resend_success', None)
                    return redirect(url_for('register_create'))
                else:
                    with REG_OTP_LOCK:
                        if token in REG_OTP_STORE:
                            REG_OTP_STORE[token]['attempts'] += 1
                    error = result['reason']

    email = session.get('reg_email_contact', '')
    dev_hint = session.pop('dev_otp_hint', None)
    resend_ok = session.pop('resend_success', False)
    mail_configured = bool(os.environ.get('MAIL_SENDER'))
    return render_template(
        'register_otp.html',
        contact=email,
        contact_type='email',
        error=error,
        dev_hint=dev_hint,
        resend_ok=resend_ok,
        mail_configured=mail_configured,
    )


@app.route('/register/create', methods=['GET', 'POST'])
def register_create():
    if not session.get('reg_otp_verified'):
        return redirect(url_for('register'))
    error = None
    verified_email = (session.get('reg_email_contact') or '').strip().lower()
    form_data = {'email': verified_email, 'phone': session.get('reg_phone', '')}
    min_pwd_len = max(4, int(load_system_settings().get('min_password_length', 6) or 6))
    if request.method == 'POST':
        full_name = request.form.get('full_name', '').strip()
        email = verified_email or request.form.get('email', '').strip().lower()
        phone = (request.form.get('phone') or request.form.get('phone_display') or '').strip()
        password = request.form.get('password', '').strip()
        confirm = request.form.get('confirm_password', '').strip()
        form_data = {'full_name': full_name, 'email': email, 'phone': phone}
        if not full_name:
            error = 'Vui lòng nhập họ và tên!'
        elif not email or '@' not in email:
            error = 'Email không hợp lệ!'
        elif verified_email and email.lower() != verified_email:
            error = 'Email đăng ký phải khớp với email đã xác thực OTP!'
        elif phone and user_exists_by_phone(phone):
            error = 'Số điện thoại này đã được đăng ký!'
        elif len(password) < min_pwd_len:
            error = f'Mật khẩu phải có ít nhất {min_pwd_len} ký tự!'
        elif password != confirm:
            error = 'Mật khẩu xác nhận không khớp!'
        else:
            session['reg_full_name'] = full_name
            session['reg_email'] = email
            session['reg_phone'] = phone
            session['reg_password'] = password
            return redirect(url_for('register_goals'))
    return render_template('register_create.html', error=error, form_data=form_data, email=verified_email, phone=form_data.get('phone', ''), min_pwd_len=min_pwd_len)


@app.route('/register/goals', methods=['GET', 'POST'])
def register_goals():
    if not session.get('reg_otp_verified'):
        return redirect(url_for('register'))
    if not session.get('reg_full_name') or not session.get('reg_email') or not session.get('reg_password'):
        return redirect(url_for('register_create'))
    if request.method == 'POST':
        goals = request.form.getlist('goals')
        phone = session.get('reg_phone', '')
        full_name = session.get('reg_full_name', '')
        email = session.get('reg_email', '')
        password = session.get('reg_password', '')

        raw_income = request.form.get('monthly_income', '').strip()
        parsed_income = _parse_vnd_amount(raw_income) if raw_income else None
        if raw_income and (parsed_income is None or parsed_income <= 0):
            return render_template('register_goals.html', error='Thu nhập hàng tháng phải lớn hơn 0đ!')
        monthly_income = parsed_income if parsed_income else 18000000

        custom_ratio = None
        raw_needs = request.form.get('ratio_needs', '').strip()
        raw_wants = request.form.get('ratio_wants', '').strip()
        raw_savings = request.form.get('ratio_savings', '').strip()
        if raw_needs != '' or raw_wants != '' or raw_savings != '':
            try:
                r_needs = int(float(raw_needs or 0))
                r_wants = int(float(raw_wants or 0))
                r_savings = int(float(raw_savings or 0))
            except (ValueError, TypeError):
                return render_template('register_goals.html', error='Tỷ lệ phân bổ ngân sách không hợp lệ!')
            if r_needs < 0 or r_wants < 0 or r_savings < 0 or (r_needs + r_wants + r_savings) != 100:
                return render_template('register_goals.html', error='Tổng tỷ lệ Thiết yếu + Mong muốn + Tiết kiệm phải đúng bằng 100%!')
            custom_ratio = {"needs": r_needs, "wants": r_wants, "savings": r_savings}

        result = register_user(
            phone,
            full_name,
            email,
            password,
            goals,
            monthly_income=monthly_income,
            budget_ratio=custom_ratio,
        )
        if result['success']:
            for key in ['reg_phone', 'reg_otp_verified', 'reg_full_name', 'reg_email', 'reg_password', 'reg_email_contact', 'reg_otp_token']:
                session.pop(key, None)
            session['register_success'] = True
            return redirect(url_for('login'))
        else:
            return render_template('register_goals.html', error=result['message'])
    return render_template('register_goals.html', error=None)

# ==========================================================================
# 3. Login / Logout
# ==========================================================================
@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.args.get('continue') and 'user' in session:
        cur_u = get_current_user()
        if cur_u:
            if cur_u.get('role') == 'admin':
                return redirect(url_for('admin_overview'))
            return redirect(url_for('dashboard'))

    error = None
    username = ''
    register_success = session.pop('register_success', False)
    current_session_user = get_current_user() if 'user' in session else None

    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '').strip()
        auth_result = authenticate_user(username, password, log_event=False)
        if auth_result.get('success'):
            user_data = auth_result['user']
            # Xóa sạch session cũ tránh rò rỉ dữ liệu giữa 2 tài khoản trên cùng trình duyệt
            session.clear()
            timeout_mins = max(5, int(load_system_settings().get('session_timeout_minutes', 60) or 60))
            app.permanent_session_lifetime = timedelta(minutes=timeout_mins)
            session.permanent = True
            session['user'] = _compact_session_user(user_data)

            action_label = "Đăng nhập Admin" if user_data.get('role') == 'admin' else "Đăng nhập User"
            log_action(
                actor=user_data['username'],
                action=action_label,
                target="Hệ thống FinLab",
                result="Success",
                details=f"Người dùng đăng nhập thành công vào vai trò {user_data.get('role', 'user').upper()}",
                ip=request.remote_addr or "127.0.0.1"
            )

            if user_data.get('role') == 'admin':
                return redirect(url_for('admin_overview'))
            return redirect(url_for('dashboard'))
        else:
            error = auth_result.get('message', 'Thông tin đăng nhập không chính xác!')
            log_action(
                actor=username or "anonymous",
                action="Đăng nhập thất bại",
                target="Hệ thống FinLab",
                result="Failed",
                details=error,
                ip=request.remote_addr or "127.0.0.1"
            )

    return render_template(
        'login.html',
        error=error,
        username=username,
        register_success=register_success,
        current_session_user=current_session_user,
    )

@app.route('/logout')
def logout():
    user = session.get('user', {})
    if user:
        log_action(
            actor=user.get('username', 'user'),
            action="Đăng xuất",
            target="Hệ thống FinLab",
            result="Success",
            details="Người dùng đăng xuất khỏi phiên làm việc",
            ip=request.remote_addr or "127.0.0.1"
        )
    session.clear()
    return redirect(url_for('landing'))

def _get_latest_ocr_receipt_context(user, enriched_txns):
    """
    Lấy thông tin hóa đơn AI OCR gần nhất (ưu tiên từ session vừa quét/lưu,
    fallback sang giao dịch nguồn OCR mới nhất trong SQLite) để cấp cho Chatbot & Dashboard.
    """
    cached = session.get('last_ocr_receipt')
    if isinstance(cached, dict) and (cached.get('total_amount', 0) > 0 or cached.get('items')):
        return cached

    ocr_txns = []
    for t in (enriched_txns or []):
        src = str(t.get('source') or '').upper()
        desc = str(t.get('description') or '')
        ref = str(t.get('reference_code') or '')
        if src == 'OCR' or desc.startswith('[OCR-') or ref.startswith('OCR.'):
            ocr_txns.append(t)

    if not ocr_txns:
        return None

    latest = ocr_txns[0]
    latest_ref = str(latest.get('reference_code') or '')
    latest_group_ref = re.sub(r'\.\d+$', '', latest_ref) if latest_ref.startswith('OCR.') else latest_ref
    grouped = [
        t for t in ocr_txns
        if latest_group_ref and (
            re.sub(r'\.\d+$', '', str(t.get('reference_code') or '')) == latest_group_ref
        )
    ] or [latest]

    merchant = 'Cửa hàng'
    items = []
    total_amount = 0
    for t in grouped:
        desc = str(t.get('description') or '')
        m = re.match(r'^\[OCR-(.+?)\]\s*(.*)$', desc)
        if m:
            merchant = m.group(1).strip() or merchant
            item_name = m.group(2).strip() or desc
        else:
            item_name = desc or 'Món hàng OCR'
        amt = float(t.get('amount') or 0)
        total_amount += amt
        items.append({
            'name': item_name,
            'amount': amt,
            'category': t.get('ai_category') or t.get('category') or 'Khác',
        })

    return {
        'merchant': merchant,
        'timestamp': str(latest.get('timestamp') or '')[:16],
        'wallet': latest.get('bank') or 'Tiền mặt',
        'total_amount': total_amount,
        'items': items,
        'status': 'saved',
        'reference_code': latest_ref,
    }


SEED_DEMO_CREDIT_CARD = True

def _load_credit_accounts(user):
    """Đọc thẻ/khoản vay của user từ bảng credit_accounts -> list dict."""
    user_id = (user or {}).get('id')
    if not user_id:
        return []
    with session_scope() as db:
        rows = db.query(CreditAccount).filter(
            CreditAccount.user_id == user_id,
            CreditAccount.status == "ACTIVE",
        ).order_by(CreditAccount.id).all()

        # Tạo thẻ mẫu 1 lần duy nhất cho tài khoản demo (không tạo lại nếu user đã đóng thẻ)
        total_cards_ever = db.query(CreditAccount).filter_by(user_id=user_id).count()
        if (total_cards_ever == 0 and SEED_DEMO_CREDIT_CARD
                and (user or {}).get('username') == 'nguyen_van_a'):
            db.add(CreditAccount(
                id=f"CRD_{uuid.uuid4().hex[:16]}",
                user_id=user_id,
                account_name="Techcombank Visa Signature",
                account_type="CREDIT_CARD",
                credit_limit=30000000,
                current_debt=6500000,
                apr_percent=30.0,
                statement_day=15,
                due_day=5,
                status="ACTIVE",
            ))
            db.flush()
            rows = db.query(CreditAccount).filter(
                CreditAccount.user_id == user_id,
                CreditAccount.status == "ACTIVE",
            ).order_by(CreditAccount.id).all()

        return [{
            "id": r.id,
            "account_name": r.account_name,
            "account_type": r.account_type,
            "credit_limit": r.credit_limit,
            "current_debt": r.current_debt,
            "apr_percent": r.apr_percent,
            "statement_day": r.statement_day,
            "due_day": r.due_day,
            "status": r.status,
        } for r in rows]


def _get_credit_profile_context(user, enriched_txns, health_data):
    """Hồ sơ tín dụng cho dashboard + chatbot. Trả None nếu lỗi để không làm sập app."""
    try:
        accounts = _load_credit_accounts(user)
        return compute_credit_profile(
            user=user,
            transactions=enriched_txns,
            health_data=health_data,
            credit_accounts=accounts,
        )
    except Exception:
        return None


# ==========================================================================
# 4. Dashboard
# ==========================================================================
@app.route('/dashboard')
@login_required
def dashboard():
    user = get_current_user() or session['user']
    enriched_txns, health_data = get_financial_data()
    banks = get_available_banks(user_consents=user.get('consents', []))
    balance = health_data.get('income', 0) - health_data.get('total_expense', 0)
    latest_ym = health_data.get('latest_month')
    if latest_ym and len(latest_ym) >= 7:
        current_month_str = f"tháng {latest_ym[5:7]}/{latest_ym[:4]}"
    else:
        current_month_str = f"tháng {datetime.now().strftime('%m/%Y')}"

    latest_ocr = _get_latest_ocr_receipt_context(user, enriched_txns)
    ocr_txn_count = sum(
        1 for t in enriched_txns
        if str(t.get('source') or '').upper() == 'OCR'
        or str(t.get('description') or '').startswith('[OCR-')
        or str(t.get('reference_code') or '').startswith('OCR.')
    )
    credit_profile = _get_credit_profile_context(user, enriched_txns, health_data)

    return render_template('dashboard.html',
        user=user,
        transactions=enriched_txns[:5],
        health=health_data,
        banks=banks,
        balance=balance,
        current_month_str=current_month_str,
        latest_ocr=latest_ocr,
        ocr_txn_count=ocr_txn_count,
        credit_profile=credit_profile
    )

# ==========================================================================
# 3. ADMIN PORTAL (SIDEBAR LAYOUT & 5 TRANG QUẢN TRỊ CHUẨN FINTECH)
# ==========================================================================

# TRANG 1 — ADMIN OVERVIEW (DASHBOARD)
@app.route('/admin')
@app.route('/admin/overview')
@admin_required
def admin_overview():
    user = get_current_user()
    all_users = get_all_users()
    total_users_count = len(all_users)
    active_users_count = len([u for u in all_users if u.get('status') == 'active'])
    locked_users_count = len([u for u in all_users if u.get('status') == 'locked'])
    
    # Thống kê phân bổ ngân hàng
    bank_counts = {}
    for u in all_users:
        for b in u.get('connected_banks', []):
            bank_counts[b] = bank_counts.get(b, 0) + 1
            
    categories = load_categories()
    total_categories_count = len([c for c in categories if not c.get('is_hidden', False)])
    
    all_logs = load_audit_logs()
    total_events_count = len(all_logs)
    recent_logs = get_audit_logs(limit=5)
    
    # Thống kê thực từ SQLite (không hardcode)
    db_path = os.path.join(app.root_path, "data", "finlab.db")
    db_size_kb = round(os.path.getsize(db_path) / 1024.0, 1) if os.path.exists(db_path) else 0.0
    db_size_label = f"{db_size_kb / 1024.0:.2f} MB" if db_size_kb >= 1024 else f"{db_size_kb:.1f} KB"
    
    with session_scope() as db:
        total_transactions_count = db.query(Transaction).count()
        total_wallets_count = db.query(Wallet).filter(Wallet.connection_status != "ARCHIVED").count()
        total_consents_active = db.query(BankConsent).filter(BankConsent.status == "ACTIVE").count()

    # Đếm phân loại sự kiện thực tế cho biểu đồ tổng quan
    login_events = sum(1 for l in all_logs if "đăng nhập" in str(l.get('action', '')).lower())
    banking_events = sum(1 for l in all_logs if any(k in str(l.get('action', '')).lower() for k in ("open banking", "đồng bộ", "ví", "consent", "ủy quyền", "quyền")))
    admin_events = sum(1 for l in all_logs if any(k in str(l.get('action', '')).lower() for k in ("danh mục", "khóa", "mở khóa", "phân quyền", "mật khẩu", "cài đặt")))
    other_events = max(0, total_events_count - login_events - banking_events - admin_events)
    event_breakdown = {
        "labels": ["Đăng nhập", "Open Banking & Ví", "Quản trị & Cấu hình", "Giao dịch & Khác"],
        "counts": [login_events, banking_events, admin_events, other_events],
    }

    return render_template(
        'admin/overview.html',
        active_page='overview',
        admin_user=user,
        total_users=total_users_count,
        active_users=active_users_count,
        locked_users=locked_users_count,
        total_categories=total_categories_count,
        total_events=total_events_count,
        bank_counts=bank_counts,
        recent_logs=recent_logs,
        db_size_label=db_size_label,
        total_transactions=total_transactions_count,
        total_wallets=total_wallets_count,
        total_consents_active=total_consents_active,
        event_breakdown=event_breakdown,
    )

# TRANG 2 — USER MANAGEMENT
@app.route('/admin/users')
@admin_required
def admin_users():
    user = get_current_user()
    all_users = get_all_users()
    return render_template(
        'admin/users.html',
        active_page='users',
        admin_user=user,
        users=all_users
    )

# TRANG 3 — CATEGORY MANAGEMENT
@app.route('/admin/categories')
@admin_required
def admin_categories():
    user = get_current_user()
    categories = load_categories()
    return render_template(
        'admin/categories.html',
        active_page='categories',
        admin_user=user,
        categories=categories
    )

# TRANG 4 — AUDIT LOGS
@app.route('/admin/audit-logs')
@admin_required
def admin_audit_logs():
    user = get_current_user()
    action_filter = request.args.get('action', 'ALL')
    logs = get_audit_logs(limit=200, action_filter=action_filter)
    return render_template(
        'admin/audit_logs.html',
        active_page='audit_logs',
        admin_user=user,
        logs=logs
    )

# TRANG 5 — SYSTEM SETTINGS
@app.route('/admin/settings')
@admin_required
def admin_settings():
    user = get_current_user()
    settings = load_system_settings()
    return render_template(
        'admin/settings.html',
        active_page='settings',
        admin_user=user,
        settings=settings
    )

# ==========================================================================
# 4. ADMIN REST APIS
# ==========================================================================

@app.route('/admin/api/users/<user_id>/toggle-status', methods=['POST'])
@admin_required
def admin_api_toggle_status(user_id):
    admin = get_current_user()
    new_status, message = toggle_user_status(user_id, admin_user=admin)
    if new_status:
        return jsonify({"success": True, "new_status": new_status, "message": message})
    return jsonify({"success": False, "message": message}), 400

@app.route('/admin/api/users/<user_id>/role', methods=['POST'])
@admin_required
def admin_api_change_role(user_id):
    admin = get_current_user()
    data = request.get_json(silent=True) or {}
    new_role = data.get('role', 'user')
    
    success, message = set_user_role(user_id, new_role, admin_user=admin)
    if success:
        return jsonify({"success": True, "message": message})
    return jsonify({"success": False, "message": message}), 400

@app.route('/admin/api/users/<user_id>/reset-password', methods=['POST'])
@admin_required
def admin_api_reset_password(user_id):
    admin = get_current_user()
    data = request.get_json(silent=True) or {}
    new_pwd = str(data.get('password') or '').strip()
    min_len = max(4, int(load_system_settings().get('min_password_length', 6) or 6))
    if not new_pwd:
        new_pwd = 'password123'
    if len(new_pwd) < min_len:
        return jsonify({"success": False, "message": f"Mật khẩu đặt lại phải có ít nhất {min_len} ký tự!"}), 400
    
    success, message = reset_user_password(user_id, new_pwd, admin_user=admin)
    if success:
        return jsonify({"success": True, "message": message})
    return jsonify({"success": False, "message": message}), 400

@app.route('/admin/api/categories', methods=['POST'])
@admin_required
def admin_api_add_category():
    admin = get_current_user()
    data = request.get_json(silent=True) or {}
    name = str(data.get('name') or '').strip()
    cat_type = str(data.get('type') or 'EXPENSE').strip().upper()
    bucket = str(data.get('bucket') or ('INCOME' if cat_type == 'INCOME' else 'WANTS')).strip().upper()
    icon = str(data.get('icon') or 'fa-tag').strip()
    color = str(data.get('color') or '#6366f1').strip()
    keywords = data.get('keywords', [])
    
    if not name:
        return jsonify({"success": False, "message": "Vui lòng nhập tên danh mục!"}), 400
    if cat_type not in ('EXPENSE', 'INCOME'):
        return jsonify({"success": False, "message": "Loại danh mục chỉ hỗ trợ EXPENSE hoặc INCOME!"}), 400
    if cat_type == 'INCOME':
        bucket = 'INCOME'
    elif bucket not in ('NEEDS', 'WANTS', 'SAVINGS'):
        return jsonify({"success": False, "message": "Danh mục chi tiêu phải thuộc rổ NEEDS, WANTS hoặc SAVINGS!"}), 400
    if not re.fullmatch(r'#[0-9a-fA-F]{3,8}', color):
        color = '#6366f1'
    if not re.fullmatch(r'fa-[a-z0-9-]+', icon):
        icon = 'fa-tag'
        
    categories = load_categories()
    if any(c.get('name', '').strip().lower() == name.lower() and str(c.get('type', '')).upper() == cat_type for c in categories):
        return jsonify({"success": False, "message": f"Danh mục '{name}' ({cat_type}) đã tồn tại!"}), 400

    new_id = f"cat_custom_{uuid.uuid4().hex[:10]}"
    
    new_cat = {
        "id": new_id,
        "name": name,
        "type": cat_type,
        "bucket": bucket,
        "icon": icon,
        "color": color,
        "is_default": False,
        "is_hidden": False,
        "keywords": [str(k).strip() for k in (keywords if isinstance(keywords, list) else [keywords]) if str(k).strip()]
    }
    
    categories.append(new_cat)
    try:
        save_categories(categories)
    except Exception as e:
        return jsonify({"success": False, "message": f"Không thể lưu danh mục: {str(e)}"}), 400
    
    log_action(
        actor=admin.get('username', 'admin'),
        action="Thêm danh mục",
        target=f"{name} ({new_id})",
        result="Success",
        details=f"Tạo mới danh mục {cat_type} - Rổ {bucket}"
    )
    
    return jsonify({"success": True, "message": f"Đã thêm danh mục '{name}' thành công!", "category": new_cat})

@app.route('/admin/api/categories/<cat_id>', methods=['POST', 'PUT'])
@admin_required
def admin_api_update_category(cat_id):
    admin = get_current_user()
    data = request.get_json(silent=True) or {}
    name = str(data.get('name') or '').strip()
    cat_type = str(data.get('type') or 'EXPENSE').strip().upper()
    bucket = str(data.get('bucket') or 'WANTS').strip().upper()
    icon = str(data.get('icon') or 'fa-tag').strip()
    color = str(data.get('color') or '#6366f1').strip()
    keywords = data.get('keywords', [])

    if cat_type not in ('EXPENSE', 'INCOME'):
        return jsonify({"success": False, "message": "Loại danh mục không hợp lệ!"}), 400
    if cat_type == 'INCOME':
        bucket = 'INCOME'
    elif bucket not in ('NEEDS', 'WANTS', 'SAVINGS'):
        return jsonify({"success": False, "message": "Danh mục chi tiêu phải thuộc rổ NEEDS, WANTS hoặc SAVINGS!"}), 400
    if not re.fullmatch(r'#[0-9a-fA-F]{3,8}', color):
        color = '#6366f1'
    if not re.fullmatch(r'fa-[a-z0-9-]+', icon):
        icon = 'fa-tag'
    
    categories = load_categories()
    found = False
    final_name = name
    
    for i, c in enumerate(categories):
        if c.get('id') == cat_id:
            final_name = name or categories[i]['name']
            # Kiểm tra trùng tên + loại với danh mục khác
            if any(
                other.get('id') != cat_id
                and other.get('name', '').strip().lower() == final_name.lower()
                and str(other.get('type', '')).upper() == cat_type
                for other in categories
            ):
                return jsonify({"success": False, "message": f"Danh mục '{final_name}' ({cat_type}) đã tồn tại!"}), 400
            categories[i]['name'] = final_name
            categories[i]['type'] = cat_type
            categories[i]['bucket'] = bucket
            categories[i]['icon'] = icon
            categories[i]['color'] = color
            categories[i]['keywords'] = [str(k).strip() for k in (keywords if isinstance(keywords, list) else [keywords]) if str(k).strip()]
            found = True
            break
            
    if not found:
        return jsonify({"success": False, "message": "Không tìm thấy danh mục!"}), 404
        
    try:
        save_categories(categories)
    except Exception as e:
        return jsonify({"success": False, "message": f"Không thể cập nhật danh mục: {str(e)}"}), 400
    log_action(
        actor=admin.get('username', 'admin'),
        action="Chỉnh sửa danh mục",
        target=f"{final_name} ({cat_id})",
        result="Success",
        details="Cập nhật thông tin và từ khóa ánh xạ NLP"
    )
    
    return jsonify({"success": True, "message": f"Đã cập nhật danh mục '{final_name}' thành công!"})

@app.route('/admin/api/categories/<cat_id>/toggle-hidden', methods=['POST'])
@admin_required
def admin_api_toggle_hide_category(cat_id):
    admin = get_current_user()
    categories = load_categories()
    cat_name = cat_id
    new_hidden_state = False
    found = False
    
    for i, c in enumerate(categories):
        if c.get('id') == cat_id:
            c['is_hidden'] = not c.get('is_hidden', False)
            new_hidden_state = c['is_hidden']
            cat_name = c.get('name', cat_id)
            found = True
            break
            
    if not found:
        return jsonify({"success": False, "message": "Không tìm thấy danh mục!"}), 404
        
    save_categories(categories)
    action_str = "Ẩn danh mục" if new_hidden_state else "Hiện danh mục"
    log_action(
        actor=admin.get('username', 'admin'),
        action=action_str,
        target=f"{cat_name} ({cat_id})",
        result="Success",
        details=f"Chuyển trạng thái hiển thị của danh mục sang {'Ẩn' if new_hidden_state else 'Hiện'}"
    )
    
    return jsonify({
        "success": True, 
        "is_hidden": new_hidden_state,
        "message": f"Đã {action_str.lower()} '{cat_name}' thành công!"
    })

@app.route('/admin/api/settings', methods=['POST'])
@admin_required
def admin_api_save_settings():
    admin = get_current_user()
    data = request.get_json(silent=True) or {}
    current = load_system_settings()
    
    try:
        timeout_mins = int(data.get('session_timeout_minutes', current.get('session_timeout_minutes', 60)))
        min_pwd = int(data.get('min_password_length', current.get('min_password_length', 6)))
    except (ValueError, TypeError):
        return jsonify({"success": False, "message": "Tham số thời gian phiên hoặc độ dài mật khẩu phải là số nguyên!"}), 400

    if not (5 <= timeout_mins <= 1440):
        return jsonify({"success": False, "message": "Thời gian hết hạn phiên phải nằm trong khoảng 5 – 1440 phút!"}), 400
    if not (4 <= min_pwd <= 32):
        return jsonify({"success": False, "message": "Độ dài mật khẩu tối thiểu phải nằm trong khoảng 4 – 32 ký tự!"}), 400

    current['app_name'] = str(data.get('app_name') or current.get('app_name') or 'FinLab')[:60]
    current['currency'] = str(data.get('currency') or current.get('currency') or 'VNĐ')[:16]
    current['date_format'] = str(data.get('date_format') or current.get('date_format') or 'DD/MM/YYYY')[:20]
    current['session_timeout_minutes'] = timeout_mins
    current['min_password_length'] = min_pwd
    current['open_banking_sandbox'] = bool(data.get('open_banking_sandbox', True))
    
    save_system_settings(current)
    app.permanent_session_lifetime = timedelta(minutes=timeout_mins)
    
    log_action(
        actor=admin.get('username', 'admin'),
        action="Lưu cài đặt hệ thống",
        target="Cấu hình FinLab",
        result="Success",
        details=f"Timeout={timeout_mins}m, MinPwd={min_pwd}, Sandbox={current['open_banking_sandbox']}"
    )
    
    return jsonify({"success": True, "message": "Đã lưu cài đặt hệ thống thành công!"})

@app.route('/admin/api/audit-logs/export')
@admin_required
def admin_api_export_audit_logs():
    payload = json.dumps(load_audit_logs(), ensure_ascii=False, indent=2).encode("utf-8")
    return send_file(
        io.BytesIO(payload),
        mimetype="application/json",
        as_attachment=True,
        download_name="finlab_audit_logs.json",
    )

# ==========================================================================
# 5. USER PFM REST APIS (CUSTOM RATIOS, GOALS, ROUND-UP, LIMITS, CONSENT)
# ==========================================================================

@app.route('/api/user/budget-ratio', methods=['POST'])
@login_required
def api_update_budget_ratio():
    user = get_current_user()
    data = request.get_json(silent=True) or {}
    try:
        needs = int(data.get('needs', 50))
        wants = int(data.get('wants', 30))
        savings = int(data.get('savings', 20))
    except (ValueError, TypeError):
        return jsonify({"success": False, "message": "Dữ liệu tỷ lệ không hợp lệ!"}), 400

    if needs + wants + savings != 100:
        return jsonify({"success": False, "message": f"Tổng tỷ lệ phải đúng bằng 100% (Hiện tại là {needs + wants + savings}%)"}), 400

    if needs < 0 or wants < 0 or savings < 0:
        return jsonify({"success": False, "message": "Tỷ lệ không được âm!"}), 400

    user_id = user['id']
    new_ratio = {"needs": needs, "wants": wants, "savings": savings}
    updates = {"budget_ratio": new_ratio}

    if 'monthly_income' in data and data.get('monthly_income') not in (None, ''):
        parsed_income = _parse_vnd_amount(data.get('monthly_income'))
        if parsed_income is None or parsed_income <= 0:
            return jsonify({"success": False, "message": "Thu nhập hàng tháng phải lớn hơn 0đ!"}), 400
        updates['monthly_income'] = parsed_income

    updated_user = update_user(user_id, updates)
    if updated_user:
        session['user'] = _compact_session_user(updated_user)
        session.modified = True
        _, health_data = get_financial_data()
        updated_income = updated_user.get('monthly_income', 18000000)
        log_action(
            actor=updated_user['username'],
            action="Tự chia ngân sách theo thu nhập",
            target="PFM Profile",
            result="Success",
            details=f"Thu nhập {updated_income:,.0f}đ — Tỷ lệ: {needs}% Thiết yếu / {wants}% Mong muốn / {savings}% Tiết kiệm"
        )
        return jsonify({
            "success": True,
            "message": "Cập nhật thu nhập & tỷ lệ ngân sách thành công!",
            "monthly_income": updated_income,
            "budget_ratio": new_ratio,
            "target_amounts": {
                "needs": health_data["target_ratio"]["needs_amount"],
                "wants": health_data["target_ratio"]["wants_amount"],
                "savings": health_data["target_ratio"]["savings_amount"],
            },
            "health_score": health_data["health_score"],
            "health_status": health_data["health_status"],
            "income_suggestion": health_data["income_suggestion"],
        })
    return jsonify({"success": False, "message": "Lỗi lưu dữ liệu!"}), 500

@app.route('/api/user/budget-suggestion', methods=['GET'])
@login_required
def api_budget_suggestion():
    raw_income = request.args.get('income')
    if raw_income not in (None, ''):
        income_val = _parse_vnd_amount(raw_income)
        if income_val is None or income_val <= 0:
            return jsonify({"success": False, "message": "Thu nhập không hợp lệ!"}), 400
    else:
        user = get_current_user() or session.get('user', {})
        income_val = user.get('monthly_income', 18000000)
    return jsonify({
        "success": True,
        "monthly_income": income_val,
        "suggestion": suggest_ratio_by_income(income_val),
    })

@app.route('/api/goals', methods=['GET', 'POST'])
@login_required
def api_goals():
    user = get_current_user()
    user_id = user['id']
    goals = user.get('savings_goals', [])
    
    if request.method == 'GET':
        return jsonify({"success": True, "goals": goals})
        
    data = request.get_json(silent=True) or {}
    name = str(data.get('name') or '').strip()
    target_amount = _parse_vnd_amount(data.get('target') if data.get('target') is not None else data.get('target_amount'), default=0)
    current_amount = _parse_vnd_amount(data.get('current') if data.get('current') is not None else data.get('current_amount'), default=0)
    deadline = str(data.get('deadline') or '').strip()
    icon = str(data.get('icon') or 'bullseye').replace('fa-', '').strip()
    color = str(data.get('color') or '#3b82f6').strip()
    category = str(data.get('category') or 'Mục tiêu').strip()
    
    if not name or not target_amount or target_amount <= 0:
        return jsonify({"success": False, "message": "Vui lòng nhập tên mục tiêu và số tiền lớn hơn 0!"}), 400
    if current_amount is None or current_amount < 0:
        return jsonify({"success": False, "message": "Số tiền hiện tại không hợp lệ!"}), 400
        
    new_goal = {
        "id": f"goal_{uuid.uuid4().hex[:10]}",
        "name": name,
        "target": int(target_amount),
        "target_amount": int(target_amount),
        "current": int(current_amount),
        "current_amount": int(current_amount),
        "deadline": deadline,
        "icon": icon,
        "color": color,
        "category": category,
        "ai_forecast": "Mục tiêu mới tạo, hãy nạp tiền đều đặn để đạt kế hoạch."
    }
    
    goals.append(new_goal)
    updated_user = update_user_field(user_id, 'savings_goals', goals)
    session['user'] = _compact_session_user(updated_user)
    
    log_action(
        actor=user['username'],
        action="Tạo mục tiêu tài chính",
        target=f"{name}",
        result="Success",
        details=f"Mục tiêu {int(target_amount):,.0f} VNĐ, hạn chót {deadline or 'Không giới hạn'}"
    )
    
    return jsonify({"success": True, "message": f"Đã tạo mục tiêu '{name}' thành công!", "goal": new_goal})

@app.route('/api/goals/<goal_id>/deposit', methods=['POST'])
@login_required
def api_goal_deposit(goal_id):
    data = request.get_json(silent=True) or {}
    amount = _parse_vnd_amount(data.get('amount'), default=0)
    if not amount or amount <= 0:
        return jsonify({"success": False, "message": "Số tiền nạp phải lớn hơn 0!"}), 400
        
    user = get_current_user()
    wallet_id = str(data.get('wallet_id') or '').strip()
    now_iso = datetime.now().isoformat(timespec="seconds")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        goal = db.query(SavingsGoal).filter_by(id=str(goal_id), user_id=user['id']).first()
        if not goal:
            return jsonify({"success": False, "message": "Không tìm thấy mục tiêu!"}), 404

        wallet = None
        if wallet_id:
            wallet = db.query(Wallet).filter(
                Wallet.id == wallet_id,
                Wallet.user_id == user['id'],
                Wallet.connection_status != "ARCHIVED",
            ).first()
            if not wallet:
                return jsonify({"success": False, "message": "Không tìm thấy ví nguồn!"}), 404
            if wallet.current_balance < amount:
                return jsonify({"success": False, "message": f"Số dư ví '{wallet.wallet_name}' không đủ!"}), 400
            wallet.current_balance -= int(amount)
            wallet.updated_at = now_iso

            sav_cat = db.query(Category).filter(Category.category_name == "Tiết kiệm & Tích sản").first()
            db.add(Transaction(
                id=f"TXN_GOAL_{uuid.uuid4().hex[:12]}",
                wallet_id=wallet.id,
                category_id=sav_cat.id if sav_cat else None,
                timestamp=now_str,
                type="OUTFLOW",
                amount=int(amount),
                description=f"Nạp tiết kiệm vào hũ {goal.goal_name}",
                source="MANUAL",
                reference_code=f"GOAL.{int(time.time())}.{secrets.token_hex(2)}",
            ))

        goal.current_amount = int(goal.current_amount or 0) + int(amount)
        goal_payload = {
            "id": goal.id,
            "name": goal.goal_name,
            "target": goal.target_amount,
            "target_amount": goal.target_amount,
            "current": goal.current_amount,
            "current_amount": goal.current_amount,
        }
        goal_name = goal.goal_name

    refreshed = get_user_by_id(user['id'])
    if refreshed:
        session['user'] = _compact_session_user(sanitize_user(refreshed))
        session['user_wallets'] = refreshed.get('wallets', [])
    
    log_action(
        actor=user['username'],
        action="Nạp tiền vào mục tiêu",
        target=goal_name,
        result="Success",
        details=f"Nạp {amount:,.0f} VNĐ"
    )
    
    return jsonify({
        "success": True, 
        "message": f"Đã nạp thành công {amount:,.0f} VNĐ vào hũ '{goal_name}'!",
        "goal": goal_payload
    })

@app.route('/api/goals/<goal_id>', methods=['DELETE'])
@login_required
def api_delete_goal(goal_id):
    user = get_current_user()
    goals = user.get('savings_goals', [])
    filtered = [g for g in goals if str(g.get('id')) != str(goal_id)]
    if len(filtered) == len(goals):
        return jsonify({"success": False, "message": "Không tìm thấy mục tiêu để xóa!"}), 404
    
    updated_user = update_user_field(user['id'], 'savings_goals', filtered)
    session['user'] = _compact_session_user(updated_user)
    
    log_action(
        actor=user['username'],
        action="Xóa mục tiêu tài chính",
        target=goal_id,
        result="Success",
        details="Xóa bỏ mục tiêu tiết kiệm"
    )
    
    return jsonify({"success": True, "message": "Đã xóa mục tiêu thành công!"})

@app.route('/api/user/round-up/config', methods=['POST'])
@login_required
def api_round_up_config():
    data = request.get_json(silent=True) or {}
    user = get_current_user()
    current_cfg = dict(user.get('round_up') or {"enabled": True, "step": 10000, "accumulated_total": 0})
    
    if 'enabled' in data:
        current_cfg['enabled'] = bool(data['enabled'])
    if 'step' in data:
        try:
            step_val = int(data['step'])
        except (ValueError, TypeError):
            return jsonify({"success": False, "message": "Bước làm tròn không hợp lệ (chỉ hỗ trợ 10.000đ hoặc 50.000đ)!"}), 400
        if step_val not in (10000, 50000):
            return jsonify({"success": False, "message": "Bước làm tròn chỉ hỗ trợ 10.000đ hoặc 50.000đ!"}), 400
        current_cfg['step'] = step_val
    if 'target_goal_id' in data or 'goal_id' in data:
        new_gid = data.get('target_goal_id') if 'target_goal_id' in data else data.get('goal_id')
        new_gid = str(new_gid).strip() if new_gid else None
        current_cfg['target_goal_id'] = new_gid
        current_cfg['goal_id'] = new_gid
        
    try:
        updated_user = update_user_field(user['id'], 'round_up', current_cfg)
    except ValueError as e:
        return jsonify({"success": False, "message": str(e)}), 400
    session['user'] = _compact_session_user(updated_user)
    
    state_str = "Bật" if current_cfg['enabled'] else "Tắt"
    log_action(
        actor=user['username'],
        action="Cài đặt Heo đất làm tròn",
        target="Micro-investing",
        result="Success",
        details=f"{state_str} tính năng tích lũy tiền lẻ, bước: {current_cfg.get('step', 10000):,.0f}đ"
    )
    
    return jsonify({
        "success": True, 
        "message": "Cập nhật thiết lập Heo đất thành công!",
        "round_up": updated_user.get('round_up', current_cfg)
    })

@app.route('/api/user/round-up/transfer', methods=['POST'])
@login_required
def api_round_up_transfer():
    data = request.get_json(silent=True) or {}
    target_goal_id = data.get('goal_id')
    user = get_current_user()
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        db_user = db.get(User, user["id"])
        if db_user is None:
            return jsonify({"success": False, "message": "Người dùng không tồn tại!"}), 404
        acc_total = int(db_user.round_up_accumulated or 0)
        if acc_total <= 0:
            return jsonify({"success": False, "message": "Heo đất chưa có số dư để chuyển!"}), 400
        goal_query = db.query(SavingsGoal).filter(SavingsGoal.user_id == user["id"])
        if target_goal_id:
            goal_query = goal_query.filter(SavingsGoal.id == str(target_goal_id))
        elif db_user.round_up_goal_id:
            goal_query = goal_query.filter(SavingsGoal.id == db_user.round_up_goal_id)
        target_goal = goal_query.order_by(SavingsGoal.id).first()
        if target_goal is None:
            return jsonify({"success": False, "message": "Vui lòng chọn một mục tiêu tiết kiệm hợp lệ!"}), 400
        target_goal.current_amount += acc_total
        db_user.round_up_accumulated = 0
        goal_name = target_goal.goal_name
        transferred_amount = acc_total
    refreshed = get_user_by_id(user["id"])
    if refreshed:
        session['user'] = _compact_session_user(sanitize_user(refreshed))
    
    log_action(
        actor=user['username'],
        action="Chuyển tiền lẻ Heo đất",
        target=goal_name,
        result="Success",
        details=f"Chuyển {transferred_amount:,.0f} VNĐ vào mục tiêu"
    )
    
    return jsonify({
        "success": True, 
        "message": f"Đã chuyển thành công {transferred_amount:,.0f} VNĐ từ Heo đất vào '{goal_name}'!",
        "accumulated_total": 0
    })

@app.route('/api/user/category-budgets', methods=['POST'])
@login_required
def api_update_category_budgets():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"success": False, "message": "Dữ liệu hạn mức phải là JSON object!"}), 400
    user = get_current_user()
    valid_cat_names = {c['name'] for c in load_categories()}
    
    current_budgets = dict(user.get('category_limits') or user.get('category_budgets') or {})
    updated_count = 0
    for cat, limit in data.items():
        if cat not in valid_cat_names:
            continue
        val = _parse_vnd_amount(limit)
        if val is not None and val >= 0:
            current_budgets[cat] = val
            updated_count += 1
            
    updated_user = update_user_field(user['id'], 'category_budgets', current_budgets)
    session['user'] = _compact_session_user(updated_user)
    
    log_action(
        actor=user['username'],
        action="Cập nhật hạn mức chi tiêu",
        target="Hạn mức danh mục",
        result="Success",
        details=f"Cập nhật trần chi tiêu cho {updated_count} danh mục"
    )
    
    return jsonify({
        "success": True, 
        "message": "Đã lưu cài đặt hạn mức chi tiêu danh mục!",
        "category_budgets": current_budgets
    })

@app.route('/api/consent/toggle-scope', methods=['POST'])
@login_required
def api_consent_toggle_scope():
    data = request.get_json(silent=True) or {}
    consent_id = data.get('consent_id') or data.get('bank_id')
    scope_key = str(data.get('scope') or '').strip()
    enabled = bool(data.get('enabled', True))

    ALLOWED_SCOPES = {"read_balance", "read_transactions", "analyze_ai", "initiate_payment"}
    if scope_key not in ALLOWED_SCOPES:
        return jsonify({"success": False, "message": f"Phạm vi quyền '{scope_key}' không hợp lệ!"}), 400
    
    user = get_current_user()
    consents = user.get('consents', [])
    updated = False
    bank_name = consent_id
    
    for c in consents:
        if c.get('consent_id') == consent_id or c.get('bank_id') == consent_id:
            if c.get('status') != 'ACTIVE':
                return jsonify({"success": False, "message": "Không thể sửa phạm vi trên ủy quyền đã thu hồi. Vui lòng cấp lại quyền trước!"}), 400
            if 'scopes' not in c:
                c['scopes'] = []
            if isinstance(c['scopes'], list):
                if enabled and scope_key not in c['scopes']:
                    c['scopes'].append(scope_key)
                elif not enabled and scope_key in c['scopes']:
                    c['scopes'].remove(scope_key)
            else:
                c['scopes'][scope_key] = enabled
            updated = True
            bank_name = c.get('bank_name', consent_id)
            break
            
    if not updated:
        return jsonify({"success": False, "message": "Không tìm thấy ủy quyền cho ngân hàng này!"}), 404
        
    updated_user = update_user_field(user['id'], 'consents', consents)
    session['user'] = _compact_session_user(updated_user)
    
    scope_labels = {
        "read_balance": "Xem số dư",
        "read_transactions": "Xem lịch sử giao dịch",
        "analyze_ai": "Phân tích AI PFM",
        "initiate_payment": "Khởi tạo thanh toán PIS",
    }
    
    log_action(
        actor=user['username'],
        action="Thay đổi phạm vi quyền dữ liệu",
        target=bank_name,
        result="Success",
        details=f"{'Cấp quyền' if enabled else 'Tắt quyền'} '{scope_labels.get(scope_key, scope_key)}' (Nghị định 13)"
    )
    
    return jsonify({
        "success": True, 
        "message": f"Đã cập nhật quyền '{scope_labels.get(scope_key, scope_key)}' cho {bank_name}!",
        "consents": updated_user.get('consents', consents)
    })

@app.route('/api/consent/revoke', methods=['POST'])
@login_required
def api_consent_revoke():
    data = request.get_json(silent=True) or {}
    consent_id = data.get('consent_id') or data.get('bank_id')
    user = get_current_user()
    consents = user.get('consents', [])
    bank_name = None
    matched_cid = None
    
    for c in consents:
        if c.get('consent_id') == consent_id or c.get('bank_id') == consent_id:
            c['status'] = 'REVOKED'
            bank_name = c.get('bank_name', consent_id)
            matched_cid = c.get('consent_id')
            break

    if not matched_cid:
        return jsonify({"success": False, "message": "Không tìm thấy ủy quyền cần thu hồi!"}), 404
            
    updated_user = update_user_field(user['id'], 'consents', consents)
    # Đồng bộ trạng thái ví liên kết sang DISCONNECTED
    with session_scope() as db:
        for w in db.query(Wallet).filter_by(user_id=user['id'], consent_id=matched_cid).all():
            if w.connection_status == "CONNECTED":
                w.connection_status = "DISCONNECTED"
    refreshed = get_user_by_id(user['id'])
    session['user'] = _compact_session_user(sanitize_user(refreshed)) if refreshed else _compact_session_user(updated_user)
    
    log_action(
        actor=user['username'],
        action="Thu hồi quyền truy cập (Revoke Consent)",
        target=bank_name,
        result="Success",
        details="Tạm ngừng chia sẻ dữ liệu Open Banking tuân thủ Nghị định 13/2023/NĐ-CP"
    )
    
    return jsonify({
        "success": True, 
        "message": f"Đã thu hồi quyền truy cập của {bank_name}!",
        "consents": (refreshed or updated_user).get('consents', consents)
    })

@app.route('/api/consent/reauthorize', methods=['POST'])
@login_required
def api_consent_reauthorize():
    data = request.get_json(silent=True) or {}
    consent_id = data.get('consent_id') or data.get('bank_id')
    user = get_current_user()
    consents = user.get('consents', [])
    bank_name = None
    matched_cid = None
    
    for c in consents:
        if c.get('consent_id') == consent_id or c.get('bank_id') == consent_id:
            old_scopes = c.get('scopes') or []
            had_pis = ("initiate_payment" in old_scopes) if isinstance(old_scopes, list) else bool(old_scopes.get("initiate_payment"))
            c['status'] = 'ACTIVE'
            now = datetime.now()
            c['granted_at'] = now.strftime("%Y-%m-%d")
            c['expires_at'] = (now + timedelta(days=90)).strftime("%Y-%m-%d")
            c['valid_until'] = (now + timedelta(days=90)).strftime("%Y-%m-%d")
            restored_scopes = ["read_balance", "read_transactions", "analyze_ai"]
            if had_pis:
                restored_scopes.append("initiate_payment")
            c['scopes'] = restored_scopes
            bank_name = c.get('bank_name', consent_id)
            matched_cid = c.get('consent_id')
            break

    if not matched_cid:
        return jsonify({"success": False, "message": "Không tìm thấy ủy quyền để cấp lại!"}), 404
            
    updated_user = update_user_field(user['id'], 'consents', consents)
    with session_scope() as db:
        for w in db.query(Wallet).filter_by(user_id=user['id'], consent_id=matched_cid).all():
            if w.connection_status == "DISCONNECTED":
                w.connection_status = "CONNECTED"
    refreshed = get_user_by_id(user['id'])
    session['user'] = _compact_session_user(sanitize_user(refreshed)) if refreshed else _compact_session_user(updated_user)
    
    log_action(
        actor=user['username'],
        action="Cấp lại quyền Open Banking",
        target=bank_name,
        result="Success",
        details="Cấp lại ủy quyền OAuth 2.0 hiệu lực 90 ngày (Nghị định 13/2023/NĐ-CP)"
    )
    
    return jsonify({
        "success": True, 
        "message": f"Cấp lại quyền thành công cho {bank_name}!",
        "consents": (refreshed or updated_user).get('consents', consents)
    })

# ==========================================================================
# 5. Transactions
# ==========================================================================
@app.route('/transactions')
@login_required
def transactions():
    enriched_txns, health_data = get_financial_data()
    return render_template('transactions.html',
        user=session['user'],
        transactions=enriched_txns,
        health=health_data
    )


# ==========================================================================
# 5b. Add Transaction (Thêm giao dịch mới)
# ==========================================================================
@app.route('/add-transaction', methods=['GET', 'POST'])
@login_required
def add_transaction():
    user = get_current_user() or session['user']
    form_error = None
    if request.method == 'POST':
        raw_type = str(request.form.get('type') or 'OUTFLOW').strip().upper()
        is_transfer_tab = (raw_type == 'TRANSFER')
        txn_type = 'INFLOW' if raw_type == 'INFLOW' else 'OUTFLOW'
        amount = _parse_vnd_amount(request.form.get('amount', '0'), default=0)

        category = request.form.get('category', 'Khác').strip()
        bank = request.form.get('bank', 'Tiền mặt').strip()
        wallet_id_req = request.form.get('wallet_id', '').strip()
        to_bank = request.form.get('to_bank', '').strip()
        to_wallet_id_req = request.form.get('to_wallet_id', '').strip()
        note = request.form.get('note', '').strip()
        txn_date = request.form.get('date', time.strftime('%Y-%m-%d')).strip()
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', txn_date):
            txn_date = time.strftime('%Y-%m-%d')
        timestamp = f"{txn_date} {time.strftime('%H:%M:%S')}"

        if not amount or amount <= 0:
            form_error = 'Vui lòng nhập số tiền lớn hơn 0đ!'
        else:
            valid_expense_cats = _get_ocr_expense_categories()
            mapped_cat = (
                map_category_to_allowed(category, valid_expense_cats)
                if txn_type == 'OUTFLOW'
                else (category or 'Thu nhập khác')
            )
            desc = (
                f"Chuyển tiền nội bộ: {note}" if (is_transfer_tab and note)
                else ("Chuyển tiền nội bộ" if is_transfer_tab else (f"{category}: {note}" if note else category))
            )
            ref_code = f"APP.{int(time.time())}.{secrets.token_hex(3)}"
            now_iso = datetime.now().isoformat(timespec="seconds")

            with session_scope() as db:
                db.execute(text("BEGIN IMMEDIATE"))
                user_wallets = db.query(Wallet).filter(
                    Wallet.user_id == user['id'],
                    Wallet.connection_status != "ARCHIVED",
                ).all()

                def _resolve_wallet(w_id, w_name):
                    found = None
                    if w_id:
                        found = next((w for w in user_wallets if w.id == w_id), None)
                    w_norm = remove_accents(w_name).lower()
                    if found is None and w_norm:
                        found = next(
                            (w for w in user_wallets if remove_accents(w.wallet_name).lower() == w_norm),
                            None,
                        )
                    if found is None and w_norm:
                        found = next(
                            (w for w in user_wallets
                             if w_norm in remove_accents(w.wallet_name).lower()
                             or (w.wallet_type == "CASH" and ("tien mat" in w_norm or "cash" in w_norm))),
                            None,
                        )
                    return found

                target_wallet = _resolve_wallet(wallet_id_req, bank)
                bank_norm = remove_accents(bank).lower()
                if target_wallet is None and ("tien mat" in bank_norm or "cash" in bank_norm or not user_wallets):
                    target_wallet = Wallet(
                        id=f"wallet_cash_{uuid.uuid4().hex[:10]}",
                        user_id=user['id'],
                        wallet_name="Ví Tiền mặt",
                        wallet_type="CASH",
                        initial_balance=0,
                        current_balance=0,
                        currency="VND",
                        connection_status="MANUAL",
                        created_at=now_iso,
                        updated_at=now_iso,
                    )
                    db.add(target_wallet)
                    db.flush()
                    user_wallets.append(target_wallet)
                elif target_wallet is None:
                    target_wallet = user_wallets[0]

                if is_transfer_tab and (to_wallet_id_req or to_bank):
                    dest_wallet = _resolve_wallet(to_wallet_id_req, to_bank)
                    if dest_wallet is None:
                        form_error = 'Không tìm thấy ví đích để chuyển tiền!'
                    elif dest_wallet.id == target_wallet.id:
                        form_error = 'Ví nguồn và ví đích không được trùng nhau!'
                    elif int(target_wallet.current_balance or 0) < int(amount):
                        form_error = f"Số dư ví '{target_wallet.wallet_name}' không đủ để chuyển {int(amount):,}đ!"
                    else:
                        target_wallet.current_balance -= int(amount)
                        dest_wallet.current_balance = int(dest_wallet.current_balance or 0) + int(amount)
                        target_wallet.updated_at = now_iso
                        dest_wallet.updated_at = now_iso
                        transfer_id = uuid.uuid4().hex
                        note_suffix = f" ({note})" if note else ""
                        db.add_all([
                            Transaction(
                                id=f"TRANSFER_{transfer_id}_OUT",
                                wallet_id=target_wallet.id,
                                timestamp=timestamp,
                                type="OUTFLOW",
                                amount=int(amount),
                                description=f"Chuyển nội bộ đến {dest_wallet.wallet_name}{note_suffix}",
                                source="MANUAL",
                                reference_code=f"TRF.{transfer_id[:12]}.OUT",
                            ),
                            Transaction(
                                id=f"TRANSFER_{transfer_id}_IN",
                                wallet_id=dest_wallet.id,
                                timestamp=timestamp,
                                type="INFLOW",
                                amount=int(amount),
                                description=f"Chuyển nội bộ từ {target_wallet.wallet_name}{note_suffix}",
                                source="MANUAL",
                                reference_code=f"TRF.{transfer_id[:12]}.IN",
                            ),
                            AuditLog(
                                id=f"LOG_{uuid.uuid4().hex}",
                                user_id=user['id'],
                                actor_name=user['username'],
                                action="Chuyển tiền nội bộ giữa ví",
                                target=f"{target_wallet.wallet_name} → {dest_wallet.wallet_name}",
                                result="Success",
                                details=f"Chuyển {int(amount):,}đ từ màn hình Ghi chép",
                                ip=request.remote_addr or "127.0.0.1",
                                timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            ),
                        ])
                else:
                    cat_row = db.query(Category).filter(Category.category_name == mapped_cat).first()
                    if not cat_row and txn_type == 'OUTFLOW':
                        cat_row = db.query(Category).filter(Category.category_name == "Chi tiêu khác").first()
                    elif not cat_row and txn_type == 'INFLOW':
                        inc_cats = db.query(Category).filter(Category.type == "INCOME", Category.is_hidden == 0).all()
                        cat_norm = remove_accents(category).lower()
                        for ic in inc_cats:
                            ic_norm = remove_accents(ic.category_name).lower()
                            if any(tok in ic_norm for tok in cat_norm.split() if len(tok) >= 3):
                                cat_row = ic
                                break
                        if not cat_row and inc_cats:
                            cat_row = inc_cats[0]

                    txn_row = Transaction(
                        id=f"TXN_{int(time.time()*1000000)}_{secrets.token_hex(2)}",
                        wallet_id=target_wallet.id,
                        category_id=cat_row.id if cat_row else None,
                        timestamp=timestamp,
                        type=txn_type,
                        amount=int(amount),
                        description=desc,
                        source="MANUAL",
                        reference_code=ref_code,
                    )
                    db.add(txn_row)

                    # Cập nhật số dư ví thực tế
                    if txn_type == 'OUTFLOW':
                        target_wallet.current_balance = max(0, int(target_wallet.current_balance or 0) - int(amount))
                    else:
                        target_wallet.current_balance = int(target_wallet.current_balance or 0) + int(amount)
                    target_wallet.updated_at = now_iso

                    # Cộng tiền lẻ Heo đất làm tròn nếu user đang bật round_up
                    if txn_type == 'OUTFLOW' and not is_transfer_tab:
                        db_user_row = db.get(User, user['id'])
                        if db_user_row and db_user_row.round_up_enabled:
                            step = int(db_user_row.round_up_step or 10000)
                            if step not in (10000, 50000):
                                step = 10000
                            rem = int(amount) % step
                            if rem > 0:
                                db_user_row.round_up_accumulated = int(db_user_row.round_up_accumulated or 0) + (step - rem)

            if not form_error:
                refreshed = get_user_by_id(user['id'])
                if refreshed:
                    session['user'] = _compact_session_user(sanitize_user(refreshed))
                    session.modified = True
                return redirect(url_for('transactions', added='1'))

    today_str = time.strftime('%Y-%m-%d')
    expense_categories = [
        c['name'] for c in load_categories()
        if not c.get('is_hidden', False) and str(c.get('type', 'EXPENSE')).upper() == 'EXPENSE'
    ]
    user_wallets = user.get('wallets', [])
    return render_template(
        'add_transaction.html',
        user=user,
        today=today_str,
        wallets=user_wallets,
        ocr_categories=expense_categories,
        error=form_error,
    )

@app.route('/api/ai/categorize', methods=['POST'])
@login_required
def api_ai_categorize():
    data = request.get_json(silent=True) or {}
    description = str(data.get('description') or '').strip()
    txn_type = str(data.get('type') or 'OUTFLOW').strip().upper()
    if txn_type not in ('INFLOW', 'OUTFLOW', 'TRANSFER'):
        txn_type = 'OUTFLOW'

    if not description:
        return jsonify({
            "success": False,
            "message": "Mô tả rỗng",
            "category": "Ăn uống" if txn_type == "OUTFLOW" else "Tiền lương"
        })

    raw_res = categorize_transaction(description, txn_type=txn_type)
    cat_name = raw_res.get("category", "")
    bucket = "INCOME" if txn_type == "INFLOW" else raw_res.get("bucket", "WANTS")
    confidence = raw_res.get("confidence_score", 0.88)

    desc_ascii = remove_accents(description.upper())

    def _word_hit(words):
        for w in words:
            if re.search(r'(?<!\w)' + re.escape(w) + r'(?!\w)', desc_ascii):
                return True
        return False

    # Trích xuất số tiền nhanh (vd: 45k, 1.500k -> 1,500,000, 1.5tr -> 1,500,000)
    suggested_amount = None
    amt_match = re.search(r'(?<!\d)(\d+(?:[.,]\d{3})+|\d+(?:[.,]\d{1,2})?)\s*(k|nghin|ngan|tr|trieu)\b', desc_ascii, re.IGNORECASE)
    if amt_match:
        try:
            raw_num = amt_match.group(1)
            unit = amt_match.group(2).lower()
            if re.fullmatch(r'\d+(?:[.,]\d{3})+', raw_num):
                val = float(raw_num.replace('.', '').replace(',', ''))
            else:
                val = float(raw_num.replace(',', '.'))
            if unit in ('k', 'nghin', 'ngan'):
                suggested_amount = int(round(val * 1000))
            elif unit in ('tr', 'trieu'):
                suggested_amount = int(round(val * 1000000))
        except Exception:
            pass

    mapped_category = "Khác"
    icon = "fa-ellipsis"
    emoji = "📦"
    explanation = "Phân tích ngữ nghĩa mô tả giao dịch"

    if txn_type == "INFLOW":
        bucket = "INCOME"
        if _word_hit(["LUONG", "SALARY", "PAYROLL", "CONG TY"]):
            mapped_category = "Tiền lương"
            icon = "fa-briefcase"
            emoji = "💼"
            explanation = "Phát hiện thu nhập lương định kỳ từ doanh nghiệp"
            confidence = max(confidence, 0.98)
        elif _word_hit(["THUONG", "BONUS", "HOA HONG", "THUONG TET"]):
            mapped_category = "Tiền thưởng"
            icon = "fa-gift"
            emoji = "🎁"
            explanation = "Phát hiện khoản tiền thưởng hoặc thưởng KPI"
            confidence = max(confidence, 0.96)
        elif _word_hit(["DAU TU", "LAI SUAT", "TIEN LAI", "CHUNG KHOAN", "TIET KIEM", "CO TUC"]):
            mapped_category = "Đầu tư sinh lời"
            icon = "fa-chart-line"
            emoji = "📈"
            explanation = "Thu nhập thụ động từ tài sản hoặc đầu tư"
            confidence = max(confidence, 0.94)
        elif _word_hit(["BAN DO", "THANH LY", "PASS", "DO CU"]):
            mapped_category = "Bán đồ cũ"
            icon = "fa-tags"
            emoji = "🏷️"
            explanation = "Khoản thu từ thanh lý đồ dùng cá nhân"
            confidence = max(confidence, 0.92)
        else:
            mapped_category = "Thu nhập phụ"
            icon = "fa-coins"
            emoji = "💵"
            explanation = "Nguồn thu nhập ngoài giờ hoặc khác"
            confidence = max(confidence, 0.85)
    else:
        if raw_res.get("is_subscription"):
            mapped_category = "Giải trí"
            icon = "fa-film"
            emoji = "🎬"
            explanation = "Phát hiện dịch vụ số định kỳ (Subscription)"
            confidence = max(confidence, 0.97)
        elif _word_hit(["CA PHE", "COFFEE", "HIGHLANDS", "PHUC LONG", "THE COFFEE HOUSE", "TRA SUA", "STARBUCKS", "BAC XIU", "KATINAT"]):
            mapped_category = "Cà phê"
            icon = "fa-mug-saucer"
            emoji = "☕"
            explanation = "Phát hiện thương hiệu đồ uống & cà phê"
            confidence = max(confidence, 0.98)
        elif _word_hit(["COM", "PHO", "BUN", "AN TRUA", "AN TOI", "AN SANG", "LAU", "PIZZA", "NHA HANG", "GRABFOOD", "SHOPEEFOOD", "BAEMIN", "THUC PHAM", "DI CHO", "SIEU THI", "WINMART", "COOPMART"]):
            mapped_category = "Ăn uống"
            icon = "fa-utensils"
            emoji = "🍜"
            explanation = "Phát hiện chi phí ăn uống, ăn trưa hoặc thực phẩm"
            confidence = max(confidence, 0.96)
        elif _word_hit(["XANG", "PETROLIMEX", "GRAB", "BE BIKE", "BE CAR", "XANH SM", "TAXI", "GUI XE", "VE XE", "DI LAI", "TOLL", "BOT"]):
            mapped_category = "Đi lại"
            icon = "fa-motorcycle"
            emoji = "🛵"
            explanation = "Phát hiện cước vận chuyển di chuyển hoặc nhiên liệu xe"
            confidence = max(confidence, 0.97)
        elif _word_hit(["SHOPEE", "TIKTOK", "LAZADA", "MUA SAM", "QUAN AO", "AO THUN", "AO KHOAC", "GIAY", "MY PHAM", "TAI NGHE", "UNIQLO", "ZARA"]):
            mapped_category = "Mua sắm"
            icon = "fa-bag-shopping"
            emoji = "🛍️"
            explanation = "Phát hiện đơn hàng TMĐT hoặc thời trang cá nhân"
            confidence = max(confidence, 0.95)
        elif _word_hit(["TIEN DIEN", "DIEN LUC", "EVN", "TIEN NUOC", "NUOC SACH", "INTERNET", "VNPT", "VIETTEL", "FPT", "HOA DON", "TIEN NHA", "THUE NHA"]):
            mapped_category = "Hóa đơn sinh hoạt"
            icon = "fa-bolt"
            emoji = "💡"
            explanation = "Hóa đơn dịch vụ thiết yếu định kỳ gia đình"
            confidence = max(confidence, 0.99)
        elif _word_hit(["XEM PHIM", "CGV", "LOTTE", "KARAOKE", "NETFLIX", "SPOTIFY", "GIAI TRI", "DU LICH", "GAME"]):
            mapped_category = "Giải trí"
            icon = "fa-film"
            emoji = "🎬"
            explanation = "Chi phí giải trí, phim ảnh hoặc thư giãn cuối tuần"
            confidence = max(confidence, 0.96)
        elif _word_hit(["THUOC", "BENH VIEN", "KHAM", "PHARMACITY", "LONG CHAU", "BAC SI", "NHA THUOC", "Y TE", "SUC KHOE"]):
            mapped_category = "Sức khỏe"
            icon = "fa-heart-pulse"
            emoji = "💊"
            explanation = "Chi phí y tế, nhà thuốc hoặc chăm sóc sức khỏe"
            confidence = max(confidence, 0.97)
        else:
            if "Ăn uống" in cat_name or "Thực phẩm" in cat_name:
                mapped_category = "Ăn uống"
                icon = "fa-utensils"
                emoji = "🍜"
            elif "Đi lại" in cat_name:
                mapped_category = "Đi lại"
                icon = "fa-motorcycle"
                emoji = "🛵"
            elif "Mua sắm" in cat_name:
                mapped_category = "Mua sắm"
                icon = "fa-bag-shopping"
                emoji = "🛍️"
            elif "Hóa đơn" in cat_name or "Nhà ở" in cat_name:
                mapped_category = "Hóa đơn sinh hoạt"
                icon = "fa-bolt"
                emoji = "💡"
            elif "Giải trí" in cat_name or "Subscription" in cat_name:
                mapped_category = "Giải trí"
                icon = "fa-film"
                emoji = "🎬"
            elif "Y tế" in cat_name or "Sức khỏe" in cat_name:
                mapped_category = "Sức khỏe"
                icon = "fa-heart-pulse"
                emoji = "💊"
            else:
                mapped_category = "Khác"
                icon = "fa-ellipsis"
                emoji = "📦"
                explanation = "AI xếp vào chi tiêu tự do khác"

    bucket_labels = get_bucket_labels(get_current_user() or session.get('user', {}))

    return jsonify({
        "success": True,
        "category": mapped_category,
        "raw_category": cat_name,
        "bucket": bucket,
        "bucket_label": bucket_labels.get(bucket, bucket_labels["WANTS"]),
        "confidence": confidence,
        "confidence_pct": int(confidence * 100),
        "explanation": explanation,
        "icon": icon,
        "emoji": emoji,
        "suggested_amount": suggested_amount,
        "is_subscription": raw_res.get("is_subscription", False)
    })

# ==========================================================================
# 5b2. OCR Receipt Scanner (Pipeline đa tầng: Gemini Vision + Tesseract OpenCV + OCR.space)
# ==========================================================================
from modules.ocr import (
    preprocess_image,
    scan_with_fallback,
    map_category_to_allowed,
    build_payment_method_info,
    ReceiptProcessingError,
)
from modules.ocr.simple_ocr import (
    tesseract_extract_total_only,
    compare_ocr_results,
)
from modules.ocr.ocr_scanner import scan_receipt_gemini
from werkzeug.utils import secure_filename

ALLOWED_EXTENSIONS = {'jpg', 'jpeg', 'png', 'webp'}
MAX_FILE_SIZE = 8 * 1024 * 1024  # 8MB

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def _get_ocr_expense_categories():
    """Lấy danh sách danh mục chi tiêu hợp lệ từ SQLite cho OCR."""
    categories = load_categories()
    expense_cats = [
        c['name'] for c in categories
        if not c.get('is_hidden', False) and str(c.get('type', 'EXPENSE')).upper() == 'EXPENSE'
    ]
    if expense_cats:
        return expense_cats
    return [c['name'] for c in categories if not c.get('is_hidden', False)]


def _ensure_ocr_payment_info(result):
    """Đảm bảo mọi kết quả OCR đều có đầy đủ metadata phương thức thanh toán chuẩn hóa."""
    if not isinstance(result, dict):
        return result
    enriched = dict(result)
    pay_info = build_payment_method_info(
        enriched.get('payment_method'),
        enriched.get('payment_method_evidence') or enriched.get('payment_method_raw'),
    )
    enriched.update(pay_info)
    return enriched


def _record_ocr_scan_session(result):
    """Lưu thông tin phiên quét OCR gần nhất (kèm token & phương thức thanh toán) để xác thực phía server."""
    scan_token = secrets.token_hex(12)
    session['last_ocr_scan'] = {
        'token': scan_token,
        'merchant': result.get('merchant') or 'Không rõ',
        'total_amount': float(result.get('total_amount') or 0),
        'payment_method': result.get('payment_method', 'UNKNOWN'),
        'payment_method_label': result.get('payment_method_label', 'Không xác định'),
        'payment_method_evidence': result.get('payment_method_evidence'),
        'is_cash_payment': bool(result.get('is_cash_payment')),
        'payment_eligible': bool(result.get('payment_eligible')),
        'payment_rejection_reason': result.get('payment_rejection_reason'),
        'scanned_at': time.strftime('%Y-%m-%d %H:%M:%S'),
    }
    session.modified = True
    if result.get('payment_eligible'):
        _save_last_ocr_to_session(result, wallet='Ví Tiền mặt', status='scanned_preview')
    return scan_token


def _save_last_ocr_to_session(result, wallet='Ví Tiền mặt', status='scanned_preview', ref_code=None):
    payload = {
        'merchant': result.get('merchant') or 'Không rõ',
        'timestamp': str(result.get('timestamp') or time.strftime('%Y-%m-%d %H:%M'))[:16],
        'wallet': wallet,
        'total_amount': float(result.get('total_amount') or 0),
        'payment_method': result.get('payment_method', 'CASH'),
        'payment_method_label': result.get('payment_method_label', 'Tiền mặt'),
        'items': [
            {
                'name': str(it.get('name') or 'Món hàng')[:60],
                'amount': float(it.get('amount') or 0),
                'category': str(it.get('category') or 'Chi tiêu khác'),
            }
            for it in (result.get('items') or [])[:10]
        ],
        'status': status,
        'source': result.get('source', 'ai_ocr'),
    }
    if ref_code:
        payload['reference_code'] = ref_code
    session['last_ocr_receipt'] = payload
    session.modified = True


@app.route('/api/ocr/scan-receipt', methods=['POST'])
@login_required
def api_ocr_scan_receipt():
    """
    API quét hóa đơn từ ảnh upload hoặc camera.
    Chỉ quét và trả dữ liệu, KHÔNG lưu vào DB.
    """
    user = get_current_user() or session['user']

    if 'receipt' not in request.files:
        return jsonify({
            "ok": False,
            "error": "Vui lòng chọn ảnh hóa đơn để quét!"
        }), 400

    file = request.files['receipt']

    if not file.filename:
        return jsonify({
            "ok": False,
            "error": "Chưa chọn file!"
        }), 400

    # Cho phép cả blob chụp từ canvas nếu mimetype là ảnh hợp lệ
    mimetype = (file.mimetype or '').lower()
    valid_mime = mimetype in ('image/jpeg', 'image/jpg', 'image/png', 'image/webp')
    if not allowed_file(file.filename) and not valid_mime:
        return jsonify({
            "ok": False,
            "error": "Định dạng ảnh không hợp lệ! Chỉ chấp nhận: JPG, PNG, WEBP"
        }), 400

    file.seek(0, 2)
    file_size = file.tell()
    file.seek(0)

    if file_size == 0:
        return jsonify({
            "ok": False,
            "error": "File ảnh rỗng!"
        }), 400

    if file_size > MAX_FILE_SIZE:
        return jsonify({
            "ok": False,
            "error": f"File quá lớn! Tối đa {MAX_FILE_SIZE // (1024*1024)}MB"
        }), 400

    try:
        # Chuẩn hóa ảnh mức normalize (xoay EXIF + RGB + resize, tránh tăng contrast lặp 2 lần)
        image_bytes = preprocess_image(file, mode='normalize')

        category_names = _get_ocr_expense_categories()
        result = _ensure_ocr_payment_info(scan_with_fallback(image_bytes, category_names))
        ocr_source = result.get('source', 'ai_ocr')
        scan_token = _record_ocr_scan_session(result)

        pay_status_txt = (
            f"Hợp lệ ({result['payment_method_label']})"
            if result.get('payment_eligible')
            else f"Không tính ({result['payment_method_label']})"
        )
        log_action(
            actor=user.get('username', 'user'),
            action="Quét hóa đơn AI OCR",
            target=result.get('merchant') or 'Không rõ',
            result="Success" if result.get('payment_eligible') else "Rejected",
            details=(
                f"Engine: {ocr_source}, {len(result.get('items', []))} món, "
                f"tổng {result.get('total_amount', 0):,}đ, Thanh toán: {pay_status_txt}"
            )
        )

        return jsonify({
            "ok": True,
            "data": result,
            "warnings": result.get('warnings', []),
            "source": ocr_source,
            "scan_token": scan_token,
            "payment_method": result['payment_method'],
            "payment_method_label": result['payment_method_label'],
            "payment_method_evidence": result.get('payment_method_evidence'),
            "is_cash_payment": result['is_cash_payment'],
            "payment_eligible": result['payment_eligible'],
            "payment_rejection_reason": result.get('payment_rejection_reason'),
        })

    except ReceiptProcessingError as e:
        app.logger.warning(f"Ảnh hóa đơn không hợp lệ: {str(e)}")
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 400
    except Exception as e:
        app.logger.error(f"Lỗi OCR: {str(e)}")
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 500


@app.route('/api/ocr/camera-capture', methods=['POST'])
@login_required
def api_ocr_camera_capture():
    """
    API nhận ảnh từ camera (base64 format) và quét bằng pipeline OCR đa tầng.
    """
    user = get_current_user() or session['user']
    data = request.get_json(silent=True) or {}

    image_base64 = (data.get('image') or '').strip()
    if not image_base64:
        return jsonify({
            "ok": False,
            "error": "Không có dữ liệu ảnh từ camera!"
        }), 400

    # Chặn sớm payload quá lớn (~11MB base64 tương đương ~8MB ảnh nhị phân)
    if len(image_base64) > int(MAX_FILE_SIZE * 1.4):
        return jsonify({
            "ok": False,
            "error": f"Ảnh chụp quá lớn! Tối đa {MAX_FILE_SIZE // (1024*1024)}MB"
        }), 400

    import base64
    import binascii
    try:
        raw_b64 = image_base64.split(',', 1)[-1].strip()
        image_data = base64.b64decode(raw_b64, validate=True)
    except (binascii.Error, ValueError):
        return jsonify({
            "ok": False,
            "error": "Dữ liệu ảnh Base64 không hợp lệ!"
        }), 400

    if not image_data or len(image_data) > MAX_FILE_SIZE:
        return jsonify({
            "ok": False,
            "error": f"Dung lượng ảnh không hợp lệ (tối đa {MAX_FILE_SIZE // (1024*1024)}MB)"
        }), 400

    try:
        image_bytes = preprocess_image(image_data, mode='normalize')
        category_names = _get_ocr_expense_categories()
        result = _ensure_ocr_payment_info(scan_with_fallback(image_bytes, category_names))
        ocr_source = result.get('source', 'ai_ocr')
        scan_token = _record_ocr_scan_session(result)

        pay_status_txt = (
            f"Hợp lệ ({result['payment_method_label']})"
            if result.get('payment_eligible')
            else f"Không tính ({result['payment_method_label']})"
        )
        log_action(
            actor=user.get('username', 'user'),
            action="Quét hóa đơn từ camera (AI OCR)",
            target=result.get('merchant') or 'Không rõ',
            result="Success" if result.get('payment_eligible') else "Rejected",
            details=(
                f"Engine: {ocr_source}, {len(result.get('items', []))} món, "
                f"tổng {result.get('total_amount', 0):,}đ, Thanh toán: {pay_status_txt}"
            )
        )

        return jsonify({
            "ok": True,
            "data": result,
            "warnings": result.get('warnings', []),
            "source": ocr_source,
            "scan_token": scan_token,
            "payment_method": result['payment_method'],
            "payment_method_label": result['payment_method_label'],
            "payment_method_evidence": result.get('payment_method_evidence'),
            "is_cash_payment": result['is_cash_payment'],
            "payment_eligible": result['payment_eligible'],
            "payment_rejection_reason": result.get('payment_rejection_reason'),
        })

    except ReceiptProcessingError as e:
        app.logger.warning(f"Ảnh camera không hợp lệ: {str(e)}")
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 400
    except Exception as e:
        app.logger.error(f"Lỗi camera capture: {str(e)}")
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 500


@app.route('/api/ocr/confirm-receipt', methods=['POST'])
@login_required
def api_ocr_confirm_receipt():
    """
    API lưu hóa đơn đã được người dùng xác nhận/sửa.
    Ghi nguyên tử (ACID) vào SQLite: tạo giao dịch cho từng món (mã ref duy nhất),
    gán đúng category_id, trừ số dư ví được chọn và ghi audit log.
    """
    user = get_current_user() or session['user']
    user_id = user['id']
    data = request.get_json(silent=True) or {}

    merchant = (data.get('merchant') or 'Không rõ').strip()[:80]
    timestamp_str = (data.get('timestamp') or '').strip()
    items = data.get('items', [])
    wallet_name_req = (data.get('wallet') or 'Ví Tiền mặt').strip()
    wallet_id_req = (data.get('wallet_id') or '').strip()
    scan_token_req = (data.get('scan_token') or '').strip()
    req_payment_method = data.get('payment_method')
    req_payment_evidence = data.get('payment_method_evidence') or data.get('payment_method_raw')

    # Kiểm tra phương thức thanh toán phía server (chỉ chấp nhận hóa đơn TIỀN MẶT)
    scan_record = session.get('last_ocr_scan')
    if isinstance(scan_record, dict) and (not scan_token_req or scan_record.get('token') == scan_token_req):
        payment_info = build_payment_method_info(
            scan_record.get('payment_method'),
            scan_record.get('payment_method_evidence'),
        )
        # Nếu client gửi kèm phương thức khác tiền mặt, cũng chặn ngay
        if req_payment_method:
            req_pay_info = build_payment_method_info(req_payment_method, req_payment_evidence)
            if not req_pay_info['payment_eligible']:
                payment_info = req_pay_info
    elif req_payment_method:
        payment_info = build_payment_method_info(req_payment_method, req_payment_evidence)
    else:
        payment_info = build_payment_method_info('UNKNOWN')

    if not payment_info['payment_eligible']:
        reject_msg = payment_info['payment_rejection_reason'] or (
            "Chỉ hóa đơn thanh toán bằng Tiền mặt mới được tính qua OCR!"
        )
        log_action(
            actor=user.get('username', 'user'),
            action="Từ chối lưu hóa đơn OCR (Không phải tiền mặt)",
            target=merchant,
            result="Rejected",
            details=f"Phương thức phát hiện: {payment_info['payment_method_label']} ({payment_info['payment_method']})",
            ip=request.remote_addr or "127.0.0.1",
        )
        return jsonify({
            "success": False,
            "code": "NON_CASH_PAYMENT_NOT_ALLOWED",
            "payment_method": payment_info['payment_method'],
            "payment_method_label": payment_info['payment_method_label'],
            "message": reject_msg,
        }), 400

    if not items or not isinstance(items, list):
        return jsonify({
            "success": False,
            "message": "Phải có ít nhất 1 món trong hóa đơn!"
        }), 400

    # Parse timestamp
    if timestamp_str:
        try:
            txn_datetime = datetime.fromisoformat(timestamp_str.replace('Z', '+00:00')).replace(tzinfo=None)
            txn_timestamp = txn_datetime.strftime('%Y-%m-%d %H:%M:%S')
        except Exception:
            txn_timestamp = time.strftime('%Y-%m-%d %H:%M:%S')
    else:
        txn_timestamp = time.strftime('%Y-%m-%d %H:%M:%S')

    # Load danh mục hợp lệ 1 lần duy nhất
    valid_categories = _get_ocr_expense_categories()

    # Validate từng món
    valid_items = []
    total_amount = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            name = str(item.get('name') or 'Không rõ').strip()[:80]
            qty = max(1, int(float(item.get('quantity') or 1)))
            unit_price = max(0, int(float(item.get('unit_price') or 0)))
            amount = int(float(item.get('amount') or 0))
            if amount <= 0 and unit_price > 0:
                amount = unit_price * qty
            if amount <= 0:
                continue

            raw_cat = str(item.get('category') or 'Chi tiêu khác').strip()
            mapped_cat = map_category_to_allowed(raw_cat, valid_categories)

            valid_items.append({
                'name': name,
                'quantity': qty,
                'unit_price': unit_price or (amount // qty),
                'amount': amount,
                'category': mapped_cat,
            })
            total_amount += amount
        except Exception as e:
            app.logger.warning(f"Bỏ qua item không hợp lệ: {e}")
            continue

    if not valid_items:
        return jsonify({
            "success": False,
            "message": "Không có món hợp lệ nào để lưu!"
        }), 400

    # Mã hóa đơn chung; từng món dùng hậu tố .1, .2... để không vi phạm UNIQUE(wallet_id, reference_code)
    receipt_ref = f"OCR.{int(time.time())}.{secrets.token_hex(2)}"
    now_iso = datetime.now().isoformat(timespec="seconds")

    try:
        with session_scope() as db:
            db.execute(text("BEGIN IMMEDIATE"))

            user_wallets = db.query(Wallet).filter(
                Wallet.user_id == user_id,
                Wallet.connection_status != "ARCHIVED",
            ).all()
            cash_wallets = [w for w in user_wallets if w.wallet_type == "CASH"]

            # Kiểm tra nếu người dùng cố tình gửi ví ngân hàng / ví điện tử cho hóa đơn Tiền mặt OCR
            requested_existing_wallet = None
            if wallet_id_req:
                requested_existing_wallet = next((w for w in user_wallets if w.id == wallet_id_req), None)
            req_norm = remove_accents(wallet_name_req).lower()
            if requested_existing_wallet is None and req_norm:
                requested_existing_wallet = next(
                    (w for w in user_wallets if remove_accents(w.wallet_name).lower() == req_norm),
                    None,
                )
            if requested_existing_wallet is not None and requested_existing_wallet.wallet_type != "CASH":
                return jsonify({
                    "success": False,
                    "code": "CASH_WALLET_REQUIRED",
                    "message": (
                        f"Hóa đơn Tiền mặt OCR chỉ được ghi nhận vào Ví Tiền mặt, "
                        f"không thể ghi vào ví '{requested_existing_wallet.wallet_name}'!"
                    ),
                }), 400

            target_wallet = None
            if requested_existing_wallet is not None and requested_existing_wallet.wallet_type == "CASH":
                target_wallet = requested_existing_wallet
            elif cash_wallets:
                target_wallet = cash_wallets[0]

            # Nếu user chưa có ví Tiền mặt (CASH) trong DB -> tự tạo Ví Tiền mặt riêng
            if target_wallet is None:
                target_wallet = Wallet(
                    id=f"wallet_cash_{uuid.uuid4().hex[:10]}",
                    user_id=user_id,
                    wallet_name="Ví Tiền mặt",
                    wallet_type="CASH",
                    initial_balance=0,
                    current_balance=0,
                    currency="VND",
                    connection_status="MANUAL",
                    created_at=now_iso,
                    updated_at=now_iso,
                )
                db.add(target_wallet)
                db.flush()

            # Map tên danh mục -> Category.id trong DB
            cat_rows = db.query(Category).all()
            cat_by_name = {c.category_name: c.id for c in cat_rows}
            fallback_cat_id = cat_by_name.get("Chi tiêu khác")

            # Tạo các bản ghi giao dịch chuẩn ACID
            for idx, item in enumerate(valid_items, start=1):
                item_ref = f"{receipt_ref}.{idx}" if len(valid_items) > 1 else receipt_ref
                cat_id = cat_by_name.get(item['category']) or fallback_cat_id
                txn_row = Transaction(
                    id=f"TXN_{int(time.time()*1000000)}_{idx}_{secrets.token_hex(2)}",
                    wallet_id=target_wallet.id,
                    category_id=cat_id,
                    timestamp=txn_timestamp,
                    type="OUTFLOW",
                    amount=int(item['amount']),
                    description=f"[OCR-{merchant}] {item['name']}",
                    source="OCR",
                    reference_code=item_ref,
                    receipt_meta_json=json.dumps({
                        "receipt_ref": receipt_ref,
                        "merchant": merchant,
                        "quantity": item['quantity'],
                        "unit_price": item['unit_price'],
                        "category": item['category'],
                        "payment_method": payment_info['payment_method'],
                        "payment_method_label": payment_info['payment_method_label'],
                        "payment_method_evidence": payment_info.get('payment_method_evidence'),
                    }, ensure_ascii=False),
                )
                db.add(txn_row)

            # Trừ số dư ví được chọn (đảm bảo không âm theo CheckConstraint current_balance >= 0)
            old_balance = int(target_wallet.current_balance or 0)
            new_balance = max(0, old_balance - int(total_amount))
            target_wallet.current_balance = new_balance
            target_wallet.updated_at = now_iso

            # Cộng tiền lẻ Heo đất làm tròn nếu user đang bật round_up
            db_user_row = db.get(User, user_id)
            if db_user_row and db_user_row.round_up_enabled:
                step = int(db_user_row.round_up_step or 10000)
                if step not in (10000, 50000):
                    step = 10000
                rem = int(total_amount) % step
                if rem > 0:
                    db_user_row.round_up_accumulated = int(db_user_row.round_up_accumulated or 0) + (step - rem)

            wallet_display = target_wallet.wallet_name
            wallet_id_saved = target_wallet.id

            # Ghi AuditLog nguyên tử trong cùng transaction (đồng bộ format timestamp YYYY-MM-DD HH:MM:SS)
            db.add(AuditLog(
                id=f"AUD_{uuid.uuid4().hex[:16]}",
                user_id=user_id,
                timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                actor_name=user.get('username', 'user'),
                action="Lưu hóa đơn OCR",
                target=f"{merchant} - {receipt_ref}",
                result="Success",
                details=(
                    f"{len(valid_items)} món, tổng {total_amount:,}đ ({payment_info['payment_method_label']}) "
                    f"từ ví {wallet_display} (số dư: {old_balance:,}đ → {new_balance:,}đ)"
                ),
                ip=request.remote_addr or "127.0.0.1",
            ))

    except Exception as e:
        app.logger.exception("Lỗi lưu hóa đơn OCR vào SQLite")
        return jsonify({
            "success": False,
            "message": f"Không thể lưu hóa đơn vào cơ sở dữ liệu: {str(e)}"
        }), 500

    # Cập nhật session gọn nhẹ & đồng bộ cho Chatbot / Dashboard
    refreshed_user = get_user_by_id(user_id)
    if refreshed_user:
        session['user'] = _compact_session_user(sanitize_user(refreshed_user))
        session.pop('user_wallets', None)

    session.pop('last_ocr_scan', None)
    _save_last_ocr_to_session(
        {
            'merchant': merchant,
            'timestamp': txn_timestamp[:16],
            'total_amount': float(total_amount),
            'items': valid_items[:10],
            'source': 'ocr_saved',
            'payment_method': payment_info['payment_method'],
            'payment_method_label': payment_info['payment_method_label'],
        },
        wallet=wallet_display,
        status='saved',
        ref_code=receipt_ref,
    )

    return jsonify({
        "success": True,
        "message": f"Đã lưu thành công {len(valid_items)} món từ hóa đơn tiền mặt {merchant} vào {wallet_display}!",
        "total_amount": total_amount,
        "transaction_count": len(valid_items),
        "reference_code": receipt_ref,
        "wallet_id": wallet_id_saved,
        "wallet_name": wallet_display,
        "wallet_balance": new_balance,
        "payment_method": payment_info['payment_method'],
        "payment_method_label": payment_info['payment_method_label'],
    })


# ==========================================================================
# 5b2. OCR CHỈ ĐỌC TỔNG TIỀN (PHASE 2 - Scan & Save riêng)
# ==========================================================================

@app.route('/api/ocr/scan', methods=['POST'])
@login_required
def api_ocr_scan():
    """
    API CHỈ QUÉT hóa đơn (Gemini + Tesseract song song), so sánh 2 nguồn.
    TUYỆT ĐỐI KHÔNG GHI vào database.
    Trả về bản nháp để user kiểm tra & sửa.
    """
    user = get_current_user() or session['user']

    # Hỗ trợ cả upload file và base64 từ camera
    image_bytes = None
    if 'receipt' in request.files:
        file = request.files['receipt']
        if not file.filename:
            return jsonify({"ok": False, "error": "Chưa chọn file!"}), 400
        
        mimetype = (file.mimetype or '').lower()
        valid_mime = mimetype in ('image/jpeg', 'image/jpg', 'image/png', 'image/webp')
        if not allowed_file(file.filename) and not valid_mime:
            return jsonify({"ok": False, "error": "Định dạng ảnh không hợp lệ!"}), 400
        
        file.seek(0, 2)
        file_size = file.tell()
        file.seek(0)
        
        if file_size == 0 or file_size > MAX_FILE_SIZE:
            return jsonify({"ok": False, "error": "File quá lớn hoặc rỗng!"}), 400
        
        image_bytes = file.read()
    
    elif request.is_json:
        data = request.get_json(silent=True) or {}
        image_base64 = (data.get('image') or '').strip()
        if not image_base64:
            return jsonify({"ok": False, "error": "Không có dữ liệu ảnh!"}), 400
        
        if len(image_base64) > int(MAX_FILE_SIZE * 1.4):
            return jsonify({"ok": False, "error": "Ảnh quá lớn!"}), 400
        
        import base64, binascii
        try:
            raw_b64 = image_base64.split(',', 1)[-1].strip()
            image_bytes = base64.b64decode(raw_b64, validate=True)
        except (binascii.Error, ValueError):
            return jsonify({"ok": False, "error": "Dữ liệu Base64 không hợp lệ!"}), 400
    
    else:
        return jsonify({"ok": False, "error": "Vui lòng gửi ảnh hóa đơn!"}), 400

    try:
        # Tiền xử lý ảnh
        image_bytes = preprocess_image(image_bytes, mode='normalize')
        category_names = _get_ocr_expense_categories()

        # 1. GỌI GEMINI (chỉ đọc tổng tiền)
        gemini_result = None
        try:
            gemini_raw = scan_receipt_gemini(image_bytes, category_names)
            gemini_result = gemini_raw
        except Exception as e:
            app.logger.warning(f"Gemini scan failed: {e}")
        
        # 2. GỌI TESSERACT song song (chỉ đọc tổng tiền + metadata dự phòng)
        tesseract_result = tesseract_extract_total_only(image_bytes, category_names)

        # 3. SO SÁNH 2 NGUỒN
        gemini_total = gemini_result.get('total_amount') if gemini_result else None
        tesseract_total = tesseract_result.get('total_vnd')
        comparison = compare_ocr_results(gemini_total, tesseract_total)

        # 4. CHUẨN HÓA NGÀY GIỜ & PHƯƠNG THỨC THANH TOÁN (an toàn khi timestamp=None)
        raw_ts = (gemini_result or {}).get('timestamp') or tesseract_result.get('timestamp')
        date_val = str(raw_ts).split('T')[0] if raw_ts else (tesseract_result.get('date') or None)

        gem_pm = (gemini_result or {}).get('payment_method')
        gem_pm_ev = (gemini_result or {}).get('payment_method_evidence') or (gemini_result or {}).get('payment_method_raw')
        tess_pm = tesseract_result.get('payment_method')
        tess_pm_ev = tesseract_result.get('payment_method_evidence')
        if gem_pm and str(gem_pm).upper() != 'UNKNOWN':
            payment_info = build_payment_method_info(gem_pm, gem_pm_ev)
        elif tess_pm and str(tess_pm).upper() != 'UNKNOWN':
            payment_info = build_payment_method_info(tess_pm, tess_pm_ev)
        else:
            payment_info = build_payment_method_info(gem_pm or tess_pm or 'UNKNOWN', gem_pm_ev or tess_pm_ev)

        # 5. TẠO BẢN NHÁP (không lưu DB)
        draft = {
            'merchant': (gemini_result or {}).get('merchant') or tesseract_result.get('merchant'),
            'timestamp': raw_ts,
            'date': date_val,
            'total_vnd': comparison['final_total'],
            'total_amount': comparison['final_total'] or 0,
            'total_evidence': (gemini_result or {}).get('total_evidence') or tesseract_result.get('total_evidence'),
            'other_candidates': (gemini_result or {}).get('other_candidates', []),
            'category': (gemini_result or {}).get('category') or tesseract_result.get('category'),
            'confidence': (
                (gemini_result or {}).get('confidence', 0.5)
                if gemini_result else tesseract_result.get('confidence', 0.0)
            ),

            # Thông tin so sánh
            'ocr_status': comparison['status'],
            'gemini_total': comparison['gemini_total'],
            'tesseract_total': comparison['tesseract_total'],
            'diff_percent': comparison.get('diff_percent'),
            'comparison_message': comparison['message'],

            # Phương thức thanh toán (đã chuẩn hóa & kiểm tra điều kiện tiền mặt)
            **payment_info,

            'warnings': (gemini_result or {}).get('warnings', []),
        }

        # Lưu vào session để endpoint /save xác thực phía server
        scan_token = secrets.token_hex(16)
        session['ocr_scan_draft'] = {
            'token': scan_token,
            'draft': draft,
            'timestamp': time.time()
        }
        session.modified = True

        # Ghi log
        log_action(
            actor=user.get('username', 'user'),
            action="Quét hóa đơn OCR (chỉ đọc tổng tiền)",
            target=draft.get('merchant') or 'Không rõ',
            result="Success" if payment_info['payment_eligible'] else "Rejected",
            details=(
                f"OCR Status: {comparison['status']}, "
                f"Gemini: {gemini_total or 'N/A'}, Tesseract: {tesseract_total or 'N/A'}, "
                f"Final: {comparison['final_total'] or 'N/A'}, "
                f"Thanh toán: {payment_info['payment_method_label']} "
                f"({'Hợp lệ' if payment_info['payment_eligible'] else 'Không tính'})"
            ),
            ip=request.remote_addr or "127.0.0.1"
        )

        return jsonify({
            "ok": True,
            "data": draft,
            "scan_token": scan_token,
            "payment_method": payment_info['payment_method'],
            "payment_method_label": payment_info['payment_method_label'],
            "payment_method_evidence": payment_info.get('payment_method_evidence'),
            "is_cash_payment": payment_info['is_cash_payment'],
            "payment_eligible": payment_info['payment_eligible'],
            "payment_rejection_reason": payment_info.get('payment_rejection_reason'),
        })
    
    except ReceiptProcessingError as e:
        app.logger.warning(f"Receipt processing error: {e}")
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        app.logger.exception("OCR scan error")
        return jsonify({"ok": False, "error": f"Lỗi quét hóa đơn: {str(e)}"}), 500


@app.route('/api/ocr/save', methods=['POST'])
@login_required
def api_ocr_save():
    """
    API LƯU hóa đơn sau khi user đã xác nhận/sửa.
    CHỈ CHẤP NHẬN HÓA ĐƠN TIỀN MẶT (chống trùng lặp với Open Banking).
    CHỈ GHI 1 TRANSACTION DUY NHẤT (không còn loop items).
    """
    user = get_current_user() or session['user']
    user_id = user['id']
    data = request.get_json(silent=True) or {}

    # Lấy dữ liệu từ client
    merchant = (data.get('merchant') or 'Không rõ').strip()[:80]
    timestamp_input = (data.get('timestamp') or data.get('date') or '').strip()
    total_vnd = _parse_vnd_amount(data.get('total_vnd'), default=None)
    category_name = (data.get('category') or 'Chi tiêu khác').strip()
    wallet_name = (data.get('wallet') or 'Ví Tiền mặt').strip()
    wallet_id_req = (data.get('wallet_id') or '').strip()
    scan_token = (data.get('scan_token') or '').strip()

    # Metadata OCR
    ocr_status = data.get('ocr_status', 'unknown')
    gemini_total = data.get('gemini_total')
    tesseract_total = data.get('tesseract_total')
    total_evidence = data.get('total_evidence')
    req_payment_method = data.get('payment_method')
    req_payment_evidence = data.get('payment_method_evidence') or data.get('payment_method_raw')

    # Kiểm tra phương thức thanh toán phía server (CHỈ CHẤP NHẬN HÓA ĐƠN TIỀN MẶT)
    scan_record = session.get('ocr_scan_draft')
    if (
        isinstance(scan_record, dict)
        and isinstance(scan_record.get('draft'), dict)
        and (not scan_token or scan_record.get('token') == scan_token)
    ):
        draft_data = scan_record['draft']
        payment_info = build_payment_method_info(
            draft_data.get('payment_method'),
            draft_data.get('payment_method_evidence'),
        )
        # Nếu client gửi kèm phương thức không phải tiền mặt, cũng chặn ngay
        if req_payment_method:
            req_pay_info = build_payment_method_info(req_payment_method, req_payment_evidence)
            if not req_pay_info['payment_eligible']:
                payment_info = req_pay_info
    elif req_payment_method:
        payment_info = build_payment_method_info(req_payment_method, req_payment_evidence)
    else:
        payment_info = build_payment_method_info('UNKNOWN')

    if not payment_info['payment_eligible']:
        reject_msg = payment_info['payment_rejection_reason'] or (
            "Chỉ hóa đơn thanh toán bằng Tiền mặt mới được tính qua OCR! "
            "Hóa đơn QR / Chuyển khoản / Thẻ / Ví điện tử được đồng bộ tự động qua Open Banking để tránh trùng lặp."
        )
        log_action(
            actor=user.get('username', 'user'),
            action="Từ chối lưu hóa đơn OCR (Không phải tiền mặt)",
            target=merchant,
            result="Rejected",
            details=f"Phương thức phát hiện: {payment_info['payment_method_label']} ({payment_info['payment_method']})",
            ip=request.remote_addr or "127.0.0.1",
        )
        return jsonify({
            "success": False,
            "code": "NON_CASH_PAYMENT_NOT_ALLOWED",
            "payment_method": payment_info['payment_method'],
            "payment_method_label": payment_info['payment_method_label'],
            "message": reject_msg,
        }), 400

    # Validate tổng tiền
    if total_vnd is None:
        return jsonify({"success": False, "message": "Tổng tiền không hợp lệ!"}), 400

    if total_vnd <= 0:
        return jsonify({"success": False, "message": "Tổng tiền phải lớn hơn 0!"}), 400

    # Parse timestamp (hỗ trợ cả YYYY-MM-DDTHH:MM, YYYY-MM-DDTHH:MM:SS và YYYY-MM-DD)
    if timestamp_input:
        try:
            ts_clean = timestamp_input
            if re.match(r'^\d{4}-\d{2}-\d{2}$', ts_clean):
                ts_clean = f"{ts_clean}T12:00:00"
            txn_datetime = datetime.fromisoformat(ts_clean.replace('Z', '+00:00')).replace(tzinfo=None)
            txn_timestamp = txn_datetime.strftime('%Y-%m-%d %H:%M:%S')
        except Exception:
            txn_timestamp = time.strftime('%Y-%m-%d %H:%M:%S')
    else:
        txn_timestamp = time.strftime('%Y-%m-%d %H:%M:%S')

    # Map category
    category_name = map_category_to_allowed(category_name, _get_ocr_expense_categories())

    # Mã reference duy nhất
    receipt_ref = f"OCR.{int(time.time())}.{secrets.token_hex(2)}"
    now_iso = datetime.now().isoformat(timespec="seconds")

    try:
        with session_scope() as db:
            db.execute(text("BEGIN IMMEDIATE"))

            # Tìm ví Tiền mặt & chặn nếu cố chọn ví ngân hàng/ví điện tử
            user_wallets = db.query(Wallet).filter(
                Wallet.user_id == user_id,
                Wallet.connection_status != "ARCHIVED"
            ).all()
            cash_wallets = [w for w in user_wallets if w.wallet_type == "CASH"]

            requested_existing_wallet = None
            if wallet_id_req:
                requested_existing_wallet = next((w for w in user_wallets if w.id == wallet_id_req), None)
            req_norm = remove_accents(wallet_name).lower()
            if requested_existing_wallet is None and req_norm:
                requested_existing_wallet = next(
                    (w for w in user_wallets if remove_accents(w.wallet_name).lower() == req_norm),
                    None,
                )
            if requested_existing_wallet is not None and requested_existing_wallet.wallet_type != "CASH":
                return jsonify({
                    "success": False,
                    "code": "CASH_WALLET_REQUIRED",
                    "message": (
                        f"Hóa đơn Tiền mặt OCR chỉ được ghi nhận vào Ví Tiền mặt, "
                        f"không thể ghi vào ví '{requested_existing_wallet.wallet_name}'!"
                    ),
                }), 400

            target_wallet = None
            if requested_existing_wallet is not None and requested_existing_wallet.wallet_type == "CASH":
                target_wallet = requested_existing_wallet
            elif cash_wallets:
                target_wallet = cash_wallets[0]

            # Tự tạo ví Tiền mặt nếu chưa có
            if target_wallet is None:
                target_wallet = Wallet(
                    id=f"wallet_cash_{uuid.uuid4().hex[:10]}",
                    user_id=user_id,
                    wallet_name="Ví Tiền mặt",
                    wallet_type="CASH",
                    initial_balance=0,
                    current_balance=0,
                    currency="VND",
                    connection_status="MANUAL",
                    created_at=now_iso,
                    updated_at=now_iso
                )
                db.add(target_wallet)
                db.flush()

            # Map category_id
            cat_rows = db.query(Category).all()
            cat_by_name = {c.category_name: c.id for c in cat_rows}
            cat_id = cat_by_name.get(category_name) or cat_by_name.get("Chi tiêu khác")

            # TẠO 1 TRANSACTION DUY NHẤT (không còn loop items)
            txn_row = Transaction(
                id=f"TXN_{int(time.time()*1000000)}_{secrets.token_hex(2)}",
                wallet_id=target_wallet.id,
                category_id=cat_id,
                timestamp=txn_timestamp,
                type="OUTFLOW",
                amount=int(total_vnd),
                description=f"[OCR-{merchant}] Hóa đơn (tổng tiền)",
                source="OCR",
                reference_code=receipt_ref,
                receipt_meta_json=json.dumps({
                    "merchant": merchant,
                    "category": category_name,
                    "ocr_status": ocr_status,
                    "ocr_raw_total_gemini": gemini_total,
                    "ocr_raw_total_tesseract": tesseract_total,
                    "total_evidence": total_evidence,
                    "payment_method": payment_info['payment_method'],
                    "payment_method_label": payment_info['payment_method_label'],
                    "payment_method_evidence": payment_info.get('payment_method_evidence')
                }, ensure_ascii=False)
            )
            db.add(txn_row)

            # Trừ số dư ví
            old_balance = int(target_wallet.current_balance or 0)
            new_balance = max(0, old_balance - int(total_vnd))
            target_wallet.current_balance = new_balance
            target_wallet.updated_at = now_iso

            # Round-up nếu bật
            db_user_row = db.get(User, user_id)
            if db_user_row and db_user_row.round_up_enabled:
                step = int(db_user_row.round_up_step or 10000)
                if step not in (10000, 50000):
                    step = 10000
                rem = int(total_vnd) % step
                if rem > 0:
                    db_user_row.round_up_accumulated = int(db_user_row.round_up_accumulated or 0) + (step - rem)

            wallet_display = target_wallet.wallet_name
            wallet_id_saved = target_wallet.id

            # Ghi audit log
            db.add(AuditLog(
                id=f"AUD_{uuid.uuid4().hex[:16]}",
                user_id=user_id,
                timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                actor_name=user.get('username', 'user'),
                action="Lưu hóa đơn OCR (CHỈ TỔNG TIỀN)",
                target=f"{merchant} - {receipt_ref}",
                result="Success",
                details=(
                    f"Tổng {total_vnd:,}đ ({payment_info['payment_method_label']}), "
                    f"Status: {ocr_status}, "
                    f"Ví {wallet_display} ({old_balance:,}đ → {new_balance:,}đ)"
                ),
                ip=request.remote_addr or "127.0.0.1"
            ))

        # Làm mới session user & đồng bộ cho Chatbot/Dashboard
        refreshed_user = get_user_by_id(user_id)
        if refreshed_user:
            session['user'] = _compact_session_user(sanitize_user(refreshed_user))
            session.pop('user_wallets', None)

        # Xóa draft & lưu last_ocr_receipt
        session.pop('ocr_scan_draft', None)
        _save_last_ocr_to_session(
            {
                'merchant': merchant,
                'timestamp': txn_timestamp[:16],
                'total_amount': float(total_vnd),
                'items': [{'name': 'Tổng hóa đơn', 'amount': float(total_vnd), 'category': category_name}],
                'source': 'ocr_saved',
                'payment_method': payment_info['payment_method'],
                'payment_method_label': payment_info['payment_method_label'],
            },
            wallet=wallet_display,
            status='saved',
            ref_code=receipt_ref,
        )

        return jsonify({
            "success": True,
            "message": f"Đã lưu hóa đơn tiền mặt {merchant} ({total_vnd:,}đ) vào {wallet_display}!",
            "reference_code": receipt_ref,
            "wallet": wallet_display,
            "wallet_id": wallet_id_saved,
            "new_balance": new_balance,
            "category": category_name,
            "payment_method": payment_info['payment_method'],
            "payment_method_label": payment_info['payment_method_label'],
        })

    except Exception as e:
        app.logger.exception("Lỗi lưu hóa đơn OCR")
        return jsonify({
            "success": False,
            "message": f"Không thể lưu: {str(e)}"
        }), 500


# ==========================================================================
# 5c. Wallets & Cards (Ví & Thẻ ngân hàng)
# ==========================================================================
@app.route('/wallets')
@login_required
def wallets():
    user = get_current_user() or session['user']
    enriched_txns, health_data = get_financial_data()
    server_wallets = _mask_wallets_by_consent(user)
    providers = get_available_banks(user_consents=user.get('consents', []))
    return render_template('wallets.html',
        user=user,
        recent_txns=enriched_txns[:6],
        server_wallets=server_wallets,
        providers=providers
    )

# ==========================================================================
# 5d. Budgets (Ngân sách chi tiêu)
# ==========================================================================
@app.route('/budgets', methods=['GET'])
@login_required
def budgets():
    import calendar
    user = get_current_user() or session['user']
    session.pop('custom_budget_limits', None)
    enriched_txns, health_data = get_financial_data()

    cat_icons = {
        "Mua sắm cá nhân": "bag-shopping",
        "Nhà ở & Hóa đơn tiện ích": "house",
        "Thực phẩm & Đi chợ": "basket-shopping",
        "Ăn uống & Cà phê ngoài": "utensils",
        "Đi lại & Xăng xe": "motorcycle",
        "Giải trí & Phim ảnh": "film",
        "Y tế & Giáo dục": "heart-pulse",
        "Dịch vụ số định kỳ (Subscription)": "repeat"
    }
    status_styles = {
        "danger": {"color": "#EF4444", "bg": "rgba(239, 68, 68, 0.12)"},
        "warning": {"color": "#F59E0B", "bg": "rgba(245, 158, 11, 0.12)"},
        "safe": {"color": "#10B981", "bg": "rgba(16, 185, 129, 0.12)"}
    }

    budgets_list = []
    for item in health_data.get('category_budgets', []):
        st = item.get('status', 'safe')
        style = status_styles.get(st, status_styles['safe'])
        budgets_list.append({
            "category": item['category'],
            "icon": cat_icons.get(item['category'], 'tags'),
            "spent": item['spent'],
            "limit": item['limit'],
            "percentage": item['percentage'],
            "status": st,
            "label": item['label'],
            "color": style['color'],
            "bg": style['bg']
        })

    all_expense_categories = [
        c['name'] for c in load_categories()
        if not c.get('is_hidden', False) and str(c.get('type', 'EXPENSE')).upper() == 'EXPENSE'
    ]
    latest_ts = enriched_txns[0].get('timestamp', '') if enriched_txns else ''
    if len(latest_ts) >= 7:
        current_month_label = f"{latest_ts[5:7]}/{latest_ts[0:4]}"
        try:
            y, m = int(latest_ts[0:4]), int(latest_ts[5:7])
            day_cur = int(latest_ts[8:10]) if len(latest_ts) >= 10 else 1
            days_left = max(0, calendar.monthrange(y, m)[1] - day_cur)
        except Exception:
            days_left = 5
    else:
        now_d = datetime.now()
        current_month_label = now_d.strftime("%m/%Y")
        days_left = max(0, calendar.monthrange(now_d.year, now_d.month)[1] - now_d.day)

    total_limit = health_data.get('income', user.get('monthly_income', 18000000))
    total_spent = health_data.get('total_expense', 0)
    percent_spent = round((total_spent / total_limit) * 100, 1) if total_limit > 0 else 0
    category_limit_sum = sum(b['limit'] for b in budgets_list)

    return render_template('budgets.html',
        user=user,
        health=health_data,
        budgets=budgets_list,
        all_expense_categories=all_expense_categories,
        current_month_label=current_month_label,
        total_spent=total_spent,
        total_limit=total_limit,
        percent_spent=percent_spent,
        category_limit_sum=category_limit_sum,
        days_left=days_left
    )

@app.route('/api/budgets/update', methods=['POST'])
@login_required
def api_update_budget():
    data = request.get_json(silent=True) or {}
    category = str(data.get('category') or '').strip()
    new_limit = _parse_vnd_amount(data.get('limit'))
    if not category:
        return jsonify({"success": False, "message": "Vui lòng chọn danh mục hợp lệ!"}), 400
    if new_limit is None or new_limit <= 0:
        return jsonify({"success": False, "message": "Số tiền hạn mức phải lớn hơn 0!"}), 400

    valid_cat_names = {c['name'] for c in load_categories()}
    if category not in valid_cat_names:
        return jsonify({"success": False, "message": f"Danh mục '{category}' không tồn tại trong hệ thống!"}), 400

    user = get_current_user() or session['user']
    current_budgets = dict(user.get('category_budgets') or user.get('category_limits') or {})
    current_budgets[category] = new_limit
    updated_user = update_user_field(user['id'], 'category_budgets', current_budgets)
    session['user'] = _compact_session_user(updated_user) if updated_user else session['user']
    session.pop('custom_budget_limits', None)
    session.modified = True

    log_action(
        actor=user.get('username', 'user'),
        action="Điều chỉnh hạn mức danh mục",
        target=category,
        result="Success",
        details=f"Cập nhật trần ngân sách '{category}' thành {new_limit:,.0f} VNĐ"
    )
    return jsonify({"success": True, "message": f"Đã cập nhật hạn mức danh mục '{category}' thành {new_limit:,.0f}đ!"})

# ==========================================================================
# 5e. Notifications (Thông báo động theo dữ liệu thực của từng người dùng)
# ==========================================================================
@app.route('/notifications')
@login_required
def notifications():
    user = get_current_user() or session['user']
    enriched_txns, health_data = get_financial_data()
    notifications_data = []
    nid = 1

    for b in health_data.get('category_budgets', []):
        if b.get('status') == 'danger':
            notifications_data.append({
                "id": nid,
                "type": "alert",
                "icon": "fa-triangle-exclamation",
                "color": "#EF4444",
                "bg": "rgba(239, 68, 68, 0.12)",
                "title": "Cảnh báo vượt ngân sách (Đỏ)",
                "body": f"Danh mục '{b['category']}' đã chi {b['spent']:,.0f}đ / {b['limit']:,.0f}đ (đạt {b['percentage']:.1f}% hạn mức, vượt trần {b['overspent']:,.0f}đ).",
                "time": "Mới cập nhật",
                "unread": True
            })
            nid += 1
        elif b.get('status') == 'warning':
            notifications_data.append({
                "id": nid,
                "type": "reminder",
                "icon": "fa-gauge-high",
                "color": "#F59E0B",
                "bg": "rgba(245, 158, 11, 0.12)",
                "title": "Cảnh báo sắp chạm trần (Vàng)",
                "body": f"Danh mục '{b['category']}' đã đạt {b['percentage']:.1f}% hạn mức ({b['spent']:,.0f}đ / {b['limit']:,.0f}đ, còn lại {b['remaining']:,.0f}đ).",
                "time": "Mới cập nhật",
                "unread": True
            })
            nid += 1

    latest_inflow = next((t for t in enriched_txns if t.get('type') == 'INFLOW'), None)
    if latest_inflow:
        notifications_data.append({
            "id": nid,
            "type": "inflow",
            "icon": "fa-circle-arrow-down",
            "color": "#10B981",
            "bg": "rgba(16, 185, 129, 0.12)",
            "title": f"Biến động số dư +{float(latest_inflow.get('amount') or 0):,.0f}đ",
            "body": f"Tài khoản {latest_inflow.get('bank', 'Ngân hàng')} nhận tiền: {latest_inflow.get('description', '')}.",
            "time": str(latest_inflow.get('timestamp') or '')[:16],
            "unread": False
        })
        nid += 1

    goals_info = health_data.get('savings_goals') or []
    ru = health_data.get('round_up') or {}
    if goals_info or ru.get('monthly_round_up_total', 0) > 0:
        g0 = goals_info[0] if goals_info else None
        g_txt = f"Mục tiêu '{g0['name']}' đạt {g0.get('percentage', 0):.1f}% ({g0.get('current_amount', 0):,.0f}đ / {g0.get('target_amount', 0):,.0f}đ). " if g0 else ""
        ru_txt = f"Heo đất làm tròn {ru.get('transactions_count', 0)} giao dịch đã gom {ru.get('monthly_round_up_total', 0):,.0f}đ tiền lẻ!"
        notifications_data.append({
            "id": nid,
            "type": "goal",
            "icon": "fa-bullseye",
            "color": "#E8632A",
            "bg": "rgba(232, 99, 42, 0.12)",
            "title": "Tiến độ mục tiêu & Heo đất làm tròn",
            "body": (g_txt + ru_txt).strip(),
            "time": "Hôm nay",
            "unread": False
        })

    return render_template('notifications.html', user=user, notifications=notifications_data)

# ==========================================================================
# 5f. Reports (Báo cáo thu chi đơn giản)
# ==========================================================================
@app.route('/reports')
@login_required
def reports():
    return redirect(url_for('analytics'))

# ==========================================================================
# 6. Analytics
# ==========================================================================
@app.route('/analytics')
@login_required
def analytics():
    enriched_txns, health_data = get_financial_data()
    latest_ts = enriched_txns[0].get('timestamp', '') if enriched_txns else ''
    current_month_label = f"Tháng {latest_ts[5:7]}/{latest_ts[0:4]}" if len(latest_ts) >= 7 else f"Tháng {datetime.now().strftime('%m/%Y')}"
    return render_template('analytics.html',
        user=get_current_user() or session['user'],
        transactions=enriched_txns,
        health=health_data,
        current_month_label=current_month_label,
    )
# ==========================================================================
# CREDIT SCORING & WHAT-IF LOAN  (TECH-09)
# ==========================================================================
@app.route('/credit', methods=['GET'])
@login_required
def credit():
    user = get_current_user() or session['user']
    transactions, health_data = get_financial_data()
    accounts = _load_credit_accounts(user)
    profile = compute_credit_profile(
        user=user,
        transactions=transactions,
        health_data=health_data,
        credit_accounts=accounts,
    )
    return render_template('credit.html', user=user, profile=profile)


@app.route('/api/credit/cards', methods=['POST'])
@login_required
def api_credit_cards():
    """Thêm mới (không có 'id') hoặc cập nhật (có 'id') thẻ tín dụng / khoản trả góp."""
    user = get_current_user() or session['user']
    data = request.get_json(silent=True) or {}

    name = str(data.get('name') or '').strip()
    acc_type = str(data.get('type') or 'CREDIT_CARD').upper()
    card_id = str(data.get('id') or '').strip()

    def _int(key, default=None):
        val = _parse_vnd_amount(data.get(key), default)
        return val

    credit_limit = _int('limit')
    current_debt = _int('debt', 0)
    try:
        apr = float(data.get('apr') if data.get('apr') not in (None, '') else 30)
    except (TypeError, ValueError):
        apr = -1
    due_day = _int('due_day', 1)
    statement_day = _int('statement_day', None)

    # --- Kiểm tra dữ liệu đầu vào ---
    if not name or len(name) > 200:
        return jsonify({"success": False, "message": "Vui lòng nhập tên thẻ (tối đa 200 ký tự)."}), 400
    if acc_type not in ('CREDIT_CARD', 'INSTALLMENT'):
        return jsonify({"success": False, "message": "Loại tài khoản không hợp lệ."}), 400
    if credit_limit is None or credit_limit <= 0 or credit_limit > 10_000_000_000:
        return jsonify({"success": False, "message": "Hạn mức phải lớn hơn 0."}), 400
    if current_debt is None or current_debt < 0 or current_debt > 10_000_000_000:
        return jsonify({"success": False, "message": "Dư nợ không hợp lệ."}), 400
    if apr < 0 or apr > 100:
        return jsonify({"success": False, "message": "Lãi suất năm phải từ 0 đến 100%."}), 400
    if due_day is None or not 1 <= due_day <= 31:
        return jsonify({"success": False, "message": "Ngày đến hạn phải từ 1 đến 31."}), 400
    if statement_day is not None and not 1 <= statement_day <= 31:
        return jsonify({"success": False, "message": "Ngày sao kê phải từ 1 đến 31."}), 400

    # Điểm TRƯỚC khi thay đổi (để UI hiện "điểm tụt/tăng")
    transactions, health_data = get_financial_data()
    before = compute_credit_profile(user, transactions, health_data, _load_credit_accounts(user))

    with session_scope() as db:
        if card_id:
            acc = db.query(CreditAccount).filter(
                CreditAccount.id == card_id,
                CreditAccount.user_id == user['id'],   # chỉ sửa thẻ của chính mình
            ).first()
            if acc is None:
                return jsonify({"success": False, "message": "Không tìm thấy thẻ cần cập nhật."}), 404
            old_debt = acc.current_debt
            acc.account_name = name
            acc.account_type = acc_type
            acc.credit_limit = credit_limit
            acc.current_debt = current_debt
            acc.apr_percent = apr
            acc.statement_day = statement_day
            acc.due_day = due_day
            action = "Cập nhật thẻ tín dụng"
            details = f"{name}: dư nợ {old_debt:,} -> {current_debt:,} VNĐ, hạn mức {credit_limit:,} VNĐ, APR {apr}%"
        else:
            card_id = f"CRD_{uuid.uuid4().hex[:16]}"
            db.add(CreditAccount(
                id=card_id, user_id=user['id'], account_name=name, account_type=acc_type,
                credit_limit=credit_limit, current_debt=current_debt, apr_percent=apr,
                statement_day=statement_day, due_day=due_day, status="ACTIVE",
            ))
            action = "Thêm thẻ tín dụng"
            details = f"{name}: dư nợ {current_debt:,} VNĐ / hạn mức {credit_limit:,} VNĐ, APR {apr}%"

    log_action(
        actor=user['username'],
        action=action,
        target=name,
        result="Success",
        details=details,
        ip=request.remote_addr or "127.0.0.1",
    )

    after = compute_credit_profile(user, transactions, health_data, _load_credit_accounts(user))
    return jsonify({
        "success": True,
        "message": "Đã lưu thẻ tín dụng.",
        "id": card_id,
        "score_before": before['score'],
        "score_after": after['score'],
        "grade_after": after['grade'],
        "dti_after": after['dti_ratio'],
    })


@app.route('/api/credit/cards/<card_id>', methods=['DELETE'])
@login_required
def api_delete_credit_card(card_id):
    """Đóng/xóa thẻ tín dụng hoặc khoản trả góp thuộc chính người dùng."""
    user = get_current_user() or session['user']
    with session_scope() as db:
        acc = db.query(CreditAccount).filter(
            CreditAccount.id == str(card_id),
            CreditAccount.user_id == user['id'],
            CreditAccount.status == "ACTIVE",
        ).first()
        if acc is None:
            return jsonify({"success": False, "message": "Không tìm thấy thẻ cần xóa."}), 404
        card_name = acc.account_name
        acc.status = "CLOSED"

    log_action(
        actor=user['username'],
        action="Xóa/Đóng thẻ tín dụng",
        target=card_name,
        result="Success",
        details=f"Đã đóng tài khoản tín dụng {card_name} ({card_id})",
    )
    return jsonify({"success": True, "message": f"Đã đóng thẻ '{card_name}' thành công!"})


@app.route('/api/credit/simulate', methods=['POST'])
@login_required
def api_credit_simulate():
    """What-If khoản vay: chỉ tính thử, KHÔNG lưu gì vào database."""
    user = get_current_user() or session['user']
    data = request.get_json(silent=True) or {}

    principal = _parse_vnd_amount(data.get('principal'))
    try:
        months = int(data.get('months'))
        rate = float(data.get('rate'))
    except (TypeError, ValueError):
        return jsonify({"success": False, "message": "Kỳ hạn hoặc lãi suất không hợp lệ."}), 400

    if principal is None or principal <= 0 or principal > 10_000_000_000:
        return jsonify({"success": False, "message": "Số tiền vay phải lớn hơn 0."}), 400
    if not 1 <= months <= 120:
        return jsonify({"success": False, "message": "Kỳ hạn phải từ 1 đến 120 tháng."}), 400
    if not 0 <= rate <= 100:
        return jsonify({"success": False, "message": "Lãi suất phải từ 0 đến 100%/năm."}), 400

    transactions, health_data = get_financial_data()
    accounts = _load_credit_accounts(user)
    profile = compute_credit_profile(user, transactions, health_data, accounts)

    try:
        result = simulate_loan(
            principal=principal,
            months=months,
            annual_rate=rate,
            monthly_income=user.get('monthly_income') or 0,
            existing_monthly_debt=monthly_debt_obligation(accounts),
            budget_ratio=user.get('budget_ratio'),
            avg_needs=profile['avg_needs'],
            avg_wants=profile['avg_wants'],
        )
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400

    return jsonify({"success": True, "result": result})



# ==========================================================================
# 7. Goals
# ==========================================================================
PIS_PENDING_PAYMENTS = {}

PIS_MAX_OTP_ATTEMPTS = 5

PIS_PAYMENT_LOCK = Lock()
@app.route('/api/pis/create', methods=['POST'])
@login_required
def api_pis_create():

    # 1. Kiểm tra đăng nhập & trạng thái người dùng (đã xác thực bởi @login_required)
    if 'user' not in session:
        return jsonify({
            "success": False,
            "message": "Bạn chưa đăng nhập."
        }), 401

    # 2. Nhận dữ liệu từ giao diện
    data = request.get_json(silent=True) or {}

    method = data.get("method")
    wallet_id = data.get("wallet_id")
    goal_id = data.get("goal_id")

    user_id = session["user"]["id"]

    with session_scope() as db:

        # 3. Lấy thông tin người dùng
        user = db.query(User).filter_by(
            id=user_id,
            status="active"
        ).first()

        if not user:
            return jsonify({
                "success": False,
                "message": "Tài khoản không hợp lệ."
            }), 403

        # 4. Kiểm tra tài khoản nguồn
        wallet = db.query(Wallet).filter_by(
            id=wallet_id,
            user_id=user_id
        ).first()

        if not wallet:
            return jsonify({
                "success": False,
                "message": "Không tìm thấy tài khoản nguồn."
            }), 404

        # 5. Kiểm tra hũ mục tiêu
        goal = db.query(SavingsGoal).filter_by(
            id=goal_id,
            user_id=user_id
        ).first()

        if not goal:
            return jsonify({
                "success": False,
                "message": "Không tìm thấy hũ mục tiêu."
            }), 404

        # 6. Kiểm tra kết nối ngân hàng
        if (
            wallet.wallet_type != "BANK"
            or wallet.connection_status != "CONNECTED"
        ):
            return jsonify({
                "success": False,
                "message": "Tài khoản chưa kết nối Open Banking."
            }), 400

        # 7. Kiểm tra Consent
        consent = db.query(BankConsent).filter_by(
            consent_id=wallet.consent_id,
            user_id=user_id
        ).first()

        if not consent:
            return jsonify({
                "success": False,
                "message": "Không tìm thấy Consent ngân hàng."
            }), 403

        consent_data = {
            "status": consent.status,
            "scopes": json.loads(consent.scopes or "[]")
        }

        if not has_pis_permission(consent_data):
            return jsonify({
                "success": False,
                "message": "Chưa được cấp quyền thanh toán PIS."
            }), 403

        # 8. Kiểm tra thời hạn Consent
        if (
            not consent.expires_at
            or consent.expires_at[:10]
            < datetime.now().strftime("%Y-%m-%d")
        ):
            return jsonify({
                "success": False,
                "message": "Consent ngân hàng đã hết hạn."
            }), 403

        # 9. Tính số tiền tiết kiệm
        source_txn_id = None
        if method == "auto_save":
            try:
                amount = calculate_auto_save(user.monthly_income)
            except (ValueError, TypeError) as exc:
                return jsonify({"success": False, "message": str(exc)}), 400

        elif method == "round_up":
            latest_transaction = db.query(Transaction).filter(
                Transaction.wallet_id == wallet.id,
                Transaction.type == "OUTFLOW",
                Transaction.source != "PIS_SAVINGS"
            ).order_by(
                Transaction.timestamp.desc()
            ).first()

            if not latest_transaction:
                return jsonify({
                    "success": False,
                    "message": "Chưa có giao dịch chi tiêu."
                }), 400

            # Chặn làm tròn lặp lại trên cùng 1 giao dịch đã làm tròn trước đó
            already_rounded = db.query(Transaction).filter(
                Transaction.wallet_id == wallet.id,
                Transaction.source == "PIS_SAVINGS",
                Transaction.description.like(f"%[RU:{latest_transaction.id}]%"),
            ).first()
            if already_rounded:
                return jsonify({
                    "success": False,
                    "message": "Giao dịch gần nhất đã được trích tiền lẻ làm tròn trước đó!"
                }), 400

            source_txn_id = latest_transaction.id
            step = user.round_up_step if user.round_up_step in (10000, 50000) else 10000
            try:
                amount = calculate_round_up(latest_transaction.amount, step)
            except (ValueError, TypeError) as exc:
                return jsonify({"success": False, "message": str(exc)}), 400

        else:
            return jsonify({
                "success": False,
                "message": "Phương thức tiết kiệm không hợp lệ."
            }), 400

        # 10. Kiểm tra số tiền
        if amount <= 0:
            return jsonify({
                "success": False,
                "message": "Không có số tiền cần tiết kiệm."
            }), 400

        # 11. Kiểm tra số dư
        if wallet.current_balance < amount:
            return jsonify({
                "success": False,
                "message": "Số dư tài khoản không đủ."
            }), 400

        # 12. Tạo mã thanh toán
        payment_id = uuid.uuid4().hex

        # 13. Sinh SmartOTP 6 số
        otp = f"{secrets.randbelow(1000000):06d}"

        # 14. Lưu lệnh chờ xác thực (có khóa luồng & tự dọn lệnh quá hạn)
        now_ts = time.time()
        with PIS_PAYMENT_LOCK:
            for k in list(PIS_PENDING_PAYMENTS.keys()):
                if now_ts - PIS_PENDING_PAYMENTS[k].get("created_at", 0) > OTP_EXPIRE_SECONDS * 2:
                    PIS_PENDING_PAYMENTS.pop(k, None)
            PIS_PENDING_PAYMENTS[payment_id] = {
                "user_id": user_id,
                "wallet_id": wallet_id,
                "goal_id": goal_id,
                "method": method,
                "source_txn_id": source_txn_id,
                "amount": amount,
                "otp": otp,
                "created_at": now_ts,
                "attempts": 0,
                "status": "PENDING"
            }

        sandbox_mode = bool(load_system_settings().get("open_banking_sandbox", True))
        if app.debug or sandbox_mode:
            print(f"[PIS SANDBOX] SmartOTP: {otp}")

        # 15. Trả kết quả về giao diện
        resp_payload = {
            "success": True,
            "payment_id": payment_id,
            "amount": amount,
            "wallet_name": wallet.wallet_name,
            "goal_name": goal.goal_name,
            "expires_in": OTP_EXPIRE_SECONDS,
            "message": "Vui lòng xác thực SmartOTP."
        }
        if sandbox_mode:
            resp_payload["sandbox_otp_hint"] = otp
        return jsonify(resp_payload)

@app.route('/api/pis/confirm', methods=['POST'])
@login_required
def api_pis_confirm():

    # 1. Kiểm tra đăng nhập & trạng thái người dùng (đã xác thực bởi @login_required)
    if 'user' not in session:
        return jsonify({
            "success": False,
            "message": "Bạn chưa đăng nhập."
        }), 401

    user_id = session["user"]["id"]

    # 2. Nhận dữ liệu từ giao diện
    data = request.get_json(silent=True) or {}

    payment_id = data.get("payment_id")
    input_otp = str(data.get("otp", "")).strip()

    # 3. Kiểm tra định dạng OTP
    if not re.fullmatch(r"[0-9]{6}", input_otp):
        return jsonify({
            "success": False,
            "message": "Vui lòng nhập OTP gồm 6 chữ số."
        }), 400

    with PIS_PAYMENT_LOCK:

        # 4. Lấy lệnh thanh toán
        payment = PIS_PENDING_PAYMENTS.get(payment_id)

        if not payment:
            return jsonify({
                "success": False,
                "message": "Không tìm thấy lệnh thanh toán."
            }), 404

        # 5. Kiểm tra quyền sở hữu
        if payment["user_id"] != user_id:
            return jsonify({
                "success": False,
                "message": "Bạn không có quyền xác nhận lệnh này."
            }), 403

        # 6. Kiểm tra trạng thái lệnh
        if payment["status"] != "PENDING":
            return jsonify({
                "success": False,
                "message": "Lệnh không còn hiệu lực."
            }), 400

        # 7. Kiểm tra số lần nhập OTP
        if payment["attempts"] >= PIS_MAX_OTP_ATTEMPTS:
            payment["status"] = "LOCKED"

            return jsonify({
                "success": False,
                "message": "Bạn đã nhập sai OTP quá nhiều lần."
            }), 400

        # 8. Kiểm tra thời hạn OTP
        if time.time() - payment["created_at"] >= OTP_EXPIRE_SECONDS:

            payment["status"] = "EXPIRED"

            return jsonify({
                "success": False,
                "message": "SmartOTP đã hết hạn."
            }), 400

        # 9. Xác thực OTP bằng OTP Service có sẵn
        result = verify_otp(
            payment["otp"],
            payment["created_at"],
            input_otp
        )

        if not result["valid"]:

            payment["attempts"] += 1

            if payment["attempts"] >= PIS_MAX_OTP_ATTEMPTS:
                payment["status"] = "LOCKED"

            return jsonify({
                "success": False,
                "message": result["reason"]
            }), 400

        # 10. Thực hiện giao dịch SQL
        try:

            with session_scope() as db:

                # Khóa ghi SQLite trong khi xử lý
                db.execute(text("BEGIN IMMEDIATE"))

                user = db.query(User).filter_by(
                    id=user_id,
                    status="active"
                ).first()

                wallet = db.query(Wallet).filter_by(
                    id=payment["wallet_id"],
                    user_id=user_id
                ).first()

                goal = db.query(SavingsGoal).filter_by(
                    id=payment["goal_id"],
                    user_id=user_id
                ).first()

                if not user or not wallet or not goal:
                    return jsonify({
                        "success": False,
                        "message": "Thông tin giao dịch không hợp lệ."
                    }), 404

                # Kiểm tra lại kết nối ngân hàng
                if (
                    wallet.wallet_type != "BANK"
                    or wallet.connection_status != "CONNECTED"
                ):
                    return jsonify({
                        "success": False,
                        "message": "Tài khoản chưa kết nối Open Banking."
                    }), 400

                # Kiểm tra lại Consent
                consent = db.query(BankConsent).filter_by(
                    consent_id=wallet.consent_id,
                    user_id=user_id
                ).first()

                if not consent:
                    return jsonify({
                        "success": False,
                        "message": "Không tìm thấy Consent."
                    }), 403

                consent_data = {
                    "status": consent.status,
                    "scopes": json.loads(consent.scopes or "[]")
                }

                if not has_pis_permission(consent_data):
                    return jsonify({
                        "success": False,
                        "message": "Quyền thanh toán PIS không hợp lệ."
                    }), 403

                if (
                    not consent.expires_at
                    or consent.expires_at[:10]
                    < datetime.now().strftime("%Y-%m-%d")
                ):
                    return jsonify({
                        "success": False,
                        "message": "Consent ngân hàng đã hết hạn."
                    }), 403

                amount = payment["amount"]

                # Kiểm tra giao dịch đã tồn tại chưa
                existing = db.query(Transaction).filter_by(
                    id=f"PIS_{payment_id}"
                ).first()

                if existing:
                    return jsonify({
                        "success": False,
                        "message": "Giao dịch đã được thực hiện."
                    }), 409

                # Kiểm tra lại số dư
                if wallet.current_balance < amount:
                    return jsonify({
                        "success": False,
                        "message": "Số dư tài khoản không đủ."
                    }), 400

                # 11. Trừ tiền tài khoản nguồn
                wallet.current_balance -= amount

                # 12. Cộng tiền vào hũ mục tiêu
                goal.current_amount += amount

                timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                wallet.updated_at = datetime.now().isoformat(timespec="seconds")

                sav_cat = db.query(Category).filter(Category.category_name == "Tiết kiệm & Tích sản").first()
                ru_tag = f" [RU:{payment['source_txn_id']}]" if payment.get("source_txn_id") else ""

                # 13. Ghi bảng transactions
                transaction = Transaction(
                    id=f"PIS_{payment_id}",
                    wallet_id=wallet.id,
                    category_id=sav_cat.id if sav_cat else None,
                    timestamp=timestamp,
                    type="OUTFLOW",
                    amount=amount,
                    description=f"Auto-Save vào hũ {goal.goal_name}{ru_tag}",
                    source="PIS_SAVINGS",
                    reference_code=payment_id
                )

                db.add(transaction)

                # 14. Ghi bảng audit_logs
                audit = AuditLog(
                    id=f"LOG_{uuid.uuid4().hex}",
                    user_id=user_id,
                    actor_name=user.username,
                    action="Open Banking PIS Auto-Save",
                    target=payment_id,
                    result="Success",
                    details=(
                        f"Xác thực SmartOTP thành công. "
                        f"Tiết kiệm {amount:,}đ "
                        f"vào hũ {goal.goal_name}"
                    ),
                    ip=request.remote_addr or "127.0.0.1",
                    timestamp=timestamp
                )

                db.add(audit)

                new_balance = wallet.current_balance
                new_goal_amount = goal.current_amount

            # 15. Đánh dấu lệnh hoàn thành sau khi SQL commit & làm mới session
            payment["status"] = "SUCCESS"
            payment.pop("otp", None)
            refreshed = get_user_by_id(user_id)
            if refreshed:
                session['user'] = _compact_session_user(sanitize_user(refreshed))
                session['user_wallets'] = refreshed.get('wallets', [])
                session.modified = True

            return jsonify({
                "success": True,
                "message": "Tiết kiệm thành công!",
                "amount": amount,
                "wallet_balance": new_balance,
                "goal_amount": new_goal_amount
            })

        except Exception:

            app.logger.exception("PIS transaction failed")

            return jsonify({
                "success": False,
                "message": "Giao dịch thất bại. Vui lòng thử lại."
            }), 500


@app.route('/goals')
@login_required
def goals():
    user = get_current_user() or session['user']
    _, health_data = get_financial_data()
    # Dùng danh sách mục tiêu đã tính ai_forecast động từ health_data
    savings_goals = health_data.get('savings_goals') or user.get('savings_goals') or []
    for g in savings_goals:
        c = g.get('current', g.get('current_amount', 0))
        t = g.get('target', g.get('target_amount', 1))
        g['current'] = c
        g['current_amount'] = c
        g['target'] = t
        g['target_amount'] = t
        g['icon'] = str(g.get('icon', 'bullseye')).replace('fa-', '')
    return render_template('goals.html', user=user, goals=savings_goals, health=health_data)

# ==========================================================================
# 8. Profile
# ==========================================================================
@app.route('/profile')
@login_required
def profile():
    user = get_current_user() or session['user']
    providers = get_available_banks(user_consents=user.get('consents', []))
    min_pwd_len = max(4, int(load_system_settings().get('min_password_length', 6) or 6))
    return render_template('profile.html', user=user, providers=providers, min_pwd_len=min_pwd_len)

@app.route('/api/profile/update', methods=['POST'])
@login_required
def api_profile_update():
    user = get_current_user() or session['user']
    user_id = user['id']
    data = request.get_json(silent=True) or {}
    
    full_name = str(data.get('full_name') or '').strip()
    email = str(data.get('email') or '').strip().lower()
    phone_provided = 'phone' in data
    phone = str(data.get('phone') or '').strip()
    occ_provided = 'occupation' in data
    occupation = str(data.get('occupation') or '').strip()

    if email and ('@' not in email or '.' not in email.split('@')[-1]):
        return jsonify({"status": "error", "message": "Địa chỉ email không hợp lệ!"}), 400

    # Kiểm tra trùng email/SĐT với người dùng khác trước khi ghi DB
    with SessionLocal() as db:
        if email:
            dup_email = db.query(User.id).filter(User.email.ilike(email), User.id != user_id).first()
            if dup_email:
                return jsonify({"status": "error", "message": "Email này đã được tài khoản khác sử dụng!"}), 400
        if phone:
            dup_phone = db.query(User.id).filter(User.phone == phone, User.id != user_id).first()
            if dup_phone:
                return jsonify({"status": "error", "message": "Số điện thoại này đã được tài khoản khác sử dụng!"}), 400

    updates = {}
    if full_name:
        updates['full_name'] = full_name
    if email:
        updates['email'] = email
    if phone_provided:
        updates['phone'] = phone or None
    if occ_provided:
        updates['occupation'] = occupation or "Cá nhân"

    if 'monthly_income' in data and str(data.get('monthly_income')).strip() != '':
        parsed_income = _parse_vnd_amount(data.get('monthly_income'))
        if parsed_income is None or parsed_income <= 0:
            return jsonify({"status": "error", "message": "Thu nhập hàng tháng phải lớn hơn 0đ!"}), 400
        updates['monthly_income'] = int(parsed_income)

    try:
        updated_user = update_user(user_id, updates)
    except Exception as e:
        return jsonify({"status": "error", "message": f"Không thể cập nhật hồ sơ: {str(e)}"}), 400

    if updated_user:
        sanitized = sanitize_user(updated_user)
        session['user'] = _compact_session_user(sanitized)
        log_action(
            actor=user['username'],
            action="Cập nhật thông tin cá nhân",
            target="Hồ sơ người dùng",
            result="Success",
            details=f"Cập nhật: {list(updates.keys())}"
        )
        return jsonify({"status": "success", "message": "Cập nhật thông tin thành công!", "user": sanitized})
    return jsonify({"status": "error", "message": "Không thể cập nhật hồ sơ!"}), 400

@app.route('/api/profile/change-password', methods=['POST'])
@login_required
def api_profile_change_password():
    user = get_current_user() or session['user']
    user_id = user['id']
    data = request.get_json(silent=True) or {}

    old_password = str(data.get('old_password') or '').strip()
    new_password = str(data.get('new_password') or '').strip()
    min_len = max(4, int(load_system_settings().get('min_password_length', 6) or 6))

    if not new_password or len(new_password) < min_len:
        return jsonify({"status": "error", "message": f"Mật khẩu mới phải có ít nhất {min_len} ký tự!"}), 400

    matched = get_user_by_id(user_id)
    if not matched:
        return jsonify({"status": "error", "message": "Người dùng không tồn tại!"}), 404
    auth_check = authenticate_user(user.get("username"), old_password, log_event=False)
    if not auth_check.get("success"):
        return jsonify({"status": "error", "message": "Mật khẩu hiện tại không chính xác!"}), 400

    reset_user_password(user_id, new_password, log_event=False)
    log_action(
        actor=user['username'],
        action="Đổi mật khẩu tài khoản",
        target="Bảo mật",
        result="Success",
        details="Mật khẩu tài khoản đã được thay đổi thành công"
    )
    return jsonify({"status": "success", "message": "Đổi mật khẩu thành công!"})

# ==========================================================================
# 9. API Routes
# ==========================================================================
@app.route('/api/sync-bank', methods=['POST'])
@login_required
def api_sync_bank():
    """Đồng bộ giao dịch và số dư tài khoản ngân hàng liên kết qua Open API v2.1 (bắt buộc có Consent ACTIVE)."""
    data = request.get_json(silent=True) or {}
    bank_query = str(data.get('bank') or data.get('bank_id') or '').strip()
    if not bank_query:
        return jsonify({"status": "error", "success": False, "message": "Vui lòng chọn ngân hàng cần đồng bộ!"}), 400
    bank_query_lower = bank_query.lower()
    user = get_current_user()
    user_id = user['id']

    consents = user.get('consents', [])
    consent_by_id = {c.get('consent_id'): c for c in consents if c.get('consent_id')}

    wallets = user.get('wallets', [])
    target_wallet = None
    for w in wallets:
        if (
            bank_query_lower == str(w.get('id', '')).lower()
            or bank_query_lower == str(w.get('bank_id', '') or w.get('provider_code', '')).lower()
            or bank_query_lower in str(w.get('name', '')).lower()
            or bank_query_lower in str(w.get('provider', '')).lower()
        ):
            target_wallet = w
            break

    matched_consent = None
    if target_wallet and target_wallet.get('consentId'):
        matched_consent = consent_by_id.get(target_wallet.get('consentId'))
    if not matched_consent:
        matched_consent = next(
            (c for c in consents
             if str(c.get('bank_id', '')).lower() == bank_query_lower
             or bank_query_lower in str(c.get('bank_name', '')).lower()),
            None,
        )

    # Tuân thủ NĐ 13 / TT 64: tuyệt đối không tự tạo consent hoặc đồng bộ khi consent bị thu hồi/chưa cấp
    if not matched_consent or matched_consent.get('status') != 'ACTIVE':
        return jsonify({
            "status": "error",
            "success": False,
            "message": "Chưa có ủy quyền Open Banking đang hoạt động cho ngân hàng này (hoặc đã bị thu hồi). Vui lòng kết nối hoặc cấp lại quyền trước!"
        }), 403

    scopes = matched_consent.get('scopes') or []
    has_read = ("read_balance" in scopes or "read_transactions" in scopes) if isinstance(scopes, list) else bool(scopes.get("read_balance") or scopes.get("read_transactions"))
    if not has_read:
        return jsonify({
            "status": "error",
            "success": False,
            "message": "Ủy quyền hiện không bật phạm vi đọc số dư hoặc giao dịch!"
        }), 403

    if not target_wallet:
        target_wallet = next((w for w in wallets if w.get('consentId') == matched_consent.get('consent_id')), None)

    if not target_wallet:
        return jsonify({"status": "error", "success": False, "message": "Không tìm thấy ví liên kết cho ngân hàng này!"}), 404

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    target_wallet['lastSyncedAt'] = now_str
    target_wallet['updatedAt'] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    update_user_field(user_id, 'wallets', wallets)
    refreshed = get_user_by_id(user_id)
    if refreshed:
        session['user'] = _compact_session_user(sanitize_user(refreshed))
        session['user_wallets'] = refreshed.get('wallets', [])
        session.modified = True

    bank_display = target_wallet.get('provider') or matched_consent.get('bank_name') or target_wallet.get('name')
    log_action(
        actor=user['username'],
        action="Đồng bộ Open Banking AIS",
        target=bank_display,
        result="Success",
        details=f"Cập nhật số dư và lịch sử giao dịch mới nhất qua Open API v2.1 (Thông tư 64/2024/TT-NHNN). Số dư: {target_wallet.get('currentBalance', 0):,.0f}đ"
    )
    return jsonify({
        "status": "success",
        "success": True,
        "bank": bank_display,
        "wallet_id": target_wallet.get('id'),
        "new_transactions": 0,
        "current_balance": target_wallet.get('currentBalance', 0),
        "last_synced": now_str,
        "message": f"Đã đồng bộ dữ liệu mới nhất từ {bank_display}!"
    })

@app.route('/api/open-banking/connect', methods=['POST'])
@login_required
def api_open_banking_connect():
    """
    Quy trình kết nối Open Banking API & Ví điện tử đầy đủ chuẩn Nghị định 13.
    """
    data = request.get_json(silent=True) or {}
    bank_id = str(data.get('bank_id') or 'VCB').strip()
    account_no = str(data.get('account_no') or '').strip()
    custom_balance = None
    raw_bal = data.get('initialBalance')
    if raw_bal is not None and str(raw_bal).strip() != '':
        parsed_bal = _parse_vnd_amount(raw_bal)
        if parsed_bal is not None and parsed_bal >= 0:
            custom_balance = parsed_bal
        
    scopes = data.get('scopes', {})
    consent_confirmed = bool(data.get('consent_confirmed', False))

    if not consent_confirmed:
        return jsonify({
            "success": False,
            "status": "error",
            "message": "Bạn cần cam kết hiểu rõ và đồng ý chia sẻ dữ liệu theo Nghị định 13/2023/NĐ-CP để hoàn tất liên kết!",
            "error": "Bạn cần cam kết hiểu rõ và đồng ý chia sẻ dữ liệu theo Nghị định 13/2023/NĐ-CP để hoàn tất liên kết!"
        }), 400

    result = simulate_bank_connection(
        bank_id=bank_id,
        account_no=account_no,
        custom_balance=custom_balance,
        scopes=scopes,
        consent_confirmed=consent_confirmed
    )

    if not result.get('success'):
        msg = result.get('message', 'Lỗi liên kết')
        return jsonify({"success": False, "status": "error", "message": msg, "error": msg}), 400

    user = get_current_user()
    user_id = user['id']

    new_consent = result['consent']
    new_bank_code = str(new_consent.get('bank_id') or '').upper()
    existing_consents = [
        c for c in user.get('consents', [])
        if str(c.get('bank_id') or c.get('provider_code') or '').upper() != new_bank_code
    ]
    updated_consents = [new_consent] + existing_consents

    new_wallet = result['wallet']
    # Chỉ thay thế ví cũ cùng ngân hàng/provider_code; GIỮ NGUYÊN toàn bộ các ví khác!
    existing_wallets = []
    for w in user.get('wallets', []):
        w_code = str(w.get('bank_id') or w.get('provider_code') or '').upper()
        same_bank = bool(new_bank_code and w_code and w_code == new_bank_code)
        same_id = (w.get('id') == new_wallet['id'])
        if not same_bank and not same_id:
            existing_wallets.append(w)
    updated_wallets = [new_wallet] + existing_wallets

    try:
        updated_user = update_user(user_id, {
            "consents": updated_consents,
            "wallets": updated_wallets
        })
    except Exception as e:
        return jsonify({"success": False, "status": "error", "message": f"Lỗi lưu liên kết ngân hàng: {str(e)}", "error": str(e)}), 400

    refreshed = sanitize_user(updated_user) if updated_user else get_current_user()
    session['user'] = _compact_session_user(refreshed)
    session['user_wallets'] = refreshed.get('wallets', [])
    session.modified = True

    log_action(
        actor=user['username'],
        action="Liên kết Open Banking thành công",
        target=f"{new_consent['bank_name']} ({new_consent.get('account_no_masked') or ''})",
        result="Success",
        details=f"Cấp quyền AIS 90 ngày theo Nghị định 13/2023/NĐ-CP & Thông tư 64/2024/TT-NHNN. ID: {new_consent['consent_id']}"
    )

    return jsonify({
        "success": True,
        "status": "success",
        "message": f"Liên kết thành công với {new_consent['bank_name']}!",
        "bank_name": new_consent['bank_name'],
        "consent": new_consent,
        "wallet": next((w for w in refreshed.get('wallets', []) if str(w.get('provider_code') or '').upper() == new_bank_code), new_wallet),
        "wallets": refreshed.get('wallets', []),
        "user": refreshed
    })

# ==========================================================================
# 10b. Open Banking Bank Sync & Webhook Simulation (Demo Flow)
# ==========================================================================

@app.route('/api/open-banking/simulate-transaction', methods=['POST'])
@login_required
def api_simulate_bank_transaction():
    """
    Luồng Demo: Mô phỏng phát sinh giao dịch mới từ ngân hàng (Webhook Event).
    """
    data = request.get_json(silent=True) or {}
    bank_name = str(data.get('bank') or 'Vietcombank').strip()
    amount = _parse_vnd_amount(data.get('amount', 45000), default=0)
    if not amount or amount <= 0:
        return jsonify({"success": False, "status": "error", "message": "Số tiền giao dịch phải lớn hơn 0!"}), 400

    txn_type = str(data.get('type') or 'OUTFLOW').strip().upper()
    if txn_type not in ('INFLOW', 'OUTFLOW'):
        return jsonify({"success": False, "status": "error", "message": "Loại giao dịch phải là INFLOW hoặc OUTFLOW!"}), 400

    description = str(data.get('description') or 'Cà phê Highlands').strip()
    user = get_current_user()
    user_id = user['id']

    cat_result = categorize_transaction(description, txn_type=txn_type)

    bank_prefix = "VCB"
    if "techcom" in bank_name.lower() or bank_name.upper() == "TCB":
        bank_prefix = "TCB"
    elif "mb" in bank_name.lower():
        bank_prefix = "MBB"
    elif "vietin" in bank_name.lower() or bank_name.upper() == "CTG":
        bank_prefix = "CTG"
    elif "momo" in bank_name.lower():
        bank_prefix = "MOMO"

    now_dt = datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    now_iso = now_dt.isoformat(timespec="seconds")
    ref_code = f"{bank_prefix}.{now_dt.strftime('%Y%m%d%H%M%S')}.{secrets.token_hex(3)}"

    updated_balance = None
    saved_wallet_id = None
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        user_wallets = db.query(Wallet).filter(
            Wallet.user_id == user_id,
            Wallet.connection_status != "ARCHIVED",
        ).all()

        target_wallet = None
        for w in user_wallets:
            if (
                bank_name.lower() in (w.wallet_name or '').lower()
                or bank_prefix.upper() == str(w.provider_code or '').upper()
            ):
                target_wallet = w
                break
        if target_wallet is None and user_wallets:
            target_wallet = user_wallets[0]

        cat_row = db.query(Category).filter(Category.category_name == cat_result["category"]).first()
        txn_source = "OPEN_BANKING" if (target_wallet and target_wallet.consent_id) else "MANUAL"

        txn_id = f"TXN_OB_{int(time.time()*1000000)}_{secrets.token_hex(2)}"
        db.add(Transaction(
            id=txn_id,
            wallet_id=target_wallet.id if target_wallet else None,
            category_id=cat_row.id if cat_row else None,
            timestamp=now_str,
            type=txn_type,
            amount=int(amount),
            description=description,
            source=txn_source,
            reference_code=ref_code,
        ))

        if target_wallet:
            old_bal = int(target_wallet.current_balance or 0)
            if txn_type == 'OUTFLOW':
                target_wallet.current_balance = max(0, old_bal - int(amount))
            else:
                target_wallet.current_balance = old_bal + int(amount)
            target_wallet.last_synced_at = now_dt.strftime("%Y-%m-%d %H:%M")
            target_wallet.updated_at = now_iso
            updated_balance = target_wallet.current_balance
            saved_wallet_id = target_wallet.id

        # Cộng tiền lẻ Heo đất làm tròn nếu OUTFLOW
        if txn_type == 'OUTFLOW':
            db_user_row = db.get(User, user_id)
            if db_user_row and db_user_row.round_up_enabled:
                step = int(db_user_row.round_up_step or 10000)
                if step not in (10000, 50000):
                    step = 10000
                rem = int(amount) % step
                if rem > 0:
                    db_user_row.round_up_accumulated = int(db_user_row.round_up_accumulated or 0) + (step - rem)

    new_txn = {
        "id": txn_id,
        "timestamp": now_str,
        "bank": bank_name,
        "account_number": "••• " + ref_code[-4:],
        "type": txn_type,
        "amount": int(amount),
        "description": description,
        "reference_code": ref_code,
        "category": cat_result["category"],
        "ai_category": cat_result["category"],
        "ai_bucket": cat_result["bucket"],
        "ai_confidence": cat_result["confidence_score"],
        "is_night_spending": cat_result.get("is_night_spending", False),
        "is_subscription": cat_result.get("is_subscription", False),
        "source": txn_source,
    }

    refreshed = get_user_by_id(user_id)
    if refreshed:
        session['user'] = _compact_session_user(sanitize_user(refreshed))
        session['user_wallets'] = refreshed.get('wallets', [])
        session.modified = True

    log_action(
        actor=user['username'],
        action="Webhook Open Banking: Phát sinh giao dịch mới",
        target=f"{bank_name} ({ref_code})",
        result="Success",
        details=f"{description} ({'+' if txn_type=='INFLOW' else '-'}{amount:,.0f}đ). AI tự động phân loại: {cat_result['category']} (Rổ: {cat_result['bucket']}, Tin cậy: {int(cat_result['confidence_score']*100)}%)"
    )

    bucket_labels = get_bucket_labels(user)

    return jsonify({
        "success": True,
        "status": "success",
        "message": f"Nhận diện thành công giao dịch mới từ {bank_name}!",
        "transaction": new_txn,
        "updated_wallet_balance": updated_balance,
        "wallet_id": saved_wallet_id,
        "ai_analysis": {
            "category": cat_result["category"],
            "bucket": cat_result["bucket"],
            "bucket_label": bucket_labels.get(cat_result["bucket"], bucket_labels["WANTS"]),
            "confidence_pct": int(cat_result["confidence_score"] * 100),
            "is_night_spending": cat_result.get("is_night_spending", False),
            "is_subscription": cat_result.get("is_subscription", False)
        }
    })

@app.route('/api/chat', methods=['POST'])
@login_required
def api_chat():
    data = request.get_json(silent=True) or {}
    raw_msg = data.get('message')
    user_message = str(raw_msg).strip() if raw_msg is not None else ''
    if not user_message:
        return jsonify({"reply": "Xin vui lòng nhập câu hỏi của bạn!"})
    enriched_txns, health_data = get_financial_data()
    user = get_current_user() or session.get('user', {})
    health_data['consents'] = user.get('consents', [])
    last_ocr_receipt = _get_latest_ocr_receipt_context(user, enriched_txns)
    if last_ocr_receipt:
        health_data['last_ocr_receipt'] = last_ocr_receipt
    credit_profile = _get_credit_profile_context(user, enriched_txns, health_data)
    if credit_profile:
        health_data['credit_profile'] = credit_profile

    use_llm = (
        not app.config.get('TESTING', False)
        and os.environ.get('FINLAB_CHATBOT_OFFLINE', '0') != '1'
        and ('unittest' not in sys.modules)
        and ('pytest' not in sys.modules)
    )
    ai_reply, meta = generate_chatbot_response(
        user_message,
        health_data,
        user_profile=user,
        use_llm=use_llm,
        return_meta=True,
    )

    if use_llm:
        masked_summary = ", ".join(meta.get("masked_fields") or []) or "Không phát hiện PII thô"
        audit_result = "Success" if not meta.get("fallback_reason") else f"Fallback ({meta.get('fallback_reason')})"
        log_action(
            actor=user.get('username') or user.get('id', 'user'),
            action='AI Chatbot Hybrid (Ẩn danh PII - NĐ 13)',
            target=meta.get('engine', 'rule-based-offline'),
            result=audit_result,
            details=f"Đã che: [{masked_summary}] | Prompt gửi AI: {meta.get('masked_question', '')[:120]}",
            ip=request.remote_addr or '127.0.0.1',
        )

    return jsonify({"reply": ai_reply, "meta": meta})

@app.route('/api/transactions', methods=['GET'])
@login_required
def api_transactions():
    bank_filter = request.args.get('bank', 'ALL')
    user = get_current_user() or session.get('user', {})
    raw_txns = fetch_open_banking_transactions(
        bank_filter, user_consents=user.get('consents', []), user_id=user.get('id')
    )
    custom_txns = [] if user.get('id') else (user.get('custom_transactions') or session.get('custom_transactions', []))
    all_txns = list(custom_txns) + list(raw_txns)
    enriched = process_all_transactions(all_txns)
    return jsonify({"total": len(enriched), "transactions": enriched})

# ==========================================================================
# 11. Wallet API (SQLite ACID + Kiểm soát Consent read_balance)
# ==========================================================================
def _mask_wallets_by_consent(user):
    """Ẩn số dư đối với các ví ngân hàng đã bị thu hồi quyền hoặc tắt scope read_balance."""
    consents = {c.get('consent_id'): c for c in (user.get('consents') or []) if c.get('consent_id')}
    out = []
    for w in (user.get('wallets') or []):
        wc = dict(w)
        cid = wc.get('consentId')
        if cid and cid in consents:
            c = consents[cid]
            scopes = c.get('scopes') or []
            has_bal = ("read_balance" in scopes) if isinstance(scopes, list) else bool(scopes.get("read_balance", False))
            if c.get('status') != 'ACTIVE' or not has_bal:
                wc['balanceHidden'] = True
                wc['currentBalance'] = None
                wc['current_balance'] = None
        out.append(wc)
    return out


@app.route('/api/wallets', methods=['GET'])
@login_required
def api_get_wallets():
    """Trả về danh sách ví của người dùng hiện tại từ SQLite."""
    user = get_current_user()
    wallets_list = _mask_wallets_by_consent(user)
    return jsonify({"success": True, "wallets": wallets_list})

@app.route('/api/wallets', methods=['POST'])
@login_required
def api_add_wallet():
    """Thêm ví mới vào danh sách và lưu vào SQLite."""
    data = request.get_json(silent=True) or {}
    name = str(data.get('name') or '').strip()
    if not name:
        return jsonify({"success": False, "error": "Tên ví là bắt buộc!", "message": "Tên ví là bắt buộc!"}), 400

    balance = _parse_vnd_amount(data.get('initialBalance', 0))
    if balance is None or balance < 0:
        return jsonify({"success": False, "error": "Số dư không hợp lệ hoặc âm!", "message": "Số dư không hợp lệ hoặc âm!"}), 400

    user = get_current_user()
    user_id = user['id']
    # Luôn sinh ID duy nhất server-side nếu ID gửi lên thuộc user khác
    client_id = str(data.get('id') or '').strip()
    if not client_id or not re.match(r'^[A-Za-z0-9_\-]{1,64}$', client_id):
        client_id = f"W_{uuid.uuid4().hex[:12]}"
    else:
        with SessionLocal() as db:
            conflict = db.query(Wallet).filter(Wallet.id == client_id, Wallet.user_id != user_id).first()
            if conflict:
                client_id = f"W_{uuid.uuid4().hex[:12]}"

    now_iso = time.strftime('%Y-%m-%dT%H:%M:%S')
    wallet = {
        "id": client_id,
        "name": name,
        "type": data.get('type', 'cash'),
        "provider": str(data.get('provider') or '').strip(),
        "initialBalance": int(balance),
        "currentBalance": int(balance),
        "managementMode": "manual",
        "connectionStatus": "MANUAL",
        "consentId": None,
        "note": str(data.get('note') or '').strip(),
        "createdAt": now_iso,
        "updatedAt": now_iso,
    }
    
    current_wallets = user.get('wallets', [])
    existing_ids = [w['id'] for w in current_wallets]
    if client_id in existing_ids:
        updated_wallets = [wallet if w['id'] == client_id else w for w in current_wallets]
    else:
        updated_wallets = current_wallets + [wallet]

    updated_user = update_user_field(user_id, 'wallets', updated_wallets)
    session['user'] = _compact_session_user(updated_user)
    session['user_wallets'] = updated_user.get('wallets', [])
    session.modified = True
    saved_w = next((w for w in updated_user.get('wallets', []) if w['id'] == client_id), wallet)
    return jsonify({"success": True, "wallet": saved_w, "wallets": updated_user.get('wallets', [])}), 201

@app.route('/api/wallets/<wallet_id>', methods=['PUT'])
@login_required
def api_update_wallet(wallet_id):
    """Cập nhật thông tin ví."""
    data = request.get_json(silent=True) or {}
    user = get_current_user()
    user_id = user['id']
    wallets_list = user.get('wallets', [])
    updated = None
    new_list = []
    for w in wallets_list:
        if w.get('id') == wallet_id:
            if 'name' in data:
                new_name = str(data.get('name') or '').strip()
                if not new_name:
                    return jsonify({"success": False, "error": "Tên ví không được để trống!", "message": "Tên ví không được để trống!"}), 400
                w['name'] = new_name
            if 'type' in data:
                w['type'] = data['type']
            if 'provider' in data:
                w['provider'] = str(data.get('provider') or '').strip()
            if 'note' in data:
                w['note'] = str(data.get('note') or '').strip()
            if 'currentBalance' in data:
                bal = _parse_vnd_amount(data['currentBalance'])
                if bal is None or bal < 0:
                    return jsonify({"success": False, "error": "Số dư ví không hợp lệ hoặc âm!", "message": "Số dư ví không hợp lệ hoặc âm!"}), 400
                w['currentBalance'] = int(bal)
            w['updatedAt'] = time.strftime('%Y-%m-%dT%H:%M:%S')
            updated = w
        new_list.append(w)
    if not updated:
        return jsonify({"success": False, "error": "Không tìm thấy ví!", "message": "Không tìm thấy ví!"}), 404
        
    updated_user = update_user_field(user_id, 'wallets', new_list)
    session['user'] = _compact_session_user(updated_user)
    session['user_wallets'] = updated_user.get('wallets', [])
    session.modified = True
    return jsonify({"success": True, "wallet": updated})

@app.route('/api/wallets/<wallet_id>', methods=['DELETE'])
@login_required
def api_delete_wallet(wallet_id):
    """Xóa (archive) ví theo ID."""
    user = get_current_user()
    user_id = user['id']
    wallets_list = user.get('wallets', [])
    new_list = [w for w in wallets_list if w.get('id') != wallet_id]
    if len(new_list) == len(wallets_list):
        return jsonify({"success": False, "error": "Không tìm thấy ví!", "message": "Không tìm thấy ví!"}), 404
        
    updated_user = update_user_field(user_id, 'wallets', new_list)
    session['user'] = _compact_session_user(updated_user)
    session['user_wallets'] = updated_user.get('wallets', [])
    session.modified = True
    return jsonify({"success": True})

@app.route('/api/wallets/transfer', methods=['POST'])
@login_required
def api_transfer_wallet():
    """Chuyển tiền nội bộ nguyên tử (ACID BEGIN IMMEDIATE) giữa 2 ví đang hoạt động."""
    data = request.get_json(silent=True) or {}
    from_id = str(data.get('fromId') or '').strip()
    to_id = str(data.get('toId') or '').strip()
    amount = _parse_vnd_amount(data.get('amount', 0), default=0)

    if not from_id or not to_id:
        return jsonify({"success": False, "error": "Thiếu thông tin ví!", "message": "Thiếu thông tin ví!"}), 400
    if from_id == to_id:
        return jsonify({"success": False, "error": "Ví nguồn và ví đích không được giống nhau!", "message": "Ví nguồn và ví đích không được giống nhau!"}), 400
    if not amount or amount <= 0:
        return jsonify({"success": False, "error": "Số tiền phải lớn hơn 0!", "message": "Số tiền phải lớn hơn 0!"}), 400

    user = get_current_user()
    user_id = user['id']
    now_iso = datetime.now().isoformat(timespec="seconds")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with session_scope() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        from_w = db.query(Wallet).filter(
            Wallet.id == from_id, Wallet.user_id == user_id, Wallet.connection_status != "ARCHIVED"
        ).first()
        to_w = db.query(Wallet).filter(
            Wallet.id == to_id, Wallet.user_id == user_id, Wallet.connection_status != "ARCHIVED"
        ).first()
        if not from_w:
            return jsonify({"success": False, "error": "Không tìm thấy ví nguồn!", "message": "Không tìm thấy ví nguồn!"}), 404
        if not to_w:
            return jsonify({"success": False, "error": "Không tìm thấy ví đích!", "message": "Không tìm thấy ví đích!"}), 404
        if from_w.current_balance < int(amount):
            msg = f"Số dư ví '{from_w.wallet_name}' không đủ!"
            return jsonify({"success": False, "error": msg, "message": msg}), 400
        from_w.current_balance -= int(amount)
        to_w.current_balance += int(amount)
        from_w.updated_at = now_iso
        to_w.updated_at = now_iso
        transfer_id = uuid.uuid4().hex
        db.add_all([
            Transaction(
                id=f"TRANSFER_{transfer_id}_OUT",
                wallet_id=from_w.id,
                timestamp=now_str,
                type="OUTFLOW",
                amount=int(amount),
                description=f"Chuyển nội bộ đến {to_w.wallet_name}",
                source="MANUAL",
                reference_code=f"TRF.{transfer_id[:12]}.OUT",
            ),
            Transaction(
                id=f"TRANSFER_{transfer_id}_IN",
                wallet_id=to_w.id,
                timestamp=now_str,
                type="INFLOW",
                amount=int(amount),
                description=f"Chuyển nội bộ từ {from_w.wallet_name}",
                source="MANUAL",
                reference_code=f"TRF.{transfer_id[:12]}.IN",
            ),
            AuditLog(
                id=f"LOG_{uuid.uuid4().hex}",
                user_id=user_id,
                actor_name=user['username'],
                action="Chuyển tiền nội bộ giữa ví",
                target=f"{from_w.wallet_name} → {to_w.wallet_name}",
                result="Success",
                details=f"Chuyển {int(amount):,}đ (ví nguồn còn {from_w.current_balance:,}đ, ví đích {to_w.current_balance:,}đ)",
                ip=request.remote_addr or "127.0.0.1",
                timestamp=now_str,
            ),
        ])
        from_balance = from_w.current_balance
        to_balance = to_w.current_balance
    refreshed = get_user_by_id(user_id)
    if refreshed:
        session['user'] = _compact_session_user(sanitize_user(refreshed))
        session['user_wallets'] = refreshed.get("wallets", [])
        session.modified = True
    return jsonify({
        "success": True,
        "fromBalance": from_balance,
        "toBalance": to_balance,
    })

# ==========================================================================
# 11. QR Code Endpoint - Tạo QR code để mở trên điện thoại
# ==========================================================================
def _resolve_mobile_url():
    host_url = (request.host_url or '').rstrip('/')
    host_only = (request.host or '').split(':')[0].lower()
    if host_only not in ('localhost', '127.0.0.1', '0.0.0.0', ''):
        return host_url, host_only, request.host.split(':')[1] if ':' in request.host else ('443' if request.is_secure else '80')
    local_ip = 'localhost'
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
    except Exception:
        local_ip = 'localhost'
    finally:
        if s is not None:
            try:
                s.close()
            except Exception:
                pass
    port = int(os.environ.get('PORT', 5000))
    return f'http://{local_ip}:{port}', local_ip, port


@app.route('/qr')
@login_required
def generate_qr_code():
    """Tạo QR code để điện thoại scan mở ứng dụng."""
    mobile_url, _, _ = _resolve_mobile_url()
    if qrcode is None:
        return jsonify({'error': 'Thư viện qrcode chưa được cài đặt. Chạy: pip install qrcode'}), 501

    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=10,
        border=4,
    )
    qr.add_data(mobile_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    img_io = io.BytesIO()
    img.save(img_io, 'PNG')
    img_io.seek(0)
    return send_file(img_io, mimetype='image/png')

@app.route('/mobile-access')
@login_required
def mobile_access():
    """Trang hiển thị QR code để điện thoại scan."""
    mobile_url, local_ip, port = _resolve_mobile_url()
    return render_template('mobile_qr.html', mobile_url=mobile_url, ip_address=local_ip, port=port)

# ==========================================================================
# 12. App Runner
# ==========================================================================
if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    
    # Lấy IP address của máy tính
    import socket
    try:
        # Lấy IP address local
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
    except Exception:
        local_ip = '127.0.0.1'
    
    print("=" * 75)
    print("🚀 FINLAB ENTERPRISE PFM & ADMIN PORTAL ĐANG KHỞI CHẠY...")
    print(f"")
    print(f"💻 Trên máy tính này:   http://127.0.0.1:{port}")
    print(f"📱 Trên điện thoại cùng WiFi: http://{local_ip}:{port}")
    print(f"")
    print(f"👉 Tài khoản User Demo:  nguyen_van_a | Mật khẩu: password123")
    print(f"👉 Tài khoản Admin Demo: admin        | Mật khẩu: admin123")
    print("=" * 75)
    app.run(host='0.0.0.0', port=port, debug=True)
