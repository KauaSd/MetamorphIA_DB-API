import json
from datetime import date, timedelta
from collections import Counter
from fastapi import HTTPException
from pydantic import BaseModel
from database import (Aluno, Assinatura, Contrato, Escola, Grupo, Plano,
                      SelecaoPlano, Session, Turma, User_cont, User_esc, User_grupo, Usuario, select)


class Escolha(BaseModel):
    escolas: set[int]
    turmas: set[int]
    alunos: set[int]


def vigente(sessao, contrato, plano):
    plano = getattr(plano, 'nome_plano', plano)
    if not contrato or contrato.status_contrato != "ativo":
        return False
    if plano == "normal" or not contrato.data_fim or contrato.data_fim >= date.today():
        return True
    if plano == "institucional_plus" or contrato.data_fim + timedelta(days=3) < date.today():
        return False
    return bool(sessao.scalar(select(Assinatura).filter_by(
        contrato_id=contrato.id_cont, estado="authorized")))


def _limites(escolas, turmas, alunos):
    return (len(escolas) > 3 or max(Counter(turmas.values()).values(), default=0) > 2
            or max(Counter(alunos.values()).values(), default=0) > 5)


def situacao(sessao: Session, uid: int):
    chave = ("selecao", uid)
    if chave in sessao.info:
        return sessao.info[chave]
    contratos = sessao.scalars(select(Contrato).join(Plano, Plano.id_plano == Contrato.fk_Plano_id_plano)
        .join(User_cont, User_cont.fk_Contrato_id_cont == Contrato.id_cont)
        .where(User_cont.fk_Usuario_id_usuario == uid, Plano.nome_plano == "pro",
               Contrato.status_contrato.in_(["ativo","vencido"])).order_by(Contrato.id_cont.desc())).all()
    ativo = any(vigente(sessao,c,"pro") for c in contratos)
    ciclo = contratos[0].id_cont if contratos else 0
    escolha = sessao.get(SelecaoPlano,uid) if ciclo else None
    if escolha and escolha.ciclo != ciclo:
        escolha = None
    arquivos = json.loads(escolha.arquivados) if escolha else {}
    bloqueio = escolha.confirmada + timedelta(days=90) if escolha else None
    estado = {"disponivel":bool(ciclo),"pro_ativo":ativo,"ciclo":ciclo,"obrigatoria":False,
              "liberada_em":bloqueio,"arquivados":arquivos}
    if ciclo:
        escolas = set(sessao.scalars(select(Escola.id_escola)
            .join(Grupo,Grupo.id_grupo==Escola.fk_Grupo_id_grupo)
            .outerjoin(Contrato,Contrato.id_cont==Escola.fk_Contrato_id_cont)
            .outerjoin(Plano,Plano.id_plano==Contrato.fk_Plano_id_plano)
            .where(Grupo.fk_Usuario_id_usuario==uid,
                   (Plano.nome_plano.in_(["normal","pro"])) | Plano.id_plano.is_(None))))
        turmas = dict(sessao.execute(select(Turma.id_turma,Turma.fk_Escola_id_escola)
                       .where(Turma.fk_Escola_id_escola.in_(escolas))).all())
        alunos = dict(sessao.execute(select(Aluno.id_aluno,Aluno.fk_Turma_id_turma)
                       .where(Aluno.fk_Turma_id_turma.in_(turmas))).all())
        estado.update(escolas=sorted(escolas), turmas=turmas, alunos=alunos)
        estado["obrigatoria"] = not ativo and _limites(
            escolas-set(arquivos.get("escolas",[])),
            {k:v for k,v in turmas.items() if k not in arquivos.get("turmas",[])},
            {k:v for k,v in alunos.items() if k not in arquivos.get("alunos",[])})
    sessao.info[chave] = estado
    return estado


