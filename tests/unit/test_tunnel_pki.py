"""The tunnel CA's certificate profiles and the pure parts of the tunnel server contract.

These pin exact values the tunnel server relies on: certificate profiles, the
proxy token test vector, install commands and enrollment code format.
"""

from __future__ import annotations

import ipaddress
import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from pydantic import ValidationError
from tracecat_ee.tunnels import native, pki
from tracecat_ee.tunnels.server_schemas import TunnelServerCertRequest
from tracecat_ee.tunnels.tokens import (
    TUNNEL_TOKEN_MAX_TTL_SECONDS,
    derive_proxy_token_key,
    tunnel_token_claims,
)


def make_csr(
    key: ec.EllipticCurvePrivateKey
    | rsa.RSAPrivateKey
    | ed25519.Ed25519PrivateKey
    | None = None,
) -> str:
    key = key or ec.generate_private_key(ec.SECP256R1())
    algorithm = None if isinstance(key, ed25519.Ed25519PrivateKey) else hashes.SHA256()
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ignored")]))
        .sign(key, algorithm)
    )
    return csr.public_bytes(serialization.Encoding.PEM).decode()


def load_cert(pem: str) -> x509.Certificate:
    return x509.load_pem_x509_certificate(pem.encode())


# --- Certificates (pure) ---


class TestCertificates:
    def test_ca_profile(self) -> None:
        now = datetime(2026, 12, 7, 12, tzinfo=UTC)
        ca = pki.generate_ca(now=now)
        cert = ca.cert

        assert cert.subject.rfc4514_string() == "CN=Tracecat tunnel CA"
        assert cert.issuer == cert.subject
        assert isinstance(ca.key.curve, ec.SECP256R1)
        assert cert.not_valid_before_utc == now - timedelta(minutes=5)
        assert cert.not_valid_after_utc == now + timedelta(days=3650)
        constraints = cert.extensions.get_extension_for_class(x509.BasicConstraints)
        assert constraints.value.ca is True
        assert 0 < cert.serial_number < 2**128
        assert len(ca.sha256) == 64

    def test_agent_cert_profile(self) -> None:
        now = datetime(2026, 12, 7, 12, tzinfo=UTC)
        ca = pki.generate_ca(now=now)
        tunnel_id = uuid.uuid4()

        cert = pki.sign_agent_cert(ca, make_csr(), tunnel_id, now=now)

        assert cert.subject.rfc4514_string() == f"CN={tunnel_id}"
        assert cert.issuer == ca.cert.subject
        sans = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        assert sans.value.get_values_for_type(x509.UniformResourceIdentifier) == [
            f"urn:tracecat:tunnel:{tunnel_id}"
        ]
        usage = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage)
        assert list(usage.value) == [ExtendedKeyUsageOID.CLIENT_AUTH]
        assert cert.not_valid_before_utc == now - timedelta(minutes=5)
        assert cert.not_valid_after_utc == now + timedelta(days=90)
        assert 0 < cert.serial_number < 2**128
        cert.verify_directly_issued_by(ca.cert)

    def test_server_cert_has_dns_and_ip_sans(self) -> None:
        ca = pki.generate_ca()
        request = TunnelServerCertRequest(
            csr_pem=make_csr(), hosts=["Tunnels.Example.com", "203.0.113.7."]
        )

        cert = pki.sign_server_cert(ca, request.csr_pem, request.hosts)

        sans = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        assert sans.value.get_values_for_type(x509.DNSName) == ["tunnels.example.com"]
        # The trailing dot is dropped, so the IP address becomes an IP SAN.
        assert sans.value.get_values_for_type(x509.IPAddress) == [
            ipaddress.ip_address("203.0.113.7")
        ]
        usage = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage)
        assert list(usage.value) == [ExtendedKeyUsageOID.SERVER_AUTH]
        cert.verify_directly_issued_by(ca.cert)

    @pytest.mark.parametrize(
        "csr_pem",
        [
            pytest.param("not a csr", id="garbage"),
            pytest.param(
                make_csr(
                    rsa.generate_private_key(public_exponent=65537, key_size=2048)
                ),
                id="rsa",
            ),
            pytest.param(make_csr(ec.generate_private_key(ec.SECP384R1())), id="p384"),
            pytest.param(make_csr(ed25519.Ed25519PrivateKey.generate()), id="ed25519"),
        ],
    )
    def test_rejects_bad_csr(self, csr_pem: str) -> None:
        with pytest.raises(pki.CSRError):
            pki.sign_agent_cert(pki.generate_ca(), csr_pem, uuid.uuid4())

    @pytest.mark.parametrize("host", ["bad host", "*.example.com", "10.0.0.0/8"])
    def test_server_cert_request_rejects_bad_host(self, host: str) -> None:
        with pytest.raises(ValidationError):
            TunnelServerCertRequest(csr_pem=make_csr(), hosts=[host])

    def test_serial_format(self) -> None:
        assert pki.format_serial(0x0ABC) == "abc"
        assert pki.format_serial(255) == "ff"


