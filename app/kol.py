"""观潮 KOL polling + 自动登录 (direct from user's home network).

背景: POST /api/v1/auth/login 正确账密恒 401, 网页表单走另一条
认证路径。v4.18 起纯 HTTP 自动登录: 抓站点页面/JS 动态发现表单
登录接口候选路径 (不硬编码猜测为主), 逐个用设置页邮箱密码尝试,
成功取 observatory_session cookie 写回 config 并以 /auth/me 验证;
轮询遇 401 自动重新登录一次 (防并发 + 退避)。手动粘贴 cookie
保留为兜底。VM 机房 IP 被 EdgeOne 拦, 真实登录只能在用户电脑验证,
失败时尝试路径与状态码写日志 + 界面诊断摘要, 便于回传定位。
v4.19: 用户实测 v4.18 动态发现为空 (SPA 登录接口藏在 JS bundle),
加深探测: 全部 script/modulepreload + bundle 引用的 chunk 顺藤摸瓜
(上限 30 个 JS), 扫字符串字面量/模板拼接/字符串拼接/baseURL 组合/
fetch·axios 调用路径; 诊断列 JS 文件数与含 login 的路径片段原文;
POST 返回 405 的路径再试 form/PUT/GET 变体并记录 Allow 头。
v4.20: 用户 v4.19 诊断实锤站点是 Flutter Web (main.dart.js 等),
Dart 编译产物字符串拆分/拼接, 常规正则扫不到 login 片段。专项:
main.dart.js 全文扫描 (上限放宽, 含 deferred part 文件), 关键词
上下文片段进诊断 (脱敏, 每类最多 10 条), 相邻字符串字面量重组
(拆分字符串拼回), api 前缀常量 + login 路径片段组合构造候选,
字段名变体 email/username/account × JSON/form; 仍无果时诊断与
设置页提示浏览器 F12 网络面板人工抓登录请求。用户随后抓包确认
真实接口 POST /api/v1/quant/login (username 字段), 本版作为第一
候选直接登录, Flutter/SPA 探测扫描降级为失败兜底。
"""
import asyncio, logging, re, time
from collections import deque
from datetime import datetime
from urllib.parse import urljoin, urlparse
import httpx
from . import config, db, state

log = logging.getLogger("signal-app.kol")

BASE = "https://kol.zhixing.icu"
_cookie = ""
_nickname = ""
_diag = []                    # 最近一次自动登录的尝试记录 (无密码/cookie)
_login_lock = asyncio.Lock()
_last_auto_attempt = 0.0      # monotonic, 自动续期退避用
AUTO_MIN_INTERVAL = 300       # 自动重新登录最短间隔 (秒), 测试按钮不受限

# 用户 2026-12-18 浏览器抓包确认的真实登录接口: POST JSON
# {"username": 邮箱, "password": 密码}, 带 origin/referer 同源头。
# 作为第一候选直接尝试, 成功即不再跑 Flutter/SPA 探测扫描。
_KNOWN_LOGIN = ("POST", "/api/v1/quant/login", "json-user")
# 动态发现不到时的已知候选 (含恒 401 的旧接口, 排最后作对照)
_KNOWN_PATHS = [
    "/api/auth/login", "/api/v1/quant/auth/login",
    "/api/quant/auth/login", "/quant/api/auth/login",
    "/api/v1/auth/signin", "/api/auth/signin",
    "/api/v1/auth/login",
]
_PATH_RE = re.compile(r"""['"`](/(?:api|quant|auth)[\w\-./]*(?:login|signin|sign-in)[\w\-./]*)['"`]""", re.I)
_SCRIPT_RE = re.compile(r"""<script[^>]+src=['"]([^'"]+)['"]""", re.I)
_FORM_RE = re.compile(r"""<form[^>]+action=['"]([^'"]+)['"]""", re.I)
# v4.19 深挖 SPA bundle: modulepreload/任意 .js 引用、chunk 文件名、
# 字符串/模板字面量、字符串拼接、axios baseURL、fetch/axios 调用
_ATTR_JS_RE = re.compile(r"""(?:src|href)=['"]([^'"]+\.js(?:\?[^'"]*)?)['"]""", re.I)
_CHUNK_RE = re.compile(r"""['"`]([^'"`\s]+\.js(?:\?[^'"`]*)?)['"`]""")
_STR_RE = re.compile(r"""['"]([^'"\n]{1,200})['"]""")
_TEMPLATE_RE = re.compile(r"`([^`]{1,300})`")
_CONCAT_RE = re.compile(r"""(?:['"][^'"]*['"]\s*\+\s*){1,}['"][^'"]*['"]""")
_BASEURL_RE = re.compile(r"""baseURL\s*[:=]\s*['"`]([^'"`]+)['"`]""")
_CALL_RE = re.compile(
    r"""(?:fetch|axios(?:\.\w+)?|\.post|\.get|\.put|\.request|request)"""
    r"""\s*\(\s*['"`]([^'"`]+)['"`]""")
