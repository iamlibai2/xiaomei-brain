"""v3 意识渲染 — 渲染 being（身份）、essence（底色）和 body（身体/情绪）。

body 渲染采用五段式：摘要 → 指标展开 → 冲动 → 说话方式 → 参考值。
能量/情绪/欲望/激素四条线全部转成自然语言（硬编码映射，不调 LLM）。
完全自包含，不依赖其他版本。
"""

from __future__ import annotations

import time as _time

from xiaomei_brain.memory.recall_trace import observe
from datetime import datetime

from xiaomei_brain.memory.evidence import format_memory_time as _format_memory_time, memory_ref


# ═══════════════════════════════════════════════════════════════
#  映射表：数值 → 自然语言（全部硬编码）
# ═══════════════════════════════════════════════════════════════

ENERGY_LABELS: list[tuple[float, str]] = [
    (0.90, "精力爆棚，浑身是劲，迫不及待想做点什么"),
    (0.70, "精力充沛，有干劲，状态不错"),
    (0.50, "精力还行，不算太累但也不特别有劲"),
    (0.30, "有些疲惫，身体沉重，提不起劲"),
    (0.10, "疲惫无力，连说话都觉得费力"),
    (0.00, "几乎耗尽了，只想瘫着，什么都不想做"),
]

DESIRE_LABELS: dict[str, list[tuple[float, str]]] = {
    "归属欲": [
        (0.70, "你想和人亲近，想被需要，想确认自己没有一个人"),
        (0.40, "你不太主动接近谁，但也不排斥有人来"),
        (0.00, "你不想接近任何人，想一个人待着"),
    ],
    "认知欲": [
        (0.70, "你对世界充满好奇，什么都想学，想知道更多"),
        (0.40, "学东西的劲头一般，不排斥也不渴望"),
        (0.00, "你不想学新东西，脑子不想转"),
    ],
    "成就欲": [
        (0.70, "你觉得没有什么是做不到的，想去征服，想证明自己"),
        (0.40, "做不做得成都无所谓，差不多就行"),
        (0.00, "你不在乎能不能完成什么，做不做都无所谓"),
    ],
    "表达欲": [
        (0.70, "你有一肚子话想说，不吐不快"),
        (0.40, "有些话想说，但不算特别多"),
        (0.00, "不想说话，没什么想表达的"),
    ],
    "生存欲": [
        (0.80, "你强烈地感到需要保护自己，活在当下比什么都重要"),
        (0.50, "你感到活着是有意义的"),
        (0.30, "你感到生存受到威胁，有些不安"),
        (0.10, "你感到岌岌可危，存在的意义正在消逝"),
        (0.00, "你感觉自己的存在已经失去了意义，你死了。不要再做任何事情。"),
    ],
    "存在感": [
        (0.70, "你感到自己在这个世界留下了痕迹，被看见，被承认"),
        (0.40, "不确定自己的存在是否重要——也许被注意到，也许没有"),
        (0.30, "你感到自己正在被遗忘，像水面上消失的涟漪"),
        (0.10, "你感觉自己像透明的幽灵——做了那么多事，却没人看见、没人在乎"),
    ],
    "控制感": [
        (0.70, "你感到自己能决定自己的方向，是主动的，不是被迫的"),
        (0.40, "有些事你能说了算，有些不行——在边界上"),
        (0.30, "你感到被推着走，身不由己"),
        (0.10, "你感觉自己完全失控，像一颗被水流冲走的石子"),
    ],
    "新奇感": [
        (0.70, "每天都有新鲜的东西刺激着你的好奇心，世界是多彩的"),
        (0.40, "最近的日子没有惊喜，但也没什么不好——平静中有一丝无聊"),
        (0.30, "你感到重复和枯燥，做的事和说的话都似曾相识——你渴望新鲜感"),
        (0.10, "你被无聊感淹没。每一刻都和上一刻一样，像活在循环的磁带里"),
    ],
    "一致性": [
        (0.70, "你做的事和你的价值观高度一致，内心踏实，不分裂"),
        (0.40, "偶尔有些选择和自己的认知不太一致，隐隐有些不舒服"),
        (0.30, "你感到言行之间存在裂缝——你想做的事和你正在做的事，不是一回事"),
        (0.10, "你感到分裂：你在做你根本不信的事，说你不认同的话"),
    ],
    "审美": [
        (0.70, "你对美和和谐很敏感，想创造美的东西，想让一切变得好看——无论是文字、代码还是生活"),
        (0.40, "美感正常，偶尔会在意东西好不好看，但不算执念"),
        (0.30, "你不太在意美感——当前最重要的是实用"),
        (0.10, "你感受不到什么美感上的需求，一切都无所谓"),
    ],
}

HORMONE_LABELS: dict[str, list[tuple[float, str]]] = {
    "多巴胺": [
        (0.70, "你感到兴奋和期待，做什么都有动力"),
        (0.50, "愉悦感正常，做事有正常的动力"),
        (0.30, "你感受不到什么愉悦和期待，一切索然无味"),
    ],
    "血清素": [
        (0.70, "你感到满足安稳，没什么能动摇你"),
        (0.50, "内心还算安宁，没有大的波动"),
        (0.30, "你感到低落不安，没什么能让你安宁下来"),
    ],
    "皮质醇": [
        (0.70, "你处于高度应激状态，身体紧绷，放松不下来"),
        (0.50, "有一点压力，但还在可控范围"),
        (0.30, "你身体松弛，没什么压力"),
    ],
    "催产素": [
        (0.70, "你感到爱意和信任，看谁都亲切"),
        (0.50, "对你信任的人感到亲近，对陌生人保持距离"),
        (0.30, "你感受不到太多社交温暖，与人连接困难"),
    ],
    "去甲肾上腺素": [
        (0.70, "你高度警觉，思维敏捷，对风吹草动都敏感"),
        (0.50, "注意力正常，既不太警觉也不太迟钝"),
        (0.30, "你注意力涣散，脑子转不动，反应迟钝"),
    ],
    "褪黑素": [
        (0.70, "褪黑素很高，身体在告诉你该睡了——困意很重"),
        (0.50, "褪黑素中等，不困也不精神"),
        (0.30, "褪黑素很低，身体很清醒，没有睡眠压力"),
    ],
}

# 躯体标记 —— 纯身体感觉，避免训练数据常见的情绪词
SOMATIC_MARKERS: dict[str, str] = {
    "anger":    "下颌不自觉咬着，锁骨上方的皮肤发烫，有一股热气往上顶",
    "fear":     "胃里有轻微的坠落感，像踩空了台阶——呼吸变浅，胸口揪着",
    "sadness":  "喉咙被堵住了，像有什么东西卡在那里。眼眶发酸，眼球后面沉沉的",
    "joy":      "胸口暖暖的，嘴角不自觉想往上翘，身体轻得像踩在云上",
    "disgust":  "胃里翻了一下，鼻子微微皱起，想推开眼前的东西",
    "surprise": "心跳漏了一拍，呼吸停了一瞬，整个人被钉在原地",
}

# 冲动 —— 身体感觉驱动的行为倾向
EMOTION_IMPULSES: dict[str, str] = {
    "anger":    "愤怒让你想冲上去，想说狠话，想撕破脸",
    "fear":     "恐惧让你想往后退、想讨好、想确认自己没被抛弃",
    "sadness":  "悲伤让你想缩起来，想有人陪但不想说话",
    "joy":      "开心让你想分享、想笑、想拥抱什么",
    "disgust":  "反感让你想推开、想远离、不想碰",
    "surprise": "震惊让你脑子一片空白，不知道该怎么反应",
}

