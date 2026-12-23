//! Every setting comes from a `MALRUNAR_AZ_MCP_FORWARDER_*` variable. Nothing about a deployment is built in: the address, the tenant and the
//! audience have no default, and a missing or unusable setting is reported by name.

use std::time::Duration;

const PREFIX: &str = "MALRUNAR_AZ_MCP_FORWARDER_";
const DEFAULT_TIMEOUT: Duration = Duration::from_secs(60);
pub const DEFAULT_SERVER_NAME: &str = "az-mcp-forwarder";
pub const DEFAULT_INSTRUCTIONS: &str = "Tools forwarded from a remote MCP server. Some of them may change real data. Every call runs as the identity of the Azure CLI sign-in on this host, with that identity's own permissions; this server adds no permission of its own.";
pub const DEFAULT_SIGNIN_HINT: &str = "run `az login` where this server runs";

#[derive(Debug, Clone)]
pub struct Settings {
    /// The remote MCP endpoint every request is posted to.
    pub url: String,
    /// The Entra tenant the tokens are asked for.
    pub tenant: String,
    /// The audience (`az account get-access-token --resource`) of everything that no prefix rule covers.
    pub audience: String,
    /// `(tool name prefix, audience)`: the longest matching prefix wins.
    pub tool_audiences: Vec<(String, String)>,
    pub server_name: String,
    pub instructions: String,
    /// What a `signed_out` failure tells the reader to do.
    pub signin_hint: String,
    /// A tool `--check` requires the listing to contain.
    pub check_tool: Option<String>,
    pub timeout: Duration,
}

impl Settings {
    pub fn from_env() -> Result<Settings, String> {
        Settings::from_lookup(|name| std::env::var(name).ok())
    }

    /// `lookup` answers a full variable name; an empty or blank value counts as not set.
    pub fn from_lookup(lookup: impl Fn(&str) -> Option<String>) -> Result<Settings, String> {
        let optional = |key: &str| lookup(&format!("{PREFIX}{key}")).map(|v| v.trim().to_string()).filter(|v| !v.is_empty());
        let required = |key: &str| optional(key).ok_or_else(|| format!("{PREFIX}{key} is not set"));

        let url = required("URL")?;
        let allow_http = optional("ALLOW_HTTP").is_some_and(|v| v == "1");
        let scheme = url.to_ascii_lowercase();
        if !(scheme.starts_with("https://") || (allow_http && scheme.starts_with("http://"))) {
            return Err(format!("{PREFIX}URL must be an https:// URL"));
        }
        let tenant = required("TENANT")?;
        if tenant.starts_with('-') || !tenant.chars().all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '.') {
            return Err(format!("{PREFIX}TENANT must be a tenant id or domain name"));
        }
        let audience = required("AUDIENCE")?;
        if !is_argument(&audience) {
            return Err(format!("{PREFIX}AUDIENCE must be one resource identifier"));
        }
        let mut tool_audiences = Vec::new();
        for entry in optional("TOOL_AUDIENCES").unwrap_or_default().split(|c: char| c == ',' || c.is_whitespace()).filter(|e| !e.is_empty()) {
            match entry.split_once('=') {
                Some((prefix, audience)) if !prefix.is_empty() && is_argument(audience) => tool_audiences.push((prefix.to_string(), audience.to_string())),
                _ => return Err(format!("{PREFIX}TOOL_AUDIENCES must be a list of prefix=audience entries")),
            }
        }
        let timeout = match optional("TIMEOUT_MS") {
            None => DEFAULT_TIMEOUT,
            Some(text) => match text.parse::<u64>() {
                Ok(milliseconds) if milliseconds > 0 => Duration::from_millis(milliseconds),
                _ => return Err(format!("{PREFIX}TIMEOUT_MS must be a positive number of milliseconds")),
            },
        };
        Ok(Settings {
            url,
            tenant,
            audience,
            tool_audiences,
            server_name: optional("SERVER_NAME").unwrap_or_else(|| DEFAULT_SERVER_NAME.to_string()),
            instructions: optional("INSTRUCTIONS").unwrap_or_else(|| DEFAULT_INSTRUCTIONS.to_string()),
            signin_hint: optional("SIGNIN_HINT").unwrap_or_else(|| DEFAULT_SIGNIN_HINT.to_string()),
            check_tool: optional("CHECK_TOOL"),
            timeout,
        })
    }

    /// The audience for a tool call, chosen by the tool name's prefix.
    pub fn audience_for_tool(&self, name: &str) -> &str {
        self.tool_audiences
            .iter()
            .filter(|(prefix, _)| name.starts_with(prefix.as_str()))
            .max_by_key(|(prefix, _)| prefix.len())
            .map_or(self.audience.as_str(), |(_, audience)| audience.as_str())
    }
}

