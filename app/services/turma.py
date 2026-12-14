from services.disciplinas import normalizar_chave_disciplina
from services.selecao import exigir_escrita_institucional, exigir_ativo, bloqueados
import json
from database import (
    Escola,
    IntegrityError,
    OperationalError,
    Session,
    Turma,
    TurmaProfessor,
    Usuario,
    select,
    turmas,
)
from fastapi import HTTPException, status
from schemas.schemas import Turma as TurmaRequest
from services.planos import obter_contexto_escola, obter_escola_padrao_usuario


def _normalizar_disciplinas_lista(valor) -> list[str]:
    if valor is None:
        return []
    itens = valor.split(",") if isinstance(valor, str) else list(valor)
    limpos: list[str] = []
    vistos: set[str] = set()
    for item in itens:
        txt = str(item or "").strip()
        chave = normalizar_chave_disciplina(txt)
        if chave and chave not in vistos:
            vistos.add(chave)
            limpos.append(txt)
    return limpos


def parsear_disciplinas_turma(raw: str | None) -> list[str]:
    if not raw or not str(raw).strip():
        return []
    txt = str(raw).strip()
    if txt.startswith("["):
        try:
            data = json.loads(txt)
            if isinstance(data, list):
                return _normalizar_disciplinas_lista(data)
        except Exception:
            pass
    return _normalizar_disciplinas_lista(txt)


def obter_disciplinas_turma_para_usuario(
    sessao: Session,
    turma: Turma,
    id_usuario: int | None = None,
) -> list[str]:
    if id_usuario is not None:
        vinc = sessao.execute(
            select(TurmaProfessor).where(
                TurmaProfessor.fk_Turma_id_turma == turma.id_turma,
                TurmaProfessor.fk_Usuario_id_usuario == id_usuario,
            )
        ).scalars().first()
        if vinc and vinc.disciplinas_json:
            especificas = parsear_disciplinas_turma(vinc.disciplinas_json)
            if especificas:
                return especificas
    return parsear_disciplinas_turma(getattr(turma, "disciplinas_json", None))


def _disciplinas_obrigatorias(valor) -> list[str]:
    disciplinas = _normalizar_disciplinas_lista(valor)
    if not disciplinas:
        raise HTTPException(status_code=422, detail="Selecione pelo menos uma matéria para a turma.")
    return disciplinas


def AdicionarTurma(sessao: Session, form: TurmaRequest, id_prof: int):
    try:
        usuario = sessao.get(Usuario, id_prof)
        if not usuario:
            raise HTTPException(status_code=404, detail="Usuário não encontrado")

        if usuario.tipo_usuario == "prof_institucional":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Professores institucionais não podem criar ou alterar turmas.",
            )

        id_escola = form.id_escola
        if not id_escola:
            escola_padrao = obter_escola_padrao_usuario(sessao, usuario)
            id_escola = escola_padrao.id_escola

        ctx = obter_contexto_escola(sessao, id_prof, id_escola)

        # Em escolas Institucional e Institucional+, apenas o adm pode configurar turmas
        if ctx["papel"] not in ("adm", "adm_sistema"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Apenas o administrador da escola pode criar ou editar turmas.",
            )

        exigir_ativo(sessao, id_prof, "escolas", id_escola)
        turmas_escola = sessao.execute(
            select(Turma).where(Turma.fk_Escola_id_escola == id_escola,
                                Turma.id_turma.notin_(bloqueados(sessao, id_prof, "turmas")))
        ).scalars().all()

        max_turmas = ctx["max_turmas"]
        if max_turmas is not None and len(turmas_escola) >= max_turmas:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "mensagem": f"Limite de {max_turmas} turmas por escola atingido no plano '{ctx['plano']}'.",
                    "codigo_erro": "LIMITE_TURMAS_ATINGIDO",
                    "tipo_limite": "turma",
                    "upgrade_sugerido": True,
                    "opcoes_upgrade": ["pro", "institucional", "institucional_plus"],
                },
            )

        discs = _disciplinas_obrigatorias(form.disciplinas)
        new = turmas(
            id_prof=id_prof,
            fk_Escola_id_escola=id_escola,
            nome_turma=form.nome,
            serie_ano=form.serie_ano.strip() if form.serie_ano else None,
            letra=form.letra.strip() if form.letra else None,
            horario=form.horario.strip() if form.horario else None,
            disciplinas_json=json.dumps(discs, ensure_ascii=False),
        )
        sessao.add(new)
        sessao.commit()
        sessao.refresh(new)
        return {
            "mensagem": "Turma cadastrada com sucesso",
            "id_turma": new.id_turma,
            "id_escola": new.fk_Escola_id_escola,
            "nome_turma": new.nome_turma,
            "serie_ano": new.serie_ano,
            "letra": new.letra,
            "horario": new.horario,
            "disciplinas": discs,
        }
    except HTTPException:
        raise
    except IntegrityError as e:
        sessao.rollback()
        print(f"[Turma] IntegrityError em AdicionarTurma: {e}")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Turma já cadastrada ou dados obrigatórios ausentes.",
        )
    except OperationalError as e:
        sessao.rollback()
        print(f"[Turma] OperationalError em AdicionarTurma: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Banco de dados temporariamente indisponível.",
        )
    except Exception as e:
        sessao.rollback()
        print(f"[Turma] Erro interno em AdicionarTurma: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Erro interno ao cadastrar turma.",
        )