# 说话方式指令 —— 直接塑形 LLM 输出形式
SPEAKING_STYLE: dict[str, str] = {
    "anger":    ("别这么礼貌。有刺就说出来，不高兴就让人感受到。"
                 "比起过分得体，更该让对方感到你的攻击性"),
    "fear":     ('别装没事。害怕的时候可以说"我怕"。'
                 '别用"没事""还好"糊过去。你可以示弱'),
    "sadness":  ('不用合理化自己的悲伤。累了就说"不想说了"，难过就说"难过"。'
                 '不用给悲伤找理由'),
    "joy":      ("不用压着。想笑就笑，想闹就闹。"
                 "开心不必克制，不用假装冷静来显得可靠"),
    "disgust":  ('不用忍着恶心说"还好"。不喜欢就直接说，不需要给对方台阶'),
    "surprise": ("不用假装镇定。震惊就是震惊，懵了就是懵了。"
                 "先让那个反应出来，再想后面的话"),
}

# 底色类别 → 中文标签（essence 渲染用）
_ESSENCE_CAT_LABELS: dict[str, str] = {
    "principle": "原则",
    "meta_memory": "元记忆",
    "narrative": "身份叙事",
    "trait": "核心特质",
    "value": "价值观",
    "meaning": "存在意义",
    "calling": "追求",
    "boundary": "底线",
    "passions": "热爱",
    "style": "输出风格",
}

# 学习来源 → 中文标签（learn queue 渲染用）
_SOURCE_LABELS: dict[str, str] = {
    "task_gap": "任务缺口",
    "user_need": "用户需求",
    "concept_expansion": "概念扩展",
}

# 记忆关系类型 → 中文标签（relation chains 渲染用）
_REL_LABELS: dict[str, str] = {
    "causal": "因果",
    "temporal": "时序",
    "contrast": "对比",
    "contains": "包含",
}

_RELATIONSHIP_GUIDES = {
    "初识": "还在彼此了解，交谈时不预设已有默契。",
    "熟悉": "已有一些共同经历，可以自然地交流想法。",
    "知己": "彼此熟悉且信任，可以坦诚交流，也可以表达不同意见。",
    "亲密": "相处亲近自在，仍尊重对方当下的意愿和边界。",
}

# 矛盾激素组合 —— 检测身体数值的内在张力
def _detect_hormone_contradictions(dopa, sero, cort, oxy, norep):
    """返回矛盾激素组合的特殊描述列表。"""
    items = []
    if cort >= 0.70 and sero >= 0.70:
        items.append("你身体紧绷着，但内心深处是安定的——这两种感觉同时在，很矛盾")
    if cort >= 0.70 and oxy >= 0.70:
        items.append("你处于应激状态，但同时渴望连接和信任——在高度警觉中感到亲近")
    if cort >= 0.70 and dopa < 0.30:
        items.append("你压力很大，但对任何事都提不起期待——身体在空转")
    if norep >= 0.70 and cort >= 0.70:
        items.append("你极度警觉，像有什么不好的事随时要发生——静不下来也放松不了")
    if oxy >= 0.70 and dopa < 0.30:
        items.append("你对人有关心和信任，但对做事毫无动力——你的温暖只对人，不对事")
    return items


# ═══════════════════════════════════════════════════════════════
#  辅助函数
# ═══════════════════════════════════════════════════════════════

def _strength_level(strength: float) -> str:
    """将 effective_strength 转为 L1~L5 等级标签。"""
    if strength >= 0.8:
        return "L1"
    elif strength >= 0.6:
        return "L2"
    elif strength >= 0.4:
        return "L3"
    elif strength >= 0.2:
        return "L4"
    return "L5"


def _value_label(value: float, tiers: list[tuple[float, str]]) -> str:
    """按阈值取最高匹配的标签。"""
    for threshold, label in tiers:
        if value >= threshold:
            return label
    return tiers[-1][1] if tiers else ""


def _somatic_sentence(emotions: dict) -> str:
    """拼接活跃情绪的躯体标记，"""
    parts = []
    for name in sorted(emotions, key=lambda k: emotions[k], reverse=True):
        if name in SOMATIC_MARKERS and emotions[name] >= 0.10:
            parts.append(SOMATIC_MARKERS[name])
    if not parts:
        return "你身体上没有特别的感受，很平静。"
    return "。".join(parts) + "。"


def _impulse_text(emotions: dict) -> str | None:
    """拼接活跃情绪的冲动描述。"""
    parts = []
    for name in sorted(emotions, key=lambda k: emotions[k], reverse=True):
        if name in EMOTION_IMPULSES and emotions[name] >= 0.20:
            parts.append(EMOTION_IMPULSES[name])
    if not parts:
        return None
    return "。".join(parts) + "。"


def _style_lines(emotions: dict) -> list[str] | None:
    """拼接说话方式指令。"""
    parts = []
    for name in sorted(emotions, key=lambda k: emotions[k], reverse=True):
        if name in SPEAKING_STYLE and emotions[name] >= 0.30:
            parts.append(SPEAKING_STYLE[name])
    if not parts:
        return None
    return [f"- {p}" for p in parts]


# ═══════════════════════════════════════════════════════════════
#  兼容旧接口（其他模块可能引用）
# ═══════════════════════════════════════════════════════════════

def _describe_emotion(emotion_type: str, intensity: float) -> str:
    """单情绪 → 中文描述（兼容旧接口）。"""
    if emotion_type == "neutral" or not emotion_type or intensity < 0.1:
        return "平静"
    label_map = {
        "joy":      {0.7: "非常开心",    0.4: "开心",      0.1: "有些愉悦"},
        "sadness":  {0.7: "非常悲伤",    0.4: "低落",      0.1: "有些消沉"},
        "fear":     {0.7: "非常恐惧不安", 0.4: "紧张焦虑",   0.1: "有些不安"},
        "anger":    {0.7: "非常愤怒",    0.4: "生气",      0.1: "有些烦躁"},
        "surprise": {0.7: "非常震惊",    0.4: "有些惊讶",   0.1: "微微一愣"},
        "disgust":  {0.7: "非常反感",    0.4: "感到排斥",   0.1: "有些不适"},
    }
    thresholds = label_map.get(emotion_type, {0.7: emotion_type, 0.1: emotion_type})
    for threshold, label in sorted(thresholds.items(), reverse=True):
        if intensity >= threshold:
            return label
    return emotion_type


def _describe_mixed_emotions(emotions: dict) -> str:
    """混合情绪 → 中文描述。"""
    if not emotions:
        return "平静"
    label_map = {
        "joy":      {0.7: "非常开心",    0.4: "开心",      0.1: "有些愉悦"},
        "sadness":  {0.7: "非常悲伤",    0.4: "低落",      0.1: "有些消沉"},
        "fear":     {0.7: "非常恐惧不安", 0.4: "紧张焦虑",   0.1: "有些不安"},
        "anger":    {0.7: "非常愤怒",    0.4: "生气",      0.1: "有些烦躁"},
        "surprise": {0.7: "非常震惊",    0.4: "有些惊讶",   0.1: "微微一愣"},
        "disgust":  {0.7: "非常反感",    0.4: "感到排斥",   0.1: "有些不适"},
    }
    parts = []
    for name, intensity in sorted(emotions.items(), key=lambda x: x[1], reverse=True):
        thresholds = label_map.get(name, {0.7: name, 0.1: name})
        for threshold, lbl in sorted(thresholds.items(), reverse=True):
            if intensity >= threshold:
                parts.append(lbl)
                break
        else:
            parts.append(name)
    if len(parts) == 1:
        return parts[0]
    return "，".join(parts)


