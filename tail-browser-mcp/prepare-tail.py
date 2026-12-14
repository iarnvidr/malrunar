#!/usr/bin/env python3
"""Patch pinned Tail browser MCP (the checkout given as argv[1]) with the malrunar adapter changes.

usage: prepare-tail.py <tail-checkout> <browser-id>

browser-actions.ts (next to this script) is copied into the extension.
"""
import json
from pathlib import Path
import re
import shutil
import sys

root = Path(sys.argv[1])
browser_id = sys.argv[2]
if not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', browser_id):
    raise SystemExit('browser id must match [A-Za-z0-9_.-]{1,64}')
manifest = root / 'firefox-extension/manifest.json'
data = json.loads(manifest.read_text())
data['version'] = '2.0.23.4'
# The extension must reach its loopback health probe before any site is approved.
data['permissions'].append('http://127.0.0.1/*')
# Page access, tab screenshots and pages other than http(s) all need the one broad host permission. It is
# requested with the extension instead of in a dialog the first time a tool needs it: a dialog on a desktop
# nobody watches is a dead end for an agent. (The per-site approval UI stays for a browser without it.)
data['permissions'].append('<all_urls>')
data['optional_permissions'] = [p for p in data['optional_permissions'] if p != '<all_urls>'] + ['cookies']
manifest.write_text(json.dumps(data, indent=2) + '\n')


def replace(path, old, new):
    contents = path.read_text()
    if contents.count(old) != 1:
        raise SystemExit(f'Tail source changed: expected one match in {path.name}')
    path.write_text(contents.replace(old, new))


# Machine-readable metadata preserves titles/URLs containing commas or newlines.
replace(root / 'mcp-server/mcp-tools.ts',
        'content: [paginationInfo, ...tabContent],',
        'content: [paginationInfo, ...tabContent],\n'
        '        structuredContent: { tabs: paginatedTabs, total: totalTabs, hasMore },')
replace(root / 'firefox-extension/extension-config.ts',
        'config.browserId = generateBrowserId();',
        f'config.browserId = {json.dumps(browser_id)};')
# Allow the existing browser_navigate tool to use tabs.update, including from
# about:newtab. It needs no page script and still checks the destination deny list.
replace(root / 'common/server-messages.ts',
        'cmd: "open-tab";\n  url: string;',
        'cmd: "open-tab";\n  url: string;\n  tabId?: number;')
replace(root / 'mcp-server/mcp-tools.ts',
        '{ browserId: browserIdSchema, url: z.string() },\n    async ({ browserId, url }) => {',
        '{ browserId: browserIdSchema, url: z.string(), tabId: z.number().optional() },\n'
        '    async ({ browserId, url, tabId }) => {')
replace(root / 'mcp-server/mcp-tools.ts',
        'browserApi.openTab(id, url);', 'browserApi.openTab(id, url, tabId);')
replace(root / 'mcp-server/browser-api.ts',
        'url: string\n  ): Promise<number | undefined>',
        'url: string,\n    tabId?: number\n  ): Promise<number | undefined>')
replace(root / 'mcp-server/browser-api.ts',
        '{ cmd: "open-tab", url },', '{ cmd: "open-tab", url, tabId },')
replace(root / 'firefox-extension/message-handler.ts',
        'this.openUrl(req.correlationId, req.url);',
        'this.openUrl(req.correlationId, req.url, req.tabId);')
replace(root / 'firefox-extension/message-handler.ts',
        'if ("tabId" in req) {',
        'if ("tabId" in req && req.tabId !== undefined) {')
replace(root / 'firefox-extension/message-handler.ts',
        'private async openUrl(correlationId: string, url: string): Promise<void>',
        'private async openUrl(correlationId: string, url: string, tabId?: number): Promise<void>')
replace(root / 'firefox-extension/message-handler.ts',
        'const tab = await browser.tabs.create({\n      url,\n    });',
        'const tab = tabId === undefined\n'
        '      ? await browser.tabs.create({ url })\n'
        '      : await browser.tabs.update(tabId, { url });')
# Keep upstream's per-site approval UI and the domain deny list unchanged.


def replace_span(path, start, end, new):
    """Replace the text from `start` up to (not including) `end`; both markers must occur exactly once."""
    contents = path.read_text()
    if contents.count(start) != 1 or contents.count(end) != 1 or contents.index(start) > contents.index(end):
        raise SystemExit(f'Tail source changed: markers not found once, in order, in {path.name}')
    a, b = contents.index(start), contents.index(end)
    path.write_text(contents[:a] + new + contents[b:])


