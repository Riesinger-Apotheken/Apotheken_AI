import http from "node:http";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import crypto from "node:crypto";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { writeHyperframesProject } from "./template_builder.mjs";

const execFileAsync = promisify(execFile);

const PORT = Number(process.env.PORT || 8098);
const MAX_BODY_BYTES = 64 * 1024 * 1024;
const SCENE_PAUSE_SEC = 0.35;

let renderQueue = Promise.resolve();
let activeJobs = 0;

function enqueueExclusive(fn) {
  const run = async () => {
    activeJobs += 1;
    try {
      return await fn();
    } finally {
      activeJobs -= 1;
    }
  };
  const next = renderQueue.then(run, run);
  renderQueue = next.then(() => undefined, () => undefined);
  return next;
}

function sendJson(res, statusCode, payload) {
  const body = JSON.stringify(payload);
  res.writeHead(statusCode, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": Buffer.byteLength(body),
  });
  res.end(body);
}

function checkBearerAuth(req, res) {
  const expected = String(process.env.MEDIA_RENDERER_API_KEY || "").trim();
  if (!expected) {
    sendJson(res, 503, { detail: "MEDIA_RENDERER_API_KEY is not configured" });
    return false;
  }
  const auth = String(req.headers.authorization || "");
  if (!auth.startsWith("Bearer ")) {
    sendJson(res, 401, { detail: "Missing Bearer token" });
    return false;
  }
  const token = auth.slice(7).trim();
  const a = Buffer.from(token, "utf-8");
  const b = Buffer.from(expected, "utf-8");
  if (a.length !== b.length || !crypto.timingSafeEqual(a, b)) {
    sendJson(res, 403, { detail: "Invalid Bearer token" });
    return false;
  }
  return true;
}

function readJsonBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    req.on("data", (chunk) => {
      total += chunk.length;
      if (total > MAX_BODY_BYTES) {
        reject(Object.assign(new Error("Payload too large"), { statusCode: 413 }));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on("end", () => {
      try {
        const raw = Buffer.concat(chunks).toString("utf-8");
        resolve(raw ? JSON.parse(raw) : {});
      } catch (err) {
        reject(Object.assign(new Error(`Invalid JSON: ${err.message}`), { statusCode: 400 }));
      }
    });
    req.on("error", reject);
  });
}

async function probeDuration(filePath) {
  const { stdout } = await execFileAsync("ffprobe", [
    "-v",
    "error",
    "-show_entries",
    "format=duration",
    "-of",
    "default=noprint_wrappers=1:nokey=1",
    filePath,
  ]);
  const val = parseFloat(stdout.trim());
  return Number.isFinite(val) && val > 0 ? val : 0;
}

function fmtSrtTime(sec) {
  const msTotal = Math.max(0, Math.round(sec * 1000));
  const h = Math.floor(msTotal / 3600000);
  const m = Math.floor((msTotal % 3600000) / 60000);
  const s = Math.floor((msTotal % 60000) / 1000);
  const ms = msTotal % 1000;
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")},${String(ms).padStart(3, "0")}`;
}