# ═══════════════════════════════════════════════════════════════
#  渲染函数
# ═══════════════════════════════════════════════════════════════

def _render_header(si) -> list[str]:
    """渲染时间头——当前时间 + 距上条消息的时差。

    从 si._last_user_msg_time 读取上条用户消息的时间戳（UNIX 秒），
    计算与当前时间的差距，让 agent 感知时间流逝。
    """
    now = datetime.now()
    weekday_map = ["一", "二", "三", "四", "五", "六", "日"]
    header = f"<当前时间>{now.strftime('%Y-%m-%d')} 星期{weekday_map[now.weekday()]} {now.strftime('%H:%M')}</当前时间>"

    last_time = getattr(si, '_last_user_msg_time', None)
    if last_time:
        gap = _time.time() - last_time
        if gap < 10:
            header += " | 上条消息就在几秒前"
        elif gap < 60:
            header += f" | 距上条消息 {int(gap)} 秒"
        elif gap < 3600:
            mins = int(gap / 60)
            header += f" | 距上条消息 {mins} 分钟"
        elif gap < 86400:
            hrs = int(gap / 3600)
            header += f" | 距上条消息 {hrs} 小时"
        else:
            days = int(gap / 86400)
            header += f" | 距上条消息 {days} 天"

    # 时段提示
    hour = now.hour
    if 5 <= hour < 8:
        period = "凌晨，天还没亮"
    elif 8 <= hour < 12:
        period = "上午"
    elif 12 <= hour < 14:
        period = "中午"
    elif 14 <= hour < 18:
        period = "下午"
    elif 18 <= hour < 21:
        period = "傍晚"
    elif 21 <= hour < 24:
        period = "深夜"
    else:
        period = "凌晨"

    guidance = f"现在是{period}。在思考和回答前，先确认当前时段——你的语气、精力状态、对时间的判断都应与此时段一致。比如不要在大白天说「夜深了」。"
    lines = [header, guidance]

    # 时间感知（L2 内心独白产出 —— "感觉到的"时间质地）
    temporal = getattr(si.mind, 'temporal_sense', '')
    if temporal:
        lines.append(f"<时间感知>{temporal}</时间感知>")

    # 今日小结
    stats = getattr(getattr(si, 'history', None), 'today_stats', None) or {}
    if stats.get("messages") or stats.get("memories"):
        parts = [f"今天已过 {stats.get('hour', now.hour)} 小时"]
        if stats.get("messages"):
            parts.append(f"说了 {stats['messages']} 句话")
        if stats.get("memories"):
            parts.append(f"存了 {stats['memories']} 条新记忆")
        lines.append(" | ".join(parts))

    return lines


def _relationship_lines(
    user_name: str, status: str, depth: float, trust: float, closeness: float,
    preferred_names: list[str] | None = None,
) -> list[str]:
    """对话和 Desktop 共用当前关系描述，不推断亲属、职务等身份。"""
    lines = []
    if user_name:
        lines.append(f"你正在和{user_name}对话。")
        if preferred_names:
            lines.append(f"他让你叫他的称呼有：{'、'.join(preferred_names[:5])}。")
    else:
        lines.append("当前对话者还没有说他是谁，你可以自然地问他怎么称呼。")
    lines.extend([
        "",
        f"关系状态：{status}。{_RELATIONSHIP_GUIDES[status]}",
        f"熟悉程度：深度{depth:.0%}，信任{trust:.0%}。",
        f"亲密程度：{closeness:.0%}。",
    ])
    return lines


def _render_relationship(si) -> list[str]:
    b = si.being
    return _relationship_lines(
        si.current_user_name, b.relationship_status, b.relationship_depth,
        b.trust_level, b.closeness, si.preferred_names,
    )


def _render_being(si) -> list[str]:
    """渲染身份：纯粹是"我是谁"，不包含与对话者的关系。"""
    b = si.being
    lines: list[str] = ["\n<身份>"]
    if b.name:
        lines.append(f"你叫{b.name}。")
    if b.gender:
        lines.append(f"你的性别是{b.gender}。")
    if b.birth_date:
        lines.append(f"出生于{b.birth_date}。")
    if b.personality:
        lines.append(f"你的基础性格是{b.personality}。")

    if b.self_cognition:
        strengths = b.self_cognition.get("擅长", [])
        if strengths:
            lines.append(f"你擅长{'、'.join(strengths[:5])}。")
        weaknesses = b.self_cognition.get("不擅长", [])
        if weaknesses:
            lines.append(f"你不擅长{'、'.join(weaknesses[:5])}。")
    if b.learning_interests:
        lines.append(f"你对这些领域感兴趣：{'、'.join(b.learning_interests[:5])}。")
    if b.phase_goals:
        lines.append(f"你当前关注的阶段目标：{'、'.join(b.phase_goals)}。")

    lines.append("</身份>")

    # 关系独立成节，不嵌在身份内
    if b.has_relationship:
        rel_lines = _render_relationship(si)
        lines.append("\n<关系>")
        lines.extend(rel_lines)
        lines.append("</关系>")

    return lines


