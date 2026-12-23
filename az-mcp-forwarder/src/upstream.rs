//! The remote MCP endpoint: one JSON-RPC request per HTTPS POST, with a bearer token for the right audience.
//!
//! It may answer with one SSE frame (`data: {json}`), plain JSON, or an empty `202` body (notifications). A JSON-RPC error can arrive in a
//! frame even on HTTP 401 (it may say, for instance, that the caller is not approved yet) and is handed on as it is. Everything else that goes
//! wrong becomes a `Fail` with a stable code. Neither the token nor a request or response body is ever logged.

use crate::az::{TokenFailure, Tokens};
use crate::config::Settings;
use serde_json::{Value, json};
use std::sync::atomic::{AtomicU64, Ordering};

/// The largest answer taken from the endpoint (a file download is the biggest thing a tool is likely to return).
const MAX_RESPONSE_BYTES: usize = 32 * 1024 * 1024;

/// A failure of this process or of the way to the endpoint, not an answer of the endpoint.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Fail {
    /// The Azure CLI has no usable sign-in.
    SignedOut,
    /// `az` could not be run or gave no token.
    AzUnavailable,
    /// The endpoint refused the token (HTTP 401 or 403 without a JSON-RPC error).
    UpstreamUnauthorized,
    /// No answer: connection, TLS, timeout, or an HTTP error status without a JSON-RPC body.
    UpstreamUnavailable,
    /// An answer that is not JSON-RPC (or an empty one to a request).
    UpstreamBadResponse,
    /// An answer above the size limit.
    UpstreamTooLarge,
}

impl Fail {
    pub fn code(self) -> &'static str {
        match self {
            Fail::SignedOut => "signed_out",
            Fail::AzUnavailable => "az_unavailable",
            Fail::UpstreamUnauthorized => "upstream_unauthorized",
            Fail::UpstreamUnavailable => "upstream_unavailable",
            Fail::UpstreamBadResponse => "upstream_bad_response",
            Fail::UpstreamTooLarge => "upstream_response_too_large",
        }
    }

    /// `code: one sentence`: the whole text of the failure, nothing from `az` or from the endpoint.
    pub fn text(self, signin_hint: &str) -> String {
        let code = self.code();
        match self {
            Fail::SignedOut => format!("{code}: the Azure CLI has no usable sign-in; {signin_hint}"),
            Fail::AzUnavailable => format!("{code}: the Azure CLI gave no access token"),
            Fail::UpstreamUnauthorized => format!("{code}: the remote MCP server refused the access token"),
            Fail::UpstreamUnavailable => format!(
                "{code}: the remote MCP server could not be reached or answered with an error; a call that changes data may or may not have taken effect, check before repeating it"
            ),
            Fail::UpstreamBadResponse => format!("{code}: the remote MCP server answered with something that is not a JSON-RPC response"),
            Fail::UpstreamTooLarge => format!("{code}: the answer of the remote MCP server is larger than this server passes on"),
        }
    }
}

impl From<TokenFailure> for Fail {
    fn from(failure: TokenFailure) -> Self {
        match failure {
            TokenFailure::SignedOut => Fail::SignedOut,
            TokenFailure::AzUnavailable => Fail::AzUnavailable,
        }
    }
}

/// What a request to the endpoint comes to: a result, or the JSON-RPC error the endpoint itself sent, or a local failure.
#[derive(Debug)]
pub enum Failure {
    Local(Fail),
    Rpc { code: i32, message: String, data: Option<Value> },
}

impl From<Fail> for Failure {
    fn from(fail: Fail) -> Self {
        Failure::Local(fail)
    }
}

pub struct Upstream {
    pub settings: Settings,
    http: reqwest::Client,
    tokens: Tokens,
    next_id: AtomicU64,
}

impl Upstream {
    pub fn new(settings: Settings) -> Result<Upstream, String> {
        // No redirects: the bearer token must only ever go to the address that was configured.
        let http = reqwest::Client::builder()
            .timeout(settings.timeout)
            .redirect(reqwest::redirect::Policy::none())
            .user_agent(concat!("az-mcp-forwarder/", env!("CARGO_PKG_VERSION")))
            .build()
            .map_err(|_| "could not set up the HTTP client".to_string())?;
        let tokens = Tokens::new(settings.tenant.clone());
        Ok(Upstream { settings, http, tokens, next_id: AtomicU64::new(1) })
    }

    /// The `code: sentence` text of a failure, with the configured sign-in hint.
    pub fn text(&self, fail: Fail) -> String {
        fail.text(&self.settings.signin_hint)
    }

    /// One JSON-RPC request to the endpoint with a token for `audience`; the `result` member of its answer.
    pub async fn call(&self, audience: &str, method: &str, params: Value) -> Result<Value, Failure> {
        let token = match self.tokens.token(audience).await {
            Ok(token) => token,
            Err(failure) => return Err(self.logged(method, failure.into(), None)),
        };
        let ident = self.next_id.fetch_add(1, Ordering::Relaxed);
        let body = serde_json::to_vec(&json!({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})).map_err(|_| Fail::UpstreamBadResponse)?;
        let sent = self
            .http
            .post(&self.settings.url)
            .header("Content-Type", "application/json")
            .header("Accept", "application/json, text/event-stream")
            .bearer_auth(token)
            .body(body)
            .send()
            .await;
        let mut response = match sent {
            Ok(response) => response,
            Err(_) => return Err(self.logged(method, Fail::UpstreamUnavailable, None)),
        };
        let status = response.status();
        let mut bytes: Vec<u8> = Vec::new();
        loop {
            match response.chunk().await {
                Ok(Some(chunk)) => {
                    bytes.extend_from_slice(&chunk);
                    if bytes.len() > MAX_RESPONSE_BYTES {
                        return Err(self.logged(method, Fail::UpstreamTooLarge, Some(status.as_u16())));
                    }
                }
                Ok(None) => break,
                Err(_) => return Err(self.logged(method, Fail::UpstreamUnavailable, Some(status.as_u16()))),
            }
        }
        let Ok(text) = String::from_utf8(bytes) else {
            return Err(self.logged(method, Fail::UpstreamBadResponse, Some(status.as_u16())));
        };
        match parse_body(status.as_u16(), &text) {
            Ok(envelope) => into_result(envelope).map_err(|failure| match failure {
                Failure::Local(fail) => self.logged(method, fail, Some(status.as_u16())),
                rpc => rpc,
            }),
            Err(fail) => Err(self.logged(method, fail, Some(status.as_u16()))),
        }
    }

