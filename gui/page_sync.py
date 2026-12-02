"""两个按偏移分页的 QQ 空间接口共用的归档与续传逻辑。"""
import hashlib
import json
import os
import tempfile
import time


class AccessStopped(Exception):
    """接口拒绝访问，应结束本轮请求。"""


def read_archive(path):
    try:
        with path.open(encoding='utf-8') as stream:
            archive = json.load(stream)
    except FileNotFoundError:
        return {}
    if not isinstance(archive, dict):
        raise ValueError('归档格式错误，已保留原文件')
    return archive


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False)
    temporary = stream.name
    try:
        with stream:
            json.dump(value, stream, ensure_ascii=False, separators=(',', ':'))
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def fingerprint(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def moment_key(item):
    if item.get('tid'):
        return ('tid', str(item.get('uin') or ''), str(item['tid']))
    # 没有可靠帖子 ID 时，保留不同原始记录。
    return ('raw', fingerprint(item))


def combine_comments(older, newer):
    records = {}
    for comment in [*older, *newer]:
        if not isinstance(comment, dict):
            continue
        key = (str(comment.get('uin') or ''), str(comment.get('tid') or
               fingerprint([comment.get(k) for k in ('createTime2', 'create_time', 'name', 'content')])))
        previous = records.get(key, {})
        record = {**previous, **comment}
        if previous.get('replylist') and previous.get('replylist') != comment.get('replylist'):
            record['replylist'] = combine_comments(previous['replylist'], comment.get('replylist') or [])
        records[key] = record
    return list(records.values())


def merge_moment(older, newer):
    record = {**older, **newer}
    for field in ('pic', 'video'):
        if older.get(field) and not newer.get(field):
            record[field] = older[field]
    if older.get('commentlist') and older.get('commentlist') != newer.get('commentlist'):
        record['commentlist'] = combine_comments(older['commentlist'], newer.get('commentlist') or [])
    return record


class Records:
    def __init__(self, rows, identity, merge=None, preserve_copies=None):
        self.identity = identity
        self.merge = merge
        self.rows = list(rows)
        self.indices = {}
        for index, row in enumerate(self.rows):
            self.indices.setdefault(identity(row), []).append(index)
        self.preserve_copies = preserve_copies
        self.seen = {}
        self.added = self.updated = 0

    def ingest(self, batch):
        keys = []
        for row in batch:
            key = self.identity(row)
            keys.append(fingerprint(key))
            copy = 0
            if self.preserve_copies and self.preserve_copies(row):
                copy = self.seen.get(key, 0)
                self.seen[key] = copy + 1
            indices = self.indices.setdefault(key, [])
            if copy >= len(indices):
                indices.append(len(self.rows))
                self.rows.append(row)
                self.added += 1
            elif self.merge:
                index = indices[copy]
                previous = self.rows[index]
                updated = self.merge(previous, row)
                if previous != updated:
                    self.rows[index] = updated
                    self.updated += 1
        return keys


def sync_pages(meta, get_total, page_size, fetch_page, persist, report, notify, interval):
    """已核实的首页用于校验偏移。中断、漏页或首页无法对齐时保守地重新核实。"""
    old_total = meta.get('count')
    old_head = meta.get('head') or []
    versioned = meta.get('version') == 1
    try:
        total = get_total()
        if isinstance(total, bool) or not isinstance(total, int) or total < 0:
            raise ValueError('总数无效')
    except (ValueError, TypeError, OSError, RuntimeError, AccessStopped) as exc:
        error = '接口拒绝访问，已保留上次归档' if isinstance(exc, AccessStopped) else '无法确认总数，已保留上次归档'
        pending = meta.get('pending') or []
        report.update(total=None, complete=False, pending_pages=len(pending),
                      error=error)
        persist(dict(meta, count=old_total, total=old_total, completed=False, pending=pending,
                     total_known=False, updated_at=time.time()))
        notify(report['error'], 0)
        return old_total if isinstance(old_total, int) and old_total >= 0 else 0

    offsets = range(0, total, page_size)
    pending = set(offsets)
    complete_before = versioned and meta.get('completed')
    can_align = complete_before and bool(old_head) and old_total is not None and total >= old_total
    delta = total - old_total if can_align else 0
    # 只需保留旧首页应出现位置的一页内容，即使新增数千条也不累积所有页。
    alignment = []
    head = []
    last_error = ''

    def save():
        state = dict(version=1, count=total, total=total, total_known=True, completed=not pending,
                     pending=sorted(pending), head=head, updated_at=time.time())
        report.update(total=total, complete=not pending, pending_pages=len(pending), error=last_error)
        persist(state)

    if not offsets:
        save()
    for offset in offsets:
        if offset not in pending:
            continue
        expected = min(page_size, total - offset)
        stop = False
        try:
            keys = fetch_page(offset, expected)
            if len(keys) != expected:
                raise ValueError('返回的条数与该页应有条数不符')
            pending.remove(offset)
            if offset == 0:
                head = keys
                if (versioned and not complete_before and old_total == total and
                        head == old_head and isinstance(meta.get('pending'), list)):
                    pending.intersection_update(meta['pending'])
            if can_align:
                left, right = max(offset, delta), min(offset + len(keys), delta + len(old_head))
                if left < right:
                    alignment.extend(keys[left-offset:right-offset])
                if offset + len(keys) >= delta + len(old_head):
                    if alignment == old_head:
                        pending.difference_update(range(offset + page_size, total, page_size))
                    can_align = False
            status = '已核实'
        except (ValueError, TypeError, KeyError, OSError, RuntimeError, AccessStopped) as exc:
            can_align = False
            stop = isinstance(exc, AccessStopped)
            status = '访问受限，已暂停' if stop else '未取全，已记入补抓'
            last_error = f'第 {offset // page_size + 1} 页{status}'
        save()
        notify(f'第 {offset // page_size + 1}/{len(offsets)} 页{status}，待核实 {len(pending)} 页',
               (len(offsets) - len(pending)) / len(offsets))
        if stop or not pending:
            break
        time.sleep(interval)
    return total
