"""SSH host identity — the controller-owned key and step-ca certificate behind each env's sshd
(slice 170, design §4.2).

The controller owns the whole identity: it generates the ed25519 host key once, keeps it on the
share, signs it against the configured step-ca, and PUTs key + certificate to the worker over
surface ③. Nothing CA-related reaches the pod — no ``step``, no provisioner token, no CA url, no
root certificate — and one path serves first issuance, pod start, renewal and the no-CA mode alike.

Whose key it is goes by the configuration. With a ``stepCa`` each env has a key of its own, beside
its ``metadata.json``. Without one every env shows the same key, under ``<zfs>/system/``: a client
then trusts the address it connected to, and the load balancer gives a deleted env's address to a
later env.

Two triggers drive that one path:

- **pod start** — a worker that comes up with no key on its tmpfs reports ``awaiting-identity`` and
  pokes ``status-changed``; the notification subscriber's ``/status`` re-pull then calls
  :meth:`SshHostIdentityService.ensure_pushed` (slice 060's plumbing), so an env is reachable
  within a poke rather than within a tick.
- **renewal** — :class:`SshHostIdentityLoop` runs :meth:`SshHostIdentityService.run_pass` on a
  tick: re-sign every certificate inside :data:`RENEW_BEFORE` of expiry, and push whatever the
  worker does not already hold.

A signing failure never blocks sshd (§4.2 step 4) — the CA being unreachable, and equally any IO
fault around it: the bare key is pushed, sshd runs on it, and the next tick re-signs — availability
is the point of the transport and the certificate is an upgrade on top. The key is the opposite: it
is durable state nothing can re-derive, so a read that fails for any reason other than absence
raises rather than minting over a value that may already exist (the control Secret's rule —
``environment_service._resolve_control_secret``).

The loop is an ``asyncio`` task rather than the daemon thread the other periodic subsystems run on,
for the reason the notification subscribers are tasks: its pass ends in a call on the shared async
worker client. Everything blocking inside it — the share, the ``step`` subprocess — hops off the
loop through ``anyio.to_thread.run_sync``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

import anyio.to_thread
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
    load_ssh_private_key,
    load_ssh_public_identity,
)
from cryptography.hazmat.primitives.serialization.ssh import SSHCertificate

from kubecoder_contracts import SshdHostIdentity, SshdState

from . import naming
from .auth import read_control_token
from .config import SYSTEM_SUBDIR, ControllerConfig, Settings, StepCaConfig
from .k8s import K8sClient
from .live import LiveCache, WorkerStatusCache
from .metadata import MetadataStore
from .storage import StorageManager
from .worker_client import WorkerClient

logger = logging.getLogger(__name__)

# The durable host identity: an env's own beside ``metadata.json`` in its share folder, the key that
# all envs share in ``<zfs>/system/``. Both are outside every pod mount, so a private key exists on
# the share and on the tmpfs of the envs that show it and nowhere else. The certificate's name is
# what ``step ssh certificate --sign`` writes beside the public key it signs
# (``<base>.pub`` → ``<base>-cert.pub``), so the same pair of constants names both ends.
HOST_KEY_FILENAME = "ssh_host_key"
HOST_CERT_FILENAME = "ssh_host_key-cert.pub"

# Operator ruling 5: 168h of validity, re-signed once under 48h remain. The live ``kubecoder-jwk``
# provisioner's claims agree (defaultHostSSHCertDuration 168h, max 336h).
CERT_VALIDITY = "168h"
RENEW_BEFORE = timedelta(hours=48)

# How often the renewal pass runs — ``tunnel_reservations.TICK``'s posture, a baked-in constant
# rather than a config field.
TICK = 60.0

# The CONTROLLER pod's own memory-backed emptyDir (the 10Mi ``run-kubecoder`` volume). The
# provisioner password is written into a scratch dir under it for the length of one ``step`` call
# and removed after, so it never reaches node disk. NOT the env pod's volume of the same path.
SCRATCH_ROOT = Path("/run/kubecoder")

STEP_TIMEOUT_SECONDS = 30.0

# OpenSSH's "no expiry" sentinel for a certificate's validBefore. The worker maps it to a null
# ``certificateNotAfter``; mapping it identically here is what keeps the two sides' comparison
# exact, so a never-expiring certificate is not re-pushed on every tick.
CERT_TIME_INFINITY = 2**64 - 1


class StepCaError(Exception):
    """``step`` could not sign the host key (CA unreachable, refused, timed out, or no output)."""


def _default_run(cmd: list[str]) -> None:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=STEP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise StepCaError(
            f"`step ssh certificate` timed out after {STEP_TIMEOUT_SECONDS:.0f}s"
        ) from exc
    if result.returncode != 0:
        raise StepCaError(
            f"`step ssh certificate` failed ({result.returncode}): {result.stderr.strip()}"
        )


class StepCaClient:
    """``step ssh certificate --host --sign`` against the configured step-ca.

    ``step`` is shelled out and the runner is injectable for ``gitclient``'s reason: the CI image
    carries no ``step``, so a CA client that is not injectable could not be unit-tested here at
    all. Its ONLY call is SSH host-certificate signing, never an X.509 leaf (R6) — the deployed
    step-ca loads no per-provisioner policy from its file-based ``ca.json``, so that scope is a
    property of this code or of nothing.
    """

    def __init__(
        self,
        step_ca: StepCaConfig,
        password: str,
        *,
        root_cert_path: str,
        run: Callable[[list[str]], None] = _default_run,
        scratch_root: Path = SCRATCH_ROOT,
    ) -> None:
        self._step_ca = step_ca
        self._password = password
        self._root_cert_path = root_cert_path
        self._run = run
        self._scratch_root = scratch_root

    def sign_host_key(self, key_id: str, public_key: str, principals: Sequence[str]) -> str:
        """Sign ``public_key`` as a host certificate carrying ``principals`` and return the
        certificate line. Raises :class:`StepCaError` on any CA-side failure."""
        self._scratch_root.mkdir(parents=True, exist_ok=True)
        scratch = Path(tempfile.mkdtemp(dir=self._scratch_root, prefix="ssh-sign-"))
        try:
            password_file = scratch / "provisioner-password"
            _write_private(password_file, self._password)
            pub_file = scratch / f"{HOST_KEY_FILENAME}.pub"
            pub_file.write_text(public_key.strip() + "\n", encoding="utf-8")
            cmd = [
                "step",
                "ssh",
                "certificate",
                "--host",
                "--sign",
                "--provisioner",
                self._step_ca.provisioner,
                "--provisioner-password-file",
                str(password_file),
                "--ca-url",
                self._step_ca.ca_url,
                "--not-after",
                CERT_VALIDITY,
            ]
            # ``step`` has NO system-trust fallback — ``step ca health --ca-url …`` answers
            # "requires the '--root' flag" — so the CA is named by path, from the deployment
            # (Settings.step_ca_root). ``config.assert_sshd_config`` refuses startup unless a
            # configured ``stepCa`` has one naming a readable file, so every call carries it.
            cmd += ["--root", self._root_cert_path]
            for principal in principals:
                cmd += ["--principal", principal]
            cmd += [key_id, str(pub_file)]
            self._run(cmd)
            cert_file = scratch / HOST_CERT_FILENAME
            try:
                return cert_file.read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise StepCaError(f"step wrote no certificate at {cert_file.name}") from exc
        finally:
            # The password leaves with the scratch dir on every path, signed or not.
            shutil.rmtree(scratch, ignore_errors=True)


def build_step_ca_client(config: ControllerConfig, settings: Settings) -> StepCaClient | None:
    """The signer for this deployment, or ``None`` when no CA is configured (sshd then runs on the
    bare host key that every env shares and clients TOFU once per address).
    ``config.assert_sshd_config`` refuses startup on a ``stepCa`` block missing either the password
    or a root certificate, so the three are present together or not at all."""
    step_ca = config.sshd.step_ca
    password = settings.step_ca_provisioner_password
    root_cert_path = settings.step_ca_root
    if step_ca is None or password is None or root_cert_path is None:
        return None
    return StepCaClient(step_ca, password, root_cert_path=root_cert_path)


def certificate_expiry(certificate: str | None) -> datetime | None:
    """A host certificate's ``validBefore`` as a UTC datetime — exactly what the worker reports
    back as ``certificateNotAfter``, so the two compare directly.

    ``None`` for no certificate, for the no-expiry sentinel, and for one that does not parse: the
    certificate is derived state, so an unreadable one is re-signed rather than raised on (the key
    is the opposite — see :meth:`SshHostIdentityService._ensure_key`)."""
    if certificate is None:
        return None
    try:
        identity = load_ssh_public_identity(certificate.encode())
    except (ValueError, UnsupportedAlgorithm):
        # The two ways a line fails to be one: malformed base64/framing, and a key type this
        # build does not implement.
        return None
    if not isinstance(identity, SSHCertificate) or identity.valid_before >= CERT_TIME_INFINITY:
        return None
    return datetime.fromtimestamp(identity.valid_before, UTC)


class SshHostIdentityService:
    """The one path: read-or-mint the key, sign-or-renew the certificate, push both to the worker.

    The worker-status cache IS the running-and-reachable set (slice 044) — an entry is seeded by
    the SSE subscriber's ``/status`` pull and evicted on every exit from running-and-reachable — so
    every pass over it structurally skips a stopped or unreachable env with no status check of its
    own.
    """

    def __init__(
        self,
        config: ControllerConfig,
        metadata_store: MetadataStore,
        storage: StorageManager,
        cache: LiveCache,
        worker_status_cache: WorkerStatusCache,
        k8s: K8sClient,
        worker: WorkerClient,
        *,
        ca: StepCaClient | None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._config = config
        self._meta = metadata_store
        self._storage = storage
        self._cache = cache
        self._worker_status_cache = worker_status_cache
        self._k8s = k8s
        self._worker = worker
        self._ca = ca
        self._clock = clock
        self._shared_key_lock = threading.Lock()

    @property
    def shared_key_path(self) -> Path:
        return self._meta.root / SYSTEM_SUBDIR / HOST_KEY_FILENAME

    def key_path(self, env_id: str) -> Path:
        return self._storage.env_dir(env_id) / HOST_KEY_FILENAME

    def cert_path(self, env_id: str) -> Path:
        return self._storage.env_dir(env_id) / HOST_CERT_FILENAME

    # --- the identity (blocking: share IO + a `step` subprocess) ------------------------

    def ensure_identity(self, env_id: str) -> SshdHostIdentity:
        """The env's whole identity — the key, minted where none exists yet, plus the certificate,
        signed when none is in hand and re-signed inside :data:`RENEW_BEFORE` of its expiry."""
        private_key = self._ensure_key(env_id)
        return SshdHostIdentity(
            private_key=private_key,
            certificate=self._ensure_certificate(env_id, private_key),
        )

    def _ensure_key(self, env_id: str) -> str:
        """The ed25519 host key the env shows, generated on first use: its own where a ``stepCa`` is
        configured, stable until a reset clears the env's folder, and otherwise the one every env
        shares, which outlives them all and is what keeps a client's TOFU prompt to once per
        address. The CONFIGURATION decides, not the CA's answer: an env whose CA is out of reach
        keeps showing the key its next certificate is for.

        Absence is the ONLY thing that mints. A read that failed for any other reason raises out of
        here rather than minting over a key that clients may already trust — the control Secret's
        rule. The mint runs under a lock as wide as the key — the metadata store's per-env one, or
        this service's for the shared key — so the renewal pass and a pod-start poke, or two envs
        that come up together, cannot both generate one. Signing stays outside it, because a
        certificate is interchangeable and the lock would otherwise hold an env's metadata for the
        length of a CA call."""
        if self._config.sshd.step_ca is None:
            path, lock = self.shared_key_path, self._shared_key_lock
        else:
            path, lock = self.key_path(env_id), self._meta.locked(env_id)
        with lock:
            try:
                return path.read_text(encoding="utf-8")
            except FileNotFoundError:
                pass
            key = Ed25519PrivateKey.generate()
            pem = key.private_bytes(Encoding.PEM, PrivateFormat.OpenSSH, NoEncryption()).decode()
            path.parent.mkdir(parents=True, exist_ok=True)
            _write_private(path, pem)
            logger.info("env %s: generated an ssh host key at %s", env_id, path)
            return pem

    def _ensure_certificate(self, env_id: str, private_key: str) -> str | None:
        if self._ca is None:
            return None  # no stepCa configured — a bare host key, TOFU once per address
        current = self._read_certificate(env_id)
        if current is not None and not self._due_for_renewal(current):
            return current
        try:
            host = naming.dns_name(env_id, dns_suffix=self._config.exposure.dns_suffix)
            certificate = self._ca.sign_host_key(host, _public_key(private_key), (host, env_id))
            _atomic_write(self.cert_path(env_id), certificate + "\n")
        except (StepCaError, OSError) as exc:
            # §4.2 step 4: a CA outage — or any IO fault along the signing path (`step` missing or
            # unexecutable, an unwritable scratch dir, an unwritable share) — never costs the
            # operator access. Whatever is in hand — a still-valid certificate, or none at all —
            # goes out, and the next tick re-signs. Deliberately NOT a blanket catch:
            # :meth:`_ensure_key`'s read failure has no bare-key fallback and must still raise.
            logger.warning("env %s: ssh host certificate signing failed: %s", env_id, exc)
            return current
        logger.info(
            "env %s: ssh host certificate signed, valid until %s",
            env_id,
            certificate_expiry(certificate),
        )
        return certificate

    def _read_certificate(self, env_id: str) -> str | None:
        """The certificate on the share, or ``None`` when none is in hand. ANY ``OSError`` reads as
        none, not just absence: the certificate is derived state, so a mode or ACL fault on it is
        re-signed over rather than raised out of the pass — this call sits outside
        :meth:`_ensure_certificate`'s catch, so a raise here would leave sshd with no key at all."""
        try:
            return self.cert_path(env_id).read_text(encoding="utf-8").strip()
        except OSError:
            return None

    def _due_for_renewal(self, certificate: str) -> bool:
        expiry = certificate_expiry(certificate)
        return expiry is None or expiry - self._clock() < RENEW_BEFORE

    # --- the push (async: the surface-③ PUT rides the shared worker client) -------------

    async def ensure_pushed(self, env_id: str) -> None:
        """The pod-start trigger: a worker reporting ``awaiting-identity`` gets its identity now
        rather than on the next tick. Called from the notification subscriber's ``/status``
        re-pull, which documents "never raises", so every failure is contained below."""
        if not self._config.sshd.enabled:
            return
        status = self._worker_status_cache.get(env_id)
        if status is None or status.sshd.state is not SshdState.awaiting_identity:
            return
        identity = await self._identity(env_id)
        if identity is not None:
            await self._push(env_id, identity)

    async def run_pass(self) -> None:
        """One renewal tick over every env whose worker status the controller holds: re-sign what
        is due, then push what that worker does not already carry."""
        if not self._config.sshd.enabled:
            return
        for env_id in sorted(self._worker_status_cache.env_ids()):
            status = self._worker_status_cache.get(env_id)
            if status is None:
                continue
            sshd = status.sshd
            # ``disabled`` is a pod composed without an sshd block — nothing to push into.
            # ``starting``/``failed`` already hold an identity and report ``certificateNotAfter``
            # as null whatever is on their volume (the worker fills it only in ``running``), so a
            # push decided from here would fire on every tick of a restart backoff and re-exec the
            # daemon each time. They are skipped and re-examined once the state settles.
            if sshd.state not in (SshdState.awaiting_identity, SshdState.running):
                continue
            identity = await self._identity(env_id)
            if identity is None:
                continue
            if (
                sshd.state is SshdState.running
                and certificate_expiry(identity.certificate) == sshd.certificate_not_after
            ):
                continue  # the worker already holds exactly this identity
            await self._push(env_id, identity)

    async def _identity(self, env_id: str) -> SshdHostIdentity | None:
        """:meth:`ensure_identity` off the loop. ``None`` when the key could not be read or minted
        — the one failure with no fallback, so it is logged and the env is skipped."""
        try:
            return await anyio.to_thread.run_sync(self.ensure_identity, env_id)
        except Exception:  # noqa: BLE001 — one env's failure must not end the pass
            logger.exception("env %s: ssh host identity unavailable", env_id)
            return None

    async def _push(self, env_id: str, identity: SshdHostIdentity) -> None:
        """PUT the whole identity over surface ③, the rename push's best-effort posture: a skipped
        or failed push costs nothing but a tick, and the identity on the share is unchanged."""
        target = await anyio.to_thread.run_sync(self._resolve, env_id)
        if target is None:
            return
        pod_ip, token = target
        try:
            await self._worker.put_sshd_host_identity(pod_ip, token, identity)
        except Exception as exc:  # noqa: BLE001 — best-effort: the next tick retries
            logger.warning("env %s: ssh host identity push failed: %s", env_id, exc)
            return
        logger.info(
            "env %s: ssh host identity pushed (certificate %s)",
            env_id,
            "delivered" if identity.certificate is not None else "absent",
        )

    def _resolve(self, env_id: str) -> tuple[str, str] | None:
        """(pod IP, control token) for the env, or ``None`` when the push must be skipped. Never
        raises: ``read_control_token`` is fail-closed, so an unreadable Secret skips the push."""
        pod = self._cache.get_pod(env_id)
        if pod is None or not pod.pod_ip:
            return None
        token = read_control_token(self._k8s, env_id)
        if token is None:
            return None
        return pod.pod_ip, token


class SshHostIdentityLoop:
    """The periodic driver for :meth:`SshHostIdentityService.run_pass` — the tunnel-reservation
    loop's shape (a tick, a directly-callable pass, a swallowing wrapper so one bad pass cannot end
    the loop), as an ``asyncio`` task because the pass ends in a call on the shared async worker
    client."""

    def __init__(self, service: SshHostIdentityService, *, tick: float = TICK) -> None:
        self._service = service
        self._tick = tick
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is not None:
            return
        logger.info("ssh host identity loop starting (tick=%.0fs)", self._tick)
        self._task = asyncio.create_task(self._loop(), name="ssh-host-identity")

    async def stop(self) -> None:
        if self._task is None:
            return
        logger.info("ssh host identity loop stopping")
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
            logger.exception("ssh host identity pass raised")


def _public_key(private_key: str) -> str:
    """The OpenSSH public-key line for a private key — what ``step`` is handed to sign."""
    key = load_ssh_private_key(private_key.encode(), password=None)
    return key.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _write_private(path: Path, text: str) -> None:
    """:func:`_atomic_write` for secret material: the temp file is created 0600 so the bytes are
    never briefly readable under the process umask."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    tmp.replace(path)
