# -*- coding: utf-8 -*-
"""核心服务层：登录、数据抓取、解析与导出。

独立于 Qt 实现，可在 QThread 中安全调用；
通过 progress_callback 回调上报进度，供 GUI 刷新。
注意：不复用 util.RequestUtil / util.LoginUtil 的模块级副作用（import 即触发登录），
     而是在此处重新封装等价的请求逻辑。
"""
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
import os
import random
import re
import time
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import pandas as pd
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from util import credentials
import util.ConfigUtil as Config
import util.ToolsUtil as Tools
from gui.archive_media import (links, missing_image, photo_id, image_extension,
                               visible_record, web_url, video_metadata, is_missing_file)
from gui.logger import get_logger
from gui.history_records import HistoryRecords, post_identity
from gui.page_sync import (AccessStopped, Records, fingerprint, merge_moment, moment_key,
                           read_archive, sync_pages, write_json)

log = get_logger('service')

QQ_APPID = '549000912'
QR_IMG_PATH = os.path.join(Config.temp_path, 'QR.png')


def make_session():
    """Create a certificate-verifying session with bounded retries."""
    session = requests.Session()
    retry = Retry(total=3, backoff_factor=1,
                  status_forcelist=[429, 500, 502, 503, 504],
                  allowed_methods=["HEAD", "GET", "PUT", "DELETE", "OPTIONS", "TRACE", "POST"])
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


