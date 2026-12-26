// node --test tests/listening_face.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {runInNewContext} from 'node:vm';
import {createListeningFace, applyListeningMotion} from '../src/ravora/web/developer/listening-face.js';
import {createExpressionMotion, expressionName} from '../src/ravora/web/expressions.mjs';

function start(mode='preview') {
  const face = createListeningFace(mode);
  face.signal({cue:'attention'}, 0);
  return face;
}
const reaction = (face, name, t, phase='partial') =>
  face.reaction({phase, face_reaction:name},t);

test('返答完了で入力を破棄しても、笑顔は同じ描画器で段階的に解く',async()=>{
  const source=readFileSync(new URL('../src/ravora/web/developer/talk-avatar.js',import.meta.url),'utf8');
  const ctx={
    save(){},restore(){},translate(){},scale(){},clearRect(){},fillRect(){},
    createLinearGradient:()=>({addColorStop(){}}),
    drawImage(image){if(image!==base)this.art=this.globalAlpha;}
  };
  const base={width:100,height:100};
  const canvas={...base,parentElement:{dataset:{}},getContext:type=>type==='2d'?ctx:null};
  // 実際の描画ループで画像と時刻だけを置き換え、絵に適用された強さを取得する。
  const init=runInNewContext(source.replace(/^import .*;$/gm,'').replace('export async','async')+'\nstartAvatar',{
    document:{createElement:()=>({...canvas})},
    createExpressionMotion,expressionName,
    loadPngtuberImages:async()=>({idle:base,expr_happy:{...base}}),
    buildPresenceTimeline(){},createIdleGlance(){},
    samplePresence:()=>({blink:0,bodyX:0,breath:0,gazeX:0,gazeY:0,headY:0})
  });
  let face=start('sound');
  face.reply('joy',0);
  const actor=await init(canvas,()=> 'neutral',true,{programClock:true,
    suppliedAsset:{images:{},expressions:{happy:{offset:[0,0]}},regions:{eyes:[],mouth:{cy:60,ry:5}}},
    listeningPose:now=>face?.sample(now)});
  const frame=t=>{ctx.art=0;actor.frame(t,null);return ctx.art;};
  frame(0);
  assert.equal(frame(.6),.65);
  actor.stop();face=null;
  const levels=Array.from({length:15},(_,i)=>frame(.6+i/30));
  assert.equal(levels[0],.65);
  assert.equal(levels.at(-1),0);
  for(let i=1;i<levels.length;i++){
    assert.ok(levels[i]<=levels[i-1] && levels[i-1]-levels[i]<.15);
  }
});

test('日本語マイクは「声の間と返答」で開き、手動オフと英語・非対応接続を尊重する',()=>{
  const read=name=>readFileSync(new URL('../src/ravora/web/developer/'+name,import.meta.url),'utf8');
  const menu=read('fast-index.html').match(/<select id="listening-face"[^>]*>([\s\S]*?)<\/select>/)[1];
  const options=[...menu.matchAll(/<option value="([^"]+)"([^>]*)>/g)];
  const selected=options.filter(option=>/\bselected\b/.test(option[2]));
  assert.equal(selected.length,1);
  assert.ok(options.some(option=>option[1]==='off'));
  const face={value:selected[0][1],addEventListener(){}};
  const language={value:'ja-JP'},cfg={listening_face_supported:true};
  const source=read('fast-app.js');
  const init=source.slice(source.indexOf('const faceMode='),source.indexOf('function listeningPose('));
  const mode=runInNewContext(init+'\nselectedFaceMode',{cfg,$:id=>({'listening-face':face,language})[id]});
  assert.equal(mode(),'sound');
  language.value='en-US';
  assert.equal(mode(),'off');
  language.value='ja-JP';
  cfg.listening_face_supported=false;
  assert.equal(mode(),'off');
  cfg.listening_face_supported=true;
  face.value='off';
  assert.equal(mode(),'off');
});

