"""Descoberta e montagem automática dos compartilhamentos SMB via GVFS (gio mount)."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Callable

SMB_SERVER = "10.100.0.3"
DEFAULT_SMB_SHARES = ("originacao", "ferramentas", "juridico", "publico")


def gvfs_root() -> Path:
    return Path(f"/run/user/{os.getuid()}/gvfs")


def mounted_smb_roots(server: str = SMB_SERVER) -> list[Path]:
    root = gvfs_root()
    if not root.is_dir():
        return []
    return sorted(
        path for path in root.glob(f"smb-share:server={server},share=*")
        if path.is_dir()
    )


def ensure_smb_shares_mounted(
    shares: tuple[str, ...] = DEFAULT_SMB_SHARES,
    server: str = SMB_SERVER,
    progress: Callable[[str], None] | None = None,
    timeout: int = 15,
) -> list[Path]:
    """Garante que os compartilhamentos SMB configurados estejam montados no GVFS."""
    existing = mounted_smb_roots(server)
    existing_names = {path.name.casefold() for path in existing}
    missing = [
        share for share in shares
        if f"smb-share:server={server},share={share}".casefold() not in existing_names
    ]
    if not missing:
        return existing

    gio = shutil.which("gio")
    if not gio:
        if progress:
            progress("Comando 'gio' não encontrado; usando compartilhamentos SMB já montados.")
        return existing

    smb_user = os.getenv("SMB_USER", "").strip()
    smb_domain = os.getenv("SMB_DOMAIN", "").strip()
    smb_password = os.getenv("SMB_PASSWORD", "").strip()
    stdin_payload = None
    if smb_user and smb_password:
        stdin_payload = f"{smb_user}\n{smb_domain}\n{smb_password}\n"

    for share in missing:
        uri = f"smb://{server}/{share}"
        if progress:
            progress(f"Montando compartilhamento SMB ausente: {uri}")
        try:
            subprocess.run(
                [gio, "mount", uri],
                input=stdin_payload,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            if progress:
                progress(f"Não foi possível montar automaticamente {uri}; seguindo com os compartilhamentos disponíveis.")

    return mounted_smb_roots(server)
