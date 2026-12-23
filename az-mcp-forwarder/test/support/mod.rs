//! Test rig: a mock MCP endpoint on 127.0.0.1 (std threads), a fake `az` shell script on PATH that records what it was asked for and prints a
//! fake token, and a driver that runs the real `az-mcp-forwarder` binary over stdio. No network beyond loopback, no real `az`, no cloud.
//! Everything the mock serves is made up for these tests.

#![allow(dead_code)]

use serde_json::{Value, json};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc::{Receiver, channel};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

pub const MAIN: &str = "api://main.example.invalid";
pub const FILES: &str = "api://files.example.invalid";
pub const JOBS: &str = "api://jobs.example.invalid";
pub const TENANT: &str = "tenant.example.invalid";
pub const FAR_FUTURE: u64 = 4_102_444_800;
const PREFIX: &str = "MALRUNAR_AZ_MCP_FORWARDER_";

static SERIAL: Mutex<()> = Mutex::new(());
static COUNTER: AtomicU64 = AtomicU64::new(0);

/// Tests run one at a time: writing an executable script while another test forks can fail the exec with "text file busy".
pub fn serial() -> MutexGuard<'static, ()> {
    SERIAL.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
}

pub const NAMES: [&str; 9] =
    ["list_things", "get_thing", "find_things", "denied_thing", "forbidden_thing", "files_broken", "files_garbled", "files_create", "jobs_slow"];

/// The mock endpoint's tool list. The key order inside a schema is deliberately not alphabetical: it must survive the forwarding.
pub fn tools_list() -> Value {
    let tools: Vec<Value> = NAMES
        .iter()
        .map(|name| json!({"name": name, "description": format!("The {name} tool."), "inputSchema": {"type": "object", "properties": {"zeta": {"type": "string"}, "alpha": {"type": "integer"}}}}))
        .collect();
    json!({"tools": tools})
}

// ---------------------------------------------------------------------------------------------------------------- the mock endpoint

pub struct Reply {
    pub status: u16,
    pub content_type: &'static str,
    pub body: String,
    pub delay: Duration,
}

impl Reply {
    /// One SSE frame.
    pub fn sse(status: u16, message: &Value) -> Reply {
        Reply { status, content_type: "text/event-stream", body: format!("event: message\ndata: {message}\n\n"), delay: Duration::ZERO }
    }
    pub fn json(status: u16, message: &Value) -> Reply {
        Reply { status, content_type: "application/json", body: message.to_string(), delay: Duration::ZERO }
    }
    pub fn raw(status: u16, content_type: &'static str, body: &str) -> Reply {
        Reply { status, content_type, body: body.to_string(), delay: Duration::ZERO }
    }
}

#[derive(Clone, Debug)]
pub struct Seen {
    pub path: String,
    pub headers: Vec<(String, String)>,
    pub body: Value,
}

impl Seen {
    pub fn header(&self, name: &str) -> Option<&str> {
        self.headers.iter().find(|(k, _)| k.eq_ignore_ascii_case(name)).map(|(_, v)| v.as_str())
    }
    pub fn method(&self) -> &str {
        self.body["method"].as_str().unwrap_or("")
    }
}

pub type Handler = Arc<dyn Fn(&Value) -> Reply + Send + Sync>;

pub struct Mock {
    port: u16,
    seen: Arc<Mutex<Vec<Seen>>>,
}

impl Mock {
    pub fn start(handler: Handler) -> Mock {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind");
        let port = listener.local_addr().unwrap().port();
        let seen: Arc<Mutex<Vec<Seen>>> = Arc::new(Mutex::new(Vec::new()));
        let record = seen.clone();
        std::thread::spawn(move || {
            for stream in listener.incoming().flatten() {
                let (handler, record) = (handler.clone(), record.clone());
                std::thread::spawn(move || serve(stream, handler, record));
            }
        });
        Mock { port, seen }
    }
    pub fn url(&self) -> String {
        format!("http://127.0.0.1:{}/api/mcp", self.port)
    }
    pub fn requests(&self) -> Vec<Seen> {
        self.seen.lock().unwrap().clone()
    }
}

fn serve(stream: TcpStream, handler: Handler, record: Arc<Mutex<Vec<Seen>>>) {
    let Ok(clone) = stream.try_clone() else { return };
    let mut reader = BufReader::new(clone);
    let mut request_line = String::new();
    if reader.read_line(&mut request_line).unwrap_or(0) == 0 {
        return;
    }
    let path = request_line.split_whitespace().nth(1).unwrap_or("").to_string();
    let mut headers = Vec::new();
    let mut length = 0usize;
    loop {
        let mut line = String::new();
        if reader.read_line(&mut line).unwrap_or(0) == 0 {
            return;
        }
        let line = line.trim_end().to_string();
        if line.is_empty() {
            break;
        }
        if let Some((name, value)) = line.split_once(':') {
            if name.eq_ignore_ascii_case("content-length") {
                length = value.trim().parse().unwrap_or(0);
            }
            headers.push((name.trim().to_string(), value.trim().to_string()));
        }
    }
    let mut body = vec![0u8; length];
    if reader.read_exact(&mut body).is_err() {
        return;
    }
    let message: Value = serde_json::from_slice(&body).unwrap_or(Value::Null);
    record.lock().unwrap().push(Seen { path, headers, body: message.clone() });
    let reply = handler(&message);
    std::thread::sleep(reply.delay);
    let head = format!(
        "HTTP/1.1 {} Status\r\nContent-Type: {}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        reply.status,
        reply.content_type,
        reply.body.len()
    );
    let mut stream = stream;
    let _ = stream.write_all(head.as_bytes());
    let _ = stream.write_all(reply.body.as_bytes());
    let _ = stream.flush();
    let _ = stream.shutdown(std::net::Shutdown::Both);
}

