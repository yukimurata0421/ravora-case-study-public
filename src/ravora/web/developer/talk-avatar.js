import {createPngtuberSurface, loadPngtuberImages} from '/pngtuber-surface.mjs';
import {createExpressionMotion, composeExpression, expressionName} from '/expressions.mjs';
import {buildPresenceTimeline, samplePresence, presenceForSurface, createIdleGlance} from '/presence.mjs';
import {createPcmMouth, speechEnvelope} from '/articulation.mjs';

// The artwork is registered to the idle sprite. Cut out the animated eyes during a
// blink and the articulated lower face during speech. Cache at patch resolution.
function spritePatch(bitmap, offset, regions, blink, speaking) {
  if (!blink && !speaking) return bitmap;
  if (!regions) return null;
  const patch=document.createElement('canvas');
  patch.width=bitmap.width;patch.height=bitmap.height;
  const g=patch.getContext('2d');
  g.drawImage(bitmap,0,0);
  g.globalCompositeOperation='destination-out';
  if (blink) {
    for (const eye of regions.eyes) {
      g.save();
      g.translate(eye.cx-offset[0],eye.cy-offset[1]);g.scale(eye.rx,eye.ry);
      const mask=g.createRadialGradient(0,0,0,0,0,1.15);
      mask.addColorStop(0.85,'black');mask.addColorStop(1,'transparent');
      g.fillStyle=mask;g.fillRect(-1.15,-1.15,2.3,2.3);g.restore();
    }
  }
  if (speaking) {
    const {cy,ry}=regions.mouth, top=cy-ry-offset[1];
    const mask=g.createLinearGradient(0,top,0,top+ry*.35);
    mask.addColorStop(0,'transparent');mask.addColorStop(1,'black');
    g.fillStyle=mask;g.fillRect(0,0,patch.width,patch.height);
  }
  return patch;
}

// ソフトウェア描画では瞬きが開閉の2枚だけなので、目元に限って薄くまぶたを下げる。
function restingEyes(image,regions) {
  return (regions?.eyes||[]).map(({cx,cy,rx,ry})=>{
    const patch=document.createElement('canvas');
    patch.width=2*rx;patch.height=2*ry;
    const ctx=patch.getContext('2d');
    ctx.drawImage(image,cx-rx,cy-ry,2*rx,2*ry,0,0,2*rx,2*ry);
    ctx.translate(rx,ry);ctx.scale(rx,ry);
    const fade=ctx.createRadialGradient(0,0,.53,0,0,.95);
    fade.addColorStop(0,'black');fade.addColorStop(1,'transparent');
    ctx.globalCompositeOperation='destination-in';ctx.fillStyle=fade;
    ctx.fillRect(-1,-1,2,2);
    return {patch,cx,cy,rx,ry};
  });
}

