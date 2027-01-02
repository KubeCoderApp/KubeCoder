"""The environments' HTTPS certificates: who gets one, when another is sent, and what a failure
costs, over fakes with no cluster and no network.

What a certificate is good for is asked of OpenSSL, over a real connection
(``conftest.tls_refusal``). The double of the worker reads off a push what the real one reports of
it, so what the service compares against is what it will see.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from cryptography.x509.oid import ExtendedKeyUsageOID
from fastapi.testclient import TestClient

from kubecoder_contracts import HeldCertificate, HttpsCertificate
from kubecoder_controller import naming
from kubecoder_controller.app import create_app
from kubecoder_controller.certificate_authority import CertificateAuthority
from kubecoder_controller.config import ControllerConfig, Settings
from kubecoder_controller.https_certificates import (
    HttpsCertificateLoop,
    HttpsCertificateService,
)
from kubecoder_controller.k8s import K8sClient
from kubecoder_controller.live import LiveCache, LivePod, LiveService, WorkerStatusCache
from kubecoder_controller.metadata import MetadataStore
from kubecoder_controller.worker_client import WorkerUnreachable

from .conftest import (
    SAMPLE_CONFIG,
    SSHD_CONFIG_BLOCK,
    FakeCoreV1,
    make_context,
    parked_watch,
    seed_worker_status,
    storage_aligned_config,
    tls_refusal,
)

ENV_ID = "acme-widgets-a3efb1"
OTHER_ENV_ID = "acme-widgets-b4f0c2"
SUFFIX = "envs.example.com"
ADDRESS = "192.168.1.20"
CONTROL_TOKEN = "control-token-xyz"
POD_IP = "10.0.0.5"
OTHER_POD_IP = "10.0.0.6"

# OpenSSL's code for an address that the certificate isn't for (x509_vfy.h).
IP_ADDRESS_MISMATCH = 64


# --- fakes -------------------------------------------------------------------------------


def _certificates(push: HttpsCertificate) -> list[x509.Certificate]:
    return x509.load_pem_x509_certificates(push.certificate_chain.encode())


def _as_reported(push: HttpsCertificate) -> HeldCertificate:
    """What the worker says of ``push`` in ``/status`` (``worker/internal/capability/https.go``)."""
    own, *_, last = _certificates(push)
    (name,) = own.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    issuer = last.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value
    return HeldCertificate(
        host=str(name.value),
        not_after=own.not_valid_after_utc,
        root=(issuer.key_identifier or b"").hex(),
    )


class FakeWorker:
    """A WorkerClient-shaped double: it records every certificate PUT, and reports it held from then
    on. ``fails`` holds the pods whose PUT fails instead, with what."""

    def __init__(self, statuses: WorkerStatusCache) -> None:
        self.calls: list[tuple[str, str, HttpsCertificate]] = []
        self.fails: dict[str, Exception] = {}
        self._statuses = statuses

    async def put_https_certificate(
        self, pod_ip: str, token: str, certificate: HttpsCertificate
    ) -> None:
        if pod_ip in self.fails:
            raise self.fails[pod_ip]
        self.calls.append((pod_ip, token, certificate))
        seed_worker_status(
            self._statuses,
            {POD_IP: ENV_ID, OTHER_POD_IP: OTHER_ENV_ID}[pod_ip],
            https_state="serving",
            https_certificate=_as_reported(certificate),
        )

    @property
    def hosts(self) -> list[str]:
        return [_as_reported(certificate).host for _ip, _token, certificate in self.calls]


@dataclass
class Harness:
    service: HttpsCertificateService
    authority: CertificateAuthority
    worker: FakeWorker
    statuses: WorkerStatusCache
    cache: LiveCache
    core: FakeCoreV1
    root: Path
    # The controller's clock. The certificates are checked against the real one, so it starts there.
    now: datetime

    def poke(self, env_id: str = ENV_ID) -> None:
        asyncio.run(self.service.ensure_pushed(env_id))

    def tick(self) -> None:
        asyncio.run(self.service.run_pass())

    def address(self, ipv4: str | None, env_id: str = ENV_ID) -> None:
        self.cache.set_service(env_id, LiveService(load_balancer_ip=ipv4, ipv4=ipv4))

    def waits(self, env_id: str = ENV_ID, pod_ip: str = POD_IP) -> None:
        """The env runs, its control Secret can be read, and its worker waits for a certificate."""
        self.cache.set_pod(
            env_id, LivePod(phase="Running", ready=True, node_name="n", pod_ip=pod_ip)
        )
        self.core.secrets[naming.control_secret_name(env_id)] = SimpleNamespace(
            data={"controlToken": base64.b64encode(CONTROL_TOKEN.encode()).decode()}
        )
        seed_worker_status(self.statuses, env_id, https_state="awaiting-certificate")


def _config(
    dns_suffix: str = "", *, https_proxy: bool = False, sshd: bool = False
) -> ControllerConfig:
    exposure: dict[str, Any] = {"dnsSuffix": dns_suffix}
    if https_proxy:
        exposure["frontServiceAnnotations"] = {"edge.example.com/server-name": "{host}"}
    block = {**SSHD_CONFIG_BLOCK, "enabled": sshd}
    del block["stepCa"]
    return ControllerConfig.model_validate({**SAMPLE_CONFIG, "exposure": exposure, "sshd": block})


def _harness(
    settings: Settings,
    metadata_store: MetadataStore,
    *,
    dns_suffix: str = "",
    https_proxy: bool = False,
    sshd: bool = False,
) -> Harness:
    config = storage_aligned_config(
        _config(dns_suffix, https_proxy=https_proxy, sshd=sshd), metadata_store.root
    )
    core = FakeCoreV1()
    cache = LiveCache()
    statuses = WorkerStatusCache()
    worker = FakeWorker(statuses)
    authority = CertificateAuthority(metadata_store.root, dns_suffix)
    service = HttpsCertificateService(
        config,
        cache,
        statuses,
        K8sClient(settings.namespace, core, None),
        worker,  # type: ignore[arg-type]
        authority=None if https_proxy else authority,
        clock=lambda: harness.now,
    )
    harness = Harness(
        service,
        authority,
        worker,
        statuses,
        cache,
        core,
        metadata_store.root,
        now=datetime.now(UTC).replace(microsecond=0),
    )
    return harness


def _refusal(harness: Harness, directory: Path, push: HttpsCertificate, host: str) -> int | None:
    """OpenSSL's answer for a client that opens ``host`` and trusts KubeCoder's root alone."""
    return tls_refusal(
        directory,
        (push.certificate_chain + push.private_key).encode(),
        trusted=harness.authority.root_pem(),
        host=host,
    )


# --- the certificate ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dns_suffix", "address", "host"),
    [
        (SUFFIX, None, f"{ENV_ID}.{SUFFIX}"),
        # A name is what the env is reached at, whatever address its load balancer gave it.
        (SUFFIX, "203.0.113.7", f"{ENV_ID}.{SUFFIX}"),
        ("", "10.1.2.3", "10.1.2.3"),
        ("", "172.31.255.254", "172.31.255.254"),
        ("", ADDRESS, ADDRESS),
    ],
)
def test_a_worker_that_waits_gets_one_that_opens_its_environment(
    settings: Settings,
    metadata_store: MetadataStore,
    tmp_path: Path,
    dns_suffix: str,
    address: str | None,
    host: str,
) -> None:
    harness = _harness(settings, metadata_store, dns_suffix=dns_suffix)
    harness.waits()
    harness.address(address)

    harness.poke()

    ((pod_ip, token, push),) = harness.worker.calls
    assert (pod_ip, token) == (POD_IP, CONTROL_TOKEN)
    assert harness.worker.hosts == [host]
    assert _refusal(harness, tmp_path, push, host) is None


def test_it_is_for_that_one_host_as_a_server(
    settings: Settings, metadata_store: MetadataStore, tmp_path: Path
) -> None:
    harness = _harness(settings, metadata_store)
    harness.waits()
    harness.address(ADDRESS)
    harness.poke()

    ((_ip, _token, push),) = harness.worker.calls
    assert _refusal(harness, tmp_path, push, "192.168.1.21") == IP_ADDRESS_MISMATCH
    own = _certificates(push)[0]
    assert not own.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    usage = own.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(usage) == [ExtendedKeyUsageOID.SERVER_AUTH]


def test_it_runs_for_seven_days_and_begins_a_little_in_the_past(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    harness = _harness(settings, metadata_store)
    harness.waits()
    harness.address(ADDRESS)
    harness.poke()

    own = _certificates(harness.worker.calls[0][2])[0]
    assert own.not_valid_after_utc == harness.now + timedelta(days=7)
    assert harness.now - timedelta(days=1) < own.not_valid_before_utc < harness.now


def test_the_worker_alone_has_the_key_and_gets_none_of_the_cas(
    settings: Settings, metadata_store: MetadataStore, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    harness = _harness(settings, metadata_store)
    harness.waits()
    harness.address(ADDRESS)
    harness.poke()

    push = harness.worker.calls[0][2]
    ca = harness.authority.ensure()
    own, signed_by = _certificates(push)
    assert signed_by == ca.certificate
    assert push.private_key.count("PRIVATE KEY-----") == 2  # where one key begins and where it ends
    assert "PRIVATE KEY" not in push.certificate_chain
    key = load_pem_private_key(push.private_key.encode(), password=None)
    assert key.public_key() == own.public_key() != ca.key.public_key()

    (ca_file,) = [path for path in harness.root.rglob("*") if path.is_file()]
    assert ca_file.parent.name == "ca"
    assert push.private_key not in ca_file.read_text()
    assert "PRIVATE KEY" not in caplog.text


# --- when one is sent --------------------------------------------------------------------


def test_a_certificate_that_is_right_is_left_alone(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    harness = _harness(settings, metadata_store)
    harness.waits()
    harness.address(ADDRESS)
    harness.poke()
    assert len(harness.worker.calls) == 1

    harness.now += timedelta(days=5)
    harness.tick()
    harness.poke()

    assert len(harness.worker.calls) == 1


def test_one_that_ends_within_two_days_is_replaced(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    harness = _harness(settings, metadata_store)
    harness.waits()
    harness.address(ADDRESS)
    harness.poke()

    harness.now += timedelta(days=5, minutes=1)
    harness.tick()

    first, second = (_as_reported(call[2]) for call in harness.worker.calls)
    assert second.not_after == harness.now + timedelta(days=7) > first.not_after
    assert harness.worker.calls[0][2].private_key != harness.worker.calls[1][2].private_key


def test_a_worker_that_lost_it_gets_a_new_one(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    harness = _harness(settings, metadata_store)
    harness.waits()
    harness.address(ADDRESS)
    harness.poke()
    harness.waits()  # its container has restarted
    harness.poke()

    assert harness.worker.hosts == [ADDRESS, ADDRESS]


def test_an_address_that_comes_late_or_changes_is_followed(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    harness = _harness(settings, metadata_store)
    harness.waits()
    harness.poke()
    harness.address(None)
    harness.tick()
    assert harness.worker.calls == []

    harness.address(ADDRESS)
    harness.tick()
    harness.address("192.168.1.21")
    harness.tick()
    harness.tick()

    assert harness.worker.hosts == [ADDRESS, "192.168.1.21"]


def test_one_from_another_root_is_replaced(
    settings: Settings, metadata_store: MetadataStore, tmp_path: Path
) -> None:
    harness = _harness(settings, metadata_store)
    harness.waits()
    harness.address(ADDRESS)
    harness.poke()
    (ca_file,) = (harness.root / "system" / "ca").iterdir()
    ca_file.unlink()

    harness.tick()
    harness.tick()

    assert harness.worker.hosts == [ADDRESS, ADDRESS]
    assert _refusal(harness, tmp_path, harness.worker.calls[1][2], ADDRESS) is None
    assert _refusal(harness, tmp_path, harness.worker.calls[0][2], ADDRESS) is not None


@pytest.mark.parametrize("address", ["203.0.113.7", "172.32.0.1", "100.64.0.1", None])
def test_an_environment_at_no_private_address_gets_none(
    settings: Settings, metadata_store: MetadataStore, address: str | None
) -> None:
    harness = _harness(settings, metadata_store)
    harness.waits()
    harness.address(address)

    harness.poke()
    harness.tick()

    assert harness.worker.calls == []


def test_an_environment_without_such_a_port_gets_none(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    harness = _harness(settings, metadata_store)
    harness.waits()
    harness.address(ADDRESS)
    seed_worker_status(harness.statuses, ENV_ID)

    harness.poke()
    harness.tick()

    assert harness.worker.calls == []


def test_with_an_https_proxy_there_is_none_and_no_ca(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # A pod from before the proxy was set up still has a worker that waits, until the upgrade roll.
    harness = _harness(settings, metadata_store, dns_suffix=SUFFIX, https_proxy=True)
    harness.waits()
    harness.address(ADDRESS)

    harness.poke()
    harness.tick()

    assert harness.worker.calls == []
    assert not (harness.root / "system" / "ca").exists()


def test_it_does_not_hang_on_the_ssh_transport(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    for sshd in (False, True):
        harness = _harness(settings, metadata_store, sshd=sshd)
        harness.waits()
        harness.address(ADDRESS)
        harness.tick()
        assert harness.worker.hosts == [ADDRESS]


# --- what a failure costs ----------------------------------------------------------------


@pytest.mark.parametrize(
    "failure", [WorkerUnreachable("connect refused"), RuntimeError("boom")], ids=["known", "other"]
)
def test_one_that_cannot_be_sent_costs_the_others_nothing(
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
) -> None:
    harness = _harness(settings, metadata_store, dns_suffix=SUFFIX)
    harness.waits()
    harness.waits(OTHER_ENV_ID, OTHER_POD_IP)
    harness.worker.fails[POD_IP] = failure

    harness.tick()
    assert harness.worker.hosts == [f"{OTHER_ENV_ID}.{SUFFIX}"]
    (line,) = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert ENV_ID in line and str(failure) in line

    # …and the next tick tries again.
    del harness.worker.fails[POD_IP]
    harness.tick()
    assert harness.worker.hosts == [f"{OTHER_ENV_ID}.{SUFFIX}", f"{ENV_ID}.{SUFFIX}"]


def test_a_control_token_that_cannot_be_read_is_named_and_costs_the_others_nothing(
    settings: Settings, metadata_store: MetadataStore, caplog: pytest.LogCaptureFixture
) -> None:
    harness = _harness(settings, metadata_store, dns_suffix=SUFFIX)
    harness.waits()
    harness.waits(OTHER_ENV_ID, OTHER_POD_IP)
    del harness.core.secrets[naming.control_secret_name(ENV_ID)]

    harness.tick()

    assert harness.worker.hosts == [f"{OTHER_ENV_ID}.{SUFFIX}"]
    (line,) = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert ENV_ID in line and "control token" in line


@pytest.mark.parametrize("trigger", ["poke", "tick"])
def test_a_ca_that_cannot_be_read_is_named_and_leaves_what_is_held(
    settings: Settings,
    metadata_store: MetadataStore,
    caplog: pytest.LogCaptureFixture,
    trigger: str,
) -> None:
    harness = _harness(settings, metadata_store)
    harness.address(ADDRESS)
    harness.waits()
    (harness.root / "system" / "ca" / "invalid.pem").mkdir(parents=True)

    getattr(harness, trigger)()

    assert harness.worker.calls == []
    (line,) = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert ENV_ID in line and "cannot read" in line


def test_any_other_fault_of_the_ca_ends_nothing(
    settings: Settings, metadata_store: MetadataStore, caplog: pytest.LogCaptureFixture
) -> None:
    harness = _harness(settings, metadata_store)
    harness.address(ADDRESS)
    harness.waits()

    def ensure() -> None:
        raise RuntimeError("boom")

    harness.authority.ensure = ensure  # type: ignore[method-assign, assignment]
    harness.poke()
    harness.tick()

    assert harness.worker.calls == []
    assert "boom" in caplog.text


# --- the loop + the composition root -----------------------------------------------------


def test_the_loop_outlives_a_raising_pass_and_ends_with_its_stop(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    harness = _harness(settings, metadata_store)
    passes = 0
    again = asyncio.Event()

    async def run_pass() -> None:
        nonlocal passes
        passes += 1
        if passes == 1:
            raise RuntimeError("pass blew up")
        again.set()

    harness.service.run_pass = run_pass  # type: ignore[method-assign]
    loop = HttpsCertificateLoop(harness.service, tick=0.01)

    async def scenario() -> int:
        loop.start()
        await asyncio.wait_for(again.wait(), timeout=5)
        await loop.stop()
        settled = passes
        await asyncio.sleep(0.05)
        return settled

    assert asyncio.run(scenario()) == passes >= 2


def test_both_composition_roots_wire_the_poke_the_tick_and_the_one_ca(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    # One CA for the route and the certificates: its lock is what keeps two from making a root each.
    from kubecoder_controller.context import build_context

    config = storage_aligned_config(_config(), metadata_store.root)
    production = build_context(settings, config, K8sClient(settings.namespace, FakeCoreV1(), None))

    for context in (production, make_context(config, settings, metadata_store)):
        service = context.https_certificates
        assert context.notifications._push_https_certificate.__self__ is service
        assert context.https_certificate_loop._service is service
        assert context.certificate_authority is not None
        assert service._authority is context.certificate_authority


def test_the_loop_runs_for_as_long_as_the_controller_does(
    settings: Settings, metadata_store: MetadataStore
) -> None:
    context = make_context(_config(), settings, metadata_store)
    with parked_watch(context.watch), TestClient(create_app(context)):
        assert context.https_certificate_loop._task is not None
    assert context.https_certificate_loop._task is None
