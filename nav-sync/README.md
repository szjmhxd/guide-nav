# nav-sync：导航页账号、配置同步与管理后台（v3）

> `nav-sync` 是导航起始页 `index.html` 的后端同步服务，不是导航页本身。导航起始页是 `/opt/1panel/www/sites/guide.szjmhxd.online/index/index.html`；`nav-sync` 负责账号登录、GitHub OAuth、跨子域名配置同步、管理员后台、每日一句与壁纸代理。

给 `guide.szjmhxd.online` 导航页提供登录、跨子域名设置同步和一套管理员后台，同时作为每日一句、诗词大语料、壁纸来源的服务端代理，避免把接口 Token、第三方 API Key 或鉴权暴露在浏览器里。

- 单文件后端：`nav_sync.py`，只用 Python 3 标准库（`http.server` + `sqlite3` + `hashlib.pbkdf2_hmac` + `urllib`）。
- 管理后台：`admin.html`，单文件、无外部依赖，由 `nav_sync.py` 直接提供（`/api/nav/admin`）。
- 每日密码生成页：`passgen.html`，纯前端自包含页面（`/api/nav/passgen`），从 `/api/nav/passgen/rule` 读取当前规则；种子不离开浏览器。多服务场景请使用独立密码服务 `https://guide.szjmhxd.online/api/pass/admin`（仓库 `szjmhxd/guide-passgen`），由服务端按服务保存规则、密钥并执行下游改密。
- 诗词语料：`poetry_corpus.json`，由 `import_poetry.py` 从 `byj233/ChinesePoetryLibrary` 整理，5,062 首短诗词，带 AI 题材标签、场景（12 类）与中国画配色映射（1.6 MB）。
- 数据库：SQLite，默认 `/var/lib/nav-sync/nav.db`，权限 `600`，目录 `700`。
- 口令：PBKDF2-HMAC-SHA256，210000 轮 + 每用户随机盐；不保存明文。管理员可启用每日轮换密码（见下）。
- 会话：随机 token 的 SHA-256 存库，30 天有效；`HttpOnly; SameSite=Lax; Path=/api/nav`，HTTPS 下带 `Secure`。
- 登录限流：同一 IP 5 分钟内最多 10 次失败，超出返回 429；被封禁账号返回 403 `account_disabled`。
- CORS：只允许 `https://*.szjmhxd.online`（以及本地 `localhost`/`127.0.0.1` 调试），且必须带合法 `Origin` 才能写。

## 角色与配置模型

- **角色**：`user`（普通用户）/ `admin`（管理员）。新库第一次由 `install.py` 创建或 CLI `--admin` 创建的账号为管理员；从 v1 数据库升级时，如果库里还没有管理员，最早创建的账号会自动提升为管理员。
- **账号状态**：`disabled` 账号无法登录，停用、删除、重置密码都会让该账号已有会话立即失效（重置当前登录账号自身密码除外）。
- **管理员保护**：不能停用、降级或删除当前登录账号；始终至少保留一名可用管理员；最后一个管理员不能被删除或降级。
- **公开配置**（`GET /api/nav/config`）：所有访问者可见，供前端渲染。包含启用搜索引擎列表、默认引擎、启用引擎的推广参数、每日一句来源（不含 Token）、壁纸列表与标签（由管理员填写）。
- **管理员配置**（`/api/nav/admin/config`）：额外返回停用引擎的推广参数、`hasToken`（是否已保存 Token）、`corpusCount`，不返回 Token 明文。保存时 `token` 留空/不传会保留旧值；传 `clearToken: true` 才会清除。
- **推广参数**：只能由管理员在后台「搜索与推广」里配置，导航页设置里没有编辑入口，普通用户无法修改。因为前端要用它拼接搜索 URL，启用引擎的推广参数会出现在公开配置 JSON 中；停用引擎的推广参数不会对外返回。若需要连浏览器网络面板也完全不可见，只能改为服务端 302 跳转（当前未实现）。

## 接口（前缀 `/api/nav`）

