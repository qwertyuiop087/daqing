# TG 文件处理机器人（TXT File Bot）

一个基于 **Python + aiogram 3** 的 Telegram 机器人：按钮式操作界面，会员功能可通过卡密激活，也可由管理员添加会员时长。可部署到 **Railway**。

## 功能一览

| 功能                | 说明                                                                                                                                      |
| ----------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| 📄 文件切割           | 按行数切割 TXT；切割后可选「插入手机号」：先输入每份要插多少个，再从你发的号码池随机抽取、插入每份文件的随机行（每份文件固定插入指定数量；号码不够时自动循环复用），最后发送「插入报告.txt」告知每个号码插入的文件与行号。文件每 10 个一批一起发送，不足 10 个全部一起发送                                |
| 🧩 号码拆包           | 发一份名单（txt / md / csv / log / dat）+ 手机号（一次最多 5 个）：机器人找到号码在第几行，按你选的前段（号码那行及之前）/ 后段（号码之后）/ 两段都要切出来发回；自动识别 GBK/UTF-8、保留原换行符、md 表格转制表符，文件名可用原包名或自定义（两段时前段叫 `原名_前.txt`） |
| 🗜️ 解压 Zip 提取 TXT | 上传 ZIP，自动提取其中 TXT（含防路径穿越检查）；整批解压默认最多 200MB、1000 个 TXT，附带每个文件行数和大小的汇总报告                                                                                                    |
| ✏️ 批量重命名          | 多选 TXT 上传，输入前缀后统一重命名为「前缀\_1.txt、前缀\_2.txt…」                                                                                             |
| 📇 号码转 VCF        | 号码列表（一行一个）转为 VCF 通讯录文件                                                                                                                  |
| 📱 单转双排           | 可多文件上传 TXT / TEXT / CSV / LOG / DAT 手机号名单，每个文件独立将相邻号码按原顺序排成一行两个，以一个空格分隔；跳过空白行，奇数个号码时最后一个单独保留；单次合计默认最多处理 100 万行，可用 `MAX_DOUBLE_ROW_PHONES` 调整 |
| 🔄 号码去重           | 按纯数字去重（自动忽略空格 / 横杠 / 括号），保留首次出现的号码，返回去重结果与统计                                                                                            |
| 📚 合并文本           | 多个 TXT 合并为一个，导出文件名可自定义（默认 合并结果.txt）                                                                                        |
| 🔀 定制分包           | 批量上传多个 TXT，自动识别每行内字段（手机号 / 银行卡 / 身份证 / 金额 / 时间 / 名字），行间顺序不一致也能逐行识别，按你指定的顺序统一调换每一行的字段位置，输出保持原文件名；名字与号码粘连（如 刘玲 500240198612311624）会自动拆开识别 |
| 🚗 车牌分包           | 上传文件（不限 txt/csv/xlsx/xls/zip），自动识别里面的车牌号、手机号和名字，按你指定的顺序（任意组合，如 手机号 车牌 名字）整理成空格分隔的 TXT 发回；支持按行数拆分成多个文件 |
| 📊 xlsx 转 txt       | 批量上传 XLSX，逐行转成制表符分隔的 TXT；单元格内容原样保留（数字不变科学计数法、不四舍五入），遍历全部工作表，输出 TXT 与原文件同名 |
| 🎫 会员中心           | 查看会员状态、兑换卡密（纯卡密制，无免费试用）                                                                                                                 |
| 🔧 管理面板 | 生成、删除和查询卡密，查看成员列表，调整会员天数，以及管理图片次数。 |
| 📩 到账通知           | 管理员调整会员天数时会通知用户 |

文件切割支持「按大小分包」。可以快捷选择 1、5、10、15 MB，也可以自定义每份上限，例如 `2.5 MB` 或 `512 KB`。按输出 TXT 的实际字节数计算，每行保持完整。从大小分包页可直接切回按行数分包。

