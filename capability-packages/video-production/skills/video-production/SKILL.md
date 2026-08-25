---
name: video-production
description: 直接制作并交付一次可完成的短视频、宣传片、数据动画和图文动画，不强制创建 Project
version: 1.1.3
tags: [video, remotion, animation, short-video, production]
requires_tools:
  - stage_video_asset
  - render_video
  - present_artifacts
---

# 视频制作

## 工作方式

先根据用户目标判断本次工作应采用哪一种内部模式：

- 能在当前任务中直接完成，不需要持续管理大量素材、跨轮次推进或正式阶段验收：使用本 Skill，直接渲染并交付。
- 明确需要跨轮次持续制作、大量素材管理、分阶段确认，或用户要求项目方式和正式交付标准：改用
  `video-project-production` Skill，从一开始进入 Project。

不要因为视频属于企业用途、包含多个画面或需要 Remotion，就自动创建 Project。不要在执行中途增加模式转换机制。

默认执行链路：

1. 从用户要求形成结构化 VideoSpec。
2. 有当前消息附件时，调用 `stage_video_asset`，原样使用返回的 `media_path`。
3. 调用 `render_video` 生成 H.264 MP4。
4. 根据工具返回的真实时长、分辨率、帧率和音轨信息完成技术检查。
5. 调用 `present_artifacts` 交付 MP4。

不要创建 Project、Process 或 Assignment，也不要调用 npm。能力安装器已经准备好本机全部 Agent 共享的 Remotion 运行组件。

## VideoSpec

`video_spec` 是 JSON 对象字符串，至少包含非空 `scenes` 数组。场景支持：

- `title`：标题动画；
- `text`：正文或卖点；
- `image`：图片运镜；
- `video`：视频素材；
- `metrics`：数据指标动画；
- `quote`：引语或品牌口号。

示例：

```json
{
  "background_color": "#0b1512",
  "text_color": "#f5fbf8",
  "accent_color": "#39d39f",
  "scenes": [
    {
      "id": "intro",
      "type": "title",
      "duration": 2,
      "eyebrow": "品牌名",
      "title": "一句清晰的核心主张",
      "text": "简短补充说明"
    },
    {
      "id": "value",
      "type": "metrics",
      "duration": 4,
      "title": "真实价值",
      "metrics": [
        {"label": "效率提升", "value": 42, "suffix": "%"}
      ]
    },
    {
      "id": "outro",
      "type": "quote",
      "duration": 2,
      "title": "品牌口号"
    }
  ]
}
```

- 图片、视频、音乐和口播通过 `asset_path`、`music_path`、`narration_path` 引用 `stage_video_asset` 返回的相对路径。
- 不得传绝对路径、目录或猜测出的路径。
- 用户明确要求默片时，不要添加音轨；用户要求声音时，应检查成片确实存在音轨。
- 技术检查只能证明文件事实；未实际观看时不要声称已经完成视觉验收。