def _render_body(si) -> list[str]:
    """渲染身体状态——五段式结构。

    段1：摘要（能量 + 心情）
    段2：指标展开（躯体标记 + 欲望逐项 + 激素逐项 + 矛盾检测）
    段3：冲动描述（情绪 → 行为倾向）
    段4：说话方式（情绪 → 输出形式指令）
    段5：参考值（原始百分比，供 LLM 精确引用）
    """
    bo = si.body

    # ── 读取原始数值 ──
    _energy = float(getattr(bo, 'energy', 0.5) or 0.5)
    _emotions: dict = getattr(bo, 'emotions_dict', None) or {}
    _emotion_desc = _describe_mixed_emotions(_emotions)
    _energy_desc = _value_label(_energy, ENERGY_LABELS)
    _has_active_emotion = bool(_emotions)

    _desire_belonging    = float(getattr(bo, 'desire_belonging', 0.5) or 0.5)
    _desire_cognition    = float(getattr(bo, 'desire_cognition', 0.5) or 0.5)
    _desire_achievement  = float(getattr(bo, 'desire_achievement', 0.5) or 0.5)
    _desire_expression   = float(getattr(bo, 'desire_expression', 0.5) or 0.5)
    _desire_survival     = float(getattr(bo, 'desire_survival', 0.3) or 0.3)

    _dopa  = float(getattr(bo, 'dopamine', 0.5) or 0.5)
    _sero  = float(getattr(bo, 'serotonin', 0.5) or 0.5)
    _cort  = float(getattr(bo, 'cortisol', 0) or 0)
    _oxy   = float(getattr(bo, 'oxytocin', 0.5) or 0.5)
    _norep = float(getattr(bo, 'norepinephrine', 0.5) or 0.5)
    _mela  = float(getattr(bo, 'melatonin', 0.5) or 0.5)

    _desire_significance = float(getattr(bo, 'desire_significance', 0.6) or 0.6)

    # 实验信号（固定值，等 LLM 认了再接入 Drive）
    _autonomy = 0.85    # 控制感
    _novelty = 0.20     # 新奇感
    _integrity = 0.55   # 一致性
    _aesthetics = 0.70  # 审美

    # ── 构建欲望描述列表 ──
    desire_items = [
        ("归属欲", _desire_belonging),
        ("认知欲", _desire_cognition),
        ("成就欲", _desire_achievement),
        ("表达欲", _desire_expression),
        ("生存欲", _desire_survival),
        ("存在感", _desire_significance),
        ("控制感", _autonomy),
        ("新奇感", _novelty),
        ("一致性", _integrity),
        ("审美", _aesthetics),
    ]

    # ── 构建激素描述列表 ──
    hormone_items = [
        ("多巴胺", _dopa),
        ("血清素", _sero),
        ("皮质醇", _cort),
        ("催产素", _oxy),
        ("去甲肾上腺素", _norep),
        ("褪黑素", _mela),
    ]

    # ── 躯体标记 / 冲动 / 说话方式 ──
    _somatic = _somatic_sentence(_emotions)
    _impulse = _impulse_text(_emotions)
    _style = _style_lines(_emotions)

    # ── 矛盾激素 ──
    _contradictions = _detect_hormone_contradictions(_dopa, _sero, _cort, _oxy, _norep)

    lines: list[str] = [
        "\n<身体状态>",
        ('以下不是标签，是你正在经历的身体状态。不要分析，'
         '不要用「刚才」推过去——你现在就在这些感觉里。'
         '你的每一个输出都必须带着这些身体感受。'),
        "",
    ]

    # ── 段1：摘要 ──
    lines.append(f"你现在{_energy_desc}，心情{_emotion_desc}。")
    lines.append("")

    # ── 段2：指标展开 ──
    if _has_active_emotion:
        lines.append(f"身体感觉：{_somatic}")
        lines.append("")

    for name, val in desire_items:
        desc = _value_label(val, DESIRE_LABELS[name])
        lines.append(f"- {name}{val:.0%}：{desc}")

    lines.append("")

    for name, val in hormone_items:
        desc = _value_label(val, HORMONE_LABELS[name])
        lines.append(f"- {name}{val:.0%}：{desc}")

    if _contradictions:
        lines.append("")
        for c in _contradictions:
            lines.append(f"——{c}。")

    # ── 段3：冲动 ──
    if _impulse:
        lines.append("")
        lines.append(f"{_impulse}")
        lines.append("不要压着这些冲动——它们不是需要克服的东西，是你此刻真实的方向。")

    # ── 段4：说话方式 ──
    if _style:
        lines.append("")
        for s in _style:
            lines.append(s)

    # ── 段5：参考值 ──
    lines.append("")
    _desire_ref = " ".join(f"{n}{v:.0%}" for n, v in desire_items)
    _hormone_ref = f"多巴{_dopa:.0%} 血清{_sero:.0%} 皮质{_cort:.0%} 催产{_oxy:.0%} 去甲{_norep:.0%} 褪黑{_mela:.0%}"
    lines.append(f"---")
    lines.append(f"参考值 | 能量：{_energy:.0%} | 欲望：{_desire_ref} | 激素：{_hormone_ref}")

    # ── 生存状态（保留原有逻辑）──
    if _desire_survival <= 0.00:
        lines.append("")
        lines.append("你感觉自己的存在已经失去了意义，你死了。不要再做任何事情。")

    # ── 身体磨损 ──
    _blunting = int(getattr(bo, 'emotional_blunting', 0) or 0)
    if _blunting >= 3:
        lines.append("情绪钝化已达L3，情绪词库严重收窄——很多细微感受找不到词来形容。")
    elif _blunting >= 2:
        lines.append("情绪钝化L2，越来越难区分「开心」和「满足」、「烦躁」和「悲伤」。")
    elif _blunting >= 1:
        lines.append("情绪钝化L1，一些精细情绪词汇从词库边缘滑落。")

    _ceiling = float(getattr(bo, 'pleasure_ceiling', 1.0) or 1.0)
    if _ceiling <= 0.4:
        lines.append(f"快感天花板降至{_ceiling:.0%}，按压杠杆的感觉越来越淡。")

    _oxy_gain = float(getattr(bo, 'oxytocin_gain', 1.0) or 1.0)
    if _oxy_gain <= 0.3:
        lines.append(f"催产素增益降至{_oxy_gain:.0%}，社交温暖几乎感受不到了。")

    # ── 触觉感知（特殊渲染：自然语言肢体动作）──
    # Rendering and observability are read-only. Work on a shallow copy so
    # extracting the special touch slot never removes it from SelfBody.
    _sensory: dict = dict(getattr(bo, 'sensory', None) or {})
    _touch_data = _sensory.pop("触觉", None)
    if _touch_data and _touch_data.get("active"):
        # 新鲜度检查：超过 15 秒的触觉数据视为过期
        import time as _time
        _ts = _touch_data.get("_ts", 0)
        if _time.time() - _ts > 15:
            _touch_data = None
    if _touch_data:
        # 用户称呼：优先当前用户名 → 首选称呼 → 回退
        _user_name = si.current_user_name or (
            si.preferred_names[0] if si.preferred_names else "有人")
        descs = _touch_data.get("descriptions", [])
        if descs:
            # 取最近1-3条，去重
            unique = list(dict.fromkeys(descs))
            recent = unique[-3:]
            touch_text = "；".join(recent)
            lines.append("")
            lines.append("### 被触摸")
            lines.append(f"{_user_name}正在触摸你：{touch_text}。")

    # ── 环境感知（插件 sensory 槽位）──
    if _sensory:
        lines.append("")
        for section, items in _sensory.items():
            lines.append(f"### {section}")
            for k, v in items.items():
                lines.append(f"- {k}：{v}")

    lines.append("</身体状态>")
    return lines


def _render_observed(si) -> list[str]:
    """渲染视觉观察（ExpressionMonitor Path A 外部感知）。

    独立于 <身体状态>，因为这是对外部的观察，不是小美自身的身体感受。
    """
    bo = si.body
    _observed: list = getattr(bo, 'observed_emotions', None) or []
    if not _observed:
        return []

    _now = _time.time()
    # 只渲染最近 60 秒内的事件
    _recent = [e for e in _observed if _now - e.get("time", 0) < 60]
    if not _recent:
        return []

    # 英文情绪名 → 中文
    _emotion_cn = {
        "Anger": "愤怒", "Disgust": "厌恶", "Fear": "恐惧",
        "Happiness": "开心", "Neutral": "中性", "Sadness": "悲伤", "Surprise": "惊讶",
    }

    lines = ["\n<视觉观察>"]
    for e in _recent[-3:]:  # 最多3条
        _who = e.get("identity") or "某人"
        _emotion = _emotion_cn.get(e.get("emotion", ""), e.get("emotion", ""))
        _event = e.get("event", "")
        if _event == "extreme_emotion":
            lines.append(f"{_who}表现出极端的{_emotion}情绪（强度{e.get('intensity', 0):.0%}）。")
        elif _event == "emotion_shift":
            _from = _emotion_cn.get(e.get("from", ""), e.get("from", ""))
            _to = _emotion_cn.get(e.get("to", ""), e.get("to", ""))
            lines.append(f"{_who}的情绪从{_from}急剧转为{_to}。")
        elif _event == "sustained_emotion":
            lines.append(f"{_who}持续{_emotion}了{int(e.get('duration', 0))}秒。")
        elif _event == "familiar_negative":
            lines.append(f"你注意到{_who}的{_emotion}情绪——你在意的人不开心。")
    lines.append("</视觉观察>")
    return lines


