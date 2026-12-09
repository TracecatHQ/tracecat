//! Segment binary codec for `eq/<workspace>/<receiver>/<n>.seg`.
//!
//! Layout: `[slice_0]...[slice_k][footer_json][footer_crc u32][footer_len u32][magic 6B][version u16]`
//!
//! Each slice is an independently zstd-compressed frame of length-prefixed event records so a
//! coalescer can Range-GET and decode one shard slice alone. External pointers reference
//! `(segment_id, event_ordinal)`, never byte offsets.

use std::collections::{BTreeMap, HashSet};
use std::io::Read;

use serde::{Deserialize, Serialize};
use thiserror::Error;

pub const FORMAT_VERSION: u16 = 1;
pub const MAGIC: [u8; 6] = *b"TCEQSG";
pub const TRAILER_LEN: usize = 4 + MAGIC.len() + 2;
const FOOTER_CRC_LEN: usize = 4;

pub const DEFAULT_ZSTD_LEVEL: i32 = 3;
pub const DEFAULT_TAIL_READ_BYTES: u64 = 64 * 1024;

pub const MAX_PAYLOAD_BYTES: usize = 1024 * 1024; // 1 MiB, matching webhook limits
pub const MAX_SOURCE_ID_BYTES: usize = 256;
pub const MAX_ID_BYTES: usize = 256;
pub const MAX_EVENTS_PER_SLICE: usize = 65_536;
pub const MAX_SLICES_PER_SEGMENT: usize = 1_024;
pub const MAX_SLICE_UNCOMPRESSED_BYTES: usize = 64 * 1024 * 1024;
pub const MAX_SLICE_COMPRESSED_BYTES: usize = MAX_SLICE_UNCOMPRESSED_BYTES + 64 * 1024;
pub const MAX_FOOTER_BYTES: usize = 256 * 1024;

const MIN_RECORD_BODY_BYTES: usize = 4 + 8 + 4 + 4;
const MAX_RECORD_BODY_BYTES: usize =
    MIN_RECORD_BODY_BYTES + MAX_SOURCE_ID_BYTES + MAX_PAYLOAD_BYTES;
const MIN_RECORD_WIRE_BYTES: usize = 4 + MIN_RECORD_BODY_BYTES;
const MAX_RECORD_WIRE_BYTES: usize = 4 + MAX_RECORD_BODY_BYTES;

#[derive(Debug, Error, PartialEq, Eq)]
pub enum SegmentError {
    #[error("invalid identifier `{field}`: {reason}")]
    InvalidIdentifier {
        field: &'static str,
        reason: &'static str,
    },
    #[error("{what} ({actual}) exceeds maximum ({max})")]
    LimitExceeded {
        what: &'static str,
        actual: usize,
        max: usize,
    },
    #[error("event ordinal overflowed u32")]
    OrdinalOverflow,
    #[error("truncated input: {0}")]
    Truncated(&'static str),
    #[error("tail buffer too short: need {needed} bytes, have {have}")]
    TailTooShort { needed: usize, have: usize },
    #[error("invalid segment magic")]
    InvalidMagic,
    #[error("unsupported segment format version {0}")]
    UnsupportedVersion(u16),
    #[error("{what} CRC mismatch: expected 0x{expected:08x}, got 0x{actual:08x}")]
    BadCrc {
        what: &'static str,
        expected: u32,
        actual: u32,
    },
    #[error("corrupt footer: {0}")]
    CorruptFooter(String),
    #[error("slice length mismatch: expected {expected}, got {actual}")]
    SliceLengthMismatch { expected: usize, actual: usize },
    #[error("compression failed: {0}")]
    Compression(String),
    #[error("decompression failed: {0}")]
    Decompression(String),
    #[error("corrupt record: {0}")]
    CorruptRecord(&'static str),
    #[error("invalid UTF-8 in source_id")]
    InvalidUtf8,
    #[error("duplicate event ordinal {0} in slice")]
    DuplicateEventOrdinal(u32),
}

/// Inclusive byte range `[start, end]` matching HTTP `Range: bytes=start-end`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ByteRange {
    pub start: u64,
    pub end: u64,
}

impl ByteRange {
    #[must_use]
    pub fn to_http_range_header(self) -> String {
        format!("bytes={}-{}", self.start, self.end)
    }

