"""Resolve archived QQ media from exact record identities and trusted local copies."""
import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zipfile import BadZipFile

from openpyxl import load_workbook

from util import ConfigUtil as Config
from util.ToolsUtil import format_timestamp


def web_url(value):
    if not isinstance(value, str):
        return ''
    url = value.strip()
    if url.startswith('//'):
        url = 'https:' + url
    url = re.sub(r'^https?://(?=https?://)', '', url, flags=re.I)
    try:
        p = urlsplit(url)
        if p.scheme in ('http', 'https') and p.hostname and not p.username and not p.password:
            return url
    except ValueError:
        pass
    return ''


def links(value):
    return [s.strip() for s in re.split(r',\s*(?=(?:https?:)?//|pic[/\\])', str(value or '')) if s.strip()]


def uin(value):
    number = str(value or '').strip().removeprefix('o').lstrip('0')
    return number if re.fullmatch(r'[1-9][0-9]{3,15}', number) else ''


def local_photo(value, base):
    parts = str(value).replace('\\', '/').split('/')
    if len(parts) == 2 and parts[0] == 'pic' and parts[1] not in ('', '.', '..') and ':' not in parts[1]:
        return Path(base) / 'pic' / parts[1]
    return None


def image_extension(data):
    if data.startswith(b'\xff\xd8\xff'):
        return '.jpg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return '.png'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return '.gif'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return '.webp'
    if data.startswith(b'BM'):
        return '.bmp'
    if data[4:8] == b'ftyp' and data[8:12] in (b'avif', b'avis'):
        return '.avif'
    if data[4:8] == b'ftyp' and data[8:12] in (b'mif1', b'heic', b'heix'):
        return '.heic'
    return ''


def missing_image(data, size=None):
    size = len(data) if size is None else size
    return (size, bytes(data[:10])) in {
        (2038, b'GIF89a\x54\x01\x40\x01'), (2687, b'GIF89a\x54\x01\x40\x01'),
        (1643, b'GIF87ac\x00c\x00'),
        (1547, b'GIF87ab\x00b\x00'),
    }


def is_missing_file(path):
    try:
        with open(path, 'rb') as f:
            return missing_image(f.read(10), Path(path).stat().st_size)
    except OSError:
        return True


def is_404_media(url):
    p = urlsplit(url)
    return (p.hostname == 'qzonestyle.gtimg.cn' and
            p.path.startswith('/qzone/app/video/res/404_'))


def video_metadata(node):
    direct = page = ''
    cover = web_url(node.get('pic_url')) or web_url(node.get('url1')) or web_url(node.get('pic'))
    for key in ('url', 'video', 'url3', 'h265url', 'url2'):
        url = web_url(node.get(key))
        if not url or is_404_media(url):
            continue
        p = urlsplit(url)
        path = p.path.lower()
        if path.endswith('.swf'):
            vid = parse_qs(p.query).get('vid', [''])[0]
            if p.hostname == 'imgcache.qq.com' and re.fullmatch(r'[a-zA-Z0-9]{11}', vid):
                page = f'https://v.qq.com/x/page/{vid}.html'
        elif path.endswith(('.mp4', '.m3u8', '.webm', '.mov')):
            direct = direct or url
        elif key != 'h265url' and not path.endswith(('.png', '.jpg', '.webp', '.gif')):
            page = page or url
    return {'url': direct, 'page': page, 'cover': cover if cover and not is_404_media(cover) else '',
            'missing': any(is_404_media(web_url(node.get(k))) for k in ('url1', 'url3', 'url'))}


def visible_record(item):
    caption = item.get('content') or ''
    if not caption.strip():
        caption = ''.join(str(c.get('con') or (f"[em]{c['emotion']}[/em]" if c.get('emotion') else ''))
                          for c in item.get('conlist') or [] if isinstance(c, dict))
    nodes = [v for v in item.get('video') or [] if isinstance(v, dict)]
    old_links = [v.get('url') or v.get('video') for v in nodes]
    if any(old_links):
        caption += '\n[视频] ' + ' '.join(s for s in old_links if isinstance(s, str) and s)
    if item.get('source_name'):
        caption += '\n来自：' + str(item['source_name'])
    key = (format_timestamp(item.get('created_time', 0)), f"{item.get('name') or ''} ：{caption}")
    groups = []
    for pic in item.get('pic') or []:
        if not isinstance(pic, dict):
            continue
        if isinstance(pic.get('video_info'), dict):
            nodes.append(pic['video_info'])
        group = list(dict.fromkeys(url for k in ('url', 'url3', 'url2', 'url1', 'smallurl')
                                   if (url := web_url(pic.get(k))) and not is_404_media(url)))
        if group:
            groups.append(group)
    videos = []
    for node in nodes:
        video = video_metadata(node)
        if not video['page']:
            account = uin(item.get('uin'))
            tid = str(item.get('tid') or '')
            if account and re.fullmatch(r'[a-zA-Z0-9_-]{1,100}', tid):
                video['page'] = f'https://user.qzone.qq.com/{account}/mood/{tid}'
        if video not in videos:
            videos.append(video)
            if video['cover'] and not any(video['cover'] in g for g in groups):
                groups.append([video['cover']])
    repost = item.get('rt_con') or {}
    return key, {'author': uin(item.get('uin')), 'images': groups, 'videos': videos,
                 'repost': str(repost.get('content') or ''), 'repost_name': str(item.get('rt_uinname') or '')}


