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

from flask import Flask, render_template, request, redirect, url_for, session, jsonify, send_file, abort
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
                item.updated_by = session.get("user", {}).get("username")
            db.commit()
        except Exception:
            db.rollback()
            raise

def get_current_user():
    if 'user' not in session:
        return None
    user_id = session['user'].get('id')
    db_user = get_user_by_id(user_id)
    if db_user:
        sanitized = sanitize_user(db_user)
        session['user'] = sanitized
        return sanitized
    return session['user']

# ==========================================================================
# Helpers & Auth Functions
# ==========================================================================
def login_required(f):
    from functools import wraps
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user' not in session:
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
    """Chuẩn hóa số tiền VNĐ từ số nguyên/thực hoặc chuỗi định dạng (vd: '18.000.000đ')."""
    if raw_val is None or isinstance(raw_val, bool):
        return default
    if isinstance(raw_val, (int, float)):
        return int(round(raw_val))
    s = str(raw_val).strip().lower().replace('vnđ', '').replace('vnd', '').replace('đ', '').strip()
    if not s:
        return default
    if re.fullmatch(r'\d+(\.\d{1,2})?', s):
        return int(round(float(s)))
    digits = re.sub(r'[^\d]', '', s)
    return int(digits) if digits else default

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
    if 'user' in session:
        return redirect(url_for('dashboard'))
    error = None
    email = ''
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        if not email or '@' not in email or '.' not in email.split('@')[-1]:
            error = 'Vui lòng nhập địa chỉ email hợp lệ!'
        else:
            # Sinh OTP và gửi email
            otp = generate_otp()
            result = send_otp_email(email, otp)
            if result['success']:
                session['reg_email_contact'] = email
                session['reg_otp_code']      = otp
                session['reg_otp_created_at'] = time.time()
                return redirect(url_for('register_otp'))
            else:
                # Nếu chưa cấu hình mail, vẫn cho qua nhưng hiện cảnh báo
                import os as _os
                if not _os.environ.get('MAIL_SENDER'):
                    # Dev mode: bypass, hiện OTP trên flash
                    session['reg_email_contact'] = email
                    session['reg_otp_code']      = otp
                    session['reg_otp_created_at'] = time.time()
                    session['dev_otp_hint']       = otp   # chỉ hiện ở dev
                    return redirect(url_for('register_otp'))
                error = f'Không thể gửi email: {result["error"]}'
    return render_template('register.html', error=error, email=email)

@app.route('/register/otp', methods=['GET', 'POST'])
def register_otp():
    if 'reg_email_contact' not in session:
        return redirect(url_for('register'))
    error = None
    if request.method == 'POST':
        action = request.form.get('action', 'verify')
        # Gửi lại OTP
        if action == 'resend':
            otp = generate_otp()
            email = session['reg_email_contact']
            result = send_otp_email(email, otp)
            session['reg_otp_code']       = otp
            session['reg_otp_created_at'] = time.time()
            session.pop('dev_otp_hint', None)
            if result['success']:
                session['resend_success'] = True
            elif not os.environ.get('MAIL_SENDER'):
                session['dev_otp_hint'] = otp
            return redirect(url_for('register_otp'))
        # Xác minh OTP
        otp_input = request.form.get('otp', '').strip()
        stored_otp = session.get('reg_otp_code', '')
        created_at = session.get('reg_otp_created_at', 0)
        result = verify_otp(stored_otp, created_at, otp_input)
        if result['valid']:
            session['reg_otp_verified'] = True
            session.pop('dev_otp_hint', None)
            session.pop('resend_success', None)
            return redirect(url_for('register_create'))
        else:
            error = result['reason']

    email        = session.get('reg_email_contact', '')
    dev_hint     = session.pop('dev_otp_hint', None)
    resend_ok    = session.pop('resend_success', False)
    mail_configured = bool(os.environ.get('MAIL_SENDER'))
    return render_template('register_otp.html',
        contact=email,
        contact_type='email',
        error=error,
        dev_hint=dev_hint,
        resend_ok=resend_ok,
        mail_configured=mail_configured
    )

@app.route('/register/create', methods=['GET', 'POST'])
def register_create():
    if not session.get('reg_otp_verified'):
        return redirect(url_for('register'))
    error = None
    form_data = {}
    if request.method == 'POST':
        full_name = request.form.get('full_name', '').strip()
        email = request.form.get('email', '').strip()
        password = request.form.get('password', '').strip()
        confirm = request.form.get('confirm_password', '').strip()
        form_data = {'full_name': full_name, 'email': email}
        if not full_name:
            error = 'Vui lòng nhập họ và tên!'
        elif not email or '@' not in email:
            error = 'Email không hợp lệ!'
        elif len(password) < 6:
            error = 'Mật khẩu phải có ít nhất 6 ký tự!'
        elif password != confirm:
            error = 'Mật khẩu xác nhận không khớp!'
        else:
            session['reg_full_name'] = full_name
            session['reg_email'] = email
            session['reg_password'] = password
            return redirect(url_for('register_goals'))
    # Pre-fill email từ bước nhập contact
    prefill_email = session.get('reg_email_contact', '')
    form_data.setdefault('email', prefill_email)
    return render_template('register_create.html', error=error, form_data=form_data)

