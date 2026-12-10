//! SoundCloud/HLS-ядро Pixel Player (опциональный Rust-бэкенд).
//!
//! Порт `sc_client.py`: поиск, резолв transcoding'ов, скачивание HLS и
//! progressive-аудио, кэш, обложки. Python-фасад (`sc_client.py`) остаётся
//! прежним: те же Qt-сигналы и пулы потоков, просто тяжёлая работа уходит
//! сюда. Если расширение не собрано — работает чистая Python-реализация.

use std::fs;
use std::io::Read;
use std::net::{IpAddr, SocketAddr};
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, SystemTime};

use percent_encoding::{utf8_percent_encode, NON_ALPHANUMERIC};
use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use rayon::prelude::*;
use regex::Regex;
use serde_json::{json, Value};

const UA_DESKTOP: &str = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 \
                          (KHTML, like Gecko) Chrome/131.0 Safari/537.36";
const UA_MOBILE: &str = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) \
                         AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 \
                         Mobile/15E148 Safari/604.1";
const DEFAULT_API_BASE: &str = "https://api-v2.soundcloud.com";
const CID_CACHE_FILE: &str = "soundcloud_client_id";
const CID_MAX_AGE: u64 = 3600 * 12;
const RANGE_CHUNK: u64 = 16384;
const MAX_BODY: u64 = 256 * 1024 * 1024;

type R<T> = Result<T, String>;

fn err<E: std::fmt::Display>(e: E) -> String {
    e.to_string()
}

fn cid_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r#"(?i)client_?id["']?\s*[:=]\s*["']([0-9a-zA-Z]{15,64})["']"#).unwrap()
    })
}

fn js_src_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r#"src="([^"]+\.js[^"]*)""#).unwrap())
}

fn abs_js_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r#"src="(https?://[^"]+\.js[^"]*)""#).unwrap())
}

fn asset_abs_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r#"(https://a-v2\.sndcdn\.com/assets/[^"']+\.js)"#).unwrap())
}

fn asset_rel_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r#""(/assets/[^"']+\.js)""#).unwrap())
}

fn init_map_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r#"#EXT-X-MAP:URI="([^"]+)""#).unwrap())
}

fn bandwidth_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"BANDWIDTH=(\d+)").unwrap())
}

fn large_suffix_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"-large(\.\w+)$").unwrap())
}

fn cid_query_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"client_id=[^&]*").unwrap())
}

fn scan_cid(text: &str) -> Option<String> {
    cid_re()
        .captures(text)
        .and_then(|c| c.get(1))
        .map(|m| m.as_str().to_string())
}

fn big_artwork(url: &str) -> String {
    large_suffix_re()
        .replace(url, "-t500x500$1")
        .to_string()
}

fn base_of(url: &str) -> String {
    match url.rfind('/') {
        Some(i) => format!("{}/", &url[..i]),
        None => String::new(),
    }
}

fn absolute(base: &str, link: &str) -> String {
    if link.starts_with("http") {
        link.to_string()
    } else {
        format!("{base}{link}")
    }
}

fn pick_variant(text: &str, base_url: &str) -> Option<String> {
    let base = base_of(base_url);
    let mut best_url: Option<String> = None;
    let mut best_bw: i64 = -1;
    let mut bw: i64 = -1;
    for raw in text.lines() {
        let line = raw.trim();
        if let Some(rest) = line.strip_prefix("#EXT-X-STREAM-INF:") {
            bw = bandwidth_re()
                .captures(rest)
                .and_then(|c| c.get(1))
                .and_then(|m| m.as_str().parse().ok())
                .unwrap_or(-1);
        } else if !line.is_empty() && !line.starts_with('#') {
            if bw > best_bw {
                best_bw = bw;
                best_url = Some(absolute(&base, line));
            }
            bw = -1;
        }
    }
    best_url
}

fn span_plan(total: u64, chunk: u64) -> Vec<(u64, u64)> {
    if total == 0 {
        return Vec::new();
    }
    (0..total)
        .step_by(chunk as usize)
        .map(|a| (a, (a + chunk - 1).min(total - 1)))
        .collect()
}

