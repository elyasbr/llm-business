"""Cross-device HTTPS (self-signed SAN cert) and Cloudflare Quick Tunnel helpers."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import ipaddress
import logging
from pathlib import Path
import re
import shutil
import socket
import ssl
from typing import Callable

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

LOG = logging.getLogger(__name__)
_TRYCLOUDFLARE_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)


def _ip_priority(ip_str: str) -> tuple[int, str]:
    """Rank typical Wi-Fi/LAN RFC1918 addresses ahead of CGNAT/VPN or virtual subnets."""
    if ip_str.startswith(("10.", "172.")):
        return (0, ip_str)
    if ip_str.startswith("192.168."):
        # Deprioritize common local VMware host-only ranges if other LAN IPs exist.
        if ip_str.startswith(("192.168.141.", "192.168.23.", "192.168.56.")):
            return (3, ip_str)
        return (1, ip_str)
    if ip_str.startswith("100.64."):
        return (2, ip_str)
    return (4, ip_str)


def discover_lan_ips() -> list[str]:
    """Collect active non-loopback, non-link-local IPv4 addresses sorted by LAN usefulness."""
    found: set[str] = set()
    for target in ("8.8.8.8", "192.168.1.1"):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.connect((target, 80))
            ip = sock.getsockname()[0]
            sock.close()
            if ip and not ip.startswith(("127.", "169.254.")):
                found.add(ip)
        except OSError:
            pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith(("127.", "169.254.")):
                found.add(ip)
    except OSError:
        pass
    return sorted(found, key=_ip_priority)


def _cert_covers_ips(cert_path: Path, ips: list[str]) -> bool:
    """Return True if existing cert is valid, unexpired, and covers 127.0.0.1 + all IPs."""
    try:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        now = datetime.now(timezone.utc)
        if cert.not_valid_after_utc <= now + timedelta(days=7):
            return False
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        existing_ips = {str(addr) for addr in san.get_values_for_type(x509.IPAddress)}
        expected = {"127.0.0.1", *ips}
        return expected.issubset(existing_ips)
    except Exception:
        return False


def ensure_tls_cert(cert_dir: Path, ips: list[str]) -> tuple[Path, Path]:
    """Return paths to a valid SAN certificate and key, generating one if needed."""
    cert_dir.mkdir(parents=True, exist_ok=True)
    cert_path = cert_dir / "server.crt"
    key_path = cert_dir / "server.key"
    if cert_path.is_file() and key_path.is_file() and _cert_covers_ips(cert_path, ips):
        return cert_path, key_path

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, "Salamat Clinic Local HTTPS"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Salamat Clinic"),
    ])

    san_entries: list[x509.GeneralName] = [
        x509.DNSName("localhost"),
        x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
    ]
    seen = {"127.0.0.1"}
    for raw_ip in ips:
        if raw_ip in seen:
            continue
        try:
            san_entries.append(x509.IPAddress(ipaddress.ip_address(raw_ip)))
            seen.add(raw_ip)
        except ValueError:
            pass

    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .sign(private_key, hashes.SHA256())
    )

    key_path.write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert_path, key_path


def build_ssl_context(cert_path: Path, key_path: Path) -> ssl.SSLContext:
    """Load certificate and private key into a server TLS context."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert_path), str(key_path))
    return ctx


def find_cloudflared() -> str | None:
    """Locate cloudflared binary on PATH or standard Windows install paths."""
    found = shutil.which("cloudflared")
    if found:
        return found
    for candidate in (
        r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
        r"C:\Program Files\cloudflared\cloudflared.exe",
    ):
        if Path(candidate).is_file():
            return candidate
    return None


class _TunnelHandle:
    """Mutable handle holding the active cloudflared subprocess and watcher task."""

    def __init__(self) -> None:
        self.proc: asyncio.subprocess.Process | None = None
        self.task: asyncio.Task | None = None


async def start_cloudflare_tunnel(
    local_port: int,
    on_url: Callable[[str], None],
    on_error: Callable[[str], None] | None = None,
) -> _TunnelHandle | None:
    """Launch a Cloudflare Quick Tunnel pointing to local_port and report its public HTTPS URL."""
    exe = find_cloudflared()
    if not exe:
        if on_error:
            on_error("cloudflared not found")
        return None

    handle = _TunnelHandle()
    attempts: list[list[str]] = [
        [exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{local_port}"],
        [exe, "tunnel", "--no-autoupdate", "--protocol", "http2", "--url", f"http://127.0.0.1:{local_port}"],
        [exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{local_port}"],
    ]

    async def _watch() -> None:
        reported = False
        last_code: int | str = 0
        recent: list[str] = []
        try:
            for idx, cmd in enumerate(attempts):
                if idx > 0:
                    await asyncio.sleep(5.0 * idx)
                recent.clear()
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                handle.proc = proc
                assert proc.stdout is not None
                while True:
                    line = await proc.stdout.readline()
                    if not line:
                        break
                    text = line.decode("utf-8", errors="ignore").strip()
                    if text:
                        recent.append(text)
                        if len(recent) > 5:
                            recent.pop(0)
                    match = _TRYCLOUDFLARE_RE.search(text)
                    if match and not reported:
                        reported = True
                        on_url(match.group(0))
                last_code = await proc.wait()
                if reported:
                    return
            if not reported and on_error:
                detail = " | ".join(recent[-2:]) if recent else "no output"
                on_error(f"cloudflared exited ({last_code}): {detail}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not reported and on_error:
                on_error(f"tunnel watch error ({type(exc).__name__})")

    handle.task = asyncio.create_task(_watch())
    return handle


async def stop_cloudflare_tunnel(handle: _TunnelHandle | None) -> None:
    """Terminate the tunnel process and cancel its reader task."""
    if handle is None:
        return
    if handle.task is not None and not handle.task.done():
        handle.task.cancel()
        await asyncio.gather(handle.task, return_exceptions=True)
    proc = handle.proc
    if proc is not None and proc.returncode is None:
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
