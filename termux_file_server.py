#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Termux 本机文件传输服务器（仅回环 / loopback，外网无法访问）

在 Termux 里的用法：

    pkg install python openssl-tool
    termux-setup-storage          # 如果想让服务目录指向 /sdcard

    python termux_file_server.py                        # 端口 8443，目录 ./files
    python termux_file_server.py -p 9000 -d ~/storage/shared/Download

启动后终端会打印一行带令牌的地址，例如：

    https://127.0.0.1:8443/?t=3f9c1a...

用平板上的浏览器打开这个地址即可上传 / 下载。浏览器会报“证书不受信任”，
这是自签名证书的正常提示，点【高级】→【继续前往】就行——流量只走本机回环，
不会离开设备。

安全设计：
  * 只 bind 127.0.0.1，内核直接拒绝来自 Wi-Fi / 移动网络的连接；
  * 每个请求再校验对端 IP 必须是回环地址（双重保险）；
  * 默认要求 URL 令牌，防止同设备上其它 App 扫 localhost（--no-token 可关）；
  * 路径做归一化校验，禁止跳出服务根目录；
  * 上传默认不覆盖同名文件，自动改名成 "xxx (1).ext"。
"""

from __future__ import annotations

import argparse
import email.utils
import html
import http.server
import ipaddress
import mimetypes
import os
import secrets
import shutil
import signal
import socketserver
import ssl
import subprocess
import sys
import urllib.parse
from pathlib import Path

CHUNK = 512 * 1024
APP_DIR = Path(__file__).resolve().parent
CERT_DIR = APP_DIR / ".file_server_certs"

# 运行时由 main() 赋值
ROOT: Path = APP_DIR
TOKEN: str = ""


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #

def human_size(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


def sanitize_name(raw: str) -> str:
    """只保留纯文件名，去掉任何路径成分和控制字符。"""
    name = (raw or "").replace("\\", "/").split("/")[-1]
    name = "".join(c for c in name if c >= " " and c != "\x7f").strip()
    if name in ("", ".", ".."):
        return ""
    # 文件名按字节限制在 200 以内，给 " (1)" 和 .part 留余量
    while len(name.encode("utf-8", "ignore")) > 200:
        name = name[:-1]
    return name


def resolve_inside(rel: str, must_be_dir: bool = False) -> Path:
    """把用户给的相对路径解析到 ROOT 内部，越界直接抛错。"""
    p = (ROOT / (rel or "").strip("/")).resolve()
    if p != ROOT and ROOT not in p.parents:
        raise PermissionError("路径越界")
    if must_be_dir and not p.is_dir():
        raise FileNotFoundError(rel or "/")
    return p


def unique_path(p: Path) -> Path:
    for i in range(1, 1000):
        cand = p.parent / f"{p.stem} ({i}){p.suffix}"
        if not cand.exists():
            return cand
    return p.parent / f"{p.stem} ({secrets.token_hex(3)}){p.suffix}"


# --------------------------------------------------------------------------- #
# 页面模板
# --------------------------------------------------------------------------- #

PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark light">
<title>文件传输</title>
<style>
  :root { --bg:#111318; --fg:#e6e8ee; --dim:#9aa3b2; --line:#262b36; --acc:#4c8dff; --ok:#37c98b; --bad:#ff5d5d; }
  @media (prefers-color-scheme: light) {
    :root { --bg:#f6f7f9; --fg:#171a20; --dim:#666e7d; --line:#e0e3e9; --acc:#2563eb; }
  }
  * { box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
  body { margin:0; padding:16px; background:var(--bg); color:var(--fg);
         font:15px/1.5 -apple-system,"Segoe UI",Roboto,"Noto Sans CJK SC",sans-serif; }
  h1 { font-size:17px; margin:0 0 6px; font-weight:600; }
  .crumb { color:var(--dim); font-size:13px; word-break:break-all; margin-bottom:14px; }
  .crumb a { color:var(--acc); text-decoration:none; }
  .crumb span { margin:0 4px; opacity:.5; }
  .drop { border:1.5px dashed var(--line); border-radius:12px; padding:18px; text-align:center; margin-bottom:14px; }
  .drop.hot { border-color:var(--acc); background:rgba(76,141,255,.08); }
  .drop button { background:var(--acc); color:#fff; border:0; border-radius:9px;
                 padding:10px 18px; font-size:15px; font-weight:600; }
  .hint { display:block; color:var(--dim); font-size:12.5px; margin-top:9px; }
  label.chk { display:inline-flex; align-items:center; gap:6px; color:var(--dim);
              font-size:12.5px; margin-top:10px; }
  .msg { border-radius:9px; padding:9px 12px; margin-bottom:12px; font-size:13.5px; }
  .msg.ok  { background:rgba(55,201,139,.14); color:var(--ok); }
  .msg.bad { background:rgba(255,93,93,.14);  color:var(--bad); }
  #prog:not(:empty) { margin-bottom:12px; }
  .prow { display:flex; align-items:center; gap:9px; font-size:12.5px; padding:3px 0; }
  .pname { flex:0 1 42%; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .pbar { flex:1 1 auto; height:5px; background:var(--line); border-radius:3px; overflow:hidden; }
  .pbar i { display:block; height:100%; width:0; background:var(--acc); transition:width .15s; }
  .ppct { flex:0 0 52px; text-align:right; color:var(--dim); }
  ul.list { list-style:none; margin:0; padding:0; border-top:1px solid var(--line); }
  .row { display:flex; align-items:center; gap:10px; padding:11px 2px;
         border-bottom:1px solid var(--line); }
  .row .name { flex:1 1 auto; min-width:0; color:var(--fg); text-decoration:none;
               overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .row .name .ico { opacity:.75; margin-right:6px; }
  .row .meta { flex:0 0 auto; color:var(--dim); font-size:12px; white-space:nowrap; }
  .row .act { flex:0 0 auto; display:flex; gap:4px; }
  .row .act a, .row .act button { background:none; border:1px solid var(--line); color:var(--dim);
        border-radius:7px; padding:5px 9px; font-size:12px; text-decoration:none; }
  .row .act button:hover, .row .act a:hover { color:var(--fg); border-color:var(--acc); }
  .empty { color:var(--dim); text-align:center; padding:30px 0; font-size:13.5px; }
  footer { color:var(--dim); font-size:11.5px; text-align:center; margin-top:22px; }
</style>
</head>
<body>
<h1>文件传输</h1>
<div class="crumb">@@CRUMB@@</div>

<div class="drop" id="drop">
  <button id="pick">选择文件上传</button>
  <label class="chk"><input type="checkbox" id="ovw"> 覆盖同名文件</label>
  <span class="hint">也可以把文件拖到这里</span>
</div>
<div id="prog"></div>
@@MSG@@
@@LIST@@
<footer>仅监听 127.0.0.1 · 数据不经过任何网络接口</footer>

<script>
(function () {
  var DIR = "@@DIR@@";
  var drop = document.getElementById('drop');
  var input = document.getElementById('pick');
  var list = document.createElement('input');
  list.type = 'file'; list.multiple = true; list.style.display = 'none';
  document.body.appendChild(list);

  function start(files) {
    if (files && files.length) upload(files);
  }
  input.addEventListener('click', function (e) { e.preventDefault(); list.click(); });
  list.addEventListener('change', function () { start(list.files); list.value = ''; });
  ['dragenter', 'dragover'].forEach(function (t) {
    drop.addEventListener(t, function (e) { e.preventDefault(); drop.classList.add('hot'); });
  });
  ['dragleave', 'drop'].forEach(function (t) {
    drop.addEventListener(t, function (e) { e.preventDefault(); drop.classList.remove('hot'); });
  });
  drop.addEventListener('drop', function (e) { start(e.dataTransfer.files); });

  function upload(files) {
    var box = document.getElementById('prog');
    var ovw = document.getElementById('ovw').checked ? '1' : '0';
    var seq = Promise.resolve();
    Array.prototype.forEach.call(files, function (f) {
      seq = seq.then(function () { return one(f, box, ovw); });
    });
    seq.then(function () { location.reload(); });
  }

  function one(f, box, ovw) {
    return new Promise(function (resolve) {
      var row = document.createElement('div');
      row.className = 'prow';
      var n = document.createElement('span'); n.className = 'pname'; n.textContent = f.name;
      var b = document.createElement('span'); b.className = 'pbar'; b.appendChild(document.createElement('i'));
      var p = document.createElement('span'); p.className = 'ppct'; p.textContent = '0%';
      row.appendChild(n); row.appendChild(b); row.appendChild(p);
      box.appendChild(row);
      var bar = b.firstChild;

      var xhr = new XMLHttpRequest();
      xhr.open('POST', '/upload?d=' + encodeURIComponent(DIR) +
                      '&name=' + encodeURIComponent(f.name) + '&overwrite=' + ovw);
      xhr.upload.onprogress = function (e) {
        if (e.lengthComputable) {
          var pc = e.loaded / e.total * 100;
          bar.style.width = pc + '%';
          p.textContent = pc.toFixed(0) + '%';
        }
      };
      xhr.onload = function () {
        if (xhr.status >= 200 && xhr.status < 300) { bar.style.width = '100%'; p.textContent = '完成'; }
        else { p.textContent = '失败 ' + xhr.status; p.style.color = 'var(--bad)'; }
        resolve();
      };
      xhr.onerror = function () { p.textContent = '网络错误'; p.style.color = 'var(--bad)'; resolve(); };
      xhr.send(f);
    });
  }

  document.querySelectorAll('button[data-del]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var name = btn.getAttribute('data-del');
      if (!confirm('确定删除 “' + name + '”？')) return;
      var body = new URLSearchParams({ d: DIR, name: name });
      fetch('/delete', { method: 'POST', body: body })
        .then(function (r) { if (r.ok) location.reload(); else alert('删除失败：' + r.status); });
    });
  });
})();
</script>
</body>
</html>
"""