fn good_image(data: &[u8]) -> bool {
    if data.len() < 500 {
        return false;
    }
    data.starts_with(&[0xFF, 0xD8])
        || data.starts_with(b"\x89PNG")
        || data.starts_with(b"RIFF")
        || data.starts_with(b"GIF")
}

// ============================== HTTP ==============================

struct Http {
    agent: ureq::Agent,
}

impl Http {
    fn new() -> Self {
        let agent = ureq::AgentBuilder::new()
            .timeout(Duration::from_secs(20))
            .build();
        Self { agent }
    }

    fn call(
        &self,
        url: &str,
        ua: &str,
        range: Option<(u64, u64)>,
    ) -> R<(u16, Vec<u8>, u64)> {
        let mut req = self.agent.get(url).set("User-Agent", ua).set("Accept", "*/*");
        if let Some((a, b)) = range {
            req = req.set("Range", &format!("bytes={a}-{b}"));
        }
        match req.call() {
            Ok(resp) => {
                let status = resp.status();
                let clen = resp
                    .header("Content-Length")
                    .and_then(|v| v.parse::<u64>().ok())
                    .unwrap_or(0);
                let mut body = Vec::new();
                resp.into_reader()
                    .take(MAX_BODY)
                    .read_to_end(&mut body)
                    .map_err(err)?;
                Ok((status, body, clen))
            }
            Err(ureq::Error::Status(code, resp)) => {
                let mut body = Vec::new();
                let _ = resp.into_reader().take(4096).read_to_end(&mut body);
                Ok((code, body, 0))
            }
            Err(e) => Err(err(e)),
        }
    }

    /// GET с ретраями только на сетевых ошибках (HTTP-статусы не повторяем).
    fn get_plain(&self, url: &str, ua: &str, tries: usize) -> R<(u16, Vec<u8>)> {
        let mut last = String::new();
        for i in 0..tries.max(1) {
            match self.call(url, ua, None) {
                Ok((st, body, _)) => return Ok((st, body)),
                Err(e) => last = e,
            }
            if i + 1 < tries {
                std::thread::sleep(Duration::from_millis(600 * (i as u64 + 1)));
            }
        }
        Err(format!("обрыв связи: {last}"))
    }

    fn get_range(&self, url: &str, a: u64, b: u64, tries: usize) -> R<(u16, Vec<u8>, u64)> {
        let mut last = String::new();
        for i in 0..tries.max(1) {
            match self.call(url, UA_DESKTOP, Some((a, b))) {
                Ok((st, body, clen)) => {
                    if matches!(st, 400 | 403 | 404 | 410) {
                        return Err(format!("HTTP {st}"));
                    }
                    if st >= 400 && i + 1 < tries {
                        last = format!("HTTP {st}");
                        std::thread::sleep(Duration::from_millis(600 * (i as u64 + 1)));
                        continue;
                    }
                    return Ok((st, body, clen));
                }
                Err(e) => last = e,
            }
            if i + 1 < tries {
                std::thread::sleep(Duration::from_millis(600 * (i as u64 + 1)));
            }
        }
        Err(format!("обрыв связи при скачивании: {last}"))
    }

    fn segment_get(&self, url: &str, tries: usize) -> R<Vec<u8>> {
        let mut last = String::new();
        for i in 0..tries.max(1) {
            match self.call(url, UA_DESKTOP, None) {
                Ok((st, body, _)) => {
                    if matches!(st, 400 | 403 | 404 | 410) {
                        return Err(format!("HTTP {st}"));
                    }
                    if st >= 400 && i + 1 < tries {
                        last = format!("HTTP {st}");
                        std::thread::sleep(Duration::from_millis(800 * (i as u64 + 1)));
                        continue;
                    }
                    return Ok(body);
                }
                Err(e) => last = e,
            }
            if i + 1 < tries {
                std::thread::sleep(Duration::from_millis(800 * (i as u64 + 1)));
            }
        }
        Err(format!("не удалось скачать сегмент: {last}"))
    }

    fn full_get(&self, url: &str, tries: usize) -> R<Vec<u8>> {
        let mut last = String::new();
        for i in 0..tries.max(1) {
            match self.call(url, UA_DESKTOP, None) {
                Ok((200, body, _)) => return Ok(body),
                Ok((st, _, _)) => last = format!("HTTP {st}"),
                Err(e) => last = e,
            }
            if i + 1 < tries {
                std::thread::sleep(Duration::from_millis(1000 * (i as u64 + 1)));
            }
        }
        Err(format!("не удалось скачать файл целиком: {last}"))
    }

