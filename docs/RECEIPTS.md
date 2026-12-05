# Signed NCCI receipts

Create a `medverify_core::receipt::ReceiptIndexes` from the loaded PTP and MUE indexes and reuse it across claims. `Receipt::issue_ncci` takes that pair, the claim lines, and an Ed25519 signing key. It evaluates the lines and returns a receipt plus a fresh 32-byte secret nonce. Publish `Receipt::to_json()` and retain the nonce with the original input in the operator's protected records. `Receipt::check_ncci` opens the commitments locally using those lines, the nonce, and the same engine build and indexes.

Give recipients the public key through a trusted channel independent of the receipt. Store the raw 32-byte Ed25519 public key as 64 lowercase hexadecimal characters with an optional final newline. `SigningKey::verifying_key().to_bytes()` returns the raw key bytes.

```sh
medverify verify-receipt receipt.json --public-key public.key
```

The verifier checks the schema and signature offline. Success authenticates what the signer recorded. Opening the commitments and reproducing the evaluation requires the operator's private records.

## Version 1 format

The JSON envelope has a `payload` object and a `signature` string of 128 lowercase hexadecimal characters. The Ed25519 message is the ASCII string `MedVerify receipt signature v1`, one zero byte, and the UTF-8 [RFC 8785](https://www.rfc-editor.org/rfc/rfc8785) canonical form of the payload. The verifier rejects duplicate and unknown fields at both levels.

| Payload field | Value |
| --- | --- |
| `schema_version` | Integer `1` |
| `engine_version` | Cargo package version as three decimal components |
| `index_digest` | SHA-256 of the loaded PTP and MUE files in that order, including their headers |
| `policy_digest` | SHA-256 of the bundled Washington WISeR and PAS reviewer policy tables in that order |
| `input_commitment` | HMAC-SHA-256 of the private input |
| `verdict_commitment` | HMAC-SHA-256 of the private PTP and MUE findings |
| `finding_codes` | Unique allowlisted PTP outcomes and MUE scopes in schema order |

The four digests and commitments use 64 lowercase hexadecimal characters. The bundle hash starts with `MedVerify index bundle v1` or `MedVerify policy bundle v1`, followed by a zero byte. Each file is preceded by its byte length as an unsigned 64-bit big-endian integer. `ReceiptIndexes::new` hashes the original little-endian file bytes from the loaded snapshots once. The policy digest identifies the engine's bundled tables. Version 1 issuance covers NCCI evaluations.

For each commitment, the nonce is the HMAC key. The message starts with `MedVerify NCCI input v1` or `MedVerify NCCI verdict v1` and a zero byte. The rest is the engine's compact JSON serialization of the original ordered claim lines or the pair of PTP and MUE finding arrays. Both retain exact 64-bit integers. Claim IDs, dates, procedure codes, free text, raw findings and the nonce stay in the operator's private records.

## Version 2 evaluation receipts

`medverify-daemon` issues version 2 receipts for evaluation runs across all five domains. [Layer 1 verifier](LAYER1.md)

A version 2 receipt is a tagged COSE_Sign1 document ([RFC 9052](https://www.rfc-editor.org/rfc/rfc9052.html), CBOR tag 18) with the payload attached. The protected header holds exactly one entry, `alg` (label 1) with value `-19`, the Ed25519 identifier from [RFC 9864](https://www.rfc-editor.org/rfc/rfc9864/). The unprotected header is empty or holds only a `kid` byte string. The payload is the [RFC 8785](https://www.rfc-editor.org/rfc/rfc8785) canonical JSON of the receipt fields. The signature is Ed25519 over the COSE `Sig_structure` `["Signature1", protected, h'', payload]`.

The verifier rejects:

- the polymorphic EdDSA identifier `-8`, any other algorithm, extra protected labels and a missing `alg`
- `alg` in the unprotected header, and any label present in both headers
- non-minimal CBOR heads, indefinite lengths, trailing bytes and other tags
- a payload that is not the canonical JSON of a valid receipt, whose outcome and finding codes disagree, or that passes with a selected domain that evaluated nothing

It then checks the signature with `ed25519-dalek`'s `verify_strict` over the bytes as received. `medverify verify-receipt` accepts both versions: a file starting with the tag-18 byte is read as version 2, anything else as version 1.

| Payload field | Value |
| --- | --- |
| `schema_version` | Integer `2` |
| `engine_version`, `engine_build` | Package version, and the daemon's version, target, build profile and `src-sha256:` digest of its sources, policy tables, index pins and lockfile with line endings normalized |
| `index_digest` | SHA-256 of the loaded PTP, MUE and ICD-10-CM set files, each preceded by its length, after `MedVerify eval index bundle v2` and a zero byte |
| `policy_digest` | The same framing over the bundled WISeR, state reviewer and CMS service classification tables, after `MedVerify eval policy bundle v2` |
| `run`, `attempt` | The runner's opaque identifiers |
| `quarter` | The catalog quarter whose pinned indexes were loaded, such as `2026q4` |
| `checks` | The selected domains, sorted |
| `evaluated` | Records each selected domain evaluated, keyed by domain; a pass needs at least one in every domain |
| `diagnostic_level` | `L0` to `L3` |
| `outcome` | `pass` with no finding codes, `fail` with at least one, or `error` |
| `finding_codes` | Unique diagnostic codes, sorted |
| `input_commitment` | HMAC-SHA-256 under the receipt's nonce of `MedVerify eval input v2`, a zero byte, and the request body exactly as received |
| `verdict_commitment` | The same with `MedVerify eval verdict v2` and the RFC 8785 form of the full violation list; a value with a number RFC 8785 cannot carry exactly is refused |
| `issued_at`, `elapsed_us` | Issue time on the runner's episode clock in Unix seconds (the request's `episode_at`; the daemon never reads its host clock for it) and evaluation time in microseconds, each at most 2^53 - 1 |

The daemon publishes each receipt with its opening as one audit directory, `<receipt_sha256>/receipt.cose` and `<receipt_sha256>/opening.json`. [Trusted storage](LAYER1.md#trusted-storage)
