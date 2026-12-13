import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
import base64
from calendar import monthrange
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from .data import Archive, validate_root
from .demo import DemoArchive
from .library import export_selection_key
from .exporting import FORMATS, export_index, export_session, clean, export_folder_name, safe_name, unused_folder
from .avatars import AvatarStore, image_type, avatar_host, snapshot_avatar
from .media_codec import is_flac_message
from .resources import BatchMediaIndex
from .version import VERSION,APP_NAME,TUTORIAL_REVISION
from .paths import app_data_root, atomic_write_bytes
from .export_options import export_preferences,is_system_message
from .themes import ACCENT_IDS,palette,accent_choices
from .archive_packaging import archive_files, public_options, update_options, export_options, package_folder, folder_sizes
from .diagnostics import ConnectionProblem, environment
from .streaming import run_export_workers
from . import storage
from wx4 import WECHAT_TIME_ZONE
from wx4.forward import build_forward

SORT_FIELDS=('frequentExport','name','memberCount','id','lastActivity','exportedCount')


class SessionSnapshot(NamedTuple):
    root: str
    ids: frozenset[str]
    avatar_sources: tuple
    avatar_urls: dict[str, str]


def session_sort(value):
    if not isinstance(value,dict) or value.get('field') not in SORT_FIELDS or value.get('order') not in ('asc','desc'):
        raise ValueError('会话排序选项无效')
    return {'field':value['field'],'order':value['order']}


def task_category(task):
    category=task.get('category') or task.get('format')
    if category in ('moments','stickers','favorites'):return category
    return 'sessions' if task.get('kind') in ('export','connect') else 'other'


class Cancelled(Exception):
    pass