MAX_JS_FILES = 30             # 深挖 JS 上限 (含 chunk)
MAX_JS_CHARS = 3_000_000      # 单个 JS 扫描上限
MAX_ATTEMPTS = 40             # 登录尝试上限 (含 405/字段名变体)
# v4.20 Flutter 专项: main.dart.js 全文扫描 (Dart 编译产物数 MB)
MAX_DART_CHARS = 12_000_000
FLUTTER_KEYWORDS = ["/api", "auth", "login", "signin", "quant",
                    "observatory", "zhixing"]
_PART_RE = re.compile(r"main\.dart\.js_\d+\.part\.js")
_DART_STR_RE = re.compile(r"""(["'])((?:\\.|(?!\1)[^\\]){0,300})\1""")
# 登录字段名变体: kind -> 账号字段名 (form* 走表单编码, 其余 JSON)
_FIELD_KINDS = {"json": "email", "json-user": "username",
                "json-account": "account", "form": "email",
                "form-user": "username", "form-account": "account"}


def _headers(cookie=None):
    # cookie=None 用当前会话 cookie; cookie="" 不带 (自动登录时旧
    # cookie 不能盖住 client jar 里新下发的 cookie)
    h = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/124.0 Safari/537.36",
         "Referer": BASE + "/", "Origin": BASE}
    use = _cookie if cookie is None else cookie
    if use:
        h["Cookie"] = use
    return h


def _client(cfg, transport=None):
    kwargs = {"timeout": 20, "follow_redirects": True, "trust_env": False}
    if transport is not None:
        kwargs["transport"] = transport
    elif cfg.get("proxy"):
        kwargs["proxy"] = cfg["proxy"]
    return httpx.AsyncClient(**kwargs)


def _set_kol(state_name, detail="", **extra):
    state.set_status("kol", state_name, detail)
    state.status["kol"].update(extra)


def _cookie_header(client):
    """从 client cookie jar 取会话 cookie 串 (优先 observatory_session)。"""
    jar = {}
    try:
        for c in client.cookies.jar:
            jar[c.name] = c.value
    except Exception:
        pass
    if "observatory_session" in jar:
        return f"observatory_session={jar['observatory_session']}"
    return "; ".join(f"{k}={v}" for k, v in jar.items())


def _nickname_of(data):
    if not isinstance(data, dict):
        return ""
    for node in (data, data.get("data"), data.get("user"),
                 (data.get("data") or {}).get("user")
                 if isinstance(data.get("data"), dict) else None):
        if isinstance(node, dict):
            for k in ("nickname", "nick_name", "name", "username", "email"):
                if node.get(k):
                    return str(node[k])
    return ""


async def _me(client, cookie=None):
    """GET /auth/me 验证 cookie; 返回 (ok, nickname, status)。

    cookie="" 表示不显式带头, 用 client jar 里刚下发的 cookie。"""
    try:
        r = await client.get(f"{BASE}/api/v1/auth/me",
                             headers=_headers(cookie))
    except Exception as e:
        return False, "", str(e)[:120]
    if r.status_code != 200:
        return False, "", r.status_code
    try:
        return True, _nickname_of(r.json()), 200
    except Exception:
        return True, "", 200


