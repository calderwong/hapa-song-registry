#!/usr/bin/env python3
"""Register complete Studio WAVs in place. No audio imports into an album."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import tempfile

import ingest_suno as ingest
import update_registry_song as update

SCHEMA = 'hapa.studio-wavs.v1'
LOCAL = 'studio-songs.local.json'
MAX_MANIFEST = 16 << 20


def require(ok, message):
    if not ok:
        raise ValueError(message)


def read_manifest(path):
    with path.open('rb') as fp:
        raw = fp.read(MAX_MANIFEST + 1)
    require(len(raw) <= MAX_MANIFEST, 'Studio manifest is too large')
    data = json.loads(raw)
    require(data.get('schema') == SCHEMA and isinstance(data.get('recordings'), list)
            and data['recordings'], 'Expected a Studio WAV manifest with recordings')
    return data


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', value)


def stat_key(s):
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def measure(fp, size):
    """Read RIFF chunks, including metadata before the audio and float mixes."""
    header = fp.read(12)
    require(len(header) == 12 and header[:4] == b'RIFF' and header[8:] == b'WAVE'
            and int.from_bytes(header[4:8], 'little') + 8 == size, 'Invalid RIFF/WAVE size or header')
    fmt = data = None
    while fp.tell() < size:
        chunk = fp.read(8)
        require(len(chunk) == 8, 'Incomplete WAV chunk')
        tag, length = struct.unpack('<4sI', chunk)
        end = fp.tell() + length + length % 2
        require(end <= size, 'Truncated WAV chunk')
        if tag == b'fmt ':
            require(fmt is None and length >= 16, 'Bad WAV format section')
            fmt = struct.unpack('<HHIIHH', fp.read(16))
        elif tag == b'data':
            require(data is None and length, 'Missing or repeated audio')
            data = length
        fp.seek(end)
    require(fmt and data, 'Missing WAV format or data')
    codec, channels, rate, speed, align, bits = fmt
    require(((codec == 1 and bits in (16, 24, 32)) or (codec == 3 and bits == 32))
            and 1 <= channels <= 8 and 8000 <= rate <= 384000 and align == channels * bits // 8
            and speed == rate * align and data % align == 0, 'Unsupported WAV format or inconsistent frames')
    return rate, channels, bits, data / align / rate


def verify_file(path, row):
    with path.open('rb') as fp:
        sig = stat_key(os.fstat(fp.fileno()))
        require(row['bytes'] == sig[2] and sig[2] > 44, 'Byte count mismatch')
        rate, channels, bits, seconds = measure(fp, sig[2])
        require((rate, channels, bits) == (row['hz'], row['channels'], row['bits'])
                and 0 < row['seconds'] and math.isclose(row['seconds'], seconds, abs_tol=.001),
                'WAV duration or format mismatch')
        fp.seek(0)
        h = hashlib.sha256()
        for buf in iter(lambda: fp.read(1024 * 1024), b''):
            h.update(buf)
        require(h.hexdigest() == row['sha256'], 'WAV hash mismatch')
        require(sig == stat_key(path.stat()), 'WAV changed during validation')
        return sig


def studio_songs(manifest, progress=None):
    root = Path(manifest['root'])
    require(root.is_absolute() and root.resolve(strict=True) == root and root.is_dir(),
            'Missing or redirected Studio directory')
    clips, by_id, signatures = [], {}, {}
    for row in manifest['recordings']:
        uid = row['id']
        require(valid_id(uid) and uid not in by_id and row['url'] == 'https://suno.com/song/' + uid,
                f'Invalid, repeated or mismatched Studio ID {uid}')
        name = row['file']
        path = root / name
        require(path.name == name and path.suffix.lower() == '.wav' and path.is_file()
                and not path.is_symlink() and path not in signatures, f'Invalid or repeated WAV for {uid}')
        require(row['title'].strip() and row['authors'] and isinstance(row['provenance'], dict)
                and all(isinstance(a, list) and all(isinstance(x, str) and x.strip() for x in a)
                        for a in (row['authors'], row.get('lyricAuthors', []))), f'Invalid credits for {uid}')
        sources = row.get('sourceIds', [])
        require(isinstance(sources, list) and all(valid_id(v) and v != uid for v in sources),
                f'Invalid source ID for {uid}')
        try:
            signatures[path] = verify_file(path, row)
        except (ValueError, OSError) as exc:
            raise ValueError(f'{uid}: {exc}') from exc
        by_id[uid] = row
        if progress:
            progress(len(by_id), len(manifest['recordings']))
        meta = dict(duration=row['seconds'], type=row.get('kind') or 'song', prompt=row.get('prompt') or '',
                    tags=row.get('style') or '', negative_tags=row.get('exclude') or '')
        if meta['type'] == 'mashup':
            meta['mashup_source_clip_ids'] = sources
        studio = {k: row[k] for k in ('url', 'sha256', 'bytes', 'hz', 'channels', 'bits', 'provenance')}
        studio.update(sourceIds=sources, lyricAuthors=row.get('lyricAuthors', []))
        clips.append(dict(id=uid, title=row['title'], created_at=row.get('createdAt'), status='complete',
                          metadata=meta, model_name=row.get('model'), _hapaLocalPath=str(path), _hapaStudio=studio))
    songs, stems = ingest.normalize_clips(clips, root)
    require(not stems and len(songs) == len(by_id), 'Unresolved Studio recordings')
    for song in songs:
        row = by_id[song['id']]
        song['authors'] = list(dict.fromkeys(row['authors']))
        song['lyricAuthors'] = row.get('lyricAuthors', [])
        require(song['localPath'] == str(root / row['file']), 'Audio path changed while indexing')
    return songs, signatures


def append_studio(songs, incoming):
    known = {s['id']: s for s in songs}
    added = []
    for item in incoming:
        uid = item['id']
        if uid in known:
            old = known[uid]
            require(old.get('raw') == item['raw'] and old.get('localPath') == item['localPath']
                    and old.get('authors') == item['authors'], f'Existing recording conflicts with {uid}')
        else:
            songs.append(item)
            known[uid] = item
            added.append(item)
    return added


def crosscheck(cur, registry):
    for table in ('songs', 'stems'):
        query = 'select id, local_path, lyric_master_id, ' + (
            'prompt_group_id' if table == 'songs' else 'NULL') + ' from ' + table
        actual = {r[0]: r[1:] for r in cur.execute(query)}
        expected = {x['id']: (x.get('localPath'), x.get('lyricMasterId'), x.get('promptGroupId'))
                    for x in registry[table]}
        require(len(expected) == len(registry[table]) and actual == expected,
                f'SQLite and JSON {table} differ. Reconcile before applying.')


def prepare_indexes(registry):
    # The ordinary similarity builder caps results. Preserve already recorded pairs.
    previous = registry.get('similarities', [])
    update.rebuild_derived(registry)
    pairs = {tuple(sorted((v['songA'], v['songB']))): v for v in previous}
    for v in registry['similarities']:
        pairs.setdefault(tuple(sorted((v['songA'], v['songB']))), v)
    registry['similarities'] = list(pairs.values())
    registry['counts']['similarities'] = len(pairs)


def write_json(path, value):
    with path.open('x', encoding='utf-8') as fp:
        json.dump(value, fp, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        fp.write('\n')
        fp.flush()
        os.fsync(fp.fileno())


def commit(data, db, registry, manifest, added, signatures, versions):
    root = data / 'backups'
    root.mkdir(mode=0o700, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix='studio-' + datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-'), dir=root))
    db_file = data / 'hapa_registry.sqlite'
    paths = [data / LOCAL, data / 'registry.json']
    with closing(sqlite3.connect(db_file.as_uri() + '?mode=ro', uri=True)) as src, \
            closing(sqlite3.connect(backup / db_file.name)) as dest:
        src.backup(dest)
    for path, doc in zip(paths, (manifest, registry)):
        if path.exists():
            shutil.copyfile(path, backup / path.name)
        write_json(backup / (path.name + '.new'), doc)
    require((backup / (LOCAL + '.new')).stat().st_size <= MAX_MANIFEST, 'Combined manifest too large')
    cur = db.cursor()
    for song in added:
        update.insert_song(cur, song, registry['generatedAt'])
    update.replace_derived_rows(cur, registry)
    crosscheck(cur, registry)
    require(all(stat_key(p.stat()) == sig for p, sig in signatures.items()), 'WAV changed during indexing')
    require(versions == [stat_key(p.stat()) if p.exists() else None for p in paths], 'Catalog changed during indexing')
    replaced = []
    try:
        for path in paths:
            os.replace(backup / (path.name + '.new'), path)
            replaced.append(path)
        db.commit()
    except BaseException:
        db.rollback()
        for path in reversed(replaced):
            os.replace(path, backup / (path.name + '.uncommitted'))
            if (backup / path.name).exists():
                shutil.copyfile(backup / path.name, path)
        raise
    return backup


def register(project, manifest_path, apply=False, progress=None):
    data = Path(project).resolve() / 'data'
    sidecar, catalog, db_file = data / LOCAL, data / 'registry.json', data / 'hapa_registry.sqlite'
    require(catalog.is_file() and db_file.is_file(), 'Missing registry. Bootstrap the library before appending.')
    versions = [stat_key(p.stat()) if p.exists() else None for p in (sidecar, catalog)]
    incoming = read_manifest(manifest_path)
    manifest = read_manifest(sidecar) if sidecar.exists() else incoming
    if manifest is not incoming:
        require(manifest['root'] == incoming['root'], 'Conflicting Studio roots')
        by_id = {s['id']: s for s in manifest['recordings']}
        seen = set()
        for row in incoming['recordings']:
            uid = row['id']
            require(uid not in seen and by_id.get(uid, row) == row, f'Conflicting or repeated row {uid}')
            seen.add(uid)
            if uid not in by_id:
                manifest['recordings'].append(row)
    songs, signatures = studio_songs(manifest, progress)
    with closing(sqlite3.connect(db_file.as_uri() + ('?mode=rw' if apply else '?mode=ro'), uri=True)) as db:
        db.execute('begin immediate' if apply else 'begin')
        registry = update.load_json(catalog)
        crosscheck(db.cursor(), registry)
        require(not ({s['id'] for s in songs} & {s['id'] for s in registry['stems']}), 'Studio ID matches a stem')
        added = append_studio(registry['songs'], songs)
        report = dict(verified=len(songs), new=len(added), total=len(registry['songs']), applied=False)
        if added:
            prepare_indexes(registry)
            if apply:
                backup = commit(data, db, registry, manifest, added, signatures, versions)
                report.update(applied=True, backup=str(backup))
        return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('--project', type=Path, default=ingest.DEFAULT_PROJECT)
    parser.add_argument('--apply', action='store_true', help='Back up and append after verification')
    args = parser.parse_args()
    def show(n, total):
        if n == total or n % 100 == 0:
            print(f'Verified {n} / {total}', flush=True)
    print(json.dumps(register(args.project, args.manifest, args.apply, show)))
