"""报告生成器领域服务：管理实验分析报告的模板编排、版次固化、生成重试与补跑。

数据链路位置：报告生产层，消费归因分析与显著性检验的结论数据。每次成功补跑
都会生成新的不可变版次；分发记录领取版次后保存自己的内容和依据快照，因此
报告当前版次继续前进也不会改写已经发出的回执。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.services.base import BaseModuleService
from app.services import report_support as rs
from app.store import store


class ReportGenService(BaseModuleService):
    MODULE = "report_gen"
    ENTITY = "分析报告"
    OPERATION_TERM = "校验"
    LIST_FIELDS = ["报告编码", "实验编码", "报告模板", "数据窗口", "生成状态", "报告版次"]
    REQUIRED_FIELDS = ["报告编码", "实验编码", "报告模板"]
    STATUS_ORDER = ["排队中", "生成中", "已完成", "生成失败"]
    ACTION_RULES = {"开始生成": "生成中", "重试生成": "生成失败"}
    NEGATIVE_ACTIONS = []

    ACTION_HANDLERS = {
        "开始生成": "generate_report",
        "generate": "generate_report",
        "generate_report": "generate_report",
        "重试生成": "retry_or_rerun",
        "retry_generation": "retry_or_rerun",
        "retry_or_rerun": "retry_or_rerun",
        "重试失败报告": "retry_failed",
        "retry_failed": "retry_failed",
        "补跑生成": "rerun_completed",
        "补跑": "rerun_completed",
        "重新生成": "rerun_completed",
        "rerun": "rerun_completed",
        "rerun_generation": "rerun_completed",
        "regenerate": "rerun_completed",
        "核对版本回执": "reconcile_action",
        "核对版本及签收": "reconcile_action",
        "刷新核对": "reconcile_action",
        "刷新": "reconcile_action",
        "核对版次回执": "reconcile_action",
        "reconcile": "reconcile_action",
        "trace_receipt": "reconcile_action",
        "发起新派送": "create_delivery",
        "发起派送": "create_delivery",
        "新派送": "create_delivery",
        "new_delivery": "create_delivery",
    }

    # ---- 查询与登记 ----

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super().create_entry(values)
        if entry is not None:
            entry.setdefault("版次列表", entry.get("versions") if isinstance(entry.get("versions"), list) else [])
            entry.setdefault("versions", entry["版次列表"])
            entry.setdefault("补跑记录", [])
            entry.setdefault("持久化核对", {})
            entry.setdefault("当前版次号", 0)
            rs.normalize_report_versions(entry)
        return entry, missing

    def list_entries(self, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        items, total = super().list_entries(**kwargs)
        for item in items:
            rs.reconcile_report(item)
        return items, total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = super().get_entry(entry_id)
        return rs.reconcile_report(entry) if entry is not None else None

    def execute_action(
        self, entry_id: int, action: str, context: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        handler_name = self.ACTION_HANDLERS.get(action)
        if handler_name is None:
            return super().execute_action(entry_id, action, context)
        handler = getattr(self, handler_name)
        result = handler(entry_id, context or {})
        result.setdefault("ok", True)
        result.setdefault("message", "操作完成")
        result.setdefault("entry", store.find(self.MODULE, entry_id))
        return result

    def run_action(
        self, entry_id: int, action: str, context: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        if action in self.ACTION_HANDLERS:
            result = self.execute_action(entry_id, action, context)
            entry = result.get("entry") if result.get("ok") else None
            return entry, str(result.get("message", ""))
        return super().run_action(entry_id, action, context)

    # ---- 版次生成与补跑 ----

    def _step(self, name: str, status: str, message: str = "") -> dict[str, Any]:
        return {"步骤": name, "状态": status, "说明": message, "时间": rs.now_iso()}

    def _execute_generation(
        self, entry_id: int, trigger: str, options: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        with rs.STATE_LOCK:
            return self._execute_generation_locked(entry_id, trigger, options)

    def _execute_generation_locked(
        self, entry_id: int, trigger: str, options: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        options = options or {}
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return {"ok": False, "message": "报告不存在"}

        rs.normalize_report_versions(entry)
        run_id = f"RUN-{entry_id}-{rs.next_id('report_gen')}-{datetime.now(timezone.utc).timestamp():.0f}"
        steps = [
            self._step("核对持久化版本与签收", "进行中"),
            self._step("锁定同批确认检验与归因", "待执行"),
            self._step("生成新版内容", "待执行"),
            self._step("持久化报告版次", "待执行"),
            self._step("凭版次回执核对分发", "待执行"),
        ]
        run = {
            "补跑编号": run_id,
            "触发方式": trigger,
            "开始时间": rs.now_iso(),
            "结束时间": "",
            "当前步骤": steps[0]["步骤"],
            "补跑状态": "进行中",
            "步骤列表": steps,
        }
        entry.setdefault("补跑记录", []).append(run)
        entry["补跑状态"] = "核对持久化版本与签收中"
        entry["补跑当前步骤"] = steps[0]["步骤"]

        before_check = rs.reconcile_report(entry)
        check = before_check.get("持久化核对", {})
        steps[0]["状态"] = "已完成" if check.get("ok", True) else "存在不一致"
        steps[0]["说明"] = (
            f"已持久化 {check.get('持久化版次数', 0)} 版、凭证 {check.get('签收凭证数', 0)} 份"
            + (f"；不一致：{'；'.join(check.get('不一致项', []))}" if check.get("不一致项") else "")
        )

        steps[1]["状态"] = "进行中"
        run["当前步骤"] = steps[1]["步骤"]
        entry["补跑当前步骤"] = steps[1]["步骤"]
        frozen = rs.freeze_conclusions(entry, options)
        if not frozen.get("ok"):
            steps[1]["状态"] = "失败"
            steps[1]["说明"] = frozen.get("message", "结论批次校验失败")
            run["补跑状态"] = "失败"
            run["当前步骤"] = steps[1]["步骤"]
            run["结束时间"] = rs.now_iso()
            entry["status"] = "生成失败"
            entry["生成状态"] = "生成失败"
            entry["pending"] = True
            entry["abnormal"] = True
            entry["失败原因"] = frozen.get("message")
            entry["补跑状态"] = "生成失败"
            entry["补跑当前步骤"] = steps[1]["步骤"]
            return {"ok": False, "message": frozen["message"], "entry": entry}

        steps[1]["状态"] = "已完成"
        steps[1]["说明"] = frozen["basis"]["采用依据"]

        steps[2]["状态"] = "进行中"
        run["当前步骤"] = steps[2]["步骤"]
        content = rs.build_report_content(entry, frozen)
        next_no = max((int(v.get("版次号", 0) or 0) for v in entry["版次列表"]), default=0) + 1
        identity = rs.version_identity(entry, next_no)
        fingerprint = rs.stable_digest({"identity": identity, "content": content, "basis": frozen["basis"]})
        version = {
            **identity,
            "版次状态": "已生成",
            "status": "已完成",
            "生成触发": trigger,
            "生成时间": rs.now_iso(),
            "内容": content,
            "内容快照": content["摘要"],
            "版次指纹": fingerprint,
            "检验结果": frozen["tests"],
            "归因结果": frozen["attrs"],
            "采用依据": frozen["basis"]["采用依据"],
            "采用依据对象": frozen["basis"],
            "结论确认批次": frozen["batch"],
            "immutable": True,
            "可分发": True,
            "可新领取": True,
            "可续发": True,
        }
        steps[2]["状态"] = "已完成"

        steps[3]["状态"] = "进行中"
        run["当前步骤"] = steps[3]["步骤"]
        entry["版次列表"].append(version)
        entry["versions"] = entry["版次列表"]
        entry.update(
            {
                "status": "已完成",
                "生成状态": "已完成",
                "pending": False,
                "abnormal": False,
                "失败原因": "",
                "当前版次号": next_no,
                "当前版次": identity["版次"],
                "报告版次": identity["报告版次"],
                "current_version": next_no,
                "report_version": identity["报告版次"],
                "结论条数": str(len(frozen["tests"]) + len(frozen["attrs"])),
                "最近生成时间": rs.now_iso(),
                "结论确认批次": frozen["batch"],
            }
        )
        steps[3]["状态"] = "已完成"
        steps[3]["说明"] = f"已持久化不可变版次 {identity['报告版次']}（指纹 {fingerprint}）"

        steps[4]["状态"] = "进行中"
        run["当前步骤"] = steps[4]["步骤"]
        rs.reconcile_report(entry)
        steps[4]["状态"] = "已完成"
        steps[4]["说明"] = f"已核对 {len(entry.get('版次回执', []))} 份签收/在途回执"

        run["补跑状态"] = "已完成"
        run["当前步骤"] = "完成"
        run["结束时间"] = rs.now_iso()
        entry["补跑状态"] = "已完成"
        entry["补跑当前步骤"] = "完成"

        # 保留原有“生成完成后登记分发批次”的行为，但新记录只登记、不冒领内容。
        if options.get("register_delivery", True):
            self._register_default_delivery(entry)

        rs.reconcile_report(entry)
        return {
            "ok": True,
            "message": f"报告已生成新版次 {identity['报告版次']}，并锁定 {frozen['batch']} 同批确认结论",
            "entry": entry,
            "data": {"version": version, "basis": frozen["basis"]},
        }

    def _register_default_delivery(self, entry: dict[str, Any]) -> dict[str, Any]:
        rows = store.rows("report_dist")
        dist_id = rs.next_id("report_dist")
        row = {
            "id": dist_id,
            "分发批次": f"RD-{entry.get('id')}-{datetime.now(timezone.utc).timestamp():.0f}",
            "报告编码": entry.get("报告编码", ""),
            "报告ID": entry.get("id"),
            "接收方": "实验负责人",
            "分发渠道": "站内信",
            "送达状态": "已登记",
            "status": "排队中",
            "投递阶段": "已登记",
            "pending": True,
            "abnormal": False,
            "登记时间": rs.now_iso(),
        }
        rs.normalize_distribution_shape(row)
        rows.append(row)
        return row

    def generate_report(self, entry_id: int, options: dict[str, Any] | None = None) -> dict[str, Any]:
        """聚合检验与归因结论生成报告，完成后登记分发批次。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return {"ok": False, "message": "报告不存在"}
        if entry.get("status") != "排队中" and not (options or {}).get("force"):
            return {"ok": False, "message": "仅排队中报告可生成；已生成报告请使用补跑生成"}
        return self._execute_generation(entry_id, "开始生成", options)

    def retry_or_rerun(self, entry_id: int, options: dict[str, Any] | None = None) -> dict[str, Any]:
        """让原有“重试生成”同时覆盖失败重试和已生成报告补跑。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return {"ok": False, "message": "报告不存在"}
        rs.normalize_report_versions(entry)
        if entry.get("status") == "生成失败":
            result = self.retry_failed(entry_id, options)
            # 服务/API 默认保留旧语义：先回到排队；UI 可显式传 auto_start 一次跑完。
            if result.get("ok") and (options or {}).get("auto_start"):
                return self._execute_generation(entry_id, "重试生成", options)
            return result
        if entry.get("status") in {"已完成", "已生成"} or entry.get("版次列表"):
            return self.rerun_completed(entry_id, options)
        if entry.get("status") == "排队中":
            return self.generate_report(entry_id, options)
        return {"ok": False, "message": "当前报告状态不支持重试/补跑"}

    def retry_failed(self, entry_id: int, options: dict[str, Any] | None = None) -> dict[str, Any]:
        """重试生成失败报告，重新核对同批依赖后回到排队。"""
        options = options or {}
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return {"ok": False, "message": "报告不存在"}
        if entry.get("status") != "生成失败":
            return {"ok": False, "message": "仅生成失败报告可重试；已完成报告可使用补跑生成"}

        rs.reconcile_report(entry)
        frozen = rs.freeze_conclusions(entry, options)
        if not frozen.get("ok"):
            return {"ok": False, "message": f"依赖的同批结论仍未就绪：{frozen.get('message')}"}

        entry["status"] = "排队中"
        entry["生成状态"] = "排队中"
        entry["pending"] = True
        entry["abnormal"] = False
        entry["失败原因"] = ""
        entry["重试次数"] = str(int(entry.get("重试次数", "0") or 0) + 1)
        entry["补跑状态"] = "依赖核对完成，已回到排队"
        entry["补跑当前步骤"] = "锁定同批确认检验与归因"
        if options.get("auto_start"):
            return self._execute_generation(entry_id, "重试后自动生成", options)
        return {"ok": True, "message": f"报告已回到排队（第 {entry['重试次数']} 次重试），可开始生成"}

    def rerun_completed(self, entry_id: int, options: dict[str, Any] | None = None) -> dict[str, Any]:
        """为已生成报告补跑：核对持久化版次/签收，并生成可区分的新版次。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return {"ok": False, "message": "报告不存在"}
        rs.normalize_report_versions(entry)
        completed_like = entry.get("status") in {"已完成", "已生成"} or bool(entry.get("版次列表"))
        if not completed_like and not (options or {}).get("force"):
            return {"ok": False, "message": "报告尚无已生成版次，请先开始生成"}
        return self._execute_generation(entry_id, "补跑生成", options)

    # ---- 回执追回与新派送 ----

    def reconcile_action(self, entry_id: int, options: dict[str, Any] | None = None) -> dict[str, Any]:
        options = options or {}
        entry = self.get_entry(entry_id)
        if entry is None:
            return {"ok": False, "message": "报告不存在"}
        receipt_selector = rs.first_value(options, ("回执编号", "渠道回执号", "receipt_id", "回执ID"), "")
        version_selector = rs.first_value(options, rs.VERSION_SELECTOR_KEYS, "")
        records: list[dict[str, Any]] = []
        for dist in store.rows("report_dist"):
            if str(dist.get("报告编码", "")) != str(entry.get("报告编码", "")):
                continue
            detailed = rs.reconcile_distribution(dist)
            receipt_match = not receipt_selector or any(
                rs.first_value(r, ("回执编号", "渠道回执号", "receipt_id"), "") == receipt_selector
                for r in [*detailed.get("回执记录", []), *detailed.get("签收凭证", [])]
                if isinstance(r, dict)
            )
            version_match = not version_selector or rs.version_matches(
                rs.find_version(entry, version_selector) or {}, version_selector
            ) or str(detailed.get("实际报告版次", "")) == str(version_selector)
            if receipt_match and version_match:
                records.append(detailed)
        entry["最近回执追回"] = {
            "核对时间": rs.now_iso(),
            "回执条件": receipt_selector,
            "版次条件": version_selector,
            "追回数量": len(records),
            "记录": records,
        }
        check = entry.get("持久化核对", {})
        return {
            "ok": bool(check.get("ok", True)),
            "message": f"核对完成：持久化 {check.get('持久化版次数', 0)} 版，追回分发记录 {len(records)} 笔",
            "entry": entry,
            "data": {"records": records, "check": check},
        }

    def create_delivery(self, entry_id: int, options: dict[str, Any] | None = None) -> dict[str, Any]:
        options = options or {}
        report = store.find(self.MODULE, entry_id)
        if report is None:
            return {"ok": False, "message": "报告不存在"}
        receiver = str(rs.first_value(options, ("接收方", "receiver", "recipient"), "")).strip()
        if not receiver:
            return {"ok": False, "message": "发起新派送缺少接收方"}
        rows = store.rows("report_dist")
        dist_id = rs.next_id("report_dist")
        delivery = {
            "id": dist_id,
            "分发批次": options.get("分发批次") or f"RD-NEW-{entry_id}-{datetime.now(timezone.utc).timestamp():.0f}",
            "报告编码": report.get("报告编码", ""),
            "报告ID": report.get("id"),
            "接收方": receiver,
            "分发渠道": options.get("分发渠道") or options.get("channel") or "邮件",
            "送达状态": "已登记",
            "status": "排队中",
            "投递阶段": "已登记",
            "pending": True,
            "abnormal": False,
            "登记时间": rs.now_iso(),
        }
        rs.normalize_distribution_shape(delivery)
        rows.append(delivery)

        # 动作语义是“发起”，因此立即领取当前最新可分发版次并形成在途发送。
        from app.services.report_dist import ReportDistService

        dist_service = ReportDistService()
        dispatch_result = dist_service.dispatch(dist_id, options)
        rs.reconcile_report(report)
        return {
            "ok": bool(dispatch_result.get("ok", True)),
            "message": dispatch_result.get("message", "新派送已发起"),
            "entry": report,
            "delivery": dispatch_result.get("entry") or delivery,
            "data": {"delivery": dispatch_result.get("entry") or delivery},
        }

    def batch_generate(self) -> dict[str, Any]:
        """批量生成全部排队中报告。"""
        queued = [r for r in store.rows(self.MODULE) if r.get("status") == "排队中"]
        done, failed = 0, 0
        for row in queued:
            if self.generate_report(int(row.get("id", 0))).get("ok"):
                done += 1
            else:
                failed += 1
        return {"ok": True, "message": f"批量生成完成：成功 {done}，失败 {failed}"}

    def consume_from_attr_analysis(self, exp_code: str) -> list[dict[str, Any]]:
        """读取归因分析层的因子权重，编排报告归因章节。"""
        return [
            {"贡献因子": r.get("贡献因子", ""), "贡献权重": r.get("贡献权重", "")}
            for r in store.rows("attr_analysis")
            if r.get("实验编码") == exp_code and r.get("status") == "已归因"
        ]

    def consume_from_exp_design(self, exp_code: str) -> dict[str, Any]:
        """读取实验设计层方案信息，写入报告背景章节。"""
        exp = next((r for r in store.rows("exp_design") if r.get("实验编码") == exp_code), None)
        if exp is None:
            return {"ok": False, "message": f"实验方案 {exp_code} 不存在"}
        return {
            "ok": True,
            "实验名称": exp.get("实验名称", ""),
            "分组策略": exp.get("分组策略", ""),
            "状态": exp.get("status", ""),
        }

    def compose_summary(self, entry_id: int) -> dict[str, Any]:
        """合成报告摘要文本，包含显著结论与归因因子数量。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return {"ok": False, "message": "报告不存在"}
        exp_code = str(entry.get("实验编码", ""))
        sig_count = sum(
            1 for r in store.rows("significance_test")
            if r.get("实验编码") == exp_code and r.get("status") == "已检验"
        )
        attr_count = sum(
            1 for r in store.rows("attr_analysis")
            if r.get("实验编码") == exp_code and r.get("status") == "已归因"
        )
        return {
            "ok": True,
            "摘要": f"实验 {exp_code} 共 {sig_count} 条显著结论、{attr_count} 个归因因子",
            "数据窗口": entry.get("数据窗口", ""),
        }

    def archive_finished(self, entry_id: int) -> dict[str, Any]:
        """把完成报告的结论写入实验归档库。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None or entry.get("status") != "已完成":
            return {"ok": False, "message": "仅已完成报告可归档"}
        archive_rows = store.rows("exp_archive")
        archive_rows.append({
            "id": max((int(r.get("id", 0)) for r in archive_rows), default=0) + 1,
            "实验编码": entry.get("实验编码", ""),
            "结束时间": rs.now_iso(),
            "结论摘要": f"报告 {entry.get('报告编码', '')} 当前版次 {entry.get('报告版次', '')}，结论 {entry.get('结论条数', '0')} 条",
            "归档位置": f"report/{entry.get('报告编码', '')}/{entry.get('报告版次', 'v1')}",
            "保留等级": "标准",
            "status": "待归档",
            "pending": True,
            "abnormal": False,
        })
        return {"ok": True, "message": "报告结论已按版次写入归档库"}

    def list_versions(self, entry_id: int) -> dict[str, Any]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return {"ok": False, "message": "报告不存在"}
        return {"ok": True, "current_version": entry.get("当前版次号"), "versions": entry.get("版次列表", [])}

    def retry_generation(self, entry_id: int, options: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.retry_or_rerun(entry_id, options)

    def rerun_generation(self, entry_id: int, options: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.rerun_completed(entry_id, options)

    def trace_receipt(self, receipt_selector: Any = None, report_version: Any = None, report_code: Any = None) -> dict[str, Any]:
        from app.services.report_dist import ReportDistService

        return ReportDistService().trace_receipt(receipt_selector, report_version, report_code or None)


service = ReportGenService()
