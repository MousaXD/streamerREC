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
    let signedIn=true,failLibrary=false;
    const fixtureAccount={id:'a'.repeat(24),name:'Fixture',platform:'Bigo',recordings:14,live_recordings:14,clips:0,duration_seconds:28140,unknown_durations:0,bytes:2870000000};
    const fixtureRecordings=Array.from({length:14},(_,i)=>({id:String(i),filename:'fixture-'+i+'.mp4',status:'completed',created_at:i,duration_seconds:60,bytes:100}));
    window.fetch=async(path,opt)=>{let status=200,data={};if(path==='/api/version')data={hardened:true};else if(path==='/api/account')data={exists:true,username:'fixture'};else if(path==='/api/account/login')signedIn=true;else if(path==='/api/health')data={active:0};else if(!signedIn){status=401;data={detail:'Unauthorized'}}else if(path==='/api/channels')data=[];else if(path==='/api/library')data={accounts:[fixtureAccount]};else if(path.startsWith('/api/library/transcripts?'))data={limit:100,matches:[{id:'0',filename:'fixture.mp4',start:12,end:15,text:'<b>literal text</b>'}]};else if(path.startsWith('/api/library/')){if(failLibrary){status=503;data={detail:'Unavailable'}}else data={account:fixtureAccount,recordings:fixtureRecordings}}return new Response(JSON.stringify(data),{status,headers:{'Content-Type':'application/json'}})};
  </script>`;
  const test=`<script>
  (async()=>{try{await new Promise(r=>setTimeout(r,50));clearInterval(pollTimer);acc.exists=true;acc.authed=true;acc.username='fixture';hardened=true;switchView('recordings');await fetchRecordings();
    failLibrary=true;openLibraryAccount(fixtureAccount.id);await fetchRecordings();
    if(!$('recGrid').textContent.includes('Could not load')||$('recGrid').textContent.includes('No saved recordings'))throw Error('Failed request masqueraded as empty library');
    failLibrary=false;await fetchRecordings();if($('recGrid').querySelectorAll('.rec-card').length!==14)throw Error('14 recordings did not render');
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
  console.log('Library load errors, 14 cards, expired-session login prompt, re-login recovery: PASS');
} finally {rmSync(dir,{recursive:true,force:true})}
