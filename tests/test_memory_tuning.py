import asyncio
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import memory_tuning


class MemoryTuningTests(unittest.IsolatedAsyncioTestCase):
    async def test_executor_is_bounded_and_completes_a_burst(self):
        memory_tuning.tune_event_loop()
        names = await asyncio.gather(*(
            asyncio.to_thread(lambda: threading.current_thread().name) for _ in range(200)))
        self.assertEqual(len(names), 200)
        self.assertLessEqual(len(set(names)), memory_tuning.EXECUTOR_THREADS)

    async def test_requests_are_merged_into_one_release(self):
        with patch.object(memory_tuning, 'release_memory') as release:
            for _ in range(5):
                memory_tuning.request_release(.02)
            await asyncio.sleep(.1)
        release.assert_called_once_with()

    async def test_release_is_skipped_while_audio_is_playing(self):
        with patch.object(memory_tuning, 'release_memory') as release, \
                patch.object(memory_tuning, '_audio_playing', return_value=True):
            memory_tuning.request_release(.01)
            await asyncio.sleep(.05)
        release.assert_not_called()

    def test_release_and_cache_drop_preserve_file(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'a.bin'
            path.write_bytes(b'x' * 100_000)
            with path.open('rb') as stream:
                memory_tuning.drop_file_cache(stream.fileno())
            self.assertEqual(path.read_bytes(), b'x' * 100_000)
        memory_tuning.release_memory()

    def test_deploy_files_use_the_saving_flags(self):
        config = json.loads((ROOT / 'railway.json').read_text(encoding='utf-8'))
        self.assertEqual(config['deploy']['startCommand'], 'python -OO main.py')
        self.assertEqual(config['deploy']['limitOverride']['containers']['memoryBytes'], 768 * 1024 * 1024)
        self.assertIn('MALLOC_ARENA_MAX=1', (ROOT / 'Dockerfile').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
