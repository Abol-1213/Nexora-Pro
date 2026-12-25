import importlib.util
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("LOCALAPPDATA", tempfile.gettempdir())
sys.modules["webview"] = types.SimpleNamespace()
spec = importlib.util.spec_from_file_location("nexora_app", ROOT / "nexora_net_optimizer.py")
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)


class CoreTests(unittest.TestCase):
    def test_bool_parser(self):
        self.assertTrue(app._as_bool("true"))
        self.assertFalse(app._as_bool("false", True))
        self.assertTrue(app._as_bool(None, True))

    def test_version_comparison(self):
        self.assertGreater(app._version_tuple("v1.10.0"), app._version_tuple("1.9.9"))
        self.assertEqual(app._version_tuple("1.0"), (1, 0))

    def test_update_check_detects_new_release_and_checksum_asset(self):
        api = object.__new__(app.Api)
        release = {
            "tag_name": "v1.2.0",
            "draft": False,
            "prerelease": False,
            "assets": [{"name": "NexoraPro-Setup.exe"}, {"name": "NexoraPro-Setup.exe.sha256"}, {"name": "NexoraPro.exe"}, {"name": "NexoraPro.exe.sha256"}],
            "html_url": "https://github.com/Abol-1213/Nexora-Pro/releases/tag/v1.2.0",
        }
        with patch.object(app.Api, "_latest_release", return_value=release):
            result = api.check_for_updates()
        self.assertTrue(result["ok"])
        self.assertTrue(result["is_update"])
        self.assertTrue(result["download_available"])
        self.assertTrue(result["installer_available"])
        self.assertEqual(result["latest_version"], "1.2.0")

    def test_legacy_database_is_copied_to_user_data_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base_dir = Path(temp_dir) / "old_portable"
            user_dir = Path(temp_dir) / "LocalAppData" / "NexoraPro"
            base_dir.mkdir()
            legacy_db = base_dir / "nexora_users.db"
            import sqlite3
            conn = sqlite3.connect(legacy_db)
            conn.execute("CREATE TABLE users (email TEXT, is_vip INTEGER)")
            conn.execute("INSERT INTO users VALUES (?, ?)", ("keep@example.com", 1))
            conn.commit()
            conn.close()

            new_path = Path(app._resolve_database_path(str(base_dir), str(user_dir)))
            self.assertTrue(new_path.exists())
            conn = sqlite3.connect(new_path)
            row = conn.execute("SELECT email, is_vip FROM users").fetchone()
            conn.close()
            self.assertEqual(row, ("keep@example.com", 1))

    def test_update_controls_live_only_inside_settings_tab(self):
        html = app.HTML_UI
        settings_pos = html.index('<div id="tab-settings"')
        games_pos = html.index('<div id="tab-games"')
        update_pos = html.index('id="checkUpdateBtn"')
        download_pos = html.index('id="downloadUpdateBtn"')
        self.assertGreater(settings_pos, games_pos)
        self.assertGreater(update_pos, settings_pos)
        self.assertGreater(download_pos, settings_pos)
        self.assertNotIn('id="checkUpdateBtn"', html[games_pos:settings_pos])

    def test_game_art_mapping_prefers_bundled_svg_covers(self):
        import inspect
        art_function = inspect.getsource(app.get_game_art_uri)
        for key in ("cs2.svg", "valorant.svg", "cod.svg", "general.svg"):
            self.assertIn(key, art_function)

    def test_smtp_465_uses_implicit_ssl(self):
        smtp = MagicMock()
        smtp.__enter__.return_value = smtp
        config = {"host": "smtp.example.com", "port": 465, "username": "user", "password": "pass", "sender": "user@example.com", "use_tls": True}
        with patch.object(app, "load_smtp_config", return_value=(config, None)), \
             patch.object(app.smtplib, "SMTP_SSL", return_value=smtp) as smtp_ssl, \
             patch.object(app.smtplib, "SMTP") as smtp_plain:
            ok, _ = app.send_otp_email("target@example.com", "123456")
        self.assertTrue(ok)
        smtp_ssl.assert_called_once()
        smtp_plain.assert_not_called()

    def test_smtp_587_uses_starttls(self):
        smtp = MagicMock()
        smtp.__enter__.return_value = smtp
        config = {"host": "smtp.example.com", "port": 587, "username": "user", "password": "pass", "sender": "user@example.com", "use_tls": True}
        with patch.object(app, "load_smtp_config", return_value=(config, None)), \
             patch.object(app.smtplib, "SMTP", return_value=smtp) as smtp_plain, \
             patch.object(app.smtplib, "SMTP_SSL") as smtp_ssl:
            ok, _ = app.send_otp_email("target@example.com", "123456")
        self.assertTrue(ok)
        smtp_plain.assert_called_once()
        smtp.starttls.assert_called_once()
        smtp_ssl.assert_not_called()

    def test_existing_database_migration_preserves_user_rows(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "legacy.db"
            import sqlite3
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT UNIQUE NOT NULL, pass_hash TEXT NOT NULL, salt TEXT NOT NULL, verified INTEGER DEFAULT 0, otp_code TEXT, otp_expires REAL DEFAULT 0, is_vip INTEGER DEFAULT 0)")
            conn.execute("INSERT INTO users (email, pass_hash, salt, verified, is_vip) VALUES (?, ?, ?, 1, 1)", ("legacy@example.com", "hash", "salt"))
            conn.commit()
            conn.close()
            app.DB_PATH = str(db_path)
            app.init_db()
            conn = sqlite3.connect(db_path)
            row = conn.execute("SELECT email, verified, is_vip, otp_attempts, otp_last_sent FROM users").fetchone()
            conn.close()
            self.assertEqual(row[:3], ("legacy@example.com", 1, 1))
            self.assertEqual(row[3:], (0, 0.0))

    def test_otp_requires_verification_for_login(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            app.DB_PATH = str(Path(temp_dir) / "users.db")
            app.init_db()
            api = object.__new__(app.Api)
            issued = []
            with patch.object(app, "send_otp_email", side_effect=lambda email, code: (issued.append(code) is None, "sent")):
                result = api.signup("tester@example.com", "correct-horse")
            self.assertTrue(result["ok"])
            self.assertFalse(api.login("tester@example.com", "correct-horse")["ok"])
            verified = api.verify_otp("tester@example.com", issued[0])
            self.assertTrue(verified["ok"])
            self.assertTrue(api.login("tester@example.com", "correct-horse")["ok"])

    def test_otp_attempt_limit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            app.DB_PATH = str(Path(temp_dir) / "users.db")
            app.init_db()
            api = object.__new__(app.Api)
            issued = []
            with patch.object(app, "send_otp_email", side_effect=lambda email, code: (issued.append(code) is None, "sent")):
                api.signup("tester2@example.com", "correct-horse")
            for _ in range(5):
                self.assertFalse(api.verify_otp("tester2@example.com", "000000")["ok"])
            limited = api.verify_otp("tester2@example.com", issued[0])
            self.assertFalse(limited["ok"])
            self.assertIn("تعداد تلاش", limited["msg"])


if __name__ == "__main__":
    unittest.main()
