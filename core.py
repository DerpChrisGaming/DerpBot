"""Persistence and event classification (no network dependencies)."""
import json, sqlite3, time
from datetime import datetime, timezone

KINDS = ('scheduled', 'youtube_live', 'twitch_live', 'upload')
DEFAULT_MESSAGES = {'scheduled':'📅 **{creator}** has scheduled a livestream!', 'youtube_live':'🔴 **{creator}** is now LIVE on YouTube!', 'twitch_live':'🟣 **{creator}** is now LIVE on Twitch!', 'upload':'🎬 **{creator}** has published a new video!'}
COLORS = {'scheduled':0x3498DB, 'youtube_live':0xFF0000, 'twitch_live':0x9146FF, 'upload':0xFF0000}

def stamp(s):
    if not s: return 0
    try: return int(datetime.fromisoformat(s.replace('Z','+00:00')).timestamp())
    except (ValueError, TypeError): return 0

def youtube_item(v, source):
    sn=v.get('snippet',{}); live=v.get('liveStreamingDetails',{}); status=v.get('status',{})
    flag=sn.get('liveBroadcastContent','none')
    if status.get('privacyStatus') != 'public': state='cancelled'
    elif live.get('actualEndTime'): state='ended'
    elif live.get('actualStartTime') and flag=='live': state='live'
    elif flag=='upcoming' or (live.get('scheduledStartTime') and not live.get('actualStartTime')): state='scheduled'
    elif flag=='live': state='pending' # wait for confirmation of actual start
    elif live or 'liveStreamingDetails' in v: state='ended' if live.get('actualStartTime') else 'pending'
    else: state='upload'
    thumbs=sn.get('thumbnails',{})
    thumb=next((thumbs[k]['url'] for k in ('maxres','standard','high','medium','default') if k in thumbs), '')
    return dict(platform='youtube', source=source, id=v['id'], state=state, title=sn.get('title','Untitled'), url='https://www.youtube.com/watch?v='+v['id'], image=thumb, published=stamp(sn.get('publishedAt')), scheduled=stamp(live.get('scheduledStartTime')), started=stamp(live.get('actualStartTime')), ended=stamp(live.get('actualEndTime')))

def twitch_item(v):
    return dict(platform='twitch',source=v['user_id'],id=v['id'],state='live',title=v.get('title','Live on Twitch'),url='https://www.twitch.tv/'+v['user_login'],image=v.get('thumbnail_url','').replace('{width}','640').replace('{height}','360'),started=stamp(v.get('started_at')),game=v.get('game_name',''))

