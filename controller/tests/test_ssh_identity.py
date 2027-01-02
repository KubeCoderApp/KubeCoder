"""SSH host-identity unit suite (slice 170, design §4.2) — the controller-owned key, its step-ca
certificate, and the surface-③ push, driven over fakes with no CA and no network.

``step`` is never executed here: :class:`StepCaClient` takes its runner injected (``gitclient``'s
reason — the CI image has no ``step``), and the double writes a REAL, parseable host certificate
where ``step ssh certificate --sign`` would, so the expiry the service reads back is the expiry a
signed certificate actually carries.

The push cases seed ``LivePod.pod_ip`` and the control Secret explicitly: either missing makes
``_resolve`` skip the push, which would render a "pushed once" assertion vacuous.
"""

from __future__ import annotations

import asyncio
import base64
import threading
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    load_ssh_private_key,
    load_ssh_public_key,
)
from cryptography.hazmat.primitives.serialization.ssh import (
    SSHCertificateBuilder,
    SSHCertificateType,
)

from kubecoder_contracts import SshdHostIdentity
from kubecoder_controller import naming, ssh_identity
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LiveCache, LivePod, WorkerStatusCache
from kubecoder_controller.metadata import MetadataStore
from kubecoder_controller.ssh_identity import (
    CERT_VALIDITY,
    HOST_CERT_FILENAME,
    HOST_KEY_FILENAME,
    SshHostIdentityLoop,
    SshHostIdentityService,
    StepCaClient,
    StepCaError,
    build_step_ca_client,
    certificate_expiry,
)
from kubecoder_controller.storage import StorageManager
from kubecoder_controller.worker_client import WorkerUnreachable

from .conftest import (
    SAMPLE_CONFIG,
    SSHD_CONFIG_BLOCK,
    FakeCoreV1,
    make_context,
    seed_worker_status,
    storage_aligned_config,
    write_env,
)

ENV_ID = "pvginkel-da-abc123"
OTHER_ENV_ID = "pvginkel-da-def456"
CONTROL_TOKEN = "control-token-xyz"
POD_IP = "10.0.0.5"
OTHER_POD_IP = "10.0.0.6"
NOW = datetime(2026, 8, 22, 12, 0, tzinfo=UTC)

_CA_KEY = Ed25519PrivateKey.generate()


# --- fakes -------------------------------------------------------------------------------


def _sign(public_key: str, principals: Sequence[str], valid_before: datetime) -> str:
    """A real host certificate over ``public_key``, signed by this suite's throwaway CA."""
    cert = (
        SSHCertificateBuilder()
        .public_key(load_ssh_public_key(public_key.encode()))
        .serial(1)
        .type(SSHCertificateType.HOST)
        .key_id(principals[0].encode())
        .valid_principals([p.encode() for p in principals])
        .valid_after(int((valid_before - timedelta(hours=168)).timestamp()))
        .valid_before(int(valid_before.timestamp()))
        .sign(_CA_KEY)
    )
    return cert.public_bytes().decode()


class FakeStep:
    """A ``step`` runner double: records every argv and writes the certificate where
    ``step ssh certificate --sign`` writes it — beside the public key it signed, ``.pub``
    replaced by ``-cert.pub``. ``raises`` models a CA that cannot be reached."""

    def __init__(
        self, *, valid_before: datetime | None = None, raises: Exception | None = None
    ) -> None:
        self.calls: list[list[str]] = []
        self.password_seen: list[str] = []
        self.scratch_dirs: list[Path] = []
        self._valid_before = valid_before or NOW + timedelta(hours=168)
        self._raises = raises

    def __call__(self, cmd: list[str]) -> None:
        self.calls.append(cmd)
        password_file = Path(cmd[cmd.index("--provisioner-password-file") + 1])
        self.password_seen.append(password_file.read_text(encoding="utf-8"))
        pub_file = Path(cmd[-1])
        self.scratch_dirs.append(pub_file.parent)
        if self._raises is not None:
            raise self._raises
        principals = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--principal"]
        (pub_file.parent / HOST_CERT_FILENAME).write_text(
            _sign(pub_file.read_text(encoding="utf-8"), principals, self._valid_before),
            encoding="utf-8",
        )


class FakeWorker:
    """A WorkerClient-shaped double recording every host-identity PUT. ``raises`` makes the call
    fail so the swallow path can be exercised."""

    def __init__(self, *, raises: Exception | None = None) -> None:
        self.calls: list[tuple[str, str, SshdHostIdentity]] = []
        self._raises = raises

    async def put_sshd_host_identity(
        self, pod_ip: str, token: str, identity: SshdHostIdentity
    ) -> None:
        self.calls.append((pod_ip, token, identity))
        if self._raises is not None:
            raise self._raises