    fn head_len(&self, url: &str) -> u64 {
        match self
            .agent
            .head(url)
            .set("User-Agent", UA_DESKTOP)
            .call()
        {
            Ok(resp) | Err(ureq::Error::Status(_, resp)) => resp
                .header("Content-Length")
                .and_then(|v| v.parse::<u64>().ok())
                .unwrap_or(0),
            Err(_) => 0,
        }
    }
}

struct StaticResolver(Vec<IpAddr>);

impl ureq::Resolver for StaticResolver {
    fn resolve(&self, _netloc: &str) -> std::io::Result<Vec<SocketAddr>> {
        Ok(self
            .0
            .iter()
            .map(|ip| SocketAddr::new(*ip, 443))
            .collect())
    }
}

// ======================= поиск client_id ==========================

fn scan_js_urls(http: &Http, urls: &[String], ua: &str) -> Option<String> {
    let mut uniq: Vec<&String> = urls.iter().collect();
    uniq.sort();
    uniq.dedup();
    for u in uniq {
        if let Ok((200, body)) = http.get_plain(u, ua, 2) {
            if let Some(cid) = scan_cid(&String::from_utf8_lossy(&body)) {
                return Some(cid);
            }
        }
    }
    None
}

fn discover_mobile(http: &Http) -> Option<String> {
    let (st, body) = http.get_plain("https://m.soundcloud.com", UA_MOBILE, 2).ok()?;
    if st != 200 {
        return None;
    }
    let page = String::from_utf8_lossy(&body);
    if let Some(cid) = scan_cid(&page) {
        return Some(cid);
    }
    let urls: Vec<String> = js_src_re()
        .captures_iter(&page)
        .filter_map(|c| c.get(1))
        .map(|m| absolute("https://m.soundcloud.com", m.as_str()))
        .collect();
    scan_js_urls(http, &urls, UA_MOBILE)
}

fn discover_widget(http: &Http) -> Option<String> {
    let url = "https://w.soundcloud.com/player/?url=https://soundcloud.com/forss/flickermood";
    let (st, body) = http.get_plain(url, UA_DESKTOP, 2).ok()?;
    if st != 200 {
        return None;
    }
    let page = String::from_utf8_lossy(&body);
    let urls: Vec<String> = abs_js_re()
        .captures_iter(&page)
        .filter_map(|c| c.get(1))
        .map(|m| m.as_str().to_string())
        .collect();
    scan_js_urls(http, &urls, UA_DESKTOP)
}

fn discover_desktop(http: &Http) -> Option<String> {
    let (st, body) = http
        .get_plain(
            "https://dns.google/resolve?name=soundcloud.com&type=A",
            UA_DESKTOP,
            1,
        )
        .ok()?;
    if st != 200 {
        return None;
    }
    let v: Value = serde_json::from_slice(&body).ok()?;
    let ips: Vec<IpAddr> = v
        .get("Answer")
        .and_then(|a| a.as_array())
        .map(|arr| {
            arr.iter()
                .filter(|a| a.get("type").and_then(|t| t.as_u64()) == Some(1))
                .filter_map(|a| a.get("data").and_then(|d| d.as_str()))
                .filter_map(|s| s.parse::<IpAddr>().ok())
                .collect()
        })
        .unwrap_or_default();
    for ip in ips.iter().take(3) {
        let agent = ureq::AgentBuilder::new()
            .timeout(Duration::from_secs(15))
            .resolver(StaticResolver(vec![*ip]))
            .build();
        let page = match agent
            .get("https://soundcloud.com/")
            .set("User-Agent", UA_DESKTOP)
            .set("Accept", "text/html")
            .call()
        {
            Ok(resp) => {
                let mut body = Vec::new();
                if resp
                    .into_reader()
                    .take(3_000_000)
                    .read_to_end(&mut body)
                    .is_err()
                {
                    continue;
                }
                String::from_utf8_lossy(&body).to_string()
            }
            Err(_) => continue,
        };
        if let Some(cid) = scan_cid(&page) {
            return Some(cid);
        }
        let mut assets: Vec<String> = asset_abs_re()
            .captures_iter(&page)
            .filter_map(|c| c.get(1))
            .map(|m| m.as_str().to_string())
            .collect();
        assets.extend(
            asset_rel_re()
                .captures_iter(&page)
                .filter_map(|c| c.get(1))
                .map(|m| format!("https://a-v2.sndcdn.com{}", m.as_str())),
        );
        if let Some(cid) = scan_js_urls(http, &assets, UA_DESKTOP) {
            return Some(cid);
        }
    }
    None
}

