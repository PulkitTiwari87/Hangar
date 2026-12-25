"use strict";
// The landing page's moving parts: branches flowing into main, the theme picker and card spotlights.
(() => {
  const root = document.documentElement;
  const still = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const canvas = document.createElement("canvas");
  canvas.className = "threads";
  canvas.setAttribute("aria-hidden", "true");
  const ctx = canvas.getContext("2d");
  const BRANCHES = [-.46, -.3, -.15, .12, .27, .44].map((offset, i) => ({ offset, colour: i % 3, speed: .05 + (i % 4) * .012, phase: i * 1.7 }));
  const pointer = { x: -999, y: 0, tx: -999, ty: 0 };
  let width = 0, height = 0, colours = [], blend = "lighter", frame = 0;

  function readTheme() {
    const style = getComputedStyle(root);
    colours = ["--c1", "--c2", "--c3"].map((name) => style.getPropertyValue(name).trim());
    blend = style.getPropertyValue("--blend").trim();
  }
  function resize() {
    const scale = Math.min(devicePixelRatio || 1, 2);
    width = canvas.clientWidth;
    height = canvas.clientHeight;
    canvas.width = width * scale;
    canvas.height = height * scale;
    ctx.setTransform(scale, 0, 0, scale, 0, 0);
  }
  // Where a branch is at u (0 = far left, 1 = the merge point).
  function point(branch, u, time, strand) {
    const mergeX = width * .84, mainY = height * .52;
    const ease = u * u * (3 - 2 * u);
    const x = -40 + (mergeX + 40) * u;
    const startY = mainY + branch.offset * height * .96;
    const wave = Math.sin(u * 5 + time * .9 + branch.phase + strand * .28) * (16 + strand * 2.4) * (1 - ease);
    const pull = Math.exp(-((x - pointer.x) ** 2) / 40000) * (pointer.y - mainY) * .12 * (1 - ease);
    return [x, startY + (mainY - startY) * ease + wave + pull];
  }
  function draw(ms) {
    const time = ms / 1000;
    pointer.x += (pointer.tx - pointer.x) * .06;
    pointer.y += (pointer.ty - pointer.y) * .06;
    ctx.clearRect(0, 0, width, height);
    ctx.globalCompositeOperation = blend;
    for (const branch of BRANCHES) {
      ctx.strokeStyle = ctx.fillStyle = colours[branch.colour];
      ctx.lineWidth = 1.3;
      for (let strand = 0; strand < 7; strand++) {
        ctx.globalAlpha = .34 - strand * .04;
        ctx.beginPath();
        for (let i = 0; i <= 60; i++) ctx.lineTo(...point(branch, i / 60, time, strand));
        ctx.stroke();
      }
      for (let k = 0; k < 2; k++) { // commits travelling down the branch
        const u = (time * branch.speed + k / 2 + branch.phase * .13) % 1;
        const [x, y] = point(branch, u, time, 0);
        ctx.globalAlpha = .18; ctx.beginPath(); ctx.arc(x, y, 12, 0, 7); ctx.fill();
        ctx.globalAlpha = 1; ctx.beginPath(); ctx.arc(x, y, 4, 0, 7); ctx.fill();
      }
    }
    const [mx, my] = point(BRANCHES[0], 1, time, 0); // main carries on to the right
    ctx.strokeStyle = colours[0];
    for (const [line, alpha] of [[14, .12], [5, .45], [2, 1]]) {
      ctx.lineWidth = line; ctx.globalAlpha = alpha;
      ctx.beginPath(); ctx.moveTo(mx, my); ctx.lineTo(width + 20, my); ctx.stroke();
    }
    ctx.globalAlpha = .2; ctx.fillStyle = colours[1];
    ctx.beginPath(); ctx.arc(mx, my, 24 * (1 + Math.sin(time * 2.4) * .18), 0, 7); ctx.fill();
    ctx.globalAlpha = 1; ctx.beginPath(); ctx.arc(mx, my, 8, 0, 7); ctx.fill();
    ctx.globalCompositeOperation = "source-over";
  }
  function loop(ms) {
    frame = 0;
    if (!canvas.isConnected || !canvas.clientWidth) return;
    draw(ms);
    if (!still && !document.hidden) frame = requestAnimationFrame(loop);
  }
  const wake = () => { if (!frame) frame = requestAnimationFrame(loop); };

  function setTheme(name) {
    root.dataset.theme = name;
    try { localStorage.setItem("hangar-theme", name); } catch { /* storage is off */ }
    for (const button of document.querySelectorAll("[data-pick]")) button.setAttribute("aria-pressed", String(button.dataset.pick === name));
    readTheme();
    wake();
  }

  // One canvas for the whole app: a view that wants it has an element with the class "stage".
  window.fx = {
    attach(stage) {
      if (!stage) return canvas.remove();
      stage.prepend(canvas);
      resize();
      wake();
    },
  };

  for (const button of document.querySelectorAll("[data-pick]")) button.addEventListener("click", () => setTheme(button.dataset.pick));
  setTheme(root.dataset.theme || "aurora");
  addEventListener("resize", () => { if (canvas.isConnected) { resize(); wake(); } });
  document.addEventListener("visibilitychange", wake);
  addEventListener("pointermove", (e) => {
    if (canvas.isConnected) {
      const box = canvas.getBoundingClientRect();
      pointer.tx = e.clientX - box.left;
      pointer.ty = e.clientY - box.top;
    }
    const card = e.target.closest?.(".spot");
    if (card) {
      const box = card.getBoundingClientRect();
      card.style.setProperty("--x", e.clientX - box.left + "px");
      card.style.setProperty("--y", e.clientY - box.top + "px");
    }
  }, { passive: true });
})();
