/* agy learning v2.0.0 — Interactive Cards, Filters & Progression Map (ADR-029)
 * Self-contained offline DOM interactions with strict relative/vscode href allowlisting.
 */

(function () {
  "use strict";

  if (window.__AGY_CARDS_INITIALIZED__) {
    return;
  }
  window.__AGY_CARDS_INITIALIZED__ = true;

  var SAFE_RELATIVE_RE = /^(?:\.\/|\.\.\/)?[A-Za-z0-9._/@#-]+$/;
  var SAFE_VSCODE_RE = /^vscode:\/\/file\/[A-Za-z0-9._/:-]+$/i;

  function isSafeHref(href) {
    if (typeof href !== "string") {
      return false;
    }
    var trimmed = href.trim();
    if (!trimmed) {
      return false;
    }
    if (SAFE_VSCODE_RE.test(trimmed)) {
      return true;
    }
    if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(trimmed) || trimmed.indexOf("//") !== -1) {
      return false;
    }
    if (trimmed.indexOf("..") !== -1) {
      return /^(?:\.\.\/)(?:cards|bosses|assets)\/[A-Za-z0-9._/@#-]+$/.test(trimmed);
    }
    return SAFE_RELATIVE_RE.test(trimmed);
  }

  function prefersReducedMotion() {
    return (
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches
    );
  }

  function initTilt() {
    if (prefersReducedMotion()) {
      return;
    }
    var cards = document.querySelectorAll("[data-agy-tilt]");
    cards.forEach(function (card) {
      card.addEventListener("mousemove", function (ev) {
        var rect = card.getBoundingClientRect();
        if (!rect.width || !rect.height) {
          return;
        }
        var x = (ev.clientX - rect.left) / rect.width - 0.5;
        var y = (ev.clientY - rect.top) / rect.height - 0.5;
        card.style.transform =
          "perspective(700px) rotateX(" +
          (-y * 6).toFixed(2) +
          "deg) rotateY(" +
          (x * 6).toFixed(2) +
          "deg)";
      });
      card.addEventListener("mouseleave", function () {
        card.style.transform = "";
      });
    });
  }

  function initFiltersAndSearch() {
    var searchInput = document.querySelector("[data-agy-search]");
    var tierFilter = document.querySelector("[data-agy-filter-tier]");
    var statusFilter = document.querySelector("[data-agy-filter-status]");
    var items = Array.prototype.slice.call(
      document.querySelectorAll("[data-agy-item]")
    );
    if (!items.length) {
      return;
    }

    function applyFilters() {
      var q = searchInput ? searchInput.value.trim().toLowerCase() : "";
      var tier = tierFilter ? tierFilter.value : "all";
      var status = statusFilter ? statusFilter.value : "all";

      items.forEach(function (el) {
        var hay = (el.getAttribute("data-search") || el.textContent || "").toLowerCase();
        var itemTier = el.getAttribute("data-tier") || "";
        var itemStatus = el.getAttribute("data-status") || "";

        var okQuery = !q || hay.indexOf(q) !== -1;
        var okTier = tier === "all" || itemTier === tier;
        var okStatus = status === "all" || itemStatus === status;
        el.style.display = okQuery && okTier && okStatus ? "" : "none";
      });
    }

    if (searchInput) {
      searchInput.addEventListener("input", applyFilters);
    }
    if (tierFilter) {
      tierFilter.addEventListener("change", applyFilters);
    }
    if (statusFilter) {
      statusFilter.addEventListener("change", applyFilters);
    }
  }

  function renderMapDetail(panel, item) {
    while (panel.firstChild) {
      panel.removeChild(panel.firstChild);
    }

    var heading = document.createElement("h3");
    heading.textContent = item.title || item.id || "Tema";
    panel.appendChild(heading);

    var meta = document.createElement("p");
    var scoreText =
      typeof item.score_percent === "number"
        ? item.score_percent.toFixed(0) + "%"
        : "—";
    meta.textContent =
      "Tier " +
      String(item.tier) +
      " · Estado: " +
      String(item.status || "locked") +
      " · Puntaje: " +
      scoreText;
    panel.appendChild(meta);

    if (item.subtitle) {
      var desc = document.createElement("p");
      desc.textContent = String(item.subtitle);
      panel.appendChild(desc);
    }

    if (item.href && isSafeHref(item.href)) {
      var link = document.createElement("a");
      link.className = "agy-btn agy-btn-primary";
      link.setAttribute("href", item.href);
      link.textContent = "Abrir Card";
      panel.appendChild(link);
    }
  }

  function initProgressionMap() {
    var panel = document.getElementById("map-detail-panel");
    var nodes = document.querySelectorAll("[data-map-node-id]");
    if (!panel || !nodes.length) {
      return;
    }

    var manifest = window.__AGY_MANIFEST__ || {};
    var index = {};
    (manifest.topics || []).forEach(function (t) {
      index[t.id] = t;
    });
    (manifest.bosses || []).forEach(function (b) {
      index[b.id] = b;
    });

    nodes.forEach(function (node) {
      function selectNode() {
        var id = node.getAttribute("data-map-node-id") || "";
        var entry = index[id] || {
          id: id,
          title: node.getAttribute("data-title") || id,
          tier: node.getAttribute("data-tier") || "0",
          status: node.getAttribute("data-status") || "locked",
          href: node.getAttribute("data-href") || ""
        };
        renderMapDetail(panel, entry);
      }

      node.addEventListener("click", selectNode);
      node.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          selectNode();
        }
      });
    });
  }

  function initPrintButtons() {
    var buttons = document.querySelectorAll("[data-agy-print]");
    buttons.forEach(function (btn) {
      btn.addEventListener("click", function () {
        window.print();
      });
    });
  }

  window.__AGY_IS_SAFE_HREF__ = isSafeHref;

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () {
      initTilt();
      initFiltersAndSearch();
      initProgressionMap();
      initPrintButtons();
    });
  } else {
    initTilt();
    initFiltersAndSearch();
    initProgressionMap();
    initPrintButtons();
  }
})();
