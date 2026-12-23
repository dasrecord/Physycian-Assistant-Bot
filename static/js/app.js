// static/js/app.js  --  PhysAI frontend

const socket = io();

// ── State ────────────────────────────────────────────────────
let mediaRecorder       = null;
let audioStream         = null;
let audioChunks         = [];
let isRecording         = false;
let timerInterval       = null;
let timerSeconds        = 0;
let liveInterval        = null;
let analyser            = null;
let analyserPt          = null;
let animFrame           = null;
let currentNote         = null;
let autoGenerateTimeout = null;
let lastAudioBlob       = null;
let loadedAudioFilename = null;
let isGenerating        = false;
let isPhoneCall         = true;    // phone call mode — capture patient audio from browser tab
let phoneCallSucceeded  = null;    // null=N/A, true=stereo merged OK, false=fallback mono
let patientStream       = null;    // patient audio stream for waveform
let mergeCtx            = null;    // Web Audio context used for stereo merge
let isPaused            = false;   // recording is paused
let cancelPending       = false;   // recording is being cancelled (discard data)

const $ = id => document.getElementById(id);

function ensureServiceDateTime() {
  const now = new Date();
  const localDate = [
    now.getFullYear(),
    String(now.getMonth() + 1).padStart(2, '0'),
    String(now.getDate()).padStart(2, '0'),
  ].join('-');
  const localTime = `${String(now.getHours()).padStart(2, '0')}:${String(now.getMinutes()).padStart(2, '0')}`;
  if (!$('service-date').value) $('service-date').value = localDate;
  if (!$('service-time').value) $('service-time').value = localTime;
}

// ── Socket events ─────────────────────────────────────────────
socket.on('connect',    () => updatePills());
socket.on('disconnect', () => setStatus('Disconnected.', 'error'));
socket.on('status', d => setStatus(d.msg, d.level || 'info'));

socket.on('transcript_corrections', d => {
  if (d && d.count) {
    setStatus(`Vocabulary corrections applied: ${d.count}`, 'info');
    if (window.console) console.log('[vocab] corrections:', d.changes);
  }
});

socket.on('partial_transcript', d => {
  $('transcript').value = d.transcript;
});

socket.on('transcript_ready', d => {
  $('transcript').value = d.transcript;
  $('btn-generate').disabled = false;
  setStatus('Transcript ready. Generating in 3s…', 'success');
  startAutoGenerate();
});

socket.on('note_streaming', d => {
  const el = $('note-full');
  el.value += d.token;
  el.scrollTop = el.scrollHeight;
});

socket.on('note_ready', note => {
  isGenerating = false;
  $('btn-generate').disabled = false;
  const isMeeting = document.body.classList.contains('meeting-mode');
  $('btn-generate').textContent = isMeeting ? '📝 Generate Meeting Notes' : '\u{1F4C4} Generate SOAP Note';
  currentNote = note;
  renderNote(note);
  $('btn-copy').disabled    = false;
  $('btn-oscar').disabled   = false;
  $('btn-rx').disabled      = false;
  $('btn-billing').disabled = false;
  $('btn-export-xlsx').disabled = document.body.classList.contains('meeting-mode');
  cancelAutoGenerate();
  checkBillingUpgrade();
  setStatus('Note ready. Review, edit, then post.', 'success');
  loadHistory();
});

socket.on('oscar_result', r => {
  const completed = (r.completed_sections || []).join(', ');
  const uncertain = r.attempted_section
    ? ` Check OSCAR's ${r.attempted_section.replace(/_/g, ' ')} entry before retrying; its save status may be uncertain.`
    : '';
  const message = r.success
    ? (r.message || 'Selected content saved to OSCAR.')
    : `OSCAR error${r.failed_at ? ` while ${r.failed_at}` : ''}: ${r.error}${completed ? ` Saved before failure: ${completed}.` : ''}${uncertain}`;
  setStatus(message, r.success ? 'success' : 'error');
  $('btn-oscar').disabled = !currentNote;
  $('oscar-review-save').disabled = false;
});
socket.on('billing_result', r => setStatus(r.success ? 'Billing submitted.' : 'Billing error: ' + r.error, r.success ? 'success' : 'error'));

// ── Status ────────────────────────────────────────────────────
function setStatus(msg, level) {
  const el = $('status-message');
  el.textContent = msg;
  el.className = 'status-msg' + (level ? ' status-' + level : '');
}

// ── Timer ─────────────────────────────────────────────────────
function startTimer() {
  clearInterval(timerInterval);
  timerSeconds = 0;
  $('prolonged-counselling').checked = false;
  updateProlongedCounsellingControl();
  timerInterval = setInterval(() => {
    timerSeconds++;
    const m = String(Math.floor(timerSeconds / 60)).padStart(2, '0');
    const s = String(timerSeconds % 60).padStart(2, '0');
    $('el-timer').textContent = m + ':' + s;
    if (timerSeconds >= 1200) $('el-timer').classList.add('amber');
    updateProlongedCounsellingControl();
  }, 1000);
}
function stopTimer() { clearInterval(timerInterval); }
function updateProlongedCounsellingControl() {
  const checkbox = $('prolonged-counselling');
  if ($('visit-type').value === 'counselling' && timerSeconds >= 20 * 60) {
    checkbox.checked = true;
  }
}
$('visit-type').addEventListener('change', updateProlongedCounsellingControl);
updateProlongedCounsellingControl();

// ── Phone call mode ──────────────────────────────────────────
function toggleCallMode() {
  isPhoneCall = !isPhoneCall;
  const btn = $('btn-call-mode');
  btn.textContent = isPhoneCall ? '📞 Phone call: ON' : '📞 Phone call: OFF';
  btn.classList.toggle('call-mode-active', isPhoneCall);
  if (isPhoneCall) {
    setStatus('Phone call mode ON — when recording starts, select your calling tab for patient audio.', 'info');
  } else {
    setStatus('Phone call mode OFF — mono recording with pause-based diarization.', 'info');
  }
}

/** Try to capture patient audio from a browser tab (getDisplayMedia). Returns a MediaStream or null. */
async function capturePatientAudio() {
  try {
    // Try video:false first (Chrome 107+, all Firefox)
    return await navigator.mediaDevices.getDisplayMedia({ audio: true, video: false });
  } catch (_) {}
  try {
    // Fallback: Chrome <107 requires video:true — request minimal resolution and drop tracks
    const s = await navigator.mediaDevices.getDisplayMedia({
      audio: true,
      video: { width: 1, height: 1, frameRate: 1 },
    });
    s.getVideoTracks().forEach(t => t.stop());
    return s;
  } catch (_) {}
  return null;
}

// ── Recording ────────────────────────────────────────────────
$('btn-record').addEventListener('click', startRecording);
$('btn-pause').addEventListener('click', togglePause);
$('btn-stop').addEventListener('click', stopRecording);
$('btn-cancel').addEventListener('click', cancelRecording);

function togglePause() {
  if (!isRecording) return;
  if (!isPaused) {
    mediaRecorder.pause();
    clearInterval(timerInterval);
    clearInterval(liveInterval);
    isPaused = true;
    $('btn-pause').textContent = '▶ Resume';
    $('btn-pause').classList.add('resuming');
    setStatus('Recording paused. Hit Resume to continue.', 'warn');
  } else {
    mediaRecorder.resume();
    // Restart timer from current count (don't reset timerSeconds)
    timerInterval = setInterval(() => {
      timerSeconds++;
      const m = String(Math.floor(timerSeconds / 60)).padStart(2, '0');
      const s = String(timerSeconds % 60).padStart(2, '0');
      $('el-timer').textContent = m + ':' + s;
      if (timerSeconds >= 1200) $('el-timer').classList.add('amber');
      updateProlongedCounsellingControl();
    }, 1000);
    liveInterval = setInterval(sendLiveChunk, 15000);
    isPaused = false;
    $('btn-pause').textContent = '❚❚ Pause';
    $('btn-pause').classList.remove('resuming');
    setStatus('Recording resumed.', 'success');
  }
}

async function cancelRecording() {
  if (!isRecording) return;
  cancelPending = true;
  isRecording = false;
  isPaused = false;
  clearInterval(liveInterval);
  stopTimer();
  if (mediaRecorder && mediaRecorder.state !== 'inactive') mediaRecorder.stop();
  audioStream.getTracks().forEach(t => t.stop());
  if (mergeCtx) { mergeCtx.close(); mergeCtx = null; }
  patientStream = null;
  audioChunks = [];
  cancelPending = false;
  $('btn-record').disabled = false;
  $('btn-record').classList.remove('active');
  $('btn-stop').disabled = true;
  $('btn-pause').classList.add('hidden');
  $('btn-pause').textContent = '❚❚ Pause';
  $('btn-pause').classList.remove('resuming');
  $('btn-cancel').classList.add('hidden');
  $('el-timer').textContent = '00:00';
  $('el-timer').classList.remove('amber');
  timerSeconds = 0;
  $('prolonged-counselling').checked = false;
  updateProlongedCounsellingControl();
  setStatus('Recording cancelled.', 'info');
}

// True from the first click on Start until recording is running (or has failed).
// The mic and tab pickers are async, so without this a double-click starts two recorders.
let startingRecording = false;

async function startRecording() {
  if (startingRecording || isRecording) return;
  startingRecording = true;
  $('btn-record').disabled = true;
  try {
    await beginRecording();
  } catch (e) {
    if (!isRecording) releaseStartedAudio();
    // Failed after the UI switched to recording but before the recorder ran: reset cleanly.
    else if (!mediaRecorder || mediaRecorder.state === 'inactive') await cancelRecording();
    setStatus('Could not start recording: ' + (e && e.message || e), 'error');
  } finally {
    startingRecording = false;
    if (!isRecording) $('btn-record').disabled = false;
  }
}

function releaseStartedAudio() {
  if (audioStream) audioStream.getTracks().forEach(t => t.stop());
  if (mergeCtx) { mergeCtx.close(); mergeCtx = null; }
  patientStream = null;
}

async function beginRecording() {
  try { audioStream = await navigator.mediaDevices.getUserMedia({ audio: true }); }
  catch (e) { setStatus('Microphone access denied.', 'error'); return; }

  ensureServiceDateTime();
  let recordingStream = audioStream;   // default: mic only (mono)
  phoneCallSucceeded = null;

  if (isPhoneCall) {
    setStatus('Select the calling tab to capture patient audio…', 'info');
    const displayStream = await capturePatientAudio();
    const patTrack = displayStream && displayStream.getAudioTracks()[0];
    if (patTrack) {
      // Merge mic → L channel, patient → R channel into a single stereo stream
      mergeCtx = new AudioContext();
      const merger = mergeCtx.createChannelMerger(2);
      mergeCtx.createMediaStreamSource(audioStream).connect(merger, 0, 0);    // mic → left
      mergeCtx.createMediaStreamSource(new MediaStream([patTrack])).connect(merger, 0, 1);  // patient → right
      const dest = mergeCtx.createMediaStreamDestination();
      merger.connect(dest);
      recordingStream = dest.stream;
      patientStream = new MediaStream([patTrack]);
      phoneCallSucceeded = true;
      setStatus('📞 Phone call mode active — capturing both channels (Dr=L, Pt=R).', 'success');
    } else {
      phoneCallSucceeded = false;
      patientStream = null;
      setStatus('Could not capture patient audio — recording mic only, no speaker labels.', 'warn');
    }
  }

  audioChunks = [];
  isRecording = true;
  isPaused = false;
  cancelPending = false;
  $('btn-record').disabled = true;
  $('btn-record').classList.add('active');
  $('btn-pause').classList.remove('hidden');
  $('btn-pause').textContent = '❚❚ Pause';
  $('btn-pause').classList.remove('resuming');
  $('btn-stop').disabled = false;
  $('btn-cancel').classList.remove('hidden');
  $('btn-generate').disabled = true;
  $('audio-player').classList.add('hidden');
  $('post-record-actions').classList.add('hidden');

  await fetch('/api/start-session', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      patient_name: $('patient-name').value,
      patient_dob:  $('patient-dob').value,
      health_card:  $('health-card').value,
      visit_type:   $('visit-type').value,
      service_date: $('service-date').value,
      service_time: $('service-time').value,
    }),
  });

  startTimer();
  startWaveform(audioStream, patientStream);   // Dr = webcam mic, Pt = tab audio
  clearInterval(liveInterval);
  liveInterval = setInterval(sendLiveChunk, 15000);

  mediaRecorder = new MediaRecorder(recordingStream, { mimeType: 'audio/webm' });
  mediaRecorder.ondataavailable = e => { if (e.data.size > 0 && !cancelPending) audioChunks.push(e.data); };
  mediaRecorder.start(1000);
}

