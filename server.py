#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
M-Team RSS 自动订阅下载器
------------------------
从 M-Team PT 站拉取 RSS，按订阅规则匹配，推送给 qBittorrent 下载。
纯内网运行，不依赖任何外网服务。
"""

import os
import re
import glob
import shutil
import json
import time
import html
import hashlib
import sqlite3
import threading
from collections import Counter
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit, parse_qs

import requests
from flask import Flask, jsonify, request, render_template, Response, make_response

# ---------------------------------------------------------------- 配置

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(APP_DIR, "data"))
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
DB_PATH = os.path.join(DATA_DIR, "history.db")
PORT = int(os.environ.get("PORT", "7788"))

# ---------------------------------------------------------------- 日志配置
# 结构化日志：内存里留最近 LOG_MAX 条供页面查看/筛选，同时落盘 JSONL，
# 重启后自动从文件恢复（超 2MB 轮转成 .1 只保留一份，避免无限增长）。
LOG_PATH = os.path.join(DATA_DIR, "mtrss.log")
LOG_MAX = 2000
LOG_FILE_MAX = 2 * 1024 * 1024
LOG_LEVELS = ("DEBUG", "INFO", "WARN", "ERROR")
# 来源 → logger 标识（页面上来源下方的小字，仿 ani-rss 的「类名 + 线程」）
LOG_SOURCES = {
    "启动": "mtrss.boot",
    "调度": "mtrss.scheduler",
    "RSS": "mtrss.rss",
    "TMDB": "mtrss.tmdb",
    "qBittorrent": "mtrss.qbittorrent",
    "去重": "mtrss.dedupe",
    "过滤": "mtrss.filter",
    "推送": "mtrss.push",
    "重命名": "mtrss.rename",
    "本地扫描": "mtrss.scan",
    "订阅": "mtrss.subscription",
    "配置": "mtrss.config",
    "下载记录": "mtrss.history",
    "日志": "mtrss.logs",
    "Web": "mtrss.web",
    "系统": "mtrss",
}

# RSS 源默认值，可在网页里改
DEFAULT_CONFIG = {
    "rss_url": "",
    "rss_page_size": 100,
    "interval_minutes": 15,
    # 全局网络代理（可选）：RSS 抓取等通用请求走这里。留空 = 直连。
    # 只给 TMDB 走代理请用 tmdb.proxy，不要填这里（填了 RSS 也会走代理）。
    "proxy": "",
    "qbittorrent": {
        "url": "http://127.0.0.1:8081",
        # 只用 API Key 认证（qBittorrent >= 5.2.0，qbt_ 开头 32 位）。
        # 每个请求带 Authorization: Bearer，无登录、无 cookie。
        "api_key": "",
        "category": "m-team",
        "save_path": "/Media/Downloads",
        # 下载时给任务打的标签，逗号分隔。可被单个订阅覆盖。
        "tags": "",
        # 下载完成后怎么处理（由后台每 15 秒检查一次）：
        #   none  = 不处理，任务留在 qB 里继续做种
        #   pause = 一到达 100% 就停止任务（不再做种）
        #   limit = 达到做种时长或分享率任一条件后停止任务
        "on_complete": "none",
        "seed_time_hours": 0,      # 做种时长上限（小时），0=不限
        "seed_ratio_limit": 0,     # 分享率上限，0=不限
    },
    # 下载过滤
    "filter": {
        # 注：M-Team 的 RSS 不输出促销信息（FREE/2X/50%），
        # 所以没有「只下免费种」过滤——无法可靠判断，已移除。
        "min_seeders": 0,           # 最少做种人数
        "max_size_gb": 0,           # 单种大小上限(GB)，0=不限
        "min_size_gb": 0,           # 单种大小下限(GB)，0=不限
        "exclude_keywords": ["720p", "合集", "特别篇"],
        "max_per_run": 5,           # 每轮最多推几个
    },
    "subscriptions": [],
}

# ---------------------------------------------------------------- 路径模板

# 保存路径与文件命名都走模板，变量用 ${name} 形式，和 ani-rss 保持一致。
# 支持嵌套，例如 {tmdb-${tmdbid}} 会先把 ${tmdbid} 换成数字，
# 剩下的 {tmdb-123} 就是给 Emby / Jellyfin 认的普通目录名。
PATH_VARS = {
    "title": "番剧名（TMDB 中文名优先，没有则用订阅名）",
    "jpTitle": "原始名（TMDB original_name）",
    "letter": "拼音首字母，用于 A-Z 分目录",
    "tmdbid": "TMDB ID（数字）",
    "year": "开播年份",
    "tmdbYear": "TMDB 记录里的年份",
    "month": "开播月（不补零）",
    "monthFormat": "开播月（补零，01-12）",
    "quarter": "季度（1-4）",
    "quarterFormat": "季度（补零，01-04）",
    "quarterName": "季度名（冬/春/夏/秋）",
    "season": "季号（数字，如 1）",
    "seasonFormat": "季号（补零，如 01）",
    "bgmId": "Bangumi 番剧 ID",
}

RENAME_VARS = {
    "title": "番剧名",
    "jpTitle": "原始名",
    "itemTitle": "种子原始标题",
    "season": "季号",
    "seasonFormat": "季号（补零）",
    "episode": "集号",
    "episodeFormat": "集号（补零）",
    "subgroup": "字幕组 / 发布组",
    "resolution": "分辨率，如 2160p",
    "tmdbid": "TMDB ID",
    "bgmId": "Bangumi ID",
}

DEFAULT_CONFIG.update({
    "paths": {
        # 番剧保存目录。渲染后直接作为 qBittorrent 的 savepath，qB 会自动建目录。
        "download": "/Media/Anime/${title} {tmdb-${tmdbid}}/Season ${seasonFormat}",
        # 剧场版单独一套目录
        "movie": "/Media/Anime-Movie/${title} {tmdb-${tmdbid}}",
        # 下载完成后把文件改成 Emby / Jellyfin 能识别的名字
        "rename": True,
        "rename_template": "${title} S${seasonFormat}E${episodeFormat}",
        # 电影 / 剧场版是单文件，没有 S01E01 这种季集号，单独一套模板
        "movie_rename_template": "${title} (${year})",
        # 重命名时去掉文件名里的 tmdbid 和年份（目录名里留着就够刮削用了）
        "rename_del_tmdbid": True,
        "rename_del_year": False,
        # 文件名最大长度，0=不限
        "rename_max_len": 0,
    },
    "tmdb": {
        "enabled": True,
        "api_key": "",
        "language": "zh-CN",
        "cache_days": 7,
        # TMDB / 海报专用代理：留空时回退到全局 proxy；RSS 不走它。
        # 国内直连 api.themoviedb.org 会被 DNS 污染，建议单独填写。
        "proxy": "",
    },
})

app = Flask(__name__, template_folder="templates")
_lock = threading.Lock()
_running = False
_last_run = None
_logs = []                      # 结构化日志（最新在末尾），由 _log_lock 保护
_log_lock = threading.RLock()
_log_seq = 0
_log_loaded = False


# ---------------------------------------------------------------- 存储

def _norm_sub_title(title):
    """订阅名归一：去首尾与内部空白 + 忽略英文大小写，用于判重。"""
    return re.sub(r"\s+", "", str(title or "")).casefold()


def _find_dup_sub(subs):
    """找出订阅列表里第一条重复项。

    同一标题（归一后相同）或同一个非空 TMDB ID 都算重复：
    同一部作品只保留一条，避免同个种子被两个订阅反复处理。
    返回 (先出现下标, 重复下标, 原因, 值) 或 None。
    """
    seen_t = {}
    seen_id = {}
    for i, s in enumerate(subs or []):
        if not isinstance(s, dict):
            continue
        t = _norm_sub_title(s.get("title"))
        tid = str(s.get("tmdb_id") or "").strip()
        if t and t in seen_t:
            return seen_t[t], i, "同名", (s.get("title") or "").strip()
        if tid and tid in seen_id:
            return seen_id[tid], i, f"同一 TMDB ID {tid}", (s.get("title") or "").strip()
        if t:
            seen_t[t] = i
        if tid:
            seen_id[tid] = i
    return None


def _dedupe_subs(subs):
    """去掉重复订阅；保留第一次出现的那条，并继承重复项里更大的进度。"""
    out = []
    by_t = {}
    by_id = {}
    for s in subs or []:
        if not isinstance(s, dict):
            continue
        t = _norm_sub_title(s.get("title"))
        tid = str(s.get("tmdb_id") or "").strip()
        kept = by_t.get(t) if t else None
        if kept is None and tid:
            kept = by_id.get(tid)
        if kept is not None:
            try:
                if int(s.get("current_episode") or 0) > int(kept.get("current_episode") or 0):
                    kept["current_episode"] = int(s.get("current_episode") or 0)
            except Exception:
                pass
            continue
        out.append(s)
        if t:
            by_t[t] = s
        if tid:
            by_id[tid] = s
    return out


def ensure_data_dir():
    os.makedirs(DATA_DIR, exist_ok=True)


def load_config():
    ensure_data_dir()
    if not os.path.exists(CONFIG_PATH):
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        save_config(cfg)
        return cfg
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    # 补齐缺失字段
    merged = json.loads(json.dumps(DEFAULT_CONFIG))
    for k, v in cfg.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k].update(v)
        else:
            merged[k] = v
    # 注：tmdb.proxy 现在表示「仅 TMDB / 海报专用代理」，不再迁移到全局 proxy；
    # 老配置若仍是顶层没有 proxy 且 tmdb.proxy 有值，属旧版遗留（很少见），
    # 需要时可在设置页手动搬到全局代理。
    # 旧版没有拦截重复订阅，历史配置里可能已经存在重复项。
    # 这里在读取时去重，保证界面和调度都只看到一份；下次保存写回干净配置。
    merged["subscriptions"] = _dedupe_subs(merged.get("subscriptions") or [])
    # 旧配置里残留的「只下免费种」已废弃（RSS 拿不到真实的促销信息），读入即丢弃
    if isinstance(merged.get("filter"), dict):
        merged["filter"].pop("only_free", None)
    return merged


def save_config(cfg):
    ensure_data_dir()
    # 写之前先给上一版留档。之前订阅被空数组覆盖时没有任何备份，
    # 只能从磁盘一件件扒回来，代价太大。
    try:
        if os.path.exists(CONFIG_PATH):
            n = int(time.time())
            shutil.copy2(CONFIG_PATH, f"{CONFIG_PATH}.bak-{n}")
            baks = sorted(
                glob.glob(CONFIG_PATH + ".bak-*"),
                key=lambda x: os.path.getmtime(x),
            )
            for old in baks[:-5]:
                os.remove(old)
    except Exception as e:
        log(f"备份配置失败（不影响保存）: {e}", "WARN", "配置")
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)


def db_conn():
    ensure_data_dir()
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE IF NOT EXISTS downloaded (
            guid TEXT PRIMARY KEY,
            title TEXT,
            sub_title TEXT,
            size INTEGER,
            ts INTEGER,
            status TEXT,
            series TEXT,
            season INTEGER,
            episode INTEGER
        )"""
    )
    # 老库迁移：补齐后加的列
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(downloaded)")}
    for col, ddl in (
        ("series", "TEXT"),
        ("season", "INTEGER"),
        ("episode", "INTEGER"),
    ):
        if col not in cols:
            conn.execute(f"ALTER TABLE downloaded ADD COLUMN {col} {ddl}")
    # 季集索引：同一番剧同一集只应入库一次
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_series_ep ON downloaded(series, season, episode)"
    )
    # 待重命名队列：加种时先记下来，等 qB 解析完元数据再改成规范文件名。
    # 注意 hash 允许为空 —— 用 URL 添加种子时 qB 是异步拉 .torrent 的，
    # add 当场只返回 pending，hash 要过一会儿才存在；本地种子才有即时 hash。
    conn.execute(
        """CREATE TABLE IF NOT EXISTS pending_rename (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hash TEXT,
            sub_title TEXT,
            item_title TEXT,
            season INTEGER,
            episode TEXT,
            target TEXT,
            save_path TEXT,
            ts INTEGER,
            tries INTEGER DEFAULT 0,
            done INTEGER DEFAULT 0,
            note TEXT
        )"""
    )
    # 早期版本把 hash 当主键建过这张表，缺 id 列就重建（队列只是临时数据）
    pcols = {r["name"] for r in conn.execute("PRAGMA table_info(pending_rename)")}
    if "id" not in pcols:
        conn.execute("DROP TABLE pending_rename")
        conn.execute(
            """CREATE TABLE pending_rename (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                hash TEXT, sub_title TEXT, item_title TEXT,
                season INTEGER, episode TEXT, target TEXT, save_path TEXT,
                ts INTEGER, tries INTEGER DEFAULT 0, done INTEGER DEFAULT 0,
                note TEXT
            )"""
        )
    # 合集 / 整包批量重命名队列：合集种子是多个文件，不能沿用 pending_rename
    # 的「只改最大视频」逻辑，这里单独记录，等下载完成后逐个文件按集数改名。
    conn.execute(
        """CREATE TABLE IF NOT EXISTS batch_rename (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hash TEXT,
            sub_title TEXT,
            item_title TEXT,
            title TEXT,
            tmdb_id TEXT,
            air_date TEXT,
            save_path TEXT,
            ts INTEGER,
            tries INTEGER DEFAULT 0,
            done INTEGER DEFAULT 0,
            note TEXT
        )"""
    )
    conn.commit()
    return conn


def queue_rename(hash_, sub_title, item_title, season, episode, target, save_path):
    """加种成功后把人任务记进待重命名队列。

    种子刚加进 qB 时元数据（文件列表）还没解析出来，当场改不了，
    等下一轮扫描再处理。hash 可能是空的（URL 添加时 qB 异步解析），
    那就靠 save_path + 添加时间在后面反查。
    """
    if not target:
        return False
    conn = db_conn()
    try:
        conn.execute(
            """INSERT INTO pending_rename
               (hash, sub_title, item_title, season, episode, target, save_path,
                ts, tries, done, note)
               VALUES (?,?,?,?,?,?,?,?,0,0,'')""",
            (hash_ or None, sub_title, item_title,
             season if isinstance(season, int) else None,
             str(episode) if episode is not None else None,
             target, save_path or "", int(time.time())),
        )
        conn.commit()
        return True
    except Exception:
        return False
    finally:
        conn.close()


def pending_renames(limit=50):
    conn = db_conn()
    try:
        rows = conn.execute(
            """SELECT * FROM pending_rename
               WHERE done=0 AND tries < 50 ORDER BY ts ASC LIMIT ?""",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def finish_rename(row_id, ok, note="", hash_=None):
    conn = db_conn()
    try:
        if ok:
            conn.execute(
                "UPDATE pending_rename SET done=1, note=?, hash=COALESCE(?,hash) WHERE id=?",
                (note, hash_, row_id),
            )
        else:
            conn.execute(
                "UPDATE pending_rename SET tries=tries+1, note=?, hash=COALESCE(?,hash) WHERE id=?",
                (note, hash_, row_id),
            )
        conn.commit()
    finally:
        conn.close()


def drop_rename(hash_):
    conn = db_conn()
    try:
        conn.execute("DELETE FROM pending_rename WHERE hash=?", (hash_,))
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------- 合集批量重命名

def queue_batch_rename(hash_, item_title, sub_title, title, tmdb_id="",
                        air_date="", save_path=""):
    """手动添加合集时记下批量重命名任务（等 qB 下载完成后执行）。"""
    conn = db_conn()
    try:
        conn.execute(
            """INSERT INTO batch_rename
               (hash, sub_title, item_title, title, tmdb_id, air_date,
                save_path, ts, tries, done, note)
               VALUES (?,?,?,?,?,?,?,?,0,0,'')""",
            (hash_ or None, sub_title, item_title, title, tmdb_id or "",
             air_date or "", save_path or "", int(time.time())),
        )
        conn.commit()
        return True
    except Exception:
        return False
    finally:
        conn.close()


def pending_batch_renames(limit=50):
    conn = db_conn()
    try:
        rows = conn.execute(
            """SELECT * FROM batch_rename
               WHERE done=0 AND tries < 50 ORDER BY ts ASC LIMIT ?""",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def finish_batch_rename(row_id, ok, note=""):
    conn = db_conn()
    try:
        if ok:
            conn.execute(
                "UPDATE batch_rename SET done=1, note=? WHERE id=?", (note, row_id)
            )
        else:
            conn.execute(
                "UPDATE batch_rename SET tries=tries+1, note=? WHERE id=?",
                (note, row_id),
            )
        conn.commit()
    finally:
        conn.close()


_BATCH_SKIP_RE = re.compile(
    r"(?:^|[\s._\-\[\(【])(?:ncop|nced|ncop\d+|nced\d+|menu|sample|trailer"
    r"|preview|pv\d*|cm\d*|creditless)(?:[\s._\-\]\)】]|$)",
    re.I,
)
def parse_collection_episode(rel_path):
    """从合集中的单个文件路径猜出 (季, 集)，猜不到返回 None。

    针对合集里常见的命名：
      [SubGroup] 某番 - 01 [1080p].mkv      → 1, 1
      [SubGroup][某番][01][1080p].mkv       → 1, 1
      某番 S02E03 1080p.mkv                 → 2, 3
      某番 第03集 / 第03话 / Episode 03     → 1, 3
      某番/Season 2/05.mkv                  → 2, 5
    也会跳过 NCOP / NCED / 预告 / 菜单等非正片文件。
    """
    path = (rel_path or "").replace("\\", "/").strip()
    if not path:
        return None
    base = os.path.basename(path)
    stem, ext = os.path.splitext(base)
    if not re.search(r"\.(mkv|mp4|avi|ts|m2ts|wmv|flv|mov|webm)$", ext, re.I):
        return None
    if _BATCH_SKIP_RE.search(stem):
        return None

    # 从目录名里找季号（Season 2、第二季、S02、2季）
    def _season_from_text(text):
        m = re.search(r"[Ss](\d{1,2})(?=[\s._\-\]/]|$)", text or "")
        if m:
            return int(m.group(1))
        m = re.search(r"Season[\s._-]*(\d{1,2})", text or "", re.I)
        if m:
            return int(m.group(1))
        m = re.search(r"第\s*([一二三四五六七八九十百0-9]+)\s*季", text or "")
        if m:
            cn = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6,
                  "七": 7, "八": 8, "九": 9, "十": 10}
            s = m.group(1)
            if s.isdigit():
                return int(s)
            if s in cn:
                return cn[s]
            if s.startswith("十") and len(s) == 2 and s[1] in cn:
                return 10 + cn[s[1]]
        return None

    dirs = path.split("/")[:-1]
    season = None
    for d in reversed(dirs):
        season = _season_from_text(d)
        if season is not None:
            break
    season_in_name = _season_from_text(stem)

    # 1) SxxExx 标准格式
    ms = re.search(r"[Ss](\d{1,2})\s*[Ee][Pp]?\s*(\d{1,4}(?:\.\d+)?)", stem)
    if ms:
        return int(ms.group(1)), (float(ms.group(2)) if "." in ms.group(2) else int(ms.group(2)))

    # 2) 第N集 / 第N话 / EP.03 / Episode 03
    m = re.search(r"第\s*(\d{1,4}(?:\.\d+)?)\s*[集话話回]", stem)
    if not m:
        m = re.search(r"(?:^|[\s._\-\[\(【])(?:EP|E)(?:isode)?[\s._-]*(\d{1,4}(?:\.\d+)?)(?=[\s._\-\]\)】]|$)", stem, re.I)
    if m:
        raw = m.group(1)
        ep = float(raw) if "." in raw else int(raw)
        return (season_in_name if season_in_name is not None else (season or 1)), ep

    # 3) 常见「 - 01」「 - 1100」「 ~ 05」集数写法
    m = re.search(r"\s[-–—~]\s*(\d{1,4}(?:\.5)?)(?:v\d)?(?=\s|\[|\(|【|$)", stem, re.I)
    if m:
        raw = m.group(1)
        ep = float(raw) if "." in raw else int(raw)
        if ep <= 3000:
            return (season_in_name if season_in_name is not None else (season or 1)), ep

    # 4) 方括号里的集数：[01]、[12v2]（排除分辨率 / 年份）
    cands = []
    for mm in re.finditer(r"[\[【](\d{1,4})(?:v\d)?[\]】]", stem):
        n = int(mm.group(1))
        if n in (480, 720, 1080, 2160, 1440, 576, 360):
            continue
        if 1900 <= n <= 2099 and n not in (20,):
            continue
        cands.append(n)
    if len(cands) == 1:
        return (season_in_name if season_in_name is not None else (season or 1)), cands[0]

    # 5) 纯集数文件名：01.mkv / 01v2.mkv / E01.mkv（常见于番剧 / Season 01/ 目录）
    m = re.fullmatch(r"(?:E|EP)?[\s._\-]*(\d{1,4})(?:v\d)?", stem, re.I)
    if m:
        return (season_in_name if season_in_name is not None else (season or 1)), int(m.group(1))

    # 6) 以集数开头再跟画质等描述：07 1080p.mkv / 07 [1080p].mkv
    m = re.match(r"^\s*(\d{1,4})(?:v\d)?(?=[\s._\-\]\)】]|$)", stem, re.I)
    if m:
        n = int(m.group(1))
        if n <= 3000 and not (1900 <= n <= 2099):
            return (season_in_name if season_in_name is not None else (season or 1)), n

    return None


def process_batch_renames(cfg=None, qb=None):
    """处理合集批量重命名队列（由后台线程每 15 秒调用）。

    等任务下载到 100% 再改，避免大合集还在下载时动文件；
    保持文件原来的子目录（Season 01 之类）不变，只改文件名。
    """
    cfg = cfg or load_config()
    rows = pending_batch_renames()
    if not rows:
        return 0
    if qb is None:
        qb = QB(cfg.get("qbittorrent") or {})
        try:
            qb.connect()
        except Exception:
            return 0

    naming = 0
    claimed = set()
    for row in rows:
        try:
            t = find_torrent_for_row(qb, {
                "hash": row.get("hash"),
                "save_path": row.get("save_path"),
                "ts": row.get("ts"),
            }, claimed)
            if not t:
                continue
            h = t.get("hash") or ""
            if h:
                claimed.add(h)
            try:
                prog = float(t.get("progress") or 0)
            except Exception:
                prog = 0
            if prog < 0.999:
                continue  # 还没下完，下一轮再看，不消耗重试次数
            fl = qb.files(h)
            if not fl:
                continue

            title = (row.get("title") or "").strip() or (row.get("item_title") or "")
            sub_like = {"title": title, "is_movie": False}
            tmdb_info = {
                "id": row.get("tmdb_id") or "",
                "name": title,
                "first_air_date": row.get("air_date") or "",
            }
            existing = {
                (f.get("name") or "").replace("\\", "/").casefold()
                for f in fl if f.get("name")
            }
            used = set()
            renamed = 0
            skipped = 0
            failed = 0
            last_err = ""
            for f in fl:
                name = (f.get("name") or "").replace("\\", "/").strip()
                if not name:
                    continue
                base = os.path.basename(name)
                ext = os.path.splitext(base)[1] or ".mkv"
                if not re.search(r"\.(mkv|mp4|avi|ts|m2ts|wmv|flv|mov|webm)$", ext, re.I):
                    continue
                parsed = parse_collection_episode(name)
                if not parsed:
                    skipped += 1
                    continue
                season, episode = parsed
                try:
                    new_base = render_rename_name(
                        cfg, sub_like, {"title": base}, season, episode,
                        tmdb_info, ext,
                    )
                except Exception:
                    skipped += 1
                    continue
                old_dir = os.path.dirname(name)
                new_path = f"{old_dir}/{new_base}" if old_dir else new_base
                if name.casefold() == new_path.casefold():
                    continue
                key = new_path.casefold()
                if key in used or (key in existing and key != name.casefold()):
                    skipped += 1
                    continue
                ok, msg = qb.rename_file(h, name, new_path)
                if ok:
                    used.add(key)
                    renamed += 1
                else:
                    failed += 1
                    last_err = msg

            if renamed == 0 and failed > 0:
                finish_batch_rename(row["id"], False, f"重命名失败: {last_err}")
                log(f"合集批量重命名失败 [{title}]：{last_err}", "WARN", "重命名")
                continue
            note = f"改名 {renamed} 个" + (f"，跳过 {skipped} 个" if skipped else "")
            finish_batch_rename(row["id"], True, note)
            naming += 1
            if renamed:
                log(f"合集批量重命名完成 [{title}]：{note}", "INFO", "重命名")
            elif skipped:
                log(f"合集里没有识别出可重命名的剧集文件 [{title}]（跳过 {skipped} 个）",
                    "INFO", "重命名")
        except Exception as e:
            try:
                finish_batch_rename(row["id"], False, f"异常: {e}")
            except Exception:
                pass
            log(f"合集批量重命名异常: {e}", "WARN", "重命名")
    return naming


def is_downloaded(guid):
    """同一 guid 是否已经成功推送过。

    只认 status='ok'：失败的记录不能算已下载，否则「失败下一轮重试」
    会被第 1 层去重挡住，坏种子永远卡在那里。
    """
    conn = db_conn()
    try:
        row = conn.execute(
            "SELECT 1 FROM downloaded WHERE guid=? AND status='ok'", (guid,)
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def load_dedupe_index():
    """一次性把去重需要的历史索引读进内存，避免每条种子反复开 sqlite。

    返回 {"guids": set(guid), "pairs": set((series, episode))}。
    pairs 只统计成功的记录，与 episode_downloaded 口径一致（不比较季号）。
    """
    guids, pairs = set(), set()
    conn = db_conn()
    try:
        for r in conn.execute("SELECT guid FROM downloaded WHERE status='ok'"):
            if r[0]:
                guids.add(r[0])
        for r in conn.execute(
            "SELECT DISTINCT series, episode FROM downloaded "
            "WHERE status='ok' AND series IS NOT NULL AND series != '' "
            "AND episode IS NOT NULL"
        ):
            v = r[1]
            try:
                fv = float(v)
                v = int(fv) if fv.is_integer() else fv
            except Exception:
                pass
            pairs.add((r[0], v))
    except Exception:
        pass
    finally:
        conn.close()
    return {"guids": guids, "pairs": pairs}


def mark_downloaded(guid, title, sub_title, size, status,
                    series=None, season=None, episode=None):
    conn = db_conn()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO downloaded "
            "(guid,title,sub_title,size,ts,status,series,season,episode) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (guid, title, sub_title, size, int(time.time()), status,
             series, season, episode),
        )
        conn.commit()
    finally:
        conn.close()


