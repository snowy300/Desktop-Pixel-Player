"""Клиент SoundCloud: поиск и ссылки на воспроизведение.

Официальный api.soundcloud.com гео-блокирован для России (CloudFront
отдаёт 403 «block access from your country»), поэтому используем тот же
endpoint, что и сам сайт, — api-v2.soundcloud.com — с client_id,
который сайт раздаёт в своих JS-бандлах.

Клиент_id добывается тремя способами по очереди:
  1. мобильный сайт m.soundcloud.com (с твоего IP он доступен);
  2. виджет w.soundcloud.com;
  3. главный сайт напрямую по реальным IP из DoH (обход подменённого DNS).

Найденный ключ кэшируется в ~/.music_player/soundcloud_client_id;
при 401/403 поиск автоматически обновляет ключ и повторяет запрос.

Тяжёлая часть (поиск, резолв transcoding'ов, HLS, Range-загрузка,
обложки) может выполняться Rust-расширением `pixel_core` (см. rust/).
Оно опционально: если не собрано, работает чистая Python-реализация,
а поведение и сигналы не меняются. Форсировать Python можно
переменной окружения PIXEL_SC_BACKEND=python.
"""

import json
import os
import re
import socket
import ssl
import time
import http.client
import urllib.parse
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed

from PySide6.QtCore import QObject, Signal

# Опциональный Rust-бэкенд. Ловим Exception, а не только ImportError:
# расширение может быть собрано под другую версию Python/ABI.
try:
    import pixel_core as _pixel_core
except Exception:
    _pixel_core = None

_BACKEND = os.environ.get("PIXEL_SC_BACKEND", "auto").strip().lower()
USE_RUST = _pixel_core is not None and _BACKEND != "python"

UA_DESKTOP = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
UA_MOBILE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)

DATA_DIR = os.path.join(os.path.expanduser("~"), ".music_player")
CID_FILE = os.path.join(DATA_DIR, "soundcloud_client_id")
ART_DIR = os.path.join(DATA_DIR, "cache_sc")
AUDIO_DIR = os.path.join(ART_DIR, "audio")   # кэш скачанных треков
CACHE_MAX_BYTES = 700 * 1024 * 1024          # лимит кэша аудио (LRU вытесняет старое)
CID_MAX_AGE = 3600 * 12          # ключ перечитываем не чаще раза в 12 часов

# client_id / clientId в JS-бандлах сайта
_CID_RE = re.compile(r'client_?id["\']?\s*[:=]\s*["\']([0-9a-zA-Z]{15,64})["\']', re.I)