## 管理员与总管理员

* **总管理员**（`SUPER_ADMIN_IDS`）：拥有最高权限，在管理面板中额外有「管理员管理」，可动态添加 / 删除管理员（存数据库，重启不丢失）。
* **管理员**（`ADMIN_IDS` + 总管理员动态添加）：可使用管理面板全部常规功能（管理员名单由总管理员维护）。

## 目录结构

```
tg-file-bot/
├── main.py               # 入口：Webhook / 长轮询两种模式
├── config.py             # 环境变量配置
├── database.py           # 用户 / 卡密 / 会员时长（SQLAlchemy，Postgres/SQLite）
├── states.py             # 对话状态（FSM）
├── services/
│   └── file_ops.py       # 纯文件处理逻辑（可独立单测）
├── utils/
│   ├── keyboards.py      # 内联按钮
│   └── helpers.py        # 会员门槛 / 批量发文件 / 临时目录清理
├── handlers/             # 各功能路由
│   ├── start.py          # /start 主菜单、取消
│   ├── membership.py     # 会员中心、卡密兑换、管理面板
│   ├── split.py          # 文件切割 + 插入手机号
│   ├── zip_extract.py    # ZIP 解压提取 TXT
│   ├── rename.py         # 批量重命名
│   ├── vcf.py            # 号码转 VCF
│   ├── double_row.py     # 单转双排
│   ├── dedup.py          # 号码去重
│   └── merge.py          # 合并文本
├── tests/
│   └── test_file_ops.py  # 文件处理逻辑单元测试
├── requirements.txt
├── Procfile
├── .env.example
└── README.md
```

## 本地运行（调试）

```
# 1. 准备 Python 3.11+
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt

# 2. 配置环境变量
copy .env.example .env      # Windows
# cp .env.example .env      # macOS/Linux
# 编辑 .env：
#   BOT_TOKEN=你的BotToken        （@BotFather 创建）
#   ADMIN_IDS=你的数字ID          （@userinfobot 查询）

# 3. 启动（未配置 WEBHOOK_DOMAIN 时为长轮询模式）
python main.py
```

## 部署到 Railway（GitHub → Railway）

1. **创建 GitHub 仓库**：把本目录所有文件（含 `requirements.txt`、`Procfile`）推送到你的 GitHub 仓库。

