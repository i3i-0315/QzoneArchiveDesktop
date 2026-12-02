"""Write a portable, static reader and its referenced media as one directory."""
import ast
import hashlib
import json
import re
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests
from PIL import Image, UnidentifiedImageError

from gui.archive_media import (ArchiveMedia, cache_picture, image_extension, is_404_media,
                               legacy_videos, local_photo, missing_image, uin, web_url)
from gui.record_merge import read_archive
from util import ConfigUtil as Config


class OfflineExportCancelled(Exception):
    pass


_CHUNK = 128 * 1024
_STATUS = {'saved': '已保存', 'missing': '缺失', 'cover_only': '仅有封面', 'unverified': '未验证'}


def _check(cancelled):
    if cancelled and cancelled():
        raise OfflineExportCancelled('已取消导出')


def _items(cell):
    if isinstance(cell, str):
        try:
            cell = json.loads(cell)
        except ValueError:
            try:
                cell = ast.literal_eval(cell)
            except (ValueError, SyntaxError):
                return []
    return cell if isinstance(cell, (tuple, list)) else []


def _local_file(value, base, kind):
    if kind == 'video':
        parts = str(value).replace('\\', '/').split('/')
        if len(parts) != 2 or parts[0] not in ('video', 'videos') or ':' in parts[1]:
            return None
        path = base.joinpath(*parts)
    else:
        path = local_photo(value, base)
    if path and path.resolve().is_relative_to(base) and path.is_file():
        return path
    return None


def _video_extension(path, header, size):
    if header.startswith(b'\x1a\x45\xdf\xa3') and b'webm' in header and size > 32:
        return '.webm'
    if header[4:8] != b'ftyp':
        return ''
    # Walk top-level ISO media boxes without loading the movie into memory.
    # A file cut off during a transfer must not be reported as a saved movie.
    boxes = set()
    with path.open('rb') as src:
        while src.tell() < size:
            start = src.tell()
            box = src.read(8)
            if len(box) != 8:
                return ''
            length, name = int.from_bytes(box[:4], 'big'), box[4:]
            if length == 1:
                length = int.from_bytes(src.read(8), 'big')
            elif length == 0:
                length = size - start
            if length < src.tell() - start or start + length > size:
                return ''
            if length > src.tell() - start:
                boxes.add(name)
            src.seek(start + length)
    if {b'moov', b'mdat'}.issubset(boxes):
        return '.mov' if header[8:12] == b'qt  ' else '.mp4'
    return ''


def _format(path, header, size, kind):
    if kind == 'video':
        return _video_extension(path, header, size), {}
    ext = image_extension(header)
    if not ext or missing_image(header, size):
        return '', {}
    try:
        with Image.open(path) as img:
            width, height = img.size
            img.verify()
    except (ValueError, SyntaxError, UnidentifiedImageError, OSError, Image.DecompressionBombError):
        return '', {}
    return ext, {'width': width, 'height': height}