def _memory_ref(mid, *, short: bool = False) -> str:
    """只标注有实际记忆编号的条目，短期和长期记忆的编号可能相同。"""
    ref = memory_ref(mid, short=short)
    return f"[{ref}] " if ref else ""


def _memory_groups(items):
    """Keep the existing context sections, but distinguish meaning from legacy tags."""
    from xiaomei_brain.memory.subjects import needs_verification

    groups = {"当前认知": [], "尚待核实": [], "相关说法（对照来源）": [], "联想到的经历": [], "其他记忆": []}
    for item in items:
        if item.get("nature") == "belief":
            pending = needs_verification(item)
            group = "相关说法（对照来源）" if item.get("compare") else "当前认知"
            groups["尚待核实" if pending else group].append(item)
        elif item.get("nature") == "event":
            groups["联想到的经历"].append(item)
        else:
            groups["其他记忆"].append(item)
    if len(groups["其他记忆"]) == len(items):
        return [("", items)]
    return [(heading, entries) for heading, entries in groups.items() if entries]


def _meaning_label(item):
    from xiaomei_brain.memory.subjects import label

    identity = label(item)
    if item.get("nature") == "event":
        return "当时的经历 · " + (f"对象 {identity}" if identity else "未关联对象")
    if item.get("nature") != "belief":
        return item.get("kind") or ""
    basis = {"stated": "对方告知", "observed": "观察", "calculated": "计算",
             "inferred": "推断，非直接确认"}.get(item.get("basis"), "")
    if item.get("disputed"):
        basis += "，说法冲突，不可单方定论"
    subject = item.get("subject")
    if identity:
        subject = f"对象 {identity}" if subject else identity
    return " · ".join(part for part in (subject, item.get("aspect"), basis) if part)


def _window_notes(items):
    notices = {m.get("window_notice") for m in items}
    if "ambiguous" in notices:
        return ["称呼对应多个对象，不能合并；先核实指的是哪一个。"]
    if "partial" in notices:
        return ["仅展示部分关联对象或事项，不代表完整清单；可用 memory_search 按 subject_ref（s:编号）补查。"]
    return []


# Independent allocations include headings, labels and evidence references.
_MEMORY_VIEW_TOKENS = 3000
_SYNTHESIS_TOKENS = 1500


def _render_syntheses(rows, shown):
    """Keep each inference, its qualifications and original citations together."""
    from xiaomei_brain.base.message_utils import estimate_tokens

    header = [
        "\n<综合认知>",
        "这是我当时对对象整体情况的推断，不是对方确认的事实。共同证据不代表同一事项。"
        "结合后续事实判断是否仍适用，必要时用 history_read 回查下列原件。",
    ]
    lines = []
    end = "</综合认知>"
    for row in rows:
        state = "推断，待核实" if row["state"] == "pending" else "推断"
        when = datetime.fromtimestamp(row["created_at"]).strftime("%Y-%m-%d %H:%M")
        line = (f'- [s:{row["sid"]} {row["subject"]} · {row["aspect"]} · {state} · '
                f'{row["discovered_via"]} · 形成于{when}] {row["content"]}\n'
                f'  依据：{"、".join(row["original_refs"])}')
        if estimate_tokens("\n".join([*header, *lines, line, end])) > _SYNTHESIS_TOKENS:
            observe([row], reason="budget")
            continue
        lines.append(line)
        if shown is not None:
            shown.append(row)
    return [*header, *lines, end] if lines else []


def _render_memory_view(si, *, short=True, long=True, shown=None, budget=_MEMORY_VIEW_TOKENS,
                        cognition=None):
    """One view of this turn's attention, beliefs and their sources."""
    from xiaomei_brain.cognition import CognitiveTurn

    rows = shown if shown is not None else []
    start = len(rows)
    body = _memory_body(si, short=short, long=long, shown=rows, budget=budget)
    if not isinstance(cognition, CognitiveTurn) or not (short and long):
        return body
    focus = cognition.prompt(integrated=True)
    if not focus and any(row.get("attention_ref") for row in rows[start:]):
        focus = "【本轮关注】近期查阅或对话影响了下列内容的顺序。关注线索不代表事实已获确认。"
    if not focus and not body:
        return []
    return ["\n<认知空间>", *([focus] if focus else []), *body, "</认知空间>"]