// ============================== Core ==============================

#[pyclass]
struct Core {
    data_dir: PathBuf,
    audio_dir: PathBuf,
    art_dir: PathBuf,
    cache_max_bytes: u64,
    api_base: String,
    art_proxy: String,
    cid: Mutex<Option<String>>,
    http: Http,
}

impl Core {
    fn cid_path(&self) -> PathBuf {
        self.data_dir.join(CID_CACHE_FILE)
    }

    fn load_cached_cid(&self) -> Option<String> {
        let path = self.cid_path();
        let meta = fs::metadata(&path).ok()?;
        let modified = meta.modified().ok()?;
        let age = SystemTime::now()
            .duration_since(modified)
            .unwrap_or_default()
            .as_secs();
        if age > CID_MAX_AGE {
            return None;
        }
        let value = fs::read_to_string(&path).ok()?.trim().to_string();
        (!value.is_empty()).then_some(value)
    }

    fn save_cid(&self, cid: &str) {
        let _ = fs::create_dir_all(&self.data_dir);
        let _ = fs::write(self.cid_path(), cid);
    }

    fn ensure_cid(&self, force: bool) -> R<String> {
        if !force {
            if let Some(cid) = self.cid.lock().unwrap().as_ref() {
                return Ok(cid.clone());
            }
            if let Some(cid) = self.load_cached_cid() {
                *self.cid.lock().unwrap() = Some(cid.clone());
                return Ok(cid);
            }
        }
        let found = discover_mobile(&self.http)
            .or_else(|| discover_widget(&self.http))
            .or_else(|| discover_desktop(&self.http));
        match found {
            Some(cid) => {
                self.save_cid(&cid);
                *self.cid.lock().unwrap() = Some(cid.clone());
                Ok(cid)
            }
            None => Err("не удалось получить ключ доступа SoundCloud".to_string()),
        }
    }

    fn get_json(&self, url: &str) -> R<Value> {
        let (mut st, mut body) = self.http.get_plain(url, UA_DESKTOP, 2)?;
        if st == 401 || st == 403 {
            let cid = self.ensure_cid(true)?;
            let retry = cid_query_re()
                .replace(url, format!("client_id={cid}").as_str())
                .to_string();
            let (s, b) = self.http.get_plain(&retry, UA_DESKTOP, 2)?;
            st = s;
            body = b;
        }
        if st != 200 {
            return Err(format!("сервер SoundCloud ответил {st}"));
        }
        serde_json::from_slice(&body).map_err(err)
    }

    fn search_json(&self, query: &str) -> R<String> {
        let cid = self.ensure_cid(false)?;
        let q = utf8_percent_encode(query, NON_ALPHANUMERIC).to_string();
        let url = format!("{}/search/tracks?q={q}&limit=20&client_id={cid}", self.api_base);
        let v = self.get_json(&url)?;
        let mut out: Vec<Value> = Vec::new();
        if let Some(items) = v.get("collection").and_then(|c| c.as_array()) {
            for t in items {
                out.push(track_dict(t));
            }
        }
        serde_json::to_string(&out).map_err(err)
    }