test('モード未指定とオフ・非対応値では描画を差し替えない',()=>{
  for(const mode of [undefined, 'off','on',''])assert.equal(createListeningFace(mode),null);
  const face=start('sound');
  reaction(face,'joy',100);
  assert.equal(face.sample(350).name,'neutral');
  face.reply('surprise',500);
  assert.equal(face.sample(500).name,'surprise');
});

test('声の間と返答は得点の検査済みの確定表情だけを使う',()=>{
  const face=start('sound');
  reaction(face,'joy',50);
  assert.equal(face.sample(200).name,'neutral');
  reaction(face,'concerned',300,'final');
  assert.equal(face.sample(310).name,'concerned');
  assert.equal(face.sample(310).strength,.65);
  const low=start('sound');
  low.reaction({phase:'final',reaction:'joy',face_reaction:'neutral'},500);
  assert.equal(low.sample(550).name,'neutral');
  const late=start('sound');
  late.reply('joy',500);
  reaction(late,'concerned',520,'final');
  assert.equal(late.sample(2000).name,'joy');
});

test('息継ぎでは目元をゆっくり戻し、考える合図まで相手から視線を外さない',()=>{
  const face=start('sound');
  face.signal({cue:'soften'},160);
  face.signal({cue:'pause'},200);
  assert.equal(face.sample(550).glance,0);
  const p=face.sample(970);
  assert.equal(p.glance,0);
  assert.ok(p.soften>.05 && p.soften<face.sample(550).soften);
  assert.equal(p.phase,'receiving');
  assert.equal(p.name,'neutral');
  const movement={gazeX:0,gazeY:0,poseTurn:0,poseTilt:0,headTilt:0,headY:0,breath:0,blink:0};
  applyListeningMotion(movement,p);
  assert.equal(movement.gazeX,0);
  assert.equal(movement.gazeY,0);
  assert.equal(movement.poseTurn,0);
  assert.equal(movement.headTilt,0);
  const prior=face.sample(1350);
  face.signal({cue:'seal',quiet_ms:1350},1350);
  assert.equal(face.sample(1350).glance,prior.glance);
  assert.equal(face.sample(1550).glance,1);
  face.signal({cue:'resume'},1600); // 終話の確定後には戻らない。
  assert.equal(face.sample(1700).phase,'thinking');
});

test('長い息継ぎも、再発声や返答まで目をそらさずうなずきは残す',()=>{
  for(const action of ['resume','reply']){
    const face=start();
    face.signal({cue:'pause',nod:true},200);
    assert.ok(face.sample(415).nod>.99);
    for(let t=500;t<3200;t+=1000/30){
      const p=face.sample(t);
      assert.equal(p.glance,0);
      assert.equal(p.tilt,0);
      assert.equal(p.thinking,0);
    }
    const before=face.sample(3200);
    assert.equal(before.phase,'receiving');
    assert.equal(before.glance,0);
    if(action==='resume')face.signal({cue:action},3200);
    else face.reply('joy',3200);
    assert.equal(face.sample(3200).glance,before.glance);
    assert.equal(face.sample(3450).glance,0);
    face.signal({cue:'soften'},3460);
    assert.equal(face.sample(3460).glance,0);
  }
});

function direction(p){
  const m={gazeX:0,gazeY:0,poseTurn:0,poseTilt:0,headTilt:0,headY:0,breath:0,blink:0};
  applyListeningMotion(m,p);
  return [p.glance,p.thinking,p.tilt,m.poseTurn,m.poseTilt,m.headTilt,m.gazeX,-m.gazeY];
}

