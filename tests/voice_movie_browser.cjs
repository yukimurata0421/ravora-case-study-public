// Start with the real WebSocket greeting. Only the physical microphone is replaced.
const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const address=require('node:fs').readFileSync(0,'utf8');
async function exercise(browser){
  const context=await browser.newContext({locale:'en-US',viewport:{width:1280,height:850}});
  const page=await context.newPage();
  page.setDefaultTimeout(12000);
  const errors=[],events=[];
  page.on('websocket',ws=>{
    for(const direction of ['framesent','framereceived'])ws.on(direction,({payload})=>{
      if(typeof payload!=='string')return;
      const {kind,code}=JSON.parse(payload);
      if(!kind.startsWith('evaluation'))events.push([kind,code]);
    });
  });
  page.on('pageerror',e=>errors.push(e.message));
  page.on('response',r=>{if(r.status()>=400) errors.push([r.status(),new URL(r.url()).pathname]);});
  await context.route('**/*',route=>new URL(route.request().url()).origin===new URL(address).origin?
    route.continue():route.abort());
  try{
    await page.goto(address);
    const button=page.locator('#movie-toggle');
    const phase=name=>page.waitForSelector('#movie-toggle[data-phase='+name+']',{timeout:30000});
    await phase('idle');
    await button.click();
    await phase('recording');
    await page.waitForTimeout(300);
    await page.locator('#talk').hover();
    await page.mouse.down();
    await page.waitForTimeout(1450);
    await page.mouse.up();
    await page.waitForFunction(()=>window.ravoraTalkDiagnostics.playedAcks===1);
    await page.waitForTimeout(1350);
    await button.click();
    await phase('ready');
    const saved=page.waitForEvent('download');
    await button.click();
    await (await saved).saveAs(process.argv[2]);
    await page.waitForFunction(()=>document.querySelector('#movie-video').readyState>=1);
    await page.click('#movie-review');
    await page.click('#movie-remove');
    await phase('idle');
    await button.click();
    await phase('recording');
    await button.click();
    await phase('idle');
    assert.match(await page.innerText('#movie-status'),/shorter than 3 seconds/);
    assert.equal(await page.evaluate(()=>window.ravoraTalkDiagnostics.socketErrors),0);
    assert.deepEqual(errors,[]);
    console.log('Authenticated console, playback confirmation, clip download and short-clip rejection passed.');
  }catch(e){
    console.error(errors,events,await page.locator('#status').textContent({timeout:500}).catch(()=>''),
      await page.locator('#movie-status').textContent({timeout:500}).catch(()=>''));
    throw e;
  }finally{await context.close();}
}
(async()=>{
  const browser=await chromium.launch({headless:true,executablePath:process.env.CHROMIUM_PATH,
    args:['--disable-gpu','--disable-background-networking','--disable-sync','--mute-audio',
          '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1','--autoplay-policy=no-user-gesture-required']});
  try{await exercise(browser);}finally{await browser.close();}
})().catch(err=>{console.error(String(err).replaceAll(address,'<console>')); process.exitCode=1;});
