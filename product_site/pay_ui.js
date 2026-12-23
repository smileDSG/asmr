// 夜息 · 付费墙
// 依赖 auth_ui.js（yGet / yPost / yToken / yNeedLogin）
// 任何页面引入本文件后，调 yexiPayWall("trial3") 即可弹出商品墙。

var yPayCache = null;
var yPayPending = false;

function yPayEsc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function yPayMoney(cents) {
  var yuan = Math.floor(cents / 100);
  var fen = cents % 100;
  return yuan + "." + (fen < 10 ? "0" + fen : "" + fen);
}

function yexiPayProducts(cb) {
  if (yPayCache) {
    cb(yPayCache);
    return;
  }
  yGet("/api/pay/products").then(function (r) {
    return r.json();
  }).then(function (d) {
    yPayCache = d;
    cb(d);
  }).catch(function () {
    cb({ products: [], mode: "unknown", configured: false });
  });
}

function yPayInjectStyle() {
  if (document.getElementById("yPayStyle")) return;
  var css = ""
    + ".ypay-mask{position:fixed;inset:0;z-index:9998;background:rgba(3,2,8,.74);"
    + "backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px);"
    + "display:flex;align-items:flex-end;justify-content:center;}"
    + ".ypay-sheet{width:100%;max-width:520px;background:#0d0a16;"
    + "border:1px solid rgba(233,183,131,.16);border-bottom:none;"
    + "border-radius:20px 20px 0 0;padding:22px 20px 26px;"
    + "font-family:var(--y-serif,'Noto Serif SC',serif);color:#efe9f7;"
    + "max-height:88vh;overflow:auto;}"
    + ".ypay-head{display:flex;align-items:baseline;justify-content:space-between;"
    + "margin-bottom:4px;}"
    + ".ypay-title{font-size:19px;color:#e9b783;letter-spacing:.04em;}"
    + ".ypay-close{background:none;border:none;color:rgba(236,228,248,.5);"
    + "font-size:20px;cursor:pointer;padding:0 4px;line-height:1;}"
    + ".ypay-sub{font-size:12.5px;color:rgba(236,228,248,.55);"
    + "line-height:1.6;margin:6px 0 18px;}"
    + ".ypay-card{display:flex;align-items:center;gap:14px;"
    + "border:1px solid rgba(233,183,131,.14);border-radius:14px;"
    + "padding:13px 15px;margin-bottom:10px;background:rgba(255,255,255,.02);}"
    + ".ypay-card.hot{border-color:rgba(233,183,131,.42);"
    + "background:rgba(233,183,131,.055);}"
    + ".ypay-info{flex:1;min-width:0;}"
    + ".ypay-name{font-size:14px;color:#efe9f7;margin-bottom:3px;}"
    + ".ypay-note{font-size:12px;color:rgba(236,228,248,.5);}"
    + ".ypay-price{font-size:17px;color:#e9b783;white-space:nowrap;}"
    + ".ypay-price small{font-size:11px;opacity:.7;}"
    + ".ypay-btn{border:none;border-radius:10px;padding:8px 15px;"
    + "background:#e9b783;color:#1a1208;font-size:13px;cursor:pointer;"
    + "font-family:inherit;white-space:nowrap;}"
    + ".ypay-btn:disabled{opacity:.55;cursor:default;}"
    + ".ypay-foot{font-size:11.5px;color:rgba(236,228,248,.38);"
    + "text-align:center;margin-top:14px;line-height:1.7;}"
    + "@media(min-width:720px){.ypay-mask{align-items:center;}"
    + ".ypay-sheet{border-radius:20px;border-bottom:1px solid rgba(233,183,131,.16);}}";
  var tag = document.createElement("style");
  tag.id = "yPayStyle";
  tag.textContent = css;
  document.head.appendChild(tag);
}

function yPayClose() {
  var mask = document.getElementById("yPayMask");
  if (mask) mask.parentNode.removeChild(mask);
}

function yPayCardHtml(p, hot) {
  return ''
    + '<div class="ypay-card' + (hot ? " hot" : "") + '">'
    + '<div class="ypay-info">'
    + '<div class="ypay-name">' + yPayEsc(p.name) + '</div>'
    + '<div class="ypay-note">' + yPayEsc(p.short) + ' · ' + yPayEsc(p.note) + '</div>'
    + '</div>'
    + '<div class="ypay-price">¥' + yPayEsc(p.price) + '</div>'
    + '<button class="ypay-btn" type="button" data-pid="' + yPayEsc(p.id) + '" data-price="' + yPayEsc(p.price) + '" data-name="' + yPayEsc(p.name) + '">带走</button>'
    + '</div>';
}