@app.route('/register/goals', methods=['GET', 'POST'])
def register_goals():
    if not session.get('reg_otp_verified'):
        return redirect(url_for('register'))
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
        # Xóa session đăng ký
        for key in ['reg_phone', 'reg_otp_verified', 'reg_full_name', 'reg_email', 'reg_password']:
            session.pop(key, None)
        if result['success']:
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
    # Cho phép truy cập thẳng vào trang login hoặc chuyển tiếp nếu user bấm tiếp tục
    if request.args.get('continue') and 'user' in session:
        if session['user'].get('role') == 'admin':
            return redirect(url_for('admin_overview'))
        return redirect(url_for('dashboard'))

    error = None
    username = ''
    register_success = session.pop('register_success', False)
    current_session_user = session.get('user')

    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '').strip()
        auth_result = authenticate_user(username, password)
        if auth_result.get('success'):
            user_data = auth_result['user']
            session['user'] = user_data
            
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
            
    return render_template('login.html', 
        error=error, 
        username=username, 
        register_success=register_success,
        current_session_user=current_session_user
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
    grouped = [t for t in ocr_txns if latest_ref and str(t.get('reference_code') or '') == latest_ref] or [latest]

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

        # Tạo thẻ mẫu 1 lần cho tài khoản demo để test bằng mắt
        if (not rows and SEED_DEMO_CREDIT_CARD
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
    month_counts = {}
    for t in enriched_txns:
        ts = str(t.get('timestamp', ''))
        if len(ts) >= 7:
            ym = ts[:7]
            month_counts[ym] = month_counts.get(ym, 0) + 1
    if month_counts:
        top_ym = max(month_counts.items(), key=lambda x: x[1])[0]
        current_month_str = f"tháng {top_ym[5:7]}/{top_ym[:4]}"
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
        recent_logs=recent_logs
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
    data = request.get_json() or {}
    new_role = data.get('role', 'user')
    
    success, message = set_user_role(user_id, new_role, admin_user=admin)
    if success:
        return jsonify({"success": True, "message": message})
    return jsonify({"success": False, "message": message}), 400

@app.route('/admin/api/users/<user_id>/reset-password', methods=['POST'])
@admin_required
def admin_api_reset_password(user_id):
    admin = get_current_user()
    data = request.get_json() or {}
    new_pwd = data.get('password', 'password123')
    
    success, message = reset_user_password(user_id, new_pwd, admin_user=admin)
    if success:
        return jsonify({"success": True, "message": message})
    return jsonify({"success": False, "message": message}), 400

@app.route('/admin/api/categories', methods=['POST'])
@admin_required
def admin_api_add_category():
    admin = get_current_user()
    data = request.get_json() or {}
    name = data.get('name', '').strip()
    cat_type = data.get('type', 'EXPENSE')
    bucket = data.get('bucket', 'WANTS')
    icon = data.get('icon', 'fa-tag').strip()
    color = data.get('color', '#6366f1')
    keywords = data.get('keywords', [])
    
    if not name:
        return jsonify({"success": False, "message": "Vui lòng nhập tên danh mục!"}), 400
        
    categories = load_categories()
    new_id = f"cat_custom_{int(time.time()*1000)%1000000}"
    
    new_cat = {
        "id": new_id,
        "name": name,
        "type": cat_type,
        "bucket": bucket,
        "icon": icon,
        "color": color,
        "is_default": False,
        "is_hidden": False,
        "keywords": keywords if isinstance(keywords, list) else [keywords]
    }
    
    categories.append(new_cat)
    save_categories(categories)
    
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
    data = request.get_json() or {}
    name = data.get('name', '').strip()
    cat_type = data.get('type', 'EXPENSE')
    bucket = data.get('bucket', 'WANTS')
    icon = data.get('icon', 'fa-tag').strip()
    color = data.get('color', '#6366f1')
    keywords = data.get('keywords', [])
    
    categories = load_categories()
    found = False
    
    for i, c in enumerate(categories):
        if c.get('id') == cat_id:
            categories[i]['name'] = name or categories[i]['name']
            categories[i]['type'] = cat_type
            categories[i]['bucket'] = bucket
            categories[i]['icon'] = icon
            categories[i]['color'] = color
            categories[i]['keywords'] = keywords if isinstance(keywords, list) else [keywords]
            found = True
            break
            
    if not found:
        return jsonify({"success": False, "message": "Không tìm thấy danh mục!"}), 404
        
    save_categories(categories)
    log_action(
        actor=admin.get('username', 'admin'),
        action="Chỉnh sửa danh mục",
        target=f"{name} ({cat_id})",
        result="Success",
        details="Cập nhật thông tin và từ khóa ánh xạ NLP"
    )
    
    return jsonify({"success": True, "message": f"Đã cập nhật danh mục '{name}' thành công!"})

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
    data = request.get_json() or {}
    current = load_system_settings()
    
    current['app_name'] = data.get('app_name', current.get('app_name'))
    current['currency'] = data.get('currency', current.get('currency'))
    current['date_format'] = data.get('date_format', current.get('date_format'))
    current['session_timeout_minutes'] = int(data.get('session_timeout_minutes', 60))
    current['min_password_length'] = int(data.get('min_password_length', 6))
    current['open_banking_sandbox'] = bool(data.get('open_banking_sandbox', True))
    
    save_system_settings(current)
    
    log_action(
        actor=admin.get('username', 'admin'),
        action="Lưu cài đặt hệ thống",
        target="Cấu hình FinLab",
        result="Success",
        details="Cập nhật các tham số cấu hình hệ thống"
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
def api_update_budget_ratio():
    if 'user' not in session:
        return jsonify({"success": False, "message": "Chưa đăng nhập"}), 401

    data = request.get_json() or {}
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

    user_id = session['user']['id']
    new_ratio = {"needs": needs, "wants": wants, "savings": savings}
    updates = {"budget_ratio": new_ratio}

    if 'monthly_income' in data and data.get('monthly_income') not in (None, ''):
        parsed_income = _parse_vnd_amount(data.get('monthly_income'))
        if parsed_income is None or parsed_income <= 0:
            return jsonify({"success": False, "message": "Thu nhập hàng tháng phải lớn hơn 0đ!"}), 400
        updates['monthly_income'] = parsed_income

    updated_user = update_user(user_id, updates)
    if updated_user:
        session['user'] = updated_user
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
def api_budget_suggestion():
    if 'user' not in session:
        return jsonify({"success": False, "message": "Chưa đăng nhập"}), 401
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
def api_goals():
    if 'user' not in session:
        return jsonify({"success": False, "message": "Chưa đăng nhập"}), 401
        
    user = get_current_user()
    user_id = user['id']
    goals = user.get('savings_goals', [])
    
    if request.method == 'GET':
        return jsonify({"success": True, "goals": goals})
        
    data = request.get_json() or {}
    name = data.get('name', '').strip()
    target_amount = float(data.get('target') or data.get('target_amount') or 0)
    current_amount = float(data.get('current') or data.get('current_amount') or 0)
    deadline = data.get('deadline', '')
    icon = (data.get('icon') or 'bullseye').replace('fa-', '')
    color = data.get('color', '#3b82f6')
    category = data.get('category', 'Mục tiêu')
    
    if not name or target_amount <= 0:
        return jsonify({"success": False, "message": "Vui lòng nhập tên mục tiêu và số tiền lớn hơn 0!"}), 400
        
    new_goal = {
        "id": f"goal_{int(time.time()*1000)%1000000}",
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
    session['user'] = updated_user
    
    log_action(
        actor=user['username'],
        action="Tạo mục tiêu tài chính",
        target=f"{name}",
        result="Success",
        details=f"Mục tiêu {int(target_amount):,.0f} VNĐ, hạn chót {deadline or 'Không giới hạn'}"
    )
    
    return jsonify({"success": True, "message": f"Đã tạo mục tiêu '{name}' thành công!", "goal": new_goal})

@app.route('/api/goals/<goal_id>/deposit', methods=['POST'])
def api_goal_deposit(goal_id):
    if 'user' not in session:
        return jsonify({"success": False, "message": "Chưa đăng nhập"}), 401
        
    data = request.get_json() or {}
    amount = float(data.get('amount', 0))
    if amount <= 0:
        return jsonify({"success": False, "message": "Số tiền nạp phải lớn hơn 0!"}), 400
        
    user = get_current_user() or session['user']
    goals = user.get('savings_goals', [])
    target_goal = None
    
    for g in goals:
        if str(g.get('id')) == str(goal_id):
            curr = float(g.get('current') or g.get('current_amount') or 0)
            g['current'] = int(curr + amount)
            g['current_amount'] = int(curr + amount)
            target_goal = g
            break
            
    if not target_goal:
        return jsonify({"success": False, "message": "Không tìm thấy mục tiêu!"}), 404
        
    updated_user = update_user_field(user['id'], 'savings_goals', goals)
    session['user'] = updated_user
    
    log_action(
        actor=user['username'],
        action="Nạp tiền vào mục tiêu",
        target=f"{target_goal['name']}",
        result="Success",
        details=f"Nạp {amount:,.0f} VNĐ"
    )
    
    return jsonify({
        "success": True, 
        "message": f"Đã nạp thành công {amount:,.0f} VNĐ vào hũ '{target_goal['name']}'!",
        "goal": target_goal
    })

@app.route('/api/goals/<goal_id>', methods=['DELETE'])
def api_delete_goal(goal_id):
    if 'user' not in session:
        return jsonify({"success": False, "message": "Chưa đăng nhập"}), 401
        
    user = get_current_user() or session.get('user')
    if not user:
        return jsonify({"success": False, "message": "Chưa đăng nhập"}), 401
    goals = user.get('savings_goals', [])
    filtered = [g for g in goals if str(g.get('id')) != str(goal_id)]
    
    updated_user = update_user_field(user['id'], 'savings_goals', filtered)
    session['user'] = updated_user
    
    log_action(
        actor=user['username'],
        action="Xóa mục tiêu tài chính",
        target=goal_id,
        result="Success",
        details="Xóa bỏ mục tiêu tiết kiệm"
    )
    
    return jsonify({"success": True, "message": "Đã xóa mục tiêu thành công!"})

@app.route('/api/user/round-up/config', methods=['POST'])
def api_round_up_config():
    if 'user' not in session:
        return jsonify({"success": False, "message": "Chưa đăng nhập"}), 401
        
    data = request.get_json() or {}
    user = get_current_user()
    current_cfg = user.get('round_up', {"enabled": True, "step": 10000, "accumulated_total": 0})
    
    if 'enabled' in data:
        current_cfg['enabled'] = bool(data['enabled'])
        update_user_field(user['id'], 'round_up_enabled', current_cfg['enabled'])
    if 'step' in data:
        step_val = int(data['step'])
        if step_val in [10000, 50000]:
            current_cfg['step'] = step_val
    if 'target_goal_id' in data:
        current_cfg['target_goal_id'] = data['target_goal_id']
        
    updated_user = update_user_field(user['id'], 'round_up', current_cfg)
    session['user'] = updated_user
    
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
        "round_up": current_cfg
    })

@app.route('/api/user/round-up/transfer', methods=['POST'])
def api_round_up_transfer():
    if 'user' not in session:
        return jsonify({"success": False, "message": "Chưa đăng nhập"}), 401
        
    data = request.get_json() or {}
    target_goal_id = data.get('goal_id')
    user = get_current_user()
    with session_scope() as db:
        db_user = db.get(User, user["id"])
        if db_user is None:
            return jsonify({"success": False, "message": "Người dùng không tồn tại!"}), 404
        acc_total = db_user.round_up_accumulated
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
    session['user'] = get_user_by_id(user["id"])
    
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
def api_update_category_budgets():
    if 'user' not in session:
        return jsonify({"success": False, "message": "Chưa đăng nhập"}), 401
        
    data = request.get_json() or {}
    user = get_current_user()
    
    current_budgets = user.get('category_limits', user.get('category_budgets', {}))
    for cat, limit in data.items():
        try:
            val = int(limit)
            if val >= 0:
                current_budgets[cat] = val
        except Exception:
            pass
            
    update_user_field(user['id'], 'category_limits', current_budgets)
    updated_user = update_user_field(user['id'], 'category_budgets', current_budgets)
    session['user'] = updated_user
    
    log_action(
        actor=user['username'],
        action="Cập nhật hạn mức chi tiêu",
        target="Hạn mức danh mục",
        result="Success",
        details=f"Cập nhật trần chi tiêu cho {len(data)} danh mục"
    )
    
    return jsonify({
        "success": True, 
        "message": "Đã lưu cài đặt hạn mức chi tiêu danh mục!",
        "category_budgets": current_budgets
    })

@app.route('/api/consent/toggle-scope', methods=['POST'])
def api_consent_toggle_scope():
    if 'user' not in session:
        return jsonify({"success": False, "message": "Chưa đăng nhập"}), 401
        
    data = request.get_json() or {}
    consent_id = data.get('consent_id') or data.get('bank_id')
    scope_key = data.get('scope')
    enabled = bool(data.get('enabled', True))
    
    user = get_current_user() or session['user']
    consents = user.get('consents', [])
    updated = False
    bank_name = consent_id
    
    for c in consents:
        if c.get('consent_id') == consent_id or c.get('bank_id') == consent_id:
            if 'scopes' not in c:
                c['scopes'] = {}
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
    session['user'] = updated_user
    
    scope_labels = {
        "read_balance": "Xem số dư",
        "read_transactions": "Xem lịch sử giao dịch",
        "analyze_ai": "Phân tích AI PFM"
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
        "consents": consents
    })

@app.route('/api/consent/revoke', methods=['POST'])
def api_consent_revoke():
    if 'user' not in session:
        return jsonify({"success": False, "message": "Chưa đăng nhập"}), 401
        
    data = request.get_json() or {}
    consent_id = data.get('consent_id') or data.get('bank_id')
    user = get_current_user() or session['user']
    consents = user.get('consents', [])
    bank_name = consent_id
    
    for c in consents:
        if c.get('consent_id') == consent_id or c.get('bank_id') == consent_id:
            c['status'] = 'REVOKED'
            bank_name = c.get('bank_name', consent_id)
            break
            
    updated_user = update_user_field(user['id'], 'consents', consents)
    session['user'] = updated_user
    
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
        "consents": consents
    })

