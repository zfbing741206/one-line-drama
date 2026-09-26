# -*- coding: utf-8 -*-
"""proxy_enterprise.py — 企业级本地代理池网关（纯 Python 标准库 + 可选 cryptography，零外部依赖）。

以 Python 实现「Nginx + Squid」双件架构（方案二），作为短剧生成器
drama-gui.exe / drama-cli.exe 的 Agnes 多 key 并发内置代理池，长期运行：

  ┌ 客户端（Agnes 请求，多 key 各自不同出口 IP）
  │   NodeProxy 后端节点（≈Squid）× N：127.0.0.1:53991 .. 53990+N-1
  │   ├─ 每节点绑定一条独立出口线路（公开代理 or 本机直连）
  │   ├─ HTTPS CONNECT 隧道 + HTTP 正向转发
  │   ├─ 出口 IP 抓取/去重（不同节点尽量不同出口）
  │   └─ 每 15s 一次 CONNECT 探测 + 失效代理自动换绑新出口
  ├ LoadBalancer（≈Nginx 负载均衡 + 自动剔除故障节点）
  │   └─ 策略：ip_diverse(默认) / rr / weighted / least_load / random
  │   └─ 健康检查 max_fails=2 + 冷却 30s，剔除后自动摘除；冷却期满自动探测恢复
  ├ EntryProxy 统一入口（≈Nginx 入口，127.0.0.1:8888）
  │   └─ 单一代理地址即可 LB 到健康节点；连不上自动转移下一节点
  ├ ControlAPI jhao104/proxy_pool 兼容薄 API（≈proxy_pool 服务）
  │   ├─ HTTP  http://127.0.0.1:5010   /get/ /delete/ /count/ /nodes /lb /health
  │   └─ HTTPS https://127.0.0.1:8443  同上（自签名证书，首次运行自动生成到 certs/）
  └ UpstreamManager（公开代理抓取/验证/出口IP去重/失效自动剔除换绑）
     抓取源：代理源列表（raw.githubusercontent 等，能抓多少算多少；
     抓取失败或全坏时节点自动降级直连线路，不影响任务，仅失去 IP 隔离）

用法：
  python proxy_enterprise.py                     # 默认配置（读同目录 proxy_enterprise.json）
  python proxy_enterprise.py --nodes 6 --lb ip_diverse
  python proxy_enterprise.py --no-public         # 纯直连模式（最稳定）
  python proxy_enterprise.py --check             # 探测已运行实例的健康快照后退出
  python proxy_enterprise.py --install-task      # 注册 Windows 计划任务开机自启（需管理员）
  python proxy_enterprise.py --uninstall-task    # 移除计划任务

引擎侧 agnes_api.json 只需：
  "proxy_pool_url": "http://127.0.0.1:5010"
（兼容 https://127.0.0.1:8443，但需把自签名证书加入信任存储，一般不必。）

长期运行：
  启动企业代理池.bat        # 隐藏窗口启动 + watchdog 自愈
  --install-task            # 开机器自动拉起（SYSTEM 计划任务，需管理员）
"""
import argparse
import concurrent.futures
import datetime
import http.server
import json
import logging
import logging.handlers
import os
import random
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import ipaddress

BASE = os.path.dirname(os.path.abspath(__file__))
DEFAULTS = {
    "nodes": 6,                  # 后端节点数（≈key 并发上限；默认值，可被 json 覆盖）
    "nodes_cap": 999,            # 节点数上限：配置/启动参数 nodes 不得高于此值
    "public_exit_min": 1,        # 公开出口目标下限（保留 1 个即可，池抓取持续维持）
    "public_exit_max": 2,        # 公开出口目标上限（最多保留 2 个不同出口IP）
    "node_port_base": 53991,     # 节点端口 53991..base+N-1
    "api_port": 5010,            # jhao104 兼容薄 API（http）
    "https_api_port": 8443,      # 同一 API 的 HTTPS 入口（自签名）
    "entry_port": 8888,          # 统一正向入口（Nginx 式，LB+自动转移）
    "lb_strategy": "ip_diverse", # ip_diverse|rr|weighted|least_load|random
    "node_weights": [1, 1, 1],   # weighted 策略权重（循环取模）
    "max_fails": 2,              # 连续失败 N 次摘除节点
    "fail_timeout": 30,         # 摘除后冷却秒数，期满自动探测恢复
    "probe_interval": 15,       # 节点健康探测间隔
    "probe_host": "apihub.agnes-ai.com",
    "probe_port": 443,
    "probe_timeout": 8,
    "upstream_mode": "auto",     # auto=公开代理优先、全坏降级直连；public=仅公开；direct=仅直连
    "fetch_refresh": 300,
    "verify_workers": 12,
    "log_dir": "",               # 默认脚本目录
}

# 公开免费代理源（沿用 proxy_pool_lite 实测结论；抓不动自动跳过、节点转直连）
SOURCES = [
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/all.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
    "https://raw.githubusercontent.com/rl9w2c1/proxy-list/main/proxies_anonymous_http.txt",
]
_IP_PORT = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3}):(\d{2,5})\b")
EXIT_IP_TARGETS = [
    ("https://api.ipify.org?format=json", lambda b: json.loads(b).get("ip")),
    ("https://checkip.amazonaws.com", lambda b: b.decode("utf-8", "replace").strip()),
    ("http://api.ipify.org", lambda b: json.loads(b).get("ip")),
]
AGNES_PROBE = "https://apihub.agnes-ai.com/v1/models"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

log = logging.getLogger("proxy_enterprise")


def strict_tunnel_probe(sock, host, port, timeout=12):
    """在已建立的代理隧道（已回 CONNECT 200 的 raw socket）上做严格 TLS 握手。

    这是反 MITM 的硬门槛：代理若劫持 TLS 换假证书 / 回非 TLS 字节（假代理），
    默认校验（verify=required）会失败 → 该代理不得入池，否则经它出站会泄露
    api_key。返回 True=真隧道且目标证书可被公共 CA 校验。"""
    ctx = ssl.create_default_context()  # 系统 CA 根 + 严格校验
    try:
        ts = ctx.wrap_socket(sock, server_hostname=host)
        ts.settimeout(timeout)
        ts.close()
        return True
    except Exception:
        return False


