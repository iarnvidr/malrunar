// Event page: a content script on an https page cannot read http://127.0.0.1, so the Practice
// folder is fetched here from the guest capture API and handed to content.js as text.
const API = "http://127.0.0.1:8091/api/practice-files";
const KIT = "conversation-kit.md";

async function practiceText(name) {
  const response = await fetch(`${API}/${encodeURIComponent(name)}`, { cache: "no-store" });
  if (!response.ok) throw new Error(`${name}: capture API answered HTTP ${response.status}`);
  return response.text();
}

async function loadPractice() {
  let listing;
  try {
    listing = await (await fetch(API, { cache: "no-store" })).json();
  } catch (error) {
    throw new Error(`Could not reach the call VM capture API (${error.message})`);
  }
  const names = new Set((listing.files || []).map((file) => file.name));
  if (!names.has(KIT)) throw new Error(`No ${KIT} in ~/Practice. Send the practice kit from the call console first.`);
  const kit = await practiceText(KIT);
  // The exact opening message; older kits only have it as the "> " quote in START-HERE.md.
  let starter = names.has("starter-message.txt") ? await practiceText("starter-message.txt") : "";
  if (!starter.trim() && names.has("START-HERE.md")) {
    starter = (await practiceText("START-HERE.md")).split("\n")
      .filter((line) => /^>( |$)/.test(line)).map((line) => line.replace(/^> ?/, "")).join("\n");
  }
  return { kitName: KIT, kit, starter: starter.trim() };
}

browser.runtime.onMessage.addListener((message) => {
  if (message?.type !== "load-practice") return undefined;
  return loadPractice().then((data) => ({ ok: true, ...data }),
                             (error) => ({ ok: false, error: String(error.message || error) }));
});
