"""Render offline project history and paired trial reports from numeric evidence."""

import os
import tempfile
from html import escape
from pathlib import Path

from common import DEEPSEEK

GROUPS = {"S": "小型修改", "M": "独立模块", "L": "批量重构与测试"}
NAMES = {
    "S1": "日志字节截断",
    "S2": "倒计时格式化",
    "S3": "独占创建文件",
    "M1": "构建日志分类",
    "M2": "天气预警筛选",
    "M3": "固件产物清单",
    "L1": "统一日志解析",
    "L2": "统一时间格式化",
    "L3": "统一配置校验",
}
LABELS = {
    "candidate": "可考虑外派",
    "local": "保留本地执行",
    "quality_failed": "验收未通过",
    "insufficient": "证据不足",
}


def num(value):
    return "—" if value is None else f"{value:,}"


def pct(value):
    return "—" if value is None else f"{value:+.1f}%"


def change(a, b):
    return (b - a) * 100 / a if a else None


def table(labels, rows):
    head = "".join(f"<th>{escape(s)}</th>" for s in labels)
    body = "".join(
        "<tr>" + "".join("<td>" + escape(str(cell)) + "</td>" for cell in row) + "</tr>"
        for row in rows
    )
    return (
        '<div class="scroll"><table><thead><tr>'
        + head
        + "</tr></thead><tbody>"
        + body
        + "</tbody></table></div>"
    )


def view(data):
    parts = []
    totals = data["totals"]
    rows = []
    for label, field in (
        ("输出 Token", "output_tokens"),
        ("非缓存输入 Token", "uncached_input"),
        ("缓存输入 Token", "cached_input_tokens"),
        ("总输入 Token", "input_tokens"),
    ):
        a, b = (totals[k]["codex"].get(field) for k in "AB")
        valid = all(totals[k]["missing"] == 0 and totals[k]["executions"] == 9 for k in "AB")
        rows.append([label, num(a), num(b), pct(change(a, b)) if valid else "—"])
    for label, field in (
        ("验收通过", "accepted"),
        ("用量缺失", "missing"),
        ("耗时（秒）", "duration_ms"),
    ):
        a, b = (totals[k][field] for k in "AB")
        rows.append(
            [
                label,
                *(
                    [f"{a / 1000:.1f}", f"{b / 1000:.1f}"]
                    if field == "duration_ms"
                    else [num(a), num(b)]
                ),
                "—",
            ]
        )
    parts.append(table(["Codex 用量", "A 独立执行", "B 协作执行", "B 相对 A 的变化"], rows))
    cards = []
    positive = data.get("policy") == "positive-output"
    for key, name in GROUPS.items():
        group = data["groups"][key]
        saving = group.get("output_saving_pct", {}).get("median")
        extra = group.get("extra_uncached_input_pct", {}).get("median")
        style = "good" if group["decision"] == "candidate" else ""
        more = ""
        if "total_output_saving_pct" in group:
            more = f"<br>合计输出节省 {pct(group['total_output_saving_pct'])}"
        if positive and group.get("strict_pass") is not None:
            more += "<br>原标准" + ("通过" if group["strict_pass"] else "未通过")
            if group.get("input_warning"):
                more += "<br><b>非缓存输入增幅超过 15%</b>"
            if group.get("total_output_saving_pct", 1) <= 0 and group["decision"] == "candidate":
                more += "<br><b>该类合计输出未降低</b>"
        cards.append(
            f'<article class="{style}"><h3>{name}</h3>'
            f"<strong>{LABELS[group['decision']]}</strong>"
            f"<p>有效配对 {group['valid_pairs']} / 3</p>"
            f"<p>输出节省中位数 {pct(saving)}<br>非缓存输入变化中位数 {pct(extra)}{more}</p></article>"
        )
    parts.append('<h2>分类判定</h2><div class="cards">' + "".join(cards) + "</div>")
    rule = "输出节省中位数须大于零。原标准要求" if positive else "判定要求"
    parts.append(
        f"<p>每类三组都需通过验收且无越界修改。{rule}输出节省中位数至少为 20%，非缓存输入增幅中位数不超过 15%。"
        "下表的输出节省为正时，协作组使用更少的输出 Token。</p>"
    )
    pairs = []
    for key in sorted(data["pairs"], key=lambda k: ("SML".index(k[0]), k[1:])):
        record = data["pairs"][key]
        pairs.append(
            [
                key + " " + NAMES[key],
                pct(record["output_saving_pct"]),
                pct(record["extra_uncached_input_pct"]),
                "有效" if record["valid"] else "未纳入",
            ]
        )
    parts.append(table(["样例", "输出节省", "非缓存输入变化", "配对"], pairs))
    return "".join(parts)


