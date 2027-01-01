import argparse
import base64
import binascii
import asyncio
from collections import deque, OrderedDict
import contextlib
import json
import hashlib
import logging
import os
from pathlib import Path
import secrets
import socket
import time
import uuid
import webbrowser
from urllib.parse import urlparse
from aiohttp import ClientSession, ClientTimeout, ClientError, web
from .core import ChatStore, Doctor, validate_destination, kick_message, username_color
from .storage import Vault, atomic_json, data_directory
from .obs import ObsClient
from .chat import Twitch, YouTube, ApiError, api
from .audio import AudioGuard, validate_settings, notify_windows, play_warning_sound
from .history import StreamHistory
from .output_health import OutputMonitor
from .sound import read_pcm, MAX_BYTES
from .updates import Updates
from .suite import EVENT_KINDS, DEFAULT_EVENTS, connection_help, normalize_events, session_summaries, audience_counts
from .help import ARTICLES, LINKS
from .operations import SUITE_ACTIONS, suite_action, chat_capabilities, refresh_origin_avatars, overlay_page, overlay_script, overlay_style, overlay_feed, overlay_link
from .extra_chat import connect_extra, restore_extra
from .meta_chat import MetaChat
from .vertical import VerticalStudio, settings as vertical_settings, catalog as vertical_catalog, preview as vertical_preview
from .entitlements import accept_entitlements, overlay_access
from .overlay_studio import ACTIONS as STUDIO_ACTIONS, studio_action, studio_asset, studio_feed, designs
from .platforms import PLATFORMS, CATALOG, require_picture_support
from .recording import RecordingStudio, settings as recording_settings, catalog as recording_catalog, preview as recording_preview
from .activity_status import activity_connection
from .pc_health import PCMonitor, StreamOptimizer
from .windows_tuning import options as optimizer_options, open_settings
from . import __version__

PORT = 17654
WEB = Path(__file__).resolve().parent.parent/'web'


from .productivity import AudioTest, ACTIONS as PRODUCTIVITY_ACTIONS, productivity_action, export_backup


class State:
    def __init__(self, directory, demo=False):
        self.directory, self.demo = Path(directory), demo
        self.directory.mkdir(parents=True, exist_ok=True)
        self.config_path = self.directory/'config.json'
        self.config = json.loads(self.config_path.read_text()) if self.config_path.exists() else {'destinations':[]}
        self.vault = Vault(self.directory, memory=demo)
        self.browser_key = secrets.token_urlsafe(32)
        self.native_key = secrets.token_urlsafe(32)
        self.chat, self.doctor = ChatStore(), Doctor(self.config.get("doctor_sensitivity", "balanced"))
        self.statuses = {
            'twitch':'not connected',
            'youtube':'not connected',
            'kick':'not connected',
            'facebook':'Not checked. Connect in Hub, then sync linked accounts (receive-only).',
            'instagram':'Not checked. Connect in Hub, then sync linked accounts (receive-only).',
            'rumble':'Not connected. Add your private API URL in Connections (receive-only).',
            'tiktok':'Not connected. Add your LIVE username in Connections (experimental, receive-only).',
        }
        self.adapters = {}
        self.events = deque(maxlen=100)
        self.commands = deque(maxlen=30)
        self.native_seen = 0
        self.native_features = set()
        self.native_outputs = []
        self.native_canvas = {}
        self.output_errors = {}
        self.stats = {}
        self.stats_seen = 0
        self.current_issues = []
        self.pc_monitor = PCMonitor()
        self.pc_issues = []
        self.optimizer = StreamOptimizer(self.directory, demo)
        self.scene = 'OBS disconnected'
        self.hub_connection = 'not_paired'
        self.session = self.obs = None
        self.audio_test = AudioTest(self)
        self.feedback_preview = None
        self.hub_events = []
        self.meta_chat = MetaChat(self)
        self.vertical = VerticalStudio(self)
        self.recording = RecordingStudio(self)
        self.kick_after = 0
        self.lock = asyncio.Lock()
        self.optimizer_lock = asyncio.Lock()
        self.status_details = {}
        self.hub_sync_lock = asyncio.Lock()
        self.media = OrderedDict()
        self.media_cache = OrderedDict()
        self.paused_platforms = set(self.config.get('paused_platforms', []))
        self.kick_verified = False
        self.kick_received = 0
        self.kick_delivery = 'unknown'
        self.kick_relay_issue = ''
        self.youtube_discovery_retry_at = 0
        self.audio = AudioGuard(self.directory, self.config.get("audio_guard"), demo)
        self.audio_sound_path = self.directory / "audio-warning.wav"
        self.audio_snapshot = None
        self.audio_seen = 0
        self.audio_notice_queue = asyncio.Queue(maxsize=20)
        self.history = StreamHistory(self.directory, demo, self.doctor.sensitivity)
        self.main_output = None
        self.output_monitor = OutputMonitor()
        self.doctor_notice_queue = asyncio.Queue(maxsize=20)
        self.audio_history_cursor = self.audio.history[-1] if self.audio.history else None
        self.updates = Updates(self)
        self.youtube_broadcasts = []
        self.hub_schedule_status = 'Not loaded'
        self.origin_avatars = {}
        self.overlay_key = self.vault.get('overlay_key') or secrets.token_urlsafe(32)
        self.vault.set('overlay_key', self.overlay_key)
        self.highlight_ids = deque(maxlen=20)
        self.session_count_start = time.time()
        self.last_count_save = 0
        self.session_counts = {}
        self.chat.on_add = self.count_message
        self.event_ack = set()
        self.audience_history = deque(maxlen=500)
        self.chat.event_messages=self.audience_history
        self.observed_destinations=()
        self.audience_path = self.directory/'audience-events.json'
        try:
            history = json.loads(self.audience_path.read_text())
            self.audience_history.extend(r for r in history if isinstance(r,dict) and r.get('kind') in EVENT_KINDS and r.get('id'))
            self.event_ack = {r['id'] for r in self.audience_history if r.get('acknowledged')}
        except (OSError,ValueError,TypeError): pass
        self.checkpoint_path = self.directory/'chat-seen.json'
        try:
            saved = json.loads(self.checkpoint_path.read_text())
            self.chat.persistent_seen = set(saved.get('hashes', [])[-10000:])
            self.kick_after = int(saved.get('kick_after', 0))
            self.checkpoint_channel = saved.get('kick_channel', '')
        except (OSError, ValueError, TypeError): self.checkpoint_channel = ''

    def count_message(self, row):
        if row.get('kind') in EVENT_KINDS: self.audience_history.append(row)
        if not self.history.session or row.get('simulated'): return
        uid = self.history.session['id']
        counts = self.session_counts.setdefault(uid, {'chat_messages':{}, 'audience_events':{}})
        group = 'chat_messages' if row.get('kind', 'chat') == 'chat' else 'audience_events'
        key = row['platform'] if group == 'chat_messages' else row.get('kind', 'event')
        counts[group][key] = counts[group].get(key, 0)+1

    def checkpoint(self):
        if self.demo: return
        hashes = list(self.chat.persistent_seen) + [hashlib.sha256(uid.encode()).hexdigest() for uid in self.chat.seen]
        try:
            atomic_json(self.audience_path,[dict(r, acknowledged=r['id'] in self.event_ack) for r in self.audience_history if not r.get('simulated')])
            atomic_json(self.checkpoint_path, {'hashes':list(dict.fromkeys(hashes))[-10000:], 'kick_after':self.kick_after,
                        'kick_channel':self.config.get('kick', {}).get('channel_id', '')})
        except OSError:
            if not self.events or self.events[-1]['text']!='Local chat checkpoints could not be saved; monitoring continues.':
                self.event('Local chat checkpoints could not be saved; monitoring continues.')

    def coordination(self):
        return {'events':normalize_events(self.hub_events, self.config.get('hub_url', '')),
                'selected_id':self.config.get('selected_event_id', ''), 'status':self.hub_schedule_status}


    def status(self, platform, message):
        if self.statuses.get(platform) != message:
            self.event(platform.title()+': '+message)
        self.statuses[platform] = message
        previous = self.status_details.get(platform, {})
        self.status_details[platform] = dict(message=message, updated_at=time.time(),
            last_message_at=previous.get('last_message_at'), channel=previous.get('channel', ''),
            state='connected' if message == 'connected' else
                  'waiting' if any(x in message.lower() for x in ('waiting', 'broadcast ended', 'connecting', 'ready')) else
                  'offline' if message in ('not connected', 'disconnected') else 'attention')

    def event(self, text):
        self.events.append(dict(time=time.time(), text=text))

    def media_url(self, url):
        try:
            parsed = urlparse(url)
            port = parsed.port
        except ValueError:
            return ''
        allowed = {'static-cdn.jtvnw.net', 'files.kick.com', 'yt3.ggpht.com',
                   'yt3.googleusercontent.com', 'lh3.googleusercontent.com'}
        if parsed.scheme != 'https' or parsed.hostname not in allowed or port not in (None, 443) or parsed.username or parsed.password:
            return ''
        key = hashlib.sha256(url.encode()).hexdigest()
        self.media[key] = url
        self.media.move_to_end(key)
        while len(self.media) > 500: self.media.popitem(last=False)
        return '/media/'+key

    def chat_view(self):
        rows = []
        for original in list(self.chat.messages)[-500:]:
            row = dict(original)
            row.setdefault('color', username_color(row.get('platform', ''), str(row.get('user_id') or row.get('user', ''))))
            if row.get('avatar'): row['avatar'] = self.media_url(row['avatar'])
            row['origin_avatar'] = self.media_url(self.origin_avatars.get(row['platform']+':'+str(row.get('origin_id', '')), ''))
            row['fragments'] = [dict(text=f.get('text', ''), image=self.media_url(f['image']) if f.get('image') else '')
                                for f in row.get('fragments', [{'text':row.get('text', '')}])]
            detail = self.status_details.get(row.get('platform'))
            if detail:
                detail['last_message_at'] = max(detail.get('last_message_at') or 0, row.get('time', 0))
            rows.append(row)
        return rows

    def save(self):
        atomic_json(self.config_path, self.config)

    def obs_event(self, data):
        self.audio_test.event(data)
        kind = data['eventType']
        if kind == 'CurrentProgramSceneChanged':
            self.scene = data['eventData']['sceneName']
            self.event('Scene changed: '+self.scene+' (correlation, not proof of a performance cause).')
        elif kind in ('StreamStateChanged', 'RecordStateChanged'):
            self.event(kind+': '+str(data['eventData'].get('outputState', 'changed')))

    def report(self):
        # Deliberately excludes chats, stream URLs, credentials and source/window names.
        return dict(schema_version=1, app='FDGCast', version=__version__, demo=self.demo,
                    generated_at=time.time(), stream_history=self.history.report(), audio_guard=self.audio.summary(), incidents=list(self.doctor.incidents),
                    samples=list(self.doctor.samples), pc_health={k:v for k,v in self.pc_monitor.current.items() if k!='processes'}, limitations=[
                        'Counter-based classification, not a proven root cause.',
                        'No unique-audience estimate; no GPU process attribution, temperatures, VRAM or internet-capacity measurement.',
                        'Output names are user-provided; review before sharing.'])

    def public(self):
        return dict(overlay_access=overlay_access(self), overlay_designs=designs(self), audio_test=self.audio_test.public(), demo=self.demo, updates=self.updates.public(), stats_connected=self.demo or time.time()-self.stats_seen<8, obs_connected=bool(self.obs and self.obs.connected), obs_connection_error=getattr(self.obs, 'last_error', ''),
                    native_connected=time.time()-self.native_seen < 5,
                    vertical_canvas={**self.native_canvas, 'available':'vertical_canvas_v1' in self.native_features} if time.time()-self.native_seen < 5 else {},
                    main_output=self.main_output if time.time()-self.native_seen < 5 else None,
                    recording_studio=self.recording.public(), stats=self.stats, issues=self.current_issues, pc_health=self.pc_monitor.current, pc_issues=self.pc_issues, optimizer={**self.optimizer.public(), 'options':self.config.get('optimizer_options',optimizer_options())}, scene=self.scene,
                    audio_sound_custom=self.audio_sound_path.exists(), audio_guard=self.audio.current, audio_settings=self.audio.settings, audio_history=list(self.audio.history),
                    stream_history=self.history.public(), doctor_notifications=self.config.get("doctor_notifications", True), doctor_sound=self.config.get("doctor_sound",False), doctor_sensitivity=self.doctor.sensitivity,
                    output_errors=self.output_errors,
                    outputs=self.native_outputs if time.time()-self.native_seen < 5 else [],
                    destination_platforms=PLATFORMS, destinations=self.config.get('destinations', []), statuses=self.statuses,
                    status_details=self.status_details, activity_connection=activity_connection(self.statuses, self.paused_platforms, self.config), combined_events=combined_events(self),
                    messages=self.chat_view(), events=list(self.events), incidents=list(self.doctor.incidents),
                    version=__version__, hub_events=self.coordination()['events'], coordination=self.coordination(),
                    connection_help={k:connection_help(k,v,self.config.get('hub_url','')) for k,v in self.statuses.items()},
                    youtube_broadcasts=self.youtube_broadcasts, youtube_selected=self.config.get('youtube_broadcast_id',''),
                    recording_expected=self.config.get('recording_expected',False), event_settings=self.config.get('event_kinds', DEFAULT_EVENTS), output_presets=self.config.get('output_presets', {}),
                    summaries=session_summaries(self), help_articles=[{'id':i,'title':title,'body':body} for i,title,body in ARTICLES],
                    help_links=[{'title':title,'url':url} for title,url in LINKS], overlay_enabled=self.config.get('overlay_enabled',False),
                    overlay_mode=self.config.get('overlay_mode','selected'), overlay_theme=self.config.get('overlay_theme','dark'), overlay_font=self.config.get('overlay_font',22), overlay_spacing=self.config.get('overlay_spacing','comfortable'), overlay_seconds=self.config.get('overlay_seconds',30), merge_events=self.config.get('merge_events',False),
                    secret_persistence='Windows DPAPI' if not self.vault.memory else 'Session memory only',
                    hub_connection=self.hub_connection, hub_paired=bool(self.vault.get('hub_token')),
                    hub_url=self.config.get('hub_url', ''), obs_port=self.config.get('obs_port', 4455))


