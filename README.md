# Reel — automatic video editor

A web app that takes a raw video and automatically:
- cuts silences,
- adds burned-in captions (via transcription),
- picks highlight clips from long footage, and
- layers in background music.

The project is split in two because **GitHub Pages can only host static files** — it
can't run Python or ffmpeg. So:

- `frontend/` — plain HTML/CSS/JS. Deploy this to GitHub Pages.
- `backend/` — a Python (FastAPI) server that does the actual transcription,
  analysis, and ffmpeg rendering. Deploy this somewhere that runs a real server
  (Render, Railway, Fly.io, or your own VPS). GitHub Pages cannot run it.

## 1. Run the backend

```bash
cd backend
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
export OPENAI_API_KEY=sk-...          # used for transcription + highlight picking
uvicorn main:app --reload --port 8000
```

You also need `ffmpeg` installed on the machine/server (`apt install ffmpeg` on
Debian/Ubuntu, `brew install ffmpeg` on macOS).

Test it's alive: open `http://localhost:8000/api/health` — should return `{"status":"ok"}`.

### Deploying the backend
Any host that runs a persistent Python process with ffmpeg available works:
- **Render / Railway**: point them at `backend/`, set the start command to
  `uvicorn main:app --host 0.0.0.0 --port $PORT`, add `OPENAI_API_KEY` as an
  env var, and make sure ffmpeg is installed (Render/Railway's default images
  usually include it, or add a build step).
- **A VPS**: install Python + ffmpeg, run behind `nginx` + `systemd`, or just
  `uvicorn` in a `screen`/`tmux` session to start.

Video processing is CPU-heavy — a small free-tier instance will be slow on
longer videos. That's expected.

## 2. Deploy the frontend to GitHub Pages

1. Push the contents of `frontend/` to a GitHub repo (root of the repo, or a
   `/docs` folder — either works, just set it in step 2).
2. In the repo: **Settings → Pages → Source** → pick the branch/folder your
   files live in → Save.
3. Visit the `https://<username>.github.io/<repo>/` URL GitHub gives you.
4. On first load, the page will ask for your **backend server URL**
   (e.g. `https://your-backend.onrender.com`) — paste the address from step 1.
   It's stored in the browser's `localStorage`, so you only set it once per browser.

## How editing works under the hood

1. **Analyze** (`POST /api/analyze`): uploads the video, extracts audio,
   transcribes it (OpenAI Whisper), runs ffmpeg's `silencedetect` filter, and
   optionally asks an LLM to pick highlight-worthy time ranges from the
   transcript. Returns all of this as JSON so the frontend can draw the
   timeline before the slow rendering step starts.
2. **Process** (`POST /api/process`): based on which toggles are checked,
   decides which time ranges to keep (highlights only, or everything minus
   silences, or the whole video), cuts + concatenates those ranges with
   ffmpeg, remaps caption timestamps onto the new trimmed timeline, burns in
   subtitles, optionally mixes in a music track, and streams back the final
   `.mp4`.

## Known limitations / next steps

- Whisper transcription and highlight picking use OpenAI's API, so running
  this costs a small amount per video (transcription + a cheap chat model call).
- Long videos will take a while server-side — there's no background job queue
  yet, the request just waits for ffmpeg to finish. For production use, add a
  job queue (e.g. Celery/RQ) and have the frontend poll for status instead of
  waiting on one long request.
- Highlight picking is transcript-based only (no visual/audio-energy signal
  yet) — it won't catch highlights that are purely visual with no speech.
- No auth/rate-limiting on the backend — add some before making it public,
  since video processing is expensive to run.