def comparison_view(comparison):
    rows = []
    for arm, name in (("A", "独立执行"), ("B", "协作执行")):
        before, after = (comparison[period][arm] for period in ("prior", "current"))
        for key, label in (
            ("output_tokens", "输出"),
            ("uncached_input", "非缓存输入"),
            ("cached_input_tokens", "缓存输入"),
        ):
            a, b = before["codex"][key], after["codex"][key]
            rows.append([name, label, num(a), num(b), pct(change(a, b))])
        a, b = before["duration_ms"], after["duration_ms"]
        rows.append([name, "耗时（秒）", f"{a / 1000:.1f}", f"{b / 1000:.1f}", pct(change(a, b))])
    return (
        "<h2>与上轮相同样例的比较</h2>"
        "<p>这里按相同执行方式跨轮比较，负数表示消耗下降。两轮的样例、顺序、Codex CLI、模型与推理强度一致。"
        f"仅比较已完成轮次，排除上轮 {comparison['prior_interruptions']} 次、本轮 {comparison['current_interruptions']} 次交接中断。"
        "两次执行存在自然波动。</p>"
        + table(["执行方式", "指标", "上轮", "本轮", "变化"], rows)
        + "<p>上轮编号 "
        + escape(comparison["id"])
        + "</p>"
    )


def page_start(title):
    return (
        """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>"""
        + escape(title)
        + """</title>
<style>
*{box-sizing:border-box}body{font:16px/1.6 system-ui,"Microsoft YaHei",sans-serif;color:#172d38;
background:#f4f7f8;margin:0;font-variant-numeric:tabular-nums}main{max-width:1060px;margin:auto;padding:36px 20px}
header,article,.scroll,details{background:white;border:1px solid #d6e1e5;border-radius:12px}
header{padding:24px 28px;border-top:5px solid #007767}h1{font-size:clamp(23px,4vw,34px);margin:4px 0 12px}
h2{font-size:21px;margin:30px 0 12px}h3{font-size:16px;margin:0 0 8px}p{color:#405969;margin:10px 0;overflow-wrap:anywhere}
small{font-weight:600;color:#006e67;letter-spacing:.08em}.cards{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(min(220px,100%),1fr))}
article{padding:18px 20px}strong{font-size:21px;color:#875313}.good strong{color:#006e5d}
.scroll{overflow-x:auto;margin:18px 0}table{border-collapse:collapse;width:100%;white-space:nowrap}
th,td{padding:10px 15px;border-bottom:1px solid #e7eef0;text-align:right;font-size:14px}
th{background:#ebf1f4}td:first-child,th:first-child{text-align:left}tr:last-child td{border-bottom:0}
details{padding:15px 20px;margin:16px 0}summary{cursor:pointer;font-weight:650}
footer{margin-top:26px;overflow-wrap:anywhere;font-size:13px;color:#526573}
@media print{main{padding:0}.scroll{overflow:visible}td,th{padding:5px}article,table{break-inside:avoid}}
</style><main><header><small>CODEBUDDY DELEGATION</small><h1>"""
        + escape(title)
        + "</h1>"
    )


