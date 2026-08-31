// ---------- Config ----------
const SERVER_KEY = 'reel_server_url';
let serverUrl = localStorage.getItem(SERVER_KEY) || '';

const settingsDialog = document.getElementById('settingsDialog');
const serverUrlInput = document.getElementById('serverUrlInput');
document.getElementById('settingsToggle').addEventListener('click', (e) => {
  e.preventDefault();
  serverUrlInput.value = serverUrl;
  settingsDialog.showModal();
});
document.getElementById('settingsForm').addEventListener('submit', () => {
  serverUrl = serverUrlInput.value.replace(/\/$/, '');
  localStorage.setItem(SERVER_KEY, serverUrl);
});
if (!serverUrl) {
  // Prompt on first load so requests don't silently fail.
  setTimeout(() => { serverUrlInput.value = ''; settingsDialog.showModal(); }, 400);
}

// ---------- Idle waveform animation on the hero ----------
const wavePath = document.getElementById('wavePath');
let t = 0;
function drawWave() {
  const points = [];
  const width = 800, mid = 60;
  for (let x = 0; x <= width; x += 16) {
    const y = mid + Math.sin((x + t) * 0.02) * 14 * Math.sin(x * 0.005 + t * 0.01);
    points.push(`${x},${y.toFixed(1)}`);
  }
  wavePath.setAttribute('d', 'M ' + points.join(' L '));
  t += 3;
  requestAnimationFrame(drawWave);
}
drawWave();

// ---------- Upload handling ----------
const dropzone = document.getElementById('dropzone');
const fileInput = document.getElementById('fileInput');
const workspace = document.getElementById('workspace');
const preview = document.getElementById('preview');
const fileNameEl = document.getElementById('fileName');
const fileSizeEl = document.getElementById('fileSize');

let currentFile = null;

['dragover', 'dragenter'].forEach(evt =>
  dropzone.addEventListener(evt, (e) => { e.preventDefault(); dropzone.classList.add('dragover'); })
);
['dragleave', 'drop'].forEach(evt =>
  dropzone.addEventListener(evt, (e) => { e.preventDefault(); dropzone.classList.remove('dragover'); })
);
dropzone.addEventListener('drop', (e) => {
  if (e.dataTransfer.files.length) loadFile(e.dataTransfer.files[0]);
});
dropzone.addEventListener('click', () => fileInput.click());
fileInput.addEventListener('change', () => { if (fileInput.files.length) loadFile(fileInput.files[0]); });

function loadFile(file) {
  if (!file.type.startsWith('video/')) { alert('Please choose a video file.'); return; }
  currentFile = file;
  preview.src = URL.createObjectURL(file);
  fileNameEl.textContent = file.name;
  fileSizeEl.textContent = formatBytes(file.size);
  dropzone.hidden = true;
  workspace.hidden = false;
  resetTimeline();
}

document.getElementById('resetBtn').addEventListener('click', () => {
  currentFile = null;
  workspace.hidden = true;
  dropzone.hidden = false;
  fileInput.value = '';
  document.getElementById('resultBlock').hidden = true;
  document.getElementById('statusBlock').hidden = true;
});

function formatBytes(bytes) {
  const mb = bytes / (1024 * 1024);
  return mb > 1024 ? (mb / 1024).toFixed(2) + ' GB' : mb.toFixed(1) + ' MB';
}

// ---------- Music toggle enables file picker ----------
const musicCheckbox = document.querySelector('input[name="music"]');
const musicFileInput = document.querySelector('input[name="musicFile"]');
musicCheckbox.addEventListener('change', () => { musicFileInput.disabled = !musicCheckbox.checked; });

// ---------- Timeline rendering ----------
const timelineTrack = document.getElementById('timelineTrack');
const timelineStatus = document.getElementById('timelineStatus');

function resetTimeline() {
  timelineTrack.innerHTML = '';
  timelineStatus.textContent = 'Not analyzed yet';
}

// segments: [{start,end,type}] where type is 'active' | 'silence' | 'highlight'
// captionRanges: [[start,end], ...] drawn as an underline on top
function renderTimeline(duration, segments, captionRanges = []) {
  timelineTrack.innerHTML = '';
  segments.forEach(seg => {
    const div = document.createElement('div');
    const widthPct = ((seg.end - seg.start) / duration) * 100;
    div.className = 'timeline-segment segment-' + seg.type;
    div.style.width = widthPct + '%';
    const hasCaption = captionRanges.some(([cs, ce]) => cs < seg.end && ce > seg.start);
    if (hasCaption) div.classList.add('segment-caption-tick');
    timelineTrack.appendChild(div);
  });
}