def combined_events(s):
    """Bounded activity available from connected accounts and local OBS telemetry."""
    audience_kinds = set(s.config.get('event_kinds', DEFAULT_EVENTS)) & EVENT_KINDS
    rows = [dict(time=m.get('time', 0), platform=m['platform'], source=m['platform'].upper()+' · '+m.get('origin', ''),
                 text=(m.get('user', '')+' · '+m.get('text', '')).strip(' ·'), kind=m.get('kind'), id=m['id'], simulated=bool(m.get('simulated')), acknowledged=m['id'] in s.event_ack)
            for m in {r['id']:r for r in list(s.audience_history)+list(s.chat.messages)}.values() if (m.get('platform') in {'twitch','tiktok'} or (m.get('platform') == 'youtube' and m.get('kind') in {'membership','superchat','supersticker'})) and m.get('kind') in audience_kinds and not m.get('deleted')]
    rows.sort(key=lambda row: row['time'], reverse=True)
    return rows[:80]


OUTPUT_ERRORS = {
    'start_main_obs_stream_first':'Start your main OBS stream first.',
    'main_output_unavailable':'OBS main output is unavailable.',
    'duplicate_ingest':'This broadcast connection is already used by OBS. Another format needs a separate broadcast connection/key.',
    'main_picture_temporarily_disabled':'Main stream routing is temporarily disabled in 1.0.1. OBS controls the main picture. Use an added destination for Vertical Studio.',
    'main_picture_setup_failed':'Main stream picture setup failed. Check the main stream card and OBS encoder settings.',
    'main_picture_unsupported':'Vertical main stream needs RTMP/RTMPS. Turn off Enhanced Broadcasting / multitrack video in OBS.',
    'requires_main_h264_aac_disable_enhanced_broadcasting':'Use H.264 video and AAC audio on the main stream; disable Enhanced Broadcasting.',
    'service_create_failed':'OBS could not create this destination service.',
    'output_create_failed':'OBS could not create this stream output.',
    'start_failed_check_obs':'This destination could not start. Check its server/key and OBS log.',
    'start_timeout_stopped':'This destination did not start within 30 seconds and was stopped.',
    'main_start_timeout':'OBS main stream did not go live within 60 seconds. Check OBS settings and its log.',
    'invalid_destination':'This destination has invalid settings.',
    'destination_limit':'The maximum number of destinations has been reached.',
    'main_encoders_unavailable':'OBS has not exposed its main video/audio encoders yet. Check that the main output is sending data, then retry.',
    'rtmp_compatible_encoder_failed':'FDGCast could not create compatible H.264/AAC encoding for this destination. Check available encoder resources in OBS.',
    'vertical_canvas_busy':'Stop streaming, recording and other video outputs before changing the Twitch canvas.',
    'vertical_canvas_selected':'Set Additional Canvas to None in OBS Settings → Stream before disabling it.',
    'vertical_canvas_setup_failed':'OBS could not prepare the FDGCast canvas. Stop video outputs and retry; check the OBS log if it persists.',
    'vertical_platform_unsupported':'This platform is not enabled for direct vertical output. Twitch dual format needs Enhanced Broadcasting and an Additional Canvas; use OBS picture here.',
    'vertical_setup_failed':'Vertical video could not be created. Stop this destination, check OBS encoder resources, then retry. The main stream is unchanged.',
    'invalid_picture_format':'Choose Same as OBS or a supported vertical picture format, then save the destination again.',
}


def set_destination_enabled(s, data):
    dest = next((d for d in s.config.get('destinations', []) if d['id'] == data.get('id')), None)
    if not dest: raise ValueError('Destination not found.')
    if not isinstance(data.get('enabled'), bool): raise ValueError('Enabled must be true or false.')
    dest['enabled'] = data['enabled']
    s.save()


def queue_outputs(s, command, dest_id=None):
    if time.time()-s.native_seen > 5: raise ValueError('OBS native module is disconnected.')
    if command not in ('start', 'stop', 'start_all', 'stop_all'): raise ValueError('Unsupported native command.')
    cmd = dict(id=uuid.uuid4().hex, action=command, created=time.time())
    if command == 'start_all':
        selected = [d for d in s.config.get('destinations', []) if d.get('enabled', True)]
        if not selected: raise ValueError('Enable at least one destination before Start All.')
        cmd['destinations'] = [dict(d, key=s.vault.get('stream:'+d['id'])) for d in selected]
        if any(not d['key'] for d in cmd['destinations']): raise ValueError('A selected destination has no saved stream key.')
    elif command in ('start', 'stop'):
        dest = next((d for d in s.config.get('destinations', []) if d['id'] == dest_id), None)
        if not dest: raise ValueError('Destination not found.')
        cmd['destination'] = dict(dest, key=s.vault.get('stream:'+dest['id']))
    if len(s.commands) >= 30: raise ValueError('Command queue is full.')
    starting = cmd.get('destinations', []) if command == 'start_all' else [cmd['destination']] if command == 'start' else []
    for destination in starting: require_picture_support(destination)
    if any(d.get('picture', 'main') != 'main' for d in starting) and 'portrait_v1' not in s.native_features:
        raise ValueError('The OBS module does not support vertical video yet. Close OBS and Companion, install the matching FDGCast update, then reopen OBS.')
    if any(d.get('picture') == 'vertical_studio' for d in starting) and 'vertical_studio_v1' not in s.native_features:
        raise ValueError('Install the matching FDGCast update and restart OBS to use Vertical Studio layouts.')
    cropped=any(r.get('crop',{}) not in ({},{'x':0,'y':0,'width':1,'height':1}) for l in vertical_settings(s)['layouts'].values() for r in l.get('regions',[]))
    if any(d.get('picture')=='vertical_studio' for d in starting) and cropped and 'vertical_crop_v1' not in s.native_features:
        raise ValueError('Install the matching FDGCast update and restart OBS to use horizontal-scene crops.')
    s.commands.append(cmd)
    ids = [d['id'] for d in s.config.get('destinations', [])] if command.endswith('_all') else [dest_id]
    s.history.command(command, ids)
    s.event('Stream command queued: '+command+'. Waiting for OBS acknowledgement.')


