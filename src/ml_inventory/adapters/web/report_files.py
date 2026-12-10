"""Local report inbox, separate from confirmed inventory transactions."""
from __future__ import annotations

import base64
import json
import os
from datetime import datetime
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZipFile

from python_calamine import CalamineWorkbook

from ml_inventory.domain.errors import ValidationError

# key, user-facing name, expected extension, processing support
REPORT_SLOTS = (
    ('vendas', 'Excel de vendas — Vendas BR', '.xlsx', True),
    ('custos', 'Relatório de custos pelo serviço de armazenamento', '.xlsx', False),
    ('estoque_full', 'Relatório geral de estoque Full', '.xlsx', True),
    ('consolidado', 'Relatório consolidado de movimentações', '.xlsx', False),
    ('devolucoes', 'Relatório de devoluções no centro de distribuição', '.xlsx', False),
    ('planejamento', 'Relatório de Planejamento de envios', '.xlsx', False),
    ('reembolsos', 'Relatório de reembolsos de Supermercado (CPG)', '.xlsx', False),
)
MAX_FILE_BYTES = 20 * 1024 * 1024


class ReportFiles:
    def __init__(self, directory: Path):
        self.directory = directory

    def definition(self, key: str):
        for slot in REPORT_SLOTS:
            if slot[0] == key:
                return slot
        raise ValidationError('Tipo de relatório não encontrado.')

    def _path(self, key: str) -> Path:
        self.definition(key)
        return self.directory / f'{key}.json'

    def read(self, key: str) -> dict | None:
        path = self._path(key)
        return json.loads(path.read_text(encoding='utf-8')) if path.exists() else None

    def list_slots(self) -> list[dict]:
        return [dict(key=k, title=t, extension=e, supported=s,
                     file={a: b for a, b in data.items() if a != 'content'} if data else None)
                for k, t, e, s in REPORT_SLOTS for data in [self.read(k)]]

    def save(self, key: str, filename: str, content: bytes) -> None:
        _, _, extension, supported = self.definition(key)
        filename = filename.replace('\\', '/').rsplit('/', 1)[-1]
        if Path(filename).suffix.lower() != extension:
            raise ValidationError(f'Selecione uma planilha {extension} para este espaço.')
        if not content or len(content) > MAX_FILE_BYTES:
            raise ValidationError('Selecione um arquivo não vazio de até 20 MB.')
        try:
            with ZipFile(BytesIO(content)) as archive:
                if sum(i.file_size for i in archive.infolist()) > 150 * 1024 * 1024:
                    raise ValueError('Planilha descompactada muito grande.')
            wb = CalamineWorkbook.from_filelike(BytesIO(content))
            if not wb.sheet_names:
                raise ValueError('Sem abas.')
        except Exception as exc:
            raise ValidationError('Não foi possível abrir a planilha. Confira o arquivo e envie novamente.') from exc
        if supported:
            from ml_inventory.adapters.spreadsheets.xlsx_reports import inspect_xlsx_bytes
            report = inspect_xlsx_bytes(content)
            expected = 'VENDAS_BR' if key == 'vendas' else 'ESTOQUE_FULL'
            if not report.is_valid or report.report_kind != expected:
                raise ValidationError('A planilha pertence a outro tipo de relatório. Use o espaço correspondente.')
        payload = dict(filename=filename, size=len(content),
                       uploaded_at=datetime.now().astimezone().isoformat(),
                       content=base64.b64encode(content).decode('ascii'))
        self.directory.mkdir(parents=True, exist_ok=True)
        if os.name == 'posix':
            self.directory.chmod(0o700)
        temp_path = None
        try:
            with NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.directory, delete=False) as temp:
                temp_path = Path(temp.name)
                json.dump(payload, temp, ensure_ascii=False)
                temp.flush()
                os.fsync(temp.fileno())
            os.replace(temp_path, self._path(key))
        finally:
            if temp_path:
                temp_path.unlink(missing_ok=True)

    def remove(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def content(self, key: str) -> tuple[str, bytes]:
        data = self.read(key)
        if data is None:
            raise ValidationError('Envie uma planilha para este espaço primeiro.')
        return data['filename'], base64.b64decode(data['content'])
