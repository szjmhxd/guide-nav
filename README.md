# 十早九木 · 导航页

个人导航起始页（https://guide.szjmhxd.online）及其账号同步/管理后台服务。

## 目录结构

- `page.template.html`：导航页前端模板（单文件、无外部依赖，Apple 风格界面）
- `build.mjs`：把模板、站点图标与内置诗词数据合成为 `index.html`
- `index.html`：构建产物，直接部署到站点首页
- `data/poems.json`：内置 72 首精选古诗词与场景/中国画配色
- `icons/`：站点图标资源
- `nav-sync/`：账号同步、管理后台、诗词大语料、壁纸代理与每日密码服务
  - `nav_sync.py`：Python 3 标准库后端（`/api/nav/*`）
  - `admin.html`：管理员后台（账号、搜索推广、每日一句、每日密码、分类壁纸）
  - `passgen.html`：每日密码生成器（填写项目、密钥、用户名，隐藏日期按北京时间自动计算；独立私有仓库 `szjmhxd/guide-passgen`）
  - `poetry_corpus.json` / `import_poetry.py`：从 `byj233/ChinesePoetryLibrary` 整理的古诗词语料与导入脚本
  - `install.py`：阿里云 1Panel 服务器安装/升级脚本
  - `README.md`：接口、部署与每日密码规则说明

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

部署与接口细节见 [`nav-sync/README.md`](nav-sync/README.md)。