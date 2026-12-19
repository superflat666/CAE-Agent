/* CAE Agent web UI -- chat stream, thinking blocks, tool cards, SSE replay. */
"use strict";
(() => {
  const $ = (s) => document.querySelector(s);
  const logEl = $("#log");
  const inputEl = $("#input");
  const sendBtn = $("#send");
  const stopBtn = $("#stop");
  const dotEl = $("#dot");
  const statusTextEl = $("#status-text");
  /* Knife 14: opt-in CAD handover.  Absent markup (older cached page) must not
     turn every send() into a TypeError, hence the null check at the use site. */
  const cadToggle = $("#cad-toggle");

  let busy = false;
  let es = null;
  let currentRunId = null;
  const handled = new Set();   // "runId:seq" dedup (Last-Event-ID replays)
  const runs = new Map();      // runId -> run view state

  /* ---------------- helpers ---------------- */
  const esc = (s) => String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  const fmtTok = (n) => (n >= 10000 ? (n / 1000).toFixed(1) + "k" : String(Math.round(n || 0)));
  const fmtSec = (n) => (n >= 100 ? Math.round(n) : Number(n || 0).toFixed(1)) + "s";
  function parseTs(ts) {
    if (!ts) return 0;
    const t = Date.parse(String(ts).replace(" ", "T"));
    return isNaN(t) ? 0 : t;
  }
  function scrollDown(force) {
    const near = logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight < 160;
    if (near || force) logEl.scrollTop = logEl.scrollHeight;
  }

  /* ---------------- markdown (tiny, self-contained) ---------------- */
  function renderMarkdown(src) {
    if (!src) return "";
    const blocks = [];
    let text = String(src).replace(/```[\w-]*\n([\s\S]*?)```/g, (m, code) => {
      blocks.push('<pre class="code">' + esc(code.replace(/\n+$/, "")) + "</pre>");
      return "\u0000B" + (blocks.length - 1) + "\u0000";
    });
    text = esc(text);
    text = text.replace(/`([^`\n]+)`/g, "<code>$1</code>");
    text = text.replace(/\*\*([^*\n]+)\*\*/g, "<b>$1</b>");
    text = text.replace(/\[([^\]\n]+)\]\((https?:[^)\s]+)\)/g,
      '<a href="$2" target="_blank" rel="noopener">$1</a>');
    text = text.replace(/^#{1,4}\s+(.+)$/gm, "<h3>$1</h3>");
    const lines = text.split("\n");
    const out = [];
    let list = null;
    const closeList = () => { if (list) { out.push("</" + list + ">"); list = null; } };
    for (const line of lines) {
      let m = line.match(/^\s*[-*]\s+(.*)$/);
      if (m) {
        if (list !== "ul") { closeList(); out.push("<ul>"); list = "ul"; }
        out.push("<li>" + m[1] + "</li>");
        continue;
      }
      m = line.match(/^\s*\d+[.)]\s+(.*)$/);
      if (m) {
        if (list !== "ol") { closeList(); out.push("<ol>"); list = "ol"; }
        out.push("<li>" + m[1] + "</li>");
        continue;
      }
      if (line.trim() === "") { closeList(); continue; }
      if (/^\u0000B\d+\u0000$/.test(line.trim()) || /^<h3>/.test(line)) {
        closeList(); out.push(line.trim()); continue;
      }
      closeList();
      out.push("<p>" + line + "</p>");
    }
    closeList();
    text = out.join("\n");
    return text.replace(/\u0000B(\d+)\u0000/g, (m, i) => blocks[+i]);
  }

  /* ---------------- run block management ---------------- */
  function ensureRun(runId, task) {
    let run = runs.get(runId);
    if (run) {
      if (task && run.el.querySelector(".msg.user").textContent === "（任务）") {
        run.el.querySelector(".msg.user").textContent = task;
      }
      return run;
    }
    const el = document.createElement("section");
    el.className = "run";
    const user = document.createElement("div");
    user.className = "msg user";
    user.textContent = task || "（任务）";
    el.appendChild(user);
    const stepsWrap = document.createElement("div");
    const tail = document.createElement("div");
    const liveEl = document.createElement("div");
    liveEl.className = "run-live";
    liveEl.textContent = "正在初始化…";
    tail.appendChild(liveEl);
    el.appendChild(stepsWrap);
    el.appendChild(tail);
    logEl.appendChild(el);
    const empty = document.getElementById("empty-state");
    if (empty) empty.remove();
    run = {
      runId, el, stepsWrap, tail, liveEl,
      stepEls: new Map(), pending: new Map(), confirmCards: new Map(),
      steps: 0, toolCount: 0, tokensIn: 0, tokensOut: 0,
      startTs: Date.now(), status: "running",
      summaryEl: null, figuresEl: null,
    };
    runs.set(runId, run);
    scrollDown(true);
    return run;
  }

  function stepEl(run, step) {
    let el = run.stepEls.get(step);
    if (!el) {
      el = document.createElement("div");
      el.className = "step";
      const head = document.createElement("div");
      head.className = "step-head";
      head.textContent = "第 " + step + " 步";
      el.appendChild(head);
      run.stepsWrap.appendChild(el);
      run.stepEls.set(step, el);
      // collapse older thinking blocks to keep the stream tidy
      run.stepsWrap.querySelectorAll("details.thinking").forEach((d, i, arr) => {
        if (i < arr.length - 1) d.open = false;
      });
    }
    return el;
  }

  function updateLive(run) {
    if (!run.liveEl || !run.liveEl.isConnected) return;
    const parts = [];
    if (run.steps) parts.push("第 " + run.steps + " 步");
    if (run.toolCount) parts.push(run.toolCount + " 次工具调用");
    if (run.tokensIn || run.tokensOut) {
      parts.push(fmtTok(run.tokensIn) + " in / " + fmtTok(run.tokensOut) + " out");
    }
    parts.push(fmtSec((Date.now() - run.startTs) / 1000));
    run.liveEl.textContent = parts.join(" · ");
  }
  setInterval(() => runs.forEach((r) => { if (r.status === "running") updateLive(r); }), 500);

  /* ---------------- element builders ---------------- */
  function meta(run, text) {
    const d = document.createElement("div");
    d.className = "meta";
    d.textContent = text;
    run.stepsWrap.appendChild(d);
  }
  function notice(run, ev) {
    const d = document.createElement("div");
    d.className = "notice " + (ev.level || "info");
    d.textContent = (ev.level === "warn" ? "⚠ " : "") + (ev.message || "");
    run.tail.insertBefore(d, run.liveEl);
  }
  /* CAD line: same renderer as notice (one place that knows how a passive line
     looks), plus the number formatters the geometry text needs.  A null must
     read as "—" and never as "0": "体积 0 mm³" is a claim, not a blank. */
  const cadNote = (run, level, message) => notice(run, { level, message });
  const cadNum = (n) => (n == null || n === "" ? "—"
    : (Math.abs(n) >= 1000 ? Number(n).toFixed(1) : String(Number(n)
      .toPrecision(6)).replace(/\.?0+$/, "")));
  const cadInt = (n) => (n == null ? "—" : String(n));
  const cadPct = (r) => (r == null ? "—" : (Number(r) * 100).toFixed(4) + "%");
  const cadSci = (n) => (n == null ? "—" : Number(n).toExponential(2));
  function banner(run, text) {
    const d = document.createElement("div");
    d.className = "banner";
    d.textContent = text;
    run.tail.insertBefore(d, run.liveEl);
  }
  function think(run, step, text) {
    const node = stepEl(run, step);
    let d = node.querySelector("details.thinking");
    if (!d) {
      d = document.createElement("details");
      d.className = "thinking";
      d.open = true;
      d.innerHTML = "<summary>💭 思考过程</summary><div class='think-text'></div>";
      node.appendChild(d);
    }
    const body = d.querySelector(".think-text");
    body.textContent = (body.textContent ? body.textContent + "\n\n" : "") + (text || "");
  }
  function say(run, step, content) {
    const div = document.createElement("div");
    div.className = "say";
    div.innerHTML = renderMarkdown(content);
    stepEl(run, step).appendChild(div);
  }
  function renderFinal(run, content) {
    const div = document.createElement("div");
    div.className = "final";
    div.innerHTML = renderMarkdown(content);
    run.tail.insertBefore(div, run.liveEl);
  }
  /* A question about the previous run: no run block, because no run happened.
     It is still a turn in the conversation, so the question is kept above the
     answer -- otherwise the log reads like the agent volunteered a monologue. */
  function appendAnswer(question, text) {
    const el = document.createElement("section");
    el.className = "run";
    const q = document.createElement("div");
    q.className = "msg user";
    q.textContent = question;
    const a = document.createElement("div");
    a.className = "final";
    a.innerHTML = renderMarkdown(text);
    el.appendChild(q);
    el.appendChild(a);
    logEl.appendChild(el);
    const empty = document.getElementById("empty-state");
    if (empty) empty.remove();
    scrollDown();
  }

  const ICON = { run_python: "🐍", set_workdir: "📁", monitor_job_status: "⏱", ping: "📡",
                 list_jobs: "📋", get_model_info: "🔎", capture_viewport: "📷" };
  function argBrief(tool, args) {
    if (!args) return "";
    if (tool === "run_python" && typeof args.code === "string") {
      const lines = args.code.split("\n");
      const first = (lines.find((l) => l.trim()) || "").trim();
      return first.slice(0, 72) + (lines.length > 1 ? "  …(" + lines.length + " 行)" : "");
    }
    if (args.path) return String(args.path);
    if (args.job_name) return String(args.job_name);
    const s = JSON.stringify(args);
    return s.length > 72 ? s.slice(0, 72) + "…" : s;
  }
  function buildToolCard(ev) {
    const card = document.createElement("div");
    card.className = "tool-card running";
    card.innerHTML =
      '<div class="tc-head">' +
        '<span class="tc-icon">' + (ICON[ev.tool] || "🔧") + "</span>" +
        '<span class="tc-name">' + esc(ev.tool) + "</span>" +
        '<span class="tc-brief">' + esc(argBrief(ev.tool, ev.args)) + "</span>" +
        '<span class="tc-right"><span class="spinner"></span>&nbsp;<span class="tc-elapsed">0.0s</span></span>' +
      "</div>" +
      '<details class="tc-fold"><summary>参数（' + (ev.args_bytes || 0) + " B）</summary>" +
        '<pre class="code">' + esc(JSON.stringify(ev.args, null, 2)) + "</pre></details>" +
      '<details class="tc-fold tc-result" hidden><summary>结果</summary><pre class="code"></pre></details>';
    const base = parseTs(ev.ts) || Date.now();
    const tick = () => {
      const t = card.querySelector(".tc-elapsed");
      if (t) t.textContent = fmtSec((Date.now() - base) / 1000);
    };
    tick();
    card.__timer = setInterval(tick, 100);
    return card;
  }
  function finishToolCard(run, ev) {
    const key = ev.call_id || (ev.step + ":" + ev.tool);
    let card = run.pending.get(key);
    if (!card) {  // orphan (page joined mid-stream) -- render a fresh card
      card = buildToolCard({ tool: ev.tool, args: {}, args_bytes: ev.args_bytes, ts: ev.ts });
      run.toolCount++;
      stepEl(run, ev.step).appendChild(card);
    }
    run.pending.delete(key);
    clearInterval(card.__timer);
    const blocked = ev.tag === "BLOCKED";
    card.className = "tool-card " + (blocked ? "blocked" : ev.ok ? "ok" : "bad");
    const right = card.querySelector(".tc-right");
    let html = "";
    if (blocked) html += '<span class="tc-badge warn">⛔ 已拦截</span>';
    else if (!ev.ok) html += '<span class="tc-badge bad">✗ 失败</span>';
    else html += '<span class="tc-badge ok">✓ 完成</span>';
    if (blocked && card.dataset.gate)
      html += '<span class="tc-badge gray">' + esc(card.dataset.gate) + "</span>";
    if (card.dataset.retries)
      html += '<span class="tc-badge retry">⟳×' + esc(card.dataset.retries) +
              (card.dataset.retryKind ? " " + esc(card.dataset.retryKind) : "") + "</span>";
    if (ev.warn) html += '<span class="tc-badge warn">⚠ 建议</span>';
    html += "<span>" + fmtSec(ev.elapsed_s || 0) + "</span>";
    right.innerHTML = html;
    const fold = card.querySelector(".tc-result");
    fold.hidden = false;
    fold.querySelector("pre").textContent = ev.result_preview || "";
    fold.querySelector("summary").textContent =
      "结果（" + (ev.result_bytes || 0) + " B）";
    if (blocked || !ev.ok) fold.open = true;
    updateLive(run);
  }

  function statusBadge(status) {
    switch (status) {
      case "done": return ["✓ 已完成", "done"];
      case "max_steps": return ["达到步数上限", "warn"];
      case "bridge_dead": return ["桥连接断开", "bad"];
      case "cancelled": return ["已取消", "gray"];
      case "refused": return ["未执行（超出范围）", "warn"];
      case "answered": return ["已回答（未执行）", "gray"];
      case "rejected": return ["已终止（需人工介入）", "gray"];
      case "deviation": return ["判据未通过（偏差超限）", "bad"];
      // Knife 14: the CAD pre-stage refused to hand over a file.  Its own label on
      // purpose -- "deviation" would say the numbers were wrong, and there were no
      // numbers: SolidWorks was not able to produce one merged solid.
      case "cad_failed": return ["建模未通过（未送 Abaqus）", "bad"];
      case "waiting_confirm": return ["等待人工确认…", "warn"];
      case "error": return ["出错", "bad"];
      default: return [status || "运行中", "gray"];
    }
  }
  function renderSummary(run, ev) {
    if (!run.summaryEl) {
      run.summaryEl = document.createElement("div");
      run.summaryEl.className = "summary-strip";
      run.summaryEl.dataset.runId = run.runId;
      run.tail.insertBefore(run.summaryEl, run.liveEl);
    }
    const badge = statusBadge(ev.status || run.status);
    const tok = (ev.tokens_in_total || 0) + (ev.tokens_out_total || 0);
    run.summaryEl.innerHTML =
      '<span class="badge ' + badge[1] + '">' + badge[0] + "</span>" +
      "<span>步数 " + (ev.steps != null ? ev.steps : run.steps) + "</span>" +
      "<span>工具 " + run.toolCount + "</span>" +
      (tok ? "<span>token " + fmtTok(tok) + "</span>" : "") +
      (ev.elapsed_s != null ? "<span>耗时 " + fmtSec(ev.elapsed_s) + "</span>" : "") +
      (ev.blocks ? "<span>拦截 " + ev.blocks + "</span>" : "") +
      (ev.errors ? "<span>错误 " + ev.errors + "</span>" : "") +
      '<span class="strip-actions">' +
        '<button data-act="odb">截取云图</button>' +
        '<button data-act="current">当前视窗</button>' +
      "</span>";
    run.summaryEl.querySelectorAll("button").forEach((b) => {
      b.addEventListener("click", () => doCapture(run, b));
    });
  }

  function appendFigure(run, url, caption) {
    if (!url) return;
    if (run.figuresEl && run.figuresEl.querySelector('img[src="' + url + '"]')) return;
    if (!run.figuresEl) {
      run.figuresEl = document.createElement("div");
      run.figuresEl.className = "figures";
      run.tail.insertBefore(run.figuresEl, run.liveEl);
    }
    const fig = document.createElement("figure");
    fig.className = "shot";
    const img = document.createElement("img");
    img.src = url;
    img.alt = caption || "viewport";
    img.title = "点击在新标签打开";
    img.addEventListener("click", () => window.open(url, "_blank"));
    const cap = document.createElement("figcaption");
    cap.textContent = caption || "";
    fig.appendChild(img);
    fig.appendChild(cap);
    run.figuresEl.appendChild(fig);
    scrollDown();
  }

  async function doCapture(run, btn) {
    const buttons = run.summaryEl.querySelectorAll("button");
    buttons.forEach((b) => (b.disabled = true));
    const mode = btn.dataset.act === "current" ? "current" : "odb";
    try {
      const r = await fetch("/api/capture", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode }),
      });
      const j = await r.json();
      if (j.ok) appendFigure(run, j.url, j.caption || "");
      else btn.textContent = "失败：" + (j.reason || "未知");
    } catch (err) {
      btn.textContent = "请求失败";
    } finally {
      setTimeout(() => {
        buttons.forEach((b) => (b.disabled = false));
        btn.textContent = btn.dataset.act === "current" ? "当前视窗" : "截取云图";
      }, 1500);
    }
  }

  /* ---------------- HITL confirm cards (workflow gates) ---------------- */
  const HITL_BTN = { approve: ["✓ 通过", "ok"], revise: ["✎ 带批注修改", "warn"],
                     abort: ["⛔ 终止", "bad"] };
  function renderConfirm(run, ev) {
    if (run.confirmCards.has(ev.token)) return;   // replay dedup
    const card = document.createElement("div");
    card.className = "confirm-card";
    const lines = ((ev.payload || {}).lines) || [];
    const options = ev.options || ["approve", "abort"];
    const targets = ev.revise_targets || [];
    // Knife 5: a dropdown with ONE option is not a choice, it is furniture --
    // and on the task card it was actively misleading, because a revision is now
    // an edit of the SAME card, not a jump back to a station.
    const picker = targets.length > 1
      ? '<select class="cf-target" title="revise 的回退目标">' +
        targets.map((t) => '<option value="' + esc(t) + '">' + esc(t) + "</option>").join("") +
        "</select>"
      : "";
    const rev = (ev.payload || {}).revision || null;
    const revBadge = rev && rev.attempt
      ? '<span class="tc-badge warn">第 ' + esc(String(rev.attempt)) + " 次修改</span>"
      : "";
    // Knife 9: the box says what it can do BEFORE it is typed in.  At the task
    // card a sentence is a change request (and now really is one, even next to
    // Approve); at the later gates the model already exists, so a sentence can
    // only be recorded.  Leaving one box that looks the same in both places is
    // what made "改成400×100×10" look like it had been applied.
    const hint = ev.comment_effect === "edit"
      ? "直接说要改什么，例如「压力改成 5 MPa」「孔径改到 24 mm」，也可以提问"
      : "批注只作记录，不会改动参数";
    const lockNote = ev.comment_effect === "edit"
      ? ""
      : '<div class="cf-lock">' + esc(ev.comment_hint || "这一步改不了参数。") + "</div>";
    card.innerHTML =
      '<div class="cf-head">' +
        '<span class="tc-badge warn">待人工确认</span>' +
        '<span class="cf-title">' + esc(ev.title || ev.station || "确认") + "</span>" +
        '<span class="tc-badge gray">' + esc(ev.station || "") + "</span>" +
        revBadge +
      "</div>" +
      lockNote +
      '<div class="cf-body">' +
        (lines.length ? lines.map((l) => '<div class="cf-line">' + esc(l) + "</div>").join("") : "") +
      "</div>" +
      '<div class="cf-inputs">' +
        '<textarea class="cf-comment" rows="2" placeholder="' + esc(hint) + '"></textarea>' +
        picker +
      "</div>" +
      '<div class="cf-actions">' +
        options.map((o) => {
          const b = HITL_BTN[o] || [o, "gray"];
          return '<button class="cf-btn ' + b[1] + '" data-d="' + esc(o) + '">' + b[0] + "</button>";
        }).join("") +
        '<span class="cf-state"></span>' +
      "</div>";
    run.tail.insertBefore(card, run.liveEl);
    const entry = { card: card, state: card.querySelector(".cf-state"), done: false };
    run.confirmCards.set(ev.token, entry);
    card.querySelectorAll(".cf-btn").forEach((btn) => {
      btn.addEventListener("click", () => submitConfirm(run, ev, entry, btn.dataset.d));
    });
    run.status = "waiting_confirm";
    statusTextEl.textContent = "等待人工确认…";
    scrollDown();
  }

  async function submitConfirm(run, ev, entry, decision) {
    if (entry.done) return;
    const ta = entry.card.querySelector(".cf-comment");
    const sel = entry.card.querySelector(".cf-target");
    const comment = ta ? ta.value.trim() : "";
    if (decision === "revise" && !comment) {   // a revise without a comment is a no-op
      ta.focus();
      ta.classList.add("req");
      return;
    }
    entry.done = true;
    entry.card.querySelectorAll(".cf-btn").forEach((b) => (b.disabled = true));
    entry.state.textContent = "已提交，等待代理处理…";
    try {
      const r = await fetch("/api/confirm", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ run_id: run.runId, token: ev.token, decision: decision,
                               comment: comment, target: sel ? sel.value : "" }),
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok || !j.ok) {
        entry.done = false;
        entry.card.querySelectorAll(".cf-btn").forEach((b) => (b.disabled = false));
        entry.state.textContent = "提交失败：" + (j.reason || ("HTTP " + r.status));
      }
    } catch (_) {
      entry.done = false;
      entry.card.querySelectorAll(".cf-btn").forEach((b) => (b.disabled = false));
      entry.state.textContent = "提交失败（网络）";
    }
  }

  function resolveConfirm(run, ev) {
    const entry = run.confirmCards.get(ev.token);
    if (!entry) return;
    entry.done = true;
    entry.card.classList.add("resolved");
    entry.card.querySelectorAll(".cf-btn").forEach((b) => (b.disabled = true));
    const badge = { approve: ["ok", "✓ 已通过"], revise: ["warn", "✎ 已退回修改"],
                    abort: ["bad", "⛔ 已终止"] }[ev.decision] || ["gray", ev.decision || "?"];
    entry.state.innerHTML =
      '<span class="tc-badge ' + badge[0] + '">' + badge[1] +
      "（" + esc(ev.by || "user") + "）</span>" +
      (ev.target ? '<span class="tc-badge gray">→ ' + esc(ev.target) + "</span>" : "") +
      (ev.comment ? '<span class="cf-cmt">' + esc(ev.comment) + "</span>" : "");
    if (run.status === "waiting_confirm") { run.status = "running"; setDot("busy"); }
  }

  /* ---------------- busy UI / status dot ---------------- */
  function setBusyUI(on, runId) {
    busy = !!on;
    sendBtn.disabled = busy;
    inputEl.disabled = busy;
    stopBtn.hidden = !busy;
    if (runId) currentRunId = runId;
    if (busy) setDot("busy");
    else refreshStatus();
  }
  function setDot(state) {
    dotEl.className = "dot " + state;
    statusTextEl.textContent = {
      alive: "桥已连接", dead: "桥不可达", busy: "运行中…", unknown: "状态未知",
    }[state] || "状态未知";
  }
  async function refreshStatus() {
    if (busy) return;
    try {
      const j = await (await fetch("/api/status")).json();
      setDot(j.bridge === "alive" ? "alive" : j.bridge === "dead" ? "dead" : "unknown");
      /* The SW dot only reads the CACHED health (the route never starts
         SolidWorks).  While a modelling turn owns the desk the dot says
         "busy" instead of a stale "alive". */
      if (typeof swSetDot === "function") {
        if (j.sw_busy) swSetDot("busy");
        else swSetDot(j.sw_bridge === "alive" ? "alive"
          : j.sw_bridge === "dead" ? "dead" : "unknown");
      }
    } catch (_) {
      setDot("unknown");
    }
  }

  /* ---------------- SSE ---------------- */
  function connect(runId, since) {
    if (es) { es.close(); es = null; }
    const url = "/api/events?run_id=" + encodeURIComponent(runId) + "&since=" + (since || 0);
    es = new EventSource(url);
    es.onmessage = (e) => {
      let ev = null;
      try { ev = JSON.parse(e.data); } catch (_) { return; }
      applyEvent(ev);
      if (ev.type === "run.finished") { es.close(); es = null; }
    };
    es.onerror = () => { /* EventSource auto-reconnects with Last-Event-ID */ };
  }

  function applyEvent(ev) {
    if (!ev || !ev.type) return;
    const key = ev.run_id + ":" + ev.seq;
    if (handled.has(key)) return;
    handled.add(key);
    const run = runs.get(ev.run_id) || ensureRun(ev.run_id, ev.type === "run.started" ? ev.task : null);
    switch (ev.type) {
      case "run.started":
        run.status = "running";
        setBusyUI(true, ev.run_id);
        updateLive(run);
        break;
      case "init.tools": meta(run, "已加载 " + ev.n_tools + " 个 MCP 工具"); break;
      case "bridge.alive": meta(run, "CAE 桥已连接 ✓"); break;
      case "bridge.dead":
        banner(run, "Abaqus 桥不可达。请在 CAE 里 Plug-ins ▸ Abaqus MCP ▸ Stop/Start Socket Bridge 后重试。");
        break;
      case "llm.step":
        run.steps = ev.step;
        run.tokensIn += ev.tokens_in || 0;
        run.tokensOut += ev.tokens_out || 0;
        stepEl(run, ev.step);
        updateLive(run);
        break;
      case "llm.reasoning": think(run, ev.step, ev.text); break;
      case "assistant.message": say(run, ev.step, ev.content); break;
      case "tool.start": {
        const card = buildToolCard(ev);
        run.pending.set(ev.call_id || (ev.step + ":" + ev.tool), card);
        run.toolCount++;
        stepEl(run, ev.step).appendChild(card);
        updateLive(run);
        break;
      }
      case "tool.finished": finishToolCard(run, ev); break;
      case "tool.blocked": {
        const key = ev.call_id || (ev.step + ":" + ev.tool);
        const card = run.pending.get(key);
        if (card) {
          card.dataset.gate = ev.gate || "";
          card.dataset.role = ev.role || "";
          const right = card.querySelector(".tc-right");
          if (right && !right.querySelector(".tc-badge")) {
            right.insertAdjacentHTML("afterbegin",
              '<span class="tc-badge warn">⛔ ' + esc(ev.gate || "拦截") + "</span>&nbsp;");
          }
        }
        break;
      }
      case "tool.retry": {
        const key = ev.call_id || (ev.step + ":" + ev.tool);
        const card = run.pending.get(key);
        if (card) {
          card.dataset.retries = String((parseInt(card.dataset.retries || "0", 10) || 0) + 1);
          card.dataset.retryKind = ev.kind || "";
          const right = card.querySelector(".tc-right");
          if (right && !right.querySelector(".tc-badge.retry")) {
            right.insertAdjacentHTML("afterbegin",
              '<span class="tc-badge retry">⟳ 重试 ' + (ev.attempt || 1) + "/" +
              (ev.max_retries || 3) + (ev.kind ? " " + esc(ev.kind) : "") + "</span>&nbsp;");
          }
        }
        break;
      }
      case "node.enter":
        meta(run, "▸ " + (ev.node || "") + " " + (ev.name || "") +
          (ev.kind || ev.role ? "（" + [ev.kind, ev.role].filter(Boolean).join(" · ") + "）" : ""));
        break;
      case "node.exit":
        refreshContext(ev.run_id);
        break;
      case "hitl.request": renderConfirm(run, ev); break;
      case "hitl.resolved": resolveConfirm(run, ev); break;
      /* ---- CAD pre-stage (knife 17) ----
         Seven events the backend has always emitted and this page never read,
         so the geometry verdict -- thin-wall ratio, element estimate, whether
         the run is link-only -- lived only in the run's jsonl.  Each case below
         adds only what the backend does NOT already say in a `notice`: it emits
         [CAD] 建模 ... at the plan, [CAD] STEP 已导出 ... after the export, and
         one [几何] line per detail, so re-printing those here would show every
         sentence twice.  What has no notice equivalent is the VERDICT. */
      case "cad.start":
      case "cad.export":
        /* Already announced as a notice (see above).  The cases exist so the
           switch is exhaustive and a reader can see the event is not dropped. */
        break;
      case "cad.build":
        cadNote(run, "info", "[CAD] 建模完成" +
          (ev.n_steps ? "：" + ev.n_steps + " 步" : "") +
          (ev.ops ? "（" + ev.ops + " 个操作）" : ""));
        break;
      case "cad.gate": {
        const bad = (ev.checks || []).filter((c) => c && c.ok === false)
          .map((c) => c.name || c.key || "?");
        cadNote(run, ev.ok === false ? "bad" : "info",
          "[CAD] 尺寸闸门" + (ev.ok === false ? "未通过" : "通过") +
          "：体积 " + cadNum(ev.volume_mm3) + " / 期望 " +
          cadNum(ev.volume_expected_mm3) + " mm³（相对差 " + cadPct(ev.volume_rel) +
          "），实体 " + cadInt(ev.bodies) +
          (bad.length ? "；未过：" + bad.join("、") : ""));
        break;
      }
      case "cad.geometry": {
        /* The detail lines arrived as notices; this is the sentence a human
           needs -- is the geometry usable, and with which element family. */
        const v = ev.verdict || "unknown";
        const adv = ev.advice || {};
        const fam = { tet: "一阶四面体 C3D4", shell: "壳单元 S4/S4R" }[adv.element_family]
          || adv.element_family || "未知单元族";
        cadNote(run, v === "refuse" ? "bad" : (v === "warn" ? "warn" : "info"),
          "[几何] 判定 " + v + "：薄壁比 " +
          (ev.thin_ratio ? Number(ev.thin_ratio).toFixed(4) : "未知") +
          "，建议 " + fam +
          (adv.est_elems ? "，约 " + cadSci(adv.est_elems) + " 单元" : ""));
        break;
      }
      case "cad.done":
        cadNote(run, "info", "[CAD] 完成：体积 " + cadNum(ev.volume_mm3) + " mm³，" +
          cadInt(ev.bodies) + " 个实体");
        break;
      case "cad.fail":
        /* No notice is emitted on this path, so the banner is the only place a
           human sees it -- and rc 5 (thin wall, no link_only) is a decision,
           not a crash, which is why the reason is printed verbatim. */
        banner(run, "CAD 阶段未完成（" + (ev.where || "-") + "）：" +
          (ev.reason || "") + (ev.rc ? "（rc " + ev.rc + "）" : ""));
        break;
      case "final": renderFinal(run, ev.content); break;
      case "run.summary": renderSummary(run, ev); break;
      case "run.finished": {
        run.status = ev.status;
        if (!run.summaryEl) renderSummary(run, { status: ev.status, steps: run.steps });
        if (run.liveEl) run.liveEl.remove();
        setBusyUI(false);
        /* A refused message and an answered question produce no checkpoint;
           refreshing would replace the last real run's picture with "nothing
           recorded here".  Keep showing the run that actually ran. */
        if (ev.status !== "refused" && ev.status !== "answered") refreshContext(ev.run_id);
        break;
      }
      case "image": appendFigure(run, ev.url, ev.caption); break;
      case "notice": notice(run, ev); break;
      case "error":
        banner(run, "内部错误（" + (ev.where || "") + "）：" + (ev.message || ""));
        break;
    }
    scrollDown();
  }

  /* ---------------- context ring (knife 7) ---------------- */
  /* Every number here is read from /api/context, which reads the run's
     checkpoint.  Nothing is accumulated in the browser: a reload mid-run must
     show the same picture, and a run that never wrote a checkpoint must say so
     rather than look empty. */
  const CTX_C = 2 * Math.PI * 9;
  const ctxEl = $("#ctx"), ctxArc = $("#ctx-arc"), ctxRing = $("#ctx-ring"),
        ctxBrief = $("#ctx-brief"), ctxPanel = $("#ctx-panel"),
        ctxHead = $("#ctx-headline"), ctxBody = $("#ctx-body"), ctxFoot = $("#ctx-foot");
  const LV_CLASS = { achieved: "ok", failed: "bad" };
  const DECISION_TEXT = { approve: "批准", revise: "改参", abort: "中止", "未到": "未到" };

  function ctxNumText(n) {
    if (n >= 10000) return (n / 1000).toFixed(1) + "k";
    if (n >= 1000) return (n / 1000).toFixed(2) + "k";
    return String(Math.round(n || 0));
  }

  function ctxLevels(lad) {
    const order = ["L0", "L1", "L2", "L3", "L4"];
    const cut = order.indexOf(lad.broken_at);
    return (lad.levels || []).map((l) => {
      if (!l.status) return "";
      /* A level past the break may still carry its own status (L4 is measured
         on the finest level no matter what happened above it).  Drawing it
         green next to "断在 L2" would read as "this run passed L4", so it is
         shown muted with the reason attached -- the status itself is untouched. */
      const after = cut >= 0 && order.indexOf(l.name) > cut;
      const cls = after ? "after" : (LV_CLASS[l.status] || "faint");
      const tip = after ? (l.name + "：" + l.status + "（验证链断在 " + lad.broken_at + "，这级不算验到）")
                        : (l.name + "：" + l.status + (l.note ? "（" + l.note + "）" : ""));
      return '<span class="ctx-lv ' + cls + '" title="' + esc(tip) + '"><s></s><span>' +
        esc(l.name) + "</span></span>";
    }).join("");
  }

  function ctxRows(view) {
    const rows = [];
    const st = view.stations || {};
    const here = view.stopped_at || {};
    if (here.name) {
      rows.push('<div class="ctx-row"><span class="k">位置</span><span class="v">' +
        esc(here.name) + (here.done ? "（已结束）" : "（进行中）") + "</span></div>");
    }
    if (st.total) {
      const head = st.failed ? (st.total + " 站，其中 " + st.failed + " 站报错")
                             : (st.total + " 站，全部成功");
      rows.push('<div class="ctx-row"><span class="k">已做</span><span class="v">' +
        esc(head) + " · " + fmtSec(st.elapsed_s) + "</span></div>");
    }
    const names = ((st.items || []).filter((i) => i.status === "ok").map((i) => i.name)).slice(-5);
    if (names.length) {
      rows.push('<div class="ctx-row"><span class="k">最近</span><span class="v dim">' +
        esc(names.join("、")) + "</span></div>");
    }
    const lad = view.ladder || {};
    const lv = ctxLevels(lad);
    if (lv) {
      const tail = lad.target ? ("目标 " + esc(lad.target)) : "目标未知";
      rows.push('<div class="ctx-row"><span class="k">验证</span>' + lv +
        '<span class="v dim">' + tail +
        (lad.broken_at ? "，断在 " + esc(lad.broken_at) : "") + "</span></div>");
    }
    const gates = view.gates || [];
    if (gates.length) {
      const txt = gates.map((g) => g.title + " " + (DECISION_TEXT[g.decision] || g.decision || "-")
        + (g.by ? "（" + g.by + "）" : ""));
      rows.push('<div class="ctx-row"><span class="k">确认点</span><span class="v dim">' +
        esc(txt.join(" · ")) + "</span></div>");
    }
    const lvlGaps = (view.gaps || []).filter((g) => g.kind !== "branch");
    if (lvlGaps.length) {
      rows.push('<div class="ctx-row"><span class="k">没做到</span><span class="ctx-gap">' +
        esc(lvlGaps.slice(0, 3).map((g) => g.what + "（" + g.why + "）").join("；")) +
        "</span></div>");
    }
    const brGaps = (view.gaps || []).filter((g) => g.kind === "branch");
    if (brGaps.length) {
      rows.push('<div class="ctx-row"><span class="k">未进入</span><span class="ctx-gap dim">' +
        esc(brGaps.map((g) => g.what).join("、")) + "</span></div>");
    }
    const arts = view.artifacts || {};
    if (arts.n) {
      rows.push('<div class="ctx-row"><span class="k">产物</span><span class="v dim">' +
        esc(arts.n + " 份 · " + (arts.names || []).slice(0, 4).join("、")) + "</span></div>");
    }
    return rows.join("");
  }

  function ctxFooter(j) {
    const m = j.meter || {};
    if (!m.calls) {
      /* The deterministic branch: the default task never asks the model
         anything, so there is no request size to report.  Saying "0 字"
         would look like a measurement that failed. */
      return "这次运行没有调用大模型（参数由确定性规则得出）" +
        (m.model ? " · " + esc(m.model) : "");
    }
    const bits = [];
    if (m.request_chars) bits.push("请求体 <b>" + ctxNumText(m.request_chars) + "</b> 字");
    if (m.prompt_tokens) {
      bits.push("提示 <b>" + m.prompt_tokens + "</b> / 输出 <b>" + (m.completion_tokens || 0) + "</b> tokens");
    }
    let tail;
    if (m.pct == null) {
      tail = "窗口大小未配置（CAE_AGENT_CONTEXT_WINDOW），只报绝对值";
    } else {
      tail = "约占窗口 <b>" + m.pct.toFixed(1) + "%</b>（" + m.window_tokens + " tokens）";
    }
    const head = bits.length ? bits.join(" · ") + " · " : "";
    return head + tail + (m.model ? " · " + esc(m.model) : "");
  }

  function renderContext(j) {
    if (!j || !j.run_id) { ctxEl.hidden = true; return; }
    ctxEl.hidden = false;
    const m = j.meter || {};
    const unset = m.pct == null;
    ctxRing.classList.toggle("unset", unset);
    if (unset) {
      /* No declared denominator -> no arc, and a dashed track says "not
         measured" instead of "0 %".  What is still true is how big the one
         request was, so that is what the label says. */
      ctxArc.style.strokeDasharray = "0 " + CTX_C;
      ctxBrief.innerHTML = m.request_chars
        ? "上下文 <b>" + ctxNumText(m.request_chars) + "</b> 字"
        : "上下文 <b>未记录</b>";
      ctxRing.title = "没有声明上下文窗口大小（环境变量 CAE_AGENT_CONTEXT_WINDOW），只报绝对值，不画百分比";
    } else {
      ctxArc.style.strokeDasharray =
        (CTX_C * Math.min(m.pct, 100) / 100).toFixed(2) + " " + CTX_C;
      ctxBrief.innerHTML = "上下文 <b>" +
        (m.pct >= 9.95 ? String(Math.round(m.pct)) : m.pct.toFixed(1)) + "%</b>";
      ctxRing.title = "本次运行最大一次请求占上下文窗口 " + m.pct.toFixed(1) + "%";
    }
    const view = j.view;
    if (view) {
      ctxHead.textContent = view.headline || "—";
      ctxBody.innerHTML = ctxRows(view);
    } else {
      ctxHead.textContent = j.note || "这次运行没有站点记录";
      ctxBody.innerHTML = "";
    }
    ctxFoot.innerHTML = ctxFooter(j);
    ctxPanel.dataset.run = j.run_id;
  }

  async function refreshContext(runId) {
    const id = runId || currentRunId;
    if (!id) return;
    try {
      const r = await fetch("/api/context?run_id=" + encodeURIComponent(id));
      if (!r.ok) return;
      renderContext(await r.json());
    } catch (_) { /* the ring is advisory; never break the stream for it */ }
  }
  function toggleContext(open) {
    ctxPanel.hidden = !open;
  }

  /* ---------------- actions ---------------- */
  async function send() {
    const task = inputEl.value.trim();
    if (!task || busy) return;
    const wantCad = !!(cadToggle && cadToggle.checked);
    inputEl.value = "";
    autoGrow();
    setBusyUI(true);
    try {
      const r = await fetch("/api/chat", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ task, cad: wantCad }),
      });
      if (r.status === 409) { setBusyUI(true); return; }
      const j = await r.json();
      if (j && j.answered) {
        /* Knife 8: answered from the run's checkpoint.  No run block, no step
           counter -- nothing ran.  The question stays visible above the answer
           so the log still reads as a conversation. */
        setBusyUI(false);
        appendAnswer(task, j.text || "");
        return;
      }
      if (!r.ok || !j.run_id) { setBusyUI(false); return; }
      connect(j.run_id, 0);
    } catch (err) {
      setBusyUI(false);
    }
  }
  async function stop() {
    stopBtn.disabled = true;
    try { await fetch("/api/stop", { method: "POST" }); } catch (_) { /* noop */ }
    setTimeout(() => { stopBtn.disabled = false; }, 3000);
  }
  async function restore() {
    try {
      const j = await (await fetch("/api/last-run")).json();
      if (j && j.run_id) {
        if (j.busy) setBusyUI(true, j.run_id);
        connect(j.run_id, 0);
        currentRunId = j.run_id;
        refreshContext(j.run_id);
      }
    } catch (_) { /* first load, nothing to restore */ }
  }

  function autoGrow() {
    inputEl.style.height = "auto";
    inputEl.style.height = Math.min(inputEl.scrollHeight, 140) + "px";
  }

  /* ---------------- the gallery of successful cases ----------------------
     Every card is drawn from a session's own solid.step, by the same parser
     the modelling panel uses.  Nothing is generated here: if a case has no
     readable STEP it simply is not listed. */
  const GAL = {
    btn: $("#sw-gallery-btn"), wrap: $("#sw-gallery"),
    list: $("#sw-gallery-list"), close: $("#sw-gallery-close"),
    loaded: false,
  };

  function galSize(bb) {
    if (!bb || bb.length !== 6) return "—";
    return (bb[3] - bb[0]).toFixed(1) + " × " + (bb[4] - bb[1]).toFixed(1) +
      " × " + (bb[5] - bb[2]).toFixed(1) + " mm";
  }

  async function galLoad(force) {
    if (!GAL.list || (GAL.loaded && !force)) return;
    try {
      const j = await (await fetch("/api/sw/gallery")).json();
      const cases = j.cases || [];
      GAL.loaded = true;
      if (!cases.length) {
        GAL.list.innerHTML = '<div class="gal-empty">还没有成功案例。' +
          '在「建模」面板里建一个零件，第一轮通过闸门后就会出现在这里。</div>';
        return;
      }
      GAL.list.innerHTML = "";
      for (const c of cases) {
        const card = document.createElement("div");
        card.className = "gal-card";
        const said = (c.sentences || []).map(
          (s) => "<div>" + swEsc(s) + "</div>").join("");
        card.innerHTML =
          '<div class="gal-shot">' + (c.svg || "") + "</div>" +
          '<div class="gal-title2">' + swEsc(c.title || c.id) + "</div>" +
          '<div class="gal-num">已建 ' + swEsc(c.turn) + " 轮 · 体积 " +
          (c.volume_mm3 != null ? Number(c.volume_mm3).toFixed(1) + " mm³" : "—") +
          "<br>包围盒 " + swEsc(galSize(c.bbox_mm)) +
          '<br><span style="color:var(--faint)">' + swEsc(c.id) + "</span></div>" +
          '<div class="gal-said">' + said + "</div>";
        GAL.list.appendChild(card);
      }
    } catch (err) {
      GAL.list.innerHTML = '<div class="gal-empty">读案例失败：' + swEsc(err) + "</div>";
    }
  }

  function galToggle(open) {
    if (!GAL.wrap) return;
    const show = open == null ? GAL.wrap.hidden : !!open;
    GAL.wrap.hidden = !show;
    if (show) { galLoad(true); }
  }

  if (GAL.btn) GAL.btn.addEventListener("click", () => galToggle());
  if (GAL.close) GAL.close.addEventListener("click", () => galToggle(false));

  /* ---------------- SolidWorks modelling panel (knife 20) ----------------
     The browser twin of agent/sw_cli.py.  One sentence per turn; the server
     plans (LLM + manual), streams a card, waits for the person to sign it,
     then replays the whole tree into SolidWorks and only records the turn if
     the gate passed.  The panel therefore shows three states and never
     pretends to be a fourth: 计划卡 (what will be built) -> 确认 -> 结果. */
  const SWP = {
    panel: $("#sw-panel"), btn: $("#sw-panel-btn"), close: $("#sw-close"),
    sel: $("#sw-sessions"), info: $("#sw-info"), history: $("#sw-history"),
    card: $("#sw-plan-card"), confirm: $("#sw-confirm"), hint: $("#sw-confirm-hint"),
    result: $("#sw-result"), input: $("#sw-input"), sendBtn: $("#sw-send"),
    dot: $("#sw-dot"), dotText: $("#sw-status-text"),
    newBtn: $("#sw-new"), refreshBtn: $("#sw-refresh"), probeBtn: $("#sw-probe"),
    stopBtn: $("#sw-stop"),
    view: $("#sw-view"), viewSvg: $("#sw-view-svg"), viewMeta: $("#sw-view-meta"),
    approveBtn: $("#sw-approve"), abortBtn: $("#sw-abort"),
    obj_: null, turnId: null, token: null, current: null, seen: new Set(),
  };

  function swEsc(s) { return esc(s); }

  function swSetDot(state, note) {
    if (!SWP.dot) return;
    SWP.dot.className = "dot " + (state || "unknown");
    SWP.dotText.textContent = ({
      alive: "SW 已连接", dead: "SW 不可达", busy: "SW 建模中…",
      unknown: "SW 未探测",
    }[state] || "SW 未探测") + (note ? "（" + note + "）" : "");
  }

  function swBusy(on) {
    if (SWP.sendBtn) SWP.sendBtn.disabled = !!on;
    if (SWP.input) SWP.input.disabled = !!on;
    if (SWP.newBtn) SWP.newBtn.disabled = !!on;
    if (SWP.stopBtn) SWP.stopBtn.hidden = !on;
  }

  function swShow(el, on) { if (el) el.hidden = !on; }

  function swResult(kind, html) {
    if (!SWP.result) return;
    SWP.result.className = "sw-result " + (kind || "");
    SWP.result.innerHTML = html;
    swShow(SWP.result, true);
  }

  function swGateText(gate) {
    if (!gate) return "—";
    if (gate.mode === "point") {
      return "精确 " + Number(gate.expect_mm3 || 0).toFixed(1) + " mm³";
    }
    return "区间 [" + Number(gate.lo_mm3 || 0).toFixed(1) + ", " +
      Number(gate.hi_mm3 || 0).toFixed(1) + "] mm³";
  }

  async function swList(selectId) {
    if (!SWP.sel) return;
    try {
      const j = await (await fetch("/api/sw/sessions")).json();
      const list = j.sessions || [];
      SWP.sel.innerHTML = "";
      if (!list.length) {
        const o = document.createElement("option");
        o.value = ""; o.textContent = "（没有会话）";
        SWP.sel.appendChild(o);
        SWP.info.textContent = "还没有会话。点「＋ 新建」开一个零件。";
        return;
      }
      for (const s of list) {
        const o = document.createElement("option");
        o.value = s.id;
        o.textContent = (s.title || s.id) + " · 第 " + (s.turn || 0) + " 轮 · " +
          (s.features || 0) + " 个特征" + (s.broken ? " · 读不出" : "");
        SWP.sel.appendChild(o);
      }
      const want = selectId || (SWP.current && SWP.current.id) || list[0].id;
      SWP.sel.value = list.some((s) => s.id === want) ? want : list[0].id;
      await swLoad(SWP.sel.value);
    } catch (err) {
      SWP.info.textContent = "读会话列表失败：" + err;
    }
  }

  async function swLoad(sid) {
    if (!sid) return;
    try {
      const r = await fetch("/api/sw/session/" + encodeURIComponent(sid));
      if (!r.ok) { SWP.info.textContent = "这个会话读不出来。"; return; }
      const j = await r.json();
      SWP.current = j;
      const lm = j.last_measured || {};
      const nFeat = ((j.tree || {}).features || []).length;
      SWP.info.innerHTML = "<b>" + swEsc(j.title || j.id) + "</b> · 已建 " +
        (j.turn || 0) + " 轮 · 当前树 " + nFeat + " 个特征" +
        (lm.volume_mm3 != null
          ? " · 上次实测 " + Number(lm.volume_mm3).toFixed(1) + " mm³"
          : " · 还没有实测体积");
      swRenderHistory(j);
      swShowView(j);
    } catch (err) {
      SWP.info.textContent = "读会话失败：" + err;
    }
  }

  /* The picture IS the file: the server parses the turn's own solid.step
     (agent/step_wire.py) and hands back an isometric wireframe.  If the STEP
     were the wrong part, this would draw the wrong part -- which is exactly
     why it is worth showing next to the numbers. */
  function swShowView(j) {
    if (!SWP.view) return;
    const svg = (j && j.svg) || "";
    if (!svg) { swShow(SWP.view, false); return; }
    SWP.viewSvg.innerHTML = svg;
    const lm = (j && j.last_measured) || {};
    const bb = lm.bbox_mm;
    const size = bb
      ? (bb[3] - bb[0]).toFixed(1) + " × " + (bb[4] - bb[1]).toFixed(1) +
        " × " + (bb[5] - bb[2]).toFixed(1)
      : "—";
    SWP.viewMeta.innerHTML =
      "<b>当前零件</b><br>包围盒 " + swEsc(size) + " mm<br>体积 " +
      (lm.volume_mm3 != null ? Number(lm.volume_mm3).toFixed(1) + " mm³" : "—") +
      '<br><span class="dim2">线框来自第 ' + swEsc(lm.turn != null ? lm.turn : "?") +
      " 轮的 solid.step</span>";
    swShow(SWP.view, true);
  }

  function swRenderHistory(j) {
    if (!SWP.history) return;
    SWP.history.innerHTML = "";
    const turns = j.turns || [];
    if (!turns.length) {
      SWP.history.innerHTML = '<div class="sw-turn">第 1 句就是它的第一轮。</div>';
      return;
    }
    for (const t of turns) {
      const d = document.createElement("div");
      d.className = "sw-turn " + (t.status === "built" ? "built" : "");
      const g = t.gate || {};
      d.innerHTML = '<span class="n">#' + swEsc(t.n) + "</span>" +
        swEsc(t.user || "") +
        ' <span class="dim">· ' + swEsc(g.mode === "point" ? "点闸门" : "区间闸门") +
        (t.measured && t.measured.volume_mm3 != null
          ? " · " + Number(t.measured.volume_mm3).toFixed(1) + " mm³" : "") +
        "</span>";
      SWP.history.appendChild(d);
    }
  }

  function swConnect(turnId) {
    if (SWP.obj_) { SWP.obj_.close(); SWP.obj_ = null; }
    SWP.turnId = turnId;
    SWP.seen.clear();
    const url = "/api/sw/events?turn_id=" + encodeURIComponent(turnId) + "&since=0";
    const es2 = new EventSource(url);
    SWP.obj_ = es2;
    es2.onmessage = (e) => {
      let ev = null;
      try { ev = JSON.parse(e.data); } catch (_) { return; }
      if (!ev || !ev.type) return;
      const key = ev.run_id + ":" + ev.seq;
      if (SWP.seen.has(key)) return;
      SWP.seen.add(key);
      swApply(ev);
      if (ev.type === "sw.finished") { es2.close(); SWP.obj_ = null; }
    };
    es2.onerror = () => { /* auto-reconnect keeps Last-Event-ID */ };
  }

  function swApply(ev) {
    switch (ev.type) {
      case "sw.plan.start":
        swShow(SWP.card, false); swShow(SWP.confirm, false); swShow(SWP.result, false);
        swBusy(true);
        swSetDot("busy");
        break;
      case "sw.plan":
        /* The card is shown for every intent, including clarify/gap/refusal:
           a question the model will not answer with geometry is still an
           answer the person must read. */
        if (SWP.card) {
          SWP.card.innerHTML = renderMarkdown(ev.card || "");
          swShow(SWP.card, true);
        }
        if (ev.intent === "refused") swShow(SWP.confirm, false);
        break;
      case "sw.confirm":
        SWP.token = ev.token || null;
        if (SWP.hint) SWP.hint.textContent = "确认后开始整树重放（SolidWorks 里会新建一个零件）。";
        swShow(SWP.confirm, true);
        break;
      case "sw.confirmed":
        SWP.token = null;
        swShow(SWP.confirm, false);
        break;
      case "sw.build.start":
        if (SWP.hint) SWP.hint.textContent = "正在建第 " + ev.turn + " 轮…";
        swResult("", '<span class="k">构建</span> 第 ' + swEsc(ev.turn) + " 轮，" +
          swEsc(ev.n_features) + " 个特征，闸门 " + swEsc(swGateText(ev.gate)));
        break;
      case "sw.measure":
        swResult("", '<span class="k">实测</span> 实体 ' + swEsc(ev.bodies) +
          " 个 · 体积 " + (ev.volume_mm3 != null ? Number(ev.volume_mm3).toFixed(1) : "?") +
          " mm³ · 闸门 " + swEsc(swGateText(ev.gate)));
        break;
      case "sw.done":
        if (ev.status === "built") {
          swResult("ok",
            '<span class="k">已建</span> 第 ' + swEsc(ev.turn) + " 轮 · " +
            swEsc(ev.n_features) + " 个特征 · ONE 实体 · 体积闸门通过<br>" +
            '<span class="k">STEP</span> <code>' + swEsc(ev.step || "?") + "</code>");
        } else if (ev.status === "aborted") {
          swResult("", '<span class="k">已取消</span> 什么都没有建，特征树保持不变。');
        } else {
          swResult("", '<span class="k">' + swEsc(ev.status) + "</span> " +
            swEsc(ev.say || "这一轮没有建模。"));
        }
        break;
      case "sw.fail":
        swResult("bad", '<span class="k">失败</span>（' + swEsc(ev.where || "-") + "）：" +
          swEsc(ev.reason || ""));
        break;
      case "sw.finished":
        swBusy(false);
        swShow(SWP.confirm, false);
        SWP.token = null;
        swSetDot(ev.status === "error" ? "dead" : "alive");
        if (SWP.current) swLoad(SWP.current.id);
        else swList();
        break;
      default:
        break;
    }
  }

  async function swSend() {
    if (!SWP.input) return;
    const sid = SWP.sel ? SWP.sel.value : "";
    const sentence = SWP.input.value.trim();
    if (!sid) { SWP.info.textContent = "先新建一个会话（一个会话 = 一个零件）。"; return; }
    if (!sentence) return;
    SWP.input.value = "";
    swShow(SWP.card, false); swShow(SWP.confirm, false); swShow(SWP.result, false);
    swBusy(true);
    swSetDot("busy");
    try {
      const r = await fetch("/api/sw/turn", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session: sid, sentence }),
      });
      if (r.status === 409) {
        swBusy(false);
        swResult("bad", '<span class="k">忙</span> 上一轮还在建，等它结束再发。');
        return;
      }
      const j = await r.json();
      if (!r.ok || !j.turn_id) {
        swBusy(false);
        swResult("bad", '<span class="k">失败</span> ' + swEsc(j.error || ("HTTP " + r.status)));
        return;
      }
      swShow(SWP.result, false);
      swConnect(j.turn_id);
    } catch (err) {
      swBusy(false);
      swResult("bad", '<span class="k">失败</span> ' + swEsc(String(err)));
    }
  }

  async function swDecide(decision) {
    if (!SWP.token) return;
    const token = SWP.token;
    swShow(SWP.confirm, false);
    try {
      const r = await fetch("/api/sw/confirm", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token, decision }),
      });
      if (!r.ok) {
        swResult("", '<span class="k">提示</span> 这张卡已经失效（' + r.status + "）。");
      }
    } catch (err) {
      swResult("bad", '<span class="k">失败</span> ' + swEsc(String(err)));
    }
  }

  async function swNew() {
    try {
      const r = await fetch("/api/sw/session", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title: "零件 " + new Date().toLocaleTimeString() }),
      });
      const j = await r.json();
      if (r.ok && j.id) {
        swShow(SWP.card, false); swShow(SWP.confirm, false); swShow(SWP.result, false);
        await swList(j.id);
        if (SWP.input) SWP.input.focus();
      } else {
        SWP.info.textContent = "新建会话失败：" + (j.error || r.status);
      }
    } catch (err) {
      SWP.info.textContent = "新建会话失败：" + err;
    }
  }

  async function swProbe() {
    swSetDot("busy", "探测中");
    try {
      const j = await (await fetch("/api/sw/status")).json();
      swSetDot(j.sw_bridge === "alive" ? "alive" : j.sw_bridge === "dead" ? "dead" : "unknown",
        j.note && j.sw_bridge !== "alive" ? j.note.slice(0, 60) : "");
    } catch (_) {
      swSetDot("dead");
    }
  }

  function swTogglePanel(open) {
    if (!SWP.panel) return;
    const show = open == null ? SWP.panel.hidden : !!open;
    SWP.panel.hidden = !show;
    if (show) swList();
  }

  async function swStop() {
    try {
      await fetch("/api/sw/stop", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ turn_id: SWP.turnId || "" }),
      });
    } catch (_) { /* the finished event is the source of truth */ }
  }

  if (SWP.btn) SWP.btn.addEventListener("click", () => swTogglePanel());
  if (SWP.close) SWP.close.addEventListener("click", () => swTogglePanel(false));
  if (SWP.sel) SWP.sel.addEventListener("change", () => swLoad(SWP.sel.value));
  if (SWP.newBtn) SWP.newBtn.addEventListener("click", swNew);
  if (SWP.refreshBtn) SWP.refreshBtn.addEventListener("click", () => swList());
  if (SWP.probeBtn) SWP.probeBtn.addEventListener("click", swProbe);
  if (SWP.stopBtn) SWP.stopBtn.addEventListener("click", swStop);
  if (SWP.sendBtn) SWP.sendBtn.addEventListener("click", swSend);
  if (SWP.approveBtn) SWP.approveBtn.addEventListener("click", () => swDecide("approve"));
  if (SWP.abortBtn) SWP.abortBtn.addEventListener("click", () => swDecide("abort"));
  if (SWP.input) SWP.input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); swSend(); }
  });

  /* ---------------- wire up ---------------- */
  const themeBtn = $("#theme-btn");
  const ringBtn = $("#ctx-ring");
  ringBtn.addEventListener("mouseenter", () => toggleContext(true));
  ctxEl.addEventListener("mouseleave", () => toggleContext(false));
  ringBtn.addEventListener("click", () => toggleContext(ctxPanel.hidden));
  const savedTheme = localStorage.getItem("cae-theme");
  if (savedTheme) document.documentElement.dataset.theme = savedTheme;
  themeBtn.addEventListener("click", () => {
    const t = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = t;
    localStorage.setItem("cae-theme", t);
  });
  sendBtn.addEventListener("click", send);
  stopBtn.addEventListener("click", stop);
  inputEl.addEventListener("input", autoGrow);
  inputEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); }
  });
  document.querySelectorAll(".chip").forEach((c) => {
    c.addEventListener("click", () => {
      if (busy) return;
      inputEl.value = c.dataset.task || c.textContent;
      send();
    });
  });

  refreshStatus();
  setInterval(refreshStatus, 15000);
  restore();
})();