def backfill_series_episode():
    """回填老记录的 series/season/episode。

    老版本的 downloaded 表只存 guid/title，去掉重所需的番剧键和集号。
    不回填的话，历史记录空有标题却挡不住重复下载。
    """
    conn = db_conn()
    try:
        rows = conn.execute(
            "SELECT guid, title FROM downloaded WHERE series IS NULL OR episode IS NULL"
        ).fetchall()
        if not rows:
            return 0
        fixed = 0
        for r in rows:
            key, season, episode = series_key(r["title"] or "")
            if not key or episode is None:
                continue
            conn.execute(
                "UPDATE downloaded SET series=?, season=?, episode=? WHERE guid=?",
                (key, season, episode, r["guid"]),
            )
            fixed += 1
        conn.commit()
        return fixed
    finally:
        conn.close()


def season_match(a, b):
    """季号比较。保留给「需要严格区分季」的场合，去重默认不用它。

    None 视为通配；数字按 int 比较。
    """
    if a is None or b is None:
        return True
    try:
        return int(a) == int(b)
    except Exception:
        return True


def find_local_ep(local_set, key, season, episode):
    """在磁盘扫描结果中找同一番剧同一集。

    去重刻意「不放宽季号」：只要番剧键和集号相同即视为同一集，不比较季。
    原因（实测过的真实案例）——
      吞噬星空 第254集 被不同发布组分别标成 S07E254 和 S01E254，
      两条是同一次播出、同一集内容。若按季严格比较会判成两集而重复下载。
    宁可把「同一番剧同一集号」都当成重复（最坏只是少下一次），
    也不要因为季号标注混乱而把同一集存成两份。
    """
    if not local_set:
        return None
    for (lk, ls, le) in local_set:
        if lk == key and le == episode:
            return (lk, ls, le)
    return None


def episode_downloaded(series, season, episode):
    """第二层去重：同一番剧同一集是否已入库（任意 guid）。

    用于挡住「同一集内容、两个不同种子（单集种 / 合集种 / 不同发布组）」
    被重复推送。只统计成功的记录，失败的允许重试。

    与第 3 层保持一致：不比较季号，只看「番剧键 + 集号」。
    同一部番的 E254 被标成 S01E254 和 S07E254 是同一次播出，
    按季严格比较会导致重复下载。
    """
    if not series or episode is None:
        return False
    conn = db_conn()
    try:
        row = conn.execute(
            "SELECT 1 FROM downloaded WHERE series=? AND episode=? AND status='ok' LIMIT 1",
            (series, episode),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def recent_history(limit=100):
    conn = db_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM downloaded ORDER BY ts DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def delete_history(guids=None):
    """删除下载记录。guids 为 None 时清空全部。"""
    conn = db_conn()
    try:
        if guids is None:
            cur = conn.execute("DELETE FROM downloaded")
        else:
            guids = [g for g in guids if g]
            if not guids:
                return 0
            ph = ",".join("?" for _ in guids)
            cur = conn.execute(f"DELETE FROM downloaded WHERE guid IN ({ph})", guids)
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


# ---------------------------------------------------------------- 工具

def _norm_level(level):
    lv = str(level or "INFO").upper()
    return lv if lv in LOG_LEVELS else "INFO"


def _log_store_ready():
    """首次用到时从磁盘恢复历史日志（JSONL），坏行跳过不抛错。"""
    global _log_seq, _log_loaded
    with _log_lock:
        if _log_loaded:
            return
        _log_loaded = True
        try:
            if not os.path.exists(LOG_PATH):
                return
            with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()[-LOG_MAX:]
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                if not isinstance(e, dict) or "msg" not in e:
                    continue
                _log_seq += 1
                ts = float(e.get("ts") or time.time())
                dt = datetime.fromtimestamp(ts)
                src = str(e.get("source") or "系统")
                _logs.append({
                    "id": _log_seq,
                    "ts": ts,
                    "day": str(e.get("day") or dt.strftime("%Y-%m-%d")),
                    "time": str(e.get("time") or dt.strftime("%H:%M:%S")),
                    "level": _norm_level(e.get("level")),
                    "source": src,
                    "logger": str(e.get("logger") or LOG_SOURCES.get(src, "mtrss")),
                    "thread": str(e.get("thread") or "main"),
                    "msg": str(e.get("msg") or ""),
                })
        except Exception:
            pass


def _log_append_file(entry):
    try:
        ensure_data_dir()
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > LOG_FILE_MAX:
            bak = LOG_PATH + ".1"
            try:
                os.remove(bak)
            except OSError:
                pass
            os.replace(LOG_PATH, bak)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def log(msg, level="INFO", source="系统"):
    """记录一条结构化日志，同时输出到 stdout 供 docker logs 查看。

    level: DEBUG / INFO / WARN / ERROR
    source: 见 LOG_SOURCES（调度 / RSS / TMDB / qBittorrent / 重命名 ...）
    """
    global _log_seq
    lv = _norm_level(level)
    src = str(source or "系统")
    now = time.time()
    dt = datetime.fromtimestamp(now)
    time_text = dt.strftime("%H:%M:%S")
    print(f"[{time_text}] [{lv}] [{src}] {msg}", flush=True)
    _log_store_ready()
    with _log_lock:
        _log_seq += 1
        entry = {
            "id": _log_seq,
            "ts": now,
            "day": dt.strftime("%Y-%m-%d"),
            "time": time_text,
            "level": lv,
            "source": src,
            "logger": LOG_SOURCES.get(src, "mtrss"),
            "thread": threading.current_thread().name or "main",
            "msg": str(msg),
        }
        _logs.append(entry)
        if len(_logs) > LOG_MAX:
            del _logs[:-LOG_MAX]
        _log_append_file(entry)
    return entry


def _legacy_log_lines(limit=80):
    """旧版 /api/status 的纯文本日志字段，保持兼容。"""
    _log_store_ready()
    with _log_lock:
        tail = _logs[-limit:]
    return [f"[{e['time']}] [{e['level']}] [{e['source']}] {e['msg']}" for e in tail]


def human_size(n):
    try:
        n = float(n)
    except Exception:
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.2f}{unit}"
        n /= 1024
    return f"{n:.2f}TB"


def parse_size(text):
    """从 '840374328' 或 '1.2 GB' 解析为字节数"""
    if not text:
        return 0
    text = str(text).strip()
    if text.isdigit():
        return int(text)
    m = re.search(r"([\d.]+)\s*([KMGT]?i?B)", text, re.I)
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2).upper().replace("I", "").rstrip("B")
    mult = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}
    return int(val * mult.get(unit, 1))


def strip_tags(s):
    if not s:
        return ""
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


# ---------------------------------------------------------------- 集数解析

# 季集标记：S01E05 / S1E5 / s01.e05 / S01 EP05
_RE_SE = re.compile(r"[Ss](\d{1,2})[\s._-]*[Ee][Pp]?[\s._-]*(\d{1,4})")
# 纯集数：EP05 / E05。前面不能是字母数字，否则 "The Movie 2025" 里的
# "e 2025"、"Blue 1997" 里的 "e 1997" 会被误当成集数；后面也不能紧跟 p（2160p）。
_RE_EP = re.compile(r"(?<![A-Za-z0-9])[Ee][Pp]?\s*(\d{1,4})(?![0-9pPiI])")
# 中文「第5集 / 第5話」
_RE_CN = re.compile(r"第\s*(\d{1,4})\s*[集话話]")
# 番剧名与集数之间的分隔符，用于切出番剧名
_RE_SPLIT = re.compile(r"[\.\[\]\(\)_\s-]+")

# 常见发布组 / 编码 / 分辨率噪声词，从番剧名里剔掉
_NOISE = re.compile(
    r"""(
    2160p|1080p|720p|480p|4k|8k|
    web-?dl|webrip|bluray|bdrip|hdtv|dvdrip|
    h\.?26[45]|hevc|avc|x26[45]|h264|h265|
    aac|ac3|ddp?2?\.?0?|flac|truehd|dts|
    hdr10?\+?|dv|dovi|sdr|
    10bit|8bit|
    (?:chi|jpn|eng)?sub(?:bed)?|简繁|简中|繁中|简体|繁體|字幕|
    \d+audios?|\d+audio|
    (?:-|\b)(?:ubweb|cmctv|mweb|hhweb|starfallweb|pure|qkys|adweb|
       hwweb|frds|ourbits|m-team|pt\w*|wiki|chd|beast|ntb)(?:\b|$)
    )""",
    re.I | re.X,
)


def parse_episode(title, sub=None):
    """从种子标题里解析出 (番剧名, 季, 集)。

    sub 可以带上「集数正则」，用于处理发布组把集数写成怪格式的情况。

    返回 (series, season, episode)。episode 为 None 表示解析不出集数。
    """
    if not title:
        return "", None, None

    season = None
    episode = None
    cut_at = None  # 番剧名应该切到的位置

    # 1) 订阅自定义集数正则优先
    if sub:
        custom = (sub.get("episode_regex") or "").strip()
        if custom:
            try:
                m = re.search(custom, title, re.I)
                if m:
                    episode = int(m.group(1))
                    cut_at = m.start()
            except Exception:
                pass

    # 2) SxxExx 标准格式
    if episode is None:
        m = _RE_SE.search(title)
        if m:
            season = int(m.group(1))
            episode = int(m.group(2))
            cut_at = m.start()

    # 3) 第N集 / EP N
    if episode is None:
        m = _RE_CN.search(title) or _RE_EP.search(title)
        if m:
            episode = int(m.group(1))
            cut_at = m.start()

    # 4) 订阅里指定的季
    if season is None and sub:
        s = sub.get("season")
        if isinstance(s, int):
            season = s

    # 5) 集数偏移校正（发布组从 0 起或跳号）
    if episode is not None and sub:
        try:
            off = int(sub.get("offset") or 0)
            if off:
                episode += off
        except Exception:
            pass

    # ---- 切番剧名 ----
    head = title[:cut_at] if cut_at else title
    head = _NOISE.sub(" ", head)
    # 去掉常见前缀标记
    head = re.sub(r"^[\s\[\(【]+", "", head)
    parts = [p for p in _RE_SPLIT.split(head) if p]
    # 丢掉纯数字 / 纯符号片段
    parts = [p for p in parts if not re.fullmatch(r"[\d\.\-]+", p)]
    series = " ".join(parts).strip()
    if not series:
        # 兜底：用订阅标题
        series = (sub or {}).get("title") or ""

    return series, season, episode


_MOVIE_CAT_RE = re.compile(r"(movie|电影|劇場|剧场)", re.I)
_MOVIE_WORD_RE = re.compile(r"(剧场版|劇場版|电影版|大电影|\bthe movie\b|\bfeature film\b)", re.I)
_SERIES_TOKEN_RE = re.compile(
    r"(?:[Ss]\d{1,2}(?:\s*[Ee][Pp]?\s*\d+)?\b|"
    r"第\s*[0-9一二三四五六七八九十百]+\s*[季集话話]|"
    r"全\s*\d+\s*集|\bcomplete\b|\bseason\s*\d+\b|\bova\b|\boad\b)",
    re.I,
)


def guess_is_movie(title, category=""):
    """判断条目是不是剧场版 / 电影。

    用途：TMDB 按 movie 查、生成 /movie/ 链接、套用剧场版路径模板。
    判断顺序：
      1) RSS 分类明确写了 Movie / 电影 / 剧场；
      2) 标题里写了「剧场版 / 大电影 / 电影版」；
      3) 带年份，且完全没有季/集/全集/Complete 这类剧集标记——
         例如 "[Anime]Ne Zha 2 2025 2160p TX WEB-DL..." 这种单部影片。
    """
    cat = (category or "").strip()
    if cat and _MOVIE_CAT_RE.search(cat):
        return True
    t = (title or "").strip()
    if not t:
        return False
    if _MOVIE_WORD_RE.search(t):
        return True
    if not re.search(r"(?:19|20)\d{2}", t):
        return False
    if _SERIES_TOKEN_RE.search(t):
        return False
    return True


def normalize_series(name):
    """番剧名归一化，用于跨发布组、跨「种子标题/磁盘文件名」比对。

    关键点：只保留中文。原因——
      种子标题：  [仙逆].Renegade.Immortal.S01E162.2160p.WEB-DL...-UBWEB
      磁盘文件：  仙逆 S01E162.mkv
    两者的英文名、分辨率、发布组全都不一样，只有中文名是一致的。
    若把英文数字也保留，会得到「仙逆renegadeimmortal」和「仙逆」两个 key，
    磁盘去重就彻底失效。所以这里只取中文串。

    取「第一段」而非「最长一段」：番剧名总是先出现，
    「仙逆 年番3」取到的是「仙逆」而不是「年番」。
    """
    if not name:
        return ""
    # 先去掉季集标记，避免「第162集」被当成番剧名
    s = re.sub(r"[Ss]\d{1,2}\s*[Ee]\d{1,4}", " ", name)
    s = re.sub(r"第\s*\d+\s*[话話集期]", " ", s)
    cn = re.findall(r"[\u4e00-\u9fff]+", s)
    if cn:
        for seg in cn:
            if seg not in _SERIES_STOPWORDS:
                return seg.lower()
        return cn[0].lower()
    en = re.sub(r"[^0-9A-Za-z]+", "", s)
    return en.lower()


# 这些中文串不可能是番剧名（季数/画质/语言等常见后缀），跳过
_SERIES_STOPWORDS = {
    "年番", "合集", "特别篇", "剧场版", "国语", "日语", "中字", "简繁",
    "字幕", "内嵌", "外挂", "高清", "蓝光", "首发", "完结", "全",
}


def series_key(title, sub=None):
    """返回用于季集去重的标准化番剧键。

    关键：番剧键优先从「完整原始标题」里取中文，而不是只从 parse_episode
    解析出的 series 片段里取。原因——
      种子标题：[Anime]Swallowed Star S07E254 ... [吞噬星空 第7季 | ...]
      parse_episode 只截季集标记之前的部分，得到 'Anime Swallowed Star'，
      里面一个中文都没有；而真正的中文番剧名在标题后半段的方括号里。
      若只看 series 片段，key 就退化成 'animeswallowedstar'，
      和磁盘文件名「吞噬星空 S07E254.mkv」→ '吞噬星空' 对不上，磁盘去重失效。
    所以先扫整条标题，取不到中文再退回 series 片段。
    """
    series, season, episode = parse_episode(title, sub)
    key = normalize_series(title) or normalize_series(series)
    # 番剧名解析失败时退回订阅标题，避免整批被当成同一部
    if not key and sub:
        key = normalize_series(sub.get("title") or "")
    return key, season, episode


def _iter_bracket_segments(text):
    """按方括号切段，支持嵌套（如 [... [简/英 双语] ...]）。"""
    depth = 0
    buf = []
    for ch in text or "":
        if ch == "[":
            if depth == 0:
                buf = []
            else:
                buf.append(ch)
            depth += 1
        elif ch == "]" and depth > 0:
            depth -= 1
            if depth == 0:
                yield "".join(buf)
            else:
                buf.append(ch)
        elif depth > 0:
            buf.append(ch)


def _clean_suggest_alias(s):
    """把候选别名清洗成干净的番剧名（去前缀、季集、年番、日文假名别名）。"""
    s = re.sub(r"\s+", " ", s or "").strip(" -_·:：")
    s = re.sub(r"^(?:日漫|动漫|动画|国漫|电影|剧场版|番剧|电视剧|美剧|英剧|韩剧|日剧)\s*[:：]\s*", "", s)
    # 「武动乾坤 第七季 S07E05 4K 10bit」→ 去掉季集标记之后的所有画质噪声
    s = re.sub(r"\s+[Ss]\d{1,2}\s*[Ee]\d{1,4}.*$", "", s)
    s = re.sub(r"\s*第\s*[一二三四五六七八九十百0-9]+\s*季\s*$", "", s)
    s = re.sub(r"\s*年番\s*\d*\s*$", "", s)
    # 去掉末尾假名别名（如「… 魔法少女リリカルなのは」「… 野生のラスボスが…」）
    s = re.sub(r"\s+[\u4e00-\u9fff\u3040-\u30ff]*[\u3040-\u30ff][\u3040-\u30ffー・A-Za-z0-9！!?？\s]*$", "", s)
    return re.sub(r"\s+", " ", s).strip(" -_·:：")


