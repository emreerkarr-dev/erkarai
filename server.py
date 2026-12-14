#!/usr/bin/env python3
"""ERKAR AI yerel sunucusu: arayüzü sunar, /v1/* isteklerini EVREN geçidine aktarır
(CORS sorununu çözer, API anahtarını sayfadan gizler, akışlı yanıtları destekler).
Çalıştır:  python3 server.py   ->  http://localhost:8000"""
import http.server, http.client, os, sys, json, ssl, socket, subprocess, threading
import re, html, base64, ipaddress, urllib.request, urllib.parse, html.parser
from urllib.parse import urlparse

UPSTREAM = urlparse(os.environ.get("EVREN_UPSTREAM", "https://evren-llmapi.ssyz.org.tr"))
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "config.json")
DEFAULT_KEY = os.environ.get("EVREN_KEY", "evren_llm_N6ECLq4UHyykwo5cZI02fnZ48JOVYQvqvKSWkMGiZ98")

def load_key():
    """Önce config.json (arayüzden değiştirilen anahtar), yoksa ilk kurulum anahtarı."""
    try:
        with open(CONFIG, encoding="utf-8") as f:
            return json.load(f).get("api_key") or DEFAULT_KEY
    except Exception:
        return DEFAULT_KEY

def save_key(k):
    with open(CONFIG, "w", encoding="utf-8") as f:
        json.dump({"api_key": k}, f)
    try:
        os.chmod(CONFIG, 0o600)
    except Exception:
        pass

STORE = os.path.join(HERE, "data.json")
STORE_LOCK = threading.Lock()
MAX_STORE = 40 * 1024 * 1024

def ensure_cert(ip):
    """Telefonda canlı kamera/mikrofon için https gerekir: kendinden imzalı sertifika üretir (openssl varsa)."""
    cert = os.path.join(HERE, "cert.pem"); key = os.path.join(HERE, "key.pem")
    if os.path.exists(cert) and os.path.exists(key):
        return cert, key
    san = "DNS:localhost,IP:127.0.0.1" + ("," + "IP:" + ip if ip else "")
    try:
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert,
                        "-days", "825", "-subj", "/CN=ERKAR AI", "-addext", "subjectAltName=" + san],
                       check=True, capture_output=True, timeout=60)
        return cert, key
    except Exception:
        return None

# ---------------- internet araması ----------------
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

def check_url(u):
    """Yalnızca genel internet adreslerine izin verir (yerel ağa/localhost'a erişimi engeller)."""
    p = urllib.parse.urlparse(u)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("Geçersiz adres")
    try:
        infos = socket.getaddrinfo(p.hostname, None)
    except Exception:
        raise ValueError("Adres çözülemedi")
    for i in infos:
        if not ipaddress.ip_address(i[4][0].split("%")[0]).is_global:
            raise ValueError("Bu adrese erişim engellendi")

class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)

def http_get(url, timeout=15, limit=2000000):
    check_url(url)
    op = urllib.request.build_opener(urllib.request.HTTPSHandler(context=SSL_CTX), SafeRedirect())
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "tr,en;q=0.8",
                                               "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5"})
    with op.open(req, timeout=timeout) as r:
        ctype = r.headers.get("Content-Type", "")
        data = r.read(limit)
        cs = r.headers.get_content_charset() or "utf-8"
        final = r.geturl()
    try:
        return ctype, data.decode(cs, errors="replace"), final
    except LookupError:
        return ctype, data.decode("utf-8", errors="replace"), final

def clean(s):
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", s))).strip()

def parse_ddg(page):
    ms = list(re.finditer(r'<a[^>]*class="[^"]*result__a[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', page, re.S))
    out = []
    for i, m in enumerate(ms):
        href = html.unescape(m.group(1))
        if "uddg=" in href:
            href = urllib.parse.unquote(urllib.parse.parse_qs(urllib.parse.urlparse(href).query).get("uddg", [href])[0])
        elif href.startswith("//"):
            href = "https:" + href
        if not href.startswith("http") or "duckduckgo.com/y.js" in href:
            continue
        chunk = page[m.end(): ms[i + 1].start() if i + 1 < len(ms) else len(page)]
        sm = re.search(r'class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</(?:a|td|div)>', chunk, re.S)
        out.append({"title": clean(m.group(2)), "url": href, "snippet": clean(sm.group(1)) if sm else ""})
    return out

