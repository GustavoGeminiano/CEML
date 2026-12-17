"""Offline contextual mini-tutorials shown by the `?` help button in each tab."""

from __future__ import annotations

from typing import Any

_HELP_BY_NAV: dict[str, dict[str, Any]] = {
    "resumo": {
        "title": "Resumo Geral do CEFML",
        "summary": "Mostra em uma única tela a situação do estoque de calças, o resultado da loja no mês, seus gastos pessoais e o patrimônio total.",
        "steps": [
            "Confira no bloco de Estoque quantas peças há em casa, no Full e se existe alguma devolução chegando.",
            "Veja no bloco Financeiro da Loja quanto a loja faturou, quanto sobrou após os anúncios (Pós-Ads) e o lucro estimado.",
            "Acompanhe em Finanças Pessoais os seus gastos particulares do mês e clique nos botões para abrir cada área.",
        ],
        "example": "Exemplo: de manhã, abra o Resumo para conferir quantas calças precisam de atenção e se alguma conta do mês ainda está pendente no Financeiro.",
        "tip": "As finanças da loja e os seus gastos pessoais ficam totalmente separados, para nada misturar no resultado.",
    },
    "estoque": {
        "title": "Estoque Atual (Calças)",
        "summary": "Mostra quantas calças você tem em casa (disponíveis, reservadas e avariadas), quantas estão no Full, quantas estão indo e devoluções em trânsito.",
        "steps": [
            "Use a busca ou os filtros de cor e tamanho para achar qualquer peça rapidamente.",
            "Clique em 'Reservado' para ver exatamente quais vendas aguardam envio em casa.",
            "Quando chegar uma devolução, clique no aviso de Devolução em Trânsito para informar se chegou boa ou com avaria.",
        ],
        "example": "Exemplo: se tinha 10 calças Pretas M, vendeu 2 em casa e mandou 2 ao Full, a tela explica a conta certinha até chegar nas 6 de casa.",
        "tip": "Esta aba controla apenas as calças. Outros produtos da loja entram normalmente no Financeiro sem bagunçar a contagem de peças.",
    },
    "financeiro": {
        "title": "Financeiro da Loja (PJ)",
        "summary": "Calcula o lucro real da loja inteira (calças e demais produtos), separa custos de Casa e Full, acompanha Pós-Ads, checklist de contas e patrimônio.",
        "steps": [
            "Escolha o mês e o ano no topo e clique em Consultar.",
            "Confira primeiro o subtotal 'Repasse líquido ML (Você recebeu)' para bater com o aplicativo do Mercado Livre — e depois o CMV, o Ads e as despesas fixas para ver o lucro real.",
            "Em 'Custo das peças', cadastre quanto paga ao fornecedor. O sistema soma automaticamente o custo de Casa (+R$ 2) e o adicional do Full (+R$ 1) — e você pode mudar esses valores pelo botão de fretes quando precisarem reajustar.",
            "Preencha o Checklist de Contas (fixas e variáveis como DAS e Luz), importe ou atualize as tarifas da planilha Vendas BR e anote os saldos das contas/cofrinhos para fechar o patrimônio.",
        ],
        "example": "Exemplo: pagamentos ao fornecedor LOOK entram como Compra de estoque (saem do Caixa, sem descontar duas vezes no Lucro); gastos de anúncio entram em Publicidade (ML Ads).",
        "tip": "Sempre confira o quadro Pós-Ads antes de aumentar o investimento em publicidade no Mercado Livre.",
    },
    "pessoal": {
        "title": "Finanças Pessoais (PF)",
        "summary": "Caderno simples e separado só para os seus gastos e entradas pessoais (Pet Shop, Shopee, Mercado, Saúde, etc.).",
        "steps": [
            "Selecione o mês e o ano no topo para consultar ou lançar.",
            "Preencha Data, Descrição, Categoria e Valor na linha rápida e clique em Adicionar.",
            "Clique em qualquer cartão de categoria (ex.: Pet Shop ou Shopee) para filtrar e ver quanto gastou nela no mês.",
        ],
        "example": "Exemplo: pagou R$ 85,00 no Pet Shop ou comprou R$ 120,00 na Shopee? Lance aqui que nunca altera o lucro nem os fechamentos da loja.",
        "tip": "Você pode editar ou excluir qualquer lançamento pessoal a qualquer momento.",
    },
    "contagem": {
        "title": "Conferir Estoque (Em Casa)",
        "summary": "Permite ajustar rapidamente a quantidade real contada na prateleira de casa em uma única passada.",
        "steps": [
            "Digite ou use os botões - / + para informar exatamente quantas peças você contou na prateleira.",
            "Se alguma peça estiver estragada/avariada, atualize o campo de avariadas.",
            "Informe o motivo da conferência e salve as alterações.",
        ],
        "example": "Exemplo: o sistema marcava 8 calças, mas você contou 7 na prateleira; digite 7 e o sistema calcula a diferença de -1 peça automaticamente.",
        "tip": "Sempre informe o número total que está na prateleira hoje, e não quanto quer somar ou tirar.",
    },
    "reposicao": {
        "title": "Planejar Reposição",
        "summary": "Mostra quais calças precisam ser enviadas de casa para o Full e quais precisam ser compradas do fornecedor, com base no ritmo real de vendas.",
        "steps": [
            "Escolha para quantas semanas deseja ter cobertura (1 a 4 semanas) e o nível de proteção.",
            "Olhe primeiro a lista 'Enviar ao Full' para saber o que já está acabando lá.",
            "Veja em 'Comprar do fornecedor' o que está faltando tanto em casa quanto no Full.",
        ],
        "example": "Exemplo: se vende 10 calças por semana e só restam 5 entre Full e trânsito, a tela avisa o risco de acabar antes da próxima caixa chegar.",
        "tip": "Você pode exportar a lista em Excel (.xlsx) para levar na hora de separar caixas ou fazer pedido.",
    },
    "graficos": {
        "title": "Gráficos de Vendas",
        "summary": "Mostra a evolução de unidades vendidas, faturamento e comparação entre canais (Casa vs Full) no período escolhido.",
        "steps": [
            "Escolha a data inicial e final no filtro do topo.",
            "Opcionalmente, selecione uma ou mais calças específicas para comparar.",
            "Passe o mouse sobre os pontos do gráfico para ver os valores exatos de cada dia.",
        ],
        "example": "Exemplo: compare os últimos 30 dias antes e depois de ativar uma campanha de Ads ou enviar uma remessa ao Full.",
        "tip": "Quanto mais atualizada a planilha Vendas BR, mais precisos ficam os gráficos.",
    },
    "grupos": {
        "title": "Grupos de Produtos",
        "summary": "Une anúncios diferentes do Mercado Livre que usam a mesma calça física da prateleira de casa.",
        "steps": [
            "Confira as sugestões automáticas de produtos iguais e aceite com um clique.",
            "Para criar ou juntar manualmente, escolha o nome principal e marque os itens irmãos.",
            "Quando definir o custo de um grupo no Financeiro, todas as peças do grupo recebem o mesmo custo.",
        ],
        "example": "Exemplo: se você vende a mesma Legging Preta M em dois anúncios diferentes, agrupe os dois para contar um único saldo em casa.",
        "tip": "Unificar os anúncios iguais evita contar a mesma calça duas vezes na prateleira.",
    },
    "pendencias": {
        "title": "Fila de Pendências",
        "summary": "Reúne vendas ou códigos do Full que ainda precisam de um clique seu para saber a qual calça pertencem ou se são de outro produto.",
        "steps": [
            "Use 'Auto-vincular calças' para ligar automaticamente o que o sistema já reconheceu.",
            "Para peças que não são calças (biquínis, regatas, kits sem controle), clique em 'Fora de escopo' — elas vão para o Financeiro sem mexer no estoque. Se marcar alguma peça por engano, abra a aba 'Fora de escopo' para trazê-la de volta.",
            "Resolva também eventuais confirmações de despacho ou devoluções ambíguas.",
        ],
        "example": "Exemplo: criou um anúncio novo ontem? Na primeira importação ele aparece aqui uma vez para você escolher a calça certa e pronto.",
        "tip": "Depois de vincular, o sistema reaplica tudo sozinho sem precisar enviar a planilha de novo.",
    },
    "importar": {
        "title": "Importação de Planilhas",
        "summary": "É por aqui que você traz as vendas (Vendas BR) e o saldo oficial do Full (Estoque Geral do Full) para o CEFML.",
        "steps": [
            "Baixe no Mercado Livre as planilhas Excel (.xlsx) de Vendas BR e Estoque Geral do Full.",
            "Arraste ou selecione os arquivos no envio rápido e clique em Atualizar agora.",
            "Depois de importar a Vendas BR, vá em Financeiro -> 'Importar tarifas e bonificações' para atualizar as taxas do mês.",
        ],
        "example": "Exemplo: toda semana ou todo dia de manhã, baixe a Vendas BR atualizada — o sistema ignora o que já foi importado e aplica só as novidades.",
        "tip": "Não se preocupe com datas repetidas entre planilhas: o CEFML protege contra duplicações automaticamente.",
    },
    "remessas": {
        "title": "Remessas ao Full",
        "summary": "Registra as caixas de calças enviadas da sua casa até o centro de distribuição Full e acompanha o recebimento.",
        "steps": [
            "Antes de mandar uma caixa ao Full, registre os modelos e quantidades em 'Nova remessa'.",
            "O sistema tira as peças de Casa e coloca em 'Em trânsito para o Full'.",
            "Quando o Full confirmar a entrada, abra a remessa e registre o recebimento (ou perda/retorno).",
        ],
        "example": "Exemplo: enviou 30 calças hoje e o Full recebeu 28 na terça; 28 entram no Full e 2 ficam marcadas para conferência.",
        "tip": "Sempre confira a remessa depois de importar o Estoque Geral do Full.",
    },
    "movimentacoes": {
        "title": "Lançamentos em Casa",
        "summary": "Registra entradas de compras de fornecedor, retiradas vindas do Full e histórico de movimentações físicas em casa.",
        "steps": [
            "Quando chegar mercadoria nova do fornecedor (ex.: LOOK), lance a entrada das peças aqui.",
            "Se trouxe peças de volta do Full para casa, use 'Retirada do Full'.",
            "Consulte abaixo a lista com data, motivo e quantidade de cada movimentação.",
        ],
        "example": "Exemplo: recebeu 40 calças do fornecedor hoje? Lance aqui para somar imediatamente no disponível em casa.",
        "tip": "Se digitar errado, use a aba Estorno para desfazer com segurança sem perder o histórico.",
    },
    "cadastros": {
        "title": "Cadastros de Peças, Kits e Vínculos",
        "summary": "Permite cadastrar novas calças, montar kits (ex.: kit 2 calças) e gerenciar os vínculos com anúncios do Mercado Livre.",
        "steps": [
            "Cadastre uma peça física nova informando código, nome, cor e tamanho.",
            "Para kits, informe quais calças entram na composição e quantas unidades saem por venda.",
            "Confira ou adicione manualmente vínculos entre anúncios/SKUs e peças.",
        ],
        "example": "Exemplo: um kit com 2 Leggings Pretas M baixa automaticamente 2 peças do estoque físico a cada venda.",
        "tip": "Prefira importar a Vendas BR primeiro — na maioria das vezes o próprio sistema cadastra as calças novas sozinho.",
    },
    "estorno": {
        "title": "Estorno Guiado",
        "summary": "Desfaz um lançamento de estoque feito por engano, criando uma correção registrada e auditável.",
        "steps": [
            "Localize o lançamento incorreto na lista de movimentações recentes.",
            "Clique em Estornar e informe o motivo da correção.",
            "Confira o saldo atualizado na aba Estoque.",
        ],
        "example": "Exemplo: lançou entrada de 20 peças mas eram apenas 10? Estorne o lançamento de 20 e registre os 10 corretos.",
        "tip": "Cada movimentação só pode ser estornada uma única vez.",
    },
    "backup": {
        "title": "Backup e Restauração",
        "summary": "Guarda cópias de segurança automáticas e manuais de todo o seu estoque e finanças (inclusive na pasta do OneDrive/nuvem).",
        "steps": [
            "Configure uma pasta secundária (como OneDrive) para ter cópia fora deste computador.",
            "Clique em 'Fazer backup agora' sempre antes de mudanças grandes.",
            "Se precisar voltar atrás, escolha um backup da lista e clique em Restaurar.",
        ],
        "example": "Exemplo: salvando os backups no OneDrive, mesmo se o computador estragar você não perde nenhum dado.",
        "tip": "O CEFML também faz backup automático antes de qualquer atualização de versão.",
    },
    "atualizacoes": {
        "title": "Atualizações do Sistema",
        "summary": "Verifica se existe uma nova versão do CEFML publicada no GitHub e atualiza com backup automático.",
        "steps": [
            "Clique em 'Verificar atualizações agora'.",
            "Se houver nova versão disponível no Windows, clique em 'Baixar e atualizar agora'.",
            "Aguarde alguns segundos sem fechar o navegador até o programa reiniciar.",
        ],
        "example": "Exemplo: sempre que sair uma melhoria nova, você atualiza em um clique sem precisar reinstalar nada.",
        "tip": "Seus dados, estoque, finanças da loja e gastos pessoais são mantidos intactos.",
    },
    "mercadolivre": {
        "title": "Conta do Mercado Livre",
        "summary": "Área técnica opcional para conexão por API. No fluxo atual por planilhas, não é necessário conectar nada aqui.",
        "steps": [
            "Como o seu CEFML trabalha 100% por planilhas, basta usar a aba Importação no dia a dia.",
            "Se um dia optar por conexão automática, as instruções de credenciais ficam aqui.",
        ],
        "example": "Exemplo: você pode deixar esta tela desconectada e importar normalmente as planilhas Excel baixadas do painel do Mercado Livre.",
        "tip": "Use a aba Importação para vendas e estoque Full.",
    },
    "cadastros_api": {
        "title": "Cadastros API",
        "summary": "Tela auxiliar usada apenas quando há conexão direta com a API do Mercado Livre.",
        "steps": [
            "Sem API conectada, use a aba Importação e a Fila de Pendências para manter os vínculos.",
        ],
        "example": "Exemplo: ao importar a Vendas BR, todos os anúncios novos aparecem automaticamente em Pendências.",
        "tip": "No dia a dia sem API, esta aba não precisa ser usada.",
    },
}

_DEFAULT_HELP: dict[str, Any] = {
    "title": "Ajuda do CEFML",
    "summary": "Controle de Estoque e Finanças Mercado Livre — tudo salvo automaticamente no computador.",
    "steps": [
        "Use o menu superior ou o botão ☰ no canto esquerdo para navegar entre Resumo, Estoque, Financeiro e Pessoal.",
        "Importe as planilhas Vendas BR e Estoque Full na aba Importação sempre que precisar atualizar.",
        "Em caso de dúvida sobre qualquer tela, clique no botão ? no topo direito.",
    ],
    "example": "Exemplo: confira o Resumo ao iniciar o dia para ver estoque, finanças da loja e gastos pessoais em segundos.",
    "tip": "Sempre mantenha uma pasta de backup configurada em Mais opções → Backup.",
}


def get_page_help(active_nav: str) -> dict[str, Any]:
    """Return the localized mini-tutorial dictionary for a given navigation section."""
    return _HELP_BY_NAV.get(active_nav, _DEFAULT_HELP)
