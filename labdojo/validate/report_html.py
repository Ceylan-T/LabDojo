"""Standalone offline HTML report renderer for LabDojo Validate.

Implements ``HtmlReportRendererProtocol`` and renders both ``RunReport`` and
``ComparisonReport`` into a single zero-external-dependency HTML document using
LabDojo's visual design system.
"""

from __future__ import annotations

from collections.abc import Mapping
import html
import json
import math
from pathlib import Path
from typing import Any

from .contract import (
    DIFF_CATEGORIES,
    EXIT_INCONCLUSIVE,
    EXIT_PASS,
    EXIT_VIOLATION,
    ComparisonReport,
    RunReport,
)
from .report_schema import (
    DIFF_LABELS,
    LIFECYCLE_DISPLAY_STAGES,
    build_report_view_model,
    normalize_report_payload,
)

_VERDICT_LABELS: dict[str, str] = {
    "PASS": "通过 (PASS)",
    "FAIL": "未通过 (FAIL)",
    "INCONCLUSIVE": "无法判定 (INCONCLUSIVE)",
}

_EXIT_LABELS: dict[int, str] = {
    EXIT_PASS: "EXIT 0 · 验收通过",
    EXIT_VIOLATION: "EXIT 1 · 发现违规或回归",
    EXIT_INCONCLUSIVE: "EXIT 2 · 证据不足或不可比",
}


def _esc(value: Any) -> str:
    if value is None:
        return ""
    return html.escape(str(value), quote=True)


def _safe_json_for_script(data: Any) -> str:
    """Serialize JSON safely for embedding inside an HTML <script> element."""
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _verdict_tone(verdict: str | None) -> str:
    if verdict == "PASS":
        return "good"
    if verdict == "FAIL":
        return "bad"
    if verdict == "INCONCLUSIVE":
        return "warn"
    return "neutral"


def _diff_tone(diff_category: str | None) -> str:
    if diff_category in ("fixed", "unchanged_pass"):
        return "good"
    if diff_category in ("regression", "existing_issue"):
        return "bad"
    if diff_category == "incomparable":
        return "warn"
    return "neutral"


def _fmt_pct(rate: float | None) -> str:
    if rate is None:
        return "N/A"
    return f"{rate * 100:.1f}%"


def _fmt_sim_s(val: float | None) -> str:
    if val is None:
        return "N/A"
    return f"{float(val):.2f}s"


def _fmt_wall_ms(val: float | None) -> str:
    if val is None:
        return "N/A"
    return f"{float(val):.1f}ms"


def _fmt_wall_s(val: float | None) -> str:
    if val is None:
        return "N/A"
    return f"{float(val):.3f}s"


def _short_digest(digest: str, length: int = 12) -> str:
    if not digest:
        return "N/A"
    return digest[:length]


def _render_donut_svg(passed: int, failed: int, inconclusive: int, total: int) -> str:
    """Render an inline SVG donut chart strictly from runtime counts."""
    radius = 64.0
    circumference = 2.0 * math.pi * radius
    pass_rate = (passed / total) if total > 0 else 0.0
    segments: list[str] = []
    if total > 0:
        offset = 0.0
        for count, color, label in (
            (passed, "#107568", "PASS"),
            (failed, "#ac4319", "FAIL"),
            (inconclusive, "#9a5b00", "INCONCLUSIVE"),
        ):
            if count <= 0:
                continue
            arc_len = (count / total) * circumference
            segments.append(
                f'<circle cx="90" cy="90" r="{radius:.1f}" fill="none" stroke="{color}" '
                f'stroke-width="20" stroke-dasharray="{arc_len:.2f} {circumference:.2f}" '
                f'stroke-dashoffset="{-offset:.2f}" transform="rotate(-90 90 90)">'
                f"<title>{_esc(label)}: {count}</title></circle>"
            )
            offset += arc_len
    return (
        '<svg class="donut-svg" viewBox="0 0 180 180" role="img" aria-label="场景通过率环形图">'
        f'<circle cx="90" cy="90" r="{radius:.1f}" fill="none" stroke="#e5ebf5" stroke-width="20"></circle>'
        + "".join(segments)
        + f'<text x="90" y="84" text-anchor="middle" fill="#16253b" font-size="24" font-weight="650">{_fmt_pct(pass_rate)}</text>'
        + f'<text x="90" y="106" text-anchor="middle" fill="#586981" font-size="12" font-weight="500">{passed} / {total} 通过</text>'
        + "</svg>"
    )


def _render_category_bars_svg(category_stats: list[dict[str, Any]]) -> str:
    """Render an inline SVG horizontal stacked bar chart by scenario category."""
    if not category_stats:
        return (
            '<svg class="bars-svg" viewBox="0 0 460 72" role="img" aria-label="场景分类通过率柱状图">'
            '<text x="230" y="40" text-anchor="middle" fill="#586981" font-size="13">当前报告未包含场景分类记录</text>'
            "</svg>"
        )
    row_h = 38
    top_pad = 12
    height = top_pad * 2 + row_h * len(category_stats)
    bar_x = 188
    bar_w = 220
    parts: list[str] = []
    for idx, item in enumerate(category_stats):
        y = top_pad + idx * row_h
        cat = str(item["category"])
        total = max(int(item["total"]), 1)
        passed = int(item["passed"])
        failed = int(item["failed"])
        inc = int(item["inconclusive"])
        rate_str = f"{passed}/{item['total']} ({_fmt_pct(item['pass_rate'])})"

        w_pass = (passed / total) * bar_w
        w_fail = (failed / total) * bar_w
        w_inc = (inc / total) * bar_w
        parts.append(
            f'<text x="4" y="{y + 18}" fill="#16253b" font-size="12" font-weight="550">{_esc(cat[:26])}</text>'
        )
        parts.append(
            f'<rect x="{bar_x}" y="{y + 6}" width="{bar_w}" height="16" rx="5" fill="#e9eff8"></rect>'
        )
        cur_x = float(bar_x)
        for seg_w, color in ((w_pass, "#107568"), (w_fail, "#ac4319"), (w_inc, "#9a5b00")):
            if seg_w > 0.2:
                parts.append(
                    f'<rect x="{cur_x:.2f}" y="{y + 6}" width="{seg_w:.2f}" height="16" rx="4" fill="{color}"></rect>'
                )
                cur_x += seg_w
        parts.append(
            f'<text x="{bar_x + bar_w + 10}" y="{y + 18}" fill="#586981" font-size="12" font-weight="500">{_esc(rate_str)}</text>'
        )
    return (
        f'<svg class="bars-svg" viewBox="0 0 520 {height}" role="img" aria-label="各分类场景通过率条形图">'
        + "".join(parts)
        + "</svg>"
    )


def _render_lifecycle_pills(lifecycle: Mapping[str, Any], delivered: Any = None) -> str:
    pills: list[str] = []
    for full_key, short_tok, zh_label in LIFECYCLE_DISPLAY_STAGES:
        active = bool(lifecycle.get(full_key, False))
        if full_key == "receipt_sent" and delivered is False:
            cls = "lc-pill lc-lost"
            title = f"{zh_label}: 未送达"
        elif active:
            cls = "lc-pill lc-on"
            title = f"{zh_label}: 已达成"
        else:
            cls = "lc-pill lc-off"
            title = f"{zh_label}: 未达成"
        pills.append(f'<span class="{cls}" title="{_esc(title)}">{_esc(short_tok)}</span>')
    return '<div class="lc-strip">' + "".join(pills) + "</div>"


def _render_event_card_body(ev: Mapping[str, Any] | None, *, empty_text: str) -> str:
    if not ev:
        return f'<div class="div-ev-title">{_esc(empty_text)}</div><p class="div-ev-sub">该步骤未产生对应事件</p>'
    ev_type = str(ev.get("event_type") or "event")
    op = ev.get("operation")
    title = f"{op} ({ev_type})" if op else ev_type
    meta_bits: list[str] = []
    if ev.get("event_seq") is not None:
        meta_bits.append(f"#{ev['event_seq']}")
    if ev.get("sim_time_s") is not None:
        meta_bits.append(f"t={_fmt_sim_s(ev['sim_time_s'])}")
    if ev.get("device_id"):
        meta_bits.append(f"device={ev['device_id']}")
    if ev.get("carrier_id"):
        meta_bits.append(f"carrier={ev['carrier_id']}")
    if ev.get("error_code"):
        meta_bits.append(f"err={ev['error_code']}")
    if ev.get("fault_type"):
        meta_bits.append(f"fault={ev['fault_type']}")
    if ev.get("delivered") is False:
        meta_bits.append("delivered=false")
    if ev.get("effective") is True:
        meta_bits.append("effective=true")
    sub = " · ".join(meta_bits) if meta_bits else "已记录事件"
    return (
        f'<div class="div-ev-title">{_esc(title)}</div>'
        f'<p class="div-ev-sub"><code>{_esc(sub)}</code></p>'
    )


def _render_slots_strip(slots: Mapping[str, Any]) -> str:
    if not slots:
        return '<span class="muted">无最终板位记录</span>'
    items: list[str] = []
    for idx, (carrier, slot) in enumerate(sorted(slots.items())):
        key_cls = "key alt" if idx % 2 else "key"
        slot_text = "未定位 (None)" if slot is None else str(slot)
        items.append(
            f'<span><i class="{key_cls}"></i>{_esc(carrier)} <code>{_esc(slot_text)}</code></span>'
        )
    return '<div class="pos">' + "".join(items) + "</div>"


