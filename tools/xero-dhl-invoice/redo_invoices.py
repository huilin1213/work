"""把某段时间内的 DHL 发票按 DHL PDF 上的原始币种/金额重新开一遍。

对日期区间内每一张 Reference 以 "DHL AWB" 开头的 Xero 销售发票:
  1. 从 Reference 里认出运单号(一张发票可以有多个运单号,比如
     "DHL AWB 7885437652, 8200560756",会合并成一张新发票)
  2. 在你给的文件夹里找到对应的 DHL Commercial Invoice PDF,按 PDF 上的
     Currency Code 和逐行金额生成新发票
  3. 新建一张 DRAFT 发票,沿用旧发票的客户(Contact)、日期、到期日和 Reference
  4. 新发票建好后,再把旧发票作废(已批准的 -> VOIDED,草稿 -> DELETED)

以下情况会跳过,不做任何改动,并在最后列出来:
  - 旧发票上已经有收款/贷项(Xero 不允许作废,要先去网页版把收款删掉)
  - 找不到某个运单号对应的 PDF,或 PDF 解析失败
  - 一张发票合并的多个 PDF 币种不一致
  - 旧发票的币种和总额已经和 PDF 一致(不需要重开)

用法(先预览,不会改 Xero 里的任何东西):
    python3 redo_invoices.py --from 2026-09-01 --to 2026-10-31 --pdf-dir ~/DHL发票

某几张不想动的,用 --skip 排除(可以写多次):
    python3 redo_invoices.py ... --skip INV-0042 --skip INV-0046

确认预览没问题后,加上 --confirm 才会真正执行:
    python3 redo_invoices.py --from 2026-09-01 --to 2026-10-31 --pdf-dir ~/DHL发票 --confirm
"""
from __future__ import annotations

import argparse
import datetime as dt
import re
from pathlib import Path

from dhl_parser import DHLInvoice, parse_dhl_invoice
from main import build_invoice_payload
from xero_client import create_invoice, list_sales_invoices, set_invoice_status

AWB_RE = re.compile(r"\d{10}")


def awbs_from_reference(reference: str) -> list[str]:
    """'DHL AWB 7010 7577 36 ; 3425 3985 13' -> ['7010757736', '3425398513']

    运单号之间用 , ; ， ； 、 或换行分隔;运单号内部的空格会被去掉。
    """
    body = re.sub(r"^\s*DHL\s*AWB\s*[:：]?", "", reference, flags=re.IGNORECASE)
    awbs = []
    for part in re.split(r"[,;，；、/\n]", body):
        digits = re.sub(r"\D", "", part)
        if digits:
            awbs.append(digits)
    return awbs


def index_pdfs(dirs: list[Path]) -> tuple[dict[str, DHLInvoice], list[str]]:
    by_awb: dict[str, DHLInvoice] = {}
    failures: list[str] = []
    for d in dirs:
        for pdf in sorted(d.expanduser().rglob("*.pdf")):
            try:
                inv = parse_dhl_invoice(pdf)
            except Exception as exc:  # noqa: BLE001 - 不是 DHL 发票的 PDF 也可能在文件夹里
                failures.append(f"{pdf.name}: {exc}")
                continue
            if inv.awb_no not in by_awb:  # 同一票货存了好几份 PDF,取第一份
                by_awb[inv.awb_no] = inv
    return by_awb, failures


