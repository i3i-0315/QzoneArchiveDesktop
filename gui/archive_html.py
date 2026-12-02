"""Build an export from the same record and attachment metadata as the desktop reader."""
import ast
import json
import os
import re
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote

from gui.archive_media import (ArchiveMedia, cache_picture, is_missing_file, legacy_videos,
                               local_photo, sheet_rows, uin, web_url)
from util import ConfigUtil as Config
from util import ToolsUtil as Tools


def _rich(value):
    text = escape(str(value or '')).replace('\n', '<br>')
    return re.sub(r'\[em\]([a-zA-Z0-9_-]+)\[/em\]', Tools.replace_em_to_img, text)


def _relative(path, base):
    try:
        return quote(Path(os.path.relpath(path, base)).as_posix(), safe='/')
    except ValueError:  # Separate Windows drive.
        return path.resolve().as_uri()


def _avatar(number, base):
    if not uin(number):
        return ''
    cached = Path(Config.temp_path) / 'avatars' / f'{number}.jpg'
    return _relative(cached, base) if cached.is_file() else f'https://q.qlogo.cn/headimg_dl?dst_uin={number}&amp;spec=640'


def _image(group, base):
    local, remote = [], []
    for link in group:
        path = local_photo(link, base)
        if web_url(link):
            remote.append(web_url(link))
            path = cache_picture(web_url(link))
        if path and path.is_file() and not is_missing_file(path):
            local.append(_relative(path, base))
    choices = list(dict.fromkeys(local + remote))
    if not choices:
        return '原图暂不可用'
    alternatives = escape(json.dumps(choices[1:], ensure_ascii=False), quote=True)
    return f'<img src="{escape(choices[0], quote=True)}" alt="原图暂不可用" data-alternatives="{alternatives}">'


def _video_html(video):
    direct, page = web_url(video.get('url')), web_url(video.get('page'))
    parts = []
    if direct:
        parts.append(f'<video controls preload="none" style="max-width:100%" src="{escape(direct, quote=True)}"></video>')
    if page or direct:
        parts.append(f'<a href="{escape(page or direct, quote=True)}" target="_blank" rel="noopener noreferrer">打开原视频</a>')
    if video.get('missing') or not parts:
        parts.append('腾讯返回了视频失效占位。' if video.get('missing') else '这条记录没有提供播放地址。')
    return '<div>' + '　'.join(parts) + '</div>'


def export_html(account, sheets, output, sort_date):
    base = Path(output).parent
    full = base / f'{account}_全部列表.xlsx'
    records = sheet_rows(full) if full.is_file() else []
    rows = [(r.get('时间'), r.get('内容'), r.get('图片链接'), r.get('评论'), '', '', '', r.get('媒体信息'))
            for r in records]
    index = ArchiveMedia(account, base, rows)
    by_key = {}
    for row in rows:
        key = row[:2]
        by_key[key] = row if key not in by_key else None
    selected = []
    for path in sheets:
        if Path(path).is_file():
            for record in sheet_rows(path):
                key = (record.get('时间'), record.get('内容'))
                selected.append(by_key.get(key) or (*key, record.get('图片链接'), record.get('评论')))
    template, post, comment = Tools.get_html_template()
    posts = []
    for row in sorted(selected, key=lambda r: sort_date(str(r[0])), reverse=True):
        media = index.for_row(row)
        name, sep, text = str(row[1] or '').partition('：')
        if not sep:
            text, name = name, ''
        text, old_videos = legacy_videos(text)
        if media.get('repost'):
            author = media.get('repost_name') or '原作者'
            text += f"\n转发自 {author}：{media['repost']}"
        images = ''.join(_image(group, base) for group in media.get('images') or [])
        videos = ''.join(_video_html(v) for v in media.get('videos') or old_videos)
        comments = row[3]
        if isinstance(comments, str):
            try:
                comments = ast.literal_eval(comments)
            except (ValueError, SyntaxError):
                comments = []
        rendered = []
        for item in comments or []:
            if isinstance(item, (list, tuple)) and len(item) == 4:
                when, message, nickname, number = item
                rendered.append(comment.format(avatar_url=_avatar(uin(number), base), nickname=_rich(nickname),
                                               time=_rich(when), message=_rich(message)))
        number = uin(media.get('author'))
        posts.append(post.format(avatar_url=_avatar(number, base), nickname=_rich(name.strip()),
                                 time=_rich(row[0]), message=_rich(text.strip()),
                                 image=f'<div class="image">{images}</div>{videos}', comments=''.join(rendered)))
    page = template.format(posts=''.join(posts))
    # Install capture handler before images start loading. The remaining
    # alternatives are original URLs for this same photo.
    fallback = """<script>document.addEventListener('error', function(e) {
      const image = e.target;
      if (!(image instanceof HTMLImageElement) || !image.dataset.alternatives) return;
      const urls = JSON.parse(image.dataset.alternatives);
      if (urls.length) {
        const next = urls.shift(); image.dataset.alternatives = JSON.stringify(urls); image.src = next;
      }
    }, true);</script>"""
    page = page.replace('</head>', fallback + '</head>').replace('<img src="" alt="头像">', '').replace('<img src="" alt="评论头像">', '')
    temporary = None
    try:
        with NamedTemporaryFile('w', encoding='utf-8', dir=base, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(page)
        temporary.replace(output)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)

