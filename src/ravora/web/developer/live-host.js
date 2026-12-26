import { startMetrics } from './live-metrics.js';
import { emotionReview } from './emotion-review.js';

const secret = location.hash.slice(1);
history.replaceState(null, '', location.pathname);
const headers = {Authorization: 'Bearer ' + secret};
// Map the browser's monotonic clock to the studio clock using timestamped telemetry round trips.
let clockSamples = [];
const unsyncedSends = new Map();
function sampleClock(pair, sent, arrived) {
  if (!Array.isArray(pair) || pair.length !== 2 || !pair.every(Number.isFinite)) return;
  const [received, replied] = pair;
  const low = replied - arrived, high = received - sent;
  if (replied < received || high < low - 1 || high - low > 4000) return;
  const offset = (low + high) / 2;
  const error = Math.max(0, high - low) / 2 + 1;
  clockSamples = clockSamples.filter(s => arrived - s.at < 30000);
  if (clockSamples.some(s => Math.abs(s.offset - offset) > s.error + error + 3)) {
    clockSamples = [];
    unsyncedSends.clear();
  }
  clockSamples.push({at: arrived, offset, error});
  if (clockSamples.length > 16) clockSamples.shift();
}
function bestClock(at) {
  return clockSamples.filter(s => Math.abs(at - s.at) < 30000)
    .reduce((best, s) => !best || s.error < best.error ? s : best, null);
}
function sendClockHeaders(input) {
  if (input.attempted) {
    unsyncedSends.delete(input.id);
    return {};
  }
  input.attempted = true;
  const sent = performance.now(), clock = bestClock(sent);
  if (clock) return {'X-Ray-Client-Clock': (sent + clock.offset).toFixed(3) + ',' + (clock.error + 1).toFixed(3)};
  unsyncedSends.set(input.id, sent);
  if (unsyncedSends.size > 16) unsyncedSends.delete(unsyncedSends.keys().next().value);
  return {};
}
function clientTiming(turn) {
  if (Number.isFinite(turn?.client_ms)) return [turn.client_ms, turn.client_error_ms];
  const sent = unsyncedSends.get(turn?.input_id);
  if (!Number.isFinite(sent)) return null;
  const clock = bestClock(sent);
  if (!clock) return null;
  const transit = turn.received * 1000 - sent - clock.offset;
  if (transit < -clock.error - 1 || transit > 60000) return null;
  return [Math.max(0, transit), clock.error + 1];
}

