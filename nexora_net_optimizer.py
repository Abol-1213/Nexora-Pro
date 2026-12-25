import base64
import concurrent.futures
import ctypes
import hashlib
import json
import os
import secrets
import ssl
import zipfile
import logging
import re
import smtplib
import sqlite3
import statistics
import struct
import subprocess
import sys
import time
import threading
import tempfile
import zlib
import shutil
import urllib.error
import urllib.request
from pathlib import Path
from email.message import EmailMessage
import webview

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

USER_DATA_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA") or str(Path.home()),
    "NexoraPro",
)
os.makedirs(USER_DATA_DIR, exist_ok=True)
LEGACY_DB_PATH = os.path.join(BASE_DIR, "nexora_users.db")
DB_PATH = os.path.join(USER_DATA_DIR, "nexora_users.db")


def _resolve_database_path(base_dir: str, user_data_dir: str) -> str:
    """Keep user data outside the install directory and migrate legacy portable data once."""
    os.makedirs(user_data_dir, exist_ok=True)
    target = os.path.join(user_data_dir, "nexora_users.db")
    legacy = os.path.join(base_dir, "nexora_users.db")
    if not os.path.exists(target) and os.path.isfile(legacy):
        try:
            shutil.copy2(legacy, target)
            logging.info("Migrated legacy user database into per-user application data")
        except OSError:
            logging.exception("Could not migrate legacy database; falling back to legacy path")
            return legacy
    return target


DB_PATH = _resolve_database_path(BASE_DIR, USER_DATA_DIR)
APP_VERSION = "1.0.5"
GITHUB_REPO = "Abol-1213/Nexora-Pro"
GITHUB_RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"


def _configure_logging():
    try:
        log_dir = os.path.join(os.environ.get("LOCALAPPDATA", BASE_DIR), "NexoraPro", "logs")
        os.makedirs(log_dir, exist_ok=True)
        logging.basicConfig(
            filename=os.path.join(log_dir, "nexora.log"),
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(message)s",
            encoding="utf-8",
        )
    except Exception:
        logging.basicConfig(level=logging.INFO)


_configure_logging()

UPDATE_LOCK = threading.Lock()
UPDATE_PROGRESS = {"state":"idle","percent":0,"downloaded":0,"total":0,"message":"","version":""}


def _set_update_progress(**values):
    with UPDATE_LOCK:
        UPDATE_PROGRESS.update(values)


def _get_update_progress():
    with UPDATE_LOCK:
        return dict(UPDATE_PROGRESS)



def _as_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _version_tuple(value):
    parts = re.findall(r"\d+", str(value or ""))
    return tuple(int(part) for part in parts) if parts else (0,)


def find_smtp_config():
    """Find a private SMTP profile and migrate it into per-user app data."""
    target = os.path.join(USER_DATA_DIR, "nexora_smtp.json")
    explicit = os.environ.get("NEXORA_SMTP_CONFIG", "").strip()
    home = Path.home()
    downloads, desktop = home / "Downloads", home / "Desktop"
    search_dirs = [
        Path(USER_DATA_DIR), Path(BASE_DIR), Path(BASE_DIR) / "dist",
        Path(os.getcwd()), Path(os.getcwd()) / "dist",
        downloads / "dist", desktop / "dist",
        Path(os.environ.get("APPDATA", "")) / "NexoraPro" if os.environ.get("APPDATA") else None,
    ]
    candidates = []
    if explicit:
        candidates.append(Path(os.path.expandvars(os.path.expanduser(explicit))))
    candidates.extend(d / "nexora_smtp.json" for d in search_dirs if d is not None)
    target_abs = os.path.normcase(os.path.abspath(target))
    for candidate in candidates:
        path = str(candidate)
        if not candidate.is_file():
            continue
        if os.path.normcase(os.path.abspath(path)) == target_abs:
            return path
        try:
            os.makedirs(USER_DATA_DIR, exist_ok=True)
            shutil.copy2(path, target)
            logging.info("Migrated existing mail settings into the user profile")
            return target
        except OSError:
            return path
    archives = [
        Path(BASE_DIR).parent / "dist.zip", Path(os.getcwd()) / "dist.zip",
        downloads / "dist.zip", desktop / "dist.zip",
    ]
    if downloads.is_dir():
        archives.extend(p for p in downloads.glob("*.zip") if "nexora" in p.name.lower())
    if desktop.is_dir():
        archives.extend(p for p in desktop.glob("*.zip") if "nexora" in p.name.lower())
    seen = set()
    for archive_path in archives:
        archive_key = os.path.normcase(os.path.abspath(str(archive_path)))
        if archive_key in seen or not archive_path.is_file():
            continue
        seen.add(archive_key)
        try:
            with zipfile.ZipFile(archive_path, "r") as archive:
                members = [name for name in archive.namelist()
                           if name.replace("\\", "/").rsplit("/", 1)[-1].lower() == "nexora_smtp.json"]
                if not members:
                    continue
                member = next((name for name in members if name.replace("\\", "/").lower().endswith("dist/nexora_smtp.json")), members[0])
                if archive.getinfo(member).file_size > 65536:
                    continue
                raw = archive.read(member)
                config = json.loads(raw.decode("utf-8-sig"))
                if not isinstance(config, dict) or not all(str(config.get(k, "")).strip() for k in ("host", "username", "password")):
                    continue
                os.makedirs(USER_DATA_DIR, exist_ok=True)
                temporary = target + ".tmp"
                with open(temporary, "wb") as file:
                    file.write(raw)
                os.replace(temporary, target)
                logging.info("Imported existing mail settings from a legacy distribution archive")
                return target
        except (OSError, ValueError, KeyError, zipfile.BadZipFile, json.JSONDecodeError):
            logging.warning("Could not import a legacy mail settings archive")
    return None


def load_smtp_config():
    cfg_path = find_smtp_config()
    if cfg_path:
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        if not isinstance(cfg, dict):
            raise ValueError("SMTP config must be a JSON object")
        return cfg, cfg_path

    env_host = os.environ.get("NEXORA_SMTP_HOST", "").strip()
    env_user = os.environ.get("NEXORA_SMTP_USER", "").strip()
    env_pass = os.environ.get("NEXORA_SMTP_PASS", "").strip()
    if env_host and env_user and env_pass:
        return {
            "host": env_host,
            "port": int(os.environ.get("NEXORA_SMTP_PORT", "587")),
            "use_tls": _as_bool(os.environ.get("NEXORA_SMTP_TLS", "1"), True),
            "username": env_user,
            "password": env_pass,
            "sender": os.environ.get("NEXORA_SMTP_SENDER", env_user).strip(),
        }, "ENV"
    return None, None


def read_file_data_uri(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    mime = {
        ".svg": "image/svg+xml", ".png": "image/png",
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".webp": "image/webp", ".ico": "image/x-icon",
    }.get(ext, "application/octet-stream")
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def find_asset_path(names) -> str:
    search_dirs = [
        os.path.join(USER_DATA_DIR, "assets"), os.path.join(BASE_DIR, "assets"),
        BASE_DIR, os.path.join(os.getcwd(), "assets"), os.getcwd(),
    ]
    if hasattr(sys, "_MEIPASS"):
        search_dirs.insert(0, os.path.join(sys._MEIPASS, "assets"))
        search_dirs.insert(1, sys._MEIPASS)
    seen = set()
    for directory in search_dirs:
        key = os.path.normcase(os.path.abspath(directory))
        if key in seen:
            continue
        seen.add(key)
        for fname in names:
            path = os.path.join(directory, fname)
            if os.path.isfile(path):
                return path
    return ""


def make_solid_png_uri(r: int, g: int, b: int) -> str:
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", crc)

    ihdr = struct.pack("!IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    raw = b"\x00" + bytes([r, g, b])
    idat = zlib.compress(raw, level=1)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def get_logo_data_uri() -> str:
    p = find_asset_path(("nexora-logo.svg", "nexora-logo.png", "logo.png", "logo.jpg", "nexora.ico"))
    if p:
        try:
            return read_file_data_uri(p)
        except Exception:
            pass
    return make_solid_png_uri(250, 204, 21)


def get_game_art_uri(key: str) -> str:
    # Prefer bundled raster covers; otherwise load real promotional artwork online.
    mapping = {
        "cs2": ("cs2.jpg", "cs2.webp", "cs2.png"),
        "valorant": ("valorant.jpg", "valorant.webp", "valorant.png"),
        "cod": ("cod.jpg", "cod.webp", "cod.png"),
        "general": ("general.jpg", "general.webp", "general.png", "store.jpg", "store.png"),
    }
    p = find_asset_path(mapping.get(key, ()))
    if p:
        try:
            return read_file_data_uri(p)
        except Exception:
            pass

    remote_art = {
        "cs2": "https://img.nvidiagrid.net/apps/100884811/ZZ/KEY_ART_01_511b71f8-31e3-49fc-9b92-3d22e51f2ea3.jpg",
        "valorant": "https://s3.eu-west-3.amazonaws.com/dexertoes-assets-production-7d0f29e6/uploads/2020/04/16172911/tier-list-agentes-valorant.jpg?w=1200",
        "cod": "https://cdn.cloudflare.steamstatic.com/steam/apps/1938090/header.jpg",
        "general": "https://store.cloudflare.steamstatic.com/public/shared/images/header/logo_steam.svg",
    }
    if key in remote_art:
        return remote_art[key]

    # Offline fallback if the machine has no network connection.
    svg_fallbacks = {
        "cs2": ("cs2.svg",), "valorant": ("valorant.svg",),
        "cod": ("cod.svg",), "general": ("general.svg",),
    }
    fallback = find_asset_path(svg_fallbacks.get(key, ()))
    if fallback:
        try:
            return read_file_data_uri(fallback)
        except Exception:
            pass
    return make_solid_png_uri(40, 46, 62)

def apply_windows_icon(title: str):
    if sys.platform != "win32":
        return
    ico_path = find_asset_path(("nexora.ico",))
    if not ico_path:
        return
    try:
        hwnd = ctypes.windll.user32.FindWindowW(None, title)
        if not hwnd:
            return
        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x0010
        WM_SETICON = 0x0080
        ICON_SMALL = 0
        ICON_BIG = 1
        hicon = ctypes.windll.user32.LoadImageW(None, ico_path, IMAGE_ICON, 0, 0, LR_LOADFROMFILE)
        if hicon:
            ctypes.windll.user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, hicon)
            ctypes.windll.user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, hicon)
    except Exception:
        pass


