// Allow direct home access when the browser cannot report the network type. Manual downloads work on any network.
var plPreloadButton = document.getElementById("pl-preload");
var plPreloadStatus = document.getElementById("pl-offline-status");
var plRefreshExtras = document.getElementById("pl-refresh-extras");
var plPreloadKey = "ytwatcher:preload-paused";
var plPreloadRun = null;
var plPreloadPaused = localStorage.getItem(plPreloadKey) === "1";
var plPauseAuto = document.getElementById("pl-pause-auto");
var plConnection = navigator.connection || navigator.mozConnection || navigator.webkitConnection;
var plHomeOrigin = location.origin === "https://192.168.0.9";
var plRetryTimer, plRetryItems, plWifiTimer, plWifiLast = "", plWifiSkipped = new Set();
var plWifiConfirm = document.getElementById("pl-wifi-confirm");
var plWifiUntilKey = "ytwatcher:wifi-confirmed-until";
var plWifiDurationKey = "ytwatcher:wifi-duration-minutes";
var plWifiDuration = document.getElementById("pl-wifi-duration");
var plWifiHours = document.getElementById("pl-wifi-hours");
var plWifiMinutes = document.getElementById("pl-wifi-minutes");
var plWifiUntil = 0, plWifiTick;
function plWifiConfirmed() {
  return plWifiUntil > Date.now();
}
function plWifiCountdown() {
  clearTimeout(plWifiTick);
  if (!plWifiConfirm) return;
  var remaining = plWifiUntil - Date.now();
  var minutes = Math.ceil(remaining / 60000);
  if (plWifiDuration) plWifiDuration.hidden = remaining > 0;
  plWifiConfirm.setAttribute("aria-pressed", String(remaining > 0));
  plWifiConfirm.textContent = remaining > 0 ?
    "End Wi-Fi timer · " + Math.floor(minutes / 60) + "h " + (minutes % 60) + "m left" :
    "I’m on Wi-Fi";
  if (remaining > 0) {
    plWifiTick = setTimeout(plWifiCountdown, remaining - (minutes - 1) * 60000);
  } else if (plWifiUntil) {
    plWifiUntil = 0;
    plWifiCheck();
  }
}
function plWifiRestoreTimer() {
  var until = Number(localStorage.getItem(plWifiUntilKey));
  plWifiUntil = Number.isSafeInteger(until) && until > Date.now() ? until : 0;
  plWifiCountdown();
  plWifiCheck();
}
// A LAN response is a hint, not proof: VPNs can also route private addresses.
var plGateways = ["192.168.0.1", "192.168.1.1", "192.168.8.1", "192.168.88.1"];
var plRouterCheck = null, plRouterPromise, plRouterUntil = 0, plRouterRetry = 0;
function plNeedsRouter() {
  var type = plConnection?.type;
  return !plHomeOrigin && (!type || type === "unknown");
}
function plRouterReset() {
  if (plRouterCheck) plRouterCheck.abort();
  plRouterCheck = null;
  plRouterUntil = plRouterRetry = 0;
}
async function plCheckRouters() {
  var check = plRouterCheck = new AbortController();
  var timeout = setTimeout(function () { check.abort(); }, 3500);
  var note = document.getElementById("pl-wifi-note");
  if (!plRouterUntil) note.textContent = "Checking local routers…";
  var address;
  try {
    // HTTPS pages may block HTTP probes even when direct navigation works.
    // Give each protocol the full timeout and stop at the first response.
    var options = {method:"HEAD", mode:"no-cors", credentials:"omit", cache:"no-store",
      referrerPolicy:"no-referrer", signal:check.signal};
    address = await Promise.any(plGateways.flatMap(function (ip) {
      return ["https:", "http:"].map(async function (protocol) {
        await fetch(protocol + "//" + ip + "/", options);
        return ip;
      });
    }));
  } catch (e) { /* A blocked request cannot confirm connectivity. */ }
  finally {
    clearTimeout(timeout);
    check.abort();
  }
  if (plRouterCheck !== check) return;
  plRouterCheck = null;
  plRouterUntil = address ? Date.now() + 20000 : 0;
  plRouterRetry = Date.now() + (address ? 10000 : 30000);
  note.textContent = address ? "Router reachable: " + address :
    "Couldn’t verify Wi-Fi. If connected, tap I’m on Wi-Fi.";
  plWifiCheck();
}
function plRouterUpdate() {
  if (!plNeedsRouter() || !navigator.onLine || plConnection?.saveData ||
      (!pl.length && !plPendingLatest.length) || plPreloadPaused || !navigator.serviceWorker.controller) {
    plRouterReset();
    document.getElementById("pl-wifi-note").textContent =
      plConnection?.saveData ? "Data Saver on." : plConnection?.type === "cellular" ? "Cellular connection." : "";
  } else if (!plRouterCheck && Date.now() >= plRouterRetry) {
    plRouterPromise = plCheckRouters();
  }
}
function plOnWifi() {
  // effectiveType (e.g. "4g") measures speed, not the physical network.
  var type = plConnection?.type;
  var homeFallback = plHomeOrigin && (!type || type === "unknown");
  var confirmed = plWifiConfirmed() && (!type || type === "unknown" || type === "wifi");
  var detected = type === "wifi" || homeFallback || (plNeedsRouter() && Date.now() < plRouterUntil);
  return navigator.onLine && (confirmed || detected);
}
function plWifiReady() {
  return plOnWifi() && !plPreloadPaused && !plConnection?.saveData &&
    navigator.serviceWorker?.controller && "caches" in window;
}
// Keep automatic arrivals out of both playback and localStorage until cache.put completes.
var plPendingLatest = [];
var plLatestOrder = [];
function plStageLatest(fresh) {
  var pending = new Set(plPendingLatest.map(item => item.href));
  var ready = plWifiReady();
  var immediate = [];
  plPendingLatest = [];
  for (var item of fresh) {
    if ((ready || pending.has(item.href)) && plOfflineSupported(new URL(item.href, location.href))) {
      plPendingLatest.push(item);
    } else {
      immediate.push(item);
    }
  }
  if (plPendingLatest.some(item => !pending.has(item.href))) {
    plLatestOrder = plPendingLatest.map(item => item.href);
  }
  if (immediate.length) plQueueItems(immediate, false);
  else plWifiCheck();
}
function plPublishLatest(href) {
  var index = plPendingLatest.findIndex(item => item.href === href);
  if (index < 0) return;
  var item = plPendingLatest.splice(index, 1)[0];
  if (!plAutolatest.checked || watched.has(item.id) || plAutoExcluded().has(item.id) ||
      pl.some(entry => entry.href === href || plItemId(entry) === item.id)) return;
  // Keep the batch in listing order even if an earlier download needed a retry.
  var earlier = new Set(plLatestOrder.slice(0, plLatestOrder.indexOf(href)));
  var position = Math.min(1, pl.length);
  while (position < pl.length && earlier.has(pl[position].href)) position++;
  pl.splice(position, 0, item);
  plSave();
  plRender();
}
function plPreloadItems() {
  var queued = new Set(pl.map(item => item.href));
  return plPendingLatest.filter(item => !queued.has(item.href)).concat(pl);
}
function plWifiCheck() {
  clearTimeout(plWifiTimer);
  if (!navigator.serviceWorker || !("caches" in window)) return;
  var note = document.getElementById("pl-wifi-note");
  var timer = document.getElementById("pl-wifi-timer");
  if (timer) timer.hidden = !plWifiConfirmed() && !plNeedsRouter();
  if (plPreloadPaused) {
    plRouterReset();
    note.textContent = "";
  } else if (plWifiConfirmed()) {
    plRouterReset();
    note.textContent = plConnection?.type === "cellular" || plConnection?.saveData ?
      "Paused on cellular or Data Saver." : "End the timer before leaving Wi-Fi to avoid mobile data use.";
  } else {
    plRouterUpdate();
  }
  var active = plPreloadRun && plPreloadRun.automatic;
  if (!plWifiReady()) {
    plWifiLast = "";
    if (active) plStopPreload(false);
    return;
  }
  if (active && plPreloadRun.item && !plPreloadItems().some(function (item) { return item.href === plPreloadRun.item; })) {
    plStopPreload(false);
    plWifiLast = "";
  }
  if (plPreloadPaused || plPreloadRun) return;
  plWifiTimer = setTimeout(function () {
    if (!plWifiReady() || plPreloadPaused || plPreloadRun) return;
    var items = plPreloadItems().filter(function (item) {
      return !watched.has(plItemId(item)) && plOfflineSupported(new URL(item.href, location.href));
    });
    // Publishing a cached arrival changes the order without changing the work.
    var key = JSON.stringify(items.map(function (item) { return [item.href, item.subs]; }).sort());
    if (key === plWifiLast) {
      if (!plRetryItems) return;
      items = items.filter(function (item) { return plRetryItems.has(item.href); });
    }
    plRetryItems = null;
    plWifiLast = key;
    items = items.filter(function (item) { return !plWifiSkipped.has(item.href); });
    if (items.length) plStartPreload(null, items);
  }, 400);
}
function plWifiInit() {
  if (!navigator.serviceWorker || !("caches" in window)) {
    document.getElementById("pl-wifi-note").textContent = "Automatic preload unavailable. Use Preload offline.";
    return;
  }
  window.addEventListener("pagehide", plRouterReset);
  if (!plHomeOrigin) {
    setInterval(function () {
      if (plNeedsRouter() && !plWifiConfirmed() && !plPreloadPaused) plWifiCheck();
    }, 5000);
  }
  plConnection?.addEventListener?.("change", plWifiCheck);
  navigator.serviceWorker.addEventListener("controllerchange", plWifiCheck);
  window.addEventListener("online", plWifiCheck);
  window.addEventListener("offline", plWifiCheck);
  if (plWifiConfirm) {
    var preferred = Number(localStorage.getItem(plWifiDurationKey));
    if (plWifiDuration && Number.isSafeInteger(preferred) && preferred > 0) {
      plWifiHours.value = Math.floor(preferred / 60);
      plWifiMinutes.value = preferred % 60;
    }
    plWifiConfirm.hidden = false;
    plWifiConfirm.addEventListener("click", function () {
      if (plWifiConfirmed()) {
        localStorage.removeItem(plWifiUntilKey);
      } else {
        var minutes = 300; // Compatibility with a page generated before duration inputs.
        if (plWifiDuration) {
          if (!plWifiHours.reportValidity() || !plWifiMinutes.reportValidity()) return;
          minutes = plWifiHours.valueAsNumber * 60 + plWifiMinutes.valueAsNumber;
          if (minutes < 1 || !Number.isSafeInteger(Date.now() + minutes * 60000)) {
            plWifiMinutes.focus();
            return window.alert("Enter a valid Wi-Fi duration of at least one minute.");
          }
        }
        localStorage.setItem(plWifiDurationKey, String(minutes));
        localStorage.setItem(plWifiUntilKey, String(Date.now() + minutes * 60000));
        plWifiLast = "";
      }
      plWifiRestoreTimer();
    });
  }
  window.addEventListener("pageshow", plWifiRestoreTimer);
  document.addEventListener("visibilitychange", plWifiRestoreTimer);
  window.addEventListener("storage", function (event) {
    if (event.key === plWifiUntilKey) plWifiRestoreTimer();
  });
  plWifiRestoreTimer();
}

