"""报告版次与分发回执共用的领域辅助函数。

这里不依赖 FastAPI，便于报告生成器和报告分发两个服务复用同一套版次、
结论批次和回执口径。所有数据仍保存在全局内存仓库中。
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
from datetime import datetime, timezone
from typing import Any

from app.store import store

CONFIRMED_TEST_STATUSES = {"已检验", "已确认", "检验通过", "confirmed", "passed"}
CONFIRMED_ATTR_STATUSES = {"已归因", "已确认", "归因通过", "confirmed", "attributed"}
INVALID_CONCLUSION_STATUSES = {"已更正", "已撤回", "已失效", "已作废", "superseded", "revoked"}
BATCH_KEYS = (
    "结论确认批次",
    "同批确认批次",
    "确认批次",
    "结论批次",
    "评审批次",
    "评审编号",
    "review_batch",
    "confirmation_batch",
    "batch_id",
)
VERSION_SELECTOR_KEYS = (
    "实际报告版次",
    "实际版次",
    "领用版次",
    "claimed_version",
    "actual_version",
    "报告版次编码",
    "版次编码",
    "报告版次",
    "report_version",
    "version_id",
    "version",
)
CLAIMED_VERSION_KEYS = (
    "实际报告版次",
    "实际版次",
    "领用版次",
    "claimed_version",
    "actual_version",
    "report_version",
    "version_id",
    "version",
)

# 串行化“新版持久化”和“派送领取”的交叉时刻；RLock 允许同一请求内嵌套调用。
STATE_LOCK = threading.RLock()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def next_id(module: str) -> int:
    rows = store.rows(module)
    return max((int(row.get("id", 0) or 0) for row in rows), default=0) + 1


def deep_copy(value: Any) -> Any:
    return copy.deepcopy(value)


def stable_digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def first_value(row: dict[str, Any], keys: tuple[str, ...] | list[str], default: Any = "") -> Any:
    for key in keys:
        value = row.get(key)
        if value not in (None, ""):
            return value
    return default


def parse_version_no(value: Any) -> int:
    """从 2、v2、第2版、R-v2 等形式中解析版次号。

    报告编码自身可能含数字（REPO-0001），因此不能直接取第一段数字。
    """
    if value is None:
        return 0
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return 0
    if text.isdigit():
        return int(text)
    patterns = (
        r"[vV]\s*(\d+)",
        r"第\s*(\d+)\s*版",
        r"version[_\s-]*?(\d+)",
        r"#(\d+)\b",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return int(match.group(1))
    return 0


def version_identity(report: dict[str, Any], version_no: int) -> dict[str, Any]:
    code = str(report.get("报告编码") or report.get("report_code") or "R")
    label = f"v{version_no}"
    full = f"{code}-{label}"
    return {
        "版次号": version_no,
        "版本号": version_no,
        "version_no": version_no,
        "edition_no": version_no,
        "版次": label,
        "报告版次": full,
        "版次编码": full,
        "报告版次编码": full,
        "version": version_no,
        "report_version": full,
        "version_id": full,
    }


def version_matches(version: dict[str, Any], selector: Any) -> bool:
    if selector in (None, ""):
        return False
    selected_no = parse_version_no(selector)
    aliases = {
        str(version.get(key))
        for key in (
            "报告版次",
            "版次编码",
            "报告版次编码",
            "版次",
            "version",
            "report_version",
            "version_id",
            "id",
        )
        if version.get(key) not in (None, "")
    }
    text = str(selector)
    if text in aliases:
        return True
    return bool(selected_no and int(version.get("版次号", 0) or 0) == selected_no)


def find_report(*, code: Any = None, report_id: Any = None) -> dict[str, Any] | None:
    if report_id not in (None, ""):
        report = store.find("report_gen", int(report_id)) if str(report_id).isdigit() else None
        if report is not None:
            return report
    if code not in (None, ""):
        return next(
            (row for row in store.rows("report_gen") if str(row.get("报告编码", "")) == str(code)),
            None,
        )
    return None


def conclusion_batch(row: dict[str, Any]) -> str:
    value = first_value(row, BATCH_KEYS, "")
    return str(value).strip()


def conclusion_is_active(row: dict[str, Any], valid_statuses: set[str]) -> bool:
    status = str(row.get("status") or row.get("确认状态") or row.get("结论状态") or "").strip()
    if status in INVALID_CONCLUSION_STATUSES:
        return False
    if row.get("是否有效") is False or str(row.get("是否有效", "")).strip() in {"否", "false", "0"}:
        return False
    if row.get("superseded_by") or row.get("被替代为") or row.get("更正为"):
        return False
    if status in valid_statuses:
        return True
    # 有些样例把业务状态和通用 status 分开保存。
    return any(str(row.get(key, "")).strip() in valid_statuses for key in ("检验状态", "归因状态", "确认状态"))


def _matching_batch(row: dict[str, Any], batch: str) -> bool:
    if not batch:
        return False
    if conclusion_batch(row) == batch:
        return True
    # 兼容结论行通过“关联批次/来源批次”指向统一确认批次的情况。
    for key in ("关联批次", "来源批次", "同批批次", "analysis_batch", "source_batch"):
        if str(row.get(key, "")).strip() == batch:
            return True
    return False


def freeze_conclusions(
    report: dict[str, Any], options: dict[str, Any] | None = None
) -> dict[str, Any]:
    """固化同实验、同确认批次且仍有效的检验与归因结论。"""
    options = options or {}
    exp_code = str(report.get("实验编码") or options.get("实验编码") or "")
    requested_batch = str(
        first_value(options, BATCH_KEYS, "")
        or report.get("指定结论确认批次")
        or report.get("requested_confirmation_batch")
        or ""
    ).strip()

    tests = [
        deep_copy(row)
        for row in store.rows("significance_test")
        if str(row.get("实验编码", "")) == exp_code
        and conclusion_is_active(row, CONFIRMED_TEST_STATUSES)
    ]
    attrs = [
        deep_copy(row)
        for row in store.rows("attr_analysis")
        if str(row.get("实验编码", "")) == exp_code
        and conclusion_is_active(row, CONFIRMED_ATTR_STATUSES)
    ]

    if requested_batch:
        tests = [row for row in tests if _matching_batch(row, requested_batch)]
        attrs = [row for row in attrs if _matching_batch(row, requested_batch)]
        batch = requested_batch
        batch_mode = "指定确认批次"
    else:
        test_batches = {conclusion_batch(row) for row in tests if conclusion_batch(row)}
        attr_batches = {conclusion_batch(row) for row in attrs if conclusion_batch(row)}
        common = test_batches & attr_batches
        candidate_batches = common or (test_batches | attr_batches)
        if candidate_batches:
            # 未显式指定时采用记录 ID/确认时间最新的批次，避免混入更正前结论。
            def batch_rank(batch_id: str) -> tuple[int, str]:
                related = [
                    row
                    for row in [*tests, *attrs]
                    if conclusion_batch(row) == batch_id or _matching_batch(row, batch_id)
                ]
                latest_id = max((int(row.get("id", 0) or 0) for row in related), default=0)
                latest_time = max((str(row.get("确认时间") or row.get("更新时间") or "") for row in related), default="")
                return latest_id, latest_time

            batch = sorted(candidate_batches, key=batch_rank)[-1]
            tests = [row for row in tests if _matching_batch(row, batch)]
            attrs = [row for row in attrs if _matching_batch(row, batch)]
            batch_mode = "最新同批确认批次"
        else:
            # 兼容没有结构化批次字段的历史数据：在生成瞬间固化当前确认集合。
            batch = f"CB-{exp_code or 'EXP'}-{stable_digest({'t': tests, 'a': attrs})[:10]}"
            batch_mode = "历史无批次号，按生成时确认集合固化"

    if not tests:
        return {
            "ok": False,
            "batch": batch,
            "batch_mode": batch_mode,
            "tests": [],
            "attrs": attrs,
            "message": f"实验 {exp_code} 找不到批次 {batch or '最新同批确认'} 下已确认的检验结论",
        }

    test_batches_used = [str(row.get("检验批次") or conclusion_batch(row) or row.get("id")) for row in tests]
    attr_batches_used = [str(row.get("归因批次") or conclusion_batch(row) or row.get("id")) for row in attrs]
    basis = {
        "结论确认批次": batch,
        "同批确认": "是",
        "批次采用方式": batch_mode,
        "检验批次": test_batches_used,
        "归因批次": attr_batches_used,
        "检验记录Ids": [row.get("id") for row in tests],
        "归因记录Ids": [row.get("id") for row in attrs],
        "采用依据": str(
            options.get("采用依据")
            or f"报告生成时仅固化实验 {exp_code} 在确认批次 {batch} 内的检验与归因结论；后续更正不会改写已生成版次。"
        ),
        "确认时间": now_iso(),
    }
    return {
        "ok": True,
        "batch": batch,
        "batch_mode": batch_mode,
        "tests": tests,
        "attrs": attrs,
        "basis": basis,
        "message": "已锁定同批确认的检验与归因结论",
    }


def build_report_content(report: dict[str, Any], frozen: dict[str, Any]) -> dict[str, Any]:
    tests = frozen.get("tests", [])
    attrs = frozen.get("attrs", [])
    return {
        "报告编码": report.get("报告编码", ""),
        "实验编码": report.get("实验编码", ""),
        "报告模板": report.get("报告模板", ""),
        "数据窗口": report.get("数据窗口", ""),
        "摘要": (
            f"实验 {report.get('实验编码', '')} 采用 {frozen.get('batch', '')} 同批确认结论："
            f"检验 {len(tests)} 条、归因 {len(attrs)} 条。"
        ),
        "检验结果": tests,
        "归因结果": attrs,
        "generated_at": now_iso(),
    }


def normalize_report_versions(report: dict[str, Any]) -> dict[str, Any]:
    """确保报告行上有不可变版次列表和当前版次指针。"""
    raw_versions = report.get("版次列表")
    if not isinstance(raw_versions, list):
        raw_versions = report.get("versions") if isinstance(report.get("versions"), list) else []
        report["版次列表"] = raw_versions
    # 必须原地规范化：reconcile 正在遍历这些对象，重建 list/dict 会让版次标记写到旧对象上。
    versions: list[dict[str, Any]] = raw_versions
    for index, version in enumerate(versions, start=1):
        if not isinstance(version, dict):
            continue
        version_no = int(version.get("版次号") or version.get("version") or parse_version_no(version.get("报告版次")) or index)
        identity = version_identity(report, version_no)
        for key, value in identity.items():
            version.setdefault(key, value)
        version.setdefault("版次状态", "已生成")
        version.setdefault("status", "已完成")
        version.setdefault("immutable", True)
        version.setdefault("检验结果", [])
        version.setdefault("归因结果", [])

    code = str(report.get("报告编码") or report.get("report_code") or "")
    completed = [v for v in versions if isinstance(v, dict) and str(v.get("版次状态") or v.get("status")) in {"已生成", "已完成"}]
    if not versions and (
        report.get("status") == "已完成"
        or report.get("生成状态") == "已完成"
        or report.get("当前版次号")
        or report.get("报告版次")
    ):
        version_no = parse_version_no(report.get("当前版次号")) or parse_version_no(report.get("报告版次")) or 1
        identity = version_identity(report, version_no)
        snapshot = {
            "报告编码": code,
            "实验编码": report.get("实验编码", ""),
            "报告模板": report.get("报告模板", ""),
            "数据窗口": report.get("数据窗口", ""),
            "摘要": report.get("摘要") or report.get("compose_summary") or "",
        }
        version = {
            **identity,
            "版次状态": "已生成",
            "status": "已完成",
            "生成时间": report.get("完成时间") or report.get("updated_at") or now_iso(),
            "内容": report.get("报告内容") or report.get("内容快照") or snapshot,
            "检验结果": report.get("检验结果", []) if isinstance(report.get("检验结果"), list) else [],
            "归因结果": report.get("归因结果", []) if isinstance(report.get("归因结果"), list) else [],
            "采用依据": report.get("采用依据") or "持久化记录缺少结构化版次，已按报告现有字段补建只读快照。",
            "版次指纹": report.get("版次指纹") or stable_digest(snapshot),
            "补建快照": True,
            "immutable": True,
        }
        versions.append(version)

    versions.sort(key=lambda item: int(item.get("版次号", 0) or 0))
    report["版次列表"] = versions
    report["versions"] = versions

    current_no = (
        parse_version_no(report.get("当前版次号"))
        or parse_version_no(report.get("current_version"))
        or parse_version_no(report.get("当前版次"))
    )
    if not current_no and completed:
        current_no = max(int(v.get("版次号", 0) or 0) for v in completed)
    if current_no:
        current = next((v for v in versions if int(v.get("版次号", 0) or 0) == current_no), None)
        if current is None and versions:
            current = versions[-1]
            current_no = int(current.get("版次号", 0) or 0)
        if current is not None:
            identity = version_identity(report, current_no)
            report.setdefault("报告编码", identity["报告版次"].rsplit("-v", 1)[0])
            report["当前版次号"] = current_no
            report["当前版次"] = identity["版次"]
            report["报告版次"] = identity["报告版次"]
            report["current_version"] = current_no
            report["latest_version"] = current_no
            report["report_version"] = identity["报告版次"]
    else:
        report["当前版次号"] = 0
    report.setdefault("补跑记录", [])
    report.setdefault("持久化核对", {})
    return report


def normalize_distribution_shape(row: dict[str, Any]) -> dict[str, Any]:
    """补齐分发记录的登记、领取、发送和回执结构，但不据此臆造送达结论。"""
    claimed_selector = first_value(row, CLAIMED_VERSION_KEYS, "")
    if claimed_selector and not row.get("实际报告版次"):
        row["实际报告版次"] = claimed_selector
    row.setdefault("领用状态", "未领取" if not claimed_selector else "已领取")
    raw_sends = row.get("发送记录")
    if not isinstance(raw_sends, list):
        raw_sends = row.get("send_records") if isinstance(row.get("send_records"), list) else []
    row["发送记录"] = raw_sends

    raw_receipts = row.get("回执记录")
    if not isinstance(raw_receipts, list):
        raw_receipts = row.get("receipts") if isinstance(row.get("receipts"), list) else []
    row["回执记录"] = raw_receipts

    raw_vouchers = row.get("签收凭证")
    if not isinstance(raw_vouchers, list):
        raw_vouchers = row.get("vouchers") if isinstance(row.get("vouchers"), list) else []
    # 兼容英文凭证列表：统一收入中文列表。
    for voucher in raw_vouchers:
        if isinstance(voucher, dict) and voucher not in row["签收凭证"]:
            row.setdefault("签收凭证", []).append(voucher)
    if not isinstance(row.get("签收凭证"), list):
        row["签收凭证"] = []

    # 兼容把渠道回执号直接放在分发记录顶层的旧/测试数据。
    top_receipt_no = first_value(row, ("回执编号", "渠道回执号", "receipt_id", "回执ID"), "")
    known_receipt_ids = {
        str(item.get(key, ""))
        for item in row["回执记录"]
        if isinstance(item, dict)
        for key in ("回执编号", "渠道回执号", "receipt_id")
    }
    if top_receipt_no and str(top_receipt_no) not in known_receipt_ids:
        delivered = str(row.get("status", "")) == "已送达"
        row["回执记录"].append(
            {
                "回执编号": row.get("回执编号") or row.get("receipt_id") or top_receipt_no,
                "渠道回执号": row.get("渠道回执号") or top_receipt_no,
                "渠道消息号": row.get("渠道消息号") or row.get("message_id") or "",
                "分发ID": row.get("id"),
                "报告编码": row.get("报告编码", ""),
                "报告ID": row.get("报告ID"),
                "报告版次": row.get("实际报告版次") or row.get("实际版次") or row.get("报告版次", ""),
                "版次号": row.get("版次号", ""),
                "版次指纹": row.get("版次指纹", ""),
                "接收方": row.get("接收方", ""),
                "分发渠道": row.get("分发渠道", ""),
                "回执状态": "已签收" if delivered else "在途",
                "发出时间": row.get("发送时间") or row.get("最近发送时间") or "",
                "签收时间": row.get("送达时间") or row.get("签收时间") or "",
            }
        )
    elif not row["回执记录"] and str(row.get("status", "")) in {"回执在途", "发送中", "in_flight", "pending_receipt"}:
        row["回执记录"].append(
            {
                "回执编号": f"RCPT-{row.get('id', '')}-INFLIGHT",
                "分发ID": row.get("id"),
                "报告编码": row.get("报告编码", ""),
                "报告版次": row.get("实际报告版次") or row.get("报告版次", ""),
                "版次号": row.get("版次号", ""),
                "版次指纹": row.get("版次指纹", ""),
                "接收方": row.get("接收方", ""),
                "分发渠道": row.get("分发渠道", ""),
                "回执状态": "在途",
            }
        )

    for receipt in row["回执记录"]:
        if not isinstance(receipt, dict):
            continue
        receipt.setdefault("回执编号", receipt.get("receipt_id") or receipt.get("id") or "")
        receipt.setdefault("回执状态", receipt.get("status") or "在途")
        status_text = str(receipt.get("回执状态", ""))
        if status_text.lower() in {"confirmed", "signed", "delivered"} or status_text in {"已签收", "已送达", "确认"}:
            receipt["回执状态"] = "已签收"

    # 英文 receipts 中可能直接放已确认回执；统一投影到“已签收凭证”。
    for receipt in row["回执记录"]:
        if not isinstance(receipt, dict) or receipt.get("回执状态") != "已签收":
            continue
        receipt_id = str(receipt.get("回执编号", ""))
        exists = any(
            isinstance(voucher, dict) and str(voucher.get("回执编号", "")) == receipt_id
            for voucher in row["签收凭证"]
        )
        if not exists:
            voucher = deep_copy(receipt)
            voucher.setdefault("凭证类型", "渠道签收凭证")
            voucher["immutable"] = True
            row["签收凭证"].append(voucher)

    # 旧数据只有“已送达”状态时也补建凭证；缺少签收时间/版次必须显式标注，
    # 但不能再把这笔历史已送达记录放进“待接力发送”。
    if str(row.get("status") or "") == "已送达" and not row["签收凭证"]:
        signed_at = row.get("送达时间") or row.get("签收时间") or "原始已送达记录未保存签收时间"
        voucher = {
            "回执编号": row.get("送达回执号") or row.get("渠道回执号") or f"LEGACY-{row.get('id', '')}",
            "分发ID": row.get("id"),
            "报告编码": row.get("报告编码", ""),
            "报告版次": row.get("实际报告版次") or row.get("报告版次") or "未记录实际版次",
            "版次号": row.get("版次号") or parse_version_no(row.get("报告版次")),
            "版次指纹": row.get("版次指纹", ""),
            "接收方": row.get("接收方", ""),
            "分发渠道": row.get("分发渠道", ""),
            "签收时间": signed_at,
            "凭证来源": "旧送达记录补建",
            "immutable": True,
        }
        row["签收凭证"].append(voucher)
        row["回执记录"].append({**voucher, "回执状态": "已签收"})

    if row["签收凭证"]:
        # 已投影出不可变签收凭证后，顶层状态必须与凭证一致。
        latest_voucher = row["签收凭证"][-1] if isinstance(row["签收凭证"][-1], dict) else {}
        row["status"] = "已送达"
        row["送达状态"] = "已签收"
        row["投递阶段"] = "已签收"
        row["pending"] = False
        row.setdefault("送达时间", latest_voucher.get("签收时间", ""))

    status = str(row.get("status") or "排队中")
    stage = str(row.get("投递阶段") or "")
    if not stage:
        if row["签收凭证"] or status == "已送达":
            stage = "已签收"
        elif status == "送达失败":
            stage = "送达失败"
        elif status == "发送中断":
            stage = "发送中断"
        elif status in {"发送中", "回执在途", "in_flight", "pending_receipt"}:
            stage = "回执在途"
        elif row.get("实际报告版次"):
            stage = "待接力"
        else:
            stage = "已登记"
    row["投递阶段"] = stage
    row.setdefault("待接力发送", [])
    return row


def find_version(report: dict[str, Any], selector: Any) -> dict[str, Any] | None:
    normalize_report_versions(report)
    if selector in (None, ""):
        current_no = int(report.get("当前版次号", 0) or 0)
        return next((v for v in report["版次列表"] if int(v.get("版次号", 0) or 0) == current_no), None)
    return next((v for v in report["版次列表"] if version_matches(v, selector)), None)


def pinned_version(distribution: dict[str, Any], report: dict[str, Any] | None) -> dict[str, Any] | None:
    if report is None:
        return None
    selector = first_value(distribution, VERSION_SELECTOR_KEYS, "")
    if selector:
        version = find_version(report, selector)
        if version is not None:
            return version
    for receipt in distribution.get("回执记录", []):
        selector = first_value(receipt, VERSION_SELECTOR_KEYS, "")
        version = find_version(report, selector) if selector else None
        if version is not None:
            return version
    for voucher in distribution.get("签收凭证", []):
        selector = first_value(voucher, VERSION_SELECTOR_KEYS, "")
        version = find_version(report, selector) if selector else None
        if version is not None:
            return version
    return None


def basis_still_confirmed(version: dict[str, Any]) -> bool:
    """检查版次采用的结论来源是否仍有效；没有结构化来源时不武断判失效。"""
    test_ids = version.get("检验记录Ids")
    attr_ids = version.get("归因记录Ids")
    basis = version.get("采用依据对象") if isinstance(version.get("采用依据对象"), dict) else {}
    test_ids = basis.get("检验记录Ids") or test_ids or []
    attr_ids = basis.get("归因记录Ids") or attr_ids or []
    if not test_ids and not attr_ids:
        return not version.get("补建快照") or True
    for source_module, ids, valid_statuses in (
        ("significance_test", test_ids, CONFIRMED_TEST_STATUSES),
        ("attr_analysis", attr_ids, CONFIRMED_ATTR_STATUSES),
    ):
        for source_id in ids:
            row = store.find(source_module, int(source_id)) if str(source_id).isdigit() else None
            if row is None or not conclusion_is_active(row, valid_statuses):
                return False
    return True


def reconcile_report(report: dict[str, Any]) -> dict[str, Any]:
    """从持久化版次和分发回执重建版次-投递索引。"""
    normalize_report_versions(report)
    code = str(report.get("报告编码", ""))
    report_id = report.get("id")
    distributions: list[dict[str, Any]] = []
    for row in store.rows("report_dist"):
        normalize_distribution_shape(row)
        same = str(row.get("报告编码", "")) == code
        if report_id is not None and row.get("报告ID") == report_id:
            same = True
        if not same:
            continue
        distributions.append(row)
        if report_id is not None:
            row["报告ID"] = report_id

    inconsistencies: list[str] = []
    all_receipts: list[dict[str, Any]] = []
    seen_receipt_keys: set[str] = set()
    for dist in distributions:
        version = pinned_version(dist, report)
        selector = first_value(dist, VERSION_SELECTOR_KEYS, "")
        if selector and version is None:
            inconsistencies.append(f"分发 {dist.get('分发批次') or dist.get('id')} 引用了不存在的版次 {selector}")
        if version is not None:
            dist["报告ID"] = report_id
            dist.setdefault("版次号", version.get("版次号"))
            dist.setdefault("版次指纹", version.get("版次指纹"))
        for receipt in [*dist.get("回执记录", []), *dist.get("签收凭证", [])]:
            if not isinstance(receipt, dict):
                continue
            receipt.setdefault("分发ID", dist.get("id"))
            receipt.setdefault("接收方", dist.get("接收方", ""))
            receipt.setdefault("报告编码", code)
            receipt_version = pinned_version({**dist, **receipt}, report) or version
            if receipt_version is not None:
                for key, value in version_identity(report, int(receipt_version.get("版次号", 0) or 0)).items():
                    # 已确认凭证中的字段是事实，不用当前版次覆盖已有值。
                    receipt.setdefault(key, value)
                receipt.setdefault("版次指纹", receipt_version.get("版次指纹"))
            if str(receipt.get("回执状态", "")) == "已签收" or receipt.get("签收时间"):
                key = str(receipt.get("回执编号") or receipt.get("渠道回执号") or id(receipt))
                if key not in seen_receipt_keys:
                    seen_receipt_keys.add(key)
                    all_receipts.append(receipt)

    version_delivery: list[dict[str, Any]] = []
    for version in report["版次列表"]:
        version_no = int(version.get("版次号", 0) or 0)
        delivered: list[dict[str, Any]] = []
        in_transit: list[dict[str, Any]] = []
        for dist in distributions:
            bound = pinned_version(dist, report)
            if bound is None or int(bound.get("版次号", 0) or 0) != version_no:
                continue
            for voucher in dist.get("签收凭证", []):
                if str(voucher.get("报告版次", "")) == str(version.get("报告版次")) or parse_version_no(voucher.get("报告版次")) == version_no:
                    delivered.append(voucher)
            for receipt in dist.get("回执记录", []):
                if parse_version_no(receipt.get("报告版次")) == version_no and str(receipt.get("回执状态")) != "已签收":
                    in_transit.append(receipt)
        recipients = []
        for voucher in delivered:
            recipient = str(voucher.get("接收方", ""))
            if recipient and recipient not in recipients:
                recipients.append(recipient)
        is_current = version_no == int(report.get("当前版次号", 0) or 0)
        basis_valid = basis_still_confirmed(version)
        distributable = bool(is_current and basis_valid and version.get("版次指纹"))
        version.update(
            {
                "是当前版次": is_current,
                "已送达": bool(delivered),
                "已送达接收方": recipients,
                "签收回执": delivered,
                "在途回执": in_transit,
                "可新领取": distributable,
                "可分发": distributable,
                "可续发": bool(version.get("版次指纹")),
                "结论依据仍有效": basis_valid,
                "分发状态": (
                    "已有签收"
                    if delivered
                    else "回执在途"
                    if in_transit
                    else "可新派送"
                    if distributable
                    else "已被替代或依据失效，仅可核对/续做既有发送"
                ),
            }
        )
        version_delivery.append(
            {
                "报告版次": version.get("报告版次"),
                "版次号": version_no,
                "可分发": distributable,
                "已送达": bool(delivered),
                "已送达接收方": recipients,
                "在途数": len(in_transit),
            }
        )

    report["版次送达"] = version_delivery
    report["版次回执"] = all_receipts
    report["持久化核对"] = {
        "核对时间": now_iso(),
        "持久化版次数": len(report["版次列表"]),
        "当前版次": report.get("报告版次", ""),
        "实际分发记录数": len(distributions),
        "签收凭证数": len(all_receipts),
        "不一致项": inconsistencies,
        "ok": not inconsistencies,
    }
    return report


def reconcile_distribution(distribution: dict[str, Any]) -> dict[str, Any]:
    normalize_distribution_shape(distribution)
    report = find_report(code=distribution.get("报告编码"), report_id=distribution.get("报告ID"))
    if report is None:
        distribution["核对结果"] = {"ok": False, "message": f"报告 {distribution.get('报告编码', '')} 不存在"}
        return distribution
    reconcile_report(report)
    version = pinned_version(distribution, report)
    if version is not None:
        distribution["报告ID"] = report.get("id")
        distribution["实际报告版次"] = distribution.get("实际报告版次") or version.get("报告版次")
        distribution["实际版次"] = distribution.get("实际版次") or version.get("报告版次")
        distribution["版次号"] = version.get("版次号")
        distribution["版次指纹"] = distribution.get("版次指纹") or version.get("版次指纹")
        distribution["结论回查"] = {
            "报告编码": report.get("报告编码"),
            "报告版次": version.get("报告版次"),
            "检验结果": version.get("检验结果", []),
            "归因结果": version.get("归因结果", []),
            "采用依据": version.get("采用依据", ""),
        }
        distribution.setdefault("检验结果", version.get("检验结果", []))
        distribution.setdefault("归因结果", version.get("归因结果", []))
        distribution.setdefault("采用依据", version.get("采用依据", ""))
        if not distribution.get("实际报告内容"):
            distribution["报告内容回查"] = version.get("内容", {})
    else:
        distribution["结论回查"] = {"检验结果": [], "归因结果": [], "message": "该派送尚未实际领取报告版次"}

    # 派生“待接力发送”：未形成签收凭证的登记/发送/中断/在途记录。
    pending: list[dict[str, Any]] = []
    if not distribution.get("签收凭证"):
        if distribution.get("发送记录"):
            for send in distribution["发送记录"]:
                if str(send.get("状态", "")) not in {"已完成", "已签收"}:
                    pending.append(
                        {
                            "类型": "现有发送记录续做",
                            "发送编号": send.get("发送编号"),
                            "状态": send.get("状态"),
                            "实际报告版次": send.get("实际报告版次") or distribution.get("实际报告版次"),
                            "接收方": distribution.get("接收方"),
                            "可续做": True,
                        }
                    )
        else:
            pending.append(
                {
                    "类型": "已登记待领取",
                    "状态": distribution.get("投递阶段", "已登记"),
                    "实际报告版次": distribution.get("实际报告版次", ""),
                    "接收方": distribution.get("接收方"),
                    "可领取": not distribution.get("实际报告版次"),
                }
            )
        for receipt in distribution.get("回执记录", []):
            if str(receipt.get("回执状态")) != "已签收":
                pending.append(
                    {
                        "类型": "回执在途待补收",
                        "回执编号": receipt.get("回执编号"),
                        "渠道消息号": receipt.get("渠道消息号"),
                        "状态": "回执在途",
                        "实际报告版次": receipt.get("报告版次") or distribution.get("实际报告版次"),
                        "接收方": receipt.get("接收方") or distribution.get("接收方"),
                        "可补收": True,
                    }
                )
    distribution["待接力发送"] = pending
    distribution["used_report"] = {
        "module": "report_gen",
        "report_id": report.get("id"),
        "report_code": report.get("报告编码"),
        "selected_version": distribution.get("实际报告版次", ""),
    }
    distribution["所用报告"] = distribution["used_report"]
    distribution["送达明细"] = {
        "报告编码": distribution.get("报告编码", ""),
        "报告ID": report.get("id"),
        "实际报告版次": distribution.get("实际报告版次", ""),
        "版次指纹": distribution.get("版次指纹", ""),
        "实际报告内容": distribution.get("实际报告内容") or distribution.get("报告内容回查", {}),
        "采用依据": distribution.get("采用依据", ""),
        "检验和归因结果": distribution.get("结论回查", {}),
        "待接力发送": distribution.get("待接力发送", []),
        "已签收凭证": distribution.get("签收凭证", []),
    }
    return distribution
