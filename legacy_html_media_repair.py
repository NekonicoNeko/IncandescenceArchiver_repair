#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IA 旧版 Twitter HTML 媒体补全工具（第 2 版）。

放在 archive.py 同级，从 accounts/<用户名> 目录运行：
    python ../../legacy_html_media_repair.py scan
    python ../../legacy_html_media_repair.py download
    python ../../legacy_html_media_repair.py             # 默认仅 scan，不自动下载

仅处理能够识别的旧版 Twitter HTML 页面，提取网页引用中的头像、图片、MP4。
使用该账号 wayback_snapshots/avatar、image、video 目录；与所提供 archive.py
中 _download_one_avatar/_download_one_image/_download_one_video 的命名逻辑一致。

不会修改 HTML、JSON、index.json、archive.py，亦不会修改 IA 自身 _log 状态账本。
不覆盖已存在的任何文件；下载使用临时文件并验证格式后提交。
需要已安装 requests、beautifulsoup4（IA 原有依赖）。
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
import html as html_lib
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from threading import Lock, local
from urllib.parse import parse_qs, urlparse, urlunparse

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:
    print('[错误] 需要 requests 和 beautifulsoup4：python -m pip install requests beautifulsoup4')
    raise SystemExit(2)

IMAGE_EXTS = {'.jpg', '.jpeg', '.png', '.gif', '.webp'}
WAYBACK_RE = re.compile(r'https?://web\.archive\.org/web/(\d{6,14})(?:[a-z]{2}_)?/(https?://.+)', re.I)
PROFILE_RE = re.compile(r'/profile_images/(\d+)/', re.I)
VIDEO_KEY_RE = re.compile(r'(?:amplify_video|ext_tw_video)[/_](\d+)|tweet_video[/_]([A-Za-z0-9_-]+)', re.I)
HTML_TS_RE = re.compile(r'^(\d{14})_')
IMG_NEW_RE = re.compile(r'_media_([A-Za-z0-9_\-]+?)_(?:jpg|png|gif|webp|jpeg)\.(?:jpg|png|gif|webp|jpeg)$', re.I)
IMG_OLD_RE = re.compile(r'_media_([A-Za-z0-9_\-]+?)\.(?:jpg|png|gif|webp|jpeg)$', re.I)

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36',
    'Referer': 'https://web.archive.org/',
}
THREAD = local()
PRINT_LOCK = Lock()


@dataclass
class Item:
    kind: str
    key: str
    url: str
    filename: str
    snapshot_ts: str
    source_htmls: set[str] = field(default_factory=set)
    urls: set[str] = field(default_factory=set)
    wb_timestamps: set[str] = field(default_factory=set)
    state: str = 'missing'
    reason: str = ''


def log(message: str) -> None:
    with PRINT_LOCK:
        print(message, flush=True)


def native_filename(kind: str, url: str, snapshot_ts: str, key: str = '') -> str:
    """对齐 archive.py 的 fetch-media / convert 媒体文件命名逻辑。"""
    if kind == 'avatar':
        ext = os.path.splitext(urlparse(url).path)[1].lower()
        if ext not in IMAGE_EXTS:
            ext = '.jpg'
        return f'avatar_{key}{ext}'
    parsed = urlparse(url)
    base = re.sub(r'[^\w\-_.]', '_', (parsed.netloc + parsed.path).strip('/'))[:120]
    if kind == 'image':
        if not base.lower().endswith(tuple(IMAGE_EXTS)):
            ext = os.path.splitext(parsed.path)[1].lower()
            if ext not in IMAGE_EXTS:
                ext = '.jpg'
            base += ext
    else:
        if not base.lower().endswith('.mp4'):
            base += '.mp4'
    return f'{snapshot_ts}_{base}'


def normalize_reference(value: str) -> tuple[str, str, str]:
    """返回原站 URL、Wayback 时间、Wayback 原始 URL（均仅允许 Twitter CDN）。"""
    raw = html_lib.unescape((value or '').strip()).replace('\\/', '/')
    if raw.startswith('//'):
        raw = 'https:' + raw
    # 旧版推特图片常带 :large / :orig 尾缀；与图片格式无关。
    if re.search(r':(?:large|orig|small|medium|thumb)$', raw, re.I):
        raw = raw.rsplit(':', 1)[0]
    wb_time = ''
    wb_url = ''
    match = WAYBACK_RE.match(raw)
    if match:
        wb_time, wb_url = match.group(1), raw
        raw = match.group(2)
    parsed = urlparse(raw)
    if parsed.scheme not in ('http', 'https') or parsed.hostname not in ('pbs.twimg.com', 'video.twimg.com'):
        return '', '', ''
    # 仅保存 Twitter CDN 原路径，避免混入 fragment 等无关字段。
    normalized = urlunparse(parsed._replace(scheme='https', fragment=''))
    return normalized, wb_time, wb_url


