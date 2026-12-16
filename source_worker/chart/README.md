# Kubernetes source worker

The standalone chart runs a source worker and its mTLS proxy in one Linux Pod,
separate from Loom. `enabled: false` renders no objects. With `enabled: true`,
the release creates one Deployment, a ClusterIP Service on TCP 8443, a
NetworkPolicy, a ServiceAccount with no RBAC grants or token mount, and an
immutable ConfigMap for the proxy. It creates no Ingress or credential objects.

Use Helm 3.16.2 or later and Kubernetes 1.30 or later. Run the chart in a
dedicated namespace with the Restricted Pod Security Standard enforced and a
CNI that enforces ingress and egress NetworkPolicy. Both container images are
operator-supplied `@sha256:` references. Build the worker from the same reviewed
revision as the chart. The proxy baseline is the digest in
[`../compose.yaml`](../compose.yaml); an alternate build must pass the same
proxy qualification with the unchanged configuration. Configure image pulls at
the node if the worker image is private. The proxy supports IPv4 Pod and Service
addresses only. The chart requests an IPv4 ClusterIP and requires IPv4 DNS and
CIDR values. Deploy it only where the Pod, Service and credential backend have
IPv4 connectivity. The readiness probe checks the worker socket and the proxy's
IPv4 loopback listener from inside the Pod, independent of its primary address.
Use canonical IPv4 networks for HTTPS egress, with host bits set to zero.

## Inputs

Create these objects in the companion namespace before opting in. Values name
the objects; they do not contain config or credentials. Every listed key is
required. A missing object or key prevents volume setup. Invalid configuration
or credential syntax stops the worker; invalid proxy TLS files stop nginx.

- `inputs.workerConfigMap`: `config.json`, `grant-verifier.pem` and
  `vault-ca.pem`. Worker only, read-only at `/etc/loom-source-worker`.
- `inputs.vaultTokenSecret`: `vault-token`. Worker only, read-only at
  `/run/loom-source-worker/credentials/vault-token`, mode `0440`, group `10001`.
- `inputs.proxyTlsSecret`: a separate Secret with `server-chain.pem`,
  `server-key.pem` and `client-ca.pem`. Proxy only, read-only at
  `/etc/nginx/tls`.
- `inputs.enrollmentKeySecret` (optional): `enrollment-key.pem`, the worker's
  Ed25519 enrollment key. Worker only, read-only at
  `/run/loom-source-worker/credentials/enrollment-key.pem` beside the Vault
  token, mode `0440`, group `10001`. Set it together with `"enrollment": true`
  in `config.json`; the worker refuses to start with enrollment on and no key.
  It must not be the proxy TLS Secret.
