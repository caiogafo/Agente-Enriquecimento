from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    KeepTogether,
    PageBreak,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)


OUT = Path(__file__).resolve().parents[1] / "output/pdf/Relario_Projeto_Agente_Enriquecimento_Semana_1.pdf"

NAVY = colors.HexColor("#263F51")
INK = colors.HexColor("#18212B")
SLATE = colors.HexColor("#526170")
MUTED = colors.HexColor("#677887")
LINE = colors.HexColor("#D7DEE4")
PALE = colors.HexColor("#F1F4F6")
GREEN = colors.HexColor("#176B55")
AMBER = colors.HexColor("#A45A13")


styles = getSampleStyleSheet()
styles.add(ParagraphStyle(name="Kicker", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=9, leading=11, textColor=AMBER, spaceAfter=14))
styles.add(ParagraphStyle(name="TitleCustom", parent=styles["Title"], fontName="Helvetica-Bold", fontSize=25, leading=28, textColor=INK, spaceAfter=6))
styles.add(ParagraphStyle(name="Subtitle", parent=styles["Normal"], fontName="Helvetica", fontSize=10.5, leading=15, textColor=SLATE, spaceAfter=10))
styles.add(ParagraphStyle(name="Intro", parent=styles["Normal"], fontName="Helvetica", fontSize=9.2, leading=13, textColor=SLATE, spaceAfter=12))
styles.add(ParagraphStyle(name="H1Custom", parent=styles["Heading1"], fontName="Helvetica-Bold", fontSize=15, leading=18, textColor=INK, spaceBefore=10, spaceAfter=6))
styles.add(ParagraphStyle(name="BodyCustom", parent=styles["BodyText"], fontName="Helvetica", fontSize=9.1, leading=12.8, textColor=INK, spaceAfter=6))
styles.add(ParagraphStyle(name="Small", parent=styles["BodyText"], fontName="Helvetica", fontSize=8.1, leading=10.6, textColor=SLATE, spaceAfter=4))
styles.add(ParagraphStyle(name="Cell", parent=styles["BodyText"], fontName="Helvetica", fontSize=7.8, leading=10.1, textColor=INK))
styles.add(ParagraphStyle(name="CellBold", parent=styles["BodyText"], fontName="Helvetica-Bold", fontSize=7.8, leading=10.1, textColor=INK))
styles.add(ParagraphStyle(name="Footer", parent=styles["Normal"], fontName="Helvetica", fontSize=7.5, leading=9, textColor=SLATE))


def P(text, style="BodyCustom"):
    return Paragraph(text, styles[style])


def cell(text, bold=False):
    return P(text, "CellBold" if bold else "Cell")


def standard_table(data, widths, header=True):
    table = Table(data, colWidths=widths, repeatRows=1 if header else 0, hAlign="LEFT")
    commands = [
        ("GRID", (0, 0), (-1, -1), 0.35, LINE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]
    if header:
        commands += [("BACKGROUND", (0, 0), (-1, 0), NAVY), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white)]
        for col in range(len(data[0])):
            data[0][col] = P(data[0][col], "CellBold")
        commands += [("BACKGROUND", (0, 1), (-1, -1), colors.white)]
        for row in range(1, len(data)):
            if row % 2 == 0:
                commands.append(("BACKGROUND", (0, row), (-1, row), PALE))
    table.setStyle(TableStyle(commands))
    return table


def footer(canvas, doc):
    canvas.saveState()
    w, _ = A4
    canvas.setStrokeColor(LINE)
    canvas.setLineWidth(0.5)
    canvas.line(18 * mm, 15 * mm, w - 18 * mm, 15 * mm)
    canvas.setFont("Helvetica", 7.5)
    canvas.setFillColor(SLATE)
    canvas.drawString(18 * mm, 9.5 * mm, "Relatório de acompanhamento • Agente-Enriquecimento")
    canvas.drawRightString(w - 18 * mm, 9.5 * mm, f"{doc.page}")
    canvas.restoreState()


