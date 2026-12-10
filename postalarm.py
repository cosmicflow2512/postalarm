"""postalarm: X (über RSSHub) und Discord (über DiscordChatExporter) -> Pushover.

Nur Python-Standardbibliothek. Eine Datenbank, eine Zustellwarteschlange, je Quelle ein Thread.
"""
import datetime as dt
import base64
import fcntl
import html
from html.parser import HTMLParser
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import signal
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger('postalarm')
STOP = threading.Event()
CRASHED = threading.Event()
DELIVER_LOCK = threading.Lock()

PUSHOVER_URL = 'https://api.pushover.net/1/messages.json'
DISCORD_EPOCH_MS = 1420070400000
# Pushover-Limits laut https://pushover.net/api
LIMIT_MESSAGE, LIMIT_TITLE, LIMIT_URL, LIMIT_URL_TITLE = 1024, 250, 512, 100
MODES = ('emergency', 'burst', 'high', 'normal')
# DiscordChatExporter-Formate (ExportFormat.cs) -> (CLI-Wert, Dateiendung)
ARCHIVE_FORMATS = {'htmldark': ('HtmlDark', 'html'), 'htmllight': ('HtmlLight', 'html'),
                   'plaintext': ('PlainText', 'txt'), 'json': ('Json', 'json'), 'csv': ('Csv', 'csv')}
# DCE meldet leere Zeiträume als Warnung (Exit 0) und legt trotzdem eine leere Datei an
DCE_EMPTY_MARKER = 'does not contain any messages'
X_KEEP_SEEN = 500
X_ACCOUNT_RE = re.compile(r'^[A-Za-z0-9_]{1,15}$')
# Nur diese Variablen bekommt DiscordChatExporter; Pushover- und X-Zugangsdaten bleiben draußen.
DCE_ENV = ('PATH', 'HOME', 'TZ', 'LANG', 'LC_ALL', 'DISCORD_TOKEN',
           'DOTNET_SYSTEM_GLOBALIZATION_INVARIANT', 'SSL_CERT_FILE', 'SSL_CERT_DIR',
           'HTTPS_PROXY', 'HTTP_PROXY', 'NO_PROXY', 'https_proxy', 'http_proxy', 'no_proxy')


class ConfigError(Exception):
    """Fehler, deren Text keine Geheimnisse enthält und ausgegeben werden darf."""


class PushoverError(Exception):
    def __init__(self, kind, detail=''):
        super().__init__(f'{kind}: {detail}' if detail else kind)
        self.kind = kind  # 'config' | 'quota' | 'message' | 'temporary'
        self.detail = detail


# ================================================================ Konfiguration

def env(*names, default=''):
    """Erster gesetzter Wert; weitere Namen sind Aliase aus tweetalarm/discord-author-watcher."""
    for name in names:
        value = os.getenv(name, '').strip()
        if value:
            return value
    return default


def integer(names, default, minimum, maximum):
    names = (names,) if isinstance(names, str) else names
    raw = env(*names, default=str(default))
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f'{names[0]} muss eine ganze Zahl sein') from None
    if not minimum <= value <= maximum:
        raise ConfigError(f'{names[0]} muss zwischen {minimum} und {maximum} liegen')
    return value


def boolean(names, default=False):
    names = (names,) if isinstance(names, str) else names
    raw = env(*names).lower()
    if not raw:
        return default
    if raw in ('1', 'true', 'yes', 'on'):
        return True
    if raw in ('0', 'false', 'no', 'off'):
        return False
    raise ConfigError(f'{names[0]} muss true oder false sein')


def choice(names, default, options):
    names = (names,) if isinstance(names, str) else names
    value = env(*names, default=default).lower()
    if value not in options:
        raise ConfigError(f'{names[0]} muss einer von {", ".join(options)} sein')
    return value


def ids(name, required=False):
    values = {v.strip() for v in os.getenv(name, '').split(',') if v.strip()}
    if required and not values:
        raise ConfigError(f'{name} fehlt (kommaseparierte numerische IDs)')
    if any(not (v.isascii() and v.isdigit()) or len(v) > 20 for v in values):
        raise ConfigError(f'{name}: nur kommaseparierte numerische IDs erlaubt')
    return values


def secret(*names, required=True):
    value = env(*names)
    raw = next((os.getenv(n, '') for n in names if os.getenv(n, '').strip()), '')
    if required and not value:
        raise ConfigError(f'{names[0]} fehlt')
    if raw and (raw != raw.strip() or any(c in raw for c in '\r\n')):
        raise ConfigError(f'{names[0]} enthält Leerzeichen oder Zeilenumbrüche am Rand')
    return value


def apply_webui_settings():
    """Overlay non-secret WebUI values before the normal environment validation runs."""
    data_dir = Path(os.getenv('DATA_DIR', os.getenv('STATE_DIR', '/data')))
    path = data_dir / 'webui-config.json'
    if not path.exists():
        return
    try:
        settings = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise ConfigError('WebUI-Konfiguration ist nicht lesbar; webui-config.json prüfen') from None
    if not isinstance(settings, dict):
        raise ConfigError('WebUI-Konfiguration hat ein ungültiges Format')

    def section(name):
        value = settings.get(name, {})
        if not isinstance(value, dict):
            raise ConfigError(f'WebUI-Konfiguration: Bereich {name} ist ungültig')
        return value

    def text_list(value, field):
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise ConfigError(f'WebUI-Konfiguration: {field} muss eine Liste von Textwerten sein')
        return ','.join(value)

    x = section('x')
    discord = section('discord')
    gbatemp = section('gbatemp')
    os.environ['X_ACCOUNTS'] = text_list(x.get('accounts', []), 'X-Namen')
    os.environ['ACCOUNTS'] = os.environ['X_ACCOUNTS']
    os.environ['X_ENABLED'] = str(bool(x.get('enabled', False))).lower()
    os.environ['X_MODE'] = str(x.get('mode', 'emergency'))
    os.environ['X_NOTIFY'] = str(bool(x.get('notify', True))).lower()
    os.environ['DISCORD_CHANNEL_IDS'] = text_list(discord.get('channels', []), 'Discord-Kanäle')
    os.environ['DISCORD_USER_IDS'] = text_list(discord.get('users', []), 'Discord-Benutzer')
    os.environ['DISCORD_GUILD_IDS'] = text_list(discord.get('guilds', []), 'Discord-Server')
    os.environ['DISCORD_ENABLED'] = str(bool(discord.get('enabled', False))).lower()
    os.environ['DISCORD_MODE'] = str(discord.get('mode', 'normal'))
    os.environ['DISCORD_NOTIFY'] = str(bool(discord.get('notify', True))).lower()
    os.environ['GBATEMP_THREAD_URLS'] = text_list(gbatemp.get('urls', []), 'GBAtemp-Threads')
    os.environ['GBATEMP_ENABLED'] = str(bool(gbatemp.get('enabled', False))).lower()
    os.environ['GBATEMP_MODE'] = str(gbatemp.get('mode', 'normal'))
    os.environ['GBATEMP_NOTIFY'] = str(bool(gbatemp.get('notify', True))).lower()


    return settings


STATUS = {}
RECENT = []
STATUS_LOCK = threading.Lock()


def matches(rules, targets, message):
    for target in targets:
        rule = rules.get(target, {})
        words = rule.get('words', [])
        if not rule.get('push', True) or (words and not any(w.casefold() in message.casefold() for w in words)):
            return False
    return True


def activity(source, target, message):
    with STATUS_LOCK:
        RECENT.insert(0, [int(time.time()), source, target, message[:160]])
        del RECENT[12:]


def load_config():
    settings = apply_webui_settings() or {}
    cfg = {
        'pushover_token': secret('PUSHOVER_TOKEN', 'PUSHOVER_API_TOKEN'),
        'pushover_user': secret('PUSHOVER_USER', 'PUSHOVER_USER_KEY'),
        'pushover_device': env('PUSHOVER_DEVICE'),
        'pushover_sound': env('PUSHOVER_SOUND'),
        'emergency_retry': integer('EMERGENCY_RETRY', 30, 30, 10800),
        'emergency_expire': integer('EMERGENCY_EXPIRE', 3600, 30, 10800),
        'burst_count': integer('BURST_COUNT', 10, 1, 50),
        'burst_delay': integer('BURST_DELAY', 2, 0, 60),
        'burst_priority': integer('BURST_PRIORITY', 1, -2, 1),
        'fail_threshold': integer('FAIL_ALERT_THRESHOLD', 5, 1, 1000),
        'fail_repeat': integer('FAIL_ALERT_REPEAT_MIN', 60, 1, 10080) * 60,
        'retention_days': integer('SENT_RETENTION_DAYS', 30, 1, 3650),
        'data': Path(env('DATA_DIR', 'STATE_DIR', default='/data')),
        'rules': settings.get('rules', {}),
        'test_on_start': boolean('TEST_ON_START'),
        'notify': {
            'x': boolean('X_NOTIFY', True),
            'discord': boolean('DISCORD_NOTIFY', True),
            'gbatemp': boolean('GBATEMP_NOTIFY', True),
        },
        'webui': {
            'enabled': boolean('WEBUI_ENABLED'),
            'password': secret('WEBUI_PASSWORD', required=False),
            'port': 8080,
        },
    }
    if cfg['webui']['enabled'] and len(cfg['webui']['password']) < 12:
        raise ConfigError('WEBUI_PASSWORD muss mindestens 12 Zeichen lang sein')
    if not cfg['pushover_user'].isalnum() or not cfg['pushover_token'].isalnum():
        raise ConfigError('PUSHOVER_TOKEN/PUSHOVER_USER dürfen nur Buchstaben und Ziffern enthalten')

    # Schalter: X_ENABLED / DISCORD_ENABLED=false deaktiviert eine Quelle, ohne ihre Werte zu löschen
    cfg['x_enabled'] = boolean('X_ENABLED', True)
    cfg['discord_enabled'] = boolean('DISCORD_ENABLED', True)
    accounts = [a.strip().lstrip('@') for a in env('X_ACCOUNTS', 'ACCOUNTS').split(',') if a.strip()]
    if not cfg['x_enabled']:
        accounts = []
    if any(not X_ACCOUNT_RE.match(a) for a in accounts):
        raise ConfigError('X_ACCOUNTS: nur X-Benutzernamen (A-Z, 0-9, _), kommasepariert')
    cfg['x'] = None
    if accounts:
        cfg['x'] = {
            'accounts': list(dict.fromkeys(accounts)),
            'notify': cfg['notify']['x'],
            'mode': choice(('X_MODE', 'MODE'), 'emergency', MODES),
            'interval': integer(('X_POLL_INTERVAL', 'POLL_INTERVAL'), 60, 30, 86400),
            'include_rts': boolean(('X_INCLUDE_RETWEETS', 'INCLUDE_RETWEETS')),
            'include_replies': boolean(('X_INCLUDE_REPLIES', 'INCLUDE_REPLIES')),
            'rsshub_url': env('RSSHUB_URL', default='http://127.0.0.1:1200').rstrip('/'),
            'access_key': env('RSSHUB_ACCESS_KEY', 'ACCESS_KEY'),
            'timeout': integer('X_REQUEST_TIMEOUT', 30, 5, 300),
            'selfheal_after': integer('SELFHEAL_AFTER', 3, 0, 100),
            'selfheal_max': integer('SELFHEAL_MAX_PER_DAY', 3, 0, 100),
            'restart_flag': Path(env('RESTART_FLAG', default='/tmp/postalarm-restart-rsshub')),
        }
        if not urllib.parse.urlsplit(cfg['x']['rsshub_url']).scheme in ('http', 'https'):
            raise ConfigError('RSSHUB_URL muss mit http:// oder https:// beginnen')

    channels = ids('DISCORD_CHANNEL_IDS') if cfg['discord_enabled'] else set()
    cfg['discord'] = None
    if channels:
        secret('DISCORD_TOKEN')
        cfg['discord'] = {
            'channels': channels,
            'users': ids('DISCORD_USER_IDS', True),
            'guilds': ids('DISCORD_GUILD_IDS'),
            'notify': cfg['notify']['discord'],
            'mode': choice('DISCORD_MODE', 'normal', MODES),
            'interval': integer(('DISCORD_POLL_INTERVAL', 'POLL_INTERVAL_SECONDS'), 60, 30, 86400),
            'lookback': integer('INITIAL_LOOKBACK_SECONDS', 0, 0, 30 * 86400),
            'timeout': integer('EXPORT_TIMEOUT_SECONDS', 300, 30, 3600),
            'live': boolean('DISCORD_LIVE'),
            # Rückstand in Fenstern dieser Größe exportieren (verhindert Timeouts nach Pausen)
            'catchup_hours': integer('DISCORD_CATCHUP_HOURS', 2, 1, 168),
            # Nach einem Treffer: für active_duration Sekunden im active_interval abfragen
            'active_interval': integer('DISCORD_ACTIVE_INTERVAL', 600, 30, 86400),
            'active_duration': integer('DISCORD_ACTIVE_DURATION', 7200, 0, 7 * 86400),
            'live_dir': Path(env('DISCORD_ARCHIVE_DIR', default='/archive')),
        }
    elif env('DISCORD_USER_IDS') and cfg['discord_enabled']:
        raise ConfigError('DISCORD_USER_IDS gesetzt, aber DISCORD_CHANNEL_IDS fehlt')
    elif boolean('DISCORD_LIVE') and cfg['discord_enabled']:
        raise ConfigError('DISCORD_LIVE braucht DISCORD_CHANNEL_IDS (schreibt die Überwachungsexporte mit)')

    cfg['gbatemp'] = None
    if boolean('GBATEMP_ENABLED'):
        thread_urls = []
        for value in re.split(r'[\s,]+', env('GBATEMP_THREAD_URLS')):
            if not value:
                continue
            canonical = canonical_gbatemp_thread(value)
            if not canonical:
                raise ConfigError('GBATEMP_THREAD_URLS: nur HTTPS-Threads von gbatemp.net, kommasepariert')
            thread_urls.append(canonical)
        thread_urls = list(dict.fromkeys(thread_urls))
        if not thread_urls:
            raise ConfigError('GBATEMP_ENABLED=true braucht mindestens eine URL in GBATEMP_THREAD_URLS')
        drive_client_id = secret('GOOGLE_DRIVE_CLIENT_ID')
        drive_client_secret = secret('GOOGLE_DRIVE_CLIENT_SECRET')
        drive_refresh_token = secret('GOOGLE_DRIVE_REFRESH_TOKEN')
        cfg['gbatemp'] = {
            'urls': thread_urls,
            'notify': cfg['notify']['gbatemp'],
            'mode': choice('GBATEMP_MODE', 'normal', MODES),
            'interval': integer('GBATEMP_POLL_INTERVAL', 300, 60, 86400),
            'timeout': integer('GBATEMP_REQUEST_TIMEOUT', 30, 5, 300),
            'download_attachments': boolean('GBATEMP_DOWNLOAD_ATTACHMENTS', True),
            'attachment_backfill': boolean('GBATEMP_ATTACHMENT_BACKFILL', False),
            'attachment_max_bytes': integer('GBATEMP_ATTACHMENT_MAX_MB', 100, 1, 500) * 1024 * 1024,
            'drive_client_id': drive_client_id,
            'drive_client_secret': drive_client_secret,
            'drive_refresh_token': drive_refresh_token,
            'drive_folder_id': None,
            'drive_token': None,
            'drive_token_expiry': 0,
        }

    cfg['archive'] = None
    if boolean('DISCORD_ARCHIVE') and cfg['discord_enabled']:
        archive_channels = ids('DISCORD_ARCHIVE_CHANNEL_IDS') or channels
        if not archive_channels:
            raise ConfigError('DISCORD_ARCHIVE: DISCORD_ARCHIVE_CHANNEL_IDS oder DISCORD_CHANNEL_IDS setzen')
        secret('DISCORD_TOKEN')
        since = env('DISCORD_ARCHIVE_SINCE')
        if since:
            try:
                since_dt = dt.datetime.fromisoformat(since)
            except ValueError:
                raise ConfigError('DISCORD_ARCHIVE_SINCE muss ein Datum sein, z. B. 2026-01-01') from None
            if since_dt.tzinfo is None:
                since_dt = since_dt.replace(tzinfo=dt.timezone.utc)
            since = str(snowflake_at(since_dt))
        partition = env('DISCORD_ARCHIVE_PARTITION')
        if partition and not re.fullmatch(r'\d+(kb|mb|gb)?', partition.lower()):
            raise ConfigError('DISCORD_ARCHIVE_PARTITION: Nachrichtenzahl (z. B. 5000) oder Größe (z. B. 20mb)')
        cfg['archive'] = {
            'channels': archive_channels,
            'format': ARCHIVE_FORMATS[choice('DISCORD_ARCHIVE_FORMAT', 'htmldark', tuple(ARCHIVE_FORMATS))],
            'interval': integer('DISCORD_ARCHIVE_INTERVAL_HOURS', 24, 1, 720) * 3600,
            'media': boolean('DISCORD_ARCHIVE_MEDIA'),
            'since': since,
            'partition': partition.lower(),
            'timeout': integer('DISCORD_ARCHIVE_TIMEOUT', 7200, 60, 86400),
            'dir': Path(env('DISCORD_ARCHIVE_DIR', default='/archive')),
        }

    deliberately_off = not cfg['x_enabled'] or not cfg['discord_enabled'] or cfg['webui']['enabled']
    if not cfg['x'] and not cfg['discord'] and not cfg['archive'] and not cfg['gbatemp'] and not deliberately_off:
        raise ConfigError('Keine Quelle konfiguriert: X_ACCOUNTS, DISCORD_CHANNEL_IDS, DISCORD_ARCHIVE oder GBATEMP_THREAD_URLS setzen')
    return cfg


# ================================================================ Weboberfläche

