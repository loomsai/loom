use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
use serde_json::Value;

/// Ascending privilege, mirroring the server's role order.
const ROLE_RANK: [(&str, u8); 5] = [
    ("viewer", 10),
    ("writer", 20),
    ("admin", 30),
    ("org_admin", 40),
    ("platform_admin", 50),
];

/// What the bearer token says about its holder.
///
/// The payload is decoded without verifying the signature. The server verifies
/// every call.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
#[non_exhaustive]
pub struct TokenClaims {
    pub subject: Option<String>,
    pub org: Option<String>,
    pub namespaces: Vec<String>,
    /// The `ns_write` claim; an empty list does not narrow writes.
    pub write_namespaces: Vec<String>,
    /// Flat roles of unscoped and wildcard tokens, lowercased.
    pub roles: Vec<String>,
    /// Per-namespace role of a scoped token, authoritative where present.
    /// Non-string values have an empty role and retain the map's authority.
    pub ns_roles: Vec<(String, String)>,
    pub exp: Option<i64>,
}

/// The token's payload, or `None` when it is not a decodable JWT.
pub(crate) fn decode_token_claims(token: Option<&str>) -> Option<TokenClaims> {
    let token = token.filter(|token| !token.is_empty())?;
    let mut segments = token.split('.');
    segments.next()?; // the header is not read
    let payload = segments.next()?;
    let payload: Value = serde_json::from_slice(&URL_SAFE_NO_PAD.decode(payload).ok()?).ok()?;
    segments.next()?; // the signature is not verified
    if segments.next().is_some() || !payload.is_object() {
        return None;
    }
    let text = |key: &str| payload.get(key).and_then(Value::as_str).map(str::to_owned);
    let strings = |key: &str| -> Vec<String> {
        payload
            .get(key)
            .and_then(Value::as_array)
            .map(|values| {
                values
                    .iter()
                    .filter_map(Value::as_str)
                    .map(str::to_owned)
                    .collect()
            })
            .unwrap_or_default()
    };
    let mut ns_roles = Vec::new();
    match payload.get("ns_roles") {
        Some(Value::Object(map)) => ns_roles.extend(map.iter().map(|(namespace, role)| {
            (
                namespace.clone(),
                role.as_str().unwrap_or_default().to_ascii_lowercase(),
            )
        })),
        None | Some(Value::Null) => {}
        _ => return None,
    }
    Some(TokenClaims {
        subject: text("sub"),
        org: text("org"),
        namespaces: strings("namespaces"),
        write_namespaces: strings("ns_write"),
        roles: strings("roles")
            .into_iter()
            .map(|role| role.to_ascii_lowercase())
            .collect(),
        ns_roles,
        exp: payload.get("exp").and_then(Value::as_i64),
    })
}

fn rank(role: &str) -> Option<u8> {
    ROLE_RANK
        .iter()
        .find(|(known, _)| *known == role)
        .map(|(_, rank)| *rank)
}

pub(crate) fn same_principal(a: &str, b: &str) -> bool {
    let (Some(a), Some(b)) = (decode_token_claims(Some(a)), decode_token_claims(Some(b))) else {
        return false;
    };
    a.org.as_deref().is_some_and(|org| !org.is_empty())
        && a.subject
            .as_deref()
            .is_some_and(|subject| !subject.is_empty())
        && a.org == b.org
        && a.subject == b.subject
}

fn best<'a>(roles: impl Iterator<Item = &'a str>) -> Option<&'a str> {
    let mut top: Option<(&str, u8)> = None;
    for role in roles {
        if let Some(rank) = rank(role) {
            if top.is_none_or(|(_, top_rank)| rank > top_rank) {
                top = Some((role, rank));
            }
        }
    }
    top.map(|(role, _)| role)
}