async def audio_action(s, data):
    op = data.get('op') or data.get('action')
    if op == 'audio_settings':
        settings = validate_settings({**s.audio.settings, **data.get('settings', {})})
        # UUIDs are stable OBS identities. Allow a saved missing source to remain selected
        # so Audio Guard can report it instead of silently dropping the expectation.
        known = {row['uuid'] for row in (s.audio_snapshot or {}).get('sources', [])}
        previous = {row['uuid'] for row in s.audio.settings['sources']}
        if any(row['uuid'] not in known | previous for row in settings['sources']):
            raise ValueError('Choose audio sources that OBS has reported. Connect the native plugin first.')
        s.audio.configure(settings); s.config['audio_guard'] = settings; s.save()
    elif op == 'audio_snooze': s.audio.acknowledge(snooze=True)
    elif op == 'audio_ack': s.audio.acknowledge()
    elif op == 'audio_fix':
        uid, fix = data.get('source_uuid'), data.get('fix')
        if time.time()-s.audio_seen > 5: raise ValueError('Current OBS audio telemetry is unavailable.')
        if uid not in {row['uuid'] for row in s.audio.settings['sources']} or fix not in ('unmute','route'):
            raise ValueError('Choose a selected Audio Guard source and supported fix.')
        if fix == 'route' and not (s.audio_snapshot or {}).get('track_verified'):
            raise ValueError('OBS has not reported the actual stream track yet. Start OBS streaming, then check routing.')
        if len(s.commands) >= 30: raise ValueError('Command queue is full.')
        s.commands.append(dict(id=uuid.uuid4().hex, action='audio_fix', source_uuid=uid, fix=fix, created=time.time()))
        s.audio.record('fix_requested', fix=fix, source_uuid=uid)
    else: raise ValueError('Unsupported Audio Guard action.')


def audio_preflight(s):
    fresh = time.time()-s.audio_seen < 5
    if not s.audio.settings['enabled']: return [{'label':'Audio Guard','result':'Disabled in settings.'}]
    if not s.audio.settings['sources']: return [{'label':'Audio Guard','result':'Choose your microphone in Audio Guard settings.'}]
    if not fresh: return [{'label':'Audio Guard','result':'Native audio telemetry unavailable; audio cannot be verified.'}]
    rows = s.audio.evaluate(s.audio_snapshot, time.monotonic())
    checks = [{'label':row['source_name'],'result':row['title']+' '+row['evidence'],
               'fix':row.get('action') if row.get('action')!='route' or s.audio_snapshot.get('track_verified') else None,
               'source_uuid':row['source_uuid']} for row in rows]
    checks.append({'label':'Stream audio track','result':
        'OBS stream encoder uses Track '+str(s.audio_snapshot['stream_track'])+'. Source routing checked; viewer playback is not verified.'
        if s.audio_snapshot.get('track_verified') else 'Actual stream track not available yet; routing is not verified.'})
    if not rows: checks.append({'label':'Selected audio sources','result':'No mute/routing issue found. Meter activity does not prove what viewers hear.'})
    return checks


def preflight(s):
    native_fresh = time.time()-s.native_seen < 5
    checks = [{'label':'OBS plugin','result':'Connected' if native_fresh else 'Offline — open OBS with FDGCast installed.'},
              {'label':'OBS statistics','result':'Connected' if s.obs and s.obs.connected else 'Connect OBS WebSocket for frame and encoder statistics.'}]
    checks += audio_preflight(s)
    for dest in s.config.get('destinations', []):
        if not dest.get('enabled', True): continue
        output = next((o for o in s.native_outputs if o.get('id')==dest['id']), {}) if native_fresh else {}
        result = 'Live in OBS; viewer playback not verified.' if output.get('active') else 'Saved ingest/key; actual platform delivery not verified.' if s.vault.get('stream:'+dest['id']) else 'Missing stream key — open Destinations.'
        if output.get('reconnecting'): result='Reconnecting — check Stream Doctor.'
        if s.output_errors.get(dest['id']): result=s.output_errors[dest['id']]
        checks.append({'label':dest['name'],'result':result})
        if dest.get('picture', 'main') != 'main':
            checks.append({'label':dest['name']+' picture', 'result':
                'Vertical 720 × 1280 at 4500 kbps; '+('saved per-scene Vertical Studio layout.' if dest['picture']=='vertical_studio' else 'sides are cropped.' if dest['picture']=='vertical_fill' else 'whole picture with black space.')+
                ' Uses an additional video encoder; check framing and viewer playback on the platform.', 'help_tab':'outputs'})
    for platform, status in s.statuses.items():
        checks.append({'label':platform.title()+' chat','result':status})
    if not s.config.get('destinations'): checks.append({'label':'Multistream destinations','result':'None saved — add destinations before Start All.'})
    checks.append({'label':'Encoder','result':'Active H.264/AAC encoder compatibility is checked when secondary outputs start; not verified offline.'})
    checks.append({'label':'Viewer picture / available upload','result':'Not measured. Check preview, platform dashboards and upload headroom.'})
    checks.append({'label':'Companion', 'result':'Running locally; OBS docks '+('connected' if native_fresh else 'not connected'), 'help_tab':'setup'})
    studio_recording=native_fresh and any(r.get('state')=='recording' and r.get('active') for r in s.recording.telemetry.get('files',[]))
    obs_recording=native_fresh and (s.audio_snapshot or {}).get('recording_active')
    if not s.config.get('recording_expected'):recording_check='Recording is optional; expectation is off.'
    elif studio_recording:recording_check='Recording Studio is recording. Check its file status before closing OBS.'
    elif obs_recording:recording_check='OBS recording is active.'
    elif native_fresh and (s.audio_snapshot or 'recording_studio_v1' in s.native_features):recording_check='Recording expected but not active — start a Recording Studio file or OBS recording.'
    else:recording_check='Recording expectation enabled; status unavailable.'
    checks.append({'label':'Recording', 'result':recording_check, 'help_tab':'recording'})
    checks.append({'label':'Recording storage', 'result':str(round(s.stats['availableDiskSpace']))+' MB reported by OBS; check your recording path.' if (s.demo or time.time()-s.stats_seen<8) and isinstance(s.stats.get('availableDiskSpace'), (int,float)) else 'Not reported by OBS; check free space at the recording location.', 'help_tab':'help'})
    selected = next((e for e in s.coordination()['events'] if e['id'] == s.config.get('selected_event_id')), None)
    checks.append({'label':'Hub event', 'result':selected['title']+' · '+selected['starts_at'] if selected else 'No event selected. This is optional.', 'help_tab':'hub'})
    for check in checks:
        check.setdefault('help_tab', 'doctor' if check.get('source_uuid') else 'setup' if 'chat' in check['label'].lower() or 'OBS' in check['label'] else 'outputs')
    return checks


async def report_text(request):
    s = request.app['state']
    text = s.history.text_report()+'\nAudio Guard warnings: '+json.dumps(s.audio.summary()['warnings'])
    return web.json_response({'text':text})


async def poll_history(s):
    while True:
        fresh=time.time()-s.native_seen<5 and s.audio_snapshot is not None
        live=bool(s.audio_snapshot.get('stream_active')) if fresh else None
        outputs=([s.main_output] if s.main_output else [])+s.native_outputs if fresh else []
        previous_session = s.history.session
        notices=s.history.sample(live,outputs)
        observed=tuple(sorted(str(o['id']) for o in outputs if o.get('active'))) if live else ()
        if s.history.session and (not previous_session or observed != s.observed_destinations): s.history.record('destination_observed',destinations=list(observed))
        s.observed_destinations=observed
        count_session = s.history.session or previous_session
        if count_session and (time.time()-s.last_count_save > 30 or (previous_session and not s.history.session)):
            counts = s.session_counts.get(count_session['id'], {'chat_messages':{},'audience_events':{}})
            s.history.record('audience_counts', session_id=count_session['id'], **counts,
                audio_warnings=sum(1 for r in s.audio.history if r.get('time',0)>=count_session['started_at'] and r['kind']=='warning'))
            s.last_count_save = time.time()
            s.checkpoint()
        for notice in notices:
            notice['created']=time.time()
            if not s.doctor_notice_queue.full(): s.doctor_notice_queue.put_nowait(notice)
        # Audio journal objects are immutable after insertion; mirror new records once.
        rows=list(s.audio.history)
        new=[]
        if s.audio_history_cursor is not None:
            found=next((i for i,row in enumerate(rows) if row is s.audio_history_cursor),None)
            new=rows[found+1:] if found is not None else rows
        elif s.history.session: new=rows
        for row in new:
            if row['kind'] in ('warning','recovered','paused','notification_submitted','fix_requested','fix_result'):
                s.history.record('audio_'+row['kind'],code=row.get('code'),title=row.get('title','Audio Guard '+row['kind'].replace('_',' ')),duration=row.get('duration'))
        if rows: s.audio_history_cursor=rows[-1]
        await asyncio.sleep(1)


async def doctor_notifications(s):
    while True:
        notice=await s.doctor_notice_queue.get()
        if (not s.config.get('doctor_notifications',True) and not s.config.get('doctor_sound',False)) or time.time()-notice['created']>15 or not s.history.session: continue
        if notice.get('telemetry_lost') and s.history.last_sample is not None: continue
        if notice.get('frame_code') and notice['frame_code'] not in s.history.frame_conditions: continue
        ids=notice.get('destination_ids') or ([notice['destination_id']] if notice.get('destination_id') else [])
        if ids and not notice.get('recovery') and not any(uid in s.history.conditions for uid in ids): continue
        if notice.get('recovery') and notice.get('destination_id') in s.history.conditions: continue
        # The notifier never sends stream keys, chat, source captures or raw API errors.
        try:
            if s.config.get('doctor_sound',False): await play_warning_sound(s.audio_sound_path,s.audio.settings['sound_volume'])
            submitted=await notify_windows(notice) if s.config.get('doctor_notifications',True) else False
            s.history.record('notification_submitted' if submitted else 'notification_unavailable',title='Stream Doctor notification')
        except Exception as exc:
            s.history.record('notification_failed',title='Stream Doctor notification failed.',error_type=type(exc).__name__)


async def poll_audio(s):
    while True:
        fresh = time.time()-s.audio_seen < 5
        snapshot = s.audio_snapshot if fresh else None
        notices = s.audio.sample(snapshot, bool(snapshot and snapshot.get('stream_active')),
                                 (snapshot or {}).get('scene', s.scene))
        for notice in notices:
            if not s.audio_notice_queue.full(): s.audio_notice_queue.put_nowait(notice)
        await asyncio.sleep(1)


