"""Isolated recording-settings UI checks; all HTTP/model calls are offline stubs."""

import re
import subprocess
from html.parser import HTMLParser

import pytest
from test_recording_dashboard import DASHBOARD, DOM_HARNESS, NODE

pytestmark = pytest.mark.skipif(not NODE, reason="Node.js is needed for dashboard behavior checks")

SETTINGS = DASHBOARD.with_name("settings.html")
SETTINGS_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const html = fs.readFileSync(process.argv[1], 'utf8');
const source = html.split('<script>')[1].split('</script>')[0].trim();
""" + DOM_HARNESS + r"""
let storedToken='test-token';
const localStorage={getItem:()=>storedToken,setItem:(_,value)=>{storedToken=value;},removeItem:()=>{storedToken='';}};
let fetchImpl=async()=>{throw new Error('Unexpected settings request');};
function boot({hostname='gateway.local',start=false}={}){
 const window={location:{hostname}};
 const exposed=source.replace(/\}\)\(\);$/, `return {loadRecordSettings,saveRecordSettings,recordSettingsPatch,initialSettings,
  settingsState(){return {busy:recordSettingsBusy,dirty:recordSettingsDirty};}};})();`);
 const code=start ? exposed : exposed.replace('Promise.all([loadRecordSettings(), loadWeather()]);\nreturn', 'Promise.resolve();\nreturn');
 return new Function('document','window','localStorage','fetch','return '+code)(document,window,localStorage,(...args)=>fetchImpl(...args));
}
let api=boot();
const settle=()=>new Promise(resolve=>setImmediate(resolve));
const snapshot=()=>({settings:{transcription_enabled:true,summary_enabled:true,summary_mode:'hermes',
 summary_api:{base_url:'https://summary.example/v1',model:'summary-model',timeout:120,api_key_set:true},
 asr_mode:'whisper',asr_api:{base_url:'https://asr.example/v1',model:'whisper-1',timeout:60,api_key_set:true},
 asr_language:'zh',hermes:{model:'',timeout:180},recordings_dir:'/audio',transcripts_dir:'/transcripts',minutes_dir:'/minutes'},
 status:{hermes_available:true,summary_configured:true,asr_configured:true},environment_overrides:[]});
