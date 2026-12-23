"""Streaming portable database backup; restoration is a single transaction."""
import datetime as dt
import hashlib
import json
import math
import zipfile
from pathlib import Path
from sqlalchemy import MetaData, select, text, func

PART_SIZE = 18 * 1024 * 1024
FORMAT = 'daqing-database-v1'
# The collision phone library has its own dedicated segmented export/import flow.
EXCLUDED_TABLES = {'phone_profiles'}
LEGACY_ARCHIVE_TABLE = 'wash_archive'

def encode(value):
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return {'$type': type(value).__name__, 'value': value.isoformat()}
    if hasattr(value, 'as_tuple') and value.__class__.__name__ == 'Decimal':
        return {'$type': 'decimal', 'value': str(value)}
    raise TypeError(type(value).__name__)

def decode(value):
    if set(value) != {'$type', 'value'}:
        return value
    typ = value['$type']
    if typ == 'datetime': return dt.datetime.fromisoformat(value['value'])
    if typ == 'date': return dt.date.fromisoformat(value['value'])
    if typ == 'time': return dt.time.fromisoformat(value['value'])
    if typ == 'decimal':
        from decimal import Decimal
        return Decimal(value['value'])
    raise ValueError('unsupported backup value')

def schema(meta):
    return {t.name: [c.name for c in t.columns] for t in meta.sorted_tables
            if t.name not in EXCLUDED_TABLES}


def _check_restore_schema(meta, backup_schema):
    target = {table.name: table for table in meta.sorted_tables if table.name not in EXCLUDED_TABLES}
    source = set(backup_schema) - EXCLUDED_TABLES
    missing = set(target) - source
    extra = source - set(target)
    if missing:
        raise ValueError(f"备份缺少业务表：{'、'.join(sorted(missing))}")
    if extra:
        raise ValueError(f"当前数据库缺少备份中的业务表：{'、'.join(sorted(extra))}")

    for name, table in target.items():
        columns = set(backup_schema[name])
        unknown = columns - set(table.columns.keys())
        if unknown:
            raise ValueError(f"当前表 {name} 缺少备份字段：{'、'.join(sorted(unknown))}")
        required = [
            col.name for col in table.columns
            if col.name not in columns and (col.primary_key or (not col.nullable and col.server_default is None))
        ]
        if required:
            raise ValueError(f"备份表 {name} 缺少必填字段：{'、'.join(required)}")


def export_database(engine, path):
    with engine.connect() as conn:
        if engine.dialect.name == 'postgresql':
            conn = conn.execution_options(isolation_level='REPEATABLE READ')
        with conn.begin():
            if engine.dialect.name == 'postgresql':
                conn.exec_driver_sql("SET LOCAL statement_timeout = '7200000ms'")
            meta = MetaData()
            meta.reflect(bind=conn)
            manifest = {'format': FORMAT, 'created_at': dt.datetime.now(dt.timezone.utc).isoformat(),
                        'schema': schema(meta), 'tables': {}}
            with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as z:
                for i, table in enumerate(t for t in meta.sorted_tables if t.name not in EXCLUDED_TABLES):
                    member = f'tables/{i}.jsonl'
                    count = 0
                    digest = hashlib.sha256()
                    with z.open(member, 'w', force_zip64=True) as dst:
                        result = conn.execution_options(stream_results=True).execute(select(table))
                        try:
                            while rows := result.fetchmany(2000):
                                for row in rows:
                                    line = (json.dumps(dict(row._mapping), default=encode, ensure_ascii=False,
                                                       separators=(',', ':')) + '\n').encode('utf-8')
                                    dst.write(line)
                                    digest.update(line)
                                    count += 1
                        finally:
                            result.close()
                    manifest['tables'][table.name] = {'member': member, 'rows': count, 'sha256': digest.hexdigest()}
                z.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False))
    return manifest