2. **Railway 新建项目**：打开 [railway.app](https://railway.app) → New Project → Deploy from GitHub repo，选择刚推送的仓库。

3. **添加 Postgres**（强烈推荐，保证卡密 / 会员数据持久化）：

* New → Database → PostgreSQL 创建后，复制它的连接串（`postgres://...`）。

1. **配置环境变量**（Variables）：

| 变量               | 说明                                                              |
| ---------------- | --------------------------------------------------------------- |
| `BOT_TOKEN`      | 必填，@BotFather 获取                                                |
| `ADMIN_IDS`      | 管理员 ID（可用中文逗号或英文逗号分隔多个）                                      |
| `SUPER_ADMIN_IDS` | 总管理员 ID（可增删管理员）                          |
| `DATABASE_URL`   | 填第 3 步的 Postgres 连接串                                            |
| `WEBHOOK_DOMAIN` | 必填，形如 `https://你的应用.up.railway.app`（Settings → Networking 里可看到） |
| `WEBHOOK_SECRET` | 可选，填一串随机字符更安全                                                   |

1. **重新部署**：Railway 会在环境变量变更后自动重新部署。打开 Deployments 日志看到 `Webhook 模式：...` 即成功。

2. **给机器人发&#x20;**`/start` 开始使用；管理员发 `/admin` 打开管理面板生成卡密。

> 说明：配置 
>
> `WEBHOOK_DOMAIN`
>
>  后自动走 Webhook 模式（推荐，更稳定）；不配置则走长轮询，也可以运行，但建议正式使用用 Webhook。
> 注意：默认使用内存 FSM，请保持单实例运行（Railway 默认即单实例）。如需多实例，请自行把 
>
> `MemoryStorage`
>
>  换成 Redis 存储。

## 使用说明（卡密会员制）

* 会员功能需要**有效会员**才能进入；未开通 / 已到期会提示去「会员中心」兑换卡密。

* 管理员在「管理面板 → 生成卡密」输入 `数量 天数`（例如 `10 30` 生成 10 个、每个 30 天的卡密），卡密格式 `XXXX-XXXX-XXXX`。

* 管理面板其他功能：删除卡密（输入卡密即可删）、成员列表（≤30 人直接展示，超过发文件）、添加 / 扣除天数（输入 `用户ID或用户名 天数`，如 `123456789 30` 或 `@zhangsan 15`）、全站广播（纯文本，发给所有使用过机器人的用户）。

* 用户「会员中心 → 兑换卡密」输入卡密，会员有效期累加，到期自动失效。

## 常见问题

* **重启后卡密 / 会员数据丢失？** 本地 SQLite 文件在 Railway 上会随容器重建丢失，务必配置 `DATABASE_URL` 指向 Postgres。

* **文件太大？** 可通过环境变量调整：`MAX_FILE_SIZE_MB`、`MAX_ZIP_SIZE_MB`、`MAX_ZIP_BATCH_TOTAL_MB`、`MAX_ZIP_BATCH_TXT_FILES`、`MAX_PHONES`、`MAX_DOUBLE_ROW_PHONES`、`MAX_SPLIT_FILES`、`MAX_UPLOAD_FILES` 等。ZIP 整批解压量限制为 38–512MB，TXT 数量限制为每包上限至 5000 个。

* **中文乱码？** 上传文件解码优先 UTF-8，自动回退 GBK；输出文件统一为 UTF-8。
# PostgreSQL 号码库切换到 BIGINT

新建 PostgreSQL 号码库直接使用 BIGINT。已有的文本号码库可以继续运行，部署新版代码不会自动重写旧库。SQLite 测试库继续使用文本号码。

在有机器人 `DATABASE_URL` 的项目根目录运行预检：

```sh
python -m tools.migrate_phone_bigint
```

已有号码库需要迁移时，先保存单独导出的苹果和安卓号码库备份，再暂停连接这个数据库的机器人实例。在维护窗口运行：

```sh
python -m tools.migrate_phone_bigint --apply
```

脚本会在锁定号码表后再次检查每条号码，发现前导零、非标准格式或整数范围问题时回滚。类型转换会重写号码表及相关索引，期间需要额外磁盘空间。成功后启动新版机器人，再核对苹果和安卓数量。已经迁移的库无需重复执行。

# 图片拆包与大文件

在主菜单选择「图片拆包」，上传 ZIP，再发送手机号、图片文件名或序号。照片按 ZIP 中的原顺序排列，前段包含切点照片，后段从下一张开始。结果为 ZIP。

默认走 Telegram 云 Bot API，输入使用 `MAX_ZIP_SIZE_MB`（最高 19 MB）。接收约 600 MB 的 ZIP 时，需要部署 Telegram 官方 `telegram-bot-api`，用 `--local` 启动，并让机器人能读取其 `getFile` 返回的绝对路径。两个服务需使用同一文件系统，或将 Bot API 缓存目录挂载到机器人容器的同一路径。配置 `TELEGRAM_LOCAL_API_URL` 指向可信的内网地址。上线切换前按 Telegram 官方说明从云 Bot API 执行 `logOut`。

启用后，图片拆包接收上限为 800 MB，图片解压总量上限为 2 GiB，单个输出 ZIP 上限为 1000 MB。机器人从本地 API 的文件缓存直接流式读取，不再复制一份源 ZIP。服务器仍需为 Bot API 缓存和输出 ZIP 预留磁盘空间。

