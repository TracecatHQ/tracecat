//! Canonical SHA-256 fingerprint hashing for event queue grouping keys.
//!
//! Preimage (all lengths/integers little-endian; strings as raw UTF-8 with NO Unicode
//! normalization): `bytes(workspace_id) || bytes(queue_id) || bytes("v1") || u64(key_count)`
//! followed by keys sorted by UTF-8 byte order: `bytes(name) || tag || canonical_value`.
//! `rule_version` is intentionally excluded.
//!
//! Tags: `0x00` Null, `0x01` Bool (`0`/`1`), `0x02` Int (`i128` LE), `0x03` Float (`f64` bits LE,
//! NaN/Inf rejected, `-0.0 -> +0.0`), `0x04` String, `0x05` Array, `0x06` Object (sorted keys).

use std::collections::BTreeMap;

use serde_json::Value as JsonValue;
use sha2::{Digest, Sha256};
use thiserror::Error;

pub const HASH_VERSION: &str = "v1";
pub const MAX_FINGERPRINT_KEYS: usize = 1_024;
pub const MAX_VALUE_DEPTH: usize = 64;

const TAG_NULL: u8 = 0x00;
const TAG_BOOL: u8 = 0x01;
const TAG_INT: u8 = 0x02;
const TAG_FLOAT: u8 = 0x03;
const TAG_STRING: u8 = 0x04;
const TAG_ARRAY: u8 = 0x05;
const TAG_OBJECT: u8 = 0x06;

#[derive(Debug, Error, PartialEq, Eq)]
pub enum FingerprintError {
    #[error("workspace_id must not be empty")]
    EmptyWorkspaceId,
    #[error("queue_id must not be empty")]
    EmptyQueueId,
    #[error("key count {count} exceeds maximum {max}")]
    TooManyKeys { count: usize, max: usize },
    #[error("duplicate grouping key `{0}`")]
    DuplicateKey(String),
    #[error("non-finite float (NaN or infinity) is not allowed")]
    NonFiniteFloat,
    #[error("value nesting depth exceeds maximum {max}")]
    MaxDepthExceeded { max: usize },
}

/// Typed canonical JSON value preserving strict separation between integers and floats.
#[derive(Debug, Clone, PartialEq)]
pub enum CanonicalValue {
    Null,
    Bool(bool),
    Int(i128),
    Float(f64),
    String(String),
    Array(Vec<CanonicalValue>),
    Object(BTreeMap<String, CanonicalValue>),
}

impl From<bool> for CanonicalValue {
    fn from(v: bool) -> Self {
        Self::Bool(v)
    }
}
impl From<i64> for CanonicalValue {
    fn from(v: i64) -> Self {
        Self::Int(i128::from(v))
    }
}
impl From<u64> for CanonicalValue {
    fn from(v: u64) -> Self {
        Self::Int(i128::from(v))
    }
}
impl From<&str> for CanonicalValue {
    fn from(v: &str) -> Self {
        Self::String(v.to_owned())
    }
}

impl TryFrom<&JsonValue> for CanonicalValue {
    type Error = FingerprintError;
    fn try_from(value: &JsonValue) -> Result<Self, Self::Error> {
        from_json(value, 0)
    }
}

fn from_json(value: &JsonValue, depth: usize) -> Result<CanonicalValue, FingerprintError> {
    if depth > MAX_VALUE_DEPTH {
        return Err(FingerprintError::MaxDepthExceeded {
            max: MAX_VALUE_DEPTH,
        });
    }
    match value {
        JsonValue::Null => Ok(CanonicalValue::Null),
        JsonValue::Bool(b) => Ok(CanonicalValue::Bool(*b)),
        JsonValue::Number(n) => {
            if let Some(i) = n.as_i64() {
                Ok(CanonicalValue::Int(i128::from(i)))
            } else if let Some(u) = n.as_u64() {
                Ok(CanonicalValue::Int(i128::from(u)))
            } else if let Some(f) = n.as_f64().filter(|f| f.is_finite()) {
                Ok(CanonicalValue::Float(f))
            } else {
                Err(FingerprintError::NonFiniteFloat)
            }
        }
        JsonValue::String(s) => Ok(CanonicalValue::String(s.clone())),
        JsonValue::Array(items) => items
            .iter()
            .map(|v| from_json(v, depth + 1))
            .collect::<Result<Vec<_>, _>>()
            .map(CanonicalValue::Array),
        JsonValue::Object(map) => map
            .iter()
            .map(|(k, v)| Ok((k.clone(), from_json(v, depth + 1)?)))
            .collect::<Result<BTreeMap<_, _>, _>>()
            .map(CanonicalValue::Object),
    }
}