function fmtAssTime(sec) {
  const csTotal = Math.max(0, Math.round(sec * 100));
  const h = Math.floor(csTotal / 360000);
  const m = Math.floor((csTotal % 360000) / 6000);
  const s = Math.floor((csTotal % 6000) / 100);
  const cs = csTotal % 100;
  return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}.${String(cs).padStart(2, "0")}`;
}

function splitCaptionChunks(text, startSec, durationSec, maxWords = 7) {
  const words = String(text || "").trim().split(/\s+/).filter(Boolean);
  if (!words.length) return [];
  const phrases = [];
  for (let i = 0; i < words.length; i += maxWords) {
    phrases.push(words.slice(i, i + maxWords).join(" "));
  }
  const totalWeight = phrases.reduce((acc, p) => acc + Math.max(1, p.length), 0);
  const chunks = [];
  let cursor = startSec;
  phrases.forEach((p, idx) => {
    const share = (Math.max(1, p.length) / totalWeight) * Math.max(0.4, durationSec - 0.2);
    const end = idx === phrases.length - 1 ? startSec + Math.max(0.4, durationSec - 0.08) : cursor + share;
    chunks.push({ text: p, start: cursor, end });
    cursor = end;
  });
  return chunks;
}

function buildSrt(chunks) {
  return chunks
    .map((c, idx) => `${idx + 1}\n${fmtSrtTime(c.start)} --> ${fmtSrtTime(c.end)}\n${c.text}\n`)
    .join("\n");
}

function buildAssSubtitles(chunks) {
  const header = [
    "[Script Info]",
    "ScriptType: v4.00+",
    "PlayResX: 1080",
    "PlayResY: 1920",
    "WrapStyle: 2",
    "",
    "[V4+ Styles]",
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
    // BGR for #082F3A is &H003A2F08
    "Style: Default,Liberation Sans,44,&H00FFFFFF,&H00FFFFFF,&H003A2F08,&H003A2F08,1,0,0,0,100,100,0,0,3,16,0,2,80,80,300,1",
    "",
    "[Events]",
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
  ];
  for (const c of chunks) {
    const txt = String(c.text || "").replace(/\n/g, "\\N").replace(/[{}]/g, "");
    header.push(`Dialogue: 0,${fmtAssTime(c.start)},${fmtAssTime(c.end)},Default,,0,0,0,,${txt}`);
  }
  return header.join("\n") + "\n";
}

function estimateSilenceSeconds(spokenText) {
  const words = String(spokenText || "").trim().split(/\s+/).filter(Boolean).length;
  return Math.max(4.0, Math.min(12.0, words / 2.3));
}

async function normalizeAudioFile(inPath, outPath, maxSeconds) {
  const args = ["-y", "-i", inPath, "-ac", "1", "-ar", "24000", "-c:a", "pcm_s16le"];
  args.push("-af", "highpass=f=80,loudnorm=I=-16:TP=-1.5:LRA=11");
  if (maxSeconds && maxSeconds > 0) {
    args.push("-t", String(maxSeconds));
  }
  args.push(outPath);
  await execFileAsync("ffmpeg", args, { maxBuffer: 10 * 1024 * 1024 });
}

async function makeSilenceWav(outPath, durationSec) {
  await execFileAsync(
    "ffmpeg",
    [
      "-y",
      "-f",
      "lavfi",
      "-i",
      "anullsrc=r=24000:cl=mono",
      "-t",
      durationSec.toFixed(3),
      "-c:a",
      "pcm_s16le",
      outPath,
    ],
    { maxBuffer: 10 * 1024 * 1024 }
  );
}

async function runHyperframesRender(workDir, outMp4, fps) {
  const hfBin = path.join(process.cwd(), "node_modules", ".bin", "hyperframes");
  const cmd = fs.existsSync(hfBin) ? hfBin : "npx";
  const baseArgs = fs.existsSync(hfBin) ? [] : ["--no-install", "hyperframes"];
  const args = [
    ...baseArgs,
    "render",
    "--output",
    outMp4,
    "--fps",
    String(fps),
    "--low-memory-mode",
    "--no-browser-gpu",
    "--frames-cache-dir=off",
  ];
  await execFileAsync(cmd, args, {
    cwd: workDir,
    timeout: 240000,
    maxBuffer: 20 * 1024 * 1024,
    env: {
      ...process.env,
      CHROME_PATH: process.env.CHROME_PATH || "/usr/local/bin/chromium-docker",
      PUPPETEER_EXECUTABLE_PATH: process.env.PUPPETEER_EXECUTABLE_PATH || "/usr/local/bin/chromium-docker",
      PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH:
        process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || "/usr/local/bin/chromium-docker",
    },
  });
}

async function runFfmpegFallback(workDir, scenes, sceneDurations, voiceoverPath, captionChunks, outMp4, fps) {
  const segPaths = [];
  for (let i = 0; i < scenes.length; i += 1) {
    const pngB64 = scenes[i].fallback_png_b64;
    if (!pngB64) {
      throw new Error(`Missing fallback_png_b64 for scene ${i + 1}`);
    }
    const pngPath = path.join(workDir, `fb_scene_${i}.png`);
    const segPath = path.join(workDir, `fb_seg_${i}.mp4`);
    fs.writeFileSync(pngPath, Buffer.from(pngB64, "base64"));
    await execFileAsync(
      "ffmpeg",
      [
        "-y",
        "-loop",
        "1",
        "-i",
        pngPath,
        "-t",
        sceneDurations[i].toFixed(3),
        "-vf",
        `scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=#082F3A,fps=${fps}`,
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-pix_fmt",
        "yuv420p",
        segPath,
      ],
      { maxBuffer: 20 * 1024 * 1024 }
    );
    segPaths.push(segPath);
  }
  const concatList = path.join(workDir, "fb_concat.txt");
  fs.writeFileSync(concatList, segPaths.map((p) => `file '${p.replace(/'/g, "'\\''")}'`).join("\n"), "utf-8");
  const joinedSilent = path.join(workDir, "fb_joined.mp4");
  await execFileAsync(
    "ffmpeg",
    ["-y", "-f", "concat", "-safe", "0", "-i", concatList, "-c", "copy", joinedSilent],
    { maxBuffer: 20 * 1024 * 1024 }
  );

  const assPath = path.join(workDir, "captions.ass");
  fs.writeFileSync(assPath, buildAssSubtitles(captionChunks), "utf-8");
  const escapedAss = assPath.replace(/\\/g, "/").replace(/:/g, "\\:");
  await execFileAsync(
    "ffmpeg",
    [
      "-y",
      "-i",
      joinedSilent,
      "-i",
      voiceoverPath,
      "-vf",
      `subtitles='${escapedAss}'`,
      "-c:v",
      "libx264",
      "-preset",
      "veryfast",
      "-pix_fmt",
      "yuv420p",
      "-movflags",
      "+faststart",
      "-c:a",
      "aac",
      "-b:a",
      "128k",
      "-shortest",
      outMp4,
    ],
    { maxBuffer: 20 * 1024 * 1024 }
  );
}

