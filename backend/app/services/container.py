"""集装箱领域服务：箱号登记不再只给「当前状态」，还要给出封签历史与交付资格。

换封后箱号登记的当前封条会被新封覆盖，单看当前状态无法说明实际交接用
的是哪一次签封。这里补上封签历史、交付凭证和统一口径的交接资格。
"""
from __future__ import annotations

from typing import Any

from app.services import handover
from app.services.base import BaseModuleService
from app.store import store


class ContainerService(BaseModuleService):
    MODULE = "container"
    ENTITY = "集装箱"
    OPERATION_TERM = "确认签封"
    LIST_FIELDS = ["箱号", "箱型尺寸", "封条编号", "装载航次", "装卸港口", "货主名称", "温度要求", "备注说明"]
    REQUIRED_FIELDS = ["箱号", "箱型尺寸", "封条编号"]
    STATUS_ORDER = ["草稿", "待签封", "已签封", "已交付"]
    ACTION_RULES = {"确认签封": "已签封", "标记异常": "待签封", "确认交付": "已交付"}
    NEGATIVE_ACTIONS = []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        box = handover.normalize(entry.get("箱号"))
        voyage_id = entry.get("装载航次")

        if action == "确认签封":
            seal = handover.seal_by_no(box, voyage_id, entry.get("封条编号"))
            if seal is not None and seal.get("status") == handover.SEAL_PENDING:
                return None, (
                    f"签封失败：封条 {entry.get('封条编号')} 已在封签登记中待确认，"
                    "请先在封签登记完成确认"
                )
            return super().run_action(entry_id, action)

        if action == "确认交付":
            # 箱号登记页不直接放行，必须凭本航段唯一的有效交付凭证办理。
            verdict = handover.container_handover_verdict(box, voyage_id)
            if not verdict.get("eligible"):
                return None, f"交付失败：{verdict.get('reason')}"
            delivery = store.find("seal_delivery", int(verdict.get("delivery_id") or 0))
            if delivery is None:
                return None, "交付失败：未找到对应的封签交付凭证"
            if delivery.get("status") == handover.DELIVERY_DONE:
                return entry, "该箱在本航段已确认交付，无需重复操作"
            return handover.confirm_delivery(delivery)

        return super().run_action(entry_id, action)

    def list_entries(self, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        rows, total = super().list_entries(**kwargs)
        for row in rows:
            self._decorate(row)
        return rows, total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = super().get_entry(entry_id)
        if entry is not None:
            self._decorate(entry)
        return entry

    @staticmethod
    def _decorate(row: dict[str, Any]) -> None:
        box = handover.normalize(row.get("箱号"))
        voyage_id = row.get("装载航次")
        verdict = handover.container_handover_verdict(box, voyage_id)
        row["封签历史"] = handover.seal_history_summary(box, voyage_id)
        row["交付凭证"] = handover.delivery_summary(box, voyage_id)
        row["交接资格"] = verdict.get("decision", "")
        row["交接说明"] = verdict.get("reason", "")
        row["当前交付封条"] = verdict.get("actual_seal") or ""
