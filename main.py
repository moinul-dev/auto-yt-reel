import os
import re
import json
import sqlite3
import subprocess
from google import genai

TARGET_SCRIPT = os.environ.get("TARGET_SCRIPT", "Never give up on your dreams")
YT_SOURCE = os.environ.get("YT_SOURCE", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")

client = genai.Client(api_key=GEMINI_API_KEY)

conn = sqlite3.connect("subtitles.db")
cur = conn.cursor()
cur.execute("CREATE VIRTUAL TABLE IF NOT EXISTS subs USING fts5(video_id, start_time, end_time, text)")

def parse_vtt_time(t):
    return t.replace(',', '.').strip()

def download_and_index_subs(url):
    print("Downloading subtitles from YouTube...")
    cmd = [
        "yt-dlp",
        "--skip-download",
        "--ignore-no-formats-error",
        "--ignore-errors",
        "--write-subs",
        "--write-auto-subs",
        "--sub-lang", "en.*",
        "--sub-format", "vtt",
        "--playlist-end", "40",
        "--js-runtimes", "node",
        "-o", "subs/%(id)s.%(ext)s",
        url
    ]
    if os.path.exists("cookies.txt"):
        cmd.extend(["--cookies", "cookies.txt"])
    subprocess.run(cmd, check=False)

    if not os.path.exists("subs"):
        return

    vtt_files = [f for f in os.listdir("subs") if f.endswith(".vtt")]
    print(f"Total subtitle files downloaded: {len(vtt_files)}")

    for file in vtt_files:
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

def find_candidates(script):
    words = [w for w in re.findall(r'\w+', script) if len(w) > 2]
    candidates = []
    for w in words:
        cur.execute("SELECT video_id, start_time, end_time, text FROM subs WHERE text MATCH ? LIMIT 10", (w,))
        for row in cur.fetchall():
            candidates.append({
                "word": w,
                "video_id": row[0],
                "start": row[1],
                "end": row[2],
                "dialogue": row[3]
            })
    return candidates

def select_best_clips(script, candidates):
    prompt = f"""
    Target Script: "{script}"
    Candidate Subtitle Clips (JSON): {json.dumps(candidates[:50])}

    Select the best sequence of clips to match the Target Script words/phrases in exact order.
    Keep each clip short (1.5 to 3 seconds) around the target word.
    Return ONLY a valid JSON array in this format:
    [
      {{"video_id": "...", "start": "00:01:10.00", "end": "00:01:12.50"}}
    ]
    """
    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt
    )
    raw = response.text.strip()
    raw = re.sub(r'^```json|```$', '', raw, flags=re.MULTILINE).strip()
    return json.loads(raw)

def build_reel(selected_clips):
    os.makedirs("clips", exist_ok=True)
    concat_lines = []

    for i, clip in enumerate(selected_clips):
        raw_clip = f"clips/raw_{i}.mp4"
        cropped_clip = f"clips/final_{i}.mp4"
        yt_url = f"https://www.youtube.com/watch?v={clip['video_id']}"
        section = f"*{clip['start']}-{clip['end']}"

        dl_cmd = [
            "yt-dlp",
            "--download-sections", section,
            "-f", "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/best",
            "--force-keyframes-at-cuts",
            "--js-runtimes", "node",
            "-o", raw_clip,
            yt_url
        ]
        if os.path.exists("cookies.txt"):
            dl_cmd.extend(["--cookies", "cookies.txt"])
        subprocess.run(dl_cmd, check=False)

        if os.path.exists(raw_clip):
            ffmpeg_crop = [
                "ffmpeg", "-y", "-i", raw_clip,
                "-vf", "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920",
                "-c:v", "libx264", "-preset", "fast", "-c:a", "aac",
                cropped_clip
            ]
            subprocess.run(ffmpeg_crop, check=True)
            concat_lines.append(f"file '{cropped_clip}'\n")

    if not concat_lines:
        raise ValueError("Clips could not be downloaded from YouTube (add YT_COOKIES secret).")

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
        raise ValueError("No matching dialogue found in subtitles! Try a different channel or add YT_COOKIES.")
    best_clips = select_best_clips(TARGET_SCRIPT, candidates)
    build_reel(best_clips)
    print("Reel successfully generated: final_reel.mp4")
