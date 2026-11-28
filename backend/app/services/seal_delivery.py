"""封签交付凭证领域服务：把收货方的交付申请绑定到具体一次签封。

一笔凭证只认一个箱号 + 一个航段 + 一次签封；换封后用「换封更正」把凭证
改到新封上，原申请则回到待换封复核。交接资格统一走 handover 模块，
箱号登记和舱单编制读到的是同一个结论。
"""
from __future__ import annotations

from typing import Any

from app.services import handover
from app.services.base import BaseModuleService
from app.store import store


class SealDeliveryService(BaseModuleService):
    MODULE = "seal_delivery"
    ENTITY = "封签交付凭证"
    OPERATION_TERM = "确认交付"
    LIST_FIELDS = [
        "凭证编号", "箱号", "航次编号", "舱单编号", "封条编号",
        "实际封条编号", "收货方", "交付方式", "申请时间", "备注说明",
    ]
    REQUIRED_FIELDS = ["箱号", "航次编号", "舱单编号", "封条编号", "收货方"]
    STATUS_ORDER = ["草稿", "待交接", "待新封确认", "待换封复核", "已交付", "已作废"]
    ACTION_RULES = {
        "提交交付": "待交接",
        "确认交付": "已交付",
        "换封更正": "待交接",
        "撤回申请": "已作废",
    }
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]] | tuple[dict[str, Any] | None, str]:
        if not handover.normalize(values.get("凭证编号")):
            rows = store.rows(self.MODULE)
            next_id = max((int(row.get("id", 0)) for row in rows), default=0) + 1
            values = {**values, "凭证编号": f"SD-{next_id:04d}"}

        entry, missing = super().create_entry(values)
        if entry is None:
            return None, missing

        box = handover.normalize(entry.get("箱号"))
        voyage_id = entry.get("航次编号")
        seal_no = handover.normalize(entry.get("封条编号"))
        # 实际封条只在确认交付时锁存，登记阶段不允许预填。
        entry["实际封条编号"] = ""

        if handover.container_row(box, voyage_id) is None:
            rows = store.rows(self.MODULE)
            rows.remove(entry)
            return None, f"交付办理失败：箱号 {box} 未在航次 {voyage_id} 登记"

        # 同一箱在本航段只可产生一个有效交付：先挡住重复申请，再核对舱单。
        existing = handover.active_delivery(box, voyage_id)
        if existing is not None:
            rows = store.rows(self.MODULE)
            rows.remove(entry)
            return None, (
                f"交付办理失败：同一箱在本航段已有有效交付凭证 #{existing.get('id')}"
                f"（{existing.get('status')}，封条 {existing.get('封条编号')}），不能重复产生交付"
            )

        manifest = handover.resolve_manifest(entry.get("舱单编号"))
        if manifest is None:
            rows = store.rows(self.MODULE)
            rows.remove(entry)
            return None, f"交付办理失败：舱单 {entry.get('舱单编号')} 不存在"
        if not handover._same(manifest.get("航次编号"), voyage_id):
            rows = store.rows(self.MODULE)
            rows.remove(entry)
            return None, (
                f"交付办理失败：舱单 {manifest.get('id')} 属于航次 "
                f"{manifest.get('航次编号')}，与本箱航段 {voyage_id} 不一致"
            )
        if manifest.get("status") == "已归档":
            rows = store.rows(self.MODULE)
            rows.remove(entry)
            return None, "交付办理失败：舱单已归档，不能再提交交付"

        seal = handover.seal_by_no(box, voyage_id, seal_no)
        if seal is None:
            rows = store.rows(self.MODULE)
            rows.remove(entry)
            return None, (
                f"交付办理失败：封条 {seal_no} 与箱号 {box} 在本航段没有签封关联"
            )

        verdict = handover.handover_eligibility(entry)
        if verdict["decision"] == "重复交付":
            rows = store.rows(self.MODULE)
            rows.remove(entry)
            return None, f"交付办理失败：{verdict['reason']}"

        entry["status"] = self._status_from(verdict)
        entry["pending"] = True
        entry["abnormal"] = verdict["decision"] in (
            handover.DELIVERY_WAIT_SEAL, handover.DELIVERY_RECHECK)
        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        if action not in self.ACTION_RULES:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        if action == "提交交付":
            return self._submit(entry)
        if action == "确认交付":
            if entry.get("status") == handover.DELIVERY_DONE:
                return entry, "凭证已确认交付，无需重复操作"
            return handover.confirm_delivery(entry)
        if action == "换封更正":
            return self._rekey(entry)
        if action == "撤回申请":
            if entry.get("status") == handover.DELIVERY_DONE:
                return None, "撤回失败：交付已确认，凭证按当时实际封条留存，不能撤回"
            entry["status"] = handover.DELIVERY_VOID
            entry["pending"] = False
            entry["abnormal"] = False
            return entry, f"封签交付凭证 #{entry.get('id')} 已撤回作废"
        return None, "未知动作"

    def _submit(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        if entry.get("status") in (handover.DELIVERY_DONE, handover.DELIVERY_VOID):
            return None, "提交失败：已交付或已作废的凭证不能重新提交"
        verdict = handover.handover_eligibility(entry)
        if verdict["decision"] == "重复交付":
            return None, f"提交失败：{verdict['reason']}"
        entry["status"] = self._status_from(verdict)
        entry["pending"] = entry["status"] != handover.DELIVERY_DONE
        entry["abnormal"] = verdict["decision"] in (
            handover.DELIVERY_WAIT_SEAL, handover.DELIVERY_RECHECK)
        return entry, verdict["reason"]

    def _rekey(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        if entry.get("status") == handover.DELIVERY_DONE:
            return None, "更正失败：交付已确认，凭证按当时实际封条留存，不能改写"
        if entry.get("status") == handover.DELIVERY_VOID:
            return None, "更正失败：凭证已作废"

        box = handover.normalize(entry.get("箱号"))
        voyage_id = entry.get("航次编号")
        latest = handover.latest_confirmed_seal(box, voyage_id)
        if latest is None:
            return None, "更正失败：本航段没有已签封的封条可更正"
        if handover.normalize(entry.get("封条编号")) == handover.normalize(latest.get("封条编号")):
            return None, f"更正失败：凭证已引用当前封条 {latest.get('封条编号')}"

        pending_newer = handover.newer_unconfirmed_seal(latest)
        if pending_newer is not None:
            return None, (
                f"更正失败：新封条 {pending_newer.get('封条编号')} 尚未确认，请等新封确认后再更正"
            )

        old_seal = entry.get("封条编号")
        entry["封条编号"] = latest.get("封条编号")
        note = handover.normalize(entry.get("备注说明"))
        entry["备注说明"] = f"{note}（由 {old_seal} 换封更正）" if note else f"由 {old_seal} 换封更正"

        verdict = handover.handover_eligibility(entry)
        entry["status"] = self._status_from(verdict)
        entry["pending"] = entry["status"] != handover.DELIVERY_DONE
        entry["abnormal"] = verdict["decision"] in (
            handover.DELIVERY_WAIT_SEAL, handover.DELIVERY_RECHECK)
        return entry, f"已按新封 {latest.get('封条编号')} 更正交付凭证：{verdict['reason']}"

    @staticmethod
    def _status_from(verdict: dict[str, Any]) -> str:
        if verdict["eligible"]:
            return handover.DELIVERY_READY
        if verdict["decision"] == handover.DELIVERY_WAIT_SEAL:
            return handover.DELIVERY_WAIT_SEAL
        if verdict["decision"] == handover.DELIVERY_RECHECK:
            return handover.DELIVERY_RECHECK
        return handover.DELIVERY_DRAFT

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
        verdict = handover.handover_eligibility(row)
        row["交接资格"] = verdict["decision"]
        row["交接说明"] = verdict["reason"]
        # 只有已确认交付的凭证才锁存实际封条，未交付时保持为空。
        if row.get("status") == handover.DELIVERY_DONE and not handover.normalize(row.get("实际封条编号")):
            row["实际封条编号"] = verdict.get("actual_seal") or row.get("封条编号", "")
