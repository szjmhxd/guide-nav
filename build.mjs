// 生成域名导航起始页（单文件，图标以 base64 内嵌，除 Umami 外无外部请求）
// 用法：node tools/unused-page/build.mjs
// 图标源文件在 tools/unused-page/icons/，导航项改下面 NAV 数组，页面结构改 page.template.html
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const dir = path.dirname(fileURLToPath(import.meta.url));
const iconDir = path.join(dir, 'icons');

function dataUri(file) {
  if (file.startsWith('data:')) return file;
  const p = path.join(iconDir, file);
  const buf = fs.readFileSync(p);
  const ext = path.extname(file).toLowerCase();
  const mime = ext === '.svg' ? 'image/svg+xml' : 'image/png';
  return `data:${mime};base64,${buf.toString('base64')}`;
}

const BUS_EMOJI = "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Ctext y='52' font-size='52'%3E%F0%9F%9A%8C%3C/text%3E%3C/svg%3E";
const KEY_EMOJI = "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Ctext y='52' font-size='52'%3E%F0%9F%94%90%3C/text%3E%3C/svg%3E";

const UMAMI_SCRIPT = 'https://umami.szjmhxd.online/script.js';
const UMAMI_WEBSITE_ID = 'd57a288f-c840-4c32-a6a4-9b4f0ba65623'; // Umami「guide_导航页」

const NAV = [
  { name: '博客', desc: 'blog.szjmhxd.online', url: 'https://blog.szjmhxd.online/', icon: 'blog.png' },
  { name: '每日密码', desc: 'guide.szjmhxd.online · 管理员每日密码生成器', url: 'https://guide.szjmhxd.online/api/nav/passgen', icon: KEY_EMOJI },
  { name: '访问统计', desc: 'umami.szjmhxd.online · Umami 面板', url: 'https://umami.szjmhxd.online/', icon: 'umami.png' },
  { name: '公交查询', desc: 'bus.szjmhxd.online · 车来了实时公交', url: 'https://bus.szjmhxd.online/', icon: BUS_EMOJI },
  { name: '掌机模拟器', desc: 'romm.szjmhxd.online · RomM', url: 'https://romm.szjmhxd.online/', icon: 'romm.png' },
  { name: '道理鱼音乐', desc: 'daoliyu.szjmhxd.online', url: 'https://daoliyu.szjmhxd.online/', icon: 'daoliyu.png' },
  { name: 'NPS 管理面板', desc: 'nps.szjmhxd.online · 内网穿透', url: 'https://nps.szjmhxd.online/', icon: 'nps.svg' },
  { name: '摸鱼薪资计算器', desc: 'moyu.szjmhxd.online', url: 'https://moyu.szjmhxd.online/', icon: 'moyu.svg', mono: true },
  { name: 'RustDesk 管理面板', desc: 'rustdesk.szjmhxd.online · RD Panel', url: 'https://rustdesk.szjmhxd.online/', icon: 'rustdesk.svg' },
  { name: '飞牛管理面板', desc: 'fn.szjmhxd.online · fnOS', url: 'https://fn.szjmhxd.online/', icon: 'fn.png' },
  { name: '1Panel 管理面板', desc: '1panel.szjmhxd.online', url: 'https://1panel.szjmhxd.online/', icon: '1panel.png' },
  { name: '博客 · 海外线路', desc: 'szjmhxd.github.io · GitHub Pages', url: 'https://szjmhxd.github.io/', icon: 'blog.png' },
];

const navData = NAV.map((n, i) => ({
  id: `site-${i}`,
  name: n.name,
  desc: n.desc,
  url: n.url,
  icon: dataUri(n.icon),
  mono: Boolean(n.mono),
}));

// 自建精选古诗词库：诗句 / 作者 / 篇名 / 朝代 / 中国画配色 / 程序化背景场景
const poemsPath = path.join(dir, 'data', 'poems.json');
const poemData = JSON.parse(fs.readFileSync(poemsPath, 'utf8'));
const SCENES = ['mountain', 'river', 'bamboo', 'blossom', 'lotus', 'moon', 'snow', 'waterfall', 'willow', 'rain', 'autumn', 'spring'];
for (const [i, poem] of poemData.entries()) {
  for (const key of ['q', 'a', 't', 'd', 'c', 's']) {
    if (typeof poem[key] !== 'string' || !poem[key].trim()) {
      throw new Error(`poems.json 第 ${i + 1} 条缺少字段 ${key}`);
    }
  }
  if (!SCENES.includes(poem.s)) {
    throw new Error(`poems.json 第 ${i + 1} 条场景未知：${poem.s}`);
  }
}

const template = fs.readFileSync(path.join(dir, 'page.template.html'), 'utf8');
const html = template
  .replaceAll('__UMAMI_SCRIPT__', UMAMI_SCRIPT)
  .replaceAll('__UMAMI_WEBSITE_ID__', UMAMI_WEBSITE_ID)
  .replaceAll('__NAV_JSON__', JSON.stringify(navData).replace(/</g, '\\u003c'))
  .replaceAll('__POEMS_JSON__', JSON.stringify(poemData).replace(/</g, '\\u003c'));

fs.writeFileSync(path.join(dir, 'index.html'), html);
console.log('index.html 已生成，', html.length, '字符');