class _Assets:
    def __init__(self, base, folder, session, download, cancelled):
        self.base = base
        self.folder = folder
        self.session = session
        self.download = download
        self.cancelled = cancelled
        self.files = {}
        self.seen = {}
        self.counts = Counter()

    def _save(self, chunks, kind):
        temp = self.folder / '.part'
        digest = hashlib.sha256()
        size = 0
        header = bytearray()
        try:
            with temp.open('wb') as output:
                for chunk in chunks:
                    _check(self.cancelled)
                    if not chunk:
                        continue
                    if len(header) < 128:
                        header.extend(chunk[:128 - len(header)])
                    output.write(chunk)
                    size += len(chunk)
                    digest.update(chunk)
            ext, dimensions = _format(temp, bytes(header), size, kind)
            if not ext:
                return {'status': 'missing', 'reason': '返回的文件损坏、为占位图或格式不受支持'}
            identifier = digest.hexdigest()
            filename = identifier + ext
            rel = 'media/' + filename
            if rel not in self.files:
                temp.rename(self.folder / filename)
                self.files[rel] = {'path': rel, 'bytes': size, 'sha256': identifier}
            return {'status': 'saved', 'path': rel, **dimensions}
        finally:
            temp.unlink(missing_ok=True)

    def _remote(self, url, kind):
        if is_404_media(url):
            return {'status': 'missing', 'reason': '来源标记此媒体已失效'}
        if kind == 'video' and urlsplit(url).path.lower().endswith('.m3u8'):
            return {'status': 'unverified', 'reason': '来源只提供分段播放列表'}
        if not self.download:
            return {'status': 'unverified', 'reason': '本次仅使用本地文件'}
        deadline = time.monotonic() + (600 if kind == 'video' else 90)

        def chunks(response):
            for chunk in response.iter_content(_CHUNK):
                if time.monotonic() > deadline:
                    raise requests.Timeout()
                yield chunk

        try:
            self.session.cookies.clear()
            with self.session.get(url, timeout=(4, 6), stream=True) as response:
                if response.status_code in (404, 410):
                    return {'status': 'missing', 'reason': f'来源返回 HTTP {response.status_code}'}
                if response.status_code != 200:
                    return {'status': 'unverified', 'reason': f'来源返回 HTTP {response.status_code}'}
                return self._save(chunks(response), kind)
        except requests.RequestException:
            return {'status': 'unverified', 'reason': '未能完成网络请求'}

    def get(self, kind, options, cache=None):
        sources = {}
        urls = list(dict.fromkeys(url for value in options if (url := web_url(value))))
        if kind == 'image' and urls:
            preferred = cache_picture(urls[0])
            if preferred.is_file():
                sources[preferred] = 'preferred'
        if cache and cache.is_file():
            sources.setdefault(cache, 'unknown')
        for value in options:
            if not web_url(value):
                path = _local_file(value, self.base, kind)
                if path:
                    # Older archives stored the chosen fallback under the hash
                    # of the preferred URL, so its actual variant is unknown.
                    sources.setdefault(path, 'unknown')
        for i, url in enumerate(urls):
            quality = 'fallback' if i else 'preferred'
            if kind == 'image':
                found = cache_picture(url)
                if found.is_file():
                    sources.setdefault(found, quality)
            sources.setdefault(url, quality)
        result = {'status': 'missing', 'reason': '未找到对应的本地文件或可下载地址'}
        for source, quality in sources.items():
            _check(self.cancelled)
            key = (kind, source)
            if key not in self.seen:
                if isinstance(source, Path):
                    try:
                        stream = source.open('rb')
                    except OSError:
                        value = {'status': 'unverified', 'reason': '本地文件无法读取'}
                    else:
                        with stream:
                            value = self._save(iter(lambda: stream.read(_CHUNK), b''), kind)
                else:
                    value = self._remote(source, kind)
                self.seen[key] = value
            candidate = self.seen[key]
            if candidate['status'] == 'saved':
                return {**candidate, 'variant': quality} if kind == 'image' else candidate.copy()
            if result['status'] != 'unverified':
                result = candidate
        return result.copy()

    def count(self, asset):
        self.counts[asset['status']] += 1
        return asset

    def avatar(self, number):
        number = uin(number)
        if not number:
            return None
        url = f'https://q.qlogo.cn/headimg_dl?dst_uin={number}&spec=640&img_type=jpg'
        cache = Path(Config.temp_path) / 'avatars' / f'{number}.jpg'
        return self.count(self.get('image', [url], cache))


def _source_page(value):
    url = web_url(value)
    if not url:
        return ''
    parsed = urlsplit(url)
    # Keep stable QQ page addresses only. Media access tokens and local paths
    # do not belong in a portable archive.
    if parsed.hostname not in ('user.qzone.qq.com', 'h5.qzone.qq.com', 'v.qq.com', 'mobile.qzone.qq.com'):
        return ''
    return urlunsplit(('https', parsed.hostname, parsed.path, '', ''))


