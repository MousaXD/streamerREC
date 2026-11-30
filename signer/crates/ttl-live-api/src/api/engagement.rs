//! Minimal public-room engagement stream. Credentials and raw messages never leave the broker.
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
use ttl_live_events::{decode_batch_with_mode, DecodeMode, LiveEvent};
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
}

fn counts(payload: &[u8], room: u64) -> Result<Vec<Count>, ()> {
    if payload.len() > 1024 * 1024 {
        return Err(());
    }
    let batch = decode_batch_with_mode(payload, DecodeMode::Full).map_err(|_| ())?;
    let mut result = Vec::new();
    for row in batch.events {
        if row.is_history || row.truncated {
            continue;
        }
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
        let Some(msg) = common.number("msg_id").filter(|id| *id > 0) else {
            continue;
        };
        if row.msg_id != 0 && msg != row.msg_id {
            continue;
        }
        let Some(timestamp) = common.number("create_time").filter(|time| *time > 0) else {
            continue;
        };
        let (metric, count, group_id) = match row.event {
            Some(LiveEvent::Like(like)) => ("likes", like.count, None),
            Some(LiveEvent::Chat(_)) => ("comments", 1, None),
            Some(LiveEvent::Gift(gift))
                if gift.repeat_end && gift.repeat_count > 0 && gift.group_id > 0 =>
            {
                ("gifts", gift.repeat_count, Some(gift.group_id.to_string()))
            }
            Some(LiveEvent::Social(social)) if social.action == 1 => ("follows", 1, None),
            Some(LiveEvent::Social(social)) if social.action == 3 => ("shares", 1, None),
            _ => continue,
        };
        if count == 0 || count > 1_000_000_000 {
            continue;
        }
        result.push(Count {
            room_id: room.to_string(),
            msg_id: msg.to_string(),
            timestamp,
            metric,
            count,
            group_id,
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
) -> Option<(Vec<u8>, Attempt)> {
    let encoded = match outcome {
        Ok(Some(Ok(message))) => {
            counts(&message.payload, room).and_then(|batch| encode_counts(&batch))
        }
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
    fn synthetic_engagement_ndjson_contract() {
        use std::io::Write;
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
            let mut out = std::fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(std::path::PathBuf::from(root).join("engagement.ndjson"))
                .unwrap();
            out.write_all(&fixture).unwrap();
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
            let (_, mut attempt) = checked_batch(initial, 123, gate.begin().unwrap()).unwrap();
            attempt.mark_established();
            assert!(checked_batch(outcome, 123, attempt).is_none());
            assert!(gate.is_blocked());
            assert_eq!(
                std::fs::read(dir.join("runtime-blocked")).unwrap(),
                b"runtime-blocked-v1:uncertain\n"
            );
        }
    }
}
