---
name: drama-shorts-generator
description: 用本地 ComfyUI 管线生成竖屏短剧/动画片。输入故事梗概即可自动产出完整成片：LLM 分幕剧本 → 多角色/场景/物品参考图 → 逐镜头视频（分镜衔接）→ ffmpeg 合并为一整部 MP4。用于"生成一部 XX 短剧/动画、时长 X 分钟、角色一致性、开局钩子、合并成整片"等需求。自动处理人物一致性（预置角色参考图）、场景与物品参考图、镜头衔接、断点续跑与进程看护。
---

# 短剧生成器 (Drama Shorts Generator)

基于本机 ComfyUI 与 `D:\Comfyui\comfyui-drama\factory\drama_factory.py` 引擎，把一句话/一段故事梗概变成一部竖屏短剧。

## 核心引擎

- 引擎入口：`python -m factory.drama_factory <梗概> [参数]`（cwd 必须是 `D:\Comfyui\comfyui-drama`）
- 运行 Python：`D:\Comfyui\python\python.exe`
- ComfyUI API：`http://127.0.0.1:8188`（先确认在线，见下方"健康检查"）
- 角色词表 JSON：`D:\Comfyui\comfyui-drama\characters\<name>_characters.json`

## 快速开始

1. **确认 ComfyUI 在线**：跑 `scripts/health.py`，输出 `running/pending` 且无报错即就绪。若离线，用 `scripts/start_comfyui.py` 经 schtasks 重启，等待 5 分钟加载。
2. **准备角色 JSON**：在 `characters/` 下建 `<名>_characters.json`，格式见 `assets/character_template.json`。每个角色 `name` 用中文，`prompt` 为英文定妆提示词（15-20 词，涵盖年龄性别、脸型五官、发型发色、服饰款式颜色）。角色数量通常 3-5 个。
3. **写 runner**：在 `scripts/` 下建 `<名>_runner.py`（模板见 `assets/runner_template.py`），改 `STORY`、`OUT_DIR`、`--characters-json`、`--target-seconds`、`LOG`。
4. **启动**：`scripts/start_task.py <任务名> <runner绝对路径>` 经 schtasks 托管（防进程被杀、断点续跑）。

## 关键参数（推荐值）

| 参数 | 推荐 | 说明 |
|---|---|---|
| `--target-seconds` | 300 (5分钟) / 540 (9分钟) | 目标总时长；LLM 会放大到 ~1.5 倍，区间 3-15 分钟可控 |
| `--llm` | `qwen3.5` | **必须**。qwen3.8(27B) 总纲思考外溢致 JSON 解析失败 |
| `--characters-json` | 预置角色文件 | LLM 只使用不生成，保证角色名/人设可控 |
| `--megapixels` | `0.2` | 竖屏 352×608；越高越清晰但越慢 |
| `--steps` | `16` | 采样步数 |
| `--resume` | 加 | 断点续跑，跳过已完成镜头 |
| `--output` | 独立文件夹 | 每部剧单独一个输出目录 |

## 完整流程（自动）

1. **阶段1 剧本**：LLM 先出总纲（title/style/scenes/props/beats 幕表），再逐幕展开镜头。总纲不生成 characters（来自预置 JSON）。每镜头自动含 `transition_prev` 衔接字段、`character_refs`/`scene_ref`/`props` 引用。
2. **阶段2 参考图**：每角色一张定妆图、每核心场景一张、每关键物品一张。场景图基于剧本 scenes 字典（非逐镜头），保证镜头共享场景图。
3. **阶段3 逐镜头视频**：每镜头用 H3 ref2va，多图注入（角色+场景+物品），prompt 叠加 `Continuity from previous shot` 实现分镜衔接。每镜头约 2-3 分钟（0.2MP）。
4. **阶段4 合并**：ffmpeg 拼接所有镜头为 `final_drama.mp4`。

## 经验与避坑

- **LLM 选 qwen3.5**：qwen3.8 或超长提示词会致总纲输出为思考稿/残缺 JSON，`parse_json_block` 提取失败（日志报"总纲 JSON 解析失败"）。qwen3.5 快且干净。
- **场景参考图数量**：引擎已修复为按 `scenes` 字典生成（几张大图），勿回退成逐镜头（会产生 38+ 张冗余图）。
- **角色名一致性**：镜头 `character_refs` 已做别名归一化到角色标准名。若剧本里同人多名，确保 `characters` JSON 里 name 唯一。
- **STORY 字符串避坑**：Python 字符串内不要用英文双引号包裹中文名词（会截断字符串），用中文「」或【】。
- **长剧超时**：目标 540s 可能产出 13+ 分钟/135 镜头，需 5+ 小时。短剧用 300s 更稳。
- **进程看护**：runner 会自动重启 20 次（若异常退出且未出 final 文件）；对超长流程要低频监控 `scripts/tail_log.py`。

## 资源

- `scripts/health.py`：ComfyUI 健康/队列检查
- `scripts/start_comfyui.py`：schtasks 启动 ComfyUI
- `scripts/start_task.py`：schtasks 托管 runner
- `scripts/tail_log.py`：查看最近日志
- `assets/character_template.json`：角色 JSON 模板
- `assets/runner_template.py`：runner 脚本模板
- `references/configuration.md`：引擎参数与脚本定位的详细说明