def media_image_key(url: str) -> str:
    parsed = urlparse(url)
    if parsed.hostname != 'pbs.twimg.com':
        return ''
    m = re.search(r'^/media/([A-Za-z0-9_-]+?)(?:\.(?:jpg|png|gif|webp|jpeg))?$', parsed.path, re.I)
    return m.group(1) if m else ''


def video_key(url: str) -> str:
    m = VIDEO_KEY_RE.search(url)
    return (m.group(1) or m.group(2)) if m else url


def canonical_image_url(url: str) -> str:
    """把 ?format=png 形式归一化，以符合 IA 文件名和图片 basename 索引。"""
    parsed = urlparse(url)
    fmt = (parse_qs(parsed.query).get('format') or [''])[0].lower()
    if parsed.hostname == 'pbs.twimg.com' and re.fullmatch(r'/media/[A-Za-z0-9_-]+', parsed.path) and ('.' + fmt) in IMAGE_EXTS:
        return urlunparse(parsed._replace(path=parsed.path + '.' + fmt, query=''))
    # query 不参加文件名；优先沿用有扩展名的原始路径。
    return urlunparse(parsed._replace(query=''))


def is_legacy(soup: BeautifulSoup) -> bool:
    if soup.select_one('#nonjsonview, #jsonview'):
        return False
    return bool(soup.select_one('div.tweet[data-tweet-id]') and soup.select_one('p.js-tweet-text'))


def scan_one_html(path: Path) -> tuple[bool, list[tuple[str, str, str, str]]]:
    """每个结果：(kind, key, normalized_url, wayback_timestamp)。"""
    try:
        text = path.read_text(encoding='utf-8-sig', errors='replace')
    except OSError as exc:
        log(f'[读取失败] {path.name}: {exc}')
        return False, []
    if 'js-tweet-text' not in text or 'data-tweet-id' not in text:
        return False, []
    soup = BeautifulSoup(text, 'html.parser')
    if not is_legacy(soup):
        return False, []
    found: dict[tuple[str, str, str], tuple[str, str, str, str]] = {}
    # 只读取可信标签和属性，不抓 JavaScript、全站 hashflag、CSS、表情图标等。
    supported = ('img', 'a', 'video', 'source', 'div', 'meta', 'span')
    attributes = ('src', 'href', 'poster', 'data-url', 'data-resolved-url-large',
                  'data-image-url', 'data-video-url', 'data-playable-media-url', 'content')
    for tag in soup.find_all(supported):
        for attr in attributes:
            raw = tag.get(attr)
            if not isinstance(raw, str):
                continue
            if 'pbs.twimg.com/' not in raw and 'video.twimg.com/' not in raw:
                continue
            norm, wb_ts, _wb = normalize_reference(raw)
            if not norm:
                continue
            parsed = urlparse(norm)
            kind, key = '', ''
            if parsed.hostname == 'pbs.twimg.com' and '/profile_images/' in parsed.path:
                m = PROFILE_RE.search(parsed.path)
                kind, key = 'avatar', (m.group(1) if m else '')
            elif parsed.hostname == 'pbs.twimg.com' and parsed.path.startswith('/media/'):
                norm = canonical_image_url(norm)
                kind, key = 'image', media_image_key(norm)
            elif parsed.hostname == 'video.twimg.com' and parsed.path.lower().endswith('.mp4'):
                kind, key = 'video', video_key(norm)
            if kind and key:
                identity = (kind, key, norm)
                # 同一资源可能在 data-url 中带 Wayback 时间，也在
                # data-resolved-url-large 中只有原站直链；不能被后者冲掉。
                if identity not in found or (wb_ts and not found[identity][3]):
                    found[identity] = (kind, key, norm, wb_ts)
    return True, list(found.values())


def local_index(media_root: Path) -> dict[str, set[str]]:
    indices: dict[str, set[str]] = defaultdict(set)
    for kind, folder in (('avatar', 'avatar'), ('image', 'image'), ('video', 'video')):
        dirpath = media_root / folder
        if not dirpath.is_dir():
            continue
        for file in dirpath.iterdir():
            if not file.is_file() or file.stat().st_size <= 0:
                continue
            name = file.name
            if kind == 'avatar':
                m = re.fullmatch(r'avatar_(\d+)\.(?:jpg|png|gif|webp|jpeg)', name, re.I)
                if m:
                    indices[kind].add(m.group(1))
            elif kind == 'image':
                m = IMG_NEW_RE.search(name) or IMG_OLD_RE.search(name)
                if m:
                    indices[kind].add(m.group(1))
            else:
                k = video_key(name)
                if k != name:
                    indices[kind].add(k)
                # 没有标准 key 的视频也按完整文件名跳过。
                indices['video_file'].add(name)
    return indices