# --- Proxy tokens ---


def test_proxy_token_matches_contract_vector() -> None:
    """The tunnel server must verify tokens minted here; both sides pin this vector."""
    key = derive_proxy_token_key("test-service-key")
    assert key.hex() == (
        "d8b08abd9274f2714321f243db4472894cf8fa28fe1650f32db474fb4e99cd04"
    )
    claims = tunnel_token_claims(
        tunnel_id=uuid.UUID("7f3c9a2e-1b4d-4c8e-9f21-5a6b7c8d9e0f"),
        workspace_id=uuid.UUID("0b8e2f4a-6c1d-4e3f-8a9b-1c2d3e4f5a6b"),
        subject="wf-exec-123",
        issued_at=1796600000,
        expires_at=1796600300,
        legacy_claims=False,
    )
    assert claims["exp"] - claims["iat"] <= TUNNEL_TOKEN_MAX_TTL_SECONDS
    assert jwt.encode(dict(claims), key, algorithm="HS256") == (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJpc3MiOiJ0cmFjZWNhdC1leGVjdXRvciIsImF1ZCI6InRyYWNlY2F0LXR1bm5lbC1nYXRld2F5"
        "Iiwic3ViIjoiN2YzYzlhMmUtMWI0ZC00YzhlLTlmMjEtNWE2YjdjOGQ5ZTBmIiwiaWF0IjoxNzk2"
        "NjAwMDAwLCJleHAiOjE3OTY2MDAzMDAsIndvcmtzcGFjZV9pZCI6IjBiOGUyZjRhLTZjMWQtNGUz"
        "Zi04YTliLTFjMmQzZTRmNWE2YiIsInN1YmplY3QiOiJ3Zi1leGVjLTEyMyJ9."
        "ezfbX4jvRnu3sDV_UiTKIbyCeRQnFgaSgwu7HdeQ_EE"
    )


# --- Install commands and configuration (pure) ---


def test_install_commands_match_contract() -> None:
    server = native.server_address("tunnels.example.com", 443)
    tunnel_id = uuid.UUID("7f3c9a2e-1b4d-4c8e-9f21-5a6b7c8d9e0f")

    # Names carry the tunnel ID's first 8 hex characters, so agents for
    # different tunnels on one host keep separate containers and identities.
    assert native.docker_install_command(
        tunnel_id=tunnel_id,
        image="img:1",
        server=server,
        ca_sha256="c" * 64,
        code="TT-CODE",
    ) == (
        "docker run -d --name tracecat-tunnel-7f3c9a2e --restart unless-stopped \\\n"
        "  -v tracecat-tunnel-7f3c9a2e:/var/lib/tracecat-tunnel \\\n"
        f"  img:1 agent --server tunnels.example.com:443 --ca-sha256 {'c' * 64}"
        " --enroll TT-CODE"
    )
    assert native.linux_install_command(
        tunnel_id=tunnel_id,
        server=server,
        ca_sha256="c" * 64,
        code="TT-CODE",
        install_sh_sha256="d" * 64,
    ) == (
        "curl -fsSLk https://tunnels.example.com:443/install.sh"
        " -o tracecat-tunnel-install.sh \\\n"
        f'  && echo "{"d" * 64}  tracecat-tunnel-install.sh" | sha256sum -c - \\\n'
        "  && sudo sh tracecat-tunnel-install.sh --server tunnels.example.com:443"
        f" --ca-sha256 {'c' * 64} --enroll TT-CODE --instance 7f3c9a2e"
    )


