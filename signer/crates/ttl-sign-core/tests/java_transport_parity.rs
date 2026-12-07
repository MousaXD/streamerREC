//! Synthetic wire contract with literal protobuf bytes, independent of the encoder.
//! The Java/Node corpus is not part of this source-only checkout.
use ttl_sign_core::proto::PushFrame;

#[test]
fn synthetic_transport_semantics() {
    let incoming = PushFrame::decode(b"\x10\x2a\x3a\x03msg").unwrap();
    assert_eq!(incoming.log_id, 42);
    for (generated, expected) in [
        (
            incoming.ack("fixture-ext"),
            b"\x10\x2a\x32\x02pb\x3a\x03ack\x42\x0bfixture-ext".as_slice(),
        ),
        (
            incoming.ack(""),
            b"\x10\x2a\x32\x02pb\x3a\x03ack\x42\x01-".as_slice(),
        ),
        (
            PushFrame::enter_room(42),
            b"\x32\x02pb\x3a\x0dim_enter_room\x42\x11\x08\x2a\x20\x0c\x2a\x08audience\x4a\x010"
                .as_slice(),
        ),
        (
            PushFrame::heartbeat(42, 0),
            b"\x32\x02pb\x3a\x02hb\x42\x02\x08\x2a".as_slice(),
        ),
    ] {
        assert_eq!(generated.encode(), expected);
        assert_eq!(PushFrame::decode(expected).unwrap(), generated);
    }
}

fn hex(value: &str) -> Vec<u8> {
    value
        .as_bytes()
        .as_chunks::<2>()
        .0
        .iter()
        .map(|pair| u8::from_str_radix(std::str::from_utf8(pair).unwrap(), 16).unwrap())
        .collect()
}
#[test]
#[ignore = "independent Java/Node oracle excluded from the source-only release"]
fn node_oracle_transport_semantics() {
    let root = std::env::var_os("SIGNER_APPROVED_ORACLE_DIR")
        .expect("supply separately reviewed, privacy-safe independent oracle data");
    let fixture: serde_json::Value = serde_json::from_slice(
        &std::fs::read(std::path::Path::new(&root).join("events/transport-parity.json")).unwrap(),
    )
    .unwrap();
    let decode = |key: &str| PushFrame::decode(&hex(fixture[key].as_str().unwrap())).unwrap();
    let incoming = decode("incoming");
    assert_eq!(
        incoming.log_id.to_string(),
        fixture["logId"].as_str().unwrap()
    );
    for (key, generated) in [
        ("ack", incoming.ack("fixture-ext")),
        ("ackEmpty", incoming.ack("")),
        (
            "enter",
            PushFrame::enter_room(fixture["roomId"].as_str().unwrap().parse().unwrap()),
        ),
    ] {
        let expected = decode(key);
        assert_eq!(generated.payload_type, expected.payload_type);
        assert_eq!(generated.payload_encoding, expected.payload_encoding);
        assert_eq!(generated.log_id, expected.log_id);
        assert_eq!(generated.payload, expected.payload);
    }
    // Rust carries a sequence counter; Node/Java omit it (proto3 default zero).
    let expected = decode("heartbeat");
    let generated = PushFrame::heartbeat(fixture["roomId"].as_str().unwrap().parse().unwrap(), 0);
    assert_eq!(generated.payload_type, expected.payload_type);
    assert_eq!(generated.payload, expected.payload);
}
