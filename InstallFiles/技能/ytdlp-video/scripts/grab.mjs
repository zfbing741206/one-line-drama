#!/usr/bin/env bun
// ytdlp-video grabber — YouTube -> local file, deno JS runtime, ffmpeg-safe.
// usage: bun grab.mjs <URL> [--outdir DIR] [--height N] [--audio-only] [--keep-split] [--no-merge]
import { spawnSync } from 'node:child_process';
import { mkdirSync, readdirSync, statSync, writeFileSync, appendFileSync, existsSync } from 'node:fs';
import { join, resolve } from 'node:path';

const argv = process.argv.slice(2);
const url = argv.find(a => !a.startsWith('--'));
if (!url || !/^(https?:\/\/)?(www\.)?(youtube\.com|youtu\.be)\//i.test(url)) {
  console.error('usage: bun grab.mjs <youtube-url> [--outdir DIR] [--height N] [--audio-only] [--keep-split] [--no-merge]');
  process.exit(2);
}
const flag = (n) => argv.includes('--' + n);
const opt = (n) => { const i = argv.indexOf('--' + n); return i >= 0 ? argv[i + 1] : undefined; };
const outdir = resolve(opt('outdir') || 'ytdlp_test');
const height = opt('height') ? parseInt(opt('height'), 10) : null;
const audioOnly = flag('audio-only');
const keepSplit = flag('keep-split');
const noMerge = flag('no-merge');
mkdirSync(outdir, { recursive: true });

const log = (m) => console.log(m);

function run(cmd, args, logFile) {
  const r = spawnSync(cmd, args, { encoding: 'utf-8', maxBuffer: 64 * 1024 * 1024 });
  const out = (r.stdout || '') + '\n' + (r.stderr || '');
  if (logFile) appendFileSync(logFile, `\n$ ${cmd} ${args.join(' ')}\n${out}\n[exit ${r.status}]\n`);
  return { status: r.status, out };
}

function resolveTool(name, envKey) {
  const envp = envKey ? process.env[envKey] : '';
  if (envp && existsSync(envp)) return envp;
  const w = spawnSync(name, ['--version'], { encoding: 'utf-8' });
  if (w.status === 0) return name;
  return null;
}

// ---- 0. tool availability -------------------------------------------------
const ytdlp = resolveTool('yt-dlp', 'YTDLP_BIN');
let jsRuntime = null;
let jsRuntimeArg = null;
for (const t of [
  ['deno', 'DENO_BIN'],
  ['bun', 'BUN_BIN'],
  ['node', 'NODE_BIN'],
]) {
  const p = resolveTool(t[0], t[1]);
  if (p) {
    jsRuntime = t[0];
    jsRuntimeArg = (p === t[0]) ? t[0] : `${t[0]}:${p}`;
    break;
  }
}
if (!ytdlp) {
  log('✗ yt-dlp 不可用。请先安装 github:yt-dlp/yt-dlp，或设置 YTDLP_BIN');
  process.exit(3);
}
if (!jsRuntime) {
  log('✗ 未找到 deno / bun / node。YouTube 需要 JS 运行时绕过机器人检测。');
  process.exit(3);
}
log(`JS 运行时: ${jsRuntimeArg}`);
// ffmpeg: real probe — the mise conda shim may exist but die with a DLL error.
let ffmpegOk = false;
{
  const w = spawnSync('ffmpeg', ['-version'], { encoding: 'utf-8' });
  ffmpegOk = w.status === 0 && /ffmpeg version/i.test(w.stdout || '');
}
log(`ffmpeg 可用: ${ffmpegOk ? '是' : '否（将按缺 ffmpeg 策略处理）'}`);

// ---- 1. metadata probe (early bot-check / URL validation) ------------------
const probe = run(ytdlp, ['--js-runtimes', jsRuntimeArg, '--no-playlist', '--skip-download',
  '--print', '%(id)s\t%(title)s\t%(duration_string)s\t%(height)s', url]);
if (probe.status !== 0) {
  const bot = /not a bot|Sign in/i.test(probe.out);
  log(`✗ 元数据获取失败${bot ? '（疑似 bot 拦截，确认 deno 已安装且命令带 --js-runtimes deno）' : ''}`);
  log(probe.out.split('\n').slice(-12).join('\n'));
  process.exit(1);
}
const meta = probe.out.trim().split('\n').pop().split('\t');
const [vid, title, dur, h] = meta;
const logFile = join(outdir, `ytdlp_${vid}.log`);
writeFileSync(logFile, `# yt-dlp grab ${new Date().toISOString()}\n# ${url}\n`);
log(`视频: ${title}\n时长: ${dur} | 最高约 ${h}p | id=${vid}\n日志: ${logFile}`);

