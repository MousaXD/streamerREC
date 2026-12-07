//! Synthetic action classification contract; no provider corpus is required.
mod support;
use ttl_live_events::social::classify_action;
use ttl_live_events::{LiveEvent, SocialKind};

fn kind_name(kind: SocialKind) -> &'static str {
    match kind {
        SocialKind::Follow => "follow",
        SocialKind::Share => "share",
        SocialKind::Other => "other",
        SocialKind::Unknown => "unknown",
    }
}

fn confidence_name(confidence: ttl_live_events::SocialConfidence) -> &'static str {
    match confidence {
        ttl_live_events::SocialConfidence::Confirmed => "confirmed",
        ttl_live_events::SocialConfidence::Inferred => "inferred",
        ttl_live_events::SocialConfidence::Unknown => "unknown",
    }
}

#[test]
fn classification_table_matches_synthetic_contract() {
    for (action, expected_kind, expected_confidence) in [
        (1, "follow", "confirmed"),
        (3, "share", "confirmed"),
        (0, "unknown", "unknown"),
        (97, "other", "unknown"),
    ] {
        let classification = classify_action(action);
        assert_eq!(
            kind_name(classification.kind),
            expected_kind,
            "kind mismatch for action {action}"
        );
        assert_eq!(
            confidence_name(classification.confidence),
            expected_confidence,
            "confidence mismatch for action {action}"
        );
        assert_eq!(
            classification.raw_action, action,
            "raw action must survive classification"
        );
    }
}

/// The confirmed values are the only ones that may ever be treated as a
/// follow or a share. This is the guard against a future "just fold unknown
/// into share" change.
#[test]
fn only_confirmed_actions_are_classified() {
    for action in [-1i64, 0, 2, 4, 5, 8, 97, 1000, i64::MAX] {
        let classification = classify_action(action);
        assert!(
            matches!(classification.kind, SocialKind::Other | SocialKind::Unknown),
            "action {action} must not be classified as {:?}",
            classification.kind
        );
    }
}

/// A share fixture carrying a cumulative `follow_count` must normalise as a
/// share. This is the end-to-end form of the Android regression.
#[test]
fn share_fixture_with_cumulative_follow_count_is_still_a_share() {
    let payload = support::fixture("share.pb");
    match ttl_live_events::decode_event(ttl_live_events::method::SOCIAL, &payload) {
        LiveEvent::Social(social) => {
            assert!(
                social.follow_count > 0,
                "fixture keeps a cumulative follow count"
            );
            assert_eq!(social.kind(), SocialKind::Share);
        }
        other => panic!("expected a social event, got {other:?}"),
    }
}