### 公开接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/status` | `{ok, service, hasUsers}`，页面用来判断同步服务是否可用 |
| GET | `/config` | 公开站点配置（见上），`stats` 含 `corpusCount`（语料总数）与 `matchedPoemCount`（标签命中已启用图片壁纸的诗词数） |
| GET | `/sentence` | 抓取一条每日一句/诗词，返回 `{ok, provider, sentence:{text, from, author, type, categoryLabel, source, uuid}}`；`corpus` 额外带 `dynasty` / `scene` / `theme` / `tags` / `scope`。查询参数：`nonce=<随机值>` 让语料随机换一句（前端每次刷新/换一句都会带）；`source=poem` 强制古诗词，`source=hitokoto` 强制一言（未配置 Hitokoto 时用官方 `https://v1.hitokoto.cn/`）；`scope=matched` 仅返回标签命中管理员图片壁纸的诗词（没有则 502）；`cats=c,a,h,j` 限定一言分类（游戏/动漫/电影/歌曲）；上游失败返回 502 `upstream_failed` |
| GET | `/passgen` | 返回 `passgen.html` 每日密码生成页 |
| GET | `/passgen/rule` | 返回当前每日密码规则 `{rule, project, requiresSeed, variables}`，供生成页渲染（不含密钥） |
| GET | `/auth/github/start?mode=login\|bind&next=/` | 跳转 GitHub OAuth 授权；`bind` 需要已登录 |
| GET | `/auth/github/callback` | GitHub OAuth 回调：已绑定账号登录，或为当前登录账号绑定 GitHub |
| GET | `/wallpaper/bing` | 服务端代理拉取 Bing 当日壁纸，内存缓存 1 小时，返回 `{url, title, copyright}` |
| GET | `/wallpaper/wallhaven?q=&cat=&key=&nonce=` | 服务端代理查询 Wallhaven（`purity=100` SFW，横向 16:9 ≥1920×1080，随机排序），`cat=anime\|general\|all`，`key` 可选，`nonce` 用于绕开服务端短缓存；返回 `{ok, url, proxyUrl, source, title, page, resolution}` |
| GET | `/wallpaper/nekos?category=&nonce=` | 服务端代理查询 nekos.best v2，分类 `neko\|waifu\|husbando\|kitsune`，免 Key；返回 `{ok, url, proxyUrl, source, title, credit, page}` |
| GET | `/wallpaper/custom?url=&key=&nonce=` | 服务端代理请求用户自定义壁纸接口（URL 必须公网，禁止本机/内网，防 SSRF；`key` 以 `Authorization: Bearer` 发送），从 `url/data.url/data.0.url/results.0.url/image/img/src` 等字段取图片地址，`nonce` 绕开服务端短缓存；返回 `{ok, url, proxyUrl, source, title, page}` |
| GET | `/wallpaper/img?url=&sig=` | 同源图片代理，仅接受上面接口返回的带签名公网图片地址（15MB 上限，只透传 `image/*`），解决部分图源的 CORP/防盗链限制。签名随进程启动随机生成 |

### 账号与同步

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/me` | 未登录 401；已登录返回 `{user:{username, role, isAdmin}, prefs, updatedAt}`，没有云端配置时 `prefs:null` |
| POST | `/login` | `{username,password}` → 设置 Cookie + 返回 `{user, prefs, updatedAt}`；管理员启用每日轮换后只接受北京时间当天的每日密码 |
| POST | `/logout` | 删除当前会话并清 Cookie |
| POST | `/password` | 登录账号设置新静态密码 `{password, currentPassword?}`；密码会话必须提供当前密码，GitHub 登录会话可直接设置新密码（用于找回密码）；会注销该账号其他会话 |
| PUT | `/prefs` | `{prefs:{...}}` → 保存整份用户配置（收藏、布局、轮换背景、引擎偏好、壁纸来源与个人 API Key 等），`updatedAt` 使用服务器时间（毫秒），返回 `{updatedAt}` |

前端以「最近修改为准」合并：`local.updatedAt <= remote.updatedAt` 时载入云端，否则上传本机。每次修改设置后 700ms 防抖上传。

### 管理员接口（除 `GET /admin` 外都需要管理员登录）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/admin` | 返回 `admin.html` 管理后台页面 |
| GET | `/admin/me` | 当前管理员信息 `{user}` |
| GET/PUT | `/admin/config` | 读取/保存站点配置 `{config}`（含 `corpusCount`）；校验 URL、分类、长度范围、推广参数（去前导 `?`/`&`，最多 300 字符）、最多 30 个壁纸、每个壁纸最多 20 条 URL、最多 12 个标签、每日密码规则模板；保存规则变更或附带 `dailySeed` 时重算已启用每日密码日历并返回 `dailyRegenerated` |
| GET | `/admin/users` | 账号列表（含角色、状态、创建时间、会话数、是否已同步配置、是否启用每日密码） |
| POST | `/admin/users` | `{username, password, role?}` 创建账号（密码至少 8 位） |
| PUT | `/admin/users/<id>` | 修改 `password` / `role` / `disabled` / `revokeSessions`；重置密码或降级管理员会同时关闭该账号的每日轮换 |
| DELETE | `/admin/users/<id>` | 删除账号并注销其会话 |
| POST | `/admin/sentence/test` | 用当前草稿配置 `{config}` 试抓一条每日一句，不落库 |

