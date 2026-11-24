from __future__ import annotations

import os
import queue
import threading
import traceback
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .agentscope_analysis import analyze_cessions_with_agentscope
from .enrichment import enrich_queue_from_panel
from .gemini import build_reviewer_from_env, load_project_env
from .importer import import_targets, slug
from .outputs import create_load_workbooks


PANEL_RELATIVE = "ferramentas/PAINEL SENDERO"
TEMPLATE_NAME = "(XXXXXXXXXX- XXXXXXXXXX)PLANILHA DE CARGA ou ATUALIZAÇÃO.xlsx"
APPROVED_RELATIVE = "originacao/3. TECNOLOGIA E ENRIQUECIMENTO/ORIGINAÇÃO 5.0/ENRIQUECIMENTO/APROVADAS"


def _gvfs_share(share: str) -> Path:
    return Path(f"/run/user/{os.getuid()}/gvfs/smb-share:server=10.100.0.3,share={share}")


def _default_panel() -> Path:
    return _gvfs_share(PANEL_RELATIVE)


def _default_template() -> Path:
    candidates = [
        _gvfs_share("originacao") / "3. TECNOLOGIA E ENRIQUECIMENTO/ORIGINAÇÃO 5.0/ENRIQUECIMENTO/TEMPLATES" / TEMPLATE_NAME,
        Path.home() / "Documentos" / TEMPLATE_NAME,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    # Mantém a mensagem de erro útil caso a montagem ainda não esteja disponível.
    return candidates[0]


def _approved_templates(campaign: str) -> dict[str, Path]:
    approved = _gvfs_share(APPROVED_RELATIVE) / campaign
    if not approved.is_dir():
        return {}
    result: dict[str, Path] = {}
    for path in approved.glob("*.xlsx"):
        if path.name.startswith("~$") or "PLANILHA DE CARGA" not in path.name.upper():
            continue
        stem = path.stem.casefold()
        if "restitui" in stem:
            result["RESTITUIÇÃO"] = path
        elif "trabalh" in stem:
            result["TRABALHISTA"] = path
    return result


class SenderoApp(tk.Tk):
    """Interface local para o fluxo de enriquecimento da Sendero."""

    def __init__(self) -> None:
        super().__init__()
        load_project_env()
        self.title("Sendero Invest — Agente de Enriquecimento")
        self.geometry("1120x760")
        self.minsize(900, 620)
        self._events: queue.Queue[tuple[str, object]] = queue.Queue()
        self._running = False
        self.run_button: ttk.Button | None = None
        self.progress: ttk.Progressbar | None = None

        self.target_var = tk.StringVar()
        self.campaign_var = tk.StringVar()
        self.case_sheet_var = tk.StringVar()
        self.model_options = {
            "AgentScope + Gemini 4 Carbon": ("gemini", "gemini-4-carbon"),
            "AgentScope + Gemini 4 Neon": ("gemini", "gemini-4-neon"),
            "AgentScope + Qwen 3.5 — 4B": ("ollama", "qwen3.5:4b"),
            "AgentScope + Qwen 2.5 — 3B": ("ollama", "qwen2.5:3b"),
            "AgentScope + Hermes 3 — 3B": ("ollama", "hermes3:3b"),
            "Hermes Agent + Qwen 3.5 — 4B": ("hermes_agent", "qwen3.5:4b"),
        }
        default_model = "gemini-4-carbon" if os.getenv("GEMINI_API_KEY", "").strip() else "qwen3.5:4b"
        configured_model = os.getenv("AGENTSCOPE_MODEL", default_model)
        configured_label = next(
            (label for label, (_, model) in self.model_options.items() if model == configured_model),
            "AgentScope + Gemini 4 Carbon" if os.getenv("GEMINI_API_KEY", "").strip() else "AgentScope + Qwen 3.5 — 4B",
        )
        self.model_var = tk.StringVar(value=configured_label)
        self.max_results_var = tk.IntVar(value=100)
        self.creditors_var = tk.StringVar()
        self.status_var = tk.StringVar(value="Pronto")

        self._build_style()
        self._build_ui()
        self.after(150, self._drain_events)

    def _build_style(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Title.TLabel", font=("TkDefaultFont", 18, "bold"))
        style.configure("Section.TLabelframe.Label", font=("TkDefaultFont", 10, "bold"))
        style.configure("Action.TButton", padding=(10, 7))

    def _build_ui(self) -> None:
        root = ttk.Frame(self, padding=16)
        root.pack(fill="both", expand=True)
        ttk.Label(root, text="Agente de Enriquecimento", style="Title.TLabel").pack(anchor="w")
        ttk.Label(root, text="Fluxo local: alvos → documentos → análise → planilhas de carga").pack(anchor="w", pady=(2, 14))

        content = ttk.Frame(root)
        content.pack(fill="both", expand=True)

        config = ttk.LabelFrame(content, text="Campanha", style="Section.TLabelframe", padding=12)
        config.pack(fill="x")
        self._path_row(config, 0, "Planilha de alvos", self.target_var, "file")
        self._text_row(config, 1, "Nome da campanha", self.campaign_var)
        self._path_row(config, 2, "Ficha do processo (opcional)", self.case_sheet_var, "file")
        ttk.Label(
            config,
            text="Painel Sendero, template e pastas técnicas são configurados automaticamente.",
        ).grid(row=3, column=0, columnspan=3, sticky="w", pady=(10, 4))

        options = ttk.LabelFrame(content, text="Agente", style="Section.TLabelframe", padding=12)
        options.pack(fill="x", pady=(12, 0))
        ttk.Label(options, text="Modelo").grid(row=0, column=0, sticky="w", padx=(0, 10), pady=4)
        ttk.Combobox(
            options,
            textvariable=self.model_var,
            values=list(self.model_options),
            state="readonly",
        ).grid(row=0, column=1, columnspan=2, sticky="ew", pady=4)
        self._text_row(options, 1, "Máximo de evidências por credor", self.max_results_var)
        self._text_row(options, 2, "Credores para análise (opcional; separados por vírgula)", self.creditors_var)
        ttk.Label(options, text="O modelo não substitui as evidências: a análise deve citar páginas e marcar incertezas.").grid(row=3, column=0, columnspan=3, sticky="w", pady=(8, 0))

        for column in range(3):
            config.columnconfigure(column, weight=1)
            options.columnconfigure(column, weight=1)

        self.run_button = ttk.Button(content, text="Executar enriquecimento", command=self._run_pipeline, style="Action.TButton")
        self.run_button.pack(fill="x", pady=(12, 0))

        status = ttk.LabelFrame(content, text="Atividade", style="Section.TLabelframe", padding=8)
        status.pack(fill="both", expand=True, pady=(18, 0))
        self.log = tk.Text(status, height=18, wrap="word", state="disabled", background="#101820", foreground="#e8f0f2", insertbackground="white")
        scrollbar = ttk.Scrollbar(status, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=scrollbar.set)
        self.log.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.progress = ttk.Progressbar(status, mode="indeterminate")
        self.progress.pack(fill="x", pady=(8, 0))
        ttk.Label(root, textvariable=self.status_var, anchor="w").pack(fill="x", pady=(8, 0))

    def _text_row(self, parent: ttk.Widget, row: int, label: str, variable: tk.Variable) -> None:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=4)
        ttk.Entry(parent, textvariable=variable).grid(row=row, column=1, columnspan=2, sticky="ew", pady=4)

    def _path_row(self, parent: ttk.Widget, row: int, label: str, variable: tk.StringVar, kind: str) -> None:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=4)
        ttk.Entry(parent, textvariable=variable).grid(row=row, column=1, sticky="ew", pady=4)
        command = lambda: self._choose_path(variable, kind)
        ttk.Button(parent, text="Escolher…", command=command).grid(row=row, column=2, padx=(8, 0), pady=4)

    def _choose_path(self, variable: tk.StringVar, kind: str) -> None:
        selected = filedialog.askdirectory() if kind == "dir" else filedialog.askopenfilename(
            filetypes=[("Planilhas Excel", "*.xlsx *.xls"), ("Todos os arquivos", "*")]
        )
        if selected:
            variable.set(selected)

    def _action_button(self, parent: ttk.Frame, row: int, text: str, command, hint: str) -> None:
        box = ttk.Frame(parent, padding=5)
        box.grid(row=row // 2, column=row % 2, sticky="ew")
        button = ttk.Button(box, text=text, command=command, style="Action.TButton")
        button.pack(fill="x")
        ttk.Label(box, text=hint, wraplength=430).pack(anchor="w", pady=(3, 0))

    def _log(self, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log.configure(state="normal")
        self.log.insert("end", f"[{stamp}] {message}\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _run(self, label: str, function) -> None:
        if self._running:
            messagebox.showinfo("Operação em andamento", "Aguarde a operação atual terminar.")
            return
        self._running = True
        self.status_var.set(label + "…")
        self._log(label + " iniciado")
        if self.run_button is not None:
            self.run_button.configure(state="disabled")
        if self.progress is not None:
            self.progress.start(12)

        def worker() -> None:
            try:
                result = function()
                self._events.put(("success", result))
            except Exception as error:  # mantém o erro visível sem fechar a interface
                self._events.put(("error", f"{error}\n\n{traceback.format_exc()}"))

        threading.Thread(target=worker, daemon=True).start()

    def _values(self) -> tuple[Path, str, Path | None, Path, Path | dict[str, Path], Path, Path]:
        target = Path(self.target_var.get().strip())
        campaign = self.campaign_var.get().strip()
        case_sheet = Path(self.case_sheet_var.get().strip()) if self.case_sheet_var.get().strip() else None
        project = Path.cwd()
        panel = _default_panel()
        template = _default_template()
        campaign_slug = slug(campaign).lower() or "campanha"
        queue_dir = project / "data" / "working" / campaign_slug
        output_dir = project / "data" / "outputs" / campaign_slug
        if not campaign:
            raise ValueError("Informe o nome da campanha")
        return target, campaign, case_sheet, panel, template, queue_dir, output_dir

    def _run_pipeline(self) -> None:
        def run():
            def progress(message: str) -> None:
                self._events.put(("progress", message))

            progress("1/4 Validando arquivos e configurações…")
            target, campaign, case_sheet, panel, template, queue_dir, output_dir = self._values()
            progress(f"1/4 Importando alvos da campanha {campaign}…")
            import_summary = import_targets(target, queue_dir, campaign, case_sheet)
            progress(
                f"1/4 Importação concluída: {import_summary.get('records_imported', 0)} registros "
                f"em {len(import_summary.get('by_class', {}))} classes."
            )
            progress("2/4 Procurando pastas correspondentes no Painel e na Originação…")
            enrich_summary = enrich_queue_from_panel(
                panel,
                queue_dir / "fila.json",
                queue_dir / "fila-enriquecida-servidor.json",
                self.max_results_var.get(),
                progress=progress,
                identity_reviewer=build_reviewer_from_env(),
            )
            progress(
                f"2/4 Busca concluída: {enrich_summary.get('counts', {}).get('LOCALIZADO', 0)} "
                f"localizados em {len(enrich_summary.get('matched_folders', []))} pastas."
            )
            provider, model = self.model_options[self.model_var.get()]
            os.environ["AGENTSCOPE_PROVIDER"] = provider
            os.environ["AGENTSCOPE_MODEL"] = model
            names = [name.strip() for name in self.creditors_var.get().split(",") if name.strip()]
            progress(f"3/4 Analisando cessões com {self.model_var.get()}…")
            agent_summary = analyze_cessions_with_agentscope(
                queue_dir / "fila-enriquecida-servidor.json",
                queue_dir / "analise-cessoes-agent.json",
                names,
                lambda current, total, creditor: progress(
                    f"3/4 Analisando credor {current}/{total}: {creditor}"
                ),
            )
            progress(f"3/4 Análise concluída: {agent_summary.get('records', 0)} registros processados.")
            progress("4/4 Criando cópias novas das planilhas de carga…")
            workbook_summary = create_load_workbooks(
                template,
                queue_dir / "fila-enriquecida-servidor.json",
                output_dir,
                campaign,
            )
            progress(f"4/4 Geração concluída: {len(workbook_summary.get('outputs', []))} planilhas.")
            return {
                "importados": import_summary.get("records_imported"),
                "localizados": enrich_summary.get("counts", {}).get("LOCALIZADO"),
                "analisados": agent_summary.get("records"),
                "planilhas": workbook_summary.get("outputs", []),
            }

        self._run("Enriquecimento completo", run)

    def _import_targets(self) -> None:
        def run():
            target, campaign, case_sheet, _, _, queue_dir, _ = self._values()
            return import_targets(target, queue_dir, campaign, case_sheet)
        self._run("Importação dos alvos", run)

    def _enrich_panel(self) -> None:
        def run():
            _, _, _, panel, _, queue_dir, _ = self._values()
            return enrich_queue_from_panel(
                panel,
                queue_dir / "fila.json",
                queue_dir / "fila-enriquecida-servidor.json",
                self.max_results_var.get(),
                identity_reviewer=build_reviewer_from_env(),
            )
        self._run("Busca no Painel Sendero", run)

    def _analyze(self) -> None:
        def run():
            _, _, _, _, _, queue_dir, _ = self._values()
            provider, model = self.model_options[self.model_var.get()]
            os.environ["AGENTSCOPE_PROVIDER"] = provider
            os.environ["AGENTSCOPE_MODEL"] = model
            names = [name.strip() for name in self.creditors_var.get().split(",") if name.strip()]
            return analyze_cessions_with_agentscope(queue_dir / "fila-enriquecida-servidor.json", queue_dir / "analise-cessoes-agent.json", names)
        self._run("Análise de cessões com AgentScope", run)

    def _create_workbooks(self) -> None:
        def run():
            _, campaign, _, _, template, queue_dir, output_dir = self._values()
            return create_load_workbooks(template, queue_dir / "fila-enriquecida-servidor.json", output_dir, campaign)
        self._run("Geração das planilhas de carga", run)

    def _drain_events(self) -> None:
        try:
            while True:
                kind, payload = self._events.get_nowait()
                if kind == "progress":
                    self._log(str(payload))
                    continue
                self._running = False
                if self.run_button is not None:
                    self.run_button.configure(state="normal")
                if self.progress is not None:
                    self.progress.stop()
                if kind == "success":
                    self.status_var.set("Concluído")
                    self._log("Concluído: " + str(payload))
                else:
                    self.status_var.set("Erro — veja o log")
                    self._log("ERRO:\n" + str(payload))
                    messagebox.showerror("Erro na operação", str(payload).split("\n\n", 1)[0])
        except queue.Empty:
            pass
        self.after(150, self._drain_events)


def main() -> None:
    app = SenderoApp()
    app.mainloop()