def render_page(cur: str, entries, msg_html: str = "") -> bytes:
    parts = [p for p in cur.split("/") if p]
    crumb = ['<a href="?d=">根目录</a>']
    acc: list[str] = []
    for p in parts:
        acc.append(p)
        crumb.append("<span>/</span>")
        crumb.append('<a href="?d=%s">%s</a>'
                     % (urllib.parse.quote("/".join(acc)), html.escape(p)))

    rows = []
    for name, is_dir, size, mtime in entries:
        q = urllib.parse.quote(name)
        esc = html.escape(name)
        when = email.utils.formatdate(mtime, localtime=True)[5:22]
        if is_dir:
            full = (cur + "/" + name).strip("/")
            link = '?d=%s' % urllib.parse.quote(full)
            rows.append(
                '<li class="row"><a class="name" href="%s"><span class="ico">📁</span>%s</a>'
                '<span class="meta">%s</span><span class="act"></span></li>'
                % (link, esc, when))
        else:
            base = '/download?d=%s&name=%s' % (urllib.parse.quote(cur), q)
            rows.append(
                '<li class="row">'
                '<a class="name" href="%s" target="_blank" rel="noopener">'
                '<span class="ico">📄</span>%s</a>'
                '<span class="meta">%s</span>'
                '<span class="act">'
                '<a href="%s" target="_blank" rel="noopener">预览</a>'
                '<a href="%s&dl=1">下载</a>'
                '<button data-del="%s">删除</button>'
                '</span></li>'
                % (base + "&inline=1", esc, human_size(size), base + "&inline=1", base, esc))

    body = ('<ul class="list">%s</ul>' % "".join(rows)) if rows else \
           '<div class="empty">这里还没有文件</div>'

    return (PAGE
            .replace("@@CRUMB@@", "".join(crumb))
            .replace("@@DIR@@", html.escape(cur, quote=True))
            .replace("@@MSG@@", msg_html)
            .replace("@@LIST@@", body)
            ).encode("utf-8")