## 每日一句 / 古诗词来源

在后台「每日一句」中切换，保存后导航页立即生效；接口均由服务器代为请求：

- **国风大语料（默认）**：`poetry_corpus.json`，由 `import_poetry.py` 从 `byj233/ChinesePoetryLibrary` 的唐诗、宋词数据整理而来。数据集本身带有 AI 题材标签（写景、思乡、送别等），脚本过滤掉截断的鉴赏短语（如「孤寂感」「对仗工」）和谚语/偈颂等非诗词体裁，再按关键词 + AI 标签打分归入 12 个中国画场景（山水、江河、翠竹、花木、荷花、明月、冰雪、瀑布、杨柳、烟雨、秋色、春光），映射到中国传统色主题（石青、水墨、竹月、桃花、杏黄、月白、留白、黛蓝、藕荷、山茶、秋香、松花）。每日按北京时间日期固定，导航页每次刷新和点「换一句」都会带 `nonce` 随机取一首。脚本也支持 `--llm-endpoint` 调用 OpenAI 兼容接口为缺标签条目补标（当前语料没有实际调用 LLM，标签来自数据集自带 AI tags + 规则补充）。
  - 重新生成语料：`python3 import_poetry.py --input tang.json songci.json --output poetry_corpus.json --per-scene 450`
  - 可用环境变量 `NAV_SYNC_CORPUS` 指定其他语料文件路径；语料更新后后端按文件 mtime 自动热加载，无需重启。
- **内置古诗词库**：构建时打包进 `index.html` 的 72 首精选诗词，离线可用，无需后端（后端不可用时前端自动回退到它）。
- **Hitokoto 一言**：默认 `https://v1.hitokoto.cn/`，也可填写自部署的 Hitokoto v1 兼容实例。支持分类 `a` 动画、`b` 漫画、`c` 游戏、`d` 文学/故事、`e` 原创、`f` 网络、`g` 其他、`h` 影视、`i` 诗词、`j` 音乐、`k` 哲学、`l` 抖机灵，以及最短/最长字数。官方接口有单 IP 约 2 QPS 限制，访问量大时建议自部署并在后端缓存。
- **今日诗词 API**：`https://v2.jinrishici.com/sentence`（或自定义接口地址），可填 Token（后台以 `X-User-Token` 发送，不回显明文）。
- **自定义 JSON API**：填写 URL、可选 Token（`Authorization: Bearer`）以及 `textPath` / `fromPath` / `authorPath` / `typePath` 点号路径（如 `data.content`），解析返回内容。

## 壁纸来源与匹配规则

导航页设置分为「文字」和「图片」两部分：

- **文字**：
  - 诗词：可选「全部」或「仅背景适配」（只从标签命中管理员已启用图片壁纸的诗词里取；后台未配置带标签的图片壁纸时该选项禁用并显示“后台未配置”）。
  - 一言：可勾选游戏（c）、动漫（a）、电影（h）、歌曲（j），至少保留一个分类。
- **图片**：
  - 自动匹配：选择匹配来源——管理员壁纸库（默认）、Wallhaven（可选填自己的 API Key，获取地址 `https://wallhaven.cc/settings/account`）、nekos.best（当前免 Key）、自定义接口 URL（可选 Bearer Key）；匹配不到或加载失败时用「保底壁纸」托底，可选 Bing 每日壁纸，或自定义轮换图片（有多张时随机轮换，没有图片时回退 Bing）。
  - Bing 每日壁纸：直接使用当天 Bing 日图。
  - 自定义轮换图片：完全使用用户自己上传/添加的图片。
