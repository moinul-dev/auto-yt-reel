import os
import re
import json
import sqlite3
import subprocess
import requests
import tempfile
from pathlib import Path
from google import genai

TARGET_SCRIPT = os.environ.get("TARGET_SCRIPT", "Never give up on your dreams").strip()
RAW_URL = os.environ.get("YT_SOURCE", "https://www.youtube.com/@Goalcast/videos").strip()
YT_SOURCE = re.split(r'[\]\(\s]', RAW_URL)[0]
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
FALLBACK_CHANNELS = [
    "https://www.youtube.com/@Goalcast/videos",
    "https://www.youtube.com/@Motivation2Study/videos",
]

client = genai.Client(api_key=GEMINI_API_KEY)

conn = sqlite3.connect("subtitles.db")
cur = conn.cursor()
cur.execute("CREATE VIRTUAL TABLE IF NOT EXISTS subs USING fts5(video_id, start_time, end_time, text)")

# কুকি-মুক্ত পাবলিক মিরর সার্ভার লিস্ট (GitHub IP বাইপাস করার জন্য)
INVIDIOUS_INSTANCES = [
    "https://inv.nadeko.net",
    "https://yewtu.be",
    "https://invidious.nerdvpn.de",
    "https://iv.ggtyler.dev"
]

PIPED_API_INSTANCES = [
    "https://pipedapi.kavin.rocks",
    "https://pipedapi.adminforge.de",
    "https://api.piped.private.coffee"
]

def sec_to_timestamp(sec):
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}"

def parse_vtt_content(video_id, content):
    count = 0
    blocks = re.split(r'\n\n+', content)
    for block in blocks:
        lines = block.strip().splitlines()
        for idx, line in enumerate(lines):
            if "-->" in line:
                times = line.split("-->")
                start = times[0].replace(',', '.').strip()
                end = times[1].split()[0].replace(',', '.').strip()
                text = re.sub(r'<[^>]+>', '', " ".join(lines[idx+1:])).strip()
                if text:
                    cur.execute("INSERT INTO subs VALUES (?, ?, ?, ?)", (video_id, start, end, text))
                    count += 1
                break
    return count

# ১. চ্যানেল থেকে ভিডিও আইডি বের করা
def get_video_ids(url):
    cmd = ["yt-dlp", "--flat-playlist", "--print", "id", "--playlist-end", "35", url]
    res = subprocess.run(cmd, capture_output=True, text=True)
    return [vid.strip() for vid in res.stdout.splitlines() if len(vid.strip()) == 11]

# ২. Piped & Invidious Proxy API দিয়ে কুকিজ ছাড়া সাবটাইটেল সংগ্রহ
def fetch_subtitles_via_proxies(video_ids):
    indexed_videos = 0
    for vid in video_ids[:35]:
        got_sub = False

        # Primary fallback: ask yt-dlp to download English captions directly.
        # Public proxy APIs are frequently unavailable or do not expose captions.
        player_clients = ["android_vr,web_creator", "web", "ios"]
        for player_client in player_clients:
            if got_sub:
                break
            try:
                with tempfile.TemporaryDirectory(prefix="yt-subs-") as tmpdir:
                    output_template = str(Path(tmpdir) / "%(id)s.%(ext)s")
                    res = subprocess.run(
                        [
                            "yt-dlp",
                            "--skip-download",
                            "--write-subs",
                            "--write-auto-subs",
                            "--sub-format", "vtt",
                            "--sub-langs", "en.*,en",
                            "--extractor-args",
                            f"youtube:player_client={player_client};pot_server_url=http://127.0.0.1:4416",
                            "-o", output_template,
                            f"https://www.youtube.com/watch?v={vid}",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=25,
                    )
                    if res.returncode == 0:
                        for vtt_path in Path(tmpdir).glob("*.vtt"):
                            if parse_vtt_content(vid, vtt_path.read_text(encoding="utf-8", errors="replace")) > 0:
                                got_sub = True
                                break
            except Exception:
                continue

        # Direct timedtext fallback. It works without a proxy for some
        # public videos and for YouTube-generated English transcripts.
        if not got_sub:
            timedtext_urls = [
                f"https://www.youtube.com/api/timedtext?v={vid}&lang=en&fmt=vtt",
                f"https://www.youtube.com/api/timedtext?v={vid}&lang=en&kind=asr&fmt=vtt",
            ]
            for timedtext_url in timedtext_urls:
                try:
                    r = requests.get(timedtext_url, timeout=8)
                    if r.status_code == 200 and "-->" in r.text:
                        if parse_vtt_content(vid, r.text) > 0:
                            got_sub = True
                            break
                except Exception:
                    continue
        
        # Method 1: Piped API দিয়ে সাবটাইটেল URL নেওয়া
        if not got_sub:
            for api in PIPED_API_INSTANCES:
                try:
                    r = requests.get(f"{api}/streams/{vid}", timeout=6)
                    if r.status_code == 200:
                        data = r.json()
                        for sub in data.get("subtitles", []):
                            if sub.get("code", "").startswith("en"):
                                vtt_res = requests.get(sub["url"], timeout=6)
                                if vtt_res.status_code == 200 and "-->" in vtt_res.text:
                                    if parse_vtt_content(vid, vtt_res.text) > 0:
                                        got_sub = True
                                        break
                    if got_sub:
                        break
                except Exception:
                    continue

        # Method 2: Invidious Captions API
        if not got_sub:
            for inv in INVIDIOUS_INSTANCES:
                try:
                    r = requests.get(f"{inv}/api/v1/captions/{vid}?label=English", timeout=6)
                    if r.status_code == 200 and "-->" in r.text:
                        if parse_vtt_content(vid, r.text) > 0:
                            got_sub = True
                            break
                except Exception:
                    continue

        if got_sub:
            indexed_videos += 1
            if indexed_videos >= 15: # ১৫টি ভিডিওর সাবটাইটেল পেলেই যথেষ্ট
                break

    conn.commit()
    print(f"Successfully indexed subtitles via Proxy APIs for {indexed_videos} videos.")
    return indexed_videos

# ৩. ডেটাবেজ থেকে ক্যান্ডিডেট খোঁজা
def find_candidates(script):
    words = [w for w in re.findall(r'\w+', script) if len(w) > 2]
    candidates = []
    for w in words:
        cur.execute("SELECT video_id, start_time, end_time, text FROM subs WHERE text MATCH ? LIMIT 12", (w,))
        for row in cur.fetchall():
            candidates.append({
                "word": w,
                "video_id": row[0],
                "start": row[1],
                "end": row[2],
                "dialogue": row[3]
            })
    return candidates

# ৪. Gemini AI দিয়ে সেরা ক্লিপ বাছাই
def select_best_clips(script, candidates):
    prompt = f"""
    Target Script: "{script}"
    Candidate Subtitle Clips (JSON): {json.dumps(candidates[:50])}

    Select the best sequence of clips to match the Target Script words/phrases in exact order.
    Keep each clip short (1.5 to 3.5 seconds) around the target word.
    Return ONLY a valid JSON array in this format:
    [
      {{"video_id": "...", "start": "00:01:10.000", "end": "00:01:12.500"}}
    ]
    """
    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt
    )
    raw = re.sub(r'^```json|```$', '', response.text.strip(), flags=re.MULTILINE).strip()
    return json.loads(raw)

