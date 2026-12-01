// Spike: xterm.js page shown inside a Max for Live jweb.
// Logs every keydown it sees (capture phase) so we can compare with what Live did.
(function () {
  "use strict";
  const cfg = JSON.parse(document.getElementById("cfg").textContent);
  const st = document.getElementById("st");
  const keysEl = document.getElementById("keys");
  document.getElementById("lbl").textContent = cfg.label;

  const names = { echo: "eco", shell: "powershell", claude: "claude" };
  const modesEl = document.getElementById("modes");
  cfg.modes.forEach(function (m) {
    const a = document.createElement("a");
    a.href = "/?mode=" + m + "&label=" + encodeURIComponent(cfg.label);
    a.textContent = names[m] || m;
    if (m === cfg.mode) a.className = "on";
    modesEl.appendChild(a);
  });

  let ws = null;
  const pending = [];
  function send(obj) {
    const s = JSON.stringify(obj);
    if (ws && ws.readyState === 1) ws.send(s); else if (pending.length < 500) pending.push(s);
  }
  function event(type, extra) { send({ t: "e", ev: Object.assign({ type: type }, extra || {}) }); }

  let connected = false;
  function status() {
    st.textContent = (connected ? "conectado" : "desconectado") + " · foco " + (document.hasFocus() ? "sim" : "não");
  }

  // ---------- key log ----------
  const recent = [];
  function keyName(e) {
    const mods = (e.ctrlKey ? "Ctrl+" : "") + (e.altKey ? "Alt+" : "") + (e.shiftKey && e.key.length > 1 ? "Shift+" : "");
    const k = e.key === " " ? "Espaço" : e.key;
    return mods + k;
  }
  window.addEventListener("keydown", function (e) {
    const printable = e.key.length === 1 && e.key !== " " && !e.ctrlKey && !e.altKey;
    // Outside echo mode, letters/digits are masked: the log must not capture what is typed in a shell.
    const key = cfg.mode !== "echo" && printable ? "·" : e.key;
    send({ t: "k", ev: { key: key, code: e.code, ctrl: e.ctrlKey, alt: e.altKey, shift: e.shiftKey,
                         meta: e.metaKey, repeat: e.repeat, focus: document.hasFocus(),
                         target: (e.target && e.target.tagName) || "" } });
    recent.push(cfg.mode !== "echo" && printable ? "·" : keyName(e));
    if (recent.length > 10) recent.shift();
    keysEl.textContent = "teclas: " + recent.join("  ");
  }, true);
  window.addEventListener("focus", function () { event("focus"); status(); });
  window.addEventListener("blur", function () { event("blur"); status(); });
  document.addEventListener("visibilitychange", function () { event("visibility", { state: document.visibilityState }); });
  document.addEventListener("paste", function (e) {
    const text = (e.clipboardData && e.clipboardData.getData("text")) || "";
    event("paste", { len: text.length });
  }, true);
  document.addEventListener("copy", function () { event("copy"); }, true);

  // ---------- terminal ----------
  const term = new Terminal({
    fontFamily: "'Cascadia Mono', Consolas, monospace", fontSize: 13, cursorBlink: true, scrollback: 5000,
    theme: { background: "#1e1e1e" },
  });
  const fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  term.open(document.getElementById("term"));

  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(
        function () { event("clipboard-write", { ok: true, len: text.length }); },
        function (err) { event("clipboard-write", { ok: false, err: String(err).slice(0, 120) }); });
    } else {
      event("clipboard-write", { ok: false, err: "no navigator.clipboard" });
    }
  }
  function pasteFromClipboard() {
    if (navigator.clipboard && navigator.clipboard.readText) {
      navigator.clipboard.readText().then(
        function (text) { event("clipboard-read", { ok: true, len: text.length }); term.paste(text); },
        function (err) { event("clipboard-read", { ok: false, err: String(err).slice(0, 120) }); });
    } else {
      event("clipboard-read", { ok: false, err: "no navigator.clipboard" });
    }
  }
  // Windows Terminal conventions: Ctrl+C copies when there is a selection, otherwise it is ^C.
  // Ctrl+V is left to the browser so xterm receives a native paste event (logged above).
  term.attachCustomKeyEventHandler(function (e) {
    if (e.type !== "keydown") return true;
    if (e.ctrlKey && e.shiftKey && e.code === "KeyC") { if (term.hasSelection()) copyText(term.getSelection()); return false; }
    if (e.ctrlKey && e.shiftKey && e.code === "KeyV") { pasteFromClipboard(); return false; }
    if (e.ctrlKey && !e.shiftKey && e.code === "KeyC" && term.hasSelection()) {
      copyText(term.getSelection()); term.clearSelection(); return false;
    }
    if (e.ctrlKey && !e.shiftKey && e.code === "KeyV") return false;
    return true;
  });

  function sendSize() {
    try { fit.fit(); } catch (err) { /* hidden or zero-sized */ }
    send({ t: "r", c: term.cols, r: term.rows });
  }
  window.addEventListener("resize", sendSize);
  if (window.ResizeObserver) new ResizeObserver(sendSize).observe(document.getElementById("term"));

  term.onData(function (d) { send({ t: "i", d: d }); });

  ws = new WebSocket("ws://" + location.host + "/ws?t=" + encodeURIComponent(cfg.token));
  ws.onopen = function () {
    connected = true; status();
    while (pending.length) ws.send(pending.shift());
    sendSize();
    term.focus();
  };
  ws.onmessage = function (m) { term.write(m.data); };
  ws.onclose = function () {
    connected = false; status();
    term.write("\r\n\x1b[31m[conexão fechada: use Recarregar no device]\x1b[0m\r\n");
  };
  status();
  event("loaded", { w: window.innerWidth, h: window.innerHeight, dpr: window.devicePixelRatio,
                    clipboard: !!(navigator.clipboard && navigator.clipboard.readText) });
})();
