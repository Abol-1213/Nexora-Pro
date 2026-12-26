"""Evidence-based Windows internet diagnostics for NEXORA PRO.

This module deliberately separates local-link, Internet-path, DNS and Wi-Fi
measurements. It never labels a failed ICMP echo as packet loss when TCP
connectivity shows that the endpoint is reachable.
"""
from __future__ import annotations

import concurrent.futures
import ipaddress
import json
import logging
import re
import socket
import statistics
import subprocess
import secrets
import struct
import time
from typing import Callable, Optional


PUBLIC_TARGETS = (
    {"name": "Cloudflare", "ip": "1.1.1.1", "port": 443},
    {"name": "Google", "ip": "8.8.8.8", "port": 443},
    {"name": "Quad9", "ip": "9.9.9.9", "port": 443},
)

DNS_PROFILES = {
    "cloudflare": {
        "id": "cloudflare",
        "name": "Cloudflare DNS",
        "primary": "1.1.1.1",
        "secondary": "1.0.0.1",
    },
    "google": {
        "id": "google",
        "name": "Google Public DNS",
        "primary": "8.8.8.8",
        "secondary": "8.8.4.4",
    },
    "quad9": {
        "id": "quad9",
        "name": "Quad9 DNS",
        "primary": "9.9.9.9",
        "secondary": "149.112.112.112",
    },
}


def _metric_template(target: str, sent: int) -> dict:
    return {
        "target": str(target),
        "sent": int(sent),
        "received": 0,
        "loss_pct": 100.0,
        "avg_ms": None,
        "min_ms": None,
        "max_ms": None,
        "jitter_ms": None,
        "samples": [],
        "status": "unavailable",
        "error": "",
    }


def parse_ping_result(output: str, target: str = "", sent: int = 20) -> dict:
    """Parse Windows ping output across common English/German/French/Spanish locales."""
    text = str(output or "")
    times = []
    time_pattern = re.compile(
        r"\b(?:time|zeit|temps|tiempo|زمان)\s*(?:=)?\s*([=<])?\s*"
        r"(\d+(?:[.,]\d+)?)\s*ms\b",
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

    result = _metric_template(target, sent)
    if loss_match:
        loss = max(0.0, min(100.0, float(loss_match.group(1))))
    elif times:
        loss = max(0.0, min(100.0, round((sent - min(sent, len(times))) * 100.0 / max(1, sent), 1)))
    else:
        loss = 100.0

    result["loss_pct"] = loss
    result["received"] = (
        max(0, min(sent, round(sent * (100.0 - loss) / 100.0)))
        if loss_match else min(sent, len(times))
    )
    result["samples"] = [round(value, 1) for value in times[:sent]]
    if times:
        result["avg_ms"] = round(statistics.mean(times), 1)
        result["min_ms"] = round(min(times), 1)
        result["max_ms"] = round(max(times), 1)
        result["jitter_ms"] = round(
            statistics.mean(abs(times[index] - times[index - 1]) for index in range(1, len(times))),
            1,
        ) if len(times) > 1 else 0.0
        result["status"] = "ok" if loss == 0 else "degraded"
    elif loss == 100:
        result["status"] = "no_reply"
    else:
        # Windows can report aggregate replies even when individual reply text
        # differs from the locales recognized above. Preserve packet accounting.
        result["received"] = max(0, round(sent * (100.0 - loss) / 100.0))
        result["status"] = "reply_without_samples"
    return result


def _default_command_runner(command, timeout=12):
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=timeout,
        check=False,
    )