def parse_ddg_lite(page):
    out = []
    for m in re.finditer(r"<a[^>]*href=\"([^\"]+)\"[^>]*class='result-link'[^>]*>(.*?)</a>|<a[^>]*class='result-link'[^>]*href=\"([^\"]+)\"[^>]*>(.*?)</a>", page, re.S):
        href = html.unescape(m.group(1) or m.group(3)); title = m.group(2) or m.group(4)
        if "uddg=" in href:
            href = urllib.parse.unquote(urllib.parse.parse_qs(urllib.parse.urlparse(href).query).get("uddg", [href])[0])
        elif href.startswith("//"):
            href = "https:" + href
        sm = re.search(r"class='result-snippet'[^>]*>(.*?)</td>", page[m.end():m.end() + 3000], re.S)
        if href.startswith("http"):
            out.append({"title": clean(title), "url": href, "snippet": clean(sm.group(1)) if sm else ""})
    return out

def parse_bing(page):
    out = []
    for blk in re.findall(r'<li class="b_algo".*?</li>', page, re.S):
        m = re.search(r'<h2[^>]*><a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S)
        if not m:
            continue
        href = html.unescape(m.group(1))
        if "bing.com/ck/a" in href:
            u = urllib.parse.parse_qs(urllib.parse.urlparse(href).query).get("u", [""])[0]
            if u.startswith("a1"):
                try:
                    b = u[2:]; href = base64.urlsafe_b64decode(b + "=" * (-len(b) % 4)).decode("utf-8", "replace")
                except Exception:
                    continue
        sm = re.search(r"<p[^>]*>(.*?)</p>", blk, re.S)
        if href.startswith("http"):
            out.append({"title": clean(m.group(2)), "url": href, "snippet": clean(sm.group(1)) if sm else ""})
    return out

def web_search(q, n=5):
    engines = [("DuckDuckGo", "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": q, "kl": "tr-tr"}), parse_ddg),
               ("DuckDuckGo Lite", "https://lite.duckduckgo.com/lite/?" + urllib.parse.urlencode({"q": q, "kl": "tr-tr"}), parse_ddg_lite),
               ("Bing", "https://www.bing.com/search?" + urllib.parse.urlencode({"q": q, "setlang": "tr", "cc": "TR"}), parse_bing)]
    errs = []
    for name, url, parser in engines:
        try:
            _, page, _ = http_get(url)
            res = parser(page)
            if res:
                seen, uniq = set(), []
                for r in res:
                    if r["url"] not in seen:
                        seen.add(r["url"]); uniq.append(r)
                return name, uniq[:n]
            errs.append(name + ": sonuç yok")
        except Exception as e:
            errs.append("%s: %s" % (name, e))
    raise RuntimeError("Arama motorları yanıt vermedi (" + "; ".join(errs) + ")")

class TextEx(html.parser.HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "form", "aside", "iframe", "template"}
    BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section", "article", "ul", "ol", "table", "blockquote", "pre"}
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip, self.title, self.in_title = [], 0, "", False
    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP: self.skip += 1
        elif tag == "title": self.in_title = True
        elif tag in self.BLOCK: self.out.append("\n")
    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip: self.skip -= 1
        elif tag == "title": self.in_title = False
        elif tag in self.BLOCK: self.out.append("\n")
    def handle_data(self, d):
        if self.in_title: self.title += d
        elif not self.skip: self.out.append(d)

def page_text(page, limit=9000):
    p = TextEx()
    try:
        p.feed(page)
    except Exception:
        pass
    lines = [re.sub(r"[ \t\u00a0]+", " ", l).strip() for l in "".join(p.out).split("\n")]
    txt = "\n".join(l for l in lines if l)
    return p.title.strip(), txt[:limit] + ("\n…(kısaltıldı)" if len(txt) > limit else "")

def read_page(url):
    ctype, body, final = http_get(url)
    if any(x in ctype.lower() for x in ("pdf", "image/", "audio/", "video/", "zip", "octet-stream")):
        raise ValueError("Bu içerik türü okunamıyor (%s)" % ctype.split(";")[0])
    if "html" in ctype.lower() or body.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
        title, text = page_text(body)
    else:
        title, text = final, body[:9000]
    return {"title": title or final, "url": final, "text": text}

def mask(k):
    return (k[:10] + "…" + k[-4:]) if len(k) > 16 else "••••"

API_KEY = load_key()

def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]; s.close(); return ip
    except Exception:
        return None
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
SKIP_REQ = {"host", "connection", "content-length", "accept-encoding", "origin", "referer"}
SKIP_RES = {"transfer-encoding", "connection", "content-length", "content-encoding"}