WEBUI_PAGE = r'''<!doctype html>
<html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Postalarm</title><style>
:root{font:15px/1.45 system-ui,-apple-system,sans-serif;color:#172033;background:#f3f6fa}*{box-sizing:border-box}
body{margin:0}.wrap{max-width:980px;margin:28px auto;padding:0 16px}header{margin-bottom:20px}
h1{margin:0 0 4px;font-size:28px}.sub,.hint{color:#5d687c}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:14px}
section{background:white;border:1px solid #dce3ed;border-radius:12px;padding:18px;box-shadow:0 2px 6px #1720330a}
h2{font-size:19px;margin:0 0 14px}.checks{display:flex;flex-wrap:wrap;gap:14px;margin:0 0 14px}
label{display:block;font-weight:650;margin:10px 0 5px}label.check{display:flex;align-items:center;gap:7px;margin:0;font-weight:550}
input[type=checkbox]{width:17px;height:17px;accent-color:#245a95}textarea,select{width:100%;padding:10px;border:1px solid #c8d2df;border-radius:7px;background:#fff;font:inherit}
textarea{min-height:84px;resize:vertical}select{height:42px}.hint{font-size:12px;margin:5px 0 0}
.footer{display:flex;align-items:center;gap:14px;margin:16px 0}.save{border:0;border-radius:8px;padding:11px 20px;background:#245a95;color:white;font:inherit;font-weight:700;cursor:pointer}
.save:hover{background:#1b4779}#status{font-weight:600}.note{margin-top:16px;padding:12px 14px;background:#eaf1f9;border-radius:8px;color:#42536d;font-size:13px}
.panel{margin:16px 0}.row{display:grid;grid-template-columns:minmax(0,1fr) 90px minmax(0,1fr);gap:12px;align-items:center;padding:12px 0;border-top:1px solid #e6ebf2;overflow-wrap:anywhere}.row input[type=text]{width:100%;padding:10px;border:1px solid #c8d2df;border-radius:7px;font:inherit}#feed div,#workers div{padding:8px 0;border-top:1px solid #edf1f6;overflow-wrap:anywhere}#summary{color:#13665c;font-weight:700;margin-bottom:12px}summary{cursor:pointer;font-weight:650;margin-top:10px}@media(max-width:600px){.row{grid-template-columns:1fr 84px}.row input[type=text]{grid-column:1/-1}}</style></head><body><main class="wrap"><header><h1>Postalarm</h1><div class="sub">Quellen, IDs und Pushover-Meldungen verwalten</div></header>
<section class="panel"><h2>Übersicht</h2><div id="summary">Lade Status …</div><div id="workers"></div><details><summary>Letzte Beiträge</summary><div id="feed"></div></details></section><div class="grid">
<section><h2>X / Twitter</h2><div class="checks"><label class="check"><input id="x-enabled" type="checkbox"> Überwachung aktiv</label><label class="check"><input id="x-notify" type="checkbox"> Pushover bei neuen Tweets</label></div>
<label for="x-accounts">Benutzernamen</label><textarea id="x-accounts" placeholder="name1&#10;name2"></textarea><p class="hint">Mit oder ohne @, ein Name pro Zeile oder durch Komma getrennt.</p>
<label for="x-mode">Alarmmodus</label><select id="x-mode"></select></section>
<section><h2>Discord</h2><div class="checks"><label class="check"><input id="discord-enabled" type="checkbox"> Überwachung aktiv</label><label class="check"><input id="discord-notify" type="checkbox"> Pushover bei Treffern</label></div>
<label for="discord-channels">Channel- und Thread-IDs</label><textarea id="discord-channels" placeholder="123456789012345678"></textarea>
<label for="discord-users">Benutzer-IDs, deren Nachrichten zählen</label><textarea id="discord-users" placeholder="123456789012345678"></textarea>
<label for="discord-guilds">Server-IDs (optional)</label><textarea id="discord-guilds" placeholder="leer = alle Server"></textarea><label for="discord-mode">Alarmmodus</label><select id="discord-mode"></select></section>
<section><h2>GBAtemp</h2><div class="checks"><label class="check"><input id="gbatemp-enabled" type="checkbox"> Überwachung aktiv</label><label class="check"><input id="gbatemp-notify" type="checkbox"> Pushover bei neuen und bearbeiteten Beiträgen</label></div>
<label for="gbatemp-urls">Thread-URLs</label><textarea id="gbatemp-urls" placeholder="https://gbatemp.net/threads/beispiel.123456/"></textarea><p class="hint">Nur öffentliche Threads. Erstabruf ohne Alarm; Änderungen und Anhang-Links werden danach ebenfalls erkannt.</p>
<label for="gbatemp-mode">Alarmmodus</label><select id="gbatemp-mode"></select></section>
</div><section class="panel"><h2>Pushover-Regeln</h2><p>Der Pushover-Schalter der Plattform hat Vorrang. Leer lassen für alle Beiträge oder Suchbegriffe mit Komma trennen. Bei Discord müssen Kanal und Benutzer passen.</p><div id="rules"></div></section><div class="note">Discord-Token, X-Cookie, Google-OAuth und Pushover-Schlüssel bleiben in den maskierten Unraid-Feldern. Fehler- und Wiederherstellungsmeldungen bei Ausfällen bleiben aktiv; die Schalter hier betreffen neue Inhalte.</div>
<div class="footer"><button class="save" id="save">Einstellungen speichern</button><span id="status" role="status"></span></div></main>
<script>
const csrf='__CSRF__';const modes=['normal','high','emergency','burst'];
for(const id of ['x-mode','discord-mode','gbatemp-mode']){const el=document.getElementById(id);for(const mode of modes){const o=document.createElement('option');o.value=mode;o.textContent=mode;el.append(o)}}
function split(id){return document.getElementById(id).value.split(/[\n,]+/).map(x=>x.trim()).filter(Boolean)}
function join(id,values){document.getElementById(id).value=(values||[]).join('\n')}
function set(id,value){document.getElementById(id).checked=!!value}
const el=id=>document.getElementById(id);
const fields={'x-accounts':'x','discord-channels':'channel','discord-users':'user','gbatemp-urls':'thread'};
const names={x:'X',channel:'Kanal',user:'Nutzer',thread:'Thread',discord:'Discord',gbatemp:'GBAtemp',archive:'Discord-Archiv'};
let rules={},ready=false;
el('save').disabled=true;
function render(){
 const list=el('rules');list.replaceChildren();
 for(const [field,prefix] of Object.entries(fields)){
 const targets=split(field).map(t=>prefix==='x'?t.replace(/^@+/,''):prefix==='thread'?t.replace(/^https:\/\/www\./i,'https://').replace(/^(https:\/\/gbatemp\.net\/threads\/[^/?#]+\.\d+)(?:[/?#].*)?$/,'$1/'):t);
 for(const target of new Set(targets)){
 const key=prefix+':'+target, rule=rules[key]??={push:true,words:[]};
 const row=document.createElement('div'),title=document.createElement('strong'),toggle=document.createElement('label'),check=document.createElement('input'),words=document.createElement('input');
 row.className='row';title.textContent=names[prefix]+' · '+target;
 toggle.className='check';check.type='checkbox';check.checked=rule.push;check.onchange=()=>rule.push=check.checked;toggle.append(check,'Push');
 words.type='text';words.placeholder='Alle Beiträge';words.setAttribute('aria-label','Suchbegriffe für '+target);words.value=rule.words.join(', ');words.oninput=()=>rule.words=words.value.split(',').map(w=>w.trim()).filter(Boolean);
 row.append(title,toggle,words);list.append(row)
 }}
 if(!list.childElementCount)list.textContent='Trage oben einen Namen, eine ID oder einen Thread ein.';
}
for(const field of Object.keys(fields))el(field).oninput=render;
function lines(id,values){el(id).replaceChildren(...values.map(v=>{const d=document.createElement('div');d.textContent=v;return d}))}
const stamp=t=>new Date(t*1000).toLocaleString('de-DE');
async function refresh(){try{
 const r=await fetch('/api/status');if(!r.ok)throw Error();const d=await r.json();
 el('summary').textContent=d.sent+' zugestellt in 24 h · '+d.pending+' ausstehend';
 lines('workers',Object.entries(d.workers).map(([k,[state,t]])=>names[k]+' · '+state+' · '+stamp(t)));
 lines('feed',d.recent.length?d.recent.map(([t,s,a,m])=>stamp(t)+' · '+s+' · '+a+' — '+m):['Seit dem Start keine neuen Beiträge.'])
}catch{el('summary').textContent='Status nicht erreichbar'}}
refresh();setInterval(refresh,15000);
async function load(){const r=await fetch('/api/config',{cache:'no-store'});if(!r.ok)throw Error('Konfiguration konnte nicht geladen werden');const c=await r.json();
for(const s of ['x','discord','gbatemp']){set(s+'-enabled',c[s].enabled);set(s+'-notify',c[s].notify);document.getElementById(s+'-mode').value=c[s].mode}
join('x-accounts',c.x.accounts);join('discord-channels',c.discord.channels);join('discord-users',c.discord.users);join('discord-guilds',c.discord.guilds);join('gbatemp-urls',c.gbatemp.urls);rules=c.rules||{};render();el('save').disabled=false}
document.getElementById('save').addEventListener('click',async()=>{const status=document.getElementById('status');status.textContent='Speichere …';
const body={rules,x:{enabled:document.getElementById('x-enabled').checked,notify:document.getElementById('x-notify').checked,mode:document.getElementById('x-mode').value,accounts:split('x-accounts')},
discord:{enabled:document.getElementById('discord-enabled').checked,notify:document.getElementById('discord-notify').checked,mode:document.getElementById('discord-mode').value,channels:split('discord-channels'),users:split('discord-users'),guilds:split('discord-guilds')},
gbatemp:{enabled:document.getElementById('gbatemp-enabled').checked,notify:document.getElementById('gbatemp-notify').checked,mode:document.getElementById('gbatemp-mode').value,urls:split('gbatemp-urls')}};
try{const r=await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json','X-Postalarm-CSRF':csrf},body:JSON.stringify(body)});const result=await r.json();if(!r.ok)throw Error(result.error||'Speichern fehlgeschlagen');status.textContent='Gespeichert. Lade neu …';el('save').disabled=true;setTimeout(()=>location.reload(),3500)}catch(e){status.textContent=e.message}});
load().catch(e=>document.getElementById('status').textContent=e.message);
</script></body></html>'''


def _webui_list(value, field):
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ConfigError(f'{field}: bitte Werte als Liste eintragen')
    return list(dict.fromkeys(item.strip() for item in value if item.strip()))


def validate_webui_settings(value):
    if not isinstance(value, dict):
        raise ConfigError('Ungültige Konfiguration')
    result = {}
    for name in ('x', 'discord', 'gbatemp'):
        section = value.get(name)
        if not isinstance(section, dict):
            raise ConfigError(f'{name}: Bereich fehlt')
        if not isinstance(section.get('enabled'), bool) or not isinstance(section.get('notify'), bool):
            raise ConfigError(f'{name}: Überwachung und Pushover müssen an oder aus sein')
        mode = section.get('mode')
        if mode not in MODES:
            raise ConfigError(f'{name}: ungültiger Alarmmodus')
        result[name] = {'enabled': section['enabled'], 'notify': section['notify'], 'mode': mode}

    accounts = [name.lstrip('@') for name in _webui_list(value['x'].get('accounts'), 'X-Namen')]
    if len(accounts) > 200 or any(not X_ACCOUNT_RE.fullmatch(name) for name in accounts):
        raise ConfigError('X-Namen: A–Z, 0–9 und _; maximal 200 Namen')
    if result['x']['enabled'] and not accounts:
        raise ConfigError('X-Überwachung ist aktiv, aber es ist kein Benutzername eingetragen')
    result['x']['accounts'] = list(dict.fromkeys(accounts))

    discord = value['discord']
    for field in ('channels', 'users', 'guilds'):
        items = _webui_list(discord.get(field), f'Discord-{field}')
        if len(items) > 500 or any(not (item.isascii() and item.isdigit()) or len(item) > 20 for item in items):
            raise ConfigError(f'Discord-{field}: nur numerische IDs bis 20 Stellen, maximal 500')
        result['discord'][field] = items
    if result['discord']['enabled'] and not result['discord']['channels']:
        raise ConfigError('Discord-Überwachung ist aktiv, aber es ist keine Channel-ID eingetragen')
    if result['discord']['enabled'] and not result['discord']['users']:
        raise ConfigError('Discord-Überwachung braucht mindestens eine Benutzer-ID')

    urls = []
    for url in _webui_list(value['gbatemp'].get('urls'), 'GBAtemp-Threads'):
        canonical = canonical_gbatemp_thread(url)
        if not canonical:
            raise ConfigError('GBAtemp: nur HTTPS-Thread-URLs von gbatemp.net')
        urls.append(canonical)
    if len(urls) > 100:
        raise ConfigError('GBAtemp: maximal 100 Threads')
    if result['gbatemp']['enabled'] and not urls:
        raise ConfigError('GBAtemp-Überwachung ist aktiv, aber es ist keine Thread-URL eingetragen')
    result['gbatemp']['urls'] = list(dict.fromkeys(urls))
    rules = value.get('rules', {})
    if not isinstance(rules, dict):
        raise ConfigError('Regeln ungültig')
    result['rules'] = {}
    for prefix, items in [('x', accounts), ('channel', result['discord']['channels']),
                          ('user', result['discord']['users']), ('thread', urls)]:
        for item in items:
            key = prefix + ':' + item
            if key not in rules:
                continue
            rule = rules[key]
            if not isinstance(rule, dict) or type(rule.get('push')) is not bool:
                raise ConfigError('Pushover-Regel ungültig')
            words = _webui_list(rule.get('words'), 'Suchbegriffe')
            if len(words) > 30 or any(len(w) > 100 for w in words):
                raise ConfigError('Maximal 30 Suchbegriffe mit je 100 Zeichen')
            result['rules'][key] = {'push': rule['push'], 'words': words}
    return result


def webui_config_data(cfg):
    def values_from_env(name):
        return [v.strip() for v in re.split(r'[\s,]+', env(name)) if v.strip()]

    x = cfg['x']
    discord = cfg['discord']
    gbatemp = cfg['gbatemp']
    accounts = x['accounts'] if x else list(dict.fromkeys(
        [a.lstrip('@') for a in values_from_env('X_ACCOUNTS') + values_from_env('ACCOUNTS')]))
    channels = sorted(discord['channels']) if discord else values_from_env('DISCORD_CHANNEL_IDS')
    users = sorted(discord['users']) if discord else values_from_env('DISCORD_USER_IDS')
    guilds = sorted(discord['guilds']) if discord else values_from_env('DISCORD_GUILD_IDS')
    urls = gbatemp['urls'] if gbatemp else values_from_env('GBATEMP_THREAD_URLS')
    return {
        'x': {'enabled': cfg['x_enabled'] and bool(accounts), 'notify': cfg['notify']['x'],
              'mode': x['mode'] if x else choice(('X_MODE', 'MODE'), 'emergency', MODES),
              'accounts': accounts},
        'discord': {'enabled': cfg['discord_enabled'] and bool(channels), 'notify': cfg['notify']['discord'],
                    'mode': discord['mode'] if discord else choice('DISCORD_MODE', 'normal', MODES),
                    'channels': channels, 'users': users, 'guilds': guilds},
        'gbatemp': {'enabled': bool(gbatemp), 'notify': cfg['notify']['gbatemp'],
                    'mode': gbatemp['mode'] if gbatemp else choice('GBATEMP_MODE', 'normal', MODES),
                    'urls': urls},
    }


def store_webui_settings(path, settings):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    with open(temp, 'w', encoding='utf-8') as output:
        os.chmod(temp, 0o600)
        json.dump(settings, output, ensure_ascii=False, indent=2)
        output.write('\n')
        output.flush()
        os.fsync(output.fileno())
    os.replace(temp, path)


def start_webui(cfg):
    if not cfg['webui']['enabled']:
        return None
    data = webui_config_data(cfg)
    data['rules'] = cfg['rules']
    csrf_token = secrets.token_urlsafe(32)
    password = cfg['webui']['password']

    class Handler(BaseHTTPRequestHandler):
        def _auth(self):
            value = self.headers.get('Authorization', '')
            try:
                scheme, encoded = value.split(' ', 1)
                credentials = base64.b64decode(encoded, validate=True).decode('utf-8')
                _, supplied = credentials.split(':', 1)
            except (ValueError, UnicodeDecodeError):
                supplied = ''
                scheme = ''
            if scheme.lower() == 'basic' and hmac.compare_digest(supplied, password):
                return True
            self.send_response(401)
            self.send_header('WWW-Authenticate', 'Basic realm="Postalarm", charset="UTF-8"')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return False

        def _send(self, status, content_type, body):
            encoded = body.encode('utf-8') if isinstance(body, str) else body
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(encoded)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.end_headers()
            self.wfile.write(encoded)

        def _json(self, status, value):
            self._send(status, 'application/json; charset=utf-8', json.dumps(value, ensure_ascii=False))

        def do_GET(self):
            if not self._auth():
                return
            route = urllib.parse.urlsplit(self.path).path
            if route == '/':
                self._send(200, 'text/html; charset=utf-8', WEBUI_PAGE.replace('__CSRF__', csrf_token))
            elif route == '/api/status':
                with STATUS_LOCK:
                    snapshot = {'workers': STATUS.copy(), 'recent': RECENT.copy()}
                with sqlite3.connect(cfg['data'] / 'postalarm.sqlite3') as db:
                    snapshot['pending'] = db.execute('SELECT count(*) FROM pending').fetchone()[0]
                    snapshot['sent'] = db.execute('SELECT count(*) FROM sent WHERE ts>=?', (int(time.time())-86400,)).fetchone()[0]
                self._json(200, snapshot)
            elif route == '/api/config':
                self._json(200, data)
            else:
                self._json(404, {'error': 'Nicht gefunden'})

        def do_POST(self):
            if not self._auth():
                return
            route = urllib.parse.urlsplit(self.path).path
            if route != '/api/config':
                self._json(404, {'error': 'Nicht gefunden'})
                return
            origin = self.headers.get('Origin')
            if origin and urllib.parse.urlsplit(origin).netloc != self.headers.get('Host'):
                self._json(403, {'error': 'Anfrage muss von dieser Weboberfläche kommen'})
                return
            if not hmac.compare_digest(self.headers.get('X-Postalarm-CSRF', ''), csrf_token):
                self._json(403, {'error': 'Ungültiger Sitzungsschutz; Seite neu laden'})
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if length < 1 or length > 65536:
                    raise ConfigError('Ungültige Anfragegröße')
                payload = json.loads(self.rfile.read(length))
                settings = validate_webui_settings(payload)
                store_webui_settings(cfg['data'] / 'webui-config.json', settings)
            except (ValueError, ConfigError, OSError) as exc:
                self._json(400, {'error': str(exc) or 'Ungültige Anfrage'})
                return
            self._json(202, {'ok': True, 'restart': True})
            threading.Timer(1.0, lambda: os.execv(sys.executable, [sys.executable, os.path.abspath(__file__)])).start()

        def log_message(self, fmt, *args):
            log.info('WebUI %s - %s', self.address_string(), fmt % args)

    try:
        server = ThreadingHTTPServer(('0.0.0.0', cfg['webui']['port']), Handler)
    except OSError as exc:
        raise ConfigError(f'WebUI-Port {cfg["webui"]["port"]} kann nicht geöffnet werden ({type(exc).__name__})') from None
    thread = threading.Thread(target=server.serve_forever, name='webui', daemon=True)
    thread.start()
    log.info('WebUI läuft auf Port %d; Passwortschutz ist aktiv', cfg['webui']['port'])
    return server