- **颜色方案**：只有「文字=诗词」且「图片=自动匹配 → 管理员壁纸库」并命中诗词标签/场景壁纸时才显示中国传统色色块；其他组合（一言、Bing、自定义轮换、Wallhaven/nekos/自定义接口、Bing 托底）不显示颜色方案。

管理员壁纸库匹配优先级：`tags` 与当前诗词/句子标签取交集命中数最多者优先；其次按分类匹配；再回退「全部分类」。类型为 `bing`、无可用 URL、匹配不到或图片加载失败时，走用户选择的保底壁纸（Bing 或自定义轮换）；Bing 也不可用且文字为诗词+自动匹配管理员壁纸库时，才显示内置中国画场景与配色。

Wallhaven 使用当前诗词意象拼搜索词（`mountain` → `mountain landscape` 等；Hitokoto 动画/漫画/游戏分类限定 `anime`）；nekos.best 使用 `neko` / `waifu` / `husbando` / `kitsune`。用户填写的 Wallhaven Key / 自定义接口 Key 只保存在自己的账号配置（登录后同步，其他人不可见）或本机 localStorage（未登录）；服务端只在请求壁纸来源时使用，不写日志（日志 query string 统一脱敏为 `?…`），管理后台账号列表也不展示用户配置内容。每次刷新/换一句会带随机 `nonce`，避免服务端短缓存导致图片不变。

后台「分类壁纸」的标签输入框支持中英文逗号或换行分隔；诗词语料自带 12 个场景标签（山水、江河、翠竹、花木、荷花、明月、冰雪、瀑布、杨柳、烟雨、秋色、春光），在标签里填这些词即可完成「仅背景适配」。

## 内部改密接口（供本机密码服务调用）

`POST /api/nav/internal/password`，请求体 `{"username":"admin","password":"新密码"}`：

- 需要 nav-sync 进程环境变量 `NAV_SYNC_MANAGE_TOKEN`（建议放入 `/etc/systemd/system/nav-sync.service` 的 `[Service]`，不要写进仓库）；
- 请求头可用 `X-Nav-Manage-Token: <token>` 或 `Authorization: Bearer <token>`；
- 仅允许 loopback 直接访问：通过 OpenResty 转发时会带 `X-Real-IP`，非回环地址返回 403；
- 成功后更新该账号的静态密码、关闭并清空该账号的每日密码日历、注销其全部会话（若调用方当前以该账号登录，需要重新登录）。

独立密码服务 `szjmhxd/guide-passgen` 的 `pass-manager`（`/api/pass/`）可按服务保存规则与密钥，并通过 HTTP 适配器调用此接口改密；详见该仓库 `README.md`。

推荐用 systemd drop-in 配置 Token（重跑 `install.py` 覆盖主 unit 文件也不会丢失）：

```bash
mkdir -p /etc/systemd/system/nav-sync.service.d
cat > /etc/systemd/system/nav-sync.service.d/manage-token.conf <<'EOF'
[Service]
Environment=NAV_SYNC_MANAGE_TOKEN=请换成随机长串
EOF
chmod 600 /etc/systemd/system/nav-sync.service.d/manage-token.conf
systemctl daemon-reload && systemctl restart nav-sync
```

## GitHub 登录与密码找回

- 管理员在后台「GitHub 登录」页填写 GitHub OAuth App 的 Client ID、Client Secret 和回调地址（默认 `https://guide.szjmhxd.online/api/nav/auth/github/callback`），启用后导航页与管理员登录页会显示「使用 GitHub 登录」。
- GitHub 只用于**已绑定账号**登录，不开放公开注册；未绑定的 GitHub 账号会被拒绝。
- 已登录用户可在导航页「账户与同步」中绑定/查看自己的 GitHub；管理员也可在后台「GitHub 登录」页绑定当前管理员账号，并在账号列表解除绑定。
- **密码找回**：绑定 GitHub 后，用 GitHub 登录可直接设置新密码；只使用密码且未绑定 GitHub 的账号仍由管理员在后台重置或服务器 CLI `set-password` 处理。未绑定 GitHub 的账号无法自助找回密码。

## 管理员每日轮换密码与密码生成页

### 规则

