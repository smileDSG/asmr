// 夜息：全站统一导航外壳（桌面顶栏导航 + 移动底栏胶囊，ES5 语法）

(function syncParentSafeInsets() {
  function apply() {
    if (!window.top || window.top === window) return;
    try {
      var ins = window.top.__yexiSafeInsets;
      if (!ins || !document.documentElement || !document.documentElement.style) return;
      var s = document.documentElement.style;
      var isEmbed = /[?&]embed=1(&|$)/.test(location.search);
      s.setProperty("--yexi-sat", isEmbed ? "0px" : ((Number(ins.top) || 0) + "px"));
      s.setProperty("--yexi-sab", (Number(ins.bottom) || 0) + "px");
      s.setProperty("--yexi-sal", (Number(ins.left) || 0) + "px");
      s.setProperty("--yexi-sar", (Number(ins.right) || 0) + "px");
    } catch (e) {}
  }
  apply();
  if (typeof window.addEventListener === "function") {
    window.addEventListener("resize", apply);
  }
})();

function initYexiTabbar(activePage) {
  var tabs = [
    {
      href: "home.html",
      label: "今晚",
      svg: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>'
    },
    {
      href: "agent.html",
      label: "AI 配声",
      svg: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 10v4M8 7v10M12 4v16M16 7v10M20 10v4"/></svg>'
    },
    {
      href: "diy.html",
      label: "DIY",
      svg: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 6h16M4 12h16M4 18h16M9 4v4M15 10v4M11 16v4"/></svg>'
    },
    {
      href: "community.html",
      label: "广场",
      svg: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 20.5s-7-4.5-9-9a5.2 5.2 0 0 1 9-4.5 5.2 5.2 0 0 1 9 4.5c-2 4.5-9 9-9 9z"/></svg>'
    },
    {
      href: "me.html",
      label: "我的",
      svg: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="8.5" r="3.5"/><path d="M5 19.5c.8-3.2 3.5-5 7-5s6.2 1.8 7 5"/></svg>'
    }
  ];

  // 做底层(index.html)和做拼接(stitch.html)都算 DIY 这一栏
  var active = activePage;
  if (active === "index.html" || active === "stitch.html") active = "diy.html";

  // 1. 移动端底部悬浮导航（桌面端由 theme.css 隐藏）
  var html = "";
  var navHtml = "";
  for (var i = 0; i < tabs.length; i++) {
    var t = tabs[i];
    var on = active === t.href ? ' class="on"' : "";
    html += '<a href="' + t.href + '"' + on + '><span class="ti">' + t.svg + '</span>' + t.label + "</a>";
    navHtml += '<a href="' + t.href + '"' + on + '>' + t.label + "</a>";
  }

  var bar = document.querySelector(".tabbar");
  if (!bar) {
    bar = document.createElement("div");
    bar.className = "tabbar";
    document.body.appendChild(bar);
  }
  bar.innerHTML = html;

  // 2. 桌面端顶栏内嵌静谧文字导航（插入在 .brand 之后）
  var top = document.querySelector(".top");
  if (top && !top.querySelector(".y-top-nav") && !top.querySelector(".v2-nav")) {
    var nav = document.createElement("nav");
    nav.className = "y-top-nav";
    nav.setAttribute("aria-label", "主导航");
    nav.innerHTML = navHtml;
    var brand = top.querySelector(".brand");
    if (brand && brand.nextSibling) {
      top.insertBefore(nav, brand.nextSibling);
    } else {
      top.appendChild(nav);
    }
  }

  // 3. 全站深夜护眼模式（压暗暖屏防刺眼，跨页面记住状态）
  initNightEyeCare(top);
}