# ================================================================ Hilfsfunktionen

def snowflake_at(when):
    return max(int(when.timestamp() * 1000) - DISCORD_EPOCH_MS, 0) << 22


def redact(text, secrets):
    for value in secrets:
        if value and len(value) >= 6:
            text = text.replace(value, '***')
    return text


def clip(text, limit):
    text = str(text)
    return text if len(text) <= limit else text[:limit - 1] + '…'


def clean(text):
    text = re.sub(r'<br\s*/?>', '\n', text or '', flags=re.I)
    text = re.sub(r'<[^>]+>', '', text)
    return html.unescape(text).strip()


# ================================================================ Datenbank

def database(path):
    db = sqlite3.connect(path, timeout=30, check_same_thread=False)
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA synchronous=NORMAL')
    db.executescript('''
        CREATE TABLE IF NOT EXISTS pending (id TEXT PRIMARY KEY, source TEXT NOT NULL,
            payload TEXT NOT NULL, progress INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS sent (id TEXT PRIMARY KEY, source TEXT NOT NULL, ts INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS rejected (id TEXT PRIMARY KEY, reason TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS cursors (channel TEXT PRIMARY KEY, after TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS x_seen (account TEXT NOT NULL, id TEXT NOT NULL, ts INTEGER NOT NULL,
            PRIMARY KEY (account, id));
        CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS gbatemp_threads (url TEXT PRIMARY KEY, last_post_id TEXT NOT NULL,
            file_id TEXT NOT NULL, title TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS gbatemp_post_versions (
            url TEXT NOT NULL, post_id TEXT NOT NULL, revision INTEGER NOT NULL,
            digest TEXT NOT NULL, observed_at TEXT NOT NULL, payload TEXT NOT NULL,
            PRIMARY KEY (url, post_id, revision));
        CREATE TABLE IF NOT EXISTS gbatemp_sync (
            url TEXT PRIMARY KEY, digest TEXT NOT NULL DEFAULT '',
            history_file_id TEXT NOT NULL DEFAULT '', history_digest TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS gbatemp_attachments (
            id TEXT PRIMARY KEY, thread_url TEXT NOT NULL, post_id TEXT NOT NULL,
            payload TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            retry_at INTEGER NOT NULL DEFAULT 0, drive_id TEXT NOT NULL DEFAULT '',
            sha256 TEXT NOT NULL DEFAULT '', filename TEXT NOT NULL DEFAULT '');
    ''')
    db.commit()
    return db


def kv_get(db, key, default=None):
    row = db.execute('SELECT value FROM kv WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else default


def kv_set(db, key, value):
    with db:
        db.execute('INSERT OR REPLACE INTO kv VALUES (?,?)', (key, json.dumps(value)))


def known(db, item_id):
    return db.execute('SELECT 1 FROM sent WHERE id=? UNION ALL SELECT 1 FROM rejected WHERE id=? '
                      'UNION ALL SELECT 1 FROM pending WHERE id=?', (item_id, item_id, item_id)).fetchone()


def enqueue(db, item_id, source, payload):
    cur = db.execute('INSERT OR IGNORE INTO pending (id, source, payload) VALUES (?,?,?)',
                     (item_id, source, json.dumps(payload)))
    return cur.rowcount


def prune(db, retention_days):
    """Discord-IDs nur entfernen, wenn älter als die Aufbewahrung UND hinter jedem Kanal-Cursor.

    Exporte liefern nur Nachrichten nach dem Cursor, solche IDs kommen also nie wieder.
    X-Duplikatschutz läuft über x_seen (begrenzt je Account), sent dort ist nur Protokoll.
    """
    cutoff = snowflake_at(dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=retention_days))
    for (after,) in db.execute('SELECT after FROM cursors').fetchall():
        if after.isdigit():
            cutoff = min(cutoff, int(after) + 1)
        else:
            try:
                cutoff = min(cutoff, snowflake_at(dt.datetime.fromisoformat(after)))
            except ValueError:
                return 0
    old = int(time.time()) - retention_days * 86400
    with db:
        removed = db.execute("DELETE FROM sent WHERE source='discord' AND "
                             "CAST(substr(id, 9) AS INTEGER) < ?", (cutoff,)).rowcount
        removed += db.execute("DELETE FROM sent WHERE source='x' AND ts < ?", (old,)).rowcount
        removed += db.execute("DELETE FROM rejected WHERE id LIKE 'discord:%' AND "
                              "CAST(substr(id, 9) AS INTEGER) < ?", (cutoff,)).rowcount
    if removed:
        log.info('%d alte Zustelleinträge entfernt', removed)
    return removed


# ================================================================ Pushover

def push(cfg, fields):
    data = {'token': cfg['pushover_token'], 'user': cfg['pushover_user'], **fields}
    if cfg['pushover_device']:
        data.setdefault('device', cfg['pushover_device'])
    if cfg['pushover_sound']:
        data.setdefault('sound', cfg['pushover_sound'])
    data['title'] = clip(data.get('title', 'postalarm'), LIMIT_TITLE)
    data['message'] = clip(data.get('message') or '-', LIMIT_MESSAGE)
    if 'url' in data and len(data['url']) > LIMIT_URL:
        data.pop('url')
        data.pop('url_title', None)
    if 'url_title' in data:
        data['url_title'] = clip(data['url_title'], LIMIT_URL_TITLE)
    request = urllib.request.Request(PUSHOVER_URL, data=urllib.parse.urlencode(data).encode(),
                                     headers={'User-Agent': 'postalarm'})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = json.loads(response.read() or b'{}')
    except urllib.error.HTTPError as err:
        try:
            body = json.loads(err.read() or b'{}')
        except ValueError:
            body = {}
        detail = '; '.join(str(e) for e in body.get('errors', []))[:300]
        if err.code == 429:
            raise PushoverError('quota', 'Monatslimit erreicht') from None
        if 400 <= err.code < 500:
            # Ungültiges Token/Empfänger betrifft alle Nachrichten -> Warteschlange behalten.
            kind = 'config' if ('token' in body or 'user' in body) else 'message'
            raise PushoverError(kind, detail or f'HTTP {err.code}') from None
        raise PushoverError('temporary', f'HTTP {err.code}') from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as err:
        raise PushoverError('temporary', type(err).__name__) from None
    if body.get('status') != 1:
        raise PushoverError('temporary', 'unerwartete Antwort')
    return body


def alert_messages(cfg, mode, payload, start=0):
    """Pushover-Aufrufe für einen Treffer je nach Modus; ab `start` (für fortgesetzte Bursts)."""
    base = {'title': payload['title'], 'message': payload['message'],
            'url': payload['url'], 'url_title': payload['url_title']}
    if mode == 'emergency':
        return [{**base, 'priority': 2, 'retry': cfg['emergency_retry'],
                 'expire': cfg['emergency_expire'], 'tags': f"postalarm,{payload['source']}"}][start:]
    if mode == 'burst':
        n = cfg['burst_count']
        return [{**base, 'title': f"{payload['title']} ({i + 1}/{n})", 'priority': cfg['burst_priority']}
                for i in range(start, n)]
    return [{**base, 'priority': 1 if mode == 'high' else 0}][start:]


def source_mode(cfg, source):
    return (cfg.get(source) or {}).get('mode', 'normal')


def deliver(db, cfg, sender=push):
    """Arbeitet die Warteschlange ab. Gibt False zurück, wenn ein Wiederholungsversuch nötig ist."""
    with DELIVER_LOCK:
        rows = db.execute('SELECT id, source, payload, progress FROM pending ORDER BY rowid').fetchall()
        for item_id, source, raw, progress in rows:
            payload = json.loads(raw)
            mode = source_mode(cfg, source)
            try:
                for offset, fields in enumerate(alert_messages(cfg, mode, payload, progress)):
                    if offset and mode == 'burst':
                        if STOP.wait(cfg['burst_delay']):
                            return False
                    sender(cfg, fields)
                    progress += 1
                    with db:
                        db.execute('UPDATE pending SET progress=? WHERE id=?', (progress, item_id))
            except PushoverError as err:
                if err.kind == 'message':
                    # Einzelne unzustellbare Nachricht darf die Warteschlange nicht blockieren.
                    with db:
                        db.execute('INSERT OR IGNORE INTO rejected VALUES (?,?)', (item_id, err.detail))
                        db.execute('DELETE FROM pending WHERE id=?', (item_id,))
                    log.error('Pushover lehnt %s dauerhaft ab: %s', item_id, err.detail)
                    continue
                log.error('Pushover-Zustellung pausiert (%s); Warteschlange bleibt erhalten', err)
                return False
            with db:
                db.execute('INSERT OR IGNORE INTO sent VALUES (?,?,?)', (item_id, source, int(time.time())))
                db.execute('DELETE FROM pending WHERE id=?', (item_id,))
            log.info('Alarm zugestellt %s (Modus %s)', item_id, mode)
    return True


def notify(cfg, title, message, priority=0):
    """Statusmeldungen (Störung, Selbstheilung) best effort, ohne Warteschlange."""
    try:
        push(cfg, {'title': title, 'message': message, 'priority': priority})
    except PushoverError as err:
        log.error('Statusmeldung nicht zugestellt (%s)', err)


