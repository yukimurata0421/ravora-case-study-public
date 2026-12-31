// Keep clip data and authorization in the conversation tab.
const limit=120000, rate=48000;
export function movieRecorder(key, binding, notify, source) {
  const panel=document.getElementById('movie-result');
  const indicator=document.getElementById('movie-indicator');
  const video=document.getElementById('movie-video');
  const save=document.getElementById('movie-download');
  const review=document.getElementById('movie-review');
  review.onclick=()=>panel.scrollIntoView({block:'center'});
  let job, href=save.getAttribute('href'), phase=href?'ready':'idle', lastMessage='';
  function status(next,message=''){
    phase=next;lastMessage=message;
    indicator.hidden=!['starting','recording','encoding'].includes(phase);
    indicator.textContent=phase==='encoding'?'Encoding MP4':'● Recording';
    report();
  }
  function report(){
    notify({state:'movie',phase,message:lastMessage,
      elapsed:job?.zero?Math.min(limit,Math.max(0,performance.now()-job.zero)):0});
  }
  function request(j,action,body=''){
    return fetch('/voice-movie/'+action,{method:'POST',cache:'no-store',redirect:'error',
      headers:{Authorization:'Bearer '+key,'X-Ray-Session':binding,'X-Ray-Clip':j.id,
               'Content-Type':'application/octet-stream'},body,
      signal:AbortSignal.timeout(action==='finish'?220000:5000)});
  }
  function disconnect(j){
    clearInterval(j.tick);clearTimeout(j.limit);
    if(j.tap){
      try{j.node.disconnect(j.tap);}catch{}
      j.tap.disconnect();j.silent.disconnect();j.tap.port.onmessage=null;
      j.tap.port.close();j.tap=null;
    }
  }
  function cancel(message='Clip discarded.'){
    if(!job)return;
    const old=job;job=null;
    disconnect(old);
    old.pcm=null;
    request(old,'cancel').catch(()=>{});
    status('idle',message);
  }
  // Tap the playout worklet after cancellation and buffering.
  // Unplayed replies, unrelated browser audio and the pilot signal stay out.
  async function attach(ctx,node){
    const j=job;
    if(!j||!ctx||!node||phase!=='recording'||j.node===node)return;
    if(j.node){cancel('Clip cancelled because the playback format changed.');return;}
    j.node=node;
    try {
      await ctx.audioWorklet.addModule('/recording-tap.js');
      if(j!==job||phase!=='recording')return;
      if(![24000,48000].includes(ctx.sampleRate))throw Error();
      const tap=j.tap=new AudioWorkletNode(ctx,'ravora-recording-tap',{outputChannelCount:[1]});
      const silent=j.silent=ctx.createGain();silent.gain.value=0;
      node.connect(tap);tap.connect(silent);silent.connect(ctx.destination);
      let offset=0;
      tap.port.onmessage=({data})=>{
        if(j!==job)return;
        if(data.kind==='started'){
          const t=ctx.getOutputTimestamp?.();
          const start=t?.performanceTime?t.performanceTime+(data.context_time-t.contextTime)*1000:
            performance.now()+(data.context_time-ctx.currentTime)*1000;
          offset=Math.round((start-j.zero)*rate/1000);
        }else if(data.kind==='pcm'){
          const step=rate/ctx.sampleRate;
          for(const sample of data.samples){
            const value=Math.round(Math.max(-1,Math.min(1,sample))*32767);
            for(let i=0;i<step;i++,offset++){
              if(offset>=0&&offset<j.pcm.length)j.pcm[offset]=value;
            }
          }
        }else if(data.kind==='stopped')j.resolve?.();
      };
      tap.port.postMessage({kind:'start'});
    }catch{if(j===job)cancel('Could not capture playback. The conversation is still available.');}
  }
  async function start(){
    if(job||href)return;
    const j=job={id:crypto.randomUUID(),signals:[],seen:performance.now()};
    status('starting');
    try{
      const before=performance.now(), reply=await request(j,'start');
      if(!reply.ok)throw Error();
      await reply.json();
      if(j!==job){request(j,'cancel').catch(()=>{});return;}
      j.zero=(before+performance.now())/2;
      j.pcm=new Int16Array(rate*limit/1000);
      status('recording');
      attach(...source());
      j.limit=setTimeout(finish,Math.max(0,j.zero+limit-performance.now()));
      j.tick=setInterval(async()=>{
        if(j!==job||phase!=='recording')return;
        if(performance.now()-j.seen>9000){cancel('The monitor stopped responding.');return;}
        try{
          if(!(await request(j,'ping')).ok)throw Error();
        }catch{if(j===job&&phase==='recording')cancel('Recording disconnected.');}
      },2500);
    }catch{if(j===job)cancel('Could not start recording. Check the console connection.');}
  }
  async function finish(){
    const j=job;
    if(!j||phase!=='recording')return;
    const duration=Math.min(limit,Math.round(performance.now()-j.zero));
    if(duration<3000){cancel('Discarded a clip shorter than 3 seconds.');return;}
    clearInterval(j.tick);clearTimeout(j.limit);
    status('encoding');
    if(j.tap)await new Promise(resolve=>{
      j.resolve=resolve;j.tap.port.postMessage({kind:'stop'});setTimeout(resolve,400);
    });
    if(j!==job)return;
    disconnect(j);
    const meta=new TextEncoder().encode(JSON.stringify({
      duration,signals:j.signals.filter(([,ms])=>ms>=0&&ms<=duration)
    }));
    const body=new Blob([new Uint32Array([meta.length]),meta,j.pcm.subarray(0,duration*48)]);
    j.pcm=null;
    try{
      const response=await request(j,'finish',body);
      if(j!==job)return;
      if(response.status===422){
        job=null;status('idle','Record both microphone input and a reply before stopping.');return;
      }
      if(!response.ok||response.headers.get('Content-Type')!=='video/mp4')throw Error();
      const blob=await response.blob();
      if(j!==job)return;
      href=URL.createObjectURL(blob);
      video.src=save.href=href;save.download='ray-voice-'+Date.now()+'.mp4';
      panel.hidden=review.hidden=false;
      job=null;status('ready','Mute the microphone before previewing your clip.');
    }catch{
      if(j===job){job=null;status('idle','Could not encode the clip. Check the console connection.');}
    }
  }
  function remove(){
    if(!href)return;
    video.pause();video.removeAttribute('src');video.load();
    save.removeAttribute('href');URL.revokeObjectURL(href);href=null;panel.hidden=review.hidden=true;
    status('idle');
  }
  document.getElementById('movie-remove').onclick=remove;
  return {
    report,attach,
    signal(n,at){if(phase==='recording'&&n&&job.signals.length<200)job.signals.push([n,at-job.zero]);},
    command(action){
      if(action==='start')start();
      if(action==='stop')finish();
      if(action==='cancel'&&phase!=='encoding')cancel();
      if(action==='download'&&href)save.click();
      if(action==='remove')remove();
      if(action==='pulse'){if(job)job.seen=performance.now();report();}
    },
    close(){if(phase!=='encoding')cancel();},
    dispose(unload=false){cancel();if(unload)remove();},
  };
}