def make_ssl_context():
    """Sertifika doğrulaması için en uygun yolu seçer. Sırayla: EVREN_INSECURE, EVREN_CA, truststore, certifi, sistem."""
    if os.environ.get("EVREN_INSECURE") == "1":
        print("UYARI: Sertifika doğrulaması KAPALI (EVREN_INSECURE=1). Yalnızca güvendiğin ağda kullan.")
        return ssl._create_unverified_context(), "doğrulama kapalı"
    ca = os.environ.get("EVREN_CA")
    if ca:
        return ssl.create_default_context(cafile=ca), "EVREN_CA: " + ca
    try:
        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT), "truststore (işletim sistemi sertifikaları)"
    except Exception:
        pass
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where()), "certifi"
    except Exception:
        pass
    return ssl.create_default_context(), "Python varsayılanı"

SSL_CTX, SSL_MODE = make_ssl_context()

def connect():
    if UPSTREAM.scheme == "https":
        return http.client.HTTPSConnection(UPSTREAM.netloc, timeout=300, context=SSL_CTX)
    return http.client.HTTPConnection(UPSTREAM.netloc, timeout=300)

def tls_ok():
    """EVREN'e TLS el sıkışması yapar. True: sorun yok / ağa ulaşılamadı (sertifika sorunu değil)."""
    if UPSTREAM.scheme != "https":
        return True
    host = UPSTREAM.hostname; port = UPSTREAM.port or 443
    try:
        with socket.create_connection((host, port), timeout=10) as s:
            with SSL_CTX.wrap_socket(s, server_hostname=host):
                return True
    except ssl.SSLCertVerificationError:
        return False
    except Exception:
        return True

def startup_tls_check():
    global SSL_CTX, SSL_MODE
    if tls_ok():
        return
    print("\n!! EVREN sunucusunun sertifikası doğrulanamadı (Python bu sertifika zincirini tanımıyor).")
    print("   Ne yapmak istersin?")
    print("   1) truststore'u otomatik kur (işletim sistemi sertifikalarını kullanır, önerilen)")
    print("   2) Doğrulamayı kapat ve devam et (güvenli ağda kullan; API anahtarı doğrulanmamış bağlantıdan gider)")
    print("   3) Hiçbir şey yapma")
    try:
        ch = input("   Seçim [1/2/3]: ").strip()
    except EOFError:
        ch = "3"
    if ch == "1":
        r = subprocess.run([sys.executable, "-m", "pip", "install", "--user", "truststore"])
        if r.returncode != 0:
            r = subprocess.run([sys.executable, "-m", "pip", "install", "--user", "--break-system-packages", "truststore"])
        if r.returncode == 0:
            import importlib; importlib.invalidate_caches()
            SSL_CTX, SSL_MODE = make_ssl_context()
            if tls_ok():
                print("   Tamam: sertifika sorunu çözüldü.")
                return
        print("   truststore işe yaramadı. Seçenek 2'yi dene.")
        try:
            ch = input("   Doğrulamayı kapatayım mı? [e/h]: ").strip().lower()
        except EOFError:
            ch = "h"
        ch = "2" if ch == "e" else "3"
    if ch == "2":
        SSL_CTX, SSL_MODE = ssl._create_unverified_context(), "doğrulama kapalı (kullanıcı onayıyla)"
        print("   Doğrulama kapatıldı.")

SSL_HELP = (" | Çözüm: terminalde  pip3 install truststore  (ya da  pip3 install certifi) çalıştırıp server.py'yi yeniden başlat. "
            "macOS'ta ayrıca /Applications/Python 3.x/Install Certificates.command dosyasını çalıştırabilirsin. "
            "Şirket/okul ağındaysan ağın sertifikası yüzünden olabilir; truststore bunu da çözer.")