class FailureTracker:
    """Störungsalarm, wenn eine Quelle (Account/Kanal) mehrfach in Folge ausfällt."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.fails = {}
        self.last_alert = {}

    def failed(self, key, error):
        n = self.fails[key] = self.fails.get(key, 0) + 1
        now = time.time()
        if n >= self.cfg['fail_threshold'] and now - self.last_alert.get(key, 0) > self.cfg['fail_repeat']:
            notify(self.cfg, 'postalarm: Quelle gestört', f'{key}: {n} Fehlversuche in Folge.\n{error}', 1)
            self.last_alert[key] = now
        return n

    def ok(self, key):
        if self.fails.get(key, 0) >= self.cfg['fail_threshold']:
            notify(self.cfg, 'postalarm: Quelle wieder ok', f'{key} wird wieder gelesen.')
        self.fails[key] = 0
        self.last_alert.pop(key, None)


# ================================================================ X über RSSHub

def x_feed_url(x, account):
    flags = (f"includeRts={'true' if x['include_rts'] else 'false'}&"
             f"includeReplies={'true' if x['include_replies'] else 'false'}")
    query = {'format': 'json'}
    if x['access_key']:
        query['key'] = x['access_key']
    return f"{x['rsshub_url']}/twitter/user/{urllib.parse.quote(account)}/{flags}?{urllib.parse.urlencode(query)}"


def rsshub_error(body):
    """Fehlermeldung aus der RSSHub-Fehlerseite ziehen (<code class="... details ...">)."""
    match = re.search(r'<code[^>]*\bdetails\b[^>]*>(.*?)</code>', body or '', re.S | re.I)
    if match:
        return clean(match.group(1))[:600]
    return clean(re.sub(r'<(script|style)[^>]*>.*?</\1>', '', body or '', flags=re.S | re.I))[:300]


def fetch_x(x, account):
    request = urllib.request.Request(x_feed_url(x, account), headers={'User-Agent': 'postalarm'})
    try:
        with urllib.request.urlopen(request, timeout=x['timeout']) as response:
            doc = json.loads(response.read())
    except urllib.error.HTTPError as err:
        raise RuntimeError(f'HTTP {err.code}: {rsshub_error(err.read().decode("utf-8", "replace"))}') from None
    except urllib.error.URLError as err:
        raise RuntimeError(f'RSSHub nicht erreichbar ({type(err.reason).__name__})') from None
    except ValueError:
        raise RuntimeError('RSSHub lieferte kein gültiges JSON') from None
    items = doc.get('items')
    if not isinstance(items, list):
        raise RuntimeError('RSSHub-Antwort ohne items')
    return [i for i in items if isinstance(i, dict) and (i.get('id') or i.get('url'))]


def item_id(item):
    return str(item.get('id') or item.get('url'))


def ingest_x(db, account, items, send_alerts=True, rules=None):
    """Neue Tweets einreihen. Erstlauf je Account markiert nur als gesehen."""
    now = int(time.time())
    first = not kv_get(db, f'x_init:{account}')
    count = 0
    with db:
        new = [i for i in items
               if not db.execute('SELECT 1 FROM x_seen WHERE account=? AND id=?', (account, item_id(i))).fetchone()]
        for item in reversed(new):  # Feeds sind neueste zuerst -> älteste zuerst alarmieren
            tid = item_id(item)
            db.execute('INSERT OR IGNORE INTO x_seen VALUES (?,?,?)', (account, tid, now))
            if first:
                continue
            payload = {'source': 'x', 'title': f'@{account} hat getwittert',
                       'message': clean(item.get('content_html') or item.get('content_text') or item.get('title')),
                       'url': item.get('url') or f'https://x.com/{account}', 'url_title': 'Tweet öffnen'}
            activity('X', '@' + account, payload['message'])
            if not send_alerts or not matches(rules or {}, ['x:' + account], payload['message']):
                continue
            count += enqueue(db, f'x:{account}:{tid}', 'x', payload)
        db.execute('DELETE FROM x_seen WHERE account=? AND id NOT IN (SELECT id FROM x_seen WHERE account=? '
                   'ORDER BY ts DESC, rowid DESC LIMIT ?)', (account, account, X_KEEP_SEEN))
    if first:
        kv_set(db, f'x_init:{account}', True)
        log.info('@%s: Erstlauf, %d bestehende Tweets als gesehen markiert', account, len(new))
    return count


def maybe_selfheal(db, cfg, account, fails, error):
    """Nach mehreren Twitter-API-404 RSSHub neu starten lassen (frische GraphQL-Query-IDs)."""
    x = cfg['x']
    if x['selfheal_after'] <= 0 or 'Twitter API error: 404' not in str(error) or fails % x['selfheal_after']:
        return False
    now = time.time()
    history = [t for t in kv_get(db, 'selfheal', []) if now - t < 86400]
    if len(history) >= x['selfheal_max']:
        log.warning('Selbstheilung übersprungen: Limit %d/24h erreicht', x['selfheal_max'])
        return False
    try:
        x['restart_flag'].touch()
    except OSError as err:
        log.error('Restart-Flag nicht schreibbar: %s', err)
        return False
    history.append(now)
    kv_set(db, 'selfheal', history)
    log.warning('@%s: %d x 404 in Folge, starte RSSHub neu (%d/%d in 24h)',
                account, fails, len(history), x['selfheal_max'])
    notify(cfg, 'postalarm: Selbstheilung', f'@{account}: {fails} x Twitter-API-404. RSSHub wird neu '
           f'gestartet ({len(history)}/{x["selfheal_max"]} in 24 h).')
    return True


def poll_x(db, cfg, tracker):
    ok = True
    for account in cfg['x']['accounts']:
        if STOP.is_set():
            break
        key = f'X @{account}'
        try:
            count = ingest_x(db, account, fetch_x(cfg['x'], account), cfg['x']['notify'], cfg.get('rules'))
            tracker.ok(key)
            log.log(logging.INFO if count else logging.DEBUG, '@%s: %d neue Tweets', account, count)
        except Exception as exc:
            ok = False
            message = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
            fails = tracker.failed(key, message)
            log.warning('@%s: Abruf fehlgeschlagen (%d in Folge): %s', account, fails, message)
            maybe_selfheal(db, cfg, account, fails, message)
    return ok


# ================================================================ Discord über DiscordChatExporter

def dce_env():
    env_ = {k: os.environ[k] for k in DCE_ENV if k in os.environ}
    env_['FUCK_RUSSIA'] = 'true'  # DCE-Option: Konsolenbanner unterdrücken
    return env_


def dce_error(stderr):
    """Aussagekräftige Fehlerzeilen aus der DCE-Ausgabe: ohne Stacktrace ("at ..."), Token geschwärzt."""
    lines = [line.strip() for line in stderr.splitlines()]
    lines = [line for line in lines if line and not line.startswith('at ') and not line.startswith('---')]
    if not lines:
        return 'keine Ausgabe'
    # Exception-Zeilen bevorzugen, sonst die letzten Zeilen
    picked = [line for line in lines if 'exception' in line.lower() or 'error' in line.lower()] or lines
    return redact(' | '.join(dict.fromkeys(picked[-3:])), [os.getenv('DISCORD_TOKEN', '')])[:500]


def run_dce(args, timeout, stderr_path):
    command = [os.getenv('DCE_EXECUTABLE', '/opt/dce/DiscordChatExporter.Cli'), *args]
    with open(stderr_path, 'wb') as stderr:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=stderr, env=dce_env(), start_new_session=True)
        deadline = time.monotonic() + timeout
        while True:
            try:
                return proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                if STOP.is_set() or time.monotonic() > deadline:
                    proc.kill()
                    proc.wait()
                    raise TimeoutError('Export abgebrochen' if STOP.is_set() else 'Export-Timeout') from None


def export(channel, after, workdir, timeout=300, before=None):
    workdir = Path(workdir)
    output, errors = workdir / 'messages.json', workdir / 'stderr.log'
    # Token nur über die Umgebung, nie als Argument (sichtbar in ps/docker top).
    args = ['export', '-c', channel, '-f', 'Json', '-o', str(output), '--after', after,
            '--before', before or dt.datetime.now(dt.timezone.utc).isoformat(), '--parallel', '1']
    code = run_dce(args, timeout, errors)
    if code:
        raise RuntimeError(f"DiscordChatExporter exit={code}: "
                           f"{dce_error(errors.read_text(errors='replace') if errors.exists() else '')}")
    with output.open(encoding='utf-8') as f:
        doc = json.load(f)
    if str(doc['channel']['id']) != channel:
        raise ValueError('Export enthält unerwarteten Kanal')
    return doc


def ingest_discord(db, doc, users, channels, guilds, send_alerts=True, rules=None):
    channel = str(doc['channel']['id'])
    guild = str(doc['guild']['id'])
    if (channels and channel not in channels) or (guilds and guild not in guilds):
        return 0
    count = 0
    with db:
        for message in doc['messages']:
            mid = str(message['id'])
            author = message.get('author') or {}
            if str(author.get('id')) not in users or known(db, f'discord:{mid}'):
                continue
            body = message.get('content') or ''
            activity('Discord', channel + ' · ' + str(author.get('id')), body)
            if not send_alerts or not matches(rules or {}, ['channel:' + channel, 'user:' + str(author.get('id'))], body):
                continue
            name = author.get('nickname') or author.get('name') or author.get('id')
            payload = {'source': 'discord',
                       'title': f"{name} in #{doc['channel'].get('name') or channel}",
                       'message': f"{message_time(message):%d.%m. %H:%M}\n"
                                  f"{message.get('content') or '[Anhang oder Nachricht ohne Text]'}",
                       'url': f'https://discord.com/channels/{guild if guild != "0" else "@me"}/{channel}/{mid}',
                       'url_title': 'Nachricht öffnen'}
            count += enqueue(db, f'discord:{mid}', 'discord', payload)
    return count


def safe_name(name):
    """Datei-/Ordnername aus Server- oder Kanalnamen (wie bei DiscordChatExporter ohne Sonderzeichen)."""
    name = re.sub(r'[\x00-\x1f/\\:*?"<>|]', '_', str(name or '')).strip(' .')
    return name[:100] or '_'


def message_time(message):
    try:
        return dt.datetime.fromisoformat(message['timestamp']).astimezone()
    except (KeyError, TypeError, ValueError):
        ms = (int(message['id']) >> 22) + DISCORD_EPOCH_MS
        return dt.datetime.fromtimestamp(ms / 1000).astimezone()


def format_live(message):
    """Eine Nachricht als lesbarer Textblock (Felder laut DCE JsonMessageWriter)."""
    author = message.get('author') or {}
    name, nick = author.get('name') or author.get('id') or '?', author.get('nickname')
    who = f'{nick} (@{name})' if nick and nick != name else name
    head = f"[{message_time(message):%Y-%m-%d %H:%M:%S}] {who} #{message['id']}"
    reference = message.get('reference') or {}
    if reference.get('messageId'):
        head += f" ↪ #{reference['messageId']}"
    if message.get('timestampEdited'):
        head += ' (bearbeitet)'
    if author.get('isBot'):
        head += ' [Bot]'
    lines = [f'  {line}' for line in (message.get('content') or '').splitlines()]
    forwarded = message.get('forwardedMessage') or {}
    if forwarded.get('content'):
        lines += ['  [Weitergeleitet]'] + [f'    {line}' for line in forwarded['content'].splitlines()]
    for item in (message.get('attachments') or []) + (forwarded.get('attachments') or []):
        lines.append(f"  [Anhang] {item.get('fileName', '')} {item.get('url', '')}".rstrip())
    for embed in message.get('embeds') or []:
        text = ' '.join(x for x in (embed.get('title'), embed.get('url')) if x)
        if text:
            lines.append(f'  [Link] {text}')
    for sticker in message.get('stickers') or []:
        lines.append(f"  [Sticker] {sticker.get('name', '')}")
    return '\n'.join([head] + (lines or ['  [ohne Text]'])) + '\n'


def live_append(db, cfg, doc):
    """Neue Nachrichten (alle User) an Tagesdateien anhängen. True = geschrieben bzw. nichts zu tun.

    Duplikatschutz über die zuletzt geschriebene Message-ID je Kanal, damit ein erneuter Export
    nach einem Fehler nichts doppelt schreibt.
    """
    channel = str(doc['channel']['id'])
    key = f'live:{channel}'
    last = int(kv_get(db, key, 0))
    messages = sorted((m for m in doc['messages'] if int(m['id']) > last), key=lambda m: int(m['id']))
    if not messages:
        return True
    folder = cfg['discord']['live_dir'] / safe_name(doc['guild'].get('name')) / safe_name(
        doc['channel'].get('name') or channel) / 'live'
    try:
        folder.mkdir(parents=True, exist_ok=True)
        by_day = {}
        for message in messages:
            by_day.setdefault(f'{message_time(message):%Y-%m-%d}', []).append(message)
        for day, items in by_day.items():
            path = folder / f'{day}.txt'
            header = '' if path.exists() else (
                f"# {doc['guild'].get('name', '')} / #{doc['channel'].get('name', '')} "
                f"(Kanal {channel}) – {day}\n# Format: [Zeit] Name (@user) #MessageID ↪ #Antwort-auf\n\n")
            with open(path, 'a', encoding='utf-8') as f:
                f.write(header + ''.join(format_live(m) for m in items))
                f.flush()
                os.fsync(f.fileno())
    except OSError as err:
        log.error('Live-Mitschnitt Kanal %s fehlgeschlagen (%s); wird beim nächsten Abruf nachgeholt',
                  channel, type(err).__name__)
        return False
    kv_set(db, key, str(max(int(m['id']) for m in messages)))
    return True


def cursor_time(after):
    """Zeitpunkt eines Cursors (Message-ID oder ISO-Datum)."""
    if after.isdigit():
        return dt.datetime.fromtimestamp(((int(after) >> 22) + DISCORD_EPOCH_MS) / 1000, dt.timezone.utc)
    when = dt.datetime.fromisoformat(after)
    return when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)


def poll_channel(db, cfg, channel, now=None):
    """Exportiert neue Nachrichten. Großer Rückstand wird in Zeitfenstern abgearbeitet, damit ein
    einzelner Export nie zu groß wird (sonst Timeout -> Cursor bleibt stehen -> Rückstand wächst)."""
    d = cfg['discord']
    window = dt.timedelta(hours=d['catchup_hours'])
    total = 0
    for _ in range(48):
        after = db.execute('SELECT after FROM cursors WHERE channel=?', (channel,)).fetchone()[0]
        current = now or dt.datetime.now(dt.timezone.utc)
        end = cursor_time(after) + window
        capped = end < current - dt.timedelta(minutes=1)
        before = str(snowflake_at(end)) if capped else None
        hits, progressed = poll_window(db, cfg, channel, after, before)
        total += hits
        if not capped or not progressed or STOP.is_set():
            break
    return total


def poll_window(db, cfg, channel, after, before):
    d = cfg['discord']
    with tempfile.TemporaryDirectory(prefix='pa-') as tmp:
        doc = export(channel, after, tmp, d['timeout'], before)
    messages = doc['messages']
    # Live-Mitschnitt zuerst; schlägt er fehl, bleibt der Cursor stehen und der Bereich wird erneut
    # exportiert. Alarme laufen trotzdem (Duplikatschutz), der Mitschnitt holt nach.
    live_ok = live_append(db, cfg, doc) if d['live'] else True
    with db:
        count = ingest_discord(db, doc, d['users'], d['channels'], d['guilds'], d['notify'], cfg.get('rules'))
        # Cursor nur auf empfangene Nachricht setzen, nie auf Uhrzeit: keine Lücken bei Verzögerung.
        new_after = None
        if messages and live_ok:
            newest = max(int(m['id']) for m in messages)
            if not after.isdigit() or newest > int(after):
                new_after = newest
        if before and live_ok:
            # Fenster vollständig exportiert: bis zum Fensterende weiterrücken, auch ohne Nachrichten
            new_after = max(new_after or 0, int(before) - 1)
        if new_after is not None:
            db.execute('UPDATE cursors SET after=? WHERE channel=?', (str(new_after), channel))
    if before:
        log.info('Discord-Kanal %s: Rückstand bis %s: %d Nachrichten, %d neue Treffer', channel,
                 cursor_time(before).astimezone().strftime('%d.%m. %H:%M'), len(messages), count)
    else:
        log.info('Discord-Kanal %s: %d Nachrichten, %d neue Treffer', channel, len(messages), count)
    return count, new_after is not None


AUTH_INVALID_MARKERS = ('Authentication token is invalid', 'Unauthorized')


def poll_discord(db, cfg, tracker):
    ok = True
    d = cfg['discord']
    if d.get('auth_invalid'):
        # Ungültiger Token: keine weiteren Anfragen an Discord bis zum Neustart (neuer Token per Apply)
        return True
    for channel in sorted(d['channels']):
        if STOP.is_set():
            break
        key = f'Discord-Kanal {channel}'
        try:
            hits = poll_channel(db, cfg, channel)
            tracker.ok(key)
        except Exception as exc:
            ok = False
            message = str(exc) if isinstance(exc, (RuntimeError, TimeoutError)) else type(exc).__name__
            if any(marker in message for marker in AUTH_INVALID_MARKERS):
                d['auth_invalid'] = True
                log.error('Discord-Token ungültig: Discord pausiert bis zum nächsten Neustart/Apply')
                notify(cfg, 'postalarm: Discord-Token ungültig',
                       'Discord wird nicht mehr abgefragt. Neuen Token in DISCORD_TOKEN eintragen und Apply. '
                       'Nachrichten seit dem letzten Abruf werden danach nachgeholt.', 1)
                return True
            fails = tracker.failed(key, message)
            log.error('%s fehlgeschlagen (%d in Folge): %s', key, fails, message)
            continue
        if hits and d['active_duration'] and d['active_interval'] < d['interval']:
            until = time.time() + d['active_duration']
            if until > kv_get(db, 'discord_active_until', 0):
                kv_set(db, 'discord_active_until', until)
            log.info('Treffer in Kanal %s: %d min lang alle %d min abfragen', channel,
                     d['active_duration'] // 60, d['active_interval'] // 60)
    return ok


def discord_interval(db, cfg):
    """Normales Intervall, nach einem Treffer für eine Weile das kürzere (persistiert über Neustarts)."""
    d = cfg['discord']
    if time.time() < kv_get(db, 'discord_active_until', 0):
        return min(d['active_interval'], d['interval'])
    return d['interval']


# ================================================================ Discord-Archiv (ganze Kanäle)

def archive_channel(db, cfg, channel, now=None):
    """Exportiert einen Kanal inkrementell ins Archiv. Gibt die Zahl der geschriebenen Dateien zurück.

    Zeitraum: (letzter Stand, jetzt - 60 s]. Grenzen sind Discord-Snowflakes, damit Folgeläufe
    lückenlos und ohne Überschneidung aneinander anschließen.
    """
    a = cfg['archive']
    now = now or dt.datetime.now(dt.timezone.utc)
    key = f'archive:{channel}'
    after = kv_get(db, key) or a['since']
    before = str(snowflake_at(now - dt.timedelta(seconds=60)))
    if after and int(after) >= int(before):
        return 0
    cli_format, ext = a['format']
    stamp = now.astimezone().strftime('%Y-%m-%d_%H%M%S')
    a['dir'].mkdir(parents=True, exist_ok=True)
    # %G/%C: Server- und Kanalname, setzt DiscordChatExporter ein (Using-the-CLI.md)
    args = ['export', '-c', channel, '-f', cli_format, '-o', str(a['dir'] / '%G' / '%C' / f'{stamp}.{ext}'),
            '--before', before, '--parallel', '1']
    if after:
        args += ['--after', after]
    if a['partition']:
        args += ['--partition', a['partition']]
    if a['media']:
        args += ['--media', '--reuse-media', '--media-dir', str(a['dir'] / '_media') + '/']

    def written():
        return [p for p in a['dir'].glob(f'*/*/{stamp}*.{ext}') if p.is_file()]

    with tempfile.TemporaryDirectory(prefix='pa-archive-') as tmp:
        errors = Path(tmp) / 'stderr.log'
        try:
            code = run_dce(args, a['timeout'], errors)
        except TimeoutError:
            for p in written():
                p.unlink()
            raise
        stderr = errors.read_text(errors='replace') if errors.exists() else ''
    files = written()
    if code:
        for p in files:
            p.unlink()
        raise RuntimeError(f'DiscordChatExporter exit={code}: {dce_error(stderr)}')
    if DCE_EMPTY_MARKER in stderr:
        for p in files:
            p.unlink()
        files = []
    kv_set(db, key, before)
    if files:
        log.info('Archiv Kanal %s: %s', channel, ', '.join(str(p.relative_to(a['dir'])) for p in files))
    else:
        log.info('Archiv Kanal %s: keine neuen Nachrichten', channel)
    return len(files)


def poll_archive(db, cfg, tracker):
    ok = True
    for channel in sorted(cfg['archive']['channels']):
        if STOP.is_set():
            break
        key = f'Discord-Archiv {channel}'
        try:
            archive_channel(db, cfg, channel)
            tracker.ok(key)
        except Exception as exc:
            ok = False
            message = str(exc) if isinstance(exc, (RuntimeError, TimeoutError)) else type(exc).__name__
            fails = tracker.failed(key, message)
            log.error('%s fehlgeschlagen (%d in Folge): %s', key, fails, message)
    return ok


# ================================================================ GBAtemp-Threads -> Google Drive

def canonical_gbatemp_thread(url):
    """Normalize a GBAtemp thread URL and reject every other host/path."""
    try:
        parsed = urllib.parse.urlsplit(str(url).strip())
    except ValueError:
        return None
    if parsed.scheme != 'https' or (parsed.hostname or '').lower() not in ('gbatemp.net', 'www.gbatemp.net'):
        return None
    match = re.match(r'^(/threads/[^/]+?\.\d+)(?:/|$)', parsed.path)
    return f'https://gbatemp.net{match.group(1)}/' if match else None


class GbatempParser(HTMLParser):
    """Extract XenForo post bodies from one GBAtemp thread page."""
    BLOCKS = {'address', 'blockquote', 'div', 'li', 'ol', 'p', 'pre', 'section', 'ul'}
    VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ''
        self.heading = ''
        self.next_url = ''
        self.canonical = ''
        self.posts = []
        self.post = None
        self.body_depth = 0
        self.author_depth = 0
        self.title_depth = 0
        self.title_tag_depth = 0
        self.attachment = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set((attrs.get('class') or '').split())
        if tag == 'link':
            rel = set((attrs.get('rel') or '').lower().split())
            if 'next' in rel:
                self.next_url = attrs.get('href') or ''
            elif 'canonical' in rel:
                self.canonical = attrs.get('href') or ''
        if tag == 'title':
            self.title_tag_depth = 1
        elif self.title_tag_depth:
            self.title_tag_depth += 1
        if tag == 'h1' and not self.heading:
            self.title_depth = 1
        elif self.title_depth:
            self.title_depth += 1
        if tag == 'article' and 'message--post' in classes:
            self.post = {'id': '', 'author': attrs.get('data-author') or '', 'date': '',
                         'text_parts': [], 'links': [], 'attachments': []}
            self.attachment = None
            raw_id = attrs.get('id') or attrs.get('data-content') or ''
            match = re.search(r'post-(\d+)', raw_id)
            if match:
                self.post['id'] = match.group(1)
        if not self.post:
            return
        # XenForo's attachment list can be outside the bbWrapper.
        if tag == 'a' and attrs.get('href'):
            parsed = urllib.parse.urlsplit(urllib.parse.urljoin('https://gbatemp.net/', attrs['href']))
            if (parsed.scheme == 'https' and parsed.hostname in ('gbatemp.net', 'www.gbatemp.net')
                    and re.match(r'^/attachments/[^/]+', parsed.path)):
                self.attachment = {
                    'url': 'https://gbatemp.net' + parsed.path,
                    'parts': [],
                    'metadata': [attrs[k] for k in ('title', 'download', 'data-filename',
                                                   'data-size', 'data-file-size') if attrs.get(k)]
                }
        if tag == 'time' and attrs.get('datetime') and not self.post['date']:
            self.post['date'] = attrs['datetime']
        if 'message-name' in classes and self.author_depth == 0 and not self.post['author']:
            self.author_depth = 1
        elif self.author_depth:
            self.author_depth += 1
        if 'bbWrapper' in classes and self.body_depth == 0:
            self.body_depth = 1
            return
        if self.body_depth:
            if tag in self.BLOCKS or tag == 'br':
                self.post['text_parts'].append('\n')
            if tag == 'img' and attrs.get('alt'):
                self.post['text_parts'].append(f"[Bild: {attrs['alt']}]")
            if tag == 'a' and attrs.get('href'):
                href = urllib.parse.urljoin('https://gbatemp.net/', attrs['href'])
                if href.startswith('https://'):
                    self.post['links'].append(href)
            if tag not in self.VOID:
                self.body_depth += 1

    def handle_endtag(self, tag):
        if self.title_tag_depth:
            self.title_tag_depth -= 1
        if self.title_depth:
            self.title_depth -= 1
        if not self.post:
            return
        if tag == 'a' and self.attachment:
            attachment = self.attachment
            self.attachment = None
            label = ' '.join(''.join(attachment['parts']).split())
            metadata = sorted(set(' '.join(x.split()) for x in attachment['metadata'] if x.strip()))
            self.post['attachments'].append({'url': attachment['url'], 'label': label, 'metadata': metadata})
        if self.body_depth:
            if tag in self.BLOCKS:
                self.post['text_parts'].append('\n')
            if tag not in self.VOID:
                self.body_depth -= 1
        elif self.author_depth:
            self.author_depth -= 1
        if tag == 'article' and self.body_depth == 0:
            raw = ''.join(self.post.pop('text_parts'))
            self.post['text'] = re.sub(r'\n[ \t]+', '\n', re.sub(r'\n{3,}', '\n\n', raw)).strip()
            self.post['links'] = list(dict.fromkeys(self.post['links']))
            # Merge duplicate thumbnail and filename links into one stable record.
            grouped = {}
            for attachment in self.post['attachments']:
                values = grouped.setdefault(attachment['url'], set())
                values.update(attachment['metadata'])
                if attachment['label']:
                    values.add(attachment['label'])
            self.post['attachments'] = [{'url': url, 'metadata': sorted(values)}
                                        for url, values in sorted(grouped.items())]
            if self.post['text'] or self.post['id']:
                self.posts.append(self.post)
            self.post = None

    def handle_data(self, data):
        if self.title_tag_depth:
            self.title = (self.title + data).strip()
        if self.title_depth:
            self.heading = (self.heading + ' ' + data).strip()
        if self.post:
            if self.attachment:
                self.attachment['parts'].append(data)
            if self.body_depth:
                self.post['text_parts'].append(data)
            elif self.author_depth:
                self.post['author'] = (self.post['author'] + ' ' + data).strip()


def fetch_gbatemp_thread(cfg, url):
    """Fetch every public page of one XenForo thread, with a pause between pages."""
    thread_url = canonical_gbatemp_thread(url)
    if not thread_url:
        raise RuntimeError('Ungültige GBAtemp-Thread-URL')
    current = thread_url
    visited = set()
    posts = {}
    title = ''
    complete = False
    for _ in range(500):
        if STOP.is_set():
            break
        if current in visited:
            break
        visited.add(current)
        request = urllib.request.Request(current, headers={
            'User-Agent': 'Mozilla/5.0 (compatible; postalarm/1.0; +https://github.com/cosmicflow2512/postalarm)',
            'Accept': 'text/html,application/xhtml+xml',
        })
        try:
            with urllib.request.urlopen(request, timeout=cfg['timeout']) as response:
                final_url = response.geturl()
                if not canonical_gbatemp_thread(final_url):
                    raise RuntimeError('GBAtemp leitete auf eine ungültige Seite weiter')
                body = response.read(10 * 1024 * 1024 + 1)
        except urllib.error.HTTPError as err:
            raise RuntimeError(f'GBAtemp HTTP {err.code}') from None
        except urllib.error.URLError as err:
            raise RuntimeError(f'GBAtemp nicht erreichbar ({type(err.reason).__name__})') from None
        if len(body) > 10 * 1024 * 1024:
            raise RuntimeError('GBAtemp-Seite ist größer als 10 MB')
        parser = GbatempParser()
        parser.feed(body.decode('utf-8', 'replace'))
        parser.close()
        if not any(post['id'] for post in parser.posts):
            raise RuntimeError('Keine lesbaren Beiträge auf einer Threadseite; Abruf wird verworfen')
        if not title:
            title = parser.heading or parser.title.split('| GBAtemp')[0].strip() or 'GBAtemp Thread'
        for post in parser.posts:
            if post['id']:
                post['url'] = f'{thread_url}#post-{post["id"]}'
                posts[post['id']] = post
        more = urllib.parse.urljoin(current, parser.next_url) if parser.next_url else ''
        if not more:
            complete = True
            break
        parsed_more = urllib.parse.urlsplit(more)
        if not canonical_gbatemp_thread(more) or parsed_more.hostname not in ('gbatemp.net', 'www.gbatemp.net'):
            raise RuntimeError('GBAtemp lieferte einen ungültigen Link zur nächsten Threadseite')
        current = more
        STOP.wait(1)
    if not complete:
        raise RuntimeError('Thread ist unvollständig (mehr als 500 Seiten oder Abruf abgebrochen)')
    if not posts:
        raise RuntimeError('Keine lesbaren Beiträge gefunden; Thread eventuell nicht öffentlich')
    ordered = sorted(posts.values(), key=lambda post: int(post['id']))
    return {'url': thread_url, 'title': title, 'posts': ordered}


def gbatemp_file_name(thread):
    stem = safe_name(thread['title'])
    fingerprint = hashlib.sha256(thread['url'].encode()).hexdigest()[:10]
    return f'{stem[:80]}-{fingerprint}.txt'


def render_gbatemp_thread(thread):
    blocks = [thread['title'], '=' * min(len(thread['title']), 80), f"Thread: {thread['url']}",
              f"Beiträge: {len(thread['posts'])}", '']
    for post in thread['posts']:
        header = f"{post.get('author') or 'Unbekannt'} | {post.get('date') or ''} | Beitrag #{post['id']}"
        blocks.extend((header, post.get('text') or '[Kein Text]'))
        if post.get('links'):
            blocks.append('Links:')
            blocks.extend(f'  {link}' for link in post['links'])
        if post.get('attachments'):
            blocks.append('Anhänge:')
            for attachment in post['attachments']:
                metadata = ' | '.join(attachment.get('metadata', []))
                blocks.append('  ' + attachment['url'] + (' (' + metadata + ')' if metadata else ''))
        blocks.extend(('', '-' * 72, ''))
    return '\n'.join(blocks).rstrip() + '\n'


def gdrive_access_token(cfg):
    g = cfg['gbatemp']
    if g['drive_token'] and time.time() < g['drive_token_expiry']:
        return g['drive_token']
    data = urllib.parse.urlencode({
        'client_id': g['drive_client_id'], 'client_secret': g['drive_client_secret'],
        'refresh_token': g['drive_refresh_token'], 'grant_type': 'refresh_token',
    }).encode()
    request = urllib.request.Request('https://oauth2.googleapis.com/token', data=data,
                                     headers={'User-Agent': 'postalarm', 'Content-Type': 'application/x-www-form-urlencoded'})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            token = json.loads(response.read())
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        raise RuntimeError('Google-Drive-Anmeldung fehlgeschlagen') from None
    access = token.get('access_token')
    if not access:
        raise RuntimeError('Google lieferte kein Zugriffstoken')
    g['drive_token'] = access
    g['drive_token_expiry'] = time.time() + max(60, int(token.get('expires_in', 3600)) - 60)
    return access


def gdrive_folder(db, cfg):
    """Create and persist a dedicated folder owned by the app's drive.file scope."""
    folder_id = kv_get(db, 'gbatemp:drive_folder_id')
    if folder_id:
        return folder_id
    g = cfg['gbatemp']
    metadata = json.dumps({'name': 'postalarm GBAtemp', 'mimeType': 'application/vnd.google-apps.folder'}).encode()
    for attempt in range(2):
        request = urllib.request.Request(
            'https://www.googleapis.com/drive/v3/files?supportsAllDrives=true&fields=id,name',
            data=metadata, headers={'Authorization': f"Bearer {gdrive_access_token(cfg)}",
                                    'Content-Type': 'application/json; charset=utf-8', 'User-Agent': 'postalarm'})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                result = json.loads(response.read() or b'{}')
            folder_id = result.get('id')
            if not folder_id:
                raise RuntimeError('Google Drive hat keinen Ordner angelegt')
            kv_set(db, 'gbatemp:drive_folder_id', folder_id)
            return folder_id
        except urllib.error.HTTPError as err:
            err.read()
            if err.code == 401 and attempt == 0:
                g['drive_token'] = None
                g['drive_token_expiry'] = 0
                continue
            raise RuntimeError(f'Google Drive HTTP {err.code} beim Ordner') from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            raise RuntimeError('Google-Drive-Ordner konnte nicht angelegt werden') from None
    raise RuntimeError('Google-Drive-Ordner konnte nicht angelegt werden')


