import asyncio, json, logging, os, re, sqlite3, time
from logging.handlers import RotatingFileHandler
from pathlib import Path
import aiohttp, discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv
from core import Store, KINDS, eligible, DEFAULT_MESSAGES
from providers import Providers, APIError
from stability import Metrics, LEVELS, set_logging, prune_retries, daily_backup, log_bytes

ROOT=Path(__file__).resolve().parent
load_dotenv(ROOT/'.env')
logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(name)s: %(message)s',handlers=[logging.StreamHandler(),RotatingFileHandler(ROOT/'bot.log',maxBytes=2_000_000,backupCount=3,encoding='utf-8')])
log=logging.getLogger('derpbot')
# Log operational events, not raw HTTP traffic or credential-bearing payloads.
class SafeFormatter(logging.Formatter):
    def format(self,record):
        value=super().format(record)
        for name in ('DISCORD_TOKEN','YOUTUBE_API_KEY','TWITCH_CLIENT_SECRET','TWITCH_CLIENT_ID'):
            secret=os.getenv(name,'').strip()
            if secret: value=value.replace(secret,'[REDACTED]')
        value=re.sub(r'(?i)([?&](?:key|access_token|client_secret)=)[^&\s]+',r'\1[REDACTED]',value)
        return value
for handler in logging.getLogger().handlers:
    handler.setFormatter(SafeFormatter('%(asctime)s %(levelname)s %(name)s: %(message)s'))
logging.getLogger('discord').setLevel(logging.INFO)
logging.getLogger('aiohttp').setLevel(logging.WARNING)
NO_MENTIONS=discord.AllowedMentions.none()
KIND_CHOICES=[app_commands.Choice(name=n,value=k) for k,n in zip(KINDS,('YouTube scheduled','YouTube live','Twitch live','YouTube uploads (including Shorts)'))]

def render(item,sub,kind,cfg):
    creator=discord.utils.escape_markdown(sub['name']); title=discord.utils.escape_markdown(item['title'])
    values={'creator':creator,'title':title,'platform':item['platform'].title().replace('Youtube','YouTube'),'url':item['url']}
    message=re.sub(r'\{(creator|title|platform|url)\}',lambda m:values[m[1]],cfg['message'])[:1800]
    state=item['state']; status={'scheduled':'Scheduled','live':'Currently live','ended':'Stream ended','cancelled':'Cancelled or no longer public','upload':'New upload','pending':'Awaiting confirmation'}[state]
    embed=discord.Embed(title=item['title'][:256],url=item['url'],color=cfg['color'],description=status)
    embed.set_author(name=sub['name'][:256]); embed.set_footer(text=values['platform'])
    if state=='scheduled' and item.get('scheduled'): embed.add_field(name='Scheduled start',value=f"<t:{item['scheduled']}:F> (<t:{item['scheduled']}:R>)",inline=False)
    if state in ('live','ended') and item.get('started'): embed.add_field(name='Started',value=f"<t:{item['started']}:F>")
    if state=='ended' and item.get('ended'): embed.add_field(name='Ended',value=f"<t:{item['ended']}:F>")
    if item.get('game'): embed.add_field(name='Game',value=item['game'][:1024])
    if item.get('image') and state!='cancelled': embed.set_image(url=item['image'])
    if state=='cancelled':
        embed.url=None; embed.title='Stream no longer available'
    label='Watch video' if kind=='upload' else 'View stream' if state!='live' else 'Watch live'
    view=discord.ui.View(timeout=None)
    if state!='cancelled': view.add_item(discord.ui.Button(label=label,url=item['url']))
    if kind=='scheduled' and state!='scheduled': message=f'📅 **{creator}** — {status}.'
    elif kind.endswith('_live') and state!='live': message=f'**{creator}** — {status}.'
    if state=='cancelled': message=f'**{creator}** — {status}.'
    fingerprint=json.dumps([message,embed.to_dict(),label,state=='cancelled'],sort_keys=True)
    return message,embed,view,fingerprint

GROUP_WINDOW=15*60

def group_compatible(y,t,ycfg,tcfg):
    return (y['state']==t['state']=='live' and y.get('started',0)>0 and t.get('started',0)>0
            and abs(y['started']-t['started'])<=GROUP_WINDOW and ycfg['enabled'] and tcfg['enabled']
            and bool(ycfg['channel']) and ycfg['channel']==tcfg['channel'])

def render_group(y,t,ys,ts,anchor,cfg):
    # One embed, with separate platform sections. YouTube is always first.
    primary=y if anchor=='youtube' else t
    sub=ys if anchor=='youtube' else ts
    creator=discord.utils.escape_markdown(sub['name'])
    active=any(item['state']=='live' for item in (y,t))
    if active:
        values={'creator':creator,'title':discord.utils.escape_markdown(primary['title']),'platform':'YouTube + Twitch','url':primary['url']}
        msg=re.sub(r'\{(creator|title|platform|url)\}',lambda m:values[m[1]],cfg['message'])[:1800]
    else:
        msg=f'**{creator}** — Stream ended.'
    embed=discord.Embed(color=cfg['color'])
    view=discord.ui.View(timeout=None)
    buttons=[]
    for platform,item in (('YouTube',y),('Twitch',t)):
        state=item['state']
        status={'live':'Currently live','ended':'Stream ended','cancelled':'Unavailable','pending':'Awaiting confirmation'}.get(state,'Awaiting confirmation')
        # Bound the title so the markdown link and status fit Discord's field limit.
        raw_title=item['title'][:256] or 'Untitled stream'
        title=discord.utils.escape_markdown(raw_title)
        title=re.sub(r'(?<!\\)([\[\]])',r'\\\1',title)
        url=item['url']
        linked=f'[{title}]({url})' if state!='cancelled' and len(title)+len(url)+len(status)+5<=1024 else title
        embed.add_field(name='🔴 YOUTUBE' if platform=='YouTube' else '🟣 TWITCH',value=f'{linked}\n{status}',inline=False)
        if item.get('started'):
            embed.add_field(name='Started',value=f"<t:{item['started']}:F>",inline=True)
        if state=='ended' and item.get('ended'):
            embed.add_field(name='Ended',value=f"<t:{item['ended']}:F>",inline=True)
        if state!='cancelled':
            label=('Watch on ' if state=='live' else 'View on ')+platform
            view.add_item(discord.ui.Button(label=label,url=url)); buttons.append((label,url))
    # YouTube thumbnail takes priority even if Twitch started first or YouTube ended.
    image=next((item['image'] for item in (y,t) if item.get('image') and item['state']!='cancelled'),None)
    if image: embed.set_image(url=image)
    fp=json.dumps([msg,embed.to_dict(),buttons],sort_keys=True)
    return msg,embed,view,fp

def save_pair(store,guild,accounts,alias,patches,updates):
    # One transaction: no partially registered pair or orphaned configuration.
    ids={}
    name=alias or accounts['youtube'][1]
    with store.db:
        for platform,(source,source_name,playlist) in accounts.items():
            store.db.execute('INSERT OR REPLACE INTO sources VALUES(?,?,?,?)',(platform,source,source_name,playlist))
            sid=store.db.execute('INSERT INTO subs(guild,platform,source,name,added,updates) VALUES(?,?,?,?,?,?)',(guild,platform,source,name,int(time.time()),int(updates))).lastrowid
            ids[platform]=sid
            for kind,patch in patches[platform].items():
                if patch: store.db.execute('INSERT INTO configs VALUES(?,?,?,?)',(guild,sid,kind,json.dumps(patch)))
        store.db.execute('INSERT INTO stream_links VALUES(?,?,?)',(guild,ids['youtube'],ids['twitch']))
    return ids

