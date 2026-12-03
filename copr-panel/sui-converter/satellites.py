"""
附属节点(satellite):别的服务器上的 onetapclash,会员只在本机(主节点)管,自动镜像过去。
  - 订阅合并:/get/<名> 在本机节点之后追加各附属节点 /get/<名> 里的节点,按 label 加前缀区分
  - 会员镜像:本机 s-ui 的会员按名字同步到附属节点(增/删/启停/到期),附属节点自己生成凭证
配置在 SATELLITES_FILE(面板「设置 → 附属节点」写入),含 s-ui 管理员密码,文件权限 600。
配额:附属节点 volume 恒为 0;它上面跑的流量每轮同步加回主节点会员的 up/down,于是主节点 s-ui
自己的超额/到期/周期重置、面板流量、订阅里的已用量都把附属节点算在内。主节点停用会员 → 同步过去附属节点也停。
回写流量靠 s-ui 的 editbulk 接受 up/down,只有 ≤1.5 行;≥1.6 起服务端不让改,回写后会核对,不生效就报错。
分压:每台服务器(本机 + 各附属)自己的月流量配额。同步时读各台网卡收发累计,按账期记已用;
每个会员记 7 天日均用量,固定分到一台首选服务器(_pin),按「账期末预计用量 / 配额」均衡,见 _rebalance。
"""
import collections, copy, datetime, json, os, secrets, threading, time, urllib.parse, uuid
import requests

SATELLITES_FILE = os.environ.get("SATELLITES_FILE", "")
# 本机 s-ui API:同步时读会员列表。Host 必须是面板域名,否则 s-ui 设了域名时回 403
SUI_API = os.environ.get("SUI_API", "http://127.0.0.1:2095/app/api")
SUI_HOST = os.environ.get("SUI_HOST", "")
SYNC_INTERVAL = int(os.environ.get("SATELLITE_SYNC_INTERVAL", "120"))   # 秒
FETCH_TIMEOUT = 6   # 拉附属节点订阅的超时;附属节点挂了不能拖垮主订阅
MIRROR_DESC = "镜像自主节点,别在这里改"
# 已用 ≥ 配额 × 此比例 → 不再当任何人的首选,只留作 fallback。订阅 12h 才刷新一次,余量要够扛这段
QUOTA_DEMOTE = float(os.environ.get("QUOTA_DEMOTE", "0.9"))
GB = 10**9   # 服务商的 GB 可能是 10^9 也可能是 2^30,按小的算 = 偏保守
LOCAL = "local"   # 本机在流量记账/排序里的 key;附属节点用 url
NIC_FACTOR = 2    # 会员每走 1 字节,服务器网卡进出各 1 字节;配额按网卡计
RATE_WINDOW = 7 * 86400   # 日均用量的统计窗口
# 一次挪人至少把预计最满那台的比例降这么多才挪,防止两台之间来回挪(挪一次 = 那人换出口国家)
REBALANCE_GAP = float(os.environ.get("REBALANCE_GAP", "0.05"))
# 各附属节点每个会员上次看到的 up/down,算增量用。丢了只会少算(重新以当前值为起点),不会多算
TRAFFIC_FILE = os.path.splitext(SATELLITES_FILE)[0] + ".traffic.json" if SATELLITES_FILE else ""

_lock = threading.Lock()          # 配置文件 读-改-写 与 同步 串行
_status = {}                      # url → {"ok", "at", "msg"};只在内存,面板展示用


def load():
    if not SATELLITES_FILE:
        return {"local": {}, "satellites": []}
    try:
        with open(SATELLITES_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"local": {}, "satellites": []}


def _write(data):
    # 含管理员密码:临时文件先 600 再替换,任何时刻都不出现可读的副本
    tmp = f"{SATELLITES_FILE}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, SATELLITES_FILE)


