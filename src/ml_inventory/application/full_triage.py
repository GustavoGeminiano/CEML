"""Conciliação conservadora de triagens do armazém Full."""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import file_digest
from pathlib import Path

from openpyxl import load_workbook

from ml_inventory.domain.errors import ValidationError


@dataclass(frozen=True)
class Triagem:
    nome_arquivo: str
    arquivo_hash: str
    linhas: tuple[tuple[str, str, str], ...]


def read_triage(path: Path) -> Triagem | None:
    path = Path(path)
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        if "Triages" not in workbook.sheetnames:
            return None
        sheet = workbook["Triages"]
        sheet.reset_dimensions()
        rows = iter(sheet.values)
        for row in rows:
            if {"Order", "SKU", "Review result"}.issubset(row):
                indexes = [row.index(key) for key in ("Order", "SKU", "Review result")]
                break
        else:
            raise ValidationError("Cabeçalho da triagem Full não reconhecido.")
        lines = tuple(tuple(str(row[i] or "").strip() if i < len(row) else "" for i in indexes)
                      for row in rows if any(row))
    finally:
        workbook.close()
    with path.open("rb") as source:
        digest = file_digest(source, "sha256").hexdigest()
    return Triagem(path.name, digest, lines)


def apply_triage(conn, triagem: Triagem) -> tuple[int, int]:
    counts = Counter((order, sku) for order, sku, _ in triagem.linhas)
    applied = pending = 0
    for order, sku, result in triagem.linhas:
        if not sku or counts[order, sku] != 1 or result != "Product is once again available for sale":
            pending += 1
            continue
        matches = conn.execute("""
            SELECT ip.* FROM itens_pedido ip JOIN pedidos ped ON ped.id=ip.pedido_id
            WHERE ped.numero_venda=? AND (ip.sku_bruto=? OR ip.codigo_ml_bruto=?)
              AND ip.canal='FULL'
        """, (order, sku, sku)).fetchall()
        if len(matches) != 1:
            pending += 1
            continue
        item = matches[0]
        if item["destino_devolucao"] == "FULL" and item["estado_estoque"] == "DEVOLVIDO_FINAL":
            continue
        if (item["estado_estoque"] != "DEVOLUCAO_ABERTA" or item["destino_devolucao"]
                or item["quantidade_pedida"] != 1 or item["fora_de_escopo"]
                or item["pertence_a_kit"] or item["fator_quantidade"] != 1 or not item["produto_id"]):
            pending += 1
            continue
        now = datetime.now(timezone.utc).isoformat()
        conn.execute("""UPDATE itens_pedido SET destino_devolucao='FULL', estado_estoque='DEVOLVIDO_FINAL',
                       retorno_confirmado_em=?, updated_at=?, data_evento_efetivo=? WHERE id=?""",
                     (now, now, now, item["id"]))
        applied += 1
    return applied, pending
