#!/usr/bin/env python3
"""Build the data for the Rules module: IPA, native recordings and Azure audio for every rule word.

Reads RULE_WORDS_RAW from index.html, then for each word:
  1. IPA from German Wiktionary. The stressed vowel must have the length the rule teaches
     (long / short; "sz": long before ß, short before ss), otherwise the word is dropped.
  2. Native recording from Wiktionary / Commons (German first, then region-unknown, Swiss,
     Austrian), checked with Azure pronunciation assessment (score >= 70).
  3. Azure neural TTS audio, so every word has a model even before a native file arrives.

Wikimedia rate-limits downloads from cloud servers. On the first refusal this run stops
downloading and keeps the rest for the next run (the workflow repeats hourly until done).
Progress lives in qa/rules-state.json.

Usage: AZURE_SPEECH_KEY=... AZURE_SPEECH_REGION=japaneast python3 tools/build_rules.py
Writes data/rules.json, audio/rules/*.mp3, audio/rules/azure/*.mp3 and qa/rules-report.md.
"""
import hashlib, json, os, re, sys, time, unicodedata, urllib.error, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_audio, check_native, fetch_ipa, fetch_native, generate_audio, trim_audio  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "audio", "rules")
AZ_OUT = os.path.join(OUT, "azure")
STATE = os.path.join(ROOT, "qa", "rules-state.json")
VOICE = "de-DE-ConradNeural"
PASS = 70
ORDER = {"german": 0, "other": 1, "swiss": 2, "austrian": 3}
VOWELS = set("aeiouyɛɪʊɔʏœøəɐæɑɒ")

def rule_words():
    """{word: expected length} plus the rule ids per word, from index.html."""
    html = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
    raw = re.search(r"const RULE_WORDS_RAW = `(.*?)`;", html, re.S).group(1)
    expect = dict(re.findall(r'id: "(\w+)", kind: "read", expect: "(\w+)"', html))
    words = {}
    for line in raw.splitlines():
        p = [x.strip() for x in line.split("|")]
        if p[0] == "pair" and len(p) >= 5:
            words.setdefault(p[1], set()).add("long"); words.setdefault(p[2], set()).add("short")
        elif len(p) >= 3 and p[0] in expect:
            w = p[1].replace("[", "").replace("]", "")
            e = expect[p[0]]
            if e == "sz": e = "long" if "ß" in w else "short"
            words.setdefault(w, set()).add(e)
    return words

def stressed_vowel(ipa):
    """(vowel symbol, long?) of the stressed vowel: the first vowel after ˈ, else the first vowel."""
    s = unicodedata.normalize("NFD", ipa.strip("[]/ "))
    i = s.find("ˈ")
    i = i + 1 if i >= 0 else 0
    while i < len(s):
        if s[i] in VOWELS:
            j = i + 1
            while j < len(s) and unicodedata.combining(s[j]): j += 1
            sym = unicodedata.normalize("NFC", s[i:j])
            diph = j < len(s) and s[j] in VOWELS   # aɪ̯, aʊ̯, ɔʏ̯: not a plain long/short vowel
            return sym, (j < len(s) and s[j] == "ː"), diph
        i += 1
    return None, None, None

def lookup_ipa(words):
    titles = sorted({v for w in words for v in fetch_ipa.variants(w)})
    pages = {}
    for i in range(0, len(titles), 20):
        pages.update(fetch_ipa.wikitext(titles[i:i + 20])); time.sleep(1)
    out = {}
    for w in words:
        page = pages.get(w)   # exact case first: "Wahl" and "wahl" are different pages
        ipa = fetch_ipa.ipa_from(page) if page else None
        if not ipa:
            for v in fetch_ipa.variants(w):
                ipa = fetch_ipa.ipa_from(pages.get(v))
                if ipa: break
        out[w] = ipa
    return out

def find_audio(words):
    """Candidate recordings of exactly each word, best origin first."""
    pages = {}
    ws = sorted(words)
    for i in range(0, len(ws), 20):
        pages.update(check_native.audio_by_title(ws[i:i + 20])); time.sleep(1.5)
    out = {}
    for w in ws:
        files = [f for f in pages.get(w, []) if check_native.is_word_file(f, w)]
        out[w] = sorted(dict.fromkeys(files), key=lambda f: ORDER[fetch_native.origin(f)])
    return out

