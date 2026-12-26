'use strict'
const el = id => document.getElementById(id)
const secret = location.hash.slice(1) || sessionStorage.getItem('recording')
history.replaceState(null, '', '/')
if (secret) sessionStorage.setItem('recording', secret)
let take = '', index = 0, preview = '', timer, waiting = false, epoch = 0
let shownIndex = -1, shownTake = ''
async function api(cmd, background=false) {
  const res = await fetch('/record', {
    method:'POST', cache:'no-store', keepalive:background,
    headers:{Authorization:'Bearer '+secret,'Content-Type':'application/json'},
    body:JSON.stringify({cmd,index,take})
  })
  if (!res.ok) throw new Error(res.status === 401 ? '端末に表示された専用URLを開いてください。' : '操作を確認できません。再読み込みしてください。')
  return cmd === 'audio' ? res.blob() : res.json()
}
function showLine(data) {
  const [label,style,line,seconds] = data.items[index]
  const course = data.course
  if (shownIndex !== index) {
    shownIndex = index
    el('step').textContent = (index+1)+' / '+data.items.length+'　上限 '+seconds+'秒'
    el('style').textContent = style
    el('line').textContent = line
    el('line').className = line.length > 70 ? 'long' : ''
    if (course) {
      document.body.classList.add('ten')
      el('device').textContent = '配信マイク　／　約10分'
      el('style').textContent = course.labels[label]+'　·　'+style
      el('step').textContent = (index+1)+' / 12　目安 '+course.estimated[index]+'秒'
      el('ray').hidden = el('instruction').hidden = false
      el('ray').textContent = course.cues[index]
      el('instruction').textContent = index < course.reading_count
        ? '下の返事だけを、いつもの話し方で。改行でひと呼吸。'
        : 'ここからは自分の言葉で。下の例をそのまま使っても大丈夫です。'
      el('line').replaceChildren(...line.split('\n').map(text => {
        const row = document.createElement('span')
        row.textContent = text
        return row
      }))
      el('hint').textContent = '配信・通話側のマイクをミュートしてから開始。「録音中」が出たらお話しください。100秒で自動停止します。保存後はいつでも中断できます。'
      el('save').textContent = 'ラベルなしで保存'
      el('discard').textContent = '録り直す'
      if (window.scrollY > 0) document.querySelector('section').scrollIntoView({block:'start'})
    } else {
      el('hint').textContent = '基本は18本、19番以降は任意です。「録音中」が出てから、本文だけを読んでください。台詞は収録用の創作です。保存するまではメモリ上で試聴できます。'
    }
  }
  if (course && data.state === 'idle') {
    el('start').textContent = data.saved[index] ? '別テイクを録音' : '録音開始'
  }
  for (const [j,b] of Array.from(el('list').children).entries()) {
    b.setAttribute('aria-current', String(index === j))
    b.disabled = data.state !== 'idle'
  }
}
function render(data) {
  const {state,items,saved,stats} = data
  const idle = state === 'idle', review = state === 'review'
  const done = saved.filter(Boolean).length
  el('count').textContent = done+' / '+items.length
  el('progress').max = items.length
  el('progress').value = done
  el('state').textContent = {idle:done === items.length?'全項目を保存しました':'マイク停止中',starting:'準備中',recording:'● 録音中',review:'停止済み ・ 試聴できます'}[state]
  el('state').className = state === 'recording' ? 'live' : ''
  el('clock').textContent = (state === 'recording' ? '● 録音中　' : '')+data.seconds.toFixed(1)+' 秒'
  el('peak').textContent = idle ? '' : (stats.peak_dbfs ?? data.peak)+' dBFS'
  el('level').value = stats.peak_dbfs ?? data.peak
  el('start').hidden = !idle
  el('stop').hidden = state !== 'recording'
  el('save').hidden = el('discard').hidden = el('player').hidden = !review
  el('msg').textContent = data.error || (stats.warnings||[]).join('　')
  if (data.course) {
    const seconds = Math.round(data.course.duration.reduce((a,b) => a+b, 0))
    el('total').hidden = false
    el('total').textContent = '保存済み　'+Math.floor(seconds/60)+'分'+String(seconds%60).padStart(2,'0')+'秒'
    el('feeling').hidden = el('confirm').hidden = !review
    if (review && shownTake !== data.take) {
      shownTake = data.take
      const initial = items[index][0]
      el('label').replaceChildren(...Object.entries(data.course.labels).map(([key,title]) =>
        new Option(title, key, false, key === initial)))
      el('confirm').disabled = !stats.spans.length || stats.peak_dbfs <= -85
      el('label').onchange = () => {
        el('confirm').textContent = '「'+data.course.labels[el('label').value]+'」で保存して次へ'
      }
      el('label').onchange()
    }
  }
  if (idle || !el('list').children.length) {
    el('list').replaceChildren(...items.map((item,i) => {
      const button = document.createElement('button')
      button.textContent = (saved[i]?'✓ ':'')+String(i+1).padStart(2,'0')+'　'+item[1]
      if (data.course) {
        const tag = document.createElement('small')
        tag.textContent = data.course.labels[item[0]]
        button.append(tag)
      }
      if (saved[i]) button.className = 'done'
      button.onclick = () => { if (!waiting) {index=i; showLine(data)} }
      return button
    }))
    const item = el('list').children[index]
    el('list').scrollTop = item.offsetTop - el('list').offsetTop - 70
  }
  showLine(data)
}
async function send(cmd) {
  if (waiting && cmd !== 'status') return
  clearTimeout(timer)
  const seq = ++epoch
  waiting = cmd !== 'status'
  try {
    const data = await api(cmd)
    if (seq !== epoch) return
    take=data.take
    index=data.index
    if (data.state !== 'review' && preview) {
      el('player').pause()
      el('player').removeAttribute('src')
      el('player').load()
      URL.revokeObjectURL(preview)
      preview=''
    }
    if (data.state === 'review' && !preview) {
      preview=URL.createObjectURL(await api('audio'))
      el('player').src=preview
    }
    render(data)
    el('start').disabled=false
    if (['starting','recording'].includes(data.state)) timer=setTimeout(()=>send('status'),300)
  } catch(error) {
    if (seq === epoch) {
      el('msg').textContent=error.message
      el('state').textContent='接続を確認してください'
      for (const b of document.querySelectorAll('button')) b.disabled=true
    }
  } finally { if (seq === epoch) waiting=false }
}
for (const cmd of ['start','stop','save','discard']) el(cmd).onclick=()=>{
  if (!el(cmd).hidden) send(cmd)
}
el('confirm').onclick = () => {
  if (!el('confirm').hidden) send('label/'+el('label').value)
}
window.addEventListener('keydown', event => {
  if (event.code !== 'Escape' || event.repeat || el('stop').hidden) return
  send('stop')
})
window.addEventListener('pagehide',()=>{clearTimeout(timer);if(take && !preview) api('cancel',true).catch(()=>{})})
send('status')
