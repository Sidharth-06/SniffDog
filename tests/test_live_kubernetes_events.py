"""Optional live smoke test for Kubernetes event access."""

import pytest
from kubernetes import client, config
from kubernetes.client.rest import ApiException
from kubernetes.config.config_exception import ConfigException
from urllib3.exceptions import MaxRetryError


def test_kubernetes_events_can_be_listed_when_kubeconfig_exists():
    try:
        config.load_kube_config()
    except ConfigException:
        pytest.skip("No kubeconfig is available for the live Kubernetes smoke test")

    v1 = client.CoreV1Api()
    try:
        events = v1.list_event_for_all_namespaces(limit=5, _request_timeout=3)
    except (MaxRetryError, ApiException) as exc:
        pytest.skip(f"Kubernetes API in kubeconfig is not reachable: {type(exc).__name__}")
    assert hasattr(events, "items")

