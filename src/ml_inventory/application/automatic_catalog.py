"""Create physical leggings from the explicit color/size rows of an ODS stock sheet."""

import re
from datetime import datetime
from pathlib import Path

from ml_inventory.adapters.spreadsheets.ods_estoque import parse_ods_estoque
from ml_inventory.adapters.sqlite.connection import connect_sqlite, transaction
from ml_inventory.domain.errors import ValidationError
from ml_inventory.domain.normalization import SAO_PAULO_TZ, strip_accents

COLORS = {
    "PRETO": "Preto", "AZUL": "Azul", "VERDE": "Verde", "FUCSIA": "Fúcsia",
    "MARROM": "Marrom", "VDE MILT": "Verde Militar", "MARSALA": "Marsala",
}


def create_catalog(db_path: Path, ods_path: Path) -> dict:
    structure = parse_ods_estoque(ods_path)
    candidates = []
    review = []
    for row in structure.rows:
        label = strip_accents(row.label).upper().strip()
        match = re.fullmatch(r"(.+) (P|M|G|GG)", label)
        if match and match[1] in COLORS and not row.is_duplicate_label:
            candidates.append((row, COLORS[match[1]], match[2]))
        else:
            review.append(row.label)
    if not candidates:
        raise ValidationError("Não encontrei linhas de calças com cor e tamanho reconhecidos na aba ESTOQUE.")
    now = datetime.now(SAO_PAULO_TZ).isoformat()
    created = existing = 0
    conn = connect_sqlite(db_path)
    try:
        with transaction(conn):
            for row, color, size in candidates:
                code = "CALCA-" + strip_accents(color).upper().replace(" ", "-") + "-" + size
                matches = conn.execute(
                    "SELECT * FROM produtos WHERE codigo_interno = ? OR "
                    "(origem_ods_aba = 'ESTOQUE' AND origem_ods_rotulo = ?);",
                    (code, row.label),
                ).fetchall()
                if matches:
                    existing += 1
                    continue
                # Match a manually created equivalent before adding a new product.
                manual = conn.execute(
                    "SELECT * FROM produtos WHERE eh_kit = 0 AND fora_de_escopo = 0;"
                ).fetchall()
                equivalents = [
                    item for item in manual
                    if strip_accents(item["cor"] or "").casefold() == strip_accents(color).casefold()
                    and (item["tamanho"] or "").upper() == size
                ]
                if equivalents:
                    existing += 1
                    continue
                conn.execute(
                    """INSERT INTO produtos
                    (codigo_interno,nome,modelo,cor,tamanho,origem_ods_aba,origem_ods_bloco,
                     origem_ods_rotulo,observacoes,created_at,updated_at)
                    VALUES (?,?,?,?,?,'ESTOQUE',?,?,?,?,?);""",
                    (code, f"Calça {color} {size}", "Legging", color, size, row.block_id,
                     row.label, "Cadastro automático da planilha de estoque.", now, now),
                )
                created += 1
    finally:
        conn.close()
    return {"created": created, "existing": existing, "review": review}