def existing_creator_settings(store,guild,creator_id):
    sub=store.sub(guild,creator_id)
    if not sub: raise ValueError('Creator no longer exists in this server.')
    links=store.rows('SELECT yt,tw FROM stream_links WHERE guild=? AND (yt=? OR tw=?)',(guild,creator_id,creator_id))
    def raw(sid,kind):
        rows=store.rows('SELECT data FROM configs WHERE guild=? AND sub=? AND kind=?',(guild,sid,kind))
        return json.loads(rows[0]['data']) if rows else {}
    if links:
        ids={'youtube':links[0]['yt'],'twitch':links[0]['tw']}
        y=store.sub(guild,ids['youtube']); t=store.sub(guild,ids['twitch'])
        if not y or not t: raise ValueError('Linked account no longer exists. Reopen the editor.')
        yc=store.config(guild,y['id'],'youtube_live'); tc=store.config(guild,t['id'],'twitch_live')
        # The YouTube settings are the initial shared draft for previously divergent pairs.
        yc['group_message']=True
        mismatch=any(yc[k]!=tc[k] for k in ('enabled','channel','role','message','color')) or y['updates']!=t['updates']
        return dict(platform='both',ids=ids,name=y['name'],updates=bool(y['updates']),mismatch=mismatch,
                    patches={'scheduled':raw(y['id'],'scheduled'),'combined_live':yc,'upload':raw(y['id'],'upload')},
                    signature=[raw(y['id'],'youtube_live'),raw(t['id'],'twitch_live'),tc,bool(t['updates'])])
    platform=sub['platform']; kinds=('scheduled','youtube_live','upload') if platform=='youtube' else ('twitch_live',)
    return dict(platform=platform,ids={platform:sub['id']},name=sub['name'],updates=bool(sub['updates']),mismatch=False,
                patches={k:raw(sub['id'],k) for k in kinds},signature=[])

def save_existing_settings(store,guild,creator_id,original,patches,updates,combined=None):
    # Never create or remove subscriptions, deliveries, or links when editing.
    with store.db:
        current=existing_creator_settings(store,guild,creator_id)
        if current!=original: raise ValueError('Creator settings changed since this menu opened. Reopen /editannouncements.')
        ids=current['ids']
        if current['platform']=='both':
            if combined is None: raise ValueError('Shared live configuration is missing.')
            live={**combined,'group_message':True}
            targets=[(ids['youtube'],'scheduled',patches['scheduled']), (ids['youtube'],'upload',patches['upload']),
                     (ids['youtube'],'youtube_live',live),(ids['twitch'],'twitch_live',live)]
        else:
            sid=ids[current['platform']]; targets=[(sid,k,v) for k,v in patches.items()]
        for sid,kind,data in targets:
            if data: store.db.execute('INSERT OR REPLACE INTO configs VALUES(?,?,?,?)',(guild,sid,kind,json.dumps(data)))
            else: store.db.execute('DELETE FROM configs WHERE guild=? AND sub=? AND kind=?',(guild,sid,kind))
        for sid in ids.values():
            store.db.execute('UPDATE subs SET updates=? WHERE guild=? AND id=?',(int(updates),guild,sid))


def reset_streamers(store,guild):
    with store.db:
        count=store.db.execute('SELECT COUNT(*) FROM subs WHERE guild=?',(guild,)).fetchone()[0]
        store.db.execute('DELETE FROM grouped_posts WHERE guild=?',(guild,))
        store.db.execute('DELETE FROM stream_links WHERE guild=?',(guild,))
        store.db.execute('DELETE FROM configs WHERE guild=? AND sub!=0',(guild,))
        store.db.execute('DELETE FROM subs WHERE guild=?',(guild,))
        store.db.execute('DELETE FROM items WHERE NOT EXISTS (SELECT 1 FROM subs WHERE subs.platform=items.platform AND subs.source=items.source)')
        store.db.execute('DELETE FROM sources WHERE NOT EXISTS (SELECT 1 FROM subs WHERE subs.platform=sources.platform AND subs.source=sources.id)')
    return count

