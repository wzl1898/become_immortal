# 好友试玩部署

服务器需要 Docker Compose、可访问的模型接口和指向服务器的域名。开放公网 TCP 80 和 443，由 Caddy 签发和续期 HTTPS 证书。FastAPI 在容器内监听 8888。PostgreSQL 和 Temporal 通过 Compose 网络连接。建议为独立部署保留单独的 Compose 项目名 `story-hosted`。

## 首次启动

```sh
umask 077
cp .env.hosted.example .env.hosted
cp .env.models.example .env.models
```

在 `.env.hosted` 中填写 `STORY_DOMAIN`，用 `openssl rand -hex 32` 分别生成三个数据库密码。在 `.env.models` 中配置主模型。导演和角色状态校准默认继承主模型配置，也可以为各自设置独立模型。部署机须能调用这些模型接口。内部模型地址按现有运维约定通过 `lumier-relay` 接入。使用独立设置文件可以让模型凭证仅传给 API 和 Worker。

```sh
hosted() {
  docker compose --env-file .env.hosted -p story-hosted -f docker-compose.hosted.yml "$@"
}
hosted up -d --build --wait
hosted ps
curl --fail --max-time 8 "https://你的域名/healthz"
```

`migrate` 在 API 和 Worker 启动前执行 Alembic 迁移。健康接口检查数据库和 Temporal。首次部署还应从设备打开 HTTPS 链接，完成一个实际回合，确认 Worker 能调用所选模型且页面可以逐段接收剧情。

## 邀请与账号

```sh
hosted exec api python account_admin.py invite --admin
hosted exec api python account_admin.py invite --hours 48
hosted exec api python account_admin.py reset-password 用户名
```

第一条生成管理员注册邀请，第二条生成给朋友的邀请。命令输出的链接含一次性邀请码。注册后将普通网址加入书签即可用用户名和密码登录。浏览器登录会话有效期为 30 天。重置密码会撤销该账号全部登录会话。在线身份通过 HTTPS 会话 Cookie 校验。

## 导入与认领存档

先停止源存档的写入并备份。现有 PostgreSQL 存档可以通过逻辑备份导入目标应用数据库，然后运行迁移。对于旧 SQLite，挂入备份副本并先预览导入结果。

```sh
hosted run --rm -v /absolute/path/old-saves.db:/import/saves.db:ro api \
  python cli.py db import-sqlite /import/saves.db --dry-run
hosted run --rm -v /absolute/path/old-saves.db:/import/saves.db:ro api \
  python cli.py db import-sqlite /import/saves.db --apply
hosted exec api python account_admin.py claim-save 存档ID 用户名 --from-user default
```

对每个需要带到线上环境的存档执行一次认领。该命令只更新所有者，要求源所有者匹配且存档空闲。用目标账号登录，核对最新剧情、回合和角色状态，再提交一次行动。

## 备份与恢复验证

```sh
umask 077
hosted exec -T postgres pg_dump -U postgres -Fc become_immortal > become_immortal.dump
```

在另一套 Compose 环境启动 PostgreSQL，执行下面的命令恢复到独立数据库。按需将隔离环境的 API 与 Worker 指向恢复数据库。应用数据库保存账号、存档和执行账本。需要保留正在执行的回合时，同时备份 Temporal 的数据库并验证恢复后的 Workflow 状态。只迁移已完成的游戏进度时，等回合结束后再备份。

```sh
hosted exec -T postgres createdb -U postgres -O become_immortal story_restore
hosted exec -T postgres pg_restore -U postgres -d story_restore < become_immortal.dump
```

恢复后登录核对存档并尝试继续一轮。日常更新前备份，再从指定版本执行 `hosted up -d --build --wait`。