function yexiPayWall(productId) {
  productId = productId || "trial3";
  if (!yToken()) {
    if (window.yNeedLogin) {
      var page = location.pathname.split("/").pop() || "index.html";
      yNeedLogin("购买", page);
      return;
    }
  }
  yPayInjectStyle();
  yPayClose();

  var mask = document.createElement("div");
  mask.id = "yPayMask";
  mask.className = "ypay-mask";
  mask.innerHTML = ''
    + '<div class="ypay-sheet">'
    + '<div class="ypay-head">'
    + '<div class="ypay-title">把这一夜留下来</div>'
    + '<button class="ypay-close" type="button" aria-label="关闭">×</button>'
    + '</div>'
    + '<div class="ypay-sub" id="yPaySub">正在读取商品…</div>'
    + '<div id="yPayList"></div>'
    + '<div class="ypay-foot" id="yPayFoot">支付宝支付 · 导出即交付 · 不满意可申请退款</div>'
    + '</div>';
  document.body.appendChild(mask);

  mask.querySelector(".ypay-close").onclick = yPayClose;
  mask.onclick = function (e) {
    if (e.target === mask) yPayClose();
  };

  yexiPayProducts(function (d) {
    if (document.getElementById("yPayMask") !== mask) return;
    var products = d.products || [];
    if (productId === "trial3") {
      products = products.filter(function (p) { return p.id === "trial3"; }).slice(0, 1);
    }
    var sub = document.getElementById("yPaySub");
    var list = document.getElementById("yPayList");
    var foot = document.getElementById("yPayFoot");
    if (!products.length) {
      sub.textContent = "商品还没配好，稍后再试。";
      return;
    }
    sub.textContent = "免费每天 2 次；购买体验包额外叠加 3 次。每次生成附带 3 次免费 AI 修改，用完后每扣 1 次可继续改 2 次（追问不扣，DIY 手动调不限次），并解锁 3 天全库 48 段素材（收藏作品到期后仍永久可听）。";
    var html = "";
    for (var i = 0; i < products.length; i++) {
      var p = products[i];
      html += yPayCardHtml(p, p.id === productId || products.length === 1);
    }
    if (productId === "trial3") {
      html += '<div style="text-align:center;margin-top:8px;font-size:12px">'
        + '<a href="pricing.html" style="color:#e9b783;text-decoration:none;border-bottom:1px solid rgba(233,183,131,.4);padding-bottom:1px">'
        + '想长期畅听？查看周卡 ¥3.9 / 月卡 ¥9.9 / 年卡 ¥39 →'
        + '</a></div>';
    }
    list.innerHTML = html;
    if (d.mode === "mock") {
      foot.textContent = "当前是演示模式，不会真的扣钱";
    } else if (!d.configured) {
      foot.textContent = "收款还没开通，暂时无法支付";
    }
    list.onclick = function (e) {
      var btn = e.target;
      if (!btn || !btn.getAttribute) return;
      var pid = btn.getAttribute("data-pid");
      if (!pid) return;
      yPayBuy(pid, btn, {
        price: btn.getAttribute("data-price") || "",
        name: btn.getAttribute("data-name") || "",
      });
    };
  });
}

function yPayNavigate(url) {
  if (!url) return;
  try {
    if (window.top && window.top !== window) {
      window.top.location.href = url;
      return;
    }
  } catch (_) {}
  location.href = url;
}

function yPayBuy(productId, btn, meta) {
  meta = meta || {};
  if (yPayPending) return;
  yPayPending = true;
  var oldText = btn.textContent;
  btn.disabled = true;
  btn.textContent = "下单中";

  yPost("/api/pay/create", { product_id: productId })
    .then(function (r) {
      return r.json().then(function (d) {
        return { code: r.status, data: d };
      });
    })
    .then(function (res) {
      var d = res.data || {};
      if (res.code === 401) {
        yPayPending = false;
        btn.disabled = false;
        btn.textContent = oldText;
        if (window.yNeedLogin) yNeedLogin("购买", location.pathname.split("/").pop());
        return;
      }
      if (d.mode === "nowpay") {
        // 即刻收：支付宝托管收银台。PC 显示二维码扫码，手机直接跳支付宝。
        yPayPending = false;
        btn.disabled = false;
        btn.textContent = oldText;
        d.price = meta.price || "";
        d.product_name = meta.name || "";
        yPayShowQr(d);
        return;
      }
      if (!d.pay_url) {
        yPayPending = false;
        btn.disabled = false;
        btn.textContent = oldText;
        alert(d.error || "下单失败，请稍后再试");
        return;
      }
      yPayNavigate(d.pay_url);
    })
    .catch(function () {
      yPayPending = false;
      btn.disabled = false;
      btn.textContent = oldText;
      alert("网络不稳，没连上收款服务");
    });
}

