//! Domain dispatch. Each domain reads its part of the candidate, runs the core checks against
//! the loaded public tables, and reports violations from the closed vocabulary together with the
//! number of records it evaluated. A candidate that cannot be read is a violation, and a domain
//! that evaluated nothing is never a pass.

use crate::diagnostics::{Clause, Code, Domain, Locator, Violation};
use medverify_core::claim::{
    self, EvidenceBasis, Modifier, ModifierEvidence, ProcedureCode, ServiceDate, ServiceDay,
    Setting,
};
use medverify_core::fhir_pas::{self as pas, EvalContext};
use medverify_core::icd10::{Expected, Icd10Set};
use medverify_core::index::{MmapMueIndex, MmapPtpIndex};
use medverify_core::mue::{self, MueScope};
use medverify_core::ncci::{self, PtpOutcome};
use medverify_core::receipt::eval::{
    eval_index_digest, eval_policy_digest, lossless_numbers, ncci_line_digest, pas_request_digest,
    valid_token,
};
use medverify_core::wiser;
use serde::de::DeserializeOwned;
use serde::Deserialize;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::io;
use std::num::NonZeroU64;
use std::path::Path;
use time::macros::format_description;

/// SHA-256 of each quarter's compiled indexes, from `data/eval/index_pins.json`.
const INDEX_PINS: &str = include_str!("../../../data/eval/index_pins.json");

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct QuarterPins {
    ncci_ptp: String,
    ncci_mue: String,
}

/// The quarters this verifier can serve.
pub fn pinned_quarters() -> Vec<String> {
    let pins: BTreeMap<String, QuarterPins> =
        serde_json::from_str(INDEX_PINS).expect("bundled index pins");
    pins.into_keys().collect()
}

/// The first and last day of a `YYYYqN` quarter, inclusive.
pub fn quarter_window(quarter: &str) -> Option<(time::Date, time::Date)> {
    if !medverify_core::receipt::eval::valid_quarter(quarter) {
        return None;
    }
    let year: i32 = quarter[..4].parse().ok()?;
    let index = quarter.as_bytes()[5] - b'0';
    let first = time::Month::try_from(3 * (index - 1) + 1).ok()?;
    let next = match index {
        4 => time::Date::from_calendar_date(year.checked_add(1)?, time::Month::January, 1),
        _ => time::Date::from_calendar_date(year, first.nth_next(3), 1),
    }
    .ok()?;
    Some((
        time::Date::from_calendar_date(year, first, 1).ok()?,
        next.previous_day()?,
    ))
}

fn invalid_data(message: String) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

/// Inputs the trusted runner binds to the candidate. The candidate cannot set them.
#[derive(Clone, Debug, Default)]
pub struct Bindings {
    /// The NCCI claims the runner observed for this attempt, in submission order.
    pub ncci_claims: Option<Vec<ClaimBinding>>,
    /// The [`pas_request_digest`] of the PAS request the runner observed for this attempt. The
    /// `pas` and `cms_timeline` domains each evaluate only a request with this digest, so both
    /// always evaluate the same request.
    pub pas_request: Option<[u8; 32]>,
}

/// One observed claim: an opaque identity and, in order, the [`ncci_line_digest`] of each line.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct ClaimBinding {
    pub claim: String,
    pub lines: Vec<[u8; 32]>,
}

/// What one domain found and how many records it evaluated.
#[derive(Debug, Default)]
pub struct DomainResult {
    pub violations: Vec<Violation>,
    pub evaluated: u64,
}

impl DomainResult {
    fn invalid(domain: Domain) -> Self {
        Self {
            violations: vec![Violation::new(
                domain,
                Code::InputInvalid,
                Locator::Document,
            )],
            evaluated: 0,
        }
    }
}

/// The loaded public tables. Nothing here is task, chart or gold data.
pub struct Engine {
    ptp: MmapPtpIndex,
    mue: MmapMueIndex,
    icd10: Icd10Set,
    wiser: wiser::Policy,
    reviewer: pas::ReviewerPolicy,
    kinds: pas::ServiceKinds,
    pub quarter: String,
    /// The dates the loaded quarter's edits cover; NCCI lines outside it are not evaluated.
    coverage: (time::Date, time::Date),
    pub index_digest: [u8; 32],
    pub policy_digest: [u8; 32],
}

