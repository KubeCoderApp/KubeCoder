"""KubeCoder's CA: what the root and the certificate below it may sign for, and how they are kept.

What a certificate is good for is asked of OpenSSL, over a real connection
(``conftest.tls_refusal``). The servers' certificates are signed here, with what KubeCoder keeps.
"""

from __future__ import annotations

import logging
import threading
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Network, ip_address
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    load_pem_private_key,
)
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from kubecoder_controller import certificate_authority
from kubecoder_controller.certificate_authority import (
    CertificateAuthority,
    CertificateAuthorityError,
    SigningCa,
)

from .conftest import tls_refusal

SUFFIX = "envs.example.com"
NOW = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)

# OpenSSL's codes for a refused certificate (x509_vfy.h).
PATH_LENGTH_EXCEEDED = 25
PERMITTED_VIOLATION = 47


@pytest.fixture(scope="module")
def with_suffix(tmp_path_factory: pytest.TempPathFactory) -> SigningCa:
    return CertificateAuthority(tmp_path_factory.mktemp("zfs"), SUFFIX).ensure()


@pytest.fixture(scope="module")
def without_suffix(tmp_path_factory: pytest.TempPathFactory) -> SigningCa:
    return CertificateAuthority(tmp_path_factory.mktemp("zfs"), "").ensure()


