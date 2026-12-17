#!/usr/bin/env python3
"""qBittorrent 容器内的启动入口"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from server import (
    app, load_config, ensure_data_dir, scheduler_loop, finish_monitor_loop,
    log, PORT, backfill_series_episode,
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
    log(f"mtrss 启动 | 端口 {PORT} | 数据 {os.environ.get('DATA_DIR', './data')}", "INFO", "启动")
    log(f"订阅 {len(cfg.get('subscriptions') or [])} 个 | 间隔 {cfg.get('interval_minutes')} 分钟", "INFO", "启动")
    if cfg.get("rss_url"):
        log("RSS 源已配置", "DEBUG", "启动")
    else:
        log("提示：尚未配置 RSS 源，请在网页设置页填写", "WARN", "启动")
    threading.Thread(target=scheduler_loop, daemon=True, name="scheduler").start()
    # 每 5 秒检查：待重命名队列 / 合集批量重命名 / 「下载完成后」自动暂停或做种限制
    threading.Thread(target=finish_monitor_loop, daemon=True, name="finish-monitor").start()
    app.run(host="0.0.0.0", port=PORT, threaded=True)