    #[must_use]
    pub fn len(self) -> u64 {
        self.end.saturating_sub(self.start).saturating_add(1)
    }

    #[must_use]
    pub fn is_empty(self) -> bool {
        false
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SliceMeta {
    pub shard: u32,
    pub offset: u64,
    pub length: u32,
    pub event_count: u32,
    pub crc: u32,
}

impl SliceMeta {
    pub fn byte_range(&self) -> Result<ByteRange, SegmentError> {
        if self.length == 0 {
            return Err(SegmentError::CorruptFooter("slice length is zero".into()));
        }
        let end = self
            .offset
            .checked_add(u64::from(self.length) - 1)
            .ok_or_else(|| SegmentError::CorruptFooter("slice offset overflow".into()))?;
        Ok(ByteRange {
            start: self.offset,
            end,
        })
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SegmentFooter {
    pub format_version: u16,
    pub workspace_id: String,
    pub receiver_id: String,
    pub n: u64,
    pub slices: Vec<SliceMeta>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Event {
    pub event_ordinal: u32,
    pub received_at: i64,
    pub source_id: String,
    pub payload: Vec<u8>,
}

struct SliceBuffer {
    event_count: u32,
    raw: Vec<u8>,
}

/// Accumulates shard-tagged events and builds an immutable `.seg` payload + footer.
pub struct SegmentWriter {
    workspace_id: String,
    receiver_id: String,
    n: u64,
    compression_level: i32,
    next_ordinal: u32,
    slices: BTreeMap<u32, SliceBuffer>,
}

impl SegmentWriter {
    pub fn new(
        workspace_id: impl Into<String>,
        receiver_id: impl Into<String>,
        n: u64,
    ) -> Result<Self, SegmentError> {
        let workspace_id = workspace_id.into();
        let receiver_id = receiver_id.into();
        validate_id(&workspace_id, "workspace_id")?;
        validate_id(&receiver_id, "receiver_id")?;
        Ok(Self {
            workspace_id,
            receiver_id,
            n,
            compression_level: DEFAULT_ZSTD_LEVEL,
            next_ordinal: 0,
            slices: BTreeMap::new(),
        })
    }

    #[must_use]
    pub fn with_compression_level(mut self, level: i32) -> Self {
        self.compression_level = level;
        self
    }

    /// Appends one event to `shard`, returning its segment-unique `event_ordinal`.
    /// On error, writer state is unchanged.
    pub fn push(
        &mut self,
        shard: u32,
        received_at: i64,
        source_id: &str,
        payload: &[u8],
    ) -> Result<u32, SegmentError> {
        check_max("source_id", source_id.len(), MAX_SOURCE_ID_BYTES)?;
        check_max("payload", payload.len(), MAX_PAYLOAD_BYTES)?;

        if !self.slices.contains_key(&shard) && self.slices.len() >= MAX_SLICES_PER_SEGMENT {
            return Err(SegmentError::LimitExceeded {
                what: "slices",
                actual: self.slices.len() + 1,
                max: MAX_SLICES_PER_SEGMENT,
            });
        }

        let body_len = MIN_RECORD_BODY_BYTES + source_id.len() + payload.len();
        let wire_len = 4 + body_len;
        if let Some(existing) = self.slices.get(&shard) {
            check_max(
                "events_per_slice",
                existing.event_count as usize + 1,
                MAX_EVENTS_PER_SLICE,
            )?;
            check_max(
                "slice_uncompressed_bytes",
                existing.raw.len().saturating_add(wire_len),
                MAX_SLICE_UNCOMPRESSED_BYTES,
            )?;
        }

        let ordinal = self.next_ordinal;
        self.next_ordinal = ordinal
            .checked_add(1)
            .ok_or(SegmentError::OrdinalOverflow)?;

        let buf = self.slices.entry(shard).or_insert_with(|| SliceBuffer {
            event_count: 0,
            raw: Vec::new(),
        });
        buf.raw.reserve(wire_len);
        buf.raw.extend_from_slice(&(body_len as u32).to_le_bytes());
        buf.raw.extend_from_slice(&ordinal.to_le_bytes());
        buf.raw.extend_from_slice(&received_at.to_le_bytes());
        buf.raw
            .extend_from_slice(&(source_id.len() as u32).to_le_bytes());
        buf.raw.extend_from_slice(source_id.as_bytes());
        buf.raw
            .extend_from_slice(&(payload.len() as u32).to_le_bytes());
        buf.raw.extend_from_slice(payload);
        buf.event_count += 1;
        Ok(ordinal)
    }

    pub fn finish(self) -> Result<(Vec<u8>, SegmentFooter), SegmentError> {
        let mut out = Vec::new();
        let mut metas = Vec::with_capacity(self.slices.len());

        for (shard, buf) in self.slices {
            let compressed = zstd::bulk::compress(&buf.raw, self.compression_level)
                .map_err(|e| SegmentError::Compression(e.to_string()))?;
            check_max(
                "slice_compressed_bytes",
                compressed.len(),
                MAX_SLICE_COMPRESSED_BYTES,
            )?;
            let length =
                u32::try_from(compressed.len()).map_err(|_| SegmentError::LimitExceeded {
                    what: "slice_compressed_bytes",
                    actual: compressed.len(),
                    max: MAX_SLICE_COMPRESSED_BYTES,
                })?;
            let offset = out.len() as u64;
            let crc = crc32c::crc32c(&compressed);
            out.extend_from_slice(&compressed);
            metas.push(SliceMeta {
                shard,
                offset,
                length,
                event_count: buf.event_count,
                crc,
            });
        }

        let footer = SegmentFooter {
            format_version: FORMAT_VERSION,
            workspace_id: self.workspace_id,
            receiver_id: self.receiver_id,
            n: self.n,
            slices: metas,
        };
        let footer_json =
            serde_json::to_vec(&footer).map_err(|e| SegmentError::CorruptFooter(e.to_string()))?;
        let footer_len = footer_json.len() + FOOTER_CRC_LEN;
        check_max("footer_bytes", footer_len, MAX_FOOTER_BYTES)?;

        out.extend_from_slice(&footer_json);
        out.extend_from_slice(&crc32c::crc32c(&footer_json).to_le_bytes());
        out.extend_from_slice(&(footer_len as u32).to_le_bytes());
        out.extend_from_slice(&MAGIC);
        out.extend_from_slice(&FORMAT_VERSION.to_le_bytes());
        Ok((out, footer))
    }
}

pub fn tail_byte_range(segment_size: u64) -> Result<ByteRange, SegmentError> {
    tail_byte_range_with_hint(segment_size, DEFAULT_TAIL_READ_BYTES)
}

pub fn tail_byte_range_with_hint(
    segment_size: u64,
    hint_bytes: u64,
) -> Result<ByteRange, SegmentError> {
    let min_size = TRAILER_LEN as u64;
    if segment_size < min_size {
        return Err(SegmentError::Truncated("segment smaller than trailer"));
    }
    let fetch = hint_bytes.max(min_size).min(segment_size);
    Ok(ByteRange {
        start: segment_size - fetch,
        end: segment_size - 1,
    })
}

pub fn read_footer(tail_bytes: &[u8]) -> Result<SegmentFooter, SegmentError> {
    if tail_bytes.len() < TRAILER_LEN {
        return Err(SegmentError::Truncated("buffer smaller than trailer"));
    }
    let trailer = &tail_bytes[tail_bytes.len() - TRAILER_LEN..];
    if &trailer[4..10] != MAGIC.as_slice() {
        return Err(SegmentError::InvalidMagic);
    }
    let version = u16::from_le_bytes([trailer[10], trailer[11]]);
    if version != FORMAT_VERSION {
        return Err(SegmentError::UnsupportedVersion(version));
    }
    let footer_len = u32::from_le_bytes([trailer[0], trailer[1], trailer[2], trailer[3]]) as usize;
    if footer_len < FOOTER_CRC_LEN {
        return Err(SegmentError::CorruptFooter(
            "footer length smaller than crc".into(),
        ));
    }
    check_max("footer_bytes", footer_len, MAX_FOOTER_BYTES)?;

    let needed = footer_len + TRAILER_LEN;
    if tail_bytes.len() < needed {
        return Err(SegmentError::TailTooShort {
            needed,
            have: tail_bytes.len(),
        });
    }
    let region = &tail_bytes[tail_bytes.len() - needed..tail_bytes.len() - TRAILER_LEN];
    let (json, crc_bytes) = region.split_at(footer_len - FOOTER_CRC_LEN);
    let expected = u32::from_le_bytes([crc_bytes[0], crc_bytes[1], crc_bytes[2], crc_bytes[3]]);
    let actual = crc32c::crc32c(json);
    if actual != expected {
        return Err(SegmentError::BadCrc {
            what: "footer",
            expected,
            actual,
        });
    }
    let footer: SegmentFooter =
        serde_json::from_slice(json).map_err(|e| SegmentError::CorruptFooter(e.to_string()))?;
    validate_footer(&footer, version)?;
    Ok(footer)
}

pub fn decode_slice(bytes: &[u8], meta: &SliceMeta) -> Result<Vec<Event>, SegmentError> {
    check_max(
        "slice_compressed_bytes",
        meta.length as usize,
        MAX_SLICE_COMPRESSED_BYTES,
    )?;
    if bytes.len() != meta.length as usize {
        return Err(SegmentError::SliceLengthMismatch {
            expected: meta.length as usize,
            actual: bytes.len(),
        });
    }
    if meta.event_count == 0 {
        return Err(SegmentError::CorruptRecord(
            "slice event_count must be positive",
        ));
    }
    let event_count = meta.event_count as usize;
    check_max("events_per_slice", event_count, MAX_EVENTS_PER_SLICE)?;

    let actual = crc32c::crc32c(bytes);
    if actual != meta.crc {
        return Err(SegmentError::BadCrc {
            what: "slice",
            expected: meta.crc,
            actual,
        });
    }

    let max_uncompressed = event_count
        .saturating_mul(MAX_RECORD_WIRE_BYTES)
        .min(MAX_SLICE_UNCOMPRESSED_BYTES);
    let decoder = zstd::stream::read::Decoder::new(bytes)
        .map_err(|e| SegmentError::Decompression(e.to_string()))?;
    let mut raw = Vec::new();
    decoder
        .take((max_uncompressed as u64) + 1)
        .read_to_end(&mut raw)
        .map_err(|e| SegmentError::Decompression(e.to_string()))?;
    check_max("slice_uncompressed_bytes", raw.len(), max_uncompressed)?;

    parse_slice_records(&raw, event_count)
}

fn check_max(what: &'static str, actual: usize, max: usize) -> Result<(), SegmentError> {
    if actual > max {
        Err(SegmentError::LimitExceeded { what, actual, max })
    } else {
        Ok(())
    }
}

fn validate_id(value: &str, field: &'static str) -> Result<(), SegmentError> {
    if value.is_empty() {
        Err(SegmentError::InvalidIdentifier {
            field,
            reason: "must not be empty",
        })
    } else if value.len() > MAX_ID_BYTES {
        Err(SegmentError::InvalidIdentifier {
            field,
            reason: "exceeds maximum length",
        })
    } else {
        Ok(())
    }
}

fn validate_footer(footer: &SegmentFooter, trailer_version: u16) -> Result<(), SegmentError> {
    if footer.format_version != trailer_version {
        return Err(SegmentError::UnsupportedVersion(footer.format_version));
    }
    validate_id(&footer.workspace_id, "workspace_id")?;
    validate_id(&footer.receiver_id, "receiver_id")?;
    check_max("slices", footer.slices.len(), MAX_SLICES_PER_SEGMENT)?;

    let mut seen = HashSet::with_capacity(footer.slices.len());
    let mut prev_end: u64 = 0;
    for s in &footer.slices {
        if !seen.insert(s.shard) {
            return Err(SegmentError::CorruptFooter(format!(
                "duplicate shard {}",
                s.shard
            )));
        }
        if s.event_count == 0 || s.length == 0 {
            return Err(SegmentError::CorruptFooter(
                "slice count/length must be positive".into(),
            ));
        }
        check_max(
            "events_per_slice",
            s.event_count as usize,
            MAX_EVENTS_PER_SLICE,
        )?;
        check_max(
            "slice_compressed_bytes",
            s.length as usize,
            MAX_SLICE_COMPRESSED_BYTES,
        )?;
        if s.offset < prev_end {
            return Err(SegmentError::CorruptFooter(
                "overlapping or unsorted slice offsets".into(),
            ));
        }
        prev_end = s
            .offset
            .checked_add(u64::from(s.length))
            .ok_or_else(|| SegmentError::CorruptFooter("slice offset overflow".into()))?;
    }
    Ok(())
}

fn parse_slice_records(raw: &[u8], event_count: usize) -> Result<Vec<Event>, SegmentError> {
    if event_count > raw.len() / MIN_RECORD_WIRE_BYTES {
        return Err(SegmentError::Truncated(
            "slice shorter than declared event count",
        ));
    }
    let mut events = Vec::with_capacity(event_count);
    let mut seen = HashSet::with_capacity(event_count);
    let mut pos = 0;

    for _ in 0..event_count {
        let rec_len = read_u32(raw, &mut pos)? as usize;
        if !(MIN_RECORD_BODY_BYTES..=MAX_RECORD_BODY_BYTES).contains(&rec_len) {
            return Err(SegmentError::CorruptRecord("record length out of bounds"));
        }
        let rec = read_slice(raw, &mut pos, rec_len)?;
        let mut rpos = 0;

        let event_ordinal = read_u32(rec, &mut rpos)?;
        if !seen.insert(event_ordinal) {
            return Err(SegmentError::DuplicateEventOrdinal(event_ordinal));
        }
        let received_at = read_i64(rec, &mut rpos)?;

        let src_len = read_u32(rec, &mut rpos)? as usize;
        check_max("source_id", src_len, MAX_SOURCE_ID_BYTES)?;
        let source_id = std::str::from_utf8(read_slice(rec, &mut rpos, src_len)?)
            .map_err(|_| SegmentError::InvalidUtf8)?
            .to_owned();

        let payload_len = read_u32(rec, &mut rpos)? as usize;
        check_max("payload", payload_len, MAX_PAYLOAD_BYTES)?;
        let payload = read_slice(rec, &mut rpos, payload_len)?.to_vec();

        if rpos != rec.len() {
            return Err(SegmentError::CorruptRecord("trailing bytes inside record"));
        }
        events.push(Event {
            event_ordinal,
            received_at,
            source_id,
            payload,
        });
    }

    if pos != raw.len() {
        return Err(SegmentError::CorruptRecord(
            "trailing bytes after declared events",
        ));
    }
    Ok(events)
}

fn read_u32(buf: &[u8], pos: &mut usize) -> Result<u32, SegmentError> {
    let b = read_slice(buf, pos, 4)?;
    Ok(u32::from_le_bytes([b[0], b[1], b[2], b[3]]))
}

fn read_i64(buf: &[u8], pos: &mut usize) -> Result<i64, SegmentError> {
    let b = read_slice(buf, pos, 8)?;
    Ok(i64::from_le_bytes([
        b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7],
    ]))
}

fn read_slice<'a>(buf: &'a [u8], pos: &mut usize, len: usize) -> Result<&'a [u8], SegmentError> {
    let end = pos
        .checked_add(len)
        .ok_or(SegmentError::Truncated("offset overflow"))?;
    let s = buf
        .get(*pos..end)
        .ok_or(SegmentError::Truncated("unexpected end of slice"))?;
    *pos = end;
    Ok(s)
}
