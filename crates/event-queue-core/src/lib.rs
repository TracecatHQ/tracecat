//! Pure-Rust core primitives for the Tracecat event queue:
//! - [`segment`]: Immutable, range-indexed, independently zstd-framed shard slices.
//! - [`fingerprint`]: Canonical, unambiguous SHA-256 hashing for event grouping keys.

pub mod fingerprint;
pub mod segment;

pub use fingerprint::{
    CanonicalValue, FingerprintError, HASH_VERSION, MAX_FINGERPRINT_KEYS, MAX_VALUE_DEPTH,
    fingerprint,
};
pub use segment::{
    ByteRange, DEFAULT_TAIL_READ_BYTES, DEFAULT_ZSTD_LEVEL, Event, FORMAT_VERSION,
    MAX_EVENTS_PER_SLICE, MAX_FOOTER_BYTES, MAX_ID_BYTES, MAX_PAYLOAD_BYTES,
    MAX_SLICE_COMPRESSED_BYTES, MAX_SLICE_UNCOMPRESSED_BYTES, MAX_SLICES_PER_SEGMENT,
    MAX_SOURCE_ID_BYTES, SegmentError, SegmentFooter, SegmentWriter, SliceMeta, TRAILER_LEN,
    decode_slice, read_footer, tail_byte_range, tail_byte_range_with_hint,
};