def _pick_suggest_alias(seg):
    """从中文方括号段里挑一个像番剧名的别名（按 | / 分段）。"""
    for raw in re.split(r"[|｜/／]", seg or ""):
        c = _clean_suggest_alias(raw)
        if not c or c in _SERIES_STOPWORDS or len(c) > 48:
            continue
        cn = len(re.findall(r"[\u4e00-\u9fff]", c))
        if cn == 0:
            continue
        # 「1 / 2的魔法」：跳过纯数字或太短的「数字开头」别名
        if re.fullmatch(r"[\d\s.\-]+", c):
            continue
        if re.match(r"^\d", c) and cn < 4:
            continue
        return c
    return ""


def suggest_sub_title(title):
    """从种子标题里猜一个「适合当订阅名」的番剧名。

    预览页「添加订阅」用：M-Team 常见的标题长这样——
      [Anime]Swallowed Star S01E254 ... [吞噬星空/Swallowed Star | 第254集 | ...][1.36 GB]
    中文名在末尾的方括号里，优先取那里第一段；取不到再退回英文主标题。
    """
    t = (title or "").strip()
    if not t:
        return ""
    # 1) 带中文的方括号段（支持嵌套括号），取 | / 前最像番剧名的别名
    for seg in _iter_bracket_segments(t):
        if not re.search(r"[\u4e00-\u9fff]", seg):
            continue
        cand = _pick_suggest_alias(seg)
        if cand:
            return cand
    # 2) 英文标题：去掉开头连续 [发布组] 前缀，在年份/季集/分辨率前截断
    s = re.sub(r"^(?:\s*\[[^\[\]]{1,40}\])+\s*", "", t)
    s = re.split(
        r"\s+(?:19|20)\d{2}\b"
        r"|\s+[Ss]\d{1,2}(?:\s*[Ee]\d{1,4})?\b"
        r"|\s+\d{3,4}[pPiI]\b",
        s, maxsplit=1,
    )[0]
    series, _, _ = parse_episode(s)
    series = re.sub(r"\s{2,}", " ", (series or "")).strip(" -_·")
    if series:
        return series[:60]
    # 3) 兜底：去掉所有方括号片段，截一段
    fallback = re.sub(r"\s*\[[^\]]*\]", " ", t)
    fallback = re.sub(r"\s{2,}", " ", fallback).strip()
    return fallback[:60]


# ---------------------------------------------------------------- 模板渲染

_TPL_RE = re.compile(r"\$\{(\w+)\}")
# 渲染后残留的空标记：${tmdbid} 没值时 {tmdb-} / [tmdbid=] 要清掉，
# 否则会生成「{tmdb-}」这种脏目录名，刮削器认不出来。
_EMPTY_MARK_RE = re.compile(r"\s*\{tmdb-\}\s*|\s*\[tmdbid=\]\s*", re.I)


def render_tpl(tpl, ctx):
    """把 ${name} 换成 ctx 里的值。未定义的变量渲染成空串。"""
    if not tpl:
        return ""

    def _sub(m):
        v = ctx.get(m.group(1))
        return "" if v is None else str(v)

    out = _TPL_RE.sub(_sub, tpl)
    out = _EMPTY_MARK_RE.sub("", out)
    # 「{tmdb-}」清掉后可能留下连续空格或空括号，顺手收敛一下
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\(\s*\)|\[\s*\]", "", out)
    out = re.sub(r"/+", "/", out)
    return out.strip().rstrip("/")


def pinyin_letter(name):
    """取首字拼音首字母，用于 A-Z 分目录。

    装了 pypinyin 就用它，没装就退回「中文→#」，英文按首字母。
    容器里没装 pypinyin，所以中文番剧会落到 # 号目录，
    和 ani-rss 的 A-Z 归类不完全一致，但不影响播放。
    """
    s = (name or "").strip()
    if not s:
        return "#"
    try:
        from pypinyin import lazy_pinyin, Style  # type: ignore
        py = lazy_pinyin(s, style=Style.FIRST_LETTER, errors="ignore")
        if py and py[0] and py[0][0].isalpha():
            return py[0][0].upper()
    except Exception:
        pass
    ch = s[0]
    if ch.isascii() and ch.isalpha():
        return ch.upper()
    return "#"


def quarter_of_month(month):
    try:
        m = int(month)
    except Exception:
        return "", "", ""
    q = (m - 1) // 3 + 1
    names = {1: "冬", 2: "春", 3: "夏", 4: "秋"}
    return q, "%02d" % q, names.get(q, "")


def split_subgroup(title):
    """从种子标题里抠字幕组 / 发布组。

    常见两种写法：
      [Anime]Swallowed Star S07E254 ...        → Anime
      [Lilith-Raws] 某番 - 01 [Baha][WEB-DL]   → Lilith-Raws
    """
    t = (title or "").strip()
    m = re.match(r"^\[([^\]]{1,40})\]", t)
    if m:
        g = m.group(1).strip()
        # 「Anime」是 M-Team 的分类前缀，不是字幕组
        if g.lower() not in ("anime", "tv", "movie"):
            return g
    return ""


def guess_resolution(title):
    m = re.search(r"(\d{3,4})[pPiI]", title or "")
    return (m.group(1) + "p") if m else ""


def build_template_ctx(sub, item=None, season=None, episode=None, tmdb=None):
    """拼出模板渲染用的变量表。路径和重命名共用一套。"""
    tmdb = tmdb or {}
    sub = sub or {}
    title = (tmdb.get("name") or sub.get("title") or "").strip()
    jp_title = (tmdb.get("original_name") or "").strip()
    date = (tmdb.get("first_air_date") or tmdb.get("release_date") or "").strip()
    year = date[:4] if len(date) >= 4 else ""
    month = ""
    if len(date) >= 7:
        month = str(int(date[5:7])) if date[5:7].isdigit() else ""
    quarter, quarter_format, quarter_name = quarter_of_month(month) if month else ("", "", "")
    tmdbid = tmdb.get("id") or sub.get("tmdb_id") or ""

    try:
        season_i = int(season) if season not in (None, "") else 1
    except Exception:
        season_i = 1
    ep = episode
    if ep is None:
        ep_s = ep_fmt = ""
    else:
        ep_s = str(ep)
        # 254 → 254 保持三位；1 → 01。X.5 集保留小数不补零。
        if isinstance(ep, float) or "." in ep_s:
            ep_fmt = ep_s
        else:
            ep_fmt = "%02d" % int(ep) if int(ep) < 100 else str(int(ep))

    return {
        # ---- 路径 ----
        "title": title,
        "jpTitle": jp_title,
        "letter": pinyin_letter(title),
        "tmdbid": tmdbid,
        "year": year,
        "tmdbYear": year,
        "month": month,
        "monthFormat": ("%02d" % int(month)) if month else "",
        "quarter": quarter,
        "quarterFormat": quarter_format,
        "quarterName": quarter_name,
        "season": season_i,
        "seasonFormat": "%02d" % season_i,
        "bgmId": sub.get("bgm_id") or "",
        # ---- 重命名 ----
        "itemTitle": (item or {}).get("title", ""),
        "episode": ep_s,
        "episodeFormat": ep_fmt,
        "subgroup": split_subgroup((item or {}).get("title", "")),
        "resolution": guess_resolution((item or {}).get("title", "")),
    }


def resolve_save_path(cfg, sub, item=None, season=None, episode=None, tmdb=None):
    """算出这条种子该存哪儿。

    优先级：订阅自定义路径 > 剧场版模板（is_movie）> 全局番剧模板 > 老字段 save_path
    """
    ctx = build_template_ctx(sub, item, season, episode, tmdb)
    paths = cfg.get("paths") or {}
    tpl = (sub.get("custom_path") or "").strip()
    if not tpl:
        if sub.get("is_movie"):
            tpl = (paths.get("movie") or "").strip()
        if not tpl:
            tpl = (paths.get("download") or "").strip()
    if not tpl:
        # 没配模板就退回老的固定保存路径
        return ((sub.get("save_path") or (cfg.get("qbittorrent") or {}).get("save_path") or "")
                .strip())
    return render_tpl(tpl, ctx)


def compute_series_root(rendered_path):
    """从渲染后的保存路径倒推「番剧根目录」，用于磁盘扫描去重。

    模板形如 /Media/Anime/吞噬星空 {tmdb-123}/Season 01，
    番剧目录是 Season XX 的上一级；没有 Season 段就直接用本身。
    """
    p = (rendered_path or "").strip().rstrip("/")
    if not p:
        return ""
    parts = p.split("/")
    for i in range(len(parts) - 1, -1, -1):
        if re.match(r"^(Season|S)\s*\d+$", parts[i].strip(), re.I):
            return "/".join(parts[:i])
    return p


def render_rename_name(cfg, sub, item, season, episode, tmdb, ext=".mkv"):
    """算出重命名后的文件名（不含目录）。"""
    paths = cfg.get("paths") or {}
    tpl = (sub.get("custom_rename_template") or "").strip()
    if not tpl and sub.get("is_movie"):
        # 电影只有一集：默认用「片名 (年份)」，不要把没集数的 S01E 拼进文件名
        tpl = (paths.get("movie_rename_template") or "").strip()
    if not tpl:
        tpl = (paths.get("rename_template") or "").strip()
    if not tpl:
        tpl = "${title} S${seasonFormat}E${episodeFormat}"
    ctx = build_template_ctx(sub, item, season, episode, tmdb)

    name = render_tpl(tpl, ctx)
    if paths.get("rename_del_tmdbid"):
        name = re.sub(r"\s*[\[{]\s*tmdb[-=]?\d*\s*[\]}]", "", name, flags=re.I)
    if paths.get("rename_del_year"):
        name = re.sub(r"\s*[\(\[]?\s*(19|20)\d{2}\s*[\)\]]", "", name)
    name = re.sub(r"[\\/:*?\"<>|]", " ", name)   # 文件名非法字符
    name = re.sub(r"\s{2,}", " ", name).strip(" .-")

    max_len = int(paths.get("rename_max_len") or 0)
    if max_len > 0 and len(name) > max_len:
        name = name[:max_len].rstrip(" .-")
    if not name:
        name = (tmdb or {}).get("name") or (sub or {}).get("title") or "unknown"
    return name + ext


# ---------------------------------------------------------------- TMDB

TMDB_CACHE_PATH = os.path.join(DATA_DIR, "tmdb_cache.json")
_tmdb_cache = None
_tmdb_lock = threading.Lock()


def _load_tmdb_cache():
    global _tmdb_cache
    if _tmdb_cache is None:
        try:
            with open(TMDB_CACHE_PATH, "r", encoding="utf-8") as f:
                _tmdb_cache = json.load(f)
        except Exception:
            _tmdb_cache = {}
    return _tmdb_cache


def _save_tmdb_cache(cache):
    try:
        ensure_data_dir()
        tmp = TMDB_CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
        os.replace(tmp, TMDB_CACHE_PATH)
    except Exception as e:
        log(f"TMDB 缓存写入失败: {e}", "WARN", "TMDB")


def net_proxy(cfg):
    """全局网络代理（顶层 proxy），留空表示直连。用于 RSS 抓取等通用请求。"""
    return ((cfg or {}).get("proxy") or "").strip()


def tmdb_proxy(cfg):
    """TMDB / 海报专用代理（tmdb.proxy），留空时回退全局 proxy。

    RSS 抓取只读 net_proxy()，不会走 tmdb.proxy；
    国内直连 api.themoviedb.org 常被 DNS 污染，只给 TMDB 配代理即可。
    """
    t = ((cfg or {}).get("tmdb") or {})
    return (t.get("proxy") or "").strip() or net_proxy(cfg)


def net_session(cfg, proxy=None):
    s = requests.Session()
    p = net_proxy(cfg) if proxy is None else (proxy or "").strip()
    if p:
        s.proxies = {"http": p, "https": p}
    return s


def _tmdb_session(cfg):
    return net_session(cfg, tmdb_proxy(cfg))


def _tmdb_get(cfg, url, params, timeout=20, retries=3):
    """TMDB 请求走代理，偶发 SSL 断流；重试几次再报错。

    不重试的话，一次抖动就会让「自动匹配」漏掉订阅，
    而且 tmdb_lookup 会把 None 当结果，用户看到的是「没找到」。
    """
    last = None
    for i in range(retries):
        try:
            return _tmdb_session(cfg).get(url, params=params, timeout=timeout)
        except (requests.exceptions.SSLError,
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout) as e:
            last = e
            if i < retries - 1:
                time.sleep(0.8 * (i + 1))
    raise last


def tmdb_url(tmdb_id, kind="tv"):
    """拼出能在浏览器里直接打开的 TMDB 页面，给用户核对匹配对不对。"""
    if not tmdb_id:
        return ""
    k = "movie" if str(kind) == "movie" else "tv"
    return f"https://www.themoviedb.org/{k}/{tmdb_id}?language=zh-CN"


def _tmdb_item(it, kind):
    """把 TMDB 原始结果裁成前端好用的形状（带 url，方便点开核对）。"""
    date = it.get("first_air_date") or it.get("release_date") or ""
    pid = it.get("id")
    poster = it.get("poster_path")
    return {
        "id": pid,
        "name": it.get("name") or it.get("title") or "",
        "original_name": it.get("original_name") or it.get("original_title") or "",
        "first_air_date": date,
        "year": date[:4],
        "overview": (it.get("overview") or "")[:120],
        "poster": ("https://image.tmdb.org/t/p/w92" + poster) if poster else "",
        # 评分只保留一位小数，前端直接展示不用再裁剪
        "vote": round(float(it.get("vote_average") or 0), 1),
        "kind": kind,
        "url": tmdb_url(pid, kind),
    }


def _norm_title(s):
    """标题归一：去掉空白和中文标点，方便判断「是不是同一个名字」。"""
    s = (s or "").strip().lower()
    for ch in " 　·•・-—_()（）[]【】:：!！?？,，.。":
        s = s.replace(ch, "")
    return s


def _pick_best(results, query):
    """TMDB 按相关度排序，但同名合集/衍生作常混在前面，先挑名字完全一致的。"""
    q = _norm_title(query)
    for it in results or []:
        if _norm_title(it.get("name")) == q or _norm_title(it.get("original_name")) == q:
            return it
    return results[0] if results else None


# 订阅名里常见的后缀，TMDB 上的条目名通常不带它们
_TITLE_SUFFIX_RE = re.compile(
    r"[\s　]*(年番|合集篇|合集|剧场版|TV版|全集|"
    r"第[一二三四五六七八九十0-9]+季|season\s*\d+)[\s　]*$", re.I)


def _strip_suffix(title):
    """去掉「年番」「合集篇」「第X季」这类副标题，拿去重搜。"""
    s = (title or "").strip()
    prev = None
    while s and s != prev:
        prev = s
        s = _TITLE_SUFFIX_RE.sub("", s).strip()
    return s


def tmdb_best(cfg, title, kind=None):
    """按订阅名搜 TMDB 并挑出最像的一条。

    带「年番」这类后缀的标题 TMDB 多半搜不到，去掉后缀再试一次。
    """
    t = (title or "").strip()
    if not t:
        return None
    res = tmdb_search(cfg, t, kind=kind or "tv")
    if not res and not kind:
        res = tmdb_search(cfg, t, kind="movie")
    best = _pick_best(res, t)
    if best:
        return best
    alt = _strip_suffix(t)
    if alt and alt != t:
        res = tmdb_search(cfg, alt, kind=kind or "tv")
        if not res and not kind:
            res = tmdb_search(cfg, alt, kind="movie")
        return _pick_best(res, alt)
    return None


def tmdb_search(cfg, query, year=None, kind="tv"):
    """按名字搜 TMDB，返回精简后的候选列表。"""
    t = cfg.get("tmdb") or {}
    key = (t.get("api_key") or "").strip()
    if not key:
        raise RuntimeError("未配置 TMDB API Key")
    api = "https://api.themoviedb.org"
    params = {
        "api_key": key,
        "query": query,
        "language": t.get("language") or "zh-CN",
        "include_adult": "false",
    }
    if year:
        params["year" if kind == "movie" else "first_air_date_year"] = year
    s = _tmdb_session(cfg)
    r = _tmdb_get(cfg, f"{api}/3/search/{kind}", params)
    if r.status_code == 401:
        raise RuntimeError("TMDB 拒绝了这个 API Key（401）")
    r.raise_for_status()
    return [_tmdb_item(it, kind) for it in (r.json().get("results") or [])[:10]]


def tmdb_detail(cfg, tmdb_id, kind="tv"):
    """按 ID 直接取详情。

    手填了 ID 的订阅必须走这条路：拿标题去搜很可能撞上同名的另一部
    （「吞噬星空」旁边就躺着「吞噬星空 合集篇」），ID 和标题就对不上了。
    按传入类型 404 时自动换另一种类型再试：电影 ID 被当成 tv 查（或旧数据
    is_movie 标错）时也能拿到详情与正确的 /movie/ 链接。
    """
    t = cfg.get("tmdb") or {}
    key = (t.get("api_key") or "").strip()
    tid = str(tmdb_id or "").strip()
    if not key or not tid:
        return None
    base_k = "movie" if str(kind) == "movie" else "tv"
    other_k = "tv" if base_k == "movie" else "movie"
    lang = t.get("language") or "zh-CN"
    cache = _load_tmdb_cache()
    for idx, k in enumerate((base_k, other_k)):
        ck = f"id:{k}:{tid}|{lang}"
        hit = cache.get(ck)
        if hit:
            return hit
        try:
            s = _tmdb_session(cfg)
            r = _tmdb_get(cfg, f"https://api.themoviedb.org/3/{k}/{tid}",
                          {"api_key": key, "language": lang})
            if r.status_code == 404:
                if idx == 0:
                    continue  # 类型不对，换另一种再试
                log(f"TMDB 上没有该 ID（tv/movie 都 404）id={tid}", "WARN", "TMDB")
                return None
            if r.status_code == 401:
                raise RuntimeError("TMDB 拒绝了这个 API Key（401）")
            r.raise_for_status()
            info = _tmdb_item(r.json(), k)
            if idx > 0:
                log(f"TMDB ID {tid} 按 {base_k} 查不到，实际是 {k}", "INFO", "TMDB")
        except Exception as e:
            log(f"TMDB 详情查询失败（{k}/{tid}）: {e}", "WARN", "TMDB")
            return None
        with _tmdb_lock:
            cache[ck] = info
            _save_tmdb_cache(cache)
        return info
    return None


def tmdb_lookup(cfg, query, kind=None):
    """番剧优先，搜不到再当剧场版搜。结果进缓存。"""
    t = cfg.get("tmdb") or {}
    if not t.get("enabled", True) or not (t.get("api_key") or "").strip():
        return None
    q = (query or "").strip()
    if not q:
        return None
    cache = _load_tmdb_cache()
    ck = f"{q}|{t.get('language')}|{kind or 'auto'}"
    hit = cache.get(ck)
    if hit:
        return hit
    try:
        best = tmdb_best(cfg, q, kind=kind)
    except Exception as e:
        log(f"TMDB 查询失败（{q}）: {e}", "WARN", "TMDB")
        return None
    if not best:
        return None
    with _tmdb_lock:
        cache[ck] = best
        _save_tmdb_cache(cache)
    return best


def tmdb_for_sub(cfg, sub):
    """给订阅拿到 TMDB 信息：手填 id 优先，否则按标题搜。"""
    if not sub:
        return None
    t = cfg.get("tmdb") or {}
    if not t.get("enabled", True) or not (t.get("api_key") or "").strip():
        return None
    manual = str(sub.get("tmdb_id") or "").strip()
    kind = "movie" if sub.get("is_movie") else "tv"
    if manual:
        # 手填了 id 就按 id 查详情，别再拿标题去猜——同名剧太多，猜错就串剧了
        info = tmdb_detail(cfg, manual, kind)
        if info:
            return info
        return {"id": manual, "name": sub.get("title") or "", "original_name": "",
                "first_air_date": "", "year": "", "url": tmdb_url(manual, kind),
                "kind": kind}
    return tmdb_lookup(cfg, sub.get("title") or "", kind=(kind if sub.get("is_movie") else None))


# ---------------------------------------------------------------- RSS

def build_rss_url(cfg):
    """返回 RSS 链接。

    注意：M-Team 的 sign 是对整条 URL 计算的签名，任何参数（含 pageSize）
    被改动都会导致「簽名錯誤」。所以这里原样使用用户填写的 URL，
    只去掉可能存在的首尾空白。想要更多条数请在 M-Team 站点上重新生成。
    """
    return (cfg.get("rss_url") or "").strip()


def fetch_rss(url, cfg=None):
    # 直接把种子下载直链（/api/rss/dlv2?... 或 download.php / .torrent）填成
    # RSS 源地址时，先给出明确提示，不去请求再看一堆签名/格式报错。
    if dlv2_tid(url) or re.search(r"/download\.php|\.torrent(?:$|\?)", url or "", re.I):
        raise ValueError(
            "这个地址是种子下载直链，不是 RSS 订阅源。"
            "单独下载这条种子请到「订阅 → ＋ 合集 / 电影」粘贴；"
            "自动追更请在 M-Team 复制以 /api/rss/fetch 开头的 RSS 链接。"
        )
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; mtrss/1.0)",
        "Accept": "application/rss+xml, application/xml, text/xml, */*",
    }
    r = (net_session(cfg) if cfg is not None else requests.Session()).get(
        url, headers=headers, timeout=30
    )
    r.raise_for_status()
    body = r.content
    # 把 RSS 地址错填成种子直链（/api/rss/dlv2?... 或 .torrent）时给出明确提示
    head0 = body[:260].lstrip()
    if head0.startswith(b"d") and b"4:info" in body[:4096]:
        raise ValueError(
            "这个地址返回的是 .torrent 种子文件，不是 RSS 订阅源。"
            "单独下载这条种子请到「订阅 → ＋ 合集 / 电影」粘贴；"
            "自动追更请在 M-Team 复制以 /api/rss/fetch 开头的 RSS 链接。"
        )
    # M-Team 出错时会返回 JSON 而不是 XML，这里给出可读的提示
    head = body[:200].lstrip()
    if head.startswith(b"{"):
        try:
            err = json.loads(body.decode("utf-8", "ignore"))
            msg = err.get("message") or err.get("msg") or "未知错误"
        except Exception:
            msg = "返回了非 XML 内容"
        raise ValueError(
            f"RSS 源返回错误：{msg}。"
            "常见原因是 RSS 链接里的 sign 签名失效（例如手动改过 pageSize），"
            "或该链接已在站点侧被重置，请到 M-Team 重新复制一条 RSS 链接。"
        )
    return body


class TorrentLinkExpired(ValueError):
    """种子直链过期或签名失效。

    M-Team 的 /api/rss/dlv2 直链带 t（时间戳）+ sign（签名），实测只有几分钟有效；
    过期后站点会返回「連結不可用！ 超出有效期」。单独拎出这个异常，方便自动用
    当前 RSS 里同一 tid 的新签名直链重试。
    """


_TORRENT_EXPIRED_HINTS = (
    "超出有效期", "連結不可用", "链接不可用", "已失效", "已过期", "過期",
    "簽名", "签名", "expired", "invalid sign", "sign error",
)


def _looks_expired_msg(msg):
    s = str(msg or "").lower()
    return any(k in s for k in _TORRENT_EXPIRED_HINTS)


def dlv2_tid(url):
    """从 M-Team 种子直链 /api/rss/dlv2?...&tid=123 中取出 tid；不是这类链接返回 ''。"""
    try:
        sp = urlsplit((url or "").strip())
    except Exception:
        return ""
    if "/api/rss/dlv2" not in (sp.path or "").lower():
        return ""
    tid = (parse_qs(sp.query or "", keep_blank_values=True).get("tid") or [""])[0].strip()
    return tid if tid.isdigit() else ""


def fetch_torrent(url, cfg=None, timeout=35):
    """由 mtrss 自己（走全局代理）把 .torrent 文件内容取回来。

    qBittorrent 容器自身不一定能访问 rss.m-team.cc（实测会“连接远程服务器超时”，
    此时 qB 的 add 接口虽然先回「已受理」，任务过一会却会失败消失）。
    所以改成 mtrss 把种子文件下载好，再以文件形式上传给 qB，qB 不需要外网。
    """
    if not url:
        raise ValueError("没有下载链接")
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; mtrss/1.0)",
        "Accept": "application/x-bittorrent, */*",
    }
    # 走代理访问 PT 站偶尔会抽风（如 Max retries exceeded），重试 2 次再报错
    last_err = None
    for attempt in range(3):
        try:
            r = (net_session(cfg) if cfg is not None else requests.Session()).get(
                url, headers=headers, timeout=timeout
            )
            break
        except (requests.exceptions.SSLError,
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout) as e:
            last_err = e
            if attempt < 2:
                time.sleep(0.6 * (attempt + 1))
    else:
        raise ValueError(
            f"连接 PT 站点失败（网络或代理波动）：{str(last_err)[:140]}"
        )
    body = r.content or b""
    if r.status_code != 200:
        text = body[:300].decode("utf-8", "ignore")
        if r.status_code in (401, 403, 404, 410) or _looks_expired_msg(text):
            raise TorrentLinkExpired(f"种子直链已失效（HTTP {r.status_code}）")
        r.raise_for_status()
    head = body[:300].lstrip()
    if head.startswith(b"<?xml") or head.startswith(b"<rss"):
        raise ValueError(
            "这是 RSS 订阅源地址，不是种子下载直链。请粘贴「下载种子」按钮的直链"
            "（通常包含 download.php 或 /api/rss/dlv2），RSS 源地址要填在「设置 → RSS 源」。"
        )
    if head.startswith(b"{") or head.startswith(b"<"):
        msg = ""
        try:
            j = json.loads(body.decode("utf-8", "ignore"))
            msg = j.get("message") or j.get("msg") or ""
        except Exception:
            msg = body[:120].decode("utf-8", "ignore")
        if _looks_expired_msg(msg):
            raise TorrentLinkExpired(f"种子直链已过期：{msg or '链接不可用/超出有效期'}")
        raise ValueError(f"种子直链返回错误内容：{msg or head[:80]!r}")
    if b"4:info" not in body:
        raise ValueError(f"种子直链返回的不是 .torrent 文件（{len(body)} 字节）")
    return body


def refresh_dlv2_link(link, cfg, cache=None):
    """用当前 RSS 里的同一 tid 新签名直链，替换已过期的 M-Team dlv2 直链。

    RSS 源每次抓取都会生成带当前时间戳的新直链，只要这条种子还在最近的
    RSS 列表里，就能自动续上，不用回站点重新点「下载种子」。
    找不到返回 ''；同一个请求里处理多条链接时用 cache 避免重复抓 RSS。
    """
    tid = dlv2_tid(link)
    if not tid:
        return ""
    rss_url = build_rss_url(cfg)
    if not rss_url:
        return ""
    cache = cache if cache is not None else {}
    if "items" not in cache:
        try:
            cache["items"] = parse_items(fetch_rss(rss_url, cfg))
        except Exception as e:
            cache["items"] = []
            cache["err"] = str(e)
    for it in cache.get("items") or []:
        u = it.get("dl_url") or ""
        if u and u != link and dlv2_tid(u) == tid:
            return u
    return ""


def fetch_torrent_auto(link, cfg, cache=None):
    """取回 .torrent；M-Team 直链过期时自动用当前 RSS 的新签名直链重试一次。

    返回 (body, used_link, refreshed)。找不到同 tid 的新直链时给出可操作提示。
    """
    try:
        return fetch_torrent(link, cfg), link, False
    except TorrentLinkExpired as e:
        fresh = refresh_dlv2_link(link, cfg, cache)
        if fresh:
            try:
                return fetch_torrent(fresh, cfg), fresh, True
            except TorrentLinkExpired:
                raise TorrentLinkExpired(
                    "已从当前 RSS 刷新了这条种子的新签名直链，但仍被判定失效："
                    "种子可能已被删除，或 RSS 链接本身已失效，请到 M-Team 重新获取。"
                ) from None
        tid = dlv2_tid(link)
        if tid:
            extra = ""
            if cache and cache.get("err"):
                extra = f"（读取 RSS 源也失败了：{cache['err']}）"
            raise TorrentLinkExpired(
                f"{e}。M-Team 直链带时间签名，只有几分钟有效；"
                f"当前 RSS 最近列表里没有同一 tid（{tid}）{extra}。"
                "请回 M-Team 重新点一次「下载种子」复制新链接，"
                "或在 RSS 预览里重新复制这条种子的直链。"
            ) from None
        raise


def parse_items(xml_bytes):
    items = []
    root = ET.fromstring(xml_bytes)
    channel = root.find("channel")
    if channel is None:
        return items

    for it in channel.findall("item"):
        def g(tag):
            el = it.find(tag)
            return el.text if el is not None and el.text else ""

        title = g("title")
        guid = g("guid") or g("link") or title
        desc_raw = g("description")
        desc = strip_tags(desc_raw)

        # enclosure 里是种子直链
        dl_url = ""
        length = 0
        enc = it.find("enclosure")
        if enc is not None:
            dl_url = enc.get("url", "")
            length = parse_size(enc.get("length", "0"))

        # 分类
        cat_el = it.find("category")
        category = cat_el.text if cat_el is not None else ""

        # 大小：优先 enclosure length，其次描述里的「大小」
        size = length
        if not size:
            m = re.search(r"大小[:：]\s*([\d.]+\s*[KMGT]i?B)", desc, re.I)
            if m:
                size = parse_size(m.group(1))

        # 促销标签：M-Team 一般把 FREE / 2X / 50% 写在描述或标题里
        blob = (title + " " + desc).upper()
        free = any(k in blob for k in ("FREE", "免费", "2X", "2XFREE", "50%", "30%"))
        # 严格判断：只有 FREE / 2X / 免费 才算"免费下载"
        truly_free = any(k in blob for k in ("FREE", "免费", "2X"))

        # 做种人数
        seeders = 0
        m = re.search(r"(?:做种|Seeders?)[:：\s]*(\d+)", desc, re.I)
        if m:
            seeders = int(m.group(1))

        # 发布时间戳：预览页排序用，解析失败就留 0
        pub_raw = g("pubDate")
        pub_ts = 0
        if pub_raw:
            try:
                from email.utils import parsedate_to_datetime
                pub_ts = int(parsedate_to_datetime(pub_raw).timestamp())
            except Exception:
                pub_ts = 0

        items.append({
            "guid": guid,
            "title": title,
            "desc": desc,
            "dl_url": dl_url,
            "size": size,
            "size_h": human_size(size),
            "category": category,
            "free": truly_free,
            "any_promo": free,
            "seeders": seeders,
            "pub": pub_raw,
            "pub_ts": pub_ts,
        })
    return items


# ---------------------------------------------------------------- 匹配

def match_sub(item, sub):
    title = item["title"]
    include = sub.get("match") or []
    exclude = sub.get("exclude") or []

    if include:
        if not any(re.search(p, title, re.I) for p in include):
            return False
    if exclude:
        if any(re.search(p, title, re.I) for p in exclude):
            return False
    return True


def pass_filter(item, flt, stats=None):
    """返回 (是否通过, 原因)

    注：以前有个 only_free「只下免费种」选项，但 M-Team 的 RSS 不返回
    FREE / 2X 等促销信息，只能从标题里误判，实际没有意义，已移除。
    """
    if item["seeders"] and flt.get("min_seeders"):
        if item["seeders"] < int(flt["min_seeders"]):
            return False, f"做种不足({item['seeders']})"

    size_gb = item["size"] / (1024 ** 3) if item["size"] else 0
    if flt.get("min_size_gb") and size_gb and size_gb < float(flt["min_size_gb"]):
        return False, f"体积过小({size_gb:.2f}G)"
    if flt.get("max_size_gb") and size_gb and size_gb > float(flt["max_size_gb"]):
        return False, f"体积过大({size_gb:.2f}G)"

    for kw in (flt.get("exclude_keywords") or []):
        if kw and re.search(kw, item["title"], re.I):
            return False, f"命中排除词({kw})"

    return True, ""


# ---------------------------------------------------------------- qBittorrent

_QB_STATE_ZH = {
    "downloading": "下载中", "stalledDL": "等待下载", "metaDL": "解析元数据",
    "forcedDL": "强制下载", "queuedDL": "排队中",
    "pausedDL": "已暂停", "stoppedDL": "已暂停",
    "uploading": "做种中", "stalledUP": "做种中", "forcedUP": "强制做种",
    "queuedUP": "排队做种", "pausedUP": "已暂停", "stoppedUP": "已暂停",
    "checkingDL": "校验中", "checkingUP": "校验中", "checkingResumeData": "校验中",
    "error": "出错", "missingFiles": "文件丢失",
}


class QB:
    """qBittorrent 客户端，只走 API Key 认证。

    key 在 qB 的「设置 → Web UI → API Key」生成（qBittorrent >= 5.2.0）。
    每个请求带 Authorization: Bearer，无状态、不登录、不留 cookie。
    注意：API key 不能用于 /api/v2/auth/* 端点，所以这里不调 login。
    """

    def __init__(self, conf):
        self.base = (conf.get("url") or "http://127.0.0.1:8081").rstrip("/")
        self.api_key = (conf.get("api_key") or "").strip()
        self.category = conf.get("category") or ""
        self.save_path = conf.get("save_path") or ""
        self.s = requests.Session()
        if self.api_key:
            self.s.headers["Authorization"] = f"Bearer {self.api_key}"
        # 最近一次 add() 的结果备注：是否命中已有任务、是否帮它恢复了下载
        self.add_duplicate = False
        self.add_resumed = False
        self.add_existing = None

    @property
    def auth_mode(self):
        return "api_key" if self.api_key else "none"

    def connect(self):
        """验证连接。没有 key 直接报错，不做任何免登录兜底。"""
        if not self.api_key:
            raise RuntimeError("未配置 qBittorrent API Key")
        r = self.s.get(f"{self.base}/api/v2/app/version", timeout=15)
        if r.status_code == 200:
            return True
        if r.status_code in (401, 403):
            raise RuntimeError(
                "qBittorrent 拒绝了 API Key（无效、已被轮换，或本机 IP 被封禁）"
            )
        raise RuntimeError(
            f"qBittorrent 连接失败: HTTP {r.status_code} {(r.text or '')[:120]}"
        )

    def add(self, url, name="", save_path=None, category=None, tags=None,
            torrent_bytes=None, torrent_filename=None):
        """添加种子。save_path 为空则用全局默认。

        torrent_bytes 有值时直接用 multipart 上传 .torrent 文件（qB 不用自己
        联网拉种子，最稳）；否则退回旧的 URL 添加方式。
        qB 5.2 起 add 的响应里带 added_torrent_ids，能直接拿到 hash，
        省掉「加完再按标题反查」那一步；老版本拿不到就返回空。
        tags 是逗号分隔的标签，qB 会在任务列表里显示成小标签。

        已有同 infohash 的任务时不会重复提交给 qB：私有种子重复添加会让 qB
        尝试合并 tracker 失败，顺手把已有任务停掉（stoppedDL）。这里直接返回
        重复结果；若已有任务停在下完之前，还会自动帮它恢复下载。
        """
        self.add_duplicate = False
        self.add_resumed = False
        self.add_existing = None
        sp = (save_path if save_path is not None else self.save_path) or ""
        cat = (category if category is not None else self.category) or ""
        tg = (tags or "").strip()
        fields = {}
        if sp:
            fields["savepath"] = sp
            fields["autoTMM"] = "false"   # 关掉自动管理，否则会被分类的默认路径覆盖
        if cat:
            fields["category"] = cat
        if tg:
            fields["tags"] = tg

        ih = torrent_info_hash(torrent_bytes) if torrent_bytes else ""
        if ih:
            for t in self.list_info():
                if (t.get("hash") or "").strip().lower() == ih.lower():
                    return self._dup_result(t)

        if torrent_bytes:
            files = {
                "torrents": (
                    torrent_filename or "torrent.torrent",
                    torrent_bytes,
                    "application/x-bittorrent",
                )
            }
            r = self.s.post(
                f"{self.base}/api/v2/torrents/add",
                data=fields,
                files=files,
                timeout=60,
            )
            return self._finish_add(r, name, ih)

        data = {"urls": url}
        data.update(fields)
        r = self.s.post(f"{self.base}/api/v2/torrents/add", data=data, timeout=30)
        ok, reason, hashes = self._finish_add(r, name, "")
        if not ok and r.status_code == 415:
            # 有些版本要求 JSON
            payload = {"urls": url, "savepath": sp, "category": cat}
            if tg:
                payload["tags"] = tg
            r = self.s.post(
                f"{self.base}/api/v2/torrents/add",
                json=payload,
                timeout=30,
            )
            ok, reason, hashes = self._finish_add(r, name, "")
        return ok, reason, hashes

    def _finish_add(self, r, name="", ih=""):
        """处理 add 的响应：409 时查已有任务当作「已存在」，不视为失败。"""
        if r.status_code == 409:
            t = None
            tasks = self.list_info()
            if ih:
                for x in tasks:
                    if (x.get("hash") or "").strip().lower() == ih.lower():
                        t = x
                        break
            nm = (name or "").strip()
            if t is None and nm:
                for x in tasks:
                    if (x.get("name") or "").strip() == nm:
                        t = x
                        break
            if t is not None:
                return self._dup_result(t)
            return False, "qBittorrent 返回 HTTP 409 Conflict（可能有重复任务，但没查到对应任务）", []
        return self._judge_add(r)

    def _dup_result(self, t):
        """已存在相同任务时的统一返回：下载未完成却停着就顺手恢复。"""
        self.add_duplicate = True
        self.add_existing = t
        h = (t.get("hash") or "").strip()
        state = str(t.get("state") or "")
        try:
            prog = round(float(t.get("progress") or 0) * 100, 1)
        except Exception:
            prog = 0
        resumed = False
        if state in ("stoppedDL", "pausedDL") and h:
            ok, _why = self.start(h)
            if ok:
                resumed = True
                state = "downloading"
        self.add_resumed = resumed
        tname = t.get("name") or ""
        where = (t.get("save_path") or "").strip()
        tail = f"进度 {prog}%" + (f"，保存到 {where}" if where else "")
        if resumed:
            msg = f"已在 qBittorrent 中（之前被暂停），已自动恢复下载：{tname}（{tail}）"
        else:
            label = _QB_STATE_ZH.get(state, state or "未知状态")
            msg = f"已在 qBittorrent 中，未重复添加：{tname}（状态：{label}，{tail}）"
        return True, msg, ([h] if h else [])

    def start(self, hash_):
        """恢复/开始任务。qBittorrent 5.x 用 /torrents/start，老版本退回 /resume。"""
        h = str(hash_ or "").strip()
        if not h:
            return False, "缺少 hash"
        for ep in ("start", "resume"):
            try:
                r = self.s.post(
                    f"{self.base}/api/v2/torrents/{ep}",
                    data={"hashes": h},
                    timeout=20,
                )
            except Exception as e:
                return False, str(e)
            if r.status_code == 200:
                return True, "ok"
            if r.status_code != 404:
                return False, f"HTTP {r.status_code} {(r.text or '')[:100]}"
        return False, "qBittorrent 不支持 start / resume 接口"

    def rename_torrent(self, hash_, name):
        """改 qB 任务列表里显示的名字（不是种子内部的文件名）。

        renameFile 只动种子里的文件，任务标题始终是原始种子名，
        在 qB 界面里看着还是一大串「[Anime]Swallowed Star S07E254 2160p...」。
        单文件种子的 name 同时就是磁盘文件名，所以传进来的 name 要带扩展名。
        """
        r = self.s.post(
            f"{self.base}/api/v2/torrents/rename",
            data={"hash": hash_, "name": name},
            timeout=20,
        )
        if r.status_code == 200:
            return True, "ok"
        return False, f"HTTP {r.status_code} {(r.text or '')[:100]}"

    def stop(self, hash_):
        """停止任务（下载中=暂停下载，做种中=停止做种）。

        qBittorrent 5.x 的接口是 /torrents/stop（/pause 已 404）；
        老版本没有 stop 时自动退回 /pause，兼容 4.x。
        """
        h = str(hash_ or "").strip()
        if not h:
            return False, "缺少 hash"
        for ep in ("stop", "pause"):
            try:
                r = self.s.post(
                    f"{self.base}/api/v2/torrents/{ep}",
                    data={"hashes": h},
                    timeout=20,
                )
            except Exception as e:
                return False, str(e)
            if r.status_code == 200:
                return True, "ok"
            if r.status_code != 404:
                return False, f"HTTP {r.status_code} {(r.text or '')[:100]}"
        return False, "qBittorrent 不支持 stop / pause 接口"

    def add_tags(self, hashes, tags):
        """给已有任务补标签（逗号分隔）。标签按「并集」合并，不会覆盖原有标签。"""
        tg = (tags or "").strip()
        hashes = [h for h in (hashes or []) if h]
        if not tg or not hashes:
            return False, "没有标签或 hash"
        r = self.s.post(
            f"{self.base}/api/v2/torrents/addTags",
            data={"hashes": "|".join(hashes), "tags": tg},
            timeout=20,
        )
        if r.status_code == 200:
            return True, "ok"
        return False, f"HTTP {r.status_code} {(r.text or '')[:100]}"

    @staticmethod
    def _judge_add(r):
        """兼容 qBittorrent 4.x 与 5.x 的返回格式。

        4.x: 200 + 正文 "Ok."
        5.x: 202 + JSON {"success_count":1,"pending_count":1,
                         "failure_count":0,"added_torrent_ids":["hash"]}
        返回 (成功?, 说明, hash 列表)。老版本拿不到 hash 就给空列表。
        """
        body = (r.text or "").strip()
        if r.status_code == 415:
            return False, "HTTP 415（需改用 JSON 提交）", []

        # 5.x 的 JSON 返回
        if body.startswith("{"):
            try:
                j = json.loads(body)
            except Exception:
                j = None
            if isinstance(j, dict):
                succ = int(j.get("success_count") or 0)
                pend = int(j.get("pending_count") or 0)
                fail = int(j.get("failure_count") or 0)
                ids = [h for h in (j.get("added_torrent_ids") or []) if h]
                if succ > 0:
                    return True, f"已加入（success={succ}）", ids
                if pend > 0:
                    # 之前把 pending 也当成功，结果 qB 拉种子超时失败后任务直接消失，
                    # 程序却已记录“已下载”不再重试。这里必须算失败，下一轮重试。
                    return False, f"qBittorrent 仅受理未确认（pending={pend}），下一轮重试", ids
                if fail > 0:
                    return False, f"qBittorrent 拒绝（failure={fail}）", ids
                return False, f"未加入：{body[:120]}", ids

        # 4.x 的纯文本返回
        if r.status_code == 200 and "ok" in body.lower():
            return True, "Ok.", []
        if r.status_code in (200, 202) and not body:
            return True, f"HTTP {r.status_code}（无正文，视作已受理）", []
        return False, f"HTTP {r.status_code} {body[:120]}", []

    def version(self):
        r = self.s.get(f"{self.base}/api/v2/app/version", timeout=10)
        if r.status_code == 200:
            return r.text.strip()
        return ""

    def existing_names(self):
        """返回 qB 里已有任务的「标题」与「内容路径」集合，用于第 4 层去重。

        qB 的 info 里 name 是种子名，content_path 是实际落盘路径。
        两者都收进来，任一层对上就认为已存在。
        """
        try:
            r = self.s.get(f"{self.base}/api/v2/torrents/info", timeout=20)
            if r.status_code != 200:
                return set(), set()
            data = r.json()
        except Exception:
            return set(), set()

        names, paths = set(), set()
        for t in data or []:
            n = (t.get("name") or "").strip()
            if n:
                names.add(n)
            cp = (t.get("content_path") or "").strip()
            if cp:
                paths.add(os.path.basename(cp))
            # 单文件种子用 name 作为文件名
        return names, paths

    def list_info(self):
        """取全部任务。反查 hash 时用。"""
        try:
            r = self.s.get(f"{self.base}/api/v2/torrents/info", timeout=20)
            if r.status_code != 200:
                return []
            return r.json() or []
        except Exception:
            return []

    def torrent(self, hash_):
        """按 hash 取单个任务信息。"""
        try:
            r = self.s.get(f"{self.base}/api/v2/torrents/info",
                           params={"hashes": hash_}, timeout=15)
            if r.status_code != 200:
                return None
            arr = r.json() or []
            return arr[0] if arr else None
        except Exception:
            return None

    def files(self, hash_):
        """取任务内的文件列表 [{name, size, progress, priority}]。"""
        try:
            r = self.s.get(f"{self.base}/api/v2/torrents/files",
                           params={"hash": hash_}, timeout=20)
            if r.status_code != 200:
                return []
            return r.json() or []
        except Exception:
            return []

    def rename_file(self, hash_, old_path, new_path):
        """把种子内的文件改名。

        old_path / new_path 都是种子内的相对路径。new_path 不带目录时
        文件会被移到种子根目录，也就是 savepath 下面 —— 这样
        savepath/番剧名/Season 01/番剧名 S01E01.mkv 的结构才对得上。
        """
        r = self.s.post(
            f"{self.base}/api/v2/torrents/renameFile",
            data={"hash": hash_, "oldPath": old_path, "newPath": new_path},
            timeout=20,
        )
        if r.status_code == 200:
            return True, "ok"
        return False, f"HTTP {r.status_code} {(r.text or '')[:100]}"


