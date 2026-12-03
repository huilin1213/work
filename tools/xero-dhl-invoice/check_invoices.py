"""核对:文件夹里的每一份 DHL 发票 PDF,在 Xero 里是不是都有、而且币种/金额都对。

只读,不会改 Xero 里的任何东西。

用法:
    python3 check_invoices.py --from 2026-09-01 --to 2026-10-31 --pdf-dir ~/DHL发票

会逐个运单列出:
  ✅ 在 Xero 里恰好有 1 张有效发票,币种和金额(不含税小计)都和 PDF 一致
  ❌ Xero 里没有这票货的发票
  ❌ 币种或金额对不上
  ❌ 同一票货出现在多张有效发票上(重复开票)
另外还会列出:日期区间内 Xero 里有、但文件夹里找不到 PDF 的 DHL 发票,以及读不出来的 PDF。
已作废(VOIDED)/已删除(DELETED)的发票不算。
"""
from __future__ import annotations

import argparse
import datetime as dt
from pathlib import Path

from redo_invoices import awbs_from_reference, index_pdfs
from xero_client import list_sales_invoices


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="date_from", required=True, help="起始日期(含),如 2026-09-01")
    ap.add_argument("--to", dest="date_to", required=True, help="结束日期(含),如 2026-10-31")
    ap.add_argument("--pdf-dir", action="append", required=True, help="放 DHL 发票 PDF 的文件夹(含子文件夹);可以写多次")
    args = ap.parse_args()

    start = dt.date.fromisoformat(args.date_from)
    end = dt.date.fromisoformat(args.date_to)

    print("正在读取 PDF ...")
    by_awb, pdf_failures = index_pdfs([Path(d) for d in args.pdf_dir])
    print(f"  读出 {len(by_awb)} 票货")

    # Xero 发票日期可能跟 DHL 发票日期差几天(比如合并发票、手动改过日期),
    # 所以前后各多查一个月,按运单号匹配,不按日期匹配。
    print("正在读取 Xero 发票 ...")
    xero = [
        i for i in list_sales_invoices(
            (start - dt.timedelta(days=31)).isoformat(),
            (end + dt.timedelta(days=32)).isoformat(),
        )
        if "DHL" in (i.get("Reference") or "").upper()
    ]
    inv_awbs = {i["InvoiceID"]: awbs_from_reference(i.get("Reference") or "") for i in xero}
    print(f"  找到 {len(xero)} 张有效的 DHL 发票\n")

    def desc(i: dict) -> str:
        return (
            f"{i.get('InvoiceNumber')} [{i.get('Status')}] {i.get('SubTotal', 0):,.2f} "
            f"{i.get('CurrencyCode')} {i.get('Contact', {}).get('Name', '')}"
        )

    problems = 0
    print("=" * 78)
    for awb, pdf in sorted(by_awb.items(), key=lambda kv: kv[1].invoice_date):
        pdf_total = pdf.total_invoice_amount or round(sum(li.sub_total for li in pdf.line_items), 2)
        head = f"{awb}  PDF: {pdf.invoice_date}  {pdf_total:>12,.2f} {pdf.currency}  ({Path(pdf.source_file).name})"
        matches = [i for i in xero if awb in inv_awbs[i["InvoiceID"]]]

        if not matches:
            problems += 1
            print(f"❌ {head}\n     Xero 里没有这票货的发票")
            continue
        if len(matches) > 1:
            problems += 1
            print(f"❌ {head}\n     重复开票,出现在 {len(matches)} 张有效发票上:")
            for m in matches:
                print(f"       - {desc(m)}  Reference: {m.get('Reference')}")
            continue

        inv = matches[0]
        others = [a for a in inv_awbs[inv["InvoiceID"]] if a != awb]
        expected_total = pdf_total
        note = ""
        if others:  # 合并发票:跟这几票货 PDF 的合计比
            missing = [a for a in others if a not in by_awb]
            if missing:
                problems += 1
                print(f"❌ {head}\n     在合并发票 {desc(inv)} 里,但找不到同一张发票上 {', '.join(missing)} 的 PDF,无法核对金额")
                continue
            expected_total = round(pdf_total + sum(by_awb[a].total_invoice_amount for a in others), 2)
            note = f"(合并发票,含 {', '.join(others)},PDF 合计 {expected_total:,.2f})"

        issues = []
        if inv.get("CurrencyCode") != pdf.currency:
            issues.append(f"币种是 {inv.get('CurrencyCode')},PDF 是 {pdf.currency}")
        if abs((inv.get("SubTotal") or 0) - expected_total) > 0.01:
            issues.append(f"金额是 {inv.get('SubTotal', 0):,.2f},PDF 是 {expected_total:,.2f}")
        if issues:
            problems += 1
            print(f"❌ {head}\n     {desc(inv)} {note}\n     " + ";".join(issues))
        else:
            print(f"✅ {head}\n     {desc(inv)} {note}")

    orphan = [
        i for i in xero
        if start.isoformat() <= (i.get("DateString") or "")[:10] <= end.isoformat()
        and not any(a in by_awb for a in inv_awbs[i["InvoiceID"]])
    ]
    if orphan:
        print("\n⚠️  Xero 里有、但文件夹里找不到对应 PDF 的 DHL 发票:")
        for i in orphan:
            print(f"   - {desc(i)}  Reference: {i.get('Reference')}")
    if pdf_failures:
        print("\n⚠️  这些 PDF 读不出来,没有核对:")
        for f in pdf_failures:
            print(f"   - {f}")
    print("=" * 78)
    print(f"\n共 {len(by_awb)} 票货,{problems} 个问题。" + ("全部正确 ✅" if problems == 0 and not orphan and not pdf_failures else ""))


if __name__ == "__main__":
    main()