function startTurnTelemetry(headers) {
  const panel = document.querySelector('#turn-telemetry');
  if (!panel) return;
  const $ = id => document.getElementById(id);
  const dates = new Intl.DateTimeFormat('ja-JP', {timeZone: 'Asia/Tokyo', year: 'numeric', month: '2-digit',
    day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23'});
  const clock = new Intl.DateTimeFormat('ja-JP', {timeZone: 'Asia/Tokyo', hour: '2-digit', minute: '2-digit',
    second: '2-digit', fractionalSecondDigits: 3, hourCycle: 'h23'});
  const seconds = ms => (ms / 1000).toFixed(3) + ' 秒';
  const phases = {queued: '返答待ち', claimed: '返答準備中', processing: '返答処理中', generated: '返答生成済み',
    played: '再生完了', dropped: '受付見送り', failed: '返答失敗', expired: '期限切れ', held: '保留',
    cancelled: 'キャンセル', removed: '削除済み'};
  function line(id, value, label) {
    const row = $(id);
    if (!row) return;
    row.classList.toggle('observed', value !== null);
    row.querySelector('output').textContent = value ?? '—';
    if (label) row.querySelector('span').textContent = label;
  }
  function render({meta, turn}) {
    $('run-start').textContent = Number.isFinite(meta.started) ? dates.format(meta.started * 1000) : '—';
    $('run-build').textContent = [meta.checkout?.slice(0, 8) || '—', meta.release?.slice(0, 8) || '—'].join(' / ');
    $('run-build').title = [meta.checkout, meta.release].filter(Boolean).join(' / ');
    $('run-hardware').textContent = meta.hardware || '—';
    const sources = {twitch: 'Twitch', youtube: 'YouTube', 'live-host': 'ホスト'};
    $('turn-source').textContent = turn ? '直近の' + (sources[turn.source] || '入力') + ' · ' + (phases[turn.status] || '取得済み') : '入力待ち';
    line('step-received', turn ? clock.format(turn.received * 1000) : null);
    const fixed = turn?.recorded ? '花音・事前音声' : turn?.authored ? '定型応答' : null;
    line('step-dispatch', Number.isFinite(turn?.receipt_dispatch_ms) ? seconds(turn.receipt_dispatch_ms) : fixed);
    line('step-model', Number.isFinite(turn?.receipt_llm_ms) ? seconds(turn.receipt_llm_ms) : fixed);
    line('step-audio', Number.isFinite(turn?.receipt_audio_ms) ? seconds(turn.receipt_audio_ms) : null,
      turn?.receipt_audio_kind === 'buffer' ? '先頭バッファ準備' : '最初の音声チャンク');
    line('step-finished', Number.isFinite(turn?.receipt_played_ms) ? seconds(turn.receipt_played_ms) : null);
    const played = Number.isFinite(turn?.play_ms);
    line('step-play', played ? seconds(turn.play_ms) : null);
    $('turn-timer').textContent = played ? (turn.play_ms / 1000).toFixed(3) : '—';
    $('turn-timer').dataset.unit = played ? '秒' : '';
    panel.dataset.result = played ? (turn.within_target ? 'pass' : 'late') : 'pending';
    $('turn-target').firstChild.textContent = played ? (turn.within_target ? '達成 · ' : '超過 · ') : '目標 ';
    const timing = clientTiming(turn);
    const estimate = ms => '約 ' + seconds(ms) + ' (±' + Math.ceil(timing[1]) + ' ms)';
    if ($('client-transit')) $('client-transit').textContent = timing ? estimate(timing[0]) : '未計測';
    if ($('client-total')) $('client-total').textContent = timing && played ? estimate(timing[0] + turn.play_ms) : '—';
    $('turn-note').textContent = turn
      ? '各段階と1.8秒判定はスタジオ受付が起点。合計には、時計差を補正した文字コメントの片道推定を加算します。'
      : 'この枠のコメントを待っています。';

  }
  async function refresh() {
    try {
      const sent = performance.now();
      const response = await fetch('/v1/host/telemetry', {headers, cache: 'no-store', signal: AbortSignal.timeout(4000)});
      if (!response.ok) throw new Error();
      const data = await response.json();
      sampleClock(data.clock_ms, sent, performance.now());
      render(data);
    } catch {
      render({meta: {}, turn: null});
      $('turn-source').textContent = '未接続';
      $('turn-note').textContent = '計測データを取得できません。';
    } finally { setTimeout(refresh, document.hidden ? 5000 : 700); }
  }
  refresh();
}

startTurnTelemetry(headers);
startMetrics(headers);
const commentForm = document.getElementById('host-comment-form');
const commentInput = document.getElementById('host-comment');
const commentSend = document.getElementById('host-comment-send');
const commentStatus = document.getElementById('host-comment-status');
const commentPhases = {
  queued: 'Rayがコメントを受け付けました。', claimed: 'Rayが返答を準備中です。',
  processing: 'Rayが返答中です。', generated: 'Rayが返答中です。', played: 'Rayの返答を最後まで再生しました。',
  dropped: 'コメントを受け付けられませんでした。', expired: 'コメントの受付期限が切れました。',
  cancelled: '返答はキャンセルされました。', failed: '返答を生成できませんでした。',
  held: '返答は保留されました。', removed: 'コメントは削除されました。'
};
let commentConnected = false, postingComment = false, pendingComment, watchedComment;
const takeButton = document.getElementById('start-take');
const takeStatus = document.getElementById('take-status');
let takeState, pendingTake, changingTake = false;
function commentControls() {
  if (takeButton) takeButton.disabled = !commentConnected || postingComment || changingTake;
  if (commentSend) commentSend.disabled = !commentConnected || postingComment || changingTake || Boolean(pendingTake) || !commentInput.value.trim();
}
function showTake(data) {
  takeState = data;
  takeStatus.textContent = data.number ? 'テイク ' + data.number : '通常の会話';
}
async function readTake() {
  const res = await fetch('/v1/host/take', {headers, cache: 'no-store', signal: AbortSignal.timeout(4000)});
  if (!res.ok) throw new Error();
  return res.json();
}
if (takeButton) {
  readTake().then(data => { if (!changingTake && !takeState) showTake(data); }).catch(() => {});
  takeButton.addEventListener('click', async () => {
    if (changingTake || postingComment) return;
    changingTake = true;
    commentControls();
    try {
      if (!takeState) showTake(await readTake());
      pendingTake ??= {id: crypto.randomUUID().replaceAll('-', ''), previous: takeState.number, session: takeState.session};
      const {id, previous, session} = pendingTake;
      const response = await fetch('/v1/host/take', {method: 'POST',
        headers: {...headers, 'Content-Type': 'application/json', 'X-Input-ID': id},
        body: JSON.stringify({session, previous}), signal: AbortSignal.timeout(5000)});
      const result = await response.json();
      if (response.ok) {
        pendingTake = null;
        showTake(result);
      } else if (response.status < 500) {
        pendingTake = null;
        showTake(await readTake());
        takeStatus.textContent += result.error === 'HOST_COMMENT_BUSY' ? ' · 前の返答が終わってから開始してください。'
          : result.error === 'TAKE_CHANGED' ? ' · 別の操作で切り替わりました。' : ' · 開始できませんでした。';
      } else throw new Error();
    } catch {
      takeStatus.textContent = 'テイクを確認できません。もう一度押して確認してください。';
    } finally {
      changingTake = false;
      commentControls();
    }
  });
}
function showCommentPhase(result) {
  commentStatus.textContent = commentPhases[result.status] || 'コメントの状態を確認できませんでした。';
}
async function watchComment(id) {
  for (let n = 0; n < 120 && watchedComment === id; n++) {
    await new Promise(resolve => setTimeout(resolve, 1000));
    if (watchedComment !== id) return;
    try {
      const response = await fetch('/v1/host/comment/' + id, {headers, signal: AbortSignal.timeout(4000)});
      if (watchedComment !== id) return;
      if (!response.ok) break;
      const result = await response.json();
      if (watchedComment !== id) return;
      showCommentPhase(result);
      if (!['queued', 'claimed', 'processing', 'generated'].includes(result.status)) return;
    } catch { break; }
  }
  if (watchedComment === id) commentStatus.textContent = '受付済み。最新の再生状態を確認できませんでした。';
}
commentInput?.addEventListener('input', commentControls);
commentInput?.addEventListener('keydown', event => {
  if (event.key === 'Enter' && (event.isComposing || event.keyCode === 229)) event.preventDefault();
});
commentForm?.addEventListener('submit', async event => {
  event.preventDefault();
  const text = commentInput.value.trim();
  if (!text || !commentConnected || postingComment || changingTake || pendingTake) return;
  if (!pendingComment || pendingComment.text !== text)
    pendingComment = {text, id: crypto.randomUUID().replaceAll('-', '')};
  const {id} = pendingComment;
  postingComment = true;
  watchedComment = null;
  commentInput.readOnly = true;
  commentControls();
  commentStatus.textContent = '送信中…';
  try {
    const response = await fetch('/v1/host/comment', {method: 'POST',
      headers: {...headers, 'Content-Type': 'application/json', 'X-Input-ID': id, ...sendClockHeaders(pendingComment)},
      body: JSON.stringify({text}), signal: AbortSignal.timeout(5000)});
    const result = await response.json();
    if (!response.ok) {
      if (response.status >= 500) throw new Error();
      pendingComment = null;
      const messages = {HOST_COMMENT_BUSY: '前のホストコメントの返答を待ってから送信してください。',
        HOST_COMMENT_QUEUE_FULL: 'コメント待ちがいっぱいです。少し待って送信してください。',
        PROGRAM_STOPPED: 'この枠は終了中です。次の枠の操作画面を開いてください。',
        CONVERSATION_PAUSED: '現在、Rayの会話は一時停止中です。',
        INVALID_COMMENT_TEXT: '1〜1000文字のコメントを入力してください。',
        UNAUTHORIZED: 'Windowsのランチャーから操作画面を開き直してください。'};
      commentStatus.textContent = messages[result.error] || 'コメントを受け付けられませんでした。';
      return;
    }
    pendingComment = null;
    commentInput.value = '';
    showCommentPhase(result);
    watchedComment = id;
    if (['queued', 'claimed', 'processing', 'generated'].includes(result.status)) watchComment(id);
  } catch {
    commentStatus.textContent = '送信結果を確認できませんでした。同じ内容のまま再送して確認できます。';
  } finally {
    postingComment = false;
    commentInput.readOnly = false;
    commentControls();
  }
});

const micButton = document.querySelector('#mic');
function volumeControl(id, endpoint, field, {muteAt, live = false} = {}) {
  const slider = document.getElementById(id);
  const label = document.getElementById(id + '-value');
  const error = document.getElementById(id + '-error');
  let revision = 0, saving = false, pending = null, timer = null;
  function show(db) {
    slider.value = String(db);
    label.value = db === muteAt ? '消音' : db + ' dB';
    slider.setAttribute('aria-valuetext', label.value);
  }
  async function save() {
    clearTimeout(timer);
    timer = null;
    pending = slider.valueAsNumber;
    revision++;
    if (saving) return;
    saving = true;
    try {
      while (pending !== null) {
        const db = pending;
        pending = null;
        try {
          const response = await fetch(endpoint, {
            method: 'POST', headers: {...headers, 'Content-Type': 'application/json'},
            body: JSON.stringify({[field]: db}), signal: AbortSignal.timeout(4000)
          });
          if (!response.ok) throw new Error();
          error.textContent = '';
        } catch {
          error.textContent = '音量の変更を確認できませんでした。';
        }
      }
    } finally {
      saving = false;
      revision++;
    }
  }
  slider.oninput = () => {
    show(slider.valueAsNumber);
    revision++;
    if (live && timer === null) timer = setTimeout(save, 100);
  };
  slider.onchange = () => {
    show(slider.valueAsNumber);
    return save();
  };
  return {
    get revision() { return revision; },
    sync(db, requestedRevision) {
      slider.disabled = !Number.isFinite(db);
      if (!slider.disabled && requestedRevision === revision && !saving && timer === null && !slider.matches(':active')) show(db);
    }
  };
}

const hostVolume = volumeControl('host-volume', '/v1/host/mic/volume', 'host_trim_db');
const bgmVolume = volumeControl('bgm-volume', '/v1/host/bgm/volume', 'volume_db', {muteAt: -60, live: true});
const bgmTrack = document.querySelector('#bgm-track');
const talkMode = document.querySelector('#talk-mode');
const record = document.querySelector('#record'), monitor = document.querySelector('#monitor');
const transportStatus = document.querySelector('#transport-status');
const chatStatus = document.querySelector('#chat-status');
const chatStates = {connecting: '接続中', reading: '接続済み', reconnecting: '再接続中', failed: '接続エラー', stopped: '終了'};
const transportStates = {connecting: '接続中', waiting_keyframe: 'キーフレーム待ち', retry_wait: '再接続待ち',
  writing: 'RTMPSに書き込み中', failed: '停止', closed: '終了', stopped_during_recovery: '再接続中に終了',
  stopped_without_media: '送出前に終了'};
const notice = document.querySelector('#notice'), caption = document.querySelector('#caption');
let mic, submitting = false, limit, dell = false;
const review = emotionReview(headers, () => !mic);
let playback, lastAudio, monitorChosen = false, monitorReset, nextSound = 0;
let sequencedMonitor = false, replyMonitor;
const sources = new Set();
let sessionChange = Promise.resolve();
const languageTabs = document.querySelector('#language-tabs');
const tabs = Array.from(languageTabs.querySelectorAll('[role=tab]'));
const conversation = document.querySelector('#conversation');
let hostLanguage, languageRequest = 0, switching = false;

function showLanguage(state) {
  hostLanguage = state.host_language;
  if (!state.conversation_language) return;
  for (const tab of tabs) {
    const selected = tab.dataset.language === state.conversation_language;
    tab.setAttribute('aria-selected', String(selected));
    tab.tabIndex = selected ? 0 : -1;
    if (selected) conversation.setAttribute('aria-labelledby', tab.id);
  }
}

async function selectLanguage(tab) {
  if (switching || tab.dataset.language === hostLanguage) return;
  switching = true;
  languageRequest++;
  const error = document.querySelector('#language-error');
  error.textContent = '';
  try {
    const response = await fetch('/v1/host/language', {
      method: 'POST', headers: {...headers, 'Content-Type': 'application/json'},
      body: JSON.stringify({language: tab.dataset.language}), signal: AbortSignal.timeout(4000)
    });
    if (!response.ok) throw new Error();
    showLanguage(await response.json());
  } catch {
    error.textContent = '会話言語を切り替えられませんでした。もう一度選んでください。';
  } finally {
    languageRequest++;
    switching = false;
  }
}
for (const tab of tabs) {
  tab.onclick = () => selectLanguage(tab);
  tab.onkeydown = event => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    if (switching) return;
    const next = event.key === 'Home' ? tabs[0] : event.key === 'End' ? tabs.at(-1) : tabs.find(other => other !== tab);
    next.focus();
    selectLanguage(next);
  };
}

function controls() {
  talkMode.disabled = Boolean(mic);
  record.hidden = talkMode.value === 'auto';
  micButton.disabled = !limit;
  const label = dell ? 'Dellマイク' : 'マイク';
  micButton.textContent = mic?.session ? label + 'をミュート' : mic ? '接続を中止' : label + 'をオン';
  micButton.setAttribute('aria-pressed', String(Boolean(mic?.session)));
  record.disabled = !mic?.session || Boolean(mic?.question?.ending) || submitting;
  record.textContent = mic?.question ? '発言を確定' : 'Rayに話しかける';
  record.setAttribute('aria-pressed', String(Boolean(mic?.question)));
}
talkMode.onchange = controls;
controls();

function recognitionMessage(code) {
  const messages = {
    AUDIO_SILENCE: 'マイクの入力音量が小さいようです。',
    HOST_NO_VOICE: '発話区間を検出できませんでした。',
    HOST_SPEECH_UNCLEAR: '音声を言葉として読み取れませんでした。',
    STT_NO_FINAL_TRANSCRIPT: 'クラウド音声認識で言葉を聞き取れませんでした。',
    STT_SESSION_LIMIT: 'この起動で使える音声認識の回数に達しました。',
    STT_MONTHLY_AUDIO_LIMIT: '今月の音声認識の利用上限に達しました。',
    HOST_LANGUAGE_UNCERTAIN: '発言の言語を判別できませんでした。',
    HOST_MIC_BUSY: '先の発言を処理中です。'
  };
  return messages[code] || code;
}

function closeSession(session) {
  return fetch('/v1/host/mic/mute', {
    method: 'POST', keepalive: true, body: '{}',
    headers: {...headers, 'Content-Type': 'application/json', 'X-Mic-Session': session},
    signal: AbortSignal.timeout(1000)
  }).catch(() => {});
}

function changeSession(operation) {
  const result = sessionChange.then(operation);
  sessionChange = result.catch(() => {});
  return result;
}

function mute(input, message) {
  review?.refresh();
  if (mic !== input) return;
  mic = null;
  input.captureReady?.();
  clearTimeout(input.question?.timer);
  input.question = input.pending = null;
  clearInterval(input.watchdog);
  input.upload?.abort();
  for (const track of input.stream?.getTracks() ?? []) {
    track.enabled = false;
    track.stop();
  }
  if (input.node) {
    input.node.port.onmessage = null;
    input.node.disconnect();
  }
  if (input.context && input.context.state !== 'closed') input.context.close().catch(() => {});
  if (input.session) changeSession(() => closeSession(input.session));
  controls();
  notice.textContent = message;
}

async function sendPackets(input) {
  if (input.upload) return;
  const upload = new AbortController();
  input.upload = upload;
  try {
    while (input.pending && mic === input) {
      const {samples, sequence, endTime} = input.pending;
      input.pending = null;
      if (input.context.currentTime - endTime > .25) continue;
      const response = await fetch('/v1/host/mic/pcm', {
        method: 'POST', body: samples, signal: AbortSignal.any([upload.signal, AbortSignal.timeout(900)]),
        headers: {...headers, 'Content-Type': 'application/octet-stream',
                  'X-Mic-Session': input.session, 'X-Mic-Sequence': String(sequence)}
      });
      if (!response.ok) throw new Error('mic upload');
    }
  } catch {
    if (mic === input) mute(input, '接続が途切れたためミュートしました。マイクをオンにすると再接続します。');
  } finally {
    input.upload = null;
  }
}

async function claimSession(input) {
  await changeSession(async () => {
    if (mic !== input) return;
    const response = await fetch(input.automatic ? '/v1/host/mic/open-auto' : '/v1/host/mic/open', {
      method: 'POST', body: '{}', headers: {...headers, 'Content-Type': 'application/json',
                                           'X-Mic-Echo-Cancelled': input.echoCancelled ? '1' : '0'},
      signal: AbortSignal.timeout(dell ? 12000 : 1500)
    });
    const result = await response.json();
    if (!response.ok) throw new Error(response.status === 409 ? '別の画面でマイクがオンです。' : result.error);
    if (mic !== input) { await closeSession(result.session); return; }
    input.session = result.session;
  });
}

async function dellRequest(input, action, extra = {}, timeout = 1500) {
  const response = await fetch('/v1/host/mic/' + action, {
    method: 'POST', body: '{}', signal: AbortSignal.timeout(timeout),
    headers: {...headers, 'Content-Type': 'application/json', 'X-Mic-Session': input.session, ...extra}
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error);
}

async function renewDell(input) {
  if (mic !== input) return;
  try {
    await dellRequest(input, 'heartbeat');
    if (mic === input) input.watchdog = setTimeout(() => renewDell(input), 550);
  } catch {
    mute(input, 'Dellマイクの接続が切れたためミュートしました。');
  }
}

async function openMic() {
  review?.stop();
  const input = {sequence: 0, automatic: talkMode.value === 'auto'};
  if (input.automatic && !monitorChosen && !playback) monitor.click();
  mic = input;
  controls();
  notice.textContent = 'マイクを接続中…';
  try {
    if (dell) {
      await claimSession(input);
      if (mic !== input) return;
      controls();
      notice.textContent = 'Dellマイク入力中';
      renewDell(input);
      return;
    }
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {channelCount: 1, echoCancellation: true}, video: false
    });
    if (mic !== input) { stream.getTracks().forEach(track => track.stop()); return; }
    input.stream = stream;
    const track = stream.getAudioTracks()[0];
    const echo = track.getSettings?.().echoCancellation;
    input.echoCancelled = echo === true || echo === 'all';
    track.onended = () => mute(input, 'マイクが切断されたためミュートしました。');
    const context = input.context = new AudioContext({sampleRate: 48000});
    await context.audioWorklet.addModule('/mic-stream.js');
    await context.resume();
    if (mic !== input) return;
    const source = context.createMediaStreamSource(stream);
    const node = input.node = new AudioWorkletNode(context, 'ravora-mic-stream', {
      processorOptions: {chunk_ms: 100}
    });
    const silent = context.createGain();
    silent.gain.value = 0;
    let firstPacket;
    const captureStarted = new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('マイク入力が開始されませんでした。')), 5000);
      input.captureReady = () => { clearTimeout(timer); resolve(); input.captureReady = null; };
    });
    node.onprocessorerror = () => mute(input, 'マイク入力エラーのためミュートしました。');
    function queuePacket(data) {
      const sequence = input.sequence++;
      if (context.currentTime - data.endTime > .25) return;
      input.lastPacket = performance.now();
      const question = input.question;
      if (question) {
        const start = data.endTime - data.samples.length / context.sampleRate;
        const index = time => Math.max(0, Math.min(data.samples.length, Math.round((time - start) * context.sampleRate)));
        const first = index(question.start);
        const last = index(question.end);
        if (last > first) question.chunks.push(data.samples.subarray(first, last));
        if (data.endTime >= question.end) finishQuestion(input);
      }
      input.pending = {sequence, samples: data.samples, endTime: data.endTime};
      sendPackets(input);
    }
    node.port.onmessage = ({data}) => {
      if (mic !== input || data.kind !== 'pcm') return;
      if (input.session) {
        queuePacket(data);
      } else if (context.currentTime - data.endTime <= .25) {
        firstPacket = data;
        input.captureReady?.();
      }
    };
    context.onstatechange = () => {
      if (mic === input && context.state !== 'running') mute(input, '音声入力が停止したためミュートしました。');
    };
    source.connect(node).connect(silent).connect(context.destination);
    // Start the server's packet clock only when this device is delivering PCM.
    await captureStarted;
    if (mic !== input) return;
    await claimSession(input);
    if (mic !== input) return;
    input.lastPacket = performance.now();
    if (firstPacket && input.sequence === 0) queuePacket(firstPacket);
    firstPacket = null;
    input.watchdog = setInterval(() => {
      if (performance.now() - input.lastPacket > 1500) mute(input, 'マイク入力が途切れたためミュートしました。');
    }, 500);
    controls();
    notice.textContent = 'マイク配信中';
  } catch (error) {
    mute(input, 'マイクはミュートです。' + error.message);
  }
}