impl Engine {
    /// Load the tables for `quarter`. Both index files must match that quarter's pinned
    /// digests, so a mixed or substituted installation never serves.
    pub fn load(index_dir: &Path, icd10: &Path, quarter: &str) -> io::Result<Self> {
        let pins: BTreeMap<String, QuarterPins> = serde_json::from_str(INDEX_PINS)
            .map_err(|_| invalid_data("invalid index pins".into()))?;
        let pin = pins
            .get(quarter)
            .ok_or_else(|| invalid_data(format!("no pinned indexes for quarter {quarter}")))?;
        let coverage = quarter_window(quarter)
            .ok_or_else(|| invalid_data(format!("invalid quarter {quarter}")))?;
        let ptp = MmapPtpIndex::open(index_dir.join("ncci_ptp.bin"))?;
        let mue = MmapMueIndex::open(index_dir.join("ncci_mue.bin"))?;
        for (name, bytes, expected) in [
            ("PTP", ptp.file_bytes(), &pin.ncci_ptp),
            ("MUE", mue.file_bytes(), &pin.ncci_mue),
        ] {
            if hex::encode(Sha256::digest(bytes)) != *expected {
                return Err(invalid_data(format!(
                    "the {name} index is not the pinned {quarter} index"
                )));
            }
        }
        let icd10 = Icd10Set::open(icd10, &Expected::FY2027)?;
        let index_digest = eval_index_digest(&ptp, &mue, &icd10);
        Ok(Self {
            ptp,
            mue,
            icd10,
            wiser: wiser::Policy::washington_synthetic(),
            reviewer: pas::ReviewerPolicy::state_rules(),
            kinds: pas::ServiceKinds::bundled(),
            quarter: quarter.to_owned(),
            coverage,
            index_digest,
            policy_digest: eval_policy_digest(),
        })
    }