// ---- 2. download -----------------------------------------------------------
// modes: merge  = 分离流+本地合并(需真 ffmpeg)
//        audio  = 只下最佳音频流(天然单文件)
//        single = 单文件混流 -f b (老视频才有; 新视频常常没有!)
//        split  = 分离流不合并, 交回手动合成命令
function dlArgs(mode) {
  const a = ['--js-runtimes', jsRuntimeArg, '--no-playlist', '-c', '--retries', '5', '--fragment-retries', '5'];
  if (mode === 'audio') a.push('-f', 'bestaudio[ext=m4a]/bestaudio/best');
  else if (mode === 'merge') a.push('-f', height ? `bv*[height<=${height}]+ba/b[height<=${height}]/b` : 'bv*+ba/b', '--merge-output-format', 'mp4');
  else if (mode === 'split') a.push('-f', height ? `bv*[height<=${height}]+ba/bv*` : 'bv*+ba');
  else a.push('-f', height ? `b[height<=${height}]/b` : 'b');
  a.push('-o', join(outdir, '%(id)s.%(ext)s'), '--', url);
  return a;
}
let mode = audioOnly ? 'audio' : (ffmpegOk && !noMerge ? 'merge' : 'single');
log(`开始下载…（模式: ${mode}）`);
let r = run(ytdlp, dlArgs(mode), logFile);

// bot interception during actual download
if (r.status !== 0 && /not a bot|Sign in/i.test(r.out)) {
  log('✗ 触发 YouTube 机器人拦截。deno 已就绪但仍被拦——稍后重试或换网络。');
  process.exit(1);
}

// ---- 3. verify on disk (never trust exit code alone) ------------------------
const files = () => readdirSync(outdir).filter(f => f.startsWith(vid) || f.includes(`[${vid}]`))
  .map(f => ({ name: f, size: statSync(join(outdir, f)).size })).filter(f => f.size > 0);
const splitOf = (fs) => fs.filter(f => /\.f\d+\./.test(f.name));
const finalOf = (fs) => fs.filter(f => !/\.f\d+\./.test(f.name));
const showMergeHint = (fs2) => {
  const v = fs2.find(f => /\.(mp4|mkv|mov)$/i.test(f.name)) || fs2[0];
  const au = fs2.find(f => /\.(webm|m4a|opus)$/i.test(f.name));
  log('保留分片，手动合成命令（-c copy 不转码，秒出成片；AV1 需 VLC/PotPlayer 播放）：');
  log(`  ffmpeg -y -i "${join(outdir, v.name)}"${au ? ` -i "${join(outdir, au.name)}"` : ''} -c copy -movflags +faststart "${join(outdir, vid + '_merged.mp4')}"`);
};

let fs_ = files();
let finals = audioOnly ? fs_ : finalOf(fs_), splits = splitOf(fs_);
log(`产物: 成品 ${finals.length} 个, 分片 ${splits.length} 个`);

if (!audioOnly && finals.length === 0) {
  if (mode === 'merge' && splits.length > 0) {
    // ffmpeg probe passed but merge still didn't happen — treat as broken
    if (!keepSplit) {
      log('合并未发生（ffmpeg 实际不可用）→ 降级：单文件混流格式…');
      mode = 'single';
      r = run(ytdlp, dlArgs(mode), logFile);
      fs_ = files(); finals = finalOf(fs_); splits = splitOf(fs_);
    }
  }
  if (finals.length === 0 && mode === 'single' && !keepSplit) {
    // "Requested format is not available": 新上传视频往往没有混流单文件 → 下载分离流
    log(`单文件混流不可用(${/not available/i.test(r.out) ? '该视频无音画混合格式' : '下载失败'})→ 下载分离流分片…`);
    mode = 'split';
    r = run(ytdlp, dlArgs(mode), logFile);
    fs_ = files(); finals = finalOf(fs_); splits = splitOf(fs_);
    log(`分离流: 分片 ${splits.length} 个`);
  }
  if (finals.length === 0 && splits.length > 0) showMergeHint(splits);
}

finals = audioOnly ? files() : finalOf(files());
if (finals.length === 0 && noMerge && mode === 'single') finals = files();
if (finals.length === 0 && splits.length === 0) {
  log('✗ 没有产出任何成品文件，日志尾部：');
  log(r.out.split('\n').slice(-15).join('\n'));
  process.exit(1);
}
for (const f of finals.length ? finals : splits) log(`✓ ${join(outdir, f.name)}  (${(f.size / 1048576).toFixed(1)} MB)`);
log(finals.length ? '完成' : '完成（分片已就位，见上方合成命令）');