def build_new_payload(old: dict, pdfs: list[DHLInvoice]) -> dict:
    line_items: list[dict] = []
    for inv in pdfs:
        lines = build_invoice_payload(inv)["LineItems"]
        if len(pdfs) > 1:  # 合并发票:在描述前标上是哪个运单的货,方便对照
            for li in lines:
                li["Description"] = f"[AWB {inv.awb_no}] {li['Description']}"
        line_items.extend(lines)
    for li in line_items:
        # 这个账套不接受未登记的 ItemCode(main.py 每次都要重试一遍),这里直接不填
        li.pop("ItemCode", None)

    payload = {
        "Type": "ACCREC",
        "Contact": {"ContactID": old["Contact"]["ContactID"]},
        "Date": old["DateString"][:10],
        "Reference": old.get("Reference", ""),
        "CurrencyCode": pdfs[0].currency,
        "LineItems": line_items,
        "Status": "DRAFT",
    }
    if old.get("DueDateString"):
        payload["DueDate"] = old["DueDateString"][:10]
    return payload


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="date_from", required=True, help="起始日期(含),如 2026-09-01")
    ap.add_argument("--to", dest="date_to", required=True, help="结束日期(含),如 2026-10-31")
    ap.add_argument("--pdf-dir", action="append", required=True, help="放 DHL 发票 PDF 的文件夹,会连子文件夹一起找;可以写多次")
    ap.add_argument("--skip", action="append", default=[], help="不处理的发票号,如 --skip INV-0042;可以写多次")
    ap.add_argument("--confirm", action="store_true", help="真正执行;不加就只预览")
    args = ap.parse_args()

    to_exclusive = (dt.date.fromisoformat(args.date_to) + dt.timedelta(days=1)).isoformat()

    print("正在读取 PDF ...")
    by_awb, pdf_failures = index_pdfs([Path(d) for d in args.pdf_dir])
    print(f"  找到 {len(by_awb)} 票货的 DHL 发票 PDF")

    print("正在读取 Xero 发票 ...")
    olds = [
        i for i in list_sales_invoices(args.date_from, to_exclusive)
        if (i.get("Reference") or "").strip().upper().startswith("DHL")
    ]
    print(f"  {args.date_from} ~ {args.date_to} 之间有 {len(olds)} 张 DHL 发票\n")

    plan: list[tuple[dict, dict, list[DHLInvoice]]] = []
    skipped: list[str] = []
    for old in olds:
        label = f"{old.get('InvoiceNumber')} ({old.get('Reference')})"
        if old.get("InvoiceNumber") in args.skip:
            skipped.append(f"{label}: 你用 --skip 排除了")
            continue
        if (old.get("AmountPaid") or 0) > 0 or (old.get("AmountCredited") or 0) > 0:
            skipped.append(
                f"{label}: 已有收款 {old.get('AmountPaid')} / 贷项 {old.get('AmountCredited')} "
                f"{old.get('CurrencyCode')} —— 先去 Xero 网页版把收款删掉再重跑"
            )
            continue
        awbs = awbs_from_reference(old.get("Reference") or "")
        bad = [a for a in awbs if not AWB_RE.fullmatch(a)]
        if not awbs or bad:
            skipped.append(f"{label}: 从 Reference 里认不出运单号")
            continue
        missing = [a for a in awbs if a not in by_awb]
        if missing:
            skipped.append(f"{label}: 找不到运单 {', '.join(missing)} 的 PDF")
            continue
        pdfs = [by_awb[a] for a in awbs]
        currencies = {p.currency for p in pdfs}
        if len(currencies) > 1:
            skipped.append(f"{label}: 合并的几票货币种不一致 {currencies}")
            continue
        new = build_new_payload(old, pdfs)
        new_total = round(sum(li["Quantity"] * li["UnitAmount"] for li in new["LineItems"]), 2)
        if old.get("CurrencyCode") == new["CurrencyCode"] and abs((old.get("Total") or 0) - new_total) < 0.01:
            skipped.append(f"{label}: 已经是 {new_total:,.2f} {new['CurrencyCode']},和 PDF 一致,不用重开")
            continue
        pdf_total = round(sum(p.total_invoice_amount for p in pdfs), 2)
        if abs(pdf_total - new_total) > 0.01:
            skipped.append(f"{label}: 逐行合计 {new_total} 和 PDF 上的 Total Invoice Amount {pdf_total} 对不上,请人工检查")
            continue
        plan.append((old, new, pdfs))

    print("=" * 70)
    print(f"计划重开 {len(plan)} 张:")
    for old, new, pdfs in plan:
        new_total = sum(li["Quantity"] * li["UnitAmount"] for li in new["LineItems"])
        action = "作废(VOIDED)" if old["Status"] in ("AUTHORISED", "PAID") else "删除(DELETED)"
        print(
            f"  {old['InvoiceNumber']:<9} {old['Status']:<10} {old.get('Total', 0):>12,.2f} {old.get('CurrencyCode')}"
            f"  ->  新 DRAFT {new_total:>12,.2f} {new['CurrencyCode']}"
            f"  | {len(new['LineItems'])} 行 | 旧发票将{action} | {old.get('Reference')}"
        )
    seen: dict[str, list[str]] = {}
    for old in olds:
        for a in awbs_from_reference(old.get("Reference") or ""):
            seen.setdefault(a, []).append(old.get("InvoiceNumber") or "?")
    dupes = {a: nums for a, nums in seen.items() if len(nums) > 1}
    if dupes:
        print("\n⚠️  注意:这些运单号同时出现在好几张发票上,全部重开的话这批货会被重复开票,")
        print("   请确认是不是有意的(比如其中一张是合并发票,另一张应该作废而不是重开):")
        for a, nums in dupes.items():
            print(f"  - {a}: {', '.join(nums)}")
    if skipped:
        print(f"\n跳过 {len(skipped)} 张(不会改动):")
        for s in skipped:
            print(f"  - {s}")
    if pdf_failures:
        print(f"\n这些 PDF 读不出来(不是 DHL 发票或格式不对,已忽略):")
        for f in pdf_failures:
            print(f"  - {f}")
    print("=" * 70)

    if not args.confirm:
        print("\n以上只是预览,Xero 里什么都没改。核对无误后,在命令末尾加上 --confirm 再运行一次。")
        return

    print("\n开始执行 ...")
    for old, new, _ in plan:
        num = old["InvoiceNumber"]
        try:
            created = create_invoice(new)
        except Exception as exc:  # noqa: BLE001
            print(f"❌ {num}: 新发票创建失败,旧发票保持不动: {exc}")
            continue
        status = "VOIDED" if old["Status"] in ("AUTHORISED", "PAID") else "DELETED"
        try:
            set_invoice_status(old["InvoiceID"], status)
        except Exception as exc:  # noqa: BLE001
            print(
                f"⚠️  {num}: 新发票 {created.get('InvoiceNumber')} 已建好,但旧发票没能作废,"
                f"现在两张并存,请去 Xero 网页版手动作废 {num}: {exc}"
            )
            continue
        print(f"✅ {num} 已{status} -> 新草稿发票 {created.get('InvoiceNumber')} ({new['CurrencyCode']})")
    print("\n完成。新发票都是 DRAFT,请在 Xero 网页版逐张核对后再批准/发送。")


if __name__ == "__main__":
    main()