def gdrive_upload(cfg, name, content, file_id=''):
    """Create or replace one TXT file in the configured Drive folder."""
    g = cfg['gbatemp']
    media = content.encode('utf-8')
    if len(media) > 5 * 1024 * 1024:
        raise RuntimeError('Thread-TXT überschreitet das 5-MB-Limit für Multipart-Uploads')
    for attempt in range(2):
        token = gdrive_access_token(cfg)
        if file_id:
            url = f'https://www.googleapis.com/upload/drive/v3/files/{urllib.parse.quote(file_id, safe="")}?uploadType=media&supportsAllDrives=true'
            request = urllib.request.Request(url, data=media, method='PATCH', headers={
                'Authorization': f'Bearer {token}', 'Content-Type': 'text/plain; charset=utf-8',
                'User-Agent': 'postalarm',
            })
        else:
            boundary = 'postalarm_' + hashlib.sha256(media[:128] + str(time.time()).encode()).hexdigest()[:24]
            metadata = json.dumps({'name': name, 'mimeType': 'text/plain', 'parents': [g['drive_folder_id']]})
            body = (f'--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{metadata}\r\n'
                    f'--{boundary}\r\nContent-Type: text/plain; charset=UTF-8\r\n\r\n').encode() + media + f'\r\n--{boundary}--\r\n'.encode()
            request = urllib.request.Request('https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&supportsAllDrives=true&fields=id,name',
                                             data=body, headers={
                'Authorization': f'Bearer {token}', 'Content-Type': f'multipart/related; boundary={boundary}',
                'User-Agent': 'postalarm',
            })
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                result = json.loads(response.read() or b'{}')
            return result.get('id') or file_id
        except urllib.error.HTTPError as err:
            err.read()
            if err.code == 401 and attempt == 0:
                g['drive_token'] = None
                g['drive_token_expiry'] = 0
                continue
            if err.code == 404 and file_id:
                file_id = ''
                continue
            raise RuntimeError(f'Google Drive HTTP {err.code}') from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            raise RuntimeError('Upload zu Google Drive fehlgeschlagen') from None
    raise RuntimeError('Upload zu Google Drive fehlgeschlagen')


def new_gbatemp_posts(previous_id, posts):
    if not previous_id:
        return []
    ids = [str(post['id']) for post in posts]
    if previous_id in ids:
        return posts[ids.index(previous_id) + 1:]
    if previous_id.isdigit():
        return [post for post in posts if post['id'].isdigit() and int(post['id']) > int(previous_id)]
    return posts[-1:]