async function sendLiveChunk() {
  if (!audioChunks.length) return;
  // Skip live preview in phone-call mode: stereo transcription runs two full
  // whisper passes per chunk and causes memory exhaustion over long sessions.
  if (phoneCallSucceeded === true) return;
  const blob = new Blob(audioChunks, { type: 'audio/webm' });
  // Safety cap: skip if accumulated audio exceeds ~20 MB to prevent MLX OOM.
  if (blob.size > 20 * 1024 * 1024) return;
  fetch('/api/transcribe-chunk', { method: 'POST', body: blob, headers: { 'Content-Type': 'audio/webm' } });
}

async function stopRecording() {
  if (!isRecording) return;
  isRecording = false;
  isPaused = false;
  clearInterval(liveInterval);
  stopTimer();
  if (mediaRecorder.state !== 'inactive') mediaRecorder.stop();
  audioStream.getTracks().forEach(t => t.stop());
  if (mergeCtx) { mergeCtx.close(); mergeCtx = null; }
  patientStream = null;
  $('btn-record').disabled = false;
  $('btn-generate').disabled = false;   // usable even if transcription fails

  const blob = new Blob(audioChunks, { type: 'audio/webm' });
  lastAudioBlob = blob;
  loadedAudioFilename = null;  // fresh recording — blob is authoritative
  $('audio-player').src = URL.createObjectURL(blob);
  $('audio-player').classList.remove('hidden');
  $('post-record-actions').style.display = 'flex';
  $('post-record-actions').classList.remove('hidden');

  setStatus('Processing audio…', 'info');
  const stopUrl = (isPhoneCall && phoneCallSucceeded === false)
    ? '/api/stop-recording?no_diarize=1'
    : '/api/stop-recording';
  await fetch(stopUrl, { method: 'POST', body: blob, headers: { 'Content-Type': 'audio/webm' } });
  if (typeof loadAudioList === 'function') loadAudioList();
}

$('btn-retranscribe').addEventListener('click', async () => {
  if (loadedAudioFilename) {
    // Server-side retranscribe (works after refresh / loaded from history)
    setStatus('Re-transcribing…', 'info');
    await fetch('/api/retranscribe', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ filename: loadedAudioFilename }),
    });
  } else if (lastAudioBlob) {
    setStatus('Re-transcribing…', 'info');
    await fetch('/api/stop-recording', { method: 'POST', body: lastAudioBlob, headers: { 'Content-Type': 'audio/webm' } });
  }
});
$('btn-regenerate').addEventListener('click', generateNote);

// ── Auto-generate countdown ───────────────────────────────────
function startAutoGenerate() {
  const bar = $('auto-generate-bar');
  bar.classList.remove('hidden');
  const fill = $('countdown-progress');
  fill.style.animation = 'none'; fill.offsetHeight;
  fill.style.animation = 'countdown-shrink 3s linear forwards';
  let n = 3;
  $('auto-generate-text').textContent = 'Generating in ' + n + 's…';
  const tick = setInterval(() => {
    n--;
    if (n > 0) $('auto-generate-text').textContent = 'Generating in ' + n + 's…';
    else clearInterval(tick);
  }, 1000);
  autoGenerateTimeout = setTimeout(() => {
    bar.classList.add('hidden');
    generateNote();
  }, 3000);
}
// ── Patient info import (clipboard / paste) ─────────────────
function _parsePatientText(raw) {
  // Normalize: strip markdown links [text](url) → text, collapse runs of whitespace
  const text = raw.trim()
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')   // [email](mailto:...) → email
    .replace(/\r/g, '');
  const lines = text.split('\n').map(l => l.trim()).filter(Boolean);
  // Also work on the full text as one line (WELL Health pastes as one blob)
  const flat = text.replace(/\n/g, ' ');
  const out = {};

  // Name + DOB: "First Last , 25 (12/4/2001)"
  const nal = flat.match(/^(.+?)\s*,\s*\d+\s*\((\d{1,2})\/(\d{1,2})\/(\d{4})\)/);
  if (nal) {
    out.name = nal[1].trim();
    // nal[2]=DD, nal[3]=MM, nal[4]=YYYY  →  YYYY-MM-DD
    out.dob  = `${nal[4]}-${nal[3].padStart(2,'0')}-${nal[2].padStart(2,'0')}`;
  } else {
    const nameOnly = (lines[0] || '').replace(/\s*,.*$/, '').trim();
    if (nameOnly && !/^[\d*@]/.test(nameOnly)) out.name = nameOnly;
    const dob = flat.match(/\((\d{1,2})\/(\d{1,2})\/(\d{4})\)/);
    if (dob) out.dob = `${dob[3]}-${dob[2].padStart(2,'0')}-${dob[1].padStart(2,'0')}`;
  }

  // Health card (BC: exactly 10 digits)
  const hc = flat.match(/Health\s*Card[:\s]+([0-9]{10})/i);
  if (hc) out.healthCard = hc[1];

  // Email — plain or extracted from markdown
  const em = flat.match(/[\w.+-]+@[\w-]+\.[\w.]+/);
  if (em) out.email = em[0];

  // Service date + time: "May 31, 2:05 PM" or "May 31, 2026, 2:05 PM"
  const dtMatch = flat.match(/\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(\d{1,2}),?\s*(?:\d{4},?\s*)?(\d{1,2}:\d{2}\s*[AP]M)/i);
  if (dtMatch) {
    const monthMap = {jan:0,feb:1,mar:2,apr:3,may:4,jun:5,jul:6,aug:7,sep:8,oct:9,nov:10,dec:11};
    const mo = monthMap[dtMatch[1].toLowerCase()];
    const dy = parseInt(dtMatch[2]);
    const yr = new Date().getFullYear();
    const d  = new Date(yr, mo, dy);
    out.serviceDate = `${yr}-${String(mo+1).padStart(2,'0')}-${String(dy).padStart(2,'0')}`;
    // Parse time to HH:MM 24h
    const tm = dtMatch[3].trim();
    const [hhmm, ampm] = tm.split(/\s+/);
    let [hh, mm] = hhmm.split(':').map(Number);
    if (ampm.toUpperCase() === 'PM' && hh !== 12) hh += 12;
    if (ampm.toUpperCase() === 'AM' && hh === 12) hh = 0;
    out.serviceTime = `${String(hh).padStart(2,'0')}:${String(mm).padStart(2,'0')}`;
  }

  // Visit type
  if      (/prolonged/i.test(flat))                            out.visitType = 'prolonged';
  else if (/counsel/i.test(flat))                              out.visitType = 'counselling';
  else if (/urgent|acute|emerg/i.test(flat))                   out.visitType = 'urgent';
  else if (/general|standard|routine|appointment/i.test(flat)) out.visitType = 'standard';

  return out;
}

function _applyPatientData(p) {
  if (p.name)        $('patient-name').value  = p.name;
  if (p.dob)         $('patient-dob').value   = p.dob;
  if (p.healthCard)  $('health-card').value   = p.healthCard;
  if (p.visitType)   $('visit-type').value    = p.visitType;
  if (p.email)       $('patient-email').value = p.email;
  if (p.serviceDate) $('service-date').value  = p.serviceDate;
  if (p.serviceTime) $('service-time').value  = p.serviceTime;
  const filled = [p.name && 'name', p.dob && 'DOB', p.healthCard && 'HC', p.email && 'email', p.serviceDate && 'date'].filter(Boolean);
  if (filled.length) setStatus('Imported: ' + filled.join(', ') + '.', 'success');
  else               setStatus('Nothing recognized — check format.', 'warn');
  fetch('/api/update-session', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      patient_name: $('patient-name').value,
      patient_dob:  $('patient-dob').value,
      health_card:  $('health-card').value,
      visit_type:   $('visit-type').value,
    }),
  }).catch(() => {});
}

async function importPatientFromClipboard() {
  try {
    const text = await navigator.clipboard.readText();
    if (!text.trim()) { setStatus('Clipboard is empty.', 'warn'); return; }
    const parsed = _parsePatientText(text);
    if (parsed.name || parsed.healthCard) {
      _applyPatientData(parsed);
    } else {
      $('pt-paste-area').value = text;
      $('pt-paste-box').classList.remove('hidden');
      setStatus('Could not auto-parse — review and click Apply.', 'warn');
    }
  } catch (_) {
    // Clipboard permission denied — show paste box
    $('pt-paste-area').value = '';
    $('pt-paste-box').classList.remove('hidden');
    $('pt-paste-area').focus();
    setStatus('Paste patient info into the box below.', 'info');
  }
}

function applyPatientPaste() {
  const text = $('pt-paste-area').value;
  if (!text.trim()) return;
  _applyPatientData(_parsePatientText(text));
  $('pt-paste-box').classList.add('hidden');
  $('pt-paste-area').value = '';
}

function cancelAutoGenerate() {
  if (autoGenerateTimeout) { clearTimeout(autoGenerateTimeout); autoGenerateTimeout = null; }
  $('auto-generate-bar').classList.add('hidden');
  $('countdown-progress').style.animation = 'none';
}


async function clearForNextPatient() {
  if (isRecording) return;   // safety: don't clear mid-recording
  cancelAutoGenerate();

  // Gather current patient info
  const patientInfo = {
    patient_name: $('patient-name').value.trim(),
    patient_dob:  $('patient-dob').value.trim(),
    health_card:  $('health-card').value.trim(),
    patient_email: $('patient-email').value.trim(),
    service_date: $('service-date').value.trim(),
    service_time: $('service-time').value.trim(),
    visit_type:   $('visit-type').value
  };
  // Only save if at least one field is filled
  const hasData = Object.values(patientInfo).some(v => v && v !== '' && v !== 'standard');
  if (hasData) {
    try {
      await fetch('/api/update-session', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(patientInfo),
      });
      setStatus('Patient info saved.', 'success');
    } catch (e) {
      setStatus('Failed to save patient info.', 'error');
    }
  }

  // Patient fields
  $('patient-name').value  = '';
  $('patient-dob').value   = '';
  $('health-card').value   = '';
  $('patient-email').value = '';
  $('service-date').value  = '';
  $('service-time').value  = '';
  // Patient-submitted info
  if ($('patient-submitted-info')) $('patient-submitted-info').value = '';
  $('call-context').value = ''; $('call-context-wrap').classList.add('hidden');
  // Transcript + note
  $('transcript').value = '';
  $('note-full').value  = '';
  // ICD9 chips
  $('icd9-chips').innerHTML = '';
  $('icd9-results').innerHTML = '';
  // Audio player
  $('audio-player').src = '';
  $('audio-player').classList.add('hidden');
  $('post-record-actions').classList.add('hidden');
  // Buttons (Generate stays usable: a note can be written without a transcript)
  $('btn-generate').disabled = false;
  $('btn-copy').disabled     = true;
  $('btn-oscar').disabled    = true;
  $('btn-rx').disabled       = true;
  if ($('btn-billing')) $('btn-billing').disabled = true;
  if ($('btn-export-xlsx')) $('btn-export-xlsx').disabled = true;
  // State
  currentNote         = null;
  lastAudioBlob       = null;
  loadedAudioFilename = null;
  $('el-timer').textContent = '00:00';
  $('el-timer').classList.remove('amber');
  timerSeconds = 0;
  $('prolonged-counselling').checked = false;
  updateProlongedCounsellingControl();
  setStatus('Ready for next patient.', 'info');
  $('patient-name').focus();
}

// ── Generate note ─────────────────────────────────────────────
$('btn-generate').addEventListener('click', () => { cancelAutoGenerate(); generateNote(); });