def collect(media_root: Path, only_file: str | None = None) -> tuple[list[Item], int, int]:
    html_dir = media_root / 'html'
    if not html_dir.is_dir():
        raise FileNotFoundError(f'缺少 HTML 目录：{html_dir}')
    paths = sorted(html_dir.glob('*.html'))
    if only_file:
        paths = [p for p in paths if p.name == Path(only_file).name]
        if not paths:
            raise FileNotFoundError(f'找不到指定 HTML：{only_file}')

    grouped: dict[tuple[str, str], Item] = {}
    legacy_count = 0
    for n, path in enumerate(paths, 1):
        legacy, resources = scan_one_html(path)
        if not legacy:
            continue
        legacy_count += 1
        ts_match = HTML_TS_RE.match(path.name)
        file_ts = ts_match.group(1) if ts_match else ''
        for kind, key, url, wayback_ts in resources:
            identity = (kind, key)
            item = grouped.get(identity)
            if not item:
                if not file_ts and kind != 'avatar':
                    log(f'[跳过] {path.name}: 无法从文件名取得 14 位时间戳，避免错误命名')
                    continue
                item = Item(kind, key, url, native_filename(kind, url, file_ts, key), file_ts)
                grouped[identity] = item
            item.source_htmls.add(path.name)
            item.urls.add(url)
            if wayback_ts:
                item.wb_timestamps.add(wayback_ts)
        if n % 500 == 0:
            log(f'  已扫描 {n}/{len(paths)} 份 HTML；识别旧版 {legacy_count} 份')

    # 同一视频的多个分辨率变体应优先选最高清晰度，并使用其准确 URL 命名。
    for item in grouped.values():
        if item.kind == 'video':
            def resolution(u: str) -> int:
                m = re.search(r'/(\d{2,4})x(\d{2,4})/', u)
                return int(m.group(1)) * int(m.group(2)) if m else 0
            selected = max(sorted(item.urls), key=resolution)
            item.url = selected
            item.filename = native_filename('video', selected, item.snapshot_ts)
    index = local_index(media_root)
    for item in grouped.values():
        if item.key in index.get(item.kind, set()):
            item.state = 'exists'
        elif (media_root / item.kind / item.filename).exists():
            item.state = 'conflict'
            item.reason = '目标文件已存在，但未通过有效本地媒体索引检查；为保护原文件不覆盖'
        else:
            item.state = 'missing'
    return sorted(grouped.values(), key=lambda x: (x.kind, x.key)), len(paths), legacy_count


def candidate_urls(item: Item, proxy_base: str = '') -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()
    def add(url: str) -> None:
        if url and url not in seen:
            seen.add(url)
            candidates.append(url)
    def proxied(url: str) -> str:
        return f"{proxy_base.rstrip('/')}/{urlparse(url).netloc}{urlparse(url).path}" + (('?' + urlparse(url).query) if urlparse(url).query else '') if proxy_base else url

    urls = sorted(item.urls)
    if item.kind == 'avatar':
        # 与 IA 原逻辑一致：头像 pid 无论哪个页面引用，只生成一个 avatar_{pid}.{ext}。
        pool = os.environ.get('AVATAR_POOL_BASE', 'https://twitterarchiver.github.io/home/avatars').rstrip('/')
        if pool:
            ext = Path(item.filename).suffix
            add(f'{pool}/avatar_{item.key}{ext}')
            if ext != '.jpg':
                add(f'{pool}/avatar_{item.key}.jpg')
        # 优先旧版 data-resolved-url-large 里的清晰头像。
        urls.sort(key=lambda x: (0 if '_400x400.' in x else 1 if '_bigger.' in x else 2, x))
        for url in urls:
            if '_normal.' in url:
                add(proxied(url.replace('_normal.', '_400x400.')))
                add(proxied(url.replace('_normal.', '_bigger.')))
            add(proxied(url))
    elif item.kind == 'image':
        for url in urls:
            add(proxied(url))
            parsed = urlparse(url)
            ext = Path(parsed.path).suffix.lower()
            if ext in IMAGE_EXTS:
                path_no_ext = parsed.path[:-len(ext)]
                for quality in ('orig', 'large'):
                    add(proxied(urlunparse(parsed._replace(path=path_no_ext,
                              query=f'format={ext[1:]}&name={quality}'))))
    else:
        # 多画质时先试分辨率高的 variant。
        def resolution(u: str) -> int:
            m = re.search(r'/(\d{2,4})x(\d{2,4})/', u)
            return int(m.group(1)) * int(m.group(2)) if m else 0
        for url in sorted(urls, key=resolution, reverse=True):
            add(proxied(url))

    # 和 IA 一样通过 Wayback 历史媒体 URL 回退；优先 HTML 内真实回放时间。
    times = sorted(item.wb_timestamps, reverse=True)
    if item.snapshot_ts and item.snapshot_ts not in times:
        times.append(item.snapshot_ts)
    for ts in times:
        for url in urls:
            for modifier in ('im_', 'if_', ''):
                add(f'https://web.archive.org/web/{ts}{modifier}/{url}')
    return candidates


