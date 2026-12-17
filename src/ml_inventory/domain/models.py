"""Domain value objects and read models."""

from __future__ import annotations

from dataclasses import dataclass, field

from ml_inventory.domain.enums import (
    AbrangenciaLoteFull,
    CanalLogistico,
    EstadoEstoqueItem,
    NivelSeguranca,
    StatusCompraFornecedor,
    StatusDisponibilidade,
    StatusRemessa,
    TipoIdentificadorExterno,
    TipoImportacao,
    TipoMovimentacao,
    TipoRetorno,
)


@dataclass(frozen=True)
class Product:
    """Physical product or kit definition stored in `produtos`."""

    id: int
    codigo_interno: str
    nome: str
    modelo: str | None = None
    cor: str | None = None
    tamanho: str | None = None
    categoria: str = "CALCA"
    eh_kit: bool = False
    controla_estoque: bool = True
    fora_de_escopo: bool = False
    ativo: bool = True
    origem_ods_aba: str | None = None
    origem_ods_bloco: str | None = None
    origem_ods_rotulo: str | None = None
    grupo_id: int | None = None
    grupo_nome: str | None = None


@dataclass(frozen=True)
class ProductGroup:
    """Logical home-stock group unifying equivalent physical products/listings."""

    id: int
    nome: str
    produto_principal_id: int
    ativo: bool = True
    observacoes: str | None = None
    members: tuple[Product, ...] = ()


@dataclass(frozen=True)
class KitComponentSpec:
    """Component line of a kit (`kits_componentes`)."""

    componente_produto_id: int | None
    quantidade: int
    controla_estoque: bool
    nome_acessorio: str | None = None


@dataclass(frozen=True)
class ExternalLink:
    """External Mercado Livre identifier mapped to a product or marked out of scope."""

    id: int
    produto_id: int | None
    tipo_identificador: TipoIdentificadorExterno
    valor_identificador: str
    anuncio_id: str | None = None
    variacao_normalizada: str | None = None
    variacao_original: str | None = None
    fator_quantidade: int = 1
    fora_de_escopo: bool = False
    confirmado: bool = True


@dataclass(frozen=True)
class StockBalance:
    """Derived home-stock balance for a physical product."""

    produto_id: int
    codigo_interno: str
    nome: str
    fisico: int
    reservado: int
    indisponivel: int
    disponivel: int
    em_transito_full: int
    alerta_estoque_negativo: bool
    devolucoes_em_transito: int = 0


@dataclass(frozen=True)
class MovementRecord:
    """Physical home-stock movement (`movimentacoes`)."""

    id: int
    produto_id: int
    tipo: TipoMovimentacao
    delta_fisico: int
    delta_indisponivel: int
    quantidade_contada: int | None
    motivo: str | None
    referencia_tipo: str | None
    referencia_id: int | None
    estorna_movimentacao_id: int | None
    alerta_estoque_negativo: bool
    ocorrido_em: str


@dataclass(frozen=True)
class OrderItemRecord:
    """Persisted order line (`itens_pedido`)."""

    id: int
    pedido_id: int
    numero_venda: str
    chave_item_externa: str
    produto_id: int | None
    vinculo_id: int | None
    canal: CanalLogistico
    quantidade_pedida: int
    fator_quantidade: int
    estado_estoque: EstadoEstoqueItem
    fora_de_escopo: bool
    historico_pre_corte: bool
    baixa_despacho_aplicada: bool
    confirmacao_manual_despacho: bool
    despachado_em: str | None = None
    retorno_confirmado_em: str | None = None
    tipo_retorno: TipoRetorno | None = None


@dataclass(frozen=True)
class OrderItemInput:
    """Input payload for registering or syncing an order item."""

    numero_venda: str
    chave_item_externa: str
    data_venda: str
    canal: CanalLogistico
    quantidade_pedida: int
    estado_alvo: EstadoEstoqueItem
    produto_id: int | None = None
    vinculo_id: int | None = None
    fator_quantidade: int = 1
    fora_de_escopo: bool = False
    pacote_id: str | None = None
    eh_pacote: bool = False
    pertence_a_kit: bool = False
    anuncio_id_bruto: str | None = None
    titulo_anuncio_bruto: str | None = None
    variacao_bruta: str | None = None
    sku_bruto: str | None = None
    codigo_ml_bruto: str | None = None
    variation_id_bruto: str | None = None
    status_ml_bruto: str | None = None
    descricao_status_bruto: str | None = None
    data_evento_efetivo: str | None = None
    confirmacao_manual: bool = False
    despachado_em: str | None = None
    observado_em: str | None = None
    receita_produtos_centavos: int | None = None
    receita_fonte: str | None = None


