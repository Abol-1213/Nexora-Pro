import importlib.util
import inspect
import ctypes
import json
import os
import sys
import time
import tempfile
import threading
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
        self.assertEqual(app.APP_VERSION, (ROOT / "VERSION").read_text(encoding="utf-8").strip())

    def test_update_check_detects_new_release_and_checksum_asset(self):
        api = object.__new__(app.Api)
        release = {
            "tag_name": "v1.5.1",
            "draft": False,
            "prerelease": False,
            "assets": [{"name": "NexoraPro-Setup.exe"}, {"name": "NexoraPro-Setup.exe.sha256"}, {"name": "NexoraPro.exe"}, {"name": "NexoraPro.exe.sha256"}],
            "html_url": "https://github.com/Abol-1213/Nexora-Pro/releases/tag/v1.5.1",
        }
        with patch.object(app.Api, "_latest_release", return_value=release):
            result = api.check_for_updates()
        self.assertTrue(result["ok"])
        self.assertTrue(result["is_update"])
        self.assertTrue(result["download_available"])
        self.assertFalse(result["installer_available"])
        self.assertEqual(result["latest_version"], "1.5.1")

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

    def test_auto_updater_restarts_onefile_app_with_fresh_environment(self):
        import inspect
        updater_source = inspect.getsource(app.Api._download_update_worker)
        self.assertIn("$env:PYINSTALLER_RESET_ENVIRONMENT = '1'", updater_source)

    def test_game_art_is_local_only_and_never_waits_for_remote_hosts(self):
        import inspect
        art_function = inspect.getsource(app.get_game_art_uri)
        self.assertIn("cs2.jpg", art_function)
        self.assertIn("valorant.jpg", art_function)
        self.assertIn("cs2.svg", art_function)
        self.assertIn("valorant.svg", art_function)
        self.assertLess(art_function.index('"cs2.jpg"'), art_function.index('"cs2.svg"'))
        self.assertNotIn("https://", art_function)
        self.assertNotIn("urlopen", art_function)

    def test_toasts_render_below_the_custom_titlebar_and_above_app_content(self):
        html = app.HTML_UI
        toast_start = html.index("  .toast {")
        toast_end = html.index("  .toast.show", toast_start)
        toast_css = html[toast_start:toast_end]
        self.assertIn("top: 54px", toast_css)
        self.assertIn("z-index: 1201", toast_css)
        self.assertIn("max-width: calc(100vw - 32px)", toast_css)

    def test_dns_reset_action_is_not_duplicated_between_home_and_settings(self):
        self.assertEqual(app.HTML_UI.count('onclick="resetDns()"'), 1)
        self.assertIn('onclick="flushDnsCache()"', app.HTML_UI)

    def test_startup_defers_adapter_detection_until_the_window_is_visible(self):
        import inspect
        init_source = inspect.getsource(app.Api.__init__)
        background_source = inspect.getsource(app.Api.start_background_services)
        main_source = inspect.getsource(app.main)
        self.assertIn("_background_started", init_source)
        self.assertNotIn("threading.Thread", init_source)
        self.assertIn("threading.Thread", background_source)
        self.assertIn("window.events.shown += on_window_shown", main_source)
        self.assertIn("api.start_background_services()", main_source)
        self.assertIn("در حال شناسایی شبکه", init_source)

    def test_ui_uses_local_system_font_and_low_cost_rendering(self):
        html = app.HTML_UI
        self.assertNotIn("fonts.googleapis.com", html)
        self.assertIn("backdrop-filter: none !important", html)
        self.assertIn("animation: none !important", html)

    def test_ui_bootstrap_recovers_if_pywebviewready_event_is_missed(self):
        html = app.HTML_UI
        self.assertIn("window.addEventListener(\"pywebviewready\", bootNexoraUI)", html)
        self.assertIn("document.addEventListener(\"DOMContentLoaded\", bootNexoraUI)", html)
        self.assertIn("window.addEventListener(\"load\", bootNexoraUI)", html)
        self.assertIn("scheduleNexoraUIBootstrap()", html)
        self.assertIn("Math.min(3000, 300 * Math.pow(1.65", html)
        self.assertNotIn("setInterval(bootNexoraUI, 250)", html)
        self.assertIn("nexoraUIBooting", html)

    def test_window_controls_are_explicitly_aligned_right(self):
        html = app.HTML_UI
        self.assertIn(".custom-titlebar { direction: ltr !important;", html)
        self.assertIn(".custom-titlebar .window-actions { direction: ltr;", html)

    def test_adapter_detection_prefers_default_route_and_has_timeouts(self):
        adapter_source = inspect.getsource(app.get_adapter)
        self.assertIn("IPv4DefaultGateway", adapter_source)
        self.assertIn("InterfaceAlias", adapter_source)
        self.assertIn("timeout=8", adapter_source)
        self.assertIn("timeout=10", inspect.getsource(app.Api.network_overview))

    def test_single_instance_guard_is_present(self):
        import inspect
        self.assertIn("CreateMutexW", inspect.getsource(app.acquire_single_instance))
        self.assertIn("activate_existing_window", inspect.getsource(app.acquire_single_instance))
        self.assertIn("SetForegroundWindow", inspect.getsource(app.activate_existing_window))

    def test_startup_requests_uac_for_a_separate_persistent_dns_worker(self):
        import inspect
        main_source = inspect.getsource(app.main)
        worker_source = inspect.getsource(app.start_privileged_dns_worker)
        self.assertIn("start_privileged_dns_worker()", main_source)
        self.assertLess(main_source.index("acquire_single_instance"), main_source.index("start_privileged_dns_worker"))
        self.assertLess(main_source.index("start_privileged_dns_worker"), main_source.index("webview.create_window"))
        self.assertIn('"runas"', worker_source)
        self.assertIn('"--dns-worker"', worker_source)
        self.assertIn("user_sid = _current_user_sid_string()", worker_source)
        self.assertIn('arguments = ["--dns-worker", str(parent_pid), user_sid]', worker_source)
        self.assertIn("ShellExecuteW", worker_source)
        self.assertIn("sys.executable", worker_source)
        self.assertNotIn("ensure_admin_startup", main_source)
        self.assertIn("--dns-worker", main_source)
        self.assertIn("run_privileged_dns_worker(sys.argv[2], sys.argv[3])", main_source)
        worker_loop = inspect.getsource(app.run_privileged_dns_worker)
        self.assertIn("_parent_process_is_alive(parent_pid)", worker_loop)
        self.assertIn("_serve_dns_named_pipe_once(pipe_handle, parent_pid)", worker_loop)
        self.assertIn("_handle_dns_worker_payload", worker_loop + inspect.getsource(app._serve_dns_named_pipe_once))
        self.assertIn("GetNamedPipeClientProcessId", inspect.getsource(app._serve_dns_named_pipe_once))
        pipe_source = inspect.getsource(app._create_dns_named_pipe)
        self.assertIn("PIPE_REJECT_REMOTE_CLIENTS", pipe_source)
        self.assertIn("allowed_user_sid", pipe_source)
        self.assertIn("GRGW", pipe_source)
        self.assertIn("_current_user_sid_string()", worker_source)
        self.assertIn("user_sid", worker_source)
        self.assertIn("get_privileged_dns_result", app.HTML_UI)
        helper_source = inspect.getsource(app.apply_privileged_dns_request)
        self.assertIn("_execute_dns_action", helper_source)
        workflow = (ROOT / ".github" / "workflows" / "release-windows.yml").read_text(encoding="utf-8")
        self.assertNotIn("--uac-admin", workflow)
        installer = (ROOT / "installer" / "NexoraPro.iss").read_text(encoding="utf-8")
        self.assertIn("PrivilegesRequired=lowest", installer)
        self.assertIn("Flags: postinstall nowait skipifsilent", installer)
        self.assertIn('WorkingDir: "{app}"', installer)
        self.assertIn("keep the PyWebView/Edge WebView2 host unelevated", main_source)

    def test_worker_startup_skips_uac_when_not_windows_or_already_admin(self):
        with patch.object(app.sys, "platform", "linux"), patch.object(app, "is_admin", return_value=False):
            self.assertTrue(app.start_privileged_dns_worker())
        with patch.object(app.sys, "platform", "win32"), patch.object(app, "is_admin", return_value=True):
            self.assertTrue(app.start_privileged_dns_worker())

    def test_dns_cache_flush_runs_directly_or_through_the_authenticated_worker(self):
        api = object.__new__(app.Api)
        api._connection_refresh_requested = threading.Event()
        with patch.object(app.sys, "platform", "win32"):
            with patch.object(app, "is_admin", return_value=True):
                with patch.object(app, "run_hidden", return_value=MagicMock(returncode=0)) as runner:
                    success = api.flush_dns_cache()
        self.assertTrue(success["ok"])
        runner.assert_called_once_with(["ipconfig", "/flushdns"], timeout=5)
        self.assertTrue(api._connection_refresh_requested.is_set())

        with patch.object(app.sys, "platform", "win32"):
            with patch.object(app, "is_admin", return_value=False):
                with patch.object(api, "_launch_privileged_dns_request",
                                  return_value={"ok": True, "msg": "done"}) as send:
                    result = api.flush_dns_cache()
        self.assertTrue(result["ok"])
        send.assert_called_once_with({"action": "flush"})

    def test_dns_actions_fail_immediately_when_startup_uac_was_cancelled(self):
        api = object.__new__(app.Api)
        with patch.object(app.sys, "platform", "win32"):
            with patch.object(app, "_DNS_WORKER_START_ERROR", "UAC declined"):
                with patch.object(app, "_dns_pipe_exchange") as exchange:
                    result = api._launch_privileged_dns_request({"action": "flush"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["msg"], "UAC declined")
        exchange.assert_not_called()

    def test_dns_worker_rejects_requests_from_any_process_other_than_its_ui_parent(self):
        import json
        payload = json.dumps({"action": "flush"}).encode("utf-8")
        with patch.object(app, "_execute_dns_action") as execute:
            rejected = app._handle_dns_worker_payload(payload, client_pid=98766, parent_pid=98765)
        self.assertFalse(rejected["ok"])
        execute.assert_not_called()

        with patch.object(app, "_execute_dns_action", return_value={"ok": True, "msg": "done"}) as execute:
            accepted = app._handle_dns_worker_payload(payload, client_pid=98765, parent_pid=98765)
        self.assertTrue(accepted["ok"])
        execute.assert_called_once_with({"action": "flush"})

    def test_dns_worker_rejects_invalid_json_and_unknown_actions(self):
        with patch.object(app, "_execute_dns_action") as execute:
            malformed = app._handle_dns_worker_payload(b"not-json", client_pid=42, parent_pid=42)
            unknown = app._handle_dns_worker_payload(b'{"action":"run"}', client_pid=42, parent_pid=42)
        self.assertFalse(malformed["ok"])
        self.assertFalse(unknown["ok"])
        execute.assert_not_called()

    def test_dns_pipe_client_calls_named_pipe_with_bounded_timeout(self):
        api = object.__new__(app.Api)
        response = {"ok": True, "msg": "done"}
        encoded = json.dumps(response).encode("utf-8")
        fake_kernel = MagicMock()
        def fake_call(name, incoming, incoming_size, outgoing, outgoing_size, bytes_read, timeout):
            ctypes.memmove(outgoing, encoded, len(encoded))
            ctypes.cast(bytes_read, ctypes.POINTER(ctypes.c_ulong)).contents.value = len(encoded)
            return True
        fake_kernel.CallNamedPipeW = fake_call
        with patch.object(app.sys, "platform", "win32"):
            with patch.object(app.ctypes, "windll", types.SimpleNamespace(kernel32=fake_kernel), create=True):
                with patch.object(app.os, "getpid", return_value=777):
                    result = app._dns_pipe_exchange({"action": "flush"}, timeout_ms=9000)
        self.assertEqual(result, response)
        self.assertIn("CallNamedPipeW", inspect.getsource(app._dns_pipe_exchange))
        self.assertIn("GetNamedPipeClientProcessId", inspect.getsource(app._serve_dns_named_pipe_once))

    def test_dns_cache_flush_action_does_not_require_a_network_adapter(self):
        with patch.object(app, "run_hidden", return_value=MagicMock(returncode=0)) as runner:
            result = app._execute_dns_action({"action": "flush"})
        self.assertTrue(result["ok"])
        runner.assert_called_once_with(["ipconfig", "/flushdns"], timeout=5)

    def test_dns_reset_uses_bounded_shorter_waits_and_refreshes_connection_state(self):
        api = object.__new__(app.Api)
        api._adapter_ready = threading.Event()
        api._adapter_ready.set()
        api.adapter = "Wi-Fi"
        api._connection_refresh_requested = threading.Event()
        with patch.object(app, "is_admin", return_value=True):
            with patch.object(app, "_execute_dns_action", return_value={"ok": True, "msg": "ok"}) as execute:
                result = api.reset_dns()
        self.assertTrue(result["ok"])
        execute.assert_called_once_with({"action": "reset", "adapter": "Wi-Fi"})
        self.assertTrue(api._connection_refresh_requested.is_set())
        self.assertIn("wait(timeout=2.5)", inspect.getsource(app.Api.reset_dns))
        self.assertIn("timeout=7", inspect.getsource(app._execute_dns_action))

    def test_dns_tools_show_immediate_busy_feedback_and_prevent_duplicate_requests(self):
        self.assertIn('id="resetDnsBtn"', app.HTML_UI)
        self.assertIn('id="flushDnsCacheBtn"', app.HTML_UI)
        self.assertIn('button.textContent = "در حال بازنشانی…"', app.HTML_UI)
        self.assertIn('notify("در حال پاک‌سازی کش DNS ویندوز…")', app.HTML_UI)
        self.assertIn('if (button && button.disabled) return;', app.HTML_UI)

    def test_dns_action_rejects_invalid_addresses_before_running_netsh(self):
        with patch.object(app, "run_hidden") as runner:
            result = app._execute_dns_action({
                "action": "connect", "adapter": "Wi-Fi",
                "primary": "not-an-ip", "secondary": "1.0.0.1",
            })
        self.assertFalse(result["ok"])
        runner.assert_not_called()

    def test_dns_action_uses_bounded_validated_commands(self):
        with patch.object(app, "run_hidden", return_value=MagicMock(returncode=0)) as runner:
            result = app._execute_dns_action({
                "action": "connect", "name": "Cloudflare",
                "adapter": "Wi-Fi", "primary": "1.1.1.1", "secondary": "1.0.0.1",
            })
        self.assertTrue(result["ok"])
        self.assertEqual(runner.call_count, 3)
        self.assertEqual(runner.call_args_list[0].args[0][0], "netsh")
        self.assertEqual(runner.call_args_list[0].kwargs["timeout"], 12)
        self.assertEqual(runner.call_args_list[-1].args[0], ["ipconfig", "/flushdns"])

    def test_same_generated_logo_source_is_used_for_in_app_and_windows_icon(self):
        logo_function = inspect.getsource(app.get_logo_data_uri)
        self.assertLess(logo_function.index("nexora-logo.png"), logo_function.index("nexora-logo.svg"))
        icon_script = (ROOT / "scripts" / "create_icon.py").read_text(encoding="utf-8")
        self.assertIn('LOGO_PNG = ROOT / "assets" / "nexora-logo.png"', icon_script)
        self.assertIn('OUT = ROOT / "assets" / "nexora.ico"', icon_script)
        self.assertIn('logo.save(LOGO_PNG', icon_script)
        self.assertIn('logo.save(OUT, format="ICO"', icon_script)

    def test_artwork_downloader_accepts_panoramic_steam_library_images(self):
        spec = importlib.util.spec_from_file_location(
            "nexora_art_downloader", ROOT / "scripts" / "download_game_art.py"
        )
        downloader = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(downloader)
        self.assertTrue(downloader.meets_minimum_dimensions(1000, 200, 800, 150))
        self.assertFalse(downloader.meets_minimum_dimensions(600, 100, 800, 150))

    def test_release_build_packs_real_game_art_before_pyinstaller(self):
        workflow = (ROOT / ".github" / "workflows" / "release-windows.yml").read_text(encoding="utf-8")
        self.assertIn("python scripts/download_game_art.py", workflow)
        downloader = (ROOT / "scripts" / "download_game_art.py").read_text(encoding="utf-8")
        self.assertIn("VALORANT_OFFICIAL_MEDIA_ZIP", downloader)
        self.assertIn("library_hero.jpg", downloader)
    def test_dashboard_has_about_page_and_custom_titlebar(self):
        html = app.HTML_UI
        self.assertIn('id="tab-about"', html)
        self.assertIn('id="titlebarLogo"', html)
        self.assertIn('minimize_window()', html)
        self.assertIn('close_window()', html)

    def test_dashboard_sidebar_is_right_aligned_with_vector_icons(self):
        html = app.HTML_UI
        self.assertIn('id="mainSidebar"', html)
        self.assertIn('body { flex-direction: row !important;', html)
        self.assertIn('direction: rtl !important;', html)
        self.assertIn('<svg viewBox="0 0 24 24"', html)

    def test_game_hero_keeps_full_artwork_visible_and_bleeds_to_edges(self):
        html = app.HTML_UI
        self.assertIn('id="gameHeroBackdrop"', html)
        self.assertIn('object-fit: contain;', html)
        self.assertIn('function applyGameHero(key)', html)

    def test_settings_page_has_network_overview_tools_and_diagnostics(self):
        html = app.HTML_UI
        for marker in ('networkAdapterName', 'networkLinkSpeed', 'networkIPv4',
                       'networkGateway', 'networkDns', 'flushDnsCache',
                       'runNetworkDiagnostics', 'checkUpdateBtn'):
            self.assertIn(marker, html)
        self.assertIn('def network_overview(self):', inspect.getsource(app.Api.network_overview))
        self.assertIn('def run_network_diagnostics(self):', inspect.getsource(app.Api.run_network_diagnostics))
        self.assertIn('def flush_dns_cache(self):', inspect.getsource(app.Api.flush_dns_cache))

    def test_internet_optimizer_executes_actions_animates_and_verifies_results(self):
        html = app.HTML_UI
        for marker in (
            'id="tab-optimizer"',
            'بهینه‌سازی اینترنت',
            'startInternetOptimization()',
            'get_internet_optimization_status()',
            'internetOptimizerGatewayMetric',
            'internetOptimizerLossMetric',
            'internetOptimizerFindings',
            'internetOptimizerTcpReachability',
            'internetOptimizerActions',
            'internetOptimizerBeforeAfter',
            'optimizer-hero.optimizing',
            'optimizerOrbitSpin',
            'restoreAutomaticDns',
            'restore_optimizer_dns',
            'metric.status === "no_reply"',
            'gateway.status === "no_reply"',
            'internetOptimizerProgressFill',
        ):
            self.assertIn(marker, html)
        optimizer_page = html[html.index('id="tab-optimizer"'):html.index('id="tab-settings"')]
        self.assertNotIn("نکتهٔ فنی", optimizer_page)
        self.assertNotIn("optimizer-method-note", optimizer_page)
        self.assertNotIn("internetOptimizerRecommendation", optimizer_page)
        self.assertNotIn("optimizer-guidance-list", optimizer_page)
        self.assertNotIn("applyInternetDnsRecommendation", html)
        worker_source = inspect.getsource(app.Api._run_internet_optimizer_worker)
        self.assertIn('"action": "optimize"', worker_source)
        self.assertIn("metric_snapshot(verified)", worker_source)
        self.assertIn("optimization_actions", worker_source)
        self.assertIn("from internet_optimizer import InternetOptimizer, DNS_PROFILES", (ROOT / "nexora_net_optimizer.py").read_text(encoding="utf-8"))
        self.assertIn("def start_internet_optimization(self):", inspect.getsource(app.Api.start_internet_optimization))
        self.assertIn("threading.Thread(", inspect.getsource(app.Api.start_internet_optimization))
        self.assertIn("InternetOptimizer(", worker_source)
        self.assertIn('quality[1]', app.HTML_UI)
        self.assertIn("internetOptimizerTcpReachability", app.HTML_UI)


    def test_optimizer_api_starts_only_one_background_analysis(self):
        api = object.__new__(app.Api)
        api._internet_optimizer_lock = threading.Lock()
        api._internet_optimizer_cancel = threading.Event()
        api._internet_optimizer_state = {"running": False}
        api._adapter_ready = threading.Event()
        api._adapter_ready.set()
        api._background_threads = []
        api._internet_optimizer_thread = None
        fake_thread = MagicMock()
        with patch.object(app.sys, "platform", "win32"):
            with patch.object(app.threading, "Thread", return_value=fake_thread) as thread_factory:
                started = api.start_internet_optimization()
                rejected = api.start_internet_optimization()
        self.assertTrue(started["ok"])
        self.assertFalse(rejected["ok"])
        thread_factory.assert_called_once()
        fake_thread.start.assert_called_once()
        self.assertEqual(len(api._background_threads), 1)

    def test_optimizer_dns_restore_uses_the_previously_saved_adapter_settings(self):
        api = object.__new__(app.Api)
        api._adapter_ready = threading.Event()
        api._adapter_ready.set()
        api.adapter = "Wi-Fi"
        api._connection_refresh_requested = threading.Event()
        with patch.object(app.sys, "platform", "win32"), \
             patch.object(app, "is_admin", return_value=False), \
             patch.object(app.Api, "_launch_privileged_dns_request", return_value={"ok": True, "msg": "restored"}) as worker:
            result = api.restore_optimizer_dns()
        self.assertTrue(result["ok"])
        self.assertTrue(api._connection_refresh_requested.is_set())
        worker.assert_called_once_with({"action": "restore_optimizer_dns", "adapter": "Wi-Fi"})

    def test_privileged_worker_accepts_only_the_optimizer_action_allowlist(self):
        payload = json.dumps({"action": "optimize", "adapter": "Wi-Fi"}).encode("utf-8")
        with patch.object(app, "_execute_dns_action", return_value={"ok": True, "actions": []}) as execute:
            accepted = app._handle_dns_worker_payload(payload, 123, 123)
            rejected = app._handle_dns_worker_payload(json.dumps({"action": "run_arbitrary"}).encode(), 123, 123)
        self.assertTrue(accepted["ok"])
        self.assertFalse(rejected["ok"])
        execute.assert_called_once()

    def test_automatic_optimizer_executes_real_windows_operations(self):
        completed = type("Result", (), {"returncode": 0, "stdout": json.dumps({"ok": True, "actions": [
            {"id": "cs2_qos", "title": "CS2 QoS", "status": "applied", "detail": "Policy verified"}
        ]}), "stderr": ""})()
        with patch.object(app, "run_hidden", return_value=completed) as runner:
            result = app._execute_dns_action({
                "action": "optimize", "adapter": "Wi-Fi", "is_wifi": False,
                "fix_adapter_power": False, "flush_dns": False,
                "repair_dns": False, "game_priority": True,
            })
        self.assertTrue(result["ok"])
        self.assertEqual(result["actions"][0]["id"], "cs2_qos")
        script = runner.call_args.args[0][-1]
        self.assertIn("New-NetQosPolicy", script)
        self.assertIn("New-NetQosPolicy", script)
        self.assertIn("Get-NetQosPolicy", script)
        self.assertIn("PolicyStore PersistentStore", script)
        self.assertIn("Disable-NetAdapterPowerManagement -Name $name -SelectiveSuspend -NoRestart", script)

    def test_restore_optimizer_dns_fails_closed_when_network_type_cannot_be_verified(self):
        import subprocess
        with tempfile.TemporaryDirectory() as temp_dir:
            backup = Path(temp_dir) / "internet_optimizer_dns_backup.json"
            backup.write_text(json.dumps({"adapters": {"Wi-Fi": {"dhcp": "Enabled", "servers": ["192.168.1.1"]}}}), encoding="utf-8")
            failed = subprocess.CompletedProcess(["powershell"], 1, "", "error")
            with patch.object(app, "USER_DATA_DIR", temp_dir), \
                 patch.object(app, "run_hidden", return_value=failed) as runner:
                result = app._execute_dns_action({"action": "restore_optimizer_dns", "adapter": "Wi-Fi"})
        self.assertFalse(result["ok"])
        runner.assert_called_once()


    def test_home_dashboard_has_no_vip_promotion_panel(self):
        html = app.HTML_UI
        games = html[html.index('id="tab-games"'):html.index('id="tab-settings"')]
        self.assertNotIn('dashboard-vip-card', games)
        self.assertNotIn('NEXORA PREMIUM', games)

    def test_game_scan_message_is_professional(self):
        html = app.HTML_UI
        self.assertNotIn('این تست مسیر واقعی بازی را اندازه‌گیری نمی‌کند', html)
        self.assertIn('در حال بررسی کیفیت پاسخ سرورهای منتخب', html)

    def test_settings_hides_internal_maintenance_details(self):
        html = app.HTML_UI
        self.assertNotIn("اطلاعات و راهنما", html)
        self.assertNotIn("settings-footnote", html)
        self.assertNotIn("NEXORA PRO CONTROL CENTER", html)
        self.assertNotIn("GitHub", html)

    def test_account_and_email_verification_ui_are_removed(self):
        html = app.HTML_UI
        for marker in ('حساب کاربری', 'ثبت‌نام و ارسال کد', 'کد تایید ۶ رقمی',
                       'ارسال مجدد کد تایید', 'id="tab-account"', 'id="accEmail"',
                       'function signupAcc', 'function loginAcc', 'function verifyAcc'):
            self.assertNotIn(marker, html)

    def test_account_dependent_vip_ui_is_hidden_until_central_auth_exists(self):
        html = app.HTML_UI
        self.assertNotIn('id="tab-vip"', html)
        self.assertNotIn('data-title="VIP"', html)
        self.assertIn('id="tab-games"', html)
        self.assertIn('id="tab-settings"', html)
        self.assertIn('id="tab-about"', html)

    def test_smtp_config_is_imported_from_legacy_dist_zip(self):
        import json
        import zipfile
        with tempfile.TemporaryDirectory() as temp_dir:
            home = Path(temp_dir)
            downloads = home / "Downloads"
            downloads.mkdir()
            archive_path = downloads / "dist.zip"
            config = {"host": "smtp.example.com", "port": 587,
                      "username": "nexora@example.com", "password": "test-only-password",
                      "sender": "nexora@example.com", "use_tls": True}
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("dist/nexora_smtp.json", json.dumps(config))
            user_data = home / "AppData" / "NexoraPro"
            with (
                patch.object(app.Path, "home", return_value=home),
                patch.object(app, "USER_DATA_DIR", str(user_data)),
                patch.object(app, "BASE_DIR", str(home / "Programs" / "NexoraPro")),
                patch("os.getcwd", return_value=str(home / "Programs")),
            ):
                path = app.find_smtp_config()
            self.assertEqual(Path(path), user_data / "nexora_smtp.json")
            with open(path, "r", encoding="utf-8") as file:
                self.assertEqual(json.load(file), config)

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


    def test_equal_installed_and_latest_versions_do_not_show_update(self):
        api = object.__new__(app.Api)
        release = {
            "tag_name": "v1.2.1",
            "draft": False,
            "prerelease": False,
            "assets": [{"name": "NexoraPro.exe"}, {"name": "NexoraPro.exe.sha256"}],
            "html_url": "https://github.com/Abol-1213/Nexora-Pro/releases/tag/v1.2.1",
        }
        with patch.object(app, "APP_VERSION", "1.2.1"), patch.object(app.Api, "_latest_release", return_value=release):
            result = api.check_for_updates()
        self.assertTrue(result["ok"])
        self.assertEqual(result["current_version"], "1.2.1")
        self.assertEqual(result["latest_version"], "1.2.1")
        self.assertFalse(result["is_update"])

    def test_dns_provider_is_identified_from_the_actual_active_resolvers(self):
        self.assertEqual(
            app.identify_dns_profile("1.1.1.1, 1.0.0.1"),
            "Cloudflare Gaming Anycast",
        )
        self.assertEqual(
            app.identify_dns_profile("192.168.1.1"),
            "DNS مودم / سفارشی",
        )
        self.assertEqual(app.identify_dns_profile(""), "DNS شناسایی نشد")

    def test_connection_status_api_returns_a_copy_of_cached_history(self):
        api = object.__new__(app.Api)
        api._connection_lock = threading.Lock()
        api._connection_state = {
            "ok": True, "status": "online", "latency_ms": 24.0,
            "history": [{"timestamp": 1, "latency_ms": 24.0, "status": "online"}],
        }
        snapshot = api.connection_status()
        snapshot["history"][0]["latency_ms"] = 900
        self.assertEqual(api.connection_status()["history"][0]["latency_ms"], 24.0)

    def test_network_monitor_probes_the_configured_dns_resolver_not_a_public_default(self):
        api = object.__new__(app.Api)
        expected = {"reachable": True, "latency_ms": 8.5, "method": "DNS/UDP", "host": "192.168.1.1"}
        with patch.object(app.Api, "_probe_dns_server", return_value=expected) as probe:
            result = api._probe_external_connection("192.168.1.1, 1.1.1.1")
        self.assertEqual(result, expected)
        probe.assert_called_once_with("192.168.1.1")

    def test_dns_resolver_addresses_preserve_order_and_support_ipv6(self):
        self.assertEqual(
            app.dns_resolver_addresses("192.168.1.1, 1.1.1.1, 192.168.1.1, ::1, 127.0.0.1, 2001:4860:4860::8888"),
            ["192.168.1.1", "1.1.1.1", "2001:4860:4860::8888"],
        )

    def test_dns_probe_sends_a_dns_query_and_validates_the_response(self):
        api = object.__new__(app.Api)
        client = MagicMock()
        client.__enter__.return_value = client
        response = bytearray(12)
        response[2:4] = bytes((0x81, 0x80))
        def respond_to_query(packet, destination):
            response[0:2] = packet[0:2]
            client.recvfrom.return_value = (bytes(response), destination)
        client.sendto.side_effect = respond_to_query
        with patch.object(app.socket, "socket", return_value=client):
            result = api._probe_dns_server("192.168.1.1")
        self.assertTrue(result["reachable"])
        self.assertEqual(result["host"], "192.168.1.1")
        self.assertEqual(result["method"], "DNS/UDP")
        self.assertEqual(client.sendto.call_args.args[0][12:13], b"\x07")

    def test_network_monitor_has_bounded_background_polling(self):
        source = inspect.getsource(app.Api._connection_monitor_loop)
        self.assertIn("self.network_overview()", source)
        self.assertIn("self._connection_stop.wait(3.0)", source)
        self.assertIn("history[-24:]", source)
        self.assertIn('"probe_host": probe_host', source)
        self.assertIn('self._probe_external_connection(overview.get("dns", ""))', source)
        self.assertIn('history = [] if previous_host != probe_host', source)
        init_source = inspect.getsource(app.Api.__init__)
        background_source = inspect.getsource(app.Api.start_background_services)
        self.assertNotIn("threading.Thread", init_source)
        self.assertIn("threading.Thread(target=self._connection_monitor_loop", background_source)
        self.assertIn("_background_started", init_source)

    def test_large_game_art_is_loaded_only_when_requested(self):
        source = inspect.getsource(app.Api.__init__)
        self.assertIn('self.game_arts = {"cs2": get_game_art_uri("cs2")}', source)
        self.assertNotIn('{k: get_game_art_uri(k) for k in GAME_DNS}', source)
        self.assertIn("if game_key not in self.game_arts:", inspect.getsource(app.Api.game_art))
        self.assertIn("loadGameArtwork(key)", app.HTML_UI)
        init_ui = app.HTML_UI[app.HTML_UI.index("async function initUI()"):app.HTML_UI.index("function renderTable(")]
        self.assertNotIn("api.game_art(key).then", init_ui)

    def test_connection_chart_and_resolver_details_are_on_the_home_screen(self):
        for marker in ('id="connectionHistoryChart"', 'id="connectionStatusChip"',
                       'id="connectionDnsName"', 'id="connectionPingValue"',
                       'id="connectionChartTarget"',
                       'function renderConnectionChart(history)',
                       'function refreshConnectionMonitorUI()',
                       'setInterval(refreshConnectionMonitorUI, 1800)'):
            self.assertIn(marker, app.HTML_UI)
        self.assertNotIn("پاسخ به 1.1.1.1", app.HTML_UI)
        self.assertIn('"سرور DNS فعال · " + data.probe_host', app.HTML_UI)
        self.assertIn('<path id="connectionChartLine" d=""', app.HTML_UI)
        self.assertIn('function connectionChartPath(points)', app.HTML_UI)
        self.assertIn('requestAnimationFrame(drawFrame)', app.HTML_UI)
        self.assertIn('const duration = 720;', app.HTML_UI)
        self.assertIn('<path id="connectionChartLine" d=""', app.HTML_UI)
        self.assertIn('function connectionChartPath(points)', app.HTML_UI)
        self.assertIn('requestAnimationFrame(drawFrame)', app.HTML_UI)
        self.assertIn('const duration = 720;', app.HTML_UI)

    def test_settings_icon_and_sidebar_hover_interactions_are_refined(self):
        html = app.HTML_UI
        self.assertIn('class="nav-icon nav-icon-settings"', html)
        self.assertIn('M9.8 2.8h4.4', html)
        self.assertIn(".nav:hover::after", html)
        self.assertIn(".nav.active::before", html)
        self.assertIn("@media(prefers-reduced-motion:reduce)", html)
        self.assertIn("@keyframes settingsGearHover", html)
        self.assertIn("@keyframes gamePadHover", html)
        self.assertIn("@keyframes aboutInfoHover", html)

    def test_server_counts_follow_the_selected_game_metadata(self):
        self.assertIn('"count": len(v["servers"])', inspect.getsource(app.Api.state))
        self.assertIn('count.textContent = g.count + " سرور";', app.HTML_UI)
        self.assertIn('serverCount").textContent = key.toUpperCase() + " : " + g.count', app.HTML_UI)
        self.assertIn('btn.addEventListener("mouseenter"', app.HTML_UI)

    def test_server_scans_use_shorter_parallel_probes(self):
        source = inspect.getsource(app.Api.scan_game)
        vip_source = inspect.getsource(app.Api.scan_vip)
        self.assertIn("max_workers=8", source)
        self.assertIn('ping_ip(s["primary"], 3)', source)
        self.assertIn('ping_ip(s["primary"], 3)', vip_source)
        self.assertIn("requestAnimationFrame(resolve)", app.HTML_UI)

    def test_startup_bridge_retry_uses_backoff_instead_of_busy_polling(self):
        html = app.HTML_UI
        self.assertIn("scheduleNexoraUIBootstrap()", html)
        self.assertIn("Math.min(3000, 300 * Math.pow(1.65", html)
        self.assertNotIn("setInterval(bootNexoraUI, 250)", html)
        self.assertNotIn("}, 350);", html)

    def test_initial_state_does_not_transfer_large_image_data_uris(self):
        state_source = inspect.getsource(app.Api.state)
        self.assertNotIn('"art": self.game_arts', state_source)
        self.assertNotIn('"logo": self.logo', state_source)
        self.assertIn("def game_art(self, key)", inspect.getsource(app.Api.game_art))

    def test_startup_html_embeds_logo_and_default_game_before_webview_ready(self):
        api = object.__new__(app.Api)
        api.logo = "data:image/png;base64,LOGO"
        api.game_arts = {"cs2": "data:image/jpeg;base64,CS2"}
        html = app.build_startup_html(api)
        self.assertIn('id="titlebarLogo" src="data:image/png;base64,LOGO"', html)
        self.assertIn('id="appLogo" class="logo-img" src="data:image/png;base64,LOGO"', html)
        self.assertIn('id="gameHeroImg" src="data:image/jpeg;base64,CS2"', html)
        self.assertIn(f'id="currentVersion">{app.APP_VERSION}', html)
        self.assertIn(f'id="aboutVersion">{app.APP_VERSION}', html)

    def test_installer_shortcuts_use_the_bundled_matching_icon_file(self):
        installer = (ROOT / "installer" / "NexoraPro.iss").read_text(encoding="utf-8")
        self.assertIn('DestDir: "{app}\\assets"', installer)
        self.assertIn('IconFilename: "{app}\\assets\\nexora.ico"', installer)
        self.assertIn('UninstallDisplayIcon={app}\\assets\\nexora.ico', installer)

    def test_only_one_dns_reset_and_one_dns_cache_flush_control_are_present(self):
        html = app.HTML_UI
        self.assertEqual(html.count('onclick="resetDns()"'), 1)
        self.assertEqual(html.count('onclick="flushDnsCache()"'), 1)
        settings = html[html.index('id="tab-settings"'):html.index('id="tab-about"')]
        self.assertNotIn('onclick="resetDns()"', settings)


    def test_general_and_store_game_is_fully_removed(self):
        self.assertNotIn("general", app.GAME_DNS)
        self.assertNotIn("General & Store", app.HTML_UI)
        self.assertNotIn('"general":', inspect.getsource(app.get_game_art_uri))
        self.assertNotIn('"general":', inspect.getsource(app.Api.game_art_fallback))

    def test_titlebar_has_minimize_maximize_and_hide_controls(self):
        html = app.HTML_UI
        self.assertIn('title="کمینه‌سازی"', html)
        self.assertIn('id="maximizeWindowBtn"', html)
        self.assertIn('onclick="toggleWindowMaximize()"', html)
        self.assertIn('title="مخفی‌سازی به سینی سیستم"', html)
        self.assertIn('def toggle_maximize(self):', inspect.getsource(app.Api.toggle_maximize))

    def test_close_hides_to_tray_and_exit_requests_native_close_then_shutdown(self):
        api = object.__new__(app.Api)
        api.window = MagicMock()
        api.tray_icon = MagicMock()
        api._allow_exit = False
        api._connection_stop = threading.Event()
        api._connection_refresh_requested = threading.Event()
        api._shutdown_lock = threading.Lock()
        api._shutdown_started = False
        api._tray_thread = None
        api._background_threads = []
        api._post_native_window_close = MagicMock(return_value=True)
        api.close_window()
        api.window.hide.assert_called_once()
        api.window.destroy.assert_not_called()
        api.exit_application()
        api._post_native_window_close.assert_called_once()
        api.tray_icon.stop.assert_not_called()
        api.window.destroy.assert_not_called()
        self.assertTrue(api._allow_exit)
        self.assertTrue(api._connection_stop.is_set())
        api.shutdown()
        api.tray_icon.stop.assert_called_once()

    def test_tray_exit_posts_native_close_without_cross_thread_webview_destroy(self):
        api = object.__new__(app.Api)
        api.window = MagicMock()
        api.tray_icon = MagicMock()
        api._allow_exit = False
        api._connection_stop = threading.Event()
        api._connection_refresh_requested = threading.Event()
        api._post_native_window_close = MagicMock(return_value=True)
        with patch.object(app.sys, "platform", "win32"):
            self.assertTrue(api.exit_application())
        self.assertTrue(api._allow_exit)
        self.assertTrue(api._connection_stop.is_set())
        api._post_native_window_close.assert_called_once()
        api.window.destroy.assert_not_called()
        api.tray_icon.stop.assert_not_called()

    def test_tray_exit_can_retry_if_windows_does_not_accept_the_first_close_message(self):
        api = object.__new__(app.Api)
        api.window = MagicMock()
        api.tray_icon = MagicMock()
        api._allow_exit = False
        api._connection_stop = threading.Event()
        api._connection_refresh_requested = threading.Event()
        api._post_native_window_close = MagicMock(side_effect=[False, True])
        with patch.object(app.sys, "platform", "win32"):
            self.assertFalse(api.exit_application())
            self.assertFalse(api._allow_exit)
            self.assertFalse(api._connection_stop.is_set())
            api.tray_icon.stop.assert_not_called()
            self.assertTrue(api.exit_application())
        self.assertTrue(api._connection_stop.is_set())
        api.tray_icon.stop.assert_not_called()
        self.assertEqual(api._post_native_window_close.call_count, 2)

    def test_release_single_instance_closes_the_mutex_handle(self):
        kernel32 = types.SimpleNamespace(CloseHandle=MagicMock(return_value=1))
        previous_handle = app._SINGLE_INSTANCE_HANDLE
        try:
            app._SINGLE_INSTANCE_HANDLE = 9876
            with patch.object(app.sys, "platform", "win32"), \
                 patch.object(app.ctypes, "windll", types.SimpleNamespace(kernel32=kernel32), create=True):
                self.assertTrue(app.release_single_instance())
            kernel32.CloseHandle.assert_called_once_with(9876)
            self.assertIsNone(app._SINGLE_INSTANCE_HANDLE)
        finally:
            app._SINGLE_INSTANCE_HANDLE = previous_handle

    def test_native_close_helper_posts_wm_close_to_the_native_window(self):
        user32 = types.SimpleNamespace(
            FindWindowW=MagicMock(return_value=4321),
            PostMessageW=MagicMock(return_value=1),
        )
        api = object.__new__(app.Api)
        api.window = MagicMock()
        api._native_window_handle = 4321
        with patch.object(app.sys, "platform", "win32"), \
             patch.object(app.ctypes, "windll", types.SimpleNamespace(user32=user32), create=True):
            self.assertTrue(api._post_native_window_close())
        user32.PostMessageW.assert_called_once_with(4321, 0x0010, 0, 0)
        api.window.destroy.assert_not_called()

    def test_shutdown_stops_background_workers_and_is_idempotent(self):
        api = object.__new__(app.Api)
        api._shutdown_lock = threading.Lock()
        api._shutdown_started = False
        api._allow_exit = False
        api._connection_stop = threading.Event()
        api._connection_refresh_requested = threading.Event()
        api.tray_icon = MagicMock()
        api._tray_thread = None
        api._background_threads = []
        worker = threading.Thread(target=lambda: api._connection_stop.wait(3), daemon=True)
        api._background_threads.append(worker)
        worker.start()
        self.assertTrue(api.shutdown())
        self.assertFalse(worker.is_alive())
        self.assertTrue(api._connection_stop.is_set())
        self.assertFalse(api.shutdown())
        api.tray_icon.stop.assert_called_once()

    def test_main_always_runs_shutdown_and_releases_the_single_instance_mutex(self):
        main_source = inspect.getsource(app.main)
        self.assertIn("api.shutdown()", main_source)
        self.assertIn("release_single_instance()", main_source)
        self.assertIn("window.events.shown += on_window_shown", main_source)

    def test_native_close_is_routed_to_tray_unless_explicit_exit(self):
        api = object.__new__(app.Api)
        api.window = MagicMock()
        api._allow_exit = False
        self.assertFalse(api.handle_window_closing())
        api.window.hide.assert_called_once()
        api._allow_exit = True
        self.assertTrue(api.handle_window_closing())

    def test_tray_menu_has_show_and_full_exit_actions(self):
        tray_source = inspect.getsource(app.start_system_tray)
        self.assertIn("pystray.MenuItem", tray_source)
        self.assertIn("نمایش NEXORA PRO", tray_source)
        self.assertIn("خروج کامل", tray_source)
        self.assertIn("icon.run", tray_source)
        self.assertIn("api._tray_thread = tray_thread", tray_source)

    def test_ping_parser_supports_english_and_german_windows_locales(self):
        english = """
Reply from 1.1.1.1: bytes=32 time=30ms TTL=56
Reply from 1.1.1.1: bytes=32 time=32ms TTL=56
Reply from 1.1.1.1: bytes=32 time=31ms TTL=56
Reply from 1.1.1.1: bytes=32 time=33ms TTL=56
Packets: Sent = 4, Received = 4, Lost = 0 (0% loss)
"""
        german = """
Antwort von 1.1.1.1: Bytes=32 Zeit=28ms TTL=56
Antwort von 1.1.1.1: Bytes=32 Zeit=30ms TTL=56
Pakete: Gesendet = 4, Empfangen = 2, Verloren = 2 (50% Verlust)
"""
        en = app.parse_ping_output(english, 4)
        de = app.parse_ping_output(german, 4)
        self.assertEqual(en["avg"], 31.5)
        self.assertEqual(en["loss"], 0)
        self.assertEqual(de["avg"], 29.0)
        self.assertEqual(de["loss"], 50)

    def test_ping_parser_handles_sub_millisecond_and_unreachable_results(self):
        parsed = app.parse_ping_output("Reply from 1.1.1.1: time<1ms (0% loss)", 1)
        unavailable = app.parse_ping_output("Request timed out. Zeitüberschreitung der Anforderung.", 4)
        self.assertEqual(parsed["avg"], 0.5)
        self.assertEqual(parsed["loss"], 0)
        self.assertEqual(unavailable["loss"], 100)
        self.assertEqual(unavailable["score"], 9999.0)

    def test_scan_results_rank_responsive_servers_before_unreachable_servers(self):
        api = object.__new__(app.Api)
        def fake_ping(ip, count):
            if ip == "146.66.152.1":
                return {"avg": 12.0, "jitter": 1.0, "loss": 0, "score": 14.0}
            return {"avg": 999.0, "jitter": 999.0, "loss": 100, "score": 9999.0}
        with patch.object(app, "ping_ip", side_effect=fake_ping):
            rows = api.scan_game("cs2")
        self.assertEqual(rows[0]["name"], "Valve EU Relay")
        self.assertTrue(all(int(row["loss"]) < 100 for row in rows[:1]))
        self.assertTrue(all(int(row["loss"]) >= 100 for row in rows[1:]))

    def test_dashboard_kpis_ignore_unresponsive_servers(self):
        html = app.HTML_UI
        self.assertIn("const responsiveRows = rows.filter(row =>", html)
        self.assertIn("Number(row.loss) < 100 && Number(row.avg) < 999", html)
        self.assertIn("const bestPing = Math.min(...responsiveRows.map(row => Number(row.avg)));", html)
        self.assertIn("responsiveRows.reduce((total, row) => total + Number(row.jitter), 0)", html)
        self.assertIn('document.getElementById("kpiJitter").textContent = "--";', html)

    def test_best_server_connection_action_is_available_after_game_scan(self):
        html = app.HTML_UI
        self.assertIn('id="bestServerPanel"', html)
        self.assertIn('id="connectBestServerBtn"', html)
        self.assertIn('onclick="connectBestServer()"', html)
        self.assertIn("function setBestServer(server)", html)
        self.assertIn("function connectBestServer()", html)
        self.assertIn('const best = rows.find(row =>', html)

    def test_scan_animation_is_not_disabled_by_the_performance_profile(self):
        html = app.HTML_UI
        self.assertIn("@keyframes bgShift", html)
        self.assertIn("@keyframes scanSweep", html)
        self.assertIn("@keyframes spin", html)
        self.assertNotIn(".conn-dot, .scan-bar, .scan-bar::after, .radar::after", html)
        self.assertIn(".conn-dot, .page { animation: none !important; }", html)
        self.assertIn('#connBadge[data-state="online"] .conn-dot', html)
        self.assertIn("animation:nexoraOnlinePulse 1.35s ease-in-out infinite !important", html)
        self.assertIn("@keyframes nexoraOnlinePulse", html)

    def test_titlebar_controls_have_clear_separation(self):
        html = app.HTML_UI
        self.assertIn(".custom-titlebar .window-actions { align-items:center; gap:13px; }", html)

    def test_artwork_downloader_prefers_wide_valorant_banner_assets(self):
        import io
        import zipfile
        from PIL import Image
        spec = importlib.util.spec_from_file_location(
            "nexora_art_downloader", ROOT / "scripts" / "download_game_art.py"
        )
        downloader = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(downloader)

        def jpeg_bytes(size, color):
            buffer = io.BytesIO()
            Image.new("RGB", size, color).save(buffer, format="JPEG")
            return buffer.getvalue()

        archive_bytes = io.BytesIO()
        with zipfile.ZipFile(archive_bytes, "w") as archive:
            archive.writestr("tejo_wallpaper_16_9.jpg", jpeg_bytes((1800, 1000), (10, 20, 30)))
            archive.writestr("valorant_agent_landscape.jpg", jpeg_bytes((1800, 450), (30, 20, 10)))
        selected, filename = downloader.select_best_valorant_image(archive_bytes.getvalue())
        self.assertEqual(filename, "valorant_agent_landscape.jpg")
        self.assertTrue(selected)

    def test_valorant_art_is_prepared_for_the_existing_hero_ratio(self):
        import io
        import tempfile
        from PIL import Image
        spec = importlib.util.spec_from_file_location(
            "nexora_art_downloader", ROOT / "scripts" / "download_game_art.py"
        )
        downloader = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(downloader)
        source = io.BytesIO()
        Image.new("RGB", (1920, 1080), (20, 30, 40)).save(source, format="JPEG")
        with tempfile.TemporaryDirectory() as temp_dir:
            destination = Path(temp_dir) / "valorant.jpg"
            downloader.save_valorant_banner(source.getvalue(), destination)
            with Image.open(destination) as result:
                self.assertEqual(result.size, (2400, 540))
                self.assertAlmostEqual(result.width / result.height, 4.4444, places=3)

    def test_valorant_art_fix_preserves_the_original_hero_dimensions_and_cover_layout(self):
        html = app.HTML_UI
        self.assertIn('heroBanner.classList.toggle("valorant-mode", key === "valorant")', html)
        self.assertIn('.hero-banner { height: 248px !important; }', html)
        self.assertIn('.hero-banner.valorant-mode #gameHeroImg { object-fit:cover !important;', html)
        self.assertIn('object-position:center center !important;', html)
        self.assertIn('.hero-banner.valorant-mode { height:248px !important; }', html)
        self.assertIn('transform:none !important;', html)
        self.assertIn('.hero-banner.valorant-mode .hero-backdrop { display:none !important; }', html)
        self.assertIn('.hero-banner.valorant-mode { height:248px !important; }', html)
        self.assertNotIn('height:clamp(310px,34vw,430px)', html)
        self.assertIn("VALORANT_BANNER_SIZE = (2400, 540)", (ROOT / "scripts" / "download_game_art.py").read_text(encoding="utf-8"))

    def test_hero_metadata_remains_readable_over_light_artwork(self):
        self.assertIn('class="hero-meta-card"', app.HTML_UI)
        self.assertIn(".hero-meta-card {", app.HTML_UI)
        self.assertIn("background:linear-gradient(145deg,rgba(5,8,14,.91)", app.HTML_UI)

    def test_navigation_icons_and_page_heading_have_refined_styling(self):
        html = app.HTML_UI
        self.assertIn("nav-icon-settings", html)
        self.assertIn("page-title-chip", html)
        self.assertIn(".nav-icon svg { width:20px", html)
        self.assertIn(".settings-heading .settings-title { color:#fff0bd", html)

    def test_user_facing_html_text_has_no_trailing_full_stops(self):
        self.assertNotRegex(app.HTML_UI, r'[^\\s<>]\\.(?=\\s*</[A-Za-z])')

    def test_legacy_account_api_endpoints_are_disabled(self):
        for method in ("signup", "resend_otp", "verify_otp", "login", "activate_vip"):
            self.assertFalse(hasattr(app.Api, method))


    def test_release_lookup_falls_back_when_github_api_is_unavailable(self):
        api = object.__new__(app.Api)
        release = {
            "tag_name": "v1.2.3",
            "draft": False,
            "prerelease": False,
            "assets": [{"name": "NexoraPro.exe"}, {"name": "NexoraPro.exe.sha256"}],
            "html_url": "https://github.com/Abol-1213/Nexora-Pro/releases/tag/v1.2.3",
        }
        with patch.object(app.Api, "_latest_release_from_api", side_effect=app.urllib.error.URLError("API unavailable")):
            with patch.object(app.Api, "_latest_release_from_web", return_value=release) as fallback:
                result = api._latest_release()
        self.assertEqual(result["tag_name"], "v1.2.3")
        fallback.assert_called_once()

    def test_frameless_window_uses_explicit_native_drag_region(self):
        html = app.HTML_UI
        self.assertIn('titlebar-brand pywebview-drag-region', html)
        self.assertIn('titlebar-drag-space pywebview-drag-region', html)
        self.assertNotIn('-webkit-app-region:drag', html)
        self.assertIn('easy_drag=False', inspect.getsource(app.main))

    def test_update_check_reports_github_failure_without_blaming_local_internet(self):
        api = object.__new__(app.Api)
        with patch.object(app.Api, "_latest_release", side_effect=RuntimeError("GitHub inaccessible")):
            result = api.check_for_updates()
        self.assertFalse(result["ok"])
        self.assertIn("RuntimeError", result["msg"])


    def test_update_http_helper_retries_temporary_failures(self):
        api = object.__new__(app.Api)

        class FakeResponse:
            headers = {}
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def geturl(self):
                return "https://api.github.com/test"
            def read(self, size=-1):
                return b'{"ok": true}'

        with patch.object(app.urllib.request, "urlopen",
                          side_effect=[app.urllib.error.URLError("temporary"), FakeResponse()]) as request, \
             patch.object(app.time, "sleep"):
            final_url, payload = api._fetch_update_response("https://api.github.com/test", timeout=18)
        self.assertEqual(final_url, "https://api.github.com/test")
        self.assertEqual(payload, b'{"ok": true}')
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args.kwargs["timeout"], 18)

    def test_tls_certificate_failure_uses_windows_schannel_fallback(self):
        api = object.__new__(app.Api)
        failure = app.urllib.error.URLError(
            "[SSL: CERTIFICATE_VERIFY_FAILED] unable to get issuer certificate"
        )
        with patch.object(app.sys, "platform", "win32"), \
             patch.object(app.urllib.request, "urlopen", side_effect=failure) as request, \
             patch.object(app.Api, "_fetch_update_response_with_schannel",
                          return_value=("https://api.github.com/test", b"release-data")) as fallback:
            final_url, payload = api._fetch_update_response(
                "https://api.github.com/test", timeout=18, max_bytes=1024,
            )
        self.assertEqual(final_url, "https://api.github.com/test")
        self.assertEqual(payload, b"release-data")
        self.assertEqual(request.call_count, 1)
        fallback.assert_called_once()
        self.assertEqual(fallback.call_args.args[1:], (18, 1024))

    def test_updater_schannel_fallback_rehashes_completed_download(self):
        source = inspect.getsource(app.Api._download_update_worker)
        fallback = source.index("self._download_update_with_schannel(")
        rehash = source.index("downloaded_file.read(1024 * 1024)", fallback)
        verify = source.index("digest_calc.hexdigest()", rehash)
        self.assertLess(fallback, rehash)
        self.assertLess(rehash, verify)

    def test_updater_schannel_fallback_keeps_certificate_verification_enabled(self):
        source = inspect.getsource(app.Api._fetch_update_response_with_schannel)
        self.assertIn('"--proto"', source)
        self.assertIn('"--proto-redir"', source)
        self.assertIn('"=https"', source)
        self.assertNotIn('"--insecure"', source)
        self.assertNotIn('"-k"', source)
        curl_source = inspect.getsource(app.Api._windows_schannel_curl)
        self.assertIn('"schannel"', curl_source.lower())

    def test_version_mirror_requires_a_valid_published_sha256(self):
        api = object.__new__(app.Api)
        digest = "a" * 64
        with patch.object(app, "APP_VERSION", "1.2.3"), \
             patch.object(app.Api, "_fetch_update_response",
                          side_effect=[
                              ("https://raw.githubusercontent.com/repo/VERSION", b"1.2.4\n"),
                              ("https://github.com/release.sha256", f"{digest}  NexoraPro.exe".encode()),
                          ]) as fetch:
            release = api._latest_release_from_version_mirror()
        self.assertEqual(release["tag_name"], "v1.2.4")
        self.assertEqual(release["assets"][0]["digest"], "sha256:" + digest)
        self.assertEqual(fetch.call_count, 2)

    def test_release_page_fallback_extracts_semver_tag_and_builds_asset_urls(self):
        api = object.__new__(app.Api)

        class FakeResponse:
            headers = {}
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def geturl(self):
                return "https://github.com/Abol-1213/Nexora-Pro/releases/tag/v1.2.3"
            def read(self, size=-1):
                return b"release page"

        with patch.object(app.urllib.request, "urlopen", return_value=FakeResponse()):
            release = api._latest_release_from_web()
        self.assertEqual(release["tag_name"], "v1.2.3")
        names = {asset["name"] for asset in release["assets"]}
        self.assertEqual(names, {"NexoraPro.exe", "NexoraPro.exe.sha256"})
        self.assertTrue(all(asset["browser_download_url"].endswith(asset["name"]) for asset in release["assets"]))


if __name__ == "__main__":
    unittest.main()