export async function startAvatar(canvas, reaction, hasArtwork, {
  programClock=false, anticipating=()=>false, listeningPose=null, suppliedAsset=null,
}={}) {
  const stage=canvas.parentElement, g=canvas.getContext('2d');
  if (!g) throw new Error('CANVAS_2D_UNAVAILABLE');
  const asset=suppliedAsset || (hasArtwork ? await (await fetch('/demo-avatar')).json() : null);
  const sprites={...asset?.images}, names=new Set();
  for(const name of ['happy','surprise','thinking','concerned']){
    if(asset?.expressions?.[name]){
      sprites['expr_'+name]=asset.expressions[name];names.add(name);
    }
  }
  const images=asset ? await loadPngtuberImages({images:sprites}) : null;
  const patches=new Map(), spriteActing=createExpressionMotion(.22,names,null,false);
  // 描画先を共有する配信・通常会話では従来の動きと速度をそのまま使う。
  let layered=null, layeredSurface=null, glanceLoading=false, eyesAtRest=null;
  const plan=buildPresenceTimeline([],180,20261116), glance=createIdleGlance(20261116);
  let surface, acting, mouth, clock, origin, last=-Infinity, weight=0;
  let gesture='none',gestureAt=0,attentionAt=-Infinity;
  const idle={open:0,width:1,shape:'closed',db:-100,vowels:null};
  stage.dataset.renderer='sprites';
  function draw(now, programElapsed=null){
    if(!programClock){
      requestAnimationFrame(draw);
      if(document.hidden||now-last<1000/30-1)return;
    }
    const dt=Math.min(.1,(now-last)/1000);last=now;
    const t=now/1000, elapsed=programClock?programElapsed:(clock?clock.currentTime-origin:null);
    const playing=elapsed!==null&&elapsed>=0&&Boolean(mouth);
    const lip=playing?mouth.sample(elapsed):{...idle};
    const movement=samplePresence(t%180,plan,.75,Math.max(0,Math.min(1,(lip.db+40)/25)));
    const pose=listeningPose?.(now,movement);
    if(pose && (!layered || layeredSurface!==surface)){
      layeredSurface=surface;
      layered=createExpressionMotion(.4,surface?.expressionNames||names,null,false);
      (acting||spriteActing).reset();
    }
    // 入力と判定はすぐに破棄し、表示中の表情だけ同じ補間器で静かに解く。
    const directed=layered?.sample(t,expressionName(pose?.name),pose?.strength??0);
    if(!pose && layered && !layered.isMoving(t))layered=null;
    // 先行表情と再生終了後に残る絵の口は隠す。
    const holdMouth=!playing&&(anticipating()||(!pose&&Boolean(layered)));
    const age=now-attentionAt;
    const listening=!playing&&!pose&&age>=0&&age<700;
    const attention=listening?Math.min(1,age/100,(700-age)/300):0;
    const lift=listening&&age<400?Math.sin(Math.PI*age/400):0;
    movement.gazeX*=1-attention;
    movement.gazeY*=1-attention;
    movement.headY-=1.6*lift;
    const gesturePhase=(now-gestureAt)/900;
    if(gesturePhase>=0&&gesturePhase<1){
      const amount=Math.sin(Math.PI*gesturePhase);
      if(gesture==='look_away'){movement.gazeX+=3*amount;movement.poseTurn+=.18*amount;movement.bodyX+=1.5*amount;}
      if(gesture==='nod'){movement.headY+=2.5*amount;movement.breath+=1.5*amount;}
    }
    lip.blink=movement.blink;
    if(surface){
      const emotion=directed||acting.sample(t,expressionName(reaction()),.65);
      const face=composeExpression(lip,emotion,playing,holdMouth);
      const target=playing?speechEnvelope(mouth.span(elapsed),elapsed):0;
      weight=Math.max(weight-dt/.4,Math.min(weight+dt/.12,target));
      face.expression.restPose=face.expression.mouthArt=holdMouth?0:1-weight;
      movement.idleGlance=glance(t,!playing&&!listening&&(!pose||pose.phase==='idle'));
      face.expression.browRaise=Math.min(1,(face.expression.browRaise||0)+.2*lift+(pose?.soften||0)*.16);
      surface.render(face.open,face.blink,face.width,face.expression,presenceForSurface(movement,face.expression.tilt),face.vowels);
    }else if(!images){
      // A synthetic face makes the playback clock visible without redistributing avatar artwork.
      g.clearRect(0,0,canvas.width,canvas.height);
      g.save();g.translate(canvas.width/2+movement.bodyX,canvas.height*.46+movement.breath);
      const mood=directed||spriteActing.sample(t,expressionName(reaction()),1);
      g.rotate(mood.tilt);
      g.fillStyle='#f7debd';g.beginPath();g.ellipse(0,0,260,225,0,0,Math.PI*2);g.fill();
      g.fillStyle='#303342';
      for(const x of [-91,91]){
        g.beginPath();g.ellipse(x+3*(mood.gazeX+movement.gazeX),-28+mood.gazeY+movement.headY,18,Math.max(3,(21+10*mood.wide-5*mood.squint)*(1-lip.blink)),0,0,Math.PI*2);g.fill();
      }
      for(const side of [-1,1]){
        const x=side*91, y=-66-mood.browRaise*12, tilt=side*mood.browTilt*12;
        g.lineWidth=6;g.strokeStyle=g.fillStyle;g.beginPath();g.moveTo(x-22,y-tilt);g.lineTo(x+22,y+tilt);g.stroke();
      }
      g.beginPath();
      if(lip.open>.1){g.ellipse(0,87,47,9+lip.open*45,0,0,Math.PI*2);g.fill();}
      else{g.lineWidth=8;g.strokeStyle=g.fillStyle;g.moveTo(-40,78);g.quadraticCurveTo(0,91+28*mood.smile,40,78);g.stroke();}
      g.restore();
    }else{
      const blink=lip.blink>.4, talk=lip.open>.10;
      const bitmap=images[talk?(blink?'talking_blink':'talking'):(blink?'blink':'idle')];
      g.clearRect(0,0,canvas.width,canvas.height);
      const h=canvas.height,w=h*bitmap.width/bitmap.height;
      const scale=h/bitmap.height;
      const x=(canvas.width-w)/2+movement.bodyX,y=movement.breath-2*lift;
      if(pose){
        if(!glanceLoading && asset.idleGlance){
          glanceLoading=true;
          loadPngtuberImages({images:{},idleGlance:asset.idleGlance},images).catch(()=>{});
        }
        // GPUなしでも首・目線・息を同じ再生時計で動かす。元の絵と顔の差分は同時に移す。
        const pivotX=canvas.width/2,pivotY=h*.78;
        g.save();
        g.translate(pivotX+scale*3*pose.thinking,pivotY+scale*(10*pose.nod+2.8*pose.soften-2*pose.contact-3*pose.breath));
        // 視線を外すだけの間は全身画像の回転と再標本化を避ける。
        if(pose.tilt>0)g.rotate(.032*pose.tilt);
        g.scale(1,1-.009*pose.nod);
        g.translate(-pivotX,-pivotY);
      }
      g.drawImage(bitmap,x,y,w,h);
      const emotion=directed||spriteActing.sample(t,expressionName(reaction()),1);
      for(const name of names){
        const amount=emotion['art_'+name];
        if(amount<=0)continue;
        const maskMouth=playing||holdMouth;
        const key=name+'-'+blink+'-'+maskMouth, offset=asset.expressions[name].offset;
        if(!patches.has(key))patches.set(key,spritePatch(images['expr_'+name],offset,asset.regions,blink,maskMouth));
        const patch=patches.get(key);
        if(patch){
          g.globalAlpha=amount;
          g.drawImage(patch,x+offset[0]*scale,y+offset[1]*scale,patch.width*scale,patch.height*scale);
        }
      }
      g.globalAlpha=1;
      if(pose){
        if(!blink&&!playing&&pose.soften>0){
          eyesAtRest??=restingEyes(images.idle,asset.regions);
          g.globalAlpha=Math.min(1,pose.soften*4)*(1-.5*pose.strength);
          for(const {patch,cx,cy,rx,ry} of eyesAtRest){
            const half=ry*(1-.15*pose.soften);
            g.drawImage(patch,x+(cx-rx)*scale,y+(cy-half+1.6*pose.soften)*scale,2*rx*scale,2*half*scale);
          }
          g.globalAlpha=1;
        }
        const glance=4*pose.glance;
        if(!blink && glance>0){
          // 0は元の目。隣り合う視線の絵の間を補間し、小さな移動も段差にしない。
          for(let key=Math.max(1,Math.floor(glance));key<=Math.ceil(glance);key++){
            const eyes=images['glance_'+key],layer=asset.idleGlance?.[key];
            if(!eyes||!layer)continue;
            g.globalAlpha=Math.min(1,glance-key+1);
            g.drawImage(eyes,x+layer.offset[0]*scale,y+layer.offset[1]*scale,eyes.width*scale,eyes.height*scale);
          }
          g.globalAlpha=1;
        }
        g.restore();
      }
    }
    const mouthState=lip.open>.1?'open':'closed';
    if(stage.dataset.mouth!==mouthState)stage.dataset.mouth=mouthState;
  }
  if(!programClock)requestAnimationFrame(draw);
  const probe=asset&&document.createElement('canvas').getContext('webgl2');
  let accelerated=false;
  if(probe){
    const info=probe.getExtension('WEBGL_debug_renderer_info');
    const renderer=probe.getParameter(info?info.UNMASKED_RENDERER_WEBGL:probe.RENDERER);
    accelerated=!/swiftshader|llvmpipe|software (rasterizer|renderer)|basic render driver/i.test(renderer);
    probe.getExtension('WEBGL_lose_context')?.loseContext();
  }
  if(accelerated){
    const ready=loadPngtuberImages(asset,images).then(()=>{
      const rig=createPngtuberSurface(images,asset);
      rig.resize(programClock?canvas.height:1080);
      acting=createExpressionMotion(.4,rig.expressionNames,20261116,false);
      // Display WebGL directly so presenting a frame needs no GPU-to-2D readback.
      rig.canvas.className='avatar-rig';rig.canvas.setAttribute('aria-hidden','true');
      canvas.after(rig.canvas);
      rig.canvas.addEventListener('webglcontextlost',()=>{
        surface=null;rig.canvas.remove();stage.dataset.renderer='sprites';
      },{once:true});
      surface=rig;stage.dataset.renderer='rig';
    }).catch(()=>{}); // Keep the animated poses when the GPU or textures are unavailable.
    if(programClock)await ready;
  }
  return {
    frame(seconds, elapsed){draw(seconds*1000, elapsed);return surface?.canvas||canvas;},
    rewind(){
      if(!programClock)return;
      last=-Infinity; weight=0; layered=null; spriteActing.reset(); acting?.reset();
      gesture='none';attentionAt=-Infinity;
    },
    reset(sampleRate=24000){mouth=createPcmMouth(sampleRate);clock=null;gesture='none';attentionAt=-Infinity;},
    attend(now=performance.now()){if(!clock)attentionAt=now;},
    relax(){gesture='none';attentionAt=-Infinity;},
    motion(name,now=performance.now()){if(['none','look_away','nod'].includes(name)){gesture=name;gestureAt=now;}},
    pcm(samples){mouth?.push(samples);},
    start(context,frame){clock=context;origin=frame/context.sampleRate;},
    finish(){mouth?.finish();},
    stop(){clock=null;mouth=null;gesture='none';attentionAt=-Infinity;}
  };
}