@dataclass(frozen=True)
class StockExplanation:
    """Breakdown explaining balance changes between opening/last count and now."""

    produto_id: int
    codigo_interno: str
    desde_em: str | None
    saldo_inicial: int
    deltas_por_tipo: dict[str, int] = field(default_factory=dict)
    saldo_atual: int = 0
    reservado_atual: int = 0
    indisponivel_atual: int = 0
    disponivel_atual: int = 0
    em_transito_full: int = 0


@dataclass(frozen=True)
class ShipmentItemInput:
    """Input line when creating a shipment to Full."""

    produto_id: int
    quantidade_enviada: int
    codigo_ml: str | None = None


@dataclass(frozen=True)
class ShipmentSummary:
    """Read summary for a Full shipment."""

    id: int
    codigo: str
    status: StatusRemessa
    enviada_em: str
    total_enviada: int
    total_recebida: int
    total_retornada: int
    total_perdida: int
    total_pendente: int


@dataclass(frozen=True)
class FullPositionEntry:
    """Single unique `codigo_ml` balance within an official Full lot."""

    codigo_ml: str
    aptas_venda: int = 0
    nao_aptas_venda: int = 0
    temporariamente_nao_aptas: int = 0
    entrada_pendente: int = 0
    em_transferencia: int = 0
    devolvidas_comprador: int = 0
    produto_id: int | None = None
    sku_bruto: str | None = None
    titulo_produto: str | None = None
    anuncios: tuple[str, ...] = ()


@dataclass(frozen=True)
class FullPositionSnapshot:
    """Latest official Full stock snapshot for a `codigo_ml`."""

    codigo_ml: str
    lote_id: int
    referencia_em: str
    abrangencia: AbrangenciaLoteFull
    aptas_venda: int
    nao_aptas_venda: int
    temporariamente_nao_aptas: int
    entrada_pendente: int
    em_transferencia: int
    devolvidas_comprador: int
    produto_id: int | None


@dataclass(frozen=True)
class ParsedVendasBrRow:
    """Normalized, PII-free order line extracted from a `Vendas BR` spreadsheet."""

    row_number: int
    numero_venda: str
    chave_item_externa: str
    data_venda: str
    canal: CanalLogistico | None
    quantidade_pedida: int
    estado_alvo: EstadoEstoqueItem | None
    is_ambiguous_status: bool = False
    ambiguity_reason: str | None = None
    dispatch_evidence: bool = False
    return_evidence: bool = False
    pacote_id: str | None = None
    eh_pacote: bool = False
    pertence_a_kit: bool = False
    anuncio_id_bruto: str | None = None
    titulo_anuncio_bruto: str | None = None
    variacao_bruta: str | None = None
    sku_bruto: str | None = None
    variation_id_bruto: str | None = None
    status_ml_bruto: str | None = None
    descricao_status_bruto: str | None = None
    data_evento_efetivo: str | None = None
    despachado_em: str | None = None
    observado_em: str | None = None
    receita_produtos_centavos: int | None = None
    receita_fonte: str | None = None
    acrescimo_liquido_centavos: int | None = None
    tarifa_venda_centavos: int | None = None
    tarifa_envio_centavos: int | None = None
    mes_tarifas: str | None = None
    requer_revisao_troca: bool = False
    bonificacao_envio_centavos: int | None = None
    receita_envio_centavos: int | None = None
    descontos_bonus_centavos: int | None = None
    reembolso_centavos: int | None = None
    total_centavos: int | None = None
    preco_unitario_centavos: int | None = None


@dataclass(frozen=True)
class ParsedVendasBrPackageFinance:
    """Consolidated financial charges/credits from a multi-item package header row."""

    pacote_id: str
    data_venda: str
    mes_tarifas: str | None = None
    canal: CanalLogistico | None = None
    estado_ml_bruto: str | None = None
    unidades: int = 0
    has_exchanges: bool = False
    receita_produtos_centavos: int | None = None
    acrescimo_liquido_centavos: int | None = None
    tarifa_venda_centavos: int | None = None
    receita_envio_centavos: int | None = None
    tarifa_envio_centavos: int | None = None
    descontos_bonus_centavos: int | None = None
    reembolso_centavos: int | None = None
    total_centavos: int | None = None
    bonificacao_envio_centavos: int | None = None


