# 十早九木 · 导航页

个人导航起始页（https://guide.szjmhxd.online）及其账号同步、古诗词/一言、壁纸匹配、每日密码与管理后台服务。

- 开源地址：https://github.com/szjmhxd/guide-nav
- 每日密码生成器（独立仓库）：https://github.com/szjmhxd/guide-passgen

## 目录结构

- `page.template.html`：导航页前端模板（单文件、无外部依赖，Apple 风格界面）
- `build.mjs`：把模板、站点图标与内置诗词数据合成为 `index.html`
- `index.html`：构建产物，直接部署到站点首页
- `data/poems.json`：内置 72 首精选古诗词与场景/中国画配色
- `icons/`：站点图标资源
- `nav-sync/`：账号同步、管理后台、诗词大语料、壁纸代理与每日密码服务
  - `nav_sync.py`：Python 3 标准库后端（`/api/nav/*`）
  - `admin.html`：管理员后台（账号、搜索推广、每日一句、每日密码、分类壁纸、GitHub 登录）
  - `passgen.html`：每日密码生成器（填写项目、密钥、用户名，隐藏日期按北京时间自动计算；独立仓库 `szjmhxd/guide-passgen`）
  - `poetry_corpus.json` / `import_poetry.py`：从 `byj233/ChinesePoetryLibrary` 整理的古诗词语料与导入脚本
  - `install.py`：阿里云 1Panel 服务器安装/升级脚本
  - `README.md`：接口、部署与每日密码规则说明

## 功能概览

- 文字来源：古诗词（全部 / 仅背景适配）或一言（游戏 / 动漫 / 电影 / 歌曲）。
- 图片来源：自动匹配（管理员壁纸库 / Wallhaven / nekos.best / 自定义接口，保底 Bing 每日壁纸或自定义轮换）、Bing 每日壁纸、自定义轮换。
- 配色：只有「诗词 + 自动匹配管理员壁纸库并命中诗词标签」时显示中国传统色方案。
- 账号：密码登录或 GitHub OAuth 登录/绑定；管理员支持每日轮换密码；每日密码服务可通过内部接口修改其他服务密码。
- 每次刷新和点「换一句」都会随机更换诗词与图片。

## 数据来源与代码参考声明

本项目为个人学习与自用项目，代码以 MIT 协议开源；以下第三方数据、接口与设计参考的版权归各自作者所有，本项目仅做整理、调用或风格借鉴：

- **古诗词大语料**：整理自 [`byj233/ChinesePoetryLibrary`](https://github.com/byj233/ChinesePoetryLibrary)，原数据集自带 AI 题材标签；`nav-sync/import_poetry.py` 做了过滤、场景映射与配色标注。数据版权归原仓库/原作者，如原仓库有单独许可请以原仓库为准。
- **内置精选诗词**：72 首公版古诗词，选自唐诗宋词，由项目自行整理场景与配色。
- **一言**：默认使用 [Hitokoto 一言](https://hitokoto.cn/) 官方接口 `https://v1.hitokoto.cn/`（接口规范参考 [hitokoto-osc](https://github.com/hitokoto-osc) 开源实现）。
- **今日诗词**：接口 `https://v2.jinrishici.com/sentence`，版权归今日诗词所有。
- **Bing 每日壁纸**：通过 Bing 壁纸接口获取，图片版权归 Microsoft/Bing 及原作者所有。
- **Wallhaven**：通过 [Wallhaven API](https://wallhaven.cc/help/api) 检索，图片版权归 Wallhaven 及上传者所有；用户可填写自己的 API Key。
- **nekos.best**：通过 [nekos.best API v2](https://nekos.best/) 获取，图片版权归 nekos.best 及原作者所有。
- **界面与交互参考**：整体遵循 Apple Human Interface Guidelines（系统字体、语义色、44px 触控目标）；起始页布局与视觉风格参考了常见导航起始页/古诗词起始页产品形态。
- **第三方图标**：`icons/` 下为各服务/站点图标，版权归对应品牌所有，仅用于个人导航入口展示。

如您是权利人并认为本项目使用方式不当，请通过仓库 Issue 联系删除或调整。

## 本地构建与预览

```bash
# 生成 index.html
node build.mjs

# 同时托管导航页与 /api/nav 接口（需要 Python 3）
python nav-sync/nav_sync.py serve --host 127.0.0.1 --port 8765 --static-dir .
```

- 导航页：http://127.0.0.1:8765/
- 管理后台：http://127.0.0.1:8765/api/nav/admin
- 每日密码生成页：http://127.0.0.1:8765/api/nav/passgen

部署、接口与 GitHub OAuth 绑定说明见 [`nav-sync/README.md`](nav-sync/README.md)。

## 许可证

代码部分采用 [MIT License](LICENSE)。第三方数据、接口与图标不包含在 MIT 授权范围内，详见上方「数据来源与代码参考声明」。