class QzoneService:
    """QQ 空间数据服务。"""

    def __init__(self):
        self.session = make_session()
        self.headers = {
            'authority': 'user.qzone.qq.com',
            'accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'accept-language': 'zh-CN,zh;q=0.9,en;q=0.8',
            'user-agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                           '(KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36'),
        }

    # ---------- 登录 ----------
    def load_saved_users(self):
        return credentials.saved_accounts(Config.user_path)

    def load_cookie(self, qq):
        return credentials.load_cookie(Config.user_path, qq)

    def save_cookie(self, cookies):
        credentials.save_cookie(Config.user_path, cookies)

    @staticmethod
    def _bkn(p_skey):
        t, n, o = 5381, 0, len(p_skey)
        while n < o:
            t += (t << 5) + ord(p_skey[n])
            n += 1
        return t & 2147483647

    @staticmethod
    def _ptqrtoken(qrsig):
        n, i, e = len(qrsig), 0, 0
        while n > i:
            e += (e << 5) + ord(qrsig[i])
            i += 1
        return 2147483647 & e

    @staticmethod
    def _clean_uin(uin):
        return re.sub(r'o0*', '', str(uin))

    def request_qr_image(self):
        """从 QQ 获取同一请求的登录签名和二维码图像。"""
        url = ('https://ssl.ptlogin2.qq.com/ptqrshow?appid=549000912&e=2&l=M&s=3&d=72&v=4'
               '&t=0.8692955245720428&daid=5&pt_3rd_aid=0')
        r = self.session.get(url, timeout=(10, 30))
        qrsig = requests.utils.dict_from_cookiejar(r.cookies).get('qrsig')
        return qrsig, r.content

    def fetch_qr_code(self):
        """将登录二维码写入临时文件，返回签名。"""
        qrsig, image = self.request_qr_image()
        os.makedirs(os.path.dirname(QR_IMG_PATH), exist_ok=True)
        with open(QR_IMG_PATH, 'wb') as f:
            f.write(image)
        return qrsig

    def poll_qr_login(self, qrsig):
        """轮询扫码结果，返回 (状态, cookies 或 None)。

        状态: 'wait' 等待 / 'success' 登录成功 / 'expired' 二维码失效 / 'cancel' 用户取消
        """
        ptqrtoken = self._ptqrtoken(qrsig)
        url = ('https://ssl.ptlogin2.qq.com/ptqrlogin?u1=https%3A%2F%2Fqzs.qq.com%2Fqzone%2Fv5%2F'
               'loginsucc.html%3Fpara%3Dizone&ptqrtoken=' + str(ptqrtoken) +
               '&ptredirect=0&h=1&t=1&g=1&from_ui=1&ptlang=2052&action=0-0-' + str(time.time()) +
               '&js_ver=20032614&js_type=1&login_sig=&pt_uistyle=40&aid=549000912&daid=5&')
        try:
            r = self.session.get(url, cookies={'qrsig': qrsig}, timeout=(10, 30))
        except Exception as e:
            return 'error', str(e)

        text = r.text
        if '二维码未失效' in text or '二维码认证中' in text:
            return 'wait', None
        if '二维码已失效' in text:
            return 'expired', None
        if '登录成功' in text:
            # 对齐 QzoneArchive qlogin.rs：全程累积合并 cookie，而不是只取
            # check_sig 302 响应的 Set-Cookie（偶发缺失 uin/p_skey 会导致
            # 保存出 "None" QQ 号、登录态校验失败 → 误报"退出登录"）
            step1 = requests.utils.dict_from_cookiejar(r.cookies)   # ptqrlogin 响应
            uin = step1.get('uin')
            # 宽松提取 ptsigx（参考 QzoneArchive callback_query_value）：
            # 支持 ?uin= / &uin= / 'uin= 三种前导，值截止到 & 或 '，避免偶发解析失败
            m_sigx = re.search(r"(?:[?&]|')ptsigx=([^&']+)", text)
            if not m_sigx:
                return 'error', '登录响应中缺少 ptsigx'
            sigx = m_sigx.group(1)
            # ptqrlogin cookie 偶发缺 uin 时，先从回调文本提取（uin=o01941163264）
            if not uin:
                m_uin = re.search(r"(?:[?&]|')uin=([0-9a-zA-Z]+)", text)
                if m_uin:
                    uin = m_uin.group(1)
            if not uin:
                return 'error', '登录响应中缺少 uin'
            url = ('https://ptlogin2.qzone.qq.com/check_sig?pttype=1&uin=' + uin +
                   '&service=ptqrlogin&nodirect=0&ptsigx=' + sigx +
                   '&s_url=https%3A%2F%2Fqzs.qq.com%2Fqzone%2Fv5%2Floginsucc.html%3Fpara%3Dizone'
                   '&f_url=&ptlang=2052&ptredirect=100&aid=549000912&daid=5&j_later=0'
                   '&low_login_hour=0&regmaster=0&pt_login_type=3&pt_aid=0&pt_aaid=16'
                   '&pt_light=0&pt_3rd_aid=0')
            try:
                r = self.session.get(url, cookies=step1, allow_redirects=False, timeout=(10, 30))
            except Exception as e:
                return 'error', str(e)
            merged = dict(step1)
            for k, v in requests.utils.dict_from_cookiejar(r.cookies).items():
                if v and str(v).strip():
                    merged[k] = v          # 后响应优先，跳过空值（清理型 Set-Cookie）
            # 登录成功前校验关键凭据，缺则明确报错而不是"假成功"
            p_skey = merged.get('p_skey')
            if not p_skey or not str(p_skey).strip():
                return 'error', '登录 Cookie 缺少有效的 p_skey'
            if not merged.get('uin') or not self._clean_uin(merged.get('uin')):
                # 兜底：从 ptuiCB 回调文本里的 uin=o01941163264 提取（参考项目做法）
                m = re.search(r"(?:[?&]|')uin=([0-9a-zA-Z]+)", text)
                if m:
                    merged['uin'] = m.group(1)
                else:
                    return 'error', '登录响应中缺少 uin'
            self.save_cookie(merged)
            log.info('扫码登录成功，uin=%s', merged.get('uin'))
            return 'success', merged
        return 'cancel', None

    # ---------- 用户信息 ----------
    def get_user_info(self, cookies):
        """获取昵称等用户信息。返回 dict {qq: [..]}。"""
        uin = self._clean_uin(cookies.get('uin'))
        g_tk = self._bkn(cookies.get('p_skey'))
        url = 'https://r.qzone.qq.com/fcg-bin/cgi_get_portrait.fcg?g_tk=' + str(g_tk) + '&uins=' + uin
        r = self.session.get(url, headers=self.headers, cookies=cookies, timeout=(10, 30))
        for enc in ('gbk', 'gb2312', 'gb18030', 'utf-8', 'big5'):
            try:
                info = r.content.decode(enc)
                break
            except (UnicodeDecodeError, UnicodeError):
                continue
        else:
            info = r.content.decode('gbk', errors='replace')
        info = info.strip().lstrip('portraitCallBack(').rstrip(');')
        return json.loads(info)

    # ---------- 通道一：历史消息列表 ----------
    def get_message(self, cookies, start, count):
        uin = self._clean_uin(cookies.get('uin'))
        g_tk = self._bkn(cookies.get('p_skey'))
        params = {
            'uin': uin, 'begin_time': '0', 'end_time': '0', 'getappnotification': '1',
            'getnotifi': '1', 'has_get_key': '0', 'offset': start, 'set': '0', 'count': count,
            'useutf8': '1', 'outputhtmlfeed': '1', 'scope': '1', 'format': 'jsonp',
            'g_tk': [g_tk, g_tk],
        }
        url = ('https://user.qzone.qq.com/proxy/domain/ic2.qzone.qq.com/cgi-bin/'
               'feeds/feeds2_html_pav_all')
        try:
            return self.session.get(url, params=params, cookies=cookies, headers=self.headers,
                                    timeout=(10, 30))
        except Exception:
            return None

    @staticmethod
    def _history_html(message):
        """只把有效的成功空页当成末尾，保留同一响应里的多个 HTML 片段。"""
        prefix = re.split(r'''["']?html["']?\s*:''', message, maxsplit=1)[0]
        code = re.search(r'''(?:^|[{,])\s*["']?(?:code|ret)["']?\s*:\s*["']?(-?\d+)''', prefix)
        if code and int(code[1]) != 0:
            raise AccessStopped('历史消息接口拒绝了请求')
        fragments = re.finditer(r'''(?<!\w)["']?html["']?\s*:\s*(?:'((?:\\.|[^'\\])*)'|"((?:\\.|[^"\\])*)")''',
                                message, re.S)
        html = []
        for fragment in fragments:
            value = fragment[1] if fragment[1] is not None else fragment[2]
            html.append(Tools.process_old_html("html:'" + value + "',opuin"))
        if html:
            soup = BeautifulSoup(' '.join(html), 'html.parser')
            elements = soup.select('li.f-single')
            if elements or (code and not any(part.strip() for part in html)):
                return elements
            raise ValueError('无法识别历史消息页面结构')
        if code and re.search(r'''["']?(?:data|list|feeds|items|msglist)["']?\s*:\s*(?:\[\s*\]|null)''',
                              message):
            return []
        raise ValueError('无法确认历史消息接口返回了有效页面')

    def _history_response(self, cookies, offset, limit):
        response = self.get_message(cookies, offset, limit)
        if response is None:
            raise OSError('历史消息请求未完成')
        status = getattr(response, 'status_code', 200)
        if status in (401, 403, 429):
            raise AccessStopped('历史消息访问受限')
        if status != 200:
            raise OSError('历史消息请求未完成')
        return self._decode_bytes(response.content)

    def get_message_count(self, cookies, hint=0):
        """探测第一个无记录的偏移量。未知/拒绝访问交给上层保留原归档。"""
        def exists(offset):
            message = self._history_response(cookies, offset, 1)
            time.sleep(Config.fetch_channel_interval_ms / 1000)
            return bool(self._history_html(message))

        if hint > 0 and not exists(hint):
            if exists(hint - 1):
                return hint
            low, high = 0, hint - 1
        else:
            low = max(hint + 1, 1) if hint else 0
            high = max(low, 1)
            step = 2
            while exists(high):
                low, high = high + 1, high + step
                step *= 2
                if high > 20_000_001:
                    raise ValueError('无法确认历史消息总数')
        while low < high:
            middle = (low + high) // 2
            if exists(middle):
                low = middle + 1
            else:
                high = middle
        return low

    def _sync_report_for(self, channel):
        if not hasattr(self, 'sync_report'):
            self.sync_report = {}
        report = dict(added=0, updated=0, pending_pages=0, complete=False, total=None, error='')
        self.sync_report[channel] = report
        return report

    def fetch_history_messages(self, cookies, count=None, progress=None):
        """从最近的历史页向前核实，合并到旧归档，保留未完成偏移。"""
        workdir = Path(Config.fetch_path) / self._clean_uin(cookies.get('uin'))
        path = workdir / 'get_message_all.json'
        report = self._sync_report_for('history')
        archive = read_archive(path)
        meta = archive.get('meta') or {}
        if meta.get('version') == 1 and not meta.get('history_identity_version'):
            meta = dict(meta, version=0)
        records = HistoryRecords(archive.get('texts') or [])
        friends = Records(archive.get('friends') or [],
                          lambda row: str(row[1]) if len(row) > 1 and row[1] else fingerprint(row))

        def page(offset, expected):
            message = self._history_response(cookies, offset, 10)
            elements = self._history_html(message)
            texts, contacts = self._parse_history_elements(elements)
            keys = records.ingest(texts)
            friends.ingest(contacts)
            if len(elements) != expected:
                raise ValueError('历史消息偏移已变动或页面不完整')
            return keys

        def persist(state):
            report.update(added=records.added, updated=records.updated)
            if state.get('total_known'):
                state['history_identity_version'] = 1
            write_json(path, dict(texts=records.rows, friends=friends.rows, meta=state))
            write_json(workdir / 'get_message_checkpoint.json',
                       dict(start=next(iter(state['pending']), state['count']), **state))

        def notify(message, fraction):
            if progress:
                progress(f'历史消息 {message}', int(5 + fraction * 45))

        if progress:
            progress('正在核实历史消息总数…', 5)
        total = sync_pages(meta, lambda: count if count is not None else self.get_message_count(
            cookies, meta.get('count') or 0), 10, page, persist, report, notify,
            Config.fetch_channel_interval_ms / 1000)
        return records.rows, friends.rows, total

    @staticmethod
    def _decode_bytes(content_bytes):
        """多编码解码响应字节。"""
        message = None
        encodings = ['utf-8', 'gbk', 'gb2312', 'gb18030', 'big5']
        if message is None:
            for enc in encodings:
                try:
                    message = content_bytes.decode(enc)
                    break
                except (UnicodeDecodeError, UnicodeError):
                    continue
        if message is None:
            message = content_bytes.decode('utf-8', errors='replace')
        return message

    def parse_batch_messages(self, batch_data):
        _, content_bytes = batch_data
        return self._parse_history_elements(self._history_html(self._decode_bytes(content_bytes)))

    @staticmethod
    def _parse_history_elements(elements):
        batch_texts, batch_friends = [], []
        for element in elements:
            put_time = text = img = None
            friend_el = element.find('a', class_='f-name q_namecard')
            if friend_el is not None:
                friend_name = friend_el.get_text()
                friend_link = friend_el.get('href')
                friend_qq = ''
                link_attr = friend_el.get('link') or ''
                if link_attr.startswith('http') or '=' in link_attr:
                    friend_qq = link_attr.split('=')[-1]
                elif len(link_attr) > 9:
                    friend_qq = link_attr[9:]
                batch_friends.append([friend_name, friend_qq, friend_link])
            time_el = element.find('div', class_='info-detail')
            text_el = element.find('p', class_='txt-box-title ellipsis-one')
            if time_el is not None and text_el is not None:
                put_time = time_el.get_text().replace('\xa0', ' ')
                text = text_el.get_text().replace('\xa0', ' ')
                # 多图：所有 img-item 中的图片
                imgs = []
                for a in element.find_all('a', class_='img-item'):
                    im = a.find('img')
                    src = (im or {}).get('src') if im is not None else None
                    if src:
                        imgs.append(src)
                # 补充：正文附近所有 QQ 图片（qpic 域名，含视频封面），去重保序
                for im in element.find_all('img'):
                    s = im.get('src') or im.get('data-src') or ''
                    if 'qpic.cn' in s or 'gtimg.cn' in s:
                        imgs.append(s)
                # 视频：封面图入列表，正文追加标记
                videos = []
                for node in element.find_all('video'):
                    source = node.find('source')
                    url = node.get('src') or node.get('data-src') or (source.get('src') if source else '')
                    videos.append(video_metadata({'url': url, 'pic': node.get('poster')}))
                for anchor in element.find_all('a', class_=re.compile('video', re.I)):
                    if anchor.find('img') or anchor.get('href'):
                        video = video_metadata({'url': anchor.get('href')})
                        if video not in videos:
                            videos.append(video)
                img = ','.join(dict.fromkeys(imgs)) if imgs else ''
                row = [put_time, text, img, ""]
                media = {}
                if videos:
                    media['videos'] = videos
                identity = post_identity(element, text)
                if identity:
                    media.update(author=identity[0], tid=identity[1])
                if media:
                    row.extend([0, '', [], media])
                batch_texts.append(row)
        return batch_texts, batch_friends

    # ---------- 通道二：全部可见说说 ----------
    def get_visible_moments(self, cookies, progress=None):
        """核实可见说说与漏页，同一帖子更新评论，已消失的记录保留在归档中。"""
        workdir = Path(Config.fetch_path) / self._clean_uin(cookies.get('uin'))
        path = workdir / 'qzone_moments_all.json'
        report = self._sync_report_for('moments')
        archive = read_archive(path)
        records = Records(archive.get('msglist') or [], moment_key, merge_moment,
                          preserve_copies=lambda row: not row.get('tid'))
        snapshot_total = None

        def get_total():
            nonlocal snapshot_total
            info = json.loads(self._get_user_qzone_info(cookies, 1))
            if not isinstance(info, dict):
                raise ValueError('无法识别说说接口返回值')
            total = info.get('total')
            if isinstance(total, str) and total.isdecimal():
                total = int(total)
            snapshot_total = total
            return total

        def page(offset, expected):
            data = json.loads(self._get_user_qzone_info(cookies, 30, offset))
            if not isinstance(data, dict):
                raise ValueError('无法解析说说列表')
            rows = data.get('msglist')
            if not isinstance(rows, list) or any(not isinstance(r, dict) or not r for r in rows):
                raise ValueError('无法解析说说列表')
            keys = records.ingest(rows)
            if data.get('total') is not None and str(data['total']) != str(snapshot_total):
                raise ValueError('说说总数在翻页过程中发生变化')
            return keys

        def persist(state):
            report.update(added=records.added, updated=records.updated)
            write_json(path, dict(msglist=records.rows, meta=state))
            write_json(workdir / 'get_moments_checkpoint.json', state)

        def notify(message, fraction):
            if progress:
                progress(f'可见说说 {message}', int(50 + fraction * 8))

        if progress:
            progress('正在核实可见说说总数…', 50)
        sync_pages(archive.get('meta') or {}, get_total, 30, page, persist, report,
                   notify, Config.fetch_channel_interval_ms / 1000)

        texts = []
        for item in records.rows:
            record_key, media = visible_record(item)
            from gui.record_merge import legacy_visible_ref
            media['legacy_refs'] = [legacy_visible_ref(item, record_key)]
            if item.get('tid'):
                media['tid'] = str(item['tid'])
            pictures = [g[0] for g in media['images']]
            comments = []
            for c in item.get('commentlist', []) or []:
                if not isinstance(c, dict):
                    continue
                try:
                    ctime = datetime.strptime(c.get('createTime2', ''), '%Y-%m-%d %H:%M:%S'
                                              ).strftime('%Y年%m月%d日 %H:%M')
                except (ValueError, TypeError):
                    ctime = c.get('createTime2', '')
                comments.append([ctime, c.get('content', ''), c.get('name', ''), c.get('uin', '')])
                # 评论下的回复楼层（QQ 空间允许楼中楼）
                for r in c.get('replylist') or []:
                    if not isinstance(r, dict):
                        continue
                    try:
                        rtime = datetime.strptime(r.get('createTime2', ''), '%Y-%m-%d %H:%M:%S'
                                                  ).strftime('%Y年%m月%d日 %H:%M')
                    except (ValueError, TypeError):
                        rtime = r.get('createTime2', '')
                    rcontent = r.get('content', '')
                    rname = r.get('name', '')
                    ruin = r.get('uin', '')
                    # 回复对象（楼中楼指向谁）
                    if r.get('reply_uin'):
                        rname = f"{rname} 回复 {r.get('reply_name', '')}"
                    comments.append([rtime, rcontent, rname, ruin])
            # 点赞数（appinfo.likeinfo.like_count），写入第 5 列（导出不影响前 4 列）
            try:
                like_count = int((item.get('appinfo') or {}).get('likeinfo', {}).get('like_count', 0))
            except (ValueError, TypeError):
                like_count = 0
            texts.append([*record_key, ",".join(pictures),
                          comments, like_count, '', [], media])
        return texts

    # ---------- 通道三：mobile get_feeds 动态流（参考 QzoneArchive） ----------
    FEEDS_URL = 'https://mobile.qzone.qq.com/get_feeds'
    _MOBILE_UA = ('Mozilla/5.0 (Linux; Android 13; 2211133C) AppleWebKit/537.36 '
                  '(KHTML, like Gecko) Chrome/116.0.0.0 Mobile Safari/537.36')

    @staticmethod
    def parse_qzone_json(text):
        """容错解析 QQ 空间 JSON。

        服务端可能返回纯 JSON，也可能带 frameElement.callback(...)、
        _Callback(...)、try{}catch{} 等外层包裹，或尾部追加分号；
        逐个回退尝试，取最外层含 code/data 的对象。
        """
        normalized = (text or '').strip().lstrip('\ufeff').strip()
        if not normalized:
            return {'code': 0}
        try:
            return json.loads(normalized)
        except Exception:
            pass
        if 'frameElement.callback(' in normalized:
            start = normalized.find('{')
            end = normalized.rfind('}')
            if start != -1 and end > start:
                try:
                    return json.loads(normalized[start:end + 1])
                except Exception:
                    pass
        best = None
        for i in range(len(normalized) - 1, -1, -1):
            if normalized[i] != '}':
                continue
            for j in range(i - 1, -1, -1):
                if normalized[j] != '{':
                    continue
                try:
                    obj = json.loads(normalized[j:i + 1])
                except Exception:
                    continue
                if 'code' in obj or 'data' in obj:
                    return obj
                if best is None:
                    best = obj
                break
        if best is not None:
            return best
        raise ValueError('解析 QQ 空间响应失败')

    @staticmethod
    def _feed_obj(feed, *pointers):
        """按 JSON Pointer 路径依次取值，返回第一个命中的对象或 None。"""
        for pointer in pointers:
            node = feed
            ok = True
            for part in pointer.strip('/').split('/'):
                if isinstance(node, dict) and part in node:
                    node = node[part]
                else:
                    ok = False
                    break
            if ok and node is not None:
                return node
        return None

    def _feed_str(self, feed, *pointers, default=''):
        node = self._feed_obj(feed, *pointers)
        if node is None:
            return default
        return str(node)

    @staticmethod
    def _pic_candidates(p):
        """单个图片节点的全部候选 URL（对齐 QzoneArchive picture_url_candidates）。

        真实动态流数据里 pic 节点一般没有顶层 /url，图片地址藏在：
          - photourl：对象 {尺寸key: {height,url}} 或多尺寸数组 -> 每个都有可用 url
          - busi_param：字符串化的 Python dict "{'-1': 'http://...'}" 或真对象 -> 原图直链
          - 少数接口版本才有顶层 /url、/url1、/url2
        返回去重、补全 https 的候选列表（首个为优先使用）。
        """
        cands = []
        if not isinstance(p, dict):
            return cands
        pu = p.get('photourl')
        if isinstance(pu, dict):
            for v in pu.values():
                if isinstance(v, dict) and isinstance(v.get('url'), str) \
                        and v['url'].strip():
                    cands.append(v['url'])
        elif isinstance(pu, list):
            for v in pu:
                if isinstance(v, dict) and isinstance(v.get('url'), str) \
                        and v['url'].strip():
                    cands.append(v['url'])
                elif isinstance(v, str) and v.strip():
                    cands.append(v)
        elif isinstance(pu, str) and pu.strip():
            cands.append(pu)
        for k in ('url', 'url1', 'url2'):
            v = p.get(k)
            if isinstance(v, str) and v.strip():
                cands.append(v)
        bp = p.get('busi_param')
        if isinstance(bp, dict):
            v = bp.get('-1')
            if isinstance(v, str) and v.strip():
                cands.append(v)
        elif isinstance(bp, str) and bp.strip().startswith('{'):
            try:
                import ast
                obj = ast.literal_eval(bp)
                if isinstance(obj, dict):
                    v = obj.get('-1')
                    if isinstance(v, str) and v.strip():
                        cands.append(v)
            except Exception:
                pass
        seen, out = set(), []
        for u in cands:
            u = str(u).strip()
            if not u:
                continue
            if u.startswith('//'):
                u = 'https:' + u
            if u in seen:
                continue
            seen.add(u)
            out.append(u)
        return out

    def _feed_int(self, feed, *pointers, default=0):
        node = self._feed_obj(feed, *pointers)
        try:
            return int(float(node))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _extract_comments(node, out, _depth=0):
        """宽松提取评论/回复楼层（兼容 cell_comment 的多种 JSON 形状）。"""
        if node is None or _depth > 6 or len(out) > 300:
            return
        if isinstance(node, list):
            for c in node:
                QzoneService._extract_comments(c, out, _depth + 1)
            return
        if not isinstance(node, dict):
            return
        # 评论节点：内容键 + 作者信息（昵称/uin 可能在顶层或 user 子键嵌套）
        if any(k in node for k in ('content', 'con', 'msg')):
            try:
                ctime = node.get('createTime2') or node.get('create_time2') or ''
                if not ctime and node.get('createTime'):
                    ctime = Tools.format_timestamp(node['createTime'])
                uinfo = node.get('user')
                if isinstance(uinfo, dict):
                    name = (node.get('name') or node.get('nickname')
                            or uinfo.get('nickname') or '')
                    uin = node.get('uin') or uinfo.get('uin') or ''
                else:
                    name = node.get('name') or node.get('nickname') or ''
                    uin = node.get('uin') or ''
                out.append([str(ctime), str(node.get('content') or node.get('con')
                                 or node.get('msg') or ''),
                            str(name), str(uin)])
            except Exception:
                pass
            return
        for key in ('commentlist', 'list', 'comments', 'replylist', 'replies',
                    'data', 'main_comment', 'maincomment'):
            if key in node:
                QzoneService._extract_comments(node[key], out, _depth + 1)
        # 未命中已知容器键时才宽松遍历子节点（避免重复提取）
        if not any(k in node for k in ('commentlist', 'list', 'comments',
                                       'replylist', 'replies', 'data',
                                       'main_comment', 'maincomment')):
            for key, value in node.items():
                if isinstance(value, (dict, list)):
                    QzoneService._extract_comments(value, out, _depth + 1)

    def parse_feed_item(self, feed):
        """单条动态流 -> dict：时间/正文/图片/视频/评论/点赞/作者/转发原/来源。

        同时识别动态流事件类型（参考 QzoneArchive 事件建模）：
          subid=217 -> 点赞事件（userinfo 为点赞者，original 为被赞动态）
          subid=2/311 -> 评论事件（summary 为评论内容，userinfo 为评论者）
          其余 -> 主动态（original 为动态本体）
        """
        subid = self._feed_int(feed, '/comm/subid')
        is_like_event = subid == 217
        is_comment_event = subid in (2, 311)
        # 评论事件的内容在 /summary/summary（评论本身），不是 original 摘要
        if is_comment_event:
            content = self._feed_str(feed, '/summary/summary',
                                     '/original/cell_summary/summary')
        else:
            content = self._feed_str(feed, '/original/cell_summary/summary',
                                     '/summary/summary', '/title/title')
        item = {
            'feedkey': self._feed_str(feed, '/comm/feedskey'),
            'cell_id': self._feed_str(feed, '/original/cell_id/cellid'),
            'time': self._feed_int(feed, '/comm/time', '/cell_comm/time'),
            'cell_time': self._feed_int(feed, '/original/cell_comm/time', '/comm/time'),
            'subid': subid,
            'content': content,
            'nickname': self._feed_str(feed, '/userinfo/user/nickname'),
            'uin': self._feed_str(feed, '/userinfo/user/uin'),
            'source_name': self._feed_str(feed, '/comm/from'),
            'fwd_uin': self._feed_str(feed, '/original/cell_userinfo/user/uin'),
            'fwd_name': self._feed_str(feed, '/original/cell_userinfo/user/nickname'),
            'fwd_content': self._feed_str(feed, '/original/cell_summary/summary'),
            # 留言板识别（参考 QzoneArchive）：appid=334 或 feedskey 以 334_ 开头
            'appid': self._feed_int(feed, '/original/cell_comm/appid'),
            'orig_key': self._feed_str(feed, '/original/cell_comm/feedskey'),
            'is_guestbook': False,
            'pics': [],
            'pics_all': [],
            'video_media': None,
            'video_url': '',
            'video_cover': '',
            'comments': [],
            'comment_count': 0,
            'like_count': 0,
            'is_like_event': is_like_event,
            'is_comment_event': is_comment_event,
        }
        item['is_guestbook'] = (item['appid'] == 334
                                or str(item['orig_key'] or '').startswith('334_'))
        # A feed key identifies a stream entry. Only an explicit post id or an
        # original post permalink can also identify a visible-channel post.
        item['tid'] = ''
        if not item['is_guestbook']:
            tid = self._feed_str(feed, '/original/tid', '/original/cell_id/tid',
                                 '/original/cell_comm/tid')
            if re.fullmatch(r'[a-zA-Z0-9_-]{1,100}', tid):
                item['tid'] = tid
            else:
                link = self._feed_str(feed, '/original/cell_comm/curl', '/original/cell_comm/url',
                                      '/original/cell_id/url')
                match = re.fullmatch(r'https?://user\.qzone\.qq\.com/(\d+)/mood/([a-zA-Z0-9_-]{1,100})/?(?:[?#].*)?', link)
                if match and self._clean_uin(item['fwd_uin'] or item['uin']) == match[1]:
                    item['tid'] = match[2]
        pics_node = self._feed_obj(feed, '/original/cell_pic/picdata/pic',
                                   '/original/cell_pic')
        if isinstance(pics_node, dict):
            pics_node = [pics_node]
        if isinstance(pics_node, list):
            item['pics_all'] = [self._pic_candidates(p) for p in pics_node
                                if isinstance(p, dict)]
            item['pics'] = [g[0] for g in item['pics_all'] if g]
        video = self._feed_obj(feed, '/original/cell_video')
        item['legacy_video'] = ''
        item['legacy_pics'] = list(item['pics'])
        if isinstance(video, dict):
            item['legacy_video'] = self._feed_str(video, '/url', '/video', '/url1')
            old_cover = self._feed_str(video, '/url1', '/pic')
            if old_cover and old_cover not in item['legacy_pics']:
                item['legacy_pics'].append(old_cover)
            video_data = video_metadata(video)
            item['video_media'] = video_data
            item['video_url'] = video_data['url'] or video_data['page']
            item['video_cover'] = video_data['cover'] or web_url(self._feed_str(video, '/coverurl/0/url'))
            if item['video_cover'] and item['video_cover'] not in item['pics']:
                item['pics'].append(item['video_cover'])
                item['pics_all'].append([item['video_cover']])
        item['comment_count'] = self._feed_int(feed, '/appinfo/commentinfo/comment_count')
        item['like_count'] = self._feed_int(feed, '/appinfo/likeinfo/like_count')
        self._extract_comments(self._feed_obj(feed, '/original/cell_comment'),
                               item['comments'])
        return item

    def fetch_feeds_page(self, cookies, refresh_type='1', attach_info=None, attempts=None):
        """获取一页动态流（指数退避重试）。返回 (feeds, next_attach, has_more)。"""
        if attempts is None:
            attempts = max(1, Config.fetch_max_attempts)
        qq = self._clean_uin(cookies.get('uin'))
        g_tk = self._bkn(cookies.get('p_skey'))
        headers = {
            'accept': 'application/json, text/javascript, */*; q=0.01',
            'accept-language': 'zh-CN,zh;q=0.9,en;q=0.8',
            'cache-control': 'no-cache',
            'pragma': 'no-cache',
            'origin': 'https://h5.qzone.qq.com',
            'referer': 'https://h5.qzone.qq.com/',
            'sec-fetch-dest': 'empty',
            'sec-fetch-mode': 'cors',
            'sec-fetch-site': 'same-site',
            'sec-ch-ua-mobile': '?1',
            'user-agent': self._MOBILE_UA,
        }
        params = {'g_tk': g_tk, 'res_type': '1', 'refresh_type': refresh_type,
                  'format': 'json'}
        if attach_info:
            params['res_attach'] = attach_info
        last_err = None
        permanent = False
        for attempt in range(1, attempts + 1):
            try:
                resp = self.session.get(self.FEEDS_URL, params=params, cookies=cookies,
                                        headers=headers, timeout=(10, 30))
                if resp.status_code >= 400:
                    log.warning('get_feeds 请求失败 HTTP %s（第 %d 次）', resp.status_code, attempt)
                    if resp.status_code == 501:
                        # 501：服务端拒绝该分页请求（游标到尽头或已过期），永久错误不重试
                        permanent = True
                        raise RuntimeError('HTTP 501')
                    permanent = resp.status_code in (401, 403, 429)
                    raise RuntimeError(f'HTTP {resp.status_code}')
                data = self.parse_qzone_json(resp.text)
                code = data.get('code', 0)
                if code != 0:
                    message = str(data.get('message') or data.get('msg') or '未知错误')
                    if any(k in message for k in ('未登录', '登录失效', '权限', '封禁',
                                                  'p_skey', '禁止访问')):
                        permanent = True
                        raise RuntimeError(f'QQ 空间接口返回错误 {code}：{message}')
                    raise RuntimeError(f'QQ 空间接口返回错误 {code}：{message}')
                d = data.get('data')
                if not isinstance(d, dict) or not isinstance(d.get('vFeeds'), list):
                    raise ValueError('无法确认动态流分页数据')
                feeds = d['vFeeds']
                attach = d.get('attachinfo') or ''
                has_more = str(d.get('hasmore', '')).lower()
                if has_more not in ('0', 'false', '1', 'true'):
                    raise ValueError('无法确认动态流是否到达末页')
                has_more = has_more in ('1', 'true')
                return feeds, attach, has_more
            except Exception as e:
                last_err = e
                if permanent:
                    # 永久错误（501/登录失效等）立即失败，不做退避重试
                    raise RuntimeError(f'获取动态流失败：{e}') from e
                if attempt < attempts:
                    time.sleep(1.5 * (2 ** (attempt - 1)))
        raise RuntimeError(f'获取动态流失败：{last_err}')

    def fetch_all_feeds(self, cookies, progress=None, total_est=0, interval_ms=None):
        """全量抓取动态流（mobile get_feeds），参考 QzoneArchive 事件建模。

        增强点（取其精华）：
        1. 事件建模：subid=217 点赞事件 / 2、311 评论事件按 cell_id 聚合回填，
           主动态不再混入"XX 评论了 / XX 赞了"垃圾条目，点赞与评论更完整；
        2. raw JSON 全量存档：每页 vFeeds 原文落盘（data/fetch-all/<qq>/），
           以后解析升级无需重新抓取；
        3. 断点续传：checkpoint 记录游标，中断后从上次位置继续（10 分钟内有效），
           抓完自动清除；
        4. 滑动窗口总量限速：窗口秒数内最多抓 window_pages 页，超限等待重置。

        返回 texts（5 列：时间/内容/图片/评论/点赞数），与既有通道格式兼容。
        """
        if interval_ms is None:
            interval_ms = max(800, Config.fetch_interval_ms)
        qq = self._clean_uin(cookies.get('uin'))
        workdir = os.path.join(Config.fetch_path, qq)
        checkpoint_file = os.path.join(workdir, 'get_feeds_checkpoint.json')
        raw_dir = os.path.join(workdir, 'get_feeds_raw')
        try:
            os.makedirs(raw_dir, exist_ok=True)
        except OSError:
            pass

        # ---- 断点续传：读取有效 checkpoint，过期则重新开始 ----
        # 普通中断断点 10 分钟内有效；WAF 风控断点（waf_blocked>0）放宽到 24 小时，
        # 因为 WAF 按 IP/账号维度拦截，从头重翻（新会话）同样会被拦，
        # 正确做法是等风控解除后继续从断点翻页
        cursor = None
        start_page = 0
        cp_mtime = 0
        try:
            if os.path.exists(checkpoint_file):
                cp_mtime = os.path.getmtime(checkpoint_file)
                waf_n = 0
                try:
                    with open(checkpoint_file, 'r', encoding='utf-8') as f:
                        waf_n = int(json.load(f).get('waf_blocked', 0) or 0)
                except (OSError, ValueError, TypeError):
                    pass
                max_age = 86400 if waf_n > 0 else 600
                if time.time() - cp_mtime < max_age:
                    with open(checkpoint_file, 'r', encoding='utf-8') as f:
                        cp = json.load(f)
                    if cp.get('cursor'):
                        cursor = cp['cursor']
                        start_page = int(cp.get('pages', 0))
                        log.info('get_feeds 断点续传：从第 %d 页游标继续', start_page + 1)
        except (OSError, ValueError, TypeError):
            pass

        from gui.record_merge import feed_row, merge_archive, merge_channels

        texts = []
        cached_rows = []
        parse_errors = 0
        report = self._sync_report_for('feeds')
        seen_cursors = {cursor} if cursor else set()
        page = start_page

        def _ingest(feed, target):
            nonlocal parse_errors
            try:
                item = self.parse_feed_item(feed)
                item['has_original'] = bool(feed.get('original'))
                item['event_summary'] = self._feed_str(feed, '/summary/summary', '/title/title')
                item['event_date'] = Tools.format_timestamp(item['time']) if item['time'] else ''
                item['original_date'] = Tools.format_timestamp(item['cell_time']) if item['cell_time'] else ''
                target.append(feed_row(item, qq))
            except (ValueError, TypeError, AttributeError, OverflowError, OSError):
                parse_errors += 1

        # ---- raw 恢复：有已落盘的 raw 文件就重建数据（无论是否续传） ----
        # 从头重翻（游标失效/WAF 多次拦截）时旧数据先恢复进聚合区并去重，
        # 新抓页面覆盖同名 raw 文件也不会丢数据
        try:
            raw_files = sorted(f for f in os.listdir(raw_dir)
                               if f.startswith('page_') and f.endswith('.json'))
            if raw_files:
                for rf in raw_files:
                    try:
                        with open(os.path.join(raw_dir, rf), 'r', encoding='utf-8') as f:
                            saved = json.load(f)
                    except (OSError, ValueError):
                        continue
                    # 兼容旧格式（纯数组）与新格式（{attachinfo, hasmore, feeds}）
                    feeds = saved.get('feeds') if isinstance(saved, dict) else saved
                    if not isinstance(feeds, list):
                        continue
                    for feed in feeds:
                        _ingest(feed, cached_rows)
                if cursor:
                    # 续传：从已有页数继续写新 raw
                    page = max(page, len(raw_files))
                else:
                    # 从头重翻：新数据覆盖旧 raw（旧数据已恢复去重）
                    page = 0
                log.info('get_feeds raw 恢复：%d 个 raw 文件，恢复 %d 条动态',
                         len(raw_files), len(cached_rows))
        except OSError:
            pass

        window_started = time.time()
        window_pages = 0
        completed = False
        blocked = False   # True=被 WAF/服务端拦截中止（保留断点，下次续传）

        def _rate_limit_wait():
            """滑动窗口总量限速：窗口内页数超限则等待窗口重置。"""
            nonlocal window_started, window_pages
            limit = Config.fetch_window_pages
            window_sec = Config.fetch_window_seconds
            window_pages += 1
            if window_pages >= limit and window_sec > 0:
                elapsed = time.time() - window_started
                if elapsed < window_sec:
                    wait = window_sec - elapsed + 1
                    log.info('get_feeds 触发滑动窗口限速（%d 页/%ds），等待 %.0fs 后继续',
                             limit, window_sec, wait)
                    if progress:
                        progress(f'触发频率保护，等待 {int(wait)}s 后继续…',
                                 78 + min(int(wait / 60), 4))
                    time.sleep(wait)
                window_started = time.time()
                window_pages = 0

        def _save_checkpoint(waf_blocked=False):
            """保存断点（游标 + 进度 + WAF 拦截计数）。

            参考 QzoneArchive：checkpoint 记录失败位置，下次从该页续传；
            WAF 拦截时保留断点不删除，等风控解除后可继续。
            """
            nonlocal blocked
            try:
                cp = {'cursor': cursor, 'pages': page,
                      'fetched': len(texts), 'updated_at': time.time()}
                if waf_blocked:
                    blocked = True
                    prev = 0
                    try:
                        if os.path.exists(checkpoint_file):
                            with open(checkpoint_file, 'r', encoding='utf-8') as f:
                                prev = int(json.load(f).get('waf_blocked', 0) or 0)
                    except (OSError, ValueError, TypeError):
                        pass
                    cp['waf_blocked'] = prev + 1
                with open(checkpoint_file, 'w', encoding='utf-8') as f:
                    json.dump(cp, f, ensure_ascii=False)
            except OSError:
                pass

        while True:
            try:
                feeds, next_attach, has_more = self.fetch_feeds_page(
                    cookies, '1' if cursor is None else '2', cursor)
            except Exception as e:
                report['error'] = '请求受限或中断，可稍后继续'
                if 'HTTP 501' in str(e):
                    # 501：腾讯 WAF 风控拦截（响应体为 waf.tencent.com/501page.html）。
                    # 不是数据尽头！保留断点，风控解除后下次从该页续传；
                    # 连续多次被拦说明风控未解除，提示用户稍后再试。
                    _save_checkpoint(waf_blocked=True)
                    waf_n = 0
                    try:
                        with open(checkpoint_file, 'r', encoding='utf-8') as f:
                            waf_n = int(json.load(f).get('waf_blocked', 0) or 0)
                    except (OSError, ValueError, TypeError):
                        pass
                    if progress:
                        denom = max(total_est, len(texts), 50)
                        pct = 58 + min(int(len(texts) / denom * 37), 37)
                        if waf_n >= 3:
                            progress('动态流被 WAF 风控多次拦截，建议停止一段时间再试'
                                     '（断点已保存，可稍后继续）', pct)
                        else:
                            progress('动态流请求被 WAF 风控拦截（已保存断点，'
                                     '可稍后重新抓取继续）', pct)
                    log.warning('get_feeds 被腾讯 WAF 拦截（HTTP 501，第 %d 次，已抓 %d 页）：'
                                '断点已保留，风控解除后可继续；若持续拦截请稍后再试',
                                waf_n, page)
                else:
                    log.warning('get_feeds 分页失败（跳过继续，已抓 %d 页）：%s', page, e)
                    _save_checkpoint()
                break
            if not feeds:
                completed = not has_more
                if has_more:
                    report['error'] = '接口返回了空白中间页，尚未确认末页'
                    _save_checkpoint()
                break
            page += 1
            # ---- raw JSON 全量存档（含游标元数据，便于后续恢复/二次分析） ----
            try:
                with open(os.path.join(raw_dir, f'page_{page:04d}.json'),
                          'w', encoding='utf-8') as f:
                    json.dump({'attachinfo': next_attach or '', 'hasmore': has_more,
                               'feeds': feeds}, f, ensure_ascii=False)
            except OSError:
                pass

            for feed in feeds:
                _ingest(feed, texts)

            if progress:
                # 动态流总条数无法预知（接口只返回 hasmore + 游标，无总数），
                # 用调用方预估上限（total_est）平滑推进；已抓页数与条数实时精确
                denom = max(total_est, len(texts), 50)
                pct = 58 + min(int(len(texts) / denom * 37), 37)
                msg = f'获取动态流 第 {page} 页（已抓 {len(texts)} 条 / 预估 {denom} 条）'
                progress(msg, pct)
                # 终端日志：每 10 页报一次进度（避免数百页刷屏），翻页结束也报
                if page % 10 == 0 or not has_more or not next_attach:
                    log.info('get_feeds 进度: %s', msg)
            if not has_more or not next_attach:
                completed = not has_more
                if has_more:
                    report['error'] = '接口未返回下一页游标，尚未确认末页'
                    _save_checkpoint()
                break
            if next_attach in seen_cursors:
                log.warning('get_feeds 返回重复游标，停止翻页')
                report['error'] = '接口重复返回同一分页游标，尚未确认末页'
                _save_checkpoint()
                break
            seen_cursors.add(next_attach)
            cursor = next_attach
            _save_checkpoint()
            # ---- 页间限速 + 随机抖动 ----
            jitter = random.random() * (interval_ms / 4)
            time.sleep((interval_ms + jitter) / 1000.0)
            _rate_limit_wait()

        existing = merge_channels(feeds=cached_rows)
        fresh = merge_channels(feeds=texts)
        texts, changes = merge_archive(existing, fresh)
        report.update(changes)
        report['complete'] = completed and not parse_errors and not report['error']
        report['pending_pages'] = 0 if report['complete'] else 1
        if parse_errors:
            report['error'] = (report['error'] + ' ' if report['error'] else '') + f'{parse_errors} 条动态未能解析'

        try:
            if completed and not blocked and os.path.exists(checkpoint_file):
                os.remove(checkpoint_file)
        except OSError:
            pass
        log.info('get_feeds 已处理 %s 页，保留 %s 条动态，是否完整=%s', page, len(texts), report['complete'])
        return texts

    def _get_user_qzone_info(self, cookies, page_size, offset=0):
        qq = self._clean_uin(cookies.get('uin'))
        g_tk = self._bkn(cookies.get('p_skey'))
        headers = {
            'accept': '*/*',
            'accept-language': 'en-US,en;q=0.9',
            'cookie': (f"uin={cookies.get('p_uin')};skey={cookies.get('skey')};"
                       f"p_uin={cookies.get('p_uin')};pt4_token={cookies.get('pt4_token')};"
                       f"p_skey={cookies.get('p_skey')}"),
            'referer': f'https://user.qzone.qq.com/{qq}/main',
            'user-agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                           '(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36'),
        }
        params = {
            'uin': qq, 'ftype': '0', 'sort': '0', 'pos': offset, 'num': page_size,
            'replynum': '100', 'g_tk': g_tk, 'callback': '_preloadCallback',
            'code_version': '1', 'format': 'jsonp', 'need_private_comment': '1',
        }
        resp = self.session.get('https://user.qzone.qq.com/proxy/domain/taotao.qq.com/cgi-bin/'
                                'emotion_cgi_msglist_v6', headers=headers, params=params,
                                timeout=(10, 30))
        if resp.status_code in (401, 403, 429):
            raise AccessStopped('可见说说访问受限')
        resp.raise_for_status()
        raw = re.sub(r'^_preloadCallback\((.*)\);?$', r'\1', resp.text.strip(), flags=re.S)
        data = json.loads(raw)
        if not isinstance(data, dict) or 'code' not in data:
            raise ValueError('无法识别说说接口返回值')
        if str(data.get('code')) != '0':
            raise AccessStopped('可见说说接口拒绝了请求')
        return json.dumps(data, ensure_ascii=False, indent=2)

    # ---------- 图片下载 ----------
    def download_images(self, texts, pic_save_path, progress=None):
        """并发下载说说图片，返回 {远程链接: 本地文件名}。"""
        tasks = {}
        for row in texts:
            media = row[7] if len(row) > 7 and isinstance(row[7], dict) else {}
            groups = media.get('images') or [[link] for link in links(row[2])]
            for group in groups:
                candidates = [web_url(url) for url in group if web_url(url)]
                if candidates:
                    tasks.setdefault(candidates[0], candidates)
        os.makedirs(pic_save_path, exist_ok=True)
        results = {}
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = {pool.submit(self._download_one, group, pic_save_path): key
                       for key, group in tasks.items()}
            for done, future in enumerate(as_completed(futures), 1):
                name = future.result()
                if name:
                    results[futures[future]] = name
                if progress and done % 5 == 0:
                    progress(f'下载图片 {done}/{len(tasks)} 张', 90 + int(done / len(tasks) * 8))
        return results

    def _download_one(self, candidates, pic_save_path):
        stem = photo_id(candidates[0])
        for ext in ('.jpg', '.png', '.webp', '.gif', '.bmp', '.avif', '.heic'):
            cached = Path(pic_save_path) / (stem + ext)
            if cached.is_file():
                with cached.open('rb') as handle:
                    if image_extension(handle.read(32)) and not is_missing_file(cached):
                        return cached.name
        for url in candidates:
            try:
                response = self.session.get(url, headers={'Referer': 'https://user.qzone.qq.com/'},
                                            timeout=(10, 30))
                data = response.content
                ext = image_extension(data)
                if response.status_code != 200 or not ext or missing_image(data):
                    continue
                name = stem + ext
                destination = Path(pic_save_path) / name
                temp_path = None
                try:
                    with NamedTemporaryFile(dir=pic_save_path, delete=False) as tmp:
                        temp_path = Path(tmp.name)
                        tmp.write(data)
                    os.replace(temp_path, destination)
                finally:
                    if temp_path is not None:
                        temp_path.unlink(missing_ok=True)
                return name
            except (OSError, requests.RequestException):
                continue
        return None

    # ---------- 导出 ----------
    @staticmethod
    def _safe_strptime(date_str):
        date_str = str(date_str).strip()
        for fmt in ("%Y年%m月%d日 %H:%M:%S", "%Y年%m月%d日 %H:%M",
                    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(date_str, fmt)
            except ValueError:
                continue
        return datetime.min

    def save_results(self, cookies, texts, all_friends, nickname, progress=None):
        """分类、写 Excel、渲染 HTML、下载图片。返回 (结果目录, 统计 dict)。"""
        uin = self._clean_uin(cookies.get('uin'))
        user_save_path = os.path.join(Config.result_path, uin, '')
        pic_save_path = os.path.join(user_save_path, 'pic', '')
        os.makedirs(pic_save_path, exist_ok=True)

        stats = {'全部': len(texts)}

        def dump(name, data, columns):
            if not data:
                return
            # 通道三会带来第 5 列（点赞数）/第 6 列（来源），与 4 列通道合并后行宽不一致：
            # 统一补齐到最大列宽；列名多于实际数据列时截断，避免 pandas 列数不匹配报错
            max_cols = max(len(r) for r in data)
            cols = list(columns)
            if max_cols > len(cols):
                if max_cols == 5 and len(cols) == 4:
                    cols.append('点赞数')
                else:
                    cols.extend(f'列{i}' for i in range(len(cols) + 1, max_cols + 1))
            else:
                cols = cols[:max_cols]
            rows = [list(r) + [''] * (max_cols - len(r)) for r in data]
            target = Path(user_save_path) / f'{uin}_{name}.xlsx'
            with NamedTemporaryFile(suffix='.xlsx', dir=user_save_path, delete=False) as tmp:
                temp_path = Path(tmp.name)
            try:
                pd.DataFrame(rows, columns=cols).to_excel(temp_path, index=False)
                os.replace(temp_path, target)
            finally:
                temp_path.unlink(missing_ok=True)
            stats[name] = len(data)

        if progress:
            progress("保存全部消息列表...", 88)
        from gui.record_merge import merge_friend_archive
        friends = merge_friend_archive(Path(user_save_path) / f'{uin}_好友列表.xlsx', all_friends)
        dump('好友列表', friends, ['昵称', 'QQ', '空间主页'])

        if progress:
            progress("下载说说图片...", 90)
        local_map = self.download_images(texts, pic_save_path, progress)
        for item in texts:
            media = item[7] if len(item) > 7 else {}
            if isinstance(media, list):
                media = {'images': media}
            groups = media.get('images') or [[url] for url in links(item[2])]
            media['images'] = groups
            values = []
            for group in groups:
                if group:
                    name = local_map.get(group[0])
                    values.append('pic/' + name if name else group[0])
            item[2] = ','.join(values)
            item.extend([''] * (8 - len(item)))
            item[7] = json.dumps(media, ensure_ascii=False)
        dump('全部列表', texts, ['时间', '内容', '图片链接', '评论', '点赞数', '来源', '点赞者', '媒体信息'])

        leave_message, forward_message, user_message, other_message = [], [], [], []
        for item in texts:
            item_text = item[1]
            # 通道三还原条目：按第 6 列"来源"归类；老数据（无来源列）走内容关键词判断
            src = item[5] if len(item) > 5 else ''
            if src == '留言板':
                leave_message.append(item[:4])
            elif src == '自己':
                user_message.append(item[:4])
            elif src == '他人':
                other_message.append(item[:4])
            elif nickname in item_text:
                if '留言' in item_text:
                    leave_message.append(item[:4])
                elif '转发' in item_text:
                    forward_message.append(item[:4])
                else:
                    user_message.append(item[:4])
            else:
                other_message.append(item[:4])

        dump('说说列表', user_message, ['时间', '内容', '图片链接', '评论'])
        dump('转发列表', forward_message, ['时间', '内容', '图片链接', '评论'])
        dump('留言列表', leave_message, ['时间', '内容', '图片链接', '评论'])
        dump('其他列表', other_message, ['时间', '内容', '图片链接'])

        try:
            self.render_html(user_save_path + uin + '_说说列表.xlsx',
                             user_save_path + uin + '_转发列表.xlsx', cookies, uin)
        except Exception as e:
            log.warning('生成说说网页版失败（%s）', type(e).__name__)
            stats['html_error'] = True

        stats['图片'] = len([f for f in os.listdir(pic_save_path)
                             if f.lower().endswith(('.jpg', '.jpeg', '.png', '.gif'))]) \
            if os.path.exists(pic_save_path) else 0
        log.info('导出统计: %s', stats)
        return user_save_path, stats

    def render_html(self, shuoshuo_path, zhuanfa_path, cookies, uin):
        from gui.archive_html import export_html
        output = Path(Config.result_path) / uin / f'{uin}_说说网页版.html'
        export_html(uin, [shuoshuo_path, zhuanfa_path], output, self._safe_strptime)