- **默认规则**：`{project}-{hash}`，项目标识默认 `guide`；密码生成页只需填写**项目、密钥、用户名**，日期作为隐藏变量自动使用北京时间（UTC+8）当天，每天 0 点自动变成新密码。只影响启用了每日轮换的管理员，普通账号始终用静态密码。
- 管理员可在后台「每日密码」页修改项目标识、规则模板并保存；规则支持变量（其他字符按普通文本原样拼入）：
  - `{project}`：小写项目标识（后台可配置，默认 `guide`）
  - `{key}` / `{seed}`：密钥原文（服务端不保存密钥，生成页填写）
  - `{username}`：小写用户名
  - `{date}` / `{yyyymmdd}`：隐藏的北京时间当天 `YYYYMMDD`
  - `{yyyy}`、`{mm}`、`{dd}`：年、月、日
  - `{hash}`：24 位校验段——`material = "nav-sync-daily-v3|项目|小写用户名|YYYY-MM-DD|规则模板"`，`dk = PBKDF2-HMAC-SHA256(密钥, material, 10000 轮, 输出 15 字节)`，编码为 Crockford Base32（字母表 `0123456789abcdefghjkmnpqrstvwxyz`），每 4 位用 `-` 分组。
- 规则与项目标识会通过 `GET /api/nav/passgen/rule` 提供给密码生成页，**不要把固定秘密直接写进规则**；需要秘密时请使用 `{key}` 或 `{hash}`。包含 `{key}`、`{seed}` 或 `{hash}` 的规则需要至少 8 位密钥，密钥只在本机输入，不落库、不回显。
- 服务端按规则与当前项目标识**预生成**未来 N 天（默认 365，最大 3660）每天的随机盐哈希存入 `daily_passwords` 表，不保存密钥、不保存明文密码。管理后台保存项目、规则变更（或填写了密钥）时，会自动为已启用每日轮换的管理员按配置的 `days` 重算日历；若新规则需要密钥而未填写会拒绝保存。启用后该管理员的静态密码失效，只接受当天（北京时间）的每日密码。
- 测试向量：项目 `guide`、密钥 `test-seed-123456`、用户名 `admin`、日期 `2026-12-28`，规则 `{project}-{hash}` → `guide-9zyq-82mn-m7v0-mf6s-wp50-1zs4`；规则 `{date}-{hash}` → `20261228-37p4-1dtv-4ty3-tj4g-ya5m-77kg`。

### 启用方式（服务器 CLI）

```bash
# 交互输入密钥（默认规则需要 {key}/{hash}），为今天起 365 天生成每日密码哈希
python3 /opt/nav-sync/nav_sync.py set-daily-password --db /var/lib/nav-sync/nav.db --username admin --days 365

# 也可以从环境变量读取密钥（注意别留在 shell history）
NAV_SYNC_DAILY_SEED='你的密钥' python3 /opt/nav-sync/nav_sync.py set-daily-password --db /var/lib/nav-sync/nav.db --username admin --days 365

# 核对某天密码（不写库；规则从数据库读取）
python3 /opt/nav-sync/nav_sync.py daily-password --db /var/lib/nav-sync/nav.db --username admin --day 2026-12-28

# 关闭每日轮换、改回静态密码（推荐在后台重置密码，或 CLI）
python3 /opt/nav-sync/nav_sync.py set-password --db /var/lib/nav-sync/nav.db --username admin
python3 /opt/nav-sync/nav_sync.py clear-daily-password --db /var/lib/nav-sync/nav.db --username admin
```

- 启用后旧会话会被注销；管理后台账号列表会给启用了每日轮换的管理员显示「每日密码」徽标，后台「每日密码」页可编辑项目、规则并实时预览示例。
- 登录前打开 `https://guide.szjmhxd.online/api/nav/passgen`（页面会读取当前规则与项目）：只需填写项目、密钥和用户名，日期按北京时间当天自动作为隐藏变量参与计算，页面不显示日期且无需手动选择。页面在本机计算，不发送项目/密钥/用户名；`{hash}` 需要 HTTPS 或 localhost 的 Web Crypto。独立生成页代码也存放在私有仓库 `szjmhxd/guide-passgen`。
- 密钥丢失、日历天数用完或忘记密码：执行 `set-password` 改回静态密码，或重新 `set-daily-password` 生成新日历。
- 从旧版规则升级：旧版本预生成的日历仍是旧规则哈希，升级后请重新执行一次 `set-daily-password`（或后台保存项目/规则并填密钥）刷新日历。