test('話し直しは描画した首と目だけを引き継ぎ、以前の判定と終話を即時破棄する',()=>{
  for(const t of [700,1100,2210,2360]){
    const old=start('standard');
    old.signal({cue:'pause'},200);
    old.signal({cue:'seal',quiet_ms:600},600);
    reaction(old,'concerned',610,'final');
    const prior=old.sample(t);
    const face=createListeningFace('standard',prior,t+25);
    const first=face.sample(t+25);
    assert.equal(first.phase,'listening');
    assert.equal(first.name,'neutral');
    assert.equal(first.source,'none');
    assert.equal(first.strength,0);
    assert.deepEqual(direction(first),direction(prior));
    face.signal({cue:'attention'},t+28);
    reaction(face,'surprise',t+32);
    old.reply('joy',t+35);
    let last=direction(first);
    for(let i=1;i<=6;i++){
      const p=face.sample(t+25+i*1000/30), next=direction(p);
      assert.equal(p.name,'surprise');
      for(const [j,v] of next.entries()){
        assert.ok(v>=0 && v<=last[j]);
        assert.ok(last[j]-v<=direction(first)[j]*.26+1e-9);
      }
      last=next;
    }
    assert.ok(last.every(v=>v===0));
    face.signal({cue:'pause'},t+300);
    assert.equal(face.sample(t+900).phase,'receiving');
    assert.equal(face.sample(t+900).glance,0);
  }
});

test('同一入力の再発声と返答でも、傾いた首を正面に戻す間に再び横を向かない',()=>{
  for(const event of ['resume','reply']){
    const face=start('sound');
    face.signal({cue:'pause'},200);
    face.signal({cue:'think'},600);
    const prior=face.sample(2360);
    assert.equal(prior.tilt,1);
    if(event==='resume')face.signal({cue:'resume'},2360);
    else face.reply('neutral',2360);
    assert.deepEqual(direction(face.sample(2360)),direction(prior));
    assert.equal(face.sample(2460).tilt,.5);
    assert.equal(face.sample(2460).glance,0);
    assert.ok(direction(face.sample(2560)).every(v=>v===0));
  }
});

test('心配の強さを保って目元、うなずき、瞬き、視線を重ねる',()=>{
  const face=start();
  reaction(face,'concerned',300);
  face.signal({cue:'soften'},1760);
  assert.ok(face.sample(1855).soften>.99);
  face.signal({cue:'pause',nod:true},1860);
  const p=face.sample(2075);
  assert.equal(p.phase,'receiving');assert.equal(p.name,'concerned');
  assert.equal(p.strength,.35);assert.ok(p.nod>.99);
  face.signal({cue:'think'},2260);
  assert.ok(face.sample(2325).blink>.99);
  const q=face.sample(2500);
  const movement={gazeX:2,gazeY:0,poseTurn:0,poseTilt:0,headTilt:0,headY:0,breath:0,blink:0};
  applyListeningMotion(movement,q);
  assert.ok(Object.values(movement).every(Number.isFinite));
  assert.ok(movement.gazeX>2);assert.equal(q.name,'concerned');
  assert.ok(face.sample(4020).tilt>.99);
  face.signal({cue:'resume'},4100);
  assert.equal(face.sample(4300).thinking,0);
  assert.equal(face.sample(4310).contact,1);
});

test('手動終了後は不足した静音時間だけ補い、遅い再開通知を無視する',()=>{
  const face=start();
  face.signal({cue:'seal',quiet_ms:80,nod:true},1080);
  assert.equal(face.sample(1199).phase,'listening');
  assert.equal(face.sample(1200).phase,'receiving');
  assert.equal(face.sample(1599).phase,'receiving');
  assert.equal(face.sample(1600).phase,'thinking');
  face.signal({cue:'resume'},1601);
  assert.equal(face.sample(1700).phase,'thinking');
  face.reply('joy',1750);
  assert.ok(face.sample(1865).breath>.99);
  face.pcm(1870);face.start(1900);
  assert.equal(face.sample(2050).breath,0);
});

