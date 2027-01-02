"""KubeCoder as its own CA: the root certificate that people install on their machines, and the
certificate below it that signs in its place.

Every installation has one but the one with an HTTPS proxy
(:attr:`~kubecoder_controller.config.ExposureConfig.has_https_proxy`).

The root signs the second certificate and nothing else, and its key is gone once it has: it is never
written down. Both carry the same limit, the private IPv4 ranges and the deployment's DNS suffix. It
has to be in the second one too, because a device can pass over the limit of a root that a person
installed, as Chrome on Android does, and holds every certificate below a root to its own. With the
root's key gone, nothing can sign without that limit.

The limit is inside what people have installed, so another suffix takes another root. There is one
for each suffix the deployment has had and one for having none, all kept, and a suffix that is set
back brings its old root back.

It is made when it is first asked for, and only where there is none. A read that fails for any other
reason raises: a new root in the place of one that people have installed would have every one of
their machines refuse KubeCoder's HTTPS.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Network, ip_address
from pathlib import Path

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

from .config import SYSTEM_SUBDIR, ControllerConfig

logger = logging.getLogger(__name__)

# What a certificate of KubeCoder's may be for, beside the names under the DNS suffix.
PRIVATE_NETWORKS = (
    IPv4Network("10.0.0.0/8"),
    IPv4Network("172.16.0.0/12"),
    IPv4Network("192.168.0.0/16"),
)

# The one name allowed where there is no DNS suffix, which nobody can have (RFC 2606). A limit
# counts only for the kind of name that it lists, so one of addresses alone would leave every name
# free.
NO_NAME = "invalid"

# Ten years, whichever of them are leap years.
ROOT_LIFETIME = timedelta(days=3653)

# How long before it is made a certificate begins, for a machine whose clock is behind.
BACKDATE = timedelta(hours=1)

# An RSA key, since Apple's guide for devices lists root certificates with no other.
ROOT_KEY_BITS = 3072

# The directory of ``<zfs>/system/`` with a file for each limit that there is a CA for.
CA_SUBDIR = "ca"

# X.509's bound on a common name.
_COMMON_NAME_LENGTH = 64

_SIGNS_CERTIFICATES = x509.KeyUsage(
    digital_signature=False,
    content_commitment=False,
    key_encipherment=False,
    data_encipherment=False,
    key_agreement=False,
    key_cert_sign=True,
    crl_sign=False,
    encipher_only=False,
    decipher_only=False,
)


def may_sign_for(host: str) -> bool:
    """Whether the limit takes in ``host``, the one an environment is reached at: every name does,
    since it is one under the DNS suffix, and of the addresses a private one."""
    try:
        address = ip_address(host)
    except ValueError:
        return True
    return any(address in network for network in PRIVATE_NETWORKS)


class CertificateAuthorityError(Exception):
    """KubeCoder's CA could not be read, or could not be made."""


@dataclass(frozen=True)
class SigningCa:
    """What signs for KubeCoder: the second certificate with its key, and the root above it, which
    is the one that people install."""

    root: x509.Certificate
    certificate: x509.Certificate
    key: ec.EllipticCurvePrivateKey = field(repr=False)


