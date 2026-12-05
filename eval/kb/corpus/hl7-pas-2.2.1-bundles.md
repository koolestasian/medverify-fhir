---
id: hl7-pas-2.2.1-bundles
title: PAS 2.2.1 request and response bundles
source: hl7-davinci-pas-2.2.1
section: Bundles; Claim updates; Responses
effective: 2026-01-01
---
A request Bundle carries the submitted Claim in its first entry and the resources it references. An update replaces an earlier Claim, which travels beside it in the same Bundle; an update of an update is not accepted because its predecessor would lie outside the Bundle. Only top-level entries are read: a Claim nested in contained resources or another Bundle is refused.

A response Bundle carries the ClaimResponse and may carry the Claim it answers. A carried Claim must be an exact copy of the request Claim at the same full URL, or of the Claim an update replaces, and every resource it references must be the request's resource with identical content. The response must correlate with the request it answers through the request's identifiers.
