from __future__ import annotations

import json
import re
import shutil
from datetime import date
from pathlib import Path
from typing import Any

from .importer import slug


def _filename_part(value: str) -> str:
    return re.sub(r"\s+", " ", str(value).strip()).upper()


def create_load_workbooks(
    template: Path,
    queue_json: Path,
    output_dir: Path,
    campaign: str,
    output_date: date | None = None,
) -> dict[str, Any]:
    """Cria cópias novas da template, sem editar ou sobrescrever a original."""
    if not template.is_file():
        raise ValueError(f"Template não encontrada: {template}")
    if not queue_json.is_file():
        raise ValueError(f"Fila não encontrada: {queue_json}")

    payload = json.loads(queue_json.read_text(encoding="utf-8"))
    records = payload.get("records", [])
    classes = sorted({record.get("class") for record in records if record.get("class")})
    if not classes:
        raise ValueError("A fila não contém classes para gerar planilhas")

    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = (output_date or date.today()).strftime("%d_%m_%Y")
    outputs: list[str] = []
    for class_name in classes:
        filename = f"({_filename_part(campaign)} - {_filename_part(class_name)}) PLANILHA DE CARGA {stamp}.xlsx"
        destination = output_dir / filename
        if destination.exists():
            raise FileExistsError(
                f"A planilha já existe e não será sobrescrita: {destination}"
            )
        shutil.copy2(template, destination)
        outputs.append(str(destination))

    manifest = {
        "template": str(template),
        "queue": str(queue_json),
        "campaign": campaign,
        "type": "PLANILHA DE CARGA",
        "outputs": outputs,
        "records_by_class": {
            class_name: sum(1 for record in records if record.get("class") == class_name)
            for class_name in classes
        },
    }
    (output_dir / "manifesto-carga.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return manifest
