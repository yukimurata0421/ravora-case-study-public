// node --test tests/voice_resume.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {runInNewContext} from 'node:vm';

function worklet(file, sampleRate) {
  const events=[];
  let processor;
  const scope={
    sampleRate, currentTime:0, currentFrame:0,
    AudioWorkletProcessor:class {
      constructor(){this.port={postMessage:event=>events.push(event)};}
    },
    registerProcessor(name,Processor){
      processor=new Processor({processorOptions:{chunk_ms:100}});
    }
  };
  runInNewContext(readFileSync(new URL('../src/ravora/web/'+file,import.meta.url),'utf8'),scope);
  function process(size=128,pcm=new Float32Array(size)){
    const output=new Float32Array(size);
    processor.process([[pcm]],[[output]]);
    scope.currentFrame+=size;
    scope.currentTime=scope.currentFrame/sampleRate;
    return output;
  }
  return {events,process,send:data=>processor.port.onmessage({data})};
}

test('100msと20msのマイク送信を途中で切り替えてもPCMは連続する',()=>{
  const {send,process,events}=worklet('developer/mic-stream.js',16000);
  let n=0;
  for(let j=0;j<32;j++){
    if(j===10||j===20)send({kind:'monitor',active:j===10});
    process(128,Float32Array.from({length:128},()=>++n/32767));
  }
  send({kind:'stop'});
  const data=events.filter(e=>e.kind==='pcm');
  assert.deepEqual(data.map(e=>e.samples.length),[1280,320,320,320,320,1536]);
  assert.deepEqual(data.flatMap(e=>Array.from(e.samples)),Array.from({length:n},(_,i)=>i+1));
  assert.equal(events.at(-1).kind,'done');
});

function setup(sampleRate=48000){
  const w=worklet('pcm-playout.js',sampleRate);
  w.send({kind:'reset',turn_id:'old',jitter_ms:60});
  return w;
}

test('相づちの確認中は音量だけを下げ、同じ返答のサンプル数と完了を保つ',()=>{
  for(const rate of [24000,48000]){
    const {send,process,events}=setup(rate);
    send({kind:'pcm',samples:new Float32Array(rate).fill(.8)});
    send({kind:'finish'});
    process(128);
    send({kind:'duck',turn_id:'old',active:true});
    const quiet=process(rate*.01);
    assert.ok(quiet[0]>.78&&Math.abs(quiet.at(-1)-.2)<1e-6);
    send({kind:'duck',turn_id:'stale',active:false});
    assert.ok(process(128).every(x=>Math.abs(x-.2)<1e-6));
    send({kind:'duck',turn_id:'old',active:false});
    assert.ok(process(rate*.03).at(-1)>.79);
    process(rate);
    assert.deepEqual(events.map(e=>e.kind),['started','ended']);
    assert.equal(events[1].frames,rate);
    assert.equal(events[1].underflow_frames,0);
  }
});

test('相づち判定から訂正に変わっても音量を上げずに消音し、次の音声に影響しない',()=>{
  const {send,process,events}=setup();
  send({kind:'pcm',samples:new Float32Array(16000).fill(.8)});
  process(128);
  send({kind:'duck',turn_id:'old',active:true});
  process(480);
  send({kind:'interrupt',turn_id:'old'});
  assert.ok(process(256).every(x=>x<=.201));
  assert.deepEqual(events.map(e=>e.kind),['started','interrupted']);
  send({kind:'reset',turn_id:'next'});
  send({kind:'pcm',samples:new Float32Array(4000).fill(.8)});
  assert.ok(process().every(x=>x>.79));
});

test('声の立ち上がりで第一声を保留し、単発音なら再生に戻る',()=>{
  const {send,process,events}=setup();
  send({kind:'hold',turn_id:'old'});
  send({kind:'pcm',samples:new Float32Array(3000).fill(.5)});
  send({kind:'finish'});
  send({kind:'release',turn_id:'other'});
  assert.ok(process().every(x=>x===0));
  assert.equal(events.length,0);
  send({kind:'release',turn_id:'old'});
  assert.ok(process(3000).every(x=>x===.5));
  assert.deepEqual(events.map(e=>e.kind),['started','ended']);
});

