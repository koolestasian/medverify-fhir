"""The trusted gateway: the runner component between the agent and everything it acts on.

It serves the agent's EHR, Layer 1 and payer requests, records each one on the episode clock,
runs the Layer 1 check with the runner's own bindings, and writes the trusted handoff the
offline auditor reads. Standard library only, so it runs in a minimal image beside the daemon.
"""
