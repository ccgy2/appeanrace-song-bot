"""상주 메모리 절약. 주기적으로 도는 작업 없이, 일이 끝난 뒤에만 한 번 정리한다."""
from __future__ import annotations
import asyncio
from concurrent.futures import ThreadPoolExecutor
import ctypes
import gc
import os
import sys
import threading

# 기본값은 min(32, CPU+4)이다. Railway는 호스트 CPU 수가 보여 최대 32개까지 늘어난다.
# 비밀번호 해시(최대 2)·파일 검사(1)·백업(1)이 동시에 돌아도 DB 작업용 여유가 남는다.
EXECUTOR_THREADS = 6
RELEASE_DELAY_SECONDS = 20.0
_timer: asyncio.TimerHandle | None = None


def _load_malloc_trim():
    if not sys.platform.startswith('linux'):
        return None
    try:
        trim = ctypes.CDLL(None).malloc_trim  # glibc 전용. musl에는 없다.
    except (OSError, AttributeError):
        return None
    trim.argtypes, trim.restype = [ctypes.c_size_t], ctypes.c_int
    return trim


_malloc_trim = _load_malloc_trim()


def tune_event_loop():
    """실행 중인 이벤트 루프의 작업 스레드 수를 제한한다."""
    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=EXECUTOR_THREADS, thread_name_prefix='worker'))


def release_memory():
    """쓰지 않는 객체를 회수하고, 빈 힙을 운영체제에 돌려준다."""
    gc.collect()
    if _malloc_trim is not None:
        _malloc_trim(0)


def _audio_playing() -> bool:
    from discord.player import AudioPlayer
    return any(isinstance(thread, AudioPlayer) for thread in threading.enumerate())


def _release_if_quiet():
    global _timer
    _timer = None
    # 재생 중 정리는 소리를 끊을 수 있다. 재생이 끝날 때 다시 예약되므로 건너뛴다.
    if not _audio_playing():
        release_memory()


def request_release(delay: float = RELEASE_DELAY_SECONDS):
    """연속 요청은 마지막 요청 기준으로 한 번만 실행한다. 이벤트 루프에서 호출한다."""
    global _timer
    if _timer is not None:
        _timer.cancel()
    _timer = asyncio.get_running_loop().call_later(delay, _release_if_quiet)


def drop_file_cache(fd: int, offset: int = 0, length: int = 0):
    """이미 처리한 파일의 페이지 캐시를 비운다. 파일 내용에는 영향이 없다."""
    if hasattr(os, 'posix_fadvise'):
        try:
            os.posix_fadvise(fd, offset, length, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass
