use std::path::PathBuf;
use std::sync::Arc;

use anyhow::{Context, Result};
use tracing::info;
use ttl_live_api::cli::{CliArgs, CliExit, HELP};
use ttl_live_api::identity::bootstrap_guest_identity_with_client;
use ttl_live_api::service::{BackendSigner, DiscoveryResolver};
use ttl_live_api::{api::engagement_router, proxy_policy, AppConfig, ConnectService};
use ttl_live_discovery::{DiscoveryClient, UrlSigner};
use ttl_sign_core::{CookieJar, DevicePreset, LocationPreset, Preset, ScreenPreset};
use ttl_sign_embedded::{EmbeddedSigner, Profile};
use ttl_sign_headless::{HeadlessBackend, HeadlessConfig, TRANSPORT_PRODUCT};

#[tokio::main]
async fn main() -> Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "ttl_live_api=info,ttl_sign_headless=info".into()),
        )
        .init();

    let cli = match CliArgs::parse() {
        Ok(cli) => cli,
        Err(CliExit::Help) => {
            println!("{HELP}");
            return Ok(());
        }
        Err(CliExit::Error(message)) => {
            eprintln!("error: {message}\n\n{HELP}");
            std::process::exit(2);
        }
    };
    // Explicit flags win; anything unset falls back to env, then built-in defaults.
    let config = cli.apply(AppConfig::from_env());
    // Reject absent or malformed policy before any provider I/O.
    let configured_proxy = std::env::var("TTL_EVENT_PROXY").ok();
    proxy_policy::require_egress(configured_proxy.as_deref()).map_err(anyhow::Error::msg)?;
    if config.api_keys.is_empty() {
        anyhow::bail!("Isolated broker requires API_KEYS");
    }
    // Resolve and verify the actual listener too, before initializing third-party code.
    let listener = tokio::net::TcpListener::bind(&config.bind)
        .await
        .context("could not bind configured listener")?;
    // A missing runtime bundle should fail before spending admission or
    // contacting the provider. The operator verifies its pinned digest.
    let bundle_path = cli.bundle_path();
    let source = std::fs::read_to_string(&bundle_path)
        .with_context(|| format!("could not read signing bundle at {}", bundle_path.display()))?;
    if source.is_empty() {
        anyhow::bail!("Signing bundle is empty");
    }
    let preset = Preset::new(
        DevicePreset::chrome_linux(),
        LocationPreset::us_east(),
        ScreenPreset::FHD,
    );
    let metrics = Arc::new(ttl_live_api::metrics::Metrics::default());
    let http = isolated_http_client(
        &preset.user_agent(),
        config.request_timeout,
        proxy_policy::EGRESS_HTTP_URL,
    )?;
    // No automatic enrollment or reset. A durable single-use startup
    // admission must be spent before any session/bootstrap provider I/O.
    let runtime_gate = ttl_live_api::startup_guard::RuntimeGate::start(std::path::Path::new(
        ttl_live_api::startup_guard::STATE_DIR,
    ))
    .map_err(|_| anyhow::anyhow!("Isolated broker startup admission blocked"))?;
    let session = match load_session() {
        Some(session) => session,
        None => {
            let identity = match bootstrap_guest_identity_with_client(&http, Some(&metrics)).await {
                Ok(identity) => identity,
                Err(error) => {
                    use ttl_live_api::startup_guard::BlockReason;
                    let reason = match error {
                        ttl_live_api::identity::IdentityError::Refused(_) => {
                            BlockReason::ExplicitRefusal
                        }
                        _ => BlockReason::Uncertain,
                    };
                    runtime_gate.block(reason);
                    anyhow::bail!("Isolated broker bootstrap blocked");
                }
            };
            identity.cookies
        }
    };

    let profile = Profile {
        user_agent: Some(preset.user_agent()),
        cookie: Some(session.to_cookie_string()),
        ..Profile::default()
    };
    // The server starts accepting HTTP requests after the signer is initialized.
    let embedded = EmbeddedSigner::with_product(source, profile, TRANSPORT_PRODUCT)
        .context("could not start the warm embedded signer")?;
    metrics.observe_signer(embedded.observer());
    let signer: Box<dyn UrlSigner> = Box::new(embedded);
    let backend = HeadlessBackend::with_http_client(
        HeadlessConfig::new(preset.clone(), session.clone()).with_timeout(config.request_timeout),
        signer,
        http.clone(),
    );

    let discovery =
        DiscoveryClient::with_http_client(http).with_session(session.to_cookie_string());
    let resolver = Arc::new(DiscoveryResolver::new(discovery));
    let signer = Arc::new(BackendSigner::new(Arc::new(backend)));
    let service = ConnectService::with_metrics(resolver, signer, config.clone(), metrics);

    info!(bind = %config.bind, bundle = %bundle_path.display(), "ttl-live-api ready");
    axum::serve(listener, engagement_router(service, runtime_gate))
        .with_graceful_shutdown(async {
            let _ = tokio::signal::ctrl_c().await;
        })
        .await
        .context("HTTP server stopped unexpectedly")
}

