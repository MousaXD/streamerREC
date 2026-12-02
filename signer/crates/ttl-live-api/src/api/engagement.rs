//! Public-room engagement stream. Credentials and raw messages never leave the broker.
use super::connect::error_response;
use crate::startup_guard::{AdmissionError, Attempt, BlockReason, RuntimeGate};
use crate::{normalize_unique_id, ApiError, ConnectService, ConnectStatus};
use axum::{
    body::{to_bytes, Body},
    extract::State,
    http::{header, HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    Extension,
};
use serde::{Deserialize, Serialize};
use std::{sync::Arc, time::Duration};
use ttl_live_events::{decode_batch_with_mode, DecodeMode, LiveEvent, NormalizationStatus};
use ttl_live_ws::{ConnectConfig, LiveConnection, LiveMessage, WsError};
use ttl_sign_core::CookieJar;

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Input {
    unique_id: String,
    room_id: String,
}
#[derive(Serialize, Debug, PartialEq, Eq)]
struct Count {
    room_id: String,
    msg_id: String,
    timestamp: u64,
    metric: &'static str,
    count: u64,
    group_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    comment_text: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    total_likes: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    gift_kind: Option<&'static str>,
}

#[cfg(test)]
fn counts(payload: &[u8], room: u64) -> Result<Vec<Count>, ()> {
    counts_with_details(payload, room, false)
}

/// The canonical gift decoder has already validated the complete message.
/// Its diagnostic view may truncate nested display artwork/text; recover only
/// the three required common scalars without inspecting presentation fields.
/// Reject missing, duplicate, non-varint or nonpositive identity fields.
fn gift_common_identity(payload: &[u8]) -> Option<(u64, u64, u64)> {
    use ttl_sign_core::proto::{Reader, WireValue};
    let mut outer = Reader::new(payload);
    let mut common = None;
    while let Some(field) = outer.next_field() {
        let (number, value) = field.ok()?;
        if number == 1 {
            let WireValue::Bytes(bytes) = value else {
                return None;
            };
            if common.replace(bytes).is_some() {
                return None;
            }
        }
    }
    let mut reader = Reader::new(common?);
    let mut identity = [None; 3];
    while let Some(field) = reader.next_field() {
        let (number, value) = field.ok()?;
        if (2..=4).contains(&number) {
            let WireValue::Varint(value) = value else {
                return None;
            };
            if value == 0
                || value > i64::MAX as u64
                || identity[(number - 2) as usize].replace(value).is_some()
            {
                return None;
            }
        }
    }
    Some((identity[1]?, identity[0]?, identity[2]?))
}

/// Standalone gifts require explicit, unambiguous non-streak metadata.
/// Read only the typed gift detail block, not its nested presentation tree.
fn standalone_gift(payload: &[u8]) -> bool {
    use ttl_sign_core::proto::{Reader, WireValue};
    fn detail(payload: &[u8]) -> Option<bool> {
        let mut block = None;
        let mut outer = Reader::new(payload);
        while let Some(field) = outer.next_field() {
            let (number, value) = field.ok()?;
            if number == 15 {
                let WireValue::Bytes(bytes) = value else {
                    return None;
                };
                if block.replace(bytes).is_some() {
                    return None;
                }
            }
        }
        let mut reader = Reader::new(block?);
        let (mut kind, mut combo) = (None, None);
        while let Some(field) = reader.next_field() {
            let (number, value) = field.ok()?;
            let slot = match number {
                10 => &mut combo,
                11 => &mut kind,
                _ => continue,
            };
            let WireValue::Varint(value) = value else {
                return None;
            };
            if slot.replace(value).is_some() {
                return None;
            }
        }
        Some(
            kind.is_some_and(|value| (2..=i32::MAX as u64).contains(&value))
                && combo.unwrap_or(0) == 0,
        )
    }
    detail(payload) == Some(true)
}

fn counts_with_details(payload: &[u8], room: u64, details: bool) -> Result<Vec<Count>, ()> {
    if payload.len() > 1024 * 1024 {
        return Err(());
    }
    let batch = decode_batch_with_mode(payload, DecodeMode::Full).map_err(|_| ())?;
    let mut result = Vec::new();
    for row in batch.events {
        if row.is_history {
            continue;
        }
        let (actual, msg, timestamp) = if row.truncated {
            // Only a fully normalized gift can use this narrow path. A
            // malformed/oversize/over-budget canonical event still fails closed.
            if row.normalization_status != NormalizationStatus::Normalized
                || !matches!(&row.event, Some(LiveEvent::Gift(_)))
            {
                continue;
            }
            let Some(identity) = row.payload.as_deref().and_then(gift_common_identity) else {
                continue;
            };
            identity
        } else {
            let Some(common) = row
                .schema
                .as_ref()
                .and_then(|schema| schema.message("common"))
            else {
                continue;
            };
            if common.truncated || common.warning {
                continue;
            }
            let Some(actual) = common.number("room_id") else {
                continue;
            };
            if actual != room {
                return Err(());
            }
            let (Some(msg), Some(timestamp)) = (
                common.number("msg_id").filter(|id| *id > 0),
                common.number("create_time").filter(|time| *time > 0),
            ) else {
                continue;
            };
            (actual, msg, timestamp)
        };
        if actual != room {
            return Err(());
        }
        if row.msg_id != 0 && msg != row.msg_id {
            continue;
        }
        let mut comment_text = None;
        let mut total_likes = None;
        let mut gift_kind = None;
        let (metric, count, group_id) = match row.event {
            Some(LiveEvent::Like(like)) => {
                if details {
                    // Require a positive, explicitly present wire value; a
                    // default protobuf zero is not evidence of a measurement.
                    total_likes = row
                        .schema
                        .as_ref()
                        .and_then(|s| s.number("total"))
                        .filter(|v| *v > 0 && *v <= 1_000_000_000_000 && *v == like.total);
                }
                ("likes", like.count, None)
            }
            Some(LiveEvent::Chat(chat)) => {
                if details
                    && row
                        .schema
                        .as_ref()
                        .and_then(|s| s.boolean("visible_to_sender"))
                        != Some(true)
                    && !chat.comment.trim().is_empty()
                    && chat.comment.chars().count() <= 1000
                    && !chat
                        .comment
                        .chars()
                        .any(|c| (c < ' ' && c != '\n' && c != '\t') || c == '\u{7f}')
                {
                    comment_text = Some(chat.comment);
                }
                ("comments", 1, None)
            }
            Some(LiveEvent::Gift(gift))
                if gift.repeat_end && gift.repeat_count > 0 && gift.group_id > 0 =>
            {
                ("gifts", gift.repeat_count, Some(gift.group_id.to_string()))
            }
            Some(LiveEvent::Gift(gift))
                if details
                    && gift.gift_id > 0
                    && gift.group_id == 0
                    && gift.repeat_count == 1
                    && !gift.repeat_end
                    && row.payload.as_deref().is_some_and(standalone_gift) =>
            {
                gift_kind = Some("standalone");
                ("gifts", 1, None)
            }
            Some(LiveEvent::RoomUser(gauge)) if details => {
                // Preserve the explicit wire measurement, without claiming
                // its semantics are verified against concurrent viewer UI.
                // A protobuf default zero is not a measurement.
                let Some(total) = row
                    .schema
                    .as_ref()
                    .and_then(|s| s.number("total"))
                    .filter(|v| *v == gauge.total && *v <= 1_000_000_000)
                else {
                    continue;
                };
                ("room_user_total", total, None)
            }
            Some(LiveEvent::Social(social)) if social.action == 1 => ("follows", 1, None),
            Some(LiveEvent::Social(social)) if social.action == 3 => ("shares", 1, None),
            _ => continue,
        };
        if (count == 0 && metric != "room_user_total") || count > 1_000_000_000 {
            continue;
        }
        result.push(Count {
            room_id: room.to_string(),
            msg_id: msg.to_string(),
            timestamp,
            metric,
            count,
            group_id,
            comment_text,
            total_likes,
            gift_kind,
        });
    }
    Ok(result)
}

fn encode_counts(batch: &[Count]) -> Result<Vec<u8>, ()> {
    let mut json = serde_json::to_vec(batch).map_err(|_| ())?;
    if json.len() > 1024 * 1024 {
        return Err(());
    }
    json.push(b'\n');
    Ok(json)
}

/// A provider close, timeout, or invalid batch is terminal even when the
/// downstream HTTP headers have already been committed.
fn checked_batch(
    outcome: Result<Option<Result<LiveMessage, WsError>>, tokio::time::error::Elapsed>,
    room: u64,
    attempt: Attempt,
    details: bool,
) -> Option<(Vec<u8>, Attempt)> {
    let encoded = match outcome {
        Ok(Some(Ok(message))) => counts_with_details(&message.payload, room, details)
            .and_then(|batch| encode_counts(&batch)),
        _ => Err(()),
    };
    match encoded {
        Ok(bytes) => Some((bytes, attempt)),
        Err(()) => {
            attempt.block(BlockReason::Uncertain);
            None
        }
    }
}

fn blocked() -> Response {
    // A local block does not assert that the provider itself refused.
    StatusCode::FORBIDDEN.into_response()
}

fn handshake_block_reason(error: &ttl_live_ws::WsError) -> BlockReason {
    match error {
        ttl_live_ws::WsError::Blocked200(_)
        | ttl_live_ws::WsError::HttpStatus(401 | 403 | 407 | 412 | 429) => {
            BlockReason::ExplicitRefusal
        }
        _ => BlockReason::Uncertain,
    }
}

pub async fn engagement(
    State(service): State<Arc<ConnectService>>,
    Extension(gate): Extension<Arc<RuntimeGate>>,
    headers: HeaderMap,
    body: Body,
) -> Response {
    if gate.is_blocked() {
        return blocked();
    }
    // The event endpoint is opt-in and may never dial outside the configured proxy.
    let configured_proxy = std::env::var("TTL_EVENT_PROXY").ok();
    if crate::proxy_policy::require_egress(configured_proxy.as_deref()).is_err() {
        return StatusCode::SERVICE_UNAVAILABLE.into_response();
    }
    engagement_with_policy(service, gate, headers, body).await
}

async fn engagement_with_policy(
    service: Arc<ConnectService>,
    gate: Arc<RuntimeGate>,
    headers: HeaderMap,
    body: Body,
) -> Response {
    let rid = service.next_request_id();
    if gate.is_blocked() {
        return blocked();
    }
    let proxy = crate::proxy_policy::EGRESS_AUTHORITY;
    // Do not allow anonymous callers, even with the broker bound to loopback.
    if service.config.api_keys.is_empty() {
        return error_response(ApiError::AuthenticationRequired, rid);
    }
    let customer = match service.authenticate(headers.get(header::AUTHORIZATION)) {
        Ok(customer) => customer,
        Err(error) => return error_response(error, rid),
    };
    let details = match headers.get("x-streamrec-event-schema") {
        None => false,
        Some(value) if value.as_bytes() == b"2" => true,
        Some(_) => return StatusCode::BAD_REQUEST.into_response(),
    };
    let input = match to_bytes(body, 1024)
        .await
        .ok()
        .and_then(|b| serde_json::from_slice::<Input>(&b).ok())
    {
        Some(input) => input,
        None => return StatusCode::BAD_REQUEST.into_response(),
    };
    let handle = match normalize_unique_id(&input.unique_id) {
        Ok(v) => v,
        Err(e) => return error_response(e, rid),
    };
    let room = match input.room_id.parse::<u64>() {
        Ok(v) if v > 0 && v.to_string() == input.room_id => v,
        _ => return StatusCode::BAD_REQUEST.into_response(),
    };
    if let Err(error) = service.check_rate_limit(&customer, &handle).await {
        return error_response(error, rid);
    }
    let lease = match service.relay_limits.acquire(&customer) {
        Ok(v) => v,
        Err(e) => return error_response(e, rid),
    };
    let request_slot = match service.try_request_slot() {
        Ok(v) => v,
        Err(e) => return error_response(e, rid),
    };
    // This guard spans discovery, signing, handshake, and the entire response
    // stream. No concurrent provider operation can race a refusal.
    let attempt = match gate.begin() {
        Ok(attempt) => attempt,
        Err(AdmissionError::Blocked) => return blocked(),
        Err(AdmissionError::Busy) => return StatusCode::TOO_MANY_REQUESTS.into_response(),
    };
    let ticket = match service.connect(&handle, &customer, rid).await {
        Ok(v) => v,
        // Upstream 429 is classified as TikTokRefused. RateLimited here
        // denotes only a local capacity limit, not an upstream refusal.
        Err(e @ (ApiError::UserNotFound | ApiError::RateLimited { .. })) => {
            attempt.finish_benign();
            return error_response(e, rid);
        }
        Err(e) => {
            let reason = if matches!(e, ApiError::TikTokRefused(_)) {
                BlockReason::ExplicitRefusal
            } else {
                BlockReason::Uncertain
            };
            attempt.block(reason);
            return blocked();
        }
    };
    if ticket.status != ConnectStatus::Live
        || ticket.room_id.as_deref() != Some(input.room_id.as_str())
    {
        attempt.finish_benign();
        return StatusCode::CONFLICT.into_response();
    }
    let Some(desc) = ticket.connection else {
        attempt.block(BlockReason::Uncertain);
        return blocked();
    };
    let cookies = CookieJar::parse(&desc.cookies);
    let mut connection = match tokio::time::timeout(
        Duration::from_secs(15),
        LiveConnection::open_uri_through_proxy(
            &desc.url,
            &cookies,
            &desc.user_agent,
            &ConnectConfig::default(),
            proxy,
        ),
    )
    .await
    {
        Ok(Ok(connection)) => connection,
        Ok(Err(error)) => {
            attempt.block(handshake_block_reason(&error));
            return blocked();
        }
        Err(_) => {
            attempt.block(BlockReason::Uncertain);
            return blocked();
        }
    };
    drop(request_slot);
    // Confirm the first batch before opening the HTTP response. All raw payloads are dropped.
    let Some((first, mut attempt)) = checked_batch(
        tokio::time::timeout(Duration::from_secs(30), connection.next_message()).await,
        room,
        attempt,
        details,
    ) else {
        return blocked();
    };
    attempt.mark_established();
    let stream = futures_util::stream::unfold(
        (connection, lease, attempt, Some(first)),
        move |(mut conn, lease, attempt, first)| async move {
            let (json, attempt) = if let Some(first) = first {
                (first, attempt)
            } else {
                checked_batch(
                    tokio::time::timeout(Duration::from_secs(45), conn.next_message()).await,
                    room,
                    attempt,
                    details,
                )?
            };
            Some((
                Ok::<_, std::convert::Infallible>(json),
                (conn, lease, attempt, None),
            ))
        },
    );
    let mut response = Body::from_stream(stream).into_response();
    response.headers_mut().insert(
        header::CONTENT_TYPE,
        "application/x-ndjson".parse().unwrap(),
    );
    response
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::service::{
        ConnectionSigner, ResolveFailure, RoomResolver, ServiceFuture, SignFailure,
        SignedConnection,
    };
    use crate::{AppConfig, RoomResolution};
    use std::sync::atomic::{AtomicUsize, Ordering};
    use ttl_sign_core::proto::Writer;

    struct FixtureResolver {
        calls: AtomicUsize,
        failure: Option<ResolveFailure>,
    }

    impl RoomResolver for FixtureResolver {
        fn resolve(&self, _: String) -> ServiceFuture<'_, Result<RoomResolution, ResolveFailure>> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            let result = match &self.failure {
                Some(error) => Err(error.clone()),
                None => Ok(RoomResolution::Live {
                    room_id: "123".into(),
                    status: 2,
                    nickname: String::new(),
                }),
            };
            Box::pin(async move { result })
        }
    }

    struct RefusingSigner {
        calls: AtomicUsize,
    }

    impl ConnectionSigner for RefusingSigner {
        fn sign_room(&self, _: String) -> ServiceFuture<'_, Result<SignedConnection, SignFailure>> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            Box::pin(async { Err(SignFailure::Refused("synthetic".into())) })
        }
        fn ready(&self) -> bool {
            true
        }
        fn identity(&self) -> ttl_sign_core::ClientIdentity {
            ttl_sign_core::ClientIdentity::new("fixture")
        }
    }

    fn test_gate(name: &str) -> (std::path::PathBuf, Arc<RuntimeGate>) {
        let dir = std::path::PathBuf::from(std::env::var_os("SIGNER_POLICY_FIXTURES").unwrap())
            .canonicalize()
            .unwrap()
            .join(name);
        std::fs::create_dir(&dir).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700)).unwrap();
        }
        std::fs::write(
            dir.join("startup-permit"),
            b"streamrec-isolated-startup-v1\n",
        )
        .unwrap();
        let gate = RuntimeGate::start(&dir).unwrap();
        (dir, gate)
    }

    #[tokio::test]
    async fn refusal_in_discovery_or_signing_blocks_every_customer_and_room() {
        let cases = [
            (
                "discovery-http",
                Some(ResolveFailure::Status {
                    status: 429,
                    message: "fixture".into(),
                }),
                0,
            ),
            (
                "discovery-envelope",
                Some(ResolveFailure::Refused("fixture".into())),
                0,
            ),
            ("signing-refusal", None, 1),
        ];
        for (name, failure, sign_calls) in cases {
            let (dir, gate) = test_gate(name);
            let resolver = Arc::new(FixtureResolver {
                calls: AtomicUsize::new(0),
                failure,
            });
            let signer = Arc::new(RefusingSigner {
                calls: AtomicUsize::new(0),
            });
            let config = AppConfig {
                api_keys: [
                    ("fixture-a".into(), "a".into()),
                    ("fixture-b".into(), "b".into()),
                ]
                .into(),
                max_active_relays: 1,
                max_relays_per_customer: 1,
                ..AppConfig::default()
            };
            let service = ConnectService::new(resolver.clone(), signer.clone(), config);
            let mut headers = HeaderMap::new();
            let body = r#"{"uniqueId":"first","roomId":"123"}"#;
            let unauthorized = engagement_with_policy(
                service.clone(),
                gate.clone(),
                headers.clone(),
                Body::from(body),
            )
            .await;
            assert_eq!(unauthorized.status(), StatusCode::UNAUTHORIZED);
            assert!(!gate.is_blocked());
            headers.insert(header::AUTHORIZATION, "Bearer fixture-a".parse().unwrap());
            let refused = engagement_with_policy(
                service.clone(),
                gate.clone(),
                headers.clone(),
                Body::from(body),
            )
            .await;
            assert_eq!(refused.status(), StatusCode::FORBIDDEN);
            assert!(gate.is_blocked());
            headers.insert(header::AUTHORIZATION, "Bearer fixture-b".parse().unwrap());
            let refused = engagement_with_policy(
                service.clone(),
                gate.clone(),
                headers,
                Body::from(r#"{"uniqueId":"second","roomId":"456"}"#),
            )
            .await;
            assert_eq!(refused.status(), StatusCode::FORBIDDEN);
            assert_eq!(resolver.calls.load(Ordering::SeqCst), 1);
            assert_eq!(signer.calls.load(Ordering::SeqCst), sign_calls);
            assert_eq!(
                std::fs::read(dir.join("runtime-blocked")).unwrap(),
                b"runtime-blocked-v1:explicit-refusal\n"
            );
        }
    }

    #[tokio::test]
    async fn local_capacity_limit_does_not_block_runtime() {
        for (name, discovery, signing, resolve_calls) in [
            ("local-discovery-capacity", 0, 1, 0),
            ("local-signing-capacity", 1, 0, 1),
        ] {
            let (dir, gate) = test_gate(name);
            let resolver = Arc::new(FixtureResolver {
                calls: AtomicUsize::new(0),
                failure: None,
            });
            let signer = Arc::new(RefusingSigner {
                calls: AtomicUsize::new(0),
            });
            let config = AppConfig {
                api_keys: [("fixture-a".into(), "a".into())].into(),
                max_concurrent_discovery: discovery,
                max_concurrent_signs: signing,
                ..AppConfig::default()
            };
            let service = ConnectService::new(resolver.clone(), signer.clone(), config);
            let mut headers = HeaderMap::new();
            headers.insert(header::AUTHORIZATION, "Bearer fixture-a".parse().unwrap());
            let response = engagement_with_policy(
                service,
                gate.clone(),
                headers,
                Body::from(r#"{"uniqueId":"first","roomId":"123"}"#),
            )
            .await;
            assert_eq!(response.status(), StatusCode::TOO_MANY_REQUESTS);
            assert!(!gate.is_blocked());
            assert!(!dir.join("runtime-blocked").exists());
            assert_eq!(resolver.calls.load(Ordering::SeqCst), resolve_calls);
            assert_eq!(signer.calls.load(Ordering::SeqCst), 0);
            gate.begin().unwrap().finish_benign();
        }
    }
    fn message(room: u64, id: u64, history: bool) -> Vec<u8> {
        let mut common = Writer::new();
        common
            .u64_field(2, id)
            .u64_field(3, room)
            .u64_field(4, 1_800_000_000);
        let mut event = Writer::new();
        event.bytes_field(1, &common.finish());
        let mut msg = Writer::new();
        msg.str_field(1, "WebcastChatMessage")
            .bytes_field(2, &event.finish())
            .u64_field(3, id)
            .bool_field(6, history);
        let mut batch = Writer::new();
        batch.bytes_field(1, &msg.finish());
        batch.finish()
    }

    // Synthetic wire fixture using the pinned WebcastGiftMessage schema:
    // common=1, repeat_count=5, repeat_end=9, group_id=11.
    // No assumptions about standalone gifts or diamond/combo units.
    fn gift(room: u64, id: u64, history: bool, repeat: u64, end: bool, group: u64) -> Vec<u8> {
        let mut common = Writer::new();
        common
            .u64_field(2, id)
            .u64_field(3, room)
            .u64_field(4, 1_800_000_000);
        let mut event = Writer::new();
        event
            .bytes_field(1, &common.finish())
            .u64_field(5, repeat)
            .bool_field(9, end)
            .u64_field(11, group);
        let mut msg = Writer::new();
        msg.str_field(1, "WebcastGiftMessage")
            .bytes_field(2, &event.finish())
            .u64_field(3, id)
            .bool_field(6, history);
        let mut batch = Writer::new();
        batch.bytes_field(1, &msg.finish());
        batch.finish()
    }

    #[test]
    fn only_completed_positive_identified_gift_groups_are_selected() {
        let rows = counts(&gift(123, 456, false, 7, true, 789), 123).unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].metric, "gifts");
        assert_eq!(rows[0].count, 7);
        assert_eq!(rows[0].group_id.as_deref(), Some("789"));
        assert_eq!(rows[0].msg_id, "456");
        for payload in [
            gift(123, 456, false, 7, false, 789),
            gift(123, 456, false, 1, true, 0),
            gift(123, 456, false, 0, true, 789),
            gift(123, 456, false, 1_000_000_001, true, 789),
            gift(123, 456, true, 7, true, 789),
        ] {
            assert!(counts(&payload, 123).unwrap().is_empty());
        }
        assert!(counts(&gift(321, 456, false, 7, true, 789), 123).is_err());
    }
    #[test]
    fn verified_room_only_no_history() {
        let rows = counts(&message(123, 456, false), 123).unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].metric, "comments");
        assert_eq!(rows[0].msg_id, "456");
        assert!(counts(&message(123, 456, true), 123).unwrap().is_empty());
        assert!(counts(&message(321, 456, false), 123).is_err());
    }

    #[test]
    fn standalone_gift_requires_explicit_non_streak_type_and_is_v2_only() {
        fn fixture(kind: u64, combo: bool, group: u64, repeat: u64) -> Vec<u8> {
            let mut common = Writer::new();
            common
                .u64_field(2, 456)
                .u64_field(3, 123)
                .u64_field(4, 1_800_000_000);
            let mut detail = Writer::new();
            detail.u64_field(11, kind).bool_field(10, combo);
            let mut gift = Writer::new();
            gift.bytes_field(1, &common.finish())
                .u64_field(2, 789)
                .u64_field(5, repeat)
                .u64_field(11, group)
                .bytes_field(15, &detail.finish());
            let mut msg = Writer::new();
            msg.str_field(1, "WebcastGiftMessage")
                .bytes_field(2, &gift.finish())
                .u64_field(3, 456);
            let mut batch = Writer::new();
            batch.bytes_field(1, &msg.finish());
            batch.finish()
        }
        let payload = fixture(2, false, 0, 1);
        assert!(counts(&payload, 123).unwrap().is_empty());
        let rows = counts_with_details(&payload, 123, true).unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].gift_kind, Some("standalone"));
        assert_eq!(rows[0].count, 1);
        assert_eq!(rows[0].group_id, None);
        for payload in [
            fixture(0, false, 0, 1),
            fixture(1, false, 0, 1),
            fixture(2, true, 0, 1),
            fixture(2, false, 99, 1),
            fixture(2, false, 0, 2),
        ] {
            assert!(counts_with_details(&payload, 123, true).unwrap().is_empty());
        }
    }

    #[test]
    fn gift_identity_rejects_missing_duplicate_or_wrong_wire_fields() {
        let mut common = Writer::new();
        common
            .u64_field(2, 456)
            .u64_field(3, 123)
            .u64_field(4, 1_800_000_000);
        let valid = common.finish();
        let wrap = |raw: &[u8]| {
            let mut payload = Writer::new();
            payload.bytes_field(1, raw);
            payload.finish()
        };
        assert_eq!(
            gift_common_identity(&wrap(&valid)),
            Some((123, 456, 1_800_000_000))
        );
        let mut duplicate = valid.clone();
        let mut extra = Writer::new();
        extra.u64_field(3, 321);
        duplicate.extend(extra.finish());
        assert_eq!(gift_common_identity(&wrap(&duplicate)), None);
        let mut wrong = Writer::new();
        wrong
            .u64_field(2, 456)
            .str_field(3, "123")
            .u64_field(4, 1_800_000_000);
        assert_eq!(gift_common_identity(&wrap(&wrong.finish())), None);
        assert_eq!(gift_common_identity(&wrap(&[])), None);
        let mut duplicate_common = wrap(&valid);
        duplicate_common.extend(wrap(&valid));
        assert_eq!(gift_common_identity(&duplicate_common), None);
    }

    /// Independent capture replay: no provider, credentials, or network.
    /// Each numbered .bin contains little-endian length-prefixed decompressed
    /// message batches. Its .json contains the published manifest's aggregate
    /// counts and wire-like pairs. Never print raw event data or room IDs.
    #[test]
    #[ignore = "requires independent offline capture batches"]
    fn independent_capture_replay() {
        use std::collections::BTreeMap;
        use std::io::{Cursor, Read};
        use std::path::PathBuf;
        let root = PathBuf::from(std::env::var_os("SIGNER_REPLAY_DIR").expect("fixture directory"));
        for number in 1..=3 {
            let data = std::fs::read(root.join(format!("{number}.bin"))).unwrap();
            let expected: serde_json::Value = serde_json::from_slice(
                &std::fs::read(root.join(format!("{number}.json"))).unwrap(),
            )
            .unwrap();
            let mut cursor = Cursor::new(&data);
            let mut methods = BTreeMap::<String, u64>::new();
            let mut rooms = BTreeMap::<u64, u64>::new();
            let mut likes = Vec::new();
            let mut gauges = 0;
            let mut viewer_field_matches = 0;
            let mut gift_diagnostics = BTreeMap::<String, u64>::new();
            let mut normalized = BTreeMap::<String, u64>::new();
            let mut batches = Vec::new();
            while (cursor.position() as usize) < data.len() {
                let mut length = [0; 4];
                cursor.read_exact(&mut length).unwrap();
                let length = u32::from_le_bytes(length) as usize;
                assert!(length <= 16 * 1024 * 1024);
                let mut payload = vec![0; length];
                cursor.read_exact(&mut payload).unwrap();
                let batch = decode_batch_with_mode(&payload, DecodeMode::Full).unwrap();
                for row in batch.events {
                    *methods.entry(row.method.clone()).or_default() += 1;
                    if let Some(room) = row
                        .schema
                        .as_ref()
                        .and_then(|s| s.message("common"))
                        .and_then(|c| c.number("room_id"))
                        .filter(|r| *r > 0)
                    {
                        *rooms.entry(room).or_default() += 1;
                    }
                    match row.event {
                        Some(LiveEvent::Like(like)) => {
                            likes.push([like.count, like.total]);
                            *normalized.entry("likes".into()).or_default() += 1;
                        }
                        Some(LiveEvent::Chat(_)) => {
                            *normalized.entry("chat".into()).or_default() += 1;
                        }
                        Some(LiveEvent::Gift(gift)) => {
                            *normalized.entry("gifts".into()).or_default() += 1;
                            let common = row.schema.as_ref().and_then(|s| s.message("common"));
                            let reason = format!(
                                "history={} truncated={} common_warning={} common_truncated={} final={} group={} id_match={}",
                                row.is_history,
                                row.truncated,
                                common.is_some_and(|c| c.warning),
                                common.is_some_and(|c| c.truncated),
                                gift.repeat_end,
                                gift.group_id > 0,
                                common
                                    .and_then(|c| c.number("msg_id"))
                                    .is_some_and(|m| row.msg_id == 0 || m == row.msg_id)
                            );
                            *gift_diagnostics.entry(reason).or_default() += 1;
                        }
                        Some(LiveEvent::RoomUser(gauge)) => {
                            gauges += 1;
                            if row.schema.as_ref().and_then(|s| s.number("total"))
                                == Some(gauge.total)
                            {
                                viewer_field_matches += 1;
                            }
                        }
                        _ => {}
                    }
                }
                batches.push(payload);
            }
            let total: u64 = methods.values().sum();
            assert_eq!(
                Some(total),
                expected["message_count"].as_u64(),
                "capture {number}: message count"
            );
            let expected_methods = expected["message_types"].as_object().unwrap();
            assert_eq!(methods.len(), expected_methods.len());
            for (method, count) in &methods {
                assert_eq!(
                    Some(*count),
                    expected_methods[method].as_u64(),
                    "capture {number}: method {method}"
                );
            }
            let expected_likes: Vec<[u64; 2]> =
                serde_json::from_value(expected["likes"].clone()).unwrap();
            assert_eq!(
                likes.len(),
                expected_likes.len(),
                "capture {number}: like events"
            );
            let mismatches = likes
                .iter()
                .zip(&expected_likes)
                .filter(|(a, b)| a != b)
                .count();
            assert_eq!(mismatches, 0, "capture {number}: wire like pairs");
            let room = *rooms.iter().max_by_key(|(_, count)| *count).unwrap().0;
            let mut rejected_batches = 0;
            let mut accepted = BTreeMap::<&str, u64>::new();
            let mut text_count = 0;
            let mut cumulative_count = 0;
            let mut completed_gift_units = 0;
            for payload in &batches {
                match counts_with_details(payload, room, true) {
                    Ok(rows) => {
                        for row in rows {
                            *accepted.entry(row.metric).or_default() += 1;
                            text_count += usize::from(row.comment_text.is_some());
                            cumulative_count += usize::from(row.total_likes.is_some());
                            if row.metric == "gifts" {
                                completed_gift_units += row.count;
                            }
                        }
                    }
                    Err(()) => rejected_batches += 1,
                }
            }
            println!(
                "capture {number}: batches={} messages={total} normalized={normalized:?} viewer_messages={gauges} explicit_viewer_wire_matches={viewer_field_matches} wire_like_pairs={} accepted_event_rows={accepted:?} text_rows={text_count} cumulative_rows={cumulative_count} completed_gift_units={completed_gift_units} rejected_batches={rejected_batches}",
                batches.len(),
                likes.len()
            );
            println!("capture {number}: gift eligibility diagnostics={gift_diagnostics:?}");
            assert_eq!(rejected_batches, 0);
            // The pinned public fixtures contain 10, 0 and 6 completed
            // identified streaks plus 2, 0 and 5 standalone gifts.
            // Intermediate streak updates remain excluded.
            assert_eq!(
                accepted.get("gifts").copied().unwrap_or(0),
                [12, 0, 11][number - 1]
            );
            assert_eq!(completed_gift_units, [14, 0, 19][number - 1]);
            assert_eq!(
                accepted.get("room_user_total").copied().unwrap_or(0),
                [302, 303, 303][number - 1]
            );
        }
    }

    #[test]
    fn room_user_wire_total_is_opt_in_and_requires_presence() {
        fn fixture(room: u64, total: Option<u64>, history: bool) -> Vec<u8> {
            let mut common = Writer::new();
            common
                .u64_field(2, 456)
                .u64_field(3, room)
                .u64_field(4, 1_800_000_000);
            let mut event = Writer::new();
            event
                .bytes_field(1, &common.finish())
                .u64_field(6, 999)
                .u64_field(7, 12345);
            if let Some(value) = total {
                event.u64_field(3, value);
            }
            let mut payload = event.finish();
            // Writer omits default scalars; test explicit zero on the wire.
            if total == Some(0) {
                payload.extend([0x18, 0]);
            }
            let mut msg = Writer::new();
            msg.str_field(1, "WebcastRoomUserSeqMessage")
                .bytes_field(2, &payload)
                .u64_field(3, 456)
                .bool_field(6, history);
            let mut batch = Writer::new();
            batch.bytes_field(1, &msg.finish());
            batch.finish()
        }
        for value in [0, 42] {
            let payload = fixture(123, Some(value), false);
            assert!(counts(&payload, 123).unwrap().is_empty());
            let rows = counts_with_details(&payload, 123, true).unwrap();
            assert_eq!(rows.len(), 1);
            assert_eq!(rows[0].metric, "room_user_total");
            assert_eq!(rows[0].count, value);
            assert_eq!(rows[0].group_id, None);
        }
        for payload in [
            fixture(123, None, false),
            fixture(123, Some(42), true),
            fixture(123, Some(1_000_000_001), false),
        ] {
            assert!(counts_with_details(&payload, 123, true).unwrap().is_empty());
        }
        assert!(counts_with_details(&fixture(321, Some(42), false), 123, true).is_err());
    }

    #[test]
    fn rich_contract_is_opt_in_and_rejects_sender_only_chat() {
        fn fixture(kind: &str, sender_only: bool) -> Vec<u8> {
            let mut common = Writer::new();
            common
                .u64_field(2, 456)
                .u64_field(3, 123)
                .u64_field(4, 1_800_000_000);
            let mut event = Writer::new();
            event.bytes_field(1, &common.finish());
            if kind == "WebcastChatMessage" {
                event
                    .str_field(3, "fixture comment")
                    .bool_field(4, sender_only);
            } else {
                event.u64_field(2, 7).u64_field(3, 12345);
            }
            let mut msg = Writer::new();
            msg.str_field(1, kind)
                .bytes_field(2, &event.finish())
                .u64_field(3, 456);
            let mut batch = Writer::new();
            batch.bytes_field(1, &msg.finish());
            batch.finish()
        }
        let chat = fixture("WebcastChatMessage", false);
        assert_eq!(counts(&chat, 123).unwrap()[0].comment_text, None);
        assert_eq!(
            counts_with_details(&chat, 123, true).unwrap()[0]
                .comment_text
                .as_deref(),
            Some("fixture comment")
        );
        assert_eq!(
            counts_with_details(&fixture("WebcastChatMessage", true), 123, true).unwrap()[0]
                .comment_text,
            None
        );
        let like = fixture("WebcastLikeMessage", false);
        let rows = counts_with_details(&like, 123, true).unwrap();
        assert_eq!(rows[0].count, 7);
        assert_eq!(rows[0].total_likes, Some(12345));
        assert_eq!(counts(&like, 123).unwrap()[0].total_likes, None);
        assert!(counts_with_details(&chat, 456, true).is_err());
    }

    #[test]
    fn synthetic_engagement_ndjson_contract() {
        use std::io::Write;
        use std::path::PathBuf;
        let payloads = [
            message(123, 456, false),
            gift(123, 457, false, 7, true, 789),
            message(123, 458, true),
        ];
        let mut fixture = Vec::new();
        for payload in payloads {
            fixture.extend(encode_counts(&counts(&payload, 123).unwrap()).unwrap());
        }
        assert_eq!(fixture, concat!(
            "[{\"room_id\":\"123\",\"msg_id\":\"456\",\"timestamp\":1800000000,\"metric\":\"comments\",\"count\":1,\"group_id\":null}]\n",
            "[{\"room_id\":\"123\",\"msg_id\":\"457\",\"timestamp\":1800000000,\"metric\":\"gifts\",\"count\":7,\"group_id\":\"789\"}]\n",
            "[]\n",
        ).as_bytes());
        if let Some(root) = std::env::var_os("SIGNER_CONTRACT_FIXTURES") {
            let root = PathBuf::from(root);
            let write = |name, bytes: &[u8]| {
                std::fs::OpenOptions::new()
                    .write(true)
                    .create_new(true)
                    .open(root.join(name))
                    .unwrap()
                    .write_all(bytes)
                    .unwrap()
            };
            write("engagement.ndjson", &fixture);
            let row = |id: u64, metric, count| Count {
                room_id: "123".into(),
                msg_id: id.to_string(),
                timestamp: 1_800_000_000,
                metric,
                count,
                group_id: None,
                comment_text: None,
                total_likes: None,
                gift_kind: None,
            };
            let details = [
                Count {
                    comment_text: Some("fixture comment".into()),
                    ..row(456, "comments", 1)
                },
                Count {
                    total_likes: Some(12345),
                    ..row(457, "likes", 7)
                },
                Count {
                    gift_kind: Some("standalone"),
                    ..row(458, "gifts", 1)
                },
                Count {
                    group_id: Some("789".into()),
                    ..row(459, "gifts", 7)
                },
                row(460, "room_user_total", 0),
            ];
            write("engagement-v2.ndjson", &encode_counts(&details).unwrap());
        }
    }

    #[test]
    fn handshake_refusal_classification_is_conservative() {
        use ttl_live_ws::WsError;
        for error in [
            WsError::Blocked200(None),
            WsError::HttpStatus(401),
            WsError::HttpStatus(403),
            WsError::HttpStatus(407),
            WsError::HttpStatus(412),
            WsError::HttpStatus(429),
        ] {
            assert_eq!(handshake_block_reason(&error), BlockReason::ExplicitRefusal);
        }
        for error in [
            WsError::HttpStatus(503),
            WsError::Closed("fixture".into()),
            WsError::Decode("fixture".into()),
            WsError::Transport("fixture".into()),
        ] {
            assert_eq!(handshake_block_reason(&error), BlockReason::Uncertain);
        }
    }

    #[tokio::test]
    async fn observed_post_header_failure_blocks_before_eof() {
        let timeout = tokio::time::timeout(
            Duration::ZERO,
            std::future::pending::<Option<Result<LiveMessage, WsError>>>(),
        )
        .await;
        assert!(timeout.is_err());
        let outcomes = [
            ("post-header-eof", Ok(None)),
            (
                "post-header-close",
                Ok(Some(Err(WsError::Closed("fixture".into())))),
            ),
            (
                "post-header-decode",
                Ok(Some(Err(WsError::Decode("fixture".into())))),
            ),
            ("post-header-timeout", timeout),
            (
                "post-header-wrong-room",
                Ok(Some(Ok(LiveMessage {
                    log_id: 1,
                    payload: message(456, 457, false),
                }))),
            ),
            (
                "post-header-oversize",
                Ok(Some(Ok(LiveMessage {
                    log_id: 1,
                    payload: vec![0; 1024 * 1024 + 1],
                }))),
            ),
        ];
        for (name, outcome) in outcomes {
            let (dir, gate) = test_gate(name);
            let initial = Ok(Some(Ok(LiveMessage {
                log_id: 1,
                payload: message(123, 456, false),
            })));
            let (_, mut attempt) =
                checked_batch(initial, 123, gate.begin().unwrap(), false).unwrap();
            attempt.mark_established();
            assert!(checked_batch(outcome, 123, attempt, false).is_none());
            assert!(gate.is_blocked());
            assert_eq!(
                std::fs::read(dir.join("runtime-blocked")).unwrap(),
                b"runtime-blocked-v1:uncertain\n"
            );
        }
    }
}
