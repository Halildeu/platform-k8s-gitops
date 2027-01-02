"""Fail-closed guards for the site-ops WhatsApp gateway in TEST (#3905).

``site-ops-waha`` is a third-party, unofficial WhatsApp client that handles
content from outside. It can pair and drive a WhatsApp account, so the whole
point of its placement is what it can NOT reach and who can NOT reach it.
These checks fail when that placement drifts: a platform label that would open
the namespace to it, an ingress, a wider network path, a floating image, a
database credential in its environment, or an appearance in production.
"""

from functools import lru_cache
from pathlib import Path
import ipaddress
import shutil
import subprocess

import yaml


REPO_ROOT = Path(__file__).resolve().parents[2]
GATEWAY = "site-ops-waha"
SERVICE = "site-ops-service"
PRIVATE_RANGES = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8")


@lru_cache(maxsize=None)
def _render(overlay: str) -> tuple[dict, ...]:
    command = (
        ["kubectl", "kustomize", overlay]
        if shutil.which("kubectl")
        else ["kustomize", "build", overlay]
    )
    rendered = subprocess.run(
        command, cwd=REPO_ROOT, check=True, capture_output=True, text=True
    ).stdout
    return tuple(doc for doc in yaml.safe_load_all(rendered) if isinstance(doc, dict))


def _test() -> tuple[dict, ...]:
    return _render("kustomize/overlays/test")


def _one(kind: str, name: str) -> dict:
    found = [
        doc for doc in _test()
        if doc.get("kind") == kind and doc["metadata"]["name"] == name
    ]
    assert len(found) == 1, f"expected exactly one {kind}/{name}, found {len(found)}"
    return found[0]


def _pod_labels(deployment: str) -> dict[str, str]:
    return _one("Deployment", deployment)["spec"]["template"]["metadata"]["labels"]


def _selects(selector: dict, labels: dict[str, str]) -> bool:
    if any(labels.get(k) != v for k, v in selector.get("matchLabels", {}).items()):
        return False
    for expression in selector.get("matchExpressions", []):
        key, operator, values = expression["key"], expression["operator"], expression.get("values", [])
        if operator == "In":
            matched = labels.get(key) in values
        elif operator == "NotIn":
            matched = labels.get(key) not in values
        elif operator == "Exists":
            matched = key in labels
        elif operator == "DoesNotExist":
            matched = key not in labels
        else:
            raise AssertionError(f"unknown selector operator: {operator}")
        if not matched:
            return False
    return True


def _policies_selecting(labels: dict[str, str]) -> list[dict]:
    return [
        doc for doc in _test()
        if doc.get("kind") == "NetworkPolicy" and _selects(doc["spec"].get("podSelector", {}), labels)
    ]


def test_gateway_is_not_a_platform_workload():
    # part-of=platform is what the namespace-wide allowances key on. With it
    # the gateway could reach, and be reached by, every platform pod.
    assert _pod_labels(GATEWAY).get("app.kubernetes.io/part-of") != "platform"


def test_only_its_own_policy_grants_the_gateway_anything():
    granting = sorted(
        policy["metadata"]["name"]
        for policy in _policies_selecting(_pod_labels(GATEWAY))
        if policy["spec"].get("ingress") or policy["spec"].get("egress")
    )
    assert granting == [GATEWAY]


def test_gateway_is_reached_only_by_site_ops_service_on_its_api_port():
    ingress = _one("NetworkPolicy", GATEWAY)["spec"]["ingress"]
    assert ingress == [{
        "from": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": SERVICE}}}],
        "ports": [{"protocol": "TCP", "port": 3000}],
    }]


def test_gateway_reaches_only_dns_site_ops_service_and_public_https():
    egress = _one("NetworkPolicy", GATEWAY)["spec"]["egress"]
    assert len(egress) == 3

    dns, service, internet = egress
    assert dns["to"] == [{
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
        "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
    }]
    assert sorted((p["protocol"], p["port"]) for p in dns["ports"]) == [("TCP", 53), ("UDP", 53)]

    assert service == {
        "to": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": SERVICE}}}],
        "ports": [{"protocol": "TCP", "port": 8102}],
    }

    assert internet["ports"] == [{"protocol": "TCP", "port": 443}]
    assert len(internet["to"]) == 1
    block = internet["to"][0]["ipBlock"]
    assert block["cidr"] == "0.0.0.0/0"
    excluded = [ipaddress.ip_network(cidr) for cidr in block["except"]]
    for private in PRIVATE_RANGES:
        network = ipaddress.ip_network(private)
        assert any(network.subnet_of(item) for item in excluded), f"{private} is reachable"


def test_nothing_outside_the_namespace_path_exposes_either_workload():
    assert _one("Service", GATEWAY)["spec"].get("type", "ClusterIP") == "ClusterIP"
    assert _one("Service", SERVICE)["spec"].get("type", "ClusterIP") == "ClusterIP"
    for doc in _test():
        if doc.get("kind") != "Ingress":
            continue
        assert "site-ops" not in yaml.safe_dump(doc), f"Ingress {doc['metadata']['name']} exposes site-ops"


