import csv
import io
import zipfile
from datetime import date
from secrets import token_urlsafe

from fastapi import HTTPException
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.worksheet.datavalidation import DataValidation
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from database import Contrato, Escola, Grupo, Plano, Usuario, User_grupo, User_esc, select
from dependencies import is_email
from security import cria_hash_senha
from services.planos import invalidar_cache_permissoes
from services.selecao import vigente

COLUNAS = ["Nome", "E-mail", "Escola", "Disciplinas", "Perfil"]


def modelo():
    livro = Workbook()
    folha = livro.active
    folha.title = "Professores"
    folha.append(COLUNAS)
    folha.freeze_panes = "A2"
    folha.sheet_view.showGridLines = True
    folha.auto_filter.ref = "A1:E1001"
    folha.row_dimensions[1].height = 28
    for cel, largura in zip(folha[1], [32, 43, 38, 44, 22]):
        folha.column_dimensions[cel.column_letter].width = largura
        cel.fill = PatternFill("solid", fgColor="423D48")
        cel.font = Font(bold=True, color="FFFFFF")
        cel.alignment = Alignment(vertical="center", indent=1)
    perfis = DataValidation(type="list", formula1='"Professor,Administrador"', showErrorMessage=True)
    perfis.error = "Escolha Professor ou Administrador."
    folha.add_data_validation(perfis)
    perfis.add("E2:E1001")
    guia = livro.create_sheet("Como preencher")
    guia.column_dimensions["A"].width = 28
    guia.column_dimensions["B"].width = 92
    for i, par in enumerate([
        ("MetamorphIA", "Cadastro de profissionais da rede"),
        ("Professores", "Preencha a primeira aba a partir da linha 2. Use uma linha por pessoa."),
        ("E-mail", "Use o endereço institucional exclusivo do profissional. Não inclua senhas."),
        ("Escola", "Copie o nome cadastrado na rede. Separe várias escolas com uma barra vertical |."),
        ("Disciplinas", "Separe as disciplinas com vírgulas. Exemplo: Matemática, Ciências."),
        ("Perfil", "Escolha Professor ou Administrador. A administração da rede abrange toda a rede."),
        ("Privacidade", "Não inclua documentos, dados de alunos, diagnósticos ou observações pedagógicas."),
        ("Exemplo fictício", "Ana Silva • ana@example.org • Escola Horizonte • Artes, História • Professor"),
    ],1):
        guia.append(par)
        guia.row_dimensions[i].height=34
        for c in guia[i]:
            c.fill=PatternFill("solid",fgColor="D9CFFB" if i==1 else ("F2F0F5" if i%2==0 else "FFFFFF"))
            c.font=Font(bold=c.column==1 or i==1,color="352F42")
            c.alignment=Alignment(vertical="center",wrap_text=True,indent=1)
    saida=io.BytesIO()
    livro.save(saida)
    return saida.getvalue()


def linhas(arquivo):
    dados = arquivo.file.read(2_000_001)
    if len(dados)>2_000_000:
        raise HTTPException(413,"Arquivo maior que 2 MB.")
    nome = (arquivo.filename or "").lower()
    if nome.endswith(".csv"):
        texto=dados.decode("utf-8-sig")
        yield from csv.reader(io.StringIO(texto), delimiter=";" if ";" in texto.partition(chr(10))[0] else ",")
    elif nome.endswith(".xlsx"):
        with zipfile.ZipFile(io.BytesIO(dados)) as z:
            if sum(i.file_size for i in z.infolist())>12_000_000:
                raise HTTPException(413,"Planilha muito grande.")
        livro=load_workbook(io.BytesIO(dados),read_only=True,keep_links=False)
        try:
            folha=livro.worksheets[0]
            if (folha.max_column or 0)>5 or (folha.max_row or 0)>1001:
                raise HTTPException(422,"Use o modelo com 5 colunas e até 1000 cadastros.")
            yield from folha.iter_rows(values_only=True, max_col=5, max_row=1002)
        finally:
            livro.close()
    else:
        raise HTTPException(422,"Use XLSX ou CSV em UTF-8.")


