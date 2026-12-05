---
id: hl7-pas-2.2.1-diagnosis
title: PAS 2.2.1 diagnosis coding
source: hl7-davinci-pas-2.2.1
section: Claim.diagnosis
effective: 2026-01-01
---
Each Claim.diagnosis states its diagnosis as a CodeableConcept with at least one coding from ICD-10-CM, system http://hl7.org/fhir/sid/icd-10-cm. Every coding that claims ICD-10-CM, including the OID form, must name a valid code in the release in force. Dotted (M54.16) and undotted (M5416) spellings are both acceptable. A misplaced dot, lower case letters, a near spelling of the system URI or a category header that is not itself a billable code is invalid.