def scan_local_episodes(save_path, series_hint="", max_depth=3):
    """第 3 层去重：扫磁盘上已存在的 (番剧键, 季, 集)。

    默认扫三层目录（番剧目录/Season XX/），避免全盘遍历拖慢速度。
    max_depth=0 表示只看目录顶层的文件（兼容老版本直接下到默认目录的情况）。
    返回 set[(key, season, episode)]。

    会跳过 Incomplete / 未完成 / 下载中等目录：
    那里的文件是「还没下完」的，若当成「已有」会导致该集永远不下，
    而 qB 那边的任务又可能随时被清掉，最终两头落空。
    """
    found = set()
    if not save_path or not os.path.isdir(save_path):
        return found

    skip_dirs = {"incomplete", "未完成", "downloading", "temp", "tmp",
                 ".incomplete", "partial", "@eadir", "#recycle"}

    max_entries = 4000
    count = 0
    try:
        for root, dirs, files in os.walk(save_path):
            rel = os.path.relpath(root, save_path)
            depth = 0 if rel == "." else rel.count(os.sep) + 1
            dirs[:] = [
                d for d in dirs
                if not d.startswith(".") and d.lower() not in skip_dirs
            ]
            if depth >= max_depth:
                dirs[:] = []
            for fn in files:
                if not re.search(r"\.(mkv|mp4|avi|ts|m2ts|wmv|flv|mov|webm)$", fn, re.I):
                    continue
                count += 1
                if count > max_entries:
                    return found
                key, season, episode = series_key(fn)
                if episode is not None and key:
                    found.add((key, season, episode))
            if count > max_entries:
                return found
    except Exception as e:
        log(f"扫描本地文件出错: {e}", "WARN", "本地扫描")
    return found


# ---------------------------------------------------------------- 主流程

_VIDEO_EXT = (".mkv", ".mp4", ".ts", ".m2ts", ".avi", ".wmv", ".flv", ".mov", ".rmvb", ".webm")


def pick_main_video(files):
    """从种子文件列表里挑出「正片」：扩展名是视频、体积最大、跳过样品。"""
    best = None
    for f in files or []:
        name = (f.get("name") or "").strip()
        if not name:
            continue
        low = name.lower()
        if not low.endswith(_VIDEO_EXT):
            continue
        base = os.path.basename(low)
        if "sample" in base or "trailer" in base:
            continue
        size = int(f.get("size") or 0)
        if best is None or size > best[0]:
            best = (size, name)
    return best[1] if best else None


def find_torrent_for_row(qb, row, claimed):
    """找到队列这一行对应的 qB 任务。

    先用 hash（本地种子加进去时 qB 会直接返回）。
    没有 hash 时按 save_path + 添加时间反查 —— URL 添加的种子 qB 是异步
    拉 .torrent 的，add 当场拿不到 hash，而且 qB 里显示的是 .torrent 内部的
    名字（Swallowed.Star.S07...），和 RSS 标题对不上，只能靠路径和时间定位。
    """
    h = row.get("hash")
    if h:
        t = qb.torrent(h)
        if t:
            return t

    sp = (row.get("save_path") or "").rstrip("/")
    if not sp:
        return None
    ts = int(row.get("ts") or 0)
    best = None
    for t in qb.list_info():
        th = t.get("hash") or ""
        if not th or th in claimed:
            continue
        if (t.get("save_path") or "").rstrip("/") != sp:
            continue
        added = int(t.get("added_on") or 0)
        # 允许 3 分钟误差：qB 拉 .torrent 有延迟
        if ts and abs(added - ts) > 180:
            continue
        if best is None or added > int(best.get("added_on") or 0):
            best = t
    return best


def rename_one(qb, row, paths_cfg, claimed=None):
    """处理队列里的一条。返回 (是否完成, 说明, 实际 hash)。"""
    claimed = claimed if claimed is not None else set()
    target = row.get("target") or ""
    if not target:
        return True, "没有目标文件名", row.get("hash")

    t = find_torrent_for_row(qb, row, claimed)
    if not t:
        return False, "还找不到对应任务", None
    h = t.get("hash") or ""

    fl = qb.files(h)
    if not fl:
        return False, "文件列表还没解析出来", h

    # 已经改好了就别重复动
    if any(os.path.basename(f.get("name") or "") == target for f in fl):
        return True, "已符合命名", h

    main = pick_main_video(fl)
    if not main:
        return False, "种子里没有视频文件", h

    if os.path.basename(main) == target:
        return True, "已符合命名", h

    ok, msg = qb.rename_file(h, main, target)
    if not ok:
        return False, msg, h

    # 顺带把 qB 任务列表里的标题也改掉。
    # renameFile 只动种子内部的文件，任务名始终是原始种子名，界面上看着像没改过。
    # 单文件种子（实际追番下到的就是这种）的 name 就是磁盘文件名，
    # 所以用带扩展名的 target；多文件种子的 name 是根目录名，不能拿文件名覆盖，跳过。
    if len(fl) == 1:
        ok2, msg2 = qb.rename_torrent(h, target)
        if ok2:
            return True, f"{os.path.basename(main)} → {target}（任务名同步）", h
        log(f"任务名改名失败（文件已改好，不影响刮削）: {msg2}", "WARN", "重命名")
    return True, f"{os.path.basename(main)} → {target}", h


def process_pending_renames(cfg=None, qb=None):
    """把待重命名的任务处理掉。

    种子刚加进 qB 时文件列表是空的，必须等它把元数据拉下来才改得动，
    所以每轮先扫一遍队列，能改的改，改不了的留着下轮。
    """
    cfg = cfg or load_config()
    paths_cfg = cfg.get("paths") or {}
    if not paths_cfg.get("rename", True):
        return 0

    rows = pending_renames()
    if not rows:
        return 0

    if qb is None:
        qb = QB(cfg.get("qbittorrent") or {})
        try:
            qb.connect()
        except Exception as e:
            log(f"重命名跳过：qBittorrent 连接失败: {e}", "WARN", "重命名")
            return 0

    n = 0
    claimed = set()
    for row in rows:
        try:
            done, note, got = rename_one(qb, row, paths_cfg, claimed)
        except Exception as e:
            done, note, got = False, f"异常: {e}", None
        if got:
            claimed.add(got)
        if done:
            finish_rename(row["id"], True, note, got)
            if note and "已符合" not in note:
                log(f"已重命名: {note}", "INFO", "重命名")
            n += 1
        else:
            finish_rename(row["id"], False, note, got)
    if n:
        log(f"本轮重命名完成 {n} 个", "INFO", "重命名")
    return n


def sub_download_tags(hit, sub_title, qb_conf=None):
    """订阅下载打到 qB 任务上的标签。

    单个订阅自己填了标签就优先用它；没填时默认用订阅名称，
    这样 qB 任务列表里一眼就能看出是哪部订阅下的（不再全都是同一个全局标签）。
    订阅名也为空时才退回全局标签。
    """
    custom = ((hit or {}).get("tags") or "").strip()
    if custom:
        return custom
    title = (sub_title or "").strip()
    if title:
        return title
    return (((qb_conf or {}).get("tags")) or "").strip()


def run_once(force=False):
    """执行一轮。

    去重分四层，从便宜到贵依次判断，任一层命中就跳过：
      1. guid      —— 同一条种子只推一次（历史表）
      2. 季集      —— 同一番剧同一季同一集已有成功记录（挡住单集种/合集种重复）
      3. 磁盘文件  —— 目标目录里已有该集的视频文件（不依赖数据库，兜底）
      4. qB 任务   —— qB 里已有同名任务或同内容路径（挡住记录被清空后重复推）

    force=True 只忽略第 1 层，第 2/3/4 层始终生效 —— 防重复不能被「强制」绕过。
    """
    global _last_run
    cfg = load_config()
    url = build_rss_url(cfg)
    if not url:
        log("未配置 RSS 地址，跳过", "WARN", "调度")
        return {"ok": False, "msg": "未配置 RSS 地址"}

    subs = [s for s in (cfg.get("subscriptions") or []) if s.get("enable", True)]
    if not subs:
        log("没有启用的订阅，跳过", "WARN", "调度")
        return {"ok": False, "msg": "没有启用的订阅"}

    log(f"开始抓取 RSS（pageSize={cfg.get('rss_page_size')}）...", "INFO", "RSS")
    try:
        raw = fetch_rss(url, cfg)
    except Exception as e:
        log(f"RSS 抓取失败: {e}", "ERROR", "RSS")
        return {"ok": False, "msg": f"RSS 抓取失败: {e}"}

    try:
        items = parse_items(raw)
    except Exception as e:
        log(f"RSS 解析失败: {e}", "ERROR", "RSS")
        return {"ok": False, "msg": f"RSS 解析失败: {e}"}

    log(f"抓取到 {len(items)} 条", "INFO", "RSS")

    flt = cfg.get("filter") or {}
    max_per_run = int(flt.get("max_per_run") or 5)

    qb_conf = cfg.get("qbittorrent") or {}
    qb = QB(qb_conf)
    try:
        qb.connect()
        log(f"qBittorrent 已连接 (ver {qb.version() or '?'})", "INFO", "qBittorrent")
    except Exception as e:
        log(f"qBittorrent 连接失败: {e}", "ERROR", "qBittorrent")
        return {"ok": False, "msg": f"qBittorrent 连接失败: {e}"}

    # ---- 第 3、4 层的公共数据，每轮只取一次 ----
    qb_names, qb_paths = qb.existing_names()
    log(f"qB 现有任务 {len(qb_names)} 个", "DEBUG", "qBittorrent")

    # TMDB 与路径模板：每个订阅先算一次，避免每条种子都去请求 TMDB
    sub_meta = {}
    for s in subs:
        sname = s.get("title") or ""
        info = None
        try:
            info = tmdb_for_sub(cfg, s)
        except Exception as e:
            log(f"TMDB 查询失败（{sname}）: {e}", "WARN", "TMDB")
        sub_meta[sname] = info
    if any(sub_meta.values()):
        log(f"TMDB 已命中 {len([v for v in sub_meta.values() if v])} 个订阅", "DEBUG", "TMDB")

    prev_rename = (cfg.get("paths") or {}).get("rename", True)
    if prev_rename:
        try:
            process_pending_renames(cfg, qb)
        except Exception as e:
            log(f"重命名队列处理失败: {e}", "WARN", "重命名")

    # ---- 第 2 层去重索引：一次读完，不再每条种子都开 sqlite ----
    dedupe = load_dedupe_index()

    # ---- 第 3 层本地扫描：只扫每个订阅实际会用到的番剧目录 ----
    # 之前每个订阅都会再扫一次全局 qb 默认目录（例如 /Media/Anime 整棵树），
    # 既扫了父目录又扫了每个子目录，日志也刷一大串。现在：
    #   1) 按订阅模板路径算出各自的番剧根目录，去重后只扫一次；
    #   2) 老的固定保存目录只做一次「浅扫」（仅看顶层文件），兼容旧布局；
    #   3) 整轮只输出一条汇总日志（含目录数/条数/耗时）。
    local_sets = {}
    scan_targets = []          # [(root, max_depth)]
    seen_roots = set()
    for s in subs:
        sname = s.get("title") or ""
        try:
            p = resolve_save_path(cfg, s, None, s.get("season"), None, sub_meta.get(sname))
        except Exception:
            p = ""
        if p:
            root = compute_series_root(p)
            if root and root not in seen_roots:
                seen_roots.add(root)
                scan_targets.append((root, 3))
        sp = (s.get("save_path") or "").strip()
        if sp and sp not in seen_roots:
            seen_roots.add(sp)
            scan_targets.append((sp, 3))

    legacy_root = (qb_conf.get("save_path") or "").strip()
    shallow_root = ""
    if legacy_root and legacy_root not in seen_roots:
        # 父目录已经被某个订阅根目录覆盖时不必再浅扫；否则补一次顶层扫描
        covered = any(
            r == legacy_root or r.startswith(legacy_root.rstrip("/") + "/")
            for r, _ in scan_targets
        )
        if not covered:
            shallow_root = legacy_root
            scan_targets.append((legacy_root, 0))

    if scan_targets:
        t_scan = time.time()
        all_found = set()
        for root, depth in scan_targets:
            found = scan_local_episodes(root, max_depth=depth)
            local_sets[root] = found
            all_found.update(found)
        log(f"本地扫描 {len(scan_targets)} 个目录，已有 {len(all_found)} 条集记录"
            f"（{int((time.time() - t_scan) * 1000)}ms）", "DEBUG", "本地扫描")

    pushed = 0
    skipped = 0
    dup = 0
    done_movies = set()   # 本轮已成功推送的电影订阅：单集电影只推一部，之后自动停用
    dup_detail = Counter()   # 去重跳过原因：guid / 季集 / 本地 / qB / 进度 / 起始集
    skip_detail = Counter()  # 过滤跳过原因：排除词 / 体积 / 做种 等
    for item in items:
        if pushed >= max_per_run:
            log(f"已达本轮上限 {max_per_run}，停止", "INFO", "调度")
            break

        # 找匹配的订阅
        hit = None
        for s in subs:
            if (s.get("title") or "") in done_movies:
                continue
            if match_sub(item, s):
                hit = s
                break
        if not hit:
            continue

        sub_title = hit.get("title", "")
        key, season, episode = series_key(item["title"], hit)

        # 模板/命名用的季号：订阅里配了季号就以订阅为准。
        # 原因：M-Team 的「吞噬星空 S07E254」是第 7 季按 S07 命名，但 ani-rss
        # 等工具按订阅的 season=1 归档成 Season 01 / 吞噬星空 S01E254。
        # 若这里照种子走，会在媒体库里分裂出 Season 07，Emby 会当成两部剧。
        tpl_season = hit.get("season") if hit.get("season") not in (None, "") else season

        # ---- 第 1 层：guid ----
        if not force and item["guid"] in dedupe["guids"]:
            dup += 1
            dup_detail["guid"] += 1
            continue

        # ---- 第 2 层：季集（历史表）----
        if episode is not None and key:
            ep_val = episode
            try:
                fv = float(ep_val)
                ep_val = int(fv) if fv.is_integer() else fv
            except Exception:
                pass
            if (key, ep_val) in dedupe["pairs"]:
                dup += 1
                dup_detail["季集"] += 1
                continue

        # ---- 第 3 层：磁盘已有文件 ----
        # 注意：种子标题常常不写季（如「吞噬星空.Swallowed.Star.E254」→ season=None），
        # 而磁盘文件名是 ani-rss 规范化后的「吞噬星空 S01E254」→ season=1。
        # 若用元组精确比较就会漏判，所以季统一用 season_match 做通配比较。
        cur_tmdb = sub_meta.get(sub_title)
        try:
            target_path = resolve_save_path(cfg, hit, item, tpl_season, episode, cur_tmdb)
        except Exception:
            target_path = (hit.get("save_path") or qb_conf.get("save_path") or "").strip()
        scan_roots = []
        for cand in (compute_series_root(target_path),
                     (hit.get("save_path") or "").strip(),
                     legacy_root):
            if cand and cand not in scan_roots:
                scan_roots.append(cand)
        hit_local = None
        if episode is not None and key:
            for root in scan_roots:
                hit_local = find_local_ep(local_sets.get(root, set()), key, season, episode)
                if hit_local is not None:
                    break
        if hit_local is not None:
            dup += 1
            dup_detail["本地"] += 1
            continue

        # ---- 第 4 层：qB 已有任务 ----
        tname = item["title"]
        base_guess = os.path.basename(tname)
        if tname in qb_names or base_guess in qb_paths:
            dup += 1
            dup_detail["qB"] += 1
            continue

        # ---- 追更策略：只在新集数大于进度时才下 ----
        if hit.get("only_new", True) and episode is not None:
            try:
                cur = int(hit.get("current_episode") or 0)
            except Exception:
                cur = 0
            if cur and episode <= cur:
                dup += 1
                dup_detail["进度"] += 1
                continue
            start = hit.get("start_episode")
            try:
                start = int(start) if start not in (None, "") else None
            except Exception:
                start = None
            if start and episode < start:
                dup += 1
                dup_detail["起始集"] += 1
                continue

        ok, why = pass_filter(item, flt)
        if not ok:
            skipped += 1
            skip_detail[why.split("(")[0]] += 1
            continue

        if not item["dl_url"]:
            log(f"跳过（无下载链接）: {item['title'][:60]}", "WARN", "过滤")
            continue

        # 标签：订阅自己的优先；没填默认用订阅名（qB 里一眼看出是哪部订阅）。
        tags = sub_download_tags(hit, sub_title, qb_conf)
        # 先由 mtrss 走代理把 .torrent 取回来，再上传给 qB——
        # qB 容器不能直连 M-Team 时（连接远程服务器超时）也不会丢任务。
        torrent_bytes = None
        try:
            torrent_bytes, _used_link, refreshed = fetch_torrent_auto(item["dl_url"], cfg)
            if refreshed:
                log(f"  原直链已过期，已自动用当前 RSS 的最新直链取回（{len(torrent_bytes)} 字节）", "INFO", "推送")
            else:
                log(f"  种子已取回（{len(torrent_bytes)} 字节）", "DEBUG", "推送")
        except Exception as e:
            log(f"  种子直链下载失败，改让 qBittorrent 自行拉取: {e}", "WARN", "推送")
        success, info, added_hashes = qb.add(
            item["dl_url"], item["title"],
            save_path=target_path,
            category=(hit.get("category") or qb_conf.get("category") or ""),
            tags=tags,
            torrent_bytes=torrent_bytes,
            torrent_filename=f"{item.get('guid') or 'torrent'}.torrent",
        )
        if success:
            pushed += 1
            dup_note = bool(getattr(qb, "add_duplicate", False))
            mark_downloaded(item["guid"], item["title"], sub_title, item["size"], "ok",
                            series=key, season=season, episode=episode)
            # 本轮内后续种子也要能立刻看到这条记录（同轮多条目时防止重复）
            dedupe["guids"].add(item["guid"])
            if episode is not None and key:
                dedupe["pairs"].add((key, ep_val))
            # 更新订阅进度
            if episode is not None and key:
                bump_progress(sub_title, episode)
            if dup_note:
                log(f"qB 已有相同任务，未重复推送 [{sub_title}] {item['title'][:60]}（{info}）", "INFO", "推送")
            else:
                log(f"已推送 [{sub_title}] {item['title'][:60]} ({item['size_h']}, {info})", "INFO", "推送")
            if target_path and not dup_note:
                log(f"  保存到 {target_path}", "DEBUG", "推送")
            # 推送成功后把新任务记入本轮集合，防止同轮内重复推
            qb_names.add(item["title"])

            # 记入重命名队列：等 qB 解析完元数据再改文件名。
            # 正常上传文件时 added_hashes 已经有值；URL 兜底时为空，靠轮询反查。
            # 已有任务（dup_note）不改名，避免动到用户原本手动加的任务。
            if not dup_note and (cfg.get("paths") or {}).get("rename", True):
                try:
                    newname = render_rename_name(cfg, hit, item, tpl_season, episode,
                                                 cur_tmdb, ".mkv")
                except Exception:
                    newname = ""
                if newname:
                    h0 = added_hashes[0] if added_hashes else None
                    queue_rename(h0, sub_title, item["title"], season, episode,
                                 newname, target_path)
                    if not added_hashes:
                        log("  重命名已排队，等 qB 解析完元数据再改", "DEBUG", "重命名")

            # 电影 / 剧场版只有一集：推送成功后自动停用订阅并记下完成时间，
            # 不再每轮空转；以后想重下在订阅里手动打开开关即可。
            if hit.get("is_movie"):
                done_movies.add(sub_title)
                mark_movie_completed(sub_title)
        else:
            mark_downloaded(item["guid"], item["title"], sub_title, item["size"], "fail",
                            series=key, season=season, episode=episode)
            log(f"推送失败 {info}: {item['title'][:60]}", "ERROR", "推送")

    _last_run = time.time()
    msg = (f"本轮完成：推送 {pushed} 个，去重跳过 {dup} 个"
           + (f"（{' / '.join(f'{k} {v}' for k, v in dup_detail.items())}）" if dup_detail else "")
           + f"，过滤 {skipped} 个"
           + (f"（{' / '.join(f'{k} {v}' for k, v in skip_detail.items())}）" if skip_detail else "")
           + f"，共 {len(items)} 条")
    log(msg, "INFO", "调度")
    return {"ok": True, "msg": msg, "pushed": pushed, "dup": dup, "total": len(items)}