def render(data):
    values = data["codebuddy"]
    manifest = data["manifest"]
    label = "DeepSeek" if manifest["codebuddy"] == DEEPSEEK else "Kimi"
    count = len(data.get("interruptions", []))
    html = [page_start(f"Codex 与 {label} 配对试验")]
    html.append(
        f"<p>已完成 {data['completed']} / 18 次任务执行。另记录 {count} 次交接中断，已计入主结果。"
        "A 组由 Codex 独立实现，B 组包含调度、审查、修补和验收。</p></header>"
    )
    html.append(view(data))
    if data.get("comparison"):
        html.append(comparison_view(data["comparison"]))
    html.append("<h2>CodeBuddy 单独计量</h2>")
    html.append(
        table(
            [
                "CLI 调用",
                "模型请求",
                "输入",
                "缓存读取",
                "非缓存输入",
                "输出",
                "外派返工",
                "Codex 代修",
            ],
            [
                [
                    num(values.get(k))
                    for k in (
                        "attempts",
                        "model_requests",
                        "input_tokens",
                        "cache_read_input_tokens",
                        "uncached_input",
                        "output_tokens",
                        "retries",
                        "codex_fixes",
                    )
                ]
            ],
        )
    )
    replay = data.get("recheck", {})
    if replay:

        def summary(value):
            return (
                "未测"
                if not value
                else ("通过" if value["hidden"] and value["public"] else "未通过")
            )

        count = sum(1 for item in replay.values() if summary(item.get("first_proposal")) == "通过")
        checked = sum("first_proposal" in item for item in replay.values())
        html.append(
            f"<p>{label} 原始补丁通过 {count} / {checked} 组复测。Codex 代修数表示应用后文件发生变化，不能推断初稿未通过。</p>"
        )
        rows = []
        for item in data["records"]:
            if item["arm"] == "B":
                key = item["case"]
                b = replay.get(key + "B", {})
                repaired = item.get("codebuddy", {}).get("tasks", {}).get("codex_fixes", 0)
                rows.append(
                    [
                        key + " " + NAMES[key],
                        summary(b.get("first_proposal")),
                        "有" if repaired else "无",
                        summary(b.get("delivery")),
                        summary(replay.get(key + "A", {}).get("delivery")),
                    ]
                )
        html.append(
            "<details><summary>初稿与最终交付复测</summary>"
            + table(["样例", f"{label} 初稿", "Codex 后续修改", "B 组交付", "A 组交付"], rows)
            + "</details>"
        )
    if data.get("completed_turns_only"):
        html.append(
            "<details><summary>排除交接中断的诊断视图</summary>"
            + view(data["completed_turns_only"])
            + "</details>"
        )
    rows = []
    for item in data["records"] + data.get("interruptions", []):
        tokens = item.get("codex") or {}
        status = "未通过" if item["issues"] or item.get("outside") else "通过"
        if status == "通过" and not all(
            (item.get("checks") or {}).get(k) is True for k in ("public", "hidden")
        ):
            status = "验收未确认"
        if item in data.get("interruptions", []):
            status = "交接中断"
        rows.append(
            [
                item["case"] + item["arm"],
                num(tokens.get("output_tokens")),
                num(tokens.get("uncached_input")),
                num(tokens.get("cached_input_tokens")),
                num((item.get("operations") or {}).get("command_execution")),
                num(item.get("review_bytes")) if item["arm"] == "B" else "—",
                f"{item['duration_ms'] / 1000:.1f}",
                status,
            ]
        )
    html.append(
        "<details><summary>逐轮原始计数</summary>"
        + table(
            ["执行", "输出", "非缓存输入", "缓存输入", "命令数", "审查字节", "耗时（秒）", "状态"],
            rows,
        )
        + "</details>"
    )
    html.append(
        "<p>每类仅三组独立样例。结果受缓存、模型和任务复杂度影响。套餐额度及费用没有可靠读数，不能据此换算。预检、升级开发和报告生成用量未计入试验。</p>"
    )
    html.append(
        "<footer>"
        + escape(
            " · ".join(
                [
                    manifest["model"],
                    manifest["effort"],
                    manifest["codebuddy"],
                    manifest["cli"],
                    data["id"],
                ]
            )
        )
        + "</footer></main></html>"
    )
    return "".join(html)


def rate(value):
    return "—" if value is None else f"{100 * value:.1f}%"


def seconds(value):
    return "—" if value is None else f"{value / 1000:,.2f}"


def price(value):
    return num(round(value, 4) if value is not None else None)


