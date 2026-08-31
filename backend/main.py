"""
Reel backend — handles the parts a browser can't do well on its own:
  1. /api/analyze   -> transcribe audio, detect silences, suggest highlight ranges
  2. /api/process    -> actually cut/caption/score the video with ffmpeg and return it

Run locally:
    pip install -r requirements.txt
    export OPENAI_API_KEY=sk-...
    uvicorn main:app --reload --port 8000

Deploy anywhere that can run a long-lived Python process + ffmpeg
(Render, Railway, Fly.io, a small VPS). GitHub Pages CANNOT run this file —
it only hosts the frontend's static files.
"""

import json
import os
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, File, Form, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from openai import OpenAI

app = FastAPI(title="Reel backend")

# Allow the GitHub Pages frontend (or local dev) to call this API.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # tighten to your actual frontend origin in production
    allow_methods=["*"],
    allow_headers=["*"],
)

client = OpenAI()  # reads OPENAI_API_KEY from env
WORKDIR = Path(tempfile.gettempdir()) / "reel_jobs"
WORKDIR.mkdir(exist_ok=True)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def run(cmd: List[str]):
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"Command failed: {' '.join(cmd)}\n{result.stderr[-4000:]}")
    return result


def get_duration(path: Path) -> float:
    out = run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ])
    return float(out.stdout.strip())


def detect_silences(path: Path, noise_db: str = "-30dB", min_dur: float = 0.6):
    """Returns list of [start, end] silence ranges using ffmpeg's silencedetect filter."""
    result = subprocess.run(
        ["ffmpeg", "-i", str(path), "-af", f"silencedetect=noise={noise_db}:d={min_dur}", "-f", "null", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    silences = []
    start = None
    for line in result.stderr.splitlines():
        if "silence_start" in line:
            start = float(line.split("silence_start:")[1].strip())
        elif "silence_end" in line and start is not None:
            end_part = line.split("silence_end:")[1].strip()
            end = float(end_part.split("|")[0].strip())
            silences.append([start, end])
            start = None
    return silences


def extract_audio(video_path: Path, audio_path: Path):
    run(["ffmpeg", "-y", "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000", str(audio_path)])


def transcribe(audio_path: Path):
    """Calls OpenAI's speech-to-text model and returns segments with timestamps."""
    with open(audio_path, "rb") as f:
        resp = client.audio.transcriptions.create(
            model="whisper-1",
            file=f,
            response_format="verbose_json",
            timestamp_granularities=["segment"],
        )
    segments = []
    for seg in getattr(resp, "segments", []) or []:
        segments.append({
            "start": seg["start"] if isinstance(seg, dict) else seg.start,
            "end": seg["end"] if isinstance(seg, dict) else seg.end,
            "text": (seg["text"] if isinstance(seg, dict) else seg.text).strip(),
        })
    return segments


def pick_highlights(transcript, duration, target_fraction=0.35):
    """Asks an LLM to pick the most interesting segments, returns merged [start,end] ranges."""
    if not transcript:
        return []
    condensed = "\n".join(f"[{c['start']:.1f}-{c['end']:.1f}] {c['text']}" for c in transcript)
    prompt = (
        "You are editing a video transcript down to its most engaging moments for a highlight reel. "
        f"The full video is {duration:.0f} seconds long. Select segments that together add up to roughly "
        f"{target_fraction * 100:.0f}% of the runtime, favoring complete thoughts, jokes, key statements, "
        "or emotionally strong moments. Respond ONLY with a JSON array of [start, end] second pairs, "
        "using the timestamps given, nothing else.\n\nTranscript:\n" + condensed
    )
    resp = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": prompt}],
        temperature=0.3,
    )
    raw = resp.choices[0].message.content.strip()
    raw = raw.replace("```json", "").replace("```", "").strip()
    try:
        ranges = json.loads(raw)
        ranges = [[float(a), float(b)] for a, b in ranges if float(b) > float(a)]
    except Exception:
        ranges = []
    return merge_ranges(sorted(ranges))


def merge_ranges(ranges):
    if not ranges:
        return []
    merged = [ranges[0][:]]
    for s, e in ranges[1:]:
        if s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return merged


def complement_ranges(exclude, duration):
    """Given ranges to remove, return the ranges to keep."""
    exclude = merge_ranges(sorted(exclude))
    keep = []
    cursor = 0.0
    for s, e in exclude:
        if s > cursor:
            keep.append([cursor, s])
        cursor = max(cursor, e)
    if cursor < duration:
        keep.append([cursor, duration])
    return keep


def remap_transcript(transcript, keep_ranges):
    """Shift caption timestamps to match the trimmed/concatenated output timeline,
    dropping captions that fall entirely inside removed footage."""
    remapped = []
    offset = 0.0
    for s, e in keep_ranges:
        seg_len = e - s
        for c in transcript:
            cs, ce = max(c["start"], s), min(c["end"], e)
            if ce > cs:
                remapped.append({
                    "start": offset + (cs - s),
                    "end": offset + (ce - s),
                    "text": c["text"],
                })
        offset += seg_len
    return remapped


def write_srt(transcript, srt_path: Path):
    def fmt(t):
        h = int(t // 3600); m = int((t % 3600) // 60); s = t % 60
        return f"{h:02d}:{m:02d}:{s:06.3f}".replace(".", ",")
    lines = []
    for i, c in enumerate(transcript, 1):
        lines.append(str(i))
        lines.append(f"{fmt(c['start'])} --> {fmt(c['end'])}")
        lines.append(c["text"])
        lines.append("")
    srt_path.write_text("\n".join(lines), encoding="utf-8")


def build_trimmed_video(src: Path, keep_ranges, out_path: Path):
    """Cuts src down to only keep_ranges and concatenates them, using ffmpeg's concat demuxer."""
    if len(keep_ranges) == 1 and keep_ranges[0][0] == 0 and abs(keep_ranges[0][1] - get_duration(src)) < 0.05:
        # No trimming needed.
        run(["ffmpeg", "-y", "-i", str(src), "-c", "copy", str(out_path)])
        return

    job_dir = out_path.parent
    list_file = job_dir / "concat_list.txt"
    parts = []
    for i, (s, e) in enumerate(keep_ranges):
        part_path = job_dir / f"part_{i}.mp4"
        run([
            "ffmpeg", "-y", "-i", str(src), "-ss", str(s), "-to", str(e),
            "-c:v", "libx264", "-c:a", "aac", "-avoid_negative_ts", "make_zero", str(part_path),
        ])
        parts.append(part_path)
    list_file.write_text("\n".join(f"file '{p.name}'" for p in parts), encoding="utf-8")
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(list_file),
         "-c:v", "libx264", "-c:a", "aac", str(out_path)])


