// Run with Node 22+ and Chrome; synthetic fixture, no production credentials or media.
import {mkdtempSync, readFileSync, writeFileSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {spawnSync} from 'node:child_process';
import {pathToFileURL} from 'node:url';
const dir = mkdtempSync(join(tmpdir(), 'streamrec-viewer-browser-'));
try {
  const html = readFileSync(new URL('../index.html', import.meta.url), 'utf8');
  const mock = `<script>
    const heldViewerRequests=[],heldSecondary=[];let holdSecondary=false;
    window.fetch=(path,opt)=>{
      if(path.endsWith('/viewers'))return new Promise(resolve=>heldViewerRequests.push({signal:opt.signal,resolve:(filename,extra={})=>resolve(new Response(JSON.stringify({filename,status:'recording',playable:false,samples:[],summary:{},...extra}),{status:200}))}));
      if(holdSecondary&&(['/chat-replay','/transcript?','/highlights?','/transcription/status','/playback'].some(part=>path.includes(part))))return new Promise(resolve=>heldSecondary.push({path,body:opt?.body,signal:opt?.signal,release:(data,status=200)=>resolve(new Response(JSON.stringify(data),{status}))}));
      const data=path==='/api/channels'?[]:path==='/api/account'?{exists:false}:{};
      return Promise.resolve(new Response(JSON.stringify(data),{status:200}));
    };
  </script>`;
  const test = `<script>
    (async()=>{try {
      await new Promise(r=>setTimeout(r,50));clearInterval(pollTimer);
      playerId='fixture';
      playerData={status:'completed',playable:false,elapsed_seconds:3435,interval_seconds:30,
        samples:[390,620,883,1596,1757,2146,2400,3278].map((seconds,i)=>({seconds,viewers:[148,166,153,144,145,128,122,152][i]})),
        summary:{peak_viewers:166,average_viewers:145,samples:8,peak_seconds:620,top_moments:[{seconds:620,viewers:166}]}};
      playerData.likes={observations:2,covered_seconds:15,observed_likes:140,latest_total:240,average_per_minute:560,peak:{start:108,end:123,likes:140,per_second:140/15,per_minute:560},windows:[{start:108,end:123,likes:140,per_second:140/15,per_minute:560}]};
      $('playerOv').classList.add('open'); $('playerMedia').hidden=false; renderViewerData();
      const svg=$('viewerChart'),rect=svg.getBoundingClientRect();
      const x=(Number(svg.dataset.left)+Number(svg.dataset.plotW)*0.5)/svg.viewBox.baseVal.width;
      svg.dispatchEvent(new MouseEvent('click',{clientX:rect.left+x*rect.width,clientY:rect.top+30}));
      channelReceivedAt=performance.now();
      const peakMinute=$('likesPeak').textContent==='560';$('likesUnit').value='per_second';renderLikesData();$('likesMoments').querySelector('button').click();
      const checks={likeRate:peakMinute&&$('likesPeak').textContent==='9.33'&&$('likesSelected').textContent.includes('140 likes')&&$('likesChart').querySelectorAll('[data-window]').length===1,videoHeight:$('playerMedia').getBoundingClientRect().height>=220,
        sparse:$('viewerCoverage').textContent.includes('8 of ~115')&&$('viewerCoverage').textContent.includes('Sparse data'),
        gap:$('viewerSelected').textContent.includes('No nearby viewer observation'),
        noInterpolation:svg.querySelectorAll('polyline').length===0,
        peak:$('statPeak').textContent==='166',
        stale:visibleViewerCount({viewer_age_seconds:61,viewer_count:166})===null,
        zero:visibleViewerCount({viewer_age_seconds:1,viewer_count:0})===0};
      playerData.can_clip=true;playerData.media_duration_seconds=3435;
      renderHighlights([{start:600,end:660,moment:620,metric:'viewer_peak',value:166}]);
      $('highlightRows').querySelector('button').click();
      checks.highlights=!$('highlightPanel').hidden&&$('clipStart').value==='600'&&$('clipEnd').value==='660'&&!$('clipCreate').disabled;
      playerData.engagement={input_enabled:true,windows:[{start:15,end:30,gifts:3,likes:null}],summary:{gifts:{total:3,per_minute:12,peak_per_minute:12,covered_seconds:15}}};
      $('engagementMetric').value='gifts';renderEngagementData();checks.engagement=$('engagementTotal').textContent==='3'&&$('engagementRate').textContent==='12'&&$('engagementChart').querySelectorAll('rect').length===1;
      $('engagementMetric').value='likes';renderEngagementData();checks.missingEngagement=$('engagementTotal').textContent==='—'&&$('engagementChart').textContent.includes('No events were measured for this metric');
      playerData.engagement.summary.likes={total:50,covered_seconds:15};
      playerData.engagement.summary.comments={total:3,covered_seconds:15};
      renderViewerData();checks.metricOverview=$('engagementOverview').textContent.includes('Comments')&&$('engagementOverview').textContent.includes('Received gifts')&&$('receivedLikesNotice').textContent.includes('50 likes');
      $('engagementOverview').querySelectorAll('button')[1].click();checks.metricSelection=$('engagementMetric').value==='comments'&&$('engagementTotal').textContent==='3';
      playerData.engagement.windows=Array.from({length:1100},(_,i)=>({start:i*15,end:(i+1)*15,comments:1}));
      playerData.engagement.summary.comments={total:1100,covered_seconds:16500};playerData.media_duration_seconds=20000;
      renderViewerData();const longPath=$('engagementChart').querySelector('path');
      checks.fullEngagement=!!longPath&&(longPath.getAttribute('d').match(/M/g)||[]).length===1100&&$('engagementCoverage').textContent.includes('All intervals plotted');
      checks.fullMediaSpan=Number($('viewerChart').dataset.duration)===20000;
      playerData.media_duration_seconds=3435;
      playerData.viewer_miss_reasons={access_refused:1};
      playerData.viewer_refusal={origin:'proxy_connect',stage:'profile',status:403};playerData.viewer_attempts=9;playerData.viewer_misses=1;renderViewerData();
      checks.refusal=!$('viewerRefusal').hidden&&$('viewerRefusal').textContent.includes('sampling stopped for this recording')&&$('chartSample').textContent==='Sampling stopped'&&$('statPeak').textContent==='166'&&!!$('viewerChart')&&$('viewerCoverage').textContent.includes('8 measured observations')&&!$('viewerCoverage').textContent.includes('target observations');
      const refusedCard=card({id:'fixture-channel',display_name:'Fixture',is_live:true,rec_status:'recording',viewer_access_refused:true,viewer_age_seconds:1,viewer_count:123,viewer_peak:166});
      checks.refusedChannel=refusedCard.includes('Viewer sampling stopped: access refused')&&refusedCard.includes('Observed peak 166')&&visibleViewerCount({viewer_access_refused:true,viewer_age_seconds:1,viewer_count:123})===null;
      playerData.samples=[];playerData.summary={};renderViewerData();
      checks.refusalOrigin=$('viewerRefusal').textContent.includes('egress proxy refused CONNECT')&&$('viewerRefusal').textContent.includes('HTTP 403');
      checks.refusalWithoutSamples=$('viewerChartBox').textContent.includes('before the platform refused access')&&$('statPeak').textContent==='—'&&$('statSamples').textContent==='0'&&!$('viewerChart');
      delete playerData.viewer_miss_reasons;renderViewerData();checks.ordinaryMissing=$('viewerRefusal').hidden&&!$('viewerRefusal').textContent&&$('viewerChartBox').textContent.includes('No concurrent viewer counts were recorded');
      playerData.engagement={signer_enabled:true,signer_configured:true,signer_status:'broker_refused',windows:[],summary:{}};renderEngagementData();checks.brokerRefused=$('engagementStatus').textContent.includes('local broker refused')&&$('engagementStatus').textContent.includes('upstream reason unknown');
      playerData.engagement={signer_enabled:false,signer_configured:true,signer_blocked:'broker_rate_limited',windows:[],summary:{}};renderEngagementData();checks.brokerBlocked=$('engagementStatus').textContent.includes('local broker rate limited')&&$('engagementStatus').textContent.includes('changing settings will not reset')&&$('engagementTotal').textContent==='—';
      playerData.engagement={signer_enabled:true,signer_configured:true,signer_status:'waiting_broker',signer_diagnostics:{readiness:'not_ready',checked_at:1800000000,scheduler:{limit:1,occupied:null,eligible_waiting:null}},windows:[],summary:{}};renderEngagementData();checks.brokerUnknown=!$('engagementSignerDiagnostics').hidden&&$('engagementSignerDiagnostics').textContent.includes('not ready (cause unknown)')&&$('engagementSignerDiagnostics').textContent.includes('slots unavailable')&&$('engagementSignerDiagnostics').textContent.includes('Unavailable')&&!$('engagementSignerDiagnostics').textContent.includes('0/1')&&$('engagementTotal').textContent==='—';
      playerData.engagement.signer_status='waiting_capacity';playerData.engagement.signer_diagnostics={readiness:'startup_ready',checked_at:1800000000,scheduler:{limit:1,occupied:1,eligible_waiting:1}};playerData.engagement.signer_last_accepted_at=1800000033;renderEngagementData();checks.brokerCapacity=$('engagementStatus').textContent.includes('waiting for recorder collection capacity')&&$('engagementSignerDiagnostics').textContent.includes('provider access unverified')&&$('engagementSignerDiagnostics').textContent.includes('occupied: 1/1')&&$('engagementSignerDiagnostics').textContent.includes('awaiting attempt: 1')&&$('engagementSignerDiagnostics').textContent.includes(signerObservedAt(1800000033));
      checks.brokerStale=signerDiagnosticsLabel({readiness:'stale',scheduler:{limit:1,occupied:0,eligible_waiting:0}}).includes('stale')&&signerDiagnosticsLabel({readiness:'stale',scheduler:{limit:1,occupied:0,eligible_waiting:0}}).includes('occupied: 0/1');
      const capture=card({id:'capture',display_name:'Fixture',rec_status:'recording',rec_bytes:100,rec_engine:'bigo',rec_last_media_at:Date.now()/1000-90});checks.captureHealth=capture.includes('BIGO capture')&&capture.includes('No recent growth observed')&&capture.includes('Not checked');
      const stopping=card({id:'capture',display_name:'Fixture',rec_status:'recording',rec_bytes:100,rec_stopping:true});checks.stopping=stopping.includes('STOPPING')&&stopping.includes('waiting for capture to finish');
      resetChatReplay();$('chatReplayPanel').hidden=false;chatLoaded=true;chatRevision='a'.repeat(32);chatRows=Array.from({length:40},(_,i)=>({seconds:i+1,text:i===0?'<img src=x onerror=alert(1)>':'Comment '+i}));
      playerData.playable=true;chatFollow=true;renderChatReplay();
      checks.chatBeforeFirst=$('chatReplayRows').children.length===0&&!$('chatReplayNext').disabled;
      browseChatReplay(1);checks.chatLiteralAndPage=$('chatReplayRows').children.length===30&&$('chatReplayRows').textContent.includes('<img src=x onerror=alert(1)>')&&!$('chatReplayRows').querySelector('img');
      browseChatReplay(1);checks.chatSecondPage=$('chatReplayRows').children.length===10&&$('chatReplayPrev').disabled===false;
      followChatReplay();checks.chatFollowsPlayback=$('chatReplayRows').children.length===0;
      Object.defineProperty($('playerVideo'),'currentTime',{configurable:true,value:35.5});renderChatReplay();
      checks.chatFollowsMiddle=$('chatReplayRows').children.length===30&&$('chatReplayRows').firstElementChild.textContent.includes('Comment 5')&&$('chatReplayRows').lastElementChild.textContent.includes('Comment 34')&&!$('chatReplayRows').textContent.includes('Comment 35');
      delete $('playerVideo').currentTime;
      resetChatReplay();checks.chatReset=$('chatReplayPanel').hidden&&$('chatReplayRows').children.length===0&&chatRows.length===0;
      const backed={backup:{},local_available:false,backup_playback:true};
      const backupNotice=()=>$('playerBackup').textContent;
      renderPlayerBackup({...backed,backup_playback_mode:'mounted_quick'},'fixture');
      checks.quickPlayback=!$('playerBackup').hidden&&backupNotice().includes('requested video ranges and metadata only')&&backupNotice().includes('does not verify whole-video integrity or prove cloud durability')&&backupNotice().includes('no fallback to full checksum verification');
      renderPlayerBackup({...backed,backup_playback_mode:'mounted_checksum'},'fixture');
      checks.mountedPlayback=backupNotice().includes('full video checksum verification')&&!backupNotice().includes('Bandwidth-saving');
      renderPlayerBackup({...backed,backup_playback_mode:'remote_checksum'},'fixture');
      checks.remotePlayback=backupNotice().includes('provider-reported object hash verification')&&!backupNotice().includes('Mounted backup');
      renderPlayerBackup({...backed,backup_playback:false,backup_playback_mode:null,backup_playback_blocked_reason:'Run a quick check for a current receipt.'},'fixture');
      checks.blockedPlayback=backupNotice().includes('Backup playback unavailable: Run a quick check for a current receipt.')&&$('playerBackup').querySelector('button')?.textContent==='Manage / restore backup'&&!backupNotice().includes('Playback is available');
      renderPlayerBackup({...backed,backup_playback:false,backup_playback_mode:null},'fixture');
      checks.unavailablePlayback=backupNotice().includes('Restore a verified copy')&&!backupNotice().includes('checksum');
      renderPlayerBackup(backed,'fixture');
      checks.legacyPlayback=backupNotice().includes('Mounted files are checksum checked; remote playback uses periodic provider-reported object verification.');
      renderPlayerBackup({...backed,local_available:true},'fixture');
      checks.localPlayback=$('playerBackup').hidden&&!backupNotice();
      closePlayer();const opener=$('tab-channels');opener.focus();
      const firstOpen=openPlayer('same-fixture'),first=heldViewerRequests.at(-1);
      checks.modalFocus=document.activeElement===$('playerClose')&&document.querySelector('.shell').inert;
      opener.focus();checks.backgroundInert=document.activeElement===$('playerClose');
      // During loading Close is the sole tab stop. Expose the synthetic
      // download link to exercise wrapping between two actual controls.
      $('playerDownload').hidden=false;
      const reverseTab=new KeyboardEvent('keydown',{key:'Tab',shiftKey:true,bubbles:true,cancelable:true});document.activeElement.dispatchEvent(reverseTab);
      checks.reverseTab=reverseTab.defaultPrevented&&document.activeElement===$('playerDownload');
      const forwardTab=new KeyboardEvent('keydown',{key:'Tab',bubbles:true,cancelable:true});document.activeElement.dispatchEvent(forwardTab);
      checks.forwardTab=forwardTab.defaultPrevented&&document.activeElement===$('playerClose');
      await refreshPlayer();checks.singleFlight=heldViewerRequests.length===1;
      const secondOpen=openPlayer('same-fixture'),second=heldViewerRequests.at(-1);
      checks.supersededAbort=first.signal.aborted&&!second.signal.aborted;
      second.resolve('New player');checks.currentOpen=await secondOpen;
      first.resolve('Stale player');checks.staleOpen=!(await firstOpen)&&$('playerTitle').textContent==='New player'&&playerData.filename==='New player';
      const viewersJump=document.querySelector('[data-jump="audienceStats"]');
      viewersJump.click();
      checks.playerSectionNavigation=!$('playerJumps').hidden&&document.activeElement===$('audienceStats');
      const closing=refreshPlayer(),last=heldViewerRequests.at(-1);
      document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
      checks.closeAbort=last.signal.aborted&&!playerId&&!$('playerOv').classList.contains('open');
      checks.focusRestored=document.activeElement===opener&&!document.querySelector('.shell').inert;
      last.resolve('Closed player');await closing;checks.closedResponse=!playerData&&!playerId&&!$('playerOv').classList.contains('open');
      holdSecondary=true;const secondaryOpen=openPlayer('secondary-fixture');heldViewerRequests.at(-1).resolve('Secondary player');await secondaryOpen;
      playerData.status='completed';$('chatReplayPanel').hidden=false;$('transcriptPanel').hidden=false;$('highlightPanel').hidden=false;
      const chat=loadChatReplay(),chatReq=heldSecondary.at(-1);const engine=refreshTranscriptEngine(),engineReq=heldSecondary.at(-1);
      const firstTranscript=loadPlayerTranscript(0),firstTranscriptReq=heldSecondary.at(-1);
      $('transcriptQuery').value='next';transcriptQueryChanged();checks.queryAbort=firstTranscriptReq.signal.aborted;
      const nextTranscript=loadPlayerTranscript(0),nextTranscriptReq=heldSecondary.at(-1);
      const firstHighlight=loadHighlights(),firstHighlightReq=heldSecondary.at(-1);$('highlightLength').value='120';const nextHighlight=loadHighlights(),nextHighlightReq=heldSecondary.at(-1);
      checks.highlightAbort=firstHighlightReq.signal.aborted&&!nextHighlightReq.signal.aborted;
      nextTranscriptReq.release({cues:[{start:1,text:'new cue'}],total:1});await nextTranscript;
      firstTranscriptReq.release({cues:[{start:1,text:'old cue'}],total:1});await firstTranscript;
      checks.latestTranscript=$('transcriptRows').textContent.includes('new cue')&&!$('transcriptRows').textContent.includes('old cue');
      const staleViewer=refreshPlayer(),staleViewerReq=heldViewerRequests.at(-1),freshViewer=refreshPlayer(true),freshViewerReq=heldViewerRequests.at(-1);
      checks.forcedRefreshAbort=staleViewerReq.signal.aborted&&!freshViewerReq.signal.aborted;
      freshViewerReq.resolve('Fresh viewer');await freshViewer;staleViewerReq.resolve('Old viewer');await staleViewer;checks.forcedRefreshCurrent=playerData.filename==='Fresh viewer';
      closePlayer();checks.secondaryCloseAbort=chatReq.signal.aborted&&engineReq.signal.aborted&&nextHighlightReq.signal.aborted;
      chatReq.release({comments:[{seconds:1,text:'old chat'}],revision:null});engineReq.release({configured:true,busy:false});firstHighlightReq.release({highlights:[]});nextHighlightReq.release({highlights:[]});await Promise.all([chat,engine,firstHighlight,nextHighlight]);
      checks.closedSecondary=!chatLoaded&&!chatRows.length&&!transcriptEngine&&$('highlightPanel').hidden;
      const playbackOpen=openPlayer('playback-fixture');heldViewerRequests.at(-1).resolve('Playback fixture',{playback_revision:0,playback_position:0});await playbackOpen;
      playerData.playable=true;playerPlayed=true;Object.defineProperty($('playerVideo'),'currentTime',{configurable:true,value:12});savePlaybackPosition(true);const oldPlayback=heldSecondary.at(-1);
      const playbackRequests=()=>heldSecondary.filter(r=>r.path.endsWith('/playback'));
      const waitFor=async predicate=>{for(let i=0;i<40&&!predicate();i++)await new Promise(r=>setTimeout(r,5));if(!predicate())throw Error('Playback fixture did not settle')};
      const seekTo=seconds=>{Object.defineProperty($('playerVideo'),'currentTime',{configurable:true,value:seconds});$('playerVideo').dispatchEvent(new Event('seeked'))};
      seekTo(85);seekTo(20);checks.coalescedSeeks=playbackRequests().length===1&&pendingPlaybackPosition('playback-fixture')===20;
      oldPlayback.release({seconds:12,playback_revision:1});await waitFor(()=>playbackRequests().length===2);const latestSeek=playbackRequests().at(-1);
      checks.orderedSeek=playbackRequests().length===2&&JSON.parse(latestSeek.body).seconds===20&&JSON.parse(oldPlayback.body).expected_revision===0&&JSON.parse(latestSeek.body).expected_revision===1;
      const reopen=openPlayer('playback-fixture');heldViewerRequests.at(-1).resolve('Reopened playback',{playback_revision:0,playback_position:0});await reopen;
      checks.pendingResume=playerData.playback_position===20;
      playerData.playable=true;playerPlayed=true;seekTo(35);checks.reopenQueued=playbackRequests().length===2&&pendingPlaybackPosition('playback-fixture')===35;
      latestSeek.release({detail:'Old request failed'},507);await waitFor(()=>playbackRequests().length===3);const newPlayback=playbackRequests().at(-1);
      checks.stalePlaybackFailure=playerLastSeconds===35&&playerPlayed&&playbackRequests().length===3&&JSON.parse(newPlayback.body).seconds===35&&JSON.parse(newPlayback.body).expected_revision===1;
      const delayedRead=refreshPlayer(),delayedRequest=heldViewerRequests.at(-1);
      newPlayback.release({seconds:35,playback_revision:2});await waitFor(()=>!playbackWrites.size);checks.playbackQueueDrained=!playbackWrites.size;
      seekTo(37);const laterWrite=playbackRequests().at(-1);checks.laterRevision=JSON.parse(laterWrite.body).expected_revision===2;
      laterWrite.release({seconds:37,playback_revision:3});await waitFor(()=>!playbackWrites.size);
      delayedRequest.resolve('Delayed read',{playback_revision:1,playback_position:12});await delayedRead;checks.delayedRevision=playerData.playback_revision===3&&playerData.playback_position===37;
      playerData.playable=true;seekTo(40);const conflictWrite=playbackRequests().at(-1);seekTo(60);const conflictCount=playbackRequests().length;
      conflictWrite.release({detail:'Position changed'},409);await waitFor(()=>!playbackWrites.size);seekTo(70);
      checks.conflictStopsWrites=playbackRequests().length===conflictCount&&playerPlaybackBlocked&&!$('playerPlaybackNotice').hidden;
      const refreshedOpen=openPlayer('playback-fixture');heldViewerRequests.at(-1).resolve('Fresh revision',{playback_revision:4,playback_position:55});await refreshedOpen;
      playerData.playable=true;playerPlayed=true;seekTo(40);const logoutWrite=playbackRequests().at(-1);seekTo(60);const writesBeforeLogout=playbackRequests().length;
      checks.reopenAfterConflict=!playerPlaybackBlocked&&JSON.parse(logoutWrite.body).expected_revision===4;
      delete $('playerVideo').currentTime;playerPlayed=false;clearAccountViews();logoutWrite.release({seconds:40});await new Promise(r=>setTimeout(r,0));
      checks.logoutDropsQueuedWrite=playbackRequests().length===writesBeforeLogout&&!playbackWrites.size;
      const legacyOpen=openPlayer('legacy-fixture');heldViewerRequests.at(-1).resolve('Legacy playback');await legacyOpen;playerData.playable=true;playerPlayed=true;seekTo(18);const legacyWrite=playbackRequests().at(-1);
      checks.legacyPlaybackRequest=!('expected_revision' in JSON.parse(legacyWrite.body));legacyWrite.release({seconds:18});await waitFor(()=>!playbackWrites.size);delete $('playerVideo').currentTime;playerPlayed=false;closePlayer();
      // Native media errors do not expose HTTP response status. Use actual
      // DOM video nodes, but mock media I/O and the bounded retry timers.
      const proto=HTMLMediaElement.prototype,media=new WeakMap(),sources=[],plays=[];
      const state=v=>{if(!media.has(v))media.set(v,{time:0,ready:0,paused:true,error:null});return media.get(v)};
      Object.defineProperties(proto,{
        src:{configurable:true,get(){return state(this).src||''},set(value){state(this).src=value;sources.push(value)}},
        currentTime:{configurable:true,get(){return state(this).time},set(value){state(this).time=value}},
        duration:{configurable:true,get(){return 100}},readyState:{configurable:true,get(){return state(this).ready}},
        paused:{configurable:true,get(){return state(this).paused}},seeking:{configurable:true,get(){return false}},
        ended:{configurable:true,get(){return false}},error:{configurable:true,get(){return state(this).error}},
        play:{configurable:true,value:function(){state(this).paused=false;plays.push(this);this.dispatchEvent(new Event('play'));return Promise.resolve()}},
        pause:{configurable:true,value:function(){state(this).paused=true;this.dispatchEvent(new Event('pause'))}},
        load:{configurable:true,value:function(){state(this).ready=0;state(this).time=0}}
      });
      const realTimeout=window.setTimeout,realClear=window.clearTimeout,mediaTimers=new Map();let nextTimer=-1;
      window.setTimeout=(fn,delay,...args)=>{if([2000,5000,20000,330000].includes(delay)){const id=nextTimer--;mediaTimers.set(id,{fn,delay});return id}return realTimeout(fn,delay,...args)};
      window.clearTimeout=id=>{if(mediaTimers.has(id))mediaTimers.delete(id);else realClear(id)};
      const fire=id=>{const timer=mediaTimers.get(id);if(!timer)throw Error('Missing media timer');mediaTimers.delete(id);timer.fn()};
      const fail=(v,code=2)=>{state(v).error={code};v.dispatchEvent(new Event('error'))};
      const metadata=v=>{state(v).ready=1;v.dispatchEvent(new Event('loadedmetadata'))};
      const openMedia=async id=>{const opening=openPlayer(id);heldViewerRequests.at(-1).resolve(id,{playable:true,media_duration_seconds:100});await opening;return $('playerVideo')};
      let v=await openMedia('media-fixture');metadata(v);v.volume=.25;v.muted=true;v.defaultPlaybackRate=1.25;v.playbackRate=1.25;await v.play();state(v).time=12;fail(v,4);
      const firstRetry=mediaAttempt.retryTimer;fail(v,2);checks.mediaRetrySingleFlight=mediaAttempt.retryTimer===firstRetry&&mediaTimers.get(firstRetry).delay===2000;
      seekObservation(32);v.dispatchEvent(new Event('seeked'));v.pause();fire(firstRetry);const oldVideo=v;v=$('playerVideo');
      checks.mediaPauseAndSeek=oldVideo!==v&&state(v).paused&&plays.length===1&&pendingSeek===32;
      checks.mediaPreferences=v.volume===.25&&v.muted&&v.defaultPlaybackRate===1.25&&v.playbackRate===1.25;
      const writesBeforeRestore=playbackRequests().length;playerPlayed=true;v.dispatchEvent(new Event('timeupdate'));checks.mediaRestoreNoZeroWrite=playbackRequests().length===writesBeforeRestore;
      metadata(v);checks.mediaRestoreSeek=state(v).time===32&&pendingSeek===null;
      playerPlayed=false;oldVideo.dispatchEvent(new Event('loadedmetadata'));fail(oldVideo);checks.mediaOldSourceFenced=mediaAttempt.video===v&&!mediaAttempt.retryTimer;
      fail(v);const secondRetry=mediaAttempt.retryTimer;checks.mediaBackoff=mediaTimers.get(secondRetry).delay===5000;fire(secondRetry);v=$('playerVideo');fail(v);
      checks.mediaRetryBound=mediaRetryCount===2&&sources.length===3&&playerMediaError&&!mediaAttempt&&!$('playerRetryMedia').hidden;
      const unchanged=refreshPlayer();heldViewerRequests.at(-1).resolve('still available',{playable:true,media_duration_seconds:100});await unchanged;checks.mediaPollNoLoop=sources.length===3;
      retryMediaManually();v=$('playerVideo');checks.mediaManualRetry=sources.length===4&&mediaRetryCount===0&&state(v).paused;
      metadata(v);await v.play();v.dispatchEvent(new Event('waiting'));const stallTimer=mediaAttempt.stallTimer,staleStall=mediaTimers.get(stallTimer).fn;v.pause();checks.mediaPausedStallCancelled=!mediaTimers.has(stallTimer)&&!mediaAttempt.stallTimer;
      await v.play();playerData.backup_playback=true;v.dispatchEvent(new Event('waiting'));const slowRange=mediaAttempt.stallTimer;staleStall();checks.mediaBackupStallBudget=mediaAttempt.stallTimer===slowRange&&mediaTimers.get(slowRange).delay===330000&&!mediaAttempt.retryTimer;
      v.pause();playerData.backup_playback=false;
      await v.play();v.dispatchEvent(new Event('stalled'));fire(mediaAttempt.stallTimer);const stallRetry=mediaAttempt.retryTimer;v.dispatchEvent(new Event('playing'));checks.mediaStallRecovered=!mediaTimers.has(stallRetry)&&!mediaAttempt.retryTimer;
      v.dispatchEvent(new Event('waiting'));fire(mediaAttempt.stallTimer);fire(mediaAttempt.retryTimer);v=$('playerVideo');checks.mediaActiveResume=!state(v).paused&&plays.at(-1)===v;
      fail(v,3);checks.mediaDecodeTerminal=playerMediaError&&!mediaAttempt&&!$('playerRetryMedia').hidden;
      retryMediaManually();v=$('playerVideo');fail(v);const staleTimer=mediaAttempt.retryTimer,staleCallback=mediaTimers.get(staleTimer).fn;playerPlayed=false;closePlayer();
      const next=await openMedia('media-fixture');staleCallback();fail(v);checks.mediaSameIdReopenFenced=mediaAttempt.video===next&&!mediaAttempt.retryTimer;
      fail(next);const policyTimer=mediaAttempt.retryTimer,policyCallback=mediaTimers.get(policyTimer).fn;const unavailable=refreshPlayer();heldViewerRequests.at(-1).resolve('unavailable',{playable:false});await unavailable;policyCallback();const available=refreshPlayer();heldViewerRequests.at(-1).resolve('available',{playable:true});await available;checks.mediaPolicyChangeFenced=!mediaAttempt&&playerMediaError&&!$('playerRetryMedia').hidden;
      retryMediaManually();fail($('playerVideo'));const authTimer=mediaAttempt.retryTimer,authCallback=mediaTimers.get(authTimer).fn;clearAccountViews();authCallback();checks.mediaLogoutFenced=!mediaAttempt&&!mediaTimers.has(authTimer)&&!playerId;
      window.setTimeout=realTimeout;window.clearTimeout=realClear;
      document.body.setAttribute('data-viewer-smoke',Object.values(checks).every(Boolean)?'PASS':'FAIL');
      document.body.setAttribute('data-viewer-checks',JSON.stringify(checks));
    }catch(e){document.body.setAttribute('data-viewer-smoke','FAIL');document.body.setAttribute('data-viewer-checks',String(e));}})();
  </script>`;
  const path=join(dir,'fixture.html'); writeFileSync(path,html.replace('<script>',mock+'<script>').replace('</body>',test+'</body>'));
  const result=spawnSync(process.env.CHROME_BIN||'google-chrome',['--headless','--disable-gpu','--no-sandbox','--disable-background-networking','--no-first-run','--no-default-browser-check','--user-data-dir='+join(dir,'profile'),'--window-size=1069,915','--virtual-time-budget=2000','--dump-dom',pathToFileURL(path).href],{encoding:'utf8',timeout:20000,maxBuffer:8*1024*1024});
  const checks=result.stdout?.match(/data-viewer-checks="([^"]*)"/)?.[1];
  if(result.status!==0||!result.stdout?.includes('data-viewer-smoke="PASS"')) throw Error('Browser viewer fixture failed: '+(checks||result.error||result.stderr?.slice(-500)));
  console.log('Browser viewer layout, sparse coverage, gaps, stale and zero counts, like rates, refusal and backup playback notices: PASS');
} finally {rmSync(dir,{recursive:true,force:true});}
