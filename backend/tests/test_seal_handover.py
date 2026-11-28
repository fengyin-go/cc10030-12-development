"""换封交付链路测试：S21 已签封→补报 S22→交付凭证与舱单核对共用同一资格判断。"""
from __future__ import annotations

import pytest

from app.seed import SEED_ROWS
from app.services import handover
from app.services.container import ContainerService
from app.services.manifest import ManifestService
from app.services.seal_delivery import SealDeliveryService
from app.services.seal_record import SealRecordService
from app.store import Store, store


BOX = "CTNU-9001"
VOYAGE = "4"


@pytest.fixture()
def fresh_store(monkeypatch):
    """每个用例把单例仓库恢复成种子数据，避免用例之间互相改状态。"""
    fresh = Store()
    monkeypatch.setattr(store, "_tables", fresh._tables)
    return store


def _delivery(store_obj, box=BOX, voyage=VOYAGE, seal="S21", manifest="4"):
    entries = store_obj.rows("seal_delivery")
    return next(
        row for row in entries
        if row.get("箱号") == box and row.get("封条编号") == seal and row.get("航次编号") == voyage
    )


class TestSealHistory:
    def test_new_seal_is_not_confirmed_on_registration(self, fresh_store):
        svc = SealRecordService()
        entry, result = svc.create_entry({
            "箱号": BOX, "航次编号": VOYAGE, "封条编号": "S23",
            "签封人员": "码头理货丙",
        })
        # S23 在 S21/S22 之后，登记只能先进待确认
        assert entry is not None, result
        assert entry["status"] == "待确认"
        assert handover.latest_confirmed_seal(BOX, VOYAGE)["封条编号"] == "S21"

    def test_confirm_seal_keeps_history_and_updates_current(self, fresh_store):
        svc = SealRecordService()
        entry, _ = svc.create_entry({
            "箱号": BOX, "航次编号": VOYAGE, "封条编号": "S23",
        })
        seal = fresh_store.find("seal_record", entry["id"])
        svc.run_action(seal["id"], "确认签封")

        rows = handover.seal_rows(BOX, VOYAGE)
        assert [row["封条编号"] for row in rows] == ["S21", "S22", "S23"]
        container = handover.container_row(BOX, VOYAGE)
        assert container["封条编号"] == "S23"

    def test_confirming_older_seal_after_newer_is_blocked(self, fresh_store):
        svc = SealRecordService()
        s22 = handover.seal_by_no(BOX, VOYAGE, "S22")
        s22["status"] = handover.SEAL_CONFIRMED
        older = handover.seal_by_no(BOX, VOYAGE, "S21")
        entry, msg = svc.run_action(older["id"], "确认签封")
        assert entry is None
        assert "更新的封条" in msg

    def test_seal_must_belong_to_registered_box(self, fresh_store):
        svc = SealRecordService()
        entry, msg = svc.create_entry({
            "箱号": "不存在的箱", "航次编号": VOYAGE, "封条编号": "S99",
        })
        assert entry is None
        assert "未在航次" in msg


class TestPendingSealBlocksHandover:
    def test_old_delivery_waits_for_unconfirmed_new_seal(self, fresh_store):
        # 种子数据：S21 已交付凭证、S22 待确认
        svc = SealDeliveryService()
        delivery = fresh_store.find("seal_delivery", 1)
        verdict = handover.handover_eligibility(delivery)
        assert not verdict["eligible"]
        assert verdict["decision"] == handover.DELIVERY_WAIT_SEAL

        entry, msg = svc.run_action(delivery["id"], "确认交付")
        assert entry is None
        assert "等待新封确认" in msg

    def test_manifest_cannot_use_unconfirmed_seal(self, fresh_store):
        manifest_svc = ManifestService()
        manifest = fresh_store.find("manifest", 4)
        ok, problems, details = handover.manifest_handover_check(manifest)
        assert not ok
        assert any("S22" in item for item in problems)

        entry, msg = manifest_svc.run_action(4, "签发舱单")
        assert entry is None
        assert "等待新封确认" in msg

    def test_confirming_new_seal_reclassifies_original_request(self, fresh_store):
        SealRecordService().run_action(2, "确认签封")
        delivery = fresh_store.find("seal_delivery", 1)
        verdict = handover.handover_eligibility(delivery)
        assert verdict["decision"] == handover.DELIVERY_RECHECK
        assert delivery["status"] == handover.DELIVERY_RECHECK
        # 原始交付仍锁在 S21，不能被悄悄改成 S22
        assert delivery["封条编号"] == "S21"