def salvar(sessao: Session, uid: int, dados: Escolha):
    sessao.scalar(select(Usuario).filter_by(id_usuario=uid).with_for_update())
    estado = situacao(sessao, uid)
    if not estado["disponivel"]:
        raise HTTPException(403, "Nenhum ciclo Pro para selecionar.")
    if estado["liberada_em"] and estado["liberada_em"] > date.today() and not estado["obrigatoria"]:
        raise HTTPException(409, "A seleção só pode ser alterada após 90 dias.")
    escolas, turmas, alunos = estado["escolas"], estado["turmas"], estado["alunos"]
    if (not dados.escolas.issubset(escolas) or any(turmas.get(k) not in dados.escolas for k in dados.turmas)
            or any(alunos.get(k) not in dados.turmas for k in dados.alunos)):
        raise HTTPException(422, "Selecione somente registros pessoais e seus respectivos vínculos.")
    if _limites(dados.escolas, {k:turmas[k] for k in dados.turmas}, {k:alunos[k] for k in dados.alunos}):
        raise HTTPException(422, "Escolha até 3 escolas, 2 turmas por escola e 5 alunos por turma.")
    arquivos = {tipo:sorted(set(estado[tipo])-getattr(dados,tipo)) for tipo in ("escolas","turmas","alunos")}
    sessao.merge(SelecaoPlano(usuario_id=uid, ciclo=estado["ciclo"], confirmada=date.today(),
                              arquivados=json.dumps(arquivos)))
    sessao.commit()
    sessao.info.pop(("selecao",uid),None)
    return situacao(sessao, uid)


def bloqueados(sessao, uid, tipo):
    estado = situacao(sessao,uid)
    if estado["pro_ativo"]:
        return set()
    if estado["obrigatoria"]:
        return set(estado[tipo])
    return set(estado["arquivados"].get(tipo, []))


def exigir_escrita_institucional(sessao, tipo, item):
    consulta = (select(Contrato).select_from(Escola)
                .join(Contrato, Escola.fk_Contrato_id_cont == Contrato.id_cont)
                .join(Plano, Contrato.fk_Plano_id_plano == Plano.id_plano)
                .where(Plano.nome_plano == "institucional"))
    if tipo == "escolas":
        consulta = consulta.where(Escola.id_escola == item)
    else:
        consulta = consulta.join(Turma, Turma.fk_Escola_id_escola == Escola.id_escola)
        if tipo == "turmas":
            consulta = consulta.where(Turma.id_turma == item)
        elif tipo == "alunos":
            consulta = consulta.join(Aluno, Aluno.fk_Turma_id_turma == Turma.id_turma).where(Aluno.id_aluno == item)
        else:
            raise ValueError(tipo)
    contrato = sessao.scalar(consulta)
    if contrato and not vigente(sessao, contrato, "institucional"):
        raise HTTPException(403, "Escola disponível apenas para consulta. A administração precisa renovar o plano institucional.")


def exigir_ativo(sessao, uid, tipo, item):
    exigir_escrita_institucional(sessao, tipo, item)
    if item in bloqueados(sessao,uid,tipo):
        raise HTTPException(403,"Registro arquivado. Disponível apenas para consulta.")


def exigir_rede_vigente(sessao, usuario):
    if usuario.tipo_usuario not in ("adm_institucional", "prof_institucional"):
        return
    contratos = sessao.scalars(
        select(Contrato)
        .join(Grupo, Grupo.fk_Contrato_id_cont == Contrato.id_cont)
        .join(User_grupo, User_grupo.fk_Grupo_id_grupo == Grupo.id_grupo)
        .join(Plano, Plano.id_plano == Contrato.fk_Plano_id_plano)
        .where(User_grupo.fk_Usuario_id_usuario == usuario.id_usuario,
               Plano.nome_plano == "institucional_plus")
    )
    contratos = contratos.all()
    # Cadastros legados do Institucional comum também usavam prof_institucional.
    if not contratos and usuario.tipo_usuario == "prof_institucional":
        comum = sessao.scalar(select(User_esc)
            .join(Escola, Escola.id_escola == User_esc.fk_Escola_id_escola)
            .join(Contrato, Contrato.id_cont == Escola.fk_Contrato_id_cont)
            .join(Plano, Plano.id_plano == Contrato.fk_Plano_id_plano)
            .where(User_esc.fk_Usuario_id_usuario == usuario.id_usuario,
                   Plano.nome_plano == "institucional"))
        if comum:
            return
    if any(vigente(sessao, c, "institucional_plus") for c in contratos):
        return
    if usuario.tipo_usuario == "adm_institucional":
        raise HTTPException(403, "Contrato da rede inativo. Entre em contato com a MetamorphIA para renovar o acesso.")
    raise HTTPException(403, "Acesso institucional inativo. Procure a administração da rede.")
