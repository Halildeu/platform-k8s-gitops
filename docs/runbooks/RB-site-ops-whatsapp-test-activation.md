# Saha koordinasyon — TEST activation of the WhatsApp channel

Tracked by #3905. Applies only to `k3d-test` / `platform-test`. Production is
deferred: it needs the official WhatsApp API decision first.

## What runs

| Workload | What it is | Reachable from |
|---|---|---|
| `site-ops-service` | People, tasks and the message queues, in its own PostgreSQL database `site_ops` | the gateway only (no Ingress, no api-gateway route) |
| `site-ops-waha` | WAHA (`devlikeapro/waha`, GOWS engine): the WhatsApp connection | `site-ops-service` only |

WAHA is an unofficial WhatsApp client. It is used for the pilot on a
**dedicated line** — never a personal number or a known company number,
because WhatsApp can ban a number used this way.

## Boundary (machine-checked)

`tests/governance/test_site_ops_whatsapp_gateway_boundary.py` fails if any of
this drifts:

- the gateway pod does not carry `part-of=platform`, so no namespace-wide
  allowance applies to it; its only paths are DNS, `site-ops-service:8102` and
  public addresses on 443 (private ranges excluded);
- it is `ClusterIP`, has no Ingress, runs as uid 1000 on a read-only root
  filesystem, single replica, `Recreate`;
- its image is pinned by digest;
- it receives exactly two secret entries (API key, signing key) and no
  database login;
- nothing of this renders in the production overlay.

A rendered policy is not proof the CNI enforces it; the negative probe in
"Verify" is part of acceptance.

## Known risk: the gateway image

Scanned with grype on 2027-01-01 before pinning
(`docker.io/devlikeapro/waha@sha256:34b3b517…`, release `gows-2026.12.1`,
built 2026-12-30): **36 Critical and 380 High** unique ids. 72 of the 83
Critical matches are Debian 12 base packages — ffmpeg and its codec libraries,
curl, openexr, mbedtls — most with no fix published by the distribution; the
rest are npm packages (tar, form-data, protobufjs, fast-xml-parser,
proxy-addr, mongodb driver, cross-spawn).

This is the upstream image as published; there is no cleaner release to move
to. It is accepted for the TEST pilot, and only because of what surrounds it:

- it cannot reach anything in the cluster or the office network except
  `site-ops-service:8102`, and nothing but that service can reach it;
- it runs unprivileged on a read-only filesystem, with no Kubernetes token;
- it holds two keys and the paired pilot line, no business data;
- received files are not downloaded (`WHATSAPP_DOWNLOAD_MEDIA=false`), so the
  media libraries are not fed content from outside. Whether WAHA would run
  ffmpeg on received media at all has not been measured; switching download
  off removes the question for now.

What a compromise would still give: the pilot WhatsApp line, and the signing
key — i.e. the ability to deliver forged messages to `site-ops-service` in the
name of any registered person. That is the reason this stays a pilot on a
dedicated line, and a reason production is planned on the official API.

Re-scan when the pin changes. Turning media download on (the photo slice)
needs its own decision on this list first.

## One-time preparation

1. Database and keys (TEST host; prints key names only, safe to re-run):

   ```bash
   scripts/site-ops/provision-test-pg-vault.sh
   ```

2. Vault policy. ESO may read `kv/platform/site-ops-service` only after the
   merged policy files are applied to the live Vault — a merge alone does not
   do that:

   ```bash
   scripts/ops/vault-policy-reconcile.sh --dry-run
   scripts/ops/vault-policy-reconcile.sh
   ```

3. After ArgoCD has synced: `ExternalSecret/site-ops-service-secrets` must be
   `SecretSynced`, then both Deployments `1/1`.

## Pairing the line

The gateway has no dashboard. Pairing is done through its API from inside the
cluster; the key never leaves the pod's environment:

```bash
K="kubectl --context k3d-test -n platform-test"
# create + start the session
$K exec deploy/site-ops-waha -- sh -c \
  'curl -s -X POST -H "X-Api-Key: $WAHA_API_KEY" -H "Content-Type: application/json" \
     -d "{\"name\":\"default\",\"start\":true}" http://127.0.0.1:3000/api/sessions'
# QR as an image; scan it from WhatsApp > Linked devices on the dedicated phone
$K exec deploy/site-ops-waha -- sh -c \
  'curl -s -H "X-Api-Key: $WAHA_API_KEY" -H "Accept: image/png" \
     http://127.0.0.1:3000/api/default/auth/qr' > site-ops-qr.png
# status: expect WORKING after the scan
$K exec deploy/site-ops-waha -- sh -c \
  'curl -s -H "X-Api-Key: $WAHA_API_KEY" http://127.0.0.1:3000/api/sessions/default'
```

The QR expires in under a minute; fetch it again if the scan is late. The
paired session lives on the PVC `site-ops-waha-sessions`; deleting the PVC
means pairing again and loses nothing else.

## People

The channel answers only active people registered under the organisation id
in `SITE_OPS_ORG_ID`. Until the directory screen exists, people are inserted
into `site_ops.site_ops_service.person` directly, phone as digits with country
code (`905321234567`).

## Verify

- Up: both pods `Running`, `imageID` equals the pinned digests.
- Functional: `POST /internal/channel/waha/webhook` without a signature
  answers 401 (not 503: the channel is on); a registered person writing
  "işlerim" gets the list; a stranger gets no answer and the row is
  `UNKNOWN_SENDER`.
- Isolation: from the gateway pod, `postgres:5432`, `keycloak:8080` and
  another platform Service must time out; `site-ops-service:8102` must answer.

## Roll back

Remove the two `resources` lines, the NetworkPolicy line, the two image
entries and the three patches from `kustomize/overlays/test/kustomization.yaml`
(one revert of the activation commit). The database and the Vault entry can
stay; nothing reads them once the workloads are gone.
