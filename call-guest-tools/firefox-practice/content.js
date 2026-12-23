// Isolated world. The call console opens https://chatgpt.com/#call-console-practice; then fetch the
// Practice kit (via background.js) and hand it to page.js, which attaches it in the page itself.
if (location.hash === "#call-console-practice") {
  history.replaceState(null, "", location.pathname + location.search);  // a reload must not repeat this
  browser.runtime.sendMessage({ type: "load-practice" }).then((data) => {
    const payload = JSON.stringify(data || { ok: false, error: "The add-on's background page did not answer" });
    // page.js may not be listening yet; repeat until it marks the document as handled.
    const send = () => {
      if (document.documentElement.hasAttribute("data-call-console-practice")) return;
      document.dispatchEvent(new CustomEvent("call-console-practice", { detail: payload }));
      setTimeout(send, 500);
    };
    send();
  });
}