@dataclass
class Harness:
    service: SshHostIdentityService
    worker: FakeWorker
    statuses: WorkerStatusCache
    cache: LiveCache
    core: FakeCoreV1
    storage: StorageManager


# The root certificate the deployment names by path (KUBECODER_STEP_CA_ROOT): the chart's mount
# point, standing in for whatever file a deployment mounts.
ROOT_CERT = "/etc/ssl/homelab/homelab-root.crt"


def _config(
    *, enabled: bool = True, step_ca: bool = True, dns_suffix: str | None = None
) -> ControllerConfig:
    block: dict[str, Any] = {**SSHD_CONFIG_BLOCK, "enabled": enabled}
    if not step_ca:
        block = {k: v for k, v in block.items() if k != "stepCa"}
    raw: dict[str, Any] = {**SAMPLE_CONFIG, "sshd": block}
    if dns_suffix is not None:
        raw["exposure"] = {"dnsSuffix": dns_suffix}
    return ControllerConfig.model_validate(raw)


def _harness(
    metadata_store: MetadataStore,
    settings: Settings,
    *,
    enabled: bool = True,
    step: FakeStep | None = None,
    worker: FakeWorker | None = None,
    clock: datetime = NOW,
    scratch_root: Path | None = None,
    dns_suffix: str | None = None,
) -> Harness:
    config = storage_aligned_config(
        _config(enabled=enabled, step_ca=step is not None, dns_suffix=dns_suffix),
        metadata_store.root,
    )
    ca = (
        StepCaClient(
            config.sshd.step_ca,
            "provisioner-secret",
            root_cert_path=ROOT_CERT,
            run=step,
            scratch_root=scratch_root or (metadata_store.root.parent / "run-kubecoder"),
        )
        if step is not None
        else None
    )
    core = FakeCoreV1()
    cache = LiveCache()
    statuses = WorkerStatusCache()
    storage = StorageManager(config)
    worker = worker or FakeWorker()
    service = SshHostIdentityService(
        config,
        metadata_store,
        storage,
        cache,
        statuses,
        K8sClient(settings.namespace, core, None),
        worker,  # type: ignore[arg-type]
        ca=ca,
        clock=lambda: clock,
    )
    return Harness(service, worker, statuses, cache, core, storage)


def _seed_reachable(
    harness: Harness, metadata_store: MetadataStore, env_id: str = ENV_ID, pod_ip: str = POD_IP
) -> None:
    """The env exists on the share, its pod carries an IP, and its control Secret is readable —
    everything ``_resolve`` needs for a push to actually leave."""
    write_env(metadata_store, env_id, "pvginkel/DA")
    harness.cache.set_pod(
        env_id, LivePod(phase="Running", ready=True, node_name="n", pod_ip=pod_ip)
    )
    harness.core.secrets[naming.control_secret_name(env_id)] = SimpleNamespace(
        data={"controlToken": base64.b64encode(CONTROL_TOKEN.encode()).decode()}
    )


def _is_ed25519(private_key: str) -> bool:
    """Whether the key is one that sshd loads: an OpenSSH private key, unencrypted and ed25519."""
    loaded = load_ssh_private_key(private_key.encode(), password=None)
    return isinstance(loaded, Ed25519PrivateKey)


# --- the env's own key, under a stepCa: minted once, stable, never over a read failure ----


