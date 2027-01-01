"""No rendered workload lists the same containerPort/protocol twice.

`ports` is a map keyed by (containerPort, protocol). A client-side
`kustomize build` accepts a duplicate; server-side apply — which is how Argo CD
applies these overlays — refuses the whole object:

    failed to create typed patch object (...; apps/v1, Kind=Deployment):
    .spec.template.spec.containers[name="..."].ports: duplicate entries for key
    [containerPort=8102,protocol="TCP"]

Measured 2027-01-01 (#3905): `site-ops-service` was copied from a base that
names one port twice (`http` and `management`). That base survives only
because its overlay patch happens to be a strategic merge, which collapses the
two entries; the copy was patched by JSON patch and reached the cluster with
both. Every build gate was green; the Deployment never existed.
"""
from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
OVERLAYS = ("kustomize/overlays/test", "kustomize/overlays/prod")


def _render(overlay: str) -> list[dict]:
    command = (
        ["kubectl", "kustomize", overlay]
        if shutil.which("kubectl")
        else ["kustomize", "build", overlay]
    )
    rendered = subprocess.run(
        command, cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout
    return [doc for doc in yaml.safe_load_all(rendered) if doc]


def _pod_spec(doc: dict) -> dict | None:
    kind = doc.get("kind")
    spec = doc.get("spec") or {}
    if kind in ("Deployment", "StatefulSet", "DaemonSet", "Job", "ReplicaSet"):
        return (spec.get("template") or {}).get("spec")
    if kind == "CronJob":
        return (((spec.get("jobTemplate") or {}).get("spec") or {}).get("template") or {}).get("spec")
    if kind == "Pod":
        return spec
    return None


def duplicate_ports(docs: list[dict]) -> list[str]:
    found = []
    for doc in docs:
        pod = _pod_spec(doc)
        if not pod:
            continue
        for group in ("initContainers", "containers"):
            for container in pod.get(group) or []:
                seen: set[tuple[int, str]] = set()
                for port in container.get("ports") or []:
                    key = (port.get("containerPort"), port.get("protocol", "TCP"))
                    if key in seen:
                        found.append(
                            f"{doc['kind']}/{doc['metadata']['name']} "
                            f"container {container['name']}: {key[0]}/{key[1]} twice"
                        )
                    seen.add(key)
    return found


class NoDuplicateContainerPortsTest(unittest.TestCase):
    def test_rendered_overlays_have_no_duplicate_container_ports(self) -> None:
        for overlay in OVERLAYS:
            with self.subTest(overlay=overlay):
                docs = _render(overlay)
                workloads = [d for d in docs if _pod_spec(d)]
                self.assertGreater(len(workloads), 10, "render is not vacuous")
                self.assertEqual(duplicate_ports(docs), [])

    def test_the_detector_sees_a_duplicate(self) -> None:
        def deployment(ports: list[dict]) -> dict:
            return {
                "kind": "Deployment",
                "metadata": {"name": "x"},
                "spec": {"template": {"spec": {"containers": [{"name": "c", "ports": ports}]}}},
            }

        twice = [
            {"name": "http", "containerPort": 8102, "protocol": "TCP"},
            {"name": "management", "containerPort": 8102},
        ]
        self.assertEqual(
            duplicate_ports([deployment(twice)]), ["Deployment/x container c: 8102/TCP twice"]
        )
        # Same number on another protocol is a different key, not a duplicate.
        mixed = [{"containerPort": 53, "protocol": "TCP"}, {"containerPort": 53, "protocol": "UDP"}]
        self.assertEqual(duplicate_ports([deployment(mixed)]), [])


if __name__ == "__main__":
    unittest.main()
