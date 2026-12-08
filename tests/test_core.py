import unittest, time, tempfile
from pathlib import Path
from core import Store, youtube_item, eligible
from providers import identifier

def video(flag='none', live=None, privacy='public'):
    v={'id':'abc','snippet':{'title':'Example','liveBroadcastContent':flag,'publishedAt':'2026-12-08T10:00:00Z'},'status':{'privacyStatus':privacy}}
    if live is not None: v['liveStreamingDetails']=live
    return v

class CoreTests(unittest.TestCase):
    def setUp(self): self.s=Store(':memory:')
    def tearDown(self): self.s.db.close()
    def test_schedule_not_live(self):
        a=youtube_item(video('upcoming',{'scheduledStartTime':'2026-12-08T10:00:00Z'}),'UCx'); self.assertEqual(a['state'],'scheduled'); self.assertEqual(eligible(a,{'added':0}),'scheduled')
    def test_live_requires_actual_start(self):
        self.assertEqual(youtube_item(video('live',{}),'x')['state'],'pending'); self.assertEqual(youtube_item(video('live',{'actualStartTime':'2026-12-08T10:00:00Z'}),'x')['state'],'live')
    def test_ended_never_upload(self):
        a=youtube_item(video('none',{'actualStartTime':'2026-12-08T10:00:00Z','actualEndTime':'2026-12-08T11:00:00Z'}),'x'); self.assertIsNone(eligible(a,{'added':0})); self.s.observe(a); self.s.observe(youtube_item(video(),'x')); self.assertEqual(self.s.items('youtube','x')[0][0]['state'],'ended')
    def test_private(self): self.assertEqual(youtube_item(video(privacy='unlisted'),'x')['state'],'cancelled')
    def test_upload_baseline(self):
        a=youtube_item(video(),'x'); self.assertEqual(eligible(a,{'added':a['published']},a['published']+1),'upload'); self.assertIsNone(eligible(a,{'added':a['published']+1},a['published']+1)); self.assertIsNone(eligible(a,{'added':0},a['published']+86401))
    def test_cancel_after_three_missing(self):
        a=youtube_item(video('upcoming',{}),'x'); self.s.put(a)
        for _ in range(3): self.s.absent(*self.s.items('youtube','x')[0],threshold=3)
        self.assertEqual(self.s.items('youtube','x')[0][0]['state'],'cancelled')
    def test_twitch_end(self):
        a={'platform':'twitch','source':'x','id':'s','state':'live'}; self.s.put(a)
        for _ in range(2): self.s.absent(*self.s.items('twitch','x')[0],threshold=2)
        self.assertEqual(self.s.items('twitch','x')[0][0]['state'],'ended')
    def test_inheritance_and_isolation(self):
        a=self.s.add(1,'youtube','x','A','p',None); b=self.s.add(2,'youtube','x','A','p',None); self.s.patch(1,0,'upload',{'channel':11,'role':12}); self.s.patch(1,a,'upload',{'role':0}); self.assertEqual(self.s.config(1,a,'upload')['channel'],11); self.assertEqual(self.s.config(1,a,'upload')['role'],0); self.assertEqual(self.s.config(2,b,'upload')['channel'],0); self.assertIsNone(self.s.sub(2,a)); self.assertEqual(len(self.s.sources('youtube')),1)
    def test_persistent_delivery(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'db'; s=Store(path); a=s.add(1,'youtube','x','A','p',None); s.save_delivery(a,'abc','scheduled',2,3,'a'); s.save_delivery(a,'abc','youtube_live',2,4,'b'); s.db.close(); s=Store(path); self.assertEqual(s.delivery(a,'abc','scheduled')['message'],3); self.assertEqual(s.delivery(a,'abc','youtube_live')['message'],4); s.db.close()
    def test_handle_parsing(self):
        self.assertEqual(identifier('youtube','https://www.youtube.com/@DerpChrisGaming/streams'),('forHandle','@DerpChrisGaming')); self.assertEqual(identifier('twitch','https://www.twitch.tv/Example'),('login','example'))
        with self.assertRaises(ValueError): identifier('youtube','https://youtu.be/abc')
if __name__=='__main__': unittest.main()
