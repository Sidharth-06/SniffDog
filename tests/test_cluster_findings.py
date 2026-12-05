"""Cluster reads lead with findings, so even a small model starts from the evidence instead of raw JSON."""

from types import SimpleNamespace as NS

from sniffdog.cluster import ClusterReader, findings


def _pod(last_reason="OOMKilled", exit_code=137, restarts=4, waiting=None):
    term = NS(reason=last_reason, exit_code=exit_code, message=None) if last_reason else None
    wait = NS(reason=waiting, exit_code=None, message="back-off") if waiting else None
    status = NS(name="app", ready=False, restart_count=restarts,
                state=NS(running=None, waiting=wait, terminated=None),
                last_state=NS(running=None, waiting=None, terminated=term))
    return NS(status=NS(phase="Running", container_statuses=[status], conditions=[]), spec=NS(node_name="n1"))


def _deployment(ready=0, limits=None):
    c = NS(name="app", image="nginx:1.27", resources=NS(limits=limits, requests={"memory": "32Mi"}))
    return NS(spec=NS(replicas=2, selector=NS(match_labels={"app": "x"}), template=NS(spec=NS(containers=[c]))),
              status=NS(ready_replicas=ready, available_replicas=ready, conditions=[]))


def test_an_oom_killed_pod_is_named_first():
    reader = ClusterReader(core=NS(read_namespaced_pod=lambda n, ns: _pod()), apps=NS(), prometheus_url="")
    out = reader.describe("pod", "checkout-1", "demo")
    assert out.startswith("FINDINGS:")
    assert "container app was OOMKilled (exit 137) and has restarted 4 times" in out
    assert "DETAIL:" in out  # the raw facts are still there


def test_a_crash_looping_pod_says_so():
    f = findings("pod", {"containers": [{"name": "app", "ready": False, "restarts": 9,
                                         "state": {"waiting": {"reason": "CrashLoopBackOff"}}, "last_state": None}]})
    assert "container app is in CrashLoopBackOff" in " ".join(f)


def test_a_deployment_short_of_ready_replicas_and_without_a_memory_limit():
    reader = ClusterReader(core=NS(), apps=NS(read_namespaced_deployment=lambda n, ns: _deployment(ready=0)),
                           prometheus_url="")
    out = reader.describe("deployment", "checkout", "demo")
    assert "only 0 of 2 replicas are ready" in out and "container app has no memory limit" in out


def test_a_healthy_deployment_says_nothing_looks_wrong():
    f = findings("deployment", {"replicas": {"desired": 2, "ready": 2, "available": 2},
                                "containers": [{"name": "app", "resources": {"limits": {"memory": "64Mi"}}}],
                                "conditions": []})
    assert f == ["nothing looks wrong in the spec or status"]