# 1. `new URL("about:newtab").origin` is the string "null", so upstream asked Firefox for the origin
# permission "null/*" and every read, evaluation and screenshot of an about:, data:, view-source: or other
# page without an origin failed with a TypeError from the permissions API. Decide from the URL scheme first,
# accept a granted <all_urls> without asking for anything, and offer the per-site dialog for http(s) only.
access = root / 'firefox-extension/tab-page-access.ts'
replace_span(access, 'async function checkForUrlPermission(url: string | undefined): Promise<void> {',
             'export const CAPTURE_PERMISSION_ORIGIN', '''// Pages a page script can run in: web pages, local files and a blank page. Everything else (about:,
// moz-extension:, view-source:, data:, chrome:, ...) is refused by Firefox for any extension.
export function isScriptableUrl(url: string): boolean {
  return /^(https?|file|ftp):/i.test(url) || /^about:blank(#.*)?$/i.test(url);
}

export async function checkForUrlPermission(url: string | undefined): Promise<void> {
  if (!url) {
    throw new Error("Tab has no URL — cannot access page content");
  }
  if (!isScriptableUrl(url)) {
    throw new Error(
      `Page scripts cannot run in this page (${url.split(/[?#]/)[0].slice(0, 80)}): Firefox does not let extensions read or change pages that are not web pages or local files. Navigate the tab to a web page, or use a screenshot.`
    );
  }
  // One granted <all_urls> covers every page; there is nothing to ask for.
  if (await browser.permissions.contains({ origins: ["<all_urls>"] })) return;
  if (!/^https?:/i.test(url)) {
    throw new Error(
      'Reading this page needs the "access data for all websites" permission, which has not been granted to the Tail extension.'
    );
  }

  const origin = new URL(url).origin;
  const granted = await browser.permissions.contains({
    origins: [`${origin}/*`],
  });

  if (!granted) {
    const optionsUrl = browser.runtime.getURL("options.html");
    const urlWithParams = `${optionsUrl}?requestUrl=${encodeURIComponent(url)}`;
    await browser.tabs.create({ url: urlWithParams });
    throw new Error(
      `The user has not yet granted permission to access the domain "${origin}". A dialog is now being opened to request permission. If the user grants permission, you can try the request again.`
    );
  }
}

''')
# get-tab-content has its own copy of the check; it gets the same logic.
handler = root / 'firefox-extension/message-handler.ts'
replace_span(handler, '  private async checkForUrlPermission(url: string | undefined): Promise<void> {',
             '  private async checkForGlobalPermission(', '''  private async checkForUrlPermission(url: string | undefined): Promise<void> {
    await checkPageUrlPermission(url);
  }

''')
replace(handler, '  ensureTabPageAccess,\n  executeInTab,',
        '  checkForUrlPermission as checkPageUrlPermission,\n  ensureTabPageAccess,\n  executeInTab,')

# 2. The `browser-action` command, end to end: server message, extension message, tool id and settings
# entry, extension handler, server method and MCP tool. It gives the client the extension's own window and
# tab ids, window and history control and cookie metadata (see browser-actions.ts).
shutil.copy(Path(__file__).resolve().parent / 'browser-actions.ts', root / 'firefox-extension/browser-actions.ts')
replace(root / 'common/server-messages.ts', 'export type ServerMessage =\n',
        'export interface BrowserActionServerMessage extends ServerMessageBase {\n'
        '  cmd: "browser-action";\n  action: string;\n  params?: Record<string, unknown>;\n}\n\n'
        'export type ServerMessage =\n')
replace(root / 'common/server-messages.ts', '  | SetViewportSizeServerMessage;',
        '  | SetViewportSizeServerMessage\n  | BrowserActionServerMessage;')
replace(root / 'common/extension-messages.ts', 'export type ExtensionMessage =\n',
        'export interface BrowserActionExtensionMessage extends ExtensionMessageBase {\n'
        '  resource: "browser-action-result";\n  result: unknown;\n}\n\n'
        'export type ExtensionMessage =\n')
replace(root / 'common/extension-messages.ts', '  | SetViewportSizeExtensionMessage;',
        '  | SetViewportSizeExtensionMessage\n  | BrowserActionExtensionMessage;')
