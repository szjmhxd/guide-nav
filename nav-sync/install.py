#!/usr/bin/env python3
"""在阿里云 1Panel OpenResty 服务器上安装导航页账号同步服务（nav-sync）。

用法：把本目录文件（nav_sync.py、install.py、admin.html、passgen.html、poetry_corpus.json，可选 import_poetry.py）上传到服务器后执行：
    python3 install.py --user admin
先看计划可加 --dry-run。
"""
import argparse
import datetime
import getpass
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

DEFAULT_DOMAIN = "guide.szjmhxd.online"
DEFAULT_PORT = 18960
DEFAULT_INSTALL_DIR = "/opt/nav-sync"
DEFAULT_DATA_DIR = "/var/lib/nav-sync"
SERVICE_NAME = "nav-sync"
MARKER = "nav-sync: 导航页账户与配置同步"
LOCATION_TEMPLATE = """    # {marker}（自动注入，可重复运行）
    location ^~ /api/nav/ {{
        proxy_pass http://127.0.0.1:{port};
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 30s;
        client_max_body_size 12m;
    }}"""

UNIT_TEMPLATE = """[Unit]
Description=Navigation page account and prefs sync API (nav-sync)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/usr/bin/python3 {install_dir}/nav_sync.py serve --host 127.0.0.1 --port {port} --db {db} --secure-cookie
Restart=on-failure
RestartSec=2
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ProtectHome=true
ProtectKernelTunables=true
ProtectControlGroups=true
RestrictSUIDSGID=true

[Install]
WantedBy=multi-user.target
"""


def say(msg=""):
    print(msg, flush=True)


def run(cmd, **kwargs):
    kwargs.setdefault("stdout", subprocess.PIPE)
    kwargs.setdefault("stderr", subprocess.STDOUT)
    kwargs.setdefault("text", True)
    return subprocess.run(cmd, **kwargs)


def find_conf_dir(override=None):
    if override and Path(override).is_dir():
        return Path(override)
    env = os.environ.get("OPENRESTY_CONF_DIR")
    if env and Path(env).is_dir():
        return Path(env)
    for preferred in ("/opt/1panel/www/conf.d", "/www/conf.d"):
        if Path(preferred).is_dir() and any(Path(preferred).glob("*.conf")):
            return Path(preferred)
    roots = ["/opt/1panel", "/usr/local/openresty", "/www/server/nginx", "/etc/nginx"]
    for root in roots:
        p = Path(root)
        if not p.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            if Path(dirpath).name == "conf.d" and any(f.endswith(".conf") for f in filenames):
                return Path(dirpath)
    return None


def http_get_json(url, timeout=3):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
        return json.loads(raw)


def status_ok(port):
    try:
        data = http_get_json(f"http://127.0.0.1:{port}/api/nav/status")
        return bool(data.get("ok") and data.get("service") == "nav-sync")
    except Exception:
        return False


def port_free(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.6)
    try:
        return s.connect_ex(("127.0.0.1", port)) != 0
    finally:
        s.close()


# ---------- 解析并注入 OpenResty 配置（也可单独 import 测试） ----------

def server_blocks(text):
    """返回所有顶层 server { ... } 的 (关键字位置, 开括号位置, 闭括号位置)。"""
    blocks = []
    for m in re.finditer(r"\bserver\s*\{", text):
        open_idx = text.find("{", m.start())
        depth = 0
        i = open_idx
        quote = None
        while i < len(text):
            ch = text[i]
            if quote:
                if ch == "\\":
                    i += 2
                    continue
                if ch == quote:
                    quote = None
            elif ch in ('"', "'"):
                quote = ch
            elif ch == "#":
                j = text.find("\n", i)
                i = len(text) if j < 0 else j
                continue
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    blocks.append((m.start(), open_idx, i))
                    break
            i += 1
    return blocks