def _norm_candidate(raw):
    """把源码里挖到的字符串归一化为登录接口候选路径, 不合格返回 None。"""
    if not raw:
        return None
    s = re.sub(r"\$\{[^}]*\}", "", str(raw)).strip()
    if not s or " " in s or len(s) > 200:
        return None
    if s.startswith(("http://", "https://")):
        u = urlparse(s)
        if u.netloc != urlparse(BASE).netloc:
            return None
        s = u.path
    s = s.split("?")[0].split("#")[0]
    if not s.startswith("/"):
        s = "/" + s
    s = re.sub(r"/{2,}", "/", s)
    low = s.lower()
    if any(x in low for x in ("logout", "register", ".js", ".css",
                              ".png", ".svg", ".ico")):
        return None
    if not any(x in low for x in ("login", "signin", "sign-in",
                                  "auth/token", "oauth/token")):
        return None
    return s


def scan_texts(texts):
    """扫页面/JS 源码 -> (候选路径, 含 login/signin 的片段原文)。

    候选来源: form action、fetch/axios 调用、字符串拼接、模板拼接、
    axios baseURL + 相对路径组合、裸路径字面量。按出现位置排序去重。
    片段只来自站点源码 (不含用户账密), 供诊断回传人工定位。
    """
    candidates, fragments = [], []
    for text in texts:
        if not text:
            continue
        hits = []                     # (位置, 候选路径)
        baseurls = []
        for m in _BASEURL_RE.finditer(text):
            b = _norm_base(m.group(1))
            if b:
                baseurls.append(b)
        for regex in (_FORM_RE, _CALL_RE, _PATH_RE):
            for m in regex.finditer(text):
                p = _norm_candidate(m.group(1))
                if p:
                    hits.append((m.start(), p))
                # baseURL + 相对登录路径组合 (如 /api/v1 + /auth/login)
                rel = m.group(1).strip()
                if baseurls and re.search(r"(login|signin)", rel, re.I) \
                        and not rel.startswith(("http://", "https://")):
                    for b in baseurls:
                        p = _norm_candidate(b.rstrip("/") + "/"
                                            + rel.lstrip("/"))
                        if p:
                            hits.append((m.start(), p))
        for m in _CONCAT_RE.finditer(text):      # "/api/"+"auth/login"
            joined = "".join(_STR_RE.findall(m.group(0)))
            p = _norm_candidate(joined)
            if p:
                hits.append((m.start(), p))
        for m in _TEMPLATE_RE.finditer(text):    # `${base}/auth/login`
            raw = m.group(1)
            if not re.search(r"(login|signin)", raw, re.I):
                continue
            suffix = raw.rsplit("}", 1)[-1]
            for cand in (suffix, raw):
                p = _norm_candidate(cand)
                if p:
                    hits.append((m.start(), p))
            for b in baseurls:
                p = _norm_candidate(b.rstrip("/") + "/"
                                    + suffix.lstrip("/"))
                if p:
                    hits.append((m.start(), p))
        for m in _STR_RE.finditer(text):         # 裸相对路径 auth/login
            s = m.group(1).strip()
            if re.fullmatch(r"[\w\-./]*(?:login|signin|sign-in)[\w\-./]*",
                            s, re.I) and "/" in s:
                p = _norm_candidate(s)
                if p:
                    hits.append((m.start(), p))
                for b in baseurls:
                    p = _norm_candidate(b.rstrip("/") + "/"
                                        + s.lstrip("/"))
                    if p:
                        hits.append((m.start(), p))
        for _pos, p in sorted(hits):
            if p not in candidates:
                candidates.append(p)
        for regex in (_STR_RE, _TEMPLATE_RE):
            for m in regex.finditer(text):
                s = m.group(1).strip()
                if 3 <= len(s) <= 160 \
                        and re.search(r"(login|signin)", s, re.I) \
                        and s not in fragments:
                    fragments.append(s)
    return candidates, fragments[:20]


def _norm_base(raw):
    """axios baseURL 归一化为同域路径前缀 (如 /api/v1), 不合格 None。"""
    s = re.sub(r"\$\{[^}]*\}", "", str(raw or "")).strip()
    if s.startswith(("http://", "https://")):
        u = urlparse(s)
        if u.netloc != urlparse(BASE).netloc:
            return None
        s = u.path
    if not s.startswith("/") or len(s) > 100 or " " in s:
        return None
    return s.rstrip("/") or None


def discover_paths(html_texts):
    """从页面/JS 源码动态发现登录接口候选路径 (去重保序)。"""
    return scan_texts(html_texts)[0]


