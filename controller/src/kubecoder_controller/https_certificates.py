"""The certificate that each environment's worker ends HTTPS with, where KubeCoder is its own CA
(:mod:`~kubecoder_controller.certificate_authority`).

It is for the one host that the environment is reached at
(:func:`~kubecoder_controller.env_shape.reached_at`), and does for all of its ports that ask for
HTTPS. Its key is made with it and goes out with it: the controller keeps no copy, and a worker that
lost its certificate gets another one.

Two triggers drive the one path, as they do the SSH host identity's:

- **a worker that waits** says so in ``/status``, and the notification subscriber's re-pull calls
  :meth:`HttpsCertificateService.ensure_pushed`.
- **a tick** of :class:`HttpsCertificateLoop` runs :meth:`HttpsCertificateService.run_pass`, which
  sends another one where what the worker holds is no longer right: for another host, from another
  root, or inside :data:`RENEW_BEFORE` of its end. What the worker holds is its own report, so an
  address that comes late or changes needs no trigger of its own.

An environment that is reached at nothing gets none, and neither does one that is reached at an
address which the root may not sign for. The card says both.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address

import anyio.to_thread
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import ExtendedKeyUsageOID

from kubecoder_contracts import HttpsCertificate, HttpsState, HttpsStatus

from .auth import read_control_token
from .certificate_authority import (
    BACKDATE,
    CertificateAuthority,
    CertificateAuthorityError,
    SigningCa,
    may_sign_for,
)
from .config import ControllerConfig
from .env_shape import reached_at
from .k8s import K8sClient
from .live import LiveCache, WorkerStatusCache
from .worker_client import WorkerClient

logger = logging.getLogger(__name__)

# The SSH host certificate's two numbers (``ssh_identity``). A load balancer gives a deleted
# environment's address to a later one, so a certificate that somebody kept is good for days alone.
VALIDITY = timedelta(days=7)
RENEW_BEFORE = timedelta(days=2)

# How often the certificates are held against what each environment needs now.
TICK = 60.0

_SIGNS_HANDSHAKES = x509.KeyUsage(
    digital_signature=True,
    content_commitment=False,
    key_encipherment=False,
    data_encipherment=False,
    key_agreement=False,
    key_cert_sign=False,
    crl_sign=False,
    encipher_only=False,
    decipher_only=False,
)


def issue(ca: SigningCa, host: str, now: datetime) -> HttpsCertificate:
    """A certificate for ``host``, a DNS name or an IP address, with a key of its own, as the worker
    takes it."""
    key = ec.generate_private_key(ec.SECP256R1())
    try:
        name: x509.GeneralName = x509.IPAddress(ip_address(host))
    except ValueError:
        name = x509.DNSName(host)
    certificate = (
        x509.CertificateBuilder()
        # No subject, so the alternative name is the one place that says whose it is, and critical.
        .subject_name(x509.Name([]))
        .issuer_name(ca.certificate.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - BACKDATE)
        .not_valid_after(now + VALIDITY)
        .add_extension(x509.SubjectAlternativeName([name]), critical=True)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(_SIGNS_HANDSHAKES, critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(_key_id(ca.certificate)),
            critical=False,
        )
        .sign(ca.key, SHA256())
    )
    return HttpsCertificate(
        private_key=key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode(),
        certificate_chain=b"".join(
            part.public_bytes(Encoding.PEM) for part in (certificate, ca.certificate)
        ).decode(),
    )


def _key_id(certificate: x509.Certificate) -> x509.SubjectKeyIdentifier:
    return certificate.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value


class HttpsCertificateService:
    """Gives each worker that ends HTTPS the certificate that its environment needs now.

    It walks the worker-status cache, which holds the running-and-reachable environments. One
    environment's failure is logged, and the next tick tries again."""

    def __init__(
        self,
        config: ControllerConfig,
        cache: LiveCache,
        worker_status_cache: WorkerStatusCache,
        k8s: K8sClient,
        worker: WorkerClient,
        *,
        authority: CertificateAuthority | None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._config = config
        self._cache = cache
        self._worker_status_cache = worker_status_cache
        self._k8s = k8s
        self._worker = worker
        self._authority = authority
        self._clock = clock

    async def ensure_pushed(self, env_id: str) -> None:
        """Send a worker that waits for a certificate one now rather than on the next tick. Never
        raises, as the subscriber's ``/status`` re-pull that calls it promises."""
        status = self._worker_status_cache.get(env_id)
        if status is not None and status.https.state is HttpsState.awaiting_certificate:
            await self._keep_right(env_id, status.https)

    async def run_pass(self) -> None:
        """One tick: another certificate for each worker whose own is not right, or no longer."""
        for env_id in sorted(self._worker_status_cache.env_ids()):
            status = self._worker_status_cache.get(env_id)
            if status is not None and status.https.state is not HttpsState.disabled:
                await self._keep_right(env_id, status.https)

    async def _keep_right(self, env_id: str, https: HttpsStatus) -> None:
        if self._authority is None:
            return
        try:
            push = await anyio.to_thread.run_sync(self._due, self._authority, env_id, https)
        except CertificateAuthorityError as exc:
            logger.warning("env %s: no HTTPS certificate made: %s", env_id, exc)
            return
        except Exception:  # noqa: BLE001 — one env's failure must not end the pass
            logger.exception("env %s: no HTTPS certificate made", env_id)
            return
        if push is None:
            return
        pod_ip, token, host, certificate = push
        try:
            await self._worker.put_https_certificate(pod_ip, token, certificate)
        except Exception as exc:  # noqa: BLE001 — best-effort: the next tick retries
            logger.warning("env %s: HTTPS certificate push failed: %s", env_id, exc)
            return
        logger.info("env %s: HTTPS certificate for %s pushed", env_id, host)

    def _due(
        self, authority: CertificateAuthority, env_id: str, https: HttpsStatus
    ) -> tuple[str, str, str, HttpsCertificate] | None:
        """(pod IP, control token, host, certificate) where the worker needs another one, else
        ``None``. Blocking: the CA on the share, the control Secret and a new key."""
        service = self._cache.get_service(env_id)
        host = reached_at(
            env_id,
            dns_suffix=self._config.exposure.dns_suffix,
            address=service.ipv4 if service else None,
        )
        if host is None or not may_sign_for(host):
            return None
        ca = authority.ensure()
        held = https.certificate
        now = self._clock()
        if (
            held is not None
            and held.host == host
            and held.root == _key_id(ca.root).digest.hex()
            and held.not_after - now >= RENEW_BEFORE
        ):
            return None
        pod = self._cache.get_pod(env_id)
        if pod is None or not pod.pod_ip:
            return None
        token = read_control_token(self._k8s, env_id)
        if token is None:
            logger.warning(
                "env %s: no HTTPS certificate made: its control token could not be read", env_id
            )
            return None
        return pod.pod_ip, token, host, issue(ca, host, now)


class HttpsCertificateLoop:
    """The periodic driver for :meth:`HttpsCertificateService.run_pass`, on the SSH host-identity
    loop's shape and an ``asyncio`` task for its reason."""

    def __init__(self, service: HttpsCertificateService, *, tick: float = TICK) -> None:
        self._service = service
        self._tick = tick
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is not None:
            return
        logger.info("HTTPS certificate loop starting (tick=%.0fs)", self._tick)
        self._task = asyncio.create_task(self._loop(), name="https-certificates")

    async def stop(self) -> None:
        if self._task is None:
            return
        logger.info("HTTPS certificate loop stopping")
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self._tick)
            await self.tick_once()

    async def tick_once(self) -> None:
        try:
            await self._service.run_pass()
        except Exception:  # noqa: BLE001 — a pass failure must never kill the loop
            logger.exception("HTTPS certificate pass raised")
