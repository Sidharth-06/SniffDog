"""Real-stack intake and verification: Alertmanager alerts in, Prometheus metrics as the judge."""

import asyncio
import time

import httpx

from backend.harness import FixHarness, FixMemory, Outcome, RunbookProposer
from backend.harness.alertmanager import incident_id, translate, workload_of
from backend.harness.prometheus import (
    PrometheusMetricSource,
    RoutingMetricSource,
    k8s_entity_id,
    parse_k8s_entity,
)

from .harness_helpers import RUNBOOKS, FakeClock, RealishExecutor, ScriptedMetrics


def run(coro):
    return asyncio.run(coro)


def _vector(value, ts=None, n=1):
    ts = time.time() if ts is None else ts
    return {"status": "success", "data": {"resultType": "vector",
                                          "result": [{"metric": {}, "value": [ts, str(value)]}] * n}}


def _prom(handler) -> PrometheusMetricSource:
    return PrometheusMetricSource("http://prom.test", transport=httpx.MockTransport(handler))


# ── Prometheus source ────────────────────────────────────────────────────────

def test_templates_are_scoped_to_the_workload_and_escaped():
    src = _prom(lambda r: httpx.Response(200, json=_vector(1)))
    q = src.query_for(k8s_entity_id("shop", "checkout-api"), "memory_usage")
    assert 'namespace="shop"' in q and 'pod=~"checkout-api-' in q and "$" not in q
    assert src.query_for("svc:checkout", "memory_usage") is None  # not a k8s entity
    assert src.query_for(k8s_entity_id("shop", "x"), "no_such_metric") is None
    assert parse_k8s_entity("k8s/shop/checkout-api") == ("shop", "checkout-api")
    assert parse_k8s_entity("k8s/shop") is None


def test_missing_stale_nan_or_ambiguous_data_is_never_a_value():
    responses = iter([
        _vector(87.5),
        {"status": "success", "data": {"resultType": "vector", "result": []}},
        _vector(87.5, ts=time.time() - 3600),
        _vector("NaN"),
        _vector(1, n=2),
        {"status": "error", "error": "bad query"},
    ])
    src = _prom(lambda r: httpx.Response(200, json=next(responses)))
    ent = k8s_entity_id("shop", "checkout-api")
    assert run(src.read(ent, "memory_usage")) == 87.5
    for _ in range(5):
        assert run(src.read(ent, "memory_usage")) is None


def test_prometheus_outage_reads_as_no_data():
    def down(request):
        raise httpx.ConnectError("refused", request=request)

    assert run(_prom(down).read(k8s_entity_id("shop", "a"), "cpu_usage")) is None


def test_only_metrics_with_live_data_are_offered_to_the_model():
    def handler(request):
        q = request.url.params["query"]
        return httpx.Response(200, json=_vector(40) if "memory_working_set" in q else
                              {"status": "success", "data": {"result": []}})

    src = _prom(handler)
    assert run(src.alist_metrics(k8s_entity_id("shop", "a"))) == ["memory_usage", "memory_working_set"]


def test_routing_keeps_non_kubernetes_entities_on_the_store():
    fallback = ScriptedMetrics(FakeClock())
    fallback.set("svc:x", "memory_usage", lambda m: 12.0)
    src = RoutingMetricSource(_prom(lambda r: httpx.Response(200, json=_vector(99))), fallback)
    assert run(src.read("svc:x", "memory_usage")) == 12.0
    assert run(src.read(k8s_entity_id("ns", "x"), "memory_usage")) == 99.0
    assert run(src.alist_metrics("svc:x")) == ["memory_usage"]


# ── Alertmanager intake ──────────────────────────────────────────────────────

def _alert(name="ContainerMemoryNearLimit", status="firing", **labels):
    base = {"alertname": name, "namespace": "shop", "pod": "checkout-api-7d9f8b6c5d-x2k4q", "severity": "critical"}
    return {
        "status": status, "labels": {**base, **labels},
        "annotations": {"summary": "checkout-api memory at 92% of limit"},
        "startsAt": "2026-10-12T09:00:00Z", "endsAt": "0001-01-01T00:00:00Z",
        "generatorURL": "http://prom/graph?g0.expr=...", "fingerprint": "a1b2c3d4e5f60718",
    }