# ============================ сеть ============================
def _http_get(url, ua=UA_DESKTOP, timeout=15, tries=2):
    """GET -> (status, bytes). HTTP-ошибки не повторяем, сетевые — да."""
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": ua, "Accept": "*/*"}
            )
            with urllib.request.urlopen(
                req, timeout=timeout, context=ssl.create_default_context()
            ) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, (e.read(400) if e.fp else b"")
        except Exception as e:
            last = e
            if i + 1 < tries:
                time.sleep(1.0)
    return 0, str(last or "timeout").encode()


def _https_raw_get(ip, host, path, timeout=15):
    """GET напрямую по IP с корректным SNI (для сайтов с подменённым DNS)."""
    ctx = ssl.create_default_context()
    ssock = None
    try:
        raw = socket.create_connection((ip, timeout), timeout=timeout)
        ssock = ctx.wrap_socket(raw, server_hostname=host)
        req = (
            f"GET {path} HTTP/1.0\r\nHost: {host}\r\n"
            f"User-Agent: {UA_DESKTOP}\r\nAccept: text/html\r\n\r\n"
        )
        ssock.sendall(req.encode())
        data = b""
        while True:
            chunk = ssock.recv(65536)
            if not chunk:
                break
            data += chunk
            if len(data) > 3_000_000:
                break
        head, sep, body = data.partition(b"\r\n\r\n")
        if not sep:
            return None
        if int(head.split(b" ")[1]) != 200:
            return None
        return body.decode("utf-8", "replace")
    except Exception:
        return None
    finally:
        if ssock is not None:
            try:
                ssock.close()
            except Exception:
                pass


# ============================ client_id ============================
def _load_cached_cid():
    try:
        if time.time() - os.path.getmtime(CID_FILE) > CID_MAX_AGE:
            return None
        with open(CID_FILE, encoding="utf-8") as f:
            v = f.read().strip()
        return v or None
    except OSError:
        return None


def _save_cid(cid):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(CID_FILE, "w", encoding="utf-8") as f:
            f.write(cid)
    except OSError:
        pass


def _scan_for_cid(text):
    m = _CID_RE.search(text)
    return m.group(1) if m else None


def _scan_js_urls(urls, ua):
    for u in sorted(set(urls)):
        st, js = _http_get(u, ua=ua, timeout=15, tries=2)
        if st == 200:
            cid = _scan_for_cid(js.decode("utf-8", "replace"))
            if cid:
                return cid
    return None


def _discover_mobile():
    """Мобильный сайт SoundCloud — доступен с российского IP."""
    st, html = _http_get("https://m.soundcloud.com", ua=UA_MOBILE, timeout=15)
    if st != 200:
        return None
    page = html.decode("utf-8", "replace")
    cid = _scan_for_cid(page)
    if cid:
        return cid
    urls = []
    for u in re.findall(r'src="([^"]+\.js[^"]*)"', page):
        if u.startswith("http"):
            urls.append(u)
        elif u.startswith("/"):
            urls.append("https://m.soundcloud.com" + u)
    return _scan_js_urls(urls, UA_MOBILE)


def _discover_widget():
    """Виджет SoundCloud (w.soundcloud.com) — его скрипты отдаются открыто."""
    st, html = _http_get(
        "https://w.soundcloud.com/player/?url=https://soundcloud.com/forss/flickermood",
        timeout=15,
    )
    if st != 200:
        return None
    urls = re.findall(r'src="(https?://[^"]+\.js[^"]*)"',
                      html.decode("utf-8", "replace"))
    return _scan_js_urls(urls, UA_DESKTOP)


def _discover_desktop():
    """Главный сайт по реальным IP из DoH (обход подменённого DNS)."""
    st, body = _http_get(
        "https://dns.google/resolve?name=soundcloud.com&type=A",
        timeout=10, tries=1,
    )
    if st != 200:
        return None
    try:
        ips = [a["data"] for a in json.loads(body).get("Answer", [])
               if a.get("type") == 1]
    except Exception:
        return None
    for ip in ips[:3]:
        page = _https_raw_get(ip, "soundcloud.com", "/")
        if not page:
            continue
        cid = _scan_for_cid(page)
        if cid:
            return cid
        assets = set(re.findall(r'(https://a-v2\.sndcdn\.com/assets/[^"\']+\.js)', page))
        assets |= {"https://a-v2.sndcdn.com" + m
                   for m in re.findall(r'"(/assets/[^"\']+\.js)"', page)}
        cid = _scan_js_urls(assets, UA_DESKTOP)
        if cid:
            return cid
    return None


def discover_client_id(force=False):
    """Находит рабочий client_id (с кэшем). None — если не вышло."""
    if not force:
        cid = _load_cached_cid()
        if cid:
            return cid
    for fn in (_discover_mobile, _discover_widget, _discover_desktop):
        try:
            cid = fn()
        except Exception:
            cid = None
        if cid:
            _save_cid(cid)
            return cid
    return None


# ============================ данные ============================
def _track_dict(t):
    user = t.get("user") or {}
    return {
        "id": t.get("id"),
        "title": t.get("title") or "Без названия",
        "artist": user.get("username") or "",
        "duration": t.get("duration") or 0,          # мс
        "artwork": t.get("artwork_url") or user.get("avatar_url"),
        "permalink": t.get("permalink_url") or "",
    }


def _big_artwork_url(url):
    """SoundCloud отдаёт обложку вариантом «-large» — это 100×100.

    При показе обложки 360×360 такой файл размывается. У CDN есть
    настоящий хайрез «-t500x500» — подменяем суффикс (работает и для
    аватаров authors-…-large.jpg).
    """
    if not url:
        return url
    new, n = re.subn(r"-large(\.\w+)$", r"-t500x500\1", url)
    return new if n else url


# ==================== скачивание аудио ====================
# Важно: CDN SoundCloud отдаёт тело обычного GET только в пределах первого
# TCP-флайта (~16 КБ), дальше соединение «замерзает» навсегда (проверено
# на этом IP). Поэтому файлы качаем Range-кусками по 16 КБ: каждый кусок —
# новое соединение, все они летят мгновенно (~200 КБ/с суммарно).
_RANGE_CHUNK = 16384


def _range_get(url, a, b, timeout=20, tries=5):
    """GET одного Range-куска: (status, тело, Content-Length).

    Сеть ретраим, HTTP-ошибки — нет. status=200 с телом целиком означает,
    что сервер проигнорировал Range (так делает playback-хост SoundCloud).
    """
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA_DESKTOP,
                "Range": f"bytes={a}-{b}",
            })
            with urllib.request.urlopen(
                req, timeout=timeout, context=ssl.create_default_context()
            ) as r:
                body = r.read()
                try:
                    clen = int(r.headers.get("Content-Length") or 0)
                except Exception:
                    clen = 0
                return r.status, body, clen
        except urllib.error.HTTPError as e:
            if e.code in (400, 403, 404, 410):
                raise
            last = e
        except Exception as e:
            last = e
        time.sleep(0.6 * (i + 1))
    raise RuntimeError(f"обрыв связи при скачивании: {last}")


def _full_get(url, timeout=30, tries=3):
    """Запасная загрузка одним соединением, без Range.

    Выручает, когда CDN не отвечает на TLS-хендшейк у множества
    параллельных Range-запросов (такое бывает с playback-хостом SC).
    """
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": UA_DESKTOP, "Accept": "*/*"})
            with urllib.request.urlopen(
                    req, timeout=timeout, context=ssl.create_default_context()
            ) as r:
                return r.read()
        except Exception as e:
            last = e
            if i + 1 < tries:
                time.sleep(1.0 * (i + 1))
    raise RuntimeError(f"не удалось скачать файл целиком: {last}")


