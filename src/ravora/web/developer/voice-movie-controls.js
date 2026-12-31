// Only UI commands and progress pass through this module.
export function movieControls($,send){
  const $text=(id,text)=>{$(id).textContent=text;};
  // The active session grants recording access.
  let moviePhase='idle', movieEnabled=false;
  const movieButton=$('movie-toggle'), movieBar=$('movie-bar');
  function command(action){
    if(movieEnabled)send(action);
  }
  function visibility(enabled){
    if(enabled===movieEnabled)return;
    movieEnabled=enabled;
    movieButton.hidden=movieBar.hidden=!enabled;
    if(enabled)command('pulse');
    else moviePhase='idle';
  }
  function report({phase,message,elapsed}){
    if(!movieEnabled||!['idle','starting','recording','encoding','ready'].includes(phase))return;
    moviePhase=phase;
    const live=phase==='recording',ready=phase==='ready';
    const t=Math.floor(elapsed/1000),pad=n=>String(n).padStart(2,'0');
    movieButton.dataset.phase=phase;
    movieButton.disabled=['starting','encoding'].includes(phase);
    movieButton.textContent=({idle:'Start recording',starting:'Preparing…',recording:'Stop recording',encoding:'Encoding…',ready:'Save MP4'})[phase];
    movieBar.toggleAttribute('data-live',live);
    $text('movie-clock',live?'REC '+pad(Math.floor(t/60))+':'+pad(t%60):'MP4');
    $text('movie-status',message||({
      idle:'Record the host microphone, reply audio and timing chart for 3 seconds to 2 minutes. Nothing is posted.',
      starting:'録画のPreparing…',recording:'Talk into the host microphone. Recording stops after two minutes.',
      ready:'Preview the recording below.',
      encoding:'Keep this page open while the host encodes the video.'
    })[phase]);
    $('movie-cancel').hidden=!live&&!ready;
    $('movie-cancel').textContent=ready?'Close':'Discard clip';
  }
  movieButton.onclick=()=>{
    command(moviePhase==='ready'?'download':moviePhase==='recording'?'stop':'start');
  };
  $('movie-cancel').onclick=()=>command(moviePhase==='ready'?'remove':'cancel');
  return {command,visibility,report};
}
