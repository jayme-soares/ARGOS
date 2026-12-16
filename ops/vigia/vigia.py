#!/usr/bin/env python3
"""Vigia do ARGOS: roda no host (cron), fora do contêiner.

    vigia.py checar   -> a cada 30 min: detecta travamento; se achar, avisa no
                         ntfy e chama o Claude (headless) para diagnosticar e
                         corrigir. Sem Claude disponível, reinicia o contêiner.
    vigia.py resumo   -> uma vez por dia: manda um "tudo ok"/resumo no ntfy.
    vigia.py painel   -> a cada minuto: publica o diagnóstico da aba Técnico do
                         painel e executa os comandos pedidos por ela.
    vigia.py testar   -> só imprime o diagnóstico, sem avisar nem corrigir.

Configuração em /etc/argos-vigia.env (ver vigia.env.exemplo).
"""

import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

AQUI = Path(__file__).resolve().parent
REPO = AQUI.parent.parent
CONTAINER = "argos"
ESTADO_DIR = Path("/var/lib/argos-vigia")
LOG_DIR = Path("/var/log/argos-vigia")
ENV_ARQUIVO = Path("/etc/argos-vigia.env")
TZ = timezone(timedelta(hours=-3))  # America/Sao_Paulo (sem horário de verão)

CONTRATOS = {"SOC": "/data/snapshot.json", "Negociação": "/data/negociacao/snapshot.json"}


def _env():
    cfg = {}
    if ENV_ARQUIVO.exists():
        for linha in ENV_ARQUIVO.read_text().splitlines():
            linha = linha.strip()
            if linha and not linha.startswith("#") and "=" in linha:
                k, v = linha.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


CFG = _env()
NTFY_SERVER = CFG.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_TOPIC = CFG.get("NTFY_TOPIC", "")
HORARIO_INICIO = int(CFG.get("HORARIO_INICIO", 7))
HORARIO_FIM = int(CFG.get("HORARIO_FIM", 20))
# Margem depois da abertura da janela antes de cobrar dados frescos (o
# primeiro ciclo de campo do dia leva um tempo para exportar).
CARENCIA_MIN = int(CFG.get("CARENCIA_MIN", 60))
MAX_IDADE_CAMPO_MIN = int(CFG.get("MAX_IDADE_CAMPO_MIN", 120))
MAX_IDADE_PROGRAMAVEIS_MIN = int(CFG.get("MAX_IDADE_PROGRAMAVEIS_MIN", 30))
MAX_ZUMBIS = int(CFG.get("MAX_ZUMBIS", 300))
MAX_PIDS_FRACAO = float(CFG.get("MAX_PIDS_FRACAO", 0.5))
# Não chama o Claude de novo para o mesmo problema antes disso.
ESPERA_CLAUDE_MIN = int(CFG.get("ESPERA_CLAUDE_MIN", 120))
CLAUDE_TIMEOUT_SEG = int(CFG.get("CLAUDE_TIMEOUT_SEG", 1800))


def sh(*args, timeout=60):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except Exception as e:  # timeout, binário ausente...
        return 1, str(e)


def agora():
    return datetime.now(TZ)


def log(msg):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    linha = f"[{agora():%d/%m/%Y %H:%M:%S}] {msg}"
    print(linha)
    with open(LOG_DIR / "vigia.log", "a") as f:
        f.write(linha + "\n")


