import {movieControls} from '/voice-movie-controls.js';
import {movieRecorder} from '/voice-movie.js';
import {evaluationUI} from '/evaluation-ui.js';
import {emotionReview} from '/emotion-review.js';
import {conversationExpression} from '/expressions.mjs';
import {createListeningFace, applyListeningMotion} from '/listening-face.js';
const $=id=>document.getElementById(id),diagnostics=window.ravoraTalkDiagnostics={profile:'fast_streaming',recordings:0,liveMicTracks:0,playedAcks:0,pcmPackets:0,turns:[],socketErrors:0,reactions:[],expression:'neutral'};
const tabKey='ravora-fast-talk-token';
const fragmentKey=()=>new URLSearchParams(location.hash.slice(1)).get('token');
let key=fragmentKey();
try{
  if(key)sessionStorage.setItem(tabKey,key);
  else key=sessionStorage.getItem(tabKey);
}catch{} // The launch URL also works with browser storage disabled.
history.replaceState(null,'',location.pathname);
window.addEventListener('hashchange',()=>{if(fragmentKey())location.reload();});
let ws,cfg,busy=false,epoch=0,held=false,listening=false,mic=null,ctx,node,meter,current=null,inputId=null,startAt=0,inputEnd=null,assistant=null,timer=null,preparing=false,reactionSeq=0,reactionLocked=false;
let avatar,avatarLoading;
let movie, movieTimer;
const clips=movieControls($,action=>movie?.command(action));
function recording(config){
  clearInterval(movieTimer);
  movie?.dispose(true);
  movie=null;
  clips.visibility(false);
  $('movie-panel').hidden=!(config?.voice_movie && config.movie_session);
  if($('movie-panel').hidden)return;
  movie=movieRecorder(key,config.movie_session,clips.report,()=>[ctx,node]);
  clips.visibility(true);
  movieTimer=setInterval(()=>movie.command('pulse'),500);
}
window.addEventListener('pagehide',()=>recording(null));
let listener=null, displayedPose=null;
const faceMode=$('listening-face');
function selectedFaceMode(){
  return cfg?.listening_face_supported && $('language').value==='ja-JP'?faceMode.value:'off';
}
function faceOptions(){
  const available=cfg?.listening_face_supported && $('language').value==='ja-JP';
  $('listening-options').hidden=!available;
  faceMode.disabled=!available||busy;
  if(!available)return;
  const short=cfg.early_reaction_enabled && cfg.early_reaction_max_requests===2;
  faceMode.querySelector('[value="standard"]').disabled=!cfg.early_reaction_enabled;
  for(const name of ['early','preview'])faceMode.querySelector('[value="'+name+'"]').disabled=!short;
  if(faceMode.selectedOptions[0].disabled)faceMode.value='off';
  $('listening-note').textContent=faceMode.value==='sound'
    ? 'Ray follows pauses and reacts to words only after transcription is complete.'
    : faceMode.value==='preview'&&!cfg.draft_face_available
    ? 'This connection uses the 8-character setting because draft reactions are unavailable.'
    : 'For Japanese microphone input. Reloading resets this setting to Pauses and replies.';
}
faceMode.addEventListener('change',faceOptions);
function listeningPose(now,movement){
  if(!listener)return null;
  const state=listener.sample(now);
  displayedPose=state;
  applyListeningMotion(movement,state);
  if(stage.dataset.listening!==state.phase)stage.dataset.listening=state.phase;
  if(diagnostics.expression!==state.name)expression(state.name);
  diagnostics.listening=state;
  return state;
}
let armedNotice='Waiting for speech…';
let finalSttPerformanceMs;
let initiativeActive=false,listeningFace='neutral';
let micMuted=false,mutePending=false,flushingMic=null;
let monitoring=false,micHold=false,holdTimer=null,quietFrames=0,aboveThreshold=false,userMessage=null;
let continuation=null;
diagnostics.interruptions=[];
try{micMuted=sessionStorage.getItem('ray-mic-muted')==='true';}catch{}
const evaluation=evaluationUI(send,key);
let review;
const stage=$('reaction-preview');
$('fullscreen').addEventListener('click',async()=>{
  try{
    if(document.fullscreenElement)await document.exitFullscreen();
    else{await stage.requestFullscreen();stage.tabIndex=-1;stage.focus();}
  }catch{status('This browser does not support full screen.');}
});
document.addEventListener('fullscreenchange',()=>{$('fullscreen').textContent=document.fullscreenElement?'Exit full screen':'Full screen';});
const uuid=()=>crypto.randomUUID().replaceAll('-','');
function send(value){if(ws?.readyState!==WebSocket.OPEN)throw Error('Disconnected');ws.send(JSON.stringify(value));}
function status(text){$('status').textContent=text;$('stage-status').textContent=text;}
function expression(name='neutral'){
  const captions={neutral:'Say something to Ray.',joy:'Happy',surprise:'Surprised',concerned:'Concerned',thinking:'Thinking'};
  if(!Object.hasOwn(captions,name))name='neutral';
  diagnostics.expression=name;
  $('reaction-caption').textContent=captions[name];$('reaction-preview').setAttribute('aria-label',`${cfg?.avatar_name || 'Avatar'}: ${captions[name]}`);
}
function showFace(){
  if(listener)return;
  const visible=conversationExpression(listeningFace,current?.speaking||current?.anticipate,current?.action?.expression);
  if(visible!==diagnostics.expression)expression(visible);
}
function resetFace(){
  listener=null;displayedPose=null;delete stage.dataset.listening;delete diagnostics.listening;
  listeningFace='neutral';avatar?.relax?.();expression();
}
const handsfree=()=>$('end-mode').value==='handsfree';
const autoEnd=()=>$('end-mode').value!=='manual';
function controls(){if(!busy)releasePilot();const connected=Boolean(cfg&&ws?.readyState===WebSocket.OPEN),ready=connected&&!busy;$('talk').disabled=!connected||(busy&&!held&&!initiativeActive);$('stop').disabled=!connected;$('send').disabled=!ready;$('language').disabled=!ready;$('input-source').disabled=!ready;$('end-mode').disabled=!ready;
  faceOptions();
  $('resume-options').hidden=!(cfg?.voice_resume&&autoEnd()&&$('language').value==='ja-JP');
  $('mic-policy').textContent=$('resume-options').hidden?'The microphone stops during replies.':'Continue speaking to cancel the previous reply.';
  $('headphones').disabled=!ready;
  if(cfg?.mic_trial)$('language').disabled=true;
  if(!busy)$('resume-status').textContent='Ray listens while preparing a reply. Interrupting playback requires echo cancellation or headphones.';
  if(handsfree())$('talk').disabled=!ready;
  $('talk').disabled ||= micMuted||mutePending||monitoring;
  // An older server only has a global cancel, which could interrupt a sealed reply.
  $('mic-mute').disabled=!connected||mutePending||(busy&&!cfg?.mic_mute_supported);
  $('mic-mute').title=connected&&!cfg.mic_mute_supported?'Restart the voice server to enable muting during recording.':'';
  $('mic-mute').setAttribute('aria-pressed',String(micMuted));
  $('mic-mute').textContent=micMuted?'Unmute microphone':'Mute microphone';
  $('stage-stop').disabled=!connected||!busy;
  $('talk').textContent=handsfree()?(busy?'Hands-free':'Start hands-free'):autoEnd()?(listening?'Send now':'Start talking'):'Hold to talk';}
