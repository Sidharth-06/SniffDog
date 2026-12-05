---
name: prove-fix
description: Use when you are about to fix a problem in a running Kubernetes workload (a crash loop, OOM kills, high error rate or latency, a bad image or env var, wrong resource limits). Sends the fix to the Sniffdog referee, which tests it on a copy of the workload against an unchanged copy before production, instead of changing the live cluster with kubectl or helm.
argument-hint: "[what's wrong, e.g. checkout is OOMKilled in shop]"
---

# Prove the fix before it ships

A fix that looks right can still do nothing, or make things worse. Sniffdog tests it on a copy of the
workload, next to an unchanged copy, and reports what it actually did. Both copies take live traffic. The
deployment itself changes only after a person approves a proven fix.

$ARGUMENTS

## 1. Find the cause (read-only)

Investigate with read-only commands: `kubectl get`, `describe`, `logs`, `top`, events, metrics. Do not
change anything yet. Name the deployment, its namespace, the container, and the one change you believe
fixes it.

## 2. Write the fix as a container change

Sniffdog tests changes to one deployment's containers:

- `image`: a new image, e.g. a rollback to the last good tag
- `env`: set variables, or `null` to unset one
- `resources`: `limits` and `requests` (memory, cpu)

If the fix is something else (a ConfigMap, a Service, a NetworkPolicy, scaling, a Helm values change that
isn't one of the above), say so: Sniffdog can't test it on a copy, so the person should decide how to
roll it out. Don't force a fix into the wrong shape.

## 3. Predict what it changes

Pick the one metric the fix should move, which way, and by at least how much. This is fixed at submission
and the verdict is judged against it, so be honest rather than generous:

| Problem | metric | direction |
|---|---|---|
| OOM kills, memory pressure | `memory_usage` or `restart_count` | `down` |
| crash loop | `restart_count` | `down` |
| 5xx errors | `error_rate` | `down` |
| slow requests | `p99_latency` | `down` |
| CPU throttling | `cpu_throttled_pct` | `down` |
| failing readiness | `readiness_failures` | `down` |

`memory_usage` is memory in use as a percentage of the limit, so it falls when the limit is raised;
`memory_working_set` is the raw amount, for fixes that should make the app itself use less.
`min_effect_pct` is the smallest effect you'd call a fix (15 is a sensible default).

## 4. Submit it

Call the `submit_fix` tool from the sniffdog MCP server:

```json
{
  "workload": {"namespace": "shop", "deployment": "checkout"},
  "change": [{"container": "app", "resources": {"limits": {"memory": "512Mi"}}}],
  "claim": {"metric": "memory_usage", "direction": "down", "min_effect_pct": 15},
  "incident": {"summary": "checkout OOMKilled 14 times in the last hour"}
}
```

If the result is `blocked`, read the reason to the person. It means Sniffdog can't test this fix safely
on a copy (for example, there is no metric data for the claim). Don't work around it by applying the
change directly.

## 5. Hand it to the person

Tell them, in this order:
1. What you found and the change you submitted, in one or two sentences.
2. The submission id, and the command to start the test: `sniffdog referee approve <id>`
   (it runs on a copy that takes live traffic; the deployment itself isn't changed).
   If Sniffdog says the workload can't be copied safely, pass that on as it is: don't work around it.

Never run `approve` or `promote` yourself. Those are the person's decisions, made at their own terminal:
the commands refuse to run from an agent's shell.

## 6. Report the verdict

When they say the test ran, call `get_verdict` with the id and quote its `sentence` first. Then the
effect and its 95% interval, and any guardrail it couldn't check.

- **proven**: the fix worked. Promoting it is the person's call: `sniffdog referee promote <id>`.
- **not proven**: the fix didn't move the metric enough. Go back to step 1; the cause may be elsewhere.
- **made things worse**: it was rolled back on the copy. Say so plainly.
- **couldn't tell**: not enough data. Say what's missing.

Don't say a fix worked until the verdict is proven.
