import os
import re
import json
import sqlite3
import subprocess
from google import genai
from youtube_transcript_api import YouTubeTranscriptApi

# 1. ইনপুট নেওয়া এবং ভাঙা লিংক অটো-ক্লিন করা
TARGET_SCRIPT = os.environ.get("TARGET_SCRIPT", "Never give up on your dreams").strip()
RAW_URL = os.environ.get("YT_SOURCE", "https://www.youtube.com/@TED/videos").strip()
YT_SOURCE = re.split(r'[\]\(\s]', RAW_URL)[0]
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

print(f"Target Script: {TARGET_SCRIPT}")
print(f"Cleaned YouTube URL: {YT_SOURCE}")

client = genai.Client(api_key=GEMINI_API_KEY)

# 2. SQLite FTS5 ডেটাবেজ
conn = sqlite3.connect("subtitles.db")
cur = conn.cursor()
cur.execute("CREATE VIRTUAL TABLE IF NOT EXISTS subs USING fts5(video_id, start_time, end_time, text)")

def sec_to_timestamp(sec):
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}"

def parse_vtt_time(t):
    return t.replace(',', '.').strip()

# 3. কুকিজ ছাড়া সাবটাইটেল সংগ্রহ (Method A: yt-dlp + Method B: Transcript API)
def download_and_index_subs(url):
    print("Fetching video IDs & subtitles without cookies...")
    
    # প্রথমে চ্যানেল/প্লেলিস্ট থেকে ৪০টি ভিডিওর আইডি বের করা (কোনো ফরম্যাট চেক ছাড়াই)
    id_cmd = [
        "yt-dlp",
        "--flat-playlist",
        "--print", "id",
        "--playlist-end", "40",
        url
    ]
    res = subprocess.run(id_cmd, capture_output=True, text=True)
    video_ids = [vid.strip() for vid in res.stdout.splitlines() if len(vid.strip()) == 11]
    print(f"Found {len(video_ids)} videos.")

    # Method A: YouTubeTranscriptApi দিয়ে সরাসরি সাবটাইটেল ইনডেক্স (সবচেয়ে দ্রুত ও ব্লক-প্রুফ)
    indexed_count = 0
    for vid in video_ids:
        try:
            transcript = YouTubeTranscriptApi.get_transcript(vid, languages=['en', 'en-US', 'en-GB'])
            for entry in transcript:
                start = sec_to_timestamp(entry['start'])
                end = sec_to_timestamp(entry['start'] + entry['duration'])
                text = entry['text'].replace('\n', ' ').strip()
                if text:
                    cur.execute("INSERT INTO subs VALUES (?, ?, ?, ?)", (vid, start, end, text))
            indexed_count += 1
        except Exception:
            continue

    print(f"Indexed subtitles via Transcript API for {indexed_count} videos.")

    # Method B: যদি Transcript API-তে কম ডেটা আসে, তবে yt-dlp android_vr ক্লায়েন্ট দিয়ে VTT নামানো
    if indexed_count < 3:
        print("Running fallback yt-dlp subtitle extractor (android_vr client)...")
        cmd = [
            "yt-dlp",
            "--skip-download",
            "--ignore-no-formats-error",
            "--ignore-errors",
            "--write-subs",
            "--write-auto-subs",
            "--sub-lang", "en.*",
            "--sub-format", "vtt",
            "--playlist-end", "30",
            "--extractor-args", "youtube:player_client=android_vr,tv",
            "-o", "subs/%(id)s.%(ext)s",
            url
        ]
        subprocess.run(cmd, check=False)

        if os.path.exists("subs"):
            for file in os.listdir("subs"):
                if not file.endswith(".vtt"):
                    continue
                video_id = file.split(".")[0]
                with open(os.path.join("subs", file), "r", encoding="utf-8") as f:
                    content = f.read()
                blocks = re.split(r'\n\n+', content)
                for block in blocks:
                    lines = block.strip().splitlines()
                    for idx, line in enumerate(lines):
                        if "-->" in line:
                            times = line.split("-->")
                            start = parse_vtt_time(times[0])
                            end = parse_vtt_time(times[1].split()[0])
                            text = re.sub(r'<[^>]+>', '', " ".join(lines[idx+1:])).strip()
                            if text:
                                cur.execute("INSERT INTO subs VALUES (?, ?, ?, ?)", (video_id, start, end, text))
                            break
    conn.commit()

# 4. ডেটাবেজ থেকে সম্ভাব্য ক্লিপ খোঁজা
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

# 5. Gemini API দিয়ে সেরা ক্লিপ বাছাই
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
    raw = response.text.strip()
    raw = re.sub(r'^```json|```$', '', raw, flags=re.MULTILINE).strip()
    return json.loads(raw)

# 6. কুকিজ ছাড়া মাল্টি-ক্লায়েন্ট ও মিরর সার্ভার দিয়ে ক্লিপ ডাউনলোড
def download_clip_no_cookies(video_id, section, output_path):
    # বাইপাস লিস্ট: android_vr -> tv -> web_creator -> Invidious Mirror
    strategies = [
        ["--extractor-args", "youtube:player_client=android_vr,tv", f"https://www.youtube.com/watch?v={video_id}"],
        ["--extractor-args", "youtube:player_client=ios,web_creator", "--js-runtimes", "node", f"https://www.youtube.com/watch?v={video_id}"],
        [f"https://inv.nadeko.net/watch?v={video_id}"],
        [f"https://yewtu.be/watch?v={video_id}"]
    ]

    for idx, strat in enumerate(strategies):
        print(f"Trying download strategy {idx+1} for {video_id}...")
        cmd = [
            "yt-dlp",
            "--download-sections", section,
            "-f", "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/best",
            "--force-keyframes-at-cuts",
            "-o", output_path
        ] + strat
        subprocess.run(cmd, check=False)
        if os.path.exists(output_path) and os.path.getsize(output_path) > 10000:
            return True
    return False

# 7. FFmpeg দিয়ে ফাইনাল রিল রেন্ডার
def build_reel(selected_clips):
    os.makedirs("clips", exist_ok=True)
    concat_lines = []

    for i, clip in enumerate(selected_clips):
        raw_clip = f"clips/raw_{i}.mp4"
        cropped_clip = f"clips/final_{i}.mp4"
        section = f"*{clip['start']}-{clip['end']}"

        success = download_clip_no_cookies(clip['video_id'], section, raw_clip)
        if success:
            ffmpeg_crop = [
                "ffmpeg", "-y", "-i", raw_clip,
                "-vf", "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920",
                "-c:v", "libx264", "-preset", "fast", "-c:a", "aac",
                cropped_clip
            ]
            subprocess.run(ffmpeg_crop, check=True)
            concat_lines.append(f"file '{cropped_clip}'\n")

    if not concat_lines:
        raise ValueError("All cookie-free strategies failed to download clips.")

    with open("list.txt", "w") as f:
        f.writelines(concat_lines)

    subprocess.run([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0",
        "-i", "list.txt", "-c", "copy", "final_reel.mp4"
    ], check=True)

if __name__ == "__main__":
    download_and_index_subs(YT_SOURCE)
    candidates = find_candidates(TARGET_SCRIPT)
    if not candidates:
        raise ValueError("No matching dialogue found in subtitles! Try a different channel.")
    best_clips = select_best_clips(TARGET_SCRIPT, candidates)
    print("Selected clips:", json.dumps(best_clips, indent=2))
    build_reel(best_clips)
    print("Reel successfully generated: final_reel.mp4")