    /// The one line this process logs about a failed request: what was asked, the failure code and the HTTP status. Nothing else.
    fn logged(&self, method: &str, fail: Fail, status: Option<u16>) -> Failure {
        match status {
            Some(status) => eprintln!("az-mcp-forwarder: {method}: {} (HTTP {status})", fail.code()),
            None => eprintln!("az-mcp-forwarder: {method}: {}", fail.code()),
        }
        Failure::Local(fail)
    }
}

/// The answer's JSON: the first `data:` line wins (a JSON-RPC error rides in one even on HTTP 401); otherwise an HTTP error status is a
/// failure, an empty body is "nothing" (a notification's 202) and anything else is plain JSON.
fn parse_body(status: u16, body: &str) -> Result<Option<Value>, Fail> {
    for line in body.lines() {
        if let Some(rest) = line.strip_prefix("data:") {
            return serde_json::from_str(rest.trim()).map(Some).map_err(|_| Fail::UpstreamBadResponse);
        }
    }
    if !(200..300).contains(&status) {
        return Err(if status == 401 || status == 403 { Fail::UpstreamUnauthorized } else { Fail::UpstreamUnavailable });
    }
    if body.trim().is_empty() {
        return Ok(None);
    }
    serde_json::from_str(body).map(Some).map_err(|_| Fail::UpstreamBadResponse)
}

/// A JSON-RPC envelope as a result or as the error the endpoint sent; anything else (no body, not an object, neither member) is a bad
/// response.
fn into_result(envelope: Option<Value>) -> Result<Value, Failure> {
    let Some(Value::Object(mut map)) = envelope else {
        return Err(Fail::UpstreamBadResponse.into());
    };
    if let Some(error) = map.remove("error") {
        let code = error.get("code").and_then(Value::as_i64).and_then(|c| i32::try_from(c).ok()).unwrap_or(-32000);
        let message = error.get("message").and_then(Value::as_str).unwrap_or("error").to_string();
        return Err(Failure::Rpc { code, message, data: error.get("data").cloned() });
    }
    map.remove("result").ok_or_else(|| Fail::UpstreamBadResponse.into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_body_is_a_frame_plain_json_or_nothing() {
        let frame = "event: message\ndata: {\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{}}\n\n";
        assert_eq!(parse_body(200, frame), Ok(Some(json!({"jsonrpc": "2.0", "id": 1, "result": {}}))));
        assert_eq!(parse_body(401, "data: {\"error\":{\"code\":-32001,\"message\":\"no\"}}\n"), Ok(Some(json!({"error": {"code": -32001, "message": "no"}}))));
        assert_eq!(parse_body(200, "{\"result\":{}}"), Ok(Some(json!({"result": {}}))));
        assert_eq!(parse_body(202, ""), Ok(None));
        assert_eq!(parse_body(202, "  \n"), Ok(None));
        assert_eq!(parse_body(401, ""), Err(Fail::UpstreamUnauthorized));
        assert_eq!(parse_body(502, "<html>bad gateway</html>"), Err(Fail::UpstreamUnavailable));
        assert_eq!(parse_body(200, "<html>"), Err(Fail::UpstreamBadResponse));
        assert_eq!(parse_body(200, "data: not json"), Err(Fail::UpstreamBadResponse));
    }

    #[test]
    fn an_envelope_is_a_result_or_the_error_the_endpoint_sent() {
        assert!(matches!(into_result(Some(json!({"result": {"a": 1}}))), Ok(v) if v == json!({"a": 1})));
        match into_result(Some(json!({"error": {"code": -32001, "message": "not approved", "data": {"who": "x"}}}))) {
            Err(Failure::Rpc { code, message, data }) => assert_eq!((code, message.as_str(), data), (-32001, "not approved", Some(json!({"who": "x"})))),
            other => panic!("{other:?}"),
        }
        assert!(matches!(into_result(None), Err(Failure::Local(Fail::UpstreamBadResponse))));
        assert!(matches!(into_result(Some(json!([]))), Err(Failure::Local(Fail::UpstreamBadResponse))));
        assert!(matches!(into_result(Some(json!({"id": 1}))), Err(Failure::Local(Fail::UpstreamBadResponse))));
    }

    #[test]
    fn a_failure_text_is_its_code_and_one_sentence() {
        let fails =
            [Fail::SignedOut, Fail::AzUnavailable, Fail::UpstreamUnauthorized, Fail::UpstreamUnavailable, Fail::UpstreamBadResponse, Fail::UpstreamTooLarge];
        for fail in fails {
            let text = fail.text("sign in again");
            assert!(text.starts_with(&format!("{}: ", fail.code())));
            assert!(!text.contains('\n'));
        }
        assert!(Fail::SignedOut.text("sign in again").ends_with("; sign in again"));
    }
}