def _record(row, index, assets):
    media = index.for_row(row, cache_first=False)
    name, separator, body = str(row[1] or '').partition('：')
    if not separator:
        body, name = name, ''
    body, old_videos = legacy_videos(body)
    videos = media.get('videos') or old_videos
    groups = media.get('images') or []
    covers = {v.get('cover') for v in videos if isinstance(v, dict) and v.get('cover')}
    record = {
        'time': str(row[0] or ''), 'author': name.strip(), 'avatar': assets.avatar(media.get('author')),
        'text': body.strip(), 'source': str(row[5] or ''),
        'repost': str(media.get('repost') or ''), 'repost_author': str(media.get('repost_name') or ''),
        'like_count': row[4] or 0, 'likers': [str(n) for n in _items(row[6])],
        'comments': [], 'images': [], 'videos': [],
    }
    cover_groups = {}
    for group in groups:
        matching = covers.intersection(group)
        if matching:
            for cover in matching:
                cover_groups[cover] = group
        else:
            record['images'].append(assets.count(assets.get('image', group)))
    for node in videos:
        if not isinstance(node, dict):
            continue
        cover_url = node.get('cover')
        cover = assets.get('image', cover_groups.get(cover_url, [cover_url])) if cover_url else None
        options = [node.get('local'), node.get('url')]
        clip = assets.get('video', options)
        page = _source_page(node.get('page'))
        if clip['status'] != 'saved':
            if node.get('missing') and not any(options):
                clip = {'status': 'missing', 'reason': '来源标记此视频已失效'}
            elif page and not any(options):
                clip = {'status': 'unverified', 'reason': '来源只提供在线播放页面'}
            if cover and cover['status'] == 'saved':
                clip['status'] = 'cover_only'
        clip['cover'] = cover
        clip['page'] = page
        record['videos'].append(assets.count(clip))
    for item in _items(row[3]):
        if isinstance(item, (tuple, list)) and len(item) >= 4:
            when, text, author, number = item[:4]
            record['comments'].append({'time': str(when or ''), 'text': str(text or ''),
                                       'author': str(author or ''), 'avatar': assets.avatar(number)})
    return record


def _text(value):
    return escape(str(value or ''), quote=True)


def _picture(asset, label, avatar=False):
    if not asset:
        return ''
    if asset['status'] != 'saved':
        return '' if avatar else f'<p class="note">{label} · {_text(asset["reason"])}</p>'
    style = 'avatar' if avatar else 'photo'
    image = f'<img loading="lazy" class="{style}" alt="{label}" src="{_text(asset["path"])}">'
    if not avatar and asset.get('width') and asset.get('height'):
        size = f'{asset["width"]} × {asset["height"]} 像素'
        if asset.get('variant') == 'fallback':
            size = '备选图（可能为缩略图） · ' + size
        image += f'<small>{size}</small>'
    return image


def _article(record):
    html = [f'<article><header>{_picture(record["avatar"], "头像", True)}<div>',
            f'<b>{_text(record["author"])}</b><div class="note">{_text(record["time"])}　',
            f'{_text(record["source"])}</div></div></header><p>{_text(record["text"])}</p>']
    if record['repost']:
        html.append(f'<blockquote>转发自 {_text(record["repost_author"])}<p>{_text(record["repost"])}</p></blockquote>')
    html.extend(_picture(photo, '图片') for photo in record['images'])
    for clip in record['videos']:
        cover = clip['cover']
        if clip['status'] == 'saved':
            poster = f' poster="{_text(cover["path"])}"' if cover and cover['status'] == 'saved' else ''
            html.append(f'<video controls preload="none"{poster} src="{_text(clip["path"])}"></video>')
            html.append(f'<a href="{_text(clip["path"])}" download>保存视频文件</a>')
        else:
            html.append(_picture(cover, '视频封面') if cover and cover['status'] == 'saved' else '')
            html.append(f'<p class="note">视频 · {_STATUS[clip["status"]]} · {_text(clip["reason"])}</p>')
        if clip['page']:
            html.append(f'<a href="{_text(clip["page"])}" target="_blank" rel="noopener noreferrer">联网查看原页</a>')
    if record['like_count'] or record['likers']:
        names = '、'.join(record['likers'])
        html.append(f'<p class="note">赞 {_text(record["like_count"])}　{_text(names)}</p>')
    for comment in record['comments']:
        html.append(f'<div class="comment">{_picture(comment["avatar"], "评论头像", True)}<div>'
                    f'<b>{_text(comment["author"])}</b>　<small>{_text(comment["time"])}</small>'
                    f'<p>{_text(comment["text"])}</p></div></div>')
    return ''.join(html) + '</article>'