def inspect_backup(engine, path):
    with engine.connect() as conn:
        meta = MetaData()
        meta.reflect(bind=conn)
    with zipfile.ZipFile(path) as z:
        if z.getinfo('manifest.json').file_size > 1024 * 1024:
            raise ValueError('备份清单过大')
        manifest = json.loads(z.read('manifest.json'))
        if manifest.get('format') != FORMAT:
            raise ValueError('无法识别备份格式，请使用机器人导出的 .dqpart 分卷')
        if set(manifest['tables']) != set(manifest['schema']):
            raise ValueError('备份缺少数据表')
        restore_schema = manifest['schema'].copy()
        ignore_empty_archive = LEGACY_ARCHIVE_TABLE in restore_schema and LEGACY_ARCHIVE_TABLE not in meta.tables
        if ignore_empty_archive:
            if manifest['tables'][LEGACY_ARCHIVE_TABLE]['rows'] != 0:
                raise ValueError('备份含有洗数据归档记录（wash_archive），当前数据库没有这张表，无法无损恢复')
            del restore_schema[LEGACY_ARCHIVE_TABLE]
        _check_restore_schema(meta, restore_schema)
        members = [v['member'] for v in manifest['tables'].values()]
        if len(set(members)) != len(members) or sorted(z.namelist()) != sorted(['manifest.json', *members]):
            raise ValueError('备份文件清单不完整或存在重复')
        for name, item in manifest['tables'].items():
            if name in EXCLUDED_TABLES:
                continue
            digest = hashlib.sha256()
            count = 0
            with z.open(item['member']) as src:
                while line := src.readline(16 * 1024 * 1024 + 1):
                    if len(line) > 16 * 1024 * 1024:
                        raise ValueError('单条记录超过限制')
                    digest.update(line)
                    row = json.loads(line, object_hook=decode)
                    if set(row) != set(manifest['schema'][name]):
                        raise ValueError('备份记录字段不完整')
                    count += 1
            if count != item['rows'] or digest.hexdigest() != item['sha256']:
                raise ValueError('备份校验失败，请重新上传全部分卷')
    # Only omit the obsolete archive after validating that its payload is empty.
    if ignore_empty_archive:
        del manifest['schema'][LEGACY_ARCHIVE_TABLE]
        del manifest['tables'][LEGACY_ARCHIVE_TABLE]
    # Legacy backups may include the phone library. Keep it outside business restores.
    for name in EXCLUDED_TABLES:
        manifest['schema'].pop(name, None)
        manifest['tables'].pop(name, None)
    return manifest

def restore_database(engine, path):
    manifest = inspect_backup(engine, path)
    with engine.connect() as conn, conn.begin():
        if engine.dialect.name == 'sqlite':
            conn.exec_driver_sql('BEGIN IMMEDIATE')
        else:
            conn.exec_driver_sql("SET LOCAL statement_timeout = '7200000ms'")
        meta = MetaData()
        meta.reflect(bind=conn)
        _check_restore_schema(meta, manifest['schema'])
        tables = [t for t in meta.sorted_tables if t.name not in EXCLUDED_TABLES]
        quote = conn.dialect.identifier_preparer.quote
        if engine.dialect.name == 'postgresql':
            conn.exec_driver_sql("SET LOCAL lock_timeout = '30s'")
            conn.exec_driver_sql('LOCK TABLE ' + ', '.join(quote(t.name) for t in tables) + ' IN ACCESS EXCLUSIVE MODE')
        for table in reversed(tables):
            conn.execute(table.delete())
        with zipfile.ZipFile(path) as z:
            for table in tables:
                batch = []
                with z.open(manifest['tables'][table.name]['member']) as src:
                    for line in src:
                        batch.append(json.loads(line, object_hook=decode))
                        if len(batch) >= 2000:
                            conn.execute(table.insert(), batch)
                            batch.clear()
                if batch:
                    conn.execute(table.insert(), batch)
                if engine.dialect.name == 'postgresql':
                    for col in table.primary_key:
                        seq = conn.scalar(text('SELECT pg_get_serial_sequence(:tbl, :col)'), {'tbl': quote(table.name), 'col': col.name})
                        if seq:
                            maximum = conn.scalar(select(func.max(col))) or 0
                            qualified = '.'.join(quote(s.strip('"')) for s in seq.split('.'))
                            conn.exec_driver_sql(f'ALTER SEQUENCE {qualified} RESTART WITH {int(maximum) + 1}')
    return manifest

def split_archive(path, directory, token):
    path = Path(path)
    total = max(1, math.ceil(path.stat().st_size / PART_SIZE))
    with path.open('rb') as src:
        for index in range(1, total + 1):
            part = Path(directory) / f'daqing-{token}-{index:05d}-of-{total:05d}.dqpart'
            with part.open('wb') as dst:
                remaining = PART_SIZE
                while remaining and (chunk := src.read(min(1024 * 1024, remaining))):
                    dst.write(chunk)
                    remaining -= len(chunk)
            yield part
