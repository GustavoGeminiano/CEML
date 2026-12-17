"""SQLite v1 schema definitions using required Portuguese table and enum names."""

from __future__ import annotations

SCHEMA_V1_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE configuracoes (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        abertura_em TEXT,
        pasta_backup TEXT,
        timezone TEXT NOT NULL DEFAULT 'America/Sao_Paulo',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE produtos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        codigo_interno TEXT NOT NULL UNIQUE,
        nome TEXT NOT NULL,
        modelo TEXT,
        cor TEXT,
        tamanho TEXT,
        categoria TEXT NOT NULL DEFAULT 'CALCA',
        eh_kit INTEGER NOT NULL DEFAULT 0 CHECK (eh_kit IN (0, 1)),
        controla_estoque INTEGER NOT NULL DEFAULT 1 CHECK (controla_estoque IN (0, 1)),
        fora_de_escopo INTEGER NOT NULL DEFAULT 0 CHECK (fora_de_escopo IN (0, 1)),
        ativo INTEGER NOT NULL DEFAULT 1 CHECK (ativo IN (0, 1)),
        origem_ods_aba TEXT,
        origem_ods_bloco TEXT,
        origem_ods_rotulo TEXT,
        observacoes TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE kits_componentes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kit_produto_id INTEGER NOT NULL REFERENCES produtos(id) ON DELETE CASCADE,
        componente_produto_id INTEGER REFERENCES produtos(id) ON DELETE RESTRICT,
        nome_acessorio TEXT,
        quantidade INTEGER NOT NULL CHECK (quantidade > 0),
        controla_estoque INTEGER NOT NULL DEFAULT 1 CHECK (controla_estoque IN (0, 1)),
        created_at TEXT NOT NULL,
        CHECK (
            (controla_estoque = 1 AND componente_produto_id IS NOT NULL)
            OR (
                controla_estoque = 0
                AND nome_acessorio IS NOT NULL
                AND length(trim(nome_acessorio)) > 0
            )
        )
    )
    """,
    """
    CREATE UNIQUE INDEX idx_kits_comp_produto_unique
        ON kits_componentes(kit_produto_id, componente_produto_id)
        WHERE componente_produto_id IS NOT NULL
    """,
    """
    CREATE UNIQUE INDEX idx_kits_comp_acessorio_unique
        ON kits_componentes(kit_produto_id, nome_acessorio)
        WHERE componente_produto_id IS NULL AND nome_acessorio IS NOT NULL
    """,
    """
    CREATE TABLE vinculos_externos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        produto_id INTEGER REFERENCES produtos(id) ON DELETE CASCADE,
        tipo_identificador TEXT NOT NULL CHECK (
            tipo_identificador IN ('anuncio_variacao', 'sku_loja', 'codigo_ml', 'variation_id')
        ),
        valor_identificador TEXT NOT NULL,
        anuncio_id TEXT,
        variacao_normalizada TEXT,
        variacao_original TEXT,
        fator_quantidade INTEGER NOT NULL DEFAULT 1 CHECK (fator_quantidade > 0),
        fora_de_escopo INTEGER NOT NULL DEFAULT 0 CHECK (fora_de_escopo IN (0, 1)),
        confirmado INTEGER NOT NULL DEFAULT 1 CHECK (confirmado IN (0, 1)),
        observacoes TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (tipo_identificador, valor_identificador),
        CHECK (fora_de_escopo = 1 OR produto_id IS NOT NULL)
    )
    """,
    """
    CREATE INDEX idx_vinculos_produto
        ON vinculos_externos(produto_id)
    """,
    """
    CREATE INDEX idx_vinculos_anuncio
        ON vinculos_externos(anuncio_id, variacao_normalizada)
    """,
    """
    CREATE TABLE importacoes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tipo TEXT NOT NULL CHECK (tipo IN ('BOOTSTRAP_ODS', 'VENDAS_BR', 'ESTOQUE_FULL')),
        nome_arquivo TEXT NOT NULL,
        arquivo_hash TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('PREVISUALIZADA', 'CONFIRMADA', 'REVERTIDA', 'ERRO')),
        abrangencia TEXT CHECK (abrangencia IN ('completo', 'parcial')),
        data_referencia TEXT,
        periodo_inicio TEXT,
        periodo_fim TEXT,
        resumo_json TEXT,
        created_at TEXT NOT NULL,
        confirmed_at TEXT
    )
    """,
    """
    CREATE UNIQUE INDEX idx_importacoes_hash_confirmada
        ON importacoes(tipo, arquivo_hash)
        WHERE status = 'CONFIRMADA'
    """,
    """
    CREATE TABLE pedidos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        numero_venda TEXT NOT NULL UNIQUE,
        data_venda TEXT NOT NULL,
        canal TEXT NOT NULL CHECK (canal IN ('CASA', 'FULL')),
        pacote_id TEXT,
        eh_pacote INTEGER NOT NULL DEFAULT 0 CHECK (eh_pacote IN (0, 1)),
        status_ml_bruto TEXT,
        importacao_id INTEGER REFERENCES importacoes(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE itens_pedido (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        pedido_id INTEGER NOT NULL REFERENCES pedidos(id) ON DELETE CASCADE,
        chave_item_externa TEXT NOT NULL UNIQUE,
        produto_id INTEGER REFERENCES produtos(id) ON DELETE RESTRICT,
        vinculo_id INTEGER REFERENCES vinculos_externos(id) ON DELETE SET NULL,
        canal TEXT NOT NULL CHECK (canal IN ('CASA', 'FULL')),
        quantidade_pedida INTEGER NOT NULL CHECK (quantidade_pedida > 0),
        fator_quantidade INTEGER NOT NULL DEFAULT 1 CHECK (fator_quantidade > 0),
        estado_estoque TEXT NOT NULL CHECK (
            estado_estoque IN (
                'RESERVADO',
                'DESPACHADO',
                'ENTREGUE',
                'DEVOLUCAO_ABERTA',
                'DEVOLVIDO_FINAL',
                'CANCELADO'
            )
        ),
        fora_de_escopo INTEGER NOT NULL DEFAULT 0 CHECK (fora_de_escopo IN (0, 1)),
        historico_pre_corte INTEGER NOT NULL DEFAULT 0 CHECK (historico_pre_corte IN (0, 1)),
        baixa_despacho_aplicada INTEGER NOT NULL DEFAULT 0 CHECK (baixa_despacho_aplicada IN (0, 1)),
        confirmacao_manual_despacho INTEGER NOT NULL DEFAULT 0 CHECK (confirmacao_manual_despacho IN (0, 1)),
        despachado_em TEXT,
        retorno_confirmado_em TEXT,
        tipo_retorno TEXT CHECK (tipo_retorno IN ('VENDA_OK', 'AVARIADA')),
        pertence_a_kit INTEGER NOT NULL DEFAULT 0 CHECK (pertence_a_kit IN (0, 1)),
        anuncio_id_bruto TEXT,
        titulo_anuncio_bruto TEXT,
        variacao_bruta TEXT,
        sku_bruto TEXT,
        codigo_ml_bruto TEXT,
        variation_id_bruto TEXT,
        status_ml_bruto TEXT,
        descricao_status_bruto TEXT,
        data_evento_efetivo TEXT,
        importacao_id INTEGER REFERENCES importacoes(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX idx_itens_pedido_reserva
        ON itens_pedido(canal, estado_estoque, fora_de_escopo, produto_id)
    """,
    """
    CREATE INDEX idx_itens_pedido_pedido
        ON itens_pedido(pedido_id)
    """,
    """
    CREATE TABLE remessas (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        codigo TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL CHECK (status IN ('ABERTA', 'PARCIAL', 'RECEBIDA', 'ENCERRADA', 'CANCELADA')),
        enviada_em TEXT NOT NULL,
        observacoes TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE itens_remessa (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        remessa_id INTEGER NOT NULL REFERENCES remessas(id) ON DELETE CASCADE,
        produto_id INTEGER NOT NULL REFERENCES produtos(id) ON DELETE RESTRICT,
        codigo_ml TEXT,
        quantidade_enviada INTEGER NOT NULL CHECK (quantidade_enviada > 0),
        quantidade_recebida INTEGER NOT NULL DEFAULT 0 CHECK (quantidade_recebida >= 0),
        quantidade_retornada INTEGER NOT NULL DEFAULT 0 CHECK (quantidade_retornada >= 0),
        quantidade_perdida INTEGER NOT NULL DEFAULT 0 CHECK (quantidade_perdida >= 0),
        CHECK (quantidade_recebida + quantidade_retornada + quantidade_perdida <= quantidade_enviada),
        UNIQUE (remessa_id, produto_id)
    )
    """,
    """
    CREATE TABLE recebimentos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        remessa_id INTEGER NOT NULL REFERENCES remessas(id) ON DELETE CASCADE,
        item_remessa_id INTEGER NOT NULL REFERENCES itens_remessa(id) ON DELETE CASCADE,
        tipo TEXT NOT NULL CHECK (tipo IN ('RECEBIMENTO_FULL', 'RETORNO_LOJA', 'PERDA')),
        quantidade INTEGER NOT NULL CHECK (quantidade > 0),
        recebido_em TEXT NOT NULL,
        motivo TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE movimentacoes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        produto_id INTEGER NOT NULL REFERENCES produtos(id) ON DELETE RESTRICT,
        tipo TEXT NOT NULL CHECK (
            tipo IN (
                'ABERTURA',
                'ENTRADA_COMPRA',
                'VENDA_LOJA_DESPACHO',
                'REMESSA_FULL_SAIDA',
                'REMESSA_FULL_RETORNO',
                'DEVOLUCAO_CASA_OK',
                'DEVOLUCAO_AVARIADA',
                'RETIRADA_FULL_CASA',
                'AJUSTE_CONTAGEM',
                'ESTORNO'
            )
        ),
        delta_fisico INTEGER NOT NULL,
        delta_indisponivel INTEGER NOT NULL DEFAULT 0,
        quantidade_contada INTEGER,
        motivo TEXT,
        referencia_tipo TEXT,
        referencia_id INTEGER,
        estorna_movimentacao_id INTEGER UNIQUE REFERENCES movimentacoes(id),
        alerta_estoque_negativo INTEGER NOT NULL DEFAULT 0 CHECK (alerta_estoque_negativo IN (0, 1)),
        ocorrido_em TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX idx_movimentacoes_produto_data
        ON movimentacoes(produto_id, ocorrido_em, id)
    """,
    """
    CREATE INDEX idx_movimentacoes_ref
        ON movimentacoes(referencia_tipo, referencia_id)
    """,
    """
    CREATE TABLE lotes_posicoes_full (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        importacao_id INTEGER REFERENCES importacoes(id) ON DELETE SET NULL,
        referencia_em TEXT NOT NULL,
        abrangencia TEXT NOT NULL CHECK (abrangencia IN ('completo', 'parcial')),
        observacoes TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE posicoes_full (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        lote_id INTEGER NOT NULL REFERENCES lotes_posicoes_full(id) ON DELETE CASCADE,
        codigo_ml TEXT NOT NULL,
        produto_id INTEGER REFERENCES produtos(id) ON DELETE SET NULL,
        sku_bruto TEXT,
        aptas_venda INTEGER NOT NULL DEFAULT 0 CHECK (aptas_venda >= 0),
        nao_aptas_venda INTEGER NOT NULL DEFAULT 0 CHECK (nao_aptas_venda >= 0),
        temporariamente_nao_aptas INTEGER NOT NULL DEFAULT 0 CHECK (temporariamente_nao_aptas >= 0),
        entrada_pendente INTEGER NOT NULL DEFAULT 0 CHECK (entrada_pendente >= 0),
        em_transferencia INTEGER NOT NULL DEFAULT 0 CHECK (em_transferencia >= 0),
        devolvidas_comprador INTEGER NOT NULL DEFAULT 0 CHECK (devolvidas_comprador >= 0),
        created_at TEXT NOT NULL,
        UNIQUE (lote_id, codigo_ml)
    )
    """,
    """
    CREATE INDEX idx_posicoes_full_codigo
        ON posicoes_full(codigo_ml, lote_id)
    """,
    """
    CREATE TABLE pendencias (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tipo TEXT NOT NULL CHECK (
            tipo IN (
                'VINCULO_PRODUTO',
                'CONFIRMACAO_DESPACHO',
                'DEVOLUCAO_AMBIGUA',
                'ESTOQUE_NEGATIVO',
                'OUTRO'
            )
        ),
        status TEXT NOT NULL DEFAULT 'ABERTA' CHECK (status IN ('ABERTA', 'RESOLVIDA', 'IGNORADA')),
        importacao_id INTEGER REFERENCES importacoes(id) ON DELETE SET NULL,
        item_pedido_id INTEGER REFERENCES itens_pedido(id) ON DELETE CASCADE,
        produto_id INTEGER REFERENCES produtos(id) ON DELETE SET NULL,
        anuncio_id TEXT,
        variacao_normalizada TEXT,
        variacao_bruta TEXT,
        sku_bruto TEXT,
        codigo_ml_bruto TEXT,
        variation_id_bruto TEXT,
        titulo_anuncio_bruto TEXT,
        descricao TEXT NOT NULL,
        payload_json TEXT,
        resolvida_em TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX idx_pendencias_status
        ON pendencias(status, tipo)
    """,
)

SCHEMA_V2_STATEMENTS: tuple[str, ...] = (
    """
    ALTER TABLE pendencias ADD COLUMN chave_referencia TEXT
    """,
    """
    ALTER TABLE pendencias ADD COLUMN origem_relatorio TEXT
    """,
    """
    CREATE UNIQUE INDEX idx_pendencias_aberta_chave
        ON pendencias(tipo, chave_referencia)
        WHERE status = 'ABERTA' AND chave_referencia IS NOT NULL
    """,
    """
    CREATE INDEX idx_lotes_posicoes_full_ref
        ON lotes_posicoes_full(referencia_em DESC, id DESC)
    """,
)

SCHEMA_V3_STATEMENTS: tuple[str, ...] = (
    """
    ALTER TABLE configuracoes ADD COLUMN modo_base TEXT NOT NULL DEFAULT 'REAL'
        CHECK (modo_base IN ('REAL', 'PILOTO_TESTE'))
    """,
)

SCHEMA_V4_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE itens_pedido_componentes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_pedido_id INTEGER NOT NULL REFERENCES itens_pedido(id) ON DELETE CASCADE,
        produto_id INTEGER NOT NULL REFERENCES produtos(id) ON DELETE RESTRICT,
        quantidade_total INTEGER NOT NULL CHECK (quantidade_total > 0),
        quantidade_recebida_ok INTEGER NOT NULL DEFAULT 0 CHECK (quantidade_recebida_ok >= 0),
        quantidade_recebida_avariada INTEGER NOT NULL DEFAULT 0 CHECK (quantidade_recebida_avariada >= 0),
        CHECK (quantidade_recebida_ok + quantidade_recebida_avariada <= quantidade_total),
        UNIQUE (item_pedido_id, produto_id)
    )
    """,
    """
    CREATE INDEX idx_itens_pedido_comp_prod
        ON itens_pedido_componentes(produto_id, item_pedido_id)
    """,
    """
    CREATE TABLE recebimentos_devolucao (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_pedido_id INTEGER NOT NULL REFERENCES itens_pedido(id) ON DELETE CASCADE,
        produto_id INTEGER NOT NULL REFERENCES produtos(id) ON DELETE RESTRICT,
        tipo_retorno TEXT NOT NULL CHECK (tipo_retorno IN ('VENDA_OK', 'AVARIADA')),
        quantidade INTEGER NOT NULL CHECK (quantidade > 0),
        recebido_em TEXT NOT NULL,
        motivo TEXT,
        estornado INTEGER NOT NULL DEFAULT 0 CHECK (estornado IN (0, 1)),
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX idx_rec_dev_item
        ON recebimentos_devolucao(item_pedido_id, produto_id)
    """,
)

SCHEMA_V5_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE config_reposicao (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        lead_time_full_dias INTEGER NOT NULL DEFAULT 12 CHECK (lead_time_full_dias >= 0),
        ciclo_reposicao_full_dias INTEGER NOT NULL DEFAULT 7 CHECK (ciclo_reposicao_full_dias >= 0),
        lead_time_fornecedor_dias INTEGER NOT NULL DEFAULT 5 CHECK (lead_time_fornecedor_dias >= 0),
        ciclo_compra_dias INTEGER NOT NULL DEFAULT 7 CHECK (ciclo_compra_dias >= 0),
        reserva_minima_casa INTEGER NOT NULL DEFAULT 0 CHECK (reserva_minima_casa >= 0),
        horizonte_padrao_semanas INTEGER NOT NULL DEFAULT 2 CHECK (horizonte_padrao_semanas IN (1, 2, 3, 4)),
        nivel_seguranca_padrao TEXT NOT NULL DEFAULT 'NORMAL' CHECK (nivel_seguranca_padrao IN ('NORMAL', 'CONSERVADOR')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE compras_fornecedor (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        produto_id INTEGER NOT NULL REFERENCES produtos(id) ON DELETE RESTRICT,
        quantidade INTEGER NOT NULL CHECK (quantidade > 0),
        status TEXT NOT NULL DEFAULT 'EM_CAMINHO' CHECK (status IN ('EM_CAMINHO', 'RECEBIDA', 'CANCELADA')),
        pedido_em TEXT NOT NULL,
        previsao_chegada_em TEXT,
        recebida_em TEXT,
        movimentacao_id INTEGER UNIQUE REFERENCES movimentacoes(id) ON DELETE RESTRICT,
        observacoes TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        CHECK (
            (status = 'RECEBIDA' AND recebida_em IS NOT NULL AND movimentacao_id IS NOT NULL)
            OR (status != 'RECEBIDA' AND recebida_em IS NULL AND movimentacao_id IS NULL)
        )
    )
    """,
    """
    CREATE INDEX idx_compras_fornecedor_status_prod
        ON compras_fornecedor(status, produto_id)
    """,
    """
    CREATE TABLE historico_saldos_diarios (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        data_referencia TEXT NOT NULL,
        produto_id INTEGER NOT NULL REFERENCES produtos(id) ON DELETE RESTRICT,
        casa_disponivel INTEGER,
        casa_fisico INTEGER,
        casa_reservado INTEGER,
        full_aptas INTEGER,
        full_a_caminho INTEGER,
        casa_status TEXT NOT NULL CHECK (casa_status IN ('DISPONIVEL', 'RUPTURA_CONFIRMADA', 'DESCONHECIDO')),
        full_status TEXT NOT NULL CHECK (full_status IN ('DISPONIVEL', 'RUPTURA_CONFIRMADA', 'DESCONHECIDO')),
        fonte TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (data_referencia, produto_id)
    )
    """,
    """
    CREATE INDEX idx_hist_saldos_prod_data
        ON historico_saldos_diarios(produto_id, data_referencia)
    """,
)

SCHEMA_V9_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE grupos_produtos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        nome TEXT NOT NULL UNIQUE COLLATE NOCASE,
        produto_principal_id INTEGER UNIQUE REFERENCES produtos(id) ON DELETE RESTRICT,
        ativo INTEGER NOT NULL DEFAULT 1 CHECK (ativo IN (0, 1)),
        observacoes TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    ALTER TABLE produtos ADD COLUMN grupo_id INTEGER REFERENCES grupos_produtos(id) ON DELETE SET NULL
    """,
    """
    CREATE INDEX idx_produtos_grupo ON produtos(grupo_id)
    """,
)

SCHEMA_V10_STATEMENTS: tuple[str, ...] = (
    """
    ALTER TABLE configuracoes ADD COLUMN finance_start_month TEXT
    """,
    """
    CREATE TABLE finance_cost_rules (
        valid_from TEXT PRIMARY KEY,
        casa_extra_cents INTEGER NOT NULL DEFAULT 0 CHECK (casa_extra_cents >= 0),
        full_extra_cents INTEGER NOT NULL DEFAULT 0 CHECK (full_extra_cents >= 0),
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE finance_external_cost (
        anuncio_id TEXT NOT NULL,
        valid_from TEXT NOT NULL,
        cents INTEGER CHECK (cents >= 0),
        usa_extras_globais INTEGER NOT NULL DEFAULT 1 CHECK (usa_extras_globais IN (0, 1)),
        label TEXT,
        PRIMARY KEY (anuncio_id, valid_from)
    )
    """,
    """
    ALTER TABLE finance_recurring ADD COLUMN is_variable INTEGER NOT NULL DEFAULT 0 CHECK (is_variable IN (0, 1))
    """,
    """
    ALTER TABLE finance_recurring ADD COLUMN active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1))
    """,
    """
    CREATE TABLE finance_accounts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE COLLATE NOCASE,
        kind TEXT NOT NULL DEFAULT 'CONTA' CHECK (kind IN ('CONTA', 'COFRINHO', 'DINHEIRO', 'OUTRO')),
        active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
        sort_order INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE finance_account_balances (
        month TEXT NOT NULL,
        account_id INTEGER NOT NULL REFERENCES finance_accounts(id) ON DELETE CASCADE,
        cents INTEGER NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (month, account_id)
    )
    """,
    """
    CREATE TABLE finance_month_patrimony (
        month TEXT PRIMARY KEY,
        extra_stock_cents INTEGER NOT NULL DEFAULT 0 CHECK (extra_stock_cents >= 0),
        notes TEXT,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE pf_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        day TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'expense' CHECK (kind IN ('expense', 'income')),
        description TEXT NOT NULL,
        category TEXT NOT NULL,
        cents INTEGER NOT NULL CHECK (cents >= 0),
        notes TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX idx_pf_entries_day ON pf_entries(day)
    """,
    """
    CREATE INDEX idx_pf_entries_category ON pf_entries(category)
    """,
)

SCHEMA_V11_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE finance_vendas_br (
        chave_financeira TEXT PRIMARY KEY,
        numero_venda TEXT NOT NULL,
        pacote_id TEXT,
        data_venda TEXT NOT NULL,
        competencia TEXT NOT NULL,
        mes_tarifas_ml TEXT,
        canal TEXT NOT NULL CHECK (canal IN ('CASA', 'FULL')),
        unidades INTEGER NOT NULL DEFAULT 0 CHECK (unidades >= 0),
        estado_ml_bruto TEXT,
        cancelada_integral INTEGER NOT NULL DEFAULT 0 CHECK (cancelada_integral IN (0, 1)),
        receita_produtos_centavos INTEGER NOT NULL DEFAULT 0,
        acrescimo_liquido_centavos INTEGER NOT NULL DEFAULT 0,
        tarifa_venda_centavos INTEGER NOT NULL DEFAULT 0,
        receita_envio_centavos INTEGER NOT NULL DEFAULT 0,
        tarifa_envio_centavos INTEGER NOT NULL DEFAULT 0,
        descontos_bonus_centavos INTEGER NOT NULL DEFAULT 0,
        cancelamentos_reembolsos_centavos INTEGER NOT NULL DEFAULT 0,
        total_centavos INTEGER,
        importacao_id INTEGER REFERENCES importacoes(id) ON DELETE SET NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX idx_finance_vendas_br_comp
        ON finance_vendas_br(competencia)
    """,
    """
    CREATE INDEX idx_finance_vendas_br_venda
        ON finance_vendas_br(numero_venda)
    """,
    """
    CREATE INDEX idx_finance_vendas_br_pkg
        ON finance_vendas_br(pacote_id)
    """,
)