def mark_movie_completed(sub_title):
    """电影 / 剧场版推送成功后自动停用订阅，避免每轮重复扫描。"""
    try:
        cfg = load_config()
        changed = False
        for s in (cfg.get("subscriptions") or []):
            if s.get("title") != sub_title or not s.get("is_movie"):
                continue
            s["enable"] = False
            s["completed_at"] = int(time.time())
            changed = True
        if changed:
            save_config(cfg)
            log(f"电影「{sub_title}」只有一集，已推送并自动停用订阅（需要时手动重新启用）", "INFO", "订阅")
    except Exception as e:
        log(f"自动停用电影订阅失败: {e}", "WARN", "订阅")


def bump_progress(sub_title, episode):
    """把订阅的 current_episode 推进到最新已下集数（只增不减）。"""
    try:
        cfg = load_config()
        changed = False
        for s in (cfg.get("subscriptions") or []):
            if s.get("title") != sub_title:
                continue
            try:
                cur = int(s.get("current_episode") or 0)
            except Exception:
                cur = 0
            if episode > cur:
                s["current_episode"] = episode
                changed = True
        if changed:
            save_config(cfg)
    except Exception as e:
        log(f"更新订阅进度失败: {e}", "WARN", "订阅")


def apply_finish_policy(cfg=None, qb=None):
    """按「下载完成后」设置处理 qB 里已完成的任务。

    返回 {"checked": 任务数, "paused": 本次停止的任务数}。
    - on_complete=pause：下载到 100% 后立即停止（不再做种）
    - on_complete=limit：做种时长 >= seed_time_hours 或 分享率 >= seed_ratio_limit 后停止
      （两个阈值都是 0 时不生效）
    已经处于停止 / 暂停状态的任务不会重复处理；也不会动还没下完的任务。
    """
    cfg = cfg or load_config()
    q = cfg.get("qbittorrent") or {}
    mode = str(q.get("on_complete") or "none").strip().lower()
    if mode not in ("pause", "limit"):
        return {"checked": 0, "paused": 0}

    try:
        hours = float(q.get("seed_time_hours") or 0)
    except Exception:
        hours = 0.0
    try:
        ratio_limit = float(q.get("seed_ratio_limit") or 0)
    except Exception:
        ratio_limit = 0.0
    if mode == "limit" and hours <= 0 and ratio_limit <= 0:
        return {"checked": 0, "paused": 0}

    own_qb = qb is None
    if qb is None:
        qb = QB(q)
    try:
        if own_qb:
            qb.connect()
        tasks = qb.list_info() or []
    except Exception as e:
        raise RuntimeError(str(e))

    paused = 0
    stopped_states = {"stoppedup", "pausedup", "stoppeddl", "pauseddl", "stoppedcheckingup"}
    seeding_states = {"uploading", "stalledup", "queuedup", "forcedup", "checkingup"}
    for t in tasks:
        if not isinstance(t, dict):
            continue
        try:
            progress = float(t.get("progress") or 0)
        except Exception:
            progress = 0
        state = str(t.get("state") or "").lower()
        if progress < 0.999:
            continue
        if state in stopped_states or state not in seeding_states:
            continue
        name = (t.get("name") or "").strip()
        h = (t.get("hash") or "").strip()
        if not h:
            continue

        reason = ""
        if mode == "pause":
            reason = "下载完成"
        else:
            try:
                seeding_time = int(float(t.get("seeding_time") or 0))
            except Exception:
                seeding_time = 0
            try:
                ratio = float(t.get("ratio") or 0)
            except Exception:
                ratio = 0.0
            if hours > 0 and seeding_time >= hours * 3600:
                reason = f"已做种 {seeding_time / 3600:.1f} 小时（上限 {hours:g} 小时）"
            elif ratio_limit > 0 and ratio >= ratio_limit:
                reason = f"分享率 {ratio:.2f}（上限 {ratio_limit:g}）"
        if not reason:
            continue

        ok, msg = qb.stop(h)
        if ok:
            paused += 1
            log(f"已自动停止任务（{reason}）: {name[:70]}", "INFO", "qBittorrent")
        else:
            log(f"自动停止任务失败: {name[:60]} — {msg}", "WARN", "qBittorrent")
    return {"checked": len(tasks), "paused": paused}


def finish_monitor_loop():
    """后台线程：每 5 秒做三件事。

    1) 处理待重命名队列（单集：qB 元数据解析出来就改，不用等下一轮 RSS）；
    2) 处理合集批量重命名队列（下载完成后按集数改名）；
    3) 按「下载完成后」策略自动停止 qB 任务（设置为 none 时跳过）。
    出错后 5 分钟内不重复刷警告。
    """
    last_err_log = 0.0
    last_batch_err = 0.0
    last_rename_err = 0.0
    while True:
        time.sleep(5)
        try:
            cfg = load_config()
        except Exception as e:
            now = time.time()
            if now - last_err_log > 300:
                last_err_log = now
                log(f"后台读取配置失败: {e}", "WARN", "系统")
            continue
        try:
            process_pending_renames(cfg)
            last_rename_err = 0.0
        except Exception as e:
            now = time.time()
            if now - last_rename_err > 300:
                last_rename_err = now
                log(f"重命名队列处理失败: {e}", "WARN", "重命名")
        try:
            process_batch_renames(cfg)
            last_batch_err = 0.0
        except Exception as e:
            now = time.time()
            if now - last_batch_err > 300:
                last_batch_err = now
                log(f"合集批量重命名检查失败: {e}", "WARN", "重命名")
        try:
            mode = str((cfg.get("qbittorrent") or {}).get("on_complete") or "none").lower()
            if mode not in ("pause", "limit"):
                last_err_log = 0.0
                continue
            apply_finish_policy(cfg)
            last_err_log = 0.0
        except Exception as e:
            now = time.time()
            if now - last_err_log > 300:
                last_err_log = now
                log(f"完成后处理检查失败: {e}", "WARN", "qBittorrent")


def scheduler_loop():
    while True:
        try:
            cfg = load_config()
            mins = int(cfg.get("interval_minutes") or 15)
        except Exception:
            mins = 15
        time.sleep(max(60, mins * 60))
        try:
            log("定时任务触发", "INFO", "调度")
            run_once()
        except Exception as e:
            log(f"定时任务异常: {e}", "ERROR", "调度")


# ---------------------------------------------------------------- 路由

@app.route("/")
def index():
    resp = make_response(render_template("index.html"))
    # 单页模板没有文件名指纹，禁掉浏览器缓存，部署更新后刷新即可拿到新版
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