def _render_overview_section(vm: Mapping[str, Any]) -> str:
    ov = vm["overview"]
    comp = vm["comparison"]
    verdict = str(ov["verdict"])
    exit_code = int(ov["exit_code"])
    tone = _verdict_tone(verdict)
    verdict_label = _VERDICT_LABELS.get(verdict, verdict)
    exit_label = _EXIT_LABELS.get(exit_code, f"EXIT {exit_code}")

    if vm["report_kind"] == "comparison":
        mode_tag = "新旧版本对照报告 (ComparisonReport)"
        sched_line = (
            f"基线 {ov['baseline_scheduler_name']} ({ov['baseline_scheduler_version']}) "
            f"对比 候选 {ov['scheduler_name']} ({ov['scheduler_version']})"
        )
    else:
        mode_tag = "单版本验证报告 (RunReport)"
        sched_line = f"受测调度器 {ov['scheduler_name']} ({ov['scheduler_version']})"

    total = max(int(ov["total_cases"]), 0)
    passed = int(ov["passed_cases"])
    failed = int(ov["failed_cases"])
    inc = int(ov["inconclusive_cases"])
    p_pct = (passed / total * 100.0) if total else 0.0
    f_pct = (failed / total * 100.0) if total else 0.0
    i_pct = (inc / total * 100.0) if total else 0.0

    fault_req = int(ov["fault_required_rules_total"])
    fault_sat = int(ov["fault_satisfied_rules_total"])
    fault_cov_pct = (fault_sat / fault_req * 100.0) if fault_req else (
        int(ov["fault_triggered_types"]) / max(int(ov["fault_total_types"]), 1) * 100.0
    )

    kpi_cards: list[tuple[str, str, str, str]] = [
        ("场景总数", str(total), f"通过 {passed} · 失败 {failed} · 待定 {inc}", "neutral"),
        ("场景通过率", _fmt_pct(ov["pass_rate"]), f"传输通道: {ov['transport']}", "good" if failed == 0 and inc == 0 and total > 0 else ("bad" if failed > 0 else "warn")),
        (
            "故障覆盖",
            f"{ov['fault_triggered_types']} / {ov['fault_total_types']}",
            f"必测规则达标 {fault_sat}/{fault_req}" if fault_req else "无必测故障规则",
            "bad" if ov["fault_missing_types"] > 0 else "good",
        ),
        ("违规总数", str(ov["total_violations"]), f"累计结构化事件 {ov['total_events']} 条", "bad" if ov["total_violations"] > 0 else "good"),
    ]
    if comp["enabled"]:
        counts = comp["counts"]
        kpi_cards.append(
            (
                "版本回归 / 修复",
                f"{counts.get('regression', 0)} / {counts.get('fixed', 0)}",
                f"既有问题 {counts.get('existing_issue', 0)} · 稳定通过 {counts.get('unchanged_pass', 0)}",
                "bad" if counts.get("regression", 0) > 0 else "good",
            )
        )
    else:
        kpi_cards.append(
            (
                "适配器 / 套件",
                str(ov["adapter_name"]),
                f"套件 {ov['suite_id']}",
                "neutral",
            )
        )

    kpi_html = "".join(
        f'<div class="kpi-card kpi-{_esc(card_tone)}">'
        f'<div class="kpi-label">{_esc(label)}</div>'
        f'<div class="kpi-value">{_esc(val)}</div>'
        f'<div class="kpi-sub">{_esc(sub)}</div>'
        f"</div>"
        for label, val, sub, card_tone in kpi_cards
    )

    return f"""
<section id="section-overview" class="module-card" data-module="overview">
  <div class="verdict-banner tone-{_esc(tone)}">
    <div class="verdict-main">
      <div class="eyebrow">01 · 测试总览 · {_esc(mode_tag)}</div>
      <h1>{_esc(verdict_label)}</h1>
      <p class="banner-sub">{_esc(sched_line)} · 套件 <code>{_esc(ov['suite_id'])}</code> · Run <code>{_esc(ov['run_id'])}</code></p>
    </div>
    <div class="verdict-badges">
      <span class="flag flag-{_esc(tone)}" data-verdict="{_esc(verdict)}">{_esc(verdict)}</span>
      <span class="exit-badge exit-{exit_code}" data-exit-code="{exit_code}">{_esc(exit_label)}</span>
    </div>
  </div>
  <div class="kpi-grid">{kpi_html}</div>
  <div class="metric-bars">
    <div class="metric-row">
      <div class="metric-head"><span>场景验收分布</span><span>{_esc(f"通过 {passed} ({p_pct:.1f}%) · 失败 {failed} ({f_pct:.1f}%) · 无法判定 {inc} ({i_pct:.1f}%)")}</span></div>
      <div class="stacked-bar" aria-label="场景验收比例条">
        <span class="seg-good" style="width:{p_pct:.2f}%"></span>
        <span class="seg-bad" style="width:{f_pct:.2f}%"></span>
        <span class="seg-warn" style="width:{i_pct:.2f}%"></span>
      </div>
    </div>
    <div class="metric-row">
      <div class="metric-head"><span>必测故障证据完成度</span><span>{_esc(f"{fault_cov_pct:.1f}% ({ov['fault_triggered_types']}/{ov['fault_total_types']} 类故障已触发)")}</span></div>
      <div class="stacked-bar" aria-label="故障覆盖比例条">
        <span class="seg-blue" style="width:{min(max(fault_cov_pct, 0.0), 100.0):.2f}%"></span>
      </div>
    </div>
  </div>
</section>
"""


def _render_scenarios_section(vm: Mapping[str, Any]) -> str:
    ov = vm["overview"]
    sc = vm["scenarios"]
    comp_enabled = bool(vm["comparison"]["enabled"])

    donut_svg = _render_donut_svg(
        int(ov["passed_cases"]),
        int(ov["failed_cases"]),
        int(ov["inconclusive_cases"]),
        int(ov["total_cases"]),
    )
    bars_svg = _render_category_bars_svg(sc["category_stats"])

    transport_opts = "".join(
        f'<option value="{_esc(t)}">{_esc(t)}</option>' for t in sc["transports"]
    )
    cat_opts = "".join(
        f'<option value="{_esc(c)}">{_esc(c)}</option>' for c in sc["categories"]
    )

    rows_html_parts: list[str] = []
    for row in sc["rows"]:
        tone = _verdict_tone(row["verdict"])
        diff_cell = ""
        if comp_enabled:
            dcat = row.get("diff_category")
            dlabel = DIFF_LABELS.get(str(dcat), str(dcat or "N/A"))
            dtone = _diff_tone(dcat)
            bver = row.get("baseline_verdict") or "N/A"
            diff_cell = (
                f'<td><span class="pill tone-{_esc(_verdict_tone(row.get("baseline_verdict")))}">{_esc(bver)}</span></td>'
                f'<td><span class="pill tone-{_esc(dtone)}">{_esc(dlabel)}</span></td>'
            )
        fault_txt = f"{row['fault_triggered_total']} 次"
        if row["fault_required_total"] > 0:
            fault_txt += f" ({row['fault_satisfied_total']}/{row['fault_required_total']})"
        rows_html_parts.append(
            f'<tr data-verdict="{_esc(row["verdict"])}" data-transport="{_esc(row["transport"])}" '
            f'data-category="{_esc(row["category"])}" data-search="{_esc((row["case_id"] + " " + row["title"]).lower())}">'
            f'<td class="case-id"><code>{_esc(row["case_id"])}</code></td>'
            f'<td><div class="cell-title">{_esc(row["title"])}</div></td>'
            f'<td><span class="tag">{_esc(row["category"])}</span></td>'
            f'<td class="nowrap"><code>{_esc(row["transport"])}</code></td>'
            f'<td><span class="pill tone-{_esc(tone)}">{_esc(row["verdict"])}</span></td>'
            f"{diff_cell}"
            f'<td class="num">{_esc(_fmt_sim_s(row["sim_time_s"]))}</td>'
            f'<td class="num">{_esc(_fmt_wall_ms(row["wall_time_ms"]))}</td>'
            f'<td class="num">{row["event_count"]}</td>'
            f'<td class="num">{_esc(fault_txt)}</td>'
            f'<td class="num">{row["violation_count"]}</td>'
            f'<td><button type="button" class="link-btn" data-jump-case="{_esc(row["case_id"])}">时间轴</button></td>'
            f"</tr>"
        )
    if not rows_html_parts:
        colspan = 13 if comp_enabled else 11
        rows_html_parts.append(
            f'<tr class="empty-row"><td colspan="{colspan}">暂无场景执行记录</td></tr>'
        )

    comp_headers = "<th>基线结果</th><th>变更分类</th>" if comp_enabled else ""
    return f"""
<section id="section-scenarios" class="module-card" data-module="scenarios">
  <div class="section-head">
    <div>
      <div class="eyebrow">02 · 场景通过率</div>
      <h2>场景通过率与执行矩阵</h2>
    </div>
    <div class="section-meta" id="scenario-count-label">显示 {len(sc["rows"])} / {len(sc["rows"])} 个场景</div>
  </div>
  <div class="charts-grid">
    <div class="chart-panel">
      <div class="chart-title">总体结果占比</div>
      <div class="donut-wrap">
        {donut_svg}
        <ul class="legend">
          <li><i class="dot dot-good"></i>PASS: <b>{ov["passed_cases"]}</b></li>
          <li><i class="dot dot-bad"></i>FAIL: <b>{ov["failed_cases"]}</b></li>
          <li><i class="dot dot-warn"></i>INCONCLUSIVE: <b>{ov["inconclusive_cases"]}</b></li>
        </ul>
      </div>
    </div>
    <div class="chart-panel">
      <div class="chart-title">按场景分类通过率</div>
      {bars_svg}
    </div>
  </div>
  <div class="filter-bar" role="region" aria-label="场景矩阵筛选">
    <label>结果
      <select id="filter-verdict">
        <option value="ALL">全部结果</option>
        <option value="PASS">PASS</option>
        <option value="FAIL">FAIL</option>
        <option value="INCONCLUSIVE">INCONCLUSIVE</option>
      </select>
    </label>
    <label>传输方式
      <select id="filter-transport">
        <option value="ALL">全部传输</option>
        {transport_opts}
      </select>
    </label>
    <label>场景分类
      <select id="filter-category">
        <option value="ALL">全部分类</option>
        {cat_opts}
      </select>
    </label>
    <label class="search-wrap">搜索用例
      <input id="filter-search" type="search" placeholder="按 case_id 或标题筛选...">
    </label>
  </div>
  <div class="table-wrap">
    <table class="data-table" id="scenario-table">
      <thead>
        <tr>
          <th>用例 ID</th>
          <th>场景标题</th>
          <th>分类</th>
          <th>传输</th>
          <th>判定</th>
          {comp_headers}
          <th class="num">仿真时间</th>
          <th class="num">墙钟耗时</th>
          <th class="num">事件数</th>
          <th class="num">故障触发</th>
          <th class="num">违规</th>
          <th>详情</th>
        </tr>
      </thead>
      <tbody id="scenario-tbody">
        {"".join(rows_html_parts)}
      </tbody>
    </table>
  </div>
  <div id="scenario-empty-filter" class="empty-inline" hidden>没有匹配当前筛选条件的场景。</div>
</section>
"""


def _render_fault_coverage_section(vm: Mapping[str, Any]) -> str:
    fc = vm["fault_coverage"]
    cards: list[str] = []
    for item in fc["items"]:
        status = item["status"]
        tone = "good" if status in ("satisfied", "observed") else ("bad" if status == "missing" else "neutral")
        cases_str = ", ".join(item["covered_cases"]) if item["covered_cases"] else "未在用例中声明"
        req_str = (
            f"必测规则 {item['satisfied_rules']}/{item['required_rules']}"
            if item["required_rules"] > 0
            else "无必测约束"
        )
        base_str = ""
        if item["baseline_triggered_count"] is not None:
            base_str = f" · 基线触发 {item['baseline_triggered_count']} 次"
        cards.append(
            f'<div class="fault-card tone-border-{_esc(tone)}" data-fault-type="{_esc(item["fault_type"])}">'
            f'<div class="fault-top">'
            f'<div><div class="fault-name">{_esc(item["label"])}</div><code>{_esc(item["fault_type"])}</code></div>'
            f'<span class="pill tone-{_esc(tone)}">{_esc(item["status_label"])}</span>'
            f"</div>"
            f'<div class="fault-metrics">'
            f'<span>触发次数: <b>{item["triggered_count"]}</b>{_esc(base_str)}</span>'
            f'<span>{_esc(req_str)}</span>'
            f"</div>"
            f'<div class="fault-cases">覆盖场景: <code>{_esc(cases_str)}</code></div>'
            f"</div>"
        )
    return f"""
<section id="section-faults" class="module-card" data-module="faults">
  <div class="section-head">
    <div>
      <div class="eyebrow">03 · 故障覆盖情况</div>
      <h2>8 类故障注入触发与证据状态</h2>
    </div>
    <div class="section-meta">已触发 {fc["triggered_types"]} / {fc["total_types"]} 类 · 必测达标 {fc["satisfied_rules_total"]} / {fc["required_rules_total"]}</div>
  </div>
  <div class="fault-grid">
    {"".join(cards)}
  </div>
</section>
"""


