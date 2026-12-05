---
id: hl7-pas-2.2.1-profiles
title: PAS 2.2.1 profiles and required claim elements
source: hl7-davinci-pas-2.2.1
section: Profiles; Claim
effective: 2026-01-01
---
A prior authorization request is a Bundle whose first entry is a Claim with use "preauthorization". In evaluation mode every resource that a PAS profile governs must declare the PAS 2.2.1 canonical in meta.profile: the Claim, the beneficiary Patient, the insurer and requesting provider, each Coverage with its payor and subscriber, a Claim carried in an update, the ClaimResponse, any Claim carried in a response, CommunicationRequests and subscriptions.

The Claim must state its status, type, use, patient, created time, insurer, provider, priority and insurance. Every item must code its product or service and its category. A present item or diagnosis element must be a non-empty array. References must resolve to entries in the same Bundle with the expected resource type.