class CertificateAuthority:
    """The deployment's CA for the DNS suffix that it has now, kept under ``zfs_root``."""

    def __init__(
        self,
        zfs_root: Path,
        dns_suffix: str,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._dns_suffix = dns_suffix
        self._path = zfs_root / SYSTEM_SUBDIR / CA_SUBDIR / f"{dns_suffix or NO_NAME}.pem"
        self._clock = clock
        self._lock = threading.Lock()

    def ensure(self) -> SigningCa:
        """The CA on the share, made where there is none. Blocking: share IO, and the keys of a new
        one. Raises :class:`CertificateAuthorityError`."""
        with self._lock:
            try:
                return _load(self._path.read_bytes())
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as exc:
                raise CertificateAuthorityError(f"cannot read {self._path}: {exc}") from exc
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                ca = _make(self._dns_suffix, self._clock())
                _write_private(self._path, _dump(ca))
            except OSError as exc:
                raise CertificateAuthorityError(f"cannot write {self._path}: {exc}") from exc
            logger.info("made %s, kept at %s", ca.root.subject.rfc4514_string(), self._path)
            return ca

    def root_pem(self) -> bytes:
        """The root alone, as people install it. Blocking and raising as :meth:`ensure`."""
        return self.ensure().root.public_bytes(Encoding.PEM)


def build_certificate_authority(config: ControllerConfig) -> CertificateAuthority | None:
    """This deployment's CA, or ``None`` where an HTTPS proxy has the HTTPS."""
    if config.exposure.has_https_proxy:
        return None
    return CertificateAuthority(Path(config.storage.zfs_mount_path), config.exposure.dns_suffix)


def _make(dns_suffix: str, now: datetime) -> SigningCa:
    """A new root and the certificate below it. The root's key leaves with this call."""
    root_key = rsa.generate_private_key(public_exponent=65537, key_size=ROOT_KEY_BITS)
    key = ec.generate_private_key(ec.SECP256R1())
    root_key_id = x509.SubjectKeyIdentifier.from_public_key(root_key.public_key())
    root_name = _name("root CA", root_key_id, dns_suffix)
    # The two end together: nothing can sign another second certificate under this root.
    begin, end = now - BACKDATE, now + ROOT_LIFETIME
    limit = x509.NameConstraints(
        permitted_subtrees=[
            *(x509.IPAddress(network) for network in PRIVATE_NETWORKS),
            x509.DNSName(dns_suffix or NO_NAME),
        ],
        excluded_subtrees=None,
    )

    def builder(
        subject: x509.Name, public_key: rsa.RSAPublicKey | ec.EllipticCurvePublicKey, *, below: int
    ) -> x509.CertificateBuilder:
        return (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(root_name)
            .public_key(public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(begin)
            .not_valid_after(end)
            .add_extension(x509.BasicConstraints(ca=True, path_length=below), critical=True)
            .add_extension(_SIGNS_CERTIFICATES, critical=True)
            .add_extension(limit, critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
        )

    root = builder(root_name, root_key.public_key(), below=1).sign(root_key, SHA256())
    certificate = (
        builder(_name("signing CA", root_key_id, dns_suffix), key.public_key(), below=0)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(root_key_id),
            critical=False,
        )
        # For web servers alone: a root in Windows' store is otherwise good for signing programs.
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(root_key, SHA256())
    )
    return SigningCa(root=root, certificate=certificate, key=key)


def _name(kind: str, root_key_id: x509.SubjectKeyIdentifier, dns_suffix: str) -> x509.Name:
    """What a list of certificates shows: whose it is, and which one. The start of the root's key id
    tells two with the same suffix apart, and comes first since a long suffix is cut off."""
    common_name = f"KubeCoder {kind} {root_key_id.digest.hex()[:8]} {dns_suffix}".rstrip()
    return x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "KubeCoder"),
            x509.NameAttribute(NameOID.COMMON_NAME, common_name[:_COMMON_NAME_LENGTH]),
        ]
    )


def _dump(ca: SigningCa) -> bytes:
    """One file for the whole CA, so that there is all of it or nothing."""
    return b"".join(
        (
            ca.certificate.public_bytes(Encoding.PEM),
            ca.root.public_bytes(Encoding.PEM),
            ca.key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()),
        )
    )


def _load(pem: bytes) -> SigningCa:
    """:func:`_dump`'s reverse. Raises ``ValueError`` on anything but a whole CA."""
    certificate, root = x509.load_pem_x509_certificates(pem)
    key = load_pem_private_key(pem, password=None)
    if key.public_key() != certificate.public_key():
        raise ValueError("its key is not its certificate's")
    return SigningCa(root=root, certificate=certificate, key=key)


def _write_private(path: Path, data: bytes) -> None:
    """Write ``path`` whole or not at all, readable by the controller alone from its first byte on.
    It is on the disk before it has its name and the name before this returns, since nobody can make
    the same root again."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    tmp.replace(path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