def _sanitize_ctx(s, secrets=()):
    """诊断上下文脱敏: 去控制字符/折叠空白, 抹掉用户账密原文。"""
    out = re.sub(r"[^\x20-\x7e\u4e00-\u9fff]+", " ", str(s))
    out = re.sub(r"\s+", " ", out).strip()
    for secret in secrets:
        if not secret:
            continue
        secret = str(secret)
        if len(secret) >= 2:
            out = out.replace(secret, "<redacted>")
        else:
            out = re.sub(r"(?<![\w])" + re.escape(secret) + r"(?![\w])",
                         "<redacted>", out)
    return out


def keyword_contexts(text, keywords=FLUTTER_KEYWORDS, secrets=(),
                     per_kw=10, span=80):
    """关键词上下文片段 (前后各 span 字), 每类最多 per_kw 条去重。

    main.dart.js 是 Dart 编译产物, 路径常拆分/拼接, 正则拼不出时
    把关键词周边源码原文进诊断, 用户回传即可人工拼出真实接口。
    """
    result = {}
    low = text.lower()
    for kw in keywords:
        ctxs, last_pos = [], -10 ** 9
        start = 0
        while len(ctxs) < per_kw:
            pos = low.find(kw, start)
            if pos < 0:
                break
            start = pos + len(kw)
            if pos - last_pos < span:   # 与上一条上下文大面积重叠, 跳过
                continue
            ctx = _sanitize_ctx(
                text[max(0, pos - span):pos + len(kw) + span], secrets)
            if ctx and ctx not in ctxs:
                ctxs.append(ctx)
                last_pos = pos
        if ctxs:
            result[kw] = ctxs
    return result


def _unescape_dart(s):
    return (s.replace("\\/", "/").replace('\\"', '"')
             .replace("\\'", "'").replace("\\n", " ")
             .replace("\\r", " ").replace("\\t", " ")
             .replace("\\\\", "\\"))


def dart_strings(text):
    """Dart 编译 JS 里的字符串字面量: [(位置, 值, 结束位置)]。"""
    return [(m.start(), _unescape_dart(m.group(2)), m.end())
            for m in _DART_STR_RE.finditer(text)]


def flutter_candidates(text):
    """扫 main.dart.js 全文构造登录候选: (候选, api 前缀, login 片段)。

    Dart 字符串常以完整字面量存在, 也可能拆成相邻字面量
    (如 "auth/" "log" "in" 或常量数组), 故: 完整字面量归一化 +
    相邻字面量重组 (间隔仅标点/空白) + api 前缀常量与 login
    路径片段两两组合。
    """
    lits = dart_strings(text)
    prefixes, suffixes, candidates = [], [], []

    def add_cand(raw):
        p = _norm_candidate(raw)
        if p and p not in candidates:
            candidates.append(p)

    for _pos, val, _end in lits:
        s = val.strip()
        if not s or len(s) > 200 or " " in s:
            continue
        low = s.lower()
        if ("api" in low or "quant" in low) and "/" in s \
                and "login" not in low and "signin" not in low:
            b = _norm_base(s)
            if b and b not in prefixes:
                prefixes.append(b)
        if ("login" in low or "signin" in low or "sign-in" in low) \
                and not any(x in low for x in
                            ("logout", "register", ".js", ".png")):
            if s not in suffixes:
                suffixes.append(s)
            add_cand(s)
    # 相邻字面量重组: 拆分字符串拼回 (间隔仅 ,+[]() 空白等标点)
    for i in range(len(lits)):
        joined = lits[i][1]
        for j in range(i + 1, min(i + 4, len(lits))):
            gap = text[lits[j - 1][2]:lits[j][0]]
            if len(gap) > 30 or re.search(r"[\w$]", gap):
                break
            joined += lits[j][1]
            if len(joined) > 200:
                break
            if re.search(r"(login|signin)", joined, re.I):
                if joined not in suffixes:
                    suffixes.append(joined)
                add_cand(joined)
    # api 前缀常量 + login 片段组合 (片段已含 /api 的不重复拼)
    known = ["/api/v1", "/api", "/quant/api", "/api/quant",
             "/api/v1/quant"]
    for suf in suffixes:
        rel = suf.strip().lstrip("/")
        if rel.lower().startswith(("api/", "quant/")):
            continue
        for b in prefixes + [k for k in known if k not in prefixes]:
            add_cand(b.rstrip("/") + "/" + rel)
    return candidates, prefixes, suffixes


