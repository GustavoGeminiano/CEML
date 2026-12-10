"""Último evento publicado no log padrão do banco aberto."""
import json
from collections import deque
from pathlib import Path


def latest_batch_status(database: Path) -> dict | None:
    database = database.resolve()
    path = database.parent / "logs" / f"{database.name}.importacao-lote.jsonl"
    try:
        with path.open("rb") as stream:
            last = deque(stream, maxlen=1)
        event = json.loads(last[0])
        labels = {"sucesso": "Concluído", "pendencias": "Concluído com pendências",
                  "falha": "Falhou", "iniciada": "Sem conclusão registrada",
                  "preparada": "Sem conclusão registrada"}
        return {"label": labels[event["status"]], "data": event["data"], "erro": event.get("erro")}
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return {"label": "Log ilegível", "data": None}