// Use the worker's ignoreSearch semantics. Listing keys never reads video bodies.
var plOfflinePaths = new Set();
var plOfflineRevision = 0;
var plSinglePath = null;
var plBatchFile = null;
var plFileProgress = "";
function plShowProgress(progress) {
  var label = "Cancel " + progress;
  if (label === plFileProgress) return;
  plFileProgress = label;
  if (plSinglePath) plPreloadButton.textContent = label;
  // Only update the active file's controls, even in a large library.
  document.querySelectorAll(".pl-save-one.is-saving").forEach(function (button) {
    button.textContent = label;
  });
}
function plOfflineSupported(link) {
  // Keep in sync with the service worker's media route.
  return link.origin === location.origin && /\.(webm|mp4|m4a|mp3|opus|ogg|aac|wav|flac|mkv)$/i.test(link.pathname);
}
function plOfflinePaint() {
  document.querySelectorAll(".entry-row > a[href], .entry-title > a[href]").forEach(function (link) {
    var title = link.parentElement;
    var supported = plOfflineSupported(link);
    var saved = supported && plOfflinePaths.has(link.pathname);
    link.closest("li").classList.toggle("pl-offline", saved);
    var button = title.querySelector(".pl-save-one");
    var batch = !!plBatchFile && plBatchFile.path === link.pathname;
    var saving = batch || plSinglePath === link.pathname;
    if (!supported || !("caches" in window) || !navigator.serviceWorker) {
      if (button) button.remove();
      return;
    }
    // Keep the control outside the link so saving never starts playback
    // and the title copied into the playlist stays clean.
    if (!title.classList.contains("entry-title")) {
      title = document.createElement("span");
      title.className = "entry-title";
      link.replaceWith(title);
      title.appendChild(link);
    }
    if (!button) {
      button = document.createElement("button");
      button.type = "button";
      button.className = "pl-save-one";
      title.prepend(button);
    }
    button.disabled = saved || (!!plPreloadRun && !saving);
    button.classList.toggle("is-saving", saving && !saved);
    button.classList.toggle("is-batch", batch && !saved);
    var label = saved ? "✓ Offline" : saving ? plFileProgress : "↓ Offline";
    if (button.textContent !== label) button.textContent = label;
    button.title = (saved ? "Available offline: " : batch ? "Cancel this file and continue preload: " : saving ? "Cancel saving " :
      "Save for offline playback: ") + link.textContent;
  });
}
document.addEventListener("click", function (event) {
  var button = event.target.closest(".pl-save-one");
  if (!button || button.disabled) return;
  var li = button.closest("li");
  var link = li.querySelector(".entry-title > a");
  if (plBatchFile && plBatchFile.path === link.pathname) {
    plWifiSkipped.add(plBatchFile.href);
    return plBatchFile.controller.abort();
  }
  if (plSinglePath === link.pathname) {
    plWifiSkipped.add(link.getAttribute("href"));
    return plStopPreload(plPreloadPaused);
  }
  if (plPreloadRun) return;
  if (!navigator.serviceWorker.controller)
    return window.alert("Reload the page online to enable offline playback.");
  plStartPreload({href: link.getAttribute("href"), subs: li.dataset.subs});
});
async function plOfflineRefresh() {
  var revision = ++plOfflineRevision;
  var paths = new Set();
  try {
    if (navigator.serviceWorker && navigator.serviceWorker.controller && "caches" in window) {
      var cache = await caches.open("ytwatcher-media-v1");
      var keys = await cache.keys();
      keys.forEach(function (request) {
        var url = new URL(request.url);
        if (plOfflineSupported(url)) paths.add(url.pathname);
      });
    }
  } catch (e) { /* Storage unavailable: leave titles unmarked. */ }
  if (revision !== plOfflineRevision) return;
  plOfflinePaths = paths;
  plOfflinePaint();
}
if (navigator.serviceWorker) {
  navigator.serviceWorker.addEventListener("controllerchange", plOfflineRefresh);
  navigator.serviceWorker.addEventListener("message", function (event) {
    if (event.data === "ytwatcher-media-cached") plOfflineRefresh();
  });
}
window.addEventListener("pageshow", plOfflineRefresh);
window.addEventListener("offline", plOfflineRefresh);
document.addEventListener("visibilitychange", function () {
  if (!document.hidden) plOfflineRefresh();
});