## 在阿里云 1Panel 服务器上安装 / 升级

前提：服务器上已有 1Panel 自带的 OpenResty 容器（或本机 nginx/openresty），站点 `guide.szjmhxd.online` 的首页位于 `/opt/1panel/www/sites/guide.szjmhxd.online/index/index.html`。

1. 本地把 `tools/unused-page/nav-sync/` 下的 **`nav_sync.py`、`install.py`、`admin.html`、`passgen.html`、`poetry_corpus.json`** 上传到服务器同一目录（如 `/root/nav-sync/`）；需要重新生成语料时再上传 `import_poetry.py`。
2. 先看计划（不改动任何文件）：
   ```bash
   cd /root/nav-sync
   python3 install.py --dry-run
   ```
3. 正式安装或升级（root 执行）：
   ```bash
   python3 install.py --user admin
   ```
   脚本会：
   - 复制 `nav_sync.py`、`admin.html`、`passgen.html`、`poetry_corpus.json`（存在时连同 `import_poetry.py`）到 `/opt/nav-sync/`；
   - 写入 `/etc/systemd/system/nav-sync.service` 并重启，监听 `127.0.0.1:18960`；
   - 初始化 `/var/lib/nav-sync/nav.db`（自动建 `daily_passwords` 表）；首次运行交互式设置 `admin` 的密码（至少 8 位），也可提前设 `NAV_SYNC_PASSWORD` 环境变量；已有账号时保留原密码；v1 旧库自动迁移；
   - 在所有 `server_name` 包含 `guide.szjmhxd.online` 的 OpenResty server 块里注入（或复用已有的）`location ^~ /api/nav/ { proxy_pass http://127.0.0.1:18960; ... }`；
   - 执行 `nginx -t && nginx -s reload`，失败会自动回滚配置。修改前的配置备份在 `/opt/nav-sync/backups/<时间戳>/`。

   可用参数：`--domain`、`--port`、`--user`、`--conf-dir`、`--install-dir`、`--data-dir`。
4. **可选：出站代理**。若服务器访问 Wallhaven / Bing 等境外图源慢或超时，可给 `nav-sync.service` 的 `[Service]` 增加 `Environment=NAV_SYNC_PROXY=http://127.0.0.1:7890`（换成实际代理地址），然后 `systemctl daemon-reload && systemctl restart nav-sync`。不设置时直连；某来源失败会自动回退 Bing 或内置场景，不影响导航页使用。nekos.best 与自定义接口也可复用同一代理。
5. 验证：
   ```bash
   curl -s http://127.0.0.1:18960/api/nav/status
   curl -s https://guide.szjmhxd.online/api/nav/status
   curl -s https://guide.szjmhxd.online/api/nav/config
   curl -s https://guide.szjmhxd.online/api/nav/sentence | head -c 300
   ```
   `status` 应返回 `{"ok":true,"service":"nav-sync","hasUsers":true}`；`sentence` 默认返回 `provider:"corpus"` 的诗词。
6. 把新版 `index.html` 上传覆盖 `/opt/1panel/www/sites/guide.szjmhxd.online/index/index.html`。刷新页面，右上角出现「登录」，登录后即开始同步；管理员账号在账户面板里会看到「打开管理后台」。
7. 管理后台地址：`https://guide.szjmhxd.online/api/nav/admin`（管理员登录）；每日密码生成页：`https://guide.szjmhxd.online/api/nav/passgen`。
8. 升级到 v3 后，在管理后台「每日一句」确认来源为「国风大语料」并保存（默认已是 corpus）；如需管理员每日轮换密码，按上节 CLI 启用。

> 已部署过同步服务时：只改前端通常只需覆盖 `index.html`；后端升级需要重新上传上述文件并重跑 `install.py`（幂等，不会重复注入 OpenResty 配置，也会保留已有账号、密码和配置）。旧版本没有 `poetry_corpus.json` 时大语料来源不可用，补上传后重跑安装或直接复制到 `/opt/nav-sync/` 即可。

## 账号管理

推荐在管理后台「账号管理」里操作，也可以在服务器用 CLI（适合忘记管理员密码时）：

