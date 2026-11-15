"""partsctl: health, list, show, add."""

from __future__ import annotations

import argparse
import sys
from decimal import Decimal

from .client import PartNotFound, PartsClient, PartsError
from .config import load_settings


def money(price: dict) -> str:
    return f"{Decimal(price['amount_minor']) / 100:.2f} {price['currency']}"


def cmd_health(client: PartsClient, args: argparse.Namespace) -> int:
    h = client.health()
    print(f"parts service {h['status']} (version {h['version']})")
    return 0


def cmd_list(client: PartsClient, args: argparse.Namespace) -> int:
    page = client.list_parts(page=args.page, per_page=args.per_page)
    for p in page["data"]:
        print(f"{p['id']}  {p['sku']:<16} {p['status']:<13} {p['name']}")
    line = f"-- page {page['page']}/{page['total_pages']} ({page['total']} parts)"
    if page["page"] < page["total_pages"]:
        line += f"; next: --page {page['page'] + 1}"
    print(line)
    return 0


def cmd_show(client: PartsClient, args: argparse.Namespace) -> int:
    try:
        p = client.get_part(args.part_id)
    except PartNotFound as e:
        print(f"no such part: {e.message}", file=sys.stderr)
        return 3
    print(f"{p['id']}  {p['sku']}  {p['name']}")
    print(f"  status    {p['status']}")
    print(f"  supplier  {p['supplier']['name']} ({p['supplier']['id']})")
    stock = p["stock"]
    bins = ", ".join(stock["bins"]) or "-"
    print(f"  stock     {stock['on_hand']} on hand, {stock['reserved']} reserved (bins {bins})")
    print(f"  price     {money(p['price'])}")
    print(f"  updated   {p['updated_at']}")
    return 0


def cmd_add(client: PartsClient, args: argparse.Namespace) -> int:
    price_minor = int((Decimal(args.price) * 100).to_integral_value())
    p = client.create_part(args.sku, args.name, args.supplier, price_minor)
    print(f"created {p['id']} ({p['sku']}, {p['status']})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="partsctl", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("health", help="service health").set_defaults(fn=cmd_health)
    p = sub.add_parser("list", help="list parts, one page at a time")
    p.add_argument("--page", type=int, default=1)
    p.add_argument("--per-page", type=int, default=5)
    p.set_defaults(fn=cmd_list)
    p = sub.add_parser("show", help="show one part")
    p.add_argument("part_id")
    p.set_defaults(fn=cmd_show)
    p = sub.add_parser("add", help="register a new part")
    p.add_argument("--sku", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--supplier", required=True, help="supplier id, e.g. sup_017")
    p.add_argument("--price", required=True, help="unit price in EUR, e.g. 4.95")
    p.set_defaults(fn=cmd_add)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = load_settings()
    try:
        with PartsClient(settings) as client:
            return args.fn(client, args)
    except PartsError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
