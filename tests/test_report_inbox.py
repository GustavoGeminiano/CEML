"""Report replacement is durable and independent from stock transactions."""
from io import BytesIO
from pathlib import Path
import sqlite3

import openpyxl
from fastapi.testclient import TestClient

from ml_inventory.adapters.sqlite import migrate_database
from ml_inventory.adapters.web.app import create_app
from ml_inventory.adapters.web.report_files import REPORT_SLOTS
from ml_inventory.adapters.spreadsheets.xlsx_reports import FULL_RESUMO_REQUIRED_HEADERS, VENDAS_BR_REQUIRED_HEADERS


def workbook(headers=('Produto',), title='Relatório'):
    wb = openpyxl.Workbook()
    wb.active.title = title
    wb.active.append(list(headers))
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def client_for(db):
    return TestClient(create_app(db, run_startup_tasks=False), base_url='http://127.0.0.1:8765')


def test_inbox_replace_remove_persistence_and_stock_isolation(tmp_path: Path):
    db = tmp_path / 'inventory.db'
    migrate_database(db)
    with sqlite3.connect(db) as conn:
        before = '\n'.join(conn.iterdump())
    first = workbook()
    second = workbook(('Produto', 'Quantidade'))
    with client_for(db) as client:
        page = client.get('/importacao')
        assert page.status_code == 200
        assert len(REPORT_SLOTS) == 7
        assert 'estoque_casa' not in page.text
        assert client.get('/importar/arquivos/estoque_casa/baixar').status_code == 404
        for _, title, _, _ in REPORT_SLOTS:
            assert title in page.text
        url = '/importar/arquivos/consolidado'
        assert client.post(url + '/salvar', files={'arquivo': ('antigo.xlsx', first)}).status_code == 200
        assert 'antigo.xlsx' in client.get('/importacao').text
        assert client.post(url + '/salvar', files={'arquivo': ('ruim.xlsx', b'invalid')}).status_code == 200
        assert client.get(url + '/baixar').content == first
        assert client.post(url + '/salvar', files={'arquivo': ('novo.xlsx', second)}).status_code == 200
        assert 'antigo.xlsx' not in client.get('/importacao').text
        assert client.post(url + '/previa').status_code == 200
        assert 'a leitura automática ainda não está integrada' in client.post(url + '/previa').text
    with client_for(db) as client:
        assert client.get(url + '/baixar').content == second
        assert 'novo.xlsx' in client.get('/importar').text
        assert client.post(url + '/remover').status_code == 200
        assert client.get(url + '/baixar').status_code == 404
    with sqlite3.connect(db) as conn:
        assert '\n'.join(conn.iterdump()) == before


def test_supported_slots_reject_wrong_type_and_accept_full_without_reference(tmp_path: Path):
    db = tmp_path / 'inventory.db'
    migrate_database(db)
    full = workbook(FULL_RESUMO_REQUIRED_HEADERS, 'Resumo')
    sales = workbook(VENDAS_BR_REQUIRED_HEADERS, 'Vendas BR')
    with client_for(db) as client:
        url = '/importar/arquivos/estoque_full'
        client.post(url + '/salvar', files={'arquivo': ('full.xlsx', full)})
        assert client.get(url + '/baixar').content == full
        preview = client.post(url + '/previa', data={'referencia_em': '2026-12-10T10:00'})
        assert preview.status_code == 200
        assert 'preview' in preview.text or 'name="token"' in preview.text
        response = client.post(url + '/salvar', files={'arquivo': ('vendas.xlsx', sales)})
        assert 'outro tipo de relatório' in response.text
        assert client.get(url + '/baixar').content == full
        client.post('/importar/arquivos/vendas/salvar', files={'arquivo': ('vendas.xlsx', sales)})
        assert client.get('/importar/arquivos/vendas/baixar').content == sales
        assert client.get('/importar/arquivos/inexistente/baixar').status_code == 404


def test_base_files_are_separate_and_writes_require_same_origin(tmp_path: Path):
    db = tmp_path / 'inventory.db'
    migrate_database(db)
    other = tmp_path / 'pilot.db'
    migrate_database(other)
    with client_for(db) as client:
        url = '/importar/arquivos/custos/salvar'
        assert client.post(url, files={'arquivo': ('c.xlsx', workbook())}, headers={'origin': 'https://other.test'}).status_code == 403
        client.post(url, files={'arquivo': ('c.xlsx', workbook())})
    with client_for(other) as client:
        assert client.get('/importar/arquivos/custos/baixar').status_code == 404


def test_save_all_selected_reports_and_preserve_others(tmp_path: Path):
    db = tmp_path / 'inventory.db'
    migrate_database(db)
    first = workbook()
    second = workbook(('Produto', 'Quantidade'))
    with client_for(db) as client:
        assert 'Salvar todos os relatórios' in client.get('/importacao').text
        url = '/importar/arquivos/salvar-todos'
        response = client.post(url, files={
            'custos': ('custos.xlsx', first),
            'consolidado': ('movimentos.xlsx', second),
        })
        assert '2 relatório(s) salvo(s)' in response.text
        assert client.get('/importar/arquivos/custos/baixar').content == first
        assert client.get('/importar/arquivos/consolidado/baixar').content == second
        response = client.post(url, files={
            'custos': ('novo.xlsx', second),
            'consolidado': ('invalido.xlsx', b'invalid'),
        })
        assert '1 relatório(s) salvo(s)' in response.text
        assert 'Não foi possível abrir' in response.text
        assert client.get('/importar/arquivos/custos/baixar').content == second
        assert client.get('/importar/arquivos/consolidado/baixar').content == second
        assert 'Selecione pelo menos um arquivo' in client.post(url).text
        # Individual buttons submit the same form but save just their own slot.
        client.post('/importar/arquivos/custos/salvar', files={
            'custos': ('individual.xlsx', first),
            'consolidado': ('ignorado.xlsx', first),
        })
        assert client.get('/importar/arquivos/custos/baixar').content == first
        assert client.get('/importar/arquivos/consolidado/baixar').content == second