@app.route('/api/consent/reauthorize', methods=['POST'])
def api_consent_reauthorize():
    if 'user' not in session:
        return jsonify({"success": False, "message": "Chưa đăng nhập"}), 401
        
    data = request.get_json() or {}
    consent_id = data.get('consent_id') or data.get('bank_id')
    user = get_current_user() or session['user']
    consents = user.get('consents', [])
    bank_name = consent_id
    
    for c in consents:
        if c.get('consent_id') == consent_id or c.get('bank_id') == consent_id:
            c['status'] = 'ACTIVE'
            now = datetime.now()
            c['granted_at'] = now.strftime("%Y-%m-%d")
            c['expires_at'] = (now + timedelta(days=90)).strftime("%Y-%m-%d")
            c['valid_until'] = (now + timedelta(days=90)).strftime("%Y-%m-%d")
            c['scopes'] = ["read_balance", "read_transactions", "analyze_ai"]
            bank_name = c.get('bank_name', consent_id)
            break
            
    updated_user = update_user_field(user['id'], 'consents', consents)
    session['user'] = updated_user
    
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
        "consents": consents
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
    if request.method == 'POST':
        txn_type = request.form.get('type', 'OUTFLOW')
        amount_raw = request.form.get('amount', '0').replace('.', '').replace(',', '').replace('đ', '').replace('VND', '').strip()
        try:
            amount = float(amount_raw)
        except ValueError:
            amount = 0

        category = request.form.get('category', 'Khác').strip()
        bank = request.form.get('bank', 'Tiền mặt').strip()
        note = request.form.get('note', '').strip()
        txn_date = request.form.get('date', time.strftime('%Y-%m-%d')).strip()
        timestamp = f"{txn_date} {time.strftime('%H:%M:%S')}"

        if amount > 0:
            new_txn = {
                "id": f"TXN_{int(time.time()*1000)}",
                "timestamp": timestamp,
                "bank": bank,
                "account_number": "VÍ CÁ NHÂN",
                "type": txn_type,
                "amount": amount,
                "description": f"{category}: {note}" if note else category,
                "reference_code": f"APP.{int(time.time())}"
            }
            user = get_current_user() or session['user']
            current_txns = user.get('custom_transactions') or session.get('custom_transactions', [])
            updated_txns = [new_txn] + current_txns
            update_user_field(user['id'], 'custom_transactions', updated_txns)
            session['custom_transactions'] = updated_txns
            session.modified = True
            return redirect(url_for('transactions', added='1'))

    today_str = time.strftime('%Y-%m-%d')
    return render_template('add_transaction.html', user=session['user'], today=today_str)