test('先読みは選択時だけ弱く使い、笑いを先取りせず、再開や訂正で撤回する',()=>{
  for(const mode of ['early','standard','preview']){
    for(const cue of ['resume','revise','withdraw']){
      const face=start(mode);
      face.signal({cue:'pause'},1000);
      face.signal({cue:'preview',expression:'joy'},1020);
      assert.equal(face.sample(1025).name,'neutral');
      face.signal({cue:'preview',expression:'surprise'},1040);
      assert.equal(face.sample(1045).strength,mode==='preview'?.22:0);
      face.signal({cue},1110);
      assert.equal(face.sample(1115).name,'neutral');
    }
  }
});

test('先読みの思案と話中の判定だけでは考え込まない',()=>{
  const face=start();
  reaction(face,'thinking',10);
  assert.equal(face.sample(800).name,'neutral');
  face.signal({cue:'pause'},1100);
  assert.equal(face.sample(1400).name,'neutral');
  face.signal({cue:'think'},1500);
  assert.equal(face.sample(1600).name,'thinking');
  face.signal({cue:'resume'},1700);
  assert.equal(face.sample(2300).name,'neutral');
});

test('同じ顔は強め、反転は一度緩め、返答より遅い判定は捨てる',()=>{
  const face=start();
  reaction(face,'joy',100);
  assert.equal(face.sample(200).strength,.35);
  reaction(face,'joy',300,'final');
  assert.equal(face.sample(350).strength,.65);
  face.reply('concerned',450);
  assert.equal(face.sample(600).name,'neutral');
  assert.equal(face.sample(899).name,'neutral');
  assert.equal(face.sample(900).name,'concerned');
  face.start(1000);
  reaction(face,'joy',1200,'final');
  assert.equal(face.sample(1900).name,'concerned');
  const late=start();
  late.reply('surprise',100);
  reaction(late,'joy',110,'final');
  assert.equal(late.sample(990).name,'surprise');
});

test('思案中に同じ判定が届いても、返答への移行をもう一度800ms待たない',()=>{
  const face=start();
  face.signal({cue:'pause'},200);
  face.signal({cue:'think'},602);
  assert.equal(face.sample(900).name,'thinking');
  assert.equal(face.sample(900).source,'pause');
  reaction(face,'thinking',1396,'final');
  assert.equal(face.sample(1398).strength,.65);
  face.reply('surprise',1400);
  assert.equal(face.sample(1401).name,'thinking');
  assert.equal(face.sample(1402).name,'surprise');
  assert.equal(face.sample(1757).source,'reply');
});

test('話が長引けば途中の印象を解き、終話直前の印象は維持する',()=>{
  const face=start();
  reaction(face,'surprise',400);
  assert.equal(face.sample(2799).name,'surprise');
  assert.equal(face.sample(2800).name,'neutral');
  reaction(face,'concerned',3010,'final');
  assert.equal(face.sample(12000).name,'concerned');
  const ending=start();
  reaction(ending,'joy',500);
  ending.signal({cue:'pause'},1600);
  assert.equal(ending.sample(3150).name,'joy');
  ending.signal({cue:'resume'},3250);
  assert.equal(ending.sample(3280).name,'neutral');
});

test('表情の描画は400ミリ秒で変化し、逆向きの絵の重なりを抑える',()=>{
  const face=start();
  const art=createExpressionMotion(.4,new Set(['happy','concerned']),null,false);
  const at=t=>{const pose=face.sample(t);return art.sample(t/1000,expressionName(pose.name),pose.strength);};
  at(0);reaction(face,'joy',50);
  assert.equal(at(50).art_happy,0);
  assert.ok(Math.abs(at(250).art_happy-.175)<.001);
  assert.ok(Math.abs(at(450).art_happy-.35)<.001);
  face.reply('concerned',1100);
  at(1100);
  const middle=at(1300);
  assert.ok(middle.art_happy<.05&&middle.art_concerned<.08);
  assert.ok(Math.abs(at(1500).art_concerned-.65)<.001);
});
