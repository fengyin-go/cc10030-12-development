"""舱单编制领域服务：货物→舱单→幂等，并在实际交接时核对箱号与封签交付凭证。"""
from __future__ import annotations

from typing import Any

from app.services import handover
from app.services.base import BaseModuleService
from app.services.cross_module import (
    all_cargo_loaded_for_voyage,
    duplicate_manifest_check,
    voyage_exists,
)


class ManifestService(BaseModuleService):
    MODULE = "manifest"
    ENTITY = "舱单"
    OPERATION_TERM = "签发舱单"
    LIST_FIELDS = ["航次编号", "货物清单", "箱号清单", "托运方汇总", "件数合计", "吨位合计", "编制日期", "签发人员", "备注说明"]
    REQUIRED_FIELDS = ["航次编号", "货物清单", "托运方汇总"]
    STATUS_ORDER = ["草稿", "待签发", "已签发", "已归档"]
    ACTION_RULES = {"签发舱单": "已签发", "退回修正": "草稿", "归档舱单": "已归档"}
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]] | tuple[dict[str, Any] | None, str]:
        # 基础必填校验
        entry, missing = super().create_entry(values)
        if entry is None:
            return None, missing

        # 跨模块校验：航次必须存在
        voyage_id = values.get("航次编号", "")
        if voyage_id:
            ok, msg = voyage_exists(voyage_id)
            if not ok:
                return None, f"舱单编制失败：{msg}"

        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        # 实际交接核对：舱单上的每个箱号都必须能凭封签交付凭证确认封条。
        if action == "签发舱单":
            ok, problems, details = handover.manifest_handover_check(entry)
            if not ok:
                return None, f"签发失败：{'；'.join(problems)}"
        if action == "归档舱单":
            ok, problems, _ = handover.manifest_handover_check(entry)
            if not ok:
                return None, f"归档失败：{'；'.join(problems)}"

        # 幂等校验：重复签认同一舱单不重复更新
        if action == "签发舱单":
            voyage_id = entry.get("航次编号", "")
            if voyage_id:
                ok, msg = duplicate_manifest_check(voyage_id)
                if not ok:
                    if entry.get("status") == "已签发":
                        return entry, "舱单已签发，无需重复操作"
                    return None, f"签发失败：{msg}"

                has_loaded, loaded_cargo = all_cargo_loaded_for_voyage(voyage_id)
                if not has_loaded:
                    return None, f"签发失败：航次 {voyage_id} 没有已装载货物"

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
        ok, problems, details = handover.manifest_handover_check(row)
        row["交接核对"] = "可交接" if ok else "待核对"
        row["交接说明"] = handover.manifest_handover_summary(row)
        row["箱号核对"] = details
