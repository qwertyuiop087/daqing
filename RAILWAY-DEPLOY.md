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

## 图片拆包的新操作

- 可以一起发送图片 ZIP 和对应 TXT。输入手机号或选图片序号，再选前段、后段或两段。对应 TXT 使用该图片的手机号作为切点，前段包含第一次命中的行。
- 上传 ZIP 后，选择「提取手机号与姓名」，再选择哪一列在前。
- 拆包结果发送成功后清理源文件和结果。上传后闲置 8 分钟会清理，并提示重新上传。Railway 同一挂载卷下会清理对应的共享缓存路径。

## 图片工具按次数收费

部署后打开管理面板 → 图片次数套餐。每行填「次数 人民币价格」，例如 5 10 或 10 18。未设置价格时暂停出售。用户从图片工具购买，可用配置好的 USDT 渠道支付。

图片拆包和提取姓名手机号是两个独立功能，共用次数。拆包允许一份 ZIP 和一份配套 TXT，提取只允许一份 ZIP。每次成功发送结果扣 1 次，前后两段一起发也算一次。找不到切点、取消或闲置过期不会扣次数，发送失败会退回已预留的次数。

管理面板和网站 /admin 均有「用户图片次数」。输入 Telegram 用户 ID 查看剩余次数、购买、使用和手动调整记录。手动调整会记录管理员和备注，扣除不能超过剩余次数。旧版已有购买记录可查，成功使用记录从此次更新起开始保存。

用户可在机器人私聊的「图片工具 → 我的次数」查看剩余次数，并筛选自己的购买或使用记录。