test('再生待ちの旧音声を破棄し、次の返答だけを再生完了にする',()=>{
  const {send,process,events}=setup();
  send({kind:'pcm',samples:new Float32Array(960).fill(.5)});
  assert.ok(process().every(x=>x===0));
  send({kind:'interrupt',turn_id:'old'});
  assert.equal(events[0].frames,0);
  assert.equal(events[0].discarded_frames,960);
  send({kind:'reset',turn_id:'new'});
  send({kind:'pcm',samples:new Float32Array(640).fill(.25)});
  send({kind:'finish'});
  send({kind:'interrupt',turn_id:'old'});
  assert.ok(process(640).every(x=>x===.25));
  assert.deepEqual(events.map(e=>[e.kind,e.turn_id]),[
    ['interrupted','old'],['started','new'],['ended','new']]);
});

test('再生中の取り消しでは5ms以下で無音にして完了通知を送らない',()=>{
  for(const rate of [24000,48000]){
    for(const remaining of [1,8000]){
      const {send,process,events}=setup(rate);
      send({kind:'pcm',samples:new Float32Array(128+remaining).fill(.75)});
      send({kind:'finish'});
      assert.ok(process().every(x=>x===.75));
      send({kind:'interrupt',turn_id:'old'});
      const after=[...process(),...process(),...process()];
      const fade=Math.min(remaining,rate*.005);
      assert.ok(after.slice(fade-1).every(x=>x===0));
      assert.ok(after.slice(0,fade).every((x,i)=>Math.abs(x-.75*(1-(i+1)/fade))<1e-6));
      assert.deepEqual(events.map(e=>e.kind),['started','interrupted']);
      assert.equal(events[1].frames,128+fade);
      assert.equal(events[1].discarded_frames,remaining-fade);
    }
  }
});

test('パケット境界の通知を有効にしてもPCMを変えない。複数の境界と不足フレームを照合できる',()=>{
  const sample=(observe)=>{
    const w=worklet('pcm-playout.js',48000);
    const pcm=(n,value)=>w.send({kind:'pcm',samples:new Float32Array(n).fill(value)});
    w.send({kind:'reset',turn_id:'t',jitter_ms:20,observe});
    w.process(128);
    pcm(967,.1);pcm(32,.2);pcm(42,.3);
    const output=[...w.process(1024),...w.process(128)];
    pcm(97,.4);w.send({kind:'finish'});output.push(...w.process());
    return {...w,output};
  };
  const old=sample(false),v=sample(true);
  assert.deepEqual(old.output,v.output);
  assert.deepEqual(old.events.map(e=>e.kind),['started','ended']);
  assert.deepEqual(v.events.map(e=>e.kind),['started','boundary','boundary','boundary','boundary','ended']);
  assert.deepEqual(v.events.filter(e=>e.kind==='boundary').map(e=>[e.offset,e.context_frame]),[
    [0,128],[967,128+967],[999,128+999],[1041,128+1152]]);
  assert.equal(v.events.at(-1).underflow_frames,111);
  assert.equal(v.events.at(-1).frames,1138);
});

test('中断の減衰中に先頭を通った部分と未再生のパケットを区別する',()=>{
  const {send,process,events}=worklet('pcm-playout.js',48000);
  send({kind:'reset',turn_id:'t',jitter_ms:20,observe:true});
  for(const n of [188,210,2000])send({kind:'pcm',samples:new Float32Array(n).fill(.5)});
  process(128);send({kind:'interrupt',turn_id:'t'});process();process();
  assert.deepEqual(events.map(e=>e.kind),['started','boundary','boundary','interrupted']);
  assert.equal(events[2].context_frame,188);
  assert.equal(events[3].frames,368);
  assert.equal(events[3].discarded_frames,2030);
  send({kind:'reset',turn_id:'u',observe:true});
  send({kind:'pcm',samples:new Float32Array(560).fill(.25)});
  send({kind:'interrupt',turn_id:'u'});
  assert.deepEqual(events.filter(e=>e.turn_id==='u').map(e=>e.kind),['interrupted']);
});
