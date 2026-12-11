"""EduPilot — plateforme de gestion scolaire multi-établissements."""
import os, sqlite3, secrets, unicodedata, re, json, datetime, calendar, functools, smtplib, csv, io, hashlib, time, hmac, base64, struct, zipfile, html
from openpyxl import load_workbook
from flask import Response
from contextlib import contextmanager
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
from urllib.parse import urlsplit, quote
from flask import Flask, request, redirect, url_for, render_template, flash, session, abort, jsonify, make_response
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.exceptions import HTTPException
from flask import send_file

ROOT = Path(__file__).parent
app = Flask(__name__)
app.secret_key = os.getenv('SECRET_KEY') or secrets.token_hex(32)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=os.getenv('PUBLIC_BASE_URL','').startswith('https://'),
    PERMANENT_SESSION_LIFETIME=datetime.timedelta(days=90),
)
# Up to four 25 MiB documents plus form overhead per request.
app.config['MAX_CONTENT_LENGTH'] = 105 * 1024 * 1024
DBIntegrityError = sqlite3.IntegrityError
DB_ENGINE = os.getenv('DB_ENGINE', 'sqlite').lower()
if DB_ENGINE not in ('sqlite', 'postgresql'):
    raise RuntimeError('DB_ENGINE doit être sqlite ou postgresql.')
if DB_ENGINE == 'postgresql':
    import psycopg
    DBIntegrityError = psycopg.IntegrityError
if DB_ENGINE == 'postgresql' and os.getenv('PGSCHEMA') not in ('edupilot_recette', 'edupilot'):
    raise RuntimeError('Schéma PostgreSQL EduPilot non autorisé.')
DB = os.getenv('DATABASE_PATH', '/tmp/edupilot.db')
UPLOAD_DIR = Path(os.getenv('UPLOAD_DIR', '/tmp/edupilot_uploads'))
UPLOAD_DIR.mkdir(parents=True,exist_ok=True)

SCHEMA = """
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS platform_branding(id INTEGER PRIMARY KEY CHECK(id=1),logo BLOB NOT NULL,logo_mime TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS schools(id INTEGER PRIMARY KEY, name TEXT NOT NULL, slug TEXT NOT NULL UNIQUE, plan TEXT NOT NULL DEFAULT 'standard', active INTEGER NOT NULL DEFAULT 1, subscription_end TEXT, logo BLOB, logo_mime TEXT, campus_enabled INTEGER NOT NULL DEFAULT 0, planning_mode TEXT NOT NULL DEFAULT 'dynamic');
CREATE TABLE IF NOT EXISTS campuses(id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id), name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, school_id INTEGER REFERENCES schools(id), name TEXT NOT NULL, email TEXT NOT NULL, password_hash TEXT NOT NULL, role TEXT NOT NULL, matricule TEXT, active INTEGER NOT NULL DEFAULT 1, first_name TEXT, last_name TEXT, phone TEXT, must_change_password INTEGER NOT NULL DEFAULT 0, first_login_at TEXT);
CREATE TABLE IF NOT EXISTS years(id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id), label TEXT NOT NULL, is_active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS classes(id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id), year_id INTEGER NOT NULL REFERENCES years(id), campus_id INTEGER REFERENCES campuses(id), name TEXT NOT NULL, cycle TEXT NOT NULL DEFAULT 'semestre', parents_enabled INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS enrollments(id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id), student_id INTEGER NOT NULL REFERENCES users(id), class_id INTEGER NOT NULL REFERENCES classes(id), year_id INTEGER NOT NULL REFERENCES years(id), status TEXT NOT NULL DEFAULT 'inscrit', UNIQUE(student_id,class_id,year_id));
CREATE TABLE IF NOT EXISTS parent_links(id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id), student_id INTEGER NOT NULL REFERENCES users(id), parent_id INTEGER NOT NULL REFERENCES users(id), relation TEXT DEFAULT 'parent', active INTEGER NOT NULL DEFAULT 1, UNIQUE(student_id,parent_id));
CREATE TABLE IF NOT EXISTS courses(id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id), class_id INTEGER NOT NULL REFERENCES classes(id), name TEXT NOT NULL, code TEXT NOT NULL, planned_minutes INTEGER NOT NULL DEFAULT 1200, teacher_id INTEGER REFERENCES users(id), coefficient REAL NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS teacher_history(id INTEGER PRIMARY KEY, course_id INTEGER NOT NULL REFERENCES courses(id), teacher_id INTEGER NOT NULL REFERENCES users(id), date_start TEXT NOT NULL, date_end TEXT);
CREATE TABLE IF NOT EXISTS lessons(id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id), course_id INTEGER NOT NULL REFERENCES courses(id), teacher_id INTEGER NOT NULL REFERENCES users(id), starts_at TEXT NOT NULL, ends_at TEXT NOT NULL, room TEXT, status TEXT NOT NULL DEFAULT 'programmee', actual_minutes INTEGER NOT NULL DEFAULT 0, comment TEXT, validated INTEGER NOT NULL DEFAULT 0, planning_shared INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS planning_exams(id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id), course_id INTEGER NOT NULL REFERENCES courses(id), teacher_id INTEGER NOT NULL REFERENCES users(id), title TEXT NOT NULL, starts_at TEXT NOT NULL, ends_at TEXT NOT NULL, room TEXT NOT NULL DEFAULT '', instructions TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS attendance(id INTEGER PRIMARY KEY, lesson_id INTEGER NOT NULL REFERENCES lessons(id), student_id INTEGER NOT NULL REFERENCES users(id), status TEXT NOT NULL, UNIQUE(lesson_id,student_id));
CREATE TABLE IF NOT EXISTS assessments(id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id), course_id INTEGER NOT NULL REFERENCES courses(id), title TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'Devoir', due_date TEXT, due_time TEXT, coefficient REAL NOT NULL DEFAULT 1, max_score REAL NOT NULL DEFAULT 20, description TEXT, published INTEGER NOT NULL DEFAULT 1, attachment_name TEXT, attachment_blob BLOB, attachment_mime TEXT);
CREATE TABLE IF NOT EXISTS grades(id INTEGER PRIMARY KEY, assessment_id INTEGER NOT NULL REFERENCES assessments(id), student_id INTEGER NOT NULL REFERENCES users(id), value REAL NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, comment TEXT DEFAULT '', UNIQUE(assessment_id,student_id));
CREATE TABLE IF NOT EXISTS grade_history(id INTEGER PRIMARY KEY, grade_id INTEGER NOT NULL REFERENCES grades(id), old_value REAL, new_value REAL NOT NULL, actor_id INTEGER REFERENCES users(id), changed_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS periods(id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id), class_id INTEGER NOT NULL REFERENCES classes(id), name TEXT NOT NULL, locked INTEGER NOT NULL DEFAULT 0, published INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS unlocks(id INTEGER PRIMARY KEY, period_id INTEGER NOT NULL REFERENCES periods(id), teacher_id INTEGER NOT NULL REFERENCES users(id), expires_at TEXT NOT NULL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS notifications(id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id), user_id INTEGER NOT NULL REFERENCES users(id), message TEXT NOT NULL, href TEXT DEFAULT '', read INTEGER NOT NULL DEFAULT 0, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS push_subscriptions(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, endpoint TEXT NOT NULL UNIQUE, subscription_json TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, school_id INTEGER, user_id INTEGER, action TEXT NOT NULL, details TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS submissions(id INTEGER PRIMARY KEY, assessment_id INTEGER NOT NULL REFERENCES assessments(id), student_id INTEGER NOT NULL REFERENCES users(id), filename TEXT NOT NULL, filepath TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE(assessment_id,student_id));
CREATE TABLE IF NOT EXISTS invites(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), token_hash TEXT NOT NULL, expires_at TEXT NOT NULL, used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS mfa_settings(user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, totp_secret TEXT, totp_pending_secret TEXT, totp_last_step INTEGER NOT NULL DEFAULT -1, totp_attempts INTEGER NOT NULL DEFAULT 0, totp_locked_until INTEGER NOT NULL DEFAULT 0, email_code_hash TEXT, email_expires INTEGER, email_attempts INTEGER NOT NULL DEFAULT 0, email_last_sent INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS mfa_recovery_codes(user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, code_hash TEXT NOT NULL, PRIMARY KEY(user_id,code_hash));
CREATE TABLE IF NOT EXISTS mfa_trusted_devices(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, token_hash TEXT NOT NULL UNIQUE, expires_at INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS email_delivery_log(id INTEGER PRIMARY KEY, school_id INTEGER REFERENCES schools(id), recipient_user_id INTEGER REFERENCES users(id), sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS password_reset_limits(key_hash TEXT PRIMARY KEY, attempted_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS login_rate_limits(key_hash TEXT PRIMARY KEY, attempts INTEGER NOT NULL DEFAULT 0, window_start BIGINT NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS assessment_files(id INTEGER PRIMARY KEY, assessment_id INTEGER NOT NULL REFERENCES assessments(id) ON DELETE CASCADE, filename TEXT NOT NULL, mime TEXT NOT NULL, content BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS bulletin_publications(id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id), class_id INTEGER NOT NULL REFERENCES classes(id), student_id INTEGER NOT NULL REFERENCES users(id), published_at TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE(class_id,student_id));
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS matricule_rules(school_id INTEGER NOT NULL REFERENCES schools(id),role TEXT NOT NULL,prefix TEXT NOT NULL, next_number INTEGER NOT NULL DEFAULT 1, padding INTEGER NOT NULL DEFAULT 4,PRIMARY KEY(school_id,role));
"""

def connection():
    if DB_ENGINE == 'postgresql':
        from postgres_rehearsal import pg_connection
        return pg_connection()
    c=sqlite3.connect(DB,timeout=30)
    c.row_factory=sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON')
    c.execute('PRAGMA busy_timeout=30000')
    return c

@contextmanager
def db():
    c=connection()
    try:
        yield c
        c.commit()
    except:
        c.rollback()
        raise
    finally:
        c.close()

def one(sql, args=()):
    with db() as c: return c.execute(sql,args).fetchone()

def allrows(sql,args=()):
    with db() as c: return c.execute(sql,args).fetchall()

def execute(sql,args=()):
    with db() as c:
        cur=c.execute(sql,args)
        return cur.lastrowid

if DB_ENGINE == 'sqlite':
    Path(DB).parent.mkdir(parents=True,exist_ok=True)
if DB_ENGINE == 'sqlite':
  with db() as c:
    c.executescript(SCHEMA)
    existing={r['name'] for r in c.execute('PRAGMA table_info(schools)').fetchall()}
    for name,definition in [('subscription_end','TEXT'),('logo','BLOB'),('logo_mime','TEXT'),('campus_enabled','INTEGER NOT NULL DEFAULT 0')]:
        if name not in existing: c.execute(f'ALTER TABLE schools ADD COLUMN {name} {definition}')
    columns={r['name'] for r in c.execute('PRAGMA table_info(users)').fetchall()}
    for name,definition in [('first_name','TEXT'),('last_name','TEXT'),('phone','TEXT'),('must_change_password','INTEGER NOT NULL DEFAULT 0'),('matricule','TEXT'),('first_login_at','TEXT'),('last_login_at','TEXT')]:
        if name not in columns:c.execute(f'ALTER TABLE users ADD COLUMN {name} {definition}')
    for table, additions in {'courses':[('coefficient','REAL NOT NULL DEFAULT 1')],
        'assessments':[('due_time','TEXT'),('attachment_name','TEXT'),('attachment_blob','BLOB'),('attachment_mime','TEXT')],
        'grades':[('comment', "TEXT DEFAULT ''")],
        'lessons':[('hidden_from_planning','INTEGER NOT NULL DEFAULT 0')],
        'classes':[('video_url','TEXT')]}.items():
        existing_columns={x['name'] for x in c.execute(f'PRAGMA table_info({table})')}
        for column,definition in additions:
            if column not in existing_columns:c.execute(f'ALTER TABLE {table} ADD COLUMN {column} {definition}')
    c.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_users_school_email ON users(school_id,email) WHERE school_id IS NOT NULL')
    c.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_users_platform_email ON users(email) WHERE school_id IS NULL')
    c.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_users_school_matricule ON users(school_id,matricule) WHERE matricule IS NOT NULL')
    c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES ('support_name','LMurbs')")
    c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES ('support_phone','+2250711124359')")
    c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES ('powered_by','Propulsé par LMurbs')")
# Global email deduplication across multiple school accounts sharing an address.
with db() as c:
    c.execute("""CREATE TABLE IF NOT EXISTS teacher_weekly_email_by_address (
        email TEXT NOT NULL, week_start TEXT NOT NULL, sent_at TEXT NOT NULL,
        PRIMARY KEY(email,week_start))""")

# Weekly teacher schedule digests: one email per teacher and academic week.
with db() as c:
    c.execute("""CREATE TABLE IF NOT EXISTS teacher_weekly_email (
        school_id INTEGER NOT NULL, teacher_id INTEGER NOT NULL,
        week_start TEXT NOT NULL, sent_at TEXT NOT NULL,
        PRIMARY KEY(school_id,teacher_id,week_start))""")
    # Preserve already-sent weeks when upgrading from per-school digests.
    c.execute("""INSERT INTO teacher_weekly_email_by_address(email,week_start,sent_at)
        SELECT LOWER(u.email), d.week_start, MIN(d.sent_at)
        FROM teacher_weekly_email d JOIN users u ON u.id=d.teacher_id AND u.school_id=d.school_id
        WHERE u.email IS NOT NULL AND u.email<>''
        GROUP BY LOWER(u.email),d.week_start
        ON CONFLICT(email,week_start) DO NOTHING""")

# Additive migration: preserve existing first-login history on both engines.
if DB_ENGINE == 'postgresql':
    with db() as c:
        c.execute('ALTER TABLE users ADD COLUMN IF NOT EXISTS last_login_at TEXT')
        c.execute('ALTER TABLE assessments ADD COLUMN IF NOT EXISTS due_time TEXT')
        c.execute('ALTER TABLE lessons ADD COLUMN IF NOT EXISTS hidden_from_planning INTEGER NOT NULL DEFAULT 0')
        c.execute('ALTER TABLE classes ADD COLUMN IF NOT EXISTS video_url TEXT')

# Filières: additive migration preserving every existing class and enrollment.
with db() as c:
    if DB_ENGINE == 'postgresql':
        c.execute("""CREATE TABLE IF NOT EXISTS filieres (
            id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            school_id INTEGER NOT NULL REFERENCES schools(id),
            name TEXT NOT NULL, UNIQUE(school_id,name))""")
        c.execute('ALTER TABLE classes ADD COLUMN IF NOT EXISTS filiere_id INTEGER REFERENCES filieres(id)')
    else:
        c.execute("""CREATE TABLE IF NOT EXISTS filieres (
            id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL REFERENCES schools(id),
            name TEXT NOT NULL, UNIQUE(school_id,name))""")
        existing={x['name'] for x in c.execute('PRAGMA table_info(classes)').fetchall()}
        if 'filiere_id' not in existing:
            c.execute('ALTER TABLE classes ADD COLUMN filiere_id INTEGER REFERENCES filieres(id)')
    schools_to_classify=c.execute('SELECT DISTINCT school_id FROM classes WHERE filiere_id IS NULL').fetchall()
    for school_row in schools_to_classify:
        sid=school_row['school_id']
        c.execute("INSERT INTO filieres(school_id,name) VALUES (?,?) ON CONFLICT(school_id,name) DO NOTHING",(sid,'À classer'))
        placeholder=c.execute('SELECT id FROM filieres WHERE school_id=? AND name=?',(sid,'À classer')).fetchone()
        c.execute('UPDATE classes SET filiere_id=? WHERE school_id=? AND filiere_id IS NULL',(placeholder['id'],sid))


# Class PDF bundle is regenerated as a single file and scoped to the active tenant.
with db() as c:
    pk='INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY' if DB_ENGINE=='postgresql' else 'INTEGER PRIMARY KEY'
    blob='BYTEA' if DB_ENGINE=='postgresql' else 'BLOB'
    c.execute(f"""CREATE TABLE IF NOT EXISTS class_memo_bundles (
      id {pk}, school_id INTEGER NOT NULL REFERENCES schools(id),
      class_id INTEGER NOT NULL REFERENCES classes(id),pdf_blob {blob} NOT NULL,
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(school_id,class_id))""")

# Isolated institution memo settings, rates, templates and immutable issued snapshots.
with db() as c:
    pk='INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY' if DB_ENGINE=='postgresql' else 'INTEGER PRIMARY KEY'
    blob='BYTEA' if DB_ENGINE=='postgresql' else 'BLOB'
    c.execute(f"""CREATE TABLE IF NOT EXISTS memo_settings (
       school_id INTEGER PRIMARY KEY REFERENCES schools(id), institution TEXT NOT NULL DEFAULT '',
       header TEXT NOT NULL DEFAULT '', address TEXT NOT NULL DEFAULT '', city TEXT NOT NULL DEFAULT '',
       recipient TEXT NOT NULL DEFAULT '', signer1 TEXT NOT NULL DEFAULT '', signer2 TEXT NOT NULL DEFAULT '',
       budget TEXT NOT NULL DEFAULT '', subject TEXT NOT NULL DEFAULT 'Paiement des honoraires',
       currency TEXT NOT NULL DEFAULT 'FCFA', tax_rate NUMERIC NOT NULL DEFAULT 0, default_rate NUMERIC NOT NULL DEFAULT 0)""")
    c.execute(f"""CREATE TABLE IF NOT EXISTS memo_rates (
       id {pk},school_id INTEGER NOT NULL REFERENCES schools(id),
       class_id INTEGER NOT NULL REFERENCES classes(id),
       course_id INTEGER REFERENCES courses(id),hourly_rate NUMERIC NOT NULL,
       UNIQUE(school_id,class_id,course_id))""")
    c.execute(f"""CREATE TABLE IF NOT EXISTS memo_templates (
       id {pk},school_id INTEGER NOT NULL REFERENCES schools(id),name TEXT NOT NULL,
       filename TEXT NOT NULL,content {blob} NOT NULL,active INTEGER NOT NULL DEFAULT 0)""")
    c.execute(f"""CREATE TABLE IF NOT EXISTS teacher_memos (
       id {pk},school_id INTEGER NOT NULL REFERENCES schools(id),
       class_id INTEGER NOT NULL REFERENCES classes(id),course_id INTEGER NOT NULL REFERENCES courses(id),
       teacher_id INTEGER NOT NULL REFERENCES users(id),created_by INTEGER NOT NULL REFERENCES users(id),
       created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,reference TEXT NOT NULL,
       hours NUMERIC NOT NULL,rate NUMERIC NOT NULL,tax_rate NUMERIC NOT NULL,
       context_json TEXT NOT NULL,docx_blob {blob} NOT NULL,pdf_blob {blob} NOT NULL)""")

MATRICULE_PROFILES = {'etudiant': 'ETU', 'enseignant': 'ENS', 'administratif': 'ADM', 'admin': 'DIR', 'parent': 'PAR'}

def ensure_matricule_rules(c, sid):
    for role, prefix in MATRICULE_PROFILES.items():
        c.execute('INSERT OR IGNORE INTO matricule_rules(school_id,role,prefix,next_number,padding) VALUES (?,?,?,1,4)', (sid,role,prefix))

def validate_matricule(value):
    value=(value or '').strip().upper()
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9_/-]{1,39}',value):
        raise ValueError('Le matricule doit contenir 2 à 40 caractères (lettres, chiffres, tiret, / ou _).')
    return value

def next_matricule(c, sid, role, advance=True):
    ensure_matricule_rules(c,sid)
    rule_sql='SELECT prefix,next_number,padding FROM matricule_rules WHERE school_id=? AND role=?'
    if DB_ENGINE == 'postgresql' and advance:
        rule_sql+=' FOR UPDATE'
    rule=c.execute(rule_sql,(sid,role)).fetchone()
    if not rule:raise ValueError('Profil non configuré')
    number=rule['next_number']
    while True:
        candidate=f"{rule['prefix']}{number:0{rule['padding']}d}"
        if not c.execute('SELECT 1 FROM users WHERE school_id=? AND matricule=?',(sid,candidate)).fetchone():
            break
        number+=1
    if advance:
        c.execute('UPDATE matricule_rules SET next_number=? WHERE school_id=? AND role=?',(number+1,sid,role))
    return candidate

def requested_matricule(c,sid,role,raw):
    raw=(raw or '').strip()
    if raw:
        candidate=validate_matricule(raw)
        if c.execute('SELECT 1 FROM users WHERE school_id=? AND matricule=?',(sid,candidate)).fetchone():
            raise ValueError('Ce matricule existe déjà dans cet établissement.')
        if candidate==next_matricule(c,sid,role,advance=False):
            next_matricule(c,sid,role,advance=True)
        return candidate
    return next_matricule(c,sid,role)

# Migration non destructive : attribuer les numéros manquants aux comptes existants.
if DB_ENGINE == 'sqlite':
 with db() as c:
    c.execute('BEGIN IMMEDIATE')
    for school in c.execute('SELECT id FROM schools').fetchall():
        sid=school['id']
        ensure_matricule_rules(c,sid)
        for user in c.execute("SELECT id,role FROM users WHERE school_id=? AND (matricule IS NULL OR matricule='') ORDER BY id",(sid,)).fetchall():
            if user['role'] in MATRICULE_PROFILES:
                c.execute('UPDATE users SET matricule=? WHERE id=?',(next_matricule(c,sid,user['role']),user['id']))

def setting(key,default=''):
    row=one('SELECT value FROM settings WHERE key=?',(key,))
    return row['value'] if row else default

# Settings for visibility: migrated establishments remain dynamic.
with db() as c:
    if DB_ENGINE=='postgresql':
        sch={r['column_name'] for r in c.execute("SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='schools'").fetchall()}
        les={r['column_name'] for r in c.execute("SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='lessons'").fetchall()}
    else:
        sch={r['name'] for r in c.execute('PRAGMA table_info(schools)').fetchall()}
        les={r['name'] for r in c.execute('PRAGMA table_info(lessons)').fetchall()}
    if 'planning_mode' not in sch:
        c.execute("ALTER TABLE schools ADD COLUMN planning_mode TEXT NOT NULL DEFAULT 'dynamic'")
    if 'planning_shared' not in les:
        c.execute('ALTER TABLE lessons ADD COLUMN planning_shared INTEGER NOT NULL DEFAULT 1')


def school_planning_mode(sid=None):
    sid=school_id() if sid is None else sid
    row=one('SELECT planning_mode FROM schools WHERE id=?',(sid,)) if sid else None
    return 'private' if row and row['planning_mode']=='private' else 'dynamic'


def planning_lesson_visible(lesson):
    return school_planning_mode(lesson['school_id'])=='dynamic' or bool(lesson['planning_shared'])


def subscription_blocked(user=None):
    user=user or current_user()
    if not user or user['role']=='superadmin' or not user['school_id']:return False
    school=one('SELECT active,subscription_end FROM schools WHERE id=?',(user['school_id'],))
    if not school:return True
    return not school['active'] or bool(school['subscription_end'] and school['subscription_end']<=datetime.date.today().isoformat())

def validate_office_archive(raw, kind):
    """Bound archive expansion before processing untrusted XLSX/DOCX content."""
    if kind not in ('xlsx','docx'):
        raise ValueError('Format Office invalide')
    expected={'xlsx':'xl/workbook.xml','docx':'word/document.xml'}[kind]
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            infos=archive.infolist()
            if not infos or len(infos)>1500:
                raise ValueError('Archive Office trop complexe')
            if not any(item.filename==expected for item in infos):
                raise ValueError('Structure Office invalide')
            if not any(item.filename=='[Content_Types].xml' for item in infos):
                raise ValueError('Manifest Office manquant')
            total=0
            for item in infos:
                if item.flag_bits & 1 or item.file_size>16*1024*1024:
                    raise ValueError('Entrée Office chiffrée ou trop volumineuse')
                if item.filename.startswith('/') or '..' in item.filename.split('/'):
                    raise ValueError('Chemin Office invalide')
                total+=item.file_size
                if total>32*1024*1024:
                    raise ValueError('Archive Office trop volumineuse après décompression')
            if archive.testzip() is not None:
                raise ValueError('Archive Office corrompue')
    except (zipfile.BadZipFile,zipfile.LargeZipFile,RuntimeError,OverflowError,EOFError) as exc:
        raise ValueError('Archive Office invalide') from exc


def csv_safe_cell(value):
    """Prevent CSV formula injection, including whitespace-prefixed payloads."""
    if not isinstance(value,str):
        return value
    leading_controls=''.join(chr(code) for code in (9,10,13,65279))
    normalized=value.lstrip(' '+leading_controls)
    if value.startswith(tuple(chr(code) for code in (9,10,13))) or normalized.startswith(('=','+','-','@')):
        return "'"+value
    return value


def read_logo(file):
    if not file or not file.filename:return None,None
    # Accepter les logos sources haute résolution (ex. PNG EduPilot de 2,1 Mo).
    raw=file.read(5*1024*1024+1)
    if not raw:return None,None
    if len(raw)>5*1024*1024:abort(400,'Logo supérieur à 5 Mo. Utilisez une image PNG, JPG ou WebP plus légère.')
    if raw.startswith(b'\x89PNG\r\n\x1a\n'):mime='image/png'
    elif raw[:3]==b'\xff\xd8\xff':mime='image/jpeg'
    elif raw[:4]==b'RIFF' and raw[8:12]==b'WEBP':mime='image/webp'
    else:abort(400,'Format de logo non reconnu.')
    return raw,mime

@app.get('/platform-logo')
def platform_logo():
    row=one('SELECT logo,logo_mime FROM platform_branding WHERE id=1')
    if not row or not row['logo']:abort(404)
    resp=Response(row['logo'],mimetype=row['logo_mime'])
    resp.headers['X-Content-Type-Options']='nosniff'
    resp.headers['Cache-Control']='public, max-age=60, must-revalidate'
    return resp

@app.get('/school-logo/<int:sid>')
def school_logo(sid):
    row=one('SELECT logo,logo_mime FROM schools WHERE id=?',(sid,))
    if not row or not row['logo']:abort(404)
    resp=Response(row['logo'],mimetype=row['logo_mime'])
    resp.headers['X-Content-Type-Options']='nosniff'
    resp.headers['Cache-Control']='public, max-age=300'
    return resp


@app.before_request
def safety():
    if request.method=='POST':
        token=request.form.get('csrf','') or request.headers.get('X-CSRF-Token','')
        if token!=session.get('csrf') or not token: abort(400,'Jeton CSRF invalide')
    if 'csrf' not in session: session['csrf']=secrets.token_urlsafe(24)
    if session.get('remember_until') and int(time.time())>=session['remember_until']:
        session.clear()
        return redirect(url_for('login'))
    u=current_user()
    if u and subscription_blocked(u) and request.endpoint not in ('restricted','logout','login','health','school_logo','static'):
        return redirect(url_for('restricted'))
    if u and u['must_change_password'] and request.endpoint not in ('change_password','logout','restricted','health','school_logo','static'):
        return redirect(url_for('change_password'))

@app.after_request
def security_response_headers(response):
    """Harden pages without blocking EduPilot's existing inline JavaScript or videoconferencing."""
    response.headers.setdefault('X-Content-Type-Options','nosniff')
    response.headers.setdefault('X-Frame-Options','SAMEORIGIN')
    response.headers.setdefault('Referrer-Policy','strict-origin-when-cross-origin')
    response.headers.setdefault('Permissions-Policy','geolocation=(), payment=()')
    # Compatible with existing inline scripts and the externally hosted font stylesheet.
    response.headers.setdefault('Content-Security-Policy',
        "base-uri 'self'; object-src 'none'; frame-ancestors 'self'; form-action 'self'")
    if request.endpoint not in ('static','service_worker','webmanifest','platform_logo','school_logo'):
        response.headers.setdefault('Cache-Control','private, no-store')
    return response


@app.context_processor
def globals_template():
    user=current_user()
    menu_filieres=[]
    menu_filiere_classes={}
    year_context=selected_academic_year() if user and user['role']!='superadmin' else None
    year_choices=allrows("""SELECT id,label,status FROM years
                          WHERE school_id=? AND (?=0 OR status<>'draft') ORDER BY label DESC""",
                         (user['school_id'],int(user['role'] in ('parent','etudiant')))) if year_context else []
    if user and user['role'] in ('admin','administratif') and user['school_id']:
        menu_filieres=allrows("""SELECT f.id,f.name FROM filieres f
            WHERE f.school_id=? ORDER BY LOWER(f.name),f.id""",(user['school_id'],))
        for clazz in allrows("""SELECT cl.id,cl.name,cl.filiere_id FROM classes cl
                WHERE cl.school_id=? AND cl.filiere_id IS NOT NULL AND cl.year_id=?
                ORDER BY LOWER(cl.name),cl.id""",(user['school_id'],year_context['id'] if year_context else -1)):
            menu_filiere_classes.setdefault(clazz['filiere_id'],[]).append(clazz)
    return dict(menu_filieres=menu_filieres,menu_filiere_classes=menu_filiere_classes,year_context=year_context,year_choices=year_choices,me=user,csrf=session.get('csrf',''),appname='EduPilot',support_name=setting('support_name','LMurbs'),support_phone=setting('support_phone','+2250711124359'),powered_by=setting('powered_by','Propulsé par LMurbs'),school_brand=one('SELECT id,name,logo_mime,campus_enabled FROM schools WHERE id=?',(school_id(),)) if school_id() else None, platform_logo_enabled=bool(one('SELECT id FROM platform_branding WHERE id=1')))

def session_auth_stamp(user):
    # Credential-bound Flask session: password rotation invalidates every old cookie.
    # Bind identity, tenant and privilege as well as credentials. Promoting,
    # demoting or transferring an account invalidates its previous session.
    identity=':'.join(str(user[key]) for key in ('id','school_id','role','email','password_hash'))
    return hmac.new(app.secret_key.encode('utf-8'),
                    identity.encode('utf-8'),hashlib.sha256).hexdigest()

def current_user():
    uid=session.get('uid')
    if not uid:return None
    user=one('SELECT * FROM users WHERE id=? AND active=1',(uid,))
    stamp=session.get('auth_stamp','')
    if not user or not isinstance(stamp,str) or not hmac.compare_digest(stamp,session_auth_stamp(user)):
        session.clear()
        return None
    return user

def login_required(fn):
    @functools.wraps(fn)
    def wrap(*args,**kwargs):
        if not current_user(): return redirect(url_for('login'))
        return fn(*args,**kwargs)
    return wrap

def roles(*allowed):
    def decorator(fn):
        @functools.wraps(fn)
        @login_required
        def wrap(*args,**kwargs):
            if current_user()['role'] not in allowed: abort(403)
            return fn(*args,**kwargs)
        return wrap
    return decorator

def school_id():
    u=current_user()
    return u['school_id'] if u else None

def scoped(sql,args=()):
    return allrows(sql,(school_id(),)+tuple(args))

def has_school(table,obj_id):
    return one(f'SELECT id FROM {table} WHERE school_id=? AND id=?',(school_id(),obj_id))

def audit(action,details=''):
    u=current_user()
    execute('INSERT INTO audit(school_id,user_id,action,details) VALUES (?,?,?,?)',(u['school_id'],u['id'],action,details))

def send_brevo_email(address,subject,message,school_id=None,recipient_user_id=None,html_content=None):
    """Email transactionnel Brevo. Ne journalise ni identifiants ni liens secrets."""
    api_key=os.getenv('BREVO_API_KEY','').strip()
    sender=os.getenv('BREVO_SENDER_EMAIL','').strip()
    if not api_key or not sender:
        app.logger.warning('Brevo non configuré : e-mail non envoyé')
        return False
    try:
        response=requests.post('https://api.brevo.com/v3/smtp/email',
            json=dict({'sender':{'email':sender,'name':os.getenv('BREVO_SENDER_NAME','EduPilot')},
                  'to':[{'email':address}],'subject':subject,'textContent':message},
                  **({'htmlContent':html_content} if html_content else {})),
            headers={'api-key':api_key,'Content-Type':'application/json'},timeout=8)
        response.raise_for_status()
        # Brevo HTTP 201 acknowledges acceptance, NOT delivery to the inbox.
        if response.status_code != 201:
            app.logger.warning('Brevo : réponse inattendue HTTP %s (message non confirmé)',response.status_code)
            return False
        try:
            execute('INSERT INTO email_delivery_log(school_id,recipient_user_id) VALUES (?,?)',(school_id,recipient_user_id))
        except Exception:
            app.logger.exception('Brevo a accepté le message mais la journalisation locale a échoué')
        return True
    except requests.RequestException as exc:
        status=getattr(getattr(exc,'response',None),'status_code',None)
        app.logger.warning('Échec e-mail Brevo : %s, HTTP %s',type(exc).__name__,status if status is not None else 'aucune réponse')
        return False

def send_account_link(uid,purpose='activation'):
    """Émet un lien à usage unique, valable 48 h pour activation, 30 min pour réinitialisation."""
    user=one('SELECT u.id,u.name,u.email,u.active,u.role,u.school_id,s.name school_name FROM users u LEFT JOIN schools s ON s.id=u.school_id WHERE u.id=?',(uid,))
    if not user or not user['active'] or is_pending_teacher_email(user['email']):return False
    token=secrets.token_urlsafe(32)
    token_hash=hashlib.sha256(token.encode()).hexdigest()
    expiration=datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(minutes=30 if purpose=='reset' else 48*60)
    # Keep older unused links valid if this delivery attempt fails.
    with db() as c:
        c.execute('INSERT INTO invites(user_id,token_hash,expires_at) VALUES (?,?,?)',(uid,token_hash,expiration.isoformat()))
    base=os.getenv('PUBLIC_BASE_URL','https://edupilot.ci').rstrip('/')
    url=base+url_for('activate',token=token)
    if purpose=='reset':
        subject='EduPilot — Réinitialisation de votre mot de passe'
        content=f"Bonjour {user['name']},\n\nPour définir un nouveau mot de passe EduPilot, ouvrez ce lien personnel :\n{url}\n\nCe lien expire dans 30 minutes et ne peut servir qu'une fois. Si vous n'avez rien demandé, ignorez ce message.\n\nEduPilot"
    else:
        subject='Bienvenue sur EduPilot — Activez votre compte'
        content=f"Bonjour {user['name']},\n\nVotre compte EduPilot ({user['role']}) pour {user['school_name'] or 'la plateforme'} a été créé.\n\nPour choisir votre mot de passe et activer votre accès :\n{url}\n\nCe lien personnel expire dans 48 heures. Ne le transférez à personne.\n\nPour utiliser EduPilot sur votre téléphone ou tablette, consultez le guide d'installation :\n{base}/installer\n\nAprès installation, connectez-vous avec votre compte EduPilot.\n\nEduPilot"
    sent=send_brevo_email(user['email'],subject,content,user['school_id'],uid)
    if sent:
        # Only after Brevo accepts the new message do we revoke older unused links.
        execute('DELETE FROM invites WHERE user_id=? AND token_hash<>? AND used=0',(uid,token_hash))
    else:
        execute('DELETE FROM invites WHERE user_id=? AND token_hash=?',(uid,token_hash))
    # Ne pas enregistrer les URL contenant un jeton dans les notifications internes.
    return sent

# Durable external-delivery queue. In-app alerts and lesson changes are committed
# immediately; email and push are delivered by notification_delivery_worker.py.
with db() as c:
    queue_pk='INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY' if DB_ENGINE=='postgresql' else 'INTEGER PRIMARY KEY'
    c.execute(f"""CREATE TABLE IF NOT EXISTS notification_delivery_queue (
        id {queue_pk}, school_id INTEGER NOT NULL REFERENCES schools(id),
        user_id INTEGER NOT NULL REFERENCES users(id),
        channel TEXT NOT NULL, address TEXT, subject TEXT,
        message TEXT NOT NULL, href TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0, claimed_at INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    if DB_ENGINE=='postgresql':
        fields={row['column_name'] for row in c.execute("""SELECT column_name FROM information_schema.columns
            WHERE table_schema=current_schema() AND table_name='notification_delivery_queue'""").fetchall()}
    else:
        fields={row['name'] for row in c.execute('PRAGMA table_info(notification_delivery_queue)').fetchall()}
    if 'html_content' not in fields:
        c.execute('ALTER TABLE notification_delivery_queue ADD COLUMN html_content TEXT')


def enqueue_external_notification(sid,recipients,message,href,skip_email_ids=(),email_roles=None):
    """Snapshot the authorised recipient list; no network I/O in the HTTP request."""
    if not recipients:return
    placeholders=','.join('?' for _ in recipients)
    users=allrows(f"""SELECT id,email,role FROM users
                   WHERE school_id=? AND active=1 AND id IN ({placeholders})""",
                  (sid,*recipients))
    rows=[]
    sent_addresses=set()
    for user in users:
        uid=user['id']
        rows.append((sid,uid,'push',None,None,message,href))
        if uid in skip_email_ids:continue
        if email_roles is not None and user['role'] not in email_roles:continue
        address=(user['email'] or '').strip().lower()
        if not address or address in sent_addresses:continue
        sent_addresses.add(address)
        rows.append((sid,uid,'email',address,'EduPilot — Nouvelle notification',message,href))
    if rows:
        with db() as c:
            for record in rows:
                c.execute("""INSERT INTO notification_delivery_queue
                    (school_id,user_id,channel,address,subject,message,href)
                    VALUES (?,?,?,?,?,?,?)""",record)


def notify(ids,message,href='',skip_email_ids=(),email_roles=None,defer_external=False):
    # Planning email is exclusively a manual send/share operation.
    if href=='/planning':
        email_roles=()
    # Persist first: an external push or email error cannot erase an internal alert.
    sid=school_id()
    candidate=set(ids)
    recipients=[r['id'] for r in allrows('SELECT id FROM users WHERE school_id=? AND active=1',(sid,)) if r['id'] in candidate]
    if recipients:
        with db() as c:
            for uid in recipients:
                c.execute('INSERT INTO notifications(school_id,user_id,message,href) VALUES (?,?,?,?)',
                          (sid,uid,message,href))
    if defer_external:
        enqueue_external_notification(sid,recipients,message,href,skip_email_ids,email_roles)
        return
    push_ready=all(os.getenv(k) for k in ('VAPID_PRIVATE_KEY','VAPID_PUBLIC_KEY','VAPID_SUBJECT'))
    if recipients and not push_ready:
        app.logger.warning('Push non configuré pour %d destinataire(s) : vérifiez les variables VAPID',len(recipients))
    if recipients and push_ready:
        try:
            from pywebpush import webpush, WebPushException
            subscriptions=allrows('SELECT id,user_id,subscription_json FROM push_subscriptions WHERE user_id IN ('+','.join('?' for _ in recipients)+')',tuple(recipients))
            if not subscriptions:
                app.logger.warning('Aucun abonnement push enregistré pour les %d destinataire(s)',len(recipients))
            for subscription in subscriptions:
                try:
                    webpush(subscription_info=json.loads(subscription['subscription_json']),
                        data=json.dumps({'title':'EduPilot','body':message[:350],'url':href if href.startswith('/') and not href.startswith('//') else '/'}),
                        vapid_private_key=os.getenv('VAPID_PRIVATE_KEY'),
                        vapid_claims={'sub':os.getenv('VAPID_SUBJECT')},timeout=3)
                except WebPushException as exc:
                    if getattr(getattr(exc,'response',None),'status_code',None) in (404,410):
                        execute('DELETE FROM push_subscriptions WHERE id=?',(subscription['id'],))
                    else:app.logger.warning('Échec push: %s',type(exc).__name__)
                except Exception as exc:app.logger.warning('Échec push: %s',type(exc).__name__)
        except ImportError:app.logger.warning('Module pywebpush indisponible')
    sent_addresses=set()
    for uid in recipients:
        if uid in skip_email_ids:continue
        user=one('SELECT email,role FROM users WHERE id=? AND school_id=?',(uid,sid))
        if email_roles is not None and (not user or user['role'] not in email_roles):continue
        address=(user['email'] or '').strip().lower() if user else ''
        if not address or address in sent_addresses:continue
        sent_addresses.add(address)
        send_brevo_email(address,'EduPilot — Nouvelle notification',message,sid,uid)


def classmates(course_id):
    return [r['student_id'] for r in scoped('SELECT e.student_id FROM enrollments e JOIN courses c ON c.class_id=e.class_id WHERE e.school_id=? AND c.id=?',(course_id,))]

def event_recipients(course_ids=(),teacher_ids=(),include_management=True,include_parents=True):
    """Recipients scoped to the current establishment and relevant classes."""
    sid=school_id()
    recipients=set()
    courses=[int(cid) for cid in course_ids if cid]
    teachers=[int(uid) for uid in teacher_ids if uid]
    if courses:
        clause=','.join('?' for _ in courses)
        students=allrows(f"""SELECT DISTINCT e.student_id FROM enrollments e
            JOIN courses c ON c.class_id=e.class_id AND c.school_id=e.school_id
            JOIN users u ON u.id=e.student_id AND u.school_id=e.school_id
            JOIN classes cl ON cl.id=c.class_id AND cl.school_id=c.school_id
            WHERE e.school_id=? AND e.year_id=cl.year_id
            AND c.id IN ({clause}) AND u.role='etudiant' AND u.active=1""",(sid,*courses))
        recipients.update(r['student_id'] for r in students)
        if include_parents:
            parents=allrows(f"""SELECT DISTINCT p.parent_id FROM parent_links p
                JOIN enrollments e ON e.student_id=p.student_id AND e.school_id=p.school_id
                JOIN courses c ON c.class_id=e.class_id AND c.school_id=e.school_id
                JOIN classes cl ON cl.id=c.class_id
                JOIN users u ON u.id=p.parent_id
                WHERE p.school_id=? AND c.id IN ({clause})
                AND p.active=1 AND cl.parents_enabled=1 AND u.active=1""",(sid,*courses))
            recipients.update(r['parent_id'] for r in parents)
    if teachers:
        clause=','.join('?' for _ in teachers)
        selected=allrows(f"""SELECT id FROM users WHERE school_id=? AND active=1
            AND role IN ('enseignant','admin') AND id IN ({clause})""",(sid,*teachers))
        recipients.update(r['id'] for r in selected)
    if include_management:
        managers=allrows("""SELECT id FROM users WHERE school_id=? AND active=1
                            AND role IN ('admin','administratif')""",(sid,))
        recipients.update(r['id'] for r in managers)
    return sorted(recipients)

def teacher_week_bounds(day):
    monday=day-datetime.timedelta(days=day.weekday())
    return monday,monday+datetime.timedelta(days=7)


def send_all_teacher_weekly_schedules():
    """Deprecated: automatic planning emails are disabled by subscription policy."""
    return 0


def send_all_student_weekly_schedules():
    """Deprecated: planning emails are now dispatched only via /planning/share."""
    return 0


def notify_event(course_ids,message,href,teacher_ids=(),include_parents=True,include_management=True,skip_teacher_email=False,email_roles=None,defer_external=False):
    recipients=event_recipients(course_ids,teacher_ids,include_management=include_management,include_parents=include_parents)
    # No duplicate notification to the user who performed the operation.
    actor=current_user()
    if actor:
        recipients=[uid for uid in recipients if uid!=actor['id']]
    if recipients:
        notify(recipients,message,href,skip_email_ids=teacher_ids if skip_teacher_email else (),email_roles=email_roles,defer_external=defer_external)


@app.template_filter('statut_seance')
def statut_seance(value):
    return {'programmee':'Programmée','realisee':'Réalisée','partielle':'Partiellement réalisée',
            'non_effectuee':'Non effectuée','annulee':'Annulée','reportee':'Reportée'}.get(value,value.replace('_',' ').capitalize() if value else '—')

def slugify(s):
    s=unicodedata.normalize('NFKD',s).encode('ascii','ignore').decode().lower()
    return re.sub(r'^_+|_+$','',re.sub(r'[^a-z0-9]+','_',s))

@app.get('/health')
def health():return {'status':'ok','application':'EduPilot'}

@app.get('/<slug>')
@app.get('/<slug>/login')
def tenant_login(slug):
    school=one('SELECT id,name,slug,logo_mime FROM schools WHERE slug=?',(slug,))
    if not school:abort(404)
    return render_template('login.html',login_school=school,login_action=url_for('tenant_signin',slug=slug))

@app.post('/<slug>/login')
def tenant_signin(slug):
    school=one('SELECT id,name,slug,logo_mime FROM schools WHERE slug=?',(slug,))
    if not school:abort(404)
    return handle_login(school)

def complete_login(u, trusted_cookie=None, remember=False):
    # A successful authentication, not opening an invitation link, validates it.
    execute("UPDATE users SET first_login_at=COALESCE(first_login_at,CAST(CURRENT_TIMESTAMP AS TEXT)), last_login_at=CAST(CURRENT_TIMESTAMP AS TEXT) WHERE id=?",(u['id'],))
    session.clear()
    session['uid']=u['id']
    session['auth_stamp']=session_auth_stamp(u)
    # A normal browser-session cookie can disappear when the mobile PWA closes.
    if remember and u['role']!='superadmin':
        session.permanent=True
        session['remember_until']=int(time.time())+(30 if u['role'] in ('admin','administratif') else 90)*86400
    session['csrf']=secrets.token_urlsafe(24)
    if u['must_change_password']:
        return redirect(url_for('change_password'))
    response=make_response(redirect(url_for('dashboard')))
    if trusted_cookie:
        response.set_cookie('edupilot_trusted',trusted_cookie,max_age=(30 if u['role'] in ('admin','administratif') else 90)*86400,secure=True,httponly=True,samesite='Lax',path='/')
    return response


def mfa_role(u):
    if u['role']=='superadmin':return 'totp'
    if u['role'] in ('admin','administratif'):return 'email'
    # Élèves/étudiants, enseignants et parents : mot de passe uniquement.
    return None


def generate_recovery_codes(uid):
    codes=['-'.join((secrets.token_hex(4),secrets.token_hex(4))) for _ in range(8)]
    with db() as c:
        c.execute('DELETE FROM mfa_recovery_codes WHERE user_id=?',(uid,))
        for code in codes:
            c.execute('INSERT INTO mfa_recovery_codes(user_id,code_hash) VALUES (?,?)',
                      (uid,hashlib.sha256(code.encode()).hexdigest()))
    return codes


def use_recovery_code(uid,code):
    code=code.strip().lower()
    if not re.fullmatch(r'[0-9a-f]{8}-[0-9a-f]{8}',code):return False
    with db() as c:
        removed=c.execute('DELETE FROM mfa_recovery_codes WHERE user_id=? AND code_hash=?',
                          (uid,hashlib.sha256(code.encode()).hexdigest()))
        return removed.rowcount==1


def totp_qr_data(uri):
    import qrcode
    from io import BytesIO
    image=qrcode.make(uri,box_size=6,border=3)
    output=BytesIO()
    image.save(output,format='PNG')
    return 'data:image/png;base64,'+base64.b64encode(output.getvalue()).decode()


def mfa_valid_totp(secret,code,previous=-1):
    try:
        key=base64.b32decode(secret+'='*((-len(secret))%8))
        if not (len(code)==6 and code.isascii() and code.isdigit()):return None
        current=int(time.time())//30
        for step in (current-1,current,current+1):
            if step<=previous:continue
            digest=hmac.new(key,struct.pack('>Q',step),hashlib.sha1).digest()
            p=digest[-1]&15
            value=(struct.unpack('>I',digest[p:p+4])[0]&0x7fffffff)%1000000
            if hmac.compare_digest(f'{value:06d}',code):return step
    except (ValueError,TypeError):pass
    return None


def mfa_trusted_user(u):
    token=request.cookies.get('edupilot_trusted','')
    if not token or len(token)>180:return False
    digest=hashlib.sha256(token.encode()).hexdigest()
    return bool(one('SELECT id FROM mfa_trusted_devices WHERE user_id=? AND token_hash=? AND expires_at>?',(u['id'],digest,int(time.time()))))


def start_second_factor(u):
    mode=mfa_role(u)
    remember=bool(session.get('login_remember_requested')) and u['role']!='superadmin'
    if not mode or (mode=='email' and mfa_trusted_user(u)):
        return complete_login(u,remember=remember)
    session.clear()
    session['mfa_remember_requested']=remember
    session['csrf']=secrets.token_urlsafe(24)
    session['mfa_pending_uid']=u['id']
    session['mfa_pending_at']=int(time.time())
    if mode=='email':
        send_mfa_email(u)
    return redirect(url_for('mfa_verify'))


def send_mfa_email(u):
    now=int(time.time())
    with db() as c:
        c.execute('INSERT OR IGNORE INTO mfa_settings(user_id) VALUES (?)',(u['id'],))
        row=c.execute('SELECT email_last_sent FROM mfa_settings WHERE user_id=?',(u['id'],)).fetchone()
        if now-row['email_last_sent']<60:return False
        code=f'{secrets.randbelow(1000000):06d}'
        digest=hmac.new(app.secret_key.encode(),f"{u['id']}:{code}".encode(),hashlib.sha256).hexdigest()
        c.execute('UPDATE mfa_settings SET email_code_hash=?,email_expires=?,email_attempts=0,email_last_sent=? WHERE user_id=?',(digest,now+600,now,u['id']))
    return send_brevo_email(u['email'],'EduPilot — Code de connexion',f'Bonjour,\n\nVotre code de vérification EduPilot est : {code}\n\nCe code est valable pendant 10 minutes.\n\nSi vous n’êtes pas à l’origine de cette demande, ignorez cet e-mail.\n\nL’équipe EduPilot',u['school_id'],u['id'])


@app.route('/mfa',methods=['GET','POST'])
def mfa_verify():
    uid=session.get('mfa_pending_uid')
    stamp=session.get('mfa_pending_at',0)
    u=one('SELECT * FROM users WHERE id=? AND active=1',(uid,)) if uid and int(time.time())-stamp<600 else None
    if not u:return redirect(url_for('login'))
    mode=mfa_role(u)
    if mode not in ('totp','email'):abort(403)
    config=one('SELECT * FROM mfa_settings WHERE user_id=?',(u['id'],))
    if mode=='totp' and (not config or not config['totp_secret']):
        if not config or not config['totp_pending_secret']:
            candidate=base64.b32encode(secrets.token_bytes(20)).decode().rstrip('=')
            with db() as c:
                c.execute('INSERT OR IGNORE INTO mfa_settings(user_id) VALUES (?)',(u['id'],))
                c.execute('UPDATE mfa_settings SET totp_pending_secret=? WHERE user_id=? AND totp_secret IS NULL',(candidate,u['id']))
            config=one('SELECT * FROM mfa_settings WHERE user_id=?',(u['id'],))
        secret=config['totp_pending_secret']
        uri='otpauth://totp/'+quote('EduPilot:'+u['email'])+'?secret='+secret+'&issuer=EduPilot&digits=6&period=30'
    else:
        secret=None
        uri=None
    if request.method=='POST':
        if mode=='totp':
            if config and config['totp_locked_until']>int(time.time()):
                flash('Trop de tentatives. Réessayez plus tard.','error')
                return redirect(url_for('mfa_verify'))
            with db() as c:
                c.execute('UPDATE mfa_settings SET totp_attempts=totp_attempts+1 WHERE user_id=?',(u['id'],))
                c.execute('UPDATE mfa_settings SET totp_locked_until=?,totp_attempts=0 WHERE user_id=? AND totp_attempts>=5',(int(time.time())+300,u['id']))
        if mode=='totp' and request.form.get('action')=='email_send' and config and config['totp_secret']:
            if send_mfa_email(u):
                session['mfa_email_fallback']=True
                flash('Un code de secours a été envoyé à votre adresse e-mail.','success')
            else:
                flash('Envoi indisponible ou délai entre deux demandes non écoulé.','error')
            return redirect(url_for('mfa_verify'))
        if mode=='email' and request.form.get('action')=='resend':
            send_mfa_email(u)
            flash('Si l’envoi est disponible, un nouveau code a été envoyé.','success')
            return redirect(url_for('mfa_verify'))
        code=request.form.get('code','').strip()
        if mode=='totp' and config and config['totp_secret'] and session.get('mfa_email_fallback'):
            if config['email_expires'] and config['email_expires']>=int(time.time()) and config['email_attempts']<5 and len(code)==6:
                digest=hmac.new(app.secret_key.encode(),f"{u['id']}:{code}".encode(),hashlib.sha256).hexdigest()
                with db() as c:
                    c.execute('UPDATE mfa_settings SET email_attempts=email_attempts+1 WHERE user_id=?',(u['id'],))
                    updated=c.execute('UPDATE mfa_settings SET email_code_hash=NULL,email_expires=NULL WHERE user_id=? AND email_code_hash=? AND email_expires>=? AND email_attempts<=5',(u['id'],digest,int(time.time())))
                if updated.rowcount==1:
                    execute('INSERT INTO audit(school_id,user_id,action,details) VALUES (?,?,?,?)',(u['school_id'],u['id'],'mfa.superadmin.email_fallback','Second facteur vérifié par e-mail'))
                    return complete_login(u)
        if mode=='totp' and config and config['totp_secret'] and use_recovery_code(u['id'],code):
            return complete_login(u)
        if mode=='totp':
            step=mfa_valid_totp(secret or config['totp_secret'],code,config['totp_last_step'] if config else -1)
            if step is not None:
                with db() as c:
                    c.execute('INSERT OR IGNORE INTO mfa_settings(user_id) VALUES (?)',(u['id'],))
                    if secret:
                        c.execute('UPDATE mfa_settings SET totp_secret=?,totp_pending_secret=NULL,totp_last_step=?,totp_attempts=0,totp_locked_until=0 WHERE user_id=?',(secret,step,u['id']))
                    else:
                        changed=c.execute('UPDATE mfa_settings SET totp_last_step=?,totp_attempts=0,totp_locked_until=0 WHERE user_id=? AND totp_last_step<?',(step,u['id'],step))
                        if changed.rowcount!=1:abort(403)
                if secret:
                    codes=generate_recovery_codes(u['id'])
                    session.clear()
                    session['uid']=u['id']
                    session['auth_stamp']=session_auth_stamp(u)
                    session['csrf']=secrets.token_urlsafe(24)
                    execute("UPDATE users SET first_login_at=COALESCE(first_login_at,CAST(CURRENT_TIMESTAMP AS TEXT)), last_login_at=CAST(CURRENT_TIMESTAMP AS TEXT) WHERE id=?",(u['id'],))
                    return render_template('mfa_recovery_codes.html',codes=codes)
                return complete_login(u)
        elif config and config['email_expires'] and config['email_expires']>=int(time.time()) and config['email_attempts']<5 and len(code)==6:
            digest=hmac.new(app.secret_key.encode(),f"{u['id']}:{code}".encode(),hashlib.sha256).hexdigest()
            with db() as c:
                c.execute('UPDATE mfa_settings SET email_attempts=email_attempts+1 WHERE user_id=?',(u['id'],))
                claim=c.execute("""UPDATE mfa_settings
                    SET email_code_hash=NULL,email_expires=NULL
                    WHERE user_id=? AND email_code_hash=?
                      AND email_expires>=? AND email_attempts<=5""",
                    (u['id'],digest,int(time.time())))
                if claim.rowcount==1:
                    cookie=None
                    if request.form.get('trust_device')=='1':
                        cookie=secrets.token_urlsafe(32)
                        days=30 if u['role'] in ('admin','administratif') else 90
                        c.execute('DELETE FROM mfa_trusted_devices WHERE user_id=? AND expires_at<?',(u['id'],int(time.time())))
                        c.execute('INSERT INTO mfa_trusted_devices(user_id,token_hash,expires_at) VALUES (?,?,?)',(u['id'],hashlib.sha256(cookie.encode()).hexdigest(),int(time.time())+days*86400))
                    verified_cookie=cookie
        if mode=='email' and 'verified_cookie' in locals():
            return complete_login(u,verified_cookie,remember=bool(session.get('mfa_remember_requested')))
        flash('Code incorrect ou expiré.','error')
    return render_template('mfa.html',mode=mode,setup_secret=secret,setup_uri=uri,setup_qr=totp_qr_data(uri) if uri else None,email_fallback=bool(session.get('mfa_email_fallback')) if mode=='totp' else False,trust_days=30 if u['role'] in ('admin','administratif') else 90)


# Rate limiting is shared by all Gunicorn workers through the application database.
# Keys are HMAC digests: no raw IP address or e-mail is stored.
LOGIN_LIMIT_WINDOW=15*60
LOGIN_LIMIT_ACCOUNT=8
LOGIN_LIMIT_IP=60

with db() as c:
    c.execute("""CREATE TABLE IF NOT EXISTS login_rate_limits(
        key_hash TEXT PRIMARY KEY,
        attempts INTEGER NOT NULL DEFAULT 0,
        window_start BIGINT NOT NULL DEFAULT 0
    )""")

def login_limit_keys(email,school=None):
    tenant=str(school['id']) if school else 'global'
    ip=(request.remote_addr or 'unknown').strip()[:128]
    secret=app.secret_key.encode('utf-8')
    def digest(value):
        return hmac.new(secret,value.encode('utf-8'),hashlib.sha256).hexdigest()
    return (digest('login:account:'+tenant+':'+email),digest('login:ip:'+ip))

def login_is_limited(keys):
    now=int(time.time())
    rows=allrows('SELECT key_hash,attempts,window_start FROM login_rate_limits WHERE key_hash IN (?,?)',keys)
    limits={keys[0]:LOGIN_LIMIT_ACCOUNT,keys[1]:LOGIN_LIMIT_IP}
    return any(now-int(row['window_start'])<LOGIN_LIMIT_WINDOW
               and int(row['attempts'])>=limits[row['key_hash']] for row in rows)

def record_login_failure(keys):
    now=int(time.time())
    with db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        # Periodically expire hashed counters so arbitrary identities cannot grow the table forever.
        if secrets.randbelow(64)==0:
            conn.execute('DELETE FROM login_rate_limits WHERE window_start<=?',(now-LOGIN_LIMIT_WINDOW,))
        for key in keys:
            conn.execute("""INSERT INTO login_rate_limits(key_hash,attempts,window_start)
                VALUES (?,1,?)
                ON CONFLICT(key_hash) DO UPDATE SET
                  attempts=CASE WHEN login_rate_limits.window_start<=?
                    THEN 1 ELSE login_rate_limits.attempts+1 END,
                  window_start=CASE WHEN login_rate_limits.window_start<=?
                    THEN excluded.window_start ELSE login_rate_limits.window_start END""",
                (key,now,now-LOGIN_LIMIT_WINDOW,now-LOGIN_LIMIT_WINDOW))

def handle_login(school=None):
    email=request.form.get('email','').strip().lower()[:254]
    password=request.form.get('password','')
    keys=login_limit_keys(email,school)
    if login_is_limited(keys):
        response=make_response('Trop de tentatives de connexion. Réessayez dans 15 minutes.',429)
        response.headers['Retry-After']=str(LOGIN_LIMIT_WINDOW)
        return response
    if len(password)>1024:
        record_login_failure(keys)
        abort(400,'Identifiants invalides')
    if school:
        candidates=allrows('SELECT * FROM users WHERE email=? AND school_id=? AND active=1',(email,school['id']))
    else:
        candidates=allrows('SELECT * FROM users WHERE email=? AND active=1',(email,))
    valid=[u for u in candidates if check_password_hash(u['password_hash'],password)]
    if school:
        valid=[u for u in valid if u['role']!='superadmin']
    if valid:
        session['login_remember_requested']=request.form.get('remember_me')=='1'
    if len(valid)==1:
        return start_second_factor(valid[0])
    if not school and len(valid)>1:
        ids=[u['id'] for u in valid if u['school_id'] is not None]
        schools=allrows('SELECT s.id,s.name,s.slug FROM schools s JOIN users u ON u.school_id=s.id WHERE u.id IN ('+','.join('?' for _ in ids)+') AND s.active=1 ORDER BY s.name',tuple(ids)) if ids else []
        if len(schools)>1:
            # Only offer schools for which the supplied password was verified.
            session['pending_school_choice']={'ids':ids,'at':int(time.time())}
            return render_template('login.html',login_school=None,login_action=url_for('login'),school_choices=schools)
    record_login_failure(keys)
    flash('Identifiants incorrects.','error')
    if school:return redirect(url_for('tenant_login',slug=school['slug']))
    return redirect(url_for('login'))


@app.post('/login/choose-school')
def choose_login_school():
    pending=session.pop('pending_school_choice',None)
    try:
        school_id=int(request.form.get('school_id',''))
    except (ValueError,TypeError):
        abort(400)
    if not pending or int(time.time())-pending.get('at',0)>120:
        flash('Sélection expirée. Veuillez vous reconnecter.','error')
        return redirect(url_for('login'))
    ids=pending.get('ids',[])
    if not ids:
        abort(403)
    u=one('SELECT * FROM users WHERE school_id=? AND id IN ('+','.join('?' for _ in ids)+') AND active=1',(school_id,*ids))
    if not u or u['role']=='superadmin' or not one('SELECT id FROM schools WHERE id=? AND active=1',(school_id,)):
        abort(403)
    return start_second_factor(u)


# Contact commercial public depuis la page de connexion, sans création de compte.
# Le quota est conservé en base et partagé entre les workers.
with db() as c:
    c.execute("""CREATE TABLE IF NOT EXISTS public_contact_rate_limits (
        key_hash TEXT PRIMARY KEY,
        attempts INTEGER NOT NULL DEFAULT 0,
        window_start BIGINT NOT NULL DEFAULT 0
    )""")


def public_contact_is_limited():
    now=int(time.time())
    ip=(request.remote_addr or 'unknown')[:128]
    key=hmac.new(app.secret_key.encode(),('contact:'+ip).encode(),hashlib.sha256).hexdigest()
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        if secrets.randbelow(64)==0:
            c.execute('DELETE FROM public_contact_rate_limits WHERE window_start<=?',(now-3600,))
        row=c.execute('SELECT attempts,window_start FROM public_contact_rate_limits WHERE key_hash=?',(key,)).fetchone()
        if row and now-int(row['window_start'])<3600 and int(row['attempts'])>=4:
            return True
        c.execute("""INSERT INTO public_contact_rate_limits(key_hash,attempts,window_start)
            VALUES (?,1,?) ON CONFLICT(key_hash) DO UPDATE SET
            attempts=CASE WHEN public_contact_rate_limits.window_start<=? THEN 1 ELSE public_contact_rate_limits.attempts+1 END,
            window_start=CASE WHEN public_contact_rate_limits.window_start<=? THEN excluded.window_start ELSE public_contact_rate_limits.window_start END""",
            (key,now,now-3600,now-3600))
    return False


@app.post('/contact')
def public_contact_submit():
    # Même protection CSRF que les autres formulaires; aucun compte nécessaire.
    # Les robots qui remplissent le champ piège ne déclenchent pas d'e-mail.
    if request.form.get('website','').strip():
        flash('Merci. Votre demande a été prise en compte.','success')
        return redirect(url_for('login'))
    if public_contact_is_limited():
        response=make_response('Trop de demandes. Réessayez dans une heure ou utilisez WhatsApp.',429)
        response.headers['Retry-After']='3600'
        return response
    name=request.form.get('contact_name','').strip()
    email=request.form.get('contact_email','').strip().lower()
    phone=request.form.get('contact_phone','').strip()
    topic=request.form.get('contact_topic','').strip()
    message=request.form.get('contact_message','').strip()
    if (not (2<=len(name)<=120) or not (5<=len(email)<=254)
        or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email)
        or len(phone)>35 or topic not in
        ('Demande de démonstration','Demande de devis','Assistance','Autre demande')
        or not (10<=len(message)<=2000)):
        flash('Vérifiez votre nom, votre e-mail et votre message (10 à 2 000 caractères).','error')
        return redirect(url_for('login',contact='1'))
    # Destinataire explicitement paramétrable; sinon adresse expéditrice déjà configurée.
    destination=(os.getenv('EDUPILOT_CONTACT_EMAIL','').strip()
                 or os.getenv('BREVO_SENDER_EMAIL','').strip())
    if not destination:
        app.logger.warning('Contact EduPilot : adresse de réception non configurée')
        flash('Le formulaire est momentanément indisponible. Contactez-nous sur WhatsApp.','error')
        return redirect(url_for('login',contact='1'))
    body=('Demande de contact depuis edupilot.ci\n\n'
          'Nom : '+name+'\n'
          'E-mail : '+email+'\n'
          'Téléphone : '+(phone or 'Non renseigné')+'\n'
          'Objet : '+topic+'\n\n'
          'Message :\n'+message)
    # send_brevo_email confirme l'acceptation par Brevo, non la réception finale.
    if send_brevo_email(destination,'EduPilot — '+topic,body):
        flash('Votre demande a été transmise. Nous vous répondrons dès que possible.','success')
        return redirect(url_for('login'))
    flash('Le message n’a pas pu être transmis. Veuillez utiliser WhatsApp.','error')
    return redirect(url_for('login',contact='1'))


@app.route('/login',methods=['GET','POST'])
def login():
    if request.method=='POST':return handle_login()
    session.pop('pending_school_choice',None)
    return render_template('login.html',login_school=None,login_action=url_for('login'))


@app.route('/change-password',methods=['GET','POST'])
@login_required
def change_password():
    u=current_user()
    if request.method=='POST':
        old=request.form.get('old_password','')
        new=request.form.get('new_password','')
        confirm=request.form.get('confirm_password','')
        if not check_password_hash(u['password_hash'],old):
            flash('Mot de passe temporaire incorrect.','error')
        elif not valid_password(new):
            flash('Choisissez au moins 12 caractères, avec des lettres et des chiffres.','error')
        elif new!=confirm:
            flash('Les nouveaux mots de passe sont différents.','error')
        elif new==old:
            flash('Le nouveau mot de passe doit être différent.','error')
        else:
            with db() as c:
                c.execute('BEGIN IMMEDIATE')
                c.execute('UPDATE users SET password_hash=?, must_change_password=0 WHERE id=?',
                          (generate_password_hash(new),u['id']))
                c.execute('DELETE FROM mfa_trusted_devices WHERE user_id=?',(u['id'],))
                c.execute('UPDATE mfa_settings SET email_code_hash=NULL,email_expires=NULL WHERE user_id=?',(u['id'],))
            session.clear()
            flash('Mot de passe modifié. Connectez-vous avec votre nouveau mot de passe.','success')
            return redirect(url_for('login'))
    return render_template('change_password.html')

@app.get('/restricted')
@login_required
def restricted():
    if not subscription_blocked():return redirect(url_for('dashboard'))
    return render_template('restricted.html')

@app.post('/logout')
def logout():
    # Revoke this device only, not all phones subscribed by the same user.
    uid=session.get('uid')
    endpoint=request.form.get('push_endpoint','')
    if uid and endpoint and len(endpoint)<=2048:
        execute('DELETE FROM push_subscriptions WHERE user_id=? AND endpoint=?',(uid,endpoint))
    # End the login session, but retain an explicitly trusted device until
    # its 30/90-day expiry. A later login still requires the password.
    session.clear()
    return redirect(url_for('login'))

@app.get('/')
@login_required
def dashboard():
    u=current_user()
    if u['role']=='superadmin':
        schools=allrows('SELECT s.*, (SELECT COUNT(*) FROM users u WHERE u.school_id=s.id) members FROM schools s')
        return render_template('dashboard.html',schools=schools,filiere_overview=school_filiere_overview(),stats=None,classes=[],events=[],today=datetime.date.today().isoformat(),base_url=os.getenv('PUBLIC_BASE_URL',request.host_url.rstrip('/')).rstrip('/'))
    if u['role']=='etudiant':
        # Week selection is server-side and restricted to this student's own enrollments.
        ref=request.args.get('week','')
        try:
            today=datetime.date.fromisoformat(ref) if ref else datetime.date.today()
        except ValueError:
            today=datetime.date.today()
        # Dashboard = rolling seven-day preview, never show dates before today.
        # Full /planning calendar keeps complete historical navigation.
        today=max(today,datetime.date.today())
        monday=today
        sunday=today+datetime.timedelta(days=7)
        week_start=today.isoformat()
        week_end=sunday.isoformat()
        lessons=allrows("""SELECT l.id,l.starts_at,l.ends_at,l.room,l.status,c.name course_name,cl.name class_name,t.name teacher_name
                         FROM lessons l JOIN courses c ON c.id=l.course_id
                         JOIN classes cl ON cl.id=c.class_id LEFT JOIN users t ON t.id=l.teacher_id
                         WHERE l.school_id=? AND l.ends_at>? AND l.starts_at<? AND cl.year_id=? AND
                         ((SELECT planning_mode FROM schools WHERE id=l.school_id)='dynamic' OR l.planning_shared=1)
                         AND EXISTS (SELECT 1 FROM enrollments e
                           WHERE e.school_id=l.school_id AND e.student_id=? AND e.class_id=c.class_id)
                         ORDER BY l.starts_at,c.name""",(u['school_id'],max(datetime.datetime.now().strftime('%Y-%m-%dT%H:%M'),week_start),week_end,(selected_academic_year() or {'id':-1})['id'],u['id']))
        week_days=[{'date':monday+datetime.timedelta(days=n),'lessons':[]} for n in range(7)]
        for item in lessons:
            index=(datetime.date.fromisoformat(item['starts_at'][:10])-monday).days
            if 0<=index<7:week_days[index]['lessons'].append(item)
        return render_template('dashboard_student.html',today=datetime.date.today(),week_days=week_days,
                               monday=monday,prev_week=(monday-datetime.timedelta(days=7)).isoformat(),
                               next_week=(monday+datetime.timedelta(days=7)).isoformat(),
                               week_end=monday+datetime.timedelta(days=6),lesson_count=len(lessons))
    if u['role']=='parent':
        return render_template('dashboard.html',stats={'classes':0,'courses':0,'lessons':0,'total':0,'actual':0,'percent':0},classes=[],events=[],courses=[],schools=[])
    sid=school_id()
    chosen=selected_academic_year()
    year_id=chosen['id'] if chosen else -1
    classes=allrows('SELECT * FROM classes WHERE school_id=? AND year_id=?',(sid,year_id))
    courses=allrows('SELECT c.*,cl.name class_name,u.name teacher_name,u.matricule teacher_matricule FROM courses c JOIN classes cl ON cl.id=c.class_id LEFT JOIN users u ON u.id=c.teacher_id WHERE c.school_id=? AND cl.year_id=?',(sid,year_id))
    if u['role']=='enseignant': courses=[x for x in courses if x['teacher_id']==u['id']]
    lesson_minutes_expr = ("CAST(ROUND(EXTRACT(EPOCH FROM (l.ends_at::timestamp - l.starts_at::timestamp))/60) AS INTEGER)" if DB_ENGINE == 'postgresql' else "CAST(ROUND((julianday(l.ends_at)-julianday(l.starts_at))*1440) AS INTEGER)")
    lessonlist=scoped(f'SELECT l.*,{lesson_minutes_expr} scheduled_minutes,c.name course_name,cl.name class_name,t.name teacher_name FROM lessons l JOIN courses c ON c.id=l.course_id JOIN classes cl ON cl.id=c.class_id LEFT JOIN users t ON t.id=l.teacher_id WHERE l.school_id=? AND cl.year_id=? ORDER BY l.starts_at DESC LIMIT 80',(year_id,))
    if u['role']=='enseignant':
        lessonlist=[x for x in lessonlist if any(y['id']==x['course_id'] for y in courses)
                    and planning_lesson_visible(x)]
    upcoming=scoped("""SELECT l.*,c.name course_name,cl.name class_name
        FROM lessons l JOIN courses c ON c.id=l.course_id
        JOIN classes cl ON cl.id=c.class_id
        WHERE l.school_id=? AND cl.year_id=? AND l.starts_at>=? AND l.status='programmee'
        ORDER BY l.starts_at ASC LIMIT 80""",(year_id,datetime.datetime.now().strftime('%Y-%m-%dT%H:%M')))
    if u['role']=='enseignant':
        upcoming=[x for x in upcoming if x['teacher_id']==u['id'] and planning_lesson_visible(x)]
    upcoming=upcoming[:8]
    total=sum(x['planned_minutes'] for x in courses)
    actual=sum(x['actual_minutes'] for x in lessonlist if x['status'] in ('realisee','partielle'))
    stats={'classes':len(classes),'courses':len(courses),'lessons':len(lessonlist),'total':total//60,'actual':round(actual/60,1),'percent':round(actual/total*100,1) if total else 0}
    return render_template('dashboard.html',stats=stats,classes=classes,events=upcoming,schools=[],courses=courses)

def school_filiere_overview():
    rows=allrows("""SELECT f.school_id,f.name,
        COUNT(DISTINCT cl.id) classes,
        COUNT(DISTINCT e.student_id) students,
        COUNT(DISTINCT co.teacher_id) teachers
        FROM filieres f LEFT JOIN classes cl ON cl.filiere_id=f.id AND cl.school_id=f.school_id
        LEFT JOIN enrollments e ON e.class_id=cl.id AND e.school_id=f.school_id
        LEFT JOIN courses co ON co.class_id=cl.id AND co.school_id=f.school_id
        GROUP BY f.school_id,f.id,f.name ORDER BY LOWER(f.name)""")
    overview={}
    for item in rows:
        overview.setdefault(item['school_id'],[]).append(item)
    return overview


@app.get('/schools')
@roles('superadmin')
def schools():
    records=allrows('SELECT id,name,slug,plan,active,subscription_end,logo_mime,campus_enabled,planning_mode FROM schools ORDER BY id DESC')
    counts=allrows("SELECT school_id,COUNT(*) n FROM users WHERE role IN ('admin','administratif') GROUP BY school_id")
    account_counts={r['school_id']:r['n'] for r in counts}
    admins=allrows("SELECT school_id,first_name,last_name,name,email,phone,role,active,must_change_password FROM users WHERE role IN ('admin','administratif') ORDER BY id DESC")
    return render_template('schools.html',schools=records,filiere_overview=school_filiere_overview(),admin_accounts=admins,account_counts=account_counts,today=datetime.date.today().isoformat(),base_url=os.getenv('PUBLIC_BASE_URL',request.host_url.rstrip('/')).rstrip('/'))

@app.get('/superadmin/users-report')
@roles('superadmin')
def superadmin_users_report():
    schools=allrows('SELECT id,name FROM schools ORDER BY name')
    years=allrows('SELECT id,school_id,label FROM years ORDER BY label DESC')
    classes=allrows('SELECT id,school_id,year_id,name FROM classes ORDER BY name')
    values={}
    allowed={'school_id':{r['id'] for r in schools},'year_id':{r['id'] for r in years},'class_id':{r['id'] for r in classes}}
    for key in ('school_id','year_id','class_id'):
        value=request.args.get(key,'').strip()
        if value:
            if not value.isdigit() or int(value) not in allowed[key]:abort(400,'Filtre invalide')
            values[key]=int(value)
    if 'year_id' in values and 'school_id' in values and not any(r['id']==values['year_id'] and r['school_id']==values['school_id'] for r in years):abort(400)
    if 'class_id' in values and not any(r['id']==values['class_id'] and ('school_id' not in values or r['school_id']==values['school_id']) and ('year_id' not in values or r['year_id']==values['year_id']) for r in classes):abort(400)
    where=["u.school_id IS NOT NULL"]
    args=[]
    if 'school_id' in values:where.append('u.school_id=?');args.append(values['school_id'])
    if 'year_id' in values:
        where.append("""(EXISTS (SELECT 1 FROM enrollments e WHERE e.student_id=u.id AND e.school_id=u.school_id AND e.year_id=?)
        OR EXISTS (SELECT 1 FROM courses c JOIN classes cl ON cl.id=c.class_id WHERE c.teacher_id=u.id AND c.school_id=u.school_id AND cl.year_id=?)
        OR EXISTS (SELECT 1 FROM parent_links p JOIN enrollments e ON e.student_id=p.student_id AND e.school_id=p.school_id WHERE p.parent_id=u.id AND p.school_id=u.school_id AND e.year_id=?))""")
        args.extend([values['year_id']]*3)
    if 'class_id' in values:
        where.append("""(EXISTS (SELECT 1 FROM enrollments e WHERE e.student_id=u.id AND e.school_id=u.school_id AND e.class_id=?)
        OR EXISTS (SELECT 1 FROM courses c WHERE c.teacher_id=u.id AND c.school_id=u.school_id AND c.class_id=?)
        OR EXISTS (SELECT 1 FROM parent_links p JOIN enrollments e ON e.student_id=p.student_id AND e.school_id=p.school_id WHERE p.parent_id=u.id AND p.school_id=u.school_id AND e.class_id=?))""")
        args.extend([values['class_id']]*3)
    users=allrows('SELECT u.id,u.name,u.email,u.role,u.active,u.school_id,s.name school_name FROM users u JOIN schools s ON s.id=u.school_id WHERE '+' AND '.join(where)+' ORDER BY s.name,u.role,u.name',tuple(args))
    counts={role:sum(1 for u in users if u['role']==role) for role in ('admin','administratif','enseignant','etudiant','parent')}
    mail_where=['1=1'];mail_args=[]
    if 'school_id' in values:mail_where.append('m.school_id=?');mail_args.append(values['school_id'])
    if 'year_id' in values or 'class_id' in values:
        ids=[u['id'] for u in users]
        if ids:mail_where.append('m.recipient_user_id IN ('+','.join('?' for _ in ids)+')');mail_args+=ids
        else:mail_where.append('1=0')
    mailed=one('SELECT COUNT(*) n FROM email_delivery_log m WHERE '+' AND '.join(mail_where),tuple(mail_args))['n']
    return render_template('superadmin_users_report.html',schools=schools,years=years,classes=classes,filters=values,users=users,counts=counts,mailed=mailed)


@app.route('/schools/new',methods=['GET','POST'])
@roles('superadmin')
def school_new():
    if request.method=='GET':return render_template('school_new.html')
    name=request.form.get('name','').strip()
    if not name:abort(400)
    end=request.form.get('subscription_end','').strip() or None
    if end:
        try:datetime.date.fromisoformat(end)
        except ValueError:abort(400)
    plan=request.form.get('plan','standard')
    if plan not in ('essentiel','standard','premium'):abort(400)
    planning_mode=request.form.get('planning_mode','dynamic')
    if planning_mode not in ('dynamic','private'):abort(400)
    slug=slugify(name)
    if not slug:abort(400)
    n=2;unique=slug
    while one('SELECT id FROM schools WHERE slug=?',(unique,)):
        unique=slug+'_'+str(n);n+=1
    logo,mime=read_logo(request.files.get('logo'))
    with db() as c:
        sid=c.execute('INSERT INTO schools(name,slug,plan,subscription_end,logo,logo_mime,campus_enabled,planning_mode) VALUES (?,?,?,?,?,?,?,?)',(name,unique,plan,end,logo,mime,int(request.form.get('campus_enabled')=='1'),planning_mode)).lastrowid
        current_date=datetime.datetime.now(ZoneInfo('Africa/Abidjan')).date()
        school_year_start=current_date.year if current_date.month>=8 else current_date.year-1
        year_label=f'{school_year_start}-{school_year_start+1}'
        c.execute('INSERT INTO years(school_id,label) VALUES (?,?)',(sid,year_label))
        ensure_matricule_rules(c,sid)
    flash('Établissement créé. Créez maintenant ses comptes administrateurs.','success')
    return redirect(url_for('school_accounts',sid=sid))

@app.route('/schools/<int:sid>/accounts',methods=['GET','POST'])
@roles('superadmin')
def school_accounts(sid):
    school=one('SELECT id,name,slug,logo_mime,plan,active,subscription_end FROM schools WHERE id=?',(sid,))
    if not school:abort(404)
    if request.method=='POST':
        first=request.form.get('first_name','').strip()
        last=request.form.get('last_name','').strip()
        email=request.form.get('email','').strip().lower()
        phone=request.form.get('phone','').strip()
        role=request.form.get('role','')
        password=secrets.token_urlsafe(32)
        if not first or not last or not phone or not email or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email):abort(400,'Informations obligatoires manquantes')
        if len(first)>90 or len(last)>90 or len(phone)>40 or len(email)>254:abort(400)
        if role not in ('admin','administratif'):abort(400)
        if one('SELECT id FROM users WHERE school_id=? AND email=?',(sid,email)):
            flash('Cette adresse e-mail est déjà utilisée.','error')
        else:
            try:
                with db() as c:
                    c.execute('BEGIN IMMEDIATE')
                    matricule=requested_matricule(c,sid,role,request.form.get('matricule'))
                    uid=c.execute('INSERT INTO users(school_id,name,first_name,last_name,email,phone,password_hash,role,matricule,must_change_password) VALUES (?,?,?,?,?,?,?,?,?,1)',(sid,first+' '+last,first,last,email,phone,generate_password_hash(password),role,matricule)).lastrowid
            except (ValueError,DBIntegrityError) as exc:
                flash(str(exc),'error')
                return redirect(url_for('school_accounts',sid=sid))
            sent=create_invite(uid)
            flash('Compte créé. '+('Invitation envoyée par e-mail.' if sent else 'E-mail non envoyé : vérifiez Brevo et renvoyez l’invitation.'),'success' if sent else 'error')
            return redirect(url_for('school_accounts',sid=sid))
    accounts=allrows("SELECT id,first_name,last_name,name,email,phone,role,matricule,active,must_change_password,first_login_at FROM users WHERE school_id=? AND role IN ('admin','administratif') ORDER BY id DESC",(sid,))
    return render_template('school_accounts.html',school=school,accounts=accounts,matricule_rules={r['role']:dict(r) for r in allrows('SELECT * FROM matricule_rules WHERE school_id=?',(sid,))},base_url=os.getenv('PUBLIC_BASE_URL',request.host_url.rstrip('/')).rstrip('/'))

def require_remaining_school_admin(conn,sid,had_active_admin):
    """Never leave an established school without an active administrator."""
    if had_active_admin and not conn.execute(
        "SELECT 1 FROM users WHERE school_id=? AND role='admin' AND active=1 LIMIT 1",
        (sid,)).fetchone():
        abort(400,'Au moins un administrateur actif doit rester dans cet établissement.')


@app.route('/schools/<int:sid>/accounts/<int:uid>/edit',methods=['GET','POST'])
@roles('superadmin')
def school_account_edit(sid,uid):
    school=one('SELECT id,name,slug FROM schools WHERE id=?',(sid,))
    account=one("SELECT * FROM users WHERE id=? AND school_id=? AND role IN ('admin','administratif')",(uid,sid))
    if not school or not account:abort(404)
    if request.method=='POST':
        first=request.form.get('first_name','').strip()
        last=request.form.get('last_name','').strip()
        email=request.form.get('email','').strip().lower()
        phone=request.form.get('phone','').strip()
        role=request.form.get('role','')
        if not first or not last or not phone or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email):abort(400)
        if len(first)>90 or len(last)>90 or len(phone)>40 or len(email)>254 or role not in ('admin','administratif'):abort(400)
        duplicate=one('SELECT id FROM users WHERE school_id=? AND email=? AND id<>?',(sid,email,uid))
        if duplicate:
            flash('Adresse e-mail déjà utilisée.','error')
            return redirect(url_for('school_account_edit',sid=sid,uid=uid))
        try:
            with db() as c:
                c.execute('BEGIN IMMEDIATE')
                had_admin=bool(c.execute("SELECT 1 FROM users WHERE school_id=? AND role='admin' AND active=1 LIMIT 1",(sid,)).fetchone())
                matricule=validate_matricule(request.form.get('matricule') or account['matricule']) if (request.form.get('matricule') or account['matricule']) else next_matricule(c,sid,role)
                if c.execute('SELECT 1 FROM users WHERE school_id=? AND matricule=? AND id<>?',(sid,matricule,uid)).fetchone():
                    raise ValueError('Matricule déjà utilisé dans cet établissement')
                c.execute('UPDATE users SET name=?,first_name=?,last_name=?,email=?,phone=?,role=?,matricule=? WHERE id=? AND school_id=?',
                          (first+' '+last,first,last,email,phone,role,matricule,uid,sid))
                require_remaining_school_admin(c,sid,had_admin)
        except (ValueError,DBIntegrityError) as exc:
            flash(str(exc),'error')
            return redirect(url_for('school_account_edit',sid=sid,uid=uid))
        with db() as c:
            c.execute('INSERT INTO audit(school_id,user_id,action,details) VALUES (?,?,?,?)',
                      (sid,current_user()['id'],'account.updated',str(uid)))
        flash('Compte modifié avec succès.','success')
        return redirect(url_for('school_accounts',sid=sid))
    return render_template('school_account_edit.html',school=school,account=account)

@app.post('/schools/<int:sid>/accounts/bulk')
@roles('superadmin')
def school_accounts_bulk(sid):
    school=one('SELECT id,name FROM schools WHERE id=?',(sid,))
    if not school:abort(404)
    values=request.form.getlist('account_ids')
    action=request.form.get('action','')
    if action not in ('suspend','activate','delete','set_admin','set_administratif') or not values or len(values)>100 or any(not v.isdigit() for v in values):
        flash('Sélectionnez des comptes et une action.','error')
        return redirect(url_for('school_accounts',sid=sid))
    ids=list(dict.fromkeys(int(v) for v in values))
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        placeholders=','.join('?' for _ in ids)
        accounts=c.execute(f"SELECT id FROM users WHERE school_id=? AND role IN ('admin','administratif') AND id IN ({placeholders})",(sid,*ids)).fetchall()
        if len(accounts)!=len(ids):abort(403)
        had_admin=bool(c.execute("SELECT 1 FROM users WHERE school_id=? AND role='admin' AND active=1 LIMIT 1",(sid,)).fetchone())
        if action=='delete':
            # Historical accounts must be suspended, not deleted: protect academic data and traceability.
            dependencies=(
                ('enrollments','student_id'),('parent_links','student_id'),('parent_links','parent_id'),
                ('courses','teacher_id'),('lessons','teacher_id'),('teacher_history','teacher_id'),
                ('grades','student_id'),('grade_history','actor_id'),
                ('attendance','student_id'),('submissions','student_id'),('unlocks','teacher_id'),
            )
            for uid in ids:
                for table,col in dependencies:
                    if c.execute(f'SELECT 1 FROM {table} WHERE {col}=? LIMIT 1',(uid,)).fetchone():
                        flash('Suppression refusée : certains comptes sont liés à des données scolaires. Vous pouvez les suspendre.','error')
                        return redirect(url_for('school_accounts',sid=sid))
            for uid in ids:
                c.execute('DELETE FROM invites WHERE user_id=?',(uid,))
                c.execute('DELETE FROM notifications WHERE user_id=?',(uid,))
                c.execute('DELETE FROM push_subscriptions WHERE user_id=?',(uid,))
                c.execute('UPDATE audit SET user_id=NULL WHERE user_id=?',(uid,))
            c.execute(f"DELETE FROM users WHERE school_id=? AND id IN ({placeholders})",(sid,*ids))
        elif action in ('activate','suspend'):
            c.execute(f"UPDATE users SET active=? WHERE school_id=? AND id IN ({placeholders})",
                      (1 if action=='activate' else 0,sid,*ids))
        else:
            role='admin' if action=='set_admin' else 'administratif'
            c.execute(f"UPDATE users SET role=? WHERE school_id=? AND id IN ({placeholders})",(role,sid,*ids))
        require_remaining_school_admin(c,sid,had_admin)
        c.execute('INSERT INTO audit(school_id,user_id,action,details) VALUES (?,?,?,?)',
                  (sid,current_user()['id'],'accounts.'+action,','.join(str(v) for v in ids)))
    flash(f'{len(ids)} compte(s) : modification enregistrée.','success')
    return redirect(url_for('school_accounts',sid=sid))

@app.post('/schools/<int:sid>/update')
@roles('superadmin')
def school_update(sid):
    school=one('SELECT * FROM schools WHERE id=?',(sid,))
    if not school:abort(404)
    action=request.form.get('action','update')
    if action=='delete':
        if request.form.get('confirm_slug')!=school['slug']:abort(400,'Confirmation requise.')
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            # Prevent irreversible deletion of populated schools; deactivation
            # preserves student records, financial memos and uploaded documents.
            guarded_tables=('users','classes','courses','course_documents',
                            'teacher_memos','memo_settings','memo_templates',
                            'class_memo_bundles','assessments','notifications')
            if any(c.execute(f'SELECT 1 FROM {table} WHERE school_id=? LIMIT 1',(sid,)).fetchone()
                   for table in guarded_tables):
                abort(403,'Cet établissement contient des données. Désactivez-le plutôt que de le supprimer.')
            # Remove academic-year mappings before their referenced classes, documents and users.
            c.execute('DELETE FROM academic_year_document_copies WHERE school_id=?',(sid,))
            c.execute('DELETE FROM academic_year_promotions WHERE school_id=?',(sid,))
            c.execute('DELETE FROM academic_year_class_copies WHERE school_id=?',(sid,))
            c.execute('DELETE FROM course_documents WHERE school_id=?',(sid,))
            c.execute('DELETE FROM school_document_limits WHERE school_id=?',(sid,))
            c.execute('DELETE FROM attendance WHERE lesson_id IN (SELECT id FROM lessons WHERE school_id=?)',(sid,))
            c.execute('DELETE FROM submissions WHERE assessment_id IN (SELECT id FROM assessments WHERE school_id=?)',(sid,))
            c.execute('DELETE FROM grade_history WHERE grade_id IN (SELECT g.id FROM grades g JOIN assessments a ON a.id=g.assessment_id WHERE a.school_id=?)',(sid,))
            c.execute('DELETE FROM grades WHERE assessment_id IN (SELECT id FROM assessments WHERE school_id=?)',(sid,))
            c.execute('DELETE FROM assessments WHERE school_id=?',(sid,))
            c.execute('DELETE FROM unlocks WHERE period_id IN (SELECT id FROM periods WHERE school_id=?)',(sid,))
            c.execute('DELETE FROM periods WHERE school_id=?',(sid,))
            c.execute('DELETE FROM lessons WHERE school_id=?',(sid,))
            c.execute('DELETE FROM teacher_history WHERE course_id IN (SELECT id FROM courses WHERE school_id=?)',(sid,))
            c.execute('DELETE FROM courses WHERE school_id=?',(sid,))
            c.execute('DELETE FROM bulletin_publications WHERE school_id=?',(sid,))
            c.execute('DELETE FROM enrollments WHERE school_id=?',(sid,))
            c.execute('DELETE FROM parent_links WHERE school_id=?',(sid,))
            c.execute('DELETE FROM classes WHERE school_id=?',(sid,))
            c.execute('DELETE FROM years WHERE school_id=?',(sid,))
            c.execute('DELETE FROM campuses WHERE school_id=?',(sid,))
            c.execute('DELETE FROM notifications WHERE school_id=?',(sid,))
            c.execute('DELETE FROM push_subscriptions WHERE user_id IN (SELECT id FROM users WHERE school_id=?)',(sid,))
            c.execute('DELETE FROM audit WHERE school_id=?',(sid,))
            c.execute('DELETE FROM invites WHERE user_id IN (SELECT id FROM users WHERE school_id=?)',(sid,))
            c.execute('DELETE FROM users WHERE school_id=?',(sid,))
            c.execute('DELETE FROM matricule_rules WHERE school_id=?',(sid,))
            c.execute('DELETE FROM schools WHERE id=?',(sid,))
        flash('Établissement et données associés supprimés définitivement.','success')
    elif action in ('activate','deactivate'):
        execute('UPDATE schools SET active=? WHERE id=?',(1 if action=='activate' else 0,sid))
        flash('Statut de l’établissement mis à jour.','success')
    elif action=='planning_mode':
        # Keep publication settings independent from legacy URL slugs and logos.
        mode=request.form.get('planning_mode','')
        if mode not in ('dynamic','private'):abort(400,'Mode de planning invalide')
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            c.execute('UPDATE schools SET planning_mode=? WHERE id=?',(mode,sid))
            if school['planning_mode']!='private' and mode=='private':
                c.execute("""UPDATE lessons SET planning_shared=0
                    WHERE school_id=? AND course_id IN (
                        SELECT co.id FROM courses co
                        JOIN classes cl ON cl.id=co.class_id AND cl.school_id=co.school_id
                        JOIN years y ON y.id=cl.year_id AND y.school_id=co.school_id
                        WHERE co.school_id=? AND y.status<>'archived')""",(sid,sid))
        audit('school.planning_mode_updated',f'{sid}:{mode}')
        flash('Mode de diffusion du planning enregistré.','success')
    elif action=='update':
        end=request.form.get('subscription_end','').strip() or None
        if end:
            try:datetime.date.fromisoformat(end)
            except ValueError:abort(400)
        name=request.form.get('name','').strip()
        slug=request.form.get('slug','').strip().lower()
        if not name or len(name)>180:
            flash('Le nom de l’établissement est obligatoire (180 caractères maximum).','error')
            return redirect(url_for('schools'))
        # Preserve legacy identifiers unchanged; validate only URL changes.
        if slug!=school['slug'] and not re.fullmatch(r'[a-z0-9][a-z0-9_-]{1,79}',slug):
            flash('Identifiant URL invalide : utilisez 2 à 80 caractères (lettres minuscules, chiffres, tirets ou underscores).','error')
            return redirect(url_for('schools'))
        if one('SELECT id FROM schools WHERE slug=? AND id<>?',(slug,sid)):
            flash('Cet identifiant URL est déjà utilisé.','error')
            return redirect(url_for('schools'))
        plan=request.form.get('plan',school['plan'])
        if plan not in ('essentiel','standard','premium'):abort(400)
        logo,mime=read_logo(request.files.get('logo'))
        if logo and request.form.get('remove_logo')=='1':
            flash('Choisissez soit le remplacement, soit la suppression du logo.','error')
            return redirect(url_for('schools'))
        campus_enabled=int(request.form.get('campus_enabled')=='1')
        planning_mode=request.form.get('planning_mode',school['planning_mode'])
        if planning_mode not in ('dynamic','private'):abort(400)
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            c.execute('UPDATE schools SET name=?,slug=?,plan=?,subscription_end=?,campus_enabled=?,planning_mode=? WHERE id=?',
                      (name,slug,plan,end,campus_enabled,planning_mode,sid))
            # A switch to private mode retracts existing publication until share.
            if school['planning_mode']!='private' and planning_mode=='private':
                # Existing archived academic-year records remain readable;
                # only current/draft teaching schedules return to private draft.
                c.execute("""UPDATE lessons SET planning_shared=0
                    WHERE school_id=? AND course_id IN (
                       SELECT co.id FROM courses co
                       JOIN classes cl ON cl.id=co.class_id AND cl.school_id=co.school_id
                       JOIN years y ON y.id=cl.year_id AND y.school_id=co.school_id
                       WHERE co.school_id=? AND y.status<>'archived')""",(sid,sid))
            if logo:
                c.execute('UPDATE schools SET logo=?,logo_mime=? WHERE id=?',(logo,mime,sid))
            elif request.form.get('remove_logo')=='1':
                c.execute('UPDATE schools SET logo=NULL,logo_mime=NULL WHERE id=?',(sid,))
        audit('school.updated',str(sid))
        flash('Paramètres de l’établissement enregistrés.','success')
    else:abort(400)
    return redirect(url_for('schools'))

@app.route('/settings',methods=['GET','POST'])
@roles('superadmin')
def settings():
    if request.method=='POST':
        name=request.form.get('support_name','').strip()
        phone=request.form.get('support_phone','').strip()
        powered=request.form.get('powered_by','').strip()
        if not name or not phone or not powered or len(name)>120 or len(phone)>40 or len(powered)>180:
            flash('Vérifiez les champs du support : nom (120 caractères), téléphone (40) et signature (180) sont obligatoires.','error')
            return redirect(url_for('settings'))
        try:
            logo,mime=read_logo(request.files.get('platform_logo'))
        except HTTPException as exc:
            flash(exc.description or 'Fichier logo invalide. Formats autorisés : PNG, JPG ou WebP (5 Mo maximum).','error')
            return redirect(url_for('settings'))
        remove=request.form.get('remove_platform_logo')=='1'
        if logo and remove:
            flash('Choisissez soit un nouveau logo, soit sa suppression.','error')
            return redirect(url_for('settings'))
        with db() as c:
            if logo:
                c.execute('INSERT INTO platform_branding(id,logo,logo_mime) VALUES (1,?,?) ON CONFLICT(id) DO UPDATE SET logo=excluded.logo,logo_mime=excluded.logo_mime',(logo,mime))
            elif remove:
                c.execute('DELETE FROM platform_branding WHERE id=1')
            for k,v in [('support_name',name),('support_phone',phone),('powered_by',powered)]:
                c.execute('INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(k,v))
        flash('Paramètres de la plateforme et identité visuelle enregistrés.','success')
        return redirect(url_for('settings'))
    return render_template('settings.html')

def assign_courses_to_teacher(teacher_id, course_ids):
    """Assign several existing course offerings, retaining teacher history."""
    wanted=list(dict.fromkeys(int(x) for x in course_ids if str(x).isdigit()))
    if len(wanted)>100:abort(400,'Trop de cours sélectionnés')
    if not wanted:return
    marker=','.join('?' for _ in wanted)
    matches=allrows(f'SELECT id,teacher_id FROM courses WHERE school_id=? AND id IN ({marker})',(school_id(),*wanted))
    if len(matches)!=len(wanted):abort(403,'Cours en dehors de votre établissement')
    now=datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db() as c:
        for course in matches:
            if course['teacher_id']==teacher_id:continue
            if course['teacher_id']:
                c.execute('UPDATE teacher_history SET date_end=? WHERE course_id=? AND date_end IS NULL',(now,course['id']))
            c.execute('UPDATE courses SET teacher_id=? WHERE id=?',(teacher_id,course['id']))
            c.execute('INSERT INTO teacher_history(course_id,teacher_id,date_start) VALUES (?,?,?)',(course['id'],teacher_id,now))


@app.get('/api/matricule/next')
@roles('admin','administratif')
def matricule_preview():
    role=request.args.get('role','etudiant')
    if role not in MATRICULE_PROFILES:abort(400)
    with db() as c:
        value=next_matricule(c,school_id(),role,advance=False)
    return jsonify(matricule=value)

@app.get('/api/schools/<int:sid>/matricule/next')
@roles('superadmin')
def school_matricule_preview(sid):
    if not one('SELECT id FROM schools WHERE id=?',(sid,)):abort(404)
    role=request.args.get('role','admin')
    if role not in MATRICULE_PROFILES:abort(400)
    with db() as c:
        value=next_matricule(c,sid,role,advance=False)
    return jsonify(matricule=value)

@app.route('/schools/<int:sid>/matricules',methods=['GET','POST'])
@roles('superadmin')
def school_matricules(sid):
    school=one('SELECT id,name FROM schools WHERE id=?',(sid,))
    if not school:abort(404)
    if request.method=='POST':
        try:
            with db() as c:
                c.execute('BEGIN IMMEDIATE')
                ensure_matricule_rules(c,sid)
                for role in MATRICULE_PROFILES:
                    prefix=request.form.get('prefix_'+role,'').strip().upper()
                    padding=int(request.form.get('padding_'+role,'4'))
                    start=int(request.form.get('next_'+role,'1'))
                    if not re.fullmatch(r'[A-Z0-9][A-Z0-9_/-]{0,14}',prefix) or not (2<=padding<=10) or not (1<=start<=999999999):
                        raise ValueError('Paramètres invalides pour '+role)
                    c.execute('UPDATE matricule_rules SET prefix=?,padding=?,next_number=? WHERE school_id=? AND role=?',
                              (prefix,padding,start,sid,role))
            flash('Numérotation des matricules enregistrée.','success')
        except (ValueError,DBIntegrityError) as exc:
            flash(str(exc),'error')
        return redirect(url_for('school_matricules',sid=sid))
    with db() as c:
        ensure_matricule_rules(c,sid)
    rules=allrows('SELECT * FROM matricule_rules WHERE school_id=? ORDER BY role',(sid,))
    return render_template('school_matricules.html',school=school,rules=rules)

@app.post('/accounts/<int:uid>/resend-invite')
@roles('superadmin','admin','administratif')
def resend_account_invite(uid):
    actor=current_user()
    person=one('SELECT id,school_id,role FROM users WHERE id=? AND active=1',(uid,))
    if not person:abort(404)
    if actor['role']=='superadmin':
        if person['role'] not in ('admin','administratif'):abort(403)
        target=url_for('school_accounts',sid=person['school_id'])
    else:
        if (person['school_id']!=actor['school_id'] or
                person['role'] in ('admin','superadmin') or
                (person['role']=='administratif' and actor['role']!='admin')):
            abort(403)
        target=url_for('people')
    sent=create_invite(uid)
    flash('email_accepted' if sent else 'Échec de l’envoi Brevo : aucun nouvel e-mail confirmé. Consultez les journaux serveur et Brevo.', 'email_modal' if sent else 'error')
    return redirect(target)

@app.post('/people/<int:uid>/matricule')
@roles('admin')
def edit_person_matricule(uid):
    user=one('SELECT id,matricule FROM users WHERE school_id=? AND id=?',(school_id(),uid))
    if not user:abort(404)
    try:
        value=validate_matricule(request.form.get('matricule'))
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            if c.execute('SELECT 1 FROM users WHERE school_id=? AND matricule=? AND id<>?',(school_id(),value,uid)).fetchone():
                raise ValueError('Matricule déjà attribué')
            c.execute('UPDATE users SET matricule=? WHERE school_id=? AND id=?',(value,school_id(),uid))
        audit('person.matricule_updated',f'{uid}:{user["matricule"]}->{value}')
        flash('Matricule mis à jour.','success')
    except (ValueError,DBIntegrityError) as exc:
        flash(str(exc),'error')
    return redirect(url_for('people'))

@app.get('/people/<int:uid>/edit')
@roles('admin','administratif')
def edit_person_page(uid):
    user=one('SELECT * FROM users WHERE id=? AND school_id=?',(uid,school_id()))
    if not user or user['role']=='superadmin':abort(404)
    if user['role']=='admin' or (user['role']=='administratif' and current_user()['role']!='admin'):
        abort(403)
    # Legacy/imported accounts may have only users.name populated.
    first=(user['first_name'] or '').strip()
    last=(user['last_name'] or '').strip()
    if not first and not last:
        display=(user['name'] or '').strip()
        parts=display.split()
        if len(parts)>1:
            first=' '.join(parts[:-1])
            last=parts[-1]
        else:
            first=display
    return render_template('person_edit.html',person=user,edit_first_name=first,edit_last_name=last)

@app.post('/people/<int:uid>/temporary-password')
@roles('admin')
def set_person_temporary_password(uid):
    """School admin fallback when a student's transactional invitation is blocked."""
    actor=current_user()
    person=one('SELECT id,name,role,active FROM users WHERE id=? AND school_id=?',(uid,school_id()))
    if not person or person['role'] in ('admin','superadmin') or person['id']==actor['id']:
        abort(403)
    if not person['active']:
        flash('Réactivez ce compte avant de définir un accès temporaire.','error')
        return redirect(url_for('edit_person_page',uid=uid))
    temporary=request.form.get('temporary_password','')
    confirm=request.form.get('confirm_temporary_password','')
    if not valid_password(temporary) or len(temporary)>128:
        flash('Le mot de passe temporaire doit contenir de 12 à 128 caractères, avec lettres et chiffres.','error')
        return redirect(url_for('edit_person_page',uid=uid))
    if temporary!=confirm:
        flash('Les deux mots de passe temporaires ne correspondent pas.','error')
        return redirect(url_for('edit_person_page',uid=uid))
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        c.execute('UPDATE users SET password_hash=?,must_change_password=1 WHERE id=? AND school_id=?',
                  (generate_password_hash(temporary),uid,school_id()))
        c.execute('DELETE FROM invites WHERE user_id=? AND used=0',(uid,))
        c.execute('DELETE FROM mfa_trusted_devices WHERE user_id=?',(uid,))
        c.execute('UPDATE mfa_settings SET email_code_hash=NULL,email_expires=NULL WHERE user_id=?',(uid,))
    audit('user.temporary_password_set',str(uid))
    flash('Mot de passe temporaire défini pour '+person['name']+'. Transmettez-le par un canal privé sécurisé ; le changement sera obligatoire à la connexion.','success')
    return redirect(url_for('edit_person_page',uid=uid))

@app.post('/people/<int:uid>/edit')
@roles('admin','administratif')
def edit_person_details(uid):
    user=one('SELECT id,role,matricule,email FROM users WHERE id=? AND school_id=?',(uid,school_id()))
    if not user or user['role']=='superadmin':abort(404)
    if user['role']=='admin' or (user['role']=='administratif' and current_user()['role']!='admin'):
        abort(403)
    name=request.form.get('name','').strip()
    entered_email=request.form.get('email','').strip().lower()
    email=entered_email or (user['email'] if user['role']=='enseignant' and is_pending_teacher_email(user['email']) else '')
    phone=request.form.get('phone','').strip()
    matricule=request.form.get('matricule','').strip()
    if not name or len(name)>240 or len(phone)>40 or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email):
        flash('Veuillez renseigner un nom complet et un e-mail valide. Le contact est facultatif.','error')
        return redirect(url_for('people'))
    if one('SELECT id FROM users WHERE school_id=? AND LOWER(email)=? AND id<>?',(school_id(),email,uid)):
        flash('Cette adresse e-mail est déjà utilisée dans cet établissement.','error')
        return redirect(url_for('people'))
    try:
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            if current_user()['role']=='admin':
                matricule=validate_matricule(matricule)
                if c.execute('SELECT 1 FROM users WHERE school_id=? AND matricule=? AND id<>?',(school_id(),matricule,uid)).fetchone():
                    raise ValueError('Matricule déjà attribué')
            else:
                matricule=user['matricule']
            c.execute('UPDATE users SET name=?,first_name=NULL,last_name=NULL,email=?,phone=?,matricule=? WHERE id=? AND school_id=?',
                      (name,email,phone,matricule,uid,school_id()))
    except (DBIntegrityError,ValueError) as exc:
        flash(f'Impossible de modifier ce compte : {exc}','error')
        return redirect(url_for('people'))
    if user['role']=='enseignant' and is_pending_teacher_email(user['email']) and entered_email:
        sent=create_invite(uid)
        flash('Adresse enregistrée. '+('Invitation d’activation envoyée.' if sent else 'Invitation non envoyée : vérifiez le service e-mail et utilisez « Envoyer l’accès ».'),'success' if sent else 'error')
    audit('person.details_updated',str(uid))
    flash('Informations utilisateur enregistrées.','success')
    return redirect(url_for('people'))

@app.route('/people',methods=['GET','POST'])
@roles('admin','administratif')
def people():
    if request.method=='POST':
        role=request.form.get('role','etudiant')
        if role not in ('etudiant','enseignant','parent','administratif'):abort(400)
        if role=='administratif' and current_user()['role']!='admin':abort(403)
        name=request.form.get('name','').strip()
        email=request.form.get('email','').strip().lower()
        phone=request.form.get('phone','').strip()[:40]
        if not name or (not email and role!='enseignant') or (email and not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email)):abort(400)
        pending_teacher=(role=='enseignant' and not email)
        if pending_teacher:email='teacher-'+secrets.token_hex(16)+PENDING_TEACHER_EMAIL_SUFFIX
        class_id=request.form.get('class_id','').strip()
        if role=='etudiant':
            if not class_id or not has_school('classes',class_id):
                flash('Sélectionnez une classe de votre établissement.','error')
                return redirect(url_for('people'))
            writable_academic_class(class_id,allow_draft=True)
        elif class_id:abort(400,'Seuls les étudiants peuvent être inscrits dans une classe depuis ce formulaire')
        course_ids=request.form.getlist('course_ids') if role=='enseignant' else []
        if course_ids:
            if any(not str(v).isdigit() for v in course_ids):abort(400)
            vals=list(dict.fromkeys(int(v) for v in course_ids))
            clause=','.join('?' for _ in vals)
            selected=allrows(f'SELECT id FROM courses WHERE school_id=? AND id IN ({clause})',(school_id(),*vals))
            if len(selected)!=len(vals):abort(403)
        password=secrets.token_urlsafe(32)
        with db() as c:
            if c.execute('SELECT id FROM users WHERE school_id=? AND email=?',(school_id(),email)).fetchone():
                flash('Adresse e-mail déjà utilisée.','error')
                return redirect(url_for('people'))
            c.execute('BEGIN IMMEDIATE')
            try:
                matricule=requested_matricule(c,school_id(),role,request.form.get('matricule'))
                uid=c.execute('INSERT INTO users(school_id,name,email,password_hash,role,matricule,phone,must_change_password) VALUES (?,?,?,?,?,?,?,1)',(school_id(),name,email,generate_password_hash(password),role,matricule,phone)).lastrowid
            except (ValueError,DBIntegrityError) as exc:
                flash(str(exc),'error')
                return redirect(url_for('people'))
            if role=='etudiant':
                clazz=c.execute('SELECT year_id FROM classes WHERE school_id=? AND id=?',(school_id(),class_id)).fetchone()
                if not clazz:abort(403)
                c.execute('INSERT INTO enrollments(school_id,student_id,class_id,year_id) VALUES (?,?,?,?)',(school_id(),uid,int(class_id),clazz['year_id']))
        if course_ids:assign_courses_to_teacher(uid,course_ids)
        audit('person.created',email)
        sent=create_invite(uid) if not pending_teacher else False
        if pending_teacher:
            flash('Enseignant créé sans e-mail. Affectez ses cours maintenant ; ajoutez son adresse plus tard dans Modifier pour envoyer son invitation.','success')
        else:
            flash('Compte créé. '+('Lien d’activation envoyé par e-mail.' if sent else 'Invitation non envoyée : vérifiez la configuration Brevo.'),'success' if sent else 'error')
        return redirect(url_for('people'))
    users=scoped('SELECT * FROM users WHERE school_id=? ORDER BY LOWER(name),id')
    selected_year=selected_academic_year()
    classes=allrows('SELECT id,name,year_id FROM classes WHERE school_id=? AND year_id=? ORDER BY name',
                    (school_id(),selected_year['id'] if selected_year else -1))
    years=scoped('SELECT id,label FROM years WHERE school_id=? ORDER BY label DESC')
    courses=allrows("""SELECT c.id,c.name,cl.name class_name FROM courses c JOIN classes cl
                    ON cl.id=c.class_id WHERE c.school_id=? AND cl.year_id=?
                    ORDER BY cl.name,c.name""",(school_id(),selected_year['id'] if selected_year else -1))
    rows_sql="""SELECT u.id,u.name,u.email,u.role,u.matricule,u.active,u.must_change_password,
                     GROUP_CONCAT(DISTINCT cl.name) class_names,
                     TRIM(COALESCE(GROUP_CONCAT(DISTINCT cl.id),'') || ',' ||
                       COALESCE((SELECT GROUP_CONCAT(DISTINCT c2.class_id) FROM courses c2 WHERE c2.school_id=u.school_id AND c2.teacher_id=u.id),''), ',') class_ids,
                     TRIM(COALESCE(GROUP_CONCAT(DISTINCT e.year_id),'') || ',' ||
                       COALESCE((SELECT GROUP_CONCAT(DISTINCT cl2.year_id) FROM courses c2 JOIN classes cl2 ON cl2.id=c2.class_id WHERE c2.school_id=u.school_id AND c2.teacher_id=u.id),''), ',') year_ids,
                     (SELECT GROUP_CONCAT(c.name||' ('||cl2.name||')',', ') FROM courses c JOIN classes cl2 ON cl2.id=c.class_id WHERE c.teacher_id=u.id AND c.school_id=u.school_id) teacher_courses
                  FROM users u LEFT JOIN enrollments e ON e.student_id=u.id AND e.school_id=u.school_id
                  LEFT JOIN classes cl ON cl.id=e.class_id
                  WHERE u.school_id=? GROUP BY u.id ORDER BY LOWER(u.name),u.id"""
    if DB_ENGINE == 'postgresql':
        rows_sql = (rows_sql
            .replace("GROUP_CONCAT(DISTINCT cl.name)", "STRING_AGG(DISTINCT cl.name, ',')")
            .replace("GROUP_CONCAT(DISTINCT cl.id)", "STRING_AGG(DISTINCT cl.id::text, ',')")
            .replace("GROUP_CONCAT(DISTINCT c2.class_id)", "STRING_AGG(DISTINCT c2.class_id::text, ',')")
            .replace("GROUP_CONCAT(DISTINCT e.year_id)", "STRING_AGG(DISTINCT e.year_id::text, ',')")
            .replace("GROUP_CONCAT(DISTINCT cl2.year_id)", "STRING_AGG(DISTINCT cl2.year_id::text, ',')")
            .replace("GROUP_CONCAT(c.name||' ('||cl2.name||')',', ')", "STRING_AGG(c.name||' ('||cl2.name||')', ', ')")
            .replace("GROUP BY u.id ORDER BY", "GROUP BY u.id ORDER BY"))
    rows_sql=rows_sql.replace("u.must_change_password,", "u.must_change_password,u.first_login_at,u.last_login_at,u.first_name,u.last_name,u.phone,")
    rows=allrows(rows_sql,(school_id(),))
    return render_template('list.html',title='Utilisateurs',columns=['Matricule','Nom','E-mail','Profil','Classe / cours attribués'],rows=[(x['matricule'],x['name'],x['email'],x['role'],x['class_names'] if x['role']=='etudiant' else x['teacher_courses'] or '—') for x in rows],form='people',classes=classes,years=years,courses=courses,user_rows=rows,matricule_rules={r['role']:dict(r) for r in allrows('SELECT * FROM matricule_rules WHERE school_id=?',(school_id(),))})

@app.post('/people/bulk')
@roles('admin','administratif')
def people_bulk():
    values=request.form.getlist('user_ids')
    action=request.form.get('action','')
    if action not in ('suspend','activate','delete','invite') or not values or len(values)>200 or any(not x.isdigit() for x in values):
        flash('Sélectionnez des utilisateurs et une action valide.','error')
        return redirect(url_for('people'))
    selected=list(dict.fromkeys(int(x) for x in values))
    if current_user()['id'] in selected:
        flash('Votre propre compte administrateur ne peut pas être inclus dans une action en masse. Décochez votre compte et réessayez.','error')
        return redirect(url_for('people'))
    if action=='invite' and len(selected)>30:
        flash('Limitez les envois d’invitation à 30 utilisateurs par opération.','error')
        return redirect(url_for('people'))
    if action=='invite':
        matches=allrows('SELECT id,role,email,active FROM users WHERE school_id=? AND id IN ('+
                        ','.join('?' for _ in selected)+')',(school_id(),*selected))
        if len(matches)!=len(selected):
            flash('Certains comptes sélectionnés ne sont pas accessibles dans cet établissement. Aucune invitation envoyée.','error')
            return redirect(url_for('people'))
        if any(x['role'] in ('admin','superadmin') or
               (x['role']=='administratif' and current_user()['role']!='admin') for x in matches):
            flash('Sélection non autorisée : retirez les comptes administrateurs ou les profils non gérables.','error')
            return redirect(url_for('people'))
        eligible=[person for person in matches if person['active'] and
                  person['email'] and not is_pending_teacher_email(person['email'])]
        if not eligible:
            flash('Aucun compte actif avec une adresse e-mail valide dans la sélection.','error')
            return redirect(url_for('people'))
        successes=sum(1 for person in eligible if create_invite(person['id']))
        skipped=len(selected)-len(eligible)
        summary=(f'{successes} invitation(s) acceptée(s) pour envoi.'+
                 (f' {skipped} compte(s) ignoré(s) (suspendus ou sans e-mail).' if skipped else '')+
                 (f' {len(eligible)-successes} envoi(s) non accepté(s).' if successes<len(eligible) else ''))
        audit('users.invite',f'accepted={successes}:eligible={len(eligible)}:skipped={skipped}')
        flash(summary,'success' if successes==len(eligible) else 'error')
        return redirect(url_for('people'))
    try:
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            users=c.execute('SELECT id,role,name FROM users WHERE school_id=? AND id IN ('+','.join('?' for _ in selected)+')',(school_id(),*selected)).fetchall()
            if (len(users)!=len(selected) or
                    any(x['role'] in ('admin','superadmin') or
                        (x['role']=='administratif' and current_user()['role']!='admin') for x in users)):
                flash('Sélection invalide : retirez les comptes administrateurs, les profils non autorisés ou ceux d’un autre établissement.','error')
                return redirect(url_for('people'))
            if action=='delete':
                # Explain every blocker before changing anything: deletion remains all-or-nothing.
                checks=[
                    ('grades WHERE student_id=?','notes'),
                    ('attendance WHERE student_id=?','présences'),
                    ('submissions WHERE student_id=?','travaux remis'),
                    ('courses WHERE teacher_id=?','cours affectés'),
                    ('lessons WHERE teacher_id=?','séances'),
                    ('teacher_history WHERE teacher_id=?','historique enseignant'),
                    ('grade_history WHERE actor_id=?','historique des notes'),
                    ('unlocks WHERE teacher_id=?','déverrouillages'),
                    ('bulletin_publications WHERE student_id=?','bulletins publiés'),
                    ('teacher_memos WHERE teacher_id=?','mémos enseignant'),
                    ('teacher_memos WHERE created_by=?','mémos générés'),
                    ('academic_year_promotions WHERE student_id=?','historique de promotion'),
                    ('academic_year_promotions WHERE actor_id=?','décisions de promotion'),
                    ('course_documents WHERE uploader_id=?','documents pédagogiques'),
                    ('assessment_corrections WHERE author_id=?','corrections d’évaluations')]
                blocked=[]
                for user in users:
                    reasons=[label for clause,label in checks
                             if c.execute('SELECT 1 FROM '+clause+' LIMIT 1',(user['id'],)).fetchone()]
                    if reasons:
                        blocked.append((user['name'],user['id'],reasons))
                if blocked:
                    details=[]
                    for name,uid,reasons in blocked[:20]:
                        details.append(str(name)+' (ID '+str(uid)+') : '+', '.join(reasons))
                    suffix=(' ; et '+str(len(blocked)-20)+' autre(s) compte(s).' if len(blocked)>20 else '.')
                    flash('Suppression refusée pour '+str(len(blocked))+' compte(s) : '+' ; '.join(details)+suffix+
                          ' Suspendez les comptes possédant un historique.','error')
                    return redirect(url_for('people'))
                for user in users:
                    uid=user['id']
                    c.execute('DELETE FROM parent_links WHERE student_id=? OR parent_id=?',(uid,uid))
                    c.execute('DELETE FROM enrollments WHERE student_id=?',(uid,))
                    c.execute('DELETE FROM notifications WHERE user_id=?',(uid,))
                    # Delivery jobs also hold a foreign key to users; remove only this account's jobs.
                    c.execute('DELETE FROM notification_delivery_queue WHERE user_id=? AND school_id=?',(uid,school_id()))
                    c.execute('DELETE FROM invites WHERE user_id=?',(uid,))
                    # Clear non-academic auxiliary records that reference the account.
                    c.execute('DELETE FROM email_delivery_log WHERE recipient_user_id=?',(uid,))
                    c.execute('DELETE FROM push_subscriptions WHERE user_id=?',(uid,))
                    c.execute('DELETE FROM mfa_recovery_codes WHERE user_id=?',(uid,))
                    c.execute('DELETE FROM mfa_trusted_devices WHERE user_id=?',(uid,))
                    c.execute('DELETE FROM mfa_settings WHERE user_id=?',(uid,))
                    c.execute('UPDATE audit SET user_id=NULL WHERE user_id=?',(uid,))
                    c.execute('DELETE FROM users WHERE id=? AND school_id=?',(uid,school_id()))
            else:
                c.execute('UPDATE users SET active=? WHERE school_id=? AND id IN ('+','.join('?' for _ in selected)+')',(1 if action=='activate' else 0,school_id(),*selected))
    except DBIntegrityError as exc:
        constraint=getattr(getattr(exc,'diag',None),'constraint_name',None)
        app.logger.warning('Suppression/modification utilisateur bloquée (school_id=%s, contrainte=%s)',school_id(),constraint or type(exc).__name__)
        flash('Impossible de supprimer ce compte : des données liées sont encore présentes. Suspendez-le ou contactez le support. Aucune suppression partielle effectuée.','error')
        return redirect(url_for('people'))
    audit('users.'+action,','.join(str(x) for x in selected))
    flash(f'{len(selected)} utilisateur(s) : action « {action} » appliquée.','success')
    return redirect(url_for('people'))

@app.get('/people/import/template')
@roles('admin','administratif')
def students_csv_template():
    csv_data='\ufeffnom;prenom;email;classe\nTRAORE;Amadou;amadou.exemple@example.test;Licence 1\n'
    return Response(csv_data,mimetype='text/csv; charset=utf-8',headers={'Content-Disposition':'attachment; filename=edupilot-modele-etudiants.csv'})

@app.post('/people/import')
@roles('admin','administratif')
def people_import():
    uploaded=request.files.get('file')
    if not uploaded or not uploaded.filename:abort(400,'Fichier obligatoire')
    filename=uploaded.filename.lower()
    if not filename.endswith(('.csv','.xlsx')):abort(400,'Format CSV ou XLSX uniquement')
    content=uploaded.read(2*1024*1024+1)
    if len(content)>2*1024*1024:abort(400,'Limite de 2 Mo')
    try:
        if filename.endswith('.csv'):
            text=content.decode('utf-8-sig')
            dialect=csv.Sniffer().sniff(text[:2048],delimiters=',;\t') if text.strip() else csv.excel
            rows=list(csv.reader(io.StringIO(text),dialect))
        else:
            validate_office_archive(content,'xlsx')
            workbook=load_workbook(io.BytesIO(content),read_only=True,data_only=True)
            sheet=workbook.active
            rows=list(sheet.iter_rows(values_only=True,max_row=2002))
            workbook.close()
    except Exception as exc:
        app.logger.info('Invalid student import file: %s',type(exc).__name__)
        flash('Impossible de lire le fichier : utilisez un CSV UTF-8 ou un Excel XLSX valide.','error')
        return redirect(url_for('people'))
    if len(rows)<2:
        flash('Le fichier doit contenir un en-tête et au moins un étudiant.','error')
        return redirect(url_for('people'))
    if len(rows)>2001:
        flash('Maximum 2 000 étudiants par import.','error')
        return redirect(url_for('people'))
    def key(s):
        return slugify(str(s or '')).replace('_','')
    headers=[key(x) for x in rows[0]]
    def find_col(*names):
        for name in names:
            if key(name) in headers:return headers.index(key(name))
        return None
    fi=find_col('prenom','first_name')
    la=find_col('nom','last_name')
    em=find_col('email','e_mail','mail')
    cl=find_col('classe','class','class_id')
    selected_class_id=request.form.get('import_class_id','').strip()
    if None in (fi,la,em) or (cl is None and not selected_class_id):
        flash('Colonnes requises : prenom, nom, email. Indiquez une classe dans le formulaire ou dans le fichier.','error')
        return redirect(url_for('people'))
    selected_year=selected_academic_year()
    classes=allrows('SELECT id,name,year_id FROM classes WHERE school_id=? AND year_id=?',
                    (school_id(),selected_year['id'] if selected_year else -1))
    selected_class=None
    if selected_class_id:
        selected_class=next((c for c in classes if str(c['id'])==selected_class_id),None)
        if selected_class is None:
            flash('Classe sélectionnée introuvable dans votre établissement.','error')
            return redirect(url_for('people'))
    by_id={str(c['id']):c for c in classes}
    by_name={}
    for c in classes:by_name.setdefault(key(c['name']),[]).append(c)
    prepared=[]; errors=[]; encountered=set()
    for lineno,row in enumerate(rows[1:],2):
        if not row or all(v is None or not str(v).strip() for v in row):continue
        def cell(i):return str(row[i] or '').strip() if i<len(row) else ''
        first,last,email=cell(fi),cell(la),cell(em).lower()
        lookup=cell(cl) if cl is not None else ''
        target=selected_class
        if target is None:
            target=by_id.get(lookup)
            if not target:
                opts=by_name.get(key(lookup),[])
                target=opts[0] if len(opts)==1 else None
        if not first or not last or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email):
            errors.append(f'Ligne {lineno} : identité ou e-mail invalide')
        elif not target:
            errors.append(f'Ligne {lineno} : classe introuvable ou ambiguë ({lookup})')
        elif email in encountered:
            errors.append(f'Ligne {lineno} : e-mail en doublon ({email})')
        else:
            encountered.add(email)
            prepared.append((last.upper()+' '+first,email,target['id'],target['year_id']))
        if len(errors)>=8:break
    if not prepared and not errors:errors.append('Aucune ligne exploitable')
    if errors:
        flash('Import annulé. '+ ' ; '.join(errors),'error')
        return redirect(url_for('people'))
    for _,_,class_id,_ in prepared:
        writable_academic_class(class_id,allow_draft=True)
    hashes=[]
    try:
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            registered={r['email'] for r in c.execute('SELECT email FROM users WHERE school_id=? AND email IN ('+','.join('?' for _ in prepared)+')',(school_id(),*tuple(x[1] for x in prepared))).fetchall()}
            if registered:
                flash('Import annulé : comptes déjà existants : '+', '.join(sorted(registered)[:4]),'error')
                return redirect(url_for('people'))
            for name,email,class_id,year_id in prepared:
                uid=c.execute('INSERT INTO users(school_id,name,email,password_hash,role,matricule) VALUES (?,?,?,?,?,?)',(school_id(),name,email,generate_password_hash(secrets.token_urlsafe(24)),'etudiant',next_matricule(c,school_id(),'etudiant'))).lastrowid
                c.execute('INSERT INTO enrollments(school_id,student_id,class_id,year_id) VALUES (?,?,?,?)',(school_id(),uid,class_id,year_id))
                hashes.append(uid)
    except DBIntegrityError:
        flash('Import annulé : conflit sur les données.','error')
        return redirect(url_for('people'))
    # Invitations can be requested later; avoid thousands of synchronous outbound email calls.
    audit('students.imported',str(len(hashes)))
    flash(f'{len(hashes)} étudiants importés et inscrits dans '+(selected_class['name'] if selected_class else 'leurs classes')+'. Invitations disponibles via l’action d’envoi groupé.','success')
    return redirect(url_for('people'))

PENDING_TEACHER_EMAIL_SUFFIX='@pending-teacher.edupilot.invalid'
def is_pending_teacher_email(email):
    return bool(email) and str(email).lower().endswith(PENDING_TEACHER_EMAIL_SUFFIX)

def create_invite(uid):
    return send_account_link(uid,'activation')

@app.route('/activate/<token>',methods=['GET','POST'])
def activate(token):
    hashed=hashlib.sha256(token.encode()).hexdigest()
    invitation=one('SELECT * FROM invites WHERE token_hash=? AND used=0',(hashed,))
    now=datetime.datetime.now(datetime.timezone.utc).isoformat()
    if not invitation or invitation['expires_at']<now:abort(404,'Lien expiré ou déjà utilisé.')
    if not one('SELECT id FROM users WHERE id=? AND active=1',(invitation['user_id'],)):
        abort(404,'Lien expiré ou déjà utilisé.')
    if request.method=='POST':
        password=request.form.get('password','')
        confirm=request.form.get('confirm_password','')
        if not valid_password(password):
            flash('Au moins 12 caractères, avec lettres et chiffres.','error')
        elif password!=confirm:
            flash('Les deux mots de passe ne correspondent pas.','error')
        else:
            with db() as c:
                c.execute('BEGIN IMMEDIATE')
                claim=c.execute('UPDATE invites SET used=1 WHERE id=? AND used=0 AND expires_at>=?',(invitation['id'],datetime.datetime.now(datetime.timezone.utc).isoformat()))
                if claim.rowcount!=1:abort(404,'Lien expiré ou déjà utilisé.')
                changed=c.execute('UPDATE users SET password_hash=?,must_change_password=0 WHERE id=? AND active=1',
                                  (generate_password_hash(password),invitation['user_id']))
                if changed.rowcount!=1:abort(404,'Lien expiré ou déjà utilisé.')
                c.execute('DELETE FROM invites WHERE user_id=? AND id<>?',(invitation['user_id'],invitation['id']))
                c.execute('DELETE FROM mfa_trusted_devices WHERE user_id=?',(invitation['user_id'],))
                c.execute('UPDATE mfa_settings SET email_code_hash=NULL,email_expires=NULL WHERE user_id=?',
                          (invitation['user_id'],))
            flash('Mot de passe défini. Connectez-vous à EduPilot.','success')
            return redirect(url_for('login'))
    return render_template('activate.html')

def valid_password(value):
    return (isinstance(value,str) and 12<=len(value)<=1024
            and any(c.isalpha() for c in value) and any(c.isdigit() for c in value))

@app.route('/forgot-password',methods=['GET','POST'])
def forgot_password():
    if request.method=='POST':
        email=request.form.get('email','').strip().lower()
        if len(email)>254:abort(400)
        # Always answer identically, regardless of whether the address exists.
        # Throttle per address and source IP; never store the address in the rate-limit table.
        ip=(request.remote_addr or 'unknown')[:80]
        stamp=int(time.time())
        keys=[hashlib.sha256((key+':'+value).encode()).hexdigest()
              for key,value in [('email',email),('ip',ip)]]
        permitted=False
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            recent=[c.execute('SELECT attempted_at FROM password_reset_limits WHERE key_hash=?',(key,)).fetchone() for key in keys]
            if all(not row or stamp-row['attempted_at']>=60 for row in recent):
                permitted=True
                for key in keys:
                    c.execute('INSERT INTO password_reset_limits(key_hash,attempted_at) VALUES (?,?) ON CONFLICT(key_hash) DO UPDATE SET attempted_at=excluded.attempted_at',(key,stamp))
        users=allrows('SELECT id FROM users WHERE email=? AND active=1',(email,)) if permitted else []
        # All accounts with this verified mailbox receive their own distinct reset link.
        for user in users:send_account_link(user['id'],'reset')
        flash('Si cette adresse correspond à un compte actif, un lien de réinitialisation vient d’être envoyé.','success')
        return redirect(url_for('forgot_password'))
    return render_template('forgot_password.html')

@app.route('/filieres',methods=['GET','POST'])
@roles('admin','administratif')
def filieres():
    if request.method=='POST':
        name=request.form.get('name','').strip()
        if not name or len(name)>180:abort(400,'Nom de filière invalide')
        try:
            execute('INSERT INTO filieres(school_id,name) VALUES (?,?)',(school_id(),name))
            audit('filiere.created',name)
            flash('Filière créée. Vous pouvez maintenant y ajouter des classes.','success')
        except DBIntegrityError:
            flash('Cette filière existe déjà.','error')
        return redirect(url_for('filieres'))
    selected=selected_academic_year()
    year_id=selected['id'] if selected else -1
    filiere_rows=allrows("""SELECT f.id,f.name,COUNT(DISTINCT cl.id) class_count,
        COUNT(DISTINCT e.student_id) student_count
        FROM filieres f LEFT JOIN classes cl ON cl.filiere_id=f.id AND cl.year_id=?
        LEFT JOIN enrollments e ON e.class_id=cl.id AND e.school_id=f.school_id AND e.year_id=cl.year_id
        WHERE f.school_id=? GROUP BY f.id,f.name ORDER BY LOWER(f.name),f.id""",
        (year_id,school_id()))
    classes=allrows("""SELECT cl.id,cl.name,cl.filiere_id FROM classes cl
        WHERE cl.school_id=? AND cl.year_id=? ORDER BY LOWER(cl.name),cl.id""",
        (school_id(),year_id))
    return render_template('filieres.html',filieres=filiere_rows,classes=classes)


@app.post('/filieres/<int:fid>/rename')
@roles('admin','administratif')
def filiere_rename(fid):
    name=request.form.get('name','').strip()
    if not name or len(name)>180:abort(400)
    if not one('SELECT id FROM filieres WHERE id=? AND school_id=?',(fid,school_id())):abort(404)
    try:execute('UPDATE filieres SET name=? WHERE id=? AND school_id=?',(name,fid,school_id()))
    except DBIntegrityError:
        flash('Nom de filière déjà utilisé.','error')
        return redirect(url_for('filieres'))
    audit('filiere.renamed',str(fid))
    return redirect(url_for('filieres'))


@app.post('/filieres/<int:fid>/delete')
@roles('admin','administratif')
def filiere_delete(fid):
    # Delete only empty filières from the active tenant; never cascade class history.
    filiere=one('SELECT id,name FROM filieres WHERE id=? AND school_id=?',(fid,school_id()))
    if not filiere:abort(404)
    attached=one('SELECT COUNT(*) AS n FROM classes WHERE school_id=? AND filiere_id=?',(school_id(),fid))
    if attached and attached['n']:
        flash('Suppression impossible : déplacez ou supprimez d’abord les classes rattachées à cette filière.','error')
        return redirect(url_for('filieres',filiere_id=fid))
    execute('DELETE FROM filieres WHERE id=? AND school_id=?',(fid,school_id()))
    audit('filiere.deleted',str(fid))
    flash('Filière supprimée.','success')
    return redirect(url_for('filieres'))


@app.route('/classes',methods=['GET','POST'])
@roles('admin','administratif')
def classes():
    if request.method=='POST':
        year=selected_academic_year()
        if not year or year['status']=='archived':abort(403,'Année archivée : création interdite')
        campus=request.form.get('campus_id')
        if campus and (not one('SELECT campus_enabled FROM schools WHERE id=?',(school_id(),))['campus_enabled'] or not has_school('campuses',campus)):abort(403)
        if campus and one('SELECT plan FROM schools WHERE id=?',(school_id(),))['plan']!='premium':
            first=one('SELECT id FROM campuses WHERE school_id=? ORDER BY id LIMIT 1',(school_id(),))
            if int(campus)!=first['id']: abort(403)
        name=request.form.get('name','').strip()
        filiere_id=request.form.get('filiere_id','')
        if not name or not filiere_id.isdigit() or not one('SELECT id FROM filieres WHERE school_id=? AND id=?',(school_id(),filiere_id)):abort(400,'Choisissez une filière valide')
        cid=execute('INSERT INTO classes(school_id,year_id,campus_id,name,cycle,parents_enabled,filiere_id) VALUES (?,?,?,?,?,?,?)',(school_id(),year['id'],campus or None,name,request.form.get('cycle','semestre'),int('parents_enabled' in request.form),filiere_id))
        execute('INSERT INTO periods(school_id,class_id,name) VALUES (?,?,?)',(school_id(),cid,'Trimestre 1' if request.form.get('cycle')=='trimestre' else 'Semestre 1'))
        audit('class.created',name)
        return redirect(url_for('classes'))
    return render_template('list.html',title='Classes',filieres=scoped('SELECT id,name FROM filieres WHERE school_id=? ORDER BY LOWER(name)'),columns=['Classe','Filière','Régime','Parents','Détails','Modifier'],rows=[(x['name'],x['filiere_name'],x['cycle'],'Actif' if x['parents_enabled'] else 'Inactif',{'link':url_for('class_details',cid=x['id']),'label':'Détails'},{'link':url_for('class_edit',cid=x['id']),'label':'Modifier'}) for x in allrows('SELECT cl.*,f.name filiere_name FROM classes cl LEFT JOIN filieres f ON f.id=cl.filiere_id WHERE cl.school_id=? AND cl.year_id=? ORDER BY LOWER(f.name),LOWER(cl.name)',(school_id(),(selected_academic_year() or {'id':-1})['id']))],form='classes' if (selected_academic_year() and selected_academic_year()['status']!='archived') else None,campuses=scoped('SELECT * FROM campuses WHERE school_id=?') if one('SELECT campus_enabled FROM schools WHERE id=?',(school_id(),))['campus_enabled'] else [])

@app.get('/mes-visios')
@roles('admin','administratif','enseignant','etudiant')
def video_classes():
    u=current_user()
    query="""SELECT cl.id,cl.name,cl.video_url,y.label academic_year,
               f.id filiere_id,f.name filiere_name
        FROM classes cl
        JOIN years y ON y.id=cl.year_id AND y.school_id=cl.school_id
        LEFT JOIN filieres f ON f.id=cl.filiere_id AND f.school_id=cl.school_id
        WHERE cl.school_id=? AND cl.video_url IS NOT NULL AND cl.video_url<>''"""
    args=[school_id()]
    if u['role']=='enseignant':
        query+=" AND EXISTS (SELECT 1 FROM courses c WHERE c.school_id=cl.school_id AND c.class_id=cl.id AND c.teacher_id=?)"
        args.append(u['id'])
    elif u['role']=='etudiant':
        query+=" AND EXISTS (SELECT 1 FROM enrollments e WHERE e.school_id=cl.school_id AND e.class_id=cl.id AND e.student_id=? AND e.year_id=cl.year_id)"
        args.append(u['id'])
    query+=' ORDER BY LOWER(f.name),LOWER(cl.name),cl.id'
    return render_template('video_classes.html',classes=allrows(query,args))

@app.route('/classes/<int:cid>/edit',methods=['GET','POST'])
@roles('admin','administratif')
def class_edit(cid):
    item=one('SELECT * FROM classes WHERE id=? AND school_id=?',(cid,school_id()))
    if not item:abort(404)
    if request.method=='POST':
        writable_academic_class(cid,allow_draft=True)
        name=request.form.get('name','').strip()
        cycle=request.form.get('cycle','')
        campus=request.form.get('campus_id') or None
        filiere_id=request.form.get('filiere_id','')
        if not filiere_id.isdigit() or not one('SELECT id FROM filieres WHERE id=? AND school_id=?',(filiere_id,school_id())):abort(400,'Filière invalide')
        if not name or len(name)>180 or cycle not in ('semestre','trimestre'):abort(400)
        enabled=one('SELECT campus_enabled FROM schools WHERE id=?',(school_id(),))['campus_enabled']
        if not enabled:campus=None
        if campus and not has_school('campuses',campus):abort(403)
        video_url=request.form.get('video_url','').strip()
        parsed=urlsplit(video_url) if video_url else None
        if video_url and (len(video_url)>1000 or parsed.scheme!='https' or not parsed.hostname or parsed.username or parsed.password):
            flash('Le lien de visioconférence doit être une URL HTTPS valide.','error')
            return redirect(url_for('class_edit',cid=cid))
        execute('UPDATE classes SET name=?,cycle=?,campus_id=?,parents_enabled=?,video_url=?,filiere_id=? WHERE id=? AND school_id=?',(name,cycle,campus,int('parents_enabled' in request.form),video_url or None,filiere_id,cid,school_id()))
        audit('class.updated',str(cid));flash('Classe modifiée.','success')
        return redirect(url_for('classes'))
    return render_template('edit_academic.html',kind='class',item=item,filieres=scoped('SELECT id,name FROM filieres WHERE school_id=? ORDER BY LOWER(name)'),campuses=scoped('SELECT * FROM campuses WHERE school_id=?') if one('SELECT campus_enabled FROM schools WHERE id=?',(school_id(),))['campus_enabled'] else [])

@app.get('/classes/<int:cid>/details')
@roles('admin','administratif','enseignant')
def class_details(cid):
    clazz=one("""SELECT cl.*, y.label academic_year,ca.name campus_name
                FROM classes cl JOIN years y ON y.id=cl.year_id
                LEFT JOIN campuses ca ON ca.id=cl.campus_id
                WHERE cl.id=? AND cl.school_id=?""",(cid,school_id()))
    if not clazz:abort(404)
    if current_user()['role']=='enseignant' and not one(
        'SELECT id FROM courses WHERE school_id=? AND class_id=? AND teacher_id=?',(school_id(),cid,current_user()['id'])):
        abort(403)
    students=allrows("""SELECT DISTINCT u.id,u.name,u.matricule,u.email,u.active
                        FROM enrollments e JOIN users u ON u.id=e.student_id
                        WHERE e.school_id=? AND e.class_id=? AND e.year_id=?
                        ORDER BY u.name""",(school_id(),cid,clazz['year_id']))
    courses=allrows("""SELECT c.id,c.name,c.code,c.planned_minutes,u.id teacher_id,u.name teacher_name,u.matricule teacher_matricule
                       FROM courses c LEFT JOIN users u ON u.id=c.teacher_id
                       WHERE c.school_id=? AND c.class_id=? ORDER BY c.name""",(school_id(),cid))
    teachers=allrows("""SELECT DISTINCT u.id,u.name,u.matricule,u.email
                        FROM courses c JOIN users u ON u.id=c.teacher_id
                        WHERE c.school_id=? AND c.class_id=? AND u.role IN ('enseignant','admin')
                        ORDER BY u.name""",(school_id(),cid))
    memos=allrows('SELECT id,teacher_id,course_id,reference,created_at,hours FROM teacher_memos WHERE school_id=? AND class_id=? ORDER BY id DESC',(school_id(),cid))
    bundle_available=bool(one('SELECT id FROM class_memo_bundles WHERE school_id=? AND class_id=?',(school_id(),cid)))
    return render_template('class_details.html',clazz=clazz,students=students,
                           teachers=teachers,courses=courses,memos=memos,bundle_available=bundle_available)


@app.route('/documents/memos',methods=['GET','POST'])
@roles('admin','administratif')
def memo_settings_page():
    sid=school_id()
    if request.method=='POST':
        action=request.form.get('action')
        if action=='delete_all_memos':
            if current_user()['role']!='admin':abort(403)
            if request.form.get('confirm')!='SUPPRIMER':abort(400,'Confirmation obligatoire')
            count=one('SELECT COUNT(*) AS n FROM teacher_memos WHERE school_id=?',(sid,))['n']
            execute('DELETE FROM teacher_memos WHERE school_id=?',(sid,))
            execute('DELETE FROM class_memo_bundles WHERE school_id=?',(sid,))
            audit('memos.all_deleted',str(count))
            flash(str(count)+' mémo(s) supprimé(s) pour cet établissement. Les modèles et tarifs sont conservés.','success')
            return redirect(url_for('memo_settings_page'))
        if action=='settings':
            fields=['institution','header','address','city','recipient','signer1','signer2','budget','subject','currency']
            previous_cfg=one('SELECT * FROM memo_settings WHERE school_id=?',(sid,))
            values=[request.form.get(f,previous_cfg[f] if previous_cfg else ('FCFA' if f=='currency' else '')).strip()[:500] for f in fields]
            try:
                rate=float(request.form.get('default_rate','0'));tax=float(request.form.get('tax_rate','0'))
                if not 0<=rate<=100000000 or not 0<=tax<=100:raise ValueError()
            except ValueError:abort(400,'Tarif ou prélèvement invalide')
            execute("""INSERT INTO memo_settings(school_id,institution,header,address,city,recipient,signer1,signer2,budget,subject,currency,default_rate,tax_rate)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(school_id) DO UPDATE SET institution=excluded.institution,header=excluded.header,address=excluded.address,
            city=excluded.city,recipient=excluded.recipient,signer1=excluded.signer1,signer2=excluded.signer2,
            budget=excluded.budget,subject=excluded.subject,currency=excluded.currency,default_rate=excluded.default_rate,tax_rate=excluded.tax_rate""",
            (sid,*values,rate,tax))
            audit('memo.settings.updated');flash('Paramètres enregistrés.','success')
        elif action=='rate':
            cid=request.form.get('class_id');course_id=request.form.get('course_id') or None
            if not has_school('classes',cid):abort(403)
            if course_id and not one('SELECT id FROM courses WHERE school_id=? AND class_id=? AND id=?',(sid,cid,course_id)):abort(403)
            try:
                rate=float(request.form.get('hourly_rate',''))
                if not 0<=rate<=100000000:raise ValueError()
            except ValueError:abort(400,'Tarif invalide')
            if course_id:
                existing=one('SELECT id FROM memo_rates WHERE school_id=? AND class_id=? AND course_id=?',(sid,cid,course_id))
            else:
                existing=one('SELECT id FROM memo_rates WHERE school_id=? AND class_id=? AND course_id IS NULL',(sid,cid))
            if existing:execute('UPDATE memo_rates SET hourly_rate=? WHERE id=? AND school_id=?',(rate,existing['id'],sid))
            else:execute('INSERT INTO memo_rates(school_id,class_id,course_id,hourly_rate) VALUES (?,?,?,?)',(sid,cid,course_id,rate))
            audit('memo.rate.updated',str(cid));flash('Tarif enregistré.','success')
        elif action=='template':
            upload=request.files.get('template')
            data=upload.read(2*1024*1024+1) if upload else b''
            if not upload or not upload.filename.lower().endswith('.docx') or not data.startswith(b'PK') or len(data)>2*1024*1024:
                abort(400,'Modèle Word .docx requis (2 Mo maximum)')
            from docxtpl import DocxTemplate
            try:
                validate_office_archive(data,'docx')
                DocxTemplate(io.BytesIO(data))
            except Exception:
                abort(400,'Modèle Word non valide ou trop volumineux après décompression')
            execute('UPDATE memo_templates SET active=0 WHERE school_id=?',(sid,))
            execute('INSERT INTO memo_templates(school_id,name,filename,content,active) VALUES (?,?,?,?,1)',
                (sid,request.form.get('name','Modèle personnalisé')[:100],secure_filename(upload.filename),data))
            audit('memo.template.uploaded');flash('Modèle Word activé.','success')
        else:abort(400)
        return redirect(url_for('memo_settings_page'))
    cfg=one('SELECT * FROM memo_settings WHERE school_id=?',(sid,))
    classes=allrows('SELECT id,name FROM classes WHERE school_id=? ORDER BY name',(sid,))
    courses=allrows('SELECT id,class_id,name FROM courses WHERE school_id=? ORDER BY name',(sid,))
    rates=allrows("""SELECT r.*,cl.name class_name,co.name course_name FROM memo_rates r
      JOIN classes cl ON cl.id=r.class_id LEFT JOIN courses co ON co.id=r.course_id
      WHERE r.school_id=? ORDER BY cl.name,co.name""",(sid,))
    tpl=one('SELECT id,name FROM memo_templates WHERE school_id=? AND active=1 ORDER BY id DESC LIMIT 1',(sid,))
    memo_count=one('SELECT COUNT(*) AS n FROM teacher_memos WHERE school_id=?',(sid,))['n']
    return render_template('memo_settings.html',cfg=cfg,classes=classes,courses=courses,rates=rates,tpl=tpl,memo_count=memo_count)

def _generate_memo_course(sid,cid,clazz,course,teacher,cfg=None,template=None,logo=None):
    """Generate and replace the current course memo; called by single and batch routes."""
    course_id=course['id'];teacher_id=teacher['id']
    cfg=cfg or one('SELECT * FROM memo_settings WHERE school_id=?',(sid,))
    if not cfg:raise ValueError('Configurez les paramètres des mémos.')
    from decimal import Decimal,InvalidOperation
    try:
        hours=Decimal(str(course['planned_minutes']))/Decimal('60')
        if not Decimal('0')<hours<=Decimal('10000'):raise ValueError()
        selected_rate=one('SELECT hourly_rate FROM memo_rates WHERE school_id=? AND class_id=? AND course_id=?',(sid,cid,course_id))
        if not selected_rate:selected_rate=one('SELECT hourly_rate FROM memo_rates WHERE school_id=? AND class_id=? AND course_id IS NULL',(sid,cid))
        rate=Decimal(str(selected_rate['hourly_rate'] if selected_rate else cfg['default_rate']))
        tax=Decimal(str(cfg['tax_rate']))
        if rate<0 or tax<0 or tax>100:raise ValueError()
    except (ValueError,InvalidOperation,TypeError):abort(400,'Valeurs financières invalides')
    from memo_documents import context_for_memo,build_docx,pdf_from_docx
    cfg_dict=dict(cfg)
    cfg_dict['date']=datetime.date.today().strftime('%d/%m/%Y')
    cfg_dict['reference']='MEMO-'+datetime.date.today().strftime('%Y%m%d')+'-'+secrets.token_hex(4).upper()
    ctx=context_for_memo(cfg_dict,teacher,course,clazz,hours,rate,tax)
    template=template if template is not None else one('SELECT content FROM memo_templates WHERE school_id=? AND active=1 ORDER BY id DESC LIMIT 1',(sid,))
    try:
        if logo is None:
            school_logo_data=one('SELECT logo FROM schools WHERE id=?',(sid,))
            logo=bytes(school_logo_data['logo']) if school_logo_data and school_logo_data['logo'] else None
        word=build_docx(ctx,bytes(template['content']) if template else None,logo=logo)
        pdf=pdf_from_docx(word)
    except Exception:
        app.logger.exception('Erreur de génération du mémo')
        raise RuntimeError('Le modèle Word ne peut pas être généré. Vérifiez ses variables.')
    previous=one('SELECT id FROM teacher_memos WHERE school_id=? AND class_id=? AND course_id=? AND teacher_id=? ORDER BY id DESC LIMIT 1',(sid,cid,course_id,teacher_id))
    if previous:
        mid=previous['id']
        execute("""UPDATE teacher_memos SET created_by=?,created_at=CURRENT_TIMESTAMP,reference=?,hours=?,rate=?,tax_rate=?,context_json=?,docx_blob=?,pdf_blob=?
                   WHERE id=? AND school_id=?""",(current_user()['id'],ctx['reference'],str(hours),str(rate),str(tax),json.dumps(ctx,ensure_ascii=False),word,pdf,mid,sid))
    else:
        mid=execute("""INSERT INTO teacher_memos(school_id,class_id,course_id,teacher_id,created_by,reference,hours,rate,tax_rate,context_json,docx_blob,pdf_blob)
          VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",(sid,cid,course_id,teacher_id,current_user()['id'],ctx['reference'],str(hours),str(rate),str(tax),json.dumps(ctx,ensure_ascii=False),word,pdf))
    audit('memo.created',str(mid))
    return mid

@app.post('/classes/<int:cid>/memos')
@roles('admin','administratif')
def memo_create(cid):
    sid=school_id()
    clazz=one("""SELECT cl.id,cl.name,y.label academic_year FROM classes cl JOIN years y ON y.id=cl.year_id
                WHERE cl.id=? AND cl.school_id=?""",(cid,sid))
    if not clazz:abort(404)
    course_id=request.form.get('course_id');teacher_id=request.form.get('teacher_id')
    course=one('SELECT id,name,planned_minutes,teacher_id FROM courses WHERE school_id=? AND class_id=? AND id=? AND teacher_id=?',(sid,cid,course_id,teacher_id))
    teacher=one("SELECT id,name FROM users WHERE id=? AND school_id=? AND role IN ('enseignant','admin')",(teacher_id,sid))
    if not course or not teacher:abort(403)
    try:
        _generate_memo_course(sid,cid,clazz,course,teacher)
    except (ValueError,RuntimeError) as exc:
        flash(str(exc),'error')
        return redirect(url_for('class_details',cid=cid,tab='teachers',teacher_id=teacher_id)+'#panel-teachers')
    flash('Mémo généré et enregistré.','success')
    return redirect(url_for('class_details',cid=cid,tab='teachers',teacher_id=teacher_id)+'#panel-teachers')

@app.post('/classes/<int:cid>/memos/all')
@roles('admin','administratif')
def memo_generate_all(cid):
    sid=school_id()
    clazz=one("""SELECT cl.id,cl.name,y.label academic_year FROM classes cl
      JOIN years y ON y.id=cl.year_id WHERE cl.id=? AND cl.school_id=?""",(cid,sid))
    if not clazz:abort(404)
    courses=allrows("""SELECT c.id,c.name,c.planned_minutes,c.teacher_id,u.name teacher_name
      FROM courses c JOIN users u ON u.id=c.teacher_id AND u.school_id=c.school_id
      WHERE c.school_id=? AND c.class_id=? AND u.role IN ('enseignant','admin')
      ORDER BY LOWER(u.name),u.id,LOWER(c.name),c.id""",(sid,cid))
    if not courses:
        flash('Aucun cours affecté à un enseignant dans cette classe.','error')
        return redirect(url_for('class_details',cid=cid,tab='teachers')+'#panel-teachers')
    cfg=one('SELECT * FROM memo_settings WHERE school_id=?',(sid,))
    if not cfg:
        flash('Configurez les paramètres des mémos avant de générer.','error')
        return redirect(url_for('memo_settings_page'))
    template=one('SELECT content FROM memo_templates WHERE school_id=? AND active=1 ORDER BY id DESC LIMIT 1',(sid,))
    image_row=one('SELECT logo FROM schools WHERE id=?',(sid,))
    logo=bytes(image_row['logo']) if image_row and image_row['logo'] else None
    try:
        for course in courses:
            teacher={'id':course['teacher_id'],'name':course['teacher_name']}
            _generate_memo_course(sid,cid,clazz,course,teacher,cfg=cfg,template=template,logo=logo)
        from pypdf import PdfWriter
        writer=PdfWriter()
        rows=allrows("""SELECT m.pdf_blob FROM teacher_memos m
          JOIN courses c ON c.id=m.course_id AND c.class_id=m.class_id AND c.school_id=m.school_id
          JOIN users u ON u.id=m.teacher_id AND u.school_id=m.school_id
          WHERE m.school_id=? AND m.class_id=?
          ORDER BY LOWER(u.name),u.id,LOWER(c.name),c.id""",(sid,cid))
        for memo in rows:writer.append(io.BytesIO(bytes(memo['pdf_blob'])))
        output=io.BytesIO();writer.write(output)
        pdf=output.getvalue()
        existing=one('SELECT id FROM class_memo_bundles WHERE school_id=? AND class_id=?',(sid,cid))
        if existing:
            execute('UPDATE class_memo_bundles SET pdf_blob=?,created_at=CURRENT_TIMESTAMP WHERE id=? AND school_id=?',
                    (pdf,existing['id'],sid))
        else:
            execute('INSERT INTO class_memo_bundles(school_id,class_id,pdf_blob) VALUES (?,?,?)',(sid,cid,pdf))
    except Exception:
        app.logger.exception('Échec génération groupée mémos classe %s',cid)
        flash('La génération groupée a échoué. Consultez les journaux serveur.','error')
        return redirect(url_for('class_details',cid=cid,tab='teachers')+'#panel-teachers')
    audit('memo.batch_generated',str(cid))
    flash(str(len(courses))+' mémo(s) généré(s) pour cette classe.','success')
    return redirect(url_for('class_details',cid=cid,tab='teachers')+'#panel-teachers')


@app.get('/classes/<int:cid>/memos/all.pdf')
@roles('admin','administratif')
def memo_download_all(cid):
    sid=school_id()
    clazz=one('SELECT id,name FROM classes WHERE id=? AND school_id=?',(cid,sid))
    if not clazz:abort(404)
    row=one('SELECT pdf_blob FROM class_memo_bundles WHERE class_id=? AND school_id=?',(cid,sid))
    if not row:abort(404)
    filename=secure_filename('Memos_'+clazz['name'])+'.pdf'
    return send_file(io.BytesIO(bytes(row['pdf_blob'])),mimetype='application/pdf',
                     as_attachment=request.args.get('view')!='1',download_name=filename)


@app.get('/documents/memos/<int:mid>/<kind>')
@roles('admin','administratif')
def memo_download(mid,kind):
    if kind not in ('pdf','docx'):abort(404)
    memo=one('''SELECT m.reference,m.pdf_blob,m.docx_blob,u.name teacher_name,c.name course_name,cl.name class_name
      FROM teacher_memos m JOIN users u ON u.id=m.teacher_id JOIN courses c ON c.id=m.course_id
      JOIN classes cl ON cl.id=m.class_id WHERE m.id=? AND m.school_id=?''',(mid,school_id()))
    if not memo:abort(404)
    inline=request.args.get('view')=='1' and kind=='pdf'
    return send_file(io.BytesIO(bytes(memo['pdf_blob'] if kind=='pdf' else memo['docx_blob'])),
      mimetype='application/pdf' if kind=='pdf' else 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
      as_attachment=not inline,download_name=secure_filename(memo['teacher_name']+'_'+memo['course_name']+'_'+memo['class_name'])+'.'+kind)

@app.post('/enroll')
@roles('admin','administratif')
def enroll():
    student=request.form.get('student_id');cl=request.form.get('class_id')
    if not has_school('classes',cl) or not one("SELECT id FROM users WHERE id=? AND school_id=? AND role='etudiant'",(student,school_id())):abort(403)
    writable_academic_class(cl,allow_draft=True)
    clazz=one('SELECT * FROM classes WHERE id=? AND school_id=?',(cl,school_id()))
    execute('INSERT OR IGNORE INTO enrollments(school_id,student_id,class_id,year_id) VALUES (?,?,?,?)',(school_id(),student,cl,clazz['year_id']))
    audit('student.enrolled',f'{student}:{cl}');flash('Inscription enregistrée.','success')
    return redirect(url_for('students'))

@app.post('/students/transfer')
@roles('admin','administratif')
def students_transfer():
    ids=request.form.getlist('enrollment_ids')
    class_id=request.form.get('class_id')
    dest=one('SELECT id,year_id FROM classes WHERE id=? AND school_id=?',(class_id,school_id()))
    if not dest or not ids or len(ids)>300 or any(not x.isdigit() for x in ids):abort(400)
    writable_academic_class(dest['id'],allow_draft=True)
    ids=list(dict.fromkeys(map(int,ids)))
    now=datetime.datetime.now(datetime.timezone.utc).isoformat()
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        q=','.join('?'*len(ids))
        rows=c.execute(f'SELECT id,student_id,class_id,year_id FROM enrollments WHERE school_id=? AND id IN ({q})',(school_id(),*ids)).fetchall()
        if len(rows)!=len(ids):abort(403)
        # Keep all historical enrollments for past years. Move only records in same academic year.
        if any(r['year_id']!=dest['year_id'] for r in rows):
            flash('Transfert annulé : choisissez une classe de la même année académique. Pour une nouvelle année, utilisez la promotion.','error')
            return redirect(url_for('students'))
        for row in rows:
            if row['class_id']==dest['id']:continue
            duplicate=c.execute('SELECT id FROM enrollments WHERE school_id=? AND student_id=? AND class_id=? AND year_id=?',(school_id(),row['student_id'],dest['id'],dest['year_id'])).fetchone()
            if duplicate:
                c.execute('DELETE FROM enrollments WHERE id=?',(row['id'],))
            else:
                c.execute('UPDATE enrollments SET class_id=? WHERE id=?',(dest['id'],row['id']))
            c.execute('INSERT INTO audit(school_id,user_id,action,details) VALUES (?,?,?,?)',(school_id(),current_user()['id'],'enrollment.transferred',f"{row['student_id']}:{row['class_id']}->{dest['id']}:{now}"))
    flash(f'{len(ids)} inscription(s) transférée(s).','success')
    return redirect(url_for('students'))

@app.route('/students')
@login_required
def students():
    u=current_user()
    if u['role'] not in ('admin','administratif','enseignant'):abort(403)
    sql="""SELECT e.id enrollment_id,u.name,u.matricule,c.name class_name,c.id class_id,y.id year_id,y.label
           FROM enrollments e JOIN users u ON u.id=e.student_id
           JOIN classes c ON c.id=e.class_id JOIN years y ON y.id=e.year_id
           WHERE e.school_id=?"""
    args=[school_id()]
    if u['role']=='enseignant':
        sql+=" AND EXISTS (SELECT 1 FROM courses co WHERE co.class_id=e.class_id AND co.school_id=e.school_id AND co.teacher_id=?)"
        args.append(u['id'])
    requested_class=request.args.get('class_id','')
    selected=selected_academic_year()
    requested_year=request.args.get('year_id','') or (str(selected['id']) if selected else '')
    if requested_class and requested_class.isdigit():
        sql+=' AND e.class_id=?';args.append(int(requested_class))
    if requested_year and requested_year.isdigit():
        sql+=' AND e.year_id=?';args.append(int(requested_year))
    sql+=' ORDER BY y.label DESC,c.name,u.name'
    entries=allrows(sql,args)
    class_choices=scoped('SELECT id,name,year_id FROM classes WHERE school_id=? ORDER BY name')
    if requested_year.isdigit():
        class_choices=[cl for cl in class_choices if str(cl['year_id'])==requested_year]
    year_choices=scoped('SELECT id,label,status FROM years WHERE school_id=? ORDER BY label DESC')
    if u['role']=='enseignant':
        class_choices=[c for c in class_choices if one('SELECT id FROM courses WHERE class_id=? AND school_id=? AND teacher_id=?',(c['id'],school_id(),u['id']))]
    return render_template('students.html',enrollments=entries,classes=class_choices,years=year_choices,can_edit=u['role'] in ('admin','administratif') and bool(selected and selected['status']!='archived' and requested_year==str(selected['id'])),chosen_class=requested_class,chosen_year=requested_year)

@app.get('/maquette')
@roles('etudiant')
def student_maquette():
    """Read-only academic curriculum, isolated to the student's own enrollments."""
    u=current_user()
    enrollment_rows=allrows("""SELECT DISTINCT cl.id class_id,cl.name class_name,
                              y.id year_id,y.label year_label,
                              f.name filiere_name
        FROM enrollments e
        JOIN classes cl ON cl.id=e.class_id AND cl.school_id=e.school_id
                        AND cl.year_id=e.year_id
        JOIN years y ON y.id=e.year_id AND y.school_id=e.school_id
        LEFT JOIN filieres f ON f.id=cl.filiere_id AND f.school_id=cl.school_id
        WHERE e.student_id=? AND e.school_id=? AND y.id=?
        ORDER BY y.label DESC,cl.name""",
        (u['id'],school_id(),(selected_academic_year() or {'id':-1})['id']))
    curricula=[]
    for enrollment in enrollment_rows:
        courses_rows=allrows("""SELECT c.id,c.name,c.code,c.coefficient,c.planned_minutes
            FROM courses c
            WHERE c.school_id=? AND c.class_id=?
            ORDER BY LOWER(c.name),c.id""",(school_id(),enrollment['class_id']))
        courses_data=[dict(id=c['id'],name=c['name'],code=c['code'],
                           coefficient=c['coefficient'],
                           hours=(c['planned_minutes'] or 0)/60)
                      for c in courses_rows]
        curricula.append(dict(class_name=enrollment['class_name'],
                              filiere_name=enrollment['filiere_name'],
                              year_label=enrollment['year_label'],
                              courses=courses_data,
                              total_hours=sum(c['hours'] for c in courses_data),
                              total_coefficients=sum(float(c['coefficient'] or 0) for c in courses_data)))
    return render_template('student_maquette.html',curricula=curricula)


def active_academic_year(sid=None):
    sid=school_id() if sid is None else sid
    return one("SELECT id,label,status FROM years WHERE school_id=? AND is_active=1 ORDER BY id DESC LIMIT 1",(sid,)) if sid else None


def selected_academic_year():
    sid=school_id()
    if not sid:return None
    key=f'academic_selected_year_{sid}'
    preferred=session.get(key)
    if preferred is not None:
        row=one('SELECT id,label,status FROM years WHERE school_id=? AND id=?',(sid,preferred))
        if row:return row
        session.pop(key,None)
    return active_academic_year(sid)


def writable_academic_class(class_id,allow_draft=False):
    item=one("""SELECT cl.id,cl.year_id,y.status FROM classes cl
                JOIN years y ON y.id=cl.year_id AND y.school_id=cl.school_id
                WHERE cl.school_id=? AND cl.id=?""",(school_id(),class_id))
    if not item:abort(404)
    if item['status']=='archived' or (item['status']=='draft' and not allow_draft):
        abort(403,'Année scolaire non modifiable')
    return item


@app.before_request
def protect_archived_academic_records():
    """Read-only archives even if a user POSTs directly to an old resource URL."""
    if request.method not in ('POST','PUT','PATCH','DELETE') or not request.endpoint:
        return
    u=current_user()
    if not u or not u['school_id'] or u['role']=='superadmin':return
    endpoint=request.endpoint
    args=request.view_args or {}
    class_id=None
    if endpoint in ('class_edit','memo_create','memo_generate_all'):
        class_id=args.get('cid')
    elif endpoint in ('course_edit','course_delete','assign_teacher',
                      'course_documents_upload','course_document_visibility','course_document_delete'):
        cid=args.get('cid')
        if cid:
            course=one('SELECT class_id FROM courses WHERE id=? AND school_id=?',(cid,school_id()))
            class_id=course['class_id'] if course else None
    elif endpoint in ('lesson_edit','declare','delete_lesson','hide_cancelled_lesson','cancel_lesson'):
        lid=args.get('lid')
        if lid:
            lesson=one("""SELECT c.class_id FROM lessons l JOIN courses c ON c.id=l.course_id
                         WHERE l.id=? AND l.school_id=?""",(lid,school_id()))
            class_id=lesson['class_id'] if lesson else None
    elif endpoint in ('assessment_edit','assessment_correction_edit','grade_entry'):
        aid=args.get('aid')
        if aid:
            assessment=one("""SELECT c.class_id FROM assessments a
                JOIN courses c ON c.id=a.course_id AND c.school_id=a.school_id
                WHERE a.id=? AND a.school_id=?""",(aid,school_id()))
            class_id=assessment['class_id'] if assessment else None
    elif endpoint=='school_bulletin_publish':
        class_id=request.form.get('class_id')
    elif endpoint=='periods':
        pid=request.form.get('period_id')
        period=one("""SELECT p.class_id FROM periods p
            WHERE p.id=? AND p.school_id=?""",(pid,school_id())) if pid else None
        class_id=period['class_id'] if period else None
    elif endpoint=='grades':
        aid=request.form.get('assessment_id')
        if aid:
            assessment=one("""SELECT c.class_id FROM assessments a JOIN courses c ON c.id=a.course_id
                WHERE a.id=? AND a.school_id=?""",(aid,school_id()))
            class_id=assessment['class_id'] if assessment else None
    if class_id:
        writable_academic_class(class_id,allow_draft=True)
    if endpoint=='lessons_bulk':
        ids=request.form.getlist('lesson_ids')
        if ids and len(ids)<=300 and all(v.isdigit() for v in ids):
            q=','.join('?' for _ in ids)
            lessons=allrows(f"""SELECT DISTINCT c.class_id FROM lessons l
                JOIN courses c ON c.id=l.course_id WHERE l.school_id=? AND l.id IN ({q})""",
                (school_id(),*ids))
            for cl in lessons:writable_academic_class(cl['class_id'],allow_draft=True)


# Academic years: non-destructive lifecycle migration, scoped to each institution.
with db() as c:
    if DB_ENGINE=='postgresql':
        existing={r['column_name'] for r in c.execute("""SELECT column_name FROM information_schema.columns
             WHERE table_schema=current_schema() AND table_name='years'""").fetchall()}
    else:
        existing={r['name'] for r in c.execute('PRAGMA table_info(years)').fetchall()}
    for column,typ in [('status',"TEXT NOT NULL DEFAULT 'active'"),
                       ('start_date','TEXT'),('end_date','TEXT'),('archived_at','TEXT')]:
        if column not in existing:c.execute(f'ALTER TABLE years ADD COLUMN {column} {typ}')
    c.execute("""UPDATE years SET status=CASE WHEN is_active=1 THEN 'active' ELSE 'archived' END
                 WHERE status NOT IN ('active','draft','archived')
                    OR (status='active' AND is_active=0)""")
    # Older institutions with several is_active=1 years retain just their latest as active.
    for school in c.execute('SELECT DISTINCT school_id FROM years WHERE is_active=1').fetchall():
        years=c.execute('SELECT id,status FROM years WHERE school_id=? AND is_active=1 ORDER BY id DESC',
                        (school['school_id'],)).fetchall()
        for previous in years[1:]:
            c.execute("UPDATE years SET is_active=0,status='archived' WHERE id=?",(previous['id'],))
    c.execute("""CREATE UNIQUE INDEX IF NOT EXISTS years_one_active_per_school
                 ON years(school_id) WHERE is_active=1""")
    pk='INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY' if DB_ENGINE=='postgresql' else 'INTEGER PRIMARY KEY'
    c.execute(f"""CREATE TABLE IF NOT EXISTS academic_year_class_copies(
        id {pk}, school_id INTEGER NOT NULL REFERENCES schools(id),
        source_class_id INTEGER NOT NULL REFERENCES classes(id),
        target_class_id INTEGER NOT NULL REFERENCES classes(id),
        source_year_id INTEGER NOT NULL REFERENCES years(id),
        target_year_id INTEGER NOT NULL REFERENCES years(id),
        UNIQUE(school_id,source_class_id,target_year_id),
        UNIQUE(school_id,target_class_id)
    )""")
    c.execute(f"""CREATE TABLE IF NOT EXISTS academic_year_promotions(
        id {pk},school_id INTEGER NOT NULL REFERENCES schools(id),
        student_id INTEGER NOT NULL REFERENCES users(id),
        source_year_id INTEGER NOT NULL REFERENCES years(id),
        target_year_id INTEGER NOT NULL REFERENCES years(id),
        source_class_id INTEGER REFERENCES classes(id),
        target_class_id INTEGER REFERENCES classes(id),
        decision TEXT NOT NULL,
        actor_id INTEGER NOT NULL REFERENCES users(id),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(school_id,student_id,source_year_id,target_year_id)
    )""")


@app.get('/academic-years/<int:year_id>/archive')
@roles('admin','administratif')
def academic_year_archive(year_id):
    """Consultation isolée des données pédagogiques d'une année archivée."""
    sid=school_id()
    year=one('SELECT id,label,status,start_date,end_date FROM years WHERE id=? AND school_id=?',(year_id,sid))
    if not year:abort(404)
    if year['status']!='archived':abort(404,'Cette année n’est pas archivée')
    classes=allrows("""
        SELECT cl.id,cl.name,cl.cycle,cl.filiere_id,f.name filiere_name,
            (SELECT COUNT(*) FROM enrollments e WHERE e.school_id=cl.school_id
             AND e.class_id=cl.id AND e.year_id=cl.year_id) students_count,
            (SELECT COUNT(*) FROM courses co WHERE co.school_id=cl.school_id
             AND co.class_id=cl.id) courses_count
        FROM classes cl LEFT JOIN filieres f ON f.id=cl.filiere_id AND f.school_id=cl.school_id
        WHERE cl.school_id=? AND cl.year_id=? ORDER BY f.name,cl.name
    """,(sid,year_id))
    courses=allrows("""
        SELECT co.id,co.name,co.code,cl.name class_name,cl.id class_id,
               u.name teacher_name,co.planned_minutes,co.coefficient
        FROM courses co JOIN classes cl ON cl.id=co.class_id AND cl.school_id=co.school_id
        LEFT JOIN users u ON u.id=co.teacher_id AND u.school_id=co.school_id
        WHERE co.school_id=? AND cl.year_id=? ORDER BY cl.name,co.name
    """,(sid,year_id))
    students=allrows("""
        SELECT DISTINCT u.id,u.name,u.matricule,cl.name class_name,cl.id class_id,
               e.status enrollment_status
        FROM enrollments e JOIN users u ON u.id=e.student_id AND u.school_id=e.school_id
        JOIN classes cl ON cl.id=e.class_id AND cl.school_id=e.school_id AND cl.year_id=e.year_id
        WHERE e.school_id=? AND e.year_id=? ORDER BY cl.name,u.name
    """,(sid,year_id))
    teachers=allrows("""
        SELECT DISTINCT u.id,u.name
        FROM courses co JOIN classes cl ON cl.id=co.class_id AND cl.school_id=co.school_id
        JOIN users u ON u.id=co.teacher_id AND u.school_id=co.school_id
        WHERE co.school_id=? AND cl.year_id=?
        ORDER BY u.name
    """,(sid,year_id))
    assessments=allrows("""
        SELECT a.id,a.title,a.kind,a.due_date,co.name course_name,cl.name class_name
        FROM assessments a JOIN courses co ON co.id=a.course_id AND co.school_id=a.school_id
        JOIN classes cl ON cl.id=co.class_id AND cl.school_id=co.school_id
        WHERE a.school_id=? AND cl.year_id=? ORDER BY cl.name,co.name,a.id
    """,(sid,year_id))
    grades=allrows("""
        SELECT g.id,g.value,g.comment,u.name student_name,a.title assessment_title,
               co.name course_name,cl.name class_name
        FROM grades g JOIN assessments a ON a.id=g.assessment_id
        JOIN courses co ON co.id=a.course_id AND co.school_id=a.school_id
        JOIN classes cl ON cl.id=co.class_id AND cl.school_id=co.school_id
        JOIN users u ON u.id=g.student_id AND u.school_id=co.school_id
        JOIN enrollments e ON e.student_id=g.student_id AND e.school_id=co.school_id
                          AND e.class_id=cl.id AND e.year_id=cl.year_id
        WHERE co.school_id=? AND cl.year_id=?
        ORDER BY cl.name,u.name,a.id
    """,(sid,year_id))
    return render_template('academic_year_archive.html',year=year,classes=classes,
                           courses=courses,students=students,teachers=teachers,
                           assessments=assessments,grades=grades)


@app.get('/academic-years')
@roles('admin','administratif')
def academic_years():
    sid=school_id()
    years=allrows('SELECT * FROM years WHERE school_id=? ORDER BY label DESC,id DESC',(sid,))
    current=active_academic_year()
    classes=allrows("""SELECT cl.id,cl.name,cl.year_id,cl.filiere_id,f.name filiere_name,
                 (SELECT COUNT(*) FROM courses co WHERE co.class_id=cl.id AND co.school_id=cl.school_id) course_count,
                 (SELECT COUNT(*) FROM enrollments e WHERE e.class_id=cl.id AND e.school_id=cl.school_id) student_count
                 FROM classes cl LEFT JOIN filieres f ON f.id=cl.filiere_id AND f.school_id=cl.school_id
                 WHERE cl.school_id=? ORDER BY LOWER(f.name),LOWER(cl.name)""",(sid,))
    students=allrows("""SELECT e.student_id,u.name student_name,e.class_id,e.year_id
                    FROM enrollments e JOIN users u ON u.id=e.student_id AND u.school_id=e.school_id
                    WHERE e.school_id=? ORDER BY LOWER(u.name),e.id""",(sid,))
    status_by_year={year['id']:year['status'] for year in years}
    source_classes=[cl for cl in classes if status_by_year.get(cl['year_id']) in ('active','archived')]
    return render_template('academic_years.html',years=years,active=current,classes=classes,
                           source_classes=source_classes,enrollments=students,
                           can_edit=current_user()['role']=='admin')


@app.post('/academic-years/select')
@roles('admin','administratif','enseignant','etudiant','parent')
def academic_year_select():
    value=request.form.get('year_id','')
    if not value.isdigit():abort(400,'Année invalide')
    row=one('SELECT id,status FROM years WHERE school_id=? AND id=?',(school_id(),int(value)))
    if not row:abort(403)
    if current_user()['role'] in ('etudiant','parent') and row['status']=='draft':
        abort(403,'La prochaine année scolaire n’est pas encore ouverte aux étudiants')
    key=f'academic_selected_year_{school_id()}'
    active=active_academic_year()
    if active and active['id']==row['id']:
        session.pop(key,None)  # Follow future activations automatically.
    else:
        session[key]=row['id']
    destination=request.form.get('return_to','')
    parsed=urlsplit(destination)
    if (destination.startswith('/') and not destination.startswith('//') and
            '\\' not in destination and not parsed.netloc and not parsed.scheme):
        return redirect(destination)
    return redirect(url_for('dashboard'))


@app.post('/academic-years/create')
@roles('admin')
def academic_year_create():
    label=request.form.get('label','').strip()
    match=re.fullmatch(r'(20\d\d)-(20\d\d)',label)
    if not match or int(match.group(2))!=int(match.group(1))+1:abort(400,'Libellé au format 2027-2028')
    start=request.form.get('start_date','').strip() or None
    end=request.form.get('end_date','').strip() or None
    try:
        if start:datetime.date.fromisoformat(start)
        if end:datetime.date.fromisoformat(end)
    except ValueError:abort(400,'Dates invalides')
    if start and end and start>=end:abort(400,'Dates dans le mauvais ordre')
    with db() as c:
        if c.execute('SELECT id FROM years WHERE school_id=? AND label=?',(school_id(),label)).fetchone():
            flash('Cette année scolaire existe déjà.','error')
            return redirect(url_for('academic_years'))
        c.execute("""INSERT INTO years(school_id,label,is_active,status,start_date,end_date)
                     VALUES (?,?,0,'draft',?,?)""",(school_id(),label,start,end))
    audit('academic_year.created',label)
    flash(f'Année {label} créée en préparation.','success')
    return redirect(url_for('academic_years'))


@app.post('/academic-years/<int:target_id>/copy')
@roles('admin')
def academic_year_copy(target_id):
    sid=school_id()
    try:source_id=int(request.form.get('source_year_id',''))
    except ValueError:abort(400)
    if source_id==target_id:abort(400)
    include_teachers=request.form.get('include_teachers')=='1'
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        source=c.execute('SELECT id,status FROM years WHERE id=? AND school_id=?',(source_id,sid)).fetchone()
        target=c.execute('SELECT id,status FROM years WHERE id=? AND school_id=?',(target_id,sid)).fetchone()
        if not source or source['status']=='draft' or not target or target['status']!='draft':
            abort(403,'L’année source doit être en cours ou archivée ; la cible doit être en préparation')
        originals=c.execute("""SELECT * FROM classes WHERE school_id=? AND year_id=?
                              ORDER BY id""",(sid,source_id)).fetchall()
        copied=0
        for old in originals:
            existing=c.execute("""SELECT target_class_id FROM academic_year_class_copies
                WHERE school_id=? AND source_class_id=? AND target_year_id=?""",
                (sid,old['id'],target_id)).fetchone()
            if existing:continue
            duplicate=c.execute("""SELECT id FROM classes WHERE school_id=? AND year_id=?
                AND name=? AND filiere_id=?""",
                (sid,target_id,old['name'],old['filiere_id'])).fetchone()
            if duplicate:
                new_class_id=duplicate['id']
            else:
                new_class_id=c.execute("""INSERT INTO classes
                    (school_id,year_id,campus_id,name,cycle,parents_enabled,filiere_id,video_url)
                    VALUES (?,?,?,?,?,?,?,?)""",
                    (sid,target_id,old['campus_id'],old['name'],old['cycle'],
                     old['parents_enabled'],old['filiere_id'],old['video_url'])).lastrowid
                period_name='Trimestre 1' if old['cycle']=='trimestre' else 'Semestre 1'
                c.execute('INSERT INTO periods(school_id,class_id,name) VALUES (?,?,?)',
                          (sid,new_class_id,period_name))
            c.execute("""INSERT INTO academic_year_class_copies
                (school_id,source_class_id,target_class_id,source_year_id,target_year_id)
                VALUES (?,?,?,?,?)""",(sid,old['id'],new_class_id,source_id,target_id))
            old_courses=c.execute("""SELECT * FROM courses WHERE school_id=? AND class_id=?""",
                                  (sid,old['id'])).fetchall()
            for course in old_courses:
                if c.execute('SELECT id FROM courses WHERE school_id=? AND class_id=? AND code=? AND name=?',
                             (sid,new_class_id,course['code'],course['name'])).fetchone():continue
                teacher=course['teacher_id'] if include_teachers else None
                course_id=c.execute("""INSERT INTO courses
                    (school_id,class_id,name,code,planned_minutes,teacher_id,coefficient)
                    VALUES (?,?,?,?,?,?,?)""",
                    (sid,new_class_id,course['name'],course['code'],course['planned_minutes'],
                     teacher,course['coefficient'])).lastrowid
                if teacher:
                    c.execute('INSERT INTO teacher_history(course_id,teacher_id,date_start) VALUES (?,?,?)',
                              (course_id,teacher,datetime.date.today().isoformat()))
            copied+=1
    audit('academic_year.copied',f'{source_id}->{target_id};classes={copied}')
    flash(f'{copied} classe(s) et leurs cours reconduits. Aucune séance, note ou évaluation n’a été copiée.','success')
    return redirect(url_for('academic_years'))


@app.post('/academic-years/<int:target_id>/promote')
@roles('admin')
def academic_year_promote(target_id):
    sid=school_id()
    try:
        source_class_id=int(request.form.get('source_class_id',''))
        student_ids=list(dict.fromkeys(int(i) for i in request.form.getlist('student_ids')))
        target_class_id=int(request.form.get('target_class_id','0'))
    except ValueError:abort(400,'Sélection invalide')
    decision=request.form.get('decision','')
    if decision not in ('promoted','repeat','graduated','exit') or not student_ids or len(student_ids)>250:
        abort(400,'Choisissez des étudiants et une décision')
    if decision in ('promoted','repeat') and not target_class_id:abort(400,'Choisissez une classe de destination')
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        source=c.execute('SELECT id,year_id FROM classes WHERE school_id=? AND id=?',
                         (sid,source_class_id)).fetchone()
        year=c.execute('SELECT id,status FROM years WHERE school_id=? AND id=?',(sid,target_id)).fetchone()
        if not source or not year or year['status']!='draft' or source['year_id']==target_id:abort(403)
        source_year=c.execute('SELECT status FROM years WHERE id=? AND school_id=?',
                              (source['year_id'],sid)).fetchone()
        if not source_year or source_year['status']=='draft':abort(403,'Une année en préparation ne peut servir de source')
        if decision in ('promoted','repeat'):
            target=c.execute('SELECT id FROM classes WHERE school_id=? AND id=? AND year_id=?',
                             (sid,target_class_id,target_id)).fetchone()
            if not target:abort(403)
        else:target_class_id=None
        placeholders=','.join('?' for _ in student_ids)
        matches=c.execute(f"""SELECT DISTINCT e.student_id FROM enrollments e
            JOIN users u ON u.id=e.student_id AND u.school_id=e.school_id AND u.role='etudiant'
            WHERE e.school_id=? AND e.year_id=? AND e.class_id=?
              AND e.student_id IN ({placeholders})""",
            (sid,source['year_id'],source_class_id,*student_ids)).fetchall()
        if len(matches)!=len(student_ids):abort(403,'Étudiant hors de cette classe')
        for student_id in student_ids:
            existing=c.execute("""SELECT id FROM academic_year_promotions
                WHERE school_id=? AND student_id=? AND source_year_id=? AND target_year_id=?""",
                (sid,student_id,source['year_id'],target_id)).fetchone()
            if existing:abort(400,'Un étudiant a déjà une décision pour cette rentrée')
            if c.execute("""SELECT id FROM enrollments WHERE school_id=? AND student_id=? AND year_id=?""",
                         (sid,student_id,target_id)).fetchone():
                abort(400,'Un étudiant a déjà une inscription pour cette année')
        for student_id in student_ids:
            if target_class_id is not None:
                c.execute("""INSERT INTO enrollments(school_id,student_id,class_id,year_id,status)
                    VALUES (?,?,?,?,'inscrit')""",(sid,student_id,target_class_id,target_id))
            c.execute("""INSERT INTO academic_year_promotions
                (school_id,student_id,source_year_id,target_year_id,source_class_id,target_class_id,decision,actor_id)
                VALUES (?,?,?,?,?,?,?,?)""",
                (sid,student_id,source['year_id'],target_id,source_class_id,
                 target_class_id,decision,current_user()['id']))
    audit('academic_year.promotions',f'year={target_id};count={len(student_ids)};decision={decision}')
    flash(f'{len(student_ids)} décision(s) de passage enregistrée(s).','success')
    return redirect(url_for('academic_years'))


@app.post('/academic-years/<int:target_id>/activate')
@roles('admin')
def academic_year_activate(target_id):
    sid=school_id()
    if request.form.get('confirm')!='ACTIVER':abort(400,'Confirmation obligatoire')
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        target=c.execute('SELECT id,label,status FROM years WHERE school_id=? AND id=?',(sid,target_id)).fetchone()
        if not target or target['status']!='draft':abort(403,'Cette année n’est pas en préparation')
        ready=c.execute('SELECT COUNT(*) AS total FROM classes WHERE school_id=? AND year_id=?',
                        (sid,target_id)).fetchone()['total']
        if ready<1:abort(400,'Créez ou reconduisez au moins une classe avant d’activer la rentrée')
        previous=c.execute("SELECT id FROM years WHERE school_id=? AND is_active=1",(sid,)).fetchone()
        c.execute("UPDATE years SET is_active=0,status='archived',archived_at=CURRENT_TIMESTAMP WHERE school_id=? AND is_active=1",(sid,))
        c.execute("UPDATE years SET is_active=1,status='active',archived_at=NULL WHERE school_id=? AND id=?",(sid,target_id))
    session.pop(f'academic_selected_year_{sid}',None)
    audit('academic_year.activated',f'{target_id};previous={previous["id"] if previous else "none"}')
    flash('La nouvelle année est active. L’ancienne année reste consultable dans les archives.','success')
    return redirect(url_for('academic_years'))


@app.post('/academic-years/<int:target_id>/copy-documents')
@roles('admin')
def academic_year_copy_documents(target_id):
    """Optionally duplicate published pedagogical files into the prepared academic year."""
    import shutil
    sid=school_id()
    created=[]
    try:
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            year=c.execute('SELECT status FROM years WHERE id=? AND school_id=?',
                           (target_id,sid)).fetchone()
            if not year or year['status']!='draft':abort(403)
            docs=c.execute("""SELECT d.*,target_course.id new_course_id
                FROM academic_year_class_copies m
                JOIN courses old_course ON old_course.class_id=m.source_class_id
                                     AND old_course.school_id=m.school_id
                JOIN courses target_course ON target_course.class_id=m.target_class_id
                    AND target_course.school_id=m.school_id AND target_course.name=old_course.name
                    AND target_course.code=old_course.code
                JOIN course_documents d ON d.course_id=old_course.id AND d.school_id=m.school_id
                WHERE m.school_id=? AND m.target_year_id=? AND d.published=1
                  AND (d.publish_at IS NULL OR d.publish_at<=?)
                  AND NOT EXISTS(SELECT 1 FROM academic_year_document_copies cp
                      WHERE cp.school_id=d.school_id AND cp.source_document_id=d.id
                      AND cp.target_year_id=?)""",
                (sid,target_id,doc_utc_now(),target_id)).fetchall()
            used=c.execute('SELECT COALESCE(SUM(bytes_size),0) total FROM course_documents WHERE school_id=?',
                           (sid,)).fetchone()['total']
            limit_row=c.execute('SELECT quota_bytes FROM school_document_limits WHERE school_id=?',
                                (sid,)).fetchone()
            limit=int(limit_row['quota_bytes']) if limit_row else DOC_DEFAULT_QUOTA
            if int(used or 0)+sum(d['bytes_size'] for d in docs)>limit:
                abort(400,'Quota insuffisant pour recopier les documents')
            for d in docs:
                source=doc_path(sid,d['stored_name'])
                if not source.is_file():abort(400,'Un document source est introuvable. Aucun transfert effectué.')
                new_name=secrets.token_hex(16)
                dest=doc_path(sid,new_name)
                dest.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(source,dest)
                created.append(dest)
                new_id=c.execute("""INSERT INTO course_documents
                   (school_id,course_id,uploader_id,filename,stored_name,title,description,
                    category,mime_type,bytes_size,published,publish_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,1,?)""",
                   (sid,d['new_course_id'],d['uploader_id'],d['filename'],new_name,
                    d['title'],d['description'],d['category'],d['mime_type'],d['bytes_size'],
                    doc_utc_now())).lastrowid
                c.execute("""INSERT INTO academic_year_document_copies
                  (school_id,source_document_id,target_document_id,target_year_id)
                  VALUES (?,?,?,?)""",(sid,d['id'],new_id,target_id))
    except Exception:
        for dest in created:dest.unlink(missing_ok=True)
        raise
    audit('academic_year.documents_copied',f'{target_id};count={len(created)}')
    flash(f'{len(created)} support(s) pédagogique(s) reconduit(s).','success')
    return redirect(url_for('academic_years'))


# Documents pedagogiques: one private storage namespace and quota per school.
# Cross-engine DDL: PostgreSQL uses IDENTITY, SQLite uses INTEGER PRIMARY KEY.
with db() as c:
    doc_pk = ('INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY'
              if DB_ENGINE == 'postgresql' else 'INTEGER PRIMARY KEY')
    c.execute(f"""CREATE TABLE IF NOT EXISTS course_documents (
        id {doc_pk},
        school_id INTEGER NOT NULL REFERENCES schools(id),
        course_id INTEGER NOT NULL REFERENCES courses(id),
        uploader_id INTEGER NOT NULL REFERENCES users(id),
        filename TEXT NOT NULL,
        stored_name TEXT NOT NULL,
        title TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL,
        mime_type TEXT NOT NULL,
        bytes_size INTEGER NOT NULL,
        published INTEGER NOT NULL DEFAULT 0,
        publish_at TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    # Upgrade databases created during earlier preview deployments.
    if DB_ENGINE=='postgresql':
        column=c.execute("""SELECT column_name FROM information_schema.columns
            WHERE table_schema=current_schema() AND table_name='course_documents'
              AND column_name='publish_at'""").fetchone()
        if not column:c.execute('ALTER TABLE course_documents ADD COLUMN publish_at TEXT')
    else:
        columns={column['name'] for column in c.execute('PRAGMA table_info(course_documents)').fetchall()}
        if 'publish_at' not in columns:c.execute('ALTER TABLE course_documents ADD COLUMN publish_at TEXT')
    # Files published by an earlier preview remain visible after this upgrade.
    c.execute("""UPDATE course_documents SET publish_at='1970-01-01T00:00:00'
                 WHERE published=1 AND publish_at IS NULL""")
    c.execute("""CREATE INDEX IF NOT EXISTS idx_course_documents_course
        ON course_documents(school_id,course_id,published)""")
    c.execute("""CREATE TABLE IF NOT EXISTS school_document_limits (
        school_id INTEGER PRIMARY KEY REFERENCES schools(id),
        quota_bytes BIGINT NOT NULL DEFAULT 1073741824
    )""")
    if DB_ENGINE=='postgresql':
        quota_column=c.execute("""SELECT data_type FROM information_schema.columns
            WHERE table_schema=current_schema() AND table_name='school_document_limits'
              AND column_name='quota_bytes'""").fetchone()
        if quota_column and quota_column['data_type']!='bigint':
            c.execute('ALTER TABLE school_document_limits ALTER COLUMN quota_bytes TYPE BIGINT')


# Private teaching resources. Never expose UPLOAD_DIR through Flask static routes.
# Track optional reuse of existing teaching documents across school years.
with db() as c:
    doc_copy_pk='INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY' if DB_ENGINE=='postgresql' else 'INTEGER PRIMARY KEY'
    c.execute(f"""CREATE TABLE IF NOT EXISTS academic_year_document_copies(
        id {doc_copy_pk},
        school_id INTEGER NOT NULL REFERENCES schools(id),
        source_document_id INTEGER NOT NULL REFERENCES course_documents(id) ON DELETE CASCADE,
        target_document_id INTEGER NOT NULL REFERENCES course_documents(id) ON DELETE CASCADE,
        target_year_id INTEGER NOT NULL REFERENCES years(id),
        UNIQUE(school_id,source_document_id,target_year_id)
    )""")


DOC_CATEGORIES = ('Support de cours','Travaux pratiques','Exercices','Corrigés','Autres documents')
DOC_EXTENSIONS = {
    '.pdf':'application/pdf', '.docx':'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    '.pptx':'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    '.xlsx':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    '.csv':'text/csv', '.jpg':'image/jpeg', '.jpeg':'image/jpeg',
    '.png':'image/png', '.zip':'application/zip',
}
DOC_MAX_FILE_BYTES = 25*1024*1024
DOC_DEFAULT_QUOTA = 1024*1024*1024

def doc_utc_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')


def doc_publish_time(value):
    if not value:return doc_utc_now()
    try:
        date=datetime.datetime.fromisoformat(value)
        if date.tzinfo is not None:raise ValueError()
        return date.replace(tzinfo=ZoneInfo('Africa/Abidjan')).astimezone(
            datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')
    except ValueError:abort(400,'Date de publication invalide')

DOC_ROOT = UPLOAD_DIR / 'course_documents'


def course_doc_access(cid,write=False):
    u=current_user()
    if not u or not u['school_id']:abort(403)
    course=one("""SELECT c.id,c.name,c.code,c.class_id,c.teacher_id,
                       cl.name class_name,f.name filiere_name,y.label year_label
                FROM courses c JOIN classes cl ON cl.id=c.class_id AND cl.school_id=c.school_id
                JOIN years y ON y.id=cl.year_id AND y.school_id=cl.school_id
                LEFT JOIN filieres f ON f.id=cl.filiere_id AND f.school_id=cl.school_id
                WHERE c.id=? AND c.school_id=?""",(cid,school_id()))
    if not course:abort(404)
    role=u['role']
    if role in ('admin','administratif'):
        if write and role!='admin':abort(403)
    elif role=='enseignant':
        if course['teacher_id']!=u['id']:abort(403)
    elif role=='etudiant' and not write:
        if not one("""SELECT e.student_id FROM enrollments e JOIN classes cl
                     ON cl.id=e.class_id AND cl.school_id=e.school_id AND cl.year_id=e.year_id
                     WHERE e.school_id=? AND e.student_id=? AND e.class_id=?""",
                   (school_id(),u['id'],course['class_id'])):abort(403)
    else:abort(403)
    return course


def doc_path(sid,stored_name):
    # Only the generated random UUID is trusted for filesystem access.
    if not re.fullmatch(r'[0-9a-f]{32}',stored_name):abort(404)
    return DOC_ROOT / str(sid) / stored_name


def doc_quota(sid):
    row=one('SELECT quota_bytes FROM school_document_limits WHERE school_id=?',(sid,))
    return int(row['quota_bytes']) if row else DOC_DEFAULT_QUOTA


def document_record(did,allow_draft=False):
    row=one('SELECT * FROM course_documents WHERE id=? AND school_id=?',(did,school_id()))
    if not row:abort(404)
    course_doc_access(row['course_id'])
    role=current_user()['role']
    if (not row['published'] or (row['publish_at'] and row['publish_at']>doc_utc_now())) and not (
        role=='admin' or (role=='enseignant' and
                          one('SELECT id FROM courses WHERE school_id=? AND id=? AND teacher_id=?',
                              (school_id(),row['course_id'],current_user()['id'])))):
        abort(404)
    return row


@app.get('/course-documents')
@roles('admin','administratif','enseignant','etudiant')
def course_documents_index():
    u=current_user()
    sql="""SELECT c.id,c.name,c.code,c.class_id,cl.name class_name,f.name filiere_name,
          (SELECT COUNT(*) FROM course_documents d WHERE d.school_id=c.school_id
           AND d.course_id=c.id AND (?=1 OR (d.published=1 AND (d.publish_at IS NULL OR d.publish_at<=?)))) documents_count
          FROM courses c
          JOIN classes cl ON cl.id=c.class_id AND cl.school_id=c.school_id
          LEFT JOIN filieres f ON f.id=cl.filiere_id AND f.school_id=cl.school_id
          WHERE c.school_id=?"""
    privileged=u['role'] in ('admin','enseignant')
    args=[int(privileged),doc_utc_now(),school_id()]
    if u['role']=='enseignant':
        sql+=' AND c.teacher_id=?';args.append(u['id'])
    elif u['role']=='etudiant':
        sql+=' AND EXISTS (SELECT 1 FROM enrollments e WHERE e.school_id=c.school_id AND e.class_id=c.class_id AND e.student_id=? AND e.year_id=cl.year_id)'
        args.append(u['id'])
    selected=selected_academic_year()
    if selected:
        sql+=' AND cl.year_id=?'
        args.append(selected['id'])
    sql+=' ORDER BY LOWER(f.name),LOWER(cl.name),LOWER(c.name)'
    courses=allrows(sql,args)
    quota=doc_quota(school_id()) if u['role']=='admin' else 0
    used=one('SELECT COALESCE(SUM(bytes_size),0) total FROM course_documents WHERE school_id=?',
             (school_id(),))['total'] if u['role']=='admin' else 0
    return render_template('course_documents_index.html',courses=courses,
                           school_quota_mb=round(quota/1048576),
                           school_used_mb=round(int(used or 0)/1048576,1))


@app.get('/courses/<int:cid>/documents')
@roles('admin','administratif','enseignant','etudiant')
def course_documents(cid):
    course=course_doc_access(cid)
    u=current_user()
    can_manage=u['role']=='admin' or (u['role']=='enseignant' and course['teacher_id']==u['id'])
    sql="""SELECT d.*,u.name uploader_name FROM course_documents d
           JOIN users u ON u.id=d.uploader_id
           WHERE d.school_id=? AND d.course_id=?"""
    args=[school_id(),cid]
    if not can_manage:
        sql+=' AND d.published=1 AND d.publish_at<=?'
        args.append(doc_utc_now())
    sql+=' ORDER BY d.created_at DESC,d.id DESC'
    docs=allrows(sql,args)
    quota=doc_quota(school_id())
    used=one('SELECT COALESCE(SUM(bytes_size),0) total FROM course_documents WHERE school_id=?',(school_id(),))['total']
    return render_template('course_documents.html',course=course,documents=docs,
                           can_manage=can_manage,categories=DOC_CATEGORIES,
                           quota_bytes=quota,used_bytes=int(used or 0),max_file_mb=25,
                           current_publish_time=doc_utc_now(),
                           school_admin=u['role']=='admin')


@app.post('/courses/<int:cid>/documents/upload')
@roles('admin','enseignant')
def course_documents_upload(cid):
    course=writable_academic_class(course_doc_access(cid,write=True)['class_id'],allow_draft=True)
    files=[f for f in request.files.getlist('files') if f.filename]
    if not files or len(files)>4:
        flash('Choisissez entre 1 et 4 fichiers par dépôt.','error')
        return redirect(url_for('course_documents',cid=cid))
    category=request.form.get('category','')
    description=request.form.get('description','').strip()
    title=request.form.get('title','').strip()
    published=int(request.form.get('published')=='1')
    publish_at=doc_publish_time(request.form.get('publish_at','').strip()) if published else None
    if category not in DOC_CATEGORIES or len(description)>1500 or len(title)>180:
        abort(400,'Catégorie, titre ou description invalide')
    if title and len(files)>1:
        flash('Le titre personnalisé est réservé au dépôt d’un seul fichier.','error')
        return redirect(url_for('course_documents',cid=cid))
    sid=school_id()
    stored=[]
    created_paths=[]
    try:
        for file in files:
            raw_filename=file.filename.replace('\\','/').split('/')[-1].strip()
            extension=os.path.splitext(raw_filename)[1].lower()
            if (extension not in DOC_EXTENSIONS or not raw_filename or len(raw_filename)>200
                    or any(ord(char)<32 for char in raw_filename)):
                raise ValueError('Format non autorisé ou nom de fichier invalide.')
            random_name=secrets.token_hex(16)
            dest=doc_path(sid,random_name)
            dest.parent.mkdir(parents=True,exist_ok=True)
            created_paths.append(dest)
            size=0
            with dest.open('xb') as handle:
                while True:
                    block=file.stream.read(1024*1024)
                    if not block:break
                    size+=len(block)
                    if size>DOC_MAX_FILE_BYTES:raise ValueError('Un document dépasse la limite de 25 Mo.')
                    handle.write(block)
            stored.append((dest,random_name,raw_filename,size,extension))
            if size==0:raise ValueError('Un fichier est vide.')
            # Reject obvious extension spoofing and malformed preview files.
            with dest.open('rb') as handle:signature=handle.read(8)
            if (extension=='.pdf' and not signature.startswith(b'%PDF-')) or (
                extension in ('.png',) and signature!=b'\x89PNG\r\n\x1a\n') or (
                extension in ('.jpg','.jpeg') and not signature.startswith(b'\xff\xd8\xff')) or (
                extension in ('.zip','.docx','.pptx','.xlsx') and not signature.startswith(b'PK')):
                raise ValueError('Le contenu du fichier ne correspond pas à son format.')
        with db() as conn:
            if DB_ENGINE=='sqlite':conn.execute('BEGIN IMMEDIATE')
            else:conn.execute('SELECT id FROM schools WHERE id=? FOR UPDATE',(sid,))
            usage=conn.execute('SELECT COALESCE(SUM(bytes_size),0) total FROM course_documents WHERE school_id=?',(sid,)).fetchone()['total']
            setting=conn.execute('SELECT quota_bytes FROM school_document_limits WHERE school_id=?',(sid,)).fetchone()
            limit=int(setting['quota_bytes']) if setting else DOC_DEFAULT_QUOTA
            if int(usage or 0)+sum(item[3] for item in stored)>limit:
                raise ValueError('Quota de stockage de cet établissement dépassé.')
            # Confirm both authorisation and course still exist under the lock.
            active=conn.execute('SELECT teacher_id FROM courses WHERE id=? AND school_id=?',(cid,sid)).fetchone()
            if not active or (current_user()['role']=='enseignant' and active['teacher_id']!=current_user()['id']):
                abort(403)
            for dest,random_name,filename,size,ext in stored:
                display_title=title if title else os.path.splitext(filename)[0][:180]
                conn.execute("""INSERT INTO course_documents
                   (school_id,course_id,uploader_id,filename,stored_name,title,description,category,mime_type,bytes_size,published,publish_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (sid,cid,current_user()['id'],filename,random_name,display_title,description,
                    category,DOC_EXTENSIONS[ext],size,published,publish_at))
    except ValueError as exc:
        for dest in created_paths:dest.unlink(missing_ok=True)
        flash(str(exc),'error')
        return redirect(url_for('course_documents',cid=cid))
    except Exception:
        for dest in created_paths:dest.unlink(missing_ok=True)
        raise
    audit('course.documents.uploaded',f'course={cid},count={len(stored)},published={published}')
    flash(f'{len(stored)} document(s) ajouté(s). '+('Publié(s) pour les étudiants.' if published else 'Conservé(s) en brouillon.'),'success')
    return redirect(url_for('course_documents',cid=cid))


@app.post('/courses/<int:cid>/documents/<int:did>/visibility')
@roles('admin','enseignant')
def course_document_visibility(cid,did):
    course_doc_access(cid,write=True)
    row=one('SELECT id FROM course_documents WHERE id=? AND course_id=? AND school_id=?',(did,cid,school_id()))
    if not row:abort(404)
    visible=request.form.get('published')=='1'
    execute('UPDATE course_documents SET published=?,publish_at=? WHERE id=? AND school_id=? AND course_id=?',
            (int(visible),doc_utc_now() if visible else None,did,school_id(),cid))
    audit('course.documents.published' if visible else 'course.documents.unpublished',str(did))
    flash('Visibilité mise à jour.','success')
    return redirect(url_for('course_documents',cid=cid))


@app.post('/courses/<int:cid>/documents/<int:did>/delete')
@roles('admin','enseignant')
def course_document_delete(cid,did):
    course_doc_access(cid,write=True)
    sid=school_id()
    with db() as conn:
        item=conn.execute('SELECT id,stored_name,uploader_id FROM course_documents WHERE id=? AND school_id=? AND course_id=?',
                          (did,sid,cid)).fetchone()
        if not item:abort(404)
        if current_user()['role']!='admin' and item['uploader_id']!=current_user()['id']:
            abort(403,'Vous ne pouvez supprimer que vos propres documents.')
        conn.execute('DELETE FROM course_documents WHERE id=? AND school_id=? AND course_id=?',(did,sid,cid))
    doc_path(sid,item['stored_name']).unlink(missing_ok=True)
    audit('course.documents.deleted',str(did))
    flash('Document supprimé.','success')
    return redirect(url_for('course_documents',cid=cid))


@app.get('/course-documents/<int:did>/file')
@roles('admin','administratif','enseignant','etudiant')
def course_document_file(did):
    doc=document_record(did)
    sid=school_id()
    target=doc_path(sid,doc['stored_name'])
    if not target.is_file():abort(404)
    # Preview PDF/images only; downloads use the original harmless display name.
    preview=request.args.get('preview')=='1' and doc['mime_type'] in (
        'application/pdf','image/jpeg','image/png')
    response=send_file(target,mimetype=doc['mime_type'],download_name=doc['filename'],
                       as_attachment=not preview,conditional=False)
    response.headers['Cache-Control']='private, no-store'
    response.headers['X-Content-Type-Options']='nosniff'
    response.headers['X-Frame-Options']='SAMEORIGIN'
    return response


@app.post('/course-documents/quota')
@roles('admin')
def course_document_quota():
    try:
        megabytes=int(request.form.get('quota_mb',''))
        if not 100<=megabytes<=10240:raise ValueError()
    except (ValueError,TypeError):
        abort(400,'Quota autorisé entre 100 Mo et 10 Go')
    execute("""INSERT INTO school_document_limits(school_id,quota_bytes)
             VALUES (?,?) ON CONFLICT(school_id)
             DO UPDATE SET quota_bytes=excluded.quota_bytes""",
             (school_id(),megabytes*1024*1024))
    audit('course.documents.quota_changed',str(megabytes))
    flash('Quota de stockage mis à jour.','success')
    return redirect(url_for('course_documents_index'))


@app.route('/courses',methods=['GET','POST'])
@roles('admin','administratif')
def courses():
    if request.method=='POST':
        cl=request.form.get('class_id');teacher=request.form.get('teacher_id') or None
        if not has_school('classes',cl):abort(403)
        writable_academic_class(cl,allow_draft=True)
        if teacher and not one("SELECT id FROM users WHERE school_id=? AND id=? AND role IN ('enseignant','admin')",(school_id(),teacher)):abort(403)
        name=request.form.get('name','').strip()
        if not name:abort(400)
        try:
            coefficient=float(request.form.get('coefficient','1'))
            if not (0<coefficient<=100):raise ValueError()
        except ValueError:abort(400,'Coefficient matière invalide')
        cid=execute('INSERT INTO courses(school_id,class_id,name,code,planned_minutes,teacher_id,coefficient) VALUES (?,?,?,?,?,?,?)',(school_id(),cl,name,request.form.get('code',''),int(float(request.form.get('hours',20))*60),teacher,coefficient))
        if teacher:execute('INSERT INTO teacher_history(course_id,teacher_id,date_start) VALUES (?,?,?)',(cid,teacher,datetime.date.today().isoformat()))
        session[f'course_create_class_{school_id()}_{current_user()["id"]}']=str(cl)
        audit('course.created',name);return redirect(url_for('courses'))
    selected=selected_academic_year()
    rows=allrows('SELECT c.*,cl.name class_name,u.name teacher_name,u.matricule teacher_matricule,(SELECT COUNT(*) FROM course_documents d WHERE d.school_id=c.school_id AND d.course_id=c.id) doc_count FROM courses c JOIN classes cl ON cl.id=c.class_id LEFT JOIN users u ON u.id=c.teacher_id WHERE c.school_id=? AND cl.year_id=?',(school_id(),selected['id'] if selected else -1))
    return render_template('courses_manage.html',selected_class_id=session.get(f'course_create_class_{school_id()}_{current_user()["id"]}', ''),courses=rows,classes=allrows('SELECT * FROM classes WHERE school_id=? AND year_id=?',(school_id(),selected['id'] if selected else -1)),teachers=scoped("SELECT * FROM users WHERE school_id=? AND role IN ('enseignant','admin') ORDER BY LOWER(name),id"),year_archived=bool(selected and selected['status']=='archived'))

@app.post('/courses/<int:cid>/delete')
@roles('admin','administratif')
def course_delete(cid):
    """Delete an unused course, or explicitly remove all of its history as school admin."""
    course_class=one('SELECT class_id FROM courses WHERE id=? AND school_id=?',(cid,school_id()))
    if not course_class:abort(404)
    writable_academic_class(course_class['class_id'],allow_draft=True)
    force=request.form.get('force_delete')=='1'
    if force and current_user()['role']!='admin':abort(403)
    if force and request.form.get('confirm_word','').strip()!='SUPPRIMER':
        flash('Pour supprimer un cours avec son historique, confirmez en saisissant SUPPRIMER.','error')
        return redirect(url_for('courses'))
    deleted_document_files=[]
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        course=c.execute('SELECT id,name FROM courses WHERE id=? AND school_id=?',
                         (cid,school_id())).fetchone()
        if not course:abort(404)
        dependencies=(
            ('lessons','séances planifiées ou historisées'),
            ('assessments','évaluations et notes associées'),
            ('teacher_memos','mémos enseignants générés'),
            ('course_documents','documents pédagogiques'),
        )
        blockers=[description for table,description in dependencies
                  if c.execute(f'SELECT 1 FROM {table} WHERE course_id=? LIMIT 1',(cid,)).fetchone()]
        if blockers and not force:
            flash('Suppression impossible pour « '+course['name']+' » : le cours possède '
                  +', '.join(blockers)+'. L’admin école peut utiliser « Supprimer avec historique » si cette suppression est réellement voulue.','error')
            return redirect(url_for('courses'))
        if force:
            # Explicit destructive path: all statements run in one transaction.
            deleted_document_files=[row['stored_name'] for row in
                c.execute('SELECT stored_name FROM course_documents WHERE course_id=? AND school_id=?',
                          (cid,school_id())).fetchall()]
            c.execute('DELETE FROM course_documents WHERE course_id=? AND school_id=?',(cid,school_id()))
            # Preserve other courses and their academic records.
            c.execute("""DELETE FROM grade_history WHERE grade_id IN (
                SELECT g.id FROM grades g JOIN assessments a ON a.id=g.assessment_id
                WHERE a.course_id=? AND a.school_id=?)""",(cid,school_id()))
            c.execute("""DELETE FROM grades WHERE assessment_id IN (
                SELECT id FROM assessments WHERE course_id=? AND school_id=?)""",(cid,school_id()))
            c.execute("""DELETE FROM submissions WHERE assessment_id IN (
                SELECT id FROM assessments WHERE course_id=? AND school_id=?)""",(cid,school_id()))
            c.execute("""DELETE FROM assessment_files WHERE assessment_id IN (
                SELECT id FROM assessments WHERE course_id=? AND school_id=?)""",(cid,school_id()))
            c.execute('DELETE FROM assessments WHERE course_id=? AND school_id=?',(cid,school_id()))
            c.execute("""DELETE FROM attendance WHERE lesson_id IN (
                SELECT id FROM lessons WHERE course_id=? AND school_id=?)""",(cid,school_id()))
            c.execute('DELETE FROM lessons WHERE course_id=? AND school_id=?',(cid,school_id()))
            c.execute('DELETE FROM teacher_memos WHERE course_id=? AND school_id=?',(cid,school_id()))
            # A previously published bulletin may have used grades from this course.
            # Invalidate publication for its class so stale results are not exposed.
            c.execute("""DELETE FROM bulletin_publications WHERE school_id=? AND class_id=(
                SELECT class_id FROM courses WHERE id=? AND school_id=?)""",(school_id(),cid,school_id()))
        # Pricing overrides and teacher assignments have no independent academic record
        # once the course has no sessions, assessments or generated memo.
        c.execute('DELETE FROM memo_rates WHERE course_id=? AND school_id=?',(cid,school_id()))
        c.execute('DELETE FROM teacher_history WHERE course_id=?',(cid,))
        c.execute('DELETE FROM courses WHERE id=? AND school_id=?',(cid,school_id()))
    for stored_name in deleted_document_files:
        try:doc_path(school_id(),stored_name).unlink(missing_ok=True)
        except OSError:app.logger.exception('Fichier documentaire non effacé après suppression cours=%s',cid)
    audit('course.deleted_with_history' if force else 'course.deleted',str(cid))
    flash('Cours « '+course['name']+' » supprimé'+(' avec son historique pédagogique.' if force else '.') ,'success')
    return redirect(url_for('courses'))


@app.post('/courses/bulk')
@roles('admin','administratif')
def courses_bulk():
    """Safely delete selected courses without academic history."""
    ids=request.form.getlist('course_ids')
    if request.form.get('action')!='delete' or not ids or len(ids)>100 or any(not x.isdigit() for x in ids):
        abort(400)
    ids=list(dict.fromkeys(map(int,ids)))
    qs=','.join('?' for _ in ids)
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        courses=c.execute(f'SELECT id FROM courses WHERE school_id=? AND id IN ({qs})',
                          (school_id(),*ids)).fetchall()
        if len(courses)!=len(ids):abort(403)
        for cid in ids:
            cl=c.execute('SELECT class_id FROM courses WHERE id=? AND school_id=?',(cid,school_id())).fetchone()
            writable_academic_class(cl['class_id'],allow_draft=True)
            for table in ('lessons','assessments','teacher_memos','course_documents'):
                if c.execute(f'SELECT id FROM {table} WHERE course_id=? LIMIT 1',(cid,)).fetchone():
                    flash('Suppression groupée refusée : un cours possède des séances, évaluations, mémos ou documents pédagogiques. Utilisez sa suppression individuelle avec confirmation si nécessaire.','error')
                    return redirect(url_for('courses'))
        c.execute(f'DELETE FROM memo_rates WHERE course_id IN ({qs})',ids)
        c.execute(f'DELETE FROM teacher_history WHERE course_id IN ({qs})',ids)
        c.execute(f'DELETE FROM courses WHERE school_id=? AND id IN ({qs})',(school_id(),*ids))
    audit('courses.bulk.delete',','.join(map(str,ids)))
    flash(f'{len(ids)} cours sans historique supprimé(s).','success')
    return redirect(url_for('courses'))

def sync_course_future_teacher(conn,course_id,teacher_id):
    """Synchroniser uniquement les séances futures, programmées et sans historique.
    Une incompatibilité d'horaire bloque le transfert au lieu de créer un double cours.
    """
    now=datetime.datetime.now().strftime('%Y-%m-%dT%H:%M')
    lessons=conn.execute("""SELECT l.* FROM lessons l WHERE l.course_id=? AND l.starts_at>=?
        AND l.status='programmee' AND COALESCE(l.actual_minutes,0)=0
        AND COALESCE(l.validated,0)=0
        AND NOT EXISTS(SELECT 1 FROM attendance a WHERE a.lesson_id=l.id)
        ORDER BY l.starts_at""",(course_id,now)).fetchall()
    if teacher_id:
        for lesson in lessons:
            conflict=conn.execute("""SELECT id FROM lessons WHERE school_id=? AND teacher_id=?
                AND id<>? AND course_id<>?
                AND status NOT IN ('annulee','reportee')
                AND starts_at<? AND ends_at>? LIMIT 1""",
                (lesson['school_id'],teacher_id,lesson['id'],course_id,lesson['ends_at'],lesson['starts_at'])).fetchone()
            if conflict:
                raise ValueError('Conflit de planning : le nouvel enseignant a déjà une séance prévue. Affectation annulée.')
    for lesson in lessons:
        conn.execute('UPDATE lessons SET teacher_id=? WHERE id=?',(teacher_id,lesson['id']))
    return len(lessons)

# Reprise non destructive des séances à venir dont le cours avait déjà changé
# d'enseignant avant l'installation de ce correctif.
with db() as c:
    c.execute('BEGIN IMMEDIATE')
    stale=c.execute("""SELECT DISTINCT l.course_id,c.teacher_id FROM lessons l
        JOIN courses c ON c.id=l.course_id
        WHERE l.starts_at>=? AND l.status='programmee'
        AND COALESCE(l.actual_minutes,0)=0 AND COALESCE(l.validated,0)=0
        AND l.teacher_id IS DISTINCT FROM c.teacher_id
        AND NOT EXISTS(SELECT 1 FROM attendance a WHERE a.lesson_id=l.id)""",
        (datetime.datetime.now().strftime('%Y-%m-%dT%H:%M'),)).fetchall()
    for item in stale:
        try:
            sync_course_future_teacher(c,item['course_id'],item['teacher_id'])
        except ValueError:
            app.logger.warning('Séances non synchronisées pour le cours %s : conflit de planning',item['course_id'])

@app.route('/courses/<int:cid>/edit',methods=['GET','POST'])
@roles('admin','administratif')
def course_edit(cid):
    item=one('SELECT * FROM courses WHERE id=? AND school_id=?',(cid,school_id()))
    if not item:abort(404)
    if request.method=='POST':
        writable_academic_class(item['class_id'],allow_draft=True)
        name=request.form.get('name','').strip()
        class_id=request.form.get('class_id')
        teacher=request.form.get('teacher_id') or None
        if not name or len(name)>180 or not has_school('classes',class_id):abort(400)
        # Check destination independently: a mutable course must never be moved
        # into an archived academic year, even when it has no lessons yet.
        writable_academic_class(class_id,allow_draft=True)
        if teacher and not one("SELECT id FROM users WHERE id=? AND school_id=? AND role IN ('enseignant','admin') AND active=1",(teacher,school_id())):abort(403)
        try:
            minutes=int(round(float(request.form.get('hours',''))*60))
            coefficient=float(request.form.get('coefficient','1'))
            if not (0<coefficient<=100):raise ValueError()
            if minutes<30 or minutes>300000:raise ValueError()
        except (ValueError,TypeError):abort(400)
        if int(class_id)!=item['class_id'] and (one('SELECT id FROM lessons WHERE course_id=?',(cid,)) or one('SELECT id FROM assessments WHERE course_id=?',(cid,))):
            flash('Ce cours possède des séances ou évaluations : sa classe ne peut plus être modifiée.','error')
            return redirect(url_for('course_edit',cid=cid))
        now=datetime.datetime.now(datetime.timezone.utc).isoformat()
        changed_teacher=item['teacher_id']!=(int(teacher) if teacher else None)
        try:
            with db() as c:
                c.execute('BEGIN IMMEDIATE')
                moved=sync_course_future_teacher(c,cid,int(teacher) if teacher else None)
                if changed_teacher:
                    c.execute('UPDATE teacher_history SET date_end=? WHERE course_id=? AND date_end IS NULL',(now,cid))
                    if teacher:c.execute('INSERT INTO teacher_history(course_id,teacher_id,date_start) VALUES (?,?,?)',(cid,teacher,now))
                c.execute('UPDATE courses SET name=?,code=?,class_id=?,teacher_id=?,planned_minutes=?,coefficient=? WHERE id=? AND school_id=?',(name,request.form.get('code','').strip(),class_id,teacher,minutes,coefficient,cid,school_id()))
        except ValueError as exc:
            flash(str(exc),'error')
            return redirect(url_for('course_edit',cid=cid))
        if changed_teacher and (school_planning_mode()=='dynamic' or one(
            'SELECT id FROM lessons WHERE school_id=? AND course_id=? AND planning_shared=1 LIMIT 1',
            (school_id(),cid))):
            notify_event([cid],'Changement d’enseignant pour le cours '+name+'. '+str(moved)+' séance(s) future(s) réattribuée(s).','/planning',teacher_ids=[item['teacher_id'],int(teacher) if teacher else None])
        audit('course.updated',str(cid));flash(f'Cours mis à jour. {moved} séance(s) future(s) synchronisée(s) ; historique conservé.','success')
        return redirect(url_for('courses'))
    return render_template('edit_academic.html',kind='course',item=item,classes=scoped('SELECT * FROM classes WHERE school_id=?'),teachers=scoped("SELECT * FROM users WHERE school_id=? AND role IN ('enseignant','admin') AND active=1 ORDER BY LOWER(name),id"))

def planning_digest_bounds(reference):
    """A Monday-Sunday window in the school's Africa/Abidjan timezone."""
    day=datetime.date.fromisoformat(reference)
    monday=day-datetime.timedelta(days=day.weekday())
    return monday,monday+datetime.timedelta(days=7)


def planning_email_content(recipient,lessons,monday,end,school_name,selected_weeks=None):
    """Short publication announcement with a link to the first selected week."""
    weeks=sorted(selected_weeks or [monday])
    def week_range(day):
        sunday=day+datetime.timedelta(days=6)
        return f"du {day:%d/%m/%Y} au {sunday:%d/%m/%Y}"
    periods=', '.join(week_range(day) for day in weeks)
    heading=("Votre planning de la semaine " if len(weeks)==1
             else "Votre planning des semaines ")+periods+" est disponible."
    href='/planning?week='+weeks[0].isoformat()
    url=os.getenv('PUBLIC_BASE_URL','https://edupilot.ci').rstrip('/')+href
    greeting='Bonjour '+str(recipient['name'] or '').strip()+','
    plain='\n'.join((greeting,'',heading,'',
                      'Consultez votre planning EduPilot :',url,'',
                      'Établissement : '+str(school_name),'',
                      "L’équipe EduPilot"))
    markup=('<!doctype html><html lang="fr"><head><meta charset="utf-8"></head>'
            '<body style="font-family:Arial,sans-serif;background:#f4f7fb;color:#223a50;padding:24px">'
            '<div style="max-width:640px;margin:auto;background:#fff;padding:28px;border-radius:14px">'
            '<h1 style="color:#d97720">EduPilot</h1><p>'+html.escape(greeting)+'</p>'
            '<p>'+html.escape(heading)+'</p>'
            '<p><a href="'+html.escape(url,quote=True)+'" '
            'style="display:inline-block;background:#db8232;color:white;padding:12px 20px;'
            'text-decoration:none;border-radius:8px">Consulter mon planning</a></p>'
            '<p>'+html.escape(url)+'</p>'
            '<p>'+html.escape(str(school_name))+'</p>'
            '<p>L’équipe EduPilot</p></div></body></html>')
    return plain,markup

def planning_mail_recipients(sid,monday,end,year_id,class_ids=None,include_unshared=False):
    """Build one lesson list per user, strictly within their own school and classes."""
    if class_ids is None:
        class_ids=[row['id'] for row in allrows(
            'SELECT id FROM classes WHERE school_id=? AND year_id=?',(sid,year_id))]
    if not class_ids:return {}
    clause=','.join('?' for _ in class_ids)
    lessons=allrows(f"""SELECT l.id,l.school_id,l.teacher_id,l.starts_at,l.ends_at,l.room,
        c.name course_name,cl.id class_id,cl.name class_name
        FROM lessons l JOIN courses c ON c.id=l.course_id AND c.school_id=l.school_id
        JOIN classes cl ON cl.id=c.class_id AND cl.school_id=l.school_id
        WHERE l.school_id=? AND cl.year_id=? AND cl.id IN ({clause})
        AND l.hidden_from_planning=0 AND l.starts_at>=? AND l.starts_at<?
        AND l.status NOT IN ('annulee','reportee')
        AND (?=1 OR l.planning_shared=1 OR (SELECT planning_mode FROM schools WHERE id=l.school_id)='dynamic')
        ORDER BY l.starts_at,l.id""",(sid,year_id,*class_ids,monday.isoformat(),end.isoformat(),int(include_unshared)))
    if not lessons:return {}
    eligible_classes={item['class_id'] for item in lessons}
    users=allrows("""SELECT id,name,email,role FROM users
        WHERE school_id=? AND active=1 AND role IN ('etudiant','enseignant','parent')""",(sid,))
    enrollments=allrows("""SELECT e.student_id,e.class_id FROM enrollments e
        JOIN classes cl ON cl.id=e.class_id AND cl.school_id=e.school_id
        WHERE e.school_id=? AND e.year_id=cl.year_id""",(sid,))
    class_students={}
    for row in enrollments:
        if row['class_id'] in eligible_classes:
            class_students.setdefault(row['student_id'],set()).add(row['class_id'])
    parent_rows=allrows("""SELECT p.parent_id,e.class_id FROM parent_links p
        JOIN enrollments e ON e.student_id=p.student_id AND e.school_id=p.school_id
        JOIN classes cl ON cl.id=e.class_id AND cl.school_id=e.school_id
        WHERE p.school_id=? AND p.active=1 AND cl.parents_enabled=1
        AND e.year_id=cl.year_id AND cl.year_id=?""",(sid,year_id))
    parent_classes={}
    for row in parent_rows:
        if row['class_id'] in eligible_classes:
            parent_classes.setdefault(row['parent_id'],set()).add(row['class_id'])
    outputs={}
    for user in users:
        if user['role']=='etudiant':
            mine=[lesson for lesson in lessons if lesson['class_id'] in class_students.get(user['id'],set())]
        elif user['role']=='parent':
            mine=[lesson for lesson in lessons if lesson['class_id'] in parent_classes.get(user['id'],set())]
        else:
            mine=[lesson for lesson in lessons if lesson['teacher_id']==user['id']]
        if mine:outputs[user['id']]=(user,mine)
    return outputs


@app.post('/planning/share')
@roles('admin','administratif')
def planning_share():
    """Share only the selected ISO weeks and classes, never the whole school year."""
    sid=school_id()
    mode=school_planning_mode(sid)
    raw_weeks=request.form.getlist('weeks')
    raw_classes=request.form.getlist('class_ids')
    if not raw_weeks or len(raw_weeks)>26 or not raw_classes or len(raw_classes)>300:
        abort(400,'Sélectionnez au moins une semaine et une classe (26 semaines maximum).')
    if any(not value.isdigit() for value in raw_classes):
        abort(400,'Classe invalide')
    class_ids=list(dict.fromkeys(int(value) for value in raw_classes))
    if len(class_ids)!=len(raw_classes):
        abort(400,'Classe sélectionnée plusieurs fois')
    year=selected_academic_year()
    if not year or year['status']=='archived':abort(403,'Année scolaire archivée')
    placeholders=','.join('?' for _ in class_ids)
    valid_classes=allrows(f"""SELECT id FROM classes WHERE school_id=?
        AND year_id=? AND id IN ({placeholders})""",(sid,year['id'],*class_ids))
    if len(valid_classes)!=len(class_ids):
        abort(403,'Classe non autorisée pour cet établissement et cette année')
    weeks=[]
    try:
        for value in raw_weeks:
            # ISO week strings such as 2026-W46, normalized to the Monday.
            if not re.fullmatch(r'\d{4}-W\d{2}',value):
                raise ValueError('Semaine invalide')
            monday=datetime.date.fromisocalendar(int(value[:4]),int(value[6:]),1)
            weeks.append(monday)
    except (ValueError,OverflowError):
        abort(400,'Semaine ISO invalide')
    if len(set(weeks))!=len(raw_weeks):
        abort(400,'Une semaine a été sélectionnée plusieurs fois')
    weeks.sort()
    operation=request.form.get('operation','share')
    if operation not in ('share','unshare'):abort(400,'Action de partage invalide')
    if operation=='unshare':
        if mode!='private':abort(400,'Le retrait de publication nécessite le mode sur partage')
        retracted=[]
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            for monday in weeks:
                end=monday+datetime.timedelta(days=7)
                retracted.extend(c.execute(f"""SELECT l.id,l.course_id,l.teacher_id FROM lessons l
                    JOIN courses co ON co.id=l.course_id AND co.school_id=l.school_id
                    JOIN classes cl ON cl.id=co.class_id AND cl.school_id=co.school_id
                    WHERE l.school_id=? AND cl.year_id=?
                    AND cl.id IN ({placeholders}) AND l.starts_at>=? AND l.starts_at<?
                    AND l.planning_shared=1 AND l.hidden_from_planning=0""",
                    (sid,year['id'],*class_ids,monday.isoformat(),end.isoformat())).fetchall())
                c.execute(f"""UPDATE lessons SET planning_shared=0
                    WHERE school_id=? AND starts_at>=? AND starts_at<? AND course_id IN (
                        SELECT co.id FROM courses co JOIN classes cl ON cl.id=co.class_id
                        WHERE co.school_id=? AND cl.school_id=? AND cl.year_id=?
                        AND cl.id IN ({placeholders}))""",
                    (sid,monday.isoformat(),end.isoformat(),sid,sid,year['id'],*class_ids))
        if retracted:
            notify_event([row['course_id'] for row in retracted],
                         f'{len(retracted)} séance(s) retirée(s) du planning partagé.',
                         '/planning',teacher_ids=[row['teacher_id'] for row in retracted],
                         email_roles=(),defer_external=True)
        audit('planning.unshared',f'weeks={len(weeks)}:classes={len(class_ids)}:sessions={len(retracted)}')
        message=f'{len(retracted)} séance(s) retirée(s) de la publication. Aucun e-mail envoyé.'
        if request.accept_mimetypes.best=='application/json':
            return jsonify(ok=True,message=message,unpublished=len(retracted),queued=0)
        flash(message,'success')
        return redirect(url_for('planning'))
    school=one('SELECT name FROM schools WHERE id=?',(sid,))
    # Publish and enqueue in one transaction: failure does not publish only half
    # of the chosen period. Other classes/weeks and historical archives remain untouched.
    recipient_lessons={}
    for monday in weeks:
        end=monday+datetime.timedelta(days=7)
        for uid,(user,lessons) in planning_mail_recipients(
                sid,monday,end,year['id'],class_ids,
                include_unshared=(mode=='private')).items():
            if uid not in recipient_lessons:
                recipient_lessons[uid]=[user,{}]
            for lesson in lessons:
                recipient_lessons[uid][1][lesson['id']]=lesson
    published=0
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        for monday in weeks:
            end=monday+datetime.timedelta(days=7)
            if mode=='private':
                updated=c.execute(f"""UPDATE lessons SET planning_shared=1
                    WHERE school_id=? AND starts_at>=? AND starts_at<?
                    AND hidden_from_planning=0 AND status NOT IN ('annulee','reportee')
                    AND course_id IN (
                       SELECT co.id FROM courses co
                       JOIN classes cl ON cl.id=co.class_id AND cl.school_id=co.school_id
                       WHERE co.school_id=? AND cl.year_id=?
                       AND cl.id IN ({placeholders}))""",
                    (sid,monday.isoformat(),end.isoformat(),sid,year['id'],*class_ids))
                published+=updated.rowcount
        queued=0
        first=weeks[0]
        last_end=weeks[-1]+datetime.timedelta(days=7)
        subject=('EduPilot — Votre planning de la semaine est disponible' if len(weeks)==1
                 else 'EduPilot — Votre planning des semaines est disponible')
        href='/planning?week='+first.isoformat()
        notification_message=('Votre planning de la semaine est disponible.' if len(weeks)==1
                              else 'Votre planning des semaines sélectionnées est disponible.')
        for uid,(user,lessons_by_id) in recipient_lessons.items():
            lessons=sorted(lessons_by_id.values(),key=lambda row:(row['starts_at'],row['id']))
            if not lessons:continue
            # In-app and push notifications do not depend on email configuration.
            c.execute('INSERT INTO notifications(school_id,user_id,message,href) VALUES (?,?,?,?)',
                      (sid,uid,notification_message,href))
            c.execute("""INSERT INTO notification_delivery_queue
                (school_id,user_id,channel,address,subject,message,href)
                VALUES (?,?,'push',NULL,NULL,?,?)""",
                (sid,uid,notification_message,href))
            address=(user['email'] or '').strip().lower()
            if not address or is_pending_teacher_email(address):continue
            plain,markup=planning_email_content(
                user,lessons,first,last_end,school['name'],selected_weeks=weeks)
            c.execute("""INSERT INTO notification_delivery_queue
                (school_id,user_id,channel,address,subject,message,href,html_content)
                VALUES (?,?,'email',?,?,?,?,?)""",
                (sid,uid,address,subject,plain,href,markup))
            queued+=1
    audit('planning.shared',f'{mode}:weeks={len(weeks)}:classes={len(class_ids)}:sessions={published}:queued={queued}')
    if queued:
        email_summary=(f'{queued} personne sera informée par e-mail.' if queued==1
                       else f'{queued} personnes seront informées par e-mail.')
    else:
        email_summary='Aucun e-mail à envoyer pour cette sélection.'
    message=(('Planning partagé avec succès. ' if mode=='private'
              else 'Envoi du planning lancé. ')+email_summary)
    if request.accept_mimetypes.best=='application/json':
        return jsonify(ok=True,message=message,queued=queued,published=published)
    flash(message,'success')
    return redirect(url_for('planning'))


# Exams are calendar events, not lessons: they must not inflate teaching hours.
with db() as c:
    exam_pk=('INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY'
             if DB_ENGINE=='postgresql' else 'INTEGER PRIMARY KEY')
    c.execute(f"""CREATE TABLE IF NOT EXISTS planning_exams (
        id {exam_pk},
        school_id INTEGER NOT NULL REFERENCES schools(id),
        course_id INTEGER NOT NULL REFERENCES courses(id),
        teacher_id INTEGER NOT NULL REFERENCES users(id),
        title TEXT NOT NULL,
        starts_at TEXT NOT NULL,
        ends_at TEXT NOT NULL,
        room TEXT NOT NULL DEFAULT '',
        instructions TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")


def exam_calendar_recipients(exam):
    """Only members of this exam's class and its assigned teacher."""
    return event_recipients([exam['course_id']],[exam['teacher_id']],
                            include_management=False,include_parents=False)


def announce_exam(exam,action):
    """A single announcement per operation; queue delivery outside of HTTP requests."""
    start=datetime.datetime.fromisoformat(exam['starts_at'])
    week=start.date()-datetime.timedelta(days=start.weekday())
    href='/planning?week='+week.isoformat()
    title=(('Examen annulé : ' if action=='cancel' else 'Nouvel examen : ')+
           exam['title']+' — '+exam['course_name']+' le '+
           start.strftime('%d/%m/%Y à %H:%M')+
           ((' — Salle : '+exam['room']) if exam['room'] else '')+'.')
    recipients=exam_calendar_recipients(exam)
    actor=current_user()
    if actor:recipients=[uid for uid in recipients if uid!=actor['id']]
    if recipients:
        notify(recipients,title,href,
               email_roles=('etudiant','enseignant','admin'),
               defer_external=True)


@app.post('/planning/exams')
@roles('admin','administratif')
def planning_exam_create():
    sid=school_id()
    try:
        course_id=int(request.form.get('course_id',''))
        day=datetime.date.fromisoformat(request.form.get('exam_date',''))
        starting=datetime.time.fromisoformat(request.form.get('start_time',''))
        duration=float(request.form.get('duration_hours',''))
        zone=request.form.get('planning_timezone','Africa/Abidjan')
        if zone not in ('Africa/Abidjan','Europe/Paris') or not (0.5<=duration<=12) or not (duration*2).is_integer():
            raise ValueError()
        local=datetime.datetime.combine(day,starting)
        aware=local.replace(tzinfo=ZoneInfo(zone))
        if aware.astimezone(datetime.timezone.utc).astimezone(ZoneInfo(zone)).replace(tzinfo=None)!=local:
            raise ValueError()
        start=aware.astimezone(ZoneInfo('Africa/Abidjan')).replace(tzinfo=None)
        end=start+datetime.timedelta(minutes=round(duration*60))
        if end.date()!=start.date():raise ValueError()
    except (ValueError,TypeError,OverflowError):
        flash('Date, horaire ou durée de l’examen invalide.','error')
        return redirect(url_for('planning'))
    title=request.form.get('title','').strip()
    room=request.form.get('room','').strip()
    instructions=request.form.get('instructions','').strip()
    if not title or len(title)>200 or len(room)>80 or len(instructions)>1500:
        abort(400,'Intitulé ou informations de l’examen invalides')
    start_txt=start.strftime('%Y-%m-%dT%H:%M')
    end_txt=end.strftime('%Y-%m-%dT%H:%M')
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        course=c.execute("""SELECT co.id,co.class_id,co.teacher_id,co.name course_name,
            cl.name class_name FROM courses co
            JOIN classes cl ON cl.id=co.class_id AND cl.school_id=co.school_id
            WHERE co.id=? AND co.school_id=?""",(course_id,sid)).fetchone()
        if not course or not course['teacher_id']:abort(400,'Sélectionnez un cours avec un enseignant')
        writable_academic_class(course['class_id'],allow_draft=True)
        conflict=c.execute("""SELECT l.id FROM lessons l JOIN courses co ON co.id=l.course_id
            WHERE l.school_id=? AND l.hidden_from_planning=0
            AND l.status NOT IN ('annulee','reportee')
            AND l.starts_at<? AND l.ends_at>?
            AND (co.class_id=? OR l.teacher_id=? OR (?<>'' AND l.room=?))
            LIMIT 1""",(sid,end_txt,start_txt,course['class_id'],course['teacher_id'],room,room)).fetchone()
        exam_conflict=c.execute("""SELECT x.id FROM planning_exams x
            JOIN courses co ON co.id=x.course_id AND co.school_id=x.school_id
            WHERE x.school_id=? AND x.starts_at<? AND x.ends_at>?
            AND (co.class_id=? OR x.teacher_id=? OR (?<>'' AND x.room=?))
            LIMIT 1""",(sid,end_txt,start_txt,course['class_id'],course['teacher_id'],room,room)).fetchone()
        if conflict or exam_conflict:
            flash('Créneau indisponible : la classe, l’enseignant ou la salle est déjà occupé.','error')
            return redirect(url_for('planning'))
        cur=c.execute("""INSERT INTO planning_exams
            (school_id,course_id,teacher_id,title,starts_at,ends_at,room,instructions)
            VALUES (?,?,?,?,?,?,?,?)""",
            (sid,course_id,course['teacher_id'],title,start_txt,end_txt,room,instructions))
        exam_id=cur.lastrowid
        if exam_id is None:
            raise RuntimeError('Identifiant de l’examen non retourné par la base de données')
    exam=one("""SELECT x.*,co.name course_name FROM planning_exams x
        JOIN courses co ON co.id=x.course_id WHERE x.id=? AND x.school_id=?""",(exam_id,sid))
    try:
        announce_exam(exam,'create')
    except Exception:
        app.logger.exception('Examen %s créé, mais notification non préparée',exam_id)
        flash('Examen ajouté, mais les notifications n’ont pas pu être préparées.','error')
        return redirect(url_for('planning'))
    audit('exam.created',str(exam_id))
    flash('Examen planifié. Les étudiants et l’enseignant seront informés.','success')
    return redirect(url_for('planning',week=start.date().isoformat()))


@app.post('/planning/exams/<int:exam_id>/delete')
@roles('admin','administratif')
def planning_exam_delete(exam_id):
    sid=school_id()
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        exam=c.execute("""SELECT x.*,co.name course_name,co.class_id FROM planning_exams x
            JOIN courses co ON co.id=x.course_id AND co.school_id=x.school_id
            WHERE x.id=? AND x.school_id=?""",(exam_id,sid)).fetchone()
        if not exam:abort(404)
        writable_academic_class(exam['class_id'],allow_draft=True)
        c.execute('DELETE FROM planning_exams WHERE id=? AND school_id=?',(exam_id,sid))
    try:announce_exam(exam,'cancel')
    except Exception:app.logger.exception('Notifications annulation examen %s',exam_id)
    audit('exam.deleted',str(exam_id))
    flash('Examen retiré du calendrier.','success')
    return redirect(url_for('planning'))


@app.route('/planning',methods=['GET','POST'])
@login_required
def planning():
    u=current_user()
    if u['role']=='superadmin':abort(403)
    draft_key=f'planning_draft_{school_id()}_{u["id"]}'
    if request.method=='POST':
        if u['role'] not in ('admin','administratif'):abort(403)
        session[draft_key]={k:request.form.get(k,'')[:100] for k in ('mode','class_id','course_id','planning_timezone','lesson_date','start_time','duration_hours','repeat_until','room')}
        session.pop('planning_result',None)
        course_id=request.form.get('course_id')
        class_id=request.form.get('class_id')
        course=one('SELECT * FROM courses WHERE id=? AND school_id=? AND class_id=?',(course_id,school_id(),class_id))
        if course:writable_academic_class(course['class_id'],allow_draft=True)
        if not course:
            session['planning_result']={'ok':False,'text':'Sélectionnez une classe et un cours valide.'}
            flash('Sélectionnez une classe puis un cours appartenant à cette classe.','error')
            return redirect(url_for('planning'))
        if not course['teacher_id']:
            session['planning_result']={'ok':False,'text':'Affectez un enseignant au cours avant de programmer la séance.'}
            flash('Affectez un enseignant à ce cours avant la planification.','error')
            return redirect(url_for('planning'))
        try:
            day=datetime.date.fromisoformat(request.form.get('lesson_date',''))
            start_time=datetime.time.fromisoformat(request.form.get('start_time',''))
            hours=float(request.form.get('duration_hours',''))
            if hours<0.5 or hours>12 or not (hours*2).is_integer():raise ValueError('durée')
            planning_zone=request.form.get('planning_timezone','Africa/Abidjan')
            if planning_zone not in ('Africa/Abidjan','Europe/Paris'):
                raise ValueError('Fuseau horaire')
            local_start=datetime.datetime.combine(day,start_time)
            aware=local_start.replace(tzinfo=ZoneInfo(planning_zone))
            if aware.astimezone(datetime.timezone.utc).astimezone(ZoneInfo(planning_zone)).replace(tzinfo=None)!=local_start:
                raise ValueError('Heure inexistante au changement horaire')
            start_dt=aware.astimezone(ZoneInfo('Africa/Abidjan')).replace(tzinfo=None)
            end_dt=start_dt+datetime.timedelta(minutes=round(hours*60))
            if end_dt.date()!=day:raise ValueError('minuit')
            mode=request.form.get('mode','unique')
            if mode not in ('unique','hebdomadaire'):raise ValueError('mode')
            if mode=='hebdomadaire':
                last=datetime.date.fromisoformat(request.form.get('repeat_until',''))
                if last<day or (last-day).days>365:raise ValueError('récurrence')
                dates=[]
                for i in range((last-day).days//7+1):
                    wall=local_start+datetime.timedelta(days=7*i)
                    zoned=wall.replace(tzinfo=ZoneInfo(planning_zone))
                    if zoned.astimezone(datetime.timezone.utc).astimezone(ZoneInfo(planning_zone)).replace(tzinfo=None)!=wall:
                        raise ValueError('Heure inexistante')
                    dates.append(zoned.astimezone(ZoneInfo('Africa/Abidjan')).replace(tzinfo=None))
            else: dates=[start_dt]
            if len(dates)>53:raise ValueError('limite')
        except (ValueError,TypeError,OverflowError):
            session['planning_result']={'ok':False,'text':'Date, horaire, durée ou récurrence invalide. Vérifiez le fuseau horaire et les dates.'}
            flash('Date, heure, durée ou récurrence invalide. Une séance doit finir le même jour et durer de 0,5 à 12 h.','error')
            return redirect(url_for('planning'))
        room=request.form.get('room','').strip()[:80]
        series_id=secrets.token_hex(16) if mode=='hebdomadaire' and len(dates)>1 else None
        created=[]
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            for dt in dates:
                end_at=dt+datetime.timedelta(minutes=round(hours*60))
                start_txt=dt.strftime('%Y-%m-%dT%H:%M')
                end_txt=end_at.strftime('%Y-%m-%dT%H:%M')
                clash=c.execute("""SELECT l.id FROM lessons l JOIN courses c ON c.id=l.course_id
                           WHERE l.school_id=? AND l.status NOT IN ('annulee','reportee')
                           AND l.starts_at < ? AND l.ends_at > ?
                           AND (c.class_id=? OR l.teacher_id=? OR (?<>'' AND l.room=?))
                           LIMIT 1""",(school_id(),end_txt,start_txt,class_id,course['teacher_id'],room,room)).fetchone()
                exam_clash=c.execute("""SELECT x.id FROM planning_exams x JOIN courses co ON co.id=x.course_id
                    WHERE x.school_id=? AND x.starts_at<? AND x.ends_at>?
                    AND (co.class_id=? OR x.teacher_id=? OR (?<>'' AND x.room=?))
                    LIMIT 1""",(school_id(),end_txt,start_txt,class_id,course['teacher_id'],room,room)).fetchone()
                if clash or exam_clash:
                    c.rollback()
                    session['planning_result']={'ok':False,'text':f'Conflit le {dt.strftime("%d/%m/%Y")} : classe, enseignant ou salle déjà occupé(e). Aucune séance créée.'}
                    flash(f'Conflit le {dt.strftime("%d/%m/%Y")} : classe, enseignant ou salle déjà occupé(e). Aucune séance ajoutée.','error')
                    return redirect(url_for('planning'))
                cur=c.execute('INSERT INTO lessons(school_id,course_id,teacher_id,starts_at,ends_at,room,series_id,planning_shared) VALUES (?,?,?,?,?,?,?,?)',(school_id(),course_id,course['teacher_id'],start_txt,end_txt,room,series_id,int(school_planning_mode()=='dynamic')))
                created.append(cur.lastrowid)
        if school_planning_mode()=='dynamic':
            notify_event([course_id],f'{len(created)} séance(s) programmée(s) : '+course['name']+' — début '+dates[0].strftime('%d/%m/%Y à %H:%M'),'/planning',teacher_ids=[course['teacher_id']],include_management=False,skip_teacher_email=True,email_roles=())
        audit('lesson.created',','.join(str(x) for x in created))
        session['planning_result']={'ok':True,'text':f'{len(created)} séance(s) ajoutée(s) au planning. Vous pouvez choisir une nouvelle date sans ressaisir le cours.'}
        flash(f'{len(created)} séance(s) ajoutée(s) au planning.','success')
        return redirect(url_for('planning'))
    query='''SELECT l.*,c.name course_name,cl.name class_name FROM lessons l JOIN courses c ON c.id=l.course_id JOIN classes cl ON cl.id=c.class_id WHERE l.school_id=? AND l.hidden_from_planning=0'''
    args=[school_id()]
    selected=selected_academic_year()
    if selected:
        query+=' AND cl.year_id=?'
        args.append(selected['id'])
    if u['role']=='enseignant' or (u['role']=='admin' and request.args.get('mine')=='1'):
        query+=' AND l.teacher_id=?';args.append(u['id'])
    elif u['role']=='etudiant':
        query+=' AND EXISTS (SELECT 1 FROM enrollments e WHERE e.school_id=l.school_id AND e.student_id=? AND e.class_id=cl.id AND e.year_id=cl.year_id)'
        args.append(u['id'])
    elif u['role']=='parent':
        query+=' AND EXISTS (SELECT 1 FROM parent_links p JOIN enrollments e ON e.student_id=p.student_id AND e.school_id=p.school_id WHERE p.school_id=l.school_id AND p.parent_id=? AND p.active=1 AND e.class_id=cl.id AND e.year_id=cl.year_id AND cl.parents_enabled=1)'
        args.append(u['id'])
    if u['role'] not in ('admin','administratif') and school_planning_mode()=='private':
        query+=' AND l.planning_shared=1'
    events=allrows(query,args)
    return render_template('planning.html',planning_mode=school_planning_mode(),planning_draft=session.get(draft_key,{}) if u['role'] in ('admin','administratif') else {},planning_result=session.pop('planning_result',None),now_iso=datetime.datetime.now().strftime('%Y-%m-%dT%H:%M'),events=events,video_classes=allrows("""SELECT cl.id,cl.name,cl.video_url,cl.filiere_id,f.name filiere_name,y.label academic_year FROM classes cl JOIN years y ON y.id=cl.year_id AND y.school_id=cl.school_id LEFT JOIN filieres f ON f.id=cl.filiere_id AND f.school_id=cl.school_id WHERE cl.school_id=? AND cl.video_url IS NOT NULL AND cl.video_url<>'' ORDER BY LOWER(f.name),LOWER(cl.name)""",(school_id(),)) if u['role'] in ('admin','administratif') else [],rooms=[row['room'] for row in scoped("SELECT DISTINCT TRIM(room) AS room FROM lessons WHERE school_id=? AND room IS NOT NULL AND TRIM(room)<>'' ORDER BY room")],courses=allrows('SELECT c.* FROM courses c JOIN classes cl ON cl.id=c.class_id WHERE c.school_id=? AND cl.year_id=? ORDER BY c.name',(school_id(),selected['id'] if selected else -1)) if u['role'] in ('admin','administratif') else [],classes=allrows('SELECT id,name FROM classes WHERE school_id=? AND year_id=? ORDER BY name',(school_id(),selected['id'] if selected else -1)) if u['role'] in ('admin','administratif') else [])

# Keep recurring sessions linked without inferring series from matching dates or courses.
with db() as c:
    if DB_ENGINE=='postgresql':
        columns={row['column_name'] for row in c.execute("""SELECT column_name
            FROM information_schema.columns WHERE table_schema=current_schema()
            AND table_name='lessons'""").fetchall()}
    else:
        columns={row['name'] for row in c.execute('PRAGMA table_info(lessons)').fetchall()}
    if 'series_id' not in columns:
        c.execute('ALTER TABLE lessons ADD COLUMN series_id TEXT')


def lesson_utc_iso(value):
    """Existing lesson timestamps are historical Africa/Abidjan local times."""
    local=datetime.datetime.fromisoformat(value)
    return local.replace(tzinfo=ZoneInfo('Africa/Abidjan')).astimezone(datetime.timezone.utc).isoformat().replace('+00:00','Z')

def format_lesson_period(start,end):
    a=datetime.datetime.fromisoformat(start)
    b=datetime.datetime.fromisoformat(end)
    return a.strftime('%d/%m/%Y à %Hh%M')+'–'+b.strftime('%Hh%M')


def editable_lesson_row(conn,lid):
    return conn.execute("""SELECT l.*,c.class_id FROM lessons l JOIN courses c ON c.id=l.course_id
        WHERE l.id=? AND l.school_id=?""",(lid,school_id())).fetchone()

def lesson_editable(conn,lesson):
    if lesson['status']!='programmee' or lesson['actual_minutes'] or lesson['validated']:return False
    return not conn.execute('SELECT 1 FROM attendance WHERE lesson_id=? LIMIT 1',(lesson['id'],)).fetchone()

def assert_lesson_schedule_available(conn,planned,editing_ids):
    # Check against existing sessions outside of this batch and against each
    # other; never partially modify a set when one session conflicts.
    ignored=set(editing_ids)
    for item in planned:
        overlapping=conn.execute("""SELECT l.id,c.class_id,l.teacher_id,l.room FROM lessons l
              JOIN courses c ON c.id=l.course_id WHERE l.school_id=?
              AND l.status NOT IN ('annulee','reportee')
              AND l.starts_at<? AND l.ends_at>?""",
              (school_id(),item['end'],item['start'])).fetchall()
        for other in overlapping:
            if other['id'] in ignored:continue
            if other['class_id']==item['class_id'] or other['teacher_id']==item['teacher_id'] or (item['room'] and item['room']==other['room']):
                abort(400,'Conflit de planning avec une séance existante')
    for item in planned:
        exam_conflict=conn.execute("""SELECT x.id FROM planning_exams x
            JOIN courses co ON co.id=x.course_id AND co.school_id=x.school_id
            WHERE x.school_id=? AND x.starts_at<? AND x.ends_at>?
            AND (co.class_id=? OR x.teacher_id=? OR (?<>'' AND x.room=?))
            LIMIT 1""",(school_id(),item['end'],item['start'],
                          item['class_id'],item['teacher_id'],item['room'],item['room'])).fetchone()
        if exam_conflict:abort(400,'Conflit de planning avec un examen')
    for i,x in enumerate(planned):
        for y in planned[i+1:]:
            if x['start']<y['end'] and x['end']>y['start'] and (x['class_id']==y['class_id'] or x['teacher_id']==y['teacher_id'] or (x['room'] and x['room']==y['room'])):
                abort(400,'Conflit entre les séances sélectionnées')

@app.route('/lessons/<int:lid>/edit',methods=['GET','POST'])
@roles('admin','administratif')
def lesson_edit(lid):
    with db() as c:
        lesson=editable_lesson_row(c,lid)
        if not lesson:abort(404)
        editable=lesson_editable(c,lesson)
    if request.method=='GET':
        return render_template('lesson_edit.html',lesson=lesson,editable=editable,
            duration_hours=(datetime.datetime.fromisoformat(lesson['ends_at'])-datetime.datetime.fromisoformat(lesson['starts_at'])).total_seconds()/3600,
            rooms=[row['room'] for row in scoped("SELECT DISTINCT TRIM(room) AS room FROM lessons WHERE school_id=? AND room IS NOT NULL AND TRIM(room)<>'' ORDER BY room")],
            courses=scoped("""SELECT c.id,c.name,cl.name class_name FROM courses c JOIN classes cl ON cl.id=c.class_id
                    WHERE c.school_id=? ORDER BY cl.name,c.name"""))
    if not editable:abort(400,'Séance historisée : modification interdite')
    try:
        course_id=int(request.form.get('course_id',''))
        date=datetime.date.fromisoformat(request.form.get('lesson_date',''))
        time=datetime.time.fromisoformat(request.form.get('start_time',''))
        duration=float(request.form.get('duration_hours',''))
        if not 0.5<=duration<=12 or not (duration*2).is_integer():raise ValueError()
        start=datetime.datetime.combine(date,time)
        end=start+datetime.timedelta(minutes=round(duration*60))
        if start.date()!=end.date():raise ValueError()
    except (ValueError,OverflowError):abort(400,'Date, heure ou durée invalide')
    course=one('''SELECT c.id,c.class_id,c.teacher_id,c.name,cl.name class_name FROM courses c JOIN classes cl ON cl.id=c.class_id AND cl.school_id=c.school_id WHERE c.id=? AND c.school_id=?''',(course_id,school_id()))
    if not course or not course['teacher_id']:abort(400,'Cours sans enseignant')
    room=request.form.get('room','').strip()
    if len(room)>80:abort(400)
    item={'id':lid,'start':start.strftime('%Y-%m-%dT%H:%M'),'end':end.strftime('%Y-%m-%dT%H:%M'),
          'room':room,'class_id':course['class_id'],'teacher_id':course['teacher_id']}
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        current=editable_lesson_row(c,lid)
        if not current or not lesson_editable(c,current):abort(400,'Séance non modifiable')
        assert_lesson_schedule_available(c,[item],{lid})
        newly_shared=int(bool(current['planning_shared']))
        if school_planning_mode()=='private' and newly_shared:
            original_week=planning_digest_bounds(current['starts_at'][:10])[0]
            target_week=planning_digest_bounds(item['start'][:10])[0]
            if original_week!=target_week or current['class_id']!=course['class_id']:
                newly_shared=0
        c.execute('UPDATE lessons SET course_id=?,teacher_id=?,starts_at=?,ends_at=?,room=?,planning_shared=? WHERE id=? AND school_id=?',
                  (course_id,course['teacher_id'],item['start'],item['end'],room,newly_shared,lid,school_id()))
    schedule_changed=(current['starts_at']!=item['start'] or current['ends_at']!=item['end'])
    changed=(schedule_changed or current['course_id']!=course_id or (current['room'] or '')!=room)
    notification_required=changed and bool(newly_shared or school_planning_mode()=='dynamic')
    notification_queued=True
    if notification_required:
        old_course=one('SELECT name FROM courses WHERE id=? AND school_id=?',(lesson['course_id'],school_id()))
        message=('Planning modifié — Cours : '+course['name']+' ; classe : '+course['class_name']
                 +'. Ancien créneau : '+format_lesson_period(current['starts_at'],current['ends_at'])
                 +'. Nouveau créneau : '+format_lesson_period(item['start'],item['end'])+'.')
        if lesson['course_id']!=course_id:
            message+=' Ancien cours : '+(old_course['name'] if old_course else '—')+'.'
        if (lesson['room'] or '')!=room:
            message+=' Salle : '+(room or 'non précisée')+'.'
        try:
            notify_event([lesson['course_id'],course_id],message,'/planning',
                         teacher_ids=[lesson['teacher_id'],course['teacher_id']],
                         email_roles=('etudiant',) if schedule_changed else (),defer_external=True)
        except Exception:
            notification_queued=False
            app.logger.exception('Séance %s enregistrée mais notification non mise en file',lid)
    elif changed and lesson['planning_shared'] and not newly_shared and school_planning_mode()=='private':
        # Inform previously authorised users that the old published occurrence
        # is no longer available, without exposing the new unpublished slot.
        try:
            notify_event([lesson['course_id']],
                         'Une séance précédemment partagée a été retirée du planning : '+
                         format_lesson_period(current['starts_at'],current['ends_at'])+'.',
                         '/planning',teacher_ids=[lesson['teacher_id']],
                         email_roles=(),defer_external=True)
        except Exception:
            notification_queued=False
            app.logger.exception('Séance %s déplacée : notification de retrait non mise en file',lid)
    try:
        audit('lesson.updated',str(lid)+(':changed' if changed else ':unchanged'))
    except Exception:
        app.logger.exception('Séance %s enregistrée mais audit non journalisé',lid)
    result_message=('Séance modifiée en brouillon ; aucune notification envoyée.'
                    if changed and not notification_required else
                    'Séance modifiée. Notifications en attente de traitement.'
                    if notification_required and notification_queued else
                    'Séance modifiée, mais la notification n’a pas pu être mise en file. Contactez le support.'
                    if notification_required else 'Aucun changement détecté : aucune notification envoyée.')
    if request.headers.get('Accept','').startswith('application/json'):
        return jsonify({'ok':True,'message':result_message,'changed':changed})
    flash(result_message,'success')
    return redirect(url_for('planning'))

@app.post('/lessons/bulk')
@roles('admin','administratif')
def lessons_bulk():
    chosen=request.form.getlist('lesson_ids')
    action=request.form.get('action','')
    if action not in ('delete','modify') or not chosen or len(chosen)>200 or any(not v.isdigit() for v in chosen):abort(400)
    ids=list(dict.fromkeys(int(v) for v in chosen))
    if action=='modify':
        try:
            day_offset=int(request.form.get('day_offset','0'))
            minute_offset=int(request.form.get('minute_offset','0'))
            if abs(day_offset)>365 or abs(minute_offset)>1440 or minute_offset%30:raise ValueError()
        except ValueError:abort(400,'Décalage invalide')
        new_room=request.form.get('room','').strip()
        if len(new_room)>80:abort(400)
        update_room=bool(request.form.get('change_room'))
        if not (day_offset or minute_offset or update_room):abort(400,'Aucune modification sélectionnée')
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        qs=','.join('?' for _ in ids)
        rows=c.execute(f"""SELECT l.*,co.class_id FROM lessons l JOIN courses co ON co.id=l.course_id
                       WHERE l.school_id=? AND l.id IN ({qs})""",(school_id(),*ids)).fetchall()
        if len(rows)!=len(ids):abort(403)
        if any(not lesson_editable(c,row) for row in rows):
            flash('Opération refusée : une séance est réalisée, déclarée, annulée ou possède des présences.','error')
            return redirect(url_for('planning'))
        planned=[]
        if action=='modify':
            for row in rows:
                try:
                    start=datetime.datetime.fromisoformat(row['starts_at'])+datetime.timedelta(days=day_offset,minutes=minute_offset)
                    end=datetime.datetime.fromisoformat(row['ends_at'])+datetime.timedelta(days=day_offset,minutes=minute_offset)
                except (ValueError,OverflowError):abort(400)
                if start.date()!=end.date():abort(400,'Une séance ne peut pas franchir minuit')
                planned.append({'id':row['id'],'start':start.strftime('%Y-%m-%dT%H:%M'),'end':end.strftime('%Y-%m-%dT%H:%M'),
                         'room':new_room if update_room else row['room'] or '', 'class_id':row['class_id'],'teacher_id':row['teacher_id']})
            changed_items=[item for item in planned if any(
                row['id']==item['id'] and
                (row['starts_at']!=item['start'] or row['ends_at']!=item['end']
                 or (row['room'] or '')!=item['room']) for row in rows)]
            if not changed_items:
                flash('Aucune modification réelle : aucun message envoyé.','success')
                return redirect(url_for('planning'))
            assert_lesson_schedule_available(c,planned,set(ids))
            for item in changed_items:
                c.execute('UPDATE lessons SET starts_at=?,ends_at=?,room=? WHERE id=? AND school_id=?',
                          (item['start'],item['end'],item['room'],item['id'],school_id()))
        else:
            c.execute(f'DELETE FROM lessons WHERE school_id=? AND id IN ({qs})',(school_id(),*ids))
    affected=[row for row in rows if action=='delete' or any(item['id']==row['id'] for item in changed_items)]
    schedule_affected=[row for row in affected if action=='modify' and any(
        item['id']==row['id'] and (row['starts_at']!=item['start'] or row['ends_at']!=item['end'])
        for item in changed_items)]
    # Room-only edits do not trigger email. Student emails are limited to rescheduled lessons.
    visible_affected=[row for row in affected if planning_lesson_visible(row)]
    if visible_affected:
        notify_event([row['course_id'] for row in visible_affected],str(len(visible_affected))+' séance(s) '+('supprimée(s)' if action=='delete' else 'modifiée(s)')+' dans le planning.','/planning',teacher_ids=[row['teacher_id'] for row in visible_affected],email_roles=())
    audit('lessons.bulk.'+action,','.join(map(str,ids)))
    flash(f'{len(ids)} séance(s) '+('supprimée(s)' if action=='delete' else 'modifiée(s)')+'.','success')
    return redirect(url_for('planning'))

@app.post('/lessons/<int:lid>/declare')
@roles('enseignant','admin','administratif')
def declare(lid):
    u=current_user();les=one('SELECT * FROM lessons WHERE id=? AND school_id=?',(lid,school_id()))
    if not les or (u['role']=='enseignant' and
       (les['teacher_id']!=u['id'] or not planning_lesson_visible(les))):abort(403)
    # Validation allowed only from 15 minutes before the scheduled end, in school time.
    window_start=datetime.datetime.fromisoformat(les['ends_at'])-datetime.timedelta(minutes=15)
    now_abidjan=datetime.datetime.now(ZoneInfo('Africa/Abidjan')).replace(tzinfo=None)
    if now_abidjan<window_start:abort(400,'Validation disponible 15 minutes avant la fin')
    if les['status'] in ('realisee','partielle','non_effectuee','annulee','reportee'):
        abort(400,'Séance déjà déclarée ou annulée')
    status=request.form.get('status')
    if status not in ('realisee','partielle','non_effectuee'):abort(400)
    mins=int(request.form.get('actual_minutes','0')) if status!='non_effectuee' else 0
    if (status!='non_effectuee' and mins<=0) or mins>24*60:abort(400)
    if status=='non_effectuee' and not request.form.get('comment','').strip():abort(400,'Motif obligatoire')
    execute('UPDATE lessons SET status=?,actual_minutes=?,comment=? WHERE id=?',(status,mins,request.form.get('comment',''),lid))
    if status=='non_effectuee' and planning_lesson_visible(les):
        notify_event([les['course_id']],'Séance non effectuée : '+les['starts_at']+' — '+request.form.get('comment','').strip()[:350],'/planning',teacher_ids=[les['teacher_id']])
    elif status=='partielle' and planning_lesson_visible(les):
        notify_event([les['course_id']],'Séance partiellement réalisée : '+les['starts_at']+'.','/planning',teacher_ids=[les['teacher_id']])
    audit('lesson.declared',str(lid)+':'+status)
    flash('Séance déclarée.','success');return redirect(url_for('planning'))

@app.post('/lessons/<int:lid>/delete')
@roles('admin','administratif')
def delete_lesson(lid):
    """Delete an occurrence or a tracked recurring series within one school.

    Historical/declared lessons are hidden instead of destroyed so that grades,
    attendance, taught hours and audit evidence remain accessible.
    """
    scope=request.form.get('scope','occurrence')
    if scope not in ('occurrence','series'):abort(400,'Portée de suppression invalide')
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        lesson=editable_lesson_row(c,lid)
        if not lesson:abort(404)
        writable_academic_class(lesson['class_id'],allow_draft=True)
        if scope=='series':
            if not lesson['series_id']:abort(400,'Cette séance ne fait pas partie d’une série identifiée')
            rows=c.execute("""SELECT l.*,co.class_id FROM lessons l
                JOIN courses co ON co.id=l.course_id AND co.school_id=l.school_id
                WHERE l.school_id=? AND l.series_id=? AND l.hidden_from_planning=0""",
                (school_id(),lesson['series_id'])).fetchall()
        else:
            rows=[lesson]
        # A recurring series must not silently cross an academic-year boundary
        # where archived records are immutable.
        for row in rows:writable_academic_class(row['class_id'],allow_draft=True)
        hard_deleted=0
        hidden=0
        for row in rows:
            has_attendance=bool(c.execute(
                'SELECT 1 FROM attendance WHERE lesson_id=? LIMIT 1',(row['id'],)).fetchone())
            has_history=(row['status']!='programmee' or row['validated']
                         or row['actual_minutes'] or has_attendance
                         or datetime.datetime.fromisoformat(row['starts_at'])<=
                         datetime.datetime.now(ZoneInfo('Africa/Abidjan')).replace(tzinfo=None))
            if has_history:
                c.execute('UPDATE lessons SET hidden_from_planning=1 WHERE id=? AND school_id=?',
                          (row['id'],school_id()))
                hidden+=1
            else:
                c.execute('DELETE FROM lessons WHERE id=? AND school_id=?',(row['id'],school_id()))
                hard_deleted+=1
    visible_rows=[row for row in rows if planning_lesson_visible(row)]
    if visible_rows:
        notify_event([row['course_id'] for row in visible_rows],
                     f'{len(visible_rows)} séance(s) retirée(s) du planning.',
                     '/planning',teacher_ids=[row['teacher_id'] for row in visible_rows],
                     email_roles=(),defer_external=True)
    audit('lesson.deleted_from_planning',f'{lid}:{scope}:removed={hard_deleted}:hidden={hidden}')
    message=(f'{hard_deleted+hidden} séance(s) retirée(s) du planning.'+
             (' Les historiques pédagogiques ont été conservés.' if hidden else ''))
    if request.accept_mimetypes.best=='application/json':
        return jsonify(ok=True,message=message,deleted=hard_deleted,hidden=hidden)
    flash(message,'success')
    return redirect(url_for('planning'))


@app.post('/lessons/<int:lid>/hide-cancelled')
@roles('admin','administratif')
def hide_cancelled_lesson(lid):
    lesson=one('SELECT id,status FROM lessons WHERE school_id=? AND id=?',(school_id(),lid))
    if not lesson:abort(404)
    if lesson['status']!='annulee':abort(400,'Seules les séances annulées peuvent être retirées du calendrier')
    execute('UPDATE lessons SET hidden_from_planning=1 WHERE id=? AND school_id=? AND status=?',(lid,school_id(),'annulee'))
    audit('lesson.cancelled_hidden_from_planning',str(lid))
    flash('Séance annulée retirée du calendrier. Son historique reste conservé.','success')
    return redirect(url_for('planning'))

@app.post('/lessons/<int:lid>/cancel')
@roles('enseignant','admin','administratif')
def cancel_lesson(lid):
    u=current_user()
    lesson=one('SELECT * FROM lessons WHERE id=? AND school_id=?',(lid,school_id()))
    if not lesson or (u['role']=='enseignant' and lesson['teacher_id']!=u['id']):abort(403)
    reason=request.form.get('reason','').strip()
    if len(reason)>1500 or (u['role']=='enseignant' and not reason):abort(400,'Motif d’annulation obligatoire pour les enseignants')
    if lesson['status'] in ('realisee','partielle'):abort(400,'Impossible d’annuler une séance déjà déclarée')
    if lesson['status']=='annulee':flash('Séance déjà annulée : aucune nouvelle notification.','error');return redirect(url_for('planning'))
    execute("UPDATE lessons SET status='annulee',actual_minutes=0,comment=? WHERE id=? AND school_id=?",(reason,lid,school_id()))
    if planning_lesson_visible(lesson):
        notify_event([lesson['course_id']],'Séance annulée : '+lesson['starts_at']+((' — '+reason[:350]) if reason else ''),'/planning',teacher_ids=[lesson['teacher_id']],email_roles=('etudiant',))
    audit('lesson.cancelled',f'{lid}:{reason}')
    flash('Séance annulée. '+('Les utilisateurs concernés ont été notifiés.' if planning_lesson_visible(lesson)
          else 'Elle reste invisible dans le brouillon, sans notification.'),'success')
    return redirect(url_for('planning'))

# Evaluation corrections are separated from subjects and unpublished by default.
with db() as c:
    c.execute("""CREATE TABLE IF NOT EXISTS assessment_corrections(
        assessment_id INTEGER PRIMARY KEY REFERENCES assessments(id) ON DELETE CASCADE,
        school_id INTEGER NOT NULL REFERENCES schools(id),
        author_id INTEGER NOT NULL REFERENCES users(id),
        body TEXT NOT NULL DEFAULT '',
        filename TEXT,
        stored_name TEXT,
        mime_type TEXT,
        bytes_size INTEGER NOT NULL DEFAULT 0,
        published INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")

CORRECTION_ROOT=UPLOAD_DIR/'assessment_corrections'
CORRECTION_MIMES={
    '.pdf':'application/pdf',
    '.docx':'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    '.png':'image/png','.jpg':'image/jpeg','.jpeg':'image/jpeg',
}
CORRECTION_MAX_BYTES=10*1024*1024


def correction_target(sid,stored_name):
    if not stored_name or not re.fullmatch(r'[0-9a-f]{32}',stored_name):abort(404)
    return CORRECTION_ROOT/str(sid)/stored_name


def correction_assessment(aid,write=False):
    u=current_user()
    if not u or not u['school_id']:abort(403)
    item=one("""SELECT a.id,a.title,a.course_id,c.class_id,c.teacher_id,cl.year_id,
                       a.school_id FROM assessments a
                JOIN courses c ON c.id=a.course_id AND c.school_id=a.school_id
                JOIN classes cl ON cl.id=c.class_id AND cl.school_id=c.school_id
                WHERE a.id=? AND a.school_id=?""",(aid,school_id()))
    if not item:abort(404)
    if u['role'] in ('admin','administratif'):
        if write and u['role']!='admin':abort(403)
    elif u['role']=='enseignant':
        if item['teacher_id']!=u['id']:abort(403)
    elif u['role']=='etudiant' and not write:
        membership=one("""SELECT 1 FROM enrollments
            WHERE school_id=? AND class_id=? AND year_id=? AND student_id=?""",
            (school_id(),item['class_id'],item['year_id'],u['id']))
        if not membership:abort(403)
    else:abort(403)
    return item


@app.route('/assessments/<int:aid>/correction',methods=['GET','POST'])
@roles('enseignant','admin')
def assessment_correction_edit(aid):
    checked=correction_assessment(aid,write=True)
    if request.method=='POST':writable_academic_class(checked['class_id'],allow_draft=True)
    existing=one('SELECT * FROM assessment_corrections WHERE assessment_id=? AND school_id=?',
                 (aid,school_id()))
    if request.method=='GET':
        return render_template('assessment_correction.html',item=correction_assessment(aid),
                               correction=existing)
    body=request.form.get('body','').strip()
    action=request.form.get('action','save')
    if action not in ('save','publish','unpublish','delete_file') or len(body)>20000:
        abort(400,'Correction invalide')
    supplied=request.files.get('correction_file')
    has_file=bool(supplied and supplied.filename)
    new_file=None
    if has_file:
        filename=supplied.filename.replace('\\','/').split('/')[-1].strip()
        ext=Path(filename).suffix.lower()
        if (ext not in CORRECTION_MIMES or not filename or len(filename)>200 or
                any(ord(ch)<32 for ch in filename)):
            abort(400,'Format de correction non autorisé')
        raw=supplied.stream.read(CORRECTION_MAX_BYTES+1)
        if not raw or len(raw)>CORRECTION_MAX_BYTES:abort(400,'Correction limitée à 10 Mo')
        if ((ext=='.pdf' and not raw.startswith(b'%PDF-')) or
            (ext in ('.jpg','.jpeg') and not raw.startswith(bytes((255,216,255)))) or
            (ext=='.png' and not raw.startswith(bytes((137,80,78,71,13,10,26,10)))) or
            (ext=='.docx' and not raw.startswith(b'PK'))):
            abort(400,'Contenu non conforme au format annoncé')
        stored_name=secrets.token_hex(16)
        target=correction_target(school_id(),stored_name)
        target.parent.mkdir(parents=True,exist_ok=True)
        with target.open('xb') as out:out.write(raw)
        new_file=(filename,stored_name,CORRECTION_MIMES[ext],len(raw))
    remaining_file=(new_file or (existing and existing['stored_name'] and action!='delete_file'))
    if action=='publish' and not (body or remaining_file):
        if new_file:correction_target(school_id(),new_file[1]).unlink(missing_ok=True)
        abort(400,'Ajoutez du texte ou un document avant de publier la correction')
    prior_file=existing['stored_name'] if existing else None
    try:
        with db() as c:
            if existing:
                changed_file=(action=='delete_file' or bool(new_file))
                fields=new_file if new_file else (None,None,None,0) if action=='delete_file' else (
                    existing['filename'],existing['stored_name'],existing['mime_type'],existing['bytes_size'])
                visible=1 if action=='publish' else 0 if action=='unpublish' or not (body or fields[1]) else existing['published']
                c.execute("""UPDATE assessment_corrections
                    SET body=?,filename=?,stored_name=?,mime_type=?,bytes_size=?,published=?,author_id=?,updated_at=CURRENT_TIMESTAMP
                    WHERE school_id=? AND assessment_id=?""",
                    (body,*fields,visible,current_user()['id'],school_id(),aid))
            else:
                fields=new_file if new_file else (None,None,None,0)
                c.execute("""INSERT INTO assessment_corrections
                    (assessment_id,school_id,author_id,body,filename,stored_name,mime_type,bytes_size,published)
                    VALUES (?,?,?,?,?,?,?,?,?)""",
                    (aid,school_id(),current_user()['id'],body,*fields,int(action=='publish')))
    except Exception:
        if new_file:correction_target(school_id(),new_file[1]).unlink(missing_ok=True)
        raise
    if prior_file and (new_file or action=='delete_file'):
        correction_target(school_id(),prior_file).unlink(missing_ok=True)
    audit('assessment.correction.'+action,str(aid))
    flash('Correction enregistrée'+(' et publiée.' if action=='publish' else ' et dépubliée.' if action=='unpublish' else '.'),'success')
    return redirect(url_for('assessment_correction_edit',aid=aid))


@app.get('/assessments/<int:aid>/correction/file')
@roles('enseignant','admin','administratif','etudiant')
def assessment_correction_file(aid):
    correction_assessment(aid)
    row=one('SELECT * FROM assessment_corrections WHERE school_id=? AND assessment_id=?',
            (school_id(),aid))
    if not row or not row['stored_name']:abort(404)
    if current_user()['role']=='etudiant' and not row['published']:abort(404)
    target=correction_target(school_id(),row['stored_name'])
    if not target.is_file():abort(404)
    preview=request.args.get('preview')=='1' and row['mime_type'] in (
        'application/pdf','image/png','image/jpeg')
    response=send_file(target,mimetype=row['mime_type'],download_name=row['filename'],
                       as_attachment=not preview,conditional=False)
    response.headers['Cache-Control']='private,no-store'
    response.headers['X-Content-Type-Options']='nosniff'
    response.headers['X-Frame-Options']='SAMEORIGIN'
    return response


@app.get('/assessments/<int:aid>/attachment')
@login_required
def assessment_attachment(aid):
    a=one("""SELECT a.attachment_name,a.attachment_blob,a.attachment_mime,a.published,c.class_id,c.teacher_id,cl.parents_enabled
           FROM assessments a JOIN courses c ON c.id=a.course_id JOIN classes cl ON cl.id=c.class_id
           WHERE a.id=? AND a.school_id=?""",(aid,school_id()))
    if not a or not a['attachment_blob']:abort(404)
    u=current_user()
    if u['role']=='superadmin':abort(403)
    if u['role'] in ('etudiant','parent') and not a['published']:abort(404)
    if u['role']=='enseignant' and a['teacher_id']!=u['id']:abort(403)
    if u['role']=='etudiant' and not one('SELECT id FROM enrollments WHERE school_id=? AND class_id=? AND student_id=?',(school_id(),a['class_id'],u['id'])):abort(403)
    if u['role']=='parent' and (not a['parents_enabled'] or not one("""SELECT p.id FROM parent_links p JOIN enrollments e ON e.student_id=p.student_id WHERE p.school_id=? AND p.parent_id=? AND p.active=1 AND e.class_id=?""",(school_id(),u['id'],a['class_id']))):abort(403)
    response=send_file(io.BytesIO(a['attachment_blob']),download_name=a['attachment_name'],mimetype=a['attachment_mime'],as_attachment=True)
    response.headers['X-Content-Type-Options']='nosniff'
    return response

def parse_assessment_due_fields(form,allow_date_only=False):
    """Deadline expressed in Abidjan local time; legacy date-only deadlines remain valid."""
    date_value=form.get('due_date','').strip()
    time_value=form.get('due_time','').strip()
    if not date_value:
        if time_value:abort(400,'Saisissez une date pour définir une heure limite.')
        return None,None
    try:
        date_value=datetime.date.fromisoformat(date_value).isoformat()
        if not time_value:
            if allow_date_only:return date_value,None
            abort(400,'Indiquez une heure limite pour cette évaluation.')
        parsed=datetime.time.fromisoformat(time_value)
        if parsed.second or parsed.microsecond:raise ValueError()
        time_value=parsed.strftime('%H:%M')
    except ValueError:
        abort(400,'Date ou heure limite invalide.')
    return date_value,time_value


def assessment_deadline_passed(due_date,due_time,now=None):
    """True from the deadline minute onward (Africa/Abidjan, UTC+0).
    Older date-only assessments keep their inclusive end-of-day deadline."""
    if not due_date:return False
    now=now or datetime.datetime.now(ZoneInfo('Africa/Abidjan'))
    try:
        day=datetime.date.fromisoformat(due_date)
        if due_time:
            clock=datetime.time.fromisoformat(due_time)
            deadline=datetime.datetime.combine(day,clock,tzinfo=ZoneInfo('Africa/Abidjan'))
            return now>=deadline
        return now.date()>day
    except (ValueError,TypeError):
        return True


def prepare_assessment_uploads(uploads):
    """Validate documents before any database mutation, for creation and editing."""
    uploads=[file for file in uploads if file and file.filename]
    if len(uploads)>5:abort(400,'Maximum 5 documents par évaluation')
    prepared=[]
    for file in uploads:
        filename=secure_filename(file.filename)
        data=file.read(3*1024*1024+1)
        if not filename or not data or len(data)>3*1024*1024:
            abort(400,'Chaque document doit être non vide et ne pas dépasser 3 Mo')
        if data.startswith(b'%PDF-'):mime='application/pdf'
        elif data.startswith(bytes([137,80,78,71,13,10,26,10])):mime='image/png'
        elif data.startswith(bytes([255,216,255])):mime='image/jpeg'
        elif data.startswith(b'PK') and filename.lower().endswith('.docx'):mime='application/vnd.openxmlformats-officedocument.wordprocessingml.document'
        else:abort(400,'Formats autorisés : PDF, DOCX, PNG et JPEG')
        prepared.append((filename,mime,data))
    if sum(len(data) for _,_,data in prepared)>10*1024*1024:
        abort(400,'La taille totale des documents ne doit pas dépasser 10 Mo')
    return prepared


@app.route('/assessments/<int:aid>/edit',methods=['GET','POST'])
@roles('enseignant','admin','administratif')
def assessment_edit(aid):
    u=current_user()
    item=one("""SELECT a.*,c.teacher_id,c.name course_name,c.class_id FROM assessments a JOIN courses c ON c.id=a.course_id
           WHERE a.id=? AND a.school_id=?""",(aid,school_id()))
    if not item:abort(404)
    if u['role']=='enseignant' and item['teacher_id']!=u['id']:abort(403)
    period=one('SELECT locked FROM periods WHERE school_id=? AND class_id=? ORDER BY id DESC LIMIT 1',(school_id(),item['class_id']))
    if period and period['locked']:abort(403,'Période verrouillée : réouverture nécessaire')
    if request.method=='POST':
        writable_academic_class(item['class_id'],allow_draft=True)
        title=request.form.get('title','').strip()
        kind=request.form.get('kind','').strip()
        description=request.form.get('description','').strip()
        due,due_time=parse_assessment_due_fields(request.form,allow_date_only=(bool(item['due_date']) and not item['due_time'] and request.form.get('due_date','').strip()==item['due_date']))
        try:
            coef=float(request.form.get('coefficient',''))
            if not 0<coef<=100:raise ValueError()
        except ValueError:abort(400)
        if not title or len(title)>200 or len(description)>10000 or kind not in ('Devoir','Contrôle continu','Examen','Projet'):abort(400)
        prepared=prepare_assessment_uploads(request.files.getlist('documents'))
        remove_values=request.form.getlist('remove_documents')
        try:
            remove_ids={int(v) for v in remove_values}
            if len(remove_ids)!=len(remove_values) or any(v<=0 for v in remove_ids):
                abort(400,'Pièces jointes à retirer invalides')
        except (ValueError,TypeError):
            abort(400,'Pièces jointes à retirer invalides')
        with db() as c:
            existing=c.execute('SELECT id,LENGTH(content) AS size FROM assessment_files WHERE assessment_id=?',(aid,)).fetchall()
            existing_ids={row['id'] for row in existing}
            if not remove_ids.issubset(existing_ids):
                abort(400,'Une pièce jointe ne fait pas partie de cette évaluation')
            kept=[row for row in existing if row['id'] not in remove_ids]
            if len(kept)+len(prepared)>5:
                abort(400,'Maximum 5 documents par évaluation : retirez un document avant d’en ajouter')
            if sum(int(row['size'] or 0) for row in kept)+sum(len(data) for _,_,data in prepared)>10*1024*1024:
                abort(400,'La taille totale des documents ne doit pas dépasser 10 Mo')
            c.execute('UPDATE assessments SET title=?,kind=?,due_date=?,due_time=?,description=?,coefficient=? WHERE id=? AND school_id=?',
                      (title,kind,due,due_time,description,coef,aid,school_id()))
            for fid in remove_ids:
                c.execute('DELETE FROM assessment_files WHERE id=? AND assessment_id=?',(fid,aid))
            for filename,mime,data in prepared:
                c.execute('INSERT INTO assessment_files(assessment_id,filename,mime,content) VALUES (?,?,?,?)',
                          (aid,filename,mime,data))
        notify_event([item['course_id']],'Évaluation modifiée : '+title+' ('+item['course_name']+').','/assessments',teacher_ids=[item['teacher_id']])
        audit('assessment.updated',str(aid))
        flash('Évaluation modifiée.','success')
        return redirect(url_for('assessments'))
    files=allrows('SELECT id,filename FROM assessment_files WHERE assessment_id=? ORDER BY id',(aid,))
    return render_template('assessment_edit.html',item=item,documents=files)

@app.get('/assessments/files/<int:fid>')
@login_required
def assessment_file(fid):
    file=one("""SELECT af.filename,af.mime,af.content,a.id aid,a.published,c.class_id,c.teacher_id,cl.parents_enabled
                FROM assessment_files af JOIN assessments a ON a.id=af.assessment_id
                JOIN courses c ON c.id=a.course_id JOIN classes cl ON cl.id=c.class_id
                WHERE af.id=? AND a.school_id=?""",(fid,school_id()))
    if not file:abort(404)
    u=current_user()
    if u['role']=='superadmin':abort(403)
    if u['role'] in ('etudiant','parent') and not file['published']:abort(404)
    if u['role']=='enseignant' and file['teacher_id']!=u['id']:abort(403)
    if u['role']=='etudiant' and not one('SELECT id FROM enrollments WHERE school_id=? AND class_id=? AND student_id=?',(school_id(),file['class_id'],u['id'])):abort(403)
    if u['role']=='parent' and (not file['parents_enabled'] or not one("""SELECT p.id FROM parent_links p JOIN enrollments e ON e.student_id=p.student_id
         WHERE p.school_id=? AND p.parent_id=? AND p.active=1 AND e.class_id=?""",(school_id(),u['id'],file['class_id']))):abort(403)
    response=send_file(io.BytesIO(file['content']),download_name=file['filename'],mimetype=file['mime'],as_attachment=True)
    response.headers['X-Content-Type-Options']='nosniff'
    return response

# Private student assessment submissions. One replaceable file per student and evaluation.
SUBMISSION_ROOT=UPLOAD_DIR/'assessment_submissions'
SUBMISSION_MAX_BYTES=15*1024*1024
SUBMISSION_MIMES={
    '.pdf':'application/pdf','.docx':'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    '.doc':'application/msword','.odt':'application/vnd.oasis.opendocument.text',
    '.txt':'text/plain','.html':'text/plain','.htm':'text/plain',
    '.css':'text/plain','.py':'text/plain','.js':'text/plain',
    '.json':'application/json','.csv':'text/plain','.sql':'text/plain',
    '.zip':'application/zip','.png':'image/png','.jpg':'image/jpeg','.jpeg':'image/jpeg',
    '.xlsx':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
}


def submission_assessment(aid):
    row=one("""SELECT a.id,a.title,a.due_date,a.due_time,a.published,a.school_id,
           c.class_id,c.teacher_id,cl.year_id,y.status AS year_status
           FROM assessments a JOIN courses c ON c.id=a.course_id AND c.school_id=a.school_id
           JOIN classes cl ON cl.id=c.class_id AND cl.school_id=a.school_id
           JOIN years y ON y.id=cl.year_id AND y.school_id=a.school_id
           WHERE a.id=? AND a.school_id=?""",(aid,school_id()))
    if not row:abort(404)
    return row


def submission_authorized(item,student_id):
    return bool(one("""SELECT 1 FROM enrollments e JOIN users u
                  ON u.id=e.student_id AND u.school_id=e.school_id
                  WHERE e.school_id=? AND e.class_id=? AND e.year_id=?
                  AND e.student_id=? AND u.role='etudiant' AND u.active=1""",
                  (school_id(),item['class_id'],item['year_id'],student_id)))


def submission_path(sid,stored):
    if not isinstance(stored,str) or not re.fullmatch(r'[0-9a-f]{32}',stored):
        abort(404)
    return SUBMISSION_ROOT/str(sid)/stored


def validate_submission_file(upload):
    if not upload or not upload.filename:abort(400,'Sélectionnez un fichier à remettre')
    filename=upload.filename.replace('\\','/').split('/')[-1].strip()
    extension=Path(filename).suffix.lower()
    if (not filename or len(filename)>180 or extension not in SUBMISSION_MIMES
        or any(ord(ch)<32 or ord(ch)==127 for ch in filename)):
        abort(400,'Nom ou format du fichier non autorisé')
    raw=upload.stream.read(SUBMISSION_MAX_BYTES+1)
    if not raw or len(raw)>SUBMISSION_MAX_BYTES:
        abort(400,'Le fichier doit être non vide et ne pas dépasser 15 Mo')
    if extension=='.pdf' and not raw.startswith(b'%PDF-'):abort(400,'PDF invalide')
    if extension=='.png' and not raw.startswith(bytes((137,80,78,71,13,10,26,10))):
        abort(400,'PNG invalide')
    if extension in ('.jpg','.jpeg') and not raw.startswith(bytes((255,216,255))):
        abort(400,'Image JPEG invalide')
    if extension in ('.docx','.xlsx'):
        try:validate_office_archive(raw,extension[1:])
        except ValueError:abort(400,'Document Office invalide')
    if extension=='.zip':
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                members=archive.infolist()
                if len(members)>1000 or sum(i.file_size for i in members)>50*1024*1024:
                    abort(400,'Archive ZIP trop volumineuse')
                if any(i.flag_bits&1 or i.filename.startswith('/') or
                       '..' in i.filename.replace('\\','/').split('/') for i in members):
                    abort(400,'Archive ZIP non sécurisée')
                if archive.testzip() is not None:abort(400,'Archive ZIP endommagée')
        except (zipfile.BadZipFile,RuntimeError,OSError):
            abort(400,'Archive ZIP invalide')
    return filename,raw,SUBMISSION_MIMES[extension]


@app.post('/assessments/<int:aid>/submit')
@roles('etudiant')
def assessment_submit(aid):
    item=submission_assessment(aid)
    u=current_user()
    if not item['published'] or not submission_authorized(item,u['id']):abort(403)
    if item['year_status']!='active':abort(403,'Année scolaire non ouverte aux remises')
    if assessment_deadline_passed(item['due_date'],item['due_time']):
        abort(403,'La date et l’heure limites de remise sont dépassées.')
    filename,raw,mime=validate_submission_file(request.files.get('submission_file'))
    # Re-check after receiving the file, so an upload spanning the deadline is rejected.
    if assessment_deadline_passed(item['due_date'],item['due_time']):
        abort(403,'La date et l’heure limites de remise sont dépassées.')
    stored=secrets.token_hex(16)
    target=submission_path(school_id(),stored)
    target.parent.mkdir(parents=True,exist_ok=True)
    with target.open('xb') as stream:stream.write(raw)
    prior=one('SELECT filepath FROM submissions WHERE assessment_id=? AND student_id=?',
              (aid,u['id']))
    try:
        with db() as c:
            c.execute("""INSERT INTO submissions(assessment_id,student_id,filename,filepath,created_at)
                VALUES (?,?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(assessment_id,student_id) DO UPDATE SET
                filename=excluded.filename,filepath=excluded.filepath,created_at=CURRENT_TIMESTAMP""",
                (aid,u['id'],filename,stored))
    except Exception:
        target.unlink(missing_ok=True)
        raise
    if prior and re.fullmatch(r'[0-9a-f]{32}',prior['filepath'] or ''):
        submission_path(school_id(),prior['filepath']).unlink(missing_ok=True)
    audit('assessment.submission',f'{aid}:{u["id"]}')
    flash('Votre travail a été déposé avec succès.','success')
    return redirect(url_for('assessments'))


@app.get('/assessments/<int:aid>/submissions/<int:student_id>/download')
@roles('etudiant','enseignant','admin','administratif')
def assessment_submission_download(aid,student_id):
    item=submission_assessment(aid)
    u=current_user()
    if u['role']=='etudiant':
        if student_id!=u['id'] or not submission_authorized(item,u['id']):abort(403)
    elif u['role']=='enseignant' and item['teacher_id']!=u['id']:
        abort(403)
    if u['role'] not in ('etudiant','enseignant','admin','administratif'):abort(403)
    submission=one("""SELECT s.filename,s.filepath FROM submissions s
        JOIN users student ON student.id=s.student_id AND student.school_id=?
        WHERE s.assessment_id=? AND s.student_id=?""",(school_id(),aid,student_id))
    if not submission:abort(404)
    path=submission_path(school_id(),submission['filepath'])
    if not path.is_file():abort(404)
    ext=Path(submission['filename']).suffix.lower()
    response=send_file(path,download_name=submission['filename'],
                       mimetype=SUBMISSION_MIMES.get(ext,'application/octet-stream'),
                       as_attachment=True,conditional=False)
    response.headers['Cache-Control']='private,no-store'
    response.headers['X-Content-Type-Options']='nosniff'
    response.headers['Content-Security-Policy']="default-src 'none'; sandbox"
    return response


@app.route('/assessments',methods=['GET','POST'])
@login_required
def assessments():
    u=current_user()
    if u['role']=='superadmin':abort(403)
    if request.method=='POST':
        if u['role'] not in ('enseignant','admin','administratif'):abort(403)
        course_id=request.form.get('course_id')
        course=one('SELECT * FROM courses WHERE id=? AND school_id=?',(course_id,school_id()))
        if course:writable_academic_class(course['class_id'],allow_draft=True)
        if not course or (u['role']=='enseignant' and course['teacher_id']!=u['id']):abort(403)
        title=request.form.get('title','').strip()
        description=request.form.get('description','').strip()
        try:
            coeff=float(request.form.get('coefficient','1'))
            if not (0<coeff<=100):raise ValueError()
        except (ValueError,TypeError):abort(400,'Coefficient invalide')
        if not title or len(title)>200 or len(description)>10000:abort(400)
        due_date,due_time=parse_assessment_due_fields(request.form)
        prepared=prepare_assessment_uploads(request.files.getlist('documents') or request.files.getlist('document'))
        with db() as c:
            aid=c.execute('''INSERT INTO assessments(school_id,course_id,title,kind,due_date,due_time,description,coefficient)
                VALUES (?,?,?,?,?,?,?,?)''',(school_id(),course_id,title,request.form.get('kind','Devoir'),due_date,due_time,description,coeff)).lastrowid
            for filename,mime,data in prepared:
                c.execute('INSERT INTO assessment_files(assessment_id,filename,mime,content) VALUES (?,?,?,?)',(aid,filename,mime,data))
        notify_event([course_id],'Nouvelle évaluation : '+title+' ('+course['name']+').','/assessments',teacher_ids=[course['teacher_id']])
        audit('assessment.created',title);flash('Évaluation créée.','success')
        return redirect(url_for('assessments'))
    sql='''SELECT a.id,a.school_id,a.course_id,a.title,a.kind,a.due_date,a.due_time,a.coefficient,a.description,a.attachment_name,c.name course_name,cl.id class_id,cl.name class_name,c.teacher_id,
           (SELECT ac.body FROM assessment_corrections ac WHERE ac.assessment_id=a.id AND ac.school_id=a.school_id) correction_body,
           (SELECT ac.filename FROM assessment_corrections ac WHERE ac.assessment_id=a.id AND ac.school_id=a.school_id) correction_filename,
           (SELECT ac.published FROM assessment_corrections ac WHERE ac.assessment_id=a.id AND ac.school_id=a.school_id) correction_published
           FROM assessments a JOIN courses c ON c.id=a.course_id JOIN classes cl ON cl.id=c.class_id WHERE a.school_id=?''';args=[school_id()]
    if u['role']=='enseignant':sql+=' AND c.teacher_id=?';args.append(u['id'])
    elif u['role']=='etudiant':sql+=' AND EXISTS (SELECT 1 FROM enrollments e WHERE e.class_id=c.class_id AND e.student_id=? AND e.school_id=a.school_id)';args.append(u['id'])
    elif u['role']=='parent':sql+=' AND EXISTS (SELECT 1 FROM parent_links p JOIN enrollments e ON e.student_id=p.student_id WHERE p.parent_id=? AND p.school_id=a.school_id AND e.school_id=a.school_id AND p.active=1 AND e.class_id=c.class_id AND cl.parents_enabled=1)';args.append(u['id'])
    if u['role'] in ('etudiant','parent'):
        sql+=' AND a.published=1'
    selected=selected_academic_year()
    if selected:
        sql+=' AND cl.year_id=?'
        args.append(selected['id'])
    rows=allrows(sql,args)
    scores={}
    if u['role']=='etudiant':
        marks=allrows("""SELECT g.assessment_id,g.value,a.max_score FROM grades g JOIN assessments a ON a.id=g.assessment_id
                         WHERE g.student_id=? AND a.school_id=? AND a.published=1""",(u['id'],school_id()))
        scores={g['assessment_id']:round(g['value']/g['max_score']*20,2) for g in marks if g['max_score']}
    file_rows=allrows("""SELECT af.id,af.assessment_id,af.filename FROM assessment_files af
        JOIN assessments a ON a.id=af.assessment_id WHERE a.school_id=?""",(school_id(),))
    attachments={}
    permitted={row['id'] for row in rows}
    for file in file_rows:
        if file['assessment_id'] in permitted:attachments.setdefault(file['assessment_id'],[]).append(file)
    choices=allrows("""SELECT c.* FROM courses c JOIN classes cl ON cl.id=c.class_id
                   WHERE c.school_id=? AND cl.year_id=?""",
                   (school_id(),selected['id'] if selected else -1))
    if u['role']=='enseignant':choices=[x for x in choices if x['teacher_id']==u['id']]
    submission_rows=allrows("""SELECT s.assessment_id,s.student_id,s.filename,s.created_at,
        st.name student_name FROM submissions s
        JOIN assessments a ON a.id=s.assessment_id AND a.school_id=?
        JOIN users st ON st.id=s.student_id AND st.school_id=a.school_id
        WHERE a.school_id=? ORDER BY s.created_at DESC,s.id DESC""",(school_id(),school_id()))
    submissions={}
    for entry in submission_rows:
        if entry['assessment_id'] in permitted:
            if u['role']=='etudiant' and entry['student_id']!=u['id']:continue
            if u['role']=='parent':continue
            submissions.setdefault(entry['assessment_id'],[]).append(entry)
    return render_template('assessments.html',assessments=rows,courses=choices,attachments=attachments,scores=scores,submissions=submissions,today_ci=datetime.datetime.now(ZoneInfo('Africa/Abidjan')).date().isoformat(),now_ci=datetime.datetime.now(ZoneInfo('Africa/Abidjan')).strftime('%Y-%m-%dT%H:%M'))

def compile_class_report(class_id, student_ids=None):
    """School-scoped report: evaluation weights are internal to subjects;
    subject coefficients are used only for the overall mean."""
    clazz=one("""SELECT c.id,c.name,c.year_id,y.label academic_year FROM classes c
                 JOIN years y ON y.id=c.year_id WHERE c.id=? AND c.school_id=?""",(class_id,school_id()))
    if not clazz:abort(404)
    courses=allrows('SELECT id,name,code,coefficient FROM courses WHERE class_id=? AND school_id=? ORDER BY name',(class_id,school_id()))
    students=allrows("""SELECT DISTINCT u.id,u.name,u.matricule FROM enrollments e JOIN users u ON u.id=e.student_id
                WHERE e.school_id=? AND e.class_id=? AND e.year_id=? ORDER BY u.name""",(school_id(),class_id,clazz['year_id']))
    if student_ids is not None:students=[student for student in students if student['id'] in student_ids]
    evals=allrows("""SELECT a.id,a.course_id,a.title,a.coefficient,a.max_score,a.published FROM assessments a
                   JOIN courses c ON c.id=a.course_id WHERE a.school_id=? AND c.class_id=? ORDER BY a.id""",(school_id(),class_id))
    marks=allrows("""SELECT g.student_id,g.assessment_id,g.value,g.comment FROM grades g JOIN assessments a ON a.id=g.assessment_id
                  JOIN courses c ON c.id=a.course_id WHERE a.school_id=? AND c.class_id=?""",(school_id(),class_id))
    indexed={(g['student_id'],g['assessment_id']):g for g in marks}
    last_period=one("SELECT id,name,published,locked FROM periods WHERE school_id=? AND class_id=? ORDER BY id DESC LIMIT 1",(school_id(),class_id))
    published=bool(last_period and last_period['published'])
    individual={p['student_id'] for p in allrows('SELECT student_id FROM bulletin_publications WHERE school_id=? AND class_id=?',(school_id(),class_id))}
    results=[]
    for student in students:
        subjects=[];general_num=0.;general_den=0.
        for course in courses:
            assessments=[];num=0.;den=0.
            for ev in evals:
                if ev['course_id']!=course['id'] or not ev['published']:continue
                grade=indexed.get((student['id'],ev['id']))
                score=(grade['value']/ev['max_score']*20) if grade and ev['max_score'] else None
                if score is not None:
                    num+=score*ev['coefficient'];den+=ev['coefficient']
                assessments.append({'id':ev['id'],'title':ev['title'],'coefficient':ev['coefficient'],
                                    'score':round(score,2) if score is not None else None,
                                    'comment':grade['comment'] if grade else None})
            mean=round(num/den,2) if den else None
            if mean is not None:
                general_num+=mean*course['coefficient'];general_den+=course['coefficient']
            subjects.append({'id':course['id'],'title':course['name'],'code':course['code'],
                             'coefficient':course['coefficient'],'assessments':assessments,'mean':mean})
        results.append({'student':student,'subjects':subjects,'general':round(general_num/general_den,2) if general_den else None,'published':published or student['id'] in individual})
    return {'clazz':clazz,'courses':courses,'rows':results,'period':last_period,'published':published,
            'academic_year':clazz['academic_year']}

@app.get('/grades/bulletins')
@roles('admin','administratif')
def school_bulletins():
    options=allrows("""SELECT c.id,c.name,y.id year_id,y.label academic_year
               FROM classes c JOIN years y ON y.id=c.year_id WHERE c.school_id=?
               ORDER BY y.label DESC,c.name""",(school_id(),))
    yr=request.args.get('year_id','')
    shown=[r for r in options if not yr or str(r['year_id'])==yr]
    selected=next((r for r in shown if str(r['id'])==request.args.get('class_id','')),shown[0] if shown else None)
    report=compile_class_report(selected['id']) if selected else None
    years=allrows("SELECT id,label FROM years WHERE school_id=? ORDER BY label DESC",(school_id(),))
    return render_template('school_bulletins.html',report=report,options=shown,years=years,
                           selected=selected,chosen_year=yr)

@app.post('/grades/bulletins/publish')
@roles('admin','administratif')
def school_bulletin_publish():
    class_id=request.form.get('class_id','')
    clazz=one('SELECT id FROM classes WHERE id=? AND school_id=?',(class_id,school_id()))
    if not clazz:abort(403)
    writable_academic_class(class_id,allow_draft=True)
    period=one('SELECT id,published FROM periods WHERE class_id=? AND school_id=? ORDER BY id DESC LIMIT 1',(class_id,school_id()))
    if not period:abort(400,'Période à créer avant publication')
    all_student_ids=[r['student_id'] for r in allrows("""SELECT DISTINCT e.student_id FROM enrollments e
        JOIN classes cl ON cl.id=e.class_id AND cl.school_id=e.school_id AND cl.year_id=e.year_id
        JOIN users st ON st.id=e.student_id AND st.school_id=e.school_id AND st.role='etudiant'
        WHERE e.school_id=? AND e.class_id=?""",(school_id(),class_id))]
    selected=request.form.getlist('student_ids')
    if selected and any(not v.isdigit() for v in selected):abort(400)
    ids=list(dict.fromkeys(map(int,selected))) if selected else all_student_ids
    if not ids or any(uid not in all_student_ids for uid in ids):abort(403)
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        c.execute('UPDATE periods SET locked=1 WHERE id=? AND school_id=?',(period['id'],school_id()))
        for uid in ids:
            c.execute('INSERT OR IGNORE INTO bulletin_publications(school_id,class_id,student_id) VALUES (?,?,?)',(school_id(),int(class_id),uid))
        published_count=c.execute('SELECT COUNT(*) n FROM bulletin_publications WHERE school_id=? AND class_id=?',(school_id(),class_id)).fetchone()['n']
        if published_count>=len(all_student_ids):
            c.execute('UPDATE periods SET published=1 WHERE id=? AND school_id=?',(period['id'],school_id()))
    notify(ids,'Votre bulletin est disponible dans Notes et résultats.','/grades')
    audit('report.published',f'{class_id}:{len(ids)}')
    flash(f'{len(ids)} bulletin(s) publié(s) dans les espaces étudiants. Les notes sont verrouillées.','success')
    return redirect(url_for('school_bulletins',class_id=class_id))

@app.get('/grades/bulletins/print')
@roles('admin','administratif')
def bulletin_print():
    clazz=request.args.get('class_id','')
    if not one('SELECT id FROM classes WHERE id=? AND school_id=?',(clazz,school_id())):abort(404)
    requested=request.args.getlist('student_ids')
    if any(not x.isdigit() for x in requested):abort(400)
    chosen=set(map(int,requested)) if requested else None
    report=compile_class_report(clazz,chosen)
    school=one('SELECT name,logo_mime,id FROM schools WHERE id=?',(school_id(),))
    return render_template('print_bulletins.html',report=report,school=school,printed_on=datetime.date.today().strftime('%d/%m/%Y'))

@app.get('/grades/my-bulletin/<int:cid>')
@login_required
def student_bulletin(cid):
    u=current_user()
    student_id=u['id']
    if u['role']=='parent':
        candidate=request.args.get('student_id','')
        if not candidate.isdigit() or not one("""SELECT p.id FROM parent_links p JOIN enrollments e ON e.student_id=p.student_id
            JOIN classes cl ON cl.id=e.class_id WHERE p.parent_id=? AND p.student_id=? AND p.school_id=? AND p.active=1 AND e.class_id=? AND cl.parents_enabled=1""",(u['id'],int(candidate),school_id(),cid)):abort(403)
        student_id=int(candidate)
    elif u['role']!='etudiant':abort(403)
    if not one("""SELECT e.id FROM enrollments e
        JOIN classes cl ON cl.id=e.class_id AND cl.school_id=e.school_id AND cl.year_id=e.year_id
        JOIN users st ON st.id=e.student_id AND st.school_id=e.school_id AND st.role='etudiant'
        WHERE e.school_id=? AND e.student_id=? AND e.class_id=?""",
        (school_id(),student_id,cid)):abort(403)
    report=compile_class_report(cid,{student_id})
    if not report['rows'] or not report['rows'][0]['published']:abort(403,'Bulletin non encore publié par la scolarité')
    school=one('SELECT name,logo_mime,id FROM schools WHERE id=?',(school_id(),))
    return render_template('print_bulletins.html',report=report,school=school,printed_on=datetime.date.today().strftime('%d/%m/%Y'))

@app.route('/grades',methods=['GET','POST'])
@login_required
def grades():
    u=current_user()
    if u['role']=='superadmin':abort(403)
    if request.method=='POST':
        if u['role'] not in ('enseignant','admin','administratif'):abort(403)
        aid=request.form.get('assessment_id');student=request.form.get('student_id')
        try:value=float(request.form.get('value','-1'))
        except (ValueError,TypeError):abort(400,'Note invalide')
        a=one('''SELECT a.*,c.class_id,c.teacher_id,cl.school_id FROM assessments a JOIN courses c ON c.id=a.course_id JOIN classes cl ON cl.id=c.class_id WHERE a.id=? AND a.school_id=?''',(aid,school_id()))
        if not a or (u['role']=='enseignant' and a['teacher_id']!=u['id']) or not (0<=value<=a['max_score']):abort(403)
        writable_academic_class(a['class_id'],allow_draft=True)
        if not one("""SELECT e.id FROM enrollments e
            JOIN classes cl ON cl.id=e.class_id AND cl.school_id=e.school_id AND cl.year_id=e.year_id
            JOIN users st ON st.id=e.student_id AND st.school_id=e.school_id AND st.role='etudiant'
            WHERE e.student_id=? AND e.class_id=? AND e.school_id=?""",
            (student,a['class_id'],school_id())):abort(403)
        period=one('SELECT * FROM periods WHERE class_id=? AND school_id=? ORDER BY id DESC LIMIT 1',(a['class_id'],school_id()))
        if period and period['locked']:
            unlocked=one('SELECT * FROM unlocks WHERE period_id=? AND teacher_id=? AND expires_at>? ORDER BY id DESC LIMIT 1',(period['id'],u['id'],datetime.datetime.now(datetime.timezone.utc).isoformat()))
            if not unlocked:abort(403,'Période verrouillée : réouverture administrative nécessaire')
        existing=one('SELECT * FROM grades WHERE assessment_id=? AND student_id=?',(aid,student))
        if existing:
            execute('UPDATE grades SET value=?,comment=?,updated_at=CURRENT_TIMESTAMP WHERE id=?',(value,request.form.get('comment','')[:2000],existing['id']))
            gid=existing['id']; old=existing['value']
        else:
            gid=execute('INSERT INTO grades(assessment_id,student_id,value,comment) VALUES (?,?,?,?)',(aid,student,value,request.form.get('comment','')[:2000]));old=None
        execute('INSERT INTO grade_history(grade_id,old_value,new_value,actor_id) VALUES (?,?,?,?)',(gid,old,value,u['id']))
        audit('grade.saved',str(gid));flash('Note enregistrée.','success');return redirect(url_for('grades'))
    if u['role'] in ('etudiant','parent'):
        student_id=u['id']
        if u['role']=='parent':
            # Only an authorized parent with a child in an enabled class may see results.
            children=allrows("""SELECT DISTINCT st.id,st.name,st.matricule FROM parent_links p JOIN users st ON st.id=p.student_id
                       JOIN enrollments e ON e.student_id=st.id JOIN classes cl ON cl.id=e.class_id
                       WHERE p.school_id=? AND p.parent_id=? AND p.active=1 AND cl.parents_enabled=1""",(school_id(),u['id']))
            request_id=request.args.get('student_id','')
            child=next((v for v in children if str(v['id'])==request_id),children[0] if children else None)
            if not child:return render_template('student_grades.html',enrollments=[],selected=None,report=None,children=children,selected_student=None)
            student_id=child['id']
        else:children=[];child=None
        enrolls=allrows("""SELECT DISTINCT cl.id,cl.name,y.label,y.id year_id,cl.parents_enabled
                        FROM enrollments e JOIN classes cl ON cl.id=e.class_id JOIN years y ON y.id=e.year_id
                        WHERE e.school_id=? AND e.student_id=? ORDER BY y.label DESC,cl.name""",(school_id(),student_id))
        if u['role']=='parent':enrolls=[v for v in enrolls if v['parents_enabled']]
        selected_year=selected_academic_year()
        if selected_year:
            enrolls=[v for v in enrolls if v['year_id']==selected_year['id']]
        selected=next((v for v in enrolls if str(v['id'])==request.args.get('class_id','')),enrolls[0] if enrolls else None)
        report=compile_class_report(selected['id'],student_ids=[student_id]) if selected else None
        if u['role']=='parent' and report and (not report['rows'] or not report['rows'][0]['published']):
            report=None  # Parents only see officially published results.
        return render_template('student_grades.html',enrollments=enrolls,selected=selected,report=report,
                               children=children,selected_student=child)
    selected_year=selected_academic_year()
    class_rows=allrows("""SELECT cl.id,cl.name,y.label,y.id year_id FROM classes cl JOIN years y ON y.id=cl.year_id
                     WHERE cl.school_id=? AND y.id=? ORDER BY y.label DESC,cl.name""",
                     (school_id(),selected_year['id'] if selected_year else -1))
    if u['role']=='enseignant':
        class_rows=[cl for cl in class_rows if one('SELECT id FROM courses WHERE school_id=? AND class_id=? AND teacher_id=?',(school_id(),cl['id'],u['id']))]
    selected_class=next((v for v in class_rows if str(v['id'])==request.args.get('class_id','')),class_rows[0] if class_rows else None)
    courses=allrows('SELECT id,name FROM courses WHERE school_id=? AND class_id=? ORDER BY name',(school_id(),selected_class['id'])) if selected_class else []
    if u['role']=='enseignant':courses=[c for c in courses if one('SELECT id FROM courses WHERE id=? AND teacher_id=?',(c['id'],u['id']))]
    selected_course=next((c for c in courses if str(c['id'])==request.args.get('course_id','')),courses[0] if courses else None)
    assessments=allrows('SELECT id,title,coefficient FROM assessments WHERE school_id=? AND course_id=? ORDER BY id',(school_id(),selected_course['id'])) if selected_course else []
    selected_assessment=next((v for v in assessments if str(v['id'])==request.args.get('assessment_id','')),assessments[0] if assessments else None)
    return render_template('staff_grades.html',classes=class_rows,selected_class=selected_class,courses=courses,
                           selected_course=selected_course,assessments=assessments,selected_assessment=selected_assessment)
    
@app.route('/grades/entry/<int:aid>',methods=['GET','POST'])
@roles('enseignant','admin','administratif')
def grade_entry(aid):
    a=one("""SELECT a.id,a.title,a.max_score,a.coefficient,c.id course_id,c.class_id,c.teacher_id,c.name course_name,cl.name class_name
             FROM assessments a JOIN courses c ON c.id=a.course_id JOIN classes cl ON cl.id=c.class_id
             WHERE a.id=? AND a.school_id=?""",(aid,school_id()))
    if not a:abort(404)
    u=current_user()
    if u['role']=='enseignant' and a['teacher_id']!=u['id']:abort(403)
    if request.method=='POST':writable_academic_class(a['class_id'],allow_draft=True)
    period=one('SELECT * FROM periods WHERE class_id=? AND school_id=? ORDER BY id DESC LIMIT 1',(a['class_id'],school_id()))
    if period and period['locked']:
        if not one('SELECT id FROM unlocks WHERE period_id=? AND teacher_id=? AND expires_at>?',(period['id'],u['id'],datetime.datetime.now(datetime.timezone.utc).isoformat())):abort(403,'Période verrouillée : demander une réouverture')
    students=allrows("""SELECT DISTINCT u.id,u.name,u.matricule,g.value,g.comment FROM enrollments e
                        JOIN classes cl ON cl.id=e.class_id AND cl.school_id=e.school_id AND cl.year_id=e.year_id
                        JOIN users u ON u.id=e.student_id AND u.school_id=e.school_id AND u.role='etudiant'
                        LEFT JOIN grades g ON g.student_id=u.id AND g.assessment_id=?
                        WHERE e.school_id=? AND e.class_id=? ORDER BY u.name""",(aid,school_id(),a['class_id']))
    if request.method=='POST':
        changes=[]
        for student in students:
            raw=request.form.get(f"note_{student['id']}",'').strip()
            comment=request.form.get(f"comment_{student['id']}",'').strip()
            if len(comment)>2000:abort(400,'Commentaire trop long')
            if not raw:
                if student['value'] is not None: # Empty input does not erase an existing grade
                    continue
                continue
            try:
                value=float(raw)
                if not (0<=value<=a['max_score']):raise ValueError()
            except ValueError:abort(400,'Note invalide')
            changes.append((student['id'],value,comment,student['value']))
        with db() as c:
            for student_id,value,comment,old in changes:
                row=c.execute('SELECT id FROM grades WHERE assessment_id=? AND student_id=?',(aid,student_id)).fetchone()
                if row:
                    c.execute('UPDATE grades SET value=?,comment=?,updated_at=CURRENT_TIMESTAMP WHERE id=?',(value,comment,row['id']))
                    gid=row['id']
                else:
                    gid=c.execute('INSERT INTO grades(assessment_id,student_id,value,comment) VALUES (?,?,?,?)',(aid,student_id,value,comment)).lastrowid
                if old!=value:
                    c.execute('INSERT INTO grade_history(grade_id,old_value,new_value,actor_id) VALUES (?,?,?,?)',(gid,old,value,u['id']))
        audit('grades.batch.updated',f'{aid}:{len(changes)}')
        flash(f'{len(changes)} note(s) enregistrée(s).','success')
        return redirect(url_for('grade_entry',aid=aid))
    return render_template('grade_entry.html',assessment=a,students=students)

@app.get('/grades/global')
@roles('enseignant','admin','administratif')
def grade_global():
    u=current_user()
    choices=scoped("""SELECT c.id,c.name,cl.name class_name,c.coefficient FROM courses c JOIN classes cl ON cl.id=c.class_id
                      WHERE c.school_id=? ORDER BY cl.name,c.name""")
    if u['role']=='enseignant':choices=[c for c in choices if one('SELECT id FROM courses WHERE id=? AND teacher_id=?',(c['id'],u['id']))]
    requested=request.args.get('course_id','')
    selected=next((c for c in choices if str(c['id'])==requested),choices[0] if choices else None)
    if not selected:return render_template('grade_global.html',choices=choices,course=None,assessments=[],rows=[])
    course=one('SELECT * FROM courses WHERE id=? AND school_id=?',(selected['id'],school_id()))
    assessments=allrows('SELECT id,title,coefficient,max_score FROM assessments WHERE school_id=? AND course_id=? ORDER BY id',(school_id(),course['id']))
    students=allrows("""SELECT DISTINCT u.id,u.name,u.matricule FROM enrollments e JOIN users u ON u.id=e.student_id
                        WHERE e.school_id=? AND e.class_id=? ORDER BY u.name""",(school_id(),course['class_id']))
    results=allrows("""SELECT g.student_id,g.assessment_id,g.value FROM grades g JOIN assessments a ON a.id=g.assessment_id
                       WHERE a.school_id=? AND a.course_id=?""",(school_id(),course['id']))
    marks={(g['student_id'],g['assessment_id']):g['value'] for g in results}
    rows=[]
    for student in students:
        cells=[marks.get((student['id'],a['id'])) for a in assessments]
        weighted=sum((v/a['max_score']*20)*a['coefficient'] for v,a in zip(cells,assessments) if v is not None and a['max_score'])
        weight=sum(a['coefficient'] for v,a in zip(cells,assessments) if v is not None and a['max_score'])
        rows.append({'student':student,'notes':cells,'average':round(weighted/weight,2) if weight else None})
    return render_template('grade_global.html',choices=choices,course=course,assessments=assessments,rows=rows)

@app.get('/grades/class-summary')
@roles('enseignant','admin','administratif')
def class_grade_summary():
    u=current_user()
    classes=scoped('SELECT id,name FROM classes WHERE school_id=? ORDER BY name')
    if u['role']=='enseignant':
        classes=[cl for cl in classes if one('SELECT id FROM courses WHERE class_id=? AND school_id=? AND teacher_id=?',(cl['id'],school_id(),u['id']))]
    selected_id=request.args.get('class_id','')
    selected=next((cl for cl in classes if str(cl['id'])==selected_id),classes[0] if classes else None)
    if not selected:return render_template('class_grade_summary.html',classes=classes,selected=None,courses=[],rows=[])
    courses=allrows('SELECT id,name,coefficient FROM courses WHERE class_id=? AND school_id=? ORDER BY name',(selected['id'],school_id()))
    if u['role']=='enseignant':
        courses=[c for c in courses if one('SELECT id FROM courses WHERE id=? AND teacher_id=?',(c['id'],u['id']))]
    students=allrows("""SELECT DISTINCT u.id,u.name,u.matricule FROM enrollments e JOIN users u ON u.id=e.student_id
                        WHERE e.school_id=? AND e.class_id=? ORDER BY u.name""",(school_id(),selected['id']))
    course_averages={}
    for course in courses:
        assessments=allrows('SELECT id,coefficient,max_score FROM assessments WHERE school_id=? AND course_id=?',(school_id(),course['id']))
        marks=allrows('SELECT g.assessment_id,g.student_id,g.value FROM grades g JOIN assessments a ON a.id=g.assessment_id WHERE a.school_id=? AND a.course_id=?',(school_id(),course['id']))
        marks_by={(g['student_id'],g['assessment_id']):g['value'] for g in marks}
        for student in students:
            numerator=denominator=0.0
            for a in assessments:
                value=marks_by.get((student['id'],a['id']))
                if value is not None and a['max_score']:
                    numerator+=value/a['max_score']*20*a['coefficient']
                    denominator+=a['coefficient']
            course_averages[(student['id'],course['id'])]=round(numerator/denominator,2) if denominator else None
    rows=[]
    for student in students:
        notes=[course_averages[(student['id'],course['id'])] for course in courses]
        weighted=sum(v*course['coefficient'] for v,course in zip(notes,courses) if v is not None)
        denominator=sum(course['coefficient'] for v,course in zip(notes,courses) if v is not None)
        rows.append({'student':student,'notes':notes,'general':round(weighted/denominator,2) if denominator else None})
    return render_template('class_grade_summary.html',classes=classes,selected=selected,courses=courses,rows=rows)

@app.route('/periods',methods=['GET','POST'])
@roles('admin','administratif')
def periods():
    if request.method=='POST':
        pid=request.form.get('period_id');action=request.form.get('action')
        if not one('SELECT id FROM periods WHERE id=? AND school_id=?',(pid,school_id())):abort(403)
        if action=='lock':execute('UPDATE periods SET locked=1 WHERE id=?',(pid,))
        elif action=='publish':execute('UPDATE periods SET locked=1,published=1 WHERE id=?',(pid,))
        elif action=='unpublish':execute('UPDATE periods SET published=0 WHERE id=?',(pid,))
        elif action=='unlock':execute('UPDATE periods SET locked=0 WHERE id=?',(pid,))
        else:abort(400)
        audit('period.'+action,str(pid));flash('Période mise à jour.','success');return redirect(url_for('periods'))
    selected=selected_academic_year()
    return render_template('periods.html',periods=allrows("""SELECT p.*,c.name class_name
        FROM periods p JOIN classes c ON c.id=p.class_id
        WHERE p.school_id=? AND c.year_id=?""",(school_id(),selected['id'] if selected else -1)))

@app.get('/api/notifications')
@login_required
def notifications_api():
    uid=current_user()['id']
    rows=allrows('SELECT id,message,href,read,created_at FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 60',(uid,))
    count=one('SELECT count(*) total FROM notifications WHERE user_id=? AND read=0',(uid,))['total']
    return jsonify(notifications=[dict(row) for row in rows],unread=count)

@app.post('/api/notifications/read')
@login_required
def notifications_read():
    uid=current_user()['id']
    payload=request.get_json(silent=True)
    if not isinstance(payload,dict):abort(400,'Objet JSON attendu')
    ids=payload.get('ids',[])
    if not isinstance(ids,list) or len(ids)>100 or any(type(i) is not int for i in ids):abort(400)
    with db() as c:
        if ids:
            c.execute('UPDATE notifications SET read=1 WHERE user_id=? AND id IN ('+','.join('?' for _ in ids)+')',(uid,*ids))
        else:
            c.execute('UPDATE notifications SET read=1 WHERE user_id=?',(uid,))
    return jsonify(ok=True)

@app.post('/api/notifications/delete')
@login_required
def notifications_delete():
    uid=current_user()['id']
    payload=request.get_json(silent=True)
    if not isinstance(payload,dict):abort(400,'Objet JSON attendu')
    if payload.get('all') is True:
        execute('DELETE FROM notifications WHERE user_id=?',(uid,))
    else:
        ids=payload.get('ids',[])
        if not isinstance(ids,list) or not ids or len(ids)>100 or any(type(i) is not int for i in ids):abort(400)
        with db() as c:
            c.execute('DELETE FROM notifications WHERE user_id=? AND id IN ('+','.join('?' for _ in ids)+')',(uid,*ids))
    return jsonify(ok=True)

@app.get('/api/push/config')
@login_required
def push_config():
    key=os.getenv('VAPID_PUBLIC_KEY','').strip()
    return jsonify(enabled=bool(key and os.getenv('VAPID_PRIVATE_KEY') and os.getenv('VAPID_SUBJECT')),public_key=key)

@app.post('/api/push/subscribe')
@login_required
def push_subscribe():
    sub=request.get_json(silent=True)
    if not isinstance(sub,dict):abort(400)
    endpoint=sub.get('endpoint','')
    keys=sub.get('keys',{})
    if not isinstance(endpoint,str) or len(endpoint)>2048 or not isinstance(keys,dict):abort(400)
    parsed=urlsplit(endpoint)
    # Restrict callback endpoints to known Web Push operators to prevent arbitrary server requests.
    trusted_hosts=('fcm.googleapis.com','updates.push.services.mozilla.com',
                   'web.push.apple.com','push.apple.com','notify.windows.com','wns.windows.com')
    host=(parsed.hostname or '').lower()
    is_provider=any(host==domain or host.endswith('.'+domain) for domain in trusted_hosts)
    if (parsed.scheme!='https' or not is_provider or parsed.username or parsed.password
        or not all(isinstance(keys.get(k),str) and 8<=len(keys[k])<=512 for k in ('p256dh','auth'))):
        abort(400,'Abonnement push invalide')
    raw=json.dumps({'endpoint':endpoint,'keys':{'p256dh':keys['p256dh'],'auth':keys['auth']}},separators=(',',':'))
    with db() as c:
        result=c.execute("""INSERT INTO push_subscriptions(user_id,endpoint,subscription_json)
            VALUES (?,?,?)
            ON CONFLICT(endpoint) DO UPDATE SET subscription_json=excluded.subscription_json
            WHERE push_subscriptions.user_id=excluded.user_id""",
            (current_user()['id'],endpoint,raw))
        if result.rowcount!=1:
            abort(403,'Cet abonnement push est déjà associé à un autre compte.')
    return jsonify(ok=True)

@app.post('/api/push/unsubscribe')
@login_required
def push_unsubscribe():
    payload=request.get_json(silent=True)
    if not isinstance(payload,dict):abort(400,'Objet JSON attendu')
    endpoint=payload.get('endpoint','')
    if not isinstance(endpoint,str) or len(endpoint)>2048:abort(400)
    execute('DELETE FROM push_subscriptions WHERE user_id=? AND endpoint=?',(current_user()['id'],endpoint))
    return jsonify(ok=True)

@app.get('/installer')
def install_app():
    return render_template('install_app.html')


@app.get('/sw.js')
def service_worker():
    return send_file(ROOT/'static'/'sw.js',mimetype='application/javascript',max_age=0)

@app.get('/manifest.webmanifest')
def webmanifest():
    return send_file(ROOT/'static'/'manifest.webmanifest',mimetype='application/manifest+json')

@app.get('/reports')
@roles('admin','administratif')
def reports():
    years=scoped('SELECT id,label FROM years WHERE school_id=? ORDER BY label DESC')
    classes=scoped('SELECT cl.id,cl.name,cl.year_id FROM classes cl WHERE cl.school_id=? ORDER BY cl.name')
    teachers=scoped("SELECT id,name FROM users WHERE school_id=? AND role IN ('enseignant','admin') ORDER BY name")
    selected=selected_academic_year()
    filters={'year_id':selected['id']} if selected else {}
    for key,allowed in [('year_id',years),('class_id',classes),('teacher_id',teachers)]:
        raw=request.args.get(key,'').strip()
        if raw:
            if not raw.isdigit() or int(raw) not in {r['id'] for r in allowed}:abort(400,'Filtre invalide')
            filters[key]=int(raw)
    conditions=['c.school_id=?']
    params=[school_id()]
    if 'year_id' in filters:
        conditions.append('cl.year_id=?')
        params.append(filters['year_id'])
    if 'class_id' in filters:
        conditions.append('cl.id=?')
        params.append(filters['class_id'])
    if 'teacher_id' in filters:
        conditions.append('c.teacher_id=?')
        params.append(filters['teacher_id'])
    rows=allrows('''SELECT c.name,cl.name class_name,c.planned_minutes,COUNT(l.id) lessons,
      COALESCE(SUM(CASE WHEN l.status IN ('realisee','partielle') THEN l.actual_minutes ELSE 0 END),0) actual_minutes
      FROM courses c JOIN classes cl ON cl.id=c.class_id AND cl.school_id=c.school_id
      LEFT JOIN lessons l ON l.course_id=c.id AND l.school_id=c.school_id
      WHERE '''+' AND '.join(conditions)+''' GROUP BY c.id,c.name,c.planned_minutes,cl.name ORDER BY cl.name,c.name''',tuple(params))
    if request.args.get('format')=='csv':
        import csv,io
        b=io.StringIO();w=csv.writer(b,delimiter=';');w.writerow(['Cours','Classe','Séances planifiées','Heures prévues','Heures réalisées','Taux %'])
        for x in rows:w.writerow([csv_safe_cell(x['name']),csv_safe_cell(x['class_name']),x['lessons'],x['planned_minutes']/60,x['actual_minutes']/60,round(x['actual_minutes']/x['planned_minutes']*100,1) if x['planned_minutes'] else 0])
        return Response('\ufeff'+b.getvalue(),headers={'Content-Disposition':'attachment; filename=edupilot-rapport.csv'},mimetype='text/csv')
    return render_template('reports.html',rows=rows,years=years,classes=classes,teachers=teachers,filters=filters)

@app.route('/campuses',methods=['GET','POST'])
@roles('admin','administratif')
def campuses():
    school=one('SELECT * FROM schools WHERE id=?',(school_id(),))
    if not school or not school['campus_enabled']:abort(404)
    if request.method=='POST':
        name=request.form.get('name','').strip()
        if not name:abort(400)
        execute('INSERT INTO campuses(school_id,name) VALUES (?,?)',(school_id(),name))
        audit('campus.created',name)
        return redirect(url_for('campuses'))
    return render_template('list.html',title='Campus et sites',columns=['Campus'],rows=[(x['name'],) for x in scoped('SELECT name FROM campuses WHERE school_id=?')],form='campuses')

@app.post('/courses/<int:cid>/assign')
@roles('admin','administratif')
def assign_teacher(cid):
    if not has_school('courses',cid):abort(403)
    teacher=request.form.get('teacher_id')
    if not one("SELECT id FROM users WHERE school_id=? AND id=? AND role IN ('enseignant','admin')",(school_id(),teacher)):abort(403)
    old=one('SELECT teacher_id FROM courses WHERE id=?',(cid,))
    now=datetime.datetime.now(datetime.timezone.utc).isoformat()
    if old['teacher_id']==int(teacher):
        flash('Cet enseignant est déjà affecté à ce cours.','success')
        return redirect(url_for('courses'))
    try:
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            sync_course_future_teacher(c,cid,int(teacher))
            if old['teacher_id']:
                c.execute('UPDATE teacher_history SET date_end=? WHERE course_id=? AND date_end IS NULL',(now,cid))
            c.execute('UPDATE courses SET teacher_id=? WHERE id=?',(teacher,cid))
            c.execute('INSERT INTO teacher_history(course_id,teacher_id,date_start) VALUES (?,?,?)',(cid,teacher,now))
    except ValueError as exc:
        flash(str(exc),'error')
        return redirect(url_for('courses'))
    audit('course.teacher.changed',str(cid))
    notify([int(teacher)],'Vous êtes affecté à un nouveau cours.','/planning')
    flash('Enseignant affecté. Les séances futures sont synchronisées et l’historique est conservé.','success')
    return redirect(url_for('courses'))

@app.post('/parents/link')
@roles('admin','administratif')
def parent_link():
    student=request.form.get('student_id');parent=request.form.get('parent_id')
    if not one("SELECT id FROM users WHERE school_id=? AND id=? AND role='etudiant'",(school_id(),student)):abort(403)
    if not one("SELECT id FROM users WHERE school_id=? AND id=? AND role='parent'",(school_id(),parent)):abort(403)
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        existing=c.execute('SELECT id FROM parent_links WHERE school_id=? AND student_id=? AND parent_id=?',(school_id(),student,parent)).fetchone()
        count=c.execute('SELECT count(*) n FROM parent_links WHERE school_id=? AND student_id=? AND active=1',(school_id(),student)).fetchone()['n']
        if count>=2 and not existing:abort(400,'Limite de 2 responsables')
        if existing:c.execute('UPDATE parent_links SET active=1 WHERE id=?',(existing['id'],))
        else:c.execute('INSERT INTO parent_links(school_id,student_id,parent_id) VALUES (?,?,?)',(school_id(),student,parent))
    audit('parent.linked',str(student)+':'+str(parent))
    notify([int(parent)],'Vous êtes rattaché à un apprenant dans EduPilot.','/grades')
    flash('Responsable associé.','success')
    return redirect(url_for('parents'))

@app.route('/parents')
@roles('admin','administratif')
def parents():
    linked=scoped('SELECT s.name student_name,s.matricule student_matricule,p.name parent_name,p.matricule parent_matricule,pl.relation FROM parent_links pl JOIN users s ON s.id=pl.student_id JOIN users p ON p.id=pl.parent_id WHERE pl.school_id=? AND pl.active=1')
    return render_template('parents.html',linked=linked,students=scoped("SELECT id,name,matricule FROM users WHERE school_id=? AND role='etudiant'"),parents=scoped("SELECT id,name,matricule FROM users WHERE school_id=? AND role='parent'"))

@app.get('/attendance/<int:lid>')
@roles('enseignant','admin','administratif')
def attendance(lid):
    lesson=one('SELECT l.*,c.class_id,c.name course_name FROM lessons l JOIN courses c ON c.id=l.course_id WHERE l.id=? AND l.school_id=?',(lid,school_id()))
    if not lesson or (current_user()['role']=='enseignant' and
        (lesson['teacher_id']!=current_user()['id'] or not planning_lesson_visible(lesson))):abort(403)
    students=allrows("""SELECT u.id,u.name,u.matricule,a.status FROM enrollments e
        JOIN classes cl ON cl.id=e.class_id AND cl.school_id=e.school_id AND cl.year_id=e.year_id
        JOIN users u ON u.id=e.student_id AND u.school_id=e.school_id AND u.role='etudiant'
        LEFT JOIN attendance a ON a.lesson_id=? AND a.student_id=u.id
        WHERE e.school_id=? AND e.class_id=?""",(lid,school_id(),lesson['class_id']))
    return render_template('attendance.html',lesson=lesson,students=students)

@app.post('/attendance/<int:lid>')
@roles('enseignant','admin','administratif')
def attendance_save(lid):
    lesson=one("""SELECT l.*,c.class_id,cl.year_id FROM lessons l
        JOIN courses c ON c.id=l.course_id AND c.school_id=l.school_id
        JOIN classes cl ON cl.id=c.class_id AND cl.school_id=c.school_id
        WHERE l.id=? AND l.school_id=?""",(lid,school_id()))
    if not lesson or (current_user()['role']=='enseignant' and
        (lesson['teacher_id']!=current_user()['id'] or not planning_lesson_visible(lesson))):abort(403)
    writable_academic_class(lesson['class_id'],allow_draft=True)
    students=allrows("""SELECT e.student_id FROM enrollments e
        JOIN users u ON u.id=e.student_id AND u.school_id=e.school_id AND u.role='etudiant'
        WHERE e.school_id=? AND e.class_id=? AND e.year_id=?""",
        (school_id(),lesson['class_id'],lesson['year_id']))
    with db() as c:
        for x in students:
            v=request.form.get('student_'+str(x['student_id']))
            if v in ('present','absent','retard','excuse'):
                c.execute('INSERT INTO attendance(lesson_id,student_id,status) VALUES (?,?,?) ON CONFLICT(lesson_id,student_id) DO UPDATE SET status=excluded.status',(lid,x['student_id'],v))
    audit('attendance.saved',str(lid));flash('Appel enregistré.','success')
    return redirect(url_for('attendance',lid=lid))

@app.get('/api/planning')
@login_required
def planning_json():
    u=current_user()
    if u['role']=='superadmin':abort(403)
    sql='''SELECT l.id,l.course_id,l.starts_at,l.ends_at,l.status,l.room,l.validated,l.actual_minutes,l.series_id,l.planning_shared,c.name course,c.class_id,cl.name class_name,l.teacher_id,t.name teacher_name FROM lessons l JOIN courses c ON c.id=l.course_id JOIN classes cl ON cl.id=c.class_id LEFT JOIN users t ON t.id=l.teacher_id WHERE l.school_id=? AND l.hidden_from_planning=0'''; args=[school_id()]
    selected=selected_academic_year()
    if selected:
        sql+=' AND cl.year_id=?'
        args.append(selected['id'])
    if u['role']=='enseignant' or (u['role']=='admin' and request.args.get('mine')=='1'):
        sql+=' AND l.teacher_id=?';args.append(u['id'])
    elif u['role']=='etudiant':
        sql+=' AND EXISTS (SELECT 1 FROM enrollments e WHERE e.school_id=l.school_id AND e.student_id=? AND e.class_id=cl.id AND e.year_id=cl.year_id)'
        args.append(u['id'])
    elif u['role']=='parent':
        sql+=' AND EXISTS (SELECT 1 FROM parent_links p JOIN enrollments e ON e.student_id=p.student_id AND e.school_id=p.school_id WHERE p.school_id=l.school_id AND p.parent_id=? AND e.class_id=cl.id AND e.year_id=cl.year_id AND p.active=1 AND cl.parents_enabled=1)'
        args.append(u['id'])
    if u['role'] not in ('admin','administratif') and school_planning_mode()=='private':
        sql+=' AND l.planning_shared=1'
    calendar_events=[{'id':x['id'],'title':x['course']+' — '+x['class_name']+' · '+(x['teacher_name'] or 'Enseignant à préciser')+' · '+(x['room'] or 'Salle à préciser'),'start':lesson_utc_iso(x['starts_at']),'end':lesson_utc_iso(x['ends_at']),'extendedProps':{'status':x['status'],'seriesId':x['series_id'],'planningShared':bool(x['planning_shared']),'courseId':x['course_id'],'startsAt':x['starts_at'],'endsAt':x['ends_at'],'editable':x['status']=='programmee' and not x['validated'] and not x['actual_minutes'],'room':x['room'],'teacher':x['teacher_name'],'classId':x['class_id'],'className':x['class_name'],'teacherId':x['teacher_id'],'actionable':(u['role'] in ('enseignant','admin','administratif') and (u['role']!='enseignant' or x['teacher_id']==u['id']))}} for x in allrows(sql,args)]
    exams_sql="""SELECT x.id,x.course_id,x.teacher_id,x.title,x.starts_at,x.ends_at,x.room,
        x.instructions,co.class_id,co.name course_name,cl.name class_name,t.name teacher_name
        FROM planning_exams x
        JOIN courses co ON co.id=x.course_id AND co.school_id=x.school_id
        JOIN classes cl ON cl.id=co.class_id AND cl.school_id=x.school_id
        LEFT JOIN users t ON t.id=x.teacher_id AND t.school_id=x.school_id
        WHERE x.school_id=?"""
    exam_args=[school_id()]
    if selected:
        exams_sql+=' AND cl.year_id=?'
        exam_args.append(selected['id'])
    if u['role']=='enseignant' or (u['role']=='admin' and request.args.get('mine')=='1'):
        exams_sql+=' AND x.teacher_id=?'
        exam_args.append(u['id'])
    elif u['role']=='etudiant':
        exams_sql+=' AND EXISTS (SELECT 1 FROM enrollments e WHERE e.school_id=x.school_id AND e.student_id=? AND e.class_id=cl.id AND e.year_id=cl.year_id)'
        exam_args.append(u['id'])
    elif u['role']=='parent':
        exams_sql+=' AND EXISTS (SELECT 1 FROM parent_links p JOIN enrollments e ON e.student_id=p.student_id AND e.school_id=p.school_id WHERE p.school_id=x.school_id AND p.parent_id=? AND p.active=1 AND e.class_id=cl.id AND e.year_id=cl.year_id AND cl.parents_enabled=1)'
        exam_args.append(u['id'])
    for exam in allrows(exams_sql,exam_args):
        calendar_events.append({'id':'exam-'+str(exam['id']),
           'title':'EXAMEN — '+exam['title']+' · '+exam['course_name']+' — '+exam['class_name']+
                (' · '+exam['room'] if exam['room'] else ''),
           'start':lesson_utc_iso(exam['starts_at']),
           'end':lesson_utc_iso(exam['ends_at']),
           'extendedProps':{'eventKind':'exam','status':'examen',
              'courseId':exam['course_id'],'classId':exam['class_id'],
              'className':exam['class_name'],'teacherId':exam['teacher_id'],
              'teacher':exam['teacher_name'],'room':exam['room'],
              'instructions':exam['instructions'],
              'examId':exam['id'],'actionable':False}})
    response=jsonify(calendar_events)
    response.headers['Cache-Control']='private, no-store'
    response.headers['Vary']='Cookie'
    return response

# Controlled response when managed PostgreSQL is saturated or temporarily unavailable.
# Avoid error templates here: rendering templates may itself require a DB connection.
if DB_ENGINE == 'postgresql':
    from psycopg_pool import PoolTimeout

    @app.errorhandler(PoolTimeout)
    @app.errorhandler(psycopg.OperationalError)
    def postgres_temporarily_unavailable(error):
        app.logger.error('PostgreSQL indisponible (%s)', type(error).__name__)
        if request.path.startswith('/api/'):
            response=jsonify({'error':'Service temporairement indisponible. Réessayez dans quelques instants.'})
        else:
            response=Response(
                '<!doctype html><html lang="fr"><meta charset="utf-8"><title>EduPilot — Chargement</title>'
                '<body><h2>EduPilot est momentanément très sollicité.</h2>'
                '<p>Veuillez réessayer dans quelques instants. Vos données sont conservées.</p>'
                '<p><a href="">Réessayer</a></p></body></html>',
                content_type='text/html; charset=utf-8')
        response.status_code=503
        response.headers['Retry-After']='3'
        response.headers['Cache-Control']='no-store'
        return response

@app.errorhandler(403)
def denied(e):return render_template('error.html',message='Accès non autorisé.'),403
@app.errorhandler(404)
def missing(e):return render_template('error.html',message='Page introuvable.'),404
@app.errorhandler(400)
def invalid(e):
    if request.path.startswith('/lessons/') and request.headers.get('Accept','').startswith('application/json'):
        return jsonify({'ok':False,'error':getattr(e,'description','Données ou demande invalides.')}),400
    return render_template('error.html',message='Données ou demande invalides.'),400

if __name__=='__main__':app.run(debug=False,port=int(os.getenv('PORT',5000)))
