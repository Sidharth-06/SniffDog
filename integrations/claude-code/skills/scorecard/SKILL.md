---
name: scorecard
description: Show how each AI agent's fixes have done when Sniffdog tested them against an unchanged copy.
disable-model-invocation: true
---

Call the sniffdog `scorecard` tool and show the result as a table: agent, proven, not proven, made things
worse, score, and typical effect, sorted by score.

Under the table, one line: the score is a lower bound on how often that agent's fixes are proven, so it
rises with evidence and stays low for an agent with only a few lucky results.

If there are no rows yet, say that no fixes have been tested, and that `/sniffdog:prove-fix` sends one.