def _render_rule_diff_cell(item: Mapping[str, Any]) -> str:
    new_ids = list(item.get("new_blocking_rule_ids") or ())
    existing_ids = list(item.get("existing_blocking_rule_ids") or ())
    fixed_ids = list(item.get("fixed_blocking_rule_ids") or ())
    rows: list[str] = []
    if new_ids:
        pills = "".join(
            f'<span class="pill tone-bad rule-pill" data-rule-diff="new">+{_esc(rid)}</span>'
            for rid in new_ids
        )
        rows.append(f'<div class="rule-diff-row"><span class="rule-diff-tag">新增</span>{pills}</div>')
    if existing_ids:
        pills = "".join(
            f'<span class="pill tone-warn rule-pill" data-rule-diff="existing">={_esc(rid)}</span>'
            for rid in existing_ids
        )
        rows.append(f'<div class="rule-diff-row"><span class="rule-diff-tag">既有</span>{pills}</div>')
    if fixed_ids:
        pills = "".join(
            f'<span class="pill tone-good rule-pill" data-rule-diff="fixed">-{_esc(rid)}</span>'
            for rid in fixed_ids
        )
        rows.append(f'<div class="rule-diff-row"><span class="rule-diff-tag">已修复</span>{pills}</div>')
    if rows:
        return '<div class="rule-diff-list">' + "".join(rows) + "</div>"
    if (
        item.get("baseline_verdict") == "FAIL"
        and item.get("candidate_verdict") == "FAIL"
        and item.get("diff_category") != "incomparable"
    ):
        return '<span class="pill tone-bad rule-pill" data-rule-diff="unclassified">未归类失败</span>'
    return '<span class="muted">无</span>'


def _render_comparison_section(vm: Mapping[str, Any]) -> str:
    comp = vm["comparison"]
    counts = comp["counts"]
    rule_counts = comp.get("rule_diff_counts") or {"new": 0, "existing": 0, "fixed": 0}

    if comp["enabled"]:
        comp_ok = bool(comp["comparable"])
        banner_tone = "good" if comp_ok else "warn"
        banner_title = "Baseline vs Candidate 可比性校验通过" if comp_ok else "可比性校验发现差异，结果存在不可比项"
        mismatch_html = ""
        if comp["mismatches"]:
            mismatch_items = "".join(f"<li>{_esc(m)}</li>" for m in comp["mismatches"])
            mismatch_html = f'<ul class="mismatch-list">{mismatch_items}</ul>'
        banner_sub = (
            f"基线 {comp['baseline_scheduler']} (通过率 {_fmt_pct(comp['baseline_pass_rate'])}) "
            f"vs 候选 {comp['candidate_scheduler']} (通过率 {_fmt_pct(comp['candidate_pass_rate'])})"
        )
    else:
        banner_tone = "neutral"
        banner_title = "单版本运行模式（未提供基线对比）"
        banner_sub = f"当前仅载入单个版本 {comp['candidate_scheduler']}；使用新旧版本对照报告 (ComparisonReport) 可激活逐用例回归分析。"
        mismatch_html = ""

    diff_kpis = "".join(
        f'<div class="diff-kpi tone-chip-{_esc(_diff_tone(cat))}" data-diff-category="{_esc(cat)}">'
        f'<div class="diff-kpi-label">{_esc(DIFF_LABELS.get(cat, cat))}</div>'
        f'<div class="diff-kpi-code"><code>{_esc(cat)}</code></div>'
        f'<div class="diff-kpi-val">{counts.get(cat, 0)}</div>'
        f"</div>"
        for cat in DIFF_CATEGORIES
    )

    diff_rows: list[str] = []
    for item in comp["case_diffs"]:
        bver = item["baseline_verdict"] or "N/A"
        cver = item["candidate_verdict"] or "N/A"
        div_info = (
            f"Step {item['divergence_step']} @ {_fmt_sim_s(item['divergence_sim_time_s'])}"
            if item["has_divergence"]
            else "无分歧"
        )
        notes = (
            f'<details class="diff-note"><summary>查看备注</summary>{_esc(item["notes"])}</details>'
            if item["notes"] else ""
        )
        diff_rows.append(
            f"<tr>"
            f'<td><div class="cell-title">{_esc(item["title"])}</div>'
            f'<code>{_esc(item["case_id"])}</code>'
            f'<div class="sub-mono">{_esc(item["category"])} · {_esc(item["transport"])}</div></td>'
            f'<td><div class="diff-status">'
            f'<span class="pill tone-{_esc(_verdict_tone(item["baseline_verdict"]))}">{_esc(bver)}</span>'
            f' → <span class="pill tone-{_esc(_verdict_tone(item["candidate_verdict"]))}">{_esc(cver)}</span></div>'
            f'<div class="muted">违规数 {item["baseline_violation_count"]} → {item["candidate_violation_count"]}</div></td>'
            f'<td><span class="pill tone-{_esc(_diff_tone(item["diff_category"]))}">{_esc(item["diff_label"])}</span>'
            f'<div class="sub-mono">{_esc(item["diff_category"])}</div></td>'
            f'<td>{_render_rule_diff_cell(item)}</td>'
            f'<td><code>{_esc(div_info)}</code>{notes}</td>'
            f"</tr>"
        )
    if not diff_rows:
        empty_msg = "单版本运行模式下暂无 A/B 变更明细。" if not comp["enabled"] else "暂无版本对比明细。"
        diff_rows.append(f'<tr class="empty-row"><td colspan="5">{_esc(empty_msg)}</td></tr>')

    meta_text = (
        f"按阻断规则统计 · 新增 {rule_counts.get('new', 0)} / "
        f"既有 {rule_counts.get('existing', 0)} / 已修复 {rule_counts.get('fixed', 0)}"
        if comp["enabled"]
        else "单版本模式"
    )

    return f"""
<section id="section-comparison" class="module-card" data-module="comparison">
  <div class="section-head">
    <div>
      <div class="eyebrow">04 · 新旧版本对比</div>
      <h2>Baseline vs Candidate 回归与差异明细</h2>
    </div>
    <div class="section-meta">{_esc(meta_text)}</div>
  </div>
  <div class="comp-banner tone-{_esc(banner_tone)}">
    <div class="comp-banner-title">{_esc(banner_title)}</div>
    <div class="comp-banner-sub">{_esc(banner_sub)}</div>
    {mismatch_html}
  </div>
  <div class="diff-caption">按场景统计，每个场景只计一次</div>
  <div class="diff-kpi-grid">{diff_kpis}</div>
  <div class="table-wrap">
    <table class="data-table diff-table">
      <thead>
        <tr>
          <th>场景与入口</th>
          <th>基线 → 候选</th>
          <th>场景变化</th>
          <th>阻断规则差异</th>
          <th>首次分歧与备注</th>
        </tr>
      </thead>
      <tbody>
        {"".join(diff_rows)}
      </tbody>
    </table>
  </div>
</section>
"""


def _render_divergence_section(vm: Mapping[str, Any]) -> str:
    divs = vm["divergences"]
    if not divs:
        body_html = (
            '<div class="empty-box tone-good">'
            "未检测到行为分歧：所有已评估场景均未记录首个错误决策或基线/候选行为偏离。"
            "</div>"
        )
        tabs_html = ""
    else:
        tab_btns: list[str] = []
        for idx, d in enumerate(divs):
            pressed = "true" if idx == 0 else "false"
            tab_btns.append(
                f'<button type="button" class="tab-btn" data-div-index="{idx}" aria-pressed="{pressed}">'
                f'<span>0{idx + 1}</span>{_esc(d["case_id"])} · {_esc(d["diff_label"])}</button>'
            )
        tabs_html = f'<nav class="sub-tabs" aria-label="切换行为分歧用例">{"".join(tab_btns)}</nav>'
        body_html = _render_single_divergence_card(divs[0])

    return f"""
<section id="section-divergence" class="module-card" data-module="divergence">
  <div class="section-head">
    <div>
      <div class="eyebrow">05 · 首次行为分歧</div>
      <h2>首个错误决策与并排事件对照</h2>
    </div>
    <div class="section-meta">共 {len(divs)} 处行为分歧</div>
  </div>
  {tabs_html}
  <div id="divergence-stage">{body_html}</div>
</section>
"""


def _render_single_divergence_card(div: Mapping[str, Any]) -> str:
    is_comp = div["mode"] == "comparison"
    left_code = "A" if is_comp else "预期"
    right_code = "B" if is_comp else "实际"
    left_title = "基线版本 (Baseline)" if is_comp else "期望规范行为"
    right_title = "候选版本 (Candidate)" if is_comp else "当前版本实测行为"
    right_bad = div["candidate_verdict"] == "FAIL" or div["diff_category"] in ("regression", "existing_issue", "single_run_violation")
    left_tone = "safe" if div.get("baseline_verdict") == "PASS" or not is_comp else ""
    right_tone = "alert" if right_bad else "safe"
    flag_cls = "flag flag-bad" if right_bad else "flag flag-good"
    flag_text = f"{div['diff_label']} · Step {div['step_index']} @ {_fmt_sim_s(div['sim_time_s'])}"

    slots_row = ""
    if div.get("baseline_final_slots") or div.get("candidate_final_slots"):
        slots_row = (
            '<div class="cmp-row cmp-ports">'
            '<div class="cmp-label">最终板位</div>'
            f'<div>{_render_slots_strip(div.get("baseline_final_slots", {}))}</div>'
            f'<div>{_render_slots_strip(div.get("candidate_final_slots", {}))}</div>'
            "</div>"
        )

    return (
        '<div class="div-header">'
        f'<div><h3>{_esc(div["title"])} <code>{_esc(div["case_id"])}</code></h3>'
        f'<p class="div-meta">分歧类型: <code>{_esc(div["divergence_kind"])}</code> · 步骤序号: <b>{div["step_index"]}</b> · 仿真时间: <b>{_esc(_fmt_sim_s(div["sim_time_s"]))}</b></p></div>'
        f'<span class="{flag_cls}">{_esc(flag_text)}</span>'
        "</div>"
        '<div class="cmp-board">'
        '<div class="cmp-row cmp-head">'
        '<div class="cmp-label">对照维度</div>'
        f'<div><div class="who"><b>{_esc(left_code)}</b>{_esc(left_title)}<span>{_esc(div.get("baseline_verdict") or "参考")}</span></div></div>'
        f'<div><div class="who"><b>{_esc(right_code)}</b>{_esc(right_title)}<span class="{"bad" if right_bad else ""}">{_esc(div.get("candidate_verdict") or "实测")}</span></div></div>'
        "</div>"
        '<div class="cmp-row cmp-fork">'
        f'<div class="cmp-label break"><small>STEP {div["step_index"]}</small>首个分歧点</div>'
        f'<div class="{left_tone}">{_render_event_card_body(div.get("baseline_event"), empty_text="无对应指令或保持等待")}</div>'
        f'<div class="{right_tone}">{_render_event_card_body(div.get("candidate_event"), empty_text="无对应指令")}</div>'
        "</div>"
        f"{slots_row}"
        "</div>"
        '<aside class="callout-aside">'
        f'<span>分歧原因</span><div>{_esc(div.get("reason") or "检测到事件序列偏离。")}</div>'
        f'<span>定位坐标</span><div>用例 <code>{_esc(div["case_id"])}</code> · Step <code>{div["step_index"]}</code> · Sim <code>{_esc(_fmt_sim_s(div["sim_time_s"]))}</code></div>'
        "</aside>"
    )


