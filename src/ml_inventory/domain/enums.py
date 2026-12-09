"""Required Portuguese schema enum values and domain constants."""

from enum import StrEnum


class TipoMovimentacao(StrEnum):
    """Canonical physical home-stock movement types (`movimentacoes.tipo`)."""

    ABERTURA = "ABERTURA"
    ENTRADA_COMPRA = "ENTRADA_COMPRA"
    VENDA_LOJA_DESPACHO = "VENDA_LOJA_DESPACHO"
    REMESSA_FULL_SAIDA = "REMESSA_FULL_SAIDA"
    REMESSA_FULL_RETORNO = "REMESSA_FULL_RETORNO"
    DEVOLUCAO_CASA_OK = "DEVOLUCAO_CASA_OK"
    DEVOLUCAO_AVARIADA = "DEVOLUCAO_AVARIADA"
    RETIRADA_FULL_CASA = "RETIRADA_FULL_CASA"
    AJUSTE_CONTAGEM = "AJUSTE_CONTAGEM"
    ESTORNO = "ESTORNO"


class CanalLogistico(StrEnum):
    """Fulfillment channel for orders (`pedidos.canal` / `itens_pedido.canal`)."""

    CASA = "CASA"
    FULL = "FULL"


class EstadoEstoqueItem(StrEnum):
    """Monotonic stock lifecycle state for order items (`itens_pedido.estado_estoque`)."""

    RESERVADO = "RESERVADO"
    DESPACHADO = "DESPACHADO"
    ENTREGUE = "ENTREGUE"
    DEVOLUCAO_ABERTA = "DEVOLUCAO_ABERTA"
    DEVOLVIDO_FINAL = "DEVOLVIDO_FINAL"
    CANCELADO = "CANCELADO"


class TipoIdentificadorExterno(StrEnum):
    """External mapping key types (`vinculos_externos.tipo_identificador`)."""

    ANUNCIO_VARIACAO = "anuncio_variacao"
    SKU_LOJA = "sku_loja"
    CODIGO_ML = "codigo_ml"
    VARIATION_ID = "variation_id"


class TipoRetorno(StrEnum):
    """Confirmed physical return condition (`itens_pedido.tipo_retorno`)."""

    VENDA_OK = "VENDA_OK"
    AVARIADA = "AVARIADA"


class AbrangenciaLoteFull(StrEnum):
    """Coverage scope of an imported Full inventory snapshot (`lotes_posicoes_full.abrangencia`)."""

    COMPLETO = "completo"
    PARCIAL = "parcial"


class StatusRemessa(StrEnum):
    """Status of a shipment sent to Full (`remessas.status`)."""

    ABERTA = "ABERTA"
    PARCIAL = "PARCIAL"
    RECEBIDA = "RECEBIDA"
    ENCERRADA = "ENCERRADA"
    CANCELADA = "CANCELADA"


class TipoRecebimento(StrEnum):
    """Receipt event type against a Full shipment (`recebimentos.tipo`)."""

    RECEBIMENTO_FULL = "RECEBIMENTO_FULL"
    RETORNO_LOJA = "RETORNO_LOJA"
    PERDA = "PERDA"


class TipoImportacao(StrEnum):
    """Spreadsheet import job types (`importacoes.tipo`)."""

    BOOTSTRAP_ODS = "BOOTSTRAP_ODS"
    VENDAS_BR = "VENDAS_BR"
    ESTOQUE_FULL = "ESTOQUE_FULL"


class StatusImportacao(StrEnum):
    """Lifecycle status of an import job (`importacoes.status`)."""

    PREVISUALIZADA = "PREVISUALIZADA"
    CONFIRMADA = "CONFIRMADA"
    REVERTIDA = "REVERTIDA"
    ERRO = "ERRO"


class TipoPendencia(StrEnum):
    """Pending operator resolution types (`pendencias.tipo`)."""

    VINCULO_PRODUTO = "VINCULO_PRODUTO"
    CONFIRMACAO_DESPACHO = "CONFIRMACAO_DESPACHO"
    DEVOLUCAO_AMBIGUA = "DEVOLUCAO_AMBIGUA"
    ESTOQUE_NEGATIVO = "ESTOQUE_NEGATIVO"
    OUTRO = "OUTRO"


class StatusPendencia(StrEnum):
    """Resolution state of a pending item (`pendencias.status`)."""

    ABERTA = "ABERTA"
    RESOLVIDA = "RESOLVIDA"
    IGNORADA = "IGNORADA"


class ModoBase(StrEnum):
    """Operating mode separating real store data from pilot/testing databases."""

    REAL = "REAL"
    PILOTO_TESTE = "PILOTO_TESTE"


class StatusCompraFornecedor(StrEnum):
    """Lifecycle status of a supplier purchase order (`compras_fornecedor.status`)."""

    EM_CAMINHO = "EM_CAMINHO"
    RECEBIDA = "RECEBIDA"
    CANCELADA = "CANCELADA"


class StatusDisponibilidade(StrEnum):
    """Daily availability classification for censored demand forecasting."""

    DISPONIVEL = "DISPONIVEL"
    RUPTURA_CONFIRMADA = "RUPTURA_CONFIRMADA"
    DESCONHECIDO = "DESCONHECIDO"


class NivelSeguranca(StrEnum):
    """Protection level for discrete replenishment quantiles."""

    NORMAL = "NORMAL"
    CONSERVADOR = "CONSERVADOR"