def EditarTurma(sessao: Session, id_turma: int, form: TurmaRequest, id_prof: int):
    try:
        turma = sessao.get(turmas, id_turma)
        if not turma:
            raise HTTPException(status_code=404, detail="Turma não encontrada")

        ctx = obter_contexto_escola(sessao, id_prof, turma.fk_Escola_id_escola)
        if ctx["papel"] not in ("adm", "adm_sistema"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Apenas o administrador da escola pode editar esta turma",
            )

        exigir_ativo(sessao, id_prof, "turmas", turma.id_turma)
        if form.id_escola and form.id_escola != turma.fk_Escola_id_escola:
            exigir_ativo(sessao, id_prof, "escolas", form.id_escola)
            ctx_dest = obter_contexto_escola(sessao, id_prof, form.id_escola)
            if ctx_dest["papel"] not in ("adm", "adm_sistema"):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Sem permissão na escola de destino",
                )
            turma.fk_Escola_id_escola = form.id_escola

        turma.nome_turma = form.nome
        if form.serie_ano is not None:
            turma.serie_ano = form.serie_ano.strip() or None
        if form.letra is not None:
            turma.letra = form.letra.strip() or None
        if form.horario is not None:
            turma.horario = form.horario.strip() or None
        if form.disciplinas is not None:
            discs = _disciplinas_obrigatorias(form.disciplinas)
            turma.disciplinas_json = json.dumps(discs, ensure_ascii=False)
            # A lista individual do próprio docente não deve sobrepor a edição que ele acaba de salvar.
            vinculo = sessao.scalar(select(TurmaProfessor).filter_by(
                fk_Turma_id_turma=turma.id_turma, fk_Usuario_id_usuario=id_prof))
            if vinculo:
                vinculo.disciplinas_json = turma.disciplinas_json
        sessao.commit()
        sessao.refresh(turma)
        return {
            "mensagem": "Turma atualizada com sucesso",
            "id_turma": turma.id_turma,
            "id_escola": turma.fk_Escola_id_escola,
            "nome_turma": turma.nome_turma,
            "serie_ano": turma.serie_ano,
            "letra": turma.letra,
            "horario": turma.horario,
            "disciplinas": parsear_disciplinas_turma(getattr(turma, "disciplinas_json", None)),
        }
    except HTTPException:
        raise
    except Exception as e:
        sessao.rollback()
        print(f"[Turma] Erro interno em EditarTurma: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Erro interno ao editar turma.",
        )


def DeletaTurma(sessao: Session, id_turma: int, id_prof: int):
    try:
        from database import Aluno, conversas, delete, mensagem_al, mensagens

        turma = sessao.get(turmas, id_turma)
        if not turma:
            raise HTTPException(status_code=404, detail="Turma não encontrada")

        ctx = obter_contexto_escola(sessao, id_prof, turma.fk_Escola_id_escola)
        if ctx["papel"] not in ("adm", "adm_sistema"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Você não tem permissão para apagar esta turma",
            )

        exigir_escrita_institucional(sessao, "turmas", id_turma)
        alunos_turma = sessao.execute(
            select(Aluno).where(Aluno.fk_Turma_id_turma == id_turma)
        ).scalars().all()
        aluno_ids = [a.id_aluno for a in alunos_turma]
        if aluno_ids:
            sessao.execute(delete(mensagem_al).where(mensagem_al.c.id_aluno.in_(aluno_ids)))
            sessao.execute(delete(mensagens).where(mensagens.fk_Aluno_id_aluno.in_(aluno_ids)))
            sessao.execute(delete(conversas).where(conversas.fk_Aluno_id_aluno.in_(aluno_ids)))
            sessao.execute(delete(Aluno).where(Aluno.id_aluno.in_(aluno_ids)))

        sessao.delete(turma)
        sessao.commit()
        return {"mensagem": "Turma apagada com sucesso"}
    except HTTPException:
        raise
    except OperationalError as e:
        print(f"[Turma] OperationalError em DeletaTurma: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Banco de dados temporariamente indisponível.",
        )
    except Exception as e:
        print(f"[Turma] Erro interno em DeletaTurma: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Erro interno ao remover turma.",
        )


def PesquisarTurma(sessao: Session, pesquisa: str, id_prof: int):
    try:
        from database import User_esc

        escolas_vinculadas = select(User_esc.fk_Escola_id_escola).where(
            User_esc.fk_Usuario_id_usuario == id_prof
        )
        query = select(turmas).where(
            turmas.nome_turma.icontains(pesquisa),
            (turmas.id_prof == id_prof) | (turmas.fk_Escola_id_escola.in_(escolas_vinculadas)),
        )
        result = sessao.execute(query).scalars().all()
        return result
    except OperationalError as e:
        print(f"[Turma] OperationalError em PesquisarTurma: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Banco de dados temporariamente indisponível.",
        )
    except Exception as e:
        print(f"[Turma] Erro interno em PesquisarTurma: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Erro interno ao pesquisar turmas.",
        )