def public_view():
    """给面板看的版本:密码只告诉有没有,不回传。"""
    d = load()
    loc = d.get("local") or {}
    state = _load_traffic()
    used, proj, now = _used(d, state), state.get("_proj", {}), time.time()
    quota = lambda c, k: {"quota_gb": c.get("quota_gb", 0), "reset_day": c.get("reset_day", 1), "used": used.get(k, 0),
                          "proj": proj.get(k)}
    return {
        "local": {"label": loc.get("label", ""), "user": loc.get("user", ""), "has_pass": bool(loc.get("pass")),
                  **quota(loc, LOCAL)},
        "satellites": [{"label": s["label"], "url": s["url"], "user": s["user"], "has_pass": bool(s.get("pass")),
                        "status": _status.get(s["url"]), **quota(s, s["url"])} for s in d.get("satellites", [])],
        "interval": SYNC_INTERVAL,
        "demote": QUOTA_DEMOTE,
        "members": sorted(({"name": m, "server": state.get("_pin", {}).get(m), "rate": _rate(e, now)}
                           for m, e in state.get("_demand", {}).items()), key=lambda x: -x["rate"]),
    }


def save(new):
    """面板提交的配置;pass 留空 = 沿用已存的(按 url 对应)。不合法抛 ValueError。"""
    if not SATELLITES_FILE:
        raise ValueError("converter 没配 SATELLITES_FILE,重跑 bootstrap.sh --update")
    with _lock:
        old = load()
        oldpass = {s["url"]: s.get("pass", "") for s in old.get("satellites", [])}
        loc_in = new.get("local") or {}
        loc = {"label": str(loc_in.get("label", "")).strip(), "user": str(loc_in.get("user", "")).strip(),
               "pass": loc_in.get("pass") or (old.get("local") or {}).get("pass", ""), **_quota_in(loc_in, "本机")}
        sats, seen = [], set()
        for s in new.get("satellites") or []:
            url = str(s.get("url", "")).strip().rstrip("/")
            label = str(s.get("label", "")).strip()
            user = str(s.get("user", "")).strip()
            pw = s.get("pass") or oldpass.get(url, "")
            if not url.startswith("https://") or "/" in url[len("https://"):]:
                raise ValueError(f"地址要写成 https://域名(不带路径),当前 {url!r}")
            if url in seen:
                raise ValueError(f"{url} 重复")
            if not (label and user and pw):
                raise ValueError(f"{url}:前缀、账号、密码都要填")
            seen.add(url)
            sats.append({"label": label, "url": url, "user": user, "pass": pw, **_quota_in(s, url)})
        if sats and not (loc["user"] and loc["pass"]):
            raise ValueError("有附属节点时必须填本机 s-ui 账号密码(同步要读会员列表)")
        if sats and not all(c["quota_gb"] for c in (loc, *sats)):
            raise ValueError("有附属节点时每台都要填月流量配额(分压按剩余配额分人)")
        _write({"local": loc, "satellites": sats})


def _quota_in(c, who):
    try:
        q, day = int(c.get("quota_gb") or 0), int(c.get("reset_day") or 1)
    except (TypeError, ValueError):
        raise ValueError(f"{who}:配额、重置日要填整数")
    if q < 0 or not 1 <= day <= 28:
        raise ValueError(f"{who}:配额 ≥ 0,重置日 1–28(29–31 号重置的填 28,宁早不晚)")
    return {"quota_gb": q, "reset_day": day}


# ── 分压:各台本账期已用、给会员排服务器 ─────────────────────────────────────
def _cycle(reset_day, today=None):
    """本账期起始日(每月 reset_day 号)。"""
    t = today or datetime.date.today()
    if t.day >= reset_day:
        return t.replace(day=reset_day).isoformat()
    first = t.replace(day=1) - datetime.timedelta(days=1)
    return first.replace(day=reset_day).isoformat()


