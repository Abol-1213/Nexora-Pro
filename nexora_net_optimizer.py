import base64
import concurrent.futures
import ctypes
import hashlib
import ipaddress
import json
import os
import secrets
import socket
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
import urllib.parse
import urllib.request
from pathlib import Path
from email.message import EmailMessage
import webview
import pystray
from internet_optimizer import InternetOptimizer, DNS_PROFILES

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
APP_VERSION = "1.5.0"
GITHUB_REPO = "Abol-1213/Nexora-Pro"
DNS_REQUEST_DIR = Path(USER_DATA_DIR) / "dns_requests"
DNS_PIPE_PREFIX = r"\\.\pipe\NexoraProDns"
_DNS_WORKER_START_ERROR = ""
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
APP_START_TIME = time.perf_counter()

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
    p = find_asset_path(("nexora-logo.png", "nexora-logo.svg", "logo.png", "logo.jpg", "nexora.ico"))
    if p:
        try:
            return read_file_data_uri(p)
        except Exception:
            pass
    return make_solid_png_uri(250, 204, 21)


def get_game_art_uri(key: str) -> str:
    """Load artwork only from bundled local assets; never block startup on remote hosts."""
    mapping = {
        "cs2": ("cs2.jpg", "cs2.webp", "cs2.png", "cs2.svg"),
        "valorant": ("valorant.jpg", "valorant.webp", "valorant.png", "valorant.svg"),
        "cod": ("cod.jpg", "cod.webp", "cod.png", "cod.svg"),
    }
    path = find_asset_path(mapping.get(key, ()))
    if path:
        try:
            return read_file_data_uri(path)
        except Exception:
            logging.warning("Could not load bundled artwork for %s", key)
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

}

VIP_SERVERS = [
    {"name": "Cloudflare DNS", "primary": "1.1.1.1", "secondary": "1.0.0.1"},
    {"name": "Google Public DNS", "primary": "8.8.8.8", "secondary": "8.8.4.4"},
    {"name": "Quad9 DNS", "primary": "9.9.9.9", "secondary": "149.112.112.112"},
    {"name": "AdGuard DNS", "primary": "94.140.14.14", "secondary": "94.140.15.15"},
    {"name": "OpenDNS", "primary": "208.67.222.222", "secondary": "208.67.220.220"},
    {"name": "NextDNS", "primary": "45.90.28.0", "secondary": "45.90.30.0"},
]


def identify_dns_profile(dns_value: str) -> str:
    """Identify a configured DNS provider from the actual active resolver IPs."""
    addresses = set(re.findall(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])", str(dns_value or "")))
    if not addresses:
        return "DNS شناسایی نشد"
    candidates = []
    profiles = [server for game in GAME_DNS.values() for server in game["servers"]]
    profiles.extend(VIP_SERVERS)
    for server in profiles:
        primary = server.get("primary", "")
        secondary = server.get("secondary", "")
        if primary and secondary and {primary, secondary}.issubset(addresses):
            return server["name"]
        if primary in addresses:
            candidates.append(server["name"])
    return candidates[0] if candidates else "DNS مودم / سفارشی"


def dns_resolver_addresses(dns_value: str):
    """Return unique, usable IPv4/IPv6 DNS resolver addresses in Windows priority order."""
    addresses = []
    for token in re.split(r"[\s,;]+", str(dns_value or "").strip()):
        if not token:
            continue
        try:
            parsed = ipaddress.ip_address(token.strip("[]"))
        except ValueError:
            continue
        if parsed.is_unspecified or parsed.is_loopback or parsed.is_multicast or parsed.is_link_local:
            continue
        address = str(parsed)
        if address not in addresses:
            addresses.append(address)
    return addresses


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


def run_hidden(cmd, timeout=12):
    """Run a hidden Windows command with a bounded wait so the UI cannot hang indefinitely."""
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=timeout,
    )


def _dns_request_files(request_id: str):
    """Resolve a strictly validated request ID to files in the private local IPC directory."""
    if not re.fullmatch(r"[a-f0-9]{32}", str(request_id or "")):
        return None
    directory = Path(DNS_REQUEST_DIR)
    return (
        directory / f"{request_id}.request.json",
        directory / f"{request_id}.result.json",
    )


def _parent_process_is_alive(parent_pid: int) -> bool:
    """Check a Windows process handle without polling or blocking the UI process."""
    if sys.platform != "win32" or not isinstance(parent_pid, int) or parent_pid <= 0:
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x00100000, False, parent_pid)
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0x00000102
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        logging.exception("Could not check the parent UI process for the DNS worker")
        return False


def _dns_pipe_name(parent_pid: int) -> str:
    """Give each app session a distinct local named-pipe endpoint."""
    return f"{DNS_PIPE_PREFIX}-{int(parent_pid)}"


def _handle_dns_worker_payload(payload: bytes, client_pid: int, parent_pid: int) -> dict:
    """Accept DNS requests only from the exact unelevated UI process that launched this worker."""
    if int(client_pid) != int(parent_pid):
        logging.warning(
            "Rejected DNS IPC request from PID %s; expected UI PID %s",
            client_pid, parent_pid,
        )
        return {"ok": False, "msg": "درخواست مدیریتی از پردازش نامعتبر رد شد"}
    try:
        request = json.loads(payload.decode("utf-8"))
        if not isinstance(request, dict):
            raise ValueError("DNS request must be a JSON object")
        action = str(request.get("action", "")).strip().lower()
        if action not in ("connect", "reset", "flush", "optimize", "restore_optimizer_dns"):
            return {"ok": False, "msg": "درخواست تغییر DNS معتبر نیست"}
        return _execute_dns_action(request)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
        logging.warning("Rejected malformed DNS IPC request from the Nexora UI process")
        return {"ok": False, "msg": "ساختار درخواست DNS معتبر نیست"}
    except Exception:
        logging.exception("DNS IPC request handling failed")
        return {"ok": False, "msg": "اجرای عملیات DNS با دسترسی مدیر ناموفق بود"}


def _current_user_sid_string() -> str:
    """Get the current token's user SID so only that Windows account can open the pipe."""
    class SidAndAttributes(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", ctypes.c_ulong)]

    class TokenUser(ctypes.Structure):
        _fields_ = [("User", SidAndAttributes)]

    kernel32 = ctypes.windll.kernel32
    advapi32 = ctypes.windll.advapi32
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    token = ctypes.c_void_p()
    open_token = advapi32.OpenProcessToken
    open_token.restype = ctypes.c_bool
    open_token.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_void_p)]
    TOKEN_QUERY = 0x0008
    if not open_token(kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        raise ctypes.WinError(kernel32.GetLastError())

    try:
        get_info = advapi32.GetTokenInformation
        get_info.restype = ctypes.c_bool
        get_info.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
            ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
        ]
        required = ctypes.c_ulong()
        get_info(token, 1, None, 0, ctypes.byref(required))  # TokenUser; size query
        if not required.value:
            raise ctypes.WinError(kernel32.GetLastError())
        storage = ctypes.create_string_buffer(required.value)
        if not get_info(token, 1, storage, required.value, ctypes.byref(required)):
            raise ctypes.WinError(kernel32.GetLastError())

        token_user = ctypes.cast(storage, ctypes.POINTER(TokenUser)).contents
        sid_text = ctypes.c_wchar_p()
        convert_sid = advapi32.ConvertSidToStringSidW
        convert_sid.restype = ctypes.c_bool
        convert_sid.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
        if not convert_sid(token_user.User.Sid, ctypes.byref(sid_text)):
            raise ctypes.WinError(kernel32.GetLastError())
        try:
            return str(sid_text.value)
        finally:
            kernel32.LocalFree(ctypes.cast(sid_text, ctypes.c_void_p))
    finally:
        kernel32.CloseHandle(token)


def _create_dns_named_pipe(parent_pid: int, allowed_user_sid: str):
    """Create a message pipe ACL'd to the original UI account and authenticate its PID."""
    class SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("nLength", ctypes.c_ulong),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", ctypes.c_int),
        ]

    advapi32 = ctypes.windll.advapi32
    kernel32 = ctypes.windll.kernel32
    descriptor = ctypes.c_void_p()
    convert = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.restype = ctypes.c_bool
    convert.argtypes = [
        ctypes.c_wchar_p, ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_ulong),
    ]
    # Grant access to SYSTEM, local Administrators, and the unelevated app's account.
    # The SID is supplied by the UI before UAC, so credential elevation also works for standard users.
    if not re.fullmatch(r"S-1-(?:[0-9]+-){1,14}[0-9]+", str(allowed_user_sid or "")):
        raise ValueError("Invalid UI user SID for DNS pipe ACL")
    security_sddl = f"D:(A;;GA;;;SY)(A;;GA;;;BA)(A;;GRGW;;;{allowed_user_sid})"
    if not convert(security_sddl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(kernel32.GetLastError())

    attributes = SecurityAttributes(
        ctypes.sizeof(SecurityAttributes), descriptor, False
    )
    create_pipe = kernel32.CreateNamedPipeW
    create_pipe.restype = ctypes.c_void_p
    create_pipe.argtypes = [
        ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong,
        ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong,
        ctypes.POINTER(SecurityAttributes),
    ]
    PIPE_ACCESS_DUPLEX = 0x00000003
    PIPE_TYPE_MESSAGE = 0x00000004
    PIPE_READMODE_MESSAGE = 0x00000002
    PIPE_NOWAIT = 0x00000001
    PIPE_UNLIMITED_INSTANCES = 255
    PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
    pipe = create_pipe(
        _dns_pipe_name(parent_pid),
        PIPE_ACCESS_DUPLEX,
        PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_NOWAIT | PIPE_REJECT_REMOTE_CLIENTS,
        1,
        16384, 16384, 100,
        ctypes.byref(attributes),
    )
    if pipe in (None, ctypes.c_void_p(-1).value):
        error = kernel32.GetLastError()
        local_free = kernel32.LocalFree
        local_free.argtypes = [ctypes.c_void_p]
        local_free(descriptor)
        raise ctypes.WinError(error)
    return pipe, descriptor


def _serve_dns_named_pipe_once(pipe_handle, parent_pid: int) -> bool:
    """Accept at most one authenticated request without blocking parent-lifetime checks."""
    kernel32 = ctypes.windll.kernel32
    kernel32.ConnectNamedPipe.restype = ctypes.c_bool
    kernel32.ConnectNamedPipe.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    connected = bool(kernel32.ConnectNamedPipe(pipe_handle, None))
    error = 0 if connected else kernel32.GetLastError()
    ERROR_PIPE_CONNECTED = 535
    ERROR_PIPE_LISTENING = 536
    ERROR_NO_DATA = 232
    if not connected and error not in (ERROR_PIPE_CONNECTED,):
        if error in (ERROR_PIPE_LISTENING, ERROR_NO_DATA):
            return False
        logging.warning("ConnectNamedPipe failed with Windows error %s", error)
        return False

    try:
        client_pid = ctypes.c_ulong()
        get_client_pid = kernel32.GetNamedPipeClientProcessId
        get_client_pid.restype = ctypes.c_bool
        get_client_pid.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        if not get_client_pid(pipe_handle, ctypes.byref(client_pid)):
            logging.warning("Could not identify the client PID of the DNS pipe")
            return True

        if client_pid.value != int(parent_pid):
            logging.warning(
                "Rejected named-pipe client PID %s; expected PID %s",
                client_pid.value, parent_pid,
            )
            return True

        # Switch this instance to blocking, message-oriented I/O only after
        # verifying the actual client PID. The caller has a bounded timeout.
        mode = ctypes.c_ulong(0x00000002)  # PIPE_READMODE_MESSAGE | PIPE_WAIT
        set_mode = kernel32.SetNamedPipeHandleState
        set_mode.restype = ctypes.c_bool
        set_mode.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
        ]
        if not set_mode(pipe_handle, ctypes.byref(mode), None, None):
            logging.warning("Could not switch DNS pipe to blocking message mode")
            return True

        incoming = ctypes.create_string_buffer(16384)
        bytes_read = ctypes.c_ulong()
        read_file = kernel32.ReadFile
        read_file.restype = ctypes.c_bool
        read_file.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
        ]
        if not read_file(
            pipe_handle, incoming, len(incoming) - 1,
            ctypes.byref(bytes_read), None,
        ):
            logging.warning("DNS pipe request read failed with Windows error %s", kernel32.GetLastError())
            response = {"ok": False, "msg": "دریافت درخواست DNS ناموفق بود"}
        else:
            response = _handle_dns_worker_payload(
                incoming.raw[:bytes_read.value], client_pid.value, parent_pid
            )

        outgoing_bytes = json.dumps(response, ensure_ascii=False).encode("utf-8")
        outgoing = ctypes.create_string_buffer(outgoing_bytes)
        bytes_written = ctypes.c_ulong()
        write_file = kernel32.WriteFile
        write_file.restype = ctypes.c_bool
        write_file.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
        ]
        if not write_file(
            pipe_handle, outgoing, len(outgoing_bytes),
            ctypes.byref(bytes_written), None,
        ):
            logging.warning("DNS pipe response write failed with Windows error %s", kernel32.GetLastError())
        return True
    finally:
        try:
            kernel32.DisconnectNamedPipe(pipe_handle)
            mode = ctypes.c_ulong(0x00000007)  # PIPE_READMODE_MESSAGE | PIPE_NOWAIT
            kernel32.SetNamedPipeHandleState(pipe_handle, ctypes.byref(mode), None, None)
        except Exception:
            logging.exception("Could not reset the DNS named pipe after a request")


def run_privileged_dns_worker(parent_pid: int, allowed_user_sid: str) -> int:
    """Serve DNS actions through a PID-authenticated local pipe; never host WebView2 here."""
    if sys.platform != "win32" or not is_admin():
        return 2
    try:
        parent_pid = int(parent_pid)
    except (TypeError, ValueError):
        return 2
    if parent_pid <= 0 or parent_pid == os.getpid():
        return 2

    pipe_handle = None
    descriptor = None
    try:
        pipe_handle, descriptor = _create_dns_named_pipe(parent_pid, allowed_user_sid)
        logging.info("PID-authenticated elevated DNS pipe started for UI process %s", parent_pid)

        while _parent_process_is_alive(parent_pid):
            if not _serve_dns_named_pipe_once(pipe_handle, parent_pid):
                time.sleep(0.10)
        logging.info("Elevated DNS worker stopped because UI process %s exited", parent_pid)
        return 0
    except Exception:
        logging.exception("Elevated DNS named-pipe worker could not start or continue")
        return 1
    finally:
        if pipe_handle not in (None, ctypes.c_void_p(-1).value):
            try:
                ctypes.windll.kernel32.CloseHandle(pipe_handle)
            except Exception:
                logging.exception("Could not close the elevated DNS pipe")
        if descriptor:
            try:
                ctypes.windll.kernel32.LocalFree(descriptor)
            except Exception:
                logging.exception("Could not release the DNS pipe security descriptor")


def _dns_pipe_exchange(request: dict, timeout_ms: int = 45000) -> dict:
    """Send one bounded JSON request and retry while the startup worker creates its pipe."""
    parent_pid = os.getpid()
    pipe_name = _dns_pipe_name(parent_pid)
    payload = json.dumps(request, ensure_ascii=False).encode("utf-8")
    if len(payload) > 16000:
        return {"ok": False, "msg": "درخواست DNS بیش از اندازه بزرگ است"}

    kernel32 = ctypes.windll.kernel32
    call_pipe = kernel32.CallNamedPipeW
    call_pipe.restype = ctypes.c_bool
    call_pipe.argtypes = [
        ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_ulong,
        ctypes.c_void_p, ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong), ctypes.c_ulong,
    ]
    incoming = ctypes.create_string_buffer(payload)
    deadline = time.monotonic() + max(1, int(timeout_ms)) / 1000.0
    last_error = 0

    while time.monotonic() < deadline:
        outgoing = ctypes.create_string_buffer(16384)
        bytes_read = ctypes.c_ulong()
        wait_ms = min(1000, max(1, int((deadline - time.monotonic()) * 1000)))
        if call_pipe(
            pipe_name, incoming, len(payload),
            outgoing, len(outgoing) - 1, ctypes.byref(bytes_read),
            wait_ms,
        ):
            try:
                response = json.loads(outgoing.raw[:bytes_read.value].decode("utf-8"))
                return response if isinstance(response, dict) else {
                    "ok": False, "msg": "پاسخ ابزار مدیریتی DNS معتبر نیست"
                }
            except (UnicodeDecodeError, json.JSONDecodeError):
                logging.exception("Could not decode the elevated DNS worker response")
                return {"ok": False, "msg": "پاسخ ابزار مدیریتی DNS قابل خواندن نیست"}

        last_error = kernel32.GetLastError()
        # The worker may still be starting or another short request may own
        # its single pipe instance. Retry only these transient conditions.
        if last_error not in (2, 121, 231, 232):
            break
        time.sleep(0.10)

    logging.warning("CallNamedPipeW failed with Windows error %s", last_error)
    if last_error in (2, 121, 231, 232):
        return {"ok": False, "msg": "ابزار مدیریتی DNS تا پایان مهلت آماده نشد"}
    return {"ok": False, "msg": "ارتباط امن با ابزار مدیریتی DNS برقرار نشد"}


def start_privileged_dns_worker() -> bool:
    """Request UAC once at app startup for a small DNS worker, keeping the WebView host unelevated."""
    global _DNS_WORKER_START_ERROR
    _DNS_WORKER_START_ERROR = ""
    if sys.platform != "win32" or is_admin():
        return True

    parent_pid = os.getpid()
    try:
        user_sid = _current_user_sid_string()
        arguments = ["--dns-worker", str(parent_pid), user_sid]
        if not getattr(sys, "frozen", False):
            arguments.insert(0, os.path.abspath(__file__))
        parameters = subprocess.list2cmdline(arguments)

        shell32 = ctypes.windll.shell32
        shell32.ShellExecuteW.restype = ctypes.c_void_p
        shell32.ShellExecuteW.argtypes = [
            ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
            ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int,
        ]
        launched = shell32.ShellExecuteW(None, "runas", sys.executable, parameters, BASE_DIR, 0)
        if launched and int(launched) > 32:
            logging.info("Requested one startup UAC approval for the separate DNS worker")
            return True

        _DNS_WORKER_START_ERROR = "دسترسی مدیر هنگام شروع برنامه تأیید نشد"
        logging.warning("Startup authorization for the elevated DNS worker was cancelled or rejected")
        return False
    except Exception:
        _DNS_WORKER_START_ERROR = "راه‌اندازی ابزار مدیریتی DNS ناموفق بود"
        logging.exception("Could not start the elevated DNS worker")
        return False


