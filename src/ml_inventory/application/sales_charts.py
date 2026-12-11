"""Read-only sales aggregation for the charts, at physical product granularity."""

from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

from ml_inventory.adapters.sqlite.connection import connect_sqlite


class SalesChartService:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = db_path

    def build(self, start: date, end: date, product_ids: tuple[int, ...] = ()) -> dict:
        if start > end:
            raise ValueError("Período inválido.")
        days = (end - start).days + 1
        granularity = "dia" if days <= 45 else "semana" if days <= 180 else "mês"

        def bucket(day: date) -> date:
            if granularity == "semana":
                return day - timedelta(days=day.weekday())
            return day.replace(day=1) if granularity == "mês" else day

        conn = connect_sqlite(self.db_path)
        try:
            has_groups = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='grupos_produtos';"
                ).fetchone()
            )
            canonical_map: dict[int, int] = {}
            if has_groups:
                raw_prods = conn.execute(
                    """
                    SELECT p.id, p.nome, p.codigo_interno, p.grupo_id,
                           g.nome AS grupo_nome, g.produto_principal_id
                    FROM produtos p
                    LEFT JOIN grupos_produtos g ON g.id = p.grupo_id
                    WHERE p.controla_estoque = 1 AND p.fora_de_escopo = 0 AND p.eh_kit = 0
                    ORDER BY p.nome COLLATE NOCASE, p.codigo_interno;
                    """
                ).fetchall()
                products = []
                seen_groups: set[int] = set()
                by_id = {int(r["id"]): r for r in raw_prods}
                for r in raw_prods:
                    pid = int(r["id"])
                    gid = r["grupo_id"]
                    if gid is not None and r["produto_principal_id"] is not None:
                        principal_id = int(r["produto_principal_id"])
                        canonical_map[pid] = principal_id
                        if gid not in seen_groups:
                            seen_groups.add(int(gid))
                            anchor = by_id.get(principal_id, r)
                            products.append(
                                {
                                    "id": principal_id,
                                    "name": str(r["grupo_nome"]),
                                    "code": str(anchor["codigo_interno"]),
                                }
                            )
                    else:
                        products.append(
                            {
                                "id": pid,
                                "name": str(r["nome"]),
                                "code": str(r["codigo_interno"]),
                            }
                        )
                products.sort(key=lambda item: (item["name"].casefold(), item["code"]))
            else:
                products = [
                    dict(row)
                    for row in conn.execute(
                        """
                        SELECT id, nome AS name, codigo_interno AS code FROM produtos
                        WHERE controla_estoque = 1 AND fora_de_escopo = 0 AND eh_kit = 0
                        ORDER BY nome COLLATE NOCASE, codigo_interno;
                        """
                    )
                ]
            rows = conn.execute(
                """
                SELECT ip.id, p.data_venda, ip.receita_produtos_centavos,
                       COALESCE(c.produto_id, ip.produto_id) AS product_id,
                       COALESCE(c.quantidade_total, ip.quantidade_pedida * ip.fator_quantidade) AS units
                FROM itens_pedido ip
                JOIN pedidos p ON p.id = ip.pedido_id
                LEFT JOIN itens_pedido_componentes c ON c.item_pedido_id = ip.id
                JOIN produtos pr ON pr.id = COALESCE(c.produto_id, ip.produto_id)
                WHERE substr(p.data_venda, 1, 10) BETWEEN ? AND ?
                  AND ip.fora_de_escopo = 0 AND ip.estado_estoque != 'CANCELADO'
                  AND pr.controla_estoque = 1 AND pr.fora_de_escopo = 0 AND pr.eh_kit = 0
                ORDER BY ip.id, product_id;
                """,
                (start.isoformat(), end.isoformat()),
            ).fetchall()
        finally:
            conn.close()

        selected = set(product_ids)
        by_item = defaultdict(list)
        totals = defaultdict(lambda: [0, 0, 0, 0])
        series = defaultdict(lambda: [0, 0, 0, 0])
        for row in rows:
            by_item[row["id"]].append(row)

        for components in by_item.values():
            cents = components[0]["receita_produtos_centavos"]
            total_units = sum(row["units"] for row in components)
            counter = 0
            # Split over the tracked components before filtering. Cumulative rounding preserves the total.
            for row in components:
                units = row["units"]
                share = 0 if cents is None else (
                    cents * (counter + units) // total_units - cents * counter // total_units
                )
                counter += units
                pid = canonical_map.get(row["product_id"], row["product_id"])
                if selected and pid not in selected:
                    continue
                day = date.fromisoformat(row["data_venda"][:10])
                for values in (totals[pid], series[bucket(day)]):
                    values[0] += units
                    values[1] += share
                    values[2] += int(cents is None)
                    values[3] += int(cents is not None)

        def metrics(values: list[int]) -> dict:
            units, value, missing, known = values
            return {"units": units, "gross_cents": value if known or not missing else None, "missing": missing}

        points = []
        cursor = bucket(start)
        last = bucket(end)
        while series and cursor <= last:
            label = cursor.strftime("%m/%Y" if granularity == "mês" else "%d/%m/%Y")
            points.append({"label": label, **metrics(series.get(cursor, [0, 0, 0, 0]))})
            if cursor == last:
                break
            if granularity == "mês":
                cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
            else:
                cursor += timedelta(days=7 if granularity == "semana" else 1)

        ranking = [
            {**product, **metrics(totals[product["id"]])} for product in products if product["id"] in totals
        ]
        ranking.sort(key=lambda row: (-row["units"], row["name"]))
        return {"products": products, "points": points, "ranking": ranking, "granularity": granularity}