async def audio_notifications(s):
    while True:
        notice = await s.audio_notice_queue.get()
        # Do not deliver a stale warning after recovery, stop, scene pause or acknowledgement.
        issue = next((i for i in s.audio.current['issues'] if i['key'] == notice['key']), None)
        if (not issue or notice['key'] in s.audio.acknowledged or time.monotonic() < s.audio.snoozed_until
            or not s.audio.settings['enabled'] or not s.audio_snapshot or not s.audio_snapshot.get('stream_active')
            or s.audio.is_quiet_scene(s.audio_snapshot.get('scene', '')) or time.time()-s.audio_seen>5):
            continue
        try:
            if notice.get('sound'):
                played = await play_warning_sound(s.audio_sound_path, s.audio.settings['sound_volume'])
                s.audio.record('sound_playback_requested' if played else 'sound_unavailable', code=notice['code'])
            if notice.get('toast', True) and s.audio.settings['notifications']:
                submitted = await notify_windows({**notice, 'sound':False})
                s.audio.record('notification_submitted' if submitted else 'notification_unavailable', code=notice['code'])
        except Exception as exc:
            s.audio.record('notification_failed', error_type=type(exc).__name__)


async def send_chat(s, platform, text, reply_id=None):
    message = str(text).strip()
    if platform not in ('twitch', 'youtube', 'kick') or not message or len(message) > 200:
        raise ValueError('Choose a connected channel and enter 1–200 characters.')
    if platform == 'kick':
        token = s.vault.get('kick_token')
        channel = s.config.get('kick', {}).get('channel_id')
        if not token or not channel:
            raise ValueError('Link Kick in the Hub, then Sync linked accounts in FDGCast.')
        await api(s.session, 'POST', 'https://api.kick.com/public/v1/chat',
                  headers={'Authorization':'Bearer '+token},
                  json={'type':'user', 'broadcaster_user_id':int(channel), 'content':message})
    else:
        if platform not in s.adapters:
            raise ValueError('Connect '+platform.title()+' in FDGCast first.')
        try:
            if reply_id and platform == 'twitch': await s.adapters[platform].send(message, reply_id=reply_id)
            else: await s.adapters[platform].send(message)
        except ApiError as exc:
            if platform == 'youtube' and exc.reason == 'insufficientPermissions':
                raise ValueError('YouTube declined this reply. The Hub connection needs a chat-writing scope; reconnect YouTube in Hub Settings with chat-writing permission.') from exc
            raise
    s.event('Message sent to '+platform.title()+'.')


@web.middleware
async def secure(request, handler):
    state = request.app['state']
    if request.host not in (f'127.0.0.1:{PORT}', f'localhost:{PORT}'):
        raise web.HTTPForbidden(text='Unexpected host')
    if request.headers.get('Origin') not in (None, f'http://127.0.0.1:{PORT}', f'http://localhost:{PORT}'):
        raise web.HTTPForbidden(text='Unexpected origin')
    if request.path.startswith('/api/') or request.path.startswith('/native/'):
        expected = state.native_key if request.path.startswith('/native/') else state.browser_key
        supplied = request.headers.get('Authorization', '').removeprefix('Bearer ')
        if not secrets.compare_digest(supplied, expected):
            raise web.HTTPUnauthorized(text='Open the dashboard from the running launcher.')
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        response = exc
    except (ValueError, KeyError) as exc:
        response = web.json_response({'error':str(exc)}, status=400)
    except (ApiError, ConnectionError, asyncio.TimeoutError) as exc:
        response = web.json_response({'error':str(exc) or 'Request timed out.'}, status=502)
    except Exception as exc:
        logging.getLogger('fdgcast').error('Operation failed: %s %s', request.path, type(exc).__name__)
        state.event('Operation failed: '+request.path+' ('+type(exc).__name__+'). Check configuration and connections.')
        response = web.json_response({'error':'Operation failed. Check connection, configuration and credentials.'}, status=500)
    response.headers.update({'Cache-Control':'no-store', 'X-Content-Type-Options':'nosniff',
                             'Referrer-Policy':'no-referrer',
                             'Content-Security-Policy':"default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; frame-ancestors 'none'"})
    if request.path == '/overlay/studio':
        response.headers['Content-Security-Policy'] = response.headers['Content-Security-Policy'].replace("frame-ancestors 'none'","frame-ancestors 'self'")
    if request.path == '/':
        response.headers['Content-Security-Policy']=response.headers['Content-Security-Policy'].replace("img-src 'self'", "img-src 'self' data:")
    return response


async def page(request):
    return web.FileResponse(WEB/({'/':'index.html', '/app.js':'app.js', '/style.css':'style.css',
                                  '/studio-editor.js':'studio-editor.js', '/vertical-studio.js':'vertical-studio.js', '/doctor-summary.js':'doctor-summary.js', '/recording-studio.js':'recording-studio.js', '/favicon.png':'favicon.png'}[request.path]))


async def platform_icon(request):
    platform = request.match_info['platform']
    if platform not in ('twitch', 'youtube', 'kick', 'rumble', 'tiktok', 'facebook', 'instagram'): raise web.HTTPNotFound()
    return web.FileResponse(WEB/'icons'/(platform+'.svg'))


async def get_state(request):
    return web.json_response(request.app['state'].public())


async def pairing(request):
    # Only the authenticated local Companion page may retrieve its saved pairing code.
    s = request.app['state']
    return web.json_response({'token': s.vault.get('hub_token') or ''},
                             headers={'Cache-Control': 'no-store'})


async def obs_connection(request):
    # Browser-authenticated local setup only; never included in state, IPC or reports.
    s = request.app['state']
    return web.json_response({'password':s.vault.get('obs_password') or '',
                              'port':s.config.get('obs_port',4455)}, headers={'Cache-Control':'no-store'})


async def resolve_destination(s, data):
    platform = data.get('platform', 'custom')
    if platform not in CATALOG:
        raise ValueError('Choose a supported platform or Other / Custom.')
    server = str(data.get('server') or '').strip()
    if not server:
        server = CATALOG[platform]['server']
    if not server and CATALOG[platform]['requires_server']:
        raise ValueError('Paste the server URL from '+CATALOG[platform]['name']+' in the Server address field.')
    if not server and platform == 'kick':
        token = s.vault.get('kick_token')
        if token:
            try:
                result = await api(s.session, 'GET', 'https://api.kick.com/public/v1/channels',
                                   headers={'Authorization':'Bearer '+token})
                server = str(result.get('data', [{}])[0].get('stream', {}).get('url') or '')
            except (ApiError, IndexError, AttributeError, TypeError):
                server = ''
        if not server:
            raise ValueError('Kick server unavailable. Enable the custom server option and paste the address from your Kick dashboard (Advanced settings in Companion).')
    dest = validate_destination({**data, 'id':data.get('id') or uuid.uuid4().hex[:12],
                                 'name':data.get('name') or CATALOG[platform]['name'],
                                 'server':server})
    dest['platform'] = platform
    require_picture_support(dest)
    return dest


