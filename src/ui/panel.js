/* Pellaeon panel logic. No frameworks, no network: talks to Python through
   pellaeon:<action>?params navigations (in a hidden iframe) and receives
   messages via Pellaeon.push(obj). */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  let seq = 0;
  const state = {presets: [], settings: {}, keyMasked: "", keySource: "", busy: false, turns: {}, configured: false, config: {}, chatgpt: {signed_in: false, plan: ""},
                 reasoning: {},    // model -> {levels, default}, from the ChatGPT catalog
                 attachments: [],  // pictures waiting to go with the next request
                 view: {},         // view preferences (show_command_details), remembered by Python
                 facts: [],        // values computed in this chat, for the Facts page
                 undoAvailable: false, undoRequest: "", scriptsAllowed: false,
                 turnText: {}};    // turn id -> the request typed, to tie an inline Undo to its own request

  // ---------------------------------------------------------------- bridge
  function send(action, params, payload) {
    const q = new URLSearchParams(params || {});
    q.set("_", String(++seq));
    if (window.PELLAEON_HTTP) {
      // classic edition: the panel runs in a normal browser and talks to a local server (token-authenticated);
      // the payload travels in the body, where a picture fits (the request line is capped at 64 kB)
      fetch("/act/" + action + "?" + q.toString(), {method: "POST", headers: {"X-Pellaeon-Token": window.PELLAEON_TOKEN || "", "Content-Type": "application/json"},
                                                    body: payload !== undefined ? JSON.stringify(payload) : undefined})
        .then((r) => { if (!r.ok) toast("Pellaeon refused the request (" + r.status + ")", "error"); })
        .catch((e) => toast("Lost connection to Pellaeon: " + e.message, "error"));
      return;
    }
    if (payload !== undefined) q.set("payload", JSON.stringify(payload));
    $("beacon").src = "pellaeon:" + action + "?" + q.toString();
  }
  if (window.PELLAEON_HTTP) {
    const es = new EventSource("/events?token=" + encodeURIComponent(window.PELLAEON_TOKEN || ""));
    es.onmessage = (e) => { try { window.Pellaeon.push(JSON.parse(e.data)); } catch (err) { console.error(err); } };
    // say "ready" only once the event stream is open, otherwise the server's replies to it are lost
    es.onopen = () => send("ready");
    es.onerror = () => { $("status").textContent = "Reconnecting…"; };
  }

  // ---------------------------------------------------------------- helpers
  function toast(text, kind) {
    const el = document.createElement("div");
    el.className = "toast " + (kind || "");
    el.textContent = text;
    $("toasts").appendChild(el);
    requestAnimationFrame(() => el.classList.add("show"));
    setTimeout(() => { el.classList.remove("show"); setTimeout(() => el.remove(), 250); }, 2600);
  }
  function showPage(name) {
    document.querySelectorAll(".page").forEach((p) => p.classList.toggle("active", p.id === "page-" + name));
    if (name === "chat") setTimeout(() => $("input").focus(), 50);
    if (name === "settings") fillSettings();
    if (name === "history") send("history");
    if (name === "learned") send("learned");
  }
  // follow the newest content while a turn is running, unless the reader scrolled up on purpose
  function scrollDown(force) {
    const t = $("transcript");
    const nearBottom = t.scrollHeight - t.scrollTop - t.clientHeight < 120;
    if (force || nearBottom || state.follow) t.scrollTop = t.scrollHeight;
  }
  document.addEventListener("DOMContentLoaded", () => {
    const t = $("transcript");
    t.addEventListener("scroll", () => { state.follow = t.scrollHeight - t.scrollTop - t.clientHeight < 120; }, {passive: true});
  });
  function setBusy(b) {
    state.busy = b;
    const btn = $("send");
    btn.textContent = b ? "Stop" : "Send";
    btn.classList.toggle("stop", b);
    if (!b) { $("status").textContent = ""; }
  }

  // ---------------------------------------------------------------- transcript
  function userMessage(id, text, images) {
    state.follow = true;
    state.turnText[id] = text;
    // an answer to an open question shows once, in the folded card, not again as a bubble
    if (foldQuestions(text) && !(images && images.length)) { scrollDown(true); return; }
    $("welcome") && $("welcome").remove();
    const el = document.createElement("div");
    el.className = "msg user";
    el.textContent = text;
    if (images && images.length) {
      const row = document.createElement("div");
      row.className = "pics";
      images.forEach((u) => { const im = document.createElement("img"); im.src = u; im.alt = "attached picture"; row.appendChild(im); });
      el.appendChild(row);
    }
    $("transcript").appendChild(el);
    scrollDown(true);
  }
  function assistantStart(id) {
    const el = document.createElement("div");
    el.className = "msg assistant";
    el.dataset.id = id;
    el.innerHTML = '<div class="thinking" title="working"><i></i><i></i><i></i></div>';
    $("transcript").appendChild(el);
    state.turns[id] = {el: el, text: "", textEl: null, tools: {}};
    scrollDown();
    return el;
  }
  function turn(id) { return state.turns[id] || (state.turns[id] = {el: assistantStart(id), text: "", textEl: null, tools: {}}); }
  function ensureTextEl(t) {
    // a new text element after any tool blocks, so order is preserved
    if (!t.textEl || t.textEl !== t.el.lastElementChild) {
      t.textEl = document.createElement("div");
      t.textEl.className = "text";
      t.el.appendChild(t.textEl);
      t.segText = "";
    }
    t.lastTextEl = t.textEl;
    return t.textEl;
  }
  function assistantDelta(id, text) {
    const t = turn(id);
    const el = ensureTextEl(t);
    t.segText = (t.segText || "") + text;
    el.textContent = t.segText;
    const th = t.el.querySelector(".thinking");
    if (th) th.remove();
    scrollDown();
  }
  function assistantDone(id, html, error, askedUser) {
    const t = turn(id);
    const th = t.el.querySelector(".thinking");
    if (th) th.remove();
    // replace the last streamed text segment with the rendered version of the final reply
    // the reply is the last text the model wrote. When nothing streamed after the last step (a turn that only asked a
    // question, or ended on a tool), that text is already on screen, rendered, or belongs to an earlier turn: not again
    const place = replyPlacement(html, t.lastTextEl ? {done: !!t.lastTextEl._segmentDone, html: t.lastTextEl._segmentHtml} : null, askedUser);
    if (place === "skip") html = "";
    if (html && error !== "cancelled") {
      if (place === "replace") {
        t.lastTextEl.className = "text rendered";
        t.lastTextEl.innerHTML = html;
      } else {
        const el = document.createElement("div");
        el.className = "text rendered";
        el.innerHTML = html;
        t.el.appendChild(el);
      }
    }
    if (error && error !== "cancelled") t.el.classList.add("error");
    if (error === "cancelled") {
      const el = document.createElement("div");
      el.className = "text muted";
      el.textContent = "Stopped.";
      t.el.appendChild(el);
    }
    if (t.scriptCard && !t.scriptCard.classList.contains("decided")) scriptDecided(t.scriptCard, "");
    t.el.querySelectorAll(".text.rendered").forEach(supify);
    tidyTurn(t.el, true);
    t.textEl = null;
    scrollDown();
  }

  function replyPlacement(html, last, askedUser) {
    // where the final reply goes: "replace" the text streamed last, "append" it after the steps, or "skip" it when it
    // is the finished segment already on screen. A reply that was not streamed (the commands-only fallback's "Ran: ...")
    // differs from that segment and is appended
    const norm = (h) => String(h || "").replace(/\s+/g, " ").trim();
    // a question: its text is on screen already (a turn's text joined, when it asked in words, may differ from the segment)
    if (!html || (askedUser && (!last || last.done))) return "skip";
    if (!last) return "append";
    if (!last.done) return "replace";
    return norm(html) === norm(last.html) ? "skip" : "append";
  }

  const TOOL_LABELS = {run_commands: "Running commands", get_state: "Checking what is open", command_usage: "Looking up command syntax",
    search_docs: "Searching the docs", resolve_protein: "Looking up the protein in UniProt", protein_features: "Fetching UniProt annotations",
    run_python: "Script", look_at_view: "Looking at the view", ask_user: "Asking you", count_atoms: "Counting",
    sequence_positions: "Reading the sequence", calculate: "Calculating", search_pdb: "Searching the PDB"};

  // ---- tool steps: one shared builder for the live turn and for a loaded conversation
  const ALIASES = {count_atom: "count_atoms", sequence_position: "sequence_positions"};   // names the agent also accepts
  const canon = (name) => ALIASES[name] || name;
  const reqKey = (s) => String(s || "").replace(/\s+/g, " ").trim().slice(0, 150);
  function asList(cmds) { cmds = cmds || []; return Array.isArray(cmds) ? cmds : [String(cmds)]; }
  function newStep(name, args) {
    name = canon(name);
    let el;
    if (name === "run_commands") {
      const cmds = asList(args && args.commands);
      el = document.createElement("details");
      el.className = "tool";
      el.open = true;
      el.innerHTML = '<summary><span class="dot run"></span><span class="label">Running ' + cmds.length + (cmds.length === 1 ? " command" : " commands") + "…</span></summary>" +
        '<div class="cmds">' + cmds.map((c) => cmdRow(c, "run")).join("") + "</div>";
      el._ncmd = cmds.length;
    } else {
      el = document.createElement("div");
      el.className = "tool";
      el.innerHTML = '<div class="head"><span class="dot run"></span><span class="label">' + esc(TOOL_LABELS[name] || name) + "…</span></div>";
    }
    el._name = name;
    el._args = args || {};
    el._ran = [];
    return el;
  }
  const OPEN_RE = /^\s*open\s+([0-9][A-Za-z0-9]{3})\b/i;
  function finishStep(el, call) {
    // call: {name, args, ok, results, skipped, not_run, error, summary} from a live tool_result or a saved conversation
    const dot = el.querySelector(".dot"), label = el.querySelector(".label");
    const name = canon(call.name);
    if (name !== "run_commands") {
      const notRun = call.declined || call.stopped;
      dot.className = "dot " + (notRun ? "skip" : call.ok === false ? "err" : "ok");
      label.textContent = call.summary || TOOL_LABELS[name] || name;
      if (call.computed) el._computed = true;
      el._failed = call.ok === false && !notRun;
      return;
    }
    const cmds = asList((call.args || el._args || {}).commands);
    const res = call.results || [];
    const box = el.querySelector(".cmds");
    const nOk = res.filter((r) => r.ok).length;
    const noop = res.filter((r) => r.ok && r.noop).length;
    let rows = [];
    if (call.skipped) {
      rows = cmds.map((x) => cmdRow(x, "skip", "", ["skipped by you"]));
      label.textContent = "Commands skipped"; dot.className = "dot skip";
    } else if (!res.length) {
      if (call.error || call.ok === false) {
        rows = cmds.map((x) => cmdRow(x, "err", "", ["not run"]));
        if (call.error) rows.push('<div class="cmd-err">' + esc(call.error) + "</div>");
        label.textContent = "Commands not run"; dot.className = "dot err"; el._failed = true;
      } else {
        rows = cmds.map((x) => cmdRow(x, "skip", "", ["no record of execution"]));
        label.textContent = "Proposed " + cmds.length + (cmds.length === 1 ? " command" : " commands"); dot.className = "dot skip";
      }
    } else {
      rows = res.map((r) => cmdRow(r.command, r.noop ? "noop" : (r.ok ? "ok" : "err"), r.ok ? "" : r.error,
        r.noop ? ["changed nothing: " + (r.warning || "the spec matched no atoms")] : (r.ok ? (r.info || []).slice(0, 6) : [])));
      (call.not_run || []).forEach((c) => rows.push(cmdRow(c, "skip", "", ["not run"])));
      const allOk = nOk === res.length && !(call.not_run || []).length;
      if (allOk) {
        label.textContent = "Ran " + nOk + (nOk === 1 ? " command" : " commands") + (noop ? ", " + noop + " changed nothing" : "");
        dot.className = "dot " + (noop ? "noop" : "ok");
        el._noop = !!noop;
      } else {
        label.textContent = "Command failed (" + nOk + " ok)"; dot.className = "dot err"; el._failed = true;
      }
      res.forEach((r) => {
        if (!r.ok || r.noop) return;
        el._ran.push(r.command);
        const m = String(r.command || "").match(OPEN_RE);
        if (m) markOpened(m[1]);
      });
    }
    el._ncmd = Math.max(res.length + (call.not_run || []).length, cmds.length);
    box.innerHTML = rows.join("");
    el.open = !!(el._failed || el._noop) || !!state.view.show_command_details;
  }
  // the card a finished call puts into the reply (not into its step, which folds away)
  function cardFor(call) {
    const c = call.card, name = canon(call.name);
    if (!c || typeof c !== "object") return null;
    if (name === "search_pdb" && !c.error) return searchCard(c, call.args || {});
    if (name === "run_python") return null;   // the script card shows the output; the reply picks its value (pickScriptValues)
    return resultCard(name, c, call.results || [], call.args || {});
  }
  // a reply's steps fold behind one line once the reply is done; answers stay in view
  function syncUndo() {
    // an inline Undo shows only while its own request is the one Undo would restore
    document.querySelectorAll("#transcript .undo-act").forEach((b) => {
      b.hidden = !(state.undoAvailable && b.dataset.request && b.dataset.request === reqKey(state.undoRequest));
    });
  }
  function tidyTurn(el, live) {
    const reply = Array.from(el.children).filter((x) => x.classList.contains("text")).map((x) => x.textContent).join("\n");
    pickScriptValues(el, reply);
    selectCards(el, reply);
    const steps = Array.from(el.children).filter((x) => x.classList.contains("tool"));
    const answers = Array.from(el.children).filter((x) => x.classList.contains("answer"));
    const texts = Array.from(el.children).filter((x) => x.classList.contains("text"));
    const lastText = texts[texts.length - 1];
    if (lastText) answers.reverse().forEach((a) => lastText.after(a));
    if (!steps.length) return;
    let ncmd = 0, ntool = 0, nown = 0, failed = 0, noop = 0;
    const ran = [];
    steps.forEach((s) => {
      // a value Pellaeon computed before the model answered is a step of Pellaeon's, not a call the model made
      if (s._name === "run_commands") ncmd += s._ncmd || 0; else if (s._computed) nown += 1; else ntool += 1;
      if (s._failed) failed += 1;
      if (s._noop) noop += 1;
      (s._ran || []).forEach((c) => ran.push(c));
    });
    const parts = [];
    if (ncmd) parts.push(ncmd + (ncmd === 1 ? " command" : " commands"));
    if (ntool) parts.push(ntool + (ntool === 1 ? " tool call" : " tool calls"));
    if (nown) parts.push("computed by Pellaeon");
    if (failed) parts.push(failed + " failed");
    else if (noop) parts.push(noop === 1 ? "one changed nothing" : noop + " changed nothing");
    const fold = document.createElement("details");
    fold.className = "steps" + (failed ? " has-err" : "");
    fold.innerHTML = "<summary>" + esc(parts.join(" · ")) + "</summary>";
    steps.forEach((s) => fold.appendChild(s));
    fold._keepOpen = !!(failed || noop);
    fold.open = fold._keepOpen || !!state.view.show_command_details;
    if (ran.length) {
      // a reply that changed the scene: undo it (newest only), copy its commands, run them again
      const acts = document.createElement("div");
      acts.className = "acts";
      acts.innerHTML = (live ? '<button class="secondary small undo-act" data-undo="1" data-request="' + esc(reqKey(state.turnText[el.dataset.id])) + '" title="Restore ChimeraX to how it was before this request" hidden>Undo</button>' : "") +
        '<button class="secondary small" data-copy="' + esc(ran.join("\n")) + '" title="Copy the commands that ran">Copy command' + (ran.length === 1 ? "" : "s") + "</button>" +
        "<button class=\"secondary small\" data-rerun-list=\"" + esc(JSON.stringify(ran)) + '" title="Run the same commands again">Run again</button>';
      if (live) document.querySelectorAll("#transcript .undo-act").forEach((b) => b.remove());
      el.appendChild(acts);
      if (live) syncUndo();
    }
    el.appendChild(fold);
  }
  function applyView() {
    const on = !!state.view.show_command_details;
    document.querySelectorAll("#transcript details.steps").forEach((d) => { d.open = on || d._keepOpen; });
    document.querySelectorAll("#transcript details.steps > details.tool").forEach((d) => { d.open = on || !!d._failed || !!d._noop; });
    document.querySelectorAll("#transcript details.tool.inner").forEach((d) => { if (!d.classList.contains("text-only")) d.open = on; });
    $("m-details-s").textContent = on ? "on" : "off";
    renderUsage();
  }
  function usageText(u) {
    // the tokens of the last turn and of the chat
    if (!u) return "";
    return "this turn " + u.input + "→" + u.output + " tokens" + (u.cached ? " (" + u.cached + " cached)" : "") + " · total " + u.total_input + "→" + u.total_output;
  }
  function renderUsage() {
    // token counts are for the curious: a small marker with them as its tooltip, the full line with command details on
    const el = $("usage"), text = state.usageText || "";
    el.title = text;
    el.textContent = !text ? "" : state.view.show_command_details ? text : "ⓘ";
  }

  function toolStart(id, callId, name, args) {
    const t = turn(id);
    const th = t.el.querySelector(".thinking");
    if (th) th.remove();
    const el = newStep(name, args);
    el.dataset.call = callId;
    t.el.appendChild(el);
    t.tools[callId] = el;
    t.textEl = null;
    scrollDown();
  }
  function cmdRow(cmd, status, error, info) {
    const word = (String(cmd).trim().replace(/^~/, "").match(/^[A-Za-z][A-Za-z0-9_]*/) || [""])[0].toLowerCase();
    return '<div class="cmd"><span class="dot ' + status + '"></span><code>' + esc(cmd) + '</code>' +
      '<span class="actions"><button title="Copy" data-copy="' + esc(cmd) + '">copy</button><button title="Run again" data-rerun="' + esc(cmd) + '">rerun</button>' +
      (word ? '<button title="ChimeraX documentation for ' + esc(word) + '" data-help="' + esc(word) + '">?</button>' : "") + '</span></div>' +
      (error ? '<div class="cmd-err">' + esc(error) + "</div>" : "") +
      (info && info.length ? '<div class="cmd-info">' + esc(info.join("\n")) + "</div>" : "");
  }
  function toolResult(msg) {
    const t = turn(msg.id);
    const el = t.tools[msg.call_id];
    if (!el) return;
    const call = Object.assign({}, msg, {args: msg.args || el._args});
    const name = canon(msg.name);
    if (name === "run_python" && !msg.stopped && t.scriptCard && t.scriptCard.dataset.decision === "skip") call.declined = true;
    finishStep(el, call);
    let anchor = el;
    if (name === "run_python" && t.scriptCard && (msg.stopped || call.declined)) {
      scriptDecided(t.scriptCard, msg.stopped ? "stop" : "skip");
      anchor = t.scriptCard; t.scriptCard = null;
    } else if (name === "run_python" && t.scriptCard) {
      scriptOutput(t.scriptCard, msg.card, msg.ok);
      anchor = t.scriptCard;
      t.scriptCard = null;
    }
    const card = cardFor(call);
    if (card) anchor.after(card);
    t.textEl = null;
    scrollDown();
  }
  function viewLink(spec, text) {
    return '<a href="#" class="spec" data-view="' + esc(spec) + '">' + esc(text || spec) + "</a>";
  }

  // ---- computed answers: the value, what it is out of, and one source tag that opens the evidence
  const SOURCES = {cx: "computed by ChimeraX", db: "from RCSB", py: "from a script", calc: "arithmetic by Pellaeon on the model's numbers"};
  function fmt(v) {
    // never shows a non-zero value as 0: 3 decimals from 1 up, 4 significant digits below (JS writes 1e-7 and smaller as powers of ten)
    if (typeof v !== "number") return String(v == null ? "" : v);
    if (Number.isInteger(v) || !isFinite(v)) return String(v);
    return String(Math.abs(v) >= 1 ? roundDec(v, 3) : +v.toPrecision(4));
  }
  function roundDec(n, d) {
    // rounded as the number is written, halves away from zero, like the calculate tool: 15.85 -> 15.9 (toFixed gives 15.8)
    const r = Number(Math.round(Number(Math.abs(n) + "e" + d)) + "e-" + d);
    return isFinite(r) ? Math.sign(n) * r : Number(n.toFixed(d));
  }
  function raw(v) { const s = typeof v === "string" ? v : JSON.stringify(v); return s.length > 240 ? s.slice(0, 237) + "…" : s; }
  function evidence(tool, args, fields) {
    // tool name, its arguments and the raw fields the card was read from, folded under "raw data"; model-directed notes stay out
    let h = '<span>Tool</span><span class="mono">' + esc(tool) + "</span>";
    Object.keys(args || {}).forEach((k) => { if (args[k] !== "" && args[k] != null) h += "<span>" + esc(k) + '</span><span class="mono">' + esc(raw(args[k])) + "</span>"; });
    Object.keys(fields || {}).forEach((k) => { if (fields[k] != null) h += "<span>" + esc(k) + '</span><span class="mono">' + esc(raw(fields[k])) + "</span>"; });
    return '<details class="raw"><summary>raw data</summary><div class="evgrid">' + h + "</div></details>";
  }
  function sourceRow(kind, ev, note, label, say) {
    // say: one plain sentence, what was computed, from what, by which tool; the raw fields below it
    return '<div class="src"><button class="tag ' + kind + '" data-ev="1" title="Show what this was computed from">' + esc(label || SOURCES[kind]) + "</button>" +
      '<span class="muted small">' + esc(note || "click for details") + "</span></div>" +
      '<div class="ev" hidden>' + (say ? '<div class="say">' + esc(say) + "</div>" : "") + ev + "</div>";
  }
  function answerHTML(a) {
    // a = {big, mono, of, rows: [[cls, text]], kind, say, ev, note}
    // one line: the value, what it is out of, the source tag; a click opens the sentence, the rest, and the raw data.
    // Warnings stay in view.
    const row = (r) => '<div class="rrow ' + r[0] + '"' + (r[2] ? ' data-row="' + esc(r[2]) + '"' : "") + ">" + esc(r[1]) + "</div>";
    let h = '<div class="aline" data-ev="1" role="button" tabindex="0" title="Show how this was computed">' +
      '<span class="big' + (a.mono ? " mono" : "") + '">' + esc(a.big) + "</span>" +
      (a.of ? '<span class="of">' + esc(a.of) + "</span>" : "") +
      '<span class="tag ' + a.kind + '">' + esc(a.label || SOURCES[a.kind]) + "</span></div>";
    (a.rows || []).filter((r) => r[0] === "warn").forEach((r) => { h += row(r); });
    return h + '<div class="ev" hidden>' + (a.say ? '<div class="say">' + esc(a.say) + "</div>" : "") +
      (a.rows || []).filter((r) => r[0] !== "warn").map(row).join("") +
      (a.note ? '<div class="evnote">' + esc(a.note) + "</div>" : "") + a.ev + "</div>";
  }
  function addFact(label, value, of, kind, source) {
    const f = {label: label, value: value, of: of || "", kind: kind, source: source || ""};
    state.facts.push(f);
    renderFacts();
    return f;
  }
  // ---- numbers quoted in a reply, to pick the card headline the reply is about
  function numbersIn(text) {
    const out = [];
    const re = /(?<![\w#@/:.\-])(\d+(?:\.\d+)?)(?![\w])/g;
    let m;
    while ((m = re.exec(String(text || "")))) out.push({v: parseFloat(m[1]), dec: (m[1].split(".")[1] || "").length, pos: m.index, s: m[1]});
    return out;
  }
  function quotes(tok, n) {
    if (typeof n !== "number") return false;
    if (!tok.dec && !Number.isInteger(n)) return false;       // "12" in a reply is not 12.4
    return roundDec(n, tok.dec) === tok.v || Number(n.toFixed(tok.dec)) === tok.v;
  }
  function dropFact(f) { const k = state.facts.indexOf(f); if (k >= 0) state.facts.splice(k, 1); }
  function selectCards(el, replyText) {
    // One turn, the cards the reply is about: those whose value the reply quotes; if it quotes none, the last one.
    // Never two with the same headline and spec. The steps that made the others stay in the fold.
    const toks = numbersIn(replyText);
    const pctQuoted = /\d\s?%/.test(replyText);
    const boxes = Array.from(el.querySelectorAll(".rcard.answer")).filter((b) => b._ans && !b._selected);
    if (!boxes.length) return;
    boxes.forEach((box) => {
      box._selected = true;
      const a = box._ans;
      if (a.quoted) { box._quoted = true; return; }
      let best = null, bestPos = Infinity, tied = [], tok = null;
      (a.cands || []).forEach((c) => {
        const t = toks.find((k) => quotes(k, c.n));
        if (t && t.pos < bestPos) { best = c; bestPos = t.pos; tied = [c]; tok = t; }
        else if (t && t.pos === bestPos) tied.push(c);
      });
      // one number, several metrics with that value (6 residues, 6 base pairs): the words after it in the reply pick
      // the one whose headline they start like; if none or several do, the generic headline stays
      const ambiguous = new Set(tied.map((c) => c.big)).size > 1;
      if (ambiguous) {
        const words = (s) => (String(s).toLowerCase().match(/%|å|[a-z]+/g) || []).map((w) => w.length > 3 ? w.replace(/s$/, "") : w);
        const said = words(String(replyText).slice(tok.pos + tok.s.length, tok.pos + tok.s.length + 80));
        const score = (c) => { const m = words(String(c.big).replace(/^[-\d.,\s]+/, "")); let k = 0; while (k < m.length && m[k] === said[k]) k++; return k; };
        const top = Math.max(...tied.map(score));
        const named = tied.filter((c) => score(c) === top);
        best = top > 0 && new Set(named.map((c) => c.big)).size === 1 ? named[0] : null;
      }
      box._quoted = !!best || ambiguous || (a.quoteN != null && toks.some((k) => quotes(k, a.quoteN))) ||
        (!!a.quoteText && String(replyText).indexOf(a.quoteText) >= 0);
      if (!a.generic) return;
      const head = best || a.generic;
      const generic = !best || best.big === a.generic.big;
      let of = head.of;
      if (head === a.generic && a.generic.ofShare && (pctQuoted || /:[A-Za-z]{3}\b/.test(a.spec || ""))) of = a.generic.ofShare;
      box.querySelector(".big").textContent = head.big;
      const ofEl = box.querySelector(".of"); if (ofEl) ofEl.textContent = of;
      // detail rows that bear on the headline; the evidence keeps every field
      box.querySelectorAll(".rrow[data-row]").forEach((r) => {
        const k = r.dataset.row;
        r.hidden = !(generic || k === head.kind);     // generic headline: all rows; else only the headline's own context
      });
      if (box._fact) { box._fact.label = head.label; box._fact.value = head.val; box._fact.of = of; }
    });
    const quoted = boxes.filter((b) => b._quoted);
    const keep = new Set(quoted.length ? quoted : boxes.slice(-1));
    const seen = new Set();
    boxes.forEach((b) => {
      const ofEl = b.querySelector(".of");
      const key = b.querySelector(".big").textContent + "|" + ((b._ans || {}).spec || (ofEl ? ofEl.textContent : ""));
      if (!keep.has(b) || seen.has(key)) { if (b._fact) dropFact(b._fact); b.remove(); return; }
      seen.add(key);
    });
    renderFacts();
  }
  function pickScriptValues(el, replyText) {
    // a script's printed number that the reply quotes gets a small value card with its source
    const toks = numbersIn(replyText);
    el.querySelectorAll(".card.script").forEach((card) => {
      if (!card._stdout || card._valued) return;
      card._valued = true;
      const outToks = numbersIn(card._stdout);
      let best = null, bestPos = Infinity;
      outToks.forEach((o) => { const t = toks.find((k) => k.s === o.s); if (t && t.pos < bestPos) { best = o; bestPos = t.pos; } });
      if (!best) return;
      const after = card._stdout.slice(best.pos + best.s.length);
      const unit = (after.match(/^\s?(Å|nm|%|kDa|Da|°)/) || ["", ""])[1];
      const line = (card._stdout.split("\n").find((l) => l.indexOf(best.s) >= 0) || "").trim();
      const big = best.s + (unit ? (unit === "%" ? "" : " ") + unit : "");
      const box = document.createElement("div");
      box.className = "rcard answer";
      box.innerHTML = answerHTML({kind: "py", big: big, of: line.length > 90 ? line.slice(0, 87) + "…" : line, note: "not a built-in ChimeraX measurement",
                                  say: "Printed by the script above, which the model wrote and you approved before it ran.",
                                  ev: evidence("run_python", {}, {output: card._stdout.length > 400 ? card._stdout.slice(0, 397) + "…" : card._stdout, script: "shown above, approved by you"})});
      box._ans = {quoted: true, spec: "script"};
      box._fact = addFact("Script output", big, line.length > 60 ? line.slice(0, 57) + "…" : line, "py");
      card.after(box);
    });
  }
  // Simple inline LaTeX a model writes (tRNA\(^\text{Pyl}\), 2.87 \(\AA\), $C_{\alpha}$) as text: only spans made of letters,
  // digits, ^, _, braces and a few named symbols; anything else stays as typed, and "$5 and $6" is not a span.
  const TEX_SYM = {AA: "Å", circ: "°", pm: "±", times: "×", mu: "μ", alpha: "α", beta: "β", gamma: "γ", delta: "δ", Delta: "Δ",
                   pi: "π", sigma: "σ", lambda: "λ", theta: "θ", phi: "φ", omega: "ω", epsilon: "ε", kappa: "κ", chi: "χ", psi: "ψ", tau: "τ", rho: "ρ", eta: "η", nu: "ν"};
  const TEX_ATOM = "(?:[A-Za-z0-9+\\-.,']|[\\^_{}]|\\\\(?:text|mathrm)\\{[A-Za-z0-9 +\\-.,']*\\}|\\\\(?:" + Object.keys(TEX_SYM).join("|") + ")(?![A-Za-z]))";
  const TEX_RE = new RegExp("\\\\\\((\\s*" + TEX_ATOM + "+(?:\\s+" + TEX_ATOM + "+)*\\s*)\\\\\\)|\\$(" + TEX_ATOM + "+)\\$(?![\\d])", "g");
  function texNodes(src) {
    // the span's content as nodes: \text{x} -> x, symbols -> letters, ^ -> <sup>, _ -> <sub>, braces dropped
    const out = document.createDocumentFragment();
    let i = 0;
    const group = () => {          // one {..} group or one character / command after ^ or _
      if (src[i] === "{") { let d = 1, j = i + 1; while (j < src.length && d) { if (src[j] === "{") d++; else if (src[j] === "}") d--; j++; } const g = src.slice(i + 1, j - 1); i = j; return g; }
      if (src[i] === "\\") { const m = src.slice(i).match(/^\\([A-Za-z]+)(\{[^{}]*\})?/); if (m) { i += m[0].length; return m[0]; } }
      return src[i++] || "";
    };
    while (i < src.length) {
      const ch = src[i];
      if (ch === "^" || ch === "_") { i++; const el = document.createElement(ch === "^" ? "sup" : "sub"); el.appendChild(texNodes(group())); out.appendChild(el); continue; }
      if (ch === "{" || ch === "}") { i++; continue; }
      if (ch === "\\") {
        const m = src.slice(i).match(/^\\(text|mathrm)\{([^{}]*)\}/) || src.slice(i).match(/^\\([A-Za-z]+)/);
        if (m) { i += m[0].length; out.appendChild(document.createTextNode(m[2] != null ? m[2] : (TEX_SYM[m[1]] || m[0]))); continue; }
      }
      out.appendChild(document.createTextNode(ch)); i++;
    }
    return out;
  }
  function texify(root) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {acceptNode: (n) =>
      (n.parentElement && n.parentElement.closest("code, pre, textarea, script, style")) ? NodeFilter.FILTER_REJECT
        : (/\\\(|\$/.test(n.nodeValue) ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP)});
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    nodes.forEach((n) => {
      const text = n.nodeValue;
      let last = 0, m, frag = null;
      TEX_RE.lastIndex = 0;
      while ((m = TEX_RE.exec(text))) {
        const body = (m[1] != null ? m[1] : m[2]).trim();
        if (m[2] != null && !/[A-Za-z\\^_]/.test(body)) continue;      // "$5$" is money, not maths
        frag = frag || document.createDocumentFragment();
        frag.appendChild(document.createTextNode(text.slice(last, m.index)));
        frag.appendChild(texNodes(body));
        last = m.index + m[0].length;
      }
      if (!frag) return;
      frag.appendChild(document.createTextNode(text.slice(last)));
      n.parentNode.replaceChild(frag, n);
    });
  }
  // ^x and ^{x} in a reply as superscript (tRNA^Pyl); text nodes only, code untouched
  function supify(root) {
    texify(root);
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {acceptNode: (n) =>
      (n.parentElement && n.parentElement.closest("code, pre, textarea, script, style")) ? NodeFilter.FILTER_REJECT : (n.nodeValue.indexOf("^") >= 0 ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP)});
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    nodes.forEach((n) => {
      const re = /([A-Za-z0-9)\]])\^(?:\{([^{}]{1,16})\}|([A-Za-z0-9+\-−]{1,10}))/g;
      const text = n.nodeValue;
      let last = 0, m, frag = null;
      while ((m = re.exec(text))) {
        frag = frag || document.createDocumentFragment();
        frag.appendChild(document.createTextNode(text.slice(last, m.index + m[1].length)));
        const sup = document.createElement("sup");
        sup.textContent = m[2] || m[3];
        frag.appendChild(sup);
        last = m.index + m[0].length;
      }
      if (!frag) return;
      frag.appendChild(document.createTextNode(text.slice(last)));
      n.parentNode.replaceChild(frag, n);
    });
  }
  function pct(n, d) { return d ? +(100 * n / d).toFixed(1) : 0; }
  function countAnswer(c, args) {
    // every value the result holds is a headline candidate; the one the reply quotes first becomes the headline
    // (selectCards), otherwise the residue count (or an attribute's mean). Detail rows show only when they bear on it.
    const spec = c.spec || args.spec || "";
    if (!c.atoms) return {warn: "Nothing matches " + spec + ". That is not a count of zero."};
    const a = {kind: "cx", rows: [], cands: [], spec: spec};
    const fields = {};
    const cand = (n, big, of, label, kind, val) => {
      if (typeof n === "number" && isFinite(n)) a.cands.push({n: n, big: big, of: of, label: label, kind: kind, val: val});
    };
    const attr = c.attribute && c.attribute.mean != null ? c.attribute : null;
    const poly = typeof c.residues === "object" && c.residues ? c.residues.protein_or_nucleic : c.residues;
    const sh = c.share_of_model;
    const plainOf = c.atoms + " atoms in " + c.chains + (c.chains === 1 ? " chain" : " chains") + " · " + spec;
    if (attr) {
      const nm = attr.name === "bfactor" ? "B-factor" : attr.name;
      a.generic = {n: attr.mean, big: fmt(attr.mean) + " mean " + nm, of: "over " + attr.atoms + " atoms of " + spec + (attr.over ? " (" + attr.over + ")" : ""),
                   label: "Mean " + nm, kind: "attr", val: fmt(attr.mean)};
      a.rows.push(["muted", "lowest " + fmt(attr.min) + " at " + attr.min_at + " · highest " + fmt(attr.max) + " at " + attr.max_at, "attr"]);
      cand(attr.min, fmt(attr.min) + " lowest " + nm, "at " + attr.min_at + " · " + spec, "Lowest " + nm, "attr", fmt(attr.min));
      cand(attr.max, fmt(attr.max) + " highest " + nm, "at " + attr.max_at + " · " + spec, "Highest " + nm, "attr", fmt(attr.max));
      const p = c.attribute_protein_or_nucleic_only;
      if (p && p.mean != null) {
        a.rows.push(["", "Protein or nucleic atoms only: " + fmt(p.mean) + " mean over " + p.atoms + " atoms", "attr"]);
        cand(p.mean, fmt(p.mean) + " mean " + nm, "protein or nucleic atoms only, " + p.atoms + " atoms · " + spec, "Mean " + nm, "attr", fmt(p.mean));
        fields.attribute_protein_or_nucleic_only = p;
      }
      fields.attribute = attr;
    } else {
      // a spec of waters, ligands or ions only ('#1:HOH') has no polymer residues: its headline is all it matched
      const others = typeof c.residues === "object" && c.residues && !poly && c.residues.total ? c.residues.total : 0;
      const n = others || poly;
      a.generic = {n: n, big: n + (n === 1 ? " residue" : " residues"), of: (others ? "waters, ligands and ions · " : "") + plainOf, label: "Residues", kind: "generic", val: String(n),
                   ofShare: sh ? sh.protein_or_nucleic_residues_matched + " of " + sh.protein_or_nucleic_residues_in_model + " protein or nucleic residues in the model (" + sh.percent + "%) · " + spec : ""};
      if (typeof c.residues === "object" && c.residues && !others) {
        a.rows.push(["muted", "Plus " + c.residues.waters_ligands_ions + " waters, ligands and ions, not counted above.", "generic"]);
        cand(c.residues.total, c.residues.total + " residues", "waters, ligands and ions included · " + spec, "All residues", "total", String(c.residues.total));
      }
      fields.residues = c.residues; fields.atoms = c.atoms; fields.chains = c.chains;
    }
    const ss = c.secondary_structure;
    if (ss) {
      a.ssN = ss.of_protein_residues;
      a.rows.push(["", "Helix " + ss.helix + " of " + ss.of_protein_residues + " protein residues (" + ss.percent.helix + "%) · strand " + ss.strand + " (" + ss.percent.strand + "%) · coil " + ss.coil + " (" + ss.percent.coil + "%)", "ss"]);
      fields.secondary_structure = ss;
      // a spec that already filters by secondary structure ("/A & strand") is 100% of itself: that is not an answer,
      // the share of the model is
      const whole = sh && ["helix", "strand", "coil"].some((k) => ss[k] === ss.of_protein_residues);
      if (whole) cand(sh.protein_or_nucleic_residues_matched, sh.percent + "% of the model's residues",
                      sh.protein_or_nucleic_residues_matched + " of " + sh.protein_or_nucleic_residues_in_model + " protein or nucleic residues · " + spec,
                      "Share of the model", "share", sh.percent + "%");
      else [["helix", "Helix"], ["strand", "Strand"], ["coil", "Coil"]].forEach(([k, L]) => {
        const of = ss[k] + " of " + ss.of_protein_residues + " protein residues · " + spec;
        cand(ss.percent[k], ss.percent[k] + "% " + k, of, L, "ss", ss.percent[k] + "%");
        cand(ss[k], ss.percent[k] + "% " + k, of, L, "ss", ss.percent[k] + "%");
      });
    }
    // counts by residue name ("how many Met and Ile"): the reply quotes these, not the total, so they are the headline
    const bn = c.residues_by_name;
    if (bn && !attr) {
      const names = Object.keys(bn).filter((k) => typeof bn[k] === "number");
      // only for a spec that names a few residue types: in a whole chain some count always equals a quoted number
      const all = names.map((k) => k + " " + bn[k]).join(" · ");
      if (names.length > 1 && names.length <= 4) names.forEach((k) => cand(bn[k], all, "residues by name · " + spec, "Residues by name", "byname", all));
      fields.residues_by_name = bn;
    }
    const bp = c.base_pairs;
    if (bp && bp.not_computed) a.rows.push(["muted", "Base pairs: " + bp.not_computed, "bp"]);
    else if (bp && typeof bp.total === "number") {
      const kinds = Object.keys(bp).filter((k) => typeof bp[k] === "number" && k !== "total");
      a.rows.push(["", bp.total + " base pairs: " + kinds.map((k) => k + " " + bp[k]).join(", "), "bp"]);
      fields.base_pairs = bp;
      kinds.forEach((k) => cand(bp[k], bp[k] + " " + k + " base pairs", "of " + bp.total + " base pairs · " + spec, k + " base pairs", "bp", String(bp[k])));
      cand(bp.total, bp.total + " base pairs", kinds.map((k) => k + " " + bp[k]).join(", ") + " · " + spec, "Base pairs", "bp", String(bp.total));
    }
    if (sh) {
      fields.share_of_model = sh;
      cand(sh.percent, sh.percent + "% of the model's residues", sh.protein_or_nucleic_residues_matched + " of " + sh.protein_or_nucleic_residues_in_model + " protein or nucleic residues · " + spec,
           "Share of the model", "share", sh.percent + "%");
    }
    if (c.by_chain) {
      fields.by_chain = c.by_chain;
      Object.keys(c.by_chain).forEach((k) => {
        const v = c.by_chain[k], n = typeof v === "object" && v ? v.residues : v;
        cand(n, n + " residues in " + k, "of " + poly + " residues · " + spec, "Residues in " + k, "chain", String(n));
      });
    }
    const ca = c.closest_approach;
    if (ca && ca.distance_A != null) {
      const between = (ca.between || []).join(" and ");
      fields.closest_approach = ca;
      cand(ca.distance_A, fmt(ca.distance_A) + " Å closest approach", between ? "between " + between : spec, "Closest approach", "ca", fmt(ca.distance_A) + " Å");
    }
    const far = c.largest_distance_A;
    if (far && typeof far.distance_A === "number") {
      cand(far.distance_A, fmt(far.distance_A) + " Å largest distance", "between " + (far.between || []).join(" and ") + " · every pair of " + far.atoms + " atoms · " + spec,
           "Largest distance", "far", fmt(far.distance_A) + " Å");
      fields.largest_distance_A = far;
    }
    const farAll = c.largest_distance_with_waters_and_ligands_A;
    if (farAll && typeof farAll.distance_A === "number") {
      cand(farAll.distance_A, fmt(farAll.distance_A) + " Å largest distance", "waters and ligands included, between " + (farAll.between || []).join(" and ") + " · " + spec,
           "Largest distance", "far", fmt(farAll.distance_A) + " Å");
      fields.largest_distance_with_waters_and_ligands_A = farAll;
    }
    const near = c.smallest_distance_between_residues_A;
    if (near && typeof near.distance_A === "number") {
      cand(near.distance_A, fmt(near.distance_A) + " Å smallest distance", "between " + (near.between || []).join(" and ") + " · every pair in different residues, " + near.atoms + " atoms · " + spec,
           "Smallest distance", "near", fmt(near.distance_A) + " Å");
      fields.smallest_distance_between_residues_A = near;
    }
    [[c.radius_of_gyration_A, ""], [c.radius_of_gyration_with_waters_and_ligands_A, "waters and ligands included, "]].forEach(([rg, only]) => {
      if (!rg || rg.mass_weighted == null) return;
      fields[only ? "radius_of_gyration_with_waters_and_ligands_A" : "radius_of_gyration_A"] = rg;
      cand(rg.mass_weighted, fmt(rg.mass_weighted) + " Å radius of gyration", only + "mass-weighted over " + rg.atoms + " atoms · " + spec, "Radius of gyration", "rg", fmt(rg.mass_weighted) + " Å");
      cand(rg.unweighted, fmt(rg.unweighted) + " Å radius of gyration", only + "each atom counted once, over " + rg.atoms + " atoms · " + spec, "Radius of gyration", "rg", fmt(rg.unweighted) + " Å");
    });
    const ic = c.residues_with_insertion_codes;
    if (ic && ic.count != null) {
      const which = Array.isArray(ic.which) ? ic.which.slice(0, 12).join(", ") + (ic.which.length > 12 ? " …" : "") : String(ic.which || "");
      fields.residues_with_insertion_codes = ic;
      cand(ic.count, ic.count + (ic.count === 1 ? " residue" : " residues") + " with insertion codes", which || spec, "Residues with insertion codes", "ic", String(ic.count));
    }
    cand(a.generic.n, a.generic.big, a.generic.of, a.generic.label, a.generic.kind, a.generic.val);
    if (sh) cand(sh.protein_or_nucleic_residues_matched, a.generic.big, a.generic.of, a.generic.label, "generic", a.generic.val);
    if (c.atoms > 1) cand(c.atoms, c.atoms + " atoms", c.chains + (c.chains === 1 ? " chain" : " chains") + " · " + spec, "Atoms", "atoms", String(c.atoms));
    a.big = a.generic.big; a.of = a.generic.of;
    a.fact = {label: a.generic.label, value: a.generic.val, of: a.generic.of};
    // the sentence says what was done, not the value: the headline can change to the metric the reply quotes
    const also = [];
    if (ss) also.push("read their secondary structure");
    if (bp && typeof bp.total === "number") also.push("found the base pairs");
    if (fields.closest_approach || fields.largest_distance_A || fields.largest_distance_with_waters_and_ligands_A || fields.smallest_distance_between_residues_A) also.push("measured distances between atoms");
    if (fields.radius_of_gyration_A || fields.radius_of_gyration_with_waters_and_ligands_A) also.push("measured the radius of gyration");
    a.say = (attr ? "ChimeraX read the " + (attr.name === "bfactor" ? "B-factor" : attr.name) + " of each atom that " + spec + " matches"
                  : "ChimeraX counted the atoms, residues and chains that " + spec + " matches") + " in the open structure" +
      (also.length ? (also.length > 1 ? ", " + also.slice(0, -1).join(", ") + " and " : " and ") + also[also.length - 1] : "") + ", with Pellaeon's count_atoms tool.";
    a.ev = evidence("count_atoms", args, fields);
    return a;
  }
  function seqAnswer(c, args) {
    if (Array.isArray(c.sequences) && c.length == null) return null;   // several typed sequences, none chosen: no single answer
    const chain = c.chain || args.chain || "";
    // a sequence the model passed that the user did not type is not "the typed sequence"
    const passed = !chain && typeof c.source === "string" && c.source.indexOf("the sequence passed") === 0;
    const where = chain || (passed ? "the sequence the model passed" : "the typed sequence");
    const unit = c.type === "protein" ? "residues" : (/nuc|rna|dna/i.test(String(c.type || "")) ? "nucleotides" : "letters");
    // an open chain is read by ChimeraX; typed letters are counted by Pellaeon itself
    const a = chain ? {kind: "cx", rows: []}
      : {kind: "calc", rows: [], label: "computed by Pellaeon from " + (typeof c.source === "string" && c.source ? c.source.replace(/^(?!the )/, "the ") : "the typed sequence")};
    const tagText = a.label || SOURCES.cx;
    const fields = {length: c.length, type: c.type};
    if (c.source) fields.source = c.source;
    const okP = (x) => x && !x.error && x.letters;
    const p = okP(c.positions) ? c.positions : okP(c.as_residue_numbers) ? c.as_residue_numbers
      : okP(c.as_positions_counted_from_the_chain_start) ? c.as_positions_counted_from_the_chain_start : null;
    const asked = c.positions || c.as_residue_numbers || c.as_positions_counted_from_the_chain_start;
    let did = "counted the " + unit + " of";      // for the sentence in the details
    if (c.motif) {
      const n = c.motif.found != null ? c.motif.found : (c.motif.starts || []).length;
      a.big = n + (n === 1 ? " match of " : " matches of ") + c.motif.motif;
      a.of = "in " + where + " (" + c.length + " " + unit + ")";
      const at = c.motif.starts_at_residue_number || c.motif.starts;
      if (at && at.length) a.rows.push(["muted", "Starts at " + (c.motif.starts_at_residue_number ? "residue numbers " : "positions ") + at.slice(0, 20).join(", ") + (at.length > 20 ? " …" : "")]);
      fields.motif = c.motif;
      did = "found the matches of " + c.motif.motif + " in";
      a.fact = {label: c.motif.motif + " matches", value: String(n), of: where, source: tagText}; a.quoteN = n;
    } else if (asked) {
      if (!p) return {warn: (c.positions || c.as_residue_numbers || {}).error || (c.as_positions_counted_from_the_chain_start || {}).error || "No letters at those positions."};
      a.big = p.letters; a.mono = true; a.quoteText = p.letters;
      const span = p === c.as_positions_counted_from_the_chain_start ? "positions " + (p.start || "") + "–" + (p.end || "") + " counted from the chain start"
        : p.residue_numbers != null ? "residues " + (Array.isArray(p.residue_numbers) ? p.residue_numbers.join(", ") : p.residue_numbers)
        : "positions " + (p.start || "") + "–" + (p.end || "");
      a.of = span + " of " + where;
      did = "read " + span + " of";
      const other = p === c.as_residue_numbers ? c.as_positions_counted_from_the_chain_start : p === c.as_positions_counted_from_the_chain_start ? c.as_residue_numbers : null;
      if (okP(other)) a.rows.push(["warn", (other === c.as_residue_numbers ? "By residue number instead: " : "Counted from the chain start instead: ") + other.letters + " (the two numberings differ in this chain)"]);
      else if (other && other.error) a.rows.push(["muted", (other === c.as_residue_numbers ? "By residue number: " : "Counted from the chain start: ") + other.error]);
      if (c.positions) fields.positions = c.positions;
      if (c.as_residue_numbers) fields.as_residue_numbers = c.as_residue_numbers;
      if (c.as_positions_counted_from_the_chain_start) fields.as_positions_counted_from_the_chain_start = c.as_positions_counted_from_the_chain_start;
    } else {
      if (c.length == null) return null;
      a.big = c.length + " " + unit;
      a.of = where + (c.residues_in_model != null ? " · " + c.residues_in_model + " of " + c.length + " in the model" : "");
      fields.residues_in_model = c.residues_in_model;
      a.fact = {label: "Length", value: c.length + " " + unit, of: where, source: tagText}; a.quoteN = c.length;
    }
    // a transform asked for (reverse complement, complement, reverse): its letters are the answer, the letters as read
    // and the other reading of the positions beside them
    const tr = String(args.transform || "").trim().toLowerCase().replace(/[\s-]+/g, "_");
    const T = c.transform;
    let shownTr = false;
    if (tr && T && typeof T === "object" && !c.motif && (p || !asked)) {
      fields.transform = T;
      const block = !asked ? "the whole chain" : p === c.as_residue_numbers ? "as_residue_numbers"
        : p === c.as_positions_counted_from_the_chain_start ? "as_positions_counted_from_the_chain_start" : "positions";
      const letters = T.error ? null : T[chain ? tr + " of " + block : tr];
      const NAMES = {reverse_complement: "reverse complement (5′→3′)", complement: "complement (3′→5′ as written)", reverse: "reverse (3′→5′ read 5′→3′)"};
      if (T.error) a.rows.push(["warn", T.error]);
      else if (typeof letters === "string" && letters && NAMES[tr]) {
        shownTr = NAMES[tr].split(" (")[0];
        a.rows.unshift(["muted", "As read: " + (asked ? p.letters : c.length + " " + unit)]);
        a.of = NAMES[tr] + " of " + (asked ? a.of : where);
        a.big = letters; a.mono = true; a.quoteText = letters; a.quoteN = null;
        if (a.fact) a.fact = {label: NAMES[tr].split(" (")[0].replace(/^./, (x) => x.toUpperCase()), value: letters, of: a.of, source: tagText};
        Object.keys(T).filter((k) => k.indexOf("instead_positions_") === 0).forEach((k) => {
          a.rows.push(["warn", "Positions " + k.replace(/^instead_positions_([^_]+)_of_the_.*$/, "$1") + " counted in the " + tr.replace(/_/g, " ") + " instead: " + T[k]]);
        });
      }
    }
    const lc = c.letter_counts_whole_chain || c.letter_counts;
    if (lc && lc.total && !c.motif && !asked && !shownTr) {
      a.rows.push(["", Object.keys(lc.counts || {}).slice(0, 5).map((k) => k + " " + lc.counts[k] + " of " + lc.total + " (" + lc.percent[k] + "%)").join(" · ")]);
      fields[c.letter_counts_whole_chain ? "letter_counts_whole_chain" : "letter_counts"] = lc;
    }
    if (c.modified_residues) a.rows.push(["muted", "Modified residues are counted as their parent letter."]);
    a.say = (chain ? "ChimeraX read the sequence of " + chain + " from the open structure; Pellaeon's sequence_positions tool " + did + " it"
                   : "Pellaeon's sequence_positions tool " + did + " " + where + (c.length != null ? " (" + c.length + " " + unit + ")" : "")) +
      (shownTr ? ", then wrote the " + shownTr + " of " + (asked ? "those letters" : "the sequence") : "") + ".";
    a.ev = evidence("sequence_positions", args, fields);
    return a;
  }
  function calcAnswer(c, args) {
    const conv = c.converted;
    const v = conv ? conv.result : c.result;
    // Pellaeon did the arithmetic only: the numbers and the formula are the model's, and may be wrong
    const a = {kind: "calc", big: fmt(v) + (conv ? " " + conv.to : ""), of: c.expression + (conv ? " (" + conv.from + " to " + conv.to + ")" : ""), rows: [],
               note: "the numbers and the formula came from the model"};
    a.say = "Pellaeon's calculate tool evaluated " + c.expression + (conv ? " and converted the result from " + conv.from + " to " + conv.to : "") + ".";
    a.ev = evidence("calculate", args, {result: c.result, rounded: c.rounded, converted: conv,
                                        source: "the numbers and the formula came from the model; Pellaeon did the arithmetic"});
    a.fact = {label: "Calculated", value: a.big, of: c.expression}; a.quoteN = v;
    return a;
  }
  function resultCard(name, c, results, args) {
    args = args || {};
    const box = document.createElement("div");
    box.className = "rcard";
    let h = "";
    const COMPUTED = {count_atoms: countAnswer, sequence_positions: seqAnswer, calculate: calcAnswer};
    if (c.error) {
      h = '<div class="rrow err">' + esc(c.error) + "</div>";
      // an unresolved mapping: nothing was placed; each button runs the tool for one explicit choice
      if ((c.choices || []).length) h += '<div class="rrow">Choose: ' + c.choices.map((ch, i) => '<button class="secondary small" data-choice="' + i + '">' + esc(ch.label) + "</button>").join(" ") + "</div>";
    } else if (COMPUTED[name]) {
      const a = COMPUTED[name](c, args);
      if (!a) return null;
      if (a.warn) h = '<div class="rrow warn">' + esc(a.warn) + "</div>";
      else {
        box.classList.add("answer"); h = answerHTML(a);
        box._ans = a;
        if (a.fact) box._fact = addFact(a.fact.label, a.fact.value, a.fact.of, a.kind, a.fact.source);
      }
    } else if (name === "compare_structures") {
      h += '<div class="rrow"><b>' + esc(c.compared) + "</b> superposed on <b>" + esc(c.reference) + "</b>" + (c.chain && c.chain !== "all" ? " (chain " + esc(c.chain) + ")" : "") + "</div>";
      if (c.paired_residues != null) {
        h += '<div class="rrow"><b>' + c.residues_over_2A + " of " + c.paired_residues + " compared residues moved more than 2 Å</b> · mean Cα shift <b>" + c.mean_displacement + " Å</b> · max <b>" + c.max_displacement + " Å</b>" + (c.not_compared ? " · " + c.not_compared + " not compared (lavender)" : "") + "</div>";
        if ((c.moving_regions || []).length) h += '<div class="rrow">Segments with shifts over 2 Å (maximum in each): ' + c.moving_regions.map((r) => viewLink(r.spec, r.chain + ":" + r.range + " (" + r.max + " Å)")).join(", ") + "</div>";
      }
      if (c.fit_rmsd != null) {
        h += '<div class="rrow muted">Fit: RMSD ' + c.fit_rmsd + " Å over the " + c.fit_pairs + " Cα pairs MatchMaker kept after pruning" + (c.all_rmsd != null ? "; over all " + c.all_pairs + " aligned pairs " + c.all_rmsd + " Å" : "") + ". Displacements are measured after this fit; gray means close after the fit, not immobile.</div>";
      } else if (c.rmsd) h += '<div class="rrow muted">' + esc(c.rmsd) + "</div>";
      if (c.pairing_fallback) h += '<div class="rrow warn">' + esc(c.pairing_note || "Paired by residue number, not by alignment.") + "</div>";
      if (c.coloring) h += '<div class="rrow muted">' + esc(c.coloring) + "</div>";
      if (c.ref_spec) h += '<div class="rrow"><button class="secondary small" data-rerun="show ' + esc(c.ref_spec) + ' models">Show reference</button> <button class="secondary small" data-rerun="hide ' + esc(c.ref_spec) + ' models">Hide reference</button> <button class="secondary small" data-rerun="view ' + esc(c.other_spec || c.compared) + '">Frame</button></div>';
      if (c.note) h += '<div class="rrow muted">' + esc(c.note) + "</div>";
    } else if (name === "save_figure") {
      h += '<div class="rrow"><b>Figure saved</b> to <code>' + esc(c.folder) + "</code> · " + c.width + "×" + c.height + (c.report ? " · report " + esc(c.report) : "") + "</div>";
      h += '<div class="rrow muted">' + esc((c.files || []).join(" · ")) + "</div>";
      if (c.legend) h += '<details class="tool inner text-only"><summary><span class="label">Legend</span></summary><div class="cmd-info">' + esc(c.legend) + "</div></details>";
      if (c.methods) h += '<details class="tool inner text-only"><summary><span class="label">Methods</span></summary><div class="cmd-info">' + esc(c.methods) + "</div></details>";
      if (c.note) h += '<div class="rrow warn">' + esc(c.note) + "</div>";
    } else if (name === "tidy_labels") {
      h += '<div class="rrow"><b>Labels tidied</b>: ' + c.labels + " on screen · " + c.kept + " kept · " + c.moved + " nudged · " + c.removed + " removed</div>";
      if ((c.removed_labels || []).length) h += '<div class="rrow muted">Removed: ' + esc(c.removed_labels.join(", ")) + "</div>";
      if (c.note) h += '<div class="rrow muted">' + esc(c.note) + "</div>";
    } else if (name === "table_overlay" || name === "fetch_annotation") {
      h += '<div class="rrow"><b>' + esc(c.column) + "</b> from table <b>" + esc(c.dataset) + "</b> on " + esc(c.model) + " · " + esc(c.numbering || "") + "</div>";
      if (c.mapped != null) h += '<div class="rrow">' + c.mapped + " residues placed (chains " + esc((c.chains || []).join(", ")) + ") · " + (c.n_missing || 0) + " table positions not in the structure" + (c.n_mismatches ? " · <b>" + c.n_mismatches + " reference-residue mismatches skipped</b>" : "") + "</div>";
      if (c.legend) h += '<div class="rrow muted">' + esc(c.legend) + "</div>";
      if ((c.missing || []).length) h += '<div class="rrow muted">Not found: ' + esc(c.missing.slice(0, 30).join(", ")) + (c.n_missing > 30 ? " …" : "") + "</div>";
      if ((c.mismatches || []).length) h += '<div class="rrow warn">' + esc(c.mismatches.slice(0, 6).join("; ")) + (c.n_mismatches > 6 ? " …" : "") + "</div>";
      if ((c.missing_chains || []).length) h += '<div class="rrow warn">' + c.rows_unresolved + " rows name chain " + esc(c.missing_chains.join(", ")) + ", which " + esc(c.model) + " does not have: not placed</div>";
      if (c.placed_by && Object.keys(c.placed_by).length) h += '<div class="rrow muted">Placed by: ' + esc(Object.entries(c.placed_by).map(([k, v]) => v + " " + (PLACED[k] || k)).join(", ")) + "</div>";
      if (c.note) h += '<div class="rrow muted">' + esc(c.note) + "</div>";
    } else if (name === "annotate") {
      h += '<div class="rrow"><b>' + esc(c.kind || "") + "</b> · " + esc(c.source || "") + "</div>";
      if (c.message) h += '<div class="rrow muted">' + esc(c.message) + "</div>";
      if (c.mapped != null) h += '<div class="rrow">' + c.mapped + " mapped, " + c.unmapped + " unmapped" + (c.reference_mismatch ? ", <b>" + c.reference_mismatch + " reference-residue mismatches skipped</b>" : "") + " · chains " + esc((c.chains || []).join(", ")) + (c.labeled ? " · " + c.labeled + " labels" : "") + "</div>";
      if (c.legend) h += '<div class="rrow muted">' + esc(c.legend) + "</div>";
      if (c.mapping_note) h += '<div class="rrow warn">' + esc(c.mapping_note) + "</div>";
      if (c.status && Object.keys(c.status).length) h += '<div class="rrow muted">Placed by: ' + esc(Object.entries(c.status).map(([k, v]) => v + " " + (PLACED[k] || k)).join(", ")) + "</div>";
      if ((c.pathogenic || []).length) h += '<div class="rrow">Pathogenic: ' + c.pathogenic.slice(0, 20).map((p) => { const m = String(p).match(/(\d+)/); return m ? viewLink((c.model || "#1") + ":" + m[1], p) : esc(p); }).join(", ") + (c.pathogenic.length > 20 ? " …" : "") + "</div>";
      if ((c.annotations || []).length && !(c.pathogenic || []).length) h += '<div class="rrow muted">' + c.annotations.slice(0, 8).map((a) => esc(a.type + " " + a.residues + (a.description ? ": " + a.description.slice(0, 40) : ""))).join(" · ") + (c.annotations.length > 8 ? " …" : "") + "</div>";
      if (c.commands_failed) h += '<div class="rrow err">' + c.commands_failed + " command(s) failed</div>";
      if (c.note) h += '<div class="rrow muted">' + esc(c.note) + "</div>";
    }
    if (name === "compare_structures" && !c.error) {
      h += sourceRow("cx", evidence("compare_structures", args, {paired_residues: c.paired_residues, mean_displacement: c.mean_displacement,
        max_displacement: c.max_displacement, residues_over_2A: c.residues_over_2A, fit_rmsd: c.fit_rmsd, fit_pairs: c.fit_pairs}), "", "",
        "ChimeraX superposed " + c.compared + " on " + c.reference + " and measured how far each paired residue moved after the fit, with Pellaeon's compare_structures tool.");
      if (c.paired_residues != null) addFact("Mean Cα shift", c.mean_displacement + " Å", c.paired_residues + " residues · " + c.compared + " on " + c.reference, "cx");
    }
    if (results.length) {
      h += '<details class="tool inner"' + (state.view.show_command_details ? " open" : "") + '><summary><span class="dot ' + (results.every((r) => r.ok) ? "ok" : "err") + '"></span><span class="label">' + results.length + " command" + (results.length === 1 ? "" : "s") + ' run</span></summary><div class="cmds">' +
        results.map((r) => cmdRow(r.command, r.ok ? "ok" : "err", r.ok ? "" : r.error, [])).join("") + "</div></details>";
    }
    box.innerHTML = h;
    box.querySelectorAll("button[data-choice]").forEach((b) => {
      const ch = c.choices[+b.dataset.choice];
      b.onclick = () => send("tool_apply", {name: ch.tool}, ch.args);
    });
    return box;
  }
  const PLACED = {exact: "UniProt numbering as in the file", offset: "the file's UniProt offset", alignment: "sequence alignment",
                  structure: "the structure's own numbers"};
  // ---- PDB search: the candidates, folded to the chosen entry once one is opened
  function entryMeta(e) {
    const mol = (e.molecules || [])[0] || {};
    const bits = [];
    if (mol.organism) bits.push(mol.organism);
    if (e.method) bits.push(String(e.method).toLowerCase().replace(/^x-ray diffraction$/, "X-ray").replace(/^electron microscopy$/, "cryo-EM") + (e.resolution ? " " + e.resolution + " Å" : ""));
    if (e.year) bits.push(String(e.year));
    return bits.join(" · ");
  }
  function searchCard(c, args) {
    const entries = c.entries || [];
    const det = document.createElement("details");
    det.className = "search rcard";
    det.open = true;
    det.dataset.ids = entries.map((e) => String(e.pdb_id || "").toUpperCase()).join(" ");
    const listed = c.entries_listed != null ? c.entries_listed : entries.length;
    const total = c.matching_molecules_in_pdb != null ? c.matching_molecules_in_pdb : c.matches;
    det.dataset.total = total != null ? String(total) : "";
    const q = args.query || (c.searched && c.searched.query) || "";
    det.innerHTML = '<summary><span class="label">Searched the PDB' + (q ? " for “" + esc(q) + "”" : "") + " · " + listed + (listed === 1 ? " entry" : " entries") + " shown" +
      (total ? "; " + esc(total) + " matching molecules in the PDB" : "") + "</span></summary>" +
      '<div class="pick">' + entries.map((e) => '<div class="entry" data-id="' + esc(String(e.pdb_id || "").toUpperCase()) + '"><span><b>' + esc(e.pdb_id) + "</b> " + esc(e.title || "") + "</span>" +
        '<button class="secondary small" data-open-entry="' + esc(e.pdb_id) + '" title="Ask Pellaeon to open this entry">Open</button>' +
        '<span class="meta">' + esc(entryMeta(e)) + "</span></div>").join("") +
      (entries.length ? "" : '<div class="rrow muted">No PDB entry matches this search.</div>') + "</div>" +
      sourceRow("db", evidence("search_pdb", args, {searched: c.searched, entries_listed: c.entries_listed, matching_molecules_in_pdb: c.matching_molecules_in_pdb, matches: c.matches}), "RCSB PDB text search",
                "", "Pellaeon's search_pdb tool asked the RCSB PDB text search" + (q ? " for “" + q + "”" : "") + "; RCSB answered with " +
                (total ? total + " matching molecules, of which " : "") + listed + (listed === 1 ? " entry is" : " entries are") + " listed here.");
    supify(det.querySelector(".pick"));
    return det;
  }
  function markOpened(id) {
    id = String(id || "").toUpperCase();
    const found = Array.from(document.querySelectorAll("#transcript details.search:not(.chosen)")).reverse()
      .find((d) => (d.dataset.ids || "").split(" ").indexOf(id) >= 0);
    if (!found) return;
    const n = (found.dataset.ids || "").split(" ").filter(Boolean).length;
    found.classList.add("chosen");
    found.open = false;
    found.querySelector("summary .label").innerHTML = "Searched the PDB · opened <b>" + esc(id) + "</b> · " + (n - 1) + " other " + (n - 1 === 1 ? "entry" : "entries") + " shown" +
      (found.dataset.total ? "; " + esc(found.dataset.total) + " matching molecules in the PDB" : "");
    const row = found.querySelector('.entry[data-id="' + id.replace(/[^A-Z0-9]/g, "") + '"]');
    if (row) { row.classList.add("picked"); const b = row.querySelector("button"); if (b) b.remove(); }
  }

  // ---- Facts: every value computed in this chat, with its source
  function resetFacts() { state.facts = []; renderFacts(); }
  function renderFacts() {
    const f = state.facts;
    $("nfacts").textContent = String(f.length);
    $("facts-empty").hidden = !!f.length;
    $("facts-table").hidden = !f.length;
    $("btn-copy-facts").hidden = !f.length;
    $("facts-body").innerHTML = f.map((r) => "<tr><td>" + esc(r.label) + '</td><td class="num">' + esc(r.value) + '</td><td class="muted">' + esc(r.of) +
      '</td><td><span class="tag static ' + esc(r.kind) + '">' + esc(r.source || SOURCES[r.kind] || r.kind) + "</span></td></tr>").join("");
  }
  function factsText() {
    return ["Value\tResult\tOf\tSource"].concat(state.facts.map((r) => [r.label, r.value, r.of, r.source || SOURCES[r.kind] || r.kind].join("\t"))).join("\n");
  }
  function copyText(text) {
    if (window.PELLAEON_HTTP && navigator.clipboard) { navigator.clipboard.writeText(text).then(() => toast("Copied", "ok"), () => send("copy", {text: text})); }
    else send("copy", {text: text});
  }
  function confirmCard(msg) {
    const t = turn(msg.id);
    if (msg.python) { scriptCard(t, msg); return; }
    const card = document.createElement("div");
    card.className = "card";
    const why = msg.reasons.map((r, i) => (r ? "• " + msg.commands[i] + " — " + r : "")).filter(Boolean).join("\n");
    card.dataset.confirm = msg.confirm_id;
    card.innerHTML = "<b>Pellaeon wants to run these commands. OK?</b>" +
      (why ? '<div class="why">' + esc(why) + "</div>" : "") +
      "<textarea>" + esc(msg.commands.join("\n")) + "</textarea>" +
      '<div class="btns"><button class="secondary skip">Skip</button><button class="primary run">Run</button></div>';
    const finish = (decision) => {
      const raw = card.querySelector("textarea").value;
      const lines = raw.split("\n").map((s) => s.trim()).filter(Boolean);
      send("confirm", {confirm_id: msg.confirm_id, decision: decision}, lines);
      card.classList.add("done");
      card.querySelectorAll("button, textarea").forEach((b) => (b.disabled = true));
    };
    card.querySelector(".run").onclick = () => finish("run");
    card.querySelector(".skip").onclick = () => finish("skip");
    t.el.appendChild(card);
    t.textEl = null;
    scrollDown();
  }
  // ---- scripts: the review card stays in the chat with the decision and, when run, the output
  function scriptPurpose(code) {
    // the model's one-line statement, when the script opens with a comment saying what it does
    const m = String(code || "").match(/^\s*#\s*(.{6,200})/);
    return m ? m[1].trim() : "";
  }
  function scriptCardEl(code, opts) {
    const card = document.createElement("div");
    card.className = "card script";
    const purpose = opts && opts.purpose !== undefined ? opts.purpose : scriptPurpose(code);
    card.innerHTML = '<div class="shead"><span>Script the model wrote</span><span class="tag py state">needs your OK</span></div>' +
      (purpose ? '<div class="say"><b>The model\'s note in the script:</b> ' + esc(purpose) + "</div>" : "") +
      '<textarea spellcheck="false">' + esc(code) + "</textarea>" +
      '<div class="sfoot"><button class="primary run">Run</button><button class="secondary skip">Don\'t run</button>' +
      '<span class="muted small warn-run">Unlike the built-in tools, a script can change your session and files on this computer.</span></div>' +
      '<div class="out" hidden></div>';
    const ta = card.querySelector("textarea");
    ta.rows = Math.min(14, Math.max(3, String(code || "").split("\n").length + 1));
    return card;
  }
  function scriptDecided(card, decision) {
    if (!card || card.classList.contains("decided")) return;
    card.classList.add("done", "decided");
    card.dataset.decision = decision || "";
    card.querySelectorAll("button, textarea").forEach((b) => (b.disabled = true));
    card.querySelectorAll(".sfoot button, .sfoot .warn-run").forEach((b) => b.remove());
    const st = card.querySelector(".state");
    st.textContent = decision === "run" ? "approved by you" : decision === "skip" ? "not run · you said no" : decision === "stop" ? "not run · stopped"
      : decision === "notrun" ? "did not run" : "no record of a decision";
  }
  function scriptOutput(card, c, ok) {
    if (!card || card.dataset.decision === "skip" || card.dataset.decision === "stop") return;
    if (!(c && typeof c === "object") && ok === false) { scriptDecided(card, "notrun"); return; }
    scriptDecided(card, "run");
    const out = card.querySelector(".out");
    const st = card.querySelector(".state");
    if (c && typeof c === "object") {
      if (c.ran_code) {
        // the user changed the script before running it: show what actually ran
        const ta = card.querySelector("textarea");
        ta.value = c.ran_code;
        ta.style.height = "auto";
        ta.style.height = Math.min(260, ta.scrollHeight + 4) + "px";   // long lines wrap: fit what ran
        card.querySelector(".shead span").textContent = "Script the model wrote, edited by you";
      }
      const text = String(c.stdout || "").trim();
      st.textContent = c.ok ? "approved by you · ran" : "approved by you · failed";
      out.innerHTML = '<div class="muted small">Output</div><pre>' + esc(text || "(printed nothing)") + "</pre>" +
        (c.error ? '<div class="cmd-err">' + esc(c.error) + "</div>" : "") +
        (c.ok ? sourceRow("py", evidence("run_python", {}, {output: text.length > 400 ? text.slice(0, 397) + "…" : text, script: "shown above, approved by you"}), "not a built-in ChimeraX measurement",
                         "", "Printed by the script above, which the model wrote and you approved before it ran.") : "");
      out.classList.add("rcard-like");
      if (c.ok) card._stdout = text;
      out.hidden = false;
    }
  }
  function scriptCard(t, msg) {
    const card = scriptCardEl((msg.commands || [""])[0], {});
    card.dataset.confirm = msg.confirm_id;
    const finish = (decision) => {
      const code = card.querySelector("textarea").value;
      send("confirm", {confirm_id: msg.confirm_id, decision: decision}, [code]);
      scriptDecided(card, decision);
    };
    card.querySelector(".run").onclick = () => finish("run");
    card.querySelector(".skip").onclick = () => finish("skip");
    t.el.appendChild(card);
    t.scriptCard = card;
    t.textEl = null;
    scrollDown();
  }
  function questionCardEl(question, options) {
    const card = document.createElement("div");
    card.className = "card question";
    card.dataset.question = question || "";
    card._options = options || [];
    card.innerHTML = "<b>" + esc(question) + "</b>" +
      ((options || []).length ? '<div class="opts">' + options.map((o) => '<button class="secondary" data-answer="' + esc(o) + '">' + esc(o) + "</button>").join("") + "</div>" : "") +
      '<div class="muted small">…or just type your answer below.</div>';
    card.querySelectorAll("[data-answer]").forEach((b) => (b.onclick = () => { submit(b.dataset.answer); card.classList.add("done"); }));
    supify(card);
    return card;
  }
  function foldQuestions(answer) {
    // the next request answers an open question: the card folds to one line. True when one was answered.
    const open = document.querySelectorAll("#transcript .card.question:not(.answered)");
    open.forEach((card) => {
      const chose = (card._options || []).indexOf(answer) >= 0;
      card.classList.add("done", "answered");
      card.title = card.dataset.question || "";
      card.innerHTML = '<div class="answered-line">' + (chose ? "You chose: " : "You answered: ") + "<b>" + esc(answer) + "</b></div>";
      supify(card);
    });
    return open.length > 0;
  }
  function questionCard(msg) {
    const t = turn(msg.id);
    t.el.appendChild(questionCardEl(msg.question, msg.options || []));
    t.textEl = null;
    scrollDown();
  }
  function rerunResult(msg) {
    const results = msg.results || [];
    if (msg.skipped) { toast("Skipped", "warn"); return; }
    if (!results.length && msg.error) { toast(msg.error, "error"); return; }
    const el = document.createElement("div");
    el.className = "msg assistant";
    el.innerHTML = '<details class="tool" open><summary><span class="dot ' + (results.every((r) => r.ok) ? "ok" : "err") + '"></span><span class="label">Re-ran ' + results.length + " command" + (results.length === 1 ? "" : "s") + '</span></summary><div class="cmds">' +
      results.map((r) => cmdRow(r.command, r.ok ? "ok" : "err", r.ok ? "" : r.error, r.ok ? (r.info || []).slice(0, 4) : [])).join("") + "</div></details>";
    $("welcome") && $("welcome").remove();
    $("transcript").appendChild(el);
    results.forEach((r) => { const m = r.ok && String(r.command || "").match(OPEN_RE); if (m) markOpened(m[1]); });
    scrollDown(true);
  }

  // ---------------------------------------------------------------- scene strip
  function nothingOpen(st) {
    // only a state that lists no models is "nothing open"; no state or an error is not known to be empty
    return !!st && !st.error && Array.isArray(st.models) && !st.models.length;
  }
  function syncChips(none) {
    // the suggestions that act on a structure hide while nothing is open; the row goes when none is left
    document.querySelectorAll("#chips [data-needs-open]").forEach((b) => { b.hidden = none; });
    $("chips").hidden = !Array.from($("chips").children).some((b) => !b.hidden);
  }
  function renderScene(st) {
    syncChips(nothingOpen(st));
    const el = $("scene");
    if (!st || st.error) { el.textContent = ""; return; }
    const models = st.models || [];
    if (!models.length) { el.innerHTML = "<b>Nothing open</b> — the <i>Chimaera</i> awaits orders. Try: open 4hhb"; return; }
    const parts = models.slice(0, 6).map((m) => "<b>" + esc(m.id) + "</b> " + esc(m.name) +
      (m.chains && m.chains.length ? " (" + m.chains.slice(0, 6).map((c) => esc(c.id)).join(",") + (m.chains.length > 6 ? "…" : "") + ")" : ""));
    let s = parts.join(" · ");
    if (models.length > 6) s += " · +" + (models.length - 6) + " more";
    const sel = st.selection || {};
    if (sel.num_atoms) s += " · selected: " + sel.num_residues + " res";
    el.innerHTML = s;
  }

  // ---------------------------------------------------------------- settings page
  function presetById(id) { return state.presets.find((p) => p.id === id); }
  function splitPresets(presets, selected) {
    // the recommended providers first; the others behind a fold, open when the current provider is one of them
    const rec = ["chatgpt", "gemini", "ollama"];
    const top = presets.filter((p) => rec.indexOf(p.id) >= 0), more = presets.filter((p) => rec.indexOf(p.id) < 0);
    if (!top.length) return {top: presets, more: [], open: false};
    return {top: top, more: more, open: more.some((p) => p.id === selected)};
  }
  function renderPresets(selected) {
    const box = $("presets");
    const card = (p) => '<div class="preset' + (p.id === selected ? " selected" : "") + '" data-id="' + p.id + '">' +
      '<div class="name">' + esc(p.label) + "</div>" + (p.free ? '<div class="tag">free option</div>' : "") +
      '<div class="blurb">' + esc(p.blurb) + "</div></div>";
    const g = splitPresets(state.presets, selected);
    box.innerHTML = '<div class="presets">' + g.top.map(card).join("") + "</div>" +
      (g.more.length ? '<details class="more-providers"' + (g.open ? " open" : "") + "><summary>More providers (" + g.more.length + ")</summary>" +
                       '<div class="presets">' + g.more.map(card).join("") + "</div></details>" : "");
    box.querySelectorAll(".preset").forEach((el) => (el.onclick = () => selectPreset(el.dataset.id, true)));
  }
  function selectPreset(id, userClicked) {
    const p = presetById(id);
    if (!p) return;
    document.querySelectorAll(".preset").forEach((el) => el.classList.toggle("selected", el.dataset.id === id));
    $("presets").dataset.selected = id;
    const isOllama = p.provider === "ollama";
    $("f-key").hidden = !p.needs_key;
    $("f-signin").hidden = !p.signin;
    if (p.signin) renderSignin();
    $("f-url").hidden = !(isOllama || p.id === "lmstudio");
    $("f-pull").hidden = !isOllama;
    $("f-think").hidden = !isOllama;
    $("f-effort").hidden = !(p.provider === "anthropic" || p.provider === "chatgpt" || p.provider === "gemini");
    $("key-link").href = p.key_url || "#";
    $("key-link").textContent = p.needs_key ? "get a key ↗" : "";
    if (userClicked || !$("s-model").value) {
      $("s-model").value = (id === state.settings.preset && state.settings.model) ? state.settings.model : (p.model || "");
      $("s-url").value = (id === state.settings.preset && state.settings.base_url) ? state.settings.base_url : (p.base_url || "");
    }
    if (userClicked) {
      $("s-key").value = "";
      $("s-key").placeholder = "paste your key";
      $("key-note").textContent = id === state.settings.preset && state.keyMasked ? "Saved key: " + state.keyMasked + " (" + state.keySource + "). Leave empty to keep it." : "";
      $("s-key").dataset.unchanged = id === state.settings.preset && state.keyMasked ? "1" : "";
    }
    $("model-hints").innerHTML = (p.models_hint || []).map((m) => '<span class="pill" data-model="' + esc(m) + '">' + esc(m) + "</span>").join("");
    $("model-hints").querySelectorAll(".pill").forEach((el) => (el.onclick = () => pickModel(el.dataset.model)));
    $("s-pull").value = p.model || "";
    $("test-result").textContent = "";
    $("test-result").className = "hints";
    renderEffort();
    if (p.provider === "ollama") { $("test-result").textContent = "Checking for Ollama…"; send("settings_test", {}, settingsPayload()); }
    // the catalog says which reasoning levels each model takes: read it once when the page opens signed in
    if (p.provider === "chatgpt" && (state.chatgpt || {}).signed_in && !state.reasoningAsked) { state.reasoningAsked = true; send("list_models", {}, settingsPayload()); }
  }
  function pickModel(name) { $("s-model").value = name; renderEffort(); }
  const EFFORT_FIXED = [["", "Default"], ["low", "Low (fast, cheap)"], ["medium", "Medium"], ["high", "High"], ["xhigh", "Extra high"]];
  const EFFORT_NAMES = {low: "Low", medium: "Medium", high: "High", xhigh: "Extra high", max: "Max", ultra: "Ultra"};
  function renderEffort(want) {
    // the levels the chosen model takes, from the catalog, its default marked; the fixed list when the catalog has none
    const sel = $("s-effort");
    if (want == null) want = sel.value;
    const info = $("presets").dataset.selected === "chatgpt" ? state.reasoning[$("s-model").value.trim()] : null;
    let opts = EFFORT_FIXED;
    if (info && (info.levels || []).length) {
      // "" stays "the model's default", so a later model change follows that model's default; only the other levels are explicit
      opts = info.levels.map((l) => (l === info.default ? ["", (EFFORT_NAMES[l] || l) + " (default)"] : [l, EFFORT_NAMES[l] || l]));
      if (want === info.default) want = "";
    } else if (want && !opts.some((o) => o[0] === want)) {
      opts = opts.concat([[want, EFFORT_NAMES[want] || want]]);   // a saved level the fixed list lacks stays saved
    }
    sel.innerHTML = opts.map((o) => '<option value="' + esc(o[0]) + '">' + esc(o[1]) + "</option>").join("");
    sel.value = opts.some((o) => o[0] === want) ? want : "";
  }
  function renderSignin() {
    const a = state.chatgpt || {};
    $("signin-status").textContent = a.signed_in ? "Signed in" + (a.plan ? " · " + a.plan + " plan" : "") : "Not signed in";
    $("signin-status").className = "hints " + (a.signed_in ? "ok" : "");
    $("btn-signin").textContent = a.signed_in ? "Sign in again" : "Sign in with ChatGPT";
    $("btn-signout").hidden = !a.signed_in;
  }
  function fillSettings() {
    const s = state.settings;
    renderPresets(s.preset);
    selectPreset(s.preset || "ollama", false);
    $("s-model").value = s.model || (presetById(s.preset) || {}).model || "";
    $("s-url").value = s.base_url || (presetById(s.preset) || {}).base_url || "";
    $("s-key").value = "";
    $("s-key").dataset.clear = "";
    $("s-key").dataset.unchanged = state.keyMasked ? "1" : "";
    $("key-note").textContent = state.keyMasked ? "Saved key: " + state.keyMasked + " (" + state.keySource + "). Leave empty to keep it." : "";
    $("s-autonomy").value = s.autonomy || "auto";
    $("s-initiative").value = s.initiative || "minimal";
    $("f-docking").style.display = s.allow_docking == null ? "none" : "";
    $("s-docking").checked = !!s.allow_docking;
    $("s-python").checked = !!s.allow_python;
    $("s-labels").checked = s.readable_labels !== false;
    $("s-learn").checked = s.learn_fixes !== false;
    $("btn-learned").textContent = "view (" + (s.learned_count || 0) + ")";
    $("s-vision").checked = !!s.vision;
    $("s-think").checked = !!s.think;
    renderEffort(s.effort || "");
    $("s-temp").value = s.temperature != null ? s.temperature : 0.2;
  }
  function settingsPayload() {
    const key = $("s-key").value.trim();
    return {
      preset: $("presets").dataset.selected || "ollama",
      model: ($("s-model").value.trim() || $("s-model").dataset.prev || ""),
      base_url: $("s-url").value.trim(),
      api_key: key,
      autonomy: $("s-autonomy").value,
      initiative: $("s-initiative").value,
      allow_docking: $("f-docking").style.display === "none" ? null : $("s-docking").checked,
      allow_python: $("s-python").checked,
      readable_labels: $("s-labels").checked,
      learn_fixes: $("s-learn").checked,
      vision: $("s-vision").checked,
      think: $("s-think").checked,
      effort: $("s-effort").value,
      temperature: isNaN(parseFloat($("s-temp").value)) ? 0.2 : parseFloat($("s-temp").value),
      clear_key: !!$("s-key").dataset.clear,
    };
  }

  // ---------------------------------------------------------------- history page
  function renderLearned(msg) {
    const box = $("learned-list");
    const items = msg.entries || [];
    $("btn-learned-share").disabled = !items.length;
    $("btn-learned-clear").disabled = !items.length;
    if (!items.length) { box.innerHTML = '<p class="muted">Nothing learned yet' + (msg.enabled ? "." : " (remembering is off in Settings).") + '</p>'; return; }
    box.innerHTML = items.map((e, i) => '<div class="item learned"><span class="t"><code>' + esc(e.refused) + '</code> was refused' +
      (e.error ? ' <span class="d">(' + esc(e.error) + ')</span>' : '') + '<br>&rarr; <code>' + esc(e.accepted) + '</code> ran' +
      (e.count > 1 ? ' <span class="d">&times;' + e.count + '</span>' : '') + '</span><button class="x" title="Forget" data-i="' + i + '">✕</button></div>').join("");
    box.querySelectorAll("button.x").forEach((b) => (b.onclick = () => send("learned_forget", {index: b.dataset.i})));
  }
  function renderHistory(items) {
    const box = $("history-list");
    if (!items.length) { box.innerHTML = '<p class="muted">No saved conversations yet.</p>'; return; }
    box.innerHTML = items.map((c) => '<div class="item" data-id="' + esc(c.id) + '"><span class="t">' + esc(c.title || c.id) + '</span><span class="d">' +
      new Date((c.updated || 0) * 1000).toLocaleString() + '</span><button class="x" title="Delete" data-del="' + esc(c.id) + '">✕</button></div>').join("");
    box.querySelectorAll(".item").forEach((el) => (el.onclick = (e) => {
      if (e.target.dataset.del) { send("delete_chat", {id: e.target.dataset.del}); e.stopPropagation(); return; }
      send("load_chat", {id: el.dataset.id});
    }));
  }
  function loadConversation(msg) {
    // a saved turn is several assistant messages (text, tool calls, more text): one box per turn, as live
    const tr = $("transcript");
    tr.innerHTML = "";
    Object.keys(state.turns).forEach((k) => delete state.turns[k]);
    resetFacts();
    let el = null;
    const close = () => { if (el) tidyTurn(el, false); el = null; };
    (msg.messages || []).forEach((m, i) => {
      if (m.role === "user") { close(); userMessage("h" + i, m.text, m.images); return; }
      if (!el) {
        el = document.createElement("div");
        el.className = "msg assistant";
        tr.appendChild(el);          // in the page first: a later 'open' folds an earlier search
      }
      if (m.stopped) {          // the agent's marker for a stopped turn: shown as it was live
        const tx = document.createElement("div");
        tx.className = "text muted";
        tx.textContent = "Stopped.";
        el.appendChild(tx);
      } else if (m.html) {
        const tx = document.createElement("div");
        tx.className = "text rendered";
        tx.innerHTML = m.html;      // rendered and escaped by the Python markdown renderer
        supify(tx);
        el.appendChild(tx);
      }
      (m.calls || []).forEach((c) => {
        const name = canon(c.name);
        if (name === "ask_user") {     // live shows the question card, not a step
          const a = c.args || {};
          el.appendChild(questionCardEl(String(a.question || ""), Array.isArray(a.options) ? a.options.map(String) : []));
          return;
        }
        const step = newStep(name, c.args || {});
        el.appendChild(step);
        finishStep(step, c);
        let anchor = step;
        if (name === "run_python") {
          const sc = scriptCardEl(((c.card || {}).ran_code) || (c.args || {}).code || "",
                                  (c.card || {}).ran_code ? {purpose: scriptPurpose((c.args || {}).code)} : {});
          el.appendChild(sc);
          if (c.stopped) scriptDecided(sc, "stop");
          else if (c.declined) scriptDecided(sc, "skip");
          else if (c.card) scriptOutput(sc, c.card, c.ok);
          else scriptDecided(sc, c.ok === undefined ? "" : c.ok === false ? "notrun" : "run");
          anchor = sc;
        }
        const card = cardFor(c);
        if (card) anchor.after(card);
      });
    });
    close();
    showPage("chat");
    scrollDown();
  }

  // ---------------------------------------------------------------- tables (bring your own data)
  const PALETTES = ["blue-white-red", "white-red", "blue-white", "viridis", "rainbow", "gray-orange-red", "green-white-magenta"];
  function hideWelcome() { const w = $("welcome"); if (w) w.hidden = true; }
  function tablePreview(m) {
    const el = document.createElement("div"); el.className = "msg assistant";
    const box = document.createElement("div"); box.className = "rcard tcard";
    const colOpts = m.values.concat(m.categories).map((i) => '<option value="' + esc(m.columns[i]) + '"' + (i === m.value ? " selected" : "") + ">" + esc(m.columns[i]) + (m.kinds[i] === "text" ? " (categories)" : "") + "</option>").join("");
    const modelOpts = (m.models.length ? m.models : ["#1"]).map((id) => '<option value="' + esc(id) + '">' + esc(id) + "</option>").join("");
    let h = '<div class="rrow"><b>Table loaded: ' + esc(m.dataset) + "</b> · " + m.rows + " rows · " + esc(m.delimiter) + "-separated</div>";
    h += '<div class="rrow muted">Position column: <b>' + esc(m.columns[m.position]) + "</b>" +
      (m.reference != null ? " · reference residue: <b>" + esc(m.columns[m.reference]) + "</b> (checked against the structure)" : " · no reference-residue column (numbering cannot be verified)") +
      (m.chain_col != null ? " · chain column: <b>" + esc(m.columns[m.chain_col]) + "</b>" : "") + (m.accession_col != null ? " · accession column: <b>" + esc(m.columns[m.accession_col]) + "</b>" : "") + "</div>";
    h += '<div class="rrow form">Color by <select data-col>' + colOpts + "</select> on <select data-model>" + modelOpts + '</select> chain <input data-chain size="2" placeholder="all"> numbering <select data-num><option value="">structure</option><option value="uniprot">UniProt</option></select><input data-acc placeholder="accession, e.g. P0DTC2" hidden> palette <select data-pal>' + PALETTES.map((p) => "<option>" + p + "</option>").join("") + '</select> <label class="check"><input type="checkbox" data-label> labels</label> <button class="secondary small" data-apply>Apply</button></div>';
    h += '<table class="sample"><tr>' + m.columns.map((c) => "<th>" + esc(c) + "</th>").join("") + "</tr>" + m.sample.map((r) => "<tr>" + r.map((c) => "<td>" + esc(c) + "</td>").join("") + "</tr>").join("") + "</table>";
    box.innerHTML = h;
    const num = box.querySelector("[data-num]"), acc = box.querySelector("[data-acc]");
    num.onchange = () => { acc.hidden = num.value !== "uniprot"; };
    box.querySelector("[data-apply]").onclick = () => {
      send("table_apply", {dataset: m.dataset, column: box.querySelector("[data-col]").value, model: box.querySelector("[data-model]").value,
        chain: box.querySelector("[data-chain]").value.trim(), palette: box.querySelector("[data-pal]").value,
        accession: num.value === "uniprot" ? acc.value.trim() : "", label: box.querySelector("[data-label]").checked ? "1" : "0"});
    };
    el.appendChild(box); $("transcript").appendChild(el); hideWelcome(); scrollDown(true);
  }
  function figureForm(m) {
    const el = document.createElement("div"); el.className = "msg assistant";
    const box = document.createElement("div"); box.className = "rcard tcard";
    box.innerHTML = '<div class="rrow"><b>Save a figure with its report</b>: the image, a ChimeraX session, the replayable script, per-residue colors, and a report (Markdown, HTML, figure.json) with the legend, methods, sources and commands, in one folder.</div>' +
      '<div class="rrow form">Name <input data-figname value="' + esc(m.name) + '" size="18"> Folder <input data-figfolder value="' + esc(m.folder) + '" size="22"> <button class="secondary small" data-pick>Choose…</button></div>' +
      '<div class="rrow form">Size <select data-figsize><option value="1600x1200">1600 × 1200</option><option value="2400x1800" selected>2400 × 1800</option><option value="3600x2700">3600 × 2700</option><option value="1920x1080">1920 × 1080</option></select>' +
      ' <label class="check"><input type="checkbox" data-figtransp> transparent background</label> <label class="check"><input type="checkbox" data-figsession checked> include session</label></div>' +
      '<div class="rrow form">Also a close-up of <input data-figcloseup placeholder="atom spec, e.g. #1/A:87 :<6" size="22"> <button class="secondary small" data-save>Save</button></div>';
    box.querySelector("[data-pick]").onclick = () => send("figure_pick_folder");
    box.querySelector("[data-save]").onclick = () => {
      const [w, h] = box.querySelector("[data-figsize]").value.split("x");
      send("figure_save", {name: box.querySelector("[data-figname]").value.trim(), folder: box.querySelector("[data-figfolder]").value.trim(), width: w, height: h,
        transparent: box.querySelector("[data-figtransp]").checked ? "1" : "0", session: box.querySelector("[data-figsession]").checked ? "1" : "0",
        closeup: box.querySelector("[data-figcloseup]").value.trim()});
    };
    el.appendChild(box); $("transcript").appendChild(el); hideWelcome(); scrollDown(true);
  }
  function renderLayers(layers) {
    const bar = $("layers");
    bar.innerHTML = "";
    if (!layers.length) { bar.hidden = true; return; }
    bar.appendChild(document.createTextNode("Layers: "));
    layers.forEach((l) => {
      const b = document.createElement("button"); b.className = "chip"; b.textContent = l.dataset + " · " + l.column + " (" + l.mapped + ")";
      b.title = "Re-apply this overlay: " + (l.legend || "");
      b.onclick = () => send("table_apply", {dataset: l.dataset, column: l.column, model: l.model, chain: l.chain || "", palette: l.palette || "", accession: l.accession || "", label: "0"});
      bar.appendChild(b);
      const x = document.createElement("button"); x.className = "chip x"; x.textContent = "×"; x.title = "Forget this table";
      x.onclick = () => send("table_remove", {dataset: l.dataset});
      bar.appendChild(x);
    });
    bar.hidden = false;
  }

  // ---------------------------------------------------------------- selection bar
  let currentSel = null;
  function showSelection(m) {
    const bar = $("selbar");
    if (!m.spec) { bar.hidden = true; currentSel = null; return; }
    currentSel = m;
    const what = m.n === 1 ? (m.name + " " + m.number + " (chain " + m.chain + ", " + m.model + ")") : m.n + " residues: " + m.spec;
    $("sel-text").innerHTML = "Selected: <b>" + esc(what) + "</b>";
    bar.hidden = false;
  }
  function describeSel() {
    if (!currentSel) return "the selection";
    return currentSel.n === 1 ? "residue " + currentSel.number + " (" + currentSel.name + ") of chain " + currentSel.chain + " in " + currentSel.model : "the selected residues " + currentSel.spec;
  }

  // ---------------------------------------------------------------- attached pictures
  // Pictures go to Python as base64 in the request's address, which Chromium caps at 2 MB: each is drawn down
  // to a long side of 1024 px (plenty for the model, a tenth of the tokens of a full screenshot) and all of
  // them together must stay under MAX_SEND_CHARS. The original size travels in the message for the record.
  const IMAGE_LONG_SIDE = 1024, THUMB_SIDE = 160, MAX_IMAGES = 4, MAX_SEND_CHARS = 1200000;
  function drawImage(img, side, white) {
    const w = img.naturalWidth, h = img.naturalHeight, s = Math.min(1, side / Math.max(w, h, 1));
    const c = document.createElement("canvas");
    c.width = Math.max(1, Math.round(w * s)); c.height = Math.max(1, Math.round(h * s));
    const ctx = c.getContext("2d");
    if (white) { ctx.fillStyle = "#fff"; ctx.fillRect(0, 0, c.width, c.height); }   // JPEG has no transparency
    ctx.drawImage(img, 0, 0, c.width, c.height);
    return c;
  }
  function encodeImage(img, file, budget) {
    // screenshots and figures with text keep sharp edges as PNG when that stays small; otherwise JPEG
    const tries = [];
    if (file.type === "image/png") tries.push([IMAGE_LONG_SIDE, "image/png", undefined, 900000]);
    tries.push([IMAGE_LONG_SIDE, "image/jpeg", 0.85, budget], [IMAGE_LONG_SIDE, "image/jpeg", 0.7, budget], [768, "image/jpeg", 0.6, budget]);
    for (const [side, mime, q, cap] of tries) {
      const url = drawImage(img, side, mime === "image/jpeg").toDataURL(mime, q);
      if (url.length <= Math.min(cap, budget)) {
        const thumb = drawImage(img, THUMB_SIDE, true).toDataURL("image/jpeg", 0.8);
        return {b64: url.slice(url.indexOf(",") + 1), mime: mime, name: file.name || "pasted image", width: img.naturalWidth, height: img.naturalHeight,
                thumb: thumb.slice(thumb.indexOf(",") + 1), thumbUrl: thumb};
      }
    }
    return null;
  }
  // one at a time: the limit and the order must hold when several arrive in one paste or drop
  let attachQueue = Promise.resolve();
  function addImageFile(file) { attachQueue = attachQueue.then(() => readImageFile(file)); }
  function readImageFile(file) {
    if (!file || !/^image\//.test(file.type)) return;
    if (state.attachments.length >= MAX_IMAGES) { toast("Up to " + MAX_IMAGES + " pictures per request", "warn"); return; }
    return new Promise((done) => {
      const reader = new FileReader();
      reader.onload = () => {
        const img = new Image();
        img.onload = () => {
          try {
            const used = state.attachments.reduce((n, a) => n + a.b64.length, 0);
            const att = encodeImage(img, file, MAX_SEND_CHARS - used);
            if (!att) { toast("No room for that picture in this request; send the others first", "warn"); return; }
            state.attachments.push(att);
            renderAttachments();
            $("input").focus();
          } finally { done(); }
        };
        img.onerror = () => { toast("Could not read that picture", "error"); done(); };
        img.src = reader.result;
      };
      reader.onerror = () => { toast("Could not read that picture", "error"); done(); };
      reader.readAsDataURL(file);
    });
  }
  function renderAttachments() {
    const box = $("attachments");
    box.innerHTML = "";
    state.attachments.forEach((a, i) => {
      const el = document.createElement("div");
      el.className = "att";
      el.title = a.name + " · " + a.width + "×" + a.height;
      el.innerHTML = '<img alt=""><button class="x" title="Remove">×</button>';
      el.querySelector("img").src = a.thumbUrl;
      el.querySelector(".x").onclick = () => { state.attachments.splice(i, 1); renderAttachments(); };
      box.appendChild(el);
    });
    box.hidden = !state.attachments.length;
  }
  function imageFiles(dt) { return Array.from((dt && dt.files) || []).filter((f) => /^image\//.test(f.type)); }
  function dragHasFiles(e) { return Array.from((e.dataTransfer || {}).types || []).includes("Files"); }

  // ---------------------------------------------------------------- input
  function submit(text, keepSel) {
    text = (text || "").trim();
    const images = state.attachments;
    if (!text && !images.length) return;
    if (/artistically done/i.test(text)) { toast("Thrawn would approve.", "ok"); $("input").value = ""; return; }
    if (state.busy) { toast("Still working — press Stop first", "warn"); return; }
    if (!state.configured) { showPage("settings"); toast("Choose an AI provider first", "warn"); return; }
    const params = {text: text};
    if (keepSel) params.keep_selection = "1";
    send("send", params, images.length ? {images: images.map((a) => ({b64: a.b64, mime: a.mime, name: a.name, width: a.width, height: a.height, thumb: a.thumb}))} : undefined);
    state.attachments = [];
    renderAttachments();
    $("input").value = "";
    autosize();
  }
  function autosize() {
    const ta = $("input");
    ta.style.height = "auto";
    ta.style.height = Math.min(ta.scrollHeight, 160) + "px";
  }

  // ---------------------------------------------------------------- incoming
  const handlers = {
    init(m) {
      state.edition = m.edition || "chimerax";
      if (m.version) $("help-version").textContent = m.version;
      if (state.edition === "chimera") {
        document.title = "Pellaeon Classic";
        $("f-chimera").hidden = false;
        $("s-chimera-port").value = m.chimera_port || "";
        $("s-chimera-path").value = m.chimera_path || "";
        $("s-python").parentElement.hidden = true;
        $("m-scripts").hidden = true;
        $("chip-bind").hidden = true;
        if ($("chip-snow2")) $("chip-snow2").remove();      // snow needs ChimeraX
        // the classic edition has no counting or PDB search tools: only the example it can do
        document.querySelectorAll(".examples [data-needs=chimerax]").forEach((b) => b.remove());
        WELCOME_HTML = $("transcript").innerHTML;
        $("btn-export").title = "Export this chat's commands as a Chimera command file (.cmd)";
        const sub = document.querySelector(".welcome .muted"); if (sub) sub.textContent = "Pellaeon Classic drives UCSF Chimera 1.x. Risky commands (close, delete, save…) ask first.";
        const h2 = document.querySelector(".welcome h2"); if (h2) h2.textContent = "Tell Chimera what you want.";
        $("input").placeholder = "What should Chimera do?  (Enter to send, Shift+Enter for a new line)";
      }
      state.presets = m.presets || [];
      state.settings = m.settings || {};
      state.keyMasked = m.key_masked || "";
      state.keySource = m.key_source || "";
      state.chatgpt = m.chatgpt_account || state.chatgpt;
      state.configured = !!m.configured;
      state.config = m.config || {};
      state.view = m.view || {};
      applyView();
      updateConfigLine();
      $("autonomy").value = state.settings.autonomy || "auto";
      if (!state.configured) showPage("settings");
    },
    settings(m) {
      state.settings = m.settings || {};
      state.keyMasked = m.key_masked || "";
      state.keySource = m.key_source || "";
      state.chatgpt = m.chatgpt_account || state.chatgpt;
      state.configured = !!state.settings.configured;
      $("autonomy").value = state.settings.autonomy || "auto";
      renderSignin();
    },
    chatgpt_login(m) {
      const note = $("signin-note");
      if (m.pending) {
        note.innerHTML = esc(m.text + " ") + '<a href="#" id="signin-url">Browser did not open? Click here.</a>';
        $("signin-url").onclick = (e) => { e.preventDefault(); send("open_url", {url: m.url}); };
        note.className = "hints";
        return;
      }
      if (m.account) state.chatgpt = m.account;
      renderSignin();
      note.textContent = m.text || "";
      note.className = "hints " + (m.ok ? "ok" : "err");
      if (m.ok && state.chatgpt.signed_in && $("presets").dataset.selected === "chatgpt") {
        $("test-result").textContent = "Fetching models…"; $("test-result").className = "hints";
        send("list_models", {}, settingsPayload());
      }
    },
    config(m) { state.config = m.config || {}; state.configured = !!state.config.configured; updateConfigLine(); showPage("chat"); },
    show_page(m) { showPage(m.page); },
    state(m) { renderScene(m.state); },
    user_message(m) { userMessage(m.id, m.text, m.images); },
    assistant_start(m) { assistantStart(m.id); },
    assistant_delta(m) { assistantDelta(m.id, m.text); },
    text_done(m) {
      // a finished text segment before a step, rendered as a saved chat shows it
      const t = turn(m.id), el = t.lastTextEl;
      if (!el || el._segmentDone) return;
      el.className = "text rendered";
      el.innerHTML = m.html;      // rendered and escaped by the Python markdown renderer
      el._segmentHtml = m.html;   // the final reply repeats it when nothing was written after the step
      supify(el);
      el._segmentDone = true;
    },
    assistant_done(m) {
      assistantDone(m.id, m.html, m.error, m.asked_user);
      if (m.usage) { state.usageText = usageText(m.usage); renderUsage(); }
    },
    tool_start(m) { toolStart(m.id, m.call_id, m.name, m.args); },
    tool_result(m) { toolResult(m); },
    confirm(m) { confirmCard(m); const t = state.turns[m.id]; if (t) Object.values(t.tools).forEach((el) => { const l = el.querySelector && el.querySelector("summary .label"); if (l && /^Running /.test(l.textContent)) l.textContent = "Waiting for your OK…"; }); },
    confirm_done(m) {
      const card = document.querySelector('.card[data-confirm="' + m.confirm_id + '"]');
      if (card && card.classList.contains("script")) scriptDecided(card, m.decision);
      else if (card) { card.classList.add("done"); card.querySelectorAll("button, textarea").forEach((b) => (b.disabled = true)); }
    },
    view(m) { state.view = m.view || {}; applyView(); },
    scripts_allowed(m) {
      state.scriptsAllowed = !!m.on;
      const it = scriptsMenu(!!m.on, !!(state.settings || {}).allow_python);
      state.scriptsToggle = it.toggle;
      $("m-scripts-l").textContent = it.label;
      $("m-scripts-s").textContent = it.state;
      $("m-scripts").title = it.title;
    },
    question(m) { questionCard(m); },
    offer(m) {
      // commands from an explanation (they parse); nothing runs until Apply is pressed (same path as "rerun")
      const t = turn(m.id);
      const card = document.createElement("div");
      card.className = "card offer";
      card.innerHTML = (m.commands || []).map((c) => '<div class="rrow"><code>' + esc(c) + '</code> <button class="secondary small" data-apply="' + esc(c) + '" title="Run this command">Apply</button></div>').join("");
      t.el.appendChild(card);
      t.textEl = null;
      scrollDown();
    },
    status(m) { $("status").textContent = m.text || ""; },
    busy(m) { setBusy(!!m.busy); },
    undo_state(m) {
      const b = $("btn-undo");
      if (!b) return;
      b.disabled = !m.available;
      const tip = m.available ? "Undo \u201c" + (m.request || "the last request") + "\u201d" + (m.detail ? ": " + m.detail : "")
        + (m.warning ? ". " + m.warning.charAt(0).toUpperCase() + m.warning.slice(1) : "") : "Nothing to undo yet";
      b.title = tip;
      state.undoAvailable = !!m.available;
      state.undoRequest = m.available ? m.request || "" : "";
      syncUndo();
      const chip = $("chip-undo");
      if (chip) chip.title = m.available ? tip : "Restores ChimeraX to how it was before your last request";
    },
    toast(m) { toast(m.text, m.kind); },
    clear() { $("transcript").innerHTML = WELCOME_HTML; wireWelcome(); resetFacts(); Object.keys(state.turns).forEach((k) => delete state.turns[k]); state.usageText = ""; renderUsage(); state.attachments = []; renderAttachments(); showPage("chat"); },
    rerun_result(m) { rerunResult(m); },
    test_result(m) {
      const el = $("test-result");
      el.textContent = m.text;
      el.className = "hints " + (m.ok ? "ok" : "err");
      if (!m.ok && /not running|Could not reach|Cannot reach/i.test(m.text || "") && ($("presets").dataset.selected === "ollama")) {
        el.innerHTML = esc("Ollama is not installed or not running. ") + '<a href="#" id="dl-ollama">Download Ollama (free)</a>' + esc(", install it, then come back and press Test connection. Prefer no installation? Pick the Gemini card instead.");
        $("dl-ollama").onclick = (e) => { e.preventDefault(); send("open_url", {url: "https://ollama.com/download"}); };
      } else if (m.ok && /no models|not pulled/i.test(m.text || "")) {
        el.innerHTML = esc(m.text + " ") + "Press Pull under Advanced to download it.";
        document.querySelector("details.advanced").open = true;
      }
      if (m.models && m.models.length) handlers.models_list(m);
    },
    models_list(m) {
      $("model-list").innerHTML = (m.models || []).map((x) => '<option value="' + esc(x) + '">').join("");
      if (m.error) { $("test-result").textContent = m.error; $("test-result").className = "hints err"; }
      else if (m.models && m.models.length) {
        $("model-hints").innerHTML = m.models.slice(0, 12).map((x) => '<span class="pill" data-model="' + esc(x) + '">' + esc(x) + "</span>").join("") + (m.models.length > 12 ? '<span class="muted"> +' + (m.models.length - 12) + " more (type to search)</span>" : "");
        $("model-hints").querySelectorAll(".pill").forEach((el) => (el.onclick = () => pickModel(el.dataset.model)));
        if ($("test-result").textContent === "Fetching models\u2026") {      // the Refresh button was pressed: say it worked
          $("test-result").textContent = m.models.length + " models listed. Pick one above.";
          $("test-result").className = "hints ok";
        }
      }
      if (m.reasoning && Object.keys(m.reasoning).length) { state.reasoning = m.reasoning; renderEffort(); }
    },
    pull_progress(m) {
      const box = $("pull-progress");
      box.hidden = false;
      const pct = m.total ? Math.round(100 * m.completed / m.total) : (m.done ? 100 : 0);
      box.querySelector(".bar").style.width = pct + "%";
      box.querySelector(".ptext").textContent = m.done ? (m.error ? m.status : "Done — " + m.model + " is ready") : (m.status + (m.total ? " " + pct + "%" : ""));
      if (m.done && !m.error) { $("s-model").value = m.model; toast("Model ready: " + m.model, "ok"); }
    },
    index_progress(m) {
      const el = $("index-result");
      el.textContent = m.finished ? "Docs index ready (" + m.count + " passages)" : "Indexing " + m.done + "/" + m.total + "…";
      el.className = "hints " + (m.finished ? "ok" : "");
    },
    history(m) { renderHistory(m.conversations || []); },
    learned(m) { renderLearned(m); },
    chimera_status(m) { const el = $("chimera-status"); el.textContent = m.text || ""; el.className = "hints " + (m.ok ? "ok" : "err"); if (m.port) $("s-chimera-port").value = m.port; },
    selection(m) { showSelection(m); },
    picked(m) { showSelection({spec: m.pick.spec, n: 1, name: m.pick.name, number: m.pick.number, chain: m.pick.chain, model: m.pick.model});
                $("input").value = "Tell me about residue " + m.pick.number + " (" + m.pick.name + ") of chain " + m.pick.chain + " in " + m.pick.model + ". "; autosize(); $("input").focus(); },
    conversation(m) { loadConversation(m); },
    table_preview(m) { tablePreview(m); },
    figure_form(m) { figureForm(m); },
    figure_folder(m) { const f = document.querySelector("[data-figfolder]"); if (f) f.value = m.path; },
    figure_result(m) { const el = document.createElement("div"); el.className = "msg assistant"; el.appendChild(resultCard("save_figure", m.card || {}, m.results || [])); $("transcript").appendChild(el); hideWelcome(); scrollDown(true); },
    table_result(m) { const el = document.createElement("div"); el.className = "msg assistant"; el.appendChild(resultCard("table_overlay", m.card || {}, m.results || [])); $("transcript").appendChild(el); hideWelcome(); scrollDown(true); },
    layers(m) { renderLayers(m.layers || []); },
  };
  function scriptsMenu(on, bySetting) {
    // "Allow scripts in every chat" in Settings wins over the chat's own switch: then the item says so and is no toggle
    if (bySetting) return {label: "Scripts are allowed in every chat", state: "(Settings)", toggle: false,
                           title: "Turned on in Settings for every chat; each script still asks you first. Click to open Settings."};
    return {label: "Allow scripts in this chat", state: on ? "on" : "off", toggle: true,
            title: on ? "The model may propose a script; each one still asks you first" : "Let the model propose Python scripts in this chat; each one asks you first"};
  }
  function updateConfigLine() {
    const c = state.config || {};
    const full = c.configured ? (c.label || c.preset) + " · " + (c.model || "") : "Not configured — open settings";
    // the short provider name in the header ("Mistral", not "Mistral (free tier, no credit card)"); the full text as the tooltip
    const short = c.configured ? String(c.label || c.preset).replace(/\s*\(.*$/, "") + " · " + (c.model || "") : full;
    $("config-line").textContent = short;
    $("config-line").title = full;
    document.querySelector(".brand .title").title = full;
    document.querySelector(".brand .logo").title = "Pellaeon · " + full;
  }

  window.Pellaeon = {
    push(m) {
      try { const h = handlers[m.type]; if (h) h(m); else console.warn("unknown message", m); }
      catch (e) { console.error(e); send("log", {text: "JS error in " + m.type + ": " + e.message}); }
    },
    send: send,
  };

  // ---------------------------------------------------------------- wiring
  let WELCOME_HTML = "";
  function wireWelcome() { document.querySelectorAll(".examples [data-text]").forEach((li) => (li.onclick = () => submit(li.dataset.text))); }
  document.addEventListener("DOMContentLoaded", () => {
    { // the snow suggestion shows from 1 December to 6 January only
      const now = new Date();
      if (now.getMonth() === 11 || (now.getMonth() === 0 && now.getDate() <= 6))
        ["chip-snow", "chip-snow2"].forEach((id) => { const chip = $(id); if (chip) chip.removeAttribute("hidden"); });
    }
    WELCOME_HTML = $("transcript").innerHTML;
    $("btn-clearkey").onclick = () => { $("s-key").value = ""; $("s-key").dataset.clear = "1"; $("key-note").textContent = "Key will be removed when you save."; };
    $("s-key").addEventListener("input", () => { $("s-key").dataset.clear = ""; });
    $("s-model").addEventListener("input", () => renderEffort());
    $("send").onclick = () => (state.busy ? send("stop") : submit($("input").value));
    $("input").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); submit($("input").value); }
    });
    $("input").addEventListener("input", autosize);
    // pictures: pasted into the box, dropped anywhere on the panel, or picked with the button
    $("input").addEventListener("paste", (e) => {
      const files = Array.from((e.clipboardData || {}).items || []).filter((it) => it.kind === "file" && /^image\//.test(it.type)).map((it) => it.getAsFile()).filter(Boolean);
      if (!files.length) return;
      e.preventDefault();
      files.forEach(addImageFile);
    });
    const composer = document.querySelector(".composer");
    document.addEventListener("dragover", (e) => {
      if (!dragHasFiles(e)) return;   // text dragged into the box stays the browser's
      e.preventDefault();
      if (imageFiles(e.dataTransfer).length || Array.from((e.dataTransfer || {}).items || []).some((it) => it.kind === "file" && /^image\//.test(it.type))) composer.classList.add("drop");
    });
    document.addEventListener("dragleave", (e) => { if (!e.relatedTarget) composer.classList.remove("drop"); });
    document.addEventListener("drop", (e) => {
      if (!dragHasFiles(e)) return;
      e.preventDefault();
      composer.classList.remove("drop");
      const files = imageFiles(e.dataTransfer);
      if (!files.length) { toast("Only pictures can be attached here; open structures with File > Open", "warn"); return; }
      files.forEach(addImageFile);
    });
    $("btn-attach").onclick = () => $("file-attach").click();
    $("file-attach").onchange = () => { Array.from($("file-attach").files).forEach(addImageFile); $("file-attach").value = ""; };
    $("chips").querySelectorAll("button").forEach((b) => (b.onclick = () => submit(b.dataset.text)));
    wireWelcome();
    $("btn-settings").onclick = () => showPage("settings");
    // the ⋯ menu: view preference, scripts for this chat, and the pages that used to sit in the top bar
    const menu = $("menu");
    $("btn-menu").onclick = (e) => { e.stopPropagation(); menu.hidden = !menu.hidden; };
    document.addEventListener("click", (e) => {
      if (menu.hidden || e.target.closest("#btn-menu")) return;
      if (!e.target.closest("#menu") || e.target.closest("button")) menu.hidden = true;
    });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape") menu.hidden = true; });
    $("m-details").onclick = () => {
      const on = !state.view.show_command_details;
      state.view = Object.assign({}, state.view, {show_command_details: on});
      applyView();
      send("set_view", {key: "show_command_details", on: on ? "1" : "0"});
    };
    $("chip-bind").onclick = () => send("bind_click");
    $("chip-review").onclick = () => send("review_view");
    $("m-scripts").onclick = () => (state.scriptsToggle === false ? showPage("settings")
                                    : send("allow_scripts", {on: state.scriptsAllowed ? "0" : "1"}));
    $("btn-facts").onclick = () => showPage("facts");
    $("btn-close-facts").onclick = () => showPage("chat");
    $("btn-copy-facts").onclick = () => copyText(factsText());
    $("btn-history").onclick = () => showPage("history");
    $("btn-undo").onclick = () => send("undo");
    $("btn-help").onclick = () => showPage("help");
    $("btn-cancel-help").onclick = () => showPage("chat");
    $("btn-report").onclick = () => send("report_problem");
    $("btn-copy-report").onclick = () => send("copy_report");
    $("btn-copy-chat").onclick = () => send("copy_chat");
    $("btn-export-2").onclick = () => send("export_cxc");
    $("btn-figure-report").onclick = () => { showPage("chat"); send("figure_form"); };
    $("link-docs").onclick = (e) => { e.preventDefault(); send("open_url", { url: "https://tggr-lab.github.io/pellaeon/" }); };
    $("btn-new").onclick = () => send("new_chat");
    $("btn-export").onclick = () => send("export_cxc");
    $("sel-ask").onclick = () => submit("Tell me about " + describeSel() + ": what is it, what does UniProt say about it, and what is it interacting with?");
    $("sel-near").onclick = () => submit("What residues and ligands are within 5 A of " + describeSel() + "? Show them as sticks and label them.", true);
    $("sel-color").onclick = () => submit("Highlight " + describeSel() + ": show its atoms as sticks in yellow and focus the view on it.");
    $("sel-why").onclick = () => submit("Why is " + describeSel() + " this color?", true);
    $("btn-cancel-settings").onclick = () => showPage("chat");
    $("btn-cancel-history").onclick = () => showPage("chat");
    $("btn-learned").onclick = () => showPage("learned");
    $("btn-cancel-learned").onclick = () => showPage("settings");
    $("btn-learned-clear").onclick = () => { if (confirm("Forget all learned fixes?")) send("learned_clear"); };
    $("btn-learned-share").onclick = () => send("learned_share");
    $("autonomy").onchange = () => send("set_autonomy", {mode: $("autonomy").value});
    $("btn-save").onclick = () => send("settings_save", {}, settingsPayload());
    $("btn-table").onclick = () => send("table_import");
    $("chip-figure").onclick = () => send("figure_form");
    $("btn-first").onclick = () => { send("settings_save", {}, settingsPayload()); setTimeout(() => { showPage("chat"); submit("open 1ubq and color it by chain"); }, 400); };
    $("btn-test").onclick = () => { $("test-result").textContent = "Testing…"; $("test-result").className = "hints"; send("settings_test", {}, settingsPayload()); };
    // a filled box makes the browser's list show only the entries that match it, so the other models cannot be picked:
    // empty the box while it has focus (the current model stays as the placeholder) and put it back if nothing was chosen
    $("s-model").addEventListener("focus", (e) => { const el = e.target; if (el.value) { el.dataset.prev = el.value; el.placeholder = el.value; el.value = ""; } });
    $("s-model").addEventListener("blur", (e) => { const el = e.target; if (!el.value && el.dataset.prev) el.value = el.dataset.prev; el.placeholder = "model name"; delete el.dataset.prev; });
    $("btn-models").onclick = () => { $("test-result").textContent = "Fetching models…"; $("test-result").className = "hints"; send("list_models", {}, settingsPayload()); };
    $("btn-pull").onclick = () => send("pull_model", {model: $("s-pull").value.trim(), base_url: $("s-url").value.trim()});
    $("btn-index").onclick = () => { $("index-result").textContent = "Rebuilding…"; send("rebuild_index"); };
    $("btn-chimera-test").onclick = () => send("chimera_test", {port: $("s-chimera-port").value.trim()});
    $("btn-chimera-launch").onclick = () => send("chimera_launch", {}, {chimera_path: $("s-chimera-path").value.trim()});
    $("btn-showkey").onclick = () => ($("s-key").type = $("s-key").type === "password" ? "text" : "password");
    $("btn-signin").onclick = () => { $("signin-note").textContent = "Opening the browser…"; $("signin-note").className = "hints"; send("chatgpt_login"); };
    $("btn-signout").onclick = () => send("chatgpt_logout");
    $("key-link").onclick = (e) => { e.preventDefault(); if ($("key-link").href && $("key-link").href !== "#") send("open_url", {url: $("key-link").href}); };
    // delegated: copy / rerun buttons and help links inside the transcript
    $("transcript").addEventListener("click", (e) => {
      const b = e.target.closest("button");
      if (b && b.dataset.copy) {
        copyText(b.dataset.copy);
        return;
      }
      if (b && b.dataset.apply) { send("apply", {}, [b.dataset.apply]); return; }
      if (b && b.dataset.rerun) { send("rerun", {}, [b.dataset.rerun]); return; }
      if (b && b.dataset.rerunList) { try { send("rerun", {}, JSON.parse(b.dataset.rerunList)); } catch (err) { console.error(err); } return; }
      if (b && b.dataset.undo) { send("undo"); b.remove(); return; }
      if (b && b.dataset.openEntry) { submit("Open " + b.dataset.openEntry); return; }
      const evT = e.target.closest("[data-ev]");
      const sel = window.getSelection ? window.getSelection() : null;
      if (evT && !(sel && !sel.isCollapsed && evT.contains(sel.anchorNode))) {      // a value being selected to copy does not fold
        const box = evT.closest(".rcard, .out"), ev = box && box.querySelector(".ev");
        if (ev) { ev.hidden = !ev.hidden; box.classList.toggle("open", !ev.hidden); }
        return;
      }
      if (evT) return;
      if (b && b.dataset.help) { send("open_url", {url: "help:user/commands/" + b.dataset.help + ".html"}); return; }
      const a = e.target.closest("a");
      if (a && a.dataset.view) { e.preventDefault(); send("rerun", {}, ["view " + a.dataset.view]); return; }
      if (a && a.href) { e.preventDefault(); send("open_url", {url: a.getAttribute("href")}); }
    });
    $("transcript").addEventListener("keydown", (e) => {
      if ((e.key === "Enter" || e.key === " ") && e.target.matches("div[data-ev]")) { e.preventDefault(); e.target.click(); }
    });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape" && state.busy) send("stop"); });
    if (!window.PELLAEON_HTTP) send("ready");
  });
})();