def gbatemp_post_digest(post):
    """Stable content fingerprint, ignoring link order and cosmetic line endings."""
    text = '\n'.join(line.rstrip() for line in (post.get('text') or '').splitlines()).strip()
    links = sorted(set(post.get('links', [])))
    attachments = sorted(post.get('attachments', []), key=lambda item: item['url'])
    normalized = json.dumps([text, links, attachments], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(normalized.encode('utf-8')).hexdigest()


def gbatemp_content_digest(content):
    return hashlib.sha256(content.encode('utf-8')).hexdigest()


def gbatemp_save_observations(db, cfg, thread):
    """Commit observed versions, cursor and notification queue together, before Drive I/O."""
    url = thread['url']
    posts = thread['posts']
    row = db.execute('SELECT last_post_id, file_id FROM gbatemp_threads WHERE url=?', (url,)).fetchone()
    previous_id, file_id = row if row else ('', '')
    added_ids = {post['id'] for post in new_gbatemp_posts(previous_id, posts)}
    current = {
        pid: (rev, digest, json.loads(payload))
        for pid, rev, digest, payload in db.execute(
            '''SELECT v.post_id, v.revision, v.digest, v.payload FROM gbatemp_post_versions v
               JOIN (SELECT post_id, MAX(revision) AS latest FROM gbatemp_post_versions
                     WHERE url=? GROUP BY post_id) x
                 ON x.post_id=v.post_id AND x.latest=v.revision WHERE v.url=?''', (url, url))
    }
    observed_at = dt.datetime.now(dt.timezone.utc).isoformat()
    first_id = posts[0]['id']
    prefix = 'gbatemp:' + hashlib.sha256(url.encode()).hexdigest()[:16]
    changes = []
    with db:
        for post in posts:
            pid = post['id']
            digest = gbatemp_post_digest(post)
            old = current.get(pid)
            if old and old[1] == digest:
                continue
            revision = old[0] + 1 if old else 1
            db.execute('INSERT INTO gbatemp_post_versions VALUES (?,?,?,?,?,?)',
                       (url, pid, revision, digest, observed_at, json.dumps(post, ensure_ascii=False)))
            if not old and pid not in added_ids:
                # New installation or migration: establish baseline silently.
                continue
            edit = old is not None
            attachment_change = edit and old[2].get('attachments', []) != post.get('attachments', [])
            label = ('Erster Beitrag bearbeitet' if pid == first_id else 'Beitrag bearbeitet') if edit else 'Neuer Beitrag'
            if attachment_change:
                label += ' / Anhänge geändert'
            message = (label + '\n' if edit else '') + (post.get('text') or 'Beitrag ohne Text.')
            if attachment_change or post.get('attachments'):
                old_urls = {a['url'] for a in old[2].get('attachments', [])} if old else set()
                new_urls = {a['url'] for a in post.get('attachments', [])}
                details = ['+ ' + a for a in sorted(new_urls - old_urls)]
                details += ['- ' + a for a in sorted(old_urls - new_urls)]
                if attachment_change and not details:
                    details = ['Anhang-Metadaten geändert']
                if details:
                    message = label + '\n' + '\n'.join(details) + '\n' + (post.get('text') or '')
            if post.get('links'):
                message += '\n' + '\n'.join(post['links'][:3])
            # Revision number also distinguishes a later edit back to an old digest.
            item_id = f'{prefix}:{pid}:edit:{revision}' if edit else f'{prefix}:{pid}'
            filter_text = '\n'.join([post.get('text', ''), json.dumps(post.get('attachments', []), ensure_ascii=False),
                                     old[2].get('text', '') if old else '',
                                     json.dumps(old[2].get('attachments', []), ensure_ascii=False) if old else ''])
            if cfg['gbatemp']['notify'] and matches(cfg.get('rules', {}), ['thread:' + url], filter_text) and not known(db, item_id):
                enqueue(db, item_id, 'gbatemp', {
                    'source': 'gbatemp', 'title': f"GBAtemp: {label}: {thread['title']}" if edit else f"GBAtemp: {thread['title']}",
                    'message': message, 'url': post['url'], 'url_title': 'Beitrag öffnen',
                })
            changes.append((label, message))
        last_id = posts[-1]['id']
        if previous_id.isdigit() and int(previous_id) > int(last_id):
            last_id = previous_id
        db.execute('INSERT OR REPLACE INTO gbatemp_threads VALUES (?,?,?,?)',
                   (url, last_id, file_id, thread['title']))
        db.execute('INSERT OR IGNORE INTO gbatemp_sync (url) VALUES (?)', (url,))
    for label, message in changes:
        activity('GBAtemp', thread['title'], message)
    return changes, file_id


def render_gbatemp_history(db, thread):
    """A separate TXT with all superseded versions, not just Drive's transient revisions."""
    rows = db.execute(
        '''SELECT v.revision, v.observed_at, v.digest, v.payload FROM gbatemp_post_versions v
           WHERE v.url=? AND EXISTS (SELECT 1 FROM gbatemp_post_versions later
                 WHERE later.url=v.url AND later.post_id=v.post_id AND later.revision>v.revision)
           ORDER BY CAST(v.post_id AS INTEGER), v.revision''', (thread['url'],)).fetchall()
    if not rows:
        return ''
    blocks = [thread['title'] + ' – Beitragsversionen', 'Thread: ' + thread['url'],
              'Archiviert werden nur seit Aktivierung beobachtete frühere Versionen.', '']
    for revision, timestamp, digest, payload in rows:
        post = json.loads(payload)
        blocks.extend([f"Beitrag #{post['id']} – Version {revision} – erfasst {timestamp}",
                       'SHA-256: ' + digest, ''])
        blocks.append(render_gbatemp_thread(dict(thread, posts=[post])))
    return '\n'.join(blocks)


def gbatemp_sync_drive(db, cfg, thread, file_id):
    """Retry failed uploads on later polls, even when no new post or edit occurred."""
    url = thread['url']
    digest, history_id, history_digest = db.execute(
        'SELECT digest, history_file_id, history_digest FROM gbatemp_sync WHERE url=?', (url,)).fetchone()
    content = render_gbatemp_thread(thread)
    new_digest = gbatemp_content_digest(content)
    if new_digest != digest or not file_id:
        file_id = gdrive_upload(cfg, gbatemp_file_name(thread), content, file_id)
        if not file_id:
            raise RuntimeError('Google Drive lieferte keine Datei-ID')
        with db:
            db.execute('UPDATE gbatemp_threads SET file_id=? WHERE url=?', (file_id, url))
            db.execute('UPDATE gbatemp_sync SET digest=? WHERE url=?', (new_digest, url))
    history = render_gbatemp_history(db, thread)
    if history:
        new_history_digest = gbatemp_content_digest(history)
        if new_history_digest != history_digest or not history_id:
            name = gbatemp_file_name(thread).removesuffix('.txt') + '-history.txt'
            history_id = gdrive_upload(cfg, name, history, history_id)
            if not history_id:
                raise RuntimeError('Google Drive lieferte keine Verlaufsdatei-ID')
            with db:
                db.execute('UPDATE gbatemp_sync SET history_file_id=?, history_digest=? WHERE url=?',
                           (history_id, new_history_digest, url))



# ================================================================ GBAtemp attachment archive

IMAGE_EXTENSIONS = {'jpg', 'jpeg', 'jpe', 'jfif', 'png', 'gif', 'webp', 'bmp', 'ico',
                    'svg', 'svgz', 'tif', 'tiff', 'avif', 'heic', 'heif', 'apng', 'psd',
                    'jxl', 'dng', 'raw'}
ATTACHMENT_CHUNK = 4 * 1024 * 1024


class AttachmentSkip(Exception):
    """Unsupported file or size; retain the reason in the local archive state."""


def attachment_url_allowed(url):
    try:
        p = urllib.parse.urlsplit(url)
        return (p.scheme == 'https' and p.hostname in ('gbatemp.net', 'www.gbatemp.net')
                and p.port in (None, 443) and not p.username and not p.password
                and re.fullmatch(r'/attachments/[^/]+/?', p.path) is not None)
    except ValueError:
        return False


class AttachmentRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not attachment_url_allowed(newurl):
            raise AttachmentSkip('Anhang verweist auf eine nicht erlaubte Download-Adresse')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class DriveNoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def attachment_is_image(attachment):
    slug = urllib.parse.unquote(urllib.parse.urlsplit(attachment['url']).path.rstrip('/').split('/')[-1])
    match = re.search(r'[.-]([a-zA-Z0-9]+)\.\d+
    g = cfg['gbatemp']
    ok = True
    folder_ok = True
    try:
        g['drive_folder_id'] = gdrive_folder(db, cfg)
        tracker.ok('Google Drive GBAtemp')
    except Exception as exc:
        message = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        tracker.failed('Google Drive GBAtemp', message)
        log.error('GBAtemp Google-Drive-Ordner nicht verfügbar: %s', message)
        folder_ok = ok = False
    for url in g['urls']:
        if STOP.is_set():
            break
        key = f'GBAtemp {url}'
        try:
            # Already starts at page 1 on every poll and follows all subsequent pages.
            thread = fetch_gbatemp_thread(g, url)
            changes, file_id = gbatemp_save_observations(db, cfg, thread)
            gbatemp_queue_attachments(db, cfg, thread)
            if folder_ok:
                gbatemp_sync_drive(db, cfg, thread, file_id)
            tracker.ok(key)
            if changes:
                log.info('GBAtemp %s: %d neue/geänderte Beiträge erfasst', thread['title'], len(changes))
        except Exception as exc:
            ok = False
            message = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
            fails = tracker.failed(key, message)
            log.warning('%s fehlgeschlagen (%d in Folge): %s', key, fails, message)
    if folder_ok and not STOP.is_set():
        process_gbatemp_attachments(db, cfg)
    return ok


# ================================================================ Health / Selbsttest

def write_heartbeat(data, name, deadline):
    tmp = data / f'heartbeat-{name}.tmp'
    tmp.write_text(str(int(deadline)))
    tmp.replace(data / f'heartbeat-{name}')


def healthcheck():
    data = Path(env('DATA_DIR', 'STATE_DIR', default='/data'))
    beats = sorted(b for b in data.glob('heartbeat-*') if not b.name.endswith('.tmp'))
    if not beats:
        print('kein Heartbeat')
        return 1
    for beat in beats:
        try:
            deadline = int(beat.read_text())
        except (OSError, ValueError):
            print(f'{beat.name} unlesbar')
            return 1
        if time.time() > deadline:
            print(f'{beat.name} überfällig')
            return 1
    return 0


def self_test():
    """Prüft das fertige Image: CA-Zertifikate, SQLite, Schreibrechte, DCE-Start."""
    data = Path(env('DATA_DIR', 'STATE_DIR', default='/data'))
    paths = ssl.get_default_verify_paths()
    has_ca = ssl.create_default_context().cert_store_stats().get('x509_ca') or \
        (paths.capath and any(Path(paths.capath).glob('*.0')))
    if not has_ca:
        raise ConfigError('Selbsttest: keine CA-Zertifikate gefunden')
    with tempfile.TemporaryDirectory(dir=data) as tmp:
        database(Path(tmp) / 'test.sqlite3').close()
        errors = Path(tmp) / 'stderr.log'
        try:
            code = run_dce(['--help'], 60, errors)
        except OSError as err:
            raise ConfigError(f'Selbsttest: DiscordChatExporter nicht ausführbar ({err})') from None
        if code != 0:
            tail = ' | '.join(errors.read_text(errors='replace').strip().splitlines()[-3:])[:500]
            raise ConfigError(f'Selbsttest: DiscordChatExporter startet nicht (exit={code}): {tail}')
    print(f'ok: python {sys.version.split()[0]}, {ssl.OPENSSL_VERSION}, sqlite {sqlite3.sqlite_version}, '
          f'uid={os.getuid()} gid={os.getgid()}')
    return 0


def test_alert(cfg, source):
    """Testalarm über den echten Alarmweg der Quelle (Emergency mit kurzer Laufzeit)."""
    payload = {'source': source, 'title': f'[TEST] postalarm {source}',
               'message': 'Testalarm. Wenn du das liest, funktioniert die Alarmkette.',
               'url': 'https://pushover.net', 'url_title': 'Pushover'}
    mode = source_mode(cfg, source)
    for i, fields in enumerate(alert_messages({**cfg, 'emergency_expire': 120}, mode, payload)):
        if i and mode == 'burst':
            time.sleep(cfg['burst_delay'])
        push(cfg, fields)
    log.info('Testalarm %s gesendet (Modus %s)', source, mode)


# ================================================================ Hauptschleife

def worker(cfg, name, poll, interval, budget):
    db = database(cfg['data'] / 'postalarm.sqlite3')
    tracker = FailureTracker(cfg)
    failures, last_prune = 0, 0.0
    write_heartbeat(cfg['data'], name, time.time() + budget)
    try:
        while not STOP.is_set():
            with STATUS_LOCK:
                STATUS[name] = ['Abruf läuft', int(time.time())]
            failed = not poll(db, cfg, tracker)
            with STATUS_LOCK:
                STATUS[name] = ['Abruffehler' if failed else 'Abruf erfolgreich', int(time.time())]
            try:
                failed |= not deliver(db, cfg)
            except Exception as exc:
                failed = True
                log.error('Zustellung fehlgeschlagen (%s); Warteschlange bleibt erhalten', type(exc).__name__)
            if name == 'discord' and time.time() - last_prune > 86400:
                prune(db, cfg['retention_days'])
                last_prune = time.time()
            failures = min(failures + 1, 4) if failed else 0
            # Erfolg: normales Intervall. Fehler: Backoff, höchstens 15 min (auch beim Archiv).
            base = interval(db, cfg) if callable(interval) else interval
            wait = min(min(base, 300) * 2 ** failures, 900) if failures else base
            write_heartbeat(cfg['data'], name, time.time() + wait + budget)
            STOP.wait(wait)
    except Exception as exc:
        log.error('%s-Thread abgestürzt (%s); Container wird beendet', name, type(exc).__name__)
        CRASHED.set()
        STOP.set()
        raise
    finally:
        db.close()


def main():
    logging.basicConfig(level=env('LOG_LEVEL', default='INFO').upper(),
                        format='%(asctime)s %(levelname)s %(message)s', stream=sys.stdout)
    cfg = load_config()
    data = cfg['data']
    data.mkdir(parents=True, exist_ok=True)
    if os.getuid() == 0:
        log.warning('Läuft als root; PUID/PGID im Container setzen')
    lock = (data / 'postalarm.lock').open('w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise ConfigError(f'{data} wird bereits von einer anderen Instanz verwendet') from None
    for stale in data.glob('heartbeat-*'):
        stale.unlink()
    db = database(data / 'postalarm.sqlite3')
    if cfg['discord']:
        initial = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=cfg['discord']['lookback'])).isoformat()
        with db:
            for channel in cfg['discord']['channels']:
                db.execute('INSERT OR IGNORE INTO cursors VALUES (?,?)', (channel, initial))
    db.close()
    start_webui(cfg)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: STOP.set())

    threads = []
    if cfg['x']:
        x = cfg['x']
        log.info('X: %s via %s, Intervall %ds, Modus %s', ', '.join('@' + a for a in x['accounts']),
                 x['rsshub_url'], x['interval'], x['mode'])
        threads.append(('x', poll_x, x['interval'], len(x['accounts']) * x['timeout'] + 300))
    if cfg['discord']:
        d = cfg['discord']
        log.info('Discord: %d Benutzer, %d Kanäle, Intervall %ds, Modus %s, Live-Mitschnitt %s',
                 len(d['users']), len(d['channels']), d['interval'], d['mode'],
                 f"nach {d['live_dir']}" if d['live'] else 'aus')
        if d['live'] and not os.path.ismount(d['live_dir']):
            log.warning('%s ist kein gemountetes Verzeichnis: Mitschnitt geht beim Neuerstellen verloren', d['live_dir'])
        if d['active_duration'] and d['active_interval'] < d['interval']:
            log.info('Discord: nach Treffer %d min lang alle %d min', d['active_duration'] // 60,
                     d['active_interval'] // 60)
        threads.append(('discord', poll_discord, discord_interval, len(d['channels']) * d['timeout'] + 300))
    if cfg['archive']:
        a = cfg['archive']
        log.info('Discord-Archiv: %d Kanäle, alle %dh, Format %s, Medien %s, nach %s',
                 len(a['channels']), a['interval'] // 3600, a['format'][0], 'an' if a['media'] else 'aus', a['dir'])
        if not os.path.ismount(a['dir']):
            log.warning('%s ist kein gemountetes Verzeichnis: Archiv geht beim Neuerstellen des Containers verloren', a['dir'])
        threads.append(('archive', poll_archive, a['interval'], len(a['channels']) * a['timeout'] + 300))
    if cfg['gbatemp']:
        g = cfg['gbatemp']
        log.info('GBAtemp: %d Threads, Intervall %ds, Google-Drive-Ordner konfiguriert',
                 len(g['urls']), g['interval'])
        threads.append(('gbatemp', poll_gbatemp, g['interval'], len(g['urls']) * g['timeout'] + 900))
    if cfg['test_on_start']:
        for name, *_ in [t for t in threads if t[0] in ('x', 'discord')]:
            try:
                test_alert(cfg, name)
            except PushoverError as err:
                log.error('Testalarm %s fehlgeschlagen (%s)', name, err)
    if not cfg['x_enabled']:
        log.info('X deaktiviert (X_ENABLED=false)')
    if not cfg['discord_enabled']:
        log.info('Discord deaktiviert (DISCORD_ENABLED=false)')
    if not threads:
        # Alles abgeschaltet: Container bleibt gesund im Leerlauf statt in einer Neustartschleife
        log.warning('Keine aktive Quelle, postalarm wartet im Leerlauf')
        while not STOP.is_set():
            write_heartbeat(data, 'idle', time.time() + 3600)
            STOP.wait(600)
        log.info('Beendet')
        lock.close()
        return 0
    running = [threading.Thread(target=worker, args=(cfg, *t), name=t[0], daemon=True) for t in threads]
    for t in running:
        t.start()
    while not STOP.is_set() and all(t.is_alive() for t in running):
        STOP.wait(1)
    STOP.set()
    for t in running:
        t.join(timeout=30)
    log.info('Beendet')
    lock.close()
    return 1 if CRASHED.is_set() or any(t.is_alive() for t in running) else 0


def cli(argv):
    if argv[1:2] == ['--healthcheck']:
        return healthcheck()
    try:
        if argv[1:2] == ['--self-test']:
            return self_test()
        if argv[1:2] == ['--test-alert']:
            logging.basicConfig(level='INFO', format='%(asctime)s %(levelname)s %(message)s', stream=sys.stdout)
            cfg = load_config()
            source = (argv[2:3] or [''])[0]
            if source not in ('x', 'discord') or not cfg[source]:
                raise ConfigError('Aufruf: --test-alert x|discord (Quelle muss konfiguriert sein)')
            test_alert(cfg, source)
            return 0
        return main()
    except ConfigError as exc:
        logging.error('Konfigurationsfehler: %s', exc)
    except PushoverError as exc:
        logging.error('Pushover-Fehler: %s', exc)
    except Exception as exc:
        logging.error('Start fehlgeschlagen (%s): Konfiguration und Datenverzeichnis prüfen', type(exc).__name__)
    return 1


if __name__ == '__main__':
    raise SystemExit(cli(sys.argv))
, slug)
    if match and match.group(1).lower() in IMAGE_EXTENSIONS:
        return True
    names = [name for name in attachment.get('metadata', []) if re.search(r'\.[a-zA-Z0-9]{2,8}
    g = cfg['gbatemp']
    ok = True
    folder_ok = True
    try:
        g['drive_folder_id'] = gdrive_folder(db, cfg)
        tracker.ok('Google Drive GBAtemp')
    except Exception as exc:
        message = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        tracker.failed('Google Drive GBAtemp', message)
        log.error('GBAtemp Google-Drive-Ordner nicht verfügbar: %s', message)
        folder_ok = ok = False
    for url in g['urls']:
        if STOP.is_set():
            break
        key = f'GBAtemp {url}'
        try:
            # Already starts at page 1 on every poll and follows all subsequent pages.
            thread = fetch_gbatemp_thread(g, url)
            changes, file_id = gbatemp_save_observations(db, cfg, thread)
            if folder_ok:
                gbatemp_sync_drive(db, cfg, thread, file_id)
            tracker.ok(key)
            if changes:
                log.info('GBAtemp %s: %d neue/geänderte Beiträge erfasst', thread['title'], len(changes))
        except Exception as exc:
            ok = False
            message = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
            fails = tracker.failed(key, message)
            log.warning('%s fehlgeschlagen (%d in Folge): %s', key, fails, message)
    return ok


# ================================================================ Health / Selbsttest

def write_heartbeat(data, name, deadline):
    tmp = data / f'heartbeat-{name}.tmp'
    tmp.write_text(str(int(deadline)))
    tmp.replace(data / f'heartbeat-{name}')


def healthcheck():
    data = Path(env('DATA_DIR', 'STATE_DIR', default='/data'))
    beats = sorted(b for b in data.glob('heartbeat-*') if not b.name.endswith('.tmp'))
    if not beats:
        print('kein Heartbeat')
        return 1
    for beat in beats:
        try:
            deadline = int(beat.read_text())
        except (OSError, ValueError):
            print(f'{beat.name} unlesbar')
            return 1
        if time.time() > deadline:
            print(f'{beat.name} überfällig')
            return 1
    return 0


def self_test():
    """Prüft das fertige Image: CA-Zertifikate, SQLite, Schreibrechte, DCE-Start."""
    data = Path(env('DATA_DIR', 'STATE_DIR', default='/data'))
    paths = ssl.get_default_verify_paths()
    has_ca = ssl.create_default_context().cert_store_stats().get('x509_ca') or \
        (paths.capath and any(Path(paths.capath).glob('*.0')))
    if not has_ca:
        raise ConfigError('Selbsttest: keine CA-Zertifikate gefunden')
    with tempfile.TemporaryDirectory(dir=data) as tmp:
        database(Path(tmp) / 'test.sqlite3').close()
        errors = Path(tmp) / 'stderr.log'
        try:
            code = run_dce(['--help'], 60, errors)
        except OSError as err:
            raise ConfigError(f'Selbsttest: DiscordChatExporter nicht ausführbar ({err})') from None
        if code != 0:
            tail = ' | '.join(errors.read_text(errors='replace').strip().splitlines()[-3:])[:500]
            raise ConfigError(f'Selbsttest: DiscordChatExporter startet nicht (exit={code}): {tail}')
    print(f'ok: python {sys.version.split()[0]}, {ssl.OPENSSL_VERSION}, sqlite {sqlite3.sqlite_version}, '
          f'uid={os.getuid()} gid={os.getgid()}')
    return 0


def test_alert(cfg, source):
    """Testalarm über den echten Alarmweg der Quelle (Emergency mit kurzer Laufzeit)."""
    payload = {'source': source, 'title': f'[TEST] postalarm {source}',
               'message': 'Testalarm. Wenn du das liest, funktioniert die Alarmkette.',
               'url': 'https://pushover.net', 'url_title': 'Pushover'}
    mode = source_mode(cfg, source)
    for i, fields in enumerate(alert_messages({**cfg, 'emergency_expire': 120}, mode, payload)):
        if i and mode == 'burst':
            time.sleep(cfg['burst_delay'])
        push(cfg, fields)
    log.info('Testalarm %s gesendet (Modus %s)', source, mode)


# ================================================================ Hauptschleife

def worker(cfg, name, poll, interval, budget):
    db = database(cfg['data'] / 'postalarm.sqlite3')
    tracker = FailureTracker(cfg)
    failures, last_prune = 0, 0.0
    write_heartbeat(cfg['data'], name, time.time() + budget)
    try:
        while not STOP.is_set():
            with STATUS_LOCK:
                STATUS[name] = ['Abruf läuft', int(time.time())]
            failed = not poll(db, cfg, tracker)
            with STATUS_LOCK:
                STATUS[name] = ['Abruffehler' if failed else 'Abruf erfolgreich', int(time.time())]
            try:
                failed |= not deliver(db, cfg)
            except Exception as exc:
                failed = True
                log.error('Zustellung fehlgeschlagen (%s); Warteschlange bleibt erhalten', type(exc).__name__)
            if name == 'discord' and time.time() - last_prune > 86400:
                prune(db, cfg['retention_days'])
                last_prune = time.time()
            failures = min(failures + 1, 4) if failed else 0
            # Erfolg: normales Intervall. Fehler: Backoff, höchstens 15 min (auch beim Archiv).
            base = interval(db, cfg) if callable(interval) else interval
            wait = min(min(base, 300) * 2 ** failures, 900) if failures else base
            write_heartbeat(cfg['data'], name, time.time() + wait + budget)
            STOP.wait(wait)
    except Exception as exc:
        log.error('%s-Thread abgestürzt (%s); Container wird beendet', name, type(exc).__name__)
        CRASHED.set()
        STOP.set()
        raise
    finally:
        db.close()


def main():
    logging.basicConfig(level=env('LOG_LEVEL', default='INFO').upper(),
                        format='%(asctime)s %(levelname)s %(message)s', stream=sys.stdout)
    cfg = load_config()
    data = cfg['data']
    data.mkdir(parents=True, exist_ok=True)
    if os.getuid() == 0:
        log.warning('Läuft als root; PUID/PGID im Container setzen')
    lock = (data / 'postalarm.lock').open('w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise ConfigError(f'{data} wird bereits von einer anderen Instanz verwendet') from None
    for stale in data.glob('heartbeat-*'):
        stale.unlink()
    db = database(data / 'postalarm.sqlite3')
    if cfg['discord']:
        initial = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=cfg['discord']['lookback'])).isoformat()
        with db:
            for channel in cfg['discord']['channels']:
                db.execute('INSERT OR IGNORE INTO cursors VALUES (?,?)', (channel, initial))
    db.close()
    start_webui(cfg)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: STOP.set())

    threads = []
    if cfg['x']:
        x = cfg['x']
        log.info('X: %s via %s, Intervall %ds, Modus %s', ', '.join('@' + a for a in x['accounts']),
                 x['rsshub_url'], x['interval'], x['mode'])
        threads.append(('x', poll_x, x['interval'], len(x['accounts']) * x['timeout'] + 300))
    if cfg['discord']:
        d = cfg['discord']
        log.info('Discord: %d Benutzer, %d Kanäle, Intervall %ds, Modus %s, Live-Mitschnitt %s',
                 len(d['users']), len(d['channels']), d['interval'], d['mode'],
                 f"nach {d['live_dir']}" if d['live'] else 'aus')
        if d['live'] and not os.path.ismount(d['live_dir']):
            log.warning('%s ist kein gemountetes Verzeichnis: Mitschnitt geht beim Neuerstellen verloren', d['live_dir'])
        if d['active_duration'] and d['active_interval'] < d['interval']:
            log.info('Discord: nach Treffer %d min lang alle %d min', d['active_duration'] // 60,
                     d['active_interval'] // 60)
        threads.append(('discord', poll_discord, discord_interval, len(d['channels']) * d['timeout'] + 300))
    if cfg['archive']:
        a = cfg['archive']
        log.info('Discord-Archiv: %d Kanäle, alle %dh, Format %s, Medien %s, nach %s',
                 len(a['channels']), a['interval'] // 3600, a['format'][0], 'an' if a['media'] else 'aus', a['dir'])
        if not os.path.ismount(a['dir']):
            log.warning('%s ist kein gemountetes Verzeichnis: Archiv geht beim Neuerstellen des Containers verloren', a['dir'])
        threads.append(('archive', poll_archive, a['interval'], len(a['channels']) * a['timeout'] + 300))
    if cfg['gbatemp']:
        g = cfg['gbatemp']
        log.info('GBAtemp: %d Threads, Intervall %ds, Google-Drive-Ordner konfiguriert',
                 len(g['urls']), g['interval'])
        threads.append(('gbatemp', poll_gbatemp, g['interval'], len(g['urls']) * g['timeout'] + 300))
    if cfg['test_on_start']:
        for name, *_ in [t for t in threads if t[0] in ('x', 'discord')]:
            try:
                test_alert(cfg, name)
            except PushoverError as err:
                log.error('Testalarm %s fehlgeschlagen (%s)', name, err)
    if not cfg['x_enabled']:
        log.info('X deaktiviert (X_ENABLED=false)')
    if not cfg['discord_enabled']:
        log.info('Discord deaktiviert (DISCORD_ENABLED=false)')
    if not threads:
        # Alles abgeschaltet: Container bleibt gesund im Leerlauf statt in einer Neustartschleife
        log.warning('Keine aktive Quelle, postalarm wartet im Leerlauf')
        while not STOP.is_set():
            write_heartbeat(data, 'idle', time.time() + 3600)
            STOP.wait(600)
        log.info('Beendet')
        lock.close()
        return 0
    running = [threading.Thread(target=worker, args=(cfg, *t), name=t[0], daemon=True) for t in threads]
    for t in running:
        t.start()
    while not STOP.is_set() and all(t.is_alive() for t in running):
        STOP.wait(1)
    STOP.set()
    for t in running:
        t.join(timeout=30)
    log.info('Beendet')
    lock.close()
    return 1 if CRASHED.is_set() or any(t.is_alive() for t in running) else 0


def cli(argv):
    if argv[1:2] == ['--healthcheck']:
        return healthcheck()
    try:
        if argv[1:2] == ['--self-test']:
            return self_test()
        if argv[1:2] == ['--test-alert']:
            logging.basicConfig(level='INFO', format='%(asctime)s %(levelname)s %(message)s', stream=sys.stdout)
            cfg = load_config()
            source = (argv[2:3] or [''])[0]
            if source not in ('x', 'discord') or not cfg[source]:
                raise ConfigError('Aufruf: --test-alert x|discord (Quelle muss konfiguriert sein)')
            test_alert(cfg, source)
            return 0
        return main()
    except ConfigError as exc:
        logging.error('Konfigurationsfehler: %s', exc)
    except PushoverError as exc:
        logging.error('Pushover-Fehler: %s', exc)
    except Exception as exc:
        logging.error('Start fehlgeschlagen (%s): Konfiguration und Datenverzeichnis prüfen', type(exc).__name__)
    return 1


if __name__ == '__main__':
    raise SystemExit(cli(sys.argv))
, name)]
    return bool(names) and all(name.rsplit('.', 1)[-1].lower() in IMAGE_EXTENSIONS for name in names)


def attachment_key(thread_url, attachment):
    identity = [thread_url, attachment['url'], sorted(set(attachment.get('metadata', [])))]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()


def gbatemp_queue_attachments(db, cfg, thread):
    """Seed existing attachments silently, then persist new/changed ones independently of Push."""
    g = cfg['gbatemp']
    if not g.get('download_attachments', True):
        return
    url = thread['url']
    baseline_key = 'gbatemp:attachment-baseline:' + hashlib.sha256(url.encode()).hexdigest()
    baseline = kv_get(db, baseline_key, False)
    with db:
        for post in thread['posts']:
            for attachment in post.get('attachments', []):
                if not attachment_url_allowed(attachment['url']) or attachment_is_image(attachment):
                    continue
                aid = attachment_key(url, attachment)
                status = 'pending' if baseline or g.get('attachment_backfill', False) else 'baseline'
                db.execute('INSERT OR IGNORE INTO gbatemp_attachments (id, thread_url, post_id, payload, status) VALUES (?,?,?,?,?)',
                           (aid, url, post['id'], json.dumps(attachment, ensure_ascii=False), status))
        db.execute('INSERT OR REPLACE INTO kv VALUES (?,?)', (baseline_key, json.dumps(True)))
        if g.get('attachment_backfill', False):
            db.execute("UPDATE gbatemp_attachments SET status='pending' WHERE thread_url=? AND status='baseline'", (url,))


def attachment_filename(headers, attachment):
    name = headers.get_filename()
    if not name:
        for value in attachment.get('metadata', []):
            if re.fullmatch(r'[^/\\\r\n]{1,240}\.[A-Za-z0-9]{1,12}', value):
                name = value
                break
    if not name:
        slug = urllib.parse.unquote(urllib.parse.urlsplit(attachment['url']).path.rstrip('/').split('/')[-1])
        name = re.sub(r'-([a-zA-Z0-9]+)\.\d+
    g = cfg['gbatemp']
    ok = True
    folder_ok = True
    try:
        g['drive_folder_id'] = gdrive_folder(db, cfg)
        tracker.ok('Google Drive GBAtemp')
    except Exception as exc:
        message = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        tracker.failed('Google Drive GBAtemp', message)
        log.error('GBAtemp Google-Drive-Ordner nicht verfügbar: %s', message)
        folder_ok = ok = False
    for url in g['urls']:
        if STOP.is_set():
            break
        key = f'GBAtemp {url}'
        try:
            # Already starts at page 1 on every poll and follows all subsequent pages.
            thread = fetch_gbatemp_thread(g, url)
            changes, file_id = gbatemp_save_observations(db, cfg, thread)
            if folder_ok:
                gbatemp_sync_drive(db, cfg, thread, file_id)
            tracker.ok(key)
            if changes:
                log.info('GBAtemp %s: %d neue/geänderte Beiträge erfasst', thread['title'], len(changes))
        except Exception as exc:
            ok = False
            message = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
            fails = tracker.failed(key, message)
            log.warning('%s fehlgeschlagen (%d in Folge): %s', key, fails, message)
    return ok


# ================================================================ Health / Selbsttest

def write_heartbeat(data, name, deadline):
    tmp = data / f'heartbeat-{name}.tmp'
    tmp.write_text(str(int(deadline)))
    tmp.replace(data / f'heartbeat-{name}')


def healthcheck():
    data = Path(env('DATA_DIR', 'STATE_DIR', default='/data'))
    beats = sorted(b for b in data.glob('heartbeat-*') if not b.name.endswith('.tmp'))
    if not beats:
        print('kein Heartbeat')
        return 1
    for beat in beats:
        try:
            deadline = int(beat.read_text())
        except (OSError, ValueError):
            print(f'{beat.name} unlesbar')
            return 1
        if time.time() > deadline:
            print(f'{beat.name} überfällig')
            return 1
    return 0


def self_test():
    """Prüft das fertige Image: CA-Zertifikate, SQLite, Schreibrechte, DCE-Start."""
    data = Path(env('DATA_DIR', 'STATE_DIR', default='/data'))
    paths = ssl.get_default_verify_paths()
    has_ca = ssl.create_default_context().cert_store_stats().get('x509_ca') or \
        (paths.capath and any(Path(paths.capath).glob('*.0')))
    if not has_ca:
        raise ConfigError('Selbsttest: keine CA-Zertifikate gefunden')
    with tempfile.TemporaryDirectory(dir=data) as tmp:
        database(Path(tmp) / 'test.sqlite3').close()
        errors = Path(tmp) / 'stderr.log'
        try:
            code = run_dce(['--help'], 60, errors)
        except OSError as err:
            raise ConfigError(f'Selbsttest: DiscordChatExporter nicht ausführbar ({err})') from None
        if code != 0:
            tail = ' | '.join(errors.read_text(errors='replace').strip().splitlines()[-3:])[:500]
            raise ConfigError(f'Selbsttest: DiscordChatExporter startet nicht (exit={code}): {tail}')
    print(f'ok: python {sys.version.split()[0]}, {ssl.OPENSSL_VERSION}, sqlite {sqlite3.sqlite_version}, '
          f'uid={os.getuid()} gid={os.getgid()}')
    return 0


def test_alert(cfg, source):
    """Testalarm über den echten Alarmweg der Quelle (Emergency mit kurzer Laufzeit)."""
    payload = {'source': source, 'title': f'[TEST] postalarm {source}',
               'message': 'Testalarm. Wenn du das liest, funktioniert die Alarmkette.',
               'url': 'https://pushover.net', 'url_title': 'Pushover'}
    mode = source_mode(cfg, source)
    for i, fields in enumerate(alert_messages({**cfg, 'emergency_expire': 120}, mode, payload)):
        if i and mode == 'burst':
            time.sleep(cfg['burst_delay'])
        push(cfg, fields)
    log.info('Testalarm %s gesendet (Modus %s)', source, mode)


# ================================================================ Hauptschleife

def worker(cfg, name, poll, interval, budget):
    db = database(cfg['data'] / 'postalarm.sqlite3')
    tracker = FailureTracker(cfg)
    failures, last_prune = 0, 0.0
    write_heartbeat(cfg['data'], name, time.time() + budget)
    try:
        while not STOP.is_set():
            with STATUS_LOCK:
                STATUS[name] = ['Abruf läuft', int(time.time())]
            failed = not poll(db, cfg, tracker)
            with STATUS_LOCK:
                STATUS[name] = ['Abruffehler' if failed else 'Abruf erfolgreich', int(time.time())]
            try:
                failed |= not deliver(db, cfg)
            except Exception as exc:
                failed = True
                log.error('Zustellung fehlgeschlagen (%s); Warteschlange bleibt erhalten', type(exc).__name__)
            if name == 'discord' and time.time() - last_prune > 86400:
                prune(db, cfg['retention_days'])
                last_prune = time.time()
            failures = min(failures + 1, 4) if failed else 0
            # Erfolg: normales Intervall. Fehler: Backoff, höchstens 15 min (auch beim Archiv).
            base = interval(db, cfg) if callable(interval) else interval
            wait = min(min(base, 300) * 2 ** failures, 900) if failures else base
            write_heartbeat(cfg['data'], name, time.time() + wait + budget)
            STOP.wait(wait)
    except Exception as exc:
        log.error('%s-Thread abgestürzt (%s); Container wird beendet', name, type(exc).__name__)
        CRASHED.set()
        STOP.set()
        raise
    finally:
        db.close()


def main():
    logging.basicConfig(level=env('LOG_LEVEL', default='INFO').upper(),
                        format='%(asctime)s %(levelname)s %(message)s', stream=sys.stdout)
    cfg = load_config()
    data = cfg['data']
    data.mkdir(parents=True, exist_ok=True)
    if os.getuid() == 0:
        log.warning('Läuft als root; PUID/PGID im Container setzen')
    lock = (data / 'postalarm.lock').open('w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise ConfigError(f'{data} wird bereits von einer anderen Instanz verwendet') from None
    for stale in data.glob('heartbeat-*'):
        stale.unlink()
    db = database(data / 'postalarm.sqlite3')
    if cfg['discord']:
        initial = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=cfg['discord']['lookback'])).isoformat()
        with db:
            for channel in cfg['discord']['channels']:
                db.execute('INSERT OR IGNORE INTO cursors VALUES (?,?)', (channel, initial))
    db.close()
    start_webui(cfg)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: STOP.set())

    threads = []
    if cfg['x']:
        x = cfg['x']
        log.info('X: %s via %s, Intervall %ds, Modus %s', ', '.join('@' + a for a in x['accounts']),
                 x['rsshub_url'], x['interval'], x['mode'])
        threads.append(('x', poll_x, x['interval'], len(x['accounts']) * x['timeout'] + 300))
    if cfg['discord']:
        d = cfg['discord']
        log.info('Discord: %d Benutzer, %d Kanäle, Intervall %ds, Modus %s, Live-Mitschnitt %s',
                 len(d['users']), len(d['channels']), d['interval'], d['mode'],
                 f"nach {d['live_dir']}" if d['live'] else 'aus')
        if d['live'] and not os.path.ismount(d['live_dir']):
            log.warning('%s ist kein gemountetes Verzeichnis: Mitschnitt geht beim Neuerstellen verloren', d['live_dir'])
        if d['active_duration'] and d['active_interval'] < d['interval']:
            log.info('Discord: nach Treffer %d min lang alle %d min', d['active_duration'] // 60,
                     d['active_interval'] // 60)
        threads.append(('discord', poll_discord, discord_interval, len(d['channels']) * d['timeout'] + 300))
    if cfg['archive']:
        a = cfg['archive']
        log.info('Discord-Archiv: %d Kanäle, alle %dh, Format %s, Medien %s, nach %s',
                 len(a['channels']), a['interval'] // 3600, a['format'][0], 'an' if a['media'] else 'aus', a['dir'])
        if not os.path.ismount(a['dir']):
            log.warning('%s ist kein gemountetes Verzeichnis: Archiv geht beim Neuerstellen des Containers verloren', a['dir'])
        threads.append(('archive', poll_archive, a['interval'], len(a['channels']) * a['timeout'] + 300))
    if cfg['gbatemp']:
        g = cfg['gbatemp']
        log.info('GBAtemp: %d Threads, Intervall %ds, Google-Drive-Ordner konfiguriert',
                 len(g['urls']), g['interval'])
        threads.append(('gbatemp', poll_gbatemp, g['interval'], len(g['urls']) * g['timeout'] + 300))
    if cfg['test_on_start']:
        for name, *_ in [t for t in threads if t[0] in ('x', 'discord')]:
            try:
                test_alert(cfg, name)
            except PushoverError as err:
                log.error('Testalarm %s fehlgeschlagen (%s)', name, err)
    if not cfg['x_enabled']:
        log.info('X deaktiviert (X_ENABLED=false)')
    if not cfg['discord_enabled']:
        log.info('Discord deaktiviert (DISCORD_ENABLED=false)')
    if not threads:
        # Alles abgeschaltet: Container bleibt gesund im Leerlauf statt in einer Neustartschleife
        log.warning('Keine aktive Quelle, postalarm wartet im Leerlauf')
        while not STOP.is_set():
            write_heartbeat(data, 'idle', time.time() + 3600)
            STOP.wait(600)
        log.info('Beendet')
        lock.close()
        return 0
    running = [threading.Thread(target=worker, args=(cfg, *t), name=t[0], daemon=True) for t in threads]
    for t in running:
        t.start()
    while not STOP.is_set() and all(t.is_alive() for t in running):
        STOP.wait(1)
    STOP.set()
    for t in running:
        t.join(timeout=30)
    log.info('Beendet')
    lock.close()
    return 1 if CRASHED.is_set() or any(t.is_alive() for t in running) else 0


def cli(argv):
    if argv[1:2] == ['--healthcheck']:
        return healthcheck()
    try:
        if argv[1:2] == ['--self-test']:
            return self_test()
        if argv[1:2] == ['--test-alert']:
            logging.basicConfig(level='INFO', format='%(asctime)s %(levelname)s %(message)s', stream=sys.stdout)
            cfg = load_config()
            source = (argv[2:3] or [''])[0]
            if source not in ('x', 'discord') or not cfg[source]:
                raise ConfigError('Aufruf: --test-alert x|discord (Quelle muss konfiguriert sein)')
            test_alert(cfg, source)
            return 0
        return main()
    except ConfigError as exc:
        logging.error('Konfigurationsfehler: %s', exc)
    except PushoverError as exc:
        logging.error('Pushover-Fehler: %s', exc)
    except Exception as exc:
        logging.error('Start fehlgeschlagen (%s): Konfiguration und Datenverzeichnis prüfen', type(exc).__name__)
    return 1


if __name__ == '__main__':
    raise SystemExit(cli(sys.argv))
, r'.\1', slug)
    # No path components or control characters; preserve the extension.
    name = re.split(r'[/\\]', name)[-1]
    name = re.sub(r'[\x00-\x1f\x7f<>:"|?*]', '_', name).strip(' .')
    if not name:
        name = 'attachment.bin'
    if len(name) > 160:
        stem, suffix = os.path.splitext(name)
        name = stem[:140] + suffix[:20]
    return name


def attachment_image_bytes(data):
    return (data.startswith((b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff', b'GIF87a', b'GIF89a',
                             b'BM', b'II*\x00', b'MM\x00*', b'\x00\x00\x01\x00'))
            or (data.startswith(b'RIFF') and data[8:12] == b'WEBP')
            or (data[4:8] == b'ftyp' and data[8:12] in (b'avif', b'heic', b'heix', b'mif1'))
            or b'<svg' in data[:512].lower())


def download_gbatemp_attachment(cfg, attachment, target):
    """Download only native public attachment links; never follow arbitrary external links."""
    if not attachment_url_allowed(attachment['url']) or attachment_is_image(attachment):
        raise AttachmentSkip('Bild oder nicht öffentlicher GBAtemp-Anhang')
    request = urllib.request.Request(attachment['url'], headers={
        'User-Agent': 'Mozilla/5.0 (compatible; postalarm/1.0; +https://github.com/cosmicflow2512/postalarm)',
        'Accept': '*/*', 'Accept-Encoding': 'identity'})
    opener = urllib.request.build_opener(AttachmentRedirect())
    limit = cfg['gbatemp']['attachment_max_bytes']
    deadline = time.monotonic() + 180
    sha = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False)
    size = 0
    with opener.open(request, timeout=30) as response:
        if not attachment_url_allowed(response.geturl()):
            raise AttachmentSkip('Ungültige Download-Adresse')
        mime = response.headers.get_content_type().lower()
        name = attachment_filename(response.headers, attachment)
        if mime.startswith('image/') or name.rsplit('.', 1)[-1].lower() in IMAGE_EXTENSIONS:
            raise AttachmentSkip('Bilddatei')
        if mime in ('text/html', 'application/xhtml+xml') and response.headers.get_content_disposition() != 'attachment':
            raise RuntimeError('GBAtemp lieferte eine Webseite statt einer Datei')
        length = response.headers.get('Content-Length')
        if length and length.isdigit() and int(length) > limit:
            raise AttachmentSkip('Datei überschreitet das Größenlimit')
        while True:
            if STOP.is_set() or time.monotonic() > deadline:
                raise RuntimeError('Anhang-Download abgebrochen oder Timeout')
            chunk = response.read(256 * 1024)
            if not chunk:
                break
            if size == 0:
                if attachment_image_bytes(chunk):
                    raise AttachmentSkip('Bilddatei')
                if (b'<html' in chunk[:512].lower() or b'<!doctype html' in chunk[:512].lower()) and response.headers.get_content_disposition() != 'attachment':
                    raise RuntimeError('GBAtemp lieferte eine HTML-Seite statt einer Datei')
            size += len(chunk)
            if size > limit:
                raise AttachmentSkip('Datei überschreitet das Größenlimit')
            sha.update(chunk)
            md5.update(chunk)
            target.write(chunk)
        if length and length.isdigit() and int(length) != size:
            raise RuntimeError('Anhang unvollständig heruntergeladen')
    if not size:
        raise AttachmentSkip('Leere Datei')
    target.seek(0)
    return name, size, sha.hexdigest(), md5.hexdigest()