@app.route('/api/ai/categorize', methods=['POST'])
def api_ai_categorize():
    data = request.get_json() or {}
    description = (data.get('description') or '').strip()
    txn_type = (data.get('type') or 'OUTFLOW').strip().upper()

    if not description:
        return jsonify({
            "success": False,
            "message": "Mô tả rỗng",
            "category": "Ăn uống" if txn_type == "OUTFLOW" else "Tiền lương"
        })

    raw_res = categorize_transaction(description, txn_type=txn_type)
    cat_name = raw_res.get("category", "")
    bucket = raw_res.get("bucket", "WANTS")
    confidence = raw_res.get("confidence_score", 0.88)

    desc_ascii = remove_accents(description.upper())

    # Trích xuất số tiền nhanh nếu người dùng gõ kèm số tiền (vd: 45k, 50k, 100k, 1tr, 25tr)
    suggested_amount = None
    amt_match = re.search(r'(\d+[\.,]?\d*)\s*(k|nghin|ngan|tr|trieu|triệu|m)\b', desc_ascii, re.IGNORECASE)
    if amt_match:
        try:
            num_str = amt_match.group(1).replace(',', '.')
            unit = amt_match.group(2).lower()
            val = float(num_str)
            if unit in ['k', 'nghin', 'ngan']:
                suggested_amount = int(val * 1000)
            elif unit in ['tr', 'trieu', 'triệu', 'm']:
                suggested_amount = int(val * 1000000)
        except Exception:
            pass

    # Map sang danh mục cụ thể của Form ghi chép
    mapped_category = "Khác"
    icon = "fa-ellipsis"
    emoji = "📦"
    explanation = "Phân tích ngữ nghĩa mô tả giao dịch"

    if txn_type == "INFLOW":
        if any(w in desc_ascii for w in ["LUONG", "SALARY", "PAYROLL", "CONG TY"]):
            mapped_category = "Tiền lương"
            icon = "fa-briefcase"
            emoji = "💼"
            explanation = "Phát hiện thu nhập lương định kỳ từ doanh nghiệp"
            confidence = max(confidence, 0.98)
        elif any(w in desc_ascii for w in ["THUONG", "BONUS", "HOA HONG", "THUONG TET"]):
            mapped_category = "Tiền thưởng"
            icon = "fa-gift"
            emoji = "🎁"
            explanation = "Phát hiện khoản tiền thưởng hoặc thưởng KPI"
            confidence = max(confidence, 0.96)
        elif any(w in desc_ascii for w in ["DAU TU", "LAI", "CHUNG KHOAN", "TIET KIEM", "CO TUC"]):
            mapped_category = "Đầu tư sinh lời"
            icon = "fa-chart-line"
            emoji = "📈"
            explanation = "Thu nhập thụ động từ tài sản hoặc đầu tư"
            confidence = max(confidence, 0.94)
        elif any(w in desc_ascii for w in ["BAN DO", "THANH LY", "PASS", "DO CU"]):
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
        # OUTFLOW
        if any(w in desc_ascii for w in ["CA PHE", "COFFEE", "HIGHLANDS", "PHUC LONG", "THE COFFEE HOUSE", "TRA SUA", "STARBUCKS", "BAC XIU", "TOCON"]):
            mapped_category = "Cà phê"
            icon = "fa-mug-saucer"
            emoji = "☕"
            explanation = "Phát hiện thương hiệu đồ uống & cà phê"
            confidence = max(confidence, 0.98)
        elif any(w in desc_ascii for w in ["COM", "PHO", "BUN", "AN ", "LAU", "PIZZA", "NHA HANG", "GRABFOOD", "SHOPEEFOOD", "BAEMIN", "THUC PHAM", "CHO", "SIEU THI", "WINMART", "COOPMART"]):
            mapped_category = "Ăn uống"
            icon = "fa-utensils"
            emoji = "🍜"
            explanation = "Phát hiện chi phí ăn uống, ăn trưa hoặc thực phẩm"
            confidence = max(confidence, 0.96)
        elif any(w in desc_ascii for w in ["XANG", "PETROLIMEX", "GRAB", "BE ", "XANH SM", "TAXI", "GUI XE", "VE XE", "DI LAI", "TOLL", "BOT"]):
            mapped_category = "Đi lại"
            icon = "fa-motorcycle"
            emoji = "🛵"
            explanation = "Phát hiện cước vận chuyển di chuyển hoặc nhiên liệu xe"
            confidence = max(confidence, 0.97)
        elif any(w in desc_ascii for w in ["SHOPEE", "TIKTOK", "LAZADA", "MUA SAM", "QUAN AO", "GIAY", "MY PHAM", "TAI NGHE", "UNIQLO", "ZARA", "AO "]):
            mapped_category = "Mua sắm"
            icon = "fa-bag-shopping"
            emoji = "🛍️"
            explanation = "Phát hiện đơn hàng TMĐT hoặc thời trang cá nhân"
            confidence = max(confidence, 0.95)
        elif any(w in desc_ascii for w in ["DIEN", "EVN", "NUOC", "INTERNET", "VNPT", "VIETTEL", "FPT", "HOA DON", "TIEN NHA", "THUE NHA"]):
            mapped_category = "Hóa đơn sinh hoạt"
            icon = "fa-bolt"
            emoji = "💡"
            explanation = "Hóa đơn dịch vụ thiết yếu định kỳ gia đình"
            confidence = max(confidence, 0.99)
        elif any(w in desc_ascii for w in ["XEM PHIM", "CGV", "LOTTE", "KARAOKE", "NETFLIX", "SPOTIFY", "GIAI TRI", "DU LICH", "GAME"]):
            mapped_category = "Giải trí"
            icon = "fa-film"
            emoji = "🎬"
            explanation = "Chi phí giải trí, phim ảnh hoặc thư giãn cuối tuần"
            confidence = max(confidence, 0.96)
        elif any(w in desc_ascii for w in ["THUOC", "BENH VIEN", "KHAM", "PHARMACITY", "LONG CHAU", "BAC SI", "NHA THUOC", "Y TE", "SUC KHOE"]):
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
# 5b2. OCR Receipt Scanner (Quét hóa đơn bằng AI Vision)
# ==========================================================================
# 5b2. OCR Receipt Scanner (Quét hóa đơn bằng Tesseract OCR - Local Offline)
# ==========================================================================
from modules.ocr import preprocess_image, scan_with_fallback, ReceiptProcessingError
from werkzeug.utils import secure_filename

ALLOWED_EXTENSIONS = {'jpg', 'jpeg', 'png', 'webp'}
MAX_FILE_SIZE = 8 * 1024 * 1024  # 8MB

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

@app.route('/api/ocr/scan-receipt', methods=['POST'])
@login_required
def api_ocr_scan_receipt():
    """
    API quét hóa đơn từ ảnh upload hoặc camera.
    Chỉ quét và trả dữ liệu, KHÔNG lưu vào DB.
    """
    user = get_current_user() or session['user']
    
    # Kiểm tra file upload
    if 'receipt' not in request.files:
        return jsonify({
            "ok": False,
            "error": "Vui lòng chọn ảnh hóa đơn để quét!"
        }), 400
    
    file = request.files['receipt']
    
    if file.filename == '':
        return jsonify({
            "ok": False,
            "error": "Chưa chọn file!"
        }), 400
    
    if not allowed_file(file.filename):
        return jsonify({
            "ok": False,
            "error": "Định dạng ảnh không hợp lệ! Chỉ chấp nhận: JPG, PNG, WEBP"
        }), 400
    
    # Kiểm tra dung lượng
    file.seek(0, 2)  # Seek to end
    file_size = file.tell()
    file.seek(0)  # Reset
    
    if file_size > MAX_FILE_SIZE:
        return jsonify({
            "ok": False,
            "error": f"File quá lớn! Tối đa {MAX_FILE_SIZE // (1024*1024)}MB"
        }), 400
    
    try:
        # Chuẩn hóa ảnh - dùng EasyOCR local
        image_bytes = preprocess_image(file)
        
        # Lấy danh sách rổ chi tiêu từ categories
        from modules.ai_categorizer import load_categories
        categories = load_categories()
        category_names = [c['name'] for c in categories if not c.get('is_hidden', False)]
        
        # Quét hóa đơn bằng EasyOCR local (offline)
        result = scan_with_fallback(image_bytes, category_names)
        
        # Lưu tóm tắt hóa đơn vừa quét vào session để Chatbot AI có thể phân tích ngay
        session['last_ocr_receipt'] = {
            'merchant': result.get('merchant') or 'Không rõ',
            'timestamp': result.get('timestamp') or time.strftime('%Y-%m-%d %H:%M'),
            'wallet': 'Tiền mặt',
            'total_amount': float(result.get('total_amount') or 0),
            'items': [
                {
                    'name': str(it.get('name') or 'Món hàng')[:60],
                    'amount': float(it.get('amount') or 0),
                    'category': str(it.get('category') or 'Khác'),
                }
                for it in (result.get('items') or [])[:10]
            ],
            'status': 'scanned_preview',
            'source': result.get('source', 'easyocr_local'),
        }
        session.modified = True

        # Log audit
        log_action(
            actor=user.get('username', 'user'),
            action="Quét hóa đơn EasyOCR",
            target=result.get('merchant', 'Không rõ'),
            result="Success",
            details=f"Source: {result.get('source')}, {len(result.get('items', []))} món, tổng {result.get('total_amount', 0):,}đ"
        )
        
        return jsonify({
            "ok": True,
            "data": result,
            "warnings": result.get('warnings', []),
            "source": result.get('source', 'easyocr_local')
        })
        
    except Exception as e:
        logger.error(f"Lỗi OCR: {str(e)}")
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 500


@app.route('/api/ocr/camera-capture', methods=['POST'])
@login_required
def api_ocr_camera_capture():
    """
    API nhận ảnh từ camera (base64 format) và quét.
    """
    user = get_current_user() or session['user']
    data = request.get_json() or {}
    
    image_base64 = data.get('image', '')
    
    if not image_base64:
        return jsonify({
            "ok": False,
            "error": "Không có dữ liệu ảnh"
        }), 400
    
    try:
        import base64
        # Decode base64
        image_data = base64.b64decode(image_base64.split(',')[-1])
        
        from modules.ai_categorizer import load_categories
        
        # Chuẩn hóa ảnh - dùng EasyOCR
        image_bytes = preprocess_image(image_data)
        
        # Lấy categories
        categories = load_categories()
        category_names = [c['name'] for c in categories if not c.get('is_hidden', False)]
        
        # Quét bằng EasyOCR
        result = scan_with_fallback(image_bytes, category_names)
        
        # Lưu tóm tắt hóa đơn vừa chụp camera vào session để Chatbot AI có thể phân tích ngay
        session['last_ocr_receipt'] = {
            'merchant': result.get('merchant') or 'Không rõ',
            'timestamp': result.get('timestamp') or time.strftime('%Y-%m-%d %H:%M'),
            'wallet': 'Tiền mặt',
            'total_amount': float(result.get('total_amount') or 0),
            'items': [
                {
                    'name': str(it.get('name') or 'Món hàng')[:60],
                    'amount': float(it.get('amount') or 0),
                    'category': str(it.get('category') or 'Khác'),
                }
                for it in (result.get('items') or [])[:10]
            ],
            'status': 'scanned_preview',
            'source': result.get('source', 'easyocr_local'),
        }
        session.modified = True

        log_action(
            actor=user.get('username', 'user'),
            action="Quét hóa đơn từ camera (EasyOCR)",
            target=result.get('merchant', 'Không rõ'),
            result="Success",
            details=f"{len(result.get('items', []))} món, tổng {result.get('total_amount', 0):,}đ"
        )
        
        return jsonify({
            "ok": True,
            "data": result,
            "warnings": result.get('warnings', []),
            "source": result.get('source', 'easyocr_local')
        })
        
    except Exception as e:
        logger.error(f"Lỗi camera capture: {str(e)}")
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 500