// ---------- Submit / process ----------
const controlsForm = document.getElementById('controlsForm');
const processBtn = document.getElementById('processBtn');
const statusBlock = document.getElementById('statusBlock');
const statusText = document.getElementById('statusText');
const progressFill = document.getElementById('progressFill');
const resultBlock = document.getElementById('resultBlock');

controlsForm.addEventListener('submit', async (e) => {
  e.preventDefault();
  if (!currentFile) return;
  if (!serverUrl) { settingsDialog.showModal(); return; }

  const opts = {
    cutSilence: controlsForm.cutSilence.checked,
    captions: controlsForm.captions.checked,
    highlights: controlsForm.highlights.checked,
    music: controlsForm.music.checked,
  };

  processBtn.disabled = true;
  statusBlock.hidden = false;
  resultBlock.hidden = true;
  setProgress(5, 'Uploading video…');

  try {
    // Step 1: analyze (transcript, silences, highlight candidates) so the
    // timeline can render before the heavier render step runs.
    const analyzeForm = new FormData();
    analyzeForm.append('file', currentFile);
    analyzeForm.append('want_highlights', opts.highlights);

    setProgress(20, 'Transcribing and analyzing…');
    const analyzeRes = await fetch(`${serverUrl}/api/analyze`, { method: 'POST', body: analyzeForm });
    if (!analyzeRes.ok) throw new Error(`Analyze failed (${analyzeRes.status})`);
    const analysis = await analyzeRes.json();

    drawTimelineFromAnalysis(analysis, opts);
    timelineStatus.textContent = 'Analysis complete';

    // Step 2: render the actual edited video server-side with ffmpeg.
    setProgress(55, 'Rendering edited video…');
    const processForm = new FormData();
    processForm.append('file', currentFile);
    processForm.append('options', JSON.stringify(opts));
    processForm.append('transcript', JSON.stringify(analysis.transcript || []));
    processForm.append('silences', JSON.stringify(analysis.silences || []));
    processForm.append('highlights', JSON.stringify(analysis.highlights || []));
    if (opts.music && musicFileInput.files[0]) {
      processForm.append('music_file', musicFileInput.files[0]);
    }

    const processRes = await fetch(`${serverUrl}/api/process`, { method: 'POST', body: processForm });
    if (!processRes.ok) throw new Error(`Processing failed (${processRes.status})`);
    const blob = await processRes.blob();

    setProgress(100, 'Done');
    const url = URL.createObjectURL(blob);
    document.getElementById('resultVideo').src = url;
    const downloadLink = document.getElementById('downloadLink');
    downloadLink.href = url;
    downloadLink.download = 'edited-' + currentFile.name.replace(/\.[^.]+$/, '') + '.mp4';
    resultBlock.hidden = false;
  } catch (err) {
    console.error(err);
    statusText.textContent = 'Something went wrong: ' + err.message;
  } finally {
    processBtn.disabled = false;
  }
});

function setProgress(pct, label) {
  progressFill.style.width = pct + '%';
  statusText.textContent = label;
}

function drawTimelineFromAnalysis(analysis, opts) {
  const duration = analysis.duration || 1;
  const silences = opts.cutSilence ? (analysis.silences || []) : [];
  const highlights = opts.highlights ? (analysis.highlights || []) : [];
  const captionRanges = opts.captions ? (analysis.transcript || []).map(c => [c.start, c.end]) : [];

  // Build a flat, ordered list of segments covering 0..duration.
  const cutPoints = new Set([0, duration]);
  silences.forEach(([s, en]) => { cutPoints.add(s); cutPoints.add(en); });
  highlights.forEach(([s, en]) => { cutPoints.add(s); cutPoints.add(en); });
  const sorted = Array.from(cutPoints).sort((a, b) => a - b);

  const segments = [];
  for (let i = 0; i < sorted.length - 1; i++) {
    const start = sorted[i], end = sorted[i + 1];
    const mid = (start + end) / 2;
    let type = 'active';
    if (silences.some(([s, en]) => mid >= s && mid < en)) type = 'silence';
    else if (highlights.length && highlights.some(([s, en]) => mid >= s && mid < en)) type = 'highlight';
    else if (highlights.length) type = 'silence'; // outside chosen highlights = trimmed
    segments.push({ start, end, type });
  }
  renderTimeline(duration, segments, captionRanges);
}
