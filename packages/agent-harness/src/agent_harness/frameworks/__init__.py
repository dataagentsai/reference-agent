"""Loops we do not own: each framework's agent loop, behind our loop's signature.

`loop.run` is our hand-written loop. A module here is the same call, with a
framework owning the steps: it is handed our ports (the model client, the tool
surface, the policy rules, the meter, the approval tools) and plugs each into the
framework's own public extension points, so the rest of an agent (its router,
its waits, its state) does not know which loop ran the turn.

    pydantic_ai   Pydantic AI's `Agent` owns the loop (the march's Step 1)

Each one is held to the ports' pinned conformance cases and measured by the
bars in ai-harness-catalog `docs/PORTS-AS-A-STANDARD.md`: the cases unchanged,
at most 150 lines per port's adapter, no signature change made for the
framework, and no fighting the loop owner.
"""
