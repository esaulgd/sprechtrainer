#!/usr/bin/env python3
"""Cut the silence at the start of MP3 files, so a sound starts right when you tap play.

Azure's voice files start with about 0.2 s of silence and native recordings with up to 0.2 s.
This keeps KEEP seconds before the first audible sound and re-encodes at the file's own
bitrate and sample rate. Files that already start quickly are left alone, so it's safe to run
again and again.

Usage: python3 tools/trim_audio.py [files or folders...]   (default: every MP3 under audio/)
Also used as a module by the audio pipelines: trim_bytes(mp3) -> mp3.
"""
import array, glob, json, os, subprocess, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEEP = 0.03          # seconds of silence kept before the first sound (the MP3 encoder adds ~45 ms more)
SLACK = 0.10         # trim only if there is more than KEEP + SLACK of silence: re-encoded files stay below it
SR = 16000

def lead_seconds(mp3):
    """Time until the first sample above -55 dBFS and above 0.5% of the peak. This low threshold
    finds the real start of quiet sounds (f, s, sch, h), so they never get clipped."""
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", "-", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"],
                         input=mp3, capture_output=True, check=True).stdout
    a = array.array("h", raw)
    if not a: return 0.0
    peak = max(abs(x) for x in a) or 1
    thr = max(32768 * 10 ** (-55 / 20), peak * 0.005)
    for i, x in enumerate(a):
        if abs(x) > thr: return i / SR
    return 0.0

def stream_info(mp3):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=sample_rate,bit_rate", "-of", "json", "-"],
                         input=mp3, capture_output=True, check=True).stdout
    s = json.loads(out)["streams"][0]
    return int(s.get("sample_rate") or 24000), int(s.get("bit_rate") or 64000)

def trim_bytes(mp3):
    """The MP3 with its leading silence cut to KEEP seconds, or unchanged if it's already short."""
    lead = lead_seconds(mp3)
    if lead <= KEEP + SLACK: return mp3
    sr, br = stream_info(mp3)
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", "-", "-af", f"atrim=start={lead - KEEP:.3f},asetpts=PTS-STARTPTS",
                           "-ac", "1", "-ar", str(sr), "-b:a", f"{max(32, round(br / 1000))}k", "-f", "mp3", "-"],
                          input=mp3, capture_output=True, check=True).stdout

def main():
    args = sys.argv[1:] or [os.path.join(ROOT, "audio")]
    files = []
    for a in args:
        files += sorted(glob.glob(os.path.join(a, "**", "*.mp3"), recursive=True)) if os.path.isdir(a) else [a]
    changed = 0
    for f in files:
        data = open(f, "rb").read()
        new = trim_bytes(data)
        if new is not data:
            open(f, "wb").write(new); changed += 1
    print(f"{changed} of {len(files)} files trimmed")

if __name__ == "__main__":
    main()
