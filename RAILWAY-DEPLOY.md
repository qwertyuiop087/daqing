# 在 Railway 上部署图片拆包版

这个包同时包含机器人的完整代码和部署配置。Dockerfile 与 main.py 在同一层。

1. 将解压出来的项目上传到 Railway 服务连接的仓库，保持 Dockerfile、railway-start.sh 和 .dockerignore 在项目根目录。如果 Railway 手填过 Start Command，清空它，让服务使用 Dockerfile 的启动入口。
2. 在机器人服务里挂载一个卷到 /data。建议为一个 600 MB 输入及输出包预留约 5 GB 可用空间。如果这个服务已有卷，调整现有卷的使用路径或启动脚本，Railway 每个服务只支持一个卷。
3. 在 Railway Variables 保留现有 BOT_TOKEN、DATABASE_URL 等变量，再填写从 my.telegram.org 获取的 TELEGRAM_API_ID 和 TELEGRAM_API_HASH。启动脚本会在同一容器启动本地 Bot API，地址为 http://127.0.0.1:8081。网站或 webhook 继续使用原来的 PORT，避免占用 8081。
4. 如果同一个机器人正在使用 Telegram 云 Bot API，在维护窗口暂停旧实例，从已配置 BOT_TOKEN 的可信终端对云接口执行一次 logOut，成功后启动新版。首次已完成切换的部署无需重复执行。

```sh
curl -fsS -X POST "https://api.telegram.org/bot${BOT_TOKEN}/logOut"
```

部署后发 /start，点「图片拆包」，确认提示的上传上限为 800 MB。可以先用一个 30–50 MB 的图片 ZIP 检查上传、定位和回传，再尝试 600 MB。Bot API 缓存和临时文件都写到 /data，磁盘用量随实际处理与缓存变化。

参考：[Railway 启动命令](https://docs.railway.com/deployments/start-command)、[Railway 挂载卷](https://docs.railway.com/volumes)、[Telegram 本地 Bot API](https://core.telegram.org/bots/api#using-a-local-bot-api-server)、[Telegram logOut](https://core.telegram.org/bots/api#logout)。
