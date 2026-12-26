// 画面の時計だけで進む。一発話ごとに破棄し、音声の開始・停止は一切指示しない。
const clamp = x => Math.min(1, Math.max(0, x));
const ease = x => clamp(x) ** 2 * (3 - 2 * clamp(x));
const pulse = (age, rise, fall) => ease(age / rise) * (1 - ease((age - rise) / fall));
const faces = new Set(['neutral', 'joy', 'surprise', 'concerned', 'thinking']);
const opposite = (a, b) => (a === 'joy' && b === 'concerned') || (a === 'concerned' && b === 'joy');

export function createListeningFace(mode, previousPose = null, continuedAt = 0) {
  if (!['sound','standard','early','preview'].includes(mode)) return null;
  let phase = 'idle', since = -Infinity, pauseAt = -Infinity, resumedAt = -Infinity;
  let softAt = -Infinity, nodAt = -Infinity, thinkAt = -Infinity, returning = null;
  let pauseDue = Infinity, thinkDue = Infinity, willNod = false, sealed = false;
  let replyAt = -Infinity, pcmAt = -Infinity, startedAt = Infinity;
  let rank = 0, name = 'neutral', strength = 0, origin = 'none', changed = -Infinity, deferred;

  if (previousPose) {
    // 話し直しは既に発声中。旧入力の終話・表情・再生の状態は引き継がない。
    phase = 'listening';
    resumedAt = continuedAt;
    const {contact, nod, soften, thinking, glance, tilt, blink, breath} = previousPose;
    returning = {at:continuedAt, from:{contact, nod, soften, thinking, glance, tilt, blink, breath}};
  }

  // 同じ表情の強さは更新可。確定した訂正や逆向きの表情は古い顔を先に解く。
  function select(next, amount, source, now, invalidate = false) {
    deferred = null;
    if (!faces.has(next)) return;
    if (next !== name && name !== 'neutral' && now - changed < 800 && !invalidate) {
      deferred = {next, amount, source, due: changed + 800};
      if (opposite(name, next) || next === 'neutral') {
        name = 'neutral'; strength = 0; origin = 'none';
      }
      return;
    }
    // 音の間から既に考える顔を出していれば、同じ判定は強さだけの変更。
    const alreadyThinking = phase === 'thinking' && name === 'neutral' && next === 'thinking';
    if (next !== name) changed = alreadyThinking ? Math.max(thinkAt, changed) : now;
    name = next;
    strength = next === 'neutral' ? 0 : amount;
    origin = source;
  }
  function leaveThink(now) {
    if (phase !== 'thinking') return;
    const {thinking, glance, tilt, blink} = sample(now);
    returning = {at:now, from:{thinking, glance, tilt, blink}};
  }
  function pause(now, nod) {
    if (phase !== 'listening') return;
    phase = 'receiving'; pauseAt = now;
    if (softAt <= resumedAt) softAt = now;
    if (nod) nodAt = now;
  }
  function think(now) {
    if (phase !== 'receiving') return;
    phase = 'thinking'; thinkAt = now;
  }
  function advance(now) {
    if (now >= pauseDue) { pause(pauseDue, willNod); pauseDue = Infinity; }
    if (now >= thinkDue) { think(thinkDue); thinkDue = Infinity; }
    if (deferred && now >= deferred.due) {
      const {next, amount, source, due} = deferred;
      select(next, amount, source, due);
    }
    // 冒頭一度だけの判定を、何十秒も続く話の結論にしない。
    // 終わりの間に入ったら維持し、話し続けていれば聞く顔へ戻す。
    if (phase === 'listening' && origin === 'partial' && name !== 'neutral' &&
        !deferred && now - changed >= 2400) select('neutral', 0, 'none', now, true);
  }
  function withdraw(now) {
    if (origin === 'preview' || deferred?.source === 'preview')
      select('neutral', 0, 'none', now, true);
  }
  function signal(event, now) {
    if (phase === 'reply') return;
    advance(now);
    const cue = event.cue;
    if (cue === 'revise' && rank < 2) {
      select('neutral', 0, 'none', now, true);
    } else if (cue === 'withdraw') {
      withdraw(now);
    } else if (cue === 'preview') {
      // 仮案の笑顔だけで笑わない。JEVの有意な反応があればそちらを優先する。
      if (mode === 'preview' && rank < 2 && name === 'neutral' && !deferred &&
          ['receiving','thinking'].includes(phase) &&
          ['concerned','surprise','thinking'].includes(event.expression))
        select(event.expression, .22, 'preview', now);
    } else if (!sealed) {
      if (cue === 'attention' || cue === 'resume') {
        if (phase === 'idle') since = now;
        leaveThink(now);
        withdraw(now);
        phase = 'listening'; resumedAt = now;
      } else if (cue === 'soften' && phase === 'listening') {
        if (nodAt < resumedAt) nodAt = -Infinity;
        softAt = now;
      } else if (cue === 'pause') {
        pause(now, event.nod);
      } else if (cue === 'think') {
        think(now);
      } else if (cue === 'seal') {
        sealed = true;
        const quiet = Math.max(0, event.quiet_ms || 0);
        willNod = Boolean(event.nod);
        pauseDue = now + Math.max(0, 200 - quiet);
        thinkDue = now + Math.max(0, 600 - quiet);
        advance(now);
      }
    }
  }
  function reaction(event, now) {
    const order = event.phase === 'partial' ? 1 : event.phase === 'final' ? 2 : 0;
    if (phase === 'reply' || order <= rank || (mode === 'sound' && order !== 2)) return;
    advance(now);
    rank = order;
    const face = faces.has(event.face_reaction) ? event.face_reaction : 'neutral';
    if (order === 1 && face === 'neutral' && origin === 'preview') return;
    select(face, order === 1 ? .35 : .65, event.phase, now);
  }
  function reply(expression, now) {
    if (phase === 'reply') return;
    advance(now);
    leaveThink(now);
    phase = 'reply'; replyAt = now;
    pauseDue = thinkDue = Infinity;
    select(faces.has(expression) ? expression : 'neutral', .65, 'reply', now);
  }
  function sample(now) {
    advance(now);
    const active = phase !== 'idle' && phase !== 'reply';
    const release = active ? 1 : 1 - ease((now - replyAt) / 230);
    const contact = ease((now - since) / 130) * release;
    const sustained = phase === 'thinking';
    const thinking = sustained ? ease((now - thinkAt) / 200) : 0;
    const age = now - pauseAt;
    const resumed = resumedAt > softAt ? 1 - ease((now - resumedAt) / 140) : 1;
    // 息継ぎでは視線を正面に保ち、目元の動きの最後だけをゆっくり解く。
    const soften = (.7 * pulse(now - softAt, 95, 310) + .3 * pulse(now - softAt, 95, 1350)) *
      resumed * release;
    const nod = pulse(now - nodAt - 50, 165, 275) * resumed * release;
    const tilt = thinking * pulse(age - 1800, 360, 610);
    const glance = thinking * (1 - tilt);
    const inhaleAt = Number.isFinite(pcmAt) && pcmAt - replyAt > 450 ? pcmAt : replyAt;
    const breath = pulse(now - inhaleAt, 115, 235) * (1 - ease((now - startedAt) / 140));
    const blink = pulse(now - thinkAt, 65, 100) * release * (sustained ? 1 : 0);
    const pondering = sustained && name === 'neutral';
    const hold = active && !sustained && name === 'thinking';
    const pose = {phase, contact, nod, soften, thinking, glance, tilt, breath, blink,
      name: hold ? 'neutral' : pondering ? 'thinking' : name, strength: hold ? 0 : pondering ? .32 : strength,
      source: pondering ? 'pause' : origin};
    if (returning) {
      // 傾きと横向きを独立に戻す。傾きを先に消すと一瞬だけ横を向いてしまう。
      const t = ease((now - returning.at) / 200);
      if (t === 1) returning = null;
      else for (const key in returning.from) pose[key] = (1 - t) * returning.from[key] + t * pose[key];
    }
    return pose;
  }
  return {signal, reaction, reply, sample,
    pcm(now) { if (!Number.isFinite(pcmAt)) pcmAt = now; },
    start(now) { startedAt = now; if (phase !== 'reply') reply('neutral', now); }};
}

export function applyListeningMotion(motion, pose) {
  const away = pose.glance;
  motion.gazeX = (1 - pose.contact) * motion.gazeX + 3.9 * away;
  motion.gazeY = (1 - pose.contact) * motion.gazeY - 1.7 * away + .8 * pose.nod;
  motion.poseTurn += .19 * away;
  motion.poseTilt += .18 * pose.tilt;
  motion.headTilt += .009 * away + .026 * pose.tilt;
  motion.headY += 7 * pose.nod - 1.7 * pose.contact - 1.5 * pose.breath;
  motion.breath += 2.1 * pose.nod - 3.3 * pose.breath;
  motion.blink = Math.max(motion.blink, pose.blink, .16 * pose.soften);
}
