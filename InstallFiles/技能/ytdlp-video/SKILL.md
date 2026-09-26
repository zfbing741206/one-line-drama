---
name: ytdlp-video
description: 用 yt-dlp 把 YouTube（youtube.com / youtu.be）视频下载到本地文件。当用户要求抓取/下载/保存/备份某个 YouTube 视频或音频、提到 yt-dlp、或抱怨 YouTube "Sign in to confirm you're not a bot" 反爬提示时使用。内置 deno JS 运行时绕过机器人检测、默认最高清合并 mp4、并在 ffmpeg 缺失/损坏时自动降级为单文件格式或交回分片+手动合成命令。Windows + bun 环境。
---

# ytdlp-video：YouTube 视频抓取

把一个 YouTube 视频（或它的音频）抓到本地，尽量产出一个可直接播放的 mp4。

## 前置条件（一次即可，先检查再装）

所有 CLI 通过 Cherry 托管 CLI（mise）安装：

1. 检查命令是否存在：PowerShell 里 `(Get-Command yt-dlp -ErrorAction SilentlyContinue).Source`（deno、bun 同理）。
2. 缺失时用 `mcp__cherry-tools__cli_search` 确认配方，再 `mcp__cherry-tools__cli_install`：
   - yt-dlp → recipe `github:yt-dlp/yt-dlp`
   - deno → recipe `core:deno`
3. **不要用托管 ffmpeg 就默认它可用**。mise 的 `conda:ffmpeg` 在这类 Windows 环境可能装完即坏（exe 存在但一跑就 0xC0000135 DLL 缺失）。真正的判据是 `ffmpeg -version` 能否成功退出并有输出——封装脚本已内置该探测。

## 核心经验（为什么这样做）

- YouTube 现在对无 JS 运行时的客户端返回 "Sign in to confirm you're not a bot"。**传 `--js-runtimes deno` 即可解决**，这是本技能最重要的一个参数，任何调用都不要丢。
- yt-dlp 在缺 ffmpeg 时依然 **退出码为 0**，只在日志里留一句 WARNING 然后把视频/音频分两个文件留下。所以验收必须看磁盘产物和日志，绝不能只看退出码。
- **新上传的 YouTube 视频往往没有音画混流的单文件格式**（`-f b` 会报 "Requested format is not available"）。缺 ffmpeg 时的最终兜底是下载分离流分片，交回用户 `-c copy` 手动合成；不要反复重试 `-f b`。
- 断点续传用 `-c` 交给 yt-dlp 自己的 `.part` 机制；重试参数 `--retries 5 --fragment-retries 5` 对抗网络抖动。

## 用法

直接用捆绑脚本（bun 运行），它把 探测→下载→验收→降级 全部串好：

```powershell
bun "<本技能目录>/scripts/grab.mjs" "<视频URL>" --outdir "<输出目录>"
```

常用参数：
- `--outdir DIR` 输出目录，默认当前目录下 `ytdlp_test`
- `--height N` 限制最高清晰度（如 `--height 720`）；不给则最高清
- `--audio-only` 只取音频（直接下最佳音频流，不依赖 ffmpeg 转码）
- `--keep-split` 合并失败时保留 视频/音频 分片并打印手动合成命令，不再自动降级重试
- `--no-merge` 只下载，不尝试合并

长视频用 run_in_background 跑，完成后读输出目录里的 `ytdlp_*.log` 验收。

## 脚本内部流程（排障时参考）

1. `yt-dlp --js-runtimes deno --print` 先取 id/标题/时长/分辨率——顺带提前暴露 URL 错误或 bot 拦截。
2. `ffmpeg -version` 真实探测可用性；可用才加 `--merge-output-format mp4`。
3. 下载 `-f "bv*+ba/b"`（或 `--height` 变体），日志写 `outdir/ytdlp_<id>.log`。
4. 验收：输出目录里应存在**不含** `.f<数字>.` 后缀的成品文件。若只剩 `xxx.f399.mp4` + `xxx.f251.webm` 这类分片，说明合并没发生：
   - 默认自动降级：改用单文件混流格式 `-f "b/bv*"`（带音画的最佳单流，清晰度上限一般 720p/1080p vp9）重下；
   - `--keep-split` 则打印手动合成命令后交还给用户：
     `ffmpeg -y -i <f视频>.mp4 -i <f音频>.webm -c copy -movflags +faststart 成片.mp4`（AV1/Opus 封 mp4，播放需 VLC/PotPlayer）。
5. 最终只报告磁盘上真实存在且有大小的文件；没有任何产物时退出码非 0 并附日志尾部。

## 常见故障

| 现象 | 处理 |
|---|---|
| Sign in to confirm you're not a bot | 确认命令带 `--js-runtimes deno` 且 deno 已安装 |
| 日志出现 "ffmpeg is not installed ... won't be merged" | 正常降级路径，见上文第 4 步 |
| ffmpeg 一运行就崩（DLL 缺失） | 脚本已按"不可用"处理；如需真合并，让用户自备系统 ffmpeg 放入 PATH |
| PowerShell 控制台输出乱码 | 只是显示问题，读日志文件（UTF-8）即可 |
