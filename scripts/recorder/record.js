'use strict'
const el = id => document.getElementById(id)
const secret = location.hash.slice(1) || sessionStorage.getItem('recording')
history.replaceState(null, '', '/')
if (secret) sessionStorage.setItem('recording', secret)
let take = '', index = 0, preview = '', timer, waiting = false, epoch = 0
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
  const [,style,line,seconds] = data.items[index]
  el('step').textContent = (index+1)+' / '+data.items.length+'　上限 '+seconds+'秒'
  el('style').textContent = style
  el('line').textContent = line
  el('line').className = line.length > 70 ? 'long' : ''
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
  el('clock').textContent = data.seconds.toFixed(1)+' 秒'
  el('peak').textContent = idle ? '' : (stats.peak_dbfs ?? data.peak)+' dBFS'
  el('level').value = stats.peak_dbfs ?? data.peak
  el('start').hidden = !idle
  el('stop').hidden = state !== 'recording'
  el('save').hidden = el('discard').hidden = el('player').hidden = !review
  el('msg').textContent = data.error || (stats.warnings||[]).join('　')
  if (idle || !el('list').children.length) {
    el('list').replaceChildren(...items.map((item,i) => {
      const button = document.createElement('button')
      button.textContent = (saved[i]?'✓ ':'')+String(i+1).padStart(2,'0')+'　'+item[1]
      if (saved[i]) button.className = 'done'
      button.onclick = () => { if (!waiting) {index=i; showLine(data)} }
      return button
    }))
    el('list').children[index].scrollIntoView({block:'nearest'})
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
window.addEventListener('pagehide',()=>{clearTimeout(timer);if(take && !preview) api('cancel',true).catch(()=>{})})
send('status')
