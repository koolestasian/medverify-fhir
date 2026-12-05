---
id: hl7-pas-2.2.1-subscriptions
title: PAS 2.2.1 subscriptions for pended authorizations
source: hl7-davinci-pas-2.2.1
section: Subscriptions; Notifications
effective: 2026-01-01
---
A provider that receives a pended response can subscribe to updates using the PAS subscription topic (http://hl7.org/fhir/us/davinci-pas/SubscriptionTopic/PASSubscriptionTopic) through the R4 topic-based subscription backport. The Subscription names the topic, a filter on the organization whose authorizations it follows, a rest-hook channel endpoint and a payload content level.

Each notification is a history Bundle whose first entry is the subscription status Parameters. A notification with full resources carries the updated response Bundle, which must itself validate as a PAS response.
