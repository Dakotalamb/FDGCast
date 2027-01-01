import tempfile
import unittest
import time
import asyncio
from unittest.mock import patch, AsyncMock
from aiohttp.test_utils import TestClient, TestServer
from forgecast.server import State, create_app


class ServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.state=State(self.temp.name,demo=True)
        self.client=TestClient(TestServer(create_app(self.state)))
        await self.client.start_server()
        self.headers={'Host':'127.0.0.1:17654','Authorization':'Bearer '+self.state.browser_key}

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def test_optimizer_requires_auth_and_demo_cannot_open_windows_settings(self):
        with patch.object(self.state.optimizer,'start') as start, patch('forgecast.server.open_settings') as settings:
            for op in ({'op':'stream_optimizer','enabled':True},{'op':'windows_settings','page':'captures'}):
                response=await self.client.post('/api/action',headers={'Host':'127.0.0.1:17654'},json=op)
                self.assertEqual(response.status,401)
                response=await self.client.post('/api/action',headers=self.headers,json=op)
                self.assertEqual(response.status,400)
            start.assert_not_called();settings.assert_not_called()

    async def test_optimizer_forwards_only_valid_choices_and_saves_after_success(self):
        self.state.demo=False
        selected=dict(priority=False,animations=True,power=False,game_mode=False)
        with patch.object(self.state.optimizer,'start') as start:
            response=await self.client.post('/api/action',headers=self.headers,json={'op':'stream_optimizer','enabled':True,'options':selected})
            self.assertEqual(response.status,200)
            start.assert_called_once_with(None,selected)
            self.assertEqual(self.state.config['optimizer_options'],selected)
        with patch.object(self.state.optimizer,'start') as start:
            response=await self.client.post('/api/action',headers=self.headers,json={'op':'stream_optimizer','enabled':True,'options':{'power':'yes'}})
            self.assertEqual(response.status,400);start.assert_not_called()
        with patch.object(self.state.optimizer,'start',side_effect=ValueError('Windows denied the change')):
            response=await self.client.post('/api/action',headers=self.headers,json={'op':'stream_optimizer','enabled':True,'options':dict(selected,power=True)})
            self.assertEqual(response.status,400)
            self.assertEqual(self.state.config['optimizer_options'],selected)
        self.state.demo=True

    async def test_pairing_code_retained_only_in_authenticated_form_endpoint(self):
        self.state.vault.set('hub_token', 'SAVED-PAIR-CODE')
        response = await self.client.get('/api/pairing', headers=self.headers)
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())['token'], 'SAVED-PAIR-CODE')
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        response = await self.client.get('/api/state', headers=self.headers)
        self.assertNotIn('SAVED-PAIR-CODE', await response.text())
        response = await self.client.get('/api/report', headers=self.headers)
        self.assertNotIn('SAVED-PAIR-CODE', await response.text())
        response = await self.client.get('/api/pairing', headers={'Host':'127.0.0.1:17654'})
        self.assertEqual(response.status, 401)
        response = await self.client.get('/api/pairing', headers={**self.headers, 'Authorization':'Bearer '+self.state.native_key})
        self.assertEqual(response.status, 401)

    async def test_saved_pairing_does_not_falsely_claim_connected(self):
        self.state.vault.set('hub_token', 'saved')
        response = await self.client.get('/api/state', headers=self.headers)
        data = await response.json()
        self.assertTrue(data['hub_paired'])
        self.assertNotEqual(data['hub_connection'], 'connected')
        self.state.hub_connection = 'connected'
        response = await self.client.get('/api/state', headers=self.headers)
        self.assertEqual((await response.json())['hub_connection'], 'connected')

    async def test_history_and_text_report_require_browser_auth_and_exclude_secrets(self):
        self.state.vault.set('hub_token','DO-NOT-SHARE')
        self.state.history.record('incident',title='Test destination disruption.',code='reconnecting')
        response=await self.client.get('/api/report-text',headers=self.headers)
        self.assertEqual(response.status,200)
        body=await response.json()
        self.assertIn('FDGCast Diagnostic Report',body['text'])
        self.assertNotIn('DO-NOT-SHARE',body['text'])
        response=await self.client.get('/api/report-text',headers={'Host':'127.0.0.1:17654'})
        self.assertEqual(response.status,401)
        response=await self.client.get('/api/state',headers=self.headers)
        self.assertIn('stream_history',await response.json())

    async def test_preflight_warns_without_blocking_or_starting_outputs(self):
        self.state.demo=False
        response=await self.client.post('/api/action',headers=self.headers,json={'op':'preflight'})
        self.assertEqual(response.status,200)
        body=await response.json()
        self.assertFalse(body['blocks_streaming'])
        self.assertTrue(body['checks'])
        self.assertEqual(len(self.state.commands),0)
        self.state.demo=True

    async def test_all_chat_platforms_visible_before_account_discovery(self):
        from forgecast.server import preflight
        platforms={'twitch','youtube','kick','facebook','instagram','rumble','tiktok'}
        self.assertEqual(set(self.state.statuses),platforms)
        response=await self.client.get('/api/state',headers=self.headers)
        self.assertEqual(set((await response.json())['statuses']),platforms)
        checks={r['label']:r for r in preflight(self.state)}
        for p in platforms:
            self.assertEqual(checks[p.title()+' chat']['help_tab'],'setup')
        self.assertIn('private API URL',checks['Rumble chat']['result'])
        self.assertIn('experimental',checks['Tiktok chat']['result'])

    async def test_native_capability_is_refreshed_and_old_module_clears_it(self):
        headers={**self.headers,'Authorization':'Bearer '+self.state.native_key}
        for value,expected in [(['portrait_v1'],{'portrait_v1'}),([],set()),(['unknown'],set()),('portrait_v1',set())]:
            response=await self.client.post('/native/poll',headers=headers,json={'features':value,'outputs':[]})
            self.assertEqual(response.status,200)
            self.assertEqual(self.state.native_features,expected)
        self.state.native_features={'portrait_v1'}
        response=await self.client.post('/native/poll',headers=headers,json={'outputs':[]})
        self.assertEqual(response.status,200);self.assertEqual(self.state.native_features,set())

    async def test_doctor_notification_setting_validates_boolean(self):
        self.state.demo=False
        response=await self.client.post('/api/action',headers=self.headers,json={'op':'doctor_settings','notifications':'false'})
        self.assertEqual(response.status,400)
        response=await self.client.post('/api/action',headers=self.headers,json={'op':'doctor_settings','notifications':False})
        self.assertEqual(response.status,200)
        self.assertFalse(self.state.config['doctor_notifications'])
        self.state.demo=True

    async def test_doctor_sensitivity_is_saved_and_validated(self):
        self.state.demo=False
        r=await self.client.post('/api/action',headers=self.headers,json={'op':'doctor_settings','sensitivity':'relaxed'})
        self.assertEqual(r.status,200)
        self.assertEqual(self.state.doctor.sensitivity,'relaxed')
        self.assertEqual(self.state.history.sensitivity,'relaxed')
        r=await self.client.post('/api/action',headers=self.headers,json={'op':'doctor_settings','sensitivity':'extreme'})
        self.assertEqual(r.status,400)

    async def test_kick_invalid_cursor_and_payload_do_not_stop_following_messages(self):
        from forgecast.server import accept_kick_rows
        self.state.config['kick']={'channel_id':'123'}
        good={'message_id':'good','broadcaster':{'user_id':123,'channel_slug':'deco'},'sender':{'user_id':456,'username':'Viewer'},'content':'Hello'}
        accept_kick_rows(self.state,{'messages':[{'id':'bad','payload':{}},{'id':3,'payload':{'broadcaster':[]}},{'id':4,'payload':good}]})
        self.assertEqual(self.state.kick_after,4)
        self.assertEqual(self.state.chat.messages[-1]['platform'],'kick')
        self.assertEqual(self.state.statuses['kick'],'connected')

    async def test_events_include_only_twitch_follow_redeem_raid(self):
        from forgecast.server import combined_events
        self.state.chat.messages.clear()
        for kind,platform in [('follow','twitch'),('redeem','twitch'),('raid','twitch'),('sub','twitch'),('raid','kick'),('superChatEvent','youtube')]:
            self.state.chat.add(dict(id=kind+platform,platform=platform,kind=kind,time=20,origin='channel',user='Viewer',text='event'))
        self.assertEqual({r['kind'] for r in combined_events(self.state)},{'follow','redeem','raid'})
        self.assertEqual(len(combined_events(self.state)),3)

    async def test_state_auth(self):
        r=await self.client.get('/api/state',headers={'Host':'127.0.0.1:17654'})
        self.assertEqual(r.status,401)

    async def test_untrusted_host(self):
        r=await self.client.get('/api/state',headers={**self.headers,'Host':'evil.example'})
        self.assertEqual(r.status,403)

    async def test_untrusted_origin(self):
        r=await self.client.get('/api/state',headers={**self.headers,'Origin':'https://evil.example'})
        self.assertEqual(r.status,403)

    async def test_private_token_not_in_state(self):
        self.state.vault.set('obs_password','DO-NOT-LEAK')
        r=await self.client.get('/api/state',headers=self.headers)
        text=await r.text()
        self.assertNotIn('DO-NOT-LEAK',text)
        self.assertNotIn(self.state.browser_key,text)
        self.assertNotIn(self.state.native_key,text)

    async def test_demo_blocks_action(self):
        r=await self.client.post('/api/action',headers=self.headers,json={'op':'obs_command','command':'StartStream','confirmed':True})
        self.assertEqual(r.status,400)

    async def test_native_separate_auth(self):
        r=await self.client.post('/native/poll',headers=self.headers,json={})
        self.assertEqual(r.status,401)

    async def test_native_docks_show_chat_origin_and_doctor(self):
        self.state.chat.add({'id':'twitch:box:one','platform':'twitch',
                             'origin':'Box_Beard','user':'Viewer','text':'hello','shared':True})
        self.state.current_issues=[{'title':'Network drops','evidence':'4 frames dropped',
                                    'suggestion':'Check upload headroom.'}]
        headers={**self.headers,'Authorization':'Bearer '+self.state.native_key}
        r=await self.client.post('/native/poll',headers=headers,json={'outputs':[]})
        self.assertEqual(r.status,200)
        payload=await r.json()
        selected=next(row for row in payload['messages'] if row['id']=='twitch:box:one')
        self.assertEqual(selected['origin'],'Box_Beard')
        self.assertTrue(selected['shared'])
        self.assertEqual(payload['issues'][0]['title'],'Network drops')
        self.assertNotIn(self.state.native_key,str(payload))
        self.assertNotIn(self.state.browser_key,str(payload))

    async def test_native_combined_events_exclude_chat_and_diagnostics(self):
        from forgecast.server import combined_events
        self.state.chat.add(dict(id='chat',platform='twitch',kind='chat',time=10,text='private chat'))
        self.state.chat.add(dict(id='raid',platform='twitch',origin='Box_Beard',user='Raider',
                                 kind='raid',time=20,text='raid incoming'))
        self.state.doctor.incidents.append(dict(time=30,title='Network drops',evidence='2 dropped frames'))
        result=combined_events(self.state)
        self.assertTrue(any('raid incoming' in e['text'] for e in result))
        self.assertFalse(any('2 dropped frames' in e['text'] for e in result))
        self.assertFalse(any('private chat' in e['text'] for e in result))

    async def test_native_chat_send_targets_selected_connected_platform(self):
        class Sender:
            def __init__(self): self.messages=[]
            async def send(self,text): self.messages.append(text)
        self.state.demo=False
        sender=Sender()
        self.state.adapters['youtube']=sender
        headers={**self.headers,'Authorization':'Bearer '+self.state.native_key}
        request={'action':'chat_send','platform':'youtube','text':'  hello stream  '}
        r=await self.client.post('/native/action',headers=headers,json=request)
        self.assertEqual(r.status,200)
        self.assertEqual(sender.messages,['hello stream'])
        self.assertFalse(any('hello stream' in e['text'] for e in self.state.events))
        r=await self.client.post('/native/action',headers=headers,
                                 json={**request,'platform':'kick'})
        self.assertEqual(r.status,400)
        self.assertEqual(sender.messages,['hello stream'])
        self.state.adapters.pop('youtube')

    async def test_kick_reply_uses_linked_channel_and_keeps_token_private(self):
        from unittest.mock import AsyncMock
        headers={**self.headers,'Authorization':'Bearer '+self.state.native_key}
        self.state.demo=False
        self.state.config['kick']={'channel_id':'12345'}
        self.state.vault.set('kick_token','FAKE-KICK-ACCESS-TOKEN')
        send=AsyncMock(return_value={'data':{'message_id':'abc'}})
        with patch('forgecast.server.api',send):
            r=await self.client.post('/native/action',headers=headers,
                                     json={'action':'chat_send','platform':'kick','text':'  hi kick '})
        self.assertEqual(r.status,200)
        self.assertEqual(send.await_args.args[1:3],('POST','https://api.kick.com/public/v1/chat'))
        self.assertEqual(send.await_args.kwargs['json'],
                         {'type':'user','broadcaster_user_id':12345,'content':'hi kick'})
        self.assertNotIn('FAKE-KICK-ACCESS-TOKEN',await r.text())

    async def test_kick_reply_requires_linked_account(self):
        self.state.demo=False
        r=await self.client.post('/native/action',headers={**self.headers,'Authorization':'Bearer '+self.state.native_key},
                                 json={'action':'chat_send','platform':'kick','text':'hi'})
        self.assertEqual(r.status,400)
        self.assertIn('Link Kick',await r.text())

    async def test_native_destination_action_needs_auth_and_live_mode(self):
        target={'action':'save','name':'YouTube','server':'rtmps://example.com/live','key':'TEST-KEY'}
        r=await self.client.post('/native/action',headers=self.headers,json=target)
        self.assertEqual(r.status,401)
        headers={**self.headers,'Authorization':'Bearer '+self.state.native_key}
        r=await self.client.post('/native/action',headers=headers,json=target)
        self.assertEqual(r.status,400)  # demo cannot alter stream destinations
        self.state.demo=False
        r=await self.client.post('/native/action',headers=headers,json=target)
        self.assertEqual(r.status,200)
        self.assertNotIn('TEST-KEY',self.state.config_path.read_text())
        self.assertEqual(self.state.config['destinations'][0]['name'],'YouTube')

    async def test_focus_action_requires_native_auth(self):
        self.state.demo=False
        r=await self.client.post('/native/action',headers=self.headers,json={'action':'focus'})
        self.assertEqual(r.status,401)

    async def test_report_excludes_chat(self):
        r=await self.client.get('/api/report',headers=self.headers)
        text=await r.text()
        self.assertNotIn('ViewerOne',text)
        self.assertNotIn('messages',text)
        self.assertTrue((await self.client.get('/',headers={'Host':'127.0.0.1:17654'})).headers.get('Content-Security-Policy'))

    async def test_native_command_expiry(self):
        self.state.commands.append({'id':'old','created':time.time()-20,'action':'start'})
        self.state.commands.append({'id':'new','created':time.time(),'action':'stop_all'})
        r=await self.client.post('/native/poll',headers={**self.headers,'Authorization':'Bearer '+self.state.native_key},json={'outputs':[]})
        self.assertEqual([c['id'] for c in (await r.json())['commands']],['new'])

    async def test_bulk_controls_and_checkbox_are_available_to_native_dock(self):
        self.state.demo=False
        self.state.native_seen=time.time()
        self.state.config['destinations']=[{'id':'yt','name':'YouTube','server':'rtmps://example.com/live'}]
        self.state.vault.set('stream:yt','SECRET-KEY')
        headers={**self.headers,'Authorization':'Bearer '+self.state.native_key}
        r=await self.client.post('/native/action',headers=headers,json={'action':'start_all'})
        self.assertEqual(r.status,200)
        self.assertEqual(self.state.commands[-1]['action'],'start_all')
        self.assertNotIn('SECRET-KEY',await r.text())
        r=await self.client.post('/native/action',headers=headers,json={'action':'destination_enabled','id':'yt','enabled':False})
        self.assertEqual(r.status,200)
        self.assertFalse(self.state.config['destinations'][0]['enabled'])
        r=await self.client.post('/native/action',headers=headers,json={'action':'start_all'})
        self.assertEqual(r.status,400)
        r=await self.client.post('/native/action',headers=headers,json={'action':'stop_all'})
        self.assertEqual(r.status,200)

    async def test_output_failure_has_readable_error_in_dock_payload(self):
        self.state.config['destinations']=[{'id':'yt','name':'YouTube','server':'rtmps://example.com/live'}]
        headers={**self.headers,'Authorization':'Bearer '+self.state.native_key}
        r=await self.client.post('/native/poll',headers=headers,json={'outputs':[],
            'results':[{'destination_id':'yt','status':'requires_main_h264_aac_disable_enhanced_broadcasting'}]})
        result=await r.json()
        self.assertIn('H.264',result['output_errors']['yt'])
        r=await self.client.post('/native/poll',headers=headers,json={'outputs':[],
            'results':[{'destination_id':'yt','status':'start_requested_not_yet_confirmed_live'}]})
        self.assertNotIn('yt',(await r.json())['output_errors'])

    async def test_platform_icon_routes_are_local_and_allowlisted(self):
        for name in ['twitch','youtube','kick']:
            r=await self.client.get('/icons/'+name+'.svg',headers={'Host':'127.0.0.1:17654'})
            self.assertEqual(r.status,200)
            self.assertIn('<svg',await r.text())
        r=await self.client.get('/icons/unknown.svg',headers={'Host':'127.0.0.1:17654'})
        self.assertEqual(r.status,404)

    async def test_audio_settings_and_fixes_require_known_selected_sources(self):
        self.state.demo=False
        self.state.audio_snapshot={'sources':[{'uuid':'mic','name':'Private Microphone','active':True}],
                                   'track_verified':True,'stream_track':2}
        self.state.audio_seen=time.time()
        settings={'sources':[{'uuid':'mic','name':'Private Microphone','role':'microphone'}]}
        r=await self.client.post('/api/action',headers=self.headers,json={'op':'audio_settings','settings':settings})
        self.assertEqual(r.status,200)
        native={**self.headers,'Authorization':'Bearer '+self.state.native_key}
        r=await self.client.post('/native/action',headers=native,
            json={'action':'audio_fix','source_uuid':'mic','fix':'route'})
        self.assertEqual(r.status,200)
        self.assertEqual(self.state.commands[-1]['action'],'audio_fix')
        self.assertEqual(self.state.commands[-1]['source_uuid'],'mic')
        r=await self.client.post('/native/action',headers=native,
            json={'action':'audio_fix','source_uuid':'other','fix':'unmute'})
        self.assertEqual(r.status,400)
        self.state.audio_seen=0
        r=await self.client.post('/native/action',headers=native,
            json={'action':'audio_fix','source_uuid':'mic','fix':'unmute'})
        self.assertEqual(r.status,400)
        report=self.state.report()
        self.assertNotIn('Private Microphone',str(report))

    async def test_audio_preflight_reports_unknown_track_and_mute_without_blocking(self):
        from forgecast.server import audio_preflight
        self.state.audio.configure({'sources':[{'uuid':'mic','name':'Microphone','role':'microphone'}]})
        self.state.audio_snapshot={'sources':[{'uuid':'mic','name':'Microphone','active':True,'muted':True}],
                                   'track_verified':False,'stream_track':0}
        self.state.audio_seen=time.time()
        checks=audio_preflight(self.state)
        self.assertTrue(any('muted' in c['result'] for c in checks))
        self.assertTrue(any('not verified' in c['result'] for c in checks))

    async def test_unknown_action(self):
        self.state.demo=False
        r=await self.client.post('/api/action',headers=self.headers,json={'op':'execute_shell'})
        self.assertEqual(r.status,400)

    async def test_live_action_needs_confirmation(self):
        self.state.demo=False
        r=await self.client.post('/api/action',headers=self.headers,json={'op':'obs_command','command':'StartStream'})
        self.assertEqual(r.status,400)

    async def test_save_destination_does_not_expose_key(self):
        self.state.demo=False
        r=await self.client.post('/api/action',headers=self.headers,json={'op':'save_destination','id':'yt','name':'YouTube','server':'rtmps://example.com/app','key':'FAKE-KEY'})
        self.assertEqual(r.status,200)
        r=await self.client.get('/api/state',headers=self.headers)
        self.assertNotIn('FAKE-KEY',await r.text())
        self.assertNotIn('FAKE-KEY',self.state.config_path.read_text())

    async def test_platform_presets_need_only_key(self):
        self.state.demo=False
        for platform, server in [('twitch','rtmp://live.twitch.tv/app'),('youtube','rtmps://a.rtmps.youtube.com:443/live2')]:
            r=await self.client.post('/api/action',headers=self.headers,json={'op':'save_destination','platform':platform,'key':'SECRET'})
            self.assertEqual(r.status,200,await r.text())
            d=self.state.config['destinations'][-1]
            self.assertEqual(d['server'],server)
            self.assertEqual(self.state.vault.get('stream:'+d['id']),'SECRET')

    async def test_kick_auto_server_and_manual_fallback(self):
        self.state.demo=False
        self.state.vault.set('kick_token','TOKEN')
        with patch('forgecast.server.api',new=AsyncMock(return_value={'data':[{'stream':{'url':'rtmps://example.com/app'}}]})):
            r=await self.client.post('/api/action',headers=self.headers,json={'op':'save_destination','platform':'kick','key':'SECRET'})
            self.assertEqual(r.status,200,await r.text())
            self.assertEqual(self.state.config['destinations'][-1]['server'],'rtmps://example.com/app')
        self.state.vault.delete('kick_token')
        r=await self.client.post('/api/action',headers=self.headers,json={'op':'save_destination','platform':'kick','key':'SECRET'})
        self.assertEqual(r.status,400)
        self.assertIn('Advanced settings',await r.text())
        r=await self.client.post('/api/action',headers=self.headers,json={'op':'save_destination','id':self.state.config['destinations'][-1]['id'],'platform':'kick','server':'rtmps://example.com/app','key':'SECRET'})
        self.assertEqual(r.status,200)

    async def test_custom_still_requires_server_and_replacement_keeps_key(self):
        self.state.demo=False
        r=await self.client.post('/api/action',headers=self.headers,json={'op':'save_destination','platform':'custom','key':'SECRET'})
        self.assertEqual(r.status,400)
        for key in ['SECRET','']:
            r=await self.client.post('/api/action',headers=self.headers,json={'op':'save_destination','platform':'youtube','id':'yt','key':key})
            self.assertEqual(r.status,200,await r.text())
        self.assertEqual(self.state.vault.get('stream:yt'),'SECRET')

    async def test_audio_alert_tests_work_offline_and_report_submission_only(self):
        self.state.demo=False
        with patch('forgecast.server.notify_windows',new=AsyncMock(return_value=True)), patch('forgecast.server.play_warning_sound',new=AsyncMock(return_value=False)):
            r=await self.client.post('/api/action',headers=self.headers,json={'op':'audio_alert_test','channel':'notification'})
            self.assertTrue((await r.json())['submitted'])
            r=await self.client.post('/api/action',headers=self.headers,json={'op':'audio_alert_test','channel':'sound'})
            self.assertFalse((await r.json())['submitted'])
        r=await self.client.post('/api/action',headers=self.headers,json={'op':'audio_alert_test','channel':'invalid'})
        self.assertEqual(r.status,400)

    async def test_custom_sound_upload_is_validated_local_and_resettable(self):
        import base64
        from forgecast.sound import default_chirp
        self.state.demo=False
        wav=default_chirp()
        r=await self.client.post('/api/action',headers=self.headers,json={'op':'audio_sound_file','wav':base64.b64encode(wav).decode()})
        self.assertEqual(r.status,200)
        self.assertEqual(self.state.audio_sound_path.read_bytes(),wav)
        r=await self.client.post('/api/action',headers=self.headers,json={'op':'audio_sound_file','wav':'not valid'})
        self.assertEqual(r.status,400)
        self.assertEqual(self.state.audio_sound_path.read_bytes(),wav)
        r=await self.client.post('/api/action',headers=self.headers,json={'op':'audio_sound_file'})
        self.assertEqual(r.status,200)
        self.assertFalse(self.state.audio_sound_path.exists())

    async def test_native_platform_save_uses_same_presets(self):
        self.state.demo=False
        headers={**self.headers,'Authorization':'Bearer '+self.state.native_key}
        r=await self.client.post('/native/action',headers=headers,json={'action':'save','platform':'youtube','key':'KEY'})
        self.assertEqual(r.status,200,await r.text())
        self.assertEqual(self.state.config['destinations'][-1]['server'],'rtmps://a.rtmps.youtube.com:443/live2')
        r=await self.client.post('/native/action',headers=headers,json={'action':'save','platform':'custom','key':'KEY','server':'rtmps://example.com/app','name':'Custom'})
        self.assertEqual(r.status,200,await r.text())

    async def test_hub_requires_https(self):
        self.state.demo=False
        r=await self.client.post('/api/action',headers=self.headers,json={'op':'hub_save','url':'http://example.com','token':'fake'})
        self.assertEqual(r.status,400)

    async def test_saved_obs_connection_restores_on_poll(self):
        from forgecast.server import poll
        self.state.config['obs_port']=4455
        self.state.obs.connected=False
        async def connect(port,password):
            self.assertEqual(port,4455)
            self.state.obs.connected=True
        self.state.obs.connect=AsyncMock(side_effect=connect)
        self.state.obs.request=AsyncMock(side_effect=[{}, {'outputActive':False}, {'currentProgramSceneName':'Test'}, {'obsVersion':'33.0.0'}])
        with patch('forgecast.server.asyncio.sleep',AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError): await poll(self.state)
        self.state.obs.connect.assert_awaited_once()
        self.assertEqual(self.state.scene,'Test')
        self.assertEqual(self.state.obs.obs_version,'33.0.0')

    async def test_saved_obs_connection_failure_keeps_monitor_running(self):
        from forgecast.server import poll
        self.state.config['obs_port']=4455
        self.state.obs.connected=False
        self.state.obs.connect=AsyncMock(side_effect=ConnectionError('offline'))
        with patch('forgecast.server.asyncio.sleep',AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError): await poll(self.state)
        self.assertEqual(self.state.current_issues,[])
        self.assertEqual(self.state.stats_seen,0)
        self.assertFalse(self.state.obs.connected)
        self.assertEqual(len(self.state.commands),0)

    async def test_saved_obs_password_only_in_browser_setup_endpoint(self):
        self.state.vault.set('obs_password','SAVED-OBS-SECRET')
        self.state.config['obs_port']=4456
        response=await self.client.get('/api/obs-connection',headers=self.headers)
        self.assertEqual(response.status,200)
        self.assertEqual(await response.json(),{'password':'SAVED-OBS-SECRET','port':4456})
        self.assertEqual(response.headers['Cache-Control'],'no-store')
        for path in ('/api/state','/api/report','/api/report-text'):
            response=await self.client.get(path,headers=self.headers)
            self.assertNotIn('SAVED-OBS-SECRET',await response.text())
        for headers in ({'Host':'127.0.0.1:17654'},{**self.headers,'Authorization':'Bearer '+self.state.native_key}):
            response=await self.client.get('/api/obs-connection',headers=headers)
            self.assertEqual(response.status,401)

    async def test_reconnect_reuses_saved_obs_password(self):
        self.state.demo=False
        self.state.vault.set('obs_password','KEEP-OBS-SECRET')
        self.state.obs.connect=AsyncMock()
        response=await self.client.post('/api/action',headers=self.headers,json={'op':'obs_connect','port':4455,'password':''})
        self.assertEqual(response.status,200)
        self.state.obs.connect.assert_awaited_once_with(4455,'KEEP-OBS-SECRET')
        self.assertEqual(self.state.vault.get('obs_password'),'KEEP-OBS-SECRET')
        self.state.demo=True