/// An endpoint that answers the handshake, the listing and tools/call, with a few tool names that pick an unusual answer.
pub fn endpoint() -> Handler {
    Arc::new(move |request: &Value| {
        let id = request["id"].clone();
        let envelope = |result: Value| json!({"jsonrpc": "2.0", "id": id, "result": result});
        match request["method"].as_str().unwrap_or("") {
            "initialize" => Reply::sse(
                200,
                &envelope(json!({"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "mock", "version": "1"}})),
            ),
            "tools/list" => Reply::sse(200, &envelope(tools_list())),
            "tools/call" => {
                let name = request["params"]["name"].as_str().unwrap_or("").to_string();
                match name.as_str() {
                    "get_thing" => Reply::json(200, &envelope(json!({"content": [{"type": "text", "text": "plain"}]}))),
                    "find_things" => Reply::raw(202, "application/json", ""),
                    "denied_thing" => Reply::sse(401, &json!({"jsonrpc": "2.0", "id": id, "error": {"code": -32001, "message": "not approved yet"}})),
                    "forbidden_thing" => Reply::raw(401, "text/plain", ""),
                    "files_broken" => Reply::raw(502, "text/html", "<html>bad gateway</html>"),
                    "files_garbled" => Reply::raw(200, "text/plain", "this is not json"),
                    "files_create" => Reply::sse(
                        200,
                        &envelope(json!({"content": [{"type": "text", "text": "created"}], "structuredContent": {"id": "abc", "n": [1, 2]}, "isError": true})),
                    ),
                    "jobs_slow" => {
                        let mut slow = Reply::sse(200, &envelope(json!({"content": [{"type": "text", "text": "late"}]})));
                        slow.delay = Duration::from_millis(2500);
                        slow
                    }
                    other => Reply::sse(200, &envelope(json!({"content": [{"type": "text", "text": format!("called {other}")}]}))),
                }
            }
            _ => Reply::raw(202, "application/json", ""),
        }
    })
}

// ---------------------------------------------------------------------------------------------------------------- the rig

pub struct Rig {
    _guard: MutexGuard<'static, ()>,
    pub dir: PathBuf,
    pub mock: Mock,
}

const FAKE_AZ: &str = r#"#!/bin/sh
# Records its arguments, then fails (if the "fail" file exists) or prints a fake token for the --resource it was asked for.
dir="${0%/*}"
echo "$*" >> "$dir/az.log"
resource=""
while [ $# -gt 0 ]; do
  case "$1" in --resource) resource="$2"; shift;; esac
  shift
done
if [ -f "$dir/fail" ]; then
  while IFS= read -r line; do echo "$line" >&2; done < "$dir/fail"
  exit 1
fi
read -r exp < "$dir/exp"
printf '{"accessToken":"FAKE-TOKEN-%s","expiresOn":"2099-01-01 00:00:00.000000","expires_on":%s,"tokenType":"Bearer"}\n' "$resource" "$exp"
"#;

impl Rig {
    pub fn standard() -> Rig {
        let guard = serial();
        let dir = std::env::temp_dir().join(format!("az-mcp-forwarder-test-{}-{}", std::process::id(), COUNTER.fetch_add(1, Ordering::SeqCst)));
        std::fs::create_dir_all(&dir).unwrap();
        let script = dir.join("az");
        std::fs::write(&script, FAKE_AZ).unwrap();
        std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();
        std::fs::write(dir.join("exp"), format!("{FAR_FUTURE}\n")).unwrap();
        Rig { _guard: guard, dir, mock: Mock::start(endpoint()) }
    }

    pub fn set_expiry(&self, epoch_seconds: u64) {
        std::fs::write(self.dir.join("exp"), format!("{epoch_seconds}\n")).unwrap();
    }
    pub fn fail_with(&self, stderr: &str) {
        std::fs::write(self.dir.join("fail"), format!("{stderr}\n")).unwrap();
    }
    pub fn stop_failing(&self) {
        let _ = std::fs::remove_file(self.dir.join("fail"));
    }
    pub fn remove_az(&self) {
        std::fs::remove_file(self.dir.join("az")).unwrap();
    }
    pub fn now() -> u64 {
        SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs()
    }

    /// Every `az` invocation so far, as the argument line it got.
    pub fn az_calls(&self) -> Vec<String> {
        std::fs::read_to_string(self.dir.join("az.log")).unwrap_or_default().lines().map(String::from).collect()
    }
    /// The `--resource` of every `az` invocation, in order.
    pub fn az_resources(&self) -> Vec<String> {
        self.az_calls()
            .iter()
            .map(|line| {
                let words: Vec<&str> = line.split_whitespace().collect();
                let at = words.iter().position(|w| *w == "--resource").expect("--resource");
                words[at + 1].to_string()
            })
            .collect()
    }

    /// A complete, valid environment for the binary; `extra` entries (settings without the prefix) override it.
    pub fn environment(&self, extra: &[(&str, &str)]) -> Vec<(String, String)> {
        let mut settings: Vec<(&str, String)> = vec![
            ("URL", self.mock.url()),
            ("ALLOW_HTTP", "1".into()),
            ("TENANT", TENANT.into()),
            ("AUDIENCE", MAIN.into()),
            ("TOOL_AUDIENCES", format!("files_={FILES},jobs_={JOBS}")),
        ];
        for (key, value) in extra {
            settings.retain(|(k, _)| k != key);
            settings.push((key, value.to_string()));
        }
        let mut environment = vec![("PATH".to_string(), self.dir.display().to_string())];
        environment.extend(settings.into_iter().map(|(k, v)| (format!("{PREFIX}{k}"), v)));
        environment
    }

    pub fn session(&self) -> Session {
        self.session_with(&[])
    }
    pub fn session_with(&self, extra: &[(&str, &str)]) -> Session {
        Session::start(&[], &self.environment(extra))
    }
}

impl Drop for Rig {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

// ---------------------------------------------------------------------------------------------------------------- the driver

pub struct Session {
    child: Child,
    stdin: Option<ChildStdin>,
    lines: Receiver<String>,
    stderr: Option<std::thread::JoinHandle<String>>,
    pub seen: Vec<String>,
}

pub struct Finished {
    pub stdout: Vec<String>,
    pub stderr: String,
    pub code: Option<i32>,
}

impl Session {
    pub fn start(args: &[&str], environment: &[(String, String)]) -> Session {
        let mut command = Command::new(env!("CARGO_BIN_EXE_az-mcp-forwarder"));
        command.args(args).env_clear().stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped());
        for (key, value) in environment {
            command.env(key, value);
        }
        let mut child = command.spawn().expect("spawn az-mcp-forwarder");
        let stdout = child.stdout.take().unwrap();
        let mut stderr = child.stderr.take().unwrap();
        let (sender, lines) = channel();
        std::thread::spawn(move || {
            for line in BufReader::new(stdout).lines().map_while(Result::ok) {
                if sender.send(line).is_err() {
                    break;
                }
            }
        });
        let stderr = std::thread::spawn(move || {
            let mut text = String::new();
            let _ = stderr.read_to_string(&mut text);
            text
        });
        let stdin = child.stdin.take();
        Session { child, stdin, lines, stderr: Some(stderr), seen: Vec::new() }
    }

    pub fn send(&mut self, message: &Value) {
        let stdin = self.stdin.as_mut().expect("stdin open");
        writeln!(stdin, "{message}").expect("write");
        stdin.flush().expect("flush");
    }

    pub fn recv(&mut self) -> Value {
        let line = self.lines.recv_timeout(Duration::from_secs(20)).expect("an answer within 20 s");
        self.seen.push(line.clone());
        serde_json::from_str(&line).expect("one JSON object per line")
    }

    pub fn request(&mut self, id: u64, method: &str, params: Value) -> Value {
        self.send(&json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}));
        let answer = self.recv();
        assert_eq!(answer["id"], json!(id), "the answer is for the request: {answer}");
        answer
    }

    pub fn notify(&mut self, method: &str) {
        self.send(&json!({"jsonrpc": "2.0", "method": method}));
    }

    pub fn initialize(&mut self, version: &str) -> Value {
        let answer = self.request(1, "initialize", json!({"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}));
        self.notify("notifications/initialized");
        answer
    }

    pub fn call(&mut self, id: u64, name: &str, arguments: Value) -> Value {
        self.request(id, "tools/call", json!({"name": name, "arguments": arguments}))
    }

    /// Close stdin, wait for the process to end (killing it after 10 s) and return everything it wrote.
    pub fn finish(mut self) -> Finished {
        drop(self.stdin.take());
        let deadline = Instant::now() + Duration::from_secs(10);
        let code = loop {
            match self.child.try_wait().expect("wait") {
                Some(status) => break status.code(),
                None if Instant::now() > deadline => {
                    let _ = self.child.kill();
                    let _ = self.child.wait();
                    break None;
                }
                None => std::thread::sleep(Duration::from_millis(20)),
            }
        };
        while let Ok(line) = self.lines.recv_timeout(Duration::from_millis(200)) {
            self.seen.push(line);
        }
        let stderr = self.stderr.take().unwrap().join().unwrap_or_default();
        Finished { stdout: std::mem::take(&mut self.seen), stderr, code }
    }
}
