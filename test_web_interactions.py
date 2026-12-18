"""Run frontend interaction regressions in macOS JavaScriptCore."""
import ctypes as C
import json
import os
from pathlib import Path
import sys
import unittest

JSC_LIBRARY = os.environ.get('MAC_CONTROL_JSC_LIBRARY') or '/System/Library/Frameworks/JavaScriptCore.framework/JavaScriptCore'


@unittest.skipUnless(sys.platform == 'darwin' or os.environ.get('MAC_CONTROL_JSC_LIBRARY'), 'JavaScriptCore is supplied by macOS or MAC_CONTROL_JSC_LIBRARY')
class WebInteractionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = C.CDLL(JSC_LIBRARY)
        for name, (args, result) in {
            'JSGlobalContextCreate': ([C.c_void_p], C.c_void_p),
            'JSGlobalContextRelease': ([C.c_void_p], None),
            'JSStringCreateWithUTF8CString': ([C.c_char_p], C.c_void_p),
            'JSStringRelease': ([C.c_void_p], None),
            'JSEvaluateScript': ([C.c_void_p, C.c_void_p, C.c_void_p, C.c_void_p, C.c_int, C.POINTER(C.c_void_p)], C.c_void_p),
            'JSValueToStringCopy': ([C.c_void_p, C.c_void_p, C.POINTER(C.c_void_p)], C.c_void_p),
            'JSStringGetMaximumUTF8CStringSize': ([C.c_void_p], C.c_size_t),
            'JSStringGetUTF8CString': ([C.c_void_p, C.c_void_p, C.c_size_t], C.c_size_t),
        }.items():
            getattr(cls.js, name).argtypes = args
            getattr(cls.js, name).restype = result
        cls.web = Path(__file__).parent / 'web'

    def evaluate(self, script):
        js = self.js
        context = js.JSGlobalContextCreate(None)
        source = js.JSStringCreateWithUTF8CString(script.encode())
        exception = C.c_void_p()
        string = None
        try:
            value = js.JSEvaluateScript(context, source, None, None, 1, C.byref(exception))
            if exception.value:
                value = exception.value
            string = js.JSValueToStringCopy(context, value, None)
            length = js.JSStringGetMaximumUTF8CStringSize(string)
            buffer = C.create_string_buffer(length)
            js.JSStringGetUTF8CString(string, buffer, length)
            self.assertFalse(exception.value, buffer.value.decode())
            return json.loads(buffer.value.decode())
        finally:
            if string:
                js.JSStringRelease(string)
            js.JSStringRelease(source)
            js.JSGlobalContextRelease(context)

    def nearest(self, points, time, distance=3):
        source = (self.web / 'chart-inspector.js').read_text().split('const chartInspectors')[0]
        return self.evaluate(source + f'\nJSON.stringify(nearestChartPoint({json.dumps(points)},{time},{distance}));')

    def test_chart_selects_real_sample_without_interpolating_values(self):
        self.assertEqual(self.nearest([{'time': 100, 'value': 42}, {'time': 102, 'value': 80}], 101.5),
                         {'time': 102, 'value': 80})

    def test_chart_preserves_missing_samples_and_large_gaps(self):
        self.assertEqual(self.nearest([{'time': 100, 'value': 42}, {'time': 102, 'value': None}], 102),
                         {'time': 102, 'value': None})
        self.assertIsNone(self.nearest([{'time': 100, 'value': 42}, {'time': 180, 'value': 80}], 140))
        self.assertIsNone(self.nearest([], 100))

    def test_chart_keeps_zero_as_a_real_value(self):
        self.assertEqual(self.nearest([{'time': 100, 'value': 0}], 100)['value'], 0)

    def test_mobile_tab_switch_preserves_visual_position_and_keyboard_focus(self):
        source = (self.web / 'app.js').read_text().split('function selectPanel(')[1].split('function sizeMobilePanels')[0]
        script = '''
          const main={scrollTop:500}, tabs={getBoundingClientRect:()=>({top:document.body.dataset.panel==='inputs' ? 140:120})};
          let focusOptions=null;
          const button={dataset:{panel:'inputs'},setAttribute(){},focus(options){focusOptions=options;}};
          const document={body:{dataset:{panel:'controls'}},querySelectorAll:()=>[button]};
          const $=selector=>selector==='main' ? main:selector==='.panel-tabs' ? tabs:{setAttribute(){}};
          const matchMedia=()=>({matches:true});
        ''' + 'function selectPanel(' + source + '''
          selectPanel('inputs',true);
          JSON.stringify({scroll:main.scrollTop,panel:document.body.dataset.panel,focusOptions});
        '''
        self.assertEqual(self.evaluate(script), {'scroll': 520, 'panel': 'inputs', 'focusOptions': {'preventScroll': True}})

    def test_every_frontend_script_parses(self):
        scripts = {path.name: path.read_text() for path in self.web.glob('*.js')}
        self.assertTrue(self.evaluate('const scripts=' + json.dumps(scripts) + '; Object.values(scripts).forEach(source=>new Function(source)); JSON.stringify(true);'))

    def test_guide_renders_tables_code_and_untrusted_markup_as_text(self):
        source = (self.web / 'guide.js').read_text().split('let dashboardDocs=')[0]
        script = '''
          class Node {
            constructor(tag) {this.tagName=tag.toUpperCase();this.children=[];this.textContent='';this.attrs={};}
            append(...nodes) {this.children.push(...nodes);}
            replaceChildren() {this.children=[];}
            setAttribute(key,value) {this.attrs[key]=value;}
          }
          const document={createElement:tag=>new Node(tag),createTextNode:text=>({textContent:text})};
          const target=new Node('div');
        ''' + source + '''
          renderGuide('# Title\\n\\n<script>alert(1)</script> [bad](javascript:alert) [safe](https://example.com)\\n\\n| Name | Data |\\n| --- | --- |\\n| CPU | `42` |\\n\\n```json\\n{"value":0}\\n```',target);
          const all=[];function walk(node) {all.push(node);(node.children || []).forEach(walk);}walk(target);
          JSON.stringify({tags:all.filter(n=>n.tagName).map(n=>n.tagName),
            hrefs:all.filter(n=>n.href).map(n=>n.href),
            text:all.map(n=>n.textContent).join(''),code:all.filter(n=>n.tagName==='CODE').map(n=>n.textContent)});
        '''
        result = self.evaluate(script)
        self.assertNotIn('SCRIPT', result['tags'])
        self.assertIn('<script>alert(1)</script>', result['text'])
        self.assertEqual(result['hrefs'], ['https://example.com'])
        self.assertIn('TABLE', result['tags'])
        self.assertEqual(result['code'], ['42', '{"value":0}'])

    def test_api_paths_preserve_proxy_prefix_and_query_strings(self):
        source = (self.web / 'app.js').read_text().split('function appPath(')[1].split('async function api(')[0]
        for prefix in ('', '/mc'):
            script = 'const document={querySelector:()=>({content:' + json.dumps(prefix) + '})};function appPath(' + source
            self.assertEqual(self.evaluate(script + 'JSON.stringify(appPath("/api/stats?viewer=abc"));'),
                             prefix + '/api/stats?viewer=abc')

    def claude_pill(self, data, signed_in=True, now=1_800_000_000, provider="claude", elapsed=0):
        five, seven = ("claude-five-hour", "claude-seven-day") if provider == "claude" else ("codex-primary", "codex-secondary")
        source = (self.web / 'host-status.js').read_text().split('const claudeResetClock')[1].split('function scheduleHostStatus')[0]
        script = f'''
          const authenticated={json.dumps(signed_in)};
          let clock={now}*1000, usageResetTimer, tick;
          Date.now=()=>clock;
          const usageResetWindows=new Map(), document={{hidden:false}};
          const clearTimeout=()=>{{tick=null;}}, setTimeout=fn=>{{tick=fn;return 1;}};
          const element=()=>{{const classes=new Set();return {{hidden:false,textContent:'',title:'',style:{{}},classes,
            classList:{{toggle(name,on){{on ? classes.add(name):classes.delete(name);}}}}}};}};
          const nodes={{'#{provider}-usage':element(),'#{provider}-note':element()}};
          for(const id of ['#{five}','#{seven}','#claude-model-week']) {{
            const item=element(), strong=element(), meter=element(), label=element(), reset=element();
            item.querySelector=selector=>selector==='strong' ? strong:selector==='.claude-window-label' ? label:selector==='.usage-reset' ? reset:meter;
            item.strong=strong;item.meter=meter;item.label=label;item.reset=reset;nodes[id]=item;
          }}
          const $=selector=>nodes[selector];
        ''' + 'const claudeResetClock' + source + f'''
          render{provider.title()}Usage({json.dumps(data)});
          scheduleUsageResetTimers();
          if({elapsed}) {{clock+={elapsed}*1000;tick?.();}}
          const view=id=>({{hidden:nodes[id].hidden,text:nodes[id].strong.textContent,width:nodes[id].meter.style.width,classes:[...nodes[id].classes].sort()}});
          JSON.stringify({{note:nodes['#{provider}-note'].textContent,noteHidden:nodes['#{provider}-note'].hidden,
            stale:nodes['#{provider}-usage'].classes.has('is-stale'),title:nodes['#{provider}-usage'].title,
            reset:{{text:nodes['#{five}'].reset.textContent,hidden:nodes['#{five}'].reset.hidden}},resetTicking:tick!==null,
            five:view('#{five}'),seven:view('#{seven}'),fiveLabel:nodes['#{five}'].label.textContent,
            model:{{...view('#claude-model-week'),label:nodes['#claude-model-week'].label.textContent}}}});
        '''
        return self.evaluate(script)

    def test_claude_usage_pill_shows_fable_weekly_only_when_reported(self):
        now = 1_800_000_000
        base = {'state': 'available', 'updatedAt': now - 60, 'fiveHour': {'usedPercent': 34, 'resetsAt': now + 3600},
                'sevenDay': {'usedPercent': 9, 'resetsAt': now + 86400}}
        result = self.claude_pill({'claude': {**base, 'modelWeekly': [
            {'name': 'Sonnet', 'usedPercent': 50, 'resetsAt': now + 86400},
            {'name': 'Fable', 'usedPercent': 82.4, 'resetsAt': now + 86400}]}})
        self.assertEqual(result['model'], {'hidden': False, 'text': '82%', 'width': '82%', 'classes': ['is-high'], 'label': 'Fable'})
        self.assertIn('Fable weekly: 82% used', result['title'])
        self.assertIn('Sonnet weekly: 50% used', result['title'])
        for models in [[], None, [{'name': 'Fable', 'usedPercent': None}], [{'usedPercent': 5}]]:
            with self.subTest(models=models):
                self.assertTrue(self.claude_pill({'claude': {**base, 'modelWeekly': models}})['model']['hidden'])
        self.assertTrue(self.claude_pill({'claude': {'state': 'unavailable', 'modelWeekly': [
            {'name': 'Fable', 'usedPercent': 5, 'resetsAt': now + 60}]}})['model']['hidden'])

    def test_claude_usage_pill_rounds_clamps_and_flags_high_usage(self):
        now = 1_800_000_000
        result = self.claude_pill({'claude': {'state': 'available', 'updatedAt': now - 60,
                                              'fiveHour': {'usedPercent': 79.6, 'resetsAt': now + 3600},
                                              'sevenDay': {'usedPercent': 100, 'resetsAt': now + 86400}}})
        self.assertEqual(result['five'], {'hidden': False, 'text': '80%', 'width': '80%', 'classes': ['is-high']})
        self.assertEqual(result['seven'], {'hidden': False, 'text': '100%', 'width': '100%', 'classes': ['is-full']})
        self.assertEqual((result['note'], result['noteHidden'], result['stale']), ('', True, False))
        self.assertIn('Updated from Claude Code 1 min ago', result['title'])

    def test_claude_usage_pill_states_never_invent_readings(self):
        now = 1_800_000_000
        stale = self.claude_pill({'claude': {'state': 'available', 'updatedAt': now - 7200, 'fiveHour': None,
                                             'sevenDay': {'usedPercent': 12, 'resetsAt': now + 86400}}})
        self.assertEqual(stale['five'], {'hidden': False, 'text': '—', 'width': '0%', 'classes': []})
        self.assertTrue(stale['stale'])
        for data, signed_in, note in [({'claude': {'state': 'not-configured'}}, True, 'Set up'),
                                      ({'claude': {'state': 'unavailable'}}, True, 'Unavailable'),
                                      ({}, True, 'Unavailable'), (None, True, 'Checking…'),
                                      ({'claude': {'state': 'available', 'fiveHour': {'usedPercent': 5}}}, False, 'Sign in')]:
            with self.subTest(note=note):
                result = self.claude_pill(data, signed_in)
                self.assertEqual((result['note'], result['noteHidden']), (note, False))
                self.assertTrue(result['five']['hidden'] and result['seven']['hidden'])
                self.assertEqual(result['five']['text'], '—')

    def test_codex_usage_shows_actual_windows_and_expiry(self):
        now = 1_800_000_000
        usage = {'state': 'available', 'updatedAt': now - 60,
                 'primary': {'usedPercent': 80, 'resetsAt': now + 3600, 'windowMinutes': 300},
                 'secondary': {'usedPercent': 100, 'resetsAt': now + 86400, 'windowMinutes': 10080}}
        result = self.claude_pill({'codex': usage}, provider='codex')
        self.assertEqual(result['five'], {'hidden': False, 'text': '80%', 'width': '80%', 'classes': ['is-high']})
        self.assertEqual(result['seven']['text'], '100%')
        self.assertIn('is-full', result['seven']['classes'])
        self.assertIn('7d: 100% used', result['title'])
        self.assertIn('Manila', result['title'])
        self.assertEqual(result['fiveLabel'], '5h')
        usage['primary']['windowMinutes'] = 15
        usage['secondary']['resetsAt'] = now - 1
        usage['updatedAt'] = now - 7200
        result = self.claude_pill({'codex': usage}, provider='codex')
        self.assertEqual(result['fiveLabel'], '15m')
        self.assertEqual(result['seven']['text'], '—')
        self.assertTrue(result['stale'])

    def test_five_hour_reset_counts_down_and_expires_without_inventing_usage(self):
        now = 1_800_000_000
        for provider, key in [('claude', 'fiveHour'), ('codex', 'primary')]:
            data = {provider: {'state': 'available', 'updatedAt': now,
                              key: {'usedPercent': 82, 'resetsAt': now + 3661, 'windowMinutes': 300}}}
            with self.subTest(provider=provider):
                result = self.claude_pill(data, provider=provider)
                self.assertEqual(result['reset'], {'text': 'Resets in 1:01:01', 'hidden': False})
                self.assertTrue(result['resetTicking'])
                result = self.claude_pill(data, provider=provider, elapsed=62)
                self.assertEqual(result['reset']['text'], 'Resets in 0:59:59')
                result = self.claude_pill(data, provider=provider, elapsed=3661)
                self.assertEqual(result['reset'], {'text': '', 'hidden': True})
                self.assertEqual(result['five']['text'], '—')
                self.assertFalse(result['resetTicking'])
                self.assertTrue(self.claude_pill(data, signed_in=False, provider=provider)['reset']['hidden'])
                data[provider][key]['resetsAt'] = now - 1
                result = self.claude_pill(data, provider=provider)
                self.assertTrue(result['reset']['hidden'])
                self.assertEqual(result['five']['text'], '—')
                data[provider][key]['resetsAt'] = None
                self.assertTrue(self.claude_pill(data, provider=provider)['reset']['hidden'])
        data = {'codex': {'state': 'available', 'primary': {'usedPercent': 10, 'resetsAt': now + 3600, 'windowMinutes': 15}}}
        self.assertTrue(self.claude_pill(data, provider='codex')['reset']['hidden'])

    def test_codex_usage_states_clear_readings_when_signed_out(self):
        for data, signed_in, note in [(None, True, 'Checking…'), ({'codex': {'state': 'checking'}}, True, 'Checking…'),
                                     ({'codex': {'state': 'not-configured'}}, True, 'Set up'),
                                     ({'codex': {'state': 'unavailable'}}, True, 'Unavailable'),
                                     ({'codex': {'state': 'available', 'primary': {'usedPercent': 8}}}, False, 'Sign in')]:
            with self.subTest(note=note):
                result = self.claude_pill(data, signed_in, provider='codex')
                self.assertEqual(result['note'], note)
                self.assertTrue(result['five']['hidden'] and result['seven']['hidden'])
                self.assertEqual(result['five']['text'], '—')

    def drive_action(self,drive,password=None,mount=None):
        source=(self.web/'drives.js').read_text().split('async function changeDrive(')[1].split("$('#drive-unlock-form')")[0]
        script='''
          const pendingDrives=new Map(), driveData=[];
          let driveGeneration=0,driveTimer,prompted=false,request=null;
          const promptUnlock=()=>{prompted=true;};
          const renderDrives=()=>{}, clearTimeout=()=>{};
          const api=(path,body)=>{request=body;return new Promise(()=>{});};
        '''+'async function changeDrive('+source+f'''
          changeDrive({json.dumps(drive)},{json.dumps(password)},{json.dumps(mount)});
          JSON.stringify({{prompted,request,generation:driveGeneration}});
        '''
        return self.evaluate(script)

    def test_unlock_button_never_unmounts_a_partially_locked_drive(self):
        self.assertEqual(self.drive_action({'id':'fixture','mounted':True,'locked':True}),
                         {'prompted':True,'request':None,'generation':0})

    def test_password_retry_requests_mount_and_invalidates_prior_poll(self):
        result=self.drive_action({'id':'fixture','mounted':True,'locked':False},'fixture-only-password',True)
        self.assertEqual(result['request']['mounted'],True)
        self.assertEqual(result['generation'],1)

    # Product profile seam: the shared scripts are loaded in page order on a fake DOM. Selectors listed
    # as missing return null, so an unguarded lookup of an omitted section fails the test.
    def evaluate_page(self, readouts, profile=None, missing=(), lists=None, scripts=None):
        config = {'profile': profile if profile is None or isinstance(profile, str) else json.dumps(profile),
                  'missing': [*missing, *(['#dashboard-profile'] if profile is None else [])], 'lists': lists or {}}
        sources = [('fake page', FAKE_PAGE.replace('__CONFIG__', json.dumps(config)))]
        sources += [(name, (self.web / name).read_text()) for name in scripts or PRODUCT_SCRIPTS]
        sources += [(f'readout {index}', script) for index, script in enumerate([readouts] if isinstance(readouts, str) else readouts)]
        js = self.js
        context = js.JSGlobalContextCreate(None)
        text = None
        try:
            # One global context and one evaluation per script, as a browser runs classic scripts.
            for name, script in sources:
                source = js.JSStringCreateWithUTF8CString(script.encode())
                exception = C.c_void_p()
                string = None
                try:
                    value = js.JSEvaluateScript(context, source, None, None, 1, C.byref(exception))
                    if exception.value:
                        value = exception.value
                    string = js.JSValueToStringCopy(context, value, None)
                    length = js.JSStringGetMaximumUTF8CStringSize(string)
                    buffer = C.create_string_buffer(length)
                    js.JSStringGetUTF8CString(string, buffer, length)
                    text = buffer.value.decode()
                    self.assertFalse(exception.value, f'{name}: {text}')
                finally:
                    if string:
                        js.JSStringRelease(string)
                    js.JSStringRelease(source)
            return json.loads(text)
        finally:
            js.JSGlobalContextRelease(context)

    def test_profile_absent_keeps_mac_stats_power_usage_and_drive_defaults(self):
        stats = '''
          authenticated=true;
          const sample={time:1000,cpu:20,ram:40,intelGpu:12.5,amdGpuInfo:{state:'sleeping'},cpuTemperature:{celsius:50.4,label:'CPU die'}};
          const data={running:false,history:[sample]};
          renderStats(data);
          const textOf=id=>$(id).textContent, titleOf=id=>$(id).title, ariaOf=id=>$(id).getAttribute('aria-label');
          const asleep={gpuName:textOf('#gpu-stat-name'),gpuNameTitle:titleOf('#gpu-stat-name'),gpuDetail:titleOf('#gpu-stat-detail'),
            amdName:textOf('#amd-stat-name'),amdDetail:[textOf('#amd-stat-detail'),titleOf('#amd-stat-detail')],
            gpuAria:ariaOf('#gpu-chart'),amdAria:ariaOf('#amd-chart'),status:textOf('#stats-status span'),
            temperatures:['cpu','gpu','amd'].map(name=>[textOf(`#${name}-temperature`),textOf(`#${name}-temperature-label`)]),
            series:['gpu','amd'].map(name=>chartInspectors.get($(`#${name}-chart`)).config.series.map(line=>[line.key,line.name,line.color])),
            views:Object.keys(activityViews).slice(0,5),gpuView:activityViews.gpu,amdView:activityViews.amd,
            event:fakeEvents.filter(event=>event.type==='dashboard:stats').at(-1).detail===data};
          renderStats({running:true,history:[{time:1002,amdGpu:7,amdGpuInfo:{state:'active',name:'AMD Radeon Fixture'}}]});
          renderPowerDetail(false);
          renderClaudeUsage({claude:{state:'not-configured'}});renderCodexUsage({codex:{state:'unavailable'}});
          JSON.stringify({asleep,awakeAria:ariaOf('#amd-chart'),awakeName:textOf('#amd-stat-name'),fanUi,
            power:textOf('#activity-detail'),claude:titleOf('#claude-usage'),codex:titleOf('#codex-usage')});
        '''
        result = self.evaluate_page(stats)
        self.assertEqual(result['asleep'], {
            'gpuName': 'INTEGRATED', 'gpuNameTitle': 'Intel GPU',
            'gpuDetail': 'Live utilization reported by the macOS graphics driver.', 'amdName': 'DISCRETE',
            'amdDetail': ['Sleeping · powered down', 'macOS has powered down this GPU to save energy. Its utilization is zero while powered off.'],
            'gpuAria': 'Intel GPU utilization over the last two minutes. Current: 12.5 percent.',
            'amdAria': 'AMD GPU utilization over the last two minutes. Current: unavailable. GPU powered down by macOS.',
            'status': 'Waiting for your Mac',
            'temperatures': [['50°C', 'CPU die'], ['—°C', 'Intel GPU'], ['Sleeping', 'Powered down by macOS']],
            'series': [[['intelGpu', 'Intel GPU', '#a79abd']], [['amdGpu', 'AMD GPU', '#c49b79']]],
            'views': ['cpu', 'gpu', 'amd', 'ram', 'network'],
            'gpuView': {'name': 'Intel GPU', 'lines': [{'key': 'intelGpu', 'name': 'Intel GPU', 'color': '#a79abd'}]},
            'amdView': {'name': 'AMD GPU', 'lines': [{'key': 'amdGpu', 'name': 'AMD GPU', 'color': '#c49b79'}]},
            'event': True})
        self.assertEqual(result['awakeAria'], 'AMD GPU utilization over the last two minutes. Current: 7 percent. ')
        self.assertEqual(result['awakeName'], 'AMD Radeon Fixture')
        self.assertTrue(result['fanUi'])
        self.assertEqual(result['power'], 'Whole-Mac system power · readings every 10 seconds.')
        self.assertEqual(result['claude'], 'Claude plan usage is not set up: add the Mac Control status line to Claude Code (see README)')
        self.assertEqual(result['codex'], 'Codex plan usage: install Codex and sign in with ChatGPT on the host Mac (see README)')
        drives = '''
          authenticated=true;
          renderDrives([FIXTURE_DRIVE]);
          const button=driveCards.get('fixture').querySelector('button');
          const before={text:button.textContent,aria:button.getAttribute('aria-label'),state:driveCards.get('fixture').querySelector('.drive-state span').textContent};
          button.fire('click');
          JSON.stringify({before,after:button.textContent,requests:fakeRequests.filter(request=>request.url==='/api/drives')});
        '''.replace('FIXTURE_DRIVE', json.dumps(FIXTURE_DRIVE))
        result = self.evaluate_page(drives)
        self.assertEqual(result['before'], {'text': 'Mounted', 'aria': 'Unmount Fixture', 'state': '/Volumes/Fixture'})
        self.assertEqual(result['after'], 'Unmounting…')
        self.assertEqual(result['requests'], [{'url': '/api/drives', 'method': 'POST', 'body': {'id': 'fixture', 'mounted': False}}])

    def test_profile_absent_keeps_mac_control_copy_and_preset_toast(self):
        readouts = ['''
          const textOf=id=>$(id).textContent;
          const signedOut={device:textOf('#device-name'),sync:textOf('#sync-label'),footer:textOf('#footer-status')};
          authenticated=true;render();
          const waiting=textOf('#sync-label');
          setupRequired=false;showLogin();const intro=textOf('#auth-intro');
          setupRequired=true;canSetup=false;showLogin();const setupElsewhere=textOf('#auth-intro');
          presets={work:{name:'Workday',brightness:75,keyboard:45,volume:30,mute:0}};
          state={capabilities:{brightness:true,keyboard:true,volume:true,mute:true,media:true,keyboardAuto:true,displaySleep:true},
            brightness:60,keyboard:40,volume:30,muted:false};
          setOnline(true);
          fakeResponses['POST /api/presets']={state,skipped:['keyboard']};
          const preset=document.querySelectorAll('[data-preset]')[0];
          globalThis.observed={signedOut,waiting,intro,setupElsewhere,sliders,profile:dashboardProfile,copy:dashboardCopy('anything','fallback'),
            online:{sync:textOf('#sync-label'),footer:textOf('#footer-status'),brightness:textOf('#brightness-note'),keyboard:textOf('#keyboard-note'),
              media:textOf('#media-description'),presetTitle:preset.title,graphics:$('#graphics-toggle').title,auto:textOf('#keyboard-auto .state-label')}};
          preset.fire('click');
          JSON.stringify(true);
        ''', '''
          JSON.stringify({...observed,toast:[$('#toast').textContent,$('#toast').className]});
        ''']
        result = self.evaluate_page(readouts, lists={'[data-preset]': [{'preset': 'work'}]})
        self.assertEqual(result['signedOut'], {'device': 'Your Mac', 'sync': 'SIGN IN TO GET STARTED', 'footer': 'WAITING FOR A LOCAL CONNECTION'})
        self.assertEqual(result['waiting'], 'WAITING FOR YOUR MAC')
        self.assertEqual(result['intro'], 'Enter your password to control your Mac.')
        self.assertEqual(result['setupElsewhere'], 'Set your dashboard password once on the host Mac at localhost:8765, then sign in here.')
        self.assertEqual((result['sliders'], result['profile'], result['copy']), (['brightness', 'keyboard', 'volume'], {}, 'fallback'))
        self.assertEqual(result['online'], {
            'sync': 'IN SYNC WITH YOUR MAC', 'footer': 'LOCAL FIRST. ALWAYS.', 'brightness': 'Built-in display',
            'keyboard': 'Manual brightness', 'media': 'Your Mac’s media keys, right here.',
            'presetTitle': 'Workday: display 75%, keyboard 45%, volume 30%, unmuted',
            'graphics': 'GPU controls need one-time setup: run install-graphics-helper.command on the host Mac', 'auto': 'Off'})
        self.assertEqual(result['toast'], ['Applied available controls. keyboard unavailable on this Mac.', 'toast visible error'])

    def test_profile_overrides_copy_gpu_cards_and_hints_on_a_page_without_mac_sections(self):
        readouts = ['''
          authenticated=true;
          const sample={time:1000,cpu:20,ram:40,intelGpu:3,nvidiaGpu:41,nvidiaGpuInfo:{name:'NVIDIA Fixture',state:'active'},
            nvidiaTemperature:{celsius:55.2,label:'NVIDIA GPU'},fans:[{id:0,name:'Left',rpm:2000,minimum:1200,maximum:6000}]};
          const data={running:true,history:[sample]};
          renderStats(data);renderFans(sample,true,{version:4});
          const textOf=id=>$(id).textContent, titleOf=id=>$(id).title, ariaOf=id=>$(id).getAttribute('aria-label');
          const awake={name:textOf('#nvidia-stat-name'),value:textOf('#nvidia-stat-value'),detail:titleOf('#nvidia-stat-detail'),aria:ariaOf('#nvidia-chart'),
            temperatures:['cpu','nvidia'].map(name=>[textOf(`#${name}-temperature`),textOf(`#${name}-temperature-label`)]),
            series:chartInspectors.get($('#nvidia-chart')).config.series.map(line=>[line.key,line.name,line.color]),
            views:Object.keys(activityViews).slice(0,5),view:activityViews.nvidia,event:fakeEvents.filter(event=>event.type==='dashboard:stats').at(-1).detail===data};
          renderStats({running:true,history:[{time:1002,nvidiaGpuInfo:{state:'sleeping'}}]});
          renderPowerDetail(false);
          renderClaudeUsage({claude:{state:'not-configured'}});renderCodexUsage({codex:{state:'not-configured'}});
          const signedOut={device:textOf('#device-name'),footer:textOf('#footer-status')};
          presets={work:{name:'Workday',brightness:75,keyboard:45,volume:30,mute:0}};
          state={capabilities:{brightness:true,keyboard:false,volume:true,mute:true,media:true,displaySleep:true},
            brightness:60,keyboard:null,volume:30,muted:false,brightnessNote:'Monitor fixture note'};
          setOnline(true);
          const onlineView={sync:textOf('#sync-label'),footer:textOf('#footer-status'),brightness:textOf('#brightness-note'),media:textOf('#media-description'),
            presetTitle:document.querySelectorAll('[data-preset]')[0].title};
          state={...state,brightness:0};render();
          fakeResponses['POST /api/presets']={state,skipped:['keyboard']};
          document.querySelectorAll('[data-preset]')[0].fire('click');
          globalThis.observed={sliders,fanUi,awake,asleep:{detail:titleOf('#nvidia-stat-detail'),label:textOf('#nvidia-temperature-label'),aria:ariaOf('#nvidia-chart')},
            power:textOf('#activity-detail'),claude:titleOf('#claude-usage'),codex:titleOf('#codex-usage'),signedOut,online:onlineView,dimmest:textOf('#brightness-note'),
            copy:[dashboardCopy('footerOffline','fallback'),dashboardCopy('missing','fallback'),dashboardCopy('mediaDescription','fallback')]};
          JSON.stringify(true);
        ''', '''
          observed.toasts=[[$('#toast').textContent,$('#toast').className]];
          fakeResponses['POST /api/presets']={state,skipped:['keyboard','mute']};
          document.querySelectorAll('[data-preset]')[0].fire('click');
          JSON.stringify(true);
        ''', '''
          observed.toasts.push([$('#toast').textContent,$('#toast').className]);
          JSON.stringify(observed);
        ''']
        result = self.evaluate_page(readouts, profile=PRODUCT_PROFILE, missing=PRODUCT_MISSING, lists={'[data-preset]': [{'preset': 'work'}]})
        self.assertEqual((result['sliders'], result['fanUi']), (['brightness', 'volume'], False))
        self.assertEqual(result['awake'], {
            'name': 'NVIDIA Fixture', 'value': 41, 'detail': 'Live utilization reported by the Windows graphics driver.',
            'aria': 'NVIDIA GPU utilization over the last two minutes. Current: 41 percent.',
            'temperatures': [['—°C', 'CPU temperature'], ['55°C', 'NVIDIA GPU']],
            'series': [['nvidiaGpu', 'NVIDIA GPU', '#76b900']], 'views': ['cpu', 'gpu', 'nvidia', 'ram', 'network'],
            'view': {'name': 'NVIDIA GPU', 'lines': [{'key': 'nvidiaGpu', 'name': 'NVIDIA GPU', 'color': '#76b900'}]}, 'event': True})
        self.assertEqual(result['asleep'], {
            'detail': 'Windows has powered down this GPU to save energy. Its utilization is zero while powered off.',
            'label': 'Powered down by Windows', 'aria': 'NVIDIA GPU utilization over the last two minutes. Current: unavailable.'})
        self.assertEqual(result['power'], 'Fixture power detail.')
        self.assertEqual((result['claude'], result['codex']), ('Claude fixture hint.', 'Codex fixture hint.'))
        self.assertEqual(result['signedOut'], {'device': 'Your PC', 'footer': 'WAITING FOR A LOCAL CONNECTION'})
        self.assertEqual(result['online'], {'sync': 'IN SYNC WITH YOUR PC', 'footer': 'LOCAL FIRST. ALWAYS.', 'brightness': 'Monitor fixture note',
                                            'media': '', 'presetTitle': 'Workday: display 75%, volume 30%, unmuted'})
        self.assertEqual(result['dimmest'], 'Dimmest · stays dim')
        # A null or missing copy entry falls back; an empty string is a deliberate value.
        self.assertEqual(result['copy'], ['fallback', 'fallback', ''])
        # This page offers no keyboard slider, so the server's keyboard skip is not reported as an error.
        self.assertEqual(result['toasts'], [['Workday applied.', 'toast visible'],
                                            ['Applied available controls. mute unavailable on this PC.', 'toast visible error']])

    def test_profile_drive_confirmation_needs_a_second_tap_within_four_seconds(self):
        steps = self.evaluate_page('''
          authenticated=true;
          renderDrives([FIXTURE_DRIVE]);
          const card=driveCards.get('fixture'), button=card.querySelector('button');
          const view=()=>({text:button.textContent,aria:button.getAttribute('aria-label'),confirming:button.classList.contains('is-confirming'),
            state:card.querySelector('.drive-state span').textContent});
          const posts=()=>fakeRequests.filter(request=>request.url==='/api/drives').map(request=>request.body);
          const steps=[view()];
          button.fire('click');steps.push({...view(),posts:posts()});
          fakeRunTimers(4000);steps.push({...view(),posts:posts()});
          button.fire('click');button.fire('click');steps.push({...view(),posts:posts()});
          JSON.stringify(steps);
        '''.replace('FIXTURE_DRIVE', json.dumps(FIXTURE_DRIVE)), profile=PRODUCT_PROFILE, missing=PRODUCT_MISSING)
        self.assertEqual(steps[0], {'text': 'Connected', 'aria': 'Eject Fixture', 'confirming': False, 'state': '/Volumes/Fixture'})
        self.assertEqual(steps[1], {'text': 'Tap again to eject', 'aria': 'Confirm eject Fixture', 'confirming': True,
                                    'state': '/Volumes/Fixture', 'posts': []})
        self.assertEqual(steps[2], {**steps[0], 'posts': []})
        self.assertEqual(steps[3], {'text': 'Ejecting…', 'aria': 'Eject Fixture', 'confirming': False, 'state': '/Volumes/Fixture',
                                    'posts': [{'id': 'fixture', 'mounted': False}]})
        unmounted = {**FIXTURE_DRIVE, 'mounted': False, 'state': 'unmounted', 'volumes': [{'filesystem': 'exfat', 'mounted': False}]}
        result = self.evaluate_page('''
          authenticated=true;renderDrives([DRIVE]);
          const button=driveCards.get('fixture').querySelector('button');
          const before=[button.textContent,driveCards.get('fixture').querySelector('.drive-state span').textContent];
          button.fire('click');
          JSON.stringify({before,posts:fakeRequests.filter(request=>request.url==='/api/drives').map(request=>request.body)});
        '''.replace('DRIVE', json.dumps(unmounted)), profile=PRODUCT_PROFILE, missing=PRODUCT_MISSING)
        # Mounting is never confirmed: one tap, as on Mac Control.
        self.assertEqual(result, {'before': ['Unmounted', 'Unmounted · available to remount'], 'posts': [{'id': 'fixture', 'mounted': True}]})

    def test_profile_that_is_missing_or_invalid_uses_mac_defaults(self):
        for profile in (None, '', '{not json', '[1, 2]', 'null', '7'):
            with self.subTest(profile=profile):
                result = self.evaluate_page("JSON.stringify({profile:dashboardProfile,sliders,copy:dashboardCopy('deviceName','Your Mac')});",
                                            profile=profile, scripts=('app.js',))
                self.assertEqual(result, {'profile': {}, 'sliders': ['brightness', 'keyboard', 'volume'], 'copy': 'Your Mac'})

    def test_fan_ui_guard_without_fan_elements(self):
        result = self.evaluate_page('''
          authenticated=true;
          const sample={time:1,fans:[{id:0,name:'Left',rpm:2000,minimum:1200,maximum:6000}],fanMode:'auto'};
          renderStats({running:true,history:[sample],fanControl:true,fanController:{version:4,controllerMode:'auto'}});
          renderFans(sample,true,{version:4});
          JSON.stringify({fanUi,fanData:fanData===sample,readings:$('#fan-readings'),setup:$('#fan-setup')});
        ''', missing=('#fan-', '#target-', '#constant-', '#cpu-target-input', '.fan-section'),
            scripts=('app.js', 'chart-inspector.js', 'stats.js'))
        self.assertEqual(result, {'fanUi': False, 'fanData': True, 'readings': None, 'setup': None})

    def test_render_dispatches_dashboard_state_with_the_current_state(self):
        readouts = ['''
          globalThis.stateEvents=()=>fakeEvents.filter(event=>event.type==='dashboard:state');
          // A listener sees the page already rendered from the state it receives.
          globalThis.rendered=[];
          document.addEventListener('dashboard:state',event=>rendered.push([event.detail,$('#brightness-value').textContent]));
          globalThis.observed={beforeFirst:stateEvents().map(event=>[event instanceof CustomEvent,event.detail])};
          globalThis.marks={polled:{capabilities:{brightness:true,keyboard:true,volume:true,mute:true,displaySleep:true},
            brightness:60,keyboard:40,volume:30,muted:false}};
          fakeResponses['GET /api/presets']={presets:{}};
          fakeResponses['GET /api/state']=marks.polled;
          authenticated=true;marks.seen=stateEvents().length;
          refresh(true);
          JSON.stringify(true);
        ''', '''
          const afterPoll=stateEvents().slice(marks.seen);
          observed.poll={count:afterPoll.length,current:afterPoll.at(-1).detail===marks.polled&&state===marks.polled,
            requests:fakeRequests.filter(request=>request.url==='/api/state').length,rendered:rendered.at(-1)[1]};
          marks.applied={...marks.polled,brightness:40};
          fakeResponses['POST /api/control']=marks.applied;
          marks.seen=stateEvents().length;
          enqueue('brightness',40,true);fakeRunTimers(0);
          JSON.stringify(true);
        ''', '''
          const afterControl=stateEvents().slice(marks.seen);
          observed.control={current:afterControl.at(-1).detail===marks.applied&&state===marks.applied,
            onlyRealStates:afterControl.every(event=>event.detail===marks.polled||event.detail===marks.applied),
            brightness:afterControl.at(-1).detail.brightness,rendered:rendered.at(-1)[1],
            stateRequests:fakeRequests.filter(request=>request.url==='/api/state').length};
          JSON.stringify(observed);
        ''']
        result = self.evaluate_page(readouts, scripts=('app.js',))
        # start() renders once before any state is read, so the first event carries null.
        self.assertEqual(result['beforeFirst'], [[True, None]])
        self.assertEqual(result['poll'], {'count': 1, 'current': True, 'requests': 1, 'rendered': 60})
        # The control response is the new state; the event carries it without another /api/state read.
        self.assertEqual(result['control'], {'current': True, 'onlyRealStates': True, 'brightness': 40, 'rendered': 40,
                                             'stateRequests': 1})


