// Bounded PCM playout shared by the developer console and finite measurements.
class RavoraPCMPlayout extends AudioWorkletProcessor{
  constructor(){
    super();this.capacity=Math.round(sampleRate*30);this.ring=new Float32Array(this.capacity);this.reset();
    this.port.onmessage=({data})=>{
      if(data.kind==='reset'){this.reset();this.turn=data.turn_id;if(data.observe===true)this.joins=[];this.held=data.hold===true;this.minimum=Math.round(sampleRate*Math.min(200,Math.max(20,data.jitter_ms??60))/1000);}
      if(data.kind==='hold'&&this.turn===data.turn_id&&!this.started)this.held=true;
      if(data.kind==='duck'&&this.turn===data.turn_id&&this.started){
        // 相づちの判定中も再生位置を進める。通知が遅れても減衰を残さない。
        this.duck=data.active?sampleRate:0;
      }
      if(data.kind==='interrupt'&&this.turn===data.turn_id){
        // 再生前なら全破棄。再生中だけ5msで減衰し、完了通知を出さない。
        this.fade=this.started&&!this.reported?Math.min(this.count,Math.round(sampleRate*.005)):0;
        this.fadeTotal=this.fade;
        if(!this.fade)this.interrupted();
      }
      if(data.kind==='pcm'){
        if(this.count+data.samples.length>this.capacity){this.port.postMessage({kind:'error',code:'PCM_QUEUE_OVERFLOW'});return;}
        if(this.joins && data.samples.length){
          if(this.joins.length<4096)this.joins.push(this.frames+this.count);
          else if(this.joins.length===4096){
            this.joins.push(Infinity);
            this.port.postMessage({kind:'boundary_limit',turn_id:this.turn});
          }
        }
        for(const value of data.samples){this.ring[this.write]=value;this.write=(this.write+1)%this.capacity;this.count++;}
        this.maximum=Math.max(this.maximum,this.count);
      }
      if(data.kind==='release'&&this.turn===data.turn_id)this.held=false;
      if(data.kind==='finish')this.end=true;
    };
  }
  interrupted(){
    // 操作者の検証用。再生完了とは別に、実際に消費した音声と破棄した残りを数える。
    this.port.postMessage({kind:'interrupted',turn_id:this.turn,frames:this.frames+this.fadeTotal,
      discarded_frames:this.count-this.fadeTotal,fade_frames:this.fadeTotal,sample_rate:sampleRate});
    this.reset();
  }
  reset(){this.turn=null;this.joins=null;this.nextJoin=0;this.read=0;this.write=0;this.count=0;this.maximum=0;this.minimum=0;this.held=false;this.started=false;this.end=false;this.reported=false;this.underflow=0;this.frames=0;this.fade=0;this.duck=0;this.level=1;}
  boundaries(before,after){
    // 本人用の観測を指定した時だけ、パケット先頭が消費されたフレームを通知。
    // 先頭を読む前に停止したパケットには完了や再生の印を付けない。
    while(this.joins && this.joins[this.nextJoin]<after){
      const offset=this.joins[this.nextJoin++];
      this.port.postMessage({kind:'boundary',turn_id:this.turn,offset,
        context_frame:currentFrame+offset-before});
    }
  }
  process(inputs,outputs){
    const output=outputs[0][0];if(!this.turn)return true;
    if(this.fade){
      const before=this.frames+this.fadeTotal-this.fade;
      for(let i=0;i<output.length&&this.fade;i++){
        output[i]=this.ring[this.read]*this.level*(--this.fade/this.fadeTotal);
        this.read=(this.read+1)%this.capacity;
      }
      if(this.joins)this.boundaries(before,this.frames+this.fadeTotal-this.fade);
      if(!this.fade)this.interrupted();
      return true;
    }
    if(!this.started&&!this.held&&(this.count>=this.minimum||this.end)){
      this.started=true;
      this.port.postMessage({kind:'started',turn_id:this.turn,context_frame:currentFrame});
    }
    const before=this.frames;
    if(this.started){
      for(let i=0;i<output.length;i++){
        if(this.duck>0){this.level=Math.max(.25,this.level-150/sampleRate);this.duck--;}
        else if(this.level<1)this.level=Math.min(1,this.level+30/sampleRate);
        if(this.count){output[i]=this.ring[this.read]*this.level;this.read=(this.read+1)%this.capacity;this.count--;this.frames++;}
        else if(!this.end)this.underflow++;
      }
    }
    if(this.joins)this.boundaries(before,this.frames);
    if(this.started&&this.end&&!this.count&&!this.reported){
      this.reported=true;this.port.postMessage({kind:'ended',turn_id:this.turn,frames:this.frames,
        underflow_frames:this.underflow,max_queue_frames:this.maximum,sample_rate:sampleRate});
    }
    return true;
  }
}
registerProcessor('ravora-pcm-playout',RavoraPCMPlayout);