    fn resolve_inner(&self, track_id: i64) -> R<(String, String, String)> {
        let cid = self.ensure_cid(false)?;
        let v = self.get_json(&format!(
            "{}/tracks/{track_id}?client_id={cid}",
            self.api_base
        ))?;
        let trans = v
            .get("media")
            .and_then(|m| m.get("transcodings"))
            .and_then(|t| t.as_array())
            .ok_or_else(|| "трек недоступен для прослушивания".to_string())?;
        if trans.is_empty() {
            return Err("трек недоступен для прослушивания".to_string());
        }

        let plain: Vec<&Value> = trans
            .iter()
            .filter(|tr| {
                !tr.get("format")
                    .and_then(|f| f.get("protocol"))
                    .and_then(|p| p.as_str())
                    .unwrap_or("")
                    .contains("encrypted")
            })
            .collect();
        if plain.is_empty() {
            return Err("трек защищён DRM — прослушивание недоступно".to_string());
        }

        let mime_of = |tr: &Value| -> String {
            tr.get("format")
                .and_then(|f| f.get("mime_type"))
                .and_then(|m| m.as_str())
                .unwrap_or("")
                .split(';')
                .next()
                .unwrap_or("")
                .trim()
                .to_string()
        };
        let protocol_of = |tr: &Value| -> String {
            tr.get("format")
                .and_then(|f| f.get("protocol"))
                .and_then(|p| p.as_str())
                .unwrap_or("")
                .to_string()
        };
        let pref = |tr: &Value| -> u8 {
            match mime_of(tr).as_str() {
                "audio/mpeg" => 0,
                "audio/mp4" => 1,
                "audio/aac" => 2,
                "audio/mpegurl" => 3,
                _ => 2,
            }
        };

        let mut candidates: Vec<&Value> = Vec::new();
        let mut hls: Vec<&Value> = plain
            .iter()
            .copied()
            .filter(|tr| protocol_of(tr) == "hls")
            .collect();
        let mut prog: Vec<&Value> = plain
            .iter()
            .copied()
            .filter(|tr| protocol_of(tr) == "progressive")
            .collect();
        hls.sort_by_key(|tr| pref(tr));
        prog.sort_by_key(|tr| pref(tr));
        candidates.extend(hls);
        candidates.extend(prog);
        if candidates.is_empty() {
            return Err("нет подходящего формата для прослушивания".to_string());
        }

        let mut last_err: Option<String> = None;
        for tr in candidates {
            let Some(u) = tr.get("url").and_then(|u| u.as_str()) else {
                continue;
            };
            if u.is_empty() {
                continue;
            }
            let sep = if u.contains('?') { "&" } else { "?" };
            match self.get_json(&format!("{u}{sep}client_id={cid}")) {
                Ok(data) => {
                    if let Some(cand) = data.get("url").and_then(|x| x.as_str()) {
                        if !cand.is_empty() {
                            let kind = if protocol_of(tr) == "hls" {
                                "hls"
                            } else {
                                "direct"
                            };
                            return Ok((cand.to_string(), kind.to_string(), mime_of(tr)));
                        }
                    }
                }
                Err(e) => last_err = Some(e),
            }
        }
        Err(last_err.unwrap_or_else(|| "пустая ссылка на аудио".to_string()))
    }

    fn download_hls(
        &self,
        mut url: String,
        progress: Option<&Py<PyAny>>,
    ) -> R<(Vec<u8>, &'static str)> {
        let mut text = String::new();
        for _ in 0..3 {
            text = String::from_utf8_lossy(&self.http.segment_get(&url, 4)?).to_string();
            if !text.starts_with("#EXTM3U") {
                return Err(
                    "сервер прислал не плейлист (возможно, устарел запрос)".to_string(),
                );
            }
            if !text.contains("#EXT-X-STREAM-INF") {
                break;
            }
            let variant =
                pick_variant(&text, &url).ok_or_else(|| "пустой плейлист SoundCloud".to_string())?;
            url = variant;
        }
        for line in text.lines() {
            if line.starts_with("#EXT-X-KEY:") && !line.contains("METHOD=NONE") {
                return Err("трек защищён DRM — прослушивание недоступно".to_string());
            }
        }
        let base = base_of(&url);
        let mut urls: Vec<String> = Vec::new();
        let has_init = init_map_re().captures(&text).is_some();
        if let Some(c) = init_map_re().captures(&text) {
            let u = c.get(1).unwrap().as_str();
            urls.push(absolute(&base, u));
        }
        for raw in text.lines() {
            let line = raw.trim();
            if !line.is_empty() && !line.starts_with('#') {
                urls.push(absolute(&base, line));
            }
        }
        if urls.is_empty() {
            return Err("пустой плейлист SoundCloud".to_string());
        }
        let total = urls.len() as u64;
        let mut parts: Vec<Vec<u8>> = Vec::with_capacity(urls.len());
        for (i, u) in urls.iter().enumerate() {
            parts.push(self.http.segment_get(u, 4)?);
            report(progress, i as u64 + 1, total);
        }
        Ok((parts.concat(), if has_init { ".m4a" } else { ".mp3" }))
    }

