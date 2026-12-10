"""「家庭与社交」管理面板视图与表单解析。

将家庭成员、群聊策略、主动搭话目标池比例、屏蔽名单统一在面板管理，保存后立即写入 state 表热生效。
"""
from __future__ import annotations

import html
import os
import urllib.parse
from typing import Any

from .brain import read_text
from .social import MODE_LABELS, MODES, PRESET_ROLES, SocialConfig


def _esc(s: Any) -> str:
    return html.escape(str(s), quote=True)


def parse_social_form(form: dict[str, list[str]]) -> dict[str, Any]:
    """将表单数组字段还原为 normalize(strict=True) 所需的字典结构。"""
    def vals(name: str) -> list[str]:
        return form.get(name) or []

    m_qqs = vals("member_qq")
    m_roles = vals("member_role")
    m_notes = vals("member_note")
    m_weights = vals("member_weight")
    m_dms = set(vals("member_dm"))
    m_pros = set(vals("member_proactive"))
    m_admins = set(vals("member_admin"))
    m_rows = vals("member_row")

    members: list[dict[str, Any]] = []
    n_members = max(len(m_qqs), len(m_roles), len(m_notes), len(m_rows))
    for i in range(n_members):
        row_key = m_rows[i] if i < len(m_rows) else str(i)
        qq = m_qqs[i] if i < len(m_qqs) else ""
        role = m_roles[i] if i < len(m_roles) else ""
        note = m_notes[i] if i < len(m_notes) else ""
        weight = m_weights[i] if i < len(m_weights) else "1"
        if not qq.strip() and not role.strip() and not note.strip():
            continue
        members.append({
            "qq": qq,
            "role": role,
            "note": note,
            "dm": row_key in m_dms,
            "proactive": row_key in m_pros,
            "weight": weight,
            "admin": row_key in m_admins,
        })

    g_ids = vals("group_id")
    g_names = vals("group_name")
    g_modes = vals("group_mode")
    g_chances = vals("group_chance")
    g_cooldowns = vals("group_cooldown")
    g_weights = vals("group_weight")
    g_pros = set(vals("group_proactive"))
    g_rows = vals("group_row")

    groups: list[dict[str, Any]] = []
    n_groups = max(len(g_ids), len(g_names), len(g_rows))
    for i in range(n_groups):
        row_key = g_rows[i] if i < len(g_rows) else str(i)
        gid = g_ids[i] if i < len(g_ids) else ""
        gname = g_names[i] if i < len(g_names) else ""
        if not gid.strip() and not gname.strip():
            continue
        groups.append({
            "id": gid,
            "name": gname,
            "mode": g_modes[i] if i < len(g_modes) else "at_only",
            "chance": g_chances[i] if i < len(g_chances) else "0.7",
            "cooldown": g_cooldowns[i] if i < len(g_cooldowns) else "6",
            "proactive": row_key in g_pros,
            "weight": g_weights[i] if i < len(g_weights) else "1",
        })

    b_qqs = vals("blocked_qq")
    b_notes = vals("blocked_note")
    blocked: list[dict[str, str]] = []
    for i in range(max(len(b_qqs), len(b_notes))):
        qq = b_qqs[i] if i < len(b_qqs) else ""
        note = b_notes[i] if i < len(b_notes) else ""
        if not qq.strip() and not note.strip():
            continue
        blocked.append({"qq": qq, "note": note})

    return {
        "members": members,
        "groups": groups,
        "blocked": blocked,
        "restrict_groups": "1" in vals("restrict_groups"),
        "default_mode": (vals("default_mode") or ["at_only"])[0],
        "family_note": (vals("family_note") or [""])[0],
    }