micButton.onclick = () => mic ? mute(mic, 'マイクはミュートです。') : openMic();
window.addEventListener('pagehide', event => {
  if (mic) mute(mic, 'マイクはミュートです。');
  if (!event.persisted) replyMonitor?.stop();
});

async function questionWave(chunks) {
  const length = chunks.reduce((n, chunk) => n + chunk.length, 0);
  const render = new OfflineAudioContext(1, Math.ceil(length / 3), 16000);
  const source = render.createBufferSource();
  source.buffer = render.createBuffer(1, length, 48000);
  const channel = source.buffer.getChannelData(0);
  let i = 0;
  for (const chunk of chunks) for (const sample of chunk) channel[i++] = sample / 32768;
  source.connect(render.destination);
  source.start();
  const samples = (await render.startRendering()).getChannelData(0);
  const bytes = new ArrayBuffer(44 + samples.length * 2), view = new DataView(bytes);
  const label = (offset, text) => [...text].forEach((ch, n) => view.setUint8(offset + n, ch.charCodeAt(0)));
  label(0, 'RIFF'); view.setUint32(4, bytes.byteLength - 8, true); label(8, 'WAVE'); label(12, 'fmt ');
  view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, 1, true);
  view.setUint32(24, 16000, true); view.setUint32(28, 32000, true); view.setUint16(32, 2, true);
  view.setUint16(34, 16, true); label(36, 'data'); view.setUint32(40, samples.length * 2, true);
  samples.forEach((value, n) => view.setInt16(44 + n * 2, Math.max(-32768, Math.min(32767, Math.round(value * 32768))), true));
  return bytes;
}