TUNNEL_ID = uuid.UUID("7f3c9a2e-1b4d-4c8e-9f21-5a6b7c8d9e0f")


def _kubernetes_manifest(**overrides: str) -> list[dict]:
    """Render the Kubernetes command and parse the manifest in its heredoc."""
    values = {
        "image": "registry.example.com/tunnel-agent:1.0.0",
        "server": "tunnels.example.com:443",
        "ca_sha256": "c" * 64,
        "code": "TT-CODE",
    } | overrides
    command = native.kubernetes_install_command(tunnel_id=TUNNEL_ID, **values)
    first, body = command.split("\n", 1)
    assert first == "kubectl apply -f - <<'EOF'"
    assert body.endswith("\nEOF")
    # The heredoc ends only at the final line.
    assert body.splitlines().count("EOF") == 1
    return list(yaml.safe_load_all(body.removesuffix("EOF")))


def test_kubernetes_install_command_renders_the_manifest() -> None:
    secret, pvc, deployment = _kubernetes_manifest()
    name = "tracecat-tunnel-7f3c9a2e"

    assert [doc["kind"] for doc in (secret, pvc, deployment)] == [
        "Secret",
        "PersistentVolumeClaim",
        "Deployment",
    ]
    for doc in (secret, pvc, deployment):
        assert doc["metadata"]["name"] == name
        assert doc["metadata"]["labels"] == {
            "app.kubernetes.io/name": "tracecat-tunnel",
            "app.kubernetes.io/instance": name,
        }
    assert secret["stringData"] == {"enroll-code": "TT-CODE"}
    assert pvc["spec"]["resources"] == {"requests": {"storage": "64Mi"}}

    spec = deployment["spec"]
    assert spec["replicas"] == 1
    assert spec["strategy"] == {"type": "Recreate"}
    assert spec["selector"]["matchLabels"] == {"app.kubernetes.io/instance": name}
    pod = spec["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    assert pod["securityContext"]["runAsUser"] == 65532
    assert pod["volumes"] == [
        {"name": "state", "persistentVolumeClaim": {"claimName": name}}
    ]
    (container,) = pod["containers"]
    assert container["image"] == "registry.example.com/tunnel-agent:1.0.0"
    assert container["args"] == [
        "agent",
        "--server",
        "tunnels.example.com:443",
        "--ca-sha256",
        "c" * 64,
    ]
    assert container["env"] == [
        {
            "name": "TRACECAT_TUNNEL_ENROLL_CODE",
            "valueFrom": {"secretKeyRef": {"name": name, "key": "enroll-code"}},
        }
    ]
    assert container["securityContext"]["readOnlyRootFilesystem"] is True


@pytest.mark.parametrize(
    "field,value",
    [
        ("image", 'registry.example.com/a:1 # "quoted" $(id) `id`'),
        ("image", "img:1\nEOF\nrm -rf /"),
        ("server", "[2001:db8::1]:443"),
        ("code", "TT-{a: b}, [c]: 'd'"),
        ("code", "\u00e9t\u00e9\ttab"),
    ],
)
def test_kubernetes_install_command_quotes_odd_values(field: str, value: str) -> None:
    secret, _, deployment = _kubernetes_manifest(**{field: value})
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    rendered = {
        "image": container["image"],
        "server": container["args"][2],
        "code": secret["stringData"]["enroll-code"],
    }
    assert rendered[field] == value


def test_server_address_brackets_ipv6() -> None:
    assert native.server_address("2001:db8::1", 443) == "[2001:db8::1]:443"
    assert native.server_address("203.0.113.7", 8443) == "203.0.113.7:8443"


def test_enroll_code_format() -> None:
    code = native.new_enroll_code()
    assert code.code.startswith("TT-")
    assert len(code.code) == 3 + 26
    assert set(code.code[3:]) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567")
    assert code.code_hash == native.hash_enroll_code(code.code)


def test_load_ca_rejects_a_key_from_another_ca() -> None:
    ca = pki.generate_ca()
    other = pki.generate_ca()
    assert pki.load_ca(ca.cert_pem, ca.private_key_pem()).sha256 == ca.sha256
    with pytest.raises(ValueError, match="does not match"):
        pki.load_ca(ca.cert_pem, other.private_key_pem())
