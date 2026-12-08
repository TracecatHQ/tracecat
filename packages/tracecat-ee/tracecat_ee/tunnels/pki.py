"""The tunnel certificate authority (CA) and the certificates it signs.

One CA per installation signs two kinds of certificates:

- agent certificates, one per native tunnel, that a site agent presents to the
  tunnel server (client auth);
- the tunnel server's own certificate (server auth).

All keys are ECDSA P-256. This module is pure: it never touches the database.
"""

from __future__ import annotations

import hashlib
import ipaddress
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

CA_COMMON_NAME = "Tracecat tunnel CA"
SERVER_COMMON_NAME = "Tracecat tunnel server"
CA_LIFETIME = timedelta(days=3650)
LEAF_LIFETIME = timedelta(days=90)
CLOCK_SKEW = timedelta(minutes=5)
"""``NotBefore`` is this far in the past so a slightly slow clock still accepts
a fresh certificate."""


class CSRError(ValueError):
    """The certificate signing request (CSR) is malformed or uses the wrong key."""


def tunnel_uri(tunnel_id: uuid.UUID) -> str:
    """The URI subject alternative name that names a tunnel in its agent certificate."""
    return f"urn:tracecat:tunnel:{tunnel_id}"


def format_serial(serial: int) -> str:
    """Lowercase hexadecimal, no prefix and no leading zeros (Go ``Text(16)``)."""
    return format(serial, "x")


def random_serial() -> int:
    """A random positive 128-bit certificate serial."""
    while (serial := secrets.randbits(128)) == 0:
        pass
    return serial


@dataclass(frozen=True, slots=True)
class TunnelCA:
    """The CA certificate and its private key."""

    cert: x509.Certificate
    key: ec.EllipticCurvePrivateKey

    @property
    def cert_pem(self) -> str:
        return cert_to_pem(self.cert)

    @property
    def sha256(self) -> str:
        """Hex SHA-256 of the certificate's DER. Agents pin the CA by this value."""
        return hashlib.sha256(
            self.cert.public_bytes(serialization.Encoding.DER)
        ).hexdigest()

    def private_key_pem(self) -> bytes:
        return self.key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )


def cert_to_pem(cert: x509.Certificate) -> str:
    return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def generate_ca(*, now: datetime | None = None) -> TunnelCA:
    """Create a self-signed CA that is valid for ten years."""
    now = now or _now()
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CA_COMMON_NAME)])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(random_serial())
        .not_valid_before(now - CLOCK_SKEW)
        .not_valid_after(now + CA_LIFETIME)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    return TunnelCA(cert=cert, key=key)


def load_ca(cert_pem: str, private_key_pem: bytes) -> TunnelCA:
    cert = x509.load_pem_x509_certificate(cert_pem.encode("ascii"))
    key = serialization.load_pem_private_key(private_key_pem, password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise ValueError("Tunnel CA key is not an ECDSA key")
    if _public_der(key.public_key()) != _public_der(cert.public_key()):
        raise ValueError("Tunnel CA key does not match its certificate")
    return TunnelCA(cert=cert, key=key)


def _public_der(key: object) -> bytes:
    if not isinstance(key, ec.EllipticCurvePublicKey):
        raise ValueError("Tunnel CA certificate does not hold an ECDSA key")
    return key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )


def _csr_public_key(csr_pem: str) -> ec.EllipticCurvePublicKey:
    """Load a CSR, check its signature, and return its P-256 public key.

    The CSR's subject and extensions are ignored; the API decides both.
    """
    try:
        csr = x509.load_pem_x509_csr(csr_pem.encode("ascii"))
        signature_valid = csr.is_signature_valid
        public_key = csr.public_key()
    except (ValueError, UnicodeEncodeError, UnsupportedAlgorithm) as exc:
        raise CSRError("CSR is not a valid PEM certificate request") from exc
    if not signature_valid:
        raise CSRError("CSR signature is invalid")
    if not isinstance(public_key, ec.EllipticCurvePublicKey) or not isinstance(
        public_key.curve, ec.SECP256R1
    ):
        raise CSRError("CSR key must be ECDSA P-256")
    return public_key


def _sign_leaf(
    ca: TunnelCA,
    *,
    public_key: ec.EllipticCurvePublicKey,
    subject: x509.Name,
    sans: list[x509.GeneralName],
    usage: x509.ObjectIdentifier,
    now: datetime | None,
) -> x509.Certificate:
    now = now or _now()
    ca_ski = ca.cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca.cert.subject)
        .public_key(public_key)
        .serial_number(random_serial())
        .not_valid_before(now - CLOCK_SKEW)
        .not_valid_after(now + LEAF_LIFETIME)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(
                ca_ski.value
            ),
            critical=False,
        )
        .sign(ca.key, hashes.SHA256())
    )


def sign_agent_cert(
    ca: TunnelCA, csr_pem: str, tunnel_id: uuid.UUID, *, now: datetime | None = None
) -> x509.Certificate:
    """Sign a site agent's client certificate for one tunnel."""
    return _sign_leaf(
        ca,
        public_key=_csr_public_key(csr_pem),
        subject=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, str(tunnel_id))]),
        sans=[x509.UniformResourceIdentifier(tunnel_uri(tunnel_id))],
        usage=ExtendedKeyUsageOID.CLIENT_AUTH,
        now=now,
    )


def _host_san(host: str) -> x509.GeneralName:
    """An IP address or DNS name SAN. ``host`` is already a validated ``TunnelHost``."""
    try:
        return x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        return x509.DNSName(host)


def sign_server_cert(
    ca: TunnelCA, csr_pem: str, hosts: list[str], *, now: datetime | None = None
) -> x509.Certificate:
    """Sign the tunnel server's certificate for the hosts agents dial.

    ``hosts`` must already be normalized ``TunnelHost`` values.
    """
    if not hosts:
        raise CSRError("At least one host is required")
    return _sign_leaf(
        ca,
        public_key=_csr_public_key(csr_pem),
        subject=x509.Name(
            [x509.NameAttribute(NameOID.COMMON_NAME, SERVER_COMMON_NAME)]
        ),
        sans=[_host_san(host) for host in hosts],
        usage=ExtendedKeyUsageOID.SERVER_AUTH,
        now=now,
    )
