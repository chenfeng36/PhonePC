"""Self-signed CA and server certificate.

Chrome only exposes the low-latency and keep-awake APIs on secure origins, so the server
speaks HTTPS with a certificate from its own CA; the user installs that CA once on the phone.
"""
from __future__ import annotations

import datetime
import hashlib
import ipaddress
import json
import os
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

CA_NAME = "PhonePC Local CA"
LEAF_DAYS = 825
RENEW_AHEAD_DAYS = 60


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _days(count: int) -> datetime.timedelta:
    return datetime.timedelta(days=count)


def _key_usage(**flags: bool) -> x509.KeyUsage:
    names = (
        "digital_signature", "content_commitment", "key_encipherment", "data_encipherment",
        "key_agreement", "key_cert_sign", "crl_sign", "encipher_only", "decipher_only",
    )
    return x509.KeyUsage(**{name: flags.get(name, False) for name in names})


def _write(path: Path, data: bytes) -> None:
    """Write through a temporary file so a crash never leaves half a certificate behind."""
    temp = path.with_name(path.name + ".tmp")
    temp.write_bytes(data)
    os.replace(temp, path)


def _load_or_create_key(path: Path):
    if path.exists():
        try:
            return serialization.load_pem_private_key(path.read_bytes(), password=None)
        except (ValueError, TypeError):
            pass  # the file is damaged; replace it below
    key = ec.generate_private_key(ec.SECP256R1())
    _write(path, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return key


def _same_key(cert: x509.Certificate, key) -> bool:
    return cert.public_key().public_numbers() == key.public_key().public_numbers()


def ensure_ca(data_dir: Path) -> tuple[Path, Path]:
    """The CA the phone trusts. Made on first run; returns the PEM and the DER (for download)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    key = _load_or_create_key(data_dir / "ca-key.pem")
    pem, der = data_dir / "ca-cert.pem", data_dir / "ca-cert.der"
    current: x509.Certificate | None = None
    if pem.exists():
        try:
            current = x509.load_pem_x509_certificate(pem.read_bytes())
        except ValueError:
            current = None
        if current is not None and not _same_key(current, key):
            current = None  # the key was regenerated, so the old certificate cannot be used
    if current is not None:
        if not der.exists():
            _write(der, current.public_bytes(serialization.Encoding.DER))
        return pem, der
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CA_NAME)])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(_now() - _days(1))
        .not_valid_after(_now() + _days(3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(_key_usage(digital_signature=True, key_cert_sign=True, crl_sign=True), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    _write(pem, cert.public_bytes(serialization.Encoding.PEM))
    _write(der, cert.public_bytes(serialization.Encoding.DER))
    return pem, der


def ensure_server_cert(
    data_dir: Path, ca_pem: Path, hostnames: list[str], addresses: list[str]
) -> tuple[Path, Path]:
    """A leaf certificate for exactly these names and addresses, reissued whenever they change."""
    data_dir.mkdir(parents=True, exist_ok=True)
    key_path = data_dir / "server-key.pem"
    key = _load_or_create_key(key_path)
    cert_path, state_path = data_dir / "server-cert.pem", data_dir / "server-cert.json"
    names = sorted(set(hostnames)) + sorted(set(addresses))

    current: x509.Certificate | None = None
    if cert_path.exists():
        try:
            current = x509.load_pem_x509_certificate(cert_path.read_bytes())
        except ValueError:
            current = None
        if current is not None and not _same_key(current, key):
            current = None
    try:
        state = json.loads(state_path.read_text("utf-8")) if state_path.exists() else {}
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    ca_cert = x509.load_pem_x509_certificate(ca_pem.read_bytes())
    ca_fingerprint = hashlib.sha256(ca_cert.public_bytes(serialization.Encoding.DER)).hexdigest()
    if (
        current is not None
        and state.get("names") == names
        and state.get("ca") == ca_fingerprint
        and current.not_valid_after_utc - _now() > _days(RENEW_AHEAD_DAYS)
    ):
        return cert_path, key_path

    san: list[x509.GeneralName] = [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    san += [x509.DNSName(name) for name in names if not _is_address(name)]
    san += [x509.IPAddress(ipaddress.ip_address(name)) for name in names if _is_address(name)]
    common_name = next((name for name in names if not _is_address(name)), "PhonePC")
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(_now() - _days(1))
        .not_valid_after(_now() + _days(LEAF_DAYS))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(_key_usage(digital_signature=True), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName(san), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_cert.public_key()), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(serialization.load_pem_private_key((data_dir / "ca-key.pem").read_bytes(), password=None), hashes.SHA256())
    )
    _write(cert_path, cert.public_bytes(serialization.Encoding.PEM))
    _write(state_path, json.dumps({"names": names, "ca": ca_fingerprint}).encode("utf-8"))
    return cert_path, key_path


def _is_address(name: str) -> bool:
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True
