"""How Sniffdog learns from its own incidents.

Every investigation is kept as a replayable case (cases.py). When one goes wrong (a person rejected the change,
a canary refuted the fix, the person corrected the answer, the agent repeated itself or gave no answer), a
background run (learn.py) replays it offline (replay.py) and runs one step of the Harness² method on it: an
improver proposes how the agent should work and what it should know, each proposal is rolled out on the same
case, and a composition is built from the behavioural contrasts, without the improver ever seeing a score. The
result is checked against the current harness on the case and on cases that went fine, and adopted only if the
case gets better and nothing gets worse or less safe. Adopted lessons (harness.py) are added to the agent's
instructions on every call, shown in the brief, the timeline and the home screen, and can be undone.

The method modules (context, ledger, library, prompts, recursion, runmark, schedule, selection,
spec, tree, proposer) come from Harness², Google LLC, Apache-2.0 (LICENSE.harness2); see THIRD_PARTY_NOTICES.
"""
