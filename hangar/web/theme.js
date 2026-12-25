"use strict";
// Runs before the page is drawn, so the saved theme does not flash.
(() => {
  let saved = null;
  try { saved = localStorage.getItem("hangar-theme"); } catch { /* storage is off */ }
  document.documentElement.dataset.theme = ["aurora", "candy", "daylight"].includes(saved) ? saved : "aurora";
})();
