/* CAE modelling page -- one EventSource per turn, three buttons on the card.
 *
 * Talks to the same /api/sw/* routes the old panel used (plus the two new
 * fields the runner gained in 2026-11-11: sw.confirm's "revise" decision
 * and the file-intent line on every card).  No CDN, no build step: the
 * server serves these three files straight out of /static/.
 */
(function () {
  "use strict";

  // ------------------------------------------------------------------ state
  var $ = function (id) { return document.getElementById(id); };
  var starting = false;       // synchronous guard across the POST round trip
  var loadingSession = false;
  var creatingSession = false;
  var welcomeTemplate = $("welcome").cloneNode(true);
  var currentSid = null;      // the session the chat column is talking to
  var activeTurn = null;      // {id, es, cardEl, confirmEl}
  var swBusyRemote = false;   // the SERVER reports a turn in flight that THIS
                              // tab is not streaming (another tab, or a turn
                              // that outlived its stream) -- 开始规划 stays
                              // locked, ⏹ 取消 arms so the user can break it
  var sessionList = [];
  // The saved model endpoint as the SERVER reports it (2026-11-23):
  // {base_url, model, has_key}.  Never contains the key itself.  Used only to
  // fill the 模型设置 placeholders so the page shows which endpoint is in use.
  var modelSaved = {};
  // The GPT-style thinking switch (2026-11-16): OFF by default since
  // 2026-11-17.  It rides this page's POST /api/sw/turn; the server's fast-path
  // callers (e2e, CLI, batch) send their own.  No persistence -- each page load
  // starts OFF, which is the shipped default the user asked for:
  //
  // WHY off: this gateway cannot answer the hard sentences with the reasoning
  // channel open.  Measured on the real 31k station prompt
  // (runs/thinking_budget_ladder.log): 16000 and 32000 token budgets both came
  // back with reasoning_content only, zero content, finish_reason=length --
  // 466 s and 1158 s spent to produce nothing.  The fast path is the measured
  // 5-13 s route, so it is the default and thinking is opt-in.
  var thinkingOn = false;
  // The solve switch (2026-12-03): OFF by default, matching cfg["solve"].  It
  // rides POST /api/sw/turn as {"solve": true} and is only acted on AFTER a
  // build is recorded, so it can never lose geometry.
  var solveOn = false;
  // The element family (2026-12-03): default first-order tet, exactly what the
  // stage has always run.  The other three are opt-in, and hex is refused by
  // Abaqus itself on an imported solid -- the page says so rather than
  // pretending.
  var elemType = "C3D4";
  var ELEM_FAMILIES = [
    ["C3D4", "一阶四面体"],
    ["C3D10", "二阶四面体"],
    ["C3D8R", "一阶六面体"],
    ["C3D20R", "二阶六面体"]
  ];
  // The convergence switch: OFF by default.  Three mesh levels cost about 3x a
  // single solve, so it is a deliberate choice, never the default.
  var studyOn = false;

  // ------------------------------------------------------- scroll discipline
  // Claude-web behaviour (2026-11-12 night, user's first request): the
  // transcript belongs to the person reading it.  New content only scrolls
  // the pane when the person is ALREADY at the bottom; once they scroll up
  // the view stays where they put it, and a "↓ 回到最新" button appears.
  //
  // Before this, every one of the seven `scrollTop = scrollHeight` sites
  // fired unconditionally -- and one of them (paintProg) runs at 1 Hz while
  // a turn is in flight, so scrolling up was impossible: the next tick
  // yanked the pane back down.  That is exactly the "强制下拉" complaint.
  var stickBottom = true;      // is the reader pinned to the newest message?
  var NEAR_BOTTOM_PX = 80;     // slack: a couple of lines still counts as bottom
  // The live transcript on screen is authored per turn; it is NOT rebuilt from
  // the session file until the person switches sessions or reloads.
  var liveDirty = false;

  function chatEl() { return $("chat"); }
  function showWelcome() {
    $("chat").replaceChildren(welcomeTemplate.cloneNode(true));
  }
  function clearWelcome() { var w = $("welcome"); if (w) w.remove(); }
  function showNetworkError(text) {
    addAgentMsg("<div class='fail-line'>" + escapeHtml(text) + "</div>");
  }
  function updateMode() {
    var q = $("quick-solve");
    q.setAttribute("aria-pressed", String(solveOn));
    q.textContent = solveOn ? "建模 + 仿真" : "仅建模";
    $("mode-detail").textContent = solveOn ? elemType + (studyOn ? " · 三档" : " · 单档") + (thinkingOn ? " · 思考" : "") : (thinkingOn ? "思考模式" : "快速直答");
  }
  function showPanel(side, on) {
    var el = $("layout"), cls = side === "left" ? "sidebar-closed" : "inspector-closed";
    el.classList.toggle(cls, !on);
    $("toggle-" + side).setAttribute("aria-expanded", String(on));
  }
  function bindWorkspace() {
    var saved = null;
    try { saved = localStorage.getItem("cae-theme"); } catch (_) {}
    function theme(value) {
      document.documentElement.dataset.theme = value;
      $("theme-toggle").setAttribute("aria-label", value === "light" ? "切换深色模式" : "切换浅色模式");
      try { localStorage.setItem("cae-theme", value); } catch (_) {}
    }
    theme(saved === "dark" ? "dark" : "light");
    $("theme-toggle").onclick = function () { theme(document.documentElement.dataset.theme === "dark" ? "light" : "dark"); };
    var narrow = window.matchMedia("(max-width:760px)");
    showPanel("left", !narrow.matches);
    if (narrow.addEventListener) narrow.addEventListener("change", function(e) { showPanel("left", !e.matches); });
    ["left", "right"].forEach(function(side) { $("toggle-" + side).onclick = function () {
      var on = this.getAttribute("aria-expanded") !== "true";
      showPanel(side, on);
      if (on && narrow.matches) showPanel(side === "left" ? "right" : "left", false);
    }; });
    $("close-right").onclick = function () { showPanel("right", false); };
    $("quick-solve").onclick = function () { if (!starting && !activeTurn && !swBusyRemote) { solveOn = !solveOn; paintSolve(); } };
    $("chat").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-example]");
      if (!btn) return;
      $("sentence").value = btn.dataset.example;
      if (btn.dataset.solve === "true") { solveOn = true; studyOn = false; elemType = "C3D10"; paintSolve(); paintStudy(); paintFamily(); }
      growSentence(); $("sentence").focus();
    });
  }

  function atBottom() {
    var c = chatEl();
    if (!c) return true;
    return c.scrollHeight - c.scrollTop - c.clientHeight < NEAR_BOTTOM_PX;
  }

  function showJumpBtn(on) {
    var b = $("btn-bottom");
    if (!b) return;
    b.hidden = !on;
  }

  // The ONE place that scrolls.  Every old call site now routes here.
  function maybeStick(force) {
    var c = chatEl();
    if (!c) return;
    if (force) stickBottom = true;
    if (!stickBottom) { showJumpBtn(true); return; }
    c.scrollTop = c.scrollHeight;
    showJumpBtn(false);
  }

  // The reader's own scrolling is the only thing that can unpin the pane.
  // Registered at the bottom of the IIFE (the script tag sits after the DOM,
  // so #chat and #btn-bottom already exist).
  function bindScrollPin() {
    var c = chatEl();
    if (!c) return;
    c.addEventListener("scroll", function () {
      stickBottom = atBottom();
      if (stickBottom) showJumpBtn(false);
    }, {passive: true});
    var j = $("btn-bottom");
    if (j) {
      j.onclick = function () {
        stickBottom = true;
        maybeStick(true);
      };
    }
  }


  function api(path, body, method) {
    // method: true/"POST" for a json POST, "DELETE" for a bare DELETE,
    // anything else GET.
    var m = (method && method !== "POST" && method !== true) ?
      String(method).toUpperCase() :
      (body || method === true) ? "POST" : "GET";
    return fetch(path, {
      method: m,
      headers: body ? {"Content-Type": "application/json"} : {},
      body: body ? JSON.stringify(body) : undefined
    }).then(function (r) {
      return r.json().catch(function () { return {}; })
        .then(function (j) { return {code: r.status, j: j}; });
    });
  }

  // ---------------------------------------------------------------- sessions
  function refreshSessions() {
    return api("/api/sw/sessions").then(function (res) {
      sessionList = res.j.sessions || [];
      var ul = $("session-list");
      ul.innerHTML = "";
      sessionList.forEach(function (s) {
        var li = document.createElement("li");
        if (s.id === currentSid) li.className = "active";
        var vol = (s.volume_mm3 != null) ?
          " · " + Math.round(s.volume_mm3).toLocaleString() + " mm³" : "";
        var n = (s.steps != null) ? s.steps : s.features;
        // The recognisable name (2026-11-23): the model's own title, else the
        // first sentence the person typed, else the raw id.  "新零件 14:01:51"
        // told the user nothing, which is what they asked to fix.
        var label = s.title || s.first_user || s.id;
        li.innerHTML = "<div class='row'>" + escapeHtml(label) +
          "<span class='del' title='删除此任务'>🗑</span></div>" +
          "<div class='meta'>第 " + s.turn + " 轮 · " +
          n + (s.script ? " 步" : " 特征") + vol + "</div>";
        li.title = s.id + (s.broken ? "（损坏：" + s.broken + "）" : "");
        li.onclick = function () { loadSession(s.id); };
        // stopPropagation: the 🗑 deletes, the row selects.
        li.querySelector(".del").onclick = function (e) {
          e.stopPropagation();
          askDeleteSession(s);
        };
        ul.appendChild(li);
      });
    });
  }

  // The delete dialog: a custom box (NOT confirm()) that shows, before the
  // click, exactly what is in for it -- the session's SW file paths with
  // sizes and the part's wireframe.  The file list comes from the GET
  // (s.files); the preview is its svg.
  var deleting = null;
  function askDeleteSession(s) {
    if (activeTurn || starting || loadingSession || swBusyRemote) return;
    api("/api/sw/session/" + s.id).then(function (res) {
      if (res.j.error) { alert("读不到这个会话：" + res.j.error); return; }
      openDeleteDialog(res.j, s);
    });
  }

  function openDeleteDialog(sess, listRow) {
    if (deleting) deleting.remove();
    var wrap = document.createElement("div");
    wrap.id = "del-dialog";
    wrap.className = "del-dialog";
    var files = sess.files || [];
    var fhtml = files.length ?
      "<pre class='del-files'>" + files.map(function (f) {
        return f.name + (f.dir ? "/" : "") +
          (f.bytes != null ? "  (" + humanBytes(f.bytes) + ")" : "");
      }).join("\n") + "</pre>" :
      "<div class='dim small'>（没有文件）</div>";
    var busy = (currentSid === sess.id && swBusyRemote);
    var panel = document.createElement("div");
    panel.className = "del-panel";
    panel.innerHTML =
      "<div class='del-title'>删除任务？</div>" +
      "<div class='dim small'>会话 " + sess.id + "（" +
      (sess.title || "未命名") + "）</div>" +
      "<div class='del-body'>将删除该会话下的所有 SolidWorks 文件" +
      "（原生零件 / part.step / 每轮回放），不可恢复：</div>" +
      fhtml +
      "<div class='del-svg'>" + (sess.svg || "<div class='dim small'>（无预览）</div>") +
      "</div>" +
      "<div class='del-actions'>" +
      (busy ? "<span class='dim small'>该任务还有一轮在建，先「⏹ 取消」</span>" :
        "<button class='del-no'>取消</button>" +
        "<button class='del-yes danger'>删除</button>") +
      "</div>";
    wrap.appendChild(panel);
    document.body.appendChild(wrap);
    deleting = wrap;
    wrap.querySelector(".del-no").onclick = function () {
      wrap.remove(); deleting = null;
    };
    var yes = wrap.querySelector(".del-yes");
    if (yes) yes.onclick = function () {
      yes.disabled = true;
      api("/api/sw/session/" + sess.id, null, "DELETE").then(function (res) {
        wrap.remove(); deleting = null;
        if (res.code === 409) {
          addAgentMsg("<div class='note-line'>" +
            (res.j.reason || "该任务还有一轮在建，先取消再删。") + "</div>");
          return;
        }
        if (res.code >= 400) {
          addAgentMsg("<div class='fail-line'>删除失败（" + res.code +
            "）：" + (res.j.reason || res.j.error || "") + "</div>");
          return;
        }
        addAgentMsg("<div class='result-line'>已删除会话 " + sess.id +
          "（" + (res.j.deleted || []).length + " 项文件）</div>");
        if (currentSid === sess.id) {
          currentSid = null;
          $("sess-title").textContent = "未选择会话";
          $("chat").innerHTML = "";
          $("tree-view").textContent = "";
          $("part-svg").innerHTML = "";
        }
        refreshSessions();
        refreshGallery();
      });
    };
  }

  function humanBytes(b) {
    if (b == null) return "";
    if (b < 1024) return b + " B";
    if (b < 1024 * 1024) return (b / 1024).toFixed(1) + " KB";
    return (b / 1024 / 1024).toFixed(1) + " MB";
  }

  function refreshGallery() {
    api("/api/sw/gallery").then(function (res) {
      var box = $("gallery");
      box.innerHTML = "";
      (res.j.cases || []).forEach(function (c) {
        var el = document.createElement("div");
        el.className = "case";
        var vol = (c.volume_mm3 != null) ?
          Math.round(c.volume_mm3).toLocaleString() + " mm³" : "";
        el.innerHTML = "<div class='name'></div><div class='gsvg'></div>" +
          "<div class='gmeta'></div>";
        el.querySelector(".name").textContent = c.title || c.id;
        el.querySelector(".gsvg").innerHTML = c.svg || "";
        el.querySelector(".gmeta").textContent =
          "第 " + c.turn + " 轮 · " + vol +
          (c.sentences && c.sentences.length ? "\n" + c.sentences[0] : "");
        el.onclick = function () { loadSession(c.id); };
        box.appendChild(el);
      });
    });
  }

  // ------------------------------------------------------------- step table
  // Script-mode sessions carry an ordered step list; the legacy primitives
  // sessions carry `features`.  The right pane shows whichever it has -- steps
  // as a readable table ("1. [MCP] 建方块"), features as the raw JSON it has
  // always shown.  One pane, two shapes, no new page.
  function renderTree(s) {
    var tree = s.tree || {};
    var steps = tree.script_steps || [];
    var box = $("tree-view");
    if (!steps.length) {
      box.textContent = JSON.stringify(tree, null, 1);
      return;
    }
    box.innerHTML = "";
    var ol = document.createElement("ol");
    ol.className = "steps";
    steps.forEach(function (st) {
      var li = document.createElement("li");
      var kind = (st.kind === "mcp") ? "MCP" : "COM";
      var head = document.createElement("div");
      head.className = "step-head";
      head.textContent = st.n + ". [" + kind + "] " + (st.label || "");
      li.appendChild(head);
      var body = document.createElement("pre");
      body.className = "step-body";
      if (st.kind === "mcp") {
        body.textContent = (st.calls || []).map(function (c) {
          var name = Array.isArray(c) ? c[0] : (c && c.tool);
          var args = Array.isArray(c) ? c[1] : (c && c.args);
          return name + "  " + JSON.stringify(args || {});
        }).join("\n");
      } else {
        body.textContent = st.code || "";
      }
      li.appendChild(body);
      ol.appendChild(li);
    });
    box.appendChild(ol);
  }

  function loadSession(sid) {
    if (activeTurn || starting || loadingSession || swBusyRemote) return;
    currentSid = sid;
    loadingSession = true; setTurnUi();
    api("/api/sw/session/" + sid).then(function (res) {
      var s = res.j;
      if (s.error) {
        // a broken session cannot take turns -- keep the button honest
        // (2026-11-23: `s.id` is absent on a 400 body, which printed
        // "undefined（损坏）"; fall back to the id that was asked for)
        $("sess-title").textContent = (s.id || sid) + "（损坏）";
        $("sess-info").textContent = s.error || "会话文件不可读";
        currentSid = null;
        $("btn-send").disabled = true;
        refreshSessions();
        return;
      }
      $("sess-title").textContent = s.title || s.id;
      var cf = s.current_file || {};
      $("sess-info").innerHTML =
        "第 " + s.turn + " 轮 · " +
        (cf.step ? "当前文件 part.step（自动在 SW 打开）" : "尚未建模") +
        "<br>" + s.dir;
      // Session isolation (2026-11-12): switching tasks rebinds the MIDDLE
      // pane to this session's conversation -- the whole of "每个对话都是
      // 独立的界面和任务".  The old pane's progress/card/activeTurn visuals
      // are cleared here, not left behind from the previous session.
      var head = $("chat-head");
      if (head) head.textContent = (s.title || "未命名任务") + " · 第 " + s.turn + " 轮";
      var chat = $("chat");
      chat.innerHTML = "";
      if (activeTurn) {          // a turn of the OTHER session cannot keep
        activeTurn = null;      // streaming into this one's pane
      }
      // 2026-11-12 night: the WHOLE transcript is rebuilt, not a one-line
      // banner.  addSessionBanner() is still here (never delete), it is just
      // no longer what the pane shows.
      renderHistory(s);
      liveDirty = false;
      stickBottom = true;
      maybeStick(true);
      renderTree(s);
      $("part-svg").innerHTML = s.svg || "";
      var lm = s.last_measured || {};
      $("measure-line").textContent =
        (lm.volume_mm3 != null) ?
          "体积 " + Math.round(lm.volume_mm3).toLocaleString() + " mm³ · " +
          lm.bodies + " 实体" : "还没有测量数据";
      var tl = $("turn-list");
      tl.innerHTML = "";
      (s.turns || []).forEach(function (t) {
        var li = document.createElement("li");
        li.innerHTML = "<div>" + t.n + ". " + (t.status || "?") + "</div>" +
          "<div class='meta'></div>";
        li.querySelector(".meta").textContent = t.user || "";
        tl.appendChild(li);
      });
      // selecting a working session arms the send button (unless a turn is
      // already running).  closeTurn() re-arms it too, but on a fresh page
      // load with no turn ever started, this is the only re-arm -- the
      // boot path left the button permanently disabled, which read as
      // "开始规划 is not clickable".
      refreshSessions();
      if (window.matchMedia("(max-width:760px)").matches) showPanel("left", false);
    }).catch(function () { currentSid = null; showNetworkError("读取任务失败，请检查本地服务后重试。"); }).finally(function () { loadingSession = false; setTurnUi(); });
  }

  // The middle pane is THIS session's conversation and nothing else's.  On
  // entry the recorded turns are replayed as a compact banner (the live
  // cards of finished turns are server-side, not kept per page load -- the
  // banner IS the history), so "点进去能继续进行修改" reads as one
  // continuous thread: history, then your new sentence.
  function addSessionBanner(s) {
    var chat = $("chat");
    if (!(s.turns || []).length) {
      showWelcome();
      return;
    }
    var d = document.createElement("div");
    d.className = "msg agent";
    var lines = (s.turns || []).map(function (t) {
      return t.n + ". [" + (t.status || "?") + "] " + (t.user || "");
    });
    d.innerHTML = "<div class='banner'><div class='who'>历史（点「开始规划」继续）</div>" +
      "<div class='banner-lines'>" + lines.map(escapeHtml).join("<br>") +
      "</div></div>";
    chat.appendChild(d);
    maybeStick();          // was: chat.scrollTop = chat.scrollHeight
  }

  // ------------------------------------------------- history (full transcript)
  // 2026-11-12 night, user's first request: "像 Claude 网页版那样，让用户看到
  // 所有历史信息，别折叠".  Every recorded turn is re-rendered as the SAME DOM a
  // live turn builds -- user bubble, 建模台 bubble, card text, one code box per
  // step, the measurement line, the result line -- so history and live turns
  // look identical and nothing is collapsed.  A turn whose record has no code
  // (the legacy primitives trunk, or a pre-2026-11-11 file) still gets its
  // sentence + numbers; it is never hidden.
  function renderHistory(s) {
    var chat = $("chat");
    var turns = s.turns || [];
    if (!turns.length) {
      showWelcome();
      return;
    }
    var intro = document.createElement("div");
    intro.className = "msg agent";
    intro.innerHTML = "<div class='banner'><div class='who'>历史记录 · " +
      escapeHtml(s.title || s.id) + " · 共 " + turns.length +
      " 轮（全部展开，可直接往下看）</div></div>";
    chat.appendChild(intro);
    turns.forEach(function (t) { renderHistoryTurn(chat, t); });
  }

  // "规划 38s · 建模 22s" -- where the wall clock went, from the turn's
  // ``timing`` block (the runner's stopwatch + the injected prompt record).
  // Where it shows: after the result line of every turn, live and historical.
  // Old sessions recorded no timing: then this returns "" and the line reads
  // exactly as it did before -- nothing is invented.
  function timingText(tm) {
    if (!tm) return "";
    var parts = [];
    if (tm.t_plan_s != null) parts.push("规划 " + Math.round(tm.t_plan_s) + "s");
    if (tm.t_replan_s) parts.push("重规划 " + Math.round(tm.t_replan_s) + "s");
    if (tm.t_replay_s != null) parts.push("建模 " + Math.round(tm.t_replay_s) + "s");
    // Which EXECUTOR built this turn (2026-11-17): "增量" is
    // agent/sw_incr.py applying only the delta on the previous document;
    // "全量重放" is sw_rebuild.replay rebuilding the whole table.  A fallback
    // says why the increment bowed out -- that is the number to watch, since
    // it is the difference between "the fast path worked" and "it silently
    // did the slow thing".
    if (tm.exec === "incr") parts.push("增量");
    else if (tm.exec === "replay") parts.push("全量重放");
    if (tm.incr_fallback) {
      parts.push("增量已退回全量（" +
        String(tm.incr_fallback).split("|")[0].slice(0, 40) + "）");
    } else if (tm.incr_skip) {
      // Not a failure: this turn had nothing to append to or nothing that
      // could be redrawn in place.  Shown anyway, because a blank executor
      // reads as a reporting bug (measured on the user's run, 2026-11-17).
      parts.push(String(tm.incr_skip).slice(0, 40));
    }
    // which planning path this turn actually took -- the switch's effect,
    // recorded on the turn so a person reading history knows (2026-11-16)
    if (tm.thinking === true) parts.push("思考已开");
    else if (tm.thinking === false) parts.push("快速直答");
    var pr = tm.prompt || {};
    if (pr.chars_total) {
      parts.push("提示词 " + (pr.chars_total / 1000).toFixed(1) + "k 字符");
    }
    // The re-ask is the honest explanation for a slow turn: the model's first
    // answer was structurally invalid, so it was asked again.
    if (tm.plan_attempts && tm.plan_attempts > 1) {
      parts.push("模型第一次输出不合法，重问了 " + (tm.plan_attempts - 1) + " 次");
    }
    return parts.join(" · ");
  }

  function renderHistoryTurn(chat, t) {
    // ① the sentence, exactly like a live turn's user bubble
    var u = document.createElement("div");
    u.className = "msg user";
    u.setAttribute("data-turn", String(t.n));
    u.innerHTML = "<div class='bubble'><div class='who'>你 · 第 " + t.n +
      " 轮</div></div>";
    u.querySelector(".bubble").appendChild(
      document.createTextNode(t.user || "(此轮无句子记录)"));
    chat.appendChild(u);

    // ② the agent bubble: the card, rebuilt with the live renderer
    var a = document.createElement("div");
    a.className = "msg agent";
    var bubble = document.createElement("div");
    bubble.className = "bubble";
    bubble.innerHTML = "<div class='who'>建模台</div>";
    a.appendChild(bubble);
    chat.appendChild(a);

    var host = document.createElement("div");
    host.className = "card-host";
    bubble.appendChild(host);

    var steps = t.steps || null;
    var cardEv = {
      intent: t.status || "?",
      card_text: t.card_text || "",
      requirement: t.requirement || null,
      steps: steps || []
    };
    // A replayed card is a DECIDED card: no buttons, the same static note a
    // signed live card shows.
    renderCard(host, cardEv, t.failure ? "refused" : "confirmed");

    // ③ the measured numbers, in the same shape sw.measure prints
    var m = t.measured || {};
    if (m && m.volume_mm3 != null) {
      var line = document.createElement("div");
      line.className = "dim small";
      line.textContent = "测量：" + m.bodies + " 实体 · " +
        Math.round(m.volume_mm3).toLocaleString() + " mm³" +
        (m.bbox_mm ? " · 包围盒 [" + m.bbox_mm.map(function (v) {
          return Math.round(v); }).join(", ") + "]" : "");
      bubble.appendChild(line);
    }

    // ④ the outcome line, coloured the way the live turn coloured it
    var res = document.createElement("div");
    res.className = (t.status === "built" || t.status === "imported")
      ? "result-line" : (t.failure ? "fail-line" : "note-line");
    res.textContent = "第 " + t.n + " 轮：" + (t.status || "?") +
      (t.failure ? "（" + t.failure.reason + "）" : "");
    bubble.appendChild(res);

    // ④b where the wall clock went (nothing on sessions recorded before the
    // timing fields existed -- then this block is simply absent)
    var tt = timingText(t.timing);
    if (tt) {
      var tl2 = document.createElement("div");
      tl2.className = "dim small timing-line";
      tl2.textContent = tt;
      bubble.appendChild(tl2);
    }

    // 4c. the solve this turn ran, if any -- written to the turn's own evidence
    // dir as solve_result.json and read back by the session view, so a RELOAD
    // shows the same numbers and the same curve. Same renderer as the live path
    // (solveBlock), because two renderers would sooner or later disagree.
    if (t.solve) {
      var sb = document.createElement("div");
      sb.innerHTML = solveBlock(t.solve);
      while (sb.firstChild) bubble.appendChild(sb.firstChild);
    }

    // 5. a failed turn's raw log -- not truncated, the person may need it
    if (t.failure && t.failure.evidence) {
      var wrap = document.createElement("div");
      wrap.className = "fail-block";
      var h = document.createElement("div");
      h.className = "dim small";
      h.textContent = "原始报错日志（evidence）";
      var pre = document.createElement("pre");
      pre.className = "raw-log";
      pre.textContent = JSON.stringify(t.failure.evidence, null, 1);
      wrap.appendChild(h);
      wrap.appendChild(pre);
      bubble.appendChild(wrap);
    }

    // ⑥ no code on record: say so instead of showing an empty card
    if (!steps || !steps.length) {
      var none = document.createElement("div");
      none.className = "dim small";
      none.textContent = "（这一轮的步骤代码没有留档：旧版记录只存了句子和测量数）";
      bubble.appendChild(none);
    }
  }

  // The right pane's turn list jumps to a turn's bubble in the transcript.
  function jumpToTurn(n) {
    var el = document.querySelector("#chat .msg.user[data-turn='" + n + "']");
    if (!el) return;
    stickBottom = false;         // jumping back must NOT be undone by a tick
    el.scrollIntoView({block: "start", behavior: "smooth"});
    showJumpBtn(true);
  }

  function addUserMsgHead(text) {
    var d = document.createElement("div");
    d.className = "msg user";
    d.innerHTML = "<div class='bubble'><div class='who'>你</div></div>";
    d.querySelector(".bubble").appendChild(document.createTextNode(text));
    $("chat").appendChild(d);
  }

  function createSession() {
    if (creatingSession || activeTurn || starting || loadingSession || swBusyRemote) return Promise.resolve(null);
    creatingSession = true; setTurnUi();
    return api("/api/sw/session", {title: "新零件 " + new Date().toTimeString().slice(0, 8)}, true)
      .then(function(res) { if (!res.j.id) throw Error(res.j.error || res.code); return res.j.id; })
      .catch(function() { showNetworkError("新建任务失败，请检查本地服务后重试。"); return null; })
      .finally(function () { creatingSession = false; setTurnUi(); });
  }
  $("btn-new-sess").onclick = function () {
    createSession().then(function(sid) { if (sid) loadSession(sid); });
  };

  // ------------------------------------------------------------------ chat
  function addUserMsg(text) {
    clearWelcome();
    var d = document.createElement("div");
    d.className = "msg user";
    d.innerHTML = "<div class='bubble'><div class='who'>你</div></div>";
    d.querySelector(".bubble").appendChild(document.createTextNode(text));
    $("chat").appendChild(d);
    maybeStick();          // was: an unconditional jump to the bottom
  }

  function addAgentMsg(html, cls) {
    clearWelcome();
    var d = document.createElement("div");
    d.className = "msg agent";
    var b = document.createElement("div");
    b.className = "bubble" + (cls ? " " + cls : "");
    b.innerHTML = "<div class='who'>建模台</div>";
    var body = document.createElement("div");
    body.innerHTML = html;
    b.appendChild(body);
    d.appendChild(b);
    $("chat").appendChild(d);
    maybeStick();          // was: an unconditional jump to the bottom
    return b;
  }

  var pendingNote = "";   // the last sw.note text, shown under the card

  function ensureHost(bubble) {
    var h = bubble.__host;
    if (!h || h.parentNode !== bubble) {
      h = document.createElement("div");
      h.className = "card-host";
      bubble.appendChild(h);
      bubble.__host = h;
    }
    return h;
  }

  // Python highlighting: keywords / strings / comments / numbers, hand
  // written (no CDN, no third-party).  The card's code boxes use it; the
  // result is plain spans over escaped text, so the source can never
  // inject markup.
  var PY_RE = /(#.*$)|("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|\b(import|from|def|return|for|in|if|elif|else|while|class|as|with|try|except|finally|raise|lambda|True|False|None|and|or|not|pass|break|continue|global|nonlocal|yield|assert|del|is)\b|\b(\d[\d._]*)\b/gm;
  function hlPython(src) {
    var out = "", last = 0, m;
    PY_RE.lastIndex = 0;
    while ((m = PY_RE.exec(src))) {
      if (m.index > last) out += escapeHtml(src.slice(last, m.index));
      var cls = m[1] ? "tok-c" : (m[2] ? "tok-s" : (m[3] ? "tok-k" : "tok-n"));
      out += "<span class='" + cls + "'>" + escapeHtml(m[0]) + "</span>";
      last = PY_RE.lastIndex;
    }
    out += escapeHtml(src.slice(last));
    return out;
  }
  function stepCallText(c) {
    var name = Array.isArray(c) ? c[0] : (c && c.tool);
    var args = Array.isArray(c) ? c[1] : (c && c.args);
    return name + "  " + JSON.stringify(args || {});
  }

  function renderCard(host, ev, confirmOpts) {
    host.innerHTML = "";
    var card = document.createElement("div");
    card.className = "card" + (ev.amended ? " amended" : "");
    var top = document.createElement("div");
    top.className = "card-top";
    top.innerHTML = "<span class='badge'>" +
      escapeHtml(ev.intent || "?") + "</span>" +
      (ev.amended ? "<span class='badge amend'>已按批注修订（第 " +
        (ev.amend_round || 1) + " 轮）</span>" : "") +
      (ev.new_session ? "<span class='badge'>新会话 " + ev.new_session + "</span>" : "");
    card.appendChild(top);

    // ① the model + the change: card_text is the card WITHOUT the 需求 line
    //    and WITHOUT the code (those have their own sections below).
    if (ev.card_text) {
      var txt = document.createElement("pre");
      txt.className = "card-text";
      txt.textContent = ev.card_text;
      card.appendChild(txt);
    }

    // ② the requirement, signed by the person; THIS turn's new segments are
    //    red (diff against the last recorded requirement).
    if (ev.requirement_delta || ev.requirement) {
      var rq = document.createElement("div");
      rq.className = "note-line req-line";
      rq.textContent = "需求：";
      var segs = ev.requirement_delta ||
        [[String(ev.requirement || ""), false]];
      segs.forEach(function (seg) {
        if (seg[1]) {
          var sp = document.createElement("span");
          sp.className = "req-new";
          sp.textContent = seg[0];
          rq.appendChild(sp);
        } else {
          rq.appendChild(document.createTextNode(seg[0]));
        }
      });
      card.appendChild(rq);
    }
    if (ev.annotation) {
      var an = document.createElement("div");
      an.className = "note-line";
      an.textContent = "批注：" + ev.annotation;
      card.appendChild(an);
    }

    // ③ the code, last: one box per step, python highlighted; an MCP step
    //    renders its tool-call lines the same way.
    (ev.steps || []).forEach(function (st) {
      var head = document.createElement("div");
      head.className = "code-head" + (st.changed ? " changed" : "");
      head.textContent = st.n + ". [" + (st.kind === "mcp" ? "MCP" : "COM") +
        "] " + (st.label || "") + (st.changed ? "（本轮改动）" : "");
      card.appendChild(head);
      var pre = document.createElement("pre");
      pre.className = "code-box";
      if (st.kind === "mcp") {
        pre.innerHTML = hlPython(
          (st.calls || []).map(stepCallText).join("\n") || "(无调用)");
      } else {
        pre.innerHTML = hlPython(st.code || "");
      }
      card.appendChild(pre);
    });

    var bar = document.createElement("div");
    bar.className = "confirm-bar";
    if (confirmOpts && confirmOpts.token) {
      // the live card: sw.confirm re-issues it with fresh buttons.  Options
      // came from the server (["approve","revise","abort"] on the main loop,
      // ["approve","abort"] on a new-session card).
      bar.innerHTML =
        "<div class='row'>" +
        "<button class='ok-btn primary'>✓ 授权建模</button>" +
        (confirmOpts.options && confirmOpts.options.indexOf("revise") >= 0 ?
          "<button class='rev-btn'>✎ 批注修改</button>" : "") +
        "<button class='no-btn danger'>⛔ 不建</button>" +
        "<textarea placeholder='批注（可选）：只改哪几点…'></textarea>" +
        "</div>" +
        "<div class='hint'></div>" +
        "<div class='confirm-decision'></div>";
      var risk = document.createElement("p");
      risk.className = "hint";
      risk.textContent = "授权将运行上方生成的 Python/COM 操作，具有本地用户权限。请检查代码与参数。";
      bar.prepend(risk);
      var ta = bar.querySelector("textarea");
      var hint = bar.querySelector(".hint");
      var dec = bar.querySelector(".confirm-decision");
      pendingNote = "";
      function send(decision, comment) {
        if (!activeTurn || !confirmOpts.token || bar.querySelector(".ok-btn").disabled) return;
        bar.querySelectorAll("button").forEach(function (b) { b.disabled = true; });
        ta.disabled = true;
        api("/api/sw/confirm",
            {token: confirmOpts.token, decision: decision,
             comment: comment || ""}, true).then(function (res) {
          if (res.code >= 400) {
            hint.textContent = "提交失败：" + (res.j.reason || res.code);
            bar.querySelectorAll("button").forEach(function (b) { b.disabled = false; });
            ta.disabled = false;
          }
        }).catch(function () { hint.textContent = "网络请求失败，确认状态未知；请检查连接。"; bar.querySelectorAll("button").forEach(function (b) { b.disabled = false; }); ta.disabled = false; });
      }
      bar.querySelector(".ok-btn").onclick = function () {
        send("approve", ta.value);
        dec.textContent = "已提交：建。";
      };
      var rev = bar.querySelector(".rev-btn");
      if (rev) rev.onclick = function () {
        send("revise", ta.value);
        dec.textContent = "已提交批注，重规划中…";
      };
      bar.querySelector(".no-btn").onclick = function () {
        send("abort", "");
        dec.textContent = "已提交：不建。树保持不变。";
      };
      card.appendChild(bar);
    } else {
      var note = document.createElement("div");
      note.className = "confirm-decision";
      note.textContent = confirmOpts === "confirmed" ? "已确认（建）" : "—";
      card.appendChild(note);
    }
    host.appendChild(card);
  }

  // ------------------------------------------------------------------ turn
  function setTurnUi() {
    // one running turn == 开始规划 locked, ⏹ 取消 armed; the inverse when
    // no turn is active.  swBusyRemote covers a turn in flight that THIS
    // tab is not streaming (another tab, or one that outlived its stream):
    // it locks 开始规划 but still arms ⏹ 取消, so the user can break out
    // of "SolidWorks 忙" instead of being stuck.  Called from
    // attachStream / closeTurn / the 409 notice / the status poll.
    var locked = !!activeTurn || swBusyRemote || starting || loadingSession || creatingSession;
    $("btn-send").disabled = locked;
    $("btn-new-sess").disabled = locked;
    $("quick-solve").disabled = locked;
    $("btn-cancel").disabled = !(activeTurn || swBusyRemote);
    $("session-list").setAttribute("aria-disabled", String(locked));
  }

  // the cancel button: POST /api/sw/stop cancels the running task
  // (cooperative: it ends at the next await point), which streams
  // sw.fail(reason=已取消) + sw.finished(status=cancelled) and re-arms
  // 开始规划.  Without a local activeTurn it still arms on a 409 (the
  // turn may be running in another tab): the server cancels whatever is
  // sw_current, so the button POSTs turn_id only when it knows it.
  var cancelPending = false;
  $("btn-cancel").onclick = function () {
    if (cancelPending) return;
    cancelPending = true;
    addAgentMsg("<div class='note-line'>正在取消…</div>");
    var killedId = activeTurn ? activeTurn.id : null;
    api("/api/sw/stop", killedId ? {turn_id: killedId} : {}, true)
      .then(function (res) {
        cancelPending = false;
        if (res.code < 400 && res.j.cancelled) {
          // the cancelled turn's own sw.finished closes it and re-arms
          // 开始规划 (this tab).  A task that cannot be signalled gets
          // swept by the safety net below.
          if (killedId) {
            setTimeout(function () {
              if (activeTurn && activeTurn.id === killedId) { pollSw(); showNetworkError("仍在等待取消确认，请勿重复提交。事件流将继续接收结束状态。"); }
            }, 15000);
          }
          return;
        }
        addAgentMsg("<div class='note-line'>没有可取消的轮次（可能刚结束），" +
                    "点「开始规划」重试。</div>");
        setTurnUi();
      }).catch(function () { cancelPending = false; showNetworkError("停止请求失败，当前任务状态未知，请检查本地服务。"); });
  };

  function startTurn(sentence) {
    if (!currentSid || activeTurn || starting || loadingSession || swBusyRemote) return;
    starting = true; setTurnUi();
    addUserMsg(sentence);
    var bubble = addAgentMsg("<span class='dim'>正在规划…</span>");
    api("/api/sw/turn", {session: currentSid, sentence: sentence,
                         thinking: thinkingOn, solve: solveOn,
                         elem_type: elemType, study: studyOn}, true)
      .then(function (res) {
        if (res.code === 409) {
          // something IS running (maybe the user's other tab, maybe a
          // turn that outlived this one's 开始规划 disable) -- point at
          // the cancel button instead of a dead end.
          swBusyRemote = true;
          bubble.innerHTML =
            "<div class='note-line'>SolidWorks 忙：上一条还没结束。" +
            "点「⏹ 取消」结束它，再重新输入。</div>";
          setTurnUi();
          return;
        }
        if (!res.j.turn_id) {
          bubble.textContent = res.j.error || ("HTTP " + res.code);
          return;
        }
        attachStream(res.j.turn_id, bubble);
      }).catch(function () {
        bubble.textContent = "发送结果未知。请检查服务状态，确认上一轮没有运行后再发送。";
        swBusyRemote = true;
        pollSw();
      }).finally(function () { starting = false; setTurnUi(); });
  }

  function attachStream(turnId, bubble) {
    bubble.innerHTML = "<div class='who'>建模台</div>" +
      "<div class='progress dim'>正在规划…</div>";
    var es = new EventSource("/api/sw/events?turn_id=" + turnId);
    activeTurn = {id: turnId, es: es, bubble: bubble, card: null, confirm: null, lastSeq: 0,
                  prog: {text: "正在规划…", since: Date.now(), timer: null}};
    startProgTick(activeTurn);
    swBusyRemote = false;   // this tab now owns the turn it streams
    setTurnUi();

    es.onmessage = function (msg) {
      var ev;
      try { ev = JSON.parse(msg.data); } catch (e) { return; }
      var t = activeTurn;
      if (!t || t.id !== turnId || ev.run_id !== turnId) return;
      if (typeof ev.seq === "number" && ev.seq <= t.lastSeq) return;
      if (typeof ev.seq === "number") t.lastSeq = ev.seq;
      onEvent(ev);
    };
    es.onopen = function () {
      var t = activeTurn; if (t && t.id === turnId && t.connectionNote) { t.connectionNote.remove(); t.connectionNote = null; }
    };
    es.onerror = function () {
      var t = activeTurn;
      if (!t || t.id !== turnId || t.connectionNote) return;
      var n = document.createElement("div"); n.className = "note-line";
      n.textContent = "事件连接中断，正在自动重连；不会重新发送任务。";
      t.bubble.appendChild(n); t.connectionNote = n;
    };
  }

  // ---------------------------------------------------------- progress line
  // ONE line, replaced in place.  The text comes from sw.progress (server) or
  // from the local phase labels; the seconds tick locally at 1 Hz so the line
  // keeps moving while the server sits inside a single long SolidWorks call
  // (a 36-hole replay is 30+ s of one silent await).
  function progEl(b) {
    var el = b.querySelector(".progress");
    if (!el) {
      el = document.createElement("div");
      el.className = "progress dim";
      b.appendChild(el);
    }
    return el;
  }
  function paintProg(t) {
    if (!t || !t.prog) return;
    var el = progEl(t.bubble);
    var secs = Math.max(0, Math.round((Date.now() - t.prog.since) / 1000));
    el.innerHTML = "<span class='prog-spin'>⏳</span>" +
      escapeHtml(t.prog.text || "") +
      " <span class='prog-secs'>" + secs + "s</span>";
    // THE 1 Hz site (2026-11-12 night): this used to jump to the bottom every
    // second, which is what made reading history impossible mid-turn.  It now
    // respects the reader's position like every other insertion.
    maybeStick();
  }
  function setProg(t, text, resetClock) {
    if (!t) return;
    if (!t.prog) t.prog = {text: "", since: Date.now(), timer: null};
    t.prog.text = text;
    if (resetClock) t.prog.since = Date.now();
    paintProg(t);
  }
  function startProgTick(t) {
    if (!t || !t.prog) return;
    if (t.prog.timer) clearInterval(t.prog.timer);
    t.prog.timer = setInterval(function () {
      if (!activeTurn || activeTurn !== t) {
        clearInterval(t.prog.timer);
        t.prog.timer = null;
        return;
      }
      paintProg(t);
    }, 1000);
  }
  function stopProg(t, remove) {
    if (!t) return;
    if (t.prog && t.prog.timer) { clearInterval(t.prog.timer); t.prog.timer = null; }
    if (t.prog) t.prog.text = "";
    if (remove) {
      var el = t.bubble.querySelector(".progress");
      if (el) el.remove();
    }
  }
  function escapeHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  // One line of measured numbers, the same shape the CLI report uses.  Every
  // value comes from the stage's own evidence; a missing one prints as "—"
  // rather than as a zero, because a zero stress is a real result and
  // "not measured" is not.
  // The convergence chart, hand-rolled: no library, no CDN, and no canvas --
  // an inline <svg> string that inherits the page's own colours.
  //
  // x is the MEASURED element count on a log axis, because a fixed order is a
  // straight line in log h.  y is max |U|: on a clamped face the Mises peak is
  // a singularity and climbs with every refinement (measured 2026-12-03:
  // 12.83 -> 13.21 -> 15.36 MPa over three levels) while the displacement
  // converges (5.78968e-4 -> 5.83764e-4 -> 5.87629e-4).  Plotting stress would
  // draw a curve that looks divergent on a correct part and teach the reader to
  // distrust every chart.
  function convChart(levels, judge) {
    levels = (levels || []).filter(function (l) {
      return l && l.ok && l.elements && l.measured &&
             l.measured.max_u_mm != null;
    });
    if (!levels.length) return "";
    levels = levels.slice().sort(function (a, b) {
      return a.elements - b.elements;
    });
    var W = 360, H = 190, L = 46, R = 12, T = 14, B = 34;
    var xs = levels.map(function (l) { return Math.log(l.elements); });
    var ys = levels.map(function (l) { return l.measured.max_u_mm; });
    var x0 = Math.min.apply(null, xs), x1 = Math.max.apply(null, xs);
    var y0 = Math.min.apply(null, ys), y1 = Math.max.apply(null, ys);
    if (x1 - x0 < 1e-9) { x0 -= 0.5; x1 += 0.5; }
    if (y1 - y0 < 1e-12) { y0 = y0 * 0.999; y1 = y1 * 1.001; }
    function px(v) { return L + (W - L - R) * ((v - x0) / (x1 - x0)); }
    function py(v) { return T + (H - T - B) * (1 - (v - y0) / (y1 - y0)); }

    function fmtEl(n) {
      return n >= 1000 ? (n / 1000).toFixed(n >= 10000 ? 0 : 1) + "k"
                       : String(Math.round(n));
    }
    var parts = [];
    parts.push("<svg viewBox='0 0 " + W + " " + H + "' width='100%' " +
               "role='img' aria-label='网格收敛曲线：单元数 对 最大位移'>");
    parts.push("<rect x='" + L + "' y='" + T + "' width='" + (W - L - R) +
               "' height='" + (H - T - B) + "' fill='none' " +
               "stroke='var(--border-soft)'/>");
    for (var i = 0; i <= 3; i++) {
      var yy = T + (H - T - B) * i / 3.0;
      parts.push("<line x1='" + L + "' y1='" + yy + "' x2='" + (W - R) +
                 "' y2='" + yy + "' stroke='var(--border-soft)' " +
                 "stroke-dasharray='2 3'/>");
    }
    var pts = [];
    levels.forEach(function (l) {
      var cxp = px(Math.log(l.elements)), cyp = py(l.measured.max_u_mm);
      pts.push(cxp.toFixed(1) + "," + cyp.toFixed(1));
    });
    parts.push("<polyline points='" + pts.join(" ") + "' fill='none' " +
               "stroke='var(--accent)' stroke-width='2'/>");
    levels.forEach(function (l) {
      var cxp = px(Math.log(l.elements)), cyp = py(l.measured.max_u_mm);
      parts.push("<circle cx='" + cxp.toFixed(1) + "' cy='" + cyp.toFixed(1) +
                 "' r='3.4' fill='var(--card)' stroke='var(--accent)' " +
                 "stroke-width='2'><title>" + fmtEl(l.elements) +
                 " 单元 · " + Number(l.measured.max_u_mm).toExponential(3) +
                 " mm</title></circle>");
      parts.push("<text x='" + cxp.toFixed(1) + "' y='" + (H - B + 15) +
                 "' fill='var(--dim)' font-size='10' text-anchor='middle'>" +
                 fmtEl(l.elements) + "</text>");
    });
    parts.push("<text x='" + (L - 6) + "' y='" + (T + 4) + "' fill='var(--dim)' " +
               "font-size='10' text-anchor='end'>" +
               y1.toExponential(2) + "</text>");
    parts.push("<text x='" + (L - 6) + "' y='" + (H - B) + "' fill='var(--dim)' " +
               "font-size='10' text-anchor='end'>" +
               y0.toExponential(2) + "</text>");
    parts.push("<text x='" + (W - R) + "' y='" + (H - 4) + "' fill='var(--dim)' " +
               "font-size='10' text-anchor='end'>单元数 →</text>");
    parts.push("</svg>");
    var verdict = (judge || {}).verdict;
    var order = (judge || {}).order;
    var note = (judge || {}).note;
    var VERDICT_CN = {PASS: "收敛通过", HARD_FAIL: "不收敛",
                      NOT_ENOUGH: "判据不足", SUSPECT: "可疑"};
    var line = "最大位移 " + ys.length + " 档";
    if (order != null) line += " · 收敛阶 p=" + Number(order).toFixed(2);
    line += verdict ? (" · 判定 " + (VERDICT_CN[verdict] || verdict) +
                       "（" + verdict + "）")
                    : " · 只出数，未判定";
    if (note) line += "（" + note + "）";
    var html = parts.join("") +
      "<div class='dim small'>" + escapeHtml(line) + "</div>";
    // The judge already explains itself in Chinese (which number it judged,
    // what the stress series did, and why an order was refused).  Printing that
    // under the chart is the difference between "NOT_ENOUGH" as a verdict and
    // NOT_ENOUGH as an explanation.  Escaped, one line each.
    var lines = (judge && judge.lines) || [];
    if (lines.length) {
      html += "<div class='dim small'>" +
        lines.map(function (s) { return escapeHtml(s); }).join("<br>") +
        "</div>";
    }
    return html;
  }

  function solveLine(m, ev) {
    m = m || {};
    ev = ev || {};
    function f(v, d) {
      return (v == null || v === "") ? "—" : Number(v).toFixed(d);
    }
    var parts = [
      "求解完成：max Mises " + f(m.max_mises_mpa, 2) + " MPa",
      "位移 " + f(m.max_u_mm, 5) + " mm",
      "单元 " + (m.elements == null ? "—" : Math.round(m.elements)),
      m.load ? ("全局合反力 [" + (m.reaction_vector_n || []).map(function(x) { return f(x, 2); }).join(", ") + "] N") : ("沿固定面→受载面的反力分量 " + f(m.reaction_projected_n != null ? m.reaction_projected_n : m.rf_z_sum_n, 1) + " N")
    ];
    if (m.max_mises_away_mpa != null) {
      parts.push("远离固定面 10% 以上 " + f(m.max_mises_away_mpa, 2) + " MPa");
    }
    // The family is READ OFF THE RESULT, never written here: the footnote used
    // to say "一阶四面体 C3D4 单档" unconditionally, which became a lie the
    // moment the page offered four families (2026-12-03).
    var fam = ev.family_label || ev.elem_type || "";
    var nlev = (ev.levels && ev.levels.length) || 1;
    var tail = fam ? (fam + (ev.elem_type ? " " + ev.elem_type : "")) : "单元族未记录";
    tail += nlev > 1 ? (" · " + nlev + " 档") : " · 单档";
    var spec = ev.spec;
    var convention = spec && spec.load ? ("全约束 " + JSON.stringify(spec.fixed_region) + "；" + (spec.load.kind === "concentrated_force" ? "顶点集中力" : spec.load.kind === "reference_force" ? "参考点耦合力（" + spec.loaded_region.coupling + "）" : "均布合力") + " [" + spec.load.force_n.join(", ") + "] N；峰值应力可能奇异") : spec ? (spec.fixed_face + " 全约束，" + spec.loaded_face + " 均布压强 " + spec.pressure_mpa + " MPa") : "历史结果：未保存完整工况参数";
    return escapeHtml(parts.join(" · ")) +
      "<div class='dim small'>" + escapeHtml(convention + "；" + tail) + "。数值校验不等于工程强度认证。</div>";
  }

  // A solve result, live or replayed -- ONE renderer for both, so a reloaded
  // turn cannot drift from the one that just ran.  `payload` is either the
  // sw.solve.done fields or the `solve` block of a history turn (same keys).
  function solveBlock(payload) {
    payload = payload || {};
    if (payload.rc != null && payload.rc !== 0) {
      return "<div class='fail-line'>求解未完成：" +
        (payload.family_label || payload.elem_type
          ? "（" + escapeHtml(payload.family_label || payload.elem_type) + "）"
          : "") +
        escapeHtml(payload.reason || "未知原因") +
        (payload.measured && payload.measured.max_mises_mpa != null
          ? "（已量到 max Mises " +
            Number(payload.measured.max_mises_mpa).toFixed(2) +
            " MPa，但没过闸门）" : "") + "</div>";
    }
    var m = payload.measured || {};
    function metric(label, value, digits, unit) {
      var v = value == null || !Number.isFinite(Number(value)) ? "—" : Number(value).toLocaleString("en-US", {maximumFractionDigits:digits});
      return "<div class='metric'><span>" + label + "</span><strong>" + v + "</strong><span>" + unit + "</span></div>";
    }
    var html = "<div class='result-card'><h3>仿真结果</h3><div class='metric-grid'>" +
      metric("最大 Mises 应力",m.max_mises_mpa,3,"MPa") + metric("最大位移",m.max_u_mm,7,"mm") + metric("单元数",m.elements,0,"个") +
      "</div><div class='result-line'>" + solveLine(m, payload) + "</div></div>";
    if (payload.study && payload.levels && payload.levels.length > 1) {
      html += "<div>" + convChart(payload.levels, payload.judge) + "</div>";
    }
    return html;
  }

  function describe(v) {
    if (v === undefined || v === null) return "—";
    if (typeof v === "boolean") return v ? "是 (true)" : "否 (false)";
    if (Array.isArray(v)) {
      if (!v.length) return "无";
      if (v.every(function(x) { return x == null || typeof x !== "object"; })) return "[" + v.join(", ") + "]";
      return v.map(describe).join("\n────────\n");
    }
    if (typeof v === "object") {
      var keys = {name:"名称", E_mpa:"弹性模量 (MPa)", nu:"泊松比", rho_t_mm3:"密度 (tonne/mm³)", kind:"类型", force_n:"合力 (N)", face:"面", point_mm:"坐标 (mm)", radius_mm:"半径 (mm)", index:"索引", area_mm2:"面积 (mm²)", point_on_mm:"面/点坐标 (mm)", actual_point_mm:"实际坐标 (mm)", coupling:"耦合", surface:"耦合面", reference_point:"参考点"};
      return Object.keys(v).map(function(k) { var value = v[k]; return (keys[k] || k) + ": " + (value && typeof value === "object" && !Array.isArray(value) ? "\n" : "") + describe(value); }).join("\n");
    }
    return String(v);
  }
  function approvalDetails(ev) {
    var d = ev.selection || ev.spec || {}, grid = document.createElement("div");
    grid.className = "spec-grid";
    var fields = ev.selection ? [ ["固定选区", d.fixed_selection], ["加载选区", d.loaded_selection], ["载荷", d.load], ["实际参考点", d.reference_point], ["耦合", d.coupling], ["实际包围盒 (mm)", d.bbox_mm], ["实际体积 (mm³)",d.volume_mm3], ["选区容差 (mm)",d.selection_tolerance_mm], ["面合力牵引 (MPa)",d.traction_mpa], ["边界条件回退",d.bc_fallback], ["几何提醒",d.feature_note] ] : [ ["分析类型", d.analysis], ["单位制",d.unit_system], ["材料",d.material], ["网格尺寸 (mm)",d.seed_mm], ["单元类型",d.elem_type], ["网格收敛研究",d.study], ["固定区域",d.fixed_region || d.fixed_face], ["加载区域",d.loaded_region || d.loaded_face], ["载荷",d.load || (d.pressure_mpa != null ? d.pressure_mpa + " MPa（压力）" : null)], ["默认建议字段",d.defaults] ];
    fields.forEach(function(item) { if (item[1] == null) return; var cell=document.createElement("div");cell.className="spec-item"; var k=document.createElement("span");k.textContent=item[0];var v=document.createElement("strong");v.textContent=describe(item[1]);cell.append(k,v);grid.appendChild(cell); });
    return grid;
  }
  function onEvent(ev) {
    var t = activeTurn;
    if (!t || t.id !== ev.run_id) return;
    var b = t.bubble;

    function setBody(html) {
      b.querySelectorAll(":scope > :not(.who)").forEach(function (n) {
        n.remove();
      });
      b.insertAdjacentHTML("beforeend", html);
    }
    function addLine(cls, html) {
      b.insertAdjacentHTML("beforeend",
        "<div class='" + cls + "'>" + html + "</div>");
      maybeStick();
    }

    switch (ev.type) {
      case "sw.plan.start":
        // the thinking flag rides the turn: say which path this one took.
        // Not "high" -- measured twice, this gateway has no effort gear
        // (runs/thinking_repeat.log: within-gear spread 249 vs between-gear
        // 204 = noise).  ON means the reasoning channel is open with an
        // 8000-token answer budget; that is what makes it slower.
        var tk = ev.thinking === false ? "快速直答" : "思考已开";
        setBody("<div class='dim'>正在规划（第 " + ev.turn +
          " 轮，" + tk + "）…</div>");
        setProg(t, "正在规划（第 " + (ev.turn || 1) +
          " 轮，" + tk + "）：模型在读手册和步骤表", true);
        break;

      case "sw.progress":
        // every wait names itself: planning / replan after an annotation /
        // replay step k of n / measuring / merging / exporting
        if (ev.phase === "replay" || ev.phase === "open") {
          setProg(t, ev.text || "正在建模", true);
        } else {
          setProg(t, ev.text || "正在建模", false);
        }
        break;

      case "sw.plan":
        if (ev.intent === "clarify" || ev.intent === "gap" || ev.intent === "chat") {
          // no card waits on these -- the turn ends with sw.done carrying text
          t.planDead = ev;
          break;
        }
        t.card = ev;
        t.confirm = null;
        renderCard(ensureHost(b), ev, null);
        break;

      case "sw.confirm":
        t.confirm = ev;
        t.card = ev;   // the confirm carries the card it waits on
        renderCard(ensureHost(b), ev, ev);
        break;

      case "sw.confirmed":
        if (t.confirm) { t.confirm.options = null; t.confirm.decided = true; }
        addLine("result-line", "已确认：" + escapeHtml(ev.comment || "直接建"));
        break;

      case "sw.note":
        addLine("note-line", "✎ " + escapeHtml(ev.message));
        if (ev.card && t.confirm) {
          // the note comes with the card re-armed -- re-render so the buttons
          // are live again after a failed empty revise
          t.confirm.annotation = ev.message;
          renderCard(ensureHost(b), t.confirm, t.confirm);
        }
        break;

      case "sw.new_session":
        addLine("note-line", "已新建会话 " + ev.new_session +
          "（" + (ev.title || "") + "）");
        break;

      case "sw.build.start":
        t.confirm = null;
        if (t.card) renderCard(ensureHost(b), t.card, "confirmed");
        var fmode = ev.file_mode || "current";
        var nun = (ev.n_steps != null) ? ev.n_steps : ev.n_features;
        addLine("dim small",
          "正在建模（第 " + ev.turn + " 轮，" + nun + " 步）· 文件：" +
          (fmode === "new_session" ? "新建会话" :
           fmode === "save_as" ? "另存 STEP" :
           fmode === "import_step" ? "导入 STEP（量测基线，不新增特征）" : "当前文件 part.step"));
        setProg(t, "正在打开 SolidWorks（" + nun + " 步要重放）", true);
        break;

      case "sw.measure":
        stopProg(t, true);
        // A gate WARNING must not be printed as a plain pass and then
        // contradicted below it -- the turn DID pass, but saying it plainly
        // and then contradicting it is how a person learns to ignore the
        // notes.  So the pass word, the reminder marker and the reminder text
        // share ONE line:
        //   ready + no warnings   ->  通过闸门              (+ 交接闸门通过)
        //   ready + warnings      ->  通过闸门（有提醒）· ⚠ 注意：…
        //   not ready             ->  STEP 交接尚未通过，不能提交 Abaqus
        //   unknown (abaqus_ready absent) -> measurement only, no inference
        // (Restored 2026-12-17: the stage-6 redesign had split the two.)
        var warns = (ev.warnings && ev.warnings.length) ? ev.warnings : [];
        var meas = "测量：" + escapeHtml(String(ev.bodies)) + " 实体 · " +
          Math.round(ev.volume_mm3).toLocaleString() + " mm³";
        var note = warns.length ?
          " · ⚠ 注意：" + warns.map(escapeHtml).join("；") : "";
        if (ev.abaqus_ready === true) {
          if (warns.length) {
            // one warned line; NO plain success line after it, because that
            // would re-state as a clean pass what the reminder just qualified
            addLine("warn", meas + " · 通过闸门（有提醒）" + note);
          } else {
            addLine("dim small", meas + " · 通过闸门");
            addLine("dim", "STEP 交接闸门通过 · 可用于 Abaqus");
          }
        } else if (ev.abaqus_ready === false) {
          // never a success word here, whatever the warnings say
          addLine("warn",
            meas + " · STEP 交接尚未通过，不能提交 Abaqus" + note);
        } else {
          // absent/unknown: report what was measured, infer nothing
          addLine(warns.length ? "warn" : "dim small", meas + note);
        }
        break;

      case "sw.fail":
        stopProg(t, true);
        if (!t.confirm && t.card) {
          // the plan itself was refused before a card ever went live
          var pf = b.querySelector(".progress");
          if (pf) pf.remove();
          renderCard(ensureHost(b), t.card, "refused");
        }
        addLine("fail-line", "失败（" + escapeHtml(ev.where) + "）：" + escapeHtml(ev.reason));
        // a build failure carries the raw log (evidence) and a Chinese
        // explanation line: the red block must show BOTH, not just the
        // status word.
        if (ev.explain) {
          addLine("fail-explain", "解释：" + escapeHtml(ev.explain));
        }
        if (ev.evidence) {
          var evtxt = JSON.stringify(ev.evidence, null, 1);
          var log = document.createElement("pre");
          log.className = "raw-log";
          log.textContent = evtxt;
          var wrap = document.createElement("div");
          wrap.className = "fail-block";
          wrap.appendChild(document.createElement("div"));
          wrap.querySelector("div").className = "dim small";
          wrap.querySelector("div").textContent = "原始报错日志（evidence）";
          wrap.appendChild(log);
          b.appendChild(wrap);
        }
        maybeStick();
        break;

      case "sw.done":
        if (ev.status === "built") {
          addLine("result-line",
            "建成（第 " + ev.turn + " 轮）：体积 " +
            ((b.__vol != null) ? Math.round(b.__vol).toLocaleString() + " mm³" : "") +
            "；当前文件已覆盖 part.step 并自动在 SolidWorks 中打开。" +
            (ev.new_session ? " 新会话 " + ev.new_session + " 已成为当前会话。" : ""));
          if (ev.new_session) currentSid = ev.new_session;
          if (timingText(ev.timing)) {
            addLine("dim small timing-line", escapeHtml(timingText(ev.timing)));
          }
        } else if (ev.status === "imported") {
          addLine("result-line",
            "已导入（第 " + ev.turn + " 轮）：" + (ev.import_from || "STEP 文件") +
            " · 体积 " +
            ((ev.measured && ev.measured.volume_mm3 != null)
             ? Math.round(ev.measured.volume_mm3).toLocaleString() + " mm³" : "") +
            " · 实体 " + ((ev.measured && ev.measured.bodies != null) ? ev.measured.bodies : "") +
            "，已量测为基线；下一句可以在此基础上继续建模。" +
            (ev.new_session ? " 新会话 " + ev.new_session + " 已成为当前会话。" : ""));
          if (ev.new_session) currentSid = ev.new_session;
          if (timingText(ev.timing)) {
            addLine("dim small timing-line", escapeHtml(timingText(ev.timing)));
          }
        } else if (ev.status === "aborted") {
          addLine("note-line", "已取消，树保持不变。" + (ev.say || ""));
        } else if (ev.status === "save_as") {
          addLine("result-line", "已另存 " + (ev.file ? ev.file.split("/").pop() : "") +
            "（" + (ev.say || "") + "）");
        } else if (ev.status === "clarify" || ev.status === "gap" || ev.status === "chat") {
          var pc = b.querySelector(".progress");
          if (pc) pc.remove();
          addLine("", "<div class='dim'>" + (ev.status === "chat" ? "" : "（未建模）") + "</div>");
          // The answer text follows the bubble's own width -- the old
          // maxWidth:640 box let long answers escape the task frame.
          var pre = document.createElement("pre");
          pre.className = "card-text";
          pre.textContent = ev.card || ev.say || "";
          b.appendChild(pre);
        }
        break;

      case "sw.solve.confirm": {
        b.querySelectorAll(".approval-actions button").forEach(function(el){el.disabled=true;});
        t.solveToken = ev.token;
        stopProg(t, true);
        var box = document.createElement("div");
        box.className = "card approval-card";
        var kicker = document.createElement("div"); kicker.className = "approval-kicker"; kicker.textContent = ev.selection ? "03 / 实际选区 · 待授权" : "02 / 仿真工况 · 待授权"; box.appendChild(kicker);
        var heading = document.createElement("h3"); heading.className = "approval-title";
        heading.textContent = ev.selection ? "确认 Abaqus 实际选区 · 提交作业前" : "确认仿真工况 · N / mm / MPa / tonne";
        box.appendChild(heading);
        box.appendChild(approvalDetails(ev));
        var raw = document.createElement("details"); raw.className = "approval-raw";
        var summary = document.createElement("summary"); summary.textContent = "查看完整原始参数 (JSON)";
        var details = document.createElement("pre"); details.textContent = JSON.stringify(ev.selection || ev.spec, null, 2);
        raw.append(summary, details); box.appendChild(raw);
        var warning = document.createElement("p");
        warning.className = "hint";
        warning.textContent = ev.selection ? "核对 Abaqus 中的面/顶点索引、坐标及面积。参考点加载还需核对实际参考点位置、耦合面和耦合类型。孔壁/圆柱壁只进行局部曲率核查，不能自动证明整面类型；确认后才提交作业。" : "defaults 中的字段为默认建议，并非用户指定值。通用材料为示例参数，非牌号认证数据。确认后才开始 Abaqus 准备；还需确认实际选区（网格研究逐档确认）。";
        box.appendChild(warning);
        var bar = document.createElement("div");
        bar.className = "approval-actions";
        [ ["approve", ev.selection ? "确认选区并提交" : "授权求解"], ["abort", "取消求解"] ].forEach(function (item) {
          var btn = document.createElement("button");
          btn.textContent = item[1];
          btn.className = item[0] === "approve" ? "primary" : "danger";
          btn.onclick = function () {
            if (btn.disabled || !activeTurn || activeTurn.id !== ev.run_id || activeTurn.solveToken !== ev.token) return;
            Array.from(bar.children).forEach(function (x) { x.disabled = true; });
            api("/api/sw/confirm", {token: ev.token, decision: item[0]}, true).then(function (res) {
              if (res.code >= 400) {
                warning.textContent = "提交失败：" + (res.j.reason || res.code);
                if (activeTurn && activeTurn.id === ev.run_id && activeTurn.solveToken === ev.token) Array.from(bar.children).forEach(function (x) { x.disabled = false; });
              } else { warning.textContent = "已提交：" + item[1]; }
            }).catch(function () {
              warning.textContent = "网络请求失败，请检查本地服务后重试。";
              if (activeTurn && activeTurn.id === ev.run_id && activeTurn.solveToken === ev.token) Array.from(bar.children).forEach(function (x) { x.disabled = false; });
            });
          };
          bar.appendChild(btn);
        });
        box.appendChild(bar);
        b.appendChild(box);
        maybeStick();
        break;
      }
      case "sw.solve.start":
        setProg(t, "求解：正在把 STEP 送进 Abaqus（导入 → " +
          (ev.family_label || "四面体") + " → 已确认工况 → 求解" +
          (ev.study ? "，共三档" : "") + "）", true);
        break;

      case "sw.solve.progress":
        setProg(t, "求解：" + (ev.text || ev.phase || ""));
        break;

      case "sw.solve.level":
        if (ev.text) setProg(t, "求解：" + ev.text);
        break;

      case "sw.solve.study":
        if (ev.text) setProg(t, "求解：" + ev.text);
        break;

      case "sw.solve.done":
        addLine("", solveBlock(ev));
        break;

      case "sw.solve.fail":
        t.solveFailed = true;
        // rc is the "this did not pass" flag solveBlock reads; a fail event
        // that arrived without one still renders as a failure.
        var failEv = {rc: ev.rc || 1, reason: ev.reason,
                      measured: ev.measured, study: ev.study,
                      levels: ev.levels, judge: ev.judge,
                      elem_type: ev.elem_type, family_label: ev.family_label};
        addLine("", solveBlock(failEv));
        break;

      case "sw.finished":
        b.querySelectorAll(".confirm-bar button,.approval-actions button,.confirm-bar textarea").forEach(function(el){el.disabled=true;});
        stopProg(t, true);
        // status colors (2026-11-12 spec): success = green, error = red,
        // the neutral outcomes (取消/未建模) stay gray.  A red line ALWAYS
        // follows the fail-line and its raw log + 解释 (sw.fail above).
        var cls = t.solveFailed ? "fail-line" : ev.status === "built" || ev.status === "done"
          ? "result-line" :
          (ev.status === "error" || ev.status === "cad_failed" ||
           ev.status === "refused")
          ? "fail-line" : "note-line";
        addLine(cls, (t.solveFailed ? "结束：仿真未通过（几何可能已保存）" : "结束：" + escapeHtml(ev.status)) +
          (ev.reason ? "（" + escapeHtml(ev.reason) + "）" : ""));
        closeTurn();
        break;
    }

    if (ev.type === "sw.measure") b.__vol = ev.volume_mm3;
    maybeStick();
  }

  function closeTurn() {
    if (activeTurn) {
      if (activeTurn.prog && activeTurn.prog.timer) {
        clearInterval(activeTurn.prog.timer);
      }
      try { activeTurn.es.close(); } catch (e) {}
      activeTurn = null;
    }
    setTurnUi();
    refreshSessions();
    refreshGallery();
    // 2026-11-12 night: the finished turn STAYS on screen.  This used to call
    // loadSession(currentSid), which emptied #chat and re-drew the whole
    // transcript from a one-line-per-turn banner -- so the card, the code and
    // the measurements the person had just signed were wiped the instant the
    // turn reported "finished".  That was the "每步建完就折叠" complaint.
    // The live DOM is now the record: only the side panels refresh.
    refreshPanelsFor(currentSid);
    keepLiveTurn();
  }

  // Remember that the LIVE transcript on screen is ahead of (or equal to) what
  // a fresh loadSession() would rebuild.  After a turn completes we do NOT
  // rebuild it -- but a later session switch / page reload must.
  function keepLiveTurn() {
    liveDirty = true;
    maybeStick();
  }
  // Refresh the right-hand panels (tree, numbers, per-turn list) for the
  // session without touching #chat.
  function refreshPanelsFor(sid) {
    if (!sid) return;
    api("/api/sw/session/" + sid).then(function (res) {
      var s = res.j;
      if (!s || s.error || sid !== currentSid) return;
      renderTree(s);
      $("part-svg").innerHTML = s.svg || "";
      var lm = s.last_measured || {};
      $("measure-line").textContent =
        (lm.volume_mm3 != null) ?
          "体积 " + Math.round(lm.volume_mm3).toLocaleString() + " mm³ · " +
          lm.bodies + " 实体" : "还没有测量数据";
      var tl = $("turn-list");
      tl.innerHTML = "";
      (s.turns || []).forEach(function (t) {
        var li = document.createElement("li");
        li.innerHTML = "<div>" + t.n + ". " + (t.status || "?") + "</div>" +
          "<div class='meta'></div>";
        li.querySelector(".meta").textContent = t.user || "";
        li.onclick = function () { jumpToTurn(t.n); };
        tl.appendChild(li);
      });
      var head = $("chat-head");
      if (head) head.textContent = (s.title || s.id) + " · 第 " + s.turn + " 轮";
      $("sess-title").textContent = s.title || s.id;
    });
  }

  // ---------------------------------------------------------------- input
  $("btn-send").onclick = function () {
    var s = $("sentence").value.trim();
    if (!s || $("btn-send").disabled) return;
    function go() { $("sentence").value = ""; growSentence(); startTurn(s); }
    if (currentSid) { go(); return; }
    createSession().then(function(sid) {
      if (!sid) return;
      currentSid = sid;
      $("chat-head").textContent = "新任务";
      $("sess-title").textContent = "新任务";
      refreshSessions(); go();
    });
  };
  // Enter sends, Shift+Enter inserts a newline (2026-11-23, the user's ask --
  // "参考 gpt 网页端").  Two details that matter in practice:
  //   * IME (Chinese input) fires Enter with isComposing / keyCode 229 while
  //     the candidate window is open.  Sending there would eat the sentence
  //     mid-typing, so a composing Enter is left entirely alone.
  //   * the textarea grows with the text up to its CSS max-height, then
  //     scrolls; without this a long multi-line sentence is one hidden line.
  $("sentence").addEventListener("keydown", function (e) {
    if (e.key !== "Enter") return;
    if (e.shiftKey) return;                       // newline, let the browser do it
    if (e.isComposing || e.keyCode === 229) return;  // IME candidate window
    e.preventDefault();
    $("btn-send").onclick();
  });
  function growSentence() {
    var t = $("sentence");
    if (!t) return;
    t.style.height = "auto";
    t.style.height = Math.min(t.scrollHeight, 160) + "px";
  }
  $("sentence").addEventListener("input", growSentence);
  growSentence();

  // ------------------------------------------------------- model settings
  // 2026-11-23: one ⚙ button opens 模型设置 (endpoint + model + key + the
  // thinking switch).  The saved values come from the server on boot so the
  // page SHOWS the endpoint in use; the key is never sent back -- `has_key`
  // only, and the field stays empty meaning "keep the saved one".
  function paintModel() {
    var st = $("mm-status");
    if (!st) return;
    if (modelSaved.has_key && !$("mm-key").value) {
      $("mm-key").placeholder = "已保存（留空 = 不修改）";
    }
    if (modelSaved.base_url && !$("mm-base").value) {
      $("mm-base").placeholder = modelSaved.base_url;
    }
    if (modelSaved.model && !$("mm-model").value) {
      $("mm-model").placeholder = modelSaved.model;
    }
  }
  function loadModelSettings() {
    return api("/api/sw/model").then(function (res) {
      modelSaved = res.j || {};
      try { paintModel(); } catch (e) {}
    }).catch(function () {});
  }
  function mmSay(html, kind) {
    var st = $("mm-status");
    if (!st) return;
    st.className = "mm-status " + (kind || "");
    st.innerHTML = html;
  }
  var menu = $("model-menu");
  function toggleMenu(show) {
    if (!menu) return;
    var next = (show === undefined) ? menu.hasAttribute("hidden") : !!show;
    if (next) {
      menu.removeAttribute("hidden");
      loadModelSettings();
    } else {
      menu.setAttribute("hidden", "");
    }
  }
  if ($("btn-model")) {
    $("btn-model").addEventListener("click", function (e) {
      e.stopPropagation();
      toggleMenu();
    });
  }
  // clicking anywhere else closes it; clicking inside must not
  if (menu) {
    menu.addEventListener("click", function (e) { e.stopPropagation(); });
    document.addEventListener("click", function () { toggleMenu(false); });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") toggleMenu(false);
    });
  }
  if ($("mm-test")) {
    $("mm-test").addEventListener("click", function () {
      // Test the values IN THE BOXES without saving them: a wrong key must
      // never clobber a working one before the person sees the result.  An
      // empty field means "use what is saved/configured", which the server
      // resolves itself.
      var body = {};
      var b = $("mm-base").value.trim();
      var m = $("mm-model").value.trim();
      var k = $("mm-key").value.trim();
      if (b) body.base_url = b;
      if (m) body.model = m;
      if (k) body.api_key = k;
      mmSay("正在测试…", "");
      api("/api/sw/model/test", body, true).then(function (res) {
        var j = res.j || {};
        if (j.ok) {
          mmSay("连接正常 · " + escapeHtml(String(j.model || "")) +
                (j.answer ? "<br>回复：" + escapeHtml(j.answer) : ""), "ok");
        } else {
          mmSay("连接失败：" + escapeHtml(String(j.reason || "未知原因")), "bad");
        }
      }).catch(function (err) {
        mmSay("测试失败：" + escapeHtml(String(err)), "bad");
      });
    });
  }
  function saveModel(quiet) {
    var body = {};
    var b = $("mm-base").value.trim();
    var m = $("mm-model").value.trim();
    var k = $("mm-key").value.trim();
    if (b) body.base_url = b;
    if (m) body.model = m;
    if (k) body.api_key = k;
    if (!Object.keys(body).length) {
      if (!quiet) mmSay("没有改动（留空 = 沿用当前设置）", "");
      return Promise.resolve(false);
    }
    return api("/api/sw/model", body, true).then(function (res) {
      if (res.code !== 200 || res.j.error) {
        mmSay("保存失败：" + escapeHtml(String(res.j.error || res.code)), "bad");
        return false;
      }
      modelSaved = res.j;
      $("mm-key").value = "";
      try { paintModel(); } catch (e) {}
      if (!quiet) mmSay("已保存，下一句生效 · " + (res.j.model || ""), "ok");
      return true;
    });
  }
  if ($("mm-save")) {
    $("mm-save").addEventListener("click", function () {
      saveModel(false).catch(function (err) {
        mmSay("保存失败：" + escapeHtml(String(err)), "bad");
      });
    });
  }
  loadModelSettings();

  // The thinking switch: lit = the gateway's reasoning channel is open
  // (answers may take minutes on hard sentences); grey = the fast path.
  // Clicking mid-sentence is fine -- it applies to the NEXT 开始规划.
  //
  // Measured 2026-11-16 (user: the button renders but a click does NOTHING):
  // the label comes from model.html, the handler from this file -- so a
  // STALE CACHED model.js (from before the toggle existed) renders a button
  // with no handler at all.  Two defences, both needed:
  //   1. model.html loads both assets with ?v=... so a new build is fetched;
  //   2. the handler below flips state and repaints FIRST, then writes the
  //      transcript line inside try/catch -- if the chat pane is not ready
  //      (or addAgentMsg throws) the button has already changed, so the
  //      person always sees the toggle respond.
  function paintThink() {
    var b = $("btn-think");
    if (!b) return;
    b.className = "think " + (thinkingOn ? "on" : "off");
    b.setAttribute("aria-pressed", thinkingOn ? "true" : "false");
    b.textContent = thinkingOn ? "✦ 开" : "✦ 关";
    b.title = thinkingOn
      ? "思考已开：模型会先推理再作答（复杂件更准、更慢）。点一下关闭。"
      : "思考已关：快速直答（5-13 s 出卡）。点一下打开。";
    var send = $("btn-send");
    if (send) {
      send.title = thinkingOn ? "开始规划（思考已开，可能较慢）"
                              : "开始规划（快速直答）";
    }
    updateMode();
  }
  function onThinkClick(ev) {
    if (ev && ev.preventDefault) ev.preventDefault();
    thinkingOn = !thinkingOn;
    // (1) the button's own state first -- this must never be skipped
    try {
      paintThink();
    } catch (err) {
      // repainting the chip failing must not swallow the click either
      try { console.warn("paintThink failed:", err); } catch (e2) {}
    }
    // (2) the transcript line second, best-effort
    try {
      if (!$("welcome")) addAgentMsg("<div class='note-line'>思考已" +
        (thinkingOn ? "打开：下一条会让模型先推理再作答（更准、更慢）。"
                    : "关闭：下一条走快速直答（5-13 s 出卡）。") + "</div>");
    } catch (err) {
      try { console.warn("thinking note failed:", err); } catch (e2) {}
    }
  }
  var thinkBtn = $("btn-think");
  if (thinkBtn) {
    // addEventListener, not .onclick: nothing later in this file can
    // overwrite it, and a second binding cannot silently replace the first.
    thinkBtn.addEventListener("click", onThinkClick);
    paintThink();
  }

  // The solve switch (2026-12-03).  Same shape as the thinking chip, and the
  // same defence against a stale cached asset: repaint from state BEFORE
  // writing anything into the transcript.
  function paintSolve() {
    var b = $("btn-solve");
    if (!b) return;
    b.className = "think " + (solveOn ? "on" : "off");
    b.setAttribute("aria-pressed", solveOn ? "true" : "false");
    b.textContent = solveOn ? "▣ 求解·开" : "▣ 求解·关";
    b.title = solveOn
      ? "求解已开：建模后确认仿真工况，再启动 Abaqus。"
      : "求解已关：只建模，不进 Abaqus。点一下打开。";
    updateMode();
  }
  function onSolveClick(ev) {
    if (ev && ev.preventDefault) ev.preventDefault();
    solveOn = !solveOn;
    try {
      paintSolve();
    } catch (err) {
      try { console.warn("paintSolve failed:", err); } catch (e2) {}
    }
    try {
      if (!$("welcome")) addAgentMsg("<div class='note-line'>求解已" +
        (solveOn ? "打开：建模后提取材料、压力、固定与受载面及网格参数，确认工况后才启动 Abaqus。"
                 : "关闭：只交付建模结果。") + "</div>");
    } catch (err) {
      try { console.warn("solve note failed:", err); } catch (e2) {}
    }
  }
  var solveBtn = $("btn-solve");
  if (solveBtn) {
    solveBtn.addEventListener("click", onSolveClick);
    paintSolve();
  }

  // The element-family picker (2026-12-03).  One chip per family, the active
  // one lit exactly like the thinking/solve chips, so the page keeps one visual
  // language and one set of classes (`.think .on/.off`).
  function paintFamily() {
    var box = $("mm-family");
    if (!box) return;
    var kids = box.querySelectorAll("button");
    for (var i = 0; i < kids.length; i++) {
      var on = kids[i].getAttribute("data-fam") === elemType;
      kids[i].className = "think " + (on ? "on" : "off");
      kids[i].setAttribute("aria-pressed", on ? "true" : "false");
    }
    updateMode();
  }
  function onFamilyClick(ev) {
    var b = ev && ev.target ? ev.target : null;
    if (!b || !b.getAttribute) return;
    var fam = b.getAttribute("data-fam");
    if (!fam) return;
    elemType = fam;
    try { paintFamily(); } catch (err) { try { console.warn(err); } catch (e2) {} }
    var label = fam;
    for (var i = 0; i < ELEM_FAMILIES.length; i++) {
      if (ELEM_FAMILIES[i][0] === fam) label = ELEM_FAMILIES[i][1];
    }
    try {
      if (!$("welcome")) addAgentMsg("<div class='note-line'>单元族已选：" + escapeHtml(label) +
        (fam.indexOf("C3D8") === 0 || fam.indexOf("C3D20") === 0
          ? "（六面体：导入的 STEP 多半扫不出来，会被如实拒绝并说明原因）"
          : "。") + "</div>");
    } catch (err) { try { console.warn(err); } catch (e2) {} }
  }
  var famBox = $("mm-family");
  if (famBox) {
    famBox.addEventListener("click", onFamilyClick);
    paintFamily();
  }

  function paintStudy() {
    var b = $("btn-study");
    if (!b) return;
    b.className = "think " + (studyOn ? "on" : "off");
    b.setAttribute("aria-pressed", studyOn ? "true" : "false");
    b.textContent = studyOn ? "▤ 曲线·开" : "▤ 曲线·关";
    b.title = studyOn
      ? "收敛曲线已开：勾了求解会跑 3 档网格（约 3 倍时间），画单元数—最大位移曲线。"
      : "收敛曲线已关：求解只跑一档。点一下打开三档研究。";
    updateMode();
  }
  function onStudyClick(ev) {
    if (ev && ev.preventDefault) ev.preventDefault();
    studyOn = !studyOn;
    try { paintStudy(); } catch (err) { try { console.warn(err); } catch (e2) {} }
    try {
      if (!$("welcome")) addAgentMsg("<div class='note-line'>收敛曲线已" +
        (studyOn ? "打开：下一次求解会跑 3 档网格（每件约 3 倍时间），出曲线与收敛阶。"
                 : "关闭：求解只跑一档。") + "</div>");
    } catch (err) { try { console.warn(err); } catch (e2) {} }
  }
  var studyBtn = $("btn-study");
  if (studyBtn) {
    studyBtn.addEventListener("click", onStudyClick);
    paintStudy();
  }

  // ------------------------------------------------------------------- SW dot
  function pollSw(probe) {
    api(probe === true ? "/api/sw/status" : "/api/status").then(function (res) {
      var d = $("sw-dot");
      var st = res.j.sw_bridge || "unknown";
      d.className = "dot " + (st === "alive" ? "alive" :
                              st === "dead" ? "dead" : res.j.sw_busy ? "busy" : "unknown");
      d.querySelector(".dot-label").textContent = st === "alive" ? "SW 已连接" : st === "dead" ? "SW 未连接" : "SW 未探测";
      d.title = "SolidWorks 桥：" + st +
        (res.j.note ? "（" + res.j.note + "）" : "");
      // a turn in flight that this tab is NOT streaming (another tab, or a
      // turn that outlived its EventSource): keep 开始规划 locked but arm
      // ⏹ 取消, so "SolidWorks 忙" is breakable instead of a dead end.
      swBusyRemote = !activeTurn && !!res.j.sw_busy;
      setTurnUi();
    }).catch(function () { $("sw-dot").querySelector(".dot-label").textContent = "服务离线"; });
  }
  $("sw-dot").onclick = function () { pollSw(true); };

  // ---- boot
  bindScrollPin();
  bindWorkspace();
  updateMode();
  setTurnUi();
  // repaint the thinking chip one more time at boot: the wiring above runs
  // at script-eval time, and a repaint here guarantees the label matches
  // `thinkingOn` even if a stale asset was in play for a moment.
  try { paintThink(); } catch (err) { try { console.warn(err); } catch (e2) {} }
  refreshGallery();
  pollSw();   // also syncs sw_busy_remote -> 取消 arming on this tab
  setInterval(pollSw, 30000);
  // pick the newest USABLE session on load so the panel (and the send button)
  // are never empty.  Chained on refreshSessions' own promise: booting off a
  // setTimeout raced the fetch, and when it lost the page sat on a
  // permanently disabled 开始规划 with no explanation.
  //
  // 2026-11-23: it used to load sessionList[0] unconditionally.  A directory
  // with no session.json (a delete SolidWorks held open, or an old test
  // artefact) sorts to the top when the list is name-ordered, and loadSession
  // then disabled the send button with no way back -- measured on the live
  // server: the boot target was a dead 11-10 test directory.  Now the first
  // LOADABLE session wins, and a broken directory is skipped rather than
  // chosen.
  refreshSessions().then(function () {
    if (currentSid || creatingSession || starting) return;
    var first = null;
    for (var i = 0; i < sessionList.length; i++) {
      if (!sessionList[i].broken) { first = sessionList[i]; break; }
    }
    if (first) {
      loadSession(first.id);
    } else if (sessionList.length) {
      // nothing usable: say so instead of leaving a dead panel behind
      loadSession(sessionList[0].id);
    }
  });
})();