def _execute_dns_action(request: dict) -> dict:
    """Apply one validated DNS operation. This function never executes arbitrary commands."""
    try:
        action = str(request.get("action", "")).strip().lower()
        adapter = str(request.get("adapter", "")).strip()
        if action not in ("connect", "reset", "flush", "optimize", "restore_optimizer_dns"):
            return {"ok": False, "msg": "درخواست تغییر DNS معتبر نیست"}

        if action == "flush":
            flush = run_hidden(["ipconfig", "/flushdns"], timeout=5)
            if flush.returncode == 0:
                return {"ok": True, "msg": "کش DNS ویندوز با موفقیت پاک‌سازی شد"}
            detail = (flush.stderr or flush.stdout or "").strip()
            logging.warning("DNS cache flush returned %s: %s", flush.returncode, detail)
            return {"ok": False, "msg": "پاک‌سازی کش DNS ناموفق بود؛ سرویس DNS Client ویندوز را بررسی کنید"}

        if action == "restore_optimizer_dns":
            if not adapter or len(adapter) > 128 or any(ord(char) < 32 or ord(char) == 127 for char in adapter):
                return {"ok": False, "msg": "نام کارت شبکه معتبر نیست"}
            backup_path = Path(USER_DATA_DIR) / "internet_optimizer_dns_backup.json"
            if not backup_path.is_file():
                return {"ok": False, "msg": "نسخه پشتیبان DNS برای این کارت شبکه پیدا نشد"}
            try:
                backup = json.loads(backup_path.read_text(encoding="utf-8"))
                saved = (backup.get("adapters") or {}).get(adapter)
            except (OSError, ValueError, json.JSONDecodeError):
                logging.exception("Could not read the automatic DNS backup")
                return {"ok": False, "msg": "خواندن نسخه پشتیبان DNS ناموفق بود"}
            if not isinstance(saved, dict):
                return {"ok": False, "msg": "نسخه پشتیبان DNS برای این کارت شبکه وجود ندارد"}

            check_script = f"""
$ErrorActionPreference = 'Stop'
$name = '{adapter.replace("'", "''")}'
$category = Get-NetConnectionProfile -InterfaceAlias $name -ErrorAction SilentlyContinue | Select-Object -First 1
if ($category -and [string]$category.NetworkCategory -eq 'DomainAuthenticated') {{
  [pscustomobject]@{{ domain = $true }} | ConvertTo-Json -Compress
}} else {{
  [pscustomobject]@{{ domain = $false }} | ConvertTo-Json -Compress
}}
"""
            try:
                check = run_hidden(["powershell", "-NoProfile", "-NonInteractive", "-Command", check_script], timeout=8)
                if check.returncode != 0 or not check.stdout.strip():
                    raise RuntimeError("وضعیت شبکه قابل تأیید نیست")
                state = json.loads(check.stdout.strip())
                if not isinstance(state, dict) or "domain" not in state:
                    raise ValueError("خروجی وضعیت شبکه معتبر نیست")
                if state.get("domain"):
                    return {"ok": False, "msg": "این اتصال اکنون به دامنه سازمانی متصل است؛ برای حفظ دسترسی سازمانی DNS بازگردانی نشد"}
            except Exception as exc:
                logging.exception("Could not validate the current network category before DNS restore")
                return {"ok": False, "msg": "وضعیت شبکه تأیید نشد؛ برای جلوگیری از قطع دسترسی DNS تغییر نکرد"}

            servers = []
            for value in (saved.get("servers") or []):
                try:
                    parsed = ipaddress.ip_address(str(value).strip())
                    if parsed.version == 4:
                        servers.append(str(parsed))
                except ValueError:
                    continue
            if str(saved.get("dhcp") or "").lower() == "enabled" or not servers:
                restored = run_hidden(
                    ["netsh", "interface", "ip", "set", "dns", f"name={adapter}", "dhcp"],
                    timeout=10,
                )
            else:
                restored = run_hidden(
                    ["netsh", "interface", "ip", "set", "dns", f"name={adapter}", "static", servers[0]],
                    timeout=10,
                )
                if restored.returncode == 0:
                    for index, address in enumerate(servers[1:], start=2):
                        added = run_hidden(
                            ["netsh", "interface", "ip", "add", "dns", f"name={adapter}", address, f"index={index}"],
                            timeout=8,
                        )
                        if added.returncode != 0:
                            return {"ok": False, "msg": "بازگردانی DNS کامل نشد؛ نسخه پشتیبان نگه داشته شد"}
            if restored.returncode != 0:
                return {"ok": False, "msg": "بازگردانی DNS قبلی ناموفق بود؛ نسخه پشتیبان نگه داشته شد"}
            run_hidden(["ipconfig", "/flushdns"], timeout=5)
            adapters = backup.get("adapters") or {}
            adapters.pop(adapter, None)
            backup["adapters"] = adapters
            try:
                temporary_backup = backup_path.with_suffix(".tmp")
                temporary_backup.write_text(json.dumps(backup, ensure_ascii=False), encoding="utf-8")
                os.replace(temporary_backup, backup_path)
            except OSError:
                logging.exception("Could not remove the restored DNS backup entry")
            return {"ok": True, "msg": "DNS قبلی با موفقیت بازگردانی شد"}

        if action == "optimize":
            if not adapter or len(adapter) > 128 or any(ord(char) < 32 or ord(char) == 127 for char in adapter):
                return {"ok": False, "msg": "نام کارت شبکه معتبر نیست"}

            actions = []
            profile_id = str(request.get("dns_profile_id") or "").strip().lower()
            profile = DNS_PROFILES.get(profile_id)
            if bool(request.get("repair_dns")) and profile:
                try:
                    safe_name = adapter.replace("'", "''")
                    inspect_script = f"""
$ErrorActionPreference = 'Stop'
$name = '{safe_name}'
$iface = Get-NetIPInterface -InterfaceAlias $name -AddressFamily IPv4 -ErrorAction Stop | Select-Object -First 1
$dns = Get-DnsClientServerAddress -InterfaceAlias $name -AddressFamily IPv4 -ErrorAction Stop | Select-Object -First 1
$category = Get-NetConnectionProfile -InterfaceAlias $name -ErrorAction SilentlyContinue | Select-Object -First 1
[pscustomobject]@{{
  dhcp = [string]$iface.Dhcp
  servers = @($dns.ServerAddresses)
  network_category = if ($category) {{ [string]$category.NetworkCategory }} else {{ 'Unknown' }}
}} | ConvertTo-Json -Compress
"""
                    inspected = run_hidden(["powershell", "-NoProfile", "-NonInteractive", "-Command", inspect_script], timeout=10)
                    if inspected.returncode != 0 or not inspected.stdout.strip():
                        raise RuntimeError("خواندن تنظیمات فعلی DNS ناموفق بود")
                    dns_state = json.loads(inspected.stdout.strip())
                    if str(dns_state.get("network_category", "")).lower() == "domainauthenticated":
                        actions.append({
                            "id": "dns",
                            "title": "DNS فعلی شبکه",
                            "status": "skipped",
                            "detail": "به دلیل احراز هویت دامنهٔ سازمانی، DNS سفارشی شبکه بدون تغییر باقی ماند",
                        })
                    else:
                        backup_path = Path(USER_DATA_DIR) / "internet_optimizer_dns_backup.json"
                        backup_path.parent.mkdir(parents=True, exist_ok=True)
                        try:
                            backup = json.loads(backup_path.read_text(encoding="utf-8")) if backup_path.exists() else {"adapters": {}}
                        except (OSError, ValueError, json.JSONDecodeError):
                            backup = {"adapters": {}}
                        adapter_backups = backup.setdefault("adapters", {})
                        if adapter not in adapter_backups:
                            raw_servers = dns_state.get("servers") or []
                            if isinstance(raw_servers, str):
                                raw_servers = [raw_servers]
                            saved_servers = []
                            for value in raw_servers:
                                try:
                                    parsed = ipaddress.ip_address(str(value).strip())
                                    if parsed.version == 4:
                                        saved_servers.append(str(parsed))
                                except ValueError:
                                    continue
                            adapter_backups[adapter] = {
                                "dhcp": str(dns_state.get("dhcp") or "Enabled"),
                                "servers": saved_servers,
                                "saved_at": int(time.time()),
                            }
                            temporary_backup = backup_path.with_suffix(".tmp")
                            temporary_backup.write_text(json.dumps(backup, ensure_ascii=False), encoding="utf-8")
                            os.replace(temporary_backup, backup_path)

                        first = run_hidden(
                            ["netsh", "interface", "ip", "set", "dns", f"name={adapter}", "static", profile["primary"]],
                            timeout=12,
                        )
                        second = run_hidden(
                            ["netsh", "interface", "ip", "add", "dns", f"name={adapter}", profile["secondary"], "index=2"],
                            timeout=12,
                        ) if first.returncode == 0 else None
                        if first.returncode == 0 and second and second.returncode == 0:
                            run_hidden(["ipconfig", "/flushdns"], timeout=5)
                            actions.append({
                                "id": "dns",
                                "title": "اصلاح DNS ویندوز",
                                "status": "applied",
                                "detail": f"DNS {profile['name']} پس از تأیید پاسخ هر دو سرور جایگزین شد؛ تنظیم قبلی برای بازگردانی نگه‌داری شد",
                            })
                        else:
                            original = adapter_backups.get(adapter, {})
                            old_servers = original.get("servers") or []
                            if str(original.get("dhcp", "")).lower() == "enabled" or not old_servers:
                                run_hidden(["netsh", "interface", "ip", "set", "dns", f"name={adapter}", "dhcp"], timeout=8)
                            else:
                                run_hidden(["netsh", "interface", "ip", "set", "dns", f"name={adapter}", "static", str(old_servers[0])], timeout=8)
                                for index, address in enumerate(old_servers[1:], start=2):
                                    run_hidden(["netsh", "interface", "ip", "add", "dns", f"name={adapter}", str(address), f"index={index}"], timeout=8)
                            actions.append({
                                "id": "dns",
                                "title": "اصلاح DNS ویندوز",
                                "status": "failed",
                                "detail": "تغییر کامل DNS انجام نشد و تنظیم قبلی بازیابی شد",
                            })
                except Exception as exc:
                    logging.exception("Automatic DNS repair failed")
                    actions.append({
                        "id": "dns",
                        "title": "اصلاح DNS ویندوز",
                        "status": "failed",
                        "detail": f"تغییر DNS انجام نشد ({type(exc).__name__})",
                    })

            is_wifi = "$true" if bool(request.get("is_wifi")) else "$false"
            fix_adapter_power = "$true" if bool(request.get("fix_adapter_power")) else "$false"
            flush_dns = "$true" if bool(request.get("flush_dns")) else "$false"
            game_priority = "$true" if request.get("game_priority", True) is not False else "$false"
            safe_name = adapter.replace("'", "''")
            script = f"""
$ErrorActionPreference = 'Stop'
$name = '{safe_name}'
$isWifi = {is_wifi}
$fixAdapterPower = {fix_adapter_power}
$flushDns = {flush_dns}
$gamePriority = {game_priority}
$actions = @()
function Add-OptimizerAction($id, $title, $status, $detail) {{
  $script:actions += [pscustomobject]@{{ id=$id; title=$title; status=$status; detail=$detail }}
}}

if ($isWifi) {{
  try {{
    $activeText = (& powercfg.exe /GETACTIVESCHEME 2>$null | Out-String)
    $scheme = [regex]::Match($activeText, '[0-9a-fA-F]{{8}}-[0-9a-fA-F]{{4}}-[0-9a-fA-F]{{4}}-[0-9a-fA-F]{{4}}-[0-9a-fA-F]{{12}}')
    if ($scheme.Success) {{
      $sub = '19cbb8fa-5279-450e-9fac-8a3d5fedd0c1'
      $setting = '12bbebe6-58d6-4636-95bb-3217ef867c1a'
      $query = (& powercfg.exe /GETACVALUEINDEX $scheme.Value $sub $setting 2>$null | Out-String)
      $hexValues = [regex]::Matches($query, '0x([0-9a-fA-F]{{1,8}})')
      if ($hexValues.Count -gt 0) {{
        $current = [Convert]::ToInt32($hexValues[$hexValues.Count - 1].Groups[1].Value, 16)
        if ($current -gt 0) {{
          & powercfg.exe /SETACVALUEINDEX $scheme.Value $sub $setting 0 2>$null | Out-Null
          if ($LASTEXITCODE -eq 0) {{
            & powercfg.exe /SETACTIVE $scheme.Value 2>$null | Out-Null
            $verifyText = (& powercfg.exe /GETACVALUEINDEX $scheme.Value $sub $setting 2>$null | Out-String)
            $verifyValues = [regex]::Matches($verifyText, '0x([0-9a-fA-F]{{1,8}})')
            if ($verifyValues.Count -gt 0 -and [Convert]::ToInt32($verifyValues[$verifyValues.Count - 1].Groups[1].Value, 16) -eq 0) {{
              Add-OptimizerAction 'wifi_power' 'حالت عملکرد Wi-Fi' 'applied' 'حالت ذخیره انرژی بی‌سیم در برق شهری روی حداکثر عملکرد تنظیم شد'
            }} else {{
              Add-OptimizerAction 'wifi_power' 'حالت عملکرد Wi-Fi' 'failed' 'تنظیم عملکرد Wi-Fi پس از اعمال تأیید نشد'
            }}
          }} else {{
            Add-OptimizerAction 'wifi_power' 'حالت عملکرد Wi-Fi' 'failed' 'ویندوز تنظیم عملکرد Wi-Fi را نپذیرفت'
          }}
        }} else {{
          Add-OptimizerAction 'wifi_power' 'حالت عملکرد Wi-Fi' 'already' 'حالت حداکثر عملکرد از قبل فعال بود'
        }}
      }} else {{
        Add-OptimizerAction 'wifi_power' 'حالت عملکرد Wi-Fi' 'skipped' 'تنظیم عملکرد Wi-Fi در طرح برق فعلی قابل خواندن نبود'
      }}
    }} else {{
      Add-OptimizerAction 'wifi_power' 'حالت عملکرد Wi-Fi' 'skipped' 'طرح برق فعال ویندوز شناسایی نشد'
    }}
  }} catch {{
    Add-OptimizerAction 'wifi_power' 'حالت عملکرد Wi-Fi' 'failed' 'تنظیم عملکرد Wi-Fi با خطا روبه‌رو شد'
  }}
}}

if ($fixAdapterPower) {{
  try {{
    $power = Get-NetAdapterPowerManagement -Name $name -ErrorAction Stop
    if ($power.SelectiveSuspend -eq 'Enabled') {{
      Disable-NetAdapterPowerManagement -Name $name -SelectiveSuspend -NoRestart -ErrorAction Stop | Out-Null
      $verify = Get-NetAdapterPowerManagement -Name $name -ErrorAction Stop
      if ($verify.SelectiveSuspend -eq 'Disabled') {{
        Add-OptimizerAction 'adapter_power' 'تعلیق انتخابی کارت شبکه' 'applied' 'تعلیق انتخابی صرفه‌جویی انرژی برای کارت شبکه غیرفعال و دوباره بررسی شد'
      }} else {{
        Add-OptimizerAction 'adapter_power' 'تعلیق انتخابی کارت شبکه' 'failed' 'تغییر تعلیق انتخابی پس از اجرا تأیید نشد'
      }}
    }} elseif ($power.SelectiveSuspend -eq 'Disabled') {{
      Add-OptimizerAction 'adapter_power' 'تعلیق انتخابی کارت شبکه' 'already' 'تعلیق انتخابی کارت شبکه از قبل غیرفعال بود'
    }} else {{
      Add-OptimizerAction 'adapter_power' 'تعلیق انتخابی کارت شبکه' 'skipped' 'این کارت شبکه از تعلیق انتخابی پشتیبانی نمی‌کند'
    }}
  }} catch {{
    Add-OptimizerAction 'adapter_power' 'تعلیق انتخابی کارت شبکه' 'skipped' 'تنظیم تعلیق انتخابی برای این درایور در دسترس نبود'
  }}
}}

if ($gamePriority) {{
  try {{
    $policyName = 'NexoraPro-CS2-GamePriority'
    $existing = @(Get-NetQosPolicy -PolicyStore PersistentStore -ErrorAction SilentlyContinue | Where-Object {{ $_.Name -eq $policyName }})
    if ($existing.Count -gt 0) {{
      $policy = $existing[0]
      if ($policy.AppPathNameMatchCondition -ieq 'cs2.exe' -and [int]$policy.DSCPAction -eq 46) {{
        Add-OptimizerAction 'cs2_qos' 'اولویت ترافیک Counter-Strike 2' 'already' 'قانون اولویت ترافیک CS2 از قبل فعال بود'
      }} else {{
        Add-OptimizerAction 'cs2_qos' 'اولویت ترافیک Counter-Strike 2' 'skipped' 'قانونی با همین نام و تنظیم متفاوت وجود دارد؛ برای جلوگیری از بازنویسی حفظ شد'
      }}
    }} else {{
      New-NetQosPolicy -Name $policyName -AppPathNameMatchCondition 'cs2.exe' -DSCPAction 46 -PriorityValue8021Action 6 -NetworkProfile All -PolicyStore PersistentStore -ErrorAction Stop | Out-Null
      $verify = @(Get-NetQosPolicy -PolicyStore PersistentStore -ErrorAction Stop | Where-Object {{ $_.Name -eq $policyName }})
      if ($verify.Count -gt 0 -and $verify[0].AppPathNameMatchCondition -ieq 'cs2.exe' -and [int]$verify[0].DSCPAction -eq 46) {{
        Add-OptimizerAction 'cs2_qos' 'اولویت ترافیک Counter-Strike 2' 'applied' 'قانون QoS برای علامت‌گذاری بسته‌های CS2 با اولویت بالا ایجاد شد'
      }} else {{
        Add-OptimizerAction 'cs2_qos' 'اولویت ترافیک Counter-Strike 2' 'failed' 'قانون اولویت ترافیک پس از ایجاد تأیید نشد'
      }}
    }}
  }} catch {{
    Add-OptimizerAction 'cs2_qos' 'اولویت ترافیک Counter-Strike 2' 'skipped' 'قابلیت QoS در این نسخه یا پیکربندی ویندوز در دسترس نبود'
  }}
}}

if ($flushDns) {{
  try {{
    & ipconfig.exe /flushdns 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) {{
      Add-OptimizerAction 'dns_cache' 'پاک‌سازی کش DNS' 'applied' 'کش DNS ویندوز پس از شناسایی اختلال پاک‌سازی شد'
    }} else {{
      Add-OptimizerAction 'dns_cache' 'پاک‌سازی کش DNS' 'failed' 'پاک‌سازی کش DNS انجام نشد'
    }}
  }} catch {{
    Add-OptimizerAction 'dns_cache' 'پاک‌سازی کش DNS' 'failed' 'پاک‌سازی کش DNS با خطا روبه‌رو شد'
  }}
}}

[pscustomobject]@{{ ok=$true; actions=@($actions) }} | ConvertTo-Json -Compress -Depth 4
"""
            try:
                result = run_hidden(
                    ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
                    timeout=35,
                )
                if result.returncode == 0 and result.stdout.strip():
                    payload = json.loads(result.stdout.strip())
                    if isinstance(payload, dict) and payload.get("ok"):
                        actions.extend(payload.get("actions") or [])
                    else:
                        actions.append({
                            "id": "windows_optimize", "title": "تنظیمات ویندوز",
                            "status": "failed", "detail": "خروجی معتبر از موتور تنظیمات ویندوز دریافت نشد",
                        })
                else:
                    actions.append({
                        "id": "windows_optimize", "title": "تنظیمات ویندوز",
                        "status": "failed", "detail": "اجرای تنظیمات بهینه‌سازی ویندوز ناموفق بود",
                    })
            except Exception as exc:
                logging.exception("Windows network optimization actions failed")
                actions.append({
                    "id": "windows_optimize", "title": "تنظیمات ویندوز",
                    "status": "failed", "detail": f"اجرای تنظیمات ویندوز ناموفق بود ({type(exc).__name__})",
                })
            return {
                "ok": True,
                "actions": actions,
                "msg": "عملیات بهینه‌سازی خودکار اجرا شد",
            }

        if action in ("connect", "reset"):
            if not adapter or len(adapter) > 128 or any(ord(char) < 32 for char in adapter):
                return {"ok": False, "msg": "نام کارت شبکه معتبر نیست"}

        if action == "connect":
            try:
                primary = ipaddress.ip_address(str(request.get("primary", "")).strip())
                secondary = ipaddress.ip_address(str(request.get("secondary", "")).strip())
            except ValueError:
                return {"ok": False, "msg": "نشانی DNS معتبر نیست"}
            if primary.version != 4 or secondary.version != 4:
                return {"ok": False, "msg": "در حال حاضر فقط نشانی DNS از نوع IPv4 پشتیبانی می‌شود"}

            name = str(request.get("name", "سرور DNS")).strip()[:128] or "سرور DNS"
            first = run_hidden(
                ["netsh", "interface", "ip", "set", "dns", f"name={adapter}", "static", str(primary)],
                timeout=12,
            )
            if first.returncode != 0:
                return {"ok": False, "msg": "تنظیم DNS اصلی انجام نشد؛ کارت شبکه را بررسی کنید"}
            second = run_hidden(
                ["netsh", "interface", "ip", "add", "dns", f"name={adapter}", str(secondary), "index=2"],
                timeout=12,
            )
            if second.returncode != 0:
                logging.error("Could not apply secondary DNS to adapter %s", adapter)
                return {"ok": False, "msg": "DNS اصلی تنظیم شد اما DNS دوم اعمال نشد"}
            message = f"متصل شد به {name}"
        elif action == "reset":
            first = run_hidden(
                ["netsh", "interface", "ip", "set", "dns", f"name={adapter}", "dhcp"],
                timeout=7,
            )
            if first.returncode != 0:
                return {"ok": False, "msg": "بازنشانی DNS انجام نشد؛ کارت شبکه را بررسی کنید"}
            message = "تنظیمات DNS بازنشانی شد"
        else:
            return {"ok": False, "msg": "درخواست تغییر DNS معتبر نیست"}

        try:
            flush = run_hidden(["ipconfig", "/flushdns"], timeout=5)
            if flush.returncode != 0:
                logging.warning("DNS was changed but the local DNS cache could not be flushed")
        except Exception:
            logging.exception("Could not flush the local DNS cache after changing DNS")
        return {"ok": True, "msg": message}
    except (OSError, subprocess.SubprocessError, ValueError):
        logging.exception("DNS operation failed")
        return {"ok": False, "msg": "اجرای عملیات DNS با خطا روبه‌رو شد"}


def apply_privileged_dns_request(request_id: str) -> int:
    """Backward-compatible one-shot helper for requests created by older app versions."""
    paths = _dns_request_files(request_id)
    if not paths:
        return 2
    request_path, result_path = paths
    try:
        if not is_admin():
            result = {"ok": False, "msg": "دسترسی مدیر برای تغییر DNS دریافت نشد"}
        else:
            request = json.loads(request_path.read_text(encoding="utf-8"))
            created_at = float(request.get("created_at", 0))
            if not created_at or time.time() - created_at > 120:
                result = {"ok": False, "msg": "مهلت درخواست تغییر DNS به پایان رسیده است"}
            else:
                result = _execute_dns_action(request)
    except FileNotFoundError:
        result = {"ok": False, "msg": "درخواست تغییر DNS پیدا نشد"}
    except Exception:
        logging.exception("Elevated DNS helper failed")
        result = {"ok": False, "msg": "اجرای عملیات DNS با دسترسی مدیر ناموفق بود"}

    try:
        temporary = result_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, result_path)
    except OSError:
        logging.exception("Could not save the elevated DNS result")
        return 1
    return 0 if result.get("ok") else 1


def get_adapter() -> str:
    # Prefer the interface that owns the active IPv4 default route (the
    # actual Internet path), not an unrelated Up virtual/VPN adapter.
    script = r"""
$ErrorActionPreference = 'SilentlyContinue'
$config = Get-NetIPConfiguration |
  Where-Object { $_.IPv4DefaultGateway -and $_.IPv4Address } |
  Select-Object -First 1
if ($config -and $config.InterfaceAlias) {
  [string]$config.InterfaceAlias
  exit 0
}
Get-NetAdapter |
  Where-Object { $_.Status -eq 'Up' } |
  Select-Object -First 1 -ExpandProperty Name
"""
    res = run_hidden([
        "powershell", "-NoProfile", "-NonInteractive", "-Command", script,
    ], timeout=8)
    return res.stdout.strip() or "Wi-Fi"


def parse_ping_output(output: str, count: int = 4) -> dict:
    """Parse Windows ping replies in English, German and common localized formats."""
    text = str(output or "")
    times = []
    time_pattern = re.compile(
        r"\b(?:time|zeit|temps|tiempo|زمان)\s*([=<])\s*(\d+(?:[.,]\d+)?)\s*ms\b",
        re.IGNORECASE,
    )
    for match in time_pattern.finditer(text):
        value = float(match.group(2).replace(",", "."))
        if match.group(1) == "<":
            value = max(0.1, value / 2.0)
        times.append(value)

    loss_match = re.search(
        r"\((\d+)\s*%\s*(?:loss|verlust|perte|p[eé]rdida)\)",
        text,
        re.IGNORECASE,
    )
    if not loss_match:
        loss_match = re.search(
            r"(?:loss|verlust|perte|p[eé]rdida)\s*[:=]\s*(\d+)\s*%",
            text,
            re.IGNORECASE,
        )

    if not times:
        return {"avg": 999.0, "jitter": 999.0, "loss": 100, "score": 9999.0}

    if loss_match:
        loss = max(0, min(100, int(loss_match.group(1))))
    else:
        sent = max(1, int(count))
        received = min(sent, len(times))
        loss = round((sent - received) * 100 / sent)

    avg = round(statistics.mean(times), 1)
    jitter = round(
        statistics.mean(abs(times[i] - times[i - 1]) for i in range(1, len(times))),
        1,
    ) if len(times) > 1 else 0.0
    score = round(avg + jitter * 2.0 + loss * 6.0, 1)
    return {"avg": avg, "jitter": jitter, "loss": loss, "score": score}


def ping_ip(ip: str, count: int = 4) -> dict:
    try:
        result = run_hidden(["ping", "-n", str(count), "-w", "650", ip])
    except (OSError, subprocess.SubprocessError) as exc:
        logging.warning("Ping request failed for %s: %s", ip, exc)
        return {"avg": 999.0, "jitter": 999.0, "loss": 100, "score": 9999.0}
    return parse_ping_output(result.stdout, count)


