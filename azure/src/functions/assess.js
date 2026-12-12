// Sprechtrainer pronunciation-scoring proxy (Azure Functions, Node.js, v4 programming model).
// Deployed from GitHub by .github/workflows/proxy.yml (Flex Consumption plan).
//
// App settings (Function App → Settings → Environment variables):
//   SPEECH_KEY     Azure Speech resource key       (secret)
//   SPEECH_REGION  e.g. japaneast
//   PASSPHRASE     any phrase; the app sends it in the x-passphrase header
// Extra passphrases (EXTRA_PASSES below) work too until they expire. Only their SHA-256 hashes
// are kept here, since this repo is public. Delete a line to revoke that passphrase.
// CORS (Function App → API → CORS): allow https://esaulgd.github.io
//
// Request:  POST /api/assess?text=<reference text>[&lang=en-US]   body: 16 kHz mono 16-bit WAV
//           lang: de-DE (default, Sprechtrainer) or en-US (EnVoice Trainer)
// Response: Azure's pronunciation-assessment JSON, passed through unchanged. For en-US it also
//           names each phoneme in IPA and lists the sounds Azure heard instead (NBestPhonemes).

const { app } = require("@azure/functions");
const crypto = require("crypto");

const MAX_BYTES = 1_200_000;   // ~37 s of 16 kHz audio; Azure scores at most 30 s
const MAX_TEXT = 300;
const LANGS = ["de-DE", "en-US"];

const EXTRA_PASSES = [
  // EnVoice Trainer setup link, made 2026-12-12
  { sha256: "172c59a70de95eb05b68feea94ab2024f1c5d5d870da506f8bbe858a945e4a64", expires: "2027-12-12T23:59:59+09:00" },
];

const sameText = (a, b) => {
  const x = Buffer.from(String(a)), y = Buffer.from(String(b));
  return x.length === y.length && crypto.timingSafeEqual(x, y);
};
// "ok", "expired" or "wrong"
function checkPass(given, now = Date.now()){
  if (!given) return "wrong";
  const main = process.env.PASSPHRASE || "";
  if (main && sameText(given, main)) return "ok";
  const hash = crypto.createHash("sha256").update(given, "utf8").digest("hex");
  const extra = EXTRA_PASSES.find(p => sameText(hash, p.sha256));
  if (!extra) return "wrong";
  return now < Date.parse(extra.expires) ? "ok" : "expired";
}

async function handler(request, context) {
    const json = (status, obj) => ({ status, jsonBody: obj });

    const passState = checkPass(request.headers.get("x-passphrase") || "");
    if (passState === "expired") return json(401, { error: "passphrase expired" });
    if (passState !== "ok") return json(401, { error: "wrong passphrase" });

    const key = process.env.SPEECH_KEY, region = process.env.SPEECH_REGION || "japaneast";
    if (!key) return json(500, { error: "SPEECH_KEY is not set" });

    const text = (request.query.get("text") || "").trim();
    if (!text || text.length > MAX_TEXT) return json(400, { error: "missing or too long text" });

    const lang = request.query.get("lang") || "de-DE";
    if (!LANGS.includes(lang)) return json(400, { error: "unsupported language" });

    const audio = Buffer.from(await request.arrayBuffer());
    if (audio.length < 1000 || audio.length > MAX_BYTES) return json(400, { error: "audio too short or too long" });

    const params = {
      ReferenceText: text,
      GradingSystem: "HundredMark",
      Granularity: "Phoneme",
      Dimension: "Comprehensive",
      EnableMiscue: true
    };
    if (lang === "en-US") { params.PhonemeAlphabet = "IPA"; params.NBestPhonemeCount = 5; }
    const url = `https://${region}.stt.speech.microsoft.com/speech/recognition/conversation/cognitiveservices/v1` +
                `?language=${lang}&format=detailed`;
    try {
      const res = await fetch(url, {
        method: "POST",
        headers: {
          "Ocp-Apim-Subscription-Key": key,
          "Content-Type": "audio/wav; codecs=audio/pcm; samplerate=16000",
          "Accept": "application/json",
          "Pronunciation-Assessment": Buffer.from(JSON.stringify(params), "utf8").toString("base64")
        },
        body: audio
      });
      const body = await res.text();
      if (!res.ok) context.warn(`Azure returned ${res.status}`);
      return { status: res.ok ? 200 : 502, headers: { "Content-Type": "application/json" },
               body: res.ok ? body : JSON.stringify({ error: `Azure returned ${res.status}`, detail: body.slice(0, 300) }) };
    } catch (e) {
      context.error(e);
      return json(502, { error: "could not reach Azure Speech" });
    }
}

app.http("assess", { methods: ["POST"], authLevel: "anonymous", handler });
module.exports = { handler, checkPass };