config = root / 'firefox-extension/extension-config.ts'
replace(config, '  "set-viewport-size": "set-viewport-size-in-tab",\n',
        '  "set-viewport-size": "set-viewport-size-in-tab",\n  "browser-action": "browser-action",\n')
replace(config, '''for testing responsive layouts"
  }
];''', '''for testing responsive layouts"
  },
  {
    id: "browser-action",
    name: "Windows, Tab Control and Cookies",
    description: "Allows the MCP server to list and control browser windows, move tabs through their history, reload them and read cookie metadata"
  }
];''')
replace(handler, 'import { WebsocketClient } from "./client";',
        'import { WebsocketClient } from "./client";\nimport { runBrowserAction } from "./browser-actions";')
replace(handler, '      default:\n        const _exhaustiveCheck: never = req;',
        '      case "browser-action":\n'
        '        await this.client.sendResourceToServer({\n'
        '          resource: "browser-action-result",\n'
        '          correlationId: req.correlationId,\n'
        '          result: await runBrowserAction(req.action, req.params ?? {}),\n'
        '        });\n'
        '        break;\n'
        '      default:\n        const _exhaustiveCheck: never = req;')
replace(root / 'mcp-server/browser-api.ts', '  async evaluateScript(\n    browserId: string,',
        '  async browserAction(\n    browserId: string,\n    action: string,\n    params?: Record<string, unknown>\n  ): Promise<unknown> {\n'
        '    const message = await this.sendAndWaitForResponse(\n      browserId,\n'
        '      { cmd: "browser-action", action, params },\n      "browser-action-result",\n      SCRIPT_RESPONSE_TIMEOUT_MS\n    );\n'
        '    return message.result;\n  }\n\n  async evaluateScript(\n    browserId: string,')
replace(root / 'mcp-server/mcp-tools.ts', '  return mcpServer;\n}', '''  mcpServer.tool(
    "browser-action",
    "Window and tab control that needs no page access. action is one of: windows, get-tab, focus-tab, create-tab, update-tab, reload, back, forward, create-window, update-window, close-window, check-access, cookies, version. Returns JSON.",
    {
      browserId: browserIdSchema,
      action: z.string().max(40),
      params: z.record(z.string(), z.unknown()).optional(),
    },
    async ({ browserId, action, params }) => {
      const id = browserApi.resolveBrowserId(browserId);
      const result = await browserApi.browserAction(id, action, params);
      return {
        content: [{ type: "text", text: JSON.stringify(result ?? null) }],
      };
    }
  );

  return mcpServer;
}''')

# 3. The extension says why it refuses a command. An extension from before `browser-action` has no tool id for
# it and answers with the bare "disabled in extension settings"; this one names its version and the tool,
# so an MCP client can tell "an older extension is still running" from "the tool is switched off".
replace(handler, "throw new Error(`Command '${req.cmd}' is disabled in extension settings`);",
        "const toolId = COMMAND_TO_TOOL_ID[req.cmd];\n"
        "      const version = browser.runtime.getManifest().version;\n"
        "      throw new Error(\n"
        "        toolId\n"
        "          ? `Command '${req.cmd}' is disabled in extension settings (tool '${toolId}'; Tail extension ${version})`\n"
        "          : `Command '${req.cmd}' is not known to this extension (Tail extension ${version})`\n"
        "      );")

# 4. Every command the server can send must be known to the extension and enabled by default: a command that is
# missing from COMMAND_TO_TOOL_ID is refused as "disabled", and a tool missing from AVAILABLE_TOOLS has no
# default switch. The build stops here instead of shipping an MCP that cannot reach its own extension.
messages = (root / 'common/server-messages.ts').read_text()
config_text = (root / 'firefox-extension/extension-config.ts').read_text()
commands = sorted(set(re.findall(r'cmd:\s*"([a-z-]+)"', messages)))
mapping = dict(re.findall(r'^\s*"([a-z-]+)":\s*"([a-z-]+)",?\s*$', config_text[config_text.index('COMMAND_TO_TOOL_ID'):], re.M))
tools = set(re.findall(r'^\s*id:\s*"([a-z-]+)",', config_text[:config_text.index('COMMAND_TO_TOOL_ID')], re.M))
missing = [c for c in commands if c not in mapping or mapping[c] not in tools]
if not commands or 'browser-action' not in commands or missing:
    raise SystemExit(f'Tail source changed: commands without an enabled tool: {missing or "all (none found)"}')