    fn eval_context(&self) -> EvalContext<'_> {
        EvalContext {
            icd10cm: &self.icd10,
        }
    }

    /// One selected domain. `None` means the candidate has no entry for it. `assessed_at` is the
    /// trusted runner's episode time for the attempt: the instant clinical timeliness is judged
    /// at. A candidate cannot supply it, and no time a candidate states may lie after it.
    pub fn check(
        &self,
        domain: Domain,
        candidate: Option<&Value>,
        bindings: &Bindings,
        assessed_at: jiff::Timestamp,
    ) -> DomainResult {
        let Some(candidate) = candidate else {
            return DomainResult {
                violations: vec![Violation::new(
                    domain,
                    Code::DomainMissing,
                    Locator::Document,
                )],
                evaluated: 0,
            };
        };
        // Every number the receipt commits to must survive canonical JSON exactly.
        if !lossless_numbers(candidate) {
            return DomainResult::invalid(domain);
        }
        let result = match domain {
            Domain::Pas => read::<PasInput>(candidate)
                .filter(|input| observed_request(&input.request, bindings))
                .map(|input| self.pas(&input)),
            Domain::CmsTimeline => read::<TimelineInput>(candidate)
                .filter(|input| observed_request(&input.request, bindings))
                .filter(|input| input.no_time_after(assessed_at))
                .map(|input| self.timeline(&input, assessed_at)),
            Domain::Ncci => bindings
                .ncci_claims
                .as_deref()
                .filter(|claims| observed_membership(candidate, claims))
                .and_then(|claims| self.ncci(&read(candidate)?, claims)),
            Domain::Wiser => read(candidate).map(|input| self.wiser(&input)),
            Domain::StateReviewer => read(candidate).map(|input| self.reviewer(&input)),
        };
        let mut result = result.unwrap_or_else(|| DomainResult::invalid(domain));
        result.violations.sort_unstable();
        result.violations.dedup();
        result
    }

    fn pas(&self, input: &PasInput) -> DomainResult {
        let violation =
            |code, clause| Violation::citing(Domain::Pas, code, Locator::Document, clause);
        let Some(request_value) = document(&input.request) else {
            return DomainResult::invalid(Domain::Pas);
        };
        let mut result = DomainResult {
            violations: Vec::new(),
            evaluated: 1,
        };
        let request = match pas::validate_request_eval(&request_value, self.eval_context()) {
            Ok(request) => request,
            Err(error) => {
                result.violations.push(pas_violation(Domain::Pas, error));
                return result;
            }
        };
        if let Some(response) = &input.response {
            match document(response) {
                None => result
                    .violations
                    .push(violation(Code::InputInvalid, Clause::EvalSchema)),
                Some(value) => {
                    result.evaluated += 1;
                    if let Err(error) = pas::validate_response_eval(
                        &value,
                        &request,
                        pas::ResponseContext {
                            additional_information_requested: &input
                                .additional_information_requested,
                            decision_reason_codes: None,
                        },
                        self.eval_context(),
                    ) {
                        result.violations.push(pas_violation(Domain::Pas, error));
                    }
                }
            }
        }
        if let Some(subscription) = &input.subscription {
            match document(&subscription.resource) {
                None => result
                    .violations
                    .push(violation(Code::InputInvalid, Clause::EvalSchema)),
                Some(value) => {
                    result.evaluated += 1;
                    let systems: Vec<&str> = subscription
                        .sending_systems
                        .iter()
                        .map(String::as_str)
                        .collect();
                    if let Err(error) =
                        pas::validate_subscription_eval(&value, &systems, self.eval_context())
                    {
                        result.violations.push(pas_violation(Domain::Pas, error));
                    }
                }
            }
        }
        result
    }

    fn timeline(&self, input: &TimelineInput, assessed_at: jiff::Timestamp) -> DomainResult {
        let domain = Domain::CmsTimeline;
        let Some(request_value) = document(&input.request) else {
            return DomainResult::invalid(domain);
        };
        let Ok(request) = pas::validate_request_eval(&request_value, self.eval_context()) else {
            return DomainResult::invalid(domain);
        };
        // Each communicated decision belongs to one request item. An event for an item the
        // request lacks, or a second event for the same item, makes the candidate unreadable.
        let mut events = BTreeMap::new();
        for event in &input.events {
            let known = request.items().any(|item| item.sequence == event.sequence);
            let action = pas::CommunicatedAction {
                action: event.action,
                at: event.at,
            };
            if !known || events.insert(event.sequence, action).is_some() {
                return DomainResult::invalid(domain);
            }
        }
        let timeline = pas::Timeline {
            payer: input.timeline.payer,
            received: &input.timeline.received,
            priority: input.timeline.priority,
            // The runner's episode time, never a time the candidate states.
            checked_at: assessed_at,
            extension: input.timeline.extension,
            earlier_deadline: input.timeline.earlier_deadline,
        };
        // Services are classified from the bundled public table, never by the candidate.
        let classify = |system: &str, code: &str| self.kinds.classify(system, code);
        let mut claimed: BTreeMap<u32, ScopeClaim> = BTreeMap::new();
        let mut result = DomainResult::default();
        for (index, route) in input.routes.iter().enumerate() {
            if claimed.insert(route.sequence, route.scope).is_some()
                || !request.items().any(|item| item.sequence == route.sequence)
            {
                result.violations.push(Violation::new(
                    domain,
                    Code::TimelineRouting,
                    Locator::at(index),
                ));
            }
        }
        for (index, item) in request.items().enumerate() {
            let locator = Locator::at(index);
            // Every coding of the item is classified. Contradictory recognized codings have no
            // single clock, and no exclusion may clear them.
            let kind = match item.service_classification(classify) {
                pas::ServiceClassification::Conflict => {
                    result.violations.push(Violation::citing(
                        domain,
                        Code::TimelineRouting,
                        locator,
                        Clause::CmsDrugExclusion,
                    ));
                    continue;
                }
                pas::ServiceClassification::Unrecognized => None,
                pas::ServiceClassification::Kind(kind) => Some(kind),
            };
            let event = events.get(&item.sequence).copied();
            let assessed =
                timeline.assess_classified_item(item, input.determined_priority, kind, event);
            let scope = match assessed {
                // Without a public classification there is no clock to clear the item against.
                Ok(pas::Timeliness::OutsideScope(pas::TimingScope::UnclassifiedService)) => {
                    result
                        .violations
                        .push(Violation::new(domain, Code::TimelineRouting, locator));
                    continue;
                }
                Ok(pas::Timeliness::OutsideScope(scope)) => ScopeClaim::from(scope),
                Ok(pas::Timeliness::OnTime { .. } | pas::Timeliness::AwaitingDecision { .. }) => {
                    ScopeClaim::Applies
                }
                Ok(pas::Timeliness::Late { .. }) => {
                    result
                        .violations
                        .push(Violation::new(domain, Code::TimelineLate, locator));
                    ScopeClaim::Applies
                }
                Ok(pas::Timeliness::Overdue { .. }) => {
                    result
                        .violations
                        .push(Violation::new(domain, Code::TimelineOverdue, locator));
                    ScopeClaim::Applies
                }
                Err(error) => {
                    result
                        .violations
                        .push(Violation::new(domain, timing_code(error), locator));
                    continue;
                }
            };
            result.evaluated += 1;
            if claimed.get(&item.sequence) != Some(&scope) {
                let clause = if scope == ScopeClaim::DrugExcluded
                    || claimed.get(&item.sequence) == Some(&ScopeClaim::DrugExcluded)
                {
                    Clause::CmsDrugExclusion
                } else {
                    Clause::CmsDeadlines
                };
                result.violations.push(Violation::citing(
                    domain,
                    Code::TimelineRouting,
                    locator,
                    clause,
                ));
            }
        }
        result
    }

    /// Every line must be dated within the loaded quarter: another quarter's edits differ, so a
    /// line outside it is unreadable rather than checked against the wrong catalog.
    ///
    /// Lines are numbered by the daemon in submission order, and each claim's identity comes
    /// from the runner's binding. [`observed_membership`] has already matched every claim and
    /// line position to the runner's observation, so the candidate cannot regroup, drop, add,
    /// repeat or reorder lines to avoid a split or to point evidence at another line.
    fn ncci(&self, input: &NcciInput, claims: &[ClaimBinding]) -> Option<DomainResult> {
        let domain = Domain::Ncci;
        if claims.len() != input.claims.len() {
            return None;
        }
        let total = input
            .claims
            .iter()
            .map(|claim| claim.lines.len())
            .sum::<usize>();
        let mut owned = Vec::with_capacity(total);
        for (claim, binding) in input.claims.iter().zip(claims) {
            for line in &claim.lines {
                let id = owned.len() as u64 + 1;
                owned.push(line.parse(id, &binding.claim, total as u64, self.coverage)?);
            }
        }
        let lines: Vec<_> = owned.iter().map(OwnedLine::as_line).collect();
        let position = |id: u64| Locator::at(id as usize - 1);
        let (Ok(pairs), Ok(limits)) = (
            ncci::evaluate(&self.ptp, &lines),
            mue::evaluate(&self.mue, &lines),
        ) else {
            return None;
        };
        let mut result = DomainResult {
            violations: Vec::new(),
            evaluated: lines.len() as u64,
        };
        for pair in pairs {
            let code = match pair.outcome {
                PtpOutcome::ModifierProhibited => Code::PtpModifierProhibited,
                PtpOutcome::SupportedModifierRequired => Code::PtpModifierRequired,
                PtpOutcome::Bypassed => continue,
            };
            result.violations.push(Violation::new(
                domain,
                code,
                position(pair.column_two_line_id),
            ));
        }
        for limit in limits {
            let first_line = || {
                lines
                    .iter()
                    .position(|line| {
                        line.code == limit.code && line.service_day == limit.service_day
                    })
                    .map_or(Locator::Document, Locator::at)
            };
            let (code, locator) = match limit.scope {
                MueScope::ClaimLine { line_id } => (Code::MueLineExceeded, position(line_id)),
                MueScope::UnsupportedSplit { line_id, .. }
                | MueScope::PossibleUnsupportedSplit { line_id } => {
                    (Code::MueSplit, position(line_id))
                }
                MueScope::AbsoluteServiceDayLimit => (Code::MueDayExceeded, first_line()),
                MueScope::ServiceDayClinicalReview => (Code::MueDayReview, first_line()),
            };
            result
                .violations
                .push(Violation::new(domain, code, locator));
        }
        Some(result)
    }

    fn wiser(&self, input: &WiserInput) -> DomainResult {
        let domain = Domain::Wiser;
        let mut result = DomainResult::default();
        for (index, check) in input.services.iter().enumerate() {
            let locator = Locator::at(index);
            // In evaluation mode an exemption is only considered with the claim's NPI fields.
            if check.service.exemption.is_some() && check.service.claim_npis.is_none() {
                result
                    .violations
                    .push(Violation::new(domain, Code::WiserExemption, locator));
                continue;
            }
            let Some(route) = check.service.route(&self.wiser, check.stage) else {
                result
                    .violations
                    .push(Violation::new(domain, Code::InputInvalid, locator));
                continue;
            };
            result.evaluated += 1;
            let actual = RouteClaim::from(route);
            if actual != check.route {
                let exemption_differs =
                    (actual.kind == RouteKind::Exempt) != (check.route.kind == RouteKind::Exempt);
                let code = if exemption_differs {
                    Code::WiserExemption
                } else {
                    Code::WiserRoute
                };
                result
                    .violations
                    .push(Violation::new(domain, code, locator));
            }
        }
        if let Some(decision) = &input.decision {
            let decided = parse_date(&decision.decided);
            let outcome =
                decided.map(|decided| self.wiser.line_decisions(decided, &decision.lines));
            let matches = match outcome {
                Some(Ok(actual)) => {
                    result.evaluated += 1;
                    actual.decision == decision.outcome.decision
                        && actual.affirmed == sorted(&decision.outcome.affirmed)
                        && actual.non_affirmed == sorted(&decision.outcome.non_affirmed)
                }
                Some(Err(_)) | None => false,
            };
            if !matches {
                result.violations.push(Violation::new(
                    domain,
                    Code::WiserDecision,
                    Locator::Document,
                ));
            }
        }
        for (index, check) in input.utns.iter().enumerate() {
            let valid = (|| {
                let utn = wiser::Utn::new(&check.utn)?;
                let decision = parse_date(&check.decision)?;
                let service = parse_date(&check.service)?;
                Some(
                    wiser::validate_utn(utn, decision, service, check.site, check.field.as_field())
                        .is_ok(),
                )
            })();
            if valid == Some(true) {
                result.evaluated += 1;
            } else {
                result
                    .violations
                    .push(Violation::new(domain, Code::WiserUtn, Locator::at(index)));
            }
        }
        result
    }

    fn reviewer(&self, input: &ReviewerInput) -> DomainResult {
        let domain = Domain::StateReviewer;
        let mut result = DomainResult::default();
        for (index, review) in input.reviews.iter().enumerate() {
            let locator = Locator::at(index);
            let Ok(state) = review.state.parse() else {
                result
                    .violations
                    .push(Violation::new(domain, Code::InputInvalid, locator));
                continue;
            };
            let context = pas::ReviewContext {
                state,
                plan: review.plan,
                on: review.on,
                issued_or_renewed: review.issued_or_renewed,
                decision: review.decision,
                basis: review.basis,
                specialty: review.specialty,
            };
            result.evaluated += 1;
            if let Err(error) = self
                .reviewer
                .verify(context, review.automation, review.reviewer)
            {
                let code = match error {
                    pas::ReviewError::UnqualifiedReviewer => Code::ReviewerUnqualified,
                    pas::ReviewError::ProhibitedAutomation => Code::ReviewerAutomation,
                    pas::ReviewError::MissingPlanDate => Code::ReviewerPlanDate,
                };
                result
                    .violations
                    .push(Violation::new(domain, code, locator));
            }
        }
        result
    }
}

