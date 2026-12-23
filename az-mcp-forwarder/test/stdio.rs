//! The real `az-mcp-forwarder` binary over stdio against a mock endpoint and a fake `az` (see support/mod.rs). Nothing here touches the
//! network beyond 127.0.0.1, a real `az` or any cloud.

mod support;

use serde_json::{Value, json};
use support::*;

fn text(answer: &Value) -> &str {
    answer["result"]["content"][0]["text"].as_str().unwrap_or("")
}

fn is_tool_error(answer: &Value, code: &str) -> bool {
    answer["result"]["isError"] == json!(true) && text(answer).starts_with(&format!("{code}: "))
}

#[test]
fn initialize_is_answered_locally_with_the_configured_name_and_instructions() {
    let rig = Rig::standard();
    for version in ["2025-06-18", "2025-11-25"] {
        let mut session = rig.session();
        let result = session.initialize(version)["result"].clone();
        assert_eq!(result["protocolVersion"], json!(version));
        assert_eq!(result["serverInfo"]["name"], json!("az-mcp-forwarder"));
        assert_eq!(result["serverInfo"]["version"], json!(env!("CARGO_PKG_VERSION")));
        assert_eq!(result["capabilities"], json!({"tools": {"listChanged": false}}));
        assert!(result["instructions"].as_str().unwrap().contains("Azure CLI"));
        session.finish();
    }
    let mut session = rig.session_with(&[("SERVER_NAME", "example-server"), ("INSTRUCTIONS", "Read the example things.")]);
    let result = session.initialize("2025-06-18")["result"].clone();
    assert_eq!(result["serverInfo"]["name"], json!("example-server"));
    assert_eq!(result["instructions"], json!("Read the example things."));
    session.finish();
    assert!(rig.mock.requests().is_empty(), "initialize never leaves the process");
    assert!(rig.az_calls().is_empty(), "and needs no token");
}

#[test]
fn tools_list_is_the_endpoints_list_every_time() {
    let rig = Rig::standard();
    let mut session = rig.session();
    session.initialize("2025-06-18");
    let expected = tools_list();
    for id in [2, 3] {
        let answer = session.request(id, "tools/list", json!({}));
        // Byte for byte: the same names in the same order with the same schemas in the same key order.
        assert_eq!(serde_json::to_string(&answer["result"]).unwrap(), serde_json::to_string(&expected).unwrap());
    }
    session.finish();
    let calls = rig.mock.requests();
    assert_eq!(calls.iter().filter(|c| c.method() == "tools/list").count(), 2, "never cached: every listing goes to the endpoint");
    assert!(calls.iter().all(|c| c.method() == "tools/list"));
}

#[test]
fn every_call_goes_with_a_token_for_the_audience_of_its_tool() {
    let rig = Rig::standard();
    let mut session = rig.session();
    session.initialize("2025-06-18");
    session.request(2, "tools/list", json!({}));
    let first = session.call(3, "list_things", json!({"group": "one"}));
    session.call(4, "files_list", json!({}));
    session.call(5, "jobs_list", json!({}));
    session.call(6, "list_things", json!({}));
    assert_eq!(first["result"], json!({"content": [{"type": "text", "text": "called list_things"}]}));
    session.finish();

    // One `az` per audience (the main token served the listing and both list_things calls), always with the tenant.
    assert_eq!(rig.az_resources(), [MAIN, FILES, JOBS]);
    for line in rig.az_calls() {
        assert!(line.starts_with("account get-access-token --output json --resource "), "{line}");
        assert!(line.ends_with(&format!("--tenant {TENANT}")), "{line}");
    }
    let calls = rig.mock.requests();
    let tokens: Vec<&str> = calls.iter().map(|c| c.header("authorization").unwrap()).collect();
    assert_eq!(
        tokens,
        [
            format!("Bearer FAKE-TOKEN-{MAIN}"),
            format!("Bearer FAKE-TOKEN-{MAIN}"),
            format!("Bearer FAKE-TOKEN-{FILES}"),
            format!("Bearer FAKE-TOKEN-{JOBS}"),
            format!("Bearer FAKE-TOKEN-{MAIN}"),
        ]
    );
    assert!(calls.iter().all(|c| c.header("content-type") == Some("application/json") && c.path == "/api/mcp"));
    assert_eq!(calls[0].method(), "tools/list");
    assert_eq!(calls[1].body["jsonrpc"], json!("2.0"));
    assert_eq!(calls[1].body["params"], json!({"name": "list_things", "arguments": {"group": "one"}}));
}

#[test]
fn the_check_flag_initializes_and_lists_against_the_endpoint_and_calls_no_tool() {
    let rig = Rig::standard();
    let finished = Session::start(&["--check"], &rig.environment(&[("CHECK_TOOL", "list_things")])).finish();
    assert_eq!(finished.code, Some(0), "{}", finished.stderr);
    assert_eq!(finished.stdout.len(), 1);
    assert_eq!(finished.stdout[0], r#"{"server":"az-mcp-forwarder","toolCount":9}"#);
    let calls = rig.mock.requests();
    assert_eq!(calls.iter().map(|c| c.method()).collect::<Vec<_>>(), ["initialize", "tools/list"]);
    assert_eq!(rig.az_resources(), [MAIN], "initialize uses the main audience");
    assert_eq!(calls[0].header("authorization"), Some(format!("Bearer FAKE-TOKEN-{MAIN}").as_str()));
    assert!(!finished.stderr.contains("FAKE-TOKEN"));
}

#[test]
fn the_check_flag_fails_when_the_expected_tool_is_not_listed() {
    let rig = Rig::standard();
    let finished = Session::start(&["--check"], &rig.environment(&[("CHECK_TOOL", "no_such_tool")])).finish();
    assert_eq!(finished.code, Some(1));
    assert!(finished.stdout.is_empty());
    assert!(finished.stderr.contains("no_such_tool"), "{}", finished.stderr);
}

#[test]
fn the_check_flag_fails_without_output_when_signed_out() {
    let rig = Rig::standard();
    rig.fail_with("ERROR: Please run 'az login' to setup account.");
    let finished = Session::start(&["--check"], &rig.environment(&[])).finish();
    assert_eq!(finished.code, Some(1));
    assert!(finished.stdout.is_empty());
    assert!(finished.stderr.contains("signed_out"), "{}", finished.stderr);
    assert!(rig.mock.requests().is_empty());
}

#[test]
fn the_endpoint_answers_in_sse_frames_plain_json_or_nothing() {
    let rig = Rig::standard();
    let mut session = rig.session();
    session.initialize("2025-06-18");
    let framed = session.call(2, "list_things", json!({}));
    assert_eq!(framed["result"]["content"][0]["text"], json!("called list_things"));
    let plain = session.call(3, "get_thing", json!({}));
    assert_eq!(plain["result"], json!({"content": [{"type": "text", "text": "plain"}]}));
    let empty = session.call(4, "find_things", json!({}));
    assert!(is_tool_error(&empty, "upstream_bad_response"), "{empty}");
    session.finish();
}

#[test]
fn a_tool_result_is_passed_through_untouched() {
    let rig = Rig::standard();
    let mut session = rig.session();
    session.initialize("2025-06-18");
    let answer = session.call(2, "files_create", json!({}));
    assert_eq!(answer["result"], json!({"content": [{"type": "text", "text": "created"}], "structuredContent": {"id": "abc", "n": [1, 2]}, "isError": true}));
    session.finish();
}

#[test]
fn a_json_rpc_error_inside_an_http_401_is_passed_on_and_other_failures_get_a_code() {
    let rig = Rig::standard();
    let mut session = rig.session();
    session.initialize("2025-06-18");
    let denied = session.call(2, "denied_thing", json!({}));
    assert_eq!(denied["error"]["code"], json!(-32001));
    assert_eq!(denied["error"]["message"], json!("not approved yet"));
    assert!(denied.get("result").is_none());
    assert!(is_tool_error(&session.call(3, "forbidden_thing", json!({})), "upstream_unauthorized"));
    assert!(is_tool_error(&session.call(4, "files_broken", json!({})), "upstream_unavailable"));
    assert!(is_tool_error(&session.call(5, "files_garbled", json!({})), "upstream_bad_response"));
    session.finish();
}

#[test]
fn a_slow_endpoint_is_cut_off_at_the_timeout() {
    let rig = Rig::standard();
    let mut session = rig.session_with(&[("TIMEOUT_MS", "400")]);
    session.initialize("2025-06-18");
    let answer = session.call(2, "jobs_slow", json!({}));
    assert!(is_tool_error(&answer, "upstream_unavailable"), "{answer}");
    session.finish();
}

#[test]
fn no_sign_in_is_a_tool_error_with_a_code_and_a_listing_error_with_the_same_text() {
    let rig = Rig::standard();
    let mut session = rig.session_with(&[("SIGNIN_HINT", "use the sign-in button")]);
    session.initialize("2025-06-18");

    rig.fail_with("ERROR: Please run 'az login' to setup account.");
    let signed_out = session.call(2, "list_things", json!({}));
    assert!(is_tool_error(&signed_out, "signed_out"), "{signed_out}");
    assert!(text(&signed_out).ends_with("; use the sign-in button"), "{signed_out}");
    let listing = session.request(3, "tools/list", json!({}));
    assert_eq!(listing["error"]["message"], json!(text(&signed_out)));
    assert_eq!(listing["error"]["data"]["code"], json!("signed_out"));

    rig.fail_with("something else went wrong with az");
    assert!(is_tool_error(&session.call(4, "files_list", json!({})), "az_unavailable"));

    rig.stop_failing();
    rig.remove_az();
    assert!(is_tool_error(&session.call(5, "jobs_list", json!({})), "az_unavailable"), "no az on PATH");

    assert!(rig.mock.requests().is_empty(), "without a token nothing is sent");
    session.finish();
}

#[test]
fn a_token_is_cached_until_five_minutes_before_it_expires() {
    let rig = Rig::standard();
    let mut session = rig.session();
    session.initialize("2025-06-18");
    session.call(2, "list_things", json!({}));
    session.call(3, "list_things", json!({}));
    assert_eq!(rig.az_calls().len(), 1, "a token valid far into the future is asked for once");

    rig.set_expiry(Rig::now() + 120);
    session.call(4, "files_list", json!({}));
    session.call(5, "files_list", json!({}));
    assert_eq!(rig.az_resources(), [MAIN, FILES, FILES], "a token with under five minutes left is asked for again");
    session.finish();
}

#[test]
fn no_token_or_body_reaches_stdout_or_stderr() {
    let rig = Rig::standard();
    let mut session = rig.session();
    session.initialize("2025-06-18");
    session.request(2, "tools/list", json!({}));
    session.call(3, "list_things", json!({"group": "SECRET-GROUP"}));
    session.call(4, "denied_thing", json!({}));
    session.call(5, "files_broken", json!({}));
    session.call(6, "files_garbled", json!({}));
    rig.fail_with("ERROR: Please run 'az login' to setup account. FAKE-TOKEN-LEAK");
    session.call(7, "jobs_list", json!({"path": "SECRET-PATH"}));
    let finished = session.finish();
    let everything = format!("{}\n{}", finished.stdout.join("\n"), finished.stderr);
    for secret in ["FAKE-TOKEN", "Bearer", "SECRET-GROUP", "SECRET-PATH", "bad gateway", "this is not json"] {
        assert!(!everything.contains(secret), "{secret:?} leaked: {everything}");
    }
    assert!(finished.stderr.lines().all(|line| line.starts_with("az-mcp-forwarder: ")), "{}", finished.stderr);
}

#[test]
fn a_notification_gets_no_reply_and_unknown_methods_are_json_rpc_errors() {
    let rig = Rig::standard();
    let mut session = rig.session();
    session.initialize("2025-06-18");
    session.notify("notifications/roots/list_changed");
    session.send(&json!({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 99, "reason": "test"}}));
    // The next line out answers the ping: the notifications produced nothing.
    let pong = session.request(2, "ping", json!({}));
    assert_eq!(pong["result"], json!({}));
    for method in ["resources/list", "prompts/list"] {
        let answer = session.request(3, method, json!({}));
        assert_eq!(answer["error"]["code"], json!(-32601), "{method}: {answer}");
    }
    let finished = session.finish();
    assert_eq!(finished.stdout.len(), 4, "initialize, ping and two errors, nothing else: {:?}", finished.stdout);
    assert!(rig.mock.requests().is_empty());
}

#[test]
fn a_missing_or_unusable_setting_exits_78_and_names_it() {
    let rig = Rig::standard();
    for (key, value) in [("URL", ""), ("TENANT", ""), ("AUDIENCE", ""), ("ALLOW_HTTP", "0"), ("TOOL_AUDIENCES", "nonsense")] {
        let finished = Session::start(&[], &rig.environment(&[(key, value)])).finish();
        assert_eq!(finished.code, Some(78), "{key}={value:?}: {}", finished.stderr);
        let named = if key == "ALLOW_HTTP" { "URL" } else { key };
        assert!(finished.stderr.contains(&format!("MALRUNAR_AZ_MCP_FORWARDER_{named}")), "{}", finished.stderr);
        assert!(finished.stdout.is_empty());
    }
    let finished = Session::start(&["--unknown"], &rig.environment(&[])).finish();
    assert_eq!(finished.code, Some(2));
    assert!(finished.stderr.contains("usage"));
}