async function finishQuestion(input) {
  const {chunks, language} = input.question;
  input.question = null;
  if (chunks.reduce((n, chunk) => n + chunk.length, 0) < 9600) {
    controls(); notice.textContent = '発言が短すぎます。'; return;
  }
  submitting = true;
  controls();
  notice.textContent = '発言を音声認識中';
  try {
    const response = await fetch('/v1/host/question', {
      method: 'POST', body: await questionWave(chunks),
      headers: {...headers, 'Content-Type': 'audio/wav', 'X-Input-ID': crypto.randomUUID().replaceAll('-', ''),
                'X-Host-Language': language}
    });
    const result = await response.json();
    if (mic === input) notice.textContent = response.ok ? 'Rayへの発言を受け付けました。マイク配信中' : recognitionMessage(result.error);
  } catch {
    if (mic === input) notice.textContent = '発言の送信結果を確認できませんでした。';
  } finally {
    submitting = false;
    controls();
  }
}

async function dellQuestion(input) {
  const starting = !input.question;
  submitting = true;
  clearTimeout(input.question?.timer);
  controls();
  try {
    if (starting) {
      await dellRequest(input, 'question/start');
      if (mic !== input) return;
      input.question = {timer: setTimeout(() => dellQuestion(input), limit * 1000)};
      notice.textContent = 'Dellマイクで話し、話し終えたら「発言を確定」を押してください。';
    } else {
      input.question = null;
      notice.textContent = '発言を音声認識中';
      await dellRequest(input, 'question/finish', {'X-Input-ID': crypto.randomUUID().replaceAll('-', '')}, 90000);
      if (mic === input) notice.textContent = 'Rayへの発言を受け付けました。';
    }
  } catch (error) {
    if (mic === input) notice.textContent = '発言を受け付けられませんでした。' + recognitionMessage(error.message);
  } finally {
    submitting = false;
    controls();
  }
}

