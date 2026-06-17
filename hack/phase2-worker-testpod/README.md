# Phase-2 worker test pod

Proves the worker in a hand-crafted `kube-coder-dev` pod before the controller exists:
setup-gated readiness, github-level enforcement, Claude resume, the shared-identity
tunnel, locked-down control API, the map-in, and operator connect (worker.md acceptance
#1–#7). The pod mimics what the Phase-3 controller will compose.

## What I need from you (the gate)

1. **Create the namespace + writable kubeconfig** — apply `01-rbac.yaml`, then mint a
   kubeconfig from the `kubecoder-dev-admin` SA and hand it to me (or drop it where
   `.llmbox` can read it). The `.llmbox` kubeconfig is read-only today.
2. **Two GitHub tokens** for `pvginkel/DesignAssistant` — one **rw**, one **ro** (#2).
3. **One device login** during the tunnel test (#4) — I'll ping you when the pod is up.

### Minting the kubeconfig (operator)

```sh
# after applying 01-rbac.yaml, on a host with cluster-admin:
SERVER=$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')
kubectl config view --raw --minify -o jsonpath='{.clusters[0].cluster.certificate-authority-data}' > /tmp/ca.b64
TOKEN=$(kubectl -n kubecoder-dev create token kubecoder-dev-admin --duration=720h)

kubectl --kubeconfig /tmp/kubecoder-dev.kubeconfig config set-cluster prd \
  --server="$SERVER" --certificate-authority=<(base64 -d /tmp/ca.b64) --embed-certs=true
kubectl --kubeconfig /tmp/kubecoder-dev.kubeconfig config set-credentials kubecoder-dev-admin --token="$TOKEN"
kubectl --kubeconfig /tmp/kubecoder-dev.kubeconfig config set-context prd \
  --cluster=prd --user=kubecoder-dev-admin --namespace=kubecoder-dev
kubectl --kubeconfig /tmp/kubecoder-dev.kubeconfig config use-context prd
# hand /tmp/kubecoder-dev.kubeconfig to Claude
```

## Apply order

```sh
kubectl apply -f 01-rbac.yaml
# put the tokens in the Secret (don't commit them):
kubectl -n kubecoder-dev create secret generic kubecoder-worker-secrets \
  --from-literal=controlToken="$(openssl rand -hex 24)" \
  --from-literal=ghToken="<RW_TOKEN>" --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f 02-storage.yaml -f 03-config.yaml   # 03 only if not using the line above
kubectl apply -f 04-pod.yaml
```

## Test plan → acceptance criteria

Drive the control API over a port-forward; `T` is the controlToken.

```sh
kubectl -n kubecoder-dev port-forward pod/kubecoder-worker-test 9000:9000 &
```

1. **Setup gates readiness (#1).** Watch `/readyz`: 503 with per-step progress, then 200.
   ```sh
   curl -s localhost:9000/readyz | jq            # steps: github-auth, setup-hooks,
                                                  # render-claude-md, launch-claude, start-tunnel(skipped)
   kubectl -n kubecoder-dev get pod kubecoder-worker-test   # Ready 1/1 only after 200
   ```
2. **GitHub level enforced (#2).** In the pod, commit + push from the checkout.
   ```sh
   kubectl -n kubecoder-dev exec kubecoder-worker-test -c dev -- bash -lc '
     cd /work/DesignAssistant && git commit --allow-empty -m "kubecoder test" && git push'
   # rw token → push succeeds. Recreate the Secret with the RO token + restart → push 403.
   # The rendered ~/.claude/CLAUDE.md states the effective level:
   kubectl -n kubecoder-dev exec kubecoder-worker-test -c dev -- sed -n '1,40p' /home/ubuntu/.claude/CLAUDE.md
   ```
3. **Resume works (#3).** Note the session id, restart the pod, confirm it resumes.
   ```sh
   curl -s -H "Authorization: Bearer $T" localhost:9000/status | jq .claudeCode.sessionId
   kubectl -n kubecoder-dev delete pod kubecoder-worker-test && kubectl apply -f 04-pod.yaml
   # after ready: resumedFrom == the prior sessionId
   curl -s -H "Authorization: Bearer $T" localhost:9000/status | jq '.claudeCode'
   ```
4. **Shared tunnel, one login (#4).**
   ```sh
   curl -s -XPOST -H "Authorization: Bearer $T" localhost:9000/capabilities/code-tunnel/start | jq
   # → login_required {verificationUri, userCode}.  >>> operator completes the device login <<<
   curl -s -XPOST -H "Authorization: Bearer $T" localhost:9000/capabilities/code-tunnel/start | jq
   # → active {url: https://vscode.dev/tunnel/pvginkel-designassistant-test/...}
   # restart the pod → start again → active with NO prompt (auth persisted in tunnel-shared)
   ```
5. **Control API locked down (#5).**
   ```sh
   curl -s -o /dev/null -w '%{http_code}\n' localhost:9000/status                          # 401
   curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer wrong" localhost:9000/status  # 401
   # no Service exists for this pod → :9000 is unreachable off the pod network (only via port-forward)
   ```
6. **Mapped-in app (#6).** The dev image has no worker; the init container supplies it.
   ```sh
   kubectl -n kubecoder-dev exec kubecoder-worker-test -c dev -- ls /opt/kc/venv/bin/kubecoder-worker
   # bumping kubecoder-worker:latest alone changes behaviour with no kube-coder-dev rebuild.
   ```
7. **Operator connect (#7).** Via the tunnel URL, open VS Code → terminal →
   `tmux attach -t claude` → Claude running in `/work/DesignAssistant`; `/work` has the repo.

## Cleanup

```sh
kubectl delete -f 04-pod.yaml -f 03-config.yaml -f 02-storage.yaml
# (the PVC holds Claude history; delete the namespace to wipe everything)
```

## Notes / things being verified here for the first time

- **Claude's binary path** (`/home/ubuntu/.local/bin`?) and that `--dangerously-skip-permissions`
  runs as uid 1000 — PATH is set explicitly in the pod; adjust if `which claude` differs.
- **VS Code CLI stdout patterns** for the device code + tunnel URL (the regexes in
  `capabilities/code_tunnel.py`) — confirm against the real CLI and tweak if needed.
- **fsGroup 1000** makes the PVC/emptyDir writable by ubuntu; confirm the CSI honors it.