def test_key_is_generated_once_and_reused(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # V04: the key is stable per env — a second call reads back exactly what the first minted, so
    # a pod recreate keeps the host identity the client already trusts.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    harness = _harness(metadata_store, settings, step=FakeStep())

    first = harness.service.ensure_identity(ENV_ID)
    second = harness.service.ensure_identity(ENV_ID)

    assert first.private_key == second.private_key
    assert _is_ed25519(first.private_key)
    key_file = harness.storage.env_dir(ENV_ID) / HOST_KEY_FILENAME
    assert key_file.read_text() == first.private_key


def test_key_lands_beside_metadata_json_at_0600(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # §4.2 step 1: the key lives in the env's share folder — outside every pod mount — at 0600.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    harness = _harness(metadata_store, settings, step=FakeStep())

    harness.service.ensure_identity(ENV_ID)

    key_file = harness.storage.env_dir(ENV_ID) / HOST_KEY_FILENAME
    assert key_file.parent == metadata_store.metadata_path(ENV_ID).parent
    assert key_file.stat().st_mode & 0o777 == 0o600


def test_unreadable_key_raises_instead_of_minting_over_it(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # The control Secret's rule (environment_service._resolve_control_secret): ABSENCE is the only
    # thing that mints. A read that FAILED must raise, or an env whose clients already trust a key
    # would silently get a new one. A directory at the key's path is such a failure.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    harness = _harness(metadata_store, settings, step=FakeStep())
    (harness.storage.env_dir(ENV_ID) / HOST_KEY_FILENAME).mkdir(parents=True)

    with pytest.raises(OSError):
        harness.service.ensure_identity(ENV_ID)


def test_each_env_keeps_its_own_key_while_the_ca_is_out_of_reach(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Whose key an env shows goes by the configuration and not by whether the CA answers: an outage
    # costs the certificate, and no env falls back to the key that a deployment without a CA shares.
    harness = _harness(
        metadata_store, settings, step=FakeStep(raises=StepCaError("ca unreachable"))
    )
    for env_id in (ENV_ID, OTHER_ENV_ID):
        write_env(metadata_store, env_id, "pvginkel/DA")

    first = harness.service.ensure_identity(ENV_ID)
    second = harness.service.ensure_identity(OTHER_ENV_ID)

    assert first.certificate is None and second.certificate is None
    assert first.private_key != second.private_key
    assert not harness.service.shared_key_path.exists()


# --- the shared key, without a stepCa: one for every env, outliving them all --------------


def test_without_a_step_ca_every_env_shows_the_key_that_outlives_it(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # A client trusts an ADDRESS here, and the load balancer hands a deleted env's address to a
    # later one. So the key is one per KubeCoder, and neither a Reset nor a delete takes it along.
    harness = _harness(metadata_store, settings)
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    trusted = harness.service.ensure_identity(ENV_ID).private_key

    harness.storage.reset_env(ENV_ID)
    assert harness.service.ensure_identity(ENV_ID).private_key == trusted

    harness.storage.remove_env(ENV_ID)
    write_env(metadata_store, OTHER_ENV_ID, "pvginkel/DA")
    assert harness.service.ensure_identity(OTHER_ENV_ID).private_key == trusted

    # …nor does a restart of the controller, which starts from what the share holds.
    restarted = _harness(metadata_store, settings)
    assert restarted.service.ensure_identity(OTHER_ENV_ID).private_key == trusted


def test_the_shared_key_lands_with_kubecoders_own_files_at_0600(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Under <zfs>/system/, of which a pod mounts the shared home alone
    # (test_podcomposer::test_no_pod_mounts_kubecoders_own_files), and no copy in the env's folder.
    harness = _harness(metadata_store, settings)
    write_env(metadata_store, ENV_ID, "pvginkel/DA")

    harness.service.ensure_identity(ENV_ID)

    key_file = metadata_store.root / "system" / HOST_KEY_FILENAME
    assert key_file.stat().st_mode & 0o777 == 0o600
    assert not (harness.storage.env_dir(ENV_ID) / HOST_KEY_FILENAME).exists()


def test_unreadable_shared_key_raises_instead_of_minting_over_it(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Absence alone mints, for this key as for an env's own: a new one over a failed read would
    # have every client refuse every address it trusts.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    harness = _harness(metadata_store, settings)
    harness.service.shared_key_path.mkdir(parents=True)

    with pytest.raises(OSError):
        harness.service.ensure_identity(ENV_ID)


def test_two_envs_that_come_up_together_are_pushed_one_shared_key(
    settings: Settings, metadata_store: MetadataStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each env's poke runs in a thread of its own, so the mint is serialised across envs. A
    # generator that waits for a second caller is what makes an unserialised mint show: both
    # threads would meet in it, and each would leave with a key of its own.
    both_minting = threading.Barrier(2)

    def generate() -> Ed25519PrivateKey:
        with suppress(threading.BrokenBarrierError):
            both_minting.wait(timeout=0.5)
        return Ed25519PrivateKey.generate()

    monkeypatch.setattr(ssh_identity, "Ed25519PrivateKey", SimpleNamespace(generate=generate))
    harness = _harness(metadata_store, settings)
    for env_id, pod_ip in ((ENV_ID, POD_IP), (OTHER_ENV_ID, OTHER_POD_IP)):
        _seed_reachable(harness, metadata_store, env_id, pod_ip)
        seed_worker_status(harness.statuses, env_id, sshd_state="awaiting-identity")

    async def come_up_together() -> None:
        await asyncio.gather(*(harness.service.ensure_pushed(e) for e in (ENV_ID, OTHER_ENV_ID)))

    asyncio.run(come_up_together())

    assert {call[0] for call in harness.worker.calls} == {POD_IP, OTHER_POD_IP}
    assert {call[2].private_key for call in harness.worker.calls} == {
        harness.service.shared_key_path.read_text()
    }


def test_setting_and_dropping_step_ca_moves_an_env_between_its_own_key_and_the_shared_one(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Neither key is discarded by the other's setup, so an operator who switches back gets back
    # what the clients of that setup trusted.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")

    def key(step: FakeStep | None) -> str:
        return (
            _harness(metadata_store, settings, step=step)
            .service.ensure_identity(ENV_ID)
            .private_key
        )

    own = key(FakeStep())
    shared = key(None)

    assert own != shared
    assert key(FakeStep()) == own
    assert key(None) == shared


# --- the certificate: signed, cached, renewed, and never blocking sshd -------------------


def test_no_step_ca_configured_yields_a_bare_key(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # §3: an absent stepCa block means sshd runs on a bare host key (the client TOFUs once).
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    harness = _harness(metadata_store, settings, step=None)

    identity = harness.service.ensure_identity(ENV_ID)

    assert identity.certificate is None
    assert not (harness.storage.env_dir(ENV_ID) / HOST_CERT_FILENAME).exists()


def test_signing_call_is_a_host_certificate_over_the_env_principals(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # V11/V15/R5: the ONLY CA call is `step ssh certificate --host --sign` (never an X.509 leaf),
    # it names the deployment's root explicitly (step has no system-trust fallback), asks for 168h,
    # and it carries both principals the client may address the env by.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    step = FakeStep()
    harness = _harness(metadata_store, settings, step=step)

    identity = harness.service.ensure_identity(ENV_ID)

    cmd = step.calls[0]
    assert cmd[:5] == ["step", "ssh", "certificate", "--host", "--sign"]
    assert cmd[-2:] == [f"{ENV_ID}.home", str(step.scratch_dirs[0] / f"{HOST_KEY_FILENAME}.pub")]
    assert cmd[cmd.index("--provisioner") + 1] == "kubecoder-jwk"
    assert cmd[cmd.index("--ca-url") + 1] == "https://ca.home"
    assert cmd[cmd.index("--root") + 1] == ROOT_CERT
    assert cmd[cmd.index("--not-after") + 1] == CERT_VALIDITY
    assert [cmd[i + 1] for i, a in enumerate(cmd) if a == "--principal"] == [
        f"{ENV_ID}.home",
        ENV_ID,
    ]
    assert identity.certificate is not None
    assert certificate_expiry(identity.certificate) == NOW + timedelta(hours=168)


def test_host_certificate_names_the_configured_dns_suffix(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Slice 201: the certificate's key-id and its dotted principal are the env's DNS name under the
    # deployment's ``exposure.dnsSuffix``, not a `.home` literal. The bare env-id principal is
    # suffix-free and stays.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    step = FakeStep()
    harness = _harness(metadata_store, settings, step=step, dns_suffix="envs.example.test")

    harness.service.ensure_identity(ENV_ID)

    cmd = step.calls[0]
    assert cmd[-2] == f"{ENV_ID}.envs.example.test"
    assert [cmd[i + 1] for i, a in enumerate(cmd) if a == "--principal"] == [
        f"{ENV_ID}.envs.example.test",
        ENV_ID,
    ]


def test_step_ca_client_takes_its_root_from_the_pod_environment(settings: Settings) -> None:
    # The wiring the chart depends on: KUBECODER_STEP_CA_ROOT reaches Settings and Settings
    # reaches the signer, so rotating the mounted file is a deploy rather than an image build.
    config = _config()
    rooted = replace(
        settings, step_ca_provisioner_password="provisioner-secret", step_ca_root=ROOT_CERT
    )

    wired = build_step_ca_client(config, rooted)

    assert wired is not None and wired._root_cert_path == ROOT_CERT


def test_provisioner_password_leaves_with_the_scratch_dir(
    settings: Settings, metadata_store: MetadataStore, tmp_path: Path
) -> None:
    # The password reaches `step` through a file on the controller's OWN memory-backed
    # /run/kubecoder and is removed after the call — signed or not.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    scratch_root = tmp_path / "run-kubecoder"
    step = FakeStep(raises=StepCaError("ca down"))
    harness = _harness(metadata_store, settings, step=step, scratch_root=scratch_root)

    harness.service.ensure_identity(ENV_ID)

    assert step.password_seen == ["provisioner-secret"]
    assert step.scratch_dirs[0].parent == scratch_root
    assert list(scratch_root.iterdir()) == []


def test_certificate_is_persisted_and_reused_while_fresh(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # A fresh certificate is read back off the share, not re-signed: the CA is called once.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    step = FakeStep()
    harness = _harness(metadata_store, settings, step=step)

    first = harness.service.ensure_identity(ENV_ID)
    second = harness.service.ensure_identity(ENV_ID)

    assert len(step.calls) == 1
    assert first.certificate == second.certificate
    on_disk = (harness.storage.env_dir(ENV_ID) / HOST_CERT_FILENAME).read_text().strip()
    assert on_disk == first.certificate


def test_certificate_is_resigned_under_the_renew_window(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # Ruling 5: re-signed when under 48h remain. A certificate expiring in 47h is renewed; the
    # freshness test above pins the other side of the boundary (a 168h one is not).
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    step = FakeStep(valid_before=NOW + timedelta(hours=47))
    harness = _harness(metadata_store, settings, step=step)

    first = harness.service.ensure_identity(ENV_ID)
    second = harness.service.ensure_identity(ENV_ID)

    assert len(step.calls) == 2
    assert first.certificate != second.certificate


def test_signing_failure_yields_the_bare_key_and_never_raises(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # V18 / §4.2 step 4: a CA outage never blocks sshd. The identity still carries the key, no
    # certificate is written, and the next tick re-signs.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    step = FakeStep(raises=StepCaError("ca unreachable"))
    harness = _harness(metadata_store, settings, step=step)

    identity = harness.service.ensure_identity(ENV_ID)

    assert identity.private_key
    assert identity.certificate is None
    assert not (harness.storage.env_dir(ENV_ID) / HOST_CERT_FILENAME).exists()


def test_signing_failure_keeps_the_certificate_already_in_hand(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # A renewal that cannot reach the CA keeps serving the certificate that is still valid rather
    # than downgrading a working env to a bare key.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    step = FakeStep(valid_before=NOW + timedelta(hours=47))
    harness = _harness(metadata_store, settings, step=step)
    issued = harness.service.ensure_identity(ENV_ID)

    step._raises = StepCaError("ca unreachable")
    renewed = harness.service.ensure_identity(ENV_ID)

    assert renewed.certificate == issued.certificate


@pytest.mark.parametrize(
    "failure",
    [FileNotFoundError(2, "No such file or directory", "step"), PermissionError(13, "step")],
    ids=["step-missing", "step-not-executable"],
)
def test_a_step_binary_that_cannot_run_yields_the_bare_key(
    settings: Settings, metadata_store: MetadataStore, failure: OSError
) -> None:
    # V06: `subprocess.run` raises these two before `step` ever exits, so neither is ever mapped to
    # a StepCaError. Uncaught they cost the env its whole identity: `_identity` logs, the pass
    # skips the env, and sshd sits in awaiting-identity with no host key at all.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    harness = _harness(metadata_store, settings, step=FakeStep(raises=failure))

    identity = harness.service.ensure_identity(ENV_ID)

    assert identity.private_key
    assert identity.certificate is None


def test_an_unwritable_scratch_root_yields_the_bare_key(
    settings: Settings, metadata_store: MetadataStore, tmp_path: Path
) -> None:
    # V06: the signing pass mkdirs /run/kubecoder and mkdtemps under it before the CA is dialled,
    # so a fault there raises on the controller's side of the call and is no StepCaError either. A
    # plain file in its place is that fault.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    scratch_root = tmp_path / "run-kubecoder"
    scratch_root.write_text("not a directory", encoding="utf-8")
    harness = _harness(metadata_store, settings, step=FakeStep(), scratch_root=scratch_root)

    identity = harness.service.ensure_identity(ENV_ID)

    assert identity.private_key
    assert identity.certificate is None


def test_a_certificate_that_cannot_be_written_to_the_share_yields_the_bare_key(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # V06: the share write lands AFTER the CA call, so a signed certificate that cannot be stored
    # costs the env its whole identity unless the write degrades too. The witness is a directory at
    # the atomic write's temp path.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    step = FakeStep()
    harness = _harness(metadata_store, settings, step=step)
    cert_path = harness.service.cert_path(ENV_ID)
    cert_path.with_suffix(cert_path.suffix + ".tmp").mkdir(parents=True)

    identity = harness.service.ensure_identity(ENV_ID)

    assert step.calls  # the CA call itself succeeded; only storing its result failed
    assert identity.private_key
    assert identity.certificate is None


def test_a_certificate_that_cannot_be_read_yields_the_bare_key(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # V06: the read of the certificate in hand runs BEFORE the signing catch, so anything other
    # than absence escaping it costs the env its whole identity. A directory at the certificate's
    # path is such a fault; with the CA down behind it, that read is the only thing that can raise.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    harness = _harness(
        metadata_store, settings, step=FakeStep(raises=StepCaError("ca unreachable"))
    )
    harness.service.cert_path(ENV_ID).mkdir(parents=True)

    identity = harness.service.ensure_identity(ENV_ID)

    assert identity.private_key
    assert identity.certificate is None


def test_an_unrecognised_signing_failure_still_raises(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # V07: the degrade is StepCaError + the OSError family, NOT a blanket `except Exception`. A
    # fault outside those two surfaces as an exception the pass logs with its traceback, rather
    # than being read as "no certificate today" for the life of the deployment.
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    harness = _harness(metadata_store, settings, step=FakeStep(raises=RuntimeError("boom")))

    with pytest.raises(RuntimeError):
        harness.service.ensure_identity(ENV_ID)


def test_step_client_maps_a_failed_run_to_step_ca_error(settings: Settings) -> None:
    # The subprocess boundary translation: a non-zero `step` exit is a StepCaError the service's
    # own catch handles, never a CalledProcessError escaping into the pass.
    config = _config()

    def _fail(_cmd: list[str]) -> None:
        raise StepCaError("`step ssh certificate` failed (1): dial tcp: connection refused")

    client = StepCaClient(
        config.sshd.step_ca, "pw", root_cert_path=ROOT_CERT, run=_fail, scratch_root=Path("/tmp")
    )
    with pytest.raises(StepCaError):
        client.sign_host_key("e.home", "ssh-ed25519 AAAA", ["e.home"])


def test_step_client_reports_a_missing_certificate_file(settings: Settings, tmp_path: Path) -> None:
    # A `step` that exits 0 without writing the certificate is a signing failure, not an empty
    # certificate pushed to the worker.
    config = _config()
    client = StepCaClient(
        config.sshd.step_ca,
        "pw",
        root_cert_path=ROOT_CERT,
        run=lambda _cmd: None,
        scratch_root=tmp_path / "run",
    )
    with pytest.raises(StepCaError):
        client.sign_host_key("e.home", "ssh-ed25519 AAAA", ["e.home"])


def test_certificate_expiry_reads_nothing_out_of_garbage() -> None:
    # The certificate is DERIVED state: an unreadable one reads as "no expiry", which makes the
    # next pass re-sign it. (The key takes the opposite rule — see the unreadable-key test.)
    assert certificate_expiry(None) is None
    assert certificate_expiry("not a certificate") is None
    assert certificate_expiry("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGabc") is None


# --- the push: pod start, renewal, and the failures that cost only a tick ----------------


def test_awaiting_identity_poke_pushes_the_whole_identity(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # §4.2 step 3: the worker's `awaiting-identity` report is the pod-start trigger — the identity
    # goes out on the /status re-pull rather than waiting for the renewal tick.
    step = FakeStep()
    harness = _harness(metadata_store, settings, step=step)
    _seed_reachable(harness, metadata_store)
    seed_worker_status(harness.statuses, ENV_ID, sshd_state="awaiting-identity")

    asyncio.run(harness.service.ensure_pushed(ENV_ID))

    assert len(harness.worker.calls) == 1
    pod_ip, token, identity = harness.worker.calls[0]
    assert (pod_ip, token) == (POD_IP, CONTROL_TOKEN)
    assert _is_ed25519(identity.private_key)
    assert certificate_expiry(identity.certificate) == NOW + timedelta(hours=168)


def test_poke_pushes_nothing_when_the_worker_is_not_awaiting_identity(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # The poke path is gated BEFORE any CA work: a running sshd re-pokes on every session change,
    # and each poke must not cost a `step` call.
    step = FakeStep()
    harness = _harness(metadata_store, settings, step=step)
    _seed_reachable(harness, metadata_store)
    seed_worker_status(harness.statuses, ENV_ID, sshd_state="running")

    asyncio.run(harness.service.ensure_pushed(ENV_ID))

    assert harness.worker.calls == []
    assert step.calls == []


def test_pass_pushes_a_certificate_the_worker_does_not_hold(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # V18's second half: a certificate signed after the outage is applied under a running sshd.
    step = FakeStep()
    harness = _harness(metadata_store, settings, step=step)
    _seed_reachable(harness, metadata_store)
    seed_worker_status(harness.statuses, ENV_ID, sshd_state="running")

    asyncio.run(harness.service.run_pass())

    assert len(harness.worker.calls) == 1
    assert certificate_expiry(harness.worker.calls[0][2].certificate) == NOW + timedelta(hours=168)


def test_pass_is_a_no_op_when_the_worker_already_holds_the_identity(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # The tick must not re-push a converged env every minute: the worker's reported
    # certificateNotAfter is compared with the expiry the controller holds.
    step = FakeStep()
    harness = _harness(metadata_store, settings, step=step)
    _seed_reachable(harness, metadata_store)
    seed_worker_status(
        harness.statuses,
        ENV_ID,
        sshd_state="running",
        sshd_certificate_not_after=NOW + timedelta(hours=168),
    )

    asyncio.run(harness.service.run_pass())

    assert harness.worker.calls == []


@pytest.mark.parametrize(
    "failure",
    [StepCaError("ca unreachable"), FileNotFoundError(2, "No such file or directory", "step")],
    ids=["ca-down", "step-missing"],
)
def test_pass_pushes_a_bare_key_when_no_certificate_can_be_produced(
    settings: Settings, metadata_store: MetadataStore, failure: Exception
) -> None:
    # V18 / V06: whatever goes wrong on the signing path at pod start, the bare key still reaches
    # the worker and sshd comes up on it — the env never sits in awaiting-identity because a
    # certificate could not be minted.
    step = FakeStep(raises=failure)
    harness = _harness(metadata_store, settings, step=step)
    _seed_reachable(harness, metadata_store)
    seed_worker_status(harness.statuses, ENV_ID, sshd_state="awaiting-identity")

    asyncio.run(harness.service.run_pass())

    assert len(harness.worker.calls) == 1
    assert harness.worker.calls[0][2].certificate is None


@pytest.mark.parametrize("state", ["starting", "failed"])
def test_pass_leaves_a_worker_mid_transition_alone(
    settings: Settings, metadata_store: MetadataStore, state: str
) -> None:
    # The worker fills `certificateNotAfter` only in `running`, so a `starting`/`failed` worker
    # reports null over a volume that may hold a perfectly good certificate. Deciding a push from
    # that would re-push — and re-exec sshd — on every tick of a restart backoff.
    step = FakeStep()
    harness = _harness(metadata_store, settings, step=step)
    _seed_reachable(harness, metadata_store)
    seed_worker_status(harness.statuses, ENV_ID, sshd_state=state)

    asyncio.run(harness.service.run_pass())

    assert harness.worker.calls == []
    assert step.calls == []


def test_pass_skips_a_pod_composed_without_sshd(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # A worker reporting `disabled` carries no sshd block in its env config — there is nothing to
    # push into, and no key should be minted for it either.
    step = FakeStep()
    harness = _harness(metadata_store, settings, step=step)
    _seed_reachable(harness, metadata_store)
    seed_worker_status(harness.statuses, ENV_ID, sshd_state="disabled")

    asyncio.run(harness.service.run_pass())

    assert harness.worker.calls == []
    assert not (harness.storage.env_dir(ENV_ID) / HOST_KEY_FILENAME).exists()


def test_pass_does_nothing_when_the_transport_is_disabled(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # V12/V09: a deployment running on the resting default composes no sshd and mints no key —
    # the pass is inert, which is what prd runs on between the promotion and its own overlay.
    step = FakeStep()
    harness = _harness(metadata_store, settings, enabled=False, step=step)
    _seed_reachable(harness, metadata_store)
    seed_worker_status(harness.statuses, ENV_ID, sshd_state="awaiting-identity")

    asyncio.run(harness.service.run_pass())
    asyncio.run(harness.service.ensure_pushed(ENV_ID))

    assert harness.worker.calls == []
    assert step.calls == []


def test_pass_skips_an_env_with_no_pod_ip(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # An env whose pod has no IP yet is skipped rather than failed — the next tick retries.
    harness = _harness(metadata_store, settings, step=FakeStep())
    _seed_reachable(harness, metadata_store)
    harness.cache.set_pod(ENV_ID, LivePod(phase="Running", ready=True, node_name="n", pod_ip=None))
    seed_worker_status(harness.statuses, ENV_ID, sshd_state="awaiting-identity")

    asyncio.run(harness.service.run_pass())

    assert harness.worker.calls == []


def test_pass_skips_an_env_with_an_unreadable_control_token(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # read_control_token is fail-closed, so a missing/unreadable Secret skips the push instead of
    # raising out of a pass that must keep going.
    harness = _harness(metadata_store, settings, step=FakeStep())
    write_env(metadata_store, ENV_ID, "pvginkel/DA")
    harness.cache.set_pod(
        ENV_ID, LivePod(phase="Running", ready=True, node_name="n", pod_ip=POD_IP)
    )
    seed_worker_status(harness.statuses, ENV_ID, sshd_state="awaiting-identity")

    asyncio.run(harness.service.run_pass())

    assert harness.worker.calls == []


def test_push_failure_is_swallowed_and_leaves_the_identity_on_the_share(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # A worker that cannot be reached costs a tick, nothing more: the key and certificate stay put
    # and the next pass pushes the same bytes.
    worker = FakeWorker(raises=WorkerUnreachable("connect refused"))
    harness = _harness(metadata_store, settings, step=FakeStep(), worker=worker)
    _seed_reachable(harness, metadata_store)
    seed_worker_status(harness.statuses, ENV_ID, sshd_state="awaiting-identity")

    asyncio.run(harness.service.run_pass())

    assert len(worker.calls) == 1
    assert (harness.storage.env_dir(ENV_ID) / HOST_KEY_FILENAME).exists()


def test_pass_continues_past_an_env_whose_key_cannot_be_read(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # One env's unreadable key must not end the pass for the rest of the fleet.
    harness = _harness(metadata_store, settings, step=FakeStep())
    _seed_reachable(harness, metadata_store)
    (harness.storage.env_dir(ENV_ID) / HOST_KEY_FILENAME).mkdir(parents=True)
    _seed_reachable(harness, metadata_store, OTHER_ENV_ID, OTHER_POD_IP)
    for env_id in (ENV_ID, OTHER_ENV_ID):
        seed_worker_status(harness.statuses, env_id, sshd_state="awaiting-identity")

    asyncio.run(harness.service.run_pass())

    assert [call[0] for call in harness.worker.calls] == [OTHER_POD_IP]


# --- the loop + the composition root ------------------------------------------------------


def test_loop_tick_survives_a_raising_pass(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # The daemon-loop rule: a bad pass is logged, never allowed to end the loop.
    harness = _harness(metadata_store, settings)

    async def boom() -> None:
        raise RuntimeError("pass blew up")

    harness.service.run_pass = boom  # type: ignore[method-assign]
    loop = SshHostIdentityLoop(harness.service)

    asyncio.run(loop.tick_once())


def test_loop_ticks_drive_the_pass_and_stop_with_the_loop(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # V04: the renewal half of the transport rests on this three-line driver. A tick that no longer
    # calls the pass renews nothing and surfaces 168h later as every client refusing every env's
    # host key, so the tick is asserted, not merely run: start → the pass runs, stop → it stops.
    harness = _harness(metadata_store, settings)
    passes = 0
    ran = asyncio.Event()

    async def record() -> None:
        nonlocal passes
        passes += 1
        ran.set()

    harness.service.run_pass = record  # type: ignore[method-assign]
    loop = SshHostIdentityLoop(harness.service, tick=0.01)

    async def scenario() -> int:
        loop.start()
        await asyncio.wait_for(ran.wait(), timeout=5)
        await loop.stop()
        settled = passes
        await asyncio.sleep(0.05)
        return settled

    settled = asyncio.run(scenario())

    assert settled >= 1
    assert passes == settled
    assert loop._task is None


def test_both_composition_roots_wire_the_poke_to_the_identity_service(
    config: ControllerConfig, settings: Settings, metadata_store: MetadataStore
) -> None:
    # V05: the pod-start trigger is the notification subscriber's /status re-pull, so the manager's
    # push sink IS this service's ensure_pushed — not a stub the wiring forgot to connect, and not
    # a second instance whose renewals nobody pushes. Asserted over the PRODUCTION root as well as
    # the test one: over testing.py's hand-written mirror alone, a production root that drifted to
    # a wrong sink ships green.
    from kubecoder_controller.context import build_context

    k8s = K8sClient(settings.namespace, FakeCoreV1(), None)
    production = build_context(settings, config, k8s)
    test_root = make_context(config, settings, metadata_store)

    for context in (production, test_root):
        assert context.notifications._push_ssh_identity.__self__ is context.ssh_identity
        assert context.ssh_identity_loop._service is context.ssh_identity