async def action(request):
    s = request.app['state']
    data = await request.json()
    op = data.get('op')
    if s.demo:
        raise ValueError('Demo mode never connects accounts or changes OBS. Restart without --demo.')
    if op == 'update_check':
        return web.json_response(await s.updates.check())
    if op == 'update_later':
        s.updates.later()
        return web.json_response({'ok':True})
    async with s.lock:
        if op == 'main_picture':
            picture=data.get('picture')
            if picture not in ('main','vertical_studio'): raise ValueError('Choose Horizontal or Vertical Studio.')
            if time.time()-s.native_seen>5 or 'main_picture_v1' not in s.native_features:
                raise ValueError('Install the matching FDGCast update and restart OBS to choose the main stream picture.')
            if not s.main_output: raise ValueError('Waiting for OBS main stream status.')
            if s.main_output.get('active') or s.main_output.get('busy'):
                raise ValueError('Stop the main stream before changing its picture.')
            if picture=='vertical_studio' and not s.main_output.get('vertical_supported'):
                raise ValueError('Vertical routing for the main stream is temporarily disabled. OBS controls its picture; use an added destination for Vertical Studio.')
            if len(s.commands)>=30: raise ValueError('Command queue is full.')
            s.commands.append(dict(id=uuid.uuid4().hex,action='main_picture',picture=picture,created=time.time()))
            return web.json_response({'ok':True,'pending':True})
        if op == 'vertical_canvas':
            if not isinstance(data.get('enabled'),bool): raise ValueError('Choose whether to enable the Twitch canvas.')
            if time.time()-s.native_seen>5 or 'vertical_canvas_v1' not in s.native_features:
                raise ValueError('Install the matching FDGCast OBS module and connect Companion to set up the Twitch canvas.')
            if s.native_canvas.get('busy') or s.main_output and (s.main_output.get('active') or s.main_output.get('busy')):
                raise ValueError('Stop streaming, recording and other video outputs before changing the Twitch canvas.')
            if not data['enabled'] and s.native_canvas.get('selected'):
                raise ValueError('In OBS Settings → Stream, set Additional Canvas to None before disabling it.')
            if len(s.commands)>=30: raise ValueError('Command queue is full.')
            s.commands.append(dict(id=uuid.uuid4().hex,action='vertical_canvas',enabled=data['enabled'],created=time.time()))
            return web.json_response({'ok':True,'pending':True})
        if op in ('recording_save','recording_start','recording_stop','recording_stop_all','recording_folder'):
            return web.json_response(await s.recording.action(data))
        if op == 'vertical_save': return web.json_response(await s.vertical.save(data))
        if op == 'vertical_reset':
            uid=data.get('scene_id'); value=vertical_settings(s)
            if not isinstance(uid,str): raise ValueError('Choose a scene.')
            value['layouts'].pop(uid,None);s.config['vertical_studio']=value;s.save()
            return web.json_response({'ok':True,'settings':value})
        if op == 'vertical_assign':
            uid=data.get('id');dest=next((d for d in s.config.get('destinations',[]) if d['id']==uid),None)
            if not dest: raise ValueError('Add a destination first.')
            if any(o.get('id')==uid and (o.get('active') or o.get('busy')) for o in s.native_outputs): raise ValueError('Stop this destination before changing its picture format.')
            require_picture_support({**dest, 'picture':'vertical_studio'})
            dest['picture']='vertical_studio';s.save();return web.json_response({'ok':True})
        if op in STUDIO_ACTIONS:
            return web.json_response(await studio_action(s,op,data))
        if op in PRODUCTIVITY_ACTIONS:
            return web.json_response(await productivity_action(s, op, data))
        if op in SUITE_ACTIONS:
            return web.json_response(await suite_action(s, op, data))
        if op == 'audio_sound_file':
            encoded = data.get('wav')
            if encoded is None:
                s.audio_sound_path.unlink(missing_ok=True)
            else:
                if not isinstance(encoded,str) or len(encoded) > (MAX_BYTES * 4 // 3 + 8):
                    raise ValueError('Choose a WAV under 2 MB.')
                try: wav = base64.b64decode(encoded,validate=True)
                except (ValueError,binascii.Error) as exc: raise ValueError('Invalid WAV upload.') from exc
                read_pcm(wav)
                temporary = s.audio_sound_path.with_suffix('.tmp')
                temporary.write_bytes(wav)
                if os.name != 'nt': temporary.chmod(0o600)
                temporary.replace(s.audio_sound_path)
            return web.json_response({'ok':True, 'custom':s.audio_sound_path.exists()})
        elif op == 'audio_alert_test':
            channel = data.get('channel')
            if channel not in ('notification', 'sound'): raise ValueError('Choose notification or sound.')
            try:
                volume = data.get('volume',s.audio.settings['sound_volume'])
                if isinstance(volume,bool) or not isinstance(volume,(int,float)) or not 0 <= volume <= 100: raise ValueError('Sound volume must be between 0 and 100.')
                submitted = await play_warning_sound(s.audio_sound_path, volume) if channel == 'sound' else await notify_windows({
                    'title':'FDGCast Audio Guard test', 'body':'Test notification. Your stream and audio settings were not changed.', 'sound':False})
            except Exception:
                submitted = False
            s.audio.record('test_'+channel+'_submitted' if submitted else 'test_'+channel+'_unavailable')
            return web.json_response({'submitted':submitted, 'channel':channel})
        elif op == 'stream_optimizer':
            if not isinstance(data.get('enabled'), bool): raise ValueError('Choose whether to enable Stream Optimizer.')
            async with s.optimizer_lock:
                if data['enabled']:
                    selected = optimizer_options(data['options']) if 'options' in data else dict(priority=True,animations=False,power=False,game_mode=False)
                    await asyncio.to_thread(s.optimizer.start, observed_stream_state(s), selected)
                    s.config['optimizer_options'] = selected
                    s.save()
                else:
                    await asyncio.to_thread(s.optimizer.restore)
        elif op == 'windows_settings':
            await asyncio.to_thread(open_settings,data.get('page'))
        elif op == 'doctor_settings':
            if 'sound' in data:
                if not isinstance(data['sound'],bool):raise ValueError('Sound must be true or false.')
                s.config['doctor_sound']=data['sound']
            if 'notifications' in data:
                if not isinstance(data['notifications'], bool): raise ValueError('Notifications must be true or false.')
                s.config['doctor_notifications'] = data['notifications']
            if 'sensitivity' in data:
                s.doctor.configure(data['sensitivity'])
                s.history.sensitivity = s.doctor.sensitivity
                s.config['doctor_sensitivity'] = s.doctor.sensitivity
            s.save()
        elif op in ('audio_settings','audio_snooze','audio_ack','audio_fix'):
            await audio_action(s, data)
        elif op == 'obs_connect':
            port = int(data.get('port', 4455))
            if not 1 <= port <= 65535:
                raise ValueError('Invalid port.')
            password = data.get('password') or s.vault.get('obs_password')
            await s.obs.connect(port, password)
            s.vault.set('obs_password', password)
            s.config['obs_port'] = port
            s.save()
            s.doctor.reset()
            s.event('OBS connected.')
        elif op == 'obs_command':
            allowed = {'StartStream','StopStream','StartRecord','StopRecord','SaveReplayBuffer','StartReplayBuffer','StopReplayBuffer'}
            command = data.get('command')
            if command not in allowed:
                raise ValueError('Unsupported OBS command.')
            if not data.get('confirmed'):
                raise ValueError('Explicit confirmation required.')
            await s.obs.request(command)
            s.event(command+' requested.')
        elif op == 'preflight':
            return web.json_response({'checks':preflight(s), 'blocks_streaming':False})
        elif op == 'save_destination':
            if time.time()-s.native_seen < 5 and any(o.get('active') or o.get('busy') for o in s.native_outputs):
                raise ValueError('Stop secondary outputs before editing destinations.')
            dest = await resolve_destination(s, data)
            previous = next((d for d in s.config.get('destinations', []) if d['id'] == dest['id']), {})
            pair = data.get('paired_with') or previous.get('paired_with')
            if pair:
                parent = next((d for d in s.config.get('destinations',[]) if d['id']==pair),None)
                if pair != 'main' and not parent: raise ValueError('The original destination is missing.')
                parent_is_obs = not parent or parent.get('picture','main')=='main'
                if parent_is_obs == (dest['picture']=='main'): raise ValueError('Choose the other picture format for the additional output; the original stays unchanged.')
                if not previous and not data.get('key'): raise ValueError('Paste a separate broadcast key. The original key is never copied.')
                if pair==dest['id']: raise ValueError('A destination cannot be paired with itself.')
                dest['paired_with']=pair
            dest['enabled'] = previous.get('enabled', True)
            key = data.get('key') or s.vault.get('stream:'+dest['id'])
            if not key or len(key) > 4096:
                raise ValueError('A valid stream key is required.')
            items = [x for x in s.config.get('destinations', []) if x['id'] != dest['id']]
            for other in items:
                if other['server'].rstrip('/')==dest['server'].rstrip('/') and s.vault.get('stream:'+other['id'])==key:
                    raise ValueError('That broadcast connection is already used. Another format needs its own broadcast connection and key.')
            if len(items) >= 8:
                raise ValueError('Alpha supports at most eight destinations.')
            s.vault.set('stream:'+dest['id'], key)
            s.config['destinations'] = items+[dest]
            s.save()
        elif op == 'delete_destination':
            if any(o.get('active') or o.get('busy') for o in s.native_outputs):
                raise ValueError('Stop all secondary outputs first.')
            s.config['destinations'] = [x for x in s.config.get('destinations', []) if x['id'] != data['id']]
            s.vault.delete('stream:'+data['id'])
            for child in s.config['destinations']:
                if child.get('paired_with')==data['id']: child.pop('paired_with',None)
            s.save()
        elif op == 'native_command':
            if not data.get('confirmed'): raise ValueError('Explicit confirmation required.')
            queue_outputs(s, data.get('command'), data.get('id'))
        elif op == 'destination_enabled':
            set_destination_enabled(s, data)
        elif op == 'extra_chat_connect':
            await connect_extra(s, data)
        elif op == 'chat_connect':
            platform = data['platform']
            s.paused_platforms.discard(platform)
            s.config['paused_platforms'] = sorted(s.paused_platforms)
            required = {'twitch':['client_id','user_id','channel_id'], 'youtube':['live_chat_id','channel_name']}
            if platform not in required:
                raise ValueError('This chat adapter is not implemented.')
            config = {k:str(data.get(k, '')).strip() for k in required[platform]}
            if not all(config.values()):
                raise ValueError('Complete every account field.')
            token = data.get('token') or s.vault.get(platform+'_token')
            if not token:
                raise ValueError('OAuth access token required. Never enter your account password here.')
            if platform in s.adapters:
                s.adapters[platform].task.cancel()
                await asyncio.gather(s.adapters[platform].task, return_exceptions=True)
            adapter = (Twitch if platform=='twitch' else YouTube)(s.session, config, token, s.chat, s.status)
            if platform == 'twitch':
                await adapter.validate()
            s.vault.set(platform+'_token', token)
            s.config[platform] = config
            s.save()
            s.adapters[platform] = adapter
            s.status(platform, 'connecting')
            adapter.task = asyncio.create_task(adapter.run())
        elif op == 'chat_disconnect':
            platform = data['platform']
            s.paused_platforms.add(platform)
            s.config['paused_platforms'] = sorted(s.paused_platforms)
            s.save()
            adapter = s.adapters.pop(platform, None)
            if adapter:
                adapter.task.cancel()
                await asyncio.gather(adapter.task, return_exceptions=True)
            if platform in ('facebook', 'instagram'):
                s.meta_chat.clear(platform)
                s.meta_chat.readers.pop(platform, None)
            s.status(platform, 'disconnected')
            if data.get('forget'):
                s.vault.delete(platform+'_token')
                if platform == 'rumble': s.vault.delete('rumble_api_url')
                s.config.pop(platform, None)
                s.save()
        elif op == 'chat_send':
            await send_chat(s, data.get('platform'), data.get('text', ''), data.get('reply_id'))
        elif op == 'hub_save':
            url = str(data['url']).rstrip('/')
            parsed = urlparse(url)
            if parsed.scheme!='https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ValueError('Hub base URL must be HTTPS, without credentials, query or fragment.')
            token = data.get('token') or s.vault.get('hub_token')
            if not token:
                raise ValueError('A dedicated FDGCast Hub integration token is required.')
            if s.config.get('hub_url') != url or s.vault.get('hub_token') != token:
                s.overlay_access_granted=False;s.overlay_access_until=0
                s.kick_after = 0
                s.kick_verified = False
            s.config['hub_url'] = url
            s.vault.set('hub_token', token)
            s.meta_chat.reset()
            s.hub_connection = 'checking'
            s.save()
            try:
                await sync_hub_accounts(s, retry_events=True)
            except Exception:
                s.hub_connection = 'attention'
                raise
        elif op == 'hub_sync':
            url = s.config.get('hub_url')
            if not url or not s.vault.get('hub_token'):
                raise ValueError('Save your Hub URL and pairing token first.')
            s.meta_chat.unauthorized = False
            s.paused_platforms.clear()
            s.config['paused_platforms'] = []
            await sync_hub_accounts(s, retry_events=True)
            await fetch_hub_events(s)
            s.event('Hub accounts synced. Linked accounts refresh automatically.')
        elif op in ('hub_fetch', 'hub_report'):
            url = s.config.get('hub_url')
            if not url:
                raise ValueError('Configure a compatible Hub API first. Existing Hub endpoints are not assumed.')
            headers = {'Authorization':'Bearer '+s.vault.get('hub_token')}
            if op == 'hub_fetch':
                result = await api(s.session, 'GET', url+'/api/forgecast/v1/events', headers=headers)
                s.hub_events = result.get('events', [])[:50]
                kick = await api(s.session,'GET',url+'/api/forgecast/v1/kick',headers=headers,
                                 params={'after':str(s.kick_after)})
                accept_kick_rows(s, kick)
            else:
                if not data.get('confirmed'):
                    raise ValueError('Review the local report and explicitly confirm upload.')
                await api(s.session, 'POST', url+'/api/forgecast/v1/reports', headers=headers, json=s.report())
                s.event('Diagnostic report sent to configured Hub.')
        else:
            raise ValueError('Unknown action.')
    return web.json_response({'ok':True})


async def report(request):
    return web.json_response(request.app['state'].report(), headers={'Content-Disposition':'attachment; filename="FDGCast-diagnostics.json"'})


async def native(request):
    s = request.app['state']
    data = await request.json()
    s.native_seen = time.time()
    features = data.get('features', [])
    s.native_features = {v for v in ('portrait_v1','vertical_studio_v1','vertical_crop_v1','main_picture_v1','vertical_canvas_v1','recording_studio_v1') if isinstance(features,list) and v in features}
    canvas = data.get('vertical_canvas')
    s.native_canvas = {k:canvas.get(k) is True for k in ('enabled','registered','selected','enhanced','twitch_main','busy')} if isinstance(canvas,dict) else {}
    if isinstance(canvas,dict) and canvas.get('error') in OUTPUT_ERRORS:
        s.native_canvas['error'] = OUTPUT_ERRORS[canvas['error']]
    raw_outputs = data.get('outputs', [])
    raw_outputs = raw_outputs[:8] if isinstance(raw_outputs,list) else []
    main = data.get('main_output')
    monitored = s.output_monitor.sample(([dict(main,id='main')] if isinstance(main,dict) else [])+raw_outputs)
    s.main_output = next((r for r in monitored if r['id']=='main'),None)
    s.native_outputs = [r for r in monitored if r['id']!='main']
    if isinstance(data.get('audio'), dict):
        s.audio_snapshot = data['audio']
        s.audio_snapshot['sources'] = s.audio_snapshot.get('sources', [])[:128]
        s.audio_seen = time.time()
    s.recording.accept(data.get('recording'),data.get('results',[])[:30])
    for result in data.get('results', [])[:30]:
        # Only codes are accepted; raw ingest error strings could reveal keys.
        code = str(result.get('status', 'unknown'))[:80]
        destination = result.get('destination_id')
        if destination in {d['id'] for d in s.config.get('destinations', [])}:
            if code in OUTPUT_ERRORS:
                if s.output_errors.get(destination) != OUTPUT_ERRORS[code]:
                    s.history.record('output_failure',destination_id=destination,code=code,title=OUTPUT_ERRORS[code])
                s.output_errors[destination] = OUTPUT_ERRORS[code]
            elif code in ('start_requested_not_yet_confirmed_live', 'already_active_or_busy', 'stop_requested'):
                s.output_errors.pop(destination, None)
        if code.startswith('audio_'):
            s.audio.record('fix_result', result=code)
        s.event(('Recording Studio: ' if code.startswith('recording_') else 'Stream output: ')+OUTPUT_ERRORS.get(code, code.replace('_', ' ')))
    commands = []
    while s.commands:
        command = s.commands.popleft()
        if time.time()-command['created'] < 10:
            commands.append(command)
        else:
            s.event('Expired native command discarded. Nothing was started.')
    # OBS owns the operator view. Send only bounded, non-credential telemetry to
    # its native chat and Stream Doctor docks over the authenticated loopback bridge.
    return web.json_response({
        'vertical_studio':vertical_settings(s),
        'recording_studio':recording_settings(s),
        'destination_platforms': PLATFORMS, 'updates': s.updates.public(),
        'commands': commands, 'version':__version__, 'coordination':s.coordination(), 'output_presets':s.config.get('output_presets',{}), 'summaries':session_summaries(s), 'capabilities':chat_capabilities(s),
        'messages': [m for m in s.chat_view() if m.get('kind', 'chat') in {'chat','superchat','supersticker','membership'} or (s.config.get('merge_events') and m.get('kind') in set(s.config.get('event_kinds', DEFAULT_EVENTS)))][-200:],
        'events': combined_events(s),
        'activity_connection': activity_connection(s.statuses, s.paused_platforms, s.config),
        'issues': (s.history.issues+(s.pc_issues or s.current_issues))[:12],
        'pc_health': {k:v for k,v in s.pc_monitor.current.items() if k!='processes'},
        'optimizer': s.optimizer.public(),
        'destination_health': s.history.health,
        'audio_guard': s.audio.current,
        'audio_settings': s.audio.settings,
        'stats': {key: s.stats.get(key) for key in
                  ('activeFps', 'cpuUsage', 'renderSkippedFrames', 'renderTotalFrames',
                   'outputSkippedFrames', 'outputTotalFrames', 'stream_active')},
        'statuses': s.statuses,
        'status_details': s.status_details,
        'destinations': s.config.get('destinations', []),
        'outputs': s.native_outputs,
        'output_errors': s.output_errors,
        'stream_active': bool(s.stats.get('stream_active')),
        'obs_connected': bool(s.obs and s.obs.connected),
        'stats_connected': s.demo or time.time()-s.stats_seen<8,
        'scene': s.scene,
    })


async def native_action(request):
    s = request.app['state']
    data = await request.json()
    op = data.get('action')
    if s.demo:
        raise ValueError('Live actions are disabled in demo mode.')
    if op == 'update_check':
        return web.json_response(await s.updates.check())
    if op == 'update_later':
        s.updates.later()
        return web.json_response({'ok':True})
    if op == 'focus':
        if os.name != 'nt':
            raise ValueError('FDGCast desktop window is available in the Windows installer.')
        import ctypes
        user32 = ctypes.windll.user32
        user32.FindWindowW.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p)
        user32.FindWindowW.restype = ctypes.c_void_p
        user32.ShowWindow.argtypes = (ctypes.c_void_p, ctypes.c_int)
        user32.SetForegroundWindow.argtypes = (ctypes.c_void_p,)
        user32.FlashWindow.argtypes = (ctypes.c_void_p, ctypes.c_int)
        hwnd = user32.FindWindowW(None, 'FDGCast · Forged Destiny Gaming')
        if not hwnd:
            raise ValueError('FDGCast app is not open. Start it from the Windows Start menu.')
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        if not user32.SetForegroundWindow(hwnd):
            user32.FlashWindow(hwnd, True)
        return web.json_response({'ok': True})
    async with s.lock:
        if op in SUITE_ACTIONS:
            return web.json_response(await suite_action(s, op, data))
        if op in ('audio_settings','audio_snooze','audio_ack','audio_fix'):
            await audio_action(s, data)
        elif op == 'chat_send':
            await send_chat(s, data.get('platform'), data.get('text', ''), data.get('reply_id'))
        elif op == 'save':
            if any(o.get('active') or o.get('busy') for o in s.native_outputs):
                raise ValueError('Stop secondary outputs before editing destinations.')
            name = str(data.get('name', '')).strip()
            server = str(data.get('server', '')).strip()
            key = str(data.get('key', '')).strip()
            if not key or len(key) > 4096:
                raise ValueError('A valid stream key is required.')
            if len(s.config.get('destinations', [])) >= 8:
                raise ValueError('At most eight destinations are supported.')
            dest = await resolve_destination(s, {**data, 'id':uuid.uuid4().hex[:12], 'name':name, 'server':server})
            s.vault.set('stream:'+dest['id'], key)
            s.config.setdefault('destinations', []).append(dest)
            s.save()
        elif op == 'delete':
            dest_id = str(data.get('id', ''))
            if any(o.get('id') == dest_id and (o.get('active') or o.get('busy')) for o in s.native_outputs):
                raise ValueError('Stop this destination first.')
            items = s.config.get('destinations', [])
            if not any(d['id'] == dest_id for d in items):
                raise ValueError('Destination not found.')
            s.config['destinations'] = [d for d in items if d['id'] != dest_id]
            s.vault.delete('stream:'+dest_id)
            s.save()
        elif op == 'destination_enabled':
            set_destination_enabled(s, data)
        elif op in ('start', 'stop', 'start_all', 'stop_all'):
            queue_outputs(s, op, data.get('id'))
        else:
            raise ValueError('Unsupported OBS dock action.')
    return web.json_response({'ok':True})


