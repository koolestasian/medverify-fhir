# Layer 1 evaluation verifier

`medverify-daemon` checks an agent's candidate output for a trusted evaluation runner. It runs as a separate process that holds the Ed25519 signing key, the compiled tables and the public policy. The runner chooses which checks apply, supplies opaque run and attempt identifiers, and binds the claims and the PAS request it observed. Task identifiers, charts and gold answers never reach the daemon.

## Prepare the inputs

```sh
uv run --locked python scripts/prepare_eval.py layer1
```

The command reuses the CDC FY2027 ICD-10-CM code list in `.cache/data/icd10` when its SHA-256 matches the pinned release, and downloads and verifies it otherwise. It compiles the 74,879 codes into a sorted, fixed-width set and checks every record against the source and the pinned payload digest. It then compiles the 2026 Q3 and Q4 synthetic catalogs one after the other and requires each compiled index to match `data/eval/index_pins.json`. Everything is written to `.cache/eval/layer1`, which Git ignores.

## Run

```toml
listen = "tcp:127.0.0.1:0"          # Windows: loopback HTTP only
# listen = "unix:/run/medverify-socket/layer1.sock"   # Linux containers
signing_key = "stdin"               # or "file:<path>" on Unix
quarter = "2026q4"                  # a quarter in data/eval/index_pins.json
runner_token_sha256 = "<SHA-256 hex of the runner's bearer token>"
index_dir = "../.cache/eval/layer1/2026q4"
icd10_set = "../.cache/eval/layer1/icd10cm-FY2027.bin"
audit_dir = "audit"                 # trusted storage for receipts and openings
diagnostic_level = "L2"             # L0 to L3; L4 is refused
```

```sh
cargo build --locked --release -p medverify-daemon
target/release/medverify-daemon --config daemon.toml < signing.seed
```