# --------------------------------------------------------------------------- #
# 自签名证书
# --------------------------------------------------------------------------- #

def ensure_cert() -> tuple[Path, Path]:
    cert, key = CERT_DIR / "cert.pem", CERT_DIR / "key.pem"
    if cert.exists() and key.exists():
        return cert, key

    openssl = shutil.which("openssl")
    if not openssl:
        sys.exit("找不到 openssl，请先执行：pkg install openssl-tool")

    CERT_DIR.mkdir(parents=True, exist_ok=True)
    base = [openssl, "req", "-x509", "-newkey", "rsa:2048", "-sha256",
            "-days", "3650", "-nodes",
            "-keyout", str(key), "-out", str(cert), "-subj", "/CN=localhost"]
    with_san = base + ["-addext", "subjectAltName=IP:127.0.0.1,IP:::1,DNS:localhost"]

    r = subprocess.run(with_san, capture_output=True, text=True)
    if r.returncode != 0:
        # 老版本 openssl 没有 -addext
        r = subprocess.run(base, capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit("生成证书失败：\n" + (r.stderr or r.stdout))

    try:
        os.chmod(key, 0o600)
    except OSError:
        pass
    print(f"已生成自签名证书：{cert}")
    return cert, key


# --------------------------------------------------------------------------- #
# 请求处理
# --------------------------------------------------------------------------- #

class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "TermuxFileServer/1.1"
    protocol_version = "HTTP/1.1"

    # ---------- 基础设施 ----------

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    def _send(self, code: int, body=b"", ctype="text/plain; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD" and body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _guard(self) -> bool:
        """只接受回环地址的连接（双保险：socket 本身也只 bind 在 127.0.0.1）。"""
        try:
            ok = ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError:
            ok = False
        if not ok:
            self.close_connection = True
            return False
        return True

    def _authorized(self, q) -> bool:
        if not TOKEN:
            return True
        supplied = (q.get("t") or [""])[0]
        if supplied and secrets.compare_digest(supplied, TOKEN):
            self._set_token_cookie = True
            return True
        cookie = self.headers.get("Cookie") or ""
        for part in cookie.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "t" and v and secrets.compare_digest(v, TOKEN):
                return True
        self._send(401, "未授权：请使用终端里打印的那个带 ?t=... 的完整地址打开。",
                   "text/plain; charset=utf-8")
        return False

    # ---------- 请求体（支持 chunked） ----------

    def _iter_body(self):
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            yield from self._iter_chunked()
            return
        left = int(self.headers.get("Content-Length") or 0)
        while left > 0:
            chunk = self.rfile.read(min(CHUNK, left))
            if not chunk:
                return
            left -= len(chunk)
            yield chunk

    def _iter_chunked(self):
        while True:
            line = self.rfile.readline(65537).strip()
            if b";" in line:
                line = line.split(b";", 1)[0]
            try:
                size = int(line, 16)
            except ValueError:
                return
            if size == 0:
                while True:  # 吃掉 trailer
                    t = self.rfile.readline(65537)
                    if t in (b"\r\n", b"\n", b""):
                        break
                return
            left = size
            while left > 0:
                chunk = self.rfile.read(min(CHUNK, left))
                if not chunk:
                    return
                left -= len(chunk)
                yield chunk
            self.rfile.read(2)

    # ---------- 路由 ----------

    def do_GET(self):
        if not self._guard():
            return
        self._set_token_cookie = False
        try:
            u = urllib.parse.urlsplit(self.path)
            q = urllib.parse.parse_qs(u.query)
            path = urllib.parse.unquote(u.path)
            if not self._authorized(q):
                return
            extra = {"Set-Cookie": f"t={TOKEN}; Path=/; SameSite=Strict"}
            if path in ("/", "/index.html"):
                self._listing(q, extra)
            elif path == "/download":
                self._download(q)
            elif path == "/favicon.ico":
                self._send(204, b"")
            else:
                self._send(404, "404 Not Found")
        except Exception as e:  # noqa: BLE001
            self._fail(e)

    do_HEAD = do_GET

    def do_POST(self):
        if not self._guard():
            return
        self._set_token_cookie = False
        try:
            u = urllib.parse.urlsplit(self.path)
            q = urllib.parse.parse_qs(u.query)
            if not self._authorized(q):
                return
            action = urllib.parse.unquote(u.path)
            if action == "/upload":
                self._upload(q)
            elif action == "/delete":
                self._delete(q)
            elif action == "/mkdir":
                self._mkdir(q)
            else:
                self._send(404, "404 Not Found")
        except Exception as e:  # noqa: BLE001
            self._fail(e)

    def _fail(self, e: Exception):
        if isinstance(e, (BrokenPipeError, ConnectionResetError)):
            self.close_connection = True
            return
        code = 403 if isinstance(e, PermissionError) else 400
        self.log_message("错误: %s", e)
        self._send(code, f"{type(e).__name__}: {e}\n", "text/plain; charset=utf-8")

    # ---------- 各功能 ----------

    def _listing(self, q, extra=None):
        rel = (q.get("d") or [""])[0].strip("/")
        try:
            folder = resolve_inside(rel, must_be_dir=True)
        except (PermissionError, FileNotFoundError):
            rel, folder = "", ROOT
        cur = "" if folder == ROOT else folder.relative_to(ROOT).as_posix()

        entries = []
        for it in sorted(folder.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            try:
                st = it.stat()
            except OSError:
                continue
            entries.append((it.name, it.is_dir(), st.st_size, st.st_mtime))

        msg = ""
        if (q.get("ok") or [""])[0]:
            msg = '<div class="msg ok">%s</div>' % html.escape(q["ok"][0])
        self._send(200, render_page(cur, entries, msg), "text/html; charset=utf-8", extra)

    def _download(self, q):
        name = sanitize_name((q.get("name") or [""])[0])
        rel = (q.get("d") or [""])[0]
        path = resolve_inside(f"{rel}/{name}" if rel else name)
        if not name or not path.is_file():
            return self._send(404, "文件不存在")
        st = path.stat()
        inline = (q.get("inline") or ["0"])[0] == "1"
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if inline and not ctype.startswith(("image/", "text/", "video/", "audio/", "application/pdf")):
            ctype = "application/octet-stream"
        disp = "inline" if inline else "attachment"
        ascii_name = name.encode("ascii", "replace").decode("ascii").replace('"', "_")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(st.st_size))
        self.send_header("Last-Modified", email.utils.formatdate(st.st_mtime, usegmt=True))
        self.send_header("Content-Disposition",
                         '%s; filename="%s"; filename*=UTF-8\'\'%s'
                         % (disp, ascii_name, urllib.parse.quote(name)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(path, "rb") as f:
                shutil.copyfileobj(f, self.wfile, CHUNK)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _upload(self, q):
        name = sanitize_name((q.get("name") or [""])[0])
        if not name:
            return self._send(400, "缺少文件名")
        rel = (q.get("d") or [""])[0]
        folder = resolve_inside(rel, must_be_dir=True)
        target = folder / name
        if target.exists() and (q.get("overwrite") or ["0"])[0] != "1":
            target = unique_path(target)

        part = folder / (target.name + ".part")
        try:
            with open(part, "wb") as f:
                for chunk in self._iter_body():
                    f.write(chunk)
            os.replace(part, target)
        except Exception:
            part.unlink(missing_ok=True)
            raise
        self.log_message("已保存 %s (%s)", target.name, human_size(target.stat().st_size))
        self._send(200, '{"ok":true,"name":"%s"}' % target.name,
                   "application/json; charset=utf-8")

    def _delete(self, q):
        fields = self._form(q)
        name = sanitize_name(fields.get("name", ""))
        rel = fields.get("d", "")
        path = resolve_inside(f"{rel}/{name}" if rel else name)
        if not name or not path.exists():
            return self._send(404, "文件不存在")
        if path.is_dir():
            if any(path.iterdir()):
                return self._send(400, "目录非空，请先删除里面的内容", "text/plain; charset=utf-8")
            path.rmdir()
        else:
            path.unlink()
        self.log_message("已删除 %s", name)
        self._send(200, "ok")

    def _mkdir(self, q):
        fields = self._form(q)
        name = sanitize_name(fields.get("name", ""))
        if not name:
            return self._send(400, "缺少目录名")
        folder = resolve_inside(fields.get("d", ""), must_be_dir=True)
        (folder / name).mkdir(exist_ok=False)
        self._send(200, "ok")

    def _form(self, q) -> dict:
        """同时接受 query 参数和 x-www-form-urlencoded 请求体。"""
        out = {k: v[0] for k, v in q.items() if v}
        n = int(self.headers.get("Content-Length") or 0)
        if 0 < n <= 64 * 1024:
            body = self.rfile.read(n).decode("utf-8", "replace")
            parsed = urllib.parse.parse_qs(body)
            for k, v in parsed.items():
                if v:
                    out[k] = v[0]
        return out


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 16


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #

def main() -> None:
    global ROOT, TOKEN

    # 输出被重定向到日志文件时是块缓冲的，会导致启动横幅迟迟不落盘、
    # 管理脚本等不到"已就绪"。这里改成行缓冲。
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, OSError):
        pass

    ap = argparse.ArgumentParser(description="Termux 本机（回环）HTTPS 文件传输服务器")
    ap.add_argument("-p", "--port", type=int, default=8443, help="监听端口（默认 8443）")
    ap.add_argument("-d", "--dir", default=str(APP_DIR / "files"),
                    help="提供服务的目录（默认脚本目录下的 files/）")
    ap.add_argument("--no-token", action="store_true", help="关闭 URL 令牌校验")
    args = ap.parse_args()

    if not (0 < args.port < 65536):
        sys.exit("端口号必须在 1-65535 之间")

    ROOT = Path(os.path.expanduser(args.dir)).resolve()
    ROOT.mkdir(parents=True, exist_ok=True)
    if not os.access(ROOT, os.R_OK | os.W_OK):
        sys.exit(f"目录不可读写：{ROOT}")

    TOKEN = "" if args.no_token else secrets.token_urlsafe(16)

    cert, key = ensure_cert()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))

    # 关键：只绑定 127.0.0.1，内核会拒绝一切来自 Wi-Fi / 移动网络的连接
    try:
        httpd = Server(("127.0.0.1", args.port), Handler)
    except OSError as e:
        sys.exit(f"端口 {args.port} 监听失败：{e}")
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)

    url = f"https://127.0.0.1:{args.port}/" + (f"?t={TOKEN}" if TOKEN else "")
    bar = "─" * 62
    print(bar)
    print("  文件传输服务器已启动（仅本机回环，外部网络无法访问）")
    print(f"  服务目录 : {ROOT}")
    print(f"  监听地址 : 127.0.0.1:{args.port}")
    print(f"  打开地址 : {url}")
    print("  浏览器提示证书不受信任时，点 [高级] → [继续前往]")
    print("  Ctrl+C 停止")
    print(bar)

    # 收到 SIGTERM（kill / 脚本 stop）时走和 Ctrl+C 相同的清理路径
    def _on_signal(signum, frame):
        raise KeyboardInterrupt

    for name in ("SIGTERM", "SIGHUP", "SIGINT"):
        sig = getattr(signal, name, None)
        if sig is None:          # Windows 上没有 SIGHUP
            continue
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭…")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