def _net_add(state, key, total, reset_day):
    """记一台的网卡收发累计(开机以来)。计数变小 = 重启过,当前值全算新增;跨账期已用清零。"""
    net = state.setdefault("_net", {})
    cyc, e = _cycle(reset_day), net.get(key)
    if e is None:
        net[key] = {"last": total, "used": 0, "cycle": cyc}   # 第一次见:从现在起算,之前的不知道
        return
    delta = total - e["last"] if total >= e["last"] else total
    used = e["used"] if e["cycle"] == cyc else 0
    net[key] = {"last": total, "used": used + delta, "cycle": cyc}


def _net_total(sui):
    n = sui.get("/status?r=net")["net"]
    return n["recv"] + n["sent"]   # 不知道服务商单向还是双向计,按双向算 = 偏保守


def _used(d, state):
    """各台本账期已用字节;账期已过的记录算 0。"""
    net, out = state.get("_net", {}), {}
    for key, c in [(LOCAL, d.get("local") or {}), *((s["url"], s) for s in d.get("satellites", []))]:
        e = net.get(key)
        out[key] = e["used"] if e and e["cycle"] == _cycle(c.get("reset_day", 1)) else 0
    return out


def _servers(d):
    return {LOCAL: d.get("local") or {}, **{x["url"]: x for x in d.get("satellites", [])}}


def _cycle_end(reset_day, now):
    start = datetime.date.fromisoformat(_cycle(reset_day, datetime.date.fromtimestamp(now)))
    y, m = divmod(start.month, 12)
    return time.mktime(start.replace(year=start.year + y, month=m + 1).timetuple())


def _track_demand(state, parent, now):
    """每个会员的总用量(本机计数,已含附属节点回写)做成单调累计 acc,约每小时采一个点,留 7 天。
    计数变小 = s-ui 周期重置或手动清零,当前值全算新增。"""
    dem = state.setdefault("_demand", {})
    for name in set(dem) - set(parent):
        del dem[name]
    for name, c in parent.items():
        cur, e = c["up"] + c["down"], dem.get(name)
        if e is None:
            dem[name] = {"last": cur, "acc": 0, "samples": [[now, 0]]}
            continue
        e["acc"] += cur - e["last"] if cur >= e["last"] else cur
        e["last"] = cur
        if now - e["samples"][-1][0] >= 3600:
            e["samples"].append([now, e["acc"]])
        while len(e["samples"]) > 1 and now - e["samples"][1][0] >= RATE_WINDOW:
            e["samples"].pop(0)


def _rate(e, now):
    """日均字节。不足 1 天按 1 天摊:刚上线时宁可低估,不因一小时的突发就挪人。"""
    t0, a0 = e["samples"][0]
    return (e["acc"] - a0) / max(now - t0, 86400) * 86400


def _rebalance(d, state, now):
    """新会员放到预计最空的那台;已有的每轮最多挪一人,从预计最满挪到最空,改善 ≥ REBALANCE_GAP 才挪。
    预计比例 u = (本账期已用 + Σ 分到这台的人的日均 × NIC_FACTOR × 账期剩余天数) / 配额。"""
    conf, dem = _servers(d), state.get("_demand", {})
    pin = state.setdefault("_pin", {})
    for m in [m for m, k in pin.items() if m not in dem or k not in conf]:
        del pin[m]
    used = _used(d, state)
    q = {k: c["quota_gb"] * GB for k, c in conf.items()}   # 没配额直接 KeyError:save 已保证必填
    left = {k: max(_cycle_end(c.get("reset_day", 1), now) - now, 0) / 86400 for k, c in conf.items()}
    add = lambda m, k: _rate(dem[m], now) * NIC_FACTOR * left[k] / q[k]
    u = {k: used[k] / q[k] for k in conf}
    for m, k in pin.items():
        u[k] += add(m, k)
    n = collections.Counter(pin.values())
    for m in sorted(set(dem) - set(pin), key=lambda m: -_rate(dem[m], now)):
        k = min(conf, key=lambda k: (u[k] + add(m, k), n[k] / q[k]))   # 用量都是 0 时按人数/配额摊
        pin[m] = k; u[k] += add(m, k); n[k] += 1
    hi, lo = max(u, key=u.get), min(u, key=u.get)
    moves = [(max(u[hi] - add(m, hi), u[lo] + add(m, lo)), m) for m, k in pin.items() if k == hi]
    if moves:
        after, m = min(moves)
        if u[hi] - after >= REBALANCE_GAP:
            pin[m] = lo
    state["_proj"] = u   # 面板展示用(挪之前的预计)


