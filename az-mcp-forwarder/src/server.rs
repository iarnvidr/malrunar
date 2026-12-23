//! The MCP server: `initialize` is answered here, `tools/list` and `tools/call` are forwarded to the remote endpoint with the audience's token.
//!
//! Stateless and a pure forwarder: no tool table of its own (the list is always the endpoint's own, fetched on every request, never cached),
//! results are passed through as the endpoint sent them (content, isError, structuredContent), and the endpoint's own JSON-RPC errors are
//! handed on as errors. What this process adds is only its failures (`signed_out`, `az_unavailable`, `upstream_*`): a tool call gets a result
//! with isError and `code: sentence`; a listing, which has no result to put it in, gets a JSON-RPC error with the same text.

use crate::upstream::{Fail, Failure, Upstream};
use rmcp::{ErrorData as McpError, RoleServer, ServerHandler, model::*, service::RequestContext};
use serde_json::{Value, json};
use std::borrow::Cow;
use std::sync::Arc;

#[derive(Clone)]
pub struct Forwarder {
    upstream: Arc<Upstream>,
}

impl Forwarder {
    pub fn new(upstream: Arc<Upstream>) -> Self {
        Forwarder { upstream }
    }
}

/// The endpoint's own JSON-RPC error, as ours.
fn rpc_error(code: i32, message: String, data: Option<Value>) -> McpError {
    McpError::new(ErrorCode(code), message, data)
}

impl ServerHandler for Forwarder {
    fn get_info(&self) -> ServerConfig {
        let mut capabilities = ServerCapabilities::builder().enable_tools().build();
        let mut tools = ToolsCapability::default();
        tools.list_changed = Some(false);
        capabilities.tools = Some(tools);
        let settings = &self.upstream.settings;
        InitializeResult::new(capabilities)
            .with_server_info(Implementation::new(settings.server_name.clone(), env!("CARGO_PKG_VERSION")))
            .with_instructions(settings.instructions.clone())
    }

    /// The released protocol versions this forwarder has been used with; it claims no newer one.
    fn supported_protocol_versions(&self) -> Cow<'static, [ProtocolVersion]> {
        Cow::Owned(vec![ProtocolVersion::V_2025_11_25, ProtocolVersion::V_2025_06_18, ProtocolVersion::V_2025_03_26, ProtocolVersion::V_2024_11_05])
    }

    async fn list_tools(&self, request: Option<PaginatedRequestParams>, _context: RequestContext<RoleServer>) -> Result<ListToolsResult, McpError> {
        let params = match request.and_then(|r| r.cursor) {
            Some(cursor) => json!({"cursor": cursor}),
            None => json!({}),
        };
        let local = |fail: Fail| McpError::internal_error(self.upstream.text(fail), Some(json!({"code": fail.code()})));
        match self.upstream.call(&self.upstream.settings.audience, "tools/list", params).await {
            Ok(result) => serde_json::from_value::<ListToolsResult>(result).map_err(|_| local(Fail::UpstreamBadResponse)),
            Err(Failure::Rpc { code, message, data }) => Err(rpc_error(code, message, data)),
            Err(Failure::Local(fail)) => Err(local(fail)),
        }
    }

    async fn call_tool(&self, request: CallToolRequestParams, _context: RequestContext<RoleServer>) -> Result<CallToolResponse, McpError> {
        let audience = self.upstream.settings.audience_for_tool(&request.name).to_string();
        let mut params = serde_json::Map::new();
        params.insert("name".into(), json!(request.name));
        if let Some(arguments) = request.arguments {
            params.insert("arguments".into(), Value::Object(arguments));
        }
        let failed = |fail: Fail| Ok(CallToolResponse::Complete(CallToolResult::error(vec![ContentBlock::text(self.upstream.text(fail))])));
        match self.upstream.call(&audience, "tools/call", Value::Object(params)).await {
            Ok(result) => match serde_json::from_value::<CallToolResult>(result) {
                Ok(result) => Ok(CallToolResponse::Complete(result)),
                Err(_) => failed(Fail::UpstreamBadResponse),
            },
            Err(Failure::Rpc { code, message, data }) => Err(rpc_error(code, message, data)),
            Err(Failure::Local(fail)) => failed(fail),
        }
    }
}
