"""The Claude Code guard: spot shell commands that change a live cluster and route fixes to the referee."""

import io
import json

import pytest

from sniffdog import guard


@pytest.mark.parametrize("cmd", [
    "kubectl get pods -n shop",
    "kubectl -n shop logs deploy/checkout --tail=50",
    "kubectl describe deployment checkout",
    "kubectl top pods",
    "kubectl rollout status deploy/checkout",
    "kubectl diff -f fix.yaml",
    "kubectl apply -f fix.yaml --dry-run=server",
    "kubectl set image deploy/checkout app=img:2 --dry-run=client -o yaml",
    "helm list -A",
    "helm template ./chart",
    "echo 'kubectl apply -f x.yaml'",
    "grep -r kubectl docs/",
    "git commit -m 'kubectl delete pod'",
    "",
])
def test_read_only_and_unrelated_commands_pass(cmd):
    assert guard.classify(cmd) is None


@pytest.mark.parametrize("cmd", [
    "kubectl apply -f fix.yaml",
    "kubectl patch deploy checkout -p '{\"spec\":{}}'",
    "kubectl scale deploy/checkout --replicas=0",
    "kubectl delete pod checkout-7d9f",
    "kubectl rollout undo deploy/checkout",
    "kubectl rollout restart deploy/checkout",
    "kubectl edit deploy/checkout",
    "kubectl --context prod -n shop replace -f d.yaml",
    "helm upgrade checkout ./chart -n shop",
    "helm rollback checkout 3",
    "oc apply -f fix.yaml",
    "kubectl get pods && kubectl scale deploy/x --replicas=3",
    "KUBECONFIG=/tmp/k kubectl apply -f x.yaml",
    "sudo kubectl apply -f x.yaml",
    "bash -c \"kubectl apply -f x.yaml\"",
    "kubectl set image statefulset/db db=postgres:17",
])
def test_cluster_changes_are_caught_without_a_proposal(cmd):
    hit = guard.classify(cmd)
    assert hit is not None
    assert hit.proposal is None


def test_set_resources_becomes_a_submit_fix_proposal():
    hit = guard.classify("kubectl set resources deployment/checkout -c app --limits=memory=96Mi,cpu=500m -n shop")
    assert hit.proposal == {
        "workload": {"namespace": "shop", "deployment": "checkout"},
        "change": [{"container": "app", "resources": {"limits": {"memory": "96Mi", "cpu": "500m"}}}],
    }


def test_set_image_with_namespace_before_the_verb():
    hit = guard.classify("kubectl -n shop set image deploy/checkout app=registry.local/checkout:1.4.2")
    assert hit.proposal == {
        "workload": {"namespace": "shop", "deployment": "checkout"},
        "change": [{"container": "app", "image": "registry.local/checkout:1.4.2"}],
    }


def test_set_env_sets_and_unsets():
    hit = guard.classify("kubectl set env deployment checkout --namespace=shop -c app DB_HOST=db.internal LOG_LEVEL-")
    assert hit.proposal == {
        "workload": {"namespace": "shop", "deployment": "checkout"},
        "change": [{"container": "app", "env": {"DB_HOST": "db.internal", "LOG_LEVEL": None}}],
    }


def test_unknown_namespace_is_left_out_not_guessed():
    hit = guard.classify("kubectl set image deployment/checkout app=img:2")
    assert hit.proposal["workload"] == {"deployment": "checkout"}


def test_set_resources_without_a_container_has_no_proposal():
    assert guard.classify("kubectl set resources deploy/checkout --limits=memory=96Mi").proposal is None


def test_unparseable_quotes_do_not_crash():
    assert guard.classify("kubectl apply -f 'x.yaml") is not None
    assert guard.classify("echo 'unterminated") is None


def _event(cmd, tool="Bash"):
    return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {"command": cmd}}


def test_block_mode_denies_and_tells_claude_what_to_submit():
    out = guard.decide(_event("kubectl -n shop set image deploy/checkout app=img:2"), mode="block")
    spec = out["hookSpecificOutput"]
    assert spec["permissionDecision"] == "deny"
    assert "submit_fix" in spec["permissionDecisionReason"]
    assert '"image": "img:2"' in spec["permissionDecisionReason"]
    assert "changes nothing in the cluster" in spec["permissionDecisionReason"]


def test_ask_mode_asks_the_person():
    out = guard.decide(_event("kubectl apply -f fix.yaml"), mode="ask")
    assert out["hookSpecificOutput"]["permissionDecision"] == "ask"