def _same_origin(url):
    return urlparse(url).netloc == urlparse(BASE).netloc


def _js_priority(url):
    name = urlparse(url).path.rsplit("/", 1)[-1].lower()
    return 0 if any(x in name for x in
                    ("login", "auth", "signin", "quant")) else 1


def extract_js_urls(html, page_url):
    """HTML 里全部 JS 引用: script src / modulepreload / assets/*.js。"""
    out = []
    for src in _SCRIPT_RE.findall(html) + _ATTR_JS_RE.findall(html):
        url = urljoin(page_url, src)
        if _same_origin(url) and url not in out:
            out.append(url)
    return out


def chunk_urls(js_text, js_url):
    """JS bundle 里引用的 chunk 文件 (含 login 字样优先)。"""
    out = []
    for ref in _CHUNK_RE.findall(js_text):
        if ref.startswith(("http://", "https://", "//")):
            url = urljoin(BASE + "/", ref)
        elif ref.startswith("/"):
            url = urljoin(BASE + "/", ref)
        elif ref.startswith(("./", "../")):
            url = urljoin(js_url, ref)
        elif "/" in ref:              # assets/Login-xxxx.js
            url = urljoin(BASE + "/", ref)
        else:                         # 裸文件名, 与当前 JS 同目录
            url = urljoin(js_url, ref)
        if _same_origin(url) and url not in out:
            out.append(url)
    return sorted(out, key=_js_priority)


async def _discover(client, secrets=()):
    """抓首页/登录页 + 全部 JS (含 chunk 顺藤摸瓜), 返回候选路径。

    诊断记录 JS 文件数/文件名与含 login 的片段原文, 失败回传即可
    人工定位真实接口 (片段来自站点源码, 不含账密)。Flutter 站点
    (main.dart.js) 另做全文专项扫描: 关键词上下文进诊断 + 拆分
    字符串重组 + api 前缀组合构造候选。
    """
    texts, queue, seen = [], [], set()
    dart_texts = []                   # main.dart.js / part 文件全文

    def enqueue(urls):
        for url in sorted(urls, key=_js_priority):
            if url not in seen:
                seen.add(url)
                # login/auth chunk 插队到队列前面先抓
                if _js_priority(url) == 0:
                    queue.insert(0, url)
                else:
                    queue.append(url)

    for page in ("/", "/login"):
        try:
            r = await client.get(BASE + page, headers=_headers())
            _diag.append(f"GET {page} -> {r.status_code}")
            if r.status_code == 200:
                texts.append(r.text)
                enqueue(extract_js_urls(r.text, BASE + page))
        except Exception as e:
            _diag.append(f"GET {page} -> 异常 {str(e)[:80]}")
    for manifest in ("/.vite/manifest.json", "/manifest.json"):
        try:
            r = await client.get(BASE + manifest, headers=_headers(),
                                 timeout=10)
            if r.status_code == 200:
                _diag.append(f"GET {manifest} -> 200")
                texts.append(r.text[:MAX_JS_CHARS])
                enqueue(chunk_urls(r.text, BASE + manifest))
        except Exception:
            pass
    fetched = []
    while queue and len(fetched) < MAX_JS_FILES:
        url = queue.pop(0)
        try:
            r = await client.get(url, headers=_headers(), timeout=30)
        except Exception:
            continue
        if r.status_code != 200:
            continue
        name = urlparse(url).path.rsplit("/", 1)[-1]
        fetched.append(name)
        if name == "main.dart.js" or _PART_RE.fullmatch(name):
            body = r.text[:MAX_DART_CHARS]   # Flutter 全文扫描
            dart_texts.append(body)
        else:
            body = r.text[:MAX_JS_CHARS]
        texts.append(body)
        enqueue(chunk_urls(body, url))
        # Flutter deferred part 文件常由代码拼接引用, 补抓
        for part in _PART_RE.findall(body):
            enqueue([urljoin(url, part)])
    names = ", ".join(fetched)
    _diag.append(f"JS 文件: 抓到 {len(fetched)} 个"
                 + (f" ({names[:500]})" if names else ""))
    paths, fragments = scan_texts(texts)
    if fragments:
        _diag.append("含 login/signin 的路径片段 (站点源码原文):")
        _diag.extend(f"  {_sanitize_ctx(f, secrets)[:160]}"
                     for f in fragments[:15])
    else:
        _diag.append("含 login/signin 的路径片段: 无")
    if dart_texts:
        dart_all = "\n".join(dart_texts)
        _diag.append(f"Flutter 应用: main.dart.js 全文扫描 "
                     f"{len(dart_all)} 字 ({len(dart_texts)} 个文件)")
        fcands, prefixes, suffixes = flutter_candidates(dart_all)
        _diag.append(f"Flutter api 前缀常量: {prefixes or '无'}")
        _diag.append(f"Flutter login 路径片段: "
                     f"{[_sanitize_ctx(s, secrets)[:120] for s in suffixes[:15]] or '无'}")
        for kw, ctxs in keyword_contexts(dart_all,
                                         secrets=secrets).items():
            _diag.append(f"关键词上下文 [{kw}] (站点源码原文):")
            _diag.extend(f"  ...{c}..." for c in ctxs)
        # Flutter 构造候选更具体, 排在通用扫描候选前面
        paths = fcands + [p for p in paths if p not in fcands]
    _diag.append(f"动态发现候选路径: {paths or '无'}")
    return paths