class Blocked(Exception):
    pass

WAIT = [0]   # longest Retry-After Wikimedia asked for in this run (seconds)

PACE = float(os.environ.get("PACE", "3"))   # seconds between downloads
_last_dl = [0.0]

def download_once(url):
    """Polite download: paced, and short Retry-After waits (up to 30 s) are honoured.
    A long wait means Wikimedia is rate-limiting this server for now: give up until the next run."""
    for attempt in range(5):
        gap = PACE - (time.time() - _last_dl[0])
        if gap > 0: time.sleep(gap)
        _last_dl[0] = time.time()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=fetch_native.UA), timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code not in (429, 403, 503): raise
            ra = e.headers.get("Retry-After")
            wait = int(ra) if ra and ra.isdigit() else 999
            if wait > 30 or attempt == 4:
                WAIT[0] = max(WAIT[0], wait if wait < 999 else 600)
                raise Blocked(f"HTTP {e.code}, Retry-After {ra}")
            time.sleep(wait + 2 + attempt * 3)

def pick_native(word, st, info, key, region, blocked):
    """Try candidates in order until one passes. Returns True if it hit the rate limit."""
    tried = st.setdefault("tried", {})
    for f in st["cands"]:
        if f in tried: continue
        # candidates are sorted German, region-unknown, Swiss, Austrian: the first that passes wins,
        # so an Austrian recording is only used when nothing else passes
        meta = info.get(f)
        if not meta:
            tried[f] = "not on Commons"; continue
        if blocked: return True
        try:
            raw = download_once(meta["url"])
        except Blocked as e:
            print(f"  rate-limited downloading {f}: {e}", flush=True)
            return True
        except Exception as e:
            tried[f] = f"error: {e}"; continue
        try:
            mp3 = fetch_native.to_mp3(raw, f)
            dur = fetch_native.duration(mp3)
            if not 0.2 <= dur <= 4:
                tried[f] = f"rejected: {dur:.1f} s long"; continue
            s = check_audio.summarize(word, check_audio.assess(word, check_audio.to_wav16k_bytes(mp3), key, region))
            score = s["overall"]
        except Exception as e:
            tried[f] = f"error: {e}"; continue
        if score is None or score < PASS:
            tried[f] = f"rejected: score {score if score is None else round(score)}"; continue
        name = "rules/" + hashlib.sha1(f.encode()).hexdigest()[:12] + ".mp3"
        open(os.path.join(ROOT, "audio", name), "wb").write(mp3)
        tried[f] = f"ok: {round(score)}"
        st["native"] = {"origin": fetch_native.origin(f), "file": name, "source": f, "page": meta["page"],
                        "artist": meta["artist"], "license": meta["license"], "score": round(score)}
        time.sleep(1)
        return False
    return False

