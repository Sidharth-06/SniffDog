"""One way into the cluster, and plain words when it is closed.

Everything that talks to Kubernetes takes its client from here: the current kubeconfig context
(or ``SNIFFDOG_KUBE_CONTEXT``), and the pod's own service account when Sniffdog runs inside a
cluster. Calls never retry and always time out, so an unreachable cluster costs seconds.

``cluster_status`` answers the first question of any session, "am I connected, and to what?", and
``explain`` turns the client's exceptions into one sentence about what is wrong and one about what
to do, because "ConfigException: Invalid kube-config file" helps nobody at 3am.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass


def _kubeconfig() -> str | None:
    """$KUBECONFIG as it is now (the client library only reads it once, when imported)."""
    return os.getenv("KUBECONFIG") or None


@dataclass(frozen=True)
class ClusterStatus:
    ok: bool
    context: str = ""
    server: str = ""
    version: str = ""
    problem: str = ""  # what is wrong, in one sentence
    fix: str = ""  # what to do about it, in one sentence


def current_context(context: str | None = None) -> str:
    """The name of the kubeconfig context in use; empty when there is no kubeconfig."""
    wanted = context or os.getenv("SNIFFDOG_KUBE_CONTEXT") or ""
    if wanted:
        return wanted
    try:
        from kubernetes import config

        _, active = config.list_kube_config_contexts(config_file=_kubeconfig())
        return (active or {}).get("name", "")
    except Exception:  # noqa: BLE001 - a missing or broken kubeconfig is reported by whoever connects
        return ""


def seconds(timeout):
    """A timeout in the form the client honours: it silently ignores a float, but not a (connect, read) pair."""
    return (timeout, timeout) if isinstance(timeout, float) else timeout


def api_client(context: str | None = None, timeout: float | None = None, config_file: str | None = None):
    """A Kubernetes ``ApiClient``: the kubeconfig context, or the service account inside a cluster.
    ``config_file`` reads another kubeconfig (`sniffdog connect` checks every one on the machine)."""
    from kubernetes import client, config

    cfg = client.Configuration()
    try:
        config.load_kube_config(config_file=config_file or _kubeconfig(),
                                context=context or os.getenv("SNIFFDOG_KUBE_CONTEXT") or None,
                                client_configuration=cfg)
    except config.ConfigException:
        if not os.getenv("KUBERNETES_SERVICE_HOST"):
            raise
        config.load_incluster_config(client_configuration=cfg)
    cfg.retries = 0  # an unreachable cluster should fail in seconds, not minutes of retries
    api = client.ApiClient(cfg)
    limit = timeout if timeout is not None else float(os.getenv("SNIFFDOG_KUBE_TIMEOUT", "10"))
    call = api.call_api

    def call_with_timeout(*args, **kw):
        # the generated methods always pass _request_timeout (None when the caller gave none)
        kw["_request_timeout"] = seconds(kw.get("_request_timeout") or limit)
        return call(*args, **kw)

    api.call_api = call_with_timeout
    api.sniffdog_timeout = limit  # plain requests (below) use the same limit
    return api


class ApiError(Exception):
    """The API server answered, with an error status."""

    def __init__(self, status: int, reason: str = "", body: bytes = b"") -> None:
        super().__init__(f"({status}) {reason}".strip())
        self.status, self.reason, self.body = status, reason, body


def request(api, method: str, path: str, *, params: list | None = None, body: dict | None = None,
            timeout: float | None = None) -> tuple[int, bytes]:
    """One plain HTTP call to the API server: (status, body). Network failures raise as they are.

    It uses the client's own connection pool (certificates, proxy) and its own credentials, but not its
    ``call_api``, whose signature differs between releases of the client library."""
    from urllib.parse import urlencode

    import urllib3

    cfg = api.configuration
    headers = {"Accept": "application/json"}
    for setting in (cfg.auth_settings() or {}).values():  # the bearer token, refreshed by the client when it expires
        if setting.get("in") == "header" and setting.get("value"):
            headers[setting["key"]] = setting["value"]
    url = cfg.host.rstrip("/") + path + (("?" + urlencode(params)) if params else "")
    extra = {}
    if body is not None:
        headers["Content-Type"] = "application/json"
        extra["body"] = json.dumps(body)
    limit = float(timeout if timeout is not None else
                  getattr(api, "sniffdog_timeout", None) or os.getenv("SNIFFDOG_KUBE_TIMEOUT", "10"))
    response = api.rest_client.pool_manager.request(
        method, url, headers=headers, retries=False, timeout=urllib3.Timeout(connect=limit, read=limit), **extra)
    return response.status, response.data


def get_json(api, path: str, timeout: float | None = None, params: list | None = None) -> dict:
    """GET a path on the API server and return its JSON; an error status raises ``ApiError``."""
    status, data = request(api, "GET", path, params=params, timeout=timeout)
    if not 200 <= status <= 299:
        raise ApiError(status, _reason(data), data)
    return json.loads(data)


def _reason(data: bytes) -> str:
    try:
        return str(json.loads(data).get("message") or "")[:200]
    except (ValueError, AttributeError):
        return ""


def api_error(status: int, reason: str = "") -> ApiError:
    """An API error as ``get_json`` raises it (for tests and callers that need to build one)."""
    return ApiError(status, reason)


def explain(exc: BaseException, context: str = "", server: str = "") -> tuple[str, str]:
    """(what is wrong, what to do) for a failure talking to the cluster."""
    where = f" (context {context})" if context else ""
    name, text = type(exc).__name__, str(exc)
    status = getattr(exc, "status", None)
    if name == "ConfigException":
        if "current-context" not in text and any(m in text for m in (
                "No configuration found", "does not exist", "Invalid kube-config file")):
            return ("No kubeconfig found, so no cluster is connected.",
                    "Run `sniffdog connect` to find the clusters this machine can reach (kubeconfigs, k3s, EKS, GKE, "
                    "AKS), or connect kubectl yourself (`kubectl get nodes` should then list its nodes).")
        if "current-context" in text or "context" in text.lower():
            return ("The kubeconfig has no usable current context.",
                    "Run `sniffdog connect` to pick one (it checks which clusters answer), or "
                    "`kubectl config use-context <name>`.")
        return (f"The kubeconfig could not be read: {text.splitlines()[0][:160]}",
                "Check that `kubectl get nodes` works in this shell.")
    if status == 401:
        return (f"The cluster rejected your credentials{where}.",
                "Log in again (for example `aws sso login`, `gcloud auth login` or `az login`), then check "
                "with `kubectl get nodes`.")
    if status == 403:
        return (f"Your account doesn't have permission for that{where}.",
                "Ask for read access to pods, deployments and events in the namespaces you work in "
                "(`kubectl auth can-i list pods`).")
    if status == 404:
        return ("The cluster has nothing by that name.", "Check the name and the namespace.")
    if status:
        return (f"The cluster answered with an error{where}: {status} {getattr(exc, 'reason', '') or ''}".rstrip() + ".",
                "Check with `kubectl get nodes`; if that works, try again.")
    target = f" at {server}" if server else ""
    if "certificate" in text.lower() or "ssl" in name.lower():
        return (f"The cluster's certificate could not be verified{where}.",
                "Refresh the kubeconfig for this cluster, then check with `kubectl get nodes`.")
    if name in ("FileNotFoundError", "ExecProviderError") or "executable" in text:
        return (f"The kubeconfig's login helper could not run{where}: {text.splitlines()[0][:160]}",
                "Install the cloud CLI this kubeconfig uses, or log in again, then check with `kubectl get nodes`.")
    if name in _NETWORK or isinstance(exc, OSError):
        return (f"Can't reach the cluster{target}{where}.",
                "Check your VPN and that the cluster is running: `kubectl get nodes` should answer.")
    first = text.splitlines()[0][:160] if text else name
    return (f"Talking to the cluster failed{where}: {first}", "Check with `kubectl get nodes`; if that works, try again.")


_NETWORK = ("MaxRetryError", "NewConnectionError", "ConnectTimeoutError", "ReadTimeoutError", "ProtocolError",
            "TimeoutError", "ConnectionError", "ConnectionRefusedError", "gaierror", "ConnectError", "SSLError",
            "NameResolutionError", "ProxyError", "HTTPError")


def is_connection_problem(exc: BaseException) -> bool:
    """True when retrying a different call would fail the same way: no kubeconfig, unreachable, not logged in."""
    name = type(exc).__name__
    return (name in ("ConfigException", "ExecProviderError", *_NETWORK) or getattr(exc, "status", None) == 401
            or (isinstance(exc, OSError) and getattr(exc, "status", None) is None))


_RECENT: dict[tuple, tuple[float, ClusterStatus]] = {}
REMEMBER_DOWN_SECONDS = 15.0


def cluster_status(context: str | None = None, timeout: float = 4.0, fresh: bool = True) -> ClusterStatus:
    """Is a cluster connected? One quick call; never raises.

    ``fresh=False`` reuses a failure seen in the last few seconds, so a session with no cluster does not wait
    for the same timeout before every command. A working cluster is always asked again."""
    import time

    name, server = current_context(context), ""
    key = (_kubeconfig() or "", name)
    hit = _RECENT.get(key)
    if not fresh and hit and hit[0] > time.monotonic():
        return hit[1]
    try:
        api = api_client(context, timeout=timeout)
        server = api.configuration.host
        version = str(get_json(api, "/version").get("gitVersion") or "")
        _RECENT.pop(key, None)
        return ClusterStatus(True, context=name or "in-cluster", server=server, version=version)
    except Exception as exc:  # noqa: BLE001 - every failure becomes a sentence
        problem, fix = explain(exc, context=name, server=server)
        status = ClusterStatus(False, context=name, server=server, problem=problem, fix=fix)
        _RECENT[key] = (time.monotonic() + REMEMBER_DOWN_SECONDS, status)
        return status


def can_i(api, verb: str, resource: str, group: str = "", namespace: str = "") -> bool | None:
    """Whether this identity may do something; ``None`` when the cluster would not say."""
    attributes = {"verb": verb, "resource": resource, "group": group, **({"namespace": namespace} if namespace else {})}
    try:
        status, data = request(api, "POST", "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews", timeout=6, body={
            "apiVersion": "authorization.k8s.io/v1", "kind": "SelfSubjectAccessReview",
            "spec": {"resourceAttributes": attributes}})
        if not 200 <= status <= 299:
            return None
        return bool((json.loads(data).get("status") or {}).get("allowed"))
    except Exception:  # noqa: BLE001
        return None


# ── which cluster this is, for team records ──────────────────────────────────

_CLUSTER_IDS: dict[str, str] = {}


def cluster_id(context: str | None = None, timeout: float = 4.0) -> str:
    """A stable id for the cluster a context points at, the same for everyone who uses that cluster: the first 16
    hex characters of the SHA-256 of the cluster's CA certificate, which every kubeconfig for the cluster carries
    (whatever the user may read, and whichever address reaches it). Without a CA (an insecure kubeconfig), the
    ``kube-system`` namespace's uid; failing that, the API server's address. A rebuilt cluster gets a new id.
    Empty when there is no cluster at all."""
    import hashlib

    key = f"{_kubeconfig() or ''}|{current_context(context)}"
    if key in _CLUSTER_IDS:
        return _CLUSTER_IDS[key]
    try:
        api = api_client(context, timeout=timeout)
    except Exception:  # noqa: BLE001 - no kubeconfig: no cluster to name
        return ""
    basis = ""
    ca = getattr(api.configuration, "ssl_ca_cert", None)
    if ca:
        try:
            with open(ca, "rb") as fh:
                basis = "ca:" + hashlib.sha256(fh.read().strip()).hexdigest()
        except OSError:
            basis = ""
    if not basis:
        try:
            uid = str((get_json(api, "/api/v1/namespaces/kube-system", timeout=timeout).get("metadata") or {})
                      .get("uid") or "")
        except Exception:  # noqa: BLE001 - no permission or no answer: fall back to the address
            uid = ""
        basis = uid or f"server:{api.configuration.host}"
    _CLUSTER_IDS[key] = hashlib.sha256(basis.encode()).hexdigest()[:16]
    return _CLUSTER_IDS[key]


def cluster_label(context: str | None = None) -> str:
    """How a person names the cluster: the kubeconfig context, or ``in-cluster``."""
    return current_context(context) or "in-cluster"
