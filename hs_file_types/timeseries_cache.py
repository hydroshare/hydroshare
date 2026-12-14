"""Server-side cache of time series aggregation SQLite files, indexed for windowed value reads."""
import hashlib
import json
import os
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone

import numpy as np
from django.conf import settings

INDEX_NAME = 'ix_tsrv_result_time'
DB_NAME = 'data.sqlite'
SERIES_NAME = 'series.json'
READY_NAME = 'ready'
MAX_OFFSET = timedelta(hours=14)
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class SeriesNotFound(Exception):
    pass


def cache_key(resource_id, storage_path, checksum):
    return hashlib.sha1(f'{resource_id}|{storage_path}|{checksum}'.encode()).hexdigest()


def cache_dir(key):
    return os.path.join(settings.TIMESERIES_CACHE_DIR, key)


def _db_path(key):
    return os.path.join(cache_dir(key), DB_NAME)


def is_ready(key):
    return os.path.exists(os.path.join(cache_dir(key), READY_NAME))


def _parse_local(text):
    return datetime.fromisoformat(text.strip().replace('T', ' ')).replace(tzinfo=timezone.utc)


def to_utc_ms(local_text, offset_hours):
    moment = _parse_local(local_text) - timedelta(hours=offset_hours or 0)
    return int((moment - EPOCH) // timedelta(milliseconds=1))


# UTC epoch milliseconds from local text plus offset hours, computed by SQLite.
UTC_MS_SQL = ('CAST(ROUND((julianday(ValueDateTime) - 2440587.5) * 86400000) AS INTEGER)'
              ' - CAST(ROUND(COALESCE(ValueDateTimeUTCOffset, 0) * 3600000) AS INTEGER)')


def _connect_ro(path):
    return sqlite3.connect(f'file:{path}?mode=ro', uri=True)


def install(src_sqlite, key, on_stage, on_tick=None):
    """Move a downloaded SQLite file into the cache, index it and record series extents."""
    target_dir = cache_dir(key)
    os.makedirs(target_dir, exist_ok=True)
    db = _db_path(key)
    shutil.move(src_sqlite, db)

    con = sqlite3.connect(db)
    if on_tick:
        def tick():
            on_tick()
            return 0
        con.set_progress_handler(tick, 100000)
    try:
        (value_count,) = con.execute('SELECT COUNT(*) FROM TimeSeriesResultValues').fetchone()
        on_stage('indexing', value_count=value_count)
        con.execute(f'CREATE INDEX IF NOT EXISTS {INDEX_NAME} ON TimeSeriesResultValues(ResultID, ValueDateTime)')
        con.commit()

        on_stage('reading')
        series = []
        rows = con.execute('SELECT ResultID, ResultUUID FROM Results').fetchall()
        for result_id, uuid in rows:
            first = con.execute(
                'SELECT ValueDateTime, ValueDateTimeUTCOffset FROM TimeSeriesResultValues '
                'WHERE ResultID = ? ORDER BY ValueDateTime LIMIT 1', (result_id,)).fetchone()
            last = con.execute(
                'SELECT ValueDateTime, ValueDateTimeUTCOffset FROM TimeSeriesResultValues '
                'WHERE ResultID = ? ORDER BY ValueDateTime DESC LIMIT 1', (result_id,)).fetchone()
            (count,) = con.execute(
                'SELECT COUNT(*) FROM TimeSeriesResultValues WHERE ResultID = ?', (result_id,)).fetchone()
            head = con.execute(
                'SELECT ValueDateTime, ValueDateTimeUTCOffset FROM TimeSeriesResultValues '
                'WHERE ResultID = ? ORDER BY ValueDateTime LIMIT 1001', (result_id,)).fetchall()
            steps = np.diff([to_utc_ms(t, o) for t, o in head])
            steps = steps[steps > 0]
            series.append({
                'series_id': uuid,
                'begin': to_utc_ms(*first) if first else None,
                'end': to_utc_ms(*last) if last else None,
                'count': count,
                'spacing_ms': int(np.median(steps)) if len(steps) else None,
            })
    finally:
        con.close()

    with open(os.path.join(target_dir, SERIES_NAME), 'w') as f:
        json.dump(series, f)
    open(os.path.join(target_dir, READY_NAME), 'w').close()


def read_series(key):
    if not is_ready(key):
        return None
    _touch(key)
    with open(os.path.join(cache_dir(key), SERIES_NAME)) as f:
        return json.load(f)


def _touch(key):
    os.utime(os.path.join(cache_dir(key), READY_NAME))


def _bound_text(ms, sample):
    moment = EPOCH + timedelta(milliseconds=ms)
    sep = 'T' if 'T' in sample else ' '
    return moment.strftime(f'%Y-%m-%d{sep}%H:%M:%S')


def query_values(key, series_id, begin_ms, end_ms):
    """Values of one series in [begin_ms, end_ms] as (utc ms, value) float64 arrays; no-data as NaN."""
    con = _connect_ro(_db_path(key))
    try:
        row = con.execute(
            'SELECT r.ResultID, v.NoDataValue FROM Results r LEFT JOIN Variables v ON v.VariableID = r.VariableID '
            'WHERE r.ResultUUID = ?', (series_id,)).fetchone()
        if row is None:
            raise SeriesNotFound(series_id)
        result_id, no_data = row

        sql = ('SELECT ' + UTC_MS_SQL + ', DataValue FROM TimeSeriesResultValues '
               'WHERE ResultID = ?')
        params = [result_id]
        if begin_ms is not None or end_ms is not None:
            sample = con.execute(
                'SELECT ValueDateTime FROM TimeSeriesResultValues WHERE ResultID = ? LIMIT 1',
                (result_id,)).fetchone()
            sample = sample[0] if sample else ' '
            pad = MAX_OFFSET // timedelta(milliseconds=1)
            if begin_ms is not None:
                sql += ' AND ValueDateTime >= ?'
                params.append(_bound_text(begin_ms - pad, sample))
            if end_ms is not None:
                sql += ' AND ValueDateTime <= ?'
                params.append(_bound_text(end_ms + pad, sample) + '￿')
        sql += ' ORDER BY ValueDateTime'
        rows = con.execute(sql, params).fetchall()
    finally:
        con.close()
    _touch(key)

    table = np.array(rows, dtype=np.float64).reshape(-1, 2)
    times, values = table[:, 0].copy(), table[:, 1].copy()
    if no_data is not None:
        values[values == no_data] = np.nan

    keep = np.ones(len(times), dtype=bool)
    if begin_ms is not None:
        keep &= times >= begin_ms
    if end_ms is not None:
        keep &= times <= end_ms
    times, values = times[keep], values[keep]
    order = np.argsort(times, kind='stable')
    return times[order], values[order]


def entry_size(key):
    total = 0
    for root, _, files in os.walk(cache_dir(key)):
        for name in files:
            total += os.path.getsize(os.path.join(root, name))
    return total


def evict(max_bytes, keep=None):
    """Remove least recently used ready entries until the cache fits in max_bytes."""
    root = settings.TIMESERIES_CACHE_DIR
    if not os.path.isdir(root):
        return
    entries = []
    for key in os.listdir(root):
        ready = os.path.join(root, key, READY_NAME)
        if os.path.exists(ready):
            entries.append((os.path.getmtime(ready), key, entry_size(key)))
    total = sum(size for _, _, size in entries)
    for _, key, size in sorted(entries):
        if total <= max_bytes:
            break
        if key == keep:
            continue
        shutil.rmtree(cache_dir(key), ignore_errors=True)
        total -= size