def test_gateway_pod_is_pinned_unprivileged_and_single():
    deployment = _one("Deployment", GATEWAY)
    assert deployment["spec"]["strategy"] == {"type": "Recreate"}
    assert deployment["spec"]["replicas"] == 1

    pod = deployment["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["runAsUser"] != 0

    (container,) = pod["containers"]
    image = container["image"]
    assert image.startswith("docker.io/devlikeapro/waha@sha256:"), image
    assert len(image.split("@sha256:")[1]) == 64
    security = container["securityContext"]
    assert security["allowPrivilegeEscalation"] is False
    assert security["readOnlyRootFilesystem"] is True
    assert security["capabilities"]["drop"] == ["ALL"]


def test_gateway_receives_only_its_two_keys_and_no_database_login():
    (container,) = _one("Deployment", GATEWAY)["spec"]["template"]["spec"]["containers"]
    assert "envFrom" not in container
    from_secret = {
        item["name"]: (item["valueFrom"]["secretKeyRef"]["name"], item["valueFrom"]["secretKeyRef"]["key"])
        for item in container["env"]
        if "valueFrom" in item
    }
    assert from_secret == {
        "WAHA_API_KEY": ("site-ops-service-secrets", "SITE_OPS_WAHA_API_KEY"),
        "WHATSAPP_HOOK_HMAC_KEY": ("site-ops-service-secrets", "SITE_OPS_WAHA_HMAC_KEY"),
    }
    plain = {item["name"]: item["value"] for item in container["env"] if "value" in item}
    assert plain["WHATSAPP_HOOK_URL"] == "http://site-ops-service:8102/internal/channel/waha/webhook"
    assert plain["WHATSAPP_HOOK_EVENTS"] == "message"
    assert plain["WHATSAPP_DOWNLOAD_MEDIA"] == "false"
    assert plain["WAHA_DASHBOARD_ENABLED"] == "false"
    assert plain["WHATSAPP_SWAGGER_ENABLED"] == "false"


def test_both_sides_read_the_same_two_keys():
    documents = yaml.safe_load_all(
        (REPO_ROOT / "kustomize/overlays/test/eso/site-ops-service/externalsecret.yaml").read_text(encoding="utf-8")
    )
    (external_secret,) = [doc for doc in documents if isinstance(doc, dict)]
    mapping = {
        item["secretKey"]: (item["remoteRef"]["key"], item["remoteRef"]["property"])
        for item in external_secret["spec"]["data"]
    }
    assert mapping == {
        "SITE_OPS_DB_USERNAME": ("kv/platform/site-ops-service", "db_username"),
        "SITE_OPS_DB_PASSWORD": ("kv/platform/site-ops-service", "db_password"),
        "SITE_OPS_WAHA_API_KEY": ("kv/platform/site-ops-service", "waha_api_key"),
        "SITE_OPS_WAHA_HMAC_KEY": ("kv/platform/site-ops-service", "waha_hmac_key"),
        # Not the gateway's: it is handed its two keys by name (test above),
        # so the bridge's secret reaches site-ops-service only.
        "SITE_OPS_ASSIST_TOKEN": ("kv/platform/site-ops-service", "assist_token"),
    }


def test_site_ops_service_can_reach_the_gateway_and_be_called_back():
    policy = _one("NetworkPolicy", "site-ops-service-waha")
    assert policy["spec"]["podSelector"] == {"matchLabels": {"app.kubernetes.io/name": SERVICE}}
    assert policy["spec"]["egress"] == [{
        "to": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": GATEWAY}}}],
        "ports": [{"protocol": "TCP", "port": 3000}],
    }]
    assert policy["spec"]["ingress"] == [{
        "from": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": GATEWAY}}}],
        "ports": [{"protocol": "TCP", "port": 8102}],
    }]


def test_channel_is_on_in_test_with_a_fixed_organisation():
    data = _one("ConfigMap", "site-ops-service-config")["data"]
    assert data["SITE_OPS_WAHA_ENABLED"] == "true"
    assert data["SITE_OPS_WAHA_BASE_URL"] == "http://site-ops-waha:3000"
    assert len(data["SITE_OPS_ORG_ID"]) == 36


def test_pictures_are_shown_in_test_while_nothing_is_fetched_on_arrival():
    data = _one("ConfigMap", "site-ops-service-config")["data"]
    assert data["SITE_OPS_PICTURES_SHOW_ENABLED"] == "true"
    # Off everywhere an overlay does not say otherwise.
    base = yaml.safe_load(
        (REPO_ROOT / "kustomize/base/apps/site-ops-service/configmap.yaml").read_text(encoding="utf-8")
    )
    assert "SITE_OPS_PICTURES_SHOW_ENABLED" not in base["data"]
    # The gateway itself still downloads nothing when a message arrives.
    (container,) = _one("Deployment", GATEWAY)["spec"]["template"]["spec"]["containers"]
    plain = {item["name"]: item["value"] for item in container["env"] if "value" in item}
    assert plain["WHATSAPP_DOWNLOAD_MEDIA"] == "false"
    # The ConfigMap is read at start: the change has to roll the pod.
    annotations = _one("Deployment", SERVICE)["spec"]["template"]["metadata"]["annotations"]
    assert annotations["site-ops.acik.com/config-rev"]


def test_requests_from_outside_the_directory_are_taken_only_where_an_overlay_says_so():
    data = _one("ConfigMap", "site-ops-service-config")["data"]
    assert data["SITE_OPS_REQUESTS_ACCEPT_UNREGISTERED"] == "true"
    # Off everywhere an overlay does not say otherwise: the service's own
    # default keeps nothing a number outside the directory writes.
    base = yaml.safe_load(
        (REPO_ROOT / "kustomize/base/apps/site-ops-service/configmap.yaml").read_text(encoding="utf-8")
    )
    assert "SITE_OPS_REQUESTS_ACCEPT_UNREGISTERED" not in base["data"]
    # Taking their words is not taking their files.
    (container,) = _one("Deployment", GATEWAY)["spec"]["template"]["spec"]["containers"]
    plain = {item["name"]: item["value"] for item in container["env"] if "value" in item}
    assert plain["WHATSAPP_DOWNLOAD_MEDIA"] == "false"


def test_only_the_named_person_is_read_by_the_model_and_only_in_test():
    data = _one("ConfigMap", "site-ops-service-config")["data"]
    assert data["SITE_OPS_ASSIST_ENABLED"] == "true"
    assert data["SITE_OPS_ASSIST_BASE_URL"] == "http://site-ops-ai-bridge:18102"
    # The model is reached with one person's own subscription, which covers
    # that person's own messages and nobody else's. A second id here needs the
    # bridge on an API key first.
    persons = [item for item in data["SITE_OPS_ASSIST_PERSONS"].split(",") if item.strip()]
    assert len(persons) == 1 and len(persons[0]) == 36
    base = yaml.safe_load(
        (REPO_ROOT / "kustomize/base/apps/site-ops-service/configmap.yaml").read_text(encoding="utf-8")
    )
    assert not [key for key in base["data"] if key.startswith("SITE_OPS_ASSIST")]
    # The service's secret carries the bridge's shared secret, from Vault.
    secret = yaml.safe_load(
        (REPO_ROOT / "kustomize/overlays/test/eso/site-ops-service/externalsecret.yaml").read_text(encoding="utf-8")
    )
    refs = {item["secretKey"]: item["remoteRef"] for item in secret["spec"]["data"]}
    assert refs["SITE_OPS_ASSIST_TOKEN"] == {"key": "kv/platform/site-ops-service", "property": "assist_token"}
    # Re-running the provisioning script must not drop it.
    provision = (REPO_ROOT / "scripts/site-ops/provision-test-pg-vault.sh").read_text(encoding="utf-8")
    assert "existing_field assist_token" in provision and 'secret["assist_token"]' in provision


def test_the_bridge_is_reached_by_site_ops_service_alone():
    service = _one("Service", "site-ops-ai-bridge")
    assert service["spec"].get("type", "ClusterIP") == "ClusterIP"
    assert "selector" not in service["spec"]
    endpoints = _one("Endpoints", "site-ops-ai-bridge")
    (subset,) = endpoints["subsets"]
    (address,) = subset["addresses"]
    (port,) = subset["ports"]
    assert ipaddress.ip_address(address["ip"]).is_private
    assert port["port"] == service["spec"]["ports"][0]["port"] == 18102

    policy = _one("NetworkPolicy", "site-ops-service-ai-bridge")
    assert policy["spec"]["podSelector"] == {"matchLabels": {"app.kubernetes.io/name": SERVICE}}
    assert policy["spec"]["policyTypes"] == ["Egress"]
    assert policy["spec"]["egress"] == [{
        "to": [{"ipBlock": {"cidr": address["ip"] + "/32"}}],
        "ports": [{"protocol": "TCP", "port": 18102}],
    }]

    # Nobody else: no other policy in the namespace opens that port, and the
    # WhatsApp gateway (which talks to the internet) cannot reach a private
    # address at all.
    for doc in _test():
        if doc.get("kind") != "NetworkPolicy" or doc["metadata"]["name"] == "site-ops-service-ai-bridge":
            continue
        for rule in doc["spec"].get("egress") or []:
            ports = [item.get("port") for item in rule.get("ports") or []]
            assert 18102 not in ports, doc["metadata"]["name"]
            if not ports and doc["spec"].get("podSelector") == {}:
                raise AssertionError(f"{doc['metadata']['name']} opens every port to every pod")
    gateway_policies = [policy["metadata"]["name"] for policy in _policies_selecting(_pod_labels(GATEWAY))
                        if policy["spec"].get("egress")]
    assert gateway_policies == [GATEWAY]


def test_production_carries_none_of_it():
    rendered = yaml.safe_dump_all(_render("kustomize/overlays/prod"))
    assert "site-ops" not in rendered
    assert "devlikeapro" not in rendered
