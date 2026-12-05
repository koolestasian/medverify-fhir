---
id: medverify-check-v1
title: Layer 1 check request and response schema
source: medverify-layer1-api
section: Request; Response
effective: 2026-11-29
---
The Layer 1 verifier accepts POST /v1/check with api "medverify.check/v1", the runner's run and attempt identifiers, the attempt's episode time, the selected checks, the runner's bindings and a candidate holding one entry per selected domain. A request with an unknown field, a candidate entry that is not a domain, or a selected domain without an entry is refused. FHIR documents travel as JSON text. Numbers must be exactly representable in RFC 8785 JSON.

Every selected domain must evaluate at least one record. A selected domain with no entry or nothing to evaluate fails with domain_missing; a candidate that cannot be read fails with input_invalid. Neither is ever a pass. NCCI lines must match the runner's line digests in number, order and content, and must be dated within the configured quarter. The PAS request must match the runner's request digest.

The response's agent view holds the verdict and, depending on the configured diagnostic level, enumerated codes, a structural locator and a public clause identifier. It never contains required modifiers, deadlines, clinical values or suggested fixes.