def attachment_drive_request(cfg, url, method='GET', data=None, headers=None, allow=()):
    """No redirects or credential leakage; return status, headers and bounded JSON body."""
    if urllib.parse.urlsplit(url).scheme != 'https' or urllib.parse.urlsplit(url).hostname != 'www.googleapis.com':
        raise RuntimeError('Ungültiger Google-Drive-Endpunkt')
    for attempt in range(2):
        auth = {'Authorization': 'Bearer ' + gdrive_access_token(cfg), 'User-Agent': 'postalarm'}
        auth.update(headers or {})
        req = urllib.request.Request(url, data=data, method=method, headers=auth)
        try:
            with urllib.request.build_opener(DriveNoRedirect()).open(req, timeout=45) as response:
                return response.status, response.headers, response.read(1024 * 1024)
        except urllib.error.HTTPError as err:
            with err:
                if err.code in allow:
                    return err.code, err.headers, err.read(1024 * 1024)
                if err.code == 401 and attempt == 0:
                    cfg['gbatemp']['drive_token'] = None
                    cfg['gbatemp']['drive_token_expiry'] = 0
                    continue
                raise RuntimeError(f'Google Drive HTTP {err.code} (Anhang)') from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise RuntimeError('Google-Drive-Anhang-Upload fehlgeschlagen') from None
    raise RuntimeError('Google-Drive-Anmeldung fehlgeschlagen')