def observed_stream_state(s):
    """An active additional output also keeps session optimization enabled."""
    native = time.time()-s.native_seen < 5
    websocket = time.time()-s.stats_seen < 8
    if native and (any(o.get('active') for o in s.native_outputs) or (s.audio_snapshot or {}).get('stream_active')):
        return True
    if websocket and s.stats.get('stream_active'):
        return True
    if native or websocket:
        return False
    return None


async def poll_pc(s):
    while True:
        try:
            await asyncio.to_thread(s.pc_monitor.sample)
            s.pc_issues = s.pc_monitor.diagnose(s.current_issues)
            async with s.optimizer_lock:
                await asyncio.to_thread(s.optimizer.tick, observed_stream_state(s))
        except Exception:
            s.pc_monitor.current = {'available':False, 'message':'PC measurements are temporarily unavailable. Monitoring will retry.'}
            s.pc_issues = []
        await asyncio.sleep(3)


async def poll(s):
    next_reconnect = 0
    while True:
        try:
            if not s.obs.connected and s.config.get('obs_port') and time.monotonic() >= next_reconnect:
                next_reconnect = time.monotonic()+30
                async with s.lock:
                    if not s.obs.connected:
                        await s.obs.connect(int(s.config['obs_port']),s.vault.get('obs_password'))
                        s.doctor.reset()
                        s.event('Saved OBS connection restored.')
            if s.obs.connected:
                stats = await s.obs.request('GetStats')
                stream = await s.obs.request('GetStreamStatus')
                outputs = [dict(id='main', name='OBS main', active=stream['outputActive'],
                                dropped=stream.get('outputSkippedFrames', 0), frames=stream.get('outputTotalFrames', 0))]
                if time.time()-s.native_seen < 5:
                    if s.main_output: outputs = [s.main_output]
                    outputs += s.native_outputs
                s.stats = dict(stats, stream_active=stream['outputActive'], outputs=outputs)
                s.stats_seen = time.time()
                s.current_issues = [issue for issue in s.doctor.sample(s.stats) if issue['code'] in ('render','encode')]
                for notice in s.history.frames(s.current_issues,stream['outputActive'],stabilized=True):
                    notice['created']=time.time()
                    if not s.doctor_notice_queue.full(): s.doctor_notice_queue.put_nowait(notice)
                scene = await s.obs.request('GetCurrentProgramScene')
                s.scene = scene['currentProgramSceneName']
                if not getattr(s.obs, 'obs_version', ''):
                    # Query once per connection. Failure to identify OBS must
                    # not interrupt measurements or grant update compatibility.
                    try:
                        version = await s.obs.request('GetVersion')
                        s.obs.obs_version = version.get('obsVersion', '')
                    except Exception:
                        pass
            else:
                s.current_issues = []
                s.history.frames_unavailable()
                s.doctor.reset()
        except Exception:
            s.history.frames_unavailable()
            s.stats_seen = 0
            s.doctor.reset()
            s.current_issues = []
        await asyncio.sleep(2)