def _head_len(url):
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": UA_DESKTOP}, method="HEAD"
        )
        with urllib.request.urlopen(
            req, timeout=12, context=ssl.create_default_context()
        ) as r:
            return int(r.headers.get("Content-Length") or 0)
    except Exception:
        return 0


def _chunked_get(url, on_chunk=None):
    """Скачивает файл целиком Range-кусками по 16 КБ (параллельно).

    on_chunk(bytes_done, total) — прогресс (total=0, если размер неизвестен).
    """
    total = _head_len(url)
    if total > 0:
        spans = [
            (a, min(a + _RANGE_CHUNK - 1, total - 1))
            for a in range(0, total, _RANGE_CHUNK)
        ]

        def fetch(span):
            _, data, _ = _range_get(url, *span)
            if not data:
                raise RuntimeError("пустой кусок данных")
            return data

        try:
            parts, done = [], 0
            # 3 потока вместо 6: меньше одновременных TLS-хендшейков,
            # CDN реже сбрасывает соединения.
            with ThreadPoolExecutor(max_workers=3) as ex:
                for data in ex.map(fetch, spans):
                    parts.append(data)
                    done += len(data)
                    if on_chunk:
                        on_chunk(done, total)
            blob = b"".join(parts)
            if len(blob) != total:
                raise RuntimeError(f"скачано {len(blob)} из {total} байт")
            return blob
        except Exception:
            # запасной путь: один запрос без Range
            data = _full_get(url)
            if on_chunk:
                on_chunk(len(data), len(data))
            return data
    # без Content-Length — кусками Range; если сервер Range игнорирует
    # (200 + тело целиком), берём это тело и заканчиваем: иначе каждый
    # «куск» был бы файлом с начала и цикл не замкнулся бы никогда
    parts, done = [], 0
    try:
        while True:
            status, data, clen = _range_get(url, done, done + _RANGE_CHUNK - 1)
            if not data:
                break
            parts.append(data)
            done += len(data)
            if on_chunk:
                on_chunk(done, clen if status != 206 else 0)
            if status != 206 or len(data) < _RANGE_CHUNK:
                break
        return b"".join(parts)
    except Exception:
        data = _full_get(url)
        if on_chunk:
            on_chunk(len(data), len(data))
        return data


