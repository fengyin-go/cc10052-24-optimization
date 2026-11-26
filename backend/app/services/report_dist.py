"""报告分发领域服务：版次领取、发送续做、在途回执补收与签收凭证闭环。

关键约束：
1. 登记只代表接收方请求，不代表已经领用报告内容；
2. 领取时把实际版次、内容快照和采用依据固化到分发记录；
3. 没有确认回执时只能保持登记/中断/在途，不能直接判为成功或失败；
4. 已签收凭证中的版次和接收方不可被后续发送或报告新版覆盖。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.services.base import BaseModuleService
from app.services import report_support as rs
from app.store import store


class ReportDistService(BaseModuleService):
    MODULE = "report_dist"
    ENTITY = "分发记录"
    OPERATION_TERM = "校验"
    LIST_FIELDS = ["分发批次", "报告编码", "接收方", "分发渠道", "送达状态", "实际报告版次", "投递阶段"]
    REQUIRED_FIELDS = ["分发批次", "报告编码", "接收方"]
    STATUS_ORDER = ["排队中", "已送达", "送达失败"]
    ACTION_RULES = {"开始分发": "已送达", "重试分发": "送达失败"}
    NEGATIVE_ACTIONS = []

    ACTION_HANDLERS = {
        "领取报告": "claim_report",
        "领用报告": "claim_report",
        "领取派送": "claim_report",
        "领取": "claim_report",
        "claim": "claim_report",
        "claim_report": "claim_report",
        "开始分发": "dispatch",
        "dispatch": "dispatch",
        "发送": "dispatch",
        "模拟中断": "mark_interrupted",
        "中断发送": "mark_interrupted",
        "interrupt": "mark_interrupted",
        "继续发送": "resume_dispatch",
        "续做": "resume_dispatch",
        "接力发送": "resume_dispatch",
        "resume": "resume_dispatch",
        "resume_dispatch": "resume_dispatch",
        "补收回执": "collect_receipt",
        "补收": "collect_receipt",
        "确认签收": "collect_receipt",
        "确认回执": "collect_receipt",
        "collect_receipt": "collect_receipt",
        "confirm_receipt": "collect_receipt",
        "重试分发": "redistribute",
        "再分发": "redistribute",
        "redistribute": "redistribute",
        "重试失败分发": "retry_failed",
        "retry_failed": "retry_failed",
        "打开投递": "open_delivery",
        "open_delivery": "open_delivery",
    }

    @staticmethod
    def _options(options: dict[str, Any] | None) -> dict[str, Any]:
        merged: dict[str, Any] = {}
        if options:
            merged.update(options)
            for container in ("values", "context", "payload", "params", "options"):
                nested = options.get(container)
                if isinstance(nested, dict):
                    merged.update(nested)
        return merged

    # ---- 查询/登记 ----

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super().create_entry(values)
        if entry is not None:
            claimed_selector = rs.first_value(values, rs.CLAIMED_VERSION_KEYS, "")
            rs.normalize_distribution_shape(entry)
            entry["status"] = "排队中"
            entry["登记状态"] = "已登记"
            entry["pending"] = True
            entry["abnormal"] = False
            entry["登记时间"] = rs.now_iso()
            if claimed_selector:
                # 允许通过 API 补录一笔已经领取过版次的派送事实。
                entry["实际报告版次"] = rs.first_value(values, rs.CLAIMED_VERSION_KEYS, "")
                entry["领用状态"] = "已领取"
                entry["投递阶段"] = values.get("投递阶段") or "待接力"
                entry["送达状态"] = values.get("送达状态") or "待接力"
            else:
                # LIST_FIELDS 会把未提供的实际版次写成 None；纯登记阶段必须明确为空。
                entry["实际报告版次"] = ""
                entry["版次号"] = ""
                entry["领用状态"] = "未领取"
                entry["送达状态"] = "已登记"
                entry["投递阶段"] = "已登记"
        return entry, missing

    def list_entries(self, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        items, total = super().list_entries(**kwargs)
        for item in items:
            rs.reconcile_distribution(item)
        return items, total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = super().get_entry(entry_id)
        return rs.reconcile_distribution(entry) if entry is not None else None

    def execute_action(
        self, entry_id: int, action: str, context: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        handler_name = self.ACTION_HANDLERS.get(action)
        if handler_name is None:
            return super().execute_action(entry_id, action, context)
        handler = getattr(self, handler_name)
        return handler(entry_id, self._options(context))

    def run_action(
        self, entry_id: int, action: str, context: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        if action in self.ACTION_HANDLERS:
            result = self.execute_action(entry_id, action, context)
            return result.get("entry") if result.get("ok") else None, str(result.get("message", ""))
        return super().run_action(entry_id, action, context)

    def open_delivery(self, entry_id: int, options: dict[str, Any] | None = None) -> dict[str, Any]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return {"ok": False, "message": "分发记录不存在"}
        return {
            "ok": True,
            "message": "已打开投递，并分离待接力发送与已签收凭证",
            "entry": entry,
            "data": {
                "used_report": entry.get("used_report"),
                "pending_sends": entry.get("待接力发送", []),
                "signed_receipts": entry.get("签收凭证", []),
                "conclusion_trace": entry.get("结论回查", {}),
            },
        }

    # ---- 实际领取报告版次 ----

    def claim_report(self, entry_id: int, options: dict[str, Any] | None = None) -> dict[str, Any]:
        with rs.STATE_LOCK:
            return self._claim_report_locked(entry_id, options)

    def _claim_report_locked(self, entry_id: int, options: dict[str, Any] | None = None) -> dict[str, Any]:
        options = self._options(options)
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return {"ok": False, "message": "分发记录不存在"}
        rs.normalize_distribution_shape(entry)

        if entry.get("实际报告版次"):
            detailed = rs.reconcile_distribution(entry)
            return {
                "ok": True,
                "message": f"该派送已实际领取 {entry['实际报告版次']}，重复领取沿用原版次",
                "entry": detailed,
                "data": {"version": entry["实际报告版次"], "idempotent": True},
            }

        report = rs.find_report(code=entry.get("报告编码"), report_id=entry.get("报告ID"))
        if report is None:
            entry["投递阶段"] = "领用失败"
            entry["失败原因"] = f"报告 {entry.get('报告编码', '')} 不存在"
            entry["abnormal"] = True
            return {"ok": False, "message": entry["失败原因"], "entry": entry}

        rs.reconcile_report(report)
        selector = rs.first_value(options, rs.VERSION_SELECTOR_KEYS, "")
        if selector:
            version = rs.find_version(report, selector)
            if version is None:
                return {"ok": False, "message": f"报告不存在版次 {selector}", "entry": entry}
        else:
            version = rs.find_version(report, None)
            if version is not None and not version.get("可分发"):
                candidates = [v for v in report.get("版次列表", []) if v.get("可分发")]
                version = candidates[-1] if candidates else version
        if version is None or not version.get("版次指纹"):
            entry["投递阶段"] = "领用失败"
            entry["失败原因"] = "报告没有已持久化且可分发的版次"
            entry["abnormal"] = True
            return {"ok": False, "message": entry["失败原因"], "entry": entry}

        # 显式指定旧版时允许留痕领取；默认领取逻辑永远选择当前可分发版。
        entry.update(
            {
                "报告ID": report.get("id"),
                "实际报告版次": version["报告版次"],
                "实际版次": version["报告版次"],
                "领用版次": version["报告版次"],
                "报告版次": version["报告版次"],
                "版次号": version["版次号"],
                "版本号": version["版次号"],
                "version": version["版次号"],
                "version_no": version["版次号"],
                "report_version": version["报告版次"],
                "actual_version": version["报告版次"],
                "claimed_version": version["报告版次"],
                "actual_version_no": version["版次号"],
                "版次指纹": version["版次指纹"],
                "实际报告内容": rs.deep_copy(version.get("内容", {})),
                "内容快照": version.get("内容快照", ""),
                "采用依据": version.get("采用依据", ""),
                "采用依据对象": rs.deep_copy(version.get("采用依据对象", {})),
                "结论确认批次": version.get("结论确认批次", ""),
                "检验结果": rs.deep_copy(version.get("检验结果", [])),
                "归因结果": rs.deep_copy(version.get("归因结果", [])),
                "领用时间": rs.now_iso(),
                "领用状态": "已领取",
                "投递阶段": "已领取待发送",
                "status": "排队中",
                "送达状态": "待发送",
                "pending": True,
                "abnormal": False,
            }
        )
        entry.setdefault("领取记录", []).append(
            {
                "领取时间": entry["领用时间"],
                "实际报告版次": version["报告版次"],
                "版次指纹": version["版次指纹"],
                "采用依据": version.get("采用依据", ""),
                "领取方式": "指定版次" if selector else "领取时最新可分发版次",
            }
        )
        detailed = rs.reconcile_distribution(entry)
        return {
            "ok": True,
            "message": f"派送已实际领取 {version['报告版次']}，内容与采用依据已保存",
            "entry": detailed,
            "data": {"version": version["报告版次"], "content": version.get("内容", {})},
        }

    # ---- 发送、中断与续做 ----

    def _confirmed(self, entry: dict[str, Any]) -> bool:
        return bool(entry.get("签收凭证")) or str(entry.get("status")) == "已送达"

    def dispatch(self, entry_id: int, options: dict[str, Any] | None = None) -> dict[str, Any]:
        """实际领取版次并发出；生成在途回执，但不把在途当送达。"""
        options = self._options(options)
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return {"ok": False, "message": "分发记录不存在"}
        rs.normalize_distribution_shape(entry)

        if self._confirmed(entry):
            return {
                "ok": False,
                "message": "该派送已有确认签收凭证，原回执和版次不得改写；如需再发请发起新派送",
                "entry": rs.reconcile_distribution(entry),
            }
        if entry.get("status") == "送达失败" and not options.get("retry_failed"):
            return {"ok": False, "message": "该派送已失败，请使用重试分发", "entry": entry}
        if not entry.get("实际报告版次"):
            claim = self.claim_report(entry_id, options)
            if not claim.get("ok"):
                return claim
            entry = store.find(self.MODULE, entry_id)

        # 已有发送记录时不重复领取/覆盖，直接走续做判定。
        if entry.get("发送记录") and not options.get("force_new_send"):
            latest = entry["发送记录"][-1]
            if latest.get("状态") in {"发送中断", "已发出待回执"}:
                return self.resume_dispatch(entry_id, options)

        attempt = len(entry.get("发送记录", [])) + 1
        timestamp = int(datetime.now(timezone.utc).timestamp())
        channel_message_id = str(options.get("渠道消息号") or options.get("message_id") or f"MSG-{entry_id}-{attempt}-{timestamp}")
        send = {
            "发送编号": f"SEND-{entry_id}-{attempt}",
            "渠道消息号": channel_message_id,
            "attempt": attempt,
            "尝试次数": attempt,
            "实际报告版次": entry.get("实际报告版次"),
            "版次指纹": entry.get("版次指纹"),
            "接收方": entry.get("接收方"),
            "分发渠道": entry.get("分发渠道", "站内信"),
            "请求内容指纹": entry.get("版次指纹"),
            "状态": "已发出待回执",
            "创建时间": rs.now_iso(),
            "更新时间": rs.now_iso(),
            "续做次数": 0,
        }
        entry.setdefault("发送记录", []).append(send)

        receipt = {
            "回执编号": str(options.get("回执编号") or options.get("receipt_id") or options.get("渠道回执号") or f"RCPT-{entry_id}-{attempt}-{timestamp}"),
            "receipt_id": str(options.get("receipt_id") or options.get("回执编号") or f"RCPT-{entry_id}-{attempt}-{timestamp}"),
            "渠道回执号": options.get("渠道回执号") or f"CH-{channel_message_id}",
            "渠道消息号": channel_message_id,
            "message_id": channel_message_id,
            "分发ID": entry_id,
            "分发批次": entry.get("分发批次", ""),
            "报告编码": entry.get("报告编码", ""),
            "report_code": entry.get("报告编码", ""),
            "报告ID": entry.get("报告ID"),
            "报告版次": entry.get("实际报告版次"),
            "report_version": entry.get("实际报告版次"),
            "实际报告版次": entry.get("实际报告版次"),
            "版次号": entry.get("版次号"),
            "version": entry.get("版次号"),
            "版次指纹": entry.get("版次指纹"),
            "content_fingerprint": entry.get("版次指纹"),
            "接收方": entry.get("接收方", ""),
            "recipient": entry.get("接收方", ""),
            "分发渠道": entry.get("分发渠道", ""),
            "channel": entry.get("分发渠道", ""),
            "回执状态": "在途",
            "status": "in_transit",
            "confirmed": False,
            "发出时间": rs.now_iso(),
            "sent_at": rs.now_iso(),
        }
        entry.setdefault("回执记录", []).append(receipt)
        entry.update(
            {
                "status": "回执在途",
                "送达状态": "回执在途",
                "投递阶段": "回执在途",
                "最近发送时间": rs.now_iso(),
                "pending": True,
                "abnormal": False,
            }
        )
        rs.reconcile_distribution(entry)

        if options.get("confirmed") or options.get("confirm_receipt") or options.get("签收时间"):
            confirm = self.collect_receipt(entry_id, options)
            if confirm.get("ok"):
                return confirm
        return {
            "ok": True,
            "message": f"已按 {entry.get('实际报告版次')} 发出；渠道回执在途，补收确认后才记为送达",
            "entry": entry,
            "data": {"send": send, "receipt": receipt},
        }

    def mark_interrupted(self, entry_id: int, options: dict[str, Any] | None = None) -> dict[str, Any]:
        options = self._options(options)
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return {"ok": False, "message": "分发记录不存在"}
        rs.normalize_distribution_shape(entry)
        if self._confirmed(entry):
            return {"ok": False, "message": "已签收派送不能标记为中断", "entry": entry}
        if not entry.get("实际报告版次") and options.get("claim", True):
            claim = self.claim_report(entry_id, options)
            if not claim.get("ok"):
                return claim
            entry = store.find(self.MODULE, entry_id)

        if entry.get("发送记录"):
            send = entry["发送记录"][-1]
        else:
            send = {
                "发送编号": f"SEND-{entry_id}-1",
                "attempt": 1,
                "尝试次数": 1,
                "实际报告版次": entry.get("实际报告版次", ""),
                "版次指纹": entry.get("版次指纹", ""),
                "接收方": entry.get("接收方"),
                "分发渠道": entry.get("分发渠道", "站内信"),
                "创建时间": rs.now_iso(),
                "续做次数": 0,
            }
            entry.setdefault("发送记录", []).append(send)
        send["状态"] = "发送中断"
        send["更新时间"] = rs.now_iso()
        send["中断原因"] = options.get("中断原因") or "发送动作中断，现有发送记录可用于续做"
        entry.update(
            {
                "status": "发送中断",
                "送达状态": "发送中断",
                "投递阶段": "发送中断",
                "abnormal": True,
                "pending": True,
                "中断原因": send["中断原因"],
            }
        )
        return {
            "ok": True,
            "message": "发送已中断但发送记录已保留；可继续发送，不能在无确认回执时直接判定成败",
            "entry": rs.reconcile_distribution(entry),
        }

    def resume_dispatch(self, entry_id: int, options: dict[str, Any] | None = None) -> dict[str, Any]:
        options = self._options(options)
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return {"ok": False, "message": "分发记录不存在"}
        rs.normalize_distribution_shape(entry)
        if self._confirmed(entry):
            return {"ok": False, "message": "该派送已签收，不能续做覆盖原凭证", "entry": entry}
        if not entry.get("实际报告版次"):
            claim = self.claim_report(entry_id, options)
            if not claim.get("ok"):
                return claim
            entry = store.find(self.MODULE, entry_id)

        sends = entry.get("发送记录", [])
        if not sends:
            result = self.dispatch(entry_id, options)
            result["message"] = "未找到旧发送记录，已按登记发起首次发送；" + result.get("message", "")
            return result

        send = sends[-1]
        send["续做次数"] = int(send.get("续做次数", 0) or 0) + 1
        send["尝试次数"] = int(send.get("尝试次数", len(sends)) or len(sends)) + 1
        send["更新时间"] = rs.now_iso()
        send.setdefault("续做记录", []).append({"时间": rs.now_iso(), "说明": "使用现有发送记录接力，版次和接收方不变"})

        pending_receipt = next((r for r in entry.get("回执记录", []) if str(r.get("回执状态")) != "已签收"), None)
        if pending_receipt or send.get("渠道消息号"):
            send["状态"] = "已发出待回执"
            entry["status"] = "回执在途"
            entry["送达状态"] = "回执在途"
            entry["投递阶段"] = "回执在途"
            message = "已按现有发送记录接力；渠道仍无确认回执，保持回执在途，不记为送达或失败"
        else:
            timestamp = int(datetime.now(timezone.utc).timestamp())
            send["渠道消息号"] = f"MSG-{entry_id}-{send.get('尝试次数', 1)}-{timestamp}"
            send["状态"] = "已发出待回执"
            receipt = {
                "回执编号": f"RCPT-{entry_id}-{send.get('尝试次数', 1)}-{timestamp}",
                "receipt_id": f"RCPT-{entry_id}-{send.get('尝试次数', 1)}-{timestamp}",
                "渠道回执号": f"CH-{send['渠道消息号']}",
                "渠道消息号": send["渠道消息号"],
                "message_id": send["渠道消息号"],
                "分发ID": entry_id,
                "报告编码": entry.get("报告编码", ""),
                "report_code": entry.get("报告编码", ""),
                "报告ID": entry.get("报告ID"),
                "报告版次": entry.get("实际报告版次"),
                "report_version": entry.get("实际报告版次"),
                "实际报告版次": entry.get("实际报告版次"),
                "版次号": entry.get("版次号"),
                "version": entry.get("版次号"),
                "版次指纹": entry.get("版次指纹"),
                "接收方": entry.get("接收方"),
                "recipient": entry.get("接收方"),
                "分发渠道": entry.get("分发渠道"),
                "channel": entry.get("分发渠道"),
                "回执状态": "在途",
                "status": "in_transit",
                "confirmed": False,
                "发出时间": rs.now_iso(),
                "sent_at": rs.now_iso(),
            }
            entry.setdefault("回执记录", []).append(receipt)
            entry["status"] = "回执在途"
            entry["送达状态"] = "回执在途"
            entry["投递阶段"] = "回执在途"
            message = "已使用原发送编号续做并发出；尚未取得确认回执，保持在途"

        entry["pending"] = True
        entry["abnormal"] = False
        if options.get("confirmed") or options.get("回执编号") or options.get("渠道回执号"):
            confirm = self.collect_receipt(entry_id, options)
            if confirm.get("ok"):
                return confirm
        detailed = rs.reconcile_distribution(entry)
        return {"ok": True, "message": message, "entry": detailed, "data": {"send": send}}

    # ---- 回执补收 ----

    def collect_receipt(self, entry_id: int, options: dict[str, Any] | None = None) -> dict[str, Any]:
        options = self._options(options)
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return {"ok": False, "message": "分发记录不存在"}
        rs.normalize_distribution_shape(entry)

        receipt_selector = str(
            rs.first_value(options, ("回执编号", "渠道回执号", "receipt_id", "回执ID", "渠道消息号"), "")
        ).strip()
        existing_voucher = None
        if receipt_selector:
            existing_voucher = next(
                (v for v in entry.get("签收凭证", []) if receipt_selector in {str(v.get("回执编号", "")), str(v.get("渠道回执号", ""))}),
                None,
            )
        elif entry.get("签收凭证"):
            existing_voucher = entry["签收凭证"][-1]
        if existing_voucher is not None:
            return {"ok": True, "message": "该回执已签收，凭证保持不变", "entry": rs.reconcile_distribution(entry), "data": {"voucher": existing_voucher}}

        pending = [r for r in entry.get("回执记录", []) if isinstance(r, dict) and str(r.get("回执状态")) != "已签收"]
        receipt = None
        if receipt_selector:
            receipt = next(
                (
                    r for r in pending
                    if receipt_selector in {str(r.get("回执编号", "")), str(r.get("渠道回执号", "")), str(r.get("渠道消息号", ""))}
                ),
                None,
            )
        elif len(pending) == 1:
            receipt = pending[0]

        explicit_confirmation = bool(
            options.get("confirmed")
            or options.get("confirm")
            or options.get("签收时间")
            or options.get("signed_at")
            or options.get("voucher")
            or options.get("凭证")
            or str(options.get("回执状态", "")) in {"已签收", "已送达", "confirmed", "signed"}
        )
        if receipt is None and explicit_confirmation and entry.get("实际报告版次"):
            # 渠道补推了一个本地此前未登记的回执：以分发时固化的版次建凭证。
            receipt = {
                "回执编号": options.get("回执编号") or options.get("receipt_id") or f"RCPT-RECOVER-{entry_id}-{rs.next_id(self.MODULE)}",
                "渠道回执号": options.get("渠道回执号", ""),
                "渠道消息号": options.get("渠道消息号", ""),
                "分发ID": entry_id,
                "报告编码": entry.get("报告编码", ""),
                "报告ID": entry.get("报告ID"),
                "报告版次": entry.get("实际报告版次"),
                "实际报告版次": entry.get("实际报告版次"),
                "版次号": entry.get("版次号"),
                "版次指纹": entry.get("版次指纹"),
                "接收方": options.get("接收方") or entry.get("接收方", ""),
                "分发渠道": entry.get("分发渠道", ""),
                "回执状态": "在途",
            }
            entry["回执记录"].append(receipt)

        if receipt is None:
            # 不修改 status：既不能当失败，也不能当送达。
            return {
                "ok": False,
                "code": "NO_CONFIRMED_RECEIPT",
                "message": "找不到可确认的渠道回执，保持现有发送/在途状态；不能直接记为失败或已送达",
                "entry": rs.reconcile_distribution(entry),
            }

        failed = bool(options.get("failed") or options.get("回执状态") in {"失败", "投递失败", "failed"})
        if failed:
            receipt["回执状态"] = "投递失败"
            receipt["失败时间"] = rs.now_iso()
            receipt["失败原因"] = options.get("失败原因") or "渠道确认投递失败"
            entry["status"] = "送达失败"
            entry["送达状态"] = "送达失败"
            entry["投递阶段"] = "送达失败"
            entry["abnormal"] = True
            return {"ok": False, "message": "已根据渠道失败回执标记送达失败", "entry": rs.reconcile_distribution(entry)}

        signed_at = options.get("签收时间") or options.get("signed_at") or rs.now_iso()
        receipt["回执状态"] = "已签收"
        receipt["status"] = "confirmed"
        receipt["confirmed"] = True
        receipt["签收时间"] = signed_at
        receipt["signed_at"] = signed_at
        voucher = {
            "回执编号": receipt.get("回执编号"),
            "receipt_id": receipt.get("receipt_id") or receipt.get("回执编号"),
            "渠道回执号": receipt.get("渠道回执号", ""),
            "渠道消息号": receipt.get("渠道消息号", ""),
            "message_id": receipt.get("message_id") or receipt.get("渠道消息号", ""),
            "分发ID": entry_id,
            "distribution_id": entry_id,
            "分发批次": entry.get("分发批次", ""),
            # 以下字段必须取回执/领取时的事实，不读报告当前版次。
            "报告编码": receipt.get("报告编码") or entry.get("报告编码", ""),
            "report_code": receipt.get("report_code") or receipt.get("报告编码") or entry.get("报告编码", ""),
            "报告ID": receipt.get("报告ID") or entry.get("报告ID"),
            "报告版次": receipt.get("报告版次") or entry.get("实际报告版次"),
            "report_version": receipt.get("report_version") or receipt.get("报告版次") or entry.get("实际报告版次"),
            "实际报告版次": receipt.get("实际报告版次") or receipt.get("报告版次") or entry.get("实际报告版次"),
            "actual_version": receipt.get("actual_version") or receipt.get("report_version") or entry.get("实际报告版次"),
            "版次号": receipt.get("版次号") or entry.get("版次号"),
            "version": receipt.get("version") or receipt.get("版次号") or entry.get("版次号"),
            "版次指纹": receipt.get("版次指纹") or entry.get("版次指纹"),
            "content_fingerprint": receipt.get("content_fingerprint") or receipt.get("版次指纹") or entry.get("版次指纹"),
            "接收方": receipt.get("接收方") or entry.get("接收方", ""),
            "recipient": receipt.get("recipient") or receipt.get("接收方") or entry.get("接收方", ""),
            "分发渠道": receipt.get("分发渠道") or entry.get("分发渠道", ""),
            "channel": receipt.get("channel") or receipt.get("分发渠道") or entry.get("分发渠道", ""),
            "签收时间": signed_at,
            "signed_at": signed_at,
            "status": "confirmed",
            "confirmed": True,
            "凭证类型": "渠道签收凭证",
            "immutable": True,
        }
        entry.setdefault("签收凭证", []).append(voucher)
        entry.update(
            {
                "status": "已送达",
                "送达状态": "已签收",
                "投递阶段": "已签收",
                "送达时间": signed_at,
                "pending": False,
                "abnormal": False,
            }
        )
        detailed = rs.reconcile_distribution(entry)
        report = rs.find_report(code=entry.get("报告编码"), report_id=entry.get("报告ID"))
        if report is not None:
            rs.reconcile_report(report)
        return {
            "ok": True,
            "message": f"已补收 {voucher['接收方']} 的签收凭证，回执固定指向 {voucher['报告版次']}",
            "entry": detailed,
            "data": {"voucher": voucher},
        }

    # ---- 旧接口兼容 ----

    def redistribute(self, entry_id: int, options: dict[str, Any] | None = None) -> dict[str, Any]:
        """原有“重试分发/再分发”的统一入口：中断和在途走续做，失败才重排队。"""
        options = self._options(options)
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return {"ok": False, "message": "分发记录不存在"}
        rs.normalize_distribution_shape(entry)
        if self._confirmed(entry):
            return {"ok": False, "message": "已有签收凭证的派送不能被重试改写；请发起一笔新派送", "entry": entry}
        if entry.get("status") in {"送达失败", "failed", "delivery_failed"}:
            result = self.retry_failed(entry_id, options)
            if result.get("ok") and options.get("auto_dispatch"):
                return self.dispatch(entry_id, options)
            return result
        if entry.get("发送记录") or entry.get("status") in {
            "发送中断", "interrupted",
            "回执在途", "发送中", "in_flight", "pending_receipt",
        }:
            return self.resume_dispatch(entry_id, options)
        return self.dispatch(entry_id, options)

    def retry_failed(self, entry_id: int, options: dict[str, Any] | None = None) -> dict[str, Any]:
        """重投失败批次；保留已领取版次，支持切换渠道。中断记录则走续做。"""
        options = self._options(options)
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return {"ok": False, "message": "分发记录不存在"}
        if entry.get("status") in {"发送中断", "interrupted"}:
            return self.resume_dispatch(entry_id, options)
        if entry.get("status") not in {"送达失败", "failed", "delivery_failed"}:
            return {"ok": False, "message": "仅送达失败批次可重试；中断或在途记录请使用继续发送/补收回执"}

        pinned_version = entry.get("实际报告版次", "")
        channel = str(entry.get("分发渠道", "站内信"))
        fallback = {"站内信": "邮件", "邮件": "webhook", "webhook": "站内信"}
        entry["原分发渠道"] = channel
        entry["分发渠道"] = options.get("分发渠道") or fallback.get(channel, "邮件")
        entry["status"] = "排队中"
        entry["送达状态"] = "待接力重发"
        entry["投递阶段"] = "待接力"
        entry["pending"] = True
        entry["abnormal"] = False
        entry["重试次数"] = str(int(entry.get("重试次数", "0") or 0) + 1)
        entry.setdefault("重试记录", []).append(
            {"时间": rs.now_iso(), "渠道": entry["分发渠道"], "实际报告版次": pinned_version}
        )
        detailed = rs.reconcile_distribution(entry)
        return {
            "ok": True,
            "message": f"版次 {pinned_version or '将在领取时确定'} 保持不变，渠道切换为 {entry['分发渠道']} 并重新排队",
            "entry": detailed,
        }

    def batch_dispatch(self) -> dict[str, Any]:
        """批量分发全部排队中批次；在途回执不会被谎报为送达。"""
        queued = [r for r in store.rows(self.MODULE) if r.get("status") == "排队中"]
        accepted, failed = 0, 0
        for row in queued:
            result = self.dispatch(int(row.get("id", 0)))
            if result.get("ok"):
                accepted += 1
            else:
                failed += 1
        return {"ok": True, "message": f"批量分发完成：已发出/待回执 {accepted}，失败 {failed}"}

    def consume_from_report_gen(self, report_code: str) -> dict[str, Any]:
        """读取报告生成器的版次信息，校验当前可分发性。"""
        report = rs.find_report(code=report_code)
        if report is None:
            return {"ok": False, "message": f"报告 {report_code} 不存在"}
        rs.reconcile_report(report)
        current = rs.find_version(report, None)
        return {
            "ok": bool(current and current.get("可分发")),
            "生成状态": report.get("status", ""),
            "当前报告版次": report.get("报告版次", ""),
            "可分发": bool(current and current.get("可分发")),
            "数据窗口": report.get("数据窗口", ""),
            "结论条数": report.get("结论条数", "0"),
            "版次送达": report.get("版次送达", []),
        }

    def broadcast_to_reviewers(self, report_code: str, receivers: list[str]) -> dict[str, Any]:
        """把报告广播给评审队列多个接收方，逐条登记分发记录。"""
        if not receivers or not report_code:
            return {"ok": False, "message": "缺少报告编码或接收方列表"}
        rows = store.rows(self.MODULE)
        batch_id = f"RD-BC-{datetime.now(timezone.utc).timestamp():.0f}"
        report = rs.find_report(code=report_code)
        for receiver in receivers:
            row = {
                "id": rs.next_id(self.MODULE),
                "分发批次": batch_id,
                "报告编码": report_code,
                "报告ID": report.get("id") if report else None,
                "接收方": receiver,
                "分发渠道": "邮件",
                "送达状态": "已登记",
                "status": "排队中",
                "投递阶段": "已登记",
                "pending": True,
                "abnormal": False,
                "登记时间": rs.now_iso(),
            }
            rs.normalize_distribution_shape(row)
            rows.append(row)
        return {"ok": True, "message": f"广播批次 {batch_id} 已登记 {len(receivers)} 个接收方"}

    def list_delivered(self, report_code: str, report_version: Any = None) -> list[dict[str, Any]]:
        """列出报告的全部签收记录，可按实际版次过滤。"""
        result = []
        for row in store.rows(self.MODULE):
            if row.get("报告编码") != report_code:
                continue
            detailed = rs.reconcile_distribution(row)
            for voucher in detailed.get("签收凭证", []):
                if report_version and not rs.version_matches(voucher, report_version):
                    continue
                result.append(
                    {
                        "分发批次": row.get("分发批次", ""),
                        "接收方": voucher.get("接收方", row.get("接收方", "")),
                        "送达时间": voucher.get("签收时间", row.get("送达时间", "")),
                        "报告版次": voucher.get("报告版次", ""),
                        "版次指纹": voucher.get("版次指纹", ""),
                        "回执编号": voucher.get("回执编号", ""),
                    }
                )
        return result

    def sync_receipt_to_archive(self, report_code: str) -> dict[str, Any]:
        """把按版次固化的送达回执同步到实验归档库。"""
        delivered = self.list_delivered(report_code)
        if not delivered:
            return {"ok": False, "message": "报告无签收记录"}
        archive_rows = store.rows("exp_archive")
        for row in archive_rows:
            if report_code in str(row.get("归档位置", "")):
                by_version: dict[str, list[str]] = {}
                for item in delivered:
                    by_version.setdefault(str(item.get("报告版次", "")), []).append(str(item.get("接收方", "")))
                detail = "；".join(f"{version} 送达 {len(set(receivers))} 方" for version, receivers in by_version.items())
                row["结论摘要"] = f"{row.get('结论摘要', '')}；{detail}"
                row["pending"] = True
        return {"ok": True, "message": f"归档摘要已更新签收数 {len(delivered)}"}

    def trace_receipt(
        self,
        receipt_selector: Any = None,
        report_version: Any = None,
        report_code: Any = None,
    ) -> dict[str, Any]:
        """跨分发记录按回执编号或报告版次追回实际投递明细。"""
        if isinstance(receipt_selector, dict):
            options = self._options(receipt_selector)
            receipt_selector = rs.first_value(options, ("回执编号", "渠道回执号", "receipt_id"), "")
            report_version = report_version or rs.first_value(options, rs.VERSION_SELECTOR_KEYS, "")
            report_code = report_code or options.get("报告编码")
        records: list[dict[str, Any]] = []
        for row in store.rows(self.MODULE):
            detailed = self.get_entry(int(row.get("id", 0)))
            if detailed is None:
                continue
            if report_code and str(detailed.get("报告编码", "")) != str(report_code):
                continue
            if report_version:
                actual = detailed.get("实际报告版次", "")
                if str(actual) != str(report_version) and rs.parse_version_no(actual) != rs.parse_version_no(report_version):
                    continue
            if receipt_selector:
                receipt_ids = set()
                for item in [*detailed.get("回执记录", []), *detailed.get("签收凭证", [])]:
                    if isinstance(item, dict):
                        receipt_ids.update(str(item.get(key, "")) for key in ("回执编号", "渠道回执号", "receipt_id"))
                if str(receipt_selector) not in receipt_ids:
                    continue
            records.append(detailed)
        return {"ok": bool(records), "message": f"追回 {len(records)} 笔实际分发记录", "records": records}

    # 常见英文/近义方法名别名，便于不同调用方按领域语言接入。
    def claim_version(self, entry_id: int, options: dict[str, Any] | None = None):
        return self.claim_report(entry_id, options)

    def pickup_report(self, entry_id: int, options: dict[str, Any] | None = None):
        return self.claim_report(entry_id, options)

    def resume_send(self, entry_id: int, options: dict[str, Any] | None = None):
        return self.resume_dispatch(entry_id, options)

    def continue_dispatch(self, entry_id: int, options: dict[str, Any] | None = None):
        return self.resume_dispatch(entry_id, options)

    def acknowledge_receipt(self, entry_id: int, options: dict[str, Any] | None = None):
        return self.collect_receipt(entry_id, options)

    def confirm_delivery(self, entry_id: int, options: dict[str, Any] | None = None):
        return self.collect_receipt(entry_id, options)

    def get_delivery_detail(self, entry_id: int, options: dict[str, Any] | None = None):
        return self.open_delivery(entry_id, options)


service = ReportDistService()