    fn chunked_get(&self, url: &str, progress: Option<&Py<PyAny>>) -> R<Vec<u8>> {
        let total = self.http.head_len(url);
        if total > 0 {
            let spans = span_plan(total, RANGE_CHUNK);
            let done = AtomicU64::new(0);
            let pool = rayon::ThreadPoolBuilder::new()
                .num_threads(3)
                .build()
                .map_err(err)?;
            let result: Result<Vec<Vec<u8>>, String> = pool.install(|| {
                spans
                    .par_iter()
                    .map(|(a, b)| {
                        let (_, data, _) = self.http.get_range(url, *a, *b, 5)?;
                        if data.is_empty() {
                            return Err("пустой кусок данных".to_string());
                        }
                        let d = done.fetch_add(data.len() as u64, Ordering::SeqCst)
                            + data.len() as u64;
                        report(progress, d, total);
                        Ok(data)
                    })
                    .collect()
            });
            if let Ok(parts) = result {
                let blob = parts.concat();
                if blob.len() as u64 == total {
                    return Ok(blob);
                }
            }
            let data = self.http.full_get(url, 3)?;
            report(progress, data.len() as u64, data.len() as u64);
            return Ok(data);
        }

        let mut parts: Vec<u8> = Vec::new();
        let mut done: u64 = 0;
        loop {
            let (status, data, clen) = match self.http.get_range(url, done, done + RANGE_CHUNK - 1, 5)
            {
                Ok(v) => v,
                Err(_) => {
                    let data = self.http.full_get(url, 3)?;
                    report(progress, data.len() as u64, data.len() as u64);
                    return Ok(data);
                }
            };
            if data.is_empty() {
                break;
            }
            let len = data.len() as u64;
            parts.extend_from_slice(&data);
            done += len;
            report(progress, done, if status != 206 { clen } else { 0 });
            if status != 206 || len < RANGE_CHUNK {
                break;
            }
        }
        Ok(parts)
    }

    fn find_cached_path(&self, track_id: i64) -> Option<String> {
        let entries = fs::read_dir(&self.audio_dir).ok()?;
        for entry in entries.flatten() {
            let name = entry.file_name().to_string_lossy().to_string();
            if name.ends_with(".part") {
                continue;
            }
            let matches = name == format!("{track_id}.m4a")
                || name == format!("{track_id}.mp3")
                || name.starts_with(&format!("{track_id}."));
            if matches {
                return Some(entry.path().to_string_lossy().to_string());
            }
        }
        None
    }

    fn cache_save(&self, track_id: i64, data: &[u8], ext: &str) -> R<String> {
        fs::create_dir_all(&self.audio_dir).map_err(err)?;
        let path = self.audio_dir.join(format!("{track_id}{ext}"));
        let tmp = self.audio_dir.join(format!("{track_id}{ext}.part"));
        fs::write(&tmp, data).map_err(err)?;
        fs::rename(&tmp, &path).map_err(err)?;
        self.prune_cache();
        Ok(path.to_string_lossy().to_string())
    }

    fn prune_cache(&self) {
        let Ok(entries) = fs::read_dir(&self.audio_dir) else {
            return;
        };
        let mut items: Vec<(SystemTime, u64, PathBuf)> = Vec::new();
        let mut total: u64 = 0;
        for entry in entries.flatten() {
            let path = entry.path();
            let name = entry.file_name().to_string_lossy().to_string();
            if name.ends_with(".part") {
                continue;
            }
            let Ok(meta) = entry.metadata() else {
                continue;
            };
            if !meta.is_file() {
                continue;
            }
            total += meta.len();
            items.push((
                meta.modified().unwrap_or(SystemTime::UNIX_EPOCH),
                meta.len(),
                path,
            ));
        }
        if total <= self.cache_max_bytes {
            return;
        }
        items.sort_by_key(|(mtime, _, _)| *mtime);
        for (_, size, path) in items {
            if total <= self.cache_max_bytes {
                break;
            }
            if fs::remove_file(&path).is_ok() {
                total = total.saturating_sub(size);
            }
        }
    }

