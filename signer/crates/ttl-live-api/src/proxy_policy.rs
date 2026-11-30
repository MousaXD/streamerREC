//! StreamRec's isolated deployment has exactly one egress authority.
//! This policy is intentionally independent of HTTP_PROXY/NO_PROXY.

pub const EGRESS_AUTHORITY: &str = "egress:3128";
pub const EGRESS_HTTP_URL: &str = "http://egress:3128";

pub fn require_egress(value: Option<&str>) -> Result<(), &'static str> {
    if value == Some(EGRESS_AUTHORITY) {
        Ok(())
    } else {
        Err("The isolated broker requires its configured egress proxy")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_exact_deployed_proxy_is_accepted() {
        assert!(require_egress(Some(EGRESS_AUTHORITY)).is_ok());
        assert_eq!(
            EGRESS_HTTP_URL.strip_prefix("http://"),
            Some(EGRESS_AUTHORITY)
        );
        for value in [
            None,
            Some(""),
            Some("egress"),
            Some("egress:0"),
            Some("egress:3129"),
            Some("http://egress:3128"),
            Some("user:fixture@egress:3128"),
            Some("egress:3128/"),
            Some("127.0.0.1:3128"),
            Some(" egress:3128"),
            Some("egress:3128\n"),
            Some("egress:3128?x=1"),
        ] {
            assert!(require_egress(value).is_err());
        }
    }
}
