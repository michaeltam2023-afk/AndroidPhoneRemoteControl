"""Local CA and WSS server certificate lifecycle for the M1 desktop app."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from loguru import logger


@dataclass(frozen=True, slots=True)
class CertificateBundle:
    directory: Path
    ca_certificate_path: Path
    server_certificate_path: Path
    server_private_key_path: Path
    server_fingerprint: str


class CertificateStore:
    """Generates a local CA only once; fingerprint rotation is an explicit future action."""

    def __init__(self, directory: Path, server_name: str) -> None:
        self.directory = directory
        self.server_name = server_name

    async def ensure(self) -> CertificateBundle:
        return await asyncio.to_thread(self._ensure_sync)

    def _ensure_sync(self) -> CertificateBundle:
        ca_certificate_path = self.directory / "local-ca.pem"
        ca_private_key_path = self.directory / "local-ca-key.pem"
        server_certificate_path = self.directory / "server.pem"
        server_private_key_path = self.directory / "server-key.pem"
        paths = (ca_certificate_path, ca_private_key_path, server_certificate_path, server_private_key_path)
        if any(path.exists() for path in paths):
            if not all(path.is_file() for path in paths):
                raise RuntimeError("incomplete local certificate material; restore or remove the complete certificate directory")
            certificate = x509.load_pem_x509_certificate(server_certificate_path.read_bytes())
            logger.info("reused local TLS certificate: directory={}, server_name={}", self.directory, self.server_name)
            return CertificateBundle(self.directory, ca_certificate_path, server_certificate_path, server_private_key_path, self._fingerprint(certificate))

        self.directory.mkdir(parents=True, exist_ok=True)
        now = datetime.now(UTC)
        ca_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "AHRC Local CA")])
        ca_certificate = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
            .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True, key_encipherment=False, content_commitment=False, data_encipherment=False, key_agreement=False, encipher_only=False, decipher_only=False), critical=True)
            .sign(ca_key, hashes.SHA256())
        )
        server_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        server_certificate = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, self.server_name)]))
            .issuer_name(ca_certificate.subject)
            .public_key(server_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=825))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(server_key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .add_extension(x509.KeyUsage(digital_signature=True, key_encipherment=True, key_cert_sign=False, crl_sign=False, content_commitment=False, data_encipherment=False, key_agreement=False, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectAlternativeName([self._san_name()]), critical=False)
            .sign(ca_key, hashes.SHA256())
        )
        self._write_private(ca_private_key_path, ca_key)
        self._write_public(ca_certificate_path, ca_certificate)
        self._write_private(server_private_key_path, server_key)
        self._write_public(server_certificate_path, server_certificate)
        logger.info("created local TLS certificate: directory={}, server_name={}", self.directory, self.server_name)
        return CertificateBundle(self.directory, ca_certificate_path, server_certificate_path, server_private_key_path, self._fingerprint(server_certificate))

    def _san_name(self) -> x509.GeneralName:
        try:
            return x509.IPAddress(ipaddress.ip_address(self.server_name))
        except ValueError:
            return x509.DNSName(self.server_name)

    @staticmethod
    def _fingerprint(certificate: x509.Certificate) -> str:
        return hashlib.sha256(certificate.public_bytes(serialization.Encoding.DER)).hexdigest()

    @staticmethod
    def _write_private(path: Path, key: rsa.RSAPrivateKey) -> None:
        CertificateStore._atomic_write(path, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()), private=True)

    @staticmethod
    def _write_public(path: Path, certificate: x509.Certificate) -> None:
        CertificateStore._atomic_write(path, certificate.public_bytes(serialization.Encoding.PEM), private=False)

    @staticmethod
    def _atomic_write(path: Path, data: bytes, private: bool) -> None:
        temporary = path.with_suffix(path.suffix + ".tmp")
        try:
            with open(temporary, "xb") as handle:
                handle.write(data)
            if private:
                try:
                    os.chmod(temporary, 0o600)
                except OSError:
                    pass
            os.replace(temporary, path)
        finally:
            if temporary.exists():
                temporary.unlink()
