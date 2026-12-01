// Claude no Live: page shown by the Max for Live device (jweb).
//   view=terminal  the global Claude Code session (xterm.js), in the device's floating window
//   view=status    one line in the device panel; its connection tells the companion the device is loaded
(function () {
  "use strict";
  const cfg = JSON.parse(document.getElementById("cfg").textContent);
  const kind = cfg.view === "status" ? "status" : "terminal";
  const wsUrl = "ws://" + location.host + "/ws?k=" + encodeURIComponent(cfg.k) + "&kind=" + kind;
  const CONTROL = "\u0000";

  function toMax() {
    // jweb exposes window.max; in a normal browser this is a no-op.
    if (window.max && typeof window.max.outlet === "function") {
      try { window.max.outlet.apply(window.max, arguments); } catch (err) { /* ignore */ }
    }
  }

  function connect(handlers) {
    let delay = 500;
    (function open() {
      const ws = new WebSocket(wsUrl);
      ws.onopen = function () { delay = 500; handlers.open(ws); };
      ws.onmessage = function (m) { handlers.message(m.data); };
      ws.onclose = function () {
        handlers.close();
        setTimeout(open, delay);
        delay = Math.min(delay * 2, 5000);
      };
    })();
  }

  // ------------------------------------------------------------------ status view
  if (kind === "status") {
    const strip = document.getElementById("mcp");
    if (strip) strip.remove();   // the MCP strip belongs to the terminal window only
    const el = document.getElementById("status");
    function show(state, cls, detail) {
      el.textContent = "";
      const s = document.createElement("span");
      s.className = "state " + cls;
      s.textContent = state;
      el.appendChild(s);
      const d = document.createElement("span");
      d.className = "muted";
      d.textContent = detail;
      el.appendChild(d);
    }
    show("conectando…", "off", "");
    // The device's "Terminal" button sends "terminal 0/1" into this jweb; the companion then
    // hides or shows the terminal window (closing it from Max would kill its browser).
    let statusWs = null;
    let visible = true;
    function sendVisible() {
      if (statusWs && statusWs.readyState === 1) statusWs.send(JSON.stringify({ t: "vis", on: visible }));
    }
    if (window.max && typeof window.max.bindInlet === "function") {
      window.max.bindInlet("terminal", function (on) { visible = Number(on) !== 0; sendVisible(); });
    }
    connect({
      open: function (sock) { statusWs = sock; sendVisible(); },
      message: function (data) {
        let s;
        try { s = JSON.parse(data); } catch (err) { return; }
        if (typeof s.visible === "boolean" && s.visible !== visible) {
          visible = s.visible;                       // changed by Ctrl+Alt+C or by closing Help
          toMax("terminalstate", visible ? 1 : 0);   // keep the device's button in sync
        }
        if (!s.session) {
          show("sem sessão", "off", "abre ao usar o terminal");
        } else if (s.lessons === false) {
          show("Ajuda fechada", "off", "Ctrl+Alt+C ou Terminal: reabre");
        } else {
          show("sessão ativa", "ok", s.viewers === 1 ? "1 tela aberta" : s.viewers + " telas abertas");
        }
      },
      close: function () { show("sem conexão", "off", "o programa de fundo não respondeu"); },
    });
    return;
  }

  // ------------------------------------------------------------------ terminal view
  const term = new Terminal({
    fontFamily: "'Cascadia Mono', Consolas, monospace", fontSize: 13, cursorBlink: true,
    scrollback: 10000, theme: { background: "#1e1e1e" },
  });
  const fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  term.open(document.getElementById("term"));
  const banner = document.getElementById("banner");
  let ws = null;

  // ---- MCP strip: coloured while the Remote Script works, muted afterwards (keeps the last line).
  const MCP_HOLD_MS = 6000;          // action / done / fail stay coloured this long
  const MCP_PROGRESS_MS = 120000;    // a long job (capture) stays coloured until its next line, at most this
  const strip = document.getElementById("mcp");
  const stripText = strip.querySelector(".text");
  const stripTime = strip.querySelector(".time");
  let stripTimer = null;
  function clock(ms) {
    const d = new Date(ms);
    return [d.getHours(), d.getMinutes(), d.getSeconds()].map(function (n) { return String(n).padStart(2, "0"); }).join(":");
  }
  function showMcp(status, serverNow) {
    if (!status || typeof status.text !== "string") return;
    const kinds = ["action", "progress", "done", "fail"];
    const k = kinds.indexOf(status.kind) >= 0 ? status.kind : "action";
    // The line's age, measured on the companion's clock, so a stale line replayed on reconnect stays muted.
    const age = typeof status.at === "number" && typeof serverNow === "number" ? Math.max(0, (serverNow - status.at) * 1000) : 0;
    const hold = (k === "progress" ? MCP_PROGRESS_MS : MCP_HOLD_MS) - age;
    stripText.textContent = status.text;
    stripText.title = status.text;
    stripTime.textContent = clock(Date.now() - age);
    if (stripTimer) clearTimeout(stripTimer);
    strip.className = hold > 0 ? k : "";
    if (hold > 0) stripTimer = setTimeout(function () { strip.className = ""; }, hold);
  }

  function send(obj) { if (ws && ws.readyState === 1) ws.send(JSON.stringify(obj)); }
  function sendSize() {
    try { fit.fit(); } catch (err) { /* zero-sized while the window opens */ }
    send({ t: "r", c: term.cols, r: term.rows });
  }

  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).catch(function () {});
  }
  function pasteFromClipboard() {
    if (navigator.clipboard && navigator.clipboard.readText) {
      navigator.clipboard.readText().then(function (text) { term.paste(text); }).catch(function () {});
    }
  }
  // Windows Terminal conventions. Ctrl+V goes through the clipboard API because in some jweb
  // windows the native paste never arrives (it came through as a raw ^V in the spike).
  term.attachCustomKeyEventHandler(function (e) {
    if (e.type !== "keydown") return true;
    if (e.ctrlKey && e.code === "KeyV") { e.preventDefault(); pasteFromClipboard(); return false; }
    if (e.ctrlKey && e.shiftKey && e.code === "KeyC") { if (term.hasSelection()) copyText(term.getSelection()); return false; }
    if (e.ctrlKey && !e.shiftKey && e.code === "KeyC" && term.hasSelection()) {
      copyText(term.getSelection()); term.clearSelection(); return false;
    }
    return true;
  });

  term.onData(function (d) { send({ t: "i", d: d }); });
  window.addEventListener("resize", sendSize);
  if (window.ResizeObserver) new ResizeObserver(sendSize).observe(document.getElementById("term"));
  window.addEventListener("focus", function () { send({ t: "f" }); });

  connect({
    open: function (sock) {
      ws = sock;
      banner.style.display = "none";
      term.reset();
      sendSize();
    },
    message: function (data) {
      if (data.charAt(0) === CONTROL) {
        let c;
        try { c = JSON.parse(data.slice(1)); } catch (err) { return; }
        if (c.termsize) toMax("termsize", c.termsize[0], c.termsize[1]);
        if (c.mcp) showMcp(c.mcp, c.now);
        return;
      }
      term.write(data);
    },
    close: function () {
      ws = null;
      banner.textContent = "sem conexão com o programa de fundo, tentando de novo…";
      banner.style.display = "block";
    },
  });
})();
