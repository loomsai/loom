//! The check the client runs on every 2xx answer of an operation.
//!
//! A server a release behind serves a call whose field it does not know: it answers
//! without it, names a top-level field in `ignored_args`, and drops a field of each bulk
//! entry without naming it. `APPLIED_FIELDS` names, per operation, the fields to check and
//! the answer field only a server that applied each one sends (`""`: `ignored_args` alone
//! tells). Every Loom SDK runs the same rule, held to `sdk/testdata/not_applied_vectors.json`.

use serde_json::Value;

use crate::{
    session_protection::decode_answer,
    wire_models::{APPLIED_FIELDS, OP_POLICIES},
    Error,
};

/// The field a reply echoes with the audience it was read for. An operation whose row
/// names it also counts a non-blank `X-Loom-Audience` request header as an audience sent.
const AUDIENCE: &str = "audience";
/// How a row writes a field of each item of the request's `entries`.
const EACH: &str = "entries[].";

fn given(value: Option<&Value>) -> bool {
    value.is_some_and(|value| !value.is_null())
}

fn bare(field: &str) -> &str {
    field.strip_prefix(EACH).unwrap_or(field)
}

/// Whether the request sent `field`: a top-level field not null, `entries[].f` when some
/// entry carries `f` not null, and `audience` also when the request carried the header.
fn sent(payload: &Value, field: &str, audience_header: bool) -> bool {
    match field.strip_prefix(EACH) {
        Some(name) => payload
            .get("entries")
            .and_then(Value::as_array)
            .is_some_and(|entries| entries.iter().any(|entry| given(entry.get(name)))),
        None => given(payload.get(field)) || (field == AUDIENCE && audience_header),
    }
}

/// The fields of `checked` (an operation's row of field and proof) that `payload` sent and
/// `answer` shows were not applied, in the row's order, each with its `entries[].` prefix:
/// `ignored_args` names it (the bare name of `entries[].f`), or its proof is absent or null.
pub(crate) fn missing_fields(
    checked: &[(&str, &str)],
    payload: &Value,
    answer: &Value,
    audience_header: bool,
) -> Vec<String> {
    let ignored = answer
        .get("ignored_args")
        .and_then(Value::as_array)
        .map_or(&[][..], Vec::as_slice);
    checked
        .iter()
        .filter(|(field, proof)| {
            sent(payload, field, audience_header)
                && (ignored
                    .iter()
                    .any(|name| name.as_str() == Some(bare(field)))
                    || (!proof.is_empty() && !given(answer.get(*proof))))
        })
        .map(|(field, _)| (*field).to_owned())
        .collect()
}

/// The message every Loom SDK prints for an answer of `op` that did not apply `fields`. A
/// stored write is never told to be sent again.
pub(crate) fn message(op: &str, fields: &[String], stored: bool) -> String {
    let done = if stored {
        "stored the write"
    } else {
        "answered"
    };
    let pronoun = if fields.len() == 1 { "it" } else { "them" };
    format!(
        "{op}: this server does not support {}; it {done} without {pronoun}",
        fields.join(", ")
    )
}

/// [`Error::NotApplied`] when the answer of `op` shows a field of its `APPLIED_FIELDS` row
/// that `request` sent was not applied. `None` for an operation with no row, a request that
/// sent none of its fields, and an answer that is not JSON, which the caller reports.
/// `stored` is true unless the operation is read-only.
pub(crate) fn not_applied(
    op: &str,
    request: &Value,
    answer: &[u8],
    audience_header: bool,
) -> Option<Error> {
    let (_, checked) = APPLIED_FIELDS.iter().find(|(name, _)| *name == op)?;
    // Most calls send none of the fields: their answer is then decoded once, by the caller.
    if !checked
        .iter()
        .any(|(field, _)| sent(request, field, audience_header))
    {
        return None;
    }
    let answer: Value = decode_answer(answer).ok()?;
    let missing = missing_fields(checked, request, &answer, audience_header);
    if missing.is_empty() {
        return None;
    }
    let read_only = OP_POLICIES
        .iter()
        .any(|(name, _, read_only, _, _)| *name == op && *read_only);
    Some(Error::NotApplied {
        op: op.into(),
        fields: missing.iter().map(|field| bare(field).to_owned()).collect(),
        stored: !read_only,
    })
}

