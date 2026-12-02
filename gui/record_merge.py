"""Combine archive rows only when their origin or their full media evidence agrees."""
import ast
import hashlib
import json
import os
import re
from collections import Counter, defaultdict, deque
from copy import deepcopy
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from openpyxl import load_workbook

from gui.archive_media import links, uin, web_url


def _value(value):
    if isinstance(value, str) and value.lstrip().startswith(('[', '{')):
        try:
            return json.loads(value)
        except ValueError:
            try:
                return ast.literal_eval(value)
            except (ValueError, SyntaxError, RecursionError):
                pass
    return value


def _list(value):
    value = _value(value)
    return list(value) if isinstance(value, (tuple, list)) else [value] if value else []


def _count(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _images(groups):
    result = []
    for group in groups:
        urls = [u for u in _list(group) if isinstance(u, str) and u]
        if not urls:
            continue
        matches = [i for i, old in enumerate(result) if set(old).intersection(urls)]
        if matches:
            first, *others = matches
            variants = [u for i in matches for u in result[i]] + urls
            result[first] = list(dict.fromkeys(variants))
            for i in reversed(others):
                result.pop(i)
        else:
            result.append(list(dict.fromkeys(urls)))
    return result


def normal_row(original):
    row = deepcopy(list(original))
    row.extend([''] * (8 - len(row)))
    row[0], row[1] = str(row[0] or ''), str(row[1] or '')
    row[3], row[4], row[5], row[6] = _list(row[3]), _count(row[4]), str(row[5] or ''), _list(row[6])
    meta = _value(row[7])
    meta = {'images': meta} if isinstance(meta, list) else meta if isinstance(meta, dict) else {}
    groups = _list(meta.get('images'))
    for url in links(row[2]):
        # Exported Excel uses pic/... in this column when the original URL is in metadata.
        if web_url(url) or not meta.get('images'):
            groups.append([url])
    meta['images'] = _images(groups)
    row[2] = ','.join(g[0] for g in meta['images'])
    row[7] = meta
    return row


def _id(value):
    return str(value) if isinstance(value, (int, str)) and value and str(value).strip() else ''


def _identities(row):
    meta = row[7]
    owner = uin(meta.get('author'))
    if not owner:
        return []
    keys = []
    tid = _id(meta.get('tid'))
    if tid and row[5] != '留言板':
        keys.append(('post', owner, tid))
    for name in ('feed_cell', 'feed_key'):
        if _id(meta.get(name)):
            keys.append((name, owner, str(meta.get('feed_kind') or ''), str(meta[name])))
    return keys


def _evidence(row):
    owner = uin(row[7].get('author'))
    if owner and row[0].strip() and row[1].strip():
        images = [web_url(g[0]) for g in row[7]['images']]
        videos = [web_url(v.get('url')) for v in row[7].get('videos') or [] if isinstance(v, dict)]
        urls = tuple(sorted(set(filter(None, images + videos))))
        if urls:
            return (owner, row[0], row[1], urls, row[5] == '留言板')
    return None


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def _signature(row):
    meta = {k: v for k, v in row[7].items() if k not in ('channels', 'history_signatures', 'legacy_refs') and v}
    return _json([*row[:7], meta])


def _history_signature(row):
    meta = {k: v for k, v in row[7].items() if k not in ('author', 'tid') and v}
    serialized = _signature([*row[:7], meta])
    return hashlib.sha256(serialized.encode('utf-8')).hexdigest()


def _legacy_ref(date, caption, source, pictures):
    # Old Excel had no author/TID column. Match only a unique reproduction
    # of the old channel's immutable exported fields from its raw QQ response.
    fields = [date, caption, source, list(dict.fromkeys(pictures))]
    return hashlib.sha256(_json(fields).encode('utf-8')).hexdigest()


def legacy_visible_ref(item, key):
    pictures = []
    for pic in item.get('pic') or []:
        if isinstance(pic, dict):
            url = pic.get('url') or pic.get('url1') or pic.get('url2')
            if isinstance(url, str) and url:
                pictures.append(url)
    for video in item.get('video') or []:
        if isinstance(video, dict):
            url = video.get('url1') or video.get('pic')
            if isinstance(url, str) and url:
                pictures.append(url)
    return _legacy_ref(key[0], key[1], '', pictures)


def _comment_key(entry):
    if isinstance(entry, list) and len(entry) >= 4 and entry[0] and uin(entry[3]):
        date = str(entry[0]).strip().replace('年', '-').replace('月', '-').replace('日', '')
        reply = str(entry[2]).partition(' 回复 ')[2]
        return _json([date, entry[1], uin(entry[3]), reply, *entry[4:]])
    return _json(entry)


def _union(first, second, identity=_json):
    """Multiset union retains repeated comments within either observation."""
    available = Counter(map(identity, first))
    result = list(first)
    for entry in second:
        key = identity(entry)
        if available[key]:
            available[key] -= 1
        else:
            result.append(entry)
    return result


def _video_keys(video):
    keys = set()
    for field in ('url', 'page'):
        url = web_url(video.get(field))
        if url and not (field == 'page' and re.fullmatch(r'/\d+/mood/[^/]+/?', urlsplit(url).path)):
            keys.add(url)
    return keys


def _merge_videos(first, second):
    result = deepcopy(first)
    for video in second:
        if not isinstance(video, dict) or video in result:
            continue
        keys = _video_keys(video)
        matches = [v for v in result if isinstance(v, dict) and keys.intersection(_video_keys(v))
                   and not (v.get('url') and video.get('url') and v['url'] != video['url'])]
        if len(matches) == 1:
            target = matches[0]
            for k, v in video.items():
                if not target.get(k):
                    target[k] = v
            if target.get('url'):
                target['missing'] = False
        else:
            result.append(deepcopy(video))
    return result


_PRIORITY = {'visible': 3, 'feeds': 2, 'history': 1}


def join_rows(old, new):
    """Prefer visible posts for their own body/date. Equal-ranked newer snapshots win."""
    def priority(row):
        rank = max((_PRIORITY.get(c, 0) for c in row[7].get('channels', [])), default=0)
        return rank, not row[7].get('feed_snapshot', False)

    first, second = (new, old) if priority(new) >= priority(old) else (old, new)
    meta = {**second[7], **{k: v for k, v in first[7].items() if v}}
    if not first[7].get('feed_snapshot'):
        meta.pop('feed_snapshot', None)
    meta['channels'] = sorted(set(old[7].get('channels', []) + new[7].get('channels', [])))
    signatures = set(old[7].get('history_signatures', [])) | set(new[7].get('history_signatures', []))
    if signatures:
        meta['history_signatures'] = sorted(signatures)
    refs = set(old[7].get('legacy_refs', [])) | set(new[7].get('legacy_refs', []))
    if refs:
        meta['legacy_refs'] = sorted(refs)
    meta['images'] = _images(first[7]['images'] + second[7]['images'])
    videos = _merge_videos(first[7].get('videos') or [], second[7].get('videos') or [])
    if videos:
        meta['videos'] = videos
    liked = {**(second[7].get('liked_by') or {}), **(first[7].get('liked_by') or {})}
    names = _union(first[6], second[6])
    if liked:
        meta['liked_by'] = liked
        names = _union(list(liked.values()), names)
    # Older observations supplement the chosen snapshot without inventing attachments.
    return [first[0] or second[0], first[1] or second[1],
            ','.join(g[0] for g in meta['images']), _union(first[3], second[3], _comment_key),
            max(old[4], new[4], len(names)), first[5] or second[5], names, meta]


def _compatible(left, right):
    owners = [uin(r[7].get('author')) for r in (left, right)]
    if all(owners) and owners[0] != owners[1]:
        return False
    left_ids, right_ids = _identities(left), _identities(right)
    for kind in ('post', 'feed_cell', 'feed_key'):
        a = next((key for key in left_ids if key[0] == kind), None)
        b = next((key for key in right_ids if key[0] == kind), None)
        if a and b:
            return a == b
    return True


def _combine(base, incoming, replay=False):
    """Append a channel, or align a later archive snapshot one occurrence at a time."""
    ids = defaultdict(set)
    evidence = defaultdict(list)
    signatures = defaultdict(deque)
    legacy_history = defaultdict(deque)
    for i, row in enumerate(base):
        for key in _identities(row):
            ids[key].add(i)
        weak = _evidence(row)
        if weak:
            evidence[weak].append(i)
        if replay:
            for channel in row[7].get('channels') or ['']:
                signatures[(channel, _signature(row))].append(i)
            sigs = row[7].get('history_signatures') or []
            if not row[7].get('channels'):
                sigs = [_history_signature(row)]
            for sig in sigs:
                legacy_history[sig].append(i)
    chances = Counter(_evidence(row) for row in incoming)
    used = set()
    for row in incoming:
        keys = _identities(row)
        candidates = set().union(*(ids[k] for k in keys))
        matches = [i for i in candidates if _compatible(base[i], row)]
        idx = matches[0] if len(matches) == 1 else None
        if idx is None and not candidates:
            weak = _evidence(row)
            if weak and chances[weak] == 1 and len(evidence[weak]) == 1:
                i = evidence[weak][0]
                if i not in used and _compatible(base[i], row):
                    idx = i
            if idx is None and replay:
                signature = _signature(row)
                for channel in [*row[7].get('channels', []), '']:
                    queue = signatures[channel, signature]
                    while queue and queue[0] in used:
                        queue.popleft()
                    if queue:
                        idx = queue.popleft()
                        break
                if idx is None:
                    for sig in row[7].get('history_signatures') or []:
                        queue = legacy_history[sig]
                        while queue and queue[0] in used:
                            queue.popleft()
                        if queue and _compatible(base[queue[0]], row):
                            idx = queue.popleft()
                            break
        if idx is None:
            idx = len(base)
            base.append(row)
        else:
            base[idx] = join_rows(base[idx], row)
        used.add(idx)
        for key in _identities(base[idx]):
            ids[key].add(idx)
    return base


def merge_channels(**channels):
    rows = []
    for channel, records in channels.items():
        incoming = []
        for record in records or []:
            row = normal_row(record)
            row[7]['channels'] = [channel]
            if channel == 'history':
                row[7]['history_signatures'] = [_history_signature(row)]
            incoming.append(row)
        _combine(rows, incoming)
    return rows


def feed_row(item, account):
    """Recover an event's original post while keeping its actor separate from the author."""
    event = item['is_like_event'] or item['is_comment_event']
    actor, original = uin(item['uin']), uin(item['fwd_uin'])
    guestbook = item['is_guestbook']
    snapshot = bool(event and item['has_original'] and not guestbook)
    author = original if snapshot else actor
    nickname = (item['fwd_name'] or original) if snapshot else (item['nickname'] or actor)
    content = item['fwd_content'] if snapshot else item['content']
    if guestbook:
        content = item['event_summary'] or content
    caption = nickname or 'QQ用户'
    if content:
        caption += (' 留言：' if guestbook else ' ：') + content
    if item['source_name'] and not event:
        caption += '\n来自：' + item['source_name']
    if item['video_url']:
        caption += '\n[视频] ' + item['video_url']
    source = '留言板' if guestbook else '动态流'
    if snapshot:
        source = '自己' if author and author == account else '他人'
    meta = {'author': author, 'images': item['pics_all'],
            'videos': [item['video_media']] if item['video_media'] else []}
    if snapshot:
        meta['feed_snapshot'] = True
    if guestbook or (event and not snapshot):
        # Several guestbook entries may point to the same board/cell.
        meta['feed_kind'] = ('guestbook:' if guestbook else 'event:') + str(item['subid'])
        meta['feed_key'] = item['feedkey']
    else:
        meta['feed_kind'] = str(item['appid'])
        if not event:
            meta['feed_key'] = item['feedkey']
        if snapshot or not original or original == actor:
            meta['feed_cell'] = item['cell_id']
            # The mood application stores its original post id in cell_id. Other
            # apps reuse this field for unrelated objects (albums, boards, etc.).
            meta['tid'] = item['tid'] or (item['cell_id'] if item['appid'] == 311 else '')
        elif item['fwd_name'] or item['fwd_content']:
            meta['repost_name'], meta['repost'] = item['fwd_name'], item['fwd_content']
            if item['fwd_name']:
                caption += '\n转发自：' + item['fwd_name']
    comments = list(item['comments'])
    names = []
    if snapshot and item['is_comment_event']:
        comments = _union(comments, [[item['event_date'], item['content'], item['nickname'] or 'QQ用户', actor]])
    if snapshot and item['is_like_event']:
        names = [item['nickname'] or actor or 'QQ用户']
        if actor:
            meta['liked_by'] = {actor: names[0]}
    date = item['original_date'] if snapshot else item['event_date']
    if snapshot:
        old_body = item['fwd_content'].strip().removeprefix('：').strip()
        old_name = account if source == '自己' else (item['fwd_name'] or original or 'QQ用户')
        old_caption = old_name + (' ：' + old_body if old_body else '')
    else:
        old_name = item['nickname'] or 'QQ用户'
        old_caption = old_name + (' ：' + content if content else '')
        if item['source_name']:
            old_caption += '\n来自：' + item['source_name']
    if item['legacy_video']:
        old_caption += '\n[视频] ' + item['legacy_video']
    if not snapshot and item['fwd_name']:
        old_caption += '\n转发自：' + item['fwd_name']
    meta['legacy_refs'] = [_legacy_ref(date, old_caption, source, item['legacy_pics'])]
    return [date, caption, ','.join(item['pics']),
            comments, max(item['like_count'], len(names)), source, names, meta]


def merge_archive(previous, current):
    previous = [normal_row(r) for r in previous]
    old_size = len(previous)
    recovered_keys = set()
    # Restore missing identities for old Excel editions from the exact raw
    # formats that produced them. A single post may have two old rows, one for
    # each channel. Consolidate only after each row maps uniquely in both directions.
    old_refs = defaultdict(list)
    for row in previous:
        if not row[7].get('channels') and not _identities(row):
            old_refs[_legacy_ref(row[0], row[1], row[5], links(row[2]))].append(row)
    if old_refs:
        new_refs = defaultdict(list)
        for row in current:
            for ref in row[7].get('legacy_refs', []):
                if ref in old_refs:
                    new_refs[ref].append(row)
        for ref, new_rows in new_refs.items():
            if len(old_refs[ref]) != 1 or len(new_rows) != 1:
                continue
            old, new = old_refs[ref][0], new_rows[0]
            if _identities(new) and _compatible(old, new):
                for field in ('author', 'tid', 'feed_key', 'feed_kind', 'feed_cell'):
                    if new[7].get(field):
                        old[7][field] = new[7][field]
                recovered_keys.update(_identities(old))
        previous = _combine([], previous)
    before = [_signature(r) for r in previous]
    rows = _combine(previous, current, replay=True)
    updated = sum(sig != _signature(rows[i]) or bool(recovered_keys.intersection(_identities(rows[i])))
                  for i, sig in enumerate(before))
    changes = {'added': len(rows) - len(before), 'updated': updated, 'total': len(rows)}
    if old_size > len(before):
        changes['merged_duplicates'] = old_size - len(before)
    return rows, changes


def read_archive(directory, account):
    directory = Path(directory)
    store = directory / 'records.json'
    if store.exists():
        with store.open(encoding='utf-8') as file:
            payload = json.load(file)
        if not isinstance(payload, dict) or payload.get('version') != 1 or not isinstance(payload.get('records'), list):
            raise ValueError('归档数据版本或格式异常')
        if any(not isinstance(row, list) or len(row) < 8 or not isinstance(row[7], dict)
               for row in payload['records']):
            raise ValueError('归档内的记录格式异常')
        return payload['records']
    legacy = directory / f'{account}_全部列表.xlsx'
    if not legacy.exists():
        return []
    book = load_workbook(legacy, read_only=True, data_only=True)
    try:
        rows = book.active.values
        headers = next(rows, ())
        columns = ('时间', '内容', '图片链接', '评论', '点赞数', '来源', '点赞者', '媒体信息')
        if not set(columns[:2]).issubset(headers):
            raise ValueError('旧版全部列表缺少时间或内容列')
        positions = [headers.index(name) if name in headers else None for name in columns]
        return [[r[i] if i is not None and i < len(r) else '' for i in positions]
                for r in rows if any(r)]
    finally:
        book.close()


def merge_friend_archive(path, friends):
    friends_by_id = {}
    path = Path(path)
    if path.is_file():
        book = load_workbook(path, read_only=True, data_only=True)
        try:
            rows = book.active.values
            next(rows, None)
            for row in rows:
                if len(row) >= 3 and any(row):
                    friends_by_id[uin(row[1]) or tuple(row)] = list(row[:3])
        finally:
            book.close()
    for row in friends:
        key = uin(row[1]) or tuple(row)
        old = friends_by_id.get(key, ['', '', ''])
        friends_by_id[key] = [value or prior for value, prior in zip(row[:3], old)]
    return list(friends_by_id.values())


def write_archive(directory, records):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with NamedTemporaryFile('w', encoding='utf-8', dir=directory, delete=False) as file:
            name = file.name
            json.dump({'version': 1, 'records': records}, file, ensure_ascii=False)
        os.replace(name, directory / 'records.json')
    finally:
        if name:
            Path(name).unlink(missing_ok=True)