async function generateNote() {
  if (isGenerating) return;
  const transcript = $('transcript').value.trim();
  const patientSubmittedInfo = $('patient-submitted-info').value.trim();
  // No transcript is fine (transcription can fail): the note is written from the patient info box.
  const callContext = $('call-context').value.trim();
  if (!transcript && !patientSubmittedInfo && !callContext) {
    setStatus('Nothing to write from: add a transcript, or type what happened in the patient info box.', 'warn');
    return;
  }
  ensureServiceDateTime();
  isGenerating = true;
  $('btn-generate').disabled = true;
  $('btn-export-xlsx').disabled = true;
  $('btn-generate').textContent = '\u23F3 Generating...';
  $('note-full').value = '';
  setStatus('Sending to local AI\u2026', 'info');
  const res = await fetch('/api/generate-note', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      transcript,
      patient_submitted_info: patientSubmittedInfo,
      call_context: callContext,
      template_id:  $('template-select').value,
      socket_id:    socket.id,
      patient_name: $('patient-name').value.trim(),
      patient_dob:  $('patient-dob').value.trim(),
      health_card:  $('health-card').value.trim(),
      visit_type:   $('visit-type').value,
      service_date: $('service-date').value,
      service_time: $('service-time').value,
    }),
  });
  if (!res.ok) {
    isGenerating = false;
    $('btn-generate').disabled = false;
    $('btn-generate').textContent = '\u{1F4C4} Generate SOAP Note';
    setStatus('Server busy, try again.', 'warn');
  }
}

// ── Render note ───────────────────────────────────────────────
// Ensure common medical sub-headings always start on their own line
const _SUBHEADINGS = [
  'HPI','PMHx','FHx','SHx','ROS','Allergies','Allergy','Medications','Medication','Meds',
  'Vitals','Vital signs',
  'Physical examination','Physical Examination','Physical exam','Physical Exam',
  'HEENT','Cardiovascular','Respiratory','Abdomen','MSK','Musculoskeletal','Skin','Neuro','Neurological',
  'Neck','Chest','Lungs','Heart','Back','Extremities','Lymph nodes',
  'Investigations','Labs','Imaging','Bloodwork',
  'Referrals','Referral','Follow-up','Follow up','Followup',
  'Patient education','Return precautions','Sick note','DDx',
  'Mental status','Mental Status','Cognitive',
];
const _SUBHEAD_RE = new RegExp(
  '([^\\n])[ \\t]*((?:' + _SUBHEADINGS.map(s => s.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')).join('|') + '):)',
  'gi'
);
function _fixSubheadings(text) {
  // Run twice in case two adjacent subheadings need fixing after first pass
  return text.replace(_SUBHEAD_RE, '$1\n$2').replace(_SUBHEAD_RE, '$1\n$2');
}

function renderNote(note) {
  // Freeform (meeting / non-medical) note: dump full_text and hide ICD-9 chips.
  if (note && note.note_format === 'freeform') {
    $('note-full').value = (note.full_text || note.raw || '').trim();
    $('icd9-chips').innerHTML = '';
    return;
  }
  let text = '';
  // Helper to bullet each line of content
  if (note.subjective) text += 'S:\n' + note.subjective + '\n\n';
  if (note.objective)  text += 'O:\n' + note.objective  + '\n\n';
  for (const [key, content] of Object.entries(note.extra_sections || {})) {
    const label = key.replace(/_/g, ' ').toUpperCase();
    text += label + ':\n' + content + '\n\n';
  }
  if (note.assessment) text += 'A:\n' + note.assessment + '\n\n';
  if (note.plan)       text += 'P:\n' + note.plan;
  $('note-full').value = _fixSubheadings(text.trim());

  // ICD9 chips
  const chips = $('icd9-chips');
  chips.innerHTML = '';
  if (note.icd9_codes && note.icd9_codes.length) {
    note.icd9_codes.forEach(code => {
      const span = document.createElement('span');
      span.className = 'icd9-chip';
      span.dataset.code = code;
      span.textContent = code;
      chips.appendChild(span);
    });
  }
}

function getSelectedIcd9Codes() {
  return Array.from($('icd9-chips').querySelectorAll('.icd9-chip'))
    .map(chip => chip.dataset.code || chip.textContent.trim())
    .filter(Boolean);
}

// ── Copy ──────────────────────────────────────────────────────
$('btn-copy').addEventListener('click', () => {
  navigator.clipboard.writeText($('note-full').value)
    .then(() => setStatus('Copied to clipboard.', 'success'));
});

// ── OSCAR ─────────────────────────────────────────────────────
$('btn-oscar').addEventListener('click', async () => {
  if (!currentNote) return;
  const patientName = $('patient-name').value.trim();
  const patientDob = $('patient-dob').value;
  if (!patientName) {
    $('patient-name').focus();
    setStatus('Enter the patient name in the top patient bar before preparing OSCAR entries.', 'error');
    return;
  }
  if (!patientDob) {
    $('patient-dob').focus();
    setStatus('Enter the patient date of birth in the top patient bar before preparing OSCAR entries.', 'error');
    return;
  }
  currentNote.full_text = $('note-full').value;
  setStatus('Preparing OSCAR entries for review…', 'info');
  try {
    const response = await fetch('/api/oscar-drafts', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ soap_note: currentNote }),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'Could not prepare OSCAR entries.');

    const fields = [
      ['encounter_note', 'oscar-draft-encounter', 'oscar-save-encounter'],
      ['social_history', 'oscar-draft-social', 'oscar-save-social'],
      ['medical_history', 'oscar-draft-medical', 'oscar-save-medical'],
      ['ongoing_concerns', 'oscar-draft-concerns', 'oscar-save-concerns'],
      ['reminders', 'oscar-draft-reminders', 'oscar-save-reminders'],
    ];
    for (const [key, textareaId, checkboxId] of fields) {
      const content = result.drafts[key] || '';
      $(textareaId).value = content;
      $(checkboxId).checked = Boolean(content.trim());
    }
    const healthCard = $('health-card').value.trim();
    $('oscar-review-identity').textContent = `${patientName} · DOB ${patientDob}${healthCard ? ` · HIN ${healthCard}` : ''}`;
    $('oscar-review-modal').classList.remove('hidden');
  } catch (error) {
    setStatus(`OSCAR draft error: ${error.message}`, 'error');
  }
});
$('oscar-review-close').addEventListener('click', () => $('oscar-review-modal').classList.add('hidden'));
$('oscar-review-cancel').addEventListener('click', () => $('oscar-review-modal').classList.add('hidden'));
$('oscar-review-save').addEventListener('click', async () => {
  const encounterNote = $('oscar-draft-encounter').value.trim();
  if (!$('oscar-save-encounter').checked || !encounterNote) {
    setStatus('Select a non-empty encounter note to save.', 'error');
    return;
  }
  const longitudinalSections = {};
  const sectionFields = [
    ['social_history', 'oscar-save-social', 'oscar-draft-social'],
    ['medical_history', 'oscar-save-medical', 'oscar-draft-medical'],
    ['ongoing_concerns', 'oscar-save-concerns', 'oscar-draft-concerns'],
    ['reminders', 'oscar-save-reminders', 'oscar-draft-reminders'],
  ];
  for (const [key, checkboxId, textareaId] of sectionFields) {
    const value = $(textareaId).value.trim();
    if ($(checkboxId).checked && value) longitudinalSections[key] = value;
  }

  const saveButton = $('oscar-review-save');
  saveButton.disabled = true;
  $('btn-oscar').disabled = true;
  setStatus('Saving selected entries to OSCAR…', 'info');
  try {
    const response = await fetch('/api/post-to-oscar', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        soap_note: encounterNote,
        longitudinal_sections: longitudinalSections,
        patient_name: $('patient-name').value.trim(),
        patient_dob: $('patient-dob').value,
        patient_health_card: $('health-card').value.trim(),
      }),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'Could not start OSCAR save.');
    $('oscar-review-modal').classList.add('hidden');
  } catch (error) {
    saveButton.disabled = false;
    $('btn-oscar').disabled = false;
    setStatus(`OSCAR save error: ${error.message}`, 'error');
  }
});

// ── Billing ───────────────────────────────────────────────────
$('btn-billing').addEventListener('click', submitBilling);
if ($('btn-export-xlsx')) $('btn-export-xlsx').addEventListener('click', exportBillingRow);
async function submitBilling() {
  if (!currentNote) return;
  if ($('prolonged-counselling').checked && $('visit-type').value !== 'counselling') {
    setStatus('Select Counselling visit type to use prolonged counselling billing.', 'warn');
    return;
  }
  await fetch('/api/submit-billing', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      soap_note:    currentNote,
      patient_name: $('patient-name').value,
      patient_dob:  $('patient-dob').value,
      health_card:  $('health-card').value,
      visit_type:   $('visit-type').value,
      service_date: $('service-date').value,
      service_time: $('service-time').value,
      duration_seconds: timerSeconds,
      prolonged_counselling: $('prolonged-counselling').checked,
    }),
  });
}
async function exportBillingRow() {
  if (!currentNote || document.body.classList.contains('meeting-mode')) return;
  if ($('prolonged-counselling').checked && $('visit-type').value !== 'counselling') {
    setStatus('Select Counselling visit type to use prolonged counselling billing.', 'warn');
    return;
  }
  const button = $('btn-export-xlsx');
  button.disabled = true;
  try {
    const response = await fetch('/api/export-billing', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        soap_note: currentNote,
        icd9_codes: getSelectedIcd9Codes(),
        patient_name: $('patient-name').value.trim(),
        patient_dob: $('patient-dob').value,
        health_card: $('health-card').value.trim(),
        visit_type: $('visit-type').value,
        service_date: $('service-date').value,
        service_time: $('service-time').value,
        duration_seconds: timerSeconds,
        prolonged_counselling: $('prolonged-counselling').checked,
      }),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'Could not append the billing row.');
    const timeMessage = result.time_adjusted
      ? ` Scheduled ${result.start_time}–${result.end_time} to avoid overlap.`
      : ` ${result.start_time}–${result.end_time}.`;
    setStatus(
      `Billing row added (row ${result.row}, item ${result.billing_item}, ${result.workbook}).${timeMessage}`,
      'success'
    );
  } catch (error) {
    setStatus(`Billing export failed: ${error.message}`, 'error');
  } finally {
    button.disabled = !currentNote || document.body.classList.contains('meeting-mode');
  }
}
function checkBillingUpgrade() {
  if (document.body.classList.contains('meeting-mode')) return;
  const words = $('note-full').value.split(/\s+/).filter(Boolean).length;
  if (timerSeconds > 1200 || words > 400) $('billing-upgrade-bar').classList.remove('hidden');
}

// ── Billing workbook editor ──────────────────────────────────
let xlsxEditorModifiedNs = null;
let xlsxEditorOriginal = [];
let xlsxEditorRows = [];
let xlsxEditorFileId = '';
let xlsxEditorSheetName = '';
let xlsxEditorDeletedRows = new Set();
let xlsxEditorOrderChanged = false;

function hasPendingWorkbookChanges() {
  return xlsxEditorOrderChanged || xlsxEditorDeletedRows.size > 0 || xlsxEditorRows.some(row =>
    row.sourceRow === null || row.values.some((value, column) =>
      String(value ?? '') !== String(xlsxEditorOriginal[row.sourceRow - 1][column] ?? '')
    )
  );
}

function collectWorkbookChanges() {
  const changes = [];
  const newRows = [];
  const rowOrder = [];
  for (const row of xlsxEditorRows) {
    if (row.sourceRow === 1) continue;
    if (row.sourceRow === null) {
      rowOrder.push(`new:${newRows.length}`);
      newRows.push(row.values);
      continue;
    }
    rowOrder.push(`row:${row.sourceRow}`);
    row.values.forEach((value, column) => {
      if (String(value ?? '') !== String(xlsxEditorOriginal[row.sourceRow - 1][column] ?? '')) {
        changes.push({ row: row.sourceRow, column: column + 1, value: String(value ?? '') });
      }
    });
  }
  return {
    changes,
    new_rows: newRows,
    delete_rows: Array.from(xlsxEditorDeletedRows),
    row_order: xlsxEditorOrderChanged ? rowOrder : null,
  };
}

