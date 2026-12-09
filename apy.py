from flask import Flask, request, jsonify, send_from_directory, abort, send_file, redirect
from flask_cors import CORS
from werkzeug.security import generate_password_hash, check_password_hash
import sqlite3
import os
import base64
import hashlib
import hmac
import webbrowser
import json
import uuid
import re
import smtplib
import logging
import urllib.request
import urllib.parse
from email.message import EmailMessage
from datetime import datetime, timedelta, timezone
from functools import wraps
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

app = Flask(__name__, static_folder='.', static_url_path='')
CORS(app)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HTML_DIR = os.path.join(BASE_DIR, 'html')
DATABASE_DIR = os.path.join(BASE_DIR, 'database')
BACKUP_DIR = os.path.join(DATABASE_DIR, 'backups')
os.makedirs(DATABASE_DIR, exist_ok=True)
os.makedirs(BACKUP_DIR, exist_ok=True)
DB_NAME = os.path.join(DATABASE_DIR, 'dormfinder.db')
HTML_PAGES = {
    'admin-dashboard', 'browser', 'index', 'owner-dashboard',
    'signin', 'signup', 'student-dashboard', 'forgot-password', 'reset-password'
}

# ── Admin account (stored in the users table, password is hashed) ──
ADMIN_EMAIL = 'admin@gmail.com'          # sign in with Admin@gmail.com (emails are case-insensitive here)
ADMIN_PASSWORD = 'admin123'
ADMIN_NAME = 'Admin'

DEFAULT_TOKEN_SECRET = 'dormfinder-dev-secret-change-me'
TOKEN_MAX_AGE = 60 * 60 * 12  # 12 hours
PASSWORD_RESET_MAX_AGE = 60 * 60  # 1 hour


