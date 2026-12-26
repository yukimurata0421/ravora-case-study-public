// Local review and finite clock probes. No provider calls.
export function evaluationUI(send, key) {
  let enabled=false, sequence=0, best=null, offset=null;
  const pending=new Map(), urls=new Set();
  const panel=document.getElementById('evaluation'), summary=document.getElementById('evaluation-summary');
  const rows=document.getElementById('evaluation-rows'), review=document.getElementById('evaluation-review');
  const text=(tag,value)=>{const node=document.createElement(tag);node.textContent=value;return node;};
  function request(){if(enabled)send({kind:'evaluation_snapshot'});}
  review.addEventListener('toggle',()=>{if(review.open)request();});
  document.getElementById('evaluation-refresh').addEventListener('click',request);
  function probe(){pending.set(sequence,performance.now());send({kind:'evaluation_sync',sequence});}
  function sync(){if(!enabled||pending.size)return;sequence=0;best=null;offset=null;probe();}
  const duration=value=>value===null?'unmeasured':(value/1000).toFixed(3)+' s';
  const rate=value=>value===null?'unrated':(value*100).toFixed(1)+'%';
  function show(data){
    const s=data.summary;
    const progress=document.getElementById('mic-progress');
    if(progress&&!progress.hidden){
      for(const name of ['normal','before','playing']){
        document.getElementById('mic-'+name).textContent=String(s.cohorts.reduce((n,c)=>n+(c.played_by_resume?.[name]??0),0));
      }
    }
    summary.replaceChildren(text('p',`Recorded ${s.played}/${s.config.max_turns} turns · inputs ${s.inputs} · ${s.target_reached?'target reached':'target '+s.config.min_turns+' turns'}${s.closed?' · closed':''}${s.limit?' · limit reached':''}`));
    for(const c of s.cohorts){
      const metric=c.latency.input_end_to_audio_ms, speech=c.latency.last_voice_to_audio_ms;
      if(c.condition.voice_resume){
        const fixed=c.condition.llm_model==='fixed-check';
        const correction=fixed?'Fixed audio. Answer errors are not scored.':
          'Incorrect replies after corrections · '+c.correction_error.errors+'/'+c.correction_error.reviewed+' reviewed.';
        summary.append(text('p',(fixed?'Test playback · ':'')+'Within two seconds of speech ending · '+c.within_two_seconds+'/'+speech.n+' (missing '+speech.missing+'). Cancelled '+c.interrupted+', resumed '+c.resumed+'. '+correction));
      }
      summary.append(text('p',`${c.condition.input_source} / ${c.condition.end_mode} / ${c.condition.language} / ${c.condition.provenance}: End of input to playback p50 ${duration(metric.p50)} / p95 ${duration(metric.p95)} (${metric.n} measured, ${metric.missing} missing). Estimated end of speech to playback p50 ${duration(speech.p50)} / p95 ${duration(speech.p95)}. Transcripts reviewed ${c.stt_error.reviewed}/${c.inputs}, errors ${c.stt_error.errors}. Endpoints reviewed ${c.false_endpoint.reviewed}/${c.inputs}, errors ${c.false_endpoint.errors}. `));
      summary.append(text('p',`Transcription error rate ${rate(c.stt_error.rate)} / false endpoint rate ${rate(c.false_endpoint.rate)}. References ${c.transcription.references}. CER ${rate(c.transcription.cer)} / WER ${rate(c.transcription.wer)}.`));
    }
    if(s.errors.length)summary.append(text('p','Some records could not be saved'+s.errors.join(', ')));
    if(!data.rows)return;
    for(const url of urls)URL.revokeObjectURL(url);urls.clear();rows.replaceChildren();
    for(const row of data.rows){
      const item=document.createElement('details');item.append(text('summary',`${row.created_at_jst} · ${row.outcome} · ${row.transcript??'no transcript'}`));
      item.append(text('p',`Input ${row.id} / Ended by ${row.end_reason??'in progress'}`));
      if(row.audio_file){
        const play=text('button','Load input audio');play.type='button';
        play.addEventListener('click',async()=>{
          play.disabled=true;
          try{
            const r=await fetch('/evaluation/audio/'+row.id+'.wav',{headers:{Authorization:'Bearer '+key},signal:AbortSignal.timeout(10000)});
            if(!r.ok)throw Error();
            const url=URL.createObjectURL(await r.blob());urls.add(url);
            const audio=document.createElement('audio');audio.controls=true;audio.src=url;play.replaceWith(audio);
          }catch{play.disabled=false;play.textContent='Could not load audio. Try again';}
        });item.append(play);
      }
      item.append(text('p','Transcript · '+(row.transcript??'unavailable')),text('p','Reply · '+(row.reply??'no reply')));
      const form=document.createElement('form');form.className='evaluation-form';
      const reference=document.createElement('textarea');reference.maxLength=1000;reference.value=row.reference??'';
      const note=document.createElement('textarea');note.maxLength=2000;note.value=row.note;
      const selections={};
      const labels=[['stt_error','Transcription error'],['false_endpoint','Incorrect end of speech, including early cutoff']];
      if(row.voice_resume&&row.outcome==='played'&&row.llm_model!=='fixed-check')labels.push(['correction_error','Incorrect reply after a correction (leave unrated if inapplicable)']);
      for(const [name,label] of labels){
        const select=document.createElement('select');
        for(const [value,title] of [['unknown','unrated'],['no','No issue'],['yes','Error']]){const option=text('option',title);option.value=value;select.append(option);}
        select.value=row[name]===null?'unknown':row[name]?'yes':'no';selections[name]=select;
        const field=text('label',label+' ');field.append(select);form.append(field);
      }
      const refLabel=text('label','Corrected transcript');refLabel.append(reference);form.append(refLabel);
      const noteLabel=text('label','Review notes');noteLabel.append(note);form.append(noteLabel);
      const button=text('button','Save review');button.type='submit';form.append(button);
      form.addEventListener('submit',event=>{
        event.preventDefault();
        send({kind:'evaluation_annotate',id:row.id,fields:{reference:reference.value.trim()||null,note:note.value,
          ...(selections.correction_error?{correction_error:{unknown:null,no:false,yes:true}[selections.correction_error.value]}:{}),
          stt_error:{unknown:null,no:false,yes:true}[selections.stt_error.value],false_endpoint:{unknown:null,no:false,yes:true}[selections.false_endpoint.value]}});
      });
      item.append(form);rows.append(item);
    }
  }
  return {
    ready(value){enabled=value;panel.hidden=!value;document.getElementById('recording-policy').textContent=value?'This device saves input audio, transcripts, replies and timing for evaluation.':'Input audio is not saved.';if(value){request();sync();}},
    sync,
    timing(current){
      if(!enabled||!current||current.evaluationSent)return;
      current.evaluationSent=true;
      const signal=current.signalPerformanceMs;
      send({kind:'evaluation_timing',token:current.token,timing:{input_end_to_audio_ms:current.from_input_end_ms??null,
        ...(current.resumeStage?{resume_stage:current.resumeStage}:{}),
        stt_final_to_audio_ms:signal!==undefined&&current.finalSttPerformanceMs!==undefined?Math.max(0,signal-current.finalSttPerformanceMs):null,
        signal_server_ms:signal!==undefined&&offset!==null?signal+offset:null,sync_uncertainty_ms:best===null?null:best/2,
        underflow_frames:current.underflow_frames??null}});
    },
    handle(value){
      if(!value.kind.startsWith('evaluation_'))return false;
      if(value.kind==='evaluation_sync'){
        const sent=pending.get(value.sequence);if(sent===undefined)return true;pending.delete(value.sequence);
        const received=performance.now(),rtt=received-sent;
        if(best===null||rtt<best){best=rtt;offset=value.server_ms-(sent+received)/2;}
        if(++sequence<5)probe();
      }else if(value.kind==='evaluation_error')summary.append(text('p','Evaluation records · '+value.code));
      else show(value);
      return true;
    }
  };
}