$('btn-edit-xlsx').addEventListener('click', openWorkbookEditor);
$('xlsx-editor-close').addEventListener('click', closeWorkbookEditor);
$('xlsx-editor-modal').addEventListener('click', event => {
  if (event.target === $('xlsx-editor-modal')) closeWorkbookEditor();
});
$('xlsx-file-select').addEventListener('change', () => {
  if (hasPendingWorkbookChanges() && !confirm('Discard unsaved workbook edits and open another file?')) {
    $('xlsx-file-select').value = xlsxEditorFileId;
    return;
  }
  xlsxEditorDeletedRows.clear();
  $('xlsx-sheet-select').replaceChildren();
  loadWorkbookWorksheet();
});
$('xlsx-sheet-select').addEventListener('change', () => {
  if (hasPendingWorkbookChanges() && !confirm('Discard unsaved workbook edits and open another worksheet?')) {
    $('xlsx-sheet-select').value = xlsxEditorSheetName;
    return;
  }
  xlsxEditorDeletedRows.clear();
  loadWorkbookWorksheet();
});
$('xlsx-reload').addEventListener('click', () => {
  if (hasPendingWorkbookChanges() && !confirm('Discard unsaved workbook edits and reload?')) return;
  xlsxEditorDeletedRows.clear();
  loadWorkbookWorksheet();
});
$('xlsx-save').addEventListener('click', saveWorkbookEdits);
$('xlsx-add-row').addEventListener('click', addWorkbookRow);
$('xlsx-sort-date').addEventListener('click', sortWorkbookRowsByDate);

async function openWorkbookEditor() {
  if (hasPendingWorkbookChanges() && !confirm('Discard unsaved workbook edits and reopen the editor?')) return;
  $('xlsx-editor-modal').classList.remove('hidden');
  $('xlsx-editor-status').textContent = 'Loading workbooks…';
  $('xlsx-grid').replaceChildren();
  $('xlsx-save').disabled = true;
  $('xlsx-sort-date').disabled = true;
  try {
    const response = await fetch('/api/xlsx/workbooks');
    const workbooks = await response.json();
    if (!response.ok) throw new Error(workbooks.error || 'Could not list workbooks.');
    const picker = $('xlsx-file-select');
    picker.replaceChildren();
    for (const workbook of workbooks) {
      const option = document.createElement('option');
      option.value = workbook.id;
      option.textContent = `${workbook.id} (${workbook.sheets.map(sheet => sheet.name).join(', ')})`;
      picker.appendChild(option);
    }
    if (!workbooks.length) {
      $('xlsx-editor-status').textContent = 'No .xlsx workbooks found in the current export or archive folders.';
      $('xlsx-sheet-select').replaceChildren();
      return;
    }
    picker.value = workbooks[0].id;
    await loadWorkbookWorksheet();
  } catch (error) {
    $('xlsx-editor-status').textContent = `Could not load workbooks: ${error.message}`;
  }
}

function closeWorkbookEditor() {
  if (hasPendingWorkbookChanges() && !confirm('Discard unsaved workbook edits?')) return;
  $('xlsx-editor-modal').classList.add('hidden');
  xlsxEditorDeletedRows.clear();
  xlsxEditorOrderChanged = false;
  xlsxEditorRows = xlsxEditorOriginal.slice(1).map((values, index) => ({
    values: [...values],
    sourceRow: index + 2,
  }));
}

async function loadWorkbookWorksheet() {
  const file = $('xlsx-file-select').value;
  if (!file) return;
  const selectedSheet = $('xlsx-sheet-select').value;
  xlsxEditorOriginal = [];
  xlsxEditorRows = [];
  xlsxEditorDeletedRows.clear();
  xlsxEditorOrderChanged = false;
  $('xlsx-grid').replaceChildren();
  $('xlsx-editor-status').textContent = 'Loading worksheet…';
  $('xlsx-save').disabled = true;
  $('xlsx-sort-date').disabled = true;
  try {
    const query = new URLSearchParams({ file });
    if (selectedSheet) query.set('sheet', selectedSheet);
    const response = await fetch('/api/xlsx/workbook?' + query.toString());
    const workbook = await response.json();
    if (!response.ok) throw new Error(workbook.error || 'Could not load worksheet.');
    xlsxEditorModifiedNs = workbook.modified_ns;
    xlsxEditorFileId = workbook.file;
    xlsxEditorSheetName = workbook.sheet;
    xlsxEditorOriginal = workbook.rows || [];
    xlsxEditorRows = xlsxEditorOriginal.slice(1).map((values, index) => ({
      values: [...values],
      sourceRow: index + 2,
    }));
    xlsxEditorDeletedRows.clear();

    const sheetPicker = $('xlsx-sheet-select');
    const currentSheet = sheetPicker.value;
    sheetPicker.replaceChildren();
    for (const name of workbook.sheets) {
      const option = document.createElement('option');
      option.value = name;
      option.textContent = name;
      sheetPicker.appendChild(option);
    }
    sheetPicker.value = currentSheet && workbook.sheets.includes(currentSheet)
      ? currentSheet : workbook.sheet;

    renderWorkbookGrid();
    const colCount = Math.max(0, ...xlsxEditorOriginal.map(row => row.length));
    $('xlsx-editor-status').textContent =
      `${workbook.name} · ${workbook.sheet} · ${xlsxEditorRows.length} data rows × ${colCount} columns`;
  } catch (error) {
    $('xlsx-editor-status').textContent = `Could not load worksheet: ${error.message}`;
    $('xlsx-grid').replaceChildren();
  }
}

function renderWorkbookGrid() {
  const table = $('xlsx-grid');
  table.replaceChildren();
  const sortColumns = findWorkbookSortColumns();
  $('xlsx-sort-date').disabled = sortColumns.date < 0 && sortColumns.time < 0;
  if (!xlsxEditorOriginal.length) {
    $('xlsx-editor-status').textContent = 'This worksheet is empty.';
    return;
  }
  const columnCount = Math.max(...xlsxEditorOriginal.map(row => row.length));
  const head = document.createElement('thead');
  const headRow = document.createElement('tr');
  const rowHeading = document.createElement('th');
  rowHeading.textContent = 'Row';
  headRow.appendChild(rowHeading);
  for (let column = 0; column < columnCount; column++) {
    const cell = document.createElement('th');
    cell.textContent = String(xlsxEditorOriginal[0]?.[column] ?? `Column ${column + 1}`);
    cell.style.position = 'sticky';
    const resizeHandle = document.createElement('span');
    resizeHandle.className = 'xlsx-col-resize';
    resizeHandle.setAttribute('role', 'separator');
    resizeHandle.setAttribute('aria-label', `Resize ${cell.textContent} column`);
    resizeHandle.addEventListener('pointerdown', event => startWorkbookColumnResize(event, column));
    cell.appendChild(resizeHandle);
    headRow.appendChild(cell);
  }
  head.appendChild(headRow);
  table.appendChild(head);

  const body = document.createElement('tbody');
  xlsxEditorRows.forEach((row, rowIndex) => {
    const tableRow = document.createElement('tr');
    const number = document.createElement('th');
    number.scope = 'row';
    const displayRow = row.sourceRow === null ? 'new' : String(rowIndex + 1);
    number.textContent = displayRow;
    const deleteButton = document.createElement('button');
    deleteButton.type = 'button';
    deleteButton.className = 'xlsx-delete-row';
    deleteButton.textContent = '×';
    deleteButton.title = `Delete row ${displayRow}`;
    deleteButton.setAttribute('aria-label', `Delete row ${displayRow}`);
    deleteButton.addEventListener('click', () => deleteWorkbookRow(rowIndex));
    number.appendChild(deleteButton);
    tableRow.appendChild(number);
    for (let column = 0; column < columnCount; column++) {
      const cell = document.createElement('td');
      const input = document.createElement('input');
      input.type = 'text';
      input.value = String(row.values[column] ?? '');
      input.setAttribute('aria-label', `Row ${rowIndex + 1}, column ${column + 1}`);
      if (row.sourceRow !== null
        && input.value !== String(xlsxEditorOriginal[row.sourceRow - 1][column] ?? '')) {
        cell.classList.add('xlsx-cell-dirty');
      }
      input.addEventListener('input', () => {
        row.values[column] = input.value;
        const changed = row.sourceRow === null
          || input.value !== String(xlsxEditorOriginal[row.sourceRow - 1][column] ?? '');
        cell.classList.toggle('xlsx-cell-dirty', changed);
        updateWorkbookPendingStatus();
      });
      cell.appendChild(input);
      tableRow.appendChild(cell);
    }
    body.appendChild(tableRow);
  });
  table.appendChild(body);
  sizeWorkbookColumns(columnCount);
  const addedRows = xlsxEditorRows.filter(row => row.sourceRow === null).length;
  $('xlsx-editor-status').textContent =
    `${xlsxEditorRows.length} data rows × ${columnCount} columns · ${addedRows} new, ${xlsxEditorDeletedRows.size} deleted`;
}

function updateWorkbookPendingStatus() {
  const saveButton = $('xlsx-save');
  const pending = hasPendingWorkbookChanges();
  saveButton.disabled = !pending;
  if (pending) $('xlsx-editor-status').textContent = 'Unsaved workbook changes';
}

function findWorkbookSortColumns() {
  const headers = xlsxEditorOriginal[0] || [];
  const dateHeaders = new Set([
    'date',
    'date_of_service',
    'date_of_visit',
    'service_date',
    'visit_date',
  ]);
  const timeHeaders = new Set(['start_time', 'service_time', 'time']);
  const normalizedHeaders = headers.map(header =>
    String(header ?? '').trim().toLowerCase().replace(/[\s-]+/g, '_')
  );
  return {
    date: normalizedHeaders.findIndex(header => dateHeaders.has(header)),
    time: normalizedHeaders.findIndex(header => timeHeaders.has(header)),
  };
}

function workbookDateSortValue(value) {
  const text = String(value ?? '').trim();
  let match = text.match(/^(\d{4})-(\d{1,2})-(\d{1,2})/);
  if (!match) match = text.match(/^(\d{4})(\d{2})(\d{2})$/);
  if (match) {
    const [, yearText, monthText, dayText] = match;
    const year = Number(yearText);
    const month = Number(monthText);
    const day = Number(dayText);
    const timestamp = Date.UTC(year, month - 1, day);
    const date = new Date(timestamp);
    if (date.getUTCFullYear() === year && date.getUTCMonth() === month - 1
      && date.getUTCDate() === day) return timestamp;
    return null;
  }
  match = text.match(/^(\d{1,2})\/(\d{1,2})\/(\d{4})$/);
  if (!match) return null;
  const [, monthText, dayText, yearText] = match;
  const year = Number(yearText);
  const month = Number(monthText);
  const day = Number(dayText);
  const timestamp = Date.UTC(year, month - 1, day);
  const date = new Date(timestamp);
  return date.getUTCFullYear() === year && date.getUTCMonth() === month - 1
    && date.getUTCDate() === day ? timestamp : null;
}

function workbookTimeSortValue(value) {
  const text = String(value ?? '').trim();
  let match = text.match(/^(\d{1,2}):(\d{2})(?::(\d{2}))?$/);
  if (!match) match = text.match(/^(\d{3,4})$/);
  if (!match) return null;
  let hours;
  let minutes;
  let seconds = 0;
  if (match[3] !== undefined || text.includes(':')) {
    hours = Number(match[1]);
    minutes = Number(match[2]);
    seconds = Number(match[3] || 0);
  } else {
    const digits = match[1].padStart(4, '0');
    hours = Number(digits.slice(0, 2));
    minutes = Number(digits.slice(2));
  }
  if (hours > 23 || minutes > 59 || seconds > 59) return null;
  return hours * 3600 + minutes * 60 + seconds;
}

function sortWorkbookRowsByDate() {
  const { date: dateColumn, time: timeColumn } = findWorkbookSortColumns();
  if (dateColumn < 0 && timeColumn < 0) {
    $('xlsx-editor-status').textContent = 'No date or start time column found in this worksheet.';
    return;
  }
  const before = [...xlsxEditorRows];
  xlsxEditorRows = xlsxEditorRows
    .map((row, index) => ({
      row,
      index,
      date: dateColumn < 0 ? 0 : workbookDateSortValue(row.values[dateColumn]),
      time: timeColumn < 0 ? null : workbookTimeSortValue(row.values[timeColumn]),
    }))
    .sort((left, right) => {
      if (left.date === null && right.date !== null) return 1;
      if (left.date !== null && right.date === null) return -1;
      const byDate = (left.date ?? 0) - (right.date ?? 0);
      if (byDate) return byDate;
      if (left.time === null && right.time !== null) return 1;
      if (left.time !== null && right.time === null) return -1;
      return (left.time ?? 0) - (right.time ?? 0) || left.index - right.index;
    })
    .map(item => item.row);
  if (before.some((row, index) => row !== xlsxEditorRows[index])) {
    xlsxEditorOrderChanged = true;
  }
  renderWorkbookGrid();
  updateWorkbookPendingStatus();
}

