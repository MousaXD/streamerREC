// Synthetic backup controls. No production credentials, uploads or deletes.
import {mkdtempSync, readFileSync, writeFileSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {spawnSync} from 'node:child_process';
import {pathToFileURL} from 'node:url';
const dir=mkdtempSync(join(tmpdir(),'streamrec-backup-browser-'));
try {
  const html=readFileSync(new URL('../index.html',import.meta.url),'utf8');
  const mock=`<script>
  const requests=[];let destination='';let auto=false;const ref={destination:'gdrive:Backup',media:'StreamRec/TikTok/fixture/r1/sample.mp4',verified_at:100};
  window.confirm=()=>true;
  window.fetch=async(path,opt)=>{requests.push([path,opt?.method]);let data={};if(path==='/api/version')data={hardened:true};else if(path==='/api/account')data={exists:true,username:'fixture'};else if(path==='/api/channels')data=[];else if(path==='/api/backup/settings'){let body=JSON.parse(opt.body);destination=body.destination;auto=body.auto_sync;data=status()}else if(path==='/api/backup/destinations')data={remotes:['gdrive:']};else if(path==='/api/backup')data=status();return new Response(JSON.stringify(data),{status:200,headers:{'Content-Type':'application/json'}})};
  function status(){return {destination,auto_sync:auto,interval_minutes:30,worker_available:true,progress:{running:false},counts:{pending:1,verified:0,backup_only:1,unverified:0,different_destination:0,outdated:0},recordings:[{id:'r1',account:'Fixture creator',platform:'TikTok',filename:'sample.mp4',bytes:100,local_available:false,status:'backup_only',backup:ref},{id:'r2',account:'Second creator',platform:'Bigo',filename:'new.mp4',bytes:200,local_available:true,status:'pending'}]}}
  </script>`;
  const test=`<script>
  (async()=>{try{await new Promise(r=>setTimeout(r,60));clearInterval(pollTimer);acc.exists=true;acc.authed=true;openBackup();await loadBackup(true);
    if($('backupRemote').options.length!==2||!$('backupSync').disabled)throw Error('Remote choices or default disabled sync incorrect');
    if(!$('backupRows').textContent.includes('Fixture creator')||!$('backupRows').textContent.includes('Restore local file'))throw Error('Backup-only ownership or restore control missing');
    $('backupDestination').value='gdrive:Backup';$('backupAuto').checked=true;await saveBackup();if($('backupSync').disabled||!auto)throw Error('Saving destination/auto-sync failed');
    $('backupSearch').value='r2';renderBackupRows();if($('backupRows').querySelectorAll('.backup-row').length!==1)throw Error('Filter failed');
    await backupRecord('r2','evict');if(!requests.some(r=>r[0]==='/api/backup/r2/evict'&&r[1]==='POST'))throw Error('Verified local removal not requested');
    document.body.dataset.backupSmoke='PASS';
  }catch(e){document.body.dataset.backupSmoke='FAIL';document.body.dataset.backupError=String(e)}})();</script>`;
  const path=join(dir,'fixture.html');writeFileSync(path,html.replace('<script>',mock+'<script>').replace('</body>',test+'</body>'));
  const r=spawnSync(process.env.CHROME_BIN||'google-chrome',['--headless','--disable-gpu','--no-sandbox','--disable-background-networking','--no-first-run','--no-default-browser-check','--user-data-dir='+join(dir,'profile'),'--virtual-time-budget=3000','--dump-dom',pathToFileURL(path).href],{encoding:'utf8',timeout:20000,maxBuffer:8*1024*1024});
  if(r.status!==0||!r.stdout?.includes('data-backup-smoke="PASS"'))throw Error('Backup browser test failed: '+(r.stdout?.match(/data-backup-error="([^"]*)"/)?.[1]||r.error||r.stderr?.slice(-500)));
  console.log('Backup destination, auto-sync, creator identity, search and verified local removal controls: PASS');
} finally {rmSync(dir,{recursive:true,force:true})}
