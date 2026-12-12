#!/usr/bin/env python3
"""Build EnVoice Trainer's audio and IPA for every card in index.html (VOCAB_RAW).

For each card:
  1. American IPA from English Wiktionary (the General American / US line of the English section).
  2. Azure neural voice (American) MP3, leading silence trimmed.
  3. A native US recording from Wiktionary / Wikimedia Commons (files marked US: En-us-…),
     checked with Azure pronunciation assessment (score >= 70), trimmed and normalised.

Wikimedia lets a few downloads through, then asks for a pause (Retry-After). This stops at the
first long pause; the workflow waits it out and runs again until every card is settled.
Progress lives in qa/state.json.

Usage: AZURE_SPEECH_KEY=... AZURE_SPEECH_REGION=japaneast python3 tools/build_cards.py
Writes audio/*.mp3 + audio/manifest.json, audio/native/*.mp3 + audio/native/manifest.json,
data/ipa.json and qa/report.md.
"""
import base64, hashlib, json, os, re, subprocess, sys, time, urllib.error, urllib.parse, urllib.request
from xml.sax.saxutils import escape

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import trim_audio  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AUDIO, NATIVE = os.path.join(ROOT, "audio"), os.path.join(ROOT, "audio", "native")
STATE = os.path.join(ROOT, "qa", "state.json")
VOICE = os.environ.get("VOICE", "en-US-AvaNeural")
LANG = "en-US"
WIKT = "https://en.wiktionary.org/w/api.php"
COMMONS = "https://commons.wikimedia.org/w/api.php"
UA = {"User-Agent": "EnVoiceTrainer/0.1 (personal language-learning app; github.com/esaulgd/envoicetrainer)"}
PASS = 70
PACE = float(os.environ.get("PACE", "3"))
US_LABELS = {"ga", "genam", "us", "usa", "general american", "american", "nam", "north american", "north america",
             "non-cot-caught", "cot-caught"}   # the last two: the two General American variants of ɔ/ɑ
# labels that aren't about region: an IPA marked only with these still counts as standard
GENERIC = {"standard", "happy-tensing", "non-happy-tensing", "non-weak vowel", "weak vowel", "careful", "rapid", "colloquial"}
NON_US = {"uk", "rp", "gb", "british", "au", "aus", "australia", "ca", "canada", "nz", "ie", "ireland", "scotland", "india", "sa"}
# cards Wiktionary can't give one IPA for: two-word cards whose stress depends on noun vs verb
MANUAL_IPA = {"a record": "ə ˈɹɛkɚd", "to record": "tə ɹɪˈkɔɹd",
              "a present": "ə ˈpɹɛzənt", "to present": "tə pɹɪˈzɛnt"}
# single words whose American IPA is only inside Wiktionary's audio template
MANUAL_IPA_ONLY = {"hotel": "hoʊˈtɛl"}
# cards whose US recording is filed under one sense of a word: card -> (Wiktionary page, sense in the file name)
SENSE = {"live": ("live", "verb"), "does": ("does", "todo"),
         "a record": ("record", "noun"), "to record": ("record", "verb"),
         "a present": ("present", "noun"), "to present": ("present", "verb")}
SENSE_KW = {"noun": "noun|n", "verb": "verb|v", "todo": "todo"}

def cards():
    html = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
    raw = re.search(r"const VOCAB_RAW = `(.*?)`;", html, re.S).group(1)
    out = []
    for line in raw.splitlines():
        p = [x.strip() for x in line.split("|")]
        if len(p) >= 3 and p[1] and p[1] not in out: out.append(p[1])
    return out