async def _attempt_login(c, method, path, kind, email, password,
                         discovered, attempts, tried):
    """单次登录尝试; 成功写回 cookie 返回 True, 否则排入变体返回 False。

    诊断只记方法/路径/状态码, 绝不记录密码值。
    """
    global _cookie, _nickname
    try:
        if kind == "get":
            r = await c.get(BASE + path, headers=_headers(""),
                            params={"email": email,
                                    "password": password})
        elif kind.startswith("form"):
            r = await c.request(
                method, BASE + path, headers=_headers(""),
                data={_FIELD_KINDS[kind]: email,
                      "password": password})
        else:
            r = await c.request(
                method, BASE + path, headers=_headers(""),
                json={_FIELD_KINDS.get(kind, "email"): email,
                      "password": password})
    except Exception as e:
        _diag.append(f"{method} {path} ({kind}) -> 异常 "
                     f"{str(e)[:80]}")
        return False
    cookie = _cookie_header(c)
    allow = r.headers.get("allow", "")
    _diag.append(f"{method} {path} ({kind}) -> {r.status_code}"
                 + (f" Allow: {allow}" if allow else "")
                 + ("，已下发 cookie" if cookie else ""))
    if r.status_code == 405:
        # 路径存在但方法不对 (如 /quant/api/auth/login):
        # 立刻试 form 编码 POST / PUT / GET 带参变体
        variants = [("POST", path, "form"),
                    ("PUT", path, "json"),
                    ("GET", path, "get")]
        for v in reversed(variants):
            if v not in tried:
                attempts.appendleft(v)
        return False
    if path in discovered and kind in _FIELD_KINDS and (
            r.status_code in (400, 422)
            or (r.status_code == 401 and kind == "json")):
        # 字段名可能不是 email: 换 username/account 再试
        # (401 也可能是字段名不对被当无此用户; 已知接口字段已
        # 确认, 不在 discovered 里, 不会多打)
        enc = "form" if kind.startswith("form") else "json"
        for v in reversed([("POST", path, f"{enc}-user"),
                           ("POST", path, f"{enc}-account")]):
            if v not in tried:
                attempts.appendleft(v)
    if r.status_code >= 400 and not cookie:
        return False
    ok, nick, me_status = await _me(c, cookie="")
    _diag.append(f"  /auth/me 验证 -> {me_status}")
    if ok and cookie:
        _cookie = cookie
        _nickname = nick
        now = int(time.time())
        config.save({"kol_cookie": cookie,
                     "kol_cookie_source": "auto",
                     "kol_last_login_at": now})
        _set_kol("已连接",
                 f"自动登录成功（{nick or email}）",
                 cookie_source="auto", last_login_at=now,
                 nickname=nick, diag="\n".join(_diag))
        log.info("观潮自动登录成功 path=%s kind=%s nickname=%s",
                 path, kind, nick)
        return True
    # 该路径下发的 cookie 无效, 清掉避免污染下一次尝试
    try:
        c.cookies.clear()
    except Exception:
        pass
    return False