const response=data=>({ok:true,status:200,json:async()=>data});
const event={preventDefault(){}};
const edit=(name,value)=>{$('record-settings-'+name).value=value;$('record-settings-form').events.input();};
const check=(name,value)=>{$('record-settings-'+name).checked=value;$('record-settings-form').events.change();};
const load=async()=>{fetchImpl=async()=>response(snapshot());await api.loadRecordSettings();};
(async()=>{
"""


def run_settings_js(case):
    result = subprocess.run(
        [NODE, "-e", SETTINGS_HARNESS + case + "\n})().catch(e=>{console.error(e);process.exitCode=1;});",
         str(SETTINGS), str(DASHBOARD)],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_settings_load_once_with_auth_and_preserve_dirty_edits():
    run_settings_js(r"""
let calls=[];
fetchImpl=async(url,options)=>{
 calls.push(url);assert.equal(options.headers['X-Jarvis-Token'],'test-token');assert.equal(options.cache,'no-store');
 assert.equal(url,'/recording-settings');return response(snapshot());
};
api=boot({start:true});await api.initialSettings;
assert.deepEqual(calls,['/recording-settings']);
assert.equal($('record-settings-save').disabled,false);
assert.equal($('record-settings-hermes').hidden,false);
assert.equal($('record-settings-asr-api').hidden,true);
assert.equal($('record-settings-summary-key').value,'');
assert.match($('record-settings-summary-key-state').textContent,/已保存密钥/);
edit('language','en');
await api.loadRecordSettings();
assert.deepEqual(calls,['/recording-settings']);
assert.equal($('record-settings-language').value,'en');
assert.equal(api.settingsState().dirty,true);
""")


def test_partial_save_omits_blank_secrets_and_does_not_reload_recordings():
    run_settings_js(r"""
await load();edit('summary-mode','api');edit('summary-model','new-model');edit('summary-key','   ');
assert.equal($('record-settings-summary-api').hidden,false);assert.equal($('record-settings-hermes').hidden,true);
const calls=[];
fetchImpl=async(url,options)=>{
 calls.push([url,options]);
 if(options.method==='POST'){
  assert.equal(url,'/recording-settings');assert.equal(options.headers['Content-Type'],'application/json');
  assert.equal(options.headers['X-Jarvis-Token'],'test-token');
  assert.deepEqual(JSON.parse(options.body),{summary_mode:'api',summary_api:{model:'new-model'}});
  const data=snapshot();data.settings.summary_mode='api';data.settings.summary_api.model='new-model';return response(data);
 }
 throw new Error('Unexpected request to '+url);
};
await api.saveRecordSettings(event);await settle();
assert.equal(calls.length,1);assert.equal(calls[0][1].method,'POST');
assert.equal(api.settingsState().dirty,false);assert.equal($('record-settings-summary-key').value,'');
assert.match($('record-settings-status').textContent,/设置已保存/);
assert.match($('record-settings-status').textContent,/未调用模型.*未自动重试/);
""")


def test_explicit_clear_and_new_keys_use_direct_partial_schema():
    run_settings_js(r"""
await load();check('summary-clear',true);edit('asr-key',' new-secret ');edit('asr-mode','api');
edit('asr-url','https://new-asr.example/v1');edit('asr-model','new-asr');edit('asr-timeout','3600');
assert.equal($('record-settings-summary-key').disabled,true);assert.equal($('record-settings-asr-api').hidden,false);
const patch=api.recordSettingsPatch();
assert.deepEqual(patch,{asr_mode:'api',summary_api:{api_key:''},asr_api:{base_url:'https://new-asr.example/v1',model:'new-asr',timeout:3600,api_key:'new-secret'}});
assert(!('settings' in patch));assert(!JSON.stringify(patch).includes('api_key_set'));
""")


def test_transcription_gates_summary_and_hermes_has_only_model_timeout():
    run_settings_js(r"""
await load();check('transcription',false);
assert.equal($('record-settings-summary').disabled,true);assert.equal($('record-settings-summary').checked,false);
assert.deepEqual(api.recordSettingsPatch(),{transcription_enabled:false,summary_enabled:false});
check('transcription',true);check('summary',true);edit('hermes-model','installed-model');edit('hermes-timeout','1');
assert.deepEqual(api.recordSettingsPatch(),{hermes:{model:'installed-model',timeout:1}});
edit('hermes-timeout','');assert.deepEqual(api.recordSettingsPatch(),{hermes:{model:'installed-model'}});
""")


@pytest.mark.parametrize("status, expected", [(409, "正忙"), (400, "设置无效"), (401, "访问令牌"), (500, "连接")])
def test_save_errors_preserve_edits_and_do_not_retry(status, expected):
    run_settings_js(r"""
await load();edit('minutes-dir','/new-minutes');edit('summary-key','keep-input-on-error');
let calls=0;fetchImpl=async()=>{calls++;return {ok:false,status:STATUS};};
await api.saveRecordSettings(event);await api.loadRecordSettings();
assert.equal(calls,1);assert.equal($('record-settings-minutes-dir').value,'/new-minutes');
assert.equal($('record-settings-summary-key').value,'keep-input-on-error');
assert.equal(api.settingsState().dirty,true);assert.equal($('record-settings-save').disabled,false);
assert.match($('record-settings-status').textContent,/EXPECTED/);assert.match($('record-settings-status').textContent,/已保留/);
""".replace("STATUS", str(status)).replace("EXPECTED", expected))


def test_busy_load_and_save_prevent_duplicate_requests():
    run_settings_js(r"""
let resolveLoad,calls=0;
fetchImpl=async()=>{calls++;return new Promise(resolve=>{resolveLoad=resolve;});};
const pending=api.loadRecordSettings();await api.loadRecordSettings();
assert.equal(calls,1);assert.equal($('record-settings-save').disabled,true);assert.equal($('record-settings-fields').disabled,true);
resolveLoad(response(snapshot()));await pending;
edit('language','en');let resolveSave;
fetchImpl=async(url,options)=>{
 if(options.method==='POST'){calls++;return new Promise(resolve=>{resolveSave=resolve;});}
 return response({recordings:[],total:0,counts:{}});
};
const saving=api.saveRecordSettings(event);await api.saveRecordSettings(event);
assert.equal(calls,2);assert.equal($('record-settings-save').disabled,true);assert.equal($('record-settings-fields').disabled,true);
assert.equal($('record-settings-form').attrs['aria-busy'],'true');
resolveSave(response(snapshot()));await saving;await settle();
assert.equal($('record-settings-save').disabled,false);assert.equal($('record-settings-fields').disabled,false);
""")


def test_load_failure_manual_reload_and_timeout_are_clean_chinese():
    run_settings_js(r"""
fetchImpl=async()=>{throw new Error('<script>private debug details</script>');};
await api.loadRecordSettings();assert.equal($('record-settings-reload').hidden,false);
assert.equal($('record-settings-save').disabled,true);assert.match($('record-settings-status').textContent,/读取设置失败/);
assert(!$('record-settings-status').textContent.includes('private'));
fetchImpl=async()=>response(snapshot());await $('record-settings-reload').click();
assert.equal($('record-settings-save').disabled,false);assert.equal($('record-settings-reload').hidden,true);
edit('language','en');let calls=0;
fetchImpl=async()=>{calls++;const e=new Error('private');e.name='AbortError';throw e;};
await api.saveRecordSettings(event);await settle();
assert.equal(calls,1);assert.equal($('record-settings-language').value,'en');
assert.match($('record-settings-status').textContent,/结果尚未确认/);
""")


def test_invalid_timeout_and_relative_directory_block_post_and_noop_does_not_call_api():
    run_settings_js(r"""
await load();let calls=0;fetchImpl=async()=>{calls++;return response(snapshot());};
await api.saveRecordSettings(event);assert.equal(calls,0);assert.match($('record-settings-status').textContent,/没有需要保存/);
for(const invalid of ['0','3601','1.5','']){
 edit('asr-timeout',invalid);await api.saveRecordSettings(event);
 assert.equal(calls,0);assert.match($('record-settings-status').textContent,/1–3600/);
}
edit('asr-timeout','60');edit('recordings-dir','relative/audio');await api.saveRecordSettings(event);
assert.equal(calls,0);assert.match($('record-settings-status').textContent,/绝对路径/);
assert.equal($('record-settings-recordings-dir').value,'relative/audio');
""")


def test_override_status_is_plain_text_and_no_connection_button_or_unsafe_hermes_controls():
    run_settings_js(r"""
assert.equal($('record-settings-recordings-choose').hidden,true);
api=boot({hostname:'localhost'});
const data=snapshot();data.environment_overrides=['recordings_dir','<img src=x onerror=alert(1)>'];data.status.hermes_available=false;
fetchImpl=async()=>response(data);await api.loadRecordSettings();
assert.equal($('record-settings-recordings-choose').hidden,false);
assert.equal($('record-settings-recordings-choose').disabled,true);
assert.equal($('record-settings-recordings-dir').readOnly,true);
assert.equal($('record-settings-transcripts-choose').disabled,false);
assert.equal($('record-settings-overrides').hidden,false);assert.match($('record-settings-overrides').textContent,/<img/);
assert.equal($('record-settings-overrides').children.length,0);assert.match($('record-settings-capabilities').textContent,/Hermes 不可用/);
""")

    class Tags(HTMLParser):
        def __init__(self):
            super().__init__()
            self.tags = []

        def handle_starttag(self, tag, attrs):
            self.tags.append((tag, dict(attrs)))

    html = SETTINGS.read_text()
    parser = Tags()
    parser.feed(html)
    settings = [(tag, attrs) for tag, attrs in parser.tags if attrs.get("id", "").startswith("record-settings")]
    by_id = {attrs["id"]: (tag, attrs) for tag, attrs in settings}
    assert by_id["record-settings"][0] == "section"
    assert "disabled" in by_id["record-settings-save"][1]
    labels = {attrs.get("for") for tag, attrs in parser.tags if tag == "label"}
    assert all(attrs["id"] in labels for tag, attrs in settings if tag in {"input", "select"})
    for _, attrs in settings:
        if attrs.get("type") == "number":
            assert attrs["min"] == "1" and attrs["max"] == "3600" and attrs["step"] == "1"
    assert not any(re.search(r"executable|profile|hermes-path|test-connection", name) for name in by_id)
    assert "YYYYMMDD-SID.transcript.md" in html and "YYYYMMDD-SID.md" in html
    assert "旧文件不移动、不删除，仍可访问" in html
    assert "已有会话的文稿保留原路径" in html


def test_dashboard_only_links_to_settings_and_never_prompts_for_token():
    dashboard = DASHBOARD.read_text()
    settings = SETTINGS.read_text()
    for form in ("token-form", "weather-settings-form", "record-settings-form"):
        assert f'id="{form}"' not in dashboard
        assert f'id="{form}"' in settings
    for target in ("/settings", "/settings#access-token", "/settings#record-settings"):
        assert f'href="{target}"' in dashboard
    assert 'id="auth-token"' not in dashboard
    assert "window.prompt(" not in dashboard
    assert 'href="/">返回控制台' in settings


def test_weather_form_loads_and_saves_on_loopback():
    run_settings_js(r"""
const calls=[];
fetchImpl=async(url,opts)=>{
 calls.push([url,opts]);assert.equal(opts.headers['X-Jarvis-Token'],'test-token');
 if(url==='/recording-settings') return response(snapshot());
 assert.equal(url,'/weather-settings');
 const data={editable:true,provider:opts.method==='POST'?'qweather':'wttr',api_host:'weather.example',location:'测试城市'};
 return response(data);
};
api=boot({hostname:'localhost',start:true});await api.initialSettings;
assert.equal($('weather-settings-form').hidden,false);
assert.equal($('weather-settings-save').disabled,true);
$('weather-api-key').value='weather-test-key';$('weather-api-key').events.input();
assert.equal($('weather-settings-save').disabled,false);
await $('weather-settings-form').events.submit(event);
assert.deepEqual(calls.map(([url,opts])=>[url,opts.method]),[
 ['/recording-settings',undefined],['/weather-settings',undefined],['/weather-settings','POST'],
]);
assert.deepEqual(JSON.parse(calls[2][1].body),{api_key:'weather-test-key'});
assert.equal($('weather-api-key').value,'');
assert.match($('weather-settings-status').textContent,/保存成功/);
""")


def test_dashboard_shortcut_skips_focused_controls():
    run_settings_js(r"""
const listeners={};const keyboardWindow={addEventListener:(name,fn)=>{listeners[name]=fn;}};
let starts=0,prevented=0;
const dashboard=fs.readFileSync(process.argv[2],'utf8');
const start=dashboard.indexOf('// Spacebar push-to-talk support');
const keyboard=dashboard.slice(start,dashboard.indexOf('  refresh();',start));
new Function('window','startRecording','stopRecording','holdActive',keyboard)(keyboardWindow,()=>{starts++;},()=>{},false);
for(const tagName of ['SUMMARY','INPUT','SELECT','BUTTON']){
 listeners.keydown({code:'Space',target:{tagName},repeat:false,preventDefault(){prevented++;}});
}
assert.equal(starts,0);assert.equal(prevented,0);
listeners.keydown({code:'Space',target:{tagName:'BODY'},repeat:false,preventDefault(){prevented++;}});
assert.equal(starts,1);assert.equal(prevented,1);
""")