// 即刻收：显示付款二维码 + 轮询确认到账
function yPayShowQr(d) {
  yPayInjectStyle();
  var old = document.getElementById("yQrMask");
  if (old) old.parentNode.removeChild(old);

  var ua = navigator.userAgent || "";
  var isIOS = /iPhone|iPad|iPod/i.test(ua) || (/Macintosh/i.test(ua) && navigator.maxTouchPoints > 1);
  var isMobile = /Android|iPhone|iPad|iPod|Mobile/i.test(ua) || isIOS;
  var isInApp = /MicroMessenger|QQ\/|Weibo|Aweme|XiaoHongShu|BytedanceWebview/i.test(ua);
  var mask = document.createElement("div");
  mask.id = "yQrMask";
  mask.className = "ypay-mask";
  var body;
  if (isMobile && (d.pay_url || d.qr_code)) {
    var mTitle = isInApp ? "扫码打开支付宝付款" : "支付宝付款";
    var mHint;
    if (isInApp && d.qr_code) {
      mHint = "当前浏览器无法直接拉起支付宝，请长按保存或截屏下方二维码，打开支付宝扫一扫从相册选图付 ¥" + yPayEsc(d.price || "");
    } else if (isIOS && d.qr_code) {
      mHint = "点下方按钮打开支付宝；若未拉起，请长按保存或截屏二维码，用支付宝相册扫码付 ¥" + yPayEsc(d.price || "");
    } else if (d.pay_url && d.qr_code) {
      mHint = "正在打开支付宝；若未自动跳转，可点下方按钮或保存二维码用支付宝扫码付 ¥" + yPayEsc(d.price || "");
    } else if (d.pay_url) {
      mHint = "点击下方按钮打开支付宝完成支付 ¥" + yPayEsc(d.price || "");
    } else {
      mHint = "请长按保存或截屏下方二维码，打开支付宝扫一扫付 ¥" + yPayEsc(d.price || "");
    }
    body = ''
      + '<div class="ypay-title">' + mTitle + '</div>'
      + '<div class="ypay-sub" id="yQrStatus">' + mHint + '</div>'
      + (d.pay_url && !isInApp
        ? '<div style="text-align:center;margin:10px 0 12px"><a class="ypay-btn" id="yQrOpenBtn" style="display:inline-block;text-decoration:none" target="_top" href="' + yPayEsc(d.pay_url) + '">打开支付宝付款</a></div>'
        : '')
      + (d.qr_code
        ? '<div style="text-align:center;margin:10px 0"><img src="' + yPayEsc(d.qr_code) + '" alt="支付宝付款二维码" style="width:200px;height:200px;border-radius:12px;background:#fff;-webkit-touch-callout:default;user-select:auto"></div>'
        : '')
      + (isInApp && d.pay_url
        ? '<div style="text-align:center;margin-top:6px"><a href="' + yPayEsc(d.pay_url) + '" target="_top" style="font-size:12px;color:rgba(233,183,131,.72);text-decoration:none">如已在系统浏览器打开，点此前往支付宝 ›</a></div>'
        : '');
  } else if (d.qr_code) {
    body = ''
      + '<div class="ypay-title">扫码付款</div>'
      + '<div class="ypay-sub" id="yQrStatus">用支付宝扫下面的码，付 ¥' + yPayEsc(d.price || "") + '</div>'
      + '<div style="text-align:center;margin:10px 0">'
      + '<img src="' + yPayEsc(d.qr_code) + '" alt="付款二维码" style="width:200px;height:200px;border-radius:12px;background:#fff">'
      + '</div>'
      + (d.pay_url
        ? '<div style="text-align:center;margin-top:6px"><a href="' + yPayEsc(d.pay_url) + '" target="_blank" rel="noopener" style="font-size:12px;color:rgba(233,183,131,.72);text-decoration:none">二维码打不开？点此前往支付宝 ›</a></div>'
        : '');
  } else if (d.pay_url) {
    body = ''
      + '<div class="ypay-title">前往支付宝付款</div>'
      + '<div class="ypay-sub" id="yQrStatus">暂未生成二维码，请点下方按钮打开支付宝完成支付 ¥' + yPayEsc(d.price || "") + '</div>'
      + '<div style="text-align:center;margin:14px 0">'
      + '<a class="ypay-btn" style="display:inline-block;text-decoration:none" target="_blank" rel="noopener" href="' + yPayEsc(d.pay_url) + '">打开支付宝付款</a>'
      + '</div>';
  } else {
    body = ''
      + '<div class="ypay-title">付款信息未就绪</div>'
      + '<div class="ypay-sub" id="yQrStatus">未拿到二维码或付款链接，请关闭后重试</div>';
  }
  mask.innerHTML = ''
    + '<div class="ypay-sheet">'
    + '<div class="ypay-head"><div class="ypay-title" style="font-size:15px">' + yPayEsc(d.product_name || "夜息") + '</div>'
    + '<button class="ypay-close" type="button" aria-label="关闭">×</button></div>'
    + body
    + '<div class="ypay-foot" id="yQrFoot">付完后这里会自动解锁，不用回来点</div>'
    + '</div>';
  document.body.appendChild(mask);
  mask.querySelector(".ypay-close").onclick = function () {
    if (yQrTimer) clearTimeout(yQrTimer);
    yPayClose2("yQrMask");
  };

  if (d.order_id) {
    try { sessionStorage.setItem("yPendingCheckout", JSON.stringify({id: d.order_id, time: Date.now()})); } catch (_) {}
  }
  // 仅非 iOS 且非内置浏览器自动唤起支付宝；iOS 和内置浏览器保留真实手势按钮与可长按二维码
  if (isMobile && !isIOS && !isInApp && d.pay_url) {
    setTimeout(function () {
      if (current()) yPayNavigate(d.pay_url);
    }, 350);
  }

  if (yQrTimer) clearTimeout(yQrTimer);
  var status = mask.querySelector("#yQrStatus");
  var foot = mask.querySelector("#yQrFoot");
  var attempts = 0;
  var confirmed = false;
  function current() { return document.getElementById("yQrMask") === mask; }
  function retry() {
    if (!current()) return;
    if (++attempts < 80) {
      yQrTimer = setTimeout(check, 3000);
    } else {
      foot.textContent = confirmed ? "已付款，权益待确认，请勿重复支付。" : "尚未确认，请勿重复支付。";
      var button = document.createElement("button");
      button.type = "button";
      button.textContent = "重新查单";
      button.onclick = function() { attempts = 0; foot.textContent = "正在查单…"; check(); };
      foot.appendChild(button);
    }
  }
  function check() {
    if (!current()) return;
    if (!d.order_id) { foot.textContent = "缺少订单号，请在「我的」核对权益。"; return; }
    yGet("/api/nowpay/order?order=" + encodeURIComponent(d.order_id))
      .then(function(r) {
        if (!r.ok) throw new Error("order");
        return r.json();
      }).then(function(order) {
        if (!current()) return;
        if (order.paid) {
          confirmed = true;
          if (status) status.textContent = "支付宝已确认付款";
          foot.textContent = "正在核对权益，请勿重复支付。";
          if (order.active) {
            foot.textContent = "权益已生效，正在刷新…";
            try { sessionStorage.removeItem("yPendingCheckout"); } catch (_) {}
            yPayCache = null;
            setTimeout(function() { if (current()) location.reload(); }, 900);
            return;
          }
        }
        retry();
      }).catch(retry);
  }
  yQrTimer = setTimeout(check, 1600);
}

