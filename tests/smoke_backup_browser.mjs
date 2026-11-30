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
  window.fetch=async(path,opt)=>{requests.push([path,opt?.method]);let data={};if(path==='/api/version')data={hardened:true};else if(path==='/api/account')data={exists:true,username:'fixture'};else if(path==='/api/channels')data=[];else if(path==='/api/backup/settings'){let body=JSON.parse(opt.body);destination=body.destination;auto=body.auto_sync;data=status()}else if(path==='/api/backup/destinations')data={remotes:['gdrive:']};else if(path.startsWith('/api/backup/folders')){const params=new URL(path,'http://localhost').searchParams,folder=params.get('path'),hidden=params.get('show_hidden')==='true';data=folder==='/home/fixture'?{path:folder,parent:null,selectable:false,folders:hidden?[{name:'.local',path:'/home/fixture/.local'}]:[]}:folder==='/home/fixture/.local'?{path:folder,parent:'/home/fixture',selectable:true,folders:[],free_bytes:10000000,same_disk:true}:folder==='/media'?{path:'/media',parent:null,selectable:false,folders:[{name:'Backup disk',path:'/media/Backup disk'}]}:folder==='/media/Backup disk'?{path:folder,parent:'/media',selectable:true,folders:[],free_bytes:10000000,same_disk:false}:{path:null,parent:null,selectable:false,folders:[{name:'Removable drives',path:'/media'}]}}else if(path==='/api/backup')data=status();return new Response(JSON.stringify(data),{status:200,headers:{'Content-Type':'application/json'}})};
  function status(){return {destination,auto_sync:auto,interval_minutes:30,worker_available:true,progress:{running:false},counts:{pending:1,verified:0,backup_only:1,unverified:0,different_destination:0,outdated:0},recordings:[{id:'r1',account:'Fixture creator',platform:'TikTok',filename:'sample.mp4',bytes:100,local_available:false,status:'backup_only',backup:ref},{id:'r2',account:'Second creator',platform:'Bigo',filename:'new.mp4',bytes:200,local_available:true,status:'pending'}]}}
  </script>`;
  const test=`<script>
  (async()=>{try{await new Promise(r=>setTimeout(r,60));clearInterval(pollTimer);acc.exists=true;acc.authed=true;openBackup();await loadBackup(true);
    if($('backupRemote').options.length!==3||!$('backupSync').disabled||$('backupDestination'))throw Error('Remote choices or default disabled sync incorrect');
    if(!$('backupRows').textContent.includes('Fixture creator')||!$('backupRows').textContent.includes('Restore local file'))throw Error('Backup-only ownership or restore control missing');
    chooseBackupDestination('gdrive:');if(backupDraft!=='gdrive:StreamRecBackups')throw Error('Cloud preset failed');await openBackupFolder();await browseBackupFolder('/home/fixture');if($('folderList').textContent.includes('.local'))throw Error('Hidden folders shown by default');$('folderShowHidden').checked=true;await toggleBackupHidden();if(!$('folderList').textContent.includes('.local'))throw Error('Hidden folder not shown');await browseBackupFolder('/home/fixture/.local');if($('folderSelect').disabled)throw Error('Hidden folder selection disabled');$('folderShowHidden').checked=false;await toggleBackupHidden();if(backupFolderData.path!=='/home/fixture')throw Error('Hidden folder navigation did not return to visible parent');await browseBackupFolder('/media');if($('folderSelect').disabled!==true||!$('folderList').textContent.includes('Backup disk'))throw Error('Folder roots failed');await browseBackupFolder('/media/Backup disk');if($('folderSelect').disabled)throw Error('Writable folder disabled');selectBackupFolder();if(backupDraft!=='/media/Backup disk'||$('backupRemote').value!=='custom')throw Error('Folder selection failed');await openBackupFolder();closeBackupFolder();if(backupDraft!=='/media/Backup disk')throw Error('Cancel changed destination');$('backupAuto').checked=true;await saveBackup();if($('backupSync').disabled||!auto||destination!=='/media/Backup disk')throw Error('Saving selected folder/auto-sync failed');
    $('backupSearch').value='r2';renderBackupRows();if($('backupRows').querySelectorAll('.backup-row').length!==1)throw Error('Filter failed');
    await backupRecord('r2','evict');if(!requests.some(r=>r[0]==='/api/backup/r2/evict'&&r[1]==='POST'))throw Error('Verified local removal not requested');
    renderBackupJob({id:'fixture-job',action:'sync',state:'running',done:1,total:2,succeeded:1},{running:true,transfer:{bytes:1048576,total_bytes:2097152,speed:1048576,eta_seconds:1,updated_at:Date.now()/1000}});
    if(!$('backupJob').textContent.includes('1.0 MB/s')||!$('backupJob').textContent.includes('Copy ETA'))throw Error('Transfer statistics missing');
    document.body.dataset.backupSmoke='PASS';
  }catch(e){document.body.dataset.backupSmoke='FAIL';document.body.dataset.backupError=String(e)}})();</script>`;
  const path=join(dir,'fixture.html');writeFileSync(path,html.replace('<script>',mock+'<script>').replace('</body>',test+'</body>'));
  const r=spawnSync(process.env.CHROME_BIN||'google-chrome',['--headless','--disable-gpu','--no-sandbox','--disable-background-networking','--no-first-run','--no-default-browser-check','--user-data-dir='+join(dir,'profile'),'--virtual-time-budget=3000','--dump-dom',pathToFileURL(path).href],{encoding:'utf8',timeout:20000,maxBuffer:8*1024*1024});
  if(r.status!==0||!r.stdout?.includes('data-backup-smoke="PASS"'))throw Error('Backup browser test failed: '+(r.stdout?.match(/data-backup-error="([^"]*)"/)?.[1]||r.error||r.stderr?.slice(-500)));
  console.log('Backup cloud preset, folder navigation, selection/cancel, auto-sync, creator identity and removal controls: PASS');
} finally {rmSync(dir,{recursive:true,force:true})}
