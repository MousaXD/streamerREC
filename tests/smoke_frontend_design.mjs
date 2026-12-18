// Real layout engine, wholly synthetic API. Never opens the deployed application.
// Use the same local file fixture harness as the other smoke_*_browser.mjs tests.
import assert from 'node:assert/strict';
import {mkdtempSync, readFileSync, writeFileSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {spawnSync} from 'node:child_process';
import {pathToFileURL} from 'node:url';

const dir=mkdtempSync(join(tmpdir(),'streamrec-design-'));
try {
  // Optional local source path permits a read-only cross-worktree review.
  const html=readFileSync(process.argv[2]||new URL('../index.html',import.meta.url),'utf8');
  assert(!/<(?:script|link)\b[^>]*(?:src|href)\s*=\s*["'](?:https?:)?\/\//i.test(html),'External executable/style asset');
  assert(!/@import\b|url\(\s*["']?(?:https?:)?\/\//i.test(html),'External CSS dependency');
  const mock=`<script>
  const fixtureChannels=[
    {id:'fixture1',display_name:'Aurora',platform:'Bigo',monitoring:true,is_live:true,live_check_status:'live',rec_status:'recording',rec_bytes:1234},
    {id:'fixture2',display_name:'Borealis',platform:'TikTok',is_live:true,live_check_status:'unknown',rec_status:'starting'},
    {id:'fixture3',display_name:'Cedar',platform:'YouTube',monitoring:false,is_live:false,live_check_status:'offline'},
    {id:'fixture4',display_name:'A very long synthetic creator name for checking card wrapping and the visible controls',platform:'Twitch',monitoring:true,is_live:true,live_check_status:'live'}
  ];
  let fixtureSettings={pi_mode:false,monitor_interval:60,record_on_add:false,retention_days:0,minimum_free_gib:5,default_quality:'best',default_format:'mp4',auto_convert_mp4:false,delete_original:false,max_duration:0,auto_stop_stalled:false,auto_retry:true,max_retries:5,retry_delay:15,engagement_input:false,euler_enabled:false,signer_enabled:false,cookies_file:'',proxy:'FIXTURE_PRIVATE_VALUE',extra_args:'FIXTURE_PRIVATE_VALUE',webhook_url:'FIXTURE_PRIVATE_VALUE'};
  let failChannels=false,failSettings=false,casVersion=1;
  const writes=[],unexpected=[];
  const json=(value,status=200)=>new Response(JSON.stringify(value),{status,headers:{'Content-Type':'application/json'}});
  window.fetch=async(path,opt={})=>{
    const method=opt.method||'GET';
    if(typeof path!=='string'||!path.startsWith('/api/')){unexpected.push(String(path));return json({},403)}
    if(method!=='GET'){
      if(path!=='/api/settings'||method!=='PATCH'){unexpected.push(method+' '+path);return json({},403)}
      const body=JSON.parse(opt.body),{expected,...patch}=body;writes.push(body);
      if(!expected||Object.keys(expected).sort().join()!==Object.keys(patch).sort().join()||Object.keys(patch).some(k=>expected[k]!==fixtureSettings[k]))return json({detail:'Settings changed'},409);
      fixtureSettings={...fixtureSettings,...patch};return json(fixtureSettings);
    }
    if(path==='/api/version')return json({hardened:true,settings_cas_version:casVersion});
    if(path==='/api/account')return json({exists:true,username:'Synthetic workspace'});
    if(path==='/api/channels')return failChannels?json({},503):json(fixtureChannels);
    if(path==='/api/settings')return failSettings?json({},503):json(fixtureSettings);
    if(path==='/api/health')return json({ok:true,active:2});
    if(path==='/api/operations/status')return json({state_load_failed:false,state_export_current:true,capture_recovery_review_count:0});
    if(path==='/api/operations/maintenance')return json({enabled:false,ready:false,generation:0,active_recordings:2,finalizing_recordings:0,backup_running:false,transcription_running:false,clips_running:0});
    if(path==='/api/disk')return json({total:10000000000,free:5000000000,recordings_bytes:1000000000});
    if(path==='/api/cookies')return json([]);
    if(path==='/api/platform-accounts')return json([
      {platform:'tiktok',label:'TikTok Live',login_url:'https://www.tiktok.com/login',session_stored:true,session_available:true,local_status:'ready',updated_at:123,usable_cookies:19,login_cookie_hint:true,default_channels:3,override_channels:1,last_checks:{viewer:{status:'access_refused',checked_at:456,refusal:{origin:'upstream_http',stage:'user_room',status:403}}}},
      {platform:'bigo',label:'BIGO Live',login_url:'https://www.bigo.tv/',session_stored:true,session_available:false,local_status:'refresh_needed',updated_at:123,usable_cookies:0,last_checks:{}}
    ]);
    if(path==='/api/library')return json({accounts:[]});
    if(path.startsWith('/api/library/accounts/page?'))return json({accounts:[],total:0,page:0,page_size:48,pages:1,totals:{recordings:0,live_recordings:0,clips:0,unknown_durations:0,backup_only:0,bytes:0,local_bytes:0,duration_seconds:0},platforms:[]});
    if(path==='/api/backup')return json({destination:'',worker_available:true,counts:{},recordings:[],progress:{running:false},auto_sync:false,interval_minutes:30});
    if(path==='/api/backup/destinations')return json({remotes:[]});
    if(path.startsWith('/api/engagement/'))return json({configured:false});
    if(path==='/api/ytdlp-version')return json({current:'fixture',latest:'fixture',updates_disabled:true});
    return json({},404);
  };
  </script>`;
  const test=`<script>
  (async()=>{
    const check=(condition,message)=>{if(!condition)throw Error(message)};
    const pause=()=>new Promise(r=>setTimeout(r,30));
    async function until(fn,label){for(let i=0;i<40;i++){if(fn())return;await pause()}throw Error('Timed out: '+label)}
    const visible=el=>{
      if(!el||!el.getClientRects().length||getComputedStyle(el).visibility==='hidden'||getComputedStyle(el).display==='none')return false;
      const closed=el.closest('details:not([open])');
      return !closed||closed.querySelector(':scope > summary')?.contains(el);
    };
    const horizontal=(el,label,width)=>{if(!visible(el))return;const r=el.getBoundingClientRect();check(r.left>=-2&&r.right<=width+2,label+' outside viewport: '+r.left+'..'+r.right+' / '+width);check(el.scrollWidth<=el.clientWidth+2,label+' horizontal overflow '+el.scrollWidth+'/'+el.clientWidth)};
    const reachable=(el,label,width)=>{
      check(visible(el),label+' not visible');
      el.scrollIntoView({block:'center',inline:'nearest'});
      const r=el.getBoundingClientRect(),x=(r.left+r.right)/2,y=(r.top+r.bottom)/2;
      check(r.width>0&&r.height>0&&r.left>=-2&&r.right<=width+2,label+' clipped horizontally');
      check(x>=0&&x<width&&y>=0&&y<innerHeight,label+' unreachable in viewport');
      const hit=document.elementFromPoint(x,y);
      check(hit===el||el.contains(hit),label+' covered by another element: '+(hit?.id||hit?.className||hit?.tagName)+' at '+width);
    };
    const summary=()=>['summaryChannels','summaryMonitoring','summaryCaptures','summaryLive'].map(id=>$(id).textContent.trim()).join(',');
    try{
      await until(()=>acc.authed&&channelLoaded,'initial synthetic data');clearInterval(pollTimer);
      await fetchOperations();await fetchMaintenance();
      await until(()=>!$('storageReview').hidden&&!$('maintenancePanel').hidden,'authenticated operations');
      check(summary()==='4,3,2,2','summary count semantics: '+summary());
      check(card(fixtureChannels[3]).includes('>LIVE</span>'),'verified live badge');
      check(card(fixtureChannels[2]).includes('>OFFLINE</span>'),'verified offline badge');
      check(card({...fixtureChannels[1],rec_status:null}).includes('>UNVERIFIED</span>'),'unknown status badge');
      check(card({...fixtureChannels[3],live_check_status:undefined}).includes('>UNVERIFIED</span>'),'missing evidence badge');
      check($('dashboardListCount').textContent.includes('4 of 4'),'initial channel count');
      check($('grid').compareDocumentPosition($('dashboardOperations'))&Node.DOCUMENT_POSITION_FOLLOWING,'operations must follow cards');
      $('q').value='Aurora';$('q').dispatchEvent(new Event('input'));
      check(summary()==='4,3,2,2'&&$('grid').querySelectorAll('.card').length===1&&$('dashboardListCount').textContent.includes('1 of 4'),'filter changed workspace totals');
      $('q').value='';$('q').dispatchEvent(new Event('input'));
      const scope=name=>document.querySelector('[data-scope="'+name+'"]');
      scope('live').click();
      check($('grid').children.length===2&&scope('live').getAttribute('aria-pressed')==='true','confirmed live filter');
      $('platformFilter').value='Twitch';$('platformFilter').dispatchEvent(new Event('change'));
      check($('grid').children.length===1&&summary()==='4,3,2,2','platform and status intersection');
      scope('paused').click();$('grid').querySelector('.empty button').click();
      check($('grid').children.length===4&&scope('all').getAttribute('aria-pressed')==='true','empty filter reset');
      document.querySelector('#gridLayout button:last-child').click();
      check($('grid').classList.contains('list-layout'),'list mode not applied');
      document.querySelector('#gridLayout button:first-child').click();
      document.body.dispatchEvent(new KeyboardEvent('keydown',{key:'/',bubbles:true}));
      check(document.activeElement===$('q'),'search shortcut');
      $('q').blur();
      $('tab-channels').focus();openAdd();await pause();
      check($('addOv').contains(document.activeElement),'dialog did not receive focus');
      document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));await pause();
      check(!visible($('addOv'))&&document.activeElement===$('tab-channels'),'dialog focus was not restored');
      failChannels=true;await fetchChannels();
      check(summary()==='4,3,2,2'&&!$('channelNotice').hidden&&/last received/i.test($('summaryNotice').textContent),'failed refresh concealed stale status');
      failChannels=false;await fetchChannels();
      check($('channelNotice').hidden&&/latest/i.test($('summaryNotice').textContent),'refresh did not recover');
      const dimensions=[];
      for(const width of [1440,1100,1000,768,375,320]){
        parent.resizeFixture(width);await pause();
        check(innerWidth===width,'incorrect iframe viewport '+innerWidth+' vs '+width);
        const nav=document.querySelector('nav[aria-label="Workspace navigation"]');
        check(visible(nav),'workspace navigation hidden');
        for(const view of ['channels','recordings','backup','settings']){
          const tab=$('tab-'+view);reachable(tab,'navigation '+view,width);check(tab.tagName==='BUTTON','navigation is not a native button');tab.focus();check(document.activeElement===tab,'navigation not focusable');tab.click();await pause();
          check(document.querySelectorAll('.nav-btn[aria-current="page"]').length===1&&tab.getAttribute('aria-current')==='page','current navigation state');
          const screen=view==='backup'?'settings':view;
          check(document.querySelectorAll('.view.active').length===1&&visible($('view-'+screen)),'active view missing');
          for(const other of ['channels','recordings','settings'].filter(v=>v!==screen))check(!visible($('view-'+other)),'inactive view visible: '+other);
          horizontal(document.documentElement,'document',width);
          horizontal(document.querySelector('header'),'workspace header',width);
          horizontal($('view-'+screen),'view '+view,width);
          if(view==='channels'){
            horizontal($('dashboardSummary'),'summary',width);
            horizontal($('grid'),'channel grid',width);
            for(const button of document.querySelectorAll('.summary-tile,#gridLayout button'))reachable(button,'channel filter or layout',width);
            reachable($('platformFilter'),'platform picker',width);
            reachable($('q'),'channel search',width);reachable($('sortSel'),'channel sort',width);
            reachable(document.querySelector('[onclick="openAdd()"]'),'add channel',width);
            for(const c of $('grid').querySelectorAll('.card'))for(const button of c.querySelectorAll('button'))reachable(button,'channel action '+(button.getAttribute('aria-label')||button.title),width);
            reachable($('maintenanceRefresh'),'maintenance refresh',width);
            reachable($('storageReview').querySelector('summary'),'storage diagnostics',width);
          }else if(view==='recordings'){
            reachable($('rq'),'library search',width);
            reachable($('libraryAll'),'all recordings',width);
          }else if(view==='backup'){
            check(visible($('pane-backup'))&&!visible($('settingsActions'))&&!visible($('settingsMobile')),'dedicated backup navigation');
            horizontal($('pane-backup'),'backup screen',width);
            for(const control of $('pane-backup').querySelectorAll('button:not([disabled]),select:not([disabled]),input:not([disabled]):not([type=file]),summary')){
              if(visible(control))reachable(control,'backup control '+(control.id||control.textContent.trim()),width);
            }
          }else{
            check(!visible($('pane-backup')),'backup view leaked into settings');
            await until(()=>!settingsRequest,'settings load');
            const panes=['general','recording','network','notify','accounts','cookies','system'];
            for(const pane of panes){
              if(width<=880){
                const picker=$('settingsMobile');reachable(picker,'mobile settings picker',width);
                picker.value=pane;picker.dispatchEvent(new Event('change'));
              }else{
                const tab=document.querySelector('[data-pane="'+pane+'"]');reachable(tab,'settings tab '+pane,width);tab.click();
              }
              await pause();
              check(visible($('pane-'+pane)),'settings pane '+pane+' not reachable');
              if(pane==='accounts'){
                await until(()=>$('platformAccounts').querySelectorAll('.platform-account').length===2,'platform cards');
                const t=$('platformAccounts').querySelector('[data-platform=tiktok]'),b=$('platformAccounts').querySelector('[data-platform=bigo]');
                check(t.textContent.includes('login unverified')&&t.textContent.includes('19 usable cookies')&&t.textContent.includes('HTTP 403')&&t.textContent.includes('Anonymous only'),'TikTok status evidence');
                check(b.textContent.includes('Refresh needed'),'expired session status');
                check(t.querySelector('button').getAttribute('onclick')==='connectAccount("tiktok")','connect handler');
                horizontal(t,'TikTok status card',width);horizontal(b,'BIGO status card',width);reachable($('platformRefresh'),'check sessions',width);
              }
              check(panes.filter(p=>visible($('pane-'+p))).length===1,'multiple settings panes visible');
              horizontal($('pane-'+pane),'settings pane '+pane,width);
              // Upload controls intentionally use hidden native file inputs;
              // their visible label is the actual action, not the input itself.
              for(const control of $('pane-'+pane).querySelectorAll('button:not([disabled]),select:not([disabled]),input:not([disabled]):not([type=file]),summary')){
                if(control.hidden||!visible(control))continue;
                reachable(control,'settings control '+(control.id||control.textContent.trim()),width);
              }
            }
            document.querySelector('[data-pane="general"]').click();
            reachable($('settingsRefresh'),'reload settings',width);
          }
        }
        dimensions.push(width);
      }
      // Saving through the redesigned controls must retain validated CAS and privacy.
      $('tab-settings').click();document.querySelector('[data-pane="general"]').click();await until(()=>!settingsRequest,'settings settled');
      check(!settingsStale&&!$('in-interval').disabled&&$('settingsSave').disabled,'settings initial state');
      for(const id of ['in-proxy','in-extra','in-webhook'])check($(id).disabled&&!$(id).value,'private setting exposed '+id);
      $('in-interval').value='90';$('in-interval').dispatchEvent(new Event('input'));
      check(!$('settingsSave').disabled,'valid draft not actionable');
      reachable($('settingsSave'),'apply settings',innerWidth);
      await saveSettings();
      check(writes.length===1&&JSON.stringify(writes[0])===JSON.stringify({monitor_interval:90,expected:{monitor_interval:60}}),'CAS body mismatch '+JSON.stringify(writes));
      check(fixtureSettings.monitor_interval===90&&$('settingsSave').disabled,'saved draft not reconciled');
      casVersion=0;await loadSettingsUI();
      check($('settingsSave').disabled&&$('in-interval').disabled,'unconfirmed CAS capability allowed editing');
      casVersion=1;await loadSettingsUI();
      failSettings=true;await loadSettingsUI();
      check(settingsStale&&$('in-interval').disabled&&$('settingsSave').disabled,'failed settings refresh left controls enabled');
      failSettings=false;await refreshSettings();
      $('tab-channels').click();acc.authed=false;clearAccountViews();
      check(summary()==='—,—,—,—'&&/sign in/i.test($('summaryNotice').textContent),'logout leaked summary');
      check(!unexpected.length,'unexpected request: '+unexpected.join(', '));
      parent.designResult({pass:true,dimensions});
    }catch(e){parent.designResult({pass:false,error:String(e)})}
  })();
  </script>`;
  const fixture=html.replace('<head>','<head><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; script-src \'unsafe-inline\'; style-src \'unsafe-inline\'; img-src data: blob:; connect-src \'none\'; font-src \'none\'">').replace('<script>',mock+'<script>').replace('</body>',test+'</body>');
  // One browser process, one frame; widths drive real CSS media queries.
  const outer=`<!doctype html><meta charset="utf-8"><style>body{margin:0}iframe{display:block;border:0;width:1440px;height:860px}</style><body><iframe id="fixture" title="Synthetic application layout"></iframe><script>
  window.resizeFixture=w=>document.getElementById('fixture').style.width=w+'px';
  window.designResult=r=>{document.body.dataset.designSmoke=r.pass?'PASS':'FAIL';document.body.dataset.designResult=JSON.stringify(r)};
  document.getElementById('fixture').srcdoc=${JSON.stringify(fixture).replace(/</g,'\\u003c')};
  </script></body>`;
  const path=join(dir,'fixture.html');writeFileSync(path,outer);
  const result=spawnSync(process.env.CHROME_BIN||'google-chrome',['--headless','--disable-gpu','--no-sandbox','--disable-background-networking','--no-first-run','--no-default-browser-check','--user-data-dir='+join(dir,'profile'),'--window-size=1450,960','--virtual-time-budget=20000','--dump-dom',pathToFileURL(path).href],{encoding:'utf8',timeout:30000,maxBuffer:8*1024*1024});
  if(result.status!==0||!result.stdout?.includes('data-design-smoke="PASS"'))throw Error('Frontend design fixture failed: '+(result.stdout?.match(/data-design-result="([^"]*)"/)?.[1]||result.error||result.stderr?.slice(-500)||'No completion result'));
  console.log('Frontend design: computed navigation, responsive geometry at 1440/1100/1000/768/375/320 px, dashboard summary and settings CAS/privacy: PASS');
} finally {rmSync(dir,{recursive:true,force:true});}
