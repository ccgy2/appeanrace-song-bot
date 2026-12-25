"""기존 Firestore 경로를 유지하며, 미설정 시에만 로컬 SQLite 사용.

동기 Firebase/SQLite 작업은 asyncio.to_thread에서 실행하여 음성 heartbeat를 막지 않는다.
한 프로세스/한 replica로 실행한다. 팀 이름은 기존 봇과 동일하게 전체 서버에서 공유된다.
"""
from __future__ import annotations
import asyncio
import json
import logging
import sqlite3
import threading
import weakref
from pathlib import Path
from typing import Any
from config import Settings
from validation import clean_name, song_category, SONG_COLLECTIONS, SONG_CATEGORIES, volume_percent, saved_volume_percent

log = logging.getLogger(__name__)
LOCAL_SQLITE_LOCK = threading.RLock()
PLAYBACK_CACHE: dict[str, dict] = {}
PLAYBACK_LOCK = threading.RLock()


class _SharedRevision:
    """One tiny revision counter for stores that share the same database."""
    def __init__(self):
        self.value = 0
        self.lock = threading.RLock()


STORE_REVISIONS: weakref.WeakValueDictionary = weakref.WeakValueDictionary()


class Store:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.playback_cache_key = ('firebase' if settings.firebase_key else str(settings.data_dir.resolve()))
        # Both Discord clients have their own Store, but share data. A write from
        # either client must invalidate the web snapshot without a polling read.
        with LOCAL_SQLITE_LOCK:
            shared = STORE_REVISIONS.get(self.playback_cache_key)
            if shared is None:
                shared = _SharedRevision()
                STORE_REVISIONS[self.playback_cache_key] = shared
            self._shared_revision = shared
        self.lock = shared.lock
        self.db = None
        self.sql = None
        if settings.firebase_key:
            import firebase_admin
            from firebase_admin import credentials, firestore
            # JSON 문자열(기존 형식) 또는 서비스 계정 파일 경로 지원. 오류 시 로컬로 몰래 전환하지 않는다.
            raw = settings.firebase_key
            try:
                value = json.loads(raw) if raw.startswith('{') else str(Path(raw).expanduser())
                cred = credentials.Certificate(value)
                app_name = 'appearance-song-bot'
                try:
                    app = firebase_admin.get_app(app_name)
                except ValueError:
                    app = firebase_admin.initialize_app(cred, name=app_name)
                self.db = firestore.client(app=app)
            except Exception as exc:
                raise RuntimeError('Firebase 인증 설정을 읽지 못했습니다. FIREBASE_SERVICE_ACCOUNT의 JSON/파일 경로를 확인하세요.') from exc
            self.mode = 'firebase'
        else:
            settings.data_dir.mkdir(parents=True, exist_ok=True)
            self.sql = sqlite3.connect(settings.data_dir / 'songs.sqlite3', check_same_thread=False, timeout=30)
            self.sql.execute('PRAGMA journal_mode=WAL')
            self.sql.execute('PRAGMA busy_timeout=30000')
            self.sql.execute('PRAGMA synchronous=NORMAL')
            # 연결(봇)마다 기본 2MB까지 커지는 페이지 캐시를 256KB로 제한한다.
            self.sql.execute('PRAGMA cache_size=-256')
            self.sql.execute('CREATE TABLE IF NOT EXISTS docs (path TEXT PRIMARY KEY, body TEXT NOT NULL)')
            self.sql.commit()
            self.mode = 'local'
            log.info('데이터 저장소: Railway Volume의 SQLite 사용 (%s)', settings.data_dir / 'songs.sqlite3')

    @property
    def revision(self) -> int:
        """In-process committed-write revision; reading it never accesses the DB."""
        return self._shared_revision.value

    def _read(self, path: str) -> dict | None:
        if self.db is not None:
            d = self.db.document(path).get(timeout=12)
            return d.to_dict() if d.exists else None
        row = self.sql.execute('SELECT body FROM docs WHERE path=?', (path,)).fetchone()
        return json.loads(row[0]) if row else None

    def _require_persistent_local_write(self, path: str = ''):
        if self.db is None and self.settings.on_railway and path != 'webUsers/admin':
            from persistence import storage_status
            report = storage_status(self.settings)
            if not report['uploadsAllowed']:
                raise ValueError('곡 정보/계정도 임시 디스크에만 저장되는 상태라 변경을 중단했습니다. ' + report['message'])

    def _write(self, path: str, body: dict, merge: bool = False):
        # A bootstrap admin can still sign in to read the storage diagnostic.
        # Other local records must never be acknowledged as saved on ephemeral Railway disk.
        self._require_persistent_local_write(path)
        if self.db is not None:
            self.db.document(path).set(body, merge=merge, timeout=12)
        else:
            if merge:
                existing = self._read(path)
                body = {**(existing or {}), **body}
                # Every song/event save calls create_team. Once the parent team
                # exists, avoid a redundant disk commit and cache invalidation.
                if existing == body:
                    return
            self.sql.execute('INSERT OR REPLACE INTO docs VALUES (?,?)', (path, json.dumps(body, ensure_ascii=False)))
            self.sql.commit()
        self._shared_revision.value += 1

    def _list(self, collection: str) -> list[dict]:
        if self.db is not None:
            return [{'id': d.id, **(d.to_dict() or {})} for d in self.db.collection(collection).stream(timeout=12)]
        prefix = collection + '/'
        # Exact indexed range: '/' is immediately before '0' in SQLite's BINARY
        # ordering. Unlike LIKE this also treats team names with %/_ literally.
        rows = self.sql.execute('SELECT path,body FROM docs WHERE path>=? AND path<?',
                                (prefix, collection + '0')).fetchall()
        return [{'id': p[len(prefix):], **json.loads(b)} for p, b in rows if '/' not in p[len(prefix):]]

    def _apply(self, writes: list[tuple[str, dict | None]]):
        self._require_persistent_local_write()
        if self.db is not None:
            batch = self.db.batch()
            for path, body in writes:
                if body is None:
                    batch.delete(self.db.document(path))
                else:
                    batch.set(self.db.document(path), body)
            batch.commit(timeout=15)
        else:
            with self.sql:
                for path, body in writes:
                    if body is None:
                        self.sql.execute('DELETE FROM docs WHERE path=?', (path,))
                    else:
                        self.sql.execute('INSERT OR REPLACE INTO docs VALUES (?,?)', (path, json.dumps(body, ensure_ascii=False)))
        if writes:
            self._shared_revision.value += 1

    async def _run(self, func, *args):
        def locked():
            with self.lock:
                return func(*args)
        return await asyncio.to_thread(locked)

    def _teams(self) -> list[str]:
        if self.db is not None:
            # 부모 문서 없이 하위 컬렉션만 만들어진 구버전 팀도 찾는다.
            names = {r.id for r in self.db.collection('teams').list_documents(timeout=12)}
        else:
            names = {p[0].split('/')[1] for p in self.sql.execute(
                "SELECT path FROM docs WHERE path>='teams/' AND path<'teams0'")}
        return sorted(names | {'A팀', '청팀', '백팀'})

    async def teams(self) -> list[str]:
        return await self._run(self._teams)

    async def create_team(self, team: str):
        team = clean_name(team, '팀 이름')
        await self._run(self._write, f'teams/{team}', {'name': team}, True)

    @staticmethod
    def _slot_key(slot: str, primary_key: str, secondary_key: str) -> str:
        return secondary_key if str(slot or 'primary').lower() == 'secondary' else primary_key

    async def get_team(self, guild_id: int, slot: str = 'primary') -> str:
        d = await self._run(self._read, f'guilds/{guild_id}')
        secondary = str(slot or 'primary').lower() == 'secondary'
        key = self._slot_key(slot, 'team', 'teamSecondary')
        default_team = '백팀' if secondary else '청팀'
        return (d or {}).get(key, default_team)

    def _merge_team_missing_records(self, source: str, target: str) -> int:
        """source의 기존 팀 데이터를 target으로 *복사*한다.

        이미 target에 같은 키가 있으면 절대 덮어쓰지 않는다. 원본도 삭제하지 않는다.
        2026-09-19 청백전 V2에서 A팀 선택을 청팀으로 바꾸며 기존 데이터가
        사라진 것처럼 보였던 문제를 안전하게 복구하기 위한 일회성 호환 처리다.
        """
        source, target = clean_name(source), clean_name(target)
        writes: list[tuple[str, dict | None]] = []
        collections = [*SONG_COLLECTIONS.values(), 'lineup', 'state', 'events']
        for collection in collections:
            for row in self._list(f'teams/{source}/{collection}'):
                doc_id = row.get('id')
                if not doc_id:
                    continue
                target_path = f'teams/{target}/{collection}/{doc_id}'
                if self._read(target_path) is not None:
                    continue
                body = {k: v for k, v in row.items() if k != 'id'}
                writes.append((target_path, body))
        if writes:
            self._apply(writes)
        return len(writes)

    async def ensure_dual_team_defaults(self, guild_id: int):
        """청백전 기본 팀을 준비하고, 구버전 A팀 데이터는 비파괴 방식으로 청팀에 합친다."""
        path = f'guilds/{guild_id}'
        d = await self._run(self._read, path) or {}

        await self.create_team('청팀')
        await self.create_team('백팀')

        body = {}
        if not d.get('dualTeamDefaultsV2'):
            body['dualTeamDefaultsV2'] = True
            if not d.get('team') or d.get('team') == 'A팀':
                body['team'] = '청팀'
            if not d.get('teamSecondary') or d.get('teamSecondary') == 'A팀':
                body['teamSecondary'] = '백팀'

        # V2를 이미 적용한 서버도 여기까지 온다.
        # A팀의 기존 곡/응원가/상황곡/타순/상황 사운드/볼륨을 청팀으로 합치되
        # 청팀에 새로 만든 같은 이름의 데이터는 보존하고 A팀 원본도 그대로 둔다.
        if not d.get('legacyATeamMergedIntoBlueV3'):
            copied = await self._run(self._merge_team_missing_records, 'A팀', '청팀')
            body['legacyATeamMergedIntoBlueV3'] = True
            if copied:
                log.warning('기존 A팀 데이터 %s개를 청팀에 비파괴 복사했습니다. A팀 원본은 유지됩니다.', copied)

        if body:
            await self._run(self._write, path, body, True)

    async def set_team(self, guild_id: int, team: str, slot: str = 'primary'):
        await self.create_team(team)
        key = self._slot_key(slot, 'team', 'teamSecondary')
        await self._run(self._write, f'guilds/{guild_id}', {key: team}, True)

    async def get_notification_channel(self, guild_id: int, slot: str = 'primary') -> int | None:
        d = await self._run(self._read, f'guilds/{guild_id}')
        key = self._slot_key(slot, 'notificationChannelId', 'notificationChannelIdSecondary')
        value = (d or {}).get(key)
        try:
            return int(value) if value else None
        except (TypeError, ValueError):
            return None

    async def set_notification_channel(self, guild_id: int, channel_id: int | None, slot: str = 'primary'):
        # 같은 guild 문서에 merge하여 현재 팀 설정을 보존한다. None은 '자동 선택'을 뜻한다.
        value = int(channel_id) if channel_id else None
        key = self._slot_key(slot, 'notificationChannelId', 'notificationChannelIdSecondary')
        await self._run(self._write, f'guilds/{guild_id}', {key: value}, True)

    async def songs(self, team: str, category: str = 'entrance') -> list[dict]:
        category = song_category(category)
        rows = await self._run(self._list, f'teams/{clean_name(team)}/{SONG_COLLECTIONS[category]}')
        return sorted([{'source': 'youtube', **d, 'name': d['id'], 'category': category, 'volumePercent': saved_volume_percent(d)} for d in rows], key=lambda d: d['name'])

    async def library(self, team: str) -> dict[str, list[dict]]:
        team = clean_name(team)
        def work():
            return {category: self._song_rows(self._list(f'teams/{team}/{SONG_COLLECTIONS[category]}'), category)
                    for category in SONG_CATEGORIES}
        return await self._run(work)

    @staticmethod
    def _song_rows(rows: list[dict], category: str) -> list[dict]:
        return sorted([{'source': 'youtube', **d, 'name': d['id'], 'category': category,
                        'volumePercent': saved_volume_percent(d)} for d in rows], key=lambda d: d['name'])

    async def dashboard_snapshot(self, requested_team: str = '', guild_id: int | None = None,
                                 slot: str = 'primary') -> dict:
        """Read a consistent dashboard in one executor dispatch, without caching accounts.

        SQLite reads one indexed team subtree instead of separately scanning every
        library/lineup/event collection. Firebase retains its original collection
        paths and queries. Committed local/Discord writes invalidate cached results.
        """
        if requested_team:
            requested_team = clean_name(requested_team, '팀 이름')
        def work():
            teams = self._teams()
            guild = (self._read(f'guilds/{guild_id}') or {}) if guild_id is not None else {}
            key = self._slot_key(slot, 'team', 'teamSecondary')
            active = (guild.get(key, '백팀' if slot == 'secondary' else '청팀')
                      if guild_id is not None else 'A팀')
            team = clean_name(requested_team or active, '팀 이름')
            if team not in teams:
                teams.append(team)
            prefix = f'teams/{team}/'
            if self.db is None:
                rows = self.sql.execute('SELECT path,body FROM docs WHERE path>=? AND path<?',
                                        (prefix, f'teams/{team}0')).fetchall()
                documents = {path[len(prefix):]: json.loads(raw) for path, raw in rows}
                def collection(name):
                    start = name + '/'
                    return [{'id': path[len(start):], **value} for path, value in documents.items()
                            if path.startswith(start) and '/' not in path[len(start):]]
                volume = documents.get('state/volume') or {}
                game = documents.get('state/game') or {}
            else:
                def collection(name):
                    return self._list(prefix + name)
                volume = self._read(prefix + 'state/volume') or {}
                game = self._read(prefix + 'state/game') or {}
            library = {category: self._song_rows(collection(SONG_COLLECTIONS[category]), category)
                       for category in SONG_CATEGORIES}
            lineup = {row['id']: row.get('name', '') for row in collection('lineup')}
            return {'revision': self.revision, 'teams': teams, 'team': team, 'activeTeam': active,
                    'library': library, 'events': {row['id']: row for row in collection('events')},
                    'lineup': {str(i): lineup.get(str(i), '') for i in range(1, 10)},
                    'state': {'volume': max(0.0, min(1.0, float(volume.get('value', .5)))),
                              'currentOrder': int(game.get('currentOrder', 1))}}
        return await self._run(work)

    async def song(self, team: str, name: str, category: str = 'entrance') -> dict | None:
        category, name = song_category(category), clean_name(name)
        d = await self._run(self._read, f'teams/{clean_name(team)}/{SONG_COLLECTIONS[category]}/{name}')
        return {'source': 'youtube', **d, 'name': name, 'category': category, 'volumePercent': saved_volume_percent(d)} if d is not None else None

    def _song_reference_writes(self, root: str, category: str, old: str, new: str | None):
        """Run under the same store lock/atomic batch as the song rename/delete."""
        writes = []
        if category == 'entrance':
            for row in self._list(f'{root}/lineup'):
                if row.get('name') == old:
                    data = {k: v for k, v in row.items() if k != 'id'}
                    data['name'] = new
                    writes.append((f'{root}/lineup/{row["id"]}', data if new else None))
        for row in self._list(f'{root}/events'):
            data = {k: v for k, v in row.items() if k != 'id'}
            changed = False
            if row.get('songName') == old and row.get('category', 'situation') == category:
                if new:
                    data['songName'] = new
                else:
                    data.pop('songName', None)
                    data.pop('category', None)
                changed = True
            tracks = row.get('tracks')
            if isinstance(tracks, list):
                next_tracks = []
                for track in tracks:
                    if not isinstance(track, dict): continue
                    item = dict(track)
                    if (item.get('type') == 'song' and item.get('songName') == old
                            and item.get('category', 'situation') == category):
                        changed = True
                        if not new: continue
                        item['songName'] = new
                    next_tracks.append(item)
                if changed: data['tracks'] = next_tracks
            if changed:
                has_source = bool(data.get('songName') or data.get('assetId') or data.get('file') or data.get('tracks'))
                # Deleted built-ins must never reappear as a side-effect of deleting a song.
                if not has_source and not data.get('isCustom') and not data.get('deleted'):
                    writes.append((f'{root}/events/{row["id"]}', None))
                else:
                    writes.append((f'{root}/events/{row["id"]}', data))
        return writes

    async def save_song(self, team: str, song: dict, *, old_name: str | None = None):
        team, name = clean_name(team), clean_name(song['name'])
        category = song_category(song.get('category', 'entrance'))
        old = clean_name(old_name) if old_name is not None else None
        if 'volumePercent' in song:
            volume_percent(song['volumePercent'])  # Discord/internal writers use the same bounds.
        await self.create_team(team)
        def work():
            root = f'teams/{team}'
            prefix = f'{root}/{SONG_COLLECTIONS[category]}'
            previous = self._read(f'{prefix}/{old or name}')
            if old is not None and previous is None:
                raise ValueError('수정할 곡이 없습니다. 다른 사용자가 이름을 바꾸거나 삭제했을 수 있습니다. 새로고침하세요.')
            if old is not None and old != name and self._read(f'{prefix}/{name}') is not None:
                raise ValueError('같은 종류에 새 닉네임 / 이름의 곡이 이미 있습니다. 다른 이름을 입력하세요.')
            data = {**(previous or {}), **{k: v for k, v in song.items() if k not in {'name', 'id', 'category'}}}
            data['volumePercent'] = saved_volume_percent(data)
            if data.get('source', 'youtube') == 'youtube':
                data.pop('assetId', None)
            else:
                data.pop('url', None)
            writes = [(f'{prefix}/{name}', data)]
            if old is not None and old != name:
                writes.append((f'{prefix}/{old}', None))
                writes.extend(self._song_reference_writes(root, category, old, name))
            self._apply(writes)
        await self._run(work)

    async def delete_song(self, team: str, name: str, category: str = 'entrance'):
        root = f'teams/{clean_name(team)}'
        category, name = song_category(category), clean_name(name)
        def work():
            writes = [(f'{root}/{SONG_COLLECTIONS[category]}/{name}', None)]
            writes.extend(self._song_reference_writes(root, category, name, None))
            self._apply(writes)
        await self._run(work)

    async def lineup(self, team: str) -> dict[str, str]:
        rows = await self._run(self._list, f'teams/{clean_name(team)}/lineup')
        return {str(i): next((d.get('name', '') for d in rows if d['id'] == str(i)), '') for i in range(1, 10)}

    async def save_lineup(self, team: str, values: dict):
        if set(values) - {str(i) for i in range(1, 10)}:
            raise ValueError('타순은 1~9번만 가능합니다.')
        await self.create_team(team)
        writes = []
        for order, name in values.items():
            writes.append((f'teams/{team}/lineup/{order}', {'name': clean_name(name)} if name else None))
        await self._run(self._apply, writes)

    async def state(self, team: str) -> dict:
        team = clean_name(team)
        def work():
            volume = self._read(f'teams/{team}/state/volume') or {}
            game = self._read(f'teams/{team}/state/game') or {}
            return {'volume': max(0.0, min(1.0, float(volume.get('value', .5)))), 'currentOrder': int(game.get('currentOrder', 1))}
        return await self._run(work)

    async def set_volume(self, team: str, value: float):
        if not 0 <= value <= 1:
            raise ValueError('볼륨은 0~100%입니다.')
        await self._run(self._write, f'teams/{clean_name(team)}/state/volume', {'value': value})

    async def set_order(self, team: str, value: int):
        if not 1 <= value <= 9:
            raise ValueError('타순은 1~9번입니다.')
        await self._run(self._write, f'teams/{clean_name(team)}/state/game', {'currentOrder': value}, True)

    async def rename(self, team: str, old: str, new: str, category: str = 'entrance'):
        team, old, new = clean_name(team), clean_name(old), clean_name(new)
        category = song_category(category)
        if old == new:
            raise ValueError('기존 이름과 새 이름이 같습니다.')
        def work():
            root = f'teams/{team}'
            prefix = f'{root}/{SONG_COLLECTIONS[category]}'
            if self._read(f'{prefix}/{new}') is not None:
                raise ValueError('같은 종류에 새 이름의 곡이 이미 있습니다.')
            song = self._read(f'{prefix}/{old}')
            writes = self._song_reference_writes(root, category, old, new)
            if song is not None:
                writes += [(f'{prefix}/{new}', song), (f'{prefix}/{old}', None)]
            if not writes:
                raise ValueError('기존 이름의 곡/타순이 없습니다.')
            self._apply(writes)
        await self._run(work)

    async def event(self, team: str, key: str) -> dict | None:
        return await self._run(self._read, f'teams/{clean_name(team)}/events/{clean_name(key)}')

    async def events(self, team: str) -> list[dict]:
        return await self._run(self._list, f'teams/{clean_name(team)}/events')

    async def set_event(self, team: str, key: str, data: dict | None):
        await self.create_team(team)
        await self._run(self._apply, [(f'teams/{clean_name(team)}/events/{clean_name(key)}', data)])

    def playback_snapshot(self) -> dict:
        """Memory only: safe for the frequent live-status endpoint. Shared by both bot slots."""
        return dict(PLAYBACK_CACHE.get(self.playback_cache_key, {'enabled': True, 'revision': 0}))

    async def playback_settings(self) -> dict:
        if self.playback_cache_key not in PLAYBACK_CACHE:
            def work():
                with PLAYBACK_LOCK:
                    if self.playback_cache_key in PLAYBACK_CACHE:
                        return
                    doc = self._read('settings/playback') or {}
                    PLAYBACK_CACHE[self.playback_cache_key] = {
                        'enabled': doc.get('autoEntranceEnabled', True) is not False,
                        'revision': int(doc.get('autoEntranceRevision', 0)),
                    }
            await self._run(work)
        return self.playback_snapshot()

    async def set_auto_entrance(self, enabled: bool) -> dict:
        if type(enabled) is not bool:
            raise ValueError('ON/OFF 값은 true 또는 false여야 합니다.')
        def work():
            # Both Discord clients also share this lock when using optional Firestore.
            with PLAYBACK_LOCK:
                doc = self._read('settings/playback') or {}
                revision = int(doc.get('autoEntranceRevision', 0)) + 1
                self._write('settings/playback', {'autoEntranceEnabled': enabled,
                            'autoEntranceRevision': revision}, True)
                PLAYBACK_CACHE[self.playback_cache_key] = {'enabled': enabled, 'revision': revision}
        await self._run(work)
        return self.playback_snapshot()

    async def export(self) -> dict:
        result = {'schema': 2, 'note': 'JSON에는 오디오가 없습니다. 오디오 포함 ZIP 백업도 내려받으세요.', 'teams': {}, 'playbackSettings': await self.playback_settings()}
        for name in await self.teams():
            library = await self.library(name)
            result['teams'][name] = {'songs': library['entrance'], 'library': library,
                'lineup': await self.lineup(name), 'state': await self.state(name), 'events': await self.events(name)}
        return result


    # ---- Web accounts -------------------------------------------------
    async def web_user(self, username: str) -> dict | None:
        username = str(username or '').strip().lower()
        if not username: return None
        d = await self._run(self._read, f'webUsers/{username}')
        return {'username': username, **d} if d is not None else None

    async def web_users(self) -> list[dict]:
        rows = await self._run(self._list, 'webUsers')
        return sorted([{'username': d['id'], **{k:v for k,v in d.items() if k != 'id'}} for d in rows], key=lambda x: (x.get('role') != 'admin', x.get('username','')))

    async def save_web_user(self, username: str, data: dict, merge: bool = False):
        username = str(username or '').strip().lower()
        if not username: raise ValueError('아이디가 필요합니다.')
        await self._run(self._write, f'webUsers/{username}', data, merge)

    async def delete_web_user(self, username: str):
        await self._run(self._apply, [(f'webUsers/{str(username).strip().lower()}', None)])

    async def close(self):
        if self.sql is not None:
            await self._run(self.sql.close)
