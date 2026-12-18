// Execute the actual inline dashboard functions in a DOM/network fixture.
// This supplements (does not substitute for) the Chromium visual fixtures.
import {readFileSync} from 'node:fs';
import assert from 'node:assert/strict';
import vm from 'node:vm';
const html=readFileSync(new URL('../index.html',import.meta.url),'utf8');
const script=html.slice(html.indexOf('<script>')+8,html.lastIndexOf('</script>'));
function section(begin,end){const a=script.indexOf(begin),b=script.indexOf(end,a+1);assert.ok(a>=0&&b>a,begin);return script.slice(a,b)}
const requests=[], feeds=[], refs={logBody:{},logDrawer:{classList:{remove(){},add(){}}},logTitle:{}};
class EventSourceFixture{
  constructor(url){this.url=url;this.handlers={};feeds.push(this)}
  close(){this.closed=true}
  addEventListener(event,fn){this.handlers[event]=fn}
}
let fetched=0,expired=0;
const ctx=vm.createContext({EventSource:EventSourceFixture,document:{hidden:false,addEventListener(){}},
 acc:{authed:true},dashboardEventsVersion:1,eventFeed:null,eventHealthy:false,eventRetryAt:0,eventPollAt:0,
 authGeneration:0,fetchChannels(){fetched++},sessionExpired(){expired++},
 channels:{a:{display_name:'A',rec_id:'one'},b:{display_name:'B',rec_id:'two'}},
 logCh:null,logLoad:null,AbortController,setTimeout,clearTimeout,
 $:id=>refs[id],esc:x=>x,api:(path,opt)=>new Promise(resolve=>requests.push({path,opt,resolve}))});
vm.runInContext(section('function stopDashboardEvents()','/* polling —'),ctx);
vm.runInContext(section('function openLog(id)','/* Account-first recordings'),ctx);
ctx.syncDashboardEvents();assert.equal(feeds.length,1);const first=feeds[0];assert.equal(first.url,'/api/operations/events');
first.handlers.invalidate();assert.equal(fetched,1);assert.equal(ctx.eventHealthy,true);
ctx.document.hidden=true;ctx.syncDashboardEvents();assert.equal(first.closed,true);
first.handlers.invalidate();assert.equal(fetched,1);ctx.document.hidden=false;
ctx.syncDashboardEvents();const second=feeds.at(-1);second.onerror();assert.equal(ctx.eventHealthy,false);ctx.syncDashboardEvents();assert.equal(feeds.length,2);
ctx.eventRetryAt=0;ctx.syncDashboardEvents();const third=feeds.at(-1);third.handlers['session-end']();assert.equal(expired,1);
ctx.authGeneration++;third.handlers['session-end']();assert.equal(expired,1);
ctx.openLog('a');ctx.refreshLog();assert.equal(requests.length,1);ctx.openLog('b');assert.equal(requests[0].opt.signal.aborted,true);
requests[1].resolve({log:['new B']});await new Promise(r=>setImmediate(r));assert.match(refs.logBody.innerHTML,/new B/);
requests[0].resolve({log:['old A']});await new Promise(r=>setImmediate(r));assert.doesNotMatch(refs.logBody.innerHTML,/old A/);
ctx.refreshLog();ctx.authGeneration++;ctx.closeLog();requests[2].resolve({log:['private-after-logout']});await new Promise(r=>setImmediate(r));assert.equal(refs.logBody.textContent,'');assert.doesNotMatch(refs.logBody.innerHTML,/private-after-logout/);
console.log('Dashboard functions: event negotiation, invalidation, retry/cooldown, visibility, stale sessions and log cancellation PASS');