class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def reply(self, code, body, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def handle_any(self):
        path = self.path
        if path.split("?")[0] in ("/api/search", "/api/fetch") and self.command == "GET":
            return self.web(path)
        if path.split("?")[0] == "/api/store":
            return self.store()
        if path == "/config":
            return self.config()
        if path == "/health":
            return self.reply(200, b'{"ok":true}')
        if path.startswith("/v1"):
            return self.proxy(path)
        if self.command == "GET" and path.split("?")[0] in ("/", "/index.html", "/evren-ai.html"):
            with open(os.path.join(HERE, "evren-ai.html"), "rb") as f:
                return self.reply(200, f.read(), "text/html; charset=utf-8")
        self.reply(404, b'{"error":"not found"}')

    def web(self, path):
        u = urllib.parse.urlparse(path); qs = urllib.parse.parse_qs(u.query)
        try:
            if u.path == "/api/search":
                q = (qs.get("q", [""])[0]).strip()[:300]
                if not q:
                    raise ValueError("Boş arama")
                n = max(1, min(8, int(qs.get("n", ["5"])[0])))
                eng, res = web_search(q, n)
                out = {"engine": eng, "results": res}
            else:
                out = read_page(qs.get("url", [""])[0].strip())
            return self.reply(200, json.dumps(out, ensure_ascii=False).encode("utf-8"))
        except Exception as e:
            return self.reply(502, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))

    def store(self):
        """Sohbetler, hafıza ve ayarlar tek JSON dosyasında (data.json) saklanır."""
        if self.command == "GET":
            with STORE_LOCK:
                try:
                    with open(STORE, "rb") as f:
                        return self.reply(200, f.read())
                except FileNotFoundError:
                    return self.reply(200, b"{}")
        if self.command in ("PUT", "POST"):
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_STORE:
                return self.reply(413, b'{"error":"too large"}')
            body = self.rfile.read(n)
            try:
                obj = json.loads(body)
                assert isinstance(obj, dict)
            except Exception:
                return self.reply(400, b'{"error":"invalid json"}')
            with STORE_LOCK:
                tmp = STORE + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(body)
                os.replace(tmp, STORE)
            return self.reply(200, b'{"ok":true}')
        self.reply(405, b'{"error":"method"}')

    def config(self):
        global API_KEY
        if self.command == "GET":
            return self.reply(200, json.dumps({"has_key": bool(API_KEY), "masked": mask(API_KEY)}).encode())
        if self.command == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            try:
                k = str(json.loads(self.rfile.read(n) or b"{}").get("key", "")).strip()
            except Exception:
                k = ""
            if not k or len(k) > 300 or any(c.isspace() for c in k):
                return self.reply(400, json.dumps({"error": "Geçersiz anahtar"}).encode())
            API_KEY = k; save_key(k)
            return self.reply(200, json.dumps({"ok": True, "masked": mask(k)}).encode())
        self.reply(405, b'{"error":"method"}')

    def proxy(self, path):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else None
        hdrs = {k: v for k, v in self.headers.items() if k.lower() not in SKIP_REQ}
        hdrs = {k: v for k, v in hdrs.items() if k.lower() != "authorization"}
        hdrs["Authorization"] = "Bearer " + API_KEY   # her zaman tek, sunucudaki anahtar
        try:
            c = connect()
            c.request(self.command, path, body=body, headers=hdrs)
            r = c.getresponse()
            self.send_response(r.status)
            for k, v in r.getheaders():
                if k.lower() not in SKIP_RES:
                    self.send_header(k, v)
            self.send_header("Connection", "close")
            if "text/event-stream" in (r.getheader("Content-Type") or ""):
                self.end_headers()           # akış: parça parça ilet
                while True:
                    chunk = r.read1(4096) if hasattr(r, "read1") else r.read(4096)
                    if not chunk:
                        break
                    self.wfile.write(chunk); self.wfile.flush()
            else:
                data = r.read()
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            c.close()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                msg = "Geçite bağlanılamadı: %s" % e
                if isinstance(e, ssl.SSLError) or "CERTIFICATE" in str(e):
                    msg += SSL_HELP
                self.reply(502, json.dumps({"error": {"message": msg}}, ensure_ascii=False).encode("utf-8"))
            except Exception:
                pass
        self.close_connection = True

    do_GET = do_POST = do_PUT = do_DELETE = handle_any

    def log_message(self, fmt, *a):
        sys.stderr.write("%s %s\n" % (self.command, self.path))

if __name__ == "__main__":
    startup_tls_check()
    HOST = os.environ.get("EVREN_HOST", "0.0.0.0")
    srv = http.server.ThreadingHTTPServer((HOST, PORT), H)
    print("ERKAR AI hazır: http://localhost:%d  (durdurmak için Ctrl+C)" % PORT)
    print("Sertifika modu:", SSL_MODE)
    ip = lan_ip()
    if ip:
        print("Telefondan aç (aynı Wi-Fi): http://%s:%d" % (ip, PORT))
    cc = ensure_cert(ip) if os.environ.get("EVREN_HTTPS", "1") == "1" else None
    if cc:
        hp = int(os.environ.get("EVREN_HTTPS_PORT", PORT + 443))
        try:
            hs = http.server.ThreadingHTTPServer((HOST, hp), H)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx.load_cert_chain(*cc)
            hs.socket = ctx.wrap_socket(hs.socket, server_side=True, do_handshake_on_connect=False)
            threading.Thread(target=hs.serve_forever, daemon=True).start()
            print("Telefonda kamera/mikrofon için: https://%s:%d  (sertifika uyarısında 'yine de devam et')" % (ip or "localhost", hp))
        except Exception as e:
            print("HTTPS başlatılamadı:", e)
    else:
        print("Not: openssl bulunamadığı için https kapalı; telefonda fotoğraf çekme/ses yükleme yine çalışır.")
    print("Veriler (sohbet/hafıza):", STORE)
    print("Anahtar:", mask(API_KEY), "(sayfadaki 'Değiştir' düğmesiyle güncellenir)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