def _segment_get(url, timeout=30, tries=4):
    """Один HLS-сегмент / плейлист: обычный GET с ретраями.

    Сегменты и так небольшие, а Range-куски внутри каждого из них давали
    сотни одновременных TLS-хендшейков и таймауты на CDN SoundCloud.
    """
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": UA_DESKTOP, "Accept": "*/*"})
            with urllib.request.urlopen(
                    req, timeout=timeout, context=ssl.create_default_context()
            ) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (400, 403, 404, 410):
                raise
            last = e
        except Exception as e:
            last = e
        if i + 1 < tries:
            time.sleep(0.8 * (i + 1))
    raise RuntimeError(f"не удалось скачать сегмент: {last}")


def _pick_variant(text, base_url):
    """Из мастер-плейлиста (EXT-X-STREAM-INF) выбирает лучший вариант."""
    base = base_url.rsplit("/", 1)[0] + "/"
    best_u, best_bw, bw = None, -1, -1
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-STREAM-INF:"):
            m = re.search(r"BANDWIDTH=(\d+)", line)
            bw = int(m.group(1)) if m else -1
        elif line and not line.startswith("#"):
            if bw > best_bw:
                best_bw, best_u = bw, (line if line.startswith("http")
                                       else base + line)
            bw = -1
    return best_u


def _download_hls(m3u8_url, on_piece=None):
    """Скачивает HLS-плейлист: init-сегмент + все куски, склеивает.

    Плейлисты с #EXT-X-KEY (DRM: FairPlay/Widevine) не проиграть —
    честно сообщаем об этом. Склеенный mp3/m4a локально играет нормально.
    Проверено: порядок сегментов сохраняется, длительность совпадает.
    """
    # мастер-плейлист (EXT-X-STREAM-INF) → спускаемся к медиа-плейлисту
    for _ in range(3):
        text = _segment_get(m3u8_url).decode("utf-8", "replace")
        if not text.startswith("#EXTM3U"):
            raise RuntimeError("сервер прислал не плейлист (возможно, устарел запрос)")
        if "#EXT-X-STREAM-INF" not in text:
            break
        variant = _pick_variant(text, m3u8_url)
        if not variant:
            raise RuntimeError("пустой плейлист SoundCloud")
        m3u8_url = variant
    for line in text.splitlines():
        if line.startswith("#EXT-X-KEY:") and "METHOD=NONE" not in line:
            raise RuntimeError("трек защищён DRM — прослушивание недоступно")
    base = m3u8_url.rsplit("/", 1)[0] + "/"
    urls = []
    m = re.search(r'#EXT-X-MAP:URI="([^"]+)"', text)
    has_init = bool(m)
    if m:
        u = m.group(1)
        urls.append(u if u.startswith("http") else base + u)
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            urls.append(line if line.startswith("http") else base + line)
    if not urls:
        raise RuntimeError("пустой плейлист SoundCloud")

    parts = [None] * len(urls)
    done = 0
    # Сегменты качаем последовательно: параллельные запросы к playback-хосту
    # SoundCloud сбрасываются (WinError 10054 / handshake timeout).
    with ThreadPoolExecutor(max_workers=1) as ex:
        futs = {ex.submit(_segment_get, u): i for i, u in enumerate(urls)}
        for fut in as_completed(futs):
            parts[futs[fut]] = fut.result()
            done += 1
            if on_piece:
                on_piece(done, len(urls))
    return b"".join(parts), (".m4a" if has_init else ".mp3")


def _cache_find(track_id):
    """Есть ли уже скачанный трек в кэше — возвращает путь или None."""
    if not os.path.isdir(AUDIO_DIR):
        return None
    for name in os.listdir(AUDIO_DIR):
        if name.endswith(".part"):
            continue
        if name == f"{track_id}.m4a" or name == f"{track_id}.mp3" \
                or name.startswith(f"{track_id}."):
            return os.path.join(AUDIO_DIR, name)
    return None


def _cache_save(track_id, data, ext):
    """Атомарно кладёт файл в кэш и подрезает кэш по лимиту."""
    os.makedirs(AUDIO_DIR, exist_ok=True)
    path = os.path.join(AUDIO_DIR, f"{track_id}{ext}")
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    _prune_audio_cache()
    return path


def _prune_audio_cache():
    """LRU: при превышении лимита удаляет самые старые скачанные треки."""
    try:
        entries = []
        for name in os.listdir(AUDIO_DIR):
            p = os.path.join(AUDIO_DIR, name)
            if name.endswith(".part") or not os.path.isfile(p):
                continue
            entries.append((os.path.getmtime(p), os.path.getsize(p), p))
        total = sum(size for _, size, _ in entries)
        if total <= CACHE_MAX_BYTES:
            return
        entries.sort()   # старые в начале
        for _, size, p in entries:
            try:
                os.remove(p)
            except OSError:
                continue
            total -= size
            if total <= CACHE_MAX_BYTES:
                break
    except OSError:
        pass


class SoundCloud(QObject):
    """Асинхронный клиент: не блокирует UI, сигналы уходят в GUI-поток."""

    searchDone = Signal(list, int)          # (треки, поколение)
    searchFailed = Signal(str, int)         # (причина, поколение)
    downloadProgress = Signal(int, int)     # (процент 0..100, токен)
    downloadDone = Signal(str, dict, int)   # (путь к файлу, трек, токен)
    downloadFailed = Signal(str, int)       # (причина, токен)
    artworkReady = Signal(str, str, int)    # (track_id, путь, поколение)

    def __init__(self, parent=None):
        super().__init__(parent)
        # Раздельные пулы: иначе 20 загрузок обложек после первого поиска
        # занимают все потоки, и следующий запрос ждёт их в очереди —
        # выглядит как бесконечный «Ищем…».
        self._search_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="sc-search")
        self._art_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="sc-art")
        self._dl_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="sc-dl")
        self._gen = 0                       # поколение поиска (протухшие игнорируем)
        self._cid = None
        # Rust-ядро: один экземпляр на клиент. Если создать не удалось —
        # молча остаёмся на Python-реализации.
        self._core = None
        if USE_RUST:
            try:
                self._core = _pixel_core.Core(
                    DATA_DIR, AUDIO_DIR, ART_DIR, CACHE_MAX_BYTES
                )
            except Exception:
                self._core = None

    # ---------- client_id ----------
    def _ensure_cid(self, force=False):
        if self._core is not None:
            self._cid = self._core.discover_client_id(force)
            return self._cid
        if self._cid and not force:
            return self._cid
        self._cid = discover_client_id(force=force)
        return self._cid

    @staticmethod
    def _search_url(q, cid):
        return ("https://api-v2.soundcloud.com/search/tracks?q="
                + urllib.parse.quote(q) + f"&limit=20&client_id={cid}")

    def _get_json(self, url):
        """GET с авто-обновлением client_id при 401/403."""
        st, body = _http_get(url, timeout=15)
        if st in (401, 403):
            cid = self._ensure_cid(force=True)
            if not cid:
                raise RuntimeError("не удалось обновить ключ доступа")
            # URL собирался со старым ключом — заменяем его
            url = re.sub(r"client_id=[^&]*", f"client_id={cid}", url)
            st, body = _http_get(url, timeout=15)
        if st != 200:
            raise RuntimeError(f"сервер SoundCloud ответил {st}")
        return json.loads(body)

    # ---------- поиск ----------
    def search(self, query):
        """Ищет треки; результат придёт в searchDone/searchFailed."""
        self._gen += 1
        gen = self._gen
        self._search_pool.submit(self._worker_search, query, gen)
        return gen

    def _worker_search(self, q, gen):
        try:
            if self._core is not None:
                self.searchDone.emit(self._core.search(q), gen)
                return
            cid = self._ensure_cid()
            if not cid:
                raise RuntimeError("не удалось получить ключ доступа SoundCloud")
            data = self._get_json(self._search_url(q, cid))
            results = [_track_dict(t) for t in data.get("collection", [])]
            self.searchDone.emit(results, gen)
        except Exception as e:
            self.searchFailed.emit(str(e) or "неизвестная ошибка", gen)

    # ---------- скачивание трека ----------
    def cached_path(self, track):
        """Путь к уже скачанному треку (или None)."""
        if self._core is not None:
            return self._core.cached_path(track.get("id"))
        return _cache_find(track.get("id"))

    def artwork_path(self, track):
        """Путь к скачанной обложке (или None)."""
        tid = track.get("id")
        if self._core is not None:
            return self._core.artwork_path(tid)
        for name in (f"{tid}.hi.jpg", f"{tid}.jpg"):   # .jpg — старый кэш
            path = os.path.join(ART_DIR, name)
            if os.path.exists(path):
                return path
        return None

    def download(self, track, token):
        """Скачивает трек в кэш (если его там нет); сигналы — по токену."""
        self._dl_pool.submit(self._worker_download, track, token)

    def _worker_download(self, track, token):
        try:
            path = _cache_find(track.get("id"))
            if not path:
                path = self._fetch_audio(track, token)
            self.downloadProgress.emit(100, token)
            self.downloadDone.emit(path, track, token)
        except Exception as e:
            self.downloadFailed.emit(str(e) or "не удалось скачать трек", token)

    def _fetch_audio(self, track, token):
        last = [-1]

        def emit_pct(pct):
            pct = max(0, min(100, int(pct)))
            if pct != last[0]:
                last[0] = pct
                self.downloadProgress.emit(pct, token)

        if self._core is not None:
            def on_progress(done, total):
                if total:
                    emit_pct(done * 100 / total)

            path, _ext = self._core.download(track["id"], on_progress)
            return path

        url, kind, mime = self._resolve(track["id"])

        if kind == "hls":
            data, ext = _download_hls(
                url, on_piece=lambda done, total: emit_pct(done * 100 / total)
            )
        else:
            data = _chunked_get(
                url,
                on_chunk=lambda done, total: (
                    emit_pct(done * 100 / total) if total else None
                ),
            )
            ext = ".m4a" if "mp4" in mime else ".mp3"
        return _cache_save(track.get("id"), data, ext)

    def _resolve(self, track_id):
        """id трека -> (url, тип 'hls'|'direct', mime).

        Берём только НЕзашифрованные transcoding'и: обычный HLS есть у
        большинства треков, а у лицензионных — только DRM (FairPlay/
        Widevine), который без лицензионного ключа не проигрывается.
        """
        if self._core is not None:
            return self._core.resolve(track_id)
        cid = self._ensure_cid()
        if not cid:
            raise RuntimeError("не удалось получить ключ доступа SoundCloud")
        t = self._get_json(
            f"https://api-v2.soundcloud.com/tracks/{track_id}?client_id={cid}"
        )
        trans = (t.get("media") or {}).get("transcodings") or []
        if not trans:
            raise RuntimeError("трек недоступен для прослушивания")
        plain = [
            tr for tr in trans
            if "encrypted" not in (tr.get("format") or {}).get("protocol", "")
        ]
        if not plain:
            raise RuntimeError("трек защищён DRM — прослушивание недоступно")

        def pick_all(group):
            """Кандидаты в порядке предпочтения.

            Точное сравнение mime обязательно: у большинства современных
            треков есть transcoding «hls|audio/mpegurl» (мастер-плейлист),
            у которого резолв отдаёт 404 — по подстроке «mpeg» он
            ошибочно попадал на первое место. mpegurl уходит в конец
            и пробуется только как последний запасной вариант.
            """
            def mime(tr):
                return ((((tr.get("format") or {}).get("mime_type")) or "")
                        .split(";")[0].strip())

            pref = {"audio/mpeg": 0, "audio/mp4": 1, "audio/aac": 2}

            def key(tr):
                m = mime(tr)
                return 3 if m == "audio/mpegurl" else pref.get(m, 2)

            return sorted(group, key=key)

        hls = [tr for tr in plain
               if (tr.get("format") or {}).get("protocol") == "hls"]
        prog = [tr for tr in plain
                if (tr.get("format") or {}).get("protocol") == "progressive"]
        candidates = pick_all(hls) + pick_all(prog)
        if not candidates:
            raise RuntimeError("нет подходящего формата для прослушивания")

        # пробуем по порядку: битые transcoding'и (404) не должны
        # ломать загрузку, пока есть рабочий
        url = None
        chosen = None
        last_err = None
        for tr in candidates:
            u = tr.get("url") or ""
            if not u:
                continue
            sep = "&" if "?" in u else "?"
            try:
                data = self._get_json(f"{u}{sep}client_id={cid}")
            except Exception as e:
                last_err = e
                continue
            cand = data.get("url")
            if cand:
                url, chosen = cand, tr
                break
        if not url:
            raise RuntimeError(str(last_err) if last_err
                               else "пустая ссылка на аудио")
        fmt = chosen.get("format") or {}
        kind = "hls" if fmt.get("protocol") == "hls" else "direct"
        return url, kind, fmt.get("mime_type") or ""

    # ---------- обложки ----------
    def artwork(self, track, gen):
        url = track.get("artwork")
        if url:
            self._art_pool.submit(self._worker_artwork, track["id"], url, gen)

    def _worker_artwork(self, tid, url, gen):
        if gen != self._gen:
            return   # обложка от устаревшего поиска — не тратим сеть
        if self._core is not None:
            path = self._core.artwork(tid, url)
            if path:
                self.artworkReady.emit(str(tid), path, gen)
            else:
                legacy = os.path.join(ART_DIR, f"{tid}.jpg")
                if os.path.exists(legacy):
                    self.artworkReady.emit(str(tid), legacy, gen)
            return
        path = os.path.join(ART_DIR, f"{tid}.hi.jpg")
        legacy = os.path.join(ART_DIR, f"{tid}.jpg")   # старый размытый кэш
        if not os.path.exists(path):
            data = self._fetch_artwork(url)
            if data and len(data) >= 500:
                try:
                    os.makedirs(ART_DIR, exist_ok=True)
                    with open(path, "wb") as f:
                        f.write(data)
                    # хайрез готов — старую размытую версию убираем
                    if os.path.exists(legacy):
                        os.remove(legacy)
                except OSError:
                    pass
        if os.path.exists(path):
            self.artworkReady.emit(str(tid), path, gen)
        elif os.path.exists(legacy):
            # лучше размытая, чем ничего (сеть подвела)
            self.artworkReady.emit(str(tid), legacy, gen)

    @staticmethod
    def _fetch_artwork(url):
        """Скачивает обложку в хорошем качестве.

        Хост i1.sndcdn.com у части провайдеров заблокирован (DNS подменяется
        на 78.29.1.40, TLS роняется по SNI) — поэтому сначала берём через
        weserv.nl (image-прокси, отвечает за ~0.2 с), а напрямую — запасной
        вариант для тех, у кого CDN доступен.
        """
        url = _big_artwork_url(url)   # -large (100×100) -> -t500x500

        def good(data):
            if not data or len(data) < 500:
                return False
            return (data[:2] == b"\xff\xd8"        # jpeg
                    or data[:4] == b"\x89PNG"       # png
                    or data[:4] == b"RIFF"          # webp
                    or data[:3] == b"GIF")          # gif

        quoted = urllib.parse.quote(url, safe="")
        # Картинка маленькая — Range-куски здесь только мешают.
        # Домен images.weserv.nl у части провайдеров висит на TLS, поэтому
        # сначала пробуем wsrv.nl (тот же сервис, другой домен).
        for host in ("https://wsrv.nl/?url=",
                     "https://images.weserv.nl/?url="):
            try:
                data = _full_get(host + quoted + "&w=500&output=jpg&q=90",
                                 timeout=8, tries=2)
                if good(data):
                    return data
            except Exception:
                pass
        try:
            data = _full_get(url, timeout=8, tries=1)
            if good(data):
                return data
        except Exception:
            pass
        return None
