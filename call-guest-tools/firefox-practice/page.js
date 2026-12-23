// Page world (page-native File/DataTransfer, which ChatGPT's own code accepts): attach the kit to
// the composer and type the opening message. Never sends.
(() => {
  const toast = (text, bad) => {
    const el = document.createElement("div");
    el.textContent = text;
    el.style.cssText = `position:fixed;top:12px;left:50%;transform:translateX(-50%);z-index:2147483647;max-width:46rem;
      padding:10px 16px;border-radius:8px;font:15px system-ui,sans-serif;box-shadow:0 4px 16px #0005;
      background:${bad ? "#7a1f27" : "#1f4d2e"};color:#fff`;
    document.documentElement.append(el);
    setTimeout(() => el.remove(), bad ? 30000 : 15000);
  };
  const waitFor = (find, seconds) => new Promise((resolve) => {
    const end = Date.now() + seconds * 1000;
    const tick = () => { const el = find(); if (el || Date.now() > end) resolve(el || null); else setTimeout(tick, 300); };
    tick();
  });
  // ChatGPT's composer has changed shape over time: a ProseMirror div (#prompt-textarea) or, in the
  // current UI, textarea[name=prompt]. Its file inputs: photos/camera (images only) and "files".
  const composerEl = () => document.querySelector('#prompt-textarea, textarea[name="prompt"], [contenteditable="true"][role="textbox"]');
  const fileInput = () => {
    const inputs = [...document.querySelectorAll('input[type="file"]')];
    return inputs.find((i) => /files-input/.test(i.id)) ||
           inputs.find((i) => !i.accept || /text|\*\/\*|\.md/.test(i.accept)) ||
           inputs.sort((x, y) => y.accept.length - x.accept.length)[0];
  };
  const describe = (el) => el ? `${el.tagName.toLowerCase()}${el.id ? "#" + el.id : ""}${el.name ? `[name=${el.name}]` : ""}` : "none";
  const typeInto = (el, text) => {
    el.focus();
    if (el.tagName === "TEXTAREA") {
      const before = el.value;
      if (!document.execCommand("insertText", false, text) || el.value === before) {
        // React keeps its own copy of the value; set it through the native setter, then tell React.
        Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set.call(el, before + text);
        el.dispatchEvent(new Event("input", { bubbles: true }));
      }
      return el.value.includes(text.slice(0, 40));
    }
    if (document.execCommand("insertText", false, text)) return true;
    const paste = new DataTransfer();
    paste.setData("text/plain", text);
    el.dispatchEvent(new ClipboardEvent("paste", { bubbles: true, cancelable: true, clipboardData: paste }));
    return el.textContent.includes(text.slice(0, 40));
  };
  async function load(data) {
    if (!data.ok) return toast(`Practice kit not loaded: ${data.error}`, true);
    const composer = await waitFor(composerEl, 45);
    if (!composer) return toast("Practice kit not loaded: ChatGPT's message box did not appear (signed in?)", true);
    const file = new File([data.kit], data.kitName, { type: "text/markdown" });
    const transfer = () => { const t = new DataTransfer(); t.items.add(file); return t; };
    const form = composer.closest("form") || document.body;
    // ChatGPT shows an accepted file as a chip with its name.
    const chipEl = () => [...form.querySelectorAll("*")].find((el) => el.childElementCount === 0 && el.textContent.includes("conversation-kit"));
    const tried = [];
    // Try the ways a person attaches a file, one at a time, until the chip appears.
    const ways = [
      ["paste into the message box", () => { composer.focus(); composer.dispatchEvent(new ClipboardEvent("paste", { bubbles: true, cancelable: true, clipboardData: transfer() })); }],
      ["drop on the message box", () => { for (const t of ["dragenter", "dragover", "drop"]) composer.dispatchEvent(new DragEvent(t, { bubbles: true, cancelable: true, dataTransfer: transfer() })); }],
      ["drop on the form", () => { for (const t of ["dragenter", "dragover", "drop"]) form.dispatchEvent(new DragEvent(t, { bubbles: true, cancelable: true, dataTransfer: transfer() })); }],
      ...[...document.querySelectorAll('input[type="file"]')].map((input) => [`file input ${describe(input)} (${(input.accept || "any").slice(0, 25)})`, () => {
        input.files = transfer().files;
        input.dispatchEvent(new Event("input", { bubbles: true }));
        input.dispatchEvent(new Event("change", { bubbles: true }));
      }]),
    ];
    let chip = null;
    for (const [name, attach] of ways) {
      try { attach(); } catch (error) { tried.push(`${name}: ${error.message}`); continue; }
      chip = await waitFor(chipEl, 3);
      tried.push(`${name}: ${chip ? "attached" : "no"}`);
      if (chip) break;
    }
    const typed = data.starter ? typeInto(composer, data.starter) : false;
    for (let el = composer; el; el = el.parentElement) if (el.scrollHeight > el.clientHeight + 4) { el.scrollTop = 0; break; }
    if (chip) chip.scrollIntoView({ block: "nearest" });
    const ok = Boolean(chip) && typed;
    toast(ok ? "Practice kit attached and the opening message typed. Check it, then press Send or the voice button."
             : `${chip ? "Kit attached" : "The kit was NOT attached"}; ${typed ? "message typed" : "message NOT typed"}. ` +
               `Attach Practice/conversation-kit.md with + if needed. Tried: ${tried.join(" · ")}`, !ok);
  }
  document.addEventListener("call-console-practice", (event) => {
    if (document.documentElement.hasAttribute("data-call-console-practice")) return;
    document.documentElement.setAttribute("data-call-console-practice", "1");
    let data;
    try { data = JSON.parse(event.detail); } catch (_) { data = { ok: false, error: "unreadable message from the add-on" }; }
    load(data).catch((error) => toast(`Practice kit not loaded: ${error.message}`, true));
  });
})();