def _norm_hp(hp):
    hp = (hp or "").strip()
    return hp if "://" in hp else ("http://" + hp if hp else "")


def _connect_ok(head):
    """判断 CONNECT/隧道响应首行是否为 200（兼容 HTTP/1.0、HTTP/1.1、HTTP/2）。

    注意：BaseHTTPRequestHandler 回的 CONNECT 成功是 "HTTP/1.0 200 Connection
    Established"，必须以空格前缀解析状态码，不能 head.startswith(b"200")。
    """
    try:
        line = head.split(b"\r\n", 1)[0]
        parts = line.split(b" ", 2)
        if len(parts) >= 2 and parts[0].startswith(b"HTTP"):
            return int(parts[1]) == 200
    except Exception:
        pass
    return False


def _log_setup(cfg):
    d = cfg.get("log_dir") or BASE
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "proxy_enterprise.log")
    h = logging.handlers.RotatingFileHandler(p, maxBytes=5 * 1024 * 1024,
                                             backupCount=3, encoding="utf-8")
    fmt = logging.Formatter("%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    h.setFormatter(fmt)
    log.setLevel(logging.INFO)
    log.addHandler(h)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    log.addHandler(sh)


# ---------------------------------------------------------------------------
# 证书（HTTPS 控制面；可选依赖 cryptography，缺失时跳过 https api）
# ---------------------------------------------------------------------------
def ensure_cert(cfg):
    cdir = os.path.join(BASE, "certs")
    pem = os.path.join(cdir, "server.pem")
    if os.path.isfile(pem):
        return pem
    try:
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
    except Exception as e:
        log.warning("[cert] 未找到 cryptography 库，HTTPS 控制面禁用（仅 HTTP %d）：%s"
                   % (cfg["api_port"], e))
        return ""
    os.makedirs(cdir, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, u"proxy-enterprise.local"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, u"DramaFactory"),
    ])
    # 注意：必须用 UTC 裸时间。本机时区 UTC+8 时用 datetime.now() 本地时间，
    # 校验器按 UTC 比对会认为 notBefore 在未来 → "certificate is not yet valid"。
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(hours=1))  # 留 1h 余量防时钟偏移
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.SubjectAlternativeName([
                x509.DNSName(u"proxy-enterprise.local"),
                x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                critical=False)
            .sign(key, hashes.SHA256()))
    with open(pem, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
        f.write(key.private_bytes(serialization.Encoding.PEM,
                                  serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    log.info("[cert] 已生成自签名证书 %s（HTTPS 控制面可用；如走 https 池地址需信任该证书）" % pem)
    return pem


# ---------------------------------------------------------------------------
# 公开上游管理器（抓取 / 验证 HTTPS 能力 / 出口 IP 去重 / 失效剔除）
# ---------------------------------------------------------------------------
class UpstreamManager:
    """公开代理抓取与验证：只放行「验证过 HTTPS/CONNECT 能力」的代理，
    按出口 IP 去重分配给节点（不同节点尽量不同出口）。"""

    def __init__(self, cfg, enabled=True):
        self.cfg = cfg
        self.enabled = enabled and cfg["upstream_mode"] != "direct"
        self._lock = threading.Lock()
        self._verified = {}    # "http://h:p" -> exit_ip
        self._order = []
        self._rr = 0
        self._cand = set()
        self._cand_lock = threading.Lock()
        if self.enabled:
            threading.Thread(target=self._fetch_loop, daemon=True,
                             name="up-fetcher").start()
            threading.Thread(target=self._verify_loop, daemon=True,
                             name="up-verifier").start()

    # ---- 候选 ----
    def _fetch_loop(self):
        while True:
            for s in SOURCES:
                self._fetch_one(s)
            time.sleep(int(self.cfg.get("fetch_refresh", 300)))

    def _fetch_one(self, url):
        try:
            req = urllib.request.Request(url, headers=UA)
            data = urllib.request.urlopen(req, timeout=25).read().decode("utf-8", "replace")
        except Exception as e:
            log.info("[fetch] %s 失败(%s)，跳过（源不可达不影响任务，节点自动走直连）"
                     % (url[:60], type(e).__name__))
            return
        hps = set()
        for m in _IP_PORT.finditer(data):
            p = int(m.group(2))
            if 0 < p <= 65535:
                hps.add("%s:%s" % (m.group(1), p))
        for m in re.finditer(r"https?://\d{1,3}(?:\.\d{1,3}){3}:\d{2,5}", data):
            hps.add(m.group(0).split("://", 1)[1])
        with self._cand_lock:
            new = 0
            for hp in hps:
                if hp not in self._cand and _norm_hp(hp) not in self._verified:
                    self._cand.add(hp)
                    new += 1
        log.info("[fetch] %s → 新增候选 %d（候选共 %d，已验证 %d）"
                 % (url[:50], new, len(self._cand), len(self._verified)))

    def _verify_loop(self):
        while True:
            with self._cand_lock:
                batch = list(self._cand)[: int(self.cfg.get("verify_workers", 12)) * 4]
            if not batch:
                time.sleep(2)
                continue
            with concurrent.futures.ThreadPoolExecutor(
                    max_workers=int(self.cfg.get("verify_workers", 12))) as ex:
                futs = {ex.submit(self._verify_one, hp): hp for hp in batch}
                for fut in concurrent.futures.as_completed(futs, timeout=150):
                    hp = futs[fut]
                    try:
                        res = fut.result()
                    except Exception:
                        res = None
                    if res is not None:
                        with self._cand_lock:
                            self._cand.discard(hp)
            c, ipn = self.stats()
            log.info("[verify] 池内 %d 可用 / %d 出口IP" % (c, ipn))

    def _verify_one(self, hp):
        """验证：1) 必须支持 HTTPS（CONNECT 到 probe 主机） 2) 抓出口 IP。"""
        url = _norm_hp(hp)
        uh = urllib.parse.urlsplit(url)
        # 1) HTTPS/CONNECT 能力（ssl 支持硬性要求）：经该代理隧道拨到 probe 主机，
        #    且必须通过严格 TLS 校验（反 MITM / 假代理，保护 api_key 不出轨）
        ok_https = False
        try:
            raw = socket.create_connection((uh.hostname, uh.port), timeout=10)
            raw.sendall(("CONNECT %s:%d HTTP/1.1\r\nHost: %s\r\n\r\n"
                         % (self.cfg["probe_host"], self.cfg["probe_port"],
                            self.cfg["probe_host"])).encode())
            head = raw.recv(4096)
            if b" 200 " in head:  # 响应状态行 "HTTP/1.x 200 ..."
                ok_https = strict_tunnel_probe(raw, self.cfg["probe_host"],
                                               self.cfg["probe_port"])
            raw.close()
        except Exception:
            pass
        if not ok_https:
            return None  # 不支持真隧道 HTTPS 的代理直接剔除（含 MITM/假代理）
        # 2) 抓出口 IP（https 目标经该代理）
        for target, parse in EXIT_IP_TARGETS:
            try:
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({"http": url, "https": url}))
                req = urllib.request.Request(target, headers=UA)
                with opener.open(req, timeout=12) as r:
                    ip = parse(r.read())
                    if ip:
                        self.accept(hp, str(ip))
                        return str(ip)
            except Exception:
                continue
        # 3) 出口抓不到但 HTTPS 通 → 也放行（出口未知，去重按 URL）
        self.accept(hp, "")
        return ""

    def accept(self, hp, exit_ip):
        url = _norm_hp(hp)
        cap_max = int(self.cfg.get("public_exit_max", 2) or 0)
        with self._lock:
            if url in self._verified:
                return False
            # 出口 IP 去重：同出口已有可用代理则跳过
            if exit_ip:
                for u, ip in self._verified.items():
                    if ip == exit_ip:
                        return False
            # 公开出口上限：池内「已验证出口」数量封顶 public_exit_max（默认 2），
            # 达到上限后新代理不再入池（保持 1~2 个稳定出口，避免出口频繁轮换）
            alive = [u for u in self._order if u in self._verified]
            if cap_max and len(alive) >= cap_max:
                return False
            self._verified[url] = exit_ip or ""
            self._order.append(url)
            return True

    def reject(self, hp_or_url, why=""):
        url = _norm_hp(hp_or_url)
        with self._lock:
            self._verified.pop(url, None)
            if url in self._order:
                self._order.remove(url)
        log.info("[up] 剔除失效出口 %s（%s）" % (url, why or "客户端/健康检查"))

    def stats(self):
        with self._lock:
            n_alive = len([u for u in self._order if u in self._verified])
            ips = {self._verified[u] for u in self._order
                   if u in self._verified and self._verified[u]}
            return n_alive, len(ips)

    def assign(self, avoid_ips):
        """轮换分配一个未被他节点占用的出口（IP-diverse）。池空 → None（直连）。"""
        with self._lock:
            order = [u for u in self._order if u in self._verified]
            if not order:
                return None
            n = len(order)
            for i in range(n):
                cand = order[(self._rr + i) % n]
                ip = self._verified.get(cand, "")
                if ip and ip in avoid_ips:
                    continue
                self._rr = (self._rr + i + 1) % n
                return cand, ip
            return order[0], self._verified.get(order[0], "")


# ---------------------------------------------------------------------------
# 节点（≈Squid）：本地监听，CONNECT 隧道 / HTTP 转发到自身出口线路
# ---------------------------------------------------------------------------
class NodeState:
    def __init__(self, idx, port):
        self.idx = idx
        self.port = port
        self.srv = None
        self.upstream = None      # "http://h:p" or None(直连)
        self.exit_ip = ""
        self.kind = "direct"     # direct | public
        self.active = 0          # 当前连接数
        self.fails = 0           # 连续探测失败次数
        self.up_fails = 0        # 连续上游严格隧道探测失败次数（public 节点）
        self.down = False
        self.down_until = 0.0
        self.last_ok = 0.0
        self.lock = threading.RLock()


class NodeHandler(http.server.BaseHTTPRequestHandler):
    """后端节点处理器：节点自身不 LB——所有流量都打在本机，每个节点绑定固定出口。"""
    server_version = "DramaProxyNode/1.0"

    def log_message(self, *a):
        pass

    @property
    def node(self):
        return self.server.node

    def _upstream_locked(self):
        """取本节点当前出口（锁内读，避免探测/换绑竞态）。"""
        with self.node.lock:
            return self.node.upstream, self.node.exit_ip, self.node.kind

    # ---------- HTTPS CONNECT 隧道 ----------
    def do_CONNECT(self):
        target = self.path
        up, _ip, _kind = self._upstream_locked()
        with self.node.lock:
            self.node.active += 1
        up_sock = None
        try:
            if up:
                uh = urllib.parse.urlsplit(up)
                up_sock = socket.create_connection((uh.hostname, uh.port), timeout=15)
                up_sock.sendall(("CONNECT %s HTTP/1.1\r\nHost: %s\r\n\r\n" % (target, target)).encode())
                up_sock.settimeout(30)
                head = up_sock.recv(4096)
                if not _connect_ok(head):
                    raise IOError("upstream CONNECT rejected: %s" % head[:60])
                # 按 RFC 必须回 200 升级后继续裸管道（已回 200）
            else:
                host, port = target.rsplit(":", 1)
                up_sock = socket.create_connection((host, int(port)), timeout=15)
            self.send_response(200, "Connection Established")
            self.end_headers()
            self._relay(up_sock)
        except Exception as e:
            try:
                self.send_response(502, "Bad Gateway")
                self.end_headers()
            except Exception:
                pass
            log.info("[node%0d] CONNECT %s 失败：%s" % (self.node.idx, target, str(e)[:90]))
        finally:
            with self.node.lock:
                self.node.active -= 1
            for s in (up_sock, self.connection):
                try:
                    s.close()
                except Exception:
                    pass

    def _relay(self, a):
        def pump(x, y):
            try:
                while True:
                    data = x.recv(16384)
                    if not data:
                        break
                    y.sendall(data)
            except Exception:
                pass
            try:
                y.shutdown(socket.SHUT_WR)
            except Exception:
                pass
        t1 = threading.Thread(target=pump, args=(self.connection, a), daemon=True)
        t2 = threading.Thread(target=pump, args=(a, self.connection), daemon=True)
        t1.start(); t2.start()
        t1.join(); t2.join()

    # ---------- HTTP 正向（绝对 URL） ----------
    def do_GET(self):
        self._forward("GET")

    def do_POST(self):
        self._forward("POST")

    def _forward(self, method):
        up, _ip, _kind = self._upstream_locked()
        ln = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(ln) if ln else None
        target = self.path if self.path.startswith("http") else (
            "http://%s/%s" % (self.headers.get("Host", ""), self.path.lstrip("/")))
        with self.node.lock:
            self.node.active += 1
        try:
            opener = (urllib.request.build_opener(
                          urllib.request.ProxyHandler({"http": up, "https": up}))
                      if up else urllib.request.build_opener())
            req = urllib.request.Request(target, data=body, method=method)
            for h, v in self.headers.items():
                if h.lower() in ("proxy-connection", "connection", "host"):
                    continue
                try:
                    req.add_header(h, v)
                except Exception:
                    pass
            with opener.open(req, timeout=60) as r:
                data = r.read()
            self.send_response(r.status)
            for h, v in r.headers.items():
                if h.lower() in ("transfer-encoding", "connection", "content-encoding"):
                    continue
                self.send_header(h, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except urllib.error.HTTPError as e:
            data = e.read()
            self.send_response(e.code)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            log.info("[node%0d] 转发 %s 失败：%s" % (self.node.idx, target[:80], str(e)[:90]))
            try:
                self.send_response(502)
                self.send_header("Content-Length", "0")
                self.end_headers()
            except Exception:
                pass
        finally:
            with self.node.lock:
                self.node.active -= 1


def _make_node_server(port, node):
    cls = type("Node_%d" % port, (NodeHandler,), {})
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), cls)
    srv.daemon_threads = True
    srv.node = node
    return srv


# ---------------------------------------------------------------------------
# 企业级网关：节点 + 健康检查 + LB + 入口 + 控制 API
# ---------------------------------------------------------------------------
class Enterprise:
    TASK_NAME = "DramaProxyEnterprise"

    def __init__(self, cfg, public=True):
        self.cfg = cfg
        self.nodes = []
        self.lb_lock = threading.RLock()
        self.lb_strategy = cfg["lb_strategy"]
        self.weight_cycle = 0
        self.rr = 0
        self.upstream_mgr = UpstreamManager(cfg, enabled=public)
        self.public_mode = cfg["upstream_mode"] != "direct"
        self._api_rr = 0  # 连接级/池取用的全局轮转指针
        # 先按当前可用出口给每个节点绑出口
        self._assign_all()

    # ---------- 节点出口绑定 ----------
    def _occupy_ips(self, skip=None):
        out = set()
        for n in self.nodes:
            if n is skip:
                continue
            with n.lock:
                if n.exit_ip:
                    out.add(n.exit_ip)
        return out

    def _assign_all(self):
        for n in self.nodes:
            self._assign(n, force=False)

    def _assign(self, node, force=False, why=""):
        """给节点（重新）绑定出口线路：upstream_mode=public 且池有空位 → 公开代理；
        否则 → 直连。force=True 时（故障剔除）跳过当前出口重新选。"""
        skip_self = None
        with self.lb_lock:
            if force:
                cur_up, cur_ip, _ = None, "", ""
                with node.lock:
                    cur_up, cur_ip = node.upstream, node.exit_ip
                if cur_up:
                    self.upstream_mgr.reject(cur_up, "node%d 剔除重绑(%s)" % (node.idx, why))
                    skip_self = cur_ip
            avoid = self._occupy_ips(skip=node)
            if self.public_mode and self.upstream_mgr.enabled:
                got = self.upstream_mgr.assign(avoid if not skip_self else
                                               avoid | ({skip_self} if skip_self else set()))
            else:
                got = None
            if got:
                url, ip = got
                with node.lock:
                    node.upstream = url
                    node.exit_ip = ip
                    node.kind = "public"
                log.info("[node%0d] 绑定公开出口 %s（出口IP %s）"
                          % (node.idx, url, ip or "?"))
            else:
                with node.lock:
                    node.upstream = None
                    node.exit_ip = ""
                    node.kind = "direct"
                log.info("[node%0d] 绑定直连线路（无可用公开出口或 direct 模式）" % node.idx)

    # ---------- 节点起服 ----------
    def start_nodes(self):
        for i in range(self.cfg["nodes"]):
            n = NodeState(i, self.cfg["node_port_base"] + i)
            self.nodes.append(n)
        self._assign_all()
        for n in self.nodes:
            try:
                n.srv = _make_node_server(n.port, n)
            except OSError as e:
                log.warning("[node%0d] 端口 %d 占用（%s），该节点停用"
                            % (n.idx, n.port, e))
                n.srv = None
                continue
            threading.Thread(target=n.srv.serve_forever, daemon=True,
                             name="node-%d" % n.idx).start()
            log.info("[node%0d] 监听 127.0.0.1:%d（%s）"
                     % (n.idx, n.port, n.kind))

    # ---------- 健康检查（max_fails / fail_timeout 自动剔除 + 恢复） ----------
    def _probe_node(self, n):
        """活性探测：只测节点 listener 是否 accept（≈Nginx 探 Squid 自身存活）。

        不再让节点去拨外网目标——本机直连到 agnes 的出站路径会间歇被 reset
        （实测），若把「出口能否到 probe_host」算进节点健康，全部节点会被误摘、
        入口恒 503。出口线路的失效由引擎 /delete/ 剔除换绑 + UpstreamManager
        周期验证处理，两者职责分离。"""
        try:
            s = socket.create_connection(("127.0.0.1", n.port),
                                         timeout=min(int(self.cfg["probe_timeout"]), 5))
            s.close()
            return True
        except Exception:
            return False

    # ---------- 出口自愈（使用期）：对 public 节点做「经节点隧道 + 严格 TLS」探测 ----------
    def _probe_upstream(self, n):
        """经本节点隧道拨 probe 主机，并在隧道内做严格 TLS 校验（反 MITM）。

        public 节点专用：其绑定的公开代理若中途失效 / 做 TLS 中间人，
        探测失败 → up_fails += 1；连续 2 次 → 剔除该出口并自动换绑下一出口。
        direct 节点无上游，恒 True。"""
        with n.lock:
            if n.kind != "public" or not n.upstream:
                return True
            up = n.upstream
        uh = urllib.parse.urlsplit(up)
        try:
            s = socket.create_connection((uh.hostname, uh.port),
                                         timeout=self.cfg["probe_timeout"])
            s.sendall(("CONNECT %s:%d HTTP/1.1\r\nHost: %s\r\n\r\n"
                       % (self.cfg["probe_host"], self.cfg["probe_port"],
                          self.cfg["probe_host"])).encode())
            head = s.recv(4096)
            if not _connect_ok(head):
                return False
            return strict_tunnel_probe(s, self.cfg["probe_host"],
                                       self.cfg["probe_port"])
        except Exception:
            return False

    def health_loop(self):
        iv = self.cfg["probe_interval"]
        mx = self.cfg["max_fails"]
        ft = self.cfg["fail_timeout"]
        while True:
            now = time.time()
            rebinds = []
            for n in self.nodes:
                with n.lock:
                    if n.down:
                        if now >= n.down_until:
                            log.info("[health] node%0d 冷却期满，开始探测恢复…" % n.idx)
                        else:
                            # 冷却期内仍失败 → 顺延冷却（防节点永久摘除 + 日志刷屏）
                            n.down_until = now + ft
                            continue
                    ok = self._probe_node(n)
                if ok:
                    with n.lock:
                        was = n.down
                        n.fails = 0
                        n.down = False
                        n.last_ok = now
                        if was:
                            log.info("[health] node%0d 恢复健康（出口 %s）"
                                     % (n.idx, n.exit_ip or "直连"))
                else:
                    with n.lock:
                        n.fails += 1
                        if n.down:
                            n.down_until = now + ft  # 顺延冷却（修：旧逻辑不再更新 down_until）
                        elif n.fails >= mx:
                            n.down = True
                            n.down_until = now + ft
                            log.warning("[health] node%0d 连续 %d 次探测失败，摘除 %ds"
                                        "（冷却期满自动探测恢复）" % (n.idx, n.fails, ft))
                            rebinds.append(n)
            # 锁外换绑（_assign 内部拿 lb_lock，避免与节点锁交叉持有导致死锁）
            for n in rebinds:
                self._assign(n, force=True, why="健康检查剔除")
            # 出口自愈（使用期）：public 节点绑定的公开代理中途失效/被 MITM →
            # 严格隧道探测连续 2 次失败 → 剔除该出口并自动换绑池内下一条
            up_rebinds = []
            for n in self.nodes:
                with n.lock:
                    is_pub = n.kind == "public" and not n.down and n.active == 0
                if not is_pub:
                    continue
                if self._probe_upstream(n):
                    with n.lock:
                        n.up_fails = 0
                else:
                    with n.lock:
                        n.up_fails += 1
                        if n.up_fails >= 2:
                            log.warning("[health] node%0d 出口 %s 连续 %d 次严格隧道探测失败"
                                        "（代理失效或 TLS 中间人），剔除并换绑下一出口"
                                        % (n.idx, n.upstream, n.up_fails))
                            n.up_fails = 0
                            up_rebinds.append(n)
            for n in up_rebinds:
                self._assign(n, force=True, why="出口自愈")
            # 再均衡（每分钟一次）：启动时公开源还没抓到代理 → 节点全 direct；
            # 池里后来有验证通过的 HTTPS 出口了，把空闲的直连节点升级成公开出口
            # （只升 direct 节点、不动 public/故障节点，升一次即稳定，无反复抖动）
            if (self.public_mode and self.upstream_mgr.enabled
                    and int(now) % 60 < iv):
                pub, _pub_ips = self.upstream_mgr.stats()
                if pub > 0:
                    for n in self.nodes:
                        with n.lock:
                            direct = n.kind == "direct" and not n.down
                        if direct:
                            self._assign(n, force=False, why="出口再均衡")
            time.sleep(iv)

    # ---------- 负载均衡（灵活策略 + 自动转移） ----------
    def _healthy(self):
        now = time.time()
        out = []
        for n in self.nodes:
            with n.lock:
                if n.down and now < n.down_until:
                    continue
                out.append(n)
        return out

    def api_pick(self):
        """连接级 / 池 /get 选节点：健康节点轮转（每次调用尽量不同节点 →
        不同出口；引擎侧防碰撞重试叠加后实现「每 key 不同出口 IP」）。"""
        hs = self._healthy()
        if not hs:
            return None
        with self.lb_lock:
            self._api_rr = (self._api_rr + 1) % len(hs)
            return hs[self._api_rr - 1]

    def lb_pick(self):
        hs = self._healthy()
        if not hs:
            return None
        s = self.lb_strategy
        if s == "least_load":
            return min(hs, key=lambda n: n.active)
        if s == "random":
            return random.choice(hs)
        if s == "weighted":
            ws = self.cfg["node_weights"] or [1]
            pool = []
            for n in hs:
                w = int(ws[n.idx % len(ws)])
                pool.extend([n] * max(1, w))
            with self.lb_lock:
                self.weight_cycle += 1
                return pool[self.weight_cycle % len(pool)] if pool else hs[0]
        if s == "rr":
            with self.lb_lock:
                self.rr = (self.rr + 1) % len(hs)
                return hs[self.rr - 1]
        # 默认 ip_diverse：出口 IP 互不重复优先，撞了再放行
        hs = sorted(hs, key=lambda n: (n.exit_ip == "", n.idx))
        seen, picked = set(), None
        for n in hs:
            ip = n.exit_ip
            if not ip or ip not in seen:
                picked = n
                break
        return picked or hs[0]

    # ---------- 入口（≈Nginx 统一入口，自动转移） ----------
    class EntryHandler(http.server.BaseHTTPRequestHandler):
        server_version = "DramaProxyEntry/1.0"

        def log_message(self, *a):
            pass

        @property
        def ent(self):
            return self.server.ent

        def do_CONNECT(self):
            target = self.path
            tried = 0
            while tried < 3:
                n = self.ent.api_pick()
                if n is None:
                    break
                tried += 1
                try:
                    up = socket.create_connection(("127.0.0.1", n.port), timeout=10)
                    up.sendall(("CONNECT %s HTTP/1.1\r\nHost: %s\r\n\r\n"
                                % (target, target)).encode())
                    up.settimeout(30)
                    head = up.recv(128)
                    if not _connect_ok(head):
                        raise IOError("node 502")
                except Exception as e:
                    log.info("[entry] node%0d 隧道失败（%s），自动转移下一节点"
                             % (n.idx, str(e)[:60]))
                    continue
                self.send_response(200, "Connection Established")
                self.end_headers()
                self._relay(up)
                return
            try:
                self.send_response(503, "No Healthy Node")
                self.end_headers()
            except Exception:
                pass

        def _relay(self, a):
            def pump(x, y):
                try:
                    while True:
                        d = x.recv(16384)
                        if not d:
                            break
                        y.sendall(d)
                except Exception:
                    pass
            t1 = threading.Thread(target=pump, args=(self.connection, a), daemon=True)
            t2 = threading.Thread(target=pump, args=(a, self.connection), daemon=True)
            t1.start(); t2.start()
            t1.join(); t2.join()
            try:
                a.close()
            except Exception:
                pass

        def do_GET(self):
            self._forward("GET")

        def do_POST(self):
            self._forward("POST")

        def _forward(self, method):
            """纯 HTTP 正向：手动转发到健康节点（保留原始目标 URL，含查询串），
            节点再经自身出口线路转发。连接失败自动转移下一节点。"""
            ln = int(self.headers.get("Content-Length", 0) or 0)
            body = self.rfile.read(ln) if ln else None
            for _ in range(3):
                n = self.ent.api_pick()
                if n is None:
                    try:
                        self.send_response(503)
                        self.end_headers()
                    except Exception:
                        pass
                    return
                try:
                    s = socket.create_connection(("127.0.0.1", n.port), timeout=10)
                    lines = ["%s %s HTTP/1.1" % (method, self.path),
                             "Host: %s" % (self.headers.get("Host") or "127.0.0.1")]
                    for k, v in self.headers.items():
                        if k.lower() in ("host", "proxy-connection", "connection"):
                            continue
                        lines.append("%s: %s" % (k, v))
                    s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1", "replace"))
                    if body:
                        s.sendall(body)
                    # 读响应头（节点固定带 Content-Length）
                    hdr = b""
                    while b"\r\n\r\n" not in hdr:
                        chunk = s.recv(8192)
                        if not chunk:
                            raise IOError("node closed connection")
                        hdr += chunk
                    head, rest = hdr.split(b"\r\n\r\n", 1)
                    cl = 0
                    status = 200
                    for line in head.decode("latin-1").split("\r\n"):
                        if line.startswith("HTTP/"):
                            try:
                                status = int(line.split()[1])
                            except Exception:
                                pass
                        elif line.lower().startswith("content-length:"):
                            cl = int(line.split(":", 1)[1].strip() or 0)
                    data = rest
                    while len(data) < cl:
                        c2 = s.recv(65536)
                        if not c2:
                            break
                        data += c2
                    s.close()
                    self.send_response(status)
                    for line in head.decode("latin-1").split("\r\n"):
                        if line.startswith("HTTP/") or not line.strip():
                            continue
                        k, _, v = line.partition(":")
                        if k.lower() in ("content-length", "transfer-encoding",
                                         "connection"):
                            continue
                        self.send_header(k.strip(), v.strip())
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                except Exception as e:
                    log.info("[entry] 节点 %d 转发失败（%s），自动转移…"
                             % (n.idx, str(e)[:80]))
                    continue

    def start_entry(self):
        if not self.cfg["entry_port"]:
            return
        cls = type("Entry", (self.EntryHandler,), {})
        try:
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", self.cfg["entry_port"]), cls)
        except OSError as e:
            log.warning("[entry] 端口 %d 占用（%s），入口停用；其他组件仍可用"
                        % (self.cfg["entry_port"], e))
            return
        srv.daemon_threads = True
        srv.ent = self
        threading.Thread(target=srv.serve_forever, daemon=True,
                         name="entry").start()
        log.info("[entry] 统一入口监听 127.0.0.1:%d（LB %s + 连接失败自动转移）"
                 % (self.cfg["entry_port"], self.lb_strategy))

    # ---------- jhao104 兼容控制 API ----------
    class ApiHandler(http.server.BaseHTTPRequestHandler):
        server_version = "DramaProxyEnterprise/1.0"

        def log_message(self, *a):
            pass

        @property
        def ent(self):
            return self.server.ent

        def _send(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            ent = self.ent
            parsed = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(parsed.query)
            path = (parsed.path.rstrip("/") or "/").lower()
            if path in ("/get", "/get/"):
                n = ent.api_pick()
                if n:
                    with n.lock:
                        self._send({"proxy": "http://127.0.0.1:%d" % n.port,
                                    "exit_ip": n.exit_ip,
                                    "kind": n.kind, "code": 1})
                else:
                    self._send({"proxy": "", "code": 0,
                                "msg": "无健康节点（全部摘除中，冷却后自动恢复）"})
            elif path in ("/delete", "/delete/"):
                host = (q.get("proxy") or [""])[0]
                # 节点 URL（127.0.0.1:5399x）→ 强制摘除该节点并换出口；
                # 公开代理 h:p → 剔除上游
                m = re.match(r"(?:\d{1,3}\.){3}\d{1,3}:\d+", host)
                with ent.lb_lock:
                    target = None
                    for n in ent.nodes:
                        if ":%d" % n.port in host:
                            target = n
                            break
                if target:
                    with target.lock:
                        target.down = True
                        target.down_until = time.time() + ent.cfg["fail_timeout"]
                        target.fails = ent.cfg["max_fails"]
                    ent._assign(target, force=True, why="客户端 /delete 剔除")
                    self._send({"ok": True, "deleted": host,
                                 "note": "节点已摘除并换出口", "code": 1})
                elif m:
                    ent.upstream_mgr.reject(host, "客户端 /delete 剔除")
                    self._send({"ok": True, "deleted": host, "code": 1})
                else:
                    self._send({"ok": False, "code": 0, "msg": "无法识别的代理地址"})
            elif path in ("/count", "/count/"):
                c, ipn = ent.upstream_mgr.stats() if ent.upstream_mgr.enabled else (0, 0)
                hs = len(ent._healthy())
                self._send({"count": hs, "healthy": hs, "nodes": len(ent.nodes),
                             "public_upstream": c, "exit_ips": ipn, "code": 1})
            elif path in ("/nodes", "/nodes/"):
                out = []
                for n in ent.nodes:
                    with n.lock:
                        out.append({"idx": n.idx, "port": n.port,
                                    "kind": n.kind, "upstream": n.upstream or "",
                                    "exit_ip": n.exit_ip, "active": n.active,
                                    "fails": n.fails, "down": n.down,
                                    "last_ok": n.last_ok})
                self._send({"nodes": out, "code": 1})
            elif path in ("/lb", "/lb/"):
                s = (q.get("strategy") or [None])[0]
                if s:
                    if s in ("ip_diverse", "rr", "weighted", "least_load", "random"):
                        ent.lb_strategy = s
                        log.info("[lb] 策略切为 %s" % s)
                    else:
                        self._send({"ok": False, "code": 400,
                                    "msg": "未知策略 %s（可选 ip_diverse/rr/weighted/least_load/random）" % s})
                        return
                self._send({"strategy": ent.lb_strategy, "code": 1})
            elif path in ("/", "/health", "/health/"):
                hs = len(ent._healthy())
                c, ipn = ent.upstream_mgr.stats() if ent.upstream_mgr.enabled else (0, 0)
                self._send({"ok": hs > 0, "healthy": hs, "nodes": len(ent.nodes),
                            "public_upstream": c, "exit_ips": ipn,
                            "lb_strategy": ent.lb_strategy,
                            "ts": int(time.time())})
            else:
                self._send({"code": 404, "msg": "not found"}, 404)

    def start_api(self, https_pem=""):
        """返回 True=HTTP 控制面已就绪；False=端口被占（调用方应退出，避免双实例打架）。"""
        api_cls = type("Api", (self.ApiHandler,), {})
        try:
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", self.cfg["api_port"]), api_cls)
        except OSError as e:
            log.error("[api] 端口 %d 被占用（%s）。若旧版「启动代理池.bat」(proxy_pool_lite) "
                      "还在跑请先关掉它；或改 proxy_enterprise.json 的 api_port。"
                      % (self.cfg["api_port"], e))
            return False
        srv.daemon_threads = True
        srv.ent = self
        threading.Thread(target=srv.serve_forever, daemon=True, name="api").start()
        log.info("[api] jhao104 兼容薄 API：http://127.0.0.1:%d （/get/ /delete/ /count/ /nodes /lb /health）"
                 % self.cfg["api_port"])
        if https_pem and self.cfg["https_api_port"]:
            try:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.load_cert_chain(certfile=https_pem)

                # 逐连接 TLS 握手：覆盖 get_request（serve_forever 主循环每次
                # accept 时调用它），握手成功才返回连接交给 handler 线程。
                # （Windows 上"构造后 wrap 监听 socket"会让 selector 注册的
                # 原始 fd 失效，第二个连接后不再可读，故不用那种方式。）
                class _HttpsSrv(http.server.ThreadingHTTPServer):
                    _tls = None

                    def get_request(self):
                        raw, addr = self.socket.accept()
                        try:
                            conn = self._tls.wrap_socket(raw, server_side=True)
                        except Exception:
                            raw.close()
                            raise
                        return conn, addr

                h = _HttpsSrv(("127.0.0.1", self.cfg["https_api_port"]), api_cls)
                h.daemon_threads = True
                h.ent = self
                h._tls = ctx
                threading.Thread(target=h.serve_forever, daemon=True, name="api-https").start()
                log.info("[api] HTTPS 控制面：https://127.0.0.1:%d （自签名 %s）"
                         % (self.cfg["https_api_port"], os.path.basename(https_pem)))
            except Exception as e:
                log.warning("[api] HTTPS 控制面启动失败：%s" % e)
        return True

    # ---------- 计划任务（开机自启） ----------
    def install_task(self):
        py = sys.executable
        script = os.path.abspath(__file__)
        tr = '"%s" -X utf8 "%s" --watchdog' % (py, script)
        rc = subprocess.call(["schtasks", "/Create", "/F", "/SC", "ONSTART",
                              "/RU", "SYSTEM", "/TN", self.TASK_NAME, "/TR", tr],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if rc == 0:
            log.info("[task] 已注册 SYSTEM 计划任务 %s（开机自启，watchdog 模式）" % self.TASK_NAME)
        else:
            log.error("[task] 注册失败 rc=%d。需以管理员运行本脚本；命令：schtasks /Create /F "
                      "/SC ONSTART /RU SYSTEM /TN %s /TR \"%s\"" % (rc, self.TASK_NAME, tr))

    def uninstall_task(self):
        rc = subprocess.call(["schtasks", "/Delete", "/F", "/TN", self.TASK_NAME],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        log.info("[task] 计划任务移除 rc=%d" % rc)

    @staticmethod
    def check_instance(port):
        """--check：探测已在运行的实例（HTTP 控制面）。"""
        try:
            with urllib.request.urlopen(
                    "http://127.0.0.1:%d/health" % port, timeout=5) as r:
                d = json.loads(r.read().decode())
            print(json.dumps(d, ensure_ascii=False, indent=2))
            if d.get("healthy"):
                with urllib.request.urlopen(
                        "http://127.0.0.1:%d/nodes" % port, timeout=5) as r2:
                    nd = json.loads(r2.read().decode())
                for n in nd.get("nodes", []):
                    print("  node%-2d :%d %-8s upstream=%-28s exit=%s active=%d down=%s"
                          % (n["idx"], n["port"], n["kind"],
                             n["upstream"] or "(直连)", n["exit_ip"] or "-",
                             n["active"], n["down"]))
            return 0
        except Exception as e:
            print("实例未运行或不可达（127.0.0.1:%d）：%s" % (port, e))
            print("先启动：启动企业代理池.bat（或 python proxy_enterprise.py）")
            return 1


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def load_cfg():
    p = os.path.join(BASE, "proxy_enterprise.json")
    cfg = dict(DEFAULTS)
    if os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                cfg.update(json.load(f) or {})
        except Exception as e:
            log.warning("配置文件读取失败，用默认：%s" % e)
    return cfg


def main():
    ap = argparse.ArgumentParser(description="企业级本地代理池网关（Nginx+Squid 等价实现）")
    ap.add_argument("--nodes", type=int)
    ap.add_argument("--lb", choices=["ip_diverse", "rr", "weighted", "least_load", "random"])
    ap.add_argument("--api-port", type=int)
    ap.add_argument("--entry-port", type=int)
    ap.add_argument("--no-public", action="store_true", help="纯直连模式")
    ap.add_argument("--public-only", action="store_true", help="只用公开代理（不降级直连）")
    ap.add_argument("--check", action="store_true", help="探测已运行实例并退出")
    ap.add_argument("--watchdog", action="store_true", help="计划任务/批处理使用的标记（主循环自带自愈，等价）")
    ap.add_argument("--install-task", action="store_true", help="注册开机自启计划任务（需管理员）")
    ap.add_argument("--uninstall-task", action="store_true")
    a = ap.parse_args()

    cfg = load_cfg()
    if a.nodes:
        cfg["nodes"] = a.nodes
    # 节点数上限钳制：配置/启动参数的 nodes 不得高于 nodes_cap（默认 999），
    # 防止误配超大节点数导致端口/资源耗尽
    _cap = int(cfg.get("nodes_cap", 999) or 999)
    if _cap and int(cfg.get("nodes", 0) or 0) > _cap:
        log.warning("[cfg] nodes=%d 超过节点上限 %d，按上限启动" % (cfg.get("nodes"), _cap))
        cfg["nodes"] = _cap
    if a.lb:
        cfg["lb_strategy"] = a.lb
    if a.api_port:
        cfg["api_port"] = a.api_port
    if a.entry_port:
        cfg["entry_port"] = a.entry_port
    if a.no_public:
        cfg["upstream_mode"] = "direct"
    if a.public_only:
        cfg["upstream_mode"] = "public"

    _log_setup(cfg)
    ent = Enterprise(cfg, public=cfg["upstream_mode"] != "direct")

    if a.install_task:
        ent.install_task()
    if a.uninstall_task:
        ent.uninstall_task()
    if a.check:
        sys.exit(ent.check_instance(cfg["api_port"]))

    pem = ensure_cert(cfg) if cfg["https_api_port"] else ""
    log.info("节点 %d 个 | LB=%s | max_fails=%d | 冷却=%ds | 出口模式=%s | 公开源=%s"
             % (cfg["nodes"], cfg["lb_strategy"], cfg["max_fails"],
                cfg["fail_timeout"], cfg["upstream_mode"],
                "启用" if cfg["upstream_mode"] != "direct" else "禁用"))
    ent.start_nodes()
    threading.Thread(target=ent.health_loop, daemon=True, name="health").start()
    ent.start_entry()
    if not ent.start_api(pem):
        log.error("API 端口被占用，无法与已有实例并存，本进程退出（看日志确认是哪个旧实例）")
        sys.exit(2)

    # watchdog：子组件（api/entry）异常自愈重启
    while True:
        time.sleep(60)
        alive = all(n.srv and n.srv.socket for n in ent.nodes)
        if not alive:
            log.warning("[watchdog] 检测到节点监听异常，重建节点服务…")
            for n in ent.nodes:
                try:
                    n.srv.shutdown()
                except Exception:
                    pass
                n.srv = _make_node_server(n.port, n)
                threading.Thread(target=n.srv.serve_forever, daemon=True,
                                 name="node-%d" % n.idx).start()
            log.info("[watchdog] 节点服务已重建")


if __name__ == "__main__":
    main()