def _payload(*alerts):
    return {"version": "4", "groupKey": "{}:{alertname=\"x\"}", "status": "firing", "receiver": "sniffdog",
            "groupLabels": {}, "commonLabels": {}, "commonAnnotations": {}, "externalURL": "http://am",
            "alerts": list(alerts)}


def test_firing_alert_becomes_a_scoped_incident_with_a_stable_id():
    tr = translate(_payload(_alert()))
    (inc,) = tr.incidents
    assert inc["entity_id"] == "k8s/shop/checkout-api"
    assert (inc["namespace"], inc["deployment"], inc["failure_type"]) == ("shop", "checkout-api", "oom")
    assert inc["root_cause_attribution"][0] == {"metric": "Memory usage", "metric_key": "memory_usage",
                                                "direction": "up"}
    assert inc["id"] == incident_id(_alert()) == translate(_payload(_alert())).incidents[0]["id"]


def test_alerts_are_never_guessed_into_a_fix():
    tr = translate(_payload(
        _alert(name="SomethingOdd"),                                    # unknown rule
        _alert(pod="postgres-0"),                                       # StatefulSet pod, not a Deployment
        _alert(namespace="Not_A_Namespace"),                            # invalid namespace
        _alert(name="SomethingOdd", sniffdog_failure_type="latency_spike"),  # explicit mapping wins
        _alert(status="resolved"),
    ))
    assert [s.reason.split(" ")[0] for s in tr.skipped] == ["no", "alert", "alert"]
    assert [i["failure_type"] for i in tr.incidents] == ["latency_spike"]
    assert tr.resolved == [incident_id(_alert())]


def test_workload_resolution():
    assert workload_of({"deployment": "api"}) == "api"
    assert workload_of({"pod": "checkout-api-7d9f8b6c5d-x2k4q"}) == "checkout-api"
    assert workload_of({"pod": "postgres-0"}) is None
    assert workload_of({}) is None


# ── end to end: alert -> plan -> canary judged by Prometheus -> memory ───────

def test_alert_to_confirmed_fix_judged_on_prometheus():
    clock = FakeClock()
    applied = {"at": None}

    def handler(request):
        q = request.url.params["query"]
        if "container_memory_working_set_bytes" in q and "kube_pod_container_resource_limits" in q:
            if 'pod=~"checkout-api-sdt' in q:  # causal canary treatment arm: the raised limit relieves it
                return httpx.Response(200, json=_vector(55.0 + clock.t % 3 * 0.2))
            if 'pod=~"checkout-api-sdb' in q:  # baseline arm: same traffic, no change
                return httpx.Response(200, json=_vector(92.0 + clock.t % 3 * 0.2))
            healed = applied["at"] is not None and clock.t - applied["at"] > 30  # the real workload, once promoted
            return httpx.Response(200, json=_vector(55.0 if healed else 92.0))
        return httpx.Response(200, json={"status": "success", "data": {"result": []}})

    executor = RealishExecutor(on_apply=lambda a: applied.__setitem__("at", applied["at"] or clock.t))
    prom = _prom(handler)
    harness = FixHarness(FixMemory(), [RunbookProposer(RUNBOOKS)], RoutingMetricSource(prom, ScriptedMetrics(clock)),
                         executor, poll_interval=5.0, clock=clock.now, sleep=clock.sleep)

    (inc,) = translate(_payload(_alert())).incidents
    plan = run(harness.plan(inc))
    assert plan.proposals, plan.to_dict()
    top = plan.proposals[0].contract
    assert {a.namespace for a in top.actions if a.namespace} == {"shop"}
    assert {a.target for a in top.actions if a.kind.value != "notify"} == {"checkout-api"}
    assert [e.metric for e in top.expectations] == ["memory_usage"]

    report = run(harness.execute(top.id, approved_by="alice"))
    assert report.outcome is Outcome.CONFIRMED, report
    assert report.evidence.value == "causal"  # arms judged on PromQL per arm, then promoted
    assert executor.arms == {}
    assert harness.memory.get_prediction(inc["id"])["source"] == "alertmanager"
    assert harness.memory.get_attempt(top.id).outcome is Outcome.CONFIRMED