class Store:
    def __init__(self,path):
        self.db=sqlite3.connect(path); self.db.row_factory=sqlite3.Row
        self.db.executescript('''PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;
        CREATE TABLE IF NOT EXISTS sources(platform TEXT, id TEXT, name TEXT, playlist TEXT, PRIMARY KEY(platform,id));
        CREATE TABLE IF NOT EXISTS subs(id INTEGER PRIMARY KEY AUTOINCREMENT,guild INTEGER,platform TEXT,source TEXT,name TEXT,added INTEGER,paused INTEGER DEFAULT 0,updates INTEGER DEFAULT 1,UNIQUE(guild,platform,source));
        CREATE TABLE IF NOT EXISTS configs(guild INTEGER,sub INTEGER,kind TEXT,data TEXT,PRIMARY KEY(guild,sub,kind));
        CREATE TABLE IF NOT EXISTS items(platform TEXT,source TEXT,id TEXT,data TEXT,missing INTEGER DEFAULT 0,PRIMARY KEY(platform,source,id));
        CREATE TABLE IF NOT EXISTS deliveries(sub INTEGER, item TEXT, kind TEXT, channel INTEGER,message INTEGER, rendered TEXT,PRIMARY KEY(sub,item,kind),FOREIGN KEY(sub) REFERENCES subs(id) ON DELETE CASCADE);
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);
        '''); self.db.commit()
        columns={r[1] for r in self.db.execute('PRAGMA table_info(items)')}
        with self.db:
            if 'changed' not in columns:
                self.db.execute('ALTER TABLE items ADD COLUMN changed INTEGER NOT NULL DEFAULT 0')
                self.db.execute('UPDATE items SET changed=?',(int(time.time()),))
            if 'archived' not in columns: self.db.execute('ALTER TABLE items ADD COLUMN archived INTEGER NOT NULL DEFAULT 0')
            self.db.execute('CREATE INDEX IF NOT EXISTS items_work ON items(platform,source,archived)')
    def run(self,sql,args=()):
        with self.db: return self.db.execute(sql,args)
    def rows(self,sql,args=()): return self.db.execute(sql,args).fetchall()
    def getmeta(self,key,default=''): 
        r=self.rows('SELECT value FROM meta WHERE key=?',(key,)); return r[0][0] if r else default
    def meta(self,key,val): self.run('INSERT OR REPLACE INTO meta VALUES(?,?)',(key,str(val)))
    def sources(self,platform): return self.rows('SELECT DISTINCT s.* FROM sources s JOIN subs x ON x.platform=s.platform AND x.source=s.id WHERE s.platform=? AND x.paused=0',(platform,))
    def add(self,guild,platform,source,name,playlist,alias):
        self.run('INSERT OR REPLACE INTO sources VALUES(?,?,?,?)',(platform,source,name,playlist))
        return self.run('INSERT INTO subs(guild,platform,source,name,added) VALUES(?,?,?,?,?)',(guild,platform,source,alias or name,int(time.time()))).lastrowid
    def sub(self,guild,sub):
        r=self.rows('SELECT * FROM subs WHERE guild=? AND id=?',(guild,sub)); return r[0] if r else None
    def config(self,guild,sub,kind):
        out=dict(enabled=True,channel=0,role=0,message=DEFAULT_MESSAGES[kind],color=COLORS[kind]);
        for n in (0,sub) if sub else (0,):
            r=self.rows('SELECT data FROM configs WHERE guild=? AND sub=? AND kind=?',(guild,n,kind))
            if r: out.update(json.loads(r[0][0]))
        return out
    def patch(self,guild,sub,kind,patch):
        r=self.rows('SELECT data FROM configs WHERE guild=? AND sub=? AND kind=?',(guild,sub,kind)); data=json.loads(r[0][0]) if r else {}; data.update(patch)
        self.run('INSERT OR REPLACE INTO configs VALUES(?,?,?,?)',(guild,sub,kind,json.dumps(data)))
    def items(self,platform,source):
        return [(json.loads(r['data']),r['missing']) for r in self.rows('SELECT data,missing FROM items WHERE platform=? AND source=?',(platform,source))]
    def work_items(self,platform,source):
        return [(json.loads(r['data']),r['missing']) for r in self.rows('SELECT data,missing FROM items WHERE platform=? AND source=? AND archived=0',(platform,source))]
    def item(self,platform,source,id):
        r=self.rows('SELECT data FROM items WHERE platform=? AND source=? AND id=?',(platform,source,id))
        return json.loads(r[0]['data']) if r else None
    def archive_history(self,now=None):
        # Keep all historical IDs and deliveries; only remove old terminal records from hot scans.
        cutoff=(int(time.time()) if now is None else now)-30*86400
        return self.run("UPDATE items SET archived=1 WHERE archived=0 AND changed<? AND json_extract(data,'$.state') IN ('upload','ended','cancelled')",(cutoff,)).rowcount
    def put(self,item,missing=0):
        self.run("""INSERT INTO items(platform,source,id,data,missing,changed,archived) VALUES(?,?,?,?,?,?,0)
            ON CONFLICT(platform,source,id) DO UPDATE SET
            changed=CASE WHEN json_extract(items.data,'$.state') IS NOT json_extract(excluded.data,'$.state') THEN excluded.changed ELSE items.changed END,
            archived=CASE WHEN json_extract(items.data,'$.state') IS NOT json_extract(excluded.data,'$.state') OR json_extract(excluded.data,'$.state') IN ('scheduled','live','pending') THEN 0 ELSE items.archived END,
            data=excluded.data,missing=excluded.missing""",(item['platform'],item['source'],item['id'],json.dumps(item),missing,int(time.time())))
    def observe(self,item):
        old=self.rows('SELECT data FROM items WHERE platform=? AND source=? AND id=?',(item['platform'],item['source'],item['id']))
        if old:
            prev=json.loads(old[0][0]);
            # Never reclassify an observed broadcast into an ordinary upload.
            if item['state']=='upload' and prev['state'] in ('scheduled','live','ended','cancelled','pending'):
                item={**prev, 'state':'ended' if prev['state'] in ('live','ended') else 'cancelled'}
        self.put(item)
    def absent(self,item,missing,threshold):
        if item['state'] not in ('scheduled','live','pending'): return
        n=missing+1
        if n>=threshold: item={**item,'state':'ended' if item['state']=='live' and item['platform']=='twitch' else 'cancelled'}
        self.put(item,n)
    def delivery(self,sub,item,kind):
        r=self.rows('SELECT * FROM deliveries WHERE sub=? AND item=? AND kind=?',(sub,item,kind)); return r[0] if r else None
    def save_delivery(self,sub,item,kind,channel,message,rendered): self.run('INSERT OR REPLACE INTO deliveries VALUES(?,?,?,?,?,?)',(sub,item,kind,channel,message,rendered))

def eligible(item,sub,now=None):
    now=int(time.time()) if now is None else now
    if item['state']=='scheduled': return 'scheduled'
    if item['state']=='live': return item['platform']+'_live'
    if item['state']=='upload' and item.get('published',0)>=max(sub['added'],now-86400): return 'upload'
    return None