function plPreloadRender(message) {
  if (plPauseAuto) plPauseAuto.hidden = !!plPreloadRun || plPreloadPaused || !navigator.serviceWorker || !("caches" in window);
  plPreloadButton.textContent = plSinglePath ? plFileProgress : plPreloadRun ? "Pause preload" :
    plPreloadPaused ? "Resume preload" : "Preload offline";
  plPreloadButton.title = plSinglePath ? "Cancel save" : plPreloadRun ? "Stop downloading and keep completed files" :
    "Cache the current playlist on this device for offline playback";
  plPreloadStatus.textContent = message || (plPreloadPaused ?
    "Paused. Completed files are saved." : "");
}
function plStopPreload(paused) {
  clearTimeout(plRetryTimer);
  plRetryItems = null;
  if (plPreloadRun) plPreloadRun.abort();
  if (plBatchFile) plBatchFile.controller.abort();
  plBatchFile = null;
  plPreloadRun = null;
  plSinglePath = null;
  plOfflinePaint();
  plPreloadPaused = paused;
  if (paused) localStorage.setItem(plPreloadKey, "1");
  else localStorage.removeItem(plPreloadKey);
  plPreloadRender();
}
window.addEventListener("storage", function (event) {
  if (event.key !== plPreloadKey) return;
  if (event.newValue === "1") plStopPreload(true);
  else {
    plPreloadPaused = false;
    plWifiLast = "";
    plPreloadRender();
  }
  plWifiCheck();
});
var plPartialPrefix = "ytwatcher-partial-v1:";
var plBlockSize = 2 * 1024 * 1024;
function plValidator(headers) {
  var tag = headers.get("ETag");
  if (tag && tag.startsWith('"')) return tag;
  var date = headers.get("Last-Modified");
  return Number.isFinite(Date.parse(date)) ? date : null;
}