def http_json(url, params):
    q = urllib.parse.urlencode({"format": "json", **params})
    for attempt in range(6):
        try:
            with urllib.request.urlopen(urllib.request.Request(f"{url}?{q}", headers=UA), timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 5:
                time.sleep(min(60, int(e.headers.get("Retry-After") or 0) or 5 * (attempt + 1))); continue
            raise

# ---------- Wiktionary: American IPA and US audio files ----------
def wikitext(titles):
    data = http_json(WIKT, {"action": "query", "prop": "revisions", "rvprop": "content", "rvslots": "main",
                            "titles": "|".join(titles), "redirects": "1"})
    q = data.get("query", {}); back = {}
    for n in q.get("normalized", []): back[n["to"]] = n["from"]
    for rd in q.get("redirects", []): back[rd["to"]] = back.get(rd["from"], rd["from"])
    out = {}
    for page in q.get("pages", {}).values():
        revs = page.get("revisions")
        if revs: out[back.get(page["title"], page["title"])] = revs[0]["slots"]["main"]["*"]
    return out

def english_section(text):
    m = re.search(r"^==\s*English\s*==\s*$", text or "", re.M)
    if not m: return ""
    rest = text[m.end():]
    n = re.search(r"^==[^=].*?==\s*$", rest, re.M)
    return rest[:n.start()] if n else rest

def accents(line):
    labels = []
    for m in re.finditer(r"\{\{(?:a|accent|lb)\|([^}]*)\}\}", line):
        labels += [x.strip().lower() for x in m.group(1).split("|") if x.strip() and "=" not in x and x.strip() != "en"]
    return labels

def template_args(line, name):
    for m in re.finditer(r"\{\{" + name + r"\|([^{}]*)\}\}", line):
        yield [x.strip() for x in m.group(1).split("|")]

def clean_ipa(s):
    s = s.strip().strip("/[]")
    s = re.sub(r"\([^)]*\)", "", s)               # optional sounds: ˈvɛd͡ʒ(ə)təbəl → ˈvɛd͡ʒtəbəl
    s = s.replace("ɡ", "ɡ").replace("'", "ˈ")
    return re.sub(r"\s+", " ", s).strip()

def labels_of(text):
    return {x.strip().lower() for x in re.split(r"[,;]", text or "") if x.strip()}

def ipa_items(line):
    """(IPA, accent labels) for every pronunciation on a line. Wiktionary marks accents with
    {{a|GA}} before the template, a=GA / a2=GA inside it, or <a:GA> after an item."""
    line_labs = set(accents(line))
    for args in template_args(line, "enPR"):      # {{enPR|hät|a=GenAm}}, {{IPA|en|/hɑt/}}
        for a in args:
            if a.startswith("a="): line_labs |= labels_of(a[2:])
    for args in template_args(line, "IPA"):
        named = {k: v for k, v in (a.split("=", 1) for a in args if "=" in a and "<" not in a.split("=", 1)[0])}
        tmpl_labs = labels_of(named.get("a", "")) | labels_of(named.get("aa", ""))
        vals = [a for a in args if a and a != "en" and not re.match(r"^[a-z]+\d*=", a)]
        for i, v in enumerate(vals, 1):
            inline = labels_of(" ".join(re.findall(r"<(?:a|aa):([^>]*)>", v)))
            ipa = re.sub(r"<[^>]*>", "", v).strip()
            if not ipa.startswith(("/", "[")): continue
            labs = inline | labels_of(named.get(f"a{i}", "")) | tmpl_labs | line_labs
            yield ipa, labs

def us_ipa(section):
    """First phonemic IPA marked General American / US; else the first with no accent mark."""
    unlabelled = None
    for line in section.splitlines():
        if "{{IPA|" not in line: continue
        items = list(ipa_items(line))
        for phonemic in (True, False):
            for ipa, labs in items:
                if ipa.startswith("/") != phonemic: continue
                if labs & US_LABELS: return clean_ipa(ipa)
                if labs <= GENERIC and unlabelled is None and phonemic: unlabelled = clean_ipa(ipa)
    return unlabelled

def pron_lines(section):
    return [l.strip()[:220] for l in section.splitlines() if "{{IPA|" in l or "{{audio|" in l][:6]

CA_LABELS = {"ca", "canada", "canadian"}
UK_LABELS = {"uk", "rp", "gb", "british", "ssb", "london", "england", "southern england", "northern england",
             "received pronunciation", "standard southern british", "gloucestershire", "estuary english"}
ACCENT_ORDER = ["us", "ca", "uk"]    # a card gets one native recording: American, else Canadian, else British

def native_audio(section, word, sense=None):
    """Recordings of exactly this word (or word-<sense>, like en-us-live-verb.ogg, or "a restaurant"),
    as [{file, accent, say}] in the order US, Canadian, British. Other accents are left out."""
    found = []
    for line in section.splitlines():
        flat = re.sub(r"\{\{a\|[^{}]*\}\}", "", line)      # {{audio|…|3={{a|en|GA}}}}: drop the inner template
        for args in template_args(flat, "audio"):
            vals = [a for a in args if a and a != "en"]
            if not vals: continue
            f = vals[0]
            named = dict(a.split("=", 1) for a in args if "=" in a)
            labs = {x.strip().lower() for x in named.get("a", "").split(",") if x.strip()} | set(accents(line))
            code = re.match(r"(?i)en-([a-z]{2})-", f)
            if code:
                accent = {"us": "us", "ca": "ca", "uk": "uk", "gb": "uk"}.get(code.group(1).lower())
            else:
                hits = [a for a, ls in (("us", US_LABELS), ("ca", CA_LABELS), ("uk", UK_LABELS)) if labs & ls]
                accent = hits[0] if len(hits) == 1 else None
            if not accent: continue
            base = re.sub(r"\.(ogg|oga|wav|mp3|flac|opus)$", "", f, flags=re.I).replace("_", " ")
            base = re.sub(r"(?i)^(en-[a-z]{2}-|LL-Q1860 \(eng\)-[^-]+-)", "", base)
            base = re.sub(r"\d+$", "", base).strip()
            say = None
            if base.casefold() == word.casefold(): pass
            elif sense and re.fullmatch(rf"{re.escape(word)}[\s\-(]+(?:{SENSE_KW[sense]})\)?", base, re.I): pass
            elif base.casefold() == f"a {word}".casefold(): say = base       # the speaker says "a restaurant"
            else: continue
            if f not in [x["file"] for x in found]: found.append({"file": f, "accent": accent, "say": say})
    return sorted(found, key=lambda x: (ACCENT_ORDER.index(x["accent"]), 0 if re.match(r"(?i)en-", x["file"]) else 1))

def us_audio(section, word, sense=None):
    return [x["file"] for x in native_audio(section, word, sense) if x["accent"] == "us"]

# ---------- Azure ----------
def synth(text, key, region):
    ssml = (f'<speak version="1.0" xml:lang="{LANG}"><voice name="{VOICE}">{escape(text)}</voice></speak>').encode("utf-8")
    req = urllib.request.Request(f"https://{region}.tts.speech.microsoft.com/cognitiveservices/v1", data=ssml, method="POST",
        headers={"Ocp-Apim-Subscription-Key": key, "Content-Type": "application/ssml+xml",
                 "X-Microsoft-OutputFormat": "audio-24khz-48kbitrate-mono-mp3", "User-Agent": "envoicetrainer"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as r: return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 3: time.sleep(2 + attempt * 3); continue
            raise

def to_wav16k(mp3):
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", "-", "-ac", "1", "-ar", "16000", "-f", "wav", "-"],
                          input=mp3, capture_output=True, check=True).stdout

def assess(text, wav, key, region):
    params = {"ReferenceText": text, "GradingSystem": "HundredMark", "Granularity": "Phoneme",
              "Dimension": "Comprehensive", "EnableMiscue": True}
    req = urllib.request.Request(
        f"https://{region}.stt.speech.microsoft.com/speech/recognition/conversation/cognitiveservices/v1?language={LANG}&format=detailed",
        data=wav, method="POST",
        headers={"Ocp-Apim-Subscription-Key": key, "Content-Type": "audio/wav; codecs=audio/pcm; samplerate=16000",
                 "Accept": "application/json", "Pronunciation-Assessment": base64.b64encode(json.dumps(params).encode()).decode()})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=30) as r: res = json.load(r)
            break
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 4: time.sleep(3 + attempt * 5); continue
            raise
    if res.get("RecognitionStatus") != "Success" or not res.get("NBest"): return None
    pa = res["NBest"][0].get("PronunciationAssessment", res["NBest"][0])
    return pa.get("PronScore")

# ---------- Commons ----------
def file_info(names):
    out = {}
    data = http_json(COMMONS, {"action": "query", "prop": "imageinfo", "iiprop": "url|extmetadata",
                               "titles": "|".join("File:" + n for n in names)})
    back = {n["to"]: n["from"] for n in data.get("query", {}).get("normalized", [])}
    for page in data.get("query", {}).get("pages", {}).values():
        ii = (page.get("imageinfo") or [None])[0]
        if not ii: continue
        meta = ii.get("extmetadata", {})
        strip = lambda v: re.sub(r"<[^>]+>", "", (v or {}).get("value", "")).strip()
        title = back.get(page["title"], page["title"]).split(":", 1)[1]
        out[title] = {"url": ii["url"], "page": ii.get("descriptionurl", ""),
                      "artist": strip(meta.get("Artist")) or "unknown", "license": strip(meta.get("LicenseShortName")) or "see Commons"}
    return out

class Blocked(Exception): pass
WAIT = [0]; _last = [0.0]

def download(url):
    """Paced; short Retry-After waits (<= 30 s) are honoured, a long one ends this run's downloads."""
    for attempt in range(5):
        gap = PACE - (time.time() - _last[0])
        if gap > 0: time.sleep(gap)
        _last[0] = time.time()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r: return r.read()
        except urllib.error.HTTPError as e:
            if e.code not in (429, 403, 503): raise
            ra = e.headers.get("Retry-After"); wait = int(ra) if ra and ra.isdigit() else 999
            if wait > 30 or attempt == 4:
                WAIT[0] = max(WAIT[0], wait if wait < 999 else 600); raise Blocked(f"HTTP {e.code}, Retry-After {ra}")
            time.sleep(wait + 2 + attempt * 3)

NORM = ("silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.12,areverse,"
        "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.2,areverse,loudnorm=I=-18:TP=-2:LRA=11")

def to_mp3(raw, name):
    tmp = "/tmp/native_in" + (os.path.splitext(name)[1] or ".ogg")
    open(tmp, "wb").write(raw)
    mp3 = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", tmp, "-af", NORM, "-ac", "1", "-ar", "24000", "-b:a", "64k", "-f", "mp3", "-"],
                         check=True, capture_output=True).stdout
    return trim_audio.trim_bytes(mp3)

