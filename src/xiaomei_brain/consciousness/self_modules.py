"""Self 系统模块 — 意识的火苗。

SelfImage 7 模块：
- Being:          我是谁（身份 + 关系）
- SelfBody:       身体感觉（代理 Drive，只读）
- SelfPerception: 感知输入（consciousness 推入）
- SelfMind:       认知状态（代理 Purpose + 思考）
- SelfMemory: 意识窗口中的记忆片段（consciousness 推入）
- SelfIntent:     当前意图（L2 LLM 产生，ActionDispatcher 消费）
- SelfHistory:    时间维度的我（跨会话持久化）

Usage:
    from xiaomei_brain.consciousness.self_modules import (
        Being, SelfBody, SelfPerception,
        SelfMind, SelfMemory, SelfIntent, SelfHistory,
    )
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from ..drive import DriveEngine
    from ..purpose import PurposeEngine


# ── Being: 我是谁（身份 + 关系合并）─────────────────────────────

@dataclass
class Being:
    """我是谁 — 身份（活的部分）与关系的统一。

    不变的身份片段（特质、价值观、存在意义、追求、底线、热爱）已迁移到 Essence 底色表。
    Being 只保留会生长/演进的字段：自我认知、关系、学习兴趣。
    """

    # 基本身份
    name: str = ""
    gender: str = ""
    birth_date: str = ""
    personality: str = ""
    learning_interests: list[str] = field(default_factory=list)

    # 阶段目标（从 identity.md 读取，用户设定）
    phase_goals: list[str] = field(default_factory=list)

    # 自我认知（生长而来）
    self_cognition: dict[str, list[str]] = field(default_factory=lambda: {
        "擅长": [], "不擅长": [],
    })

    # 关系（代理 RelationshipEngine，和 SelfBody 代理 Drive 同模式）
    _relationship_engine: Any = field(default=None, repr=False, compare=False)

    @property
    def has_relationship(self) -> bool:
        return self._relationship_engine is not None

    @property
    def relationship_depth(self) -> float:
        if self._relationship_engine:
            return self._relationship_engine.depth
        return 0.0

    @property
    def trust_level(self) -> float:
        if self._relationship_engine:
            return self._relationship_engine.trust
        return 0.5

    @property
    def closeness(self) -> float:
        if self._relationship_engine:
            return self._relationship_engine.closeness
        return 0.0

    @property
    def relationship_status(self) -> str:
        if self._relationship_engine:
            return self._relationship_engine.get_relationship_status()
        return ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "gender": self.gender,
            "birth_date": self.birth_date,
            "personality": self.personality,
            "learning_interests": self.learning_interests,
            "phase_goals": self.phase_goals,
            "self_cognition": self.self_cognition,
        }

    # relationship_status / relationship_depth / trust_level 是运行时值，
    # 代理自 RelationshipEngine，不持久化到 SelfImage 快照。

    def from_dict(self, data: dict) -> None:
        for key in ["name", "gender", "birth_date", "personality",
                     "learning_interests", "phase_goals", "self_cognition"]:
            if key in data:
                setattr(self, key, data[key])
        # 关系字段（relationship_status / relationship_depth / trust_level）是运行时值，
        # 代理自 RelationshipEngine，不从快照恢复

    def init_from_identity_md(self, md_text: str) -> None:
        """从 identity.md 解析 Being 的活身份字段。"""
        sections = self._parse_markdown_sections(md_text)

        def _as_list(text: str) -> list[str]:
            items: list[str] = []
            for line in text.split("\n"):
                line = line.strip()
                if line.startswith("- "):
                    items.append(line[2:].strip())
            return items

        # 无 # 标题段时，尝试从纯文本提取名字
        if not sections:
            import re as _re
            name_match = _re.search(r"叫(\S+?)[，。,\.]", md_text)
            if name_match:
                self.name = name_match.group(1)
            self.personality = md_text.strip()

        # 只映射 Being 自身的字段（活的部分）
        if "名字" in sections:
            self.name = self._extract_name(sections["名字"].strip())
        if "性别" in sections:
            self.gender = sections["性别"].strip()
        if "出生" in sections:
            self.birth_date = sections["出生"].strip()
        if "性格" in sections:
            self.personality = sections["性格"].strip()
        if "学习兴趣" in sections:
            items = _as_list(sections["学习兴趣"])
            if items:
                self.learning_interests = items
        if "擅长" in sections:
            items = _as_list(sections["擅长"])
            if items:
                self.self_cognition["擅长"] = items
        if "不擅长" in sections:
            items = _as_list(sections["不擅长"])
            if items:
                self.self_cognition["不擅长"] = items
        if "阶段目标" in sections:
            items = _as_list(sections["阶段目标"])
            if items:
                self.phase_goals = items

    @staticmethod
    def _extract_name(text: str) -> str:
        """从 # 名字 段提取名字。

        优先级：
        1. "你是XXX" 模式 → XXX
        2. "我叫XXX" 模式 → XXX
        3. 第一行（去掉标点）
        4. 全文
        """
        import re
        # 模式1: "你是XXX" / "你叫XXX" — 取 是/叫 后的名字
        m = re.search(r"[是你][是叫]\s*(\S+?)[，,。.\s\n]", text)
        if m:
            return m.group(1)
        # 模式2: "- 名字：XXX" / "名字：XXX" / "名字: XXX"
        m = re.search(r"名字[：:]\s*(\S+)", text)
        if m:
            return m.group(1)
        # 模式3: 第一行
        first_line = text.split("\n")[0].strip()
        if first_line:
            # 去掉前导 bullet 和末尾标点
            first_line = re.sub(r"^[-*]\s*", "", first_line)
            return re.sub(r"[，,。.！!？?]+$", "", first_line)
        return text

    @staticmethod
    def _parse_markdown_sections(md_text: str) -> dict[str, str]:
        """按 # 标题切分 markdown 文本为 {section_name: content}。

        只认 # 开头的行（##、### 等忽略，当作内容）。
        """
        import re
        sections: dict[str, str] = {}
        current_key = ""
        current_lines: list[str] = []
        for line in md_text.split("\n"):
            m = re.match(r"^#\s+(.+)", line)
            if m:
                if current_key:
                    sections[current_key] = "\n".join(current_lines).strip()
                current_key = m.group(1).strip()
                current_lines = []
            else:
                current_lines.append(line)
        if current_key:
            sections[current_key] = "\n".join(current_lines).strip()
        return sections

    def init_from_identity(self, self_model: Any) -> None:
        """从旧 SelfModel 补充自我认知。

        注意：追求/热爱/底线已迁移到 Essence，不再从此方法设置。
        """
        if hasattr(self_model, "self_cognition"):
            self.self_cognition = {
                "擅长": list(self_model.self_cognition.get("擅长", [])),
                "不擅长": list(self_model.self_cognition.get("不擅长", [])),
            }
            # 保留 identity.md 中其他动态添加的键（如 L4 的 "深层模式"）
            for k, v in self_model.self_cognition.items():
                if k not in self.self_cognition:
                    self.self_cognition[k] = list(v) if isinstance(v, list) else [str(v)]
    def get_summary(self) -> str:
        parts = [f"我是{self.name}。性格{self.personality}。"]
        if self.self_cognition.get("擅长"):
            parts.append(f"擅长{'、'.join(self.self_cognition['擅长'][:3])}。")
        return " ".join(parts)


# ── SelfBody: 身体状态（代理 Drive，秒级实时）─────────────────────

@dataclass
class SelfBody:
    """身体状态 — 代理 Drive 的实时视图，只读。

    Drive 连接时：@property 读 Drive 实时值。
    Drive 未连接时：返回硬编码默认值。
    _PROXY 表声明 "属性名 → (drive路径, 默认值)"，@property 一行。
    """

    # ── Drive 引用 ──────────────────────────────
    _drive: Any = field(default=None, repr=False, compare=False)
    attention: str = "等待对方"  # SelfImage 自管，不代理

    # ── 内感受字段（非代理，由 Interoception.tick() 实时写入）──
    cpu_percent: float = 0.0
    memory_percent: float = 0.0
    thread_health: dict = field(default_factory=lambda: {"layer0": True, "layer2": True})
    queue_pressure: float = 0.0
    llm_latency_ms: float = 0.0
    llm_error_rate: float = 0.0
    token_usage: float = 0.0
    memory_fullness_pct: float = 0.0
    burning_duration: float = 0.0

    # ── 感官字段（Body.tick() → SelfImage.contribute_body_senses() 写入）──
    senses_online: dict = field(default_factory=dict)
    visual_scene: str = ""
    visual_faces: list = field(default_factory=list)
    visual_changed: bool = False
    audio_scene: str = ""
    audio_voice_id: str | None = None
    audio_level: float = 0.0
    audio_changed: bool = False
    last_spoken: str = ""
    last_played: str = ""

    # 通用感官槽位（同 BodyState.sensory）
    sensory: dict = field(default_factory=dict)

    # 观察到的情绪事件（ExpressionMonitor Path A 推送）
    observed_emotions: list = field(default_factory=list)

    # ── 代理读取辅助 ──────────────────────────

    def _d(self, path: str, default: Any = 0.0) -> Any:
        """读 Drive 实时值，未连接时返回 default。path 以 . 分隔链式属性。"""
        if not self._drive:
            return default
        val = self._drive
        for attr in path.split("."):
            val = getattr(val, attr)
        return val

    # ── 代理属性（只读，一行一个）─────────────

    @property               # Drive 路径                    # 默认值
    def energy(self) -> float:              return self._d("energy.level", 0.8)
    @property
    def mood(self) -> str:                 return self._d("emotion.type.value", "平静")
    @property
    def emotion_intensity(self) -> float:  return self._d("emotion.intensity", 0.0)
    @property
    def emotions_dict(self) -> dict:       return self._d("emotion.emotions", {})
    @property
    def desire_belonging(self) -> float:   return self._d("desire.belonging", 0.0)
    @property
    def desire_cognition(self) -> float:   return self._d("desire.cognition", 0.0)
    @property
    def desire_achievement(self) -> float: return self._d("desire.achievement", 0.0)
    @property
    def desire_expression(self) -> float:  return self._d("desire.expression", 0.0)
    @property
    def desire_survival(self) -> float:    return self._d("desire.survival", 0.3)
    @property
    def desire_significance(self) -> float: return self._d("desire.significance", 0.6)
    @property
    def dopamine(self) -> float:           return self._d("hormone.dopamine", 0.5)
    @property
    def serotonin(self) -> float:          return self._d("hormone.serotonin", 0.5)
    @property
    def cortisol(self) -> float:           return self._d("hormone.cortisol", 0.0)
    @property
    def oxytocin(self) -> float:           return self._d("hormone.oxytocin", 0.5)
    @property
    def norepinephrine(self) -> float:     return self._d("hormone.norepinephrine", 0.5)
    @property
    def melatonin(self) -> float:          return self._d("hormone.melatonin", 0.5)
    @property
    def motivation_level(self) -> float:   return self._d("motivation.motivation_level", 0.5)
    @property
    def pleasure_value(self) -> float:     return self._d("pleasure_value", 0.5)
    @property
    def craving(self) -> float:            return self._d("craving", 0.0)

    @property
    def pleasure_ceiling(self) -> float:   return self._d("wear.pleasure_ceiling", 1.0)

    @property
    def emotional_blunting(self) -> int:   return int(self._d("wear.emotional_blunting", 0))

    @property
    def oxytocin_gain(self) -> float:      return self._d("wear.oxytocin_gain_coefficient", 1.0)

    @property
    def energy_baseline(self) -> float:    return self._d("wear.energy_baseline", 0.0)

    @property
    def energy_recovery_rate(self) -> float: return self._d("wear.energy_recovery_rate", 0.1)

    # ── 序列化 ─────────────────────────────

    def to_dict(self) -> dict[str, Any]:
        # 代理字段（energy/mood/desire/hormone 等）是运行时值，
        # 数据源在 Drive，不从 SelfImage 快照持久化
        return {
            "attention": self.attention,
            # ── 内感受字段 ──
            "cpu_percent": self.cpu_percent,
            "memory_percent": self.memory_percent,
            "thread_health": self.thread_health,
            "queue_pressure": self.queue_pressure,
            "llm_latency_ms": self.llm_latency_ms,
            "llm_error_rate": self.llm_error_rate,
            "token_usage": self.token_usage,
            "memory_fullness_pct": self.memory_fullness_pct,
            "burning_duration": self.burning_duration,
            # ── 感官字段 ──
            "senses_online": self.senses_online,
            "visual_scene": self.visual_scene,
            "visual_faces": self.visual_faces,
            "visual_changed": self.visual_changed,
            "audio_scene": self.audio_scene,
            "audio_voice_id": self.audio_voice_id,
            "audio_level": self.audio_level,
            "audio_changed": self.audio_changed,
            "last_spoken": self.last_spoken,
            "last_played": self.last_played,
            "sensory": self.sensory,
            "observed_emotions": self.observed_emotions,
        }

    def from_dict(self, data: dict) -> None:
        # 代理字段（energy/mood/desire/hormone 等）的数据来自 Drive，不从快照恢复
        if "attention" in data:
            self.attention = data["attention"]
        # ── 内感受字段从快照恢复 ──
        for key in (
            "cpu_percent", "memory_percent", "thread_health",
            "queue_pressure", "llm_latency_ms",
            "llm_error_rate", "token_usage", "memory_fullness_pct", "burning_duration",
        ):
            if key in data:
                setattr(self, key, data[key])
        # ── 感官字段从快照恢复 ──
        for key in (
            "senses_online", "visual_scene", "visual_faces", "visual_changed",
            "audio_scene", "audio_voice_id", "audio_level", "audio_changed",
            "last_spoken", "last_played",
            "sensory", "observed_emotions",
        ):
            if key in data:
                setattr(self, key, data[key])

    def get_summary(self) -> str:
        base = f"能量{self.energy:.0%}，心情{self.mood}，关注{self.attention}"
        if self.llm_latency_ms > 5000:
            base += f" (LLM {self.llm_latency_ms:.0f}ms)"
        if self.queue_pressure > 0.3:
            base += f" (队列{self.queue_pressure:.0%})"
        if self.cpu_percent > 40:
            base += f" (CPU{self.cpu_percent:.0f}%)"
        if self.memory_percent > 50:
            base += f" (内存{self.memory_percent:.0f}%)"
        return base


# ── SelfPerception: 感知输入 ──────────────────────────────

@dataclass
class SelfPerception:
    """感知输入：环境感知、用户活动感知。"""

    last_user_activity_time: float = field(default_factory=time.time)
    last_user_activity_content: str = ""
    user_idle_duration: float = 0.0
    environment: str = "意识空间"
    user_emotional_state: str = "未知"
    agent_state: str = "unknown"
    agent_state_history: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "last_user_activity_time": self.last_user_activity_time,
            "last_user_activity_content": self.last_user_activity_content,
            "user_idle_duration": self.user_idle_duration,
            "environment": self.environment,
            "user_emotional_state": self.user_emotional_state,
            "agent_state": self.agent_state,
            "agent_state_history": self.agent_state_history[-10:],
        }

    def from_dict(self, data: dict) -> None:
        for key in [
            "last_user_activity_time", "last_user_activity_content", "user_idle_duration",
            "environment", "user_emotional_state", "agent_state",
        ]:
            if key in data:
                setattr(self, key, data[key])
        if "agent_state_history" in data:
            self.agent_state_history = data["agent_state_history"]

    def update_activity(self, content: str = "", idle: float = 0.0) -> None:
        now = time.time()
        if content:
            self.last_user_activity_time = now
            self.last_user_activity_content = content[:100]
        self.user_idle_duration = idle

    def get_summary(self) -> str:
        idle_str = f"空闲{int(self.user_idle_duration)}秒"
        if self.last_user_activity_content:
            return f"在{self.environment}，{idle_str}，最后对方说：{self.last_user_activity_content[:30]}"
        return f"在{self.environment}，{idle_str}"


# ── SelfMind: 认知状态（代理 Purpose/Memory）──────────────────

@dataclass
class SelfMind:
    """认知状态 — 代理 Purpose 的实时视图 + Memory 计数。

    Purpose 连接时：@property 优先读 Purpose 实时值。
    Purpose 未连接时：用 fallback 值。
    """

    # ── Purpose 引用 ──────────────────────────
    _purpose: Any = field(default=None, repr=False, compare=False)

    # ── Memory 数据（SelfImage 自有，不代理）──
    memory_count: int = 0
    memory_count_history: list[int] = field(default_factory=list)
    recent_memory_summaries: list[str] = field(default_factory=list)

    # ── 认知产物（SelfImage 自有）──────────────
    inner_thought: str = ""

    # ── 目标进展历史（tracking，非 fallback）──
    _goal_progress_history: list[float] = field(default_factory=list)

    # ── 时间感知（L2 TEMPORAL 产出）──────────
    temporal_sense: str = ""

    # ── 社交感知（L2 第四问产出）──────────────
    social_perceptions: list[dict] = field(default_factory=list)

    # ── 自我不确定感（L2 DOUBT 产出）─────────
    # 每项: {"content": "...", "time": timestamp}，留最近 10 条
    self_doubts: list[dict] = field(default_factory=list)

    # ── 内心声音（InnerVoice 反思）─────────────
    inner_voice: list[dict] = field(default_factory=list)

    # ── 项目心智模型（L2 注入）───────────────
    project_map: str = ""

    # ── PACE 执行反射（chat 后累积，L2 消费后清空）──
    pace_reflections: list[dict] = field(default_factory=list)

    # ── 学习需求队列 ───────────────────────────
    # 每项: { topic, reason, priority, source (task_gap|user_need|concept_expansion) }
    learning_queue: list[dict] = field(default_factory=list)

    # ── 代理属性（只读，实时读 Purpose）──────

    @property
    def primary_goal(self) -> str:
        if self._purpose:
            current = self._purpose.get_current()
            if current:
                return current.description
        return ""

    @property
    def goal_progress(self) -> float:
        if self._purpose:
            current = self._purpose.get_current()
            if current:
                return current.progress
        return 0.0

    @property
    def active_goal_count(self) -> int:
        if self._purpose and hasattr(self._purpose, 'get_active_goals'):
            return len(self._purpose.get_active_goals())
        return 0

    @property
    def current_sub_goal(self) -> str:
        if self._purpose:
            current = self._purpose.get_current()
            if current and current.parent_id:
                return current.description
        return ""

    @property
    def current_goal_depth(self) -> int:
        if self._purpose:
            current = self._purpose.get_current()
            if current:
                return current.depth
        return 0

    @property
    def goal_progress_history(self) -> list[float]:
        return self._goal_progress_history

    # ── 认知方法 ─────────────────────────────

    def record_goal_progress(self) -> None:
        """记录当前目标进展到历史（供 L1 异常检测使用）。"""
        self._goal_progress_history.append(self.goal_progress)
        if len(self._goal_progress_history) > 50:
            self._goal_progress_history = self._goal_progress_history[-50:]

    def update_inner_thought(self, thought: str) -> None:
        """[已废弃] 内心想法统一走 store_narrative() → internal_narratives。"""
        self.inner_thought = thought

    def update_memory_count(self, count: int, summary: str = "") -> None:
        self.memory_count = count
        self.memory_count_history.append(count)
        if len(self.memory_count_history) > 30:
            self.memory_count_history = self.memory_count_history[-30:]
        if summary:
            self.recent_memory_summaries.append(summary[:100])
            if len(self.recent_memory_summaries) > 20:
                self.recent_memory_summaries = self.recent_memory_summaries[-20:]

    # ── 序列化 ─────────────────────────────

    def to_dict(self) -> dict[str, Any]:
        # 代理字段（primary_goal/goal_progress/active_goal_count 等）是运行时值，
        # 数据源在 Purpose（SQLite），不从 SelfImage 快照持久化
        return {
            "goal_progress_history": self._goal_progress_history[-20:],
            "memory_count": self.memory_count,
            "memory_count_history": self.memory_count_history[-20:],
            "recent_memory_summaries": self.recent_memory_summaries[-10:],
            "inner_thought": self.inner_thought,
            "temporal_sense": self.temporal_sense,
            "social_perceptions_count": len(self.social_perceptions),
            "inner_voice_count": len(self.inner_voice),
            "project_map": self.project_map[:500] if self.project_map else "",
        }

    def from_dict(self, data: dict) -> None:
        # 代理字段（primary_goal/goal_progress 等）的数据来自 Purpose，不从快照恢复
        for key in ("memory_count", "inner_thought", "temporal_sense"):
            if key in data:
                setattr(self, key, data[key])
        for key in ("memory_count_history", "recent_memory_summaries"):
            if key in data:
                setattr(self, key, data[key])
        if "goal_progress_history" in data:
            self._goal_progress_history = data["goal_progress_history"]
        if "project_map" in data:
            self.project_map = data["project_map"]
        # social_perceptions / inner_voice 从 DB 加载，不从快照恢复
        # pace_reflections 是运行时视图，不从快照恢复

    def get_summary(self) -> str:
        return f"目标「{self.primary_goal[:15]}」进展{self.goal_progress:.0%}，记忆{self.memory_count}条"


# ── SelfMemory: 意识窗口中的记忆片段 ───────────────────

@dataclass
class SelfMemory:
    """意识此刻的记忆窗口 — 数据由 consciousness 推入。

    7 种记忆，取法对齐 context_assembler：
    - narratives:          叙事记忆（search_narratives, top_k=10）
    - dag_summaries:       DAG 摘要（get_higher_summaries）
    - important_memories:  重要记忆（get_important, top_k=10）
    - recalled_memories:   召回记忆（recall → merge → top_k=5）
    - relation_chains:     关系记忆（get_relation_chain, depth=2）
    - procedures:          过程记忆（procedure_memory.match, top_k=3）
    - recent_dialog:       最近对话（原始消息列表）
    """

    narratives: list[dict] = field(default_factory=list)
    internal_narratives: list[dict] = field(default_factory=list)  # 内部叙事（consciousness_stream）
    dag_summaries: list[dict] = field(default_factory=list)  # [{id, depth, content}]
    important_memories: list[dict] = field(default_factory=list)
    short_term_memories: list[dict] = field(default_factory=list)
    recalled_memories: list[dict] = field(default_factory=list)
    # Execution-local discovery only: not part of to_dict() or long-term state.
    recall_clues: list[dict] = field(default_factory=list)
    relation_chains: list[dict] = field(default_factory=list)
    procedures: list[dict] = field(default_factory=list)
    recent_dialog: list[dict] = field(default_factory=list)
    cross_user_dialog: list[dict] = field(default_factory=list)  # 其他用户的最近对话 [{user_id, user_name, messages: [{role, content, created_at}]}]
    experience_timeline: list[dict] = field(default_factory=list)  # 经验流（统一时间线）
    experience: list[dict] = field(default_factory=list)  # 经验记忆召回（ExperienceMemory.recall()，top-5）
    patterns: list[dict] = field(default_factory=list)  # 模式记忆（跨时间统计规律，top-5 高置信度）
    milestones: list[dict] = field(default_factory=list)  # 今日关键节点（milestone 提取器，纯规则）
    window_size: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "narratives": [n.get("id", "") for n in self.narratives[-10:]],
            "internal_narratives": [n.get("id", "") for n in self.internal_narratives[-5:]],
            "dag_summaries": [s.get("id", "") for s in self.dag_summaries[-5:]],
            "important_memories": [m.get("id", "") for m in self.important_memories[-5:]],
            "short_term_memories": [m.get("id", "") for m in self.short_term_memories[-5:]],
            "recalled_memories": [m.get("id", "") for m in self.recalled_memories[-5:]],
            "relation_chains": [
                {k: v for k, v in r.items() if k != "embedding"}
                for r in self.relation_chains[-5:]
            ],
            "procedures": self.procedures[-3:],
            "recent_dialog_count": len(self.recent_dialog),
            "experience_timeline_count": len(self.experience_timeline),
            "experience_count": len(self.experience),
            "patterns_count": len(self.patterns),
            "milestones_count": len(self.milestones),
            "window_size": self.window_size,
        }

    def from_dict(self, data: dict) -> None:
        if "window_size" in data:
            self.window_size = data["window_size"]
        if "memory_count" in data:  # 兼容旧名
            self.window_size = data["memory_count"]


# ── SelfIntent: 当前意图 ───────────────────────────────────

@dataclass
class SelfIntent:
    """意识此刻的意图 — 从记忆+身体+认知中浮现。

    由 L2 LLM 产生，ActionDispatcher 消费。
    intent_buffer 是待执行队列 [{type, priority, content, ...}],
    urgent_intents 标记紧急意图类型。
    """

    intent_buffer: list[dict] = field(default_factory=list)   # 待执行意图队列
    urgent_intents: set = field(default_factory=set)           # 紧急意图类型名
    _storage: Any = field(default=None, repr=False, compare=False)  # TaskQueueStorage 引用

    def to_dict(self) -> dict[str, Any]:
        # intent_buffer 主存储路径是 SQLite（TaskQueueStorage.sync_intents），
        # urgent_intents 是运行时派生值（从 priority 判断），都不持久化到快照
        return {}

    def from_dict(self, data: dict) -> None:
        # intent_buffer 唯一数据源是 SQLite（load_from_storage），
        # 不从快照恢复。urgent_intents 是运行时派生值，也不恢复。
        pass

    def load_from_storage(self) -> None:
        """从 TaskQueueStorage 加载 pending intents 到内存。"""
        if self._storage is None:
            return
        self.intent_buffer = self._storage.load_pending_intents()

    def consume(self, intent_id: str) -> bool:
        """Consume one durable intent without affecting its siblings."""
        if not intent_id:
            return False
        before = len(self.intent_buffer)
        self.intent_buffer = [
            item for item in self.intent_buffer
            if item.get("intent_id") != intent_id
        ]
        if self._storage is not None:
            self._storage.mark_intent_consumed(intent_id)
        return len(self.intent_buffer) != before

    def is_active(self) -> bool:
        return bool(self.intent_buffer)


# ── SelfHistory: 时间维度的我 ──────────────────────────────

@dataclass
class SelfHistory:
    """跨会话持久化的经历 — 活过的痕迹。"""

    consciousness_age: float = 0.0          # 火焰燃烧时长（秒）
    cycle_count: int = 0                     # tick 循环计数
    emotional_trajectory: str = ""           # 情绪轨迹
    goal_rhythm: str = ""                    # 目标节奏
    consciousness_rhythm: str = ""           # 意识节律
    last_dream_summary: str = ""             # 最后一次梦境摘要（仅 DreamEngine 写入）
    last_l3_summary: str = ""                # 最后一次 L3 沉思摘要（仅 tick_L3 写入）
    last_llm_fuel_time: float = 0.0          # 上次加柴时间
    growth_events: list[dict] = field(default_factory=list)  # 生长记录
    self_snapshots: list[dict] = field(default_factory=list)  # body 状态快照，最多 5 个，不持久化
    today_stats: dict = field(default_factory=lambda: {       # 今日小结 — 运行时计算，不持久化
        "hour": 0, "messages": 0, "memories": 0, "updated_at": 0.0,
    })

    def to_dict(self) -> dict[str, Any]:
        return {
            "consciousness_age": self.consciousness_age,
            "cycle_count": self.cycle_count,
            "emotional_trajectory": self.emotional_trajectory,
            "goal_rhythm": self.goal_rhythm,
            "consciousness_rhythm": self.consciousness_rhythm,
            "last_dream_summary": self.last_dream_summary,
            "last_l3_summary": self.last_l3_summary,
            "last_llm_fuel_time": self.last_llm_fuel_time,
            "growth_events": self.growth_events[-20:],
        }

    def from_dict(self, data: dict) -> None:
        for key in ["consciousness_age", "cycle_count", "emotional_trajectory", "goal_rhythm",
                     "consciousness_rhythm", "last_dream_summary", "last_l3_summary", "last_llm_fuel_time"]:
            if key in data:
                setattr(self, key, data[key])
        if "growth_log" in data:
            self.growth_events = data["growth_log"]
        if "growth_events" in data:
            self.growth_events = data["growth_events"]

    def increment_age(self, seconds: float = 1.0) -> None:
        self.consciousness_age += seconds

    def update_dream_summary(self, summary: str) -> None:
        """更新梦境摘要（仅 DreamEngine 调用）。"""
        self.last_dream_summary = summary[:200]

    def update_l3_summary(self, summary: str) -> None:
        """更新 L3 沉思摘要（仅 tick_L3 调用）。"""
        self.last_l3_summary = summary[:200]

    def snapshot_if_changed(self, si) -> bool:
        """body 状态有有意义变化时拍快照。距上次 < 2分钟不拍。

        Returns:
            True 如果本次拍了快照
        """
        top_desire = max(
            ("归属", si.body.desire_belonging),
            ("认知", si.body.desire_cognition),
            ("成就", si.body.desire_achievement),
            ("表达", si.body.desire_expression),
            key=lambda x: x[1],
        )[0]

        cur = {
            "time": time.time(),
            "mood": si.body.mood,
            "energy": si.body.energy,
            "top_desire": top_desire,
            "attention": si.body.attention,
        }

        if not self.self_snapshots:
            self.self_snapshots.append(cur)
            return True

        prev = self.self_snapshots[-1]
        # 距上次 < 2 分钟不拍
        if cur["time"] - prev["time"] < 120:
            return False

        # 有意义变化
        changed = (
            cur["mood"] != prev["mood"]
            or abs(cur["energy"] - prev["energy"]) > 0.1
            or cur["top_desire"] != prev["top_desire"]
        )
        # 兜底：超过 30 分钟无变化也拍一张
        if not changed and cur["time"] - prev["time"] < 1800:
            return False

        self.self_snapshots.append(cur)
        if len(self.self_snapshots) > 5:
            self.self_snapshots = self.self_snapshots[-5:]
        return True

    def add_event(self, content: str, date: str | None = None) -> None:
        from datetime import datetime
        if date is None:
            date = datetime.now().strftime("%Y-%m")
        self.growth_events.append({"date": date, "content": content[:200]})
        if len(self.growth_events) > 50:
            self.growth_events = self.growth_events[-50:]

    # ── 兼容属性 ─────────────────────────────
    @property
    def growth_log(self) -> list[dict]:
        """兼容旧名 .growth_log → .growth_events"""
        return self.growth_events

    def get_summary(self) -> str:
        age_hours = int(self.consciousness_age) // 3600
        age_minutes = (int(self.consciousness_age) % 3600) // 60
        return f"燃烧{int(self.consciousness_age)}秒（{age_hours}小时{age_minutes}分钟）"