async def fetch_hub_events(s):
    result = await api(s.session, 'GET', s.config['hub_url']+'/api/forgecast/v1/events',
                       headers={'Authorization':'Bearer '+s.vault.get('hub_token')})
    new_events = result.get('events', [])[:50]
    if s.hub_events and new_events != s.hub_events: s.event('Hub schedule changed. Review your selected event.')
    s.hub_events = new_events
    s.hub_schedule_status = 'Updated '+time.strftime('%H:%M')


async def ensure_kick_subscription(s, token, channel):
    headers = {'Authorization':'Bearer '+token}
    endpoint = 'https://api.kick.com/public/v1/events/subscriptions'
    s.kick_verified = False
    result = await api(s.session, 'GET', endpoint, headers=headers, params={'broadcaster_user_id':channel})
    subscribed = any(str(row.get('broadcaster_user_id')) == channel and
                     row.get('event') == 'chat.message.sent' and row.get('method') == 'webhook'
                     and row.get('subscription_id') for row in result.get('data', []))
    if not subscribed:
        result = await api(s.session, 'POST', endpoint, headers=headers,
            json={'broadcaster_user_id':int(channel), 'events':[{'name':'chat.message.sent','version':1}], 'method':'webhook'})
        rows = result.get('data', [])
        if not any(row.get('name') == 'chat.message.sent' and row.get('subscription_id') and not row.get('error') for row in rows):
            raise ValueError('Kick chat subscription failed. Reconnect Kick in Hub settings and check its webhook URL.')
    s.kick_verified = True
    s.status('kick', 'connected' if s.kick_received else 'Subscription ready; waiting for the first Hub webhook message.')


async def sync_hub_accounts(s, retry_events=False):
    async with s.hub_sync_lock:
        result = await api(s.session, 'GET', s.config['hub_url']+'/api/forgecast/v1/connections',
                           headers={'Authorization':'Bearer '+s.vault.get('hub_token')})
        s.hub_connection = 'connected'
        accept_entitlements(s,result)
        s.meta_chat.discover(result.get('chat_connections', []))
        for conn in result.get('connections', []):
            platform, token = conn.get('platform'), conn.get('access_token')
            if platform not in ('twitch', 'youtube', 'kick') or platform in s.paused_platforms: continue
            if not token:
                old = s.adapters.pop(platform, None)
                if old:
                    old.task.cancel()
                    await asyncio.gather(old.task, return_exceptions=True)
                s.vault.delete(platform+'_token')
                if platform == 'kick': s.kick_verified = False
                s.status(platform, conn.get('error') or 'Reconnect this account in Hub settings.')
                continue
            try:
                if platform == 'kick':
                    channel = str(conn.get('user_id') or '').strip()
                    if not channel.isdigit() or int(channel) <= 0:
                        raise ValueError('Kick channel ID is missing. Reconnect Kick in Hub settings.')
                    if s.config.get('kick', {}).get('channel_id') != channel:
                        if s.checkpoint_channel != channel: s.kick_after = 0
                        s.kick_received = 0
                        s.kick_verified = False
                        s.kick_delivery = 'unknown'
                        s.kick_relay_issue = ''
                    changed_token = s.vault.get('kick_token') != token
                    s.vault.set('kick_token', token)
                    s.config['kick'] = {'channel_id':channel, 'channel_name':conn.get('username') or 'Kick'}
                    if not s.kick_verified or changed_token or retry_events: await ensure_kick_subscription(s, token, channel)
                    continue
                if platform == 'twitch':
                    user = str(conn.get('user_id') or '')
                    if not user or not conn.get('client_id'):
                        raise ValueError('Twitch account identity is missing. Reconnect in Hub settings.')
                    config = {'client_id':conn['client_id'], 'user_id':user, 'channel_id':user, 'event_kinds':s.config.get('event_kinds',DEFAULT_EVENTS)}
                    existing = s.adapters.get(platform)
                    if existing and existing.config.get('channel_id') == user and existing.config.get('client_id') == conn['client_id'] and existing.token == token and existing.task and not existing.task.done():
                        existing.token = token
                        existing.config['event_kinds'] = s.config.get('event_kinds',DEFAULT_EVENTS)
                        if retry_events: existing.events_retry_at = time.monotonic()
                        s.vault.set(platform+'_token', token)
                        continue
                    users = await api(s.session, 'GET', 'https://api.twitch.tv/helix/users',
                                      headers={'Authorization':'Bearer '+token,'Client-Id':conn['client_id']}, params={'id':user})
                    config['avatar'] = next((u.get('profile_image_url', '') for u in users.get('data', []) if u.get('id') == user), '')
                else:
                    existing = s.adapters.get(platform)
                    user = str(conn.get('user_id') or conn.get('username') or 'YouTube')
                    if existing and existing.config.get('account_id') == user and existing.task and not existing.task.done():
                        existing.token = token
                        config = existing.config
                    else:
                        config = {'live_chat_id':'', 'channel_name':conn.get('username') or 'YouTube', 'account_id':user}
                    if time.monotonic() < s.youtube_discovery_retry_at:
                        s.vault.set(platform+'_token', token)
                        continue
                    # Manual refresh enumerates active broadcasts even while chat is connected.
                    quota_hold = existing and existing.quota_paused and time.monotonic() < existing.retry_at
                    if (retry_events or not config.get('live_chat_id')) and not quota_hold and time.monotonic() >= s.youtube_discovery_retry_at:
                        broadcasts = await api(s.session, 'GET', 'https://www.googleapis.com/youtube/v3/liveBroadcasts',
                            headers={'Authorization':'Bearer '+token},
                            params={'part':'snippet,status', 'broadcastStatus':'active', 'broadcastType':'all', 'maxResults':50})
                        s.youtube_broadcasts = [dict(id=str(b.get('id','')), title=b.get('snippet',{}).get('title','Live broadcast'), live_chat_id=b['snippet']['liveChatId']) for b in broadcasts.get('items', []) if b.get('snippet',{}).get('liveChatId')]
                        chosen = s.config.get('youtube_broadcast_id')
                        active = next((b for b in broadcasts.get('items', []) if b.get('id') == chosen and b.get('snippet', {}).get('liveChatId')), None) if chosen else next((b for b in broadcasts.get('items', []) if b.get('snippet', {}).get('liveChatId')), None)
                        if active:
                            if config.get('live_chat_id') != active['snippet']['liveChatId']:
                                s.status('youtube', 'connecting')
                            config['live_chat_id'] = active['snippet']['liveChatId']
                        else:
                            config['live_chat_id'] = ''
                            s.status('youtube', 'Waiting for an active YouTube broadcast with chat; checking automatically.')
                    if existing and existing.config is config:
                        s.vault.set(platform+'_token', token)
                        s.config[platform] = dict(config)
                        continue
                if config.get('avatar'): s.origin_avatars[platform+':'+str(config.get('channel_id',config.get('account_id','')))]=config['avatar']
                old = s.adapters.pop(platform, None)
                if old:
                    old.task.cancel()
                    await asyncio.gather(old.task, return_exceptions=True)
                adapter = (Twitch if platform == 'twitch' else YouTube)(s.session, config, token, s.chat, s.status)
                if platform == 'twitch': await adapter.validate()
                s.adapters[platform] = adapter
                s.vault.set(platform+'_token', token)
                s.config[platform] = dict(config)
                s.status_details.setdefault(platform, {})['channel'] = conn.get('username') or ''
                adapter.task = asyncio.create_task(adapter.run())
            except (ApiError, ValueError, ConnectionError, asyncio.TimeoutError) as exc:
                if platform == 'youtube' and isinstance(exc, ApiError) and exc.reason in ('quotaExceeded', 'dailyLimitExceeded'):
                    from .youtube_stream import quota_retry_seconds
                    s.youtube_discovery_retry_at = time.monotonic()+quota_retry_seconds()
                    adapter = s.adapters.get('youtube')
                    if adapter:
                        adapter.quota_paused = True
                        adapter.retry_at = s.youtube_discovery_retry_at
                s.status(platform, str(exc) or 'Connection timed out; retrying automatically.')
            except Exception as exc:
                s.status(platform, 'Account setup failed ('+type(exc).__name__+'). Reconnect in Hub settings.')
        s.save()


def accept_kick_rows(s, result):
    s.kick_relay_issue = ''
    for row in result.get('messages', []):
        try:
            cursor = int(row['id'])
            if cursor < 0: raise ValueError('Invalid cursor')
        except (KeyError, TypeError, ValueError):
            s.kick_relay_issue = 'Hub delivered an invalid chat row; skipped it. Check Hub webhook logs.'
            s.status('kick', s.kick_relay_issue)
            continue
        try:
            payload = row['payload']
            if not isinstance(payload, dict) or not isinstance(payload.get('broadcaster'), dict) or not isinstance(payload.get('sender'), dict): raise ValueError('Invalid message')
            if str(payload.get('broadcaster', {}).get('user_id')) != s.config.get('kick', {}).get('channel_id'):
                s.kick_relay_issue = 'Hub returned chat for another Kick channel; skipped it. Sync linked accounts and check Hub account matching.'
                continue
            s.chat.add(kick_message(payload))
            s.kick_received = time.time()
            s.status('kick', 'connected')
        except (KeyError, TypeError, ValueError):
            s.kick_relay_issue = 'Hub delivered an invalid chat message; skipped it. Check Hub webhook logs.'
            s.status('kick', s.kick_relay_issue)
        finally:
            s.kick_after = max(s.kick_after, cursor)


async def kick_delivery_status(s, url, token):
    """Optional compatible Hub diagnostics; old Hubs can still relay chat."""
    try:
        result = await api(s.session, 'GET', url+'/api/forgecast/v1/kick/diagnostics',
                           headers={'Authorization':'Bearer '+token})
        s.kick_delivery = 'received' if result.get('delivery_verified') is True else 'no_delivery'
    except (ApiError, ClientError, asyncio.TimeoutError):
        s.kick_delivery = 'unknown'


