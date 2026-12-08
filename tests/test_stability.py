import logging, sqlite3, tempfile, time, unittest
from pathlib import Path
from core import Store
from stability import daily_backup, prune_retries, Metrics, set_logging, LEVELS

class StabilityTests(unittest.TestCase):
    def test_migration_preserves_existing_settings_and_history(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'old.db'
            db=sqlite3.connect(p)
            db.execute('CREATE TABLE items(platform TEXT,source TEXT,id TEXT,data TEXT,missing INTEGER DEFAULT 0,PRIMARY KEY(platform,source,id))')
            db.execute('INSERT INTO items VALUES(?,?,?,?,?)',('youtube','y','a','{"state":"ended","id":"a"}',0)); db.commit(); db.close()
            s=Store(p); self.assertEqual(s.item('youtube','y','a')['state'],'ended'); self.assertEqual(len(s.work_items('youtube','y')),1); s.db.close()
    def test_archive_preserves_history_and_active_items(self):
        s=Store(':memory:'); now=int(time.time()); sub=s.add(1,'youtube','y','Y','p',None)
        for state in ('ended','upload','cancelled','live','scheduled','pending'):
            s.put(dict(platform='youtube',source='y',id=state,state=state))
        s.save_delivery(sub,'ended','youtube_live',1,2,'sent')
        s.run('UPDATE items SET changed=?',(now-31*86400,)); self.assertEqual(s.archive_history(now),3)
        self.assertEqual({x['state'] for x,_ in s.work_items('youtube','y')},{'live','scheduled','pending'})
        self.assertEqual(len(s.items('youtube','y')),6); self.assertEqual(s.delivery(sub,'ended','youtube_live')['message'],2)
        s.observe(dict(platform='youtube',source='y',id='ended',state='upload'))
        self.assertEqual(s.item('youtube','y','ended')['state'],'ended'); self.assertEqual(len(s.work_items('youtube','y')),3)
        s.observe(dict(platform='youtube',source='y',id='cancelled',state='scheduled')); self.assertEqual(len(s.work_items('youtube','y')),4); s.db.close()
    def test_recent_terminal_kept(self):
        s=Store(':memory:'); s.put(dict(platform='twitch',source='x',id='a',state='ended')); self.assertEqual(s.archive_history(),0); s.db.close()
    def test_backup_includes_wal_and_retention(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); db=root/'bot.sqlite3'; s=Store(db); s.add(1,'youtube','y','Y','p',None)
            for day in range(1,10): daily_backup(db,root/'backups',day=f'2026-12-{day:02d}')
            self.assertEqual(len(list((root/'backups').glob('*.sqlite3'))),7)
            b=sqlite3.connect(root/'backups'/'derpbot-2026-12-09.sqlite3'); self.assertEqual(b.execute('SELECT name FROM subs').fetchone()[0],'Y'); b.close(); s.db.close()
    def test_backup_same_day_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d); s=Store(p/'db'); daily_backup(p/'db',p/'backups',day='2026-12-08'); s.add(1,'youtube','y','Y','p',None); daily_backup(p/'db',p/'backups',day='2026-12-08'); b=sqlite3.connect(p/'backups'/'derpbot-2026-12-08.sqlite3'); self.assertEqual(b.execute('SELECT COUNT(*) FROM subs').fetchone()[0],0); b.close(); s.db.close()
    def test_retry_expiry(self):
        d={'expired':10,'active':30}; self.assertEqual(prune_retries(d,20),1); self.assertEqual(d,{'active':30})
    def test_metrics(self):
        m=Metrics(); rss,cpu=m.sample(); self.assertGreater(rss,0); self.assertGreaterEqual(cpu,0); self.assertEqual(m.peak,rss); self.assertIn('s',m.uptime())
    def test_logging_modes(self):
        original=logging.getLogger().level; handlers=[(h,h.level) for h in logging.getLogger().handlers]
        try:
            for mode,level in LEVELS.items(): set_logging(mode); self.assertEqual(logging.getLogger().level,level)
            with self.assertRaises(ValueError): set_logging('bad')
        finally:
            logging.getLogger().setLevel(original)
            for h,l in handlers: h.setLevel(l)
if __name__=='__main__': unittest.main()