def burn_captions(in_path: Path, srt_path: Path, out_path: Path):
    run([
        "ffmpeg", "-y", "-i", str(in_path), "-vf",
        f"subtitles='{srt_path}':force_style='FontName=Arial,FontSize=20,PrimaryColour=&H3DA3E8&'",
        "-c:a", "copy", str(out_path),
    ])


def overlay_music(in_path: Path, music_path: Path, out_path: Path, music_volume=0.15):
    run([
        "ffmpeg", "-y", "-i", str(in_path), "-stream_loop", "-1", "-i", str(music_path),
        "-filter_complex",
        f"[1:a]volume={music_volume}[music];[0:a][music]amix=inputs=2:duration=first:dropout_transition=2[aout]",
        "-map", "0:v", "-map", "[aout]", "-shortest", "-c:v", "copy", str(out_path),
    ])


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.post("/api/analyze")
async def analyze(file: UploadFile = File(...), want_highlights: str = Form("false")):
    job_id = uuid.uuid4().hex
    job_dir = WORKDIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    video_path = job_dir / file.filename
    video_path.write_bytes(await file.read())

    duration = get_duration(video_path)
    silences = detect_silences(video_path)

    audio_path = job_dir / "audio.wav"
    extract_audio(video_path, audio_path)
    transcript = transcribe(audio_path)

    highlights = []
    if want_highlights.lower() == "true":
        highlights = pick_highlights(transcript, duration)

    return {
        "job_id": job_id,
        "duration": duration,
        "silences": silences,
        "transcript": transcript,
        "highlights": highlights,
    }


@app.post("/api/process")
async def process(
    file: UploadFile = File(...),
    options: str = Form(...),
    transcript: str = Form("[]"),
    silences: str = Form("[]"),
    highlights: str = Form("[]"),
    music_file: Optional[UploadFile] = File(None),
):
    opts = json.loads(options)
    transcript_data = json.loads(transcript)
    silences_data = json.loads(silences)
    highlights_data = json.loads(highlights)

    job_id = uuid.uuid4().hex
    job_dir = WORKDIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    src_path = job_dir / file.filename
    src_path.write_bytes(await file.read())
    duration = get_duration(src_path)

    # 1. Decide what footage to keep.
    if opts.get("highlights") and highlights_data:
        keep_ranges = merge_ranges(sorted(highlights_data))
    elif opts.get("cutSilence") and silences_data:
        keep_ranges = complement_ranges(silences_data, duration)
    else:
        keep_ranges = [[0, duration]]

    trimmed_path = job_dir / "trimmed.mp4"
    build_trimmed_video(src_path, keep_ranges, trimmed_path)
    current = trimmed_path

    # 2. Burn in captions, remapped onto the new trimmed timeline.
    if opts.get("captions") and transcript_data:
        remapped = remap_transcript(transcript_data, keep_ranges)
        srt_path = job_dir / "captions.srt"
        write_srt(remapped, srt_path)
        captioned_path = job_dir / "captioned.mp4"
        burn_captions(current, srt_path, captioned_path)
        current = captioned_path

    # 3. Layer in background music if supplied.
    if opts.get("music") and music_file is not None:
        music_path = job_dir / music_file.filename
        music_path.write_bytes(await music_file.read())
        scored_path = job_dir / "scored.mp4"
        overlay_music(current, music_path, scored_path)
        current = scored_path

    final_path = job_dir / "final.mp4"
    if current != final_path:
        run(["ffmpeg", "-y", "-i", str(current), "-c", "copy", str(final_path)])

    return FileResponse(final_path, media_type="video/mp4", filename="edited.mp4")


@app.get("/api/health")
async def health():
    return {"status": "ok"}