def duration(mp3):
    p = "/tmp/native_dur.mp3"; open(p, "wb").write(mp3)      # ffprobe can't read an MP3's length from a pipe
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", p],
                         capture_output=True, text=True).stdout.strip()
    return float(out or 0)

def pick_native(word, st, info, key, region):
    """Try US candidates in order until one passes. Returns True if Wikimedia asked for a long pause."""
    tried = st.setdefault("tried", {})
    for f in st.get("cands", []):
        if f in tried: continue
        meta = info.get(f)
        if not meta: tried[f] = "not on Commons"; continue
        try: raw = download(meta["url"])
        except Blocked as e:
            print(f"  paused by Wikimedia at {f}: {e}", flush=True); return True
        except Exception as e:
            tried[f] = f"error: {e}"; continue
        try:
            mp3 = to_mp3(raw, f)
            d = duration(mp3)
            if not 0.2 <= d <= 4: tried[f] = f"rejected: {d:.1f} s long"; continue
            ci = st.get("cand_info", {}).get(f, {})
            score = assess(ci.get("say") or st.get("say", word), to_wav16k(mp3), key, region)
        except Exception as e:
            tried[f] = f"error: {e}"; continue
        if score is None or score < PASS:
            tried[f] = f"rejected: score {score if score is None else round(score)}"; continue
        name = "native/" + hashlib.sha1(f.encode()).hexdigest()[:12] + ".mp3"
        open(os.path.join(AUDIO, name), "wb").write(mp3)
        tried[f] = f"ok: {round(score)}"
        st["native"] = {"file": name, "source": f, "page": meta["page"], "artist": meta["artist"],
                        "license": meta["license"], "score": round(score), "accent": ci.get("accent", "us")}
        if ci.get("say"): st["native"]["say"] = ci["say"]
        return False
    return False