function deleteWorkbookRow(rowIndex) {
  const row = xlsxEditorRows[rowIndex];
  if (!row || row.sourceRow === 1) return;
  const rowLabel = row.sourceRow === null ? 'new row' : `row ${row.sourceRow}`;
  if (!confirm(`Delete ${rowLabel}? This takes effect when you save.`)) return;
  if (row.sourceRow !== null) xlsxEditorDeletedRows.add(row.sourceRow);
  xlsxEditorRows.splice(rowIndex, 1);
  renderWorkbookGrid();
  updateWorkbookPendingStatus();
}

function sizeWorkbookColumns(columnCount) {
  const table = $('xlsx-grid');
  const oldColGroup = table.querySelector('colgroup');
  if (oldColGroup) oldColGroup.remove();
  const colGroup = document.createElement('colgroup');
  const rowNumberCol = document.createElement('col');
  rowNumberCol.style.width = '42px';
  colGroup.appendChild(rowNumberCol);
  const available = Math.max(100, $('xlsx-grid-wrap').clientWidth - 44);
  const width = available / Math.max(columnCount, 1);
  for (let column = 0; column < columnCount; column++) {
    const col = document.createElement('col');
    col.style.width = `${width}px`;
    colGroup.appendChild(col);
  }
  table.prepend(colGroup);
}

function startWorkbookColumnResize(event, columnIndex) {
  event.preventDefault();
  const table = $('xlsx-grid');
  const cols = table.querySelectorAll('colgroup col');
  const col = cols[columnIndex + 1];
  const nextCol = cols[columnIndex + 2];
  if (!col || !nextCol) return;
  const startX = event.clientX;
  const initialWidth = col.getBoundingClientRect().width;
  const nextWidth = nextCol.getBoundingClientRect().width;
  const handle = event.currentTarget;
  handle.classList.add('resizing');
  handle.setPointerCapture(event.pointerId);
  const move = pointerEvent => {
    const delta = pointerEvent.clientX - startX;
    const boundedDelta = Math.max(48 - initialWidth, Math.min(nextWidth - 48, delta));
    col.style.width = `${initialWidth + boundedDelta}px`;
    nextCol.style.width = `${nextWidth - boundedDelta}px`;
  };
  const stop = () => {
    handle.classList.remove('resizing');
    handle.removeEventListener('pointermove', move);
    handle.removeEventListener('pointerup', stop);
    handle.removeEventListener('pointercancel', stop);
  };
  handle.addEventListener('pointermove', move);
  handle.addEventListener('pointerup', stop);
  handle.addEventListener('pointercancel', stop);
}

function addWorkbookRow() {
  const columnCount = Math.max(0, ...xlsxEditorOriginal.map(row => row.length));
  if (!columnCount) return;
  xlsxEditorRows.push({ values: Array(columnCount).fill(''), sourceRow: null });
  renderWorkbookGrid();
  updateWorkbookPendingStatus();
  const inputs = $('xlsx-grid').querySelectorAll('tbody tr:last-child input');
  if (inputs.length) inputs[0].focus();
}

async function saveWorkbookEdits() {
  if (!hasPendingWorkbookChanges()) return;
  const workbookChanges = collectWorkbookChanges();
  const saveButton = $('xlsx-save');
  saveButton.disabled = true;
  $('xlsx-editor-status').textContent = 'Saving workbook…';
  try {
    const response = await fetch('/api/xlsx/workbook', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        file: $('xlsx-file-select').value,
        sheet: $('xlsx-sheet-select').value,
        modified_ns: xlsxEditorModifiedNs,
        changes: workbookChanges.changes,
        new_rows: workbookChanges.new_rows,
        delete_rows: workbookChanges.delete_rows,
        row_order: workbookChanges.row_order,
      }),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'Could not save workbook.');
    xlsxEditorDeletedRows.clear();
    $('xlsx-editor-status').textContent = 'Saved. Reloading worksheet…';
    await loadWorkbookWorksheet();
  } catch (error) {
    $('xlsx-editor-status').textContent = `Save failed: ${error.message}`;
    saveButton.disabled = !hasPendingWorkbookChanges();
  }
}

// ── Pills ─────────────────────────────────────────────────────
async function updatePills() {
  try {
    const data = await fetch('/api/health').then(r => r.json());
    $('pill-whisper').className = 'pill ' + (data.whisper === 'ready' ? 'pill-on' : 'pill-off');
    $('pill-ollama').className  = 'pill ' + (data.ollama  === 'ok'    ? 'pill-on' : 'pill-off');
    $('pill-oscar').className   = 'pill pill-off';
    $('pill-model-name').textContent = (data.current_model || 'Ollama').replace(':latest','');
    const better = data.recommended_model && data.recommended_model !== data.current_model;
    $('pill-model-badge').classList.toggle('hidden', !better);
    if (data.available_gb !== null) $('ram-note').textContent = 'RAM free: ' + data.available_gb + ' GB | Recommended: ' + data.recommended_model;
    const list = $('model-list');
    list.innerHTML = '';
    (data.available_models || []).forEach(name => {
      const btn = document.createElement('button');
      btn.className = 'model-btn' + (name === data.current_model ? ' active' : '');
      btn.textContent = name;
      btn.onclick = () => selectModel(name);
      list.appendChild(btn);
    });
  } catch(_) {}
}
function toggleModelPopover() { $('model-popover').classList.toggle('hidden'); }
document.addEventListener('click', e => { if (!e.target.closest('.model-wrap')) $('model-popover').classList.add('hidden'); });
async function selectModel(name) {
  $('model-popover').classList.add('hidden');
  setStatus('Switching to ' + name + '…', 'info');
  await fetch('/api/set-model', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ model: name }) });
  await updatePills();
  setStatus('Model set to ' + name + '. Warming up…', 'success');
}

// ── Waveform ──────────────────────────────────────────────────
function startWaveform(stream, ptStream) {
  const ac = new AudioContext();
  const source = ac.createMediaStreamSource(stream);
  analyser = ac.createAnalyser(); analyser.fftSize = 256;
  source.connect(analyser);
  if (ptStream) {
    analyserPt = ac.createAnalyser(); analyserPt.fftSize = 256;
    ac.createMediaStreamSource(ptStream).connect(analyserPt);
  } else {
    analyserPt = null;
  }
  drawWave();
}
function drawOneWave(canvas, node, color) {
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  ctx.fillStyle = '#1a1d29';
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  if (!node) {
    // no signal — draw flat line
    ctx.strokeStyle = '#333648';
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.moveTo(0, canvas.height / 2);
    ctx.lineTo(canvas.width, canvas.height / 2);
    ctx.stroke();
    return;
  }
  const data = new Uint8Array(node.frequencyBinCount);
  node.getByteTimeDomainData(data);
  ctx.lineWidth = 1.5; ctx.strokeStyle = color;
  ctx.beginPath();
  const slice = canvas.width / data.length;
  let x = 0;
  data.forEach((v, i) => {
    const y = (v / 128) * (canvas.height / 2);
    i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
    x += slice;
  });
  ctx.stroke();
}
function drawWave() {
  animFrame = requestAnimationFrame(drawWave);
  drawOneWave($('waveform'),    analyser,   '#4a7df5');  // Dr — blue
  drawOneWave($('waveform-pt'), analyserPt, '#3ecf8e');  // Pt — green
}

// ── Templates ─────────────────────────────────────────────────
let _templateCache = [];
async function loadTemplates() {
  const list = await fetch('/api/templates').then(r => r.json());
  _templateCache = list;
  const sel = $('template-select');
  sel.innerHTML = '';
  list.forEach(t => {
    const opt = document.createElement('option');
    opt.value = t.id; opt.textContent = t.name;
    if (t.category) opt.dataset.category = t.category;
    sel.appendChild(opt);
  });
  const saved = localStorage.getItem('defaultTemplate');
  if (saved && [...sel.options].some(o => o.value === saved)) sel.value = saved;
  renderTemplateList(list);
  applyTemplateMode();
}
function _currentTemplate() {
  const id = $('template-select').value;
  return _templateCache.find(t => t.id === id) || null;
}
function applyTemplateMode() {
  const t = _currentTemplate();
  const isMeeting = !!(t && t.category === 'meeting');
  document.body.classList.toggle('meeting-mode', isMeeting);
  // Relabel & re-placeholder the primary subject field
  const nameInput = $('patient-name');
  if (isMeeting) {
    nameInput.placeholder = 'Meeting title / subject';
    nameInput.title = 'Meeting title or subject';
  } else {
    nameInput.placeholder = 'Patient name';
    nameInput.title = '';
  }
  // Hide medical-only inputs in meeting mode
  ['patient-dob', 'health-card', 'patient-email', 'visit-type'].forEach(id => {
    const el = $(id); if (el) el.classList.toggle('hidden', isMeeting);
  });
  // Disable EMR / billing actions in meeting mode (no clinical context)
  const oscar = $('btn-oscar'); if (oscar) oscar.classList.toggle('hidden', isMeeting);
  const bill  = $('btn-billing'); if (bill)  bill.classList.toggle('hidden', isMeeting);
  const exportXlsx = $('btn-export-xlsx'); if (exportXlsx) exportXlsx.classList.toggle('hidden', isMeeting);
  // Update note-area placeholder
  const note = $('note-full');
  if (note) note.placeholder = isMeeting
    ? 'Meeting notes will stream here as the AI generates them…\n\nPaste a transcript on the left and click Generate, or record the meeting.'
    : 'SOAP note will stream here as the AI generates it…\n\nPaste a transcript on the left and click Generate, or record a consultation.';
  // Update generate button label
  const gen = $('btn-generate');
  if (gen && !isGenerating) gen.textContent = isMeeting ? '📝 Generate Meeting Notes' : '📄 Generate SOAP Note';
}
$('template-select').addEventListener('change', () => {
  localStorage.setItem('defaultTemplate', $('template-select').value);
  applyTemplateMode();
});
function renderTemplateList(list) {
  const tl = $('template-list'); tl.innerHTML = '';
  list.forEach(t => {
    const row = document.createElement('div'); row.className = 'tpl-row';
    row.innerHTML = '<span class="tpl-name">' + t.name + '</span>'
      + '<span class="tpl-desc">' + (t.description || '') + '</span>'
      + (t.is_builtin
        ? '<span class="tpl-tag">built-in</span>'
        : '<button class="btn-danger" onclick="deleteTemplate(\'' + t.id + '\')">Delete</button>');
    tl.appendChild(row);
  });
}
function openTemplateModal()  { $('template-modal').classList.remove('hidden'); loadTemplates(); }
function closeTemplateModal(e) { if (!e || e.target === $('template-modal') || !e.target.closest('.modal-box')) $('template-modal').classList.add('hidden'); }
async function saveCustomTemplate() {
  const id = $('tpl-id').value.trim().replace(/\s+/g,'_');
  const name = $('tpl-name').value.trim();
  if (!id || !name) { setStatus('Template id and name required.', 'warn'); return; }
  const r = await fetch('/api/templates', { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ id, name, description: $('tpl-desc').value, system_prompt_extra: $('tpl-extra').value, output_format: $('tpl-format').value }) });
  if (r.ok) { setStatus('Template saved.', 'success'); loadTemplates(); }
  else { const e = await r.json(); setStatus(e.error || 'Save failed.', 'error'); }
}
async function deleteTemplate(id) {
  if (!confirm('Delete this template?')) return;
  await fetch('/api/templates/' + id, { method: 'DELETE' });
  loadTemplates();
}

// ── Enable Generate from paste/type ──────────────────────────
$('transcript').addEventListener('input', () => {
  if (!isRecording && !isGenerating) $('btn-generate').disabled = false;
});