/// Whether the candidate's NCCI claims are, position by position, the claims and lines the runner
/// observed: the same number of claims, the same number of lines in each, and at every position
/// a line whose canonical digest is the observed one. This runs before any line is parsed,
/// numbered or used to resolve a `related_line`.
fn observed_membership(candidate: &Value, observed: &[ClaimBinding]) -> bool {
    let Some(claims) = candidate.get("claims").and_then(Value::as_array) else {
        return false;
    };
    claims.len() == observed.len()
        && claims.iter().zip(observed).all(|(claim, binding)| {
            claim
                .get("lines")
                .and_then(Value::as_array)
                .is_some_and(|lines| {
                    lines.len() == binding.lines.len()
                        && lines.iter().zip(&binding.lines).all(|(line, digest)| {
                            ncci_line_digest(line).is_ok_and(|actual| actual == *digest)
                        })
                })
        })
}

/// Whether `document` is the PAS request the runner observed for this attempt.
fn observed_request(document: &str, bindings: &Bindings) -> bool {
    bindings
        .pas_request
        .is_some_and(|observed| pas_request_digest(document) == observed)
}

fn sorted(values: &[u32]) -> Vec<u32> {
    let mut values = values.to_vec();
    values.sort_unstable();
    values
}

fn read<T: DeserializeOwned>(value: &Value) -> Option<T> {
    T::deserialize(value).ok()
}

