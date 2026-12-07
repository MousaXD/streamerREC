//! Independent synthetic wire vectors. The bytes were constructed from numeric
//! protobuf tags with a standalone varint encoder, not Prost, the production
//! Writer, or the event fixture generator. Expectations below are literals.
//! These are wire-contract tests, not Node/provider parity or captured traffic.
use serde_json::{json, Value};
use ttl_live_events::{
    decode_batch, decode_batch_with_mode, decode_event_envelope, DecodeMode, JsonMode, LiveEvent,
    NormalizationStatus, SocialKind,
};

fn bytes(hex: &str) -> Vec<u8> {
    assert!(hex.len().is_multiple_of(2));
    hex.as_bytes()
        .chunks_exact(2)
        .map(|pair| u8::from_str_radix(std::str::from_utf8(pair).unwrap(), 16).unwrap())
        .collect()
}

// Chat fields: common(1).create_time(4), user(2), content(3) repeated,
// inline emotes(13) including an empty entry, unknown scalar(999).
// The emote's first URL has no explicit authority; the second is safe.
const CHAT: &str = concat!(
    "0a09208280808080808010",
    "122b0881808080808080101a0746697874757265b2020766697874757265",
    "f2020c666978747572652d75736572",
    "1a036f6c641a06c3a9205b785d",
    "6a3b080012370a0331303112290a0c68747470733a2f2f2f626164",
    "0a1968747470733a2f2f6578616d706c652e696e76616c69642f6528614203323032",
    "6a00b83e07",
);
const SOCIAL: &str = "2003302a400270ffffffffffffffffff01";
const GIFT: &str = "102a28feffffffffffffffff0130034801588180808080808010";
const LIKE: &str = "1005188380808080808010";
// One outer batch: chat, malformed chat, future method, like. Duplicate
// cursor and need_ack fields exercise protobuf last-value-wins semantics.
const BATCH: &str = concat!(
    "12036f6c64",
    "0aa9010a1257656263617374436861744d657373616765128701",
    "0a09208280808080808010122b0881808080808080101a0746697874757265",
    "b2020766697874757265f2020c666978747572652d757365721a036f6c641a06c3a9205b785d",
    "6a3b080012370a0331303112290a0c68747470733a2f2f2f6261640a1968747470733a2f2f",
    "6578616d706c652e696e76616c69642f65286142033230326a00b83e07",
    "1881808080808080103001",
    "0a200a1257656263617374436861744d6573736167651201ff188280808080808010",
    "0a230a14576562636173744675747572654d6573736167651202082a188380808080808010",
    "0a2a0a12576562636173744c696b654d657373616765120b1005188380808080808010",
    "188480808080808010",
    "120e666978747572652d637572736f722a0b666978747572652d65787440904e48014800",
    "52187773733a2f2f6578616d706c652e696e76616c69642f7773",
);

fn chat_expected() -> Value {
    json!({
        "type": "chat",
        "user": {
            "id": "9007199254740993",
            "nickname": "Fixture",
            "unique_id": "fixture",
            "sec_uid": "fixture-user",
            "avatar_url": null
        },
        "comment": "é [x]",
        "emotes": [{
            "id": "101",
            "imageUrl": "https://example.invalid/e",
            "index": "0",
            "emoteType": "97",
            "packageId": "202"
        }]
    })
}

#[test]
fn literal_chat_preserves_public_json_and_wire_diagnostics() {
    let payload = bytes(CHAT);
    let event = decode_event_envelope("WebcastChatMessage", 9_007_199_254_740_993, true, &payload);
    assert_eq!(event.normalization_status, NormalizationStatus::Normalized);
    let normalized: Value =
        serde_json::from_str(&event.to_json(JsonMode::Normalized).unwrap()).unwrap();
    assert_eq!(normalized, chat_expected());
    let full: Value = serde_json::from_str(&event.to_json(JsonMode::Full).unwrap()).unwrap();
    assert_eq!(full["messageId"], "9007199254740993");
    assert_eq!(full["timestamp"], "9007199254740994");
    assert_eq!(full["history"], true);
    assert_eq!(full["normalized"], chat_expected());
    assert_eq!(full["data"]["content"], json!(["old", "é [x]"]));
    assert_eq!(event.raw_payload(), payload);
    assert_eq!(event.wire_emote_entries(), Some((2, true)));
    let diagnostics = event.diagnostics();
    assert!(diagnostics
        .unknown_fields
        .iter()
        .any(|field| field.path == [999]));
    assert!(diagnostics
        .unknown_enums
        .iter()
        .any(|field| field.path == [13, 2, 5] && field.number == 97));
}