HTML_UI = r"""<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head>
<meta charset="UTF-8">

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
  * { box-sizing: border-box; font-family: "Segoe UI", Tahoma, Arial, sans-serif; }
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
  .custom-titlebar {position:fixed;top:0;left:0;right:0;z-index:1000;height:42px;display:flex;align-items:center;justify-content:space-between;padding:0 12px 0 8px;background:linear-gradient(90deg,#090a0d,#17130a,#090a0d);border-bottom:1px solid rgba(250,204,21,.24);color:#f8e6a0;user-select:none;}
  .custom-titlebar .window-actions {display:flex;gap:13px;}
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
    position: fixed; top: 54px; left: 50%; max-width: calc(100vw - 32px);
    transform: translateX(-50%) translateY(-120px);
    background: #141925; border: 1px solid var(--gold); color: var(--text);
    padding: 11px 22px; border-radius: 12px; font-size: 13px; font-weight: 700;
    line-height: 1.6; text-align: center; direction: rtl; white-space: normal;
    box-shadow: 0 16px 40px rgba(0,0,0,.6); z-index: 1201;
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
  .game-item-count { margin-right:auto; flex:0 0 auto; padding:4px 8px; border:1px solid rgba(250,204,21,.18); border-radius:999px; background:rgba(250,204,21,.08); color:#f8d978; font-size:10px; font-weight:850; white-space:nowrap; }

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

  .best-server-panel { display:none; align-items:center; justify-content:space-between; gap:16px; padding:13px 17px; border:1px solid rgba(52,211,153,.34); border-radius:14px; background:linear-gradient(105deg,rgba(16,54,45,.48),rgba(17,24,34,.92)); box-shadow:0 10px 24px rgba(0,0,0,.2); }
  .best-server-panel.active { display:flex; }
  .best-server-copy { display:grid; gap:4px; min-width:0; }
  .best-server-copy strong { color:#86efac; font-size:11px; }
  .best-server-copy span { color:#f8fafc; font-size:14px; font-weight:850; }
  .best-server-copy small { color:#aab8c8; font-size:11px; direction:ltr; text-align:right; }
  .best-server-panel .btn { flex:0 0 auto; }
  @media(max-width:700px) { .best-server-panel { align-items:stretch; flex-direction:column; } .best-server-panel .btn { width:100%; } }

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

  /* NEXORA 1.0.8: consistent RTL layout and premium control-center UI */
  html, body { direction: rtl !important; }
  body { flex-direction: row !important; text-align: right; }
  .sidebar {
    flex: 0 0 248px; width: 248px; order: 0; direction: rtl;
    border-right: 0 !important; border-left: 1px solid rgba(250,204,21,.18) !important;
    padding: 18px 14px; align-items: stretch;
  }
  .main { order: 1; min-width: 0; }
  .brand { direction: rtl; justify-content: flex-start; }
  .nav {
    width: 100%; min-height: 52px; display: flex; flex-direction: row;
    direction: rtl; justify-content: flex-start; align-items: center;
    gap: 12px; text-align: right; padding: 10px 12px;
    border: 1px solid transparent; border-radius: 12px;
  }
  .nav-icon {
    width: 36px; height: 36px; flex: 0 0 36px; display: inline-grid;
    place-items: center; border-radius: 11px; color: #f7d45c;
    background: linear-gradient(145deg,rgba(250,204,21,.17),rgba(250,204,21,.045));
    border: 1px solid rgba(250,204,21,.16);
    box-shadow: inset 0 1px 0 rgba(255,255,255,.07), 0 5px 14px rgba(0,0,0,.18);
    transition: transform .18s ease, box-shadow .18s ease, background .18s ease;
  }
  .nav-icon svg { width: 19px; height: 19px; fill: none; stroke: currentColor; stroke-width: 1.7; stroke-linecap: round; stroke-linejoin: round; }
  .nav:hover .nav-icon { transform: translateY(-1px) scale(1.05); box-shadow: 0 0 18px rgba(250,204,21,.16); }
  .nav.active {
    color: #ffe58a; background: linear-gradient(105deg,rgba(250,204,21,.16),rgba(250,204,21,.035));
    border-color: rgba(250,204,21,.22); box-shadow: inset -3px 0 0 var(--gold), 0 8px 22px rgba(0,0,0,.18);
  }
  .nav.active .nav-icon { background: linear-gradient(145deg,rgba(250,204,21,.28),rgba(250,204,21,.10)); border-color: rgba(250,204,21,.4); }
  .top { direction: rtl; }
  .top > #tabTitle { text-align: right; }
  .conn-badge { direction: rtl; }
  .hero-banner { isolation: isolate; height: 205px; background: #0a0c11; }
  .hero-backdrop {
    position: absolute; inset: -18px; z-index: 0; pointer-events: none;
    background-position: center; background-size: cover; background-repeat: no-repeat;
    filter: blur(20px) brightness(.42) saturate(.82); opacity: .78; transform: scale(1.06);
  }
  .hero-banner img {
    position: relative; z-index: 1; width: 100%; height: 100%;
    object-fit: contain; object-position: center; padding: 0;
    background: transparent; transform: none !important;
  }
  .hero-banner:hover img { transform: none !important; }
  .hero-overlay {
    z-index: 2; direction: rtl;
    background: linear-gradient(270deg,rgba(5,6,9,.80),rgba(5,6,9,.24) 62%,rgba(5,6,9,.12));
  }
  .hero-overlay > div:first-child { text-align: right; }
  .hero-overlay > div:last-child { text-align: left !important; direction: rtl; }
  .games-menu { right: 0; left: auto; direction: rtl; }
  .game-item { direction: rtl; text-align: right; }
  table { direction: rtl; }
  input, select, textarea { direction: rtl; text-align: right; }

  .settings-shell { width: 100%; max-width: 1320px; margin: 0 auto; display: grid; gap: 16px; }
  .settings-heading { display: flex; justify-content: space-between; align-items: center; gap: 16px; flex-wrap: wrap; }
  .settings-eyebrow { color: var(--gold); font-size: 10px; font-weight: 900; letter-spacing: 2.2px; margin-bottom: 5px; }
  .settings-heading .settings-title { margin: 0; font-size: 23px; font-weight: 950; }
  .settings-heading .settings-description { margin: 5px 0 0; max-width: 740px; }
  .refresh-network-btn { display: inline-flex; align-items: center; gap: 8px; }
  .refresh-network-btn svg, .quick-tool svg, .network-stat-icon svg { width: 19px; height: 19px; fill: none; stroke: currentColor; stroke-width: 1.7; stroke-linecap: round; stroke-linejoin: round; }
  .network-status-hero {
    display: flex; justify-content: space-between; align-items: center; gap: 18px;
    padding: 20px 22px; border-radius: 17px; border: 1px solid rgba(250,204,21,.24);
    background: radial-gradient(circle at 88% 0%,rgba(250,204,21,.13),transparent 40%),linear-gradient(115deg,rgba(21,25,34,.98),rgba(10,12,17,.98));
    box-shadow: 0 12px 30px rgba(0,0,0,.2);
  }
  .network-status-kicker { color: var(--muted); font-size: 11px; }
  .network-status-copy h3 { margin: 4px 0; font-size: 19px; font-weight: 900; }
  .network-status-copy p { margin: 0; color: var(--muted); font-size: 11px; line-height: 1.8; }
  .network-link-state { display: inline-flex; align-items: center; gap: 9px; white-space: nowrap; padding: 9px 14px; border-radius: 999px; background: rgba(52,211,153,.08); border: 1px solid rgba(52,211,153,.22); color: #86efac; font-size: 11px; font-weight: 900; }
  .network-link-state.offline { background: rgba(248,113,113,.08); border-color: rgba(248,113,113,.22); color: #fca5a5; }
  .network-state-dot { width: 8px; height: 8px; border-radius: 50%; background: currentColor; box-shadow: 0 0 12px currentColor; }
  .network-stats-grid { display: grid; grid-template-columns: repeat(4,minmax(0,1fr)); gap: 11px; }
  .network-stat-card {
    min-width: 0; padding: 15px 16px; border-radius: 15px;
    background: linear-gradient(145deg,rgba(23,26,34,.98),rgba(12,14,19,.98));
    border: 1px solid rgba(255,255,255,.08); box-shadow: 0 8px 22px rgba(0,0,0,.15);
  }
  .network-stat-icon { width: 34px; height: 34px; display: grid; place-items: center; border-radius: 10px; color: var(--gold); background: rgba(250,204,21,.10); border: 1px solid rgba(250,204,21,.12); margin-bottom: 10px; }
  .network-stat-label { color: var(--muted); font-size: 10px; }
  .network-stat-value { color: #f8fafc; font-size: 14px; font-weight: 850; margin-top: 5px; overflow-wrap: anywhere; min-height: 22px; }
  .network-ltr { direction: ltr; text-align: left; font-variant-numeric: tabular-nums; }
  .settings-content-grid { display: grid; grid-template-columns: minmax(0,1fr) minmax(0,1fr); gap: 14px; align-items: stretch; }
  .settings-panel { min-width: 0; padding: 18px; }
  .settings-panel-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 14px; }
  .settings-panel-title { color: #f8fafc; font-size: 14px; font-weight: 900; }
  .settings-panel-subtitle { color: var(--muted); font-size: 10px; line-height: 1.7; margin-top: 3px; }
  .settings-panel-mark { color: rgba(250,204,21,.8); font-size: 9px; letter-spacing: 1.5px; font-weight: 900; border: 1px solid rgba(250,204,21,.17); background: rgba(250,204,21,.06); padding: 6px 9px; border-radius: 8px; }
  .quick-tools-grid { display: grid; grid-template-columns: repeat(3,minmax(0,1fr)); gap: 9px; }
  .quick-tool {
    min-width: 0; min-height: 126px; display: flex; flex-direction: column; align-items: flex-start;
    gap: 7px; padding: 12px; border-radius: 12px; cursor: pointer; text-align: right;
    color: var(--text); background: rgba(255,255,255,.025); border: 1px solid rgba(255,255,255,.075);
    transition: transform .18s ease,border-color .18s ease,background .18s ease;
  }
  .quick-tool:hover { transform: translateY(-2px); border-color: rgba(250,204,21,.33); background: rgba(250,204,21,.045); }
  .quick-tool-icon { width: 34px; height: 34px; display: grid; place-items: center; color: var(--gold); border-radius: 10px; background: rgba(250,204,21,.10); }
  .quick-tool strong { font-size: 11px; font-weight: 850; }
  .quick-tool small { color: var(--muted); font-size: 9px; line-height: 1.7; }
  .network-mac-row { display: flex; justify-content: space-between; align-items: center; gap: 10px; border-top: 1px solid var(--line); padding-top: 13px; margin-top: 14px; color: var(--muted); font-size: 10px; }
  .network-mac-row strong { color: #dbe3ee; font-size: 10px; }
  .diagnostics-panel { display: flex; flex-direction: column; }
  .diagnostics-start-btn { white-space: nowrap; padding: 8px 12px; font-size: 11px; }
  .diagnostics-note { color: var(--muted); font-size: 10px; line-height: 1.8; margin: -4px 0 12px; }
  .diagnostics-summary { color: var(--gold); font-size: 11px; font-weight: 800; border-radius: 10px; padding: 10px 12px; background: rgba(250,204,21,.06); border: 1px solid rgba(250,204,21,.12); }
  .diagnostics-results { display: grid; gap: 7px; margin-top: 10px; }
  .diagnostics-row { display: grid; grid-template-columns: minmax(0,1fr) auto auto; align-items: center; gap: 12px; padding: 9px 10px; border-radius: 10px; background: rgba(255,255,255,.025); border: 1px solid rgba(255,255,255,.055); }
  .diagnostics-node { display: grid; gap: 2px; min-width: 0; }
  .diagnostics-node strong { color: #e5e7eb; font-size: 10px; }
  .diagnostics-node small { color: var(--muted); font-size: 9px; direction: ltr; text-align: right; }
  .diagnostics-value { color: var(--gold); font-size: 11px; font-weight: 900; direction: ltr; white-space: nowrap; }
  .diagnostics-loss { color: var(--muted); font-size: 9px; white-space: nowrap; }
  .diagnostics-empty { color: var(--muted); font-size: 10px; padding: 12px; text-align: center; border: 1px dashed rgba(255,255,255,.12); border-radius: 10px; }
  .settings-update-panel { padding: 18px; }
  .settings-update-content { display: grid; grid-template-columns: minmax(120px,.32fr) minmax(0,1fr); gap: 12px; align-items: stretch; }
  .settings-version-box { padding: 14px; border: 1px solid var(--line); border-radius: 13px; background: rgba(255,255,255,.025); display: flex; flex-direction: column; justify-content: center; }
  .settings-version-box .settings-version { font-size: 22px; }
  .settings-update-content .update-card { grid-template-columns: auto minmax(0,1fr); }
  .settings-update-content .update-actions { grid-column: 1 / -1; }
  .settings-update-content .download-progress { grid-column: 1 / -1; }
  .settings-update-content .update-status { overflow-wrap: anywhere; }
  .settings-shell .btn svg { width: 17px; height: 17px; fill: none; stroke: currentColor; stroke-width: 1.8; stroke-linecap: round; stroke-linejoin: round; }
  @media (max-width: 1100px) {
    .sidebar { flex-basis: 210px; width: 210px; }
    .network-stats-grid { grid-template-columns: repeat(2,minmax(0,1fr)); }
    .settings-content-grid { grid-template-columns: 1fr; }
  }
  @media (max-width: 760px) {
    body { min-width: 0; }
    .sidebar { flex-basis: 180px; width: 180px; }
    .network-status-hero { align-items: flex-start; flex-direction: column; }
    .quick-tools-grid { grid-template-columns: 1fr; }
    .quick-tool { min-height: 0; flex-direction: row; align-items: center; }
    .quick-tool small { margin-right: auto; max-width: 45%; }
    .settings-update-content { grid-template-columns: 1fr; }
  }

  /* Keep the native RTL dashboard while placing window controls on the right. */
  .custom-titlebar { direction: ltr !important; flex-direction: row !important; }
  .custom-titlebar .titlebar-brand { direction: ltr; }
  .custom-titlebar .window-actions { direction: ltr; margin-left: auto; }
  .titlebar-drag-space { flex: 1; min-width: 16px; height: 100%; cursor: move; }
  .custom-titlebar .titlebar-brand.pywebview-drag-region { cursor: move; }
  /* v1.1.1 visual polish: full-bleed authentic game art and instant image visibility. */
  .hero-banner { height: 248px !important; }
  .hero-banner img { width: 100% !important; height: 100% !important; object-fit: cover !important; object-position: center 42% !important; padding: 0 !important; background: #080b11 !important; opacity: .96 !important; }
  .hero-backdrop { display: none !important; }
  .hero-overlay { background: linear-gradient(270deg, rgba(5,6,9,.78), rgba(5,6,9,.34) 48%, rgba(5,6,9,.05)) !important; }
  .game-item img { object-fit: cover !important; }
  /* Performance profile: retain the dark/gold visual language with cheaper composition. */
  .sidebar, .top, .card { backdrop-filter: none !important; -webkit-backdrop-filter: none !important; }
  .hero-backdrop { filter: none !important; opacity: .34 !important; transform: none !important; }
  .conn-dot, .page { animation: none !important; }
  .hero-banner, .toast, .games-menu { box-shadow: 0 8px 20px rgba(0,0,0,.24) !important; }
  .logo-img, .nav-icon, .vip-emblem { box-shadow: none !important; }
  *, *::before, *::after { scroll-behavior: auto !important; }

  /* NEXORA 1.2.0 — polished Windows controls, headings and game hero metadata. */
  .custom-titlebar .window-actions { align-items:center; gap:13px; }
  .window-action { width:36px !important; height:30px !important; display:inline-grid; place-items:center; font-size:17px !important; background:linear-gradient(145deg,rgba(255,255,255,.075),rgba(255,255,255,.025)) !important; border:1px solid rgba(230,190,92,.22) !important; box-shadow:inset 0 1px 0 rgba(255,255,255,.06); transition:background .16s ease,border-color .16s ease,transform .16s ease; }
  .window-action svg { width:15px; height:15px; fill:none; stroke:currentColor; stroke-width:1.75; stroke-linecap:round; stroke-linejoin:round; }
  .window-action:hover { transform:translateY(-1px); background:linear-gradient(145deg,rgba(250,204,21,.24),rgba(250,204,21,.08)) !important; border-color:rgba(250,204,21,.5) !important; }
  .window-action.close:hover { background:linear-gradient(145deg,#d94b4b,#8d2020) !important; }
  .page-title-chip { display:inline-flex; align-items:center; gap:12px; min-height:40px; padding:8px 16px 8px 15px; border:1px solid rgba(250,204,21,.22); border-radius:12px; background:linear-gradient(105deg,rgba(250,204,21,.13),rgba(56,189,248,.06) 58%,rgba(17,21,30,.82)); box-shadow:inset 0 1px 0 rgba(255,255,255,.045),0 6px 18px rgba(0,0,0,.2); color:#fff3c4; font-size:15px; font-weight:900; letter-spacing:.1px; }
  .page-title-chip::before { content:""; display:block; width:4px; height:21px; border-radius:99px; background:linear-gradient(180deg,#fff1ad,#d49a22 55%,#52c9e8); box-shadow:0 0 13px rgba(250,204,21,.42); }
  .nav { min-height:58px !important; border-radius:13px !important; margin:2px 0; transition:background .18s ease,border-color .18s ease,transform .18s ease,box-shadow .18s ease !important; }
  .nav:hover { transform:translateX(-3px); border-color:rgba(255,255,255,.07); }
  .nav-icon { flex:0 0 35px; width:35px !important; height:35px !important; border-radius:11px !important; display:inline-grid !important; place-items:center !important; transition:transform .18s ease,box-shadow .18s ease; }
  .nav-icon svg { width:20px; height:20px; display:block; fill:none; stroke:currentColor; stroke-width:1.7; stroke-linecap:round; stroke-linejoin:round; }
  .nav-icon-games { color:#74d7ff !important; background:linear-gradient(145deg,rgba(31,157,207,.21),rgba(31,157,207,.07)) !important; border:1px solid rgba(75,193,236,.18); }
  .nav-icon-settings { color:#ffd36b !important; background:linear-gradient(145deg,rgba(232,164,45,.22),rgba(232,164,45,.07)) !important; border:1px solid rgba(250,204,21,.2); }
  .nav-icon-about { color:#b6a2ff !important; background:linear-gradient(145deg,rgba(133,105,235,.22),rgba(133,105,235,.07)) !important; border:1px solid rgba(163,141,255,.2); }
  .nav.active .nav-icon { transform:scale(1.04); box-shadow:0 0 18px currentColor; }
  .top { border-bottom:1px solid rgba(250,204,21,.16) !important; background:radial-gradient(ellipse at 12% 0%,rgba(250,204,21,.075),transparent 36%),linear-gradient(90deg,rgba(8,10,15,.98),rgba(13,16,24,.96)) !important; }
  .settings-eyebrow { display:inline-flex; align-items:center; gap:8px; padding:5px 9px; border:1px solid rgba(250,204,21,.2); border-radius:7px; background:linear-gradient(90deg,rgba(250,204,21,.12),rgba(250,204,21,.025)); color:#f6d47b !important; letter-spacing:1.7px !important; }
  .settings-heading .settings-title { color:#fff0bd; text-shadow:0 3px 18px rgba(250,204,21,.09); }
  .settings-heading .settings-description { color:#aab4c4; }
  .hero-meta-card { direction:rtl; text-align:right !important; display:grid; gap:7px; min-width:190px; padding:13px 16px; border-radius:13px; color:#f8fafc !important; font-size:12px; font-weight:750; line-height:1.8; background:linear-gradient(145deg,rgba(5,8,14,.91),rgba(8,12,20,.78)); border:1px solid rgba(255,218,133,.4); box-shadow:0 10px 28px rgba(0,0,0,.42),inset 0 1px 0 rgba(255,255,255,.08); text-shadow:0 1px 3px #000; backdrop-filter:none !important; -webkit-backdrop-filter:none !important; }
  .hero-meta-card b { color:#ffe08a !important; font-size:13px; }
  /* VALORANT art framing only: keep the exact same 248px hero size and cover behavior as every other game. */
  /* VALORANT art is pre-framed to the standard banner ratio; keep the same 248px frame and cover scale as other games. */
  .hero-banner.valorant-mode { height:248px !important; }
  .hero-banner.valorant-mode #gameHeroImg { object-fit:cover !important; object-position:center center !important; width:100% !important; height:100% !important; padding:0 !important; background:#080b11 !important; transform:none !important; }
  .hero-banner.valorant-mode .hero-backdrop { display:none !important; }

  .connection-monitor { min-width:0; padding:17px 19px; border:1px solid rgba(75,193,236,.18); border-radius:17px; background:radial-gradient(ellipse at 92% 0%,rgba(34,176,208,.095),transparent 40%),linear-gradient(145deg,rgba(17,24,34,.97),rgba(9,13,20,.98)); box-shadow:0 12px 30px rgba(0,0,0,.2),inset 0 1px 0 rgba(255,255,255,.035); }
  .connection-monitor-heading { display:flex; justify-content:space-between; align-items:center; gap:14px; margin-bottom:15px; }
  .connection-monitor-kicker { color:#74d7ff; font-size:9px; font-weight:900; letter-spacing:1.9px; }
  .connection-monitor-title { color:#f8fafc; font-size:15px; font-weight:950; margin-top:3px; }
  .connection-monitor-subtitle { color:var(--muted); font-size:10px; margin-top:3px; }
  .connection-monitor-actions { display:flex; align-items:center; gap:9px; }
  .connection-status-chip { display:inline-flex; align-items:center; gap:7px; padding:7px 11px; border:1px solid rgba(255,255,255,.1); border-radius:999px; background:rgba(255,255,255,.035); color:#cbd5e1; font-size:10px; font-weight:850; white-space:nowrap; }
  .connection-status-chip i { width:7px; height:7px; flex:0 0 7px; border-radius:50%; background:#94a3b8; box-shadow:0 0 10px currentColor; }
  .connection-status-chip[data-state="online"] { color:#86efac; border-color:rgba(52,211,153,.28); background:rgba(34,197,94,.07); }
  .connection-status-chip[data-state="online"] i { background:#34d399; }
  .connection-status-chip[data-state="local"] { color:#fcd47c; border-color:rgba(245,158,11,.28); background:rgba(245,158,11,.07); }
  .connection-status-chip[data-state="local"] i { background:#f59e0b; }
  .connection-status-chip[data-state="offline"] { color:#fca5a5; border-color:rgba(248,113,113,.28); background:rgba(248,113,113,.07); }
  .connection-status-chip[data-state="offline"] i { background:#f87171; }
  .connection-refresh-btn { display:grid; place-items:center; width:32px; height:32px; border:1px solid rgba(255,255,255,.11); border-radius:9px; color:#b8c5d6; background:rgba(255,255,255,.035); cursor:pointer; transition:transform .2s ease,color .2s ease,border-color .2s ease,background .2s ease; }
  .connection-refresh-btn:hover { color:#74d7ff; border-color:rgba(116,215,255,.35); background:rgba(56,189,248,.09); transform:rotate(35deg); }
  .connection-refresh-btn svg { width:16px; height:16px; fill:none; stroke:currentColor; stroke-width:1.8; stroke-linecap:round; stroke-linejoin:round; }
  .connection-monitor-grid { display:grid; grid-template-columns:minmax(245px,.8fr) minmax(0,1.65fr); gap:17px; align-items:stretch; }
  .connection-overview { display:grid; align-content:start; gap:13px; }
  .connection-main-state { display:flex; align-items:center; gap:11px; min-width:0; }
  .connection-state-symbol { display:grid; place-items:center; width:43px; height:43px; flex:0 0 43px; border-radius:13px; color:#7dd3fc; background:rgba(56,189,248,.10); border:1px solid rgba(56,189,248,.16); }
  .connection-state-symbol svg { width:25px; height:25px; fill:none; stroke:currentColor; stroke-width:1.8; stroke-linecap:round; stroke-linejoin:round; }
  .connection-state-symbol[data-state="online"] { color:#6ee7b7; background:rgba(52,211,153,.09); border-color:rgba(52,211,153,.18); }
  .connection-state-symbol[data-state="local"] { color:#fcd47c; background:rgba(245,158,11,.08); border-color:rgba(245,158,11,.18); }
  .connection-state-symbol[data-state="offline"] { color:#fca5a5; background:rgba(248,113,113,.08); border-color:rgba(248,113,113,.18); }
  .connection-main-state strong { display:block; color:#f8fafc; font-size:13px; font-weight:900; }
  .connection-main-state small { display:block; margin-top:4px; color:#93a4b8; font-size:9px; line-height:1.7; }
  .connection-facts { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:7px; }
  .connection-facts > div { min-width:0; display:grid; gap:4px; padding:9px 10px; border:1px solid rgba(255,255,255,.06); border-radius:10px; background:rgba(255,255,255,.025); }
  .connection-facts span { color:#8c9bae; font-size:9px; }
  .connection-facts strong { overflow:hidden; color:#e7edf5; font-size:10px; text-overflow:ellipsis; white-space:nowrap; }
  .connection-dns-card { display:grid; gap:4px; padding:10px 12px; border:1px solid rgba(250,204,21,.14); border-radius:11px; background:rgba(250,204,21,.035); }
  .connection-dns-card span { color:#aab8c8; font-size:9px; }
  .connection-dns-card strong { color:#ffe08a; font-size:12px; }
  .connection-dns-card small { overflow-wrap:anywhere; color:#aab8c8; font-size:9px; direction:ltr; text-align:right; }
  .connection-chart-panel { min-width:0; display:flex; flex-direction:column; padding:11px 13px 8px; border:1px solid rgba(255,255,255,.065); border-radius:13px; background:linear-gradient(145deg,rgba(7,12,19,.78),rgba(14,20,29,.72)); }
  .connection-chart-heading { display:flex; align-items:center; justify-content:space-between; gap:10px; }
  .connection-chart-heading > div { display:grid; gap:4px; }
  .connection-chart-heading strong { color:#edf4fc; font-size:10px; }
  .connection-chart-heading small,.connection-chart-heading > span { color:#8494a8; font-size:9px; }
  .connection-chart-heading > span { white-space:nowrap; }
  .connection-chart-wrap { position:relative; height:126px; margin-top:8px; }
  .connection-chart-wrap svg { display:block; width:100%; height:100%; overflow:visible; }
  .connection-chart-grid { fill:none; stroke:rgba(148,163,184,.13); stroke-width:1; stroke-dasharray:3 7; }
  #connectionChartLine { filter:none; }
  .connection-chart-empty { position:absolute; inset:0; display:grid; place-items:center; color:#75869b; font-size:9px; text-align:center; pointer-events:none; }
  .connection-chart-empty.hidden { display:none; }
  .connection-chart-foot { display:flex; justify-content:space-between; gap:12px; color:#728197; font-size:8px; }
  .nav { position:relative; isolation:isolate; overflow:hidden; }
  .nav::after { content:""; position:absolute; z-index:0; inset:0; pointer-events:none; background:linear-gradient(105deg,transparent 28%,rgba(255,255,255,.075) 48%,transparent 68%); transform:translateX(125%); transition:transform .65s cubic-bezier(.2,.7,.2,1); }
  .nav > span { position:relative; z-index:1; }
  .nav:hover::after { transform:translateX(-125%); }
  .nav:hover:not(.active) { transform:translateX(-4px) scale(1.012); background:linear-gradient(95deg,rgba(255,255,255,.055),rgba(255,255,255,.018)); border-color:rgba(255,255,255,.09); box-shadow:0 8px 20px rgba(0,0,0,.16); }
  .nav:hover .nav-icon { transform:translateY(-2px) scale(1.05); box-shadow:0 6px 15px rgba(0,0,0,.2); }
  .nav > span:last-child { transition:transform .28s ease,color .28s ease; }
  .nav:hover > span:last-child { transform:translateX(-3px); color:#fff4c9; }
  .nav .nav-icon svg { transform-origin:50% 50%; }
  .nav:hover .nav-icon-settings svg { animation:settingsGearHover .62s cubic-bezier(.2,.8,.2,1) both; }
  .nav:hover .nav-icon-games svg { animation:gamePadHover .48s ease both; }
  .nav:hover .nav-icon-about svg { animation:aboutInfoHover .48s ease both; }
  @keyframes settingsGearHover { 0% { transform:rotate(0) scale(1); } 55% { transform:rotate(54deg) scale(1.12); } 100% { transform:rotate(90deg) scale(1); } }
  @keyframes gamePadHover { 0%,100% { transform:translateY(0) rotate(0); } 32% { transform:translateY(-2px) rotate(-8deg); } 68% { transform:translateY(-1px) rotate(5deg); } }
  @keyframes aboutInfoHover { 0%,100% { transform:scale(1); } 50% { transform:scale(1.16) rotate(8deg); } }
  .nav.active::before { content:""; position:absolute; right:0; top:9px; bottom:9px; width:3px; border-radius:5px; background:linear-gradient(180deg,#fff1ad,#d5a12b,#49c8ed); box-shadow:0 0 12px rgba(250,204,21,.38); }
  .nav:active { transform:scale(.985); }
  #connBadge[data-state="online"] { border-color:rgba(52,211,153,.3); background:linear-gradient(135deg,rgba(34,197,94,.12),rgba(20,24,33,.95)); }
  #connBadge[data-state="local"] { border-color:rgba(245,158,11,.3); }
  #connBadge[data-state="offline"] { border-color:rgba(248,113,113,.3); }
  @media(max-width:980px) { .connection-monitor-grid { grid-template-columns:1fr; } }
  @media(max-width:700px) { .connection-monitor { padding:13px; } .connection-monitor-heading { align-items:flex-start; } .connection-facts { grid-template-columns:1fr; } .connection-chart-heading { align-items:flex-start; flex-direction:column; } .connection-chart-foot { flex-direction:column; gap:4px; } }
  @media(prefers-reduced-motion:reduce) {
    .nav,.nav::after,.nav-icon,.nav > span:last-child,.connection-refresh-btn { transition:none !important; }
    .nav:hover .nav-icon,.nav:hover .nav-icon svg,.nav:hover > span:last-child,.connection-refresh-btn:hover { transform:none !important; animation:none !important; }
  }


  /* NEXORA 1.2.8: keep the interface stable and reduce continuous GPU compositing. */
  .sidebar, .top, .card, .hero-meta-card {
    backdrop-filter: none !important;
    -webkit-backdrop-filter: none !important;
  }
  .hero-backdrop { display: none !important; }
  .conn-dot, .page, .scan-bar, .scan-bar::after, .radar::after,
  .nav:hover .nav-icon-settings svg, .nav:hover .nav-icon-games svg,
  .nav:hover .nav-icon-about svg {
    animation: none !important;
  }
  @keyframes nexoraOnlinePulse {
    0%, 100% { opacity:1; transform:scale(1); box-shadow:0 0 0 0 rgba(52,211,153,.42),0 0 10px rgba(52,211,153,.95); }
    50% { opacity:.62; transform:scale(1.18); box-shadow:0 0 0 5px rgba(52,211,153,0),0 0 15px rgba(52,211,153,.78); }
  }
  #connBadge[data-state="online"] .conn-dot {
    background:#34d399 !important;
    box-shadow:0 0 10px rgba(52,211,153,.95);
    animation:nexoraOnlinePulse 1.35s ease-in-out infinite !important;
  }
  #connBadge[data-state="local"] .conn-dot { background:#f59e0b; box-shadow:0 0 9px rgba(245,158,11,.8); animation:none !important; }
  #connBadge[data-state="offline"] .conn-dot { background:#f87171; box-shadow:0 0 9px rgba(248,113,113,.8); animation:none !important; }
  #connBadge[data-state="checking"] .conn-dot { background:#94a3b8; box-shadow:0 0 8px rgba(148,163,184,.65); animation:none !important; }
  @media(prefers-reduced-motion:reduce) {
    #connBadge[data-state="online"] .conn-dot { animation:none !important; }
  }
  .nav:hover, .nav:hover .nav-icon, .nav:hover > span:last-child,
  .nav:hover .nav-icon svg {
    transform: none !important;
    box-shadow: none !important;
  }
  .card, .kpi, .network-stat-card, .network-status-hero, .hero-banner,
  .sidebar, .top {
    box-shadow: none !important;
  }

  /* NEXORA 1.5.0 — automatic Internet optimization and verification */
  .optimizer-page { gap:15px; align-content:start; }
  .optimizer-hero {
    position:relative; overflow:hidden; min-height:190px; padding:24px 27px;
    display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:22px;
    border:1px solid rgba(250,204,21,.24);
    background:radial-gradient(circle at 12% 18%,rgba(56,189,248,.13),transparent 30%),radial-gradient(circle at 87% 0%,rgba(250,204,21,.16),transparent 35%),linear-gradient(116deg,#141923,#0a0d13 72%);
  }
  .optimizer-hero-copy { position:relative; z-index:1; display:grid; gap:9px; max-width:790px; min-width:0; }
  .optimizer-eyebrow { color:#e7c45b; font-size:9px; font-weight:950; letter-spacing:2.3px; }
  .optimizer-hero h2 { margin:0; color:#fff7dc; font-size:25px; font-weight:950; }
  .optimizer-hero p { margin:0; max-width:700px; color:#aab6c7; font-size:11px; line-height:2; }
  .optimizer-actions { display:flex; flex-wrap:wrap; gap:9px; margin-top:5px; }
  .optimizer-actions .btn { display:inline-flex; align-items:center; justify-content:center; gap:8px; min-width:154px; }
  .optimizer-actions .btn svg { width:16px; height:16px; fill:none; stroke:currentColor; stroke-width:1.8; stroke-linecap:round; stroke-linejoin:round; }
  .optimizer-cancel { display:none; }
  .optimizer-orbit { flex:0 0 145px; width:145px; height:145px; border-radius:50%; display:grid; place-items:center; border:1px solid rgba(250,204,21,.23); background:radial-gradient(circle,rgba(250,204,21,.13),rgba(56,189,248,.045) 58%,transparent 68%); position:relative; }
  .optimizer-orbit::before,.optimizer-orbit::after { content:""; position:absolute; border:1px solid rgba(56,189,248,.20); border-radius:50%; inset:12px; }
  .optimizer-orbit::after { inset:27px; border-color:rgba(250,204,21,.21); }
  .optimizer-orbit-core { z-index:1; width:65px; height:65px; border-radius:20px; display:grid; place-items:center; color:#ffe28b; background:linear-gradient(145deg,rgba(250,204,21,.22),rgba(56,189,248,.10)); border:1px solid rgba(250,204,21,.34); }
  .optimizer-orbit-core svg { width:32px; height:32px; fill:none; stroke:currentColor; stroke-width:1.55; stroke-linecap:round; stroke-linejoin:round; }
  .optimizer-hero.optimizing .optimizer-orbit { animation:optimizerOrbitGlow 2.2s ease-in-out infinite; }
  .optimizer-hero.optimizing .optimizer-orbit::before { border-top-color:#facc15; border-right-color:rgba(56,189,248,.8); animation:optimizerOrbitSpin 2.8s linear infinite; }
  .optimizer-hero.optimizing .optimizer-orbit::after { border-bottom-color:#facc15; border-left-color:rgba(56,189,248,.75); animation:optimizerOrbitSpin 1.65s linear infinite reverse; }
  .optimizer-hero.optimizing .optimizer-orbit-core { animation:optimizerCorePulse 1.35s ease-in-out infinite; }
  .optimizer-hero.optimizing .optimizer-orbit-core svg { animation:optimizerIconSpin 3.8s linear infinite; }
  .optimizer-hero.optimizing .optimizer-eyebrow { animation:optimizerTextPulse 1.5s ease-in-out infinite; }
  .optimizer-progress-panel { display:none; flex:1 0 100%; width:100%; margin-top:3px; padding:12px 14px; border-radius:12px; border:1px solid rgba(250,204,21,.16); background:rgba(3,7,13,.52); gap:8px; }
  .optimizer-progress-panel.active { display:grid; }
  .optimizer-progress-head { display:flex; justify-content:space-between; align-items:center; gap:12px; color:#dce4ef; font-size:10px; }
  .optimizer-progress-head strong { color:#f6d875; }
  .optimizer-progress-value { color:#f6d875; direction:ltr; font-variant-numeric:tabular-nums; }
  .optimizer-progress-track { height:6px; border-radius:20px; overflow:hidden; background:rgba(255,255,255,.09); }
  .optimizer-progress-fill { position:relative; height:100%; width:0; border-radius:20px; background:linear-gradient(90deg,#d49b20,#ffe58d,#42c5e9); transition:width .35s ease; }
  .optimizer-hero.optimizing .optimizer-progress-fill::after { content:""; position:absolute; inset:0; background:linear-gradient(90deg,transparent,rgba(255,255,255,.8),transparent); transform:translateX(-100%); animation:optimizerProgressShine 1.4s ease-in-out infinite; }
  .optimizer-hero.optimizing .optimizer-progress-track { box-shadow:0 0 14px rgba(250,204,21,.22); }
  .optimizer-hero.optimizing #internetOptimizerStartBtn svg { animation:optimizerIconSpin 1.5s linear infinite; }
  .optimizer-progress-message { color:#8d9cb0; font-size:9px; line-height:1.7; }
  @keyframes optimizerOrbitSpin { to { transform:rotate(360deg); } }
  @keyframes optimizerIconSpin { to { transform:rotate(360deg); } }
  @keyframes optimizerCorePulse { 0%,100% { transform:scale(.94); box-shadow:0 0 0 rgba(250,204,21,0); } 50% { transform:scale(1.06); box-shadow:0 0 24px rgba(250,204,21,.24); } }
  @keyframes optimizerOrbitGlow { 0%,100% { box-shadow:0 0 0 rgba(56,189,248,0); } 50% { box-shadow:0 0 28px rgba(56,189,248,.12); } }
  @keyframes optimizerTextPulse { 0%,100% { opacity:1; } 50% { opacity:.62; } }
  @keyframes optimizerProgressShine { to { transform:translateX(100%); } }
  @media(prefers-reduced-motion:reduce) {
    .optimizer-hero.optimizing .optimizer-orbit,
    .optimizer-hero.optimizing .optimizer-orbit::before,
    .optimizer-hero.optimizing .optimizer-orbit::after,
    .optimizer-hero.optimizing .optimizer-orbit-core,
    .optimizer-hero.optimizing .optimizer-orbit-core svg,
    .optimizer-hero.optimizing .optimizer-eyebrow,
    .optimizer-hero.optimizing .optimizer-progress-fill::after,
    .optimizer-hero.optimizing #internetOptimizerStartBtn svg { animation:none !important; }
  }
  .optimizer-overview-grid { display:grid; grid-template-columns:minmax(210px,.7fr) minmax(0,1.3fr); gap:13px; }
  .optimizer-score-card,.optimizer-summary-card,.optimizer-panel { min-width:0; border:1px solid rgba(255,255,255,.08); border-radius:16px; background:linear-gradient(145deg,rgba(21,26,36,.98),rgba(10,13,19,.98)); }
  .optimizer-score-card { padding:18px; display:grid; justify-items:center; align-content:center; gap:9px; text-align:center; }
  .optimizer-score-ring { --score:0%; width:118px; height:118px; border-radius:50%; display:grid; place-items:center; background:conic-gradient(#42d6a0 var(--score),rgba(255,255,255,.09) 0); position:relative; }
  .optimizer-score-ring.warning { background:conic-gradient(#fbbf24 var(--score),rgba(255,255,255,.09) 0); }
  .optimizer-score-ring.critical { background:conic-gradient(#fb7185 var(--score),rgba(255,255,255,.09) 0); }
  .optimizer-score-ring::before { content:""; position:absolute; inset:8px; border-radius:50%; background:#111720; border:1px solid rgba(255,255,255,.06); }
  .optimizer-score-number { position:relative; z-index:1; color:#fff4ce; font-size:31px; font-weight:950; font-variant-numeric:tabular-nums; direction:ltr; }
  .optimizer-score-label { color:#d8e0eb; font-size:12px; font-weight:900; }
  .optimizer-score-caption { color:#7f8da1; font-size:9px; line-height:1.8; }
  .optimizer-summary-card { padding:18px 20px; display:flex; flex-direction:column; justify-content:center; gap:10px; }
  .optimizer-summary-kicker { color:#a7b2c2; font-size:9px; letter-spacing:1.5px; font-weight:900; }
  .optimizer-summary-title { color:#f8fafc; font-size:17px; font-weight:950; }
  .optimizer-summary-detail { color:#9aa8bb; font-size:10px; line-height:2; }
  .optimizer-summary-foot { display:flex; flex-wrap:wrap; gap:7px; margin-top:3px; }
  .optimizer-chip { display:inline-flex; align-items:center; gap:6px; padding:6px 9px; border-radius:99px; font-size:9px; font-weight:850; color:#d8e4f2; border:1px solid rgba(255,255,255,.09); background:rgba(255,255,255,.035); }
  .optimizer-chip::before { content:""; width:6px; height:6px; border-radius:50%; background:#94a3b8; }
  .optimizer-chip.good::before { background:#34d399; box-shadow:0 0 8px rgba(52,211,153,.65); }
  .optimizer-chip.warning::before { background:#fbbf24; }
  .optimizer-chip.critical::before { background:#fb7185; }
  .optimizer-metrics-grid { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:10px; }
  .optimizer-metric-card { min-width:0; padding:14px 15px; border-radius:14px; background:linear-gradient(145deg,rgba(22,27,37,.98),rgba(11,14,20,.98)); border:1px solid rgba(255,255,255,.075); }
  .optimizer-metric-label { color:#8492a6; font-size:9px; }
  .optimizer-metric-value { color:#f5d875; font-size:20px; font-weight:950; direction:ltr; text-align:right; margin-top:6px; font-variant-numeric:tabular-nums; }
  .optimizer-metric-sub { color:#748197; font-size:8px; margin-top:3px; line-height:1.7; }
  .optimizer-detail-grid { display:grid; grid-template-columns:minmax(0,1.2fr) minmax(260px,.8fr); gap:13px; align-items:stretch; }
  .optimizer-panel { padding:17px; }
  .optimizer-panel-heading { display:flex; justify-content:space-between; align-items:center; gap:10px; margin-bottom:13px; }
  .optimizer-panel-title { color:#f1f5f9; font-size:12px; font-weight:950; }
  .optimizer-panel-subtitle { color:#77869b; font-size:9px; margin-top:3px; line-height:1.8; }
  .optimizer-panel-mark { color:#e9c65e; border:1px solid rgba(250,204,21,.16); border-radius:8px; background:rgba(250,204,21,.055); padding:5px 8px; font-size:8px; letter-spacing:1.1px; font-weight:900; }
  .optimizer-route-list { display:grid; gap:7px; }
  .optimizer-route-row { display:grid; grid-template-columns:minmax(100px,1fr) repeat(3,minmax(56px,auto)); align-items:center; gap:8px; padding:10px; border-radius:10px; background:rgba(255,255,255,.025); border:1px solid rgba(255,255,255,.055); }
  .optimizer-route-name { display:grid; gap:3px; min-width:0; }
  .optimizer-route-name strong { color:#dce5f0; font-size:10px; }
  .optimizer-route-name small { color:#748197; font-size:8px; direction:ltr; text-align:right; overflow-wrap:anywhere; }
  .optimizer-route-stat { display:grid; gap:3px; text-align:center; }
  .optimizer-route-stat strong { color:#f1d77d; font-size:10px; direction:ltr; font-variant-numeric:tabular-nums; white-space:nowrap; }
  .optimizer-route-stat small { color:#6f7e91; font-size:8px; }
  .optimizer-signal-card { display:grid; grid-template-columns:1fr 1fr; gap:9px; }
  .optimizer-signal-item { padding:11px; border-radius:11px; border:1px solid rgba(255,255,255,.06); background:rgba(255,255,255,.025); min-width:0; }
  .optimizer-signal-item span { display:block; color:#7f8da0; font-size:8px; }
  .optimizer-signal-item strong { display:block; color:#e5edf7; font-size:12px; margin-top:5px; overflow-wrap:anywhere; }
  .optimizer-findings { display:grid; gap:8px; }
  .optimizer-finding { display:grid; grid-template-columns:8px minmax(0,1fr); gap:10px; padding:12px; border-radius:12px; border:1px solid rgba(255,255,255,.07); background:rgba(255,255,255,.025); }
  .optimizer-finding-bar { width:5px; border-radius:8px; background:#34d399; }
  .optimizer-finding.warning .optimizer-finding-bar { background:#fbbf24; }
  .optimizer-finding.critical .optimizer-finding-bar { background:#fb7185; }
  .optimizer-finding.info .optimizer-finding-bar { background:#60a5fa; }
  .optimizer-finding-copy { display:grid; gap:4px; min-width:0; }
  .optimizer-finding-copy strong { color:#e5edf7; font-size:10px; }
  .optimizer-finding-copy p { margin:0; color:#8593a6; font-size:9px; line-height:1.8; }
  .optimizer-action-list { display:grid; gap:8px; }
  .optimizer-action-row { display:grid; grid-template-columns:7px minmax(0,1fr) auto; gap:10px; align-items:center; padding:11px; border-radius:11px; background:rgba(255,255,255,.025); border:1px solid rgba(255,255,255,.065); }
  .optimizer-action-bar { width:5px; height:100%; min-height:32px; border-radius:8px; background:#94a3b8; }
  .optimizer-action-row.applied .optimizer-action-bar { background:#34d399; box-shadow:0 0 10px rgba(52,211,153,.3); }
  .optimizer-action-row.failed .optimizer-action-bar { background:#fb7185; }
  .optimizer-action-row.skipped .optimizer-action-bar,.optimizer-action-row.already .optimizer-action-bar,.optimizer-action-row.unchanged .optimizer-action-bar { background:#eab308; }
  .optimizer-action-copy { display:grid; gap:4px; min-width:0; }
  .optimizer-action-copy strong { color:#e7edf5; font-size:10px; }
  .optimizer-action-copy p { margin:0; color:#8d9cb0; font-size:9px; line-height:1.8; }
  .optimizer-action-state { padding:4px 7px; border-radius:7px; color:#cbd5e1; background:rgba(255,255,255,.05); font-size:8px; white-space:nowrap; }
  .optimizer-action-row.applied .optimizer-action-state { color:#86efac; background:rgba(52,211,153,.09); }
  .optimizer-action-row.failed .optimizer-action-state { color:#fda4af; background:rgba(251,113,133,.09); }
  .optimizer-action-restore { justify-self:start; margin-top:4px; font-size:9px; }
  .optimizer-before-after { display:none; gap:7px; margin-top:4px; padding-top:11px; border-top:1px solid rgba(255,255,255,.07); }
  .optimizer-before-after.active { display:grid; }
  .optimizer-before-after-title { color:#dbe5f1; font-size:9px; font-weight:900; }
  .optimizer-delta-grid { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:7px; }
  .optimizer-delta-item { display:grid; gap:4px; min-width:0; padding:8px; border-radius:9px; border:1px solid rgba(255,255,255,.055); background:rgba(255,255,255,.025); }
  .optimizer-delta-item span { color:#8291a5; font-size:8px; }
  .optimizer-delta-item strong { color:#f4d779; font-size:9px; direction:ltr; font-variant-numeric:tabular-nums; white-space:nowrap; }
  .optimizer-empty { color:#77869a; border:1px dashed rgba(255,255,255,.12); border-radius:11px; padding:16px; text-align:center; font-size:9px; line-height:1.9; }
  @media(max-width:1050px) { .optimizer-overview-grid,.optimizer-detail-grid { grid-template-columns:1fr; } }
  @media(max-width:780px) {
    .optimizer-hero { padding:18px; }
    .optimizer-orbit { flex-basis:95px; width:95px; height:95px; }
    .optimizer-orbit-core { width:48px; height:48px; border-radius:15px; }
    .optimizer-orbit-core svg { width:24px; height:24px; }
    .optimizer-metrics-grid { grid-template-columns:repeat(2,minmax(0,1fr)); }
    .optimizer-route-row { grid-template-columns:minmax(95px,1fr) repeat(3,minmax(45px,auto)); gap:5px; padding:8px 6px; }
  }
  @media(max-width:560px) {
    .optimizer-orbit { display:none; }
    .optimizer-hero h2 { font-size:20px; }
    .optimizer-route-row { grid-template-columns:minmax(0,1fr) repeat(3,auto); }
    .optimizer-route-name small { font-size:7px; }
    .optimizer-signal-card { grid-template-columns:1fr 1fr; }
  }

</style>
</head>
<body>
  <div id="toast" class="toast"></div>
  <div class="custom-titlebar">
    <div class="titlebar-brand pywebview-drag-region"><img id="titlebarLogo" alt=""> NEXORA PRO</div>
    <div class="titlebar-drag-space pywebview-drag-region" aria-hidden="true"></div>
    <div class="window-actions">
      <button class="window-action minimize" title="کمینه‌سازی" aria-label="کمینه‌سازی" onclick="window.pywebview.api.minimize_window()">−</button>
      <button class="window-action maximize" id="maximizeWindowBtn" title="بزرگ‌نمایی" aria-label="بزرگ‌نمایی" onclick="toggleWindowMaximize()"><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="5" y="5" width="14" height="14" rx="1.5"/></svg></button>
      <button class="window-action close" title="مخفی‌سازی به سینی سیستم" aria-label="مخفی‌سازی به سینی سیستم" onclick="window.pywebview.api.close_window()">×</button>
    </div>
  </div>
  <aside class="sidebar" id="mainSidebar">
    <div class="brand">
      <img id="appLogo" class="logo-img" alt="Nexora Pro">
      <div>
        <div style="font-weight:900;font-size:15px;">Nexora Pro</div>
        <div style="font-size:11px;color:var(--muted);">Game DNS Hub</div>
      </div>
    </div>
    <button class="nav active" data-title="DNS بازی‌ها" onclick="openTab('games', this)">
      <span class="nav-icon nav-icon-games"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6.5 9.5h11a4 4 0 0 1 3.8 5.2l-.7 2.2a2.5 2.5 0 0 1-4.1 1.1L14.7 16h-5.4l-1.8 2a2.5 2.5 0 0 1-4.1-1.1l-.7-2.2a4 4 0 0 1 3.8-5.2Z"/><path d="M8 12v4M6 14h4M16.5 13.2h.01M18.5 15.4h.01"/></svg></span>
      <span>DNS بازی‌ها</span>
    </button>
    <button class="nav" data-title="بهینه‌سازی اینترنت" onclick="openTab('optimizer', this)">
      <span class="nav-icon nav-icon-optimizer"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 9a13 13 0 0 1 18 0M6.5 12.5a8 8 0 0 1 11 0M10 16a3 3 0 0 1 4 0M12 20h.01"/><path d="M18.5 3.5v4M16.5 5.5h4"/></svg></span>
      <span>بهینه‌سازی اینترنت</span>
    </button>
    <button class="nav" data-title="تنظیمات" onclick="openTab('settings', this)">
      <span class="nav-icon nav-icon-settings"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9.8 2.8h4.4l.65 2.1c.55.2 1.06.49 1.53.85l2.13-.58 2.2 3.8-1.55 1.55c.08.54.08 1.1 0 1.64l1.55 1.55-2.2 3.8-2.13-.58c-.47.36-.98.65-1.53.85l-.65 2.1H9.8l-.65-2.1a7.3 7.3 0 0 1-1.53-.85l-2.13.58-2.2-3.8 1.55-1.55a6.3 6.3 0 0 1 0-1.64L3.29 8.97l2.2-3.8 2.13.58c.47-.36.98-.65 1.53-.85l.65-2.1Z"/><circle cx="12" cy="11.3" r="2.8"/></svg></span>
      <span>تنظیمات</span>
    </button>
    <button class="nav" data-title="درباره برنامه" onclick="openTab('about', this)">
      <span class="nav-icon nav-icon-about"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 7.5h.01"/></svg></span>
      <span>درباره برنامه</span>
    </button>
  </aside>

  <section class="main">
    <div class="top">
      <div id="tabTitle" class="page-title-chip">DNS بازی‌ها</div>
      <div class="conn-badge" id="connBadge" data-state="checking">
        <span class="conn-dot"></span>
        <span id="connText">در حال بررسی</span>
      </div>
    </div>

    <div class="body">
      <div id="tab-games" class="page active">
        <div class="hero-banner">
          <div class="hero-backdrop" id="gameHeroBackdrop" aria-hidden="true"></div>
          <img id="gameHeroImg" alt="">
          <div class="hero-overlay">
            <div>
              <div class="hero-tag" id="gameHeroTag">VALVE SOURCE 2 · COMPETITIVE</div>
              <div class="hero-title" id="gameHeroTitle">Counter-Strike 2</div>
            </div>
            <div class="hero-meta-card">
              <div>تعداد سرورهای بازی: <b id="serverCount">CS2 : 8</b></div>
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

        <section class="connection-monitor" aria-live="polite">
          <div class="connection-monitor-heading">
            <div>
              <div class="connection-monitor-kicker">LIVE NETWORK MONITOR</div>
              <div class="connection-monitor-title">وضعیت لحظه‌ای اتصال</div>
              <div class="connection-monitor-subtitle">اتصال اینترنت، DNS فعال و کیفیت پاسخ شبکه</div>
            </div>
            <div class="connection-monitor-actions">
              <span class="connection-status-chip" id="connectionStatusChip" data-state="checking">
                <i></i><span id="connectionStatusChipText">در حال بررسی</span>
              </span>
              <button id="connectionRefreshBtn" class="connection-refresh-btn" onclick="requestConnectionRefresh()" title="تازه‌سازی وضعیت اتصال" aria-label="تازه‌سازی وضعیت اتصال">
                <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 7v5h-5M4 17v-5h5"/><path d="M5.6 9a7 7 0 0 1 11.6-2L20 12M4 12l2.8 5a7 7 0 0 0 11.6-2"/></svg>
              </button>
            </div>
          </div>
          <div class="connection-monitor-grid">
            <div class="connection-overview">
              <div class="connection-main-state">
                <span class="connection-state-symbol" id="connectionStateSymbol">
                  <svg viewBox="0 0 32 32" aria-hidden="true"><path d="M5 12.5a17 17 0 0 1 22 0M9.5 17a10.5 10.5 0 0 1 13 0M13.5 21.5a4 4 0 0 1 5 0"/><circle cx="16" cy="26" r="1.2"/></svg>
                </span>
                <div>
                  <strong id="connectionStatusTitle">در حال سنجش اتصال</strong>
                  <small id="connectionStatusDescription">در حال بررسی کارت شبکه و دسترسی اینترنت</small>
                </div>
              </div>
              <div class="connection-facts">
                <div><span>کارت شبکه</span><strong id="connectionAdapterName">—</strong></div>
                <div><span>سرعت لینک</span><strong id="connectionLinkSpeed">—</strong></div>
                <div><span>زمان پاسخ DNS</span><strong id="connectionPingValue">—</strong></div>
              </div>
              <div class="connection-dns-card">
                <span>DNS فعال ویندوز</span>
                <strong id="connectionDnsName">در حال شناسایی</strong>
                <small id="connectionDnsAddresses">—</small>
              </div>
            </div>
            <div class="connection-chart-panel">
              <div class="connection-chart-heading">
                <div><strong>نمودار کیفیت اتصال</strong><small id="connectionChartTarget">در انتظار سرور DNS فعال · تاریخچه زنده</small></div>
                <span id="connectionLastUpdated">در انتظار اولین نمونه</span>
              </div>
              <div class="connection-chart-wrap">
                <svg id="connectionHistoryChart" viewBox="0 0 800 160" preserveAspectRatio="none" role="img" aria-label="نمودار تاریخچه زمان پاسخ DNS">
                  <defs>
                    <linearGradient id="connectionAreaGradient" x1="0" y1="0" x2="0" y2="1">
                      <stop offset="0%" stop-color="#35d6a1" stop-opacity=".28"/>
                      <stop offset="100%" stop-color="#35d6a1" stop-opacity="0"/>
                    </linearGradient>
                    <linearGradient id="connectionLineGradient" x1="0" y1="0" x2="1" y2="0">
                      <stop offset="0%" stop-color="#35d6a1"/>
                      <stop offset="55%" stop-color="#55c9ef"/>
                      <stop offset="100%" stop-color="#e7c45e"/>
                    </linearGradient>
                  </defs>
                  <path class="connection-chart-grid" d="M12 30H788M12 75H788M12 120H788"/>
                  <path id="connectionChartArea" d="" fill="url(#connectionAreaGradient)"/>
                  <path id="connectionChartLine" d="" fill="none" stroke="url(#connectionLineGradient)" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>
                  <circle id="connectionChartLast" cx="12" cy="75" r="5" fill="#e7c45e" stroke="#101720" stroke-width="3"/>
                </svg>
                <div id="connectionChartEmpty" class="connection-chart-empty">پس از اولین سنجش، نمودار در این قسمت نمایش داده می‌شود</div>
              </div>
              <div class="connection-chart-foot">
                <span>پایدارتر: خط پایین‌تر</span>
                <span>زمان پاسخ DNS سرور فعال؛ نه پینگ مسیر واقعی بازی</span>
              </div>
            </div>
          </div>
        </section>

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
          <button id="resetDnsBtn" class="btn" onclick="resetDns()">بازنشانی تنظیمات DNS</button>
        </div>

        <div id="gameScanBar" class="scan-bar">
          <div style="display:flex;align-items:center;gap:12px;">
            <span class="radar"></span>
            <span>در حال بررسی کیفیت پاسخ سرورهای منتخب</span>
          </div>
          <span style="font-size:11px;color:var(--text);opacity:.85;">LIVE SCAN</span>
        </div>

        <div id="bestServerPanel" class="best-server-panel" aria-live="polite">
          <div class="best-server-copy">
            <strong>بهترین سرور پاسخ‌گو</strong>
            <span id="bestServerName">—</span>
            <small id="bestServerMetrics">—</small>
          </div>
          <button id="connectBestServerBtn" class="btn btn-gold" onclick="connectBestServer()">اتصال به بهترین سرور</button>
        </div>

        <div class="card">
          <table>
            <thead><tr><th>سرور</th><th>پینگ</th><th>جیتر</th><th>پکت‌لاس</th><th>اتصال</th></tr></thead>
            <tbody id="gameRows"><tr><td colspan="5" style="text-align:center;color:var(--muted);">یک بازی انتخاب کنید و اسکن را بزنید</td></tr></tbody>
          </table>
        </div>
      </div>

      <div id="tab-optimizer" class="page optimizer-page">
        <section class="card optimizer-hero">
          <div class="optimizer-hero-copy">
            <div class="optimizer-eyebrow">NEXORA NETWORK INTELLIGENCE · REAL DIAGNOSTICS</div>
            <h2>بهینه‌سازی اینترنت</h2>
            <p>سنجش اتصال، اجرای تنظیمات امن و متناسب با وضعیت ویندوز، سپس اندازه‌گیری مجدد برای بررسی نتیجه</p>
            <div class="optimizer-actions">
              <button id="internetOptimizerStartBtn" class="btn btn-gold" onclick="startInternetOptimization()">
                <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v3M12 18v3M3 12h3M18 12h3M5.6 5.6l2.1 2.1M16.3 16.3l2.1 2.1M18.4 5.6l-2.1 2.1M7.7 16.3l-2.1 2.1"/><circle cx="12" cy="12" r="5"/></svg>
                شروع تحلیل هوشمند
              </button>
              <button id="internetOptimizerCancelBtn" class="btn optimizer-cancel" onclick="cancelInternetOptimization()">توقف بررسی</button>
            </div>
          </div>
          <div class="optimizer-orbit" aria-hidden="true">
            <div class="optimizer-orbit-core"><svg viewBox="0 0 24 24"><path d="M3 8a14 14 0 0 1 18 0M6.5 11.5a8.5 8.5 0 0 1 11 0M10 15a3.5 3.5 0 0 1 4 0"/><path d="M12 19h.01"/></svg></div>
          </div>
          <div id="internetOptimizerProgressPanel" class="optimizer-progress-panel">
            <div class="optimizer-progress-head">
              <strong id="internetOptimizerPhase">در حال آماده‌سازی</strong>
              <span id="internetOptimizerProgressValue" class="optimizer-progress-value">0%</span>
            </div>
            <div class="optimizer-progress-track"><div id="internetOptimizerProgressFill" class="optimizer-progress-fill"></div></div>
            <div id="internetOptimizerProgressMessage" class="optimizer-progress-message">در حال آماده‌سازی سنجش و تنظیمات…</div>
          </div>
        </section>

        <div class="optimizer-overview-grid">
          <section class="optimizer-score-card">
            <div class="optimizer-score-ring" id="internetOptimizerScoreRing">
              <div class="optimizer-score-number" id="internetOptimizerScore">—</div>
            </div>
            <div class="optimizer-score-label">شاخص سلامت اتصال</div>
            <div class="optimizer-score-caption">بر اساس اندازه‌گیری‌های همین نشست؛ نه امتیاز تبلیغاتی یا سرعت تخمینی</div>
          </section>
          <section class="optimizer-summary-card">
            <div class="optimizer-summary-kicker">NETWORK HEALTH REPORT</div>
            <div id="internetOptimizerSummary" class="optimizer-summary-title">هنوز تحلیلی اجرا نشده است</div>
            <div id="internetOptimizerSummaryDetail" class="optimizer-summary-detail">پس از اجرا، تنظیمات اعمال‌شده و نتیجهٔ اندازه‌گیری مجدد نمایش داده می‌شود</div>
            <div id="internetOptimizerBeforeAfter" class="optimizer-before-after">
              <strong class="optimizer-before-after-title">مقایسه قبل و بعد از بهینه‌سازی</strong>
              <div id="internetOptimizerDeltaGrid" class="optimizer-delta-grid"></div>
            </div>
            <div class="optimizer-summary-foot">
              <span id="internetOptimizerQualityChip" class="optimizer-chip">در انتظار بررسی</span>
              <span id="internetOptimizerDurationChip" class="optimizer-chip">زمان تست: —</span>
            </div>
          </section>
        </div>

        <div class="optimizer-metrics-grid">
          <div class="optimizer-metric-card"><div class="optimizer-metric-label">تأخیر Gateway</div><div class="optimizer-metric-value" id="internetOptimizerGatewayMetric">—</div><div class="optimizer-metric-sub" id="internetOptimizerGatewaySub">مسیر محلی تا مودم / روتر</div></div>
          <div class="optimizer-metric-card"><div class="optimizer-metric-label">میانهٔ پینگ اینترنت</div><div class="optimizer-metric-value" id="internetOptimizerInternetMetric">—</div><div class="optimizer-metric-sub">میانهٔ مقصدهای عمومی پاسخ‌گو</div></div>
          <div class="optimizer-metric-card"><div class="optimizer-metric-label">Packet Loss مشاهده‌شده</div><div class="optimizer-metric-value" id="internetOptimizerLossMetric">—</div><div class="optimizer-metric-sub">میانهٔ مقصدهای قابل اندازه‌گیری</div></div>
          <div class="optimizer-metric-card"><div class="optimizer-metric-label">پاسخ DNS فعلی</div><div class="optimizer-metric-value" id="internetOptimizerDnsMetric">—</div><div class="optimizer-metric-sub">پرس‌وجوی واقعی UDP به Resolver</div></div>
        </div>

        <div class="optimizer-detail-grid">
          <section class="optimizer-panel">
            <div class="optimizer-panel-heading">
              <div><div class="optimizer-panel-title">تحلیل مسیر و مقصدها</div><div class="optimizer-panel-subtitle">مقایسهٔ Gateway با چند مقصد مستقل اینترنت؛ برای تشخیص محل افت کیفیت</div></div>
              <span class="optimizer-panel-mark">ROUTE TESTS</span>
            </div>
            <div id="internetOptimizerRouteList" class="optimizer-route-list">
              <div class="optimizer-empty">نتایج مسیر پس از شروع عملیات نمایش داده می‌شود</div>
            </div>
          </section>
          <section class="optimizer-panel">
            <div class="optimizer-panel-heading">
              <div><div class="optimizer-panel-title">وضعیت رابط شبکه</div><div class="optimizer-panel-subtitle">کیفیت سیگنال و شمارندهٔ خطاهای خود کارت شبکه</div></div>
              <span class="optimizer-panel-mark">LOCAL LINK</span>
            </div>
            <div class="optimizer-signal-card">
              <div class="optimizer-signal-item"><span>کارت شبکه</span><strong id="internetOptimizerAdapter">—</strong></div>
              <div class="optimizer-signal-item"><span>قدرت Wi‑Fi</span><strong id="internetOptimizerWifi">—</strong></div>
              <div class="optimizer-signal-item"><span>کانال بی‌سیم</span><strong id="internetOptimizerChannel">—</strong></div>
              <div class="optimizer-signal-item"><span>خطا / دورریزی حین تست</span><strong id="internetOptimizerAdapterErrors">—</strong></div>
              <div class="optimizer-signal-item"><span>دسترسی TCP به اینترنت</span><strong id="internetOptimizerTcpReachability">—</strong></div>
            </div>
          </section>
        </div>

        <div class="optimizer-detail-grid">
          <section class="optimizer-panel">
            <div class="optimizer-panel-heading">
              <div><div class="optimizer-panel-title">یافته‌های تشخیصی</div><div class="optimizer-panel-subtitle">هر مورد همراه با اندازه‌گیری و سطح اهمیت ثبت شده است</div></div>
              <span class="optimizer-panel-mark">FINDINGS</span>
            </div>
            <div id="internetOptimizerFindings" class="optimizer-findings">
              <div class="optimizer-empty">یافته‌های اولیه و نتیجهٔ سنجش پس از بهینه‌سازی در این بخش نمایش داده می‌شوند</div>
            </div>
          </section>
          <section class="optimizer-panel">
            <div class="optimizer-panel-heading">
              <div><div class="optimizer-panel-title">اقدامات اجراشده</div><div class="optimizer-panel-subtitle">تنظیمات ویندوز متناسب با نتیجه سنجش اعمال و دوباره بررسی می‌شوند</div></div>
              <span class="optimizer-panel-mark">AUTO OPTIMIZATION</span>
            </div>
            <div id="internetOptimizerActions" class="optimizer-action-list">
              <div class="optimizer-empty">پس از شروع، عملیات واقعی و نتیجهٔ هر تغییر در این بخش ثبت می‌شود</div>
            </div>
          </section>
        </div>
      </div>

      <div id="tab-settings" class="page">
        <div class="settings-shell">
          <div class="settings-heading">
            <div>
              <div class="settings-eyebrow">NEXORA CONTROL CENTER</div>
              <div class="settings-title">مرکز کنترل شبکه</div>
              <div class="settings-description">وضعیت اتصال را ببینید، مشکلات رایج را بررسی کنید و ابزارهای نگهداری شبکه را در دسترس داشته باشید</div>
            </div>
            <button class="btn refresh-network-btn" onclick="refreshNetworkInfo(false)">
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 7v5h-5M4 17v-5h5"/><path d="M5.6 9a7 7 0 0 1 11.6-2L20 12M4 12l2.8 5a7 7 0 0 0 11.6-2"/></svg>
              تازه‌سازی وضعیت
            </button>
          </div>

          <div class="network-status-hero">
            <div class="network-status-copy">
              <div class="network-status-kicker">وضعیت کارت شبکه</div>
              <h3 id="networkAdapterName">در حال دریافت اطلاعات…</h3>
              <p>اطلاعات از تنظیمات فعلی ویندوز خوانده می‌شود و تغییری در اتصال ایجاد نمی‌کند</p>
            </div>
            <div class="network-link-state" id="networkLinkState">
              <span class="network-state-dot"></span>
              <span id="networkLinkText">در حال بررسی</span>
            </div>
          </div>

          <div class="network-stats-grid">
            <div class="network-stat-card">
              <div class="network-stat-icon"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 8h18M5 8V5h14v3M5 8v11h14V8M8 12h8M8 15h5"/></svg></div>
              <div class="network-stat-label">سرعت اتصال</div>
              <div class="network-stat-value" id="networkLinkSpeed">—</div>
            </div>
            <div class="network-stat-card">
              <div class="network-stat-icon"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="8.5"/><path d="M3.8 12h16.4M12 3.5a13 13 0 0 1 0 17M12 3.5a13 13 0 0 0 0 17"/></svg></div>
              <div class="network-stat-label">آدرس IPv4</div>
              <div class="network-stat-value network-ltr" id="networkIPv4">—</div>
            </div>
            <div class="network-stat-card">
              <div class="network-stat-icon"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3 4 10h5v10h6V10h5l-8-7Z"/></svg></div>
              <div class="network-stat-label">دروازه پیش‌فرض</div>
              <div class="network-stat-value network-ltr" id="networkGateway">—</div>
            </div>
            <div class="network-stat-card">
              <div class="network-stat-icon"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M4 12h16M4 17h10"/><circle cx="18" cy="17" r="2"/></svg></div>
              <div class="network-stat-label">DNS فعلی</div>
              <div class="network-stat-value network-ltr" id="networkDns">—</div>
            </div>
          </div>

          <div class="settings-content-grid">
            <section class="card settings-panel">
              <div class="settings-panel-heading">
                <div>
                  <div class="settings-panel-title">ابزارهای سریع</div>
                  <div class="settings-panel-subtitle">عملیات کاربردی برای نگهداری اتصال ویندوز</div>
                </div>
                <span class="settings-panel-mark">TOOLS</span>
              </div>
              <div class="quick-tools-grid">
                <button id="flushDnsCacheBtn" class="quick-tool" onclick="flushDnsCache()">
                  <span class="quick-tool-icon"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M6 7l1 13h10l1-13M9 7V4h6v3M9 11v5M15 11v5"/></svg></span>
                  <strong>پاک‌سازی کش DNS</strong>
                  <small>حذف رکوردهای ذخیره‌شده DNS در ویندوز</small>
                </button>
                <button class="quick-tool" onclick="openWindowsNetworkSettings()">
                  <span class="quick-tool-icon"><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="4" width="18" height="13" rx="2"/><path d="M8 21h8M12 17v4M7 9h10M7 12h6"/></svg></span>
                  <strong>تنظیمات شبکه ویندوز</strong>
                  <small>باز کردن صفحه مدیریت اتصال در ویندوز</small>
                </button>
              </div>
              <div class="network-mac-row"><span>آدرس سخت‌افزاری کارت شبکه</span><strong class="network-ltr" id="networkMacAddress">—</strong></div>
            </section>

            <section class="card settings-panel diagnostics-panel">
              <div class="settings-panel-heading">
                <div>
                  <div class="settings-panel-title">عیب‌یابی اتصال</div>
                  <div class="settings-panel-subtitle">سنجش پاسخ چند مقصد عمومی با درخواست ICMP</div>
                </div>
                <button id="runDiagnosticsBtn" class="btn btn-gold diagnostics-start-btn" onclick="runNetworkDiagnostics()">شروع عیب‌یابی</button>
              </div>
              <div class="diagnostics-note">این تست کیفیت پاسخ به آدرس‌های مقصد را می‌سنجد؛ نتیجه آن لزوماً معادل پینگ سرور بازی نیست</div>
              <div class="diagnostics-summary" id="diagnosticsSummary">برای بررسی وضعیت، شروع عیب‌یابی را انتخاب کنید</div>
              <div class="diagnostics-results" id="diagnosticsResults">
                <div class="diagnostics-empty">نتایج تست پس از اجرا در این قسمت نمایش داده می‌شوند</div>
              </div>
            </section>
          </div>

          <section class="card settings-update-panel">
            <div class="settings-panel-heading">
              <div>
                <div class="settings-panel-title">به‌روزرسانی NEXORA PRO</div>
                <div class="settings-panel-subtitle">دریافت نسخه‌های جدید و اصلاحات امنیتی مستقیماً از داخل برنامه</div>
              </div>
              <span class="settings-panel-mark">APP UPDATE</span>
            </div>
            <div class="settings-update-content">
              <div class="settings-version-box">
                <div class="settings-label">نسخه نصب‌شده</div>
                <div class="settings-version" id="currentVersion">1.0.8</div>
              </div>
              <div class="update-card">
                <div class="update-icon">↻</div>
                <div class="update-copy">
                  <div class="update-title">بررسی نسخه جدید</div>
                  <div class="update-status" id="updateStatus">برای بررسی به‌روزرسانی، دکمه را انتخاب کنید</div>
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
          </section>
        </div>
      </div>
      <div id="tab-about" class="page">
        <div class="card card-pad about-card">
          <div class="about-brand"><img id="aboutLogo" alt="Nexora Pro"><div><div class="about-title">NEXORA PRO</div><div class="about-subtitle">GAME NETWORK COMPANION</div></div></div>
          <div class="about-version">نسخه <strong id="aboutVersion">1.0.8</strong></div>
          <p>نکسورا پرو ابزاری برای مدیریت تنظیمات DNS و سنجش پاسخ شبکه است</p>
          <div class="about-grid">
            <div class="stat-tile"><strong>مدیریت DNS</strong><span>تنظیم و بازنشانی DNS کارت شبکه</span></div>
            <div class="stat-tile"><strong>سنجش شبکه</strong><span>اندازه‌گیری پینگ، جیتر و packet loss</span></div>
            <div class="stat-tile"><strong>پشتیبانی بازی‌ها</strong><span>مدیریت پروفایل‌های شبکه برای بازی‌های منتخب</span></div>
          </div>
          <div class="about-note">نتایج سنجش ICMP لزوماً معادل مسیر واقعی ترافیک بازی نیستند</div>
        </div>
      </div>
    </div>
  </section>

<script>
  let gameKey = "cs2";
  let gamesMeta = {};
  let bestScannedServer = null;
  let gameArtworkLoads = {};
  let connectionPollTimer = null;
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
    if (id === "optimizer") loadInternetOptimizationState();
  }

  async function toggleWindowMaximize() {
    const button = document.getElementById("maximizeWindowBtn");
    try {
      const isMaximized = await window.pywebview.api.toggle_maximize();
      if (isMaximized) {
        button.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="8" y="4" width="12" height="12" rx="1.5"/><path d="M6 8H5.5A1.5 1.5 0 0 0 4 9.5v9A1.5 1.5 0 0 0 5.5 20h9a1.5 1.5 0 0 0 1.5-1.5V18"/></svg>';
        button.title = "بازگردانی اندازه";
        button.setAttribute("aria-label", "بازگردانی اندازه");
      } else {
        button.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="5" y="5" width="14" height="14" rx="1.5"/></svg>';
        button.title = "بزرگ‌نمایی";
        button.setAttribute("aria-label", "بزرگ‌نمایی");
      }
    } catch (error) {
      notify("تغییر اندازه پنجره انجام نشد", true);
    }
  }

  function toggleDrop(e) {
    e.stopPropagation();
    document.getElementById("gamesDrop").classList.toggle("open");
  }
  document.addEventListener("click", () => document.getElementById("gamesDrop").classList.remove("open"));

  async function loadGameArtwork(key) {
    const game = gamesMeta[key];
    if (!game) return "";
    if (game.art) return game.art;
    if (gameArtworkLoads[key]) return gameArtworkLoads[key];
    gameArtworkLoads[key] = (async () => {
      try {
        const art = await window.pywebview.api.game_art(key);
        if (!art) throw new Error("Artwork unavailable");
        game.art = art;
        const menuImage = document.querySelector('.game-item[data-key="' + key + '"] img');
        if (menuImage) menuImage.src = art;
        if (gameKey === key) {
          const hero = document.getElementById("gameHeroImg");
          const backdrop = document.getElementById("gameHeroBackdrop");
          hero.src = art;
          hero.style.opacity = "1";
          backdrop.style.backgroundImage = 'url("' + String(art).replace(/"/g, "%22") + '")';
        }
        return art;
      } catch (error) {
        try {
          const fallback = await window.pywebview.api.game_art_fallback(key);
          game.art = fallback;
          const menuImage = document.querySelector('.game-item[data-key="' + key + '"] img');
          if (menuImage) menuImage.src = fallback;
          if (gameKey === key) {
            const hero = document.getElementById("gameHeroImg");
            hero.src = fallback;
            hero.style.opacity = "1";
          }
          return fallback;
        } catch (_) {
          throw error;
        }
      } finally {
        delete gameArtworkLoads[key];
      }
    })();
    return gameArtworkLoads[key];
  }

  function applyGameHero(key) {
    const g = gamesMeta[key];
    if (!g) return;
    document.getElementById("selectedGameLabel").textContent = g.title;
    const hero = document.getElementById("gameHeroImg");
    const backdrop = document.getElementById("gameHeroBackdrop");
    const heroBanner = document.querySelector(".hero-banner");
    heroBanner.classList.toggle("valorant-mode", key === "valorant");
    const setArtwork = (src) => {
      hero.src = src;
      hero.style.opacity = "1";
      backdrop.style.backgroundImage = 'url("' + String(src).replace(/"/g, "%22") + '")';
    };
    hero.onerror = async () => {
      hero.onerror = null;
      try {
        const fallback = await window.pywebview.api.game_art_fallback(key);
        setArtwork(fallback);
      } catch (_) {
        hero.style.opacity = "1";
      }
    };
    if (g.art) setArtwork(g.art);
    else {
      hero.style.opacity = ".18";
      loadGameArtwork(key).catch(() => { hero.style.opacity = "1"; });
    }
    document.getElementById("gameHeroTag").textContent = g.tag;
    document.getElementById("gameHeroTitle").textContent = g.title;
    document.getElementById("serverCount").textContent = key.toUpperCase() + " : " + g.count;
    document.querySelectorAll(".game-item").forEach(i => i.classList.toggle("selected", i.dataset.key === key));
  }

  function clearBestServer() {
    bestScannedServer = null;
    const panel = document.getElementById("bestServerPanel");
    if (panel) panel.classList.remove("active");
  }

  function setBestServer(server) {
    if (!server || Number(server.loss) >= 100 || Number(server.avg) >= 999) {
      clearBestServer();
      return;
    }
    bestScannedServer = { ...server, gameKey };
    document.getElementById("bestServerName").textContent = server.name + " · " + server.primary;
    document.getElementById("bestServerMetrics").textContent =
      "Ping " + server.avg + " ms  |  Jitter " + server.jitter + " ms  |  Loss " + server.loss + "%";
    const button = document.getElementById("connectBestServerBtn");
    button.disabled = false;
    button.textContent = "اتصال به بهترین سرور";
    document.getElementById("bestServerPanel").classList.add("active");
  }

  function pickGame(key) {
    gameKey = key;
    clearBestServer();
    document.getElementById("gameRows").innerHTML =
      '<tr><td colspan="5" style="text-align:center;color:var(--muted);">برای این بازی دوباره اسکن را اجرا کنید</td></tr>';
    ["kpiBest", "kpiJitter", "kpiLoss"].forEach(id => {
      document.getElementById(id).textContent = "--";
    });
    applyGameHero(key);
    document.getElementById("gamesDrop").classList.remove("open");
  }

  async function initUI() {
    const st = await window.pywebview.api.state();
    document.getElementById("connText").textContent = "در حال سنجش اتصال…";
    // The default CS2 hero is already embedded in startup HTML; keep it cached without another bridge transfer.
    const defaultHero = document.getElementById("gameHeroImg").src;
    if (st.games && st.games.cs2 && defaultHero) st.games.cs2.art = defaultHero;
    // Logos and the default hero are already embedded in the HTML before the window appears.
    document.getElementById("aboutVersion").textContent = st.version || APP_VERSION;
    if (st.version) {
      document.getElementById("currentVersion").textContent = st.version;
      document.getElementById("updateStatus").textContent = "نسخه فعلی " + st.version + " نصب شده است";
    }

    gamesMeta = st.games || {};
    const menu = document.getElementById("gamesMenu");
    menu.innerHTML = "";
    Object.entries(gamesMeta).forEach(([key, g]) => {
      const btn = document.createElement("button");
      btn.className = "game-item" + (key === gameKey ? " selected" : "");
      btn.dataset.key = key;
      const img = document.createElement("img");
      img.alt = "";
      img.loading = "lazy";
      img.decoding = "async";
      img.onerror = async () => {
        img.onerror = null;
        img.src = await window.pywebview.api.game_art_fallback(key);
      };
      const label = document.createElement("span");
      label.textContent = g.title;
      const count = document.createElement("small");
      count.className = "game-item-count";
      count.textContent = g.count + " سرور";
      btn.append(img, label, count);
      btn.addEventListener("mouseenter", () => loadGameArtwork(key).catch(() => {}), { once: true });
      btn.addEventListener("focus", () => loadGameArtwork(key).catch(() => {}), { once: true });
      btn.onclick = () => pickGame(key);
      menu.appendChild(btn);
      if (g.art) img.src = g.art; // Other large artworks are fetched only after the user opens the game menu.
    });
    applyGameHero(gameKey);
    startConnectionMonitorUI();
    await window.pywebview.api.ui_ready();
  }

  function renderTable(targetId, rows, vip) {
    const tb = document.getElementById(targetId);
    const fragment = document.createDocumentFragment();
    rows.forEach((r, idx) => {
      const tr = document.createElement("tr");
      if (idx === 0) tr.className = "top-row";
      const tierBadge = vip ? "" : `<span class="tier-badge">${r.tier || "PRO"}</span>`;
      tr.innerHTML = `
        <td><b>${r.name}</b>${tierBadge}<br><small style="color:var(--muted)">${r.primary}</small></td>
        <td>${r.avg} ms</td><td>${r.jitter} ms</td><td>${r.loss}%</td>
        <td><button class="btn ${vip ? "btn-gold" : ""}" onclick="connectDns('${r.name}','${r.primary}','${r.secondary}')">اتصال</button></td>`;
      fragment.appendChild(tr);
    });
    tb.replaceChildren(fragment);

    if (!vip) {
      const best = rows.find(row =>
        Number(row.loss) < 100 && Number(row.avg) < 999 && Number(row.score) < 9999
      );
      setBestServer(best || null);
    }

    if (!vip) {
      const responsiveRows = rows.filter(row =>
        Number(row.loss) < 100 && Number(row.avg) < 999 && Number(row.score) < 9999
      );
      if (!responsiveRows.length) {
        document.getElementById("kpiBest").textContent = "--";
        document.getElementById("kpiJitter").textContent = "--";
        document.getElementById("kpiLoss").textContent = "--";
      } else {
        const bestPing = Math.min(...responsiveRows.map(row => Number(row.avg)));
        const avgJitter = (
          responsiveRows.reduce((total, row) => total + Number(row.jitter), 0) / responsiveRows.length
        ).toFixed(1);
        const minLoss = Math.min(...responsiveRows.map(row => Number(row.loss)));
        document.getElementById("kpiBest").textContent = bestPing + " ms";
        document.getElementById("kpiJitter").textContent = avgJitter + " ms";
        document.getElementById("kpiLoss").textContent = minLoss + "%";
      }
    }
  }

  function showScanBar(barId, active) {
    const bar = document.getElementById(barId);
    bar.classList.toggle("active", active);
    bar.style.display = active ? "flex" : "";
  }

  function nextFrame() {
    return new Promise(resolve => requestAnimationFrame(resolve));
  }

  async function scanGame() {
    const btn = document.getElementById("scanGameBtn");
    const gamePicker = document.querySelector(".games-trigger");
    const scannedGameKey = gameKey;
    btn.disabled = true;
    if (gamePicker) gamePicker.disabled = true;
    clearBestServer();
    showScanBar("gameScanBar", true);
    try {
      await nextFrame();
      const rows = await window.pywebview.api.scan_game(scannedGameKey);
      renderTable("gameRows", rows, false);
      if (bestScannedServer) notify("اسکن تمام شد؛ بهترین سرور پاسخ‌گو مشخص شد");
      else notify("اسکن کامل شد، اما هیچ سروری پاسخ‌گو نبود", true);
    } catch (e) {
      notify("خطا در اسکن سرورها؛ دوباره تلاش کنید", true);
    } finally {
      showScanBar("gameScanBar", false);
      btn.disabled = false;
      if (gamePicker) gamePicker.disabled = false;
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

  async function waitForPrivilegedDnsResult(requestId) {
    for (let attempt = 0; attempt < 160; attempt += 1) {
      await new Promise(resolve => setTimeout(resolve, 500));
      const result = await window.pywebview.api.get_privileged_dns_result(requestId);
      if (!result || !result.pending) return result || { ok: false, msg: "نتیجه عملیات DNS دریافت نشد" };
    }
    return { ok: false, pending: false, msg: "تأیید دسترسی مدیر بیش از حد طول کشید؛ دوباره تلاش کنید" };
  }

  async function connectDns(name, p, s) {
    try {
      let result = await window.pywebview.api.connect_dns(name, p, s);
      if (result.pending) {
        notify(result.msg || "در انتظار تأیید ویندوز…");
        result = await waitForPrivilegedDnsResult(result.request_id);
      }
      if (result.ok) document.getElementById("kpiActive").textContent = p;
      notify(result.msg, !result.ok);
      return !!result.ok;
    } catch (error) {
      notify("اتصال به سرور DNS انجام نشد؛ درخواست دسترسی مدیر را بررسی کنید", true);
      return false;
    }
  }

  async function connectBestServer() {
    const server = bestScannedServer;
    const button = document.getElementById("connectBestServerBtn");
    if (!server || server.gameKey !== gameKey) {
      notify("ابتدا سرورهای همین بازی را دوباره اسکن کنید", true);
      clearBestServer();
      return;
    }
    button.disabled = true;
    button.textContent = "در حال اتصال…";
    try {
      const connected = await connectDns(server.name, server.primary, server.secondary);
      button.textContent = connected ? "اتصال برقرار شد" : "تلاش دوباره";
    } finally {
      button.disabled = false;
    }
  }

  async function resetDns() {
    const button = document.getElementById("resetDnsBtn");
    if (button && button.disabled) return;
    if (button) { button.disabled = true; button.textContent = "در حال بازنشانی…"; }
    notify("در حال بازنشانی تنظیمات DNS…");
    try {
      let result = await window.pywebview.api.reset_dns();
      if (result.pending) {
        notify(result.msg || "در انتظار تأیید ویندوز…");
        result = await waitForPrivilegedDnsResult(result.request_id);
      }
      if (result.ok) {
        document.getElementById("kpiActive").textContent = "DHCP";
        window.pywebview.api.refresh_connection_status();
      }
      notify(result.msg, !result.ok);
    } catch (error) {
      notify("بازنشانی DNS انجام نشد؛ دسترسی مدیر ویندوز را بررسی کنید", true);
    } finally {
      if (button) { button.disabled = false; button.textContent = "بازنشانی تنظیمات DNS"; }
    }
  }

  let connectionChartAnimationFrame = 0;
  let connectionChartCurrentPoints = [];
  let connectionChartRenderSignature = "";

  function connectionChartPath(points) {
    if (!points.length) return "";
    const number = value => Number(value.toFixed(2));
    let path = "M " + number(points[0].x) + " " + number(points[0].y);
    for (let index = 0; index < points.length - 1; index += 1) {
      const previous = points[Math.max(0, index - 1)];
      const current = points[index];
      const next = points[index + 1];
      const afterNext = points[Math.min(points.length - 1, index + 2)];
      const control1X = current.x + (next.x - previous.x) / 6;
      const control1Y = current.y + (next.y - previous.y) / 6;
      const control2X = next.x - (afterNext.x - current.x) / 6;
      const control2Y = next.y - (afterNext.y - current.y) / 6;
      path += " C " + number(control1X) + " " + number(control1Y) +
        ", " + number(control2X) + " " + number(control2Y) +
        ", " + number(next.x) + " " + number(next.y);
    }
    return path;
  }

  function drawConnectionChart(points) {
    if (!points.length) return;
    const line = document.getElementById("connectionChartLine");
    const area = document.getElementById("connectionChartArea");
    const last = document.getElementById("connectionChartLast");
    const firstPoint = points[0];
    const lastPoint = points[points.length - 1];
    const path = connectionChartPath(points);
    line.setAttribute("d", path);
    area.setAttribute("d", path + " L " + lastPoint.x.toFixed(2) + " 145 L " +
      firstPoint.x.toFixed(2) + " 145 Z");
    last.setAttribute("cx", lastPoint.x.toFixed(2));
    last.setAttribute("cy", lastPoint.y.toFixed(2));
    last.style.display = "block";
  }

  function resampleConnectionPoints(points, count) {
    if (!points.length) return [];
    if (points.length === 1) return Array.from({length:count}, () => ({x:points[0].x,y:points[0].y}));
    return Array.from({length:count}, (_, index) => {
      const position = index * (points.length - 1) / Math.max(1, count - 1);
      const left = Math.floor(position);
      const right = Math.min(points.length - 1, left + 1);
      const amount = position - left;
      return {
        x: points[left].x + (points[right].x - points[left].x) * amount,
        y: points[left].y + (points[right].y - points[left].y) * amount
      };
    });
  }

  function animateConnectionChart(targetPoints) {
    if (connectionChartAnimationFrame) cancelAnimationFrame(connectionChartAnimationFrame);
    if (!connectionChartCurrentPoints.length || window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      connectionChartCurrentPoints = targetPoints.map(point => ({x:point.x,y:point.y}));
      drawConnectionChart(connectionChartCurrentPoints);
      connectionChartAnimationFrame = 0;
      return;
    }

    const startPoints = resampleConnectionPoints(connectionChartCurrentPoints, targetPoints.length);
    const startedAt = performance.now();
    const duration = 720;
    const drawFrame = now => {
      const progress = Math.min(1, (now - startedAt) / duration);
      const eased = 1 - Math.pow(1 - progress, 3);
      connectionChartCurrentPoints = targetPoints.map((point, index) => ({
        x: startPoints[index].x + (point.x - startPoints[index].x) * eased,
        y: startPoints[index].y + (point.y - startPoints[index].y) * eased
      }));
      drawConnectionChart(connectionChartCurrentPoints);
      if (progress < 1) {
        connectionChartAnimationFrame = requestAnimationFrame(drawFrame);
      } else {
        connectionChartAnimationFrame = 0;
        connectionChartCurrentPoints = targetPoints.map(point => ({x:point.x,y:point.y}));
      }
    };
    connectionChartAnimationFrame = requestAnimationFrame(drawFrame);
  }

  function renderConnectionChart(history) {
    const empty = document.getElementById("connectionChartEmpty");
    const samples = (Array.isArray(history) ? history : [])
      .filter(point => point && point.latency_ms !== null && point.latency_ms !== undefined &&
        Number.isFinite(Number(point.latency_ms)))
      .slice(-24);
    if (!samples.length) {
      if (connectionChartAnimationFrame) cancelAnimationFrame(connectionChartAnimationFrame);
      connectionChartAnimationFrame = 0;
      connectionChartCurrentPoints = [];
      connectionChartRenderSignature = "";
      document.getElementById("connectionChartLine").setAttribute("d", "");
      document.getElementById("connectionChartArea").setAttribute("d", "");
      document.getElementById("connectionChartLast").style.display = "none";
      empty.classList.remove("hidden");
      return;
    }

    const signature = samples.map(point =>
      String(point.timestamp || "") + ":" + String(point.latency_ms)
    ).join("|");
    if (signature === connectionChartRenderSignature) return;

    const maxLatency = Math.max(50, ...samples.map(point => Number(point.latency_ms)));
    const targetPoints = samples.map((point, index) => ({
      x: 12 + (index * 776 / Math.max(1, samples.length - 1)),
      y: 128 - (Math.min(maxLatency, Number(point.latency_ms)) / maxLatency) * 96
    }));
    connectionChartRenderSignature = signature;
    empty.classList.add("hidden");
    animateConnectionChart(targetPoints);
  }

  async function refreshConnectionMonitorUI() {
    try {
      const data = await window.pywebview.api.connection_status();
      const labels = {
        online: ["متصل به اینترنت", "اتصال اینترنت برقرار است"],
        local: ["شبکه محلی فعال", "به شبکه متصل هستید؛ دسترسی اینترنت تأیید نشد"],
        offline: ["قطع اتصال", "کارت شبکه یا مسیر اینترنت در دسترس نیست"],
        checking: ["در حال بررسی", "در حال دریافت اطلاعات اتصال از ویندوز"]
      };
      const state = labels[data.status] ? data.status : "checking";
      const label = labels[state];
      const chip = document.getElementById("connectionStatusChip");
      const symbol = document.getElementById("connectionStateSymbol");
      chip.dataset.state = state;
      document.getElementById("connectionStatusChipText").textContent = label[0];
      symbol.dataset.state = state;
      document.getElementById("connectionStatusTitle").textContent = label[0];
      document.getElementById("connectionStatusDescription").textContent = data.message || label[1];
      document.getElementById("connectionAdapterName").textContent = data.adapter || "—";
      document.getElementById("connectionLinkSpeed").textContent = data.link_speed || "—";
      document.getElementById("connectionPingValue").textContent =
        data.latency_ms === null || data.latency_ms === undefined ? "—" : Number(data.latency_ms).toFixed(1) + " ms";
      document.getElementById("connectionDnsName").textContent = data.dns_profile || "DNS شناسایی نشده";
      document.getElementById("connectionDnsAddresses").textContent = data.dns || "DNS فعلی دریافت نشد";
      document.getElementById("connectionChartTarget").textContent = data.probe_host
        ? "سرور DNS فعال · " + data.probe_host
        : "سرور DNS فعال شناسایی نشد";
      document.getElementById("connectionLastUpdated").textContent = data.updated_at
        ? new Date(Number(data.updated_at) * 1000).toLocaleTimeString()
        : "در انتظار اولین نمونه";

      const badge = document.getElementById("connBadge");
      badge.dataset.state = state;
      document.getElementById("connText").textContent =
        state === "online" ? "آنلاین · " + (data.adapter || "شبکه") :
        state === "local" ? "شبکه محلی · بدون تأیید اینترنت" :
        state === "offline" ? "آفلاین" : "در حال بررسی";
      if (document.getElementById("networkAdapterName")) {
        document.getElementById("networkAdapterName").textContent = data.adapter || "کارت شبکه";
        document.getElementById("networkLinkSpeed").textContent = data.link_speed || "نامشخص";
        document.getElementById("networkIPv4").textContent = data.ipv4 || "دریافت نشد";
        document.getElementById("networkGateway").textContent = data.gateway || "دریافت نشد";
        document.getElementById("networkDns").textContent = data.dns || "خودکار / نامشخص";
        document.getElementById("networkMacAddress").textContent = data.mac_address || "نامشخص";
        document.getElementById("networkLinkText").textContent = data.adapter_status === "Up" ? "متصل" : "غیرفعال";
        document.getElementById("networkLinkState").classList.toggle("offline", data.adapter_status !== "Up");
      }
      renderConnectionChart(data.history);
    } catch (error) {
      console.debug("Connection monitor is waiting for its first snapshot.", error);
    }
  }

  function startConnectionMonitorUI() {
    refreshConnectionMonitorUI();
    if (!connectionPollTimer) connectionPollTimer = setInterval(refreshConnectionMonitorUI, 1800);
  }

  async function requestConnectionRefresh() {
    const button = document.getElementById("connectionRefreshBtn");
    button.disabled = true;
    try {
      await window.pywebview.api.refresh_connection_status();
      await refreshConnectionMonitorUI();
      setTimeout(refreshConnectionMonitorUI, 1500);
    } catch (_) {
      notify("تازه‌سازی وضعیت اتصال ناموفق بود", true);
    } finally {
      setTimeout(() => { button.disabled = false; }, 1200);
    }
  }

  async function refreshNetworkInfo(silent = false) {
    const button = document.querySelector(".refresh-network-btn");
    if (button) button.disabled = true;
    try {
      const info = await window.pywebview.api.network_overview();
      if (!info || !info.ok) {
        if (!silent) notify((info && info.msg) || "اطلاعات شبکه دریافت نشد", true);
        document.getElementById("networkLinkText").textContent = "نامشخص";
        document.getElementById("networkLinkState").classList.add("offline");
        return;
      }
      document.getElementById("networkAdapterName").textContent = info.adapter || "کارت شبکه";
      document.getElementById("networkLinkSpeed").textContent = info.link_speed || "نامشخص";
      document.getElementById("networkIPv4").textContent = info.ipv4 || "دریافت نشد";
      document.getElementById("networkGateway").textContent = info.gateway || "دریافت نشد";
      document.getElementById("networkDns").textContent = info.dns || "خودکار / نامشخص";
      document.getElementById("networkMacAddress").textContent = info.mac_address || "نامشخص";
      document.getElementById("connText").textContent = info.adapter || "شبکه";
      const up = String(info.status || "").toLowerCase() === "up";
      document.getElementById("networkLinkText").textContent = up ? "متصل" : "غیرفعال";
      document.getElementById("networkLinkState").classList.toggle("offline", !up);
      if (!silent) notify("اطلاعات شبکه به‌روزرسانی شد");
    } catch (e) {
      if (!silent) notify("دریافت اطلاعات شبکه ناموفق بود", true);
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function flushDnsCache() {
    const button = document.getElementById("flushDnsCacheBtn");
    if (button && button.disabled) return;
    if (button) { button.disabled = true; button.classList.add("busy"); }
    notify("در حال پاک‌سازی کش DNS ویندوز…");
    try {
      let result = await window.pywebview.api.flush_dns_cache();
      if (result.pending) result = await waitForPrivilegedDnsResult(result.request_id);
      notify(result.msg, !result.ok);
    } catch (e) {
      notify("پاک‌سازی کش DNS انجام نشد؛ دسترسی مدیر ویندوز را بررسی کنید", true);
    } finally {
      if (button) { button.disabled = false; button.classList.remove("busy"); }
    }
  }

  async function openWindowsNetworkSettings() {
    try {
      const result = await window.pywebview.api.open_network_settings();
      if (!result.ok) notify(result.msg, true);
    } catch (e) {
      notify("باز کردن تنظیمات شبکه ویندوز ناموفق بود", true);
    }
  }

  async function runNetworkDiagnostics() {
    const button = document.getElementById("runDiagnosticsBtn");
    const summary = document.getElementById("diagnosticsSummary");
    const results = document.getElementById("diagnosticsResults");
    button.disabled = true;
    button.textContent = "در حال بررسی…";
    summary.textContent = "در حال سنجش پاسخ مقصدهای منتخب…";
    results.innerHTML = '<div class="diagnostics-empty">در حال اجرای تست‌های شبکه…</div>';
    try {
      const response = await window.pywebview.api.run_network_diagnostics();
      if (!response || !response.ok) {
        summary.textContent = (response && response.msg) || "اجرای عیب‌یابی ناموفق بود";
        return;
      }
      const rows = response.tests || [];
      const reachable = rows.filter(row => Number(row.loss) < 100);
      summary.textContent = reachable.length + " مقصد از " + rows.length + " مقصد پاسخ داده‌اند";
      results.innerHTML = "";
      rows.forEach(row => {
        const line = document.createElement("div");
        line.className = "diagnostics-row";
        const node = document.createElement("div");
        node.className = "diagnostics-node";
        const name = document.createElement("strong");
        name.textContent = row.name;
        const ip = document.createElement("small");
        ip.textContent = row.ip;
        node.append(name, ip);
        const latency = document.createElement("span");
        latency.className = "diagnostics-value";
        latency.textContent = Number(row.loss) >= 100 ? "بدون پاسخ" : Number(row.avg).toFixed(1) + " ms";
        const loss = document.createElement("span");
        loss.className = "diagnostics-loss";
        loss.textContent = "Packet loss: " + Number(row.loss) + "%";
        line.append(node, latency, loss);
        results.appendChild(line);
      });
      if (!rows.length) results.innerHTML = '<div class="diagnostics-empty">نتیجه‌ای دریافت نشد</div>';
    } catch (e) {
      summary.textContent = "اجرای عیب‌یابی ناموفق بود؛ دوباره تلاش کنید";
      results.innerHTML = '<div class="diagnostics-empty">ارتباط با بخش عیب‌یابی برقرار نشد</div>';
    } finally {
      button.disabled = false;
      button.textContent = "شروع عیب‌یابی";
    }
  }

  let internetOptimizerPollTimer = null;
  let internetOptimizerPollBusy = false;
  let internetOptimizerRenderedAt = null;

  function optimizerCleanText(value) {
    return String(value === null || value === undefined ? "" : value).trim().replace(/[.۔。]+$/u, "");
  }

  function optimizerText(value, suffix = "") {
    if (value === null || value === undefined || value === "") return "—";
    const number = Number(value);
    return Number.isFinite(number) ? number.toFixed(1) + suffix : "—";
  }

  function optimizerSetText(id, value) {
    const node = document.getElementById(id);
    if (node) node.textContent = value === null || value === undefined || value === "" ? "—" : optimizerCleanText(value);
  }

  function optimizerAppendStat(parent, value, label) {
    const item = document.createElement("div");
    item.className = "optimizer-route-stat";
    const strong = document.createElement("strong");
    strong.textContent = value;
    const small = document.createElement("small");
    small.textContent = optimizerCleanText(label);
    item.append(strong, small);
    parent.appendChild(item);
  }

  function optimizerMetricDisplay(value, suffix = "") {
    if (value === null || value === undefined || value === "") return "—";
    const n = Number(value);
    return Number.isFinite(n) ? (suffix === "" ? String(Math.round(n)) : n.toFixed(1) + suffix) : "—";
  }

  function renderOptimizerBeforeAfter(report) {
    const panel = document.getElementById("internetOptimizerBeforeAfter");
    const grid = document.getElementById("internetOptimizerDeltaGrid");
    if (!panel || !grid) return;
    grid.replaceChildren();
    const before = report.before_metrics || {};
    const after = report.after_metrics || {};
    if (!report.verification_completed || !report.after_metrics) {
      panel.classList.remove("active");
      return;
    }
    const items = [
      ["سلامت اتصال", before.score, after.score, ""],
      ["پینگ اینترنت", before.internet_ms, after.internet_ms, " ms"],
      ["Packet Loss", before.packet_loss_pct, after.packet_loss_pct, "%"],
      ["پاسخ DNS", before.dns_ms, after.dns_ms, " ms"]
    ];
    items.forEach(([label, oldValue, newValue, suffix]) => {
      const tile = document.createElement("div");
      tile.className = "optimizer-delta-item";
      const caption = document.createElement("span");
      caption.textContent = label;
      const values = document.createElement("strong");
      values.textContent = "قبل " + optimizerMetricDisplay(oldValue, suffix) + "  |  بعد " + optimizerMetricDisplay(newValue, suffix);
      tile.append(caption, values);
      grid.appendChild(tile);
    });
    panel.classList.add("active");
  }

  async function restoreAutomaticDns() {
    const button = document.getElementById("restoreOptimizerDnsBtn");
    if (button) button.disabled = true;
    try {
      const result = await window.pywebview.api.restore_optimizer_dns();
      if (!result || !result.ok) {
        notify(optimizerCleanText((result && result.msg) || "بازگردانی DNS انجام نشد"), true);
        return;
      }
      notify("تنظیم DNS قبلی بازگردانی شد");
      await startInternetOptimization();
    } catch (error) {
      notify("بازگردانی DNS قبلی ناموفق بود", true);
    } finally {
      if (button) button.disabled = false;
    }
  }

  function renderInternetOptimizerReport(report) {
    if (!report || !report.ok) return;
    const score = Math.max(0, Math.min(100, Number(report.score || 0)));
    document.getElementById("internetOptimizerScore").textContent = String(score);
    document.getElementById("internetOptimizerScoreRing").style.setProperty("--score", score + "%");
    optimizerSetText("internetOptimizerSummary", report.summary || "بهینه‌سازی و سنجش مجدد تکمیل شد");
    optimizerSetText("internetOptimizerSummaryDetail",
      report.optimization_summary || (report.findings && report.findings.length
        ? report.findings.map(item => optimizerCleanText(item.title)).join(" · ")
        : "وضعیت اتصال پس از اجرای تنظیمات دوباره اندازه‌گیری شد"));
    const qualityLabels = {
      good: ["پایدار", "good"],
      degraded: ["نیازمند بررسی", "warning"],
      poor: ["دارای اختلال", "critical"]
    };
    const quality = qualityLabels[report.quality] || ["نامشخص", ""];
    document.getElementById("internetOptimizerScoreRing").className = "optimizer-score-ring " + quality[1];
    const qualityChip = document.getElementById("internetOptimizerQualityChip");
    qualityChip.textContent = quality[0];
    qualityChip.className = "optimizer-chip " + quality[1];
    optimizerSetText("internetOptimizerDurationChip", "زمان تست: " + optimizerText(report.duration_sec, " ثانیه"));

    const gateway = report.gateway || {};
    optimizerSetText("internetOptimizerGatewayMetric", optimizerText(gateway.avg_ms, " ms"));
    const gatewaySub = gateway.status === "no_reply"
      ? "Gateway به ICMP پاسخ نداد"
      : gateway.status === "error" || gateway.status === "unavailable"
        ? "اندازه‌گیری Gateway ناموفق بود"
        : "Packet Loss: " + optimizerText(gateway.loss_pct, "%");
    optimizerSetText("internetOptimizerGatewaySub", gatewaySub);
    optimizerSetText("internetOptimizerInternetMetric", optimizerText(report.internet_median_ms, " ms"));
    optimizerSetText("internetOptimizerLossMetric", optimizerText(report.packet_loss_median_pct, "%"));
    const dnsRows = (report.dns_tests || []).filter(row => row.ok && row.rcode === 0);
    const dnsBest = dnsRows.length ? Math.min(...dnsRows.map(row => Number(row.latency_ms))) : null;
    optimizerSetText("internetOptimizerDnsMetric", optimizerText(dnsBest, " ms"));
    optimizerSetText("internetOptimizerAdapter", report.adapter || "نامشخص");

    const wifi = report.wifi || {};
    optimizerSetText("internetOptimizerWifi",
      wifi.signal_pct === null || wifi.signal_pct === undefined ? (wifi.is_wifi ? "دریافت نشد" : "کابلی / نامشخص") : Number(wifi.signal_pct) + "%");
    optimizerSetText("internetOptimizerChannel", wifi.channel ? String(wifi.channel) : "—");
    const adapterErrors = report.adapter_errors || {};
    const errorCount = adapterErrors.available
      ? Number(adapterErrors.rx_errors || 0) + Number(adapterErrors.tx_errors || 0)
      : null;
    const discardCount = adapterErrors.available
      ? Number(adapterErrors.rx_discards || 0) + Number(adapterErrors.tx_discards || 0)
      : null;
    optimizerSetText("internetOptimizerAdapterErrors",
      errorCount === null ? "پشتیبانی نشد" : errorCount + " / " + discardCount);
    const tcpChecks = Array.isArray(report.tcp_checks) ? report.tcp_checks : [];
    const tcpAttempts = tcpChecks.reduce((sum, item) => sum + Number(item.attempts || 0), 0);
    const tcpFailures = tcpChecks.reduce((sum, item) => sum + Number(item.failures || 0), 0);
    optimizerSetText("internetOptimizerTcpReachability",
      tcpAttempts ? (tcpAttempts - tcpFailures) + " از " + tcpAttempts + " تلاش" :
        (tcpChecks.length ? tcpChecks.filter(item => item.reachable).length + " از " + tcpChecks.length + " مقصد" : "سنجش نشد"));

    const routeList = document.getElementById("internetOptimizerRouteList");
    routeList.replaceChildren();
    const routes = [];
    if (report.gateway_ip) routes.push({name:"Gateway", ip:report.gateway_ip, metric:gateway});
    (report.internet || []).forEach(row => routes.push({name:row.name,ip:row.target,metric:row}));
    if (!routes.length) {
      const empty = document.createElement("div");
      empty.className = "optimizer-empty";
      empty.textContent = "مقصد قابل اندازه‌گیری دریافت نشد";
      routeList.appendChild(empty);
    } else {
      routes.forEach(route => {
        const metric = route.metric || {};
        const line = document.createElement("div");
        line.className = "optimizer-route-row";
        const name = document.createElement("div");
        name.className = "optimizer-route-name";
        const strong = document.createElement("strong");
        strong.textContent = route.name;
        const small = document.createElement("small");
        small.textContent = route.ip || "—";
        name.append(strong, small);
        line.appendChild(name);
        const metricUnavailable = metric.status === "no_reply" || metric.status === "error" || metric.status === "unavailable";
        optimizerAppendStat(line, metricUnavailable ? "—" : optimizerText(metric.avg_ms, " ms"), "میانگین");
        optimizerAppendStat(line, metricUnavailable ? "—" : optimizerText(metric.jitter_ms, " ms"), "Jitter");
        const lossValue = metric.status === "no_reply" ? "بدون پاسخ" :
          metric.status === "error" || metric.status === "unavailable" ? "ناموفق" :
          optimizerText(metric.loss_pct, "%");
        optimizerAppendStat(line, lossValue, metricUnavailable ? "وضعیت ICMP" : "Packet Loss");
        routeList.appendChild(line);
      });
    }

    const findings = document.getElementById("internetOptimizerFindings");
    findings.replaceChildren();
    (report.findings || []).forEach(item => {
      const row = document.createElement("div");
      row.className = "optimizer-finding " + String(item.severity || "info");
      const bar = document.createElement("span");
      bar.className = "optimizer-finding-bar";
      const copy = document.createElement("div");
      copy.className = "optimizer-finding-copy";
      const title = document.createElement("strong");
      title.textContent = optimizerCleanText(item.title || "یافتهٔ شبکه");
      const detail = document.createElement("p");
      detail.textContent = optimizerCleanText(item.detail || "");
      copy.append(title, detail);
      row.append(bar, copy);
      findings.appendChild(row);
    });
    if (!report.findings || !report.findings.length) {
      const empty = document.createElement("div");
      empty.className = "optimizer-empty";
      empty.textContent = "موردی برای نمایش وجود ندارد";
      findings.appendChild(empty);
    }

    const actionsPanel = document.getElementById("internetOptimizerActions");
    actionsPanel.replaceChildren();
    const actions = Array.isArray(report.optimization_actions) ? report.optimization_actions : [];
    const statusLabels = {
      applied: "اعمال شد",
      already: "از قبل فعال",
      unchanged: "بدون تغییر",
      skipped: "اجرا نشد",
      failed: "ناموفق"
    };
    actions.forEach(action => {
      const status = String(action.status || "info");
      const row = document.createElement("div");
      row.className = "optimizer-action-row " + status;
      const bar = document.createElement("span");
      bar.className = "optimizer-action-bar";
      const copy = document.createElement("div");
      copy.className = "optimizer-action-copy";
      const title = document.createElement("strong");
      title.textContent = optimizerCleanText(action.title || "عملیات شبکه");
      const detail = document.createElement("p");
      detail.textContent = optimizerCleanText(action.detail || "");
      const state = document.createElement("span");
      state.className = "optimizer-action-state";
      state.textContent = statusLabels[status] || "ثبت شد";
      copy.append(title, detail);
      row.append(bar, copy, state);
      actionsPanel.appendChild(row);
    });
    if (!actions.length) {
      const empty = document.createElement("div");
      empty.className = "optimizer-empty";
      empty.textContent = "هیچ تغییری روی تنظیمات ویندوز لازم نبود";
      actionsPanel.appendChild(empty);
    }
    if (report.dns_backup_available) {
      const restoreButton = document.createElement("button");
      restoreButton.id = "restoreOptimizerDnsBtn";
      restoreButton.className = "btn optimizer-action-restore";
      restoreButton.textContent = "بازگردانی DNS قبلی";
      restoreButton.onclick = restoreAutomaticDns;
      actionsPanel.appendChild(restoreButton);
    }

    renderOptimizerBeforeAfter(report);
    internetOptimizerRenderedAt = report.measured_at || Date.now();
  }

  async function pollInternetOptimization() {
    if (internetOptimizerPollBusy) return;
    internetOptimizerPollBusy = true;
    try {
      const state = await window.pywebview.api.get_internet_optimization_status();
      const panel = document.getElementById("internetOptimizerProgressPanel");
      const progress = Math.max(0, Math.min(100, Number(state.progress || 0)));
      const running = !!state.running;
      const hero = document.querySelector(".optimizer-hero");
      if (hero) hero.classList.toggle("optimizing", running);
      panel.classList.toggle("active", running || !!state.result || !!state.error || state.phase === "cancelled");
      document.getElementById("internetOptimizerProgressFill").style.width = progress + "%";
      optimizerSetText("internetOptimizerProgressValue", progress + "%");
      const phases = {
        starting: "در حال آماده‌سازی",
        adapter: "در حال شناسایی کارت شبکه",
        diagnosis: "در حال اندازه‌گیری مسیر اینترنت",
        local: "در حال بررسی کیفیت ارتباط محلی",
        reachability: "در حال سنجش دسترسی اینترنت",
        dns: "در حال سنجش DNS",
        optimizing: "در حال اعمال تنظیمات بهینه‌سازی",
        verifying: "در حال اندازه‌گیری مجدد اتصال",
        complete: "بهینه‌سازی تکمیل شد",
        failed: "اجرای بهینه‌سازی ناموفق بود",
        cancelled: "عملیات متوقف شد"
      };
      optimizerSetText("internetOptimizerPhase", phases[state.phase] || (running ? "در حال اجرای بهینه‌سازی" : "عملیات پایان یافت"));
      optimizerSetText("internetOptimizerProgressMessage", state.error || state.message || "در حال بررسی");
      document.getElementById("internetOptimizerStartBtn").disabled = running;
      document.getElementById("internetOptimizerCancelBtn").style.display = running ? "inline-flex" : "none";
      if (!running && state.result) renderInternetOptimizerReport(state.result);
      if (!running && internetOptimizerPollTimer) {
        clearInterval(internetOptimizerPollTimer);
        internetOptimizerPollTimer = null;
        if (state.result) notify("بهینه‌سازی و سنجش مجدد تکمیل شد");
        else if (state.error) notify(optimizerCleanText(state.error), true);
        else if (state.phase === "cancelled") notify("عملیات متوقف شد");
      }
    } catch (error) {
      console.debug("Internet optimizer status is temporarily unavailable.", error);
    } finally {
      internetOptimizerPollBusy = false;
    }
  }

  async function loadInternetOptimizationState() {
    await pollInternetOptimization();
  }

  async function startInternetOptimization() {
    const button = document.getElementById("internetOptimizerStartBtn");
    if (button.disabled) return;
    const hero = document.querySelector(".optimizer-hero");
    if (hero) hero.classList.add("optimizing");
    button.disabled = true;
    document.getElementById("internetOptimizerProgressPanel").classList.add("active");
    document.getElementById("internetOptimizerProgressFill").style.width = "1%";
    optimizerSetText("internetOptimizerProgressValue", "1%");
    optimizerSetText("internetOptimizerPhase", "در حال آماده‌سازی");
    optimizerSetText("internetOptimizerProgressMessage", "در حال سنجش مسیر و آماده‌سازی تنظیمات خودکار");
    try {
      const response = await window.pywebview.api.start_internet_optimization();
      if (!response || !response.ok) {
        button.disabled = false;
        if (hero) hero.classList.remove("optimizing");
        notify(optimizerCleanText((response && response.msg) || "شروع بهینه‌سازی ناموفق بود"), true);
        return;
      }
      if (internetOptimizerPollTimer) clearInterval(internetOptimizerPollTimer);
      internetOptimizerPollTimer = setInterval(pollInternetOptimization, 500);
      await pollInternetOptimization();
    } catch (error) {
      button.disabled = false;
      if (hero) hero.classList.remove("optimizing");
      notify("ارتباط با موتور بهینه‌سازی اینترنت برقرار نشد", true);
    }
  }

  async function cancelInternetOptimization() {
    try {
      const response = await window.pywebview.api.cancel_internet_optimization();
      if (!response || !response.ok) notify((response && response.msg) || "توقف تحلیل انجام نشد", true);
      else notify("درخواست توقف تحلیل ثبت شد");
    } catch (error) {
      notify("ارسال درخواست توقف تحلیل ناموفق بود", true);
    }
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
        if (silent) updateChecked = false;
        status.textContent = result.msg || "سرویس انتشار پاسخ معتبری نداد";
        if (!silent) notify(status.textContent, true);
        return;
      }
      if (result.is_update) {
        status.textContent = "نسخه جدید " + result.latest_version + " در دسترس است";
        downloadBtn.style.display = result.download_available ? "inline-block" : "none";
        if (!silent) notify("نسخه جدید Nexora Pro پیدا شد");
      } else {
        status.textContent = "برنامه به‌روز است · نسخه " + result.current_version;
        if (!silent) notify("آخرین نسخه نصب شده است");
      }
    } catch (e) {
      if (silent) updateChecked = false;
      const detail = (e && e.message) ? String(e.message).slice(0, 100) : "";
      status.textContent = detail ? ("پاسخ سرویس به‌روزرسانی دریافت نشد: " + detail) : "ارتباط با سرویس انتشار برقرار نشد؛ چند لحظه بعد دوباره تلاش کنید";
      if (!silent) notify("بررسی نسخه جدید ناموفق بود؛ جزئیات در بخش به‌روزرسانی نمایش داده شده است", true);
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
      updatePollTimer = setInterval(pollUpdateProgress, 700);
      pollUpdateProgress();
    } catch (e) {
      btn.disabled = false; notify("شروع دانلود به‌روزرسانی ناموفق بود", true);
    }
  }

  // pywebviewready can fire before this script attaches its listener on some WebView2 starts.
  // Retry the bridge from DOMContentLoaded/load as well, and guard against duplicate initialization.
  let nexoraUIBooted = false;
  let nexoraUIBooting = false;
  let nexoraUIBootstrapTimer = null;
  let nexoraUIBootstrapAttempts = 0;

  function scheduleNexoraUIBootstrap() {
    if (nexoraUIBooted || nexoraUIBooting || nexoraUIBootstrapTimer) return;
    const delay = Math.min(3000, 300 * Math.pow(1.65, Math.min(nexoraUIBootstrapAttempts, 6)));
    nexoraUIBootstrapTimer = setTimeout(() => {
      nexoraUIBootstrapTimer = null;
      bootNexoraUI();
    }, delay);
  }

  async function bootNexoraUI() {
    if (nexoraUIBooted || nexoraUIBooting) return;
    const api = window.pywebview && window.pywebview.api;
    if (!api || typeof api.state !== "function") {
      nexoraUIBootstrapAttempts += 1;
      scheduleNexoraUIBootstrap();
      return;
    }
    nexoraUIBooting = true;
    let retryNeeded = false;
    try {
      await initUI();
      nexoraUIBooted = true;
      if (nexoraUIBootstrapTimer) clearTimeout(nexoraUIBootstrapTimer);
      nexoraUIBootstrapTimer = null;
    } catch (error) {
      console.error("NEXORA UI initialization failed; it will retry with backoff.", error);
      const connText = document.getElementById("connText");
      if (connText) connText.textContent = "در حال بارگذاری دوباره…";
      nexoraUIBootstrapAttempts += 1;
      retryNeeded = true;
    } finally {
      nexoraUIBooting = false;
      if (retryNeeded) scheduleNexoraUIBootstrap();
    }
  }
  window.addEventListener("pywebviewready", bootNexoraUI);
  document.addEventListener("DOMContentLoaded", bootNexoraUI);
  window.addEventListener("load", bootNexoraUI);
  scheduleNexoraUIBootstrap();
</script>
</body>
</html>
"""


