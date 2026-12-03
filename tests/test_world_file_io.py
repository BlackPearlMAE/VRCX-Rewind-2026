"""Offline collector checkpoint/export regression checks. No login or API requests."""
import contextlib
import io
import json
from pathlib import Path
import runpy
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from world_file_io import atomic_write


class CollectorWrites(unittest.TestCase):
    def test_transient_windows_lock_is_retried(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'catalog.bin'
            target.write_bytes(b'old')
            replace = Path.replace
            attempts = []
            def locked_then_replace(source, destination):
                attempts.append(source)
                if len(attempts) < 3:
                    raise PermissionError('synthetic temporary lock')
                return replace(source, destination)
            with patch('world_file_io.Path.replace', locked_then_replace), patch('world_file_io.time.sleep') as sleep:
                atomic_write(target, b'new')
            self.assertEqual(target.read_bytes(), b'new')
            self.assertEqual(len(attempts), 3)
            self.assertEqual(sleep.call_count, 2)
            self.assertEqual(list(Path(directory).glob('*.tmp')), [])

    def test_persistent_lock_preserves_both_versions(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'catalog.bin'
            target.write_bytes(b'old')
            with patch('world_file_io.Path.replace', side_effect=PermissionError('synthetic lock')) as replace, patch('world_file_io.time.sleep'):
                with self.assertRaisesRegex(PermissionError, 'new content is retained'):
                    atomic_write(target, b'new')
            self.assertEqual(replace.call_count, 8)
            self.assertEqual(target.read_bytes(), b'old')
            staged = list(Path(directory).glob('*.tmp'))
            self.assertEqual(len(staged), 1)
            self.assertEqual(staged[0].read_bytes(), b'new')

    def test_export_only_never_constructs_api_or_rewrites_cache(self):
        script = Path(__file__).resolve().parents[1] / 'scripts/discover-world-thumbnails.py'
        namespace = runpy.run_path(str(script))
        main = namespace['main']
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / 'cache.json'
            output = Path(directory) / 'worlds.bin'
            content = json.dumps({'wrld_00000000-0000-0000-0000-000000000001': {
                'status': 'ok', 'file': '00000000-0000-0000-0000-000000000002', 'version': 3
            }})
            cache.write_text(content)
            with patch.dict(main.__globals__, {'Api': lambda *args: self.fail('API must not start')}), patch.object(sys, 'argv', [str(script), '--export-only', '--cache', str(cache), '--output', str(output)]), contextlib.redirect_stdout(io.StringIO()):
                main()
            payload = output.read_bytes()
            self.assertEqual(payload[:4], b'VWI1')
            self.assertEqual(struct.unpack_from('<I', payload, 4)[0], 1)
            self.assertEqual(len(payload), 44)
            self.assertEqual(cache.read_text(), content)

    def test_author_search_adds_public_worlds_and_resumes_pagination(self):
        script = Path(__file__).resolve().parents[1] / 'scripts/discover-world-thumbnails.py'
        main = runpy.run_path(str(script))['main']
        first_author = 'usr_00000000-0000-0000-0000-000000000001'
        second_author = 'usr_00000000-0000-0000-0000-000000000002'
        other_author = 'usr_00000000-0000-0000-0000-000000000003'

        def world(number, author, status='public', image=True):
            row = {'id': f'wrld_00000000-0000-0000-0000-{number:012d}', 'authorId': author, 'releaseStatus': status}
            if image:
                row['thumbnailImageUrl'] = f'https://api.vrchat.cloud/api/1/image/file_00000000-0000-0000-0000-{number:012d}/1/256'
            return row

        calls = []
        self_test = self

        class FakeApi:
            def __init__(self, contact, delay):
                pass

            def request(self, path):
                url = urlsplit(path)
                query = parse_qs(url.query)
                self_test.assertEqual(url.path, 'worlds')
                self_test.assertEqual(query['releaseStatus'], ['public'])
                author = query.get('userId', [None])[0]
                offset = int(query['offset'][0])
                calls.append((author, offset))
                return {
                    (None, 0): [world(1, first_author), world(2, second_author, image=False)],
                    (first_author, 0): [world(1, first_author), world(3, first_author), world(4, other_author)],
                    (first_author, 3): [world(5, first_author), world(6, first_author, status='private')],
                    (second_author, 0): [world(7, second_author)],
                }[author, offset]

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache, state, output = (root / name for name in ('cache.json', 'state.json', 'candidate.bin'))
            published = root / 'published.bin'
            published_world = world(8, first_author)['id']
            main.__globals__['export_catalog'](published, {published_world: {
                'status': 'ok', 'file': '00000000-0000-0000-0000-000000000008', 'version': 1,
            }})
            argv = [str(script), '--fetch', '--contact', 'example.invalid', '--max-requests', '2',
                    '--cache', str(cache), '--state', str(state), '--output', str(output)]
            with patch.dict(main.__globals__, {'Api': FakeApi, 'PAGE_SIZE': 3, 'PUBLISHED_CATALOG': published,
                                               'sources': lambda tags: [{'endpoint': 'worlds', 'releaseStatus': 'public'}]}), \
                    patch.object(sys, 'argv', argv), contextlib.redirect_stdout(io.StringIO()):
                main()
                self.assertEqual(calls, [(None, 0), (first_author, 0)])
                self.assertEqual(json.loads(state.read_text())['authors'][first_author]['offset'], 3)
                main()
                main()
            self.assertEqual(calls, [(None, 0), (first_author, 0), (first_author, 3), (second_author, 0)])
            self.assertEqual(set(json.loads(cache.read_text())), {world(n, first_author)['id'] for n in (1, 3, 5, 7, 8)})
            checkpoint = json.loads(state.read_text())
            self.assertTrue(all(progress['done'] for progress in checkpoint['authors'].values()))
            self.assertEqual(checkpoint['authorWorldsAdded'], 3)
            payload = output.read_bytes()
            self.assertEqual(struct.unpack_from('<4sI', payload), (b'VWI1', 5))
            self.assertEqual(len(payload), 8 + 5 * 36)

    def test_backfill_checks_existing_worlds_and_reuses_author_listing_results(self):
        script = Path(__file__).resolve().parents[1] / 'scripts/discover-world-thumbnails.py'
        main = runpy.run_path(str(script))['main']
        author = 'usr_aaaaaaaa-0000-0000-0000-000000000001'
        private_author = 'usr_bbbbbbbb-0000-0000-0000-000000000002'
        worlds = [f'wrld_00000000-0000-0000-0000-{number:012d}' for number in range(1, 6)]
        first, sibling, private, missing, discovered = worlds
        file_id = '00000000-0000-0000-0000-000000000010'
        calls = []

        class FakeApi:
            def __init__(self, contact, delay):
                pass

            def request(self, path):
                url = urlsplit(path)
                if url.query:
                    query = parse_qs(url.query)
                    calls.append(query['userId'][0])
                    return [
                        {'id': world, 'authorId': author, 'releaseStatus': 'public',
                         'thumbnailImageUrl': f'https://api.vrchat.cloud/api/1/image/file_{file_id}/1/256'}
                        for world in (first, sibling, discovered)
                    ]
                world = url.path.removeprefix('worlds/')
                calls.append(world)
                if world == missing:
                    raise HTTPError(path, 404, 'not found', None, None)
                if world == private:
                    return {'id': world, 'authorId': private_author, 'releaseStatus': 'private'}
                return {'id': world, 'authorId': author, 'releaseStatus': 'public'}

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache, state, output, published = (root / name for name in ('cache.json', 'state.json', 'candidate.bin', 'published.bin'))
            main.__globals__['export_catalog'](published, {
                world: {'status': 'ok', 'file': file_id, 'version': 1} for world in worlds[:4]
            })
            original = published.read_bytes()
            argv = [str(script), '--backfill-authors', '--fetch', '--contact', 'example.invalid', '--max-requests', '2',
                    '--cache', str(cache), '--state', str(state), '--output', str(output)]
            with patch.dict(main.__globals__, {'Api': FakeApi, 'PUBLISHED_CATALOG': published}), \
                    patch.object(sys, 'argv', argv), contextlib.redirect_stdout(io.StringIO()):
                main()
                self.assertEqual(calls, [first, author])
                main()
                main()
            self.assertEqual(calls, [first, author, private, missing])
            entries = json.loads(cache.read_text())
            self.assertEqual(entries[sibling]['authorId'], author)
            for world in (private, missing):
                self.assertTrue(entries[world]['authorChecked'])
                self.assertNotIn('authorId', entries[world])
            checkpoint = json.loads(state.read_text())
            self.assertEqual(set(checkpoint['authors']), {author})
            self.assertEqual(checkpoint['authorWorldsAdded'], 1)
            self.assertEqual(struct.unpack_from('<4sI', output.read_bytes()), (b'VWI1', 5))
            self.assertEqual(published.read_bytes(), original)


if __name__ == '__main__':
    unittest.main()
