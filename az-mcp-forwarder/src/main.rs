//! `az-mcp-forwarder`: a stdio MCP server that forwards `tools/list` and `tools/call` to a remote HTTPS MCP endpoint, with a per-request
//! access token from the Azure CLI sign-in of the host it runs on. See README.md for the settings.
//!
//!     az-mcp-forwarder            speak MCP on stdin/stdout
//!     az-mcp-forwarder --check    initialize and list the tools against the endpoint, print one JSON line; calls no tool
//!
//! Exit status: 0 done, 1 the check or the session failed, 2 a bad argument, 78 a missing or unusable setting.

mod az;
mod config;
mod server;
mod upstream;

use config::Settings;
use rmcp::{ServiceExt, transport::stdio};
use serde_json::{Value, json};
use std::process::ExitCode;
use std::sync::Arc;
use upstream::{Failure, Upstream};

/// The exit status for a configuration error (EX_CONFIG).
const EXIT_CONFIG: u8 = 78;

/// `--check`: the handshake against the endpoint and nothing else (no tool is called, so it is safe wherever a sign-in exists).
async fn check(upstream: &Upstream) -> Result<Value, String> {
    let describe = |failure: Failure| match failure {
        Failure::Local(fail) => upstream.text(fail),
        Failure::Rpc { code, message, .. } => format!("the remote MCP server answered with JSON-RPC error {code}: {message}"),
    };
    let settings = &upstream.settings;
    let handshake =
        json!({"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "az-mcp-forwarder-check", "version": env!("CARGO_PKG_VERSION")}});
    let initialized = upstream.call(&settings.audience, "initialize", handshake).await.map_err(describe)?;
    if initialized.get("serverInfo").is_none() {
        return Err("the remote server's initialize answer has no serverInfo".to_string());
    }
    let listing = upstream.call(&settings.audience, "tools/list", json!({})).await.map_err(describe)?;
    let tools = listing.get("tools").and_then(Value::as_array).ok_or("the remote server's tools/list answer has no tools")?;
    if let Some(expected) = &settings.check_tool
        && !tools.iter().any(|t| t.get("name").and_then(Value::as_str) == Some(expected.as_str()))
    {
        return Err(format!("the remote server did not list the tool named by MALRUNAR_AZ_MCP_FORWARDER_CHECK_TOOL ({expected})"));
    }
    Ok(json!({"server": settings.server_name, "toolCount": tools.len()}))
}

#[tokio::main]
async fn main() -> ExitCode {
    let arguments: Vec<String> = std::env::args().skip(1).collect();
    let check_only = match arguments.as_slice() {
        [] => false,
        [flag] if flag == "--check" => true,
        _ => {
            eprintln!("usage: az-mcp-forwarder [--check]");
            return ExitCode::from(2);
        }
    };
    let upstream = match Settings::from_env().and_then(Upstream::new) {
        Ok(upstream) => Arc::new(upstream),
        Err(problem) => {
            eprintln!("az-mcp-forwarder: configuration error: {problem}");
            return ExitCode::from(EXIT_CONFIG);
        }
    };
    if check_only {
        return match check(&upstream).await {
            Ok(line) => {
                println!("{line}");
                ExitCode::SUCCESS
            }
            Err(problem) => {
                eprintln!("az-mcp-forwarder --check: {problem}");
                ExitCode::from(1)
            }
        };
    }
    let running = match server::Forwarder::new(upstream).serve(stdio()).await {
        Ok(running) => running,
        Err(problem) => {
            eprintln!("az-mcp-forwarder: could not start: {problem}");
            return ExitCode::from(1);
        }
    };
    let _ = running.waiting().await;
    ExitCode::SUCCESS
}