// ── Keyboard shortcuts ────────────────────────────────────────
document.addEventListener('keydown', e => {
  const tag = document.activeElement ? document.activeElement.tagName : '';
  const inInput = ['INPUT', 'TEXTAREA', 'SELECT'].includes(tag);
  const modal = !$('template-modal').classList.contains('hidden');
  if (modal || inInput) return;

  if (e.key === ' ') {
    e.preventDefault();
    if (!isRecording && !$('btn-record').disabled) startRecording();
    else if (isRecording && !$('btn-stop').disabled) stopRecording();
  }
  if (e.key === 'p' || e.key === 'P') {
    if (isRecording) togglePause();
  }
  if (e.key === 'Escape') {
    if (isRecording) cancelRecording();
  }
  if (e.key === 'g' || e.key === 'G') {
    if (!$('btn-generate').disabled) { cancelAutoGenerate(); generateNote(); }
  }
  if (e.key === 'c' || e.key === 'C') {
    if (!$('btn-copy').disabled)
      navigator.clipboard.writeText($('note-full').value)
        .then(() => setStatus('Copied to clipboard.', 'success'));
  }
  if (e.key === 'Escape') cancelAutoGenerate();
});

// ── Patient history ───────────────────────────────────────────
let _historyOpen = false;
const _today = (() => { const d = new Date(); return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`; })();
let _historyDate = _today; // YYYY-MM-DD local date; empty = all

function _escHtml(s) {
  return String(s)
    .replace(/&/g,'&amp;').replace(/</g,'&lt;')
    .replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

// Init date picker
(function () {
  const pick = $('history-date-pick');
  if (!pick) return;
  pick.value = _historyDate;
  pick.addEventListener('change', () => {
    _historyDate = pick.value; // '' means all dates
    if (_historyOpen) loadHistory();
  });
})();

function toggleEncounters() {
  _historyOpen = !_historyOpen;
  $('history-list').classList.toggle('hidden', !_historyOpen);
  $('history-chevron').textContent = _historyOpen ? '▴' : '▾';
  if (_historyOpen) loadEncounters();
}
// Back-compat alias (any callers still using the old name)
const toggleHistory = toggleEncounters;
window.toggleEncounters = toggleEncounters;

async function loadEncounters() {
  try {
    const dateParam = _historyDate || 'all';
    const [notes, audioRes] = await Promise.all([
      fetch('/api/history?date=' + encodeURIComponent(dateParam)).then(r => r.json()).catch(() => []),
      fetch('/api/audio').then(r => r.json()).catch(() => ({ entries: [], total_bytes: 0 })),
    ]);
    const audioEntries = (audioRes && audioRes.entries) || [];
    // Index audio by filename for joining with notes
    const audioByName = {};
    audioEntries.forEach(a => { if (a.filename) audioByName[a.filename] = a; });

    // Build merged encounter list
    const showingAll = !_historyDate;
    const encounters = [];
    const usedAudio = new Set();

    (notes || []).forEach(n => {
      const audio = n.audio_filename ? audioByName[n.audio_filename] : null;
      if (audio) usedAudio.add(n.audio_filename);
      encounters.push({
        kind: 'note',
        ts: n.timestamp || (audio && audio.mtime) || '',
        note: n,
        audio,
      });
    });

    // Orphan audio (no matching note). "Matching only" date filter:
    // when a specific date is selected, only include orphans whose mtime
    // falls on that date; when "all dates", include every orphan.
    audioEntries.forEach(a => {
      if (usedAudio.has(a.filename)) return;
      if (!showingAll) {
        const aDate = a.mtime ? new Date(a.mtime).toISOString().slice(0, 10) : '';
        if (aDate !== _historyDate) return;
      }
      encounters.push({
        kind: 'orphan',
        ts: a.mtime || '',
        note: null,
        audio: a,
      });
    });

    // Sort newest first
    encounters.sort((a, b) => (b.ts || '').localeCompare(a.ts || ''));

    // Header badges
    const countBadge = $('history-count');
    if (encounters.length) { countBadge.textContent = encounters.length; countBadge.classList.remove('hidden'); }
    else { countBadge.classList.add('hidden'); }
    const sizeLabel = $('audio-size');
    if (sizeLabel) sizeLabel.textContent = audioEntries.length ? _fmtBytes(audioRes.total_bytes) : '';

    if (!_historyOpen) return;
    const list = $('history-list');
    list.innerHTML = '';
    if (!encounters.length) {
      list.innerHTML = '<div class="history-empty">No encounters found.</div>';
      return;
    }

    let lastDate = null;
    encounters.forEach(enc => {
      const entryDate = enc.ts ? enc.ts.slice(0, 10) : '';
      if (showingAll && entryDate && entryDate !== lastDate) {
        const sep = document.createElement('div');
        sep.className = 'history-date-sep';
        const today     = new Date().toISOString().slice(0, 10);
        const yesterday = new Date(Date.now() - 86400000).toISOString().slice(0, 10);
        if (entryDate === today)           sep.textContent = 'Today';
        else if (entryDate === yesterday)  sep.textContent = 'Yesterday';
        else {
          const d = new Date(entryDate + 'T12:00:00');
          sep.textContent = d.toLocaleDateString(undefined, { weekday:'short', month:'short', day:'numeric' });
        }
        list.appendChild(sep);
        lastDate = entryDate;
      }
      list.appendChild(_renderEncounterRow(enc));
    });
  } catch(_) {}
}

// Back-compat aliases
const loadHistory = loadEncounters;
const loadAudioList = loadEncounters;
window.loadEncounters = loadEncounters;

function _renderEncounterRow(enc) {
  const row = document.createElement('div');
  const isOrphan = enc.kind === 'orphan';
  row.className = 'history-row enc-row' + (isOrphan ? ' orphan' : '');

  const n = enc.note;
  const a = enc.audio;
  const time = enc.ts ? enc.ts.substring(11, 16) : '';

  let name, summary;
  if (n) {
    name = n.patient_name || 'Unknown';
    summary = n.summary || (n.icd9_codes || []).slice(0, 2).join(', ') || '';
  } else {
    name = '(orphan audio)';
    summary = a ? a.filename : '';
  }

  const sizeStr = a ? _fmtBytes(a.size_bytes) : '';

  // Action buttons (conditional)
  const audioActions = a ? (
    `<button class="hrow-btn enc-play"  title="Play audio inline">&#9654;</button>` +
    `<button class="hrow-btn enc-load"  title="Load audio into main player">&#8682;</button>` +
    `<button class="hrow-btn enc-dl"    title="Download audio">&#11015;</button>` +
    `<button class="hrow-btn enc-adel"  title="Delete audio file">&#127908;&#10005;</button>`
  ) : '';
  const noteActions = n ? (
    `<button class="hrow-btn hrow-edit" title="Rename patient">&#9998;</button>` +
    `<button class="hrow-btn hrow-del"  title="Delete note">&#128465;</button>`
  ) : '';

  row.innerHTML =
    `<div class="hrow-top">` +
      `<span class="hrow-name" title="${_escHtml(a ? a.filename : (n && n.filename) || '')}">${_escHtml(name)}</span>` +
      `<span class="hrow-time">${_escHtml(time)}</span>` +
      (sizeStr ? `<span class="arow-size">${_escHtml(sizeStr)}</span>` : '') +
      `<span class="hrow-actions">${audioActions}${noteActions}</span>` +
    `</div>` +
    (summary ? `<div class="hrow-summary">${_escHtml(summary)}</div>` : '');

  // Note actions
  if (n) {
    row.querySelector('.hrow-edit').addEventListener('click', ev => { ev.stopPropagation(); _historyRename(row, n); });
    row.querySelector('.hrow-del' ).addEventListener('click', ev => { ev.stopPropagation(); _historyDelete(n.filename, row); });
    row.addEventListener('click', () => loadHistoryNote(n.filename));
  }

  // Audio actions
  if (a) {
    row.querySelector('.enc-play').addEventListener('click', ev => {
      ev.stopPropagation();
      const existing = row.querySelector('.arow-audio');
      if (existing) { existing.remove(); return; }
      const audio = document.createElement('audio');
      audio.className = 'arow-audio';
      audio.controls = true;
      audio.src = '/api/audio/' + encodeURIComponent(a.filename);
      row.appendChild(audio);
      audio.play().catch(() => {});
    });
    row.querySelector('.enc-load').addEventListener('click', ev => {
      ev.stopPropagation();
      loadedAudioFilename = a.filename;
      lastAudioBlob = null;
      $('audio-player').src = '/api/audio/' + encodeURIComponent(a.filename);
      $('audio-player').classList.remove('hidden');
      $('post-record-actions').style.display = 'flex';
      $('post-record-actions').classList.remove('hidden');
      setStatus('Loaded ' + a.filename + ' into player.', 'info');
    });
    row.querySelector('.enc-dl').addEventListener('click', ev => {
      ev.stopPropagation();
      const link = document.createElement('a');
      link.href = '/api/audio/' + encodeURIComponent(a.filename);
      link.download = a.filename;
      document.body.appendChild(link); link.click(); link.remove();
    });
    row.querySelector('.enc-adel').addEventListener('click', async ev => {
      ev.stopPropagation();
      const msg = n
        ? `Delete this audio file?\n\nNote for "${n.patient_name || 'patient'}" will be kept but audio playback will be removed.`
        : 'Delete this orphan audio file? This cannot be undone.';
      if (!confirm(msg)) return;
      try {
        const r = await fetch('/api/audio/' + encodeURIComponent(a.filename), { method: 'DELETE' });
        if (r.ok) { setStatus('Audio file deleted.', 'info'); loadEncounters(); }
        else { setStatus('Delete failed.', 'error'); }
      } catch(_) { setStatus('Delete failed.', 'error'); }
    });
  }

  return row;
}

function _historyRename(row, entry) {
  const nameSpan = row.querySelector('.hrow-name');
  const original = nameSpan.textContent;
  const input = document.createElement('input');
  input.className = 'hrow-rename-input';
  input.value = original;
  nameSpan.replaceWith(input);
  input.focus(); input.select();
  let saved = false;
  async function _save() {
    if (saved) return; saved = true;
    const newName = input.value.trim() || original;
    const span = document.createElement('span');
    span.className = 'hrow-name';
    span.textContent = newName;
    input.replaceWith(span);
    if (newName === original) return;
    try {
      await fetch('/api/history/' + encodeURIComponent(entry.filename), {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ patient_name: newName }),
      });
      entry.patient_name = newName;
      setStatus('Patient name updated.', 'success');
    } catch(_) { setStatus('Rename failed.', 'error'); }
  }
  input.addEventListener('keydown', e => {
    if (e.key === 'Enter')  { e.preventDefault(); input.blur(); }
    if (e.key === 'Escape') { input.value = original; input.blur(); }
  });
  input.addEventListener('blur', _save, { once: true });
}

async function _historyDelete(filename, row) {
  if (!confirm('Delete this note? This cannot be undone.')) return;
  try {
    const r = await fetch('/api/history/' + encodeURIComponent(filename), { method: 'DELETE' });
    if (r.ok) {
      row.remove();
      const list = $('history-list');
      const remaining = list.querySelectorAll('.history-row').length;
      if (!remaining) list.innerHTML = '<div class="history-empty">No encounters found.</div>';
      const badge = $('history-count');
      if (remaining > 0) badge.textContent = remaining;
      else badge.classList.add('hidden');
      setStatus('Note deleted.', 'info');
    }
  } catch(_) { setStatus('Delete failed.', 'error'); }
}


async function loadHistoryNote(filename) {
  try {
    const data = await fetch('/api/history/' + encodeURIComponent(filename)).then(r => r.json());
    if (data.patient_name) $('patient-name').value = data.patient_name;
    if (data.patient_dob)  $('patient-dob').value  = data.patient_dob;
    if (data.health_card)  $('health-card').value  = data.health_card;
    if (data.service_date || data.timestamp) $('service-date').value = data.service_date || data.timestamp.slice(0, 10);
    if (data.service_time || data.timestamp) $('service-time').value = data.service_time || data.timestamp.slice(11, 16);
    if (data.transcript)   $('transcript').value   = data.transcript;
    if (data.soap_note) {
      currentNote = data.soap_note;
      renderNote(data.soap_note);
      $('btn-copy').disabled    = false;
      $('btn-oscar').disabled   = false;
      $('btn-rx').disabled      = false;
      $('btn-billing').disabled = false;
      $('btn-export-xlsx').disabled = data.soap_note.note_format === 'freeform';
    }
    // Restore audio player if the note has an associated audio file
    if (data.audio_filename) {
      loadedAudioFilename = data.audio_filename;
      lastAudioBlob = null;
      $('audio-player').src = '/api/audio/' + encodeURIComponent(data.audio_filename);
      $('audio-player').classList.remove('hidden');
      $('post-record-actions').style.display = 'flex';
      $('post-record-actions').classList.remove('hidden');
    }
    setStatus('Loaded: ' + (data.patient_name || 'patient') + '.', 'success');
  } catch(_) { setStatus('Failed to load note.', 'error'); }
}