    fn artwork_path_inner(&self, track_id: i64) -> Option<String> {
        for name in [format!("{track_id}.hi.jpg"), format!("{track_id}.jpg")] {
            let path = self.art_dir.join(name);
            if path.exists() {
                return Some(path.to_string_lossy().to_string());
            }
        }
        None
    }

    fn fetch_artwork(&self, track_id: i64, url: &str) -> Option<String> {
        let hi = big_artwork(url);
        let quoted = utf8_percent_encode(&hi, NON_ALPHANUMERIC).to_string();
        let mut candidates: Vec<String> = Vec::new();
        if !self.art_proxy.is_empty() {
            candidates.push(format!(
                "{}&w=500&output=jpg&q=90",
                join_proxy(&self.art_proxy, &quoted)
            ));
            if self.art_proxy.contains("wsrv.nl") {
                candidates.push(format!(
                    "https://images.weserv.nl/?url={quoted}&w=500&output=jpg&q=90"
                ));
            }
        }
        candidates.push(hi.clone());
        let mut data: Option<Vec<u8>> = None;
        for u in candidates {
            if let Ok(body) = self.http.full_get(&u, 2) {
                if good_image(&body) {
                    data = Some(body);
                    break;
                }
            }
        }
        let data = data?;
        let path = self.art_dir.join(format!("{track_id}.hi.jpg"));
        if fs::create_dir_all(&self.art_dir).is_err() || fs::write(&path, &data).is_err() {
            return None;
        }
        let legacy = self.art_dir.join(format!("{track_id}.jpg"));
        if legacy.exists() {
            let _ = fs::remove_file(legacy);
        }
        Some(path.to_string_lossy().to_string())
    }
}

fn join_proxy(proxy: &str, quoted: &str) -> String {
    if proxy.ends_with('=') || proxy.ends_with('?') {
        format!("{proxy}{quoted}")
    } else if proxy.contains('?') {
        format!("{proxy}&url={quoted}")
    } else {
        format!("{proxy}?url={quoted}")
    }
}

fn report(progress: Option<&Py<PyAny>>, done: u64, total: u64) {
    if let Some(cb) = progress {
        Python::attach(|py| {
            let _ = cb.call1(py, (done, total));
        });
    }
}

fn track_dict(t: &Value) -> Value {
    let empty = serde_json::Map::new();
    let user = t.get("user").and_then(|u| u.as_object()).unwrap_or(&empty);
    let title = t
        .get("title")
        .and_then(|x| x.as_str())
        .filter(|s| !s.is_empty())
        .unwrap_or("Без названия");
    let artist = user
        .get("username")
        .and_then(|x| x.as_str())
        .unwrap_or("");
    let artwork = t
        .get("artwork_url")
        .and_then(|x| x.as_str())
        .filter(|s| !s.is_empty())
        .or_else(|| user.get("avatar_url").and_then(|x| x.as_str()))
        .unwrap_or("");
    json!({
        "id": t.get("id").cloned().unwrap_or(Value::Null),
        "title": title,
        "artist": artist,
        "duration": t.get("duration").cloned().unwrap_or(json!(0)),
        "artwork": artwork,
        "permalink": t.get("permalink_url").and_then(|x| x.as_str()).unwrap_or(""),
    })
}

#[pymethods]
impl Core {
    #[new]
    #[pyo3(signature = (data_dir, audio_dir, art_dir, cache_max_bytes, api_base=DEFAULT_API_BASE, art_proxy="https://wsrv.nl/?url="))]
    fn new(
        data_dir: String,
        audio_dir: String,
        art_dir: String,
        cache_max_bytes: u64,
        api_base: &str,
        art_proxy: &str,
    ) -> Self {
        Core {
            data_dir: PathBuf::from(data_dir),
            audio_dir: PathBuf::from(audio_dir),
            art_dir: PathBuf::from(art_dir),
            cache_max_bytes,
            api_base: api_base.trim_end_matches('/').to_string(),
            art_proxy: art_proxy.to_string(),
            cid: Mutex::new(None),
            http: Http::new(),
        }
    }