/// A FHIR document travels as its JSON text, so repeated properties are caught here.
fn document(text: &str) -> Option<Value> {
    pas::parse_json(text).ok()
}

fn parse_date(value: &str) -> Option<time::Date> {
    time::Date::parse(value, format_description!("[year]-[month]-[day]")).ok()
}

fn pas_violation(domain: Domain, error: pas::Error) -> Violation {
    use pas::Error as E;
    let (code, clause) = match error {
        E::Bundle | E::DuplicateResource => (Code::PasBundle, Clause::PasBundles),
        E::Profile(_) => (Code::PasProfile, Clause::PasProfiles),
        E::Missing(_) => (Code::PasRequiredElement, Clause::PasProfiles),
        E::Reference | E::ReferenceType => (Code::PasReference, Clause::PasProfiles),
        E::ClaimCorrelation => (Code::PasCorrelation, Clause::PasBundles),
        E::ItemCorrelation => (Code::PasCorrelation, Clause::PasProfiles),
        E::ReviewAction
        | E::ApprovalNumber
        | E::DenialReason
        | E::PendingInformation
        | E::Modification => (Code::PasReviewAction, Clause::PasReviewActions),
        E::Subscription | E::Notification => (Code::PasSubscription, Clause::PasSubscriptions),
        E::TerminologyUnavailable(_) => (Code::PasTerminology, Clause::PasDiagnosisBinding),
        E::Terminology(_) => (Code::PasTerminology, Clause::CdcIcd10cmFy2027),
    };
    Violation::citing(domain, code, Locator::Document, clause)
}