# ৫. PO Token + Proxy Mirrors দিয়ে কুকিজ ছাড়া ক্লিপ ডাউনলোড
def download_clip_cookie_free(video_id, section, output_path):
    targets = [
        # স্ট্র্যাটেজি ১: PO Token + android_vr/web_creator
        ["--extractor-args", "youtube:player_client=android_vr,web_creator;pot_server_url=http://127.0.0.1:4416", f"https://www.youtube.com/watch?v={video_id}"],
        # স্ট্র্যাটেজি ২ ও ৩: Invidious মিরর সার্ভার
        [f"https://inv.nadeko.net/watch?v={video_id}"],
        [f"https://yewtu.be/watch?v={video_id}"],
        [f"https://iv.ggtyler.dev/watch?v={video_id}"]
    ]

    for idx, args in enumerate(targets):
        print(f"Downloading {video_id} (Method {idx+1})...")
        cmd = [
            "yt-dlp",
            "--download-sections", section,
            "-f", "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[ext=mp4]/best",
            "--force-keyframes-at-cuts",
            "-o", output_path
        ] + args
        subprocess.run(cmd, check=False)
        if os.path.exists(output_path) and os.path.getsize(output_path) > 10000:
            return True
    return False

# ৬. FFmpeg দিয়ে 9:16 রিল রেন্ডার
def build_reel(selected_clips):
    os.makedirs("clips", exist_ok=True)
    concat_lines = []

    for i, clip in enumerate(selected_clips):
        raw_clip = f"clips/raw_{i}.mp4"
        cropped_clip = f"clips/final_{i}.mp4"
        section = f"*{clip['start']}-{clip['end']}"

        if download_clip_cookie_free(clip['video_id'], section, raw_clip):
            ffmpeg_crop = [
                "ffmpeg", "-y", "-i", raw_clip,
                "-vf", "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920",
                "-c:v", "libx264", "-preset", "fast", "-c:a", "aac",
                cropped_clip
            ]
            subprocess.run(ffmpeg_crop, check=True)
            concat_lines.append(f"file '{cropped_clip}'\n")

    if not concat_lines:
        raise ValueError("Could not download video clips from mirrors or PO token.")

    with open("list.txt", "w") as f:
        f.writelines(concat_lines)

    subprocess.run([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0",
        "-i", "list.txt", "-c", "copy", "final_reel.mp4"
    ], check=True)

if __name__ == "__main__":
    sources = [YT_SOURCE]
    sources.extend(source for source in FALLBACK_CHANNELS if source != YT_SOURCE)

    vids = []
    seen = set()
    for source in sources:
        source_vids = get_video_ids(source)
        print(f"Found {len(source_vids)} videos at {source}.")
        for vid in source_vids:
            if vid not in seen:
                seen.add(vid)
                vids.append(vid)

    fetch_subtitles_via_proxies(vids)
    candidates = find_candidates(TARGET_SCRIPT)
    if not candidates:
        raise ValueError("No matching dialogue found in proxy subtitles! Try another channel like @Goalcast or @Motivation2Study.")
    best_clips = select_best_clips(TARGET_SCRIPT, candidates)
    print("Selected clips:", json.dumps(best_clips, indent=2))
    build_reel(best_clips)
    print("Reel successfully generated: final_reel.mp4")