def atomic_json(path, data):
    atomic_write_bytes(path, json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8'))


def options_from(payload):
    result = {'query': str(payload.get('query', ''))[:200], 'kind': payload.get('kind', 'all')}
    result.update(export_preferences(payload))
    if result['kind'] not in ('all','text','image','voice','video','file','link','system'):
        raise ValueError('消息类型不受支持')
    start = payload.get('start')
    if payload.get('timeRange') == 'recent':
        today = datetime.now(WECHAT_TIME_ZONE).date()
        year, month = divmod(today.year * 12 + today.month - 1 - 3, 12)
        month += 1
        start = today.replace(year=year, month=month, day=min(today.day, monthrange(year, month)[1])).isoformat()
    for key, value, tail in [('start', start, 'T00:00:00'), ('end', payload.get('end'), 'T23:59:59')]:
        if value:
            value=str(value)
            normalized=value[:16]+(':00' if key=='start' else ':59') if 'T' in value else value[:10]+tail
            result[key] = int(datetime.fromisoformat(normalized).replace(
                tzinfo=WECHAT_TIME_ZONE).timestamp())
    if result.get('start', 0) > result.get('end', 10**12):
        raise ValueError('开始日期不能晚于结束日期')
    return result


class Service:
    def __init__(self, assets, root=None):
        self.assets = Path(assets)
        self.root = Path(root) if root else app_data_root()
        self.root.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root/'config.json'
        self.lock = threading.RLock()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='archive-jobs')
        self.events = {}
        self.accounts = {}
        self._moments_preview_cache={}
        self._session_snapshot = None
        self._library_epoch = 0
        self._storage_epoch = 0
        self._startup_reconnect_done = False
        self._startup_reconnect_result = None
        self._updating=False
        self._closed=False
        self._maintenance=False
        self._cache_readers=0
        self._storage_timer=None
        self.config = {'theme':'light', 'accent':'violet', 'export_dir': str(Path.home()/'Documents'/APP_NAME/'exports'),
                       'library': None, 'tasks': []}
        if self.config_path.exists():
            try:
                saved = json.loads(self.config_path.read_text(encoding='utf-8'))
                if isinstance(saved, dict):
                    self.config.update(saved)
            except (OSError, ValueError):
                pass
        if self.config.get('theme') not in ('light', 'dark'):
            self.config['theme'] = 'light'
        if not isinstance(self.config.get('export_dir'), str) or not self.config['export_dir']:
            self.config['export_dir'] = str(Path.home()/'Documents'/APP_NAME/'exports')
        tasks = self.config.get('tasks')
        self.config['tasks'] = [task for task in tasks if isinstance(task, dict)
                                and all(isinstance(task.get(key), str) for key in ('id', 'kind', 'status'))] if isinstance(tasks, list) else []
        selections = self.config.get('last_export_selections')
        self.config['last_export_selections'] = {
            key: list(dict.fromkeys(session for session in values if isinstance(session, str) and session))
            for key, values in selections.items() if isinstance(values, list)
        } if isinstance(selections, dict) else {}
        library = self.config.get('library')
        if not isinstance(library, dict) or not any(isinstance(library.get(key), str) for key in ('root', 'account_dir')):
            self.config['library'] = None
        else:
            if not isinstance(library.get('root'), str):
                library['root'] = ''
            library.setdefault('name', Path(library['root']).name or '本地归档')
            if not isinstance(library.get('profile'), dict):
                library['profile'] = {}
        if not isinstance(self.config.get('storage_dir'), str):
            self.config.pop('storage_dir', None)
        history = self.config.get('storage_history')
        self.config['storage_history'] = [path for path in history if isinstance(path, str) and path] if isinstance(history, list) else []
        self._storage_history_pending = bool(self.config['storage_history'])
        if not storage.valid_limit(self.config.get('storage_limit_gb')):
            self.config['storage_limit_gb'] = 0
        self._startup_storage_limit = self.config['storage_limit_gb']
        legacy_export=str(Path.home()/'Documents'/'WeChatExporter'/'exports')
        if os.path.normcase(os.path.normpath(self.config['export_dir']))==os.path.normcase(os.path.normpath(legacy_export)):
            self.config['export_dir']=str(Path.home()/'Documents'/APP_NAME/'exports')
        for task in self.config['tasks']:
            if task['status'] in ('queued','running'):
                task.update(status='interrupted', detail='上次运行已中断，请重新创建任务。')
        self.library = self.config.get('library')
        if not isinstance(self.config.get('storage_id'), str) or not self.config['storage_id']:
            self.config['storage_id'] = uuid.uuid4().hex
        self.storage_root = self.root.resolve()
        self.storage_warning = ''
        try:
            configured_root = self.config.get('storage_dir')
            if configured_root:
                self.storage_root = storage.managed_root(self, Path(configured_root).absolute())
        except (OSError, ValueError):
            self.storage_warning = '设置的缓存目录暂不可用，请连接原磁盘后再使用缓存或迁移。'
        self._demo_previous = None
        try:self.config['session_sort']=session_sort(self.config.get('session_sort'))
        except ValueError:self.config['session_sort']={'field':'lastActivity','order':'desc'}
        if not isinstance(self.config.get('accent'),str) or self.config['accent'] not in ACCENT_IDS:self.config['accent']='violet'
        self.config['image_recovery_skip_help']=self.config.get('image_recovery_skip_help') is True
        self.config['storage_limit_help_hidden']=self.config.get('storage_limit_help_hidden') is True
        self.config['moments_timeline_help_hidden']=self.config.get('moments_timeline_help_hidden') is True
        self.config['favorites_help_hidden']=self.config.get('favorites_help_hidden') is True
        seen=self.config.get('tutorials_seen')
        self.config['tutorials_seen']={kind:seen.get(kind,'') if isinstance(seen,dict) and isinstance(seen.get(kind),str) else ''
                                      for kind in ('app','moments','stickers','favorites')}
        self.config.pop('asset_tutorials',None)
        self.config.pop('app_onboarding_seen',None)
        # Capture before the frontend marks the tutorial as shown. The first
        # process must stay manual even after closing/reloading its tutorial.
        self._startup_reconnect_allowed = self.config['tutorials_seen']['app']==TUTORIAL_REVISION
        from .online import OnlineChannel
        self.online=OnlineChannel(self)
        if self._startup_storage_limit or self._storage_history_pending:
            self._schedule_storage_check(10)

    def appearance(self):return palette(self.config['theme'],self.config['accent'])

    def export_theme(self):
        with self.lock:return {'mode':self.config['theme'],'accent':self.config['accent']}

    def save(self):
        with self.lock:
            finished = [t for t in self.config['tasks'] if t['status'] not in ('queued', 'running')][-80:]
            keep = {t['id'] for t in finished}
            tasks = [t for t in self.config['tasks'] if t['status'] in ('queued', 'running') or t['id'] in keep]
            atomic_json(self.config_path, {**self.config, 'tasks': tasks})
            self.config['tasks'] = tasks
            tracked = {t['id'] for t in self.config['tasks']}
            self.events = {key: event for key, event in self.events.items() if key in tracked}

    def archive(self, library=None, *, identity_from=None):
        with self.lock:
            lib = library or self.library
            snapshot = self._session_snapshot
            cache_root = self.storage_root
        if not lib:
            raise ValueError('请先连接微信、打开备份，或进入演示模式。')
        if not lib.get('demo') and not lib.get('root'):
            raise ValueError('聊天快照不可用，请重新连接微信。')
        if lib.get('demo'):
            return DemoArchive()
        ids = snapshot.ids if snapshot and snapshot.root == lib['root'] else None
        return Archive(lib, cache_root=cache_root, identity_from=identity_from, session_ids=ids)

    @contextmanager
    def cache_access(self):
        with self.lock:
            if self._closed or self._updating:
                raise ValueError('软件正在退出或准备更新，请稍候。')
            if self._maintenance:
                raise ValueError('正在管理缓存，请稍后读取资源。')
            self._cache_readers += 1
        try:
            yield
        finally:
            with self.lock:
                self._cache_readers -= 1

    @contextmanager
    def read_archive(self, library=None):
        with self.cache_access():
            archive = self.archive(library)
            try:
                yield archive
            finally:
                archive.close()

    def avatar(self,url):
        with self.cache_access():
            if not isinstance(url,str) or len(url)>4096:return {'url':''}
            with self.lock:
                library = self.library or {}
                snapshot = self._session_snapshot
            root = library.get('root')
            cache = AvatarStore(None, self.storage_root/'avatar-cache',
                                Path(root).parent/'avatar-cache' if root and not library.get('demo') else None)
            if url.startswith('moect-avatar:'):
                from urllib.parse import unquote
                if not root or library.get('demo'):return {'url':''}
                identity=hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()[:16]
                prefix='moect-avatar:'+identity+':'
                if not url.startswith(prefix):return {'url':''}
                username = unquote(url[len(prefix):])
                if snapshot and snapshot.root == root and username in snapshot.avatar_urls:
                    blob = snapshot_avatar(snapshot.avatar_sources, username)
                    if not blob:
                        blob = cache.url_blob(snapshot.avatar_urls[username], download=True)
                else:
                    with self.read_archive(library) as archive:
                        blob = archive.avatars.blob(username, download=True)
            else:
                if not avatar_host(url):return {'url':''}
                blob = cache.url_blob(url, download=True)
            return {'url':'data:'+image_type(blob)[1]+';base64,'+base64.b64encode(blob).decode() if blob else ''}

    def state(self):
        with self.lock:
            lib = self.library
            return {'version':VERSION, 'theme':self.config['theme'],
                    'online':self.online.status(),
                    'session_sort':dict(self.config['session_sort']),
                    'last_export_available':bool(self.config['last_export_selections'].get(export_selection_key(lib))),
                    'accent':self.config['accent'],'accents':accent_choices(),'appearance':self.appearance(),
                    'export_dir':self.config['export_dir'],
                    'archive_options':public_options(self.config.get('archive_options')),
                    'image_recovery_skip_help':self.config['image_recovery_skip_help'],
                    'storage_dir':str(self.storage_root),'storage_warning':self.storage_warning,'storage_busy':self._maintenance,
                    'storage_limit_gb':self.config['storage_limit_gb'],
                    'storage_limit_help_hidden':self.config['storage_limit_help_hidden'],
                    'moments_timeline_help_hidden':self.config['moments_timeline_help_hidden'],
                    'favorites_help_hidden':self.config['favorites_help_hidden'],
                    'library':dict(name=lib.get('profile',{}).get('name') or lib['name'],
                                   profile=lib.get('profile',{}),demo=lib.get('demo', False),
                                   live=bool(lib.get('account_dir')),assets_revision=lib.get('assets_revision',''),
                                   data_revision=hashlib.sha256((lib.get('root','')+lib.get('assets_revision','')+lib.get('media_revision','')).encode()).hexdigest()[:16],
                                   imported_at=lib.get('imported_at','')) if lib else None,
                    'tasks': [self.public_task(t) for t in reversed(self.config['tasks'])]}

    def last_export_sessions(self):
        with self.lock:
            return list(self.config['last_export_selections'].get(export_selection_key(self.library), ()))

    @staticmethod
    def public_task(t):
        result={k:v for k,v in t.items() if k not in ('folder','files','session_progress')}
        if t.get('session_progress'):
            result['has_session_progress'] = True
        result['category']=task_category(t)
        files=t.get('files') or []
        if files:
            result['title']='、'.join(f['name'] for f in files)
            result.setdefault('format',files[0].get('format',''))
            result.setdefault('start_time',files[0].get('start_time'))
            result.setdefault('end_time',files[-1].get('end_time'))
        return result

    def task_session_progress(self, payload):
        job_id = payload.get('id')
        offset = payload.get('offset', 0)
        if not isinstance(job_id, str) or type(offset) is not int or offset < 0:
            raise ValueError('批量任务分页参数无效')
        limit = 40
        with self.lock:
            task = next((t for t in self.config['tasks'] if t['id'] == job_id), {})
            saved = task.get('session_progress')
            rows = saved if isinstance(saved, list) else []
            result = []
            parent_status = task.get('status')
            for row in rows[offset:offset+limit]:
                if not isinstance(row, dict):
                    continue
                item = dict(row)
                if parent_status in ('failed', 'cancelled', 'interrupted'):
                    if item.get('status') == 'completed':
                        item['status'] = 'discarded'
                    elif item.get('status') in ('queued', 'running'):
                        item['status'] = 'interrupted' if parent_status == 'failed' else parent_status
                result.append(item)
        return {'rows':result, 'total':len(rows), 'limit':limit}

    def hydrate_profile(self,archive,lib):
        if isinstance(archive,Archive):
            profile = archive.profile()
            with self.lock:
                lib.update(profile=profile, wxid=profile['wxid'], name=profile['name'])

    def _new_job(self, kind, title, persist=True):
        with self.lock:
            if self._closed:raise ValueError('软件正在退出，请稍候。')
            if self._maintenance and kind not in ('storage_migrate', 'storage_cleanup'):
                raise ValueError('正在整理缓存位置，请等待存储任务完成。')
            if self.storage_warning and kind in ('connect', 'export', 'refresh_assets', 'recover_images'):
                raise ValueError(self.storage_warning)
            if self._updating:raise ValueError('正在准备软件更新，请稍候。')
            if kind != 'export' and sum(t['kind'] != 'export' and t['status'] in ('queued','running') for t in self.config['tasks']) >= 10:
                raise ValueError('任务队列已满，请等待当前任务完成。')
            job = dict(id=uuid.uuid4().hex, kind=kind, title=title, status='queued', progress=0,
                       detail='等待处理', count=0, created_at=datetime.now().strftime('%Y-%m-%d %H:%M'),
                       demo=bool(self.library and self.library.get('demo')))
            self.config['tasks'].append(job)
            self.events[job['id']] = threading.Event()
            if persist:
                try:
                    self.save()
                except BaseException:
                    self.config['tasks'].remove(job)
                    self.events.pop(job['id'], None)
                    raise
        return job

    def _submit_jobs(self, jobs):
        with self.lock:
            try:
                if self._closed:
                    raise RuntimeError('Service is closed')
                for job, work in jobs:
                    self.pool.submit(self._run, job, work)
            except RuntimeError as error:
                for job, _ in jobs:
                    self.events[job['id']].set()
                    job.update(status='cancelled', detail='任务未能进入处理队列，请重新创建。')
                    if job['kind'] in ('storage_migrate', 'storage_cleanup'):
                        self._maintenance = False
                self.save()
                raise ValueError('软件正在退出或任务队列暂不可用，请重新打开后重试。') from error

    def _run_export_batch(self, count, export_one, check, on_wait):
        return run_export_workers(range(count), export_one, check, on_wait)

    def _update(self, job, **values):
        with self.lock:
            job.update(values)

    def _check(self, job):
        event = self.events.get(job['id'])
        if self._closed or event is None or event.is_set():
            raise Cancelled()

    def _run(self, job, fn):
        storage_epoch = self._storage_epoch
        try:
            with self.lock:
                self._check(job)
                self._update(job, status='running', detail='正在准备…')
            fn()
            self._update(job, status='completed', progress=100)
        except Cancelled:
            if job['kind'] == 'storage_migrate' and storage_epoch != self._storage_epoch:
                self._update(job, status='completed', progress=100, detail='已切换到新位置，旧缓存清理已停止。')
            else:
                detail = {
                    'storage_migrate':'已取消缓存迁移，继续使用原位置。',
                    'storage_cleanup':'已停止缓存清理。',
                }.get(job['kind'], '任务已取消，未完成的导出已清理。')
                self._update(job, status='cancelled', detail=detail)
        except Exception as exc:
            # Do not return tracebacks, key values or chat content to the UI.
            message = str(exc)
            if len(message) > 240 or any(s in message for s in ('enc_key','Traceback')):
                message = '处理失败，请检查数据目录和微信登录状态后重试。'
            self._update(job, status='failed', detail=message or type(exc).__name__)
            if isinstance(exc, ConnectionProblem):
                self._update(job, error_code=exc.code, diagnostic={**job.get('diagnostic', {}), **exc.details})
            elif isinstance(exc, PermissionError):
                self._update(job, error_code='access_denied', detail='读取或写入被系统拒绝，请检查目录权限及安全软件拦截。诊断文件可用于进一步排查。')
            elif isinstance(exc, OSError):
                self._update(job, error_code='io_error')
        finally:
            if job['kind'] in ('storage_migrate', 'storage_cleanup'):
                with self.lock:self._maintenance=False
            try:
                self.save()
            except OSError:
                self._update(job, error_code='state_save_failed',
                             detail=job['detail'] + ' 任务记录保存失败，请检查数据目录权限与可用空间。')

    def demo(self):
        with self.lock:
            if self.library and self.library.get('demo'):return self.state()
            self._demo_previous=self.library
            self._invalidate_connections()
            self.library = dict(name='演示归档', demo=True, wxid='demo_me', root='', imported_at='虚构数据')
        return self.state()

    def return_from_demo(self):
        with self.lock:
            if self.library and self.library.get('demo'):
                self._invalidate_connections()
                self.library=self._demo_previous
                self._demo_previous=None
        return self.state()

    def _invalidate_connections(self):
        """Called under lock: a stale worker must never restore a signed-out account."""
        self._library_epoch += 1
        self._moments_preview_cache.clear()
        self._session_snapshot = None
        self._startup_reconnect_result = None
        for task in self.config['tasks']:
            if task['kind'] in ('connect','refresh_assets','recover_images') and task['status'] in ('queued','running'):
                event=self.events.get(task['id'])
                if event:event.set()

    def logout(self):
        with self.lock:
            self._invalidate_connections()
            self.library=None
            self._demo_previous=None
            self.config['library']=None
            self.accounts={}
            self.save()
        return self.state()

    def startup_reconnect(self):
        # WebView2 can reload its document while installing the native frame.
        # Make this operation once per process, rather than once per React mount.
        with self.lock:
            if self._startup_reconnect_done:return self._startup_reconnect_result or {'skipped':True}
            self._startup_reconnect_done=True
            if not self._startup_reconnect_allowed:return {'skipped':True}
            lib=self.library
            # A first installation, an imported backup, demo mode or an explicit
            # logout has no previously connected live account to refresh.
            if not lib or lib.get('demo') or not lib.get('account_dir'):
                return {'skipped':True}
            if any(t['kind']=='connect' and t['status'] in ('queued','running') for t in self.config['tasks']):
                return {'skipped':True}
            detected=self.detect()
            if not detected['running']:
                return {'notice':'请先打开并登录电脑微信，再连接并整理。'}
            wanted=os.path.normcase(os.path.abspath(lib['account_dir']))
            account_id=next((i for i,a in self.accounts.items()
                if os.path.normcase(os.path.abspath(a['path']))==wanted),None)
            # A manually selected data directory might be outside WeChat's
            # discovery roots. Reuse that exact directory, never another account.
            if not account_id and (Path(lib['account_dir'])/'db_storage').is_dir():
                account_id=self.add_storage(lib['account_dir'])['id']
            if not account_id:
                return {'notice':'未找到上次连接的微信数据目录，请重新选择账号。'}
            self._startup_reconnect_result=self.connect(account_id)
            return self._startup_reconnect_result

    def import_archive(self, path):
        with self.cache_access():
            root = validate_root(path)
            lib = dict(name=Path(root).name or '本地归档', root=root, wxid='', imported_at=datetime.now().strftime('%Y-%m-%d %H:%M'))
            archive = self.archive(lib)
            try:
                if not archive.sessions():
                    raise ValueError('没有找到可浏览的会话。请检查备份是否完整。')
                self.hydrate_profile(archive,lib)
            finally:
                archive.close()
            with self.lock:
                self._invalidate_connections()
                self.library = lib
                self._demo_previous=None
                self.config['library'] = lib
                self.save()
            return self.state()

    def reconnect(self):
        """Explicit refresh always creates a fresh snapshot of this exact account."""
        with self.lock:
            lib=self.library
            if not lib:raise ValueError('请先连接微信。')
            if lib.get('demo') or not lib.get('account_dir'):return {'reload':True}
            if any(t['kind'] in ('connect','refresh_assets','recover_images') and t['status'] in ('queued','running') for t in self.config['tasks']):
                raise ValueError('正在连接或整理微信，请等待当前任务完成。')
            if not self.detect()['running']:raise ValueError('请先打开并登录电脑微信。')
            wanted=os.path.normcase(os.path.abspath(lib['account_dir']))
            account_id=next((i for i,a in self.accounts.items() if os.path.normcase(os.path.abspath(a['path']))==wanted),None)
            if not account_id:account_id=self.add_storage(lib['account_dir'])['id']
            return self.connect(account_id)

    def detect(self):
        from wx4 import key, paths
        found = paths.list_account_dirs()
        self.accounts = {hashlib.sha256(a['db_storage'].encode()).hexdigest()[:16]: a for a in found}
        def label(i,a):
            lib=self.library or {}
            profile=lib.get('profile',{}) if lib.get('account_dir')==a['path'] else {}
            return {'id':i,'name':profile.get('name') or '微信账号',
                    'wxid':profile.get('alias') or a['wxid'], 'avatar_url':profile.get('avatar_url',''),
                    'connected':bool(lib.get('account_dir') and os.path.normcase(os.path.abspath(lib['account_dir']))==os.path.normcase(os.path.abspath(a['path'])))}
        return {'running':bool(key.find_weixin_processes()),
                'accounts':[label(i,a) for i,a in self.accounts.items()]}

    def add_storage(self, directory):
        from wx4 import paths
        found = paths.selected_account_dirs(directory)
        accounts = []
        for account in found:
            token = hashlib.sha256(account['db_storage'].encode()).hexdigest()[:16]
            self.accounts[token] = account
            accounts.append({'id':token,'name':'微信账号','wxid':account['wxid']})
        return accounts[0] if len(accounts) == 1 else {'accounts': accounts}

    def connect(self, account_id):
        with self.lock:
            if account_id not in self.accounts:
                raise ValueError('请重新检测并选择微信账号。')
            if any(t['kind']=='connect' and t['status'] in ('queued','running') for t in self.config['tasks']):
                raise ValueError('正在连接并整理微信，请等待当前任务完成。')
            account = dict(self.accounts[account_id])
            job = self._new_job('connect', '连接微信 · ' + account['dir_name'])
            job['demo'] = False
            epoch=self._library_epoch
        def check_connection():
            self._check(job)
            with self.lock:
                if epoch!=self._library_epoch:raise Cancelled()
        def work():
            from wx4 import key, decrypt
            check_connection()
            slot = self.storage_root/'archives'/account_id
            slot.mkdir(parents=True, exist_ok=True)
            keys_file = slot/'keys.json'
            self._update(job, progress=8, stage='keys', diagnostic=environment(key.find_weixin_processes()), detail='正在获取本机微信的读取凭据…')
            def key_progress(message):
                check_connection()
            ex = key.KeyExtractor(account['db_storage'], progress=key_progress,cancel=check_connection)
            ex.extract(save_to=str(keys_file))
            check_connection()
            keys = {k:v for k,v in key.load_keys(str(keys_file)).items() if not k.startswith('_')}
            if not keys:
                if not ex.db_files:
                    raise ConnectionProblem('所选账号目录没有可读取的微信 4.x 数据库，请检查数据位置和权限。', 'no_databases')
                denied = sum(bool(item.get('error')) for item in ex.stats.get('scan', []))
                if denied:
                    raise ConnectionProblem('检测到微信，但读取微信进程被拒绝。请以与微信相同的权限运行 Moect。', 'process_access_denied', {'denied_processes': denied})
                raise ConnectionProblem('未取得与所选数据库匹配的读取凭据。请确认登录账号与目录一致；当前微信版本也可能改变了凭据的内存布局，可导出诊断信息排查。恢复图片不会解决数据库连接问题。', 'no_matching_keys', {'database_count': len(ex.db_files)})
            destination = slot/('snapshot_'+job['id'][:12])
            self._update(job, progress=45, stage='snapshot', detail='正在创建本地聊天快照…')
            n = 0
            def dec_progress(message):
                nonlocal n
                check_connection(); n += 1
                self._update(job, progress=min(90, 45+int(45*n/max(1,len(keys)))), detail='正在整理聊天数据库…')
            try:
                res = decrypt.decrypt_all(keys, account['db_storage'], str(destination), progress=dec_progress,cancel=check_connection)
                check_connection()
                required = {'会话库': bool(list(destination.rglob('session.db'))), '消息库': bool(list(destination.rglob('message_*.db')))}
                missing = [name for name, present in required.items() if not present]
                if missing:
                    raise ConnectionProblem('连接后的快照缺少' + '、'.join(missing) + '。读取凭据可能不完整，或这些数据库未能复制解密；可导出诊断文件排查。',
                                            'snapshot_missing_databases', {'missing': missing, 'resolved_databases': len(keys),
                                            'failed_databases': len(res['failed']), 'skipped_databases': len(res.get('skipped', []))})
                try:
                    validate_root(destination)
                except ValueError as error:
                    raise ConnectionProblem('聊天快照未能通过数据库校验，请重新连接或导出诊断文件。',
                                            'snapshot_invalid', {'resolved_databases': len(keys), 'failed_databases': len(res['failed'])}) from error
                self._update(job, stage='load')
                lib = dict(name=account['dir_name'], root=str(destination), wxid=account['wxid'],
                           account_dir=account['path'], storage_root=str(self.storage_root), imported_at=datetime.now().strftime('%Y-%m-%d %H:%M'))
                archive = Archive(lib)
                try:
                    sessions = archive.sessions()
                    if not sessions: raise ValueError('快照中没有可用会话，请检查账号或重新同步。')
                    self.hydrate_profile(archive,lib)
                    self._update(job,title='连接微信 · '+lib['name'])
                finally: archive.close()
                failed = len(res['failed'])
                resolved={name.replace('\\','/') for name in keys}
                missing_media=sum(Path(item['rel']).name.startswith('media_') and item['rel'].replace('\\','/') not in resolved for item in ex.db_files)
                with self.lock:
                    check_connection()
                    self._library_epoch += 1
                    self._moments_preview_cache.clear()
                    self._session_snapshot = None
                    self._demo_previous = None
                    self.library = lib; self.config['library'] = lib
                self._update(job, diagnostic={**job.get('diagnostic',{}),'media_databases_missing':missing_media},
                             detail='已连接，找到 %d 个会话%s%s' % (len(sessions), ('；%d 个数据库未能处理' % failed) if failed else '',
                                ('；%d 个语音数据库尚无可用读取凭据，部分语音可能缺失' % missing_media) if missing_media else ''))
            except BaseException:
                shutil.rmtree(destination, ignore_errors=True)
                raise
        self._submit_jobs([(job, work)])
        return {'job':job['id']}

    def sessions(self):
        with self.lock:lib=self.library
        with self.read_archive(lib) as archive:
            self.hydrate_profile(archive,lib)
            rows = archive.sessions()
            if isinstance(archive, Archive):
                sources = archive.avatars.snapshot_sources()
                urls = {row['username']: archive.data.avatar_of(row['username']) for row in rows
                        if row['avatar_url'].startswith('moect-avatar:')}
                ids = frozenset(row['username'] for row in rows)
                with self.lock:
                    if self.library is lib:
                        self._session_snapshot = SessionSnapshot(lib['root'], ids, sources, urls)
            return rows

    def messages(self, payload):
        with self.read_archive() as archive:
            session = payload.get('session', '')
            if not archive.has_session(session):
                raise ValueError('会话不存在')
            before=payload.get('before')
            if before is not None and (not isinstance(before,list) or len(before)!=3 or not all(isinstance(x,(int,float)) for x in before)):
                raise ValueError('分页参数无效')
            return archive.page(session, options_from(payload), before=before)

    def qce_preview(self,payload):
        session=(payload.get('peer') or {}).get('peerUid','')
        page=max(1,min(int(payload.get('page',1)),10000000))
        limit=max(1,min(int(payload.get('limit',50)),200))
        flt=payload.get('filter') or {}
        options={'query':str(flt.get('query',''))[:200],'kind':'all'}
        if flt.get('startTime'):options['start']=int(flt['startTime'])//1000
        if flt.get('endTime'):options['end']=int(flt['endTime'])//1000
        with self.read_archive() as archive:
            if not archive.has_session(session):raise ValueError('会话不存在')
            if isinstance(archive,DemoArchive):
                rows=list(archive.messages(session,options,descending=True));total=len(rows)
                rows=rows[(page-1)*limit:page*limit]
            else:rows,total=archive.numbered_page(session,options,page,limit)
            result=[]
            avatars={}
            real = isinstance(archive, Archive)
            for m in rows:
                rich=dict(m.get('extra',{}))
                if real and (m.get('kind') in ('image', 'emoji', 'voice') or is_flac_message(m)):
                    rich['media'] = {'session': session, 'shard': m['shard'], 'local_id': m['local_id'],
                                     'server_id': str(m['server_id']), 'kind': m['kind']}
                if m.get('kind')=='chatrecord' and real:
                    rich['forward']=clean(build_forward(archive.data,m,limit=1500))
                sender=m['sender_wxid']
                if real and sender not in avatars:
                    avatars[sender]=archive.avatars.ui(sender)
                result.append(dict(msgId='%s_%s_%s'%(m['shard'],m['local_id'],m['server_id']),
                                   msgSeq=m['local_id'],msgTime=m['create_time'],
                                   senderUid=sender,senderUin='',
                                   senderAvatar=avatars.get(sender,''),
                                   isSystem=is_system_message(m),
                                   richContent=rich,
                                   elements=[{'textElement':{'content':m['text']}}],
                                   peerUin=session,chatType=2 if session.endswith('@chatroom') else 1,
                                   sendType=1 if m['is_sender'] else 0,subMsgType=0,
                                   sendMemberName=m['sender'],sendNickName=m['sender']))
            return dict(messages=result,totalCount=total,currentPage=page,totalPages=max(1,(total+limit-1)//limit),hasNext=page*limit<total,fetchedAt=datetime.now().isoformat())

    def preview_media(self, payload):
        from .media_preview import preview
        with self.lock:
            if self.storage_warning:
                raise ValueError(self.storage_warning)
            library = dict(self.library or {})
            epoch = self._library_epoch
            if not library or library.get('demo'):
                raise ValueError('请先连接微信归档。')
        def check():
            with self.lock:
                if epoch != self._library_epoch or self._closed:
                    raise Cancelled()
        with self.read_archive(library) as archive:
            if payload.get('kind') == 'moment_image':
                from .account_exporting import local_moment_image
                result = local_moment_image(archive, library, payload, check)
            else:
                result = preview(archive, library, payload, self.storage_root/'previews', check)
            check()
            return result

    def _finish_export_files(self, job, result, staging, output, folder_name, packaging, password, source_bytes,
                             *, batch=False):
        self._check(job)
        check = lambda: self._check(job)
        files = list(archive_files(staging, check)) if packaging.get('zip') else None
        sizes = folder_sizes(staging, check, files=files)
        sizes.update(source_db_bytes=source_bytes, source_scope='account_databases')
        packed = output/('.partial_' + job['id'] + '.zip')
        try:
            if packaging.get('zip'):
                start = job['progress']
                package_folder(staging, packed, password, check,
                               lambda message: self._update(job, detail=message),
                               progress=lambda fraction: self._update(job, progress=int(start+(99-start)*fraction)),
                               root_name=folder_name if batch else None, files=files)
                with self.lock:
                    self._check(job)
                    target = unused_folder(output, folder_name, '.zip')
                    try:
                        os.rename(packed, target)
                    except FileExistsError:
                        target = output/(folder_name + '_' + job['id'] + '.zip')
                        os.rename(packed, target)
                result['path'] = str(target)
                folder = output
                sizes['archive_bytes'] = target.stat().st_size
            else:
                with self.lock:
                    self._check(job)
                    folder = unused_folder(output, folder_name)
                    os.rename(staging, folder)
                result['path'] = str(folder/Path(result['path']).relative_to(staging))
            return folder, sizes
        finally:
            packed.unlink(missing_ok=True)

    def export(self, payload):
        with self.lock:
            library = dict(self.library or {})
            storage_epoch = self._storage_epoch
        if not library: raise ValueError('请先连接数据')
        fmt=payload.get('format','html')
        if fmt not in FORMATS: raise ValueError('不支持此格式')
        selection_key = export_selection_key(library)
        with self.read_archive(library) as archive:
            requested = payload.get('sessions') or []
            if not isinstance(requested, list) or any(not isinstance(value, str) for value in requested):
                raise ValueError('会话选择无效')
            wanted=set(requested)
            sessions=[s for s in archive.sessions() if s['username'] in wanted]
        if not sessions: raise ValueError('请先选择至少一个会话')
        options=options_from(payload); options.update(format=fmt,demo=library.get('demo',False),_theme=self.export_theme())
        packaging, password = export_options(self.config.get('archive_options'), payload)
        source_bytes = storage.source_database_bytes(library)
        count = len(sessions)
        batch = count > 1
        title = f'批量导出 · {count:,} 个会话' if batch else sessions[0]['display']
        if batch:
            folder_name = '批量导出_' + datetime.now().strftime('%Y-%m-%d_%H-%M-%S')
        else:
            folder_name = export_folder_name(title, sessions[0]['username'])
        if options['demo']:
            folder_name += '_演示'
        with self.lock:
            if storage_epoch != self._storage_epoch:
                raise ValueError('缓存位置已更改，请重新提交导出。')
            output=Path(self.config['export_dir']).resolve()
            previous_packaging = self.config.get('archive_options')
            job = self._new_job('export', title, persist=False)
            job.update(format=fmt, start_time=options.get('start'), end_time=options.get('end'),
                       demo=options['demo'], session_total=count)
            children = [{'name':session['display'], 'status':'queued', 'scanned':0, 'count':0, 'total':None}
                        for session in sessions] if batch else []
            if batch:
                job['session_progress'] = children
            else:
                job['session'] = sessions[0]['username']
            try:
                self.config['archive_options'] = packaging
                self.save()
            except BaseException:
                self.config['tasks'].remove(job)
                self.events.pop(job['id'], None)
                self.config['archive_options'] = previous_packaging
                raise

        def check():
            self._check(job)

        def work():
            staging = output/('.partial_' + job['id'])
            staging.mkdir(parents=True, exist_ok=False)
            active = {}
            finished = {}
            failures = {}
            finished_messages = 0
            finished_units = 0
            # Opening and finalizing even an empty export has a small fixed cost.
            session_overhead = 20
            totals = {}
            total_units = 0
            batch_media = None
            batch_identities = None

            def show_progress(detail):
                with self.lock:
                    done = len(finished) + len(failures)
                    scanned_units = finished_units + sum(value[0] for value in active.values())
                    percent = 6 + 82 * scanned_units // total_units
                    written = finished_messages + sum(value[1] for value in active.values())
                    prefix = f'会话 {done:,} / {count:,} · ' if batch else ''
                    self._update(job, progress=max(job['progress'], percent), count=written, detail=prefix + detail)

            def export_one(index):
                nonlocal total_units
                check()
                session = sessions[index]
                name = session['display']
                child = staging/f'{index+1:04d} {safe_name(name)[:36].rstrip(" .")}' if batch else staging
                child.mkdir(exist_ok=not batch)

                def update(scanned, written, detail):
                    with self.lock:
                        scanned = min(scanned, totals[index])
                        active[index] = (scanned, written)
                        if batch:
                            children[index].update(scanned=scanned, count=written)
                            children[index].pop('detail', None)
                        show_progress((name + ' · ' if batch else '') + detail)

                def resource_status(detail):
                    with self.lock:
                        if batch:
                            children[index]['detail'] = detail
                        show_progress((name + ' · ' if batch else '') + detail)

                try:
                    if batch:
                        self._update(children[index], status='running')
                    with closing(self.archive(library, identity_from=batch_identities)) as archive:
                        check()
                        if not batch:
                            self._update(job, progress=2, detail='正在统计待扫描的消息…')
                            totals[index] = archive.message_count(session['username'], options, check)
                            total_units = totals[index] + session_overhead
                        total = totals[index]
                        update(0, 0, '正在导出消息和附件…')
                        last_update = 0.0

                        def scan_progress(scanned, written):
                            nonlocal last_update
                            now = time.monotonic()
                            if now - last_update >= 0.2:
                                last_update = now
                                update(scanned, written, f'已处理 {scanned:,} / {total:,} 条，已导出 {written:,} 条')

                        record = export_session(archive, session, options, child, self.assets, lambda _: check(), check,
                                                status=resource_status, scan_progress=scan_progress, batch=batch,
                                                batch_media=batch_media)
                    return index, record
                except (ValueError, sqlite3.Error):
                    if not batch:
                        raise
                    if child.resolve().parent == staging:
                        shutil.rmtree(child)
                    return index, None

            try:
                with ExitStack() as handles:
                    if batch:
                        self._update(job, progress=2, detail='正在统计待扫描的消息…')
                        with self.read_archive(library) as archive:
                            for index, session in enumerate(sessions):
                                check()
                                try:
                                    totals[index] = archive.message_count(session['username'], options, check)
                                except (ValueError, sqlite3.Error):
                                    failures[index] = session['display']
                                    self._update(children[index], status='failed')
                                else:
                                    self._update(children[index], total=totals[index])
                            share_media = hasattr(archive, 'data')
                            if isinstance(archive, Archive):
                                batch_identities = archive.data
                        total_units = sum(totals.values()) + session_overhead * count
                        finished_units = session_overhead * len(failures)
                        if share_media and totals:
                            temporary = handles.enter_context(tempfile.TemporaryDirectory(prefix='moect-batch-media-'))
                            batch_media = BatchMediaIndex(temporary)
                        # Start large conversations early but keep the user's folder order.
                        order = sorted(totals, key=totals.__getitem__, reverse=True)
                        reports = handles.enter_context(closing(self._run_export_batch(
                            len(order), lambda position: export_one(order[position]), check,
                            lambda: show_progress('系统负载较高，等待可用资源…')))) if order else ()
                    else:
                        reports = (export_one(0),)
                    for index, record in reports:
                        with self.lock:
                            active.pop(index, None)
                            finished_units += totals[index] + session_overhead
                            if record is None:
                                failures[index] = sessions[index]['display']
                                if batch:
                                    children[index]['status'] = 'failed'
                            else:
                                finished[index] = record
                                finished_messages += record['count']
                                if batch:
                                    children[index].update(status='completed', scanned=totals[index], count=record['count'])
                            show_progress('正在整理会话…')
                check()
                if not finished:
                    raise ValueError('所选会话均未能导出，请重新连接并检查聊天快照。')
                records = [finished[index] for index in sorted(finished)]
                export_index(staging, records, demo=job['demo'], theme=options['_theme'], directory=batch,
                             failures=[failures[index] for index in sorted(failures)])
                summary = records[0]
                if batch:
                    stats = Counter()
                    for record in records:
                        stats.update(record.get('resource_summary', {}))
                    starts = [record['start_time'] for record in records if record.get('start_time') is not None]
                    ends = [record['end_time'] for record in records if record.get('end_time') is not None]
                    summary = dict(name=title, path=str(staging/'index.html'), format=fmt, count=finished_messages,
                                   start_time=min(starts, default=None), end_time=max(ends, default=None),
                                   resource_summary=dict(stats))
                self._update(job, progress=90, detail='正在整理导出文件…')
                folder, sizes = self._finish_export_files(job, summary, staging, output, folder_name, packaging,
                                                          password, source_bytes, batch=batch)
                detail = f'已保存 {len(records):,} 个会话，共 {finished_messages:,} 条消息'
                if failures:
                    detail += f'，{len(failures):,} 个会话未导出，详见会话目录'
                with self.lock:
                    if selection_key:
                        self.config['last_export_selections'][selection_key] = list(dict.fromkeys(
                            sessions[index]['username'] for index in sorted(finished)))
                    self._update(job, folder=str(folder), files=[summary], count=finished_messages,
                                 session_failed=len(failures), session_exported=len(records),
                                 start_time=summary.get('start_time'), end_time=summary.get('end_time'),
                                 resource_summary=summary.get('resource_summary', {}), size_info=sizes,
                                 compressed=bool(packaging.get('zip')), encrypted=bool(packaging.get('encrypt')), detail=detail)
            finally:
                if staging.exists() and staging.resolve().parent == output:
                    shutil.rmtree(staging, ignore_errors=True)

        self._submit_jobs([(job, work)])
        return {'job': job['id']}

    def cancel(self, job_id):
        if job_id in self.events: self.events[job_id].set()
        return {'ok':True}

    def account_assets(self,payload):
        with self.cache_access():
            from .account_assets import StickerCatalog,MomentsCatalog,moment_selection
            with self.lock:
                active_library=self.library
                library=dict(active_library or {})
            if not library or library.get('demo'):
                return {'available':False,'notice':'请先连接微信账号；演示模式不包含真实的表情包和朋友圈。'}
            kind=payload.get('kind')
            if kind=='stickers':return StickerCatalog(library).summary()
            if kind=='favorites':
                from .favorites import FavoriteCatalog
                dates=options_from({k:payload[k] for k in ('start','end') if k in payload})
                with self.read_archive(library) as archive:
                    return FavoriteCatalog(library,archive.data.name_of).summary({**payload,'_start':dates.get('start'),'_end':dates.get('end')})
            if kind!='moments':raise ValueError('不支持的资源类型')
            archive=self.archive(library)
            try:
                owner=archive.data.wxid
                selection=moment_selection(payload,owner,archive.data.contacts,allow_empty=True)
                dates=options_from({k:payload[k] for k in ('start','end') if k in payload})
                start,end=dates.get('start'),dates.get('end')
                from .account_exporting import local_moments_previews
                preview_key=(library['root'],library.get('assets_root'),library.get('assets_revision'),
                             library.get('media_revision'),owner,selection['scope'],selection['author_id'],start,end)
                if library.get('account_dir'):
                    with self.lock:cached=self._moments_preview_cache.get(preview_key)
                    if cached is not None:return cached
                catalog=MomentsCatalog(library,owner,selection['scope'],selection['author_id'])
                result=catalog.summary(start,end,archive.data.name_of,
                    render_previews=lambda posts:local_moments_previews(archive,library,posts))
                result['selection']=selection
                if library.get('account_dir'):
                    with self.lock:
                        if self.library is active_library:
                            if len(self._moments_preview_cache)>=8:self._moments_preview_cache.clear()
                            self._moments_preview_cache[preview_key]=result
                return result
            finally:archive.close()

    def recover_images(self):
        from .image_recovery import recover_local_images
        with self.lock:
            library = dict(self.library or {})
            epoch = self._library_epoch
            if not library.get('account_dir') or library.get('demo'):
                raise ValueError('请先连接本机微信账号，再恢复图片读取。')
            if any(t['kind'] in ('connect', 'refresh_assets', 'recover_images') and t['status'] in ('queued', 'running') for t in self.config['tasks']):
                raise ValueError('正在整理微信或恢复图片，请等待当前任务完成。')
            job = self._new_job('recover_images', '恢复图片读取')
        def check():
            self._check(job)
            with self.lock:
                if epoch != self._library_epoch or not self.library or self.library.get('root') != library.get('root'):
                    raise Cancelled()
        def work():
            def status(message):
                self._update(job, detail=message, progress=min(90, job['progress'] + 10))
            with self.read_archive(library) as archive:
                result = recover_local_images(archive.data, check, status)
            with self.lock:
                check()
                self._moments_preview_cache.clear()
                self.library = {**self.library, 'media_revision': job['id']}
                self.config['library'] = self.library
                self._update(job, progress=100, count=result['samples'],
                             detail='图片解密材料已恢复，预览已刷新；已有 HTML 请重新导出。' if result['decoded_sample']
                             else '图片 AES 密钥已验证并保存，部分图片尾段或格式仍无法恢复，请重试预览。')
        self._submit_jobs([(job, work)])
        return {'job': job['id']}

    def favorite_preview(self,payload):
        from .favorites import FavoriteCatalog,FavoriteResources
        from .resources import ResourceStore
        from PIL import Image
        import io
        identity=payload.get('id')
        if not isinstance(identity,str) or not identity.isdigit():raise ValueError('收藏选择无效')
        with self.lock:library=dict(self.library or {});epoch=self._library_epoch
        if not library or library.get('demo'):raise ValueError('请先连接微信。')
        def check():
            with self.lock:
                if epoch!=self._library_epoch or self._closed:raise Cancelled()
        with self.read_archive(library) as archive:
            with closing(FavoriteCatalog(library,archive.data.name_of).items({'ids':[identity]},check)) as matches:
                item=next(matches,None)
            if item is None:raise ValueError('这条收藏已变化，请刷新列表。')
            class PreviewBudget(Exception):pass
            deadline=time.monotonic()+5
            def preview_check():
                check()
                if time.monotonic()>deadline:raise PreviewBudget()
            with tempfile.TemporaryDirectory(prefix='moect-favorite-preview-') as tmp:
                store=ResourceStore(archive.data,'',Path(tmp),preview_check,options={'includeAvatars':False},preview=True)
                resolver=FavoriteResources(store,library,seconds=3)
                remaining=6
                def preview(block):
                    nonlocal remaining
                    if block['kind']=='image' and remaining:
                        remaining-=1;resolver.resolve(block)
                        for resource in block['resources']:
                            if resource['kind']!='image':continue
                            with Image.open(Path(tmp)/resource['path']) as image:
                                image.thumbnail((640,640));output=io.BytesIO();image.convert('RGB').save(output,format='JPEG',quality=82)
                            resource['url']='data:image/jpeg;base64,'+base64.b64encode(output.getvalue()).decode()
                            resource.pop('path',None)
                    for child in block.get('children',[]):preview(child)
                try:
                    try:
                        for block in item['blocks']:preview(block)
                    except PreviewBudget:
                        item['preview_notice']='部分图片尚未预览；导出时会继续读取完整附件。'
                    check();return clean(item)
                finally:store.close()

    def refresh_assets(self,payload=None):
        from .account_assets import open_asset_db,tables
        payload=dict(payload or {});prepare_stickers=payload.get('kind')=='stickers'
        with self.lock:
            library=dict(self.library or {});epoch=self._library_epoch
            if not library.get('account_dir') or library.get('demo'):raise ValueError('请先连接本机微信账号，再刷新资源快照。')
            if any(t['kind'] in ('connect','refresh_assets','recover_images') and t['status'] in ('queued','running') for t in self.config['tasks']):
                raise ValueError('正在连接或刷新微信，请等待当前任务完成。')
            job=self._new_job('refresh_assets','刷新资源快照')
            if prepare_stickers:job.update(title='缓存所选表情资源',category='stickers')
            elif payload.get('kind')=='favorites':job.update(title='刷新收藏资源快照',category='favorites')
        def check():
            self._check(job)
            with self.lock:
                if epoch!=self._library_epoch or not self.library or self.library.get('root')!=library.get('root'):raise Cancelled()
        def work():
            from wx4 import key,decrypt
            slot=Path(library['root']).parent;destination=slot/('assets_'+job['id'][:12])
            try:
                check();keys_file=slot/'keys.json'
                if not keys_file.is_file():raise ValueError('未找到当前快照的读取凭据，请重新连接微信。')
                credentials=key.load_keys(str(keys_file))
                targets={'emoticon/emoticon.db','sns/sns.db','favorite/favorite.db'}
                previous_assets=Path(library.get('assets_root') or library['root'])
                if previous_assets!=Path(library['root']):
                    targets.update(p.relative_to(previous_assets).as_posix() for p in (previous_assets/'message').glob('media_*.db'))
                if payload.get('kind')=='favorites':
                    targets.update(name.replace('\\','/') for name in credentials if re.fullmatch(r'message[/\\]media_\d+\.db',name))
                selected={name:value for name,value in credentials.items() if name.replace('\\','/') in targets}
                if not selected:raise ValueError('当前归档尚无资源库读取凭据，请重新连接并整理微信。')
                if payload.get('kind')=='favorites' and not any(name.replace('\\','/')=='favorite/favorite.db' for name in selected):
                    raise ValueError('尚无收藏库读取凭据。请先在微信打开“收藏”，再重新连接并整理微信。')
                self._update(job,progress=15,detail='正在复制并整理最新资源数据库…')
                result=decrypt.decrypt_all(selected,str(Path(library['account_dir'])/'db_storage'),str(destination),cancel=check)
                check();ok={name.replace('\\','/') for name in result['ok']}
                if not ok:raise ValueError('资源快照未能更新，微信凭据可能已变化。请重新连接并整理微信。')
                if payload.get('kind')=='favorites' and 'favorite/favorite.db' not in ok:
                    raise ValueError('收藏快照未能更新。请保持微信登录并打开“收藏”，再重新连接并整理微信。')
                for relative in targets:
                    target=destination/relative
                    if relative not in ok:
                        target.unlink(missing_ok=True)
                        source=Path(library.get('assets_root') or library['root'])/relative
                        if source.is_file():target.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(source,target)
                candidate={**library,'assets_root':str(destination)}
                for relative,table in [('emoticon/emoticon.db','kNonStoreEmoticonTable'),('sns/sns.db','SnsTimeLine'),('favorite/favorite.db','fav_db_item')]:
                    con=open_asset_db(candidate,relative)
                    if con is not None:
                        try:
                            if table not in tables(con):raise ValueError('资源数据库结构暂不受支持，请重新连接微信。')
                        finally:con.close()
                if prepare_stickers:
                    from .account_exporting import cache_stickers
                    with closing(self.archive(candidate)) as archive:
                        summary=cache_stickers(archive,candidate,payload,destination,
                            lambda n,total:self._update(job,count=n,progress=20+int(75*n/max(1,total))),check,
                            lambda msg:self._update(job,detail=msg))
                        self._update(job,resource_summary=summary)
                with self.lock:
                    check();self.library={**self.library,'assets_root':str(destination),'assets_revision':job['id']}
                    self._moments_preview_cache.clear()
                    self.config['library']=self.library
                detail='资源快照已更新。'
                if prepare_stickers:detail='所选表情资源已尝试缓存；失效链接和未开放下载地址的条目仍可能缺失。'
                self._update(job,detail=detail)
            except BaseException:
                if destination.resolve().parent==slot.resolve() and destination.name=='assets_'+job['id'][:12]:
                    shutil.rmtree(destination,ignore_errors=True)
                raise
        self._submit_jobs([(job, work)])
        return {'job':job['id']}

    def export_account(self,payload):
        from .account_exporting import export_stickers,export_moments
        from .favorites import export_favorites
        from .account_assets import moment_selection
        kind=payload.get('kind')
        if kind not in ('stickers','moments','favorites'):raise ValueError('不支持的资源类型')
        with self.lock:
            library=dict(self.library or {})
            storage_epoch = self._storage_epoch
        if not library or library.get('demo'):raise ValueError('请先连接真实微信账号。')
        options={key:value for key,value in payload.items() if not key.startswith('archive')};options['_theme']=self.export_theme()
        packaging,password=export_options(self.config.get('archive_options'),payload)
        source_bytes=storage.source_database_bytes(library)
        if kind in ('moments','favorites'):
            dates=options_from({k:payload[k] for k in ('start','end') if k in payload});options.update(_start=dates.get('start'),_end=dates.get('end'))
        with self.read_archive(library) as archive:
            profile=archive.profile()
            selection=moment_selection(payload,profile['wxid'],archive.data.contacts) if kind=='moments' else None
            if selection:options.update(scope=selection['scope'],authorId=selection['author_id'])
        label='表情包' if kind=='stickers' else '收藏' if kind=='favorites' else selection['label'];title=profile['name']+' · '+label
        with self.lock:
            if storage_epoch != self._storage_epoch:
                raise ValueError('缓存位置已更改，请重新提交导出。')
            output=Path(self.config['export_dir']).resolve()
            previous=self.config.get('archive_options')
            self.config['archive_options']=packaging
            try:job=self._new_job('export',title)
            except BaseException:
                self.config['archive_options']=previous
                raise
        job.update(category=kind,format=kind,demo=False)
        folder_name=export_folder_name(profile['name']+'_'+label,(selection['author_id'] if selection else '') or profile['wxid'])
        def work():
            staging=output/('.partial_'+job['id']);staging.mkdir(parents=True,exist_ok=False)
            archive=None
            try:
                archive=self.archive(library)
                def progress(count,total):
                    self._check(job)
                    percent=5+83*count//total if total else 5
                    self._update(job,count=count,progress=max(job['progress'],min(88,percent)),
                                 detail='正在导出%s · %s%s'%(label,count,('/'+str(total)) if total else ''))
                exporter={'stickers':export_stickers,'moments':export_moments,'favorites':export_favorites}[kind]
                result=exporter(archive,library,options,staging,self.assets,progress,lambda:self._check(job),lambda msg:self._update(job,detail=msg))
                self._check(job)
                self._update(job,progress=92,detail='正在整理导出文件…')
                folder,sizes=self._finish_export_files(job,result,staging,output,folder_name,packaging,password,source_bytes)
                self._update(job,folder=str(folder),files=[result],count=result['count'],resource_summary=result['resource_summary'],
                             size_info=sizes,compressed=bool(packaging.get('zip')),encrypted=bool(packaging.get('encrypt')),
                             start_time=result.get('start_time'),end_time=result.get('end_time'),
                             detail='已保存 %s %s'%(result['count'],{'stickers':'张表情记录','moments':'条朋友圈','favorites':'条收藏'}[kind]))
            finally:
                if archive:archive.close()
                if staging.exists() and staging.resolve().parent==output and staging.name=='.partial_'+job['id']:
                    shutil.rmtree(staging,ignore_errors=True)
        self._submit_jobs([(job, work)])
        return {'job':job['id']}

    def delete_task(self,job_id):
        with self.lock:
            if not any(task['id']==job_id for task in self.config['tasks']):
                raise ValueError('任务不存在')
            return self.delete_tasks({'ids':[job_id]})['state']

    def delete_tasks(self,payload):
        """Remove history only. Active jobs and every exported file stay intact."""
        category=payload.get('category','all')
        if category not in ('all','sessions','moments','stickers','favorites'):raise ValueError('任务分类无效')
        clear=payload.get('clear',False);ids=payload.get('ids')
        if not isinstance(clear,bool) or clear and ids is not None:raise ValueError('清理任务选项无效')
        if not clear and (not isinstance(ids,list) or not ids or len(ids)>80 or any(not isinstance(v,str) for v in ids)):
            raise ValueError('请先选择任务记录')
        with self.lock:
            wanted=set(ids or [])
            candidates=[t for t in self.config['tasks'] if (clear or t['id'] in wanted) and (category=='all' or task_category(t)==category)]
            if not clear and any(t['status'] in ('queued','running') for t in candidates):raise ValueError('请先停止进行中的任务，再删除记录。')
            removed={t['id'] for t in candidates if t['status'] not in ('queued','running')}
            previous_tasks, previous_events = self.config['tasks'], dict(self.events)
            self.config['tasks']=[t for t in self.config['tasks'] if t['id'] not in removed]
            for job_id in removed:self.events.pop(job_id,None)
            try:
                self.save()
            except BaseException:
                self.config['tasks'], self.events = previous_tasks, previous_events
                raise
        return {'deleted':len(removed),'state':self.state()}

    def task_file(self,job_id):
        with self.lock:
            folder=self.task_folder(job_id)
            task=next(t for t in self.config['tasks'] if t['id']==job_id)
            files=task.get('files') or []
            path=(Path(files[0]['path']) if len(files)==1 else folder/'index.html').resolve()
            if path.is_relative_to(folder) and path.is_file():return path
        raise ValueError('导出文件不存在')

    def task_folder(self, job_id):
        with self.lock:
            for t in self.config['tasks']:
                if t['id']==job_id and t.get('folder') and t['status']=='completed':
                    p=Path(t['folder']).resolve()
                    if p.is_dir(): return p
        raise ValueError('导出目录不存在或任务尚未完成')

    def settings(self, payload):
        preference=session_sort(payload['session_sort']) if 'session_sort' in payload else None
        if 'storage_limit_gb' in payload and not storage.valid_limit(payload['storage_limit_gb']):
            raise ValueError('缓存上限选项无效')
        if 'storage_limit_help_hidden' in payload and not isinstance(payload['storage_limit_help_hidden'],bool):
            raise ValueError('缓存说明显示选项无效')
        if 'image_recovery_skip_help' in payload and not isinstance(payload['image_recovery_skip_help'],bool):
            raise ValueError('图片恢复提示选项无效')
        if 'moments_timeline_help_hidden' in payload and not isinstance(payload['moments_timeline_help_hidden'],bool):
            raise ValueError('公共朋友圈说明显示选项无效')
        if 'favorites_help_hidden' in payload and not isinstance(payload['favorites_help_hidden'],bool):
            raise ValueError('收藏说明显示选项无效')
        with self.lock:
            theme=payload.get('theme');accent=payload.get('accent')
            if accent is not None and (not isinstance(accent,str) or accent not in ACCENT_IDS):raise ValueError('主题色不受支持')
            previous = dict(self.config)
            if theme in ('light','dark'):self.config['theme']=theme
            if accent is not None:self.config['accent']=accent
            if preference is not None:self.config['session_sort']=preference
            if 'image_recovery_skip_help' in payload:self.config['image_recovery_skip_help']=payload['image_recovery_skip_help']
            if 'storage_limit_gb' in payload:self.config['storage_limit_gb']=payload['storage_limit_gb']
            if 'storage_limit_help_hidden' in payload:self.config['storage_limit_help_hidden']=payload['storage_limit_help_hidden']
            if 'moments_timeline_help_hidden' in payload:self.config['moments_timeline_help_hidden']=payload['moments_timeline_help_hidden']
            if 'favorites_help_hidden' in payload:self.config['favorites_help_hidden']=payload['favorites_help_hidden']
            try:
                self.save()
            except BaseException:
                self.config = previous
                raise
        return self.state()

    def archive_preferences(self, payload):
        with self.lock:
            current = self.config.get('archive_options')
            if payload:
                updated = update_options(current, payload)
                self.config['archive_options'] = updated
                try:
                    self.save()
                except BaseException:
                    self.config['archive_options'] = current
                    raise
                current = updated
            return public_options(current)

    def _schedule_storage_check(self, delay):
        with self.lock:
            if self._closed or self._storage_timer is not None:
                return
            self._storage_timer = threading.Timer(delay, self._queue_storage_check)
            self._storage_timer.daemon = True
            self._storage_timer.start()

    def _queue_storage_check(self):
        with self.lock:
            self._storage_timer = None
            if (self._closed or self._updating or self.storage_warning
                    or not (self._storage_history_pending or self._startup_limit_is_current())):
                return
            if self._maintenance or self._cache_readers or any(t['status'] in ('running','queued') for t in self.config['tasks']):
                self._schedule_storage_check(5)
                return
            self._maintenance = True
            try:
                self.pool.submit(self._check_storage_limit)
            except RuntimeError:
                self._maintenance = False

    def _startup_limit_is_current(self):
        return self._startup_storage_limit and self._startup_storage_limit == self.config['storage_limit_gb']

    def _check_storage_limit(self):
        job = None
        def check():
            if self._closed or self._updating:
                raise Cancelled()
        try:
            check()
            if self._storage_history_pending:
                self._storage_history_pending = False
                try:
                    storage.reconcile_storage_history(self, check)
                except (OSError, ValueError):
                    pass
            if not self._startup_limit_is_current():
                return
            total = storage.storage_info(self, check)['bytes']
            limit = self._startup_storage_limit * 1024**3
            with self.lock:
                check()
                if not self._startup_limit_is_current() or total <= limit:
                    return
                job = self._new_job('storage_cleanup', '自动清理过期快照与缓存')
            self._run(job, lambda: storage.cleanup(self, job, limit_bytes=limit, total_bytes=total))
        except Cancelled:
            pass
        finally:
            if job is None:
                with self.lock:self._maintenance = False

    def get_storage_info(self):
        with self.lock:
            if (self.storage_warning and self.config.get('storage_dir') and not self._maintenance
                    and not self._cache_readers and not any(t['status'] in ('running','queued') for t in self.config['tasks'])):
                try:
                    root = storage.managed_root(self, Path(self.config['storage_dir']).absolute())
                except (OSError, ValueError):
                    pass
                else:
                    self.storage_root, self.storage_warning = root, ''
                    self._storage_epoch += 1
                    self._invalidate_connections()
                    if self._storage_history_pending or self._startup_limit_is_current():
                        self._schedule_storage_check(10)
        with self.cache_access():
            return storage.storage_info(self)

    def set_export_directory(self, directory):
        path = Path(directory).resolve()
        with self.lock:
            if self._maintenance:
                raise ValueError('请等待缓存管理任务完成后，再设置导出位置。')
            configured = self.config.get('storage_dir') or self.root
            roots = [self.storage_root, self.root.resolve(), Path(configured).absolute(),
                     *(Path(value) for value in self.config['storage_history'] if Path(value).is_absolute())]
            if any(path.is_relative_to(root/name) for root in roots for name in storage.MANAGED):
                raise ValueError('请选择缓存目录之外的文件夹来保存导出文件。')
            previous = self.config['export_dir']
            self.config['export_dir'] = str(path)
            try:
                self.save()
            except BaseException:
                self.config['export_dir'] = previous
                raise
        return self.state()

    def storage_job(self, kind, directory=None):
        with self.lock:
            if self.storage_warning:
                raise ValueError(self.storage_warning)
            if self._maintenance or self._cache_readers or any(t['status'] in ('running', 'queued') for t in self.config['tasks']):
                raise ValueError('请等待导出、连接或预览加载完成后，再管理缓存。')
            self._maintenance = True
            try:
                job = self._new_job(kind, '迁移缓存位置' if kind == 'storage_migrate' else '清理过期快照与缓存')
            except BaseException:
                self._maintenance = False
                raise
            work = (lambda: storage.migrate(self, directory, job)) if kind == 'storage_migrate' else (lambda: storage.cleanup(self, job))
            self._submit_jobs([(job, work)])
        return {'job': job['id']}

    def reset_storage(self):
        with self.lock:
            if self._maintenance or self._cache_readers or any(t['status'] in ('running', 'queued') for t in self.config['tasks']):
                raise ValueError('请先等待当前任务完成。')
            previous = dict(self.config)
            original_library, original_demo = self.library, self._demo_previous
            default_root = self.root.resolve()
            configured = self.config.get('storage_dir')
            if configured and Path(configured).is_absolute() and Path(configured) != default_root:
                self.config['storage_history'] = list(dict.fromkeys([*self.config['storage_history'], configured]))
            self.config.update(storage_dir=str(default_root), library=None)
            self.library, self._demo_previous = None, None
            try:
                self.save()
            except BaseException:
                self.config = previous
                self.library, self._demo_previous = original_library, original_demo
                raise
            self.storage_root = default_root
            self.storage_warning = ''
            self._storage_epoch += 1
            self._invalidate_connections()
            if self.config['storage_history']:
                self._storage_history_pending = True
                self._schedule_storage_check(10)
        return self.state()

    def asset_tutorial(self,payload,mark=False):
        kind=payload.get('kind')
        if kind not in ('app','moments','stickers','favorites'):raise ValueError('新手教程类型无效')
        with self.lock:
            target=self.config['tutorials_seen']
            previous=target[kind]
            if mark and previous!=TUTORIAL_REVISION:
                target[kind]=TUTORIAL_REVISION
                try:self.save()
                except OSError:
                    target[kind]=previous
                    raise ValueError('教程显示记录未能保存，请检查软件数据目录的写入权限。') from None
            return {'seen':target[kind]==TUTORIAL_REVISION}

    def call(self, action, payload):
        handlers={'state':self.state, 'demo':self.demo, 'return_from_demo':self.return_from_demo,'detect':self.detect,
                  'task_session_progress':lambda:self.task_session_progress(payload),
                  'startup_reconnect':self.startup_reconnect, 'reconnect':self.reconnect,'logout':self.logout,
                  'avatar':lambda:self.avatar(payload.get('url')),
                  'sessions':self.sessions, 'messages':lambda:self.messages(payload),
                  'qce_preview':lambda:self.qce_preview(payload),
                  'preview_media':lambda:self.preview_media(payload),
                  'archive_preferences':lambda:self.archive_preferences(payload),
                  'storage_info':self.get_storage_info,
                  'storage_cleanup':lambda:self.storage_job('storage_cleanup'),
                  'storage_reset':self.reset_storage,
                  'connect':lambda:self.connect(payload.get('accountId')),
                  'export':lambda:self.export(payload),
                  'last_export_sessions':self.last_export_sessions,
                  'account_assets':lambda:self.account_assets(payload),
                  'favorite_preview':lambda:self.favorite_preview(payload),
                  'refresh_assets':lambda:self.refresh_assets(payload),'export_account':lambda:self.export_account(payload),
                  'recover_images':self.recover_images,
                  'cancel':lambda:self.cancel(payload.get('id')),
                  'delete_task':lambda:self.delete_task(payload.get('id')),
                  'delete_tasks':lambda:self.delete_tasks(payload),
                  'tutorial_status':lambda:self.asset_tutorial(payload),
                  'tutorial_seen':lambda:self.asset_tutorial(payload,mark=True),
                  'online_status':lambda:self.online.status(True),
                  'online_check':lambda:self.online.check(payload.get('startup') is True),
                  'notice_focus':lambda:self.online.notice_focus(payload),
                  'notice_read':lambda:self.online.notice_read(payload),
                  'online_image':lambda:self.online.image(payload),
                  'update_download':self.online.download_update,
                  'settings':lambda:self.settings(payload)}
        if action not in handlers: raise ValueError('不支持的操作')
        return handlers[action]()

    def shutdown(self):
        with self.lock:
            if self._closed:
                return
            self._closed=True
            if self._storage_timer is not None:
                self._storage_timer.cancel()
                self._storage_timer = None
            self.online.close()
            for event in self.events.values(): event.set()
            self.pool.shutdown(wait=False,cancel_futures=True)
            self.save()