def main():
    key, region = os.environ.get("AZURE_SPEECH_KEY"), os.environ.get("AZURE_SPEECH_REGION", "japaneast")
    if not key: sys.exit("Set AZURE_SPEECH_KEY.")
    budget, t0 = float(os.environ.get("TIME_BUDGET", "900")), time.time()
    words = cards()
    for d in (NATIVE, os.path.join(ROOT, "data"), os.path.join(ROOT, "qa")): os.makedirs(d, exist_ok=True)
    state = json.load(open(STATE, encoding="utf-8")) if os.path.exists(STATE) else {}
    state = {w: v for w, v in state.items() if w in words}
    for w in words: state.setdefault(w, {})
    if not os.environ.get("REUSE_WIKT"):          # a new run retries downloads that failed with an error
        for w in words:
            tried = state[w].get("tried", {})
            for f in [f for f, r in tried.items() if r.startswith("error")]: del tried[f]
            if not state[w].get("native") and any(f not in tried for f in state[w].get("cands", [])): state[w].pop("native_done", None)

    # 1. Wiktionary: IPA and the US audio files (re-read on a run's first round; reused while it loops)
    if not (os.environ.get("REUSE_WIKT") and all("ipa" in state[w] for w in words)):
        single = sorted({w for w in words if w not in MANUAL_IPA} | {SENSE[w][0] for w in words if w in SENSE})
        pages = {}
        for i in range(0, len(single), 20):
            pages.update(wikitext(single[i:i + 20])); time.sleep(1)
        for w in words:
            page, sense = SENSE.get(w, (w, None))
            if page != w: state[w]["say"] = page        # the recording says only "record"
            else: state[w].pop("say", None)
            if w in MANUAL_IPA:
                found = native_audio(english_section(pages.get(page)), page, sense)
                state[w].update(ipa=MANUAL_IPA[w], cands=[x["file"] for x in found], cand_info={x["file"]: x for x in found}); continue
            sec = english_section(pages.get(w))
            state[w]["ipa"] = MANUAL_IPA_ONLY.get(w) or us_ipa(sec)
            found = native_audio(sec, w, sense)
            state[w]["cands"] = [x["file"] for x in found]
            state[w]["cand_info"] = {x["file"]: x for x in found}
            state[w]["pron"] = pron_lines(sec)       # raw Wiktionary lines, to check the choice
        for w in words:                              # new candidates found: try them
            if not state[w].get("native") and any(f not in state[w].get("tried", {}) for f in state[w].get("cands", [])):
                state[w].pop("native_done", None)
    print(f"IPA for {sum(1 for w in words if state[w]['ipa'])} of {len(words)} cards", flush=True)

    # 2. Azure voice for every card
    made = 0
    for w in words:
        fn = hashlib.sha1(f"{VOICE}|{w}".encode()).hexdigest()[:12] + ".mp3"
        if not os.path.exists(os.path.join(AUDIO, fn)):
            open(os.path.join(AUDIO, fn), "wb").write(trim_audio.trim_bytes(synth(w, key, region))); made += 1; time.sleep(0.25)
        state[w]["azure"] = fn
    print(f"Azure audio: {made} new files", flush=True)

    # 3. Native US recordings
    need = [w for w in words if not state[w].get("native") and not state[w].get("native_done")]
    if need:
        names = sorted({f for w in need for f in state[w].get("cands", [])})
        info = {}
        for i in range(0, len(names), 50):
            info.update(file_info(names[i:i + 50])); time.sleep(1)
        blocked = False
        for w in need:
            if time.time() - t0 > budget: print("Time budget reached.", flush=True); break
            st = state[w]
            if not blocked: blocked = pick_native(w, st, info, key, region)
            if st.get("native") or all(f in st.get("tried", {}) for f in st.get("cands", [])): st["native_done"] = True
            json.dump(state, open(STATE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    # 4. Outputs in the shapes the app reads
    used = {state[w]["azure"] for w in words} | {state[w]["native"]["file"].split("/", 1)[1] for w in words if state[w].get("native")}
    for d in (AUDIO, NATIVE):
        for f in os.listdir(d):
            if f.endswith(".mp3") and f not in used: os.remove(os.path.join(d, f))
    json.dump({"voice": VOICE, "files": {w: state[w]["azure"] for w in words}},
              open(os.path.join(AUDIO, "manifest.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    json.dump({"source": "Wiktionary / Wikimedia Commons: US recordings, else Canadian, else British", "cards":
               {w: {"word": state[w]["native"].get("say") or state[w].get("say", w), state[w]["native"].get("accent", "us"): state[w]["native"]} for w in words if state[w].get("native")}},
              open(os.path.join(NATIVE, "manifest.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    json.dump({"source": "en.wiktionary.org (CC BY-SA), General American", "cards":
               {w: {"ipa": state[w]["ipa"], "approx": False} for w in words if state[w].get("ipa")}},
              open(os.path.join(ROOT, "data", "ipa.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    json.dump(state, open(STATE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    pending = [w for w in words if not state[w].get("native") and not state[w].get("native_done")]
    nat = sum(1 for w in words if state[w].get("native"))
    by_accent = ", ".join(f"{sum(1 for w in words if state[w].get('native') and state[w]['native'].get('accent', 'us') == a)} {a.upper()}"
                          for a in ACCENT_ORDER)
    lines = ["# EnVoice Trainer card data", "",
             f"{len(words)} cards. IPA for {sum(1 for w in words if state[w].get('ipa'))}. {nat} have a native recording "
             f"({by_accent}), "
             f"{len(words) - nat - len(pending)} have none (Azure only), {len(pending)} still pending.", "",
             "| Card | IPA | Native |", "|---|---|---|"] + \
            [f"| {w} | {state[w].get('ipa') or '—'} | " + (f"{state[w]['native']['score']}" if state[w].get("native")
              else "pending" if w in pending else ("none: " + "; ".join(f"{f} ({r})" for f, r in state[w].get("tried", {}).items()) if state[w].get("tried") else "none on Wiktionary")) + " |"
             for w in words]
    open(os.path.join(ROOT, "qa", "report.md"), "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print(lines[2], flush=True)
    open("/tmp/cards_status", "w").write(f"{len(pending)} {WAIT[0]}\n")

if __name__ == "__main__":
    main()