def server_names_in(text, start, end):
    names = set()
    for m in re.finditer(r"^\s*server_name\s+([^;]+);", text[start:end], re.M):
        names.update(m.group(1).split())
    return names


def inject_location(text, domain, port, marker=MARKER):
    if "location ^~ /api/nav/" in text:
        return text, False
    matches = []
    for start, open_idx, close_idx in server_blocks(text):
        if domain in server_names_in(text, open_idx + 1, close_idx):
            matches.append(close_idx)
    if not matches:
        return text, False
    snippet = LOCATION_TEMPLATE.format(marker=marker, port=port)
    for pos in sorted(set(matches), reverse=True):
        prefix = text[:pos].rstrip()
        suffix = text[pos:]
        text = prefix + "\n" + snippet + "\n" + suffix
    return text, True


# ---------- Nginx 容器 / 本机 ----------

def find_nginx_container():
    try:
        out = run(["docker", "ps", "--format", "{{.Names}}"])
    except Exception:
        return None
    if out.returncode != 0:
        return None
    names = out.stdout.split()
    for n in names:
        if "openresty" in n.lower():
            return n
    for n in names:
        if "nginx" in n.lower():
            return n
    return None


def nginx_test_and_reload(container):
    def cmds_for(verb):
        if container:
            pairs = []
            for bin_name in ("nginx", "openresty"):
                if verb == "test":
                    pairs.append(["docker", "exec", container, bin_name, "-t"])
                else:
                    pairs.append(["docker", "exec", container, bin_name, "-s", "reload"])
            return pairs
        pairs = []
        for bin_name in ("nginx", "openresty"):
            if verb == "test":
                pairs.append([bin_name, "-t"])
            else:
                pairs.append([bin_name, "-s", "reload"])
        return pairs

    last = None
    used = None
    for cmd in cmds_for("test"):
        try:
            r = run(cmd)
        except FileNotFoundError:
            continue
        last = r
        if r.returncode == 0:
            used = cmd[3] if container else cmd[0]
            break
    if not used:
        output = last.stdout if last else "未找到 nginx/openresty 可执行文件"
        return False, None, output
    reload_cmd = (
        ["docker", "exec", container, used, "-s", "reload"]
        if container
        else [used, "-s", "reload"]
    )
    rr = run(reload_cmd)
    if rr.returncode != 0:
        return False, used, rr.stdout
    return True, used, last.stdout


def install_service(script_path, install_dir, data_dir, port):
    install_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(data_dir, 0o700)
    except OSError:
        pass
    dst_script = install_dir / "nav_sync.py"
    shutil.copy2(script_path, dst_script)
    os.chmod(dst_script, 0o755)
    for name in ("admin.html", "passgen.html"):
        src = script_path.parent / name
        if not src.is_file():
            raise RuntimeError(f"缺少页面文件 {name}，请与 nav_sync.py 一起上传")
        dst = install_dir / name
        shutil.copy2(src, dst)
        os.chmod(dst, 0o644)
    for name in ("poetry_corpus.json", "import_poetry.py"):
        src = script_path.parent / name
        if src.is_file():
            dst = install_dir / name
            shutil.copy2(src, dst)
            os.chmod(dst, 0o644)
        elif name == "poetry_corpus.json":
            say("提示：未找到 poetry_corpus.json，国风大语料来源将不可用（仍可使用内置 72 首/一言）")
    unit_path = Path("/etc/systemd/system") / f"{SERVICE_NAME}.service"
    unit_path.write_text(
        UNIT_TEMPLATE.format(install_dir=install_dir, port=port, db=data_dir / "nav.db"),
        encoding="utf-8",
    )
    r = run(["systemctl", "daemon-reload"])
    if r.returncode != 0:
        raise RuntimeError("systemctl daemon-reload 失败：" + r.stdout)
    r = run(["systemctl", "enable", SERVICE_NAME])
    if r.returncode != 0:
        raise RuntimeError("systemctl enable 失败：" + r.stdout)
    r = run(["systemctl", "restart", SERVICE_NAME])
    if r.returncode != 0:
        raise RuntimeError("systemctl restart 失败：" + r.stdout)
    for _ in range(25):
        if status_ok(port):
            return dst_script, unit_path
        time.sleep(0.25)
    r = run(["systemctl", "status", SERVICE_NAME, "--no-pager", "-l"])
    raise RuntimeError("nav-sync 未能在 6 秒内就绪：\n" + r.stdout)


