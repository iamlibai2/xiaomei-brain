"""Video production tools for direct renders and managed projects."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Literal

from xiaomei_brain.tools.base import tool
from xiaomei_brain.tools.execution_context import (
    ToolExecutionContext,
    current_tool_execution,
    resolve_current_workspace_asset,
)


WORK_DIRECTORIES = (
    "script", "storyboard", "visual", "motion", "audio", "subtitles", "tmp",
)

IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")
VIDEO_SUFFIXES = (".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv")
AUDIO_SUFFIXES = (".wav", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".flac")


def _context() -> tuple[ToolExecutionContext, Any, Path, Path]:
    context = current_tool_execution()
    if context is None or context.project_context is None:
        raise ValueError(
            "当前尚未绑定视频项目。请先调用 create_project 创建 "
            "video.production 项目并确认成功，再调用本工具。"
        )
    project = context.project_context
    if project.project_type != "video.production":
        raise ValueError("当前项目不是 video.production 类型")
    state_root = Path(project.state_root).expanduser().resolve()
    work_root = (
        Path(project.work_root).expanduser().resolve()
        if project.work_root else (state_root / "work").resolve()
    )
    state_root.mkdir(parents=True, exist_ok=True)
    work_root.mkdir(parents=True, exist_ok=True)
    return context, project, state_root, work_root


def _render_context() -> tuple[
    ToolExecutionContext, Any | None, Path, Path, Path,
]:
    """Resolve one render scope without forcing every video into a Project."""
    context = current_tool_execution()
    if context is None:
        raise ValueError("视频渲染只能在 Agent 工具执行现场中运行")
    project = context.project_context
    if project is not None:
        if project.project_type != "video.production":
            raise ValueError("当前项目不是 video.production 类型")
        state_root = Path(project.state_root).expanduser().resolve()
        work_root = (
            Path(project.work_root).expanduser().resolve()
            if project.work_root else (state_root / "work").resolve()
        )
        output_root = (state_root / "deliverables").resolve()
    else:
        if not str(context.workspace_root or "").strip():
            raise ValueError("当前工具执行现场没有可用的 Agent Workspace")
        state_root = Path(context.workspace_root).expanduser().resolve()
        scope_id = str(context.session_id or context.turn_id or "current")
        safe_scope = re.sub(r"[^A-Za-z0-9_-]+", "-", scope_id).strip("-")[:64]
        work_root = (state_root / "work" / "video" / (safe_scope or "current")).resolve()
        output_root = (
            Path(context.output_root).expanduser().resolve()
            if str(context.output_root or "").strip()
            else (state_root / "outputs").resolve()
        )
        for candidate in (work_root, output_root):
            try:
                candidate.relative_to(state_root)
            except ValueError as exc:
                raise ValueError("视频工作目录越过 Agent Workspace 边界") from exc
    state_root.mkdir(parents=True, exist_ok=True)
    work_root.mkdir(parents=True, exist_ok=True)
    output_root.mkdir(parents=True, exist_ok=True)
    return context, project, state_root, work_root, output_root


def _resolve_video_media(
    media_path: str,
    *,
    state_root: Path,
    work_root: Path,
) -> Path:
    """Resolve a safe media reference returned by a video tool."""
    relative = Path(str(media_path or ""))
    if relative.is_absolute() or ".." in relative.parts or str(relative) in {"", "."}:
        raise ValueError("media_path 必须是视频工具返回的具体文件相对路径")
    candidates = ((work_root / relative).resolve(), (state_root / relative).resolve())
    for candidate, boundary in ((candidates[0], work_root), (candidates[1], state_root)):
        try:
            candidate.relative_to(boundary.resolve())
        except ValueError:
            continue
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        f"视频媒体文件不存在: {media_path}。请原样使用视频工具返回的 media_path；"
        "该参数必须指向具体文件，不能传目录、`.` 或绝对路径。"
    )


def _within(root: Path, relative: str, *, must_exist: bool = False) -> Path:
    candidate_relative = Path(str(relative or ""))
    if candidate_relative.is_absolute() or ".." in candidate_relative.parts:
        raise ValueError("项目路径必须是安全的相对路径")
    target = (root / candidate_relative).resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError("项目路径越过工作区边界") from exc
    if must_exist and not target.is_file():
        raise FileNotFoundError(
            f"项目媒体文件不存在: {relative}。请原样使用 stage_video_asset 返回的 "
            "media_path；该参数必须指向具体文件，不能传目录、`.` 或绝对路径。"
        )
    return target


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _run(
    args: list[str],
    *,
    timeout: int = 600,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            args,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
            cwd=str(cwd) if cwd is not None else None,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"未找到 {Path(args[0]).name}，请先配置本机媒体运行环境") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{Path(args[0]).name} 执行超时") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()[-2000:]
        raise RuntimeError(f"{Path(args[0]).name} 执行失败: {detail}") from exc


def _executable(name: str) -> str:
    resolved = shutil.which(name)
    if not resolved:
        raise RuntimeError(f"未找到 {name}，视频项目可以继续策划，但暂时不能执行媒体处理")
    return resolved


def _project_actor(context: ToolExecutionContext):
    from xiaomei_brain.projects import ProjectActor, ProjectActorType

    return ProjectActor(ProjectActorType.AGENT, context.person_id or "agent")


def _planned_video_facts(work_root: Path) -> dict[str, Any]:
    """Read factual duration and audio requirements from durable planning files."""
    target_duration = 0.0
    brief_path = work_root / "script" / "brief.json"
    storyboard_path = work_root / "storyboard" / "storyboard.json"
    try:
        brief = json.loads(brief_path.read_text(encoding="utf-8"))
        target_duration = float(brief.get("target_duration") or 0)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass
    scenes: list[dict[str, Any]] = []
    try:
        raw = json.loads(storyboard_path.read_text(encoding="utf-8"))
        raw_scenes = raw.get("scenes") if isinstance(raw, dict) else raw
        if isinstance(raw_scenes, list):
            scenes = [item for item in raw_scenes if isinstance(item, dict)]
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass
    storyboard_duration = sum(float(item.get("duration") or 0) for item in scenes)
    audio_required = any(
        str(item.get("audio") or "").strip()
        or str(item.get("narration") or "").strip()
        for item in scenes
    )
    return {
        "target_duration": target_duration,
        "storyboard_duration": storyboard_duration,
        "audio_required": audio_required,
    }


@tool(
    name="initialize_video_project",
    description=(
        "初始化当前 video.production 项目的工作目录并保存结构化需求简报，不会预设项目阶段。"
        "不要把它作为创建项目的第一步：必须先调用 create_project，确认创建成功并绑定当前会话后，才能调用本工具。"
    ),
)
def initialize_video_project(
    brief: str,
    target_duration: int,
    aspect_ratio: Literal["16:9", "9:16", "1:1", "4:3", "3:4"] = "16:9",
    audience: str = "",
    style: str = "",
    language: str = "zh-CN",
) -> str:
    context, project, state_root, work_root = _context()
    if not brief.strip():
        return "视频需求简报不能为空。"
    if not 3 <= int(target_duration) <= 3600:
        return "目标时长必须在 3～3600 秒之间。"
    for directory in WORK_DIRECTORIES:
        (work_root / directory).mkdir(parents=True, exist_ok=True)
    (state_root / "review").mkdir(exist_ok=True)
    (state_root / "deliverables").mkdir(exist_ok=True)

    specification = {
        "schema_version": 1,
        "project_id": project.project_id,
        "brief": brief.strip(),
        "target_duration": int(target_duration),
        "aspect_ratio": aspect_ratio,
        "audience": audience.strip(),
        "style": style.strip(),
        "language": language.strip() or "zh-CN",
    }
    brief_path = work_root / "script" / "brief.json"
    _write_json(brief_path, specification)

    service = context.project_service
    brief_asset_id = ""
    if service is not None:
        from xiaomei_brain.projects import ProjectAssetRole

        actor = _project_actor(context)
        asset = service.register_asset(
            project.project_id,
            actor=actor,
            relative_uri=brief_path.relative_to(state_root).as_posix(),
            role=ProjectAssetRole.WORKING,
            kind="brief",
            name=brief_path.name,
            source_type="video.production",
            producer="initialize_video_project",
            metadata={
                "target_duration": int(target_duration),
                "aspect_ratio": aspect_ratio,
            },
        )
        brief_asset_id = asset.id
        current = service.require_project(project.project_id, actor=actor)
        project_metadata = dict(current.metadata)
        project_metadata["video"] = {
            "target_duration": int(target_duration),
            "aspect_ratio": aspect_ratio,
            "language": language.strip() or "zh-CN",
        }
        service.update(
            project.project_id,
            actor=actor,
            progress_summary="视频项目工作区和需求简报已初始化",
            metadata=project_metadata,
        )
    return json.dumps({
        "project_id": project.project_id,
        "brief_path": brief_path.relative_to(work_root).as_posix(),
        "project_asset_id": brief_asset_id,
        "next_action": "根据当前需求和视频制作 Skill 建立适合本项目的阶段地图",
    }, ensure_ascii=False)


@tool(
    name="save_video_storyboard",
    description=(
        "校验并保存当前视频项目的结构化分镜。storyboard_json 必须是 JSON 数组，"
        "每个镜头至少包含 id、duration、visual，可选 narration、transition、audio。"
    ),
)
def save_video_storyboard(storyboard_json: str) -> str:
    context, project, _state_root, work_root = _context()
    try:
        scenes = json.loads(storyboard_json)
    except json.JSONDecodeError as exc:
        return f"分镜 JSON 无效: {exc}"
    if not isinstance(scenes, list) or not scenes:
        return "分镜必须是非空 JSON 数组。"
    normalized = []
    seen: set[str] = set()
    for index, raw in enumerate(scenes, start=1):
        if not isinstance(raw, dict):
            return f"第 {index} 个镜头不是对象。"
        scene_id = str(raw.get("id") or f"shot-{index:03d}").strip()
        visual = str(raw.get("visual") or "").strip()
        try:
            duration = float(raw.get("duration"))
        except (TypeError, ValueError):
            return f"镜头 {scene_id} 的 duration 无效。"
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", scene_id) or scene_id in seen:
            return f"镜头 ID 无效或重复: {scene_id}"
        if not visual or not 0.2 <= duration <= 300:
            return f"镜头 {scene_id} 缺少画面描述或时长超出范围。"
        seen.add(scene_id)
        normalized.append({
            "id": scene_id,
            "duration": duration,
            "visual": visual,
            "narration": str(raw.get("narration") or "").strip(),
            "transition": str(raw.get("transition") or "cut").strip(),
            "audio": str(raw.get("audio") or "").strip(),
            "status": str(raw.get("status") or "planned").strip(),
        })

    total_duration = round(sum(item["duration"] for item in normalized), 3)
    payload = {
        "schema_version": 1,
        "project_id": project.project_id,
        "total_duration": total_duration,
        "scenes": normalized,
    }
    path = work_root / "storyboard" / "storyboard.json"
    _write_json(path, payload)
    markdown = ["# 视频分镜", "", f"总时长：{total_duration:g} 秒", ""]
    for item in normalized:
        markdown.extend([
            f"## {item['id']} · {item['duration']:g} 秒",
            f"- 画面：{item['visual']}",
            f"- 口播：{item['narration'] or '无'}",
            f"- 转场：{item['transition']}",
            "",
        ])
    (work_root / "storyboard" / "storyboard.md").write_text(
        "\n".join(markdown), encoding="utf-8",
    )

    storyboard_asset_id = ""
    if context.project_service is not None:
        from xiaomei_brain.projects import ProjectAssetRole

        asset = context.project_service.register_asset(
            project.project_id,
            actor=_project_actor(context),
            relative_uri=path.relative_to(_state_root).as_posix(),
            role=ProjectAssetRole.WORKING,
            kind="storyboard",
            name=path.name,
            source_type="video.production",
            producer="save_video_storyboard",
            metadata={
                "scene_count": len(normalized),
                "total_duration": total_duration,
            },
        )
        storyboard_asset_id = asset.id
    return json.dumps({
        "project_id": project.project_id,
        "storyboard_path": path.relative_to(work_root).as_posix(),
        "project_asset_id": storyboard_asset_id,
        "scene_count": len(normalized),
        "total_duration": total_duration,
        "status": "saved",
    }, ensure_ascii=False)


@tool(
    name="stage_video_asset",
    description=(
        "把当前消息中的媒体附件复制进当前视频工作区。必须使用 attachment_id，"
        "不能传本机绝对路径。后续工具必须原样使用返回的 media_path；"
        "不要传目录、`.`、本机绝对路径，也不要再用 Shell 或 Glob 搜索文件。"
    ),
)
def stage_video_asset(attachment_id: str, destination: str = "") -> str:
    context, project, state_root, work_root, _output_root = _render_context()
    attachment = next(
        (item for item in context.attachments if str(item.get("id")) == attachment_id),
        None,
    )
    if attachment is None:
        return f"当前消息中没有附件 {attachment_id}。"
    source = Path(str(attachment.get("local_path") or "")).resolve()
    if not source.is_file():
        return f"附件不可读取: {attachment_id}"
    relative = destination.strip() or f"source/{source.name}"
    target = _within(work_root, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    project_asset_id = ""
    if project is not None and context.project_service is not None:
        from xiaomei_brain.projects import ProjectAssetRole

        asset = context.project_service.register_asset(
            project.project_id,
            actor=_project_actor(context),
            relative_uri=target.relative_to(state_root).as_posix(),
            role=ProjectAssetRole.SOURCE,
            kind=str(attachment.get("kind") or "file"),
            name=target.name,
            source_type="attachment",
            source_id=attachment_id,
            producer="stage_video_asset",
            metadata={
                "mime_type": str(attachment.get("mime_type") or ""),
                "original_name": str(attachment.get("name") or source.name),
            },
        )
        project_asset_id = asset.id
    return json.dumps({
        "attachment_id": attachment_id,
        "media_path": target.relative_to(work_root).as_posix(),
        "project_asset_id": project_asset_id,
        "mode": "project" if project is not None else "direct",
        "name": target.name,
        "size": target.stat().st_size,
        "next_actions": {
            "inspect_video_media": {
                "media_path": target.relative_to(work_root).as_posix(),
            },
            "create_video_contact_sheet": {
                "media_path": target.relative_to(work_root).as_posix(),
            },
        },
    }, ensure_ascii=False)


@tool(
    name="inspect_video_media",
    description=(
        "使用 FFprobe 检查视频工具已登记的一个媒体文件，返回格式、时长、分辨率、帧率和音视频流。"
        "media_path 必须是 stage_video_asset 或 render_video 返回的 media_path 原值；"
        "它必须指向文件，不能传目录、`.` 或本机绝对路径。"
    ),
)
def inspect_video_media(media_path: str) -> str:
    _context_value, _project, state_root, work_root, _output_root = _render_context()
    source = _resolve_video_media(
        media_path,
        state_root=state_root,
        work_root=work_root,
    )
    result = _run([
        _executable("ffprobe"),
        "-v", "error",
        "-show_entries",
        "format=filename,format_name,duration,size,bit_rate:stream=index,codec_type,codec_name,width,height,r_frame_rate,sample_rate,channels",
        "-of", "json",
        str(source),
    ], timeout=60)
    payload = json.loads(result.stdout or "{}")
    try:
        payload["media_path"] = source.relative_to(work_root).as_posix()
    except ValueError:
        payload["media_path"] = source.relative_to(state_root).as_posix()
    return json.dumps(payload, ensure_ascii=False)


@tool(
    name="create_video_contact_sheet",
    description=(
        "从当前视频项目的一个视频文件中等间隔抽帧，生成用于快速审阅的联系表 JPG。"
        "media_path 必须原样使用 stage_video_asset 返回的 media_path，不能传目录、`.` 或绝对路径。"
    ),
)
def create_video_contact_sheet(
    media_path: str,
    filename: str = "contact-sheet.jpg",
    frames: int = 12,
    columns: int = 4,
) -> str:
    context, project, state_root, work_root = _context()
    source = _within(work_root, media_path, must_exist=True)
    frames = min(max(int(frames), 4), 40)
    columns = min(max(int(columns), 2), 8)
    rows = (frames + columns - 1) // columns
    safe_name = Path(filename).name
    if Path(safe_name).suffix.lower() not in {".jpg", ".jpeg", ".png"}:
        safe_name = f"{Path(safe_name).stem}.jpg"
    target = _within(state_root / "review", safe_name)
    target.parent.mkdir(parents=True, exist_ok=True)
    probe = json.loads(inspect_video_media.execute(media_path=media_path))
    duration = float((probe.get("format") or {}).get("duration") or 0)
    if duration <= 0:
        return "无法确定视频时长，不能生成联系表。"
    fps = max(frames / duration, 0.001)
    _run([
        _executable("ffmpeg"), "-y", "-i", str(source),
        "-vf", f"fps={fps:.8f},scale=320:-1:flags=lanczos,tile={columns}x{rows}",
        "-frames:v", "1", "-update", "1", str(target),
    ], timeout=300)
    project_asset_id = ""
    if context.project_service is not None:
        from xiaomei_brain.projects import ProjectAssetRole

        asset = context.project_service.register_asset(
            project.project_id,
            actor=_project_actor(context),
            relative_uri=target.relative_to(state_root).as_posix(),
            role=ProjectAssetRole.REVIEW,
            kind="image",
            name=target.name,
            source_type="project_asset",
            source_id=source.relative_to(state_root).as_posix(),
            producer="create_video_contact_sheet",
            metadata={"frames": frames, "columns": columns},
        )
        project_asset_id = asset.id
    return json.dumps({
        "output_path": str(target),
        "project_asset_id": project_asset_id,
        "review_path": target.relative_to(state_root).as_posix(),
        "source_media_path": source.relative_to(work_root).as_posix(),
        "frames": frames,
    }, ensure_ascii=False)


def _subtitle_filter(path: Path) -> str:
    text = path.resolve().as_posix().replace(":", r"\:").replace("'", r"\'")
    return f"subtitles=filename='{text}'"


@tool(
    name="compose_video_timeline",
    description=(
        "使用 FFmpeg 按顺序合成当前视频项目中的镜头，可加入项目内的口播、音乐和 SRT 字幕。"
        "clips 中的每一项都必须原样使用 stage_video_asset 返回的 media_path；"
        "narration_path、music_path、subtitle_path 也必须是具体文件的项目工作区相对路径。"
        "模型生成时长长于分镜时，使用与 clips 一一对应的 clip_durations 精确裁剪每个镜头。"
        "不能传目录、`.`、本机绝对路径，也不要使用 Shell 或 Glob 搜索已登记素材。"
    ),
)
def compose_video_timeline(
    clips: list[str],
    clip_durations: list[float] | None = None,
    filename: str = "final-video.mp4",
    width: int = 1920,
    height: int = 1080,
    fps: int = 30,
    narration_path: str = "",
    music_path: str = "",
    subtitle_path: str = "",
    music_volume: float = 0.18,
    clip_audio_volume: float = 1.0,
    preserve_clip_audio: bool = True,
) -> str:
    context, project, state_root, work_root = _context()
    if not clips:
        return "至少需要一个视频片段。"
    if len(clips) > 100:
        return "第一版一次最多合成 100 个视频片段。"
    width = min(max(int(width), 320), 4096)
    height = min(max(int(height), 320), 4096)
    fps = min(max(int(fps), 12), 60)
    sources = [_within(work_root, value, must_exist=True) for value in clips]
    durations = list(clip_durations or [])
    if durations and len(durations) != len(sources):
        return "clip_durations 必须为空，或与 clips 数量完全一致。"
    if durations:
        try:
            durations = [float(value) for value in durations]
        except (TypeError, ValueError):
            return "clip_durations 中的时长必须是数字。"
        if any(value < 0.2 or value > 3600 for value in durations):
            return "clip_durations 中的时长必须在 0.2～3600 秒之间。"
    narration = _within(work_root, narration_path, must_exist=True) if narration_path else None
    music = _within(work_root, music_path, must_exist=True) if music_path else None
    subtitle = _within(work_root, subtitle_path, must_exist=True) if subtitle_path else None
    safe_name = Path(filename).name
    if Path(safe_name).suffix.lower() != ".mp4":
        safe_name = f"{Path(safe_name).stem}.mp4"
    target = _within(state_root / "deliverables", safe_name)
    target.parent.mkdir(parents=True, exist_ok=True)

    args = [_executable("ffmpeg"), "-y"]
    for source in sources:
        args.extend(["-i", str(source)])
    narration_index = len(sources) if narration else -1
    if narration:
        args.extend(["-i", str(narration)])
    music_index = len(sources) + (1 if narration else 0) if music else -1
    if music:
        args.extend(["-stream_loop", "-1", "-i", str(music)])

    filters = []
    video_labels = []
    for index in range(len(sources)):
        label = f"v{index}"
        trim = f"trim=duration={durations[index]:.6f}," if durations else ""
        filters.append(
            f"[{index}:v]{trim}setpts=PTS-STARTPTS,"
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps},format=yuv420p[{label}]"
        )
        video_labels.append(f"[{label}]")
    filters.append(
        "".join(video_labels)
        + f"concat=n={len(video_labels)}:v=1:a=0[vcat]"
    )
    final_video_label = "vcat"
    if subtitle:
        filters.append(f"[vcat]{_subtitle_filter(subtitle)}[vout]")
        final_video_label = "vout"

    def has_audio(path: Path) -> bool:
        probe = _run([
            _executable("ffprobe"), "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=index", "-of", "json", str(path),
        ], timeout=60)
        return bool(json.loads(probe.stdout or "{}").get("streams"))

    audio_inputs: list[str] = []
    clip_audio_preserved = False
    if preserve_clip_audio and all(has_audio(source) for source in sources):
        clip_audio_preserved = True
        clip_audio_labels = []
        source_volume = min(max(float(clip_audio_volume), 0.0), 2.0)
        for index in range(len(sources)):
            label = f"ca{index}"
            trim = f"atrim=duration={durations[index]:.6f}," if durations else ""
            filters.append(
                f"[{index}:a]{trim}asetpts=PTS-STARTPTS,aresample=48000,"
                f"volume={source_volume:.3f}[{label}]"
            )
            clip_audio_labels.append(f"[{label}]")
        filters.append(
            "".join(clip_audio_labels)
            + f"concat=n={len(clip_audio_labels)}:v=0:a=1[clipaudio]"
        )
        audio_inputs.append("clipaudio")
    if narration:
        filters.append(f"[{narration_index}:a]aresample=48000[narr]")
        audio_inputs.append("narr")
    if music:
        volume = min(max(float(music_volume), 0.0), 1.0)
        filters.append(
            f"[{music_index}:a]aresample=48000,volume={volume:.3f}[music]"
        )
        audio_inputs.append("music")

    audio_label = ""
    if len(audio_inputs) == 1:
        audio_label = audio_inputs[0]
    elif len(audio_inputs) > 1:
        filters.append(
            "".join(f"[{label}]" for label in audio_inputs)
            + f"amix=inputs={len(audio_inputs)}:duration=longest:normalize=0[aout]"
        )
        audio_label = "aout"

    args.extend(["-filter_complex", ";".join(filters), "-map", f"[{final_video_label}]"])
    if audio_label:
        args.extend(["-map", f"[{audio_label}]", "-c:a", "aac", "-b:a", "192k", "-shortest"])
    args.extend([
        "-c:v", "libx264", "-preset", "medium", "-crf", "20",
        "-movflags", "+faststart", str(target),
    ])

    _run(args, timeout=1800)
    probe = json.loads(_run([
        _executable("ffprobe"), "-v", "error",
        "-show_entries", "format=duration,size:stream=codec_type,codec_name,width,height,r_frame_rate",
        "-of", "json", str(target),
    ], timeout=60).stdout or "{}")
    planned = _planned_video_facts(work_root)
    actual_duration = float((probe.get("format") or {}).get("duration") or 0)
    actual_has_audio = any(
        stream.get("codec_type") == "audio"
        for stream in (probe.get("streams") or [])
        if isinstance(stream, dict)
    )
    actual_has_video = any(
        stream.get("codec_type") == "video"
        for stream in (probe.get("streams") or [])
        if isinstance(stream, dict)
    )
    target_duration = float(
        planned.get("storyboard_duration")
        or planned.get("target_duration")
        or 0
    )
    evidence = {
        **planned,
        "actual_duration": actual_duration,
        "duration_delta": actual_duration - target_duration if target_duration else 0.0,
        "has_video": actual_has_video,
        "has_audio": actual_has_audio,
    }

    project_asset_id = ""
    if context.project_service is not None:
        from xiaomei_brain.projects import ProjectAssetRole

        actor = _project_actor(context)
        asset = context.project_service.register_asset(
            project.project_id,
            actor=actor,
            relative_uri=target.relative_to(state_root).as_posix(),
            role=ProjectAssetRole.DELIVERABLE,
            kind="video",
            name=target.name,
            source_type="video.production",
            producer="compose_video_timeline",
            metadata={"clips": list(clips), **evidence},
        )
        project_asset_id = asset.id
    return json.dumps({
        "output_path": str(target),
        "project_asset_id": project_asset_id,
        "probe": probe,
        "clip_durations": durations,
        "preserved_clip_audio": clip_audio_preserved,
        "evidence": evidence,
        "status": "composed",
    }, ensure_ascii=False)


REMOTION_VERSION = "4.0.514"
REMOTION_SCENE_TYPES = frozenset({"title", "text", "image", "video", "metrics", "quote"})
REMOTION_RUNTIME_PACKAGE_ID = "xiaomei.video-production"


def _remotion_runtime_root(*, base_dir: Path | None = None) -> Path:
    """Return the immutable host runtime shared by every local Agent."""
    host_root = (
        Path(base_dir).expanduser().resolve()
        if base_dir is not None
        else (Path.home() / ".xiaomei-brain").resolve()
    )
    return (
        host_root
        / "runtime"
        / "capabilities"
        / REMOTION_RUNTIME_PACKAGE_ID
        / f"remotion-{REMOTION_VERSION}"
    )


def _installed_remotion_version(runtime: Path) -> str:
    package = runtime / "node_modules" / "remotion" / "package.json"
    if not package.is_file():
        return ""
    try:
        return str(json.loads(package.read_text(encoding="utf-8")).get("version") or "")
    except (OSError, json.JSONDecodeError):
        return ""


def _require_remotion_runtime() -> Path:
    """Use the shared runtime prepared by the capability package installer."""
    runtime = _remotion_runtime_root()
    if _installed_remotion_version(runtime) != REMOTION_VERSION:
        raise RuntimeError("Remotion 运行组件尚未准备完成，请在能力设置中继续安装“视频制作”能力")
    if not (runtime / "render.mjs").is_file():
        raise RuntimeError("Remotion 运行组件文件不完整，请在能力设置中继续安装“视频制作”能力")
    return runtime


def _find_browser_executable() -> str:
    configured = str(os.environ.get("XIAOMEI_CHROME_EXECUTABLE") or "").strip()
    candidates = [
        configured,
        shutil.which("chrome-headless-shell") or "",
        shutil.which("chromium") or "",
        shutil.which("chromium-browser") or "",
        shutil.which("google-chrome") or "",
        shutil.which("chrome") or "",
    ]
    if os.name == "nt":
        for variable in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = str(os.environ.get(variable) or "").strip()
            if base:
                candidates.append(str(Path(base) / "Google/Chrome/Application/chrome.exe"))
    for candidate in candidates:
        if candidate and Path(candidate).expanduser().is_file():
            return str(Path(candidate).expanduser().resolve())
    return ""


def _safe_remotion_media(
    work_root: Path,
    public_root: Path,
    value: str,
) -> str:
    source = _within(work_root, value, must_exist=True)
    relative = source.relative_to(work_root)
    target = public_root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)
    return relative.as_posix()


def _materialize_workspace_media(
    asset_id: str,
    *,
    workspace_id: str,
    work_root: Path,
    public_root: Path,
    allowed_suffixes: tuple[str, ...],
) -> tuple[str, dict[str, str]]:
    """Resolve one authorized Workspace Asset into the current render scope."""
    item = resolve_current_workspace_asset(
        asset_id,
        workspace_id=workspace_id,
        allowed_suffixes=allowed_suffixes,
    )
    source = Path(str(item.get("local_path") or "")).resolve(strict=True)
    resolved_id = str(item.get("workspace_asset_id") or item.get("id") or asset_id).strip()
    safe_id = re.sub(r"[^A-Za-z0-9_-]+", "-", resolved_id).strip("-")[:80]
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", source.name).strip(".-")
    if not safe_name:
        safe_name = f"media{source.suffix.lower()}"
    relative = Path("assets") / "workspace" / (safe_id or "asset") / safe_name
    target = _within(work_root, relative.as_posix())
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)
    media_path = _safe_remotion_media(work_root, public_root, relative.as_posix())
    source_ref = {
        "assetId": resolved_id,
        "workspaceId": str(item.get("workspace_id") or workspace_id or "").strip(),
        "name": str(item.get("name") or source.name),
        "mimeType": str(item.get("mime_type") or ""),
    }
    return media_path, {key: value for key, value in source_ref.items() if value}


def _resolve_spec_media(
    raw: dict[str, Any],
    *,
    path_keys: tuple[str, ...],
    asset_keys: tuple[str, ...],
    workspace_id: str,
    work_root: Path,
    public_root: Path,
    allowed_suffixes: tuple[str, ...],
) -> tuple[str, dict[str, str] | None]:
    asset_id = next(
        (str(raw.get(key) or "").strip() for key in asset_keys if raw.get(key)),
        "",
    )
    path = next(
        (str(raw.get(key) or "").strip() for key in path_keys if raw.get(key)),
        "",
    )
    if asset_id and path:
        raise ValueError("同一媒体只能使用 asset_id 或相对路径，不能同时提供")
    if asset_id:
        return _materialize_workspace_media(
            asset_id,
            workspace_id=str(raw.get("workspace_id") or raw.get("workspaceId") or workspace_id),
            work_root=work_root,
            public_root=public_root,
            allowed_suffixes=allowed_suffixes,
        )
    if path:
        return _safe_remotion_media(work_root, public_root, path), None
    return "", None


def _normalize_video_spec(
    raw: Any,
    *,
    work_root: Path,
    public_root: Path,
    width: int,
    height: int,
    fps: int,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("video_spec 必须是 JSON 对象")
    raw_scenes = raw.get("scenes")
    if not isinstance(raw_scenes, list) or not raw_scenes:
        raise ValueError("video_spec.scenes 必须是非空数组")
    if len(raw_scenes) > 100:
        raise ValueError("第一版一次最多渲染 100 个场景")

    workspace_id = str(raw.get("workspace_id") or raw.get("workspaceId") or "").strip()
    scenes: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw_scenes, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index} 个场景必须是对象")
        scene_id = str(item.get("id") or f"scene-{index:03d}").strip()
        scene_type = str(item.get("type") or "text").strip().lower()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", scene_id) or scene_id in seen:
            raise ValueError(f"场景 ID 无效或重复: {scene_id}")
        if scene_type not in REMOTION_SCENE_TYPES:
            raise ValueError(
                f"场景 {scene_id} 的 type 不受支持；可用值: {', '.join(sorted(REMOTION_SCENE_TYPES))}"
            )
        try:
            duration = float(item.get("duration") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"场景 {scene_id} 的 duration 必须是数字") from exc
        if not 0.2 <= duration <= 300:
            raise ValueError(f"场景 {scene_id} 的 duration 必须在 0.2～300 秒之间")
        normalized = {
            "id": scene_id,
            "type": scene_type,
            "duration": duration,
            "eyebrow": str(item.get("eyebrow") or "").strip(),
            "title": str(item.get("title") or "").strip(),
            "text": str(item.get("text") or "").strip(),
            "caption": str(item.get("caption") or "").strip(),
            "align": "center" if str(item.get("align") or "").lower() == "center" else "left",
            "fit": "contain" if str(item.get("fit") or "").lower() == "contain" else "cover",
        }
        for key in (
            "backgroundColor", "textColor", "mutedTextColor", "accentColor",
            "titleSize", "textSize", "overlay", "volume", "maxTextWidth",
        ):
            if key in item:
                normalized[key] = item[key]
        suffixes = IMAGE_SUFFIXES if scene_type == "image" else VIDEO_SUFFIXES
        asset_path, source_ref = _resolve_spec_media(
            item,
            path_keys=("asset_path", "assetPath"),
            asset_keys=("asset_id", "assetId"),
            workspace_id=workspace_id,
            work_root=work_root,
            public_root=public_root,
            allowed_suffixes=suffixes,
        )
        if asset_path:
            normalized["assetPath"] = asset_path
            if source_ref is not None:
                normalized["sourceAsset"] = source_ref
        elif scene_type in {"image", "video"}:
            raise ValueError(f"场景 {scene_id} 缺少 asset_id 或 asset_path")
        metrics = item.get("metrics")
        if metrics is not None:
            if not isinstance(metrics, list) or len(metrics) > 12:
                raise ValueError(f"场景 {scene_id} 的 metrics 必须是最多 12 项的数组")
            normalized["metrics"] = [
                {
                    "label": str(metric.get("label") or "").strip(),
                    "value": float(metric.get("value") or 0),
                    "suffix": str(metric.get("suffix") or "").strip(),
                }
                for metric in metrics
                if isinstance(metric, dict)
            ]
        scenes.append(normalized)
        seen.add(scene_id)

    result = {
        "schemaVersion": 1,
        "width": width,
        "height": height,
        "fps": fps,
        "backgroundColor": str(raw.get("background_color") or raw.get("backgroundColor") or "#0b1512"),
        "textColor": str(raw.get("text_color") or raw.get("textColor") or "#f5fbf8"),
        "accentColor": str(raw.get("accent_color") or raw.get("accentColor") or "#39d39f"),
        "scenes": scenes,
    }
    for path_keys, asset_keys, target_key, source_target_key, default_volume in (
        (("narration_path", "narrationPath"), ("narration_asset_id", "narrationAssetId"), "narrationPath", "narrationSourceAsset", 1.0),
        (("music_path", "musicPath"), ("music_asset_id", "musicAssetId"), "musicPath", "musicSourceAsset", 0.18),
    ):
        value, source_ref = _resolve_spec_media(
            raw,
            path_keys=path_keys,
            asset_keys=asset_keys,
            workspace_id=workspace_id,
            work_root=work_root,
            public_root=public_root,
            allowed_suffixes=AUDIO_SUFFIXES,
        )
        if value:
            result[target_key] = value
            if source_ref is not None:
                result[source_target_key] = source_ref
            volume_key = "narrationVolume" if target_key == "narrationPath" else "musicVolume"
            snake_volume = "narration_volume" if target_key == "narrationPath" else "music_volume"
            result[volume_key] = min(max(float(raw.get(snake_volume, default_volume)), 0.0), 2.0)
    return result


@tool(
    name="render_video",
    description=(
        "根据结构化 VideoSpec 使用 Remotion 直接渲染视频，适合企业宣传片、数据动画、图文短视频和已有素材的可编程编排。"
        "video_spec 是 JSON 对象字符串，必须包含 scenes 数组；场景支持 title、text、image、video、metrics、quote。"
        "图片或视频优先通过受控 Workspace Asset 的 asset_id 引用，也可通过 asset_path 引用当前视频工作区内已暂存的相对路径；"
        "口播和音乐对应使用 narration_asset_id、music_asset_id，或已暂存的 narration_path、music_path。"
        "工具输出 H.264 MP4 和真实媒体信息；当前会话已进入视频 Project 时同时登记项目资产，否则直接写入 Agent Workspace 产物目录。"
        "Remotion 运行组件由能力安装器统一准备并由本机全部 Agent 共享。"
    ),
)
def render_video(
    video_spec: str,
    filename: str = "final-video.mp4",
    width: int = 1920,
    height: int = 1080,
    fps: int = 30,
) -> str:
    context, project, state_root, work_root, output_root = _render_context()
    try:
        raw = json.loads(video_spec)
    except json.JSONDecodeError as exc:
        return f"VideoSpec JSON 无效: {exc}"
    width = min(max(int(width), 320), 4096)
    height = min(max(int(height), 320), 4096)
    fps = min(max(int(fps), 12), 60)
    public_root = work_root / "tmp" / "remotion-public"
    public_root.mkdir(parents=True, exist_ok=True)
    normalized = _normalize_video_spec(
        raw,
        work_root=work_root,
        public_root=public_root,
        width=width,
        height=height,
        fps=fps,
    )
    spec_path = work_root / "script" / "video-spec.json"
    _write_json(spec_path, normalized)

    runtime = _require_remotion_runtime()
    safe_name = Path(filename).name
    if Path(safe_name).suffix.lower() != ".mp4":
        safe_name = f"{Path(safe_name).stem}.mp4"
    target = _within(output_root, safe_name)
    target.parent.mkdir(parents=True, exist_ok=True)
    render_args = [
        _executable("node"),
        str(runtime / "render.mjs"),
        "--spec", str(spec_path),
        "--work-root", str(public_root),
        "--output", str(target),
        "--cache", str(work_root / "tmp" / "remotion-bundle"),
    ]
    browser_executable = _find_browser_executable()
    if browser_executable:
        render_args.extend(["--browser-executable", browser_executable])
    render_result = _run(
        render_args,
        cwd=runtime,
        timeout=3600,
    )
    result_lines = [line.strip() for line in render_result.stdout.splitlines() if line.strip()]
    try:
        renderer = json.loads(result_lines[-1]) if result_lines else {}
    except json.JSONDecodeError:
        renderer = {"ok": True}

    probe = json.loads(_run([
        _executable("ffprobe"), "-v", "error",
        "-show_entries", "format=duration,size:stream=codec_type,codec_name,width,height,r_frame_rate",
        "-of", "json", str(target),
    ], timeout=60).stdout or "{}")
    actual_duration = float((probe.get("format") or {}).get("duration") or 0)
    streams = [item for item in (probe.get("streams") or []) if isinstance(item, dict)]
    evidence = {
        "renderer": "remotion",
        "renderer_version": REMOTION_VERSION,
        "scene_count": len(normalized["scenes"]),
        "planned_duration": sum(float(item["duration"]) for item in normalized["scenes"]),
        "actual_duration": actual_duration,
        "has_video": any(item.get("codec_type") == "video" for item in streams),
        "has_audio": any(item.get("codec_type") == "audio" for item in streams),
        "audio_expected": bool(
            normalized.get("narrationPath") or normalized.get("musicPath")
        ),
        "width": width,
        "height": height,
        "fps": fps,
    }
    evidence["audio_matches_spec"] = (
        not evidence["audio_expected"] or evidence["has_audio"]
    )

    spec_asset_id = ""
    project_asset_id = ""
    if project is not None and context.project_service is not None:
        from xiaomei_brain.projects import ProjectAssetRole

        actor = _project_actor(context)
        spec_asset = context.project_service.register_asset(
            project.project_id,
            actor=actor,
            relative_uri=spec_path.relative_to(state_root).as_posix(),
            role=ProjectAssetRole.WORKING,
            kind="video_spec",
            name=spec_path.name,
            source_type="video.production",
            producer="render_video",
            metadata={"schema_version": 1, "scene_count": len(normalized["scenes"])},
        )
        spec_asset_id = spec_asset.id
        asset = context.project_service.register_asset(
            project.project_id,
            actor=actor,
            relative_uri=target.relative_to(state_root).as_posix(),
            role=ProjectAssetRole.DELIVERABLE,
            kind="video",
            name=target.name,
            source_type="video.production",
            source_id=spec_asset.id,
            producer="render_video",
            metadata=evidence,
        )
        project_asset_id = asset.id
    return json.dumps({
        "status": "rendered",
        "mode": "project" if project is not None else "direct",
        "output_path": str(target),
        "media_path": target.relative_to(state_root).as_posix(),
        "spec_path": spec_path.relative_to(work_root).as_posix(),
        "spec_asset_id": spec_asset_id,
        "project_asset_id": project_asset_id,
        "renderer": renderer,
        "probe": probe,
        "evidence": evidence,
    }, ensure_ascii=False)


VIDEO_PRODUCTION_TOOLS = (
    initialize_video_project,
    save_video_storyboard,
    stage_video_asset,
    inspect_video_media,
    create_video_contact_sheet,
    compose_video_timeline,
    render_video,
)