def _render_timeline_rows_html(events: list[Mapping[str, Any]]) -> str:
    if not events:
        return '<tr class="empty-row"><td colspan="7">当前用例暂无可展示的事件明细。</td></tr>'
    parts: list[str] = []
    for ev in events:
        row_classes: list[str] = []
        if ev.get("is_fault"):
            row_classes.append("ev-row-fault")
        if ev.get("is_violation"):
            row_classes.append("ev-row-violation")
        cls_attr = f' class="{" ".join(row_classes)}"' if row_classes else ""

        badges: list[str] = []
        if ev.get("is_fault"):
            ft = ev.get("fault_type") or "fault"
            fid = f" ({ev['fault_id']})" if ev.get("fault_id") else ""
            badges.append(f'<span class="pill tone-warn">FAULT: {_esc(ft)}{_esc(fid)}</span>')
        if ev.get("error_code"):
            badges.append(f'<span class="pill tone-bad">{_esc(ev["error_code"])}</span>')
        if ev.get("is_violation"):
            badges.append('<span class="pill tone-bad">关联违规</span>')
        if ev.get("delivered") is False:
            badges.append('<span class="pill tone-warn">回执未送达</span>')

        target_bits: list[str] = []
        if ev.get("device_id"):
            target_bits.append(f"dev:{ev['device_id']}")
        if ev.get("carrier_id"):
            target_bits.append(f"car:{ev['carrier_id']}")
        if ev.get("job_id"):
            target_bits.append(f"job:{ev['job_id']}")
        if ev.get("operation_id"):
            target_bits.append(f"op:{ev['operation_id']}")

        op_label = ev.get("operation") or ev.get("event_type")
        sub_type = ev.get("event_type") if ev.get("operation") else ""
        parts.append(
            f"<tr{cls_attr}>"
            f'<td class="num"><code>#{ev["event_seq"]}</code></td>'
            f'<td class="num"><code>{_esc(_fmt_sim_s(ev["sim_time_s"]))}</code><div class="sub-mono">wall {_esc(_fmt_wall_s(ev["wall_time_s"]))}</div></td>'
            f'<td><div class="cell-title">{_esc(op_label)}</div><div class="sub-mono">{_esc(sub_type)}</div></td>'
            f'<td><code>{_esc(ev["caller"])}</code><div class="sub-mono">{_esc(ev["transport"])}</div></td>'
            f'<td><code>{_esc(" · ".join(target_bits) or "N/A")}</code></td>'
            f'<td>{_render_lifecycle_pills(ev.get("lifecycle", {}), ev.get("delivered"))}</td>'
            f'<td><div class="badge-stack">{"".join(badges) or "<span class=muted>正常</span>"}</div></td>'
            f"</tr>"
        )
    return "".join(parts)


def _render_timeline_section(vm: Mapping[str, Any]) -> str:
    order = vm["timeline_case_order"]
    timelines = vm["timelines"]
    comp_enabled = bool(vm["comparison"]["enabled"])

    options_html = "".join(
        f'<option value="{_esc(cid)}">{_esc(cid)} · {_esc(timelines[cid]["title"])} ({_esc(timelines[cid]["verdict"])})</option>'
        for cid in order
        if cid in timelines
    )
    first_cid = order[0] if order else None
    first_tl = timelines.get(first_cid) if first_cid else None
    initial_rows = _render_timeline_rows_html(first_tl["events"]) if first_tl else '<tr class="empty-row"><td colspan="7">暂无事件时间轴数据。</td></tr>'
    initial_slots = _render_slots_strip(first_tl["final_carrier_slots"]) if first_tl else '<span class="muted">无板位信息</span>'
    initial_meta = (
        f"用例 {first_tl['case_id']} · {len(first_tl['events'])} 条事件 · 传输 {first_tl['transport']} · 判定 {first_tl['verdict']}"
        if first_tl
        else "无可用用例"
    )

    source_toggle = ""
    if comp_enabled:
        source_toggle = (
            '<div class="seg-toggle" role="group" aria-label="切换版本时间轴">'
            '<button type="button" class="seg-btn" data-tl-source="candidate" aria-pressed="true">Candidate</button>'
            '<button type="button" class="seg-btn" data-tl-source="baseline" aria-pressed="false">Baseline</button>'
            "</div>"
        )

    return f"""
<section id="section-timeline" class="module-card" data-module="timeline">
  <div class="section-head">
    <div>
      <div class="eyebrow">06 · 事件时间轴</div>
      <h2>6 阶段操作生命周期与故障高亮回溯</h2>
    </div>
    <div class="section-meta" id="timeline-meta">{_esc(initial_meta)}</div>
  </div>
  <div class="timeline-controls">
    <label class="grow">选择场景用例
      <select id="timeline-case-select">
        {options_html or '<option value="">无可用用例</option>'}
      </select>
    </label>
    {source_toggle}
    <label class="check-label">
      <input type="checkbox" id="timeline-fault-only"> 仅看故障或违规事件
    </label>
  </div>
  <div class="table-wrap">
    <table class="data-table timeline-table">
      <thead>
        <tr>
          <th class="num">序号</th>
          <th class="num">仿真 / 墙钟时间</th>
          <th>操作与事件类型</th>
          <th>调用方 / 传输</th>
          <th>目标对象</th>
          <th>6 阶段生命周期</th>
          <th>故障与状态标记</th>
        </tr>
      </thead>
      <tbody id="timeline-tbody">
        {initial_rows}
      </tbody>
    </table>
  </div>
  <div class="slots-footer">
    <span class="slots-footer-label">最终载具板位</span>
    <div id="timeline-slots">{initial_slots}</div>
  </div>
</section>
"""


def _render_violations_section(vm: Mapping[str, Any]) -> str:
    v_data = vm["violations"]
    groups_html: list[str] = []
    for group in v_data["groups"]:
        cat = group["category"]
        count = int(group["count"])
        tone = "bad" if group["blocking_count"] > 0 else ("warn" if count > 0 else "good")
        if count == 0:
            items_html = '<div class="v-empty">该分类下 0 项违规，验收规则均满足。</div>'
        else:
            item_parts: list[str] = []
            for item in group["items"]:
                sev = item["severity"]
                sev_tone = "bad" if sev == "blocking" else ("warn" if sev == "inconclusive" else "neutral")
                seq_text = f"事件 #{item['event_seq']}" if item.get("event_seq") is not None else "全局规则"
                sim_text = f" · t={_fmt_sim_s(item['sim_time_s'])}" if item.get("sim_time_s") is not None else ""
                op_text = f" · op={item['operation_id']}" if item.get("operation_id") else ""
                diff_badge = (
                    f'<span class="pill tone-{_esc(_diff_tone(item["diff_category"]))}">'
                    f'{_esc(DIFF_LABELS.get(str(item["diff_category"]), str(item["diff_category"])))}</span>'
                    if item.get("diff_category")
                    else ""
                )
                item_parts.append(
                    '<div class="v-item">'
                    '<div class="v-item-head">'
                    f'<code>{_esc(item["case_id"])}</code>'
                    f'<code>{_esc(item["rule_id"])}</code>'
                    f'<span class="pill tone-{_esc(sev_tone)}">{_esc(sev)}</span>'
                    f"{diff_badge}"
                    f'<span class="v-loc">{_esc(seq_text + sim_text + op_text)}</span>'
                    "</div>"
                    f'<div class="v-msg">{_esc(item["message"])}</div>'
                    f'<div class="v-fix"><b>修复建议:</b> {_esc(item["fix"])}</div>'
                    "</div>"
                )
            items_html = "".join(item_parts)

        groups_html.append(
            f'<div class="v-group" data-violation-category="{_esc(cat)}">'
            '<div class="v-group-head">'
            f'<div><h3>{_esc(group["title"])}</h3><code>{_esc(cat)}</code></div>'
            f'<span class="pill tone-{_esc(tone)}">{count} 项违规</span>'
            "</div>"
            f"{items_html}"
            "</div>"
        )

    return f"""
<section id="section-violations" class="module-card" data-module="violations">
  <div class="section-head">
    <div>
      <div class="eyebrow">07 · 违规原因</div>
      <h2>规则违规分组与修复建议</h2>
    </div>
    <div class="section-meta">累计 {v_data["total"]} 项违规</div>
  </div>
  <div class="v-groups-grid">
    {"".join(groups_html)}
  </div>
</section>
"""


def _render_reproducibility_section(vm: Mapping[str, Any]) -> str:
    repro = vm["reproducibility"]
    cmd = repro["replay_command"]
    display_cmd = cmd if cmd else "(当前报告未提供 replay_command 字段)"

    run_cards: list[str] = []
    for block in repro["runs"]:
        fields = (
            ("run_id", block["run_id"]),
            ("suite_id", block["suite_id"]),
            ("suite_digest", block["suite_digest"]),
            ("seed", str(block["seed"])),
            ("sim_evaluation_version", block["sim_evaluation_version"]),
            ("source_commit", block["source_commit"]),
            ("parameter_snapshot_digest", block["parameter_snapshot_digest"]),
            ("adapter_digest", block["adapter_digest"]),
            ("adapter_name", block["adapter_name"]),
            ("scheduler", f"{block['scheduler_name']} ({block['scheduler_version']})"),
            ("transport", block["transport"]),
            ("validate_engine_version", block["validate_engine_version"]),
        )
        rows = "".join(
            f'<div class="kv-row"><dt>{_esc(k)}</dt><dd><code>{_esc(v)}</code></dd></div>'
            for k, v in fields
        )
        run_cards.append(
            '<div class="repro-panel">'
            f'<div class="repro-panel-title">{_esc(block["label"])}</div>'
            f'<dl class="kv-grid">{rows}</dl>'
            "</div>"
        )

    return f"""
<section id="section-reproducibility" class="module-card" data-module="reproducibility">
  <div class="section-head">
    <div>
      <div class="eyebrow">08 · 复现信息</div>
      <h2>确定性指纹与复现命令</h2>
    </div>
    <div class="section-meta">schema {_esc(vm["schema_version"])}</div>
  </div>
  <div class="repro-grid">
    {"".join(run_cards)}
  </div>
  <div class="replay-box">
    <div class="replay-head">
      <span>完整复现 CLI 命令</span>
      <button type="button" class="copy-btn" id="copy-replay-btn" data-copy-target="replay-command-text">复制命令</button>
    </div>
    <pre class="replay-pre"><code id="replay-command-text">{_esc(display_cmd)}</code></pre>
  </div>
</section>
"""


