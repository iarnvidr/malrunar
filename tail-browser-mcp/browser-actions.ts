// Added to Tail's Firefox extension by prepare-tail.py (copied to firefox-extension/browser-actions.ts).
//
// One command, `browser-action`, that gives the MCP client what Tail's tool set lacks: the extension's own
// window and tab ids, tab and window control (new window, focus, history, reload, titles) and cookie
// metadata. Every action only calls the standard WebExtension APIs; none of them runs a page script, so none
// needs a host permission. A URL an action is asked to open goes through the same deny list as `open-tab`.
import { isDomainInDenyList } from "./extension-config";

type Params = Record<string, any>;

function slimTab(tab: browser.tabs.Tab) {
  return {
    id: tab.id,
    windowId: tab.windowId,
    index: tab.index,
    url: tab.url,
    title: tab.title,
    active: tab.active,
    status: tab.status,
    discarded: tab.discarded,
    pinned: tab.pinned,
    audible: tab.audible,
    incognito: tab.incognito,
    lastAccessed: tab.lastAccessed,
    openerTabId: tab.openerTabId,
  };
}

function slimWindow(window: browser.windows.Window) {
  return {
    id: window.id,
    focused: window.focused,
    state: window.state,
    type: window.type,
    incognito: window.incognito,
    left: window.left,
    top: window.top,
    width: window.width,
    height: window.height,
    title: window.title,
    tabs: window.tabs?.map(slimTab),
  };
}

function integer(params: Params, name: string): number {
  const value = params[name];
  if (!Number.isInteger(value)) throw new Error(`${name} must be an integer`);
  return value;
}

async function allowedUrl(url: unknown): Promise<string> {
  if (typeof url !== "string" || !url || url.length > 8192) {
    throw new Error("url must be a non-empty string of at most 8192 characters");
  }
  if (await isDomainInDenyList(url)) throw new Error("Domain in user defined deny list");
  return url;
}

// Cookies are an optional permission: ask for it the way Tail asks for its other global permissions.
async function ensureCookiePermission(): Promise<void> {
  if (await browser.permissions.contains({ permissions: ["cookies"] })) return;
  const optionsUrl = browser.runtime.getURL("options.html");
  await browser.tabs.create({
    url: `${optionsUrl}?requestPermissions=${encodeURIComponent(JSON.stringify(["cookies"]))}`,
  });
  throw new Error(
    "The user has not yet granted the 'cookies' permission. A dialog is now being opened to request it. If the user grants it, you can try the request again."
  );
}

export async function runBrowserAction(action: string, params: Params = {}): Promise<unknown> {
  switch (action) {
    // Which extension answers: lets an MCP client tell "an older extension" from "a command switched off".
    case "version":
      return { version: browser.runtime.getManifest().version };
    case "windows": {
      const windows = await browser.windows.getAll({ populate: false, windowTypes: ["normal", "popup", "panel", "devtools"] });
      // With no focused window (the desktop's focus is elsewhere) the last focused one is the default target.
      const last = await browser.windows.getLastFocused().catch(() => undefined);
      return windows.map((window) => ({ ...slimWindow(window), lastFocused: window.id === last?.id }));
    }
    case "get-tab":
      return slimTab(await browser.tabs.get(integer(params, "tabId")));
    case "focus-tab": {
      const tab = await browser.tabs.update(integer(params, "tabId"), { active: true });
      if (tab?.windowId !== undefined && params.window !== false) {
        await browser.windows.update(tab.windowId, { focused: true });
      }
      return tab ? slimTab(tab) : null;
    }
    case "create-tab": {
      const url = params.url === undefined ? undefined : await allowedUrl(params.url);
      const options: browser.tabs._CreateCreateProperties = { active: params.active !== false };
      if (url !== undefined) options.url = url;
      if (params.windowId !== undefined) options.windowId = integer(params, "windowId");
      if (params.index !== undefined) options.index = integer(params, "index");
      return slimTab(await browser.tabs.create(options));
    }
    case "update-tab": {
      const tabId = integer(params, "tabId");
      const update: browser.tabs._UpdateUpdateProperties = {};
      if (params.url !== undefined) update.url = await allowedUrl(params.url);
      if (params.active !== undefined) update.active = Boolean(params.active);
      if (params.muted !== undefined) update.muted = Boolean(params.muted);
      if (params.pinned !== undefined) update.pinned = Boolean(params.pinned);
      return slimTab(await browser.tabs.update(tabId, update));
    }
    case "reload":
      await browser.tabs.reload(integer(params, "tabId"), { bypassCache: params.bypassCache === true });
      return true;
    case "back":
      await browser.tabs.goBack(integer(params, "tabId"));
      return true;
    case "forward":
      await browser.tabs.goForward(integer(params, "tabId"));
      return true;
    case "create-window": {
      const options: browser.windows._CreateCreateData = { focused: params.focused !== false };
      if (params.url !== undefined) options.url = await allowedUrl(params.url);
      if (params.incognito === true) options.incognito = true;
      for (const name of ["left", "top", "width", "height"] as const) {
        if (params[name] !== undefined) options[name] = integer(params, name);
      }
      return slimWindow(await browser.windows.create(options));
    }
    case "update-window": {
      const windowId = integer(params, "windowId");
      const update: browser.windows._UpdateUpdateInfo = {};
      if (params.focused !== undefined) update.focused = Boolean(params.focused);
      if (params.state !== undefined) update.state = params.state;
      // Firefox prepends this to the window title; the MCP uses it to tell windows apart on the X display.
      if (params.titlePreface !== undefined) update.titlePreface = String(params.titlePreface).slice(0, 80);
      for (const name of ["left", "top", "width", "height"] as const) {
        if (params[name] !== undefined) update[name] = integer(params, name);
      }
      return slimWindow(await browser.windows.update(windowId, update));
    }
    case "close-window":
      await browser.windows.remove(integer(params, "windowId"));
      return true;
    // Only the deny list: the permission an MCP client needs to take a screenshot of the display is none.
    case "check-access": {
      const tab = await browser.tabs.get(integer(params, "tabId"));
      return { allowed: !(tab.url && (await isDomainInDenyList(tab.url))), url: tab.url };
    }
    case "cookies": {
      await ensureCookiePermission();
      const filter: browser.cookies._GetAllDetails = {};
      for (const name of ["url", "domain", "name", "path", "storeId"] as const) {
        if (typeof params[name] === "string" && params[name]) filter[name] = params[name];
      }
      const cookies = await browser.cookies.getAll(filter);
      const visible = [];
      for (const cookie of cookies) {
        if (await isDomainInDenyList(`https://${cookie.domain.replace(/^\./, "")}/`)) continue;
        // Cookie values are session secrets and this command is reachable by anything that can reach the
        // Tail server: it describes cookies and never returns what is in them.
        const { value, ...metadata } = cookie;
        visible.push({ ...metadata, valueLength: value.length });
      }
      return visible.slice(0, 1000);
    }
    default:
      throw new Error(`Unknown browser action: ${action}`);
  }
}