PRODUCT_SCRIPTS = ('app.js', 'chart-inspector.js', 'stats.js', 'power.js', 'host-status.js', 'drives.js', 'guide.js')
# A product page without the graphics toggle, keyboard backlight, media help, fan controls or AMD card.
PRODUCT_MISSING = ('#graphics-toggle', '[data-graphics]', '#keyboard', '[data-control="keyboard"]', '#media-help', '#help-dialog',
                   '#helper-path', '#fan-', '#target-', '#constant-', '#cpu-target-input', '.fan-section', '#amd-',
                   '#gpu-temperature', '#panel-inputs', '#input-', '#inputs-')
PRODUCT_PROFILE = {
    'sliders': ['brightness', 'volume'],
    'gpus': [{'prefix': 'gpu', 'key': 'intelGpu', 'vendor': 'Intel', 'badge': 'INTEGRATED', 'color': '#a79abd'},
             {'prefix': 'nvidia', 'key': 'nvidiaGpu', 'vendor': 'NVIDIA', 'badge': 'DISCRETE', 'color': '#76b900'}],
    'temperatures': [{'element': 'cpu', 'key': 'cpuTemperature', 'label': 'CPU temperature', 'gpuKey': None},
                     {'element': 'nvidia', 'key': 'nvidiaTemperature', 'label': 'NVIDIA GPU', 'gpuKey': 'nvidiaGpuInfo'}],
    'drives': {'confirmUnmount': True, 'labels': {'mounted': 'Connected', 'unmountAction': 'Eject', 'confirmAction': 'Confirm eject',
                                                  'unmounting': 'Ejecting…'}},
    'copy': {'deviceName': 'Your PC', 'osName': 'Windows', 'powerDetail': 'Fixture power detail.',
             'claudeSetupHint': 'Claude fixture hint.', 'codexSetupHint': 'Codex fixture hint.', 'syncDone': 'IN SYNC WITH YOUR PC',
             'presetUnavailable': 'unavailable on this PC.', 'brightnessZeroNote': 'Dimmest · stays dim',
             'mediaDescription': '', 'footerOffline': None},
}
FIXTURE_DRIVE = {'id': 'fixture', 'name': 'Fixture', 'connected': True, 'mounted': True, 'locked': False, 'state': 'mounted',
                 'size': 64e9, 'volumes': [{'filesystem': 'exfat', 'mounted': True, 'mountPoint': '/Volumes/Fixture'}]}
