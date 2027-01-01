import asyncio
import json
from forgecast import __version__
import tempfile
import unittest
from types import SimpleNamespace
from forgecast.server import State
from forgecast.updates import version_key, release_link


class Content:
    def __init__(self, body): self.body=body
    async def read(self, size):
        chunk,self.body=self.body[:size],self.body[size:]
        return chunk


class Reply:
    def __init__(self, body, status=200):self.content=Content(body);self.status=status
    async def __aenter__(self):return self
    async def __aexit__(self,*args):pass


class Session:
    def __init__(self, body):self.body=body;self.calls=[]
    def get(self, *args, **kwargs):self.calls.append((args,kwargs));return Reply(self.body)


class UpdateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.s=State(self.temp.name,demo=True)
        self.s.config['hub_url']='https://hub.example'
    async def asyncTearDown(self):self.temp.cleanup()
    async def test_version_numeric_and_prerelease_order(self):
        self.assertGreater(version_key('0.10.0-preview'),version_key('0.9.9'))
        self.assertGreater(version_key('0.6.0'),version_key('0.6.0-preview'))
        with self.assertRaises(ValueError):version_key('latest')
    async def test_links_require_trusted_https(self):
        for url in ['http://hub.example/setup.exe','https://evil.example/setup.exe','javascript:alert(1)','https://user:pass@hub.example/setup.exe']:
            with self.assertRaises(ValueError):release_link(url,'https://hub.example')
        self.assertEqual(release_link('/downloads/setup.exe','https://hub.example'),'https://hub.example/downloads/setup.exe')
    async def test_renamed_repository_release_links_and_legacy_redirects(self):
        for repo in ('FDGCast','ForgeCast'):
            url=f'https://github.com/Dakotalamb/{repo}/releases/download/v1.0.4/setup.exe'
            self.assertEqual(release_link(url,'https://hub.example'),url)
        for repo in ('FDGCast-Evil','OtherOwner/FDGCast'):
            with self.assertRaises(ValueError):
                release_link(f'https://github.com/Dakotalamb/{repo}/releases/download/setup.exe','https://hub.example')

    async def test_check_is_public_and_dismissal_survives_restart(self):
        future=str(int(__version__.split('.')[0])+1)+'.0.0-preview'
        self.s.session=Session(json.dumps({'schema_version':1,'version':future,'platform':'windows-x64','notes':'New release','download_url':'/downloads/setup.exe'}).encode())
        self.s.vault.set('hub_token','PRIVATE')
        result=await self.s.updates.check()
        self.assertTrue(result['show_notice'])
        self.assertNotIn('PRIVATE',str(self.s.session.calls))
        self.assertFalse(self.s.session.calls[0][1]['allow_redirects'])
        self.s.updates.later()
        self.assertFalse(self.s.updates.public()['show_notice'])
        restored=State(self.temp.name,demo=True)
        self.assertEqual(restored.config['update_later_version'],future)
    async def test_malformed_and_oversized_feed_is_nonfatal(self):
        for body in [b'not json',b'{}',b'x'*65537]:
            self.s.session=Session(body)
            result=await self.s.updates.check()
            self.assertFalse(result['available'])
            self.assertIn('unavailable',result['status'])
    async def test_switching_hub_hides_old_release(self):
        self.s.session=Session(b'{"schema_version":1,"version":"0.9.0-preview","platform":"windows-x64","download_url":"/downloads/setup.exe"}')
        await self.s.updates.check()
        self.s.config['hub_url']='https://different.example'
        self.assertFalse(self.s.updates.public()['available'])


    async def compatibility_feed(self, version, connected=True, minimum='32.2.2'):
        self.s.obs=SimpleNamespace(connected=connected,obs_version=version)
        feed={'schema_version':1,'version':'99.0.0','platform':'windows-x64',
              'download_url':'/downloads/setup.exe','min_obs_version':minimum,
              'tested_obs_versions':['32.2.2','33.0.0']}
        self.s.session=Session(json.dumps(feed).encode())
        return await self.s.updates.check()

    async def test_obs_31_32_0_and_below_sdk_patch_are_blocked(self):
        for version in ('31.1.2','32.0.0','32.2.1','32.2.2-rc1'):
            result=await self.compatibility_feed(version)
            self.assertTrue(result['available'])
            self.assertFalse(result['can_download'])
            self.assertEqual(result['compatibility'],'obs_too_old')
            self.assertIn('Update OBS first',result['status'])

    async def test_minimum_and_newer_obs_allow_download(self):
        for version in ('32.2.2','32.2.10','33.0.0','33.1.0','32.2.2+build1'):
            result=await self.compatibility_feed(version)
            self.assertTrue(result['can_download'])
            self.assertEqual(result['latest']['min_obs_version'],'32.2.2')
            self.assertEqual(result['latest']['tested_obs_versions'],['32.2.2','33.0.0'])

    async def test_unknown_or_disconnected_obs_is_not_treated_as_compatible(self):
        for version, connected in (('',True),('unknown',True),('33.0.0',False)):
            result=await self.compatibility_feed(version,connected)
            self.assertFalse(result['can_download'])
            self.assertEqual(result['compatibility'],'obs_unknown')
            self.assertIn('Connect OBS',result['status'])

    async def test_compatibility_reacts_to_disconnect_and_new_connection(self):
        result=await self.compatibility_feed('33.0.0')
        self.assertTrue(result['can_download'])
        self.s.obs.connected=False
        self.assertFalse(self.s.updates.public()['can_download'])
        self.s.obs=SimpleNamespace(connected=True,obs_version='31.0.0')
        self.assertFalse(self.s.updates.public()['can_download'])
        self.s.obs.obs_version='33.0.0'
        self.assertTrue(self.s.updates.public()['can_download'])

    async def test_newer_release_can_raise_its_minimum_obs_requirement(self):
        result=await self.compatibility_feed('32.2.2',minimum='33.0.0')
        self.assertFalse(result['can_download'])
        self.assertIn('33.0.0',result['status'])

    async def test_missing_compatibility_metadata_defaults_to_package_minimum(self):
        self.s.obs=SimpleNamespace(connected=True,obs_version='32.0.0')
        self.s.session=Session(json.dumps({'schema_version':1,'version':'99.0.0','platform':'windows-x64','download_url':'/downloads/setup.exe'}).encode())
        result=await self.s.updates.check()
        self.assertFalse(result['can_download'])
        self.assertEqual(result['min_obs_version'],'32.2.2')

    async def test_invalid_or_lowered_minimum_fails_closed(self):
        for minimum in ('32','32.0.0','garbage',None,True):
            self.s.updates.latest=None
            result=await self.compatibility_feed('33.0.0',minimum=minimum)
            self.assertFalse(result['available'])
            self.assertFalse(result['can_download'])
            self.assertIn('unavailable',result['status'])
