/* Secret Santa: small progressive enhancements. Everything works without this file. */
(function () {
  "use strict";

  var reduceMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  // ---- storage (may throw in private modes) ----
  function storageGet(key) {
    try { return window.localStorage.getItem(key); } catch (e) { return null; }
  }
  function storageSet(key, value) {
    try { window.localStorage.setItem(key, value); } catch (e) { /* ignore */ }
  }

  // ---- gift reveal overlay ----
  function setupReveal() {
    var hero = document.getElementById("hero");
    if (!hero) return;
    // Per person and per draw: on a shared computer, one person's reveal is not another's.
    var key = "revealed:" + hero.getAttribute("data-draw-id") + ":" + hero.getAttribute("data-person-id");
    if (storageGet(key)) return;

    var content = hero.querySelector(".hero__content");
    var art = hero.querySelector(".hero__art");
    var wrap = document.createElement("button");
    wrap.type = "button";
    wrap.className = "hero-wrap";
    wrap.innerHTML =
      '<span class="hero-wrap__ribbon-h" aria-hidden="true"></span>' +
      '<span class="hero-wrap__ribbon-v" aria-hidden="true"></span>' +
      '<span class="hero-wrap__label">Touche pour découvrir</span>';
    hero.appendChild(wrap);
    // CSS hides everything below the hero that names the recipient while this class is set.
    document.body.classList.add("is-wrapped");
    // Keep the secret out of reach (and of screen readers) until it is unwrapped.
    [content, art].forEach(function (el) { if (el) el.setAttribute("inert", ""); });

    wrap.addEventListener("click", function () {
      storageSet(key, "1");
      document.body.classList.remove("is-wrapped");
      wrap.classList.add("is-open");
      [content, art].forEach(function (el) { if (el) el.removeAttribute("inert"); });
      window.setTimeout(function () {
        wrap.remove();
        var link = hero.querySelector("a");
        if (link) link.focus({ preventScroll: true });
      }, reduceMotion ? 0 : 600);  // reduced motion: same wrap, no animation
    });
    wrap.focus({ preventScroll: true });
  }

  // ---- wide screens: show everyone's list ----
  function isWide() {
    return !!(window.matchMedia && window.matchMedia("(min-width: 900px)").matches);
  }
  function openAll(selector) {
    if (!isWide()) return;
    document.querySelectorAll(selector).forEach(function (d) { d.open = true; });
  }
  // On load: everything is open. The "add" form is also reopened after a swap (it comes back
  // freshly rendered and cannot be closed on wide screens), but the people sections are not:
  // whatever the visitor collapsed stays collapsed.
  function setupDetails() { openAll("details.person, details.add"); }
  // ---- toasts ----
  function toast(message, kind) {
    var region = document.getElementById("toasts");
    if (!region || !message) return;
    var el = document.createElement("div");
    el.className = "toast" + (kind === "error" ? " toast--error" : "");
    el.textContent = message;
    region.appendChild(el);
    window.setTimeout(function () {
      el.classList.add("is-leaving");
      window.setTimeout(function () { el.remove(); }, reduceMotion ? 0 : 260);
    }, 4000);
  }

  document.body.addEventListener("toast", function (evt) {
    var d = evt.detail || {};
    toast(d.message, d.kind);
  });

  // ---- htmx wiring ----
  var lastTargetId = null;

  document.body.addEventListener("htmx:configRequest", function (evt) {
    var meta = document.querySelector('meta[name="csrf-token"]');
    if (meta) evt.detail.headers["X-CSRF-Token"] = meta.getAttribute("content");
  });

  document.body.addEventListener("htmx:beforeRequest", function (evt) {
    var t = evt.detail.target;
    lastTargetId = t && t.id ? t.id : null;
  });

  // Validation errors come back as 422 with the form to re-render: swap them in.
  document.body.addEventListener("htmx:beforeSwap", function (evt) {
    if (evt.detail.xhr.status === 422) {
      evt.detail.shouldSwap = true;
      evt.detail.isError = false;
    }
  });

  // ---- htmx failures ----
  var GENERIC_ERROR = "Oups, ça n'a pas marché. Recharge la page.";
  var PENDING_TOAST = "pending-toast";

  document.body.addEventListener("htmx:responseError", function (evt) {
    var status = evt.detail.xhr ? evt.detail.xhr.status : 0;
    if (status === 404) {
      // The item is gone (deleted meanwhile): bring the page up to date, and say why once it is.
      try { window.sessionStorage.setItem(PENDING_TOAST, "Cet élément n'existe plus."); } catch (e) { /* ignore */ }
      window.location.reload();
    } else {
      toast(GENERIC_ERROR, "error");
    }
  });

  document.body.addEventListener("htmx:sendError", function () {
    toast(GENERIC_ERROR, "error");
  });

  document.body.addEventListener("htmx:afterSettle", function () {
    openAll("details.add");
    if (!lastTargetId) return;
    var id = lastTargetId;
    lastTargetId = null;
    var root = document.getElementById(id);
    if (!root) return;
    var scope = id === "my-list" ? document.getElementById("my-list") : root;
    var target =
      scope.querySelector('[aria-invalid="true"]') ||
      scope.querySelector("[data-new]") ||
      root;
    if (target) {
      if (!target.matches("input, textarea, button, a, summary, [tabindex]")) target.setAttribute("tabindex", "-1");
      target.focus({ preventScroll: false });
    }
  });

  // The script is deferred: the DOM is already parsed.
  try {
    var pending = window.sessionStorage.getItem(PENDING_TOAST);
    if (pending) {
      window.sessionStorage.removeItem(PENDING_TOAST);
      toast(pending, "error");
    }
  } catch (e) { /* ignore */ }
  setupReveal();
  setupDetails();
})();