- `inputs.stateKeySecret` (optional): `state-key`, the key a worker needs when a
  profile has an
  [authorization block](../README.md#a-persons-own-authorization). Worker only,
  read-only at `/run/loom-source-worker/credentials/state-key`, mode `0440`,
  group `10001`. It needs `inputs.enrollmentKeySecret` and must not be the proxy
  TLS Secret.
- `inputs.clientSecrets` (optional): at most 64 entries
  `{secret: <Secret name>, key: <file name>}`, one for each client secret a
  block names with `client_secret_file`. The key is the file name, matching
  `^client-[a-z0-9][a-z0-9-]{0,54}$`, and is mounted at
  `/run/loom-source-worker/credentials/<key>` with the same mode and group. It
  needs `inputs.stateKeySecret`; no two entries share a key, and none names the
  proxy TLS Secret.

Use the [worker config and grant contract](../README.md). Set `transport:
tls_proxy_unix` in the worker config. Mount the Vault CA bundle and set
`vault.custom_ca` when the worker must trust that bundle instead of the bundled
public CA set (certifi). The chart requires the `vault-ca.pem` key even when the
worker uses the bundled set. Give the Vault token only read authority on the
worker's dedicated KV v2 connection prefix, or for a worker with an
authorization block the
[capabilities its README lists](../README.md#a-persons-own-authorization). The
worker reads the token from the
mounted file, not an environment variable. Neither Loom nor nginx gets this
token or the upstream credentials.

Provision Secrets from the operator's encrypted secret backend. Configure
encryption at rest for Kubernetes Secrets, restrict API and node access, and
restrict who can create Pods or attach debug containers in the namespace. This
chart does not configure Vault, Kubernetes encryption, or Secret delivery. Use
versioned ConfigMap and TLS Secret names and update the references to reload
worker settings, verifier keys, or TLS assets. The worker rereads the token
file, so same-name token updates follow kubelet projection latency; revoke at
Vault rather than relying on projection as the revocation boundary. The single
Pod is replaced on changes to its specification; expect a readiness gap.

The worker and proxy run as UID/GID `10001`, with no Linux capabilities, no
privilege escalation, and read-only root filesystems. A non-root init container
creates a `0700` directory on a bounded memory volume. The worker creates the
`0600` Unix socket there; nginx sees only the read-only directory mount. nginx
has a separate 1 MiB memory volume at `/tmp`. Readiness checks the local socket
and proxy TCP listener; neither probe uses credentials or checks Vault or the
upstream service. A client still needs mTLS and a signed grant for each read.

## Network boundary

- `network.callers` selects approved caller Pods by exact namespace and
  nonempty `matchLabels`. The caller config uses the
  `sw-<release>.<namespace>.svc.<cluster-domain>` Service DNS name on 8443, a
  server CA and a client certificate. Put the Service DNS name in the server
  certificate SAN. Keep the client private key in the caller, not this chart.
- `network.dns.nameservers` sets the Pod's literal resolver IPs. The policy
  permits UDP and TCP 53 only to those addresses and any configured
  `network.dns.pods` peers. Use fully qualified endpoint names. Include resolver
  Pod peers where the CNI evaluates DNS traffic after Service translation.
- `network.httpsPods` and `network.httpsCidrs` allow explicit destinations and
  one TCP port per peer. Use `network.httpsPods` for in-cluster peers such as
  Vault, with the target port the CNI sees. The worker refuses an MCP endpoint
  unless every address it resolves to is globally routable, so allow MCP
  endpoints through `network.httpsCidrs`. List there the address range of each
  authorization block's token endpoint too: it is the one address of a block the
  worker calls. Use the smallest CIDRs and keep them
  in sync with endpoint DNS. These rules match IPs and ports, not TLS names or
  HTTP paths. The worker's approved profile and certificate checks are separate.

All other Pod ingress and egress is isolated by the policy, subject to cluster
behavior: policies are additive, node traffic is special, and Service address
translation can affect matches. Prestage a namespace default-deny policy,
control label assignment, allow the companion on the caller's egress policy if
needed, and check both successful and denied traffic on the actual CNI. Use
infrastructure controls for node-local and metadata paths the CNI cannot
isolate. Do not permit broad policies or service-mesh injection in this
namespace. NetworkPolicy applies to the whole Pod, not individual containers;
nginx shares its egress policy but has no Vault token or worker config mount.

## The sync deployment

`sync.enabled: true` renders a second Deployment, the
[sync worker](../README.md#running-the-sync-worker), with its own
ServiceAccount and NetworkPolicy. It is independent of `enabled`: either
workload runs without the other. The sync Pod has one container, no Service, no
proxy and no ingress rule: it listens to nothing. It runs as UID/GID `10001`
with no Linux capabilities and a read-only root filesystem, and writes no file.

- `sync.image`: the worker image, an `@sha256:` reference.
- `sync.inputs.configMap`: `config.json`, the worker's settings, and the CA
  roots when `loom_ca_file` names them. Read-only at
  `/etc/loom-source-sync/settings`, so the settings name
  `/etc/loom-source-sync/settings/<key>`.
- `sync.inputs.profilesConfigMap`: one key a profile, each named `<name>.json`.
  Read-only at `/etc/loom-source-sync/profiles`, the settings' `profiles_dir`.
- `sync.inputs.tokenSecret`: `loom-token`, the service account's token.
  Read-only at `/run/loom-source-sync/credentials/loom-token`, mode `0440`,
  group `10001`: the settings' `loom_token_file`.
- `sync.inputs.credentialsSecret` (optional): the readers' credential files,
  one key a file, beside the token in `/run/loom-source-sync/credentials`. A
  profile's `credential_file` names one of them.
- `sync.network.dns`, `sync.network.httpsPods` and `sync.network.httpsCidrs`:
  the Pod's resolvers and its only egress destinations, under the rules of
  [Network boundary](#network-boundary). Allow Loom and each profile's origin.

The worker rereads the token file before each request, so a same-name token
update follows kubelet projection latency. It reads the settings and the
profiles when it starts: use versioned ConfigMap names and update the
references to roll a change. The Pod's termination grace period is 150 seconds,
above the worker's wait for one answer from Loom, so a stop ends after the
request to Loom in flight, and a wait for a rate limit ends at once. A turn that
is reading its upstream goes on until its next request to Loom; one that
outlasts the grace period is cut with the Pod, and a read holds no write.
`loom-source-sync --check` in the same image prints the digest of each mounted
profile.

The [sync fixture](examples/sync-values.yaml) is for lint and render only:

```sh
helm lint --strict "$chart" --kube-version 1.30.0 -f "$chart/examples/sync-values.yaml"
helm template source-worker "$chart" --kube-version 1.30.0 \
  -f "$chart/examples/sync-values.yaml" > sync.yaml
kubeconform -strict -summary -kubernetes-version 1.30.0 sync.yaml
```

## Hosted qualification

Run on the exact reviewed revision, using synthetic credentials and endpoints.
The [static fixture](examples/qualification-values.yaml) is for lint and render
only. Do not deploy its placeholder worker image or network addresses.

```sh
set -eu
chart=source_worker/chart
values="$chart/examples/qualification-values.yaml"
cmp source_worker/proxy.conf "$chart/files/proxy.conf"
helm lint --strict "$chart" --kube-version 1.30.0
helm lint --strict "$chart" --kube-version 1.30.0 -f "$values"
helm template source-worker "$chart" --kube-version 1.30.0 > disabled.yaml
test ! -s disabled.yaml || ! grep -q '^kind:' disabled.yaml
helm template source-worker "$chart" --namespace companion-test \
  --kube-version 1.30.0 -f "$values" > worker.yaml
kubeconform -strict -summary -kubernetes-version 1.30.0 worker.yaml
```

Decode the rendered ConfigMap's `binaryData.nginx.conf` and compare it with
`source_worker/proxy.conf`. The chart holds a byte-for-byte copy because Helm
cannot load a file outside the packaged chart. Run the same render from an
isolated chart copy. Assert that opt-in fails without images or input names,
without approved callers, DNS or egress destinations, with a tag-only image,
with the same Secret for Vault and TLS, and without the packaged proxy file.

On a disposable, policy-enforcing hosted cluster, repeat strict validation for
the target Kubernetes version. Configure Restricted admission, default deny,
real hosted image digests and test-specific allowlists. Use an ephemeral KV v2
backend, independent issuer keys, synthetic PKI and controlled HTTPS MCP
endpoints. Run server-side dry-run and wait for Pod admission and readiness.
Record the exact chart revision, tool versions, CNI, image digests and checks.

- **Missing input object, missing key, bad token permissions or invalid proxy TLS.** No ready endpoints. No fallback listener or credentials.
- **Runtime mounts.** Worker socket directory `10001:10001` mode `0700`, socket `0600`, Vault file mode `0440`; no token in proxy or Loom and no service-account token in either container.
- **Approved caller, trusted client certificate and valid signed grant.** Bodyless HTTP/1.1 `POST /v1/live`, `POST /v1/check-access`, `POST /v1/list` and `POST /v1/capabilities` work; of the two reads only the live response has content. `POST /v1/watch` with a JSON array of ids as `application/json` works. With `inputs.enrollmentKeySecret` and enrollment on, `POST /v1/enroll` with the body `{}` returns a statement. For a worker whose profile has an authorization block, the bodyless `POST /v1/authorize/start`, `POST /v1/authorize/finish` and `POST /v1/authorize/revoke` work. Responses carry `Cache-Control: no-store`.
- **No or untrusted client certificate; wrong server name or CA; plaintext; forged or missing grant.** No protected result; no caller TLS bypass or plaintext route.
- **Extra headers, a read body, an enrollment body other than two bytes, a watch body with no length or past 524,288 bytes, transfer encoding or unlisted method/path.** Proxy forwards only the grant and fixed upstream Host, plus the type and length of the enrollment body and of the watch body; rejects disallowed requests without an upstream read.
- **Same labels in a different namespace, wrong caller labels, unapproved TCP destination/port, and unauthorized DNS.** Policy blocks them. The approved DNS, Vault and MCP destinations still work.
- **Log, volume and restart inspection.** Synthetic body and token markers absent from proxy and worker logs, termination messages and proxy temp files. No stale socket route after worker restart; readiness and mTLS recover after restart and reviewed rotation.

Remove the hosted synthetic resources after recording results. Rendering and
schema checks do not qualify mTLS, file ownership, DNS translation or CNI
enforcement.