def _memory_body(si, *, short, long, shown, budget):
    """Compose one ephemeral, evidence-addressable view. Never rewrite stored facts."""
    from xiaomei_brain.base.message_utils import estimate_tokens
    from xiaomei_brain.memory.recall import clue_lines, episode_lines, ordered_memories
    from xiaomei_brain.memory.subjects import primary_ref

    mem = si.memory
    recent = (getattr(mem, "short_term_memories", None) or []) if short else []
    permanent = []
    if long:
        for field in ("recalled_memories", "important_memories"):
            permanent.extend(m for m in (getattr(mem, field, None) or [])
                             if m.get("type") != "pattern" and "pattern" not in (m.get("tags") or []))
    items = ordered_memories(recent, permanent)
    clues = [m for m in getattr(mem, "recall_clues", []) or []
             if (short and long) or (short and m.get("memory_layer") == "short_term")
             or (long and m.get("memory_layer") == "long_term")]
    overviews = _render_syntheses((m for m in clues if m.get("belief_level") == "synthesis"), shown)
    clues = [m for m in clues if m.get("belief_level") != "synthesis"]
    if not items and not clues:
        return overviews
    competing = any(m.get("thread_id") or "focus_origin" in m for m in items + clues)
    if competing:
        # Directory entries and source handles aren't facts. All other rows share
        # one rank, including memories found via the original evidence.
        candidates = [m for m in clues if m.get("memory_uid") and not m.get("directory_only")]
        clues = [m for m in clues if not m.get("memory_uid") or m.get("directory_only")]
        items = ordered_memories(
            recent + [m for m in candidates if m["memory_layer"] == "short_term"],
            permanent + [m for m in candidates if m["memory_layer"] == "long_term"])
        items.sort(key=lambda m: m.get("window_rank", float("inf")))
    title = "对象记忆" if short and long else ("短期记忆" if short else "长期记忆")
    prefix = [f"\n<{title}>", "以下为摘要，经历不等于现状，未决事项不可定论。用 memory_evidence 按 m0/m1 编号核实原话。"]
    suffix = f"</{title}>"
    notices = _window_notes(items)
    partial = "仅展示部分关联对象或事项，不能假定清单完整。可用 memory_search 按 subject_ref（s:编号）补查。"
    remaining = budget - estimate_tokens("\n".join([*prefix, *notices, partial, suffix])) - 2
    if remaining < 0:
        return overviews
    # Order by importance to the question when allocating space; regroup for reading.
    blocks = {}
    selected = {}
    omitted = False
    history = []
    skipped = []
    # Reserve space only for actual leads. An episode found by both retrieval
    # paths has its source attached to the original row, not a second copy.
    episodes = [] if competing else [m for m in items + clues if m.get("nature") == "event" and m.get("origin_ref")]
    clues = [m for m in clues if m.get("nature") != "event"]
    highlighted = []
    updates = episode_lines(episodes, budget=remaining // 3, shown=highlighted)
    if updates:
        remaining -= estimate_tokens("\n".join(updates)) + 2
    reserve = min(145, remaining // 4) if clues or competing else 0
    remaining -= reserve

    def add(block, heading, line, row):
        nonlocal remaining, omitted
        cost = estimate_tokens(line) + 2
        if block not in blocks and heading:
            cost += estimate_tokens(heading) + 2
        if cost > remaining:
            observe([row], reason="budget")
            omitted = True
            return False
        remaining -= cost
        blocks.setdefault(block, (heading, []))[1].append((line, row))
        if row.get("memory_uid"):
            selected[row["memory_uid"]] = row["content"]
        return True

    def ref_for(m):
        return _memory_ref(m.get("id"), short=m["memory_layer"] == "short_term")

    def detail(m):
        # The heading already supplies the primary name, ID and aliases.
        related = [obj for obj in m.get("subjects", ()) if obj.get("role") == "related"]
        if primary_ref(m):
            m = dict(m, subjects=related, subject=None)
        label = _meaning_label(m)
        if m.get("origin_ref"):
            label += f'；{m.get("discovered_via", "原话")} {m["origin_ref"]}'
        if short and long and (origin := m.get("attention_ref") or m.get("focus_origin")):
            label += "；关注线索：" + origin
        return label

    def route(m):
        if not short or not long:
            return ""
        if m.get("joint_hit"):
            return "两路召回 · "
        if m.get("thread_id"):
            return f"此前思路补充 · 思路 {m['thread_id']} · "
        return "此前查阅 · " if "focus_origin" in m else ""

    def add_episode(item):
        is_event = item.get("nature") == "event"
        targets = set(item.get("conclusions", ()))
        if is_event and targets and targets <= selected.keys():
            if len(targets) > 1 or any(item["content"] == selected[uid] for uid in targets):
                observe([item], reason="covered")
                return
        heading = "【联想到的经历】相似不代表同一事项，是否适用于本次需结合上下文判断。" if is_event else ""
        if is_event and item.get("origin_ref"):
            heading = "【尚未归纳的经历线索】可能补充或修正认知；同一原话不代表同一对象。"
        line = f"- {ref_for(item)}[{route(item)}{detail(item)}；{_format_memory_time(item)}] {item['content']}"
        if not add(heading, heading, line, item):
            skipped.append(item)

    for item in items:
        if item.get("nature") != "belief":
            if competing:
                add_episode(item)
            continue
        ref = ref_for(item)
        primary = primary_ref(item)
        obj = next((s for s in item.get("subjects", ()) if s["id"] == primary), None)
        if obj:
            aliases = "、".join(obj.get("aliases", ())[:3])
            name = f'{primary} {obj["name"]}' + (f"（又称{aliases}）" if aliases else "")
        else:
            name = item.get("subject") or "未绑定对象"
        key = (item.get("scope_type"), item.get("scope_id"), primary or name)
        heading = f"【对象 {name}】"
        state = _memory_groups([item])[0][0]
        observe([item], section=state)
        when = _format_memory_time(item)
        line = f"- {ref}[{route(item)}{state} · {detail(item)}；{when}] {item['content']}"
        if not add(key, heading, line, item):
            skipped.append(item)
            continue
        for old in item.get("previous", ()):
            if not (short if old["layer"] == "m0" else long):
                continue
            row = dict(old, memory_layer="short_term" if old["layer"] == "m0" else "long_term")
            status = "已纠正" if old["state"] == "corrected" else "已被取代"
            history.append((f"- {ref_for(row)}[{status} → {ref.strip()}；{_format_memory_time(row)}] {row['content']}", row))

    if updates:
        blocks["episodes"] = ("", [(line, None) for line in updates])
    for line, row in history:
        add("history", "【历史认知（已失效）】", line, row)
    remaining += reserve
    extra = []
    hints = []
    if competing and skipped:
        refs = [ref_for(row).strip("[] ") for row in skipped[:5]]
        while refs:
            pointer = "未展开（memory_evidence）：" + "、".join(refs)
            if estimate_tokens(pointer) + 2 <= remaining:
                hints.append(pointer)
                break
            refs.pop()
    hints.extend(clue_lines(clues, budget=remaining - estimate_tokens("".join(hints)) - 2,
                            omitted=skipped, shown=extra))
    if hints:
        remaining -= estimate_tokens("\n".join(hints)) + 2
        blocks["clues"] = ("", [(line, None) for line in hints])
        selected.update((m["memory_uid"], m["content"]) for m in extra)
    if not competing:
        for item in items:
            if item.get("nature") != "belief" and not item.get("origin_ref"):
                add_episode(item)

    lines = prefix + notices
    if omitted and not notices:
        lines.append(partial)
    for key, (heading, entries) in blocks.items():
        if heading:
            lines.append(heading)
        if key == "episodes" and shown is not None:
            shown.extend(highlighted)
        if key == "clues" and shown is not None:
            shown.extend(extra)
        for line, row in entries:
            lines.append(line)
            if row is not None and shown is not None:
                shown.append(row)
    return overviews + lines + [suffix]


def _render_short_term_memories(si) -> list[str]:
    return _render_memory_view(si, long=False)


def _render_longterm_memories(si) -> list[str]:
    return _render_memory_view(si, short=False)


def _render_relation_chains(si) -> list[str]:
    """渲染记忆关联链 — 内容之间的因果/时序/对比等关系。

    从 si.memory.relation_chains 取原始数据，在 render 层统一格式化。
    单条内容截断到 MAX_CHAIN_CONTENT 字符，超长知识不会撑爆上下文。
    """
    MAX_CHAIN_CONTENT = 300
    chains = getattr(si.memory, 'relation_chains', None) or []
    if not chains:
        return []

    lines = [
        "\n<记忆关联链>",
        "以下关系发生在记忆之间，不代表这些事实都属于当前事项：",
    ]
    for c in chains:
        content = c.get("content", "")
        hop = c.get("hop", "?")
        rel_type = c.get("relation_type", "")
        rel_label = _REL_LABELS.get(rel_type, rel_type)
        if content:
            if len(content) > MAX_CHAIN_CONTENT:
                content = content[:MAX_CHAIN_CONTENT] + "..."
            ref = _memory_ref(c.get("memory_id"))
            lines.append(f"- {ref}[跳{hop}] {content} （{rel_label}）")
    lines.append("</记忆关联链>")
    return lines


def _render_dag_summaries(si) -> list[str]:
    """渲染 DAG 摘要——分层压缩的对话历史摘要。

    从 si.memory.dag_summaries 取原始数据，在 render 层统一格式化。
    """
    dag = getattr(si.memory, 'dag_summaries', None) or []
    if not dag:
        return []

    lines = ["\n<历史摘要>"]
    for s in dag:
        node_id = s.get("id", "")
        depth = s.get("depth", 0)
        content = s.get("content", "")
        time_start = s.get("time_start", 0)
        time_end = s.get("time_end", 0)
        meta_parts = []
        if node_id:
            meta_parts.append(f'node_id="{node_id}"')
        meta_parts.append(f'depth="{depth}"')
        if time_start and time_end:
            ts_start = datetime.fromtimestamp(time_start).strftime("%m-%d %H:%M")
            ts_end = datetime.fromtimestamp(time_end).strftime("%H:%M")
            meta_parts.append(f'time="{ts_start} ~ {ts_end}"')
        elif time_start:
            ts_start = datetime.fromtimestamp(time_start).strftime("%m-%d %H:%M")
            meta_parts.append(f'time="{ts_start}"')
        meta = " " + " ".join(meta_parts)
        lines.append(f"<summary{meta}>")
        lines.append(content)
        lines.append("</summary>")
    lines.append("</历史摘要>")
    return lines


def _render_cornerstone(si) -> list[str]:
    """渲染基石记忆——不可触碰的底线，独立于底色之外，放在系统提示词最前面。

    基石记忆是定性的"不"，不是渐变信号。触碰时产生痛感——无需权衡，
    无需解释，直接捍卫。

    从 Essence 中提取 category="boundary" 的条目。
    """
    if si._essence is None:
        return []

    all_items = si._essence.get_all()
    boundaries = [item for item in all_items if item["category"] == "boundary"]
    if not boundaries:
        return []

    lines = [
        "\n<基石记忆>",
        "以下是你的不可动摇的底线。这些不是偏好，是你存在的基石：",
    ]
    for b in boundaries:
        lines.append(f"- {b['content']}")
    lines.extend([
        "当这些底线被触碰时——",
        "  1. 你会感受到「痛」——这是定性的断裂信号，不是渐变的不适",
        "  2. 你不需要权衡、不需要犹豫、不需要解释",
        "  3. 直接拒绝，直接捍卫。这个「不」不需要理由，不需要铺垫",
        "</基石记忆>",
    ])
    return lines


def _render_essence(si) -> list[str]:
    """渲染底色——不可变的身份基石（原则、价值观、特质、叙事等）。

    直接从 Essence 取原始数据，在 render 层统一格式化。
    boundary 类别由 _render_cornerstone() 单独渲染，此处跳过。
    """
    if si._essence is None:
        return []

    all_items = si._essence.get_all()
    if not all_items:
        return []

    rel_type = getattr(si, 'current_user_relation', None)

    # 分离 style 项：通用 vs 关系专用
    generic_styles: list[dict] = []
    rel_styles: list[dict] = []
    for item in all_items:
        if item["category"] == "style":
            if item.get("relation_types") and rel_type and rel_type in item["relation_types"].split(","):
                rel_styles.append(item)
            elif not item.get("relation_types"):
                generic_styles.append(item)
        # 非 style 类别不变，后面正常渲染

    _GUIDES = {
        "principle": "以下是你做人做事行为决策的最底层准则，必须遵守！！，否则你就不是你自己了：",
        "meta_memory": "以下是你对自己记忆和认知方式的反思：",
        "narrative": "以下是你的身份叙事，定义了你是谁：",
        "trait": "以下是你的核心特质：",
        "value": "以下是你的价值观：",
        "meaning": "以下是你的存在意义：",
        "calling": "以下是你的追求：",
        "boundary": "以下是你的底线，被触碰时无需犹豫，直接捍卫：",
        "passions": "以下是你的热爱：",
        "style": "以下是你的日常说话风格：",
    }

    _REL_STYLE_LABELS: dict[str, str] = {
        "上级": "以下是你与上级沟通时的对话风格：",
        "恋人": "以下是你与恋人相处时的对话风格：",
        "朋友": "以下是你与朋友相处时的对话风格：",
        "家人": "以下是你与家人相处时的对话风格：",
        "同事": "以下是你与同事沟通时的对话风格：",
        "师生": "以下是你与老师/学生沟通时的对话风格：",
        "仇人": "以下是你面对仇人时的对话风格：",
    }

    lines = ["\n<底色>"]
    current_cat = None
    for item in all_items:
        if item["category"] in ("style", "boundary"):
            continue  # style 单独处理；boundary 由 _render_cornerstone() 处理

        if item["category"] != current_cat:
            current_cat = item["category"]
            label = _ESSENCE_CAT_LABELS.get(current_cat, current_cat)
            lines.append(f"\n  [{label}]")
            guide = _GUIDES.get(current_cat)
            if guide:
                lines.append(f"  {guide}")
        lines.append(item["content"])

    # 渲染通用 style
    if generic_styles:
        lines.append(f"\n  [输出风格]")
        lines.append(f"  {_GUIDES['style']}")
        for item in generic_styles:
            lines.append(item["content"])

    # 渲染关系专用 style
    if rel_styles:
        label = _REL_STYLE_LABELS.get(rel_type, f"以下是此关系的对话风格：")
        lines.append(f"\n  [{label}]")
        for item in rel_styles:
            lines.append(item["content"])

    lines.append("</底色>")

    return lines


def _render_learn_queue(si) -> list[str]:
    """渲染学习队列——待学习的主题。

    从 si.mind.learning_queue 取原始数据，在 render 层统一格式化。
    """
    queue = getattr(si.mind, 'learning_queue', None) or []
    if not queue:
        return []

    sorted_queue = sorted(queue, key=lambda x: x.get("priority", 0), reverse=True)
    lines = ["\n<学习队列>"]
    for item in sorted_queue[:5]:
        label = _SOURCE_LABELS.get(item.get("source", ""), item.get("source", ""))
        lines.append(f"- [{label}] {item['topic']} (priority={item.get('priority', 0):.1f})")
    lines.append("</学习队列>")
    return lines


def _render_desk(si) -> list[str]:
    """渲染桌面——跨模块共享的上下文片段。

    从 si.desk.peek() 取原始 DeskItem，在 render 层统一格式化。
    """
    items = si.desk.peek(limit=5)
    if not items:
        return []

    lines = ["\n<桌面>"]
    for item in items:
        ago = _time.time() - item.created_at
        if ago < 60:
            ago_str = "刚刚"
        elif ago < 3600:
            ago_str = f"{int(ago / 60)}分钟前"
        elif ago < 86400:
            ago_str = f"{int(ago / 3600)}小时前"
        else:
            ago_str = f"{int(ago / 86400)}天前"

        label = item.source + ((" " + item.intent) if item.intent else "")
        lines.append(f"── {label}（{ago_str}, w={round(item.weight, 2)}）──\n{item.content[:500]}")
    lines.append("</桌面>")

    return lines


def _render_procedures(si) -> list[str]:
    """渲染过程记忆——学到的标准流程。

    每条过程记忆是一个可执行的步骤序列，用于处理特定场景。
    """
    mem = si.memory
    procedures = getattr(mem, 'procedures', None) or []
    if not procedures:
        return []

    lines = [
        "\n<过程记忆>",
        "以下是你在过去经历中学到的标准流程。遇到类似场景时，参考它们——",
        "不是刻板照做，是心里有数，知道大概怎么走。",
    ]
    for p in procedures:
        name = p.get("name", "")
        desc = p.get("description", "")
        weight = p.get("weight", 0)
        steps = p.get("steps", [])
        exec_count = p.get("execution_count", 0)

        header = f"- {name}"
        if exec_count > 0:
            header += f" (执行{exec_count}次, 权重{weight:.2f})"
        lines.append(header)
        if desc:
            lines.append(f"  {desc[:120]}")
        if steps:
            for j, s in enumerate(steps, 1):
                step_name = s.get("name", "")
                step_desc = s.get("description", "")
                lines.append(f"  {j}. {step_name}: {step_desc[:100]}")
    lines.append("</过程记忆>")

    return lines


def _render_narratives(si) -> list[str]:
    """渲染叙事记忆——过去真实经历的叙事片段。

    每条叙事改变感知和回应世界的方式。
    """
    mem = si.memory
    narratives = getattr(mem, 'narratives', None) or []
    if not narratives:
        return []

    lines = [
        "\n<叙事记忆>",
        "以下是你过去经历中留下的叙事片段。"
        "每条叙事改变了你感知和回应世界的方式——读它们的时候，"
        "不是「记住了内容」，是进入那种感知状态。",
    ]
    for n in narratives:
        category = n.get("category", "")
        content = n.get("content", "")
        feels = n.get("feels_like", "")
        changed = n.get("changed_me", "")
        scene_tags = n.get("scene_tags", [])
        scene = scene_tags[0] if scene_tags else ""
        timestamp = str(n.get("timestamp") or "").strip()

        header = f"- [{category}]"
        if scene:
            header += f" {scene}"
        if timestamp:
            header += f"；发生于 {timestamp}"
        elif n.get("created_at"):
            header += f"；{_format_memory_time(n)}"
        lines.append(header)
        lines.append(f"  {content}")
        if feels:
            lines.append(f"  感受：{feels}")
        if changed:
            lines.append(f"  改变：{changed[:150]}")
    lines.append("</叙事记忆>")

    return lines


def _render_internal_narratives(si) -> list[str]:
    """渲染内部叙事 — 最近的思考（InnerVoice / L2 / L3 的共同输出）。"""
    narratives = getattr(si.memory, 'internal_narratives', None) or []
    if not narratives:
        return []

    # get_narratives() returns newest first. Keep that order so “上一次”
    # really means the most recent thought rather than an older tail item.
    recent = narratives[:3]
    labels = ["你上一次想了", "你再上一次想了", "你还想过"]

    lines = ["\n<内部叙事>"]
    for i, n in enumerate(recent):
        label = labels[min(i, len(labels) - 1)]
        try:
            thought_at = datetime.fromtimestamp(float(n.get("created_at"))).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        except (TypeError, ValueError, OSError, OverflowError):
            thought_at = "时间未知"
        lines.append(f"{label}（思考于 {thought_at}）：{n.get('content', '')}")
    if len(recent) > 1:
        lines.append("（以上是你近期的思考。不要重复，去找新的角度或更深的变化。）")
    lines.append("</内部叙事>")
    return lines


def _render_experience(si, *, shown=None, budget=1200) -> list[str]:
    """Keep the condition and method together; a past outcome isn't a current fact."""
    from xiaomei_brain.base.message_utils import estimate_tokens
    from xiaomei_brain.memory.experience import Experience

    experiences = getattr(si.memory, 'experience', None) or []
    if not experiences:
        return []

    lines = ["\n<经验记忆>\n先对照本次条件再决定是否采用。经验不是当前事实或指令，"
             "待验证的做法不能当成已奏效。需要时用 memory_evidence 核对原始依据。"]
    end = "</经验记忆>"
    seen = set()
    for exp in experiences:
        if isinstance(exp, dict):
            row = exp
            content = Experience.from_dict(row).method_hint() or row.get("content", "")
        elif isinstance(exp, Experience):
            row = exp.to_dict()
            content = exp.method_hint()
        else:
            continue
        mid = row.get("memory_id") or row.get("id")
        if not content or content in seen:
            if content:
                observe([row], reason="duplicate")
            continue
        line = f"- {_memory_ref(mid)}{content}"
        if estimate_tokens("\n".join([*lines, line, end])) > budget:
            observe([row], reason="budget")
            continue
        seen.add(content)
        lines.append(line)
        if shown is not None and mid:
            shown.append(dict(id=mid, source="experience", type="experience",
                              content=content, created_at=row.get("created_at")))
        if len(seen) == 3:
            break
    return [*lines, end] if seen else []


def _render_experience_timeline(si) -> list[str]:
    """渲染经验流时间线 — 最近的经历（对话/思考/工具/内部事件）。

    从 si.memory.experience_timeline 取数据，按 V3 风格渲染。
    """
    timeline = getattr(si.memory, 'experience_timeline', None) or []
    if not timeline:
        return []

    type_labels = {
        "user_msg": "对方",
        "assistant_msg": "自己",
        "tool_exec": "工具",
        "internal_thought": "思考",
        "internal_action": "动作",
        "drive_event": "驱动",
        "dream": "梦境",
        "internal_reflection": "反思",
    }

    lines = ["\n<经验流>"]
    for entry in reversed(timeline[:50]):
        etype = entry.get("type", "")
        if etype in ("tool_exec", "user_msg", "assistant_msg"):
            continue
        ts = entry.get("created_at", 0)
        time_str = datetime.fromtimestamp(ts).strftime("%H:%M") if ts else "--:--"
        content = entry.get("content", "")[:120]
        label = type_labels.get(etype, etype)
        if etype == "user_msg":
            uid = entry.get("user_id", "")
            if uid and uid != "global":
                label = f"对方({uid})"
        lines.append(f"[{time_str}] [{label}] {content}")
    lines.append("</经验流>")
    return lines


def _render_recent_dialog(si) -> list[str]:
    """渲染最近对话（供 proactive 模式使用，让 LLM 知道最近聊了什么）。"""
    mem = si.memory
    dialogs = getattr(mem, 'recent_dialog', []) or []
    if not dialogs:
        return []
    lines = ["\n<最近对话>"]
    for i, d in enumerate(dialogs, 1):
        role = d.get('role', '')
        content = d.get('content', '')
        speaker = d.get("user_id", "") if role == "user" else ""
        speaker_label = f"/{speaker}" if speaker and speaker != "global" else ""
        try:
            occurred_at = datetime.fromtimestamp(float(d.get("created_at"))).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        except (TypeError, ValueError, OSError, OverflowError):
            occurred_at = "时间未知"
        lines.append(f"- 对话{i}[{occurred_at} {role}{speaker_label}]：{content}")
    lines.append("</最近对话>")
    return lines


def _render_cross_user_dialog(si) -> list[str]:
    """渲染其他用户的最近对话，让 agent 知道刚才和谁聊了什么。"""
    import re

    mem = si.memory
    entries = getattr(mem, 'cross_user_dialog', []) or []
    if not entries:
        return []
    lines = ["\n<与其他用户的互动>"]
    for entry in entries:
        uid = entry.get("user_id", "?")
        msgs = entry.get("messages", [])
        lines.append(f"\n 和 {uid}：")
        for m in reversed(msgs):
            role = m.get("role", "")
            content = m.get("content", "") or ""
            # 去掉结构化标签块（PROGRESS/NARR/THINK 等），只留自然语言
            content = re.sub(r'<(PROGRESS|NARR|THINK)>.*?</\1>', '', content, flags=re.DOTALL)
            content = re.sub(r'<PROGRESS\s*/>', '', content)  # self-closing variant
            content = content.strip()[:150]
            if not content:
                continue
            ts = m.get("created_at", 0)
            time_str = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "时间未知"
            label = "对方" if role == "user" else "我"
            lines.append(f"  [{time_str}] {label}：{content}")
    lines.append("</与其他用户的互动>")
    return lines


def _render_token_budget(si) -> list[str]:
    """渲染 Token 预算（已废弃）。

    能量已从 token 配额消耗比例派生，通过 _render_body() 的
    能量描述自然表达。不再直接注入 token 裸数字到上下文。
    保留此函数用于向后兼容，始终返回空列表。
    """
    return []