def _member_card(idx: int | str, m: dict[str, Any], *, template: bool = False) -> str:
    rk = str(idx)
    qq = "" if template else m.get("qq", "")
    role = "" if template else m.get("role", "")
    note = "" if template else m.get("note", "")
    weight = "1" if template else f"{float(m.get('weight', 1.0)):g}"
    dm = "checked" if (True if template else m.get("dm", True)) else ""
    pro = "checked" if (True if template else m.get("proactive", True)) else ""
    adm = "checked" if (False if template else m.get("admin", False)) else ""
    return f"""
<div class="social-row" data-social-row="member">
  <input type="hidden" name="member_row" value="{_esc(rk)}">
  <div class="social-row-grid">
    <label class="social-field"><span>QQ 号</span>
      <input type="text" name="member_qq" value="{_esc(qq)}" placeholder="例如 2930210286" inputmode="numeric" data-pool-qq>
    </label>
    <label class="social-field"><span>角色称呼（唯一，用于 @转换）</span>
      <input type="text" name="member_role" list="preset-roles" value="{_esc(role)}" placeholder="如 爸爸 / 妈妈 / 奶奶" data-pool-label>
    </label>
    <label class="social-field"><span>主动搭话权重</span>
      <input type="number" name="member_weight" value="{_esc(weight)}" min="0" max="1000" step="0.1" data-pool-weight>
    </label>
    <div class="social-switches">
      <label class="social-check"><input type="checkbox" name="member_dm" value="{_esc(rk)}" {dm} data-pool-dm><span>允许私聊互动</span></label>
      <label class="social-check"><input type="checkbox" name="member_proactive" value="{_esc(rk)}" {pro} data-pool-pro><span>加入主动私聊</span></label>
      <label class="social-check"><input type="checkbox" name="member_admin" value="{_esc(rk)}" {adm}><span>管理员权限</span></label>
    </div>
    <label class="social-field social-span-full"><span>角色人物设定 / 相处备注（对话时拼入提示词）</span>
      <textarea name="member_note" rows="2" placeholder="年龄辈分、性格偏好、小鱼对其说话的态度...">{_esc(note)}</textarea>
    </label>
  </div>
  <div class="social-row-foot">
    <span class="chip chip-cyan" data-pool-badge>主动占比 --</span>
    <button type="button" class="btn-danger-ghost btn-sm" data-social-remove>移除成员</button>
  </div>
</div>"""


def _group_card(idx: int | str, g: dict[str, Any], *, template: bool = False) -> str:
    rk = str(idx)
    gid = "" if template else g.get("id", "")
    name = "" if template else g.get("name", "")
    mode = "at_only" if template else g.get("mode", "at_only")
    chance = "0.7" if template else f"{float(g.get('chance', 0.7)):g}"
    cooldown = "6" if template else str(int(g.get("cooldown", 6)))
    weight = "1" if template else f"{float(g.get('weight', 1.0)):g}"
    pro = "checked" if (False if template else g.get("proactive", False)) else ""
    mode_opts = "".join(
        f"<option value='{m}' {'selected' if m == mode else ''}>{_esc(MODE_LABELS[m])}</option>"
        for m in MODES
    )
    return f"""
<div class="social-row" data-social-row="group">
  <input type="hidden" name="group_row" value="{_esc(rk)}">
  <div class="social-row-grid">
    <label class="social-field"><span>群号</span>
      <input type="text" name="group_id" value="{_esc(gid)}" placeholder="例如 1097298688" inputmode="numeric" data-pool-qq>
    </label>
    <label class="social-field"><span>群名称备注</span>
      <input type="text" name="group_name" value="{_esc(name)}" placeholder="如 赛博小家" data-pool-label>
    </label>
    <label class="social-field"><span>被动回复模式</span>
      <select name="group_mode" data-pool-mode>{mode_opts}</select>
    </label>
    <label class="social-field"><span>免 @ 接话概率 (0~1)</span>
      <input type="number" name="group_chance" value="{_esc(chance)}" min="0" max="1" step="0.05">
    </label>
    <label class="social-field"><span>同群冷却（秒）</span>
      <input type="number" name="group_cooldown" value="{_esc(cooldown)}" min="0" max="3600" step="1">
    </label>
    <label class="social-field"><span>主动搭话权重</span>
      <input type="number" name="group_weight" value="{_esc(weight)}" min="0" max="1000" step="0.1" data-pool-weight>
    </label>
    <div class="social-switches social-span-full">
      <label class="social-check"><input type="checkbox" name="group_proactive" value="{_esc(rk)}" {pro} data-pool-pro><span>允许群内主动说话 / 自言自语</span></label>
    </div>
  </div>
  <div class="social-row-foot">
    <span class="chip chip-violet" data-pool-badge>主动占比 --</span>
    <button type="button" class="btn-danger-ghost btn-sm" data-social-remove>移除群聊</button>
  </div>
</div>"""