    #[pyo3(signature = (force=false))]
    fn discover_client_id(&self, py: Python<'_>, force: bool) -> PyResult<Option<String>> {
        py.detach(|| self.ensure_cid(force).map(Some))
            .map_err(PyRuntimeError::new_err)
    }

    fn set_client_id(&self, cid: String) {
        *self.cid.lock().unwrap() = Some(cid);
    }

    fn client_id(&self) -> Option<String> {
        self.cid.lock().unwrap().clone()
    }

    fn search(&self, py: Python<'_>, query: String) -> PyResult<Py<PyAny>> {
        let text = py
            .detach(|| self.search_json(&query))
            .map_err(PyRuntimeError::new_err)?;
        let json = py.import("json")?;
        Ok(json.call_method1("loads", (text,))?.unbind())
    }

    fn resolve(&self, py: Python<'_>, track_id: i64) -> PyResult<(String, String, String)> {
        py.detach(|| self.resolve_inner(track_id))
            .map_err(PyRuntimeError::new_err)
    }

    #[pyo3(signature = (track_id, progress=None))]
    fn download(
        &self,
        py: Python<'_>,
        track_id: i64,
        progress: Option<Py<PyAny>>,
    ) -> PyResult<(String, String)> {
        let cb = progress.as_ref();
        py.detach(|| -> R<(String, String)> {
            let (url, kind, mime) = self.resolve_inner(track_id)?;
            let (data, ext) = if kind == "hls" {
                self.download_hls(url, cb)?
            } else {
                let data = self.chunked_get(&url, cb)?;
                let ext = if mime.contains("mp4") { ".m4a" } else { ".mp3" };
                (data, ext)
            };
            let path = self.cache_save(track_id, &data, ext)?;
            Ok((path, ext.to_string()))
        })
        .map_err(PyRuntimeError::new_err)
    }

    fn artwork(&self, py: Python<'_>, track_id: i64, url: String) -> PyResult<Option<String>> {
        Ok(py.detach(|| self.fetch_artwork(track_id, &url)))
    }

    fn cached_path(&self, track_id: i64) -> Option<String> {
        self.find_cached_path(track_id)
    }

    fn artwork_path(&self, track_id: i64) -> Option<String> {
        self.artwork_path_inner(track_id)
    }
}

#[pyfunction]
fn scan_client_id(text: &str) -> Option<String> {
    scan_cid(text)
}

#[pymodule]
fn pixel_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Core>()?;
    m.add_function(wrap_pyfunction!(scan_client_id, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scans_client_id() {
        assert_eq!(
            scan_cid(r#"x client_id: "abc123456789012345" y"#).as_deref(),
            Some("abc123456789012345")
        );
        assert_eq!(scan_cid("nope"), None);
    }

    #[test]
    fn picks_highest_bandwidth_variant() {
        let text = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=64000\nlow.m3u8\n\
                    #EXT-X-STREAM-INF:BANDWIDTH=128000\nhttps://cdn/hi.m3u8\n";
        assert_eq!(
            pick_variant(text, "https://cdn/master.m3u8").as_deref(),
            Some("https://cdn/hi.m3u8")
        );
        assert_eq!(
            pick_variant(
                "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nmedia.m3u8\n",
                "https://cdn/x/master.m3u8"
            )
            .as_deref(),
            Some("https://cdn/x/media.m3u8")
        );
    }

    #[test]
    fn plans_range_spans() {
        assert_eq!(span_plan(40000, 16384), vec![
            (0, 16383),
            (16384, 32767),
            (32768, 39999)
        ]);
        assert!(span_plan(0, 16384).is_empty());
    }

    #[test]
    fn upgrades_artwork_suffix() {
        assert_eq!(
            big_artwork("https://i1.sndcdn.com/a-large.jpg"),
            "https://i1.sndcdn.com/a-t500x500.jpg"
        );
        assert_eq!(big_artwork("https://x/no-suffix.jpg"), "https://x/no-suffix.jpg");
    }
}
