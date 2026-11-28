"""封签交接领域逻辑：签封历史、封签交付凭证、交接资格与舱单核对。

集装箱在箱号登记里只保留「当前封条」，换封后谁都无法说明实际交接用的是
哪一次签封。本模块把每一次签封都留成历史记录，并让封签交付凭证引用具体的
一次签封；箱号登记和舱单编制都调用同一套交接资格判断，避免两个页面各算一套。
"""
from __future__ import annotations

from datetime import date
from typing import Any

from app.store import store

# 交付凭证状态
DELIVERY_DRAFT = "草稿"
DELIVERY_READY = "待交接"
DELIVERY_WAIT_SEAL = "待新封确认"
DELIVERY_RECHECK = "待换封复核"
DELIVERY_DONE = "已交付"
DELIVERY_VOID = "已作废"

# 会占用「本航段有效交付」名额的状态
EFFECTIVE_DELIVERY_STATUSES = {DELIVERY_READY, DELIVERY_DONE}

SEAL_DRAFT = "草稿"
SEAL_PENDING = "待确认"
SEAL_CONFIRMED = "已签封"
SEAL_VOID = "已作废"


def normalize(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _same(left: Any, right: Any) -> bool:
    return normalize(left) == normalize(right)


def parse_box_list(value: Any) -> list[str]:
    """把「箱号清单」拆成箱号列表，支持逗号、顿号、分号和空白。"""
    text = normalize(value)
    if not text:
        return []
    for separator in ("，", ",", "；", ";", "、", "\n", "\t", " "):
        text = text.replace(separator, "|")
    return [part.strip() for part in text.split("|") if part.strip()]


def container_rows(container_no: str, voyage_id: Any | None = None) -> list[dict[str, Any]]:
    """按箱号查集装箱登记；传航次时只取本航段的箱子。"""
    rows = [
        row for row in store.rows("container")
        if _same(row.get("箱号"), container_no)
    ]
    if voyage_id is not None:
        rows = [row for row in rows if _same(row.get("装载航次"), voyage_id)]
    return rows


def container_row(container_no: str, voyage_id: Any | None = None) -> dict[str, Any] | None:
    rows = container_rows(container_no, voyage_id)
    if rows:
        return rows[0]
    return None


def seal_rows(container_no: str, voyage_id: Any) -> list[dict[str, Any]]:
    """本航段该箱的全部签封历史（按登记顺序）。"""
    rows = [
        row for row in store.rows("seal_record")
        if _same(row.get("箱号"), container_no) and _same(row.get("航次编号"), voyage_id)
    ]
    rows.sort(key=lambda row: int(row.get("id", 0)))
    return rows


def seal_by_no(container_no: str, voyage_id: Any, seal_no: Any) -> dict[str, Any] | None:
    for row in seal_rows(container_no, voyage_id):
        if _same(row.get("封条编号"), seal_no) and row.get("status") != SEAL_VOID:
            return row
    return None


def latest_confirmed_seal(container_no: str, voyage_id: Any) -> dict[str, Any] | None:
    """本航段该箱当前有效的已签封封条（最后一次确认的签封）。"""
    confirmed = [
        row for row in seal_rows(container_no, voyage_id)
        if row.get("status") == SEAL_CONFIRMED
    ]
    if not confirmed:
        return None
    return confirmed[-1]


def newer_unconfirmed_seal(seal: dict[str, Any] | None) -> dict[str, Any] | None:
    """某次签封之后是否还有尚未确认的新封条。"""
    if seal is None:
        return None
    for row in seal_rows(seal.get("箱号", ""), seal.get("航次编号", "")):
        if int(row.get("id", 0)) <= int(seal.get("id", 0)):
            continue
        if row.get("status") in (SEAL_DRAFT, SEAL_PENDING):
            return row
    return None


def newer_confirmed_seal(seal: dict[str, Any] | None) -> dict[str, Any] | None:
    if seal is None:
        return None
    for row in seal_rows(seal.get("箱号", ""), seal.get("航次编号", "")):
        if int(row.get("id", 0)) > int(seal.get("id", 0)) and row.get("status") == SEAL_CONFIRMED:
            return row
    return None


def delivery_rows(container_no: str | None = None, voyage_id: Any | None = None) -> list[dict[str, Any]]:
    rows = list(store.rows("seal_delivery"))
    if container_no is not None:
        rows = [row for row in rows if _same(row.get("箱号"), container_no)]
    if voyage_id is not None:
        rows = [row for row in rows if _same(row.get("航次编号"), voyage_id)]
    rows.sort(key=lambda row: int(row.get("id", 0)))
    return rows


def active_delivery(container_no: str, voyage_id: Any) -> dict[str, Any] | None:
    """本航段已经占住交付名额的凭证（待交接或已交付）。"""
    for row in delivery_rows(container_no, voyage_id):
        if row.get("status") in EFFECTIVE_DELIVERY_STATUSES:
            return row
    return None


def resolve_manifest(reference: Any) -> dict[str, Any] | None:
    """舱单编号既支持传舱单记录 id，也支持传舱单上的航次编号。"""
    text = normalize(reference)
    if not text:
        return None
    if text.isdigit():
        manifest = store.find("manifest", int(text))
        if manifest is not None:
            return manifest
    for row in store.rows("manifest"):
        if _same(row.get("航次编号"), text):
            return row
    return None


def manifest_for_delivery(delivery: dict[str, Any]) -> dict[str, Any] | None:
    return resolve_manifest(delivery.get("舱单编号"))


def _base_verdict(delivery: dict[str, Any]) -> dict[str, Any]:
    return {
        "delivery_id": delivery.get("id"),
        "container_no": delivery.get("箱号", ""),
        "voyage_id": delivery.get("航次编号", ""),
        "seal_no": delivery.get("封条编号", ""),
        "actual_seal": delivery.get("实际封条编号", ""),
        "delivery_status": delivery.get("status", ""),
        "eligible": False,
        "decision": "",
        "reason": "",
    }


def handover_eligibility(
    delivery: dict[str, Any],
    *,
    for_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """判断一笔封签交付凭证当前能否办理交接。

    这是箱号登记和舱单编制共用的唯一判断入口：
    - 已确认交付的凭证按当时实际封条直接通过（历史不可追溯修改）；
    - 未确认的新封条只能等待，不能作为交接依据；
    - 原封条被新封条取代后，原申请必须按新封更正或撤回。
    """
    verdict = _base_verdict(delivery)
    status = delivery.get("status", "")

    if status == DELIVERY_DONE:
        actual = normalize(delivery.get("实际封条编号")) or normalize(delivery.get("封条编号"))
        verdict.update({
            "eligible": True,
            "decision": DELIVERY_DONE,
            "actual_seal": actual,
            "reason": f"已按当时实际封条 {actual} 完成交付，凭证按当时签封查阅",
        })
        return verdict

    if status == DELIVERY_VOID:
        verdict.update({"decision": DELIVERY_VOID, "reason": "交付凭证已作废，不能办理交接"})
        return verdict

    container_no = normalize(delivery.get("箱号"))
    voyage_id = delivery.get("航次编号")
    container = container_row(container_no, voyage_id)
    if container is None:
        verdict.update({
            "decision": "箱号无登记",
            "reason": f"箱号 {container_no} 未在航次 {voyage_id} 登记，不能办理交接",
        })
        return verdict

    manifest = manifest_for_delivery(delivery)
    if manifest is None:
        verdict.update({
            "decision": "舱单无效",
            "reason": f"舱单 {delivery.get('舱单编号', '')} 不存在，不能核对交接",
        })
        return verdict
    if not _same(manifest.get("航次编号"), voyage_id):
        verdict.update({
            "decision": "舱单不匹配",
            "reason": f"舱单 {manifest.get('id')} 属于航次 {manifest.get('航次编号')}，与本箱航段 {voyage_id} 不一致",
        })
        return verdict
    if for_manifest is not None and int(manifest.get("id", 0)) != int(for_manifest.get("id", 0)):
        verdict.update({
            "decision": "舱单不匹配",
            "reason": f"凭证关联的是舱单 {manifest.get('id')}，不是当前舱单 {for_manifest.get('id')}",
        })
        return verdict
    if manifest.get("status") == "已归档":
        verdict.update({"decision": "舱单已归档", "reason": "舱单已归档，不能再据此办理交接"})
        return verdict

    seal = seal_by_no(container_no, voyage_id, delivery.get("封条编号"))
    if seal is None:
        verdict.update({
            "decision": "封条无关联",
            "reason": f"封条 {delivery.get('封条编号', '')} 与箱号 {container_no} 在本航段没有签封关联",
        })
        return verdict

    if seal.get("status") != SEAL_CONFIRMED:
        verdict.update({
            "decision": DELIVERY_WAIT_SEAL,
            "reason": f"新封条 {seal.get('封条编号')} 尚未确认，不能直接作为舱单交接依据，请等待新封确认",
        })
        return verdict

    latest = latest_confirmed_seal(container_no, voyage_id)
    if latest is not None and int(latest.get("id", 0)) > int(seal.get("id", 0)):
        verdict.update({
            "decision": DELIVERY_RECHECK,
            "actual_seal": latest.get("封条编号"),
            "reason": (
                f"原申请引用封条 {seal.get('封条编号')}，该封条已被补报的 "
                f"{latest.get('封条编号')} 取代，原申请不能继续处理，请按新封更正或撤回"
            ),
        })
        return verdict

    pending_newer = newer_unconfirmed_seal(seal)
    if pending_newer is not None:
        verdict.update({
            "decision": DELIVERY_WAIT_SEAL,
            "reason": (
                f"已补报新封条 {pending_newer.get('封条编号')}，等待新封确认后才能继续办理交接"
            ),
        })
        return verdict

    if container.get("status") == "已交付":
        verdict.update({
            "decision": DELIVERY_DONE,
            "reason": "该箱在本航段已完成交付，不能重复办理",
        })
        return verdict

    other = None
    for row in delivery_rows(container_no, voyage_id):
        if int(row.get("id", 0)) == int(delivery.get("id", 0)):
            continue
        if row.get("status") in EFFECTIVE_DELIVERY_STATUSES:
            other = row
            break
    if other is not None:
        verdict.update({
            "decision": "重复交付",
            "reason": (
                f"同一箱在本航段已有有效交付凭证 #{other.get('id')}"
                f"（{other.get('status')}，封条 {other.get('封条编号')}），不能重复产生交付"
            ),
        })
        return verdict

    verdict.update({
        "eligible": True,
        "decision": "可交接",
        "actual_seal": seal.get("封条编号"),
        "reason": f"封条 {seal.get('封条编号')} 已签封，与舱单 {manifest.get('id')} 的航次和箱号一致，可办理交接",
    })
    return verdict


def sync_delivery_states(container_no: str, voyage_id: Any) -> None:
    """签封变化后刷新本航段未完成凭证的状态；已交付/已作废凭证不动。"""
    latest = latest_confirmed_seal(container_no, voyage_id)
    for delivery in delivery_rows(container_no, voyage_id):
        if delivery.get("status") in (DELIVERY_DONE, DELIVERY_VOID):
            continue
        seal = seal_by_no(container_no, voyage_id, delivery.get("封条编号"))
        if seal is None:
            delivery["status"] = DELIVERY_RECHECK
            delivery["pending"] = True
            continue
        if seal.get("status") != SEAL_CONFIRMED:
            delivery["status"] = DELIVERY_WAIT_SEAL
            delivery["pending"] = True
            continue
        if latest is not None and int(latest.get("id", 0)) > int(seal.get("id", 0)):
            delivery["status"] = DELIVERY_RECHECK
            delivery["pending"] = True
            continue
        if newer_unconfirmed_seal(seal) is not None:
            delivery["status"] = DELIVERY_WAIT_SEAL
            delivery["pending"] = True
            continue
        if delivery.get("status") != DELIVERY_DRAFT:
            delivery["status"] = DELIVERY_READY
        delivery["pending"] = True


def confirm_delivery(delivery: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """按凭证上的封条完成实际交接，并锁存「当时实际封条」。"""
    verdict = handover_eligibility(delivery)
    if not verdict["eligible"]:
        return None, f"确认交付失败：{verdict['reason']}"
    if delivery.get("status") == DELIVERY_DRAFT:
        return None, "确认交付失败：交付凭证尚未提交，请先提交交付办理"

    actual_seal = verdict.get("actual_seal") or delivery.get("封条编号", "")
    delivery["实际封条编号"] = actual_seal
    delivery["交付时间"] = date.today().isoformat()
    delivery["status"] = DELIVERY_DONE
    delivery["pending"] = False
    delivery["abnormal"] = False

    container = container_row(delivery.get("箱号", ""), delivery.get("航次编号"))
    if container is not None:
        container["status"] = "已交付"
        container["pending"] = False

    return delivery, (
        f"封签交付凭证 #{delivery.get('id')} 已按实际封条 {actual_seal} 确认交付"
    )


def manifest_handover_check(manifest: dict[str, Any]) -> tuple[bool, list[str], list[dict[str, Any]]]:
    """舱单签发前核对本航段箱号与封条关联。

    每个箱号优先取已确认交付的凭证（历史按当时封条），其次取当前可交接的
    凭证；未确认的新封条或已被替换的原封条都会阻止舱单把该箱当作交接依据。
    """
    voyage_id = manifest.get("航次编号", "")
    manifest_id = int(manifest.get("id", 0))
    boxes = parse_box_list(manifest.get("箱号清单"))

    # 凭证可能指向本舱单但箱号没写进清单，一并纳入核对。
    for delivery in delivery_rows(voyage_id=voyage_id):
        target = manifest_for_delivery(delivery)
        if target is None or int(target.get("id", 0)) != manifest_id:
            continue
        box = normalize(delivery.get("箱号"))
        if box and box not in boxes and delivery.get("status") != DELIVERY_VOID:
            boxes.append(box)

    details: list[dict[str, Any]] = []
    problems: list[str] = []

    priority = {
        DELIVERY_DONE: 0,
        DELIVERY_READY: 1,
        DELIVERY_WAIT_SEAL: 2,
        DELIVERY_RECHECK: 3,
        DELIVERY_DRAFT: 4,
        DELIVERY_VOID: 5,
    }

    for box in boxes:
        candidates = [
            row for row in delivery_rows(box, voyage_id)
            if row.get("status") != DELIVERY_VOID
        ]
        if not candidates:
            details.append({
                "箱号": box,
                "封条编号": "",
                "交付凭证": "",
                "交接资格": "无交付凭证",
                "eligible": False,
                "交接说明": "本航段没有该箱的封签交付凭证，不能核对箱号与封条关联",
            })
            problems.append(f"箱号 {box} 在本航段没有封签交付凭证")
            continue

        # 已确认交付的凭证优先，保证换封后仍按当时实际封条查阅。
        candidates.sort(key=lambda row: (
            priority.get(row.get("status", ""), 9),
            int(row.get("id", 0)),
        ))
        chosen = candidates[0]
        verdict = handover_eligibility(chosen, for_manifest=manifest)
        details.append({
            "箱号": box,
            "封条编号": verdict.get("actual_seal") or chosen.get("封条编号", ""),
            "交付凭证": f"#{chosen.get('id')} {chosen.get('status')}",
            "交接资格": verdict.get("decision", ""),
            "eligible": bool(verdict.get("eligible")),
            "交接说明": verdict.get("reason", ""),
        })
        if not verdict.get("eligible"):
            problems.append(f"箱号 {box}：{verdict.get('reason')}")

    return not problems, problems, details


def manifest_handover_summary(manifest: dict[str, Any]) -> str:
    """给舱单列表用的一句交接核对摘要。"""
    ok, problems, details = manifest_handover_check(manifest)
    if not details:
        return "未列箱号，无需核对"
    if ok:
        marks = "、".join(
            f"{item['箱号']}({item['封条编号']})" for item in details
        )
        return f"可交接：{marks}"
    return "；".join(problems[:2])


def seal_history_summary(container_no: str, voyage_id: Any) -> str:
    rows = seal_rows(container_no, voyage_id)
    if not rows:
        container = container_row(container_no, voyage_id)
        current = normalize(container.get("封条编号")) if container else ""
        return f"{current}（仅有当前封条）" if current else "—"
    return " → ".join(
        f"{row.get('封条编号')}（{row.get('status')}）" for row in rows
    )


def delivery_summary(container_no: str, voyage_id: Any) -> str:
    rows = [
        row for row in delivery_rows(container_no, voyage_id)
        if row.get("status") != DELIVERY_VOID
    ]
    if not rows:
        return "—"
    return "；".join(
        f"#{row.get('id')} {row.get('封条编号')} {row.get('status')}" for row in rows
    )


def container_handover_verdict(container_no: str, voyage_id: Any) -> dict[str, Any]:
    """箱号登记页用的交接资格摘要：同一笔凭证走同一个 eligibility。"""
    rows = [
        row for row in delivery_rows(container_no, voyage_id)
        if row.get("status") != DELIVERY_VOID
    ]
    if not rows:
        return {
            "eligible": False,
            "decision": "无交付凭证",
            "reason": "本航段尚无封签交付凭证，请由收货方先提交交付办理",
            "delivery_id": None,
        }
    rows.sort(key=lambda row: (
        {DELIVERY_DONE: 0, DELIVERY_READY: 1}.get(row.get("status", ""), 2),
        int(row.get("id", 0)),
    ))
    chosen = rows[0]
    verdict = handover_eligibility(chosen)
    return verdict