def signature_kind(data: bytes) -> str:
    if data.startswith(b'\xff\xd8\xff'):
        return '.jpg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return '.png'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return '.gif'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return '.webp'
    if len(data) >= 12 and data[4:8] == b'ftyp':
        return '.mp4'
    return ''


def get_session() -> requests.Session:
    session = getattr(THREAD, 'session', None)
    if session is None:
        session = requests.Session()
        session.headers.update(HEADERS)
        THREAD.session = session
    return session


def safe_commit(temp_path: Path, dest: Path) -> bool:
    """不覆盖式提交；Windows/NTFS 支持硬链接。若不支持，使用 O_EXCL 回退。"""
    try:
        os.link(temp_path, dest)
        return True
    except FileExistsError:
        return False
    except OSError:
        # 回退方案：独占创建，确保已有内容绝不被覆盖。
        try:
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        except FileExistsError:
            return False
        try:
            with os.fdopen(fd, 'wb') as dst, temp_path.open('rb') as src:
                shutil.copyfileobj(src, dst, 1024 * 256)
                dst.flush()
                os.fsync(dst.fileno())
        except BaseException:
            try:
                dest.unlink()
            except OSError:
                pass
            raise
        return True


def download_one(item: Item, media_root: Path, proxy: str = '') -> tuple[str, str]:
    dest_dir = media_root / item.kind
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / item.filename
    if dest.exists():
        return 'conflict', '目标已存在；未覆盖'

    last_error = '无有效下载地址'
    for i, url in enumerate(candidate_urls(item, proxy), 1):
        temp_path: Path | None = None
        try:
            response = get_session().get(url, stream=True, timeout=(7, 50), allow_redirects=True)
            try:
                response.raise_for_status()
                # 阻止第三方跳转意外下载非推特资源；共享头像池是唯一白名单外域。
                final_host = (urlparse(response.url).hostname or '').lower()
                pool_host = (urlparse(os.environ.get('AVATAR_POOL_BASE', 'https://twitterarchiver.github.io/home/avatars')).hostname or '').lower()
                allowed_hosts = {'pbs.twimg.com', 'video.twimg.com', 'web.archive.org'}
                if proxy:
                    allowed_hosts.add((urlparse(proxy).hostname or '').lower())
                if item.kind == 'avatar' and pool_host:
                    allowed_hosts.add(pool_host)
                if final_host not in allowed_hosts:
                    raise ValueError(f'跳转到非预期域名 {final_host}')

                content_length = response.headers.get('Content-Length', '')
                limit = 600 * 1024 * 1024 if item.kind == 'video' else 60 * 1024 * 1024
                if content_length.isdigit() and int(content_length) > limit:
                    raise ValueError('文件超过安全下载体积上限')
                fd, tmp = tempfile.mkstemp(prefix='.legacy_media_', suffix='.part', dir=dest_dir)
                temp_path = Path(tmp)
                size = 0
                head = b''
                with os.fdopen(fd, 'wb') as out:
                    for chunk in response.iter_content(chunk_size=1024 * 128):
                        if not chunk:
                            continue
                        size += len(chunk)
                        if size > limit:
                            raise ValueError('下载体积超过上限')
                        if len(head) < 32:
                            head += chunk[:32-len(head)]
                        out.write(chunk)
                    out.flush()
                    os.fsync(out.fileno())

                fmt = signature_kind(head)
                expected_ext = Path(item.filename).suffix.lower()
                if fmt == '.mp4' and item.kind == 'video':
                    pass
                elif fmt in IMAGE_EXTS and item.kind in ('image', 'avatar'):
                    # 避免文件名写成 png 但实际下载成 jpg 的格式错配。
                    if expected_ext not in (fmt, '.jpeg' if fmt == '.jpg' else fmt):
                        raise ValueError(f'媒体格式不一致：文件名 {expected_ext}，内容 {fmt}')
                else:
                    raise ValueError('返回内容不是有效图像/MP4（可能是 Wayback 错误页面）')
                if size <= 16:
                    raise ValueError('文件过小')
                if not safe_commit(temp_path, dest):
                    return 'conflict', '下载期间已有其他程序建立同名文件；未覆盖'
                return 'downloaded', f'{size} 字节；来源 {url}'
            finally:
                response.close()
        except (requests.RequestException, OSError, ValueError) as exc:
            last_error = f'候选 {i}: {type(exc).__name__}: {exc}'
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass
    return 'failed', last_error