class InternetOptimizer:
    """Run bounded, read-only network measurements and produce evidence-based findings."""

    def __init__(
        self,
        command_runner: Optional[Callable] = None,
        progress_callback: Optional[Callable] = None,
        cancel_event=None,
        ping_runner: Optional[Callable] = None,
        dns_probe: Optional[Callable] = None,
        tcp_probe: Optional[Callable] = None,
        wifi_reader: Optional[Callable] = None,
        stats_reader: Optional[Callable] = None,
    ):
        self.command_runner = command_runner or _default_command_runner
        self.progress_callback = progress_callback or (lambda _update: None)
        self.cancel_event = cancel_event
        self.ping_runner = ping_runner or self._ping
        self.dns_probe = dns_probe or self._probe_dns_server
        self.tcp_probe = tcp_probe or self._probe_tcp
        self.wifi_reader = wifi_reader or self._read_wifi_info
        self.stats_reader = stats_reader or self._read_adapter_stats

    def _cancelled(self) -> bool:
        return bool(self.cancel_event and self.cancel_event.is_set())

    def _progress(self, phase: str, percent: int, message: str):
        self.progress_callback({
            "phase": str(phase),
            "progress": max(0, min(100, int(percent))),
            "message": str(message),
        })

    def _run_command(self, command, timeout=12):
        return self.command_runner(command, timeout=timeout)

    def _ping(self, target: str, count: int = 20, timeout_ms: int = 850) -> dict:
        try:
            completed = self._run_command(
                ["ping", "-n", str(count), "-w", str(timeout_ms), "-4", str(target)],
                timeout=(count * timeout_ms / 1000.0) + 5.0,
            )
            output = (getattr(completed, "stdout", "") or "") + "\n" + (getattr(completed, "stderr", "") or "")
            result = parse_ping_result(output, target, count)
            if getattr(completed, "returncode", 0) not in (0, 1) and not result["samples"]:
                result["error"] = "ping command returned a non-zero status"
                result["status"] = "error"
            return result
        except (OSError, subprocess.SubprocessError, TimeoutError) as exc:
            result = _metric_template(target, count)
            result["error"] = type(exc).__name__
            result["status"] = "error"
            logging.warning("Internet optimization ping failed for %s: %s", target, exc)
            return result

    @staticmethod
    def _encode_dns_name(hostname: str) -> bytes:
        labels = str(hostname).strip(".").split(".")
        encoded = bytearray()
        for label in labels:
            raw = label.encode("ascii")
            if not raw or len(raw) > 63:
                raise ValueError("Invalid DNS label")
            encoded.append(len(raw))
            encoded.extend(raw)
        encoded.append(0)
        return bytes(encoded)

    def _probe_dns_once(self, address: str, timeout: float = 1.25) -> dict:
        try:
            parsed = ipaddress.ip_address(str(address))
            family = socket.AF_INET6 if parsed.version == 6 else socket.AF_INET
            destination = (str(parsed), 53, 0, 0) if family == socket.AF_INET6 else (str(parsed), 53)
            transaction_id = int.from_bytes(secrets.token_bytes(2), "big")
            query = (
                struct.pack("!HHHHHH", transaction_id, 0x0100, 1, 0, 0, 0)
                + self._encode_dns_name("example.com")
                + struct.pack("!HH", 1, 1)
            )
            with socket.socket(family, socket.SOCK_DGRAM) as client:
                client.settimeout(timeout)
                client.connect(destination)
                started = time.perf_counter()
                client.send(query)
                response = client.recv(2048)
                elapsed = (time.perf_counter() - started) * 1000.0
            if len(response) < 12:
                raise ValueError("DNS response is incomplete")
            response_id, flags = struct.unpack("!HH", response[:4])
            question_count, answer_count = struct.unpack("!HH", response[4:8])
            rcode = int(flags & 0x000F)
            if response_id != transaction_id or not (flags & 0x8000):
                raise ValueError("DNS response did not match the query")
            if question_count < 1 or rcode != 0 or answer_count < 1:
                raise ValueError("DNS response contained no successful answer")
            return {
                "ok": True,
                "latency_ms": round(elapsed, 1),
                "rcode": rcode,
                "answer_count": answer_count,
                "host": str(parsed),
            }
        except (OSError, ValueError, UnicodeError) as exc:
            return {"ok": False, "latency_ms": None, "rcode": None, "host": str(address), "error": type(exc).__name__}

    def _probe_dns_server(self, address: str, attempts: int = 2) -> dict:
        samples = []
        rcodes = []
        for _ in range(max(1, min(3, int(attempts)))):
            if self._cancelled():
                break
            result = self._probe_dns_once(address)
            if result.get("ok"):
                samples.append(float(result["latency_ms"]))
                rcodes.append(int(result.get("rcode", 0)))
        return {
            "server": str(address),
            "ok": bool(samples),
            "latency_ms": round(statistics.median(samples), 1) if samples else None,
            "samples": [round(value, 1) for value in samples],
            "rcode": rcodes[-1] if rcodes else None,
        }

    @staticmethod
    def _probe_tcp(address: str, port: int = 443, timeout: float = 2.0, attempts: int = 3) -> dict:
        samples = []
        failures = 0
        errors = []
        total_attempts = max(1, min(5, int(attempts)))
        for attempt in range(total_attempts):
            started = time.perf_counter()
            try:
                with socket.create_connection((str(address), int(port)), timeout=timeout):
                    samples.append((time.perf_counter() - started) * 1000.0)
            except OSError as exc:
                failures += 1
                errors.append(type(exc).__name__)
            if attempt + 1 < total_attempts:
                time.sleep(0.12)
        avg = round(statistics.mean(samples), 1) if samples else None
        jitter = round(statistics.mean(abs(b - a) for a, b in zip(samples, samples[1:])), 1) if len(samples) > 1 else None
        return {
            "host": str(address), "port": int(port),
            "reachable": len(samples) >= 1, "latency_ms": avg,
            "jitter_ms": jitter, "attempts": total_attempts, "failures": failures,
            "loss_pct": round(failures * 100.0 / total_attempts, 1),
            "samples": [round(value, 1) for value in samples],
            "error": errors[0] if errors and not samples else "",
        }

    def _read_wifi_info(self) -> dict:
        try:
            result = self._run_command(["netsh", "wlan", "show", "interfaces"], timeout=5)
            output = (getattr(result, "stdout", "") or "") + "\n" + (getattr(result, "stderr", "") or "")
            signal_match = re.search(
                r"^\s*(?:Signal|Signalstärke|Signal strength|Strength|قدرت سیگنال|سیگنال)\s*:\s*(\d+)\s*%",
                output, re.IGNORECASE | re.MULTILINE,
            )
            channel_match = re.search(
                r"^\s*(?:Channel|Kanal|کانال)\s*:\s*(\d+)\s*$",
                output, re.IGNORECASE | re.MULTILINE,
            )
            radio_match = re.search(
                r"^\s*(?:Radio type|Funktyp|Typ de radio|نوع رادیو|نوع شبکه بی‌سیم)\s*:\s*(.+?)\s*$",
                output, re.IGNORECASE | re.MULTILINE,
            )
            signal = int(signal_match.group(1)) if signal_match else None
            channel = int(channel_match.group(1)) if channel_match else None
            radio = radio_match.group(1).strip() if radio_match else ""
            return {
                "available": signal is not None or channel is not None or bool(radio),
                "signal_pct": signal,
                "channel": channel,
                "radio_type": radio,
            }
        except (OSError, subprocess.SubprocessError, ValueError):
            return {"available": False, "signal_pct": None, "channel": None, "radio_type": ""}

    def _read_adapter_stats(self, adapter_name: str) -> dict:
        name = str(adapter_name or "").replace("'", "''")
        if not name or len(name) > 128 or any(ord(char) < 32 or ord(char) == 127 for char in name):
            return {"available": False}
        script = f"""
$ErrorActionPreference = 'Stop'
$name = '{name}'
$s = Get-NetAdapterStatistics -Name $name -ErrorAction Stop
[pscustomobject]@{{
  rx_errors = [long]$s.ReceivedPacketErrors
  tx_errors = [long]$s.OutboundPacketErrors
  rx_discards = [long]$s.ReceivedDiscardedPackets
  tx_discards = [long]$s.OutboundDiscardedPackets
}} | ConvertTo-Json -Compress
"""
        try:
            result = self._run_command(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                timeout=6,
            )
            if getattr(result, "returncode", 1) != 0 or not str(getattr(result, "stdout", "") or "").strip():
                return {"available": False}
            data = json.loads(result.stdout.strip())
            keys = ("rx_errors", "tx_errors", "rx_discards", "tx_discards")
            return {"available": True, **{key: max(0, int(data.get(key, 0) or 0)) for key in keys}}
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, json.JSONDecodeError):
            return {"available": False}

    @staticmethod
    def _valid_ipv4(value: str) -> str:
        for token in re.split(r"[\s,;]+", str(value or "").strip()):
            try:
                parsed = ipaddress.ip_address(token.strip("[]"))
            except ValueError:
                continue
            if parsed.version == 4 and not parsed.is_unspecified:
                return str(parsed)
        return ""

    @staticmethod
    def _dns_addresses(value: str):
        addresses = []
        for token in re.split(r"[\s,;]+", str(value or "").strip()):
            if not token:
                continue
            try:
                parsed = ipaddress.ip_address(token.strip("[]"))
            except ValueError:
                continue
            if parsed.is_unspecified or parsed.is_loopback or parsed.is_multicast or parsed.is_link_local:
                continue
            if str(parsed) not in addresses:
                addresses.append(str(parsed))
        return addresses[:3]

    @staticmethod
    def _counter_delta(before: dict, after: dict) -> dict:
        keys = ("rx_errors", "tx_errors", "rx_discards", "tx_discards")
        if not before.get("available") or not after.get("available"):
            return {"available": False}
        return {
            "available": True,
            **{key: max(0, int(after.get(key, 0)) - int(before.get(key, 0))) for key in keys},
        }

    @staticmethod
    def _build_findings(
        gateway: dict,
        public_metrics: list,
        tcp_checks: list,
        wifi: dict,
        adapter_delta: dict,
        configured_dns: list,
        dns_metrics: list,
        public_dns_metrics: list,
    ):
        findings = []
        recommendations = []
        gateway_status = str(gateway.get("status", "")) if gateway else ""
        gateway_has_metrics = gateway_status in ("ok", "degraded", "reply_without_samples")
        gateway_loss = float(gateway.get("loss_pct", 0)) if gateway_has_metrics else None
        gateway_avg = gateway.get("avg_ms") if gateway_has_metrics else None
        gateway_jitter = gateway.get("jitter_ms") if gateway_has_metrics else None
        wifi_signal = wifi.get("signal_pct")
        is_wifi = bool(wifi.get("is_wifi"))

        gateway_degraded = False
        if gateway_has_metrics:
            latency_limit = 35.0 if is_wifi else 18.0
            gateway_degraded = (
                (gateway_loss is not None and gateway_loss >= 16.0)
                or (gateway_avg is not None and gateway_avg > latency_limit)
                or (gateway_jitter is not None and gateway_jitter > 12.0)
            )
        elif gateway_status == "no_reply":
            findings.append({
                "id": "gateway_icmp_unanswered",
                "severity": "info",
                "title": "روتر به درخواست Ping پاسخ نداد",
                "detail": "بعضی روترها پاسخ ICMP را محدود می‌کنند؛ به همین دلیل این نتیجه به‌تنهایی اثبات Packet Loss در شبکهٔ محلی نیست.",
                "action": "",
            })
        elif gateway:
            findings.append({
                "id": "gateway_probe_unavailable",
                "severity": "info",
                "title": "اندازه‌گیری Gateway قابل اتکا نبود",
                "detail": "فرمان یا ابزار اندازه‌گیری Gateway نتیجهٔ معتبر نداد؛ این مورد به‌عنوان Packet Loss محلی محاسبه نشده است.",
                "action": "",
            })

        if gateway_degraded:
            pieces = []
            if gateway_loss:
                pieces.append(f"{gateway_loss:g}% از بسته‌های آزمایشی به Gateway پاسخ نگرفتند")
            if gateway_avg is not None:
                pieces.append(f"میانگین تأخیر Gateway برابر {gateway_avg:g} ms بود")
            if gateway_jitter is not None and gateway_jitter > 12:
                pieces.append(f"Jitter محلی {gateway_jitter:g} ms بود")
            findings.append({
                "id": "local_link_quality",
                "severity": "critical" if (gateway_loss or 0) >= 20 or (gateway_avg or 0) > (70 if is_wifi else 45) else "warning",
                "title": "ناپایداری در شبکهٔ محلی",
                "detail": "؛ ".join(pieces) or "کیفیت پاسخ Gateway پایین‌تر از محدودهٔ معمول بود.",
                "action": "local_network",
            })
            recommendations.append("مودم/روتر و اتصال محلی را بررسی کنید؛ برای Wi‑Fi، فاصله، مانع فیزیکی و شلوغی کانال می‌تواند علت باشد. اتصال کابلی بهترین آزمون مقایسه‌ای است.")

        if is_wifi and wifi_signal is not None and wifi_signal < 55:
            findings.append({
                "id": "weak_wifi_signal",
                "severity": "critical" if wifi_signal < 35 else "warning",
                "title": "قدرت سیگنال Wi‑Fi پایین است",
                "detail": f"ویندوز قدرت سیگنال را {wifi_signal}% گزارش کرده است؛ افت سیگنال می‌تواند باعث تأخیر متغیر و ارسال مجدد فریم‌ها شود.",
                "action": "wifi_signal",
            })
            recommendations.append("برای کاهش نوسان Wi‑Fi، به مودم نزدیک‌تر شوید، باند 5 GHz را در صورت پوشش مناسب امتحان کنید یا با کابل Ethernet مقایسه بگیرید.")

        if adapter_delta.get("available"):
            errors = sum(adapter_delta.get(key, 0) for key in ("rx_errors", "tx_errors"))
            discards = sum(adapter_delta.get(key, 0) for key in ("rx_discards", "tx_discards"))
            if errors or discards:
                findings.append({
                    "id": "adapter_errors",
                    "severity": "warning",
                    "title": "خطای رابط شبکه حین تست ثبت شد",
                    "detail": f"در طول بررسی {errors} خطای بسته و {discards} بستهٔ دورریخته‌شده در شمارندهٔ کارت شبکه ثبت شد.",
                    "action": "adapter",
                })
                recommendations.append("درایور کارت شبکه و کابل/اتصال آن را بررسی کنید؛ اگر خطاها تکرار می‌شوند، نسخهٔ رسمی درایور سازنده را نصب کنید.")

        valid_public = [row for row in public_metrics if row.get("status") in ("ok", "degraded", "reply_without_samples")]
        loss_rows = [row for row in valid_public if float(row.get("loss_pct", 0)) >= 10.0]
        elevated_rows = [row for row in valid_public if row.get("avg_ms") is not None and float(row["avg_ms"]) >= 80.0]
        jitter_rows = [
            row for row in valid_public
            if row.get("jitter_ms") is not None and float(row["jitter_ms"]) >= 15.0
        ]
        tcp_reachable = any(item.get("reachable") for item in tcp_checks)
        valid_icmp_statuses = ("ok", "degraded", "reply_without_samples")
        all_public_no_icmp = bool(public_metrics) and all(
            row.get("status") not in valid_icmp_statuses for row in public_metrics
        )

        if all_public_no_icmp and tcp_reachable:
            findings.append({
                "id": "icmp_filtered",
                "severity": "info",
                "title": "پاسخ ICMP قابل اندازه‌گیری نبود",
                "detail": "Ping به مقصدهای عمومی پاسخ معتبر نداد، اما اتصال TCP برقرار شد. ممکن است ICMP فیلتر شده یا ابزار Ping محدود باشد؛ این وضعیت را نباید Packet Loss قطعی اینترنت حساب کرد.",
                "action": "",
            })
        elif all_public_no_icmp and not tcp_reachable:
            findings.append({
                "id": "internet_probe_unavailable",
                "severity": "warning",
                "title": "دسترسی به مقصدهای بیرونی قابل تأیید نشد",
                "detail": "مقصدهای عمومی به Ping پاسخ ندادند و اتصال TCP آزمایشی نیز برقرار نشد؛ ممکن است مسیر اینترنت، فایروال یا سیاست شبکه این آزمون‌ها را محدود کرده باشد.",
                "action": "upstream",
            })
            recommendations.append("اتصال را با یک وب‌سایت یا شبکهٔ دیگر مقایسه کنید؛ اگر فقط این برنامه مقصدها را نمی‌بیند، فایروال یا محدودیت شبکه را بررسی کنید.")
        elif len(loss_rows) >= 2 and not gateway_degraded:
            mean_loss = round(statistics.mean(float(row["loss_pct"]) for row in loss_rows), 1)
            tcp_with_attempts = [item for item in tcp_checks if int(item.get("attempts") or 0) > 0]
            tcp_clean = bool(tcp_with_attempts) and all(
                int(item.get("failures") or 0) == 0 for item in tcp_with_attempts
            )
            if tcp_clean:
                findings.append({
                    "id": "icmp_loss_unconfirmed",
                    "severity": "info",
                    "title": "افت پاسخ ICMP در ترافیک عادی تأیید نشد",
                    "detail": f"در آزمون ICMP میانگین {mean_loss}% پاسخ از دست رفت، اما اتصال‌های تکراری TCP/443 در مقصدهای بررسی‌شده بدون شکست برقرار شدند؛ افت بسته برای ترافیک برنامه هنوز تأیید نشده است",
                    "action": "",
                })
            else:
                findings.append({
                    "id": "upstream_packet_loss",
                    "severity": "critical" if mean_loss >= 20 else "warning",
                    "title": "افت بسته در مسیر اینترنت مشاهده شد",
                    "detail": f"در {len(loss_rows)} مقصد مستقل، میانگین {mean_loss}% پاسخ ICMP از دست رفت و آزمون‌های TCP نیز کاملاً پایدار نبودند؛ اختلال در مسیر WAN یا ISP محتمل است",
                    "action": "upstream",
                })
                recommendations.append("این افت پاسخ در آزمون‌های مستقل تکرار شد؛ گزارش سنجش را برای بررسی مسیر WAN به اپراتور اینترنت ارائه کنید")
        elif len(jitter_rows) >= 2 and not gateway_degraded:
            median_jitter = round(statistics.median(float(row["jitter_ms"]) for row in jitter_rows), 1)
            findings.append({
                "id": "upstream_jitter",
                "severity": "critical" if median_jitter >= 35.0 else "warning",
                "title": "نوسان تأخیر در مسیر اینترنت بالاست",
                "detail": f"Jitter میانه در {len(jitter_rows)} مقصد مستقل {median_jitter} ms بود، درحالی‌که Gateway محلی مشکل واضحی نشان نداد. بار صف مودم/روتر یا مسیر ISP می‌تواند عامل باشد.",
                "action": "upstream",
            })
            recommendations.append("برای بررسی نوسان، دانلود و آپلود هم‌زمان و همگام‌سازی ابری را موقتاً متوقف و اسکن را تکرار کنید؛ نتیجه را با اتصال کابلی مقایسه کنید. DNS معمولاً Jitter مسیر را برطرف نمی‌کند.")
        elif len(elevated_rows) >= 2 and not gateway_degraded:
            median_latency = round(statistics.median(float(row["avg_ms"]) for row in elevated_rows), 1)
            findings.append({
                "id": "upstream_latency",
                "severity": "warning",
                "title": "تأخیر مسیر اینترنت بالاست",
                "detail": f"حداقل دو مقصد عمومی میانگین تأخیر {median_latency} ms یا بیشتر داشتند، درحالی‌که مشکل Gateway محلی تأیید نشد.",
                "action": "upstream",
            })
            recommendations.append("مسیر‌دهی ISP، بار مودم و مصرف هم‌زمان پهنای باند را بررسی کنید. تغییر DNS به‌تنهایی پینگِ یک اتصال فعال را پایین نمی‌آورد.")
        elif len(loss_rows) == 1:
            findings.append({
                "id": "single_route_loss",
                "severity": "info",
                "title": "افت پاسخ در یک مقصد دیده شد",
                "detail": "فقط یک مقصد عمومی پاسخ ناقص داد؛ ممکن است محدودیت ICMP یا مشکل همان مسیر باشد. برای تأیید، تست را در زمان دیگری تکرار کنید.",
                "action": "",
            })

        configured_good = [row for row in dns_metrics if row.get("ok") and row.get("rcode") == 0]
        public_good = [row for row in public_dns_metrics if row.get("ok") and row.get("rcode") == 0]
        configured_latency = min((float(row["latency_ms"]) for row in configured_good), default=None)
        best_public = min(public_good, key=lambda row: float(row["latency_ms"]), default=None)
        current_dns_problem = not configured_good or (configured_latency is not None and configured_latency >= 150.0)

        recommendation = None
        if best_public:
            profile = DNS_PROFILES.get(str(best_public.get("profile_id") or ""))
            if profile:
                primary_probe = next(
                    (row for row in public_dns_metrics if row.get("server") == profile["primary"] and row.get("ok") and row.get("rcode") == 0),
                    None,
                )
                secondary_probe = next(
                    (row for row in public_dns_metrics if row.get("server") == profile["secondary"] and row.get("ok") and row.get("rcode") == 0),
                    None,
                )
                public_pair_latency = (
                    round(statistics.mean([float(primary_probe["latency_ms"]), float(secondary_probe["latency_ms"])]), 1)
                    if primary_probe and secondary_probe else None
                )
                materially_faster = (
                    configured_latency is None
                    or (configured_latency - float(primary_probe["latency_ms"] if primary_probe else 9999)) >= 45.0
                )
                if primary_probe and secondary_probe and materially_faster:
                    recommendation = {
                        "profile_id": profile["id"],
                        "name": profile["name"],
                        "primary": profile["primary"],
                        "secondary": profile["secondary"],
                        "measured_primary_ms": float(primary_probe["latency_ms"]),
                        "measured_pair_ms": public_pair_latency,
                        "reason": (
                            "DNS فعلی پاسخ معتبر نداد"
                            if not configured_good
                            else f"DNS فعلی {configured_latency:g} ms و DNS پیشنهادی {float(primary_probe['latency_ms']):g} ms پاسخ داد"
                        ),
                    }

        if current_dns_problem:
            findings.append({
                "id": "dns_resolver_slow",
                "severity": "warning" if configured_good else "critical",
                "title": "پاسخ‌گویی DNS فعلی مشکل دارد",
                "detail": (
                    "هیچ‌یک از DNSهای تنظیم‌شده به پرس‌وجوی واقعی DNS پاسخ معتبر ندادند."
                    if not configured_good
                    else f"سریع‌ترین DNS فعلی {configured_latency:g} ms زمان برد؛ این مقدار برای پاسخ DNS بالا است."
                ),
                "action": "dns" if recommendation else "",
            })
            if recommendation:
                recommendations.append("یک جفت DNS جایگزین در همین اسکن پاسخ معتبر و سریع‌تری داد؛ فقط پس از تأیید شما جایگزین می‌شود. این کار بیشتر روی بازشدن نام دامنه و شروع اتصال اثر دارد، نه پینگِ جریان بازی که از قبل برقرار شده است.")
            else:
                recommendations.append("DNS فعلی کند یا بی‌پاسخ بود، اما هیچ جفت DNS جایگزین در این اسکن به‌اندازهٔ کافی پاسخ معتبر نداد؛ برنامه IP حدسی پیشنهاد نمی‌کند. سرویس DNS شبکه یا محدودیت UDP/53 را بررسی کنید.")
        elif recommendation:
            recommendations.append(f"{recommendation['name']} در تست فعلی از DNS تنظیم‌شده سریع‌تر پاسخ داد؛ تغییر آن اختیاری است و ممکن است روی DNS سفارشی شبکه اثر بگذارد.")

        if not findings:
            findings.append({
                "id": "connection_healthy",
                "severity": "success",
                "title": "مشکل مشخصی در آزمون‌های انجام‌شده پیدا نشد",
                "detail": "Gateway، مقصدهای عمومی و DNS در محدودهٔ قابل‌قبول پاسخ دادند. این نتیجه تضمین‌کنندهٔ پینگ سرور بازی نیست.",
                "action": "",
            })

        weights = {"critical": 26, "warning": 12, "info": 0, "success": 0}
        score = max(0, 100 - sum(weights.get(item.get("severity"), 0) for item in findings))
        if any(item.get("severity") == "critical" for item in findings):
            quality = "poor"
        elif any(item.get("severity") == "warning" for item in findings):
            quality = "degraded"
        else:
            quality = "good"
        return findings, recommendations, recommendation, score, quality

    def diagnose(self, adapter_info: dict) -> dict:
        """Measure local gateway, multiple Internet endpoints, DNS and interface health."""
        started = time.time()
        adapter_info = dict(adapter_info or {})
        adapter_name = str(adapter_info.get("adapter") or "")
        gateway_ip = self._valid_ipv4(adapter_info.get("gateway", ""))
        configured_dns = self._dns_addresses(adapter_info.get("dns", ""))

        if self._cancelled():
            return {"ok": False, "cancelled": True, "msg": "بررسی متوقف شد"}

        self._progress("local", 8, "در حال بررسی کارت شبکه و شاخص‌های محلی")
        stats_before = self.stats_reader(adapter_name)
        is_wifi = bool(re.search(r"wi.?fi|wireless|wlan|drahtlos", adapter_name, re.IGNORECASE))
        wifi = (self.wifi_reader() or {}) if is_wifi else {
            "available": False, "signal_pct": None, "channel": None,
            "radio_type": "", "is_wifi": False,
        }
        wifi.setdefault("available", False)
        wifi.setdefault("signal_pct", None)
        wifi.setdefault("channel", None)
        wifi.setdefault("radio_type", "")
        wifi["is_wifi"] = is_wifi

        targets = list(PUBLIC_TARGETS)
        ping_jobs = {}
        if gateway_ip:
            ping_jobs["gateway"] = ("دروازهٔ شبکه", gateway_ip)
        for target in targets:
            ping_jobs[target["ip"]] = (target["name"], target["ip"])

        self._progress("latency", 20, "در حال سنجش Gateway و چند مقصد مستقل اینترنت")
        ping_results = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            futures = {
                executor.submit(self.ping_runner, ip, 20, 850): (key, name, ip)
                for key, (name, ip) in ping_jobs.items()
            }
            total = len(futures)
            finished = 0
            for future in concurrent.futures.as_completed(futures):
                key, name, ip = futures[future]
                try:
                    metric = future.result()
                except Exception as exc:
                    logging.exception("Ping worker failed for %s", ip)
                    metric = _metric_template(ip, 20)
                    metric["error"] = type(exc).__name__
                    metric["status"] = "error"
                metric.setdefault("target", ip)
                metric.setdefault("sent", 20)
                metric.setdefault("received", 0)
                metric.setdefault("loss_pct", 100.0)
                metric.setdefault("avg_ms", None)
                metric.setdefault("jitter_ms", None)
                metric.setdefault("status", "unavailable")
                metric["name"] = name
                ping_results[key] = metric
                finished += 1
                self._progress(
                    "latency",
                    20 + int(28 * finished / max(1, total)),
                    f"اندازه‌گیری پاسخ شبکه: {finished} از {total}",
                )

        if self._cancelled():
            return {"ok": False, "cancelled": True, "msg": "بررسی متوقف شد"}

        gateway = ping_results.get("gateway")
        public_metrics = [ping_results[target["ip"]] for target in targets if target["ip"] in ping_results]

        self._progress("reachability", 52, "در حال تفکیک محدودیت ICMP از قطع واقعی مسیر")
        # Always measure TCP as a second transport signal, including when ICMP replies exist.
        tcp_targets = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            tcp_targets = list(executor.map(
                lambda target: self.tcp_probe(target["ip"], target["port"]),
                (targets[0], targets[-1]),
            ))

        self._progress("dns", 64, "در حال ارسال پرس‌وجوی واقعی به DNSهای تنظیم‌شده")
        configured_dns_metrics = []
        public_dns_metrics = []
        unique_configured = configured_dns[:3]
        public_servers = []
        for profile in DNS_PROFILES.values():
            public_servers.extend([
                {"server": profile["primary"], "profile_id": profile["id"], "name": profile["name"], "role": "primary"},
                {"server": profile["secondary"], "profile_id": profile["id"], "name": profile["name"], "role": "secondary"},
            ])
        configured_futures = {}
        public_futures = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
            for address in unique_configured:
                configured_futures[executor.submit(self.dns_probe, address)] = address
            for server in public_servers:
                public_futures[executor.submit(self.dns_probe, server["server"])] = server
            for future in concurrent.futures.as_completed(configured_futures):
                try:
                    configured_dns_metrics.append(future.result())
                except Exception as exc:
                    configured_dns_metrics.append({"server": configured_futures[future], "ok": False, "latency_ms": None, "error": type(exc).__name__})
            for future in concurrent.futures.as_completed(public_futures):
                metadata = public_futures[future]
                try:
                    result = future.result()
                except Exception as exc:
                    result = {"server": metadata["server"], "ok": False, "latency_ms": None, "error": type(exc).__name__}
                result["profile_id"] = metadata["profile_id"]
                result["name"] = metadata["name"]
                result["role"] = metadata["role"]
                public_dns_metrics.append(result)

        if self._cancelled():
            return {"ok": False, "cancelled": True, "msg": "بررسی متوقف شد"}

        self._progress("interface", 84, "در حال کنترل خطاها و دورریزی‌های کارت شبکه")
        stats_after = self.stats_reader(adapter_name)
        adapter_delta = self._counter_delta(stats_before, stats_after)

        self._progress("analysis", 93, "در حال تحلیل نتایج و پیدا کردن علت‌های محتمل")
        findings, recommendations, dns_recommendation, score, quality = self._build_findings(
            gateway or {},
            public_metrics,
            tcp_targets,
            wifi,
            adapter_delta,
            configured_dns,
            configured_dns_metrics,
            public_dns_metrics,
        )

        if gateway and gateway.get("avg_ms") is not None:
            gateway_value = gateway["avg_ms"]
        else:
            gateway_value = None
        external_avg = [
            float(row["avg_ms"]) for row in public_metrics
            if row.get("avg_ms") is not None and row.get("status") in ("ok", "degraded", "reply_without_samples")
        ]
        public_median = round(statistics.median(external_avg), 1) if external_avg else None
        external_losses = [
            float(row.get("loss_pct", 0)) for row in public_metrics
            if row.get("status") in ("ok", "degraded", "reply_without_samples")
        ]
        packet_loss = round(statistics.median(external_losses), 1) if external_losses else None

        if quality == "good":
            summary = "اتصال در آزمون‌های فعلی پایدار است"
        elif any(item["id"] in ("local_link_quality", "weak_wifi_signal", "adapter_errors") for item in findings):
            summary = "بخش محلی شبکه نیاز به بررسی دارد"
        elif any(item["id"] in ("upstream_packet_loss", "upstream_latency", "upstream_jitter", "internet_probe_unavailable") for item in findings):
            summary = "نشانه‌هایی از مشکل یا محدودیت در مسیر اینترنت دیده شد"
        elif any(item["id"] == "dns_resolver_slow" for item in findings):
            summary = "پاسخ‌گویی DNS نیاز به اصلاح دارد"
        else:
            summary = "بعضی مقصدها پاسخ قابل اندازه‌گیری ندادند"

        self._progress("complete", 100, "تحلیل شبکه تکمیل شد")
        return {
            "ok": True,
            "quality": quality,
            "score": score,
            "summary": summary,
            "adapter": adapter_name,
            "gateway": gateway or {},
            "gateway_ip": gateway_ip,
            "internet": public_metrics,
            "internet_median_ms": public_median,
            "packet_loss_median_pct": packet_loss,
            "dns_configured": configured_dns,
            "dns_tests": configured_dns_metrics,
            "public_dns_tests": public_dns_metrics,
            "dns_recommendation": dns_recommendation,
            "wifi": wifi,
            "adapter_errors": adapter_delta,
            "tcp_checks": tcp_targets,
            "findings": findings,
            "recommendations": recommendations,
            "duration_sec": round(time.time() - started, 1),
            "measured_at": int(time.time()),
        }