async def _try_auto_login(cfg, transport=None):
    """自动登录: 已知真实接口第一候选, 失败才探测扫描兜底。

    第一候选 POST /api/v1/quant/login (username 字段, 用户抓包
    确认); 不通再跑页面/JS/Flutter 动态发现逐个尝试。成功取
    observatory_session 写回 config 并 /auth/me 验证。
    """
    global _diag
    _diag = []
    email, password = cfg.get("kol_email"), cfg.get("kol_password")
    async with _client(cfg, transport) as c:
        attempts, tried = deque([_KNOWN_LOGIN]), set()
        while attempts and len(tried) < MAX_ATTEMPTS:
            method, path, kind = attempts.popleft()
            if (method, path, kind) in tried:
                continue
            tried.add((method, path, kind))
            if await _attempt_login(c, method, path, kind, email,
                                    password, (), attempts, tried):
                return True
        # 已知接口不通: 动态发现 (含 Flutter 全文扫描) 兜底
        discovered = await _discover(c, secrets=(email, password))
        candidates = discovered + [p for p in _KNOWN_PATHS
                                   if p not in discovered]
        attempts = deque()
        for path in candidates:
            attempts.append(("POST", path, "json"))
        for path in discovered:      # 表单路径再试 form 编码
            attempts.append(("POST", path, "form"))
        while attempts and len(tried) < MAX_ATTEMPTS:
            method, path, kind = attempts.popleft()
            if (method, path, kind) in tried:
                continue
            tried.add((method, path, kind))
            if await _attempt_login(c, method, path, kind, email,
                                    password, discovered, attempts,
                                    tried):
                return True
    _diag.append("仍未定位登录接口。下一步人工抓包: 浏览器打开观潮站"
                 "并登录, 按 F12 打开开发者工具 → 网络 (Network) "
                 "面板, 找到登录那条请求 (通常含 login/auth), 把请求"
                 " URL 与方法发回即可针对性接入; 在此之前可继续用"
                 "手动粘贴 cookie 兜底。")
    log.warning("观潮自动登录失败, 尝试记录:\n%s", "\n".join(_diag))
    return False


async def _try_manual_cookie(cfg, transport=None):
    """手动粘贴 cookie 兜底验证。"""
    global _cookie, _nickname
    raw = (cfg.get("kol_cookie") or "").strip()
    if not raw:
        return False
    _cookie = raw if "=" in raw else f"observatory_session={raw}"
    async with _client(cfg, transport) as c:
        ok, nick, me_status = await _me(c)
    if ok:
        _nickname = nick
        source = cfg.get("kol_cookie_source") or "manual"
        _set_kol("已连接", f"Cookie 登录有效（{nick or '观潮'}）",
                 cookie_source=source,
                 last_login_at=cfg.get("kol_last_login_at") or None,
                 nickname=nick, diag="\n".join(_diag))
        return True
    _set_kol("登录失效",
             f"观潮登录失败，请检查账密或手动粘贴 cookie"
             f"（/auth/me HTTP {me_status}）",
             cookie_source=cfg.get("kol_cookie_source") or "manual",
             last_login_at=cfg.get("kol_last_login_at") or None,
             nickname="", diag="\n".join(_diag))
    return False