def attachment_drive_id(cfg):
    _, _, body = attachment_drive_request(cfg, 'https://www.googleapis.com/drive/v3/files/generateIds?count=1&space=drive')
    ids = json.loads(body).get('ids', [])
    if not ids:
        raise RuntimeError('Google Drive lieferte keine Datei-ID')
    return ids[0]


def attachment_drive_get(cfg, file_id):
    url = 'https://www.googleapis.com/drive/v3/files/' + urllib.parse.quote(file_id, safe='')
    status, _, body = attachment_drive_request(cfg, url + '?fields=id,trashed,size,md5Checksum,mimeType&supportsAllDrives=true', allow=(404,))
    return None if status == 404 else json.loads(body)


def attachment_drive_folder(db, cfg, thread_url):
    key = 'gbatemp:attachment-folder:' + hashlib.sha256(thread_url.encode()).hexdigest()
    folder_id = kv_get(db, key)
    if not folder_id:
        folder_id = attachment_drive_id(cfg)
        kv_set(db, key, folder_id)
    existing = attachment_drive_get(cfg, folder_id)
    if not existing:
        thread_id = thread_url.rstrip('/').rsplit('.', 1)[-1]
        metadata = {'id': folder_id, 'name': 'Anhänge – Thread ' + thread_id,
                    'mimeType': 'application/vnd.google-apps.folder',
                    'parents': [cfg['gbatemp']['drive_folder_id']]}
        attachment_drive_request(cfg, 'https://www.googleapis.com/drive/v3/files?supportsAllDrives=true',
                                 'POST', json.dumps(metadata).encode(),
                                 {'Content-Type': 'application/json; charset=utf-8'}, allow=(409,))
        existing = attachment_drive_get(cfg, folder_id)
    if not existing or existing.get('trashed') or existing.get('mimeType') != 'application/vnd.google-apps.folder':
        raise RuntimeError('GBAtemp-Anhang-Ordner nicht verfügbar')
    return folder_id


def upload_gbatemp_attachment(cfg, file_id, folder_id, filename, stream, size, md5, sha):
    """Use a preallocated Drive ID and resumable upload; retry cannot create a duplicate."""
    existing = attachment_drive_get(cfg, file_id)
    if existing:
        if not existing.get('trashed') and existing.get('md5Checksum') == md5 and str(existing.get('size')) == str(size):
            return
        raise RuntimeError('Google-Drive-Datei-ID existiert mit abweichendem Inhalt')
    metadata = {'id': file_id, 'name': filename, 'parents': [folder_id],
                'appProperties': {'postalarm_sha256': sha}}
    status, headers, _ = attachment_drive_request(
        cfg, 'https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&supportsAllDrives=true&fields=id,md5Checksum,size',
        'POST', json.dumps(metadata).encode(), {'Content-Type': 'application/json; charset=utf-8',
        'X-Upload-Content-Type': 'application/octet-stream', 'X-Upload-Content-Length': str(size)}, allow=(409,))
    if status != 409:
        session = headers.get('Location')
        if not session:
            raise RuntimeError('Google Drive lieferte keine Upload-Sitzung')
        offset = 0
        deadline = time.monotonic() + 240
        while offset < size:
            if STOP.is_set() or time.monotonic() > deadline:
                raise RuntimeError('Anhang-Upload abgebrochen oder Timeout')
            stream.seek(offset)
            data = stream.read(min(ATTACHMENT_CHUNK, size - offset))
            if not data:
                raise RuntimeError('Lokale Anhang-Datei unvollständig')
            end = offset + len(data) - 1
            status, response_headers, _ = attachment_drive_request(cfg, session, 'PUT', data,
                {'Content-Type': 'application/octet-stream', 'Content-Range': f'bytes {offset}-{end}/{size}'}, allow=(308,))
            if status in (200, 201):
                break
            match = re.fullmatch(r'bytes=0-(\d+)', response_headers.get('Range', ''))
            if status != 308 or not match or not offset < int(match.group(1)) + 1 <= end + 1:
                raise RuntimeError('Google Drive bestätigte keinen Upload-Fortschritt')
            offset = int(match.group(1)) + 1
    existing = attachment_drive_get(cfg, file_id)
    if not existing or existing.get('trashed') or existing.get('md5Checksum') != md5 or str(existing.get('size')) != str(size):
        raise RuntimeError('Google-Drive-Anhang konnte nicht verifiziert werden')


def process_gbatemp_attachments(db, cfg):
    """Bound work per poll. Failed transfers are retried; no file is executed or extracted."""
    g = cfg['gbatemp']
    if not g.get('download_attachments', True):
        return
    # Only active threads, and one download per poll so large files do not starve monitoring.
    urls = g['urls']
    if not urls:
        return
    placeholders = ','.join('?' for _ in urls)
    row = db.execute(f"SELECT id, thread_url, post_id, payload, attempts, drive_id, sha256 FROM gbatemp_attachments "
                     f"WHERE status='pending' AND retry_at<=? AND thread_url IN ({placeholders}) "
                     "ORDER BY retry_at, rowid LIMIT 1", (int(time.time()), *urls)).fetchone()
    if not row:
        return
    aid, url, post_id, payload, attempts, file_id, previous_sha = row
    try:
        with tempfile.TemporaryFile(dir=cfg['data']) as stream:
            name, size, sha, md5 = download_gbatemp_attachment(cfg, json.loads(payload), stream)
            if previous_sha and previous_sha != sha:
                # A server-side replacement under the same URL needs a new Drive object.
                file_id = ''
            duplicate = db.execute("SELECT drive_id FROM gbatemp_attachments WHERE thread_url=? AND sha256=? AND status='done' LIMIT 1",
                                   (url, sha)).fetchone()
            if duplicate:
                file_id = duplicate[0]
            else:
                folder_id = attachment_drive_folder(db, cfg, url)
                if not file_id:
                    file_id = attachment_drive_id(cfg)
                with db:
                    db.execute('UPDATE gbatemp_attachments SET drive_id=?, sha256=?, filename=? WHERE id=?',
                               (file_id, sha, name, aid))
                upload_gbatemp_attachment(cfg, file_id, folder_id, f'{post_id}-{name}', stream, size, md5, sha)
            with db:
                db.execute("UPDATE gbatemp_attachments SET status='done', drive_id=?, sha256=?, filename=? WHERE id=?",
                           (file_id, sha, name, aid))
            log.info('GBAtemp-Anhang #%s: %d Bytes in Drive archiviert', post_id, size)
    except AttachmentSkip as exc:
        with db:
            db.execute("UPDATE gbatemp_attachments SET status='skipped' WHERE id=?", (aid,))
        log.info('GBAtemp-Anhang #%s übersprungen: %s', post_id, exc)
    except Exception as exc:
        delay = min(3600, 60 * 2 ** min(attempts, 6))
        with db:
            db.execute('UPDATE gbatemp_attachments SET attempts=attempts+1, retry_at=? WHERE id=?',
                       (int(time.time()) + delay, aid))
        # Never log session URLs or remote response bodies.
        log.warning('GBAtemp-Anhang #%s: %s, neuer Versuch frühestens in %ds',
                    post_id, type(exc).__name__, delay)



def poll_gbatemp(db, cfg, tracker):
    g = cfg['gbatemp']
    ok = True
    folder_ok = True
    try:
        g['drive_folder_id'] = gdrive_folder(db, cfg)
        tracker.ok('Google Drive GBAtemp')
    except Exception as exc:
        message = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        tracker.failed('Google Drive GBAtemp', message)
        log.error('GBAtemp Google-Drive-Ordner nicht verfügbar: %s', message)
        folder_ok = ok = False
    for url in g['urls']:
        if STOP.is_set():
            break
        key = f'GBAtemp {url}'
        try:
            # Already starts at page 1 on every poll and follows all subsequent pages.
            thread = fetch_gbatemp_thread(g, url)
            changes, file_id = gbatemp_save_observations(db, cfg, thread)
            if folder_ok:
                gbatemp_sync_drive(db, cfg, thread, file_id)
            tracker.ok(key)
            if changes:
                log.info('GBAtemp %s: %d neue/geänderte Beiträge erfasst', thread['title'], len(changes))
        except Exception as exc:
            ok = False
            message = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
            fails = tracker.failed(key, message)
            log.warning('%s fehlgeschlagen (%d in Folge): %s', key, fails, message)
    return ok


# ================================================================ Health / Selbsttest

def write_heartbeat(data, name, deadline):
    tmp = data / f'heartbeat-{name}.tmp'
    tmp.write_text(str(int(deadline)))
    tmp.replace(data / f'heartbeat-{name}')


def healthcheck():
    data = Path(env('DATA_DIR', 'STATE_DIR', default='/data'))
    beats = sorted(b for b in data.glob('heartbeat-*') if not b.name.endswith('.tmp'))
    if not beats:
        print('kein Heartbeat')
        return 1
    for beat in beats:
        try:
            deadline = int(beat.read_text())
        except (OSError, ValueError):
            print(f'{beat.name} unlesbar')
            return 1
        if time.time() > deadline:
            print(f'{beat.name} überfällig')
            return 1
    return 0


def self_test():
    """Prüft das fertige Image: CA-Zertifikate, SQLite, Schreibrechte, DCE-Start."""
    data = Path(env('DATA_DIR', 'STATE_DIR', default='/data'))
    paths = ssl.get_default_verify_paths()
    has_ca = ssl.create_default_context().cert_store_stats().get('x509_ca') or \
        (paths.capath and any(Path(paths.capath).glob('*.0')))
    if not has_ca:
        raise ConfigError('Selbsttest: keine CA-Zertifikate gefunden')
    with tempfile.TemporaryDirectory(dir=data) as tmp:
        database(Path(tmp) / 'test.sqlite3').close()
        errors = Path(tmp) / 'stderr.log'
        try:
            code = run_dce(['--help'], 60, errors)
        except OSError as err:
            raise ConfigError(f'Selbsttest: DiscordChatExporter nicht ausführbar ({err})') from None
        if code != 0:
            tail = ' | '.join(errors.read_text(errors='replace').strip().splitlines()[-3:])[:500]
            raise ConfigError(f'Selbsttest: DiscordChatExporter startet nicht (exit={code}): {tail}')
    print(f'ok: python {sys.version.split()[0]}, {ssl.OPENSSL_VERSION}, sqlite {sqlite3.sqlite_version}, '
          f'uid={os.getuid()} gid={os.getgid()}')
    return 0


def test_alert(cfg, source):
    """Testalarm über den echten Alarmweg der Quelle (Emergency mit kurzer Laufzeit)."""
    payload = {'source': source, 'title': f'[TEST] postalarm {source}',
               'message': 'Testalarm. Wenn du das liest, funktioniert die Alarmkette.',
               'url': 'https://pushover.net', 'url_title': 'Pushover'}
    mode = source_mode(cfg, source)
    for i, fields in enumerate(alert_messages({**cfg, 'emergency_expire': 120}, mode, payload)):
        if i and mode == 'burst':
            time.sleep(cfg['burst_delay'])
        push(cfg, fields)
    log.info('Testalarm %s gesendet (Modus %s)', source, mode)


# ================================================================ Hauptschleife

def worker(cfg, name, poll, interval, budget):
    db = database(cfg['data'] / 'postalarm.sqlite3')
    tracker = FailureTracker(cfg)
    failures, last_prune = 0, 0.0
    write_heartbeat(cfg['data'], name, time.time() + budget)
    try:
        while not STOP.is_set():
            with STATUS_LOCK:
                STATUS[name] = ['Abruf läuft', int(time.time())]
            failed = not poll(db, cfg, tracker)
            with STATUS_LOCK:
                STATUS[name] = ['Abruffehler' if failed else 'Abruf erfolgreich', int(time.time())]
            try:
                failed |= not deliver(db, cfg)
            except Exception as exc:
                failed = True
                log.error('Zustellung fehlgeschlagen (%s); Warteschlange bleibt erhalten', type(exc).__name__)
            if name == 'discord' and time.time() - last_prune > 86400:
                prune(db, cfg['retention_days'])
                last_prune = time.time()
            failures = min(failures + 1, 4) if failed else 0
            # Erfolg: normales Intervall. Fehler: Backoff, höchstens 15 min (auch beim Archiv).
            base = interval(db, cfg) if callable(interval) else interval
            wait = min(min(base, 300) * 2 ** failures, 900) if failures else base
            write_heartbeat(cfg['data'], name, time.time() + wait + budget)
            STOP.wait(wait)
    except Exception as exc:
        log.error('%s-Thread abgestürzt (%s); Container wird beendet', name, type(exc).__name__)
        CRASHED.set()
        STOP.set()
        raise
    finally:
        db.close()


def main():
    logging.basicConfig(level=env('LOG_LEVEL', default='INFO').upper(),
                        format='%(asctime)s %(levelname)s %(message)s', stream=sys.stdout)
    cfg = load_config()
    data = cfg['data']
    data.mkdir(parents=True, exist_ok=True)
    if os.getuid() == 0:
        log.warning('Läuft als root; PUID/PGID im Container setzen')
    lock = (data / 'postalarm.lock').open('w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise ConfigError(f'{data} wird bereits von einer anderen Instanz verwendet') from None
    for stale in data.glob('heartbeat-*'):
        stale.unlink()
    db = database(data / 'postalarm.sqlite3')
    if cfg['discord']:
        initial = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=cfg['discord']['lookback'])).isoformat()
        with db:
            for channel in cfg['discord']['channels']:
                db.execute('INSERT OR IGNORE INTO cursors VALUES (?,?)', (channel, initial))
    db.close()
    start_webui(cfg)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: STOP.set())

    threads = []
    if cfg['x']:
        x = cfg['x']
        log.info('X: %s via %s, Intervall %ds, Modus %s', ', '.join('@' + a for a in x['accounts']),
                 x['rsshub_url'], x['interval'], x['mode'])
        threads.append(('x', poll_x, x['interval'], len(x['accounts']) * x['timeout'] + 300))
    if cfg['discord']:
        d = cfg['discord']
        log.info('Discord: %d Benutzer, %d Kanäle, Intervall %ds, Modus %s, Live-Mitschnitt %s',
                 len(d['users']), len(d['channels']), d['interval'], d['mode'],
                 f"nach {d['live_dir']}" if d['live'] else 'aus')
        if d['live'] and not os.path.ismount(d['live_dir']):
            log.warning('%s ist kein gemountetes Verzeichnis: Mitschnitt geht beim Neuerstellen verloren', d['live_dir'])
        if d['active_duration'] and d['active_interval'] < d['interval']:
            log.info('Discord: nach Treffer %d min lang alle %d min', d['active_duration'] // 60,
                     d['active_interval'] // 60)
        threads.append(('discord', poll_discord, discord_interval, len(d['channels']) * d['timeout'] + 300))
    if cfg['archive']:
        a = cfg['archive']
        log.info('Discord-Archiv: %d Kanäle, alle %dh, Format %s, Medien %s, nach %s',
                 len(a['channels']), a['interval'] // 3600, a['format'][0], 'an' if a['media'] else 'aus', a['dir'])
        if not os.path.ismount(a['dir']):
            log.warning('%s ist kein gemountetes Verzeichnis: Archiv geht beim Neuerstellen des Containers verloren', a['dir'])
        threads.append(('archive', poll_archive, a['interval'], len(a['channels']) * a['timeout'] + 300))
    if cfg['gbatemp']:
        g = cfg['gbatemp']
        log.info('GBAtemp: %d Threads, Intervall %ds, Google-Drive-Ordner konfiguriert',
                 len(g['urls']), g['interval'])
        threads.append(('gbatemp', poll_gbatemp, g['interval'], len(g['urls']) * g['timeout'] + 300))
    if cfg['test_on_start']:
        for name, *_ in [t for t in threads if t[0] in ('x', 'discord')]:
            try:
                test_alert(cfg, name)
            except PushoverError as err:
                log.error('Testalarm %s fehlgeschlagen (%s)', name, err)
    if not cfg['x_enabled']:
        log.info('X deaktiviert (X_ENABLED=false)')
    if not cfg['discord_enabled']:
        log.info('Discord deaktiviert (DISCORD_ENABLED=false)')
    if not threads:
        # Alles abgeschaltet: Container bleibt gesund im Leerlauf statt in einer Neustartschleife
        log.warning('Keine aktive Quelle, postalarm wartet im Leerlauf')
        while not STOP.is_set():
            write_heartbeat(data, 'idle', time.time() + 3600)
            STOP.wait(600)
        log.info('Beendet')
        lock.close()
        return 0
    running = [threading.Thread(target=worker, args=(cfg, *t), name=t[0], daemon=True) for t in threads]
    for t in running:
        t.start()
    while not STOP.is_set() and all(t.is_alive() for t in running):
        STOP.wait(1)
    STOP.set()
    for t in running:
        t.join(timeout=30)
    log.info('Beendet')
    lock.close()
    return 1 if CRASHED.is_set() or any(t.is_alive() for t in running) else 0


def cli(argv):
    if argv[1:2] == ['--healthcheck']:
        return healthcheck()
    try:
        if argv[1:2] == ['--self-test']:
            return self_test()
        if argv[1:2] == ['--test-alert']:
            logging.basicConfig(level='INFO', format='%(asctime)s %(levelname)s %(message)s', stream=sys.stdout)
            cfg = load_config()
            source = (argv[2:3] or [''])[0]
            if source not in ('x', 'discord') or not cfg[source]:
                raise ConfigError('Aufruf: --test-alert x|discord (Quelle muss konfiguriert sein)')
            test_alert(cfg, source)
            return 0
        return main()
    except ConfigError as exc:
        logging.error('Konfigurationsfehler: %s', exc)
    except PushoverError as exc:
        logging.error('Pushover-Fehler: %s', exc)
    except Exception as exc:
        logging.error('Start fehlgeschlagen (%s): Konfiguration und Datenverzeichnis prüfen', type(exc).__name__)
    return 1


if __name__ == '__main__':
    raise SystemExit(cli(sys.argv))