def _render_boundaries_section(vm: Mapping[str, Any]) -> str:
    boundaries = vm["uncovered_boundaries"]
    if boundaries:
        items_html = "".join(
            f'<li><span class="b-idx">0{idx + 1}</span><span>{_esc(text)}</span></li>'
            for idx, text in enumerate(boundaries)
        )
        content = f'<ul class="boundary-list">{items_html}</ul>'
    else:
        content = '<div class="empty-box tone-neutral">当前报告元数据未声明额外未覆盖边界条目。</div>'

    return f"""
<section id="section-boundaries" class="module-card" data-module="boundaries">
  <div class="section-head">
    <div>
      <div class="eyebrow">09 · 未覆盖的能力和验证边界</div>
      <h2>当前验证范围与明确边界声明</h2>
    </div>
    <div class="section-meta">{len(boundaries)} 项边界说明</div>
  </div>
  {content}
</section>
"""


_CSS = """
:root{
  --blue:#3558a9;
  --blue-dark:#234b96;
  --blue-soft:#e9effa;
  --ink:#16253b;
  --dim:#586981;
  --line:#dce4f0;
  --bg:#f3f6fa;
  --card:#ffffff;
  --surface:#f9fbfe;
  --green:#107568;
  --green-bg:#e0f1eb;
  --orange:#ac4319;
  --orange-bg:#ffebdf;
  --amber:#9a5b00;
  --amber-bg:#fff4d6;
  --mono:"SF Mono",Menlo,Consolas,monospace;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;background:var(--bg);color:var(--ink);font:15px/1.55 -apple-system,"PingFang SC","Helvetica Neue",sans-serif;-webkit-font-smoothing:antialiased;overflow-x:clip}
main{width:min(1160px,calc(100% - 32px));margin:0 auto;padding:22px 0 36px}
code{font:12px/1.45 var(--mono);color:#2b4162;overflow-wrap:anywhere;word-break:break-word}
h1,h2,h3{margin:0;color:var(--ink);font-weight:650;letter-spacing:-0.4px}
h1{font-size:28px;line-height:1.28}
h2{font-size:20px;line-height:1.32}
h3{font-size:16px;line-height:1.38}
p{margin:6px 0 0;color:var(--dim)}

.site-header{display:flex;align-items:center;justify-content:space-between;gap:16px;padding-bottom:16px;border-bottom:1px solid #cdd7e7;flex-wrap:wrap}
.mark{font:30px/1 "Gill Sans","Helvetica Neue",sans-serif;letter-spacing:-1.3px;color:#191919;font-weight:400;white-space:nowrap}
.mark strong{color:var(--blue);font-weight:600}
.mark em{font-size:22px;letter-spacing:-0.3px;font-style:normal;font-weight:400;margin-left:9px;color:#191919}
.header-meta{color:#47607b;font-size:13px;display:flex;align-items:center;gap:10px;flex-wrap:wrap}

.jump-nav{display:flex;flex-wrap:wrap;gap:8px;margin:16px 0 20px}
.jump-nav a{text-decoration:none;color:var(--dim);background:var(--card);border:1px solid var(--line);border-radius:9px;padding:6px 11px;font-size:13px;font-weight:500;transition:background .15s,color .15s,border-color .15s}
.jump-nav a:hover{color:var(--blue-dark);border-color:var(--blue);background:var(--blue-soft)}

.module-card{background:var(--card);border:1px solid var(--line);border-radius:15px;padding:22px 24px;margin:0 0 18px;box-shadow:0 3px 9px #192d4710;min-width:0}
.section-head{display:flex;align-items:flex-end;justify-content:space-between;gap:14px;margin-bottom:16px;flex-wrap:wrap}
.eyebrow{font:600 12px/1.3 var(--mono);color:var(--blue);letter-spacing:0.3px;text-transform:uppercase;margin-bottom:4px}
.section-meta{font:12.5px/1.4 var(--mono);color:var(--dim);background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:5px 10px}

.verdict-banner{display:flex;align-items:center;justify-content:space-between;gap:18px;padding:18px 20px;border-radius:12px;border:1px solid var(--line);margin-bottom:18px;flex-wrap:wrap}
.verdict-banner.tone-good{background:var(--green-bg);border-color:#b9dfd4}
.verdict-banner.tone-bad{background:var(--orange-bg);border-color:#f3c8b2}
.verdict-banner.tone-warn{background:var(--amber-bg);border-color:#ebd496}
.verdict-banner.tone-neutral{background:var(--surface)}
.verdict-main{min-width:0;flex:1 1 240px}
.banner-sub{font-size:14px;color:#394c66;margin-top:6px;overflow-wrap:anywhere}
.verdict-badges{display:flex;align-items:center;gap:10px;flex-wrap:wrap}

.flag{display:inline-flex;align-items:center;gap:7px;padding:7px 13px;border-radius:8px;font-size:13.5px;font-weight:600;white-space:nowrap}
.flag:before{content:"";width:7px;height:7px;border-radius:50%;background:currentColor;display:block}
.flag-good{background:var(--green-bg);color:var(--green);border:1px solid #b4ded1}
.flag-bad{background:var(--orange-bg);color:var(--orange);border:1px solid #efc2ab}
.flag-warn{background:var(--amber-bg);color:var(--amber);border:1px solid #e6cd8a}
.flag-neutral{background:#edf1f6;color:var(--dim);border:1px solid var(--line)}

.exit-badge{font:600 12.5px/1.3 var(--mono);padding:7px 12px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--ink);white-space:nowrap}
.exit-0{border-color:#b4ded1;color:var(--green)}
.exit-1{border-color:#efc2ab;color:var(--orange)}
.exit-2{border-color:#e6cd8a;color:var(--amber)}

.kpi-grid{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:12px;margin-bottom:16px}
.kpi-card{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:14px 15px;min-width:0}
.kpi-card.kpi-good{border-top:3px solid var(--green)}
.kpi-card.kpi-bad{border-top:3px solid var(--orange)}
.kpi-card.kpi-warn{border-top:3px solid var(--amber)}
.kpi-card.kpi-neutral{border-top:3px solid var(--blue)}
.kpi-label{font-size:12.5px;color:var(--dim);font-weight:550}
.kpi-value{font-size:24px;line-height:1.25;font-weight:650;color:var(--ink);margin:6px 0 4px;overflow-wrap:anywhere}
.kpi-sub{font-size:12px;color:var(--dim);overflow-wrap:anywhere}

.metric-bars{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
.metric-row{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:12px 14px;min-width:0}
.metric-head{display:flex;justify-content:space-between;gap:10px;font-size:13px;font-weight:550;color:var(--ink);margin-bottom:8px;flex-wrap:wrap}
.metric-head span:last-child{color:var(--dim);font-weight:500}
.stacked-bar{display:flex;height:10px;border-radius:999px;background:#e5ebf5;overflow:hidden}
.seg-good{background:var(--green)}
.seg-bad{background:var(--orange)}
.seg-warn{background:var(--amber)}
.seg-blue{background:var(--blue)}

.charts-grid{display:grid;grid-template-columns:minmax(0,340px) minmax(0,1fr);gap:14px;margin-bottom:16px}
.chart-panel{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:14px 16px;min-width:0}
.chart-title{font-size:13.5px;font-weight:600;color:var(--ink);margin-bottom:10px}
.donut-wrap{display:flex;align-items:center;gap:16px;flex-wrap:wrap;justify-content:center}
.donut-svg{width:152px;height:152px;flex-shrink:0}
.bars-svg{width:100%;height:auto;display:block}
.legend{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:8px;font-size:13px;color:var(--dim)}
.legend li{display:flex;align-items:center;gap:8px}
.legend b{color:var(--ink);font-weight:600}
.dot{width:10px;height:10px;border-radius:50%;display:inline-block}
.dot-good{background:var(--green)}
.dot-bad{background:var(--orange)}
.dot-warn{background:var(--amber)}

.filter-bar,.timeline-controls{display:flex;align-items:flex-end;gap:12px;flex-wrap:wrap;margin-bottom:14px;padding:12px 14px;background:var(--surface);border:1px solid var(--line);border-radius:10px}
.filter-bar label,.timeline-controls label{display:flex;flex-direction:column;gap:4px;font-size:12px;font-weight:550;color:var(--dim);min-width:130px}
.filter-bar .search-wrap,.timeline-controls .grow{flex:1 1 220px}
.timeline-controls .check-label{flex-direction:row;align-items:center;gap:7px;padding:8px 4px;font-size:13px;color:var(--ink);min-width:auto}
select,input[type="search"]{font:13.5px/1.3 inherit;color:var(--ink);background:var(--card);border:1px solid #c7d4e6;border-radius:8px;padding:7px 10px;min-width:0;width:100%}
select:focus,input[type="search"]:focus{outline:2px solid var(--blue-soft);border-color:var(--blue)}

.table-wrap{width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;border:1px solid var(--line);border-radius:11px;background:var(--card)}
.data-table{width:100%;border-collapse:collapse;font-size:13.5px}
.data-table th,.data-table td{padding:10px 12px;text-align:left;border-bottom:1px solid #e7edf6;vertical-align:top}
.data-table thead th{background:var(--surface);color:#425670;font-weight:600;font-size:12.5px;white-space:nowrap}
.data-table tbody tr:last-child td{border-bottom:none}
.data-table tbody tr:hover{background:#f7fafe}
.data-table th.num,.data-table td.num{text-align:right;white-space:nowrap}
.data-table td.nowrap,.data-table td.case-id{white-space:nowrap}
.data-table td.nowrap code,.data-table td.case-id code{white-space:nowrap;word-break:normal;overflow-wrap:normal}
.cell-title{font-weight:550;color:var(--ink)}
.sub-mono{font:11.5px/1.35 var(--mono);color:var(--dim);margin-top:2px}
.empty-row td{text-align:center;color:var(--dim);padding:20px}
.empty-inline{text-align:center;color:var(--dim);padding:16px;font-size:13.5px}

.pill{display:inline-flex;align-items:center;padding:3px 9px;border-radius:999px;font-size:12px;font-weight:600;white-space:nowrap}
.pill.tone-good{background:var(--green-bg);color:var(--green)}
.pill.tone-bad{background:var(--orange-bg);color:var(--orange)}
.pill.tone-warn{background:var(--amber-bg);color:var(--amber)}
.pill.tone-neutral{background:#edf1f6;color:var(--dim)}
.tag{display:inline-block;background:var(--blue-soft);color:var(--blue-dark);border-radius:6px;padding:2px 8px;font-size:12px;font-weight:550;white-space:nowrap}

.link-btn,.copy-btn,.seg-btn,.tab-btn{font-family:inherit;cursor:pointer;border:1px solid var(--line);background:var(--card);color:var(--blue-dark);border-radius:8px;padding:5px 10px;font-size:12.5px;font-weight:600;white-space:nowrap;transition:background .15s,border-color .15s}
.link-btn:hover,.copy-btn:hover,.seg-btn:hover,.tab-btn:hover{background:var(--blue-soft);border-color:var(--blue)}
.seg-toggle{display:inline-flex;border:1px solid #c7d4e6;border-radius:8px;overflow:hidden}
.seg-btn{border:none;border-radius:0;padding:7px 12px;color:var(--dim)}
.seg-btn[aria-pressed="true"]{background:var(--blue);color:#ffffff}

.fault-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}
.fault-card{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:13px 14px;display:flex;flex-direction:column;gap:9px;min-width:0}
.fault-card.tone-border-good{border-left:4px solid var(--green)}
.fault-card.tone-border-bad{border-left:4px solid var(--orange);background:#fff8f4}
.fault-card.tone-border-neutral{border-left:4px solid #b5c3d6}
.fault-top{display:flex;align-items:flex-start;justify-content:space-between;gap:8px}
.fault-name{font-size:14px;font-weight:600;color:var(--ink)}
.fault-metrics{display:flex;flex-direction:column;gap:2px;font-size:12.5px;color:var(--dim)}
.fault-metrics b{color:var(--ink);font-weight:650}
.fault-cases{font-size:12px;color:var(--dim);overflow-wrap:anywhere}

.comp-banner{padding:14px 16px;border-radius:11px;border:1px solid var(--line);margin-bottom:14px}
.comp-banner.tone-good{background:var(--green-bg);border-color:#b9dfd4}
.comp-banner.tone-warn{background:var(--amber-bg);border-color:#e6cd8a}
.comp-banner.tone-neutral{background:var(--surface)}
.comp-banner-title{font-size:15px;font-weight:650;color:var(--ink)}
.comp-banner-sub{font-size:13.5px;color:#3c506b;margin-top:4px}
.mismatch-list{margin:8px 0 0 18px;padding:0;font-size:13px;color:var(--amber)}

.diff-caption{font-weight:600;color:var(--dim);font-size:13px;margin-bottom:8px}
.diff-table{table-layout:fixed;min-width:900px}
.diff-table th:nth-child(1){width:24%}
.diff-table th:nth-child(2){width:17%}
.diff-table th:nth-child(3){width:13%}
.diff-table th:nth-child(4){width:31%}
.diff-table td{overflow-wrap:anywhere}
.diff-status{display:flex;align-items:center;gap:4px;flex-wrap:wrap;margin-bottom:4px}
.diff-note{margin-top:5px;font-size:12px}
.diff-note summary{cursor:pointer;color:var(--blue-dark);font-weight:550}
.diff-kpi-grid{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:10px;margin-bottom:16px}
.diff-kpi{background:var(--surface);border:1px solid var(--line);border-radius:11px;padding:12px 13px;min-width:0}
.diff-kpi.tone-chip-bad{border-top:3px solid var(--orange)}
.diff-kpi.tone-chip-good{border-top:3px solid var(--green)}
.diff-kpi.tone-chip-warn{border-top:3px solid var(--amber)}
.diff-kpi-label{font-size:13px;font-weight:600;color:var(--ink)}
.diff-kpi-code{margin-top:2px}
.diff-kpi-val{font-size:22px;font-weight:650;color:var(--ink);margin-top:6px}
.rule-diff-list{display:flex;flex-direction:column;gap:4px;min-width:140px}
.rule-diff-row{display:flex;align-items:center;gap:4px;flex-wrap:wrap}
.rule-diff-tag{font-size:11px;font-weight:600;color:var(--dim);min-width:34px}
.rule-pill{font-family:var(--mono);font-size:11px;padding:2px 7px;max-width:100%;white-space:normal;overflow-wrap:anywhere;border-radius:6px}

.sub-tabs{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:14px}
.tab-btn{display:inline-flex;align-items:center;gap:7px;padding:7px 12px;color:var(--dim)}
.tab-btn span{font:600 12px var(--mono);color:var(--blue)}
.tab-btn[aria-pressed="true"]{background:var(--blue-soft);border-color:var(--blue);color:var(--blue-dark)}

.div-header{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;margin-bottom:12px;flex-wrap:wrap}
.div-meta{font-size:13px;color:var(--dim);margin-top:4px}
.cmp-board{border:1px solid var(--line);border-radius:12px;overflow:hidden;background:var(--card)}
.cmp-row{display:grid;grid-template-columns:150px repeat(2,minmax(0,1fr));align-items:stretch}
.cmp-row+.cmp-row{border-top:1px solid #e4e9f1}
.cmp-row>div{padding:14px 18px;min-width:0;display:flex;flex-direction:column;justify-content:center;gap:4px}
.cmp-row>div+div{border-left:1px solid #e2e8f0}
.cmp-label{background:var(--surface);font-weight:550;color:#405570;font-size:13.5px}
.cmp-label small{font:11px var(--mono);color:#75879e;letter-spacing:0.4px}
.cmp-label.break{background:#edf2fb;color:var(--blue-dark)}
.cmp-label.break small{color:var(--blue)}
.who{display:flex;align-items:center;gap:9px;font-size:15px;font-weight:600;flex-wrap:wrap}
.who b{font:600 13px var(--mono);background:#e5ecfa;border-radius:6px;padding:3px 7px;color:var(--blue-dark)}
.who span{font-size:12.5px;font-weight:600;margin-left:auto;color:var(--green)}
.who span.bad{color:var(--orange)}
.cmp-row .safe{background:#eff8f5}
.cmp-row .safe .div-ev-title{color:var(--green)}
.cmp-row .alert{background:#fff4ed}
.cmp-row .alert .div-ev-title{color:var(--orange)}
.div-ev-title{font-size:14.5px;font-weight:600;color:var(--ink);overflow-wrap:anywhere}
.div-ev-sub{font-size:12.5px;margin:2px 0 0;color:var(--dim)}
.cmp-ports{background:var(--surface)}

.pos{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.pos span{display:inline-flex;align-items:center;gap:6px;font-size:13px;color:var(--ink)}
.key{width:16px;height:12px;border-radius:3px;display:inline-block;background:radial-gradient(#fff 1px,transparent 1.5px) 1px 1px/4px 4px,#446ab1;border:1px solid #41639e;flex-shrink:0}
.key.alt{background-color:#73859a;border-color:#73859a}

.callout-aside{margin-top:14px;display:grid;grid-template-columns:108px minmax(0,1fr);gap:8px 12px;border-left:3px solid var(--blue);padding:4px 0 4px 16px;font-size:14px}
.callout-aside span{color:var(--blue-dark);font-weight:600}
.callout-aside div{color:var(--ink);overflow-wrap:anywhere}

.ev-row-fault{background:#fff8eb}
.ev-row-violation{background:#fff3ec}
.ev-row-fault.ev-row-violation{background:#ffece2}
.lc-strip{display:flex;flex-wrap:wrap;gap:4px}
.lc-pill{font:550 11px/1.2 var(--mono);padding:3px 6px;border-radius:5px;border:1px solid transparent;white-space:nowrap}
.lc-on{background:var(--green-bg);color:var(--green);border-color:#bce2d6}
.lc-off{background:#f1f4f9;color:#8596ac;border-color:#e2e8f1}
.lc-lost{background:var(--orange-bg);color:var(--orange);border-color:#efb99d}
.badge-stack{display:flex;flex-wrap:wrap;gap:5px}
.slots-footer{display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin-top:12px;padding:11px 14px;background:var(--surface);border:1px solid var(--line);border-radius:10px}
.slots-footer-label{font-size:13px;font-weight:600;color:#405570;white-space:nowrap}

.v-groups-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
.v-group{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:14px 16px;min-width:0}
.v-group-head{display:flex;align-items:flex-start;justify-content:space-between;gap:10px;padding-bottom:10px;border-bottom:1px solid var(--line);margin-bottom:10px}
.v-empty{font-size:13px;color:var(--green);background:var(--green-bg);border-radius:8px;padding:9px 11px}
.v-item{background:var(--card);border:1px solid #e4e9f2;border-radius:9px;padding:10px 12px;margin-top:8px}
.v-item-head{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:6px}
.v-loc{font:11.5px var(--mono);color:var(--dim);margin-left:auto}
.v-msg{font-size:13.5px;color:var(--ink);font-weight:500;overflow-wrap:anywhere}
.v-fix{font-size:12.5px;color:#354a66;margin-top:6px;padding-top:6px;border-top:1px dashed #e1e8f2;overflow-wrap:anywhere}
.v-fix b{color:var(--blue-dark);font-weight:600}

.repro-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(300px,100%),1fr));gap:14px;margin-bottom:14px}
.repro-panel{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:14px 16px;min-width:0}
.repro-panel-title{font-size:14px;font-weight:650;color:var(--blue-dark);margin-bottom:10px}
.kv-grid{margin:0;display:grid;grid-template-columns:1fr;gap:6px}
.kv-row{display:grid;grid-template-columns:188px minmax(0,1fr);gap:8px;font-size:12.5px;padding:4px 0;border-bottom:1px solid #e8eef7}
.kv-row:last-child{border-bottom:none}
.kv-row dt{color:var(--dim);font-weight:550;overflow-wrap:anywhere}
.kv-row dd{margin:0;min-width:0}

.replay-box{background:#16253b;color:#edf3fc;border-radius:12px;padding:14px 16px}
.replay-head{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:8px;font-size:13px;font-weight:600;color:#c9d8ef;flex-wrap:wrap}
.replay-box .copy-btn{background:#234b96;border-color:#3b66b8;color:#ffffff}
.replay-box .copy-btn:hover{background:#3558a9}
.replay-pre{margin:0;white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-word;font:12.5px/1.5 var(--mono);color:#f3f7fd}
.replay-pre code{color:#f3f7fd}

.boundary-list{list-style:none;margin:0;padding:0;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.boundary-list li{display:flex;align-items:flex-start;gap:10px;background:var(--surface);border:1px solid var(--line);border-left:3px solid var(--amber);border-radius:10px;padding:11px 13px;font-size:13.5px;color:var(--ink);overflow-wrap:anywhere}
.b-idx{font:600 12px var(--mono);color:var(--amber);background:var(--amber-bg);border-radius:6px;padding:2px 6px;flex-shrink:0}
.empty-box{padding:14px 16px;border-radius:10px;border:1px solid var(--line);font-size:14px;font-weight:500}
.empty-box.tone-good{background:var(--green-bg);color:var(--green);border-color:#b9dfd4}
.empty-box.tone-neutral{background:var(--surface);color:var(--dim)}
.muted{color:var(--dim);font-size:12.5px}

.site-footer{display:flex;align-items:center;justify-content:space-between;gap:12px;border-top:1px solid var(--line);margin-top:20px;padding-top:14px;color:#647389;font-size:12px;flex-wrap:wrap}
.footer-id{font:12px var(--mono);color:var(--dim)}

@media (max-width:900px){
  .kpi-grid{grid-template-columns:repeat(2,minmax(0,1fr))}
  .metric-bars,.charts-grid,.v-groups-grid,.boundary-list{grid-template-columns:minmax(0,1fr)}
  .fault-grid{grid-template-columns:repeat(2,minmax(0,1fr))}
  .diff-kpi-grid{grid-template-columns:repeat(3,minmax(0,1fr))}
  .cmp-row{grid-template-columns:116px repeat(2,minmax(0,1fr))}
  .cmp-row>div{padding:12px}
}
@media (max-width:600px){
  main{width:calc(100% - 20px);padding:16px 0 28px}
  .mark{font-size:26px}
  .mark em{font-size:19px;margin-left:7px}
  .module-card{padding:15px 14px;border-radius:13px}
  h1{font-size:22px}
  h2{font-size:18px}
  .flag,.exit-badge{white-space:normal;max-width:100%;overflow-wrap:anywhere}
  .filter-bar label,.timeline-controls label{flex:1 1 100%;min-width:0}
  .kpi-grid,.fault-grid,.repro-grid{grid-template-columns:minmax(0,1fr)}
  .diff-kpi-grid{grid-template-columns:repeat(2,minmax(0,1fr))}
  .cmp-row{grid-template-columns:repeat(2,minmax(0,1fr))}
  .cmp-row .cmp-label{grid-column:1/-1;padding:8px 12px;flex-direction:row;align-items:center;justify-content:flex-start;gap:8px}
  .cmp-row>div:nth-child(2){border-left:none}
  .cmp-row.cmp-head .cmp-label{display:none}
  .callout-aside{grid-template-columns:minmax(0,1fr);padding-left:12px}
  .kv-row{grid-template-columns:minmax(0,1fr);gap:2px}
  .jump-nav a{font-size:12px;padding:5px 9px}
}
"""

