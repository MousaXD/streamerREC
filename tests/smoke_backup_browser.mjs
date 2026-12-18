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
  const requests=[];let destination='';let auto=false,interval=30,lastFinished=Date.now()/1000-60,failBackup=false,largeBackup=false;const ref={destination:'gdrive:Backup',media:'StreamRec/TikTok/fixture/r1/sample.mp4',verified_at:100};
  window.confirm=()=>true;
  window.fetch=async(path,opt)=>{requests.push([path,opt?.method,opt?.body]);let data={};if(path==='/api/version')data={hardened:true};else if(path==='/api/account')data={exists:true,username:'fixture'};else if(path==='/api/channels')data=[];else if(path==='/api/backup/settings'){let body=JSON.parse(opt.body);destination=body.destination;auto=body.auto_sync;interval=body.interval_minutes;data=status()}else if(path==='/api/backup/destinations')data={remotes:['gdrive:']};else if(path.startsWith('/api/backup/folders')){const params=new URL(path,'http://localhost').searchParams,folder=params.get('path'),hidden=params.get('show_hidden')==='true';data=folder==='/home/fixture'?{path:folder,parent:null,selectable:false,folders:hidden?[{name:'.local',path:'/home/fixture/.local'}]:[]}:folder==='/home/fixture/.local'?{path:folder,parent:'/home/fixture',selectable:true,folders:[],free_bytes:10000000,same_disk:true}:folder==='/media'?{path:'/media',parent:null,selectable:false,folders:[{name:'Backup disk',path:'/media/Backup disk'}]}:folder==='/media/Backup disk'?{path:folder,parent:'/media',selectable:true,folders:[],free_bytes:10000000,same_disk:false}:{path:null,parent:null,selectable:false,folders:[{name:'Removable drives',path:'/media'}]}}else if(path==='/api/backup'){if(failBackup)return new Response(JSON.stringify({detail:'Unavailable'}),{status:503});data=status()}return new Response(JSON.stringify(data),{status:200,headers:{'Content-Type':'application/json'}})};
  function status(){if(largeBackup)return {destination,auto_sync:auto,worker_available:true,progress:{running:false},counts:{pending:123,verified:0,backup_only:0,unverified:0,different_destination:0,outdated:0,working:0},recordings:Array.from({length:123},(_,i)=>({id:'large-'+i,account:'Fixture',platform:'Bigo',filename:'recording-'+i+'.mp4',bytes:100,local_available:true,status:'pending'}))};return {destination,auto_sync:auto,interval_minutes:interval,worker_available:true,progress:{running:false,last_finished:lastFinished},counts:{pending:1,verified:0,backup_only:1,unverified:0,different_destination:0,outdated:0},recordings:[{id:'r1',account:'Fixture creator',platform:'TikTok',filename:'sample.mp4',bytes:100,local_available:false,status:'backup_only',backup:ref},{id:'r2',account:'Second creator',platform:'Bigo',filename:'new.mp4',bytes:200,local_available:true,status:'pending'}]}}
  let catalogHold=false,pendingCatalog=null,catalogFailure=false,statusHold=false,pendingStatus=null,saveHold=false,pendingSave=null;
  let mountAttention={checked:true,error:null};
  const baseFetch=window.fetch;
  const catalogEntry=(legacy,indexed=false)=>({id:legacy?'legacy-fixture':'root-fixture',account:'Fixture',platform:'TikTok',metadata:'StreamRec/TikTok/fixture/'+(legacy?'legacy':'root')+'/'+'a'.repeat(32)+'/recording-'+'b'.repeat(32)+'.json',indexed});
  const catalogResponse=legacy=>new Response(JSON.stringify({entries:[catalogEntry(legacy),{...catalogEntry(legacy,true),id:'already-indexed'}],total:3,next_offset:2}),{status:200,headers:{'Content-Type':'application/json'}});
  window.fetch=(path,opt)=>{
    if(path==='/api/backup/attention')return Promise.resolve(new Response(JSON.stringify(mountAttention),{status:200,headers:{'Content-Type':'application/json'}}));
    if(path==='/api/backup'&&statusHold){requests.push([path,opt?.method,opt?.body]);const response=new Response(JSON.stringify(status()),{status:200});return new Promise(resolve=>pendingStatus={release:()=>resolve(response),signal:opt.signal})}
    if(path==='/api/backup/settings'&&saveHold){const response=baseFetch(path,opt);return new Promise(resolve=>pendingSave=()=>resolve(response))}
    if(path.startsWith('/api/backup/catalog?')){requests.push([path,opt?.method,opt?.body]);const legacy=new URL(path,'http://localhost').searchParams.get('legacy')==='true';if(catalogHold)return new Promise(resolve=>pendingCatalog={resolve,legacy,signal:opt.signal});return Promise.resolve(catalogFailure?new Response(JSON.stringify({detail:'Catalog fixture unavailable'}),{status:503}):catalogResponse(legacy))}
    return baseFetch(path,opt);
  };
  </script>`;
  const test=`<script>
  (async()=>{try{await new Promise(r=>setTimeout(r,60));clearInterval(pollTimer);acc.exists=true;acc.authed=true;
    // Critical mount warnings do not depend on the optional job alerts checkbox.
    mountAttention={checked:true,error:'Destination changed; Save destination'};
    // The initial dashboard poll may still be resolving on a slow browser.
    for(let i=0;i<20&&backupAttentionPolling;i++)await new Promise(r=>setTimeout(r,10));
    backupAttentionAt=0;await pollBackupAttention();
    if($('backupDestinationAlert').hidden||!$('backupDestinationAlertText').textContent.includes('Save destination')||$('backupAlerts').checked)throw Error('Persistent mount warning unavailable');
    mountAttention={checked:false,error:null};backupAttentionAt=0;await pollBackupAttention();
    if($('backupDestinationAlert').hidden)throw Error('Busy worker cleared the warning');
    mountAttention={checked:true,error:null};backupAttentionAt=0;await pollBackupAttention();
    if(!$('backupDestinationAlert').hidden)throw Error('Validated mount did not clear warning');
    statusHold=true;const cold=loadBackup(false,true),coldRequest=pendingStatus,coldCount=requests.length;await loadBackup(false,true);if(requests.length!==coldCount||coldRequest.signal.aborted)throw Error('Initial polling duplicated or aborted an in-flight status request');statusHold=false;coldRequest.release();await cold;openBackup();await loadBackup(true);
    if($('backupRemote').options.length!==3||!$('backupSync').disabled||$('backupDestination'))throw Error('Remote choices or default disabled sync incorrect');
    if(!$('backupRows').textContent.includes('Fixture creator')||!$('backupRows').textContent.includes('Restore local file'))throw Error('Backup-only ownership or restore control missing');
    chooseBackupDestination('gdrive:');if(backupDraft!=='gdrive:StreamRecBackups')throw Error('Cloud preset failed');await openBackupFolder();await browseBackupFolder('/home/fixture');if($('folderList').textContent.includes('.local'))throw Error('Hidden folders shown by default');$('folderShowHidden').checked=true;await toggleBackupHidden();if(!$('folderList').textContent.includes('.local'))throw Error('Hidden folder not shown');await browseBackupFolder('/home/fixture/.local');if($('folderSelect').disabled)throw Error('Hidden folder selection disabled');$('folderShowHidden').checked=false;await toggleBackupHidden();if(backupFolderData.path!=='/home/fixture')throw Error('Hidden folder navigation did not return to visible parent');await browseBackupFolder('/media');if($('folderSelect').disabled!==true||!$('folderList').textContent.includes('Backup disk'))throw Error('Folder roots failed');await browseBackupFolder('/media/Backup disk');if($('folderSelect').disabled)throw Error('Writable folder disabled');selectBackupFolder();if(backupDraft!=='/media/Backup disk'||$('backupRemote').value!=='custom')throw Error('Folder selection failed');await openBackupFolder();closeBackupFolder();if(backupDraft!=='/media/Backup disk')throw Error('Cancel changed destination');$('backupAuto').checked=true;await saveBackup();if($('backupSync').disabled||!auto||destination!=='/media/Backup disk')throw Error('Saving selected folder/auto-sync failed');
    if(!$('settingsActions').hidden||$('backupSettings').open||!$('backupCleanupOptions').hidden||!$('backupCleanupReason').textContent.includes('cannot confirm'))throw Error('Mounted settings exposed unrelated cleanup actions');
    if(!$('backupHeadline').textContent.includes('1 recording')||!$('backupSync').textContent.includes('(1)'))throw Error('Incremental count missing');
    const queueButton=$('backupCounts').querySelector('[data-filter="queue"]');
    queueButton.click();
    if($('backupFilter').value!=='queue'||$('backupRows').children.length!==1||$('backupRows').firstChild.dataset.recordingId!=='r2')throw Error('Queue count does not filter to pending work');
    queueButton.click();
    backupData.blocker='review';renderBackupRows();
    if(!$('backupSync').disabled||$('backupReview').hidden||!$('backupNotice').textContent.includes('Resume or cancel'))throw Error('Unfinished job not explained');
    const originalFetch=window.fetch;
    window.fetch=async()=>new Response(JSON.stringify({jobs:[{id:'recent',action:'sync',state:'completed'},{id:'old',action:'sync',state:'interrupted',error:'Review required'}]}));
    await loadBackupHistory();window.fetch=originalFetch;
    const firstJob=$('backupHistoryRows').firstChild;
    if(!firstJob.textContent.includes('Review required')||firstJob.querySelectorAll('button').length!==2)throw Error('Review actions not pinned above completed work');
    delete backupData.blocker;renderBackupRows();
    const copy=$('backupRows').querySelector('details');copy.open=true;renderBackupRows();
    if(!$('backupRows').querySelector('details').open)throw Error('Refresh closed copy details');
    if(!$('backupScheduleState').textContent.includes('Automatic sync enabled')||!$('backupScheduleState').textContent.includes('Saved interval: 30 min')||!$('backupScheduleState').textContent.includes('not a scheduled start'))throw Error('Saved schedule not displayed');
    $('backupInterval').value='45';renderBackupSchedule();if(!$('backupScheduleDraft').textContent.includes('Unsaved schedule')||!$('backupScheduleState').textContent.includes('30 min'))throw Error('Draft schedule replaced saved state');
    await loadBackup(false);if($('backupInterval').value!=='45')throw Error('Schedule draft lost during refresh');
    $('backupInterval').value='4';renderBackupSchedule();const count=requests.length;await saveBackup();if(requests.length!==count||!$('backupScheduleDraft').textContent.includes('5 to 1440'))throw Error('Invalid interval submitted');
    $('backupInterval').value='45';await saveBackup();if(!$('backupScheduleDraft').hidden||!$('backupScheduleState').textContent.includes('45 min'))throw Error('Saved schedule not reconciled');
    maintenanceData={enabled:true};maintenanceFailed=false;renderBackupSchedule();if(!$('backupScheduleState').textContent.includes('Deferred by maintenance'))throw Error('Maintenance scheduling explanation missing');maintenanceData=null;
    // A pre-save status response must not overwrite newly saved settings.
    statusHold=true;const oldPoll=loadBackup(false,true),oldStatus=pendingStatus;statusHold=false;saveHold=true;$('backupInterval').value='55';const saving=saveBackup();
    if(!oldStatus.signal.aborted||!pendingSave)throw Error('Settings save did not invalidate pre-save polling');const savingCount=requests.length;await loadBackup(false,true);if(requests.length!==savingCount)throw Error('Status poll ran while settings save pending');saveHold=false;pendingSave();await saving;oldStatus.release();await oldPoll;
    if(backupData.interval_minutes!==55||$('backupInterval').value!=='55'||!$('backupScheduleState').textContent.includes('55 min'))throw Error('Stale status response replaced saved policy');
    // Explicit post-action refresh must supersede an older poll, not be dropped.
    statusHold=true;const oldJobPoll=loadBackup(false,true),oldJobStatus=pendingStatus;statusHold=false;interval=56;await loadBackup(false);if(!oldJobStatus.signal.aborted||backupData.interval_minutes!==56||$('backupInterval').value!=='55')throw Error('Explicit refresh was skipped or destroyed draft');oldJobStatus.release();await oldJobPoll;if(backupData.interval_minutes!==56)throw Error('Superseded poll replaced fresh status');
    $('backupSearch').value='r2';renderBackupRows();if($('backupRows').querySelectorAll('.backup-row').length!==1)throw Error('Filter failed');
    await backupRecord('r2','evict');if(!requests.some(r=>r[0]==='/api/backup/r2/evict'&&r[1]==='POST'))throw Error('Verified local removal not requested');
    renderBackupJob({id:'fixture-job',action:'sync',state:'running',done:1,total:2,succeeded:1},{running:true,transfer:{bytes:1048576,total_bytes:2097152,speed:1048576,eta_seconds:1,updated_at:Date.now()/1000}});
    if(!$('backupJob').textContent.includes('1.0 MB/s')||!$('backupJob').textContent.includes('Copy ETA'))throw Error('Transfer statistics missing');
    failBackup=true;await loadBackup(false);if(!$('backupScheduleState').textContent.includes('Last received status')||!$('backupNotice').textContent.includes('last received')||!$('backupSync').disabled||!$('backupSave').disabled||!$('backupRows').querySelector('button').disabled)throw Error('Stale backup actions not disabled');
    $('backupSearch').value='';renderBackupRows();if(!$('backupNotice').textContent.includes('last received'))throw Error('Filter cleared stale warning');const n=requests.length;await backupRecord('r2','evict');if(requests.length!==n)throw Error('Stale mutation sent');
    failBackup=false;largeBackup=true;await loadBackup(false);if($('backupRows').querySelectorAll('.backup-row').length!==48||!$('backupPageInfo').textContent.includes('123 matching')||$('backupSync').disabled)throw Error('Backup recovery or page count failed');
    selectBackupVisible();if(backupSelected.size!==123||!$('backupSelection').textContent.includes('123 selected across pages'))throw Error('Selection did not cover matching pages');
    $('backupNext').click();if($('backupRows').querySelectorAll('.backup-row').length!==48||!$('backupRows').querySelector('input').checked)throw Error('Selection lost across pages');
    $('backupSearch').value='recording-122';renderBackupRows();if($('backupRows').querySelectorAll('.backup-row').length!==1||!$('backupPages').hidden||backupSelected.size!==123)throw Error('Backup global search or selection incorrect');
    // Mixed selection must not block eligible local removals or send protected IDs.
    backupData={...backupData,fast_mounted_checks:true,recordings:[
      {id:'eligible',local_available:true,status:'quick_checked',quick_removal_ready:true,bytes:500},
      {id:'backup-only',local_available:false,status:'quick_checked',quick_removal_ready:false,bytes:200},
      {id:'favorite',local_available:true,status:'quick_checked',favorite:true,quick_removal_ready:false,bytes:300},
      {id:'error',local_available:true,status:'unverified',quick_removal_ready:false,bytes:400}]};
    backupData.recordings[0].backup=ref;backupData.recordings[1].backup=ref;backupData.recordings[2].backup=ref;
    $('backupFastChecks').checked=false;backupDraft='/unsaved/destination';backupSelected=new Set(backupData.recordings.map(r=>r.id));updateBackupSelection();
    if(!backupSettingsDirty()||$('backupBulkEvict').disabled||$('backupBulkCheck').disabled)throw Error('Unsaved settings blocked saved-destination operations');
    const checkStart=requests.length;window.confirm=()=>true;await runBackupBulk('check');
    const checkBody=JSON.parse(requests.slice(checkStart).find(r=>r[0]==='/api/backup/bulk')[2]);
    if(checkBody.ids.join(',')!=='eligible,backup-only,favorite')throw Error('Quick check did not skip missing receipts');
    backupData={...backupData,fast_mounted_checks:true,recordings:[{id:'eligible',local_available:true,status:'quick_checked',quick_removal_ready:true,bytes:500,backup:ref},{id:'backup-only',local_available:false,status:'quick_checked',quick_removal_ready:false,bytes:200,backup:ref},{id:'favorite',local_available:true,status:'quick_checked',favorite:true,quick_removal_ready:false,bytes:300,backup:ref},{id:'error',local_available:true,status:'unverified',quick_removal_ready:false,bytes:400}]};
    backupSelected=new Set(backupData.recordings.map(r=>r.id));updateBackupSelection();
    if($('backupBulkEvict').disabled||!$('backupSelection').textContent.includes('1 removable')||!$('backupSelection').textContent.includes('3 skipped'))throw Error('Mixed removal selection blocked or count missing');
    let confirmation='';window.confirm=message=>{confirmation=message;return true};await runBackupBulk('evict');
    const bulk=requests.filter(r=>r[0]==='/api/backup/bulk').at(-1);const body=JSON.parse(bulk[2]);
    if(body.ids.join(',')!=='eligible'||!body.confirm_mounted_remove||!confirmation.includes('3 other selected recordings will be skipped'))throw Error('Mixed removal included protected IDs or lacked warning');
    // Mixed restores use receipt/local-file eligibility, including quick-checked backup-only rows.
    backupData={...backupData,fast_mounted_checks:true,recordings:[
      {id:'local',local_available:true,status:'verified',backup:ref,bytes:100},
      {id:'remote',local_available:false,status:'quick_checked',backup:ref,bytes:200},
      {id:'pending',local_available:true,status:'pending',bytes:300}]};
    backupSelected=new Set(backupData.recordings.map(r=>r.id));$('backupSearch').value='';$('backupFilter').value='backup_only';renderBackupRows();
    if($('backupRows').querySelectorAll('.backup-row').length!==1||!$('backupRows').textContent.includes('No local file')||$('backupBulkRestore').disabled||!$('backupSelection').textContent.includes('1 restorable')||!$('backupSelection').textContent.includes('2 outside current filter'))throw Error('Mixed restore eligibility or backup-only filter incorrect');
    const checkbox=$('backupRows').querySelector('input');checkbox.focus();renderBackupRows();
    if(document.activeElement!==$('backupRows').querySelector('input')||!document.activeElement.checked)throw Error('Refresh lost backup checkbox focus or selection');
    $('backupRows').querySelector('button[data-action="restore"]').focus();renderBackupRows();
    if(document.activeElement!==$('backupRows').querySelector('button[data-action="restore"]'))throw Error('Refresh lost backup action focus');
    const invalidStart=requests.length;await backupRecord('local','restore');await backupRecord('remote','evict');
    if(requests.length!==invalidStart)throw Error('Ineligible per-record action sent a request');
    const restoreStart=requests.length;await runBackupBulk('restore');
    const restoreBody=JSON.parse(requests.slice(restoreStart).find(r=>r[0]==='/api/backup/bulk')[2]);
    if(restoreBody.ids.join(',')!=='remote'||restoreBody.confirm_remove||!confirmation.includes('2 other selected recordings will be skipped'))throw Error('Mixed restore sent ineligible IDs or failed to disclose skips');
    backupData={...backupData,fast_mounted_checks:false,recordings:[{id:'favorite',local_available:true,favorite:true,status:'verified',backup:ref,bytes:100}]};
    const favoriteStart=requests.length;window.confirm=message=>{confirmation=message;return false};await backupRecord('favorite','evict');
    if(requests.length!==favoriteStart||!confirmation.includes('This recording is a favorite')||!confirmation.includes('Saved destination:'))throw Error('Explicit favorite removal confirmation omitted context');
    backupSelected=new Set(['large-0','large-1']);await openBackup('large-2');if(backupSelected.size||$('backupSearch').value!=='large-2')throw Error('Opening a recording retained unrelated bulk selection');
    if(backupDraft!=='/unsaved/destination'||!$('backupSettings').open||!$('backupSync').disabled)throw Error('Recording shortcut discarded unsaved edits');
    window.confirm=()=>true;await reloadSavedBackupSettings();
    if(backupSettingsDirty())throw Error('Discard did not restore saved settings');
    const staged={id:'staged',filename:'staged.mp4',publication_required:true,local_available:true,status:'unverified',backup:ref,bytes:100};
    const stagedReceiptOnly={...staged,id:'staged-receipt',local_available:false};
    backupData={...backupData,recordings:[staged,stagedReceiptOnly]};backupSelected=new Set(backupData.recordings.map(r=>r.id));$('backupSearch').value='';$('backupFilter').value='';renderBackupRows();
    if(!$('backupRows').textContent.includes('Publish staged capture in Operations first')||[...$('backupRows').querySelectorAll('button')].some(b=>!b.disabled)||['backupSync','backupCheck','backupBulkSync','backupBulkCheck','backupBulkRestore','backupBulkEvict'].some(id=>!$(id).disabled))throw Error('Private staged backup actions exposed');
    const stagedStart=requests.length;window.confirm=()=>true;for(const action of ['sync','evict','restore']){await backupRecord('staged',action);await backupRecord('staged-receipt',action)}for(const action of ['sync','check','restore','evict'])await runBackupBulk(action);
    if(requests.length!==stagedStart)throw Error('Private staged backup mutation dispatched');
    const ordinary={id:'ordinary',local_available:true,status:'verified',backup:ref,bytes:200};backupData.recordings.push(ordinary);backupSelected.add(ordinary.id);renderBackupRows();
    if($('backupBulkSync').disabled||$('backupBulkCheck').disabled||$('backupBulkEvict').disabled||!$('backupBulkRestore').disabled)throw Error('Private staged selection blocked eligible copies');
    await runBackupBulk('sync');const stagedBulk=JSON.parse(requests.slice(stagedStart).find(r=>r[0]==='/api/backup/bulk')[2]);if(stagedBulk.ids.join(',')!=='ordinary')throw Error('Mixed backup included private staged media');
    // Catalog scopes and quick recovery are bound to saved settings and current worker capability.
    backupData={...backupData,fast_mounted_checks:false};$('backupFastChecks').checked=false;backupDraft=backupData.destination;renderBackupRows();
    if(!$('backupCatalogScopeLabel').hidden)throw Error('Legacy scope shown without approved destination');
    await loadBackupCatalog(0);if($('backupRecover').disabled||!$('backupCatalogRows').textContent.includes('root-fixture')||requests.at(-1)[0]!=='/api/backup/catalog?offset=0')throw Error('Old server root full catalog unavailable');
    let catalogConfirmation='';window.confirm=message=>{catalogConfirmation=message;return false};const cancelCatalog=requests.length;await recoverBackupCatalog();if(requests.length!==cancelCatalog||!catalogConfirmation.includes('Verify and recover'))throw Error('Full recovery confirmation/cancel failed');
    window.confirm=()=>true;await recoverBackupCatalog();const fullBody=JSON.parse(requests.filter(r=>r[0]==='/api/backup/catalog/recover').at(-1)[2]);if(fullBody.legacy||fullBody.confirm_mounted_recovery||fullBody.metadata.length!==1||!fullBody.metadata[0].includes('/root/'))throw Error('Full recovery submitted wrong scope or indexed entry');
    backupData={...backupData,fast_mounted_checks:true,legacy_nested_destination:{destination:'/media/Backup disk/old'},catalog_fast_available:false};$('backupFastChecks').checked=true;renderBackupRows();
    await loadBackupCatalog(0);if($('backupCatalogScopeLabel').hidden||!$('backupRecover').disabled||!$('backupCatalogNotice').textContent.includes('unavailable on this worker'))throw Error('Older worker quick recovery not gated');
    backupData.catalog_fast_available=true;renderBackupRows();if(backupCatalogData||!$('backupRecover').disabled)throw Error('Worker capability change retained stale catalog');
    await loadBackupCatalog(0);if($('backupRecover').disabled)throw Error('Supported quick root recovery disabled');
    backupData.progress.running=true;renderBackupRows();if(backupCatalogData||!$('backupRecover').disabled||!$('backupCatalogScan').disabled)throw Error('Busy backup worker left catalog actionable');
    backupData.progress.running=false;renderBackupRows();catalogFailure=true;await loadBackupCatalog(0);if(!$('backupCatalogRows').textContent.includes('Catalog fixture unavailable')||!$('backupRecover').disabled)throw Error('Catalog API error left recovery actionable');catalogFailure=false;await loadBackupCatalog(0);
    // A held root response cannot replace a newly selected historical catalog.
    catalogHold=true;const pendingRootScan=loadBackupCatalog(2),oldRoot=pendingCatalog;
    $('backupCatalogScope').value='legacy';changeBackupCatalogScope();const legacyScan=pendingCatalog;
    if(!oldRoot.signal.aborted||!legacyScan.legacy||!$('backupRecover').disabled)throw Error('Scope change failed to invalidate root scan');
    catalogHold=false;legacyScan.resolve(catalogResponse(true));await new Promise(r=>setTimeout(r,0));oldRoot.resolve(catalogResponse(false));await pendingRootScan;
    if(!$('backupCatalogRows').textContent.includes('legacy-fixture')||$('backupCatalogRows').textContent.includes('root-fixture')||$('backupRecover').disabled)throw Error('Stale root response replaced historical catalog');
    window.confirm=message=>{catalogConfirmation=message;return false};const quickCancel=requests.length;await recoverBackupCatalog();
    if(requests.length!==quickCancel||!['backup-only metadata','JSON','size and timestamp','no video download','cannot prove whole-video integrity or cloud durability','/media/Backup disk/old'].every(s=>catalogConfirmation.includes(s)))throw Error('Quick recovery confirmation incomplete');
    backupDraft='/unsaved/destination';renderBackupRows();if(backupCatalogData||!$('backupRecover').disabled||!$('backupCatalogScan').disabled)throw Error('Unsaved destination retained actionable catalog');
    backupDraft=backupData.destination;renderBackupRows();await loadBackupCatalog(0);window.confirm=()=>true;await recoverBackupCatalog();
    const quickBody=JSON.parse(requests.filter(r=>r[0]==='/api/backup/catalog/recover').at(-1)[2]);if(!quickBody.legacy||!quickBody.confirm_mounted_recovery||quickBody.metadata.length!==1||!quickBody.metadata[0].includes('/legacy/'))throw Error('Quick legacy recovery submitted incorrect body');
    // A stale catalog response after logout must not restore candidate data.
    backupData={...backupData,legacy_nested_destination:{destination:'/media/Backup disk/old'}};backupDraft=backupData.destination;$('backupFastChecks').checked=!!backupData.fast_mounted_checks;renderBackupRows();catalogHold=true;const pendingLogoutScan=loadBackupCatalog(0),oldSession=pendingCatalog;
    statusHold=true;const pendingLogoutStatus=loadBackup(false,true),logoutStatus=pendingStatus;
    acc.authed=false;clearAccountViews();if(!oldSession.signal.aborted||!logoutStatus.signal.aborted||backupCatalogData||!$('backupRecover').disabled||!$('backupCatalogScopeLabel').hidden)throw Error('Catalog or status not cleared at logout');
    logoutStatus.release();await pendingLogoutStatus;if(backupData)throw Error('Old session backup status leaked');
    oldSession.resolve(catalogResponse(false));await pendingLogoutScan;if(backupCatalogData||$('backupCatalogRows').children.length||!$('backupRecover').disabled)throw Error('Old session catalog leaked');
    document.body.dataset.backupSmoke='PASS';
  }catch(e){document.body.dataset.backupSmoke='FAIL';document.body.dataset.backupError=String(e)}})();</script>`;
  const path=join(dir,'fixture.html');writeFileSync(path,html.replace('<script>',mock+'<script>').replace('</body>',test+'</body>'));
  const r=spawnSync(process.env.CHROME_BIN||'google-chrome',['--headless','--disable-gpu','--no-sandbox','--disable-background-networking','--no-first-run','--no-default-browser-check','--user-data-dir='+join(dir,'profile'),'--virtual-time-budget=3000','--dump-dom',pathToFileURL(path).href],{encoding:'utf8',timeout:20000,maxBuffer:8*1024*1024});
  if(r.status!==0||!r.stdout?.includes('data-backup-smoke="PASS"'))throw Error('Backup browser test failed: '+(r.stdout?.match(/data-backup-error="([^"]*)"/)?.[1]||r.error||r.stderr?.slice(-500)));
  console.log('Backup cloud preset, folder navigation, schedule, mixed eligibility, selection, focus, removal and catalog recovery: PASS');
} finally {rmSync(dir,{recursive:true,force:true})}