@dataclass(frozen=True)
class ParsedVendasBrReport:
    """Sanitized parse result for a `Vendas BR` XLSX file."""

    nome_arquivo: str
    arquivo_hash: str
    data_referencia: str | None
    periodo_inicio: str | None
    periodo_fim: str | None
    total_linhas_lidas: int
    pacotes_pai_ignorados: int
    items: tuple[ParsedVendasBrRow, ...]
    avisos: tuple[str, ...] = ()
    pacotes_financeiro: tuple[ParsedVendasBrPackageFinance, ...] = ()


@dataclass(frozen=True)
class ParsedEstoqueFullReport:
    """Complete sanitized parse result for an `Estoque Geral Full` XLSX file."""

    nome_arquivo: str
    arquivo_hash: str
    referencia_em: str
    total_linhas_lidas: int
    entries: tuple[FullPositionEntry, ...]


@dataclass(frozen=True)
class ImportPreviewResult:
    """Read-only preview summary before confirming a spreadsheet import."""

    tipo: TipoImportacao
    nome_arquivo: str
    arquivo_hash: str
    ja_importado_identico: bool
    data_referencia: str | None
    periodo_inicio: str | None
    periodo_fim: str | None
    abrangencia: AbrangenciaLoteFull | None
    total_itens: int
    novos: int
    atualizados: int
    ja_importados: int
    fora_escopo: int
    pendentes: int
    pacotes_pai_ignorados: int = 0
    detalhes_pendentes: tuple[dict[str, object], ...] = ()
    avisos: tuple[str, ...] = ()
    produtos_cadastrados: int = 0


@dataclass(frozen=True)
class ImportExecutionResult:
    """Transactional result returned after confirming a spreadsheet import."""

    importacao_id: int
    tipo: TipoImportacao
    nome_arquivo: str
    arquivo_hash: str
    data_referencia: str | None
    periodo_inicio: str | None
    periodo_fim: str | None
    abrangencia: AbrangenciaLoteFull | None
    lote_full_id: int | None
    novos_aplicados: int
    atualizados_aplicados: int
    ja_importados_ignorados: int
    fora_escopo_registrados: int
    pendencias_abertas: int
    pacotes_pai_ignorados: int = 0
    sugestoes_recebimento_full: tuple[dict[str, object], ...] = ()
    avisos: tuple[str, ...] = ()
    produtos_cadastrados: int = 0


@dataclass(frozen=True)
class ReapplyResult:
    """Summary of reapplying open sanitized pending items without the original spreadsheet."""

    resolvidas: int
    ainda_abertas: int
    itens_aplicados: int
    lotes_full_vinculados: int


@dataclass(frozen=True)
class ReplenishmentConfig:
    """Singleton replenishment parameters (`config_reposicao`)."""

    lead_time_full_dias: int = 12
    ciclo_reposicao_full_dias: int = 7
    lead_time_fornecedor_dias: int = 5
    ciclo_compra_dias: int = 7
    reserva_minima_casa: int = 0
    horizonte_padrao_semanas: int = 2
    nivel_seguranca_padrao: NivelSeguranca = NivelSeguranca.NORMAL
    updated_at: str | None = None


@dataclass(frozen=True)
class SupplierPurchase:
    """Supplier purchase order in transit or received (`compras_fornecedor`)."""

    id: int
    produto_id: int
    codigo_interno: str
    produto_nome: str
    quantidade: int
    status: StatusCompraFornecedor
    pedido_em: str
    previsao_chegada_em: str | None = None
    recebida_em: str | None = None
    movimentacao_id: int | None = None
    observacoes: str | None = None
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True)
class DailyBalanceSnapshot:
    """Daily São Paulo local balance & availability snapshot (`historico_saldos_diarios`)."""

    data_referencia: str
    produto_id: int
    casa_disponivel: int | None
    casa_fisico: int | None
    casa_reservado: int | None
    full_aptas: int | None
    full_a_caminho: int | None
    casa_status: StatusDisponibilidade
    full_status: StatusDisponibilidade
    fonte: str
    created_at: str = ""
    updated_at: str = ""