// ── Restore latest audio on load ─────────────────────────────
async function loadLatestAudio() {
  try {
    const data = await fetch('/api/audio/latest').then(r => r.json());
    if (!data.filename) return;
    // Only show if no fresh blob from this session
    if (lastAudioBlob) return;
    loadedAudioFilename = data.filename;
    $('audio-player').src = '/api/audio/' + encodeURIComponent(data.filename);
    $('audio-player').classList.remove('hidden');
    $('post-record-actions').style.display = 'flex';
    $('post-record-actions').classList.remove('hidden');
    setStatus('Last recording restored. Hit Re-transcribe to re-run.', 'info');
  } catch(_) {}
}

// ── Init ──────────────────────────────────────────────────────
(async () => {
  await loadTemplates();
  updatePills();
  loadHistory();
  // loadLatestAudio(); // Removed auto-restore
  setInterval(updatePills, 30000);
})();

// Add restore button logic
window.restoreLastRecording = async function() {
  await loadLatestAudio();
}

// ── Audio files panel (list / play / delete / purge) ─────────
let _audioOpen = false;

function _fmtBytes(n) {
  if (!n && n !== 0) return '';
  if (n < 1024) return n + ' B';
  if (n < 1024*1024) return (n/1024).toFixed(1) + ' KB';
  if (n < 1024*1024*1024) return (n/1024/1024).toFixed(1) + ' MB';
  return (n/1024/1024/1024).toFixed(2) + ' GB';
}

window.purgeAudio = async function(mode) {
  let confirmMsg = '';
  let body = { mode };
  if (mode === 'all') {
    confirmMsg = 'PURGE ALL session audio files? This cannot be undone.\n\n(Notes are kept, but audio playback is removed.)';
  } else if (mode === 'orphans') {
    confirmMsg = 'Delete all audio files that are NOT linked to a saved note?';
  } else if (mode === 'older_than') {
    const days = prompt('Delete audio older than how many days?', '30');
    if (days === null) return;
    body.days = parseInt(days, 10);
    if (isNaN(body.days) || body.days < 0) { alert('Invalid days value.'); return; }
    confirmMsg = `Delete all audio older than ${body.days} days?`;
  }
  if (!confirm(confirmMsg)) return;
  try {
    const res = await fetch('/api/audio/purge', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }).then(r => r.json());
    if (res.status === 'ok') {
      setStatus(`Purged ${res.deleted_count} file(s), freed ${_fmtBytes(res.freed_bytes)}.`, 'success');
      loadAudioList();
    } else {
      setStatus('Purge failed: ' + (res.error || 'unknown'), 'error');
    }
  } catch(e) { setStatus('Purge failed.', 'error'); }
}

// ── ICD-9 lookup ──────────────────────────────────────────────
let _icd9SearchTimer = null;

function _addIcd9Chip(code, desc) {
  const chips = $('icd9-chips');
  // Avoid duplicates
  for (const el of chips.querySelectorAll('.icd9-chip')) {
    if (el.dataset.code === code) return;
  }
  const span = document.createElement('span');
  span.className = 'icd9-chip';
  span.dataset.code = code;
  span.textContent = code;
  span.title = (desc ? desc + '\n' : '') + 'Click to remove';
  span.addEventListener('click', () => span.remove());
  chips.appendChild(span);
}

$('icd9-search-input').addEventListener('input', () => {
  clearTimeout(_icd9SearchTimer);
  const q = $('icd9-search-input').value.trim();
  const results = $('icd9-results');
  if (!q) { results.innerHTML = ''; return; }
  _icd9SearchTimer = setTimeout(async () => {
    try {
      const data = await fetch(`/api/icd9/search?q=${encodeURIComponent(q)}&limit=20`).then(r => r.json());
      results.innerHTML = '';
      if (!data.length) {
        const li = document.createElement('li');
        li.className = 'icd9-no-results';
        li.textContent = 'No results.';
        results.appendChild(li);
        return;
      }
      data.forEach(item => {
        const li = document.createElement('li');
        li.className = 'icd9-result-item';
        li.tabIndex = 0;
        li.innerHTML = `<span class="icd9-result-code">${_escHtml(item.code)}</span> <span class="icd9-result-desc">${_escHtml(item.desc)}</span>`;
        li.addEventListener('click', () => {
          _addIcd9Chip(item.code, item.desc);
          $('icd9-search-input').value = '';
          results.innerHTML = '';
          $('icd9-search-input').focus();
        });
        results.appendChild(li);
      });
    } catch(_) {}
  }, 200);
});

$('icd9-search-input').addEventListener('keydown', e => {
  const items = $('icd9-results').querySelectorAll('.icd9-result-item');
  if (e.key === 'ArrowDown' && items.length) { e.preventDefault(); items[0].focus(); return; }
  if (e.key === 'Enter' && items.length) { items[0].click(); return; }
  if (e.key === 'Escape') { $('icd9-search-input').value = ''; $('icd9-results').innerHTML = ''; }
});

$('icd9-results').addEventListener('keydown', e => {
  const items = Array.from($('icd9-results').querySelectorAll('.icd9-result-item'));
  const idx = items.indexOf(document.activeElement);
  if (e.key === 'ArrowDown' && idx < items.length - 1) { e.preventDefault(); items[idx + 1].focus(); }
  if (e.key === 'ArrowUp') { e.preventDefault(); idx > 0 ? items[idx - 1].focus() : $('icd9-search-input').focus(); }
  if (e.key === 'Enter' && idx >= 0) { e.preventDefault(); items[idx].click(); }
  if (e.key === 'Escape') { $('icd9-search-input').value = ''; $('icd9-results').innerHTML = ''; $('icd9-search-input').focus(); }
});

// '/' shortcut focuses ICD-9 search when not in an input
document.addEventListener('keydown', e => {
  if (e.key !== '/') return;
  const tag = document.activeElement ? document.activeElement.tagName : '';
  if (['INPUT', 'TEXTAREA', 'SELECT'].includes(tag)) return;
  e.preventDefault();
  $('icd9-search-input').focus();
});


// ── Prescriptions (resolver -> OSCAR review modal) ───────────
let rxState = { intents: [], context: '', pharmacyText: '' };
let rxLookupSequence = 0;

function rxClose() {
  rxLookupSequence++;
  $('rx-modal').classList.add('hidden');
}
$('rx-close').addEventListener('click', rxClose);
$('rx-cancel').addEventListener('click', rxClose);

$('btn-rx').addEventListener('click', async () => {
  if (!currentNote) return;
  const info = $('patient-submitted-info').value;
  const res = await fetch('/api/rx/suggest', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ soap_note: currentNote, patient_submitted_info: info }),
  });
  const data = await res.json();
  if (!res.ok) { setStatus(data.error || 'Could not read prescriptions', 'error'); return; }
  rxState = {
    intents: data.intents,
    pharmacyText: info,
    context: [currentNote.subjective, currentNote.assessment, currentNote.plan].join(' '),
    phn: ($('health-card').value || '').replace(/\D/g, ''),
    patientName: $('patient-name').value,
  };
  $('rx-demographic').value = '';
  $('rx-pharmacy').textContent = data.pharmacy
    ? `Pharmacy from patient info: ${data.pharmacy.name} — fax ${data.pharmacy.fax}`
    : 'No pharmacy found in the patient info.';
  $('rx-update-pharmacy').checked = !!data.pharmacy;
  $('rx-update-pharmacy').disabled = !data.pharmacy;
  $('rx-note').value = data.pharmacist_note_default || '';
  const box = $('rx-intents');
  box.replaceChildren();
  if (!data.intents.length) {
    const p = document.createElement('p');
    p.textContent = 'No known drug named in the Plan. Nothing to prefill.';
    box.appendChild(p);
  }
  data.intents.forEach((intent, idx) => {
    const wrap = document.createElement('div');
    wrap.className = 'oscar-review-entry';
    const title = document.createElement('strong');
    title.textContent = `${intent.plan_line} — ${intent.status}`;
    wrap.appendChild(title);
    const skip = document.createElement('label');
    const skipBox = document.createElement('input');
    skipBox.type = 'checkbox'; skipBox.checked = intent.status === 'resolved';
    skipBox.dataset.intent = idx; skipBox.className = 'rx-use';
    skip.append(skipBox, ' Include');
    wrap.appendChild(skip);
    intent.candidates.forEach((c, ci) => {
      const row = document.createElement('div');
      const radio = document.createElement('input');
      radio.type = 'radio'; radio.name = `rx-pick-${idx}`; radio.value = ci; radio.checked = ci === 0;
      const sig = document.createElement('input'); sig.type = 'text'; sig.value = c.item.instructions; sig.size = 34;
      const qty = document.createElement('input'); qty.type = 'number'; qty.value = c.item.quantity; qty.style.width = '4.5em';
      const rep = document.createElement('input'); rep.type = 'number'; rep.value = c.item.repeats; rep.style.width = '3.5em';
      sig.className = 'rx-sig'; qty.className = 'rx-qty'; rep.className = 'rx-rep';
      const label = document.createElement('span');
      label.textContent = ` ${c.item.drug} · ${c.indications.join(', ')}${c.verified_in_oscar === false ? ' · NOT in OSCAR DB' : ''} `;
      row.append(radio, label, sig, ' qty ', qty, ' rpt ', rep);
      row.dataset.cand = ci;
      c.item.warnings.forEach(w => {
        const warn = document.createElement('div');
        warn.textContent = '⚠ ' + w;
        warn.style.fontSize = '0.85em';
        row.appendChild(warn);
      });
      wrap.appendChild(row);
    });
    wrap.dataset.intent = idx;
    box.appendChild(wrap);
  });
  $('rx-modal').classList.remove('hidden');
  lookupRxDemographic();
});

$('rx-go').addEventListener('click', async () => {
  if (($('health-card').value || '').replace(/\D/g, '') !== rxState.phn || $('patient-name').value !== rxState.patientName) {
    setStatus('Patient details changed. Close and reopen Rx before drafting.', 'error');
    return;
  }
  const demographic = $('rx-demographic').value.trim();
  if (!/^\d{1,12}$/.test(demographic)) { setStatus('Enter the numeric OSCAR demographic number.', 'error'); return; }
  const items = [], chosen = [];
  document.querySelectorAll('#rx-intents .oscar-review-entry').forEach(wrap => {
    if (!wrap.querySelector('.rx-use').checked) return;
    const idx = +wrap.dataset.intent;
    const pick = wrap.querySelector(`input[name="rx-pick-${idx}"]:checked`);
    if (!pick) return;
    const row = pick.closest('div[data-cand]');
    const cand = rxState.intents[idx].candidates[+pick.value];
    items.push({
      drug: cand.item.drug,
      instructions: row.querySelector('.rx-sig').value.trim(),
      quantity: parseInt(row.querySelector('.rx-qty').value, 10),
      repeats: parseInt(row.querySelector('.rx-rep').value, 10) || 0,
    });
    chosen.push(cand.key);
  });
  if (!items.length) { setStatus('Select at least one prescription.', 'error'); return; }
  localStorage.setItem('rxDemographic', demographic);
  $('rx-go').disabled = true;
  const res = await fetch('/api/rx/prefill', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      demographic_no: demographic,
      patient_name: $('patient-name').value,
      items, chosen_keys: chosen, context_text: rxState.context,
      pharmacist_note: $('rx-note').value,
      pharmacy_text: $('rx-update-pharmacy').checked ? rxState.pharmacyText : '',
      signature_favourite: '1',
    }),
  });
  const data = await res.json();
  if (!res.ok) { setStatus(data.error || 'Prescription request failed', 'error'); $('rx-go').disabled = false; return; }
  rxClose();
  setStatus('Drafting in OSCAR…', 'info');
});