class Bot(discord.Client):
    def __init__(self,guilds):
        super().__init__(intents=discord.Intents.default(),allowed_mentions=NO_MENTIONS,max_messages=None)
        self.tree=app_commands.CommandTree(self); self.guilds_allowed=guilds; self.store=Store(ROOT/'bot.sqlite3'); self.health={}; self.retry={}; self.last_discover=0; self.monitor_lock=asyncio.Lock()
        self.store.db.executescript('''
            CREATE TABLE IF NOT EXISTS stream_links(guild INTEGER NOT NULL, yt INTEGER NOT NULL UNIQUE, tw INTEGER NOT NULL UNIQUE, PRIMARY KEY(guild,yt), FOREIGN KEY(yt) REFERENCES subs(id) ON DELETE CASCADE, FOREIGN KEY(tw) REFERENCES subs(id) ON DELETE CASCADE);
            CREATE TABLE IF NOT EXISTS grouped_posts(guild INTEGER NOT NULL, yt INTEGER NOT NULL, yi TEXT NOT NULL, tw INTEGER NOT NULL, ti TEXT NOT NULL, channel INTEGER NOT NULL, message INTEGER NOT NULL, anchor TEXT NOT NULL, rendered TEXT NOT NULL, PRIMARY KEY(yt,yi), UNIQUE(tw,ti));
        '''); self.store.db.commit()
        self.metrics=Metrics(); self.last_maintenance=0; self.last_resource_log=0; self.restart_requested=False
        self.log_mode=self.store.getmeta('logging_mode',os.getenv('DERPBOT_LOG_LEVEL','verbose').lower())
        if self.log_mode not in LEVELS: self.log_mode='verbose'
        set_logging(self.log_mode)
    async def setup_hook(self):
        self.http_session=aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)); self.providers=Providers(self.http_session,self.store,os.getenv('YOUTUBE_API_KEY',''),os.getenv('TWITCH_CLIENT_ID',''),os.getenv('TWITCH_CLIENT_SECRET',''))
        log.info('Starting DerpBot v0.2.0; monitoring every 30 seconds, discovery every 120 seconds')
        log.info('Credentials configured: YouTube=%s Twitch=%s',bool(self.providers.yt),bool(self.providers.twid and self.providers.twsecret))
        for gid in self.guilds_allowed:
            g=discord.Object(id=gid); self.tree.copy_global_to(guild=g); commands=await self.tree.sync(guild=g); log.info('Registered %s commands in server %s',len(commands),gid)
        self.monitor.start()
    async def close(self):
        self.monitor.cancel()
        if hasattr(self,'http_session'): await self.http_session.close()
        await super().close()
    async def on_ready(self): log.info('Connected as %s; %s active subscriptions',self.user,len(self.store.rows('SELECT id FROM subs WHERE paused=0')))
    async def on_disconnect(self): log.warning('Discord disconnected; reconnecting automatically')
    async def on_resumed(self): log.info('Discord connection resumed')
    async def on_interaction(self,i):
        if i.type==discord.InteractionType.application_command: log.info('Command /%s in server %s',(i.data or {}).get('name','unknown'),i.guild_id)
    async def on_guild_join(self,guild):
        if guild.id not in self.guilds_allowed: await guild.leave()
    async def channel_for(self,guild_id,channel_id):
        ch=self.get_channel(channel_id) or await self.fetch_channel(channel_id)
        if not isinstance(ch,discord.TextChannel) or ch.guild.id!=guild_id: raise ValueError('Announcement channel is not a text channel in this server.')
        return ch
    def role_payload(self,channel,cfg,msg,notify=False):
        # Put the role in message content, not the embed. Only new sends may ping.
        role_id=cfg.get('role',0)
        role=channel.guild.get_role(role_id) if role_id else None
        if not role or role.is_default():
            if notify and role_id:
                self.health['role ping']=f'Configured role {role_id} not found or not allowed in channel {channel.id}'
                log.warning('%s',self.health['role ping'])
            if notify and not role_id: log.info('No notification role configured for channel %s',channel.id)
            return msg,NO_MENTIONS
        content=role.mention+'\n'+msg
        if not notify:
            log.debug('Preserving role %s in edited message; repeat ping disabled',role.id)
            return content,NO_MENTIONS
        me=channel.guild.me
        if not role.mentionable and not (me and channel.permissions_for(me).mention_everyone):
            self.health['role ping']=f'Role {role.id} cannot be pinged in channel {channel.id}: check mention permissions'
            log.warning('%s',self.health['role ping'])
        else:
            self.health['role ping']=f'Role {role.id} enabled for new announcement in channel {channel.id}'
        log.info('Requesting role mention: %s (%s), channel %s, mentionable=%s',role.name,role.id,channel.id,role.mentionable)
        return content,discord.AllowedMentions(everyone=False,users=False,roles=[role],replied_user=False)
    def log_sent(self,sent,cfg,kind):
        roles=[r.id for r in getattr(sent,'role_mentions',[])]
        log.info('Sent %s message %s; Discord returned role mentions=%s',kind,sent.id,roles)
        if cfg.get('role') and cfg['role'] not in roles:
            log.warning('Configured role %s missing from returned message %s; verify channel permissions and role settings',cfg['role'],sent.id)
    async def deliver(self,sub,item,kind,existing=None):
        cfg=self.store.config(sub['guild'],sub['id'],kind)
        if not cfg['enabled']:
            if not existing: log.debug('Skip %s for %s: disabled',kind,sub['name'])
            return
        if not existing and not cfg['channel']:
            log.debug('Skip %s for %s: no channel configured',kind,sub['name']); return
        if existing and not sub['updates']: return
        msg,embed,view,fingerprint=render(item,sub,kind,cfg)
        if existing and (not existing['message'] or existing['rendered']==fingerprint): return
        key=(sub['id'],item['id'],kind)
        if self.retry.get(key,0)>time.monotonic(): return
        channel_id=existing['channel'] if existing else cfg['channel']
        try:
            channel=await self.channel_for(sub['guild'],channel_id)
            if existing:
                log.info('Editing %s for %s: message=%s state=%s',kind,sub['name'],existing['message'],item['state'])
                try: await channel.get_partial_message(existing['message']).edit(content=self.role_payload(channel,cfg,msg)[0],embed=embed,view=view,allowed_mentions=NO_MENTIONS)
                except discord.NotFound:
                    self.store.save_delivery(sub['id'],item['id'],kind,channel_id,0,fingerprint); return
                message_id=existing['message']
            else:
                content,allowed=self.role_payload(channel,cfg,msg,notify=True)
                log.info('Sending %s for %s to channel %s: item=%s',kind,sub['name'],channel_id,item['id'])
                sent=await channel.send(content=content,embed=embed,view=view,allowed_mentions=allowed); message_id=sent.id
                self.log_sent(sent,cfg,kind)
            self.store.save_delivery(sub['id'],item['id'],kind,channel_id,message_id,fingerprint); self.retry.pop(key,None)
        except Exception as e:
            self.retry[key]=time.monotonic()+300; log.warning('Delivery failed for subscription %s (%s); retry in 300 seconds: %s',sub['id'],kind,type(e).__name__)
            self.health['delivery']=f'Last error: {type(e).__name__} (subscription {sub["id"]})'
    async def delete_schedule(self,sub,item,old):
        if not old or not old['message']: return
        key=(sub['id'],item['id'],'delete_schedule')
        if self.retry.get(key,0)>time.monotonic(): return
        try:
            channel=await self.channel_for(sub['guild'],old['channel'])
            try: await channel.get_partial_message(old['message']).delete()
            except discord.NotFound: pass
            self.store.save_delivery(sub['id'],item['id'],'scheduled',old['channel'],0,'deleted_after_live')
            self.retry.pop(key,None)
            log.info('Scheduled post removed: creator=%s message=%s',sub['name'],old['message'])
        except Exception as e:
            self.retry[key]=time.monotonic()+300
            log.warning('Scheduled cleanup failed for subscription %s; retry in 300 seconds: %s',sub['id'],type(e).__name__)
            self.health['delivery']=f'Scheduled cleanup: {type(e).__name__}'
    def grouped(self,sub,item):
        column,itemcol=('yt','yi') if sub['platform']=='youtube' else ('tw','ti')
        return bool(self.store.rows(f'SELECT 1 FROM grouped_posts WHERE {column}=? AND {itemcol}=?',(sub['id'],item['id'])))
    def get_item(self,sub,itemid):
        return self.store.item(sub['platform'],sub['source'],itemid)
    async def edit_group(self,guild,ys,y,ts,t,channel_id,message_id,anchor,existing=None):
        # Send a complete group directly when neither platform has announced. Edits never ping.
        key=('group',ys['id'],y['id'],ts['id'],t['id'])
        if self.retry.get(key,0)>time.monotonic(): return False
        cfg=self.store.config(guild,ys['id'] if anchor=='youtube' else ts['id'],anchor+'_live')
        msg,embed,view,fp=render_group(y,t,ys,ts,anchor,cfg)
        if existing and existing['rendered']==fp: return True
        if existing and not existing['message']: return True
        try:
            channel=await self.channel_for(guild,channel_id)
            if message_id is None:
                content,allowed=self.role_payload(channel,cfg,msg,notify=True)
                log.info('Sending new combined announcement: %s channel=%s YouTube=%s Twitch=%s',ys['name'],channel_id,y['id'],t['id'])
                sent=await channel.send(content=content,embed=embed,view=view,allowed_mentions=allowed)
                message_id=sent.id; self.log_sent(sent,cfg,'combined live')
            else:
                content,_=self.role_payload(channel,cfg,msg)
                log.info('Updating combined post %s: YouTube=%s Twitch=%s (no repeat ping)',message_id,y['state'],t['state'])
                try: await channel.get_partial_message(message_id).edit(content=content,embed=embed,view=view,allowed_mentions=NO_MENTIONS)
                except discord.NotFound:
                    if not existing:
                        # The first announcement was manually deleted. Do not bind to a missing post.
                        first,item=(ys,y) if anchor=='youtube' else (ts,t)
                        self.store.save_delivery(first['id'],item['id'],anchor+'_live',channel_id,0,'missing')
                        return False
                    message_id=0
            with self.store.db:
                self.store.db.execute('INSERT OR REPLACE INTO grouped_posts VALUES(?,?,?,?,?,?,?,?,?)',(guild,ys['id'],y['id'],ts['id'],t['id'],channel_id,message_id,anchor,fp))
                for sub,item in ((ys,y),(ts,t)):
                    self.store.db.execute('INSERT OR REPLACE INTO deliveries VALUES(?,?,?,?,?,?)',(sub['id'],item['id'],sub['platform']+'_live',channel_id,message_id,fp))
            self.retry.pop(key,None); return True
        except Exception as e:
            self.retry[key]=time.monotonic()+300; log.warning('Grouped announcement failed; retry in 300 seconds: %s',type(e).__name__)
            self.health['delivery']=f'Grouped announcement: {type(e).__name__}'; return False
    async def reconcile_groups(self):
        # Existing groups remain paired even after one platform ends or a link is removed.
        for g in self.store.rows("""SELECT g.* FROM grouped_posts g WHERE g.message!=0 AND EXISTS (
            SELECT 1 FROM items i JOIN subs s ON s.platform=i.platform AND s.source=i.source
            WHERE i.archived=0 AND ((s.id=g.yt AND i.id=g.yi) OR (s.id=g.tw AND i.id=g.ti)))"""):
            if g['guild'] not in self.guilds_allowed: continue
            ys=self.store.sub(g['guild'],g['yt']); ts=self.store.sub(g['guild'],g['tw'])
            if not ys or not ts or ys['paused'] or ts['paused'] or not (ys['updates'] and ts['updates']): continue
            y=self.get_item(ys,g['yi']); t=self.get_item(ts,g['ti'])
            if not y or not t: continue
            await self.edit_group(g['guild'],ys,y,ts,t,g['channel'],g['message'],g['anchor'],g)
        # If a new matched platform appears, attach to the existing post.
        # Pending pairs are held from standalone delivery while an edit is retrying.
        held=set()
        for link in self.store.rows('SELECT * FROM stream_links'):
            guild=link['guild']
            if guild not in self.guilds_allowed: continue
            ys=self.store.sub(guild,link['yt']); ts=self.store.sub(guild,link['tw'])
            if not ys or not ts or ys['paused'] or ts['paused']: continue
            yl=[v for v,_ in self.store.work_items('youtube',ys['source']) if v['state']=='live']
            tl=[v for v,_ in self.store.work_items('twitch',ts['source']) if v['state']=='live']
            if len(yl)!=1 or len(tl)!=1: continue
            y,t=yl[0],tl[0]
            if self.grouped(ys,y) or self.grouped(ts,t): continue
            yc=self.store.config(guild,ys['id'],'youtube_live'); tc=self.store.config(guild,ts['id'],'twitch_live')
            if not group_compatible(y,t,yc,tc):
                log.debug('Pair not eligible for grouping: %s; channels=%s/%s enabled=%s/%s start difference=%ss',ys['name'],yc['channel'],tc['channel'],yc['enabled'],tc['enabled'],abs(y.get('started',0)-t.get('started',0))); continue
            yd=self.store.delivery(ys['id'],y['id'],'youtube_live'); td=self.store.delivery(ts['id'],t['id'],'twitch_live')
            if yd and td:
                log.debug('Pair already has two deliveries; no retroactive merge: %s',ys['name']); continue
            if not yd and not td:
                # Both platforms already detected: send the final embed with its one role ping.
                anchor='youtube' if y['started']<=t['started'] else 'twitch'
                if not await self.edit_group(guild,ys,y,ts,t,yc['channel'],None,anchor):
                    held.update(((ys['id'],y['id']),(ts['id'],t['id'])))
                continue
            anchor='youtube' if yd else 'twitch'; old=yd or td
            if not old['message'] or old['channel']!=yc['channel']: continue
            if not await self.edit_group(guild,ys,y,ts,t,old['channel'],old['message'],anchor):
                # Don't send a second post while the shared post is retrying.
                held.add((ts['id'],t['id']) if yd else (ys['id'],y['id']))
        return held
    async def dispatch_announcements(self):
        held=await self.reconcile_groups()
        for sub in self.store.rows('SELECT * FROM subs WHERE paused=0'):
            if sub['guild'] not in self.guilds_allowed: continue
            for item,_ in self.store.work_items(sub['platform'],sub['source']):
                kind=eligible(item,sub)
                is_grouped=self.grouped(sub,item)
                livekind=sub['platform']+'_live'
                # Send a new live message BEFORE deleting the scheduled message.
                if kind and not self.store.delivery(sub['id'],item['id'],kind) and (sub['id'],item['id']) not in held:
                    await self.deliver(sub,item,kind)
                livepost=self.store.delivery(sub['id'],item['id'],livekind)
                if sub['platform']=='youtube':
                    old=self.store.delivery(sub['id'],item['id'],'scheduled')
                    if old and item['state']!='pending':
                        if livepost and livepost['message'] and (item['state'] in ('live','ended') or item.get('started')):
                            await self.delete_schedule(sub,item,old)
                        elif item['state']!='live' or not self.store.config(sub['guild'],sub['id'],livekind)['enabled']:
                            await self.deliver(sub,item,'scheduled',old)
                if livepost and not is_grouped and item['state']!='pending':
                    await self.deliver(sub,item,livekind,livepost)
    @tasks.loop(seconds=30)
    async def monitor(self):
        async with self.monitor_lock:
            await self.monitor_pass()
    async def monitor_pass(self):
        started=time.monotonic()
        prune_retries(self.retry,started)
        try:
            rss,cpu=self.metrics.sample()
            if not self.last_resource_log or started-self.last_resource_log>=300:
                self.last_resource_log=started
                log.info('Resources: RAM %.1f MiB; CPU %.1f%% of one logical core; uptime %s; retries %s',rss/1048576,cpu,self.metrics.uptime(),len(self.retry))
        except Exception: log.exception('Resource sampling failed')
        if not self.last_maintenance or started-self.last_maintenance>=3600:
            self.last_maintenance=started
            try:
                name=await asyncio.to_thread(daily_backup,ROOT/'bot.sqlite3',ROOT/'backups')
                self.health['backup']=name
                archived=self.store.archive_history()
                log.info('Maintenance complete: backup=%s; %s old items archived',name,archived)
            except Exception as e:
                self.health['backup']='Failed: '+type(e).__name__
                log.exception('Database maintenance failed')
        discover=started-self.last_discover>=120 or not self.last_discover
        log.debug('=== Monitoring cycle started: YouTube discovery=%s ===',discover)
        if discover: self.last_discover=time.monotonic()
        async def check(name,job):
            try:
                await job; self.health[name]='OK — '+time.strftime('%H:%M:%S'); log.debug('%s polling complete',name)
            except Exception as e: self.health[name]=str(e)[:200] if isinstance(e,APIError) else type(e).__name__; log.warning('%s monitor: %s',name,self.health[name])
        await asyncio.gather(check('YouTube',self.providers.poll_youtube(discover)),check('Twitch',self.providers.poll_twitch()))
        try: await self.dispatch_announcements()
        except Exception: log.exception('Dispatch failed')
        log.debug('=== Monitoring cycle finished in %.1fs ===',time.monotonic()-started)
    @monitor.before_loop
    async def before_monitor(self): await self.wait_until_ready()

