// 操作者が開いたときだけ原文を表示する。音声は再生操作まで取得しない。
export function emotionReview(headers, canPlay) {
  const panel = document.getElementById('emotion-review');
  if (!panel) return;
  const element = (tag, text = '') => {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
  };
  const heading = element('summary', 'Voice cues');
  const status = element('output');
  status.setAttribute('role', 'status');
  const cards = element('div');
  let busy = false, player, url, timer, disabled = false;
  const time = stamp => new Date(stamp * 1000).toLocaleString('ja-JP', {
    month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', timeZone: 'Asia/Tokyo'
  });
  function stop() {
    player?.pause();
    if (url) URL.revokeObjectURL(url);
    player?.remove();
    url = player = null;
  }
  function button(text, action) {
    const node = element('button', text);
    node.type = 'button';
    node.onclick = action;
    return node;
  }
  function render({pending, learned, pending_count, learned_count, labels, error, unavailable}) {
    panel.hidden = false;
    heading.textContent = 'Voice cues · pending ' + (pending_count ?? pending.length) +
      ' · learned ' + (learned_count ?? learned.length) + ' total' + (unavailable ? ' · classifier unavailable' : '');
    cards.replaceChildren();
    if (!panel.open || !pending) return;
    if (error) cards.append(element('p', 'Some samples could not be saved. You can keep talking.'));
    if (!pending.length) cards.append(element('p', 'No samples to review.'));
    for (const item of pending) {
      const card = element('article');
      const top = element('div');
      const reason = item.pair.length ? 'Suggestions · ' + item.pair.map(k => labels[k]).join(' / ') : 'Voice change detected, classification pending';
      top.append(element('small', time(item.time) + '　' + reason));
      if (item.audio) top.append(button('Listen again', () => request('audio', item.id, '', top)));
      card.append(top, element('p', item.text));
      const actions = element('div');
      for (const k of new Set([...item.pair, ...Object.keys(labels)])) {
        const choice = button(labels[k], () => request('set', item.id, k));
        if (item.pair.includes(k)) choice.className = 'suggested';
        actions.append(choice);
      }
      actions.append(button('Skip', () => request('forget', item.id)));
      card.append(actions);
      cards.append(card);
    }
    if (learned.length) {
      const history = element('details');
      history.append(element('summary', 'Change or remove label'));
      for (const item of learned) {
        const line = element('div'), choice = element('select');
        choice.setAttribute('aria-label', time(item.time) + ' correction');
        for (const [key, name] of Object.entries(labels)) choice.add(new Option(name, key, false, key === item.label));
        line.append(element('small', time(item.time)), choice,
          button('Change', () => request('set', item.id, choice.value)),
          button('Remove from training', () => request('forget', item.id)));
        history.append(line);
      }
      cards.append(history);
    }
  }
  async function request(action = panel.open ? 'list' : 'counts', key = '', label = '', target) {
    if (busy || disabled) return;
    busy = true;
    cards.inert = true;
    stop();
    status.textContent = '';
    try {
      if (action === 'audio' && !canPlay()) {
        status.textContent = 'Stop the microphone before listening again.';
        return;
      }
      const res = await fetch('/v1/host/emotion-review', {
        method: 'POST', headers: {...headers, 'Content-Type': 'application/json'}, cache: 'no-store',
        body: JSON.stringify({action, key, label}), signal: AbortSignal.timeout(4000)
      });
      if (res.status === 404) { disabled = true; panel.hidden = true; return; }
      if (!res.ok) throw new Error();
      const value = await res.json();
      if (action === 'audio') {
        if (!panel.open || !canPlay()) return;
        url = URL.createObjectURL(new Blob([Uint8Array.from(atob(value.audio), c => c.charCodeAt(0))], {type:'audio/wav'}));
        player = new Audio(url);
        player.controls = true;
        target.append(player);
        await player.play();
      } else {
        render(value);
        if (action === 'set') status.textContent = 'Saved. This label can help classify similar samples.';
        if (action === 'forget') status.textContent = 'This sample will be excluded from training.';
      }
    } catch {
      panel.hidden = false;
      status.textContent = 'Could not confirm this sample. Refresh and check again.';
    } finally {
      cards.inert = false;
      busy = false;
      if (action === 'counts' && panel.open) request();
    }
  }
  panel.append(heading, element('p', 'Review up to three uncertain samples per day. Choose one label or skip. Unreviewed samples expire after seven days.'),
    button('Refresh', () => request()), status, cards);
  panel.ontoggle = () => {
    if (panel.open) request();
    else { stop(); cards.replaceChildren(); }
  };
  window.addEventListener('pagehide', stop);
  request();
  return {stop, refresh() {
    clearTimeout(timer);
    timer = setTimeout(() => { if (!panel.open) request(); }, 1200);
  }};
}
