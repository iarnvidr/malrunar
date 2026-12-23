//! The credential: access tokens from the Azure CLI sign-in (`AZURE_CONFIG_DIR`), one per audience.
//!
//! It runs `az account get-access-token --output json --resource <audience> --tenant <tenant>` and reads `accessToken` and the expiry, which
//! is what azure-identity's `AzureCliCredential` does. A token is cached in memory, per audience, until five minutes before it expires; it is
//! never written anywhere, never logged and never part of an error. What `az` prints on failure is only inspected (to tell "signed out" from
//! "cannot run az"), never passed on.

use base64::Engine;
use serde_json::Value;
use std::collections::HashMap;
use std::process::Stdio;
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tokio::process::Command;
use tokio::sync::Mutex;

/// How long `az` may take to hand out a token.
const AZ_TIMEOUT: Duration = Duration::from_secs(30);
/// A cached token is renewed this long before it expires.
const REFRESH_MARGIN: Duration = Duration::from_secs(300);

/// Why no token could be had. Both are tool-level failures with a stable code; neither carries anything `az` printed.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TokenFailure {
    SignedOut,
    AzUnavailable,
}

pub struct Tokens {
    program: String,
    tenant: String,
    cache: Mutex<HashMap<String, (String, SystemTime)>>,
}

impl Tokens {
    pub fn new(tenant: String) -> Self {
        Tokens { program: "az".to_string(), tenant, cache: Mutex::new(HashMap::new()) }
    }

    /// A token for `audience`: the cached one while it has more than five minutes left, else a fresh one from `az`.
    pub async fn token(&self, audience: &str) -> Result<String, TokenFailure> {
        // One lookup at a time: concurrent requests for the same audience wait for the first fetch instead of each starting an `az`.
        let mut cache = self.cache.lock().await;
        if let Some((token, expires)) = cache.get(audience)
            && *expires > SystemTime::now() + REFRESH_MARGIN
        {
            return Ok(token.clone());
        }
        let (token, expires) = self.fetch(audience).await?;
        if let Some(expires) = expires {
            cache.insert(audience.to_string(), (token.clone(), expires));
        } else {
            cache.remove(audience);
        }
        Ok(token)
    }

    async fn fetch(&self, audience: &str) -> Result<(String, Option<SystemTime>), TokenFailure> {
        let mut command = Command::new(&self.program);
        command
            .args(["account", "get-access-token", "--output", "json", "--resource", audience, "--tenant", self.tenant.as_str()])
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true);
        let output = match tokio::time::timeout(AZ_TIMEOUT, command.output()).await {
            Ok(Ok(output)) => output,
            Ok(Err(_)) | Err(_) => return Err(TokenFailure::AzUnavailable),
        };
        if !output.status.success() {
            return Err(if says_signed_out(&String::from_utf8_lossy(&output.stderr)) { TokenFailure::SignedOut } else { TokenFailure::AzUnavailable });
        }
        parse_az_output(&output.stdout).ok_or(TokenFailure::AzUnavailable)
    }
}

/// `az`'s own wording for "there is no usable sign-in": a missing login, an expired refresh token, a multi-factor or consent prompt.
fn says_signed_out(stderr: &str) -> bool {
    let text = stderr.to_ascii_lowercase();
    ["az login", "az account set", "aadsts", "interactive authentication", "refresh token", "not logged in"].iter().any(|marker| text.contains(marker))
}

/// The token and its expiry from `az account get-access-token --output json`: `expires_on` (epoch seconds, az 2.54 and later), else the
/// token's own `exp` claim. `expiresOn` is local time without a zone and is not used. No expiry known means the token is not cached.
fn parse_az_output(stdout: &[u8]) -> Option<(String, Option<SystemTime>)> {
    let value: Value = serde_json::from_slice(stdout).ok()?;
    let token = value.get("accessToken")?.as_str().filter(|t| !t.is_empty())?.to_string();
    let seconds = match value.get("expires_on") {
        Some(Value::Number(n)) => n.as_u64(),
        Some(Value::String(s)) => s.trim().parse().ok(),
        _ => None,
    }
    .or_else(|| jwt_expiry(&token));
    Some((token, seconds.map(|s| UNIX_EPOCH + Duration::from_secs(s))))
}

/// The `exp` claim of a JWT (the payload is read, not verified: the remote endpoint verifies the token, this only decides when to ask for a
/// new one).
fn jwt_expiry(token: &str) -> Option<u64> {
    let payload = token.split('.').nth(1)?;
    let bytes = base64::engine::general_purpose::URL_SAFE_NO_PAD.decode(payload.trim_end_matches('=')).ok()?;
    serde_json::from_slice::<Value>(&bytes).ok()?.get("exp")?.as_u64()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn jwt(payload: &str) -> String {
        let engine = base64::engine::general_purpose::URL_SAFE_NO_PAD;
        format!("{}.{}.sig", engine.encode(r#"{"alg":"none"}"#), engine.encode(payload))
    }

    #[test]
    fn the_expiry_comes_from_expires_on_else_from_the_token_itself() {
        let at = |s: u64| Some(UNIX_EPOCH + Duration::from_secs(s));
        assert_eq!(parse_az_output(br#"{"accessToken":"t","expires_on":4102444800}"#), Some(("t".into(), at(4102444800))));
        assert_eq!(parse_az_output(br#"{"accessToken":"t","expires_on":"4102444800"}"#), Some(("t".into(), at(4102444800))));
        let token = jwt(r#"{"exp":4000000000}"#);
        let text = format!(r#"{{"accessToken":"{token}","expiresOn":"2099-01-01 00:00:00.000000"}}"#);
        assert_eq!(parse_az_output(text.as_bytes()), Some((token, at(4000000000))));
        assert_eq!(parse_az_output(br#"{"accessToken":"opaque","expiresOn":"2099-01-01 00:00:00.000000"}"#), Some(("opaque".into(), None)));
        assert_eq!(parse_az_output(br#"{"accessToken":""}"#), None);
        assert_eq!(parse_az_output(b"not json"), None);
    }

    #[test]
    fn az_messages_about_a_missing_sign_in_are_recognised() {
        assert!(says_signed_out("ERROR: Please run 'az login' to setup account."));
        assert!(says_signed_out("AADSTS700082: The refresh token has expired due to inactivity."));
        assert!(says_signed_out("Interactive authentication is needed."));
        assert!(!says_signed_out("ERROR: connection reset by peer"));
        assert!(!says_signed_out(""));
    }
}
