-- ARGOS — aba Técnico do painel (só o administrador geral).
--
-- Quem alimenta: o agente do servidor (ops/vigia/vigia.py painel, cron a cada
-- minuto, FORA do contêiner — funciona mesmo com o argos fora do ar). Ele grava
-- um diagnóstico (contêiner, processos, memória, logs, relatórios do vigia) e
-- executa os comandos pedidos pelo painel (reiniciar/recriar o contêiner,
-- rodar o diagnóstico do vigia).
--
-- Proteção:
-- - O agente usa a anon key + a chave do bot (ARGOS_PUSH_CHAVE, migração 002).
-- - O painel chama pelo navegador com o JWT do usuário; toda função exige
--   argos_eh_super_admin() (migração 004).
-- - As tabelas não têm acesso direto para anon/authenticated: só via funções.
--
-- Depende de 002 e 004.

-- ------------------------------------------------------------------
-- Diagnóstico (uma linha só, sobrescrita a cada minuto)
-- ------------------------------------------------------------------
create table if not exists public.argos_admin_diagnostico (
  id            int primary key default 1 check (id = 1),
  dados         jsonb not null,
  atualizado_em timestamptz not null default now()
);
alter table public.argos_admin_diagnostico enable row level security;
revoke all on table public.argos_admin_diagnostico from anon, authenticated;

create or replace function public.argos_admin_diagnostico_gravar(p_chave text, p_dados jsonb)
returns void
language plpgsql
volatile
security definer
set search_path = public
as $$
begin
  perform public._argos_push_exigir_chave(p_chave);
  insert into public.argos_admin_diagnostico (id, dados, atualizado_em)
  values (1, p_dados, now())
  on conflict (id) do update set dados = excluded.dados, atualizado_em = excluded.atualizado_em;
end;
$$;
revoke all on function public.argos_admin_diagnostico_gravar(text, jsonb) from public, anon, authenticated;
grant execute on function public.argos_admin_diagnostico_gravar(text, jsonb) to anon;

create or replace function public.argos_admin_diagnostico()
returns jsonb
language plpgsql
stable
security definer
set search_path = public
as $$
declare
  v jsonb;
begin
  if not public.argos_eh_super_admin() then
    raise exception 'Só o administrador geral.' using errcode = '42501';
  end if;
  select jsonb_build_object('dados', dados, 'atualizado_em', atualizado_em) into v
    from public.argos_admin_diagnostico where id = 1;
  return v;
end;
$$;
revoke all on function public.argos_admin_diagnostico() from public, anon, authenticated;
grant execute on function public.argos_admin_diagnostico() to authenticated;

-- ------------------------------------------------------------------
-- Comandos (fila pedida pelo painel, executada pelo agente)
-- ------------------------------------------------------------------
create table if not exists public.argos_admin_comandos (
  id           bigint generated always as identity primary key,
  acao         text not null check (acao in ('reiniciar', 'recriar', 'vigiar')),
  pedido_por   text,
  pedido_em    timestamptz not null default now(),
  status       text not null default 'pendente' check (status in ('pendente', 'executando', 'ok', 'falhou')),
  iniciado_em  timestamptz,
  concluido_em timestamptz,
  resultado    text
);
alter table public.argos_admin_comandos enable row level security;
revoke all on table public.argos_admin_comandos from anon, authenticated;

create or replace function public.argos_admin_comando_pedir(p_acao text)
returns bigint
language plpgsql
volatile
security definer
set search_path = public
as $$
declare
  v_id bigint;
begin
  if not public.argos_eh_super_admin() then
    raise exception 'Só o administrador geral.' using errcode = '42501';
  end if;
  if p_acao not in ('reiniciar', 'recriar', 'vigiar') then
    raise exception 'Ação inválida.';
  end if;
  -- Um comando por vez: evita reiniciar em cima de um reinício.
  if exists (
    select 1 from public.argos_admin_comandos
     where status in ('pendente', 'executando') and pedido_em > now() - interval '15 minutes'
  ) then
    raise exception 'Já há um comando em andamento. Aguarde ele terminar.';
  end if;
  insert into public.argos_admin_comandos (acao, pedido_por)
  values (p_acao, (select email from public.argos_acessos where user_id = auth.uid()))
  returning id into v_id;
  return v_id;
end;
$$;
revoke all on function public.argos_admin_comando_pedir(text) from public, anon, authenticated;
grant execute on function public.argos_admin_comando_pedir(text) to authenticated;

create or replace function public.argos_admin_comandos_listar()
returns setof public.argos_admin_comandos
language plpgsql
stable
security definer
set search_path = public
as $$
begin
  if not public.argos_eh_super_admin() then
    raise exception 'Só o administrador geral.' using errcode = '42501';
  end if;
  return query select * from public.argos_admin_comandos order by id desc limit 20;
end;
$$;
revoke all on function public.argos_admin_comandos_listar() from public, anon, authenticated;
grant execute on function public.argos_admin_comandos_listar() to authenticated;

-- Agente: pega o comando pendente mais antigo e marca como executando.
create or replace function public.argos_admin_comando_pegar(p_chave text)
returns setof public.argos_admin_comandos
language plpgsql
volatile
security definer
set search_path = public
as $$
begin
  perform public._argos_push_exigir_chave(p_chave);
  -- Pedido velho que ninguém pegou (agente parado) não deve disparar depois.
  update public.argos_admin_comandos
     set status = 'falhou', concluido_em = now(), resultado = 'Expirou: o agente do servidor não pegou o comando em 15 min.'
   where status = 'pendente' and pedido_em < now() - interval '15 minutes';
  return query
    update public.argos_admin_comandos c
       set status = 'executando', iniciado_em = now()
     where c.id = (
       select id from public.argos_admin_comandos
        where status = 'pendente' order by id limit 1 for update skip locked
     )
    returning c.*;
end;
$$;
revoke all on function public.argos_admin_comando_pegar(text) from public, anon, authenticated;
grant execute on function public.argos_admin_comando_pegar(text) to anon;

create or replace function public.argos_admin_comando_concluir(p_chave text, p_id bigint, p_ok boolean, p_resultado text)
returns void
language plpgsql
volatile
security definer
set search_path = public
as $$
begin
  perform public._argos_push_exigir_chave(p_chave);
  update public.argos_admin_comandos
     set status = case when p_ok then 'ok' else 'falhou' end,
         concluido_em = now(),
         resultado = left(p_resultado, 4000)
   where id = p_id;
end;
$$;
revoke all on function public.argos_admin_comando_concluir(text, bigint, boolean, text) from public, anon, authenticated;
grant execute on function public.argos_admin_comando_concluir(text, bigint, boolean, text) to anon;