_HEAD = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src 'self' file:; media-src 'self' file:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>QQ 空间离线备份</title><style>
*{box-sizing:border-box}body{margin:0 auto;padding:2rem 1rem;max-width:52rem;color:#252821;background:#f7f7f3;
font:16px/1.65 'Segoe UI','Microsoft YaHei',sans-serif}article{background:#fff;padding:1.4rem;margin:1rem 0;border:1px solid #d8dbd1;border-radius:.6rem}
header,.comment{display:flex;gap:.7rem;align-items:flex-start}.comment{padding-top:.7rem;border-top:1px solid #eee;margin-top:.7rem}
p{white-space:pre-wrap;overflow-wrap:anywhere;margin:.5rem 0}.note,small{font-size:.9rem;color:#555b50}
.avatar{width:2.4rem;height:2.4rem;object-fit:cover;border-radius:50%}.photo,video{display:block;max-width:100%;height:auto;margin:.65rem 0}
video{max-height:70vh;background:#161616}blockquote{margin:1rem 0;padding:.5rem 1rem;border-left:3px solid #a6ad9e}a{display:inline-block;margin-right:1rem}
</style></head><body>"""


def export_offline_archive(account, source_dir, destination, *, download=True, progress=None, cancelled=None):
    """Publish a new directory only after all records, manifests and media have been written."""
    account = str(account)
    if not re.fullmatch(r'o?[0-9]{4,16}', account):
        raise ValueError('账号格式无效')
    base = Path(source_dir).resolve()
    destination = Path(destination).absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f'目标已存在：{destination}')
    sheet = base / f'{account}_全部列表.xlsx'
    if progress:
        progress('正在读取归档记录…', 0)
    _check(cancelled)
    if not (base / 'records.json').is_file() and not sheet.is_file():
        raise FileNotFoundError(f'找不到归档记录文件或全部列表：{base}')
    rows = read_archive(base, account)
    index = ArchiveMedia(account, base, rows)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.qzone-export-', dir=destination.parent) as staging:
        bundle = Path(staging) / 'archive'
        folder = bundle / 'media'
        folder.mkdir(parents=True)
        records = []
        with requests.Session() as session:
            # This transport is independent of the user's QQ login and .netrc.
            session.trust_env = False
            assets = _Assets(base, folder, session, download, cancelled)
            for i, row in enumerate(rows, 1):
                _check(cancelled)
                if progress:
                    progress(f'正在整理第 {i} / {len(rows)} 条记录的媒体…', (i - 1) * 95 // len(rows))
                records.append(_record(row, index, assets))
        _check(cancelled)
        if progress:
            progress('正在写入离线页面和校验清单…', 97)
        totals = {key: assets.counts[key] for key in _STATUS}
        manifest = {'format': 'qzone-offline', 'version': 1, 'account': account,
                    'created': datetime.now(timezone.utc).isoformat(), 'records': len(records),
                    'media_counts': totals, 'files': list(assets.files.values())}
        for filename, obj in [('records.json', records), ('manifest.json', manifest)]:
            with (bundle / filename).open('w', encoding='utf-8') as output:
                json.dump(obj, output, ensure_ascii=False, indent=2)
        with (bundle / 'index.html').open('w', encoding='utf-8') as page:
            page.write(_HEAD)
            page.write(f'<h1>QQ 空间离线备份</h1><p>{_text(account)} · {len(records)} 条记录</p>')
            page.write('<p class="note">媒体引用　' + '　'.join(f'{_STATUS[k]} {v}' for k, v in totals.items()) + '</p>')
            for record in records:
                _check(cancelled)
                page.write(_article(record))
            page.write('</body></html>')
        _check(cancelled)
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(f'目标已存在：{destination}')
        bundle.rename(destination)
    if progress:
        progress('离线归档已保存', 100)
    return {'path': str(destination), 'records': len(records), **totals}