var yQrTimer = null;

function yPayClose2(id) {
  var el = document.getElementById(id);
  if (el && el.parentNode) el.parentNode.removeChild(el);
}


// A mobile browser may recreate the tab while Alipay is in front.
window.addEventListener("pageshow", function() {
  if (document.getElementById("yQrMask")) return;
  var pending;
  try { pending = JSON.parse(sessionStorage.getItem("yPendingCheckout")); } catch (_) { return; }
  if (!pending || !pending.id || Date.now() - pending.time > 30 * 60000) return;
  yGet("/api/nowpay/order?order=" + encodeURIComponent(pending.id))
    .then(function(r) { return r.ok ? r.json() : null; })
    .then(function(order) {
      if (!order || !order.paid || document.getElementById("yQrMask")) return;
      var latest = JSON.parse(sessionStorage.getItem("yPendingCheckout"));
      if (!latest || latest.id !== pending.id) return;
      sessionStorage.removeItem("yPendingCheckout");
      if (typeof loadEntitlement === "function") loadEntitlement();
      var message = order.active ? "付款成功，权益已生效" : "已付款，权益同步中，请勿重复支付。";
      if (typeof showToast === "function") showToast(message);
      else if (typeof showPToast === "function") showPToast(message);
      else alert(message);
    }).catch(function() {});
});