def historical_tables(data):
    tasks = data["tasks"]
    usage = data["usage"]
    yield (
        "执行效率",
        ["任务", "完整链", "CLI 执行", "模型请求", "累计秒", "活跃秒", "峰值并发"],
        [
            [
                tasks["count"],
                tasks["complete_chains"],
                data["attempts"],
                num(data["model_requests"]),
                seconds(data["duration_ms"]),
                seconds(data["active_ms"]),
                data["peak_parallel"],
            ]
        ],
    )
    yield (
        "CodeBuddy 用量",
        ["输入", "缓存读取", "非缓存输入", "输出", "推理", "其他输出", "推理占比"],
        [
            [
                num(usage.get("input_tokens")),
                num(usage.get("cache_read_input_tokens")),
                num(data["uncached_input"]),
                num(usage.get("output_tokens")),
                num(data["reasoning_tokens"]),
                num(data["other_output_tokens"]),
                rate(data["reasoning_share"]),
            ]
        ],
    )
    yield (
        "用量覆盖",
        ["用量缺失", "请求汇总差异", "推理明细样本", "预算样本", "超限执行", "预算中止", "轮次耗尽"],
        [
            [
                data["usage_missing"],
                data["usage_quality"].get("mismatch", 0),
                data["reasoning_samples"],
                data["budget_samples"],
                num(data["budget_exceeded"]),
                data["budget_stops"],
                data["turn_limit_hits"],
            ]
        ],
    )
    if data["budget_stops"]:
        observed = data["stopped_request_usage"] or {}
        yield (
            "预算中止前的请求计数（单列，未计入最终用量）",
            ["样本", "已观测输入", "已观测输出"],
            [[data["stopped_request_samples"], num(observed.get("input_tokens")),
              num(observed.get("output_tokens"))]],
        )
    yield (
        "交付质量",
        [
            "首次功能通过",
            "功能样本",
            "已判定",
            "首次无修改",
            "返修",
            "本地修正",
            "最终验证",
            "原因覆盖",
        ],
        [
            [
                rate(tasks["functional_rate"]),
                tasks["functional_samples"],
                tasks["decided"],
                rate(tasks["first_pass_rate"]),
                rate(tasks["rework_rate"]),
                rate(tasks["codex_fix_rate"]),
                rate(tasks["final_pass_rate"]),
                rate(tasks["reason_coverage"]),
            ]
        ],
    )
    yield (
        "交付分级",
        ["A 直接通过", "B 少量修正", "C 返修", "D 大幅改写", "F 未通过", "证据不足"],
        [[tasks["grades"].get(g, 0) for g in ("A", "B", "C", "D", "F", "unknown")]],
    )
    if tasks["budget_groups"]:
        names = {"exceeded": "超限", "within": "未超限", "unknown": "用量不完整"}
        yield (
            "预算与采用情况",
            ["预算", "已判定", "采用", "计价样本", "Credits"],
            [[names[k], g["count"], g["passed"], g["priced"], price(g["credits"])]
             for k, g in tasks["budget_groups"].items()],
        )
    if data.get("exploration", {}).get("samples"):
        costs = data["exploration"]
        yield (
            "编辑前探索",
            ["执行样本", "首次编辑轮次中位数", "轮次样本", "无编辑", "编辑前 Credits", "额度样本", "编辑前占比"],
            [[costs["samples"], num(costs["first_edit_turn_median"]), costs["first_edit_samples"],
              costs["no_edit"], num(costs["pre_edit_credits"]), costs["paired_credit_samples"],
              rate(costs["pre_edit_credit_share"])]],
        )
        if costs["peak_request_samples"]:
            yield (
                "单次请求与首次编辑",
                ["有明细的执行", "最大单次输出", "大请求执行数", "超限后仍编辑的执行数",
                 "首次编辑输出中位数", "首次编辑 Credits", "计价样本"],
                [[costs["peak_request_samples"], num(costs["peak_request_output"]),
                  costs["signals"].get("large_request_output", 0),
                  costs["signals"].get("editing_requests_after_limit", 0),
                  num(costs["first_edit_request_output_median"]), price(costs["first_edit_request_credits"]),
                  costs["first_edit_request_credit_samples"]]],
            )
        if costs["unconfirmed_credit_samples"]:
            yield ("未确认费用（单列）", ["已观测执行数", "请求明细 Credits"],
                   [[costs["unconfirmed_credit_samples"], price(costs["unconfirmed_credits"])]])
        per_chain = tasks["credits_per_accepted_chain"]
        cost = tasks["cost"]
        if cost["repair_samples"]:
            yield ("本地修正与末次提案的行差异", ["已采纳修正样本", "增加行", "删除行"],
                   [[cost["repair_samples"], cost["repair_additions"], cost["repair_deletions"]]])
        if costs["read_errors"]:
            yield (
                "读取失败分类",
                ["读取失败总数", "已确认新文件探测", "无法补分类的历史记录"],
                [[costs["read_errors"], costs["new_file_probes"], costs["unclassified_read_errors"]]],
            )
        if cost["retried_chains"]:
            yield (
                "返工追加成本",
                ["返工任务", "已计价返工任务", "返工 Credits", "检查触发的重试次数"],
                [[cost["retried_chains"], cost["priced_retries"], price(cost["retry_credits"]),
                  tasks["checks"]["automatic_retries"]]],
            )
        yield (
            "已判定任务成本",
            ["Credits", "未通过 Credits", "未通过占比", "每百行保留新增 Credits", "保留样本"],
            [[price(cost["credits"]), price(cost["failed_credits"]), rate(cost["failed_credit_share"]),
              price(cost["credits_per_100_retained_lines"]), cost["retained_line_samples"]]],
        )
        yield (
            "任务成本",
            ["每条通过链 Credits", "已计价任务链", "未计价任务链", "说明长于保留内容", "可比较样本"],
            [[num(round(per_chain, 4) if per_chain is not None else None), tasks["priced_chains"], cost["unpriced_chains"],
              tasks["brief_exceeds_retained"], tasks["brief_comparison_samples"]]],
        )
    if tasks["reasons"]:
        yield (
            "修正原因",
            ["原因", "审核事件", "涉及任务"],
            [
                [key, value, tasks["reason_tasks"][key]]
                for key, value in sorted(tasks["reasons"].items())
            ],
        )
    rows = []
    for point, name in (("initial", "首次提案"), ("latest", "最后提案")):
        sample = tasks["retention"][point]
        rows.append(
            [
                name,
                f"{sample['samples']}/{sample['eligible']}",
                rate(sample["file_rate"]),
                rate(sample["addition_rate"]),
                rate(sample["deletion_rate"]),
                num(sample.get("local_additions")),
                num(sample.get("local_deletions")),
            ]
        )
    yield (
        "验证时的代码保留率",
        ["对比基准", "样本", "完整文件", "新增行", "删除行", "后续新增行", "后续删除行"],
        rows,
    )
    checks = tasks["checks"]
    deferred = checks["deferred"]
    if checks["native"]:
        yield "本地动态库检查", ["末次检查结果", "任务数"], sorted(checks["native"].items())
    targets = checks["targets"]
    if targets["samples"]:
        yield ("目标用例执行情况", ["有计数的任务", "目标用例通过", "目标用例跳过"],
               [[targets["samples"], targets["passed"], targets["skipped"]]])
    if missing := checks["deferred_without_record"]:
        yield ("末次暂缓且无补检记录", ["集成验证通过", "拒绝", "验证失败", "未完成"],
               [[missing.get(k, 0) for k in ("integrated", "rejected", "verification_failed", "open")]])
    tests = checks["test_tasks"]
    if tests["count"]:
        yield (
            "测试任务的末次离线检查",
            ["测试任务", "内置测试运行通过", "部分跳过", "仅语法通过", "自定义命令通过", "内置测试运行通过占比"],
            [[tests["count"], tests["runtime_passed"],
              *[tests["levels"].get(k, 0) for k in ("partial", "syntax", "command")], rate(tests["rate"])]],
        )
    observations = checks["observations"]
    if observations["count"]:
        yield (
            "全部已记录补检（含同一提案的多次检查）",
            ["次数", "累计秒", "通过", "失败", "依赖或环境不可用", "超时"],
            [[observations["count"], seconds(observations["duration_ms"]),
              *[observations["statuses"].get(k, 0) for k in ("passed", "failed", "unavailable", "timeout")]]],
        )
        if observations["causes"]:
            yield "补检诊断", ["原因", "次数"], sorted(observations["causes"].items())
    yield (
        "检查覆盖与补检",
        ["实际执行率", "含补检覆盖率", "暂缓次数", "已补检", "补检通过", "补检完成率"],
        [[rate(checks["execution_rate"]), rate(checks["coverage_rate"]), deferred["requested"],
          deferred["completed"], deferred["passed"], rate(deferred["completion_rate"])]],
    )
    if checks["statuses"]:
        yield (
            "隔离检查执行结果",
            ["通过", "失败", "依赖或环境不可用", "超时", "跳过"],
            [[checks["statuses"].get(k, 0) for k in ("passed", "failed", "unavailable", "timeout", "skipped")]],
        )
    if checks["causes"]:
        yield "隔离检查诊断", ["原因", "次数"], sorted(checks["causes"].items())
    yield (
        "隔离测试",
        ["启用任务", "启用率", "首次样本", "首次通过率", "返修样本", "末次返修通过率"],
        [
            [
                checks["enabled"],
                rate(checks["rate"]),
                checks["first"]["samples"],
                rate(checks["first"]["rate"]),
                checks["retry"]["samples"],
                rate(checks["retry"]["rate"]),
            ]
        ],
    )
    if "codex" in data:
        codex = data["codex"]
        review = codex["review_responses"]
        usage = review["usage"] or {}
        yield (
            "Codex 发起应用或审核的响应（已计入完整轮次）",
            ["事件", "匹配事件", "去重响应", "非缓存输入", "输出"],
            [[review["events"], review["matched_events"], review["responses"],
              num(usage.get("uncached_input")), num(usage.get("output_tokens"))]],
        )
        rows = []
        for name, count, field in (
            ("完整轮次", "matched_turns", "completed_usage"),
            ("中断前已观测", "partial_turns", "partial_usage"),
        ):
            usage = codex[field] or {}
            rows.append(
                [
                    name,
                    codex[count],
                    num(usage.get("input_tokens")),
                    num(usage.get("uncached_input")),
                    num(usage.get("output_tokens")),
                ]
            )
        yield (
            f"Codex 关联轮次 · 覆盖 {rate(codex['coverage'])} · 未匹配事件 {codex['missing_events']}",
            ["口径", "去重轮次", "输入", "非缓存输入", "输出"],
            rows,
        )
    for key, title in (("groups", "分组"), ("weeks", "每周趋势（北京时间）")):
        groups = data.get(key)
        if not groups:
            continue
        columns = list(groups[0]["by"])
        rows = []
        for group in groups:
            summary = group["tasks"]
            rows.append(
                [
                    *group["by"].values(),
                    group["attempts"],
                    num(group["usage"].get("input_tokens")),
                    num(group["usage"].get("output_tokens")),
                    summary["complete_chains"],
                    rate(summary["final_pass_rate"]),
                    seconds(summary["median_duration_ms"]),
                    num(summary["median_input"]),
                    num(summary["median_output"]),
                ]
            )
        labels = {
            "model": "模型", "kind": "类型", "project": "项目", "week": "周一日期",
            "strategy": "策略", "prompt": "提示词版本", "check": "检查方式", "evidence": "末次检查结果",
        }
        headers = [labels[k] for k in columns]
        yield (
            title,
            headers
            + [
                "执行",
                "输入",
                "输出",
                "完整链",
                "最终通过",
                "任务秒中位数",
                "输入中位数",
                "输出中位数",
            ],
            rows,
        )
        if key == "groups":
            yield (
                "分组修正与检查",
                headers + ["首次通过率", "本地修正率", "仅风格", "功能或测试", "其他", "含补检覆盖率"],
                [[*g["by"].values(), rate(g["tasks"]["first_pass_rate"]),
                  rate(g["tasks"]["codex_fix_rate"]), g["tasks"]["fix_types"]["style_only"],
                  g["tasks"]["fix_types"]["functional"], g["tasks"]["fix_types"]["other"],
                  rate(g["tasks"]["checks"]["coverage_rate"])] for g in groups],
            )
            yield (
                "分组成本与保留率",
                headers + ["计价样本", "每个通过任务 Credits", "未通过占比", "保留新增", "每百行保留新增 Credits"],
                [[*g["by"].values(), g["tasks"]["priced_chains"],
                  price(g["tasks"]["credits_per_accepted_chain"]),
                  rate(g["tasks"]["cost"]["failed_credit_share"]),
                  rate(g["tasks"]["retention"]["latest"]["addition_rate"]),
                  price(g["tasks"]["cost"]["credits_per_100_retained_lines"])] for g in groups],
            )
            reasons = []
            for group in groups:
                summary = group["tasks"]
                for reason, count in sorted(summary["reasons"].items()):
                    reasons.append(
                        [*group["by"].values(), reason, count, summary["reason_tasks"][reason]]
                    )
            if reasons:
                yield "分组修正原因", headers + ["原因", "审核事件", "涉及任务"], reasons
    if tasks.get("details"):
        if "codex" in data:
            yield (
                "任务链应用与审核响应（共享响应只计入总量）",
                ["任务", "本地修正", "匹配事件", "共享响应", "独占未缓存输入", "独占输出"],
                [[d["task"], "是" if d["codex_fix"] else "否", r["matched_events"], r["shared"],
                  num((r["exclusive_usage"] or {}).get("uncached_input")),
                  num((r["exclusive_usage"] or {}).get("output_tokens"))]
                 for d in tasks["details"] for r in [d["review_responses"]]],
            )
        yield (
            "任务明细",
            ["任务", "模型", "类型", "执行", "累计秒", "审核", "验证", "等级", "Credits", "修正原因"],
            [
                [
                    d["task"],
                    d["model"],
                    d["kind"],
                    d["attempts"],
                    seconds(d["duration_ms"]),
                    d["review"],
                    d["verification"],
                    d["grade"] or "—",
                    price(d["credits"]),
                    ", ".join(d["reasons"]) or "—",
                ]
                for d in tasks["details"]
            ],
        )


