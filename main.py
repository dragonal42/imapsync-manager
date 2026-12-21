"""Single-process, JSON-backed multi-tenant IMAPSync service."""
import asyncio
import copy
import hashlib
import json
import logging
import os
import re
from base64 import b64encode
import secrets
import shutil
import smtplib
import ssl
import tempfile
import time
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone, timedelta, date
from zoneinfo import ZoneInfo
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import requests
from ai_quotas import MISTRAL_CATALOG
from ai_preprocessing import preprocess, PreprocessingError, TECHNICAL_FOLDER_EXCLUDE, AI_ENGINES, provider_model
from run_logging import RunMetrics
from sender_export import extract_senders, extract_folders
from contacts_export import vcards, validate_contacts, outlook_csv
from mail_verdict_service import SERVICE_ID, process_mailbox, smtp_settings, send_verdict_smtp, test_imap_connection, transport_error, inspect_verdict_mailbox
from rspamd_client import DEFAULTS as RSPAMD_DEFAULTS, settings_from_form as rspamd_settings
from audit_logging import audit, client_ip, normalized_ip
from sender_rules import KINDS, parse_import, EMAIL
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response, JSONResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

CONFIG_FILE = Path("data/config.json")
AUTH_FILE = Path("data/auth.json")
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "").strip().lower()
PUBLIC_URL = os.getenv("PUBLIC_URL", "").rstrip("/")
COOKIE = "imapsync_session"
MAGIC_TTL = 900
SESSION_TTL = 43200
processes = {}
tasks = set()
empty_completions = {}  # Bounded, temporary completion notices for live polling only.
templates = Jinja2Templates(directory="templates")
logger = logging.getLogger(__name__)


def local_zone():
    return ZoneInfo(os.getenv("TZ", "Europe/Paris"))