def main():
    key, region = os.environ.get("AZURE_SPEECH_KEY"), os.environ.get("AZURE_SPEECH_REGION", "japaneast")
    if not key: sys.exit("Set AZURE_SPEECH_KEY.")
    budget = float(os.environ.get("TIME_BUDGET", "1200"))
    t0 = time.time()
    words = rule_words()
    os.makedirs(AZ_OUT, exist_ok=True)
    state = json.load(open(STATE, encoding="utf-8")) if os.path.exists(STATE) else {}
    state = {w: v for w, v in state.items() if w in words}

    # 1. IPA (re-checked on each new run, so Wiktionary fixes come through; reused within a run's loop)
    if os.environ.get("REUSE_IPA") and all(state.get(w, {}).get("ipa") for w in words):
        ipas = {w: state[w]["ipa"] for w in words}
    else:
        ipas = lookup_ipa(words)
    for w, exp in words.items():
        st = state.setdefault(w, {})
        st["ipa"] = ipas.get(w)
        if not st["ipa"]:
            st["ok"], st["why"] = False, "no IPA on Wiktionary"; continue
        sym, long_, diph = stressed_vowel(st["ipa"])
        got = None if sym is None or diph else ("long" if long_ else "short")
        if len(exp) != 1 or got not in exp:
            st["ok"], st["why"] = False, f"IPA [{st['ipa']}] has a {got or 'unclear'} stressed vowel, rule wants {'/'.join(sorted(exp))}"
        else:
            st["ok"], st["why"] = True, ""
    good = [w for w in words if state[w]["ok"]]
    print(f"{len(good)} of {len(words)} words pass the IPA check", flush=True)

    # 2. Azure TTS for every good word (no Wikimedia involved)
    made = 0
    for w in good:
        fn = "rules/azure/" + hashlib.sha1(f"{VOICE}|{w}".encode()).hexdigest()[:12] + ".mp3"
        if not os.path.exists(os.path.join(ROOT, "audio", fn)):
            open(os.path.join(ROOT, "audio", fn), "wb").write(trim_audio.trim_bytes(generate_audio.synth(w, VOICE, key, region)))
            made += 1; time.sleep(0.25)
        state[w]["azure"] = fn
    print(f"Azure audio: {made} new files", flush=True)

    # 3. Native recordings
    need = [w for w in good if not state[w].get("native") and not state[w].get("native_done")]
    if need:
        cands = find_audio(need)
        for w in need: state[w]["cands"] = cands.get(w, [])
        names = sorted({f for w in need for f in state[w]["cands"]})
        info = {}
        for i in range(0, len(names), 50):
            info.update(fetch_native.file_info(names[i:i + 50])); time.sleep(1)
        blocked = False
        for w in need:
            if time.time() - t0 > budget:
                print("Time budget reached.", flush=True); break
            blocked = pick_native(w, state[w], info, key, region, blocked) or blocked
            st = state[w]
            if not blocked or st.get("native"):
                st["native_done"] = bool(st.get("native")) or all(f in st.get("tried", {}) for f in st["cands"])
            print(f"  {w}: {st['native']['origin'] + ' ' + str(st['native']['score']) if st.get('native') else ('none' if st.get('native_done') else 'pending')}", flush=True)
            json.dump(state, open(STATE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    # 4. Outputs
    used = {state[w]["native"]["file"] for w in good if state[w].get("native")} | {state[w]["azure"] for w in good}
    for d in (OUT, AZ_OUT):
        for f in os.listdir(d):
            rel = os.path.relpath(os.path.join(d, f), os.path.join(ROOT, "audio"))
            if f.endswith(".mp3") and rel not in used: os.remove(os.path.join(d, f))
    data = {"source": "IPA: de.wiktionary.org (CC BY-SA). Native recordings: Wikimedia Commons, licenses per file.",
            "words": {w: {"ipa": state[w]["ipa"], "azure": state[w]["azure"],
                          **({"native": state[w]["native"]} if state[w].get("native") else {})} for w in good},
            "dropped": {w: state[w]["why"] for w in words if not state[w]["ok"]}}
    json.dump(data, open(os.path.join(ROOT, "data", "rules.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    json.dump(state, open(STATE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    pending = [w for w in good if not state[w].get("native") and not state[w].get("native_done")]
    nat = sum(1 for w in good if state[w].get("native"))
    lines = ["# Rules module word data", "",
             f"{len(good)} of {len(words)} words usable. {nat} have a native recording, "
             f"{len(good) - nat - len(pending)} have none on Commons (Azure only), {len(pending)} still pending.", "",
             "## Dropped words", ""] + [f"- {w}: {why}" for w, why in data["dropped"].items()] + \
            ["", "## Words", "", "| Word | IPA | Native |", "|---|---|---|"] + \
            [f"| {w} | {state[w]['ipa']} | " + (f"{state[w]['native']['origin']} {state[w]['native']['score']}" if state[w].get("native")
              else ("pending" if w in pending else "none: " + "; ".join(f"{f} ({r})" for f, r in state[w].get("tried", {}).items()) or "none")) + " |"
             for w in good]
    open(os.path.join(ROOT, "qa", "rules-report.md"), "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print("\n".join(lines[:3]), flush=True)
    with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a") as gh:
        gh.write(f"pending={len(pending)}\n")
    open("/tmp/rules_status", "w").write(f"{len(pending)} {WAIT[0]}\n")   # for the workflow's loop

if __name__ == "__main__":
    main()