async def login(cfg, transport=None, force=False):
    """自动登录优先 (有账密时), 失败回退手动 cookie。

    force=True 为设置页「测试登录」手动触发, 不受退避限制;
    自动续期 (轮询 401) 走退避, 防频繁重试打爆登录接口。
    """
    global _last_auto_attempt
    async with _login_lock:
        has_cred = bool(cfg.get("kol_email") and cfg.get("kol_password"))
        if has_cred:
            now = time.monotonic()
            if force or now - _last_auto_attempt >= AUTO_MIN_INTERVAL:
                _last_auto_attempt = now
                if await _try_auto_login(cfg, transport):
                    return True
            else:
                wait = int(AUTO_MIN_INTERVAL - (now - _last_auto_attempt))
                log.info("观潮自动登录退避中, %s 秒后才可再试", wait)
                if _cookie:
                    return True
            # 自动失败: 有手动 cookie 再兜底验一次
            if cfg.get("kol_cookie"):
                return await _try_manual_cookie(cfg, transport)
            _set_kol("登录失败",
                     "观潮登录失败，请检查账密或手动粘贴 cookie",
                     cookie_source=cfg.get("kol_cookie_source") or "",
                     last_login_at=cfg.get("kol_last_login_at") or None,
                     nickname="", diag="\n".join(_diag))
            return False
        if cfg.get("kol_cookie"):
            return await _try_manual_cookie(cfg, transport)
        _set_kol("未登录", "请在设置页填观潮邮箱密码（自动登录）或 Cookie",
                 cookie_source="", last_login_at=None, nickname="",
                 diag="")
        return False


def login_info():
    """设置页/接口回显: cookie 来源、最近登录时间、昵称、诊断摘要。"""
    st = state.status["kol"]
    return {"ok": st.get("state") == "已连接", "status": dict(st),
            "nickname": st.get("nickname", _nickname),
            "cookie_source": st.get("cookie_source", ""),
            "last_login_at": st.get("last_login_at"),
            "diag": st.get("diag", "\n".join(_diag))}


def _ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception:
        return time.time()


def to_signal(item):
    entry = [float(x) for x in (item.get("entry_price") or []) if x is not None]
    tp = [float(x) for x in (item.get("take_profit") or []) if x is not None]
    sl = item.get("stop_loss")
    return {
        "id": f"kol:{item['id']}", "source": "kol",
        "source_name": item.get("kol_name") or "观潮KOL",
        "coin": (item.get("coin") or "").upper() or None,
        "direction": item.get("direction"),
        "entry": entry, "sl": float(sl) if sl not in (None, "") else None,
        "tp": tp, "raw_text": "",
        "signal_time": _ts(item.get("published_at") or item.get("created_at")),
    }


async def _fetch_signals(cfg, transport=None):
    async with _client(cfg, transport) as c:
        return await c.get(f"{BASE}/api/v1/signals",
                           params={"limit": 30, "offset": 0},
                           headers=_headers())


async def poll_once(cfg, on_new, transport=None, _retried=False):
    r = await _fetch_signals(cfg, transport)
    if r.status_code == 401:
        if not _retried:
            # 会话过期: 自动重新登录一次 (退避防并发在 login 内),
            # 成功后重试本轮轮询; 手动 cookie 失效且无账密则明示。
            log.warning("观潮轮询 401, 尝试自动重新登录")
            if await login(cfg, transport=transport):
                return await poll_once(cfg, on_new, transport=transport,
                                       _retried=True)
        _set_kol("登录失效",
                 "观潮登录失败，请检查账密或手动粘贴 cookie",
                 cookie_source=cfg.get("kol_cookie_source") or "",
                 last_login_at=cfg.get("kol_last_login_at") or None,
                 nickname="", diag="\n".join(_diag))
        return 0
    r.raise_for_status()
    data = r.json()
    items = data if isinstance(data, list) else (
        data.get("items") or data.get("data") or data.get("signals") or [])
    _set_kol("已连接", state.status["kol"].get("detail", "")
             if state.status["kol"].get("state") == "已连接" else "")
    new = 0
    for item in items:
        if item.get("status") not in (None, "open"):
            continue
        if item.get("entry_triggered"):
            continue
        sig = to_signal(item)
        if not sig["entry"]:
            continue
        if db.insert(sig):
            db.supersede_kol(sig["source_name"], sig["coin"],
                             sig["direction"], sig["id"])
            state.mark_signal("kol")
            new += 1
            await on_new(sig["id"])
    return new


async def run(on_new):
    while True:
        cfg = config.load()
        if state.is_paused():
            state.set_status("kol", "已暂停", "托盘菜单恢复监控后继续")
            await asyncio.sleep(5)
            continue
        try:
            if not _cookie:
                await login(cfg)
            if _cookie:
                await poll_once(cfg, on_new)
        except Exception as e:
            state.set_status("kol", "轮询出错", str(e)[:200])
        await asyncio.sleep(max(10, int(cfg.get("kol_poll_secs") or 30)))
