use std::{
    collections::{BTreeMap, BTreeSet},
    time::{Duration, Instant},
};

use crate::{
    token::{claim_allows, role_on},
    wire_models::{NAMESPACE_HINT_EXCLUSIONS, OP_POLICIES},
    OpCapability, OpsCapabilitiesOutput, TokenClaims,
};

pub(crate) fn supports_namespace_hint(op: &str) -> bool {
    // Some ops take a namespace without authorizing the request on it.
    NAMESPACE_HINT_EXCLUSIONS.binary_search(&op).is_err()
        && OP_POLICIES
            .iter()
            .any(|(name, _, _, keys, _)| *name == op && keys.contains(&"namespace"))
}

/// Operations and request fields an application needs from the server.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
#[non_exhaustive]
pub struct ProbeRequest {
    pub ops: Vec<String>,
    pub fields: BTreeMap<String, Vec<String>>,
}

impl ProbeRequest {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn ops(mut self, ops: impl IntoIterator<Item = impl Into<String>>) -> Self {
        self.ops = ops.into_iter().map(Into::into).collect();
        self
    }

    /// Set the required request fields for one operation.
    pub fn fields(
        mut self,
        op: impl Into<String>,
        fields: impl IntoIterator<Item = impl Into<String>>,
    ) -> Self {
        self.fields
            .insert(op.into(), fields.into_iter().map(Into::into).collect());
        self
    }
}

/// What the deployment serves and what this token may call.
#[derive(Clone, Debug)]
#[non_exhaustive]
pub struct Capabilities {
    served: BTreeMap<String, OpCapability>,
    pub build_commit: String,
    pub schema_version: String,
    /// The bearer token's payload; `None` when it is not a decodable JWT.
    pub claims: Option<TokenClaims>,
    fetched_at: Instant,
}

impl Capabilities {
    pub(crate) fn new(output: OpsCapabilitiesOutput, claims: Option<TokenClaims>) -> Self {
        let served = output
            .ops
            .into_iter()
            .filter(|op| !op.name.is_empty())
            .map(|mut op| {
                op.required_role = op.required_role.to_lowercase();
                (op.name.clone(), op)
            })
            .collect();
        Self {
            served,
            build_commit: output.build_commit,
            schema_version: output.schema_version,
            claims,
            fetched_at: Instant::now(),
        }
    }

    /// The served operations by name, each with its lowercased required role.
    pub fn ops(&self) -> &BTreeMap<String, OpCapability> {
        &self.served
    }

    /// The deployment serves this op.
    pub fn has(&self, op: &str) -> bool {
        self.served.contains_key(op)
    }

    /// The op's minimum role, lowercased, when served and declared.
    pub fn required_role(&self, op: &str) -> Option<&str> {
        let role = self.served.get(op)?.required_role.trim();
        (!role.is_empty()).then_some(role)
    }

    /// The token's role on `namespace`; `None` when unknown.
    pub fn role(&self, namespace: Option<&str>) -> Option<&str> {
        role_on(self.claims.as_ref(), namespace)
    }

    /// Compare the named namespace's token role with the operation's declared
    /// role for operations with a bound namespace. `None` means the comparison
    /// is unavailable. Live authorization can differ from this hint.
    pub fn can_call(&self, op: &str, namespace: Option<&str>) -> Option<bool> {
        if !supports_namespace_hint(op) {
            return None;
        }
        claim_allows(self.claims.as_ref()?, namespace?, self.required_role(op)?)
    }

    /// Served ops whose declared role the token matches, sorted by name.
    pub fn callable(&self, namespace: Option<&str>) -> Vec<String> {
        self.served
            .keys()
            .filter(|op| self.can_call(op, namespace) == Some(true))
            .cloned()
            .collect()
    }

    pub(crate) fn age(&self) -> Duration {
        self.fetched_at.elapsed()
    }
}

/// A capability comparison. Missing capabilities do not produce an error.
#[derive(Clone, Debug, PartialEq, Eq)]
#[non_exhaustive]
pub struct ProbeReport {
    /// True when all requested operations and request fields are served.
    pub ok: bool,
    pub build_commit: String,
    pub schema_version: String,
    /// Preserves the requested order and duplicates.
    pub missing_ops: Vec<String>,
    /// Includes every requested field when its operation is not served.
    pub missing_fields: BTreeMap<String, Vec<String>>,
    /// Server operations absent from this SDK's registry, sorted by name.
    pub unknown_to_sdk: Vec<String>,
}

pub(crate) fn compare(request: ProbeRequest, capabilities: OpsCapabilitiesOutput) -> ProbeReport {
    let served: BTreeMap<_, _> = capabilities
        .ops
        .iter()
        .map(|op| (op.name.as_str(), op))
        .collect();
    let missing_ops: Vec<_> = request
        .ops
        .into_iter()
        .filter(|op| !served.contains_key(op.as_str()))
        .collect();
    let missing_fields: BTreeMap<_, _> = request
        .fields
        .into_iter()
        .filter_map(|(name, fields)| {
            let missing: Vec<_> = fields
                .into_iter()
                .filter(|field| {
                    !served
                        .get(name.as_str())
                        .is_some_and(|op| op.request_fields.contains(field))
                })
                .collect();
            (!missing.is_empty()).then_some((name, missing))
        })
        .collect();
    let known: BTreeSet<_> = crate::wire_models::OP_POLICIES
        .iter()
        .map(|policy| policy.0)
        .collect();
    let unknown_to_sdk = served
        .keys()
        .filter(|name| !known.contains(**name))
        .map(|name| (*name).to_owned())
        .collect();
    ProbeReport {
        ok: missing_ops.is_empty() && missing_fields.is_empty(),
        build_commit: capabilities.build_commit,
        schema_version: capabilities.schema_version,
        missing_ops,
        missing_fields,
        unknown_to_sdk,
    }
}