/// A value that is passed to `az` as one argument: not empty, no blanks, and not something `az` would read as an option.
fn is_argument(value: &str) -> bool {
    !value.is_empty() && !value.starts_with('-') && !value.chars().any(|c| c.is_whitespace() || c.is_control())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    fn settings(entries: &[(&str, &str)]) -> Result<Settings, String> {
        let map: HashMap<String, String> = entries.iter().map(|(k, v)| (format!("{PREFIX}{k}"), v.to_string())).collect();
        Settings::from_lookup(|name| map.get(name).cloned())
    }

    const REQUIRED: [(&str, &str); 3] = [("URL", "https://example.test/api/mcp"), ("TENANT", "tenant.example.test"), ("AUDIENCE", "api://main")];

    #[test]
    fn each_required_setting_is_reported_by_name() {
        for missing in ["URL", "TENANT", "AUDIENCE"] {
            let entries: Vec<(&str, &str)> = REQUIRED.iter().copied().filter(|(k, _)| *k != missing).collect();
            assert_eq!(settings(&entries).unwrap_err(), format!("{PREFIX}{missing} is not set"));
        }
        let built = settings(&REQUIRED).unwrap();
        assert_eq!(built.server_name, DEFAULT_SERVER_NAME);
        assert_eq!(built.instructions, DEFAULT_INSTRUCTIONS);
        assert_eq!(built.timeout, DEFAULT_TIMEOUT);
        assert!(built.tool_audiences.is_empty() && built.check_tool.is_none());
    }

    #[test]
    fn only_https_is_accepted_unless_http_is_allowed() {
        let with = |url: &str, allow: &str| settings(&[("URL", url), ("TENANT", "t"), ("AUDIENCE", "a"), ("ALLOW_HTTP", allow)]);
        assert!(with("HTTPS://example.test/", "").is_ok());
        assert!(with("http://127.0.0.1:1/", "").is_err());
        assert!(with("http://127.0.0.1:1/", "true").is_err());
        assert!(with("http://127.0.0.1:1/", "1").is_ok());
        assert!(with("ftp://example.test/", "1").is_err());
        assert!(with("example.test/api/mcp", "1").is_err());
    }

    #[test]
    fn values_that_az_would_read_as_options_are_refused() {
        let with = |key: &str, value: &str| {
            let mut entries: Vec<(&str, &str)> = REQUIRED.iter().copied().filter(|(k, _)| *k != key).collect();
            entries.push((key, value));
            settings(&entries)
        };
        for bad in ["--debug", "two words", "a_b", "x;y"] {
            assert!(with("TENANT", bad).is_err(), "{bad}");
        }
        for bad in ["--debug", "two words"] {
            assert!(with("AUDIENCE", bad).is_err(), "{bad}");
        }
        for bad in ["x", "=a", "x=", "x=--debug"] {
            assert!(with("TOOL_AUDIENCES", bad).is_err(), "{bad}");
        }
        for bad in ["0", "-1", "soon"] {
            assert!(with("TIMEOUT_MS", bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn the_audience_follows_the_longest_matching_tool_name_prefix() {
        let mut entries = REQUIRED.to_vec();
        entries.push(("TOOL_AUDIENCES", "files_=api://files, files_archive_=api://archive\n jobs_=api://jobs"));
        let built = settings(&entries).unwrap();
        assert_eq!(built.audience_for_tool("list_things"), "api://main");
        assert_eq!(built.audience_for_tool("files_list"), "api://files");
        assert_eq!(built.audience_for_tool("files_archive_list"), "api://archive");
        assert_eq!(built.audience_for_tool("jobs_run"), "api://jobs");
        assert_eq!(built.audience_for_tool("my_files_thing"), "api://main");
        assert_eq!(built.audience_for_tool(""), "api://main");
    }
}
