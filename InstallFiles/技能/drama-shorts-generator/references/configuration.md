# 配置与脚本定位 (Configuration)

## 目录结构

- `D:\Comfyui\comfyui-drama\factory\drama_factory.py` —— 主引擎（CLI 入口）
- `D:\Comfyui\comfyui-drama\factory\generator.py` —— ComfyUI prompt 构建（LLM/图像/视频）
- `D:\Comfyui\comfyui-drama\factory\prompts.py` —— LLM 剧本提示词（总纲/分段）
- `D:\Comfyui\comfyui-drama\factory\concat.py` —— ffmpeg 合并
- `D:\Comfyui\comfyui-drama\characters\*.json` —— 预置角色
- `D:\Comfyui\comfyui-drama\scripts\` —— runner 与辅助脚本
- `D:\Comfyui\comfyui-drama\output\drama_<片名>\` —— 每部剧独立输出
  - `script.json`：合并后的完整剧本（JSON，含 shots 数组）
  - `character_*.png` / `scene_*.png` / `prop_*.png`：参考图
  - `shots\shot_*.mp4`：逐镜头视频
  - `final_drama.mp4`：整片

## 引擎参数（drama_factory CLI）

```
python -m factory.drama_factory <story_or_script> \
  --target-seconds <秒> --llm qwen3.5 --megapixels 0.2 --steps 16 \
  --characters-json <路径> --output <目录> --resume
```

- 位置参数：故事梗概（无 --script-json 时）
- `--script-json`：用已有 script.json 跳过剧本生成
- `--plan-only`：只规划剧本，预览结构不生成画面
- `--characters-json`：预置角色列表；LLM 只使用不生成
- `--resume`：断点续跑，已生成的参考图/镜头跳过
- `--llm`：qwen3.5（推荐）/ qwen3.8

## 剧本结构（script.json）

```
{
  "title": "...",
  "characters": [{"name","prompt"}, ...],   // 来自预置 JSON
  "style": "全局风格",
  "scenes": {"场景名": "英文描述"},          // 每个核心场景一张参考图
  "props": {"物品名": "英文描述"},           // 每个关键物品一张参考图
  "shots": [                                  // 每个镜头:
    {"shot", "scene", "character_refs": [角色名],
     "scene_ref": 场景名, "props": [物品名],
     "dialogue", "video_prompt",
     "transition_prev": "衔接上一镜头说明",   // 分镜衔接
     "duration": "秒数字符串"}
  ]
}
```

## 关键经验

1. **一定要用 qwen3.5**。qwen3.8(27B) 总纲输出会陷入思考外溢，只输出残缺 JSON 或思考稿，`parse_json_block` 无法提取，报"总纲 JSON 解析失败"（原始输出存 `output/<dir>/llm_outline_raw.txt`）。若遇此错，把 `--llm` 改成 qwen3.5 重跑。
2. **镜头时长**：duration 由 LLM 在 3-12s 按节奏生成；target-seconds 会被放大 ~1.5 倍。若要严格 5 分钟，用 target=300 并接受 ~7 分钟；若要更短可手动裁剪。
3. **长剧**：target 540 → 可能 135 镜头/13 分钟，GPU 需 5+ 小时。超大计划要逐镜头低频监控，依赖 `--resume` 容错。
4. **一致性**依靠参考图：角色定妆图在阶段2生成一次，阶段3每个镜头注入对应角色的图。角色名变体（如"钱总"vs"首富钱总"）会自动归一化。
