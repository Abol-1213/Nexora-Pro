import subprocess
import unittest
from unittest.mock import Mock, patch

import internet_optimizer as optimizer_module
from internet_optimizer import InternetOptimizer, parse_ping_result


def metric(target, avg=20.0, loss=0.0, jitter=2.0, status=None):
    if status is None:
        status = "ok" if loss == 0 else "degraded"
    return {
        "target": target,
        "sent": 12,
        "received": max(0, round(12 * (100 - loss) / 100)),
        "loss_pct": loss,
        "avg_ms": avg,
        "min_ms": max(0.1, avg - 2) if avg is not None else None,
        "max_ms": avg + 2 if avg is not None else None,
        "jitter_ms": jitter,
        "samples": [],
        "status": status,
        "error": "",
    }


class InternetOptimizerTests(unittest.TestCase):
    def test_parse_english_ping_output(self):
        output = """Reply from 1.1.1.1: bytes=32 time=12ms TTL=57
Reply from 1.1.1.1: bytes=32 time=14ms TTL=57
Reply from 1.1.1.1: bytes=32 time=10ms TTL=57
Reply from 1.1.1.1: bytes=32 time=12ms TTL=57

Packets: Sent = 4, Received = 4, Lost = 0 (0% loss)
"""
        result = parse_ping_result(output, "1.1.1.1", 4)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["loss_pct"], 0)
        self.assertEqual(result["avg_ms"], 12)
        self.assertEqual(result["min_ms"], 10)
        self.assertEqual(result["max_ms"], 14)

    def test_parse_german_ping_output_and_decimal_comma(self):
        output = """Antwort von 1.1.1.1: Bytes=32 Zeit=12,5ms TTL=57
Antwort von 1.1.1.1: Bytes=32 Zeit=15,5ms TTL=57
Antwort von 1.1.1.1: Bytes=32 Zeit<1ms TTL=57
(0% Verlust)
"""
        result = parse_ping_result(output, "1.1.1.1", 3)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["loss_pct"], 0)
        self.assertEqual(result["samples"], [12.5, 15.5, 0.5])

    def test_parse_total_timeout_is_not_reported_as_a_zero_latency(self):
        result = parse_ping_result("Request timed out.\nRequest timed out.\n", "8.8.8.8", 2)
        self.assertEqual(result["status"], "no_reply")
        self.assertEqual(result["loss_pct"], 100)
        self.assertIsNone(result["avg_ms"])

    def test_parse_partial_packet_loss(self):
        output = """Reply from 9.9.9.9: bytes=32 time=21ms TTL=55
Request timed out.
Reply from 9.9.9.9: bytes=32 time=23ms TTL=55
(33% loss)
"""
        result = parse_ping_result(output, "9.9.9.9", 3)
        self.assertEqual(result["loss_pct"], 33)
        self.assertEqual(result["received"], 2)

    def _build_optimizer(
        self,
        ping_map=None,
        dns_map=None,
        wifi=None,
        stats=None,
        tcp_map=None,
        progress=None,
    ):
        ping_map = ping_map or {}
        dns_map = dns_map or {}
        wifi = wifi or {"available": True, "signal_pct": 90, "channel": 36, "radio_type": "802.11ac"}
        stats = stats or {"available": True, "rx_errors": 0, "tx_errors": 0, "rx_discards": 0, "tx_discards": 0}
        tcp_map = tcp_map or {}

        def ping_runner(target, count, timeout_ms):
            if target == "192.168.1.1":
                return dict(ping_map.get(target, metric(target, avg=2.0, jitter=0.5)))
            return dict(ping_map.get(target, metric(target)))

        def dns_probe(address):
            return dict(dns_map.get(address, {"server": address, "ok": True, "latency_ms": 20.0, "rcode": 0, "samples": [20.0, 20.0]}))

        def tcp_probe(address, port):
            return dict(tcp_map.get(address, {"host": address, "port": port, "reachable": True, "latency_ms": 30.0}))

        return InternetOptimizer(
            ping_runner=ping_runner,
            dns_probe=dns_probe,
            tcp_probe=tcp_probe,
            wifi_reader=lambda: dict(wifi),
            stats_reader=lambda _name: dict(stats),
            progress_callback=progress,
        )

    def test_one_missing_echo_in_twelve_is_not_classified_as_public_packet_loss(self):
        ping_map = {
            "1.1.1.1": metric("1.1.1.1", avg=28, loss=8.3),
            "8.8.8.8": metric("8.8.8.8", avg=42, loss=8.3),
            "9.9.9.9": metric("9.9.9.9", avg=40, loss=8.3),
        }
        optimizer = self._build_optimizer(ping_map=ping_map)
        result = optimizer.diagnose({
            "ok": True, "adapter": "Ethernet", "gateway": "192.168.1.1",
            "dns": "192.168.1.1", "status": "Up",
        })
        ids = {item["id"] for item in result["findings"]}
        self.assertNotIn("upstream_packet_loss", ids)

    def test_repeated_tcp_success_prevents_icmp_rate_limit_from_becoming_confirmed_loss(self):
        ping_map = {
            "1.1.1.1": metric("1.1.1.1", avg=28, loss=16.7),
            "8.8.8.8": metric("8.8.8.8", avg=42, loss=16.7),
            "9.9.9.9": metric("9.9.9.9", avg=40, loss=16.7),
        }
        tcp_map = {
            host: {
                "host": host, "port": 443, "reachable": True, "latency_ms": 30.0,
                "attempts": 3, "failures": 0, "loss_pct": 0.0,
            }
            for host in ("1.1.1.1", "9.9.9.9")
        }
        optimizer = self._build_optimizer(ping_map=ping_map, tcp_map=tcp_map)
        result = optimizer.diagnose({
            "ok": True, "adapter": "Ethernet", "gateway": "192.168.1.1",
            "dns": "192.168.1.1", "status": "Up",
        })
        ids = {item["id"] for item in result["findings"]}
        self.assertIn("icmp_loss_unconfirmed", ids)
        self.assertNotIn("upstream_packet_loss", ids)

    def test_tcp_rechecks_run_even_when_icmp_responds(self):
        tcp_calls = []
        ping_counts = []
        def ping_runner(target, count, timeout):
            ping_counts.append((target, count))
            return metric(target, avg=25, loss=0)
        def tcp_probe(address, port):
            tcp_calls.append((address, port))
            return {
                "host": address, "port": port, "reachable": True, "latency_ms": 25,
                "attempts": 3, "failures": 0, "loss_pct": 0,
            }
        optimizer = InternetOptimizer(
            ping_runner=ping_runner,
            dns_probe=lambda address: {"server": address, "ok": True, "latency_ms": 12, "rcode": 0, "samples": [12, 12]},
            tcp_probe=tcp_probe,
            wifi_reader=lambda: {"available": True, "signal_pct": 90, "channel": 36, "radio_type": "802.11ac"},
            stats_reader=lambda _name: {"available": True, "rx_errors": 0, "tx_errors": 0, "rx_discards": 0, "tx_discards": 0},
        )
        result = optimizer.diagnose({
            "ok": True, "adapter": "Ethernet", "gateway": "192.168.1.1",
            "dns": "192.168.1.1", "status": "Up",
        })
        self.assertTrue(result["ok"])
        self.assertEqual({address for address, _port in tcp_calls}, {"1.1.1.1", "9.9.9.9"})
        self.assertTrue(all(count == 20 for _target, count in ping_counts))
        self.assertEqual(len(result["tcp_checks"]), 2)

    def test_wifi_parser_reads_localized_signal_and_channel_labels(self):
        output = "Name : Wi-Fi\nSignalstärke : 87 %\nKanal : 44\nFunktyp : 802.11ax"
        completed = subprocess.CompletedProcess(["netsh"], 0, output, "")
        optimizer = InternetOptimizer(command_runner=lambda _command, timeout=5: completed)
        result = optimizer._read_wifi_info()
        self.assertTrue(result["available"])
        self.assertEqual(result["signal_pct"], 87)
        self.assertEqual(result["channel"], 44)
        self.assertEqual(result["radio_type"], "802.11ax")

    def test_single_gateway_timeout_does_not_trigger_a_local_link_warning(self):
        ping_map = {
            "192.168.1.1": metric("192.168.1.1", avg=2, loss=8.3, jitter=0.5),
        }
        optimizer = self._build_optimizer(ping_map=ping_map)
        result = optimizer.diagnose({
            "ok": True, "adapter": "Ethernet", "gateway": "192.168.1.1",
            "dns": "192.168.1.1", "status": "Up",
        })
        ids = {item["id"] for item in result["findings"]}
        self.assertNotIn("local_link_quality", ids)

    def test_detects_gateway_loss_as_a_local_link_issue(self):
        ping_map = {"192.168.1.1": metric("192.168.1.1", avg=80, loss=16.7, jitter=25)}
        optimizer = self._build_optimizer(ping_map=ping_map)
        result = optimizer.diagnose({
            "ok": True, "adapter": "Ethernet", "gateway": "192.168.1.1",
            "dns": "192.168.1.1", "status": "Up",
        })
        ids = {item["id"] for item in result["findings"]}
        self.assertIn("local_link_quality", ids)
        self.assertNotIn("upstream_packet_loss", ids)

    def test_detects_upstream_jitter_when_gateway_is_stable(self):
        ping_map = {
            "1.1.1.1": metric("1.1.1.1", avg=42, loss=0, jitter=31),
            "8.8.8.8": metric("8.8.8.8", avg=48, loss=0, jitter=28),
            "9.9.9.9": metric("9.9.9.9", avg=44, loss=0, jitter=34),
        }
        optimizer = self._build_optimizer(ping_map=ping_map)
        result = optimizer.diagnose({
            "ok": True, "adapter": "Ethernet", "gateway": "192.168.1.1",
            "dns": "192.168.1.1", "status": "Up",
        })
        issue = next(item for item in result["findings"] if item["id"] == "upstream_jitter")
        self.assertEqual(issue["severity"], "warning")
        self.assertNotIn("local_link_quality", {item["id"] for item in result["findings"]})

    def test_detects_upstream_loss_when_gateway_is_clean_and_multiple_destinations_drop(self):
        ping_map = {
            "1.1.1.1": metric("1.1.1.1", avg=45, loss=16.7),
            "8.8.8.8": metric("8.8.8.8", avg=50, loss=16.7),
            "9.9.9.9": metric("9.9.9.9", avg=48, loss=16.7),
        }
        optimizer = self._build_optimizer(ping_map=ping_map)
        result = optimizer.diagnose({
            "ok": True, "adapter": "Ethernet", "gateway": "192.168.1.1",
            "dns": "192.168.1.1", "status": "Up",
        })
        ids = {item["id"] for item in result["findings"]}
        self.assertIn("upstream_packet_loss", ids)
        self.assertNotIn("local_link_quality", ids)

    def test_distinguishes_icmp_filtering_from_confirmed_packet_loss(self):
        no_reply = {
            host: metric(host, avg=None, loss=100, jitter=None, status="no_reply")
            for host in ("1.1.1.1", "8.8.8.8", "9.9.9.9")
        }
        tcp = {
            "1.1.1.1": {"host": "1.1.1.1", "port": 443, "reachable": True, "latency_ms": 22.0},
            "8.8.8.8": {"host": "8.8.8.8", "port": 443, "reachable": True, "latency_ms": 28.0},
        }
        optimizer = self._build_optimizer(ping_map=no_reply, tcp_map=tcp)
        result = optimizer.diagnose({
            "ok": True, "adapter": "Ethernet", "gateway": "192.168.1.1",
            "dns": "192.168.1.1", "status": "Up",
        })
        ids = {item["id"] for item in result["findings"]}
        self.assertIn("icmp_filtered", ids)
        self.assertNotIn("upstream_packet_loss", ids)

    def test_reports_unavailable_external_route_instead_of_false_healthy(self):
        no_reply = {
            host: metric(host, avg=None, loss=100, jitter=None, status="no_reply")
            for host in ("1.1.1.1", "8.8.8.8", "9.9.9.9")
        }
        tcp = {
            "1.1.1.1": {"host": "1.1.1.1", "port": 443, "reachable": False, "latency_ms": None},
            "8.8.8.8": {"host": "8.8.8.8", "port": 443, "reachable": False, "latency_ms": None},
        }
        optimizer = self._build_optimizer(ping_map=no_reply, tcp_map=tcp)
        result = optimizer.diagnose({
            "ok": True, "adapter": "Ethernet", "gateway": "192.168.1.1",
            "dns": "192.168.1.1", "status": "Up",
        })
        ids = {item["id"] for item in result["findings"]}
        self.assertIn("internet_probe_unavailable", ids)
        self.assertNotEqual(result["quality"], "good")

    def test_failed_ping_command_is_not_counted_as_gateway_packet_loss(self):
        ping_map = {
            "192.168.1.1": metric("192.168.1.1", avg=None, loss=100, jitter=None, status="error"),
            "1.1.1.1": metric("1.1.1.1", avg=None, loss=100, jitter=None, status="error"),
            "8.8.8.8": metric("8.8.8.8", avg=None, loss=100, jitter=None, status="error"),
            "9.9.9.9": metric("9.9.9.9", avg=None, loss=100, jitter=None, status="error"),
        }
        tcp = {
            "1.1.1.1": {"host": "1.1.1.1", "port": 443, "reachable": False, "latency_ms": None},
            "8.8.8.8": {"host": "8.8.8.8", "port": 443, "reachable": False, "latency_ms": None},
        }
        optimizer = self._build_optimizer(ping_map=ping_map, tcp_map=tcp)
        result = optimizer.diagnose({
            "ok": True, "adapter": "Ethernet", "gateway": "192.168.1.1",
            "dns": "192.168.1.1", "status": "Up",
        })
        ids = {item["id"] for item in result["findings"]}
        self.assertIn("internet_probe_unavailable", ids)
        self.assertNotIn("local_link_quality", ids)
        self.assertEqual(result["gateway"]["status"], "error")

    def test_gateway_parser_accepts_windows_multiple_gateway_values(self):
        self.assertEqual(
            InternetOptimizer._valid_ipv4("fe80::1, 192.168.1.1, 192.168.1.2"),
            "192.168.1.1",
        )
        self.assertEqual(InternetOptimizer._valid_ipv4("not-an-ip"), "")

    def test_detects_weak_wifi_signal(self):
        optimizer = self._build_optimizer(wifi={
            "available": True, "signal_pct": 28, "channel": 11, "radio_type": "802.11n",
        })
        result = optimizer.diagnose({
            "ok": True, "adapter": "Wi-Fi", "gateway": "192.168.1.1",
            "dns": "192.168.1.1", "status": "Up",
        })
        issue = next(item for item in result["findings"] if item["id"] == "weak_wifi_signal")
        self.assertEqual(issue["severity"], "critical")

    def test_detects_adapter_errors_that_increase_during_scan(self):
        snapshots = iter([
            {"available": True, "rx_errors": 4, "tx_errors": 2, "rx_discards": 1, "tx_discards": 0},
            {"available": True, "rx_errors": 5, "tx_errors": 2, "rx_discards": 3, "tx_discards": 0},
        ])
        optimizer = InternetOptimizer(
            ping_runner=lambda target, count, timeout: metric(target),
            dns_probe=lambda address: {"server": address, "ok": True, "latency_ms": 12.0, "rcode": 0},
            tcp_probe=lambda address, port: {"host": address, "port": port, "reachable": True, "latency_ms": 20},
            wifi_reader=lambda: {"available": False, "signal_pct": None},
            stats_reader=lambda name: dict(next(snapshots)),
        )
        result = optimizer.diagnose({
            "ok": True, "adapter": "Ethernet", "gateway": "192.168.1.1",
            "dns": "192.168.1.1", "status": "Up",
        })
        issue = next(item for item in result["findings"] if item["id"] == "adapter_errors")
        self.assertIn("1 خطای بسته", issue["detail"])
        self.assertIn("2 بسته", issue["detail"])

    def test_recommends_a_verified_dns_pair_only_when_materially_faster(self):
        dns_map = {
            "192.168.1.1": {"server": "192.168.1.1", "ok": True, "latency_ms": 280, "rcode": 0},
            "1.1.1.1": {"server": "1.1.1.1", "ok": True, "latency_ms": 12, "rcode": 0},
            "1.0.0.1": {"server": "1.0.0.1", "ok": True, "latency_ms": 14, "rcode": 0},
        }
        optimizer = self._build_optimizer(dns_map=dns_map)
        result = optimizer.diagnose({
            "ok": True, "adapter": "Ethernet", "gateway": "192.168.1.1",
            "dns": "192.168.1.1", "status": "Up",
        })
        recommendation = result["dns_recommendation"]
        self.assertEqual(recommendation["profile_id"], "cloudflare")
        self.assertEqual(recommendation["primary"], "1.1.1.1")
        self.assertEqual(recommendation["secondary"], "1.0.0.1")

    def test_does_not_recommend_dns_when_public_secondary_is_not_validated(self):
        dns_map = {
            "192.168.1.1": {"server": "192.168.1.1", "ok": False, "latency_ms": None, "rcode": None},
            "1.1.1.1": {"server": "1.1.1.1", "ok": True, "latency_ms": 12, "rcode": 0},
            "1.0.0.1": {"server": "1.0.0.1", "ok": False, "latency_ms": None, "rcode": None},
            "8.8.8.8": {"server": "8.8.8.8", "ok": False, "latency_ms": None, "rcode": None},
            "8.8.4.4": {"server": "8.8.4.4", "ok": False, "latency_ms": None, "rcode": None},
            "9.9.9.9": {"server": "9.9.9.9", "ok": False, "latency_ms": None, "rcode": None},
            "149.112.112.112": {"server": "149.112.112.112", "ok": False, "latency_ms": None, "rcode": None},
        }
        optimizer = self._build_optimizer(dns_map=dns_map)
        result = optimizer.diagnose({
            "ok": True, "adapter": "Ethernet", "gateway": "192.168.1.1",
            "dns": "192.168.1.1", "status": "Up",
        })
        self.assertIsNone(result["dns_recommendation"])

    def test_does_not_flag_a_fast_configured_dns_as_a_problem(self):
        dns_map = {
            "192.168.1.1": {"server": "192.168.1.1", "ok": True, "latency_ms": 8, "rcode": 0},
            "1.1.1.1": {"server": "1.1.1.1", "ok": True, "latency_ms": 14, "rcode": 0},
            "1.0.0.1": {"server": "1.0.0.1", "ok": True, "latency_ms": 16, "rcode": 0},
        }
        optimizer = self._build_optimizer(dns_map=dns_map)
        result = optimizer.diagnose({
            "ok": True, "adapter": "Ethernet", "gateway": "192.168.1.1",
            "dns": "192.168.1.1", "status": "Up",
        })
        self.assertFalse(any(item["id"] == "dns_resolver_slow" for item in result["findings"]))
        self.assertIsNone(result["dns_recommendation"])

    def test_dns_comparison_can_return_a_recommendation_without_marking_active_connection_bad(self):
        dns_map = {
            "192.168.1.1": {"server": "192.168.1.1", "ok": True, "latency_ms": 120, "rcode": 0},
            "1.1.1.1": {"server": "1.1.1.1", "ok": True, "latency_ms": 10, "rcode": 0},
            "1.0.0.1": {"server": "1.0.0.1", "ok": True, "latency_ms": 11, "rcode": 0},
        }
        optimizer = self._build_optimizer(dns_map=dns_map)
        result = optimizer.diagnose({
            "ok": True, "adapter": "Ethernet", "gateway": "192.168.1.1",
            "dns": "192.168.1.1", "status": "Up",
        })
        self.assertEqual(result["quality"], "good")
        self.assertIsNotNone(result["dns_recommendation"])

    def test_progress_callback_reports_completion(self):
        progress = []
        optimizer = self._build_optimizer(progress=progress.append)
        result = optimizer.diagnose({
            "ok": True, "adapter": "Ethernet", "gateway": "192.168.1.1",
            "dns": "192.168.1.1", "status": "Up",
        })
        self.assertTrue(result["ok"])
        self.assertEqual(progress[-1]["progress"], 100)
        self.assertEqual(progress[-1]["phase"], "complete")

    def test_cancelled_before_measurement_returns_without_running_probes(self):
        import threading
        event = threading.Event()
        event.set()
        ping_runner = Mock()
        optimizer = InternetOptimizer(ping_runner=ping_runner, cancel_event=event)
        result = optimizer.diagnose({
            "ok": True, "adapter": "Ethernet", "gateway": "192.168.1.1",
            "dns": "192.168.1.1", "status": "Up",
        })
        self.assertTrue(result["cancelled"])
        ping_runner.assert_not_called()

    def test_unknown_or_missing_gateway_is_not_passed_to_ping(self):
        pinged = []
        optimizer = InternetOptimizer(
            ping_runner=lambda target, count, timeout: (pinged.append(target) or metric(target)),
            dns_probe=lambda address: {"server": address, "ok": True, "latency_ms": 10, "rcode": 0},
            wifi_reader=lambda: {"available": False, "signal_pct": None},
            stats_reader=lambda _name: {"available": False},
        )
        result = optimizer.diagnose({
            "ok": True, "adapter": "Ethernet", "gateway": "not-an-ip",
            "dns": "192.168.1.1", "status": "Up",
        })
        self.assertNotIn("not-an-ip", pinged)
        self.assertTrue(result["ok"])

    def test_dns_probe_uses_connected_udp_socket_and_validates_transaction_id(self):
        client = Mock()
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        response = bytearray(12)
        response[0:2] = b"\x12\x34"
        response[2:4] = bytes((0x81, 0x80))
        response[4:6] = bytes((0, 1))
        response[6:8] = bytes((0, 1))
        client.recv.return_value = bytes(response)
        with patch.object(optimizer_module.socket, "socket", return_value=client):
            with patch.object(optimizer_module.secrets, "token_bytes", return_value=b"\x12\x34"):
                with patch.object(optimizer_module.time, "perf_counter", side_effect=[1.0, 1.015]):
                    result = InternetOptimizer()._probe_dns_once("1.1.1.1")
        self.assertTrue(result["ok"])
        self.assertEqual(result["latency_ms"], 15.0)
        client.connect.assert_called_once_with(("1.1.1.1", 53))
        client.send.assert_called_once()

    def test_dns_probe_rejects_success_flags_without_an_answer(self):
        client = Mock()
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        response = bytearray(12)
        response[0:2] = b"\x12\x34"
        response[2:4] = bytes((0x81, 0x80))
        response[4:6] = bytes((0, 1))
        response[6:8] = bytes((0, 0))
        client.recv.return_value = bytes(response)
        with patch.object(optimizer_module.socket, "socket", return_value=client):
            with patch.object(optimizer_module.secrets, "token_bytes", return_value=b"\x12\x34"):
                with patch.object(optimizer_module.time, "perf_counter", side_effect=[1.0, 1.015]):
                    result = InternetOptimizer()._probe_dns_once("1.1.1.1")
        self.assertFalse(result["ok"])

    def test_adapter_statistics_reject_control_characters_before_powershell(self):
        commands = []
        optimizer = InternetOptimizer(
            command_runner=lambda command, timeout=12: (
                commands.append(command) or subprocess.CompletedProcess(command, 0, "{}", "")
            )
        )
        result = optimizer._read_adapter_stats("Wi-Fi\n'; Get-Process")
        self.assertFalse(result["available"])
        self.assertEqual(commands, [])

    def test_power_shell_adapter_name_is_escaped_before_read_only_query(self):
        commands = []
        def runner(command, timeout=12):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, '{"rx_errors":0,"tx_errors":0,"rx_discards":0,"tx_discards":0}', "")
        optimizer = InternetOptimizer(command_runner=runner)
        stats = optimizer._read_adapter_stats("Wi-Fi'; Get-Process")
        self.assertTrue(stats["available"])
        joined = " ".join(commands[0])
        self.assertIn("Wi-Fi''; Get-Process", joined)
        self.assertIn("Get-NetAdapterStatistics", joined)


if __name__ == "__main__":
    unittest.main()