@app.route('/api/ocr/confirm-receipt', methods=['POST'])
@login_required
def api_ocr_confirm_receipt():
    """
    API lưu hóa đơn đã được người dùng xác nhận/sửa.
    Tạo nhiều giao dịch (1 món = 1 transaction) và trừ ví.
    """
    user = get_current_user() or session['user']
    data = request.get_json() or {}
    
    # Validate dữ liệu
    merchant = (data.get('merchant') or 'Không rõ').strip()
    timestamp_str = (data.get('timestamp') or '').strip()
    items = data.get('items', [])
    wallet = (data.get('wallet') or 'Tiền mặt').strip()
    
    if not items:
        return jsonify({
            "success": False,
            "message": "Phải có ít nhất 1 món trong hóa đơn!"
        }), 400
    
    # Parse timestamp
    if timestamp_str:
        try:
            txn_datetime = datetime.fromisoformat(timestamp_str)
            txn_timestamp = txn_datetime.strftime('%Y-%m-%d %H:%M:%S')
        except Exception:
            txn_timestamp = time.strftime('%Y-%m-%d %H:%M:%S')
    else:
        txn_timestamp = time.strftime('%Y-%m-%d %H:%M:%S')
    
    # Reference code chung cho cả hóa đơn
    ref_code = f"OCR.{int(time.time())}"
    
    # Validate từng món
    valid_items = []
    total_amount = 0
    
    for item in items:
        try:
            name = str(item.get('name', 'Không rõ')).strip()
            amount = int(float(item.get('amount', 0)))
            category = str(item.get('category', 'Khác')).strip()
            
            if amount <= 0:
                continue
            
            # Load categories để kiểm tra category có hợp lệ
            from modules.ai_categorizer import load_categories
            all_cats = load_categories()
            valid_categories = [c['name'] for c in all_cats if not c.get('is_hidden', False)]
            
            if category not in valid_categories:
                category = 'Khác'
            
            valid_items.append({
                'name': name,
                'amount': amount,
                'category': category
            })
            total_amount += amount
            
        except Exception as e:
            logger.warning(f"Bỏ qua item không hợp lệ: {e}")
            continue
    
    if not valid_items:
        return jsonify({
            "success": False,
            "message": "Không có món hợp lệ nào để lưu!"
        }), 400
    
    # Tạo giao dịch cho từng món
    new_transactions = []
    
    for item in valid_items:
        txn = {
            "id": f"TXN_{int(time.time()*1000000)}_{len(new_transactions)}",
            "timestamp": txn_timestamp,
            "bank": wallet,
            "account_number": "VÍ CÁ NHÂN",
            "type": "OUTFLOW",
            "amount": item['amount'],
            "description": f"[OCR-{merchant}] {item['name']}",
            "category": item['category'],
            "reference_code": ref_code,
            "source": "OCR"
        }
        new_transactions.append(txn)
    
    # Lưu vào DB (thêm vào đầu list)
    current_txns = user.get('custom_transactions', [])
    updated_txns = new_transactions + current_txns
    
    updated_user = update_user_field(user['id'], 'custom_transactions', updated_txns)
    session['user'] = updated_user
    session['last_ocr_receipt'] = {
        'merchant': merchant,
        'timestamp': txn_timestamp[:16],
        'wallet': wallet,
        'total_amount': float(total_amount),
        'items': valid_items[:10],
        'status': 'saved',
        'reference_code': ref_code,
    }
    session.modified = True
    
    # Log audit
    log_action(
        actor=user.get('username', 'user'),
        action="Lưu hóa đơn OCR",
        target=f"{merchant} - {ref_code}",
        result="Success",
        details=f"{len(valid_items)} món, tổng {total_amount:,}đ từ ví {wallet}"
    )
    
    return jsonify({
        "success": True,
        "message": f"Đã lưu thành công {len(valid_items)} món từ hóa đơn {merchant}!",
        "total_amount": total_amount,
        "transaction_count": len(new_transactions),
        "reference_code": ref_code
    })


# ==========================================================================
# 5c. Wallets & Cards (Ví & Thẻ ngân hàng)
# ==========================================================================
@app.route('/wallets')
@login_required
def wallets():
    user = get_current_user() or session['user']
    enriched_txns, health_data = get_financial_data()
    server_wallets = user.get('wallets', [])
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
@app.route('/budgets', methods=['GET', 'POST'])
@login_required
def budgets():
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

    # Tổng ngân sách phân bổ tháng 10 theo thu nhập và tỷ lệ tự chia của người dùng
    total_limit = health_data.get('income', user.get('monthly_income', 18000000))
    total_spent = health_data.get('total_expense', 0)
    percent_spent = round((total_spent / total_limit) * 100, 1) if total_limit > 0 else 0
    category_limit_sum = sum(b['limit'] for b in budgets_list)
    days_left = 5

    return render_template('budgets.html',
        user=user,
        health=health_data,
        budgets=budgets_list,
        total_spent=total_spent,
        total_limit=total_limit,
        percent_spent=percent_spent,
        category_limit_sum=category_limit_sum,
        days_left=days_left
    )