GAME_DNS = {
    "cs2": {
        "title": "Counter-Strike 2",
        "tag": "VALVE SOURCE 2 · COMPETITIVE",
        "servers": [
            {"name": "Valve EU Relay", "primary": "146.66.152.1", "secondary": "1.1.1.1", "tier": "PRO"},
            {"name": "Cloudflare Gaming Anycast", "primary": "1.1.1.1", "secondary": "1.0.0.1", "tier": "ULTRA"},
            {"name": "Quad9 Security Route", "primary": "9.9.9.9", "secondary": "149.112.112.112", "tier": "PRO"},
            {"name": "NextDNS Ultra Edge", "primary": "45.90.28.0", "secondary": "45.90.30.0", "tier": "ULTRA"},
            {"name": "Control D Gaming", "primary": "76.76.2.2", "secondary": "76.76.10.2", "tier": "ULTRA"},
            {"name": "Lumen / Level3 Core", "primary": "4.2.2.1", "secondary": "4.2.2.2", "tier": "CORE"},
            {"name": "Electro Gaming IR", "primary": "78.157.42.100", "secondary": "78.157.42.101", "tier": "LOW-PING"},
            {"name": "Radar Game Route", "primary": "10.202.10.10", "secondary": "10.202.10.11", "tier": "LOW-PING"},
        ],
    },
    "valorant": {
        "title": "Valorant",
        "tag": "RIOT VANGUARD · 128-TICK",
        "servers": [
            {"name": "Cloudflare Edge", "primary": "1.1.1.1", "secondary": "1.0.0.1", "tier": "ULTRA"},
            {"name": "Google Public DNS", "primary": "8.8.8.8", "secondary": "8.8.4.4", "tier": "CORE"},
            {"name": "NextDNS Low-Jitter", "primary": "45.90.28.0", "secondary": "45.90.30.0", "tier": "ULTRA"},
            {"name": "Control D Pure", "primary": "76.76.2.0", "secondary": "76.76.10.0", "tier": "ULTRA"},
            {"name": "OpenDNS Umbrella", "primary": "208.67.222.222", "secondary": "208.67.220.220", "tier": "PRO"},
            {"name": "Quad9 Route", "primary": "9.9.9.9", "secondary": "149.112.112.112", "tier": "PRO"},
            {"name": "Shecan Resolver", "primary": "178.22.122.100", "secondary": "185.51.200.2", "tier": "BYPASS"},
            {"name": "403.online Shield", "primary": "10.202.10.202", "secondary": "10.202.10.102", "tier": "BYPASS"},
        ],
    },
    "cod": {
        "title": "Call of Duty",
        "tag": "BATTLENET · WARZONE & MP",
        "servers": [
            {"name": "BattleNet Route", "primary": "137.221.105.2", "secondary": "1.1.1.1", "tier": "PRO"},
            {"name": "Cloudflare Warp-DNS", "primary": "1.1.1.1", "secondary": "1.0.0.1", "tier": "ULTRA"},
            {"name": "Google Resolver", "primary": "8.8.8.8", "secondary": "8.8.4.4", "tier": "CORE"},
            {"name": "AdGuard Unfiltered", "primary": "94.140.14.14", "secondary": "94.140.15.15", "tier": "ULTRA"},
            {"name": "Control D Gaming", "primary": "76.76.2.2", "secondary": "76.76.10.2", "tier": "ULTRA"},
            {"name": "Radar Game", "primary": "10.202.10.10", "secondary": "10.202.10.11", "tier": "LOW-PING"},
            {"name": "Electro Gaming", "primary": "78.157.42.100", "secondary": "78.157.42.101", "tier": "LOW-PING"},
            {"name": "Lumen Backbone", "primary": "4.2.2.3", "secondary": "4.2.2.4", "tier": "CORE"},
        ],
    },
    "general": {
        "title": "General & Store",
        "tag": "STEAM · LAUNCHERS · CDN",
        "servers": [
            {"name": "Shecan Pro", "primary": "178.22.122.100", "secondary": "185.51.200.2", "tier": "BYPASS"},
            {"name": "403.online", "primary": "10.202.10.202", "secondary": "10.202.10.102", "tier": "BYPASS"},
            {"name": "Begzar", "primary": "185.55.226.26", "secondary": "185.55.225.25", "tier": "BYPASS"},
            {"name": "Cloudflare", "primary": "1.1.1.1", "secondary": "1.0.0.1", "tier": "ULTRA"},
            {"name": "NextDNS Edge", "primary": "45.90.28.0", "secondary": "45.90.30.0", "tier": "ULTRA"},
            {"name": "Yandex Basic", "primary": "77.88.8.8", "secondary": "77.88.8.1", "tier": "CORE"},
            {"name": "AdGuard Unfiltered", "primary": "94.140.14.14", "secondary": "94.140.15.15", "tier": "PRO"},
            {"name": "Quad9", "primary": "9.9.9.9", "secondary": "149.112.112.112", "tier": "PRO"},
        ],
    },
}