// Keep checkpoints separate so playback and offline badges only see complete files.
async function plCacheMedia(cache, url, signal, progress) {
  var name = plPartialPrefix + new URL(url, location.href).href;
  var partial = await caches.open(name);
  var keys = await partial.keys();
  var saved = keys.length * plBlockSize;
  var meta = keys.length && new URL(keys[0].url).searchParams;
  var validator = meta && meta.get("validator");
  var total = meta && Number(meta.get("size"));
  function blockKey(index) {
    var key = new URL(".ytwatcher-block", location.href);
    key.search = new URLSearchParams({validator, size: total, index});
    return key.href;
  }
  var headers = {"X-YTWatcher-Preload": "1"};
  if (saved && saved < total && validator && keys.every((key, i) => key.url === blockKey(i))) {
    headers.Range = "bytes=" + saved + "-";
    headers["If-Range"] = validator;
    progress(Math.floor(100 * saved / total) + "%");
  }
  var response = await fetch(url, {signal, headers});
  var h = response.headers;
  if (headers.Range && (response.status === 416 || (response.status === 206 &&
      (h.get("Content-Range") !== "bytes " + saved + "-" + (total - 1) + "/" + total ||
       h.has("Content-Encoding") || plValidator(h) !== validator)))) {
    if (response.body) await response.body.cancel();
    response = await fetch(url, {signal, headers: {"X-YTWatcher-Preload": "1"}});
    h = response.headers;
    delete headers.Range;
  }
  if (response.status === 200) {
    // Includes servers ignoring Range and If-Range mismatches.
    if (keys.length) {
      await caches.delete(name);
      partial = await caches.open(name);
    }
    saved = 0;
    validator = plValidator(h);
    total = h.has("Content-Encoding") ? 0 : Number(h.get("Content-Length"));
  } else if (response.status !== 206 || !headers.Range) {
    throw plDownloadError(response);
  }
  var output = new Headers(h);
  output.delete("Content-Range");
  if (total) output.set("Content-Length", total);
  var reader = response.body.getReader();
  var received = saved, replay = 0, written = saved, buffered = 0, pieces = [];
  var checkpoint = validator && total > plBlockSize;
  var stream = new ReadableStream({
    async pull(controller) {
      if (signal.aborted) throw new DOMException("Stopped", "AbortError");
      // Replay one block at a time to bound memory even for very large videos.
      if (replay < saved) {
        var block = await partial.match(blockKey(replay / plBlockSize));
        var bytes = block && new Uint8Array(await block.arrayBuffer());
        if (!bytes || bytes.length !== plBlockSize) {
          await caches.delete(name);
          throw new Error("Missing download checkpoint");
        }
        replay += bytes.length;
        controller.enqueue(bytes);
        return;
      }
      var {done, value} = await reader.read();
      if (done) {
        if (total && received !== total) throw new Error("Incomplete media");
        controller.close();
        return;
      }
      received += value.length;
      if (total && received > total) throw new Error("Unexpected media length");
      progress(total ? Math.min(99, Math.floor(100 * received / total)) + "%" :
        received < 1048576 ? Math.ceil(received / 1024) + " KB" : (received / 1048576).toFixed(1) + " MB");
      var rest = value;
      while (checkpoint && rest.length) {
        var part = rest.subarray(0, plBlockSize - buffered);
        pieces.push(part);
        buffered += part.length;
        rest = rest.subarray(part.length);
        if (buffered === plBlockSize && written + buffered < total) {
          try {
            await partial.put(blockKey(written / plBlockSize), new Response(new Blob(pieces)));
            written += buffered;
          } catch (e) {
            checkpoint = false;
            await caches.delete(name);
          }
          buffered = 0;
          pieces = [];
        }
      }
      controller.enqueue(value);
    },
    cancel() { return reader.cancel(); }
  });
  try {
    await cache.put(url, new Response(stream, {headers: output}));
  } catch (e) {
    await reader.cancel().catch(function () {});
    if (e.name === "QuotaExceededError") await caches.delete(name);
    throw e;
  }
  await caches.delete(name);
  return true;
}
function plDownloadError(response) {
  var status = response.status;
  return Object.assign(new Error("HTTP " + status), {
    permanent: status < 500 && ![408, 425, 429].includes(status)
  });
}

