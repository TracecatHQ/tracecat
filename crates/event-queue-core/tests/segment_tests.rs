use proptest::prelude::*;
use tracecat_event_queue_core::{
    Event, FORMAT_VERSION, MAX_EVENTS_PER_SLICE, MAX_FOOTER_BYTES, MAX_PAYLOAD_BYTES,
    MAX_SLICES_PER_SEGMENT, MAX_SOURCE_ID_BYTES, SegmentError, SegmentFooter, SegmentWriter,
    SliceMeta, TRAILER_LEN, decode_slice, read_footer, tail_byte_range, tail_byte_range_with_hint,
};

fn sample_segment() -> (Vec<u8>, SegmentFooter) {
    let mut w = SegmentWriter::new("ws_alpha", "rx_01", 42).unwrap();
    assert_eq!(
        w.push(3, 1_700_000_000_001, "src_a", br#"{"k":1}"#)
            .unwrap(),
        0
    );
    assert_eq!(w.push(1, 1_700_000_000_002, "src_b", b"hello").unwrap(), 1);
    assert_eq!(w.push(3, 1_700_000_000_003, "src_c", b"").unwrap(), 2);
    w.finish().unwrap()
}

fn wrap_footer_json(json: &[u8]) -> Vec<u8> {
    let mut out = Vec::new();
    out.extend_from_slice(json);
    out.extend_from_slice(&crc32c::crc32c(json).to_le_bytes());
    out.extend_from_slice(&((json.len() + 4) as u32).to_le_bytes());
    out.extend_from_slice(b"TCEQSG");
    out.extend_from_slice(&FORMAT_VERSION.to_le_bytes());
    out
}

fn compress_slice(raw: &[u8], event_count: u32) -> (Vec<u8>, SliceMeta) {
    let z = zstd::bulk::compress(raw, 1).unwrap();
    let meta = SliceMeta {
        shard: 0,
        offset: 0,
        length: z.len() as u32,
        event_count,
        crc: crc32c::crc32c(&z),
    };
    (z, meta)
}

fn encode_raw_rec(ordinal: u32, ts: i64, src: &[u8], payload: &[u8]) -> Vec<u8> {
    let mut rec = Vec::new();
    rec.extend_from_slice(&ordinal.to_le_bytes());
    rec.extend_from_slice(&ts.to_le_bytes());
    rec.extend_from_slice(&(src.len() as u32).to_le_bytes());
    rec.extend_from_slice(src);
    rec.extend_from_slice(&(payload.len() as u32).to_le_bytes());
    rec.extend_from_slice(payload);
    let mut out = (rec.len() as u32).to_le_bytes().to_vec();
    out.extend_from_slice(&rec);
    out
}

#[test]
fn round_trip_and_isolated_slice_decode() {
    let (seg, expected_footer) = sample_segment();
    let tr = tail_byte_range(seg.len() as u64).unwrap();
    assert_eq!(
        tr.to_http_range_header(),
        format!("bytes=0-{}", seg.len() - 1)
    );
    let footer = read_footer(&seg[tr.start as usize..=tr.end as usize]).unwrap();
    assert_eq!(footer, expected_footer);
    assert_eq!(footer.slices.len(), 2);

    // Decode shard 3 alone, without shard 1 or footer bytes.
    let s3 = &footer.slices[1];
    let r3 = s3.byte_range().unwrap();
    let only_s3 = seg[r3.start as usize..=r3.end as usize].to_vec();
    assert_eq!(
        decode_slice(&only_s3, s3).unwrap(),
        vec![
            Event {
                event_ordinal: 0,
                received_at: 1_700_000_000_001,
                source_id: "src_a".into(),
                payload: br#"{"k":1}"#.to_vec(),
            },
            Event {
                event_ordinal: 2,
                received_at: 1_700_000_000_003,
                source_id: "src_c".into(),
                payload: Vec::new(),
            },
        ]
    );
}

#[test]
fn empty_segment_and_tail_too_short_retry() {
    let (seg, footer) = SegmentWriter::new("ws_e", "rx_e", 0)
        .unwrap()
        .finish()
        .unwrap();
    assert!(footer.slices.is_empty());

    let r_short = tail_byte_range_with_hint(seg.len() as u64, TRAILER_LEN as u64).unwrap();
    let needed = match read_footer(&seg[r_short.start as usize..=r_short.end as usize]) {
        Err(SegmentError::TailTooShort { needed, have }) => {
            assert_eq!(have, TRAILER_LEN);
            needed
        }
        other => panic!("expected TailTooShort, got {other:?}"),
    };
    let r_full = tail_byte_range_with_hint(seg.len() as u64, needed as u64).unwrap();
    assert_eq!(
        read_footer(&seg[r_full.start as usize..=r_full.end as usize]).unwrap(),
        footer
    );
}

#[test]
fn malformed_footer_paths() {
    let (seg, _) = sample_segment();
    let fl_idx = seg.len() - TRAILER_LEN;

    assert!(matches!(
        read_footer(&seg[seg.len() - (TRAILER_LEN - 1)..]),
        Err(SegmentError::Truncated(_))
    ));
    assert!(matches!(
        tail_byte_range((TRAILER_LEN - 1) as u64),
        Err(SegmentError::Truncated(_))
    ));

    let mut bad_magic = seg.clone();
    bad_magic[seg.len() - 4] ^= 0xff;
    assert_eq!(read_footer(&bad_magic), Err(SegmentError::InvalidMagic));

    let mut bad_ver = seg.clone();
    bad_ver[seg.len() - 2..].copy_from_slice(&99u16.to_le_bytes());
    assert_eq!(
        read_footer(&bad_ver),
        Err(SegmentError::UnsupportedVersion(99))
    );

    let mut huge = seg.clone();
    huge[fl_idx..fl_idx + 4].copy_from_slice(&((MAX_FOOTER_BYTES as u32) + 1).to_le_bytes());
    assert!(matches!(
        read_footer(&huge),
        Err(SegmentError::LimitExceeded {
            what: "footer_bytes",
            ..
        })
    ));

    let mut tiny = seg.clone();
    tiny[fl_idx..fl_idx + 4].copy_from_slice(&2u32.to_le_bytes());
    assert!(matches!(
        read_footer(&tiny),
        Err(SegmentError::CorruptFooter(_))
    ));

    let mut bad_crc = seg.clone();
    bad_crc[fl_idx - 6] ^= 0x01;
    assert!(matches!(
        read_footer(&bad_crc),
        Err(SegmentError::BadCrc { what: "footer", .. })
    ));

    assert!(matches!(
        read_footer(&wrap_footer_json(b"not json")),
        Err(SegmentError::CorruptFooter(_))
    ));

    // Mismatched inner format_version and overlapping slice offsets.
    let bad_inner_ver = serde_json::to_vec(&SegmentFooter {
        format_version: 2,
        workspace_id: "ws".into(),
        receiver_id: "rx".into(),
        n: 1,
        slices: vec![],
    })
    .unwrap();
    assert_eq!(
        read_footer(&wrap_footer_json(&bad_inner_ver)),
        Err(SegmentError::UnsupportedVersion(2))
    );

    let overlap = serde_json::to_vec(&SegmentFooter {
        format_version: FORMAT_VERSION,
        workspace_id: "ws".into(),
        receiver_id: "rx".into(),
        n: 1,
        slices: vec![
            SliceMeta {
                shard: 0,
                offset: 0,
                length: 10,
                event_count: 1,
                crc: 0,
            },
            SliceMeta {
                shard: 1,
                offset: 5,
                length: 10,
                event_count: 1,
                crc: 0,
            },
        ],
    })
    .unwrap();
    assert!(matches!(
        read_footer(&wrap_footer_json(&overlap)),
        Err(SegmentError::CorruptFooter(_))
    ));
}

#[test]
fn malformed_slice_paths_and_zstd_bomb() {
    let (seg, footer) = sample_segment();
    let meta = &footer.slices[0];
    let bytes = &seg[meta.offset as usize..meta.offset as usize + meta.length as usize];

    assert!(matches!(
        decode_slice(&bytes[..bytes.len() - 1], meta),
        Err(SegmentError::SliceLengthMismatch { .. })
    ));

    let mut flipped = bytes.to_vec();
    flipped[0] ^= 0x80;
    assert!(matches!(
        decode_slice(&flipped, meta),
        Err(SegmentError::BadCrc { what: "slice", .. })
    ));

    let mut over = meta.clone();
    over.event_count = (MAX_EVENTS_PER_SLICE as u32) + 1;
    assert!(matches!(
        decode_slice(bytes, &over),
        Err(SegmentError::LimitExceeded {
            what: "events_per_slice",
            ..
        })
    ));

    let bogus = b"not zstd";
    let bogus_meta = SliceMeta {
        shard: 0,
        offset: 0,
        length: bogus.len() as u32,
        event_count: 1,
        crc: crc32c::crc32c(bogus),
    };
    assert!(matches!(
        decode_slice(bogus, &bogus_meta),
        Err(SegmentError::Decompression(_))
    ));

    // Zstd bomb: 2 MiB of zeros claiming 1 event exceeds single-event uncompressed cap.
    let (bomb_z, bomb_meta) = compress_slice(&vec![0u8; 2 * 1024 * 1024], 1);
    assert!(matches!(
        decode_slice(&bomb_z, &bomb_meta),
        Err(SegmentError::LimitExceeded {
            what: "slice_uncompressed_bytes",
            ..
        })
    ));

    // Duplicate ordinal, invalid UTF-8 source_id, and trailing bytes.
    let mut dup = encode_raw_rec(7, 1, b"s", b"");
    dup.extend_from_slice(&encode_raw_rec(7, 2, b"s", b""));
    let (z, m) = compress_slice(&dup, 2);
    assert_eq!(
        decode_slice(&z, &m),
        Err(SegmentError::DuplicateEventOrdinal(7))
    );

    let (z, m) = compress_slice(&encode_raw_rec(1, 1, &[0xff, 0xfe], b""), 1);
    assert_eq!(decode_slice(&z, &m), Err(SegmentError::InvalidUtf8));

    let mut trail = encode_raw_rec(1, 1, b"s", b"");
    trail.push(0x42);
    let (z, m) = compress_slice(&trail, 1);
    assert!(matches!(
        decode_slice(&z, &m),
        Err(SegmentError::CorruptRecord(_))
    ));
}

#[test]
fn writer_bounds_exact_and_over() {
    assert!(matches!(
        SegmentWriter::new("", "rx", 1),
        Err(SegmentError::InvalidIdentifier {
            field: "workspace_id",
            ..
        })
    ));
    assert!(matches!(
        SegmentWriter::new("ws", "", 1),
        Err(SegmentError::InvalidIdentifier {
            field: "receiver_id",
            ..
        })
    ));

    let mut w = SegmentWriter::new("ws", "rx", 1).unwrap();
    assert_eq!(
        w.push(0, 10, "s", &vec![b'x'; MAX_PAYLOAD_BYTES]).unwrap(),
        0
    );
    assert!(matches!(
        w.push(0, 11, "s", &vec![b'x'; MAX_PAYLOAD_BYTES + 1]),
        Err(SegmentError::LimitExceeded {
            what: "payload",
            ..
        })
    ));

    assert_eq!(
        w.push(0, 12, &"a".repeat(MAX_SOURCE_ID_BYTES), b"ok")
            .unwrap(),
        1
    );
    assert!(matches!(
        w.push(0, 13, &"a".repeat(MAX_SOURCE_ID_BYTES + 1), b"ok"),
        Err(SegmentError::LimitExceeded {
            what: "source_id",
            ..
        })
    ));

    for shard in 1..MAX_SLICES_PER_SEGMENT as u32 {
        w.push(shard, 100, "s", b"p").unwrap();
    }
    assert!(matches!(
        w.push(MAX_SLICES_PER_SEGMENT as u32, 101, "s", b"p"),
        Err(SegmentError::LimitExceeded { what: "slices", .. })
    ));
}

proptest! {
    #![proptest_config(ProptestConfig::with_cases(48))]
    #[test]
    fn prop_segment_round_trip(
        records in prop::collection::vec(
            (0u32..8, any::<i64>(), "[a-z0-9_-]{0,24}", prop::collection::vec(any::<u8>(), 0..256)),
            0..40,
        )
    ) {
        let mut w = SegmentWriter::new("ws_prop", "rx_prop", 7).unwrap();
        let mut by_shard: std::collections::BTreeMap<u32, Vec<Event>> = std::collections::BTreeMap::new();
        for (shard, received_at, source_id, payload) in records {
            let ordinal = w.push(shard, received_at, &source_id, &payload).unwrap();
            by_shard.entry(shard).or_default().push(Event { event_ordinal: ordinal, received_at, source_id, payload });
        }
        let (seg, footer) = w.finish().unwrap();
        prop_assert_eq!(read_footer(&seg).unwrap(), footer.clone());
        for slice in &footer.slices {
            let r = slice.byte_range().unwrap();
            let decoded = decode_slice(&seg[r.start as usize..=r.end as usize], slice).unwrap();
            prop_assert_eq!(&decoded, &by_shard[&slice.shard]);
        }
    }
}