def sheet_rows(path):
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        rows = book.active.values
        fields = next(rows, ())
        return [dict(zip(fields, row)) for row in rows]
    finally:
        book.close()


def _key(row):
    return str(row[0]), str(row[1])


def cache_picture(url):
    name = hashlib.md5(url.encode('utf-8')).hexdigest()[:16] + '.jpg'
    return Path(Config.temp_path) / 'pics' / name


def photo_id(url):
    return hashlib.sha256(url.encode('utf-8')).hexdigest()


class ArchiveMedia:
    def __init__(self, account, directory, records):
        self.directory = Path(directory)
        self.stable_files = {p.stem: 'pic/' + p.name for p in (self.directory / 'pic').glob('*')
                             if re.fullmatch(r'[a-f0-9]{64}', p.stem)}
        self.raw = {}
        self.raw_by_id = {}
        self.local = {}
        self.authors = defaultdict(set)
        raw_path = Path(Config.fetch_path) / account / 'qzone_moments_all.json'
        try:
            raw = json.loads(raw_path.read_text(encoding='utf-8'))
            for item in raw.get('msglist') or []:
                try:
                    key, data = visible_record(item)
                except (ValueError, TypeError, AttributeError, OverflowError, OSError):
                    continue
                if item.get('tid') and data['author']:
                    post = (data['author'], str(item['tid']))
                    self.raw_by_id[post] = data
                self.raw[key] = data if key not in self.raw else None
        except (OSError, ValueError, TypeError, AttributeError):
            pass

        rows_by_key = {}
        for row in records:
            key = _key(row)
            values = links(row[2])
            if key in rows_by_key and rows_by_key[key] != values:
                values = None
            rows_by_key[key] = values

        # Older builds reused text and timestamps as filenames. Only associate
        # an old file when every reference identifies the same original URL.
        file_urls = defaultdict(set)
        for category in ('说说', '转发', '留言', '其他', '好友'):
            path = self.directory / f'{account}_{category}列表.xlsx'
            if not path.is_file():
                continue
            try:
                entries = sheet_rows(path)
            except (OSError, ValueError, BadZipFile):
                continue
            for record in entries:
                if category == '好友':
                    number = uin(record.get('QQ'))
                    if number:
                        self.authors[str(record.get('昵称') or '').strip()].add(number)
                    continue
                urls = rows_by_key.get((str(record.get('时间')), str(record.get('内容')))) or []
                archived = links(record.get('图片链接'))
                if len(urls) != len(archived):
                    for rel in archived:
                        if local_photo(rel, directory):
                            file_urls[rel].add(None)
                else:
                    for url, rel in zip(urls, archived):
                        if local_photo(rel, directory) and web_url(url):
                            file_urls[rel].add(url)
        for rel, urls in file_urls.items():
            if len(urls) == 1 and None not in urls:
                self.local[next(iter(urls))] = rel

    def for_row(self, row, *, cache_first=True):
        data = row[7] if len(row) > 7 else None
        if isinstance(data, str) and data.startswith('{'):
            try:
                data = json.loads(data)
            except ValueError:
                data = None
        if isinstance(data, list):
            data = {'images': data}
        data = data if isinstance(data, dict) else {}
        owner = uin(data.get('author'))
        if owner and data.get('tid'):
            raw = self.raw_by_id.get((owner, str(data['tid']))) or {}
        else:
            raw = self.raw.get(_key(row)) or {}
            if owner and raw.get('author') != owner:
                raw = {}
        data = {**raw, **{k: v for k, v in data.items() if v or k not in raw}}
        groups = data.get('images')
        if groups is None:
            groups = [[u] for u in links(row[2]) if not is_404_media(web_url(u))]
        resolved = []
        for group in groups:
            choices = []
            for url in group:
                original = web_url(url)
                local = self.local.get(original)
                if local:
                    choices.append(local)
                if original:
                    stable = self.stable_files.get(photo_id(original))
                    if stable:
                        choices.append(stable)
            if cache_first:
                for url in group:
                    remote = web_url(url)
                    if remote:
                        cached = cache_picture(remote)
                        if cached.is_file() and not is_missing_file(cached):
                            choices.append(remote)
            choices.extend(group)
            resolved.append(list(dict.fromkeys(choices)))
        data['images'] = resolved
        name = str(row[1]).partition('：')[0].strip()
        if not data.get('author') and len(self.authors.get(name, ())) == 1:
            data['author'] = next(iter(self.authors[name]))
        return data


def legacy_videos(content):
    videos, lines = [], []
    for line in str(content or '').splitlines():
        prefix, marker, tail = line.rpartition('[视频]')
        tokens = tail.split()
        if not marker or (tokens and not all(web_url(token) for token in tokens)):
            lines.append(line)
            continue
        if prefix.strip():
            lines.append(prefix.rstrip())
        videos.extend(video_metadata({'url': token}) for token in tokens or [''])
    return '\n'.join(lines).strip(), videos