def save_report(media_root: Path, items: list[Item], totals: Counter, scanned: int, legacy: int) -> Path:
    folder = media_root / '_log'
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    path = folder / f'legacy_html_media_repair_{stamp}.txt'
    with path.open('w', encoding='utf-8') as out:
        out.write(f'IA 旧版 HTML 媒体补全报告\n扫描HTML：{scanned}；旧版HTML：{legacy}\n')
        out.write('统计：' + '；'.join(f'{k}={v}' for k, v in sorted(totals.items())) + '\n\n')
        for item in items:
            srcs = ', '.join(sorted(item.source_htmls))
            out.write(f'[{item.state}] {item.kind} {item.key} → {item.kind}/{item.filename}\n')
            out.write(f'  原始地址：{item.url}\n  来源HTML：{srcs}\n')
            if item.reason:
                out.write(f'  详情：{item.reason}\n')
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='扫描旧版 Twitter HTML，补齐 IA avatar/image/video 媒体；不改 HTML、JSON')
    parser.add_argument('command', nargs='?', choices=('scan', 'download'), default='scan', help='scan 只扫描（默认）；download 扫描并补下载缺失文件')
    parser.add_argument('--root', type=Path, default=Path.cwd(), help='账号目录，默认当前工作目录')
    parser.add_argument('--file', help='只处理指定 HTML 文件名（用于小规模测试）')
    parser.add_argument('--workers', type=int, default=3, help='并发下载数，默认 3')
    args = parser.parse_args(argv)
    if args.workers < 1 or args.workers > 16:
        parser.error('--workers 范围为 1～16')
    media_root = args.root.expanduser().resolve() / 'wayback_snapshots'
    try:
        items, total_scanned, legacy_count = collect(media_root, args.file)
    except (OSError, ValueError) as exc:
        log(f'[错误] {exc}')
        return 2

    counts = Counter(item.state for item in items)
    by_kind = Counter(item.kind for item in items)
    log(f'[扫描] HTML {total_scanned} 份；旧版 Twitter HTML {legacy_count} 份')
    log(f'[媒体] 头像 {by_kind["avatar"]}；图片 {by_kind["image"]}；视频 {by_kind["video"]}')
    log(f'[状态] 本地已有 {counts["exists"]}；缺失 {counts["missing"]}；目标冲突 {counts["conflict"]}')
    for item in items:
        if item.state == 'missing':
            log(f'[缺失] {item.kind}/{item.filename} <- {item.url}')
        elif item.state == 'conflict':
            log(f'[冲突] {item.kind}/{item.filename}: {item.reason}')

    if args.command != 'scan':
        pending = [item for item in items if item.state == 'missing']
        if pending:
            log(f'[下载] 开始补齐 {len(pending)} 项（并发 {args.workers}），不覆盖已有文件')
            proxy = os.environ.get('TWITTER_PROXY_BASE', '').strip()
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                futures = {pool.submit(download_one, item, media_root, proxy): item for item in pending}
                for future in as_completed(futures):
                    item = futures[future]
                    try:
                        state, reason = future.result()
                    except Exception as exc:
                        state, reason = 'failed', f'未预期异常：{type(exc).__name__}: {exc}'
                    item.state, item.reason = state, reason
                    glyph = {'downloaded': '成功', 'conflict': '跳过', 'failed': '失败'}.get(state, state)
                    log(f'[{glyph}] {item.kind}/{item.filename}: {reason}')

    totals = Counter(item.state for item in items)
    report = save_report(media_root, items, totals, total_scanned, legacy_count)
    log('[完成] ' + '；'.join(f'{k} {v}' for k, v in sorted(totals.items())))
    log(f'[报告] {report}')
    log('说明：本工具不修改 HTML/JSON/index.json。下载后可运行 build-index 刷新索引；')
    log('      但旧版 HTML 内仍是 Wayback 图片 src，Reader 若直接读取该 src，纯离线仍需运行时映射。')
    return 1 if totals['failed'] or totals['conflict'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