def _blocked_card(b: dict[str, str], *, template: bool = False) -> str:
    qq = "" if template else b.get("qq", "")
    note = "" if template else b.get("note", "")
    return f"""
<div class="social-blocked-row" data-social-row="blocked">
  <input type="text" name="blocked_qq" value="{_esc(qq)}" placeholder="要屏蔽的 QQ 号（如群内其他 Bot）" inputmode="numeric">
  <input type="text" name="blocked_note" value="{_esc(note)}" placeholder="备注说明（可选）">
  <button type="button" class="btn-danger-ghost btn-sm" data-social-remove>移除</button>
</div>"""


def render_social_page(social: SocialConfig, token: str, csrf: str, *,
                       data: dict[str, Any] | None = None, flash: str = "",
                       error: str = "") -> str:
    snap = data if data is not None else social.snapshot()
    q = _esc(urllib.parse.urlencode({"token": token}))
    customized = social.is_customized()
    badge = ("<span class='chip chip-green'>面板动态配置生效中</span>"
             if customized else "<span class='chip chip-cyan'>当前使用 .env 初始值（保存后转为面板托管）</span>")

    role_datalist = "<datalist id='preset-roles'>" + "".join(
        f"<option value='{_esc(r)}'></option>" for r in PRESET_ROLES
    ) + "</datalist>"

    members_html = "".join(_member_card(i, m) for i, m in enumerate(snap.get("members") or []))
    groups_html = "".join(_group_card(i, g) for i, g in enumerate(snap.get("groups") or []))
    blocked_html = "".join(_blocked_card(b) for b in (snap.get("blocked") or []))

    # 适配器已见过但还没列入表格的群
    known_gids = {str(g.get("id") or "") for g in (snap.get("groups") or [])}
    discovered: list[str] = []
    if callable(social.discovered):
        try:
            discovered = [g for g in social.discovered() if g and g not in known_gids]
        except Exception:
            discovered = []
    disc_chips = ""
    if discovered:
        btns = "".join(
            f"<button type='button' class='btn-outline btn-sm' data-discover-group='{_esc(g)}'>+ 加入群 {_esc(g)}</button>"
            for g in discovered
        )
        disc_chips = f"<div class='social-discovered'><span class='muted'>已收到过消息的群：</span>{btns}</div>"

    # 当前生效的主动目标池静态换算（首屏零 JS 也能直接看清百分比，前端修改输入时实时刷新）
    targets = social.proactive_targets("onebot:10000")
    pcts = social.percentages(targets)
    if targets:
        pool_items = "".join(
            f"<div class='social-pool-item'>"
            f"<span class='chip {'chip-cyan' if t.scene == 'private' else 'chip-violet'}'>{'私聊' if t.scene == 'private' else '群聊'}</span>"
            f"<b>{_esc(t.label)}</b><span class='muted'>权重 {t.weight:g}</span>"
            f"<span class='social-pool-pct'>{pct:.1f}%</span></div>"
            for t, pct in zip(targets, pcts)
        )
    else:
        pool_items = "<p class='muted'>当前没有启用任何主动搭话目标，请在上方勾选「加入主动私聊」或「允许群内主动说话」。</p>"

    restrict_checked = "checked" if snap.get("restrict_groups") else ""
    def_mode = snap.get("default_mode", "at_only")
    def_mode_opts = "".join(
        f"<option value='{m}' {'selected' if m == def_mode else ''}>{_esc(MODE_LABELS[m])}</option>"
        for m in MODES
    )

    family_file = getattr(social.cfg, "family_file", "") or "data/family.md"
    file_bg = read_text(family_file) if os.path.isfile(family_file) else ""
    file_ref = ""
    if file_bg:
        file_ref = (
            f"<details class='ref-box' style='margin-top:12px'>"
            f"<summary>当前 {_esc(family_file)} 文件内容（只读，与下方补充说明共同注入提示词）</summary>"
            f"<pre>{_esc(file_bg)}</pre></details>"
        )

    flash_box = f"<div class='flash' role='status'>{_esc(flash)}</div>" if flash else ""
    error_box = f"<div class='flash social-flash-error' role='alert'>{_esc(error)}</div>" if error else ""

    return f"""
{flash_box}{error_box}{role_datalist}
<div class="card">
  <div class="card-title">主动发送目标池与比例预览</div>
  <p>{badge}</p>
  <p class="muted" style="margin:8px 0 14px">每次触发自主搭话时，只从下方已启用主动搭话的家人私聊与群聊中按权重抽取（未回复冷静期内自动降权避让），并将具体目标身份与专属记忆传入大脑。</p>
  <div id="social-pool-preview" class="social-pool-grid">{pool_items}</div>
</div>

<form method="post" action="/social?{q}" id="social-form" data-social-form>
<input type="hidden" name="csrf" value="{_esc(csrf)}">

<div class="card">
  <div class="toolbar" style="margin-bottom:10px">
    <div class="card-title" style="margin-bottom:0">家庭成员与角色设定</div>
    <span class="spacer"></span>
    <button type="button" class="btn-outline btn-sm" data-social-add="member">+ 添加家庭成员</button>
  </div>
  <p class="muted" style="margin-bottom:14px">开启「允许私聊互动」即自动放行私聊白名单；不同成员的「角色称呼」请保持唯一，以便在群里把 <code>@称呼</code> 精准转换为 QQ 原生艾特。</p>
  <div id="social-members-list" class="social-list">{members_html}</div>
  <label class="social-field" style="margin-top:16px">
    <span>家庭公共背景与相处总则补充（对话时自动拼入提示词）</span>
    <textarea name="family_note" rows="4" style="min-height:100px" placeholder="例如：家里的私事只在私聊讲；大家忙的时候自己玩别刷屏...">{_esc(snap.get('family_note', ''))}</textarea>
  </label>
  {file_ref}
</div>

<div class="card">
  <div class="toolbar" style="margin-bottom:10px">
    <div class="card-title" style="margin-bottom:0">群聊名单与回复策略</div>
    <span class="spacer"></span>
    <button type="button" class="btn-outline btn-sm" data-social-add="group">+ 添加群聊</button>
  </div>
  <p class="muted" style="margin-bottom:14px">群备注名会同步展示在记忆页与概览页（如「群·赛博小家」）。设为「仅旁听不回复」的群不会触发被动或主动发言。</p>
  {disc_chips}
  <div class="social-global-bar">
    <label class="social-check"><input type="checkbox" name="restrict_groups" value="1" {restrict_checked}><span>仅允许下方列表中的群互动（白名单模式）</span></label>
    <label class="social-inline-select"><span>未单独列出的群默认：</span><select name="default_mode">{def_mode_opts}</select></label>
  </div>
  <div id="social-groups-list" class="social-list">{groups_html}</div>
</div>

<div class="card">
  <div class="toolbar" style="margin-bottom:10px">
    <div class="card-title" style="margin-bottom:0">不回复人员名单（静默忽略 / 屏蔽）</div>
    <span class="spacer"></span>
    <button type="button" class="btn-outline btn-sm" data-social-add="blocked">+ 添加屏蔽 QQ</button>
  </div>
  <p class="muted" style="margin-bottom:14px">命中名单的 QQ 号（如群内其他机器人或不想搭理的账号），无论私聊、群聊还是在群里 @小鱼，都会在入口直接静默忽略：不回复、不调大模型、不写任何记忆与回执。</p>
  <div id="social-blocked-list" class="social-list">{blocked_html}</div>
</div>

<div class="card social-save-bar">
  <button type="submit">保存家庭与社交配置（立即热生效）</button>
  <span class="muted">无需重启容器，保存后下一条消息与下一次自主行动即按新配置执行。</span>
</div>
</form>

<div class="card">
  <div class="card-title">恢复初始配置</div>
  <p class="muted" style="margin-bottom:12px">清空面板保存的动态社交配置，回退到 <code>.env</code> 中的 <code>FAMILY_ROLES / OWNER_IDS / GROUP_*</code> 初始值。</p>
  <form method="post" action="/social/reset?{q}" onsubmit="return confirm('确认清空面板社交配置并回退到 .env 默认值？')">
    <input type="hidden" name="csrf" value="{_esc(csrf)}">
    <button type="submit" class="btn-outline">恢复 .env 默认值</button>
  </form>
</div>

<template id="tpl-social-member">{_member_card('__IDX__', {}, template=True)}</template>
<template id="tpl-social-group">{_group_card('__IDX__', {}, template=True)}</template>
<template id="tpl-social-blocked">{_blocked_card({}, template=True)}</template>
"""
