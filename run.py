#!/usr/bin/env python3
"""qBittorrent 容器内的启动入口"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from server import (
    app, load_config, ensure_data_dir, scheduler_loop, finish_monitor_loop,
    log, PORT, backfill_series_episode, reconcile_pack_completions,
    build_rss_sources, sync_tmdb_completed_subs,
)
import threading


def _startup_tmdb_ended_check():
    """启动后在后台核对一次 TMDB 完结状态，尽早把已完结的订阅标出来。"""
    try:
        names = sync_tmdb_completed_subs()
        if names:
            log("启动时按 TMDB 完结状态更新订阅：" + "、".join(names), "INFO", "启动")
    except Exception as e:
        log(f"启动时 TMDB 完结状态检查失败: {e}", "WARN", "启动")

if __name__ == "__main__":
    ensure_data_dir()
    cfg = load_config()
    # 老版本历史记录只存标题，回填出番剧键与集号，否则第 2 层去重形同虚设
    try:
        n = backfill_series_episode()
        if n:
            log(f"已回填 {n} 条历史记录的番剧/集号", "INFO", "启动")
        else:
            log("历史记录无需回填", "DEBUG", "启动")
    except Exception as e:
        log(f"回填历史记录失败: {e}", "WARN", "启动")
    # 老版本合集下完只重命名、没把订阅标为已完结，启动时补标一次
    try:
        reconcile_pack_completions()
    except Exception as e:
        log(f"补标合集订阅完成失败: {e}", "WARN", "启动")
    log(f"mtrss 已启动 · {len(cfg.get('subscriptions') or [])} 个订阅 · 每 {cfg.get('interval_minutes')} 分钟检查",
        "INFO", "启动")
    if not build_rss_sources(cfg):
        log("尚未配置 RSS 源，请在设置页添加", "WARN", "启动")
    threading.Thread(target=scheduler_loop, daemon=True, name="scheduler").start()
    # 每 5 秒检查：待重命名队列 / 合集批量重命名 / 「下载完成后」自动暂停或做种限制
    threading.Thread(target=finish_monitor_loop, daemon=True, name="finish-monitor").start()
    # 后台按 TMDB 完结状态同步订阅（已完结自动标停用 / 恢复连载自动重新启用）
    threading.Thread(target=_startup_tmdb_ended_check, daemon=True, name="tmdb-ended").start()
    app.run(host="0.0.0.0", port=PORT, threaded=True)