def build():
    OUT.parent.mkdir(parents=True, exist_ok=True)
    doc = BaseDocTemplate(
        str(OUT), pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm,
        topMargin=17 * mm, bottomMargin=21 * mm, title="Relatório Projeto Agente Enriquecimento Semana 1",
        author="Codex",
    )
    frame = Frame(doc.leftMargin, doc.bottomMargin, doc.width, doc.height, id="normal")
    doc.addPageTemplates([PageTemplate(id="main", frames=frame, onPage=footer)])

    story = [
        P("RELATÓRIO DE ACOMPANHAMENTO", "Kicker"),
        P("Projeto Agente-Enriquecimento", "TitleCustom"),
        P("Sendero Invest • Semana 1: 12 a 18/11/2026 • Corte: 18/11/2026", "Subtitle"),
        P("Este relatório aplica a estrutura do modelo fornecido ao estado verificável do repositório local. Os dados abaixo não representam aceite operacional, liberação para produção ou validação definitiva das informações enriquecidas.", "Intro"),

        P("1 Foco do período e principais avanços", "H1Custom"),
        P("<b>Foco:</b> consolidar o MVP local capaz de importar alvos, separar classes, localizar evidências, preparar análise assistida e gerar planilhas novas para revisão humana.", "BodyCustom"),
        P("<b>Situação:</b> em andamento. O fluxo principal está implementado e há saídas geradas para o caso Banco Crefisul. A etapa de análise automática por modelo não foi executada no artefato registrado: o modo rápido preservou evidências, mas enviou 0 registros ao modelo. A validação externa e o aceite da área permanecem a confirmar.", "BodyCustom"),
        P("<b>Avanço verificável:</b> foram identificados 66 registros importados, 54 de RESTITUIÇÃO e 12 de TRABALHISTA; 1 linha foi ignorada por estar sem credor. Também foram geradas duas planilhas finais por classe em 18/11/2026.", "BodyCustom"),

        P("2 Entregas e correções", "H1Custom"),
        standard_table([
            ["Entrega", "Desenvolvido", "Verificado no repositório", "Validação da área"],
            [cell("Importação da fila", True), cell("Concluído"), cell("66 registros; 1 ignorado por CREDORES vazio"), cell("Não registrada")],
            [cell("Separação por classe", True), cell("Concluído"), cell("54 RESTITUIÇÃO e 12 TRABALHISTA"), cell("Não registrada")],
            [cell("Busca e preservação de evidências", True), cell("Concluído no pipeline"), cell("Análise registrada para 66 registros; 47 têm candidatos de documento/identificador"), cell("Revisão humana necessária")],
            [cell("Análise AgentScope/modelo", True), cell("Integrado; não executado nesta saída"), cell("records_sent_to_model = 0; provider = evidence_only"), cell("Não aplicável nesta execução")],
            [cell("Geração das planilhas de carga", True), cell("Concluído"), cell("2 arquivos finais, um por classe, com manifesto"), cell("Não registrada")],
            [cell("Interface web e GUI", True), cell("Implementada"), cell("Código presente; compileall concluído"), cell("Teste de uso não registrado")],
        ], [39 * mm, 28 * mm, 66 * mm, 39 * mm]),
        Spacer(1, 6),
        P("<b>Correções/decisões técnicas da semana:</b> o fluxo mantém os originais sem sobrescrita, grava campos automatizados como números, deixa campos sem evidência em branco e oferece modo rápido para preservar evidências sem executar inferências locais.", "Small"),
        P("<b>Evidências locais:</b> data/working/banco-crefisul/resumo.json; data/working/banco-crefisul/analise-cessoes-agent.json; data/outputs/banco-crefisul-corrigido-final/manifesto-carga.json.", "Small"),

        P("3 Uso do sistema e resultados dos testes", "H1Custom"),
        P("<b>Resultado:</b> a verificação estática do código foi concluída com <b>compileall: OK</b>. O pacote instalado registra AgentScope 2.0.11, openpyxl 3.1.5, pypdf 7.0.1 e ollama 0.6.3. Não foi encontrada uma suíte de testes formal no repositório.", "BodyCustom"),
        P("<b>Uso em dados de trabalho:</b> o pipeline processou a fila Banco Crefisul e produziu saídas por classe. Isso demonstra geração de artefatos locais, mas não comprova operação contínua, qualidade dos dados, aprovação jurídica/comercial ou uso em produção.", "BodyCustom"),
        P("<b>Limites:</b> as 66 análises estão marcadas para revisão humana; 21 registros possuem valor CPF/CNPJ preenchido no artefato de análise e 47 possuem candidatos, mas candidatos não são identidades confirmadas. O relatório não transforma esses resultados em aceite.", "BodyCustom"),
        PageBreak(),

        P("Pendências e próximas entregas", "Kicker"),
        P("Continuação da Semana 1", "TitleCustom"),
        P("4 Pendências e dependências", "H1Custom"),
        standard_table([
            ["Pendência ou risco", "Impacto e próximo passo", "Condução"],
            [cell("Validação humana dos 66 registros", True), cell("Impossibilita considerar CPF/CNPJ, cessão, advogado ou evidência como confirmado. Revisar amostra e registrar aceite/rejeição por registro."), cell("A definir")],
            [cell("Execução real do AgentScope", True), cell("A saída atual usa evidence_only e 0 inferências. Decidir se haverá execução local com modelo disponível e guardar o log da execução."), cell("Desenvolvimento + validação")],
            [cell("Testes automatizados", True), cell("Reduz risco de regressão em importação, busca e geração de XLSX. Criar testes mínimos para filas, campos vazios, classes e não sobrescrita."), cell("Desenvolvimento")],
            [cell("Dependência de fontes externas", True), cell("Caminhos SMB e documentos do Painel não são reprodutíveis apenas com o repositório. Confirmar disponibilidade e escopo de leitura."), cell("Responsável pelo ambiente")],
        ], [47 * mm, 93 * mm, 32 * mm]),
        Spacer(1, 6),
        P("<b>Critério de liberação:</b> não considerar o MVP liberado para produção até que a execução seja reproduzível no ambiente autorizado, os testes mínimos passem, as evidências sejam revisadas por pessoa responsável e os campos/saídas tenham aceite registrado.", "BodyCustom"),

        P("5 Decisões necessárias", "H1Custom"),
        P("<b>D01 • Qual modo será usado como padrão?</b> Escolher entre (a) modo rápido, que preserva evidências e deixa a conclusão para revisão humana, ou (b) execução AgentScope com modelo local. Recomendação técnica nesta fase: manter modo rápido como padrão até haver testes e critérios de avaliação do modelo. Decisor e prazo: a confirmar.", "BodyCustom"),
        P("<b>D02 • Quais fontes estão autorizadas para a primeira operação?</b> Confirmar Painel Sendero, pasta de documentos e eventual Originação, sempre em leitura. Sem essa confirmação, o resultado deve permanecer como artefato de desenvolvimento.", "BodyCustom"),
        P("<b>D03 • Qual é o aceite mínimo por registro?</b> Definir se basta evidência documental, se exige confirmação de CPF/CNPJ, e quem aprova divergências e múltiplos candidatos.", "BodyCustom"),

        P("6 Próximas entregas e cronograma", "H1Custom"),
        standard_table([
            ["Entrega", "Responsável e validação", "Previsão", "Condição de conclusão"],
            [cell("Criar testes automatizados do núcleo", True), cell("Desenvolvimento; revisão técnica"), cell("Estimativa: próxima semana"), cell("Testes de importação, classes, evidência e geração aprovados")],
            [cell("Reexecutar pipeline em ambiente autorizado", True), cell("Desenvolvimento; validação da área"), cell("A confirmar"), cell("Fontes acessíveis, manifesto e logs reproduzíveis")],
            [cell("Revisar amostra dos 66 registros", True), cell("Área responsável pelos dados"), cell("A confirmar"), cell("Amostra definida, decisões registradas e falsos candidatos tratados")],
            [cell("Definir padrão de operação e liberação", True), cell("Decisor do projeto; participação técnica"), cell("A confirmar"), cell("D01-D03 respondidas e critério de aceite publicado")],
        ], [48 * mm, 48 * mm, 33 * mm, 43 * mm]),
        Spacer(1, 6),
        P("<b>Leitura do cronograma:</b> as datas acima são estimativas ou estão explicitamente “a confirmar”; nenhuma delas representa compromisso aprovado. O foco do próximo período é transformar a execução demonstrada em fluxo reprodutível, testado e revisável.", "Small"),

        PageBreak(),
        P("Notas de evidência e escopo", "Kicker"),
        P("Como ler este reporte", "TitleCustom"),
        P("O conteúdo foi elaborado a partir do estado disponível no projeto local e da estrutura do PDF de referência. O documento separa implementação, verificação técnica, revisão humana e aceite operacional. Quando não havia evidência no repositório, o campo foi mantido como “não registrada” ou “a confirmar”.", "Intro"),
        P("Artefatos consultados", "H1Custom"),
        standard_table([
            ["Artefato", "O que sustenta"],
            [cell("README.md", True), cell("Escopo do MVP, fluxo previsto, regras de preservação e opções de interface/modelo.")],
            [cell("data/working/banco-crefisul/resumo.json", True), cell("66 registros importados, distribuição por classe e 1 linha ignorada.")],
            [cell("data/working/banco-crefisul/analise-cessoes-agent.json", True), cell("Modo evidence_only, 0 registros enviados ao modelo, 66 análises e necessidade de revisão humana.")],
            [cell("data/outputs/banco-crefisul-corrigido-final/manifesto-carga.json", True), cell("Duas planilhas finais e distribuição de 54/12 registros por classe.")],
            [cell("src/sendero_enriquecimento/*.py", True), cell("Implementação do importador, busca, enriquecimento, análise, saídas, GUI e web.")],
        ], [72 * mm, 100 * mm]),
        Spacer(1, 14),
        P("<b>Conclusão executiva:</b> o projeto já possui um MVP local funcional para preparar e gerar planilhas de enriquecimento, com preservação de evidências e revisão humana. O próximo marco não é “mais código” isoladamente: é comprovar a execução no ambiente autorizado, cobrir o núcleo com testes e obter critérios de aceite para os dados enriquecidos.", "BodyCustom"),
        Spacer(1, 18),
        P("Documento preparado em 19/11/2026. Nome solicitado: Relario_Projeto_Agente_Enriquecimento_Semana_1.", "Small"),
    ]
    doc.build(story)


if __name__ == "__main__":
    build()
    print(OUT)