def rank(member, keys):
    """给会员排服务器,首选在前:分到的那台(_pin)在前,其余按已用比例;用超 QUOTA_DEMOTE 的排到最后。"""
    if len(keys) <= 1:
        return list(keys)
    d, state = load(), _load_traffic()
    conf, used = _servers(d), _used(d, state)
    pin = state.get("_pin", {}).get(member)

    def sort_key(k):
        frac = used[k] / (conf[k]["quota_gb"] * GB)
        return (frac >= QUOTA_DEMOTE, k != pin, frac)
    return sorted(keys, key=sort_key)


# ── 订阅合并 ────────────────────────────────────────────────────────────────
def prefix(proxies, label):
    if label:
        for p in proxies:
            p["name"] = f"{label} {p['name']}"
    return proxies


def fetch_proxies(username, extract, log):
    """各附属节点上同名会员的节点(已加前缀),[(url, proxies)]。单个附属节点失败只记日志,不影响其他。"""
    out, synced = [], False
    for s in load().get("satellites", []):
        url = f"{s['url']}/get/{urllib.parse.quote(username, safe='')}"
        try:
            r = requests.get(url, timeout=FETCH_TIMEOUT)   # 真证书,校验开着:响应里是会员凭证
            # 本机会员有效而附属节点 404 = 还没镜像过去(新会员要等最多 SYNC_INTERVAL)。
            # 客户端拿到不带附属节点的订阅会缓存 12h,所以当场同步一轮再取
            if r.status_code == 404 and not synced:
                sync_all(log); synced = True
                r = requests.get(url, timeout=FETCH_TIMEOUT)
        except requests.RequestException as e:
            log.error("附属节点 %s 订阅拉取失败: %r", s["url"], e)
            continue
        if r.status_code != 200:
            log.warning("附属节点 %s 返回 HTTP %s: %s", s["url"], r.status_code, username)
            continue
        out.append((s["url"], prefix(extract(r.content.decode("utf-8", "replace")), s["label"])))
    return out


# ── 会员镜像 ────────────────────────────────────────────────────────────────
class _Sui:
    """s-ui cookie 会话。附属节点走它面板的 HTTPS 同源反代 /panel/api。"""
    def __init__(self, api, user, pw, host=None):
        self.api, self.s = api, requests.Session()
        if host:
            self.s.headers["Host"] = host
        self.s.headers["X-Requested-With"] = "XMLHttpRequest"   # 过期时回 JSON 而不是 307
        r = self.s.post(f"{api}/login", data={"user": user, "pass": pw}, timeout=10).json()
        if r.get("success") is not True:
            raise RuntimeError(f"登录 {api} 失败: {r.get('msg')}")

    def get(self, path):
        r = self.s.get(f"{self.api}{path}", timeout=10).json()
        if r.get("success") is not True:
            raise RuntimeError(f"{path}: {r.get('msg')}")
        return r.get("obj") or {}

    def save(self, action, data):
        # 必须紧凑 JSON:s-ui 把 inbounds 当 BLOB 存,`[1, 2]` 会被 SQLite 误当 JSONB → malformed JSON
        body = {"object": "clients", "action": action, "data": json.dumps(data, separators=(",", ":"))}
        r = self.s.post(f"{self.api}/save", data=body, timeout=10).json()
        if r.get("success") is not True:
            raise RuntimeError(f"save {action}: {r.get('msg')}")