class TestOriginalVsNewSeal:
    def test_manifest_blocked_until_delivery_rekeyed(self, fresh_store):
        SealRecordService().run_action(2, "确认签封")
        manifest_svc = ManifestService()
        entry, msg = manifest_svc.run_action(4, "签发舱单")
        assert entry is None
        assert "换封更正" in msg or "取代" in msg

    def test_rekey_then_issue_uses_new_seal(self, fresh_store):
        SealRecordService().run_action(2, "确认签封")
        delivery_svc = SealDeliveryService()
        entry, msg = delivery_svc.run_action(1, "换封更正")
        assert entry is not None, msg
        assert entry["封条编号"] == "S22"
        assert entry["status"] == handover.DELIVERY_READY

        manifest_svc = ManifestService()
        result, msg = manifest_svc.run_action(4, "签发舱单")
        assert result is not None, msg
        assert "CTNU-9001(S22)" in manifest_svc.get_entry(4)["交接说明"]

    def test_submit_before_new_seal_lands_in_waiting(self, fresh_store):
        """先提交 S21 交付，再补报 S22，申请应转为等待。"""
        delivery_svc = SealDeliveryService()
        entry, _ = delivery_svc.create_entry({
            "箱号": BOX, "航次编号": VOYAGE, "舱单编号": "4",
            "封条编号": "S21", "收货方": "测试收货方",
        })
        assert entry is not None
        # 补报新封 S22（种子中已存在且待确认）
        verdict = handover.handover_eligibility(entry)
        assert verdict["decision"] == handover.DELIVERY_WAIT_SEAL
        assert entry["status"] == handover.DELIVERY_WAIT_SEAL


class TestSingleValidDelivery:
    def test_second_effective_delivery_is_rejected(self, fresh_store):
        delivery_svc = SealDeliveryService()
        entry, msg = delivery_svc.create_entry({
            "箱号": "CTNU-9002", "航次编号": VOYAGE, "舱单编号": "4",
            "封条编号": "S31", "收货方": "另一收货方",
        })
        assert entry is None
        assert "不能重复产生交付" in msg

    def test_container_delivery_requires_valid_voucher(self, fresh_store):
        container_svc = ContainerService()
        container = handover.container_row("CTNU-9002", VOYAGE)
        # 箱号登记页直接按箱交付必须凭交付凭证
        entry, msg = container_svc.run_action(container["id"], "确认交付")
        assert entry is not None, msg
        assert entry["status"] == handover.DELIVERY_DONE
        assert entry["实际封条编号"] == "S31"

    def test_container_delivery_blocked_when_waiting(self, fresh_store):
        container_svc = ContainerService()
        container = handover.container_row(BOX, VOYAGE)
        entry, msg = container_svc.run_action(container["id"], "确认交付")
        assert entry is None
        assert "新封" in msg

    def test_after_delivery_no_second_voucher(self, fresh_store):
        container_svc = ContainerService()
        container = handover.container_row("CTNU-9003", VOYAGE)
        entry, msg = container_svc.run_action(container["id"], "确认交付")
        assert entry is not None, msg
        delivery_svc = SealDeliveryService()
        entry2, msg2 = delivery_svc.create_entry({
            "箱号": "CTNU-9003", "航次编号": VOYAGE, "舱单编号": "5",
            "封条编号": "S24", "收货方": "重复收货方",
        })
        assert entry2 is None
        assert "不能重复产生交付" in msg2


class TestConfirmedDeliveryHistory:
    def test_confirmed_delivery_keeps_actual_seal_after_reseal(self, fresh_store):
        # CTNU-9003：按 S23 交付后又补报 S24，凭证仍按 S23 查阅
        delivery = fresh_store.find("seal_delivery", 3)
        verdict = handover.handover_eligibility(delivery)
        assert verdict["eligible"]
        assert verdict["actual_seal"] == "S23"

        manifest = fresh_store.find("manifest", 5)
        ok, problems, details = handover.manifest_handover_check(manifest)
        assert ok, problems
        assert details[0]["封条编号"] == "S23"
        assert details[0]["箱号"] == "CTNU-9003"

    def test_confirmed_delivery_cannot_be_rekeyed(self, fresh_store):
        svc = SealDeliveryService()
        entry, msg = svc.run_action(3, "换封更正")
        assert entry is None
        assert "留存" in msg

    def test_confirmed_delivery_cannot_be_withdrawn(self, fresh_store):
        svc = SealDeliveryService()
        entry, msg = svc.run_action(3, "撤回申请")
        assert entry is None
        assert "不能撤回" in msg


class TestCrossPageConsistency:
    def test_container_page_and_manifest_share_verdict(self, fresh_store):
        SealRecordService().run_action(2, "确认签封")
        # 原申请已过期：两个页面都必须拒绝
        container_verdict = handover.container_handover_verdict(BOX, VOYAGE)
        manifest = fresh_store.find("manifest", 4)
        ok, _, _ = handover.manifest_handover_check(manifest)
        assert container_verdict["decision"] == handover.DELIVERY_RECHECK
        assert not ok

        SealDeliveryService().run_action(1, "换封更正")
        container_verdict = handover.container_handover_verdict(BOX, VOYAGE)
        ok, _, _ = handover.manifest_handover_check(manifest)
        assert container_verdict["eligible"]
        assert ok

    def test_manifest_from_other_voyage_is_rejected(self, fresh_store):
        svc = SealDeliveryService()
        # 舱单 3 属于 MANI-0003，不属于航次 4；用还没有有效交付的 CTNU-9001
        entry, msg = svc.create_entry({
            "箱号": BOX, "航次编号": VOYAGE, "舱单编号": "3",
            "封条编号": "S21", "收货方": "错单收货方",
        })
        assert entry is None
        assert "不一致" in msg

    def test_seal_from_other_voyage_is_rejected(self, fresh_store):
        svc = SealDeliveryService()
        entry, msg = svc.create_entry({
            "箱号": BOX, "航次编号": VOYAGE, "舱单编号": "4",
            "封条编号": "不存在的封条", "收货方": "测试收货方",
        })
        assert entry is None
        assert "没有签封关联" in msg
