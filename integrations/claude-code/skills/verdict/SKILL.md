---
name: verdict
description: Show the Sniffdog verdict for a submitted fix. Use when the person asks whether a fix worked, or gives a Sniffdog submission id.
argument-hint: "<submission id>"
---

Call the sniffdog `get_verdict` tool with the submission id `$ARGUMENTS`. If no id was given, ask for it;
the person can find recent ones with `sniffdog fixes`.

Lead with the verdict's `sentence`, word for word. Then, if they are present:
- the measured effect and its 95% interval (`effect_pct`, `ci_pct`)
- guardrails that couldn't be checked (`guardrails.unchecked`), as a caution
- the next step: approve the test (`sniffdog referee approve <id>`) if it is waiting, or promote
  (`sniffdog referee promote <id>`) if it is proven. Both are for the person to run.

Don't add your own judgement of whether the fix worked; the verdict is the measurement.