def _load_env_file():
    """Tiny .env reader so we do not need python-dotenv. Real environment variables win."""
    # Keep local secrets beside the database files; retain root fallbacks for older setups.
    candidates = (
        os.path.join(DATABASE_DIR, '.env'), os.path.join(DATABASE_DIR, 'env'),
        os.path.join(BASE_DIR, '.env'), os.path.join(BASE_DIR, 'env'))
    path = next((p for p in candidates if os.path.isfile(p)), None)
    if not path:
        return
    with open(path, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = line.split('=', 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env_file()

APP_ENV = (os.environ.get('DORMFINDER_ENV') or os.environ.get('FLASK_ENV') or 'development').strip().lower()
TOKEN_SECRET = os.environ.get('DORMFINDER_SECRET', DEFAULT_TOKEN_SECRET).strip() or DEFAULT_TOKEN_SECRET
if APP_ENV in ('production', 'prod') and TOKEN_SECRET == DEFAULT_TOKEN_SECRET:
    raise RuntimeError(
        'DORMFINDER_SECRET must be set to a strong unique value when DORMFINDER_ENV=production.'
    )
token_serializer = URLSafeTimedSerializer(TOKEN_SECRET)

SMTP_HOST = os.environ.get('DORMFINDER_SMTP_HOST', '').strip()
SMTP_PORT = int(os.environ.get('DORMFINDER_SMTP_PORT', '587') or 587)
SMTP_USER = os.environ.get('DORMFINDER_SMTP_USER', '').strip()
SMTP_PASS = os.environ.get('DORMFINDER_SMTP_PASS', '').strip()
SMTP_FROM = os.environ.get('DORMFINDER_SMTP_FROM', SMTP_USER or 'noreply@dormfinder.local').strip()
SMTP_USE_TLS = os.environ.get('DORMFINDER_SMTP_TLS', '1').strip().lower() in ('1', 'true', 'yes')
EMAIL_ENABLED = bool(SMTP_HOST and SMTP_FROM)

@app.before_request
def block_private_files():
    # static_folder='.' would otherwise let anyone download the database and the source code
    p = request.path.lower()
    if p.endswith(('.db', '.py', '.sqlite', '.sqlite3', '.env', '.gitignore')) or p == '/env' or p.startswith('/private_uploads') or p.startswith('/database/'):
        abort(404)

def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        header = request.headers.get('Authorization', '')
        token = header[7:] if header.startswith('Bearer ') else ''
        try:
            payload = token_serializer.loads(token, max_age=TOKEN_MAX_AGE)
        except (BadSignature, SignatureExpired):
            return jsonify({'success': False, 'message': 'Admin sign-in required.'}), 401
        if payload.get('role') != 'admin':
            return jsonify({'success': False, 'message': 'Admin access only.'}), 403
        conn = sqlite3.connect(DB_NAME)
        account = conn.execute("SELECT role, COALESCE(active,1), archived_at FROM users WHERE lower(email)=lower(?)", (payload.get('email'),)).fetchone()
        conn.close()
        if not account or account[0] != 'admin' or not account[1] or account[2]:
            return jsonify({'success': False, 'message': 'Admin sign-in required.'}), 401
        return fn(*args, **kwargs)
    return wrapper

def token_identity(required_role=None):
    header = request.headers.get('Authorization', '')
    token = header[7:] if header.startswith('Bearer ') else ''
    try:
        payload = token_serializer.loads(token, max_age=TOKEN_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    if required_role and payload.get('role') != required_role:
        return None
    conn = sqlite3.connect(DB_NAME)
    user = conn.execute('SELECT role, COALESCE(active,1), archived_at FROM users WHERE lower(email)=lower(?)', (payload.get('email'),)).fetchone()
    conn.close()
    if not user or not user[1] or user[2] or user[0] != payload.get('role'):
        return None
    return payload

# ══════════════════════════════════════════════════════════════════════════
# Ownership documents, monthly 3% commission payments and reports
# ══════════════════════════════════════════════════════════════════════════
COMMISSION_RATE = 0.03                 # 3% of the monthly room rent, billed each month
MAX_DOC_BYTES = 5 * 1024 * 1024        # 5 MB per document
DOC_TYPES = {'tct': 'TCT (land title)', 'valid_id': 'Valid ID'}
PUBLIC_LISTING_SQL = "(EXISTS (SELECT 1 FROM commissions c WHERE c.property_id=p.id AND c.status='waived') OR EXISTS (SELECT 1 FROM monthly_commission_payments mcp WHERE mcp.property_id=p.id AND mcp.billing_month=strftime('%Y-%m','now','+8 hours') AND mcp.status='paid'))"
REPORT_CATEGORIES = [
    'Suspicious or fake listing', 'Wrong price or details', 'Scam or fraud attempt',
    'Rude or unsafe behavior', 'Bug or technical problem', 'Other'
]

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# Documents (TCT and valid ID) are now saved inside the database (property_documents.file_data).
# This old folder is only read once, to copy older files into the database. Nothing is written to it.
LEGACY_UPLOAD_DIR = os.path.join(BASE_DIR, 'private_uploads')   # still blocked from the web in apy.py


GCASH_ACCOUNT_NAME = os.environ.get('DORMFINDER_GCASH_NAME', '').strip()
GCASH_MOBILE_NUMBER = os.environ.get('DORMFINDER_GCASH_NUMBER', '').strip()
GCASH_QR_URL = os.environ.get('DORMFINDER_GCASH_QR_URL', '').strip()
PAYMONGO_SECRET_KEY = os.environ.get('DORMFINDER_PAYMONGO_SECRET_KEY', '').strip()
PUBLIC_APP_URL = os.environ.get('DORMFINDER_PUBLIC_URL', 'http://127.0.0.1:5000').strip().rstrip('/')
ORS_API_KEY = os.environ.get('ORS_API_KEY', '').strip()


def email_configured():
    return EMAIL_ENABLED


def send_app_email(to_email, subject, text_body):
    """Send a plain-text email when SMTP is configured. Never raises to callers."""
    to_email = (to_email or '').strip().lower()
    if not to_email or '@' not in to_email:
        return False
    if not EMAIL_ENABLED:
        logging.info('Email skipped (SMTP not configured): to=%s subject=%s', to_email, subject)
        return False
    try:
        msg = EmailMessage()
        msg['Subject'] = subject
        msg['From'] = SMTP_FROM
        msg['To'] = to_email
        msg.set_content(text_body)
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as server:
            if SMTP_USE_TLS:
                server.starttls()
            if SMTP_USER:
                server.login(SMTP_USER, SMTP_PASS)
            server.send_message(msg)
        return True
    except Exception as exc:
        logging.warning('Email send failed to %s: %s', to_email, exc)
        return False


def notify_user(to_email, subject, text_body):
    return send_app_email(to_email, subject, text_body)


def backup_database(label='manual'):
    """Copy the SQLite database into database/backups/. Returns the backup path."""
    if not os.path.isfile(DB_NAME):
        raise FileNotFoundError('Database file not found.')
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    safe_label = re.sub(r'[^a-zA-Z0-9_-]+', '-', (label or 'manual')).strip('-')[:40] or 'manual'
    dest = os.path.join(BACKUP_DIR, f'dormfinder-{stamp}-{safe_label}.db')
    src = sqlite3.connect(DB_NAME)
    try:
        dst = sqlite3.connect(dest)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return dest


# Verified St. Cecilia's College (Minglanilla) — OSM / Mapcarta / place listings converge here.
# Sources: Mapcarta OSM way 363758376 (~10.24467, 123.79432); place listings 10.244691, 123.794411.
SCC_LANDMARK_KEY = 'scc'
SCC_NAME = "St. Cecilia's College"
SCC_ADDRESS = 'Natalio B. Bacalso South National Highway, Minglanilla, Cebu, Philippines'
SCC_LAT = 10.244691
SCC_LON = 123.794411


def _paymongo_key_is_placeholder(key):
    value = (key or '').strip().lower()
    return (not value) or ('your_secret_key' in value) or value in {
        'sk_test_your_secret_key', 'sk_live_your_secret_key'
    }


# Local/dev checkout when no real PayMongo secret is configured.
PAYMONGO_MOCK = (
    os.environ.get('DORMFINDER_PAYMONGO_MOCK', '').strip().lower() in ('1', 'true', 'yes')
    or _paymongo_key_is_placeholder(PAYMONGO_SECRET_KEY)
)
PAYMONGO_READY = (not _paymongo_key_is_placeholder(PAYMONGO_SECRET_KEY)) or PAYMONGO_MOCK


def paymongo_request(method, path, payload=None, api_version='v2'):
    if _paymongo_key_is_placeholder(PAYMONGO_SECRET_KEY):
        raise RuntimeError('PayMongo is not configured. Add DORMFINDER_PAYMONGO_SECRET_KEY to database/.env.')
    body = json.dumps(payload).encode('utf-8') if payload is not None else None
    authorization = base64.b64encode((PAYMONGO_SECRET_KEY + ':').encode('utf-8')).decode('ascii')
    api_version = 'v1' if api_version == 'v1' else 'v2'
    req = urllib.request.Request(
        f'https://api.paymongo.com/{api_version}/' + path.lstrip('/'),
        data=body,
        headers={'Authorization': 'Basic ' + authorization, 'Content-Type': 'application/json'},
        method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=25) as response:
            return json.loads(response.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode('utf-8'))
            errors = detail.get('errors') or []
            message = errors[0].get('detail') if errors else ''
        except (ValueError, UnicodeDecodeError):
            message = ''
        raise ValueError(message or 'PayMongo could not process the checkout request.') from exc
    except urllib.error.URLError as exc:
        raise RuntimeError('Could not connect to PayMongo. Check the server internet connection.') from exc

def paymongo_paid_payment(session, expected_amount):
    data = session.get('data') or {}
    attrs = data.get('attributes') or {}
    if attrs.get('currency', 'PHP').upper() != 'PHP':
        return None
    # This app creates each referenced Checkout Session with GCash as its only method.
    # PayMongo may omit payment_method_types from a retrieved session, so don't reject
    # an otherwise verified paid payment just because that optional field is absent.
    method_types = attrs.get('payment_method_types')
    if method_types and 'gcash' not in method_types:
        return None
    payments = attrs.get('payments') or []
    if isinstance(payments, dict):
        payments = payments.get('data') or []
    for payment in payments:
        if not isinstance(payment, dict):
            continue
        payment = payment.get('data') or payment
        payment_attrs = payment.get('attributes') or payment
        if payment_attrs.get('status') == 'paid' and int(payment_attrs.get('amount') or 0) == expected_amount:
            if payment_attrs.get('currency', 'PHP').upper() == 'PHP':
                return payment
    intent_attrs = attrs.get('payment_intent', {}).get('attributes') or {}
    if intent_attrs.get('status') == 'succeeded' and int(intent_attrs.get('amount') or 0) == expected_amount:
        return {'id': '', 'attributes': {'status': 'paid', 'amount': expected_amount}}
    return None

def property_room_rent_total(conn, property_id):
    """Sum each priced, non-legacy room once; commission is not multiplied by capacity."""
    row = conn.execute('''SELECT COALESCE(SUM(monthly_rate),0) FROM rooms
        WHERE property_id=? AND status!='legacy_incomplete' AND monthly_rate>0''', (property_id,)).fetchone()
    return round(float(row[0] or 0), 2)


def billing_month_now():
    manila = timezone(timedelta(hours=8))
    return datetime.now(manila).strftime('%Y-%m')


def _valid_lat_lon(lat, lon):
    try:
        lat_f, lon_f = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat_f <= 90 and -180 <= lon_f <= 180):
        return None
    if abs(lat_f) < 1e-9 and abs(lon_f) < 1e-9:
        return None
    return lat_f, lon_f


def _coords_match(lat_a, lon_a, lat_b, lon_b, tol=1e-5):
    a = _valid_lat_lon(lat_a, lon_a)
    b = _valid_lat_lon(lat_b, lon_b)
    if not a or not b:
        return False
    return abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol


def ensure_scc_landmark(conn):
    """Keep the fixed SCC destination row in SQLite for the whole app."""
    conn.execute('''CREATE TABLE IF NOT EXISTS app_landmarks (
        key TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        address TEXT NOT NULL,
        lat REAL NOT NULL,
        lon REAL NOT NULL,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    conn.execute('''CREATE TABLE IF NOT EXISTS scc_walking_routes (
        property_id INTEGER PRIMARY KEY,
        property_lat REAL NOT NULL,
        property_lon REAL NOT NULL,
        school_lat REAL NOT NULL,
        school_lon REAL NOT NULL,
        distance_m REAL NOT NULL,
        duration_s REAL NOT NULL,
        geometry_json TEXT NOT NULL,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(property_id) REFERENCES properties(id)
    )''')
    conn.execute(
        '''INSERT INTO app_landmarks(key, name, address, lat, lon, updated_at)
           VALUES(?,?,?,?,?,datetime('now'))
           ON CONFLICT(key) DO UPDATE SET
             name=excluded.name, address=excluded.address,
             lat=excluded.lat, lon=excluded.lon, updated_at=datetime('now')''',
        (SCC_LANDMARK_KEY, SCC_NAME, SCC_ADDRESS, SCC_LAT, SCC_LON))


def get_scc_landmark(conn=None):
    own = conn is None
    if own:
        conn = sqlite3.connect(DB_NAME)
        conn.row_factory = sqlite3.Row
    try:
        ensure_scc_landmark(conn)
        row = conn.execute('SELECT key,name,address,lat,lon FROM app_landmarks WHERE key=?',
                           (SCC_LANDMARK_KEY,)).fetchone()
        if not row:
            return {'key': SCC_LANDMARK_KEY, 'name': SCC_NAME, 'address': SCC_ADDRESS,
                    'lat': SCC_LAT, 'lon': SCC_LON}
        return {'key': row['key'], 'name': row['name'], 'address': row['address'],
                'lat': float(row['lat']), 'lon': float(row['lon'])}
    finally:
        if own:
            conn.close()


def invalidate_scc_walking_route(conn, property_id):
    conn.execute('DELETE FROM scc_walking_routes WHERE property_id=?', (int(property_id),))


def _foot_walking_route(origin_lon, origin_lat, dest_lon, dest_lat):
    """Actual pedestrian route via public OSRM (no API key). Returns distance_m, duration_s, geometry."""
    # Coordinate order for OSRM is lon,lat — same as GeoJSON.
    path = (
        f'{float(origin_lon):.6f},{float(origin_lat):.6f};'
        f'{float(dest_lon):.6f},{float(dest_lat):.6f}'
    )
    url = (
        'https://router.project-osrm.org/route/v1/foot/'
        + path
        + '?overview=full&geometries=geojson&steps=false'
    )
    req = urllib.request.Request(
        url,
        headers={'Accept': 'application/json', 'User-Agent': 'DormFinder/1.0 (SCC walking routes)'},
        method='GET',
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as response:
            data = json.loads(response.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        raw = ''
        try:
            raw = exc.read().decode('utf-8', 'replace')
            detail = json.loads(raw)
            message = detail.get('message') or raw[:240]
        except (ValueError, UnicodeDecodeError, AttributeError):
            message = raw[:240] if raw else ''
        if exc.code == 429:
            raise RuntimeError('Walking route service rate limit reached. Try again shortly.') from exc
        raise RuntimeError(message or f'Walking route request failed ({exc.code}).') from exc
    except urllib.error.URLError as exc:
        raise RuntimeError('Could not reach the walking route service. Check the server internet connection.') from exc

    if (data.get('code') or '').lower() not in ('ok',):
        raise ValueError(
            data.get('message')
            or "No walking route was found between this dormitory and St. Cecilia's College."
        )
    routes = data.get('routes') or []
    if not routes:
        raise ValueError("No walking route was found between this dormitory and St. Cecilia's College.")
    route = routes[0]
    distance_m = route.get('distance')
    duration_s = route.get('duration')
    geometry = route.get('geometry')
    if distance_m is None or duration_s is None or not geometry:
        raise ValueError('Walking route service returned an incomplete route.')
    return {
        'distance_m': float(distance_m),
        'duration_s': float(duration_s),
        'geometry': geometry,
    }


def get_or_create_scc_walking_route(conn, property_id, include_geometry=True):
    """Return cached SCC walking route, refreshing from OSRM when missing or coordinates changed."""
    ensure_scc_landmark(conn)
    prop = conn.execute(
        'SELECT id, name, lat, lon FROM properties WHERE id=? AND deleted_at IS NULL',
        (int(property_id),)
    ).fetchone()
    if not prop:
        raise LookupError('Property not found.')
    coords = _valid_lat_lon(prop['lat'], prop['lon'])
    if not coords:
        raise ValueError('This property does not have a valid map pin yet.')
    prop_lat, prop_lon = coords
    school = get_scc_landmark(conn)
    school_coords = _valid_lat_lon(school['lat'], school['lon'])
    if not school_coords:
        raise RuntimeError("St. Cecilia's College coordinates are missing.")
    school_lat, school_lon = school_coords

    cached = conn.execute(
        'SELECT * FROM scc_walking_routes WHERE property_id=?', (int(property_id),)
    ).fetchone()
    if (cached and _coords_match(cached['property_lat'], cached['property_lon'], prop_lat, prop_lon)
            and _coords_match(cached['school_lat'], cached['school_lon'], school_lat, school_lon)):
        result = {
            'propertyId': int(property_id),
            'propertyName': prop['name'],
            'property': {'lat': prop_lat, 'lon': prop_lon},
            'school': school,
            'distanceM': float(cached['distance_m']),
            'durationS': float(cached['duration_s']),
            'cached': True,
            'orsConfigured': True,
            'routingProvider': 'osrm',
        }
        if include_geometry:
            result['geometry'] = json.loads(cached['geometry_json'])
        return result

    route = _foot_walking_route(prop_lon, prop_lat, school_lon, school_lat)
    geometry_json = json.dumps(route['geometry'])
    conn.execute(
        '''INSERT INTO scc_walking_routes(
               property_id, property_lat, property_lon, school_lat, school_lon,
               distance_m, duration_s, geometry_json, updated_at)
           VALUES(?,?,?,?,?,?,?,?,datetime('now'))
           ON CONFLICT(property_id) DO UPDATE SET
             property_lat=excluded.property_lat, property_lon=excluded.property_lon,
             school_lat=excluded.school_lat, school_lon=excluded.school_lon,
             distance_m=excluded.distance_m, duration_s=excluded.duration_s,
             geometry_json=excluded.geometry_json, updated_at=datetime('now')''',
        (int(property_id), prop_lat, prop_lon, school_lat, school_lon,
         route['distance_m'], route['duration_s'], geometry_json)
    )
    conn.commit()
    result = {
        'propertyId': int(property_id),
        'propertyName': prop['name'],
        'property': {'lat': prop_lat, 'lon': prop_lon},
        'school': school,
        'distanceM': route['distance_m'],
        'durationS': route['duration_s'],
        'cached': False,
        'orsConfigured': True,
        'routingProvider': 'osrm',
    }
    if include_geometry:
        result['geometry'] = route['geometry']
    return result


def attach_cached_walk_summaries(conn, props):
    """Attach cached walking summaries to property dicts without calling the router."""
    ensure_scc_landmark(conn)
    rows = conn.execute(
        'SELECT property_id, property_lat, property_lon, distance_m, duration_s FROM scc_walking_routes'
    ).fetchall()
    by_id = {int(r['property_id']): r for r in rows}
    for prop in props:
        cached = by_id.get(int(prop['id']))
        if cached and _coords_match(cached['property_lat'], cached['property_lon'], prop.get('lat'), prop.get('lon')):
            prop['walkDistanceM'] = float(cached['distance_m'])
            prop['walkDurationS'] = float(cached['duration_s'])
        else:
            prop['walkDistanceM'] = None
            prop['walkDurationS'] = None
    return props


def ensure_monthly_cycles(conn, owner_email=None):
    """Create this billing month's due row without charging or replacing prior months."""
    month = billing_month_now()
    sql = "SELECT id,owner_email,name FROM properties WHERE status='approved' AND archived_at IS NULL AND deleted_at IS NULL"
    args = ()
    if owner_email:
        sql += ' AND lower(owner_email)=lower(?)'
        args = (owner_email,)
    for prop in conn.execute(sql, args).fetchall():
        rent = property_room_rent_total(conn, prop['id'])
        if rent <= 0:
            continue
        legacy = conn.execute('SELECT status FROM commissions WHERE property_id=?', (prop['id'],)).fetchone()
        if legacy and legacy['status'] == 'waived':
            continue
        conn.execute('''INSERT OR IGNORE INTO monthly_commission_payments
            (property_id,owner_email,property_name,billing_month,rent_amount,rate,amount,status)
            VALUES(?,?,?,?,?,?,?,'unpaid')''',
            (prop['id'], prop['owner_email'].strip().lower(), prop['name'], month,
             rent, COMMISSION_RATE, round(rent * COMMISSION_RATE, 2)))
    conn.commit()
    return month


# ── File checks ────────────────────────────────────────────────────────────
def _sniff_type(head):
    """Check the real file content, not just the name. Returns (extension, mime) or None."""
    if head.startswith(b'%PDF'):
        return 'pdf', 'application/pdf'
    if head.startswith(b'\xff\xd8\xff'):
        return 'jpg', 'image/jpeg'
    if head.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png', 'image/png'
    return None


def _peso(centavos):
    return round(centavos / 100.0, 2)


def register_extras(app, DB_NAME, admin_required):
    def db():
        conn = sqlite3.connect(DB_NAME)
        conn.row_factory = sqlite3.Row
        return conn

    # ── Tables (new only; no existing table is changed) ───────────────────
    def init_extras_db():
        conn = sqlite3.connect(DB_NAME)
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS property_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            property_id INTEGER NOT NULL,
            owner_email TEXT NOT NULL,
            doc_type TEXT NOT NULL,
            original_name TEXT,
            stored_name TEXT NOT NULL DEFAULT '',
            mime TEXT,
            size INTEGER,
            file_data BLOB,
            uploaded_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(property_id, doc_type)
        )''')
        # Older databases: add the column that holds the file itself.
        try:
            c.execute('ALTER TABLE property_documents ADD COLUMN file_data BLOB')
        except sqlite3.OperationalError:
            pass   # the column already exists
        # Copy files saved in the old private_uploads folder into the database (only once per file).
        for row_id, stored in c.execute(
                "SELECT id, stored_name FROM property_documents WHERE file_data IS NULL AND stored_name != ''").fetchall():
            old_path = os.path.join(LEGACY_UPLOAD_DIR, os.path.basename(stored))
            if os.path.isfile(old_path):
                with open(old_path, 'rb') as fh:
                    c.execute('UPDATE property_documents SET file_data = ? WHERE id = ?',
                              (sqlite3.Binary(fh.read()), row_id))
        c.execute('''CREATE TABLE IF NOT EXISTS commissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            property_id INTEGER NOT NULL UNIQUE,
            owner_email TEXT NOT NULL,
            property_name TEXT,
            rent_amount REAL NOT NULL,
            rate REAL NOT NULL,
            amount REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'unpaid',
            payment_method TEXT,
            reference TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            paid_at TEXT
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS monthly_commission_payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            property_id INTEGER NOT NULL,
            owner_email TEXT NOT NULL,
            property_name TEXT NOT NULL,
            billing_month TEXT NOT NULL,
            rent_amount REAL NOT NULL,
            rate REAL NOT NULL,
            amount REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'unpaid',
            payment_method TEXT,
            payment_date TEXT,
            paid_at TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(property_id, billing_month)
        )''')
        for column in ('paymongo_checkout_id TEXT', 'paymongo_checkout_url TEXT',
                       'paymongo_reference TEXT', 'paymongo_payment_id TEXT',
                       "paymongo_api_version TEXT NOT NULL DEFAULT 'v2'"):
            try:
                c.execute('ALTER TABLE monthly_commission_payments ADD COLUMN ' + column)
            except sqlite3.OperationalError:
                pass
        c.execute('CREATE INDEX IF NOT EXISTS idx_monthly_commission_owner ON monthly_commission_payments(owner_email, billing_month)')
        c.execute("UPDATE commissions SET rate=?,amount=ROUND(rent_amount*?,2) WHERE status IN ('unpaid','for verification')",
                  (COMMISSION_RATE, COMMISSION_RATE))
        c.execute('''CREATE TABLE IF NOT EXISTS reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reporter_email TEXT NOT NULL,
            reporter_name TEXT,
            reporter_role TEXT,
            property_id INTEGER,
            property_name TEXT,
            category TEXT NOT NULL,
            details TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            admin_note TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            resolved_at TEXT
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS contact_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            email TEXT NOT NULL,
            subject TEXT NOT NULL,
            message TEXT NOT NULL,
            request_type TEXT NOT NULL DEFAULT 'general',
            property_id INTEGER,
            property_name TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            admin_note TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            resolved_at TEXT
        )''')
        conn.commit()
        conn.close()

    app.config['DF_INIT_EXTRAS'] = init_extras_db
    try:
        init_extras_db()
    except sqlite3.OperationalError:
        pass   # fresh database: apy.init_db() creates the base tables, then calls this again

    def requires_verification(conn, property_id):
        return True   # every listing needs the TCT and valid ID

    def approval_blocker(property_id):
        """Message explaining why a listing cannot be approved yet, or '' when it can."""
        conn = db()
        try:
            if not requires_verification(conn, property_id):
                return ''
            docs = {r['doc_type'] for r in conn.execute(
                'SELECT doc_type FROM property_documents WHERE property_id = ?', (property_id,))}
            if not set(DOC_TYPES) <= docs:
                return 'The owner has not uploaded both the TCT and the valid ID yet.'
            return ''
        finally:
            conn.close()

    app.config['DF_APPROVAL_BLOCKER'] = approval_blocker

    # ── Owner: documents ──────────────────────────────────────────────────
    def owned_property(conn, property_id, owner_email):
        return conn.execute('SELECT * FROM properties WHERE id = ? AND owner_email = ? AND deleted_at IS NULL',
                            (property_id, (owner_email or '').strip().lower())).fetchone()

    def doc_summary(conn, property_id):
        rows = conn.execute('SELECT doc_type, original_name, uploaded_at FROM property_documents WHERE property_id = ?',
                            (property_id,)).fetchall()
        return {r['doc_type']: {'name': r['original_name'], 'uploadedAt': r['uploaded_at']} for r in rows}

    @app.route('/api/properties/<int:prop_id>/documents', methods=['POST'])
    def upload_property_documents(prop_id):
        owner_email = (request.form.get('owner_email') or '').strip().lower()
        identity = token_identity('owner')
        if not identity or identity.get('email','').lower() != owner_email:
            return jsonify({'success': False, 'message': 'Owner sign-in required.'}), 401
        conn = db()
        try:
            if not owned_property(conn, prop_id, owner_email):
                return jsonify({'success': False, 'message': 'Property not found for this owner.'}), 404

            saved = 0
            for doc_type, label in DOC_TYPES.items():
                f = request.files.get(doc_type)
                if not f or not f.filename:
                    continue
                data = f.read(MAX_DOC_BYTES + 1)
                if len(data) > MAX_DOC_BYTES:
                    return jsonify({'success': False, 'message': f'{label} is larger than 5 MB.'}), 400
                kind = _sniff_type(data[:16])
                if not kind:
                    return jsonify({'success': False, 'message': f'{label} must be a PDF, JPG or PNG file.'}), 400
                ext, mime = kind
                # The file is saved in the database table. A new upload replaces the old one.
                conn.execute('DELETE FROM property_documents WHERE property_id = ? AND doc_type = ?', (prop_id, doc_type))
                conn.execute('''INSERT INTO property_documents
                    (property_id, owner_email, doc_type, original_name, stored_name, mime, size, file_data)
                    VALUES (?, ?, ?, ?, '', ?, ?, ?)''',
                    (prop_id, owner_email, doc_type, os.path.basename(f.filename)[:120], mime, len(data),
                     sqlite3.Binary(data)))
                saved += 1
            conn.commit()
            if not saved:
                return jsonify({'success': False, 'message': 'No document was uploaded.'}), 400
            return jsonify({'success': True, 'message': 'Documents uploaded.', 'documents': doc_summary(conn, prop_id)})
        finally:
            conn.close()

    # ── Owner: manual commission assessment ──────────────────────────────
    def commission_number(value):
        """Normalize legacy SQLite text amounts before arithmetic or JSON output."""
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            return 0.0

    def commission_row_to_dict(r):
        return {'id': r['id'], 'propertyId': r['property_id'], 'propertyName': r['property_name'],
                'ownerEmail': r['owner_email'], 'rent': commission_number(r['rent_amount']), 'rate': commission_number(r['rate']),
                'amount': commission_number(r['amount']), 'status': r['status'], 'method': r['payment_method'] or '',
                'reference': r['reference'] or '', 'referenceNumber': r['reference_number'] or '',
                'receiptNumber': r['receipt_number'] or '', 'paymentDate': r['payment_date'] or '',
                'paymentAmount': commission_number(r['payment_amount']), 'createdAt': r['created_at'], 'paidAt': r['paid_at']}

    def monthly_cycle_to_dict(r):
        return {'id': r['id'], 'propertyId': r['property_id'], 'propertyName': r['property_name'],
                'ownerEmail': r['owner_email'], 'billingMonth': r['billing_month'],
                'rent': commission_number(r['rent_amount']), 'rate': commission_number(r['rate']),
                'amount': commission_number(r['amount']), 'status': r['status'],
                'method': r['payment_method'] or '', 'paymentDate': r['payment_date'] or '',
                'paidAt': r['paid_at'], 'createdAt': r['created_at'],
                'paymentReference': r['paymongo_reference'] or '',
                'paymentId': r['paymongo_payment_id'] or '',
                'paymongoApiVersion': r['paymongo_api_version'] or 'v2',
                'paymongoCheckoutId': r['paymongo_checkout_id'] or '',
                'checkoutPending': bool(r['paymongo_checkout_id'] and r['status'] != 'paid')}

    def paymongo_checkout_request(row, method='GET'):
        """Use the API version that created this checkout; retry old v2 records through v1."""
        version = row['paymongo_api_version'] or 'v2'
        try:
            return paymongo_request(method, 'checkout_sessions/' + row['paymongo_checkout_id'], api_version=version), version
        except ValueError:
            if version != 'v2' or method.upper() != 'GET':
                raise
            result = paymongo_request(method, 'checkout_sessions/' + row['paymongo_checkout_id'], api_version='v1')
            return result, 'v1'

    def verify_monthly_checkout(conn, row):
        """Record a payment only after PayMongo returns a matching paid GCash payment."""
        if not row['paymongo_checkout_id'] or not row['paymongo_reference']:
            return False
        # Local mock checkouts are confirmed only by the mock complete route.
        if str(row['paymongo_checkout_id']).startswith('mock_cs_'):
            return row['status'] == 'paid'
        result, version = paymongo_checkout_request(row)
        checkout = result.get('data') or {}
        attrs = checkout.get('attributes') or {}
        if checkout.get('id') != row['paymongo_checkout_id'] or attrs.get('reference_number') != row['paymongo_reference']:
            raise ValueError('PayMongo checkout details did not match this commission.')
        payment = paymongo_paid_payment(result, int(round(float(row['amount']) * 100)))
        if not payment:
            return False
        if version != (row['paymongo_api_version'] or 'v2'):
            conn.execute('UPDATE monthly_commission_payments SET paymongo_api_version=? WHERE id=?', (version, row['id']))
        _record_verified_paymongo_payment(conn, row, row['paymongo_reference'], payment)
        return True

    @app.route('/api/commissions', methods=['GET'])
    def list_owner_commissions():
        email = (request.args.get('email') or '').strip().lower()
        identity = token_identity('owner')
        if not identity or identity.get('email','').lower() != email:
            return jsonify({'success': False, 'message': 'Owner sign-in required.'}), 401
        conn = db()
        try:
            rows = conn.execute('SELECT * FROM commissions WHERE owner_email = ?', (email,)).fetchall()
            out = {}
            for r in rows:
                out[str(r['property_id'])] = commission_row_to_dict(r)
            month = ensure_monthly_cycles(conn, email)
            monthly = {}
            cycles = conn.execute('''SELECT * FROM monthly_commission_payments
                WHERE lower(owner_email)=lower(?) AND billing_month<=?
                ORDER BY billing_month ASC,id ASC''', (email, month)).fetchall()
            for cycle in cycles:
                reconcile_paymongo_monthly_cycle(conn, cycle)
            if cycles:
                cycles = conn.execute('''SELECT * FROM monthly_commission_payments
                    WHERE lower(owner_email)=lower(?) AND billing_month<=?
                    ORDER BY billing_month ASC,id ASC''', (email, month)).fetchall()
            for cycle in cycles:
                key = str(cycle['property_id'])
                existing = monthly.get(key)
                if existing is None or (existing['status'] == 'paid' and cycle['status'] == 'unpaid'):
                    monthly[key] = monthly_cycle_to_dict(cycle)
                elif existing['status'] == 'paid' and cycle['billing_month'] == month:
                    monthly[key] = monthly_cycle_to_dict(cycle)
            account = conn.execute('SELECT gcash_account_name,gcash_mobile FROM users WHERE lower(email)=lower(?)', (email,)).fetchone()
            docs = {}
            for p in conn.execute('SELECT id FROM properties WHERE owner_email = ? AND deleted_at IS NULL', (email,)):
                docs[str(p['id'])] = doc_summary(conn, p['id'])
                docs[str(p['id'])]['_required'] = requires_verification(conn, p['id'])
            return jsonify({'success': True, 'commissions': out, 'monthlyPayments': monthly, 'billingMonth': month,
                            'gcashAccount': {'accountName': account['gcash_account_name'] or '', 'mobileNumber': account['gcash_mobile'] or ''} if account else {'accountName':'','mobileNumber':''},
                            'documents': docs, 'rate': COMMISSION_RATE,
                            'paymongoEnabled': PAYMONGO_READY,
                            'paymongoMode': 'test' if (PAYMONGO_MOCK or PAYMONGO_SECRET_KEY.startswith('sk_test_')) else 'live',
                            'gcash': {'accountName': GCASH_ACCOUNT_NAME, 'mobileNumber': GCASH_MOBILE_NUMBER, 'qrUrl': GCASH_QR_URL}})
        finally:
            conn.close()

    @app.route('/api/commissions/assessment', methods=['POST'])
    def create_commission_assessment():
        data = request.json or {}
        owner = (data.get('owner_email') or '').strip().lower()
        identity = token_identity('owner')
        if not identity or identity.get('email','').lower() != owner:
            return jsonify({'success': False, 'message': 'Owner sign-in required.'}), 401
        try: prop_id = int(data.get('property_id'))
        except (TypeError, ValueError): return jsonify({'success': False, 'message': 'Property ID required.'}), 400
        conn = db()
        try:
            prop = owned_property(conn, prop_id, owner)
            if not prop: return jsonify({'success': False, 'message': 'Property not found for this owner.'}), 404
            if prop['status'] != 'approved' or prop['archived_at']:
                return jsonify({'success': False, 'message': 'Commission payment is available after the administrator approves this listing.'}), 409
            prior = conn.execute('SELECT status FROM commissions WHERE property_id=?', (prop_id,)).fetchone()
            if prior and prior['status'] == 'waived':
                return jsonify({'success': False, 'message': 'The administrator has waived commission for this listing.'}), 409
            rent = property_room_rent_total(conn, prop_id)
            if rent <= 0:
                return jsonify({'success': False, 'message': 'Add a valid monthly rent to each room before loading this month’s commission.'}), 400
            month = billing_month_now()
            conn.execute('''INSERT OR IGNORE INTO monthly_commission_payments
                (property_id,owner_email,property_name,billing_month,rent_amount,rate,amount,status)
                VALUES(?,?,?,?,?,?,?,'unpaid')''',
                (prop_id, owner, prop['name'], month, rent, COMMISSION_RATE, round(rent * COMMISSION_RATE, 2)))
            conn.commit()
            row = conn.execute('''SELECT * FROM monthly_commission_payments
                WHERE property_id=? AND billing_month<=?
                ORDER BY CASE WHEN status='unpaid' THEN 0 ELSE 1 END,
                  CASE WHEN billing_month=? THEN 0 ELSE 1 END,billing_month ASC LIMIT 1''',
                (prop_id, month, month)).fetchone()
            account = conn.execute('SELECT gcash_account_name,gcash_mobile FROM users WHERE lower(email)=lower(?)', (owner,)).fetchone()
            result = monthly_cycle_to_dict(row)
            result['gcashAccountName'] = account['gcash_account_name'] or '' if account else ''
            result['gcashMobileNumber'] = account['gcash_mobile'] or '' if account else ''
            result['billingMonth'] = month
            result['paymongoEnabled'] = PAYMONGO_READY
            result['paymongoMode'] = 'test' if (PAYMONGO_MOCK or PAYMONGO_SECRET_KEY.startswith('sk_test_')) else 'live'
            return jsonify({'success': True, 'commission': result})
        finally: conn.close()

    @app.route('/api/commissions/gcash-account', methods=['POST'])
    def save_owner_gcash_account():
        identity = token_identity('owner')
        if not identity: return jsonify({'success': False, 'message': 'Owner sign-in required.'}), 401
        data = request.get_json(silent=True) or {}
        account_name = str(data.get('account_name') or '').strip()
        raw_mobile = str(data.get('mobile_number') or '').strip()
        digits = re.sub(r'\D', '', raw_mobile)
        if len(account_name) < 2 or len(account_name) > 80 or any(ord(ch) < 32 for ch in account_name):
            return jsonify({'success': False, 'message': 'Enter a GCash account name between 2 and 80 characters.'}), 400
        if digits.startswith('63') and len(digits) == 12: digits = '0' + digits[2:]
        elif len(digits) == 10 and digits.startswith('9'): digits = '0' + digits
        if not re.fullmatch(r'09\d{9}', digits):
            return jsonify({'success': False, 'message': 'Enter a valid Philippine mobile number, such as 09XXXXXXXXX.'}), 400
        mobile = '+63' + digits[1:]
        conn = db()
        try:
            conn.execute('UPDATE users SET gcash_account_name=?,gcash_mobile=? WHERE lower(email)=lower(?) AND role=\'owner\'',
                         (account_name, mobile, identity['email']))
            conn.commit()
            return jsonify({'success': True, 'message': 'GCash account details saved for this prototype. They are not verified with GCash.',
                            'gcashAccount': {'accountName': account_name, 'mobileNumber': mobile}})
        finally: conn.close()

    @app.route('/api/commissions/monthly/<int:cycle_id>/pay', methods=['POST'])
    def owner_pay_monthly_commission(cycle_id):
        identity = token_identity('owner')
        if not identity: return jsonify({'success': False, 'message': 'Owner sign-in required.'}), 401
        if not PAYMONGO_READY:
            return jsonify({'success': False, 'message': 'PayMongo is not configured. Add your secret test key to database/.env.'}), 503
        conn = db()
        try:
            month = billing_month_now()
            row = conn.execute('''SELECT c.*,p.status property_status,p.archived_at,u.fullname AS owner_fullname
                FROM monthly_commission_payments c JOIN properties p ON p.id=c.property_id
                JOIN users u ON lower(u.email)=lower(c.owner_email)
                WHERE c.id=? AND lower(c.owner_email)=lower(?) AND c.billing_month<=?''',
                (cycle_id, identity['email'], month)).fetchone()
            if not row: return jsonify({'success': False, 'message': 'This month’s commission payment was not found.'}), 404
            if row['property_status'] != 'approved' or row['archived_at']:
                return jsonify({'success': False, 'message': 'Only active, approved properties have a monthly payment due.'}), 409
            if row['status'] == 'paid':
                return jsonify({'success': True, 'paid': True, 'message': 'This month is already paid.'})
            reference = row['paymongo_reference'] or ('DFCOM-' + uuid.uuid4().hex.upper())
            if row['paymongo_checkout_id'] and row['paymongo_checkout_url']:
                if str(row['paymongo_checkout_id']).startswith('mock_cs_'):
                    return jsonify({'success': True, 'paid': False, 'checkoutUrl': row['paymongo_checkout_url']})
                try:
                    existing, api_version = paymongo_checkout_request(row)
                    if api_version != (row['paymongo_api_version'] or 'v2'):
                        conn.execute('UPDATE monthly_commission_payments SET paymongo_api_version=? WHERE id=?', (api_version, row['id']))
                    payment = paymongo_paid_payment(existing, int(round(float(row['amount']) * 100)))
                    if payment:
                        paymongo_session = existing.get('data') or {}
                        paymongo_attrs = paymongo_session.get('attributes') or {}
                        if paymongo_attrs.get('reference_number') != reference:
                            return jsonify({'success': False, 'message': 'Payment reference did not match this commission.'}), 409
                        _record_verified_paymongo_payment(conn, row, reference, payment)
                        return jsonify({'success': True, 'paid': True, 'message': 'GCash payment confirmed.'})
                    existing_attrs = (existing.get('data') or {}).get('attributes') or {}
                    if existing_attrs.get('status') != 'expired':
                        billing = existing_attrs.get('billing') or {}
                        if billing.get('name') == (row['owner_fullname'] or row['owner_email']) and billing.get('email') == row['owner_email']:
                            return jsonify({'success': True, 'paid': False, 'checkoutUrl': row['paymongo_checkout_url']})
                        # Replace an older session that was created without the owner's billing name.
                        try:
                            paymongo_request('POST', 'checkout_sessions/' + row['paymongo_checkout_id'] + '/expire', api_version=api_version)
                        except (RuntimeError, ValueError):
                            return jsonify({'success': False, 'message': 'The previous PayMongo checkout is still active. Close it and try again shortly so we can create one with your owner name.'}), 409
                    reference = 'DFCOM-' + uuid.uuid4().hex.upper()
                except (RuntimeError, ValueError):
                    return jsonify({'success': False, 'message': 'Could not verify the existing PayMongo checkout. Please retry the same checkout or contact support before starting another payment.'}), 502
            amount_centavos = int(round(float(row['amount']) * 100))
            if amount_centavos < 100 or amount_centavos > 10000000:
                return jsonify({'success': False, 'message': 'GCash checkout accepts commission amounts from ₱1 to ₱100,000.'}), 400
            cancel_url = PUBLIC_APP_URL + '/owner-dashboard.html?paymongo=cancelled'
            success_url = PUBLIC_APP_URL + '/owner-dashboard.html?paymongo=verify&cycleId=' + str(cycle_id) + '&reference=' + urllib.parse.quote(reference)

            # No real PayMongo secret yet — local mock checkout so the owner can still complete payment.
            if PAYMONGO_MOCK:
                checkout_id = 'mock_cs_' + uuid.uuid4().hex
                checkout_url = (
                    PUBLIC_APP_URL + '/mock-paymongo-checkout'
                    + '?cycleId=' + str(cycle_id)
                    + '&reference=' + urllib.parse.quote(reference)
                )
                conn.execute('''UPDATE monthly_commission_payments SET payment_method='gcash',
                    paymongo_checkout_id=?,paymongo_checkout_url=?,paymongo_reference=?,paymongo_api_version='mock' WHERE id=? AND status!='paid' ''',
                    (checkout_id, checkout_url, reference, cycle_id))
                conn.commit()
                return jsonify({'success': True, 'paid': False, 'checkoutUrl': checkout_url})

            payload = {'data': {'attributes': {
                'line_items': [{'name': f"{row['property_name']} monthly listing commission ({row['billing_month']})",
                                'amount': amount_centavos, 'currency': 'PHP', 'quantity': 1}],
                'payment_method_types': ['gcash'],
                'billing': {'name': row['owner_fullname'] or row['owner_email'], 'email': row['owner_email']},
                'description': f"DormFinder monthly listing commission for {row['property_name']}",
                'success_url': success_url,
                'cancel_url': cancel_url,
                'reference_number': reference,
                'send_email_receipt': True,
                'metadata': {'commission_payment_id': str(cycle_id), 'owner_email': row['owner_email']}
            }}}
            # The established hosted GCash flow uses PayMongo Checkout Sessions v1.
            result = paymongo_request('POST', 'checkout_sessions', payload, api_version='v1')
            checkout = result.get('data') or {}
            checkout_attrs = checkout.get('attributes') or {}
            checkout_url = checkout_attrs.get('checkout_url')
            checkout_id = checkout.get('id')
            if not checkout_url or not checkout_id:
                return jsonify({'success': False, 'message': 'PayMongo did not return a checkout link.'}), 502
            conn.execute('''UPDATE monthly_commission_payments SET payment_method='gcash',
                paymongo_checkout_id=?,paymongo_checkout_url=?,paymongo_reference=?,paymongo_api_version='v1' WHERE id=? AND status!='paid' ''',
                (checkout_id, checkout_url, reference, cycle_id))
            conn.commit()
            return jsonify({'success': True, 'paid': False, 'checkoutUrl': checkout_url})
        except (RuntimeError, ValueError) as exc:
            return jsonify({'success': False, 'message': str(exc)}), 502
        finally: conn.close()

    def _record_verified_paymongo_payment(conn, row, reference, payment):
        payment_id = payment.get('id') or ''
        payment_date = datetime.now(timezone(timedelta(hours=8))).strftime('%Y-%m-%d')
        cur = conn.execute('''UPDATE monthly_commission_payments SET status='paid',payment_method='gcash',
            paymongo_reference=?,paymongo_payment_id=?,payment_date=?,paid_at=datetime('now')
            WHERE id=? AND status!='paid' ''',
            (reference, payment_id, payment_date, row['id']))
        if cur.rowcount:
            legacy = conn.execute('SELECT status FROM commissions WHERE property_id=?', (row['property_id'],)).fetchone()
            if legacy and legacy['status'] != 'paid':
                conn.execute('''UPDATE commissions SET status='paid',payment_method='gcash',
                    reference=?,reference_number=?,receipt_number=?,payment_amount=?,payment_date=?,paid_at=datetime('now')
                    WHERE property_id=? AND status!='paid' ''',
                    (reference, reference, payment_id or reference, row['amount'], payment_date, row['property_id']))
        conn.commit()

    @app.route('/mock-paymongo-checkout', methods=['GET', 'POST'])
    def mock_paymongo_checkout():
        """Local stand-in for PayMongo hosted checkout when no real secret key is set."""
        if not PAYMONGO_MOCK:
            abort(404)
        cycle_id = request.values.get('cycleId') or request.values.get('cycle_id') or ''
        reference = (request.values.get('reference') or '').strip()
        try:
            cycle_id_int = int(cycle_id)
        except (TypeError, ValueError):
            return 'Missing commission checkout details.', 400
        conn = db()
        try:
            row = conn.execute('SELECT * FROM monthly_commission_payments WHERE id=?', (cycle_id_int,)).fetchone()
            if not row or not str(row['paymongo_checkout_id'] or '').startswith('mock_cs_'):
                return 'Checkout not found.', 404
            if reference and row['paymongo_reference'] and reference != row['paymongo_reference']:
                return 'Checkout reference did not match.', 409
            reference = row['paymongo_reference'] or reference
            if request.method == 'POST':
                action = (request.form.get('action') or 'pay').strip().lower()
                if action == 'cancel':
                    return redirect('/owner-dashboard.html?paymongo=cancelled')
                if row['status'] != 'paid':
                    _record_verified_paymongo_payment(
                        conn, row, reference, {'id': 'mock_pay_' + uuid.uuid4().hex})
                return redirect(
                    '/owner-dashboard.html?paymongo=paid&cycleId=' + str(cycle_id_int)
                    + '&reference=' + urllib.parse.quote(reference, safe=''))
            amount = commission_number(row['amount'])
            rent = commission_number(row['rent_amount'])
            property_name = row['property_name']
            billing_month = row['billing_month']
            already_paid = row['status'] == 'paid'
        finally:
            conn.close()
        peso = f'₱{amount:,.2f}'
        rent_peso = f'₱{rent:,.2f}'
        status_line = 'Already paid.' if already_paid else 'Test checkout · no real GCash charge.'
        pay_button = (
            '<button type="submit" name="action" value="pay" class="pay">Confirm GCash payment</button>'
            if not already_paid else
            '<a class="pay" href="/owner-dashboard.html?paymongo=paid">Back to dashboard</a>'
        )
        safe_name = str(property_name).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
        return f'''<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>PayMongo test checkout · GCash</title>
<style>
body{{margin:0;min-height:100vh;display:grid;place-items:center;font-family:Segoe UI,system-ui,sans-serif;background:#0f172a;color:#0f172a}}
.card{{width:min(420px,92vw);background:#fff;border-radius:18px;padding:28px;box-shadow:0 24px 60px rgba(0,0,0,.35)}}
.brand{{font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:#64748b;margin-bottom:8px}}
h1{{margin:0 0 6px;font-size:22px}}
.amount{{font-size:34px;font-weight:800;color:#0b3b8c;margin:18px 0 8px}}
.meta,.note{{color:#475569;font-size:14px;line-height:1.45}}
.note{{margin:16px 0 22px;padding:12px 14px;background:#eff6ff;border-radius:12px;color:#1e3a8a}}
form{{display:flex;gap:10px;flex-wrap:wrap}}
button,.pay{{appearance:none;border:0;border-radius:12px;padding:12px 16px;font-weight:700;cursor:pointer;text-decoration:none;display:inline-block}}
button.cancel{{background:#e2e8f0;color:#0f172a}}
.pay{{background:#007dff;color:#fff}}
</style></head><body><div class="card">
<div class="brand">PayMongo · GCash test</div>
<h1>{safe_name}</h1>
<div class="meta">{billing_month} · 3% of {rent_peso} monthly room rent</div>
<div class="amount">{peso}</div>
<div class="note">{status_line} Reference {reference}.</div>
<form method="post">
<button type="submit" name="action" value="cancel" class="cancel">Cancel</button>
{pay_button}
</form>
</div></body></html>'''

    def reconcile_paymongo_monthly_cycle(conn, row):
        """Refresh a pending checkout from PayMongo so returns and dashboard refreshes converge."""
        if row['status'] == 'paid' or not row['paymongo_checkout_id'] or not row['paymongo_reference']:
            return False
        try:
            return verify_monthly_checkout(conn, row)
        except (RuntimeError, ValueError) as exc:
            app.logger.warning('PayMongo monthly payment reconciliation failed (%s): %s', type(exc).__name__, exc)
            return False

    @app.route('/api/commissions/monthly/<int:cycle_id>/verify', methods=['POST'])
    def owner_verify_monthly_commission(cycle_id):
        identity = token_identity('owner')
        if not identity:
            return jsonify({'success': False, 'message': 'Owner sign-in required.'}), 401
        conn = db()
        try:
            row = conn.execute('''SELECT * FROM monthly_commission_payments
                WHERE id=? AND lower(owner_email)=lower(?)''', (cycle_id, identity['email'])).fetchone()
            if not row:
                return jsonify({'success': False, 'message': 'Monthly commission record not found.'}), 404
            if row['status'] == 'paid':
                return jsonify({'success': True, 'paid': True, 'message': 'GCash payment is confirmed.'})
            if not row['paymongo_checkout_id']:
                return jsonify({'success': False, 'paid': False, 'message': 'No PayMongo checkout is saved for this commission.'}), 409
            try:
                paid = verify_monthly_checkout(conn, row)
            except (RuntimeError, ValueError) as exc:
                app.logger.warning('Owner PayMongo verification failed (%s): %s', type(exc).__name__, exc)
                return jsonify({'success': False, 'paid': False, 'message': str(exc)}), 502
            if paid:
                return jsonify({'success': True, 'paid': True, 'message': 'GCash payment confirmed. Your listing is now public.'})
            return jsonify({'success': True, 'paid': False, 'message': 'PayMongo has not confirmed this payment yet. You can check again shortly.'})
        finally:
            conn.close()

    @app.route('/api/paymongo/return')
    def paymongo_checkout_return():
        reference = (request.args.get('reference') or '').strip()
        if not reference:
            return redirect('/owner-dashboard.html?paymongo=unverified')
        conn = db()
        try:
            row = conn.execute('SELECT * FROM monthly_commission_payments WHERE paymongo_reference=?',
                               (reference,)).fetchone()
            if not row or not row['paymongo_checkout_id']:
                return redirect('/owner-dashboard.html?paymongo=unverified')
            if row['status'] == 'paid':
                return redirect('/owner-dashboard.html?paymongo=paid')
            if not verify_monthly_checkout(conn, row):
                # The success redirect can beat PayMongo's payment status update by a few seconds.
                # Leave the record pending; owner/admin dashboard refreshes will reconcile it.
                return redirect('/owner-dashboard.html?paymongo=pending&reference=' + urllib.parse.quote(reference, safe=''))
            return redirect('/owner-dashboard.html?paymongo=paid')
        except (RuntimeError, ValueError) as exc:
            app.logger.warning('PayMongo return verification failed (%s): %s', type(exc).__name__, exc)
            return redirect('/owner-dashboard.html?paymongo=verify&reference=' + urllib.parse.quote(reference, safe=''))
        finally:
            conn.close()

    @app.route('/api/commissions/<int:com_id>/verification', methods=['POST'])
    def owner_submit_commission_verification(com_id):
        identity = token_identity('owner')
        if not identity: return jsonify({'success': False, 'message': 'Owner sign-in required.'}), 401
        return jsonify({'success': False, 'message': 'Reference submission is no longer used. Open this month’s PayMongo GCash checkout instead.'}), 410

    # ── Reports (students and owners) ─────────────────────────────────────
    @app.route('/api/reports', methods=['POST'])
    def create_report():
        identity = token_identity()
        if not identity or identity.get('role') not in ('student', 'owner'):
            return jsonify({'success': False, 'message': 'Sign in again to send a report.'}), 401
        data = request.json or {}
        email = (identity.get('email') or '').strip().lower()
        requested_email = (data.get('reporter_email') or '').strip().lower()
        if requested_email and requested_email != email:
            return jsonify({'success': False, 'message': 'You can only submit a report from your own account.'}), 403
        category = (data.get('category') or '').strip()
        details = (data.get('details') or '').strip()
        prop_id = data.get('property_id') or None
        if category not in REPORT_CATEGORIES:
            return jsonify({'success': False, 'message': 'Choose a report category.'}), 400
        if len(details) < 10:
            return jsonify({'success': False, 'message': 'Please describe the problem in at least 10 characters.'}), 400
        if len(details) > 1000:
            return jsonify({'success': False, 'message': 'Please keep the report under 1000 characters.'}), 400
        conn = db()
        try:
            user = conn.execute('SELECT fullname, role FROM users WHERE email = ?', (email,)).fetchone()
            if not user or user['role'] not in ('student', 'owner'):
                return jsonify({'success': False, 'message': 'Sign in again to send a report.'}), 403
            open_count = conn.execute("SELECT COUNT(*) FROM reports WHERE reporter_email = ? AND status = 'open'",
                                      (email,)).fetchone()[0]
            if open_count >= 10:
                return jsonify({'success': False, 'message': 'You already have 10 open reports. Please wait for the admin to review them.'}), 429
            prop_name = None
            if prop_id:
                p = conn.execute('SELECT name FROM properties WHERE id = ?', (prop_id,)).fetchone()
                if not p:
                    return jsonify({'success': False, 'message': 'That property no longer exists.'}), 404
                prop_name = p['name']
            conn.execute('''INSERT INTO reports (reporter_email, reporter_name, reporter_role, property_id, property_name, category, details)
                            VALUES (?, ?, ?, ?, ?, ?, ?)''',
                         (email, user['fullname'], user['role'], prop_id, prop_name, category, details))
            conn.commit()
            return jsonify({'success': True, 'message': 'Report sent. The admin will review it.'})
        finally:
            conn.close()

    def report_to_dict(r):
        return {'id': r['id'], 'reporterName': r['reporter_name'], 'reporterEmail': r['reporter_email'],
                'reporterRole': r['reporter_role'], 'propertyId': r['property_id'], 'propertyName': r['property_name'] or '',
                'category': r['category'], 'details': r['details'], 'status': r['status'],
                'adminNote': r['admin_note'] or '', 'createdAt': r['created_at'], 'resolvedAt': r['resolved_at']}

    @app.route('/api/reports', methods=['GET'])
    def list_my_reports():
        identity = token_identity()
        if not identity or identity.get('role') not in ('student', 'owner'):
            return jsonify({'success': False, 'message': 'Sign in to view your reports.'}), 401
        email = (identity.get('email') or '').strip().lower()
        requested_email = (request.args.get('email') or '').strip().lower()
        if requested_email and requested_email != email:
            return jsonify({'success': False, 'message': 'You can only view reports from your own account.'}), 403
        conn = db()
        try:
            rows = conn.execute('SELECT * FROM reports WHERE reporter_email = ? ORDER BY id DESC', (email,)).fetchall()
            return jsonify({'success': True, 'reports': [report_to_dict(r) for r in rows],
                            'categories': REPORT_CATEGORIES})
        finally:
            conn.close()

    # ── Admin ─────────────────────────────────────────────────────────────
    @app.route('/api/admin/properties/<int:prop_id>/verification', methods=['GET'])
    @admin_required
    def admin_property_verification(prop_id):
        conn = db()
        try:
            docs = conn.execute('SELECT id, doc_type, original_name, mime, size, uploaded_at FROM property_documents WHERE property_id = ?',
                                (prop_id,)).fetchall()
            com = conn.execute('SELECT * FROM commissions WHERE property_id = ?', (prop_id,)).fetchone()
            return jsonify({
                'success': True,
                'required': requires_verification(conn, prop_id),
                'documents': [{'id': d['id'], 'type': d['doc_type'], 'label': DOC_TYPES.get(d['doc_type'], d['doc_type']),
                               'name': d['original_name'], 'mime': d['mime'], 'size': d['size'],
                               'uploadedAt': d['uploaded_at']} for d in docs],
                'commission': commission_row_to_dict(com) if com else None,
                'blocker': approval_blocker(prop_id)
            })
        finally:
            conn.close()

    @app.route('/api/admin/documents/<int:doc_id>/file', methods=['GET'])
    @admin_required
    def admin_document_file(doc_id):
        conn = db()
        try:
            d = conn.execute('SELECT file_data, mime, original_name FROM property_documents WHERE id = ?', (doc_id,)).fetchone()
        finally:
            conn.close()
        if not d:
            return jsonify({'success': False, 'message': 'Document not found.'}), 404
        if not d['file_data']:
            return jsonify({'success': False, 'message': 'The file is missing from the database.'}), 404
        from flask import Response
        return Response(bytes(d['file_data']), mimetype=d['mime'] or 'application/octet-stream',
                        headers={'Content-Disposition': 'inline', 'X-Content-Type-Options': 'nosniff'})

    @app.route('/api/admin/commissions', methods=['GET'])
    @admin_required
    def admin_commissions():
        conn = db()
        try:
            rows = conn.execute('SELECT * FROM commissions ORDER BY id DESC').fetchall()
            items = [commission_row_to_dict(r) for r in rows]
            paid = [i for i in items if i['status'] == 'paid']
            by_method = {}
            for i in paid:
                key = (i['method'] or 'unknown').split(' ')[0]
                by_method[key] = round(by_method.get(key, 0) + (i['paymentAmount'] or i['amount']), 2)
            month = conn.execute("SELECT COALESCE(SUM(COALESCE(payment_amount, amount)), 0) FROM commissions WHERE status = 'paid' AND strftime('%Y-%m', paid_at) = strftime('%Y-%m', 'now')").fetchone()[0]
            return jsonify({'success': True, 'commissions': items, 'summary': {
                'totalEarned': round(sum((i['paymentAmount'] or i['amount']) for i in paid), 2), 'paidCount': len(paid),
                'unpaidCount': len(items) - len(paid),
                'unpaidAmount': round(sum(i['amount'] for i in items if i['status'] != 'paid'), 2),
                'thisMonth': round(month, 2), 'byMethod': by_method}})
        finally:
            conn.close()

    @app.route('/api/admin/monthly-commissions', methods=['GET'])
    @admin_required
    def admin_monthly_commissions():
        conn = db()
        try:
            ensure_monthly_cycles(conn)
            rows = conn.execute('''SELECT c.*,u.fullname,u.gcash_account_name,u.gcash_mobile
                FROM monthly_commission_payments c LEFT JOIN users u ON lower(u.email)=lower(c.owner_email)
                ORDER BY c.billing_month DESC,c.id DESC''').fetchall()
            for row in rows:
                reconcile_paymongo_monthly_cycle(conn, row)
            if rows:
                rows = conn.execute('''SELECT c.*,u.fullname,u.gcash_account_name,u.gcash_mobile
                    FROM monthly_commission_payments c LEFT JOIN users u ON lower(u.email)=lower(c.owner_email)
                    ORDER BY c.billing_month DESC,c.id DESC''').fetchall()
            payments = []
            for row in rows:
                item = monthly_cycle_to_dict(row)
                item['ownerName'] = row['fullname'] or row['owner_email']
                item['gcashAccountName'] = row['gcash_account_name'] or ''
                item['gcashMobileNumber'] = row['gcash_mobile'] or ''
                payments.append(item)
            return jsonify({'success': True, 'payments': payments, 'billingMonth': billing_month_now(), 'rate': COMMISSION_RATE})
        finally: conn.close()

    @app.route('/api/admin/commissions/<int:com_id>/payment', methods=['POST'])
    @admin_required
    def admin_record_commission_payment(com_id):
        data = request.json or {}
        status = (data.get('status') or '').lower()
        if status not in ('unpaid', 'for verification', 'paid', 'waived'):
            return jsonify({'success': False, 'message': 'Invalid commission status.'}), 400
        conn = db()
        try:
            try: amount = float(data.get('amount') or 0)
            except (TypeError, ValueError): return jsonify({'success': False, 'message': 'Enter a valid received amount.'}), 400
            paid_date = (data.get('payment_date') or '').strip() or None
            reference = (data.get('reference') or '').strip()[:120]
            if status == 'paid':
                approved = conn.execute('''SELECT 1 FROM commissions c JOIN properties p ON p.id=c.property_id
                    WHERE c.id=? AND p.status='approved' AND p.archived_at IS NULL''', (com_id,)).fetchone()
                if not approved:
                    return jsonify({'success': False, 'message': 'Approve the property listing before recording its commission payment.'}), 409
            if status == 'paid' and (amount <= 0 or not reference or not paid_date or len(paid_date) != 10):
                return jsonify({'success': False, 'message': 'Paid status requires a positive amount, payment date, and reference number.'}), 400
            if paid_date:
                from datetime import datetime
                try: datetime.strptime(paid_date, '%Y-%m-%d')
                except ValueError: return jsonify({'success': False, 'message': 'Payment date must use YYYY-MM-DD.'}), 400
            cur = conn.execute('''UPDATE commissions SET status = ?, payment_method = 'gcash',
                reference = ?, receipt_number = ?, payment_amount = ?, payment_date = ?,
                paid_at = CASE WHEN ? = 'paid' THEN COALESCE(?, datetime('now')) ELSE NULL END
                WHERE id = ?''', (status, reference, reference, amount if status == 'paid' else None,
                                   paid_date, status, paid_date, com_id))
            conn.commit()
            if not cur.rowcount:
                return jsonify({'success': False, 'message': 'Commission not found.'}), 404
            row = conn.execute('SELECT * FROM commissions WHERE id = ?', (com_id,)).fetchone()
            return jsonify({'success': True, 'commission': commission_row_to_dict(row)})
        finally:
            conn.close()

    @app.route('/api/contact-messages', methods=['POST'])
    def create_contact_message():
        data = request.get_json(silent=True) or {}
        identity = token_identity()
        name = (data.get('name') or '').strip()
        email = (data.get('email') or '').strip().lower()
        subject = (data.get('subject') or '').strip()
        message = (data.get('message') or '').strip()
        request_type = (data.get('requestType') or 'general').strip().lower()
        property_id = None

        if len(name) < 2 or len(name) > 120:
            return jsonify({'success': False, 'message': 'Enter your full name (2–120 characters).'}), 400
        if len(email) > 254 or not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email):
            return jsonify({'success': False, 'message': 'Enter a valid email address.'}), 400
        if len(subject) < 3 or len(subject) > 180:
            return jsonify({'success': False, 'message': 'Enter a subject (3–180 characters).'}), 400
        if len(message) < 10 or len(message) > 3000:
            return jsonify({'success': False, 'message': 'Your message must be 10–3000 characters.'}), 400
        if request_type not in ('general', 'reactivation'):
            return jsonify({'success': False, 'message': 'Invalid contact request type.'}), 400

        conn = db()
        try:
            property_name = None
            if request_type == 'reactivation':
                if not identity or identity.get('role') != 'owner':
                    return jsonify({'success': False, 'message': 'Sign in as the property owner to request reactivation.'}), 401
                if identity.get('email', '').strip().lower() != email:
                    return jsonify({'success': False, 'message': 'Use the email address on your owner account.'}), 403
                try:
                    property_id = int(data.get('propertyId'))
                except (TypeError, ValueError):
                    return jsonify({'success': False, 'message': 'The property for this request could not be identified.'}), 400
                prop = conn.execute('''SELECT name,owner_email,admin_disabled_at FROM properties
                    WHERE id=? AND deleted_at IS NULL''', (property_id,)).fetchone()
                if not prop or prop['owner_email'].strip().lower() != email:
                    return jsonify({'success': False, 'message': 'That property does not belong to your account.'}), 404
                if not prop['admin_disabled_at']:
                    return jsonify({'success': False, 'message': 'This property is not currently deactivated.'}), 409
                property_name = prop['name']
                user = conn.execute('SELECT fullname FROM users WHERE lower(email)=lower(?)', (email,)).fetchone()
                name = user['fullname'] if user else name

            conn.execute('''INSERT INTO contact_messages
                (full_name,email,subject,message,request_type,property_id,property_name)
                VALUES (?,?,?,?,?,?,?)''',
                (name, email, subject, message, request_type, property_id, property_name))
            conn.commit()
            return jsonify({'success': True, 'message': 'Your message was sent to the DormFinder administrator.'})
        finally:
            conn.close()

    @app.route('/api/admin/contact-messages', methods=['GET'])
    @admin_required
    def admin_contact_messages():
        conn = db()
        try:
            rows = conn.execute('''SELECT cm.*, p.name AS current_property_name
                FROM contact_messages cm LEFT JOIN properties p ON p.id=cm.property_id
                ORDER BY CASE cm.status WHEN 'open' THEN 0 ELSE 1 END, cm.id DESC''').fetchall()
            messages = [{
                'id': r['id'], 'name': r['full_name'], 'email': r['email'], 'subject': r['subject'],
                'message': r['message'], 'requestType': r['request_type'], 'propertyId': r['property_id'],
                'propertyName': r['current_property_name'] or r['property_name'] or '', 'status': r['status'],
                'adminNote': r['admin_note'] or '', 'createdAt': r['created_at'], 'resolvedAt': r['resolved_at']
            } for r in rows]
            return jsonify({'success': True, 'messages': messages})
        finally:
            conn.close()

    @app.route('/api/admin/contact-messages/<int:message_id>/status', methods=['POST'])
    @admin_required
    def admin_update_contact_message_status(message_id):
        data = request.get_json(silent=True) or {}
        status = data.get('status', 'resolved')
        note = (data.get('note') or '').strip()[:500]
        if status not in ('open', 'resolved'):
            return jsonify({'success': False, 'message': 'Invalid contact message status.'}), 400
        conn = db()
        try:
            cur = conn.execute('''UPDATE contact_messages SET status=?,admin_note=?,
                resolved_at=CASE WHEN ?='resolved' THEN datetime('now') ELSE NULL END WHERE id=?''',
                (status, note, status, message_id))
            conn.commit()
            if not cur.rowcount:
                return jsonify({'success': False, 'message': 'Contact message not found.'}), 404
            return jsonify({'success': True, 'message': 'Contact message marked ' + status + '.'})
        finally:
            conn.close()

    @app.route('/api/admin/reports', methods=['GET'])
    @admin_required
    def admin_reports():
        conn = db()
        try:
            rows = conn.execute('''
                SELECT r.*,
                       p.owner_email AS property_owner_email,
                       COALESCE(ou.fullname, p.owner_email, '') AS property_owner_name
                FROM reports r
                LEFT JOIN properties p ON p.id = r.property_id
                LEFT JOIN users ou ON lower(ou.email) = lower(p.owner_email)
                ORDER BY CASE r.status WHEN 'open' THEN 0 ELSE 1 END, r.id DESC
            ''').fetchall()
            out = []
            for r in rows:
                item = report_to_dict(r)
                item['ownerEmail'] = (r['property_owner_email'] or '').strip().lower()
                item['ownerName'] = (r['property_owner_name'] or '').strip() or 'Property Owner'
                out.append(item)
            return jsonify({'success': True, 'reports': out})
        finally:
            conn.close()

    @app.route('/api/admin/reports/<int:report_id>/resolve', methods=['POST'])
    @admin_required
    def admin_resolve_report(report_id):
        data = request.json or {}
        status = data.get('status', 'resolved')
        note = (data.get('note') or '').strip()[:500]
        if status not in ('open', 'resolved'):
            return jsonify({'success': False, 'message': 'Invalid status.'}), 400
        conn = db()
        try:
            cur = conn.execute("UPDATE reports SET status = ?, admin_note = ?, resolved_at = CASE WHEN ? = 'resolved' THEN datetime('now') ELSE NULL END WHERE id = ?",
                               (status, note, status, report_id))
            conn.commit()
            if not cur.rowcount:
                return jsonify({'success': False, 'message': 'Report not found.'}), 404
            return jsonify({'success': True, 'message': 'Report marked ' + status + '.'})
        finally:
            conn.close()

register_extras(app, DB_NAME, admin_required)

def init_db():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    
    # Users table updated with phone, address, and bio columns
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fullname TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            role TEXT NOT NULL,
            phone TEXT,
            address TEXT,
            bio TEXT,
            school TEXT,
            course TEXT,
            year_level TEXT,
            business_name TEXT,
            owner_type TEXT
        )
    ''')
    
    # Properties table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS properties (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_email TEXT NOT NULL,
            name TEXT NOT NULL,
            type TEXT NOT NULL,
            address TEXT NOT NULL,
            barangay TEXT NOT NULL,
            raw_rent TEXT NOT NULL,
            rent TEXT NOT NULL,
            total_rooms TEXT NOT NULL,
            avail_rooms TEXT NOT NULL,
            occupied TEXT NOT NULL,
            description TEXT,
            rules TEXT,
            amenities TEXT,
            image TEXT,
            FOREIGN KEY (owner_email) REFERENCES users (email)
        )
    ''')
    
    # Bookings table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS bookings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            property_id INTEGER NOT NULL,
            property_name TEXT NOT NULL,
            room_name TEXT NOT NULL,
            student_name TEXT NOT NULL,
            student_email TEXT NOT NULL,
            owner_email TEXT NOT NULL,
            move_in_date TEXT NOT NULL,
            message TEXT,
            rent TEXT NOT NULL,
            status TEXT DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (property_id) REFERENCES properties (id),
            FOREIGN KEY (student_email) REFERENCES users (email),
            FOREIGN KEY (owner_email) REFERENCES users (email)
        )
    ''')

    # Messages table (for the split-screen conversation inbox)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            property_id INTEGER,
            property_name TEXT,
            sender_email TEXT NOT NULL,
            sender_name TEXT NOT NULL,
            receiver_email TEXT NOT NULL,
            message TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # Reviews table (star rating + comment + recommend, one review per user per property)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            property_id INTEGER NOT NULL,
            user_email TEXT NOT NULL,
            user_name TEXT NOT NULL,
            rating INTEGER NOT NULL,
            comment TEXT,
            recommend INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(property_id, user_email)
        )
    ''')

    # Migration: optional ratings for single aspects (amenities, cleanliness, ...), stored as JSON
    # like {"cleanliness": 4}. Older reviews simply have none.
    cursor.execute('PRAGMA table_info(reviews)')
    if 'aspect_ratings' not in [c[1] for c in cursor.fetchall()]:
        cursor.execute('ALTER TABLE reviews ADD COLUMN aspect_ratings TEXT')

    # Migration: add columns for the map pin and extra photos to older databases
    cursor.execute('PRAGMA table_info(properties)')
    existing_cols = [c[1] for c in cursor.fetchall()]
    for col, ddl in (('lat', 'REAL'), ('lon', 'REAL'), ('images', 'TEXT')):
        if col not in existing_cols:
            cursor.execute(f'ALTER TABLE properties ADD COLUMN {col} {ddl}')

    # Migration: per-amenity monthly prices, stored as JSON like {"Laundry": 150}. Amenities that are
    # not listed in it are free.
    if 'amenity_prices' not in existing_cols:
        cursor.execute('ALTER TABLE properties ADD COLUMN amenity_prices TEXT')

    # Migration: admin approval. Listings that already existed are treated as approved
    # so they don't disappear; every new listing starts as 'pending'.
    if 'status' not in existing_cols:
        cursor.execute("ALTER TABLE properties ADD COLUMN status TEXT DEFAULT 'pending'")
        cursor.execute("UPDATE properties SET status = 'approved'")
    for col, ddl in (('review_note', 'TEXT'), ('created_at', 'TEXT'), ('reviewed_at', 'TEXT')):
        if col not in existing_cols:
            cursor.execute(f'ALTER TABLE properties ADD COLUMN {col} {ddl}')

    # Migration: simple availability status (available / reserved / taken) replaces room counts.
    if 'availability' not in existing_cols:
        cursor.execute("ALTER TABLE properties ADD COLUMN availability TEXT DEFAULT 'available'")
        cursor.execute("UPDATE properties SET availability = CASE WHEN CAST(avail_rooms AS INTEGER) <= 0 THEN 'taken' ELSE 'available' END")

    # Migration: when the owner approved a booking (starts the 2-day reservation hold).
    cursor.execute('PRAGMA table_info(bookings)')
    booking_cols = [c[1] for c in cursor.fetchall()]
    if 'approved_at' not in booking_cols:
        cursor.execute('ALTER TABLE bookings ADD COLUMN approved_at TEXT')
        cursor.execute("UPDATE bookings SET approved_at = created_at WHERE status = 'approved'")

    # Migration: lets an owner remove finished (rejected / cancelled / expired) requests from their list
    # without deleting the student's own record of the booking.
    if 'owner_hidden' not in booking_cols:
        cursor.execute('ALTER TABLE bookings ADD COLUMN owner_hidden INTEGER DEFAULT 0')
    if 'room_id' not in booking_cols:
        cursor.execute('ALTER TABLE bookings ADD COLUMN room_id INTEGER')
    # Migration: track when a booking status last changed (used by history view)
    if 'updated_at' not in booking_cols:
        cursor.execute('ALTER TABLE bookings ADD COLUMN updated_at TEXT')
        cursor.execute("UPDATE bookings SET updated_at = COALESCE(approved_at, created_at)")
    if 'archived_at' not in existing_cols:
        cursor.execute('ALTER TABLE properties ADD COLUMN archived_at TEXT')
    if 'deleted_at' not in existing_cols:
        cursor.execute('ALTER TABLE properties ADD COLUMN deleted_at TEXT')
    if 'archived_by' not in existing_cols:
        cursor.execute('ALTER TABLE properties ADD COLUMN archived_by TEXT')
        # Preserve owner archived listings created before the archive source was tracked.
        cursor.execute("UPDATE properties SET archived_by='owner' WHERE archived_at IS NOT NULL AND deleted_at IS NULL")

    # Admin report action: temporarily hide a property and preserve the reason for its owner.
    property_cols = [c[1] for c in cursor.execute('PRAGMA table_info(properties)').fetchall()]
    for col in ('admin_disabled_at', 'admin_disabled_reason'):
        if col not in property_cols:
            cursor.execute(f'ALTER TABLE properties ADD COLUMN {col} TEXT')
    user_cols = [c[1] for c in cursor.execute('PRAGMA table_info(users)').fetchall()]
    if 'active' not in user_cols:
        cursor.execute('ALTER TABLE users ADD COLUMN active INTEGER NOT NULL DEFAULT 1')
        user_cols.append('active')
    for col, ddl in (('created_at', 'TEXT'), ('archived_at', 'TEXT'), ('suspension_reason', 'TEXT'),
                     ('gcash_account_name', 'TEXT'), ('gcash_mobile', 'TEXT')):
        if col not in user_cols:
            cursor.execute(f'ALTER TABLE users ADD COLUMN {col} {ddl}')
            user_cols.append(col)
    cursor.execute('''CREATE TABLE IF NOT EXISTS admin_audit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT, admin_email TEXT NOT NULL, action TEXT NOT NULL,
        target_user_id INTEGER NOT NULL, details TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')
    for col in ('school', 'course', 'year_level', 'business_name', 'owner_type'):
        if col not in user_cols:
            cursor.execute(f'ALTER TABLE users ADD COLUMN {col} TEXT')
            user_cols.append(col)

    cursor.execute('''CREATE TABLE IF NOT EXISTS rooms (
        id INTEGER PRIMARY KEY AUTOINCREMENT, property_id INTEGER NOT NULL,
        room_name TEXT NOT NULL, room_type TEXT, capacity INTEGER, available_slots INTEGER,
        monthly_rate REAL, pricing_basis TEXT, status TEXT NOT NULL DEFAULT 'legacy_incomplete',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(property_id) REFERENCES properties(id) ON DELETE CASCADE)''')
    room_cols = [c[1] for c in cursor.execute('PRAGMA table_info(rooms)').fetchall()]
    if 'pricing_basis' not in room_cols:
        # Keep old room prices unclassified; owners choose a basis when editing.
        cursor.execute('ALTER TABLE rooms ADD COLUMN pricing_basis TEXT')
    cursor.execute('''CREATE TABLE IF NOT EXISTS saved_properties (
        id INTEGER PRIMARY KEY AUTOINCREMENT, student_email TEXT NOT NULL,
        property_id INTEGER NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(student_email, property_id),
        FOREIGN KEY(student_email) REFERENCES users(email),
        FOREIGN KEY(property_id) REFERENCES properties(id))''')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_rooms_property ON rooms(property_id)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_saved_student ON saved_properties(student_email)')
    for prop in cursor.execute('SELECT id, total_rooms, avail_rooms FROM properties').fetchall():
        if cursor.execute('SELECT 1 FROM rooms WHERE property_id = ? LIMIT 1', (prop[0],)).fetchone():
            continue
        cursor.execute('''INSERT INTO rooms(property_id, room_name, room_type, status)
                          VALUES (?, ?, 'Legacy', 'legacy_incomplete')''',
                       (prop[0], f"Legacy room details need owner confirmation (old count: {prop[1]}, available: {prop[2]})"))
    commission_cols = [c[1] for c in cursor.execute('PRAGMA table_info(commissions)').fetchall()]
    for col, ddl in (('payment_date', 'TEXT'), ('receipt_number', 'TEXT'),
                     ('reference_number', 'TEXT'), ('payment_amount', 'REAL')):
        if col not in commission_cols:
            cursor.execute(f'ALTER TABLE commissions ADD COLUMN {col} {ddl}')

    # Notification read-state table: persists which notification IDs each user has read
    # so the bell badge survives logout, device switches, and localStorage clears.
    cursor.execute('''CREATE TABLE IF NOT EXISTS notification_reads (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_email TEXT NOT NULL,
        notif_id   TEXT NOT NULL,
        read       INTEGER NOT NULL DEFAULT 1,
        updated_at TEXT NOT NULL DEFAULT (datetime('now')),
        UNIQUE(user_email, notif_id)
    )''')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_notif_reads_email ON notification_reads(user_email)')

    # Fixed SCC destination + cached foot-walking routes to that campus.
    ensure_scc_landmark(conn)

    # Seed / refresh the admin account in the database
    admin_hash = generate_password_hash(ADMIN_PASSWORD)
    cursor.execute('SELECT id FROM users WHERE email = ?', (ADMIN_EMAIL,))
    if cursor.fetchone():
        cursor.execute("UPDATE users SET role = 'admin', password = ?, fullname = ? WHERE email = ?",
                       (admin_hash, ADMIN_NAME, ADMIN_EMAIL))
    else:
        cursor.execute(
            'INSERT INTO users (fullname, email, password, role, phone, address, bio) VALUES (?, ?, ?, ?, ?, ?, ?)',
            (ADMIN_NAME, ADMIN_EMAIL, admin_hash, 'admin', '', '', ''))

    conn.commit()
    conn.close()
    app.config['DF_INIT_EXTRAS']()   # create the document / commission / report tables

@app.route('/')
def serve_homepage():
    return send_from_directory(HTML_DIR, 'index.html')

@app.route('/<page_name>.html')
def serve_html_page(page_name):
    if page_name not in HTML_PAGES:
        abort(404)
    return send_from_directory(HTML_DIR, page_name + '.html')

@app.route('/api/signup', methods=['POST'])
def api_signup():
    data = request.json
    fullname = data.get('fullname', '').strip()
    email = data.get('email', '').strip().lower()
    password = data.get('password', '')
    role = data.get('role', 'student')
    if role not in ('student', 'owner'):   # nobody can sign themselves up as admin
        role = 'student'

    if not fullname or not email or not password:
        return jsonify({'success': False, 'message': 'All fields are required.'}), 400

    hashed_password = generate_password_hash(password)

    try:
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute(
            'INSERT INTO users (fullname, email, password, role, phone, address, bio, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, datetime(\'now\'))',
            (fullname, email, hashed_password, role, '', '', '')
        )
        conn.commit()
        conn.close()
        return jsonify({
            'success': True, 
            'message': 'Account created successfully!',
            'user': {'name': fullname, 'email': email, 'role': role, 'phone': '', 'address': '', 'bio': ''}
        })
    except sqlite3.IntegrityError:
        return jsonify({'success': False, 'message': 'Email already exists. Please sign in.'}), 400

@app.route('/api/signin', methods=['POST'])
def api_signin():
    data = request.json
    email = data.get('email', '').strip().lower()
    password = data.get('password', '')

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute('''SELECT fullname, email, password, role, phone, address, bio, COALESCE(active,1),
                      school, course, year_level, business_name, owner_type, archived_at
                      FROM users WHERE lower(email) = lower(?)''', (email,))
    row = cursor.fetchone()
    conn.close()

    if row and check_password_hash(row[2], password):
        if not row[7] or row[13]:
            return jsonify({'success': False, 'message': 'Your account has been deactivated. To request reactivation, contact dormfinder@gmail.com.'}), 403
        user = _profile_user_payload((row[0], row[1], row[3], row[4], row[5], row[6], *row[8:13]))
        user['token'] = token_serializer.dumps({'email': row[1], 'role': row[3]})
        return jsonify({'success': True, 'user': user})
    
    return jsonify({'success': False, 'message': 'Invalid email or password.'}), 401


@app.route('/api/auth/forgot-password', methods=['POST'])
def api_forgot_password():
    data = request.get_json(silent=True) or {}
    email = (data.get('email') or '').strip().lower()
    # Always return success to avoid account enumeration.
    generic = {
        'success': True,
        'message': 'If that email is registered, a password reset link has been sent.',
        'emailConfigured': email_configured()
    }
    if not email or '@' not in email:
        return jsonify(generic)
    conn = sqlite3.connect(DB_NAME)
    row = conn.execute(
        "SELECT fullname, email, role FROM users WHERE lower(email)=lower(?) AND COALESCE(active,1)=1 AND archived_at IS NULL",
        (email,)
    ).fetchone()
    conn.close()
    if not row:
        return jsonify(generic)
    token = token_serializer.dumps({'email': row[1], 'purpose': 'password-reset'})
    reset_url = f'{PUBLIC_APP_URL}/reset-password.html?token={urllib.parse.quote(token)}'
    sent = notify_user(
        row[1],
        'DormFinder — reset your password',
        f'Hi {row[0] or "there"},\n\nUse this link to reset your DormFinder password (expires in 1 hour):\n{reset_url}\n\n'
        f'If you did not request this, you can ignore this email.\n\n— DormFinder'
    )
    # Local/dev convenience: include the link when SMTP is not configured.
    if not email_configured():
        generic['devResetUrl'] = reset_url
        generic['message'] = 'SMTP is not configured. Use the reset link shown for local testing.'
    elif not sent:
        generic['message'] = 'Could not send email right now. Try again later or contact the administrator.'
        generic['success'] = False
        return jsonify(generic), 503
    return jsonify(generic)


@app.route('/api/auth/reset-password', methods=['POST'])
def api_reset_password():
    data = request.get_json(silent=True) or {}
    token = (data.get('token') or '').strip()
    password = data.get('password') or ''
    if not token or len(password) < 6:
        return jsonify({'success': False, 'message': 'Enter a valid reset link and a password with at least 6 characters.'}), 400
    try:
        payload = token_serializer.loads(token, max_age=PASSWORD_RESET_MAX_AGE)
    except SignatureExpired:
        return jsonify({'success': False, 'message': 'This reset link has expired. Request a new one.'}), 400
    except BadSignature:
        return jsonify({'success': False, 'message': 'Invalid reset link.'}), 400
    if payload.get('purpose') != 'password-reset' or not payload.get('email'):
        return jsonify({'success': False, 'message': 'Invalid reset link.'}), 400
    email = payload['email'].strip().lower()
    conn = sqlite3.connect(DB_NAME)
    cur = conn.execute(
        "UPDATE users SET password=? WHERE lower(email)=lower(?) AND COALESCE(active,1)=1 AND archived_at IS NULL",
        (generate_password_hash(password), email)
    )
    conn.commit()
    changed = cur.rowcount
    conn.close()
    if not changed:
        return jsonify({'success': False, 'message': 'Account not found or inactive.'}), 404
    return jsonify({'success': True, 'message': 'Password updated. You can sign in now.'})


@app.route('/api/owners/profile', methods=['GET'])
def public_owner_profile():
    """Public owner details shown to students from a property listing."""
    email = (request.args.get('email') or '').strip().lower()
    if not email or '@' not in email:
        return jsonify({'success': False, 'message': 'Owner email is required.'}), 400
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    try:
        u = conn.execute('''SELECT fullname, email, phone, address, bio, business_name, owner_type, created_at
                            FROM users
                            WHERE lower(email)=lower(?) AND role='owner'
                              AND COALESCE(active,1)=1 AND archived_at IS NULL''', (email,)).fetchone()
        if not u:
            return jsonify({'success': False, 'message': 'Owner profile not found.'}), 404
        listing_count = conn.execute('''SELECT COUNT(*) FROM properties
            WHERE lower(owner_email)=lower(?) AND deleted_at IS NULL AND archived_at IS NULL
              AND status='approved' ''', (email,)).fetchone()[0]
        return jsonify({
            'success': True,
            'owner': {
                'name': u['fullname'] or 'Property Owner',
                'email': u['email'],
                'phone': u['phone'] or '',
                'address': u['address'] or '',
                'bio': u['bio'] or '',
                'businessName': u['business_name'] or '',
                'ownerType': u['owner_type'] or '',
                'memberSince': u['created_at'] or '',
                'listingCount': int(listing_count or 0)
            }
        })
    finally:
        conn.close()


@app.route('/api/admin/backup', methods=['POST'])
@admin_required
def admin_backup_database():
    try:
        path = backup_database('admin')
        return jsonify({
            'success': True,
            'message': 'Database backup created.',
            'file': os.path.basename(path),
            'path': path
        })
    except Exception as exc:
        return jsonify({'success': False, 'message': f'Backup failed: {exc}'}), 500


@app.route('/api/system/status', methods=['GET'])
@admin_required
def admin_system_status():
    backups = []
    if os.path.isdir(BACKUP_DIR):
        for name in sorted(os.listdir(BACKUP_DIR), reverse=True)[:10]:
            if name.endswith('.db'):
                full = os.path.join(BACKUP_DIR, name)
                backups.append({
                    'file': name,
                    'sizeBytes': os.path.getsize(full),
                    'modifiedAt': datetime.fromtimestamp(os.path.getmtime(full)).isoformat(timespec='seconds')
                })
    return jsonify({
        'success': True,
        'env': APP_ENV,
        'emailConfigured': email_configured(),
        'publicUrl': PUBLIC_APP_URL,
        'secretConfigured': TOKEN_SECRET != DEFAULT_TOKEN_SECRET,
        'backups': backups
    })


def _profile_user_payload(row):
    """Build the safe, role-specific profile data returned to the signed-in user."""
    user = {
        'name': row[0], 'email': row[1], 'role': row[2],
        'phone': row[3] or '', 'address': row[4] or '', 'bio': row[5] or ''
    }
    if row[2] == 'student':
        user.update({'school': row[6] or '', 'course': row[7] or '', 'year_level': row[8] or ''})
    elif row[2] == 'owner':
        user.update({'business_name': row[9] or '', 'owner_type': row[10] or ''})
    return user


@app.route('/api/profile', methods=['GET'])
def get_profile():
    identity = token_identity()
    if not identity or identity.get('role') not in ('student', 'owner'):
        return jsonify({'success': False, 'message': 'Please sign in again to view your profile.'}), 401
    conn = sqlite3.connect(DB_NAME)
    try:
        row = conn.execute('''SELECT fullname, email, role, phone, address, bio,
                              school, course, year_level, business_name, owner_type
                              FROM users WHERE lower(email)=lower(?) AND role=? AND COALESCE(active,1)=1''',
                           (identity['email'], identity['role'])).fetchone()
        if not row:
            return jsonify({'success': False, 'message': 'Profile not found.'}), 404
        return jsonify({'success': True, 'user': _profile_user_payload(row)})
    finally:
        conn.close()


@app.route('/api/update-profile', methods=['POST'])
def update_profile():
    identity = token_identity()
    if not identity or identity.get('role') not in ('student', 'owner'):
        return jsonify({'success': False, 'message': 'Please sign in again to update your profile.'}), 401
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': 'Profile details were not received.'}), 400

    limits = {
        'fullname': 120, 'phone': 60, 'address': 200, 'bio': 1000,
        'school': 200, 'course': 200, 'year_level': 80,
        'business_name': 200, 'owner_type': 20
    }
    values = {}
    for field, limit in limits.items():
        value = data.get(field, '')
        if not isinstance(value, str):
            return jsonify({'success': False, 'message': 'Profile fields must be text.'}), 400
        value = value.strip()
        if len(value) > limit:
            return jsonify({'success': False, 'message': f'{field.replace("_", " ").title()} must be {limit} characters or fewer.'}), 400
        values[field] = value
    if not values['fullname']:
        return jsonify({'success': False, 'message': 'Please enter your full name.'}), 400
    if identity['role'] == 'owner' and values['owner_type'] not in ('', 'Individual', 'Business'):
        return jsonify({'success': False, 'message': 'Choose Individual or Business for owner type.'}), 400

    fields = ['fullname', 'phone', 'address', 'bio']
    if identity['role'] == 'student':
        fields.extend(('school', 'course', 'year_level'))
    else:
        fields.extend(('business_name', 'owner_type'))
    assignments = ', '.join(f'{field} = ?' for field in fields)
    params = [values[field] for field in fields] + [identity['email'], identity['role']]
    conn = sqlite3.connect(DB_NAME)
    try:
        cursor = conn.execute(f'UPDATE users SET {assignments} WHERE lower(email)=lower(?) AND role=? AND COALESCE(active,1)=1', params)
        if not cursor.rowcount:
            return jsonify({'success': False, 'message': 'Profile not found.'}), 404
        conn.commit()
        row = conn.execute('''SELECT fullname, email, role, phone, address, bio,
                              school, course, year_level, business_name, owner_type
                              FROM users WHERE lower(email)=lower(?) AND role=?''',
                           (identity['email'], identity['role'])).fetchone()
        return jsonify({'success': True, 'message': 'Profile updated successfully.',
                        'user': _profile_user_payload(row)})
    finally:
        conn.close()

# ── PROPERTY APIs ──────────────────────────────────────────

# Canonical Minglanilla barangay names (must match the student dropdown exactly)
MINGLANILLA_BARANGAYS = [
    'Cadulawan', 'Calajo-an', 'Camp 7', 'Camp 8', 'Cuanos',
    'Guindaruhan', 'Linao', 'Manduang', 'Pakigne',
    'Poblacion Ward I', 'Poblacion Ward II', 'Poblacion Ward III', 'Poblacion Ward IV',
    'Tubod', 'Tulay', 'Tunghaan', 'Tungkil', 'Tungkop', 'Vito',
]

# Case-insensitive lookup table: lowercase → canonical name
_BRGAY_LOOKUP = {b.lower(): b for b in MINGLANILLA_BARANGAYS}
# Extra aliases that Nominatim may return
_BRGAY_ALIASES = {
    'ward 1': 'Poblacion Ward I',  'ward i': 'Poblacion Ward I',
    'ward 2': 'Poblacion Ward II', 'ward ii': 'Poblacion Ward II',
    'ward 3': 'Poblacion Ward III','ward iii': 'Poblacion Ward III',
    'ward 4': 'Poblacion Ward IV', 'ward iv': 'Poblacion Ward IV',
    'poblacion ward 1': 'Poblacion Ward I', 'poblacion ward i': 'Poblacion Ward I',
    'poblacion ward 2': 'Poblacion Ward II', 'poblacion ward ii': 'Poblacion Ward II',
    'poblacion ward 3': 'Poblacion Ward III', 'poblacion ward iii': 'Poblacion Ward III',
    'poblacion ward 4': 'Poblacion Ward IV', 'poblacion ward iv': 'Poblacion Ward IV',
    'tungkob': 'Tungkop',  # common mis-spelling in OSM data
}


def _normalize_place_label(text):
    """Normalize OSM/Nominatim place labels for barangay matching.

    Nominatim often returns Unicode Roman numerals (Ⅲ) instead of ASCII (III),
    which previously made Poblacion Ward III miss the lookup and fall through
    to a broader suburb like Calajo-an.
    """
    value = str(text or '').strip().lower()
    if not value:
        return ''
    roman = {
        '\u2160': 'i', '\u2161': 'ii', '\u2162': 'iii', '\u2163': 'iv', '\u2164': 'v',
        '\u2170': 'i', '\u2171': 'ii', '\u2172': 'iii', '\u2173': 'iv', '\u2174': 'v',
    }
    for uni, ascii_roman in roman.items():
        value = value.replace(uni, ascii_roman)
    value = re.sub(r'\s+', ' ', value)
    return value


def _match_minglanilla_barangay(label):
    """Return canonical barangay for one place label, or None."""
    c_low = _normalize_place_label(label)
    if not c_low:
        return None
    if c_low in _BRGAY_LOOKUP:
        return _BRGAY_LOOKUP[c_low]
    if c_low in _BRGAY_ALIASES:
        return _BRGAY_ALIASES[c_low]
    for alias, canonical in _BRGAY_ALIASES.items():
        # Prefer whole-token / phrase matches, not accidental substrings.
        if c_low == alias or c_low.endswith(' ' + alias) or (' ' + alias + ' ') in (' ' + c_low + ' '):
            return canonical
        if alias.startswith('poblacion ') and alias in c_low:
            return canonical
        if alias.startswith('ward ') and re.search(r'(^|\s)' + re.escape(alias) + r'(\s|$)', c_low):
            return canonical
    return None


def _resolve_barangay_from_nominatim(data):
    """Pick the best Minglanilla barangay from a Nominatim reverse payload."""
    addr = data.get('address') or {}
    # Specific local tags first. Suburb is often a neighboring barangay envelope in OSM.
    candidates = [
        addr.get('neighbourhood', ''),
        addr.get('quarter', ''),
        addr.get('city_district', ''),
        addr.get('hamlet', ''),
        data.get('name', ''),
        addr.get('suburb', ''),
        addr.get('village', ''),
        addr.get('town', ''),
        data.get('display_name', ''),
    ]
    matches = []
    for raw in candidates:
        matched = _match_minglanilla_barangay(raw)
        if matched and matched not in matches:
            matches.append(matched)
    if not matches:
        return None
    # When OSM nests a Poblacion ward under another barangay (e.g. Calajo-an), keep the ward.
    for matched in matches:
        if matched.startswith('Poblacion Ward'):
            return matched
    return matches[0]


def _reverse_geocode_barangay(lat, lon):
    """
    Call Nominatim reverse geocoding and return (barangay, address_string).
    Returns (None, None) on any failure — callers must handle the None case.
    'barangay' is a canonical MINGLANILLA_BARANGAYS entry or None.
    """
    try:
        lat_f, lon_f = float(lat), float(lon)
        if not (-90 <= lat_f <= 90 and -180 <= lon_f <= 180):
            return None, None
        url = (
            'https://nominatim.openstreetmap.org/reverse'
            '?format=jsonv2&zoom=18&addressdetails=1'
            f'&lat={lat_f}&lon={lon_f}'
        )
        req = urllib.request.Request(url, headers={'User-Agent': 'DormFinder/1.0'})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode())

        addr = data.get('address', {})
        detected = _resolve_barangay_from_nominatim(data)

        # Build a clean address string
        city    = addr.get('city') or addr.get('municipality') or addr.get('town') or 'Minglanilla'
        province = addr.get('county') or addr.get('state_district') or addr.get('state') or 'Cebu'
        if detected:
            address_str = f'{detected}, {city}, {province}'
        else:
            address_str = f'{city}, {province}'

        return detected, address_str
    except Exception:
        return None, None


@app.route('/api/geocode/barangay', methods=['GET'])
def geocode_barangay_from_pin():
    """Resolve a map pin to a canonical Minglanilla barangay (owner pin detector)."""
    lat = request.args.get('lat')
    lon = request.args.get('lon')
    detected, address_str = _reverse_geocode_barangay(lat, lon)
    return jsonify({
        'success': True,
        'barangay': detected,
        'address': address_str,
        'lat': lat,
        'lon': lon,
    })


@app.route('/api/admin/properties/backfill-barangays', methods=['POST'])
def admin_backfill_barangays():
    """One-time (and idempotent) admin endpoint: re-geocodes every property whose
    barangay is still the placeholder value 'Minglanilla' using saved lat/lon.
    Safe to call multiple times — only unresolved rows are processed.
    Returns a summary of what was updated."""
    identity = token_identity('admin')
    if not identity:
        return jsonify({'success': False, 'message': 'Admin sign-in required.'}), 401

    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, lat, lon, barangay, address FROM properties "
        "WHERE (barangay IS NULL OR lower(barangay) = 'minglanilla') "
        "  AND lat IS NOT NULL AND lon IS NOT NULL AND deleted_at IS NULL"
    ).fetchall()

    updated, skipped, failed = [], [], []
    for r in rows:
        try:
            detected, addr_str = _reverse_geocode_barangay(r['lat'], r['lon'])
            if detected:
                conn.execute(
                    'UPDATE properties SET barangay=?, address=? WHERE id=?',
                    (detected, addr_str, r['id'])
                )
                updated.append({'id': r['id'], 'barangay': detected, 'address': addr_str})
            else:
                skipped.append({'id': r['id'], 'reason': 'Barangay not detected from coordinates'})
        except Exception as e:
            failed.append({'id': r['id'], 'error': str(e)})

    conn.commit()
    conn.close()
    return jsonify({
        'success': True,
        'processed': len(rows),
        'updated': updated,
        'skipped': skipped,
        'failed': failed,
    })
def _clean_price(value):
    """A monthly price must be a whole number between 0 and 1,000,000 (0 = free)."""
    try:
        return max(0, min(int(float(value)), 1000000))
    except (TypeError, ValueError):
        return 0

def _amenity_prices(raw_json, amenities_csv):
    """{'Laundry': 150, ...} for the PAID amenities of a property. Anything not in the dict is free."""
    try:
        stored = json.loads(raw_json) if raw_json else {}
    except ValueError:
        stored = {}
    if not isinstance(stored, dict):
        return {}
    names = [n for n in (amenities_csv or '').split(',') if n]
    return {n: _clean_price(stored[n]) for n in names if n in stored and _clean_price(stored[n]) > 0}

RESERVATION_HOLD_DAYS = 2

def _sync_room_summary(cursor, property_id):
    cursor.execute("SELECT COUNT(*), SUM(CASE WHEN status='available' AND COALESCE(available_slots,0)>0 THEN 1 ELSE 0 END) FROM rooms WHERE property_id=? AND status!='legacy_incomplete'", (property_id,))
    total, free = cursor.fetchone()
    total, free = total or 0, free or 0
    cursor.execute('UPDATE properties SET total_rooms=?, avail_rooms=?, occupied=?, availability=? WHERE id=?',
                   (str(total), str(free), f'{total-free}/{total}' if total else '0/0', 'available' if free else 'taken', property_id))

def _release_if_no_active_hold(cursor, property_id):
    """Refresh property-level availability from the actual room records."""
    _sync_room_summary(cursor, property_id)

def expire_stale_reservations():
    """An approved booking that is not marked as moved in by 2 days after its move-in date
    expires, and the property goes back to Available."""
    from datetime import datetime
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute('BEGIN IMMEDIATE')
    cursor.execute("SELECT id, property_id, room_id, approved_at, move_in_date FROM bookings WHERE status = 'approved'")
    now = datetime.now()
    for booking_id, property_id, room_id, approved_at, move_in_date in cursor.fetchall():
        expires = _expires_at(approved_at, move_in_date)
        if expires and expires <= now:
            cursor.execute("UPDATE bookings SET status = 'expired' WHERE id = ? AND status='approved'", (booking_id,))
            if not cursor.rowcount: continue
            if room_id:
                room = cursor.execute('SELECT capacity FROM rooms WHERE id=?', (room_id,)).fetchone()
                active = cursor.execute("SELECT COUNT(*) FROM bookings WHERE room_id=? AND status IN ('approved','confirmed')", (room_id,)).fetchone()[0]
                if room and room[0] is not None:
                    slots = max(0, room[0] - active)
                    cursor.execute("UPDATE rooms SET available_slots=?, status=CASE WHEN ?=0 THEN 'fully_occupied' ELSE 'available' END, updated_at=datetime('now') WHERE id=?", (slots, slots, room_id))
            _release_if_no_active_hold(cursor, property_id)
    conn.commit()
    conn.close()

@app.route('/api/scc', methods=['GET'])
def get_scc_info():
    """Fixed St. Cecilia's College destination used for all walking routes."""
    return jsonify({
        'success': True,
        'school': get_scc_landmark(),
        'orsConfigured': True,
        'routingProvider': 'osrm',
    })


@app.route('/api/properties/<int:prop_id>/walking-route', methods=['GET'])
def property_walking_route_to_scc(prop_id):
    """Actual foot-walking route from a dormitory pin to St. Cecilia's College via OSRM."""
    include_geometry = (request.args.get('geometry', '1') or '1').strip().lower() not in ('0', 'false', 'no')
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    try:
        route = get_or_create_scc_walking_route(conn, prop_id, include_geometry=include_geometry)
        return jsonify({'success': True, 'route': route})
    except LookupError as exc:
        return jsonify({'success': False, 'message': str(exc)}), 404
    except ValueError as exc:
        return jsonify({'success': False, 'message': str(exc)}), 400
    except RuntimeError as exc:
        status = 503 if 'rate limit' in str(exc).lower() else 502
        return jsonify({'success': False, 'message': str(exc), 'orsConfigured': True, 'routingProvider': 'osrm'}), status
    finally:
        conn.close()


@app.route('/api/walking-routes/ensure', methods=['POST'])
def ensure_walking_routes_to_scc():
    """Warm/cache walking summaries for browse cards without returning full geometries."""
    data = request.get_json(silent=True) or {}
    raw_ids = data.get('propertyIds') or data.get('property_ids') or []
    try:
        property_ids = [int(x) for x in raw_ids][:40]
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': 'propertyIds must be a list of integers.'}), 400
    if not property_ids:
        return jsonify({'success': True, 'routes': [], 'orsConfigured': True, 'routingProvider': 'osrm'})

    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    routes = []
    errors = []
    try:
        for prop_id in property_ids:
            try:
                route = get_or_create_scc_walking_route(conn, prop_id, include_geometry=False)
                routes.append({
                    'propertyId': route['propertyId'],
                    'distanceM': route['distanceM'],
                    'durationS': route['durationS'],
                    'cached': route['cached'],
                })
            except (LookupError, ValueError, RuntimeError) as exc:
                errors.append({'propertyId': prop_id, 'message': str(exc)})
        return jsonify({
            'success': True,
            'routes': routes,
            'errors': errors,
            'school': get_scc_landmark(conn),
            'orsConfigured': True,
            'routingProvider': 'osrm',
        })
    finally:
        conn.close()


@app.route('/api/properties', methods=['GET'])
def get_properties():
    expire_stale_reservations()
    owner_email = request.args.get('email', '').strip().lower()
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    ensure_monthly_cycles(conn)
    expire_archived_properties(conn)
    ensure_scc_landmark(conn)
    
    query = '''
        SELECT p.id, p.owner_email, u.fullname, p.name, p.type, p.address, p.barangay, 
               p.raw_rent, p.rent, p.total_rooms, p.avail_rooms, p.occupied, 
               p.description, p.rules, p.amenities, p.image, p.lat, p.lon, p.images,
               p.status, p.review_note, p.created_at,
               rv.avg_rating, rv.review_count, rv.rec_count, p.amenity_prices, p.availability,
                ''' + PUBLIC_LISTING_SQL + ''' AS is_live, p.archived_at,
                datetime(p.archived_at, '+30 days') AS archive_expires_at,
                p.admin_disabled_at, p.admin_disabled_reason
        FROM properties p
        LEFT JOIN users u ON p.owner_email = u.email
        LEFT JOIN (
            SELECT property_id, AVG(rating) AS avg_rating, COUNT(*) AS review_count, SUM(recommend) AS rec_count
            FROM reviews GROUP BY property_id
        ) rv ON rv.property_id = p.id
    '''
    
    if owner_email:
        # an owner sees all of their own listings, including pending / rejected ones
        cursor.execute(query + ' WHERE p.owner_email = ? AND p.deleted_at IS NULL ORDER BY p.id DESC', (owner_email,))
    else:
        # Public browsing requires approval plus verified commission when a commission record exists.
        cursor.execute(query + f" WHERE p.status = 'approved' AND p.archived_at IS NULL AND p.deleted_at IS NULL AND p.admin_disabled_at IS NULL AND COALESCE(u.active,1)=1 AND u.archived_at IS NULL AND {PUBLIC_LISTING_SQL} ORDER BY p.id DESC")
    
    rows = cursor.fetchall()

    props = []
    for r in rows:
        props.append({
            'id': r[0],
            'owner_email': r[1],
            'owner_name': r[2] if r[2] else 'Property Owner',
            'name': r[3],
            'type': r[4],
            'address': r[5],
            'barangay': r[6],
            'rawRent': r[7],
            'rent': r[8],
            'totalRooms': r[9],
            'availRooms': r[10],
            'occupied': r[11],
            'desc': r[12],
            'rules': r[13],
            'amenities': r[14].split(',') if r[14] else [],
            'image': r[15],
            'lat': r[16],
            'lon': r[17],
            'images': json.loads(r[18]) if r[18] else ([r[15]] if r[15] else []),
            'status': 'archived' if r[28] else (r[19] or 'approved'),
            'reviewNote': r[20] or '',
            'createdAt': r[21],
            'rating': round(r[22], 1) if r[22] else 0,
            'reviewCount': r[23] or 0,
            'recommendPct': round(100 * (r[24] or 0) / r[23]) if r[23] else 0,
            'amenityPrices': _amenity_prices(r[25], r[14]),
            'availability': r[26] or 'available',
            'isLive': bool(r[27]) and not bool(r[28]) and not bool(r[30]),
            'archivedAt': r[28],
            'archiveExpiresAt': r[29],
            'adminDisabledAt': r[30],
            'adminDisabledReason': r[31] or '',
            'rooms': [dict(room) for room in conn.execute('''
                SELECT room.id, room.room_name, room.room_type, room.capacity,
                    CASE WHEN room.capacity IS NULL THEN room.available_slots
                         ELSE MAX(0, room.capacity - SUM(CASE WHEN booking.status IN ('approved','confirmed') THEN 1 ELSE 0 END)) END AS available_slots,
                    room.monthly_rate, room.pricing_basis,
                    SUM(CASE WHEN booking.status='confirmed' THEN 1 ELSE 0 END) AS current_occupants,
                    SUM(CASE WHEN booking.status='approved' THEN 1 ELSE 0 END) AS active_reservations,
                    COUNT(booking.id) AS booking_history_count,
                    CASE WHEN room.status='legacy_incomplete' THEN room.status
                         WHEN room.capacity IS NOT NULL AND SUM(CASE WHEN booking.status IN ('approved','confirmed') THEN 1 ELSE 0 END) >= room.capacity THEN 'fully_occupied'
                         ELSE room.status END AS status
                FROM rooms room LEFT JOIN bookings booking ON booking.room_id=room.id
                WHERE room.property_id=? GROUP BY room.id
            ''', (r[0],)).fetchall()]
        })
    attach_cached_walk_summaries(conn, props)
    school = get_scc_landmark(conn)
    conn.close()
    return jsonify({
        'success': True,
        'properties': props,
        'school': school,
        'orsConfigured': True,
        'routingProvider': 'osrm',
    })

def expire_archived_properties(conn):
    """Hide owner-archived listings after 30 days without deleting related records."""
    conn.execute("""UPDATE properties SET deleted_at=datetime('now')
        WHERE archived_by='owner' AND archived_at IS NOT NULL AND deleted_at IS NULL
          AND datetime(archived_at) <= datetime('now', '-30 days')""")
    conn.commit()

@app.route('/api/saved-properties', methods=['GET', 'POST', 'DELETE'])
def saved_properties_api():
    identity = token_identity('student')
    if not identity:
        return jsonify({'success': False, 'message': 'Student sign-in required.'}), 401
    email = (identity.get('email') or '').lower()
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    try:
        if request.method == 'GET':
            rows = conn.execute('''SELECT p.id, p.name, p.address, p.rent, p.image, p.images
                FROM saved_properties s JOIN properties p ON p.id=s.property_id
                JOIN users owner ON lower(owner.email)=lower(p.owner_email)
                WHERE s.student_email=? AND p.status='approved' AND p.archived_at IS NULL AND p.deleted_at IS NULL AND p.admin_disabled_at IS NULL
                  AND COALESCE(owner.active,1)=1 AND owner.archived_at IS NULL
                  AND (EXISTS (SELECT 1 FROM commissions c WHERE c.property_id=p.id AND c.status='waived') OR EXISTS
                    (SELECT 1 FROM monthly_commission_payments mcp WHERE mcp.property_id=p.id AND mcp.billing_month=strftime('%Y-%m','now','+8 hours') AND mcp.status='paid'))
                ORDER BY s.created_at DESC''', (email,)).fetchall()
            return jsonify({'success': True, 'properties': [dict(r) for r in rows]})
        data = request.get_json(silent=True) or {}
        try: prop_id = int(data.get('property_id'))
        except (TypeError, ValueError): return jsonify({'success': False, 'message': 'A valid property ID is required.'}), 400
        if request.method == 'POST':
            prop = conn.execute("""SELECT p.id FROM properties p JOIN users o ON lower(o.email)=lower(p.owner_email)
                WHERE p.id=? AND p.status='approved' AND p.archived_at IS NULL AND p.deleted_at IS NULL AND p.admin_disabled_at IS NULL AND COALESCE(o.active,1)=1 AND o.archived_at IS NULL
                  AND (EXISTS (SELECT 1 FROM commissions c WHERE c.property_id=p.id AND c.status='waived') OR EXISTS
                    (SELECT 1 FROM monthly_commission_payments mcp WHERE mcp.property_id=p.id AND mcp.billing_month=strftime('%Y-%m','now','+8 hours') AND mcp.status='paid'))""", (prop_id,)).fetchone()
            if not prop: return jsonify({'success': False, 'message': 'Property is not available to save.'}), 404
            conn.execute('INSERT OR IGNORE INTO saved_properties(student_email, property_id) VALUES (?, ?)', (email, prop_id))
        else:
            conn.execute('DELETE FROM saved_properties WHERE student_email=? AND property_id=?', (email, prop_id))
        conn.commit()
        count = conn.execute('SELECT COUNT(*) FROM saved_properties WHERE student_email=?', (email,)).fetchone()[0]
        return jsonify({'success': True, 'count': count})
    finally: conn.close()

@app.route('/api/properties/<int:prop_id>/rooms', methods=['POST'])
def save_property_rooms(prop_id):
    data = request.get_json(silent=True) or {}
    email = (data.get('owner_email') or '').strip().lower()
    identity = token_identity('owner')
    if not identity or identity.get('email','').lower() != email:
        return jsonify({'success': False, 'message': 'Owner sign-in required.'}), 401
    rooms = data.get('rooms')
    if not isinstance(rooms, list) or not rooms:
        return jsonify({'success': False, 'message': 'Add at least one room.'}), 400
    expire_stale_reservations()
    conn = sqlite3.connect(DB_NAME)
    try:
        conn.execute('BEGIN IMMEDIATE')
        prop = conn.execute('SELECT id FROM properties WHERE id=? AND owner_email=? AND deleted_at IS NULL', (prop_id, email)).fetchone()
        if not prop: return jsonify({'success': False, 'message': 'Property not found for this owner.'}), 404
        normalized = []
        for room in rooms:
            name = (room.get('room_name') or '').strip()
            kind = (room.get('room_type') or '').title()
            basis = (room.get('pricing_basis') or '').strip().lower()
            try: capacity, rate = int(room.get('capacity')), float(room.get('monthly_rate'))
            except (TypeError, ValueError): return jsonify({'success': False, 'message': 'Enter a valid room capacity and monthly rent.'}), 400
            if not name or kind not in ('Private', 'Shared') or capacity < 1 or rate <= 0 or basis not in ('per_room', 'per_person'):
                return jsonify({'success': False, 'message': 'Room details are invalid.'}), 400
            status = room.get('status') if room.get('status') in ('available', 'unavailable') else 'available'
            normalized.append((room.get('id'), name, kind, capacity, rate, basis, status))
        keep_ids = []
        for room_id, name, kind, capacity, rate, basis, requested_status in normalized:
            try: room_id = int(room_id) if room_id else None
            except (TypeError, ValueError): room_id = None
            existing_room = conn.execute('SELECT id FROM rooms WHERE id=? AND property_id=?', (room_id, prop_id)).fetchone() if room_id else None
            active = conn.execute("SELECT COUNT(*) FROM bookings WHERE room_id=? AND status IN ('approved','confirmed')", (room_id,)).fetchone()[0] if existing_room else 0
            if capacity < active:
                return jsonify({'success': False, 'message': f'Room {name} has {active} active occupant(s) or reservation(s); capacity cannot be lower.'}), 400
            slots = max(0, capacity - active)
            status = 'unavailable' if requested_status == 'unavailable' else ('fully_occupied' if slots == 0 else 'available')
            if existing_room:
                conn.execute('''UPDATE rooms SET room_name=?, room_type=?, capacity=?, available_slots=?, monthly_rate=?, pricing_basis=?, status=?, updated_at=datetime('now')
                    WHERE id=? AND property_id=?''', (name, kind, capacity, slots, rate, basis, status, room_id, prop_id)); keep_ids.append(room_id)
            else:
                cur = conn.execute('''INSERT INTO rooms(property_id, room_name, room_type, capacity, available_slots, monthly_rate, pricing_basis, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)''', (prop_id, name, kind, capacity, slots, rate, basis, status)); keep_ids.append(cur.lastrowid)
        retained_rooms = []
        old_rooms = conn.execute('SELECT id, room_name, status FROM rooms WHERE property_id=?', (prop_id,)).fetchall()
        for old_id, old_name, old_status in old_rooms:
            if old_id not in keep_ids:
                history_count = conn.execute('SELECT COUNT(*) FROM bookings WHERE room_id=?', (old_id,)).fetchone()[0]
                if history_count:
                    conn.execute("UPDATE rooms SET status='unavailable', available_slots=0, updated_at=datetime('now') WHERE id=?", (old_id,))
                    retained_rooms.append({'id': old_id, 'room_name': old_name, 'booking_history_count': history_count})
                else: conn.execute('DELETE FROM rooms WHERE id=?', (old_id,))
        total = conn.execute("SELECT COUNT(*) FROM rooms WHERE property_id=? AND status!='legacy_incomplete'", (prop_id,)).fetchone()[0]
        available = sum(1 for room_id in keep_ids if conn.execute("SELECT 1 FROM rooms WHERE id=? AND status='available' AND COALESCE(available_slots,0)>0", (room_id,)).fetchone())
        conn.execute('UPDATE properties SET total_rooms=?, avail_rooms=?, occupied=?, availability=? WHERE id=?',
            (str(total), str(available), f'{total-available}/{total}', 'available' if available else 'taken', prop_id))
        conn.commit()
        return jsonify({'success': True, 'rooms': total, 'retained_rooms': retained_rooms})
    except sqlite3.Error as e:
        conn.rollback(); return jsonify({'success': False, 'message': str(e)}), 500
    finally: conn.close()

@app.route('/api/properties', methods=['POST'])
def save_property():
    data = request.json
    owner_email = data.get('owner_email', '').strip().lower()
    identity = token_identity('owner')
    if not identity or identity.get('email','').lower() != owner_email:
        return jsonify({'success': False, 'message': 'Owner sign-in required.'}), 401
    prop_id = data.get('id')

    if not owner_email:
        return jsonify({'success': False, 'message': 'Owner email required.'}), 400

    name = (data.get('name') or '').strip()
    ptype = data.get('type') or 'Dormitory'
    address = data.get('address') or 'Minglanilla, Cebu'
    requested_barangay = (data.get('barangay') or '').strip()
    if requested_barangay and requested_barangay not in MINGLANILLA_BARANGAYS:
        return jsonify({'success': False, 'message': 'Choose a valid Minglanilla barangay or area.'}), 400
    barangay = requested_barangay or 'Minglanilla'

    # If lat/lon are provided, resolve the real barangay via reverse geocoding.
    # This overwrites whatever the client sent so it's always authoritative.
    lat_raw = data.get('lat')
    lon_raw = data.get('lon')
    if lat_raw is not None and lon_raw is not None:
        detected_brgay, detected_addr = _reverse_geocode_barangay(lat_raw, lon_raw)
        if requested_barangay:
            # The owner can specify the correct local area when map data is imprecise.
            address = f'{requested_barangay}, Minglanilla, Cebu'
        elif detected_brgay:
            barangay = detected_brgay
            address  = detected_addr or address
        else:
            # Geocoder didn't find a known barangay — keep whatever the form sent,
            # but replace the placeholder "(Pinned Location)" with real coords label.
            if 'Pinned Location' in address or address == 'Minglanilla, Cebu':
                address = f'Minglanilla, Cebu ({float(lat_raw):.4f}, {float(lon_raw):.4f})'
    raw_rent = str(data.get('rawRent') or '').strip()
    rent = data.get('rent') or ''
    availability = (data.get('availability') or 'available').strip().lower()
    if availability not in ('available', 'reserved', 'taken'):
        availability = 'available'
    room_input = data.get('rooms') if isinstance(data.get('rooms'), list) else []
    total_rooms = str(len(room_input))
    avail_rooms = '0'
    occupied = f'{total_rooms}/{total_rooms}' if room_input else '0/0'
    if not room_input:
        availability = 'taken'
    desc = data.get('desc') or ''
    rules = data.get('rules') or ''
    amenity_list = data.get('amenities') or []
    amenities = ','.join(amenity_list)
    # Owner decides per amenity: free (no entry) or a monthly price
    raw_prices = data.get('amenityPrices') if isinstance(data.get('amenityPrices'), dict) else {}
    amenity_prices_json = json.dumps({n: _clean_price(raw_prices.get(n)) for n in amenity_list if _clean_price(raw_prices.get(n)) > 0})
    images_list = data.get('images') or []
    image = data.get('image') or (images_list[0] if images_list else '')
    images_json = json.dumps(images_list)
    lat = lat_raw   # already extracted above for geocoding
    lon = lon_raw

    if not name or not raw_rent:
        return jsonify({'success': False, 'message': 'Property name and monthly rent are required.'}), 400
    try:
        if float(raw_rent) <= 0: raise ValueError()
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': 'Monthly rent must be a number greater than zero.'}), 400

    if len([i for i in images_list if i]) < 3:
        return jsonify({'success': False, 'message': 'Please upload at least 3 photos of the property.'}), 400

    try:
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()

        if prop_id:
            previous = cursor.execute(
                'SELECT lat, lon FROM properties WHERE id=? AND owner_email=? AND deleted_at IS NULL',
                (prop_id, owner_email)
            ).fetchone()
            cursor.execute('''
                UPDATE properties SET name=?, type=?, address=?, barangay=?, raw_rent=?, rent=?, total_rooms=?, avail_rooms=?, occupied=?, availability=?, description=?, rules=?, amenities=?, amenity_prices=?, image=?, lat=?, lon=?, images=?,
                    status = CASE WHEN status = 'rejected' THEN 'pending' ELSE status END,
                    review_note = CASE WHEN status = 'rejected' THEN NULL ELSE review_note END
                WHERE id=? AND owner_email=? AND deleted_at IS NULL
            ''', (name, ptype, address, barangay, raw_rent, rent, total_rooms, avail_rooms, occupied, availability, desc, rules, amenities, amenity_prices_json, image, lat, lon, images_json, prop_id, owner_email))
            if previous and not _coords_match(previous[0], previous[1], lat, lon):
                ensure_scc_landmark(conn)
                invalidate_scc_walking_route(conn, prop_id)
            message = 'Property updated successfully!'
        else:
            cursor.execute('''
                INSERT INTO properties (owner_email, name, type, address, barangay, raw_rent, rent, total_rooms, avail_rooms, occupied, availability, description, rules, amenities, amenity_prices, image, lat, lon, images, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', datetime('now'))
            ''', (owner_email, name, ptype, address, barangay, raw_rent, rent, total_rooms, avail_rooms, occupied, availability, desc, rules, amenities, amenity_prices_json, image, lat, lon, images_json))
            prop_id = cursor.lastrowid
            message = 'Listing submitted! It will appear publicly once the admin approves it.'

        conn.commit()
        # Room data is validated and stored through the dedicated room endpoint by the UI.
        # Keep a clearly labeled incomplete legacy row until the owner enters real details.
        if not cursor.execute('SELECT 1 FROM rooms WHERE property_id=? LIMIT 1', (prop_id,)).fetchone():
            cursor.execute("INSERT INTO rooms(property_id, room_name, room_type, status) VALUES (?, 'Room details need owner confirmation', 'Legacy', 'legacy_incomplete')", (prop_id,))
            conn.commit()
        conn.close()
        return jsonify({'success': True, 'message': message, 'id': prop_id})
    except Exception as e:
        return jsonify({'success': False, 'message': f'Database error: {e}'}), 500

@app.route('/api/properties/<int:prop_id>', methods=['DELETE'])
def delete_property(prop_id):
    data = request.get_json(silent=True) or {}
    email = (data.get('owner_email') or '').strip().lower()
    identity = token_identity('owner')
    if not identity or identity.get('email','').lower() != email:
        return jsonify({'success': False, 'message': 'Owner sign-in required.'}), 401
    conn = sqlite3.connect(DB_NAME)
    try:
        cur = conn.execute("UPDATE properties SET archived_at=datetime('now'), archived_by='owner' WHERE id=? AND owner_email=? AND deleted_at IS NULL", (prop_id, email))
        if not cur.rowcount: return jsonify({'success': False, 'message': 'Property not found.'}), 404
        conn.commit()
        return jsonify({'success': True, 'message': 'Listing archived.'})
    finally: conn.close()

@app.route('/api/properties/<int:prop_id>/archive', methods=['POST'])
def owner_restore_property(prop_id):
    data = request.get_json(silent=True) or {}
    email = (data.get('owner_email') or '').strip().lower()
    action = (data.get('action') or '').strip().lower()
    identity = token_identity('owner')
    if not identity or identity.get('email', '').lower() != email:
        return jsonify({'success': False, 'message': 'Owner sign-in required.'}), 401
    if action != 'restore':
        return jsonify({'success': False, 'message': 'Invalid archive action.'}), 400
    conn = sqlite3.connect(DB_NAME)
    try:
        cur = conn.execute("""UPDATE properties SET archived_at=NULL, archived_by=NULL
            WHERE id=? AND lower(owner_email)=? AND deleted_at IS NULL
              AND datetime(archived_at) > datetime('now', '-30 days')""", (prop_id, email))
        if not cur.rowcount:
            return jsonify({'success': False, 'message': 'Archived property not found.'}), 404
        conn.commit()
        return jsonify({'success': True, 'message': 'Property restored to your active listings.'})
    finally:
        conn.close()

# ── REVIEWS & RATINGS ────────────────────────────────────────────────────
# Extra things a student can rate (all optional). The overall star rating is still required.
REVIEW_ASPECTS = ('amenities', 'cleanliness', 'location', 'value', 'owner', 'safety')
# Only students with one of these bookings can review: the owner approved them, or they moved in.
STAY_STATUSES = ('approved', 'confirmed')

def _clean_aspects(raw):
    """Keep only the known aspects with a whole rating from 1 to 5."""
    out = {}
    if isinstance(raw, dict):
        for key in REVIEW_ASPECTS:
            try:
                value = int(raw.get(key))
            except (TypeError, ValueError):
                continue
            if 1 <= value <= 5:
                out[key] = value
    return out

def _parse_aspects(text):
    try:
        return _clean_aspects(json.loads(text)) if text else {}
    except (TypeError, ValueError):
        return {}

def _review_access(cursor, prop_id, email):
    """Can this user review this property? Returns 'ok', 'sign_in', 'admin', 'own', 'pending' or 'not_booked'."""
    if not email:
        return 'sign_in'
    cursor.execute('SELECT role FROM users WHERE email = ?', (email,))
    user = cursor.fetchone()
    if not user:
        return 'sign_in'
    if user[0] == 'admin':
        return 'admin'
    cursor.execute('SELECT owner_email FROM properties WHERE id = ? AND deleted_at IS NULL', (prop_id,))
    prop = cursor.fetchone()
    if prop and (prop[0] or '').strip().lower() == email:
        return 'own'
    marks = ','.join('?' * len(STAY_STATUSES))
    cursor.execute(f'SELECT 1 FROM bookings WHERE property_id = ? AND lower(student_email) = ? AND status IN ({marks}) LIMIT 1',
                   (prop_id, email) + STAY_STATUSES)
    if cursor.fetchone():
        return 'ok'
    cursor.execute("SELECT 1 FROM bookings WHERE property_id = ? AND lower(student_email) = ? AND status = 'pending' LIMIT 1",
                   (prop_id, email))
    return 'pending' if cursor.fetchone() else 'not_booked'

def _review_summary(cursor, prop_ids):
    """Average, count, star distribution and % who recommend for one or more properties."""
    if not prop_ids:
        return {'average': 0, 'count': 0, 'distribution': {str(i): 0 for i in range(1, 6)}, 'recommendPct': 0}
    marks = ','.join('?' * len(prop_ids))
    cursor.execute(f'SELECT rating, recommend FROM reviews WHERE property_id IN ({marks})', tuple(prop_ids))
    rows = cursor.fetchall()
    dist = {str(i): 0 for i in range(1, 6)}
    for rating, _ in rows:
        dist[str(rating)] += 1
    count = len(rows)
    return {
        'average': round(sum(r[0] for r in rows) / count, 1) if count else 0,
        'count': count,
        'distribution': dist,
        'recommendPct': round(100 * sum(1 for r in rows if r[1]) / count) if count else 0
    }

@app.route('/api/properties/<int:prop_id>/reviews', methods=['GET'])
def get_property_reviews(prop_id):
    """Anyone can read the reviews. viewer_email only marks which review is the viewer's own."""
    viewer = request.args.get('viewer_email', '').strip().lower()
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute('''
        SELECT r.id, r.user_email, COALESCE(u.fullname, r.user_name), r.rating, r.comment, r.recommend,
               r.created_at, r.updated_at,
               EXISTS(SELECT 1 FROM bookings b WHERE b.property_id = r.property_id
                      AND b.student_email = r.user_email AND b.status IN ('approved', 'confirmed')),
               r.aspect_ratings
        FROM reviews r
        LEFT JOIN users u ON u.email = r.user_email
        WHERE r.property_id = ?
        ORDER BY r.id DESC
    ''', (prop_id,))
    rows = cursor.fetchall()
    summary = _review_summary(cursor, [prop_id])
    review_access = _review_access(cursor, prop_id, viewer)
    conn.close()

    reviews = [{
        'id': r[0],
        'name': r[2],
        'rating': r[3],
        'comment': r[4] or '',
        'recommend': bool(r[5]),
        'created_at': r[6],
        'updated_at': r[7],
        'booked': bool(r[8]),
        'aspects': _parse_aspects(r[9]),
        'mine': bool(viewer) and r[1].strip().lower() == viewer   # reviewer emails are never sent to the browser
    } for r in rows]
    return jsonify({'success': True, 'reviews': reviews, 'summary': summary,
                    'review_access': review_access})

@app.route('/api/properties/<int:prop_id>/reviews', methods=['POST'])
def save_property_review(prop_id):
    """Create or update the signed-in user's review for a property (one review per user)."""
    data = request.json or {}
    email = (data.get('user_email') or '').strip().lower()
    comment = (data.get('comment') or '').strip()[:1000]
    recommend = 1 if data.get('recommend', True) else 0
    aspects = _clean_aspects(data.get('aspects'))
    try:
        rating = int(data.get('rating'))
    except (TypeError, ValueError):
        rating = 0

    if not email:
        return jsonify({'success': False, 'message': 'Please sign in to leave a review.'}), 401
    if rating < 1 or rating > 5:
        return jsonify({'success': False, 'message': 'Please choose a rating from 1 to 5 stars.'}), 400

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()

    cursor.execute('SELECT fullname, role FROM users WHERE email = ?', (email,))
    user = cursor.fetchone()
    if not user:
        conn.close()
        return jsonify({'success': False, 'message': 'Please sign in to leave a review.'}), 401
    if user[1] == 'admin':
        conn.close()
        return jsonify({'success': False, 'message': 'Admin accounts cannot post reviews.'}), 403

    cursor.execute("SELECT owner_email FROM properties WHERE id = ? AND status = 'approved' AND archived_at IS NULL AND deleted_at IS NULL", (prop_id,))
    prop = cursor.fetchone()
    if not prop:
        conn.close()
        return jsonify({'success': False, 'message': 'Property not found.'}), 404
    if (prop[0] or '').strip().lower() == email:
        conn.close()
        return jsonify({'success': False, 'message': 'You cannot review your own property.'}), 403

    # Only students who booked here (approved by the owner, or moved in) can leave a review
    access = _review_access(cursor, prop_id, email)
    if access == 'pending':
        conn.close()
        return jsonify({'success': False, 'message': 'You can review this property after the owner approves your booking.'}), 403
    if access != 'ok':
        conn.close()
        return jsonify({'success': False, 'message': 'Only students who booked this property can leave a review.'}), 403

    cursor.execute('SELECT id FROM reviews WHERE property_id = ? AND user_email = ?', (prop_id, email))
    existing = cursor.fetchone()
    if existing:
        cursor.execute('''
            UPDATE reviews SET rating = ?, comment = ?, recommend = ?, user_name = ?, aspect_ratings = ?,
                   updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        ''', (rating, comment, recommend, user[0], json.dumps(aspects), existing[0]))
        message = 'Your review was updated.'
    else:
        cursor.execute('''
            INSERT INTO reviews (property_id, user_email, user_name, rating, comment, recommend, aspect_ratings)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (prop_id, email, user[0], rating, comment, recommend, json.dumps(aspects)))
        message = 'Thanks! Your review was posted.'

    conn.commit()
    summary = _review_summary(cursor, [prop_id])
    conn.close()
    return jsonify({'success': True, 'message': message, 'summary': summary})

@app.route('/api/reviews/<int:review_id>', methods=['DELETE'])
def delete_review(review_id):
    """A user can delete their own review (an admin can delete any)."""
    data = request.get_json(silent=True) or {}
    email = (data.get('user_email') or '').strip().lower()

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute('SELECT user_email, property_id FROM reviews WHERE id = ?', (review_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        return jsonify({'success': False, 'message': 'Review not found.'}), 404

    cursor.execute('SELECT role FROM users WHERE email = ?', (email,))
    u = cursor.fetchone()
    if not email or not u or (row[0].strip().lower() != email and u[0] != 'admin'):
        conn.close()
        return jsonify({'success': False, 'message': 'You can only delete your own review.'}), 403

    cursor.execute('DELETE FROM reviews WHERE id = ?', (review_id,))
    conn.commit()
    summary = _review_summary(cursor, [row[1]])
    conn.close()
    return jsonify({'success': True, 'message': 'Review deleted.', 'summary': summary})

@app.route('/api/reviews', methods=['GET'])
def get_owner_reviews():
    """All reviews written about the properties of one owner (for the owner dashboard)."""
    owner_email = request.args.get('owner_email', '').strip().lower()
    if not owner_email:
        return jsonify({'success': False, 'message': 'owner_email required'}), 400

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute('SELECT id FROM properties WHERE owner_email = ?', (owner_email,))
    prop_ids = [r[0] for r in cursor.fetchall()]

    reviews = []
    if prop_ids:
        marks = ','.join('?' * len(prop_ids))
        cursor.execute(f'''
            SELECT r.id, r.property_id, p.name, COALESCE(u.fullname, r.user_name), r.rating, r.comment,
                   r.recommend, r.created_at
            FROM reviews r
            JOIN properties p ON p.id = r.property_id
            LEFT JOIN users u ON u.email = r.user_email
            WHERE r.property_id IN ({marks})
            ORDER BY r.id DESC
        ''', tuple(prop_ids))
        reviews = [{
            'id': r[0], 'property_id': r[1], 'property_name': r[2], 'name': r[3],
            'rating': r[4], 'comment': r[5] or '', 'recommend': bool(r[6]), 'created_at': r[7]
        } for r in cursor.fetchall()]

    summary = _review_summary(cursor, prop_ids)
    conn.close()
    return jsonify({'success': True, 'reviews': reviews, 'summary': summary})

# ── ADMIN APIs (need the token returned when the admin signs in) ──────────
@app.route('/api/admin/properties', methods=['GET'])
@admin_required
def admin_get_properties():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    expire_archived_properties(conn)
    cursor.execute('''
        SELECT p.id, p.owner_email, u.fullname, p.name, p.type, p.address, p.raw_rent, p.rent,
               p.total_rooms, p.avail_rooms, p.occupied, p.description, p.rules, p.amenities,
               p.image, p.lat, p.lon, p.images, p.status, p.review_note, p.created_at, p.reviewed_at, p.archived_at, p.archived_by,
               p.admin_disabled_at, p.admin_disabled_reason
        FROM properties p
        LEFT JOIN users u ON p.owner_email = u.email
        WHERE p.deleted_at IS NULL
        ORDER BY CASE p.status WHEN 'pending' THEN 0 ELSE 1 END, p.id DESC
    ''')
    rows = cursor.fetchall()
    conn.close()

    props = []
    for r in rows:
        props.append({
            'id': r[0], 'owner_email': r[1], 'owner_name': r[2] or 'Property Owner',
            'name': r[3], 'type': r[4], 'address': r[5], 'rawRent': r[6], 'rent': r[7],
            'totalRooms': r[8], 'availRooms': r[9], 'occupied': r[10],
            'desc': r[11], 'rules': r[12],
            'amenities': r[13].split(',') if r[13] else [],
            'image': r[14], 'lat': r[15], 'lon': r[16],
            'images': json.loads(r[17]) if r[17] else ([r[14]] if r[14] else []),
            'status': r[18] or 'approved', 'reviewNote': r[19] or '',
            'createdAt': r[20], 'reviewedAt': r[21], 'archivedAt': r[22], 'archivedBy': r[23],
            'adminDisabledAt': r[24], 'adminDisabledReason': r[25] or ''
        })
    return jsonify({'success': True, 'properties': props})

@app.route('/api/admin/properties/<int:prop_id>/review', methods=['POST'])
@admin_required
def admin_review_property(prop_id):
    data = request.json or {}
    status = data.get('status')
    note = (data.get('note') or '').strip()

    if status not in ('approved', 'rejected'):
        return jsonify({'success': False, 'message': 'Status must be approved or rejected.'}), 400

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    current = cursor.execute('SELECT status,archived_at FROM properties WHERE id=? AND deleted_at IS NULL', (prop_id,)).fetchone()
    if not current:
        conn.close(); return jsonify({'success': False, 'message': 'Listing not found.'}), 404
    if current[0] != 'pending' or current[1]:
        conn.close(); return jsonify({'success': False, 'message': 'Only pending listings can be reviewed.'}), 409

    if status == 'approved':
        blocker = app.config['DF_APPROVAL_BLOCKER'](prop_id)
        if blocker:
            conn.close()
            return jsonify({'success': False, 'message': blocker}), 400

    if status == 'approved':
        prop = cursor.execute('SELECT owner_email,name FROM properties WHERE id=? AND deleted_at IS NULL', (prop_id,)).fetchone()
        if not prop:
            conn.close(); return jsonify({'success': False, 'message': 'Listing not found.'}), 404
        starting_rent = property_room_rent_total(conn, prop_id)
        if starting_rent <= 0:
            conn.close(); return jsonify({'success': False, 'message': 'Add a valid monthly rent to every room before approving this listing.'}), 400
        cursor.execute('''INSERT INTO commissions(property_id,owner_email,property_name,rent_amount,rate,amount,status,reference_number)
            VALUES(?,?,?,?,?,?,'unpaid',?) ON CONFLICT(property_id) DO UPDATE SET
              owner_email=excluded.owner_email,property_name=excluded.property_name,rent_amount=excluded.rent_amount,
              rate=excluded.rate,amount=excluded.amount WHERE commissions.status!='paid' ''',
            (prop_id, prop[0].strip().lower(), prop[1], starting_rent, COMMISSION_RATE,
             round(starting_rent * COMMISSION_RATE, 2), f'DF-COM-{prop_id}-{uuid.uuid4().hex[:8].upper()}'))
    cursor.execute(
        "UPDATE properties SET status = ?, review_note = ?, reviewed_at = datetime('now') WHERE id = ? AND deleted_at IS NULL",
        (status, note if status == 'rejected' else None, prop_id))
    changed = cursor.rowcount
    conn.commit()
    conn.close()

    if not changed:
        return jsonify({'success': False, 'message': 'Listing not found.'}), 404

    try:
        conn = sqlite3.connect(DB_NAME)
        prop = conn.execute(
            'SELECT owner_email, name FROM properties WHERE id=? AND deleted_at IS NULL', (prop_id,)
        ).fetchone()
        conn.close()
        if prop and prop[0]:
            owner_email, prop_name = prop[0], prop[1] or 'your listing'
            if status == 'approved':
                notify_user(
                    owner_email,
                    'DormFinder — listing approved',
                    f'Hi,\n\nYour listing "{prop_name}" was approved.\n'
                    f'Open your owner dashboard: {PUBLIC_APP_URL}/owner-dashboard.html\n\n— DormFinder'
                )
            else:
                notify_user(
                    owner_email,
                    'DormFinder — listing needs changes',
                    f'Hi,\n\nYour listing "{prop_name}" was not approved.\n'
                    f'{("Admin note: " + note) if note else "Please review your listing details and resubmit."}\n'
                    f'Owner dashboard: {PUBLIC_APP_URL}/owner-dashboard.html\n\n— DormFinder'
                )
    except Exception as exc:
        logging.warning('Listing review email skipped: %s', exc)

    return jsonify({'success': True, 'message': f'Listing {status}.'})

@app.route('/api/admin/properties/<int:prop_id>/archive', methods=['POST'])
@admin_required
def admin_archive_property(prop_id):
    data = request.get_json(silent=True) or {}
    action = data.get('action', 'archive')
    if action != 'delete':
        return jsonify({'success': False, 'message': 'Invalid archive action.'}), 400
    conn = sqlite3.connect(DB_NAME)
    try:
        if action == 'delete':
            row = conn.execute('SELECT archived_at, deleted_at, archived_by FROM properties WHERE id=?', (prop_id,)).fetchone()
            if not row:
                return jsonify({'success': False, 'message': 'Listing not found.'}), 404
            if not row[0]:
                return jsonify({'success': False, 'message': 'Only archived listings can be deleted from DormFinder.'}), 409
            if row[1]:
                return jsonify({'success': False, 'message': 'This listing has already been removed.'}), 404
            if row[2] != 'owner':
                return jsonify({'success': False, 'message': 'Only listings archived by their owner can be removed here.'}), 409
            cur = conn.execute("UPDATE properties SET deleted_at=datetime('now') WHERE id=? AND archived_at IS NOT NULL AND archived_by='owner' AND deleted_at IS NULL", (prop_id,))
        conn.commit()
        if not cur.rowcount: return jsonify({'success': False, 'message': 'Listing not found.'}), 404
        message = 'Owner-archived listing removed from DormFinder. Related history was preserved.'
        return jsonify({'success': True, 'message': message})
    finally: conn.close()

@app.route('/api/admin/properties/<int:prop_id>/deactivation', methods=['POST'])
@admin_required
def admin_set_property_deactivation(prop_id):
    data = request.get_json(silent=True) or {}
    disabled = data.get('disabled') is True
    reason = (data.get('reason') or '').strip()[:1200]
    if disabled and len(reason) < 5:
        return jsonify({'success': False, 'message': 'Give the owner a clear deactivation reason.'}), 400

    conn = sqlite3.connect(DB_NAME)
    try:
        prop = conn.execute('SELECT archived_at,deleted_at FROM properties WHERE id=?', (prop_id,)).fetchone()
        if not prop or prop[1]:
            return jsonify({'success': False, 'message': 'Listing not found.'}), 404
        if prop[0]:
            return jsonify({'success': False, 'message': 'Restore the archived listing before changing its active status.'}), 409
        if disabled:
            conn.execute('''UPDATE properties SET admin_disabled_at=datetime('now'),admin_disabled_reason=?
                WHERE id=? AND deleted_at IS NULL AND archived_at IS NULL''', (reason, prop_id))
            conn.commit()
            return jsonify({'success': True, 'disabled': True, 'message': 'Property deactivated. The owner can see the reason in their dashboard.'})
        conn.execute('''UPDATE properties SET admin_disabled_at=NULL,admin_disabled_reason=NULL
            WHERE id=? AND deleted_at IS NULL AND archived_at IS NULL''', (prop_id,))
        conn.commit()
        return jsonify({'success': True, 'disabled': False, 'message': 'Property reactivated.'})
    finally:
        conn.close()

@app.route('/api/admin/properties/<int:prop_id>', methods=['PATCH'])
@admin_required
def admin_update_property(prop_id):
    data = request.get_json(silent=True) or {}
    allowed = {'name': 'name', 'type': 'type', 'address': 'address', 'barangay': 'barangay',
               'rawRent': 'raw_rent', 'desc': 'description', 'rules': 'rules'}
    updates = [(column, data[key]) for key, column in allowed.items() if key in data]
    if not updates: return jsonify({'success': False, 'message': 'No editable fields provided.'}), 400
    if 'rawRent' in data:
        try: rent_value = float(data['rawRent'])
        except (TypeError, ValueError): return jsonify({'success': False, 'message': 'Monthly rent must be a valid number.'}), 400
        if rent_value <= 0: return jsonify({'success': False, 'message': 'Monthly rent must be greater than zero.'}), 400
        updates.append(('rent', '₱' + format(rent_value, ',.2f').rstrip('0').rstrip('.')))
    conn = sqlite3.connect(DB_NAME)
    try:
        sql = 'UPDATE properties SET ' + ', '.join(f'{column}=?' for column, _ in updates) + " WHERE id=? AND deleted_at IS NULL AND status!='approved' AND archived_at IS NULL"
        cur = conn.execute(sql, [v for _, v in updates] + [prop_id])
        conn.commit()
        if not cur.rowcount: return jsonify({'success': False, 'message': 'Listing not found.'}), 404
        return jsonify({'success': True, 'message': 'Listing details updated.'})
    finally: conn.close()

@app.route('/api/admin/users', methods=['GET'])
@admin_required
def admin_get_users():
    status = request.args.get('status', 'active').lower()
    role = request.args.get('role', '').lower()
    query = (request.args.get('q') or '').strip()[:120]
    if status not in ('all', 'active', 'suspended', 'archived') or role not in ('', 'student', 'owner', 'admin'):
        return jsonify({'success': False, 'message': 'Invalid user filter.'}), 400
    conn = sqlite3.connect(DB_NAME); conn.row_factory = sqlite3.Row
    stats = conn.execute('''SELECT COUNT(*) total,
        SUM(CASE WHEN role='student' THEN 1 ELSE 0 END) students,
        SUM(CASE WHEN role='owner' THEN 1 ELSE 0 END) owners,
        SUM(CASE WHEN COALESCE(active,1)=0 AND archived_at IS NULL THEN 1 ELSE 0 END) suspended
        FROM users''').fetchone()
    clauses, params = [], []
    if status == 'active': clauses.append('archived_at IS NULL AND COALESCE(active,1)=1')
    elif status == 'suspended': clauses.append('archived_at IS NULL AND COALESCE(active,1)=0')
    elif status == 'archived': clauses.append('archived_at IS NOT NULL')
    if role: clauses.append('role=?'); params.append(role)
    if query: clauses.append('(fullname LIKE ? OR email LIKE ?)'); params.extend([f'%{query}%', f'%{query}%'])
    where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
    rows = conn.execute(f'''SELECT u.id,u.fullname,u.email,u.role,u.phone,u.address,u.bio,u.school,u.course,u.year_level,
        u.business_name,u.owner_type,u.created_at,u.archived_at,u.suspension_reason,COALESCE(u.active,1) active,
        (SELECT COUNT(*) FROM properties p WHERE lower(p.owner_email)=lower(u.email)) listing_count,
        (SELECT COUNT(*) FROM bookings b WHERE lower(b.student_email)=lower(u.email)) student_bookings,
        (SELECT COUNT(*) FROM bookings b WHERE lower(b.owner_email)=lower(u.email)) owner_bookings
        FROM users u{where} ORDER BY u.id DESC''', params).fetchall()
    conn.close()
    users_out = []
    for r in rows:
        d = dict(r); d['name'] = d.pop('fullname')
        d['status'] = 'Archived' if d['archived_at'] else ('Active' if d['active'] else 'Suspended')
        users_out.append(d)
    return jsonify({'success': True, 'users': users_out, 'stats': dict(stats)})

@app.route('/api/admin/users/<int:user_id>', methods=['GET'])
@admin_required
def admin_user_details(user_id):
    conn = sqlite3.connect(DB_NAME); conn.row_factory = sqlite3.Row
    u = conn.execute('''SELECT id,fullname name,email,role,phone,address,bio,school,course,year_level,business_name,owner_type,
        created_at,archived_at,suspension_reason,COALESCE(active,1) active FROM users WHERE id=?''', (user_id,)).fetchone()
    if not u: conn.close(); return jsonify({'success':False,'message':'User not found.'}),404
    user = dict(u); user['status'] = 'Archived' if user['archived_at'] else ('Active' if user['active'] else 'Suspended')
    if user['role'] == 'student':
        user['bookings'] = [dict(x) for x in conn.execute('''SELECT id,property_name,room_name,owner_email,move_in_date,status,created_at
            FROM bookings WHERE lower(student_email)=lower(?) ORDER BY id DESC LIMIT 100''',(user['email'],)).fetchall()]
    elif user['role'] == 'owner':
        user['properties'] = [dict(x) for x in conn.execute('''SELECT id,name,type,address,status,archived_at,created_at
            FROM properties WHERE lower(owner_email)=lower(?) ORDER BY id DESC''',(user['email'],)).fetchall()]
        user['bookings'] = [dict(x) for x in conn.execute('''SELECT id,property_name,room_name,student_name,student_email,move_in_date,status,created_at
            FROM bookings WHERE lower(owner_email)=lower(?) ORDER BY id DESC LIMIT 100''',(user['email'],)).fetchall()]
    user['message_count'] = conn.execute('SELECT COUNT(*) FROM messages WHERE lower(sender_email)=lower(?) OR lower(receiver_email)=lower(?)',(user['email'],user['email'])).fetchone()[0]
    conn.close(); return jsonify({'success':True,'user':user})

@app.route('/api/admin/accounts/by-email', methods=['GET'])
@admin_required
def admin_account_by_email():
    """Compact account card for Admin Reports — real SQLite user + report counts."""
    email = (request.args.get('email') or '').strip().lower()
    if not email or '@' not in email or len(email) > 254:
        return jsonify({'success': False, 'message': 'A valid account email is required.'}), 400
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    try:
        u = conn.execute('''SELECT id,fullname name,email,role,phone,address,school,course,year_level,
            business_name,owner_type,created_at,archived_at,suspension_reason,COALESCE(active,1) active
            FROM users WHERE lower(email)=lower(?)''', (email,)).fetchone()
        if not u:
            return jsonify({'success': False, 'message': 'No registered account found for that email.'}), 404
        user = dict(u)
        user['status'] = 'Archived' if user['archived_at'] else ('Active' if user['active'] else 'Suspended')
        submitted = conn.execute('''SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN status='open' THEN 1 ELSE 0 END) AS open_count,
            SUM(CASE WHEN status='resolved' THEN 1 ELSE 0 END) AS resolved_count
            FROM reports WHERE lower(reporter_email)=lower(?)''', (email,)).fetchone()
        against = conn.execute('''SELECT COUNT(*) AS total,
            SUM(CASE WHEN r.status='open' THEN 1 ELSE 0 END) AS open_count,
            SUM(CASE WHEN r.status='resolved' THEN 1 ELSE 0 END) AS resolved_count
            FROM reports r
            JOIN properties p ON p.id = r.property_id
            WHERE lower(p.owner_email)=lower(?)''', (email,)).fetchone()
        return jsonify({
            'success': True,
            'account': {
                'id': user['id'],
                'name': user['name'],
                'email': user['email'],
                'role': user['role'],
                'status': user['status'],
                'createdAt': user['created_at'],
                'phone': user['phone'] or '',
                'school': user['school'] or '',
                'businessName': user['business_name'] or '',
                'suspensionReason': user['suspension_reason'] or '',
            },
            'reportStats': {
                'total': int(submitted['total'] or 0),
                'open': int(submitted['open_count'] or 0),
                'resolved': int(submitted['resolved_count'] or 0),
            },
            'reportsAgainst': {
                'total': int(against['total'] or 0),
                'open': int(against['open_count'] or 0),
                'resolved': int(against['resolved_count'] or 0),
            },
        })
    finally:
        conn.close()

@app.route('/api/admin/users/<int:user_id>', methods=['PATCH'])
@admin_required
def admin_edit_user(user_id):
    data = request.get_json(silent=True) or {}
    allowed = {'fullname': ('name', 120), 'phone': ('phone', 40), 'address': ('address', 300), 'bio': ('bio', 1000),
               'school': ('school', 200), 'course': ('course', 200), 'year_level': ('year_level', 80),
               'business_name': ('business_name', 200), 'owner_type': ('owner_type', 20)}
    conn = sqlite3.connect(DB_NAME); conn.row_factory = sqlite3.Row
    target = conn.execute('SELECT id,email,role FROM users WHERE id=?',(user_id,)).fetchone()
    actor = token_identity('admin')
    if not target: conn.close(); return jsonify({'success':False,'message':'User not found.'}),404
    if target['role'] == 'admin': conn.close(); return jsonify({'success':False,'message':'Administrator accounts are protected.'}),403
    if actor and actor.get('email','').lower() == target['email'].lower(): conn.close(); return jsonify({'success':False,'message':'You cannot edit your own account here.'}),403
    fields=[]; values=[]
    for col,(key,limit) in allowed.items():
        if key not in data: continue
        value=data[key]
        if not isinstance(value,str) or len(value.strip())>limit:
            conn.close(); return jsonify({'success':False,'message':f'{key.replace("_"," ").title()} is invalid or too long.'}),400
        value=value.strip()
        if col=='fullname' and not value:
            conn.close(); return jsonify({'success':False,'message':'Full name is required.'}),400
        if col in ('school','course','year_level') and target['role']!='student': continue
        if col in ('business_name','owner_type') and target['role']!='owner': continue
        if col=='owner_type' and value not in ('','Individual','Business'):
            conn.close(); return jsonify({'success':False,'message':'Owner type must be Individual or Business.'}),400
        fields.append(col); values.append(value)
    if not fields: conn.close(); return jsonify({'success':False,'message':'No permitted changes provided.'}),400
    actor_email=actor.get('email','') if actor else ''
    conn.execute('UPDATE users SET '+','.join(f'{x}=?' for x in fields)+' WHERE id=?',values+[user_id])
    conn.execute('INSERT INTO admin_audit_log(admin_email,action,target_user_id,details) VALUES(?,?,?,?)',(actor_email,'edit',user_id,json.dumps({'fields':fields})))
    conn.commit(); conn.close(); return jsonify({'success':True,'message':'Account information updated.'})

@app.route('/api/admin/users/<int:user_id>/status', methods=['POST'])
@admin_required
def admin_set_user_status(user_id):
    data=request.get_json(silent=True) or {}; status=str(data.get('status','')).lower()
    if status not in ('active','suspended','archived'): return jsonify({'success':False,'message':'Choose Active, Suspended, or Archived.'}),400
    reason=str(data.get('reason','')).strip()
    if status=='suspended' and (not reason or len(reason)>500): return jsonify({'success':False,'message':'A suspension reason is required (up to 500 characters).'}),400
    actor=token_identity('admin'); conn = sqlite3.connect(DB_NAME); conn.row_factory=sqlite3.Row
    try:
        target=conn.execute('SELECT email,role FROM users WHERE id=?',(user_id,)).fetchone()
        if not target: return jsonify({'success':False,'message':'User not found.'}),404
        if target['role']=='admin': return jsonify({'success':False,'message':'Administrator accounts are protected.'}),403
        if actor and actor.get('email','').lower()==target['email'].lower(): return jsonify({'success':False,'message':'You cannot change your own account status.'}),403
        if status=='archived': conn.execute("UPDATE users SET archived_at=datetime('now'),active=0 WHERE id=?",(user_id,))
        elif status=='suspended': conn.execute('UPDATE users SET archived_at=NULL,active=0,suspension_reason=? WHERE id=?',(reason,user_id))
        else: conn.execute('UPDATE users SET archived_at=NULL,active=1,suspension_reason=NULL WHERE id=?',(user_id,))
        conn.execute('INSERT INTO admin_audit_log(admin_email,action,target_user_id,details) VALUES(?,?,?,?)',
                     (actor.get('email','') if actor else '',status,user_id,json.dumps({'reason':reason} if status=='suspended' else {})))
        conn.commit()
        return jsonify({'success': True, 'status':status.title()})
    finally: conn.close()

@app.route('/api/admin/bookings', methods=['GET'])
@admin_required
def admin_get_bookings():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute('''
        SELECT id, property_name, room_name, student_name, student_email, owner_email,
               move_in_date, rent, status, created_at
        FROM bookings ORDER BY id DESC
    ''')
    rows = cursor.fetchall()
    conn.close()
    return jsonify({'success': True, 'bookings': [
        {'id': r[0], 'property_name': r[1], 'room_name': r[2], 'student_name': r[3],
         'student_email': r[4], 'owner_email': r[5], 'move_in_date': r[6], 'rent': r[7],
         'status': r[8], 'created_at': r[9]} for r in rows
    ]})

# ── BOOKING APIs ──────────────────────────────────────────
@app.route('/api/bookings', methods=['POST'])
def create_booking():
    data = request.get_json(silent=True) or {}
    identity = token_identity('student')
    if not identity:
        return jsonify({'success': False, 'message': 'Student sign-in required.'}), 401
    property_id = data.get('property_id')
    property_name = data.get('property_name')
    room_name = data.get('room_name')
    student_name = data.get('student_name')
    student_email = data.get('student_email', '').strip().lower()
    if student_email != (identity.get('email') or '').lower():
        return jsonify({'success': False, 'message': 'Booking must be submitted for the signed-in student.'}), 403
    owner_email = data.get('owner_email', '').strip().lower()
    move_in_date = data.get('move_in_date')
    message = data.get('message', '')
    rent = data.get('rent')
    room_id = data.get('room_id')

    if not property_id or not student_email or not owner_email or not move_in_date:
        return jsonify({'success': False, 'message': 'Missing required booking details.'}), 400
    try:
        move_in_day = datetime.strptime(str(move_in_date), '%Y-%m-%d').date()
    except ValueError: return jsonify({'success': False, 'message': 'Choose a valid move-in date.'}), 400
    manila_today = datetime.now(timezone(timedelta(hours=8))).date()
    if move_in_day < manila_today:
        return jsonify({'success': False, 'message': 'Choose today or a future move-in date.'}), 400
    if len(str(message)) > 1000: return jsonify({'success': False, 'message': 'Keep your message under 1000 characters.'}), 400
    expire_stale_reservations()
    conn = sqlite3.connect(DB_NAME)
    student = conn.execute('SELECT fullname FROM users WHERE lower(email)=lower(?) AND role=\'student\'', (student_email,)).fetchone()
    if not student:
        conn.close(); return jsonify({'success': False, 'message': 'Student account not found.'}), 404
    student_name = student[0]

    cursor = conn.cursor()
    cursor.execute('BEGIN IMMEDIATE')
    cursor.execute("SELECT property_name,status FROM bookings WHERE lower(student_email)=lower(?) AND status IN ('pending','approved') ORDER BY id DESC LIMIT 1", (student_email,))
    existing_booking = cursor.fetchone()
    if existing_booking:
        conn.rollback()
        conn.close()
        status_label = 'pending' if existing_booking[1] == 'pending' else 'approved'
        return jsonify({'success': False, 'message': f'You already have a {status_label} booking request for {existing_booking[0]}. Resolve that request before booking another property.'}), 409
    cursor.execute('''SELECT p.status,p.archived_at,p.owner_email,p.name,COALESCE(u.active,1),u.archived_at,
        CASE WHEN (EXISTS (SELECT 1 FROM commissions c WHERE c.property_id=p.id AND c.status='waived') OR EXISTS
          (SELECT 1 FROM monthly_commission_payments mcp WHERE mcp.property_id=p.id AND mcp.billing_month=strftime('%Y-%m','now','+8 hours') AND mcp.status='paid')) THEN 1 ELSE 0 END,
        p.admin_disabled_at
        FROM properties p LEFT JOIN users u ON lower(u.email)=lower(p.owner_email) WHERE p.id=? AND p.deleted_at IS NULL''', (property_id,))
    prop_row = cursor.fetchone()
    if not prop_row or prop_row[0] != 'approved' or prop_row[1] or not prop_row[4] or prop_row[5] or not prop_row[6] or prop_row[7] or (prop_row[2] or '').lower() != owner_email:
        conn.close()
        return jsonify({'success': False, 'message': 'This property is not currently accepting booking requests.'}), 400
    cursor.execute('SELECT room_name, available_slots, monthly_rate, status FROM rooms WHERE id=? AND property_id=?', (room_id, property_id))
    room = cursor.fetchone()
    if not room or room[1] is None or room[1] < 1 or room[3] != 'available':
        conn.close()
        return jsonify({'success': False, 'message': 'That room has no available slots.'}), 400
    room_name, rent, property_name = room[0], str(room[2]), prop_row[3]
    cursor.execute('''
        INSERT INTO bookings (property_id, room_id, property_name, room_name, student_name, student_email, owner_email, move_in_date, message, rent, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
    ''', (property_id, room_id, property_name, room_name, student_name, student_email, owner_email, move_in_date, message, rent))
    conn.commit()
    conn.close()

    notify_user(
        owner_email,
        'DormFinder — new booking request',
        f'Hi,\n\n{student_name} requested to book {property_name} ({room_name}) for {move_in_date}.\n'
        f'Review it in your owner dashboard: {PUBLIC_APP_URL}/owner-dashboard.html\n\n— DormFinder'
    )

    return jsonify({'success': True, 'message': 'Booking request submitted successfully!'})

def _expires_at(approved_at, move_in_date=None):
    """The reservation is held until 2 days after the student's move-in date
    (move in on 12-02 -> expires 12-04). If the move-in date is missing or already earlier than
    the approval, it falls back to 2 days after approval so it never expires instantly."""
    from datetime import datetime, timedelta, timezone
    candidates = []
    if move_in_date:
        try:
            candidates.append(datetime.strptime(str(move_in_date)[:10], '%Y-%m-%d') + timedelta(days=RESERVATION_HOLD_DAYS))
        except ValueError:
            pass
    if approved_at:
        try:
            utc = datetime.strptime(str(approved_at)[:19], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
            local = utc.astimezone().replace(tzinfo=None)   # approved_at is stored in UTC
            candidates.append(local + timedelta(days=RESERVATION_HOLD_DAYS))
        except ValueError:
            pass
    return max(candidates) if candidates else None

def _expires_at_str(approved_at, move_in_date=None):
    dt = _expires_at(approved_at, move_in_date)
    return dt.strftime('%Y-%m-%d %H:%M:%S') if dt else None

@app.route('/api/bookings', methods=['GET'])
def get_bookings():
    identity = token_identity()
    if not identity or identity.get('role') not in ('student', 'owner'):
        return jsonify({'success': False, 'message': 'Please sign in to view booking requests.'}), 401
    expire_stale_reservations()
    requested_student = request.args.get('student_email', '').strip().lower()
    requested_owner = request.args.get('owner_email', '').strip().lower()
    if identity['role'] == 'student':
        if requested_owner or (requested_student and requested_student != identity['email'].lower()):
            return jsonify({'success': False, 'message': 'You can only view your own booking requests.'}), 403
        student_email, owner_email = identity['email'].lower(), ''
    else:
        if requested_student or (requested_owner and requested_owner != identity['email'].lower()):
            return jsonify({'success': False, 'message': 'You can only view requests for your own properties.'}), 403
        student_email, owner_email = '', identity['email'].lower()

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()

    if student_email:
        # JOIN owner + property so the student can open the booking and see who the owner is
        cursor.execute('''
            SELECT b.id, b.property_name, b.room_name, b.student_name, b.move_in_date, b.message,
                   b.rent, b.status, b.created_at,
                   b.property_id, b.owner_email, uo.fullname, uo.phone, p.address, p.image, b.approved_at, room.room_type
            FROM bookings b
            LEFT JOIN users uo ON uo.email = b.owner_email
            LEFT JOIN properties p ON p.id = b.property_id
            LEFT JOIN rooms room ON room.id = b.room_id
            WHERE b.student_email = ? ORDER BY b.id DESC
        ''', (student_email,))
    elif owner_email:
        # LEFT JOIN users so the owner can open the student's profile (phone / address / bio)
        cursor.execute('''
            SELECT b.id, b.property_name, b.room_name, b.student_name, b.student_email, b.move_in_date,
                   b.message, b.rent, b.status, b.created_at, b.property_id,
                   u.phone, u.address, u.bio, b.approved_at
            FROM bookings b
            LEFT JOIN users u ON u.email = b.student_email
            WHERE b.owner_email = ? AND COALESCE(b.owner_hidden, 0) = 0 ORDER BY b.id DESC
        ''', (owner_email,))
    else:
        conn.close()
        return jsonify({'success': False, 'message': 'Email parameters required.'}), 400

    rows = cursor.fetchall()
    conn.close()

    bookings = []
    for r in rows:
        if student_email:
            bookings.append({
                'id': r[0],
                'property_name': r[1],
                'room_name': r[2],
                'student_name': r[3],
                'move_in_date': r[4],
                'message': r[5],
                'rent': r[6],
                'status': r[7],
                'created_at': r[8],
                'property_id': r[9],
                'owner_email': r[10],
                'owner_name': r[11] or 'Property Owner',
                'owner_phone': r[12] or '',
                'property_address': r[13] or '',
                'property_image': r[14] or '',
                'approved_at': r[15],
                'expires_at': _expires_at_str(r[15], r[4]),
                'room_type': r[16] or ''
            })
        else:
            bookings.append({
                'id': r[0],
                'property_name': r[1],
                'room_name': r[2],
                'student_name': r[3],
                'student_email': r[4],
                'move_in_date': r[5],
                'message': r[6],
                'rent': r[7],
                'status': r[8],
                'created_at': r[9],
                'property_id': r[10],
                'student_phone': r[11] or '',
                'student_address': r[12] or '',
                'student_bio': r[13] or '',
                'approved_at': r[14],
                'expires_at': _expires_at_str(r[14], r[5])
            })

    return jsonify({'success': True, 'bookings': bookings})

@app.route('/api/bookings/<int:booking_id>/status', methods=['POST'])
def update_booking_status(booking_id):
    data = request.get_json(silent=True) or {}
    identity = token_identity('owner')
    if not identity:
        return jsonify({'success': False, 'message': 'Owner sign-in required.'}), 401
    new_status = data.get('status')

    # approved  -> property becomes Reserved for 2 days
    # confirmed -> student arrived / moved in: property becomes Taken
    # rejected  -> request declined (frees the property if it was being held)
    if new_status not in ['approved', 'rejected', 'confirmed']:
        return jsonify({'success': False, 'message': 'Invalid status.'}), 400

    expire_stale_reservations()
    conn = sqlite3.connect(DB_NAME)
    conn.execute('BEGIN IMMEDIATE')
    cursor = conn.cursor()
    cursor.execute('''SELECT property_id, room_id, status, owner_email, student_email, student_name,
                             property_name, room_name FROM bookings WHERE id = ?''', (booking_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        return jsonify({'success': False, 'message': 'Booking not found.'}), 404
    property_id, room_id, old_status, booking_owner, student_email, student_name, property_name, room_name = row
    if (booking_owner or '').lower() != (identity.get('email') or '').lower():
        conn.close(); return jsonify({'success': False, 'message': 'You can only manage bookings for your own properties.'}), 403

    if new_status == 'approved':
        if old_status != 'pending':
            conn.close()
            return jsonify({'success': False, 'message': f'This request is already {old_status}.'}), 400
        cursor.execute('SELECT capacity, status FROM rooms WHERE id = ?', (room_id,))
        room_row = cursor.fetchone()
        active = cursor.execute("SELECT COUNT(*) FROM bookings WHERE room_id=? AND status IN ('approved','confirmed')", (room_id,)).fetchone()[0] if room_id else 0
        available_spaces = max(0, room_row[0] - active) if room_row and room_row[0] is not None else 0
        if not room_row or room_row[0] is None or available_spaces < 1 or room_row[1] != 'available':
            conn.close()
            return jsonify({'success': False, 'message': 'This room has no slots available.'}), 400
        new_slots = available_spaces - 1
        cursor.execute("UPDATE rooms SET available_slots=?, status=CASE WHEN ?=0 THEN 'fully_occupied' ELSE status END, updated_at=datetime('now') WHERE id=? AND status='available'", (new_slots, new_slots, room_id))
        if cursor.rowcount != 1:
            conn.rollback(); conn.close(); return jsonify({'success': False, 'message': 'This room has no slots available.'}), 400
        _sync_room_summary(cursor, property_id)
        cursor.execute("UPDATE bookings SET status = 'approved', approved_at = datetime('now'), updated_at = datetime('now') WHERE id = ?", (booking_id,))
        message = 'Booking approved. One room slot is reserved for 2 days.'
    elif new_status == 'confirmed':
        if old_status != 'approved':
            conn.close()
            return jsonify({'success': False, 'message': 'Only an approved booking can be marked as moved in.'}), 400
        cursor.execute("UPDATE bookings SET status = 'confirmed', updated_at = datetime('now') WHERE id = ?", (booking_id,))
        message = 'Move-in recorded. This booking is now in Booking History under Completed.'
    else:
        if old_status not in ('pending', 'approved'):
            conn.close()
            return jsonify({'success': False, 'message': f'This request is already {old_status} and cannot be declined.'}), 400
        cursor.execute("UPDATE bookings SET status = 'rejected', updated_at = datetime('now') WHERE id = ?", (booking_id,))
        if old_status == 'approved':
            if room_id:
                room = cursor.execute('SELECT capacity FROM rooms WHERE id=?', (room_id,)).fetchone()
                active = cursor.execute("SELECT COUNT(*) FROM bookings WHERE room_id=? AND status IN ('approved','confirmed')", (room_id,)).fetchone()[0]
                if room and room[0] is not None:
                    slots = max(0, room[0] - active)
                    cursor.execute("UPDATE rooms SET available_slots=?, status=CASE WHEN ?=0 THEN 'fully_occupied' ELSE 'available' END, updated_at=datetime('now') WHERE id=?", (slots, slots, room_id))
                _sync_room_summary(cursor, property_id)
        message = 'Booking request rejected.'

    conn.commit()
    conn.close()

    prop_label = property_name or 'your property'
    room_label = room_name or 'room'
    student_label = student_name or 'Student'
    if new_status == 'approved':
        notify_user(
            student_email,
            'DormFinder — booking approved',
            f'Hi {student_label},\n\nYour booking request for {prop_label} ({room_label}) was approved.\n'
            f'Sign in to DormFinder to review next steps: {PUBLIC_APP_URL}/signin.html\n\n— DormFinder'
        )
    elif new_status == 'confirmed':
        notify_user(
            student_email,
            'DormFinder — move-in recorded',
            f'Hi {student_label},\n\nThe owner marked your move-in for {prop_label} ({room_label}).\n'
            f'View your booking in DormFinder: {PUBLIC_APP_URL}/student-dashboard.html\n\n— DormFinder'
        )
    elif new_status == 'rejected':
        notify_user(
            student_email,
            'DormFinder — booking update',
            f'Hi {student_label},\n\nYour booking request for {prop_label} ({room_label}) was declined.\n'
            f'Browse other listings: {PUBLIC_APP_URL}/browser.html\n\n— DormFinder'
        )

    return jsonify({'success': True, 'message': message})

@app.route('/api/bookings/<int:booking_id>/remove', methods=['POST'])
def owner_remove_booking(booking_id):
    """Owner removes a finished request (rejected / cancelled / expired) from their list.
    The student still sees it in their own bookings."""
    identity = token_identity('owner')
    if not identity:
        return jsonify({'success': False, 'message': 'Owner sign-in required.'}), 401
    owner_email = identity['email'].strip().lower()

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute('SELECT owner_email, status FROM bookings WHERE id = ?', (booking_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        return jsonify({'success': False, 'message': 'Booking not found.'}), 404
    if (row[0] or '').strip().lower() != owner_email:
        conn.close()
        return jsonify({'success': False, 'message': 'You can only remove requests for your own properties.'}), 403
    if row[1] not in ('rejected', 'cancelled', 'expired'):
        conn.close()
        return jsonify({'success': False, 'message': 'Only rejected, cancelled or expired requests can be removed.'}), 400

    cursor.execute('UPDATE bookings SET owner_hidden = 1 WHERE id = ?', (booking_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'message': 'Request removed.'})

@app.route('/api/bookings/<int:booking_id>/cancel', methods=['POST'])
def cancel_booking(booking_id):
    """A student cancels their own booking. Only allowed while it is still pending (not yet approved)."""
    data = request.json or {}
    identity = token_identity('student')
    if not identity:
        return jsonify({'success': False, 'message': 'Student sign-in required.'}), 401
    student_email = (data.get('student_email') or '').strip().lower()
    if student_email != (identity.get('email') or '').lower():
        return jsonify({'success': False, 'message': 'You can only cancel your own bookings.'}), 403
    if not student_email:
        return jsonify({'success': False, 'message': 'Student email required.'}), 400

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute('SELECT student_email, status FROM bookings WHERE id = ?', (booking_id,))
    row = cursor.fetchone()

    if not row:
        conn.close()
        return jsonify({'success': False, 'message': 'Booking not found.'}), 404
    if row[0].strip().lower() != student_email:
        conn.close()
        return jsonify({'success': False, 'message': 'You can only cancel your own bookings.'}), 403
    if row[1] != 'pending':
        conn.close()
        if row[1] == 'approved':
            msg = 'This booking was already approved by the owner and can no longer be cancelled.'
        else:
            msg = f'This booking is already {row[1]} and cannot be cancelled.'
        return jsonify({'success': False, 'message': msg}), 400

    cursor.execute("UPDATE bookings SET status = 'cancelled', updated_at = datetime('now') WHERE id = ?", (booking_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'message': 'Booking cancelled.'})

@app.route('/api/bookings/history', methods=['GET'])
def get_booking_history():
    """Returns terminal-status bookings (confirmed / rejected / cancelled / expired)
    for the authenticated owner, regardless of the owner_hidden flag.
    The owner_hidden flag only controls the Active Requests list, not history."""
    identity = token_identity('owner')
    if not identity:
        return jsonify({'success': False, 'message': 'Owner sign-in required.'}), 401
    owner_email = identity['email'].strip().lower()

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute('''
        SELECT b.id, b.property_name, b.room_name, b.student_name, b.student_email,
               b.move_in_date, b.rent, b.status, b.created_at,
               COALESCE(b.updated_at, b.approved_at, b.created_at) AS status_at,
               b.message, u.phone, u.address, u.bio
        FROM bookings b
        LEFT JOIN users u ON lower(u.email) = lower(b.student_email)
        WHERE lower(b.owner_email) = ?
          AND b.status IN ('confirmed', 'rejected', 'cancelled', 'expired')
        ORDER BY status_at DESC, b.id DESC
    ''', (owner_email,))
    rows = cursor.fetchall()
    conn.close()

    history = []
    for r in rows:
        history.append({
            'id':            r[0],
            'property_name': r[1],
            'room_name':     r[2],
            'student_name':  r[3],
            'student_email': r[4],
            'move_in_date':  r[5],
            'rent':          r[6],
            'status':        r[7],
            'created_at':    r[8],
            'updated_at':    r[9],
            'message':       r[10] or '',
            'student_phone': r[11] or '',
            'student_address': r[12] or '',
            'student_bio':   r[13] or '',
        })
    return jsonify({'success': True, 'history': history})

# ── NOTIFICATION READ-STATE APIs ─────────────────────────
@app.route('/api/notifications/reads', methods=['GET'])
def get_notification_reads():
    """Return all notif_id values the caller has marked read (read=1)
    so the frontend can sync its localStorage cache on login."""
    identity = token_identity()
    if not identity:
        return jsonify({'success': False, 'message': 'Sign in required.'}), 401
    email = identity['email'].strip().lower()
    conn = sqlite3.connect(DB_NAME)
    rows = conn.execute(
        "SELECT notif_id FROM notification_reads WHERE user_email = ? AND read = 1",
        (email,)
    ).fetchall()
    conn.close()
    return jsonify({'success': True, 'read_ids': [r[0] for r in rows]})


@app.route('/api/notifications/read', methods=['POST'])
def set_notification_read():
    """Mark one or more notification IDs as read or unread for the caller.

    Body: { "ids": ["id1", "id2", ...], "read": true }   (read defaults to true)
          or { "mark_all": true, "ids": ["id1", ...] }   convenience for mark-all
    """
    identity = token_identity()
    if not identity:
        return jsonify({'success': False, 'message': 'Sign in required.'}), 401
    email = identity['email'].strip().lower()
    data = request.get_json(silent=True) or {}

    ids  = data.get('ids') or []
    read = 0 if data.get('read') is False else 1   # default to marking as read

    if not isinstance(ids, list) or not ids:
        return jsonify({'success': False, 'message': 'Provide a non-empty "ids" list.'}), 400
    # Guard against absurdly large payloads
    ids = [str(i) for i in ids if i][:200]

    conn = sqlite3.connect(DB_NAME)
    conn.execute('BEGIN')
    for nid in ids:
        conn.execute(
            '''INSERT INTO notification_reads(user_email, notif_id, read, updated_at)
               VALUES(?, ?, ?, datetime('now'))
               ON CONFLICT(user_email, notif_id)
               DO UPDATE SET read = excluded.read, updated_at = excluded.updated_at''',
            (email, nid, read)
        )
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'updated': len(ids)})


# ── MESSAGING APIs ────────────────────────────────────────
@app.route('/api/messages', methods=['POST'])
def send_message():
    identity = token_identity()
    if not identity or identity.get('role') not in ('student', 'owner'):
        return jsonify({'success': False, 'message': 'Please sign in to send a message.'}), 401
    data = request.get_json(silent=True) or {}
    property_id = data.get('property_id')
    message = (data.get('message') or '').strip()
    if not message:
        return jsonify({'success': False, 'message': 'Write a message before sending.'}), 400
    if len(message) > 5000:
        return jsonify({'success': False, 'message': 'Message must be 5,000 characters or fewer.'}), 400
    try:
        property_id = int(property_id)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': 'A valid property is required.'}), 400

    sender_email = identity['email'].strip().lower()
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    sender = conn.execute('SELECT fullname, role FROM users WHERE lower(email)=?', (sender_email,)).fetchone()
    prop = conn.execute('SELECT id, name, owner_email, status, archived_at FROM properties WHERE id=? AND deleted_at IS NULL', (property_id,)).fetchone()
    if not sender or not prop:
        conn.close()
        return jsonify({'success': False, 'message': 'The account or property could not be found.'}), 404

    if sender['role'] == 'student':
        # Students start direct inquiries to the owner of an approved, public listing.
        if prop['status'] != 'approved' or prop['archived_at']:
            conn.close()
            return jsonify({'success': False, 'message': 'This property is not currently available for inquiries.'}), 403
        receiver_email = prop['owner_email'].strip().lower()
    else:
        receiver_email = (data.get('receiver_email') or '').strip().lower()
        if receiver_email == sender_email or not receiver_email:
            conn.close()
            return jsonify({'success': False, 'message': 'Choose a student from an existing conversation.'}), 400
        if prop['owner_email'].strip().lower() != sender_email:
            conn.close()
            return jsonify({'success': False, 'message': 'You can only reply about your own property.'}), 403
        # Owners may reply only to a student already connected to this property.
        thread_exists = conn.execute('''SELECT 1 FROM messages WHERE property_id=? AND
            ((lower(sender_email)=? AND lower(receiver_email)=?) OR
             (lower(sender_email)=? AND lower(receiver_email)=?)) LIMIT 1''',
            (property_id, sender_email, receiver_email, receiver_email, sender_email)).fetchone()
        student = conn.execute('SELECT role FROM users WHERE lower(email)=?', (receiver_email,)).fetchone()
        if not thread_exists or not student or student['role'] != 'student':
            conn.close()
            return jsonify({'success': False, 'message': 'This conversation is no longer available.'}), 403

    sender_name = sender['fullname'] or ('Student' if sender['role'] == 'student' else 'Property Owner')
    property_name = prop['name']
    conn.row_factory = None
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO messages (property_id, property_name, sender_email, sender_name, receiver_email, message)
        VALUES (?, ?, ?, ?, ?, ?)
    ''', (property_id, property_name, sender_email, sender_name, receiver_email, message))
    conn.commit()
    conn.close()

    return jsonify({'success': True, 'message': 'Message sent successfully!'})

@app.route('/api/messages', methods=['GET'])
def get_messages():
    identity = token_identity()
    if not identity or identity.get('role') not in ('student', 'owner'):
        return jsonify({'success': False, 'message': 'Please sign in to view messages.'}), 401
    user_email = identity['email'].strip().lower()
    requested_email = request.args.get('email', '').strip().lower()
    if requested_email and requested_email != user_email:
        return jsonify({'success': False, 'message': 'You can only view your own messages.'}), 403

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute('''
        SELECT id, property_id, property_name, sender_email, sender_name, receiver_email, message, created_at
        FROM messages 
        WHERE sender_email = ? OR receiver_email = ?
        ORDER BY created_at ASC
    ''', (user_email, user_email))
    rows = cursor.fetchall()
    conn.close()

    msgs = []
    for r in rows:
        msgs.append({
            'id': r[0],
            'property_id': r[1],
            'property_name': r[2],
            'sender_email': r[3],
            'sender_name': r[4],
            'receiver_email': r[5],
            'message': r[6],
            'created_at': r[7]
        })
    return jsonify({'success': True, 'messages': msgs})

if __name__ == '__main__':
    init_db()
    expire_stale_reservations()
    webbrowser.open_new('http://127.0.0.1:5000/')
    print('Starting Dorm Finder database server...')
    app.run(host='127.0.0.1', port=5000, debug=True)