function initNightEyeCare(topEl) {
  if (document.getElementById("yEyeCareOverlay")) return;

  var style = document.createElement("style");
  style.textContent =
    "#yEyeCareOverlay{position:fixed;inset:0;pointer-events:none;z-index:9990;" +
      "background:rgba(14,7,2,0.44);mix-blend-mode:multiply;opacity:0;transition:opacity .45s ease}" +
    "html.y-eyecare #yEyeCareOverlay{opacity:1}" +
    "html.y-eyecare body{filter:brightness(0.76) saturate(0.84) sepia(0.14);transition:filter .45s ease}" +
    ".y-eyecare-btn{border:none;border-radius:999px;padding:6px 12px;font-size:12px;letter-spacing:.06em;" +
      "background:rgba(255,255,255,.065);color:rgba(236,228,248,.78);cursor:pointer;font-family:inherit;" +
      "transition:background .35s ease,color .35s ease;white-space:nowrap}" +
    ".y-eyecare-btn:hover{background:rgba(233,183,131,.16);color:#fff}" +
    ".y-eyecare-btn.on{background:rgba(233,183,131,.24);color:#ffe7c2}";
  document.head.appendChild(style);

  var ov = document.createElement("div");
  ov.id = "yEyeCareOverlay";
  ov.setAttribute("aria-hidden", "true");
  document.body.appendChild(ov);

  var EYE_KEY = "yezi_eyecare_v1";
  var enabled = false;
  try { enabled = localStorage.getItem(EYE_KEY) === "1"; } catch (e) {}

  var btn = document.createElement("button");
  btn.type = "button";
  btn.className = "y-eyecare-btn";
  btn.title = "深夜极暗护眼暖屏（关灯不刺眼）";

  function applyEye(next) {
    enabled = !!next;
    document.documentElement.classList.toggle("y-eyecare", enabled);
    btn.classList.toggle("on", enabled);
    btn.textContent = enabled ? "☾ 护眼·开" : "☾ 护眼";
    try { localStorage.setItem(EYE_KEY, enabled ? "1" : "0"); } catch (e) {}
  }

  btn.onclick = function() { applyEye(!enabled); };
  applyEye(enabled);

  if (topEl) {
    var authSlot = topEl.querySelector(".auth-slot");
    if (authSlot) {
      topEl.insertBefore(btn, authSlot);
    } else {
      topEl.appendChild(btn);
    }
  }
}

// 全站统一锁屏封面 + 蓝牙耳机线控（Media Session API）
function yUpdateMediaSession(opts) {
  if (!("mediaSession" in navigator) || typeof MediaMetadata !== "function") return;
  var o = opts || {};
  var imgUrl = o.img || "img/moon-water.jpg";
  if (imgUrl && imgUrl.indexOf("http") !== 0) {
    try { imgUrl = new URL(imgUrl, location.href).href; } catch (e) {}
  }
  try {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: o.title || "夜息声景",
      artist: o.artist || "夜息 · 真实自然录音",
      album: o.album || "深夜助眠",
      artwork: [
        { src: imgUrl, sizes: "512x512", type: "image/jpeg" }
      ]
    });
    navigator.mediaSession.playbackState = o.playing ? "playing" : "paused";
    if (typeof o.onPlay === "function") {
      navigator.mediaSession.setActionHandler("play", o.onPlay);
    }
    if (typeof o.onPause === "function") {
      navigator.mediaSession.setActionHandler("pause", o.onPause);
    }
    if (typeof o.onNext === "function") {
      navigator.mediaSession.setActionHandler("nexttrack", o.onNext);
    }
    if (typeof o.onPrev === "function") {
      navigator.mediaSession.setActionHandler("previoustrack", o.onPrev);
    }
  } catch (e) {}
}

(function () {
  if (typeof window === "undefined" || window.__yexiErrHooked) return;
  window.__yexiErrHooked = true;

  var sentCount = 0;
  var seen = {};

  function report(kind, message, source, line, col, stack) {
    var msg = String(message || "").replace(/^\s+|\s+$/g, "");
    if (!msg || msg === "Script error." || msg.indexOf("ResizeObserver") !== -1) return;
    if (sentCount >= 5) return;

    var page = (window.location && window.location.pathname) || "/";
    var sig = page + "|" + msg.slice(0, 120) + "|" + String(line || 0);
    if (seen[sig]) return;
    seen[sig] = true;
    sentCount += 1;

    var body = JSON.stringify({
      kind: kind || "error",
      page: page.slice(0, 120),
      message: msg.slice(0, 300),
      source: String(source || "").slice(0, 200),
      line: Number(line) || 0,
      col: Number(col) || 0,
      stack: String(stack || "").slice(0, 500)
    });

    try {
      if (navigator && typeof navigator.sendBeacon === "function") {
        var blob = new Blob([body], { type: "application/json" });
        if (navigator.sendBeacon("/api/client_error", blob)) return;
      }
      if (typeof fetch === "function") {
        fetch("/api/client_error", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: body,
          keepalive: true
        }).catch(function () {});
      }
    } catch (e) {}
  }

  window.addEventListener("error", function (ev) {
    if (!ev) return;
    var stack = ev.error && ev.error.stack ? ev.error.stack : "";
    report("error", ev.message || "JS Error", ev.filename || "", ev.lineno || 0, ev.colno || 0, stack);
  });

  window.addEventListener("unhandledrejection", function (ev) {
    if (!ev) return;
    var reason = ev.reason;
    var msg = "Unhandled promise rejection";
    var stack = "";
    if (typeof reason === "string") {
      msg = reason;
    } else if (reason && typeof reason === "object") {
      msg = reason.message || String(reason);
      stack = reason.stack || "";
    }
    report("unhandledrejection", msg, "", 0, 0, stack);
  });
})();