def _below(
    issuer: x509.Certificate, issuer_key: ec.EllipticCurvePrivateKey, host: str | None
) -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey]:
    """A certificate that ``issuer`` signed, and its key: a server's for ``host``, or with ``None``
    one that claims to sign others."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = [] if host else [x509.NameAttribute(NameOID.COMMON_NAME, "another CA")]
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name(subject))
        .issuer_name(issuer.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(UTC) - timedelta(hours=1))
        .not_valid_after(datetime.now(UTC) + timedelta(days=7))
        .add_extension(x509.BasicConstraints(ca=host is None, path_length=None), critical=True)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer.public_key()), critical=False
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
    )
    if host is None:
        usage = issuer.extensions.get_extension_for_class(x509.KeyUsage).value
        builder = builder.add_extension(usage, critical=True)
    else:
        try:
            name: x509.GeneralName = x509.IPAddress(ip_address(host))
        except ValueError:
            name = x509.DNSName(host)
        builder = builder.add_extension(
            x509.SubjectAlternativeName([name]), critical=True
        ).add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
    return builder.sign(issuer_key, SHA256()), key


def _pem(*parts: x509.Certificate | ec.EllipticCurvePrivateKey) -> bytes:
    return b"".join(
        part.public_bytes(Encoding.PEM)
        if isinstance(part, x509.Certificate)
        else part.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        for part in parts
    )


def _refusal(directory: Path, ca: SigningCa, host: str, trusted: x509.Certificate) -> int | None:
    """Open ``host`` on a server whose certificate ``ca`` signed, by a client that trusts
    ``trusted`` alone."""
    certificate, key = _below(ca.certificate, ca.key, host)
    return tls_refusal(
        directory, _pem(certificate, ca.certificate, key), trusted=_pem(trusted), host=host
    )


def _kept(zfs: Path) -> list[Path]:
    return [path for path in zfs.rglob("*") if path.is_file()]


# The root alone is what people install. Trusting the second certificate alone stands in for a
# device that passes over what the root says of the ones below it, and leaves the second one's own.
_TRUSTED = pytest.mark.parametrize("trusted", ["root", "certificate"])


# --- the two certificates ------------------------------------------------------------------


def test_the_root_lasts_ten_years_and_says_whose_it_is(tmp_path: Path) -> None:
    root = CertificateAuthority(tmp_path, SUFFIX, clock=lambda: NOW).ensure().root

    assert root.not_valid_before_utc < NOW
    assert root.not_valid_before_utc > NOW - timedelta(days=1)
    assert NOW.replace(year=2037) <= root.not_valid_after_utc < datetime(2037, 1, 5, tzinfo=UTC)
    assert isinstance(root.public_key(), rsa.RSAPublicKey)
    assert root.subject == root.issuer
    assert "KubeCoder root CA" in root.subject.rfc4514_string()
    assert SUFFIX in root.subject.rfc4514_string()


def test_no_two_roots_have_the_same_name(
    tmp_path: Path, with_suffix: SigningCa, without_suffix: SigningCa
) -> None:
    # Whoever takes an old one off a machine finds it by its name, and a new installation makes
    # another root for the same suffix.
    again = CertificateAuthority(tmp_path, SUFFIX).ensure()
    roots = [ca.root.subject for ca in (with_suffix, without_suffix, again)]
    assert len(set(roots)) == 3


def test_the_second_certificate_ends_when_the_root_does(tmp_path: Path) -> None:
    # Nothing can sign another one once the root's key is gone.
    ca = CertificateAuthority(tmp_path, SUFFIX, clock=lambda: NOW).ensure()

    assert ca.certificate.not_valid_after_utc == ca.root.not_valid_after_utc
    assert ca.certificate.not_valid_before_utc < NOW


def test_the_second_certificate_is_for_web_servers_alone(with_suffix: SigningCa) -> None:
    usage = with_suffix.certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage)
    assert list(usage.value) == [ExtendedKeyUsageOID.SERVER_AUTH]


@_TRUSTED
def test_the_second_certificate_makes_no_ca_of_its_own(
    tmp_path: Path, with_suffix: SigningCa, trusted: str
) -> None:
    host = "10.1.2.3"
    other, other_key = _below(with_suffix.certificate, with_suffix.key, None)
    certificate, key = _below(other, other_key, host)

    shown = _pem(certificate, other, with_suffix.certificate, key)
    anchor = _pem(getattr(with_suffix, trusted))
    assert tls_refusal(tmp_path, shown, trusted=anchor, host=host) == PATH_LENGTH_EXCEEDED


# --- the limit -----------------------------------------------------------------------------


def test_the_limit_is_in_both_certificates(
    with_suffix: SigningCa, without_suffix: SigningCa
) -> None:
    for ca, name in ((with_suffix, SUFFIX), (without_suffix, "invalid")):
        for certificate in (ca.root, ca.certificate):
            limit = certificate.extensions.get_extension_for_class(x509.NameConstraints)
            assert limit.critical
            assert limit.value.excluded_subtrees is None
            assert [subtree.value for subtree in limit.value.permitted_subtrees or []] == [
                IPv4Network("10.0.0.0/8"),
                IPv4Network("172.16.0.0/12"),
                IPv4Network("192.168.0.0/16"),
                name,
            ]


@pytest.mark.parametrize(
    "host",
    ["10.1.2.3", "172.16.0.1", "172.31.255.254", "192.168.1.20", "another-app.envs.example.com"],
)
def test_a_certificate_within_the_limit_is_taken(
    tmp_path: Path, with_suffix: SigningCa, host: str
) -> None:
    # None of these is an environment's: what KubeCoder keeps could sign for an app beside it.
    assert _refusal(tmp_path, with_suffix, host, with_suffix.root) is None


def test_a_private_address_is_taken_without_a_suffix(
    tmp_path: Path, without_suffix: SigningCa
) -> None:
    assert _refusal(tmp_path, without_suffix, "192.168.1.20", without_suffix.root) is None


@_TRUSTED
@pytest.mark.parametrize(
    "host",
    [
        "9.255.255.255",
        "172.32.0.1",
        "192.0.2.37",
        "fd00::1",
        "www.example.org",
        "example.com",
        "notenvs.example.com",
    ],
)
def test_a_certificate_outside_the_limit_is_refused(
    tmp_path: Path, with_suffix: SigningCa, host: str, trusted: str
) -> None:
    anchor = getattr(with_suffix, trusted)
    assert _refusal(tmp_path, with_suffix, host, anchor) == PERMITTED_VIOLATION


@_TRUSTED
@pytest.mark.parametrize("host", ["www.example.org", "web.envs.example.com", "192.0.2.37"])
def test_without_a_suffix_no_name_is_taken(
    tmp_path: Path, without_suffix: SigningCa, host: str, trusted: str
) -> None:
    # A limit of addresses alone would leave every name free.
    anchor = getattr(without_suffix, trusted)
    assert _refusal(tmp_path, without_suffix, host, anchor) == PERMITTED_VIOLATION


# --- how it is kept ------------------------------------------------------------------------


def test_the_roots_key_is_written_nowhere(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    ca = CertificateAuthority(tmp_path, SUFFIX).ensure()

    (kept,) = _kept(tmp_path)
    pem = kept.read_bytes()
    assert pem.count(b"PRIVATE KEY-----") == 2  # one key: where it begins and where it ends
    assert load_pem_private_key(pem, password=None).public_key() == ca.certificate.public_key()
    assert ca.certificate.public_key() != ca.root.public_key()
    assert "PRIVATE KEY" not in caplog.text


def test_it_is_kept_with_kubecoders_own_files_for_the_controller_alone(tmp_path: Path) -> None:
    # Under <zfs>/system/, of which a pod mounts the shared home alone
    # (test_podcomposer::test_no_pod_mounts_kubecoders_own_files).
    CertificateAuthority(tmp_path, SUFFIX).ensure()

    (kept,) = _kept(tmp_path)
    assert kept.is_relative_to(tmp_path / "system")
    assert not kept.is_relative_to(tmp_path / "system" / "home")
    assert kept.stat().st_mode & 0o777 == 0o600


def test_the_root_stays_the_same_and_a_suffix_that_is_set_back_brings_its_own_back(
    tmp_path: Path,
) -> None:
    # Each call is a controller that has just started over the same share.
    def ca(suffix: str) -> SigningCa:
        return CertificateAuthority(tmp_path, suffix).ensure()

    first, named, other = ca(""), ca(SUFFIX), ca("example.net")

    assert len({first.root, named.root, other.root}) == 3
    for suffix, made in (("", first), (SUFFIX, named), ("example.net", other)):
        kept = ca(suffix)
        assert (kept.root, kept.certificate) == (made.root, made.certificate)
        assert kept.key.private_numbers() == made.key.private_numbers()


def test_the_longest_suffix_that_an_environment_can_have_a_name_under(tmp_path: Path) -> None:
    # A DNS name has 253 characters at most, and the shortest id of an environment takes 9 of them
    # with its dot. The share bounds a file's name, and X.509 the name in a certificate.
    suffix = ".".join(["a" * 60] * 4)
    suffix = "a" * (244 - len(suffix)) + suffix
    assert len(suffix) == 244

    made = CertificateAuthority(tmp_path, suffix).ensure()
    assert CertificateAuthority(tmp_path, suffix).ensure().root == made.root


@pytest.mark.parametrize("damage", ["a directory", "empty", "cut off", "another key"])
def test_a_read_that_fails_makes_no_new_root(tmp_path: Path, damage: str) -> None:
    # People may have installed the one that is there, so nothing but its absence makes another.
    authority = CertificateAuthority(tmp_path, SUFFIX)
    authority.ensure()
    (kept,) = _kept(tmp_path)
    if damage == "a directory":
        kept.unlink()
        kept.mkdir()
    elif damage == "empty":
        kept.write_bytes(b"")
    elif damage == "cut off":
        kept.write_bytes(kept.read_bytes()[:-200])
    else:
        other = CertificateAuthority(tmp_path / "other", SUFFIX).ensure()
        ours = x509.load_pem_x509_certificates(kept.read_bytes())
        kept.write_bytes(_pem(*ours, other.key))
    left = None if kept.is_dir() else kept.read_bytes()

    with pytest.raises(CertificateAuthorityError, match="cannot read"):
        authority.ensure()

    assert kept.is_dir() if left is None else kept.read_bytes() == left


@pytest.mark.parametrize("step", ["write", "name"])
def test_a_crash_halfway_leaves_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    # Before the file is on the disk, and between that and its name.
    def crash(*_args: object) -> None:
        raise OSError("crash")

    authority = CertificateAuthority(tmp_path, SUFFIX)
    with monkeypatch.context() as patch:
        if step == "write":
            patch.setattr(certificate_authority.os, "fsync", crash)
        else:
            patch.setattr(Path, "replace", crash)
        with pytest.raises(CertificateAuthorityError, match="cannot write"):
            authority.ensure()
    assert not [path for path in _kept(tmp_path) if path.suffix == ".pem"]

    made = authority.ensure()
    assert CertificateAuthority(tmp_path, SUFFIX).ensure().root == made.root


def test_two_that_ask_at_once_get_one_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A generator that waits for a second caller is what makes an unserialised make show: both
    # threads would meet in it, and each would leave with a root of its own.
    both_making = threading.Barrier(2)

    def generate(**kwargs: int) -> rsa.RSAPrivateKey:
        with suppress(threading.BrokenBarrierError):
            both_making.wait(timeout=0.5)
        return rsa.generate_private_key(**kwargs)

    monkeypatch.setattr(
        certificate_authority, "rsa", SimpleNamespace(generate_private_key=generate)
    )
    authority = CertificateAuthority(tmp_path, SUFFIX)
    roots: list[bytes] = []
    threads = [
        threading.Thread(target=lambda: roots.append(authority.root_pem())) for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(roots) == 2
    assert roots[0] == roots[1] == CertificateAuthority(tmp_path, SUFFIX).root_pem()
