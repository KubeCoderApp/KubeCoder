# Configuration model

The controller's configuration is two layers (`config.py`), distinct from the wire models
([contracts.md](../architecture/contracts.md)).

## The config file

`ControllerConfig` is parsed from a YAML ConfigMap the chart mounts (D058). It is a `ConfigModel` —
camelCase authoring keys, snake_case fields, `extra="forbid"` (so an unknown key is a loud startup
error, and a key the chart renders must have a matching field). It carries: the profiles, the service
catalog, the secret catalog (ESO key names), the namespace whitelist, env-pod placement
(affinity/tolerations), storage roots, images, the per-node admission caps, the default-manifest knobs,
the kube-access write defaults, the `externalBaseUrl`, and the projected `timezone`.

Two authoring choices matter:

- **Container specs are raw Kubernetes YAML.** The dev container (`mainContainer`, D030) and each
  catalog service `container` (D029) are kept as raw `dict[str, Any]` and composed into the pod
  ([pod-composition.md](../kubernetes/pod-composition.md)) — one authoring format for everything in the
  pod, no invented Pydantic mirror of a k8s container. The catalog ships Postgres/OpenSearch/MinIO/
  RabbitMQ with per-env persistence via `dataPath` (D065).
- **Startup guards.** `load_config` refuses to start unless every profile/service container sets
  `resources.limits.memory` (the admission memory figure is sourced from it, so a missing limit is a
  fatal config error, not a silent default — D030), the `defaultProfile` exists, and `externalBaseUrl`
  is a valid http(s) origin with a host (so a malformed value refuses startup rather than minting a
  broken tunnel link — D089). `timezone` is a deliberate exception: a verbatim pass-through, never
  validated.

## Operational settings

`Settings` is read from the pod **environment** (not the file): the surface-① API token, the
controller's read-only GitHub token, the ESO catalog Secret name, the event callback fan-out URLs +
secret, the namespace, and the node name (downward-API `spec.nodeName`, used by
[admission](../lifecycle/admission.md)). The split is deliberate — versioned controller-owned
definitions in the file, per-deployment secret-backed bits in env vars.