# Minimal browser globals and DOM for loading the shared scripts in JavaScriptCore.
FAKE_PAGE = r"""
'use strict';
const fakeConfig=__CONFIG__;
const fakeRegistry=new Map(), fakeTimers=new Map(), fakeRequests=[], fakeResponses={}, fakeEvents=[];
let fakeTimerId=0;
class FakeElement {
  constructor(tag,page=false) {
    this.tagName=String(tag).toUpperCase();this.page=page;this.children=[];this.parentElement=null;this.stubs={};
    this.attrs={};this.dataset={};this.listeners={};this.classes=new Set();
    this.style={setProperty(key,value) {this[key]=String(value);}};
    const classes=this.classes;
    this.classList={add:(...names)=>names.forEach(name=>classes.add(name)),remove:(...names)=>names.forEach(name=>classes.delete(name)),
      contains:name=>classes.has(name),
      toggle:(name,force)=>{const on=force===undefined ? !classes.has(name):!!force;if(on) classes.add(name);else classes.delete(name);return on;}};
    this.textContent='';this.title='';this.hidden=false;this.disabled=false;this.value='';this.innerHTML='';this.open=false;this.isConnected=true;
  }
  get className() {return [...this.classes].join(' ');}
  set className(value) {this.classes.clear();String(value).split(/\s+/).filter(Boolean).forEach(name=>this.classes.add(name));}
  setAttribute(key,value) {this.attrs[key]=String(value);}
  getAttribute(key) {return key in this.attrs ? this.attrs[key]:null;}
  removeAttribute(key) {delete this.attrs[key];}
  addEventListener(type,listener) {(this.listeners[type] ||= []).push(listener);}
  fire(type) {for(const listener of this.listeners[type] || []) listener({type,target:this,preventDefault() {}});}
  append(...nodes) {for(const node of nodes) {if(node instanceof FakeElement) node.parentElement=this;this.children.push(node);}}
  replaceChildren(...nodes) {this.children=[];this.append(...nodes);}
  remove() {this.isConnected=false;if(this.parentElement) this.parentElement.children=this.parentElement.children.filter(node=>node!==this);}
  matches(part) {return part.startsWith('.') ? this.classes.has(part.slice(1)):this.tagName===part.toUpperCase();}
  descendants() {const found=[];const walk=node=>node.children.forEach(child=>{if(child instanceof FakeElement) {found.push(child);walk(child);}});walk(this);return found;}
  querySelectorAll(selector) {
    let scope=[this];
    for(const part of selector.trim().split(/\s+/)) scope=scope.flatMap(node=>node.descendants().filter(child=>child.matches(part)));
    return scope;
  }
  // Page elements answer any child selector; elements the scripts create answer only real descendants.
  querySelector(selector) {return this.querySelectorAll(selector)[0] || (this.page ? this.stubs[selector] ||= new FakeElement('span',true):null);}
  closest(selector) {return this.page ? this.stubs[`closest ${selector}`] ||= new FakeElement('article',true):null;}
  contains() {return false;}
  getBoundingClientRect() {return {top:0,left:0,right:320,bottom:114,width:320,height:114};}
  showModal() {this.open=true;}
  close() {this.open=false;this.fire('close');}
  focus() {}
  blur() {this.fire('blur');}
  select() {}
  animate() {return {finished:Promise.resolve(),cancel() {}};}
  cloneNode() {return new FakeElement(this.tagName);}
}
const fakeMissing=selector=>fakeConfig.missing.some(prefix=>selector.startsWith(prefix));
const document={
  hidden:false,activeElement:null,body:new FakeElement('body',true),documentElement:{clientWidth:1024,clientHeight:768},listeners:{},
  querySelector(selector) {
    if(selector==='meta[name="mac-control-base"]') return {content:''};
    if(fakeMissing(selector)) return null;
    if(!fakeRegistry.has(selector)) {
      const element=new FakeElement('div',true);
      if(selector==='#dashboard-profile') element.textContent=fakeConfig.profile;
      fakeRegistry.set(selector,element);
    }
    return fakeRegistry.get(selector);
  },
  getElementById(id) {return this.querySelector(`#${id}`);},
  querySelectorAll(selector) {
    if(!fakeRegistry.has(`all ${selector}`)) fakeRegistry.set(`all ${selector}`,
      (fakeConfig.lists[selector] || []).map(dataset=>Object.assign(new FakeElement('button',true),{dataset:{...dataset}})));
    return fakeRegistry.get(`all ${selector}`);
  },
  createElement:tag=>new FakeElement(tag),
  createElementNS:(namespace,tag)=>Object.assign(new FakeElement(tag),{namespaceURI:namespace}),
  createTextNode:text=>({textContent:text}),
  addEventListener(type,listener) {(this.listeners[type] ||= []).push(listener);},
  dispatchEvent(event) {fakeEvents.push(event);for(const listener of this.listeners[event.type] || []) listener(event);return true;}
};
globalThis.window=globalThis;
globalThis.addEventListener=()=>{};
globalThis.isSecureContext=false;
const navigator={};
class Event {constructor(type) {this.type=type;}}
class CustomEvent extends Event {constructor(type,init={}) {super(type);this.detail=init.detail;}}
class AbortController {constructor() {this.signal={};} abort() {}}
class ResizeObserver {observe() {}}
function setTimeout(callback,delay=0) {fakeTimers.set(++fakeTimerId,{callback,delay});return fakeTimerId;}
function clearTimeout(id) {fakeTimers.delete(id);}
function setInterval() {return 0;}
function fakeRunTimers(delay) {for(const [id,timer] of [...fakeTimers]) if(timer.delay===delay) {fakeTimers.delete(id);timer.callback();}}
const matchMedia=()=>({matches:false});
const crypto={getRandomValues:values=>values};
const getComputedStyle=()=>({borderRadius:'0px'});
function fetch(url,options={}) {
  fakeRequests.push({url,method:options.method,body:options.body===undefined ? undefined:JSON.parse(options.body)});
  const key=`${options.method} ${url}`;
  return key in fakeResponses ? Promise.resolve({ok:true,status:200,json:async()=>fakeResponses[key]}):new Promise(()=>{});
}
JSON.stringify(true);
"""


if __name__ == '__main__':
    unittest.main()