async function handleAudioNormalize(body) {
  const audioB64 = String(body.audio_b64 || "").trim();
  if (!audioB64) {
    throw Object.assign(new Error("Missing audio_b64"), { statusCode: 400 });
  }
  const maxSeconds = Math.max(1, Math.min(60, Number(body.max_seconds || 22)));
  const ext = path.extname(String(body.filename || "sample.bin")).replace(/[^.a-zA-Z0-9]/g, "") || ".bin";
  const workDir = fs.mkdtempSync(path.join(os.tmpdir(), "riesinger-audio-"));
  try {
    const inPath = path.join(workDir, `in${ext}`);
    const outPath = path.join(workDir, "norm.wav");
    fs.writeFileSync(inPath, Buffer.from(audioB64, "base64"));
    await normalizeAudioFile(inPath, outPath, maxSeconds);
    const dur = await probeDuration(outPath);
    return {
      wav_b64: fs.readFileSync(outPath).toString("base64"),
      duration_seconds: Number(dur.toFixed(2)),
    };
  } finally {
    fs.rmSync(workDir, { recursive: true, force: true });
  }
}

async function handleHyperframesShort(body) {
  const scenes = Array.isArray(body.scenes) ? body.scenes : [];
  if (!scenes.length) {
    throw Object.assign(new Error("Missing scenes array"), { statusCode: 400 });
  }
  const fps = Math.max(15, Math.min(30, Number(body.fps || 30)));
  const title = String(body.title || "Riesinger Short");
  const logoB64 = String(body.logo_b64 || "").trim();
  const bgB64 = String(body.bg_b64 || "").trim();

  const workDir = fs.mkdtempSync(path.join(os.tmpdir(), "riesinger-hf-"));
  try {
    const sceneWavPaths = [];
    const sceneStarts = [];
    const sceneDurations = [];
    const captionChunks = [];
    let hasAudio = false;
    let cursor = 0;

    for (let i = 0; i < scenes.length; i += 1) {
      const sc = scenes[i] || {};
      const paddedWav = path.join(workDir, `scene_${i}_padded.wav`);
      if (sc.wav_b64) {
        try {
          const rawWav = path.join(workDir, `scene_${i}_raw.wav`);
          const normWav = path.join(workDir, `scene_${i}_norm.wav`);
          fs.writeFileSync(rawWav, Buffer.from(sc.wav_b64, "base64"));
          await normalizeAudioFile(rawWav, normWav, 30);
          await execFileAsync(
            "ffmpeg",
            [
              "-y",
              "-i",
              normWav,
              "-af",
              `apad=pad_dur=${SCENE_PAUSE_SEC}`,
              "-ac",
              "1",
              "-ar",
              "24000",
              "-c:a",
              "pcm_s16le",
              paddedWav,
            ],
            { maxBuffer: 10 * 1024 * 1024 }
          );
          hasAudio = true;
        } catch (err) {
          console.warn(`Scene ${i + 1} audio normalization failed (${err.message}); using silence.`);
          await makeSilenceWav(paddedWav, estimateSilenceSeconds(sc.spoken_text));
        }
      } else {
        await makeSilenceWav(paddedWav, estimateSilenceSeconds(sc.spoken_text));
      }
      const dur = Math.max(1.5, await probeDuration(paddedWav));
      sceneStarts.push(cursor);
      sceneDurations.push(Number(dur.toFixed(3)));
      captionChunks.push(...splitCaptionChunks(sc.spoken_text, cursor, dur));
      sceneWavPaths.push(paddedWav);
      cursor += dur;
    }

    const totalDuration = Number(cursor.toFixed(3));
    const audioConcatList = path.join(workDir, "audio_concat.txt");
    fs.writeFileSync(
      audioConcatList,
      sceneWavPaths.map((p) => `file '${p.replace(/'/g, "'\\''")}'`).join("\n"),
      "utf-8"
    );
    const voiceoverPath = path.join(workDir, "short_voiceover.wav");
    await execFileAsync(
      "ffmpeg",
      ["-y", "-f", "concat", "-safe", "0", "-i", audioConcatList, "-c:a", "pcm_s16le", voiceoverPath],
      { maxBuffer: 20 * 1024 * 1024 }
    );

    const outMp4 = path.join(workDir, "short_video.mp4");
    const silentMp4 = path.join(workDir, "video_silent.mp4");
    let renderer = "hyperframes";
    let hyperframesError = "";

    try {
      writeHyperframesProject(workDir, {
        title,
        scenes,
        sceneStarts,
        sceneDurations,
        totalDuration,
        logoB64,
        bgB64,
        captionChunks,
      });
      await runHyperframesRender(workDir, silentMp4, fps);
      if (!fs.existsSync(silentMp4) || fs.statSync(silentMp4).size < 1024) {
        throw new Error("HyperFrames did not produce a valid output MP4");
      }
      await execFileAsync(
        "ffmpeg",
        [
          "-y",
          "-i",
          silentMp4,
          "-i",
          voiceoverPath,
          "-c:v",
          "libx264",
          "-preset",
          "veryfast",
          "-pix_fmt",
          "yuv420p",
          "-movflags",
          "+faststart",
          "-c:a",
          "aac",
          "-b:a",
          "128k",
          "-shortest",
          outMp4,
        ],
        { maxBuffer: 20 * 1024 * 1024 }
      );
    } catch (err) {
      hyperframesError = String(err.stderr || err.message || err).slice(0, 1200);
      console.error("HyperFrames render failed, switching to FFmpeg fallback:", hyperframesError);
      renderer = "ffmpeg-fallback";
      await runFfmpegFallback(workDir, scenes, sceneDurations, voiceoverPath, captionChunks, outMp4, fps);
    }

    return {
      mp4_b64: fs.readFileSync(outMp4).toString("base64"),
      voiceover_b64: fs.readFileSync(voiceoverPath).toString("base64"),
      srt_text: buildSrt(captionChunks),
      duration_seconds: Number(totalDuration.toFixed(2)),
      scene_durations: sceneDurations.map((d) => Number(d.toFixed(2))),
      has_audio: hasAudio,
      renderer,
      hyperframes_error: hyperframesError,
    };
  } finally {
    fs.rmSync(workDir, { recursive: true, force: true });
  }
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url || "/", `http://${req.headers.host || "localhost"}`);
  const method = (req.method || "GET").toUpperCase();

  try {
    if (url.pathname === "/health" && method === "GET") {
      const hfBin = path.join(process.cwd(), "node_modules", ".bin", "hyperframes");
      return sendJson(res, 200, {
        status: "ok",
        hyperframes_cli: fs.existsSync(hfBin),
        ffmpeg: fs.existsSync("/usr/bin/ffmpeg"),
        chromium: fs.existsSync("/usr/bin/chromium"),
        busy: activeJobs > 0,
        active_jobs: activeJobs,
      });
    }

    if (!checkBearerAuth(req, res)) return;

    if (url.pathname === "/render/audio-normalize" && method === "POST") {
      const body = await readJsonBody(req);
      const result = await enqueueExclusive(() => handleAudioNormalize(body));
      return sendJson(res, 200, result);
    }

    if (url.pathname === "/render/hyperframes-short" && method === "POST") {
      const body = await readJsonBody(req);
      const result = await enqueueExclusive(() => handleHyperframesShort(body));
      return sendJson(res, 200, result);
    }

    return sendJson(res, 404, { detail: "Not found" });
  } catch (err) {
    const status = Number(err.statusCode || 500);
    console.error(`[${method} ${url.pathname}] Error ${status}:`, err.message);
    return sendJson(res, status, { detail: String(err.message || err) });
  }
});

server.listen(PORT, "0.0.0.0", () => {
  console.log(`riesinger-media-renderer listening on :${PORT}`);
});
