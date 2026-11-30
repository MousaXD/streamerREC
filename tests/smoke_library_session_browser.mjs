// Synthetic browser regression: expired session must not look like deleted media.
import {mkdtempSync, readFileSync, writeFileSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {spawnSync} from 'node:child_process';
import {pathToFileURL} from 'node:url';
const dir=mkdtempSync(join(tmpdir(),'streamrec-library-session-'));
try {
  const html=readFileSync(new URL('../index.html',import.meta.url),'utf8');
  const mock=`<script>
    let signedIn=true,failLibrary=false,failRoot=false,holdRoot=false,pendingRoot=null,rootFetches=0,failChannels=false;
    const fixtureAccount={id:'a'.repeat(24),name:'Fixture',platform:'Bigo',recordings:14,live_recordings:14,clips:0,duration_seconds:28140,unknown_durations:0,bytes:2870000000};
    const fixtureRecordings=Array.from({length:14},(_,i)=>({id:String(i),filename:'fixture-'+i+'.mp4',status:'completed',created_at:i,duration_seconds:60,bytes:100}));
    const response=(data,status=200)=>new Response(JSON.stringify(data),{status,headers:{'Content-Type':'application/json'}});
    window.fetch=async(path,opt)=>{let status=200,data={};if(path==='/api/version')data={hardened:true};else if(path==='/api/account')data={exists:true,username:'fixture'};else if(path==='/api/account/login')signedIn=true;else if(path==='/api/health')data={active:0};else if(!signedIn){status=401;data={detail:'Unauthorized'}}else if(path==='/api/channels'){if(failChannels)return response({detail:'Unavailable'},503);data=[{id:'fixture-channel',display_name:'Fixture',platform:'Bigo'}]}else if(path==='/api/library'){rootFetches++;if(failRoot)return response({detail:'Unavailable'},503);if(holdRoot)return new Promise(resolve=>pendingRoot={resolve,signal:opt.signal});data={accounts:[fixtureAccount]}}else if(path.startsWith('/api/library/transcripts?'))data={limit:100,matches:[{id:'0',filename:'fixture.mp4',start:12,end:15,text:'<b>literal text</b>'}]};else if(path.startsWith('/api/library/')){if(failLibrary){status=503;data={detail:'Unavailable'}}else data={account:fixtureAccount,recordings:fixtureRecordings}}return response(data,status)};
  </script>`;
  const test=`<script>
  (async()=>{try{await new Promise(r=>setTimeout(r,50));clearInterval(pollTimer);acc.exists=true;acc.authed=true;acc.username='fixture';hardened=true;
    failChannels=true;await fetchChannels();if($('channelNotice').hidden||!$('grid').querySelector('[role="switch"]'))throw Error('Dashboard refresh failure hid loaded channels or its warning');
    failChannels=false;await fetchChannels();if(!$('channelNotice').hidden||$('grid').querySelector('[role="switch"]').getAttribute('aria-checked')!=='true')throw Error('Dashboard recovery or monitoring control failed');
    failRoot=true;switchView('recordings');await fetchRecordings();if(!$('libraryGroups').textContent.includes('Could not load')||$('libraryGroups').textContent.includes('Loading library')||$('libraryHead').querySelector('.library-totals'))throw Error('Initial library error presented misleading loading or totals');
    failRoot=false;holdRoot=true;const slow=fetchRecordings();const count=rootFetches;await fetchRecordings(true);if(rootFetches!==count||pendingRoot.signal.aborted)throw Error('Poll superseded an in-flight library load');
    holdRoot=false;pendingRoot.resolve(response({accounts:[fixtureAccount]}));await slow;
    const accountButton=$('libraryGroups').querySelector('.library-account');accountButton.focus();await fetchRecordings(true);if(document.activeElement!==accountButton||!accountButton.isConnected)throw Error('Unchanged poll discarded keyboard focus');
    holdRoot=true;const superseded=fetchRecordings();const old=pendingRoot;holdRoot=false;openLibraryAccount(fixtureAccount.id);await fetchRecordings();if(!old.signal.aborted)throw Error('Navigation did not cancel the old library request');
    old.resolve(response({accounts:[]}));await superseded;if($('recGrid').querySelectorAll('.rec-card').length!==14)throw Error('Old library response overwrote current account');
    failLibrary=true;openLibraryAccount(fixtureAccount.id);await fetchRecordings();
    if(!$('recGrid').textContent.includes('Could not load')||$('recGrid').textContent.includes('No saved recordings'))throw Error('Failed request masqueraded as empty library');
    failLibrary=false;await fetchRecordings();if($('recGrid').querySelectorAll('.rec-card').length!==14)throw Error('14 recordings did not render');
    if($('rq').getAttribute('aria-label')!=='Search recordings'||!$('recGrid').querySelector('button.rec-thumb')||$('recGrid').querySelector('[title="Favorite"]').getAttribute('aria-pressed')!=='false')throw Error('Accessible recording controls missing');
    failLibrary=true;await fetchRecordings();if($('recGrid').querySelectorAll('.rec-card').length!==14||!$('recGrid').textContent.includes('Showing last received data'))throw Error('Refresh failure did not preserve recording cards');
    failLibrary=false;await fetchRecordings();if($('recGrid').textContent.includes('Showing last received data'))throw Error('Refresh warning persisted after recovery');
    $('libraryDay').value='2000-01-01';renderRecordings();if(!$('recGrid').textContent.includes('No recordings match your filters')||$('recGrid').querySelector('.rec-card'))throw Error('Date filter gave misleading empty state');$('libraryDay').value='';renderRecordings();
    fixtureRecordings[0].tags=['Music'];fixtureRecordings[0].collections=['Concerts'];fixtureRecordings[0].broadcast_key='fixture-room';fixtureRecordings[1].broadcast_key='fixture-room';await fetchRecordings();
    $('libraryTag').value='Music';renderRecordings();if($('recGrid').querySelectorAll('.rec-card').length!==1)throw Error('Tag filter failed');
    $('libraryTag').value='';$('libraryCollection').value='Concerts';renderRecordings();if($('recGrid').querySelectorAll('.rec-card').length!==1)throw Error('Collection filter failed');
    $('libraryCollection').value='';$('recSort').value='broadcast';renderRecordings();if(!$('recGrid').textContent.includes('Identified broadcast · 2 file(s)'))throw Error('Broadcast grouping failed');
    openLabels('0');if($('labelTags').value!=='Music'||$('labelCollections').value!=='Concerts')throw Error('Label edit initialization failed');closeLabels();
    openTranscriptSearch();$('transcriptGlobalQuery').value='literal';await searchLibraryTranscripts();if(!$('transcriptGlobalRows').textContent.includes('<b>literal text</b>')||$('transcriptGlobalRows').querySelector('span b'))throw Error('Subtitle search did not render plain text');closeTranscriptSearch();
    signedIn=false;await fetchRecordings();if(acc.authed||!$('accOv').classList.contains('open')||$('accLogin').style.display!=='flex'||$('recGrid').querySelectorAll('.rec-card').length)throw Error('Expired session was not handled');
    $('alUser').value='fixture';$('alPass').value='synthetic';await loginAcc();await fetchRecordings();openLibraryAccount(fixtureAccount.id);await fetchRecordings();if(!acc.authed||$('recGrid').querySelectorAll('.rec-card').length!==14)throw Error('Re-login failed to restore library');
    document.body.dataset.librarySmoke='PASS';
  }catch(e){document.body.dataset.librarySmoke='FAIL';document.body.dataset.libraryError=String(e)}})();</script>`;
  const path=join(dir,'fixture.html');writeFileSync(path,html.replace('<script>',mock+'<script>').replace('</body>',test+'</body>'));
  const result=spawnSync(process.env.CHROME_BIN||'google-chrome',['--headless','--disable-gpu','--no-sandbox','--disable-background-networking','--no-first-run','--no-default-browser-check','--user-data-dir='+join(dir,'profile'),'--virtual-time-budget=3000','--dump-dom',pathToFileURL(path).href],{encoding:'utf8',timeout:20000,maxBuffer:8*1024*1024});
  if(result.status!==0||!result.stdout?.includes('data-library-smoke="PASS"'))throw Error('Library browser test failed: '+(result.stdout?.match(/data-library-error="([^"]*)"/)?.[1]||result.error||result.stderr?.slice(-500)));
  console.log('Dashboard refresh recovery, library request cancellation and polling, keyboard focus, load/refresh errors, filters, 14 cards, expired-session recovery: PASS');
} finally {rmSync(dir,{recursive:true,force:true})}