def install_commands(bot):
    tree=bot.tree
    async def guard(i):
        if i.guild_id not in bot.guilds_allowed or not i.permissions.manage_guild:
            await i.response.send_message('You need Manage Server permission in an authorized server.',ephemeral=True); return False
        return True
    async def reply(i,msg):
        if i.response.is_done(): await i.followup.send(msg,ephemeral=True,allowed_mentions=NO_MENTIONS)
        else: await i.response.send_message(msg,ephemeral=True,allowed_mentions=NO_MENTIONS)
    def sub_for(i,id): return bot.store.sub(i.guild_id,id)
    def validate(channel,role,message,color):
        p={}
        if channel is not None: p['channel']=channel.id
        if role is not None:
            if role.is_default(): raise ValueError('The @everyone role is not supported.')
            p['role']=role.id
        if message is not None:
            if len(message)>1000: raise ValueError('Message must be 1000 characters or less.')
            p['message']=message
        if color is not None:
            if not re.fullmatch(r'#?[0-9a-fA-F]{6}',color): raise ValueError('Use a six-digit hex color, e.g. #FF0000.')
            p['color']=int(color.lstrip('#'),16)
        return p
    LABELS={'scheduled':'YouTube scheduled streams','youtube_live':'YouTube going live','upload':'YouTube videos and Shorts','twitch_live':'Twitch going live','combined_live':'Combined live (YouTube + Twitch)'}

    def save_creator_draft(store,guild,platform,source,name,playlist,alias,patches,updates):
        # All writes happen in one transaction, before monitoring can see the creator.
        with store.db:
            store.db.execute('INSERT OR REPLACE INTO sources VALUES(?,?,?,?)',(platform,source,name,playlist))
            sid=store.db.execute('INSERT INTO subs(guild,platform,source,name,added,updates) VALUES(?,?,?,?,?,?)',(guild,platform,source,alias or name,int(time.time()),int(updates))).lastrowid
            for kind,patch in patches.items():
                if patch: store.db.execute('INSERT INTO configs VALUES(?,?,?,?)',(guild,sid,kind,json.dumps(patch)))
        return sid

    class CreatorSettingsView(discord.ui.View):
        def __init__(self,owner_id,guild_id,platform,source,name,playlist,alias,accounts=None,editing=None):
            super().__init__(timeout=600)
            self.owner_id=owner_id; self.guild_id=guild_id; self.platform=platform
            self.source=source; self.name=name; self.playlist=playlist; self.alias=alias; self.accounts=accounts; self.editing=editing
            self.kinds=('scheduled','combined_live','upload') if platform=='both' else ('scheduled','youtube_live','upload') if platform=='youtube' else ('twitch_live',)
            self.kind=self.kinds[0]; self.patches={k:{} for k in self.kinds}; self.updates=True; self.finished=False
            if editing:
                self.kind='combined_live' if platform=='both' else self.kinds[0]
                self.patches={k:dict(v) for k,v in editing[1]['patches'].items()}; self.updates=editing[1]['updates']; self.save.label='Save changes'
            self.category.options=[discord.SelectOption(label=LABELS[k],value=k) for k in self.kinds]
            self.refresh()
        def config(self,kind):
            if kind=='combined_live':
                c=bot.store.config(self.guild_id,0,'youtube_live')
                c.update(message='🔴 **{creator}** is now LIVE!',group_message=True)
                return {**c,**self.patches[kind]}
            return {**bot.store.config(self.guild_id,0,kind),**self.patches[kind]}
        def refresh(self):
            c=self.config(self.kind)
            for option in self.category.options: option.default=option.value==self.kind
            self.channel.default_values=[discord.SelectDefaultValue(id=c['channel'],type=discord.SelectDefaultValueType.channel)] if c['channel'] else []
            self.role.default_values=[discord.SelectDefaultValue(id=c['role'],type=discord.SelectDefaultValueType.role)] if c['role'] else []
            self.toggle.label='Disable type' if c['enabled'] else 'Enable type'
            self.toggle.style=discord.ButtonStyle.danger if c['enabled'] else discord.ButtonStyle.success
            self.toggle_updates.label='Stream updates: ON' if self.updates else 'Stream updates: OFF'
            self.toggle_updates.style=discord.ButtonStyle.success if self.updates else discord.ButtonStyle.secondary
        def summary(self):
            c=self.config(self.kind); name=discord.utils.escape_markdown((self.alias or self.name)[:100])
            lines=[f'**{"Edit" if self.editing else "Set up"} announcements for {name}**',f'Choose a category, then adjust its settings. Nothing is saved until you click **{"Save changes" if self.editing else "Save creator"}**.','']
            if self.editing and self.editing[1]['mismatch']: lines.append('⚠️ Linked settings differ. The shared live draft starts with YouTube settings; saving applies them to both platforms.')
            for k in self.kinds:
                v=self.config(k); dest=f'<#{v["channel"]}>' if v['channel'] else 'No channel'
                lines.append(f'• {"▶ " if k==self.kind else ""}{LABELS[k]}: {dest if v["enabled"] else "Disabled"}')
            lines.extend(['',f'**Editing: {LABELS[self.kind]}**',f'Enabled: {"Yes" if c["enabled"] else "No"} | Channel: '+(f'<#{c["channel"]}>' if c['channel'] else 'Not set'), 'Ping: '+(f'<@&{c["role"]}>' if c['role'] else 'None')+f' | Colour: `#{c["color"]:06X}`', 'Message: '+discord.utils.escape_markdown(c['message'][:300])+('…' if len(c['message'])>300 else ''),f'Stream updates: {"On" if self.updates else "Off"} · '+('Custom settings' if self.patches[self.kind] else 'Using server defaults')])
            return '\n'.join(lines)[:1900]
        async def interaction_check(self,i):
            if self.finished or self.is_finished() or i.user.id!=self.owner_id or i.guild_id!=self.guild_id:
                await reply(i,'This setup is closed or belongs to another user or server.'); return False
            return await guard(i)
        async def redraw(self,i):
            self.refresh(); await i.response.edit_message(content=self.summary(),view=self,allowed_mentions=NO_MENTIONS)
        @discord.ui.select(row=0,placeholder='Announcement category',options=[discord.SelectOption(label='Choose category',value='scheduled')])
        async def category(self,i,select):
            self.kind=select.values[0]; await self.redraw(i)
        @discord.ui.select(cls=discord.ui.ChannelSelect,row=1,placeholder='Choose announcement channel',channel_types=[discord.ChannelType.text,discord.ChannelType.news])
        async def channel(self,i,select):
            self.patches[self.kind]['channel']=select.values[0].id; await self.redraw(i)
        @discord.ui.select(cls=discord.ui.RoleSelect,row=2,placeholder='Choose notification role')
        async def role(self,i,select):
            r=select.values[0]
            if r.is_default(): return await reply(i,'The @everyone role is not supported. Use No ping or a dedicated role.')
            self.patches[self.kind]['role']=r.id; await self.redraw(i)
        @discord.ui.button(row=3,label='Disable type',style=discord.ButtonStyle.danger)
        async def toggle(self,i,button):
            self.patches[self.kind]['enabled']=not self.config(self.kind)['enabled']; await self.redraw(i)
        @discord.ui.button(row=3,label='Message & colour',style=discord.ButtonStyle.primary)
        async def message_color(self,i,button):
            await i.response.send_modal(AnnouncementModal(self,self.kind))
        @discord.ui.button(row=3,label='No ping',style=discord.ButtonStyle.secondary)
        async def no_ping(self,i,button):
            self.patches[self.kind]['role']=0; await self.redraw(i)
        @discord.ui.button(row=3,label='Use defaults',style=discord.ButtonStyle.secondary)
        async def reset(self,i,button):
            self.patches[self.kind].clear(); await self.redraw(i)
        @discord.ui.button(row=4,label='Stream updates: ON',style=discord.ButtonStyle.success)
        async def toggle_updates(self,i,button):
            self.updates=not self.updates; await self.redraw(i)
        @discord.ui.button(row=4,label='Preview',style=discord.ButtonStyle.secondary)
        async def preview(self,i,button):
            c=self.config(self.kind); state='scheduled' if self.kind=='scheduled' else 'upload' if self.kind=='upload' else 'live'
            item={'platform':'twitch' if self.platform=='twitch' else 'youtube','state':state,'title':'Example announcement (TEST)','url':'https://www.twitch.tv/' if self.platform=='twitch' else 'https://www.youtube.com/','scheduled':int(time.time())+3600,'started':int(time.time())}
            if self.kind=='combined_live':
                item2={**item,'platform':'twitch','url':'https://www.twitch.tv/'}
                person={'name':self.alias or self.name}
                msg,embed,view,_=render_group(item,item2,person,person,'youtube',c)
            else:
                msg,embed,view,_=render(item,{'name':self.alias or self.name},self.kind,c)
            await i.response.send_message('**Private preview — no pings**\n'+msg[:1700],embed=embed,view=view,ephemeral=True,allowed_mentions=NO_MENTIONS)
        @discord.ui.button(row=4,label='Save creator',style=discord.ButtonStyle.success)
        async def save(self,i,button):
            # Validate inherited and overridden destinations just before committing.
            missing=[]; warnings=[]
            for k in self.kinds:
                c=self.config(k)
                if not c['enabled']: continue
                ch=i.guild.get_channel(c['channel']) if c['channel'] else None
                if not isinstance(ch,discord.TextChannel): missing.append(LABELS[k]); continue
                me=i.guild.me
                if me:
                    perms=ch.permissions_for(me)
                    if not (perms.view_channel and perms.send_messages and perms.embed_links): missing.append(LABELS[k]+' (bot lacks access)')
                    r=i.guild.get_role(c['role']) if c['role'] else None
                    if c['role'] and (not r or r.is_default() or not (r.mentionable or perms.mention_everyone)): warnings.append(LABELS[k])
            if missing: return await reply(i,'Select a usable text channel or disable each of these types first:\n'+'\n'.join(missing))
            try:
                if self.editing:
                    cid,original=self.editing
                    save_existing_settings(bot.store,self.guild_id,cid,original,self.patches,self.updates,self.config('combined_live') if self.platform=='both' else None)
                    log.info('Saved announcement settings: server=%s creator=%s platform=%s',self.guild_id,cid,self.platform)
                    self.finished=True; self.stop()
                    msg='Saved announcement settings for **'+discord.utils.escape_markdown(self.alias or self.name)+'**.'
                    if self.platform=='both': msg+=' Shared live settings apply to YouTube and Twitch.'
                    msg+=' Existing creator IDs, links and announcement history were preserved.'
                    if warnings: msg+='\nRole pings may not work for: '+', '.join(warnings)+'. Check role mentionability and bot channel permissions.'
                    return await i.response.edit_message(content=msg,view=None,allowed_mentions=NO_MENTIONS)
                if self.platform=='both':
                    live=self.config('combined_live')
                    ids=save_pair(bot.store,self.guild_id,self.accounts,self.alias,{'youtube':{'scheduled':self.patches['scheduled'],'youtube_live':live,'upload':self.patches['upload']},'twitch':{'twitch_live':live}},self.updates)
                    sid=f"{ids['youtube']} (YouTube), {ids['twitch']} (Twitch)"
                else:
                    sid=save_creator_draft(bot.store,self.guild_id,self.platform,self.source,self.name,self.playlist,self.alias,self.patches,self.updates)
            except ValueError as e:
                return await reply(i,str(e))
            except sqlite3.IntegrityError:
                self.finished=True; self.stop(); return await i.response.edit_message(content='This channel is already monitored. Use /editannouncements to change existing settings.',view=None)
            log.info('Added creator: server=%s subscription=%s platform=%s',self.guild_id,sid,self.platform)
            self.finished=True; self.stop(); bot.last_discover=0
            msg=f'Added **{discord.utils.escape_markdown(self.alias or self.name)}** ({self.platform}), ID `{sid}`. Monitoring is enabled with your saved settings. Existing active/scheduled streams may announce; historical uploads are not backfilled.'
            if self.platform=='both': msg+='\nAccounts linked automatically; one shared live announcement, with a 15-minute pairing window.'
            if warnings: msg+='\nRole pings may not work for: '+', '.join(warnings)+'. Check role mentionability and bot channel permissions.'
            await i.response.edit_message(content=msg,view=None,allowed_mentions=NO_MENTIONS)
        @discord.ui.button(row=4,label='Cancel',style=discord.ButtonStyle.danger)
        async def cancel(self,i,button):
            self.finished=True; self.stop(); await i.response.edit_message(content='Changes cancelled. Existing settings were not modified.' if self.editing else 'Setup cancelled. No creator was added.',view=None)
        async def on_error(self,i,error,item):
            log.exception('Creator settings menu failed',exc_info=error); await reply(i,'The settings menu failed. Check /streamers and bot.log before retrying.')

    class AnnouncementModal(discord.ui.Modal):
        def __init__(self,view,kind):
            super().__init__(title='Announcement message & colour',timeout=300)
            self.settings=view; self.kind=kind; c=view.config(kind)
            self.message=discord.ui.TextInput(label='Announcement message',placeholder='{creator}, {title}, {platform}, {url}',style=discord.TextStyle.paragraph,default=c['message'],max_length=1000,required=False)
            self.color=discord.ui.TextInput(label='Colour (six-digit hex)',default=f'#{c["color"]:06X}',max_length=7)
            self.add_item(self.message); self.add_item(self.color)
        async def interaction_check(self,i): return await self.settings.interaction_check(i)
        async def on_submit(self,i):
            try: patch=validate(None,None,self.message.value,self.color.value.strip())
            except ValueError as e: return await reply(i,str(e)+' Reopen Message & colour to retry.')
            self.settings.patches[self.kind].update(patch); await self.settings.redraw(i)
        async def on_error(self,i,error):
            log.exception('Announcement form failed',exc_info=error); await reply(i,'Could not save that draft. Reopen the form to retry.')

    async def add_creator(i,platform,channel_handle,alias,twitch_handle=None):
        if not await guard(i): return
        await i.response.defer(ephemeral=True,thinking=True)
        try:
            if platform not in ('youtube','twitch','both'): raise ValueError('Invalid platform.')
            alias=alias.strip() or None
            accounts=None
            if platform=='both':
                y,t=await asyncio.gather(bot.providers.resolve('youtube',channel_handle.strip()),bot.providers.resolve('twitch',twitch_handle.strip()))
                accounts={'youtube':y,'twitch':t}; source,name,playlist=y
                checks=accounts.items()
            else:
                source,name,playlist=await bot.providers.resolve(platform,channel_handle.strip())
                checks=[(platform,(source,name,playlist))]
            for plat,(src,_,_) in checks:
                if bot.store.rows('SELECT id FROM subs WHERE guild=? AND platform=? AND source=?',(i.guild_id,plat,src)):
                    return await reply(i,f'This {plat} channel is already monitored. Use /editannouncements or /linkstreams, or remove it before adding both again.')
            view=CreatorSettingsView(i.user.id,i.guild_id,platform,source,name,playlist,alias,accounts)
            await i.edit_original_response(content=view.summary(),view=view,allowed_mentions=NO_MENTIONS)
        except (ValueError,APIError) as e: await reply(i,str(e))
        except Exception:
            log.exception('Add creator failed'); await reply(i,'Could not open the creator settings. Check bot.log and run /addstreamer again.')

    class AddCreatorModal(discord.ui.Modal):
        def __init__(self,platform,owner_id,guild_id):
            super().__init__(title='Add creator on both platforms' if platform=='both' else 'Add YouTube creator' if platform=='youtube' else 'Add Twitch creator',timeout=300)
            self.platform=platform; self.owner_id=owner_id; self.guild_id=guild_id
            self.channel_handle=discord.ui.TextInput(label='YouTube handle, ID or URL' if platform!='twitch' else 'Twitch username or channel URL',placeholder='@DerpChrisGaming or channel URL' if platform!='twitch' else 'username or https://www.twitch.tv/username',max_length=250)
            self.alias=discord.ui.TextInput(label='Display name (optional)',placeholder='Leave blank to use the channel name',required=False,max_length=100)
            self.add_item(self.channel_handle)
            if platform=='both':
                self.twitch_handle=discord.ui.TextInput(label='Twitch username or channel URL',max_length=250)
                self.add_item(self.twitch_handle)
            self.add_item(self.alias)
        async def interaction_check(self,i):
            if i.user.id!=self.owner_id or i.guild_id!=self.guild_id:
                await reply(i,'This setup belongs to another user or server.'); return False
            return await guard(i)
        async def on_submit(self,i):
            await add_creator(i,self.platform,self.channel_handle.value,self.alias.value,self.twitch_handle.value if self.platform=='both' else None)
        async def on_error(self,i,error):
            log.error('Add creator form failed: %s',type(error).__name__)
            await reply(i,'The form failed. Run /addstreamer to try again.')

    class AddCreatorView(discord.ui.View):
        def __init__(self,owner_id,guild_id):
            super().__init__(timeout=300)
            self.owner_id=owner_id; self.guild_id=guild_id
        async def interaction_check(self,i):
            if i.user.id!=self.owner_id or i.guild_id!=self.guild_id:
                await reply(i,'This setup belongs to another user or server.'); return False
            return await guard(i)
        @discord.ui.select(placeholder='Choose a streaming platform',min_values=1,max_values=1,options=[
            discord.SelectOption(label='YouTube',value='youtube',emoji='🔴',description='Scheduled streams, live streams, videos and Shorts'),
            discord.SelectOption(label='Twitch',value='twitch',emoji='🟣',description='Live streams'),
            discord.SelectOption(label='Both — YouTube + Twitch',value='both',emoji='🔗',description='Link accounts and configure one shared live announcement')])
        async def platform_select(self,i,select):
            await i.response.send_modal(AddCreatorModal(select.values[0],self.owner_id,self.guild_id))
            self.stop()
        @discord.ui.button(label='Cancel',style=discord.ButtonStyle.secondary)
        async def cancel(self,i,button):
            await i.response.edit_message(content='Creator setup cancelled.',view=None)
            self.stop()
        async def on_error(self,i,error,item):
            log.error('Add creator menu failed: %s',type(error).__name__)
            await reply(i,'The menu failed. Run /addstreamer to try again.')

    @tree.command(description='Add a creator on YouTube, Twitch, or both platforms.')
    @app_commands.default_permissions(manage_guild=True)
    async def addstreamer(i:discord.Interaction):
        if not await guard(i): return
        await i.response.send_message('**Add a creator**\nChoose their platform below. You will then be asked for the channel and optional display name.',view=AddCreatorView(i.user.id,i.guild_id),ephemeral=True,allowed_mentions=NO_MENTIONS)
    class ResetStreamersView(discord.ui.View):
        def __init__(self,owner,guild):
            super().__init__(timeout=60); self.owner=owner; self.guild=guild; self.done=False
        async def interaction_check(self,i):
            if self.done or i.user.id!=self.owner or i.guild_id!=self.guild or not i.permissions.administrator or i.guild_id not in bot.guilds_allowed:
                await reply(i,'Only the administrator who opened this reset may confirm it.'); return False
            return True
        @discord.ui.button(label='Reset all streamers',style=discord.ButtonStyle.danger)
        async def confirm(self,i,button):
            self.done=True; self.stop(); await i.response.defer()
            async with bot.monitor_lock:
                count=reset_streamers(bot.store,self.guild); bot.last_discover=0
            await i.edit_original_response(content=f'Removed {count} monitored platform accounts, their overrides, links and delivery history. Server defaults, credentials, and existing Discord posts were kept. Existing live or scheduled streams may announce again if re-added.',view=None,allowed_mentions=NO_MENTIONS)
        @discord.ui.button(label='Cancel',style=discord.ButtonStyle.secondary)
        async def cancel(self,i,button):
            self.done=True; self.stop(); await i.response.edit_message(content='Reset cancelled.',view=None)
    @tree.command(description='Testing: clear all monitored creators in this server after confirmation.')
    @app_commands.default_permissions(administrator=True)
    async def resetstreamers(i:discord.Interaction):
        if i.guild_id not in bot.guilds_allowed or not i.permissions.administrator:
            return await reply(i,'Administrator permission is required in an authorized server.')
        await i.response.send_message('**Reset all monitored creators in this server?**\nThis deletes creator settings, account links and announcement history. Server defaults, credentials and existing Discord posts remain. Re-added channels can announce active or scheduled streams again. This cannot be undone.',view=ResetStreamersView(i.user.id,i.guild_id),ephemeral=True,allowed_mentions=NO_MENTIONS)
    @tree.command(description='List monitored creators and their IDs.')
    @app_commands.default_permissions(manage_guild=True)
    async def streamers(i:discord.Interaction):
        if not await guard(i): return
        rows=bot.store.rows('SELECT * FROM subs WHERE guild=? ORDER BY id',(i.guild_id,))
        lines=[f'`{r["id"]}` {r["name"]} — {r["platform"]}'+(' (paused)' if r['paused'] else '') for r in rows]
        await reply(i,('\n'.join(lines) or 'No creators yet. Use /addstreamer.')[:1900])
    @tree.command(description='Link a YouTube and Twitch creator for one live announcement.')
    @app_commands.default_permissions(manage_guild=True)
    async def linkstreams(i:discord.Interaction,youtube_id:int,twitch_id:int):
        if not await guard(i): return
        y=sub_for(i,youtube_id); t=sub_for(i,twitch_id)
        if not y or not t or y['platform']!='youtube' or t['platform']!='twitch':
            return await reply(i,'Select a monitored YouTube creator and a monitored Twitch creator from this server.')
        links=bot.store.rows('SELECT * FROM stream_links WHERE yt=? OR tw=?',(youtube_id,twitch_id))
        if links:
            if links[0]['yt']==youtube_id and links[0]['tw']==twitch_id: return await reply(i,'These accounts are already linked.')
            return await reply(i,'One of these accounts is already linked. Use /unlinkstreams first.')
        bot.store.run('INSERT INTO stream_links VALUES(?,?,?)',(i.guild_id,youtube_id,twitch_id))
        yc=bot.store.config(i.guild_id,youtube_id,'youtube_live'); tc=bot.store.config(i.guild_id,twitch_id,'twitch_live')
        msg=f'Linked **{discord.utils.escape_markdown(y["name"])}** (YouTube) and **{discord.utils.escape_markdown(t["name"])}** (Twitch). Live starts within 15 minutes are grouped when both are live in the same announcement channel. The first post uses its platform’s role and colour; edits never ping again.'
        if not yc['enabled'] or not tc['enabled'] or not yc['channel'] or yc['channel']!=tc['channel']: msg+='\n⚠️ Set both live types enabled and to the same Discord channel using /configure before testing grouping.'
        if yc['role']!=tc['role']: msg+='\nNote: notification roles differ. Only the first platform’s role will be pinged.'
        await reply(i,msg)
    async def creator_choices(i,current,platform):
        if i.guild_id not in bot.guilds_allowed or not i.permissions.manage_guild: return []
        current=str(current or ''); rows=bot.store.rows('SELECT id,name FROM subs WHERE guild=? AND platform=? ORDER BY name',(i.guild_id,platform))
        return [app_commands.Choice(name=f'{r["name"]} (ID {r["id"]})'[:100],value=r['id']) for r in rows if current.casefold() in r['name'].casefold() or current in str(r['id'])][:25]
    @linkstreams.autocomplete('youtube_id')
    async def youtube_choices(i:discord.Interaction,current:str): return await creator_choices(i,current,'youtube')
    @linkstreams.autocomplete('twitch_id')
    async def twitch_choices(i:discord.Interaction,current:str): return await creator_choices(i,current,'twitch')
    @tree.command(description='Unlink a creator pair for future streams.')
    @app_commands.default_permissions(manage_guild=True)
    async def unlinkstreams(i:discord.Interaction,youtube_id:int):
        if not await guard(i): return
        n=bot.store.run('DELETE FROM stream_links WHERE guild=? AND yt=?',(i.guild_id,youtube_id)).rowcount
        await reply(i,'Accounts unlinked for future streams. Existing grouped posts remain paired.' if n else 'No linked pair found.')
    @unlinkstreams.autocomplete('youtube_id')
    async def unlink_choices(i:discord.Interaction,current:str): return await creator_choices(i,current,'youtube')
    @tree.command(description='Remove a monitored creator; existing posts remain.')
    @app_commands.default_permissions(manage_guild=True)
    async def removestreamer(i:discord.Interaction,creator_id:int):
        if not await guard(i): return
        if not sub_for(i,creator_id): return await reply(i,'Creator ID not found in this server.')
        bot.store.run('DELETE FROM configs WHERE guild=? AND sub=?',(i.guild_id,creator_id)); bot.store.run('DELETE FROM subs WHERE guild=? AND id=?',(i.guild_id,creator_id)); await reply(i,'Creator removed.')
    @tree.command(description='Set default settings for an announcement category.')
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.choices(kind=KIND_CHOICES)
    async def defaults(i:discord.Interaction,kind:str,channel:discord.TextChannel=None,role:discord.Role=None,enabled:bool=None,message:str=None,color:str=None,clear_role:bool=False):
        if not await guard(i): return
        try:
            p=validate(channel,role,message,color)
            if enabled is not None: p['enabled']=enabled
            if clear_role: p['role']=0
            if p: bot.store.patch(i.guild_id,0,kind,p)
            c=bot.store.config(i.guild_id,0,kind); await reply(i,format_config(kind,c))
        except ValueError as e: await reply(i,str(e))
    @tree.command(description='Open the announcement settings menu for an existing creator or linked pair.')
    @app_commands.default_permissions(manage_guild=True)
    async def editannouncements(i:discord.Interaction,creator_id:int):
        if not await guard(i): return
        try:
            state=existing_creator_settings(bot.store,i.guild_id,creator_id)
        except ValueError as e: return await reply(i,str(e))
        view=CreatorSettingsView(i.user.id,i.guild_id,state['platform'],None,state['name'],None,None,editing=(creator_id,state))
        await i.response.send_message(view.summary(),view=view,ephemeral=True,allowed_mentions=NO_MENTIONS)
    @editannouncements.autocomplete('creator_id')
    async def edit_announcement_choices(i:discord.Interaction,current:str):
        if i.guild_id not in bot.guilds_allowed or not i.permissions.manage_guild: return []
        current=str(current or '').casefold(); choices=[]
        links=bot.store.rows('SELECT yt,tw FROM stream_links WHERE guild=?',(i.guild_id,))
        linked={r['yt']:r['tw'] for r in links}; skip=set(linked.values())
        for r in bot.store.rows('SELECT id,name,platform FROM subs WHERE guild=? ORDER BY name,id',(i.guild_id,)):
            if r['id'] in skip: continue
            partner=bot.store.sub(i.guild_id,linked[r['id']]) if r['id'] in linked else None
            platform='YouTube + Twitch' if partner else ('YouTube' if r['platform']=='youtube' else 'Twitch')
            search=f'{r["name"]} {platform} {r["id"]}'+(f' {partner["name"]} {partner["id"]}' if partner else '')
            if current in search.casefold():
                suffix=f' — {platform} (ID {r["id"]})'
                choices.append(app_commands.Choice(name=r['name'][:100-len(suffix)]+suffix,value=r['id']))
        return choices[:25]
    @tree.command(description='Override announcement settings for one creator.')
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.choices(kind=KIND_CHOICES)
    async def configure(i:discord.Interaction,creator_id:int,kind:str,channel:discord.TextChannel=None,role:discord.Role=None,enabled:bool=None,message:str=None,color:str=None,clear_role:bool=False,reset:bool=False):
        if not await guard(i): return
        if not sub_for(i,creator_id): return await reply(i,'Creator ID not found in this server.')
        try:
            p=validate(channel,role,message,color)
            if enabled is not None: p['enabled']=enabled
            if clear_role: p['role']=0
            if reset: bot.store.run('DELETE FROM configs WHERE guild=? AND sub=? AND kind=?',(i.guild_id,creator_id,kind))
            if p: bot.store.patch(i.guild_id,creator_id,kind,p)
            await reply(i,format_config(kind,bot.store.config(i.guild_id,creator_id,kind)))
        except ValueError as e: await reply(i,str(e))
    @tree.command(description='Pause/resume a creator or toggle edits to stream announcements.')
    @app_commands.default_permissions(manage_guild=True)
    async def editstreamer(i:discord.Interaction,creator_id:int,paused:bool=None,updates:bool=None,alias:str=None):
        if not await guard(i): return
        if not sub_for(i,creator_id): return await reply(i,'Creator ID not found in this server.')
        for k,v in [('paused',paused),('updates',updates),('name',alias)]:
            if v is not None: bot.store.run(f'UPDATE subs SET {k}=? WHERE guild=? AND id=?',(v,i.guild_id,creator_id))
        await reply(i,'Creator settings updated.')
    @tree.command(description='Show a no-ping sample announcement in this channel.')
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.choices(kind=KIND_CHOICES)
    async def test(i:discord.Interaction,kind:str,creator_id:int=None):
        if not await guard(i): return
        sub=sub_for(i,creator_id) if creator_id is not None else {'name':'Example creator','id':0}
        if not sub: return await reply(i,'Creator ID not found in this server.')
        cfg=bot.store.config(i.guild_id,sub['id'],kind); platform='twitch' if kind=='twitch_live' else 'youtube'; state='scheduled' if kind=='scheduled' else 'upload' if kind=='upload' else 'live'
        item={'platform':platform,'state':state,'title':'Example announcement (TEST)','url':'https://www.twitch.tv/' if platform=='twitch' else 'https://www.youtube.com/','scheduled':int(time.time())+3600,'started':int(time.time())}
        msg,embed,view,_=render(item,sub,kind,cfg); await i.response.send_message('**TEST — no notifications sent**\n'+msg,embed=embed,view=view,allowed_mentions=NO_MENTIONS)
    @tree.command(description='Check monitoring status, resources and API configuration.')
    @app_commands.default_permissions(manage_guild=True)
    async def status(i:discord.Interaction):
        if not await guard(i): return
        m=bot.metrics
        memory=f'{m.rss/1048576:.1f} MiB (sampled peak {m.peak/1048576:.1f} MiB)' if m.rss is not None else 'Awaiting first sample'
        cpu=f'{m.cpu:.1f}% of one logical CPU' if m.cpu is not None else 'Awaiting first sample'
        count=bot.store.rows('SELECT COUNT(*) FROM subs WHERE guild=? AND paused=0',(i.guild_id,))[0][0]
        active,archived=bot.store.rows('SELECT COALESCE(SUM(archived=0),0),COALESCE(SUM(archived=1),0) FROM items')[0]
        embed=discord.Embed(title='DerpBot v0.2.0 — System Status',color=0x248046 if bot.is_ready() else 0xEAB308)
        for label,value in [('RAM',memory),('CPU',cpu),('Uptime',m.uptime()),('Logging',bot.log_mode.title()),('Log storage',f'{log_bytes(ROOT)/1048576:.2f} MiB'),('Active accounts (this server)',str(count)),('History (working / archived)',f'{active} / {archived}'),('Pending retries',str(len(bot.retry))),('YouTube key','Configured' if bot.providers.yt else 'Missing'),('Twitch credentials','Configured' if bot.providers.twid and bot.providers.twsecret else 'Missing'),('Fallback searches today',bot.store.getmeta('search_count','0')+'/80')]:
            embed.add_field(name=label,value=value,inline=True)
        for k,v in bot.health.items(): embed.add_field(name=k,value=str(v)[:300],inline=False)
        embed.set_footer(text='Resource samples every 30 seconds; CPU may exceed 100% on multiple cores.')
        await i.response.send_message(embed=embed,ephemeral=True,allowed_mentions=NO_MENTIONS)
    async def owner_guard(i):
        if not await guard(i): return False
        try:
            app=await bot.application_info()
            owner_id=app.team.owner_id if app.team else app.owner.id
        except Exception:
            await reply(i,'Could not verify application ownership. Try again later.'); return False
        if i.user.id!=owner_id:
            await reply(i,'Only the Discord application owner can change global runtime settings.'); return False
        return True
    @tree.command(description='Set global console and file logging verbosity (owner only).')
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.choices(mode=[app_commands.Choice(name='Normal',value='normal'),app_commands.Choice(name='Verbose',value='verbose'),app_commands.Choice(name='Errors only',value='errors')])
    async def loglevel(i:discord.Interaction,mode:str):
        if not await owner_guard(i): return
        if mode not in LEVELS: return await reply(i,'Invalid logging mode.')
        bot.store.meta('logging_mode',mode); bot.log_mode=mode; set_logging(mode)
        await reply(i,f'Logging mode changed to **{mode}** and saved for future startups.')
    @tree.command(description='Restart DerpBot using its supported launcher (owner only).')
    @app_commands.default_permissions(manage_guild=True)
    async def restart(i:discord.Interaction):
        if not await owner_guard(i): return
        if os.getenv('DERPBOT_RESTART_SUPPORTED')!='1': return await reply(i,'Restart is unavailable without a compatible launcher or hosting supervisor.')
        await reply(i,'Restart requested. DerpBot will finish the current monitoring cycle and restart.')
        async with bot.monitor_lock:
            if bot.restart_requested: return
            bot.restart_requested=True
            log.warning('Owner requested restart')
            await bot.close()
    @tree.command(description='Show creators currently detected as live.')
    async def live(i:discord.Interaction):
        if i.guild_id not in bot.guilds_allowed: return await reply(i,'Server not authorized.')
        lines=[]
        for sub in bot.store.rows('SELECT * FROM subs WHERE guild=? AND paused=0',(i.guild_id,)):
            for item,_ in bot.store.work_items(sub['platform'],sub['source']):
                if item['state']=='live': lines.append(f'**{sub["name"]}** ({sub["platform"]}) — {item["url"]}')
        await reply(i,('\n'.join(lines) or 'No live creators detected.')[:1900])
    @tree.error
    async def on_error(i,error):
        log.error('Command failed: %s',type(error).__name__); await reply(i,'Command failed. Check bot.log or /status.')

def format_config(kind,c):
    channel=f'<#{c["channel"]}>' if c['channel'] else 'Not configured'; role=f'<@&{c["role"]}>' if c['role'] else 'None'
    return f'**{kind}** — {"enabled" if c["enabled"] else "disabled"}\nChannel: {channel}\nRole: {role}\nColor: `#{c["color"]:06X}`\nMessage: {c["message"]}'

if __name__=='__main__':
    token=os.getenv('DISCORD_TOKEN','').strip(); raw=os.getenv('DISCORD_GUILD_IDS','')
    try: guilds={int(x.strip()) for x in raw.split(',') if x.strip()}
    except ValueError: raise SystemExit('DISCORD_GUILD_IDS must contain numeric server IDs.')
    if not token or not guilds: raise SystemExit('Set DISCORD_TOKEN and DISCORD_GUILD_IDS in .env first.')
    bot=Bot(guilds); install_commands(bot); bot.run(token,log_handler=None)
    if bot.restart_requested: raise SystemExit(75)