/// The role a token holds on `namespace`: the scoped entry when the token has
/// a map, else its highest flat role. `None` when the token says nothing.
pub(crate) fn role_on<'a>(
    claims: Option<&'a TokenClaims>,
    namespace: Option<&str>,
) -> Option<&'a str> {
    let claims = claims?;
    let namespace = namespace.filter(|ns| !matches!(*ns, "" | "-" | "*" | "@me"))?;
    if namespace.starts_with("col-") || namespace.starts_with("me-") {
        return None;
    }
    if !claims.ns_roles.is_empty() {
        return claims.ns_roles.iter().find_map(|(known, role)| {
            (known == namespace && matches!(role.as_str(), "viewer" | "writer" | "admin"))
                .then_some(role.as_str())
        });
    }
    if !claims
        .namespaces
        .iter()
        .any(|ns| ns == namespace || ns == "*")
    {
        return None;
    }
    best(claims.roles.iter().map(String::as_str))
}

pub(crate) fn claim_allows(claims: &TokenClaims, namespace: &str, required: &str) -> Option<bool> {
    let required = rank(required)?;
    let role = rank(role_on(Some(claims), Some(namespace))?)?;
    let in_write_scope = required < 20
        || claims.write_namespaces.is_empty()
        || claims
            .write_namespaces
            .iter()
            .any(|ns| ns == namespace || ns == "*");
    Some(role >= required && in_write_scope)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_payload_is_decoded_from_url_safe_base64() {
        let payload = br#"{"sub":"sa:bot","org":"acme","namespaces":["eng","ops"],"ns_write":["ops"],"roles":["WRITER"],"ns_roles":{"eng":"Viewer"},"exp":1900000000}"#;
        let claims_segment = URL_SAFE_NO_PAD.encode(payload);
        let claims =
            decode_token_claims(Some(&format!("header.{claims_segment}.signature"))).unwrap();
        assert_eq!(claims.subject.as_deref(), Some("sa:bot"));
        assert_eq!(claims.org.as_deref(), Some("acme"));
        assert_eq!(claims.namespaces, ["eng", "ops"]);
        assert_eq!(claims.write_namespaces, ["ops"]);
        assert_eq!(claims.roles, ["writer"]);
        assert_eq!(claims.ns_roles, [("eng".to_owned(), "viewer".to_owned())]);
        assert_eq!(claims.exp, Some(1900000000));

        let claims =
            decode_token_claims(Some("h.eyJvcmciOiJhP2J-YyIsInJvbGVzIjpbIkFETUlOIl19.s")).unwrap();
        assert_eq!(claims.org.as_deref(), Some("a?b~c"));
        assert_eq!(claims.roles, ["admin"]);
        assert_eq!(claims.ns_roles, []);
        assert_eq!(claims.exp, None);
    }

    #[test]
    fn a_map_lists_its_roles() {
        let claims = decode_token_claims(Some(
            "h.eyJuc19yb2xlcyI6eyJlbmciOiJ3cml0ZXIiLCJvcHMiOiJ2aWV3ZXIifSwicm9sZXMiOltdfQ.s",
        ))
        .unwrap();
        assert_eq!(
            claims.ns_roles,
            [
                ("eng".to_owned(), "writer".to_owned()),
                ("ops".to_owned(), "viewer".to_owned())
            ]
        );
    }

    #[test]
    fn non_string_scoped_roles_keep_the_map_authoritative() {
        for role in [
            serde_json::json!(20),
            serde_json::json!(null),
            serde_json::json!(false),
            serde_json::json!([]),
            serde_json::json!({}),
        ] {
            let payload = serde_json::json!({
                "namespaces": ["eng"], "roles": ["writer"], "ns_roles": {"eng": role}
            });
            let token = format!("h.{}.s", URL_SAFE_NO_PAD.encode(payload.to_string()));
            let claims = decode_token_claims(Some(&token)).unwrap();
            assert_eq!(claims.ns_roles, [("eng".to_owned(), String::new())]);
            assert_eq!(claim_allows(&claims, "eng", "writer"), None);
        }
    }

    #[test]
    fn what_is_not_a_jwt_has_no_claims() {
        for token in [
            None,
            Some(""),
            Some("secret-opaque-token"),
            Some("a.b"),
            Some("a.b.c.d"),
            Some("h.!!!.s"),
            Some("h.W10.s"),
            Some("h.e30-.s"),
        ] {
            assert_eq!(decode_token_claims(token), None, "{token:?}");
        }
        // An empty payload object is a decodable JWT that says nothing.
        assert_eq!(
            decode_token_claims(Some("h.e30.s")),
            Some(TokenClaims::default())
        );
    }

    #[test]
    fn replay_principal_requires_matching_known_org_and_subject() {
        let token = |payload: Value| format!("h.{}.s", URL_SAFE_NO_PAD.encode(payload.to_string()));
        let first = token(serde_json::json!({"org":"acme", "sub":"alice", "exp":1}));
        assert!(same_principal(
            &first,
            &token(serde_json::json!({
                "org":"acme", "sub":"alice", "exp":2
            }))
        ));
        for other in [
            token(serde_json::json!({"org":"other", "sub":"alice"})),
            token(serde_json::json!({"org":"acme", "sub":"bob"})),
            token(serde_json::json!({"org":"acme"})),
            "opaque".into(),
        ] {
            assert!(!same_principal(&first, &other));
        }
        assert!(!same_principal("opaque", "opaque"));
        let missing = token(serde_json::json!({"org":"", "sub":""}));
        assert!(!same_principal(&missing, &missing));
    }

    #[test]
    fn a_role_is_read_from_its_map_then_its_flat_roles() {
        let unscoped = TokenClaims {
            roles: ["writer".into(), "editor".into(), "admin".into()].into(),
            namespaces: vec!["eng".into()],
            ..TokenClaims::default()
        };
        assert_eq!(role_on(Some(&unscoped), Some("eng")), Some("admin"));
        assert_eq!(role_on(Some(&unscoped), None), None);
        assert_eq!(role_on(Some(&unscoped), Some("other")), None);
        let scoped = TokenClaims {
            roles: ["platform_admin".into()].into(),
            ns_roles: [
                ("eng".into(), "viewer".into()),
                ("ops".into(), "writer".into()),
            ]
            .into(),
            ..TokenClaims::default()
        };
        assert_eq!(role_on(Some(&scoped), Some("eng")), Some("viewer"));
        assert_eq!(role_on(Some(&scoped), Some("other")), None);
        assert_eq!(role_on(Some(&scoped), None), None);
        let unknown = TokenClaims {
            roles: ["editor".into()].into(),
            ..TokenClaims::default()
        };
        assert_eq!(role_on(Some(&unknown), None), None);
        assert_eq!(role_on(None, Some("eng")), None);

        assert_eq!(claim_allows(&scoped, "eng", "writer"), Some(false));
        assert_eq!(claim_allows(&scoped, "ops", "writer"), Some(true));
        assert_eq!(claim_allows(&scoped, "ops", "owner"), None);
    }

    #[test]
    fn write_scope_only_narrows_writes() {
        let mut claims = TokenClaims {
            namespaces: vec!["eng".into(), "ops".into()],
            write_namespaces: vec!["ops".into()],
            roles: vec!["writer".into()],
            ..TokenClaims::default()
        };
        assert_eq!(claim_allows(&claims, "eng", "viewer"), Some(true));
        assert_eq!(claim_allows(&claims, "eng", "writer"), Some(false));
        assert_eq!(claim_allows(&claims, "ops", "writer"), Some(true));
        claims.ns_roles = vec![("eng".into(), "writer".into())];
        assert_eq!(claim_allows(&claims, "eng", "viewer"), Some(true));
        assert_eq!(claim_allows(&claims, "eng", "writer"), Some(false));
    }
}