def kick_waiting_status(s):
    if s.kick_relay_issue: return s.kick_relay_issue
    if s.kick_received: return 'connected'
    if s.kick_delivery == 'received':
        return 'Hub has received Kick chat; no matching messages reached this app yet. Send a new message, then check linked channel/account matching.'
    if s.kick_delivery == 'no_delivery':
        return 'Subscription ready; Hub has no recent accepted Kick messages. Send a test message and check Hub webhook verification logs.'
    return 'Subscription ready; delivery unverified. Send a test message; if absent, check Hub webhook delivery and verification logs.'


async def poll_hub(s):
    next_accounts, next_events, next_kick_diagnostics = 0, 0, 0
    while True:
        url, token = s.config.get('hub_url'), s.vault.get('hub_token')
        if url and token:
            now = time.monotonic()
            if now >= next_accounts or s.meta_chat.rediscover:
                s.meta_chat.rediscover = False
                try:
                    async with s.lock: await sync_hub_accounts(s)
                    await refresh_origin_avatars(s)
                except Exception as exc:
                    s.hub_connection = 'attention'
                    message = 'Hub account sync failed; retrying automatically. Existing chats continue.'
                    if not s.events or s.events[-1]['text'] != message: s.event(message)
                next_accounts = now + 60
            if s.config.get('kick') and s.vault.get('kick_token') and 'kick' not in s.paused_platforms:
                try:
                    result = await api(s.session, 'GET', url+'/api/forgecast/v1/kick',
                                       headers={'Authorization':'Bearer '+token}, params={'after':str(s.kick_after)})
                    accept_kick_rows(s, result)
                    if now >= next_kick_diagnostics:
                        await kick_delivery_status(s, url, token)
                        next_kick_diagnostics = now+60
                    if s.kick_verified:
                        s.status('kick', kick_waiting_status(s))
                except Exception as exc:
                    s.status('kick', str(exc) if isinstance(exc, ApiError) else 'Hub chat relay failed; checking again soon.')
            if now >= next_events:
                try:
                    await fetch_hub_events(s)
                    await refresh_origin_avatars(s)
                    s.checkpoint()
                except Exception as exc:
                    s.hub_schedule_status = 'Schedule unavailable; displayed events may be outdated.'
                    s.event('Hub schedule unavailable ('+type(exc).__name__+'); chat continues independently.')
                next_events = now + 300
        await asyncio.sleep(5)


async def media(request):
    s = request.app['state']
    key = request.match_info['key']
    if key not in s.media: raise web.HTTPNotFound()
    if key in s.media_cache:
        body, content_type = s.media_cache[key]
        s.media_cache.move_to_end(key)
    else:
        async with s.session.get(s.media[key], allow_redirects=False) as response:
            if response.status != 200: raise web.HTTPNotFound()
            content_type = response.headers.get('Content-Type', '').split(';')[0]
            if content_type not in ('image/png','image/gif','image/jpeg','image/webp'): raise web.HTTPNotFound()
            chunks, size = [], 0
            async for chunk in response.content.iter_chunked(65536):
                size += len(chunk)
                if size > 1048576: raise web.HTTPRequestEntityTooLarge(max_size=1048576, actual_size=size)
                chunks.append(chunk)
            body = b''.join(chunks)
            s.media_cache[key] = (body, content_type)
            while len(s.media_cache) > 40: s.media_cache.popitem(last=False)
    return web.Response(body=body, content_type=content_type)


def seed_demo(s):
    from .core import twitch_message
    for origin, who, text in [('DecoTheRobot','ViewerOne','Is that monster still behind you?'),
                              ('Box_Beard','ViewerTwo','Coming from Box’s chat — that jump scared me!'),
                              ('ChaoticGemstones','ViewerThree','Nobody tell Deco where the key is 😂')]:
        s.chat.add(twitch_message(dict(broadcaster_user_id='deco', broadcaster_user_name='DecoTheRobot',
                     source_broadcaster_user_id=origin, source_broadcaster_user_name=origin,
                     source_message_id=who, message_id=who, chatter_user_id=who, chatter_user_name=who,
                     message={'text':text})))
    s.chat.add(dict(id='demo-youtube', platform='youtube', origin='DecoTheRobot', origin_id='demo',
                    received_in='demo', platform_message_id='demo', user='DemoViewer', user_id='demo',
                    text='YouTube checking in 👋', kind='chat', badges=[], shared=False, time=time.time()))
    s.scene = 'DEMO · Grain Rot'
    sample = dict(cpuUsage=8.4, memoryUsage=820, activeFps=60, averageFrameRenderTime=3.2,
                  availableDiskSpace=223232, renderSkippedFrames=0, renderTotalFrames=100,
                  outputSkippedFrames=0, outputTotalFrames=100,
                  outputs=[dict(id='demo', name='DEMO Twitch', active=True, dropped=0)])
    s.doctor.sample(sample)
    s.stats = dict(sample, renderSkippedFrames=4, renderTotalFrames=220)
    s.current_issues = [issue for issue in s.doctor.sample(s.stats) if issue['code'] in ('render','encode')]
    s.event('Demo data only. All live operations are disabled.')


async def lifecycle(app):
    s = app['state']
    async with ClientSession(timeout=ClientTimeout(total=15)) as session:
        s.session = session
        s.obs = ObsClient(session, s.obs_event)
        if not s.demo:
            bridge = s.directory/'bridge-token'
            bridge.write_text(s.native_key, encoding='utf-8')
            if os.name != 'nt':
                bridge.chmod(0o600)
        else:
            seed_demo(s)
        if not s.demo: await restore_extra(s)
        task = asyncio.create_task(poll(s)) if not s.demo else None
        hub_task = asyncio.create_task(poll_hub(s)) if not s.demo else None
        meta_task = asyncio.create_task(s.meta_chat.run()) if not s.demo else None
        audio_task = asyncio.create_task(poll_audio(s)) if not s.demo else None
        notify_task = asyncio.create_task(audio_notifications(s)) if not s.demo else None
        history_task = asyncio.create_task(poll_history(s)) if not s.demo else None
        doctor_notify_task = asyncio.create_task(doctor_notifications(s)) if not s.demo else None
        update_task = asyncio.create_task(s.updates.run()) if not s.demo else None
        pc_task = asyncio.create_task(poll_pc(s)) if not s.demo else None
        yield
        if s.history.session:
            counts=s.session_counts.get(s.history.session['id'], {'chat_messages':{},'audience_events':{}})
            s.history.record('audience_counts',**counts,audio_warnings=sum(1 for r in s.audio.history if r.get('time',0)>=s.history.session['started_at'] and r['kind']=='warning'))
        s.checkpoint()
        for adapter in s.adapters.values():
            adapter.task.cancel()
        await asyncio.gather(*(x.task for x in s.adapters.values()), return_exceptions=True)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if hub_task:
            hub_task.cancel()
            await asyncio.gather(hub_task, return_exceptions=True)
        for background in (meta_task, audio_task, notify_task, history_task, doctor_notify_task, update_task, pc_task):
            if background:
                background.cancel()
                await asyncio.gather(background, return_exceptions=True)
        await asyncio.to_thread(s.optimizer.restore)
        await asyncio.to_thread(s.pc_monitor.close)
        await s.audio_test.close()
        await s.obs.close()
        if not s.demo:
            with contextlib.suppress(FileNotFoundError):
                (s.directory/'bridge-token').unlink()


def create_app(state):
    app = web.Application(middlewares=[secure], client_max_size=2_800_000)
    app['state'] = state
    app['web_path'] = WEB
    app.cleanup_ctx.append(lifecycle)
    for path in ('/', '/app.js', '/studio-editor.js', '/vertical-studio.js', '/recording-studio.js', '/doctor-summary.js', '/style.css', '/favicon.png'):
        app.router.add_get(path, page)
    app.router.add_get('/icons/{platform}.svg', platform_icon)
    app.router.add_get('/media/{key}', media)
    app.router.add_get('/overlay/studio', studio_asset)
    app.router.add_get('/studio-player.js', studio_asset)
    app.router.add_get('/studio-player.css', studio_asset)
    app.router.add_get('/overlay/design-feed/{id}', studio_feed)
    app.router.add_get('/overlay', overlay_page)
    app.router.add_get('/overlay.js', overlay_script)
    app.router.add_get('/overlay.css', overlay_style)
    app.router.add_get('/overlay/feed', overlay_feed)
    app.router.add_get('/api/overlay-link', overlay_link)
    app.router.add_get('/api/state', get_state)
    app.router.add_get('/api/recording', recording_catalog)
    app.router.add_post('/api/recording/preview', recording_preview)
    app.router.add_get('/api/vertical', vertical_catalog)
    app.router.add_post('/api/vertical/preview', vertical_preview)
    app.router.add_get('/api/pairing', pairing)
    app.router.add_get('/api/obs-connection', obs_connection)
    app.router.add_post('/api/action', action)
    app.router.add_get('/api/backup', export_backup)
    app.router.add_get('/api/report', report)
    app.router.add_get('/api/report-text', report_text)
    app.router.add_post('/native/poll', native)
    app.router.add_post('/native/action', native_action)
    return app


def main(on_ready=None):
    parser = argparse.ArgumentParser(description='FDGCast local OBS companion · alpha')
    parser.add_argument('--demo', action='store_true')
    parser.add_argument('--no-browser', action='store_true')
    parser.add_argument('--data-dir', type=Path, default=data_directory())
    args = parser.parse_args()
    # Reserve the listener before touching the bridge file. A second launch
    # must not rotate credentials underneath an existing running instance.
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if os.name == 'nt':
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        listener.bind(('127.0.0.1', PORT))
        listener.listen(128)
        listener.setblocking(False)
    except OSError:
        listener.close()
        parser.exit(1, 'FDGCast port 17654 is already occupied. Close the other instance first.\n')
    # A demo cannot replace a running production bridge token.
    s = State(args.data_dir/'demo' if args.demo else args.data_dir, args.demo)
    app = create_app(s)
    async def announce(app):
        url = f'http://127.0.0.1:{PORT}/#'+s.browser_key
        print('FDGCast dashboard / OBS Custom Browser Dock URL:\n'+url)
        print('Keep this local URL private. Do not add this dock as a broadcast source.')
        if on_ready:
            on_ready(url)
        if not args.no_browser:
            asyncio.get_running_loop().call_later(1, webbrowser.open, url)
    app.on_startup.append(announce)
    web.run_app(app, sock=listener, access_log=None, print=None, handle_signals=False)


if __name__ == '__main__':
    main()


