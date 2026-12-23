import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));

function escapeHtml(raw) {
  return String(raw ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function resolveGsapSource() {
  const candidates = [
    path.join(__dirname, "node_modules", "gsap", "dist", "gsap.min.js"),
    path.join(process.cwd(), "node_modules", "gsap", "dist", "gsap.min.js"),
  ];
  for (const cand of candidates) {
    if (fs.existsSync(cand)) return cand;
  }
  throw new Error("gsap.min.js not found in node_modules");
}

function sceneAccent(sceneType) {
  switch (String(sceneType || "fact").toLowerCase()) {
    case "hook":
      return { badgeBg: "#E30613", pillBorder: "#E30613", eyebrow: "KURZ ERKLÄRT" };
    case "tip":
      return { badgeBg: "#1A9BA5", pillBorder: "#1A9BA5", eyebrow: "APOTHEKEN-TIPP" };
    case "check":
      return { badgeBg: "#D97706", pillBorder: "#F59E0B", eyebrow: "WICHTIG" };
    case "cta":
      return { badgeBg: "#E30613", pillBorder: "#1A9BA5", eyebrow: "RIESINGER APOTHEKEN" };
    default:
      return { badgeBg: "#1A9BA5", pillBorder: "#1A9BA5", eyebrow: "DER FAKT" };
  }
}

export function buildHyperframesHtml({
  title,
  scenes,
  sceneStarts,
  sceneDurations,
  totalDuration,
  logoB64,
  bgB64,
  captionChunks,
}) {
  const safeTotal = Math.max(0.5, Number(totalDuration) || 5);
  const bgStyle = bgB64
    ? `background-image: url('data:image/png;base64,${bgB64}');`
    : "background: linear-gradient(155deg, #06222B 0%, #0B3E4B 55%, #072A34 100%);";

  const logoHtml = logoB64
    ? `<img src="data:image/png;base64,${logoB64}" alt="Riesinger Logo" class="brand-logo" />`
    : `<div class="brand-logo-fallback">R</div>`;

  const scenesHtml = scenes
    .map((scene, idx) => {
      const accent = sceneAccent(scene.scene_type);
      const badgeText = escapeHtml(scene.badge || accent.eyebrow);
      const headline = escapeHtml(scene.on_screen_title || title || "Riesinger Ratgeber");
      const bullets = Array.isArray(scene.on_screen_bullets)
        ? scene.on_screen_bullets.filter((b) => String(b || "").trim()).slice(0, 4)
        : [];
      const bulletsHtml = bullets
        .map(
          (b, bi) => `
          <div class="bullet-item" id="s${idx}-b${bi}">
            <span class="bullet-dot" style="background:${accent.badgeBg};"></span>
            <span class="bullet-text">${escapeHtml(b)}</span>
          </div>`
        )
        .join("\n");

      const isHook = String(scene.scene_type || "").toLowerCase() === "hook";
      const isCta = String(scene.scene_type || "").toLowerCase() === "cta";
      const titleClass = isHook ? "scene-title scene-title-hook" : "scene-title";
      const ctaFooter = isCta
        ? `<div class="cta-strip" id="s${idx}-cta">
             <div class="cta-domain">riesinger24.de/news</div>
             <div class="cta-branches">Wertingen · Dillingen · Gundelfingen · Meitingen · Buttenwiesen · Altenmünster</div>
           </div>`
        : "";

      return `
      <section class="scene" id="scene-${idx}" style="opacity:0; transform: translateY(36px) scale(0.985);">
        <div class="scene-card" style="border-top-color:${accent.badgeBg};">
          <div class="badge-row">
            <span class="scene-badge" id="s${idx}-badge" style="background:${accent.badgeBg};">${badgeText}</span>
            <span class="scene-counter">${idx + 1} / ${scenes.length}</span>
          </div>
          <h1 class="${titleClass}" id="s${idx}-title">${headline}</h1>
          ${bullets.length ? `<div class="bullets-list">${bulletsHtml}</div>` : ""}
          ${ctaFooter}
        </div>
      </section>`;
    })
    .join("\n");

  const captionsHtml = captionChunks
    .map(
      (chunk, ci) =>
        `<div class="caption-pill" id="cap-${ci}" style="opacity:0; transform: translateY(14px);">
          <div class="caption-inner">${escapeHtml(chunk.text)}</div>
        </div>`
    )
    .join("\n");

  const timelineSteps = [];
  timelineSteps.push(
    `tl.fromTo("#progress-fill", { scaleX: 0 }, { scaleX: 1, duration: ${safeTotal.toFixed(3)}, ease: "none" }, 0);`
  );

  scenes.forEach((scene, idx) => {
    const start = Number(sceneStarts[idx] || 0);
    const dur = Math.max(0.5, Number(sceneDurations[idx] || 3));
    const fadeIn = Math.min(0.42, dur * 0.16);
    const fadeOut = Math.min(0.32, dur * 0.14);
    const exitAt = Math.max(start + fadeIn + 0.1, start + dur - fadeOut);

    timelineSteps.push(
      `tl.fromTo("#scene-${idx}", { opacity: 0, y: 38, scale: 0.98 }, { opacity: 1, y: 0, scale: 1, duration: ${fadeIn.toFixed(3)}, ease: "power3.out" }, ${start.toFixed(3)});`
    );
    timelineSteps.push(
      `tl.fromTo("#s${idx}-badge", { opacity: 0, x: -18 }, { opacity: 1, x: 0, duration: 0.30, ease: "power2.out" }, ${(start + 0.08).toFixed(3)});`
    );
    timelineSteps.push(
      `tl.fromTo("#s${idx}-title", { opacity: 0, y: 18 }, { opacity: 1, y: 0, duration: 0.36, ease: "power2.out" }, ${(start + 0.14).toFixed(3)});`
    );

    const bullets = Array.isArray(scene.on_screen_bullets)
      ? scene.on_screen_bullets.filter((b) => String(b || "").trim()).slice(0, 4)
      : [];
    bullets.forEach((_, bi) => {
      const bStart = start + 0.28 + bi * 0.18;
      if (bStart < exitAt - 0.1) {
        timelineSteps.push(
          `tl.fromTo("#s${idx}-b${bi}", { opacity: 0, x: -16 }, { opacity: 1, x: 0, duration: 0.32, ease: "power2.out" }, ${bStart.toFixed(3)});`
        );
      }
    });

    if (String(scene.scene_type || "").toLowerCase() === "cta") {
      timelineSteps.push(
        `tl.fromTo("#s${idx}-cta", { opacity: 0, y: 16 }, { opacity: 1, y: 0, duration: 0.34, ease: "power2.out" }, ${(start + 0.35).toFixed(3)});`
      );
    }

    if (idx < scenes.length - 1) {
      timelineSteps.push(
        `tl.to("#scene-${idx}", { opacity: 0, y: -24, scale: 0.985, duration: ${fadeOut.toFixed(3)}, ease: "power2.in" }, ${exitAt.toFixed(3)});`
      );
    }
  });

  captionChunks.forEach((chunk, ci) => {
    const cs = Number(chunk.start || 0);
    const cd = Math.max(0.25, Number(chunk.end || cs + 1) - cs);
    const inDur = Math.min(0.14, cd * 0.22);
    const outDur = Math.min(0.12, cd * 0.2);
    const outAt = Math.max(cs + inDur + 0.05, cs + cd - outDur);
    timelineSteps.push(
      `tl.fromTo("#cap-${ci}", { opacity: 0, y: 12 }, { opacity: 1, y: 0, duration: ${inDur.toFixed(3)}, ease: "power2.out" }, ${cs.toFixed(3)});`
    );
    timelineSteps.push(
      `tl.to("#cap-${ci}", { opacity: 0, y: -8, duration: ${outDur.toFixed(3)}, ease: "power2.in" }, ${outAt.toFixed(3)});`
    );
  });

  return `<!doctype html>
<html lang="de">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=1080, height=1920, initial-scale=1" />
  <title>${escapeHtml(title || "Riesinger Short")}</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    html, body {
      width: 1080px;
      height: 1920px;
      overflow: hidden;
      background: #082F3A;
      font-family: "Liberation Sans", "DejaVu Sans", Arial, sans-serif;
      color: #F0F6F7;
      -webkit-font-smoothing: antialiased;
    }
    #root {
      position: relative;
      width: 1080px;
      height: 1920px;
      overflow: hidden;
      background: #082F3A;
    }
    .backdrop {
      position: absolute;
      inset: -32px;
      ${bgStyle}
      background-size: cover;
      background-position: center;
      filter: blur(22px) brightness(0.45);
      transform: scale(1.06);
    }
    .scrim {
      position: absolute;
      inset: 0;
      background: linear-gradient(
        180deg,
        rgba(8, 47, 58, 0.88) 0%,
        rgba(8, 47, 58, 0.78) 42%,
        rgba(6, 34, 43, 0.94) 100%
      );
    }
    .accent-orb-top {
      position: absolute;
      width: 680px;
      height: 680px;
      top: -220px;
      right: -200px;
      border-radius: 50%;
      background: radial-gradient(circle, rgba(26, 155, 165, 0.30) 0%, rgba(26, 155, 165, 0) 70%);
    }
    .accent-orb-bottom {
      position: absolute;
      width: 580px;
      height: 580px;
      bottom: -200px;
      left: -180px;
      border-radius: 50%;
      background: radial-gradient(circle, rgba(227, 6, 19, 0.16) 0%, rgba(227, 6, 19, 0) 72%);
    }
    .progress-track {
      position: absolute;
      top: 0;
      left: 0;
      right: 0;
      height: 14px;
      background: rgba(255, 255, 255, 0.16);
      z-index: 40;
    }
    #progress-fill {
      width: 100%;
      height: 100%;
      background: linear-gradient(90deg, #1A9BA5 0%, #38C6D0 60%, #E30613 100%);
      transform-origin: left center;
      transform: scaleX(0);
    }
    .header-bar {
      position: absolute;
      top: 96px;
      left: 72px;
      right: 72px;
      display: flex;
      align-items: center;
      gap: 24px;
      padding: 20px 28px;
      border-radius: 28px;
      background: rgba(255, 255, 255, 0.96);
      box-shadow: 0 20px 48px rgba(0, 0, 0, 0.28);
      z-index: 30;
    }
    .brand-logo {
      width: 76px;
      height: 76px;
      object-fit: contain;
      flex-shrink: 0;
    }
    .brand-logo-fallback {
      width: 76px;
      height: 76px;
      border-radius: 18px;
      background: #E30613;
      color: #FFFFFF;
      font-size: 46px;
      font-weight: 800;
      display: flex;
      align-items: center;
      justify-content: center;
      flex-shrink: 0;
    }
    .brand-meta {
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .brand-name {
      font-size: 36px;
      font-weight: 800;
      color: #082F3A;
      letter-spacing: -0.02em;
    }
    .brand-sub {
      font-size: 24px;
      font-weight: 600;
      color: #1A9BA5;
    }
    .stage {
      position: absolute;
      top: 290px;
      left: 72px;
      right: 72px;
      bottom: 470px;
      display: flex;
      align-items: center;
      justify-content: center;
      z-index: 20;
    }
    .scene {
      position: absolute;
      inset: 0;
      display: flex;
      align-items: center;
      justify-content: center;
      will-change: transform, opacity;
    }
    .scene-card {
      width: 100%;
      background: rgba(255, 255, 255, 0.97);
      border-radius: 40px;
      border-top: 16px solid #1A9BA5;
      padding: 62px 58px 66px;
      box-shadow: 0 34px 80px rgba(0, 0, 0, 0.36);
      color: #082F3A;
      display: flex;
      flex-direction: column;
      gap: 38px;
    }
    .badge-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
    }
    .scene-badge {
      display: inline-block;
      padding: 14px 30px;
      border-radius: 999px;
      color: #FFFFFF;
      font-size: 26px;
      font-weight: 800;
      letter-spacing: 0.08em;
      text-transform: uppercase;
    }
    .scene-counter {
      font-size: 26px;
      font-weight: 700;
      color: #4A6A73;
    }
    .scene-title {
      font-size: 58px;
      line-height: 1.16;
      font-weight: 800;
      color: #082F3A;
      letter-spacing: -0.025em;
      word-break: break-word;
    }
    .scene-title-hook {
      font-size: 66px;
      line-height: 1.13;
    }
    .bullets-list {
      display: flex;
      flex-direction: column;
      gap: 24px;
    }
    .bullet-item {
      display: flex;
      align-items: flex-start;
      gap: 22px;
      padding: 24px 28px;
      border-radius: 24px;
      background: #F0F6F7;
      border: 2px solid #D9E8EC;
    }
    .bullet-dot {
      width: 22px;
      height: 22px;
      border-radius: 50%;
      margin-top: 10px;
      flex-shrink: 0;
    }
    .bullet-text {
      font-size: 36px;
      line-height: 1.32;
      font-weight: 600;
      color: #0D3946;
    }
    .cta-strip {
      margin-top: 6px;
      padding: 28px 32px;
      border-radius: 26px;
      background: #082F3A;
      color: #FFFFFF;
      text-align: center;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .cta-domain {
      font-size: 40px;
      font-weight: 800;
      color: #FFFFFF;
      letter-spacing: -0.01em;
    }
    .cta-branches {
      font-size: 24px;
      line-height: 1.35;
      color: #B6DCE0;
      font-weight: 600;
    }
    .caption-zone {
      position: absolute;
      left: 64px;
      right: 64px;
      bottom: 290px;
      min-height: 150px;
      display: flex;
      align-items: center;
      justify-content: center;
      z-index: 35;
      pointer-events: none;
    }
    .caption-pill {
      position: absolute;
      left: 0;
      right: 0;
      display: flex;
      justify-content: center;
      will-change: transform, opacity;
    }
    .caption-inner {
      max-width: 940px;
      padding: 24px 38px;
      border-radius: 28px;
      background: rgba(8, 47, 58, 0.94);
      border: 3px solid #1A9BA5;
      color: #FFFFFF;
      font-size: 40px;
      line-height: 1.28;
      font-weight: 700;
      text-align: center;
      box-shadow: 0 18px 46px rgba(0, 0, 0, 0.42);
    }
    .footer-safe {
      position: absolute;
      left: 72px;
      right: 72px;
      bottom: 112px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      font-size: 24px;
      font-weight: 600;
      color: rgba(240, 246, 247, 0.72);
      z-index: 25;
    }
  </style>
</head>
<body>
  <div id="root"
       data-composition-id="main"
       data-start="0"
       data-duration="${safeTotal.toFixed(3)}"
       data-width="1080"
       data-height="1920">
    <div class="backdrop"></div>
    <div class="scrim"></div>
    <div class="accent-orb-top"></div>
    <div class="accent-orb-bottom"></div>

    <div class="progress-track"><div id="progress-fill"></div></div>

    <header class="header-bar">
      ${logoHtml}
      <div class="brand-meta">
        <div class="brand-name">Riesinger Apotheken</div>
        <div class="brand-sub">Gesundheitswissen · riesinger24.de</div>
      </div>
    </header>

    <main class="stage">
      ${scenesHtml}
    </main>

    <div class="caption-zone">
      ${captionsHtml}
    </div>

    <footer class="footer-safe">
      <span>Pharmazeutische Beratung vor Ort</span>
      <span>HWG-konformer Ratgeber</span>
    </footer>
  </div>

  <script src="./gsap.min.js"></script>
  <script>
    (function() {
      window.__timelines = window.__timelines || {};
      const tl = gsap.timeline({ paused: true });
      ${timelineSteps.join("\n      ")}
      window.__timelines["main"] = tl;
    })();
  </script>
</body>
</html>
`;
}

export function writeHyperframesProject(workDir, payload) {
  const gsapSrc = resolveGsapSource();
  fs.copyFileSync(gsapSrc, path.join(workDir, "gsap.min.js"));
  const html = buildHyperframesHtml(payload);
  const indexPath = path.join(workDir, "index.html");
  fs.writeFileSync(indexPath, html, "utf-8");
  return indexPath;
}
