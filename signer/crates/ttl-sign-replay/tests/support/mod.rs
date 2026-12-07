//! Deterministic offline replay cases; every transport value is synthetic.
use serde_json::{json, Value};
use std::{
    fs,
    path::{Path, PathBuf},
    sync::atomic::{AtomicU64, Ordering},
};

pub struct Corpus(PathBuf);
impl Corpus {
    pub fn new() -> Self {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        let root = loop {
            let path = std::env::temp_dir().join(format!(
                "ttl-replay-fixture-{}-{}",
                std::process::id(),
                NEXT.fetch_add(1, Ordering::Relaxed)
            ));
            let mut builder = fs::DirBuilder::new();
            #[cfg(unix)]
            {
                use std::os::unix::fs::DirBuilderExt;
                builder.mode(0o700);
            }
            match builder.create(&path) {
                Ok(()) => break path,
                Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(error) => panic!("create synthetic corpus: {error}"),
            }
        };
        let corpus = Self(root);
        let cases = [
            (
                "baseline-guest",
                json!({
                    "outcome": "success",
                    "transport": {
                        "push_server":"wss://fixture.invalid/ws/",
                        "route_params":[["wrss","fixture-route"],["imprp","fixture-imprp"]],
                        "cursor":"fixture-cursor","internal_ext":"fixture-internal",
                        "heartbeat_duration":10000,"need_ack":true
                    },
                    "cookies":[["msToken","fixture-ms-token"],["ttwid","fixture-ttwid"]]
                }),
            ),
            (
                "rejected",
                json!({"outcome":"rejected","reason":{"kind":"http_status","code":404}}),
            ),
            (
                "timeout",
                json!({"outcome":"error","error":{"kind":"timeout","milliseconds":15000}}),
            ),
            (
                "empty-body",
                json!({"outcome":"rejected","reason":{"kind":"empty_body"}}),
            ),
            (
                "unavailable",
                json!({"outcome":"error","error":{"kind":"sdk_not_ready"}}),
            ),
            (
                "empty-push-server",
                json!({"outcome":"rejected","reason":{"kind":"empty_push_server"}}),
            ),
            (
                "decode",
                json!({"outcome":"error","error":{"kind":"decode","message":"fixture-decode"}}),
            ),
            (
                "transport",
                json!({"outcome":"error","error":{"kind":"transport","message":"fixture-transport"}}),
            ),
            (
                "refused",
                json!({"outcome":"error","error":{"kind":"refused","status_code":2483,"message":"fixture-refusal"}}),
            ),
        ];
        for (index, (name, outcome)) in cases.into_iter().enumerate() {
            corpus.write_case(name, index + 1, outcome);
        }
        corpus
    }

    fn write_case(&self, name: &str, index: usize, outcome: Value) {
        let case = json!({
            "fixture_version": 1, "case_id": name, "description":"Synthetic fixture",
            "request":{"room_id":format!("730000000000000000{index}")},
            "environment":{"preset":"fixture-preset","user_agent":"fixture-agent/1","session":"guest"},
            "expected":outcome
        });
        let directory = self.0.join(name);
        fs::create_dir(&directory).unwrap();
        fs::write(
            directory.join("case.json"),
            serde_json::to_vec(&case).unwrap(),
        )
        .unwrap();
    }

    pub fn path(&self) -> &Path {
        &self.0
    }
}
impl Drop for Corpus {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