fn isolated_http_client(
    user_agent: &str,
    timeout: std::time::Duration,
    proxy_url: &str,
) -> Result<reqwest::Client> {
    let proxy = reqwest::Proxy::all(proxy_url)
        .map_err(|_| anyhow::anyhow!("Invalid isolated proxy configuration"))?;
    reqwest::Client::builder()
        .user_agent(user_agent)
        .timeout(timeout)
        .no_proxy()
        .proxy(proxy)
        .redirect(reqwest::redirect::Policy::none())
        .retry(reqwest::retry::never())
        .build()
        .map_err(|_| anyhow::anyhow!("Could not initialize isolated HTTP transport"))
}

#[cfg(test)]
mod proxy_tests {
    use super::*;
    use std::time::Duration;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;
    use tokio::time::timeout;

    // Every address is an ephemeral loopback fixture. No actual provider
    // hostname, credentials, cookies, DNS or TLS bypass is involved.
    #[tokio::test]
    async fn explicit_proxy_refusal_and_redirect_do_not_dial_origin() {
        for status in [302, 403, 429] {
            let origin = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let proxy = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let url = format!("http://{}/fixture", origin.local_addr().unwrap());
            let proxy_url = format!("http://{}", proxy.local_addr().unwrap());
            let client =
                isolated_http_client("fixture", Duration::from_secs(2), &proxy_url).unwrap();
            let expected = format!("GET {url} HTTP/1.1\r\n");
            let redirect = url.clone();
            let server = tokio::spawn(async move {
                let (mut socket, _) = proxy.accept().await.unwrap();
                let mut header = Vec::new();
                while !header.ends_with(b"\r\n\r\n") {
                    header.push(socket.read_u8().await.unwrap());
                    assert!(header.len() < 4096);
                }
                assert!(header.starts_with(expected.as_bytes()));
                socket
                    .write_all(
                        format!("HTTP/1.1 {status} Fixture\r\nLocation: {redirect}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                            .as_bytes(),
                    )
                    .await
                    .unwrap();
                drop(socket);
                assert!(timeout(Duration::from_millis(150), proxy.accept())
                    .await
                    .is_err());
            });
            let result = client.get(&url).send().await.unwrap();
            assert_eq!(result.status().as_u16(), status);
            timeout(Duration::from_secs(3), server)
                .await
                .unwrap()
                .unwrap();
            assert!(timeout(Duration::from_millis(150), origin.accept())
                .await
                .is_err());
        }
    }

    #[tokio::test]
    async fn broken_proxy_does_not_fall_back_to_direct_origin() {
        let origin = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let proxy = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}/fixture", origin.local_addr().unwrap());
        let proxy_url = format!("http://{}", proxy.local_addr().unwrap());
        let client = isolated_http_client("fixture", Duration::from_secs(2), &proxy_url).unwrap();
        let server = tokio::spawn(async move {
            let (socket, _) = proxy.accept().await.unwrap();
            drop(socket);
            assert!(timeout(Duration::from_millis(150), proxy.accept())
                .await
                .is_err());
        });
        assert!(client.get(url).send().await.is_err());
        timeout(Duration::from_secs(3), server)
            .await
            .unwrap()
            .unwrap();
        assert!(timeout(Duration::from_millis(150), origin.accept())
            .await
            .is_err());
    }
}

fn load_session() -> Option<CookieJar> {
    if let Some(raw) = std::env::var_os("TTL_SESSION_COOKIE") {
        let jar = CookieJar::parse(&raw.to_string_lossy());
        if !jar.is_empty() {
            return Some(jar);
        }
    }
    session_path()
        .and_then(|path| std::fs::read_to_string(path).ok())
        .map(|raw| CookieJar::parse(raw.trim()))
        .filter(|jar| !jar.is_empty())
}

fn session_path() -> Option<PathBuf> {
    if let Some(path) = std::env::var_os("TTL_SESSION_FILE") {
        return Some(PathBuf::from(path));
    }
    let base = std::env::var_os("XDG_CONFIG_HOME")
        .map(PathBuf::from)
        .or_else(|| {
            std::env::var_os("USERPROFILE").map(|path| PathBuf::from(path).join(".config"))
        })?;
    Some(base.join("ttl-signer").join("session"))
}
