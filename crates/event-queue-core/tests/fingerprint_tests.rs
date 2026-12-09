use std::collections::HashMap;

use serde::Deserialize;
use serde_json::Value as JsonValue;
use tracecat_event_queue_core::{
    CanonicalValue, FingerprintError, HASH_VERSION, MAX_FINGERPRINT_KEYS, MAX_VALUE_DEPTH,
    fingerprint,
};

#[derive(Deserialize)]
struct GoldenCorpus {
    version: String,
    vectors: Vec<GoldenVector>,
    equal_pairs: Vec<[String; 2]>,
    distinct_pairs: Vec<[String; 2]>,
}

#[derive(Deserialize)]
struct GoldenVector {
    name: String,
    workspace_id: String,
    queue_id: String,
    keys: Vec<(String, JsonValue)>,
    expected_sha256: String,
}

#[test]
fn golden_corpus_matches_every_vector() {
    let corpus: GoldenCorpus =
        serde_json::from_str(include_str!("golden/fingerprint.json")).expect("valid golden JSON");
    assert_eq!(corpus.version, HASH_VERSION);

    let mut digests = HashMap::new();
    for v in &corpus.vectors {
        let keys: Vec<(String, CanonicalValue)> = v
            .keys
            .iter()
            .map(|(k, val)| (k.clone(), CanonicalValue::try_from(val).unwrap()))
            .collect();
        let digest = hex::encode(fingerprint(&v.workspace_id, &v.queue_id, &keys).unwrap());
        assert_eq!(
            digest, v.expected_sha256,
            "golden vector `{}` drifted",
            v.name
        );
        assert!(digests.insert(v.name.clone(), digest).is_none());
    }

    for [a, b] in &corpus.equal_pairs {
        assert_eq!(digests[a], digests[b], "expected {a} == {b}");
    }
    for [a, b] in &corpus.distinct_pairs {
        assert_ne!(digests[a], digests[b], "expected {a} != {b}");
    }
}

#[test]
fn float_normalization_and_non_finite_rejection() {
    let pos = fingerprint("ws", "q", &[("v", CanonicalValue::Float(0.0))]).unwrap();
    let neg = fingerprint("ws", "q", &[("v", CanonicalValue::Float(-0.0))]).unwrap();
    assert_eq!(pos, neg);
    assert_ne!(
        pos,
        fingerprint("ws", "q", &[("v", CanonicalValue::Int(0))]).unwrap()
    );

    for bad in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
        assert_eq!(
            fingerprint("ws", "q", &[("v", CanonicalValue::Float(bad))]),
            Err(FingerprintError::NonFiniteFloat)
        );
        assert_eq!(
            fingerprint(
                "ws",
                "q",
                &[("v", CanonicalValue::Array(vec![CanonicalValue::Float(bad)]))]
            ),
            Err(FingerprintError::NonFiniteFloat)
        );
    }
}

#[test]
fn error_paths_and_bounds() {
    assert_eq!(
        fingerprint::<&str>("", "q", &[]),
        Err(FingerprintError::EmptyWorkspaceId)
    );
    assert_eq!(
        fingerprint::<&str>("ws", "", &[]),
        Err(FingerprintError::EmptyQueueId)
    );
    assert_eq!(
        fingerprint("ws", "q", &[("a", 1i64.into()), ("a", 2i64.into())]),
        Err(FingerprintError::DuplicateKey("a".into()))
    );

    let too_many: Vec<_> = (0..=MAX_FINGERPRINT_KEYS)
        .map(|i| (format!("k{i}"), CanonicalValue::Int(i as i128)))
        .collect();
    assert!(matches!(
        fingerprint("ws", "q", &too_many),
        Err(FingerprintError::TooManyKeys { .. })
    ));

    let mut at_limit = CanonicalValue::Null;
    for _ in 0..MAX_VALUE_DEPTH {
        at_limit = CanonicalValue::Array(vec![at_limit]);
    }
    assert!(fingerprint("ws", "q", &[("d", at_limit.clone())]).is_ok());
    assert_eq!(
        fingerprint("ws", "q", &[("d", CanonicalValue::Array(vec![at_limit]))]),
        Err(FingerprintError::MaxDepthExceeded {
            max: MAX_VALUE_DEPTH
        })
    );
}
