// Shared by the native video tracks and the custom audio subtitle panel.
var plSubtitleSelect = document.getElementById("pl-subtitle-language");
var plSubtitleLabel = document.getElementById("pl-subtitle-label");
var plChangingTracks = false;
var plSubtitleNames = {en: "English", de: "Deutsch", es: "Español", zh: "中文",
  fr: "Français", nl: "Nederlands", it: "Italiano", pt: "Português",
  ja: "日本語", ru: "Русский"};

function plSubtitleLanguages(subs) {
  // YouTube uses target-source codes such as de-en-US for translated tracks.
  // Prefer an untranslated track by default; keep every track selectable.
  function translated(code) {
    var parts = code.split("-");
    return parts.length > 1 && Object.hasOwn(plSubtitleNames, parts[1]);
  }
  return Object.keys(subs).sort(function (a, b) {
    return Number(translated(a)) - Number(translated(b)) ||
      Number(a.includes("-")) - Number(b.includes("-")) || a.localeCompare(b);
  });
}

function plSelectedSubtitle(item, subs) {
  return Object.hasOwn(subs, item.subtitleLang) ? item.subtitleLang : plSubtitleLanguages(subs)[0];
}

function plFillSubtitleSelector(item, subs) {
  var langs = plSubtitleLanguages(subs), selected = plSelectedSubtitle(item, subs);
  plSubtitleSelect.replaceChildren();
  langs.forEach(function (lang) {
    var name = plSubtitleNames[lang.split("-")[0]] || lang;
    // Keep distinct regional/original/translated variants distinguishable.
    plSubtitleSelect.add(new Option(name + (lang.includes("-") ? " (" + lang + ")" : ""), lang));
  });
  plSubtitleSelect.value = selected || "";
  plSubtitleLabel.hidden = langs.length < 2;
  return selected;
}

function plActivateSubtitle(lang) {
  plChangingTracks = true;
  plVideo.querySelectorAll("track").forEach(function (element) {
    element.track.mode = element.srclang === lang ? "showing" : "disabled";
  });
  plChangingTracks = false;
}

function plResetSubtitleTools() {
  plClearCopyFallback();
  plSentenceClear();
  plSentenceCueSource = null;
  plSentenceTimeline = null;
  plDictClear();
  plCopyStatus.textContent = "";
}

plSubtitleSelect.addEventListener("change", function () {
  var item = pl[plIndex];
  if (!item) return;
  item.subtitleLang = plSubtitleSelect.value;
  plSave();
  plResetSubtitleTools();
  plActivateSubtitle(item.subtitleLang);
  // Fetch through the existing offline cache; media position and playback stay intact.
  plLoadSubs(item);
  plUpdateSubs();
});

function plNativeSubtitleChange() {
  if (plChangingTracks || plVideo.classList.contains("audio-only")) return;
  var item = pl[plIndex];
  if (!item) return;
  var track = Array.from(plVideo.textTracks).find(function (t) { return t.mode === "showing"; });
  if (track && plSubtitleSelect.value !== track.language &&
      Array.from(plSubtitleSelect.options).some(function (o) { return o.value === track.language; })) {
    item.subtitleLang = track.language;
    plSubtitleSelect.value = track.language;
    plSave();
    plResetSubtitleTools();
    plLoadSubs(item);
  }
  plUpdateSubs();
}