def ntfy(titulo, mensagem, prioridade=3, tags=None):
    if not NTFY_TOPIC:
        log(f"(sem NTFY_TOPIC) {titulo}: {mensagem}")
        return
    corpo = json.dumps({
        "topic": NTFY_TOPIC, "title": titulo, "message": mensagem[:3900],
        "priority": prioridade, "tags": tags or [],
    }).encode()
    try:
        req = urllib.request.Request(NTFY_SERVER, data=corpo, headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:
        log(f"Falha ao enviar ntfy: {e}")


# ---------------------------------------------------------------- coleta

def coletar():
    """Fotografia do estado do argos. Tudo que falhar vira campo None."""
    info = {"quando": agora().isoformat(timespec="seconds")}
    rc, saida = sh("docker", "inspect", CONTAINER, "--format",
                   "{{.State.Status}}|{{.State.StartedAt}}|{{.RestartCount}}|{{.HostConfig.Init}}")
    if rc != 0:
        info["container"] = None
        return info
    status, iniciado, reinicios, init = saida.split("|")
    info.update(container=status, iniciado_em=iniciado, reinicios=int(reinicios), init=init == "true")
    if status != "running":
        return info

    script = (
        "import json,subprocess\n"
        "def ler(p):\n"
        "    try: return open(p).read().strip()\n"
        "    except Exception: return None\n"
        "z=subprocess.run(['ps','-eo','stat'],capture_output=True,text=True).stdout.split()\n"
        f"snaps={{}}\n"
        f"for nome,p in {CONTRATOS!r}.items():\n"
        "    try: d=json.load(open(p))\n"
        "    except Exception: snaps[nome]=None; continue\n"
        "    snaps[nome]={s:(d.get(s) or {}).get('atualizado_em') for s in ('programaveis','campo')}\n"
        "    snaps[nome]['status']=d.get('status') or {}\n"
        "print(json.dumps({'zumbis':sum(1 for s in z if s.startswith('Z')),"
        "'pids':ler('/sys/fs/cgroup/pids.current'),'pids_max':ler('/sys/fs/cgroup/pids.max'),"
        "'pids_eventos':ler('/sys/fs/cgroup/pids.events'),'snapshots':snaps}))\n"
    )
    rc, saida = sh("docker", "exec", CONTAINER, "python", "-c", script, timeout=60)
    if rc == 0:
        try:
            info.update(json.loads(saida.splitlines()[-1]))
        except Exception:
            info["erro_coleta"] = saida[-500:]
    else:
        info["erro_coleta"] = saida[-500:]

    rc, saida = sh("docker", "logs", CONTAINER, "--since", "35m", timeout=60)
    linhas = saida.splitlines()
    info["crash_chromedriver"] = sum("unexpectedly exited" in l for l in linhas)
    info["watchdog"] = sum("[WATCHDOG]" in l for l in linhas)
    return info


def _idade_min(iso):
    if not iso:
        return None
    try:
        return (agora() - datetime.fromisoformat(iso)).total_seconds() / 60
    except Exception:
        return None


def em_janela():
    """Dentro do horário de operação e já passada a carência da abertura."""
    a = agora()
    inicio = a.replace(hour=HORARIO_INICIO, minute=0, second=0, microsecond=0) + timedelta(minutes=CARENCIA_MIN)
    fim = a.replace(hour=HORARIO_FIM, minute=0, second=0, microsecond=0)
    return inicio <= a < fim


def avaliar(info):
    """Lista de problemas (strings curtas). Vazia = saudável."""
    problemas = []
    if info.get("container") is None:
        return ["Contêiner argos não existe"]
    if info["container"] != "running":
        return [f"Contêiner argos está '{info['container']}'"]
    if not info.get("init"):
        problemas.append("Contêiner sem init (zumbis vão se acumular)")
    if "erro_coleta" in info:
        problemas.append(f"Não consegui ler o estado de dentro do contêiner: {info['erro_coleta'][:200]}")
        return problemas

    if info["zumbis"] > MAX_ZUMBIS:
        problemas.append(f"{info['zumbis']} processos zumbis no contêiner")
    try:
        pids, pmax = int(info["pids"]), int(info["pids_max"])
        if pids > pmax * MAX_PIDS_FRACAO:
            problemas.append(f"Processos em {pids}/{pmax} (limite de PIDs perto de estourar)")
    except (TypeError, ValueError):
        pass
    if info["crash_chromedriver"]:
        problemas.append(f"chromedriver morreu {info['crash_chromedriver']}x nos últimos 35 min")

    if em_janela():
        for nome, snap in (info.get("snapshots") or {}).items():
            if not snap:
                problemas.append(f"[{nome}] snapshot ilegível")
                continue
            for secao, limite in (("campo", MAX_IDADE_CAMPO_MIN), ("programaveis", MAX_IDADE_PROGRAMAVEIS_MIN)):
                idade = _idade_min(snap.get(secao))
                if idade is None or idade > limite:
                    st = snap["status"].get(secao) or {}
                    estado = st.get("estado", "?")
                    # Exportação em andamento (estado mudando, sem erro) não é
                    # travamento — o primeiro ciclo depois de um restart demora.
                    parado = _idade_min(st.get("atualizado_em"))
                    if not estado.startswith("erro") and parado is not None and parado < 45:
                        continue
                    quanto = "nunca" if idade is None else f"há {idade / 60:.1f}h"
                    problemas.append(f"[{nome}] {secao} sem dados novos ({quanto}); estado: {estado[:160]}")
    return problemas


# ---------------------------------------------------------------- estado

def _ler_estado():
    try:
        return json.loads((ESTADO_DIR / "estado.json").read_text())
    except Exception:
        return {}


def _gravar_estado(estado):
    ESTADO_DIR.mkdir(parents=True, exist_ok=True)
    (ESTADO_DIR / "estado.json").write_text(json.dumps(estado, ensure_ascii=False, indent=2))


def _registrar_incidente(texto):
    ESTADO_DIR.mkdir(parents=True, exist_ok=True)
    with open(ESTADO_DIR / "incidentes.jsonl", "a") as f:
        f.write(json.dumps({"quando": agora().isoformat(timespec="seconds"), "texto": texto}, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- correção

def chamar_claude(problemas, info):
    prompt = (AQUI / "prompt_correcao.md").read_text()
    contexto = json.dumps(info, ensure_ascii=False, indent=2)
    prompt = prompt.replace("{{PROBLEMAS}}", "\n".join(f"- {p}" for p in problemas)).replace("{{INFO}}", contexto)

    env = dict(os.environ)
    if CFG.get("CLAUDE_CODE_OAUTH_TOKEN"):
        env["CLAUDE_CODE_OAUTH_TOKEN"] = CFG["CLAUDE_CODE_OAUTH_TOKEN"]
    claude = CFG.get("CLAUDE_BIN", "/root/.local/bin/claude")
    permitidas = [
        "Read", "Grep", "Glob", "Edit", "Write",
        "Bash(docker logs:*)", "Bash(docker inspect:*)", "Bash(docker exec:*)", "Bash(docker ps:*)",
        "Bash(docker stats:*)", "Bash(docker restart argos)", "Bash(docker compose up -d --no-build argos)",
        "Bash(git:*)", "Bash(free:*)", "Bash(df:*)", "Bash(ps:*)", "Bash(cat:*)", "Bash(ls:*)",
        "Bash(grep:*)", "Bash(sleep:*)", "Bash(python3 -m pytest:*)", "Bash(tail:*)", "Bash(head:*)",
    ]
    proibidas = [
        "Bash(git push:*)", "Bash(git reset:*)", "Bash(git checkout main:*)", "Bash(git merge:*)",
        "Bash(git rebase:*)", "Bash(docker build:*)", "Bash(docker compose build:*)", "Bash(docker rm:*)",
        "Bash(docker system:*)", "Bash(docker volume:*)",
    ]
    cmd = [claude, "-p", prompt, "--output-format", "text",
           "--allowedTools", *permitidas, "--disallowedTools", *proibidas]
    try:
        r = subprocess.run(cmd, cwd=REPO, env=env, capture_output=True, text=True, timeout=CLAUDE_TIMEOUT_SEG)
    except subprocess.TimeoutExpired:
        return None, "Claude excedeu o tempo limite"
    except Exception as e:
        return None, str(e)
    saida = (r.stdout or "").strip()
    if r.returncode != 0 or not saida:
        return None, (r.stderr or r.stdout or "sem saída")[-800:]
    return saida, None


def correcao_basica():
    """Plano B sem Claude: recria o contêiner (limpa zumbis e Chromes presos)."""
    rc, saida = sh("docker", "compose", "-f", str(REPO / "docker-compose.yml"),
                   "up", "-d", "--no-build", "--force-recreate", CONTAINER, timeout=300)
    return rc == 0, saida[-300:]


# ---------------------------------------------------------------- comandos

def checar(forcar=False):
    info = coletar()
    problemas = avaliar(info)
    estado = _ler_estado()
    if forcar:
        # Pedido manual pela aba Técnico: o Claude roda mesmo sem problema.
        problemas = problemas or ["Diagnóstico pedido manualmente pelo admin no painel (a checagem automática não viu problema)"]
        estado.pop("claude_em", None)

    if not problemas:
        if estado.get("problemas"):
            log("Problema resolvido.")
            ntfy("ARGOS vigia · normalizado", "Voltou a funcionar:\n" + "\n".join(f"- {p}" for p in estado["problemas"]),
                 3, ["white_check_mark"])
        _gravar_estado({"ok_em": info["quando"]})
        return 0

    log("Problemas: " + " | ".join(problemas))
    ultimo_claude = estado.get("claude_em")
    recente = ultimo_claude and _idade_min(ultimo_claude) is not None and _idade_min(ultimo_claude) < ESPERA_CLAUDE_MIN
    novo = set(problemas) != set(estado.get("problemas", []))
    estado["problemas"] = problemas
    estado.setdefault("desde", info["quando"])

    if recente and not novo and not forcar:
        log(f"Mesmo problema; Claude já foi acionado em {ultimo_claude}. Aguardando.")
        _gravar_estado(estado)
        return 1

    ntfy("ARGOS vigia · problema detectado",
         "\n".join(f"- {p}" for p in problemas) + "\n\nAcionando diagnóstico e correção automática.", 4, ["warning"])
    estado["claude_em"] = info["quando"]
    _gravar_estado(estado)

    relatorio, erro = chamar_claude(problemas, info)
    if relatorio:
        arq = LOG_DIR / f"relatorio_{agora():%Y%m%d_%H%M}.md"
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        arq.write_text(relatorio)
        log(f"Relatório do Claude em {arq}")
        _registrar_incidente(relatorio[:2000])
        ntfy("ARGOS vigia · diagnóstico", relatorio, 4, ["robot"])
        return 1

    log(f"Claude indisponível: {erro}")
    ok, saida = correcao_basica()
    texto = (f"Claude indisponível ({erro[:300]}).\n"
             f"Plano B: recriei o contêiner — {'ok' if ok else 'FALHOU: ' + saida}.\n"
             "Problemas: " + "; ".join(problemas))
    _registrar_incidente(texto)
    ntfy("ARGOS vigia · correção básica aplicada", texto, 5 if not ok else 4, ["rotating_light"])
    return 1


def resumo():
    info = coletar()
    problemas = avaliar(info)
    desde = agora() - timedelta(days=1)
    incidentes = []
    try:
        for linha in (ESTADO_DIR / "incidentes.jsonl").read_text().splitlines():
            reg = json.loads(linha)
            if datetime.fromisoformat(reg["quando"]) >= desde:
                incidentes.append(reg)
    except FileNotFoundError:
        pass

    partes = []
    for nome, snap in (info.get("snapshots") or {}).items():
        if snap:
            c, p = _idade_min(snap.get("campo")), _idade_min(snap.get("programaveis"))
            fmt = lambda m: "?" if m is None else (f"{m:.0f} min" if m < 120 else f"{m / 60:.1f}h")
            partes.append(f"{nome}: campo {fmt(c)}, programáveis {fmt(p)}")
    linhas = [
        f"Contêiner: {info.get('container')} (no ar desde {str(info.get('iniciado_em', '?'))[:16]})",
        f"Processos: {info.get('pids')}/{info.get('pids_max')} · zumbis: {info.get('zumbis')}",
        "Idade dos dados — " + " · ".join(partes) if partes else "Snapshots indisponíveis",
        f"Incidentes nas últimas 24h: {len(incidentes)}",
    ]
    linhas += [f"  {i['quando'][11:16]} {i['texto'][:150]}" for i in incidentes[-5:]]
    if problemas:
        linhas.append("Agora: " + "; ".join(problemas))
    titulo = "ARGOS vigia · resumo diário" + (" (com problema)" if problemas else " · tudo ok")
    ntfy(titulo, "\n".join(linhas), 4 if problemas else 2, ["warning" if problemas else "green_circle"])
    log(titulo)
    return 0


# ---------------------------------------------------------------- painel (aba Técnico)

def _env_argos():
    """SUPABASE_URL / SUPABASE_ANON_KEY / ARGOS_PUSH_CHAVE do .env do argos."""
    cfg = {}
    try:
        for linha in (REPO / ".env").read_text().splitlines():
            if "=" in linha and not linha.lstrip().startswith("#"):
                k, v = linha.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return cfg


def _rpc(funcao, params):
    e = _env_argos()
    url = e.get("SUPABASE_URL", "").rstrip("/")
    anon = e.get("SUPABASE_ANON_KEY", "")
    if not (url and anon and e.get("ARGOS_PUSH_CHAVE")):
        raise RuntimeError("SUPABASE_URL/SUPABASE_ANON_KEY/ARGOS_PUSH_CHAVE ausentes no .env do argos")
    corpo = json.dumps({"p_chave": e["ARGOS_PUSH_CHAVE"], **params}).encode()
    req = urllib.request.Request(f"{url}/rest/v1/rpc/{funcao}", data=corpo, headers={
        "apikey": anon, "Authorization": f"Bearer {anon}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        texto = r.read().decode()
    return json.loads(texto) if texto else None


def _tail(caminho, n):
    try:
        return "\n".join(Path(caminho).read_text(errors="replace").splitlines()[-n:])
    except FileNotFoundError:
        return ""


def coletar_painel():
    info = coletar()
    dados = {"coleta": info, "problemas": avaliar(info), "em_janela": em_janela()}
    if info.get("container") == "running":
        _, dados["docker_stats"] = sh("docker", "stats", "--no-stream", "--format",
                                      "CPU {{.CPUPerc}} · memória {{.MemUsage}} ({{.MemPerc}}) · PIDs {{.PIDs}}", CONTAINER)
    _, dados["logs"] = sh("docker", "logs", "--tail", "400", CONTAINER, timeout=60)
    dados["logs"] = dados["logs"][-120_000:]
    _, erros = sh("docker", "logs", "--since", "24h", CONTAINER, timeout=60)
    dados["erros_24h"] = [l[:400] for l in erros.splitlines()
                          if any(m in l for m in ("ERRO", "Traceback", "Exception", "WATCHDOG", "Falha"))][-60:]
    _, dados["memoria"] = sh("free", "-h")
    _, dados["disco"] = sh("df", "-h", "/")
    _, dados["carga"] = sh("uptime")
    _, dados["commit"] = sh("git", "-C", str(REPO), "log", "-1", "--format=%h %s (%cd)", "--date=format:%d/%m %H:%M")
    _, dados["imagem"] = sh("docker", "image", "inspect", "argos:latest", "--format", "{{.Created}}")
    dados["vigia_log"] = _tail(LOG_DIR / "vigia.log", 40)
    relatorios = sorted(LOG_DIR.glob("relatorio_*.md"))
    if relatorios:
        dados["ultimo_relatorio"] = {"arquivo": relatorios[-1].name, "texto": relatorios[-1].read_text()[:8000]}
    incidentes = []
    try:
        incidentes = [json.loads(l) for l in (ESTADO_DIR / "incidentes.jsonl").read_text().splitlines()[-10:]]
    except FileNotFoundError:
        pass
    dados["incidentes"] = incidentes
    dados["vigia_estado"] = _ler_estado()
    dados["claude_token"] = bool(CFG.get("CLAUDE_CODE_OAUTH_TOKEN"))
    dados["gerado_em"] = agora().isoformat(timespec="seconds")
    return dados


def executar_comando(cmd):
    acao = cmd["acao"]
    log(f"Comando do painel #{cmd['id']}: {acao} (pedido por {cmd.get('pedido_por')})")
    if acao == "reiniciar":
        rc, saida = sh("docker", "restart", CONTAINER, timeout=180)
        return rc == 0, saida or "reiniciado"
    if acao == "recriar":
        ok, saida = correcao_basica()
        return ok, saida or "recriado"
    if acao == "vigiar":
        # Pode levar até CLAUDE_TIMEOUT_SEG: roda separado, o resultado chega
        # pelo ntfy e aparece como "último relatório" na aba.
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "checar", "--forcar"],
                         stdout=open(LOG_DIR / "cron.log", "a"), stderr=subprocess.STDOUT, start_new_session=True)
        return True, "Diagnóstico do vigia iniciado; o relatório aparece aqui e no ntfy em alguns minutos."
    return False, f"Ação desconhecida: {acao}"


def painel():
    try:
        comandos = _rpc("argos_admin_comando_pegar", {}) or []
    except Exception as e:
        print(f"[{agora():%d/%m %H:%M}] Painel: não consegui ler comandos: {e}")
        comandos = []
    for cmd in comandos:
        try:
            ok, resultado = executar_comando(cmd)
        except Exception as e:
            ok, resultado = False, str(e)
        try:
            _rpc("argos_admin_comando_concluir", {"p_id": cmd["id"], "p_ok": ok, "p_resultado": resultado[-3000:]})
        except Exception as e:
            log(f"Painel: não consegui concluir o comando #{cmd['id']}: {e}")
    try:
        _rpc("argos_admin_diagnostico_gravar", {"p_dados": coletar_painel()})
    except Exception as e:
        print(f"[{agora():%d/%m %H:%M}] Painel: não consegui gravar o diagnóstico: {e}")
        return 1
    return 0


def testar():
    info = coletar()
    print(json.dumps(info, ensure_ascii=False, indent=2))
    print("\nem_janela:", em_janela())
    print("Problemas:", avaliar(info) or "nenhum")
    return 0


if __name__ == "__main__":
    ESTADO_DIR.mkdir(parents=True, exist_ok=True)
    trava = ESTADO_DIR / "vigia.lock"
    if len(sys.argv) < 2 or sys.argv[1] not in ("checar", "resumo", "testar", "painel"):
        print(__doc__)
        sys.exit(2)
    if sys.argv[1] == "testar":
        sys.exit(testar())
    if sys.argv[1] == "resumo":
        sys.exit(resumo())
    if sys.argv[1] == "painel":
        import fcntl
        with open(ESTADO_DIR / "painel.lock", "w") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                sys.exit(0)
            sys.exit(painel())
    import fcntl
    with open(trava, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("Outra execução do vigia ainda está rodando; saindo.")
            sys.exit(0)
        sys.exit(checar(forcar="--forcar" in sys.argv))