VIP_SERVERS = [
    {"name": "Cloudflare DNS", "primary": "1.1.1.1", "secondary": "1.0.0.1"},
    {"name": "Google Public DNS", "primary": "8.8.8.8", "secondary": "8.8.4.4"},
    {"name": "Quad9 DNS", "primary": "9.9.9.9", "secondary": "149.112.112.112"},
    {"name": "AdGuard DNS", "primary": "94.140.14.14", "secondary": "94.140.15.15"},
    {"name": "OpenDNS", "primary": "208.67.222.222", "secondary": "208.67.220.220"},
    {"name": "NextDNS", "primary": "45.90.28.0", "secondary": "45.90.30.0"},
]


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            pass_hash TEXT NOT NULL,
            salt TEXT NOT NULL,
            verified INTEGER DEFAULT 0,
            otp_code TEXT,
            otp_expires REAL DEFAULT 0,
            is_vip INTEGER DEFAULT 0,
            otp_attempts INTEGER DEFAULT 0,
            otp_last_sent REAL DEFAULT 0
        )"""
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
    if "otp_attempts" not in columns:
        conn.execute("ALTER TABLE users ADD COLUMN otp_attempts INTEGER DEFAULT 0")
    if "otp_last_sent" not in columns:
        conn.execute("ALTER TABLE users ADD COLUMN otp_last_sent REAL DEFAULT 0")
    conn.commit()
    conn.close()


def hash_password(password: str, salt: str = None):
    if not salt:
        salt = os.urandom(16).hex()
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), 150000).hex()
    return digest, salt


def send_otp_email(email: str, code: str):
    try:
        cfg, _ = load_smtp_config()
        if not cfg:
            logging.warning("SMTP configuration is not available; the verification email was not sent")
            return False, "ارسال کد تأیید در حال حاضر امکان‌پذیر نیست؛ لطفاً بعداً دوباره تلاش کنید"

        host = str(cfg.get("host", "")).strip()
        port = int(cfg.get("port", 587))
        username = str(cfg.get("username", "")).strip()
        raw_pass = str(cfg.get("password", "")).strip()
        password = raw_pass.replace(" ", "") if "gmail" in host.lower() else raw_pass
        sender = str(cfg.get("sender") or username).strip()
        use_tls = _as_bool(cfg.get("use_tls"), port == 587)
        security = str(cfg.get("security", "")).strip().lower()

        if not host or not username or not password or not sender:
            return False, "اطلاعات SMTP ناقص است؛ میزبان، نام کاربری، رمز و فرستنده را بررسی کنید"
        if not (1 <= port <= 65535):
            return False, "پورت SMTP معتبر نیست"

        msg = EmailMessage()
        msg["Subject"] = "کد تایید حساب Nexora Pro"
        msg["From"] = sender
        msg["To"] = email
        msg.set_content(f"کد تایید ۶ رقمی شما در Nexora Pro:\n\n{code}\n\nاین کد تا ۱۰ دقیقه معتبر است")

        if security == "ssl" or port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=20, context=ssl.create_default_context()) as smtp:
                smtp.login(username, password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=20) as smtp:
                smtp.ehlo()
                if security == "starttls" or use_tls or port == 587:
                    smtp.starttls(context=ssl.create_default_context())
                    smtp.ehlo()
                smtp.login(username, password)
                smtp.send_message(msg)
        return True, "کد تایید به ایمیل شما ارسال شد"
    except Exception as exc:
        logging.exception("OTP email delivery failed")
        return False, f"ارسال ایمیل انجام نشد؛ تنظیمات SMTP یا اتصال را بررسی کنید ({type(exc).__name__})"


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def run_hidden(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def get_adapter() -> str:
    res = run_hidden([
        "powershell", "-NoProfile", "-Command",
        "Get-NetAdapter | Where-Object {$_.Status -eq 'Up'} | Select-Object -First 1 -ExpandProperty Name",
    ])
    return res.stdout.strip() or "Wi-Fi"


def ping_ip(ip: str, count: int = 4) -> dict:
    res = run_hidden(["ping", "-n", str(count), "-w", "650", ip])
    times = [int(m) for m in re.findall(r"time[=<](\d+)ms", res.stdout)]
    loss_m = re.search(r"\((\d+)% loss\)", res.stdout)
    loss = int(loss_m.group(1)) if loss_m else 100
    if not times:
        return {"avg": 999.0, "jitter": 999.0, "loss": 100, "score": 9999.0}
    avg = round(statistics.mean(times), 1)
    jitter = round(statistics.mean(abs(times[i] - times[i - 1]) for i in range(1, len(times))), 1) if len(times) > 1 else 0.0
    score = round(avg + jitter * 2.0 + loss * 6.0, 1)
    return {"avg": avg, "jitter": jitter, "loss": loss, "score": score}


HTML_UI = r"""<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head>
<meta charset="UTF-8">
<link href="https://fonts.googleapis.com/css2?family=Vazirmatn:wght@400;600;700;800;900&display=swap" rel="stylesheet">
<style>
  :root {
    --bg: #090b10;
    --panel: rgba(19, 23, 33, 0.88);
    --panel-2: rgba(29, 35, 50, 0.96);
    --gold: #facc15;
    --gold-2: #eab308;
    --gold-soft: rgba(250, 204, 21, 0.14);
    --text: #f1f5f9;
    --muted: #94a3b8;
    --line: rgba(255, 255, 255, 0.08);
    --ok: #34d399;
    --err: #f87171;
  }
  * { box-sizing: border-box; font-family: "Vazirmatn", sans-serif; }
  /* 1.0.5 premium dashboard polish */
  body { direction: rtl; background-color:#07080c; }
  .sidebar, .main { direction: rtl; }
  .sidebar { width: 248px; padding: 22px 16px; background:linear-gradient(180deg,#090a0d 0%,#101116 100%); border-left:0; border-right:1px solid rgba(250,204,21,.15); }
  .brand { min-height:90px; gap:14px; padding:4px 8px 20px; margin-bottom:12px; }
  .logo-img { width:72px; height:72px; border-radius:15px; object-fit:contain; padding:3px; border:1px solid rgba(250,204,21,.55); box-shadow:0 0 26px rgba(250,204,21,.22); }
  .nav { min-height:54px; padding:13px 16px; font-size:14px; border:1px solid transparent; }
  .nav { display:flex; align-items:center; gap:12px; }
  .nav-icon { display:inline-grid; place-items:center; width:27px; height:27px; border-radius:8px; color:var(--gold); background:rgba(250,204,21,.09); font-size:15px; }
  .nav.active { background:linear-gradient(100deg,rgba(250,204,21,.18),rgba(250,204,21,.035)); border-color:rgba(250,204,21,.24); box-shadow:inset -3px 0 0 var(--gold),0 8px 24px rgba(0,0,0,.2); }
  .top { min-height:62px; padding:14px 26px; background:rgba(8,9,13,.92); }
  .body { padding:20px 26px 26px; background:linear-gradient(180deg,rgba(255,255,255,.012),transparent 40%); }
  .hero-banner { height:205px; border-radius:18px; border-color:rgba(250,204,21,.42); box-shadow:0 18px 44px rgba(0,0,0,.48),0 0 28px rgba(250,204,21,.055); }
  .hero-overlay { background:linear-gradient(90deg,rgba(5,6,9,.84),rgba(5,6,9,.12) 72%,rgba(5,6,9,.08)); padding:0 30px; }
  .hero-title { font-size:27px; text-shadow:0 4px 20px #000; }
  .card,.kpi { background:linear-gradient(145deg,rgba(23,25,32,.97),rgba(12,14,19,.97)); border-color:rgba(255,255,255,.105); box-shadow:0 12px 30px rgba(0,0,0,.2); }
  .card { border-radius:17px; }
  .kpi { border-radius:15px; padding:15px 17px; }
  .kpi-val { font-size:18px; }
  .btn { border-radius:12px; }
  .btn-gold { background:linear-gradient(135deg,#ffe27a,#d99a08 55%,#facc15); }
  #tab-games { grid-template-columns: minmax(245px, 292px) minmax(0,1fr); gap:14px; }
  #tab-games > .hero-banner { grid-column:1 / -1; }
  #tab-games > :not(.hero-banner):not(.dashboard-vip-card) { grid-column:1 / -1; min-width:0; }
  .dashboard-vip-card { grid-column:1; grid-row:2 / span 4; align-self:stretch; min-height:100%; padding:24px 19px; display:flex; flex-direction:column; align-items:center; text-align:center; border-radius:18px; border:1px solid rgba(250,204,21,.58); background:radial-gradient(circle at 50% 0%,rgba(250,204,21,.20),transparent 42%),linear-gradient(155deg,#17140d,#090a0d 68%); box-shadow:0 16px 42px rgba(0,0,0,.4),inset 0 0 26px rgba(250,204,21,.035); }
  .dashboard-vip-crown { font-size:42px; line-height:1; color:#ffdc70; text-shadow:0 0 24px rgba(250,204,21,.5); margin:5px 0 12px; }
  .dashboard-vip-label { font-size:10px; font-weight:900; letter-spacing:2px; color:var(--gold); }
  .dashboard-vip-title { font-size:20px; font-weight:950; color:#ffe08a; margin-top:7px; }
  .dashboard-vip-card p { color:#cbd5e1; font-size:11px; line-height:2; margin:9px 0 13px; }
  .dashboard-vip-card ul { list-style:none; padding:0; margin:0 0 18px; width:100%; display:grid; gap:12px; text-align:right; }
  .dashboard-vip-card li { color:#e5e7eb; font-size:11px; }
  .dashboard-vip-card li::before { content:"✓"; color:#111; background:var(--gold); border-radius:50%; width:19px; height:19px; display:inline-grid; place-items:center; margin-left:8px; font-weight:900; }
  .dashboard-vip-card .btn { width:100%; margin-top:auto; }
  .dashboard-vip-foot { color:#d5a92f; font-size:9px; font-weight:900; letter-spacing:1.4px; margin-top:17px; }
  @media (max-width:1000px) { #tab-games {grid-template-columns:1fr;} #tab-games > .hero-banner,#tab-games > :not(.hero-banner):not(.dashboard-vip-card) {grid-column:1;} .dashboard-vip-card {grid-column:1;grid-row:auto;min-height:0;} }
  .account-pill { background:linear-gradient(145deg,#191a1f,#0e0f13); border-color:rgba(250,204,21,.16); }
  .about-card { max-width:860px; width:100%; margin:0 auto; display:grid; gap:18px; }
  .about-brand {display:flex;align-items:center;gap:18px;}
  .about-brand img {width:86px;height:86px;object-fit:contain;border-radius:18px;border:1px solid rgba(250,204,21,.4);padding:5px;background:#090a0d;box-shadow:0 0 28px rgba(250,204,21,.18);}
  .about-title {font-size:24px;font-weight:950;letter-spacing:2px;color:#ffe08a;}
  .about-subtitle {font-size:10px;letter-spacing:2px;color:var(--muted);}
  .about-version {padding:12px 16px;border:1px solid var(--line);border-radius:12px;color:var(--muted);}
  .about-version strong {color:var(--gold);margin-right:8px;}
  .about-card p {color:#d1d5db;line-height:2;}
  .about-grid {display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;}
  .about-grid .stat-tile {display:grid;gap:8px;}
  .about-grid span {font-size:11px;color:var(--muted);}
  .about-note {font-size:11px;color:var(--muted);border-top:1px solid var(--line);padding-top:14px;}
  .custom-titlebar {position:fixed;top:0;left:0;right:0;z-index:1000;height:42px;display:flex;align-items:center;justify-content:space-between;padding:0 12px 0 8px;background:linear-gradient(90deg,#090a0d,#17130a,#090a0d);border-bottom:1px solid rgba(250,204,21,.24);color:#f8e6a0;-webkit-app-region:drag;user-select:none;}
  .custom-titlebar .window-actions {display:flex;gap:6px;-webkit-app-region:no-drag;}
  .window-action {width:34px;height:28px;border:1px solid rgba(250,204,21,.12);border-radius:7px;background:rgba(255,255,255,.045);color:#f5d56b;cursor:pointer;font-size:15px;}
  .window-action:hover {background:rgba(250,204,21,.16);}
  .window-action.close:hover {background:#9f2525;color:#fff;border-color:#c44;}
  .titlebar-brand {font-size:12px;font-weight:900;letter-spacing:1.2px;display:flex;align-items:center;gap:9px;}
  .titlebar-brand img {width:25px;height:25px;object-fit:contain;border-radius:6px;}
  @media(max-width:720px){.about-grid{grid-template-columns:1fr;}}
  .game-item img { width:78px; height:48px; object-fit:contain; background:#090b10; }
  @media (max-width:900px) { .sidebar { width:205px; } .body { padding:14px; } .hero-banner {height:170px;} }
  @media (max-width:680px) { .sidebar { width:160px; padding:10px 8px; } .nav {font-size:12px;min-height:46px;} .logo-img {width:44px;height:44px;} .top {padding:10px 12px;} }
  body {
    margin: 0; height: 100vh; display: flex; flex-direction:row-reverse; color: var(--text); overflow: hidden;
    background:
      radial-gradient(circle at 86% 12%, rgba(250, 204, 21, 0.13), transparent 36%),
      radial-gradient(circle at 14% 88%, rgba(56, 189, 248, 0.08), transparent 40%),
      linear-gradient(rgba(255,255,255,0.022) 1px, transparent 1px),
      linear-gradient(90deg, rgba(255,255,255,0.022) 1px, transparent 1px),
      var(--bg);
    background-size: 100% 100%, 100% 100%, 32px 32px, 32px 32px, 100% 100%;
  }

  .toast {
    position: fixed; top: 16px; left: 50%; transform: translateX(-50%) translateY(-100px);
    background: #141925; border: 1px solid var(--gold); color: var(--text);
    padding: 11px 22px; border-radius: 12px; font-size: 13px; font-weight: 700;
    box-shadow: 0 16px 40px rgba(0,0,0,.6); z-index: 999;
    transition: transform .3s cubic-bezier(.2,.85,.25,1);
  }
  .toast.show { transform: translateX(-50%) translateY(0); }
  .toast.err { border-color: var(--err); color: #fecaca; }

  .sidebar {
    margin-top:42px;height:calc(100vh - 42px);width: 224px; background: rgba(13, 16, 23, 0.94);
    border-left: 1px solid var(--line); backdrop-filter: blur(14px);
    padding: 16px 12px; display: flex; flex-direction: column; gap: 6px;
  }
  .brand {
    display: flex; align-items: center; gap: 11px; padding: 0 6px 14px;
    border-bottom: 1px solid var(--line); margin-bottom: 6px;
  }
  .logo-img {
    width: 42px; height: 42px; border-radius: 11px; object-fit: cover; object-position: center 20%;
    border: 1px solid rgba(250,204,21,.5);
    box-shadow: 0 0 20px rgba(250,204,21,.25);
    background: #111318;
  }
  .nav {
    background: none; border: 0; color: var(--muted); text-align: right;
    padding: 10px 13px; border-radius: 10px; font-size: 13px; cursor: pointer;
    transition: transform .15s, background .15s, color .15s;
  }
  .nav:hover { background: var(--panel-2); color: var(--text); transform: translateX(-2px); }
  .nav.active { background: var(--gold-soft); color: var(--gold); font-weight: 800; box-shadow: inset -3px 0 0 var(--gold); }
  .account-pill {
    margin-top: auto; background: var(--panel-2); border: 1px solid var(--line);
    border-radius: 12px; padding: 10px 12px; font-size: 12px; color: var(--muted);
  }

  .main { margin-top:42px;height:calc(100vh - 42px);flex: 1; display: flex; flex-direction: column; overflow: hidden; min-width:0; }
  .top {
    padding: 12px 22px; border-bottom: 1px solid var(--line);
    display: flex; justify-content: space-between; align-items: center;
    background: rgba(12, 15, 22, 0.72); backdrop-filter: blur(10px);
  }
  .conn-badge {
    display: inline-flex; align-items: center; gap: 8px;
    padding: 6px 14px; border-radius: 999px;
    background: linear-gradient(135deg, rgba(250,204,21,0.14), rgba(20,24,33,0.95));
    border: 1px solid rgba(250,204,21,0.36);
    font-size: 12px; font-weight: 700;
  }
  .conn-dot {
    width: 8px; height: 8px; border-radius: 50%; background: var(--ok);
    box-shadow: 0 0 12px var(--ok); animation: pulse 1.8s infinite;
  }
  @keyframes pulse { 0%, 100% { transform: scale(1); opacity: 1; } 50% { transform: scale(1.25); opacity: .45; } }

  .body { padding: 16px 22px; overflow-y: auto; flex: 1; }
  .page { display: none; gap: 14px; align-content: start; animation: fadeIn .25s ease; }
  .page.active { display: grid; }
  @keyframes fadeIn { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: translateY(0); } }

  .hero-banner {
    position: relative; height: 168px; border-radius: 16px; overflow: hidden;
    border: 1px solid rgba(250,204,21,0.28);
    box-shadow: 0 14px 36px rgba(0,0,0,.45);
    background: #0d1017;
  }
  .hero-banner img {
    width: 100%; height: 100%; object-fit: contain; object-position: center center; padding: 8px; background:rgba(5,7,11,.48);
    display: block; transition: transform .45s ease;
  }
  .hero-banner:hover img { transform: scale(1.02); }
  .hero-overlay {
    position: absolute; inset: 0;
    background: linear-gradient(90deg, rgba(9,11,16,0.92) 0%, rgba(9,11,16,0.45) 58%, rgba(9,11,16,0.16) 100%);
    display: flex; align-items: center; justify-content: space-between; padding: 0 22px;
  }
  .hero-tag { font-size: 11px; color: var(--gold); font-weight: 800; letter-spacing: 1px; }
  .hero-title { font-size: 22px; font-weight: 900; margin-top: 2px; }

  .kpi-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; }
  .kpi {
    background: var(--panel); border: 1px solid var(--line); border-radius: 13px;
    padding: 11px 14px; transition: border-color .2s, transform .2s;
  }
  .kpi:hover { border-color: rgba(250,204,21,0.4); transform: translateY(-2px); }
  .kpi-label { font-size: 11px; color: var(--muted); }
  .kpi-val { font-size: 16px; font-weight: 800; color: var(--gold); margin-top: 2px; }

  .controls { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
  .games-drop { position: relative; display: inline-block; }
  .games-trigger {
    display: inline-flex; align-items: center; gap: 10px;
    background: var(--panel-2); color: var(--text);
    border: 1px solid rgba(250,204,21,.45);
    padding: 10px 16px; border-radius: 11px;
    font-size: 13px; font-weight: 700; cursor: pointer;
  }
  .games-menu {
    display: none; position: absolute; top: calc(100% + 6px); right: 0;
    min-width: 280px; background: #141925;
    border: 1px solid var(--line); border-radius: 13px;
    padding: 6px; box-shadow: 0 20px 44px rgba(0,0,0,.65); z-index: 100;
  }
  .games-drop.open .games-menu { display: grid; gap: 4px; }
  .game-item {
    width: 100%; background: rgba(255,255,255,0.02); border: 1px solid transparent;
    color: var(--text); text-align: right; padding: 7px 10px; border-radius: 10px;
    font-size: 13px; font-weight: 700; cursor: pointer;
    display: flex; align-items: center; gap: 10px; transition: .15s;
  }
  .game-item img {
     width: 64px; height: 36px; border-radius: 7px; object-fit: contain;
     object-position: center center; flex-shrink: 0; background: #0d1017;
     border: 1px solid rgba(255,255,255,.08);
   }
  .game-item:hover, .game-item.selected { background: var(--gold-soft); border-color: rgba(250,204,21,.4); color: var(--gold); }

  .scan-bar {
    display: none; position: relative; overflow: hidden;
    background: linear-gradient(90deg, rgba(250,204,21,0.18), rgba(56,189,248,0.08), rgba(250,204,21,0.18));
    background-size: 200% 100%;
    border: 1px solid rgba(250,204,21,0.55);
    border-radius: 14px; padding: 14px 18px;
    font-size: 13px; font-weight: 800; color: var(--gold);
    box-shadow: 0 0 28px rgba(250,204,21,0.16);
    animation: bgShift 2.2s linear infinite;
  }
  .scan-bar.active { display: flex; align-items: center; justify-content: space-between; }
  .scan-bar::after {
    content: ""; position: absolute; bottom: 0; right: 0; height: 3px; width: 55%;
    background: linear-gradient(90deg, transparent, var(--gold), #38bdf8, transparent);
    animation: scanSweep 1s infinite ease-in-out;
  }
  @keyframes bgShift { 0% { background-position: 0% 50%; } 100% { background-position: 200% 50%; } }
  @keyframes scanSweep { 0% { transform: translateX(120%); } 100% { transform: translateX(-240%); } }
  .radar {
    width: 22px; height: 22px; border-radius: 50%;
    border: 2px solid var(--gold); position: relative;
    box-shadow: 0 0 14px rgba(250,204,21,.5);
  }
  .radar::after {
    content: ""; position: absolute; inset: 3px; border-radius: 50%;
    border-top: 2px solid #38bdf8; animation: spin .7s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }

  .card {
    background: var(--panel); border: 1px solid var(--line);
    border-radius: 15px; overflow: hidden; backdrop-filter: blur(12px);
  }
  .card-pad { padding: 22px; }
  .full-grid { display: grid; grid-template-columns: minmax(0, 1.35fr) minmax(0, 0.65fr); gap: 16px; align-items: start; }
  .vip-gate-grid { display: grid; grid-template-columns: minmax(0, 1.2fr) minmax(0, 0.8fr); gap: 16px; align-items: stretch; }
  .stat-tile {
     background: rgba(255,255,255,0.025); border: 1px solid var(--line);
     border-radius: 12px; padding: 14px 16px;
   }
   .vip-shell { display: grid; gap: 16px; max-width: 940px; margin: 0 auto; }
   .vip-gate-card { display: grid; grid-template-columns: 150px minmax(0,1fr); gap: 24px; align-items: center; padding: 28px; background: radial-gradient(circle at 12% 18%, rgba(250,204,21,.16), transparent 34%), linear-gradient(145deg, #171c28, #10141d 72%); border-color: rgba(250,204,21,.28); }
   .vip-emblem { width: 128px; height: 128px; display: grid; place-items: center; position: relative; border-radius: 34px; color: #17120a; font-size: 31px; font-weight: 1000; letter-spacing: 1px; background: linear-gradient(145deg, #ffe9a3, #d7a52b 55%, #8d5c12); box-shadow: 0 18px 42px rgba(0,0,0,.32), 0 0 30px rgba(250,204,21,.18); transform: rotate(-4deg); }
   .vip-emblem::before { content: ""; position: absolute; inset: 7px; border: 1px solid rgba(32,23,5,.42); border-radius: 28px; }
   .vip-emblem::after { content: ""; position: absolute; width: 44px; height: 4px; bottom: 23px; border-radius: 4px; background: rgba(32,23,5,.42); }
   .vip-copy { display: grid; gap: 11px; min-width: 0; }
   .vip-kicker { color: var(--gold); font-size: 10px; font-weight: 900; letter-spacing: 2px; }
   .vip-title { margin: 0; font-size: 23px; font-weight: 950; }
   .vip-description { margin: 0; color: var(--muted); font-size: 12px; line-height: 1.95; }
   .vip-feature-grid { display: grid; grid-template-columns: repeat(3,minmax(0,1fr)); gap: 9px; margin: 3px 0; }
   .vip-feature { padding: 11px 12px; border: 1px solid rgba(255,255,255,.075); background: rgba(255,255,255,.025); border-radius: 11px; display: grid; gap: 4px; }
   .vip-feature strong { color: var(--gold); font-size: 14px; font-weight: 900; }
   .vip-feature span { color: var(--muted); font-size: 10px; line-height: 1.7; }
   .vip-activation { display: flex; gap: 9px; align-items: center; margin-top: 4px; }
   .vip-activation input { margin: 0; min-width: 0; }
   .vip-panel-head { display: flex; align-items: center; justify-content: space-between; gap: 14px; flex-wrap: wrap; padding: 17px 19px; border-bottom: 1px solid var(--line); }
   .vip-panel-title { font-size: 16px; font-weight: 900; }
   .vip-panel-subtitle { color: var(--muted); font-size: 11px; margin-top: 4px; }
   .vip-active-pill { color: #86efac; background: rgba(34,197,94,.10); border: 1px solid rgba(34,197,94,.24); border-radius: 999px; padding: 6px 11px; font-size: 10px; font-weight: 900; }
   .vip-summary { display: grid; grid-template-columns: repeat(3,minmax(0,1fr)); gap: 9px; padding: 13px 16px; }
   .vip-note { color: var(--muted); font-size: 10px; line-height: 1.8; padding: 0 17px 14px; }
   .vip-panel .scan-bar { margin: 0 16px 12px !important; }
   @media (max-width: 700px) {
     .vip-gate-card { grid-template-columns: 1fr; justify-items: start; padding: 20px; }
     .vip-emblem { width: 84px; height: 84px; border-radius: 24px; font-size: 23px; }
     .vip-emblem::before { border-radius: 18px; }
     .vip-emblem::after { bottom: 14px; width: 30px; }
     .vip-feature-grid, .vip-summary { grid-template-columns: 1fr; }
     .vip-activation { align-items: stretch; flex-direction: column; }
   }
  .btn {
    background: var(--panel-2); color: var(--text); border: 1px solid var(--line);
    padding: 10px 16px; border-radius: 11px; font-size: 13px; font-weight: 700;
    cursor: pointer; transition: transform .15s, border-color .15s;
  }
  .btn:hover:not(:disabled) { border-color: var(--gold); transform: translateY(-1px); }
  .btn:disabled { opacity: .55; cursor: not-allowed; }
  .btn-gold {
    background: linear-gradient(135deg, var(--gold), var(--gold-2));
    color: #0b0d12; border-color: var(--gold); font-weight: 900;
    box-shadow: 0 8px 22px rgba(250,204,21,0.22);
  }

  .tier-badge {
    display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 10px;
    font-weight: 800; background: rgba(250,204,21,0.14); color: var(--gold); margin-right: 6px;
  }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { padding: 11px 14px; text-align: right; border-bottom: 1px solid var(--line); }
  th { background: rgba(11, 14, 21, 0.78); color: var(--muted); font-size: 11px; font-weight: 800; }
  tr { transition: background .15s; }
  tbody tr:hover { background: rgba(255,255,255,0.03); }
  tr.top-row { background: rgba(250,204,21,.08); }
  tr.top-row td:first-child { border-right: 3px solid var(--gold); }

  input {
    width: 100%; background: rgba(9, 11, 16, 0.92); color: var(--text);
    border: 1px solid var(--line); border-radius: 10px;
    padding: 11px 14px; font-size: 13px; outline: none; margin-bottom: 10px;
  }
  input:focus { border-color: var(--gold); box-shadow: 0 0 0 3px rgba(250,204,21,.12); }

  .settings-grid { display: grid; grid-template-columns: minmax(0, 780px); justify-content: center; gap: 14px; align-items: start; }
  .settings-main-card { min-height: 0; padding: 26px; }
  .settings-title { font-size: 21px; font-weight: 900; margin-top: 0; }
  .settings-description { color: var(--muted); font-size: 12px; margin-top: 7px; line-height: 1.9; }
  .settings-version-row { display: flex; align-items: center; justify-content: space-between; margin: 22px 0 15px; padding: 15px 16px; border: 1px solid var(--line); background: rgba(255,255,255,.025); border-radius: 13px; }
  .settings-label { color: var(--muted); font-size: 11px; }
  .settings-version { color: var(--gold); font-size: 19px; font-weight: 900; margin-top: 3px; direction: ltr; text-align: right; }
  .update-card { display: grid; grid-template-columns: auto 1fr; gap: 13px; align-items: center; background: linear-gradient(110deg, rgba(250,204,21,.09), rgba(19,23,33,.94)); border: 1px solid rgba(250,204,21,.22); border-radius: 15px; padding: 18px; }
  .update-icon { width: 42px; height: 42px; display: grid; place-items: center; border-radius: 13px; background: var(--gold-soft); color: var(--gold); font-size: 25px; font-weight: 900; }
  .update-copy { display: grid; gap: 5px; min-width: 0; }
  .update-title { color: var(--gold); font-weight: 900; font-size: 14px; }
  .update-status { color: var(--muted); font-size: 12px; line-height: 1.8; }
  .update-actions { grid-column: 1 / -1; display: flex; flex-wrap: wrap; gap: 9px; }
  .download-progress { grid-column: 1 / -1; display:grid; gap:9px; margin-top:2px; padding:14px 15px; border:1px solid rgba(250,204,21,.24); border-radius:13px; background:rgba(7,10,15,.72); }
  .download-progress-head { display:flex; align-items:center; justify-content:space-between; gap:12px; color:var(--text); font-size:12px; }
  .download-progress-head span { color:var(--gold); font-weight:900; direction:ltr; font-variant-numeric:tabular-nums; }
  .download-progress-track { height:9px; border-radius:99px; overflow:hidden; background:rgba(255,255,255,.09); box-shadow:inset 0 1px 3px rgba(0,0,0,.45); }
  .download-progress-fill { height:100%; width:0%; border-radius:99px; background:linear-gradient(90deg,#a66b08,#facc15,#fff0a6); box-shadow:0 0 16px rgba(250,204,21,.38); transition:width .22s ease; }
  .download-progress-detail { color:var(--muted); font-size:11px; line-height:1.8; }
    @media (max-width: 900px) {
    .sidebar { width: 184px; }
    .body { padding: 12px; }
    .full-grid, .vip-gate-grid, .settings-grid { grid-template-columns: 1fr; }
    .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .hero-banner { height: 145px; }
  }
  @media (max-width: 680px) {
    .sidebar { width: 150px; padding: 12px 8px; }
    .top { padding: 10px 12px; }
    .update-actions { grid-column: 1; }
  }
</style>
</head>
<body>
  <div id="toast" class="toast"></div>
  <div class="custom-titlebar">
    <div class="titlebar-brand"><img id="titlebarLogo" alt=""> NEXORA PRO</div>
    <div class="window-actions">
      <button class="window-action" title="کوچک‌کردن" onclick="window.pywebview.api.minimize_window()">−</button>
      <button class="window-action close" title="بستن" onclick="window.pywebview.api.close_window()">×</button>
    </div>
  </div>
  <aside class="sidebar">
    <div class="brand">
      <img id="appLogo" class="logo-img" alt="Nexora Pro">
      <div>
        <div style="font-weight:900;font-size:15px;">Nexora Pro</div>
        <div style="font-size:11px;color:var(--muted);">Game DNS Hub</div>
      </div>
    </div>
    <button class="nav active" data-title="DNS بازی‌ها" onclick="openTab('games', this)"><span class="nav-icon">⌘</span> DNS بازی‌ها</button>
    <button class="nav" data-title="VIP" onclick="openTab('vip', this)"><span class="nav-icon">♛</span> VIP</button>
    <button class="nav" data-title="تنظیمات" onclick="openTab('settings', this)"><span class="nav-icon">⚙</span> تنظیمات</button>
    <button class="nav" data-title="حساب کاربری" onclick="openTab('account', this)"><span class="nav-icon">♙</span> حساب کاربری</button>
    <button class="nav" data-title="درباره برنامه" onclick="openTab('about', this)"><span class="nav-icon">ⓘ</span> درباره برنامه</button>
    <div class="account-pill" id="accPill">وضعیت: مهمان</div>
  </aside>

  <section class="main">
    <div class="top">
      <div id="tabTitle" style="font-weight:900;font-size:15px;">DNS بازی‌ها</div>
      <div class="conn-badge">
        <span class="conn-dot"></span>
        <span id="connText">در حال بررسی</span>
      </div>
    </div>

    <div class="body">
      <div id="tab-games" class="page active">
        <div class="hero-banner">
          <img id="gameHeroImg" alt="">
          <div class="hero-overlay">
            <div>
              <div class="hero-tag" id="gameHeroTag">VALVE SOURCE 2 · COMPETITIVE</div>
              <div class="hero-title" id="gameHeroTitle">Counter-Strike 2</div>
            </div>
            <div style="text-align:left;font-size:12px;color:#cbd5e1;">
              <div>تعداد سرورها: <b id="serverCount" style="color:var(--gold)">8</b></div>
              <div>حالت انتخاب: <b>Smart Score</b></div>
            </div>
          </div>
        </div>


        <div class="kpi-grid">
          <div class="kpi"><div class="kpi-label">بهترین پینگ</div><div class="kpi-val" id="kpiBest">--</div></div>
          <div class="kpi"><div class="kpi-label">میانگین جیتر</div><div class="kpi-val" id="kpiJitter">--</div></div>
          <div class="kpi"><div class="kpi-label">پکت‌لاس</div><div class="kpi-val" id="kpiLoss">--</div></div>
          <div class="kpi"><div class="kpi-label">DNS فعال</div><div class="kpi-val" id="kpiActive">DHCP</div></div>
        </div>

        <div class="controls">
          <div id="gamesDrop" class="games-drop">
            <button class="games-trigger" onclick="toggleDrop(event)">
              <span>Games</span>
              <span style="color:var(--gold);font-size:12px;" id="selectedGameLabel">Counter-Strike 2</span>
              <span style="font-size:10px;opacity:.7;">▼</span>
            </button>
            <div class="games-menu" id="gamesMenu"></div>
          </div>

          <button id="scanGameBtn" class="btn btn-gold" onclick="scanGame()">اسکن هوشمند DNS</button>
          <button class="btn" onclick="resetDns()">بازنشانی تنظیمات DNS</button>
        </div>

        <div id="gameScanBar" class="scan-bar">
          <div style="display:flex;align-items:center;gap:12px;">
            <span class="radar"></span>
            <span>در حال بررسی کیفیت پاسخ سرورهای منتخب</span>
          </div>
          <span style="font-size:11px;color:var(--text);opacity:.85;">LIVE SCAN</span>
        </div>

        <div class="card">
          <table>
            <thead><tr><th>سرور</th><th>پینگ</th><th>جیتر</th><th>پکت‌لاس</th><th>اتصال</th></tr></thead>
            <tbody id="gameRows"><tr><td colspan="5" style="text-align:center;color:var(--muted);">یک بازی انتخاب کنید و اسکن را بزنید</td></tr></tbody>
          </table>
        </div>
      </div>

      <div id="tab-vip" class="page">
        <div id="vipGate" class="vip-shell">
          <div class="card vip-gate-card">
            <div class="vip-emblem" aria-hidden="true">VIP</div>
            <div class="vip-copy">
              <div class="vip-kicker">NEXORA · MEMBERSHIP</div>
              <h2 class="vip-title">تجربهٔ پیشرفتهٔ Nexora</h2>
              <p class="vip-description">با اشتراک VIP به ابزارهای تکمیلی سنجش DNS و بررسی دقیق‌تر کیفیت پاسخ دسترسی پیدا می‌کنید. برای فعال‌سازی، ابتدا با حساب تأییدشده وارد شوید.</p>
              <div class="vip-feature-grid">
                <div class="vip-feature"><strong>۶ پروفایل</strong><span>ارائه‌دهندگان شناخته‌شدهٔ DNS</span></div>
                <div class="vip-feature"><strong>۵ درخواست</strong><span>سنجش ICMP برای هر آدرس</span></div>
                <div class="vip-feature"><strong>۳ شاخص</strong><span>پینگ، جیتر و از دست‌رفتن بسته</span></div>
              </div>
              <div class="vip-activation">
                <input id="vipKey" placeholder="کد اشتراک VIP" autocomplete="off">
                <button class="btn btn-gold" onclick="unlockVip()">فعال‌سازی اشتراک</button>
              </div>
            </div>
          </div>
        </div>
        <div id="vipPanel" class="card vip-panel" style="display:none;">
          <div class="vip-panel-head">
            <div>
              <div class="vip-kicker">NEXORA · VIP</div>
              <div class="vip-panel-title">پروفایل‌های تکمیلی DNS</div>
              <div class="vip-panel-subtitle">اندازه‌گیری پاسخ ICMP ارائه‌دهندگان DNS</div>
            </div>
            <span class="vip-active-pill">اشتراک فعال</span>
            <button id="scanVipBtn" class="btn btn-gold" onclick="scanVip()">بررسی پروفایل‌ها</button>
          </div>
          <div class="vip-summary">
            <div class="stat-tile"><div class="settings-label">پروفایل‌ها</div><div style="font-size:18px;font-weight:900;color:var(--gold);margin-top:4px;">۶</div></div>
            <div class="stat-tile"><div class="settings-label">تعداد درخواست هر بررسی</div><div style="font-size:18px;font-weight:900;color:var(--gold);margin-top:4px;">۵</div></div>
            <div class="stat-tile"><div class="settings-label">نوع سنجش</div><div style="font-size:18px;font-weight:900;color:var(--ok);margin-top:4px;">ICMP</div></div>
          </div>
          <div id="vipScanBar" class="scan-bar">
            <div style="display:flex;align-items:center;gap:12px;">
              <span class="radar"></span>
              <span>در حال سنجش پاسخ آدرس‌های DNS</span>
            </div>
            <span style="font-size:11px;color:var(--text);opacity:.85;">LIVE CHECK</span>
          </div>
          <div class="vip-note">نتایج، پاسخ ICMP به آدرس DNS را نشان می‌دهند و تضمینی برای کاهش پینگ سرور بازی نیستند.</div>
          <table>
            <thead><tr><th>پروفایل DNS</th><th>میانگین پینگ</th><th>جیتر</th><th>از دست‌رفتن بسته</th><th>اعمال</th></tr></thead>
            <tbody id="vipRows"><tr><td colspan="5" style="text-align:center;color:var(--muted);">برای شروع، بررسی پروفایل‌ها را انتخاب کنید</td></tr></tbody>
          </table>
        </div>
      </div>
      <div id="tab-settings" class="page">
        <div class="settings-grid">
          <div class="card card-pad settings-main-card">
            <div class="settings-title">تنظیمات برنامه</div>
            <div class="settings-description">نسخهٔ فعلی را بررسی کنید و به‌روزرسانی‌های جدید را مستقیماً از داخل برنامه دریافت کنید.</div>
            <div class="settings-version-row">
              <div>
                <div class="settings-label">نسخهٔ نصب‌شده</div>
                <div class="settings-version" id="currentVersion">1.0.1</div>
              </div>
            </div>
            <div class="update-card">
              <div class="update-icon">↻</div>
              <div class="update-copy">
                <div class="update-title">بررسی نسخه جدید</div>
                <div class="update-status" id="updateStatus">برای بررسی به‌روزرسانی، دکمه را انتخاب کنید.</div>
              </div>
              <div class="update-actions">
                <button id="checkUpdateBtn" class="btn btn-gold" onclick="checkForUpdates(false)">بررسی نسخه جدید</button>
                <button id="downloadUpdateBtn" class="btn" style="display:none;" onclick="downloadUpdate()">دانلود به‌روزرسانی</button>
              </div>
              <div id="downloadProgress" class="download-progress" style="display:none;">
                <div class="download-progress-head"><strong>به‌روزرسانی NEXORA PRO</strong><span id="downloadProgressPercent">0%</span></div>
                <div class="download-progress-track"><div id="downloadProgressFill" class="download-progress-fill"></div></div>
                <div id="downloadProgressDetail" class="download-progress-detail">در انتظار دانلود…</div>
              </div>
            </div>
          </div>
        </div>
      </div>
      <div id="tab-account" class="page">
        <div class="full-grid">
          <div class="card card-pad">
            <div style="font-weight:900;font-size:16px;margin-bottom:14px;">حساب کاربری Nexora</div>
            <input id="accEmail" placeholder="ایمیل">
            <input id="accPass" type="password" placeholder="رمز عبور">
            <div style="display:flex;gap:10px;margin-bottom:10px;">
              <button class="btn btn-gold" style="flex:1;" onclick="loginAcc()">ورود</button>
              <button class="btn" style="flex:1;" onclick="signupAcc()">ثبت‌نام و ارسال کد</button>
            </div>
            <div style="display:flex;gap:10px;margin-bottom:8px;">
              <input id="accOtp" placeholder="کد تایید ۶ رقمی" style="margin-bottom:0;">
              <button class="btn" onclick="verifyAcc()">تایید حساب</button>
            </div>
            <button class="btn" style="width:100%;font-size:12px;" onclick="resendOtp()">ارسال مجدد کد تایید</button>
          </div>

          <div class="card card-pad" style="display:grid;gap:10px;">
            <div class="stat-tile"><div style="font-size:11px;color:var(--muted);">حساب فعال</div><div id="infoEmail" style="font-size:14px;font-weight:800;margin-top:2px;">مهمان</div></div>
            <div class="stat-tile"><div style="font-size:11px;color:var(--muted);">وضعیت تایید</div><div id="infoVerified" style="font-size:14px;font-weight:800;color:var(--gold);margin-top:2px;">تایید نشده</div></div>
            <div class="stat-tile"><div style="font-size:11px;color:var(--muted);">اشتراک VIP</div><div id="infoVip" style="font-size:14px;font-weight:800;color:var(--ok);margin-top:2px;">غیرفعال</div></div>
          </div>
        </div>
      </div>
      <div id="tab-about" class="page">
        <div class="card card-pad about-card">
          <div class="about-brand"><img id="aboutLogo" alt="Nexora Pro"><div><div class="about-title">NEXORA PRO</div><div class="about-subtitle">GAME NETWORK COMPANION</div></div></div>
          <div class="about-version">نسخه <strong id="aboutVersion">1.0.5</strong></div>
          <p>نکسورا پرو ابزاری برای مدیریت تنظیمات DNS و سنجش پاسخ شبکه است.</p>
          <div class="about-grid">
            <div class="stat-tile"><strong>مدیریت DNS</strong><span>تنظیم و بازنشانی DNS کارت شبکه</span></div>
            <div class="stat-tile"><strong>سنجش شبکه</strong><span>اندازه‌گیری پینگ، جیتر و packet loss</span></div>
            <div class="stat-tile"><strong>حساب کاربری</strong><span>ورود و تأیید ایمیل</span></div>
          </div>
          <div class="about-note">نتایج سنجش ICMP لزوماً معادل مسیر واقعی ترافیک بازی نیستند.</div>
        </div>
      </div>
    </div>
  </section>

<script>
  let gameKey = "cs2";
  let gamesMeta = {};
  let user = null;
  let toastTimer = null;
  let updateChecked = false;

  function notify(msg, isErr = false) {
    const t = document.getElementById("toast");
    t.textContent = msg;
    t.className = "toast show" + (isErr ? " err" : "");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.className = "toast"; }, 4500);
  }

  function openTab(id, el) {
    document.querySelectorAll(".page").forEach(p => p.classList.remove("active"));
    document.getElementById("tab-" + id).classList.add("active");
    document.querySelectorAll(".nav").forEach(b => b.classList.remove("active"));
    el.classList.add("active");
    document.getElementById("tabTitle").textContent = el.dataset.title || el.textContent.trim();
    if (id === "settings" && !updateChecked) {
      updateChecked = true;
      checkForUpdates(true);
    }
  }

  function toggleDrop(e) {
    e.stopPropagation();
    document.getElementById("gamesDrop").classList.toggle("open");
  }
  document.addEventListener("click", () => document.getElementById("gamesDrop").classList.remove("open"));

  function applyGameHero(key) {
    const g = gamesMeta[key];
    if (!g) return;
    document.getElementById("selectedGameLabel").textContent = g.title;
    const hero = document.getElementById("gameHeroImg");
    hero.onerror = async () => { hero.onerror = null; hero.src = await window.pywebview.api.game_art_fallback(key); };
    hero.src = g.art;
    document.getElementById("gameHeroTag").textContent = g.tag;
    document.getElementById("gameHeroTitle").textContent = g.title;
    document.getElementById("serverCount").textContent = g.count;
    document.querySelectorAll(".game-item").forEach(i => i.classList.toggle("selected", i.dataset.key === key));
  }

  function pickGame(key) {
    gameKey = key;
    applyGameHero(key);
    document.getElementById("gamesDrop").classList.remove("open");
  }

  async function initUI() {
    const st = await window.pywebview.api.state();
    document.getElementById("connText").textContent = st.adapter;
    if (st.logo) { document.getElementById("appLogo").src = st.logo; document.getElementById("aboutLogo").src = st.logo; document.getElementById("titlebarLogo").src = st.logo; }
    document.getElementById("aboutVersion").textContent = st.version || "1.0.5";
    if (st.version) {
      document.getElementById("currentVersion").textContent = st.version;
      document.getElementById("updateStatus").textContent = "نسخه فعلی " + st.version + " نصب شده است.";
    }

    gamesMeta = st.games || {};
    const menu = document.getElementById("gamesMenu");
    menu.innerHTML = "";
    Object.entries(gamesMeta).forEach(([key, g]) => {
      const btn = document.createElement("button");
      btn.className = "game-item" + (key === gameKey ? " selected" : "");
      btn.dataset.key = key;
      const img = document.createElement("img");
      img.src = g.art;
      img.alt = "";
      img.onerror = async () => { img.onerror = null; img.src = await window.pywebview.api.game_art_fallback(key); };
      const label = document.createElement("span");
      label.textContent = g.title;
      btn.append(img, label);
      btn.onclick = () => pickGame(key);
      menu.appendChild(btn);
    });
    applyGameHero(gameKey);
  }

  function renderTable(targetId, rows, vip) {
    const tb = document.getElementById(targetId);
    tb.innerHTML = "";
    rows.forEach((r, idx) => {
      const tr = document.createElement("tr");
      if (idx === 0) tr.className = "top-row";
      const tierBadge = vip ? "" : `<span class="tier-badge">${r.tier || "PRO"}</span>`;
      tr.innerHTML = `
        <td><b>${r.name}</b>${tierBadge}<br><small style="color:var(--muted)">${r.primary}</small></td>
        <td>${r.avg} ms</td><td>${r.jitter} ms</td><td>${r.loss}%</td>
        <td><button class="btn ${vip ? "btn-gold" : ""}" onclick="connectDns('${r.name}','${r.primary}','${r.secondary}')">اتصال</button></td>`;
      tb.appendChild(tr);
    });

    if (!vip && rows.length) {
      const best = rows[0].avg;
      const avgJitter = (rows.reduce((a, b) => a + b.jitter, 0) / rows.length).toFixed(1);
      const minLoss = Math.min(...rows.map(r => r.loss));
      document.getElementById("kpiBest").textContent = best + " ms";
      document.getElementById("kpiJitter").textContent = avgJitter + " ms";
      document.getElementById("kpiLoss").textContent = minLoss + "%";
    }
  }

  function showScanBar(barId, active) {
    const bar = document.getElementById(barId);
    bar.classList.toggle("active", active);
    bar.style.display = active ? "flex" : "";
  }

  function nextFrame() {
    return new Promise(r => requestAnimationFrame(() => setTimeout(r, 60)));
  }

  async function scanGame() {
    const btn = document.getElementById("scanGameBtn");
    btn.disabled = true;
    showScanBar("gameScanBar", true);
    await nextFrame();
    try {
      const rows = await window.pywebview.api.scan_game(gameKey);
      renderTable("gameRows", rows, false);
      notify("اسکن هوشمند سرورها با موفقیت انجام شد");
    } catch (e) {
      notify("خطا در اسکن سرورها", true);
    } finally {
      showScanBar("gameScanBar", false);
      btn.disabled = false;
    }
  }

  async function scanVip() {
    const btn = document.getElementById("scanVipBtn");
    btn.disabled = true;
    showScanBar("vipScanBar", true);
    await nextFrame();
    try {
      const rows = await window.pywebview.api.scan_vip();
      renderTable("vipRows", rows, true);
      notify("بررسی پروفایل‌های DNS انجام شد");
    } catch (e) {
      notify("بررسی پروفایل‌های DNS انجام نشد", true);
    } finally {
      showScanBar("vipScanBar", false);
      btn.disabled = false;
    }
  }

  async function connectDns(name, p, s) {
    const r = await window.pywebview.api.connect_dns(name, p, s);
    if (r.ok) document.getElementById("kpiActive").textContent = p;
    notify(r.msg, !r.ok);
  }

  async function resetDns() {
    const r = await window.pywebview.api.reset_dns();
    if (r.ok) document.getElementById("kpiActive").textContent = "DHCP";
    notify(r.msg, !r.ok);
  }

  function syncAccount() {
    const pill = document.getElementById("accPill");
    const gate = document.getElementById("vipGate");
    const panel = document.getElementById("vipPanel");
    if (!user) {
      pill.textContent = "وضعیت: مهمان";
      document.getElementById("infoEmail").textContent = "مهمان";
      document.getElementById("infoVerified").textContent = "تایید نشده";
      document.getElementById("infoVip").textContent = "غیرفعال";
      gate.style.display = "grid";
      panel.style.display = "none";
      return;
    }
    pill.textContent = `${user.email} | ${user.verified ? "تاییدشده" : "در انتظار تایید"}${user.vip ? " · VIP" : ""}`;
    document.getElementById("infoEmail").textContent = user.email;
    document.getElementById("infoVerified").textContent = user.verified ? "تایید شده" : "در انتظار تایید";
    document.getElementById("infoVip").textContent = user.vip ? "فعال" : "غیرفعال";
    const canVip = user.verified && user.vip;
    gate.style.display = canVip ? "none" : "grid";
    panel.style.display = canVip ? "block" : "none";
  }

  async function signupAcc() {
    const r = await window.pywebview.api.signup(document.getElementById("accEmail").value.trim(), document.getElementById("accPass").value);
    notify(r.msg, !r.ok);
  }

  async function resendOtp() {
    const r = await window.pywebview.api.resend_otp(document.getElementById("accEmail").value.trim());
    notify(r.msg, !r.ok);
  }

  async function verifyAcc() {
    const r = await window.pywebview.api.verify_otp(document.getElementById("accEmail").value.trim(), document.getElementById("accOtp").value.trim());
    notify(r.msg, !r.ok);
    if (r.ok) { user = r.user; syncAccount(); }
  }

  async function loginAcc() {
    const r = await window.pywebview.api.login(document.getElementById("accEmail").value.trim(), document.getElementById("accPass").value);
    notify(r.msg, !r.ok);
    if (r.ok) { user = r.user; syncAccount(); }
  }

  async function unlockVip() {
    if (!user || !user.verified) { notify("ابتدا حساب تاییدشده وارد کنید", true); return; }
    const r = await window.pywebview.api.activate_vip(user.email, document.getElementById("vipKey").value.trim());
    notify(r.msg, !r.ok);
    if (r.ok) { user.vip = true; syncAccount(); }
  }

  async function checkForUpdates(silent = false) {
    const btn = document.getElementById("checkUpdateBtn");
    const status = document.getElementById("updateStatus");
    const downloadBtn = document.getElementById("downloadUpdateBtn");
    btn.disabled = true;
    status.textContent = "در حال بررسی نسخه جدید…";
    downloadBtn.style.display = "none";
    try {
      const result = await window.pywebview.api.check_for_updates();
      if (!result.ok) {
        status.textContent = result.msg;
        if (!silent) notify(result.msg, true);
        return;
      }
      if (result.is_update) {
        status.textContent = "نسخه جدید " + result.latest_version + " در دسترس است.";
        downloadBtn.style.display = result.download_available ? "inline-block" : "none";
        if (!silent) notify("نسخه جدید Nexora Pro پیدا شد");
      } else {
        status.textContent = "برنامه به‌روز است · نسخه " + result.current_version;
        if (!silent) notify("آخرین نسخه نصب شده است");
      }
    } catch (e) {
      status.textContent = "بررسی به‌روزرسانی انجام نشد؛ اتصال اینترنت را بررسی کنید.";
      if (!silent) notify("ارتباط با سرویس به‌روزرسانی برقرار نشد", true);
    } finally {
      btn.disabled = false;
    }
  }

  let updatePollTimer = null;

  async function pollUpdateProgress() {
    try {
      const p = await window.pywebview.api.get_update_progress();
      const panel = document.getElementById("downloadProgress");
      const fill = document.getElementById("downloadProgressFill");
      const percent = document.getElementById("downloadProgressPercent");
      const detail = document.getElementById("downloadProgressDetail");
      panel.style.display = p.state === "idle" ? "none" : "grid";
      fill.style.width = Math.max(0, Math.min(100, Number(p.percent || 0))) + "%";
      percent.textContent = Math.max(0, Math.min(100, Number(p.percent || 0))) + "%";
      detail.textContent = p.total ? (p.message + " · " + (p.downloaded / 1048576).toFixed(1) + " / " + (p.total / 1048576).toFixed(1) + " MB") : (p.message || "");
      if (p.state === "failed") {
        clearInterval(updatePollTimer); updatePollTimer = null;
        document.getElementById("downloadUpdateBtn").disabled = false;
        notify(p.message || "به‌روزرسانی انجام نشد", true);
      } else if (p.state === "installing") {
        clearInterval(updatePollTimer); updatePollTimer = null;
        document.getElementById("downloadUpdateBtn").disabled = true;
      }
    } catch (e) {}
  }

  async function downloadUpdate() {
    const btn = document.getElementById("downloadUpdateBtn");
    btn.disabled = true;
    document.getElementById("downloadProgress").style.display = "grid";
    document.getElementById("downloadProgressFill").style.width = "0%";
    document.getElementById("downloadProgressPercent").textContent = "0%";
    document.getElementById("downloadProgressDetail").textContent = "در حال آماده‌سازی دانلود امن…";
    try {
      const result = await window.pywebview.api.download_update();
      if (!result.ok) { btn.disabled = false; notify(result.msg, true); return; }
      notify("دانلود نسخه جدید آغاز شد");
      if (updatePollTimer) clearInterval(updatePollTimer);
      updatePollTimer = setInterval(pollUpdateProgress, 300);
      pollUpdateProgress();
    } catch (e) {
      btn.disabled = false; notify("شروع دانلود به‌روزرسانی ناموفق بود", true);
    }
  }

  window.addEventListener("pywebviewready", () => {
    initUI();
    syncAccount();
  });
</script>
</body>
</html>
"""


class Api:
    def __init__(self):
        self.window = None
        self.adapter = get_adapter()
        self.logo = get_logo_data_uri()
        self.game_arts = {k: get_game_art_uri(k) for k in GAME_DNS}

    def minimize_window(self):
        if self.window:
            self.window.minimize()
        return True

    def close_window(self):
        if self.window:
            self.window.destroy()
        return True

    def game_art_fallback(self, key):
        fallbacks = {"cs2": ("cs2.svg",), "valorant": ("valorant.svg",), "cod": ("cod.svg",), "general": ("general.svg",)}
        path = find_asset_path(fallbacks.get(str(key), ()))
        return read_file_data_uri(path) if path else make_solid_png_uri(40, 46, 62)

    def state(self):
        games_meta = {
            k: {
                "title": v["title"],
                "tag": v["tag"],
                "art": self.game_arts.get(k, ""),
                "count": len(v["servers"]),
            }
            for k, v in GAME_DNS.items()
        }
        return {"adapter": self.adapter, "logo": self.logo, "games": games_meta, "version": APP_VERSION}

    def _latest_release(self):
        request = urllib.request.Request(
            GITHUB_RELEASES_API,
            headers={"Accept": "application/vnd.github+json", "User-Agent": "NexoraPro-Updater"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            release = json.loads(response.read().decode("utf-8"))
        if not isinstance(release, dict) or release.get("draft") or release.get("prerelease"):
            raise ValueError("No stable release is available")
        return release

    def check_for_updates(self):
        try:
            release = self._latest_release()
            latest = str(release.get("tag_name", "")).strip().lstrip("vV")
            current = APP_VERSION.lstrip("vV")
            if not latest:
                raise ValueError("Release tag is missing")
            assets = {a.get("name"): a for a in release.get("assets", [])}
            app_asset = assets.get("NexoraPro.exe")
            sha_asset = assets.get("NexoraPro.exe.sha256")
            available = bool(app_asset and (
                re.fullmatch(r"sha256:[a-f0-9]{64}", str(app_asset.get("digest") or "").lower())
                or sha_asset
            ))
            return {
                "ok": True, "current_version": current, "latest_version": latest,
                "is_update": _version_tuple(latest) > _version_tuple(current),
                "download_available": available, "installer_available": False,
                "release_url": release.get("html_url", ""),
                "notes": str(release.get("body", ""))[:3000], "msg": "به‌روزرسانی بررسی شد",
            }
        except urllib.error.HTTPError as exc:
            logging.warning("Update check HTTP error: %s", exc.code)
            return {"ok": False, "msg": "مخزن هنوز نسخه منتشرشده ندارد یا سرویس GitHub در دسترس نیست"}
        except Exception as exc:
            logging.exception("Update check failed")
            return {"ok": False, "msg": f"بررسی نسخه ناموفق بود ({type(exc).__name__})"}

    def download_update(self):
        with UPDATE_LOCK:
            if UPDATE_PROGRESS.get("state") in ("starting", "downloading", "verifying", "installing"):
                return {"ok": False, "msg": "فرایند به‌روزرسانی از قبل در حال اجراست"}
            UPDATE_PROGRESS.update({
                "state": "starting", "percent": 0, "downloaded": 0, "total": 0,
                "message": "در حال آماده‌سازی دانلود امن…", "version": "",
            })
        threading.Thread(target=self._download_update_worker, daemon=True).start()
        return {"ok": True, "started": True, "msg": "دانلود نسخه جدید آغاز شد"}

    def get_update_progress(self):
        return _get_update_progress()

    def _close_for_update(self):
        time.sleep(1.0)
        try:
            for window in list(webview.windows):
                window.destroy()
        except Exception:
            pass
        time.sleep(0.35)
        os._exit(0)

    def _download_update_worker(self):
        partial_path = None
        staged_path = None
        try:
            if sys.platform != "win32" or not getattr(sys, "frozen", False):
                raise RuntimeError("به‌روزرسانی خودکار فقط در نسخه نصب‌شده ویندوز فعال است")

            release = self._latest_release()
            version = str(release.get("tag_name", "")).strip().lstrip("vV")
            assets = {a.get("name"): a for a in release.get("assets", [])}
            app_asset = assets.get("NexoraPro.exe")
            sha_asset = assets.get("NexoraPro.exe.sha256")
            if not app_asset:
                raise ValueError("فایل اجرایی نسخه جدید در انتشار وجود ندارد")

            prefix = f"https://github.com/{GITHUB_REPO}/releases/download/"
            app_url = str(app_asset.get("browser_download_url", ""))
            if not app_url.startswith(prefix):
                raise ValueError("نشانی دانلود معتبر نیست")

            digest = str(app_asset.get("digest") or "").strip().lower()
            digest_match = re.fullmatch(r"sha256:([a-f0-9]{64})", digest)
            if digest_match:
                expected_hash = digest_match.group(1)
            else:
                if not sha_asset:
                    raise ValueError("امضای SHA-256 نسخه جدید موجود نیست")
                sha_url = str(sha_asset.get("browser_download_url", ""))
                if not sha_url.startswith(prefix):
                    raise ValueError("نشانی فایل SHA-256 معتبر نیست")
                headers = {"User-Agent": "NexoraPro-Updater"}
                with urllib.request.urlopen(urllib.request.Request(sha_url, headers=headers), timeout=20) as response:
                    sha_bytes = response.read(4096)
                if sha_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
                    sha_text = sha_bytes.decode("utf-16", errors="replace")
                else:
                    sha_text = sha_bytes.decode("utf-8-sig", errors="replace")
                match = re.search(r"(?i)([a-f0-9]{64})", sha_text)
                if not match:
                    raise ValueError("فایل صحت‌سنجی SHA-256 معتبر نیست")
                expected_hash = match.group(1).lower()

            target_exe = Path(sys.executable).resolve()
            if not target_exe.is_file():
                raise FileNotFoundError("مسیر فایل اجرایی فعلی پیدا نشد")
            update_dir = Path(tempfile.gettempdir()) / "NexoraProUpdate"
            update_dir.mkdir(parents=True, exist_ok=True)
            partial_path = update_dir / f"NexoraPro-{version}-{os.getpid()}.exe.part"
            staged_path = update_dir / f"NexoraPro-{version}-{os.getpid()}.exe"
            total = int(app_asset.get("size") or 0)
            _set_update_progress(state="downloading", percent=0, downloaded=0, total=total,
                                 message="در حال دانلود نسخه جدید…", version=version)

            headers = {"User-Agent": "NexoraPro-Updater", "Accept": "application/octet-stream"}
            digest_calc = hashlib.sha256()
            downloaded = 0
            with urllib.request.urlopen(urllib.request.Request(app_url, headers=headers), timeout=90) as response:
                with partial_path.open("wb") as output:
                    while True:
                        chunk = response.read(128 * 1024)
                        if not chunk:
                            break
                        output.write(chunk)
                        digest_calc.update(chunk)
                        downloaded += len(chunk)
                        percent = min(94, int(downloaded * 94 / total)) if total else 0
                        _set_update_progress(state="downloading", percent=percent, downloaded=downloaded,
                                             total=total, message="در حال دانلود نسخه جدید…", version=version)

            if total and downloaded != total:
                raise ValueError("حجم فایل دانلودشده با حجم اعلام‌شده مطابقت ندارد")
            _set_update_progress(state="verifying", percent=96, downloaded=downloaded, total=total,
                                 message="در حال بررسی صحت فایل دانلودشده…", version=version)
            if not secrets.compare_digest(digest_calc.hexdigest(), expected_hash):
                raise ValueError("تطبیق SHA-256 ناموفق بود؛ فایل جدید اجرا نخواهد شد")

            os.replace(partial_path, staged_path)
            partial_path = None

            def ps_quote(value):
                return "'" + str(value).replace("'", "''") + "'"

            script_path = update_dir / f"install-update-{os.getpid()}.ps1"
            log_path = update_dir / f"update-{os.getpid()}.log"
            elevated_flag = "$true" if is_admin() else "$false"
            script = f"""$ErrorActionPreference = 'Stop'
$oldPid = {os.getpid()}
$staged = {ps_quote(staged_path)}
$target = {ps_quote(target_exe)}
$log = {ps_quote(log_path)}
$elevated = {elevated_flag}
try {{
    while (Get-Process -Id $oldPid -ErrorAction SilentlyContinue) {{ Start-Sleep -Milliseconds 350 }}
    Copy-Item -LiteralPath $staged -Destination $target -Force
    if (!(Test-Path -LiteralPath $target)) {{ throw 'Updated executable was not installed.' }}
    Start-Process -FilePath $target
    Start-Sleep -Milliseconds 900
    Remove-Item -LiteralPath $staged -Force -ErrorAction SilentlyContinue
}} catch {{
    $_ | Out-File -FilePath $log -Append -Encoding utf8
    if (Test-Path -LiteralPath $target) {{ Start-Process -FilePath $target }}
}}
"""
            script_path.write_text(script, encoding="utf-8")
            subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", str(script_path)],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), close_fds=True,
            )
            _set_update_progress(state="installing", percent=100, downloaded=downloaded, total=total,
                                 message=f"نسخه {version} آماده نصب است؛ برنامه اکنون بسته و دوباره اجرا می‌شود…",
                                 version=version)
            threading.Thread(target=self._close_for_update, daemon=True).start()
        except Exception as exc:
            logging.exception("Automatic update failed")
            for path in (partial_path, staged_path):
                if path and path.exists():
                    try:
                        path.unlink()
                    except OSError:
                        pass
            _set_update_progress(state="failed", percent=0,
                                 message=f"به‌روزرسانی انجام نشد ({type(exc).__name__})",
                                 version=UPDATE_PROGRESS.get("version", ""))

    def scan_game(self, key):
        servers = GAME_DNS.get(key, GAME_DNS["cs2"])["servers"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            rows = [{**s, **ping_ip(s["primary"], 4)} for s in ex.map(lambda x: x, servers)]
        rows.sort(key=lambda x: x["score"])
        return rows

    def scan_vip(self):
        servers = VIP_SERVERS
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            rows = [{**s, **ping_ip(s["primary"], 5)} for s in ex.map(lambda x: x, servers)]
        rows.sort(key=lambda x: x["score"])
        return rows

    def connect_dns(self, name, primary, secondary):
        if not is_admin():
            return {"ok": False, "msg": "برنامه را با دسترسی مدیر اجرا کنید"}
        r1 = run_hidden(["netsh", "interface", "ip", "set", "dns", f"name={self.adapter}", "static", primary])
        if r1.returncode != 0:
            return {"ok": False, "msg": "خطا در تنظیم DNS"}
        r2 = run_hidden(["netsh", "interface", "ip", "add", "dns", f"name={self.adapter}", secondary, "index=2"])
        if r2.returncode != 0:
            logging.error("Could not apply secondary DNS to adapter %s", self.adapter)
            return {"ok": False, "msg": "DNS اصلی تنظیم شد اما DNS دوم اعمال نشد"}
        run_hidden(["ipconfig", "/flushdns"])
        return {"ok": True, "msg": f"متصل شد به {name}"}

    def reset_dns(self):
        if not is_admin():
            return {"ok": False, "msg": "برنامه را با دسترسی مدیر اجرا کنید"}
        r1 = run_hidden(["netsh", "interface", "ip", "set", "dns", f"name={self.adapter}", "dhcp"])
        if r1.returncode != 0:
            return {"ok": False, "msg": "خطا در بازنشانی DNS"}
        run_hidden(["ipconfig", "/flushdns"])
        return {"ok": True, "msg": "تنظیمات DNS بازنشانی شد"}

    def signup(self, email, password):
        email = str(email or "").strip().lower()
        password = str(password or "")
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) or len(password) < 6:
            return {"ok": False, "msg": "ایمیل معتبر و رمز حداقل ۶ حرف وارد کنید"}
        code = f"{secrets.randbelow(900000) + 100000}"
        digest, salt = hash_password(password)
        now = time.time()
        expires = now + 600
        conn = sqlite3.connect(DB_PATH)
        existing = conn.execute("SELECT verified, otp_last_sent FROM users WHERE email=?", (email,)).fetchone()
        if existing and existing[0] == 1:
            conn.close()
            return {"ok": False, "msg": "این ایمیل قبلا ثبت و تایید شده است"}
        if existing:
            wait = 60 - int(now - (existing[1] or 0))
            if wait > 0:
                conn.close()
                return {"ok": False, "msg": f"برای ارسال مجدد کد، {wait} ثانیه صبر کنید"}
            conn.execute(
                "UPDATE users SET pass_hash=?, salt=?, otp_code=?, otp_expires=?, otp_attempts=0, otp_last_sent=? WHERE email=?",
                (digest, salt, code, expires, now, email),
            )
        else:
            conn.execute(
                "INSERT INTO users (email, pass_hash, salt, verified, otp_code, otp_expires, is_vip, otp_attempts, otp_last_sent) VALUES (?, ?, ?, 0, ?, ?, 0, 0, ?)",
                (email, digest, salt, code, expires, now),
            )
        conn.commit()
        conn.close()
        ok, msg = send_otp_email(email, code)
        if not ok:
            with sqlite3.connect(DB_PATH) as retry_conn:
                retry_conn.execute("UPDATE users SET otp_last_sent=0 WHERE email=? AND verified=0", (email,))
        return {"ok": ok, "msg": msg}

    def resend_otp(self, email):
        email = str(email or "").strip().lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            return {"ok": False, "msg": "ابتدا ایمیل معتبر را وارد کنید"}
        conn = sqlite3.connect(DB_PATH)
        row = conn.execute("SELECT verified, otp_last_sent FROM users WHERE email=?", (email,)).fetchone()
        if not row:
            conn.close()
            return {"ok": False, "msg": "این ایمیل هنوز ثبت‌نام نشده است"}
        if row[0]:
            conn.close()
            return {"ok": False, "msg": "این حساب قبلا تایید شده است"}
        wait = 60 - int(time.time() - (row[1] or 0))
        if wait > 0:
            conn.close()
            return {"ok": False, "msg": f"برای ارسال مجدد کد، {wait} ثانیه صبر کنید"}
        code = f"{secrets.randbelow(900000) + 100000}"
        expires = time.time() + 600
        conn.execute(
            "UPDATE users SET otp_code=?, otp_expires=?, otp_attempts=0, otp_last_sent=? WHERE email=?",
            (code, expires, time.time(), email),
        )
        conn.commit()
        conn.close()
        ok, msg = send_otp_email(email, code)
        if not ok:
            with sqlite3.connect(DB_PATH) as retry_conn:
                retry_conn.execute("UPDATE users SET otp_last_sent=0 WHERE email=? AND verified=0", (email,))
        return {"ok": ok, "msg": msg}

    def verify_otp(self, email, code):
        email = str(email or "").strip().lower()
        code = str(code or "").strip()
        conn = sqlite3.connect(DB_PATH)
        row = conn.execute("SELECT otp_code, otp_expires, is_vip, otp_attempts FROM users WHERE email=?", (email,)).fetchone()
        if not row:
            conn.close()
            return {"ok": False, "msg": "حسابی با این ایمیل یافت نشد"}
        if row[3] >= 5:
            conn.close()
            return {"ok": False, "msg": "تعداد تلاش‌ها بیش از حد مجاز است؛ کد جدید درخواست کنید"}
        if not row[0] or time.time() > (row[1] or 0):
            conn.execute("UPDATE users SET otp_code=NULL WHERE email=?", (email,))
            conn.commit()
            conn.close()
            return {"ok": False, "msg": "کد تایید منقضی شده است؛ کد جدید درخواست کنید"}
        if not secrets.compare_digest(str(row[0]), code):
            conn.execute("UPDATE users SET otp_attempts=otp_attempts+1 WHERE email=?", (email,))
            conn.commit()
            conn.close()
            return {"ok": False, "msg": "کد تایید اشتباه است"}
        conn.execute("UPDATE users SET verified=1, otp_code=NULL, otp_attempts=0 WHERE email=?", (email,))
        conn.commit()
        conn.close()
        return {"ok": True, "msg": "حساب تایید شد", "user": {"email": email, "verified": True, "vip": bool(row[2])}}

    def login(self, email, password):
        email = str(email or "").strip().lower()
        conn = sqlite3.connect(DB_PATH)
        row = conn.execute("SELECT pass_hash, salt, verified, is_vip FROM users WHERE email=?", (email,)).fetchone()
        conn.close()
        if not row:
            return {"ok": False, "msg": "حسابی با این ایمیل یافت نشد"}
        digest, _ = hash_password(str(password or ""), row[1])
        if not secrets.compare_digest(digest, row[0]):
            return {"ok": False, "msg": "رمز عبور اشتباه است"}
        if not row[2]:
            return {"ok": False, "msg": "ابتدا ایمیل خود را با کد تایید، تایید کنید"}
        return {"ok": True, "msg": "ورود انجام شد", "user": {"email": email, "verified": True, "vip": bool(row[3])}}

    def activate_vip(self, email, key):
        # Never ship a universal VIP key inside a public client application.
        expected = os.environ.get("NEXORA_VIP_LICENSE_KEY", "").strip()
        if not expected:
            return {"ok": False, "msg": "فعال‌سازی اشتراک در حال حاضر در دسترس نیست؛ لطفاً بعداً دوباره تلاش کنید"}
        if not secrets.compare_digest(str(key or ""), expected):
            return {"ok": False, "msg": "کلید لایسنس معتبر نیست"}
        conn = sqlite3.connect(DB_PATH)
        cur = conn.execute("UPDATE users SET is_vip=1 WHERE email=? AND verified=1", (str(email or "").strip().lower(),))
        conn.commit()
        conn.close()
        if cur.rowcount == 0:
            return {"ok": False, "msg": "حساب تاییدشده یافت نشد"}
        return {"ok": True, "msg": "لایسنس VIP فعال شد"}


_SINGLE_INSTANCE_HANDLE = None


def ensure_admin() -> bool:
    """Relaunch the app elevated once; the executable manifest also requests admin rights."""
    if sys.platform != "win32" or is_admin():
        return True
    try:
        if getattr(sys, "frozen", False):
            params = subprocess.list2cmdline(sys.argv[1:])
        else:
            params = subprocess.list2cmdline([os.path.abspath(__file__), *sys.argv[1:]])
        result = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, None, 1)
        if result <= 32:
            logging.error("Administrator elevation was not started (ShellExecute=%s)", result)
            ctypes.windll.user32.MessageBoxW(None, "برای اجرای Nexora Pro باید دسترسی مدیر را تأیید کنید.", "Nexora Pro", 0x10)
            return False
        return False  # The elevated child will continue; this process must exit.
    except Exception:
        logging.exception("Could not request administrator privileges")
        return False


def activate_existing_window(title: str) -> bool:
    """Restore and focus the already-running main window."""
    if sys.platform != "win32":
        return False
    user32 = ctypes.windll.user32
    user32.FindWindowW.restype = ctypes.c_void_p
    user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.IsIconic.argtypes = [ctypes.c_void_p]
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    SW_RESTORE = 9
    for _ in range(30):
        hwnd = user32.FindWindowW(None, title)
        if hwnd:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, SW_RESTORE)
            else:
                user32.ShowWindow(hwnd, SW_RESTORE)
            user32.SetForegroundWindow(hwnd)
            return True
        time.sleep(0.1)
    return False


def acquire_single_instance(title: str) -> bool:
    """Use a per-session named mutex so repeated clicks never spawn another UI."""
    global _SINGLE_INSTANCE_HANDLE
    if sys.platform != "win32":
        return True
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    ERROR_ALREADY_EXISTS = 183
    mutex = kernel32.CreateMutexW(None, False, "Local\\NexoraPro_SingleInstance_105")
    if not mutex:
        logging.error("CreateMutexW failed; allowing startup")
        return True
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(mutex)
        activate_existing_window(title)
        return False
    _SINGLE_INSTANCE_HANDLE = mutex  # Keep the handle alive for the process lifetime.
    return True


def main():
    title = "Nexora Pro"
    if not ensure_admin():
        return
    if not acquire_single_instance(title):
        return
    init_db()
    api = Api()
    window = webview.create_window(title, html=HTML_UI, js_api=api, width=1360, height=900, min_size=(1080, 740), resizable=True, frameless=True)
    api.window = window
    window.events.shown += lambda: apply_windows_icon(title)
    webview.start(debug=False)


if __name__ == "__main__":
    main()