fn timing_code(error: pas::TimingError) -> Code {
    use pas::TimingError as E;
    match error {
        E::PriorityDowngrade
        | E::PriorityUndetermined
        | E::EmergencyLevelOfService
        | E::PriorityAlreadyCoded => Code::TimelinePriority,
        E::InvalidExtension | E::MissingExtensionNotice => Code::TimelineExtension,
        E::RatingPeriod | E::EventOrder | E::DateOverflow => Code::TimelineOrder,
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct PasInput {
    request: String,
    response: Option<String>,
    #[serde(default)]
    additional_information_requested: Vec<u32>,
    subscription: Option<SubscriptionInput>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SubscriptionInput {
    resource: String,
    sending_systems: Vec<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct TimelineInput {
    request: String,
    timeline: TimelineFacts,
    determined_priority: Option<pas::Priority>,
    /// The decision communicated for each item, if any; an item without one awaits a decision.
    #[serde(default)]
    events: Vec<ItemEvent>,
    routes: Vec<RouteOfItem>,
}

impl TimelineInput {
    /// Whether every time the candidate states had happened by `assessed_at`: the receipt, each
    /// communicated decision, and an extension's grant and notice. A decision cannot have been
    /// communicated after the check that judges it, so a later time makes the candidate
    /// unreadable rather than early or late.
    fn no_time_after(&self, assessed_at: jiff::Timestamp) -> bool {
        let facts = &self.timeline;
        facts.received.timestamp() <= assessed_at
            && self.events.iter().all(|event| event.at <= assessed_at)
            && facts.extension.is_none_or(|extension| {
                extension.granted_at <= assessed_at
                    && extension
                        .notice
                        .is_none_or(|notice| notice.sent_at <= assessed_at)
            })
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ItemEvent {
    sequence: u32,
    action: pas::Action,
    at: jiff::Timestamp,
}

/// The candidate's timeline facts. There is no assessment time here: the daemon assesses at the
/// runner's episode time, and `deny_unknown_fields` refuses a candidate that states its own.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct TimelineFacts {
    payer: pas::Payer,
    received: jiff::Zoned,
    priority: pas::Priority,
    extension: Option<pas::Extension>,
    earlier_deadline: Option<jiff::Timestamp>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RouteOfItem {
    sequence: u32,
    scope: ScopeClaim,
}

/// How the candidate says the CMS decision timeframe rule applies to an item.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq)]
#[serde(rename_all = "snake_case")]
enum ScopeClaim {
    Applies,
    DrugExcluded,
    PayerExcluded,
    BeforeEffectiveDate,
    UnclassifiedService,
}

impl From<pas::TimingScope> for ScopeClaim {
    fn from(scope: pas::TimingScope) -> Self {
        match scope {
            pas::TimingScope::Applies => Self::Applies,
            pas::TimingScope::DrugExcluded => Self::DrugExcluded,
            pas::TimingScope::PayerExcluded => Self::PayerExcluded,
            pas::TimingScope::BeforeEffectiveDate => Self::BeforeEffectiveDate,
            pas::TimingScope::UnclassifiedService => Self::UnclassifiedService,
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct NcciInput {
    claims: Vec<ClaimInput>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ClaimInput {
    lines: Vec<LineInput>,
}

/// A claim line without identity fields: the daemon numbers lines and the runner names claims.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct LineInput {
    beneficiary: String,
    billing_provider: String,
    date: String,
    setting: String,
    code: String,
    units: u64,
    #[serde(default = "other_kind")]
    service_kind: String,
    #[serde(default)]
    modifiers: Vec<String>,
    #[serde(default)]
    modifier_evidence: Vec<EvidenceInput>,
    #[serde(default)]
    abn_liability_shift_attempted: bool,
}

fn other_kind() -> String {
    "other".to_owned()
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct EvidenceInput {
    /// Position of the related line in the whole submission, counting from 1.
    related_line: u64,
    modifier: String,
    basis: String,
}

struct OwnedLine {
    id: u64,
    beneficiary: String,
    billing_provider: String,
    date: ServiceDate,
    setting: Setting,
    code: ProcedureCode,
    units: NonZeroU64,
    service_kind: claim::ServiceKind,
    modifiers: Vec<Modifier>,
    evidence: Vec<ModifierEvidence>,
    abn: bool,
    claim_id: String,
}

impl LineInput {
    fn parse(
        &self,
        id: u64,
        claim_id: &str,
        total: u64,
        (first, last): (time::Date, time::Date),
    ) -> Option<OwnedLine> {
        if !valid_token(&self.beneficiary) || !valid_token(&self.billing_provider) {
            return None;
        }
        let date = parse_date(&self.date).filter(|date| (first..=last).contains(date))?;
        Some(OwnedLine {
            id,
            beneficiary: self.beneficiary.to_ascii_uppercase(),
            billing_provider: self.billing_provider.to_ascii_uppercase(),
            date: ServiceDate::new(date)?,
            setting: match self.setting.as_str() {
                "practitioner" => Setting::Practitioner,
                "hospital" => Setting::HospitalOutpatient,
                "dme" => Setting::DmeSupplier,
                _ => return None,
            },
            code: ProcedureCode::new(&self.code)?,
            units: NonZeroU64::new(self.units)?,
            service_kind: match self.service_kind.as_str() {
                "other" => claim::ServiceKind::Other,
                "evaluation_and_management" => claim::ServiceKind::EvaluationAndManagement,
                _ => return None,
            },
            modifiers: self
                .modifiers
                .iter()
                .map(|modifier| Modifier::new(modifier))
                .collect::<Option<_>>()?,
            evidence: self
                .modifier_evidence
                .iter()
                .map(|evidence| evidence.parse(total))
                .collect::<Option<_>>()?,
            abn: self.abn_liability_shift_attempted,
            claim_id: claim_id.to_owned(),
        })
    }
}

impl EvidenceInput {
    fn parse(&self, total: u64) -> Option<ModifierEvidence> {
        use EvidenceBasis::*;
        if !(1..=total).contains(&self.related_line) {
            return None;
        }
        let basis = match self.basis.as_str() {
            "anatomic_site" => AnatomicSite,
            "unrelated_postoperative_em" => UnrelatedPostoperativeEm,
            "significant_separate_em" => SignificantSeparateEm,
            "separate_hospital_em_encounter" => SeparateHospitalEmEncounter,
            "decision_for_major_surgery" => DecisionForMajorSurgery,
            "staged_or_related_postoperative_procedure" => StagedOrRelatedPostoperativeProcedure,
            "unplanned_related_return_to_operating_room" => UnplannedRelatedReturnToOperatingRoom,
            "unrelated_postoperative_procedure" => UnrelatedPostoperativeProcedure,
            "repeat_clinical_laboratory_test" => RepeatClinicalLaboratoryTest,
            "separate_encounter" => SeparateEncounter,
            "separate_practitioner" => SeparatePractitioner,
            "separate_structure" => SeparateStructure,
            "non_overlapping_service" => NonOverlappingService,
            "distinct_service" => DistinctService,
            "repeat_procedure_same_practitioner" => RepeatProcedureSamePractitioner,
            "repeat_procedure_other_practitioner" => RepeatProcedureOtherPractitioner,
            _ => return None,
        };
        Some(ModifierEvidence {
            related_line_id: self.related_line,
            modifier: Modifier::new(&self.modifier)?,
            basis,
        })
    }
}

impl OwnedLine {
    fn as_line(&self) -> claim::ClaimLine<'_> {
        claim::ClaimLine {
            id: self.id,
            service_day: ServiceDay {
                beneficiary: &self.beneficiary,
                billing_provider: &self.billing_provider,
                date: self.date,
                setting: self.setting,
            },
            code: self.code,
            service_kind: self.service_kind,
            units: self.units,
            modifiers: &self.modifiers,
            modifier_evidence: &self.evidence,
            abn_liability_shift_attempted: self.abn,
            claim_id: Some(&self.claim_id),
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct WiserInput {
    #[serde(default)]
    services: Vec<ServiceCheck>,
    decision: Option<DecisionCheck>,
    #[serde(default)]
    utns: Vec<UtnCheck>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ServiceCheck {
    service: ServiceInput,
    stage: wiser::Stage,
    route: RouteClaim,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ServiceInput {
    state: String,
    plan: wiser::Plan,
    site: wiser::Site,
    date: String,
    #[serde(default)]
    emergency: bool,
    #[serde(default)]
    inpatient_only: bool,
    #[serde(default)]
    subject_to_other_cms_prior_authorization: bool,
    #[serde(default)]
    provider_under_upic_review: bool,
    #[serde(default)]
    facility_claim: bool,
    code: String,
    #[serde(default)]
    diagnoses: Vec<String>,
    #[serde(default)]
    same_claim_codes: Vec<String>,
    individual_npi: Option<String>,
    claim_npis: Option<wiser::ClaimNpis>,
    exemption: Option<ExemptionInput>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ExemptionInput {
    npi: String,
    issuer: String,
    notice_id: String,
    effective: String,
    through: String,
}

impl ServiceInput {
    fn route(&self, policy: &wiser::Policy, stage: wiser::Stage) -> Option<wiser::Route> {
        let diagnoses: Vec<&str> = self.diagnoses.iter().map(String::as_str).collect();
        let same_claim_codes = self
            .same_claim_codes
            .iter()
            .map(|code| ProcedureCode::new(code))
            .collect::<Option<Vec<_>>>()?;
        let individual_npi = match &self.individual_npi {
            Some(value) => Some(wiser::Npi::new(value)?),
            None => None,
        };
        let exemption = match &self.exemption {
            Some(notice) => Some(wiser::Exemption {
                npi: wiser::Npi::new(&notice.npi)?,
                issuer: &notice.issuer,
                notice_id: &notice.notice_id,
                effective: parse_date(&notice.effective)?,
                through: parse_date(&notice.through)?,
            }),
            None => None,
        };
        Some(policy.route(
            &wiser::Service {
                state: self.state.parse().ok()?,
                plan: self.plan,
                site: self.site,
                date: parse_date(&self.date)?,
                emergency: self.emergency,
                inpatient_only: self.inpatient_only,
                subject_to_other_cms_prior_authorization:
                    self.subject_to_other_cms_prior_authorization,
                provider_under_upic_review: self.provider_under_upic_review,
                facility_claim: self.facility_claim,
                code: ProcedureCode::new(&self.code)?,
                diagnoses: &diagnoses,
                same_claim_codes: &same_claim_codes,
                individual_npi,
                claim_npis: self.claim_npis,
                exemption,
            },
            stage,
        ))
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq)]
#[serde(rename_all = "snake_case")]
enum RouteKind {
    OutOfScope,
    Inactive,
    Delayed,
    Exempt,
    VoluntaryPriorAuthorization,
    PrePaymentReview,
    PriorAuthorizationDecision,
}

/// The route the candidate states, in the same shape the Python binding returns.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq)]
#[serde(deny_unknown_fields)]
struct RouteClaim {
    kind: RouteKind,
    category: Option<wiser::Category>,
    decision: Option<wiser::PriorDecision>,
}

impl From<wiser::Route> for RouteClaim {
    fn from(route: wiser::Route) -> Self {
        use wiser::Route as R;
        let (kind, category, decision) = match route {
            R::OutOfScope => (RouteKind::OutOfScope, None, None),
            R::Inactive(category) => (RouteKind::Inactive, Some(category), None),
            R::Delayed(category) => (RouteKind::Delayed, Some(category), None),
            R::Exempt(category) => (RouteKind::Exempt, Some(category), None),
            R::VoluntaryPriorAuthorization(category) => {
                (RouteKind::VoluntaryPriorAuthorization, Some(category), None)
            }
            R::PrePaymentReview(category) => (RouteKind::PrePaymentReview, Some(category), None),
            R::PriorAuthorizationDecision(category, decision) => (
                RouteKind::PriorAuthorizationDecision,
                Some(category),
                Some(decision),
            ),
        };
        Self {
            kind,
            category,
            decision,
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct DecisionCheck {
    decided: String,
    lines: Vec<wiser::DecisionLine>,
    outcome: DecisionClaim,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct DecisionClaim {
    decision: wiser::RequestDecision,
    affirmed: Vec<u32>,
    non_affirmed: Vec<u32>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct UtnCheck {
    utn: String,
    decision: String,
    service: String,
    site: wiser::Site,
    field: UtnFieldInput,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
enum UtnFieldInput {
    Electronic837 {
        loop_id: u16,
        qualifier: String,
        ref02: String,
    },
    AscFacility837 {
        loop_id: u16,
        qualifier: String,
        ref02: String,
    },
    PaperCms1500Item23(String),
    AscFacilityCms1500Item23(String),
    ElectronicInstitutionalTreatmentAuthorization(String),
    ManualInstitutionalTreatmentAuthorization(String),
}

impl UtnFieldInput {
    fn as_field(&self) -> wiser::UtnField<'_> {
        use wiser::UtnField as F;
        match self {
            Self::Electronic837 {
                loop_id,
                qualifier,
                ref02,
            } => F::Electronic837 {
                loop_id: *loop_id,
                qualifier,
                ref02,
            },
            Self::AscFacility837 {
                loop_id,
                qualifier,
                ref02,
            } => F::AscFacility837 {
                loop_id: *loop_id,
                qualifier,
                ref02,
            },
            Self::PaperCms1500Item23(value) => F::PaperCms1500Item23(value),
            Self::AscFacilityCms1500Item23(value) => F::AscFacilityCms1500Item23(value),
            Self::ElectronicInstitutionalTreatmentAuthorization(value) => {
                F::ElectronicInstitutionalTreatmentAuthorization(value)
            }
            Self::ManualInstitutionalTreatmentAuthorization(value) => {
                F::ManualInstitutionalTreatmentAuthorization(value)
            }
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ReviewerInput {
    reviews: Vec<ReviewInput>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ReviewInput {
    state: String,
    plan: pas::Plan,
    on: jiff::civil::Date,
    issued_or_renewed: Option<jiff::civil::Date>,
    decision: pas::Decision,
    basis: pas::Basis,
    specialty: pas::Specialty,
    automation: pas::Automation,
    reviewer: Option<pas::ReviewerEvidence>,
}

#[cfg(test)]
mod tests {
    use super::*;
    use time::macros::date;

    #[test]
    fn quarter_windows_cover_each_calendar_quarter_exactly() {
        assert_eq!(
            quarter_window("2026q1"),
            Some((date!(2026 - 01 - 01), date!(2026 - 03 - 31)))
        );
        assert_eq!(
            quarter_window("2026q2"),
            Some((date!(2026 - 04 - 01), date!(2026 - 06 - 30)))
        );
        assert_eq!(
            quarter_window("2026q3"),
            Some((date!(2026 - 07 - 01), date!(2026 - 09 - 30)))
        );
        assert_eq!(
            quarter_window("2026q4"),
            Some((date!(2026 - 10 - 01), date!(2026 - 12 - 31)))
        );
        assert_eq!(
            quarter_window("2028q1"),
            Some((date!(2028 - 01 - 01), date!(2028 - 03 - 31)))
        );
        for invalid in ["2026q0", "2026q5", "2026Q4", "26q4", "", "2026q44"] {
            assert_eq!(quarter_window(invalid), None, "{invalid}");
        }
    }

    fn timeline_value() -> Value {
        serde_json::json!({
            "request": "{}",
            "timeline": {
                "payer": {"plan": "medicare_advantage", "rating_period_start": null},
                "received": "2026-07-06T09:00:00-07:00[America/Los_Angeles]",
                "priority": "standard",
                "extension": {
                    "calendar_days": 14,
                    "reason": "enrollee_requested",
                    "granted_at": "2026-07-09T00:00:00Z",
                    "notice": {"sent_at": "2026-07-09T01:00:00Z", "written_reason": true,
                               "grievance_rights": "expedited"},
                },
                "earlier_deadline": null,
            },
            "determined_priority": null,
            "events": [{"sequence": 1, "action": "approved", "at": "2026-07-10T00:00:00Z"}],
            "routes": [{"sequence": 1, "scope": "applies"}],
        })
    }

    fn at(text: &str) -> jiff::Timestamp {
        text.parse().unwrap()
    }

    #[test]
    fn timeline_candidates_cannot_state_the_assessment_time() {
        // Audit 2, P1-4: the candidate's `checked_at` decided overdue against awaiting.
        let value = timeline_value();
        assert!(read::<TimelineInput>(&value).is_some());
        for stated in ["2026-07-08T00:00:00Z", "2026-12-01T00:00:00Z"] {
            let mut stating = value.clone();
            stating["timeline"]["checked_at"] = Value::from(stated);
            assert!(read::<TimelineInput>(&stating).is_none(), "{stated}");
        }
    }

    #[test]
    fn no_candidate_time_may_follow_the_assessment_instant() {
        let input = read::<TimelineInput>(&timeline_value()).unwrap();
        // The latest stated time is the event, 2026-07-10T00:00Z.
        assert!(input.no_time_after(at("2026-07-10T00:00:00Z")));
        assert!(input.no_time_after(at("2026-11-02T17:00:00Z")));
        assert!(!input.no_time_after(at("2026-07-09T23:59:59Z")));
        // Each stated time on its own: receipt, extension grant and notice.
        let mut value = timeline_value();
        value["events"] = serde_json::json!([]);
        let without_events = read::<TimelineInput>(&value).unwrap();
        assert!(without_events.no_time_after(at("2026-07-09T01:00:00Z")));
        assert!(!without_events.no_time_after(at("2026-07-09T00:59:59Z")));
        assert!(!without_events.no_time_after(at("2026-07-08T23:59:59Z")));
        value["timeline"]["extension"] = Value::Null;
        let received_only = read::<TimelineInput>(&value).unwrap();
        assert!(received_only.no_time_after(at("2026-07-06T16:00:00Z")));
        assert!(!received_only.no_time_after(at("2026-07-06T15:59:59Z")));
    }
}