def _rb64(n):
    a = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    return "".join(a[b & 63] for b in secrets.token_bytes(n))


def _new_client(name, enable, expiry, inbounds):
    # 与面板 web/src/lib/suiClient.ts buildClient 同结构;凭证本机生成,不必与主节点一致
    u1, u2, mp = str(uuid.uuid4()), str(uuid.uuid4()), _rb64(10)
    config = {
        "mixed": {"username": name, "password": mp}, "socks": {"username": name, "password": mp},
        "http": {"username": name, "password": mp}, "shadowsocks": {"name": name, "password": _rb64(32)},
        "shadowsocks16": {"name": name, "password": _rb64(16)}, "shadowtls": {"name": name, "password": _rb64(32)},
        "vmess": {"name": name, "uuid": u1, "alterId": 0}, "vless": {"name": name, "uuid": u1, "flow": "xtls-rprx-vision"},
        "anytls": {"name": name, "password": mp}, "trojan": {"name": name, "password": mp},
        "naive": {"username": name, "password": mp}, "hysteria": {"name": name, "auth_str": mp},
        "tuic": {"name": name, "uuid": u2, "password": mp}, "hysteria2": {"name": name, "password": mp},
    }
    return {"enable": enable, "name": name, "config": config, "inbounds": inbounds, "links": [],
            "volume": 0, "expiry": expiry, "up": 0, "down": 0, "desc": MIRROR_DESC, "group": "",
            "delayStart": False, "autoReset": False, "resetDays": 0}


def _sync_one(parent, s):
    sat = _Sui(f"{s['url']}/panel/api", s["user"], s["pass"])
    o = sat.get("/load?lu=0")
    ids = sorted(i["id"] for i in o.get("inbounds") or [])
    if not ids:
        raise RuntimeError("附属节点上没有入站,先在那台跑 bootstrap.sh")
    have = {c["name"]: c for c in o.get("clients") or []}
    n_new = n_edit = n_del = 0
    for name, p in parent.items():
        want = {"enable": bool(p["enable"]), "expiry": p.get("expiry") or 0, "inbounds": ids, "volume": 0}
        c = have.get(name)
        if c is None:
            sat.save("new", _new_client(name, want["enable"], want["expiry"], ids)); n_new += 1
            continue
        if {"enable": bool(c["enable"]), "expiry": c.get("expiry") or 0,
                "inbounds": sorted(c.get("inbounds") or []), "volume": c.get("volume") or 0} == want:
            continue
        # 列表里没有 config,直接 edit 会清空凭证 → 先取整条记录再改
        full = (sat.get(f"/clients?id={c['id']}").get("clients") or [None])[0]
        if not full:
            raise RuntimeError(f"读不到附属节点会员 {name}")
        full.update(want)
        sat.save("edit", full); n_edit += 1
    for name, c in have.items():
        if name not in parent:
            sat.save("del", c["id"]); n_del += 1
    # 本轮新建的会员计数从 0 开始
    usage = {n: (have[n]["up"], have[n]["down"]) if n in have else (0, 0) for n in parent}
    return f"{len(parent)} 人;新增 {n_new} 改 {n_edit} 删 {n_del}", usage, _net_total(sat)


def _deltas(state, url, usage):
    """本轮附属节点各会员新增的流量;state[url] 换成本轮读数。第一次见到的会员以当前值为起点。"""
    old, out = state.get(url, {}), {}
    for name, (u, d) in usage.items():
        if name in old:
            ou, od = old[name]
            du, dd = (u - ou if u >= ou else u), (d - od if d >= od else d)   # 计数被清零过 → 全算新增
            if du or dd:
                out[name] = (du, dd)
    state[url] = {n: list(v) for n, v in usage.items()}
    return out


class WritebackRejected(RuntimeError):
    """调用成功但 s-ui 没把流量写进去(≥1.6)。读数不回滚:重试也写不进,回滚只会在修好后重复扣。"""