function plRetryWait(signal, delay) {
  return new Promise(function (resolve) {
    var timer = setTimeout(finish, delay);
    function finish() {
      clearTimeout(timer);
      signal.removeEventListener("abort", finish);
      window.removeEventListener("online", finish);
      resolve();
    }
    signal.addEventListener("abort", finish);
    window.addEventListener("online", finish);
  });
}

// Each attempt gets its own signal. A stalled request must not cancel the
// playlist or look like a user pressing Cancel on the current row.
async function plCacheFile(cache, url, signal, refresh, showProgress) {
  if (!refresh && await cache.match(url, {ignoreSearch: true})) return;
  var run = plPreloadRun;
  var status = plPreloadStatus.textContent;
  var delays = [2000, 6000, 18000];
  for (var attempt = 0; !signal.aborted; attempt++) {
    if (run.automatic && !plWifiReady()) {
      plWifiCheck();
      throw new DOMException("Wi-Fi unavailable", "AbortError");
    }
    var transfer = new AbortController();
    var timeout;
    function stop() { transfer.abort(); }
    function heartbeat() {
      clearTimeout(timeout);
      timeout = setTimeout(stop, 60000);
    }
    signal.addEventListener("abort", stop);
    heartbeat();
    try {
      if (showProgress) {
        return await plCacheMedia(cache, url, transfer.signal, function (value) {
          heartbeat();
          if (!signal.aborted) showProgress(value);
        });
      }
      var response = await fetch(url, {signal: transfer.signal, headers: {"X-YTWatcher-Preload": "1"}});
      if (response.status !== 200) throw plDownloadError(response);
      await cache.put(url, response);
      return;
    } catch (e) {
      if (signal.aborted || e.permanent || e.name === "QuotaExceededError" || e.name === "SecurityError") throw e;
      if (attempt === delays.length) {
        run.retryLater.add(run.item);
        throw e;
      }
    } finally {
      clearTimeout(timeout);
      signal.removeEventListener("abort", stop);
    }
    plPreloadRender(status + " Retry " + (attempt + 1) + "/" + delays.length + " in " + delays[attempt]/1000 + "s");
    await plRetryWait(signal, delays[attempt]);
    if (signal.aborted) throw new DOMException("Stopped", "AbortError");
    plPreloadRender(status);
  }
}
plPreloadRender();
plWifiInit();
if (plPauseAuto) plPauseAuto.addEventListener("click", function () {
  plStopPreload(true);
  plWifiCheck();
});
plPreloadButton.addEventListener("click", function () {
  if (plPreloadRun) return plStopPreload(plSinglePath ? plPreloadPaused : true);
  plWifiSkipped.clear();
  plStartPreload();
});
async function plStartPreload(single, automaticItems) {
  if (!("caches" in window)) return window.alert("Caching is not supported by this browser");
  var items = automaticItems || (single ? [single] : plPreloadItems());
  if (!items.length) {
    if (plPreloadPaused) plStopPreload(false);
    return plPreloadRender("Add videos to the playlist first.");
  }
  var refreshExtras = !automaticItems && !single && plRefreshExtras && plRefreshExtras.checked;
  if (refreshExtras) plRefreshExtras.checked = false;
  if (single) {
    plSinglePath = new URL(single.href, location.href).pathname;
    plFileProgress = "Cancel 0%";
  } else {
    plPreloadPaused = false;
    localStorage.removeItem(plPreloadKey);
  }
  if (!single) clearTimeout(plRetryTimer);
  var run = plPreloadRun = new AbortController();
  run.automatic = !!automaticItems;
  run.retryLater = new Set();
  plOfflinePaint();
  var signal = run.signal;
  var done = 0, failed = 0, skipped = 0, dictPending = 0, coverage = {}, summary;
  plPreloadRender("Starting preload…");
  try {
    var cache = await caches.open("ytwatcher-media-v1");
    var expiryState = plCacheExpiryRead();
    plCacheExpiryRemember(expiryState);
    plCacheExpiryWrite(expiryState);
    for (var i = 0; i < items.length; i++) {
      var item = items[i];
      if (signal.aborted) return;
      if (run.automatic) {
        if (!plWifiReady()) { plWifiCheck(); return; }
        if (!pl.some(entry => entry.href === item.href) && !plPendingLatest.some(entry => entry.href === item.href)) continue;
        run.item = item.href;
      }
      plPreloadRender("Caching " + (i + 1) + "/" + items.length + "…");
      var file = null;
      try {
        var cached = await cache.match(item.href, {ignoreSearch: true});
        if (signal.aborted) return;
        if (!cached && !single) {
          // A row cancellation skips this item; the playlist has its own controller.
          file = plBatchFile = {href: item.href, path: new URL(item.href, location.href).pathname, controller: new AbortController()};
          plFileProgress = "Cancel 0%";
          plOfflinePaint();
        }
        if (!cached) await plCacheFile(cache, item.href, file ? file.controller.signal : signal, true, plShowProgress);
        if (signal.aborted) return;
        if (file && file.controller.signal.aborted) { skipped++; continue; }
        plPublishLatest(item.href);
        if (single) plShowProgress("100%");
        if (!cached || single) await plOfflineRefresh();
        done++;
      } catch (e) {
        if (signal.aborted) return;
        if (file && file.controller.signal.aborted) {
          skipped++;
          continue;
        }
        if (single) throw e;
        failed++;
      } finally {
        if (file && plBatchFile === file) {
          plBatchFile = null;
          if (!plOfflinePaths.has(file.path)) plOfflinePaint();
        }
      }
      var subs = {};
      try { subs = JSON.parse(item.subs || "{}"); } catch (e) {}
      for (var lang in subs) {
        if (signal.aborted) return;
        try { await plCacheFile(cache, subs[lang], signal, refreshExtras); }
        catch (e) { failed++; }
        if (signal.aborted) return;
        try {
          var saved = !refreshExtras && await cache.match(plDictionaryURL(subs[lang]), {ignoreSearch: true});
          var dictionary = null;
          if (saved && saved.ok) {
            try { dictionary = await saved.json(); } catch (e) { /* Replace a damaged cache entry. */ }
          }
          if (signal.aborted) return;
          if (!(dictionary && dictionary._meta && dictionary._meta.version >= 2)) {
            dictionary = await plPrepareDictionary(item, lang, subs[lang], cache, signal);
          }
          var counts = dictionary._meta && dictionary._meta.coverage || {};
          Object.keys(counts).forEach(function (target) {
            if (!coverage[target]) coverage[target] = {found: 0, total: 0};
            coverage[target].found += counts[target].found;
            coverage[target].total += counts[target].total;
          });
        } catch (e) { dictPending++; }
      }
    }
    summary = "Cached " + done + " files" + (skipped ? " (" + skipped + " skipped)" : "") +
      (failed ? " (" + failed + " failed)" : "") +
      (dictPending ? " — " + dictPending + " word dictionaries unavailable" : "");
    var words = Object.keys(coverage).map(function (target) {
      var count = coverage[target];
      return target.toUpperCase() + " " + (count.total ? Math.round(100 * count.found / count.total) : 0) + "%";
    }).join(" · ");
    if (words) summary += ". Offline word coverage: " + words + ". Missing words need a connection.";
  } catch (e) {
    summary = "Preload failed: " + (e.message || e);
  } finally {
    if (plPreloadRun === run) {
      plPreloadRun = null;
      plSinglePath = null;
      plOfflinePaint();
      if (run.retryLater.size && run.automatic) {
        // Finish the rest of the queue before another pass. Recheck Wi-Fi,
        // watched state, cancellations and the live playlist at that point.
        summary += " Retrying failed downloads in 2 minutes.";
        plRetryTimer = setTimeout(function () {
          plRetryItems = run.retryLater;
          plWifiCheck();
        }, 120000);
      }
      plPreloadRender(summary);
      plWifiCheck();
      if (single && !done) window.alert(summary);
    }
  }
}
