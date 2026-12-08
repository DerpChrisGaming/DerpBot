import logging, re, time, xml.etree.ElementTree as ET
from urllib.parse import urlparse
from datetime import datetime
from zoneinfo import ZoneInfo
from core import youtube_item,twitch_item
log=logging.getLogger(__name__)
class APIError(Exception): pass

def chunks(xs,n=50):
    xs=list(xs)
    for i in range(0,len(xs),n): yield xs[i:i+n]

def identifier(platform,value):
    v=value.strip()
    if '://' in v or '/' in v:
        u=urlparse(v if '://' in v else 'https://'+v); host=(u.hostname or '').lower(); parts=u.path.strip('/').split('/')
        if platform=='youtube' and host in ('youtube.com','www.youtube.com','m.youtube.com'):
            v=parts[1] if len(parts)>=2 and parts[0]=='channel' else parts[0]
        elif platform=='twitch' and host in ('twitch.tv','www.twitch.tv','m.twitch.tv'): v=parts[0]
        else: raise ValueError('Use a channel URL, handle, or channel ID, not a video link.')
    if platform=='youtube':
        if re.fullmatch(r'UC[A-Za-z0-9_-]{22}',v): return 'id',v
        if v.startswith('@') and len(v)>1: return 'forHandle',v
        raise ValueError('Use a YouTube @handle or UC channel ID.')
    v=v.lstrip('@').lower()
    if not re.fullmatch(r'[a-z0-9_]{1,25}',v): raise ValueError('Invalid Twitch username.')
    return 'login',v