@app.route('/api/budgets/update', methods=['POST'])
@login_required
def api_update_budget():
    data = request.get_json() or {}
    category = (data.get('category') or '').strip()
    new_limit = data.get('limit')
    try:
        new_limit = int(float(new_limit))
        if new_limit <= 0:
            raise ValueError
    except (ValueError, TypeError):
        return jsonify({"success": False, "message": "Số tiền hạn mức không hợp lệ!"}), 400

    user = get_current_user() or session['user']
    current_budgets = dict(user.get('category_budgets') or user.get('category_limits') or {})
    current_budgets[category] = new_limit
    update_user_field(user['id'], 'category_limits', current_budgets)
    updated_user = update_user_field(user['id'], 'category_budgets', current_budgets)
    session['user'] = sanitize_user(updated_user) if updated_user else user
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
# 5e. Notifications (Thông báo)
# ==========================================================================
@app.route('/notifications')
@login_required
def notifications():
    user = get_current_user() or session['user']
    notifications_data = [
        {
            "id": 1,
            "type": "alert",
            "icon": "fa-triangle-exclamation",
            "color": "#EF4444",
            "bg": "rgba(239, 68, 68, 0.12)",
            "title": "Cảnh báo vượt ngân sách (Đỏ)",
            "body": "Danh mục 'Mua sắm cá nhân' đã chi 2.270.000đ / 1.500.000đ (đạt 151,3% hạn mức, vượt trần 770.000đ từ 05 đơn hàng đêm).",
            "time": "10 phút trước",
            "unread": True
        },
        {
            "id": 2,
            "type": "reminder",
            "icon": "fa-gauge-high",
            "color": "#F59E0B",
            "bg": "rgba(245, 158, 11, 0.12)",
            "title": "Cảnh báo sắp chạm trần (Vàng)",
            "body": "Danh mục 'Nhà ở & Hóa đơn tiện ích' đã đạt 97,0% hạn mức tháng 10 (4.850.000đ / 5.000.000đ, còn lại 150.000đ).",
            "time": "2 giờ trước",
            "unread": True
        },
        {
            "id": 3,
            "type": "inflow",
            "icon": "fa-circle-arrow-down",
            "color": "#10B981",
            "bg": "rgba(16, 185, 129, 0.12)",
            "title": "Biến động số dư +18.000.000đ",
            "body": "Tài khoản Vietcombank (•••• 5938) nhận lương tháng 10/2026 từ CÔNG TY CP CÔNG NGHỆ ABC.",
            "time": "05/10/2026, 09:15",
            "unread": False
        },
        {
            "id": 4,
            "type": "goal",
            "icon": "fa-bullseye",
            "color": "#E8632A",
            "bg": "rgba(232, 99, 42, 0.12)",
            "title": "Tiến độ mục tiêu & Heo đất làm tròn",
            "body": "Mục tiêu 'Quỹ khẩn cấp 3 tháng' đạt 42,5% (8.500.000đ / 20.000.000đ). Heo đất làm tròn 07 giao dịch đã thu gom 31.000đ tiền lẻ!",
            "time": "26/10/2026, 08:30",
            "unread": False
        }
    ]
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
    return render_template('analytics.html',
        user=session['user'],
        transactions=enriched_txns,
        health=health_data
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
def api_pis_create():

    # 1. Kiểm tra đăng nhập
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
        if method == "auto_save":

            amount = calculate_auto_save(
                user.monthly_income
            )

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

            amount = calculate_round_up(
                latest_transaction.amount,
                user.round_up_step or 10000
            )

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

        # 14. Lưu lệnh chờ xác thực
        PIS_PENDING_PAYMENTS[payment_id] = {
            "user_id": user_id,
            "wallet_id": wallet_id,
            "goal_id": goal_id,
            "method": method,
            "amount": amount,
            "otp": otp,
            "created_at": time.time(),
            "attempts": 0,
            "status": "PENDING"
        }

        # Hiển thị OTP trong Terminal để demo Sandbox
        if app.debug:
            print(f"[PIS SANDBOX] SmartOTP: {otp}")

        # 15. Trả kết quả về giao diện
        return jsonify({
            "success": True,
            "payment_id": payment_id,
            "amount": amount,
            "wallet_name": wallet.wallet_name,
            "goal_name": goal.goal_name,
            "expires_in": OTP_EXPIRE_SECONDS,
            "message": "Vui lòng xác thực SmartOTP."
        })

@app.route('/api/pis/confirm', methods=['POST'])
def api_pis_confirm():

    # 1. Kiểm tra đăng nhập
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

                timestamp = datetime.now().isoformat(
                    timespec="seconds"
                )

                wallet.updated_at = timestamp

                # 13. Ghi bảng transactions
                transaction = Transaction(
                    id=f"PIS_{payment_id}",
                    wallet_id=wallet.id,
                    timestamp=timestamp,
                    type="OUTFLOW",
                    amount=amount,
                    description=f"Auto-Save vào hũ {goal.goal_name}",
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
                    ip=request.remote_addr,
                    timestamp=timestamp
                )

                db.add(audit)

                new_balance = wallet.current_balance
                new_goal_amount = goal.current_amount

            # 15. Đánh dấu lệnh hoàn thành sau khi SQL commit
            payment["status"] = "SUCCESS"
            payment.pop("otp", None)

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
    savings_goals = user.get('savings_goals') or []
    if not savings_goals:
        savings_goals = [
            {"id": "G_1", "name": "Quỹ khẩn cấp 3 tháng", "icon": "shield-halved", "target": 54000000, "target_amount": 54000000, "current": 18000000, "current_amount": 18000000, "color": "#10b981", "deadline": "2026-12", "ai_forecast": "Tiến độ đạt 33%, dự kiến hoàn thành sau 6 tháng."},
            {"id": "G_2", "name": "Du lịch hè Phú Quốc", "icon": "plane", "target": 12000000, "target_amount": 12000000, "current": 4500000, "current_amount": 4500000, "color": "#3b82f6", "deadline": "2026-07", "ai_forecast": "Tiến độ đạt 38%, cần tiết kiệm thêm 1.500.000đ/tháng."},
            {"id": "G_3", "name": "Mua laptop mới", "icon": "laptop", "target": 25000000, "target_amount": 25000000, "current": 15000000, "current_amount": 15000000, "color": "#a855f7", "deadline": "2026-09", "ai_forecast": "Tiến độ đạt 60%, duy trì tiến độ hiện tại để mua đúng kế hoạch."}
        ]
        update_user_field(user['id'], 'savings_goals', savings_goals)
    else:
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
    return render_template('profile.html', user=user, providers=providers)

@app.route('/api/profile/update', methods=['POST'])
@login_required
def api_profile_update():
    user = get_current_user() or session['user']
    user_id = user['id']
    data = request.get_json() or {}
    
    full_name = data.get('full_name', '').strip()
    email = data.get('email', '').strip()
    phone = data.get('phone', '').strip()
    occupation = data.get('occupation', '').strip()
    monthly_income_raw = data.get('monthly_income', 0)
    try:
        monthly_income = float(monthly_income_raw)
    except (ValueError, TypeError):
        monthly_income = user.get('monthly_income', 18000000)

    updates = {}
    if full_name:
        updates['full_name'] = full_name
    if email:
        updates['email'] = email
    if phone:
        updates['phone'] = phone
    if occupation:
        updates['occupation'] = occupation
    if monthly_income > 0:
        updates['monthly_income'] = monthly_income

    updated_user = update_user(user_id, updates)
    if updated_user:
        session['user'] = sanitize_user(updated_user)
        log_action(
            actor=user['username'],
            action="Cập nhật thông tin cá nhân",
            target="Hồ sơ người dùng",
            result="Success",
            details=f"Cập nhật: {list(updates.keys())}"
        )
        return jsonify({"status": "success", "message": "Cập nhật thông tin thành công!", "user": sanitize_user(updated_user)})
    return jsonify({"status": "error", "message": "Không thể cập nhật hồ sơ!"}), 400

@app.route('/api/profile/change-password', methods=['POST'])
@login_required
def api_profile_change_password():
    user = get_current_user() or session['user']
    user_id = user['id']
    data = request.get_json() or {}

    old_password = data.get('old_password', '').strip()
    new_password = data.get('new_password', '').strip()

    if not new_password or len(new_password) < 4:
        return jsonify({"status": "error", "message": "Mật khẩu mới phải có ít nhất 4 ký tự!"}), 400

    matched = get_user_by_id(user_id)
    if not matched:
        return jsonify({"status": "error", "message": "Người dùng không tồn tại!"}), 404
    auth_check = authenticate_user(user.get("username"), old_password)
    if not auth_check.get("success"):
        return jsonify({"status": "error", "message": "Mật khẩu hiện tại không chính xác!"}), 400

    reset_user_password(user_id, new_password)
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
    """Đồng bộ giao dịch và số dư tài khoản ngân hàng liên kết qua Open API v2.1."""
    data = request.get_json() or {}
    bank_query = (data.get('bank') or data.get('bank_id') or 'VCB').strip()
    bank_query_lower = bank_query.lower()
    user = get_current_user() or session['user']
    user_id = user['id']

    wallets = user.get('wallets', [])
    target_wallet = None
    for w in wallets:
        if bank_query_lower in w.get('name', '').lower() or \
           bank_query_lower in w.get('provider', '').lower() or \
           bank_query_lower == str(w.get('bank_id', '')).lower() or \
           bank_query_lower == str(w.get('id', '')).lower():
            target_wallet = w
            break

    # Kiểm tra consent tương ứng
    existing_consent = next((c for c in user.get('consents', []) if 
                             c.get('bank_id', '').lower() == bank_query_lower or 
                             bank_query_lower in c.get('bank_name', '').lower()), None)

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

    if target_wallet:
        target_wallet['lastSyncedAt'] = now_str
        target_wallet['updatedAt'] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        update_user_field(user_id, 'wallets', wallets)
        session['user'] = get_user_by_id(user_id)
        session['user_wallets'] = wallets
        session.modified = True

        bank_display = target_wallet.get('provider') or target_wallet.get('name')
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

    # Nếu ví chưa có nhưng có consent -> tìm ví theo consentId
    if existing_consent and existing_consent.get('status') == 'ACTIVE':
        for w in wallets:
            if w.get('consentId') == existing_consent.get('consent_id'):
                w['lastSyncedAt'] = now_str
                w['updatedAt'] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
                target_wallet = w
                break
        if target_wallet:
            update_user_field(user_id, 'wallets', wallets)
            session['user'] = get_user_by_id(user_id)
            session['user_wallets'] = wallets
            session.modified = True
            return jsonify({
                "status": "success",
                "success": True,
                "bank": existing_consent.get('bank_name'),
                "wallet_id": target_wallet.get('id'),
                "new_transactions": 0,
                "current_balance": target_wallet.get('currentBalance', 0),
                "last_synced": now_str,
                "message": f"Đã đồng bộ dữ liệu mới nhất từ {existing_consent.get('bank_name')}!"
            })

    # Nếu chưa có consent -> Liên kết mới tự động
    result = simulate_bank_connection(bank_query.upper(), consent_confirmed=True)
    if result.get('success'):
        new_consent = result['consent']
        new_wallet = result['wallet']
        updated_consents = [new_consent] + [c for c in user.get('consents', []) if c.get('bank_id') != new_consent['bank_id']]
        updated_wallets = [new_wallet] + [w for w in user.get('wallets', []) if w.get('id') != new_wallet['id']]
        update_user(user_id, {
            "consents": updated_consents,
            "wallets": updated_wallets
        })
        session['user'] = get_user_by_id(user_id)
        session['user_wallets'] = updated_wallets
        session.modified = True
        log_action(
            actor=user['username'],
            action="Liên kết Open Banking thành công",
            target=result.get('bank', bank_query),
            result="Success",
            details="Kết nối và đồng bộ lịch sử giao dịch qua Open API v2.1"
        )
        return jsonify({
            "status": "success",
            "success": True,
            "bank": result.get('bank', bank_query),
            "wallet_id": new_wallet.get('id'),
            "new_transactions": 0,
            "current_balance": new_wallet.get('currentBalance', 0),
            "last_synced": now_str,
            "message": f"Đã liên kết và đồng bộ thành công với {result.get('bank', bank_query)}!"
        })

    return jsonify({"status": "error", "success": False, "message": "Không tìm thấy thông tin ngân hàng cần đồng bộ"}), 404

@app.route('/api/open-banking/connect', methods=['POST'])
@login_required
def api_open_banking_connect():
    """
    Quy trình kết nối Open Banking API & Ví điện tử đầy đủ chuẩn Nghị định 13:
    - Nhận thông tin tài khoản, ngân hàng, scopes
    - Bắt buộc kiểm tra consent_confirmed
    - Lưu ủy quyền Consent vào users.json với thời hạn 90 ngày
    - Tự động sinh Ví 'Đã kết nối' vào danh sách ví
    - Ghi nhận Audit Log an ninh hệ thống
    """
    data = request.get_json() or {}
    bank_id = (data.get('bank_id') or 'VCB').strip()
    account_no = (data.get('account_no') or '').strip()
    custom_balance = data.get('initialBalance')
    try:
        if custom_balance is not None and str(custom_balance).strip() != '':
            custom_balance = float(str(custom_balance).replace('.', '').replace(',', ''))
    except (TypeError, ValueError):
        custom_balance = None
        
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

    user = get_current_user() or session['user']
    user_id = user['id']

    new_consent = result['consent']
    existing_consents = [c for c in user.get('consents', []) if c.get('bank_id') != new_consent['bank_id']]
    updated_consents = [new_consent] + existing_consents

    new_wallet = result['wallet']
    existing_wallets = [
        w for w in user.get('wallets', []) 
        if w.get('id') != new_wallet['id'] 
        and w.get('consentId') != new_consent['consent_id']
        and w.get('provider') != new_wallet.get('provider')
        and w.get('bank_id') != new_wallet.get('bank_id')
    ]
    updated_wallets = [new_wallet] + existing_wallets

    update_user(user_id, {
        "consents": updated_consents,
        "wallets": updated_wallets
    })
    session['user'] = get_user_by_id(user_id)
    session['user_wallets'] = updated_wallets
    session.modified = True

    log_action(
        actor=user['username'],
        action="Liên kết Open Banking thành công",
        target=f"{new_consent['bank_name']} ({new_consent['account_no']})",
        result="Success",
        details=f"Cấp quyền AIS 90 ngày theo Nghị định 13/2023/NĐ-CP & Thông tư 64/2024/TT-NHNN. ID: {new_consent['consent_id']}"
    )

    return jsonify({
        "success": True,
        "status": "success",
        "message": f"Liên kết thành công với {new_consent['bank_name']}!",
        "bank_name": new_consent['bank_name'],
        "consent": new_consent,
        "wallet": new_wallet,
        "wallets": updated_wallets,
        "user": session['user']
    })

# ==========================================================================
# 10b. Open Banking Bank Sync & Webhook Simulation (Demo Flow)
# ==========================================================================

@app.route('/api/open-banking/simulate-transaction', methods=['POST'])
@login_required
def api_simulate_bank_transaction():
    """
    Luồng Demo: Mô phỏng phát sinh giao dịch mới từ ngân hàng (Webhook Event).
    - Tự động gọi FinLab AI Categorizer phân tích ngữ nghĩa tiếng Việt
    - Gán rổ ngân sách (Needs/Wants/Savings) & tính confidence score
    - Kiểm tra chi tiêu bốc đồng (ban đêm) hoặc dịch vụ số định kỳ (Subscription)
    - Trừ/cộng số dư của ví ngân hàng tương ứng thời gian thực
    - Thêm vào sổ giao dịch và cập nhật ngân sách
    """
    data = request.get_json() or {}
    bank_name = (data.get('bank') or 'Vietcombank').strip()
    try:
        amount = float(str(data.get('amount', 45000)).replace('.', '').replace(',', ''))
    except (ValueError, TypeError):
        amount = 45000.0
    txn_type = (data.get('type') or 'OUTFLOW').strip().upper()
    description = (data.get('description') or 'Cà phê Highlands').strip()

    user = get_current_user() or session['user']
    user_id = user['id']

    # 1. Phân loại qua AI NLP Categorizer
    cat_result = categorize_transaction(description, txn_type=txn_type)

    # 2. Sinh mã tham chiếu và giao dịch ngân hàng
    bank_prefix = "VCB"
    if "techcom" in bank_name.lower():
        bank_prefix = "TCB"
    elif "mb" in bank_name.lower():
        bank_prefix = "MBB"
    elif "vietin" in bank_name.lower():
        bank_prefix = "CTG"
    elif "momo" in bank_name.lower():
        bank_prefix = "MOMO"

    now_dt = datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    ref_code = f"{bank_prefix}.{now_dt.strftime('%Y%m%d%H%M%S')}.{int(time.time()%1000)}"

    new_txn = {
        "id": f"TXN_OB_{int(time.time()*1000)}",
        "timestamp": now_str,
        "bank": bank_name,
        "account_number": "••• " + ref_code[-4:],
        "type": txn_type,
        "amount": amount,
        "description": description,
        "reference_code": ref_code,
        "ai_category": cat_result["category"],
        "ai_bucket": cat_result["bucket"],
        "ai_confidence": cat_result["confidence_score"],
        "is_night_spending": cat_result.get("is_night_spending", False),
        "is_subscription": cat_result.get("is_subscription", False),
        "source": "OPEN_BANKING_WEBHOOK"
    }

    # 3. Lưu vào custom_transactions
    custom_txns = user.get('custom_transactions') or session.get('custom_transactions', [])
    updated_txns = [new_txn] + custom_txns
    update_user_field(user_id, 'custom_transactions', updated_txns)
    session['custom_transactions'] = updated_txns

    # 4. Cập nhật số dư của ví ngân hàng tương ứng
    wallets = user.get('wallets', [])
    target_wallet = None
    for w in wallets:
        if (bank_name.lower() in w.get('name', '').lower() or 
            bank_name.lower() in w.get('provider', '').lower() or 
            bank_prefix.upper() == str(w.get('bank_id', '')).upper()):
            target_wallet = w
            break

    updated_balance = None
    if target_wallet:
        old_bal = float(target_wallet.get('currentBalance', 0))
        if txn_type == 'OUTFLOW':
            target_wallet['currentBalance'] = max(0, old_bal - amount)
        else:
            target_wallet['currentBalance'] = old_bal + amount
        target_wallet['lastSyncedAt'] = now_dt.strftime("%Y-%m-%d %H:%M")
        update_user_field(user_id, 'wallets', wallets)
        session['user_wallets'] = wallets
        updated_balance = target_wallet['currentBalance']

    session['user'] = get_user_by_id(user_id)
    session.modified = True

    # 5. Ghi Audit Log chuẩn Nghị định 13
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
        "wallet_id": target_wallet.get('id') if target_wallet else None,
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
    data = request.get_json() or {}
    user_message = data.get('message', '').strip()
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
        log_action(
            actor=user.get('username') or user.get('id', 'user'),
            action='AI Chatbot Hybrid (Ẩn danh PII - NĐ 13)',
            target=meta.get('engine', 'rule-based-offline'),
            result='Success',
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
# 11. Wallet API (Persisted in users.json to avoid session cookie overflow)
# ==========================================================================
@app.route('/api/wallets', methods=['GET'])
@login_required
def api_get_wallets():
    """Trả về danh sách ví của người dùng hiện tại từ users.json."""
    user = get_current_user() or session['user']
    wallets_list = user.get('wallets') or session.get('user_wallets', [])
    return jsonify({"success": True, "wallets": wallets_list})

@app.route('/api/wallets', methods=['POST'])
@login_required
def api_add_wallet():
    """Thêm ví mới vào danh sách và lưu vào users.json."""
    data = request.get_json() or {}
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({"success": False, "error": "Tên ví là bắt buộc!"}), 400
    balance_raw = data.get('initialBalance', 0)
    try:
        balance = float(str(balance_raw).replace('.', '').replace(',', ''))
        if balance < 0:
            return jsonify({"success": False, "error": "Số dư không được âm!"}), 400
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Số dư không hợp lệ!"}), 400

    client_id = (data.get('id') or '').strip()
    import re as _re
    if not client_id or not _re.match(r'^[A-Za-z0-9_\-]{1,64}$', client_id):
        client_id = f"W_{int(time.time()*1000)}"

    wallet = {
        "id": client_id,
        "name": name,
        "type": data.get('type', 'other'),
        "provider": (data.get('provider') or '').strip(),
        "initialBalance": balance,
        "currentBalance": balance,
        "managementMode": data.get('managementMode', 'manual'),
        "connectionStatus": data.get('connectionStatus', 'none'),
        "consentId": data.get('consentId'),
        "note": (data.get('note') or '').strip(),
        "createdAt": data.get('createdAt') or time.strftime('%Y-%m-%dT%H:%M:%S'),
        "updatedAt": time.strftime('%Y-%m-%dT%H:%M:%S'),
    }
    
    user = get_current_user() or session['user']
    user_id = user['id']
    current_wallets = user.get('wallets') or session.get('user_wallets', [])
    existing_ids = [w['id'] for w in current_wallets]
    if client_id in existing_ids:
        updated_wallets = [wallet if w['id'] == client_id else w for w in current_wallets]
    else:
        updated_wallets = current_wallets + [wallet]

    update_user_field(user_id, 'wallets', updated_wallets)
    session['user_wallets'] = updated_wallets
    session.modified = True
    return jsonify({"success": True, "wallet": wallet, "wallets": updated_wallets}), 201

@app.route('/api/wallets/<wallet_id>', methods=['PUT'])
@login_required
def api_update_wallet(wallet_id):
    """Cập nhật thông tin ví."""
    data = request.get_json() or {}
    user = get_current_user() or session['user']
    user_id = user['id']
    wallets_list = user.get('wallets') or session.get('user_wallets', [])
    updated = None
    new_list = []
    for w in wallets_list:
        if w.get('id') == wallet_id:
            if 'name' in data:
                w['name'] = (data['name'] or '').strip()
            if 'type' in data:
                w['type'] = data['type']
            if 'provider' in data:
                w['provider'] = (data['provider'] or '').strip()
            if 'note' in data:
                w['note'] = (data['note'] or '').strip()
            if 'currentBalance' in data:
                try:
                    bal = float(str(data['currentBalance']).replace('.', '').replace(',', ''))
                    if bal >= 0:
                        w['currentBalance'] = bal
                except (TypeError, ValueError):
                    pass
            w['updatedAt'] = time.strftime('%Y-%m-%dT%H:%M:%S')
            updated = w
        new_list.append(w)
    if not updated:
        return jsonify({"success": False, "error": "Không tìm thấy ví!"}), 404
        
    update_user_field(user_id, 'wallets', new_list)
    session['user_wallets'] = new_list
    session.modified = True
    return jsonify({"success": True, "wallet": updated})

@app.route('/api/wallets/<wallet_id>', methods=['DELETE'])
@login_required
def api_delete_wallet(wallet_id):
    """Xóa ví theo ID."""
    user = get_current_user() or session['user']
    user_id = user['id']
    wallets_list = user.get('wallets') or session.get('user_wallets', [])
    new_list = [w for w in wallets_list if w.get('id') != wallet_id]
    if len(new_list) == len(wallets_list):
        return jsonify({"success": False, "error": "Không tìm thấy ví!"}), 404
        
    update_user_field(user_id, 'wallets', new_list)
    session['user_wallets'] = new_list
    session.modified = True
    return jsonify({"success": True})

@app.route('/api/wallets/transfer', methods=['POST'])
@login_required
def api_transfer_wallet():
    """Atomically update wallet balances and record both sides of a transfer."""
    data = request.get_json() or {}
    from_id = (data.get('fromId') or '').strip()
    to_id   = (data.get('toId')   or '').strip()
    try:
        amount = float(str(data.get('amount', 0)).replace('.', '').replace(',', ''))
    except (TypeError, ValueError):
        amount = 0

    if not from_id or not to_id:
        return jsonify({"success": False, "error": "Thiếu thông tin ví!"}), 400
    if from_id == to_id:
        return jsonify({"success": False, "error": "Ví nguồn và ví đích không được giống nhau!"}), 400
    if amount <= 0 or not amount.is_integer():
        return jsonify({"success": False, "error": "Số tiền phải lớn hơn 0!"}), 400

    user = get_current_user() or session['user']
    user_id = user['id']
    with session_scope() as db:
        from_w = db.query(Wallet).filter_by(id=from_id, user_id=user_id).with_for_update().first()
        to_w = db.query(Wallet).filter_by(id=to_id, user_id=user_id).with_for_update().first()
        if not from_w:
            return jsonify({"success": False, "error": "Không tìm thấy ví nguồn!"}), 404
        if not to_w:
            return jsonify({"success": False, "error": "Không tìm thấy ví đích!"}), 404
        if from_w.current_balance < int(amount):
            return jsonify({"success": False, "error": f"Số dư ví '{from_w.wallet_name}' không đủ!"}), 400
        from_w.current_balance -= int(amount)
        to_w.current_balance += int(amount)
        transfer_time = datetime.now().isoformat(timespec="seconds")
        transfer_id = uuid.uuid4().hex
        db.add_all([
            Transaction(
                id=f"TRANSFER_{transfer_id}_OUT",
                wallet_id=from_w.id,
                timestamp=transfer_time,
                type="OUTFLOW",
                amount=int(amount),
                description=f"Chuyển nội bộ đến {to_w.wallet_name}",
                source="MANUAL",
            ),
            Transaction(
                id=f"TRANSFER_{transfer_id}_IN",
                wallet_id=to_w.id,
                timestamp=transfer_time,
                type="INFLOW",
                amount=int(amount),
                description=f"Chuyển nội bộ từ {from_w.wallet_name}",
                source="MANUAL",
            ),
        ])
        from_balance = from_w.current_balance
        to_balance = to_w.current_balance
    session['user_wallets'] = get_user_by_id(user_id).get("wallets", [])
    session.modified = True
    return jsonify({
        "success": True,
        "fromBalance": from_balance,
        "toBalance": to_balance,
    })

# ==========================================================================
# 11. QR Code Endpoint - Tạo QR code để mở trên điện thoại
# ==========================================================================
@app.route('/qr')
def generate_qr_code():
    """Tạo QR code để điện thoại scan mở ứng dụng."""
    try:
        # Lấy IP address local
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
    except Exception:
        local_ip = 'localhost'
    
    port = int(os.environ.get('PORT', 5000))
    mobile_url = f'http://{local_ip}:{port}'
    
    if qrcode is None:
        return jsonify({'error': 'Thư viện qrcode chưa được cài đặt. Chạy: pip install qrcode'}), 501

    # Tạo QR code
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=10,
        border=4,
    )
    qr.add_data(mobile_url)
    qr.make(fit=True)
    
    img = qr.make_image(fill_color="black", back_color="white")
    
    # Chuyển hình ảnh thành bytes
    img_io = io.BytesIO()
    img.save(img_io, 'PNG')
    img_io.seek(0)
    
    return send_file(img_io, mimetype='image/png')

@app.route('/mobile-access')
def mobile_access():
    """Trang hiển thị QR code để điện thoại scan."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
    except Exception:
        local_ip = 'localhost'
    
    port = int(os.environ.get('PORT', 5000))
    mobile_url = f'http://{local_ip}:{port}'
    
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