_SCRIPT = """
(function(){
  "use strict";
  var dataEl = document.getElementById("validate-report-data");
  if (!dataEl) { return; }
  var VM = JSON.parse(dataEl.textContent || "{}");
  var LIFECYCLE_STAGES = [
    ["request_received", "received", "已接收"],
    ["action_started", "started", "已启动"],
    ["action_effective", "effective", "已生效"],
    ["action_completed", "completed", "已完成"],
    ["receipt_sent", "receipt_sent", "回执发出"],
    ["client_confirmed", "confirmed", "客户端确认"]
  ];

  function esc(val) {
    return String(val == null ? "" : val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtSim(v) {
    return v == null ? "N/A" : Number(v).toFixed(2) + "s";
  }

  function fmtWall(v) {
    return v == null ? "N/A" : Number(v).toFixed(3) + "s";
  }

  function renderSlots(slots) {
    var keys = Object.keys(slots || {}).sort();
    if (!keys.length) {
      return '<span class="muted">无最终板位记录</span>';
    }
    return '<div class="pos">' + keys.map(function(k, idx){
      var cls = (idx % 2) ? "key alt" : "key";
      var val = slots[k] == null ? "未定位 (None)" : String(slots[k]);
      return '<span><i class="' + cls + '"></i>' + esc(k) + ' <code>' + esc(val) + '</code></span>';
    }).join("") + '</div>';
  }

  function renderLifecycle(lc, delivered) {
    var flags = lc || {};
    return '<div class="lc-strip">' + LIFECYCLE_STAGES.map(function(pair){
      var key = pair[0], shortTok = pair[1], zh = pair[2];
      var active = Boolean(flags[key]);
      var cls = "lc-pill lc-off";
      var title = zh + ": 未达成";
      if (key === "receipt_sent" && delivered === false) {
        cls = "lc-pill lc-lost";
        title = zh + ": 未送达";
      } else if (active) {
        cls = "lc-pill lc-on";
        title = zh + ": 已达成";
      }
      return '<span class="' + cls + '" title="' + esc(title) + '">' + esc(shortTok) + '</span>';
    }).join("") + '</div>';
  }

  // Module 2: Scenario filters
  var verdictSel = document.getElementById("filter-verdict");
  var transportSel = document.getElementById("filter-transport");
  var categorySel = document.getElementById("filter-category");
  var searchInp = document.getElementById("filter-search");
  var scenarioTbody = document.getElementById("scenario-tbody");
  var countLabel = document.getElementById("scenario-count-label");
  var emptyFilter = document.getElementById("scenario-empty-filter");

  function applyScenarioFilter() {
    if (!scenarioTbody) { return; }
    var vVal = verdictSel ? verdictSel.value : "ALL";
    var tVal = transportSel ? transportSel.value : "ALL";
    var cVal = categorySel ? categorySel.value : "ALL";
    var qVal = searchInp ? searchInp.value.trim().toLowerCase() : "";
    var rows = scenarioTbody.querySelectorAll("tr[data-verdict]");
    var shown = 0;
    for (var i = 0; i < rows.length; i++) {
      var r = rows[i];
      var ok = true;
      if (vVal !== "ALL" && r.getAttribute("data-verdict") !== vVal) { ok = false; }
      if (tVal !== "ALL" && r.getAttribute("data-transport") !== tVal) { ok = false; }
      if (cVal !== "ALL" && r.getAttribute("data-category") !== cVal) { ok = false; }
      if (qVal && (r.getAttribute("data-search") || "").indexOf(qVal) === -1) { ok = false; }
      r.hidden = !ok;
      if (ok) { shown++; }
    }
    if (countLabel) {
      countLabel.textContent = "显示 " + shown + " / " + rows.length + " 个场景";
    }
    if (emptyFilter) {
      emptyFilter.hidden = !(rows.length > 0 && shown === 0);
    }
  }
  [verdictSel, transportSel, categorySel].forEach(function(el){
    if (el) { el.addEventListener("change", applyScenarioFilter); }
  });
  if (searchInp) { searchInp.addEventListener("input", applyScenarioFilter); }

  // Module 5: Divergence switcher
  function renderEventSnippet(ev, emptyText) {
    if (!ev) {
      return '<div class="div-ev-title">' + esc(emptyText) + '</div><p class="div-ev-sub">该步骤未产生对应事件</p>';
    }
    var title = ev.operation ? (ev.operation + " (" + (ev.event_type || "event") + ")") : (ev.event_type || "event");
    var bits = [];
    if (ev.event_seq != null) { bits.push("#" + ev.event_seq); }
    if (ev.sim_time_s != null) { bits.push("t=" + fmtSim(ev.sim_time_s)); }
    if (ev.device_id) { bits.push("device=" + ev.device_id); }
    if (ev.carrier_id) { bits.push("carrier=" + ev.carrier_id); }
    if (ev.error_code) { bits.push("err=" + ev.error_code); }
    if (ev.fault_type) { bits.push("fault=" + ev.fault_type); }
    if (ev.delivered === false) { bits.push("delivered=false"); }
    if (ev.effective === true) { bits.push("effective=true"); }
    var sub = bits.length ? bits.join(" · ") : "已记录事件";
    return '<div class="div-ev-title">' + esc(title) + '</div><p class="div-ev-sub"><code>' + esc(sub) + '</code></p>';
  }

  function renderDivergence(idx) {
    var stage = document.getElementById("divergence-stage");
    var list = VM.divergences || [];
    if (!stage || !list[idx]) { return; }
    var d = list[idx];
    var isComp = d.mode === "comparison";
    var leftCode = isComp ? "A" : "预期";
    var rightCode = isComp ? "B" : "实际";
    var leftTitle = isComp ? "基线版本 (Baseline)" : "期望规范行为";
    var rightTitle = isComp ? "候选版本 (Candidate)" : "当前版本实测行为";
    var rightBad = d.candidate_verdict === "FAIL" || d.diff_category === "regression" || d.diff_category === "existing_issue" || d.diff_category === "single_run_violation";
    var leftTone = (d.baseline_verdict === "PASS" || !isComp) ? "safe" : "";
    var rightTone = rightBad ? "alert" : "safe";
    var flagCls = rightBad ? "flag flag-bad" : "flag flag-good";
    var flagText = (d.diff_label || d.diff_category) + " · Step " + d.step_index + " @ " + fmtSim(d.sim_time_s);
    var slotsRow = "";
    if ((d.baseline_final_slots && Object.keys(d.baseline_final_slots).length) || (d.candidate_final_slots && Object.keys(d.candidate_final_slots).length)) {
      slotsRow = '<div class="cmp-row cmp-ports"><div class="cmp-label">最终板位</div>'
        + '<div>' + renderSlots(d.baseline_final_slots) + '</div>'
        + '<div>' + renderSlots(d.candidate_final_slots) + '</div></div>';
    }
    stage.innerHTML =
      '<div class="div-header"><div><h3>' + esc(d.title) + ' <code>' + esc(d.case_id) + '</code></h3>'
      + '<p class="div-meta">分歧类型: <code>' + esc(d.divergence_kind) + '</code> · 步骤序号: <b>' + esc(d.step_index) + '</b> · 仿真时间: <b>' + esc(fmtSim(d.sim_time_s)) + '</b></p></div>'
      + '<span class="' + flagCls + '">' + esc(flagText) + '</span></div>'
      + '<div class="cmp-board">'
      + '<div class="cmp-row cmp-head"><div class="cmp-label">对照维度</div>'
      + '<div><div class="who"><b>' + esc(leftCode) + '</b>' + esc(leftTitle) + '<span>' + esc(d.baseline_verdict || "参考") + '</span></div></div>'
      + '<div><div class="who"><b>' + esc(rightCode) + '</b>' + esc(rightTitle) + '<span class="' + (rightBad ? "bad" : "") + '">' + esc(d.candidate_verdict || "实测") + '</span></div></div></div>'
      + '<div class="cmp-row cmp-fork"><div class="cmp-label break"><small>STEP ' + esc(d.step_index) + '</small>首个分歧点</div>'
      + '<div class="' + leftTone + '">' + renderEventSnippet(d.baseline_event, "无对应指令或保持等待") + '</div>'
      + '<div class="' + rightTone + '">' + renderEventSnippet(d.candidate_event, "无对应指令") + '</div></div>'
      + slotsRow + '</div>'
      + '<aside class="callout-aside"><span>分歧原因</span><div>' + esc(d.reason || "检测到事件序列偏离。") + '</div>'
      + '<span>定位坐标</span><div>用例 <code>' + esc(d.case_id) + '</code> · Step <code>' + esc(d.step_index) + '</code> · Sim <code>' + esc(fmtSim(d.sim_time_s)) + '</code></div></aside>';

    var btns = document.querySelectorAll("[data-div-index]");
    for (var i = 0; i < btns.length; i++) {
      btns[i].setAttribute("aria-pressed", String(Number(btns[i].getAttribute("data-div-index")) === idx));
    }
  }
  document.querySelectorAll("[data-div-index]").forEach(function(btn){
    btn.addEventListener("click", function(){
      renderDivergence(Number(btn.getAttribute("data-div-index")));
    });
  });

  // Module 6: Timeline switcher
  var tlSelect = document.getElementById("timeline-case-select");
  var tlTbody = document.getElementById("timeline-tbody");
  var tlMeta = document.getElementById("timeline-meta");
  var tlSlots = document.getElementById("timeline-slots");
  var tlFaultOnly = document.getElementById("timeline-fault-only");
  var tlSource = "candidate";

  function renderTimeline() {
    if (!tlSelect || !tlTbody) { return; }
    var cid = tlSelect.value;
    var tl = (VM.timelines || {})[cid];
    if (!tl) {
      tlTbody.innerHTML = '<tr class="empty-row"><td colspan="7">暂无事件时间轴数据。</td></tr>';
      return;
    }
    var rawEvents = (tlSource === "baseline") ? (tl.baseline_events || []) : (tl.events || []);
    var slots = (tlSource === "baseline") ? (tl.baseline_final_carrier_slots || {}) : (tl.final_carrier_slots || {});
    var verdict = (tlSource === "baseline") ? (tl.baseline_verdict || "N/A") : (tl.verdict || "N/A");
    var onlyFault = tlFaultOnly ? tlFaultOnly.checked : false;
    var events = onlyFault ? rawEvents.filter(function(ev){ return ev.is_fault || ev.is_violation || ev.error_code || ev.delivered === false; }) : rawEvents;

    if (tlMeta) {
      var srcTag = (VM.report_kind === "comparison") ? (" · " + (tlSource === "baseline" ? "Baseline" : "Candidate")) : "";
      tlMeta.textContent = "用例 " + tl.case_id + srcTag + " · " + events.length + "/" + rawEvents.length + " 条事件 · 传输 " + tl.transport + " · 判定 " + verdict;
    }
    if (tlSlots) {
      tlSlots.innerHTML = renderSlots(slots);
    }
    if (!events.length) {
      tlTbody.innerHTML = '<tr class="empty-row"><td colspan="7">当前筛选条件下无匹配事件。</td></tr>';
      return;
    }
    tlTbody.innerHTML = events.map(function(ev){
      var cls = [];
      if (ev.is_fault) { cls.push("ev-row-fault"); }
      if (ev.is_violation) { cls.push("ev-row-violation"); }
      var badges = [];
      if (ev.is_fault) {
        var ft = ev.fault_type || "fault";
        var fid = ev.fault_id ? (" (" + ev.fault_id + ")") : "";
        badges.push('<span class="pill tone-warn">FAULT: ' + esc(ft + fid) + '</span>');
      }
      if (ev.error_code) {
        badges.push('<span class="pill tone-bad">' + esc(ev.error_code) + '</span>');
      }
      if (ev.is_violation) {
        badges.push('<span class="pill tone-bad">关联违规</span>');
      }
      if (ev.delivered === false) {
        badges.push('<span class="pill tone-warn">回执未送达</span>');
      }
      var targets = [];
      if (ev.device_id) { targets.push("dev:" + ev.device_id); }
      if (ev.carrier_id) { targets.push("car:" + ev.carrier_id); }
      if (ev.job_id) { targets.push("job:" + ev.job_id); }
      if (ev.operation_id) { targets.push("op:" + ev.operation_id); }
      var opLabel = ev.operation || ev.event_type || "event";
      var subType = ev.operation ? (ev.event_type || "") : "";
      return '<tr' + (cls.length ? (' class="' + cls.join(" ") + '"') : '') + '>'
        + '<td class="num"><code>#' + esc(ev.event_seq) + '</code></td>'
        + '<td class="num"><code>' + esc(fmtSim(ev.sim_time_s)) + '</code><div class="sub-mono">wall ' + esc(fmtWall(ev.wall_time_s)) + '</div></td>'
        + '<td><div class="cell-title">' + esc(opLabel) + '</div><div class="sub-mono">' + esc(subType) + '</div></td>'
        + '<td><code>' + esc(ev.caller || "") + '</code><div class="sub-mono">' + esc(ev.transport || "") + '</div></td>'
        + '<td><code>' + esc(targets.length ? targets.join(" · ") : "N/A") + '</code></td>'
        + '<td>' + renderLifecycle(ev.lifecycle, ev.delivered) + '</td>'
        + '<td><div class="badge-stack">' + (badges.length ? badges.join("") : '<span class="muted">正常</span>') + '</div></td>'
        + '</tr>';
    }).join("");
  }

  if (tlSelect) { tlSelect.addEventListener("change", renderTimeline); }
  if (tlFaultOnly) { tlFaultOnly.addEventListener("change", renderTimeline); }
  document.querySelectorAll("[data-tl-source]").forEach(function(btn){
    btn.addEventListener("click", function(){
      tlSource = btn.getAttribute("data-tl-source") || "candidate";
      document.querySelectorAll("[data-tl-source]").forEach(function(other){
        other.setAttribute("aria-pressed", String(other === btn));
      });
      renderTimeline();
    });
  });

  document.querySelectorAll("[data-jump-case]").forEach(function(btn){
    btn.addEventListener("click", function(){
      var cid = btn.getAttribute("data-jump-case");
      if (tlSelect && cid) {
        tlSelect.value = cid;
        renderTimeline();
        var sec = document.getElementById("section-timeline");
        if (sec && sec.scrollIntoView) { sec.scrollIntoView({ behavior: "smooth", block: "start" }); }
      }
    });
  });

  // Module 8: Copy replay command
  var copyBtn = document.getElementById("copy-replay-btn");
  if (copyBtn) {
    copyBtn.addEventListener("click", function(){
      var targetId = copyBtn.getAttribute("data-copy-target");
      var codeEl = targetId ? document.getElementById(targetId) : null;
      var text = codeEl ? codeEl.textContent : "";
      function markCopied() {
        var prev = copyBtn.textContent;
        copyBtn.textContent = "已复制";
        setTimeout(function(){ copyBtn.textContent = prev; }, 1600);
      }
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(markCopied).catch(function(){
          fallbackCopy(text, markCopied);
        });
      } else {
        fallbackCopy(text, markCopied);
      }
    });
  }

  function fallbackCopy(text, onDone) {
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand("copy"); } catch (e) {}
    document.body.removeChild(ta);
    onDone();
  }
})();
"""