/// Computes the canonical 32-byte SHA-256 fingerprint for `(workspace_id, queue_id, keys)`.
pub fn fingerprint<K: AsRef<str>>(
    workspace_id: &str,
    queue_id: &str,
    keys: &[(K, CanonicalValue)],
) -> Result<[u8; 32], FingerprintError> {
    if workspace_id.is_empty() {
        return Err(FingerprintError::EmptyWorkspaceId);
    }
    if queue_id.is_empty() {
        return Err(FingerprintError::EmptyQueueId);
    }
    if keys.len() > MAX_FINGERPRINT_KEYS {
        return Err(FingerprintError::TooManyKeys {
            count: keys.len(),
            max: MAX_FINGERPRINT_KEYS,
        });
    }

    let mut sorted: Vec<(&str, &CanonicalValue)> =
        keys.iter().map(|(k, v)| (k.as_ref(), v)).collect();
    sorted.sort_unstable_by(|a, b| a.0.as_bytes().cmp(b.0.as_bytes()));
    if let Some(pair) = sorted.windows(2).find(|p| p[0].0 == p[1].0) {
        return Err(FingerprintError::DuplicateKey(pair[0].0.to_owned()));
    }

    let mut h = Sha256::new();
    write_bytes(&mut h, workspace_id.as_bytes());
    write_bytes(&mut h, queue_id.as_bytes());
    write_bytes(&mut h, HASH_VERSION.as_bytes());
    write_u64(&mut h, sorted.len() as u64);
    for (name, value) in sorted {
        write_bytes(&mut h, name.as_bytes());
        encode_value(&mut h, value, 0)?;
    }
    Ok(h.finalize().into())
}

fn encode_value(
    h: &mut Sha256,
    value: &CanonicalValue,
    depth: usize,
) -> Result<(), FingerprintError> {
    if depth > MAX_VALUE_DEPTH {
        return Err(FingerprintError::MaxDepthExceeded {
            max: MAX_VALUE_DEPTH,
        });
    }
    match value {
        CanonicalValue::Null => h.update([TAG_NULL]),
        CanonicalValue::Bool(b) => h.update([TAG_BOOL, u8::from(*b)]),
        CanonicalValue::Int(v) => {
            h.update([TAG_INT]);
            h.update(v.to_le_bytes());
        }
        CanonicalValue::Float(v) => {
            if !v.is_finite() {
                return Err(FingerprintError::NonFiniteFloat);
            }
            let norm = if *v == 0.0 { 0.0_f64 } else { *v };
            h.update([TAG_FLOAT]);
            h.update(norm.to_bits().to_le_bytes());
        }
        CanonicalValue::String(s) => {
            h.update([TAG_STRING]);
            write_bytes(h, s.as_bytes());
        }
        CanonicalValue::Array(items) => {
            h.update([TAG_ARRAY]);
            write_u64(h, items.len() as u64);
            for item in items {
                encode_value(h, item, depth + 1)?;
            }
        }
        CanonicalValue::Object(map) => {
            h.update([TAG_OBJECT]);
            write_u64(h, map.len() as u64);
            for (k, v) in map {
                write_bytes(h, k.as_bytes());
                encode_value(h, v, depth + 1)?;
            }
        }
    }
    Ok(())
}

fn write_u64(h: &mut Sha256, v: u64) {
    h.update(v.to_le_bytes());
}

fn write_bytes(h: &mut Sha256, bytes: &[u8]) {
    write_u64(h, bytes.len() as u64);
    h.update(bytes);
}