socket.on('rx_result', r => {
  $('rx-go').disabled = false;
  const ph = r.pharmacy_update;
  if (ph) setStatus(ph.success ? 'Pharmacy updated.' : `Pharmacy NOT updated: ${ph.error}`, ph.success ? 'info' : 'error');
  const warn = r.success && r.review && !r.review.signature_applied ? ' Signature was not applied; choose it in the modal.' : '';
  setStatus(
    (ph && !ph.success ? `Pharmacy not updated (${ph.error}). ` : '') + (r.success ? `Ready in OSCAR for ${r.patient}: sign and send.${warn}` : `Prescription error: ${r.error}`),
    r.success ? 'success' : 'error'
  );
});


// The PHN identifies the patient; the OSCAR demographic number is looked up from it (read-only).
async function lookupRxDemographic() {
  const sequence = ++rxLookupSequence;
  const status = $('rx-demographic-status');
  const phn = ($('health-card').value || '').replace(/\D/g, '');
  const patientName = $('patient-name').value;
  let patientChanged = false;
  $('rx-go').disabled = true;
  if (phn.length !== 10) {
    status.textContent = 'No 10-digit PHN on this note; enter the demographic number manually.';
    $('rx-go').disabled = !rxState.intents.length;
    return;
  }
  status.textContent = 'Looking up the chart by PHN…';
  try {
    const res = await fetch('/api/oscar/demographic-by-phn', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ phn, patient_name: patientName }),
    });
    if (sequence !== rxLookupSequence) return;
    const data = await res.json();
    if (sequence !== rxLookupSequence) return;
    if (($('health-card').value || '').replace(/\D/g, '') !== phn || $('patient-name').value !== patientName) {
      patientChanged = true;
      $('rx-demographic').value = '';
      status.textContent = 'Patient details changed during lookup. Close and reopen Rx to look up the current patient.';
      return;
    }
    if (data.success) {
      if (!$('rx-demographic').value) {
        $('rx-demographic').value = data.demographic_no;
        status.textContent = `PHN matched chart: ${data.chart_name}`;
      } else {
        status.textContent = `PHN matched chart: ${data.chart_name}. Check the manually entered demographic number.`;
      }
    } else {
      status.textContent = (data.error || 'Lookup failed') + (data.chart_name ? ` (${data.chart_name})` : '');
    }
  } catch (e) {
    if (sequence === rxLookupSequence) {
      status.textContent = 'PHN lookup failed or the server returned an unexpected response. Check OSCAR and try again.';
    }
  } finally {
    if (sequence === rxLookupSequence) $('rx-go').disabled = patientChanged || !rxState.intents.length;
  }
}


// ── Fax the drafted prescription ─────────────────────────────
// rx_result (above) leaves OSCAR's review modal open; this presses its Fax button.
let rxFaxPatient = '';
socket.on('rx_result', r => {
  if (!r.success) return;
  rxFaxPatient = r.patient || rxState.patientName || '';
  $('rx-fax-text').textContent =
    `Prescription for ${rxFaxPatient} is open in OSCAR${r.pharmacy ? ` · pharmacy ${r.pharmacy}` : ''}. Check it there, then fax.`;
  $('rx-fax-go').disabled = false;
  $('rx-fax-bar').classList.remove('hidden');
});
$('rx-fax-dismiss').addEventListener('click', () => $('rx-fax-bar').classList.add('hidden'));
$('rx-fax-go').addEventListener('click', async () => {
  if (!confirm(`Fax the prescription for ${rxFaxPatient} now?\n\nOnly if you have NOT already faxed it from the OSCAR window.`)) return;
  $('rx-fax-go').disabled = true;
  const res = await fetch('/api/rx/fax', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ patient_name: rxFaxPatient }),
  });
  const data = await res.json();
  if (!res.ok) { setStatus(data.error || 'Fax request failed', 'error'); $('rx-fax-go').disabled = false; }
});
socket.on('rx_fax_result', r => {
  if (r.success) {
    $('rx-fax-bar').classList.add('hidden');
    setStatus(`Faxed via OSCAR${r.fax_number ? ` to ${r.fax_number}` : ''}. ${r.next || ''}`, 'success');
  } else {
    $('rx-fax-go').disabled = false;
    setStatus(`Fax not sent: ${r.error}${r.controls ? ` (buttons seen: ${r.controls.join(', ')})` : ''}`, 'error');
  }
});


// ── Results inbox ────────────────────────────────────────────
let labsItems = [];
let labsTruncated = 0;

async function openLabs() {
  $('labs-modal').classList.remove('hidden');
  if (labsItems.length) return;
  // After a page refresh, show the last scan the app still holds instead of rescanning.
  const last = await fetch('/api/labs/last').then(r => r.json()).catch(() => ({}));
  if (last.success) { showLabs(last); setStatus(`Showing the scan from ${last.scanned_at}. Press Scan inbox to refresh.`); }
  else $('labs-summary').textContent = 'No scan yet. Press Scan inbox to read it.';
}
function closeLabs() { $('labs-modal').classList.add('hidden'); }

async function scanLabs() {
  $('labs-scan').disabled = true;
  $('labs-summary').textContent = 'Scanning… (progress in the status bar)';
  const res = await fetch('/api/labs/scan', { method: 'POST' });
  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    $('labs-summary').textContent = data.error || 'Scan failed';
    $('labs-scan').disabled = false;
  }
}

socket.on('labs_result', r => {
  $('labs-scan').disabled = false;
  if (!r.success) { $('labs-summary').textContent = r.error || 'Scan failed'; return; }
  showLabs(r);
});

function showLabs(r) {
  labsItems = r.items;
  labsTruncated = r.truncated ? r.limit : 0;
  renderLabs();
}

function _el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

function _labDisplayName(it) {
  const chart = it.chart_name || it.patient_name || '';
  const [last, first] = chart.split(',').map(s => (s || '').trim());
  return first ? `${first} ${last}` : chart;
}

function renderLabs() {
  const follow = $('labs-follow'), clear = $('labs-clear');
  follow.replaceChildren(); clear.replaceChildren();
  const order = { urgent: 0, soon: 1, routine: 2 };
  const sorted = [...labsItems].sort((a, b) => (order[a.urgency] ?? 3) - (order[b.urgency] ?? 3));
  for (const it of sorted) {
    const box = _el('div', `labs-item ${it.needs_followup ? it.urgency : ''}`);
    const head = _el('div', 'labs-row');
    const tick = _el('input');
    tick.type = 'checkbox'; tick.className = 'labs-tick'; tick.dataset.key = it.key;
    tick.checked = !!it.ack_default; tick.disabled = !it.can_acknowledge;
    tick.title = it.can_acknowledge ? 'Acknowledge in OSCAR' : 'Not linked to a chart: handle in OSCAR';
    tick.addEventListener('change', updateLabsAckButton);
    head.append(tick, _el('strong', '', _labDisplayName(it)));
    head.append(_el('span', '', [it.discipline || it.doc_type, it.description, it.date].filter(Boolean).join(' · ')));
    if (it.needs_followup) head.append(_el('span', `labs-tag ${it.urgency === 'routine' ? '' : 'bad'}`, it.urgency));
    if (it.abnormal) head.append(_el('span', 'labs-tag bad', 'abnormal'));
    (it.reasons || []).forEach(x => head.append(_el('span', 'labs-tag', x)));
    box.append(head);
    if (it.trigger) box.append(_el('div', 'labs-flags labs-trigger', '⚠ Urgent because: ' + it.trigger));
    if (it.summary) box.append(_el('div', '', it.summary));
    box.append(_el('div', 'labs-plan', '➜ ' + (it.plan || '')));
    if (it.reasoning) box.append(_el('div', 'labs-why', 'Why: ' + it.reasoning));
    if (it.rule_hits && it.rule_hits.length) {
      box.append(_el('div', 'labs-flags labs-rules',
        'Your rules: ' + it.rule_hits.map(h => `${h.level.toUpperCase()} ${h.evidence}`).join('\n')));
    }
    if (it.flagged && it.flagged.length) box.append(_el('div', 'labs-flags', it.flagged.slice(0, 6).join('\n')));
    const actions = _el('div', 'labs-row');
    (it.phones || []).forEach(([kind, num]) => {
      const a = _el('a', '', `📞 ${kind} ${num}`); a.href = 'tel:' + num.replace(/[^\d+]/g, ''); actions.append(a);
    });
    const open = _el('button', 'btn btn-ghost btn-sm', 'Open in OSCAR');
    open.title = 'Opens in the logged-in OSCAR (Brave) window';
    open.addEventListener('click', () => openLabInOscar(it, open));
    actions.append(open);
    if (it.needs_followup && it.dob && it.phn) {
      const b = _el('button', 'btn btn-ghost btn-sm', 'Start call note');
      b.addEventListener('click', () => startLabCall(it));
      actions.append(b);
    }
    box.append(actions);
    (it.needs_followup ? follow : clear).append(box);
  }
  if (!follow.children.length) follow.append(_el('p', 'oscar-review-identity', 'None.'));
  if (!clear.children.length) clear.append(_el('p', 'oscar-review-identity', 'None.'));
  const nf = labsItems.filter(i => i.needs_followup).length;
  $('labs-summary').textContent = `${labsItems.length} new results · ${nf} need follow-up · ${labsItems.length - nf} proposed for acknowledgement`
    + (labsTruncated ? ` · ONLY THE FIRST ${labsTruncated} WERE READ: more are waiting in OSCAR` : '');
  updateLabsAckButton();
}

async function openLabInOscar(it, btn) {
  btn.disabled = true;
  try {
    const res = await fetch('/api/labs/open', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key: it.key }),
    });
    const data = await res.json();
    setStatus(res.ok ? `Opened in the OSCAR window: ${_labDisplayName(it)}.` : (data.error || 'Could not open'), res.ok ? 'success' : 'error');
  } finally { btn.disabled = false; }
}

function updateLabsAckButton() {
  const n = document.querySelectorAll('.labs-tick:checked').length;
  $('labs-ack').disabled = !n;
  $('labs-ack').textContent = n ? `Acknowledge ${n} ticked` : 'Acknowledge ticked';
}

async function acknowledgeLabs() {
  const ids = [...document.querySelectorAll('.labs-tick:checked')].map(t => t.dataset.key);
  if (!ids.length) return;
  if (!confirm(`Acknowledge ${ids.length} result(s) in OSCAR under your name?`)) return;
  $('labs-ack').disabled = true;
  const res = await fetch('/api/labs/acknowledge', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ keys: ids, comment: $('labs-comment').value }),
  });
  const data = await res.json();
  if (!res.ok) { setStatus(data.error || 'Acknowledge failed', 'error'); updateLabsAckButton(); }
}

socket.on('labs_ack_result', r => {
  const done = new Set(r.acknowledged || []);
  labsItems = labsItems.filter(i => !done.has(i.key));
  renderLabs();
  if (r.failed && r.failed.length) {
    $('labs-summary').textContent += ` · ${r.failed.length} not acknowledged (still in the list)`;
  }
});

// Fill the patient bar for a phone follow-up; you dial on your own phone, on speaker.
async function startLabCall(it) {
  if (isRecording) { setStatus('Finish the current recording first.', 'error'); return; }
  await clearForNextPatient();
  $('patient-name').value = _labDisplayName(it);
  $('patient-dob').value = it.dob;
  $('health-card').value = it.phn;
  $('patient-email').value = it.email || '';
  ensureServiceDateTime();
  // The result details go to the note generator as background only, so the note reads like any other visit.
  // The patient info box stays for things the patient actually sent.
  $('patient-submitted-info').value = '';
  $('call-context-wrap').classList.remove('hidden');
  $('call-context').value = [
    `Follow-up call about: ${[it.discipline || it.doc_type, it.description].filter(Boolean).join(' – ')} (${it.date || 'date unknown'})`,
    it.summary ? `Key finding: ${it.summary}` : '',
    it.flagged && it.flagged.length ? 'Flagged values:\n' + it.flagged.slice(0, 12).join('\n') : '',
    it.plan ? `Plan to document: ${it.plan}` : '',
  ].filter(Boolean).join('\n');
  // A desk phone on speaker reaches the mic directly; there is no browser tab to capture.
  if (isPhoneCall) toggleCallMode();
  fetch('/api/update-session', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ patient_name: $('patient-name').value, patient_dob: it.dob, health_card: it.phn, visit_type: $('visit-type').value }),
  }).catch(() => {});
  closeLabs();
  const phone = (it.phones || [])[0];
  setStatus(`Call ${_labDisplayName(it)}${phone ? ` at ${phone[1]}` : ''}, then press Start to record.`, 'success');
}