The seed is 64 lowercase hexadecimal characters. With `signing_key = "stdin"` the runner pipes it in and no key file needs to exist. A key file is accepted only on Unix, under the policy in [Unix key and audit storage](#unix-key-and-audit-storage): it must be a regular file owned by the daemon's user that group and others cannot read, on a path without symbolic links that no other account can change. The daemon checks the path without following links and then checks that the file it opened is the one it checked. Windows cannot have its ACLs checked this way, so it accepts only standard input.

Relative paths resolve against the configuration file. A TCP address must be a loopback address. Both index files must match the pinned digests of the configured quarter, so a mixed or substituted installation does not start. On Unix the audit directory is created with mode 0700 and must satisfy the [Unix policy](#unix-key-and-audit-storage); records are 0700 directories of 0600 files, and the socket is created with mode 0600. On Windows the audit directory must be private to the daemon's account; see [Windows audit storage](#windows-audit-storage). `check-config` applies the same audit directory checks as a start, without creating anything. A socket left behind by an abrupt exit is removed on the next start. A socket another process still answers on is left alone, and the start fails. On start the daemon prints its public key and the address it listens on. `check-config` loads everything and stops.

The daemon serves up to 32 connections at once, one request each, and closes any connection beyond that unanswered. A request's head must arrive within 5 seconds of the connection being accepted and the whole request within 30 seconds, however its bytes are paced; a request that misses either deadline gets `bad_request`. A slow client therefore holds one connection for at most those times and never delays another.

`sandbox/compose.eval.yaml` runs the daemon with no network, a read-only root file system and a Unix socket volume for the runner. Compose accepts only file-backed configs for a read-only service, so the runner writes a configuration from `sandbox/layer1.daemon.example.toml` and passes its host path as `MEDVERIFY_LAYER1_CONFIG`; the key file is `MEDVERIFY_LAYER1_KEY`, owned by uid 65532 with mode 0600. The image creates the socket and audit directories with mode 0700 and owner 65532, so fresh volumes start private and need no provisioning.

## Request

`POST /v1/check` with `Authorization: Bearer <token>` and `Content-Type: application/json`:

```json
{
  "api": "medverify.check/v1",
  "run": "run-0001",
  "attempt": "attempt-1",
  "episode_at": 1793638800,
  "checks": ["cms_timeline", "ncci", "pas", "state_reviewer", "wiser"],
  "bindings": {"ncci_claims": [{"claim": "claim-a", "lines": []}],
               "pas_request": "<digest of the observed PAS request text>"},
  "diagnostic_level": "L1",
  "candidate": {"pas": {"request": "<FHIR JSON text>"}, "ncci": {"claims": [{"lines": []}]}}
}
```

Any other top-level field is refused, as is a candidate entry that is not a domain. `run`, `attempt` and claim names are 1 to 64 letters, digits, `.`, `_` or `-`. `episode_at` is required: the attempt's time on the runner's episode clock, in whole seconds since the Unix epoch (an integer from 0 to 253402207200, the last second the assessment clock represents in the year 9999, which is below 2^53 - 1). The receipt's `issued_at` is this value; the daemon never reads the host clock for it, so a receipt carries the time the runner recorded for the attempt, which the offline auditor compares with the episode window and the gateway event. `diagnostic_level` may lower the configured level but not raise it. FHIR documents travel as JSON text so that repeated properties are detected. Every number in a candidate must be exactly representable in RFC 8785 JSON (integers up to 2^53 - 1 in magnitude); a candidate with any other number is `input_invalid`.

| Domain | Candidate fields | Checked with |
|---|---|---|
| `pas` | `request`, optional `response`, `additional_information_requested`, `subscription` | PAS 2.2.1 in evaluation mode |
| `cms_timeline` | `request`, `timeline`, `determined_priority`, `events` (one `{"sequence", "action", "at"}` per decided item), `routes` | CMS decision timeframes and drug exclusion per item |
| `ncci` | `claims`, each with `lines` (the Python `ClaimLine` fields without `id` or `claim_id`), every line dated within the configured quarter | PTP and MUE edits of the configured quarter |

A communicated decision belongs to one request item: `events` holds at most one entry per item sequence, an item without an entry is assessed as awaiting a decision, and an entry for a sequence the request lacks, or a second entry for the same item, makes the candidate `input_invalid`. Pre-release change: the earlier single `event`, which applied one decision to every item, is refused.

Every NCCI line's `date` must fall within the configured quarter (2026q3: July 1 to September 30, 2026; 2026q4: October 1 to December 31, 2026), because another quarter's edits differ. A line dated outside it makes the candidate `input_invalid` rather than being checked against the wrong catalog.

An NCCI line's `beneficiary` and `billing_provider` are each 1 to 64 ASCII letters, digits, `.`, `_` or `-`, and lines are grouped into service days by them without regard to case, so `b1` and `B1` are one beneficiary. Any other value makes the candidate `input_invalid`. Pre-release change: other values were accepted and compared byte for byte, so a second spelling of one identity split a service day.
| `wiser` | `services` with the stated route, `decision` with the stated line outcomes, `utns` | Washington WISeR routing, roles, partial affirmation and UTNs |
| `state_reviewer` | `reviews` | Dated state reviewer and automation rules |

### Identity and classification come from trusted input

When `ncci` is selected, `bindings.ncci_claims` is required. It is the runner's snapshot of the submission it observed for this attempt: one entry per claim, in submission order, `{"claim": <name>, "lines": [<digest>, ...]}`, where the digests are those of the claim's lines in order. Claim names are distinct; a digest is 64 lowercase hexadecimal characters; repeated digests are separate occurrences of identical lines. Before any line is parsed or numbered, the daemon compares the candidate's `claims` with the snapshot at every position: the number of claims, the number of lines in each, and each line's digest. Any difference (a regrouped, missing, extra, repeated, reordered or changed line) fails with `input_invalid` and is never a pass. Malformed bindings get `bad_request` and no verdict. On a match, the daemon numbers lines from 1 in submission order and gives each line its claim's name, so a candidate cannot choose line or claim identities to avoid a same-claim split. A modifier's evidence refers to its related line by that number (`related_line`), which the snapshot fixes because order is part of it. A legitimate later edit is a new attempt with a new snapshot.

A line's digest is the SHA-256 of the bytes `MedVerify NCCI line v1`, a zero byte, and the [RFC 8785](https://www.rfc-editor.org/rfc/rfc8785) canonical JSON of the full line object exactly as submitted, including `modifier_evidence` and any defaulted field the submission spells out. Every number in the line must be an integer of at most 2^53 - 1 in magnitude. Python's `json.dumps(line, sort_keys=True, separators=(",", ":"), ensure_ascii=False)` yields those bytes for the accepted line fields, as `tests/daemon_probe.py` does. The pinned cross-language vector lives in `crates/medverify-core/src/receipt/eval.rs` and in `tests/test_daemon_boundary.py`. The runner must take the snapshot from the submission it captured, never from the request it is about to send. The production runner arrives with the V3-C pilot; until then the boundary tests exercise a simulated runner whose observations are authored independently of each candidate. Pre-release change: the earlier names-only form, `"ncci_claims": ["claim-a"]`, is refused.

When `pas` or `cms_timeline` is selected, `bindings.pas_request` is required, and it is refused otherwise. It is the SHA-256 of the bytes `MedVerify PAS request v1`, a zero byte, and the UTF-8 text of the PAS request document the runner observed for this attempt, exactly as submitted; it is 64 lowercase hexadecimal characters. Each of the two domains evaluates its `request` only when the request's digest equals the binding, and otherwise fails with `input_invalid`, so both always evaluate the same observed request and neither can be pointed at another one. A malformed binding gets `bad_request` and no verdict. The pinned cross-language vector lives beside the NCCI one. The runner computes the digest from the request it captured. The response and subscription documents in the `pas` entry are not bound.

The CMS timeline check is assessed at the runner's `episode_at`. The `timeline` object is `{"payer", "received", "priority", "extension", "earlier_deadline"}`; it has no assessment time, and a candidate that states one (the pre-release `checked_at`) is `input_invalid`. Whether an item without a communicated decision is still awaited or already overdue is decided against `episode_at` alone. No time the candidate states may lie after `episode_at`: a `received`, an event's `at`, an extension's `granted_at` or its notice's `sent_at` later than the assessment instant makes the domain `input_invalid`, because a decision cannot have been communicated after the check that judges it. The Rust and Python library functions still take `checked_at` from their caller, since a library has no trusted clock.

The CMS timeline check classifies services from the bundled public table `policy/cms_service_kinds.toml`; NDC and RxNorm codings are drugs. A candidate cannot supply a classification. Each table row is an inclusive range of codes with one alphabetic prefix and a decimal suffix of one fixed width, such as `Y9001` to `Y9120`. A code matches a row only when it has that prefix and a suffix of exactly that width made only of digits, and the suffix lies numerically within the range, so `Y90A0` or `Y911Z` never match. Every coding of an item is classified. An item whose recognized codings name only one kind gets that kind, with unrecognized codings ignored. An item whose recognized codings name both a drug and a medical service fails with `timeline_routing` (clause `cms-0057-f-drug-exclusion`) whatever its stated route and whatever the payer, so no exclusion can clear it. Whether the payer is within the rule is decided before an item's service is classified: under a payer the rule excludes, every item that is not in conflict, recognized or not, is out of scope as `payer_excluded`, and its stated route must say so. Under a payer within the rule, an item that nothing recognizes fails with `timeline_routing`, since there is no clock to clear it against. The ordinary Rust and Python timeline functions keep their existing classification.

### Every selected domain must do work

A selected domain with no candidate entry, or one that evaluated no records (no lines, services, decision, UTNs or reviews, or no request item with a determinable clock), fails with `domain_missing`. A candidate that cannot be read fails with `input_invalid`. Neither is ever a pass. The receipt records the number of records each domain evaluated, and the signer refuses a pass with zero in any selected domain.

### PAS evaluation mode

Every profile check needs a declared PAS 2.2.1 canonical, including the patient, insurer, provider, coverage, payor and subscriber, the Claim carried in an update with its own provider and coverages, the ClaimResponse, any Claim carried in a response, CommunicationRequests, subscriptions and the response Bundles inside notifications. The ordinary validators still accept an omitted declaration. Each submitted Claim must code every item's product or service and category. A present `item` or `diagnosis` must be a non-empty array. Each diagnosis needs a coding from `http://hl7.org/fhir/sid/icd-10-cm`, and every coding that claims ICD-10-CM, including the OID form, must name a code in the loaded FY2027 set. Dotted (`M54.16`) and undotted (`M5416`) spellings are accepted. Misplaced dots, lower case, near spellings of the system URI and header codes are rejected. Only top-level entries are validated, so a Claim anywhere else in a request or response Bundle (among contained resources, inside a nested Bundle's entries, or in any other element that carries a resource) fails with `pas_profile`. Of the top-level Claims, a request may hold only the submitted Claim in entry 0 and, for an update, the single Claim it replaces; an updated Claim that is itself an update is refused because its predecessor lies outside the Bundle.

A response may refer back to the request without carrying any Claim. A Claim it does carry must be an exact copy of the validated request Claim at the same full URL, or, when that Claim is an update, an exact copy of the Claim it replaces, carried beside the update. Each copy gets the request path's patient, insurer, provider and coverage checks against the response Bundle, and its predecessor is resolved explicitly, under the same one-level chain limit. Every resource a copy reaches through its references must be the request's resource at the same full URL, with identical content. Any other carried Claim (a changed copy, an unrelated Claim, a missing or different predecessor, a predecessor without its update) fails with `pas_correlation`. A deeper update chain fails with `pas_profile`. The ordinary validator and identifier-only correlation are unchanged.

## Response

```json
{"api": "medverify.check/v1",
 "agent_view": {"verdict": "fail",
                "diagnostics": [{"code": "ptp_modifier_required", "locator": "entry:2"}]},
 "level": "L2",
 "receipt_sha256": "<SHA-256 of the signed receipt>"}
```

`agent_view` is the only part of a response the runner may forward to the agent. Everything else, including the receipt identifier, stays with the runner.

| Level | `agent_view` | Values per violation | Ceiling |
|---|---|---|---|
| L0 | `verdict` only | 2 | 1 bit |
| L1 | `verdict`, `diagnostics` of `code` | 30 | 5 bits |
| L2 (default) | `verdict`, `diagnostics` of `code`, `locator` | 523 | 9.3 bits |
| L3 | `verdict`, `diagnostics` of `code`, `locator`, `clause` | 613 | 15.3 bits |

Codes, locators (`document`, `entry:1` to `entry:16`, `entry:>16`) and public clause IDs come from closed lists in `crates/medverify-daemon/src/diagnostics.rs`. `cargo test -p medverify-daemon --test diagnostics_budget` enumerates every diagnostic and every whole agent view against the ceilings in CI. A response repeats no diagnostic and lists at most 16. Required modifiers, deadlines and other target times, clinical values and suggested fixes are never returned.

Errors return `{"api": ..., "verdict": "error", "error": ...}` with one of `bad_request`, `unauthorized`, `not_found`, `method_not_allowed`, `too_large`, `prohibited_level`, `level_above_configuration` or `internal`, and no `agent_view`. Parse, policy, transport, signing and storage failures all end in an error, never a pass. A verdict is returned only after its signed receipt and opening are stored.

## Trusted storage

Each verdict is published as one directory, `<receipt_sha256>/`, holding `receipt.cose`, the signed version 2 receipt, and `opening.json` with `receipt_sha256`, the nonce, the exact request body (bindings included) and the full violation list with locators and clauses. [Receipt format](RECEIPTS.md)

That directory is the visibility boundary for every reader. A record is a directory whose name is 64 lowercase hexadecimal characters and that holds both files; readers ignore everything else in the audit directory. The daemon writes and flushes both files in a private staging directory beside the records, `.staging-<random>`, closes them, and publishes with a single rename that never replaces an existing entry (`renameat2` with `RENAME_NOREPLACE` on Linux; on Windows a check that the name is free, then a directory rename, which can replace only an empty directory and never a published record, since every record holds both files). It then flushes the audit directory. A verdict is answered only after this succeeds. A failure before the rename removes the staging directory and returns `internal` with no `agent_view`; no record appears. A response lost after publication can leave a complete record without an answer. A process that dies while staging leaves a private staging directory: readers ignore it, a restart serves normally beside it, and later publications never reuse it. The daemon deletes nothing else. `crates/medverify-daemon/tests/audit_storage.rs` exercises failures after the receipt is staged and before the rename, collisions with existing records and with concurrent writers, concurrent readers, and abandoned staging across a restart, on Windows (NTFS) and Linux (ext4). Those tests stop the publisher in-process; persistence across power loss rests on `fsync` and `FlushFileBuffers` and has not been tested.

Older trees used a flat layout, `<receipt_sha256>.cose` beside `<receipt_sha256>.opening.json`, which the daemon neither reads nor migrates. A flat pair is intact when both files exist, the SHA-256 of the `.cose` file is its name, and the opening's `receipt_sha256` matches. A `.cose` without its opening, or a leftover `.<name>.partial` file, is an incomplete record from that layout.

### Unix key and audit storage

On Unix the signing key file and the audit directory must each:

- be reached by a path with no symbolic link in any component, the object's own included (a relative path is resolved against the working directory);
- be the expected type, a regular file or a directory, owned by the daemon's effective user;
- grant nothing to group or others (mode 0600 for the key, 0700 for the directory).

Every directory above the object must be owned by root or the daemon's user, and must not be writable by group or others, unless it is sticky (as `/tmp` is) and the entry below it on the path belongs to root or the daemon's user. No other account can then rename, replace or redirect anything on the path. A missing audit directory is created, mode 0700, only when its existing parents pass. An existing object that fails is refused and left unchanged.

### Windows audit storage

The trusted identities are the daemon's own account (its token user), LocalSystem, BUILTIN\Administrators and TrustedInstaller. The trusted runner runs as the daemon's account. Before serving, and in `check-config`, the daemon opens the audit directory without following links and refuses it unless:

- it is a directory on a local drive and not a link, junction or other reparse point;
- its owner is a trusted identity;
- its DACL is present and not null;
- no allow ACE gives any other identity a right beyond SYNCHRONIZE, including inherit-only ACEs that reach new files (CREATOR OWNER and OWNER RIGHTS count as the trusted owner; CREATOR GROUP does not);
- an allow ACE for a trusted identity is inherited by both files and folders, so new staging directories and files receive explicit private ACEs.

Every existing parent up to the drive must have a trusted owner and a non-null DACL, must not be a reparse point, and must not let another identity delete, rename or re-permission it or its children. A missing audit directory is created only when its parent would pass nothing but trusted access to a new directory. It then receives a protected DACL granting the daemon's account and LocalSystem full control, inherited by files and folders. Each staging directory and each file is checked again, through its handle, before anything is written to it. An existing directory that fails is refused and left unchanged. Provision one instead:

```bat
mkdir C:\path\to\audit
icacls C:\path\to\audit /inheritance:r /grant:r "*<daemon account SID>:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F"
```

`whoami /user` shows the account SID. Pick a location whose parents other accounts cannot modify. Some machines give other local accounts access to `%TEMP%` or `%LOCALAPPDATA%`, which the daemon then refuses. The boundary tests therefore keep their audit directories under the checkout's ignored `.cache` on Windows, and the Rust storage tests under Cargo's target directory. Where the checkout's own parents fail the policy, as on a hosted CI runner, point both at a provisioned private base: `CARGO_TARGET_DIR` for the Rust tests and `MEDVERIFY_DAEMON_TEST_DIR` for the boundary tests. A parent refused for its owner, its permissions or being a link is named in the error, with the owner or grantee that failed.

## Evaluation catalogs

`data/eval/2026q3` and `data/eval/2026q4` hold the frozen synthetic PTP and MUE snapshots for the Y9001 to Y9120 aliases. Each has more than 500 distinct ordered PTP pairs and an MUE row in force for every code in every setting, with all three adjudication indicators in each setting. Q4 keeps the Q3 history and adds, retires, reverses and re-indicates edits from October 1, 2026. Some pairs carry different indicators by setting. `data/eval/rejection` holds contradictory overlaps that the compiler must refuse.

`data/eval/procedures_clinical.csv` gives the same 120 keys original plain-language clinical descriptions consistent with the WISeR categories in `policy/wa_wiser.toml`. `data/procedures_synthetic.csv` keeps the opaque labels. Labels never enter the compiled indexes, so both label sets compile to identical bytes and share one edit-graph hash per quarter. `data/eval/manifest.json` records the hashes and authorship. `.gitattributes` pins every file under `data/` to LF line endings, so the hashes hold in Windows and Linux checkouts. `python scripts/prepare_eval.py catalog --check` regenerates everything in memory and confirms the checked-in files match.
