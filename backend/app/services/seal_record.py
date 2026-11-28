"""封签登记领域服务：每次签封都留痕，换封后仍能查到原封与新封的签封顺序。

箱号登记只保留「当前封条」，换封会把旧封覆盖掉。这里把首次签封和补报换封
都作为独立记录保存，交付凭证再引用其中具体一次签封。
"""
from __future__ import annotations

from typing import Any

from app.services import handover
from app.services.base import BaseModuleService
from app.store import store


class SealRecordService(BaseModuleService):
    MODULE = "seal_record"
    ENTITY = "封签"
    OPERATION_TERM = "确认签封"
    LIST_FIELDS = ["箱号", "航次编号", "封条编号", "签封类型", "签封人员", "签封时间", "换封原因", "备注说明"]
    REQUIRED_FIELDS = ["箱号", "航次编号", "封条编号"]
    STATUS_ORDER = ["草稿", "待确认", "已签封", "已作废"]
    ACTION_RULES = {"确认签封": "已签封", "退回待确认": "待确认", "作废封条": "已作废"}
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]] | tuple[dict[str, Any] | None, str]:
        box = handover.normalize(values.get("箱号"))
        voyage_id = values.get("航次编号", "")
        seal_no = handover.normalize(values.get("封条编号"))

        container = handover.container_row(box, voyage_id)
        if container is None:
            return None, f"封签登记失败：箱号 {box} 未在航次 {voyage_id} 登记"

        if seal_no:
            for row in handover.seal_rows(box, voyage_id):
                if handover.normalize(row.get("封条编号")) == seal_no and row.get("status") != handover.SEAL_VOID:
                    return None, f"封签登记失败：封条 {seal_no} 已在该箱本航段登记"

        seal_type = handover.normalize(values.get("签封类型"))
        if not seal_type:
            has_confirmed = any(
                row.get("status") == handover.SEAL_CONFIRMED
                for row in handover.seal_rows(box, voyage_id)
            )
            seal_type = "补报换封" if has_confirmed else "首次签封"
            values = {**values, "签封类型": seal_type}

        entry, missing = super().create_entry(values)
        if entry is None:
            return None, missing

        # 新补报的封条一律先待确认，不能直接覆盖当前有效封条。
        entry["status"] = "待确认"
        entry["pending"] = True
        entry["abnormal"] = False
        self._sync(box, voyage_id)
        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        box = handover.normalize(entry.get("箱号"))
        voyage_id = entry.get("航次编号")
        seal_no = handover.normalize(entry.get("封条编号"))

        if action == "确认签封":
            if entry.get("status") == handover.SEAL_VOID:
                return None, f"确认失败：封条 {seal_no} 已作废，不能确认"
            newer = handover.newer_confirmed_seal(entry)
            if newer is not None:
                return None, (
                    f"确认失败：封条 {seal_no} 之后已有更新的封条 "
                    f"{newer.get('封条编号')} 签封，不能回退确认"
                )
            entry["status"] = handover.SEAL_CONFIRMED
            entry["pending"] = False
            entry["abnormal"] = False
            container = handover.container_row(box, voyage_id)
            if container is not None:
                container["封条编号"] = seal_no
                # 已交付的箱不因换封回退业务状态，交付凭证仍锁存当时实际封条。
                if container.get("status") != "已交付":
                    container["status"] = "已签封"
                    container["pending"] = False
                    container["abnormal"] = False
            self._sync(box, voyage_id)
            return entry, f"封条 {seal_no} 已签封，箱号 {box} 本航段封签历史已留存"

        if action == "作废封条":
            entry["status"] = handover.SEAL_VOID
            entry["pending"] = False
            entry["abnormal"] = False
            container = handover.container_row(box, voyage_id)
            if container is not None and handover.normalize(container.get("封条编号")) == seal_no:
                latest = handover.latest_confirmed_seal(box, voyage_id)
                if latest is not None and latest.get("id") != entry.get("id"):
                    container["封条编号"] = latest.get("封条编号")
                elif container.get("status") != "已交付":
                    container["status"] = "待签封"
                    container["pending"] = True
            self._sync(box, voyage_id)
            return entry, f"封条 {seal_no} 已作废"

        if action == "退回待确认":
            if entry.get("status") == handover.SEAL_CONFIRMED:
                newer = handover.newer_confirmed_seal(entry)
                if newer is None:
                    return None, f"退回失败：封条 {seal_no} 已是本航段当前有效封条"
            entry["status"] = "待确认"
            entry["pending"] = True
            entry["abnormal"] = False
            self._sync(box, voyage_id)
            return entry, f"封条 {seal_no} 已退回待确认"

        return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

    def list_entries(self, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        rows, total = super().list_entries(**kwargs)
        for row in rows:
            latest = handover.latest_confirmed_seal(
                handover.normalize(row.get("箱号")), row.get("航次编号"))
            row["当前封条"] = "是" if latest is not None and latest.get("id") == row.get("id") else "否"
        return rows, total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = super().get_entry(entry_id)
        if entry is not None:
            latest = handover.latest_confirmed_seal(
                handover.normalize(entry.get("箱号")), entry.get("航次编号"))
            entry["当前封条"] = "是" if latest is not None and latest.get("id") == entry.get("id") else "否"
        return entry

    @staticmethod
    def _sync(box: str, voyage_id: Any) -> None:
        handover.sync_delivery_states(box, voyage_id)
