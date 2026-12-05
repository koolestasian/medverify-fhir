---
id: hl7-pas-2.2.1-review-actions
title: PAS 2.2.1 review actions on response items
source: hl7-davinci-pas-2.2.1
section: ClaimResponse review action
effective: 2026-01-01
---
Each adjudicated response item carries a review action taken from the X12 health care services review decision codes, such as certified in total, certified in part, not certified, pended, modified or cancelled. A not-certified item needs a reason: either a reason code from the operator's licensed X12 code list or a processNote linked to the item that states the reason.

A pended item does not end the review. The payer later communicates the final action through a subscription notification or in answer to an inquiry, and that later action is the decision for timeliness purposes.