def ensure_user(nav_sync_py, db_path, username):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(db_path.parent, 0o700)
    except OSError:
        pass
    r = run([sys.executable, str(nav_sync_py), "list-users", "--db", str(db_path)])
    if r.returncode != 0:
        raise RuntimeError("查询用户失败：" + r.stdout)
    lines = [ln for ln in r.stdout.splitlines() if ln.strip() and not ln.startswith("暂无用户")]
    if lines:
        say(f"→ 已存在 {len(lines)} 个同步账号，保留原密码（修改：nav_sync.py set-password --username 用户名）")
        return
    password = os.environ.get("NAV_SYNC_PASSWORD", "")
    if not password:
        p1 = getpass.getpass(f"设置同步账号 {username} 的密码（至少 8 位）: ")
        if len(p1) < 8:
            raise RuntimeError("密码至少 8 位")
        p2 = getpass.getpass("再次输入密码: ")
        if p1 != p2:
            raise RuntimeError("两次输入的密码不一致")
        password = p1
    env = os.environ.copy()
    env["NAV_SYNC_PASSWORD"] = password
    r = run(
        [sys.executable, str(nav_sync_py), "add-user", "--db", str(db_path), "--username", username, "--admin"],
        env=env,
    )
    if r.returncode != 0:
        raise RuntimeError("创建账号失败：" + r.stdout)
    say(f"→ 已创建管理员账号：{username}")


