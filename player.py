"""재생 준비는 별도 스레드에서 처리. 정지/퇴장 후 늦게 추출된 곡이 재생되지 않도록 세대 번호 사용."""
from __future__ import annotations
import asyncio
import base64
import logging
import os
import random
import shlex
import subprocess
import weakref
from collections import defaultdict
from pathlib import Path
import discord
from assets import Assets
from config import Settings
from storage import Store
from validation import youtube_url, time_range
from voice import VoiceManager, VoiceError
from event_tracks import event_tracks
from validation import EVENTS, song_category, saved_volume_percent
from youtube_resolver import YouTubeResolver
from audio_runtime import voice_play_options
from memory_tuning import request_release

log = logging.getLogger(__name__)


class Player:
    def __init__(self, settings: Settings, store: Store, assets: Assets, *, youtube_resolver=None):
        self.settings, self.store, self.assets = settings, store, assets
        self.voice = VoiceManager()
        self.generation = defaultdict(int)
        self.now: dict[int, dict] = {}
        self.extract_tasks: set[asyncio.Task] = set()
        self.preparing: dict[int, asyncio.Task] = {}
        self.event_sequence = defaultdict(int)
        self.event_signatures = {}
        self.cookie_path = self._cookies()
        self.youtube = youtube_resolver or YouTubeResolver(settings, self.cookie_path)

    def _cookies(self) -> str | None:
        if self.settings.cookies_path:
            path = Path(self.settings.cookies_path).expanduser().resolve()
            if not path.is_file():
                raise ValueError('YTDLP_COOKIES_PATH 파일이 없습니다.')
            return str(path)
        if self.settings.cookies_b64:
            try:
                data = base64.b64decode(self.settings.cookies_b64, validate=True)
            except ValueError:
                raise ValueError('YTDLP_COOKIES_B64가 올바른 Base64가 아닙니다.') from None
            path = self.settings.data_dir / 'ytdlp-cookies.txt'
            path.write_bytes(data)
            os.chmod(path, 0o600)
            return str(path)
        return None

    async def _extract_limited(self, url: str) -> dict:
        return await self.youtube.resolve(url)

    def _cancel_preparation(self, guild_id: int):
        task = self.preparing.pop(guild_id, None)
        if task and not task.done():
            task.cancel()

    def stop(self, guild):
        self.generation[guild.id] += 1
        self._cancel_preparation(guild.id)
        vc = guild.voice_client
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()
        self.now[guild.id] = {'title': '정지됨', 'status': 'stopped'}

    async def leave(self, guild):
        self.stop(guild)
        await self.voice.disconnect(guild)

    async def _auto_permitted(self, revision):
        if revision is None: return True
        setting = await self.store.playback_settings()
        return setting['enabled'] and setting['revision'] == revision

    def _source(self, target, *, before: str, options: str, master: float, record: dict | None, team: str):
        percent = saved_volume_percent(record)
        decoder = discord.FFmpegPCMAudio(str(target), executable=self.settings.ffmpeg,
                                        before_options=f'{before} -threads {self.settings.ffmpeg_threads}',
                                        # Keep FFmpeg's default/best audio selection.
                                        # MP4's first audio can be an unused silent
                                        # track; callers retain -vn to exclude video.
                                        options=f'{options} -threads {self.settings.ffmpeg_threads} -filter_threads 1')
        if isinstance(getattr(decoder, '_process', None), subprocess.Popen):
            # FFmpeg can report an expired/blocked stream as EOF with no audio.
            # A weak reference avoids a retained decoder/read-closure cycle.
            decoder.appearance_frame_count = 0
            decoder_ref, decoder_type = weakref.ref(decoder), type(decoder)
            def counted_read():
                current = decoder_ref()
                if current is None:
                    return b''
                data = decoder_type.read(current)
                if data:
                    current.appearance_frame_count += 1
                return data
            decoder.read = counted_read
        source = discord.PCMVolumeTransformer(decoder, volume=master * percent / 100)
        # The single PCM multiplication avoids clipping a boosted track BEFORE
        # a low master gain is applied. Master edits must retain the track gain.
        source.appearance_song_percent = percent
        source.appearance_master_volume = master
        source.appearance_team = team
        return source

    async def play(self, guild, team: str, song: dict, channel=None, order=None, preview=False, *, auto_revision=None):
        if not await self._auto_permitted(auto_revision):
            return False
        self.generation[guild.id] += 1
        self._cancel_preparation(guild.id)
        generation = self.generation[guild.id]
        a, b = time_range(song.get('start', 0), song.get('end', 30))
        duration = min(5, b - a) if preview else b - a
        self.now[guild.id] = {'title': song.get('name', '등장곡'), 'status': 'preparing', 'team': team}
        try:
            if song.get('source', 'youtube') == 'upload':
                asset = self.assets.get(song['assetId'])
                if a >= asset['duration']:
                    raise ValueError('시작 시간이 오디오 길이를 초과합니다.')
                duration = min(duration, asset['duration'] - a)
                target = str(asset['path'])
                before = f'-nostdin -protocol_whitelist file,pipe -ss {a:.3f}'
            else:
                url = youtube_url(song.get('url'))
                task = asyncio.create_task(self._extract_limited(url))
                self.extract_tasks.add(task)
                self.preparing[guild.id] = task
                def done(t):
                    self.extract_tasks.discard(t)
                    if self.preparing.get(guild.id) is t:
                        self.preparing.pop(guild.id, None)
                    if not t.cancelled():
                        t.exception()  # timeout 이후의 백그라운드 실패도 회수한다.
                task.add_done_callback(done)
                try:
                    info = await asyncio.wait_for(asyncio.shield(task), timeout=50)
                except asyncio.CancelledError:
                    if generation != self.generation[guild.id]:
                        return False
                    task.cancel()
                    raise
                except (asyncio.TimeoutError, ValueError) as exc:
                    task.cancel()
                    log.warning('YouTube 추출 실패: %s', type(exc).__name__)
                    raise ValueError('YouTube 오디오를 가져오지 못했습니다. 영상 공개 여부·호스팅 IP 제한을 확인하세요. 직접 MP3 업로드로도 재생할 수 있습니다.') from exc
                target = info['url']
                if info.get('duration') and a >= float(info['duration']):
                    raise ValueError('시작 시간이 영상 길이를 초과합니다.')
                before = f'-nostdin -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -rw_timeout 15000000 -ss {a:.3f}'
                # yt-dlp가 반환한 HTTP 헤더만 사용. 인수는 shell=False로 실행된다.
                headers = info.get('http_headers', {})
                ua = str(headers.get('User-Agent', '')).replace('\r', '').replace('\n', '')
                if ua:
                    before += ' -user_agent ' + shlex.quote(ua)
            if generation != self.generation[guild.id]:
                return False
            if not await self._auto_permitted(auto_revision):
                if generation == self.generation[guild.id]:
                    self.now[guild.id] = {'title': '자동 등장곡 취소됨', 'status': 'stopped'}
                return False
            vc = await self.voice.connect(guild, channel)
            if generation != self.generation[guild.id]:
                return False
            if guild.me.voice and guild.me.voice.mute:
                raise VoiceError('봇이 서버 음소거 상태입니다. 통화방에서 봇의 서버 음소거를 해제하세요.')
            state = await self.store.state(team)
            if generation != self.generation[guild.id]:
                return False
            if not await self._auto_permitted(auto_revision):
                if generation == self.generation[guild.id]:
                    self.now[guild.id] = {'title': '자동 등장곡 취소됨', 'status': 'stopped'}
                return False
            source = self._source(target, before=before, options=f'-vn -t {duration:.3f}',
                                  master=state['volume'], record=song, team=team)
            if song.get('source', 'youtube') != 'upload':
                source.appearance_youtube_url = url
            self._start(guild, vc, source, generation, song.get('name', '등장곡'), team)
            if order is not None:
                await self.store.set_order(team, int(order))
            return True
        except Exception as exc:
            if generation == self.generation[guild.id]:
                self.now[guild.id] = {'title': song.get('name', '등장곡'), 'status': 'error', 'error': str(exc)[:300]}
            raise

    def _start(self, guild, vc, source, generation: int, title: str, team: str):
        if vc.is_playing() or vc.is_paused():
            vc.stop()
        loop = asyncio.get_running_loop()
        def completed(error):
            # PCMVolumeTransformer does not forward FFmpeg's internal error.
            # Capture it before Discord cleans up the decoder on its thread.
            decoder = getattr(source, 'original', None)
            internal_error = getattr(decoder, '_current_error', None)
            process = getattr(decoder, '_process', None)
            exit_code = process.poll() if isinstance(process, subprocess.Popen) else None
            if error is None:
                if isinstance(internal_error, BaseException):
                    error = internal_error
                elif (isinstance(exit_code, int) and exit_code != 0) or getattr(decoder, 'appearance_frame_count', None) == 0:
                    error = RuntimeError('오디오 데이터를 재생하지 못했습니다.')
            def publish():
                request_release()
                if self.generation[guild.id] == generation:
                    self.now[guild.id] = {'title': title, 'team': team, 'status': 'error' if error else 'finished'}
                    if error:
                        # A provider can revoke a stream before its advertised
                        # expiry. The user's next play must obtain a fresh URL.
                        url = getattr(source, 'appearance_youtube_url', None)
                        if url:
                            self.youtube.invalidate(url)
                        self.now[guild.id]['error'] = '오디오 재생이 중단됐습니다. FFmpeg와 원본 파일/링크를 확인하세요.'
                        log.error('오디오 재생 오류: guild=%s (%s)', guild.id, type(error).__name__)
            if not loop.is_closed():
                loop.call_soon_threadsafe(publish)
        try:
            vc.play(source, after=completed, **voice_play_options(self.settings.audio_profile))
        except BaseException:
            source.cleanup()
            raise
        self.now[guild.id] = {'title': title, 'team': team, 'status': 'playing',
                              'songVolumePercent': source.appearance_song_percent,
                              'masterVolumePercent': round(source.appearance_master_volume * 100)}

    def _event_tracks(self, custom: dict | None) -> list[dict]:
        return event_tracks(custom)

    async def event(self, guild, team: str, key: str, channel=None):
        custom = await self.store.event(team, key)
        if custom and custom.get('deleted'):
            raise ValueError('삭제된 경기 상황입니다. 웹에서 복원한 뒤 재생하세요.')
        if key not in EVENTS and not (custom and custom.get('isCustom')):
            raise ValueError('알 수 없는 경기 상황입니다.')
        tracks = self._event_tracks(custom)
        gain_record = custom
        if tracks:
            mode = str((custom or {}).get('playMode') or 'single')
            if mode == 'random':
                track = random.choice(tracks)
            elif mode == 'sequence':
                seq_key = (guild.id, str(team), str(key))
                # Editing gain alone must not restart an event's sequence.
                signature = repr([(t.get('type'), t.get('category'), t.get('songName'), t.get('assetId')) for t in tracks])
                if self.event_signatures.get(seq_key) != signature:
                    self.event_sequence[seq_key] = 0
                    self.event_signatures[seq_key] = signature
                index = self.event_sequence[seq_key] % len(tracks)
                self.event_sequence[seq_key] += 1
                track = tracks[index]
            else:
                track = tracks[0]

            if track.get('type') == 'song':
                song = await self.store.song(team, str(track.get('songName', '')), song_category(track.get('category', 'situation')))
                if not song:
                    raise ValueError('연결된 라이브러리 곡이 없습니다. 경기 사운드에서 목록을 다시 저장하세요.')
                return await self.play(guild, team, song, channel=channel)
            if track.get('type') == 'asset':
                gain_record = track
                path = self.assets.get(str(track.get('assetId', '')))['path']
            else:
                raise ValueError('경기 상황에 연결된 오디오 정보가 올바르지 않습니다.')
        elif custom and custom.get('file'):
            # Legacy file-name based setting.
            path = self.assets.legacy_file(key, custom['file'])
        elif custom and custom.get('isCustom'):
            raise ValueError('연결된 곡이 없습니다. 웹 경기 사운드에서 곡을 추가하세요.')
        else:
            files = self.assets.bundled(key)
            if not files:
                raise ValueError('효과음 파일이 없습니다. 웹에서 상황별 노래나 오디오를 등록하세요.')
            path = random.choice(files)

        self.generation[guild.id] += 1
        self._cancel_preparation(guild.id)
        generation = self.generation[guild.id]
        if generation != self.generation[guild.id]:
            return False
        vc = await self.voice.connect(guild, channel)
        state = await self.store.state(team)
        if generation != self.generation[guild.id]:
            return False
        if guild.me.voice and guild.me.voice.mute:
            raise VoiceError('봇의 서버 음소거를 해제하세요.')
        source = self._source(path, before='-nostdin -protocol_whitelist file,pipe', options='-vn',
                              master=state['volume'], record=gain_record, team=team)
        self._start(guild, vc, source, generation, path.name, team)
        return True

    async def volume(self, guild, team: str, value: int):
        if not 0 <= value <= 100:
            raise ValueError('볼륨은 0~100입니다.')
        await self.store.set_volume(team, value / 100)
        vc = guild.voice_client
        if vc and isinstance(vc.source, discord.PCMVolumeTransformer):
            source = vc.source
            # An editor may be viewing a different team from the song now playing.
            if getattr(source, 'appearance_team', team) != team:
                return
            percent = getattr(source, 'appearance_song_percent', 100)
            source.volume = (value / 100) * (percent / 100)
            source.appearance_master_volume = value / 100
            current = self.now.get(guild.id)
            if current and current.get('status') == 'playing':
                current['masterVolumePercent'] = value
                current['songVolumePercent'] = percent

    async def close(self):
        for task in list(self.extract_tasks):
            task.cancel()
        await self.youtube.close()
        if self.extract_tasks:
            await asyncio.gather(*self.extract_tasks, return_exceptions=True)