def _serve_template_asset(filename, mimetype, max_age=86400):
    """返回 templates 目录下的静态资源（favicon 等）。找不到时 404。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates", filename)
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return jsonify({"ok": False, "msg": "not found"}), 404
    resp = make_response(data)
    resp.headers["Content-Type"] = mimetype
    resp.headers["Cache-Control"] = f"public, max-age={max_age}"
    return resp


@app.route("/favicon.ico")
def favicon_ico():
    resp = _serve_template_asset("favicon.ico", "image/x-icon")
    # 浏览器会直接请求 /favicon.ico，旧版客户端也认这个路径
    return resp


@app.route("/favicon.svg")
def favicon_svg():
    return _serve_template_asset("favicon.svg", "image/svg+xml")


def _preserve_progress(old_subs, incoming):
    """把旧配置里的追更进度合并回新订阅。

    前端保存订阅时可能漏传 current_episode（或传 0），一旦写进配置，
    「已下到第几集」就归零，第 2 层去重和「只追新集」同时失效。
    这里按订阅名从旧配置里找回，宁可保守也不要丢进度。
    """
    old_by_title = {}
    for s in (old_subs or []):
        t = (s.get("title") or "").strip()
        if t:
            old_by_title[t] = s
    for s in (incoming or []):
        t = (s.get("title") or "").strip()
        if not t:
            continue
        prev = old_by_title.get(t)
        if prev and not s.get("current_episode"):
            s["current_episode"] = prev.get("current_episode") or 0
        # tmdb_id / 自定义路径这类字段前端可能没回传，别丢
        if prev:
            for k in ("tmdb_id", "custom_path", "custom_rename_template", "is_movie",
                      "tags", "completed_at"):
                if k not in s and k in prev:
                    s[k] = prev[k]
    return incoming


def _fill_tmdb_ids(cfg, subs):
    """保存订阅时顺手把没填的 TMDB ID 补上，并校正 movie / tv 类型。

    前端会在标题失焦时自动匹配一次，这里是后端兜底：
    直接调 API 加订阅的，也能拿到 ID。
    已填 ID 但 is_movie=false 的旧订阅也顺手核对一次：如果这个 ID 在 tv 下
    404、在 movie 下能查到，就改正 is_movie，链接才不会一直指向 /tv/。
    """
    t = cfg.get("tmdb") or {}
    if not t.get("enabled", True) or not (t.get("api_key") or "").strip():
        return subs
    used_ids = {
        str(s.get("tmdb_id") or "").strip()
        for s in (subs or [])
        if str(s.get("tmdb_id") or "").strip()
    }
    for s in subs or []:
        title = (s.get("title") or "").strip()
        manual = str(s.get("tmdb_id") or "").strip()
        if manual:
            if not s.get("is_movie"):
                info = tmdb_detail(cfg, manual, "tv")
                if info and info.get("kind") == "movie":
                    s["is_movie"] = True
            continue
        if not title:
            continue
        info = tmdb_lookup(cfg, title, kind=("movie" if s.get("is_movie") else None))
        if info and info.get("id"):
            iid = str(info["id"])
            # 自动补 ID 时别把另一条订阅已经占用的 TMDB ID 再填一遍，
            # 否则会制造「同 ID 不同名」的重复订阅。
            if iid in used_ids:
                log(f"自动匹配跳过：{title} 与已有订阅同为 TMDB {iid}", "WARN", "订阅")
                continue
            s["tmdb_id"] = iid
            used_ids.add(iid)
            if info.get("kind") == "movie":
                s["is_movie"] = True
    return subs


@app.route("/api/config", methods=["GET", "POST"])
def api_config():
    if request.method == "GET":
        cfg = load_config()
        safe = json.loads(json.dumps(cfg))
        return jsonify(safe)

    new_cfg = request.get_json(force=True, silent=True) or {}
    cfg = load_config()
    # 整份配置保存（设置页）也拦重复订阅，避免同标题/同 TMDB ID 写入两条
    if isinstance(new_cfg.get("subscriptions"), list):
        dup = _find_dup_sub(new_cfg.get("subscriptions") or [])
        if dup:
            a, b, why, val = dup
            log(f"拒绝重复订阅（/api/config）：第 {a+1} 与第 {b+1} 条「{val}」（{why}）", "WARN", "订阅")
            return jsonify({
                "ok": False,
                "error": f"订阅重复：第 {a+1} 条和第 {b+1} 条「{val}」{why}，同一部作品只能保留一条。",
                "dup": [a, b],
            }), 400
    for k, v in new_cfg.items():
        if k == "subscriptions":
            cur = cfg.get("subscriptions") or []
            if not v and cur and not new_cfg.get("allow_clear"):
                log("拒绝清空订阅（/api/config）：已有 %d 条" % len(cur), "WARN", "Web")
                return jsonify({
                    "ok": False,
                    "error": "收到空订阅列表，已拒绝覆盖。确需清空请带 allow_clear=true。",
                }), 400
            cfg[k] = _fill_tmdb_ids(cfg, _preserve_progress(cur, v))
        elif isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    # 代理已分层：RSS 用顶层 proxy，TMDB / 海报用 tmdb.proxy（可单独留空回退全局），
    # 两个字段都按提交值保存，不再清理 tmdb.proxy
    save_config(cfg)
    log("配置已保存", "INFO", "配置")
    return jsonify({"ok": True})


@app.route("/api/subscriptions", methods=["POST"])
def api_subs():
    data = request.get_json(force=True, silent=True) or {}
    cfg = load_config()
    incoming = data.get("subscriptions") or []
    current = cfg.get("subscriptions") or []
    # 前端要是没加载出列表就点了保存，这里收到的是空数组，
    # 直接落盘等于把订阅全删了。显式 allow_clear 才允许清空。
    if not incoming and current and not data.get("allow_clear"):
        log("拒绝清空订阅：收到空列表但已有 %d 条，需 allow_clear=true" % len(current), "WARN", "Web")
        return jsonify({
            "ok": False,
            "error": "收到空订阅列表，已拒绝覆盖。确需清空请带 allow_clear=true。",
            "count": len(current),
        }), 400
    dup = _find_dup_sub(incoming)
    if dup:
        a, b, why, val = dup
        log(f"拒绝重复订阅：第 {a+1} 与第 {b+1} 条「{val}」（{why}）", "WARN", "订阅")
        return jsonify({
            "ok": False,
            "error": f"订阅重复：第 {a+1} 条和第 {b+1} 条「{val}」{why}，同一部作品只能保留一条。",
            "dup": [a, b],
        }), 400
    cfg["subscriptions"] = _fill_tmdb_ids(cfg, _preserve_progress(current, incoming))
    save_config(cfg)
    log(f"订阅已保存（共 {len(cfg['subscriptions'])} 个）", "INFO", "订阅")
    return jsonify({"ok": True, "count": len(cfg["subscriptions"])})


@app.route("/api/run", methods=["POST"])
def api_run():
    force = bool((request.get_json(force=True, silent=True) or {}).get("force"))
    log("手动触发执行" + ("（强制）" if force else ""), "INFO", "调度")
    threading.Thread(target=run_once, kwargs={"force": force}, daemon=True, name="run").start()
    return jsonify({"ok": True, "msg": "已开始执行"})


@app.route("/api/tmdb/search")
def api_tmdb_search():
    """按名字搜 TMDB，给前端「选 TMDB ID」用。"""
    cfg = load_config()
    q = (request.args.get("q") or "").strip()
    kind = (request.args.get("kind") or "tv").strip()
    if not q:
        return jsonify({"ok": False, "msg": "缺少查询词"})
    try:
        res = tmdb_search(cfg, q, kind=kind)
        if not res and kind == "tv":
            res = tmdb_search(cfg, q, kind="movie")
        return jsonify({"ok": True, "results": res})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})


@app.route("/api/tmdb/autofill", methods=["POST"])
def api_tmdb_autofill():
    """按订阅名批量去 TMDB 找 ID。

    只返回建议，不写配置——写不写由前端决定，用户看到不对还能改。
    """
    data = request.get_json(force=True, silent=True) or {}
    cfg = load_config()
    titles = data.get("titles")
    if not titles:
        titles = [s.get("title") for s in (cfg.get("subscriptions") or [])
                  if not (s.get("tmdb_id") or "").strip()]
    kinds = data.get("kinds") if isinstance(data.get("kinds"), dict) else {}
    out = {}
    for t in titles:
        t = (t or "").strip()
        if not t or t in out:
            continue
        k = str(kinds.get(t) or "").strip().lower()
        try:
            # 前端判断是剧场版/电影时传 kind=movie，直接查电影；
            # 否则不限定，仍按「先剧集、搜不到再电影」自动探测。
            out[t] = tmdb_best(cfg, t, kind=(k if k in ("movie", "tv") else None))
        except Exception as e:
            log(f"TMDB 自动匹配失败（{t}）: {e}", "WARN", "TMDB")
            out[t] = None
    return jsonify({"ok": True, "map": out})


@app.route("/api/tpl/preview", methods=["POST"])
def api_tpl_preview():
    """用示例数据渲染模板，让用户先看到结果再保存。

    示例标题统一用「番剧名」，不展示具体番剧名与真实 TMDB ID。
    """
    data = request.get_json(force=True, silent=True) or {}
    tpl = (data.get("template") or "").strip()
    kind = data.get("kind") or "path"   # path | movie | rename | movie_rename
    demo_title = data.get("title") or "番剧名"
    movie_tpl = kind == "movie_rename"
    ctx = build_template_ctx(
        {"title": demo_title, "is_movie": movie_tpl},
        {"title": data.get("item_title") or (
            "[SubGroup] 番剧名 2024 1080p WEB-DL" if movie_tpl
            else "[SubGroup] 番剧名 S01E01 1080p WEB-DL")},
        None if movie_tpl else (data.get("season") if data.get("season") is not None else 1),
        None if movie_tpl else (data.get("episode") if data.get("episode") is not None else 1),
        {"id": data.get("tmdbid") or 12345, "name": demo_title,
         "original_name": "Sample Title", "first_air_date": "2024-01-01"},
    )
    out = render_tpl(tpl, ctx)
    if kind in ("rename", "movie_rename"):
        # 只清洗路径分隔符等非法字符
        out = re.sub(r'[\\/:?"<>|]', " ", out)
    return jsonify({"ok": True, "result": out, "ctx": ctx})


@app.route("/api/rss/test", methods=["POST"])
def api_rss_test():
    """测试 RSS 链接是否可用（不保存配置、不产生下载）。"""
    data = request.get_json(force=True, silent=True) or {}
    cfg = load_config()
    url = (data.get("url") or build_rss_url(cfg) or "").strip()
    if not url:
        return jsonify({"ok": False, "msg": "请先填写 RSS 链接"})
    try:
        items = parse_items(fetch_rss(url, cfg))
    except Exception as e:
        log(f"RSS 测试失败: {e}", "WARN", "RSS")
        return jsonify({"ok": False, "msg": str(e)})
    latest = items[0]["title"] if items else ""
    return jsonify({"ok": True, "total": len(items), "latest": latest})


# ---------------------------------------------------------------- 手动 PT 链接（电影 / 合集）

def _bdecode(data, i=0):
    """最小 bencode 解码器，只用来从 .torrent 里取 info.name / 大小。"""
    c = data[i:i + 1]
    if c == b"i":
        j = data.index(b"e", i)
        return int(data[i + 1:j]), j + 1
    if c == b"l":
        i += 1
        out = []
        while data[i:i + 1] != b"e":
            v, i = _bdecode(data, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        i += 1
        out = {}
        while data[i:i + 1] != b"e":
            k, i = _bdecode(data, i)
            v, i = _bdecode(data, i)
            out[k] = v
        return out, i + 1
    if c.isdigit():
        j = data.index(b":", i)
        n = int(data[i:j])
        start = j + 1
        return data[start:start + n], start + n
    raise ValueError("不是有效的 bencode 数据")


def torrent_info_hash(body):
    """算 .torrent 的 v1 infohash（info 字典原字节的 SHA1），失败返回 ''。

    用来在提交给 qBittorrent 之前判断是否已存在同一任务：私有种子重复添加
    会让 qB 合并 tracker 失败并把已有任务停掉，所以要先比对。
    """
    if not body or not body.startswith(b"d"):
        return ""
    n = len(body)

    def skip(i):
        c = body[i:i + 1]
        if c == b"i":
            return body.index(b"e", i) + 1
        if c in (b"l", b"d"):
            is_dict = (c == b"d")
            i += 1
            while i < n and body[i:i + 1] != b"e":
                if is_dict:
                    i = skip(i)   # key
                i = skip(i)       # value
            return i + 1
        if c.isdigit():
            j = body.index(b":", i)
            return j + 1 + int(body[i:j])
        raise ValueError("bad bencode")

    try:
        i = 1
        while i < n and body[i:i + 1] != b"e":
            k_start = i
            k_end = skip(i)
            key = body[k_start:k_end]
            v_start = k_end
            v_end = skip(v_start)
            if key == b"4:info":
                return hashlib.sha1(body[v_start:v_end]).hexdigest()
            i = v_end
    except Exception:
        return ""
    return ""


_VIDEO_EXTS = (".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".webm", ".mov", ".wmv", ".flv", ".rmvb")


def parse_torrent_meta(body):
    """从 .torrent 字节里读种子名、总大小、视频数量与建议类型（失败返回空）。"""
    out = {
        "name": "", "size": 0, "ext": ".mkv",
        "file_count": 0, "video_count": 0,
        "is_collection": False, "suggest_kind": "movie",
    }
    if not body:
        return out
    try:
        obj, _ = _bdecode(body)
    except Exception:
        return out
    if not isinstance(obj, dict):
        return out
    info = obj.get(b"info") or {}
    if not isinstance(info, dict):
        return out
    raw_name = info.get(b"name.utf-8") or info.get(b"name") or b""
    if isinstance(raw_name, bytes):
        try:
            out["name"] = raw_name.decode("utf-8").strip()
        except Exception:
            out["name"] = raw_name.decode("utf-8", "replace").strip()

    def _dec(seg):
        if isinstance(seg, bytes):
            try:
                return seg.decode("utf-8")
            except Exception:
                return seg.decode("utf-8", "replace")
        return str(seg)

    video_paths = []
    try:
        if info.get(b"length") is not None:
            out["file_count"] = 1
            out["size"] = int(info.get(b"length") or 0)
            if out["name"].lower().endswith(_VIDEO_EXTS):
                video_paths.append(out["name"])
        else:
            files = [f for f in (info.get(b"files") or []) if isinstance(f, dict)]
            out["file_count"] = len(files)
            total = 0
            for f in files:
                total += int(f.get(b"length") or 0)
                parts = f.get(b"path.utf-8") or f.get(b"path") or []
                rel = "/".join(_dec(x) for x in parts)
                if rel.lower().endswith(_VIDEO_EXTS):
                    video_paths.append(rel)
            out["size"] = total
    except Exception:
        pass

    out["video_count"] = len(video_paths)
    if video_paths:
        m_ext = re.search(r"(\.[A-Za-z0-9]{2,5})$", video_paths[0])
        if m_ext and m_ext.group(1).lower() in _VIDEO_EXTS:
            out["ext"] = m_ext.group(1).lower()
    elif out["name"]:
        m_ext = re.search(r"\.(mkv|mp4|avi|ts|m2ts|webm|mov)$", out["name"], re.I)
        if m_ext:
            out["ext"] = "." + m_ext.group(1).lower()

    # 判断「合集」还是「电影」：多个视频文件、或文件名带季/集/合集特征。
    # 单集电影种子通常只有一个视频文件；合集/年番通常有整季多集或多个视频。
    ep_like = 0
    for v in video_paths[:2000]:
        if re.search(
            r"(?:S\d{1,2}E\d{1,3}|第\s*\d+\s*[集话話]|EP?\s*\d{1,3}\b|"
            r"[\s._\-]\d{2,3}\b|\[\d{2,3}\]\s*$)",
            "/".join(v.split("/")[-1:]),
            re.I,
        ):
            ep_like += 1
    name_hint = bool(re.search(
        r"(?:S\d{1,2}(?:E\d{1,3})?\b|Season\s*\d+|第[一二三四五六七八九十0-9]+[季集话話]|"
        r"全集|合集|年番|Complete|完结)",
        out["name"], re.I,
    ))
    is_collection = (
        ep_like >= 2
        or out["video_count"] >= 3
        or (out["video_count"] >= 2 and name_hint)
    )
    out["is_collection"] = is_collection
    out["suggest_kind"] = "collection" if is_collection else "movie"
    return out


_MANUAL_TECH_RE = re.compile(
    r"(?i)(?:^|[\s._\-\[\(])(?:"
    r"(?:19|20)\d{2}|S\d{1,2}(?:E\d{1,3})?|Season\s*\d+|"
    r"2160p|1080p|720p|480p|4K|WEB[- .]?DL|WEBRip|BluRay|BDRip|DVDRip|"
    r"HDRip|HDTV|REMUX|x264|x265|H\.?264|H\.?265|HEVC|AVC|10bit|8bit|60fps|"
    r"AAC|DTS|AC3|FLAC|TrueHD|Atmos|NF|AMZN|DSNP|HMAX|"
    r"第[一二三四五六七八九十0-9]+[季集话話]"
    r")(?=[\s._\-\]\)]|$)"
)


def manual_title_candidates(torrent_name):
    """从种子名里提取干净的片名候选（用于 TMDB 搜索 / 自动填名称）。

    返回按可信度排序的候选列表，例如：
      「斗破苍穹 Fights Break Sphere S05 AiLMWed」→ ['斗破苍穹', '斗破苍穹 Fights Break Sphere']
      「[Group] 吞噬星空 S01E01 1080p」→ ['吞噬星空']
      「Dune Part Two 2024 2160p」→ ['Dune Part Two']
    """
    t = (torrent_name or "").strip()
    if not t:
        return ["未命名"]
    out = []

    def add(x):
        x = re.sub(r"\s+", " ", (x or "")).strip(" -_·:：")
        if x and x not in out and len(x) <= 120:
            out.append(x)

    # 1) 去掉括号组名、扩展名，按技术词 / 年份 / 季集截断
    s = re.sub(r"\[[^\]]*\]|【[^】]*】", " ", t)
    s = re.sub(r"\.(?:mkv|mp4|avi|ts|m2ts|webm|torrent|mov)$", "", s, flags=re.I)
    s = s.replace("_", " ").replace(".", " ")
    s = re.sub(r"\s+", " ", s).strip(" -_·")
    m = _MANUAL_TECH_RE.search(s)
    if m:
        s = s[:m.start()].strip(" -_·")
    # 2) 开头连续的中文词（「斗破苍穹 Fights Break Sphere」只取「斗破苍穹」）
    lead = []
    for tk in s.split(" "):
        if re.search(r"[\u4e00-\u9fff]", tk):
            lead.append(tk)
        else:
            break
    if lead:
        add(" ".join(lead))
    # 3) 方括号里的中文别名（M-Team 标题常把中文名放在末尾的 [] / 【】里）
    if not out:
        for seg in _iter_bracket_segments(t):
            if not re.search(r"[\u4e00-\u9fff]", seg):
                continue
            cand = _pick_suggest_alias(seg)
            if cand:
                add(cand)
                break
    # 4) 完整清理后的英文 / 混合主标题
    add(s)
    if out:
        add(_strip_suffix(out[-1]))
    return out[:4] or [t]


def guess_manual_title(torrent_name, custom=""):
    """给手动添加的链接猜一个干净的片名（用于 TMDB 查询 / 目录名）。"""
    if (custom or "").strip():
        return custom.strip()
    t = (torrent_name or "").strip()
    if not t:
        return "未命名"
    guess = suggest_sub_title(t)
    if guess and re.search(r"[\u4e00-\u9fff]", guess):
        return guess
    # 英文 / 无中文别名：去掉方括号组名、扩展名、点下划线，再截到年份/分辨率前
    s = re.sub(r"\[[^\]]*\]", " ", t)
    s = re.sub(r"\.(mkv|mp4|avi|ts|m2ts|webm|torrent)$", "", s, flags=re.I)
    s = s.replace("_", " ").replace(".", " ")
    s = re.sub(r"\s+", " ", s).strip(" -_·")
    m = re.search(
        r"\b(?:19|20)\d{2}\b|\b(?:2160p|1080p|720p|480p|4K|WEB[- ]?DL|BluRay|BDRip|DVDRip)\b",
        s, re.I,
    )
    if m and s[:m.start()].strip():
        s = s[:m.start()].strip(" -_·")
    return s or guess or t


def _manual_path(cfg, sub_like, item_like, tmdb_info, save_path_input):
    """手动链接的保存路径：填了就用（支持模板），留空按电影 / 合集默认规则。"""
    if save_path_input:
        if "${" in save_path_input:
            ctx = build_template_ctx(sub_like, item_like, None, None, tmdb_info or {})
            return render_tpl(save_path_input, ctx)
        return save_path_input.rstrip("/")
    if sub_like.get("is_movie"):
        p = resolve_save_path(cfg, sub_like, item_like, None, None, tmdb_info or {})
        if p:
            return p
    return ((cfg.get("qbittorrent") or {}).get("save_path") or "/Media/Anime").strip().rstrip("/")


# ---------------------------------------------------------------- 手动添加：解析与确认

# 「先解析、确认后再下载」：解析时取回的 .torrent 字节暂存在内存里，
# 用户确认名称 / TMDB 后凭 token 直接上传给 qB，不用再求一次 PT 站
# （M-Team 直链只有几分钟有效，二次请求很容易刚好过期）。
_MANUAL_CACHE = {}
_MANUAL_CACHE_TTL = 1800
_MANUAL_CACHE_MAX = 60
_manual_cache_lock = threading.Lock()


def _manual_cache_put(body, name, link, used_link, ih):
    token = hashlib.md5(
        ((ih or "") + str(time.time()) + os.urandom(6).hex()).encode("utf-8")
    ).hexdigest()
    now = time.time()
    with _manual_cache_lock:
        expired = [k for k, v in _MANUAL_CACHE.items() if now - v.get("ts", 0) > _MANUAL_CACHE_TTL]
        for k in expired:
            _MANUAL_CACHE.pop(k, None)
        while len(_MANUAL_CACHE) >= _MANUAL_CACHE_MAX:
            oldest = min(_MANUAL_CACHE.items(), key=lambda kv: kv[1].get("ts", 0))[0]
            _MANUAL_CACHE.pop(oldest, None)
        _MANUAL_CACHE[token] = {
            "body": body, "name": name, "link": link,
            "used_link": used_link, "ih": ih, "ts": now,
        }
    return token


def _manual_cache_get(token):
    token = (token or "").strip()
    if not token:
        return None
    with _manual_cache_lock:
        v = _MANUAL_CACHE.get(token)
        if not v:
            return None
        if time.time() - v.get("ts", 0) > _MANUAL_CACHE_TTL:
            _MANUAL_CACHE.pop(token, None)
            return None
        return dict(v)


def _manual_collect_links(raw):
    if isinstance(raw, list):
        links = [str(x).strip() for x in raw if str(x).strip()]
    else:
        links = [x.strip() for x in re.split(r"[\r\n]+", str(raw or "")) if x.strip()]
    seen = set()
    return [x for x in links if not (x in seen or seen.add(x))]


def _manual_link_error(link):
    """校验粘贴的是种子直链而不是详情页；没问题返回空串。"""
    if not re.match(r"^https?://", link or "", re.I):
        return "链接需以 http:// 或 https:// 开头"
    if re.search(r"/details\.php", link, re.I) or re.search(r"m-team\.cc/t/", link, re.I):
        return "这是详情页地址，请粘贴「下载种子」按钮的直链（通常包含 download.php 或 /api/rss/dlv2）"
    return ""


def _manual_task_brief(t):
    """qB 已有任务的摘要，解析确认页用来提示「已存在、不会重复添加」。"""
    state = str(t.get("state") or "")
    try:
        prog = round(float(t.get("progress") or 0) * 100, 1)
    except Exception:
        prog = 0
    return {
        "hash": (t.get("hash") or "").strip(),
        "name": t.get("name") or "",
        "progress": prog,
        "state": state,
        "state_zh": _QB_STATE_ZH.get(state, state or "未知状态"),
        "save_path": (t.get("save_path") or "").strip(),
        "size": int(t.get("size") or 0),
    }


def _find_qb_task(tasks, ih="", name=""):
    if ih:
        for t in tasks or []:
            if (t.get("hash") or "").strip().lower() == ih.lower():
                return t
    nm = (name or "").strip()
    if nm:
        for t in tasks or []:
            if (t.get("name") or "").strip() == nm:
                return t
    return None


def _manual_tmdb_configured(cfg):
    t = cfg.get("tmdb") or {}
    return bool(t.get("enabled", True)) and bool((t.get("api_key") or "").strip())


def _manual_tmdb_lookup(cfg, title_candidates, kind):
    """按候选片名去 TMDB 找最合适的一部；kind 为 tv（合集）或 movie（电影）。"""
    if not _manual_tmdb_configured(cfg):
        return None
    seen = set()
    for q in title_candidates or []:
        q = (q or "").strip()
        if not q or q in seen:
            continue
        seen.add(q)
        try:
            info = tmdb_lookup(cfg, q, kind=kind)
        except Exception as e:
            log(f"手动添加匹配 TMDB 失败（{q}）: {e}", "WARN", "TMDB")
            info = None
        if info:
            return info
    return None


@app.route("/api/manual/match", methods=["POST"])
def api_manual_match():
    """按用户在确认页填的名称重新匹配 TMDB（返回最佳结果与候选列表）。"""
    data = request.get_json(force=True, silent=True) or {}
    cfg = load_config()
    title = str(data.get("title") or "").strip()
    kind = str(data.get("kind") or "tv").strip().lower()
    if kind not in ("movie", "tv"):
        kind = "tv"
    if not title:
        return jsonify({"ok": False, "msg": "请先填写名称"})
    if not _manual_tmdb_configured(cfg):
        return jsonify({"ok": False, "msg": "未配置 TMDB API Key，可手动填写 TMDB ID"})
    cands = manual_title_candidates(title)
    if title not in cands:
        cands.insert(0, title)
    queries = []
    for c in cands[:3]:
        if c and c not in queries:
            queries.append(c)
        alt = _strip_suffix(c)
        if alt and alt not in queries:
            queries.append(alt)
    results = []
    seen_ids = set()
    best = None
    for q in queries:
        try:
            res = tmdb_search(cfg, q, kind=kind)
        except Exception as e:
            return jsonify({"ok": False, "msg": f"TMDB 查询失败：{e}"})
        if not res:
            continue
        if best is None:
            best = _pick_best(res, q)
        for x in res:
            if x.get("id") in seen_ids:
                continue
            seen_ids.add(x.get("id"))
            results.append(x)
        if len(results) >= 8:
            break
    msg = "" if best else "TMDB 上没找到匹配，可换关键词或手动填写 TMDB ID"
    return jsonify({"ok": True, "best": best, "results": results[:8], "msg": msg})


@app.route("/api/manual/parse", methods=["POST"])
def api_manual_parse():
    """第一步：解析 PT 直链，但不下载。

    取回 .torrent → 读种子名/大小/文件数 → 识别电影还是合集 →
    自动填名称、匹配 TMDB，并检查 qB 里是否已有同一任务。
    前端确认无误后再调 /api/manual/add 真正推送给 qB。
    """
    data = request.get_json(force=True, silent=True) or {}
    links = _manual_collect_links(data.get("links"))
    if not links:
        return jsonify({"ok": False, "msg": "请粘贴至少一个 PT 下载链接"})
    if len(links) > 10:
        return jsonify({"ok": False, "msg": "一次最多添加 10 个链接，请分批添加"})

    cfg = load_config()
    qb_conf = cfg.get("qbittorrent") or {}
    qb = QB(qb_conf)
    qb_ok, qb_err = True, ""
    try:
        qb.connect()
    except Exception as e:
        qb_ok, qb_err = False, str(e)
    tasks = qb.list_info() if qb_ok else []
    tmdb_on = _manual_tmdb_configured(cfg)

    results = []
    ok_count = 0
    rss_cache = {}
    for link in links:
        r = {"ok": False, "link": link, "msg": ""}
        err = _manual_link_error(link)
        if err:
            r["msg"] = err
            results.append(r)
            continue
        try:
            body, used_link, refreshed = fetch_torrent_auto(link, cfg, rss_cache)
        except Exception as e:
            r["msg"] = f"解析失败：{e}"
            results.append(r)
            continue
        meta = parse_torrent_meta(body)
        tname = meta.get("name") or ""
        ih = torrent_info_hash(body)
        token = _manual_cache_put(body, tname, link, used_link, ih)
        kind = "collection" if meta.get("is_collection") else "movie"
        tk = "tv" if kind == "collection" else "movie"
        cands = manual_title_candidates(tname)
        guess_title = cands[0] if cands else "未命名"
        tmdb_info = _manual_tmdb_lookup(cfg, cands[:3], tk) if tmdb_on else None
        title = (tmdb_info or {}).get("name") or guess_title
        existing = None
        if qb_ok:
            t = _find_qb_task(tasks, ih, tname)
            if t:
                existing = _manual_task_brief(t)
        r.update({
            "ok": True,
            "token": token,
            "refreshed": refreshed,
            "torrent_name": tname,
            "name": tname,
            "size": meta.get("size") or 0,
            "file_count": meta.get("file_count") or 0,
            "video_count": meta.get("video_count") or 0,
            "ext": meta.get("ext") or ".mkv",
            "kind": kind,
            "title": title,
            "guess_title": guess_title,
            "candidates": cands[:4],
            "tmdb_id": str((tmdb_info or {}).get("id") or ""),
            "tmdb": tmdb_info,
            "existed": existing is not None,
            "existing": existing,
        })
        if tmdb_info:
            r["msg"] = "已匹配 TMDB"
        elif tmdb_on:
            r["msg"] = "未匹配到 TMDB，可手动填写 ID 或点「匹配」重试"
        else:
            r["msg"] = "未启用 TMDB，已使用解析出的名称"
        ok_count += 1
        results.append(r)

    failed = len(results) - ok_count
    if ok_count:
        msg = f"解析成功 {ok_count} 个种子" + (f"，{failed} 个失败" if failed else "")
    else:
        msg = "全部解析失败"
    return jsonify({
        "ok": ok_count > 0,
        "success": ok_count,
        "failed": failed,
        "results": results,
        "msg": msg,
        "qb_ok": qb_ok,
        "qb_error": qb_err,
    })


@app.route("/api/manual/add", methods=["POST"])
def api_manual_add():
    """手动用 PT 链接添加电影 / 合集下载（确认后才会调用）。

    支持两种入参：
    - items: 解析确认页提交的 [{link, token, kind, title, tmdb_id}]，
      每项可单独改名 / 改类型 / 填 TMDB ID；token 命中解析缓存时直接用
      暂存的 .torrent 字节，避免 M-Team 直链过期后二次取种失败。
    - links: 旧版直接粘贴链接（保持兼容），共用顶层 kind/title/tmdb_id。
    流程和订阅一致：mtrss 走代理取回 .torrent 字节 → 上传给 qB，避免 qB 容器无法直连 PT 站。
    """
    data = request.get_json(force=True, silent=True) or {}
    kind_default = str(data.get("kind") or "movie").strip().lower()
    if kind_default not in ("movie", "collection"):
        kind_default = "movie"
    title_default = str(data.get("title") or "").strip()
    tmdb_default = str(data.get("tmdb_id") or "").strip()
    save_path_input = str(data.get("save_path") or "").strip()
    tags_override = str(data.get("tags") or "").strip()
    auto_rename_default = bool(data.get("auto_rename", True))

    raw_items = data.get("items")
    if isinstance(raw_items, list) and raw_items:
        if len(raw_items) > 10:
            return jsonify({"ok": False, "msg": "一次最多添加 10 个链接，请分批添加"})
        work = []
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            link = str(it.get("link") or "").strip()
            if not link:
                continue
            k = str(it.get("kind") or "").strip().lower()
            if k not in ("movie", "collection"):
                k = "movie"
            ar = it.get("auto_rename")
            work.append({
                "link": link,
                "token": str(it.get("token") or "").strip(),
                "kind": k,
                "title": str(it.get("title") or "").strip(),
                "tmdb_id": str(it.get("tmdb_id") or "").strip(),
                "auto_rename": auto_rename_default if ar is None else bool(ar),
            })
        if not work:
            return jsonify({"ok": False, "msg": "请先解析链接并确认要下载的种子"})
    else:
        links = _manual_collect_links(data.get("links"))
        if not links:
            return jsonify({"ok": False, "msg": "请粘贴至少一个 PT 下载链接"})
        if len(links) > 10:
            return jsonify({"ok": False, "msg": "一次最多添加 10 个链接，请分批添加"})
        work = [{
            "link": l, "token": "", "kind": kind_default,
            "title": title_default, "tmdb_id": tmdb_default,
            "auto_rename": auto_rename_default,
        } for l in links]
    # 去重保持顺序
    seen_links = set()
    work = [w for w in work if not (w["link"] in seen_links or seen_links.add(w["link"]))]

    cfg = load_config()
    qb_conf = cfg.get("qbittorrent") or {}
    qb = QB(qb_conf)
    try:
        qb.connect()
    except Exception as e:
        return jsonify({"ok": False, "msg": f"qBittorrent 连接失败: {e}"})

    tmdb_on = bool((cfg.get("tmdb") or {}).get("enabled", True)) and bool(
        ((cfg.get("tmdb") or {}).get("api_key") or "").strip()
    )
    results = []
    ok_count = 0
    dup_count = 0
    rss_cache = {}   # 多条链接共享同一次 RSS 刷新（只在直链过期时才真正抓 RSS）
    for w in work:
        link = w["link"]
        kind = w["kind"]
        title_override = w["title"]
        tmdb_override = w["tmdb_id"]
        auto_rename = w["auto_rename"]
        r = {"ok": False, "link": link, "msg": "", "kind": kind}
        err = _manual_link_error(link)
        if err:
            r["msg"] = err
            results.append(r)
            continue

        cached = _manual_cache_get(w["token"])
        if cached:
            body = cached.get("body") or b""
            used_link = cached.get("used_link") or link
            refreshed = False
            cached_name = cached.get("name") or ""
        else:
            cached_name = ""
            try:
                body, used_link, refreshed = fetch_torrent_auto(link, cfg, rss_cache)
            except Exception as e:
                r["msg"] = ("解析结果已过期，请返回上一步重新解析：" if w.get("token") else "取回种子失败：") + str(e)
                results.append(r)
                continue
        meta = parse_torrent_meta(body)
        tname = meta["name"] or cached_name or title_override or f"manual-{int(time.time())}"
        tmdb_info = None
        if kind == "movie":
            if tmdb_override.isdigit():
                try:
                    tmdb_info = tmdb_detail(cfg, tmdb_override, "movie")
                except Exception:
                    tmdb_info = None
            if tmdb_info is None and tmdb_on:
                q_title = guess_manual_title(tname, title_override)
                try:
                    tmdb_info = tmdb_lookup(cfg, q_title, kind="movie")
                except Exception as e:
                    log(f"手动电影匹配 TMDB 失败（{q_title}）: {e}", "WARN", "TMDB")
            title = title_override or (tmdb_info or {}).get("name") or guess_manual_title(tname)
            sub_like = {"title": title, "is_movie": True}
            sub_label = "手动电影"
        else:
            if tmdb_override.isdigit():
                try:
                    tmdb_info = tmdb_detail(cfg, tmdb_override, "tv")
                except Exception:
                    tmdb_info = None
            if tmdb_info is None and tmdb_on:
                q_title = guess_manual_title(tname, title_override)
                try:
                    tmdb_info = tmdb_lookup(cfg, q_title, kind="tv")
                except Exception as e:
                    log(f"手动合集匹配 TMDB 失败（{q_title}）: {e}", "WARN", "TMDB")
            title = title_override or (tmdb_info or {}).get("name") or guess_manual_title(tname)
            sub_like = {"title": title, "is_movie": False}
            sub_label = "手动合集"

        target_path = _manual_path(cfg, sub_like, {"title": tname},
                                   tmdb_info or {}, save_path_input)
        tags = tags_override or (qb_conf.get("tags") or "").strip()
        category = (qb_conf.get("category") or "").strip()
        try:
            ok, msg, hashes = qb.add(
                used_link, tname,
                save_path=target_path,
                category=category,
                tags=tags,
                torrent_bytes=body,
                torrent_filename=f"manual-{hashlib.md5(used_link.encode('utf-8')).hexdigest()[:10]}.torrent",
            )
        except Exception as e:
            ok, msg, hashes = False, str(e), []
        if not ok:
            r["msg"] = msg or "qBittorrent 添加失败"
            log(f"{sub_label}添加失败 [{title}] {msg}", "ERROR", "推送")
            results.append(r)
            continue

        existed = bool(getattr(qb, "add_duplicate", False))
        resumed = bool(getattr(qb, "add_resumed", False))
        existing = getattr(qb, "add_existing", None) or {}

        h0 = hashes[0] if hashes else ""
        guid = "manual:" + (h0 or hashlib.md5(link.encode("utf-8")).hexdigest())
        # 已存在的任务不再重复记一条历史，避免下载页出现重复记录
        if not existed:
            try:
                mark_downloaded(guid, tname, f"{sub_label}：{title}", meta.get("size") or 0, "ok")
            except Exception:
                pass

        renamed = ""
        batch_rename = False
        # 已存在的任务不再重复排队重命名，避免动到用户已有任务或重复入队
        if not existed:
            if kind == "movie" and (cfg.get("paths") or {}).get("rename", True):
                try:
                    newname = render_rename_name(cfg, sub_like, {"title": tname}, None, None,
                                                 tmdb_info or {}, meta.get("ext") or ".mkv")
                except Exception:
                    newname = ""
                if newname:
                    try:
                        queue_rename(h0 or None, sub_label, tname, None, None, newname, target_path)
                        renamed = newname
                    except Exception:
                        pass
            elif kind == "collection" and auto_rename:
                try:
                    queue_batch_rename(
                        h0 or None, tname, sub_label, title,
                        str((tmdb_info or {}).get("id") or ""),
                        (tmdb_info or {}).get("first_air_date") or "",
                        target_path,
                    )
                    batch_rename = True
                except Exception:
                    batch_rename = False

        ok_count += 1
        if existed:
            dup_count += 1
        r.update({
            "ok": True,
            "msg": msg or "已添加",
            "name": tname,
            "title": title,
            "save_path": (existing.get("save_path") or target_path) if existed else target_path,
            "hash": h0,
            "tmdb_id": str((tmdb_info or {}).get("id") or ""),
            "renamed": renamed,
            "batch_rename": batch_rename,
            "refreshed": refreshed,
            "existed": existed,
            "resumed": resumed,
            "kind": kind,
        })
        if refreshed:
            log(f"原直链已过期，已自动用当前 RSS 的最新直链刷新后添加（tid {dlv2_tid(link)}）", "INFO", "手动")
        if existed:
            log(f"{sub_label}已在 qBittorrent 中，未重复添加 [{title}]：{msg}", "INFO", "推送")
        else:
            log(f"{sub_label}已推送 [{title}] {tname[:60]} → {target_path}", "INFO", "推送")
        results.append(r)

    failed = len(results) - ok_count
    if ok_count:
        if dup_count == ok_count:
            summary = ("种子已在 qBittorrent 中，已自动恢复暂停的任务" if any(
                x.get("resumed") for x in results if x.get("existed")
            ) else "种子已在 qBittorrent 中，未重复添加")
        elif dup_count:
            summary = f"已添加 {ok_count - dup_count} 个任务，{dup_count} 个已存在未重复添加"
        else:
            summary = f"已添加 {ok_count} 个任务"
        if failed:
            summary += f"，{failed} 个失败"
    else:
        summary = "全部添加失败"
    return jsonify({
        "ok": ok_count > 0,
        "success": ok_count,
        "failed": failed,
        "duplicate": dup_count,
        "results": results,
        "msg": summary,
    })


@app.route("/api/preview")
def api_preview():
    """预览 RSS：看看抓到了什么、匹配到哪些订阅，不下载。

    除了匹配/过滤结果，还顺手给出「建议订阅名」和未订阅作品分组，
    前端可以直接从某条种子或某个分组一键添加订阅。
    """
    cfg = load_config()
    url = build_rss_url(cfg)
    if not url:
        return jsonify({"ok": False, "msg": "未配置 RSS 地址"})
    try:
        items = parse_items(fetch_rss(url, cfg))
    except Exception as e:
        return jsonify({"ok": False, "msg": f"抓取失败: {e}"})

    subs = cfg.get("subscriptions") or []
    flt = cfg.get("filter") or {}
    out = []
    groups = {}
    for it in items:
        # 优先命中已启用的订阅；都没命中再看是不是命中了已停用的订阅
        hit = hit_idx = None
        hit_on = True
        for i, s in enumerate(subs):
            if s.get("enable", True) and match_sub(it, s):
                hit, hit_idx = s, i
                break
        if hit is None:
            for i, s in enumerate(subs):
                if match_sub(it, s):
                    hit, hit_idx, hit_on = s, i, False
                    break

        passed, why = pass_filter(it, flt)
        guess = suggest_sub_title(it["title"])
        _, season, episode = parse_episode(it["title"])
        is_movie = guess_is_movie(it["title"], it.get("category") or "")
        done = is_downloaded(it["guid"])
        out.append({
            "title": it["title"],
            "size": it["size_h"],
            "size_bytes": it["size"],
            "free": it["free"],
            "promo": it["any_promo"],
            "seeders": it["seeders"],
            "category": it["category"],
            "is_movie": is_movie,
            "pub": it.get("pub") or "",
            "pub_ts": it.get("pub_ts") or 0,
            "match": hit.get("title") if hit else "",
            "match_idx": hit_idx if hit is not None else -1,
            "match_on": hit_on if hit is not None else False,
            "pass": passed,
            "why": why,
            "done": done,
            "suggest": guess,
            "season": season,
            "episode": episode,
            "link": it["dl_url"][:80] + "..." if it["dl_url"] else "",
        })
        if hit is None:
            gkey = guess or it["title"][:30]
            g = groups.get(gkey)
            if g is None:
                g = groups[gkey] = {
                    "title": gkey,
                    "count": 0,
                    "free": 0,
                    "item_idx": len(out) - 1,
                    "season": season or None,
                    "is_movie": is_movie,
                }
            g["count"] += 1
            if it["free"]:
                g["free"] += 1
            if g.get("season") is None and season:
                g["season"] = season
            if is_movie:
                g["is_movie"] = True

    suggestions = sorted(groups.values(), key=lambda g: (-g["count"], g["title"]))[:24]
    return jsonify({
        "ok": True,
        "total": len(items),
        "items": out,
        "suggestions": suggestions,
        "fetched_at": time.strftime("%H:%M:%S"),
    })


@app.route("/api/img")
def api_img():
    """TMDB 海报代理。

    国内浏览器直连 image.tmdb.org 经常超时，这里由服务端（可走 TMDB 代理）
    去取图片，浏览器只连 7788 一个地址。p 只允许 /t/p/ 开头的相对路径，
    防止被拿去当任意 URL 的跳板。
    """
    p = (request.args.get("p") or "").strip()
    # 前端有时会把整条 tmdb 图片 URL 传过来，这里削成相对路径再校验
    if p.startswith("http"):
        p = p.split("image.tmdb.org", 1)[-1] if "image.tmdb.org" in p else ""
    if "?" in p:
        p = p.split("?", 1)[0]
    if not p.startswith("/t/p/") or ".." in p:
        return Response("bad path", 400)
    cfg = load_config()
    sess = _tmdb_session(cfg)
    try:
        r = sess.get("https://image.tmdb.org" + p, timeout=25)
    except Exception as e:
        log(f"海报代理失败: {e}", "WARN", "TMDB")
        return Response("", 502)
    if r.status_code != 200:
        return Response("", r.status_code)
    resp = Response(r.content, mimetype=r.headers.get("Content-Type") or "image/jpeg")
    resp.headers["Cache-Control"] = "public, max-age=604800"
    return resp


@app.route("/api/home")
def api_home():
    """首页概览：四个统计数字 + 每个订阅的 TMDB 海报卡。"""
    cfg = load_config()
    subs = cfg.get("subscriptions") or []

    downloading = seeding = 0
    try:
        qb = QB(cfg.get("qbittorrent") or {})
        qb.connect()
        for t in qb.list_info():
            state = (t.get("state") or "").lower()
            if "dl" in state or state in ("metadl", "checkingdl", "forceddl"):
                downloading += 1
            elif "up" in state or state in ("forcedup", "checkingup"):
                seeding += 1
    except Exception:
        pass

    cards = []
    for s in subs:
        info = tmdb_for_sub(cfg, s) or {}
        cards.append({
            "title": s.get("title") or "",
            "tmdb_id": s.get("tmdb_id") or "",
            "season": s.get("season"),
            "current_episode": s.get("current_episode") or 0,
            "poster": info.get("poster") or "",
            "tmdb_name": info.get("name") or "",
            "year": info.get("year") or "",
            "vote": round(float(info.get("vote") or 0), 1),
            "enable": s.get("enable", True),
            "is_movie": bool(s.get("is_movie")) or info.get("kind") == "movie",
            "tmdb_kind": info.get("kind") or ("movie" if s.get("is_movie") else "tv"),
            "completed_at": s.get("completed_at") or 0,
        })

    # 「今天的订阅」：今天有成功下载记录的订阅名。
    # 首页只展示这些，不铺全部订阅。
    today_titles = []
    try:
        conn = db_conn()
        t0 = int(time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d")))
        rows = conn.execute(
            "SELECT DISTINCT sub_title FROM downloaded WHERE ts >= ? AND status='ok'",
            (t0,)).fetchall()
        conn.close()
        today_titles = [r[0] for r in rows if r[0]]
    except Exception:
        pass

    today_cards = [c for c in cards if c["title"] in today_titles]

    return jsonify({
        "ok": True,
        "stats": {
            "subs": len(subs),
            "enabled": len([s for s in subs if s.get("enable", True)]),
            "downloading": downloading,
            "seeding": seeding,
        },
        "subs": cards,
        "today_subs": today_cards,
        "today": time.strftime("%Y-%m-%d"),
    })


@app.route("/api/status")
def api_status():
    cfg = load_config()
    st = {
        "ok": True,
        "last_run": _last_run,
        "running": _running,
        "log": _legacy_log_lines(80),
        "subs_count": len([s for s in (cfg.get("subscriptions") or []) if s.get("enable", True)]),
        "history": recent_history(50),
        "now": time.time(),
    }
    # 顺带探一下 qb
    try:
        qb = QB(cfg.get("qbittorrent") or {})
        qb.connect()
        st["qb"] = {"ok": True, "version": qb.version(), "auth": qb.auth_mode}
    except Exception as e:
        st["qb"] = {"ok": False, "msg": str(e)}
    return jsonify(st)


@app.route("/api/torrents")
def api_torrents():
    """下载页数据：qBittorrent 全部任务（下载中 / 已完成由前端按 state 划分）。"""
    cfg = load_config()
    qb = QB(cfg.get("qbittorrent") or {})
    try:
        if not qb.api_key:
            raise RuntimeError("未配置 qBittorrent API Key")
        r = qb.s.get(f"{qb.base}/api/v2/torrents/info", timeout=12)
        if r.status_code in (401, 403):
            raise RuntimeError("qBittorrent 拒绝了 API Key")
        if r.status_code != 200:
            raise RuntimeError(f"qBittorrent 返回 HTTP {r.status_code}")
        raw = r.json() or []
    except Exception as e:
        return jsonify({"ok": False, "msg": f"qBittorrent 连接失败: {e}", "items": []})

    items = []
    for t in raw:
        if not isinstance(t, dict):
            continue
        try:
            prog = max(0.0, min(1.0, float(t.get("progress") or 0))) * 100
        except Exception:
            prog = 0.0
        tags = t.get("tags") or ""
        if isinstance(tags, str):
            tag_list = [x.strip() for x in tags.split(",") if x.strip()]
        elif isinstance(tags, list):
            tag_list = [str(x).strip() for x in tags if str(x).strip()]
        else:
            tag_list = []
        items.append({
            "hash": t.get("hash") or "",
            "name": t.get("name") or "",
            "state": t.get("state") or "",
            "progress": round(prog, 1),
            "completed": int(t.get("completed") or 0),
            "size": int(t.get("size") or t.get("total_size") or 0),
            "tagList": tag_list,
        })
    return jsonify({"ok": True, "items": items, "now": time.time()})


def _logs_select(args):
    """按 level/source/q 过滤日志。

    level: 逗号分隔（DEBUG,INFO,WARN,ERROR）；不传=全部；传了但没有合法级别=不显示
    source: 精确匹配来源；q: 内容/来源/logger/线程 模糊匹配（不区分大小写）
    返回 (过滤后的条目 旧→新, 未按级别过滤的条目 旧→新, 级别计数, 来源计数列表, 选中级别集合)
    """
    _log_store_ready()
    raw_levels = args.get("level")
    if raw_levels is None:
        want = set(LOG_LEVELS)
    else:
        want = {x.strip().upper() for x in raw_levels.split(",") if x.strip().upper() in LOG_LEVELS}
    source = (args.get("source") or "").strip()
    q = (args.get("q") or "").strip().lower()
    with _log_lock:
        snap = list(_logs)
    src_counts = Counter(e["source"] for e in snap)
    sources = [{"name": k, "count": v} for k, v in src_counts.most_common()]
    base = []
    for e in snap:
        if source and e["source"] != source:
            continue
        if q:
            hay = "\n".join([e["msg"], e["source"], e.get("logger", ""),
                             e["level"], e.get("thread", "")]).lower()
            if q not in hay:
                continue
        base.append(e)
    counts = {lv: 0 for lv in LOG_LEVELS}
    for e in base:
        counts[e["level"]] = counts.get(e["level"], 0) + 1
    items = [e for e in base if e["level"] in want]
    return items, base, counts, sources, want


@app.route("/api/logs")
def api_logs():
    """日志页数据：支持级别多选、来源、关键词筛选、分页（offset/limit）与增量轮询（rev）。

    - rev：前端带上上次看到的最新日志 id；没有新日志时直接返回 unchanged，
      避免每 3 秒重复扫描并序列化上千条日志。
    - offset/limit：默认只回最近 200 条，前端「加载更早日志」再按 offset 追加。
    """
    _log_store_ready()
    rev_now = _log_seq
    try:
        rev_in = int(request.args.get("rev"))
    except Exception:
        rev_in = -1
    if rev_in >= 0 and rev_in == rev_now:
        return jsonify({"ok": True, "unchanged": True, "rev": rev_now})
    items, base, counts, sources, _ = _logs_select(request.args)
    try:
        limit = int(request.args.get("limit") or 200)
    except Exception:
        limit = 200
    limit = max(1, min(limit, LOG_MAX))
    try:
        offset = int(request.args.get("offset") or 0)
    except Exception:
        offset = 0
    offset = max(0, offset)
    # 最新在前（和 ani-rss 日志页一致），再按 offset 分页
    matched_list = list(reversed(items))
    shown = matched_list[offset:offset + limit]
    return jsonify({
        "ok": True,
        "items": shown,
        "total": len(base),
        "matched": len(matched_list),
        "shown": len(shown),
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(shown) < len(matched_list),
        "counts": counts,
        "sources": sources,
        "levels": list(LOG_LEVELS),
        "rev": rev_now,
        "now": time.time(),
    })


@app.route("/api/logs/clear", methods=["POST"])
def api_logs_clear():
    """清空内存与磁盘日志（历史下载记录/配置不受影响）。"""
    _log_store_ready()
    with _log_lock:
        n = len(_logs)
        _logs.clear()
    try:
        if os.path.exists(LOG_PATH):
            open(LOG_PATH, "w", encoding="utf-8").close()
        bak = LOG_PATH + ".1"
        if os.path.exists(bak):
            os.remove(bak)
    except Exception:
        pass
    log("清理日志", "INFO", "日志")
    return jsonify({"ok": True, "cleared": n})


@app.route("/api/history/delete", methods=["POST"])
def api_history_delete():
    """删除下载记录。

    body: {"guids": ["..."]} 删指定几条；{"all": true} 清空全部。
    只删记录，不动 qBittorrent 里的任务，也不动磁盘文件。
    """
    data = request.get_json(silent=True) or {}
    try:
        if data.get("all"):
            n = delete_history(None)
            log(f"清空下载记录 {n} 条", "INFO", "下载记录")
            return jsonify({"ok": True, "deleted": n, "msg": f"已清空 {n} 条记录"})
        guids = data.get("guids") or ([data["guid"]] if data.get("guid") else [])
        n = delete_history(guids)
        log(f"删除下载记录 {n} 条", "INFO", "下载记录")
        return jsonify({"ok": True, "deleted": n, "msg": f"已删除 {n} 条记录"})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)}), 500


@app.route("/api/test_qb", methods=["POST"])
def api_test_qb():
    cfg = load_config()
    try:
        qb = QB(cfg.get("qbittorrent") or {})
        qb.connect()
        return jsonify({"ok": True, "msg": f"连接成功（API Key 认证），qBittorrent {qb.version()}"})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})


@app.route("/api/parse_preview", methods=["POST"])
def api_parse_preview():
    """调试用：给一堆标题，看集数解析出来是什么。

    用来验证「番剧名 + 季 + 集」抽得对不对，去重全靠它。
    """
    data = request.get_json(silent=True) or {}
    titles = data.get("titles") or []
    sub = data.get("sub") or {}
    out = []
    for t in titles:
        key, season, episode = series_key(t, sub)
        out.append({
            "title": t,
            "series": key,
            "season": season,
            "episode": episode,
        })
    return jsonify({"ok": True, "items": out})


# 说明：真正的启动入口是 run.py。此文件只提供 app 与各功能函数，
# 不在 __main__ 里启动服务，避免两处重复初始化的混乱。