def markdown_row(values):
    cells = []
    for value in values:
        cell = escape(str(value)).replace("\n", " ").replace("\r", " ")
        for char in ("\\", "|", "[", "]", "*", "_"):
            cell = cell.replace(char, "\\" + char)
        cells.append(cell)
    return "| " + " | ".join(cells) + " |"


def history_view(data, format_name):
    title = "CodeBuddy 项目协作报告"
    labels = [
        data["project"],
        data["model"],
        data["kind"],
        data.get("strategy"),
        data["thread"],
        f"近 {data['days']} 天" if data["days"] else "全部时间",
    ]
    filters = " · ".join(label for label in labels if label and label != "all")
    note = (
        "活跃秒按所有执行区间的并集计算。模型用量按执行计，跨模型任务归入 mixed。"
        "任务指标按首轮所在周统计。推理占比只覆盖有明细的输出。破折号表示证据不足。"
    )
    if "codex" in data:
        note += ("Codex 按关联轮次去重，含同期其他工作。应用或审核响应可包含同次调用的其他操作，"
                 "也可能遗漏单独进行的修正。节省比例需同题对照。")
    html = format_name == "html"
    if html:
        parts = [page_start(title), "<p>" + escape(filters) + "</p></header>"]
    else:
        parts = ["# " + title, "", escape(filters), ""]
    for heading, columns, rows in historical_tables(data):
        if html:
            parts.extend(["<h2>" + escape(heading) + "</h2>", table(columns, rows)])
        else:
            parts.extend(
                ["## " + heading, "", markdown_row(columns), markdown_row(["---"] * len(columns))]
            )
            parts.extend(markdown_row(row) for row in rows)
            parts.append("")
    parts.append("<footer>" + escape(note) + "</footer></main></html>" if html else note)
    return "\n".join(parts) + "\n"


def write_html(path, data):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf8") as f:
            f.write(render(data))
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