record.onclick = () => {
  if (!mic?.session || submitting) return;
  if (dell) { dellQuestion(mic); return; }
  if (mic.question) {
    mic.question.end = Math.min(mic.question.end, mic.context.currentTime);
    mic.question.ending = true;
    controls();
  }
  else {
    const start = mic.context.currentTime;
    mic.question = {start, end: start + limit, chunks: [], language: hostLanguage};
    notice.textContent = 'Rayに話しかけています。話し終えたら発言を確定してください。';
    controls();
  }
};

monitor.onclick = async () => {
  monitorChosen = true;
  if (playback) {
    replyMonitor?.stop();
    replyMonitor = null;
    const old = playback; playback = null;
    await old.close(); sources.clear(); nextSound = 0;
    monitor.textContent = '返答モニターを有効化';
  } else {
    const output = new AudioContext({sampleRate: 48000});
    playback = output;
    try {
      await output.resume();
      if (sequencedMonitor) {
        const {ReplyMonitor} = await import('./live-monitor.js');
        if (playback !== output) return;
        replyMonitor = new ReplyMonitor(output, headers);
        replyMonitor.poll();
      }
      monitor.textContent = '返答モニターを消音';
    } catch {
      if (playback === output) { playback = null; await output.close(); }
      notice.textContent = '返答モニターを有効化できませんでした。もう一度押してください。';
    }
  }
  lastAudio = null;
  monitor.setAttribute('aria-pressed',String(Boolean(playback)));
};
async function update() {
  try {
    const revision = languageRequest;
    const trimRevision = hostVolume.revision, bgmRevision = bgmVolume.revision;
    const response = await fetch('/v1/status', {headers});
    if (!response.ok) { commentConnected = false; commentControls(); notice.textContent = '起動時に表示された操作URLを開いてください'; return; }
    const state = await response.json();
    commentConnected = true; commentControls();
    sequencedMonitor = state.monitor_protocol === 'sequence_v1';
    hostVolume.sync(state.host_trim_db, trimRevision);
    bgmVolume.sync(state.bgm?.available ? state.bgm.volume_db : null, bgmRevision);
    bgmTrack.textContent = !state.bgm ? '未設定' : !state.bgm.available ? '再生できる曲がありません'
      : [state.bgm.track, state.bgm.failed_tracks ? '再生できない曲をスキップ' : ''].filter(Boolean).join(' · ');
    if (state.transport) {
      const {state: phase, attempts, error} = state.transport;
      const waiting = phase === 'writing' && state.transport.last_mux_age_seconds >= 2;
      const label = '配信送出　' + (waiting ? '書き込み待ち' : transportStates[phase] || phase)
        + (attempts > 1 ? '（接続試行 ' + attempts + ' 回）' : '') + (error ? '　' + error : '');
      if (transportStatus.textContent !== label) transportStatus.textContent = label;
      transportStatus.hidden = false;
    }
    if (['twitch_eventsub_websocket', 'twitch_irc'].includes(state.chat?.transport)) {
      const {status, code, counts} = state.chat;
      const route = state.chat.transport === 'twitch_irc' ? '（IRC予備で受信中）'
        : state.chat.irc?.status === 'reading' ? '（IRC予備接続済み）'
        : state.chat.irc?.status === 'authorization_required' ? '（IRC予備は要認可）' : '';
      const label = 'Twitchチャット　' + (chatStates[status] || status) + route
        + '（受付 ' + (counts?.queued || 0) + ' 件）' + (code ? '　' + code : '');
      if (chatStatus.textContent !== label) chatStatus.textContent = label;
      chatStatus.hidden = false;
    }
    if (revision === languageRequest && !switching) showLanguage(state);
    if (!limit) {
      if (state.reply_mode === 'cloud' && state.conversation_language) {
        languageTabs.hidden = false;
        conversation.setAttribute('role', 'tabpanel');
      }
      document.querySelector('#reply-mode').textContent = state.reply_mode === 'offline'
        ? '音声テスト用の英語定型文' : 'Rayの会話モード';
      limit = state.max_mic_seconds; dell = state.mic_source === 'dell'; controls(); monitor.disabled = false; }
    if (mic?.automatic && mic.session && state.handsfree) {
      const {state: phase, result} = state.handsfree;
      const messages = {speaking: '聞いています…', transcribing: '発言を認識中…', playback: 'Rayが話しています。マイク音声は録画中です。'};
      const last = result && result !== 'received' ? recognitionMessage(result) + ' ' : '';
      const message = messages[phase] || last + '声を待っています。';
      if (notice.textContent !== message) notice.textContent = message;
    }
    if (state.conversation_paused || (state.last_error && !state.stage.speaker && !state.stage.thinking))
      notice.textContent = '返答を生成できませんでした。' + (state.conversation_paused || state.last_error);
    caption.textContent = [state.stage.host_caption && 'HOST ' + state.stage.host_caption, state.stage.speaker, state.stage.caption].filter(Boolean).join('　');
    const name = state.monitor_audio, output = playback;
    if (sequencedMonitor) {
      replyMonitor?.invalidate(state.monitor_reset);
      return;
    }
    if (monitorReset !== state.monitor_reset) {
      for (const source of sources) source.stop();
      sources.clear(); nextSound = 0; monitorReset = state.monitor_reset;
    }
    if (output && name !== lastAudio) {
      lastAudio = name;
      if (name) {
        const received = performance.now();
        const audio = await fetch('/v1/monitor/' + name, {headers});
        if (audio.ok) {
          const data = await output.decodeAudioData(await audio.arrayBuffer());
          const lag = state.monitor_offset_seconds + (performance.now() - received) / 1000;
          // Normal polling observes an utterance just after onset. Play its first
          // syllable and let the preceding clip finish. Seek only on a late join.
          const offset = lag < .6 ? 0 : lag;
          if (playback === output && offset < data.duration) {
            const playing = output.createBufferSource();
            sources.add(playing); playing.onended = () => sources.delete(playing);
            playing.buffer = data;
            playing.connect(output.destination);
            const start = Math.max(output.currentTime, nextSound);
            playing.start(start, offset);
            nextSound = start + data.duration - offset;
          }
        }
      }
    }
  } catch { commentConnected = false; commentControls(); notice.textContent = '配信バックエンドとの接続を確認してください'; }
  finally { setTimeout(update, 150); }
}
update();