def parse_timestamp(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        # Legacy last_run values were written in the container's local timezone.
        return parsed.replace(tzinfo=local_zone()) if parsed.tzinfo is None else parsed
    except (ValueError, TypeError):
        return None


def display_time(value):
    parsed = parse_timestamp(value)
    return parsed.astimezone(local_zone()).strftime("%d/%m/%Y %H:%M:%S") if parsed else value


templates.env.filters["datetime_seconds"] = display_time


def run_date(run):
    parsed = parse_timestamp(run.get("finished") or run.get("started"))
    return parsed.astimezone(local_zone()).date() if parsed else None


def read_json(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else copy.deepcopy(default)


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
        os.chmod(name, 0o600)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def normalize_interval(value):
    try:
        return min(10080, max(5, ((int(value) + 4) // 5) * 5))
    except (TypeError, ValueError):
        return 5


def interval_from_form(value):
    try:
        interval = int(value)
        if not 5 <= interval <= 10080 or interval % 5:
            raise ValueError()
        return interval
    except (TypeError, ValueError):
        raise HTTPException(400, "Intervalle invalide : multiple de 5 minutes, de 5 à 10080")


AI_DEFAULTS = {
    "mistral_model": os.getenv("MISTRAL_MODEL", "mistral-small-latest"),
    "gemini_model": os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
    "mistral_rps": 1.0, "mistral_rpm": 60, "mistral_rpd": 0, "mistral_tpm": 20000,
    "gemini_rps": 0.2, "gemini_rpm": 10, "gemini_rpd": 1500, "gemini_tpm": 20000,
    "mistral_batch_size": 5, "gemini_batch_size": 5,
}
for engine in ("Claude", "OpenAI"):
    prefix = engine.lower()
    AI_DEFAULTS.update({prefix + "_" + name: value for name, value in {
        "model": provider_model(engine, {}), "rps": 0.2, "rpm": 10,
        "rpd": 0, "tpm": 20000, "batch_size": 5,
    }.items()})
AI_SECRET_KEYS = tuple("sApiKey" + engine for engine in AI_ENGINES)
AI_KEYS = (*AI_DEFAULTS, *AI_SECRET_KEYS)


def user_ai_settings(config, email):
    owner = next((u for u in config['users'] if u['email'] == email), None)
    if owner is None:
        return dict(AI_DEFAULTS)
    return {**AI_DEFAULTS, **{k: v for k, v in owner.get('ai_settings', {}).items() if k in AI_KEYS}}


def ai_target(request, config, email):
    email = email or request.state.user['email']
    if email != request.state.user['email']:
        require_admin(request)
    target = next((u for u in config['users'] if u['email'] == email), None)
    if target is None:
        raise HTTPException(404, 'Utilisateur inconnu')
    return target


def load_config():
    config = read_json(CONFIG_FILE, {"accounts": [], "poll_interval": 5,
                                     "report_email": "", "oauth_apps": {}})
    before = copy.deepcopy(config)
    config.setdefault("users", [])
    config.setdefault("runs", [])
    config.setdefault("log_debug", False)
    config.setdefault("log_retention_days", 90)
    config["poll_interval"] = normalize_interval(config.get("poll_interval", 5))
    for key, value in RSPAMD_DEFAULTS.items():
        config.setdefault(key, value)
    for account in config["accounts"]:
        account.setdefault("schedule_state", "RUNNING")
        account["sync_interval"] = normalize_interval(account.get("sync_interval", config["poll_interval"]))
    if ADMIN_EMAIL:
        admin = next((u for u in config["users"] if u["email"] == ADMIN_EMAIL), None)
        if admin is None:
            config["users"].append({"email": ADMIN_EMAIL, "pseudo": "Administrateur", "role": "admin"})
        else:
            admin["role"] = "admin"
        for account in config["accounts"]:
            account.setdefault("owner", ADMIN_EMAIL)
    # Legacy shared credentials belong only to the principal administrator.
    legacy = {key: config[key] for key in AI_KEYS if key in config}
    if legacy:
        principal = next((u for u in config['users'] if u['email'] == ADMIN_EMAIL), None)
        if principal is not None:
            personal = principal.setdefault('ai_settings', {})
            for key, value in legacy.items():
                personal.setdefault(key, value)
            for key in AI_KEYS:
                config.pop(key, None)
    if config != before or not CONFIG_FILE.exists():
        if CONFIG_FILE.exists() and "users" not in before:
            backup = CONFIG_FILE.with_suffix(".pre-saas.json")
            if not backup.exists():
                shutil.copy2(CONFIG_FILE, backup)
                os.chmod(backup, 0o600)
        save_config(config)
    return config


def save_config(config):
    # All read/modify/write sections run without await on the single event loop.
    write_json(CONFIG_FILE, config)


def auth_data():
    data = read_json(AUTH_FILE, {"links": {}, "sessions": {}, "oauth": {}, "limits": {}})
    now = time.time()
    for section in data:
        data[section] = {k: v for k, v in data[section].items() if v["expires"] > now}
    return data


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def user_for(request):
    session = auth_data()["sessions"].get(digest(request.cookies.get(COOKIE, "")))
    if session:
        return next((u for u in load_config()["users"] if u["email"] == session["email"] and u.get("enabled", True)), None)


def require_admin(request):
    if request.state.user["role"] != "admin":
        raise HTTPException(403, "Accès administrateur requis")


def visible(user, item):
    if item.get("kind") == "mail_verdict_service":
        return user["role"] == "admin"
    return user["role"] == "admin" or item.get("owner") == user["email"]


def account_for(request, config, account_id):
    account = next((a for a in config["accounts"] if str(a["id"]) == account_id), None)
    if account is None or not visible(request.state.user, account):
        raise HTTPException(404, "Configuration introuvable")
    return account


def render(request, name, **context):
    return templates.TemplateResponse(request=request, name=name, context={
        "user": getattr(request.state, "user", None), "public_url": PUBLIC_URL, **context})


def spawn(coro):
    task = asyncio.create_task(coro)
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return task


@asynccontextmanager
async def lifespan(app):
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", ADMIN_EMAIL):
        raise RuntimeError("ADMIN_EMAIL doit être défini")
    parsed = urlsplit(PUBLIC_URL)
    if parsed.scheme != "https" or not parsed.netloc or parsed.path or parsed.query or parsed.fragment or parsed.username:
        raise RuntimeError("PUBLIC_URL doit être une origine HTTPS, sans chemin")
    config = load_config()
    for run in config["runs"]:
        if run["status"] == "Synchronisation...":
            run.update(status="Interrompue", log=run.get("log", "") + "\nLe service a redémarré pendant cette exécution.")
    for account in config["accounts"] + ([config["mail_verdict_service"]] if config.get("mail_verdict_service") else []):
        if account.get("status") == "Synchronisation...":
            account["status"] = "Interrompue"
    save_config(config)
    rotate_logs()
    spawn(log_rotation_loop())
    spawn(sync_loop())
    yield
    for task in list(tasks):
        task.cancel()
    await asyncio.gather(*list(tasks), return_exceptions=True)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.middleware("http")
async def audit_ip_context(request, call_next):
    # Uvicorn resolves forwarding only from FORWARDED_ALLOW_IPS trusted proxies.
    context = client_ip.set(normalized_ip(request.client.host if request.client else ""))
    try:
        return await call_next(request)
    finally:
        client_ip.reset(context)


@app.middleware("http")
async def access_control(request, call_next):
    request.state.user = user_for(request)
    path = request.url.path
    public = path in {"/", "/login", "/auth/verify", "/cgu", "/privacy", "/health", "/favicon.ico"} or path.startswith("/static/")
    if not public and not request.state.user:
        return RedirectResponse("/login", status_code=303)
    # Same-origin verification protects every mutation, including login/logout.
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        origin = request.headers.get("origin")
        referer = request.headers.get("referer", "")
        referer_origin = "{0.scheme}://{0.netloc}".format(urlsplit(referer)) if referer else ""
        if (origin or referer_origin) != PUBLIC_URL:
            return HTMLResponse("Origine de la requête refusée", status_code=403)
    response = await call_next(request)
    # no-referrer makes browsers send Origin: null on native form POSTs,
    # which our CSRF check correctly rejects. Preserve the origin, but never
    # disclose paths or query strings (magic links / OAuth codes) in Referer.
    response.headers["Referrer-Policy"] = "strict-origin"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    if not path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/favicon.ico")
async def favicon():
    return RedirectResponse("/static/Logo_ImapSyncManager_32p.png")


@app.get("/")
async def home(request: Request):
    return render(request, "index.html")


@app.get("/cgu")
async def terms(request: Request):
    return render(request, "cgu.html")


@app.get("/privacy")
async def privacy(request: Request):
    return render(request, "privacy.html")


@app.get("/login")
async def login(request: Request):
    return render(request, "login.html")


def send_magic_link(email, token):
    message = EmailMessage()
    config = load_config()
    address = parseaddr(os.environ["SMTP_FROM"])[1]
    message["From"] = formataddr((config.get("magic_link_sender_name", "IMAP Sync - Alain BILLIAR"), address))
    message["To"] = email
    message["Subject"] = "Votre lien de connexion IMAPSync Manager"
    message.set_content(f"Bonjour,\n\nConnectez-vous à IMAPSync Manager :\n{PUBLIC_URL}/auth/verify?token={token}\n\n"
                        "Ce lien personnel expire dans 15 minutes et ne peut être utilisé qu'une fois.\n"
                        "Si vous n'avez pas demandé ce lien, ignorez ce message.")
    send_smtp_message(message)


def send_smtp_message(message):
    mode = os.getenv("SMTP_SECURITY", "starttls")
    if mode not in {"starttls", "ssl"}:
        raise ValueError("SMTP_SECURITY doit être starttls ou ssl")
    factory = smtplib.SMTP_SSL if mode == "ssl" else smtplib.SMTP
    kwargs = {"timeout": 15}
    if mode == "ssl":
        kwargs["context"] = ssl.create_default_context()
    with factory(os.environ["SMTP_HOST"], int(os.getenv("SMTP_PORT", "587")), **kwargs) as smtp:
        if mode == "starttls":
            smtp.starttls(context=ssl.create_default_context())
        if os.getenv("SMTP_USER"):
            smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
        if smtp.send_message(message):
            raise RuntimeError("SMTP : destinataire refusé")


async def deliver_link(email, token):
    try:
        await asyncio.to_thread(send_magic_link, email, token)
        user = next((u for u in load_config()["users"] if u["email"] == email), {"email": email})
        audit("MAGIC_LINK_SENT", user)
    except Exception:
        data = auth_data()
        data["links"].pop(digest(token), None)
        write_json(AUTH_FILE, data)
        user = next((u for u in load_config()["users"] if u["email"] == email), {"email": email})
        audit("MAGIC_LINK_DELIVERY_FAILED", user, level="ERROR")


@app.post("/login")
async def request_link(request: Request):
    form = await request.form()
    email = str(form.get("email", "")).strip().lower()
    data = auth_data()
    key = digest(email)
    ip_key = "ip:" + digest(client_ip.get())
    limited = False
    for limit_key, maximum in ((key, 3), (ip_key, 30)):
        limit = data["limits"].setdefault(limit_key, {"count": 0, "expires": time.time() + 900})
        limit["count"] += 1
        limited |= limit["count"] > maximum
    user = next((u for u in load_config()["users"] if u["email"] == email), None)
    known = user is not None and user.get("enabled", True)
    if known and not limited:
        token = secrets.token_urlsafe(32)
        data["links"][digest(token)] = {"email": email, "expires": time.time() + MAGIC_TTL}
    write_json(AUTH_FILE, data)
    audit("MAGIC_LINK_REQUEST", user or {"email": email},
          outcome="rate_limited" if limited else ("accepted" if known else "unknown_user"))
    if known and not limited:
        spawn(deliver_link(email, token))
    webmails = {
        "gmail.com": ("Gmail", "https://mail.google.com"),
        "googlemail.com": ("Gmail", "https://mail.google.com"),
        "outlook.com": ("Outlook", "https://outlook.live.com/mail/"),
        "outlook.fr": ("Outlook", "https://outlook.live.com/mail/"),
        "hotmail.com": ("Outlook", "https://outlook.live.com/mail/"),
        "hotmail.fr": ("Outlook", "https://outlook.live.com/mail/"),
        "live.com": ("Outlook", "https://outlook.live.com/mail/"),
        "live.fr": ("Outlook", "https://outlook.live.com/mail/"),
        "msn.com": ("Outlook", "https://outlook.live.com/mail/"),
        "yahoo.com": ("Yahoo Mail", "https://mail.yahoo.com"),
        "yahoo.fr": ("Yahoo Mail", "https://mail.yahoo.com"),
        "ymail.com": ("Yahoo Mail", "https://mail.yahoo.com"),
        "icloud.com": ("iCloud Mail", "https://www.icloud.com/mail/"),
        "me.com": ("iCloud Mail", "https://www.icloud.com/mail/"),
        "mac.com": ("iCloud Mail", "https://www.icloud.com/mail/"),
        "proton.me": ("Proton Mail", "https://mail.proton.me"),
        "protonmail.com": ("Proton Mail", "https://mail.proton.me"),
    }
    domain = email.rsplit("@", 1)[-1] if email.count("@") == 1 else ""
    return render(request, "login.html", sent=True, webmail=webmails.get(domain))


@app.get("/auth/verify")
async def verify(request: Request, token: str = ""):
    # GET does not consume the link: email scanners must not sign users in.
    return render(request, "verify.html", token=token)


@app.post("/auth/verify")
async def consume_link(request: Request):
    form = await request.form()
    data = auth_data()
    link = data["links"].pop(digest(str(form.get("token", ""))), None)
    user = next((u for u in load_config()["users"] if link and u["email"] == link["email"] and u.get("enabled", True)), None)
    if not user:
        return render(request, "login.html", error="Lien invalide, expiré ou déjà utilisé. Demandez un nouveau lien.")
    token = secrets.token_urlsafe(32)
    data["sessions"].pop(digest(request.cookies.get(COOKIE, "")), None)
    data["sessions"][digest(token)] = {"email": user["email"], "expires": time.time() + SESSION_TTL}
    write_json(AUTH_FILE, data)
    response = RedirectResponse("/dashboard", status_code=303)
    response.set_cookie(COOKIE, token, max_age=SESSION_TTL, httponly=True, secure=True, samesite="lax", path="/")
    audit("LOGIN_SUCCESS", user)
    return response


@app.post("/logout")
async def logout(request: Request):
    data = auth_data()
    data["sessions"].pop(digest(request.cookies.get(COOKIE, "")), None)
    write_json(AUTH_FILE, data)
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="lax")
    return response


@app.get("/dashboard")
async def dashboard(request: Request, owner: str = "", date_from: str = "", date_to: str = "", history: bool = False, account_id: str = ""):
    show_history = history or bool(date_from or date_to or account_id)
    config = load_config()
    today = datetime.now(local_zone()).date()
    try:
        start = date.fromisoformat(date_from) if date_from else today - timedelta(days=4)
        end = date.fromisoformat(date_to) if date_to else today
        if start > end:
            raise ValueError()
    except ValueError:
        raise HTTPException(400, "Période de dates invalide")
    config["accounts"] = [a for a in config["accounts"] if visible(request.state.user, a)
                          and (request.state.user["role"] != "admin" or not owner or a["owner"] == owner)]
    config["runs"] = [r for r in config["runs"] if visible(request.state.user, r)
                      and (request.state.user["role"] != "admin" or not owner or r["owner"] == owner)]
    stats = {"users": len(config["users"]) if request.state.user["role"] == "admin" else 1,
             "accounts": len(config["accounts"]),
             "errors": sum(r.get("status") == "Erreur" and run_date(r) == today for r in config["runs"])}
    if account_id == SERVICE_ID:
        require_admin(request)
    elif account_id:
        account_for(request, config, account_id)
    config["runs"] = [r for r in config["runs"] if show_history and run_date(r) and start <= run_date(r) <= end
                      and (not account_id or str(r.get("account_id", "")) == account_id)]
    if request.state.user["role"] != "admin":
        config["users"] = []
    config["oauth_apps"] = {}
    for key in AI_SECRET_KEYS:
        config.pop(key, None)
    config["report_email"] = ""
    return render(request, "dashboard.html", config=config, owner=owner, stats=stats, active_ids=set(processes), service=config.get("mail_verdict_service", {}), show_history=show_history, selected_account=account_id,
                  date_from=start.isoformat(), date_to=end.isoformat(), timezone_name=str(local_zone()))


@app.get("/api/task-status")
async def task_status(request: Request):
    config = load_config()
    return {"accounts": [{"id": str(a["id"]), "running": a["id"] in processes, "status": a.get("status", ""), "last_run": display_time(a.get("last_run", ""))}
                         for a in config["accounts"] + ([config["mail_verdict_service"]] if request.state.user["role"] == "admin" and config.get("mail_verdict_service") else []) if visible(request.state.user, a)]}


@app.get("/sender-lists/search")
@app.get("/sender-lists")
async def sender_lists_page(request: Request, q: str = ""):
    user = request.state.user
    lists = user.get("sender_lists", {})
    query = q.strip().lower()[:254]
    return render(request, "sender_list_results.html" if request.url.path.endswith("/search") else "sender_lists.html", q=query, search_active=len(query) >= 3,
                  sender_lists={kind: sorted(email for email in lists.get(kind, []) if len(query) >= 3 and query in email) for kind in KINDS},
                  totals={kind: len(lists.get(kind, [])) for kind in KINDS})


@app.post("/sender-lists/preview")
@app.post("/sender-lists/import")
async def import_sender_lists(request: Request):
    form = await request.form()
    kind = str(form.get("kind", ""))
    if kind not in KINDS:
        raise HTTPException(400, "Choisissez WhiteList ou BlackList")
    try:
        emails = parse_import(str(form.get("emails", "")))
    except ValueError as error:
        raise HTTPException(400, str(error))
    config = load_config()
    user = next(u for u in config["users"] if u["email"] == request.state.user["email"])
    lists = user.setdefault("sender_lists", {"whitelist": [], "blacklist": []})
    opposite = "blacklist" if kind == "whitelist" else "whitelist"
    conflicts = sorted(set(emails) & set(lists.get(opposite, [])))
    if conflicts:
        raise HTTPException(409, "Retirez d’abord ces adresses de l’autre liste : " + ", ".join(conflicts[:10]))
    existing = set(lists.get(kind, []))
    merged = existing | set(emails)
    if len(merged) > 10000:
        raise HTTPException(400, "Limite de 10000 adresses par liste atteinte")
    added = len(merged) - len(existing)
    if request.url.path.endswith("/import"):
        lists[kind] = sorted(merged)
        save_config(config)
        audit("SENDER_LIST_IMPORTED", request.state.user, kind=kind, added=added)
    return {"emails": emails, "added": added, "existing": len(emails) - added}


@app.post("/sender-lists/delete")
async def delete_sender_address(request: Request):
    form = await request.form()
    kind, email = str(form.get("kind", "")), str(form.get("email", "")).strip().lower()
    if kind not in KINDS:
        raise HTTPException(400, "Liste invalide")
    config = load_config()
    user = next(u for u in config["users"] if u["email"] == request.state.user["email"])
    values = user.get("sender_lists", {}).get(kind, [])
    removed = email in values
    if removed:
        values.remove(email)
        save_config(config)
        audit("SENDER_LIST_DELETED", request.state.user, kind=kind, sender=email)
    return {"removed": removed}


@app.get("/admin")
async def administration(request: Request):
    require_admin(request)
    return render(request, "admin.html", config=load_config(), principal_email=ADMIN_EMAIL)


@app.post("/admin/users")
async def create_user(request: Request):
    require_admin(request)
    form = await request.form()
    email, pseudo = str(form.get("email", "")).strip().lower(), str(form.get("pseudo", "")).strip()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) or not 1 <= len(pseudo) <= 80 or any(ord(c) < 32 for c in pseudo):
        raise HTTPException(400, "Email ou pseudo invalide")
    config = load_config()
    if any(u["email"] == email for u in config["users"]):
        raise HTTPException(409, "Utilisateur déjà enregistré")
    config["users"].append({"email": email, "pseudo": pseudo, "role": "user", "ai_identity": secrets.token_hex(16)})
    save_config(config)
    return RedirectResponse("/admin", status_code=303)


def revoke_user_access(email):
    data = auth_data()
    sessions = {key for key, value in data['sessions'].items() if value['email'] == email}
    for section in ('sessions', 'links'):
        data[section] = {key: value for key, value in data[section].items() if value.get('email') != email}
    data['oauth'] = {key: value for key, value in data['oauth'].items() if value.get('session') not in sessions}
    data['limits'].pop(digest(email), None)
    write_json(AUTH_FILE, data)


@app.post("/admin/users/{action}")
async def manage_user(request: Request, action: str):
    require_admin(request)
    if action not in {'edit', 'status', 'delete'}:
        raise HTTPException(404, 'Action inconnue')
    form = await request.form()
    email = str(form.get('user_email', '')).strip().lower()
    config = load_config()
    target = next((u for u in config['users'] if u['email'] == email), None)
    if target is None:
        raise HTTPException(404, 'Utilisateur inconnu')
    if any(p.get('owner') == email for p in processes.values()):
        raise HTTPException(409, 'Arrêtez les tâches en cours de cet utilisateur avant cette opération.')
    if action != 'edit' and email in {ADMIN_EMAIL, request.state.user['email']}:
        raise HTTPException(400, 'Impossible de désactiver ou supprimer votre compte ou l’administrateur principal.')
    if action == 'edit':
        new_email = str(form.get('email', '')).strip().lower()
        pseudo = str(form.get('pseudo', '')).strip()
        if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', new_email) or not 1 <= len(pseudo) <= 80 or any(ord(c) < 32 for c in pseudo):
            raise HTTPException(400, 'Email ou pseudo invalide')
        if email == ADMIN_EMAIL and new_email != email:
            raise HTTPException(400, 'L’email de l’administrateur principal est défini par ADMIN_EMAIL.')
        if any(u['email'] == new_email and u is not target for u in config['users']):
            raise HTTPException(409, 'Email déjà utilisé')
        if new_email != email:
            target.setdefault('ai_identity', email)
            target['former_emails'] = sorted(set(target.get('former_emails', []) + [email]))
            for item in config['accounts'] + config['runs']:
                if item.get('owner') == email:
                    item['owner'] = new_email
            quota_file = CONFIG_FILE.with_name('ai_quotas.json')
            quota = read_json(quota_file, {})
            quota = {(new_email + key[len(email):] if key.startswith(email + ':') else key): value for key, value in quota.items()}
            write_json(quota_file, quota)
            revoke_user_access(email)
            for notice in empty_completions.values():
                if notice['owner'] == email:
                    notice['owner'] = new_email
        target.update(email=new_email, pseudo=pseudo)
    elif action == 'status':
        enabled = str(form.get('enabled', ''))
        if enabled not in {'true', 'false'}:
            raise HTTPException(400, 'État invalide')
        target['enabled'] = enabled == 'true'
        if not target['enabled']:
            revoke_user_access(email)
    else:
        config['accounts'] = [a for a in config['accounts'] if a.get('owner') != email]
        config['runs'] = [r for r in config['runs'] if r.get('owner') != email]
        config['users'].remove(target)
        revoke_user_access(email)
        quota_file = CONFIG_FILE.with_name('ai_quotas.json')
        write_json(quota_file, {k:v for k,v in read_json(quota_file, {}).items() if not k.startswith(email + ':')})
        for key in list(empty_completions):
            if empty_completions[key]['owner'] == email:
                empty_completions.pop(key)
        state_file = CONFIG_FILE.with_name('ai_state.json')
        index_file = CONFIG_FILE.with_name('ai_state_owners.json')
        index = read_json(index_file, {})
        identity = target.get('ai_identity', email)
        owned = {k for k,v in index.items() if v == identity}
        write_json(state_file, {k:v for k,v in read_json(state_file, {}).items() if k not in owned})
        write_json(index_file, {k:v for k,v in index.items() if k not in owned})
        report = CONFIG_FILE.with_name('daily_errors.log')
        if report.exists():
            report.write_text(''.join(line for line in report.read_text(encoding='utf-8').splitlines(keepends=True)
                                     if not any(re.match(r'^\[[^]]+\] \[' + re.escape(address) + r'\]', line)
                                                for address in [email] + target.get('former_emails', []))), encoding='utf-8')
    save_config(config)
    audit('USER_' + action.upper(), request.state.user, target_email=email,
          new_email=target['email'] if action == 'edit' else None,
          enabled=target.get('enabled', True) if action == 'status' else None)
    return RedirectResponse('/admin', status_code=303)


async def verdict_mailbox_operation(account, deletion=None):
    if not account:
        raise HTTPException(400, 'Enregistrez d’abord la boîte de diagnostic.')
    if SERVICE_ID in processes:
        raise HTTPException(409, 'Attendez la fin du diagnostic avant cette opération.')
    processes[SERVICE_ID] = {'owner': ADMIN_EMAIL, 'cancelled': False, 'process': None}
    try:
        token = ''
        if account['authmech1'] == 'XOAUTH2':
            token = await refresh_access_token(account, '1', [])
            config = load_config()
            config['mail_verdict_service']['refresh1'] = account['refresh1']
            save_config(config)
        state = read_json(CONFIG_FILE.with_name('mail_verdict_state.json'), {})
        job = asyncio.create_task(asyncio.to_thread(inspect_verdict_mailbox, account, token, state, deletion))
        try:
            return await asyncio.shield(job)
        except asyncio.CancelledError:
            await job
            raise
    except Exception as error:
        detail = str(error) if isinstance(error, PreprocessingError) else transport_error(error)
        raise HTTPException(502, detail) from None
    finally:
        processes.pop(SERVICE_ID, None)


@app.get('/admin/mail-verdict')
async def service_form(request: Request, mailbox: bool = False):
    require_admin(request)
    account = copy.deepcopy(load_config().get('mail_verdict_service', {}))
    inventory, inventory_error = None, None
    if mailbox:
        try:
            inventory = await verdict_mailbox_operation(account)
        except HTTPException as error:
            inventory_error = error.detail
    response = render(request, 'mail_verdict_service.html', account=account, inventory=inventory, inventory_error=inventory_error)
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.post('/admin/mail-verdict/send-message')
async def service_send_message(request: Request):
    require_admin(request)
    form = await request.form()
    uid, scope = str(form.get('uid', '')), str(form.get('scope', ''))
    if not re.fullmatch(r'[1-9][0-9]{0,9}', uid) or not re.fullmatch(r'[0-9a-f]{64}', scope):
        raise HTTPException(400, 'UID ou boîte invalide. Rechargez la liste.')
    config = load_config()
    account = copy.deepcopy(config.get('mail_verdict_service', {}))
    if not account:
        raise HTTPException(400, 'Enregistrez d’abord la boîte de diagnostic.')
    if SERVICE_ID in processes:
        raise HTTPException(409, 'Attendez la fin du diagnostic avant cet envoi.')
    if not any(u['email'] == ADMIN_EMAIL and u.get('enabled', True) for u in config['users']):
        raise HTTPException(400, 'Administrateur principal absent ou désactivé.')
    account['_force_message'] = (scope, uid)
    processes[SERVICE_ID] = {'owner': ADMIN_EMAIL, 'cancelled': False, 'process': None}
    audit('MAIL_VERDICT_SEND_MESSAGE', request.state.user, uid=uid)
    run, counts = await execute_mail_verdict(account, request.state.user)
    if not counts or counts['errors'] or counts['deleted'] != 1:
        errors = [line.split('[ERROR]', 1)[1].strip() for line in run['log'].splitlines() if '] [ERROR]' in line]
        raise HTTPException(409, errors[-1] if errors else 'Aucun rapport envoyé : message ignoré, absent ou traitement arrêté.')
    return RedirectResponse('/admin/mail-verdict?mailbox=1#verdict-mailbox', status_code=303)


@app.post('/admin/mail-verdict/delete-message')
async def service_delete_message(request: Request):
    require_admin(request)
    form = await request.form()
    uid, scope = str(form.get('uid', '')), str(form.get('scope', ''))
    if not re.fullmatch(r'[1-9][0-9]{0,9}', uid) or not re.fullmatch(r'[0-9a-f]{64}', scope):
        raise HTTPException(400, 'UID ou boîte invalide. Rechargez la liste.')
    account = copy.deepcopy(load_config().get('mail_verdict_service', {}))
    await verdict_mailbox_operation(account, (scope, uid))
    audit('MAIL_VERDICT_DELETE_MESSAGE', request.state.user, uid=uid)
    return RedirectResponse('/admin/mail-verdict?mailbox=1#verdict-mailbox', status_code=303)


def service_source(form, saved):
    account = copy.deepcopy(saved)
    account['id'] = SERVICE_ID
    for name in ('host1', 'user1', 'source_folder'):
        value = str(form.get(name, '')).strip()
        if not value or len(value) > 255 or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise HTTPException(400, 'Champ source invalide : ' + name)
        account[name] = value
    if not account['source_folder'].isascii():
        raise HTTPException(400, 'Utilisez le nom IMAP ASCII du dossier.')
    account['authmech1'] = str(form.get('authmech1', 'PLAIN'))
    if account['authmech1'] not in {'PLAIN', 'XOAUTH2'}:
        raise HTTPException(400, 'Authentification invalide')
    for name, field in (('pass1', 'pass1'), ('refresh1', 'refresh_oauth2_token1'), ('provider1', 'provider_oauth2_token1')):
        if form.get(field):
            account[name] = str(form[field])
    if account['authmech1'] == 'PLAIN' and not account.get('pass1'):
        raise HTTPException(400, 'Mot de passe IMAP requis')
    if account['authmech1'] == 'XOAUTH2' and (account.get('provider1') not in OAUTH_CONFIG or not account.get('refresh1')):
        raise HTTPException(400, 'Connectez le compte OAuth2')
    return account


@app.post('/admin/mail-verdict/test/{kind}')
async def service_test(request: Request, kind: str):
    require_admin(request)
    if kind not in {'imap', 'smtp'}:
        raise HTTPException(404, 'Test inconnu')
    if SERVICE_ID in processes:
        raise HTTPException(409, 'Arrêtez le service et attendez sa fin avant un test.')
    form = await request.form()
    saved = load_config().get('mail_verdict_service', {})
    try:
        if kind == 'imap':
            account = service_source(form, saved)
            token = ''
            if account['authmech1'] == 'XOAUTH2':
                token = str(form.get('oauth2_token1', ''))
                if not token:
                    previous = account['refresh1']
                    token = await refresh_access_token(account, '1', [])
                    fresh = load_config()
                    current = fresh.get('mail_verdict_service', {})
                    if all(current.get(k) == account.get(k) for k in ('host1', 'user1', 'provider1')) and current.get('refresh1') == previous:
                        current['refresh1'] = account['refresh1']
                        save_config(fresh)
            await asyncio.to_thread(test_imap_connection, account, token)
            message = 'Connexion IMAP réussie et dossier accessible en lecture seule.'
        else:
            try:
                smtp = smtp_settings(form, saved)
            except ValueError as error:
                raise HTTPException(400, str(error)) from None
            recipient = str(form.get('smtp_test_to', request.state.user['email'])).strip()
            if len(recipient) > 254 or not EMAIL.fullmatch(recipient):
                raise HTTPException(400, 'Adresse du destinataire de test invalide.')
            mail = EmailMessage()
            mail['From'], mail['To'] = smtp['smtp_from'], recipient
            mail['Subject'] = '[TEST] Service de diagnostic email'
            mail['Auto-Submitted'] = 'auto-generated'
            mail['X-IMAPSync-Verdict'] = 'TEST'
            mail.set_content('Test SMTP du service de diagnostic email. Les comptes rendus seront envoyés avec cette adresse et ce serveur SMTP.')
            await asyncio.to_thread(send_verdict_smtp, mail, smtp)
            message = 'Email de test accepté par le serveur SMTP. Vérifiez sa réception, y compris les indésirables.'
    except HTTPException:
        raise
    except Exception as error:
        audit('MAIL_VERDICT_TEST_' + kind.upper() + '_FAILED', request.state.user, level='ERROR')
        raise HTTPException(502, transport_error(error)) from None
    audit('MAIL_VERDICT_TEST_' + kind.upper() + '_OK', request.state.user)
    return {'message': message}


@app.post('/admin/mail-verdict/{action}')
async def service_action(request: Request, action: str):
    require_admin(request)
    config = load_config()
    account = copy.deepcopy(config.get('mail_verdict_service', {}))
    form = await request.form()
    if action == 'stop':
        if SERVICE_ID in processes:
            processes[SERVICE_ID]['cancelled'] = True
        return RedirectResponse('/dashboard', status_code=303)
    if SERVICE_ID in processes:
        raise HTTPException(409, 'Arrêtez le service et attendez sa fin avant cette opération.')
    if action == 'save':
        account = service_source(form, account)
        try:
            account.update(smtp_settings(form, account))
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        account['sync_interval'] = interval_from_form(form.get('sync_interval', 5))
        try:
            account['period_days'] = int(form.get('period_days', 5))
            account['max_messages'] = int(form.get('max_messages', 50))
            if not 0 <= account['period_days'] <= 36500 or not 1 <= account['max_messages'] <= 500:
                raise ValueError()
        except (ValueError, TypeError):
            raise HTTPException(400, 'Période ou limite invalide')
        engine = str(form.get('sMoteurIA', 'Mistral'))
        if engine not in AI_ENGINES:
            raise HTTPException(400, 'Choisissez un moteur IA disponible')
        if form.get('use_rspamd') == 'on' and not config['rspamd_enabled']:
            raise HTTPException(400, 'Activez Rspamd dans l’administration')
        account.update(id=SERVICE_ID, owner=ADMIN_EMAIL, label='Service de diagnostic email', kind='mail_verdict_service',
                       sMoteurIA=engine, use_rspamd=form.get('use_rspamd') == 'on', simulation=form.get('simulation') == 'on')
        account.setdefault('schedule_state', 'PAUSED')
        account.setdefault('status', 'En attente')
        account.setdefault('last_run', 'Jamais')
        config['mail_verdict_service'] = account
    elif action in {'run', 'retry-smtp'}:
        if not account:
            raise HTTPException(400, 'Configurez la source du service')
        if not any(u['email'] == ADMIN_EMAIL and u.get('enabled', True) for u in config['users']):
            raise HTTPException(400, 'Administrateur principal absent ou désactivé')
        if action == 'retry-smtp':
            raw_uids = str(form.get('uids', ''))
            if len(raw_uids) > 250 or form.get('confirmed') != 'on':
                raise HTTPException(400, 'Confirmez que SMTP n’a pas accepté ces comptes rendus.')
            uids = set(re.split(r'[\s,;]+', raw_uids.strip()))
            if not 1 <= len(uids) <= 20 or any(not re.fullmatch(r'[1-9][0-9]{0,9}', uid) for uid in uids):
                raise HTTPException(400, 'Indiquez entre 1 et 20 UID IMAP valides.')
            if account.get('simulation', True) or (account.get('use_rspamd') and config.get('rspamd_simulation', True)):
                raise HTTPException(400, 'Désactivez la simulation avant de reprendre un envoi.')
            account['_retry_uids'] = sorted(uids, key=int)
        processes[SERVICE_ID] = {'owner': ADMIN_EMAIL, 'cancelled': False, 'process': None}
        spawn(execute_mail_verdict(account, request.state.user))
    elif action == 'schedule':
        if not account:
            raise HTTPException(400, 'Configurez le service avant son activation')
        state = str(form.get('schedule_state', ''))
        if state not in {'RUNNING', 'PAUSED'}:
            raise HTTPException(400, 'État invalide')
        config['mail_verdict_service']['schedule_state'] = state
    elif action == 'clear':
        config['runs'] = [r for r in config['runs'] if r.get('account_id') != SERVICE_ID]
    elif action == 'reset':
        config.pop('mail_verdict_service', None)
    else:
        raise HTTPException(404, 'Action inconnue')
    if action not in {'run', 'retry-smtp'}:
        save_config(config)
    audit('MAIL_VERDICT_' + action.upper(), request.state.user)
    return RedirectResponse('/dashboard', status_code=303)


async def execute_mail_verdict(account, actor):
    active = processes[SERVICE_ID]
    run = {'id': secrets.token_hex(12), 'account_id': SERVICE_ID, 'owner': ADMIN_EMAIL, 'kind': 'mail_verdict_service',
           'label': 'Service de diagnostic email', 'actor': actor['pseudo'], 'status': 'Synchronisation...',
           'started': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'log': ''}
    config = load_config()
    config['runs'].append(run)
    config['mail_verdict_service'].update(status=run['status'], last_started=run['started'])
    save_config(config)
    lines, usage = [], {}
    debug = bool(config.get('log_debug', False))
    run['log_debug'] = debug
    counts = None
    def persist():
        latest = load_config()
        for current in latest['runs']:
            if current['id'] == run['id']:
                current.update(run)
        save_config(latest)
    def progress(value):
        if isinstance(value, dict):
            for key, count in value.get('usage', {}).items():
                if type(count) is int:
                    usage[key] = usage.get(key, 0) + count
            return
        if not debug and ('DEBUG]' in str(value) or not str(value).startswith(('[ERROR', '[AVERTISSEMENT]', 'Résultat :'))):
            return
        lines.append('[' + datetime.now(timezone.utc).isoformat(timespec='seconds') + '] ' + str(value))
        run['log'] = '\n'.join(lines)[-65536:]
        persist()
    try:
        config = load_config()
        settings = {**user_ai_settings(config, ADMIN_EMAIL), **{k:config[k] for k in RSPAMD_DEFAULTS}, 'owner': ADMIN_EMAIL}
        quota_file = CONFIG_FILE.with_name('ai_quotas.json')
        settings['_quota_read'] = lambda: read_json(quota_file, {})
        settings['_quota_save'] = lambda data: write_json(quota_file, data)
        token = ''
        if account['authmech1'] == 'XOAUTH2':
            token = await refresh_access_token(account, '1', [])
            fresh = load_config()
            fresh['mail_verdict_service']['refresh1'] = account['refresh1']
            save_config(fresh)
        state_file = CONFIG_FILE.with_name('mail_verdict_state.json')
        try:
            smtp = smtp_settings(account, account)
        except ValueError as error:
            raise PreprocessingError('SMTP du service à configurer dans /admin/mail-verdict : ' + str(error)) from None
        counts = await process_mailbox(account, token, settings, settings.get('sApiKey' + account['sMoteurIA'], ''),
                    smtp['smtp_from'], active, lambda:read_json(state_file, {}),
                    lambda data:write_json(state_file, data), lambda mail:send_verdict_smtp(mail, smtp), progress)
        run['status'] = 'Annulée' if active['cancelled'] else ('Succès avec avertissement' if counts['errors'] or counts.get('rspamd_warnings') else 'Succès')
    except asyncio.CancelledError:
        run['status'] = 'Interrompue'
        raise
    except Exception as error:
        run['status'] = 'Annulée' if active['cancelled'] else 'Erreur'
        progress('[ERROR] ' + (str(error) if isinstance(error, PreprocessingError) else 'Échec de connexion ou de traitement. Aucun renvoi automatique en cas d’envoi ambigu.'))
    finally:
        run['finished'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
        labels = {'analysed': 'Emails analysés', 'sent': 'Comptes rendus envoyés', 'deleted': 'Originaux supprimés', 'skipped': 'Emails ignorés', 'rspamd_warnings': 'Avertissements Rspamd', 'errors': 'Erreurs'}
        progress('Résultat : ' + run['status'] + (' | ' + ' | '.join(labels[k] + ' : ' + str(v) for k, v in counts.items()) if counts else '')
                 + (' | Tokens IA : ' + json.dumps(usage) if usage else ''))
        config = load_config()
        config['mail_verdict_service'].update(status=run['status'], last_run=run['finished'])
        if counts and run['status'] == 'Succès' and not any(counts.values()):
            config['runs'] = [r for r in config['runs'] if r['id'] != run['id']]
        save_config(config)
        processes.pop(SERVICE_ID, None)
        if run['status'] in {'Erreur', 'Succès avec avertissement'}:
            with CONFIG_FILE.with_name('daily_errors.log').open('a', encoding='utf-8') as report:
                report.write('[' + run['finished'] + '] [' + ADMIN_EMAIL + '] Service diagnostic : ' + run['status'] + '\n')

    return run, counts


@app.get("/ai/settings")
async def ai_settings_page(request: Request, owner: str = ""):
    config = load_config()
    target = ai_target(request, config, owner)
    return render(request, "ai_settings.html", target=target,
                  ai=user_ai_settings(config, target['email']), mistral_catalog=MISTRAL_CATALOG)


@app.post("/magic-link/settings")
async def magic_link_settings(request: Request):
    require_admin(request)
    form = await request.form()
    name = str(form.get("sender_name", "")).strip()
    if not name or len(name) > 100 or any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise HTTPException(400, "Nom d’expéditeur invalide (1 à 100 caractères).")
    config = load_config()
    config["magic_link_sender_name"] = name
    save_config(config)
    return RedirectResponse("/admin", status_code=303)


@app.post("/rspamd/settings")
@app.post("/logs/settings")
@app.post("/ai/settings")
@app.post("/settings")
@app.post("/oauth/settings")
async def settings(request: Request):
    if request.url.path != "/ai/settings":
        require_admin(request)
    form = await request.form()
    config = load_config()
    if request.url.path == "/logs/settings":
        try:
            days = int(form.get("log_retention_days", 90))
            if not 1 <= days <= 3650:
                raise ValueError()
        except (ValueError, TypeError):
            raise HTTPException(400, "Conservation invalide (1 à 3650 jours)")
        config.update(log_debug=form.get("log_debug") == "on", log_retention_days=days)
    elif request.url.path == "/rspamd/settings":
        try:
            config.update(rspamd_settings(form))
        except (ValueError, TypeError) as error:
            raise HTTPException(400, str(error)) from None
    elif request.url.path == "/ai/settings":
        root_config = config
        target = ai_target(request, config, str(form.get("owner", "")))
        config = user_ai_settings(root_config, target["email"])
        for provider in (engine.lower() for engine in AI_ENGINES):
            rate_key = provider + "_rps"
            if rate_key in form:
                try:
                    rate = float(str(form[rate_key]).replace(',', '.'))
                    if not 0.01 <= rate <= 100:
                        raise ValueError()
                except (ValueError, TypeError):
                    raise HTTPException(400, "Cadence IA invalide (0,01 à 100 requêtes/s)")
                config[rate_key] = rate
            model_key = provider + "_model"
            if model_key in form:
                model = str(form[model_key]).strip()
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", model):
                    raise HTTPException(400, "Nom de modèle IA invalide")
                config[model_key] = model
            batch_key = provider + "_batch_size"
            if batch_key in form:
                try:
                    batch_size = int(form[batch_key])
                    if not 1 <= batch_size <= 50:
                        raise ValueError()
                except (ValueError, TypeError):
                    raise HTTPException(400, "Taille de lot IA invalide (1 à 50 emails)")
                config[batch_key] = batch_size
            for metric in ("rpm", "rpd", "tpm"):
                key = provider + "_" + metric
                if key in form:
                    try:
                        number = int(form[key])
                        if not 0 <= number <= 1000000000:
                            raise ValueError()
                    except (TypeError, ValueError):
                        raise HTTPException(400, "Quota IA invalide (entier positif ou 0 pour désactiver)")
                    config[key] = number
        for key in AI_SECRET_KEYS:
            value = str(form.get(key, "")).strip()
            if len(value) > 4096 or any(ord(c) < 32 for c in value):
                raise HTTPException(400, "Clé API invalide")
            if form.get("clear_" + key):
                config.pop(key, None)
            elif value:
                config[key] = value
        target['ai_settings'] = config
        save_config(root_config)
        return RedirectResponse('/ai/settings?' + urlencode({'owner': target['email']}), status_code=303)
    elif request.url.path == "/settings":
        interval = interval_from_form(form.get("poll_interval", 5))
        config.update(poll_interval=interval, report_email=str(form.get("report_email", "")))
    else:
        config["oauth_apps"] = {k: str(form.get(k, "")) for k in
                                ("google_client_id", "google_client_secret", "ms_client_id", "ms_client_secret")}
    save_config(config)
    if request.url.path == "/logs/settings":
        rotate_logs()
    return RedirectResponse("/admin", status_code=303)


@app.get("/account/new")
@app.get("/account/edit/{account_id}")
async def account_form(request: Request, account_id: str = ""):
    config = load_config()
    account = account_for(request, config, account_id) if account_id else {}
    return render(request, "account.html", account=account, default_interval=config["poll_interval"],
                  users=config["users"] if request.state.user["role"] == "admin" else [])


@app.post("/account/add")
@app.post("/account/edit/{account_id}")
async def save_account(request: Request, account_id: str = ""):
    form = await request.form()
    config = load_config()
    account = account_for(request, config, account_id) if account_id else {"id": secrets.token_hex(12), "last_run": "Jamais", "status": "En attente"}
    if str(account["id"]) in processes:
        raise HTTPException(409, "Attendez la fin de l'exécution avant de modifier cette configuration")
    owner = str(form.get("owner", request.state.user["email"])) if request.state.user["role"] == "admin" else request.state.user["email"]
    if not any(u["email"] == owner for u in config["users"]):
        raise HTTPException(400, "Propriétaire inconnu")
    account["owner"] = owner
    schedule_state = str(form.get("schedule_state", account.get("schedule_state", "RUNNING")))
    if schedule_state not in {"RUNNING", "PAUSED"}:
        raise HTTPException(400, "État de planification invalide")
    account["schedule_state"] = schedule_state
    account["sync_interval"] = interval_from_form(form.get("sync_interval", account.get("sync_interval", config["poll_interval"])))
    # A hidden marker distinguishes the new unchecked checkbox from legacy clients.
    sync = form.get("bActiverSynchro") == "on" if form.get("task_options") else account.get("bActiverSynchro", True)
    ai = form.get("bPretraitementIA") == "on"
    try:
        days = int(form.get("nPeriodeJours", 5))
        if not 1 <= days <= 365:
            raise ValueError()
    except (ValueError, TypeError):
        raise HTTPException(400, "Période IA invalide (1 à 365 jours)")
    engine = str(form.get("sMoteurIA", "Mistral"))
    if engine not in (*AI_ENGINES, "Rspamd"):
        raise HTTPException(400, "Moteur IA invalide")
    if ai and (engine == "Rspamd" or form.get("rspamd_precheck") == "on") and not config["rspamd_enabled"]:
        raise HTTPException(400, "Rspamd doit être activé par un administrateur")
    if ai and engine != "Rspamd" and not user_ai_settings(config, owner).get("sApiKey" + engine):
        raise HTTPException(400, "Clé API IA absente pour le propriétaire : renseignez ses paramètres IA")
    folder = str(form.get("source_folder", account.get("source_folder", "INBOX"))).strip()
    if not folder or len(folder) > 255 or any(ord(c) < 32 or ord(c) > 126 or c in '\\"*%' for c in folder) or any(name in folder for name in ("_01-Arnaques", "_02-BlackList", "_03-Suspects")):
        raise HTTPException(400, "Dossier source invalide (nom IMAP ASCII, hors quarantaine)")
    account["rspamd_precheck"] = form.get("rspamd_precheck") == "on"
    account.update(bActiverSynchro=sync, bPretraitementIA=ai, nPeriodeJours=days, sMoteurIA=engine, source_folder=folder)
    for key in (("label", "host1", "user1", "host2", "user2") if sync else ("label", "host1", "user1")):
        value = str(form.get(key, "")).strip()
        if not value or len(value) > 255 or value.startswith("-") or any(ord(c) < 32 for c in value):
            raise HTTPException(400, "Champ invalide : " + key)
        account[key] = value
    
    # Gérer les options de suppression
    if "resync_flags" in form:
        account["resync_flags"] = flag_sync_setting(form)

    if "folder_order" in form or "folder_exclusions" in form:
        account.update(folder_settings(form))
    account["delete1"] = str(form.get("delete1", "off"))
    account["delete2"] = "off"  # Désactivé par défaut pour la destination
    for side in (("1", "2") if sync else ("1",)):
        mech = str(form.get("authmech" + side, "PLAIN"))
        if mech not in {"PLAIN", "XOAUTH2"}:
            raise HTTPException(400, "Authentification IMAP invalide")
        account["authmech" + side] = mech
        for prefix, field in (("pass", "pass"), ("refresh", "refresh_oauth2_token"), ("provider", "provider_oauth2_token")):
            value = str(form.get(field + side, ""))
            if value or not account_id:
                account[prefix + side] = value
        if mech == "XOAUTH2" and (account.get("provider" + side) not in OAUTH_CONFIG or not account.get("refresh" + side)):
            raise HTTPException(400, "Connectez le compte OAuth pour obtenir un jeton de renouvellement")
        if mech == "PLAIN" and not account.get("pass" + side):
            raise HTTPException(400, "Renseignez le mot de passe IMAP " + side + " ou choisissez OAuth2")
    if not account_id:
        config["accounts"].append(account)
    save_config(config)
    return RedirectResponse("/dashboard", status_code=303)


@app.post("/account/delete/{account_id}")
async def delete_account(request: Request, account_id: str):
    config = load_config()
    account = account_for(request, config, account_id)
    if account_id in processes:
        raise HTTPException(409, "Arrêtez la synchronisation avant de supprimer")
    config["accounts"].remove(account)
    save_config(config)
    audit("CONFIG_DELETED", request.state.user, configuration=account)
    return RedirectResponse("/dashboard", status_code=303)


@app.post("/account/run/{account_id}")
async def run_account(request: Request, account_id: str):
    account = account_for(request, load_config(), account_id)
    if not any(u["email"] == account["owner"] and u.get("enabled", True) for u in load_config()["users"]):
        raise HTTPException(409, "Le propriétaire de cette configuration est désactivé")
    if account_id in processes:
        raise HTTPException(409, "Synchronisation déjà en cours")
    processes[account_id] = {"owner": account["owner"], "process": None, "cancelled": False}
    spawn(execute(copy.deepcopy(account), copy.deepcopy(request.state.user)))
    return RedirectResponse("/dashboard", status_code=303)


@app.post("/account/schedule/{account_id}")
async def schedule_account(request: Request, account_id: str):
    form = await request.form()
    config = load_config()
    account = account_for(request, config, account_id)
    state = str(form.get("schedule_state", ""))
    if state not in {"RUNNING", "PAUSED"}:
        raise HTTPException(400, "État de planification invalide")
    account["schedule_state"] = state
    save_config(config)
    return RedirectResponse("/dashboard", status_code=303)


@app.post("/account/logs/clear/{account_id}")
async def clear_account_logs(request: Request, account_id: str):
    config = load_config()
    account_for(request, config, account_id)
    if account_id in processes:
        raise HTTPException(409, "Attendez la fin de l'exécution avant de vider les journaux")
    removable = [r for r in config["runs"] if str(r.get("account_id")) == account_id and visible(request.state.user, r)]
    if any(r["status"] == "Synchronisation..." for r in removable):
        raise HTTPException(409, "Attendez la fin de l'exécution avant de vider les journaux")
    config["runs"] = [r for r in config["runs"] if r not in removable]
    save_config(config)
    return RedirectResponse("/dashboard", status_code=303)


def run_for(request, config, run_id):
    run = next((r for r in config["runs"] if r["id"] == run_id), None)
    if not run or not visible(request.state.user, run):
        raise HTTPException(404, "Historique introuvable")
    return run


@app.post("/logs/delete/{run_id}")
async def delete_run(request: Request, run_id: str):
    config = load_config()
    run = run_for(request, config, run_id)
    if run["status"] == "Synchronisation...":
        raise HTTPException(409, "Attendez la fin de l'exécution avant de supprimer son journal")
    config["runs"].remove(run)
    save_config(config)
    return RedirectResponse("/dashboard", status_code=303)


@app.post("/account/stop/{account_id}")
async def stop_account(request: Request, account_id: str):
    account_for(request, load_config(), account_id)
    active = processes.get(account_id)
    if active:
        active["cancelled"] = True
        if active["process"] and active["process"].returncode is None:
            active["process"].terminate()
    return RedirectResponse("/dashboard", status_code=303)


@app.get("/logs/{run_id}")
async def run_logs(request: Request, run_id: str):
    run = run_for(request, load_config(), run_id)
    return render(request, "logs.html", run=run)


def manual_saved_source(request, source):
    config = load_config()
    saved = account_for(request, config, source)
    if not any(user["email"] == saved["owner"] and user.get("enabled", True) for user in config["users"]):
        raise HTTPException(403, "Le propriétaire de cette source est désactivé.")
    return saved


@app.get("/manual")
async def manual(request: Request, source: str = ""):
    saved = manual_saved_source(request, source) if source else {}
    display = {key: saved.get(key, "") for key in ("id", "label", "host1", "user1", "authmech1", "source_folder")}
    return render(request, "manual.html", saved_source=display)


async def manual_source_token(account):
    if account.get("authmech1") == "XOAUTH2" and account.get("refresh1"):
        try:
            account["token1"] = await refresh_access_token(account, "1", [])
        except (requests.RequestException, KeyError, ValueError, TypeError):
            raise HTTPException(502, "Renouvellement OAuth de la source impossible. Reconnectez-la dans sa configuration.") from None


@app.post("/manual/folders")
async def manual_folders(request: Request):
    form = await request.form()
    source = str(form.get("saved_source", ""))
    if source:
        saved = dict(manual_saved_source(request, source))
        await manual_source_token(saved)
        try:
            folders = await asyncio.to_thread(extract_folders, saved)
        except PreprocessingError as error:
            raise HTTPException(502, str(error)) from None
        return JSONResponse({"folders": folders}, headers={"Cache-Control": "no-store"})
    account = {}
    for key in ("host1", "user1"):
        value = str(form.get(key, "")).strip()
        if not value or len(value) > 255 or any(ord(c) < 32 for c in value):
            raise HTTPException(400, "Renseignez le serveur et l’identifiant de la source.")
        account[key] = value
    mech = str(form.get("authmech1", "PLAIN"))
    if mech not in {"PLAIN", "XOAUTH2"}:
        raise HTTPException(400, "Authentification IMAP invalide.")
    account["authmech1"] = mech
    field = "oauth2_token1" if mech == "XOAUTH2" else "password1"
    credential = str(form.get(field, ""))
    if not credential or len(credential) > 8192 or any(ord(c) < 32 for c in credential):
        raise HTTPException(400, "Renseignez le mot de passe source ou connectez le compte OAuth2.")
    account["token1" if mech == "XOAUTH2" else "pass1"] = credential
    try:
        folders = await asyncio.to_thread(extract_folders, account)
    except PreprocessingError as error:
        raise HTTPException(502, str(error)) from None
    return JSONResponse({"folders": folders}, headers={"Cache-Control": "no-store"})


@app.post("/cgi-bin/imapsync")
async def manual_sync(request: Request):
    form = await request.form()
    if form.get("abort") == "on":
        run = run_for(request, load_config(), str(form.get("run_id", "")))
        active = processes.get(run["account_id"])
        if active:
            active["cancelled"] = True
            if active["process"] and active["process"].returncode is None:
                active["process"].terminate()
        return {"message": "Arrêt demandé"}
    if not any(u["email"] == request.state.user["email"] and u.get("enabled", True) for u in load_config()["users"]):
        raise HTTPException(403, "Utilisateur désactivé")
    if form.get("extra"):
        raise HTTPException(400, "Utilisez les options proposées ; les arguments libres ne sont pas autorisés")
    if any(p["owner"] == request.state.user["email"] and key.startswith("manual-") for key, p in processes.items()):
        raise HTTPException(409, "Une synchronisation manuelle est déjà en cours dans votre espace")
    sender_export = form.get("action") in {"senders", "contacts"}
    ai_only = form.get("action") == "ai" or sender_export
    account = {"id": "manual-" + secrets.token_hex(12), "owner": request.state.user["email"], "label": "Synchronisation manuelle"}
    source = str(form.get("saved_source", ""))
    saved = manual_saved_source(request, source) if source else None
    if saved:
        account["_source_account_id"] = str(saved["id"])
        for key in ("host1", "user1", "authmech1", "pass1", "refresh1", "provider1"):
            if key in saved:
                account[key] = saved[key]
        if ai_only:
            await manual_source_token(account)
    for key in (("host1", "user1") if ai_only else ("host1", "host2", "user1", "user2")):
        if saved and key.endswith("1"):
            continue
        value = str(form.get(key, "")).strip()
        if not value or len(value) > 255 or value.startswith("-") or any(ord(c) < 32 for c in value):
            raise HTTPException(400, "Champ invalide : " + key)
        account[key] = value
    for side in (("1",) if ai_only else ("1", "2")):
        if saved and side == "1":
            continue
        mech = str(form.get("authmech" + side, "PLAIN"))
        if mech not in {"PLAIN", "XOAUTH2"}:
            raise HTTPException(400, "Authentification IMAP invalide")
        account["authmech" + side] = mech
        account["pass" + side] = str(form.get("password" + side, ""))
        account["token" + side] = str(form.get("oauth2_token" + side, ""))
        if mech == "XOAUTH2" and not (ai_only or sender_export):
            refresh = str(form.get("refresh_oauth2_token" + side, ""))
            provider = str(form.get("provider_oauth2_token" + side, ""))
            if refresh and provider in OAUTH_CONFIG:
                account["refresh" + side], account["provider" + side] = refresh, provider
        if not account[("token" if mech == "XOAUTH2" else "pass") + side]:
            raise HTTPException(400, "Renseignez les identifiants de la messagerie " + side)
    if sender_export:
        try:
            limit = int(form.get("sent_limit", 500))
            if not 1 <= limit <= 10000:
                raise ValueError()
        except (ValueError, TypeError):
            raise HTTPException(400, "Nombre de messages invalide (1 à 10000)")
        folder = str(form.get("sent_folder", "Sent")).strip()
        if not folder or len(folder) > 255 or not folder.isascii() or any(ord(c) < 32 or ord(c) == 127 for c in folder):
            raise HTTPException(400, "Dossier Envoyés invalide (nom IMAP ASCII)")
        account.update(sent_folder=folder, sent_limit=limit, sent_auto=form.get("sent_auto") == "on")
        account.update(label="Extraction avancée des contacts" if form.get("action") == "contacts" else "Extraction des destinataires envoyés",
                       contact_export=form.get("action") == "contacts", sender_export=True, bActiverSynchro=False,
                       exclude_whitelist=form.get("exclude_whitelist") == "on")
    elif ai_only:
        engine = str(form.get("sMoteurIA", "Mistral"))
        if engine not in (*AI_ENGINES, "Rspamd"):
            raise HTTPException(400, "Moteur IA invalide")
        try:
            days = int(form.get("nPeriodeJours", "5"))
        except (ValueError, TypeError):
            raise HTTPException(400, "Période IA invalide")
        folder = str(form.get("source_folder", "INBOX")).strip(" ")
        if not 0 <= days <= 36500 or not folder or len(folder) > 255 or not folder.isascii() or any(ord(c) < 32 or ord(c) == 127 for c in folder):
            raise HTTPException(400, "Période ou dossier IA invalide (nom IMAP ASCII)")
        mode = str(form.get("ai_mode", "preview"))
        if mode not in {"preview", "move"}:
            raise HTTPException(400, "Mode IA invalide")
        if (engine == "Rspamd" or form.get("rspamd_precheck") == "on") and not load_config()["rspamd_enabled"]:
            raise HTTPException(400, "Rspamd doit être activé par un administrateur")
        account["rspamd_precheck"] = form.get("rspamd_precheck") == "on"
        account.update(label="Analyse IA manuelle", manual_ai=True, bActiverSynchro=False, bPretraitementIA=True,
                       sMoteurIA=engine, nPeriodeJours=days, source_folder=folder, ai_dry=mode == "preview",
                       ai_recursive=form.get("ai_recursive") == "on", ai_recheck=form.get("ai_recheck") == "on")
    else:
        account["resync_flags"] = flag_sync_setting(form)

        account.update(folder_settings(form))
        account["options"] = ["--" + f for f in ("delete1", "delete2", "dry", "justlogin", "justfolders", "justfoldersizes") if form.get(f) == "on"]
        try:
            transfer_days = int(form.get("transfer_days", "0"))
            if not 0 <= transfer_days <= 36500:
                raise ValueError()
        except (ValueError, TypeError):
            raise HTTPException(400, "Période de transfert invalide (0 à 36500 jours)")
        if transfer_days:
            account["options"] += ["--maxage", str(transfer_days)]

        if "--delete1" in account["options"] and "--delete2" in account["options"]:
            raise HTTPException(400, "Choisissez une seule option de suppression : source ou destination")
        for key in ("subfolder1", "subfolder2"):
            value = str(form.get(key, ""))
            if value:
                if len(value) > 255 or value.startswith("-") or any(ord(c) < 32 for c in value):
                    raise HTTPException(400, "Dossier invalide")
                account["options"] += ["--" + key, value]
    run_id = secrets.token_hex(12)
    processes[account["id"]] = {"owner": account["owner"], "process": None, "cancelled": False, "run_id": run_id}
    audit("MANUAL_SENDERS_REQUESTED" if sender_export else "MANUAL_AI_REQUESTED" if ai_only else "MANUAL_SYNC_REQUESTED", request.state.user, run_id=run_id, configuration=account)
    spawn((execute_sender_export if sender_export else execute)(account, copy.deepcopy(request.state.user)))
    return {"run_id": run_id, "message": "Extraction des destinataires lancée" if sender_export else "Analyse IA manuelle lancée" if ai_only else "Synchronisation manuelle lancée"}


async def execute_sender_export(account, actor):
    active = processes[account['id']]
    config = load_config()
    owner = next(user for user in config['users'] if user['email'] == account['owner'])
    whitelist = set(owner.get('sender_lists', {}).get('whitelist', [])) if account['exclude_whitelist'] else set()
    run = {'id': active['run_id'], 'account_id': account['id'], 'owner': account['owner'],
           'actor': actor['pseudo'], 'label': account['label'], 'sender_export': True,
           'started': datetime.now(timezone.utc).isoformat(timespec='seconds'),
           'status': 'Synchronisation...', 'log': 'Connexion à la source…', 'sender_count': 0}
    config['runs'].append(run)
    save_config(config)
    def persist():
        latest = load_config()
        for current in latest['runs']:
            if current['id'] == run['id']:
                current.update(run)
        save_config(latest)
    def progress(message):
        run['log'] = message
        persist()
    try:
        addresses, scanned = await extract_senders(account, whitelist, active, progress)
        advanced = account.get('contact_export', False)
        if advanced:
            run['contacts'] = addresses
            run['contact_export'] = True
        text = ('Contacts extraits : ' + str(len(addresses)) +
                '. Vérifiez les coordonnées avant de télécharger la vCard.' +
                (' Coordonnées complémentaires non examinées pour ' + str(account['contact_bodies_skipped']) +
                 ' message(s) de plus de 256 Kio.' if account.get('contact_bodies_skipped') else '')) if advanced else ';\n'.join(addresses)
        run.update(status='Succès', log=text, sender_count=len(addresses), scanned_messages=scanned, resolved_sent_folder=account.get('resolved_sent_folder', account.get('sent_folder')), sent_total_messages=account.get('sent_total_messages'))
    except asyncio.CancelledError:
        run.update(status='Annulée', log='Extraction interrompue par le service.')
        raise
    except Exception as error:
        run.update(status='Annulée' if active['cancelled'] else 'Erreur',
                   log=str(error) if isinstance(error, PreprocessingError) else 'Extraction impossible : vérifiez les paramètres de la source.')
    finally:
        run['finished'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
        persist()
        processes.pop(account['id'], None)
        audit('MANUAL_SENDERS_FINISHED', actor, level='INFO' if run['status'] == 'Succès' else 'ERROR',
              run_id=run['id'], status=run['status'], sender_count=run['sender_count'])


@app.post("/manual/contacts/{run_id}/csv")
@app.post("/manual/contacts/{run_id}/vcard")
async def export_contacts_vcard(request: Request, run_id: str):
    run = run_for(request, load_config(), run_id)
    if not run.get("contact_export") or run["status"] != "Succès":
        raise HTTPException(400, "Aucune extraction de contacts terminée pour cette exécution.")
    form = await request.form()
    payload = str(form.get("contacts", ""))
    if len(payload) > 2000000:
        raise HTTPException(400, "Export trop volumineux : réduisez la sélection.")
    try:
        contacts = validate_contacts(json.loads(payload))
        is_csv = request.url.path.endswith("/csv")
        data = outlook_csv(contacts) if is_csv else vcards(contacts)
    except (ValueError, TypeError):
        raise HTTPException(400, "Vérifiez les adresses et les champs sélectionnés (200 caractères maximum par champ).") from None
    extension = "csv" if is_csv else "vcf"
    return Response(data, media_type="text/csv; charset=utf-8" if is_csv else "text/vcard; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="contacts.{extension}"', "Cache-Control": "no-store"})


@app.get("/api/logs/{run_id}")
async def poll_run(request: Request, run_id: str):
    now = time.monotonic()
    for key in list(empty_completions):
        if empty_completions[key]['expires'] <= now:
            empty_completions.pop(key, None)
    notice = empty_completions.get(run_id)
    if notice and visible(request.state.user, notice):
        return {'status': 'Succès', 'finished': True, 'retained': False,
                'log': 'Aucun email traité : exécution terminée, aucun journal conservé.'}
    run = run_for(request, load_config(), run_id)
    return {"status": run["status"], "log": run["log"], "finished": run["status"] != "Synchronisation...",
            "scanned_messages": run.get("scanned_messages", 0), "resolved_sent_folder": run.get("resolved_sent_folder", ""), "sent_total_messages": run.get("sent_total_messages"),
            "contact_export": run.get("contact_export", False), "contacts": run.get("contacts", []) if run.get("status") == "Succès" else [],
            "sender_export": run.get("sender_export", False), "sender_count": run.get("sender_count", 0)}


OAUTH_CONFIG = {
    "google": {"auth_url": "https://accounts.google.com/o/oauth2/v2/auth", "token_url": "https://oauth2.googleapis.com/token", "scope": "https://mail.google.com/"},
    "microsoft": {"auth_url": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize", "token_url": "https://login.microsoftonline.com/common/oauth2/v2.0/token", "scope": "https://outlook.office.com/IMAP.AccessAsUser.All offline_access"},
}


def oauth_credentials(provider):
    config = load_config().get("oauth_apps", {})
    prefix = "google" if provider == "google" else "ms"
    return {"client_id": config.get(prefix + "_client_id", ""), "client_secret": config.get(prefix + "_client_secret", "")}


def oauth_result(request, target="", provider="", tokens=None, error="", status_code=200):
    response = render(request, "oauth.html", target=target, provider=provider, tokens=tokens or {}, error=error)
    response.status_code = status_code
    return response


@app.get("/oauth/login/{provider}")
async def oauth_login(request: Request, provider: str, target_field: str):
    if provider not in OAUTH_CONFIG or target_field not in {"oauth2_token1", "oauth2_token2"}:
        raise HTTPException(400, "Paramètres OAuth invalides")
    credentials = oauth_credentials(provider)
    if not credentials["client_id"]:
        return oauth_result(request, target_field, provider, error="Le fournisseur OAuth n'est pas configuré. Contactez l’administrateur.", status_code=400)
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    import base64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    data = auth_data()
    data["oauth"][digest(state)] = {"provider": provider, "target": target_field, "verifier": verifier,
                                  "session": digest(request.cookies[COOKIE]), "expires": time.time() + 600}
    write_json(AUTH_FILE, data)
    params = {"client_id": credentials["client_id"], "response_type": "code", "redirect_uri": PUBLIC_URL + "/oauth/callback",
              "scope": OAUTH_CONFIG[provider]["scope"], "state": state, "code_challenge": challenge, "code_challenge_method": "S256"}
    if provider == "google":
        params.update(access_type="offline", prompt="consent")
    return RedirectResponse(OAUTH_CONFIG[provider]["auth_url"] + "?" + urlencode(params))


@app.get("/oauth/callback")
async def oauth_callback(request: Request, state: str = "", code: str = "", error: str = ""):
    auth = auth_data()
    item = auth["oauth"].get(digest(state))
    if not item or item["session"] != digest(request.cookies[COOKIE]):
        return oauth_result(request, error="Session OAuth invalide ou expirée. Recommencez la connexion.", status_code=400)
    del auth["oauth"][digest(state)]
    write_json(AUTH_FILE, auth)
    if error or not code:
        return oauth_result(request, item["target"], item["provider"], error="Autorisation OAuth non accordée. Recommencez la connexion.", status_code=400)
    data = {**oauth_credentials(item["provider"]), "code": code, "grant_type": "authorization_code",
            "redirect_uri": PUBLIC_URL + "/oauth/callback", "code_verifier": item["verifier"]}
    try:
        response = await asyncio.to_thread(requests.post, OAUTH_CONFIG[item["provider"]]["token_url"], data=data, timeout=20)
        response.raise_for_status()
        tokens = response.json()
        if not tokens.get("access_token") or not tokens.get("refresh_token"):
            raise ValueError("Missing tokens")
    except (requests.RequestException, ValueError):
        return oauth_result(request, item["target"], item["provider"], error="Impossible d’obtenir les jetons OAuth. Recommencez la connexion avant d’enregistrer.", status_code=502)
    return oauth_result(request, item["target"], item["provider"], tokens=tokens)


async def refresh_access_token(account, side, private_values):
    provider = account["provider" + side]
    started = time.monotonic()
    previous_refresh = account["refresh" + side]
    response = await asyncio.to_thread(requests.post, OAUTH_CONFIG[provider]["token_url"],
        data={**oauth_credentials(provider), "refresh_token": account["refresh" + side], "grant_type": "refresh_token"}, timeout=20)
    response.raise_for_status()
    tokens = response.json()
    token = tokens["access_token"]
    if not isinstance(token, str) or not token or any(c.isspace() for c in token):
        raise ValueError("Jeton OAuth invalide")
    private_values.append(token)
    try:
        expires = float(tokens.get("expires_in", 3600))
        if not 0 < expires < float("inf"):
            raise ValueError()
    except (ValueError, TypeError, OverflowError):
        expires = 3600
    account["_oauth_renew" + side] = started + min(3000, max(1, expires * 0.8))
    if tokens.get("refresh_token"):
        account["refresh" + side] = tokens["refresh_token"]
        private_values.append(tokens["refresh_token"])
        fresh = load_config()
        for current in fresh["accounts"]:
            if (str(current["id"]) == str(account.get("_source_account_id", account["id"]) if side == "1" else account["id"])
                    and current.get("refresh" + side) == previous_refresh):
                current["refresh" + side] = tokens["refresh_token"]
                save_config(fresh)
                break
    return token


def write_oauth_token(path, token):
    pending = path.with_suffix(".new")
    with os.fdopen(os.open(pending, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600), "w", encoding="utf-8") as file:
        file.write(token + "\n")
    os.replace(pending, path)


async def maintain_imap_token(account, side, path, private_values, warnings):
    warning = f"Avertissement OAuth (serveur {side}) : renouvellement en cours de transfert impossible ; nouvel essai dans 30 secondes."
    while True:
        due = account.get("_oauth_renew" + side, time.monotonic() + 3000)
        await asyncio.sleep(max(0, due - time.monotonic()))
        try:
            token = await refresh_access_token(account, side, private_values)
            write_oauth_token(path, token)
        except (requests.RequestException, ValueError, KeyError, OSError):
            if warning not in warnings:
                warnings.append(warning)
            account["_oauth_renew" + side] = time.monotonic() + 30


def flag_sync_setting(form):
    mode = form.get("resync_flags", "auto")
    if mode not in {"auto", "on", "off"}:
        raise HTTPException(400, "Réglage des indicateurs IMAP invalide.")
    return mode

def folder_settings(form):
    order = form.get("folder_order", "alternate")
    if order not in {"ascending", "descending", "alternate"}:
        raise HTTPException(400, "Ordre des dossiers invalide.")
    raw = str(form.get("folder_exclusions", ""))
    patterns = list(dict.fromkeys(line.strip() for line in raw.splitlines() if line.strip()))
    if len(raw) > 8000 or len(patterns) > 40 or any(
            len(pattern) > 200 or (not pattern.startswith("=") and pattern.count("*") > 5) or pattern == "=" or any(ord(c) < 32 or ord(c) == 127 for c in pattern) for pattern in patterns):
        raise HTTPException(400, "Indiquez au plus 40 exclusions de 200 caractères et 5 astérisques par ligne.")
    return {"folder_order": order, "folder_exclusions": patterns}


def folder_exclusion_regex(pattern):
    def encode(match):
        data = b64encode(match[0].encode("utf-16-be")).decode().rstrip("=").replace("/", ",")
        return "&" + data + "-"
    exact = pattern.startswith("=")
    if exact:
        pattern = pattern[1:]
    wire_pattern = re.sub(r"[^ -~]+", encode, pattern.replace("&", "&-"))
    if exact:
        return r"\A" + re.escape(wire_pattern) + r"\Z"
    glob = ".*".join(re.escape(part) for part in re.split(r"\*+", wire_pattern))
    return r"(?i)(?:^|[./])" + glob + r"(?:[./].*)?$"


def transfer_folder_options(account, container):
    mode = account.get("folder_order", "alternate")
    descending = mode == "descending" or (mode == "alternate" and container.get("last_folder_order") == "ascending")
    options = ["--folderreverse"] if descending else []
    for pattern in account.get("folder_exclusions", []):
        options += ["--exclude", folder_exclusion_regex(pattern)]
    return options, "descending" if descending else "ascending"


async def execute(account, actor):
    account_id = str(account["id"])
    active = processes[account_id]
    config = load_config()
    run = {"id": active.get("run_id", secrets.token_hex(12)), "account_id": account_id, "owner": account["owner"],
           "actor": actor["pseudo"], "label": account["label"], "started": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "status": "Synchronisation...", "log": ""}
    config["runs"].append(run)
    for current in config["accounts"]:
        if str(current["id"]) == account_id:
            current["status"] = run["status"]
            current["last_started"] = run["started"]
    save_config(config)
    status = "Erreur"
    debug = bool(account.get("manual_ai") or config.get("log_debug", False))
    metrics = RunMetrics(account)
    warnings = []
    note = ""
    output = bytearray()
    truncated = False
    private_values = [str(account.get(prefix + side, "")) for prefix in ("pass", "refresh", "token") for side in ("1", "2")]
    def log_snapshot(current_status, complete=True):
        summary = metrics.summary(current_status, "\n".join(warnings + ([note] if note else [])))
        details = clean_log(output, private_values, truncated, complete=complete)
        return (details + "\n\n" if debug and details else "") + summary

    execution_dir = tempfile.TemporaryDirectory(prefix="imapsync-")
    token_paths = {}
    token_tasks = []
    try:
        cmd = ["imapsync", "--noreleasecheck", "--noid", "--nolog", "--ssl1", "--ssl2", "--tmpdir", execution_dir.name,
               "--pidfile", str(Path(execution_dir.name) / "imapsync.pid")]
        cmd += account.get("options", [])
        if not account_id.startswith("manual-") and not any(flag in cmd for flag in ("--automap", "--noautomap")):
            cmd.append("--automap")
        if "--justfoldersizes" not in cmd:
            cmd += ["--nofoldersizes", "--nofoldersizesatend"]
        sync = account.get("bActiverSynchro", True)
        flags = account.get("resync_flags", "auto")
        if sync and (flags == "off" or (flags == "auto" and account["host2"].lower().rstrip(".") == "imap.gmail.com")):
            cmd.append("--noresyncflags")
        if sync and account.get("delete1") == "on" and "--delete1" not in cmd:
            cmd.append("--delete1")
        if sync and account.get("delete2") == "on" and "--delete2" not in cmd:
            cmd.append("--delete2")
        auth_started = time.monotonic()
        source_token = account.get("token1", "")
        for side in (("1", "2") if sync else ("1",)):
            cmd += ["--host" + side, account["host" + side], "--user" + side, account["user" + side]]
            if account.get("authmech" + side) == "XOAUTH2":
                token = account.get("token" + side)
                if account.get("refresh" + side) or not token:
                    token = await refresh_access_token(account, side, private_values)
                if side == "1":
                    source_token = token
                path = Path(execution_dir.name) / ("oauth-" + side)
                write_oauth_token(path, token)
                if account.get("refresh" + side):
                    token_paths[side] = path
                cmd += ["--authmech" + side, "XOAUTH2", "--oauthaccesstoken" + side, str(path)]
            else:
                cmd += ["--password" + side, account.get("pass" + side, "")]
        if account.get("bPretraitementIA") or not sync:
            owner_record = next((u for u in load_config()['users'] if u['email'] == account['owner']), {})
            account['_ai_identity'] = owner_record.get('ai_identity', account['owner'])
            state_file = CONFIG_FILE.with_name("ai_state.json")
            def track_state(identity):
                index_file = CONFIG_FILE.with_name('ai_state_owners.json')
                index = read_json(index_file, {})
                index[identity] = account['_ai_identity']
                write_json(index_file, index)
            def read_state(identity):
                track_state(identity)
                return read_json(state_file, {}).get(identity, {})
            def save_state(identity, state):
                track_state(identity)
                data = read_json(state_file, {})
                data[identity] = state
                write_json(state_file, data)
            def progress(message):
                if isinstance(message, dict):
                    metrics.event(message)
                else:
                    output.extend(("[" + datetime.now(timezone.utc).isoformat(timespec="seconds") + "] " + message + "\n").encode())
                    del output[:-65536]
                run["log"] = log_snapshot("Synchronisation...")
                latest = load_config()
                for current in latest["runs"]:
                    if current["id"] == run["id"]:
                        current.update(log=run["log"], metrics=copy.deepcopy(metrics.data), log_debug=debug)
                save_config(latest)
            owner = next((u for u in load_config()["users"] if u["email"] == account["owner"]), {})
            account["sender_lists"] = copy.deepcopy(owner.get("sender_lists", {}))
            settings = load_config()
            personal_ai = user_ai_settings(settings, account["owner"])
            for provider in (engine.lower() for engine in AI_ENGINES):
                for option in ("model", "rps", "rpm", "rpd", "tpm", "batch_size"):
                    account[provider + "_" + option] = personal_ai[provider + "_" + option]
            for option in RSPAMD_DEFAULTS:
                account[option] = settings[option]
            quota_file = CONFIG_FILE.with_name("ai_quotas.json")
            account["_quota_read"] = lambda: read_json(quota_file, {})
            account["_quota_save"] = lambda data: write_json(quota_file, data)
            try:
                await preprocess(account, source_token, personal_ai.get("sApiKey" + account.get("sMoteurIA", "Mistral"), ""),
                                 active, read_state, save_state, progress)
            except Exception as error:
                if not sync or active["cancelled"]:
                    raise
                message = str(error) if isinstance(error, PreprocessingError) else "Erreur inattendue pendant le prétraitement IA."
                if account.get('sMoteurIA') == 'Rspamd' or account.get('rspamd_precheck'):
                    warnings.append("Avertissement antispam : " + message + " Transfert imapsync maintenu ; contrôle antispam incomplet.")
                else:
                    warnings.append("Avertissement IA : " + message + " Transfert imapsync maintenu ; contrôle IA incomplet.")
            if sync and account.get("bPretraitementIA"):
                cmd += ["--exclude", "_01-Arnaques", "--exclude", "_02-BlackList", "--exclude", "_03-Suspects"]
                # A long preprocessing phase must not launch imapsync with expired credentials.
                if time.monotonic() - auth_started >= 60 and not active["cancelled"]:
                    for side in ("1", "2"):
                        if side in token_paths:
                            write_oauth_token(token_paths[side], await refresh_access_token(account, side, private_values))
        if active["cancelled"]:
            status = "Annulée"
        elif not sync:
            status = "Succès"
        else:
            cmd += ["--exclude", TECHNICAL_FOLDER_EXCLUDE]
            fresh = load_config()
            manual = account_id.startswith("manual-")
            candidates = fresh["users"] if manual else fresh["accounts"]
            target = next((item for item in candidates if
                           (item["email"] == account["owner"] if manual else str(item["id"]) == account_id)), None)
            order_state = (target.get("manual_folder_state", {}) if manual else target) if target is not None else {}
            folder_options, direction = transfer_folder_options(account, order_state)
            cmd += folder_options
            if (target is not None and account.get("folder_order", "alternate") == "alternate"
                    and not any(flag in cmd for flag in ("--justlogin", "--justfoldersizes"))):
                if manual:
                    order_state = target.setdefault("manual_folder_state", {})
                order_state["last_folder_order"] = direction
                save_config(fresh)
            process = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            active["process"] = process
            token_tasks = [asyncio.create_task(maintain_imap_token(account, side, path, private_values, warnings))
                           for side, path in token_paths.items()]
            # Keep a bounded tail; never expose passwords or OAuth tokens in history.
            last_update = 0
            while chunk := await process.stdout.read(8192):
                metrics.feed(chunk)
                output.extend(chunk)
                if len(output) > 65536:
                    truncated = True
                    del output[:-65536]
                if time.monotonic() - last_update >= 1:
                    latest = load_config()
                    for current in latest["runs"]:
                        if current["id"] == run["id"]:
                            current.update(log=log_snapshot("Synchronisation...", complete=False), metrics=copy.deepcopy(metrics.data), log_debug=debug)
                    save_config(latest)
                    last_update = time.monotonic()
            await process.wait()
            metrics.feed(b"", final=True)
            metrics.data["returncode"] = process.returncode
            status = "Annulée" if active["cancelled"] else ("Succès" if process.returncode == 0 else "Erreur")
            if status == "Succès" and warnings:
                status = "Succès avec avertissement"
            if status == "Erreur":
                note = "Échec imapsync. Activez le niveau Debug pour détailler une prochaine exécution."
    except asyncio.CancelledError:
        status = "Interrompue"
        note = "Le service a interrompu cette exécution."
        process = active["process"]
        if process and process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
        raise
    except PreprocessingError as error:
        status = "Annulée" if active["cancelled"] else "Erreur"
        note = str(error)
    except Exception:
        note = "Échec de connexion, d'authentification ou de lancement. Vérifiez les paramètres IMAP/OAuth."
    finally:
        for task in token_tasks:
            task.cancel()
        for task in token_tasks:
            with suppress(asyncio.CancelledError):
                await task
        run["log"] = log_snapshot(status)
        config = load_config()
        finished = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for current in config["runs"]:
            if current["id"] == run["id"]:
                current.update(status=status, finished=finished, warnings=warnings, log=run["log"], metrics=copy.deepcopy(metrics.data), log_debug=debug)
        # Keep uncertain or potentially destructive runs even when transfers are zero.
        special_options = any(flag.startswith(('--expunge', '--just')) for flag in account.get('options', []))
        deletion_unknown = any((account.get('delete' + side) or '--delete' + side in account.get('options', []))
                               and metrics.data['deleted' + side] is None for side in ('1', '2'))
        omit_log = (status == 'Succès' and not warnings and not note and metrics.no_activity()
                    and not special_options and not deletion_unknown)
        if omit_log:
            config['runs'] = [entry for entry in config['runs'] if entry['id'] != run['id']]
            now = time.monotonic()
            for key in list(empty_completions):
                if empty_completions[key]['expires'] <= now:
                    empty_completions.pop(key, None)
            while len(empty_completions) >= 256:
                empty_completions.pop(next(iter(empty_completions)))
            empty_completions[run['id']] = {'owner': account['owner'], 'expires': now + 900}
        for current in config["accounts"]:
            if str(current["id"]) == account_id:
                current.update(status=status, last_run=finished)
        save_config(config)
        if status == "Erreur" or warnings:
            with CONFIG_FILE.with_name("daily_errors.log").open("a", encoding="utf-8") as report:
                for line in metrics.summary(status, "\n".join(warnings + ([note] if note else []))).splitlines():
                    report.write(f"[{finished}] [{account['owner']}] [{actor['pseudo']}] Tâche {account_id} : {line}\n")
        if account_id.startswith("manual-"):
            audit("MANUAL_AI_FINISHED" if account.get("manual_ai") else "MANUAL_SYNC_FINISHED", actor, level="ERROR" if status == "Erreur" else "INFO",
                  run_id=run["id"], status=status, metrics=metrics.data)
        processes.pop(account_id, None)
        execution_dir.cleanup()


def clean_log(output, private_values, truncated=False, complete=True):
    text = output.decode("utf-8", errors="replace")
    if truncated:
        text = text.partition("\n")[2]
    if not complete:
        text = text.rpartition("\n")[0] if "\n" in text else ""
    for value in sorted(filter(None, private_values), key=len, reverse=True):
        text = text.replace(value, "[SECRET MASQUÉ]")
    lines = []
    for line in text.splitlines():
        sensitive = re.search(r"command line|auth.*plain|password|oauth|token", line, re.I)
        diagnostic = re.search(r"\b(error|missing|required|failed|failure|invalid|cannot|can't|unknown|unrecognized|mandatory|supplementary)\b", line, re.I)
        if not sensitive or diagnostic:
            lines.append(line)
    return "\n".join(lines)


def account_due(account, now=None):
    if account.get("schedule_state") == "PAUSED":
        return False
    now = now or datetime.now(timezone.utc)
    last = parse_timestamp(account.get("last_started") or account.get("last_run"))
    return last is None or now >= last + timedelta(minutes=account["sync_interval"])


def dispatch_due_accounts(now=None):
    config = load_config()
    service = config.get('mail_verdict_service')
    if service and account_due(service, now) and SERVICE_ID not in processes and any(u['email'] == ADMIN_EMAIL and u.get('enabled', True) for u in config['users']):
        processes[SERVICE_ID] = {'owner': ADMIN_EMAIL, 'cancelled': False, 'process': None}
        spawn(execute_mail_verdict(copy.deepcopy(service), {'pseudo': 'Planificateur'}))
    for account in config["accounts"]:
        account_id = str(account["id"])
        if account_due(account, now) and account_id not in processes and any(u["email"] == account.get("owner") and u.get("enabled", True) for u in config["users"]):
            processes[account_id] = {"owner": account["owner"], "process": None, "cancelled": False}
            spawn(execute(copy.deepcopy(account), {"pseudo": "Planificateur"}))


async def sync_loop():
    while True:
        dispatch_due_accounts()
        await asyncio.sleep(300)


def rotate_logs(now=None):
    """Age-based rotation of JSON run records; never rotate config.json itself."""
    now = now or datetime.now(timezone.utc)
    config = load_config()
    cutoff = now - timedelta(days=config.get("log_retention_days", 90))
    active_ids = {item.get("run_id") for item in processes.values()}
    def keep(run):
        timestamp = parse_timestamp(run.get("finished") or run.get("started"))
        return (run.get("status") == "Synchronisation..." or run.get("id") in active_ids
                or timestamp is None or timestamp >= cutoff)
    retained = [run for run in config["runs"] if keep(run)]
    removed = len(config["runs"]) - len(retained)
    if removed:
        config["runs"] = retained
        save_config(config)
    report = CONFIG_FILE.with_name("daily_errors.log")
    if report.exists():
        original = report.read_text(encoding="utf-8")
        lines = []
        for line in original.splitlines(keepends=True):
            match = re.match(r"^\[([^]]+)\]", line)
            stamp = parse_timestamp(match[1]) if match else None
            if stamp is None or stamp >= cutoff:
                lines.append(line)
        text = "".join(lines)
        if text != original:
            report.write_text(text, encoding="utf-8")
    return removed


async def log_rotation_loop():
    while True:
        await asyncio.sleep(3600)
        try:
            rotate_logs()
        except Exception:
            logger.exception("Échec de la purge des journaux ; nouvelle tentative dans une heure")
