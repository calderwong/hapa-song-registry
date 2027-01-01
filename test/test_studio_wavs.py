import hashlib
import json
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import studio_wavs as wav
import ingest_suno as ingest


class StudioTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.data = self.root / 'data'
        self.manifest = self.root / 'manifest.json'
        self.db = self.data / 'hapa_registry.sqlite'
        self.catalog = self.data / 'registry.json'
        self.library = self.root / 'library'
        self.library.mkdir()
        reg = ingest.build_registry(self.library, self.root, [])
        ingest.write_outputs(reg, self.root)
        with sqlite3.connect(self.db) as db:
            db.execute('create table existing_queue (status text)')
            db.execute("insert into existing_queue values ('unchanged')")
        db.close()
        self.rows = []
        for n, (codec, bits) in enumerate([(1, 16), (3, 32)]):
            size = bits // 8
            payload = (b'\1\0' if n == 0 else struct.pack('<f', .25)) * 8000
            fmt = struct.pack('<HHIIHH', codec, 1, 8000, 8000 * size, size, bits)
            chunks = b'fmt ' + struct.pack('<I', len(fmt)) + fmt + b'JUNK\x03\0\0\0abc\0'
            chunks += b'data' + struct.pack('<I', len(payload)) + payload
            body = b'RIFF' + struct.pack('<I', 4 + len(chunks)) + b'WAVE' + chunks
            name = f'take-{n}.wav'
            (self.root / name).write_bytes(body)
            uid = f'12345678-0000-4000-8000-{n:012d}'
            self.rows.append(dict(id=uid, title='Same title', url='https://suno.com/song/' + uid,
                                  file=name, bytes=len(body), sha256=hashlib.sha256(body).hexdigest(),
                                  seconds=1, hz=8000, channels=1, bits=bits, kind='song',
                                  authors=['Artist', 'Source'], lyricAuthors=['Artist'],
                                  style='quiet', prompt='Only one word', provenance={'maxMode': 'unknown'}))

    def run_import(self, apply=True):
        self.manifest.write_text(json.dumps(dict(schema=wav.SCHEMA, root=str(self.root), recordings=self.rows)))
        return wav.register(self.root, self.manifest, apply)

    def test_add_preserve_repeat_and_rebuild(self):
        self.assertEqual(self.run_import(False)['new'], 2)
        self.assertFalse((self.data / wav.LOCAL).exists())
        old = self.catalog.read_bytes()
        report = self.run_import()
        self.assertEqual((Path(report['backup']) / self.catalog.name).read_bytes(), old)
        self.assertEqual(self.run_import()['new'], 0)
        data = json.loads(self.catalog.read_text())
        self.assertEqual(data['counts']['songs'], 2)
        self.assertEqual(data['lyricMasters'][0]['authors'], ['Artist'])
        self.assertEqual([s['id'] for s in data['songs']], [s['id'] for s in self.rows])
        self.assertEqual(data['songs'][0]['raw']['_hapaStudio']['provenance']['maxMode'], 'unknown')
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute('select * from existing_queue').fetchall(), [('unchanged',)])
            self.assertEqual(db.execute('select count(*) from song_authors').fetchone()[0], 4)
        db.close()
        rebuilt = ingest.build_registry(self.library, self.root, [])
        self.assertEqual(data['songs'], rebuilt['songs'])
        db_path = self.root / 'rebuild.sqlite'
        ingest.write_sqlite(rebuilt, db_path)
        with sqlite3.connect(db_path) as db:
            self.assertIn(('Artist',), db.execute('select name from authors').fetchall())
        db.close()
        self.rows[0]['title'] = 'Unreviewed replacement'
        with self.assertRaises(ValueError):
            self.run_import()

    def test_reject_mismatch_and_unsafe_sources(self):
        for key, value in [('seconds', 5), ('hz', 44100), ('bits', 24), ('sha256', 'a' * 64),
                           ('bytes', 98), ('file', '../take-0.wav'), ('id', '12345678'),
                           ('url', self.rows[1]['url']), ('authors', [])]:
            with self.subTest(key=key), patch.dict(self.rows[0], {key: value}), self.assertRaises(ValueError):
                self.run_import()
        self.rows.append(self.rows[0])
        with self.assertRaises(ValueError):
            self.run_import()
        self.rows.pop()
        f = self.root / 'take-1.wav'
        f.rename(self.root / 'redirect.wav')
        f.symlink_to(self.root / 'redirect.wav')
        with self.assertRaises(ValueError):
            self.run_import()
        self.assertFalse((self.data / wav.LOCAL).exists())
        self.assertFalse((self.data / 'backups').exists())

    def test_no_partial_update_on_second_rename_failure(self):
        replace = wav.os.replace
        def fail(source, target):
            if target == self.catalog:
                raise OSError('test failure')
            return replace(source, target)
        original = self.catalog.read_bytes()
        with patch.object(wav.os, 'replace', side_effect=fail), self.assertRaises(OSError):
            self.run_import()
        self.assertEqual(self.catalog.read_bytes(), original)
        self.assertFalse((self.data / wav.LOCAL).exists())
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute('select count(*) from songs').fetchone()[0], 0)
        db.close()