class Providers:
    def __init__(self,http,store,yt,twid,twsecret):
        self.http=http; self.store=store; self.yt=yt; self.twid=twid; self.twsecret=twsecret; self.token=''; self.expiry=0
    async def request(self,url,params=None,headers=None,method='GET',data=None):
        endpoint=urlparse(url).netloc+urlparse(url).path
        started=time.monotonic()
        log.info('API %s %s',method,endpoint)
        try:
            async with self.http.request(method,url,params=params,headers=headers,data=data) as r:
                log.info('API %s -> HTTP %s (%.2fs)',endpoint,r.status,time.monotonic()-started)
                if r.status>=400:
                    # Do not log URL, response body, or secrets.
                    try:
                        body=await r.json(); reason=body.get('error',{}); reason=reason.get('errors',[{}])[0].get('reason','') if isinstance(reason,dict) else ''
                        if not re.fullmatch(r'[A-Za-z0-9_]{1,80}',reason): reason=''
                    except Exception: reason=''
                    raise APIError(f'{url.split("/")[2]} HTTP {r.status} {reason}'.strip())
                return await r.json()
        except APIError: raise
        except Exception as e:
            log.warning('API %s failed: %s',endpoint,type(e).__name__)
            raise APIError(f'{url.split("/")[2]} network error ({type(e).__name__})') from None
    async def youtube(self,endpoint,**params):
        if not self.yt: raise APIError('YOUTUBE_API_KEY is not configured')
        return await self.request('https://www.googleapis.com/youtube/v3/'+endpoint,params={**params,'key':self.yt})
    async def twitch(self,endpoint,params):
        if not self.twid or not self.twsecret: raise APIError('Twitch credentials are not configured')
        for _ in range(2):
            if time.time()>=self.expiry:
                v=await self.request('https://id.twitch.tv/oauth2/token',method='POST',data={'client_id':self.twid,'client_secret':self.twsecret,'grant_type':'client_credentials'})
                self.token=v['access_token']; self.expiry=time.time()+v['expires_in']-60
            try: return await self.request('https://api.twitch.tv/helix/'+endpoint,params=params,headers={'Client-ID':self.twid,'Authorization':'Bearer '+self.token})
            except APIError as e:
                if 'HTTP 401' not in str(e): raise
                self.expiry=0
        raise APIError('Twitch authentication failed')
    async def resolve(self,platform,value):
        key,value=identifier(platform,value)
        log.info('Resolving %s channel %s',platform,value)
        if platform=='youtube':
            r=await self.youtube('channels',part='snippet,contentDetails',**{key:value}); items=r.get('items',[])
            if not items: raise ValueError('YouTube channel not found.')
            v=items[0]; return v['id'],v['snippet']['title'],v['contentDetails']['relatedPlaylists']['uploads']
        r=await self.twitch('users',{key:value}); items=r.get('data',[])
        if not items: raise ValueError('Twitch channel not found.')
        v=items[0]; return v['id'],v['display_name'],''
    async def feed(self,source):
        try:
            async with self.http.get('https://www.youtube.com/feeds/videos.xml',params={'channel_id':source}) as r:
                if r.status!=200:
                    log.warning('YouTube feed %s HTTP %s',source,r.status); return []
                root=ET.fromstring(await r.text()); found=[e.text for e in root.findall('.//{http://www.youtube.com/xml/schemas/2015}videoId') if e.text]
                log.info('YouTube feed %s returned %s videos',source,len(found)); return found
        except Exception as e:
            log.warning('YouTube feed %s failed: %s',source,type(e).__name__); return []
    async def discover_search(self,sources):
        # Round-robin fallback; at most 80 attempts per Pacific quota day and one per 20 minutes.
        now=int(time.time()); day=datetime.now(ZoneInfo('America/Los_Angeles')).date().isoformat()
        if self.store.getmeta('search_day')!=day:
            self.store.meta('search_day',day); self.store.meta('search_count',0)
        if int(self.store.getmeta('search_count','0'))>=80 or now-int(self.store.getmeta('search_last','0'))<1200:
            log.info('YouTube fallback search skipped: quota/cooldown'); return {}
        if not sources: return {}
        jobs=[(s['id'],kind) for s in sources for kind in ('upcoming','live')]
        source,kind=min(jobs,key=lambda j:int(self.store.getmeta('search:'+':'.join(j),'0')))
        self.store.meta('search_last',now); self.store.meta('search_count',int(self.store.getmeta('search_count','0'))+1); self.store.meta('search:'+source+':'+kind,now)
        try:
            log.info('YouTube fallback search: channel=%s kind=%s',source,kind)
            r=await self.youtube('search',part='snippet',channelId=source,type='video',eventType=kind,maxResults=50)
            return {source:[v['id']['videoId'] for v in r.get('items',[]) if 'videoId' in v['id']]}
        except APIError as e: log.warning('YouTube fallback search: %s',e); return {}
    async def poll_youtube(self,discover=True):
        sources=self.store.sources('youtube'); ids={}; tracked={}
        log.info('YouTube polling: %s channels, discovery=%s',len(sources),discover)
        if not sources: return
        fallback=await self.discover_search(sources) if discover else {}
        for s in sources:
            source=s['id']; old=self.store.items('youtube',source)
            log.info('Checking YouTube: %s (%s)',s['name'],source)
            active={v['id']:(v,m) for v,m in old if v['state'] in ('scheduled','live','pending')}; tracked.update(active)
            for id in active: ids[id]=source
            if discover:
                found=set(await self.feed(source))|set(fallback.get(source,[]))
                try:
                    r=await self.youtube('playlistItems',part='contentDetails',playlistId=s['playlist'],maxResults=25)
                    found.update(v['contentDetails']['videoId'] for v in r.get('items',[]) if 'videoId' in v.get('contentDetails',{}))
                except APIError as e: log.warning('YouTube uploads discovery: %s',e)
                log.info('YouTube %s: %s discovery candidates; %s previously tracked',s['name'],len(found),len(active))
                for id in found: ids[id]=source
        log.info('YouTube verifying %s unique video IDs',len(ids))
        previous={v['id']:v for s in sources for v,_ in self.store.items('youtube',s['id'])}
        for group in chunks(ids):
            r=await self.youtube('videos',part='snippet,liveStreamingDetails,status',id=','.join(group)); returned=set()
            for v in r.get('items',[]):
                id=v['id']; source=ids.get(id)
                if not source or v.get('snippet',{}).get('channelId')!=source: continue
                returned.add(id); item=youtube_item(v,source)
                if item['state']=='cancelled' and id in tracked:
                    self.store.absent(*tracked[id],threshold=3)
                else: self.store.observe(item)
                old=previous.get(id,{})
                if old.get('state')!=item['state'] or old.get('scheduled')!=item.get('scheduled') or old.get('title')!=item.get('title'):
                    log.info('YouTube observation %s: %s -> %s | %r | scheduled=%s started=%s ended=%s',id,old.get('state','new'),item['state'],item['title'],item.get('scheduled'),item.get('started'),item.get('ended'))
            for id in set(group)-returned:
                if id in tracked:
                    log.info('YouTube tracked item %s missing: confirmation %s/3',id,tracked[id][1]+1)
                    self.store.absent(*tracked[id],threshold=3)
    async def poll_twitch(self):
        sources=self.store.sources('twitch')
        log.info('Twitch polling: %s channels',len(sources))
        for group in chunks(sources,100):
            r=await self.twitch('streams',[('user_id',s['id']) for s in group]+[('first','100')]); live={}
            for v in r.get('data',[]):
                item=twitch_item(v); live[item['source']]=item['id']; self.store.observe(item)
            for s in group:
                log.info('Twitch %s (%s): %s',s['name'],s['id'],'LIVE '+live[s['id']] if s['id'] in live else 'offline')
                for old,missing in self.store.items('twitch',s['id']):
                    if old['id']!=live.get(s['id']) and old['state'] in ('live','pending','scheduled'):
                        log.info('Twitch tracked item %s missing: confirmation %s/2',old['id'],missing+1)
                        self.store.absent(old,missing,2)