#[cfg(test)]
mod vectors {
    use std::{collections::HashMap, fmt};

    use serde::{
        de::{MapAccess, Visitor},
        Deserialize, Deserializer,
    };

    use super::*;
    use crate::ErrorCategory;

    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Vectors {
        description: String,
        vectors: Vec<Vector>,
    }

    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Vector {
        name: String,
        op: String,
        read_only: bool,
        applied: Row,
        payload: Value,
        headers: HashMap<String, String>,
        answer: Value,
        raises: Option<Raises>,
    }

    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Raises {
        fields: Vec<String>,
        stored: bool,
        message: Option<String>,
    }

    /// A row's fields and proofs in the file's order, which `Value` does not keep: the
    /// order is the order of the error's fields.
    struct Row(Vec<(String, String)>);

    impl<'de> Deserialize<'de> for Row {
        fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
            struct Pairs;
            impl<'de> Visitor<'de> for Pairs {
                type Value = Row;
                fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                    f.write_str("an object of request field to proof field")
                }
                fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Row, A::Error> {
                    let mut pairs = Vec::new();
                    while let Some(pair) = map.next_entry()? {
                        pairs.push(pair);
                    }
                    Ok(Row(pairs))
                }
            }
            deserializer.deserialize_map(Pairs)
        }
    }

    /// Every vector gives the outcome every Loom SDK gives it: the fields, whether the
    /// write stood, and the message. The file is read at run time from the repository,
    /// and a missing or empty file fails.
    #[test]
    fn the_shared_vectors_give_each_outcome() {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../testdata/not_applied_vectors.json"
        );
        let raw = std::fs::read_to_string(path).unwrap_or_else(|error| panic!("{path}: {error}"));
        let file: Vectors = serde_json::from_str(&raw).expect("the vector file");
        assert!(!file.description.is_empty());
        assert!(!file.vectors.is_empty(), "the vector file holds no vector");
        let mut names = std::collections::HashSet::new();
        for vector in &file.vectors {
            assert!(
                names.insert(vector.name.as_str()),
                "vector name {:?} is repeated",
                vector.name
            );
            let checked: Vec<(&str, &str)> = vector
                .applied
                .0
                .iter()
                .map(|(field, proof)| (field.as_str(), proof.as_str()))
                .collect();
            let audience_header = vector.headers.iter().any(|(name, value)| {
                name.eq_ignore_ascii_case("x-loom-audience") && !value.trim().is_empty()
            });
            let missing: Vec<String> =
                missing_fields(&checked, &vector.payload, &vector.answer, audience_header)
                    .iter()
                    .map(|field| bare(field).to_owned())
                    .collect();
            let Some(raises) = &vector.raises else {
                assert!(missing.is_empty(), "{}: {missing:?}", vector.name);
                continue;
            };
            assert_eq!(missing, raises.fields, "{}", vector.name);
            let error = Error::NotApplied {
                op: vector.op.clone(),
                fields: missing,
                stored: !vector.read_only,
            };
            assert_eq!(!vector.read_only, raises.stored, "{}", vector.name);
            assert_eq!(error.category(), ErrorCategory::Dependency);
            assert_eq!(error.retryable(), !raises.stored, "{}", vector.name);
            if let Some(message) = &raises.message {
                assert_eq!(&error.to_string(), message, "{}", vector.name);
            }
        }
    }

    #[test]
    fn an_operation_without_a_row_or_a_sent_field_is_not_checked() {
        let ignored = br#"{"ignored_args": ["person_email"]}"#;
        assert!(not_applied(
            "memory.get",
            &json(r#"{"person_email": "a"}"#),
            ignored,
            false
        )
        .is_none());
        assert!(not_applied(
            "erasure.list",
            &json(r#"{"org": "acme"}"#),
            b"not json",
            false
        )
        .is_none());
        let Some(Error::NotApplied { fields, stored, .. }) = not_applied(
            "erasure.list",
            &json(r#"{"person_email": "a"}"#),
            ignored,
            false,
        ) else {
            panic!("erasure.list was not refused");
        };
        assert_eq!((fields, stored), (vec!["person_email".to_owned()], false));
    }

    fn json(text: &str) -> Value {
        serde_json::from_str(text).unwrap()
    }
}