class Api:
    def __init__(self):
        self.window = None
        self.tray_icon = None
        self._is_maximized = False
        self._allow_exit = False
        self.adapter = "در حال شناسایی شبکه…"
        self._adapter_ready = threading.Event()
        self.logo = get_logo_data_uri()
        self._game_art_lock = threading.Lock()
        self.game_arts = {"cs2": get_game_art_uri("cs2")}
        self._connection_lock = threading.Lock()
        self._connection_stop = threading.Event()
        self._connection_refresh_requested = threading.Event()
        self._connection_state = {
            "ok": False, "status": "checking", "message": "در حال بررسی کارت شبکه و دسترسی اینترنت",
            "adapter": "در حال شناسایی شبکه…", "adapter_status": "Unknown",
            "link_speed": "", "ipv4": "", "gateway": "", "mac_address": "",
            "dns": "", "dns_profile": "در حال شناسایی DNS",
            "latency_ms": None, "probe_host": "", "probe_method": "",
            "updated_at": None, "history": [],
        }
        self._background_start_lock = threading.Lock()
        self._background_started = False
        self._background_threads = []
        self._tray_thread = None
        self._native_window_handle = None
        self._shutdown_lock = threading.Lock()
        self._shutdown_started = False
        self._internet_optimizer_lock = threading.Lock()
        self._internet_optimizer_cancel = threading.Event()
        self._internet_optimizer_thread = None
        self._internet_optimizer_state = {
            "running": False,
            "progress": 0,
            "phase": "idle",
            "message": "برای تحلیل کیفیت اتصال، بررسی هوشمند را شروع کنید",
            "result": None,
            "error": "",
            "updated_at": None,
        }
        logging.info("Application API and startup assets initialized in %.2fs", time.perf_counter() - APP_START_TIME)

    def start_background_services(self):
        """Start non-essential network discovery only after the first window is visible."""
        with self._background_start_lock:
            if self._background_started:
                return False
            self._background_started = True
        workers = (
            threading.Thread(target=self._detect_adapter, name="NexoraAdapterDetect", daemon=True),
            threading.Thread(target=self._connection_monitor_loop, name="NexoraConnectionMonitor", daemon=True),
        )
        self._background_threads.extend(workers)
        for worker in workers:
            worker.start()
        logging.info("Background network services started after window display")
        return True

    def ui_ready(self):
        """Mark the first UI render complete and ensure deferred services have started."""
        self.start_background_services()
        logging.info("Initial UI became ready after %.2fs", time.perf_counter() - APP_START_TIME)
        return True

    def _detect_adapter(self):
        try:
            self.adapter = get_adapter()
        except Exception:
            logging.exception("Network adapter detection failed")
            self.adapter = "Wi-Fi"
        finally:
            self._adapter_ready.set()

    def current_adapter(self):
        return {"ready": self._adapter_ready.is_set(), "adapter": self.adapter}

    def connection_status(self):
        """Return a fast copy of the latest background network sample."""
        with self._connection_lock:
            snapshot = dict(self._connection_state)
            snapshot["history"] = [dict(point) for point in self._connection_state.get("history", [])]
        return snapshot

    def refresh_connection_status(self):
        """Ask the background monitor to refresh adapter/DNS data immediately."""
        self._connection_refresh_requested.set()
        return {"ok": True, "msg": "تازه‌سازی وضعیت اتصال درخواست شد"}

    def _probe_dns_server(self, address: str, timeout: float = 1.25):
        """Measure response time from a configured DNS resolver using an actual UDP DNS query."""
        try:
            parsed = ipaddress.ip_address(address)
            family = socket.AF_INET6 if parsed.version == 6 else socket.AF_INET
            destination = (str(parsed), 53, 0, 0) if family == socket.AF_INET6 else (str(parsed), 53)
            transaction_id = secrets.randbits(16)
            qname = b"".join(bytes((len(label),)) + label for label in (b"example", b"com")) + b"\x00"
            query = struct.pack("!HHHHHH", transaction_id, 0x0100, 1, 0, 0, 0) + qname + struct.pack("!HH", 1, 1)
            with socket.socket(family, socket.SOCK_DGRAM) as client:
                client.settimeout(timeout)
                started = time.perf_counter()
                client.sendto(query, destination)
                response, _ = client.recvfrom(2048)
                elapsed = round((time.perf_counter() - started) * 1000, 1)
            if len(response) < 12:
                raise ValueError("DNS response is incomplete")
            response_id, flags = struct.unpack("!HH", response[:4])
            if response_id != transaction_id or not (flags & 0x8000):
                raise ValueError("DNS response does not match the request")
            return {"reachable": True, "latency_ms": elapsed, "method": "DNS/UDP", "host": str(parsed)}
        except (OSError, ValueError, struct.error):
            return {"reachable": False, "latency_ms": None, "method": "", "host": address}

    def _probe_external_connection(self, dns_value: str = ""):
        """Probe only resolvers configured on the active Windows adapter; never substitute a public DNS."""
        addresses = dns_resolver_addresses(dns_value)
        for address in addresses:
            probe = self._probe_dns_server(address)
            if probe.get("reachable"):
                return probe
        return {"reachable": False, "latency_ms": None, "method": "", "host": addresses[0] if addresses else ""}

    def _connection_monitor_loop(self):
        """Update cached adapter/DNS status off the UI thread every few seconds."""
        overview = {}
        last_overview = 0.0
        self._adapter_ready.wait(timeout=4.0)
        while not self._connection_stop.is_set():
            now = time.monotonic()
            refresh_requested = self._connection_refresh_requested.is_set()
            retry_interval = 8.0 if not overview.get("ok") else 24.0
            if refresh_requested or not overview or now - last_overview >= retry_interval:
                self._connection_refresh_requested.clear()
                try:
                    overview = self.network_overview()
                except Exception:
                    logging.exception("Background connection overview failed")
                    overview = {"ok": False}
                last_overview = time.monotonic()
            adapter_up = bool(overview.get("ok") and str(overview.get("status", "")).strip().lower() == "up" and overview.get("ipv4"))
            probe = {"reachable": False, "latency_ms": None, "method": "", "host": ""}
            if adapter_up:
                try:
                    probe = self._probe_external_connection(overview.get("dns", ""))
                except Exception:
                    logging.exception("Background DNS resolver probe failed")
                status = "online" if probe.get("reachable") else "local"
                if status == "online":
                    message = "سرور DNS فعال پاسخ‌گو است"
                elif probe.get("host"):
                    message = "به شبکه متصل هستید؛ سرور DNS فعال پاسخ نمی‌دهد"
                else:
                    message = "به شبکه متصل هستید؛ سرور DNS فعالی شناسایی نشد"
            elif overview.get("ok"):
                status, message = "offline", "کارت شبکه فعال یا آدرس شبکه معتبر نیست"
            else:
                status, message = "checking", "اطلاعات کارت شبکه هنوز از ویندوز دریافت نشده است"
            latency = probe.get("latency_ms")
            probe_method = probe.get("method", "")
            probe_host = probe.get("host", "") or ""
            timestamp = int(time.time())
            point = {"timestamp": timestamp, "latency_ms": latency, "status": status, "probe_host": probe_host}
            with self._connection_lock:
                previous_host = self._connection_state.get("probe_host", "")
                history = [] if previous_host != probe_host else list(self._connection_state.get("history", []))
                history.append(point)
                history = history[-24:]
                self._connection_state = {
                    "ok": bool(overview.get("ok")), "status": status, "message": message,
                    "adapter": overview.get("adapter") or self.adapter,
                    "adapter_status": overview.get("status", "Unknown"),
                    "link_speed": overview.get("link_speed", ""), "ipv4": overview.get("ipv4", ""),
                    "gateway": overview.get("gateway", ""), "mac_address": overview.get("mac_address", ""),
                    "dns": overview.get("dns", ""),
                    "dns_profile": overview.get("dns_profile") or identify_dns_profile(overview.get("dns", "")),
                    "latency_ms": latency, "probe_host": probe_host, "probe_method": probe_method,
                    "updated_at": timestamp, "history": history,
                }
            self._connection_stop.wait(3.0)

    def capture_native_window_handle(self, title="Nexora Pro"):
        """Cache the native top-level HWND so tray commands can close it on the UI thread."""
        if sys.platform != "win32":
            return False
        try:
            user32 = ctypes.windll.user32
            user32.FindWindowW.restype = ctypes.c_void_p
            user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
            handle = user32.FindWindowW(None, title)
            if handle:
                self._native_window_handle = handle
                logging.info("Captured Nexora native window handle")
                return True
        except Exception:
            logging.exception("Could not capture the Nexora native window handle")
        return False

    def _post_native_window_close(self):
        """Post WM_CLOSE; the WebView2 window then closes on its owning UI thread."""
        if sys.platform != "win32":
            if self.window:
                self.window.destroy()
                return True
            return False
        try:
            user32 = ctypes.windll.user32
            user32.FindWindowW.restype = ctypes.c_void_p
            user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
            user32.PostMessageW.restype = ctypes.c_bool
            user32.PostMessageW.argtypes = [
                ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t,
            ]
            handle = self._native_window_handle or user32.FindWindowW(None, "Nexora Pro")
            if not handle:
                logging.error("Tray Exit could not find the native Nexora window to close")
                return False
            posted = bool(user32.PostMessageW(handle, 0x0010, 0, 0))  # WM_CLOSE
            if posted:
                logging.info("Posted WM_CLOSE to the Nexora UI thread")
            else:
                logging.error("PostMessageW(WM_CLOSE) failed for the Nexora window")
            return posted
        except Exception:
            logging.exception("Could not post WM_CLOSE to the Nexora UI thread")
            return False

    def shutdown(self):
        """Idempotently stop background workers and release tray resources after the UI loop exits."""
        optimizer_cancel = getattr(self, "_internet_optimizer_cancel", None)
        if optimizer_cancel is not None:
            optimizer_cancel.set()
        with self._shutdown_lock:
            if self._shutdown_started:
                return False
            self._shutdown_started = True

        self._allow_exit = True
        self._connection_stop.set()
        self._connection_refresh_requested.set()

        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                logging.exception("Could not stop the system tray icon during shutdown")

        current = threading.current_thread()
        workers = list(self._background_threads)
        if self._tray_thread:
            workers.append(self._tray_thread)
        for worker in workers:
            if worker is current or not worker.is_alive():
                continue
            worker.join(timeout=0.75)
            if worker.is_alive():
                logging.warning("Worker %s did not stop before the shutdown timeout", worker.name)

        logging.info("Nexora shutdown completed; background workers were signalled to stop")
        return True

    def minimize_window(self):
        """Minimize to the Windows taskbar."""
        if self.window:
            self.window.minimize()
        return True

    def toggle_maximize(self):
        """Toggle normal Windows maximize/restore, not exclusive fullscreen."""
        if not self.window:
            return self._is_maximized
        self._is_maximized = not self._is_maximized
        if self._is_maximized:
            self.window.maximize()
        else:
            self.window.restore()
        return self._is_maximized

    def show_window(self):
        """Show the hidden window from the system tray."""
        if self.window:
            self.window.show()
            if self._is_maximized:
                self.window.maximize()
            else:
                self.window.restore()
        return True

    def close_window(self):
        """Hide to the system tray instead of terminating the application."""
        if self.window:
            self.window.hide()
        return True

    def handle_window_closing(self):
        """Route Alt+F4/native close to the tray; allow only an explicit tray exit."""
        if self._allow_exit:
            return True
        if self.window:
            self.window.hide()
        return False

    def exit_application(self):
        """Request full shutdown without calling WebView2 from the tray worker thread."""
        self._allow_exit = True
        if not self._post_native_window_close():
            # Keep the tray menu and background services available so Exit can be retried.
            self._allow_exit = False
            return False

        self._connection_stop.set()
        self._connection_refresh_requested.set()
        # The main thread stops and joins the tray worker in shutdown() after webview.start returns.
        return True

    def game_art_fallback(self, key):
        fallbacks = {
            "cs2": ("cs2.jpg", "cs2.svg"),
            "valorant": ("valorant.jpg", "valorant.svg"),
            "cod": ("cod.jpg", "cod.svg"),
        }
        path = find_asset_path(fallbacks.get(str(key), ()))
        return read_file_data_uri(path) if path else make_solid_png_uri(40, 46, 62)

    def state(self):
        games_meta = {
            k: {
                "title": v["title"],
                "tag": v["tag"],
                "count": len(v["servers"]),
            }
            for k, v in GAME_DNS.items()
        }
        # Artwork is served only when requested, not copied into the initial state payload.
        return {"adapter": self.adapter, "games": games_meta, "version": APP_VERSION}

    def game_art(self, key):
        """Load a single bundled hero only when the user requests that game."""
        game_key = str(key)
        if game_key not in GAME_DNS:
            return ""
        with self._game_art_lock:
            if game_key not in self.game_arts:
                self.game_arts[game_key] = get_game_art_uri(game_key)
            return self.game_arts.get(game_key, "")

    def network_overview(self):
        """Return read-only adapter, IPv4, gateway, DNS and link information from Windows."""
        try:
            safe_name = str(self.adapter or "").replace("'", "''")
            script = f"""
$ErrorActionPreference = 'SilentlyContinue'
$name = '{safe_name}'
$adapter = Get-NetAdapter -Name $name -ErrorAction SilentlyContinue
if (-not $adapter) {{
    $adapter = Get-NetAdapter | Where-Object {{$_.Status -eq 'Up'}} | Select-Object -First 1
}}
if (-not $adapter) {{
    [pscustomobject]@{{ ok = $false; msg = 'No network adapter found' }} | ConvertTo-Json -Compress
    exit 0
}}
$config = Get-NetIPConfiguration -InterfaceIndex $adapter.ifIndex -ErrorAction SilentlyContinue
$ipv4 = @($config.IPv4Address | ForEach-Object {{$_.IPAddress}} | Where-Object {{$_}})
$gateway = @($config.IPv4DefaultGateway | ForEach-Object {{$_.NextHop}} | Where-Object {{$_}})
$dns = @(Get-DnsClientServerAddress -InterfaceIndex $adapter.ifIndex -ErrorAction SilentlyContinue | ForEach-Object {{$_.ServerAddresses}} | Where-Object {{$_}} | Select-Object -Unique)
[pscustomobject]@{{
    ok = $true
    adapter = [string]$adapter.Name
    status = [string]$adapter.Status
    link_speed = [string]$adapter.LinkSpeed
    mac_address = [string]$adapter.MacAddress
    ipv4 = ($ipv4 -join ', ')
    gateway = ($gateway -join ', ')
    dns = ($dns -join ', ')
}} | ConvertTo-Json -Compress
"""
            result = run_hidden(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script], timeout=10)
            if result.returncode != 0 or not result.stdout.strip():
                return {"ok": False, "msg": "خواندن اطلاعات کارت شبکه از ویندوز ناموفق بود"}
            data = json.loads(result.stdout.strip())
            if data.get("ok"):
                self.adapter = data.get("adapter") or self.adapter
                data["dns_profile"] = identify_dns_profile(data.get("dns", ""))
            return data
        except Exception as exc:
            logging.exception("Network overview failed")
            return {"ok": False, "msg": f"خواندن اطلاعات شبکه ناموفق بود ({type(exc).__name__})"}

    def flush_dns_cache(self):
        """Flush the local Windows DNS resolver cache through the startup-authorized worker."""
        if sys.platform != "win32":
            return {"ok": False, "msg": "این ابزار فقط در ویندوز در دسترس است"}
        if is_admin():
            try:
                result = _execute_dns_action({"action": "flush"})
                if result.get("ok"):
                    self._connection_refresh_requested.set()
                return result
            except Exception as exc:
                logging.exception("DNS cache flush failed")
                return {"ok": False, "msg": f"پاک‌سازی کش DNS انجام نشد ({type(exc).__name__})"}
        return self._launch_privileged_dns_request({"action": "flush"})

    def open_network_settings(self):
        """Open the built-in Windows network status page."""
        if sys.platform != "win32":
            return {"ok": False, "msg": "این قابلیت فقط در ویندوز در دسترس است"}
        try:
            os.startfile("ms-settings:network-status")
            return {"ok": True, "msg": "تنظیمات شبکه ویندوز باز شد"}
        except Exception as exc:
            logging.exception("Could not open Windows network settings")
            return {"ok": False, "msg": f"باز کردن تنظیمات شبکه ناموفق بود ({type(exc).__name__})"}

    def run_network_diagnostics(self):
        """Measure ICMP response to public resolver IPs; this is not a game-server route test."""
        targets = [
            ("Cloudflare", "1.1.1.1"),
            ("Google DNS", "8.8.8.8"),
            ("Quad9", "9.9.9.9"),
        ]
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
                metrics = list(executor.map(lambda target: ping_ip(target[1], 4), targets))
            rows = [
                {"name": name, "ip": ip, **metric}
                for (name, ip), metric in zip(targets, metrics)
            ]
            return {"ok": True, "tests": rows}
        except Exception as exc:
            logging.exception("Network diagnostics failed")
            return {"ok": False, "msg": f"عیب‌یابی شبکه ناموفق بود ({type(exc).__name__})"}

    def _update_internet_optimizer_progress(self, update: dict):
        """Publish progress from the worker without calling JavaScript from a Python worker thread."""
        with self._internet_optimizer_lock:
            self._internet_optimizer_state.update({
                "phase": str(update.get("phase") or "working"),
                "progress": max(0, min(100, int(update.get("progress") or 0))),
                "message": str(update.get("message") or ""),
                "updated_at": int(time.time()),
            })

    def _run_internet_optimizer_worker(self):
        """Diagnose, apply only measured safe Windows fixes, then verify the real result."""
        try:
            def publish_scan_progress(update, start, span, phase):
                value = start + int(max(0, min(100, int(update.get("progress") or 0))) * span / 100)
                self._update_internet_optimizer_progress({
                    "phase": phase,
                    "progress": value,
                    "message": str(update.get("message") or ""),
                })

            self._update_internet_optimizer_progress({
                "phase": "adapter", "progress": 3,
                "message": "در حال شناسایی مسیر فعال اینترنت",
            })
            overview = self.network_overview()
            if not overview.get("ok"):
                raise RuntimeError(overview.get("msg") or "اطلاعات کارت شبکه دریافت نشد")

            first_engine = InternetOptimizer(
                command_runner=run_hidden,
                progress_callback=lambda update: publish_scan_progress(update, 7, 42, "diagnosis"),
                cancel_event=self._internet_optimizer_cancel,
            )
            initial = first_engine.diagnose(overview)
            if initial.get("cancelled") or self._internet_optimizer_cancel.is_set():
                with self._internet_optimizer_lock:
                    self._internet_optimizer_state.update({
                        "running": False, "progress": 100, "phase": "cancelled",
                        "message": "بررسی متوقف شد", "result": None, "error": "",
                        "updated_at": int(time.time()),
                    })
                return
            if not initial.get("ok"):
                raise RuntimeError(initial.get("msg") or "اندازه‌گیری اولیه شبکه ناموفق بود")

            def metric_snapshot(report):
                gateway = report.get("gateway") or {}
                dns_rows = [
                    row for row in (report.get("dns_tests") or [])
                    if row.get("ok") and row.get("rcode") == 0 and row.get("latency_ms") is not None
                ]
                dns_ms = min((float(row["latency_ms"]) for row in dns_rows), default=None)
                return {
                    "score": report.get("score"),
                    "gateway_ms": gateway.get("avg_ms"),
                    "internet_ms": report.get("internet_median_ms"),
                    "packet_loss_pct": report.get("packet_loss_median_pct"),
                    "dns_ms": round(dns_ms, 1) if dns_ms is not None else None,
                }

            before_metrics = metric_snapshot(initial)
            finding_ids = {str(item.get("id") or "") for item in (initial.get("findings") or [])}
            local_issue = bool(finding_ids & {"local_link_quality", "weak_wifi_signal", "adapter_errors"})
            dns_issue = "dns_resolver_slow" in finding_ids
            dns_profile = initial.get("dns_recommendation") or {}
            profile_id = str(dns_profile.get("profile_id") or "")
            is_wifi = bool((initial.get("wifi") or {}).get("is_wifi"))
            actions = []

            if self._internet_optimizer_cancel.is_set():
                with self._internet_optimizer_lock:
                    self._internet_optimizer_state.update({
                        "running": False, "progress": 100, "phase": "cancelled",
                        "message": "بررسی متوقف شد", "result": None, "error": "",
                        "updated_at": int(time.time()),
                    })
                return

            self._update_internet_optimizer_progress({
                "phase": "optimizing", "progress": 56,
                "message": "در حال اعمال تنظیمات امن و متناسب با نتیجه سنجش",
            })
            optimize_request = {
                "action": "optimize",
                "adapter": str(overview.get("adapter") or self.adapter or ""),
                "is_wifi": is_wifi,
                "fix_adapter_power": local_issue,
                "flush_dns": dns_issue,
                "repair_dns": bool(dns_issue and profile_id),
                "dns_profile_id": profile_id,
                "game_priority": True,
            }
            try:
                if is_admin():
                    optimize_result = _execute_dns_action(optimize_request)
                else:
                    optimize_result = self._launch_privileged_dns_request(optimize_request)
                returned_actions = (optimize_result or {}).get("actions") or []
                if isinstance(returned_actions, dict):
                    returned_actions = [returned_actions]
                if isinstance(returned_actions, list):
                    actions.extend(item for item in returned_actions if isinstance(item, dict))
                if not (optimize_result or {}).get("ok"):
                    actions.append({
                        "id": "windows_optimize",
                        "title": "تنظیمات بهینه‌سازی ویندوز",
                        "status": "failed",
                        "detail": str((optimize_result or {}).get("msg") or "اجرای تنظیمات ویندوز ناموفق بود"),
                    })
            except Exception as exc:
                logging.exception("Automatic network optimization request failed")
                actions.append({
                    "id": "windows_optimize",
                    "title": "تنظیمات بهینه‌سازی ویندوز",
                    "status": "failed",
                    "detail": f"اجرای تنظیمات ویندوز ناموفق بود ({type(exc).__name__})",
                })

            if dns_issue and not profile_id:
                actions.append({
                    "id": "dns",
                    "title": "DNS فعلی شبکه",
                    "status": "skipped",
                    "detail": "DNS مشکل داشت، اما هیچ جفت DNS جایگزین با پاسخ معتبر تأیید نشد؛ تنظیمات فعلی تغییر نکرد",
                })
            elif not dns_issue:
                actions.append({
                    "id": "dns",
                    "title": "DNS فعلی شبکه",
                    "status": "unchanged",
                    "detail": "پاسخ DNS فعلی مناسب است؛ تنظیمات بدون تغییر حفظ شد",
                })
            self._update_internet_optimizer_progress({
                "phase": "verifying", "progress": 63,
                "message": "در حال سنجش دوباره اتصال پس از اعمال تنظیمات",
            })
            refreshed_overview = self.network_overview()
            if not refreshed_overview.get("ok"):
                refreshed_overview = overview
            # Once Windows settings have been changed, finish the verification even if
            # the user cancels the initial scan; this records the actual final state.
            verify_engine = InternetOptimizer(
                command_runner=run_hidden,
                progress_callback=lambda update: publish_scan_progress(update, 64, 34, "verifying"),
                cancel_event=threading.Event(),
            )
            verified = verify_engine.diagnose(refreshed_overview)
            if verified.get("cancelled") or self._internet_optimizer_cancel.is_set():
                with self._internet_optimizer_lock:
                    self._internet_optimizer_state.update({
                        "running": False, "progress": 100, "phase": "cancelled",
                        "message": "بررسی متوقف شد", "result": None, "error": "",
                        "updated_at": int(time.time()),
                    })
                return
            if not verified.get("ok"):
                logging.warning("Post-optimization verification failed; preserving the initial measured report")
                result = initial
                result["verification_completed"] = False
                result["optimization_summary"] = "تنظیمات اجرا شدند، اما اندازه‌گیری مجدد تکمیل نشد"
                result["after_metrics"] = None
                actions.append({
                    "id": "verification",
                    "title": "سنجش مجدد اتصال",
                    "status": "failed",
                    "detail": str(verified.get("msg") or "اندازه‌گیری مجدد ناموفق بود"),
                })
            else:
                result = verified
                result["verification_completed"] = True
                result["after_metrics"] = metric_snapshot(verified)
                result["optimization_summary"] = "عملیات ویندوز اجرا شد و نتیجه اتصال دوباره اندازه‌گیری شد"

            result["before_metrics"] = before_metrics
            result["optimization_actions"] = actions
            result["optimization_attempted"] = True
            result["optimization_applied_count"] = sum(
                1 for item in actions if item.get("status") == "applied"
            )
            result["optimization_failed_count"] = sum(
                1 for item in actions if item.get("status") == "failed"
            )
            adapter_name = str(overview.get("adapter") or self.adapter or "")
            dns_backup_path = Path(USER_DATA_DIR) / "internet_optimizer_dns_backup.json"
            try:
                dns_backup = json.loads(dns_backup_path.read_text(encoding="utf-8")) if dns_backup_path.is_file() else {}
                persistent_dns_backup = isinstance(dns_backup.get("adapters"), dict) and isinstance(
                    dns_backup["adapters"].get(adapter_name), dict
                )
            except (OSError, ValueError, json.JSONDecodeError):
                persistent_dns_backup = False
            result["dns_backup_available"] = persistent_dns_backup
            result["initial_findings"] = initial.get("findings") or []
            result.pop("recommendations", None)
            result.pop("measurement_note", None)

            with self._internet_optimizer_lock:
                self._internet_optimizer_state.update({
                    "running": False,
                    "progress": 100,
                    "phase": "complete",
                    "message": result.get("optimization_summary") or "بهینه‌سازی و سنجش مجدد انجام شد",
                    "result": result,
                    "error": "",
                    "updated_at": int(time.time()),
                })
            self._connection_refresh_requested.set()
        except Exception as exc:
            logging.exception("Internet optimization analysis failed")
            with self._internet_optimizer_lock:
                self._internet_optimizer_state.update({
                    "running": False,
                    "phase": "failed",
                    "message": "اجرای بهینه‌سازی شبکه با خطا متوقف شد",
                    "error": f"{type(exc).__name__}: {exc}",
                    "updated_at": int(time.time()),
                })

    def start_internet_optimization(self):
        """Start the layered Internet diagnostic off the WebView/UI thread."""
        if sys.platform != "win32":
            return {"ok": False, "msg": "بهینه‌سازی اینترنت در حال حاضر فقط روی ویندوز در دسترس است"}
        if not self._adapter_ready.wait(timeout=3.0):
            return {"ok": False, "msg": "کارت شبکه هنوز شناسایی نشده است؛ چند لحظه بعد دوباره تلاش کنید"}
        with self._internet_optimizer_lock:
            if self._internet_optimizer_state.get("running"):
                return {"ok": False, "msg": "تحلیل شبکه از قبل در حال اجراست"}
            self._internet_optimizer_cancel.clear()
            self._internet_optimizer_state = {
                "running": True,
                "progress": 1,
                "phase": "starting",
                "message": "در حال آماده‌سازی تحلیل چندلایه شبکه…",
                "result": None,
                "error": "",
                "updated_at": int(time.time()),
            }
            worker = threading.Thread(
                target=self._run_internet_optimizer_worker,
                name="NexoraInternetOptimizer",
                daemon=True,
            )
            self._internet_optimizer_thread = worker
            self._background_threads.append(worker)
            worker.start()
        return {"ok": True, "started": True, "msg": "تحلیل هوشمند اینترنت آغاز شد"}

    def get_internet_optimization_status(self):
        """Return a detached snapshot of optimizer progress and the latest measured report."""
        with self._internet_optimizer_lock:
            return json.loads(json.dumps(self._internet_optimizer_state, ensure_ascii=False))

    def cancel_internet_optimization(self):
        """Ask the current diagnostic worker to stop between bounded network probes."""
        with self._internet_optimizer_lock:
            if not self._internet_optimizer_state.get("running"):
                return {"ok": False, "msg": "عملیاتی در حال اجرا نیست"}
            phase = str(self._internet_optimizer_state.get("phase") or "")
            if phase in ("optimizing", "verifying"):
                return {"ok": False, "msg": "تغییرات اعمال شده‌اند؛ سنجش نهایی برای ثبت نتیجه ادامه پیدا می‌کند"}
            self._internet_optimizer_cancel.set()
            self._internet_optimizer_state["message"] = "درخواست توقف ثبت شد"
        return {"ok": True, "msg": "درخواست توقف ثبت شد"}

    def restore_optimizer_dns(self):
        """Restore the adapter DNS settings captured before an automatic DNS repair."""
        if sys.platform != "win32":
            return {"ok": False, "msg": "بازگردانی DNS فقط در ویندوز در دسترس است"}
        if not self._adapter_ready.wait(timeout=2.5):
            return {"ok": False, "msg": "کارت شبکه هنوز شناسایی نشده است"}
        request = {"action": "restore_optimizer_dns", "adapter": self.adapter}
        restored = _execute_dns_action(request) if is_admin() else self._launch_privileged_dns_request(request)
        if restored.get("ok"):
            self._connection_refresh_requested.set()
        return restored

    @staticmethod
    def _is_certificate_verification_error(exc):
        """Identify TLS trust-chain failures, including URLError-wrapped SSL errors."""
        pending = [exc]
        seen = set()
        while pending:
            current = pending.pop()
            if current is None or id(current) in seen:
                continue
            seen.add(id(current))
            if isinstance(current, ssl.SSLCertVerificationError):
                return True
            for attribute in ("reason", "__cause__", "__context__"):
                nested = getattr(current, attribute, None)
                if isinstance(nested, BaseException):
                    pending.append(nested)
            message = str(current).lower()
            if any(marker in message for marker in (
                "certificate_verify_failed",
                "certificate verify failed",
                "unable to get issuer certificate",
                "self-signed certificate",
                "unknown ca",
            )):
                return True
        return False

    def _windows_schannel_curl(self):
        """Return the inbox Windows curl.exe only when it uses the Windows Schannel trust store."""
        if sys.platform != "win32":
            raise RuntimeError("مسیر جایگزین گواهی ویندوز فقط روی ویندوز در دسترس است")
        system_root = Path(os.environ.get("SystemRoot") or r"C:\Windows")
        candidates = [system_root / "System32" / "curl.exe"]
        if os.environ.get("PROCESSOR_ARCHITEW6432"):
            candidates.insert(0, system_root / "Sysnative" / "curl.exe")
        executable = next((path for path in candidates if path.is_file()), None)
        if executable is None:
            raise RuntimeError("ابزار امن curl ویندوز پیدا نشد؛ Windows 10/11 را به‌روزرسانی کنید")
        try:
            result = subprocess.run(
                [str(executable), "--version"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:
            raise RuntimeError(f"بررسی ابزار امن دانلود ویندوز ناموفق بود: {exc}") from exc
        version_text = (result.stdout + "\n" + result.stderr).lower()
        if result.returncode != 0 or "schannel" not in version_text:
            raise RuntimeError("curl ویندوز از مخزن گواهی Schannel استفاده نمی‌کند؛ برای امنیت دانلود از آن استفاده نشد")
        return str(executable)

    def _curl_update_headers(self, request):
        headers = []
        for name, value in request.header_items():
            if "\r" in str(name) or "\n" in str(name) or "\r" in str(value) or "\n" in str(value):
                raise ValueError("هدر درخواست به‌روزرسانی نامعتبر است")
            headers.extend(["--header", f"{name}: {value}"])
        return headers

    def _fetch_update_response_with_schannel(self, request, timeout, max_bytes):
        """Retry an HTTPS metadata request through Windows Schannel without weakening TLS checks."""
        if urllib.parse.urlparse(request.full_url).scheme.lower() != "https":
            raise ValueError("سرویس به‌روزرسانی فقط از HTTPS پشتیبانی می‌کند")
        curl = self._windows_schannel_curl()
        with tempfile.TemporaryDirectory(prefix="NexoraProUpdate-") as temp_dir:
            response_path = Path(temp_dir) / "response.bin"
            command = [
                curl, "--silent", "--show-error", "--fail", "--location",
                "--proto", "=https", "--proto-redir", "=https",
                "--connect-timeout", str(max(5, min(20, int(timeout)))),
                "--max-time", str(max(10, int(timeout))),
                "--max-filesize", str(int(max_bytes)),
                "--output", str(response_path),
                "--write-out", "%{url_effective}",
            ]
            command.extend(self._curl_update_headers(request))
            command.append(request.full_url)
            result = subprocess.run(
                command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=max(15, int(timeout) + 8),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "خطای نامشخص curl")[:260].strip()
                raise RuntimeError(f"اتصال امن ویندوز به سرور آپدیت ناموفق بود: {detail}")
            final_url = (result.stdout or "").strip()
            if not final_url.startswith("https://"):
                raise RuntimeError("مسیر نهایی دریافت اطلاعات به‌روزرسانی امن نیست")
            if not response_path.is_file():
                raise RuntimeError("پاسخ سرور به‌روزرسانی دریافت نشد")
            payload = response_path.read_bytes()
            if len(payload) > max_bytes:
                raise ValueError("پاسخ سرویس به‌روزرسانی بیش از حد بزرگ است")
            return final_url, payload

    def _download_update_with_schannel(self, url, headers, destination, total, version):
        """Stream a release asset using Windows Schannel after Python TLS trust fails."""
        if urllib.parse.urlparse(url).scheme.lower() != "https":
            raise ValueError("نشانی دانلود باید HTTPS باشد")
        curl = self._windows_schannel_curl()
        request = urllib.request.Request(url, headers=headers)
        command = [
            curl, "--silent", "--show-error", "--fail", "--location",
            "--retry", "2", "--retry-delay", "1", "--retry-connrefused",
            "--proto", "=https", "--proto-redir", "=https",
            "--connect-timeout", "20", "--max-time", "900",
            "--output", str(destination), "--write-out", "%{url_effective}",
        ]
        if total:
            command.extend(["--max-filesize", str(int(total))])
        command.extend(self._curl_update_headers(request))
        command.append(url)
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            while process.poll() is None:
                try:
                    downloaded = destination.stat().st_size
                except OSError:
                    downloaded = 0
                percent = min(94, int(downloaded * 94 / total)) if total else 0
                _set_update_progress(
                    state="downloading", percent=percent, downloaded=downloaded, total=total,
                    message="دانلود امن از طریق گواهی ویندوز…", version=version,
                )
                time.sleep(0.25)
            stdout, stderr = process.communicate(timeout=10)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass
            try:
                process.communicate(timeout=3)
            except Exception:
                pass
            raise
        if process.returncode != 0:
            detail = (stderr or stdout or "خطای نامشخص curl")[:260].strip()
            raise RuntimeError(f"دانلود امن ویندوز ناموفق بود: {detail}")
        final_url = (stdout or "").strip()
        if not final_url.startswith("https://"):
            raise RuntimeError("سرور دانلود به مسیر HTTPS امن منتقل نشد")
        if not destination.is_file():
            raise RuntimeError("فایل آپدیت از سرور دریافت نشد")
        downloaded = destination.stat().st_size
        if downloaded <= 0:
            raise RuntimeError("سرور فایل خالی برای آپدیت ارسال کرد")
        return downloaded

    def _fetch_update_response(self, url, headers=None, timeout=18, max_bytes=1024 * 1024):
        """Fetch update metadata with bounded retries and useful transport diagnostics."""
        request = urllib.request.Request(
            url,
            headers=headers or {"User-Agent": "NexoraPro-Updater/1.2.3", "Cache-Control": "no-cache"},
        )
        last_error = None
        for attempt in range(2):
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    final_url = response.geturl()
                    payload = response.read(max_bytes + 1)
                if len(payload) > max_bytes:
                    raise ValueError("پاسخ سرویس به‌روزرسانی بیش از حد بزرگ است")
                return final_url, payload
            except urllib.error.HTTPError as exc:
                last_error = exc
                if attempt == 0 and exc.code in (408, 425, 429, 500, 502, 503, 504):
                    logging.warning("Transient update HTTP error %s for %s; retrying", exc.code, url)
                    time.sleep(0.7)
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError) as exc:
                last_error = exc
                if self._is_certificate_verification_error(exc):
                    logging.warning("Python TLS trust validation failed for %s; retrying with Windows Schannel: %s", url, exc)
                    return self._fetch_update_response_with_schannel(request, timeout, max_bytes)
                if attempt == 0:
                    logging.warning("Update request failed for %s; retrying: %s", url, exc)
                    time.sleep(0.7)
                    continue
                raise
        raise RuntimeError(f"ارتباط با سرویس به‌روزرسانی برقرار نشد: {last_error}") from last_error

    def _latest_release_from_api(self):
        _, payload = self._fetch_update_response(
            GITHUB_RELEASES_API,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "NexoraPro-Updater/1.2.3",
                "X-GitHub-Api-Version": "2022-11-28",
                "Cache-Control": "no-cache",
            },
            timeout=18,
            max_bytes=1024 * 1024,
        )
        release = json.loads(payload.decode("utf-8-sig"))
        if not isinstance(release, dict) or release.get("draft") or release.get("prerelease"):
            raise ValueError("نسخه پایدار معتبری در مخزن پیدا نشد")
        return release

    def _latest_release_from_web(self):
        """Fallback to GitHub's public latest-release redirect when the REST API is unavailable."""
        latest_url = f"https://github.com/{GITHUB_REPO}/releases/latest"
        final_url, payload = self._fetch_update_response(
            latest_url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
                "Cache-Control": "no-cache",
            },
            timeout=18,
            max_bytes=512 * 1024,
        )
        page = payload.decode("utf-8", errors="replace")

        match = re.search(r"/releases/tag/([A-Za-z0-9._-]+)", final_url)
        if not match:
            match = re.search(r"/releases/tag/([A-Za-z0-9._-]+)", page)
        if not match:
            raise ValueError("نشانی آخرین نسخه از صفحه انتشار گیت‌هاب دریافت نشد")

        tag = urllib.parse.unquote(match.group(1))
        if not re.fullmatch(r"v?[0-9]+(?:\.[0-9]+){1,3}", tag, re.IGNORECASE):
            raise ValueError("برچسب نسخه دریافتی معتبر نیست")

        base = f"https://github.com/{GITHUB_REPO}/releases/download/{urllib.parse.quote(tag, safe='')}"
        assets = [
            {"name": name, "browser_download_url": f"{base}/{name}", "size": 0}
            for name in ("NexoraPro.exe", "NexoraPro.exe.sha256")
        ]
        return {
            "tag_name": tag,
            "draft": False,
            "prerelease": False,
            "html_url": final_url,
            "body": "",
            "assets": assets,
        }

    def _latest_release_from_version_mirror(self):
        """Last-resort version lookup through raw GitHub/CDN, validating the release checksum."""
        cache_buster = int(time.time() // 60)
        current = APP_VERSION.lstrip("vV")
        mirrors = (
            f"https://raw.githubusercontent.com/{GITHUB_REPO}/main/VERSION?t={cache_buster}",
            f"https://cdn.jsdelivr.net/gh/{GITHUB_REPO}@main/VERSION?t={cache_buster}",
        )
        errors = []
        for mirror_url in mirrors:
            try:
                _, version_bytes = self._fetch_update_response(
                    mirror_url,
                    headers={"User-Agent": "NexoraPro-Updater/1.2.3", "Cache-Control": "no-cache"},
                    timeout=16,
                    max_bytes=128,
                )
                version = version_bytes.decode("utf-8-sig").strip().lstrip("vV")
                if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", version):
                    raise ValueError("فایل نسخه در مسیر جایگزین معتبر نیست")
                tag = "v" + version
                base = f"https://github.com/{GITHUB_REPO}/releases/download/{urllib.parse.quote(tag, safe='')}"
                sha_url = f"{base}/NexoraPro.exe.sha256"
                _, sha_bytes = self._fetch_update_response(
                    sha_url,
                    headers={"User-Agent": "NexoraPro-Updater/1.2.3", "Cache-Control": "no-cache"},
                    timeout=18,
                    max_bytes=4096,
                )
                sha_text = sha_bytes.decode("utf-8-sig", errors="replace")
                digest_match = re.search(r"(?i)([a-f0-9]{64})", sha_text)
                if not digest_match:
                    raise ValueError("فایل SHA-256 نسخه منتشرشده معتبر نیست")
                return {
                    "tag_name": tag,
                    "draft": False,
                    "prerelease": False,
                    "html_url": f"https://github.com/{GITHUB_REPO}/releases/tag/{tag}",
                    "body": "",
                    "assets": [
                        {
                            "name": "NexoraPro.exe",
                            "browser_download_url": f"{base}/NexoraPro.exe",
                            "size": 0,
                            "digest": "sha256:" + digest_match.group(1).lower(),
                        },
                        {
                            "name": "NexoraPro.exe.sha256",
                            "browser_download_url": sha_url,
                            "size": len(sha_bytes),
                        },
                    ],
                }
            except Exception as exc:
                errors.append(f"{urllib.parse.urlparse(mirror_url).netloc}: {type(exc).__name__} {str(exc)[:100]}")
                logging.warning("Version mirror failed (%s): %s", mirror_url, exc)

        raise RuntimeError("مسیر جایگزین نسخه هم پاسخ نداد: " + " | ".join(errors))

    def _latest_release(self):
        sources = (
            ("GitHub API", self._latest_release_from_api),
            ("صفحه انتشار GitHub", self._latest_release_from_web),
            ("مسیر جایگزین نسخه", self._latest_release_from_version_mirror),
        )
        errors = []
        for source_name, source in sources:
            try:
                return source()
            except Exception as exc:
                detail = str(exc).strip().replace("\n", " ")[:120]
                errors.append(f"{source_name}: {type(exc).__name__}" + (f" ({detail})" if detail else ""))
                logging.warning("Update metadata source failed (%s): %s", source_name, exc)
        raise RuntimeError("دسترسی به سرویس انتشار ممکن نشد؛ " + "؛ ".join(errors))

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
            return {"ok": False, "msg": f"بررسی نسخه ناموفق بود ({type(exc).__name__}): {exc}"}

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
                _, sha_bytes = self._fetch_update_response(
                    sha_url, headers=headers, timeout=20, max_bytes=4096,
                )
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
            try:
                with urllib.request.urlopen(urllib.request.Request(app_url, headers=headers), timeout=90) as response:
                    if not total:
                        total = int(response.headers.get("Content-Length") or 0)
                        _set_update_progress(total=total, downloaded=0, state="downloading",
                                             message="در حال دانلود نسخه جدید…", version=version)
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
            except Exception as exc:
                if not self._is_certificate_verification_error(exc):
                    raise
                logging.warning("Python TLS trust validation failed for release asset; using Windows Schannel: %s", exc)
                try:
                    partial_path.unlink(missing_ok=True)
                except OSError:
                    pass
                digest_calc = hashlib.sha256()
                downloaded = self._download_update_with_schannel(
                    app_url, headers, partial_path, total, version,
                )
                # curl streams the file to disk, so rebuild the digest from the
                # completed file; the Python streaming hasher is not populated.
                with partial_path.open("rb") as downloaded_file:
                    for chunk in iter(lambda: downloaded_file.read(1024 * 1024), b""):
                        digest_calc.update(chunk)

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
# Launch the replaced onefile executable as a fresh PyInstaller instance.
$env:PYINSTALLER_RESET_ENVIRONMENT = '1'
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
                                 message=f"به‌روزرسانی انجام نشد: {exc}",
                                 version=UPDATE_PROGRESS.get("version", ""))

    def scan_game(self, key):
        servers = GAME_DNS.get(key, GAME_DNS["cs2"])["servers"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            rows = [{**s, **ping_ip(s["primary"], 3)} for s in ex.map(lambda x: x, servers)]
        rows.sort(key=lambda x: (int(x.get("loss", 100)) >= 100, float(x.get("score", 9999))))
        return rows

    def scan_vip(self):
        servers = VIP_SERVERS
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            rows = [{**s, **ping_ip(s["primary"], 3)} for s in ex.map(lambda x: x, servers)]
        rows.sort(key=lambda x: (int(x.get("loss", 100)) >= 100, float(x.get("score", 9999))))
        return rows

    def _launch_privileged_dns_request(self, request: dict):
        """Use the startup-authorized, PID-authenticated worker without prompting again."""
        if sys.platform != "win32":
            return {"ok": False, "msg": "ابزارهای مدیریتی DNS فقط در ویندوز در دسترس هستند"}
        if _DNS_WORKER_START_ERROR:
            return {"ok": False, "msg": _DNS_WORKER_START_ERROR}
        return _dns_pipe_exchange(request, timeout_ms=45000)

    def get_privileged_dns_result(self, request_id):
        """Poll the short-lived result written by the elevated DNS helper."""
        paths = _dns_request_files(str(request_id or ""))
        if not paths:
            return {"ok": False, "pending": False, "msg": "شناسه درخواست معتبر نیست"}
        request_path, result_path = paths
        if not result_path.is_file():
            try:
                request = json.loads(request_path.read_text(encoding="utf-8"))
                age = time.time() - float(request.get("created_at", 0))
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                return {"ok": False, "pending": False, "msg": "درخواست تغییر DNS پیدا نشد"}
            if age > 90:
                request_path.unlink(missing_ok=True)
                return {"ok": False, "pending": False, "msg": "درخواست دسترسی مدیر انجام نشد یا مهلت آن پایان یافت"}
            return {"ok": True, "pending": True}
        try:
            result = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            logging.exception("Could not read the elevated DNS result")
            result = {"ok": False, "msg": "نتیجه تغییر DNS قابل خواندن نیست"}
        for path in (request_path, result_path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logging.warning("Could not remove temporary DNS request file %s", path)
        if result.get("ok"):
            self._connection_refresh_requested.set()
        result["pending"] = False
        return result

    def connect_dns(self, name, primary, secondary):
        if not self._adapter_ready.wait(timeout=2.5):
            return {"ok": False, "msg": "کارت شبکه هنوز شناسایی نشده است؛ لحظه‌ای بعد دوباره تلاش کنید"}
        try:
            primary_ip = ipaddress.ip_address(str(primary).strip())
            secondary_ip = ipaddress.ip_address(str(secondary).strip())
        except ValueError:
            return {"ok": False, "msg": "نشانی DNS معتبر نیست"}
        if primary_ip.version != 4 or secondary_ip.version != 4:
            return {"ok": False, "msg": "در حال حاضر فقط نشانی DNS از نوع IPv4 پشتیبانی می‌شود"}
        request = {
            "action": "connect", "name": str(name or "سرور DNS")[:128],
            "adapter": self.adapter, "primary": str(primary_ip), "secondary": str(secondary_ip),
        }
        if not is_admin():
            return self._launch_privileged_dns_request(request)
        result = _execute_dns_action(request)
        if result.get("ok"):
            self._connection_refresh_requested.set()
        return result

    def reset_dns(self):
        if not self._adapter_ready.wait(timeout=2.5):
            return {"ok": False, "msg": "کارت شبکه هنوز شناسایی نشده است؛ لحظه‌ای بعد دوباره تلاش کنید"}
        request = {"action": "reset", "adapter": self.adapter}
        if not is_admin():
            return self._launch_privileged_dns_request(request)
        result = _execute_dns_action(request)
        if result.get("ok"):
            self._connection_refresh_requested.set()
        return result


_SINGLE_INSTANCE_HANDLE = None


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


def release_single_instance():
    """Close the process-wide mutex handle so a clean shutdown releases the single-instance lock."""
    global _SINGLE_INSTANCE_HANDLE
    handle = _SINGLE_INSTANCE_HANDLE
    _SINGLE_INSTANCE_HANDLE = None
    if not handle or sys.platform != "win32":
        return False
    try:
        ctypes.windll.kernel32.CloseHandle(handle)
        logging.info("Released the Nexora single-instance mutex")
        return True
    except Exception:
        logging.exception("Could not release the Nexora single-instance mutex")
        return False


def build_startup_html(api):
    """Inline first-screen assets and the installed version before WebView's JS bridge starts."""
    html = HTML_UI
    logo = api.logo or ""
    default_art = api.game_arts.get("cs2", "")
    replacements = {
        '<img id="titlebarLogo" alt="">':
            f'<img id="titlebarLogo" src="{logo}" alt="Nexora Pro" decoding="sync">',
        '<img id="appLogo" class="logo-img" alt="Nexora Pro">':
            f'<img id="appLogo" class="logo-img" src="{logo}" alt="Nexora Pro" decoding="sync">',
        '<img id="aboutLogo" alt="Nexora Pro">':
            f'<img id="aboutLogo" src="{logo}" alt="Nexora Pro" decoding="sync">',
        '<img id="gameHeroImg" alt="">':
            f'<img id="gameHeroImg" src="{default_art}" alt="Counter-Strike 2" decoding="sync" fetchpriority="high">',
    }
    for old, new in replacements.items():
        if old not in html:
            raise RuntimeError(f"Startup HTML placeholder is missing: {old}")
        html = html.replace(old, new, 1)
    html = re.sub(r'(id="currentVersion">)[^<]*', rf'\g<1>{APP_VERSION}', html, count=1)
    html = re.sub(r'(id="aboutVersion">)[^<]*', rf'\g<1>{APP_VERSION}', html, count=1)
    html = re.sub(
        r'(id="updateStatus">)[^<]*',
        rf'\g<1>نسخه فعلی {APP_VERSION} نصب شده است',
        html,
        count=1,
    )
    return html


def start_system_tray(api):
    """Create the Windows notification-area icon and its Show/Exit menu."""
    if sys.platform != "win32":
        return None
    try:
        from PIL import Image

        icon_path = find_asset_path(("nexora.ico",))
        if not icon_path:
            raise FileNotFoundError("Bundled Nexora tray icon was not found")
        tray_image = Image.open(icon_path).convert("RGBA")
        tray_image.thumbnail((64, 64), Image.Resampling.LANCZOS)
        menu = pystray.Menu(
            pystray.MenuItem("نمایش NEXORA PRO", lambda icon, item: api.show_window(), default=True),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("خروج کامل", lambda icon, item: api.exit_application()),
        )
        icon = pystray.Icon("NexoraPro", tray_image, "NEXORA PRO", menu=menu)
        api.tray_icon = icon
        tray_thread = threading.Thread(
            target=icon.run,
            name="NexoraSystemTray",
            daemon=True,
        )
        api._tray_thread = tray_thread
        tray_thread.start()
        logging.info("System tray worker started")
        return icon
    except Exception:
        logging.exception("Could not initialize the Windows system tray icon")
        return None


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--apply-dns-request":
        raise SystemExit(apply_privileged_dns_request(sys.argv[2]))
    if len(sys.argv) >= 4 and sys.argv[1] == "--dns-worker":
        raise SystemExit(run_privileged_dns_worker(sys.argv[2], sys.argv[3]))

    title = "Nexora Pro"
    if not acquire_single_instance(title):
        return

    # Ask for UAC once at startup, but keep the PyWebView/Edge WebView2 host unelevated.
    start_privileged_dns_worker()

    api = None
    try:
        init_db()
        api = Api()
        window = webview.create_window(
            title, html=build_startup_html(api), js_api=api,
            width=1360, height=900, min_size=(1080, 740),
            resizable=True, frameless=True, easy_drag=False,
        )
        api.window = window

        def on_window_shown():
            apply_windows_icon(title)
            api.capture_native_window_handle(title)
            api.start_background_services()
            if api.tray_icon is None:
                start_system_tray(api)
            logging.info("Main window became visible after %.2fs", time.perf_counter() - APP_START_TIME)

        window.events.shown += on_window_shown
        window.events.closing += api.handle_window_closing
        window.events.maximized += lambda: setattr(api, "_is_maximized", True)
        window.events.restored += lambda: setattr(api, "_is_maximized", False)
        webview.start(debug=False)
    finally:
        if api is not None:
            api.shutdown()
        release_single_instance()


if __name__ == "__main__":
    main()