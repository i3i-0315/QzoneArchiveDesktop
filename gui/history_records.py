"""从历史消息卡片辨认原帖并升级旧归档中的同一条观察记录。"""
import re
from collections import defaultdict, deque
from urllib.parse import urlsplit

from gui.archive_media import uin
from gui.page_sync import fingerprint


_NESTED = re.compile(r'comment|reply|repost|retweet|forward|quote|quoted|original|source|(^|[\s_-])rt($|[\s_-])', re.I)
_INTERACTION = re.compile(r'(?:评论|回复|转发|转载|赞|点赞)了|(?:给|在)(?:你|我)的?留言板')
_OWN_LINK = re.compile(r'permalink|post-link|mood-link|timestamp|(?:^|[\s_-])time(?:$|[\s_-])', re.I)


def _permalink(value):
    try:
        url = urlsplit(str(value or ''))
        if (url.scheme not in ('', 'http', 'https') or url.netloc.lower() != 'user.qzone.qq.com'
                or re.search('comment|reply', url.query + url.fragment, re.I)):
            return None
        match = re.fullmatch(r'/(\d+)/mood/([A-Za-z0-9_-]{1,100})/?', url.path)
        if match and uin(match[1]):
            return uin(match[1]), match[2]
    except ValueError:
        pass
    return None


def post_identity(element, title):
    kind = ' '.join(str(element.get(attr) or '') for attr in ('data-type', 'data-kind', 'data-feed-type'))
    if (_NESTED.search(kind + ' ' + ' '.join(element.get('class', [])))
            or re.search(r'\b(like|praise|notification)\b', kind, re.I) or _INTERACTION.search(title)):
        return None
    candidates = set()
    for attribute in ('data-post-url', 'data-permalink', 'data-mood-url'):
        candidates.add(_permalink(element.get(attribute)))
    for attr in ('data-post-tid', 'data-mood-tid', 'data-tid'):
        tid = str(element.get(attr) or '')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', tid):
            continue
        authors = ['data-author-uin', 'data-author', 'data-post-uin', 'data-mood-uin', 'data-owner-uin']
        if attr != 'data-tid' or re.search(r'\b(mood|post|shuoshuo)\b', kind, re.I):
            authors.append('data-uin')
        for author_attr in authors:
            author = uin(element.get(author_attr))
            if author:
                candidates.add((author, tid))
    for anchor in element.find_all('a', href=True):
        link = _permalink(anchor['href'])
        if not link or re.search(r'原文|原帖|回复|评论|转发', anchor.get_text(strip=True)):
            continue
        own_link = 'bookmark' in (anchor.get('rel') or []) or anchor.parent is element
        for node in [anchor, *anchor.parents]:
            if node is element:
                if own_link:
                    candidates.add(link)
                break
            classes = ' '.join(node.get('class', []))
            role = classes + ' ' + str(node.get('data-role') or '') + ' ' + str(node.get('id') or '')
            if _NESTED.search(role) or node.name == 'blockquote' or 'txt-box-title' in classes:
                break
            if _OWN_LINK.search(role) or 'info-detail' in classes:
                own_link = True
    candidates.discard(None)
    return next(iter(candidates)) if len(candidates) == 1 else None


def _row_ids(row):
    media = row[7] if len(row) > 7 and isinstance(row[7], dict) else {}
    identity = (media['author'], media['tid']) if media.get('author') and media.get('tid') else None
    payload = {k: v for k, v in media.items() if k not in ('author', 'tid')}
    # 历史旧格式没有额外媒体时只存四列，有视频时存八列。
    legacy = [*row[:7], payload] if payload else row[:4]
    return identity, fingerprint(legacy)


class HistoryRecords:
    def __init__(self, rows):
        self.rows = list(rows)
        self.known = {}
        self.legacy = defaultdict(deque)
        self.added = self.updated = 0
        for index, row in enumerate(self.rows):
            key, shape = _row_ids(row)
            if key:
                self.known[key] = index
            else:
                self.legacy[shape].append(index)

    def ingest(self, batch):
        keys = []
        for row in batch:
            key, shape = _row_ids(row)
            keys.append(fingerprint(key or shape))
            index = self.known.get(key)
            if index is None and self.legacy[shape]:
                # 只从没有帖子身份的旧观察逐条升级，不会覆盖另一条已知 TID。
                index = self.legacy[shape].popleft()
            if index is None:
                index = len(self.rows)
                self.rows.append(row)
                self.added += 1
            elif key and self.rows[index] != row:
                self.rows[index] = row
                self.updated += 1
            if key:
                self.known[key] = index
        return keys