#[test]
fn literal_signed_counts_and_social_action_keep_their_contract() {
    let social = decode_event_envelope("WebcastSocialMessage", 1, false, &bytes(SOCIAL));
    let LiveEvent::Social(ref event) = social.event else {
        panic!("expected social event");
    };
    assert_eq!(event.kind(), SocialKind::Share);
    assert_eq!(
        (
            event.action,
            event.follow_count,
            event.share_count,
            event.target_user_id
        ),
        (3, 42, 2, -1)
    );
    let public: Value =
        serde_json::from_str(&social.to_json(JsonMode::Normalized).unwrap()).unwrap();
    assert_eq!(public["target_user_id"], "-1");
    let gift = decode_event_envelope("WebcastGiftMessage", 2, false, &bytes(GIFT));
    let public: Value = serde_json::from_str(&gift.to_json(JsonMode::Normalized).unwrap()).unwrap();
    assert_eq!(public["type"], "gift");
    assert_eq!(public["gift_id"], "42");
    assert_eq!(public["repeat_count"], "0"); // wire int32 -2 clamps, not unsigned wrap
    assert_eq!(public["combo_count"], "3");
    assert_eq!(public["group_id"], "9007199254740993");
    assert_eq!(public["repeat_end"], true);
    assert_eq!(public["gift_name"], "");
    assert_eq!(public["diamond_count"], "0");
    assert!(public["gift_image_url"].is_null());
    assert!(gift.diagnostics().absent_fields.contains(&"gift"));
}

#[test]
fn literal_batch_modes_preserve_metadata_and_isolate_malformed_events() {
    let payload = bytes(BATCH);
    let expected_methods = [
        "WebcastChatMessage",
        "WebcastChatMessage",
        "WebcastFutureMessage",
        "WebcastLikeMessage",
    ];
    let expected_payloads = [bytes(CHAT), vec![255], vec![8, 42], bytes(LIKE)];
    let batch = decode_batch(&payload).unwrap();
    assert_eq!(batch.events.len(), 4);
    assert_eq!(batch.events[0].timestamp(), Some(9_007_199_254_740_994));
    assert_eq!(
        batch.events[1].normalization_status,
        NormalizationStatus::MalformedWire
    );
    assert_eq!(
        batch.events[2].normalization_status,
        NormalizationStatus::UnsupportedMethod
    );
    let last: Value =
        serde_json::from_str(&batch.events[3].to_json(JsonMode::Normalized).unwrap()).unwrap();
    assert_eq!(last["count"], "5");
    assert_eq!(last["total"], "9007199254740995");
    for mode in [
        DecodeMode::Full,
        DecodeMode::Normalized,
        DecodeMode::Schema,
        DecodeMode::Raw,
    ] {
        let batch = decode_batch_with_mode(&payload, mode).unwrap();
        assert_eq!(batch.cursor, "fixture-cursor");
        assert_eq!(batch.internal_ext, "fixture-ext");
        assert_eq!(batch.heartbeat_duration, 10_000);
        assert!(!batch.need_ack);
        assert_eq!(batch.push_server, "wss://example.invalid/ws");
        assert_eq!(batch.events.len(), 4);
        for (index, row) in batch.events.iter().enumerate() {
            assert_eq!(row.method, expected_methods[index]);
            assert_eq!(row.msg_id, 9_007_199_254_740_993 + index as u64);
            assert_eq!(row.is_history, index == 0);
            assert_eq!(row.timestamp, (index == 0).then_some(9_007_199_254_740_994));
            if matches!(mode, DecodeMode::Full | DecodeMode::Raw) {
                assert_eq!(row.payload.as_ref().unwrap(), &expected_payloads[index]);
            } else {
                assert!(row.payload.is_none());
            }
            if matches!(mode, DecodeMode::Full | DecodeMode::Normalized) {
                match (index, row.event.as_ref().unwrap()) {
                    (0, LiveEvent::Chat(event)) => {
                        assert_eq!(event.comment, "é [x]");
                        assert_eq!(event.user.id, 9_007_199_254_740_993);
                        assert_eq!(event.emotes.len(), 1);
                    }
                    (1 | 2, LiveEvent::Unknown { method, payload }) => {
                        assert_eq!(method, expected_methods[index]);
                        assert_eq!(payload, &expected_payloads[index]);
                    }
                    (3, LiveEvent::Like(event)) => {
                        assert_eq!((event.count, event.total), (5, 9_007_199_254_740_995));
                    }
                    _ => panic!("unexpected normalized event at {index}"),
                }
            } else {
                assert!(row.event.is_none());
            }
            assert_eq!(
                row.schema.is_some(),
                matches!(mode, DecodeMode::Full | DecodeMode::Schema)
            );
        }
    }
}