function message(role, text) {
  const item = document.createElement('div');
  item.className = 'message ' + role;
  const label = document.createElement('small');
  label.textContent = role === 'user' ? 'YOU' : (cfg?.avatar_name || 'Avatar');
  const body = document.createElement('span');
  body.textContent = text;
  item.append(label, body);
  const transcript = $('messages');
  transcript.append(item);
  transcript.scrollTop = transcript.scrollHeight;
  return body;
}
// Long silent input can let the browser park the audio sink. Keep a -100 dBFS
// pilot off the PCM, analyser, avatar and playback accounting paths.
function holdOutput(context){
  const tone=context.createOscillator();
  const gain=context.createGain();
  gain.gain.value=0.00001;
  tone.connect(gain);
  gain.connect(context.destination);
  tone.start();
  let active=true;
  return ()=>{
    if(!active)return;
    active=false;
    tone.stop();
    tone.disconnect();
    gain.disconnect();
  };
}
let releaseOutput;
function releasePilot(){
  releaseOutput?.();
  releaseOutput=null;
}
let outputReady;
function outputRate(){return cfg.sample_rates?.[$('language').value]??cfg.sample_rate??24000;}
async function setupOutput(context,rate){
  if(context.sampleRate!==rate)throw Error((rate/1000)+' kHz playback is unavailable.');
  await Promise.all([context.audioWorklet.addModule('/pcm-playout.js'),context.audioWorklet.addModule('/latency-meter.js')]);
  if(context!==ctx)return;
  node=new AudioWorkletNode(ctx,'ravora-pcm-playout',{numberOfInputs:0,outputChannelCount:[1]});
  meter=new AudioWorkletNode(ctx,'ravora-latency-meter',{outputChannelCount:[1]});node.connect(ctx.destination);node.connect(meter);meter.connect(ctx.destination);
  movie?.attach(ctx,node);
  meter.port.onmessage=({data})=>{if(current?.token.turn_id===data.turn_id&&current.signalPerformanceMs===undefined){const now=performance.now();current.signalPerformanceMs=now;movie?.signal(current.movieTurn,now);current.first_audio_signal_ms=now-startAt;current.from_input_end_ms=inputEnd===null?null:now-inputEnd;}};
  node.port.onmessage=({data})=>{
    if(data.kind==='error'){fail('Playback buffer full.');return;}
    if(data.kind==='interrupted'){
      const token=continuation?.stopToken;
      if(token&&token.turn_id===data.turn_id&&continuation.id===inputId&&!continuation.reported){
        continuation.reported=true;
        if(ws?.readyState===WebSocket.OPEN)send({kind:'playout_stopped',token,next_id:inputId,
          frames:data.frames,fade:data.fade_frames});
      }
      const cancelled=diagnostics.interruptions.find(row=>row.turn_id===data.turn_id);
      if(cancelled)cancelled.playout={...data,stoppedPerformanceMs:performance.now()};
      return;
    }
    if(data.kind==='started'&&current?.token.turn_id===data.turn_id)releasePilot();
    if(data.kind==='started'&&current?.token.turn_id===data.turn_id&&!current.ended&&!reactionLocked){
      if(cfg?.local_backchannel&&monitoring)send({kind:'playout_started',token:current.token});
      current.speaking=true;current.playoutPerformanceMs=performance.now();
      listener?.reply(current.action?.expression,current.playoutPerformanceMs);
      listener?.start(current.playoutPerformanceMs);
      showFace();avatar?.start(ctx,data.context_frame);
      if(current.action&&!current.anticipate)avatar?.motion?.(current.action.motion);
    }
    if(data.kind==='ended'&&current?.token.turn_id===data.turn_id){avatar?.stop();Object.assign(current,{frames:data.frames,underflow_frames:data.underflow_frames,ended:true});reactionLocked=true;resetFace();ack();}
  };
}
async function output(rate=outputRate()){
  if(rate!==24000&&rate!==48000)throw Error('Unsupported playback sample rate.');
  if(!outputReady||ctx.sampleRate!==rate){
    if(ctx){
      releasePilot();
      node?.disconnect();meter?.disconnect();node=meter=null;
      ctx.close();ctx=null;outputReady=null;
    }
    const context=ctx=new AudioContext({sampleRate:rate,latencyHint:'interactive'});
    outputReady=setupOutput(context,rate).catch(error=>{
      if(ctx===context){context.close();ctx=null;outputReady=null;}
      throw error;
    });
  }
  const active=ctx;
  await outputReady;
  if(active!==ctx)return;
  await active.resume();
  if(busy && !current?.speaking)releaseOutput??=holdOutput(ctx);
}
function ack(){if(current?.ended&&current?.complete&&!current.ackSent&&!current.checkingSpeech){current.ackSent=true;evaluation.timing(current);send({kind:'played',token:current.token,frames:current.frames});}}
function discard(interrupt=false){
  const turn=current?.token.turn_id;
  // 認識中の取り消しには、まだこの入力の吹き出しが存在しない。
  if(interrupt&&turn){assistant?.parentElement.remove();userMessage?.parentElement.remove();}
  current=null;avatar?.stop();
  node?.port.postMessage(interrupt&&turn?{kind:'interrupt',turn_id:turn}:{kind:'reset'});
  meter?.port.postMessage({});assistant=userMessage=null;
}
function holdFirstSound(active){
  if(micHold===active)return;
  clearTimeout(holdTimer);
  if(active)holdTimer=setTimeout(()=>holdFirstSound(false),250);
  micHold=active;
  if(current&&!current.speaking)node.port.postMessage({kind:active?'hold':'release',turn_id:current.token.turn_id});
}
function monitor(active){
  monitoring=active;
  aboveThreshold=false;quietFrames=0;
  if(!active)holdFirstSound(false);
  mic?.node?.port.postMessage({kind:'monitor',active});
}
async function stopMic(flush=false){
  if(monitoring)monitor(false);
  clearTimeout(timer);timer=null;listening=false;const recording=mic;mic=null;held=false;$('talk').classList.remove('recording');
  if(!recording)return;
  try{
    recording.discarded=!flush;
    if(flush)flushingMic=recording;
    if(flush)await Promise.race([new Promise(resolve=>{recording.done=resolve;recording.node.port.postMessage({kind:'stop'});}),new Promise((_,reject)=>setTimeout(()=>reject(Error('Could not finish recording.')),1500))]);
  }finally{
    if(flushingMic===recording)flushingMic=null;
    recording.stream.getTracks().forEach(track=>track.stop());diagnostics.liveMicTracks=0;
    recording.source.disconnect();recording.node?.disconnect();await recording.ctx.close();
  }
}
function leaveHandsfree(){if(handsfree())$('end-mode').value='manual';}
async function stop(){leaveHandsfree();epoch++;held=false;preparing=false;initiativeActive=false;inputId=null;reactionSeq=0;reactionLocked=true;resetFace();try{evaluation.timing(current);}catch{}discard();await stopMic();try{send({kind:'cancel'});}catch{}busy=false;controls();status('Stopped');}
async function fail(text){await stop();status(text);}
function startInput(source){
  continuation=null;
  inputId=uuid();startAt=performance.now();inputEnd=null;diagnostics.recordings++;
  finalSttPerformanceMs=undefined;evaluation.sync();
  const language=$('language').value;
  const mode=selectedFaceMode();
  listener=createListeningFace(mode);
  const aec=source==='windows'&&mic?.stream.getAudioTracks()[0]?.getSettings?.().echoCancellation===true;
  send({kind:'audio_start',input_id:inputId,source,language,end_mode:$('end-mode').value,
    ...(cfg.voice_resume?{duplex:Boolean(aec||$('headphones').checked)}:{}),
    ...(listener?{listening_face:mode}:{})});
  status('Connecting microphone…');
}
async function begin(waitNotice='Waiting for speech…'){
  review?.stop();
  if(micMuted||mutePending)return;
  if(busy&&initiativeActive)await stop();
  if(busy||preparing||!cfg||micMuted||mutePending)return;held=true;preparing=true;busy=true;inputId=null;reactionSeq=0;reactionLocked=false;resetFace();controls();status('Preparing microphone…');const version=++epoch;
  armedNotice=waitNotice;
  try{
    const source=$('input-source').value;
    if(source==='dell'){
      if(!cfg.dell_mic_available)throw Error('Server microphone unavailable. Check the input device.');
      if(autoEnd()){
        // The server can finish this turn before a slow first worklet download completes.
        await output();if(!held||version!==epoch)return;
        startInput(source);return;
      }
      const playback=output();startInput(source);preparing=false;await playback;return;
    }
    await output();if(!held||version!==epoch)return;
    const stream=await navigator.mediaDevices.getUserMedia({audio:{channelCount:1,echoCancellation:true,noiseSuppression:true,autoGainControl:true},video:false});
    if(!held||version!==epoch){stream.getTracks().forEach(track=>track.stop());return;}
    const context=new AudioContext({sampleRate:16000,latencyHint:'interactive'});
    const recording=mic={ctx:context,stream,source:context.createMediaStreamSource(stream),node:null,version,done:null};diagnostics.liveMicTracks=stream.getAudioTracks().length;
    await context.audioWorklet.addModule('/mic-stream.js');if(version!==epoch)return;
    if(context.sampleRate!==16000)throw Error('This browser cannot record at 16 kHz.');
    const worklet=recording.node=new AudioWorkletNode(context,'ravora-mic-stream',{outputChannelCount:[1],processorOptions:{chunk_ms:cfg.input_chunk_ms}});
    if(!held||version!==epoch)return;
    startInput(source);recording.inputId=inputId;
    worklet.port.onmessage=({data})=>{
      if(data.kind==='done'){recording.done?.();return;}
      if(micMuted||recording.discarded||version!==epoch||data.kind!=='pcm')return;
      if(monitoring&&!current?.speaking){
        let power=0;
        for(const x of data.samples)power+=x*x;
        // 立ち上がりだけを保留し、連続した環境音で再生を止め続けない。
        if(power>=data.samples.length*32768**2*10**(cfg.handsfree_onset_dbfs/10)){
          if(!aboveThreshold)holdFirstSound(true);
          aboveThreshold=true;quietFrames=0;
        }else if(aboveThreshold&&++quietFrames>=2){
          aboveThreshold=false;holdFirstSound(false);
        }
      }
      const packet=new Uint8Array(16+data.samples.length*2),view=new DataView(packet.buffer);for(let i=0;i<16;i++)packet[i]=parseInt(recording.inputId.slice(i*2,i*2+2),16);
      for(let i=0;i<data.samples.length;i++)view.setInt16(16+i*2,data.samples[i],true);
      if(ws.readyState===WebSocket.OPEN&&ws.bufferedAmount<128000)ws.send(packet);else fail('Stopped because audio uploads fell behind.');
    };
    preparing=false;
  }catch(error){if(version===epoch)await fail(error.message||'Could not start the microphone.');}
  finally{if(version===epoch)preparing=false;}
}
async function end(){
  if(!held&&!preparing)return;held=false;
  if(preparing||!listening){await stop();return;}
  const version=epoch,id=inputId;
  try{await stopMic(true);if(version!==epoch)return;inputEnd=performance.now();send({kind:'audio_end',input_id:id});status('Waiting for a reply…');}catch(error){if(version===epoch)await fail(error.message);}
}
$('end-mode').addEventListener('change',()=>{controls();if(handsfree())begin();});
$('language').addEventListener('change',()=>{controls();send({kind:'language',language:$('language').value});});
$('talk').addEventListener('click',()=>{if(autoEnd()){if(listening)end();else begin();}});
$('talk').addEventListener('pointerdown',event=>{if(autoEnd())return;event.preventDefault();$('talk').setPointerCapture(event.pointerId);begin();});
$('talk').addEventListener('pointerup',()=>{if(!autoEnd())end();});$('talk').addEventListener('pointercancel',()=>{if(!autoEnd())stop();});
let holdKey=null;
window.addEventListener('keydown',event=>{
  if(event.code==='Escape'&&handsfree()){stop();return;}
  if(micMuted||autoEnd()||!cfg||event.isComposing||event.altKey||event.ctrlKey||event.metaKey||event.shiftKey)return;
  if(event.code!=='Space'&&!(event.code==='Enter'&&event.target===$('talk')))return;
  if(event.target!==$('talk')&&(event.target.isContentEditable||event.target.closest?.('input,textarea,select,button,a,audio,video,summary,[role="textbox"]')))return;
  event.preventDefault();
  if(!event.repeat&&(!busy||initiativeActive)&&!holdKey){holdKey=event.code;begin();}
});
window.addEventListener('keyup',event=>{if(holdKey&&event.code===holdKey){holdKey=null;event.preventDefault();end();}});
$('mic-mute').addEventListener('click',()=>{
  if(!cfg||mutePending)return;
  micMuted=!micMuted;
  try{sessionStorage.setItem('ray-mic-muted',String(micMuted));}catch{}
  const capturing=held||preparing||Boolean(flushingMic);
  if(micMuted&&capturing){
    ++epoch;holdKey=null;preparing=false;
    if(flushingMic){
      flushingMic.discarded=true;flushingMic.stream.getTracks().forEach(track=>track.stop());
    }
    void stopMic();
    if(!inputId)busy=false;
  }
  if(cfg.mic_mute_supported){
    mutePending=true;send({kind:'mic_mute',muted:micMuted});
  }
  controls();
  if(!micMuted&&!mutePending&&!busy&&handsfree()&&!document.hidden)begin();
});
$('stop').addEventListener('click',stop);
$('stage-stop').addEventListener('click',stop);
$('form').addEventListener('submit',async event=>{
  event.preventDefault();const text=$('text').value.trim();if(!text||busy||!cfg)return;busy=true;inputId=null;reactionSeq=0;reactionLocked=false;resetFace();controls();epoch++;discard();
  try{await output();inputId=uuid();startAt=performance.now();inputEnd=startAt;send({kind:'text',input_id:inputId,text,language:$('language').value});$('text').value='';status('Waiting for a reply…');}catch(error){await fail(error.message);}
});
window.addEventListener('beforeunload',()=>{releasePilot();mic?.stream.getTracks().forEach(track=>track.stop());ws?.close();});
window.addEventListener('blur',()=>{holdKey=null;if(handsfree())stop();else if(held){if(autoEnd())stop();else end();}});
document.addEventListener('visibilitychange',()=>{if(document.hidden&&(handsfree()||monitoring))stop();});
function connectionProblem(message,retry){
  $('mode').textContent='Disconnected';$('notice').textContent=message;
  status(message);controls();$('reconnect').hidden=!retry;
}
const openLaunchUrl='Open the latest link printed by the server, including the full fragment after #token=.';
$('reconnect').addEventListener('click',()=>{
  $('reconnect').disabled=true;
  // Restore the fragment for this navigation even if tab storage was unavailable.
  history.replaceState(null,'','#'+new URLSearchParams({token:key}));
  location.reload();
});
async function connect(){
  if(!key){connectionProblem(openLaunchUrl,false);return;}
  const options={headers:{Authorization:'Bearer '+key},signal:AbortSignal.timeout(10000)};
  let response=await fetch('/connection',options);
  if(response.status===409){
    // A page refresh can arrive before the previous document finishes closing its socket.
    await new Promise(resolve=>setTimeout(resolve,350));
    response=await fetch('/connection',options);
  }
  if(response.status===401){
    try{sessionStorage.removeItem(tabKey);}catch{}
    connectionProblem(openLaunchUrl,false);return;
  }
  const occupied='Another tab is connected. Use that tab or close it and choose Reconnect.';
  if(response.status===409){connectionProblem(occupied,true);return;}
  if(!response.ok)throw Error('Could not get the connection address.');
  const {port}=await response.json();
  ws=new WebSocket(`ws://127.0.0.1:${port}/voice?token=${encodeURIComponent(key)}`);ws.binaryType='arraybuffer';
  const deadline=setTimeout(()=>ws.close(),10000);
  ws.onclose=event=>{
    recording(null);
    releasePilot();clearTimeout(deadline);leaveHandsfree();holdKey=null;epoch++;preparing=false;cfg=null;inputId=null;resetFace();diagnostics.socketErrors++;stopMic();discard();busy=true;
    const message=event.reason==='OPERATOR_ALREADY_CONNECTED'?occupied:
      `Disconnected. Close other studio tabs, check the connection on port ${port}, and choose Reconnect.`;
    connectionProblem(message,true);
  };
  const socket=ws;
  let pending=Promise.resolve();
  socket.onmessage=event=>{
    pending=pending.then(()=>{if(ws===socket)return receive(event);})
      .catch(()=>fail('Could not receive conversation data.'));
  };
  async function receive({data}){
    if(data instanceof ArrayBuffer){
      if(!current||data.byteLength<18)return;const bytes=new Uint8Array(data),id=Array.from(bytes.slice(0,16),v=>v.toString(16).padStart(2,'0')).join('');if(id!==current.token.turn_id)return;
      const view=new DataView(data),samples=new Float32Array((data.byteLength-16)/2);for(let i=0;i<samples.length;i++)samples[i]=view.getInt16(16+i*2,true)/32768;
      avatar?.pcm(samples);
      node.port.postMessage({kind:'pcm',samples},[samples.buffer]);diagnostics.pcmPackets++;
      listener?.pcm(performance.now());return;
    }
    const value=JSON.parse(data);
    if(cfg?.cache_savings_supported && ['played_ack','error','cancelled'].includes(value.kind))
      send({kind:'reply_cache_savings'});
    if(value.kind==='reply_cache_savings'){
      const box=$('reply-cache-savings'),u=value.usage;
      box.hidden=false;
      if(!u || !u.measured_calls){
        box.textContent='Input cache this session · '+(u?'No measured replies ('+u.unknown_calls+' unmeasured)':'Summary unavailable');
      }else{
        box.textContent=`Input cache this session · ${u.cached_input_tokens.toLocaleString()} / ${u.input_tokens.toLocaleString()} tokens reused. Estimated savings USD ${u.estimated_savings_usd.toFixed(8)} (${u.measured_calls} measured, ${u.unknown_calls} unmeasured). Accepted streams only.`;
      }
      return;
    }
    if(evaluation.handle(value))return;
    if(value.kind==='ready'){
      clearTimeout(deadline);
      cfg=value.config;$('end-mode').value=cfg.end_mode;$('input-source').value=cfg.default_input;$('language').value=cfg.input_language;$('mode').textContent=cfg.mock?'Offline simulation':'Voice chat';
      document.querySelector('.talk-console').classList.toggle('mic-trial',Boolean(cfg.mic_trial));
      $('mic-progress').hidden=!cfg.mic_trial;
      $('form').hidden=Boolean(cfg.mic_trial);
      evaluation.ready(Boolean(cfg.evaluation_enabled));
      recording(cfg);
      if (cfg.emotion_review_unavailable) {
        const panel = $('emotion-review');
        panel.hidden = false;
        panel.replaceChildren(Object.assign(document.createElement('summary'), {textContent:'Voice cues · missing audio analysis libraries'}));
      }
      if (cfg.emotion_review_enabled && !review) review = emotionReview({Authorization:'Bearer '+key}, () => !listening && !mic && !busy);
      if(micMuted&&cfg.mic_mute_supported){mutePending=true;send({kind:'mic_mute',muted:true});}
      $('end-mode').querySelector('[value="handsfree"]').disabled=!cfg.handsfree;
      if(!avatarLoading)avatarLoading=import('/talk-avatar.js').then(module=>module.startAvatar($('talk-avatar'),()=>diagnostics.expression,cfg.avatar_available,
        {anticipating:()=>Boolean(current?.anticipate&&!current.ended&&!reactionLocked),listeningPose}))
        .then(view=>{avatar=view;if(current)avatar.reset(current.sample_rate);}).catch(()=>{avatarLoading=null;});
      $('notice').textContent=cfg.mock?'Offline simulation with a test tone for each reply.':'The service transcribes microphone audio in the cloud and replies in the selected language.';
      if(cfg.mic_trial){
        $('mode').textContent='Microphone test';
        document.querySelector('h1').textContent='Practice timing with Ray';
        document.title='RAY · Microphone test';
        $('input-source').querySelector('[value="dell"]').disabled=!cfg.dell_mic_available;
        $('notice').textContent='Choose Start talking to record. The server saves audio and transcripts for evaluation. The fixed playback sample cannot measure actual answer speed or accuracy.';
        const intro=$('messages').querySelector('.intro');
        if(intro)intro.textContent='Ask about tomorrow, pause, then change it to the day after. Check that the previous answer stops and both phrases appear together. Try once during preparation and once during playback.';
      }
      $('limit').textContent=`Up to ${cfg.max_seconds} seconds per turn. Stop ends recording and playback.`;busy=false;controls();status('Ready');return;
    }
    if(value.kind==='mic_mute_ack'){
      mutePending=false;controls();
      if(!micMuted&&!busy&&handsfree()&&!document.hidden)begin();
      return;
    }
    if(value.kind==='initiative'){
      if(busy||held||preparing||listening){send({kind:'cancel'});return;}
      inputId=value.input_id;startAt=performance.now();inputEnd=startAt;initiativeActive=true;busy=true;
      finalSttPerformanceMs=undefined;reactionSeq=0;reactionLocked=false;resetFace();controls();
      try{await output(value.sample_rate);}catch(error){await fail(error.message);}
      return;
    }
    if(value.input_id&&value.input_id!==inputId)return;
    if(value.kind==='speech_check'&&current&&current.token.turn_id===value.token?.turn_id){
      current.checkingSpeech=value.pending;
      node.port.postMessage({kind:'duck',turn_id:current.token.turn_id,active:value.pending});
      if(!value.pending)ack();
      return;
    }
    if(value.kind==='played_pending'&&current&&current.token.turn_id===value.token?.turn_id){
      current.ackSent=false;
      ack();
      return;
    }
    if(value.kind==='resumed'){
      continuation={id:value.next_id,stage:current?.ended?'ended':current?.speaking?'playing':'before'};
      if(current&&value.stop_token?.turn_id===current.token.turn_id){
        continuation.stopToken=current.token;
        if(!current.ackSent){try{evaluation.timing(current);}catch{ /* Stop audio even if timing failed. */ }}
      }
      diagnostics.interruptions.push({input_id:inputId,turn_id:current?.token.turn_id,
        speaking:Boolean(current?.speaking),elapsed_ms:value.offset_ms});
      // 旧音声と判定は即時に取り消す。最後に描いた姿勢だけを次の入力へつなぐ。
      const previousPose=displayedPose;
      clearTimeout(timer);timer=null;discard(true);monitor(false);resetFace();
      inputId=value.next_id;inputEnd=null;finalSttPerformanceMs=undefined;
      reactionSeq=0;reactionLocked=false;listening=false;startAt=performance.now();
      listener=createListeningFace(selectedFaceMode(),previousPose,startAt);
      $('resume-status').textContent=continuation.stopToken?'Playback stopped. Listening for more.':'Previous reply cancelled. Listening for more.';
      status('Listening for more…');controls();return;
    }
    if(value.kind==='playout_saved'){
      if(!continuation?.reported||continuation.saved||continuation.stopToken?.turn_id!==value.token?.turn_id)return;
      continuation.saved=true;
      message('user',value.question);
      message('assistant',value.partial?(value.reply+' [interrupted]').trim():value.reply);
      $('resume-status').textContent='Saved the played portion. Listening for more.';
      return;
    }
    if(value.kind==='monitor_ended'){
      if(monitoring){await stopMic();controls();}
      $('resume-status').textContent='Microphone stopped.';return;
    }
    if(value.kind==='listen_signal'){
      if(!listener||!busy||!inputId||reactionLocked||current?.speaking||value.input_id!==inputId)return;
      listener.signal(value,performance.now());
      return;
    }
    if(value.kind==='listen_onset'){
      if(!held||!busy||!inputId||value.input_id!==inputId||current||reactionLocked||micMuted)return;
      diagnostics.onsetPerformanceMs=performance.now();
      avatar?.attend?.();
      return;
    }
    if(value.kind==='character_action'){
      if(!current||current.ended||reactionLocked||value.token?.turn_id!==current.token.turn_id)return;
      if(!['neutral','joy','surprise','concerned','thinking'].includes(value.expression)||!['none','look_away','nod'].includes(value.motion))return;
      if(current.anticipate)return;
      current.action={expression:value.expression,motion:value.motion};
      current.anticipate=value.anticipate===true;
      if(current.speaking||current.anticipate){
        current.actionPerformanceMs=performance.now();
        listener?.reply(value.expression,current.actionPerformanceMs);
        showFace();avatar?.motion?.(value.motion);
      }
      return;
    }
    if(value.kind==='stt_partial'&&value.segment_final){finalSttPerformanceMs=performance.now();return;}
    if(value.kind==='reaction_reset'){reactionLocked=true;resetFace();return;}
    if(value.kind==='reaction'){
      if(!busy||!inputId||reactionLocked)return;
      const rank=value.phase==='partial'?1:value.phase==='final'?2:0;
      if(!rank||value.reaction_sequence!==rank||rank<=reactionSeq)return;
      if(value.token&&value.token.turn_id!==current?.token.turn_id)return;
      if(value.phase==='final'&&(!current||current.token.turn_id!==value.token?.turn_id))return;
      if(!['neutral','joy','surprise','concerned','thinking'].includes(value.reaction))return;
      const previous=listeningFace;reactionSeq=rank;
      listener?.reaction(value,performance.now());
      listeningFace=value.reaction;showFace();
      diagnostics.reactions.push({reaction:value.reaction,phase:value.phase,input_id:inputId,reaction_sequence:rank,
        transition:previous===value.reaction?'continue':value.reaction==='neutral'?'return_neutral':'switch',
        elapsed_ms:performance.now()-startAt,while_listening:listening&&inputEnd===null,before_turn:current===null});return;
    }
    if(value.kind==='armed'||value.kind==='listening'){
      if(!held||!inputId)return;
      if(mic&&!mic.connected){
        const recording=mic;
        recording.connected=true;recording.source.connect(recording.node);recording.node.connect(recording.ctx.destination);await recording.ctx.resume();
        if(!held||mic!==recording)return;
      }else{
        // Recording can open in parallel with the first worklet download over SSH.
        try{await outputReady;}catch{return;}
        if(!held||inputId!==value.input_id)return;
      }
      if(value.kind==='armed'){status(armedNotice);return;}
      evaluation.sync();
      listening=true;controls();
      $('talk').classList.add('recording');status('Listening…');timer=setTimeout(end,cfg.max_seconds*1000-200);return;
    }
    if(value.kind==='capture_ended'){
      inputEnd??=performance.now();
      if(held&&value.monitor){
        clearTimeout(timer);timer=null;listening=false;monitor(true);controls();
        $('talk').disabled=true;
        $('resume-status').textContent=value.duplex?'Microphone on. You can continue talking during playback.':'Microphone on until playback starts.';
        status('Preparing a reply…');return;
      }
      if(held){
        status('Waiting for a reply…');
        const stopped=stopMic();controls();await stopped;
      }
      return;
    }
    if(value.kind==='turn'){
      if(!ctx||!node||ctx.sampleRate!==(value.sample_rate??cfg.sample_rate??24000)){
        await fail('Audio formats do not match. Reload the conversation page.');return;
      }
      discard();avatar?.reset(ctx.sampleRate);current={sample_rate:ctx.sampleRate,movieTurn:value.movie_turn,token:value.token,input_id:inputId,complete:false,ended:false,finalSttPerformanceMs};if(!initiativeActive)userMessage=message('user',value.text);assistant=message('assistant','');
      if(continuation?.id===inputId)current.resumeStage=continuation.stage;
      node.port.postMessage({kind:'reset',turn_id:value.token.turn_id,jitter_ms:cfg.jitter_buffer_ms,hold:micHold});meter.port.postMessage({turn_id:value.token.turn_id,not_before:ctx.currentTime});return;
    }
    if(value.kind==='text'&&current?.token.turn_id===value.token.turn_id){assistant.textContent+=value.text;$('messages').scrollTop=$('messages').scrollHeight;status('Replying…');}
    if(value.kind==='audio_end'&&current?.token.turn_id===value.token.turn_id){avatar?.finish();current.expectedFrames=value.frames;node.port.postMessage({kind:'finish'});}
    if(value.kind==='complete'&&current?.token.turn_id===value.token.turn_id){current.complete=true;current.metrics=value.metrics;ack();}
    if(value.kind==='played_ack'&&current?.token.turn_id===value.token.turn_id){
      review?.refresh();
      if(!value.accepted){await fail('Could not confirm playback.');return;}
      if(monitoring)await stopMic();
      diagnostics.playedAcks++;diagnostics.turns.push({...current});current=null;assistant=userMessage=null;
      initiativeActive=false;busy=false;controls();status('Ready');
      if(handsfree()&&!document.hidden)begin();
    }
    const rejectedReply=value.kind==='error' && value.reply_rejected===true && current &&
      value.token?.turn_id===current.token.turn_id;
    const rejectedInput=(value.kind==='error'||value.kind==='cancelled') &&
      ['STT_NO_FINAL_TRANSCRIPT','STT_TRANSCRIPT_TOO_LONG','NO_SPEECH','EMPTY_OR_OVERSIZED_STT'].includes(value.code);
    if(value.input_id && (rejectedReply || rejectedInput)){
      // The server has finished this input. A fresh onset gets its own ID and STT reservation.
      const notice=rejectedReply?'Skipped an answer with an unexpected format. ':
        value.code==='STT_TRANSCRIPT_TOO_LONG'?'That was too long. ':'Could not hear you. ';
      const version=++epoch;
      if(rejectedReply && assistant && !assistant.textContent)assistant.parentElement.remove();
      inputId=null;preparing=false;initiativeActive=false;reactionLocked=true;resetFace();discard();
      await stopMic();
      if(version!==epoch)return;
      busy=false;controls();
      if(handsfree()&&!document.hidden)await begin(notice+'Waiting for speech…');
      else status(notice+(rejectedReply?'Continue when ready.':'Please try again.'));
      return;
    }
    if(value.kind==='error'){await fail(`Stopped · ${value.code}`);}
    if(value.kind==='cancelled'){
      inputId=null;reactionLocked=true;resetFace();discard();
    }
    if(value.kind==='cancelled'&&value.code==='MIC_MUTED'){
      inputId=null;busy=false;controls();status('Recording interrupted.');return;
    }
    if(value.kind==='cancelled'){leaveHandsfree();await stopMic();busy=false;controls();status(value.code==='DELL_MIC_UNAVAILABLE'?'Cannot capture server audio. Check the microphone connection and input settings.':'Stopped');}
  };
}
connect().catch(()=>connectionProblem('Cannot reach the voice server. Check the connection and choose Reconnect.',true));
