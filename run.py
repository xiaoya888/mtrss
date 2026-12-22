#!/usr/bin/env python3
"""qBittorrent 容器内的启动入口"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from server import (
    app, load_config, ensure_data_dir, scheduler_loop, finish_monitor_loop,
    log, PORT, backfill_series_episode, reconcile_pack_completions,
    build_rss_sources,
)
import threading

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
    app.run(host="0.0.0.0", port=PORT, threaded=True)
