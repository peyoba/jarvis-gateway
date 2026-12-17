"""Offline behavior checks for the long-recording dashboard (no live model/device)."""

import shutil
import subprocess
from pathlib import Path

import pytest

DASHBOARD = Path(__file__).resolve().parents[1] / "src/jarvis_gateway/web/dashboard.html"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(not NODE, reason="Node.js is needed for dashboard behavior checks")

DOM_HARNESS = r"""
class Element {
  constructor(tag='div') {this.tagName=tag.toUpperCase();this.children=[];this.attrs={};this.events={};this.dataset={};this._text='';this.value='';this.hidden=false;this.disabled=false;this.scrollTop=0;}
  set textContent(value) {this._text=String(value);this.children=[];}
  get textContent() {return this._text+this.children.map(c=>c.textContent).join('');}
  appendChild(child) {this.children.push(child);return child;}
  replaceChildren(...children) {this._text='';this.children=children;}
  setAttribute(key,value) {this.attrs[key]=value;}
  addEventListener(key,fn) {this.events[key]=fn;}
  focus() {document.activeElement=this;}
  remove() {}
  click() {return this.events.click?.();}
}
const nodes={};
const $=id=>nodes[id]||(nodes[id]=new Element());
const document={getElementById:$,hidden:false,activeElement:null,createElement:tag=>new Element(tag),createTextNode:text=>{const e=new Element('#text');e.textContent=text;return e;},body:new Element('body')};
"""

HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const html = fs.readFileSync(process.argv[1], 'utf8');
const source = html.slice(html.indexOf('// 长录音读取只携带令牌'), html.indexOf('  micBtn.addEventListener("mousedown"'));
""" + DOM_HARNESS + r"""
const rowCell=(cls,text)=>{const el=new Element('span');el.className=cls;el.textContent=text;return el;};
const sample=(id,extra={})=>Object.assign({session:id,started:'2026-11-19T20:55:00',state:'finalized',processing_state:'ready',seconds:70,expected_seq:3,file_count:2,marker_count:1,transcribed_segments:2,total_segments:2,error:null,has_transcript:true,has_note:true,transcript_content:'# 逐字稿\n[00:00] 测试转写',note_content:'# 整理纪要\n## 结论\n- 测试结论',transcript_file:'/recordings/'+id+'.transcript.md',note_file:'/notes/'+id+'.md'},extra);
let fetchImpl=async()=>({ok:true,status:200,json:async()=>({recordings:[],total:0,counts:{},broken_count:0})});
let confirmResult=true;
const window={confirm:()=>confirmResult};
const confirm=()=>confirmResult;
const rawFetch=(...args)=>fetchImpl(...args);
const getToken=()=> 'test-token';
const api = new Function('$','document','rowCell','rawFetch','getToken','confirm',source+`
  return {recordStage,recordClock,renderRecordMarkdown,refreshRecordings,selectRecording,refreshRecordDetail,
    setDetail(d){recordDetail=d;recordSelected=d.session;renderRecordDetail();},
    state(){return {selected:recordSelected,offset:recordOffset,detail:recordDetail,tab:recordTab,busy:recordListBusy};}};
`)($,document,rowCell,rawFetch,getToken,confirm);
const settle=()=>new Promise(resolve=>setImmediate(resolve));
(async()=>{
"""


def run_js(case):
    result = subprocess.run(
        [NODE, "-e", HARNESS + case + "\n})().catch(e=>{console.error(e);process.exitCode=1;});", str(DASHBOARD)],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_recording_states_and_duration():
    run_js(r"""
assert.equal(api.recordStage(sample('a',{state:'open',processing_state:'queued'})).label,'上传中');
assert.equal(api.recordStage(sample('a',{processing_state:'summarizing'})).label,'整理纪要');
assert.equal(api.recordClock(21600),'6:00:00');
api.setDetail(sample('a',{processing_state:'transcribing',transcribed_segments:1}));
assert.match($('record-progress').textContent,/1 \/ 2/);
assert.equal($('record-progress').children[0].max,2);
assert.equal($('record-retry').hidden,true);
api.setDetail(sample('a',{processing_state:'error',error:'summary_failed'}));
assert.equal($('record-retry').hidden,false);
assert.match($('record-progress').textContent,/纪要生成失败/);
api.setDetail(sample('a',{state:'open',processing_state:'error'}));
assert.equal($('record-retry').hidden,true);
assert.match($('record-progress').textContent,/尚未封场/);
""")


def test_markdown_is_plain_safe_content_and_tabs_download():
    run_js(r"""
const container=new Element();
api.renderRecordMarkdown(container,'---\nprivate: metadata\n---\n# 标题\n- **结论**\n<script>alert(1)</script>\n[链接](javascript:alert(1))\n`代码`');
assert(!container.textContent.includes('private: metadata'));
assert(container.textContent.includes('<script>alert(1)</script>'));
const tags=[];function visit(e){tags.push(e.tagName);e.children.forEach(visit);}visit(container);
assert(!tags.includes('SCRIPT'));assert(!tags.includes('A'));assert(tags.includes('STRONG'));
api.setDetail(sample('a'));
assert.match($('record-document').textContent,/测试结论/);
assert.equal($('record-download').disabled,false);
$('record-transcript-tab').click();
assert.match($('record-document').textContent,/测试转写/);
assert.equal($('record-transcript-tab').attrs['aria-pressed'],'true');
api.setDetail(sample('a',{transcript_content:null,transcript_file:null}));
assert.equal($('record-download').disabled,true);
assert.match($('record-document').textContent,/尚未生成/);
""")


def test_empty_list_and_auth_errors_are_visible_without_prompt():
    run_js(r"""
await api.refreshRecordings(true);
assert.match($('record-list').textContent,/还没有收到长录音/);
assert.equal($('record-detail').hidden,true);
assert.equal($('record-page').textContent,'0 场录音');
fetchImpl=async()=>({ok:false,status:401});
await api.refreshRecordings(true);
assert.match($('record-status').textContent,/访问令牌/);
assert.equal($('record-refresh').disabled,false);
fetchImpl=async()=>{throw new Error('network unavailable');};
await api.refreshRecordings(true);
assert.match($('record-status').textContent,/network unavailable/);
""")


def test_list_auto_selects_document_and_preserves_selection_on_poll():
    run_js(r"""
const open=sample('upload',{state:'open',has_note:false,has_transcript:false});
const ready=sample('ready');
let detailCalls=0;
fetchImpl=async(url,opts)=>{
 assert.equal(opts.headers['X-Jarvis-Token'],'test-token');
 if(url.includes('session=')){detailCalls++;return {ok:true,status:200,json:async()=>ready};}
 return {ok:true,status:200,json:async()=>({recordings:[open,ready],total:2,counts:{uploading:1,ready:1,error:0,processing:0}})};
};
await api.refreshRecordings(true);await settle();
assert.equal(api.state().selected,'ready');
assert.equal($('record-uploading').textContent,'1');
assert.equal($('record-ready').textContent,'1');
const originalButton=$('record-list').children[1];
await api.refreshRecordings(false);await settle();
assert.equal($('record-list').children[1],originalButton);
assert.equal(detailCalls,1);
assert.match($('record-document').textContent,/测试结论/);
""")


def test_stale_detail_response_cannot_overwrite_new_selection():
    run_js(r"""
let resolveOld;
fetchImpl=async(url)=>{
 if(url.includes('session=old'))return new Promise(resolve=>{resolveOld=resolve;});
 return {ok:true,status:200,json:async()=>sample('new')};
};
api.selectRecording('old');
api.selectRecording('new');await settle();
resolveOld({ok:true,status:200,json:async()=>sample('old',{note_content:'不应出现的旧文稿'})});
await settle();await settle();
assert.equal(api.state().detail.session,'new');
assert(!$('record-document').textContent.includes('不应出现'));
""")


def test_retry_is_confirmed_and_uses_existing_durable_endpoint():
    run_js(r"""
const failed=sample('failed',{processing_state:'error',error:'summary_failed'});
api.setDetail(failed);
let posts=0;
fetchImpl=async(url,opts)=>{
 if(opts.method==='POST'){
  posts++;assert.equal(url,'/record?session=failed&retry=1');assert.equal(opts.body,'');
  return {ok:true,status:200,json:async()=>({state:'finalized',processing_state:'queued'})};
 }
 const queued=sample('failed',{processing_state:'queued'});
 return {ok:true,status:200,json:async()=>url.includes('session=')?queued:{recordings:[queued],total:1,counts:{processing:1}}};
};
confirmResult=false;await $('record-retry').click();assert.equal(posts,0);
confirmResult=true;await $('record-retry').click();await settle();
assert.equal(posts,1);assert.equal($('record-retry').hidden,true);
assert.match($('record-progress').textContent,/排队/);
""")


def test_pagination_blocks_duplicate_clicks_during_fetch():
    run_js(r"""
let resolveList;
fetchImpl=async()=>new Promise(resolve=>{resolveList=resolve;});
const pending=api.refreshRecordings(true);
$('record-next').click();$('record-next').click();
assert.equal(api.state().offset,0);
assert.equal($('record-next').disabled,true);
resolveList({ok:true,status:200,json:async()=>({recordings:[],total:0,counts:{}})});
await pending;
assert.equal(api.state().busy,false);
""")


def test_dashboard_ids_css_and_full_script_syntax():
    html = DASHBOARD.read_text()
    assert 'href="#recordings"' in html
    assert "#record-retry[hidden]{display:none}" in html
    assert 'aria-labelledby="record-heading"' in html
    script = html.split("<script>", 1)[1].split("</script>", 1)[0]
    result = subprocess.run([NODE, "--check"], input=script, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    # Every direct ID lookup has a matching static DOM element.
    import re
    referenced = set(re.findall(r'\$\("(record-[\w-]+)"\)', script))
    present = set(re.findall(r'id="(record-[\w-]+)"', html))
    assert not referenced - present


def test_reading_tabs_prioritize_minutes_and_transcript_not_audio_inventory():
    run_js(r"""
api.setDetail(sample('long',{
 note_content:'# 录音豆\n## 音频\n- 不应抢占阅读区的音频清单\n## 结构化纪要\n- **结论**：展示整理结果\n- **待办**：第二条也要显示\n## 全文转写\n不应混在纪要中的逐字稿',
 transcript_content:'# 录音逐字稿\n## 原音频\n- 不应抢占阅读区的音频清单\n## 全文（时间为相对偏移）\n### 第 1 段\n应显示的完整逐字稿'
}));
assert.match($('record-document').textContent,/展示整理结果/);
assert.match($('record-document').textContent,/第二条也要显示/);
assert(!$('record-document').textContent.includes('音频清单'));
assert(!$('record-document').textContent.includes('混在纪要'));
$('record-transcript-tab').click();
assert.match($('record-document').textContent,/应显示的完整逐字稿/);
assert(!$('record-document').textContent.includes('音频清单'));
""")