class HtmlReportRenderer:
    """Standalone offline HTML visualization renderer implementing HtmlReportRendererProtocol."""

    def render_report_html(self, report: RunReport | ComparisonReport | Mapping[str, Any]) -> str:
        """Render a ``RunReport``, ``ComparisonReport``, or validated dict to standalone HTML."""
        payload = normalize_report_payload(report)
        vm = build_report_view_model(payload)
        ov = vm["overview"]
        kind_label = "新旧版本对照报告" if vm["report_kind"] == "comparison" else "单版本验证报告"
        title = f"LabDojo Validate · {ov['suite_id']} · {ov['verdict']}"
        created = ov["created_utc"] or "未记录时间"
        commit_short = _short_digest(ov["source_commit"], 10)
        safe_json = _safe_json_for_script(vm)

        sections = (
            _render_overview_section(vm)
            + _render_scenarios_section(vm)
            + _render_fault_coverage_section(vm)
            + _render_comparison_section(vm)
            + _render_divergence_section(vm)
            + _render_timeline_section(vm)
            + _render_violations_section(vm)
            + _render_reproducibility_section(vm)
            + _render_boundaries_section(vm)
        )

        return (
            "<!doctype html>\n"
            '<html lang="zh-CN">\n'
            "<head>\n"
            '  <meta charset="utf-8">\n'
            '  <link rel="icon" href="data:,">\n'
            '  <meta name="viewport" content="width=device-width,initial-scale=1">\n'
            f"  <title>{_esc(title)}</title>\n"
            f"  <style>{_CSS}</style>\n"
            "</head>\n"
            "<body>\n"
            "<main>\n"
            '  <header class="site-header">\n'
            '    <div class="mark">Lab<strong>Dojo</strong><em>Validate</em></div>\n'
            f'    <div class="header-meta"><span>{_esc(kind_label)}</span><span>/</span>'
            f'<span>套件 <code>{_esc(ov["suite_id"])}</code></span><span>·</span>'
            f'<span>传输 <code>{_esc(ov["transport"])}</code></span></div>\n'
            "  </header>\n"
            '  <nav class="jump-nav" aria-label="报告模块导航">\n'
            '    <a href="#section-overview">01 测试总览</a>\n'
            '    <a href="#section-scenarios">02 场景通过率</a>\n'
            '    <a href="#section-faults">03 故障覆盖</a>\n'
            '    <a href="#section-comparison">04 版本对比</a>\n'
            '    <a href="#section-divergence">05 行为分歧</a>\n'
            '    <a href="#section-timeline">06 事件时间轴</a>\n'
            '    <a href="#section-violations">07 违规原因</a>\n'
            '    <a href="#section-reproducibility">08 复现信息</a>\n'
            '    <a href="#section-boundaries">09 验证边界</a>\n'
            "  </nav>\n"
            f"{sections}\n"
            '  <footer class="site-footer">\n'
            f'    <span>LabDojo Validate 离线报告 · schema {_esc(vm["schema_version"])} · 共 {ov["total_cases"]} 个场景 · {ov["total_events"]} 条事件</span>\n'
            f'    <span class="footer-id">SIM {_esc(ov["sim_evaluation_version"])} / {_esc(commit_short)} / {_esc(created)}</span>\n'
            "  </footer>\n"
            "</main>\n"
            f'<script id="validate-report-data" type="application/json">{safe_json}</script>\n'
            f"<script>{_SCRIPT}</script>\n"
            "</body>\n"
            "</html>\n"
        )

    def write_report_html(
        self,
        report: RunReport | ComparisonReport | Mapping[str, Any],
        path: Path | str,
    ) -> Path:
        """Render and write a standalone offline HTML report to disk."""
        out_path = Path(path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        html_doc = self.render_report_html(report)
        out_path.write_text(html_doc, encoding="utf-8")
        return out_path


_DEFAULT_RENDERER = HtmlReportRenderer()


def render_report_html(report: RunReport | ComparisonReport | Mapping[str, Any]) -> str:
    """Top-level convenience wrapper rendering a Validate report to standalone HTML."""
    return _DEFAULT_RENDERER.render_report_html(report)


def write_report_html(
    report: RunReport | ComparisonReport | Mapping[str, Any],
    path: Path | str,
) -> Path:
    """Top-level convenience wrapper writing a Validate HTML report to disk."""
    return _DEFAULT_RENDERER.write_report_html(report, path)


__all__ = [
    "HtmlReportRenderer",
    "render_report_html",
    "write_report_html",
]
