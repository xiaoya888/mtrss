# mtrss 自建 Docker 版安装说明

## 目录里有什么

- `Dockerfile`：镜像构建文件（Alpine + Python3 + Flask/requests）
- `server.py` / `run.py`：程序主体与启动入口
- `templates/`：网页模板
- `docker-compose.yml`：编排文件（按需改一处路径即可）
- `data/`：首次启动自动生成，放配置 / 历史 / 日志（备份它就等于备份全部数据）

## 安装步骤

1. 把整个文件夹拷到目标机器（飞牛 / 群晖 / Linux 均可，需支持 Docker 与 docker compose）。
2. 按需编辑 `docker-compose.yml`：
   - 端口冲突就改左边，如 `"17788:7788"`；
   - 想启用「本地已存在去重」，取消最后一行注释，把左边换成 qBittorrent 的下载目录。
3. 在该目录执行构建并启动：

   ```bash
   docker compose up -d --build
   ```

   首次构建约 1~2 分钟（已用国内阿里云镜像源，无需改 Docker 源）。
4. 浏览器打开 `http://<机器IP>:7788`。
5. 进入网页「设置」填写自己的配置：
   - RSS 源地址
   - qBittorrent 地址、账号、密码（qB 在宿主机上可填 `http://host.docker.internal:8080`）
   - TMDB API Key（到 themoviedb.org 免费申请一个自己的）
   - 国内网络下 TMDB 接口需要代理：在「TMDB 专用代理」填代理地址（如 `http://<代理IP>:7890`），RSS 抓取不会走这个代理
6. 保存后即可添加订阅。

## 更新版本

把新的 `server.py`、`templates/index.html` 覆盖进来，重新执行：

```bash
docker compose up -d --build
```

配置与历史数据都在 `data/`，不受影响。

## 注意

- 不要把别人的 `data/` 目录拷过去：里面有 RSS 地址、qB 密码、TMDB Key 等个人配置。
- 数据目录不要用 `docker compose down -v` 以外的方式清理；`data/` 本身建议定期备份。
- 如果对方机器构建不了（比如无法访问 apk/pip 源），可以在已有镜像的机器上导出镜像再传过去：
  ```bash
  docker save mtrss:local -o mtrss-local.tar
  # 拷到对方机器后
  docker load -i mtrss-local.tar
  ```
  对方 `docker-compose.yml` 里把 `build: .` 改成 `image: mtrss:local` 即可直接 `docker compose up -d`。
  注意导出镜像与对方机器 CPU 架构必须一致（x86_64 通用）。