def main():
    parser = argparse.ArgumentParser(description="安装导航页账号与配置同步服务 nav-sync")
    parser.add_argument("--domain", default=DEFAULT_DOMAIN)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--user", default="admin", help="首次安装时创建的同步用户名")
    parser.add_argument("--install-dir", default=DEFAULT_INSTALL_DIR)
    parser.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    parser.add_argument("--conf-dir", default=None, help="手动指定 OpenResty conf.d 目录")
    parser.add_argument("--dry-run", action="store_true", help="只展示计划，不修改任何文件/服务")
    args = parser.parse_args()

    here = Path(__file__).resolve().parent
    src_script = here / "nav_sync.py"
    if not src_script.is_file():
        raise SystemExit("找不到 nav_sync.py，请将 install.py 与 nav_sync.py、admin.html、passgen.html、poetry_corpus.json 放在同一目录后重试")

    conf_dir = find_conf_dir(args.conf_dir)
    if not conf_dir:
        raise SystemExit("未找到 OpenResty 的 conf.d 目录，可用 --conf-dir 指定")
    say(f"OpenResty 配置目录：{conf_dir}")

    candidates = list(sorted(conf_dir.glob("*.conf")))
    seen = set()
    matched = []
    for p in candidates:
        rp = str(p.resolve())
        if rp in seen:
            continue
        seen.add(rp)
        text = p.read_text(encoding="utf-8", errors="ignore")
        blocks = server_blocks(text)
        has = any(args.domain in server_names_in(text, o + 1, c) for _, o, c in blocks)
        if has:
            matched.append((p, text, "location ^~ /api/nav/" in text))
    if not matched:
        # 尝试递归与 1Panel 站点目录
        for p in list(sorted(conf_dir.rglob("*.conf"))) + [
            q for q in sorted(Path("/opt/1panel/www/sites").glob(f"*/{args.domain}*/*.conf"))
        ] if Path("/opt/1panel/www/sites").is_dir() else []:
            rp = str(p.resolve())
            if rp in seen or not p.is_file():
                continue
            seen.add(rp)
            text = p.read_text(encoding="utf-8", errors="ignore")
            blocks = server_blocks(text)
            if any(args.domain in server_names_in(text, o + 1, c) for _, o, c in blocks):
                matched.append((p, text, "location ^~ /api/nav/" in text))
    if not matched:
        raise SystemExit(f"未找到 server_name 包含 {args.domain} 的 OpenResty server 配置")

    say(f"找到 {len(matched)} 个站点配置：" + ", ".join(str(p) for p, _, _ in matched))
    for p, _, already in matched:
        say(f"  - {p}：{'已注入，跳过' if already else '将注入 /api/nav/ 反代'}")

    if args.dry_run:
        say("\n[dry-run] 将会：")
        say(f"  1. 安装 nav_sync.py、admin.html、passgen.html 与 poetry_corpus.json 到 {args.install_dir}/")
        say(f"  2. 写入 /etc/systemd/system/{SERVICE_NAME}.service 并监听 127.0.0.1:{args.port}")
        say(f"  3. 初始化数据库 {args.data_dir}/nav.db 并创建管理员账号 {args.user}")
        say("  4. 向上述站点 server 块注入 location ^~ /api/nav/ 反代，然后 nginx -t && reload")
        say("  （dry-run 不修改任何文件）")
        return

    if os.geteuid() != 0:
        raise SystemExit("请用 root 运行（例如 sudo python3 install.py）")

    unit_path = Path("/etc/systemd/system") / f"{SERVICE_NAME}.service"
    service_active = run(["systemctl", "is-active", SERVICE_NAME]).stdout.strip() == "active"
    if not service_active and not port_free(args.port):
        raise SystemExit(f"127.0.0.1:{args.port} 已被其他程序占用，请用 --port 指定其他端口")

    install_dir = Path(args.install_dir)
    data_dir = Path(args.data_dir)
    db_path = data_dir / "nav.db"
    say("\n1/3 安装并启动 nav-sync …")
    dst_script, unit_path = install_service(src_script, install_dir, data_dir, args.port)
    say("→ 服务已就绪：http://127.0.0.1:%d/api/nav/status" % args.port)

    say("2/3 检查同步账号 …")
    ensure_user(dst_script, db_path, args.user)

    say("3/3 注入 OpenResty 反代 …")
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = install_dir / "backups" / stamp
    changed_files = []
    try:
        for p, text, already in matched:
            if already:
                continue
            new_text, changed = inject_location(text, args.domain, args.port)
            if not changed:
                continue
            rel = str(p).lstrip("/")
            b = backup_dir / rel
            b.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, b)
            p.write_text(new_text, encoding="utf-8")
            changed_files.append((p, b))
            say(f"→ 已更新 {p}（备份：{b}）")
        container = find_nginx_container()
        ok, bin_used, output = nginx_test_and_reload(container)
        if not ok:
            raise RuntimeError(f"nginx -t / reload 失败，已回滚配置：\n{output}")
        say(f"→ OpenResty（{container or bin_used}）校验并重载成功")
    except Exception as exc:
        for p, b in changed_files:
            shutil.copy2(b, p)
        say(str(exc))
        raise SystemExit(1)

    say("\n完成。验证与使用：")
    say(f"  curl -s http://127.0.0.1:{args.port}/api/nav/status")
    say(f"  curl -s https://{args.domain}/api/nav/status")
    say(f"  查看日志：journalctl -u {SERVICE_NAME} -n 50 --no-pager")
    say(f"  改密码：python3 {install_dir}/nav_sync.py set-password --username {args.user}")
    say(f"  启用每日密码：python3 {install_dir}/nav_sync.py set-daily-password --username {args.user} --days 365")
    say(f"  每日密码生成页：https://{args.domain}/api/nav/passgen")
    say("  然后把新版 index.html 上传覆盖站点首页，点击右上角「登录」即可。")


if __name__ == "__main__":
    main()