def test_off_mode_and_harmless_commands_say_nothing():
    assert guard.decide(_event("kubectl apply -f fix.yaml"), mode="off") is None
    assert guard.decide(_event("kubectl get pods"), mode="block") is None
    assert guard.decide({"tool_name": "Read", "tool_input": {"file_path": "x"}}, mode="block") is None


def test_powershell_tool_is_guarded_too():
    assert guard.decide(_event("kubectl apply -f fix.yaml", tool="PowerShell"), mode="block") is not None


def test_main_reads_stdin_and_never_fails_the_tool_call(monkeypatch, capsys):
    monkeypatch.setenv("SNIFFDOG_GUARD", "block")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_event("kubectl apply -f x.yaml"))))
    assert guard.main() == 0
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "deny"

    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert guard.main() == 0
    assert capsys.readouterr().out == ""


def test_auto_mode_redirects_what_the_referee_can_test_and_asks_about_the_rest():
    redirect = guard.decide(_event("kubectl -n shop set image deploy/checkout app=img:2"), mode="auto")
    assert redirect["hookSpecificOutput"]["permissionDecision"] == "deny"
    other = guard.decide(_event("helm upgrade checkout ./chart"), mode="auto")
    assert other["hookSpecificOutput"]["permissionDecision"] == "ask"


def test_unknown_mode_falls_back_to_auto(monkeypatch):
    monkeypatch.setenv("SNIFFDOG_GUARD", "whatever")
    assert guard.mode_from_env() == "auto"


@pytest.mark.parametrize("cmd", ["sniffdog referee approve sub_1", "sniffdog referee promote sub_1",
                                 "uv run sniffdog referee approve sub_1",
                                 "sniffdog review fc_1 --approve --yes", "sniffdog review --approve -y fc_1",
                                 "SNIFFDOG_UNATTENDED_APPROVE=1 sniffdog review fc_1 --approve --yes",
                                 "python -m sniffdog referee promote sub_1",
                                 "echo ok && timeout 60 sniffdog review fc_1 --approve --yes"])
@pytest.mark.parametrize("mode", ["auto", "ask", "block"])
def test_an_agent_approving_its_own_fix_is_always_refused(cmd, mode):
    hit = guard.classify(cmd)
    assert hit is not None and hit.kind == "approval" and hit.proposal is None
    out = guard.decide(_event(cmd), mode=mode)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"  # never "ask": approving is the person's
    assert "for a person" in out["hookSpecificOutput"]["permissionDecisionReason"]
    assert guard.decide(_event(cmd), mode="off") is None


@pytest.mark.parametrize("cmd", ["sniffdog review fc_1 --reject --reason nope", "sniffdog fixes", "sniffdog fix fc_1"])
def test_rejecting_and_reading_fixes_pass(cmd):
    assert guard.classify(cmd) is None


@pytest.mark.parametrize("cmd", [
    "timeout 30 kubectl delete deploy api", "watch -n 5 kubectl scale deploy api --replicas=0",
    "xargs kubectl delete pod < pods.txt", "nice kubectl apply -f x.yaml",
    "echo $(kubectl delete deploy api)", "echo `helm upgrade web ./chart`", "diff <(kubectl delete pod x) /dev/null",
    "kubectl --v 6 delete pod x", "k delete ns prod", "timeout 5 sh -c 'kubectl rollout restart deploy/api'",
])
def test_wrapped_and_nested_cluster_changes_are_caught(cmd):
    assert guard.classify(cmd) is not None, cmd


@pytest.mark.parametrize("cmd", [
    "timeout 5 kubectl get pods", "watch kubectl get pods", "echo $(kubectl get pods -o name)", "k get pods",
    "kubectl --v 6 get pods", "xargs echo < names.txt", "watch date", "kubectl get pods -l app=delete",
    "timeout 30 kubectl apply -f x.yaml --dry-run=server",
])
def test_wrapped_and_nested_reads_still_pass(cmd):
    assert guard.classify(cmd) is None, cmd


@pytest.mark.parametrize("cmd", ["sniffdog referee status sub_1", "sniffdog referee scorecard", "sniffdog fixes"])
def test_reading_the_referee_passes(cmd):
    assert guard.classify(cmd) is None


def test_the_plugin_option_sets_the_mode(monkeypatch):
    monkeypatch.setenv("SNIFFDOG_GUARD", "ask")
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_GUARD", "block")
    assert guard.mode_from_env() == "block"
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_GUARD", "")
    assert guard.mode_from_env() == "ask"