def importar(sessao, grupo_id, arquivo, confirmar):
    grupo=sessao.scalar(select(Grupo).filter_by(id_grupo=grupo_id).with_for_update())
    contrato=sessao.get(Contrato,grupo.fk_Contrato_id_cont) if grupo and grupo.fk_Contrato_id_cont else None
    if not contrato or sessao.get(Plano,contrato.fk_Plano_id_plano).nome_plano!="institucional_plus" or not vigente(sessao,contrato,"institucional_plus"):
        raise HTTPException(409,"Selecione uma rede com contrato ativo.")
    escolas={}
    for e in sessao.scalars(select(Escola).filter_by(fk_Grupo_id_grupo=grupo_id)):
        chave=e.nome_escola.strip().casefold()
        escolas[chave]=e.id_escola if chave not in escolas else None
    validos=[]
    erros=[]
    emails=set()
    try:
        dados=linhas(arquivo)
        if list(next(dados))!=COLUNAS:
            raise HTTPException(422,"O cabeçalho não corresponde ao modelo.")
        for i,row in enumerate(dados,2):
            if i>1001:
                raise HTTPException(422,"Limite de 1000 pessoas.")
            valores=[str(v or "").strip() for v in row]
            if not any(valores):
                continue
            if len(valores)!=5 or any(v.startswith(("=", "+", "-", "@")) for v in valores):
                erros.append(f"Linha {i} inválida. Confira as colunas e remova fórmulas.")
                continue
            nome,email,escola,tags,perfil=valores
            email=email.lower()
            ids={escolas.get(n.strip().casefold()) for n in escola.split("|")}
            if not 2<=len(nome)<=150 or not is_email(email) or len(email)>150 or email in emails:
                erros.append(f"Linha {i} com nome ou e-mail inválido ou repetido.")
            elif None in ids or perfil not in ("Professor","Administrador") or len(tags)>500:
                erros.append(f"Linha {i} com escola ambígua, inexistente ou perfil ou disciplinas inválidos.")
            else:
                emails.add(email)
                validos.append(dict(linha=i,nome=nome,email=email,escolas=sorted(ids),perfil=perfil,tags=tags))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422,"Não foi possível ler a planilha. Confira o formato.") from exc
    existentes=set(sessao.scalars(select(func.lower(Usuario.email_usuario)).where(func.lower(Usuario.email_usuario).in_(emails))))
    for item in validos:
        if item["email"] in existentes:
            erros.append("Linha %s com e-mail já cadastrado." % item["linha"])
    validos=[item for item in validos if item["email"] not in existentes]
    atuais=sessao.scalar(select(func.count()).select_from(User_grupo).filter_by(fk_Grupo_id_grupo=grupo_id,papel="professor"))
    if atuais+sum(i["perfil"]=="Professor" for i in validos)>contrato.max_qtd_user:
        erros.append("A quantidade de professores excede o contrato.")
    if not validos and not erros:
        erros.append("Planilha sem registros.")
    resultado={"confirmado":False,"validos":len(validos),"itens":validos,"erros":erros}
    if not confirmar or erros:
        return resultado
    try:
        for item in validos:
            adm=item["perfil"]=="Administrador"
            u=Usuario(nome_usuario=item["nome"],email_usuario=item["email"],
                      senha_usuario=cria_hash_senha(token_urlsafe(32)),tags_usuario=item["tags"],
                      tipo_usuario="adm_institucional" if adm else "prof_institucional")
            sessao.add(u)
            sessao.flush()
            sessao.add(User_grupo(fk_Usuario_id_usuario=u.id_usuario,fk_Grupo_id_grupo=grupo_id,
                                  papel="adm" if adm else "professor",tags_areas=item["tags"]))
            for eid in item["escolas"]:
                sessao.add(User_esc(fk_Usuario_id_usuario=u.id_usuario,fk_Escola_id_escola=eid,
                                    papel="adm" if adm else "professor",pode_chat=not adm,tags_areas=item["tags"]))
        sessao.commit()
    except IntegrityError as exc:
        sessao.rollback()
        raise HTTPException(409,"Os cadastros mudaram. Confira a prévia novamente.") from exc
    invalidar_cache_permissoes()
    return {**resultado,"confirmado":True}