```bash
# 查看账号与角色
python3 /opt/nav-sync/nav_sync.py list-users --db /var/lib/nav-sync/nav.db

# 新增账号（密码读 NAV_SYNC_PASSWORD 或交互输入；--admin 创建为管理员）
python3 /opt/nav-sync/nav_sync.py add-user --db /var/lib/nav-sync/nav.db --username alice --admin

# 修改密码（同时使该账号所有已登录会话失效；会关闭该账号的每日轮换）
python3 /opt/nav-sync/nav_sync.py set-password --db /var/lib/nav-sync/nav.db --username admin

# 调整角色（admin / user）
python3 /opt/nav-sync/nav_sync.py set-role --db /var/lib/nav-sync/nav.db --username alice --role admin
```

> 当前只支持管理员在后台创建账号（邀请制），没有开放公开注册。

## 本地预览与联调（Windows/Linux 均可）

```bash
# 1. 创建管理员测试账号
NAV_SYNC_PASSWORD=testpass123 python nav_sync.py add-user --db nav_test.db --username admin --admin

# 2. 同源启动：同时托管静态页面、passgen 页与 /api/nav 接口
python nav_sync.py serve --host 127.0.0.1 --port 8765 --db nav_test.db --static-dir ..

# 3. 打开导航页、管理后台与密码生成页
#    http://127.0.0.1:8765/
#    http://127.0.0.1:8765/api/nav/admin
#    http://127.0.0.1:8765/api/nav/passgen
```

`--static-dir` 仅为本地预览用；生产环境由 OpenResty 托管静态页、只反代 `/api/nav/`。本地需要测试 Wallhaven/Bing 时可设置 `NAV_SYNC_PROXY=http://127.0.0.1:7897` 再启动。

## 日志与排查

```bash
journalctl -u nav-sync -n 100 --no-pager -f
systemctl status nav-sync --no-pager
docker exec <openresty容器名> nginx -t
```

- 页面提示「未检测到同步服务」：先确认 `/api/nav/status` 能否从公网访问；再确认 OpenResty 的 server 块里已注入 location，并已 reload。
- 登录接口返回 429：等待 5 分钟，或重启 `nav-sync` 会清空内存中的失败计数（数据库不影响）。
- 登录返回 `account_disabled`：该账号已被管理员停用，在后台启用即可。
- 管理员登录 401：确认已用 `/api/nav/passgen` 生成**当天北京时间**的密码；若忘记种子或日历过期，用 `set-password` 或重新 `set-daily-password`。
- 每日一句返回 502：服务器访问不到所配置的上游接口（如 `v1.hitokoto.cn`），可在后台「每日一句」点「测试并获取一条」查看详情；也可换用自部署实例或改回国风大语料/内置古诗词库。若语料提示不存在，确认 `/opt/nav-sync/poetry_corpus.json` 已上传（或设置 `NAV_SYNC_CORPUS`）。
- Wallhaven 返回 502/超时：服务器到 `wallhaven.cc` 网络不通，可配置 `NAV_SYNC_PROXY`；导航页会自动回退 Bing 日图。
- nekos / 自定义壁纸返回 502：nekos.best 要求合法的 User-Agent 且部分网络环境受限，可配置 `NAV_SYNC_PROXY`；图片通过 `/api/nav/wallpaper/img` 同源代理返回，若图片加载失败仍会回退 Bing。
- Bing 壁纸返回 502：服务器无法访问 `www.bing.com`，前端会自动回退到内置中国画场景，不影响页面使用。
- Cookie 未保存：确认通过 HTTPS 访问 `guide.szjmhxd.online`，反向代理已传 `X-Forwarded-Proto`（安装脚本已写入）。

## 卸载

1. 从站点配置中删除 `# nav-sync: 导航页账户与配置同步` 注释开头的那段 `location ^~ /api/nav/ { ... }`（或从备份恢复），然后 `nginx -t && nginx -s reload`。
2. ```bash
   systemctl disable --now nav-sync
   rm -f /etc/systemd/system/nav-sync.service
   systemctl daemon-reload
   ```
3. 如不再需要账号数据：`rm -rf /opt/nav-sync /var/lib/nav-sync`。前端页面无需修改，未检测到服务时会自动退回「仅本机」模式并使用内置古诗词背景。