def _writeback(me, total):
    """把附属节点流量加到本机会员 up/down。editbulk 不带 config:s-ui 从库里补,不触发入站重载。"""
    cur = {c["name"]: c for c in me.get("/load?lu=0").get("clients") or []}
    batch, want = [], {}
    for name, (du, dd) in total.items():
        c = cur.get(name)
        if not c:
            continue                        # 本机刚删掉的会员
        c = {k: v for k, v in c.items() if k not in ("config", "links")}
        c["up"] += du; c["down"] += dd
        batch.append(c); want[name] = c["up"] + c["down"]
    if not batch:
        return
    me.save("editbulk", batch)
    after = {c["name"]: c for c in me.get("/load?lu=0").get("clients") or []}
    lost = [n for n, w in want.items() if n in after and after[n]["up"] + after[n]["down"] < w]
    if lost:
        raise WritebackRejected(f"本机 s-ui 没接受流量回写({', '.join(lost)}),s-ui ≥1.6 不允许改 up/down")


def _load_traffic():
    try:
        with open(TRAFFIC_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def _write_traffic(state):
    tmp = f"{TRAFFIC_FILE}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, TRAFFIC_FILE)


def sync_all(log):
    with _lock:
        d = load()
        sats = d.get("satellites", [])
        if not sats:
            return
        loc = d.get("local") or {}
        try:
            me = _Sui(SUI_API, loc.get("user", ""), loc.get("pass", ""), SUI_HOST or None)
            parent = {c["name"]: c for c in me.get("/load?lu=0").get("clients") or []}
            me_net = _net_total(me)
        except Exception as e:
            # 读不到本机会员就一个都别动:空列表会被当成「全删」
            for s in sats:
                _status[s["url"]] = {"ok": False, "at": int(time.time()), "msg": f"读本机会员失败: {e}"}
            log.error("附属节点同步:读本机会员失败: %r", e)
            return
        state = _load_traffic()
        before = copy.deepcopy(state)
        _net_add(state, LOCAL, me_net, loc.get("reset_day", 1))
        total, per = {}, {}
        for s in sats:
            try:
                msg, usage, net = _sync_one(parent, s)
                _net_add(state, s["url"], net, s.get("reset_day", 1))
                inc = _deltas(state, s["url"], usage)
                per[s["url"]] = sum(u + v for u, v in inc.values())
                for n, (u, v) in inc.items():
                    tu, tv = total.get(n, (0, 0)); total[n] = (tu + u, tv + v)
                _status[s["url"]] = {"ok": True, "at": int(time.time()), "msg": msg}
            except Exception as e:
                _status[s["url"]] = {"ok": False, "at": int(time.time()), "msg": str(e)}
                log.error("附属节点 %s 同步失败: %r", s["url"], e)
        now = time.time()
        _track_demand(state, parent, now)
        _rebalance(d, state, now)
        # 先记账再回写:回写调用失败就回滚读数下轮重来;进程恰好死在两步之间只会少算,不会重复扣
        _write_traffic(state)
        try:
            _writeback(me, total)
        except Exception as e:
            if not isinstance(e, WritebackRejected):
                _write_traffic(before)
            for s in sats:
                _status[s["url"]] = {"ok": False, "at": int(time.time()), "msg": f"流量回写失败: {e}"}
            log.error("附属节点流量回写失败: %r", e)
            return
        for url, b in per.items():
            if b and _status[url]["ok"]:
                _status[url]["msg"] += f";流量回写 {b / 1048576:.1f} MiB"


def start_loop(log):
    # 后台线程:converter 是单进程 app.run,只会起一份;换成多 worker 部署时要挪到独立定时任务
    def run():
        while True:
            try:
                sync_all(log)
            except Exception:
                log.exception("附属节点同步异常")
            time.sleep(SYNC_INTERVAL)
    threading.Thread(target=run, daemon=True, name="satellite-sync").start()
